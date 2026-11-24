"""Global Menu Service — event-driven, persistent importer architecture."""

import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Optional, Union

from fabric.core.service import Property, Service, Signal
from fabric.utils import (
    Gio,
    GLib,
    idle_add,
    logger,
    os,
)

from services.modus import get_active_window
from window.globalmenu.dbusmenu import DBusMenuClient, DBusMenuItem, _get_bus
from window.globalmenu.environment import setup_global_menu_environment
from window.globalmenu.gtkmenu import ActionMenuClient, GtkMenuClient
from window.globalmenu.registrar import Registrar
from window.globalmenu.xwayland import get_window_menu

_NODE_NAME_RE = re.compile(r'<node name="([^"]+)"')

_DBUS_TIMEOUT_INTROSPECT = 250
_DBUS_TIMEOUT_PID = 200
_DBUS_TIMEOUT_FAST = 100
_PROBE_BUDGET = 0.5
_PROBE_BUDGET_FRESH = 1.0
_MAX_PROBE_PATHS = 12
_NO_MENU_TTL = 15.0
_NO_MENU_FRESH_TTL = 4.0
_NO_MENU_APP_AGE = 10.0

_MAX_ACTION_MENU_ITEMS = 64
_MAX_DISCOVERY_WORKERS = 2
_MAX_WINDOW_IMPORTERS = 32

_DE_NAMESPACES = [
    "xfce",
    "mate",
    "kde",
    "gnome",
    "enlightenment",
    "pantheon",
    "elementary",
    "budgie",
    "deepin",
]

_MenuClient = Union[DBusMenuClient, GtkMenuClient, ActionMenuClient]


class _IntrospectionCache:
    """Caches DBus Introspect XML per service+path to avoid redundant round-trips."""

    def __init__(self):
        self._cache: dict[str, str] = {}
        self._dead: set[str] = set()
        self._lock = threading.Lock()

    def get(self, service: str, path: str, bus, timeout: int) -> str:
        if not path or not GLib.Variant.is_object_path(path):
            return ""
        key = f"{service}:{path}"
        with self._lock:
            if key in self._dead:
                return ""
            cached = self._cache.get(key)
            if cached is not None:
                return cached
        xml = _dbus_introspect(bus, service, path, timeout)
        with self._lock:
            if xml:
                self._cache[key] = xml
            else:
                self._dead.add(key)
        return xml

    def invalidate(self, service: str):
        prefix = f"{service}:"
        with self._lock:
            self._cache = {
                k: v for k, v in self._cache.items() if not k.startswith(prefix)
            }
            self._dead = {k for k in self._dead if not k.startswith(prefix)}


@dataclass
class AppServiceInfo:
    service_name: str
    object_path: str = ""
    pid: int = 0
    executable: str = ""
    wm_class: str = ""
    app_id: str = ""
    importer: Optional[_MenuClient] = None
    connected_signals: bool = False
    first_seen: float = 0.0


def _resolve_executable(pid: int) -> str:
    try:
        return os.path.realpath(f"/proc/{pid}/exe")
    except Exception as e:
        logger.warning(
            f"[service] return os.path.realpath(f'/proc/(pid)/exe') failed: {e}"
        )
        return ""


def _dbus_introspect(bus, service: str, path: str, timeout: int) -> str:
    if not path or not GLib.Variant.is_object_path(path):
        return ""
    try:
        res = bus.call_sync(
            service,
            path,
            "org.freedesktop.DBus.Introspectable",
            "Introspect",
            None,
            GLib.VariantType("(s)"),
            Gio.DBusCallFlags.NONE,
            timeout,
            None,
        )
        return res.get_child_value(0).get_string() if res else ""
    except Exception as e:
        logger.debug(f"[service] introspect {service}:{path} failed: {e}")
        return ""


def _dbus_get_pid(bus, service: str, timeout: int) -> int:
    try:
        res = bus.call_sync(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "GetConnectionUnixProcessID",
            GLib.Variant("(s)", (service,)),
            GLib.VariantType("(u)"),
            Gio.DBusCallFlags.NONE,
            timeout,
            None,
        )
        return res.get_child_value(0).get_uint32() if res else 0
    except Exception as e:
        logger.debug(f"[service] GetConnectionUnixProcessID for {service} failed: {e}")
        return 0


class GlobalMenuService(Service):
    """Service that extracts and provides application menus for the global menu bar."""

    @Signal
    def menu_changed(self, menu_items: object) -> None: ...

    @Signal
    def active_app_changed(self, app_name: str, wm_class: str) -> None: ...

    @Property(object, flags="read-write")
    def current_menu(self) -> Optional[list[DBusMenuItem]]:
        return self._current_menu

    def __init__(self):
        super().__init__()
        self._current_menu: Optional[list[DBusMenuItem]] = None
        self._current_app: str = ""
        self._current_wm_class: str = ""
        self._current_pid: int = 0
        self._current_address = ""
        self._current_importer: _MenuClient | None = None
        self._focused_importers: OrderedDict[tuple[int, str], _MenuClient] = (
            OrderedDict()
        )

        self._service_registry: dict[str, AppServiceInfo] = {}
        self._window_importers: OrderedDict[tuple[str, str], _MenuClient] = (
            OrderedDict()
        )
        self._pid_to_service: dict[int, str] = {}
        self._pid_first_seen: dict[int, float] = {}

        self._introspection_cache = _IntrospectionCache()
        self._no_menu_until: dict[str, float] = {}
        self._no_menu_until_app: dict[int, float] = {}

        self._extraction_seq = 0
        self._pending_discovery: tuple[str, int, int, str | None] | None = None
        self._discovery_workers = 0
        self._discovering_pids: set[int] = set()

        self._registry_lock = threading.Lock()
        self._state_lock = threading.Lock()

        Registrar.get_instance().start()
        self._subscribe_name_owner_changed()
        threading.Thread(target=self._setup_environment, daemon=True).start()
        threading.Thread(target=self._scan_initial_services, daemon=True).start()

        logger.info("[GlobalMenuService] Initialized event-driven registry")

    def _subscribe_name_owner_changed(self):
        try:
            bus = _get_bus()
            bus.signal_subscribe(
                "org.freedesktop.DBus",
                "org.freedesktop.DBus",
                "NameOwnerChanged",
                "/org/freedesktop/DBus",
                None,
                Gio.DBusCallFlags.NONE,
                self._on_name_owner_changed,
            )
            logger.debug("[GlobalMenuService] Subscribed to NameOwnerChanged")
        except Exception as e:
            logger.error(
                f"[GlobalMenuService] Failed to subscribe NameOwnerChanged: {e}"
            )

    def _on_name_owner_changed(
        self,
        _connection,
        _sender_name,
        _object_path,
        _interface_name,
        _signal_name,
        parameters,
    ):
        try:
            name, old_owner, new_owner = parameters.unpack()
        except Exception as e:
            logger.warning(
                f"[service] name, old_owner, new_owner = parameters.unpack() failed: {e}"
            )
            return

        if not name or name == "org.freedesktop.DBus":
            return

        if old_owner:
            self._on_service_disappeared(name)
        if new_owner and not name.startswith(":"):
            threading.Thread(
                target=self._on_service_appeared,
                args=(name,),
                daemon=True,
            ).start()

    def _on_service_appeared(self, service_name: str):
        try:
            bus = _get_bus()
            pid = _dbus_get_pid(bus, service_name, _DBUS_TIMEOUT_FAST)
            if pid <= 0:
                return
            executable = _resolve_executable(pid)
            self._register_new_service(service_name, pid, executable)
            self._introspection_cache.invalidate(service_name)
            logger.debug(
                f"[GlobalMenuService] Registered new service: {service_name} pid={pid}"
            )
        except Exception as e:
            logger.debug(
                f"[GlobalMenuService] Failed to register new service {service_name}: {e}"
            )

    def _on_service_disappeared(self, service_name: str):
        with self._registry_lock:
            entry = self._service_registry.pop(service_name, None)
            if entry and self._pid_to_service.get(entry.pid) == service_name:
                self._pid_to_service.pop(entry.pid, None)
            importers = [
                self._window_importers.pop(key)
                for key in tuple(self._window_importers)
                if key[0] == service_name
            ]
            if entry and entry.importer:
                importers.append(entry.importer)
            for importer in importers:
                if not isinstance(importer, DBusMenuClient):
                    continue
                try:
                    importer.disconnect_signals()
                except Exception as e:
                    logger.warning(
                        f"[service] entry.importer.disconnect_signals() failed: {e}"
                    )

        if entry is not None or importers:
            self._introspection_cache.invalidate(service_name)

        with self._state_lock:
            for key, importer in tuple(self._focused_importers.items()):
                if importer.service_name == service_name:
                    self._focused_importers.pop(key)
            if self._current_importer not in importers:
                return
            seq = self._extraction_seq

        self._emit_menu_changed([], seq, None)

        logger.debug(
            f"[GlobalMenuService] Cleaned up disappeared service: {service_name}"
        )

    def _setup_environment(self):
        setup_global_menu_environment()

    def _resolve_current_importer(self) -> tuple[_MenuClient | None, int]:
        with self._state_lock:
            return self._current_importer, self._current_pid

    def forget_window(self, address: str):
        address = address.removeprefix("0x")
        with self._state_lock:
            for key in tuple(self._focused_importers):
                if key[1].removeprefix("0x") == address:
                    self._focused_importers.pop(key)

    def _register_new_service(
        self, service_name: str, pid: int, executable: str = ""
    ) -> None:
        """Add a newly discovered service to the registry if not already present."""
        with self._registry_lock:
            if service_name in self._service_registry:
                return
            self._service_registry[service_name] = AppServiceInfo(
                service_name=service_name,
                pid=pid,
                executable=executable,
                first_seen=time.monotonic(),
            )
            if pid:
                self._pid_to_service.setdefault(pid, service_name)

    def update_active_window(self, app_name: str, wm_class: str):
        data = get_active_window()
        target_pid = data.get("pid", 0)
        address = data.get("address", "")
        xwayland_address = address if data.get("xwayland") else None
        wm_class = data.get("class", wm_class)

        with self._state_lock:
            if (target_pid, address, wm_class) == (
                self._current_pid,
                self._current_address,
                self._current_wm_class,
            ):
                return

            if target_pid:
                self._pid_first_seen.setdefault(target_pid, time.monotonic())
            self._current_app = app_name
            self._current_wm_class = wm_class
            self._current_pid = target_pid
            self._current_address = address
            self._current_menu = None
            self._current_importer = None
            self._extraction_seq += 1
            seq = self._extraction_seq
            self._pending_discovery = None
            key = (target_pid, address)
            importer = self._focused_importers.get(key)

        self.active_app_changed(app_name, wm_class)
        if importer is None and target_pid and xwayland_address is None:
            importer = self._find_registry(wm_class, target_pid)
        cached_menu = importer.get_cached_layout() if importer else None
        if cached_menu:
            self._emit_menu_changed(cached_menu, seq, importer)
            if xwayland_address is None:
                return
        else:
            self.menu_changed([])

        if not target_pid:
            return

        with self._state_lock:
            self._pending_discovery = (wm_class, target_pid, seq, xwayland_address)
            if self._discovery_workers < _MAX_DISCOVERY_WORKERS:
                self._discovery_workers += 1
                threading.Thread(target=self._run_discovery, daemon=True).start()

    def _run_discovery(self):
        while True:
            with self._state_lock:
                request = self._pending_discovery
                if request is None or request[1] in self._discovering_pids:
                    self._discovery_workers -= 1
                    return
                wm_class, target_pid, seq, xwayland_address = request
                self._pending_discovery = None
                self._discovering_pids.add(target_pid)

            try:
                importer = (
                    self._find_xwayland_menu(target_pid, xwayland_address)
                    if xwayland_address
                    else None
                )
                if importer is None:
                    importer = self._discover_dbus_client(wm_class, target_pid)
                items = importer.get_layout() if importer else []
                idle_add(self._emit_menu_changed, items or [], seq, importer, True)
            except Exception:
                logger.exception(
                    f"[GlobalMenuService] Discovery failed for '{wm_class}'"
                )
            finally:
                with self._state_lock:
                    self._discovering_pids.discard(target_pid)

    def _find_xwayland_menu(self, pid: int, address: str) -> _MenuClient | None:
        metadata = get_window_menu(pid)
        if metadata is None or get_active_window().get("address") != address:
            return None

        window_id, endpoint = metadata
        registration = Registrar.get_instance().get_menu_for_window(window_id)
        candidates = [endpoint] if endpoint else []
        if registration:
            candidates.append((registration.bus_name, registration.object_path))

        for service, path in dict.fromkeys(candidates):
            # Resolve well-known names once so a cached importer cannot follow
            # a name that is subsequently taken over by another process.
            if not service.startswith(":"):
                service = self._resolve_unique_name(service)
                if not service or not service.startswith(":"):
                    continue
            key = (service, path)
            with self._registry_lock:
                cached = self._window_importers.get(key)
                if cached is not None:
                    self._window_importers.move_to_end(key)
                    return cached

            for client_type in (DBusMenuClient, GtkMenuClient):
                importer = client_type(service, path)
                if not importer.get_layout():
                    continue
                with self._registry_lock:
                    cached = self._window_importers.get(key)
                    if cached is not None:
                        return cached
                    self._window_importers[key] = importer
                    self._connect_importer_signals(
                        AppServiceInfo(service_name=service, importer=importer)
                    )
                    if len(self._window_importers) > _MAX_WINDOW_IMPORTERS:
                        _, evicted = self._window_importers.popitem(last=False)
                        with self._state_lock:
                            for key, cached in tuple(self._focused_importers.items()):
                                if cached is evicted:
                                    self._focused_importers.pop(key)
                        if isinstance(evicted, DBusMenuClient):
                            evicted.disconnect_signals()
                return importer
        return None

    def _connect_importer_signals(self, entry: AppServiceInfo):
        if entry.connected_signals or not isinstance(entry.importer, DBusMenuClient):
            return

        importer = entry.importer

        def on_layout_updated(parent_id, _revision):
            threading.Thread(
                target=self._handle_layout_updated,
                args=(importer, parent_id),
                daemon=True,
            ).start()

        def on_items_updated(updated_props, removed_props):
            self._handle_items_updated(importer, updated_props, removed_props)

        importer.connect_signals(
            on_layout_updated=on_layout_updated,
            on_items_updated=on_items_updated,
        )
        entry.connected_signals = True

    def _handle_layout_updated(self, importer: DBusMenuClient, parent_id: int):
        if importer.update_layout(parent_id) is not None:
            if importer.get_cached_layout() is None:
                importer.get_layout()
            self._publish_importer_update(importer)

    def _handle_items_updated(
        self,
        importer: DBusMenuClient,
        updated_props: list[tuple[int, dict]],
        removed_props: list[tuple[int, list[str]]],
    ):
        if importer.apply_items_update(updated_props, removed_props) is not None:
            self._publish_importer_update(importer)

    def _publish_importer_update(self, importer: DBusMenuClient):
        with self._state_lock:
            if importer is not self._current_importer:
                return
            seq = self._extraction_seq
        idle_add(self._emit_importer_update, importer, seq)

    def _emit_importer_update(self, importer: DBusMenuClient, seq: int):
        with self._state_lock:
            if importer is not self._current_importer or seq != self._extraction_seq:
                return False
        items = importer.get_cached_layout()
        if items is not None:
            self._emit_menu_changed(items, seq, importer)
        return False

    def _scan_initial_services(self):
        try:
            bus = _get_bus()
            res = bus.call_sync(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus",
                "ListNames",
                None,
                GLib.VariantType("(as)"),
                Gio.DBusCallFlags.NONE,
                _DBUS_TIMEOUT_PID,
                None,
            )
            if not res:
                return
            names = res.get_child_value(0).unpack()
            for name in names:
                if name.startswith(":"):
                    continue
                pid = _dbus_get_pid(bus, name, _DBUS_TIMEOUT_FAST)
                if pid <= 0:
                    continue
                executable = _resolve_executable(pid)
                self._register_new_service(name, pid, executable)
            logger.debug(
                f"[GlobalMenuService] Initial scan: registered {len(names)} services"
            )
        except Exception as e:
            logger.debug(f"[GlobalMenuService] Initial scan error: {e}")

    def _discover_dbus_client(
        self, wm_class: str, target_pid: int
    ) -> Optional[_MenuClient]:
        try:
            strategies = (
                self._find_registry,
                self._find_registrar,
                self._find_fallback_scan,
            )

            for strategy in strategies:
                if not self._is_focused_pid(target_pid):
                    return None
                result = strategy(wm_class, target_pid)
                if result is not None:
                    return result
        except Exception as e:
            logger.debug(f"[GlobalMenuService] Discovery failed: {e}")
        return None

    def _is_focused_pid(self, pid: int) -> bool:
        with self._state_lock:
            return pid == self._current_pid

    def _find_registry(self, wm_class: str, target_pid: int) -> Optional[_MenuClient]:
        with self._registry_lock:
            svc_name = self._pid_to_service.get(target_pid)
            entry = self._service_registry.get(svc_name) if svc_name else None
            if entry and entry.importer:
                logger.info(f"[GlobalMenuService] Registry match: {svc_name}")
                return entry.importer
        return None

    def _find_registrar(self, wm_class: str, target_pid: int) -> Optional[_MenuClient]:
        bus = _get_bus()
        registrar = Registrar.get_instance()
        registered = registrar.get_all_registrations()
        for window_id, reg in registered.items():
            if not self._is_focused_pid(target_pid):
                return None
            service, path = reg.bus_name, reg.object_path
            try:
                pid = _dbus_get_pid(bus, service, _DBUS_TIMEOUT_FAST)
                if pid == target_pid or self._is_same_app(pid, target_pid):
                    logger.info(
                        f"[GlobalMenuService] Registrar match: {service} {path}"
                    )
                    client = DBusMenuClient(service, path)
                    if client.get_layout():
                        self._cache_discovery(service, path, pid, wm_class, client)
                        return client
                    gtk_client = GtkMenuClient(service, path)
                    if gtk_client.get_layout():
                        self._cache_discovery(service, path, pid, wm_class, gtk_client)
                        return gtk_client
                    logger.debug(
                        f"[GlobalMenuService] Registrar entry empty: {service} {path}"
                    )
            except Exception as e:
                if "NameHasNoOwner" in str(e):
                    registrar.unregister_window(window_id)
        return None

    def _find_fallback_scan(
        self, wm_class: str, target_pid: int
    ) -> Optional[_MenuClient]:
        # An app that has been up for a while and showed no menu on a recent
        # scan is not going to grow one — skip it to keep re-focus instant.
        if time.monotonic() < self._no_menu_until_app.get(target_pid, 0):
            return None
        bus = _get_bus()
        try:
            res = bus.call_sync(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus",
                "ListNames",
                None,
                GLib.VariantType("(as)"),
                Gio.DBusCallFlags.NONE,
                _DBUS_TIMEOUT_PID,
                None,
            )
            if not res:
                return None
            names = res.get_child_value(0).unpack()
        except Exception as e:
            logger.warning(
                f"[service] res = bus.call_sync( 'org.freedesktop.DBus', '/org/freede... failed: {e}"
            )
            return None

        services = [
            n
            for n in names
            if n != "org.freedesktop.DBus" and not n.startswith("org.freedesktop.DBus")
        ]

        # Collect candidate connections before probing their object trees.
        matched: list[tuple[str, int]] = []
        for svc in services:
            if not self._is_focused_pid(target_pid):
                return None
            try:
                pid = _dbus_get_pid(bus, svc, _DBUS_TIMEOUT_PID)
            except Exception:
                continue
            if not (pid == target_pid or self._is_same_app(pid, target_pid)):
                continue

            matched.append((svc, pid))

        if not matched:
            return None

        # Walk exported objects on the focused process before guessing paths.
        # Apps such as LibreOffice export on unique names and use dynamic paths.
        deadline = time.monotonic() + 1.0
        for svc, pid in matched:
            if pid != target_pid or time.monotonic() >= deadline:
                continue
            paths = self._dfs_find_interface(
                svc,
                ("com.canonical.dbusmenu", "org.gtk.Menus"),
                target_pid=target_pid,
                deadline=deadline,
            )
            for path in paths:
                if not self._is_focused_pid(target_pid):
                    return None
                xml = self._introspection_cache.get(svc, path, bus, _DBUS_TIMEOUT_FAST)
                client_type = (
                    DBusMenuClient if "com.canonical.dbusmenu" in xml else GtkMenuClient
                )
                client = client_type(svc, path)
                if client.get_layout():
                    self._cache_discovery(svc, path, pid, wm_class, client)
                    return client

        # Fast path: GTK apps export their menubar under a predictable object
        # root derived from the bus name or the window class (e.g.
        # /org/xfce/Thunar/menus/menubar/N).  Probe it once against the most
        # promising service before crawling the whole object tree (which can
        # take many seconds on a busy app).
        wm_cls_lower = wm_class.lower() if wm_class else ""
        probe_svc = next(
            (
                s
                for s, _ in matched
                if not s.startswith(":") and wm_cls_lower in s.lower()
            ),
            next((s for s, _ in matched if not s.startswith(":")), matched[0][0]),
        )
        # Apps export menu objects lazily (window created, menubar wired up,
        # module registered).  Introspection results cached from an earlier scan
        # can therefore point at dead/empty objects, e.g.
        # /org/<app>/menus/menubar/0.  Drop the cache so this probe sees the
        # current object tree.
        self._introspection_cache.invalidate(probe_svc)

        wm_path = "/" + wm_class.replace(".", "/") if wm_class else ""
        roots = [wm_path] if wm_path and GLib.Variant.is_object_path(wm_path) else []
        svc_path = (
            "/" + probe_svc.replace(".", "/") if not probe_svc.startswith(":") else ""
        )
        if svc_path and GLib.Variant.is_object_path(svc_path):
            roots.append(svc_path)
        roots.append("/org/gtk/Application")
        # GTK3 appmenu-gtk-module exports the menubar model under this root on
        # the app's (often unique) bus name, e.g. nwg-look at
        # /org/appmenu/gtk/window/menus/menubar/0 on :1.x. Probe it directly so
        # such apps are found before the expensive full crawl.
        for appmenu_root in (
            "/org/appmenu/gtk/window",
            "/org/appmenu/gtk/window/menus/menubar",
        ):
            if GLib.Variant.is_object_path(appmenu_root):
                roots.append(appmenu_root)
        # A freshly-launched app may still be exporting its menubar, so give it
        # a longer probe budget; an established app gets the short one.  Age is
        # taken from the youngest matched service actually in the registry
        # (unique names like :1.x are never registered and must not contribute
        # a zero), falling back to the pid's first focus if nothing is
        # registered yet.
        oldest = None
        for s, _ in matched:
            entry = self._service_registry.get(s)
            if entry is None:
                continue
            if oldest is None or entry.first_seen < oldest:
                oldest = entry.first_seen
        pid_seen = self._pid_first_seen.get(target_pid) if target_pid else None
        if pid_seen and (oldest is None or pid_seen < oldest):
            oldest = pid_seen
        app_age = time.monotonic() - oldest if oldest else float("inf")
        budget = _PROBE_BUDGET_FRESH if app_age < _NO_MENU_APP_AGE else _PROBE_BUDGET
        logger.debug(
            f"[GlobalMenuService] matched={[s for s, _ in matched]} "
            f"probe_svc={probe_svc} age={app_age if app_age != float('inf') else 'inf'}s"
        )
        client = self._probe_predictable_menu(
            probe_svc,
            roots,
            bus,
            target_pid,
            wm_class,
            budget=budget,
            is_fresh=app_age < _NO_MENU_APP_AGE,
        )
        if client:
            return client

        deadline = time.monotonic() + 2.0
        # Prefer well-known names, while also checking apps that export only
        # on a unique D-Bus connection.
        for svc, pid in sorted(
            matched,
            key=lambda match: (match[1] != target_pid, match[0].startswith(":")),
        ):
            if not self._is_focused_pid(target_pid):
                return None
            if time.monotonic() >= deadline:
                break
            try:
                _safe_cls = re.sub(r"[^A-Za-z0-9_]", "", wm_class) if wm_class else ""
                _safe_cap = _safe_cls.capitalize() if _safe_cls else ""

                dynamic_bases = self._build_dynamic_bases(svc, _safe_cls, _safe_cap)
                fallback_paths, _seen_fallback = self._introspect_paths(
                    bus, svc, dynamic_bases, deadline
                )

                dbus_paths = self._dfs_find_interface(
                    svc,
                    "com.canonical.dbusmenu",
                    target_pid=target_pid,
                    deadline=deadline,
                )
                for path in dict.fromkeys([*fallback_paths, *dbus_paths]):
                    if time.monotonic() >= deadline:
                        break
                    if not self._is_focused_pid(target_pid):
                        return None
                    xml = self._introspection_cache.get(
                        svc, path, bus, _DBUS_TIMEOUT_INTROSPECT
                    )
                    if "com.canonical.dbusmenu" in xml:
                        logger.info(f"[GlobalMenuService] DBusMenu found: {svc} {path}")
                        client = DBusMenuClient(svc, path)
                        if client.get_layout():
                            self._cache_discovery(svc, path, pid, wm_class, client)
                            return client

                gtk_candidates = []
                for path in fallback_paths:
                    if time.monotonic() >= deadline:
                        break
                    xml = self._introspection_cache.get(
                        svc, path, bus, _DBUS_TIMEOUT_INTROSPECT
                    )
                    if "org.gtk.Menus" in xml:
                        gtk_candidates.append((svc, path))

                existing_gtk_paths = {p for _, p in gtk_candidates}
                for dfs_path in self._dfs_find_interface(
                    svc, "org.gtk.Menus", target_pid=target_pid, deadline=deadline
                ):
                    if dfs_path not in existing_gtk_paths:
                        gtk_candidates.append((svc, dfs_path))
                        existing_gtk_paths.add(dfs_path)

                for gsvc, gpath in gtk_candidates:
                    if time.monotonic() >= deadline:
                        break
                    try:
                        test_client = GtkMenuClient(gsvc, gpath)
                        test_items = test_client.get_layout()
                        if test_items:
                            logger.info(
                                f"[GlobalMenuService] GTK menu found: {gsvc} {gpath} ({len(test_items)} items)"
                            )
                            self._cache_discovery(
                                gsvc, gpath, pid, wm_class, test_client
                            )
                            return test_client
                    except Exception as e:
                        logger.warning(
                            f"[service] test_client = GtkMenuClient(gsvc, gpath) failed: {e}"
                        )

                action_candidates = self._build_action_candidates(
                    svc, _safe_cls, _safe_cap
                )
                action_candidates.extend(
                    self._dfs_find_interface(
                        svc, "org.gtk.Actions", target_pid=target_pid, deadline=deadline
                    )
                )

                for act_base in action_candidates:
                    if time.monotonic() >= deadline:
                        break
                    xml = self._introspection_cache.get(
                        svc, act_base, bus, _DBUS_TIMEOUT_FAST
                    )
                    if 'interface name="org.gtk.Actions"' in xml:
                        test_client = ActionMenuClient(svc, act_base)
                        if test_items := test_client.get_layout():
                            if len(test_items) > _MAX_ACTION_MENU_ITEMS:
                                logger.warning(
                                    f"[GlobalMenuService] Skipping oversized action menu {svc} "
                                    f"{act_base} ({len(test_items)} items > {_MAX_ACTION_MENU_ITEMS})"
                                )
                                continue
                            logger.info(
                                f"[GlobalMenuService] Action menu: {svc} {act_base} ({len(test_items)} items)"
                            )
                            self._cache_discovery(
                                svc, act_base, pid, wm_class, test_client
                            )
                            return test_client
            except Exception as e:
                logger.warning(f"[service] crawl for {svc} failed: {e}")

        # Full discovery found no menu.  Remember it per-app so a re-focus does
        # not re-probe: a no-menu app has no reason to grow one.  Established
        # apps get a long skip, freshly-launched ones a short one — their
        # menubar may still be exporting.
        ttl = _NO_MENU_TTL if app_age >= _NO_MENU_APP_AGE else _NO_MENU_FRESH_TTL
        self._no_menu_until_app[target_pid] = time.monotonic() + ttl
        return None

    def _build_action_candidates(
        self, svc: str, safe_cls: str, safe_cap: str
    ) -> list[str]:
        candidates = ["/"]
        name_path = "/" + svc.replace(".", "/") if not svc.startswith(":") else ""
        if name_path and GLib.Variant.is_object_path(name_path):
            candidates.append(name_path)
        candidates.append("/org/gtk/Application")

        if safe_cls:
            cls_lower = safe_cls.lower()
            candidates.extend([f"/org/{cls_lower}/{safe_cap}", f"/org/{cls_lower}"])
            for ns in [*_DE_NAMESPACES, cls_lower]:
                for app_part in (safe_cap, safe_cls):
                    p = f"/org/{ns}/{app_part}"
                    if GLib.Variant.is_object_path(p):
                        candidates.append(p)

        return candidates

    def _build_dynamic_bases(self, svc: str, _safe_cls: str, _safe_cap: str) -> list:
        static_paths = [
            "/MenuBar",
            "/com/canonical/menu",
            "/org/appmenu/gtk/window/menus/menubar",
            "/org/appmenu/gtk/window/menus/appmenu",
            "/org/appmenu/gtk/window",
            "/org/gtk/Application/menus",
            "/org/gtk/Application",
            "/org/xfce",
            "/org/cinnamon",
            "/org/libreoffice",
            "/org/mate",
            "/org/kde",
            "/org/gnome",
            "/org/enlightenment",
            "/org/pantheon",
            "/org/elementary",
            "/com/deepin",
            "/com/solus-project",
            "/com/canonical",
        ]

        svc_path = "/" + svc.replace(".", "/") if not svc.startswith(":") else ""
        if svc_path and GLib.Variant.is_object_path(svc_path):
            static_paths.append(svc_path)

        if _safe_cls:
            cls_lower = _safe_cls.lower()
            for ns in [*_DE_NAMESPACES, cls_lower]:
                for app_part in (_safe_cap, _safe_cls):
                    for suffix in ("menus/menubar", "menus/appmenu", "menus"):
                        p = f"/org/{ns}/{app_part}/{suffix}"
                        if GLib.Variant.is_object_path(p):
                            static_paths.append(p)
        return static_paths

    def _introspect_paths(
        self, bus, svc: str, bases: list, deadline: float
    ) -> tuple[list, set]:
        fallback_paths = list(bases)
        seen_fallback = set(fallback_paths)

        def _add_paths(parent_path, xml_str):
            for child in _NODE_NAME_RE.findall(xml_str):
                child_path = f"{parent_path.rstrip('/')}/{child}"
                if (
                    GLib.Variant.is_object_path(child_path)
                    and child_path not in seen_fallback
                ):
                    seen_fallback.add(child_path)
                    fallback_paths.insert(0, child_path)
                    yield child_path

        for base in bases:
            if time.monotonic() >= deadline:
                break
            if not GLib.Variant.is_object_path(base):
                continue
            xml_text = self._introspection_cache.get(
                svc, base, bus, _DBUS_TIMEOUT_INTROSPECT
            )
            for child_path in _add_paths(base, xml_text):
                if time.monotonic() >= deadline:
                    break
                cxml_text = self._introspection_cache.get(
                    svc, child_path, bus, _DBUS_TIMEOUT_FAST
                )
                list(_add_paths(child_path, cxml_text))

        return fallback_paths, seen_fallback

    def _probe_predictable_menu(
        self,
        svc: str,
        roots: list,
        bus,
        pid: int,
        wm_class: str,
        budget: float = _PROBE_BUDGET,
        is_fresh: bool = False,
    ) -> Optional[_MenuClient]:
        """Walk shallowly from the app's likely menu roots (derived from both
        the bus name and the window class), probing for org.gtk.Menus or
        com.canonical.dbusmenu.  Menus often live at .../menus/menubar/N where N
        varies per window, so children are walked too.  Apps that just launched
        answer DBus slowly while exporting their menubar, so keep re-probing
        until the deadline — the menu appears within a moment of the app
        exporting it.  Established apps that answer cleanly with no menu
        interface at all are considered menu-less and return early; fresh apps
        always probe the full budget since their menubar may still be
        exporting.  Services already known to have no menu are skipped."""
        if time.monotonic() < self._no_menu_until.get(svc, 0):
            logger.debug(f"[GlobalMenuService] probe {svc} service-TTL skip")
            return None
        logger.debug(
            f"[GlobalMenuService] probe {svc} budget={budget}s is_fresh={is_fresh}"
        )
        deadline = time.monotonic() + budget
        while time.monotonic() < deadline:
            seen: set[str] = set()
            stack = [r for r in roots if r and GLib.Variant.is_object_path(r)]
            candidates: dict[str, str] = {}
            any_timeout = False
            while stack and len(seen) < _MAX_PROBE_PATHS:
                if not self._is_focused_pid(pid):
                    return None
                path = stack.pop()
                if path in seen:
                    continue
                seen.add(path)
                try:
                    res = bus.call_sync(
                        svc,
                        path,
                        "org.freedesktop.DBus.Introspectable",
                        "Introspect",
                        None,
                        GLib.VariantType("(s)"),
                        Gio.DBusCallFlags.NONE,
                        _DBUS_TIMEOUT_FAST,
                        None,
                    )
                    xml = res.get_child_value(0).get_string() if res else ""
                except GLib.Error as e:
                    if "UnknownObject" in (e.message or ""):
                        continue
                    any_timeout = True
                    continue
                if "org.gtk.Menus" in xml or "com.canonical.dbusmenu" in xml:
                    candidates[path] = xml
                depth = path.count("/")
                if depth <= 6:
                    for child in _NODE_NAME_RE.findall(xml)[:6]:
                        stack.append(f"{path}/{child}")
            for path, xml in candidates.items():
                if "com.canonical.dbusmenu" in xml:
                    logger.info(
                        f"[GlobalMenuService] DBusMenu found (fast): {svc} {path}"
                    )
                    client = DBusMenuClient(svc, path)
                    self._cache_discovery(svc, path, pid, wm_class, client)
                    return client
                if "org.gtk.Menus" in xml:
                    test_client = GtkMenuClient(svc, path)
                    test_items = test_client.get_layout()
                    if test_items:
                        logger.info(
                            f"[GlobalMenuService] GTK menu (fast): {svc} {path} "
                            f"({len(test_items)} items)"
                        )
                        self._cache_discovery(svc, path, pid, wm_class, test_client)
                        return test_client
            # An established app that answered every probe with no menu
            # interface at all is responsive and simply has no menu — stop
            # early instead of burning the whole budget.  Anything else
            # (timeouts while the app exports, or a menu interface whose items
            # are still appearing, or a freshly-launched app) keeps re-probing
            # until the deadline.
            if not is_fresh and not candidates and not any_timeout:
                logger.debug(
                    f"[GlobalMenuService] probe {svc} clean-bail "
                    f"(candidates={len(candidates)} timeouts={any_timeout})"
                )
                return None
            time.sleep(0.1)
        logger.debug(f"[GlobalMenuService] probe {svc} deadline reached")
        self._no_menu_until[svc] = time.monotonic() + (
            _NO_MENU_FRESH_TTL if is_fresh else _NO_MENU_TTL
        )
        return None

    def _cache_discovery(
        self,
        service: str,
        path: str,
        pid: int,
        wm_class: str,
        client: _MenuClient,
    ):
        with self._registry_lock:
            if service not in self._service_registry:
                entry = AppServiceInfo(
                    service_name=service,
                    object_path=path,
                    pid=pid,
                    wm_class=wm_class,
                    importer=client,
                    first_seen=time.monotonic(),
                )
                self._service_registry[service] = entry
            else:
                entry = self._service_registry[service]
                if (
                    isinstance(entry.importer, DBusMenuClient)
                    and entry.connected_signals
                ):
                    entry.importer.disconnect_signals()
                entry.connected_signals = False
                entry.importer = client
                entry.object_path = path
                entry.wm_class = wm_class
                if pid and not entry.pid:
                    entry.pid = pid

            if entry.pid:
                self._pid_to_service[entry.pid] = service
            self._connect_importer_signals(entry)

    def _dfs_find_interface(
        self,
        service: str,
        interface: str | tuple[str, ...],
        path: str = "/",
        _depth: int = 0,
        _visited: Optional[set] = None,
        _node_count: Optional[list[int]] = None,
        *,
        target_pid: int | None = None,
        deadline: float | None = None,
    ) -> list[str]:
        if _node_count is None:
            _node_count = [0]
        if (
            _depth > 6
            or _node_count[0] > 100
            or (deadline is not None and time.monotonic() >= deadline)
            or (target_pid is not None and not self._is_focused_pid(target_pid))
            or (_visited is not None and path in _visited)
        ):
            return []
        if _visited is None:
            _visited = set()
        _visited.add(path)
        _node_count[0] += 1
        results: list[str] = []
        try:
            xml = self._introspection_cache.get(
                service, path, _get_bus(), _DBUS_TIMEOUT_INTROSPECT
            )
            if not xml:
                return results

            interfaces = (interface,) if isinstance(interface, str) else interface
            if any(f'interface name="{name}"' in xml for name in interfaces):
                results.append(path)

            for child in _NODE_NAME_RE.findall(xml):
                child_path = (
                    path.rstrip("/") + "/" + child if path != "/" else "/" + child
                )
                if not GLib.Variant.is_object_path(child_path):
                    continue
                results.extend(
                    self._dfs_find_interface(
                        service,
                        interface,
                        child_path,
                        _depth + 1,
                        _visited,
                        _node_count,
                        target_pid=target_pid,
                        deadline=deadline,
                    )
                )
        except Exception as e:
            logger.warning(
                f"[service] xml = self._introspection_cache.get( service, path, _get_... failed: {e}"
            )
        return results

    def _is_same_app(self, pid1: int, pid2: int) -> bool:
        """True when both pids belong to the same application.  Only the
        executable and comm name are compared — a bare parent/child (ppid)
        check is deliberately avoided: on a systemd user session every process
        is a child of the session manager, which would falsely match
        org.freedesktop.systemd1 for every app and bloat the crawl."""
        if pid1 == pid2:
            return True
        try:
            exe1 = os.path.realpath(f"/proc/{pid1}/exe")
            exe2 = os.path.realpath(f"/proc/{pid2}/exe")
            if exe1 and exe2 and exe1 == exe2:
                return True
            try:
                with open(f"/proc/{pid1}/comm") as f:
                    comm1 = f.read().strip()
                with open(f"/proc/{pid2}/comm") as f:
                    comm2 = f.read().strip()
                if comm1 and comm2 and comm1 == comm2:
                    return True
            except OSError as e:
                logger.warning(
                    f"[service] with open(f'/proc/(pid1)/comm') as f: comm1 = f.read().st... failed: {e}"
                )
        except (OSError, PermissionError, FileNotFoundError) as e:
            logger.warning(
                f"[service] exe1 = os.path.realpath(f'/proc/(pid1)/exe') failed: {e}"
            )
        return False

    def _emit_menu_changed(
        self,
        items: list[DBusMenuItem],
        seq: int,
        importer: _MenuClient | None,
        skip_unchanged: bool = False,
    ):
        with self._state_lock:
            if seq != self._extraction_seq:
                return False
            key = (self._current_pid, self._current_address)
            if self._current_address:
                if items and importer:
                    self._focused_importers[key] = importer
                    self._focused_importers.move_to_end(key)
                    if len(self._focused_importers) > _MAX_WINDOW_IMPORTERS:
                        self._focused_importers.popitem(last=False)
                else:
                    self._focused_importers.pop(key, None)
            if (
                skip_unchanged
                and items is self._current_menu
                and importer is self._current_importer
            ):
                return False
            self._current_menu = items
            self._current_importer = importer
        self.menu_changed(items)
        return False

    def click_item(self, item_id: int) -> bool:
        importer, pid = self._resolve_current_importer()
        if importer is None:
            return False
        importer.click_item(item_id, pid=pid)
        return True

    def get_current_dbusmenu_info(self) -> tuple[Optional[str], Optional[str]]:
        """Return the unique bus name and object path of the active DBusMenu."""
        importer, _ = self._resolve_current_importer()
        if isinstance(importer, DBusMenuClient):
            return self._resolve_unique_name(
                importer.service_name
            ), importer.object_path
        return None, None

    def _resolve_unique_name(self, well_known_name: str) -> Optional[str]:
        """Resolve a well-known D-Bus name to its unique name (e.g. :1.123)."""
        try:
            bus = _get_bus()
            res = bus.call_sync(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus",
                "GetNameOwner",
                GLib.Variant("(s)", (well_known_name,)),
                GLib.VariantType("(s)"),
                Gio.DBusCallFlags.NONE,
                _DBUS_TIMEOUT_FAST,
                None,
            )
            return res.get_child_value(0).get_string() if res else well_known_name
        except Exception as e:
            logger.warning(f"[service] GetNameOwner failed for {well_known_name}: {e}")
            return well_known_name

    def about_to_show(self, item_id: int) -> bool:
        importer, _ = self._resolve_current_importer()
        return importer.about_to_show(item_id) if importer else False

    def refresh_menu_sync(self) -> list[DBusMenuItem]:
        with self._state_lock:
            importer = self._current_importer
            seq = self._extraction_seq
        if importer is None:
            return []
        items = importer.get_layout(force_refresh=True)
        with self._state_lock:
            if seq != self._extraction_seq or importer is not self._current_importer:
                return []
            self._current_menu = items
        return items


_global_menu_svc_instance = None


def get_global_menu_service() -> GlobalMenuService:
    global _global_menu_svc_instance
    if _global_menu_svc_instance is None:
        _global_menu_svc_instance = GlobalMenuService()
    return _global_menu_svc_instance
