/* SPDX-License-Identifier: GPL-2.0-or-later */
/* One guest per process. Only the window thread may touch the clipboard.
 * The QEMU thread exchanges bounded feature reports, never OS handles. */
typedef struct MorphClipChannel {
    SRWLOCK lock;
    bool attached, baseline;
    bool prompt_used; /* Once per viewer, even across device resets and declines. */
    ULONGLONG heartbeat, waiting_since, offer_since;
    MorphClipReport offer, pending;
    HWND owner; /* UI thread only */
    DWORD seen; /* UI thread only */
} MorphClipChannel;

static void mc_reset_locked(MorphClipChannel *c, bool enabled)
{
    uint32_t revision = enabled ? (c->offer.serial | MC_REV_MASK) + 1 : c->offer.serial + 1;
    SecureZeroMemory(&c->pending, sizeof(c->pending));
    c->offer = mc_report(enabled && c->attached ? MC_HELLO : MC_OFF, revision);
    c->heartbeat = 0;
    c->waiting_since = 0;
    c->offer_since = 0;
    c->baseline = true;
}

enum { MC_ABSENT, MC_DISABLED, MC_WAITING, MC_SHARING };
enum { MC_OFFER_MS = 1000 };

static unsigned mc_state(MorphClipChannel *c)
{
    AcquireSRWLockShared(&c->lock);
    unsigned state = !c->attached ? MC_ABSENT : c->offer.kind == MC_OFF ? MC_DISABLED :
                     c->offer.kind == MC_HELLO ? MC_WAITING : MC_SHARING;
    ReleaseSRWLockShared(&c->lock);
    return state;
}

static void mc_finish_offer_locked(MorphClipChannel *c)
{
    if ((c->offer.serial & MC_REV_MASK) == MC_REV_MASK - 1) {
        mc_reset_locked(c, false);
    } else {
        c->offer = mc_report(MC_ON, c->offer.serial + 1);
        c->offer_since = 0;
    }
}

static void mc_expire_locked(MorphClipChannel *c, ULONGLONG now)
{
    /* The USB and UI threads sample time before taking this lock. An older
     * sample must not underflow and expire a newer heartbeat or handshake. */
    if ((c->heartbeat && ((c->offer.serial & MC_REV_MASK) == MC_REV_MASK ||
                          (now > c->heartbeat && now - c->heartbeat > 3000))) ||
        (c->offer.kind == MC_HELLO && c->waiting_since && now > c->waiting_since &&
         now - c->waiting_since > 60000)) {
        mc_reset_locked(c, false);
    } else if (c->offer.kind == MC_TEXT && now > c->offer_since &&
               now - c->offer_since >= MC_OFFER_MS) {
        /* A polling but busy guest must not retain this offer or stall its own copies. */
        mc_finish_offer_locked(c);
    }
}

/* No blocking clipboard APIs or message sends from the emulator thread. */
static inline bool mc_transfer(MorphClipChannel *c, MorphClipReport *r, bool get, ULONGLONG now)
{
    bool accepted = false;
    AcquireSRWLockExclusive(&c->lock);
    mc_expire_locked(c, now);
    if (get) {
        if (c->heartbeat && now > c->heartbeat) { c->heartbeat = now; }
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
        } else if (r->kind == MC_BYE && c->heartbeat) {
            mc_reset_locked(c, false);
            accepted = true;
        } else if (c->offer.kind == MC_TEXT && r->kind == MC_ACK) {
            mc_finish_offer_locked(c);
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

typedef struct MorphClipTick {
    MorphClipChannel *channel;
    uint32_t revision;
} MorphClipTick;

static bool mc_focused(HWND hwnd)
{
    return GetFocus() == hwnd && GetForegroundWindow() == hwnd;
}

/* UI thread, after mc_tick. Busy local reads leave their sequence unconsumed.
 * Incoming guest text does not gate a paste going in the other direction. */
static bool mc_paste_pending(MorphClipChannel *c)
{
    AcquireSRWLockShared(&c->lock);
    bool active = c->attached && c->heartbeat && !c->baseline;
    bool offered = active && c->offer.kind == MC_TEXT;
    ReleaseSRWLockShared(&c->lock);
    if (!active || !c->owner || !mc_focused(c->owner)) { return false; }
    if (offered) { return true; }
    DWORD sequence = GetClipboardSequenceNumber();
    return sequence && sequence != c->seen;
}

static bool mc_tick_current(HWND hwnd, void *opaque)
{
    MorphClipTick *tick = opaque;
    MorphClipChannel *c = tick->channel;
    AcquireSRWLockShared(&c->lock);
    bool current = c->heartbeat && c->offer.serial == tick->revision && mc_focused(hwnd);
    ReleaseSRWLockShared(&c->lock);
    return current;
}

static void mc_tick(MorphClipChannel *c, HWND hwnd, ULONGLONG now)
{
    if (!mc_focused(hwnd)) { return; }
    c->owner = hwnd;
    AcquireSRWLockExclusive(&c->lock);
    mc_expire_locked(c, now);
    if (!c->heartbeat) {
        ReleaseSRWLockExclusive(&c->lock);
        return;
    }
    DWORD sequence = GetClipboardSequenceNumber(); /* Metadata only; never renders text. */
    if (c->baseline) {
        if (sequence && mc_focused(hwnd)) {
            c->seen = sequence;
            c->baseline = false;
        }
        ReleaseSRWLockExclusive(&c->lock);
        return;
    }
    if (c->offer.kind == MC_TEXT && sequence && sequence != c->seen) {
        /* Invalidate stale text even if the new copy still locks the clipboard. */
        mc_finish_offer_locked(c);
        if (!c->heartbeat) {
            ReleaseSRWLockExclusive(&c->lock);
            return;
        }
    }
    uint32_t revision = c->offer.serial;
    MorphClipReport incoming = c->pending;
    ReleaseSRWLockExclusive(&c->lock);

    /* Never let delayed rendering block the USB device or hold a QEMU lock. */
    DWORD seen = c->seen;
    MorphClipReport outgoing = mc_report(MC_TEXT, revision + 1);
    MorphClipTick tick = { c, revision };
    MorphClipResult result = mc_read(hwnd, &seen, &outgoing, mc_tick_current, &tick);
    bool changed = seen != c->seen;
    if (!changed && result != MC_BUSY && incoming.kind == MC_TEXT) {
        /* Authorize the write after opening. Don't hold the channel lock
         * across EmptyClipboard, which can notify the previous owner. */
        result = mc_write(hwnd, &c->seen, &incoming, mc_tick_current, &tick);
    }
    AcquireSRWLockExclusive(&c->lock);
    if (c->offer.serial == revision && result != MC_BUSY && mc_focused(hwnd) &&
        (!changed || GetClipboardSequenceNumber() == seen)) {
        if (changed) {
            /* Only consume a host copy once its decision can be published. */
            c->seen = seen;
            c->offer = result == MC_OK ? outgoing : mc_report(MC_ON, revision + 1);
            c->offer_since = result == MC_OK ? now : 0;
        }
        SecureZeroMemory(&c->pending, sizeof(c->pending));
    }
    ReleaseSRWLockExclusive(&c->lock);
    SecureZeroMemory(&incoming, sizeof(incoming));
    SecureZeroMemory(&outgoing, sizeof(outgoing));
}
