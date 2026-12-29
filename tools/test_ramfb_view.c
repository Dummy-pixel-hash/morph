/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Exercise the real listener and Win32 thread with a synthetic console.
 * No QEMU process, virtual devices, visible window or screen captures. */
#include <assert.h>
#include <stddef.h>
#include <stdio.h>
#include <glib.h>
#include <dxgi.h>
#include <dwmapi.h>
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
    if (mode==SW_HIDE) { assert(hwnd==window); return; }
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
static unsigned paste_trace[4 * 128], paste_steps, hid_pending;
static bool paste_testing, hid_blocked;
static uint32_t guest_leds;
static int wheel, axes[2];
static HWND capture;
static gint focused;
static bool runstate_is_running(void) { return running; }
#define qkbd_state_init(c) g_new0(QKbdState, 1)
#define qkbd_state_free(k) g_free(k)
#define qemu_input_key_number_to_linux(n) (n)
#define QEMU_CAPS_LOCK_LED (1 << 2)
static bool qemu_input_keyboard_paste_idle(const QemuConsole *con)
{
    return con && !hid_blocked && !hid_pending;
}
static uint32_t qemu_input_get_leds_mask(const QemuConsole *con)
{
    assert(con);
    return guest_leds;
}
static void qkbd_state_key_event(QKbdState *state, unsigned code, bool down)
{
    assert(GetCurrentThreadId() == consumer && code < 256);
    state->held[code] = down;
    key_number = code;
    key_events++;
    if (paste_testing) {
        assert(paste_steps < G_N_ELEMENTS(paste_trace) && hid_pending < 4);
        paste_trace[paste_steps++] = code | (down ? 0x100 : 0);
        hid_pending++;
    }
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
/* Programmable main-loop fixtures. Scheduling only sets a bit: callbacks
 * execute when the designated consumer explicitly services them. */
typedef struct { void (*cb)(void *); void *opaque; volatile LONG pending; } QEMUBH;
typedef struct { void (*cb)(void *); void *opaque; bool armed; int64_t due; } QEMUTimer;
typedef enum { RUN_STATE_PAUSED, RUN_STATE_RUNNING } RunState;
typedef struct { void (*cb)(void *,bool,RunState); void *opaque; } VMChangeStateEntry;
static QEMUBH *bh;
static QEMUTimer *retry;
static VMChangeStateEntry *vm_handler;
static void (*reset_handler)(void *);
static void *reset_opaque;
static void qemu_register_reset(void (*cb)(void *), void *opaque)
{
    assert(!reset_handler);
    reset_handler = cb;
    reset_opaque = opaque;
}
static void qemu_unregister_reset(void (*cb)(void *), void *opaque)
{
    assert(reset_handler == cb && reset_opaque == opaque);
    reset_handler = NULL;
    reset_opaque = NULL;
}
static int64_t now_ms;
enum { QEMU_CLOCK_REALTIME = 1 };
static QEMUBH *qemu_bh_new(void (*cb)(void *),void *opaque)
{
    assert(!bh); bh=g_new0(QEMUBH,1); bh->cb=cb; bh->opaque=opaque; return bh;
}
static void qemu_bh_schedule(QEMUBH *b) { InterlockedExchange(&b->pending,1); }
static void qemu_bh_delete(QEMUBH *b)
{ assert(b==bh && GetCurrentThreadId()==consumer); bh=NULL; g_free(b); }
static QEMUTimer *timer_new_ms(int clock,void (*cb)(void *),void *opaque)
{
    assert(clock==QEMU_CLOCK_REALTIME && !retry);
    retry=g_new0(QEMUTimer,1); retry->cb=cb; retry->opaque=opaque; return retry;
}
static int64_t qemu_clock_get_ms(int clock)
{ assert(clock==QEMU_CLOCK_REALTIME); return now_ms; }
static void timer_mod(QEMUTimer *t,int64_t due) { t->due=due; t->armed=true; }
static void timer_del(QEMUTimer *t) { t->armed=false; }
static void timer_free(QEMUTimer *t) { assert(t==retry); retry=NULL; g_free(t); }
static VMChangeStateEntry *qemu_add_vm_change_state_handler(
    void (*cb)(void *,bool,RunState),void *opaque)
{
    assert(!vm_handler); vm_handler=g_new0(VMChangeStateEntry,1);
    vm_handler->cb=cb; vm_handler->opaque=opaque; return vm_handler;
}
static void qemu_del_vm_change_state_handler(VMChangeStateEntry *e)
{ assert(e==vm_handler); vm_handler=NULL; g_free(e); }
static void drain(void)
{
    assert(GetCurrentThreadId()==consumer);
    for(unsigned i=0;i<256;i++) {
        if(bh && InterlockedExchange(&bh->pending,0)) { bh->cb(bh->opaque); continue; }
        if(retry && retry->armed) {
            assert(retry->due>=now_ms); now_ms=retry->due;
            retry->armed=false; retry->cb(retry->opaque); continue;
        }
        return;
    }
    assert(0 && "synthetic main loop failed to quiesce");
}
static void change_running(bool to)
{
    running=to; assert(vm_handler);
    vm_handler->cb(vm_handler->opaque,to,to?RUN_STATE_RUNNING:RUN_STATE_PAUSED);
    drain();
}

/* Capture neither the real screen nor hardware. WM_PAINT draws into an
 * always-private offscreen DIB, including when the actual HWND is hidden. */
static HDC paint_dc;
static HBITMAP paint_bitmap;
static HGDIOBJ paint_original;
static HDC fixture_begin(HWND hwnd, PAINTSTRUCT *ps)
{
    ValidateRect(hwnd,NULL); assert(!paint_dc); memset(ps,0,sizeof(*ps));
    paint_dc=CreateCompatibleDC(NULL); assert(paint_dc);
    BITMAPINFO info={0}; info.bmiHeader.biSize=sizeof(BITMAPINFOHEADER);
    info.bmiHeader.biWidth=800; info.bmiHeader.biHeight=-600;
    info.bmiHeader.biPlanes=1; info.bmiHeader.biBitCount=32;
    void *private_bits=NULL;
    paint_bitmap=CreateDIBSection(paint_dc,&info,DIB_RGB_COLORS,&private_bits,NULL,0);
    assert(paint_bitmap && private_bits);
    paint_original=SelectObject(paint_dc,paint_bitmap); assert(paint_original && paint_original!=HGDI_ERROR);
    ps->hdc=paint_dc; return paint_dc;
}
static BOOL fixture_end(HWND hwnd,const PAINTSTRUCT *ps)
{
    (void)hwnd; assert(paint_dc && ps->hdc==paint_dc);
    SelectObject(paint_dc,paint_original); DeleteObject(paint_bitmap);
    DeleteDC(paint_dc); paint_dc=NULL; return TRUE;
}

/* Fake renderer for scheduler/status/teardown only. Do NOT include the real
 * morph_present_d3d11.inc, link D3D, initialize a real adapter or draw pixels
 * on a physical display. These cases do not verify shaders, COM calls or driver. */
typedef struct { void *dev,*swap; HANDLE latency; } MorphD3D;
static volatile LONG fixture_phase,fixture_calls,fixture_opens,fixture_closes;
static volatile LONG hold_submit,force_second_loss;
static HANDLE initial_ok,blocked_submit,unblock_submit;
static HRESULT fixture_probe(void *swap,UINT sync,UINT flags)
{
    assert(swap && !sync && flags==DXGI_PRESENT_TEST); return S_OK;
}
#define MC(o,op,...) fixture_probe(o,__VA_ARGS__)
static HRESULT morph_d3d_open(MorphD3D *p,HWND hwnd)
{
    assert(hwnd && !p->dev && GetCurrentThreadId()!=consumer);
    p->dev=p; p->swap=p; p->latency=CreateEventW(NULL,TRUE,TRUE,NULL);
    assert(p->latency); InterlockedIncrement(&fixture_opens); return S_OK;
}
static void morph_d3d_close(MorphD3D *p)
{
    if (p->latency) { CloseHandle(p->latency); InterlockedIncrement(&fixture_closes); }
    memset(p,0,sizeof(*p));
}
static HRESULT morph_d3d_present(MorphD3D *p,const MorphSnapshot *s,UINT w,UINT h,MorphStats *stats)
{
    (void)stats; assert(p->dev && w && h && GetCurrentThreadId()!=consumer);
    if (!s->width) { return S_OK; }
    LONG phase=InterlockedIncrement(&fixture_phase);
    InterlockedIncrement(&fixture_calls);
    if (phase==1) { return DXGI_ERROR_WAS_STILL_DRAWING; }
    if (phase==2) { return DXGI_STATUS_OCCLUDED; }
    if (phase==3 || InterlockedCompareExchange(&force_second_loss,0,0)) {
        return DXGI_ERROR_DEVICE_REMOVED;
    }
    if (InterlockedCompareExchange(&hold_submit,0,0)) {
        SetEvent(blocked_submit);
        assert(WaitForSingleObject(unblock_submit,3000)==WAIT_OBJECT_0);
    }
    SetEvent(initial_ok); return S_OK;
}
static HRESULT fixture_cloak(HWND hwnd,DWORD name,void *out,DWORD bytes)
{
    assert(hwnd && name==DWMWA_CLOAKED && bytes==sizeof(DWORD));
    *(DWORD *)out=0; return S_OK;
}
#define MORPH_WITH_D3D11 1
#define DwmGetWindowAttribute fixture_cloak
#define IsWindowVisible(hwnd) ((void)(hwnd),TRUE)
#define MonitorFromRect(rect,flags) ((void)(rect),(void)(flags),(HMONITOR)(UINT_PTR)1)
static gint fixture_ctrl;
#define GetKeyState(key) ((SHORT)((key) == VK_CONTROL && g_atomic_int_get(&fixture_ctrl) ? 0x8000 : 0))
#define BeginPaint fixture_begin
#define EndPaint fixture_end

/* These APIs never reach the real clipboard or create a real dialog. */
static uint16_t clipboard_text[128];
static bool clipboard_open, clipboard_locked;
static unsigned clipboard_reads, confirmations, notices;
static DWORD clipboard_sequence = 1;
static int confirm_result;
static size_t clipboard_bytes;
static void (*confirm_hook)(void *);
static void *confirm_opaque;
static int fixture_message(HWND hwnd, const WCHAR *message, const WCHAR *title, UINT flags)
{
    assert(hwnd == window && message && title);
    if (flags & MB_YESNO) {
        assert(flags & MB_DEFBUTTON2);
        confirmations++;
        if (confirm_hook) {
            confirm_hook(confirm_opaque);
        }
        return confirm_result;
    }
    notices++;
    return IDOK;
}
static BOOL fixture_clipboard_open(HWND hwnd)
{
    assert(hwnd == window && !clipboard_open && confirm_result == IDYES && confirmations);
    clipboard_open = true;
    clipboard_reads++;
    return TRUE;
}
static HANDLE fixture_clipboard_data(UINT format)
{
    assert(clipboard_open && format == CF_UNICODETEXT);
    return clipboard_text;
}
static size_t fixture_clipboard_size(HGLOBAL data)
{
    assert(data == clipboard_text);
    return clipboard_bytes;
}
static void *fixture_clipboard_lock(HGLOBAL data)
{
    assert(data == clipboard_text && clipboard_open && !clipboard_locked);
    clipboard_locked = true;
    return data;
}
static BOOL fixture_clipboard_unlock(HGLOBAL data)
{
    assert(data == clipboard_text && clipboard_locked);
    clipboard_locked = false;
    return TRUE;
}
static BOOL fixture_clipboard_close(void)
{
    assert(clipboard_open && !clipboard_locked);
    clipboard_open = false;
    return TRUE;
}

#define MessageBoxW fixture_message
#define GetClipboardSequenceNumber() clipboard_sequence
#define OpenClipboard fixture_clipboard_open
#define GetClipboardData fixture_clipboard_data
#define GlobalSize fixture_clipboard_size
#define GlobalLock fixture_clipboard_lock
#define GlobalUnlock fixture_clipboard_unlock
#define CloseClipboard fixture_clipboard_close
#define ShowWindow test_show
#define GetForegroundWindow() GetFocus()
#define GetFocus() (g_atomic_int_get(&focused) ? window : NULL)
#define GetCapture() capture
#define SetCapture(hwnd) (capture = (hwnd))
#define ReleaseCapture() (capture = NULL)
#include "morph_text_paste.inc"
#include "morph_input.inc"
#include "morph_clipboard.h"
#include "morph_clip_channel.inc"
#include "morph_graphics_surface.inc"
#include "morph_graphics_window.h"
#include "qemu_ramfb_view.inc"
#undef BeginPaint
#undef EndPaint
#undef GetKeyState
#undef DwmGetWindowAttribute
#undef MonitorFromRect
#undef IsWindowVisible
#undef MessageBoxW
#undef GetClipboardSequenceNumber
#undef OpenClipboard
#undef GetClipboardData
#undef GlobalSize
#undef GlobalLock
#undef GlobalUnlock
#undef CloseClipboard
#undef ShowWindow
#undef GetForegroundWindow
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

/* Drive the request through the same window message as the USB callback.
 * The only permitted effect before confirmation is a single host prompt. */
static void test_clip_request(MorphView *view)
{
    unsigned prompts = confirmations, reads = clipboard_reads;
    MorphClipReport r;
    assert(mc_transfer(&view->clip, &r, true, GetTickCount64()) && r.kind == MC_OFF);
    r = mc_report(MC_REQUEST, r.serial);
    assert(mc_transfer(&view->clip, &r, false, GetTickCount64()));
    assert(mc_state(&view->clip) == MC_DISABLED);
    send_test(MORPH_CLIP_REQUEST, r.serial + 1, 0); /* stale */
    assert(confirmations == prompts);
    confirm_result = IDYES;
    send_test(MORPH_CLIP_REQUEST, r.serial, 0);
    assert(confirmations == prompts + 1 && mc_state(&view->clip) == MC_WAITING);
    send_test(MORPH_CLIP_REQUEST, r.serial, 0); /* never toggle off */
    assert(confirmations == prompts + 1 && mc_state(&view->clip) == MC_WAITING);
    WCHAR title[128];
    assert(GetWindowTextW(window, title, ARRAYSIZE(title)) && wcsstr(title, L"Waiting for guest clipboard"));
    send_test(WM_SYSCOMMAND, MORPH_SC_SHARE, 0);
    assert(mc_state(&view->clip) == MC_DISABLED && clipboard_reads == reads);
    assert(GetWindowTextW(window, title, ARRAYSIZE(title)) && !wcsstr(title, L"Waiting for guest clipboard"));
    assert(mc_transfer(&view->clip, &r, true, GetTickCount64()));
    r = mc_report(MC_REQUEST, r.serial);
    assert(!mc_transfer(&view->clip, &r, false, GetTickCount64()));
}

static void test_direct_clip(MorphView *view)
{
    MorphClipChannel *clip = &view->clip;
    MorphInput *input = &view->input;
    unsigned prompts = confirmations, reads = clipboard_reads;
    AcquireSRWLockExclusive(&clip->lock);
    clip->prompt_used = false; /* new synthetic device with explicit Start consent */
    view->clip_grant = true;
    mc_reset_locked(clip, false);
    ReleaseSRWLockExclusive(&clip->lock);
    MorphClipReport r;
    assert(mc_transfer(clip, &r, true, GetTickCount64()) && r.kind == MC_OFF);
    send_test(MORPH_CLIP_REQUEST, r.serial, 0); /* not a real HID request */
    assert(mc_state(clip) == MC_DISABLED && view->clip_grant);
    r = mc_report(MC_REQUEST, r.serial);
    assert(mc_transfer(clip, &r, false, GetTickCount64()));
    send_test(MORPH_CLIP_REQUEST, r.serial + 1, 0);
    assert(view->clip_grant && mc_state(clip) == MC_DISABLED);
    send_test(MORPH_CLIP_REQUEST, r.serial, 0);
    assert(!view->clip_grant && mc_state(clip) == MC_WAITING && confirmations == prompts);
    assert(mc_transfer(clip, &r, true, GetTickCount64()) && r.kind == MC_HELLO);
    assert(mc_transfer(clip, &r, false, GetTickCount64()));
    send_test(WM_TIMER, MORPH_CLIP_TIMER, 0); /* capture baseline only */
    assert(mc_state(clip) == MC_SHARING && clipboard_reads == reads);
    for (int cancel = 0; cancel < 3; ++cancel) {
        AcquireSRWLockExclusive(&clip->lock);
        clip->offer = mc_report(MC_TEXT, clip->offer.serial + 1);
        clip->offer.units = 1; clip->offer.text[0] = 'a';
        clip->offer_since = GetTickCount64();
        ReleaseSRWLockExclusive(&clip->lock);
        unsigned before = key_events;
        g_atomic_int_set(&fixture_ctrl, 1);
        send_test(WM_KEYDOWN, VK_CONTROL, 0x1d << 16);
        send_test(WM_KEYDOWN, 'V', 0x2f << 16);
        send_test(WM_KEYUP, 'V', 0x2f << 16);
        g_atomic_int_set(&fixture_ctrl, 0);
        send_test(WM_KEYUP, VK_CONTROL, 0x1d << 16);
        assert(input->clip_deadline && input->count == 4);
        bh->cb(bh->opaque);
        assert(key_events == before && retry->armed);
        if (cancel == 1) { send_test(WM_KILLFOCUS, 0, 0); }
        if (cancel == 2) {
            AcquireSRWLockExclusive(&input->lock);
            input->clip_deadline = 1;
            ReleaseSRWLockExclusive(&input->lock);
        }
        assert(mc_transfer(clip, &r, true, GetTickCount64()) && r.kind == MC_TEXT);
        r = mc_report(MC_ACK, r.serial);
        assert(mc_transfer(clip, &r, false, GetTickCount64()));
        send_test(WM_TIMER, MORPH_CLIP_TIMER, 0);
        drain();
        assert(!input->count && !input->clip_deadline && !input->kbd->held[0x1d] && !input->kbd->held[0x2f]);
        assert(key_events == before + (cancel ? 0 : 4));
    }
    send_test(WM_SYSCOMMAND, MORPH_SC_SHARE, 0);
    assert(mc_state(clip) == MC_DISABLED && !view->clip_grant && prompts == confirmations);
    assert(clipboard_reads == reads);
}

static void test_input(MorphView *view)
{
    MorphInput *input = &view->input;
    key_events = syncs = 0;
    g_atomic_int_set(&focused, 1);
    send_test(WM_SYSCOMMAND, MORPH_SC_SHARE, 0);
    assert(mc_state(&view->clip) == MC_ABSENT);
    send_test(WM_KEYDOWN, 'A', 0x1e << 16);
    drain();
    assert(!key_events && !input->ready); /* display only */
    assert(listener->interval == 250);
    g_atomic_int_set(&input->enabled, 1);
    qemu_bh_schedule(input->wake); drain();
    assert(input->ready);
    AcquireSRWLockExclusive(&view->clip.lock);
    view->clip.attached = true;
    mc_reset_locked(&view->clip, false);
    ReleaseSRWLockExclusive(&view->clip.lock);
    test_clip_request(view);
    confirm_result = IDNO;
    send_test(WM_SYSCOMMAND, MORPH_SC_SHARE, 0);
    assert(mc_state(&view->clip) == MC_DISABLED);
    confirm_result = IDYES;
    send_test(WM_SYSCOMMAND, MORPH_SC_SHARE, 0);
    assert(mc_state(&view->clip) == MC_WAITING);
    send_test(WM_SYSCOMMAND, MORPH_SC_SHARE, 0);
    assert(mc_state(&view->clip) == MC_DISABLED);
    AcquireSRWLockExclusive(&view->clip.lock);
    view->clip.attached = false;
    ReleaseSRWLockExclusive(&view->clip.lock);
    g_atomic_int_set(&focused, 0);
    send_test(WM_KEYDOWN, 'A', 0x1e << 16);
    drain();
    assert(!key_events && listener->interval == 250);
    g_atomic_int_set(&focused, 1);
    send_test(WM_KEYDOWN, VK_CONTROL, 0x11d << 16);
    send_test(WM_KEYDOWN, 'A', 0x1e << 16);
    send_test(WM_KEYDOWN, 'A', (0x1e << 16) | (1u << 30));
    assert(!key_events); /* No QEMU calls from the window thread. */
    drain();
    assert(key_events == 2 && key_number == 0x1e && input->kbd->held[0x9d]);
    assert(listener->interval == 33 && view->quiet == 0);
    send_test(WM_KEYUP, 'A', 0x1e << 16);
    send_test(WM_KEYDOWN, VK_RETURN, 0x11c << 16);
    drain();
    assert(!input->kbd->held[0x1e] && input->kbd->held[0x9c]);

    RECT client;
    assert(GetClientRect(window, &client));
    RECT r = morph_viewport(4, 3, client.right, client.bottom);
    LPARAM origin = MAKELPARAM(r.left, r.top);
    send_test(WM_LBUTTONDOWN, 0, MAKELPARAM(-1, 0));
    drain();
    assert(!syncs);
    send_test(WM_LBUTTONDOWN, 0, origin);
    drain();
    assert(buttons == 1 && !axes[0] && !axes[1]);
    for (int i = 0; i < 30; i++) {
        send_test(WM_MOUSEMOVE, MK_LBUTTON, MAKELPARAM(r.right + i, r.bottom + i));
    }
    send_test(WM_LBUTTONUP, 0, MAKELPARAM(r.right + 1, r.bottom + 1));
    drain();
    assert(!buttons && syncs == 3 && axes[0] == 32767 && axes[1] == 32767);
    POINT screen = { r.left + 10, r.top + 10 };
    assert(ClientToScreen(window, &screen));
    LPARAM pos = MAKELPARAM(screen.x, screen.y);
    send_test(WM_MOUSEWHEEL, MAKEWPARAM(0, 60), pos);
    send_test(WM_MOUSEWHEEL, MAKEWPARAM(0, 60), pos);
    send_test(WM_MOUSEWHEEL, MAKEWPARAM(0, -240), pos);
    drain();
    assert(wheel == -1);
    wheel = 0;
    send_test(WM_RBUTTONDOWN, 0, origin);
    send_test(WM_MBUTTONDOWN, 0, origin);
    drain();
    assert(buttons == 6);
    send_test(WM_KILLFOCUS, 0, 0);
    drain();
    assert(!buttons && !input->kbd->held[0x9d] && !input->kbd->held[0x9c]);
    /* Mouse motion after dismissing the menu must not cancel a confirmed paste. */
    unsigned prior = key_events;
    confirm_result = IDYES;
    clipboard_text[0] = 'a'; clipboard_bytes = 4;
    send_test(WM_SYSCOMMAND, MORPH_SC_PASTE, 0);
    send_test(WM_MOUSEMOVE, 0, origin);
    drain();
    assert(key_events == prior + 2 && key_number == 0x1e && !input->kbd->held[0x1e]);
    /* Drain exactly one bottom half from a burst; other work must yield. */
    unsigned at=key_events;
    for (int i=0;i<13;i++) { send_test(WM_KEYDOWN,'B',0x30 << 16); }
    assert(InterlockedExchange(&bh->pending,0)); bh->cb(bh->opaque);
    assert(key_events==at+6 && retry->armed);
    drain(); assert(key_events==at+13 && !retry->armed);
    send_test(WM_KEYUP,'B',0x30 << 16); drain();
    send_test(WM_KEYDOWN, VK_SHIFT, 0x2a << 16);
    drain();
    assert(input->kbd->held[0x2a]);
    change_running(false);
    send_test(WM_KEYDOWN, 'A', 0x1e << 16);
    change_running(true);
    assert(!input->kbd->held[0x2a] && !input->kbd->held[0x1e]);
    /* Stall the consumer: at capacity a trailing move can make room for a
     * button release. Another move must not wipe out the queued click. */
    at = key_events;
    unsigned pointer_syncs = syncs;
    send_test(WM_LBUTTONDOWN, 0, origin);
    for (unsigned i = 0; i < G_N_ELEMENTS(input->events) - 2; i++) {
        send_test(i % 2 ? WM_KEYUP : WM_KEYDOWN, 'B', 0x30 << 16);
    }
    send_test(WM_MOUSEMOVE, MK_LBUTTON, origin);
    send_test(WM_LBUTTONUP, 0, origin);
    send_test(WM_MOUSEMOVE, 0, origin);
    drain();
    assert(key_events == at + G_N_ELEMENTS(input->events) - 2);
    assert(syncs == pointer_syncs + 2 && !buttons && !input->kbd->held[0x30]);
    for (unsigned i = 0; i <= G_N_ELEMENTS(input->events); i++) {
        send_test(WM_KEYDOWN, 'A', 0x1e << 16);
    }
    drain();
    assert(!input->kbd->held[0x1e]);
    AcquireSRWLockExclusive(&view->clip.lock);
    view->clip.attached = true;
    ReleaseSRWLockExclusive(&view->clip.lock);
    test_direct_clip(view);
    send_test(WM_KEYDOWN, 'A', 0x1e << 16);
    drain();
    assert(input->kbd->held[0x1e]);
    resize_window(SIZE_MINIMIZED);
    drain();
    assert(!input->kbd->held[0x1e]);
    resize_window(SIZE_RESTORED);
}

/* Simulate a successful GDI paint on our own hidden HWND. The product
 * additionally requires a submitted generation before arming the keyboard. */
static void paint_and_drain(void)
{
    send_test(WM_PAINT,0,0); drain();
}

static void mock_gpu_case(QemuConsole *c)
{
    Error *error=NULL; initial_ok=CreateEventW(NULL,TRUE,FALSE,NULL);
    blocked_submit=CreateEventW(NULL,TRUE,FALSE,NULL); unblock_submit=CreateEventW(NULL,TRUE,FALSE,NULL);
    assert(initial_ok && blocked_submit && unblock_submit);
    MorphView *v=morph_view_start(c,true,true,&error); assert(v && !error);
    assert(WaitForSingleObject(ready,3000)==WAIT_OBJECT_0 && !IsWindowVisible(window));
    ops->dpy_refresh(listener);
    assert(WaitForSingleObject(initial_ok,5000)==WAIT_OBJECT_0);
    for(unsigned i=0;i<3000 && (uint64_t)InterlockedCompareExchange64(&v->input.displayed_generation,0,0)!=v->frame.generation;i++) {
        Sleep(1); /* wait only for this fixture's own worker */
    }
    g_atomic_int_set(&v->input.enabled,1); g_atomic_int_set(&focused,1);
    qemu_bh_schedule(bh); drain(); assert(v->input.ready);
    assert(InterlockedCompareExchange(&fixture_opens,0,0)==2);
    if (v->stats.enabled) {
        assert(v->stats.counter[MS_DEVICE_LOSS]==1 && v->stats.counter[MS_RECOVER]==1);
    }
    InterlockedExchange(&hold_submit,1); send_test(WM_PAINT,0,0);
    assert(WaitForSingleObject(blocked_submit,3000)==WAIT_OBJECT_0);
    unsigned before=key_events, updates=c->updates;
    v->quiet=32;
    morph_refresh_interval(v);
    assert(listener->interval==250);
    send_test(WM_KEYDOWN,'A',0x1e << 16); drain();
    assert(key_events==before+1 && v->input.kbd->held[0x1e] && c->updates==updates);
    assert(listener->interval==16 && v->quiet==0);
    send_test(WM_KEYUP,'A',0x1e << 16); drain();
    InterlockedExchange(&hold_submit,0); SetEvent(unblock_submit);
    InterlockedExchange(&force_second_loss,1); send_test(WM_PAINT,0,0);
    assert(WaitForSingleObject(v->render_done,3000)==WAIT_OBJECT_0);
    drain(); assert(!v->input.ready && g_atomic_int_get(&v->presentation_failed));
    assert(fixture_opens==fixture_closes && fixture_calls>=5);
    morph_view_stop(v);
    assert(WaitForSingleObject(worker,3000)==WAIT_OBJECT_0 && !bh && !retry && !vm_handler);
    CloseHandle(worker); CloseHandle(initial_ok); CloseHandle(blocked_submit); CloseHandle(unblock_submit);
}

static void change_clipboard(void *opaque)
{
    (void)opaque;
    clipboard_sequence++;
}

static void test_paste_only(void)
{
    MorphView view = { 0 };
    MorphInput *input = &view.input;
    QemuConsole console = { 0 };
    QKbdState keyboard = { 0 };
    QEMUBH wake = { 0 };
    bool activity;
    uint16_t scans[MORPH_PASTE_LIMIT];
    uint16_t full[MORPH_PASTE_LIMIT + 2];
    consumer = GetCurrentThreadId();
    paste_testing = true;
    window = (HWND)(UINT_PTR)1; /* no actual HWND is created or used */
    input->kbd = &keyboard;
    input->wake = &wake;
    input->displayed_generation = 1;
    for (unsigned ch = 0; ch < 128; ch++) {
        unsigned code = morph_paste_scan(ch);
        assert(!!code == (ch >= ' ' && ch <= '~'));
        assert((code & 0x7f) != 0x1c); /* never Enter */
    }
    assert(morph_paste_scan('A') == (0x1e | MORPH_PASTE_SHIFT | MORPH_PASTE_LETTER));
    assert(morph_paste_scan('?') == (0x35 | MORPH_PASTE_SHIFT));
    assert(morph_paste_scan('@') == (0x03 | MORPH_PASTE_SHIFT));
    assert(morph_paste_scan('\\') == 0x2b && morph_paste_scan(' ') == 0x39);
    assert(!morph_paste_decode((uint16_t[]){ 0 }, 2, scans));
    assert(!morph_paste_decode((uint16_t[]){ 'x' }, 2, scans));
    assert(!morph_paste_decode((uint16_t[]){ 'x', 0 }, 3, scans));
    const uint16_t invalid[] = { '\r', '\n', '\t', 0x1b, 0x7f, 0xe9, 0xd800, 0xdc00 };
    for (unsigned i = 0; i < G_N_ELEMENTS(invalid); i++) {
        scans[0] = 0xdead;
        assert(!morph_paste_decode((uint16_t[]){ 'x', invalid[i], 0 }, 6, scans));
        assert(scans[0] == 0xdead);
    }
    for (unsigned i = 0; i < MORPH_PASTE_LIMIT + 1; i++) {
        full[i] = '!';
    }
    full[MORPH_PASTE_LIMIT + 1] = 0;
    assert(!morph_paste_decode(full, sizeof(full), scans));
    full[MORPH_PASTE_LIMIT] = 0;
    assert(morph_paste_decode(full, sizeof(full), scans) == MORPH_PASTE_LIMIT);
    uint16_t padded[4096] = { 'o', 'k', 0 };
    assert(morph_paste_decode(padded, sizeof(padded), scans) == 2);
    assert(morph_paste_decode(padded, sizeof(padded) - 1, scans) == 2);
    assert(MORPH_PASTE_LIMIT <= G_N_ELEMENTS(input->events));

    g_atomic_int_set(&focused, 1);
    confirm_result = IDYES;
    morph_request_paste(window, input);
    assert(!clipboard_reads && !confirmations); /* disarmed */
    input->enabled = 1;
    morph_request_paste(window, input);
    assert(!clipboard_reads && !confirmations); /* not usable */
    input->ready = 1;
    g_atomic_int_set(&focused, 0);
    morph_request_paste(window, input);
    assert(!clipboard_reads && !confirmations);
    g_atomic_int_set(&focused, 1);
    confirm_result = IDNO;
    morph_request_paste(window, input);
    assert(!clipboard_reads && confirmations == 1);
    confirm_result = IDYES;
    confirm_hook = morph_view_reset;
    confirm_opaque = &view;
    morph_request_paste(window, input);
    assert(!clipboard_reads && confirmations == 2); /* reset during confirmation */
    confirm_hook = NULL;
    morph_input_pump(input, &console, true, 1, &activity);

    clipboard_text[0] = 'A'; clipboard_text[1] = '\n'; clipboard_bytes = 6;
    morph_request_paste(window, input);
    assert(clipboard_reads == 1 && notices == 1 && !input->count && !clipboard_open);
    clipboard_text[1] = 'z';
    input->count = G_N_ELEMENTS(input->events) - 1;
    morph_request_paste(window, input);
    assert(clipboard_reads == 2 && notices == 2 && input->count == G_N_ELEMENTS(input->events) - 1);
    morph_input_reset(input);
    morph_input_pump(input, &console, true, 1, &activity);
    input->count = 1;
    input->events[0].kind = MORPH_MOVE;
    morph_request_paste(window, input);
    assert(clipboard_reads == 3 && input->count == 2 && !paste_steps);
    hid_blocked = true;
    assert(morph_input_pump(input, &console, true, 1, &activity) == 10);
    assert(!activity && !paste_steps);
    hid_blocked = false;
    assert(morph_input_pump(input, &console, true, 1, &activity) == 10);
    const unsigned upper_a[] = { 0x12a, 0x11e, 0x1e, 0x2a };
    assert(activity && paste_steps == 4 && !memcmp(paste_trace, upper_a, sizeof(upper_a)));
    assert(!keyboard.held[0x2a] && !keyboard.held[0x1e]);
    unsigned reports = hid_pending;
    hid_pending = 0;
    now_ms += 19;
    assert(morph_input_pump(input, &console, true, 1, &activity) == 10);
    assert(!activity && paste_steps == 4); /* even a fast guest cannot bypass pacing */
    now_ms++;
    hid_pending = reports;
    assert(morph_input_pump(input, &console, true, 1, &activity) == 10);
    assert(!activity && paste_steps == 4); /* guest hasn't drained previous reports */
    hid_pending = 0;
    guest_leds = QEMU_CAPS_LOCK_LED;
    assert(!morph_input_pump(input, &console, true, 1, &activity));
    const unsigned lower_z_caps[] = { 0x12a, 0x12c, 0x2c, 0x2a };
    assert(activity && paste_steps == 8 && !memcmp(paste_trace + 4, lower_z_caps, sizeof(lower_z_caps)));

    confirm_hook = change_clipboard;
    morph_request_paste(window, input);
    assert(clipboard_reads == 3 && notices == 3 && !input->count);
    confirm_hook = NULL;

    for (unsigned cause = 0; cause < 7; cause++) {
        input->enabled = input->ready = 1;
        input->displayed_generation = 1;
        hid_pending = 0;
        g_atomic_int_set(&focused, 1);
        morph_request_paste(window, input);
        assert(input->count == 2);
        assert(morph_input_pump(input, &console, true, 1, &activity) == 10);
        assert(activity && !keyboard.held[0x2a] && !keyboard.held[0x1e]);
        unsigned before = paste_steps;
        hid_pending = 0;
        now_ms += 20;
        switch (cause) {
        case 0: g_atomic_int_set(&focused, 0); break;
        case 1: morph_cancel_capture(window, input); break;
        case 2: morph_view_reset(&view); break;
        case 3: running = false; break;
        case 4: input->displayed_generation = 2; break;
        case 5: input->enabled = 0; break;
        case 6: now_ms += 3000; break;
        }
        assert(!morph_input_pump(input, &console, true, 1, &activity));
        assert(!activity && !input->count && paste_steps == before);
        running = true;
        morph_input_pump(input, &console, true, 1, &activity);
    }
    puts("RAMFB synthetic clipboard tests passed");
}

int main(int argc, char **argv)
{
    if (argc == 2 && !strcmp(argv[1], "--paste-only")) {
        test_paste_only();
        return 0;
    }
    /* Synthetic client coordinates must use the same physical pixel space
     * as the window thread, even on a host with non-100% display scaling. */
    HANDLE prior_dpi = morph_thread_dpi((HANDLE)(LONG_PTR)-4);
    consumer=GetCurrentThreadId();
    uint8_t px[60]={0};
    DisplaySurface surface={PIXMAN_x8r8g8b8,4,3,20,px};
    QemuConsole console={&surface,0};
    ready=CreateEventW(NULL,FALSE,FALSE,NULL); assert(ready);
    for (int run=0;run<2;run++) {
        Error *error=NULL;
        surface.format=PIXMAN_x8r8g8b8; surface.width=4; console.surface=&surface;
        MorphView *v=morph_view_start(&console,false,false,&error);
        assert(v && !error && listener && ops->dpy_refresh);
        assert(WaitForSingleObject(ready,3000)==WAIT_OBJECT_0 && !IsWindowVisible(window));
        unsigned before=console.updates;
        resize_window(SIZE_MINIMIZED); ops->dpy_refresh(listener);
        assert(listener->interval==250 && console.updates==before);
        resize_window(SIZE_RESTORED);
        px[40]=92; ops->dpy_refresh(listener); paint_and_drain();
        assert(v->frame.width==4 && v->frame.pixels[32]==92);
        for(unsigned i=0;i<40;i++) { ops->dpy_refresh(listener); }
        assert(listener->interval==250); /* static adaptive backoff */
        before=console.updates; test_input(v);
        assert(before==console.updates); /* no refresh for all those keystrokes */
        ops->dpy_refresh(listener); paint_and_drain(); assert(v->input.ready);
        send_test(WM_LBUTTONDOWN,0,MAKELPARAM(400,300)); drain();
        uint64_t old=v->frame.generation;
        surface.format=PIXMAN_a8r8g8b8; surface.width=2;
        ops->dpy_refresh(listener); drain();
        assert(v->frame.generation>old && !buttons);
        paint_and_drain(); assert(v->input.ready && v->frame.width==2);
        MorphInputEvent stale={.kind=MORPH_BUTTON,.code=0,.down=true,.generation=old};
        assert(morph_enqueue(&v->input,stale)); drain(); assert(!buttons);
        console.surface=NULL; ops->dpy_refresh(listener); paint_and_drain(); assert(!v->input.ready);
        qemu_bh_schedule(bh); timer_mod(retry,now_ms+2); /* both pending at teardown */
        morph_view_stop(v);
        assert(!listener && WaitForSingleObject(worker,3000)==WAIT_OBJECT_0);
        assert(!bh && !retry && !vm_handler); CloseHandle(worker);
    }
    console.surface=&surface; surface.width=4; surface.format=PIXMAN_x8r8g8b8;
    mock_gpu_case(&console);
    CloseHandle(ready);
    if (prior_dpi) { morph_thread_dpi(prior_dpi); }
    puts("PASS: synthetic main-loop dispatch, input/geometry safety, mocked DXGI pacing, delayed uploads and failure teardown");
    return 0;
}
