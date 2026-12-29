/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Exercise only the decision logic, with synthetic time and reports. */
#define main unused_guest_entry
#include "morph_clip_guest.c"
#undef main
#include <assert.h>
#include <stdio.h>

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
    assert(guest_report(&link, &on) == GUEST_EXCHANGE && link.view == GUEST_ON);
    on.serial += MC_REV_MASK + 1;
    assert(guest_report(&link, &on) == GUEST_IDLE && link.view == GUEST_ENDED);
    assert(guest_report(&link, &hello) == GUEST_IDLE);

    link.view = GUEST_WAIT;
    assert(guest_report(&link, &on) == GUEST_IDLE && link.view == GUEST_OTHER_SESSION);
    link.view = GUEST_ON;
    for (int i = 0; i < 4; i++) { guest_poll_result(&link, false); }
    assert(link.view == GUEST_ON);
    guest_poll_result(&link, true);
    assert(link.failures == 0);
    for (int i = 0; i < 5; i++) { guest_poll_result(&link, false); }
    assert(link.view == GUEST_LOST);
    assert(guest_report(&link, &hello) == GUEST_IDLE);
    guest_find(&link, 100000);
    assert(guest_discovered(&link, 100001, true));
    guest_connect(&link, 100002);
    assert(guest_report(&link, &off) == GUEST_REQUEST);
    assert(guest_report(&link, &hello) == GUEST_HELLO); /* approved request */
    puts("PASS: synthetic guest discovery, consent, timeout, reconnect and startup validation");
    return 0;
}
