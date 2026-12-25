/* SPDX-License-Identifier: GPL-2.0-or-later */
/* One RNDIS packet per transfer, as advertised by this full-speed device.
 * The USB terminator is not part of the RNDIS MessageLength. */
#define MORPH_BULK_PACKET 64u
#define MORPH_RNDIS_HEADER 44u

typedef enum MorphDataStage {
    MORPH_GATEWAY_ARP, MORPH_RESOLVER_ARP, MORPH_DNS, MORPH_TCP,
    MORPH_DATA_KINDS
} MorphDataStage;

typedef enum MorphDirection {
    MORPH_OUT, MORPH_IN, MORPH_READ
} MorphDirection;

/* Compare ARP with the lab pool and NIC without retaining any addresses. A
 * gateway probe made before the lease must not mask later resolution attempts.
 * Bits 14..25 are separate from the original traffic and framing markers. */
static void morph_arp_evidence(USBNetState *s, const uint8_t *arp, const uint8_t *ether,
                               MorphDataStage stage, MorphDirection direction)
{
    if (!s->morph_dhcp_seen || stage > MORPH_RESOLVER_ARP || direction > MORPH_READ) {
        return;
    }
    const bool out = direction == MORPH_OUT;
    const uint8_t *local = arp + (out ? 8 : 18);
    const uint8_t *peer = arp + (out ? 18 : 8);
    const uint8_t *mac = s->conf.macaddr.a;
    /* The fixed libslirp DHCP pool has 16 slots starting at 10.0.2.15.
     * This is a consistency check, not a per-transaction correlation. */
    uint32_t address = ldl_be_p(local + 6);
    bool matches = address >= 0x0a00020f && address <= 0x0a00021e &&
                   !memcmp(local, mac, 6) && !memcmp(ether + (out ? 6 : 0), mac, 6);
    if (!out) {
        matches = matches && !(peer[0] & 1) && !memcmp(peer, ether + 6, 6);
    }
    unsigned bit = 1u << (14 + stage * 6 + direction * 2 + matches);
    if (!(s->morph_data_seen & bit)) {
        static const char *const paths[] = { "out", "in", "read" };
        s->morph_data_seen |= bit;
        fprintf(stderr, "MORPH: post-DHCP %s %s %s\n",
                stage == MORPH_GATEWAY_ARP ? "gateway" : "resolver",
                paths[direction], matches ? "matched" : "unmatched");
    }
}

/* Only retain fixed categories, never addresses, ports or packet contents.
 * OUT: submitted to the net queue, IN: accepted by the adapter, READ: last
 * payload bytes copied into a USB IN request. None proves Windows accepted it. */
static void morph_data_stage(USBNetState *s, const uint8_t *frame, size_t size,
                             MorphDirection direction)
{
    static const char *const names[] = { "gateway-arp", "resolver-arp", "dns", "tcp" };
    static const char *const paths[] = { "out", "in", "read" };
    MorphDataStage stage;
    bool out = direction == MORPH_OUT;

    if (size < 14) {
        return;
    }
    uint16_t type = lduw_be_p(frame + 12);
    if (type == 0x0806 && size >= 42) {
        const uint8_t *arp = frame + 14;
        if (lduw_be_p(arp) != 1 || lduw_be_p(arp + 2) != 0x0800 ||
            arp[4] != 6 || arp[5] != 4 || lduw_be_p(arp + 6) != (out ? 1 : 2)) {
            return;
        }
        uint32_t service = ldl_be_p(arp + (out ? 24 : 14));
        if (service == 0x0a000202) {
            stage = MORPH_GATEWAY_ARP;
        } else if (service == 0x0a000203) {
            stage = MORPH_RESOLVER_ARP;
        } else {
            return;
        }
        morph_arp_evidence(s, arp, frame, stage, direction);
    } else if (type == 0x0800 && size >= 34) {
        const uint8_t *ip = frame + 14;
        size_t hdr = (ip[0] & 15) * 4;
        size_t len = lduw_be_p(ip + 2);
        if ((ip[0] >> 4) != 4 || hdr < 20 || len > size - 14 ||
            len < hdr + 8 || (lduw_be_p(ip + 6) & 0x3fff)) {
            return;
        }
        if (ip[9] == 17 && lduw_be_p(ip + hdr + (out ? 2 : 0)) == 53 &&
            ldl_be_p(ip + (out ? 16 : 12)) == 0x0a000203) {
            stage = MORPH_DNS;
        } else if (ip[9] == 6 && len >= hdr + 20) {
            stage = MORPH_TCP;
        } else {
            return;
        }
    } else {
        return;
    }
    unsigned bit = 1u << (stage + MORPH_DATA_KINDS * direction);
    if (!(s->morph_data_seen & bit)) {
        s->morph_data_seen |= bit;
        fprintf(stderr, "MORPH: Ethernet %s %s\n", names[stage], paths[direction]);
    }
}

static void morph_framing_event(USBNetState *s, bool padding)
{
    unsigned bit = 1u << (3 * MORPH_DATA_KINDS + padding);
    if (!(s->morph_data_seen & bit)) {
        s->morph_data_seen |= bit;
        fprintf(stderr, "MORPH: Ethernet framing %s\n", padding ? "padding" : "discard");
    }
}

/* MessageLength still describes just the RNDIS message, not USB padding. */
static size_t morph_rndis_in_size(uint8_t *buffer, size_t capacity, size_t length)
{
    if (length < capacity && length % MORPH_BULK_PACKET == 0) {
        buffer[length++] = 0;
    }
    return length;
}

static void morph_rndis_out(USBNetState *s, USBPacket *p)
{
    const size_t transfer = usb_packet_size(p);
    uint8_t *buf = s->out_buf;
    size_t capacity = sizeof(s->out_buf);

    if (!transfer) {
        /* A ZLP ends the transfer. Never join an unfinished packet to the next one. */
        if (s->out_ptr) {
            morph_framing_event(s, false);
        }
        s->out_ptr = 0;
        return;
    }
    if (s->out_ptr > capacity || transfer > capacity - s->out_ptr) {
        s->out_ptr = 0;
        morph_framing_event(s, false);
        p->status = USB_RET_STALL;
        return;
    }
    usb_packet_copy(p, buf + s->out_ptr, transfer);
    s->out_ptr += transfer;
    size_t used = s->out_ptr;
    if (used == 1 && !buf[0]) {
        /* The one-byte USB terminator can arrive in its own submission. */
        morph_framing_event(s, true);
        s->out_ptr = 0;
        return;
    }
    if (used < 8 || ldl_le_p(buf) != RNDIS_PACKET_MSG) {
        goto discard;
    }
    size_t length = ldl_le_p(buf + 4);
    if (length < MORPH_RNDIS_HEADER || length > capacity) {
        goto discard;
    }
    if (used < length) {
        if (!(transfer % MORPH_BULK_PACKET)) {
            return; /* full USB packets, more data pending */
        }
        goto discard;
    }
    size_t relative = ldl_le_p(buf + 8);
    size_t bytes = ldl_le_p(buf + 12);
    if (relative < MORPH_RNDIS_HEADER - 8 || relative > length - 8 ||
        bytes < 14 || bytes > ETH_FRAME_LEN || bytes > length - 8 - relative) {
        goto discard;
    }
    if (used != length) {
        if (length % MORPH_BULK_PACKET || used - length != 1 || buf[length]) {
            goto discard;
        }
        morph_framing_event(s, true);
    }
    s->out_ptr = 0;
    morph_data_stage(s, buf + 8 + relative, bytes, MORPH_OUT);
    qemu_send_packet(qemu_get_queue(s->nic), buf + 8 + relative, bytes);
    return;

discard:
    s->out_ptr = 0;
    morph_framing_event(s, false);
}
