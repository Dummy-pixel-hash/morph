/* SPDX-License-Identifier: GPL-2.0-or-later */
/* CDC-NCM 1.0, NTB16, one NDP, Ethernet without CRC. */
#ifndef MORPH_NCM_H
#define MORPH_NCM_H
#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>
#include <string.h>

#define MN_NTB_MAX 16384u
#define MN_NTB_MIN 2048u
#define MN_FRAMES 16u
#define MN_ETH_MAX 1514u
#define MN_NTH 12u
#define MN_NDP 16u
#define MN_DATA (MN_NTH + MN_NDP + 2u) /* Align IP header, not Ethernet. */

typedef struct MorphNcmSpan {
    uint16_t offset, length;
} MorphNcmSpan;

static uint16_t mn_get16(const uint8_t *p)
{
    return p[0] | ((uint16_t)p[1] << 8);
}

static void mn_put16(uint8_t *p, uint16_t value)
{
    p[0] = value;
    p[1] = value >> 8;
}

/* Validate the complete transfer before submitting any datagrams. Reject
 * chained NDPs, overlapping regions, unterminated lists and out-of-bounds
 * references. Offsets are 16-bit; arithmetic is performed in size_t. */
static unsigned mn_decode(const uint8_t *p, size_t length, MorphNcmSpan *spans)
{
    if (length < MN_NTH + MN_NDP || length > MN_NTB_MAX ||
        memcmp(p, "NCMH", 4) || mn_get16(p + 4) != MN_NTH) {
        return 0;
    }
    size_t block = mn_get16(p + 8);
    size_t ndp = mn_get16(p + 10);
    if (!block) {
        block = length; /* Short-packet-terminated NTB. */
    }
    if (block > length || block < MN_NTH + MN_NDP || ndp < MN_NTH ||
        ndp % 4 || ndp > block - MN_NDP || memcmp(p + ndp, "NCM0", 4)) {
        return 0;
    }
    size_t table = mn_get16(p + ndp + 4);
    if (table < MN_NDP || table % 4 || table > block - ndp || mn_get16(p + ndp + 6)) {
        return 0;
    }
    unsigned count = 0;
    for (size_t i = ndp + 8; i < ndp + table; i += 4) {
        size_t start = mn_get16(p + i), bytes = mn_get16(p + i + 2);
        if (!start && !bytes) {
            return count;
        }
        if (count == MN_FRAMES || start < MN_NTH || start > block ||
            bytes < 14 || bytes > MN_ETH_MAX || bytes > block - start ||
            (start < ndp + table && start + bytes > ndp)) {
            return 0;
        }
        for (unsigned j = 0; j < count; j++) {
            if (start < (size_t)spans[j].offset + spans[j].length &&
                start + bytes > spans[j].offset) {
                return 0;
            }
        }
        spans[count++] = (MorphNcmSpan){ start, bytes };
    }
    return 0;
}

/* One inbound frame per block: avoid batching latency during setup. Make
 * the transfer short unless it fills the negotiated guest buffer exactly. */
static size_t mn_encode(uint8_t *p, size_t limit, uint16_t seq, size_t mps,
                        const uint8_t *frame, size_t bytes)
{
    if (limit < MN_NTB_MIN || limit > MN_NTB_MAX || (mps != 64 && mps != 512) ||
        bytes < 14 || bytes > MN_ETH_MAX || MN_DATA + bytes > limit) {
        return 0;
    }
    size_t block = MN_DATA + bytes;
    memset(p, 0, MN_DATA);
    memcpy(p, "NCMH", 4);
    mn_put16(p + 4, MN_NTH);
    mn_put16(p + 6, seq);
    mn_put16(p + 10, MN_NTH);
    memcpy(p + MN_NTH, "NCM0", 4);
    mn_put16(p + MN_NTH + 4, MN_NDP);
    mn_put16(p + MN_NTH + 8, MN_DATA);
    mn_put16(p + MN_NTH + 10, bytes);
    memcpy(p + MN_DATA, frame, bytes);
    if (block < limit && !(block % mps)) {
        p[block++] = 0;
    }
    mn_put16(p + 8, block);
    return block;
}
#endif
