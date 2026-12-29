/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Drive the production guest poll, HID control handler, mailbox and copy
 * logic end to end. Only the Windows and USB host-controller edges are fake. */
#include <windows.h>
#include <hidsdi.h>
#define MORPH_CLIP_CONTROL_TEST 1
#include "test_clipboard.c" /* two isolated synthetic desktops */

enum { HID_GET_REPORT = 0xa101, HID_SET_REPORT = 0x2109,
       HID_GET_IDLE = 0xa102, HID_SET_IDLE = 0x210a, InterfaceRequest = 0x8100,
       USB_REQ_GET_DESCRIPTOR = 6, USB_DT_HID = 0x21, USB_DT_REPORT = 0x22,
       USB_RET_STALL = -3, MORPH_CLIP_REQUEST = WM_APP + 3 };
typedef struct { bool config; uint8_t data_buf[4096]; } USBDevice;
typedef struct { int status, actual_length; } USBPacket;
typedef struct {
    USBDevice parent;
    uint32_t observed, posted_serial;
    bool posted;
} MorphClipDevice;
typedef struct {
    struct { int enabled; } input;
    int presentation_failed, clip_changed;
    HWND render_hwnd;
    MorphClipChannel clip;
} MorphView;
static MorphClipDevice dev;
static MorphView view;
static unsigned posts;
static bool post_ok;
static uint32_t notified;
static bool post(HWND h, UINT msg, uint32_t revision, int ignored)
{
    assert(h == viewer && msg == MORPH_CLIP_REQUEST && !ignored);
    ++posts;
    notified = revision;
    return post_ok;
}
#define PostMessageW post
#define mc_view() (&view)
#define usb_desc_handle_control(...) (-1)
#define runstate_is_running() true
#define g_atomic_int_get(n) (*(n))
#define g_atomic_int_exchange(n, x) InterlockedExchange((LONG *)(n), (x))
#define SetEvent(h) ((void)0)
#define MIN(a,b) ((a) < (b) ? (a) : (b))
static ULONGLONG fake_tick(void) { return now; }
#define GetTickCount64() fake_tick()
#include "qemu_usb_clipboard.inc"

/* Like QEMU do_parameter: OUT payload consumed before dispatch, IN after. */
static int get_size;
static int transfer(int request, int value, int index, int length, void *report)
{
    USBDevice *usb = &dev.parent;
    bool get = request == HID_GET_REPORT;
    USBPacket p = { .actual_length = get ? 0 : length };
    memset(usb->data_buf, 0xa5, sizeof(usb->data_buf));
    if (!get) { memcpy(usb->data_buf, report, sizeof(MorphClipReport)); }
    mc_control(usb, &p, request, value, index, length, usb->data_buf);
    if (!p.status) {
        assert(p.actual_length == sizeof(MorphClipReport));
        assert(usb->data_buf[sizeof(MorphClipReport)] == 0xa5);
        if (get) { memcpy(report, usb->data_buf, sizeof(MorphClipReport)); }
        else {
            for (size_t i=0; i<sizeof(MorphClipReport); ++i) { assert(!usb->data_buf[i]); }
        }
    }
    return p.status;
}
static bool get_feature(HANDLE device, void *data, ULONG size)
{
    assert(device == helper && size == 2012 && *(uint8_t *)data == 1);
    return !transfer(0xa101, 0x0301, 0, get_size, data);
}
static bool set_feature(HANDLE device, void *data, ULONG size)
{
    assert(device == helper && size == 2012);
    return !transfer(0x2109, 0x0301, 0, size, data);
}
#define HidD_GetFeature get_feature
#define HidD_SetFeature set_feature
/* Use the guest's actual exchange implementation with the transport above. */
#define main unused_guest_entry
#include "morph_clip_guest.c"
#undef main

static void poll_once(Guest *g)
{
    desk = &guest;
    now += 501;
    guest_poll(helper, g);
    desk = &host;
    mc_tick(&view.clip, viewer, ++now);
}
static void session(int size)
{
    dev = (MorphClipDevice){ .parent.config = true };
    view = (MorphView){ .input.enabled = true, .render_hwnd = viewer };
    view.clip.attached = true;
    mc_reset_locked(&view.clip, false);
    posts = 0; post_ok = true; get_size = size;
    copy(&host, L"prior host"); copy(&guest, L"prior guest");
    Guest g = { .device = helper, .link.view = GUEST_ASK };
    guest_connect(&g.link, now);
    poll_once(&g);
    assert(g.link.view == GUEST_WAIT && posts == 1 && !view.clip.heartbeat);
    MorphClipReport duplicate = mc_report(MC_REQUEST, notified);
    assert(set_feature(helper, &duplicate, 2012) && posts == 1 && mc_state(&view.clip) == MC_DISABLED);
    mc_reset_locked(&view.clip, true); /* host explicitly accepts */
    assert(!set_feature(helper, &duplicate, 2012));
    poll_once(&g);
    assert(g.link.view == GUEST_CONFIRM && mc_state(&view.clip) == MC_SHARING);
    poll_once(&g);
    assert(g.link.view == GUEST_ON && !g.link.failures);
    expect(&guest, L"prior guest"); expect(&host, L"prior host");
    copy(&host, L"hello \x03bb"); mc_tick(&view.clip, viewer, ++now);
    poll_once(&g); expect(&guest, L"hello \x03bb");
    copy(&guest, L"reply \x4f60"); poll_once(&g); expect(&host, L"reply \x4f60");
    assert(g.link.view == GUEST_ON && !g.link.failures);
    assert(!mc_paste_pending(&view.clip));
    leave_session(helper, g.link.session);
    assert(mc_state(&view.clip) == MC_DISABLED);
    assert(dev.observed & (1u << MC_CONNECTED));
    assert(dev.observed & (1u << (size > 2012 ? MC_GET_PADDED : MC_GET_OK)));
}
int main(void)
{
    session(2012); session(2048); session(4096);
    MorphClipReport r = mc_report(MC_REQUEST, view.clip.offer.serial);
    assert(transfer(0xa101, 0x0301, 0, 2011, &r) == USB_RET_STALL);
    assert(transfer(0xa101, 0x0301, 0, 4097, &r) == USB_RET_STALL);
    assert(transfer(0xa101, 0x0301, 1, 2012, &r) == USB_RET_STALL);
    assert(transfer(0xa101, 0x0302, 0, 2012, &r) == USB_RET_STALL);
    assert(transfer(0x2109, 0x0301, 0, 2048, &r) == USB_RET_STALL);
    assert(transfer(0x2109, 0x0301, 0, 2011, &r) == USB_RET_STALL);
    r.reserved = 1;
    assert(!set_feature(helper, &r, 2012));
    r.reserved = 0;
    assert(!set_feature(helper, &r, 2012)); /* declined/reset generation */
    view.clip.prompt_used = false; post_ok = false;
    assert(!set_feature(helper, &r, 2012));
    assert(!set_feature(helper, &r, 2012)); /* failed post is not a duplicate */
    assert(posts == 2 && mc_state(&view.clip) == MC_DISABLED);
    GlobalFree(host.text); GlobalFree(guest.text);
    puts("PASS: guest poll through HID control, consent, Unicode round trip, bounds and replay");
}
