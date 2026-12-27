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
    unsigned reads, writes;
} FakeClipboard;
static FakeClipboard host, guest, *desk;
static HWND viewer = (HWND)(uintptr_t)1, helper = (HWND)(uintptr_t)2;
static bool fake_open(HWND hwnd)
{
    assert(!desk->opened);
    if (desk->busy) { return false; }
    desk->opened = true;
    desk->opener = hwnd;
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
#define GetClipboardSequenceNumber() desk->sequence
#define GetClipboardOwner() desk->owner
#define OpenClipboard fake_open
#define CloseClipboard fake_close
#define EmptyClipboard fake_empty
#define GetClipboardData fake_data
#define SetClipboardData fake_set
#define RegisterClipboardFormatW(name) ((void)(name), 0xc000)
#define IsClipboardFormatAvailable available
#include "morph_clipboard.h"
#include "morph_clip_channel.inc"

static MorphClipChannel link_state;
static ULONGLONG now = 100;
static bool submit(HANDLE h, void *report, unsigned size)
{
    assert(h && size == sizeof(MorphClipReport));
    return mc_transfer(&link_state, report, false, now);
}
#define HidD_SetFeature submit
#include "morph_clip_exchange.inc"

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
static MorphClipReport receive(void)
{
    MorphClipReport r;
    assert(mc_transfer(&link_state, &r, true, ++now) && mc_valid(&r));
    return r;
}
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
    r = receive();
    assert(r.kind == MC_HELLO);
    guest_seen = guest.sequence;
    assert(submit(helper, &r, sizeof(r)));
    assert(!submit(helper, &r, sizeof(r))); /* stale handshake */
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
    copy(&guest, L"cancel me"); cycle();
    mc_reset_locked(&link_state, false);
    assert(!link_state.pending.kind && !link_state.pending.text[0]);
    assert(receive().kind == MC_OFF && !link_state.offer.text[0]);
    mc_reset_locked(&link_state, true);
    r = receive(); assert(submit(helper, &r, sizeof(r)));
    now += 3001;
    assert(receive().kind == MC_OFF);
    mc_reset_locked(&link_state, true);
    link_state.waiting_since = now;
    now += 60001;
    assert(receive().kind == MC_OFF);
    GlobalFree(host.text); GlobalFree(guest.text);
    puts("PASS: bidirectional Unicode clipboard, bounds, privacy, conflicts, no echo, disconnect");
    return 0;
}
