/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Guest peer. An ACK only consumes an offer; no synthesized input. */
static bool send_report(HANDLE device, MorphClipReport *r)
{
    bool ok = HidD_SetFeature(device, r, sizeof(*r));
    SecureZeroMemory(r, sizeof(*r));
    return ok;
}

static bool exchange_text(HWND owner, HANDLE device, DWORD *seen, const MorphClipReport *r)
{
    MorphClipReport reply = mc_report(MC_TEXT, r->serial);
    DWORD version = *seen;
    MorphClipResult local = mc_read(owner, &version, &reply);
    bool ok = true;
    if (r->kind == MC_TEXT && local != MC_BUSY) {
        /* If both users copied at once, don't overwrite a new local copy. */
        if (version != *seen || mc_write(owner, seen, r) != MC_BUSY) {
            reply = mc_report(MC_ACK, r->serial);
            ok = send_report(device, &reply);
        }
    } else if (local == MC_OK) {
        ok = send_report(device, &reply);
        if (ok) { *seen = version; }
    } else if (local == MC_IGNORE) {
        *seen = version;
    }
    SecureZeroMemory(&reply, sizeof(reply));
    return ok;
}
