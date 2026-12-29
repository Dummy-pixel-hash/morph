/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Exercise both production peers with two isolated fake desktops. Never
 * access the machine's real clipboard, HID devices, input, or network. */
#include <windows.h>
#include <stdint.h>
#include <stdbool.h>
#include <assert.h>
#include <stdio.h>

typedef struct FakeClipboard {
    DWORD sequence;
    bool busy, excluded, files, opened;
    HWND owner, opener;
    HGLOBAL text;
    unsigned reads, writes, sequence_reads;
    UINT fail_format;
} FakeClipboard;
static FakeClipboard host, guest, *desk;
static HWND viewer = (HWND)(uintptr_t)1, helper = (HWND)(uintptr_t)2;
static void (*on_open)(void);
static HWND foreground = (HWND)(uintptr_t)1;
static bool fake_open(HWND hwnd)
{
    assert(!desk->opened);
    if (desk->busy) { return false; }
    desk->opened = true;
    desk->opener = hwnd;
    if (on_open) { on_open(); }
    return true;
}
static void fake_close(void) { assert(desk->opened); desk->opened = false; }
static bool fake_empty(void)
{
    assert(desk->opened);
    if (desk->text) { GlobalFree(desk->text); }
    desk->text = NULL;
    desk->excluded = desk->files = false;
    desk->owner = desk->opener;
    desk->sequence++;
    return true;
}
static HANDLE fake_data(UINT fmt)
{
    assert(desk->opened && fmt == CF_UNICODETEXT);
    desk->reads++;
    return desk->text;
}
static HANDLE fake_set(UINT fmt, HANDLE data)
{
    assert(desk->opened && data);
    if (fmt == desk->fail_format) { return NULL; }
    if (fmt == 0xc000) {
        desk->excluded = true;
        GlobalFree(data);
        return (HANDLE)(uintptr_t)1;
    }
    assert(fmt == CF_UNICODETEXT && desk->excluded);
    desk->text = data;
    desk->sequence++;
    desk->writes++;
    return data;
}
static bool available(UINT fmt)
{
    if (fmt == CF_UNICODETEXT) { return desk->text != NULL; }
    return fmt == CF_HDROP ? desk->files : desk->excluded;
}
#define GetClipboardSequenceNumber() (desk->sequence_reads++, desk->sequence)
#define GetClipboardOwner() desk->owner
#define OpenClipboard fake_open
#define CloseClipboard fake_close
#define EmptyClipboard fake_empty
#define GetClipboardData fake_data
#define SetClipboardData fake_set
#define RegisterClipboardFormatW(name) ((void)(name), 0xc000)
#define IsClipboardFormatAvailable available
#include "morph_clipboard.h"
#define GetForegroundWindow() foreground
#define GetFocus() foreground
#include "morph_clip_channel.inc"

static ULONGLONG now = 100;
#ifndef MORPH_CLIP_CONTROL_TEST
static MorphClipChannel link_state;
static bool submit(HANDLE h, void *report, unsigned size)
{
    assert(h && size == sizeof(MorphClipReport));
    if (((MorphClipReport *)report)->kind == MC_ACK) { assert(!guest.opened); }
    return mc_transfer(&link_state, report, false, now);
}
static bool fetch(HANDLE h, void *report, unsigned size)
{
    assert(h && size == sizeof(MorphClipReport));
    return mc_transfer(&link_state, report, true, ++now);
}
#define HidD_SetFeature submit
#define HidD_GetFeature fetch
#include "morph_clip_exchange.inc"
#endif

static void copy(FakeClipboard *which, const WCHAR *text)
{
    desk = which;
    assert(fake_open(NULL) && fake_empty());
    size_t bytes = (wcslen(text) + 1) * sizeof(*text);
    desk->text = GlobalAlloc(GMEM_MOVEABLE | GMEM_ZEROINIT, bytes + 1024);
    memcpy(GlobalLock(desk->text), text, bytes);
    GlobalUnlock(desk->text);
    fake_close();
}
static void expect(FakeClipboard *which, const WCHAR *text)
{
    assert(!wcscmp(GlobalLock(which->text), text));
    GlobalUnlock(which->text);
}
#ifndef MORPH_CLIP_CONTROL_TEST
static MorphClipReport receive(void)
{
    MorphClipReport r;
    assert(fetch(helper, &r, sizeof(r)) && mc_valid(&r));
    return r;
}
static void replace_pending(void)
{
    MorphClipReport r = mc_report(MC_TEXT, receive().serial);
    assert(mc_text(&r, L"latest", sizeof(L"latest")) && submit(helper, &r, sizeof(r)));
}
static void revoke(void) { mc_reset_locked(&link_state, false); }
static void lose_focus(void) { foreground = NULL; }
static void expire_offer(void) { now = link_state.offer_since + MC_OFFER_MS; }
static DWORD guest_seen;
static void cycle(void)
{
    desk = &host;
    mc_tick(&link_state, viewer, ++now);
    MorphClipReport r = receive();
    assert(r.kind == MC_ON || r.kind == MC_TEXT);
    desk = &guest;
    assert(exchange_text(helper, helper, &guest_seen, &r));
}

static void test_paste_pending(void)
{
    copy(&host, L"host baseline");
    copy(&guest, L"guest baseline");
    mc_reset_locked(&link_state, true);
    MorphClipReport r = receive();
    guest_seen = guest.sequence;
    assert(submit(helper, &r, sizeof(r)));
    cycle();

    copy(&host, L"unread at refocus");
    lose_focus();
    unsigned probes = host.sequence_reads;
    mc_tick(&link_state, viewer, ++now);
    assert(!mc_paste_pending(&link_state) && host.sequence_reads == probes);
    foreground = viewer;
    host.busy = true;
    mc_tick(&link_state, viewer, ++now);
    assert(mc_paste_pending(&link_state) && receive().kind == MC_ON);
    host.busy = false;
    mc_tick(&link_state, viewer, ++now);
    r = receive();
    assert(r.kind == MC_TEXT && mc_paste_pending(&link_state));
    desk = &guest;
    guest.busy = true;
    assert(exchange_text(helper, helper, &guest_seen, &r) && receive().serial == r.serial);
    guest.busy = false;
    assert(exchange_text(helper, helper, &guest_seen, &r));
    expect(&guest, L"unread at refocus");
    desk = &host;
    assert(!mc_paste_pending(&link_state));

    copy(&host, L"superseded offer");
    mc_tick(&link_state, viewer, ++now);
    r = receive();
    assert(r.kind == MC_TEXT);
    copy(&host, L"still locked newer copy");
    host.busy = true;
    mc_tick(&link_state, viewer, ++now);
    assert(mc_paste_pending(&link_state) && receive().kind == MC_ON);
    desk = &guest;
    assert(exchange_text(helper, helper, &guest_seen, &r));
    expect(&guest, L"unread at refocus");
    host.busy = false;
    desk = &host;
    mc_tick(&link_state, viewer, ++now);
    assert(receive().kind == MC_TEXT);

    /* The probe at the deadline invalidates even a report fetched just before it. */
    now = link_state.offer_since + MC_OFFER_MS - 2;
    r = receive();
    assert(r.kind == MC_TEXT && mc_paste_pending(&link_state));
    desk = &guest;
    on_open = expire_offer;
    assert(exchange_text(helper, helper, &guest_seen, &r));
    on_open = NULL;
    expect(&guest, L"unread at refocus");
    MorphClipReport ack = mc_report(MC_ACK, r.serial);
    assert(!submit(helper, &ack, sizeof(ack)));
    desk = &host;
    mc_tick(&link_state, viewer, ++now);
    assert(receive().kind == MC_ON && !link_state.offer.text[0] && !mc_paste_pending(&link_state));

    /* A failure after EmptyClipboard is a deliberate drop, not an endless retry. */
    copy(&host, L"publish fails");
    guest.fail_format = CF_UNICODETEXT;
    cycle();
    assert(guest.excluded && !guest.text && guest_seen == guest.sequence && receive().kind == MC_ON);
    guest.fail_format = 0;
    desk = &host;
    assert(!mc_paste_pending(&link_state));
    revoke();
    copy(&host, L"sharing off");
    probes = host.sequence_reads;
    mc_tick(&link_state, viewer, ++now);
    assert(!mc_paste_pending(&link_state) && host.sequence_reads == probes);
}

int main(void)
{
    MorphClipReport r = mc_report(MC_TEXT, 42);
    uint16_t text[MC_UNITS + 2];
    for (int i = 0; i <= MC_UNITS; i++) { text[i] = 'x'; }
    text[MC_UNITS + 1] = 0;
    assert(!mc_text(&r, text, sizeof(text)));
    text[MC_UNITS] = 0;
    assert(mc_text(&r, text, sizeof(text)) && r.units == MC_UNITS);
    assert(!mc_text(&r, text, MC_UNITS * 2));
    text[MC_UNITS-1] = 0xd801;
    assert(!mc_text(&r, text, sizeof(text)));
    text[MC_UNITS-1] = 0xdc01;
    assert(!mc_text(&r, text, sizeof(text)));
    r.units = UINT32_MAX;
    assert(!mc_valid(&r));
    r.units = 2; r.text[0] = 0;
    assert(!mc_valid(&r));
    copy(&host, L"before host"); copy(&guest, L"before guest");
    link_state.attached = true;
    mc_reset_locked(&link_state, false);
    assert(mc_state(&link_state) == MC_DISABLED && receive().kind == MC_OFF);
    assert(!link_state.prompt_used); /* discovery alone does not ask */
    r = mc_report(MC_REQUEST, receive().serial);
    r.units = 1;
    assert(!submit(helper, &r, sizeof(r)));
    r.units = 0;
    assert(submit(helper, &r, sizeof(r)) && !submit(helper, &r, sizeof(r)));
    assert(receive().kind == MC_OFF && !link_state.heartbeat);
    r = mc_report(MC_HELLO, receive().serial);
    assert(!submit(helper, &r, sizeof(r))); /* cannot self-authorize */
    mc_reset_locked(&link_state, false); /* user declined or VM reset */
    r = mc_report(MC_REQUEST, receive().serial);
    assert(!submit(helper, &r, sizeof(r)) && !host.reads && !guest.reads);
    mc_reset_locked(&link_state, true); /* manual menu still works */
    link_state.waiting_since = now;
    /* USB sampled its clock before the UI acquired the lock. */
    assert(mc_transfer(&link_state, &r, true, now - 1) && r.kind == MC_HELLO);
    r = receive();
    assert(r.kind == MC_HELLO);
    guest_seen = guest.sequence;
    assert(submit(helper, &r, sizeof(r)));
    assert(!submit(helper, &r, sizeof(r))); /* stale handshake */
    /* A UI tick stamped before the latest USB heartbeat cannot expire it. */
    desk = &host;
    mc_tick(&link_state, viewer, now - 1);
    assert(mc_transfer(&link_state, &r, true, now - 1) && r.kind == MC_ON);
    assert(link_state.heartbeat == now);
    cycle(); cycle();
    assert(!host.reads && !guest.reads && !host.writes && !guest.writes);
    copy(&host, L"hello\r\n\x4f60\x597d\t\xd83d\xde80");
    guest.busy = true; cycle(); assert(!guest.writes);
    guest.busy = false; cycle(); cycle();
    expect(&guest, L"hello\r\n\x4f60\x597d\t\xd83d\xde80");
    assert(guest.writes == 1 && !host.writes);
    copy(&guest, L"\x0928\x092e\x0938\x094d\x0924\x0947 from VM");
    cycle(); host.busy = true; cycle(); assert(!host.writes);
    host.busy = false; cycle(); cycle();
    expect(&host, L"\x0928\x092e\x0938\x094d\x0924\x0947 from VM");
    assert(host.writes == 1 && guest.writes == 1);
    copy(&host, L"private"); host.excluded = true;
    copy(&guest, L"file list"); guest.files = true;
    cycle(); cycle();
    assert(host.reads == 1 && guest.reads == 1);
    copy(&guest, L"old guest"); cycle();
    copy(&host, L"new host"); cycle(); cycle();
    expect(&host, L"new host"); expect(&guest, L"new host");
    copy(&host, L"older host offer");
    guest.busy = true; cycle(); guest.busy = false;
    copy(&guest, L"new guest copy");
    lose_focus();
    unsigned probes = host.sequence_reads;
    cycle();
    expect(&guest, L"new guest copy");
    assert(host.sequence_reads == probes && link_state.pending.kind == MC_TEXT);
    foreground = viewer;
    cycle(); expect(&host, L"new guest copy");
    copy(&guest, L"cancel me"); cycle();
    mc_reset_locked(&link_state, false);
    assert(!link_state.pending.kind && !link_state.pending.text[0]);
    assert(receive().kind == MC_OFF && !link_state.offer.text[0]);
    mc_reset_locked(&link_state, true);
    r = receive(); assert(submit(helper, &r, sizeof(r)));
    cycle();
    copy(&guest, L"superseded"); cycle();
    desk = &host;
    unsigned writes = host.writes;
    foreground = NULL;
    mc_tick(&link_state, viewer, ++now);
    assert(host.writes == writes && link_state.pending.kind == MC_TEXT);
    foreground = viewer;
    on_open = replace_pending;
    mc_tick(&link_state, viewer, ++now);
    assert(host.writes == writes && link_state.pending.kind == MC_TEXT);
    on_open = NULL;
    cycle(); expect(&host, L"latest");
    copy(&host, L"after refocus");
    unsigned reads = host.reads;
    on_open = lose_focus;
    cycle(); assert(host.reads == reads && receive().kind == MC_ON);
    foreground = viewer; on_open = NULL;
    cycle(); expect(&guest, L"after refocus");
    copy(&guest, L"revoked"); cycle();
    desk = &host; on_open = revoke;
    mc_tick(&link_state, viewer, ++now);
    on_open = NULL;
    expect(&host, L"after refocus");
    assert(receive().kind == MC_OFF && !link_state.pending.kind);
    mc_reset_locked(&link_state, true);
    r = receive(); assert(submit(helper, &r, sizeof(r)));
    uint32_t old_session = r.serial;
    MorphClipReport stale = mc_report(MC_BYE, receive().serial);
    mc_reset_locked(&link_state, true);
    r = receive(); assert(r.kind == MC_HELLO);
    leave_session(helper, old_session);
    assert(mc_state(&link_state) == MC_WAITING);
    assert(submit(helper, &r, sizeof(r)));
    assert(!submit(helper, &stale, sizeof(stale)));
    assert(!mc_in_session(&link_state.offer, old_session));
    leave_session(helper, old_session);
    assert(mc_state(&link_state) == MC_SHARING);
    leave_session(helper, r.serial);
    assert(mc_state(&link_state) == MC_DISABLED);
    mc_reset_locked(&link_state, true);
    r = receive(); assert(submit(helper, &r, sizeof(r)));
    now += 3001;
    assert(receive().kind == MC_OFF);
    mc_reset_locked(&link_state, true);
    link_state.waiting_since = now;
    now += 60001;
    assert(receive().kind == MC_OFF);
    test_paste_pending();
    GlobalFree(host.text); GlobalFree(guest.text);
    puts("PASS: clipboard Unicode, privacy, contention, focus, paste readiness, stale offers and reconnect");
    return 0;
}
#endif
