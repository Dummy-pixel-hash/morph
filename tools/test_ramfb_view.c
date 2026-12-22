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
/* Record the consumer calls, not host input. Simulate focus and capture on
 * our hidden test window without taking either from a real application. */
typedef enum {
    INPUT_BUTTON_LEFT, INPUT_BUTTON_RIGHT, INPUT_BUTTON_MIDDLE,
    INPUT_BUTTON_WHEEL_UP, INPUT_BUTTON_WHEEL_DOWN,
} InputButton;
typedef enum { INPUT_AXIS_X, INPUT_AXIS_Y } InputAxis;
#define INPUT_EVENT_ABS_MAX 32767
typedef struct { bool held[256]; } QKbdState;
static bool running = true;
static DWORD consumer;
static unsigned key_events, buttons, syncs, key_number;
static int wheel, axes[2];
static HWND capture;
static gint focused;
static bool runstate_is_running(void) { return running; }
#define qkbd_state_init(c) g_new0(QKbdState, 1)
#define qkbd_state_free(k) g_free(k)
#define qemu_input_key_number_to_linux(n) (n)
static void qkbd_state_key_event(QKbdState *state, unsigned code, bool down)
{
    assert(GetCurrentThreadId() == consumer && code < 256);
    state->held[code] = down;
    key_number = code;
    key_events++;
}
static void qkbd_state_lift_all_keys(QKbdState *state)
{
    assert(GetCurrentThreadId() == consumer);
    memset(state->held, 0, sizeof(state->held));
}
static void qemu_input_queue_abs(QemuConsole *con, InputAxis axis, int n, int low, int high)
{
    assert(con && GetCurrentThreadId() == consumer && n >= low && n <= high);
    axes[axis] = n;
}
static void qemu_input_queue_btn(QemuConsole *con, InputButton button, bool down)
{
    assert(con && GetCurrentThreadId() == consumer);
    if (button == INPUT_BUTTON_WHEEL_UP || button == INPUT_BUTTON_WHEEL_DOWN) {
        if (down) {
            wheel += button == INPUT_BUTTON_WHEEL_UP ? 1 : -1;
        }
    } else if (down) {
        buttons |= 1u << button;
    } else {
        buttons &= ~(1u << button);
    }
}
static void qemu_input_event_sync(void)
{
    assert(GetCurrentThreadId() == consumer);
    syncs++;
}
#define ShowWindow test_show
#define GetFocus() (g_atomic_int_get(&focused) ? window : NULL)
#define GetCapture() capture
#define SetCapture(hwnd) (capture = (hwnd))
#define ReleaseCapture() (capture = NULL)
#include "morph_input.inc"
#include "qemu_ramfb_view.inc"
#undef ShowWindow
#undef GetFocus
#undef GetCapture
#undef SetCapture
#undef ReleaseCapture

static void resize_window(WPARAM state)
{
    DWORD_PTR result;
    assert(SendMessageTimeoutW(window, WM_SIZE, state, MAKELPARAM(800, 600),
                               SMTO_ABORTIFHUNG | SMTO_BLOCK, 2000, &result));
}

static void send_test(UINT message, WPARAM wp, LPARAM lp)
{
    DWORD_PTR result;
    assert(SendMessageTimeoutW(window, message, wp, lp, SMTO_ABORTIFHUNG | SMTO_BLOCK,
                               2000, &result));
}

static void test_input(MorphView *view)
{
    MorphInput *input = &view->input;
    key_events = syncs = 0;
    g_atomic_int_set(&focused, 1);
    send_test(WM_KEYDOWN, 'A', 0x1e << 16);
    ops->dpy_refresh(listener);
    assert(!key_events && !input->ready); /* display only */
    g_atomic_int_set(&input->enabled, 1);
    ops->dpy_refresh(listener);
    g_atomic_int_set(&focused, 0);
    send_test(WM_KEYDOWN, 'A', 0x1e << 16);
    ops->dpy_refresh(listener);
    assert(!key_events);
    g_atomic_int_set(&focused, 1);
    send_test(WM_KEYDOWN, VK_CONTROL, 0x11d << 16);
    send_test(WM_KEYDOWN, 'A', 0x1e << 16);
    send_test(WM_KEYDOWN, 'A', (0x1e << 16) | (1u << 30));
    assert(!key_events); /* No QEMU calls from the window thread. */
    ops->dpy_refresh(listener);
    assert(key_events == 2 && key_number == 0x1e && input->kbd->held[0x9d]);
    send_test(WM_KEYUP, 'A', 0x1e << 16);
    send_test(WM_KEYDOWN, VK_RETURN, 0x11c << 16);
    ops->dpy_refresh(listener);
    assert(!input->kbd->held[0x1e] && input->kbd->held[0x9c]);

    RECT client;
    assert(GetClientRect(window, &client));
    RECT r = morph_viewport(4, 3, client.right, client.bottom);
    LPARAM origin = MAKELPARAM(r.left, r.top);
    send_test(WM_LBUTTONDOWN, 0, MAKELPARAM(-1, 0));
    ops->dpy_refresh(listener);
    assert(!syncs);
    send_test(WM_LBUTTONDOWN, 0, origin);
    ops->dpy_refresh(listener);
    assert(buttons == 1 && !axes[0] && !axes[1]);
    for (int i = 0; i < 30; i++) {
        send_test(WM_MOUSEMOVE, MK_LBUTTON, MAKELPARAM(r.right + i, r.bottom + i));
    }
    send_test(WM_LBUTTONUP, 0, MAKELPARAM(r.right + 1, r.bottom + 1));
    ops->dpy_refresh(listener);
    assert(!buttons && syncs == 3 && axes[0] == 32767 && axes[1] == 32767);
    POINT screen = { r.left + 10, r.top + 10 };
    assert(ClientToScreen(window, &screen));
    LPARAM pos = MAKELPARAM(screen.x, screen.y);
    send_test(WM_MOUSEWHEEL, MAKEWPARAM(0, 60), pos);
    send_test(WM_MOUSEWHEEL, MAKEWPARAM(0, 60), pos);
    send_test(WM_MOUSEWHEEL, MAKEWPARAM(0, -240), pos);
    ops->dpy_refresh(listener);
    assert(wheel == -1);
    wheel = 0;
    send_test(WM_RBUTTONDOWN, 0, origin);
    send_test(WM_MBUTTONDOWN, 0, origin);
    ops->dpy_refresh(listener);
    assert(buttons == 6);
    send_test(WM_KILLFOCUS, 0, 0);
    ops->dpy_refresh(listener);
    assert(!buttons && !input->kbd->held[0x9d] && !input->kbd->held[0x9c]);
    send_test(WM_KEYDOWN, VK_SHIFT, 0x2a << 16);
    ops->dpy_refresh(listener);
    assert(input->kbd->held[0x2a]);
    running = false;
    ops->dpy_refresh(listener);
    send_test(WM_KEYDOWN, 'A', 0x1e << 16);
    running = true;
    ops->dpy_refresh(listener);
    assert(!input->kbd->held[0x2a] && !input->kbd->held[0x1e]);
    for (unsigned i = 0; i <= G_N_ELEMENTS(input->events); i++) {
        send_test(WM_KEYDOWN, 'A', 0x1e << 16);
    }
    ops->dpy_refresh(listener);
    assert(!input->kbd->held[0x1e]);
    send_test(WM_KEYDOWN, 'A', 0x1e << 16);
    ops->dpy_refresh(listener);
    assert(input->kbd->held[0x1e]);
    resize_window(SIZE_MINIMIZED);
    ops->dpy_refresh(listener);
    assert(!input->kbd->held[0x1e]);
    resize_window(SIZE_RESTORED);
}

int main(void)
{
    consumer = GetCurrentThreadId();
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
        test_input(view);
        ops->dpy_refresh(listener);
        assert(view->input.ready);
        send_test(WM_LBUTTONDOWN, 0, MAKELPARAM(400, 300));
        surface.format = PIXMAN_a8r8g8b8;
        surface.width = 2;
        ops->dpy_refresh(listener);
        assert(view->frame.width == 2 && view->frame.pixels[16] == 255);
        assert(!buttons && !view->input.ready);
        ops->dpy_refresh(listener);
        assert(view->input.ready);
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
    puts("PASS: hidden Win32 listener, 1024 updates, keys, drag, wheel, focus, overflow, pause and teardown");
    return 0;
}
