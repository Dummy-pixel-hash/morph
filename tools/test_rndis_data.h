/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Synthetic USB submissions around the production MORPH RNDIS bulk handler.
 * The sole backend is the in-process libslirp fixture in test_slirp_dhcp.c. */
#define ETH_FRAME_LEN 1514
#define RNDIS_PACKET_MSG 1
#define USB_RET_STALL (-3)

typedef struct USBPacket {
    const uint8_t *data;
    size_t size, consumed;
    int status;
} USBPacket;

typedef struct NetQueue {
    Slirp *stack;
    unsigned sent;
    size_t last_size;
} NetQueue;

typedef struct USBNetState {
    uint8_t out_buf[2048];
    unsigned out_ptr, morph_data_seen;
    bool morph_dhcp_seen;
    struct { struct { uint8_t a[6]; } macaddr; } conf;
    NetQueue nic;
} USBNetState;

static uint32_t ldl_le_p(const uint8_t *p)
{
    return p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static void put_le32(uint8_t *p, uint32_t value)
{
    for (int i = 0; i < 4; ++i) {
        p[i] = value >> (8 * i);
    }
}

static size_t usb_packet_size(USBPacket *p) { return p->size; }

static void usb_packet_copy(USBPacket *p, uint8_t *buf, size_t size)
{
    assert(size <= p->size - p->consumed);
    memcpy(buf, p->data + p->consumed, size);
    p->consumed += size;
}

#define qemu_get_queue(nic) (&(nic))
static void qemu_send_packet(NetQueue *queue, const uint8_t *data, size_t size)
{
    queue->sent++;
    queue->last_size = size;
    if (queue->stack) {
        /* Never deliver a routable packet to the NAT fixture. */
        assert(size >= 42 && lduw_be_p(data + 12) == 0x0806);
        slirp_input(queue->stack, data, (int)size);
    }
}

#include "morph_rndis_data.inc"

static void submit_bulk(USBNetState *adapter, const uint8_t *wire, size_t size)
{
    USBPacket packet = { .data = wire, .size = size };
    morph_rndis_out(adapter, &packet);
    assert(!packet.status && packet.consumed == size);
}

static void make_message(uint8_t *wire, size_t length)
{
    memset(wire, 0, length);
    put_le32(wire, RNDIS_PACKET_MSG);
    put_le32(wire + 4, length);
    put_le32(wire + 8, MORPH_RNDIS_HEADER - 8);
    put_le32(wire + 12, length - MORPH_RNDIS_HEADER);
}

/* Classify synthetic headers only. Never hand these frames to libslirp. */
static void check_data_markers(void)
{
    USBNetState adapter = { 0 };
    uint8_t frame[54] = { 0 };
    uint8_t *ip = frame + 14;
    frame[12] = 8;
    ip[0] = 0x45;
    ip[3] = 40;
    ip[9] = 17;
    ip[16] = 10;
    ip[18] = 2;
    ip[19] = 3;
    ip[23] = 53;
    for (unsigned i = 0; i < sizeof(frame); ++i) {
        morph_data_stage(&adapter, frame, i, MORPH_OUT);
    }
    ip[6] = 0x20;
    morph_data_stage(&adapter, frame, sizeof(frame), MORPH_OUT);
    assert(!adapter.morph_data_seen);
    ip[6] = 0;
    morph_data_stage(&adapter, frame, sizeof(frame), MORPH_OUT);
    assert(adapter.morph_data_seen == (1u << MORPH_DNS));
    memcpy(ip + 12, ip + 16, 4);
    ip[21] = 53;
    morph_data_stage(&adapter, frame, sizeof(frame), MORPH_IN);
    morph_data_stage(&adapter, frame, sizeof(frame), MORPH_READ);
    assert(adapter.morph_data_seen == (0x111u << MORPH_DNS));
    ip[9] = 6;
    ip[32] = 0x50;
    morph_data_stage(&adapter, frame, sizeof(frame), MORPH_OUT);
    assert(adapter.morph_data_seen & (1u << MORPH_TCP));
}

static void check_framing(void)
{
    USBNetState adapter = { 0 };
    uint8_t wire[2049] = { 0 };
    make_message(wire, 128);
    wire[128] = 0xff;
    assert(morph_rndis_in_size(wire, sizeof(wire), 128) == 129);
    assert(wire[128] == 0 && ldl_le_p(wire + 4) == 128);
    assert(morph_rndis_in_size(wire, 128, 128) == 128);
    assert(morph_rndis_in_size(wire, sizeof(wire), 127) == 127);
    submit_bulk(&adapter, wire, 129);
    assert(adapter.nic.sent == 1 && adapter.nic.last_size == 84 && !adapter.out_ptr);
    submit_bulk(&adapter, wire, 64);
    assert(adapter.nic.sent == 1 && adapter.out_ptr == 64);
    submit_bulk(&adapter, wire + 64, 64);
    submit_bulk(&adapter, wire + 128, 1);
    assert(adapter.nic.sent == 2 && !adapter.out_ptr);
    submit_bulk(&adapter, wire, 64);
    submit_bulk(&adapter, NULL, 0);
    assert(!adapter.out_ptr);
    submit_bulk(&adapter, wire, 63);
    assert(!adapter.out_ptr);
    put_le32(wire + 8, UINT32_MAX);
    submit_bulk(&adapter, wire, 128);
    assert(!adapter.out_ptr && adapter.nic.sent == 2);
    USBPacket oversized = { .data = wire, .size = sizeof(wire) };
    morph_rndis_out(&adapter, &oversized);
    assert(oversized.status == USB_RET_STALL && !adapter.out_ptr && !oversized.consumed);
    make_message(wire, MORPH_RNDIS_HEADER + ETH_FRAME_LEN);
    submit_bulk(&adapter, wire, MORPH_RNDIS_HEADER + ETH_FRAME_LEN);
    assert(adapter.nic.sent == 3 && adapter.nic.last_size == ETH_FRAME_LEN);
}
