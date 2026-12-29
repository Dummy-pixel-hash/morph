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

static bool exchange_text(HWND owner, HANDLE device, DWORD *seen, const MorphClipReport *r)
{
    if (r->kind == MC_TEXT) {
        /* A racing local copy stays unread until the next poll. */
        if (mc_write(owner, seen, r, NULL, NULL) == MC_BUSY) { return true; }
        MorphClipReport ack = mc_report(MC_ACK, r->serial);
        return send_report(device, &ack);
    }
    MorphClipReport reply = mc_report(MC_TEXT, r->serial);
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
