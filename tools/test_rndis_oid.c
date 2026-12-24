/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Exercise the adapter helpers without a guest, network or host driver. */
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#define ETH_FRAME_LEN 1514
typedef uint32_t le32;
enum {
    OID_GEN_CURRENT_PACKET_FILTER, OID_GEN_MAXIMUM_LOOKAHEAD,
    OID_GEN_CURRENT_LOOKAHEAD, OID_GEN_RNDIS_CONFIG_PARAMETER,
    OID_GEN_MAXIMUM_FRAME_SIZE, OID_GEN_SUPPORTED_LIST, OID_GEN_MAC_OPTIONS,
    OID_802_3_MAXIMUM_LIST_SIZE, OID_802_3_MULTICAST_LIST, OID_802_3_MAC_OPTIONS,
};
static const uint32_t oid_supported_list[] = { OID_GEN_CURRENT_PACKET_FILTER };
typedef struct {
    uint32_t morph_oid_seen, morph_lookahead;
    uint8_t morph_multicast[16 * 6];
    unsigned morph_multicast_bytes;
    bool filter;
} USBNetState;

static uint32_t ldl_le_p(const uint8_t *p)
{
    return p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

static void stl_le_p(uint8_t *p, uint32_t value)
{
    for (int i = 0; i < 4; ++i) { p[i] = value >> (8 * i); }
}

static int ndis_query(USBNetState *s, uint32_t oid, uint8_t *in, unsigned len,
                      uint8_t *out, size_t capacity)
{
    (void)in; (void)len;
    assert(capacity >= 4);
    stl_le_p(out, oid == OID_GEN_SUPPORTED_LIST ? oid_supported_list[0] : s->filter);
    return 4;
}

static int ndis_set(USBNetState *s, uint32_t oid, uint8_t *in, unsigned len)
{
    assert(oid == OID_GEN_CURRENT_PACKET_FILTER && len == 4);
    s->filter = ldl_le_p(in) != 0;
    return 0;
}

#include "morph_rndis_oid.inc"

int main(void)
{
    USBNetState state = { 0 };
    uint8_t msg[32] = { 0 }, out[128] = { 0 };
    uint32_t off, size;
    stl_le_p(msg + 4, 28);
    stl_le_p(msg + 20, 20);
    assert(morph_oid_range(msg, 28, &off, &size) && off == 28 && size == 0);
    assert(!morph_oid_range(msg, 27, &off, &size));
    stl_le_p(msg + 16, 4);
    assert(!morph_oid_range(msg, 32, &off, &size));
    stl_le_p(msg + 4, 32);
    assert(morph_oid_range(msg, 32, &off, &size) && off == 28 && size == 4);
    stl_le_p(msg + off, 1);
    assert(morph_oid_set(&state, OID_GEN_CURRENT_PACKET_FILTER, msg + off, size) == 0);
    assert(state.filter);
    assert(morph_oid_set(&state, OID_GEN_CURRENT_PACKET_FILTER, msg, 0) < 0);
    stl_le_p(msg + 20, UINT32_MAX);
    assert(!morph_oid_range(msg, 32, &off, &size));
    assert(morph_oid_set(&state, OID_GEN_CURRENT_LOOKAHEAD, msg + 28, 4) == 0);
    assert(morph_oid_query(&state, OID_GEN_CURRENT_LOOKAHEAD, NULL, 0, out, sizeof(out)) == 4);
    assert(ldl_le_p(out) == 1);
    assert(morph_oid_query(&state, OID_GEN_MAXIMUM_FRAME_SIZE, NULL, 0, out, sizeof(out)) == 4);
    assert(ldl_le_p(out) == 1500);
    assert(morph_oid_query(&state, OID_GEN_SUPPORTED_LIST, NULL, 0, out, sizeof(out)) == 16);
    assert(ldl_le_p(out + 8) == OID_GEN_CURRENT_LOOKAHEAD);
    assert(morph_oid_set(&state, OID_802_3_MULTICAST_LIST, msg, 12) == 0);
    assert(morph_oid_query(&state, OID_802_3_MULTICAST_LIST, NULL, 0, out, sizeof(out)) == 12);
    assert(!memcmp(out, msg, 12));
    assert(morph_oid_set(&state, OID_802_3_MULTICAST_LIST, msg, 7) < 0);
    assert(morph_oid_set(&state, OID_802_3_MULTICAST_LIST, NULL, 0) == 0);
    assert(morph_oid_query(&state, OID_802_3_MULTICAST_LIST, NULL, 0, out, sizeof(out)) == 0);
    assert(morph_oid_query(&state, OID_802_3_MAC_OPTIONS, NULL, 0, out, sizeof(out)) == 4);
    assert(!ldl_le_p(out));
    assert(morph_oid_set(&state, OID_GEN_RNDIS_CONFIG_PARAMETER, msg, 4) < 0);
    morph_oid_result(&state, OID_GEN_CURRENT_PACKET_FILTER, true, true);
    morph_oid_result(&state, OID_GEN_CURRENT_PACKET_FILTER, true, true);
    assert(state.morph_oid_seen == 8);
    puts("PASS: empty OID payloads, lookahead, MTU, multicast, MAC options and packet filter");
    return 0;
}
