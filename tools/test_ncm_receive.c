/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Run via test_ncm_receive.py. Single sender, no sockets or real USB. */
#include <assert.h>
#include <stdio.h>
#include <sys/types.h>
#include "morph_ncm.h"

static int64_t now;
#define QEMU_CLOCK_VIRTUAL 1
static int64_t qemu_clock_get_ms(int clock) { assert(clock == QEMU_CLOCK_VIRTUAL); return now; }
static uint16_t lduw_be_p(const uint8_t *p) { return p[0] * 256 + p[1]; }
static uint32_t ldl_be_p(const uint8_t *p) { return ((uint32_t)lduw_be_p(p) << 16) | lduw_be_p(p+2); }
#include "morph_dns_profile.inc"

enum { USB_SPEED_FULL = 1, USB_SPEED_HIGH = 2, USB_RET_NAK = -2, USB_RET_STALL = -3,
       DeviceOutRequest = 0, USB_REQ_SET_CONFIGURATION = 9, EndpointOutRequest = 0x200,
       EndpointRequest = 0x8200, USB_REQ_CLEAR_FEATURE = 1, USB_REQ_GET_STATUS = 0,
       USB_DIR_IN = 128, USB_TOKEN_IN = 1, USB_TOKEN_OUT = 0, ClassInterfaceRequest = 0xa100,
       ClassInterfaceOutRequest = 0x2100, USB_CDC_SET_ETHERNET_PACKET_FILTER = 0x43 };
#define MIN(a,b) ((a) < (b) ? (a) : (b))
#define usb_desc_handle_control(...) (-1)
#define morph_dhcp_ack(...) false
static void stl_le_p(uint8_t *p, uint32_t v) { mn_put16(p, v); mn_put16(p+2, v >> 16); }
static uint32_t ldl_le_p(const uint8_t *p) { return mn_get16(p) | ((uint32_t)mn_get16(p+2) << 16); }
typedef int Notifier;
typedef struct { bool config; int speed; } USBDevice;
typedef struct { unsigned wakes; bool halted; } USBEndpoint;
typedef struct { size_t size, actual_length; int status; uint8_t *data; } USBPacket;
static USBEndpoint *usb_ep_get(USBDevice *dev, int pid, int ep) { assert(0); return NULL; }
static void usb_ep_set_halted(USBDevice *dev, int pid, int ep, bool halted) { assert(0); }
static void usb_wakeup(USBEndpoint *ep, int stream) { assert(!stream); ep->wakes++; }
static size_t usb_packet_size(USBPacket *p) { return p->size; }
static void usb_packet_copy(USBPacket *p, const uint8_t *src, size_t len)
{
    assert(!p->actual_length && len <= p->size);
    memcpy(p->data, src, len);
    p->actual_length = len;
}

typedef struct { uint8_t data[MN_ETH_MAX + 1]; size_t size; } Frame;
typedef struct {
    void *opaque;
    const Frame *fifo[64];
    unsigned head, tail;
    bool receive_disabled;
} NetClientState;
#define qemu_get_queue(nic) (nic)
#define qemu_get_nic_opaque(nc) ((nc)->opaque)
static bool qemu_can_receive_packet(NetClientState *nc) { return !nc->receive_disabled; }
static void qemu_flush_queued_packets(NetClientState *nc);
enum { MORPH_IN, MORPH_READ };
typedef struct {
    USBDevice dev;
    NetClientState *nic;
    USBEndpoint *intr, *bulk_in;
    unsigned filter, count[2], read_offset;
    bool morph_dhcp_seen;
} USBNetState;
static Frame frames[40];
static void check_frame(const uint8_t *data, size_t size, unsigned id)
{
    assert(id < 40 && size == frames[id].size && !memcmp(data, frames[id].data, size));
}
static void morph_data_stage(USBNetState *s, const uint8_t *data, size_t size, unsigned dir)
{
    assert(dir == MORPH_IN || dir == MORPH_READ);
    check_frame(data, size, s->count[dir]++ + (dir == MORPH_READ ? s->read_offset : 0));
}
#include "ncm_receive_source.h"

/* net/net.c disables delivery only on zero. net/queue.c queues subsequent
 * sends; flush clears the latch and retries the head, consuming even negative
 * returns. Immutable fixtures stand in for the queue's packet copies. No
 * callbacks, hubs or reentrant sends in this bounded burst. */
static ssize_t deliver(NetClientState *nc, const Frame *f)
{
    assert(qemu_can_receive_packet(nc));
    ssize_t rc = mn_receive(nc, f->data, f->size);
    nc->receive_disabled = rc == 0;
    return rc;
}
static void qemu_flush_queued_packets(NetClientState *nc)
{
    nc->receive_disabled = false;
    while (nc->head < nc->tail) {
        if (!deliver(nc, nc->fifo[nc->head])) { return; }
        nc->head++;
    }
}
static ssize_t send_frame(NetClientState *nc, const Frame *f)
{
    ssize_t rc = qemu_can_receive_packet(nc) ? deliver(nc, f) : 0;
    if (rc) {
        qemu_flush_queued_packets(nc);
    } else {
        assert(nc->tail < 64);
        nc->fifo[nc->tail++] = f;
    }
    return rc;
}

static MorphNcm n;
static MnDnsProfile stats;
static NetClientState queue;
static USBEndpoint intr, bulk;
/* Space for a full-size USB request even after a partial read. */
static uint8_t block[2 * MN_NTB_MAX];
static void start(int speed)
{
    queue = (NetClientState){ .opaque = &n };
    intr.wakes = bulk.wakes = 0;
    now = 0;
    stats = (MnDnsProfile){0};
    n = (MorphNcm){ .profile = &stats };
    n.parent = (USBNetState){ .dev = {true, speed}, .nic = &queue, .intr = &intr, .bulk_in = &bulk };
    mn_reset(&n.parent.dev);
    mn_interface(&n.parent.dev, 1, 0, 1);
    for (unsigned i = 0; i < 40; i++) {
        frames[i].size = 80 + i;
        memset(frames[i].data, i, sizeof(frames[i].data));
    }
}
static void burst(unsigned count)
{
    assert(send_frame(&queue, frames) == (ssize_t)frames[0].size);
    assert(bulk.wakes == 1 && n.rx_size && !queue.receive_disabled);
    for (unsigned i = 1; i < count; i++) { assert(!send_frame(&queue, frames+i)); }
    assert(bulk.wakes == 1 && n.parent.count[MORPH_IN] == 1);
    assert(queue.tail - queue.head == count - 1);
}
static size_t read_part(size_t offset, size_t wanted)
{
    assert(offset <= MN_NTB_MAX && wanted <= MN_NTB_MAX);
    USBPacket p = { .size = wanted, .data = block + offset };
    mn_bulk_in(&n, &p);
    assert(!p.status && p.actual_length && !n.rx_filling);
    return offset + p.actual_length;
}
static void check_block(size_t length, unsigned seq, unsigned first, unsigned count)
{
    MorphNcmSpan spans[MN_FRAMES];
    assert(length <= n.input_limit && mn_get16(block+8) == length && mn_get16(block+6) == seq);
    assert(mn_decode(block, length, spans) == count);
    for (unsigned i = 0; i < count; i++) {
        check_frame(block + spans[i].offset, spans[i].length, first+i);
    }
}
static void complete(size_t length, unsigned seq, unsigned first, unsigned count)
{
    check_block(length, seq, first, count);
    assert(n.parent.count[MORPH_READ] == first + count);
    assert(stats.blocks == seq + 1 && stats.datagrams == first + count);
}
static void drained(unsigned total, unsigned batches)
{
    assert(!n.rx_size && !n.rx_pos && !queue.receive_disabled && queue.head == queue.tail);
    assert(n.parent.count[MORPH_IN] == total && n.parent.count[MORPH_READ] == total);
    assert(stats.batched == batches && stats.datagrams == total && stats.blocks == bulk.wakes);
    USBPacket p = { .size = MN_NTB_MAX };
    mn_bulk_in(&n, &p);
    assert(p.status == USB_RET_NAK && !p.actual_length);
}

static void expect_dns_reply(unsigned id)
{
    /* Seed the query directly; this fixture does not exercise the USB OUT path. */
    uint8_t query[60] = {0};
    uint8_t *ip = query + 14, *udp = ip + 20, *dns = udp + 8;
    query[12] = 8;
    ip[0] = 0x45;
    ip[3] = 40;
    ip[9] = 17;
    memcpy(ip + 12, "\x0a\x00\x02\x0f\x0a\x00\x02\x03", 8);
    udp[0] = 1;
    udp[3] = 53;
    udp[5] = 20;
    dns[1] = id;
    dns[5] = 1;
    mn_dns_observe(&stats, query, sizeof(query), true);
    memcpy(ip + 12, "\x0a\x00\x02\x03\x0a\x00\x02\x0f", 8);
    udp[0] = 0;
    udp[1] = 53;
    udp[2] = 1;
    udp[3] = 0;
    dns[2] = 0x80;
    dns[7] = 1;
    memcpy(frames[id].data, query, sizeof(query));
}

static void dns_batch(void)
{
    start(USB_SPEED_HIGH);
    for (unsigned i = 0; i < 4; i++) { expect_dns_reply(i); }
    now = 5;
    burst(4);
    assert(stats.answers == 1 && stats.buffered && !stats.blocks);
    now = 30;
    complete(read_part(0, MN_NTB_MAX), 0, 0, 4);
    assert(stats.queries == 4 && stats.answers == 4 && !stats.unmatched && !stats.buffered);
    assert(stats.resolver_ms[0] == 1 && stats.resolver_ms[1] == 3 && stats.usb_ms[1] == 1);
    drained(4, 1);
}

static void resets(bool bus_reset)
{
    start(USB_SPEED_FULL);
    expect_dns_reply(0);
    expect_dns_reply(2); /* Must be retired on reset, not matched afterward. */
    burst(3);
    assert(read_part(0, 64) == 64 && stats.buffered && stats.answers == 1);
    if (bus_reset) {
        mn_reset(&n.parent.dev);
        assert(!n.sequence && n.input_limit == MN_NTB_MAX);
    } else {
        mn_interface(&n.parent.dev, 1, 1, 0);
        assert(n.sequence == 1 && intr.wakes == 2);
    }
    assert(!n.active && !n.rx_size && !n.rx_pos && !n.rx_filling);
    assert(!stats.blocks && !stats.buffered && stats.retired == 1);
    assert(queue.tail - queue.head == 2 && !n.parent.count[MORPH_READ]);
    n.parent.read_offset = 1; /* Frame zero was deliberately discarded. */
    mn_interface(&n.parent.dev, 1, 0, 1);
    assert(n.rx_size && bulk.wakes == 2 && queue.tail - queue.head == 1);
    now = 100;
    check_block(read_part(0, MN_NTB_MAX), bus_reset ? 0 : 1, 1, 2);
    assert(queue.head == queue.tail && !queue.receive_disabled && !n.rx_size && !n.rx_pos);
    assert(n.parent.count[MORPH_IN] == 3 && n.parent.count[MORPH_READ] == 2);
    assert(stats.blocks == 1 && stats.batched == 1 && stats.datagrams == 2);
    assert(stats.answers == 1 && stats.unmatched == 1 && stats.usb_ms[0] == 1 && !stats.usb_ms[2]);
}

int main(void)
{
    (void)mn_dns_report;
    dns_batch();
    start(USB_SPEED_HIGH);
    burst(35);
    complete(read_part(0, MN_NTB_MAX), 0, 0, 16);
    assert(queue.receive_disabled && queue.tail - queue.head == 18 && bulk.wakes == 2);
    complete(read_part(0, MN_NTB_MAX), 1, 16, 16);
    complete(read_part(0, MN_NTB_MAX), 2, 32, 3);
    drained(35, 3);

    start(USB_SPEED_FULL);
    uint8_t limit[4];
    stl_le_p(limit, MN_NTB_MIN);
    USBPacket p = {0};
    mn_control(&n.parent.dev, &p, ClassInterfaceOutRequest | 0x86, 0, 0, 4, limit);
    assert(!p.status && n.input_limit == MN_NTB_MIN);
    frames[0].size = 1000;
    frames[1].size = 998;
    burst(4);
    size_t full = read_part(0, MN_NTB_MIN);
    assert(full == MN_NTB_MIN); /* Two frames fill the limit; the third must be retried. */
    complete(full, 0, 0, 2);
    complete(read_part(0, MN_NTB_MIN), 1, 2, 2);
    drained(4, 2);

    start(USB_SPEED_FULL);
    frames[0].size = 98; /* With the NTB header, two 64-byte packets plus a pad byte. */
    burst(4);
    size_t pos = read_part(0, 64);
    assert(pos == 64 && !stats.blocks && !n.parent.count[MORPH_READ] && queue.head == 0);
    assert(n.parent.count[MORPH_IN] == 1 && bulk.wakes == 1);
    pos = read_part(pos, MN_NTB_MAX);
    assert(pos == 129);
    complete(pos, 0, 0, 1);
    complete(read_part(0, MN_NTB_MAX), 1, 1, 3);
    drained(4, 1);

    start(USB_SPEED_HIGH);
    Frame bad = { .size = MN_ETH_MAX + 1 };
    assert(send_frame(&queue, &bad) < 0 && !bulk.wakes);
    burst(1);
    assert(!send_frame(&queue, &bad) && !send_frame(&queue, frames+1));
    complete(read_part(0, MN_NTB_MAX), 0, 0, 1); /* rejected append, then dropped at head */
    complete(read_part(0, MN_NTB_MAX), 1, 1, 1);
    drained(2, 0);

    resets(false);
    resets(true);
    puts("NCM receive fixture passed");
    return 0;
}
