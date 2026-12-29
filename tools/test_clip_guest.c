/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Exercise decisions and poll diagnostics with synthetic time and HID results. */
#include <windows.h>
#include <hidsdi.h>
#include <assert.h>
#include <stdio.h>

#define GetClipboardSequenceNumber() ((DWORD)0)
#include "morph_clipboard.h"

static MorphClipReport report;
static bool read_ok, fill_report;
static DWORD read_error, write_error;
static unsigned writes;

static BOOLEAN fake_get(HANDLE device, PVOID data, ULONG bytes)
{
    assert(device == (HANDLE)1 && bytes == sizeof(report));
    assert(((MorphClipReport *)data)->id == MC_ID);
    if (!read_ok && read_error) { SetLastError(read_error); }
    if (read_ok && fill_report) { *(MorphClipReport *)data = report; }
    return read_ok;
}

static BOOLEAN fake_set(HANDLE device, PVOID data, ULONG bytes)
{
    const MorphClipReport *r = data;
    assert(device == (HANDLE)1 && bytes == sizeof(*r) && mc_valid(r));
    assert(r->kind == (report.kind == MC_OFF ? MC_REQUEST : MC_HELLO));
    writes++;
    if (write_error) { SetLastError(write_error); }
    return FALSE;
}

#define GetTickCount64() ((ULONGLONG)100)
#define HidD_GetFeature fake_get
#define HidD_SetFeature fake_set
#define main unused_guest_entry
#include "morph_clip_guest.c"
#undef main

static void test_startup(void)
{
    char *args[] = { "SHARE.EXE", START_ARG, "extra" };
    assert(!guest_quiet_start(1, args));
    assert(guest_quiet_start(2, args));
    assert(!guest_quiet_start(3, args));
    args[1] = "--connect";
    assert(!guest_quiet_start(2, args));

    Startup s;
    assert(!startup_path(&s, L""));
    assert(!startup_path(&s, L"C:\\"));
    assert(!startup_path(&s, L"\\\\server\\Local"));
    assert(!startup_path(&s, L"C:relative"));
    assert(!startup_path(&s, L"C:\\Users\\..\\Local"));
    assert(!startup_path(&s, L"C:\\Users\\Local "));
    assert(!startup_path(&s, L"C:\\Users\\Bad\"Name"));
    assert(!startup_path(&s, L"C:\\Users\\%LOCALAPPDATA%"));
    assert(!startup_path(&s, L"C:\\Users\\\\Local"));
    WCHAR too_long[MAX_PATH];
    wcscpy(too_long, L"C:\\");
    wmemset(too_long + 3, L'a', MAX_PATH - 4);
    too_long[MAX_PATH - 1] = 0;
    assert(!startup_path(&s, too_long));
    assert(startup_path(&s, L"C:\\User Name\\AppData\\Local"));
    assert(!wcscmp(s.command, L"\"C:\\User Name\\AppData\\Local\\MorphTextGuest\\MORPHCLP.EXE\" --sign-in"));
    DWORD bytes = (DWORD)((wcslen(s.command) + 1) * sizeof(WCHAR));
    assert(startup_state(&s, ERROR_FILE_NOT_FOUND, 0, NULL, 0) == START_OFF);
    assert(startup_state(&s, ERROR_ACCESS_DENIED, 0, NULL, 0) == START_BLOCKED);
    assert(startup_state(&s, ERROR_MORE_DATA, REG_SZ, NULL, bytes) == START_BLOCKED);
    assert(startup_state(&s, ERROR_SUCCESS, REG_EXPAND_SZ, s.command, bytes) == START_BLOCKED);
    assert(startup_state(&s, ERROR_SUCCESS, REG_SZ, s.command, bytes - 1) == START_BLOCKED);
    assert(startup_state(&s, ERROR_SUCCESS, REG_SZ, s.command, bytes) == START_ON);
    WCHAR other[MAX_PATH];
    wcscpy(other, s.command);
    other[1] = L'D';
    assert(startup_state(&s, ERROR_SUCCESS, REG_SZ, other, bytes) == START_BLOCKED);
}

static void test_poll(void)
{
    Guest guest = { .link = { .view = GUEST_WAIT, .deadline = 10000 }, .device = (HANDLE)1 };
    WCHAR message[256];
    for (unsigned i = 0; i < 5; i++) {
        read_error = i == 4 ? ERROR_DEVICE_NOT_CONNECTED : ERROR_GEN_FAILURE;
        guest.next_poll = 0;
        guest_poll(NULL, &guest);
    }
    assert(guest.link.view == GUEST_LOST && guest.link.fault == FAULT_READ);
    assert(guest.link.error == ERROR_DEVICE_NOT_CONNECTED && !writes);
    assert(wcsstr(guest_message(&guest.link, message), L"Windows error 1167."));

    read_ok = true; /* Success without filling the report must not look like MC_OFF. */
    guest.link.view = GUEST_WAIT;
    guest.next_poll = 0;
    guest_poll(NULL, &guest);
    assert(guest.link.view == GUEST_LOST && guest.link.fault == FAULT_SCHEMA);
    assert(!guest.link.error && !writes);
    assert(!wcsstr(guest_message(&guest.link, message), L"Windows error"));

    guest.link = (GuestLink){ .view = GUEST_WAIT, .deadline = 10000 };
    guest.next_poll = 0;
    fill_report = true;
    report = mc_report(MC_OFF, 0);
    write_error = ERROR_WRITE_FAULT;
    guest_poll(NULL, &guest);
    assert(guest.link.view == GUEST_LOST && guest.link.fault == FAULT_REQUEST);
    assert(guest.link.error == ERROR_WRITE_FAULT && writes == 1);
    guest.next_poll = 0;
    guest_poll(NULL, &guest);
    assert(writes == 1); /* No automatic second request. */

    guest.link = (GuestLink){ .view = GUEST_WAIT, .deadline = 10000 };
    guest.next_poll = 0;
    report = mc_report(MC_HELLO, 0);
    write_error = 0; /* A failure may leave GetLastError unset. */
    SetLastError(ERROR_ACCESS_DENIED);
    guest_poll(NULL, &guest);
    assert(guest.link.view == GUEST_LOST && guest.link.fault == FAULT_HELLO);
    assert(!guest.link.error && writes == 2);
    guest.next_poll = 0;
    guest_poll(NULL, &guest);
    assert(writes == 2); /* No automatic second hello. */
}

int main(void)
{
    test_startup();
    GuestLink link = {0};
    MorphClipReport off = mc_report(MC_OFF, 7);
    MorphClipReport hello = mc_report(MC_HELLO, MC_REV_MASK + 1);
    MorphClipReport on = mc_report(MC_ON, hello.serial + 1);
    guest_find(&link, 10);
    guest_connect(&link, 11); /* No device, even if Connect is invoked. */
    assert(!guest_discovered(&link, 10 + DISCOVERY_MS - 1, false) && link.view == GUEST_FIND);
    assert(!guest_discovered(&link, 10 + DISCOVERY_MS, true) && link.view == GUEST_NO_DEVICE);
    assert(guest_report(&link, &hello) == GUEST_IDLE);

    guest_find(&link, 20000);
    assert(guest_discovered(&link, 20100, true));
    assert(guest_report(&link, &off) == GUEST_IDLE);
    assert(guest_report(&link, &hello) == GUEST_IDLE); /* no guest consent */
    guest_connect(&link, 21000);
    assert(guest_report(&link, &off) == GUEST_REQUEST);
    assert(guest_report(&link, &off) == GUEST_IDLE);
    ++off.serial;
    assert(guest_report(&link, &off) == GUEST_IDLE && link.view == GUEST_HOST_CHANGED);
    assert(guest_report(&link, &hello) == GUEST_IDLE);

    guest_find(&link, 22000);
    assert(guest_discovered(&link, 22100, true));
    assert(guest_report(&link, &off) == GUEST_IDLE); /* retry alone does not request */
    guest_connect(&link, 23000);
    assert(guest_report(&link, &off) == GUEST_REQUEST); /* new explicit consent */
    assert(!guest_expired(&link, 23000 + CONSENT_MS - 1));
    assert(guest_expired(&link, 23000 + CONSENT_MS) && link.view == GUEST_TIMED_OUT);
    assert(guest_report(&link, &hello) == GUEST_IDLE);

    guest_find(&link, 90000);
    assert(guest_discovered(&link, 90001, true));
    guest_connect(&link, 90002);
    assert(guest_report(&link, &hello) == GUEST_HELLO); /* legacy viewer already waiting */
    link.view = GUEST_CONFIRM;
    link.session = hello.serial;
    assert(guest_report(&link, &on) == GUEST_EXCHANGE && link.view == GUEST_CONFIRM);
    link.view = GUEST_ON;
    on.serial += MC_REV_MASK + 1;
    assert(guest_report(&link, &on) == GUEST_IDLE && link.view == GUEST_ENDED);
    assert(guest_report(&link, &hello) == GUEST_IDLE);

    link.view = GUEST_WAIT;
    assert(guest_report(&link, &on) == GUEST_IDLE && link.view == GUEST_OTHER_SESSION);
    link.view = GUEST_ON;
    for (int i = 0; i < 4; i++) { guest_poll_result(&link, FAULT_READ, ERROR_GEN_FAILURE); }
    assert(link.view == GUEST_ON && link.error == ERROR_GEN_FAILURE);
    guest_poll_result(&link, FAULT_NONE, 0);
    assert(link.failures == 0 && link.fault == FAULT_NONE && !link.error);
    for (int i = 0; i < 5; i++) { guest_poll_result(&link, FAULT_EXCHANGE, ERROR_GEN_FAILURE); }
    assert(link.view == GUEST_LOST && link.fault == FAULT_EXCHANGE && !link.error);
    assert(guest_report(&link, &hello) == GUEST_IDLE);
    guest_find(&link, 100000);
    assert(guest_discovered(&link, 100001, true));
    guest_connect(&link, 100002);
    assert(guest_report(&link, &off) == GUEST_REQUEST);
    assert(guest_report(&link, &hello) == GUEST_HELLO); /* approved request */
    test_poll();
    puts("PASS: synthetic guest discovery, consent, diagnostics, reconnect and startup validation");
    return 0;
}
