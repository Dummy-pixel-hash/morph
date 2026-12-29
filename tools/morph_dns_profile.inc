/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Optional passive timing for the lab's IPv4 UDP resolver. No names,
 * answers, addresses, individual IDs, ports or timestamps leave the device.
 * Only the fixed DNS header is examined. Called under the QEMU main lock. */
#define MN_DNS_SLOTS 64
#define MN_DNS_WINDOW_MS 30000

typedef struct MnDnsPending {
    uint32_t key; /* transient (client port, DNS ID); port zero is ignored */
    int64_t started;
} MnDnsPending;

typedef struct MnDnsProfile {
    MnDnsPending pending[MN_DNS_SLOTS];
    unsigned queries, repeats, retired, unmatched;
    unsigned answers, empty, errors, truncated;
    unsigned resolver_ms[5], usb_ms[5];
    unsigned blocks, batched, datagrams;
    /* Only one NTB can be pending. Record the first DNS reply in it. */
    bool buffered;
    int64_t buffered_at;
} MnDnsProfile;

static void mn_dns_reset(MnDnsProfile *s)
{
    for (unsigned i = 0; i < MN_DNS_SLOTS; i++) {
        s->retired += s->pending[i].key != 0;
    }
    memset(s->pending, 0, sizeof(s->pending));
    s->buffered = false;
}

static void mn_dns_time(unsigned bins[5], int64_t elapsed)
{
    unsigned index = elapsed <= 10 ? 0 : elapsed <= 50 ? 1 : elapsed <= 250 ? 2 :
                     elapsed <= 1000 ? 3 : 4;
    bins[index]++;
}

/* Measure from the first observed query, not the latest retransmission.
 * A key match isn't proof that Windows used or accepted the answer. */
static void mn_dns_observe(MnDnsProfile *s, const uint8_t *frame, size_t bytes, bool out)
{
    if (bytes < 14 + 20 + 8 + 12 || lduw_be_p(frame + 12) != 0x0800) {
        return;
    }
    const uint8_t *ip = frame + 14;
    size_t header = (ip[0] & 15) * 4, length = lduw_be_p(ip + 2);
    if ((ip[0] >> 4) != 4 || header < 20 || ip[9] != 17 || (lduw_be_p(ip + 6) & 0x3fff) ||
        length > bytes - 14 || length < header + 20 ||
        ldl_be_p(ip + (out ? 16 : 12)) != 0x0a000203 ||
        ldl_be_p(ip + (out ? 12 : 16)) != 0x0a00020f) {
        return;
    }
    const uint8_t *udp = ip + header, *dns = udp + 8;
    uint16_t port = lduw_be_p(udp + (out ? 0 : 2));
    if (!port || lduw_be_p(udp + (out ? 2 : 0)) != 53 ||
        lduw_be_p(udp + 4) != length - header || (dns[2] & 0xf8) != (out ? 0 : 0x80)) {
        return;
    }
    uint32_t key = ((uint32_t)port << 16) | lduw_be_p(dns);
    int64_t now = qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL);
    MnDnsPending *match = NULL, *slot = &s->pending[0];
    for (unsigned i = 0; i < MN_DNS_SLOTS; i++) {
        MnDnsPending *p = &s->pending[i];
        if (p->key && (now < p->started || now - p->started > MN_DNS_WINDOW_MS)) {
            *p = (MnDnsPending){ 0 };
            s->retired++;
        }
        if (p->key == key) { match = p; }
        if (!p->key || (slot->key && p->started < slot->started)) { slot = p; }
    }
    if (out) {
        s->queries++;
        if (match) {
            s->repeats++;
        } else {
            s->retired += slot->key != 0;
            *slot = (MnDnsPending){ key, now };
        }
        return;
    }
    if (!s->buffered) {
        s->buffered = true;
        s->buffered_at = now;
    }
    if (!match) {
        s->unmatched++;
        return;
    }
    mn_dns_time(s->resolver_ms, now - match->started);
    *match = (MnDnsPending){ 0 };
    if (dns[2] & 2) { s->truncated++; }
    else if (dns[3] & 15) { s->errors++; }
    else if (lduw_be_p(dns + 6)) { s->answers++; }
    else { s->empty++; }
}

static void mn_dns_read(MnDnsProfile *s, unsigned datagrams)
{
    s->blocks++;
    s->datagrams += datagrams;
    s->batched += datagrams > 1;
    if (s->buffered) {
        int64_t now = qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL);
        if (now >= s->buffered_at) { mn_dns_time(s->usb_ms, now - s->buffered_at); }
        s->buffered = false;
    }
}

static void mn_dns_report(const MnDnsProfile *s, FILE *stream)
{
    const unsigned *a = s->resolver_ms, *b = s->usb_ms;
    fprintf(stream, "MORPH: NCM profile v1 queries=%u repeats=%u retired=%u unmatched=%u "
            "answers=%u empty=%u errors=%u truncated=%u resolver_ms=%u,%u,%u,%u,%u "
            "usb_ms=%u,%u,%u,%u,%u blocks=%u batched=%u datagrams=%u\n",
            s->queries, s->repeats, s->retired, s->unmatched,
            s->answers, s->empty, s->errors, s->truncated,
            a[0], a[1], a[2], a[3], a[4], b[0], b[1], b[2], b[3], b[4],
            s->blocks, s->batched, s->datagrams);
}
