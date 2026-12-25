/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Bounded CDC-NCM transfer tests. No Windows driver, QEMU or device. */
#include <assert.h>
#include <stdio.h>
#include "morph_ncm.h"

int main(void)
{
    uint8_t wire[MN_NTB_MAX], ethernet[MN_ETH_MAX];
    MorphNcmSpan spans[MN_FRAMES];
    for (unsigned i = 0; i < sizeof(ethernet); i++) {
        ethernet[i] = (uint8_t)i;
    }
    for (size_t mps = 64; mps <= 512; mps *= 8) {
        for (size_t len = 14; len <= MN_ETH_MAX; len++) {
            memset(wire, 0xa5, MN_NTB_MIN);
            size_t block = mn_encode(wire, MN_NTB_MIN, 0xabcd, mps, ethernet, len);
            assert(block == MN_DATA + len + ((MN_DATA + len) % mps == 0));
            assert(block % mps != 0 && wire[block] == 0xa5);
            assert(mn_get16(wire + 6) == 0xabcd && mn_get16(wire + 8) == block);
            assert(mn_decode(wire, block, spans) == 1);
            assert(spans[0].offset == MN_DATA && spans[0].length == len);
            assert(!memcmp(wire + spans[0].offset, ethernet, len));
            assert(!mn_decode(wire, block - 1, spans));
        }
    }
    assert(!mn_encode(wire, MN_NTB_MIN - 1, 0, 64, ethernet, 42));
    assert(!mn_encode(wire, MN_NTB_MAX + 1, 0, 64, ethernet, 42));
    assert(!mn_encode(wire, MN_NTB_MIN, 0, 512, ethernet, MN_ETH_MAX + 1));
    /* Independent layout: datagrams precede the NDP and have alignment gaps. */
    uint8_t two[160] = { 'N', 'C', 'M', 'H', 12, 0, 1, 0, 160, 0, 140, 0 };
    const uint8_t table[20] = { 'N', 'C', 'M', '0', 20, 0, 0, 0,
                               14, 0, 60, 0, 78, 0, 60, 0, 0, 0, 0, 0 };
    memcpy(two + 140, table, sizeof(table));
    assert(mn_decode(two, sizeof(two), spans) == 2);
    assert(spans[0].offset == 14 && spans[1].offset == 78);
    for (size_t n = 0; n < sizeof(two); n++) {
        assert(!mn_decode(two, n, spans));
    }
    mn_put16(two + 8, 0);
    assert(mn_decode(two, sizeof(two), spans) == 2);
    mn_put16(two + 8, sizeof(two));
    const unsigned invalid[][2] = {
        {0, 0}, {4, 16}, {8, 0xffff}, {10, 0xffff}, {10, 141},
        {140, 0}, {144, 16}, {146, 140}, {148, 4}, {150, 0},
        {152, 70}, {152, 100}, {154, 0xffff}, {156, 16}, {158, 1}
    };
    for (size_t i = 0; i < sizeof(invalid)/sizeof(invalid[0]); i++) {
        uint8_t *field = two + invalid[i][0];
        unsigned saved = mn_get16(field);
        mn_put16(field, invalid[i][1]);
        assert(!mn_decode(two, sizeof(two), spans));
        mn_put16(field, saved);
    }
    puts("PASS: 3002 CDC-NCM round trips, aggregation, short transfers and malformed tables");
    return 0;
}
