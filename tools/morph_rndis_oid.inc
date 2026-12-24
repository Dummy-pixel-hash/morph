/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Windows RNDIS query/set handling for the MORPH subclass only. */
#define MORPH_MTU (ETH_FRAME_LEN - 14)
#define MORPH_MULTICAST_MAX 16

/* Report only fixed request classes and outcomes, once per combination.
 * Never log guest-supplied data, MAC addresses or configuration values. */
static void morph_oid_result(USBNetState *s, uint32_t oid, bool set, bool ok)
{
    static const char *const labels[] = {
        "filter", "multicast", "lookahead", "config", "frame-size", "other"
    };
    unsigned group;

    switch (oid) {
    case OID_GEN_CURRENT_PACKET_FILTER: group = 0; break;
    case OID_802_3_MULTICAST_LIST: group = 1; break;
    case OID_GEN_MAXIMUM_LOOKAHEAD:
    case OID_GEN_CURRENT_LOOKAHEAD: group = 2; break;
    case OID_GEN_RNDIS_CONFIG_PARAMETER: group = 3; break;
    case OID_GEN_MAXIMUM_FRAME_SIZE: group = 4; break;
    default: group = 5; break;
    }
    unsigned bit = 1u << (4 * group + 2 * set + ok);
    if (!(s->morph_oid_seen & bit)) {
        s->morph_oid_seen |= bit;
        fprintf(stderr, "MORPH: RNDIS %s %s %s\n", set ? "set" : "query",
                labels[group], ok ? "accepted" : "rejected");
    }
}

static int morph_oid_query(USBNetState *s, uint32_t oid, uint8_t *in,
                           unsigned inlen, uint8_t *out, size_t capacity)
{
    if (capacity < sizeof(le32)) {
        return -1;
    }
    switch (oid) {
    case OID_GEN_SUPPORTED_LIST: {
        const uint32_t extra[] = { OID_GEN_MAXIMUM_LOOKAHEAD,
                                   OID_GEN_CURRENT_LOOKAHEAD, OID_GEN_MAC_OPTIONS };
        size_t required = sizeof(oid_supported_list) + sizeof(extra);
        if (capacity < required) {
            return -1;
        }
        int n = ndis_query(s, oid, in, inlen, out, capacity);
        if (n != (int)sizeof(oid_supported_list)) {
            return -1;
        }
        for (size_t i = 0; i < ARRAY_SIZE(extra); i++) {
            stl_le_p(out + n + i * sizeof(le32), extra[i]);
        }
        return required;
    }
    case OID_GEN_MAXIMUM_FRAME_SIZE:
    case OID_GEN_MAXIMUM_LOOKAHEAD:
        stl_le_p(out, MORPH_MTU);
        return sizeof(le32);
    case OID_GEN_CURRENT_LOOKAHEAD:
        stl_le_p(out, s->morph_lookahead);
        return sizeof(le32);
    case OID_802_3_MAXIMUM_LIST_SIZE:
        stl_le_p(out, MORPH_MULTICAST_MAX);
        return sizeof(le32);
    case OID_802_3_MULTICAST_LIST:
        if (s->morph_multicast_bytes > capacity) {
            return -1;
        }
        memcpy(out, s->morph_multicast, s->morph_multicast_bytes);
        return s->morph_multicast_bytes;
    case OID_802_3_MAC_OPTIONS:
        stl_le_p(out, 0);
        return sizeof(le32);
    case OID_GEN_MAC_OPTIONS:
        return ndis_query(s, oid, in, inlen, out, capacity);
    default:
        for (size_t i = 0; i < ARRAY_SIZE(oid_supported_list); i++) {
            if (oid_supported_list[i] == oid) {
                return ndis_query(s, oid, in, inlen, out, capacity);
            }
        }
        return -1;
    }
}

static int morph_oid_set(USBNetState *s, uint32_t oid, uint8_t *in, unsigned len)
{
    switch (oid) {
    case OID_GEN_CURRENT_PACKET_FILTER:
        if (len != sizeof(le32)) {
            return -1;
        }
        return ndis_set(s, oid, in, len);
    case OID_GEN_CURRENT_LOOKAHEAD:
        if (len != sizeof(le32) || ldl_le_p(in) > MORPH_MTU) {
            return -1;
        }
        s->morph_lookahead = ldl_le_p(in);
        return 0;
    case OID_802_3_MULTICAST_LIST:
        if (len % 6 || len > sizeof(s->morph_multicast)) {
            return -1;
        }
        /* A zero-byte SET clears the list. No input bytes are required. */
        memset(s->morph_multicast, 0, sizeof(s->morph_multicast));
        if (len) {
            memcpy(s->morph_multicast, in, len);
        }
        s->morph_multicast_bytes = len;
        return 0;
    default:
        return -1;
    }
}

/* QUERY and SET share the same 28-byte header. Offsets are relative to
 * RequestId (byte 8), not the start of the USB transfer. */
static bool morph_oid_range(const uint8_t *data, size_t received,
                            uint32_t *offset, uint32_t *size)
{
    if (received < 28) {
        return false;
    }
    uint32_t length = ldl_le_p(data + 4);
    uint32_t bytes = ldl_le_p(data + 16);
    uint32_t relative = ldl_le_p(data + 20);
    if (length < 28 || length > received || (relative < 20 && (relative || bytes)) ||
        relative > length - 8 || bytes > length - 8 - relative) {
        return false;
    }
    *offset = relative + 8;
    *size = bytes;
    return true;
}
