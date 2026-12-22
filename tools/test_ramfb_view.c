/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Exercise the real listener and Win32 thread with a synthetic console.
 * No QEMU process, virtual devices, visible window or screen captures. */
#include <assert.h>
#include <stddef.h>
#include <stdio.h>
#include <glib.h>
#include "morph_frame.h"

enum { PIXMAN_x8r8g8b8 = 1, PIXMAN_a8r8g8b8 };
typedef struct {
    int format, width, height, stride;
    uint8_t *pixels;
} DisplaySurface;
typedef struct {
    DisplaySurface *surface;
    unsigned updates;
} QemuConsole;
typedef struct {
    QemuConsole *con;
    unsigned interval;
} DisplayChangeListener;
typedef struct {
    const char *dpy_name;
    void (*dpy_refresh)(DisplayChangeListener *);
} DisplayChangeListenerOps;
typedef GError Error;
#define error_setg(errp, ...) g_set_error(errp, 1, 1, __VA_ARGS__)
#define container_of(p, type, field) ((type *)((char *)(p) - offsetof(type, field)))
#define surface_format(s) ((s)->format)
#define surface_width(s) ((s)->width)
#define surface_height(s) ((s)->height)
#define surface_stride(s) ((s)->stride)
#define surface_data(s) ((s)->pixels)
#define qemu_console_surface(c) ((c)->surface)
#define qemu_console_hw_update(c) ((c)->updates++)
#define qemu_console_listener_set_refresh(l, ms) ((l)->interval = (ms))

static DisplayChangeListener *listener;
static const DisplayChangeListenerOps *ops;
static HANDLE ready, worker;
static HWND window;

static void qemu_console_register_listener(QemuConsole *console,
    DisplayChangeListener *attached, const DisplayChangeListenerOps *callbacks)
{
    assert(!listener);
    listener = attached;
    listener->con = console;
    ops = callbacks;
}

static void qemu_console_unregister_listener(DisplayChangeListener *attached)
{
    assert(listener == attached);
    listener = NULL;
}

/* Leave the actual window hidden. Send size notifications only to this
 * process's own window; keep a waitable handle for bounded teardown. */
static void test_show(HWND hwnd, int mode)
{
    assert(mode == SW_SHOWNORMAL && !IsWindowVisible(hwnd));
    window = hwnd;
    worker = OpenThread(SYNCHRONIZE, FALSE, GetCurrentThreadId());
    assert(worker);
    SendMessageW(hwnd, WM_SIZE, SIZE_RESTORED, MAKELPARAM(800, 600));
    assert(SetEvent(ready));
}
#define ShowWindow test_show
#include "qemu_ramfb_view.inc"
#undef ShowWindow

static void resize_window(WPARAM state)
{
    DWORD_PTR result;
    assert(SendMessageTimeoutW(window, WM_SIZE, state, MAKELPARAM(800, 600),
                               SMTO_ABORTIFHUNG | SMTO_BLOCK, 2000, &result));
}

int main(void)
{
    uint8_t pixels[4 * 5 * 3] = { 0 };
    DisplaySurface surface = { PIXMAN_x8r8g8b8, 4, 3, 20, pixels };
    QemuConsole console = { &surface, 0 };
    Error *error = NULL;
    ready = CreateEventW(NULL, FALSE, FALSE, NULL);
    assert(ready);
    for (int run = 0; run < 2; run++) {
        MorphView *view = morph_view_start(&console, &error);
        assert(view && !error && listener && ops->dpy_refresh);
        assert(WaitForSingleObject(ready, 3000) == WAIT_OBJECT_0);
        assert(!IsWindowVisible(window));
        surface.format = PIXMAN_x8r8g8b8;
        surface.width = 4;
        console.surface = &surface;
        unsigned before = console.updates;
        resize_window(SIZE_MINIMIZED);
        ops->dpy_refresh(listener);
        assert(listener->interval == 250 && console.updates == before);
        resize_window(SIZE_RESTORED);
        for (int i = 0; i < 512; i++) {
            pixels[40] = (uint8_t)i;
            ops->dpy_refresh(listener);
        }
        assert(listener->interval == 33 && console.updates == before + 512);
        assert(view->frame.capacity == 48 && view->frame.pixels[32] == 255);
        surface.format = PIXMAN_a8r8g8b8;
        surface.width = 2;
        ops->dpy_refresh(listener);
        assert(view->frame.width == 2 && view->frame.pixels[16] == 255);
        surface.format = 0;
        ops->dpy_refresh(listener);
        assert(!view->frame.width && !view->frame.height);
        console.surface = NULL;
        ops->dpy_refresh(listener);
        assert(!view->frame.width);
        morph_view_stop(view);
        assert(!listener && WaitForSingleObject(worker, 3000) == WAIT_OBJECT_0);
        CloseHandle(worker);
    }
    CloseHandle(ready);
    puts("PASS: native listener, hidden window, minimize/restore, 1024 updates, resize and teardown");
    return 0;
}
