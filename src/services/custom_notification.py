import json
import tempfile
import threading
from typing import List

from fabric.core.service import Property, Service, Signal
from fabric.notifications import (
    Notification,
    NotificationAction,
    NotificationImagePixmap,
    Notifications,
)
from fabric.utils import GdkPixbuf, GLib, logger, os, time

import shared.data as data
from services.config import config, on_config_change

NOTIFICATION_CACHE_FILE = f"{data.CACHE_DIR}/notification_history.json"


class CachedNotification(Service):
    @classmethod
    def create_from_dict(cls, data, **kwargs):
        """Create CachedNotification from enhanced JSON data"""
        data["timeout"] = 0
        data.setdefault("time", float(time.time()))
        self = cls.__new__(cls)
        Service.__init__(self, **kwargs)
        self._notification = Notification.deserialize(data)
        self._cache_id = data["cached-id"]  # Set directly to private var

        # Store cache metadata for cleanup
        self.cache_metadata = data.get("cache_metadata", {})
        self.timestamp = data.get("timestamp", int(time.time()))

        return self

    @Signal
    def removed_from_cache(self) -> None: ...

    @Property(int, "readable")
    def cache_id(self) -> int:
        return self._cache_id

    @Property(str, "readable")
    def app_name(self) -> str:
        return self._notification.app_name

    @Property(str, "readable")
    def app_icon(self) -> str:
        return self._notification.app_icon

    @Property(str, "readable")
    def summary(self) -> str:
        return self._notification.summary

    @Property(str, "readable")
    def body(self) -> str:
        return self._notification.body

    @Property(int, "readable")
    def id(self) -> int:
        return self._notification.id

    @Property(int, "readable")
    def replaces_id(self) -> int:
        return self._notification.replaces_id

    @Property(int, "readable")
    def urgency(self) -> int:
        return self._notification.urgency

    @Property(list[NotificationAction], "readable")
    def actions(self) -> list[NotificationAction]:
        return self._notification.actions

    @Property(NotificationImagePixmap, "readable")
    def image_pixmap(self) -> NotificationImagePixmap:
        return self._notification.image_pixmap  # type: ignore

    @Property(str, "readable")
    def image_file(self) -> str:
        return self._notification.image_file  # type: ignore

    @Property(object, "readable")
    def image_pixbuf(self) -> GdkPixbuf.Pixbuf | None:
        if hasattr(self, "_cached_image_pixbuf"):
            return self._cached_image_pixbuf
        try:
            if self.image_pixmap:
                self._cached_image_pixbuf = self.image_pixmap.as_pixbuf()
                return self._cached_image_pixbuf
            if self.image_file and os.path.exists(self.image_file):
                try:
                    self._cached_image_pixbuf = GdkPixbuf.Pixbuf.new_from_file(
                        self.image_file
                    )
                    return self._cached_image_pixbuf
                except Exception as e:
                    logger.warning(
                        f"[custom_notification] self._cached_image_pixbuf = GdkPixbuf.Pixbuf.new_from_fil... failed: {e}"
                    )
        except Exception as e:
            logger.warning(
                f"[custom_notification] if self.image_pixmap: self._cached_image_pixbuf = self.im... failed: {e}"
            )
        self._cached_image_pixbuf = None
        return None

    @Property(dict, "readable")
    def serialized(self) -> dict:
        """Snapshot history metadata without decoding notification images."""
        return {
            "cached-id": self.cache_id,
            "id": self.id,
            "replaces-id": self.replaces_id,
            "app-name": self.app_name,
            "app-icon": self.app_icon,
            "summary": self.summary,
            "body": self.body,
            "urgency": self.urgency,
            "actions": [(action.identifier, action.label) for action in self.actions],
            "image-file": self.image_file,
            "image-pixmap": None,
            "time": float(self._notification.time),
            "timestamp": self.timestamp,
            "group": self.app_name,  # Group notifications by app name
            "cache_metadata": dict(self.cache_metadata),
        }

    def __init__(self, notification: Notification, cache_id: int, **kwargs):
        super().__init__()
        self._notification: Notification = notification
        self._cache_id = cache_id
        self.cache_metadata = {}
        self.timestamp = int(time.time())
        # History renders the cached thumbnail and only needs notification metadata.
        # Rebuild the actions so their parent does not retain the original image.
        self._notification = Notification.deserialize(
            {**self.serialized, "timeout": 0}, **kwargs
        )


class CachedNotifications(Notifications):
    """A service to manage the cached notifications."""

    @Signal
    def clear_all(self) -> None:
        """Signal emitted when notifications are emptied."""

    @Signal
    def cached_notification_added(self, notification: CachedNotification) -> None:
        """Signal emitted when a notification is cached."""

    @Signal
    def cached_notification_removed(self, notification: CachedNotification) -> None:
        """Signal emitted when a notification is removed from cache."""

    @Property(List[CachedNotification], "readable")
    def cached_notifications(self) -> List[CachedNotification]:
        """Return the cached notifications."""
        return list(self._cached_notifications.values())

    @Property(int, "readable")
    def count(self) -> int:
        """Return the count of notifications."""
        return self._count

    @Property(bool, "read-write", default_value=False)
    def dont_disturb(self) -> bool:
        """Return the pause status."""
        return self._dont_disturb

    def set_dont_disturb(self, value: bool):
        """Set the pause status."""
        self._dont_disturb = value
        self.notify("dont-disturb")

    def __init__(self, **kwargs):
        super().__init__()
        self._cached_notifications: dict[int, CachedNotification] = {}
        self._signal_handlers = {}  # Store signal handlers by notification_id
        self._dont_disturb = False
        self._count = 0
        self._next_cache_id = 1  # Track next available cache ID
        self._cache_write_source: int | None = None
        self._cache_write_lock = threading.Lock()
        self._pending_cache_snapshot: list[dict] | None = None
        self._cache_writer: threading.Thread | None = None
        self._session_start_time = int(
            time.time()
        )  # Track session start time for deduplication

        self.load_cached_notifications()

        super().notification_added.connect(self.on_notification_added)

        # Listen for config changes to prune history if needed
        on_config_change(self._on_config_changed)

    def _on_config_changed(self, new_config, old_config):
        new_notif = new_config.get("notification", {})

        # If ignored apps changed, remove them from history
        if config().has_changed("notification.ignored_apps", old_config):
            ignored_apps = new_notif.get("ignored_apps", [])
            ids_to_remove = [
                cid
                for cid, cnotif in self._cached_notifications.items()
                if cnotif.app_name in ignored_apps
            ]
            for cid in ids_to_remove:
                self.remove_cached_notification(cid)
            if ids_to_remove:
                logger.debug(
                    f"Hot-reload: Removed {len(ids_to_remove)} notifications from ignored apps"
                )

        # If limited apps changed, prune duplicates
        if config().has_changed("notification.limited_apps_history", old_config):
            limited_apps = new_notif.get("limited_apps_history", [])
            for app in limited_apps:
                app_notifs = [
                    (cid, cnotif.timestamp)
                    for cid, cnotif in self._cached_notifications.items()
                    if cnotif.app_name == app
                ]
                if len(app_notifs) > 1:
                    # Sort by timestamp descending and keep only the first (latest)
                    app_notifs.sort(key=lambda x: x[1], reverse=True)
                    for cid, _ in app_notifs[1:]:
                        self.remove_cached_notification(cid)
                    logger.debug(f"Hot-reload: Pruned history for limited app {app}")

    def load_cached_notifications(self) -> dict[int, CachedNotification]:
        """Load cached notifications from a JSON file (deserialization)."""
        from utils.functions import read_json_file

        data = read_json_file(NOTIFICATION_CACHE_FILE) or []

        max_cache_id = 0
        for notification in data:
            try:
                cached_notification = CachedNotification.create_from_dict(notification)
                cache_id = cached_notification.cache_id
                max_cache_id = max(max_cache_id, cache_id)

                handler_id = cached_notification.connect(
                    "removed-from-cache",
                    lambda *args, cid=cache_id: self.remove_cached_notification(
                        notification_id=cid
                    ),
                )
                self._signal_handlers[cache_id] = handler_id
                self._cached_notifications[cache_id] = cached_notification
                self._count += 1
            except Exception as e:
                logger.warning(
                    f"Failed to load a cached notification (might be from an old schema): {e}"
                )

        # Set next cache ID to be higher than any existing ID
        self._next_cache_id = max_cache_id + 1
        self.notify("count")
        return self._cached_notifications

    def _schedule_cache_write(self) -> None:
        if self._cache_write_source is None:
            self._cache_write_source = GLib.timeout_add(300, self._flush_cache_write)

    def _flush_cache_write(self) -> bool:
        self._cache_write_source = None
        try:
            snapshot = [
                notif.serialized for notif in self._cached_notifications.values()
            ]
        except Exception:
            logger.exception("Failed to snapshot notification history")
            return False

        with self._cache_write_lock:
            self._pending_cache_snapshot = snapshot
            if self._cache_writer is None:
                self._cache_writer = threading.Thread(
                    target=self._write_cache_snapshots, name="notification-history"
                )
                self._cache_writer.start()
        return False

    def _write_cache_snapshots(self) -> None:
        while True:
            with self._cache_write_lock:
                snapshot = self._pending_cache_snapshot
                self._pending_cache_snapshot = None
                if snapshot is None:
                    self._cache_writer = None
                    return

            try:
                self._write_cache_snapshot(snapshot)
            except Exception:
                logger.exception("Failed to save notification history")

    @staticmethod
    def _write_cache_snapshot(snapshot: list[dict]) -> None:
        cache_dir = os.path.dirname(NOTIFICATION_CACHE_FILE)
        os.makedirs(cache_dir, exist_ok=True)
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=cache_dir, delete=False
            ) as file:
                temporary_path = file.name
                json.dump(snapshot, file, indent=4)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary_path, NOTIFICATION_CACHE_FILE)
            temporary_path = None
        finally:
            if temporary_path is not None:
                os.unlink(temporary_path)

    def finish_cache_writes(self) -> None:
        """Flush the final history state after the GTK loop has exited."""
        if self._cache_write_source is not None:
            GLib.source_remove(self._cache_write_source)
            self._flush_cache_write()
        with self._cache_write_lock:
            writer = self._cache_writer
        if writer is not None:
            writer.join()

    def clear_all_cached_notifications(self):
        """Empty the notifications with enhanced cache cleanup"""
        # Clean up all cached files before clearing notifications
        from window.notification.notification import cleanup_all_notification_caches

        for cached_notification in self._cached_notifications.values():
            handler_id = self._signal_handlers.pop(cached_notification.cache_id, None)
            if handler_id:
                cached_notification.disconnect(handler_id)

        # Clear all notification caches (icons and images)
        cleanup_all_notification_caches()

        self._cached_notifications = {}
        self._schedule_cache_write()
        self._count = 0
        self._next_cache_id = 1  # Reset cache ID counter
        self.notify("count")
        self.clear_all.emit()

    def on_notification_added(self, service, notification_id: int) -> None:
        """Add a notification to history and cache its display assets."""
        # Don't call super() - we're handling this ourselves

        # Import logger at the top of the function
        notification = self.get_notification_from_id(notification_id)

        if not notification:
            logger.error(
                f"CRITICAL: Failed to get notification with ID {notification_id}"
            )
            return

        # Import here to avoid circular imports
        from window.notification.notification import (
            cache_notification_icon,
            cache_notification_image,
            get_cache_key,
        )

        # Check if this app should be ignored for history (don't cache)
        ignored_apps = config().get("notification.ignored_apps", [])
        if notification.app_name in ignored_apps:
            # Don't cache notifications from ignored apps, but still allow popup display
            logger.debug(
                f"Ignoring notification from {notification.app_name} (in ignore list)"
            )
            return

        # Check for duplicates using both notification ID and timestamp to avoid session restart issues
        existing_notification = None
        current_time = int(time.time())

        for cached_notif in self._cached_notifications.values():
            # Only consider it a duplicate if:
            # 1. Same notification ID AND
            # 2. Notification was cached in the current session (after session start time) AND
            # 3. Notification was cached recently (within last 5 minutes)
            cached_time = getattr(cached_notif, "timestamp", 0)
            is_recent = (current_time - cached_time) < 300  # 5 minutes
            is_current_session = cached_time >= self._session_start_time

            if (
                cached_notif._notification.id == notification.id
                and is_current_session
                and is_recent
            ):
                existing_notification = cached_notif
                break

        if existing_notification:
            logger.debug(
                f"Notification ID {notification.id} already cached in current session, skipping"
            )
            return

        logger.debug(
            f"Caching new notification: ID={notification.id}, App={notification.app_name}, Summary={notification.summary[:50]}..."
        )

        # Handle limited history apps - remove previous notifications from same app
        limited_apps = config().get("notification.limited_apps_history", [])
        if notification.app_name in limited_apps:
            ids_to_remove = [
                cid
                for cid, cnotif in self._cached_notifications.items()
                if cnotif.app_name == notification.app_name
            ]
            for cid in ids_to_remove:
                self.remove_cached_notification(cid)
            logger.debug(
                f"Pruned {len(ids_to_remove)} old notifications for limited app {notification.app_name}"
            )

        # Enforce global max history size (50 notifications max) to prevent memory leak
        MAX_HISTORY = 50
        while len(self._cached_notifications) >= MAX_HISTORY:
            if not self._cached_notifications:
                break
            oldest_id = min(self._cached_notifications.keys())
            self.remove_cached_notification(oldest_id)
            logger.debug(f"History full, pruned oldest notification {oldest_id}")

        cache_id = self._next_cache_id
        self._next_cache_id += 1
        self._count += 1

        cached_notification = CachedNotification(
            notification=notification,
            cache_id=cache_id,
            on_closed=self.do_handle_notification_closed,
            on_action_invoked=self.do_handle_notification_action_invoke,
        )
        # Initialize cache metadata (will be populated below)
        cached_notification.cache_metadata = {
            "app_icon_cache_key": None,
            "notification_image_cache_key": None,
            "has_cached_image": False,
            "cache_timestamp": int(time.time()),
        }

        handler_id = cached_notification.connect(
            "removed-from-cache",
            lambda *args, cid=cache_id: self.remove_cached_notification(
                notification_id=cid
            ),
        )
        self._signal_handlers[cache_id] = handler_id
        self._cached_notifications[cache_id] = cached_notification

        self._schedule_cache_write()

        try:
            if notification.app_icon:
                try:
                    app_icon_cache_key = get_cache_key(
                        notification.app_icon, (64, 64), notification.app_name
                    )
                    cache_notification_icon(
                        notification.app_icon, (64, 64), notification.app_name
                    )
                    cached_notification.cache_metadata["app_icon_cache_key"] = (
                        app_icon_cache_key
                    )
                except Exception as e:
                    logger.warning(
                        f"Failed to cache app icon for notification {cache_id}: {e}"
                    )

            image_pixbuf = getattr(notification, "image_pixbuf", None)
            if image_pixbuf:
                _, image_key = cache_notification_image(
                    notification.id, image_pixbuf, (128, 128)
                )
                cached_notification.cache_metadata["notification_image_cache_key"] = (
                    image_key
                )
                cached_notification.cache_metadata["has_cached_image"] = bool(image_key)
        except Exception:
            logger.exception(f"Failed to cache assets for notification {cache_id}")

        # Always emit signals regardless of caching success
        self.notify("count")
        self.emit("cached-notification-added", cached_notification)

        logger.debug(
            f"Successfully processed notification: Cache ID={cache_id}, Total cached={len(self._cached_notifications)}"
        )

    def remove_cached_notification(self, notification_id: int):
        """Remove the notification of given id with enhanced cache cleanup"""
        if notification_id in self._cached_notifications:
            cached_notification = self._cached_notifications.pop(notification_id)

            # Enhanced cache cleanup using stored metadata
            if hasattr(cached_notification, "cache_metadata"):
                cache_metadata = cached_notification.cache_metadata

                # Clean up specific cached files using stored keys
                from window.notification.notification import (
                    cleanup_notification_specific_caches,
                )

                cleanup_notification_specific_caches(
                    app_icon_source=cached_notification.app_icon,
                    notification_image_cache_key=cache_metadata.get(
                        "notification_image_cache_key"
                    ),
                )

            self._schedule_cache_write()  # Update JSON (debounced)
            self._count -= 1
            self.notify("count")

            # Get the stored signal handler ID and disconnect it
            handler_id = self._signal_handlers.pop(notification_id, None)
            if handler_id:
                cached_notification.disconnect(handler_id)

            # Emit signal to notify UI that notification was removed
            self.emit("cached-notification-removed", cached_notification)

    def toggle_dnd(self):
        self.set_dont_disturb(not self.dont_disturb)
