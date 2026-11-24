#define _GNU_SOURCE
#include <dlfcn.h>
#include <gtk/gtk.h>

typedef void (*orig_gtk_menu_item_activate)(GtkMenuItem *menu_item);

static int in_hook = 0;

static void free_widget_ref(gpointer data) {
    GWeakRef *ref = data;
    g_weak_ref_clear(ref);
    g_free(ref);
}

static gboolean do_emit(gpointer data) {
    GtkWidget *w = g_weak_ref_get(data);
    if (!w)
        return G_SOURCE_REMOVE;

    GdkWindow *window = gtk_widget_get_window(w);
    if (window) {
        GdkEvent event = {0};
        event.type = GDK_BUTTON_RELEASE;
        event.any.window = window;
        event.any.send_event = TRUE;
        gboolean handled = FALSE;
        g_signal_emit_by_name(w, "button-release-event", &event, &handled);
    }
    g_object_unref(w);
    return G_SOURCE_REMOVE;
}

void gtk_menu_item_activate(GtkMenuItem *menu_item) {
    orig_gtk_menu_item_activate orig =
        (orig_gtk_menu_item_activate)dlsym(RTLD_NEXT, "gtk_menu_item_activate");

    if (!orig)
        return;
    if (in_hook) {
        orig(menu_item);
        return;
    }

    GWeakRef *ref = g_new(GWeakRef, 1);
    g_weak_ref_init(ref, menu_item);
    in_hook = 1;
    orig(menu_item);
    in_hook = 0;

    /* After real activate, schedule synthetic button-release-event so apps
       that connect to button-release-event instead of activate respond. */
    g_timeout_add_full(G_PRIORITY_DEFAULT, 50, do_emit, ref, free_widget_ref);
}
