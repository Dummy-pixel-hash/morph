/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Synthetic headers and fake virtual time; no USB device or socket. */
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <stdbool.h>

static int64_t now;
#define QEMU_CLOCK_VIRTUAL 1
static int64_t qemu_clock_get_ms(int clock)
{
    assert(clock == QEMU_CLOCK_VIRTUAL);
    return now;
}
static uint16_t lduw_be_p(const uint8_t *p) { return ((uint16_t)p[0] << 8) | p[1]; }
static uint32_t ldl_be_p(const uint8_t *p) { return ((uint32_t)lduw_be_p(p) << 16) | lduw_be_p(p+2); }
#include "morph_dns_profile.inc"

static void put(uint8_t *p, unsigned value)
{
    p[0] = value >> 8;
    p[1] = value;
}

static void observe(MnDnsProfile *s, bool out, unsigned port, unsigned id, int flags, int answers)
{
    /* IPv4 options and Ethernet padding must not change DNS offsets. */
    uint8_t frame[86] = { 0 };
    uint8_t *ip = frame + 14, *udp = ip + 24, *dns = udp + 8;
    put(frame + 12, 0x0800);
    ip[0] = 0x46;
    put(ip + 2, 60);
    ip[9] = 17;
    memcpy(ip + (out ? 12 : 16), "\x0a\x00\x02\x0f", 4);
    memcpy(ip + (out ? 16 : 12), "\x0a\x00\x02\x03", 4);
    put(udp + (out ? 0 : 2), port);
    put(udp + (out ? 2 : 0), 53);
    put(udp + 4, 36);
    put(dns, id);
    put(dns + 2, flags | (out ? 0 : 0x8000));
    put(dns + 4, 1);
    put(dns + 6, answers);
    memcpy(dns + 12, "private.example", 15);
    MnDnsProfile before;
    memcpy(&before, s, sizeof(before));
    for (size_t i = 0; i < 74; ++i) { mn_dns_observe(s, frame, i, out); }
    const uint8_t corrupt[] = {12, 14, 17, 20, 23, 26, 30, out ? 41 : 39, 43, 48};
    for (unsigned i = 0; i < sizeof(corrupt); i++) {
        frame[corrupt[i]] ^= 0x08;
        mn_dns_observe(s, frame, sizeof(frame), out);
        frame[corrupt[i]] ^= 0x08;
    }
    mn_dns_observe(s, frame, sizeof(frame), !out);
    assert(!memcmp(&before, s, sizeof(before)));
    mn_dns_observe(s, frame, sizeof(frame), out);
}

int main(void)
{
    MnDnsProfile s = {0};
    now = 100;
    observe(&s, true, 49152, 12345, 0, 0);
    now += 1000;
    observe(&s, true, 49152, 12345, 0, 0); /* retry does not erase the first delay */
    observe(&s, true, 49153, 12345, 0, 0);
    now += 10;
    observe(&s, false, 49153, 12345, 3, 0);
    now += 1;
    observe(&s, false, 49152, 12345, 0, 1);
    now += 10;
    mn_dns_read(&s, 3);
    assert(s.repeats == 1 && s.queries == 3 && s.errors == 1 && s.answers == 1);
    assert(s.resolver_ms[0] == 1 && s.resolver_ms[4] == 1 && s.usb_ms[1] == 1);
    observe(&s, true, 49153, 42, 0, 0);
    now += 250;
    observe(&s, false, 49153, 42, 0, 0);
    mn_dns_read(&s, 1);
    observe(&s, true, 49153, 43, 0, 0);
    now += 1000;
    observe(&s, false, 49153, 43, 0x0200, 1);
    mn_dns_read(&s, 1);
    observe(&s, true, 49153, 44, 0, 0);
    now += MN_DNS_WINDOW_MS + 1;
    observe(&s, false, 49153, 44, 0, 1);
    mn_dns_read(&s, 1);
    assert(s.retired == 1 && s.unmatched == 1 && s.truncated == 1 && s.empty == 1);
    assert(s.blocks == 4 && s.datagrams == 6 && s.batched == 1);
    mn_dns_report(&s, stdout);
    for (unsigned i = 0; i <= MN_DNS_SLOTS; ++i) {
        now++;
        observe(&s, true, 49152, i, 0, 0);
    }
    assert(s.retired == 2);
    observe(&s, false, 49152, 0, 0, 1);
    assert(s.unmatched == 2 && s.buffered);
    mn_dns_reset(&s);
    assert(!s.buffered && s.retired == MN_DNS_SLOTS + 2);
    for (unsigned i = 0; i < MN_DNS_SLOTS; ++i) { assert(!s.pending[i].key); }
    return 0;
}
