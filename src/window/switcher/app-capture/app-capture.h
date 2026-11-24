#pragma once
#include <glib-object.h>

G_BEGIN_DECLS

#define APP_TYPE_CAPTURE (app_capture_get_type())
G_DECLARE_FINAL_TYPE(AppCapture, app_capture, APP, CAPTURE, GObject)

/**
 * app_capture_new:
 *
 * Returns: (transfer full): a new #AppCapture.
 * Binds hyprland_toplevel_export_manager_v1, zwlr_foreign_toplevel_manager_v1,
 * and hyprland_toplevel_mapping_manager_v1, then does three roundtrips to
 * enumerate all live windows and map their addresses.
 */
AppCapture *app_capture_new(void);

/**
 * app_capture_capture_by_handle:
 * @self: an #AppCapture
 * @address: (transfer none): the Hyprland window address as a string.
 *   Accepts both "0x564f60266bd0" and "564f60266bd0" (with or without 0x).
 *
 * Captures one frame of the window. A completed request emits one of:
 *   - #AppCapture::frame-ready  (GBytes, gint, gint, gint) on success
 *   - #AppCapture::frame-failed (gchararray reason) on failure
 *
 * If the wlr handle for @address has not yet been announced/mapped (race
 * between Hyprland IPC and the wlr foreign-toplevel protocol), the request
 * fails immediately so the caller can retry.
 *
 * Failure reasons emitted via frame-failed:
 *   "no_export_manager"  — wayland init never bound the export protocol
 *   "not_mapped_yet"      — wlr handle has not been mapped for this address
 *   "frame_failed"       — compositor refused the export (unmapped, hidden, …)
 *   "buffer_invalid"     — buffer event reported zero dimensions
 *   "alloc_failed"       — memfd_create / ftruncate / mmap failed
 *   "internal"           — defensive fallback (should never fire)
 */
void app_capture_capture_by_handle(AppCapture *self, const gchar *address, gint target_width, gint target_height, gboolean wait_for_damage);

/**
 * app_capture_cancel_all:
 * @self: an #AppCapture
 *
 * Releases all pending capture requests and their buffers without emitting signals.
 */
void app_capture_cancel_all(AppCapture *self);

G_END_DECLS
