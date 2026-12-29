/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Guest peer. An ACK only consumes an offer; no synthesized input. */
static bool mc_in_session(const MorphClipReport *r, uint32_t hello)
{
    return (r->kind == MC_ON || r->kind == MC_TEXT) &&
           !((r->serial ^ hello) & ~MC_REV_MASK);
}

static bool send_report(HANDLE device, MorphClipReport *r)
{
    bool ok = HidD_SetFeature(device, r, sizeof(*r));
    SecureZeroMemory(r, sizeof(*r));
    return ok;
}

typedef struct MorphClipOfferCheck {
    HANDLE device;
    uint32_t serial;
    MorphClipResult probe;
} MorphClipOfferCheck;

static bool mc_guest_current(HWND owner, void *opaque)
{
    (void)owner;
    MorphClipOfferCheck *check = opaque;
    MorphClipReport current = mc_report(MC_OFF, 0);
    if (!HidD_GetFeature(check->device, &current, sizeof(current)) || !mc_valid(&current)) {
        check->probe = MC_BUSY;
    } else if (current.kind != MC_TEXT || current.serial != check->serial) {
        check->probe = MC_IGNORE;
    }
    SecureZeroMemory(&current, sizeof(current));
    return check->probe == MC_OK;
}

static bool exchange_text(HWND owner, HANDLE device, DWORD *seen, const MorphClipReport *r)
{
    uint32_t serial = r->serial;
    if (r->kind == MC_TEXT) {
        /* Recheck after opening: the host may have replaced or revoked its offer. */
        MorphClipOfferCheck check = { device, serial, MC_OK };
        MorphClipResult result = mc_write(owner, seen, r, mc_guest_current, &check);
        if (result == MC_BUSY) { return check.probe != MC_BUSY; }
        MorphClipReport ack = mc_report(MC_ACK, serial);
        bool acked = send_report(device, &ack);
        if (acked && (result == MC_OK || GetClipboardSequenceNumber() == *seen)) { return true; }

        /* If a local copy won, send it promptly rather than waiting a full poll.
         * A rejected ACK can also mean the revision moved before it arrived. */
        MorphClipReport next = mc_report(MC_OFF, 0);
        bool moved = HidD_GetFeature(device, &next, sizeof(next)) && mc_valid(&next) &&
                     (next.kind != MC_TEXT || next.serial != serial);
        bool send_local = moved && result == MC_IGNORE && next.kind == MC_ON &&
                          mc_in_session(&next, serial);
        serial = next.serial;
        SecureZeroMemory(&next, sizeof(next));
        if (!send_local) { return acked || moved; }
    }
    MorphClipReport reply = mc_report(MC_TEXT, serial);
    DWORD version = *seen;
    MorphClipResult local = mc_read(owner, &version, &reply, NULL, NULL);
    bool ok = true;
    if (local == MC_OK) {
        ok = send_report(device, &reply);
        if (ok) { *seen = version; }
    } else if (local == MC_IGNORE) {
        *seen = version;
    }
    SecureZeroMemory(&reply, sizeof(reply));
    return ok;
}

/* Refresh the revision on close, but never borrow another session's serial. */
static void leave_session(HANDLE device, uint32_t session)
{
    MorphClipReport last = mc_report(MC_OFF, 0);
    if (HidD_GetFeature(device, &last, sizeof(last)) && mc_valid(&last) && mc_in_session(&last, session)) {
        MorphClipReport bye = mc_report(MC_BYE, last.serial);
        send_report(device, &bye);
    }
    SecureZeroMemory(&last, sizeof(last));
}
