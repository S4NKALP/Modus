"""Resolve the X11 window and optional KDE menu address for a focused XWayland client."""

import re
from shutil import which

from fabric.utils import Gio, GLib

from utils.functions import run_command

_SERVICE = "_KDE_NET_WM_APPMENU_SERVICE_NAME"
_PATH = "_KDE_NET_WM_APPMENU_OBJECT_PATH"


def get_window_menu(pid: int) -> tuple[int, tuple[str, str] | None] | None:
    xprop = which("xprop")
    if xprop is None:
        return None

    def query(*args):
        result = run_command([xprop, *args], timeout=0.25)
        return result.stdout if result.returncode == 0 else ""

    root = query("-root", "_NET_ACTIVE_WINDOW")
    match = re.search(r"window id # (0x[0-9a-f]+)", root, re.IGNORECASE)
    if match is None or not (window_id := int(match[1], 16)):
        return None

    details = query("-id", hex(window_id), "_NET_WM_PID", _SERVICE, _PATH)
    owner = re.search(r"^_NET_WM_PID\(CARDINAL\)\s*=\s*(\d+)$", details, re.MULTILINE)
    if owner is None or int(owner[1]) != pid:
        return None

    values = dict(
        re.findall(
            r'^(_KDE_NET_WM_APPMENU_\w+)\(\w+\)\s*=\s*"([^"]+)"$', details, re.MULTILINE
        )
    )
    service, path = values.get(_SERVICE, ""), values.get(_PATH, "")
    endpoint = (
        (service, path)
        if Gio.dbus_is_name(service) and GLib.Variant.is_object_path(path)
        else None
    )
    return window_id, endpoint
