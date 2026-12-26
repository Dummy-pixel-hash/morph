/* SPDX-License-Identifier: GPL-2.0-or-later */
/* GlobalSize is allocation capacity, not string length. Inspect at most
 * LIMIT + 1 UTF-16 units, never copying padding or an invalid prefix. */
enum {
    MORPH_PASTE_LIMIT = 128,
    MORPH_PASTE_SHIFT = 0x80,
    MORPH_PASTE_LETTER = 0x100,
};

static unsigned morph_paste_scan(uint16_t ch)
{
    static const struct {
        unsigned base;
        const char *plain, *shifted;
    } rows[] = {
        { 0x02, "1234567890-=", "!@#$%^&*()_+" },
        { 0x10, "qwertyuiop[]", "QWERTYUIOP{}" },
        { 0x1e, "asdfghjkl;'`", "ASDFGHJKL:\"~" },
        { 0x2b, "\\zxcvbnm,./", "|ZXCVBNM<>?" },
    };
    if (ch < ' ' || ch > '~') {
        return 0;
    }
    if (ch == ' ') {
        return 0x39;
    }
    for (unsigned i = 0; i < sizeof(rows) / sizeof(rows[0]); i++) {
        for (unsigned j = 0; rows[i].plain[j]; j++) {
            bool shift = ch == rows[i].shifted[j];
            if (shift || ch == rows[i].plain[j]) {
                bool letter = rows[i].plain[j] >= 'a' && rows[i].plain[j] <= 'z';
                return (rows[i].base + j) | (shift ? MORPH_PASTE_SHIFT : 0) |
                       (letter ? MORPH_PASTE_LETTER : 0);
            }
        }
    }
    return 0;
}

static unsigned morph_paste_decode(const uint16_t *text, size_t bytes,
                                   uint16_t out[MORPH_PASTE_LIMIT])
{
    if (!text || bytes < sizeof(*text)) {
        return 0;
    }
    unsigned n = 0;
    size_t units = bytes / sizeof(*text);
    while (n < units && n < MORPH_PASTE_LIMIT && morph_paste_scan(text[n])) {
        n++;
    }
    if (!n || n == units || text[n]) {
        return 0;
    }
    for (unsigned i = 0; i < n; i++) {
        out[i] = morph_paste_scan(text[i]);
    }
    return n;
}
