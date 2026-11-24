import hashlib
import os
import subprocess
import tempfile
import threading
from typing import Any

from fabric.utils import GdkPixbuf, Gio, GLib, logger

from shared.data import CLIPBOARD_DB_PATH, CLIPBOARD_THUMBS_DIR
from utils.functions import copy_image, copy_text, run_command, trigger_paste_shortcut
from window.spotlight.api import PluginContext, SearchResult, SpotlightPlugin


class ClipboardPlugin(SpotlightPlugin):
    id = "clipboard"
    name = "Clipboard"
    icon = "edit-paste-symbolic"
    keywords = ["clip", "clipboard"]
    searchable = True
    priority = 80

    MAX_RESULTS: int = 30
    MAX_HISTORY = 100
    THUMBNAIL_SIZE = 448

    def __init__(self, context: PluginContext):
        super().__init__(context)
        self._history: list[dict] = []
        self._history_ready = threading.Condition()
        self._history_loaded = False
        self._active = False
        self._refresh_requested = False
        self._refresh_running = False
        self._thumbnail_lock = threading.Lock()
        self._cache_dir = os.path.join(CLIPBOARD_THUMBS_DIR, "scaled")
        self._monitor: Gio.FileMonitor | None = None
        self._db_debounce_id: int = 0

    def initialize(self) -> None:
        os.makedirs(self._cache_dir, exist_ok=True)
        with self._history_ready:
            self._active = True
        self._setup_file_monitor()
        self._request_history_refresh()

    def cleanup(self) -> None:
        with self._history_ready:
            self._active = False
            self._refresh_requested = False
            self._history_loaded = False
            self._history = []
            self._history_ready.notify_all()
        if self._monitor:
            self._monitor.cancel()
            self._monitor = None
        if self._db_debounce_id:
            GLib.source_remove(self._db_debounce_id)
            self._db_debounce_id = 0

    def search(self, query: str, token: Any) -> list[SearchResult]:
        q = query.strip()
        if q.lower().startswith("clipboard "):
            q = q[10:].strip()
        elif q.lower() == "clipboard":
            q = ""
        elif q.lower().startswith("clip "):
            q = q[5:].strip()
        elif q.lower() == "clip":
            q = ""

        if self._monitor is None and os.path.exists(CLIPBOARD_DB_PATH):
            self._request_history_refresh()
        with self._history_ready:
            while self._active and not self._history_loaded and not token.is_cancelled:
                self._history_ready.wait(timeout=0.1)
            history = self._history
        if token.is_cancelled:
            return []
        filtered = self._filter_entries(history, q)
        return self._build_results(filtered, q, token)

    def _setup_file_monitor(self) -> None:
        parent = Gio.File.new_for_path(os.path.dirname(CLIPBOARD_DB_PATH))
        if not parent.query_exists(None):
            return
        self._monitor = parent.monitor_directory(Gio.FileMonitorFlags.NONE, None)
        self._monitor.connect("changed", self._on_db_changed)

    def _on_db_changed(self, _monitor, file, _other_file, event_type):
        if file.get_path() != CLIPBOARD_DB_PATH or event_type not in (
            Gio.FileMonitorEvent.CHANGES_DONE_HINT,
            Gio.FileMonitorEvent.CREATED,
            Gio.FileMonitorEvent.DELETED,
        ):
            return
        if self._db_debounce_id:
            GLib.source_remove(self._db_debounce_id)
        self._db_debounce_id = GLib.timeout_add(300, self._on_debounced_db_change)

    def _on_debounced_db_change(self):
        self._db_debounce_id = 0
        self._request_history_refresh()
        return False

    def _request_history_refresh(self) -> None:
        with self._history_ready:
            if not self._active:
                return
            self._refresh_requested = True
            if not self._refresh_running:
                self._refresh_running = True
                threading.Thread(target=self._refresh_history, daemon=True).start()

    def _refresh_history(self) -> None:
        while True:
            with self._history_ready:
                if not self._active or not self._refresh_requested:
                    self._refresh_running = False
                    return
                self._refresh_requested = False

            history = self._read_history()
            with self._history_ready:
                if self._active and not self._refresh_requested:
                    if history is not None:
                        self._history = history
                    self._history_loaded = True
                    self._history_ready.notify_all()

    def _read_history(self) -> list[dict] | None:
        if not os.path.exists(CLIPBOARD_DB_PATH):
            return []

        result = run_command(["cliphist", "list"], timeout=5)
        if result.returncode != 0 or not isinstance(result.stdout, str):
            return None

        history = []
        for line in result.stdout.split("\n", self.MAX_HISTORY)[: self.MAX_HISTORY]:
            identifier, separator, content = line.partition("\t")
            if separator:
                history.append(
                    {
                        "type": "image" if "binary data" in content else "text",
                        "identifier": identifier,
                        "raw": line,
                        "content": content.strip(),
                    }
                )
        return history

    def _filter_entries(self, history: list[dict], query: str) -> list[dict]:
        q = query.lower()
        return [
            entry
            for entry in history
            if q in entry["content"].lower()
            and not self._is_toml_data(entry["content"])
        ]

    def _build_results(
        self, entries: list[dict], query: str, token: Any
    ) -> list[SearchResult]:
        results: list[SearchResult] = []
        for entry in entries[: self.MAX_RESULTS]:
            if token.is_cancelled:
                return []
            content = entry["content"]
            is_image = entry["type"] == "image"
            render_type = "clipboard_image" if is_image else "clipboard_text"
            display = content[:50] + "..." if len(content) > 50 else content

            metadata: dict[str, Any] = {
                "raw": entry["raw"],
                "identifier": entry["identifier"],
                "type": entry["type"],
                "image_path": "",
            }

            if is_image:
                metadata["image_path"] = self._thumbnail(entry["raw"], token) or ""

            results.append(
                SearchResult(
                    id=f"clip_{entry['identifier']}",
                    title="Image"
                    if is_image and not metadata["image_path"]
                    else display,
                    subtitle=content[:80],
                    icon_name="edit-paste-symbolic",
                    score=self._score_entry(entry, query),
                    render_type=render_type,
                    plugin_id=self.id,
                    action=self._make_action(entry),
                    metadata=metadata,
                )
            )
        return results

    @staticmethod
    def _score_entry(entry: dict, query: str) -> float:
        if not query.strip():
            return 80.0
        content_lower = entry["content"].lower()
        q = query.lower()
        pos = content_lower.find(q)
        if pos == -1:
            return 60.0
        if pos == 0:
            return 100.0
        return max(60.0, 95.0 - pos * 0.5)

    @staticmethod
    def _cliphist_decode(raw: str) -> bytes | None:
        result = run_command(
            ["cliphist", "decode"], input=raw.encode(), text=False, timeout=5
        )
        return result.stdout if isinstance(result.stdout, (bytes, bytearray)) else None

    @staticmethod
    def _decode_image(raw: str, destination) -> bool:
        try:
            result = subprocess.run(
                ["cliphist", "decode"],
                input=raw.encode(),
                stdout=destination,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
            return result.returncode == 0
        except (OSError, subprocess.TimeoutExpired) as error:
            logger.debug(f"Could not decode clipboard image: {error}")
            return False

    def _thumbnail(self, raw: str, token: Any) -> str | None:
        key = hashlib.sha256(raw.encode()).hexdigest()
        path = os.path.join(self._cache_dir, f"{key}.png")
        with self._thumbnail_lock:
            if token.is_cancelled:
                return None
            try:
                if os.path.isfile(path):
                    os.utime(path)
                    return path
                with tempfile.NamedTemporaryFile() as original:
                    if not self._decode_image(raw, original):
                        return None
                    if token.is_cancelled:
                        return None
                    thumbnail = GdkPixbuf.Pixbuf.new_from_file_at_scale(
                        original.name, self.THUMBNAIL_SIZE, self.THUMBNAIL_SIZE, True
                    )

                with tempfile.NamedTemporaryFile(dir=self._cache_dir) as temporary:
                    thumbnail.savev(temporary.name, "png", [], [])
                    # Keep the temporary file in the same directory for atomic publication.
                    try:
                        os.link(temporary.name, path)
                    except FileExistsError:
                        return path

                with os.scandir(self._cache_dir) as files:
                    thumbnails = sorted(
                        (f for f in files if f.name.endswith(".png")),
                        key=lambda f: f.stat().st_mtime_ns,
                        reverse=True,
                    )
                for old_thumbnail in thumbnails[self.MAX_HISTORY :]:
                    os.unlink(old_thumbnail.path)
                return path
            except (GLib.Error, OSError) as error:
                logger.debug(f"Could not cache clipboard thumbnail: {error}")
                return None

    def _make_action(self, entry: dict):
        def _action():
            raw = entry["raw"]
            if entry["type"] == "image":
                with tempfile.NamedTemporaryFile() as original:
                    if not self._decode_image(raw, original):
                        return
                    copied = copy_image(original.name)
            else:
                decoded = self._cliphist_decode(raw)
                copied = bool(decoded) and copy_text(decoded.decode())
            if copied:
                GLib.timeout_add(50, lambda: (trigger_paste_shortcut(0), False)[1])

        return _action

    @staticmethod
    def _is_toml_data(content: str) -> bool:
        lines = content.strip().splitlines()
        if len(lines) < 2:
            return False
        bracket_lines = sum(
            1 for ln in lines if ln.strip().startswith("[") and "]" in ln
        )
        equals_lines = sum(
            1
            for ln in lines
            if "=" in ln and ln.strip() and not ln.strip().startswith("[")
        )
        return bracket_lines >= 1 and equals_lines >= 2


PLUGIN = ClipboardPlugin
