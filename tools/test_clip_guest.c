/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Exercise only the decision logic, with synthetic time and reports. */
#define main unused_guest_entry
#include "morph_clip_guest.c"
#undef main
#include <assert.h>
#include <stdio.h>

int main(void)
{
    GuestLink link = {0};
    MorphClipReport off = mc_report(MC_OFF, 7);
    MorphClipReport hello = mc_report(MC_HELLO, MC_REV_MASK + 1);
    MorphClipReport on = mc_report(MC_ON, hello.serial + 1);
    guest_find(&link, 10);
    assert(!guest_expired(&link, 10 + DISCOVERY_MS - 1));
    assert(guest_expired(&link, 10 + DISCOVERY_MS) && link.view == GUEST_NO_DEVICE);

    guest_find(&link, 20000);
    link.view = GUEST_ASK;
    assert(guest_report(&link, &hello) == GUEST_IDLE); /* no guest consent */
    guest_allow(&link, 21000);
    assert(guest_report(&link, &off) == GUEST_REQUEST);
    assert(guest_report(&link, &off) == GUEST_IDLE);
    ++off.serial;
    assert(guest_report(&link, &off) == GUEST_IDLE && link.view == GUEST_HOST_CHANGED);
    assert(guest_report(&link, &hello) == GUEST_IDLE);

    guest_find(&link, 22000);
    link.view = GUEST_ASK;
    guest_allow(&link, 23000);
    assert(guest_report(&link, &off) == GUEST_IDLE); /* manual host menu */
    assert(!guest_expired(&link, 23000 + CONSENT_MS - 1));
    assert(guest_expired(&link, 23000 + CONSENT_MS) && link.view == GUEST_TIMED_OUT);
    assert(guest_report(&link, &hello) == GUEST_IDLE);

    guest_find(&link, 90000);
    link.view = GUEST_ASK;
    guest_allow(&link, 90001);
    assert(guest_report(&link, &off) == GUEST_IDLE);
    assert(guest_report(&link, &hello) == GUEST_HELLO);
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
    puts("PASS: synthetic guest clipboard discovery, consent, timeout and reconnect");
    return 0;
}
