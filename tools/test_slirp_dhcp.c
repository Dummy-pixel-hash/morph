/* SPDX-License-Identifier: GPL-2.0-or-later */
/* In-memory DHCP and ARP only. No QEMU, NIC, DNS requests or external peer. */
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
#include "morph_ncm.h"
#include "test_rndis_data.h"

static const uint8_t client[6] = { 2, 0, 0, 0, 0, 1 };
static const uint8_t xid[4] = { 0x41, 0x52, 0x4d, 0x36 };
static const uint8_t magic[4] = { 99, 130, 83, 99 };
static const uint8_t server[4] = { 10, 0, 2, 2 };
static const uint8_t lease[4] = { 10, 0, 2, 15 };
enum { ETHER = 14, IPV4 = 20, UDP = 8, BOOTP = 240, REQUEST_SIZE = 300 };

typedef struct Reply {
    uint8_t data[2048];
    size_t size;
    size_t ncm_mps; /* Zero for the direct and RNDIS fixtures. */
} Reply;

/* Exercise both directions of the production NTB16 codec with real libslirp
 * replies. Check the inbound block independently of the decoder. */
static void ncm_submit(Slirp *stack, const uint8_t *frame, size_t bytes, size_t mps)
{
    uint8_t block[MN_NTB_MIN];
    MorphNcmSpan spans[MN_FRAMES];
    size_t size = mn_encode(block, sizeof(block), 1, mps, frame, bytes);
    assert(size && mn_decode(block, size, spans) == 1);
    assert(spans[0].length == bytes && !memcmp(block + spans[0].offset, frame, bytes));
    slirp_input(stack, block + spans[0].offset, spans[0].length);
}

static slirp_ssize_t receive_frame(const void *data, size_t size, void *opaque)
{
    Reply *reply = opaque;
    assert(size >= ETHER && size <= sizeof(reply->data));
    const uint8_t *frame = data;
    if (lduw_be_p(frame + 12) == 0x0800 || lduw_be_p(frame + 12) == 0x0806) {
        assert(!reply->size);
        if (reply->ncm_mps) {
            uint8_t block[MN_NTB_MIN];
            size_t length = mn_encode(block, sizeof(block), 2, reply->ncm_mps, frame, size);
            assert(length && length % reply->ncm_mps && mn_get16(block + 8) == length);
            assert(!memcmp(block, "NCMH", 4) && mn_get16(block + 10) == 12);
            assert(!memcmp(block + 12, "NCM0", 4) && mn_get16(block + 16) == 16);
            assert(mn_get16(block + 20) == 30 && mn_get16(block + 22) == size);
            assert(mn_get16(block + 24) == 0 && mn_get16(block + 26) == 0);
            assert(size + 30 <= length && !memcmp(block + 30, frame, size));
            memcpy(reply->data, block + 30, size);
        } else {
            memcpy(reply->data, data, size);
        }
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

static void request(Slirp *stack, bool select, size_t ncm_mps)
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
    if (ncm_mps) {
        ncm_submit(stack, frame, sizeof(frame), ncm_mps);
    } else {
        slirp_input(stack, frame, sizeof(frame));
    }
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

/* Windows needs link-layer addresses for the two on-link virtual services.
 * Exercise the actual NAT profile but never send a routable IP packet. */
static void check_arp(USBNetState *adapter, Reply *reply, uint8_t last)
{
    /* A 128-byte message + USB terminator, then an ordinary 104-byte
     * message on the same adapter. No padding may leak into the next header. */
    uint8_t wire[129] = { 0 };
    size_t length = last == 2 ? 128 : 104;
    make_message(wire, length);
    uint8_t *frame = wire + MORPH_RNDIS_HEADER;
    uint8_t target[] = { 10, 0, 2, last };
    uint8_t *arp = frame + ETHER;
    memset(frame, 0xff, 6);
    memcpy(frame + 6, client, 6);
    put16(frame + 12, 0x0806);
    put16(arp, 1);
    put16(arp + 2, 0x0800);
    arp[4] = 6;
    arp[5] = 4;
    put16(arp + 6, 1);
    memcpy(arp + 8, client, 6);
    memcpy(arp + 14, lease, 4);
    memcpy(arp + 24, target, 4);
    reply->size = 0;
    if (reply->ncm_mps) {
        morph_data_stage(adapter, frame, 60, MORPH_OUT);
        ncm_submit(adapter->nic.stack, frame, 60, reply->ncm_mps);
    } else {
        submit_bulk(adapter, wire, length == 128 ? 129 : length);
        assert(!adapter->out_ptr && adapter->nic.last_size == length - MORPH_RNDIS_HEADER);
    }
    assert(reply->size >= ETHER + 28);
    morph_data_stage(adapter, reply->data, reply->size, MORPH_IN);
    assert(lduw_be_p(reply->data + 12) == 0x0806);
    assert(!memcmp(reply->data, client, 6));
    const uint8_t *answer = reply->data + ETHER;
    assert(!memcmp(answer, arp, 6) && lduw_be_p(answer + 6) == 2);
    assert(!memcmp(answer + 8, reply->data + 6, 6));
    assert(!memcmp(answer + 14, target, 4));
    assert(!memcmp(answer + 18, client, 6));
    assert(!memcmp(answer + 24, lease, 4));
    assert(!morph_dhcp_ack(reply->data, reply->size, client));
    unsigned stage = last == 2 ? MORPH_GATEWAY_ARP : MORPH_RESOLVER_ARP;
    assert(adapter->morph_data_seen & (1u << stage));
    assert(adapter->morph_data_seen & (1u << (MORPH_DATA_KINDS + stage)));
    unsigned first = 14 + stage * 6;
    if (!adapter->morph_dhcp_seen) {
        assert(!(adapter->morph_data_seen & (0x3fu << first)));
        return;
    }
    /* Simulate an IN read, then distinguish an unrelated target MAC without
     * submitting the modified fixture to the stack. */
    morph_data_stage(adapter, reply->data, reply->size, MORPH_READ);
    assert(((adapter->morph_data_seen >> first) & 0x3f) == 0x2a);
    reply->data[ETHER + 18] ^= 1;
    morph_data_stage(adapter, reply->data, reply->size, MORPH_READ);
    assert(((adapter->morph_data_seen >> first) & 0x3f) == 0x3a);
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
    request(stack, false, 0);
    check_reply(&reply, 2);
    assert(!morph_dhcp_ack(reply.data, reply.size, client));
    reply.size = 0;
    request(stack, true, 0);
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
    cfg.restricted = 0;
    cfg.disable_dns = false;
    stack = slirp_new(&cfg, &callbacks, &reply);
    assert(stack);
    check_framing();
    check_data_markers();
    USBNetState adapter = { .nic.stack = stack };
    memcpy(adapter.conf.macaddr.a, client, sizeof(client));
    check_arp(&adapter, &reply, 2);
    adapter.morph_dhcp_seen = true;
    check_arp(&adapter, &reply, 2);
    check_arp(&adapter, &reply, 3);
    assert(adapter.nic.sent == 3);
    slirp_cleanup(stack);
    puts("PASS: RNDIS transfer boundaries and in-memory NAT gateway and DNS proxy ARP replies");
    for (size_t mps = 64; mps <= 512; mps *= 8) {
        Reply ncm = { .ncm_mps = mps };
        stack = slirp_new(&cfg, &callbacks, &ncm);
        assert(stack);
        request(stack, false, mps);
        check_reply(&ncm, 2);
        ncm.size = 0;
        request(stack, true, mps);
        check_reply(&ncm, 5);
        USBNetState nic = { .nic.stack = stack };
        memcpy(nic.conf.macaddr.a, client, sizeof(client));
        nic.morph_dhcp_seen = morph_dhcp_ack(ncm.data, ncm.size, client);
        assert(nic.morph_dhcp_seen);
        check_arp(&nic, &ncm, 2);
        check_arp(&nic, &ncm, 3);
        slirp_cleanup(stack);
    }
    puts("PASS: CDC-NCM full/high-speed framing with DHCP and post-lease gateway/resolver ARP");
    return 0;
}
