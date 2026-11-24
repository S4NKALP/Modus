import hashlib
import time
import uuid
from collections import OrderedDict

from fabric.utils import GdkPixbuf, GLib, Gtk, get_relative_path, logger, os

import shared.data as data

# Unified notification cache directory (for both app icons and notification images)
UNIFIED_NOTIFICATION_CACHE_DIR = os.path.join(data.CACHE_DIR, "notifications")

_MEMORY_PIXBUF_CACHE: OrderedDict[tuple[str, str], GdkPixbuf.Pixbuf] = OrderedDict()
_MEMORY_CACHE_MAX = 64
_MEMORY_CACHE_MAX_BYTES = 4 * 1024 * 1024
_MEMORY_CACHE_WARM_BYTES = 2 * 1024 * 1024
_MEMORY_CACHE_IDLE_SECONDS = 30
_memory_cache_bytes = 0
_memory_cache_last_access = 0.0
_memory_cache_trim_source = 0

_theme_name_cache: str | None = None
_theme_name_cache_time: float = 0.0
_THEME_NAME_TTL = 60


def _get_icon_theme_name():
    """Get the current GTK icon theme name for cache invalidation.

    The name only changes when the user switches themes, so it is cached with
    a short TTL instead of re-reading settings on every cache-key computation.
    """
    global _theme_name_cache, _theme_name_cache_time
    now = time.time()
    if _theme_name_cache is not None and now - _theme_name_cache_time < _THEME_NAME_TTL:
        return _theme_name_cache
    try:
        settings = Gtk.Settings.get_default()
        if settings:
            name = getattr(settings, "gtk_icon_theme_name", "") or ""
            if name:
                _theme_name_cache = name
                _theme_name_cache_time = now
                return name
    except Exception as e:
        logger.warning(
            f"[unified_cache] settings = Gtk.Settings.get_default() failed: {e}"
        )
    # Fallback: read from settings.ini
    try:
        settings_path = os.path.expanduser("~/.config/gtk-3.0/settings.ini")
        if os.path.exists(settings_path):
            with open(settings_path) as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("gtk-icon-theme-name="):
                        _theme_name_cache = line.split("=", 1)[1].strip()
                        _theme_name_cache_time = now
                        return _theme_name_cache
    except Exception as e:
        logger.warning(
            f"[unified_cache] settings_path = os.path.expanduser('~/.config/gtk-3.0/set... failed: {e}"
        )
    return ""


def ensure_cache_dir():
    """Ensure unified notification cache directory exists"""
    os.makedirs(UNIFIED_NOTIFICATION_CACHE_DIR, exist_ok=True)


def get_unified_cache_key(source_data, size=None, app_name=None):
    """Generate a unified cache key that works for both app icons and notification images"""
    try:
        if hasattr(source_data, "get_pixels"):
            # For pixbuf data - use hash of pixel data for deterministic caching
            try:
                pixel_data = source_data.get_pixels()
                image_hash = hashlib.md5(pixel_data).hexdigest()[:8]
                return image_hash
            except Exception as e:
                # Fallback to random UUID if pixel data fails
                logger.warning(
                    f"[unified_cache] pixel_data = source_data.get_pixels() failed: {e}"
                )
                return str(uuid.uuid4())[:8]
        elif isinstance(source_data, str):
            # For file paths - create hash-based name
            if source_data.startswith("file://"):
                source_data = source_data[7:]

            # Create hash from file path, size, and icon theme
            hash_input = source_data
            if size:
                hash_input += f"_{size[0]}x{size[1]}"
            # Include icon theme so cache invalidates on theme change
            theme = _get_icon_theme_name()
            if theme:
                hash_input += f"|{theme}"

            return hashlib.md5(hash_input.encode()).hexdigest()[:8]
        else:
            # Fallback to random UUID
            return str(uuid.uuid4())[:8]
    except Exception as e:
        # Ultimate fallback
        logger.warning(
            f"[unified_cache] if hasattr(source_data, 'get_pixels'): # For pixbuf data ... failed: {e}"
        )
        return str(uuid.uuid4())[:8]


def save_to_cache(pixbuf, cache_key, size=None):
    """Save a pixbuf to the unified cache directory"""
    try:
        ensure_cache_dir()
        cache_path = os.path.join(UNIFIED_NOTIFICATION_CACHE_DIR, f"{cache_key}.png")

        # Don't overwrite existing cache
        if os.path.exists(cache_path):
            logger.debug(f"Cache hit - already exists: {cache_key}")
            return cache_path, cache_key

        # Scale if size is specified
        if size and (pixbuf.get_width() != size[0] or pixbuf.get_height() != size[1]):
            pixbuf = pixbuf.scale_simple(
                size[0], size[1], GdkPixbuf.InterpType.BILINEAR
            )

        pixbuf.savev(cache_path, "png", [], [])
        return cache_path, cache_key
    except Exception as e:
        logger.warning(f"Failed to cache notification asset: {e}")
        return None, None


def _evict_oldest_pixbuf() -> None:
    global _memory_cache_bytes
    _, pixbuf = _MEMORY_PIXBUF_CACHE.popitem(last=False)
    _memory_cache_bytes -= pixbuf.get_byte_length()


def _trim_idle_pixbufs() -> bool:
    global _memory_cache_trim_source
    _memory_cache_trim_source = 0
    if _memory_cache_bytes <= _MEMORY_CACHE_WARM_BYTES:
        return False

    elapsed = time.monotonic() - _memory_cache_last_access
    if elapsed < _MEMORY_CACHE_IDLE_SECONDS:
        _memory_cache_trim_source = GLib.timeout_add_seconds(
            max(1, int(_MEMORY_CACHE_IDLE_SECONDS - elapsed) + 1),
            _trim_idle_pixbufs,
        )
    else:
        while _memory_cache_bytes > _MEMORY_CACHE_WARM_BYTES:
            _evict_oldest_pixbuf()
    return False


def _touch_pixbuf_cache() -> None:
    global _memory_cache_last_access, _memory_cache_trim_source
    if _memory_cache_bytes > _MEMORY_CACHE_WARM_BYTES:
        _memory_cache_last_access = time.monotonic()
        if not _memory_cache_trim_source:
            _memory_cache_trim_source = GLib.timeout_add_seconds(
                _MEMORY_CACHE_IDLE_SECONDS, _trim_idle_pixbufs
            )


def get_from_cache(cache_key, size=None):
    """Get a cached asset or return None if not found"""
    global _memory_cache_bytes
    mem_key = (cache_key, str(size))
    if mem_key in _MEMORY_PIXBUF_CACHE:
        _MEMORY_PIXBUF_CACHE.move_to_end(mem_key)
        _touch_pixbuf_cache()
        return _MEMORY_PIXBUF_CACHE[mem_key]
    try:
        cache_path = os.path.join(UNIFIED_NOTIFICATION_CACHE_DIR, f"{cache_key}.png")
        if os.path.exists(cache_path):
            if size:
                pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(
                    cache_path, size[0], size[1], True
                )
            else:
                pixbuf = GdkPixbuf.Pixbuf.new_from_file(cache_path)
            byte_length = pixbuf.get_byte_length()
            if byte_length <= _MEMORY_CACHE_MAX_BYTES:
                while (
                    len(_MEMORY_PIXBUF_CACHE) >= _MEMORY_CACHE_MAX
                    or _memory_cache_bytes + byte_length > _MEMORY_CACHE_MAX_BYTES
                ):
                    _evict_oldest_pixbuf()
                _MEMORY_PIXBUF_CACHE[mem_key] = pixbuf
                _memory_cache_bytes += byte_length
                _touch_pixbuf_cache()
            return pixbuf
    except Exception as e:
        logger.warning(f"Failed to load cached asset: {e}")
    return None


def cleanup_cache(cache_key=None):
    """Clean up unified cache - specific key or all"""
    global _memory_cache_bytes, _memory_cache_trim_source
    try:
        ensure_cache_dir()

        if cache_key:
            # Remove specific cached asset
            cache_path = os.path.join(
                UNIFIED_NOTIFICATION_CACHE_DIR, f"{cache_key}.png"
            )
            if os.path.exists(cache_path):
                os.unlink(cache_path)
            mem_keys = [k for k in _MEMORY_PIXBUF_CACHE if k[0] == cache_key]
            for k in mem_keys:
                _memory_cache_bytes -= _MEMORY_PIXBUF_CACHE.pop(k).get_byte_length()
        else:
            # Remove all cached assets
            for filename in os.listdir(UNIFIED_NOTIFICATION_CACHE_DIR):
                if filename.endswith(".png"):
                    filepath = os.path.join(UNIFIED_NOTIFICATION_CACHE_DIR, filename)
                    try:
                        os.unlink(filepath)
                    except Exception as e:
                        logger.warning(f"Failed to cleanup cache file {filename}: {e}")
            _MEMORY_PIXBUF_CACHE.clear()
            _memory_cache_bytes = 0

        if (
            _memory_cache_bytes <= _MEMORY_CACHE_WARM_BYTES
            and _memory_cache_trim_source
        ):
            GLib.source_remove(_memory_cache_trim_source)
            _memory_cache_trim_source = 0
    except Exception as e:
        logger.warning(f"Failed to cleanup cache: {e}")


def cleanup_old_cache_files():
    """Clean up old cache files (older than 7 days)"""
    try:
        if not os.path.exists(UNIFIED_NOTIFICATION_CACHE_DIR):
            return

        current_time = time.time()
        week_ago = current_time - (7 * 24 * 60 * 60)  # 7 days

        for filename in os.listdir(UNIFIED_NOTIFICATION_CACHE_DIR):
            filepath = os.path.join(UNIFIED_NOTIFICATION_CACHE_DIR, filename)
            try:
                if os.path.isfile(filepath):
                    file_mtime = os.path.getmtime(filepath)
                    if file_mtime < week_ago:
                        os.unlink(filepath)
            except Exception as e:
                logger.warning(f"Failed to cleanup cache file {filename}: {e}")
    except Exception as e:
        logger.warning(f"Failed to cleanup cache: {e}")


def verify_cache_persistence():
    """Verify that cached assets persist and can be loaded after restart"""
    try:
        cache_files = []

        if os.path.exists(UNIFIED_NOTIFICATION_CACHE_DIR):
            cache_files = [
                f
                for f in os.listdir(UNIFIED_NOTIFICATION_CACHE_DIR)
                if f.endswith(".png")
            ]

        # Test loading a few cached items to verify they work
        for cache_file in cache_files[:2]:  # Test first 2 files
            try:
                cache_path = os.path.join(UNIFIED_NOTIFICATION_CACHE_DIR, cache_file)
                GdkPixbuf.Pixbuf.new_from_file(cache_path)
            except Exception as e:
                logger.warning(f"Failed to load cached asset {cache_file}: {e}")

        return len(cache_files) > 0

    except Exception as e:
        logger.error(f"Failed to verify cache persistence: {e}")
        return False


def get_fallback_icon(size=(48, 48)):
    """Get the fallback notification icon"""
    try:
        fallback_path = get_relative_path("../../assets/icons/notification.png")
        return GdkPixbuf.Pixbuf.new_from_file_at_scale(
            fallback_path, size[0], size[1], True
        )
    except Exception as e:
        logger.warning(f"Failed to load fallback icon: {e}")
        # Create a simple colored rectangle as ultimate fallback
        try:
            return GdkPixbuf.Pixbuf.new(
                GdkPixbuf.Colorspace.RGB, True, 8, size[0], size[1]
            )
        except Exception as e:
            logger.warning(
                f"[unified_cache] return GdkPixbuf.Pixbuf.new( GdkPixbuf.Colorspace.RGB, Tr... failed: {e}"
            )
            return None


# Theme tracking for cache invalidation
_CURRENT_THEME_FILE = os.path.join(data.CACHE_DIR, ".current_icon_theme")


def _get_stored_theme():
    """Get the previously stored icon theme name"""
    try:
        if os.path.exists(_CURRENT_THEME_FILE):
            with open(_CURRENT_THEME_FILE) as f:
                return f.read().strip()
    except Exception as e:
        logger.warning(
            f"[unified_cache] if os.path.exists(_CURRENT_THEME_FILE): with open(_CURREN... failed: {e}"
        )
    return ""


def _store_theme(name):
    """Store the current icon theme name"""
    try:
        os.makedirs(os.path.dirname(_CURRENT_THEME_FILE), exist_ok=True)
        with open(_CURRENT_THEME_FILE, "w") as f:
            f.write(name)
    except Exception as e:
        logger.warning(
            f"[unified_cache] os.makedirs(os.path.dirname(_CURRENT_THEME_FILE), exist_o... failed: {e}"
        )


def cleanup_theme_changed_caches():
    """Clear notification pixbuf caches if icon theme changed since last run"""
    current_theme = _get_icon_theme_name()
    stored_theme = _get_stored_theme()

    if current_theme and stored_theme and current_theme != stored_theme:
        logger.info(
            f"[Cache] Icon theme changed: {stored_theme} -> {current_theme}, clearing notification caches"
        )
        cleanup_cache()  # clear all pixbuf caches
        # Also clear the icon resolver cache since icon names may map differently
        try:
            from utils.icon_resolver import ICON_CACHE_FILE

            if os.path.exists(ICON_CACHE_FILE):
                os.unlink(ICON_CACHE_FILE)
                logger.info("[Cache] Cleared icon resolver cache")
        except Exception as e:
            logger.warning(
                f"[unified_cache] from utils.icon_resolver import ICON_CACHE_FILE failed: {e}"
            )

    # Store current theme for next run
    if current_theme:
        _store_theme(current_theme)


# Initialize cache on module load
ensure_cache_dir()
cleanup_old_cache_files()
cleanup_theme_changed_caches()
verify_cache_persistence()
