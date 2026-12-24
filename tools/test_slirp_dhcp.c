/* SPDX-License-Identifier: GPL-2.0-or-later */
/* In-memory DHCP exchange only. No QEMU, NIC, DNS requests or external peer. */
#include <libslirp.h>
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static uint16_t lduw_be_p(const uint8_t *p)
{
    return ((uint16_t)p[0] << 8) | p[1];
}

static uint32_t ldl_be_p(const uint8_t *p)
{
    return ((uint32_t)lduw_be_p(p) << 16) | lduw_be_p(p + 2);
}

#include "morph_dhcp.inc"

static const uint8_t client[6] = { 2, 0, 0, 0, 0, 1 };
static const uint8_t xid[4] = { 0x41, 0x52, 0x4d, 0x36 };
static const uint8_t magic[4] = { 99, 130, 83, 99 };
static const uint8_t server[4] = { 10, 0, 2, 2 };
static const uint8_t lease[4] = { 10, 0, 2, 15 };
enum { ETHER = 14, IPV4 = 20, UDP = 8, BOOTP = 240, REQUEST_SIZE = 300 };

typedef struct Reply {
    uint8_t data[2048];
    size_t size;
} Reply;

static slirp_ssize_t receive_frame(const void *data, size_t size, void *opaque)
{
    Reply *reply = opaque;
    assert(size >= ETHER && size <= sizeof(reply->data));
    const uint8_t *frame = data;
    if (lduw_be_p(frame + 12) == 0x0800) {
        assert(!reply->size);
        memcpy(reply->data, data, size);
        reply->size = size;
    }
    return (slirp_ssize_t)size;
}

static int64_t virtual_clock(void *opaque)
{
    (void)opaque;
    return 1000000000;
}

static void unexpected_socket(slirp_os_socket fd, void *opaque)
{
    (void)fd;
    (void)opaque;
    fputs("Unexpected socket registration during DHCP\n", stderr);
    abort();
}

static void guest_error(const char *message, void *opaque)
{
    (void)message;
    (void)opaque;
    fputs("Unexpected DHCP client error\n", stderr);
    abort();
}

static void put16(uint8_t *p, unsigned value)
{
    p[0] = value >> 8;
    p[1] = value & 255;
}

static void request(Slirp *stack, bool select)
{
    uint8_t frame[ETHER + IPV4 + UDP + REQUEST_SIZE] = { 0 };
    uint8_t *ip = frame + ETHER, *udp = ip + IPV4, *bootp = udp + UDP;
    memset(frame, 255, 6);
    memcpy(frame + 6, client, 6);
    put16(frame + 12, 0x0800);
    ip[0] = 0x45;
    put16(ip + 2, IPV4 + UDP + REQUEST_SIZE);
    ip[8] = 64;
    ip[9] = 17;
    memset(ip + 16, 255, 4);
    unsigned sum = 0;
    for (int i = 0; i < IPV4; i += 2) {
        sum += lduw_be_p(ip + i);
    }
    while (sum >> 16) {
        sum = (sum & 0xffff) + (sum >> 16);
    }
    put16(ip + 10, ~sum);
    put16(udp, 68);
    put16(udp + 2, 67);
    put16(udp + 4, UDP + REQUEST_SIZE);
    bootp[0] = 1;
    bootp[1] = 1;
    bootp[2] = 6;
    memcpy(bootp + 4, xid, 4);
    bootp[10] = 0x80; /* broadcast response */
    memcpy(bootp + 28, client, 6);
    memcpy(bootp + BOOTP - 4, magic, 4);
    uint8_t *opt = bootp + BOOTP;
    *opt++ = 53;
    *opt++ = 1;
    *opt++ = select ? 3 : 1;
    if (select) {
        *opt++ = 50;
        *opt++ = 4;
        memcpy(opt, lease, 4);
        opt += 4;
        *opt++ = 54;
        *opt++ = 4;
        memcpy(opt, server, 4);
        opt += 4;
    }
    *opt = 255;
    slirp_input(stack, frame, sizeof(frame));
}

/* Verify reply independently of the production ACK observer. */
static void check_reply(const Reply *reply, int kind)
{
    assert(reply->size >= ETHER + IPV4 + UDP + BOOTP);
    const uint8_t *ip = reply->data + ETHER, *udp = ip + IPV4;
    const uint8_t *bootp = udp + UDP;
    assert(ip[0] == 0x45 && ip[9] == 17 && !memcmp(ip + 12, server, 4));
    assert(lduw_be_p(udp) == 67 && lduw_be_p(udp + 2) == 68);
    size_t bytes = lduw_be_p(udp + 4);
    assert(bytes >= UDP + BOOTP && bytes <= reply->size - ETHER - IPV4);
    assert(bootp[0] == 2 && !memcmp(bootp + 4, xid, 4));
    assert(!memcmp(bootp + 16, lease, 4) && !memcmp(bootp + 28, client, 6));
    assert(!memcmp(bootp + BOOTP - 4, magic, 4));
    bool type = false, identifier = false;
    for (size_t i = UDP + BOOTP; i < bytes;) {
        unsigned code = udp[i++];
        if (code == 255) { break; }
        if (!code) { continue; }
        assert(i < bytes);
        unsigned length = udp[i++];
        assert(length <= bytes - i);
        if (code == 53) { type = length == 1 && udp[i] == kind; }
        if (code == 54) { identifier = length == 4 && !memcmp(udp + i, server, 4); }
        i += length;
    }
    assert(type && identifier);
}

int main(void)
{
    Reply reply = { 0 };
    const SlirpCb callbacks = {
        .send_packet = receive_frame, .clock_get_ns = virtual_clock,
        .guest_error = guest_error, .register_poll_socket = unexpected_socket,
        .unregister_poll_socket = unexpected_socket,
    };
    SlirpConfig cfg = {
        .version = 6, .restricted = 1, .in_enabled = true, .in6_enabled = false,
        .disable_host_loopback = true, .disable_dns = true, .enable_emu = false,
    };
    cfg.vnetwork.s_addr = htonl(0x0a000200);
    cfg.vnetmask.s_addr = htonl(0xffffff00);
    cfg.vhost.s_addr = htonl(0x0a000202);
    cfg.vdhcp_start.s_addr = htonl(0x0a00020f);
    cfg.vnameserver.s_addr = htonl(0x0a000203);
    Slirp *stack = slirp_new(&cfg, &callbacks, &reply);
    assert(stack);
    request(stack, false);
    check_reply(&reply, 2);
    assert(!morph_dhcp_ack(reply.data, reply.size, client));
    reply.size = 0;
    request(stack, true);
    check_reply(&reply, 5);
    assert(morph_dhcp_ack(reply.data, reply.size, client));
    uint8_t other[6] = { 2, 0, 0, 0, 0, 2 };
    assert(!morph_dhcp_ack(reply.data, reply.size, other));
    size_t end = ETHER + lduw_be_p(reply.data + ETHER + 2);
    for (size_t i = 0; i < end; ++i) {
        assert(!morph_dhcp_ack(reply.data, i, client));
    }
    slirp_cleanup(stack);
    printf("PASS: libslirp %s isolated DHCP discover/offer/request/ACK and MORPH observer\n",
           slirp_version_string());
    return 0;
}
