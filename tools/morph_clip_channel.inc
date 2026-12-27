/* SPDX-License-Identifier: GPL-2.0-or-later */
/* One guest per process. Only the window thread may touch the clipboard.
 * The QEMU thread exchanges bounded feature reports, never OS handles. */
typedef struct MorphClipChannel {
    SRWLOCK lock;
    bool attached, baseline;
    bool prompt_used; /* Once per viewer, even across device resets and declines. */
    ULONGLONG heartbeat, waiting_since;
    MorphClipReport offer, pending;
    DWORD seen; /* UI thread only */
} MorphClipChannel;

static void mc_reset_locked(MorphClipChannel *c, bool enabled)
{
    uint32_t revision = c->offer.serial + 1;
    SecureZeroMemory(&c->pending, sizeof(c->pending));
    c->offer = mc_report(enabled && c->attached ? MC_HELLO : MC_OFF, revision);
    c->heartbeat = 0;
    c->waiting_since = 0;
    c->baseline = true;
}

enum { MC_ABSENT, MC_DISABLED, MC_WAITING, MC_SHARING };

static unsigned mc_state(MorphClipChannel *c)
{
    AcquireSRWLockShared(&c->lock);
    unsigned state = !c->attached ? MC_ABSENT : c->offer.kind == MC_OFF ? MC_DISABLED :
                     c->offer.kind == MC_HELLO ? MC_WAITING : MC_SHARING;
    ReleaseSRWLockShared(&c->lock);
    return state;
}

static void mc_expire_locked(MorphClipChannel *c, ULONGLONG now)
{
    if ((c->heartbeat && now - c->heartbeat > 3000) ||
        (c->offer.kind == MC_HELLO && c->waiting_since && now - c->waiting_since > 60000)) {
        mc_reset_locked(c, false);
    }
}

/* No blocking clipboard APIs or message sends from the emulator thread. */
static inline bool mc_transfer(MorphClipChannel *c, MorphClipReport *r, bool get, ULONGLONG now)
{
    bool accepted = false;
    AcquireSRWLockExclusive(&c->lock);
    mc_expire_locked(c, now);
    if (get) {
        if (c->heartbeat) { c->heartbeat = now; }
        *r = c->offer;
        accepted = true;
    } else if (c->attached && mc_valid(r) && r->serial == c->offer.serial) {
        if (c->offer.kind == MC_OFF) {
            /* A helper request may ask the user, never enable sharing. Plain
             * HID enumeration and repeated guest requests must not prompt. */
            if (r->kind == MC_REQUEST && !c->prompt_used) {
                c->prompt_used = true;
                accepted = true;
            }
        } else if (r->kind == MC_HELLO && c->offer.kind == MC_HELLO) {
            c->offer = mc_report(MC_ON, r->serial + 1);
            c->heartbeat = now;
            accepted = true;
        } else if (r->kind == MC_BYE) {
            mc_reset_locked(c, false);
            accepted = true;
        } else if (c->offer.kind == MC_TEXT && r->kind == MC_ACK) {
            c->offer = mc_report(MC_ON, r->serial + 1);
            accepted = true;
        } else if (c->offer.kind == MC_ON && r->kind == MC_TEXT && !c->baseline) {
            /* Latest copy wins even while the viewer is in the background. */
            c->pending = *r;
            c->offer.serial++;
            accepted = true;
        }
    }
    ReleaseSRWLockExclusive(&c->lock);
    return accepted;
}

static void mc_tick(MorphClipChannel *c, HWND hwnd, ULONGLONG now)
{
    AcquireSRWLockExclusive(&c->lock);
    mc_expire_locked(c, now);
    if (!c->heartbeat) {
        ReleaseSRWLockExclusive(&c->lock);
        return;
    }
    if (c->baseline) {
        c->baseline = false;
        ReleaseSRWLockExclusive(&c->lock);
        c->seen = GetClipboardSequenceNumber();
        return;
    }
    uint32_t revision = c->offer.serial;
    MorphClipReport incoming = c->pending;
    ReleaseSRWLockExclusive(&c->lock);

    /* Never let delayed rendering block the USB device or hold a QEMU lock. */
    DWORD before = c->seen;
    MorphClipReport outgoing = mc_report(MC_TEXT, revision + 1);
    MorphClipResult result = mc_read(hwnd, &c->seen, &outgoing);
    bool changed = before != c->seen;
    if (!changed && result != MC_BUSY && incoming.kind == MC_TEXT && mc_state(c) == MC_SHARING) {
        result = mc_write(hwnd, &c->seen, &incoming);
    }
    AcquireSRWLockExclusive(&c->lock);
    if (c->offer.serial == revision && result != MC_BUSY) {
        if (changed) {
            /* A new host copy supersedes an undelivered guest write. */
            c->offer = result == MC_OK ? outgoing : mc_report(MC_ON, revision + 1);
        }
        SecureZeroMemory(&c->pending, sizeof(c->pending));
    } else if (changed && c->offer.serial != revision) {
        c->seen = before; /* include a racing host copy on the next tick */
    }
    ReleaseSRWLockExclusive(&c->lock);
    SecureZeroMemory(&incoming, sizeof(incoming));
    SecureZeroMemory(&outgoing, sizeof(outgoing));
}
