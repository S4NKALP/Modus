import ctypes
import os

from fabric.utils import get_relative_path

_so_path = get_relative_path("app-capture/builddir/libappcapture.so")
if os.path.isfile(_so_path):
    ctypes.CDLL(_so_path)

# gi.require_version("AppCapture", "1.0")
from collections import OrderedDict, deque

import cairo
from fabric.utils import Gdk, GdkPixbuf, GLib, logger
from fabric.widgets.box import Box
from fabric.widgets.eventbox import EventBox
from fabric.widgets.image import Image
from fabric.widgets.label import Label
from fabric.widgets.overlay import Overlay
from fabric.widgets.wayland import WaylandWindow as Window
from gi.repository import AppCapture

from services.config import config, on_config_change
from services.modus import close_window, focus_window, get_active_window, get_clients
from utils.functions import is_special_workspace
from utils.icon_resolver import IconResolver

_INITIAL_CAPTURE_LIMIT = 4


class _SwitcherItem:
    __slots__ = (
        "address",
        "app_icon",
        "badge_box",
        "badge_label",
        "button",
        "header_box",
        "item_box",
        "name_label",
        "overlay",
        "preview_image",
    )

    def __init__(
        self,
        button,
        item_box,
        header_box,
        app_icon,
        name_label,
        preview_image,
        overlay,
        badge_box,
        badge_label,
        address,
    ):
        self.button = button
        self.item_box = item_box
        self.header_box = header_box
        self.app_icon = app_icon
        self.name_label = name_label
        self.preview_image = preview_image
        self.overlay = overlay
        self.badge_box = badge_box
        self.badge_label = badge_label
        self.address = address


class ApplicationSwitcher(Window):
    def __init__(self, **kwargs):
        super().__init__(
            name="application-switcher",
            title="modus-switcher",
            layer="top",
            anchor="center",
            keyboard_mode="exclusive",
            visible=False,
            **kwargs,
        )

        self.icon_resolver = IconResolver()
        self.windows: list[dict] = []
        self.current_index = 0
        self._prev_index = -1
        self.icon_size = 80
        self._pixbuf_cache: OrderedDict = OrderedDict()
        self._items: list[_SwitcherItem] = []
        self._pending_close = None
        self._capture: AppCapture.Capture | None = None
        self._addr_to_idx: dict[str, int] = {}
        self._capture_queue: deque[str] = deque()
        self._initial_captures: set[str] = set()
        self._capture_sources: dict[str, int] = {}
        self._capture_pump_id = 0
        self._fade_id = 0
        self._switcher_open = False
        self._row_boxes: list[Box] = []

        on_config_change(self._on_config_changed)

        self.view = Box(
            name="app-switcher-view",
            orientation="v",
            spacing=8,
            h_align="center",
            v_align="center",
        )
        self.view.get_style_context().add_class("app-switcher-view")

        container = Box(
            name="app-switcher-container",
            orientation="v",
            h_align="center",
            v_align="center",
            children=[self.view],
        )
        self.add(container)

        self.connect("key-press-event", self.on_key_press)
        self.connect("key-release-event", self.on_key_release)

        self.show_all()
        self.set_visible(False)

    def _on_config_changed(self, new_config, old_config):
        preview_changed = config().has_changed("switcher.live_preview", old_config)
        if (
            config().has_changed("panel.hide_special_workspace", old_config)
            or preview_changed
        ):
            if preview_changed:
                for item in self._items:
                    item.button.destroy()
                self._items.clear()
            if self._switcher_open:
                self._rebuild()

    def show_switcher(self) -> None:
        if not config().get("switcher.window_switcher", True):
            return
        self._switcher_open = True
        self._rebuild()
        if not self.windows:
            self.hide_switcher()
            return

        self._stop_fade()
        self.set_opacity(0.0)
        self.show()
        self.ungrab_keyboard()
        self.grab_keyboard()
        self._fade_id = GLib.timeout_add(16, self._fade_in)

    def _fade_in(self):
        current = self.get_opacity()
        if current >= 1.0:
            self._fade_id = 0
            return False
        self.set_opacity(min(1.0, current + 0.15))
        return True

    def _stop_fade(self) -> None:
        if self._fade_id:
            GLib.source_remove(self._fade_id)
            self._fade_id = 0

    def hide_switcher(self) -> None:
        self._switcher_open = False
        self._stop_fade()
        self._stop_captures()
        self.ungrab_keyboard()
        self.hide()
        for item in self._items:
            if item.preview_image is not None:
                item.preview_image.clear()
        if self._pending_close is not None:
            close_window(self._pending_close)
            self._pending_close = None

    def _get_pixbuf(self, class_name: str) -> GdkPixbuf.Pixbuf | None:
        key = (class_name, self.icon_size)
        if key in self._pixbuf_cache:
            self._pixbuf_cache.move_to_end(key)
            return self._pixbuf_cache[key]

        if len(self._pixbuf_cache) > 128:
            self._pixbuf_cache.popitem(last=False)

        pixbuf = self.icon_resolver.get_icon_pixbuf(class_name, self.icon_size)
        if not pixbuf:
            pixbuf = self.icon_resolver.get_icon_pixbuf(
                "application-x-executable-symbolic", self.icon_size
            )
        if pixbuf:
            self._pixbuf_cache[key] = pixbuf
        return pixbuf

    def _create_item(self) -> _SwitcherItem:
        use_preview = config().get("switcher.live_preview", True)

        if use_preview:
            app_icon = Image(name="app-switcher-app-icon")
            name_label = Label(
                label="",
                name="app-switcher-item-label",
                h_align="start",
                v_align="center",
                ellipsize="end",
            )
            name_label.set_max_width_chars(25)

            header_box = Box(
                name="app-switcher-header-box",
                orientation="h",
                spacing=8,
                children=[app_icon, name_label],
                h_align="center",
                v_align="center",
            )

            preview_image = Image(name="app-switcher-preview")
            preview_box = Box(
                name="app-switcher-preview-box",
                children=[preview_image],
                h_align="center",
                v_align="center",
            )

            item_box = Box(
                name="app-switcher-item",
                orientation="v",
                h_align="center",
                v_align="center",
                spacing=8,
                children=[header_box, preview_box],
            )
            item_box.set_size_request(300, 210)
            app_icon_ref = app_icon
            preview_image_ref = preview_image
            name_label_ref = name_label

            overlay = Overlay(child=item_box)
            event_child = overlay

        else:
            image = Image()
            overlay = Overlay(child=image)
            icon_box = Box(
                name="app-switcher-icon-box",
                children=[overlay],
                h_align="center",
                v_align="center",
            )
            name_label = Label(
                label="",
                name="app-switcher-item-label",
                h_align="center",
                ellipsize="end",
            )
            name_label.set_max_width_chars(25)
            item_box = Box(
                name="app-switcher-item",
                orientation="v",
                h_align="center",
                v_align="center",
                spacing=2,
                children=[icon_box, name_label],
            )
            item_box.set_size_request(100, -1)
            app_icon_ref = image
            preview_image_ref = None
            name_label_ref = name_label

            event_child = item_box

        event_box = EventBox(
            name="app-switcher-button",
            child=event_child,
            events=["button-press-event"],
            can_focus=False,
        )
        event_box.connect("button-press-event", self._on_item_clicked)
        event_box.connect("enter-notify-event", self._on_item_enter)
        event_box.connect("leave-notify-event", self._on_item_leave)

        event_box.show_all()

        return _SwitcherItem(
            button=event_box,
            item_box=item_box,
            header_box=None,
            app_icon=app_icon_ref,
            name_label=name_label_ref,
            preview_image=preview_image_ref,
            overlay=overlay,
            badge_box=None,
            badge_label=None,
            address=None,
        )

    def _clear_states(self):
        for item in self._items:
            item.button.remove_style_class("hovered")
            item.button.remove_style_class("selected")
            item.name_label.set_opacity(0.0)

    def _rebuild(self) -> None:
        self._stop_captures()
        self._addr_to_idx.clear()
        try:
            self._prev_index = -1
            self._clear_states()

            clients = get_clients()
            if not clients:
                self.windows = []
                for item in self._items:
                    item.button.set_visible(False)
                    if item.preview_image is not None:
                        item.preview_image.clear()
                return

            hide_special = config().get("panel.hide_special_workspace", True)
            filtered = []
            for c in clients:
                if c.get("hidden", False):
                    continue
                if hide_special and is_special_workspace(c):
                    continue
                filtered.append(c)

            active = get_active_window()
            active_addr = active.get("address") if active else None

            self.windows = [
                {
                    "address": w["address"],
                    "class": w.get("class") or "Unknown",
                    "workspace_id": w.get("workspace", {}).get("id"),
                }
                for w in filtered
            ]

            self.current_index = 0
            if active_addr:
                idx = next(
                    (
                        i
                        for i, w in enumerate(self.windows)
                        if w["address"] == active_addr
                    ),
                    0,
                )
                self.current_index = idx

            use_preview = config().get("switcher.live_preview", True)

            display = Gdk.Display.get_default()
            monitor = display.get_primary_monitor() if display else None
            geometry = monitor.get_geometry() if monitor else None
            display_width = geometry.width if geometry else 1920

            item_width = 316 if use_preview else 100
            items_per_row = max(1, int(display_width * 0.85) // item_width)
            items_per_row = min(items_per_row, max(1, len(self.windows)))

            while len(self._items) < len(self.windows):
                item = self._create_item()
                self._items.append(item)

            num_required_rows = (
                (len(self.windows) + items_per_row - 1) // items_per_row
                if self.windows
                else 0
            )
            while len(self._row_boxes) < num_required_rows:
                row = Box(orientation="h", spacing=8, h_align="center")
                self._row_boxes.append(row)
                self.view.add(row)
                row.show()

            for i, row in enumerate(self._row_boxes):
                row.set_visible(i < num_required_rows)

            visible_count = 0
            for i, item in enumerate(self._items):
                visible = i < len(self.windows)
                item.button.set_visible(visible)

                if not visible:
                    if item.preview_image is not None:
                        item.preview_image.clear()
                    item.button.remove_style_class("hovered")
                    continue

                row_idx = visible_count // items_per_row
                target_row = self._row_boxes[row_idx]

                parent = item.button.get_parent()
                if parent != target_row:
                    if parent:
                        parent.remove(item.button)
                    target_row.add(item.button)

                visible_count += 1

            for i, item in enumerate(self._items[: len(self.windows)]):
                win = self.windows[i]
                item.address = win["address"]

                if item.preview_image is not None:
                    pixbuf = self.icon_resolver.get_icon_pixbuf(
                        win["class"].lower(), 24
                    )
                    if not pixbuf:
                        pixbuf = self.icon_resolver.get_icon_pixbuf(
                            "application-x-executable-symbolic", 24
                        )
                    if pixbuf:
                        item.app_icon.set_from_pixbuf(pixbuf)
                    item.preview_image.clear()
                else:
                    pixbuf = self._get_pixbuf(win["class"].lower())
                    if pixbuf:
                        item.app_icon.set_from_pixbuf(pixbuf)

                item.name_label.set_text(win["class"])

                ws_id = win["workspace_id"]
                if ws_id is not None:
                    if item.badge_box is None:
                        badge_label = Label(
                            label=str(ws_id),
                            name="app-switcher-workspace-badge-text",
                        )
                        badge_box = Box(
                            name="app-switcher-workspace-badge",
                            children=[badge_label],
                            h_align="end",
                            v_align="end",
                        )
                        item.overlay.add_overlay(badge_box)
                        item.badge_box = badge_box
                        item.badge_label = badge_label
                    else:
                        item.badge_label.set_text(str(ws_id))
                    item.badge_box.set_visible(True)
                else:
                    if item.badge_box is not None:
                        item.badge_box.set_visible(False)

            self._update_selection()
            self._addr_to_idx = {w["address"]: i for i, w in enumerate(self.windows)}

            use_preview = config().get("switcher.live_preview", True)
            if use_preview and self._switcher_open and self._addr_to_idx:
                self._capture_queue.extend(self._addr_to_idx)
                self._capture_pump_id = GLib.idle_add(self._pump_capture_queue)
        except Exception:
            logger.exception("Failed to build switcher")

    def on_key_press(self, _, event):
        try:
            return self._on_key_press_impl(_, event)
        except Exception:
            logger.exception("on_key_press error")
            return False

    def _on_key_press_impl(self, _, event):
        keyval = event.keyval
        state = event.state
        name = Gdk.keyval_name(keyval)

        if not self.windows:
            return False

        if keyval == Gdk.KEY_Escape:
            self.hide_switcher()
            return True

        if name in ("Tab", "ISO_Left_Tab", "KP_Tab"):
            if state & Gdk.ModifierType.SHIFT_MASK or name == "ISO_Left_Tab":
                self.current_index = (self.current_index - 1) % len(self.windows)
            else:
                self.current_index = (self.current_index + 1) % len(self.windows)
            self._update_selection()
            return True

        if keyval in (Gdk.KEY_Right, Gdk.KEY_l):
            self.current_index = (self.current_index + 1) % len(self.windows)
            self._update_selection()
            return True

        if keyval in (Gdk.KEY_Left, Gdk.KEY_h):
            self.current_index = (self.current_index - 1) % len(self.windows)
            self._update_selection()
            return True

        if keyval in (Gdk.KEY_Delete, Gdk.KEY_BackSpace):
            self._close_selected()
            return True

        return False

    def on_key_release(self, _, event):
        keyval = event.keyval
        if keyval in (Gdk.KEY_Alt_L, Gdk.KEY_Alt_R):
            self._activate_selected()
            self.hide_switcher()
            return True
        return False

    def _update_selection(self):
        try:
            if self._prev_index >= 0 and self._prev_index < len(self._items):
                prev = self._items[self._prev_index]
                prev.button.remove_style_class("selected")
                prev.name_label.set_opacity(0.0)

            if self.current_index < len(self._items):
                curr = self._items[self.current_index]
                curr.button.add_style_class("selected")
                curr.name_label.set_opacity(1.0)

            self._prev_index = self.current_index
        except Exception:
            logger.exception("_update_selection error")

    def _activate_selected(self):
        if not self.windows or self.current_index >= len(self.windows):
            return
        address = self.windows[self.current_index]["address"]
        if address:
            focus_window(address)

    def _close_selected(self):
        try:
            self._close_selected_impl()
        except Exception:
            logger.exception("_close_selected error")

    def _close_selected_impl(self):
        if not self.windows or self.current_index >= len(self.windows):
            return

        idx = self.current_index
        self._pending_close = self.windows[idx]["address"]

        item = self._items.pop(idx)
        item.button.destroy()

        self.windows.pop(idx)
        self._addr_to_idx = {w["address"]: i for i, w in enumerate(self.windows)}

        if not self.windows:
            self.hide_switcher()
            return

        if idx < self.current_index:
            self.current_index -= 1
        elif self.current_index >= len(self.windows):
            self.current_index = len(self.windows) - 1

        self._prev_index = -1
        self._update_selection()

    def _on_item_clicked(self, event_box, _event):
        for i, item in enumerate(self._items):
            if item.button == event_box:
                self.current_index = i
                break
        self._activate_selected()
        self.hide_switcher()
        return True

    def _on_item_enter(self, event_box, _event):
        event_box.add_style_class("hovered")
        return False

    def _on_item_leave(self, event_box, _event):
        event_box.remove_style_class("hovered")
        return False

    def _can_capture(self, address: str) -> bool:
        return (
            self._switcher_open
            and address in self._addr_to_idx
            and config().get("switcher.live_preview", True)
        )

    def _stop_captures(self) -> None:
        if self._capture_pump_id:
            GLib.source_remove(self._capture_pump_id)
            self._capture_pump_id = 0
        for source_id in self._capture_sources.values():
            GLib.source_remove(source_id)
        self._capture_sources.clear()
        self._capture_queue.clear()
        self._initial_captures.clear()
        if self._capture is not None:
            self._capture.cancel_all()

    def _capture_finished(self, address: str) -> None:
        self._initial_captures.discard(address)
        if self._capture_queue and not self._capture_pump_id:
            self._capture_pump_id = GLib.idle_add(self._pump_capture_queue)

    def _schedule_capture(
        self, address: str, delay: int, wait_for_damage: bool
    ) -> None:
        def _capture_next() -> bool:
            self._capture_sources.pop(address, None)
            if self._capture is not None and self._can_capture(address):
                self._capture.capture_by_handle(address, 300, 168, wait_for_damage)
            return False

        self._capture_sources[address] = GLib.timeout_add(delay, _capture_next)

    def _on_frame_ready(self, _capture, addr, data, width, height, stride):
        address = addr if addr.startswith("0x") else f"0x{addr}"
        self._capture_finished(address)
        if not self._can_capture(address):
            return
        try:
            idx = self._addr_to_idx[address]
            raw = bytearray(data.get_data())
            surface = cairo.ImageSurface.create_for_data(
                raw, cairo.FORMAT_ARGB32, width, height, stride
            )
            pixbuf = Gdk.pixbuf_get_from_surface(surface, 0, 0, width, height)
            item = self._items[idx]
            if item.preview_image is not None and pixbuf:
                item.preview_image.set_from_pixbuf(pixbuf)
        except Exception:
            logger.exception("_on_frame_ready error")

        delay = config().get("switcher.live_preview_delay_ms", 200)
        self._schedule_capture(address, max(1, delay), wait_for_damage=True)

    def destroy(self) -> None:
        from services.config import off_config_change

        self._switcher_open = False
        self._stop_fade()
        self._stop_captures()
        off_config_change(self._on_config_changed)
        if self._capture is not None:
            self._capture.disconnect_by_func(self._on_frame_ready)
            self._capture.disconnect_by_func(self._on_frame_failed)
        super().destroy()

    def _on_frame_failed(self, _capture, addr, reason):
        address = addr if addr.startswith("0x") else f"0x{addr}"
        self._capture_finished(address)
        logger.debug(f"AppCapture frame-failed for {address}: {reason}")
        if self._can_capture(address) and reason != "no_export_manager":
            self._schedule_capture(address, 1000, wait_for_damage=False)

    def _pump_capture_queue(self) -> bool:
        self._capture_pump_id = 0
        if not self._capture_queue or not self._switcher_open:
            return False
        if self._capture is None:
            try:
                capture = AppCapture.Capture()
                capture.connect("frame-ready", self._on_frame_ready)
                capture.connect("frame-failed", self._on_frame_failed)
                self._capture = capture
            except Exception:
                self._capture_queue.clear()
                logger.exception("Failed to initialize switcher previews")
                return False
        while (
            self._capture_queue and len(self._initial_captures) < _INITIAL_CAPTURE_LIMIT
        ):
            address = self._capture_queue.popleft()
            if self._can_capture(address):
                self._initial_captures.add(address)
                self._capture.capture_by_handle(address, 300, 168, False)
        return False

    def grab_keyboard(self):
        try:
            display = Gdk.Display.get_default()
            seat = display.get_default_seat()
            window = self.get_window()
            status = seat.grab(
                window, Gdk.SeatCapabilities.KEYBOARD, False, None, None, None
            )
            if status != Gdk.GrabStatus.SUCCESS:
                logger.warning(f"Keyboard grab failed: {status}")
        except Exception:
            logger.exception("Failed to grab keyboard")

    def ungrab_keyboard(self):
        try:
            display = Gdk.Display.get_default()
            seat = display.get_default_seat()
            seat.ungrab()
        except Exception:
            logger.exception("Failed to ungrab keyboard")
