/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Run inside the Windows guest only. No installation, network or startup task. */
#include <windows.h>
#include <cfgmgr32.h>
#include <hidsdi.h>
#include <stdlib.h>
#include "morph_clipboard.h"

static HANDLE clipboard_device(void)
{
    GUID guid;
    ULONG count = 0;
    HidD_GetHidGuid(&guid);
    if (CM_Get_Device_Interface_List_SizeW(&count, &guid, NULL, CM_GET_DEVICE_INTERFACE_LIST_PRESENT) != CR_SUCCESS ||
        !count || count > 65536) { return INVALID_HANDLE_VALUE; }
    WCHAR *list = calloc(count + 2, sizeof(WCHAR));
    HANDLE found = INVALID_HANDLE_VALUE;
    if (list && CM_Get_Device_Interface_ListW(&guid, NULL, list, count,
            CM_GET_DEVICE_INTERFACE_LIST_PRESENT) == CR_SUCCESS) {
        for (WCHAR *path = list; *path; path += wcslen(path) + 1) {
            const WCHAR prefix[] = L"\\\\?\\hid#vid_0627&pid_4d43";
            if (_wcsnicmp(path, prefix, ARRAYSIZE(prefix) - 1)) { continue; }
            HANDLE device = CreateFileW(path, GENERIC_READ | GENERIC_WRITE,
                FILE_SHARE_READ | FILE_SHARE_WRITE, NULL, OPEN_EXISTING, 0, NULL);
            if (device == INVALID_HANDLE_VALUE) { continue; }
            HIDD_ATTRIBUTES info = { .Size = sizeof(info) };
            PHIDP_PREPARSED_DATA parsed = NULL;
            HIDP_CAPS caps;
            bool ok = HidD_GetAttributes(device, &info) && info.VendorID == MC_VID &&
                info.ProductID == MC_PID && HidD_GetPreparsedData(device, &parsed) &&
                HidP_GetCaps(parsed, &caps) == HIDP_STATUS_SUCCESS && caps.UsagePage == MC_PAGE &&
                caps.Usage == 1 && caps.FeatureReportByteLength == sizeof(MorphClipReport);
            if (parsed) { HidD_FreePreparsedData(parsed); }
            if (ok) { found = device; break; }
            CloseHandle(device);
        }
    }
    free(list);
    return found;
}

#include "morph_clip_exchange.inc"

enum GuestView {
    GUEST_FIND, GUEST_ASK, GUEST_WAIT, GUEST_CONFIRM, GUEST_ON,
    GUEST_NO_DEVICE, GUEST_HOST_CHANGED, GUEST_TIMED_OUT, GUEST_OTHER_SESSION,
    GUEST_ENDED, GUEST_LOST,
};
enum GuestAction { GUEST_IDLE, GUEST_REQUEST, GUEST_HELLO, GUEST_EXCHANGE };
enum { DISCOVERY_MS = 15000, CONSENT_MS = 60000, POLL_MS = 125, SLOW_POLL_MS = 500 };

typedef struct GuestLink {
    enum GuestView view;
    ULONGLONG deadline;
    bool requested, saw_off;
    uint32_t off_serial, session;
    unsigned failures;
} GuestLink;

static void guest_find(GuestLink *link, ULONGLONG now)
{
    /* Retry does not send another automatic request. The host also limits
     * prompts across different invocations of the helper. */
    *link = (GuestLink){ .view = GUEST_FIND, .deadline = now + DISCOVERY_MS,
                         .requested = link->requested };
}

static void guest_allow(GuestLink *link, ULONGLONG now)
{
    if (link->view == GUEST_ASK) {
        link->view = GUEST_WAIT;
        link->deadline = now + CONSENT_MS;
    }
}

static bool guest_expired(GuestLink *link, ULONGLONG now)
{
    if (now < link->deadline) { return false; }
    if (link->view == GUEST_FIND) { link->view = GUEST_NO_DEVICE; }
    else if (link->view == GUEST_WAIT) { link->view = GUEST_TIMED_OUT; }
    else { return false; }
    return true;
}

/* Only valid reports get here. No clipboard or device I/O in these decisions. */
static enum GuestAction guest_report(GuestLink *link, const MorphClipReport *r)
{
    if (link->view == GUEST_CONFIRM || link->view == GUEST_ON) {
        if (!mc_in_session(r, link->session)) {
            link->view = GUEST_ENDED;
            return GUEST_IDLE;
        }
        link->view = GUEST_ON;
        return GUEST_EXCHANGE;
    }
    if (link->view != GUEST_WAIT) { return GUEST_IDLE; }
    if (r->kind == MC_HELLO) { return GUEST_HELLO; }
    if (r->kind != MC_OFF) {
        link->view = (r->kind == MC_ON || r->kind == MC_TEXT) ? GUEST_OTHER_SESSION : GUEST_LOST;
        return GUEST_IDLE;
    }
    if (link->saw_off && r->serial != link->off_serial) {
        /* The wire cannot distinguish a decline from a reset or disarm. */
        link->view = GUEST_HOST_CHANGED;
    } else if (!link->saw_off) {
        link->saw_off = true;
        link->off_serial = r->serial;
        if (!link->requested) {
            link->requested = true;
            return GUEST_REQUEST;
        }
    }
    return GUEST_IDLE;
}

static void guest_poll_result(GuestLink *link, bool ok)
{
    if (ok) { link->failures = 0; }
    else if (++link->failures >= 5) { link->view = GUEST_LOST; }
}

typedef struct Guest {
    GuestLink link;
    HANDLE device;
    ULONGLONG next_poll;
    DWORD seen;
    bool polling;
} Guest;

static bool guest_has_session(enum GuestView view)
{
    return view == GUEST_CONFIRM || view == GUEST_ON;
}

static void guest_close_device(Guest *guest, bool goodbye)
{
    if (guest->device != INVALID_HANDLE_VALUE) {
        if (goodbye) { leave_session(guest->device, guest->link.session); }
        CloseHandle(guest->device);
        guest->device = INVALID_HANDLE_VALUE;
    }
}

static void guest_poll(HWND dialog, Guest *guest)
{
    GuestLink *link = &guest->link;
    ULONGLONG now = GetTickCount64();
    if (link->view != GUEST_FIND && link->view != GUEST_WAIT && !guest_has_session(link->view)) { return; }
    if (guest_expired(link, now) || now < guest->next_poll) { return; }
    guest->next_poll = now + (guest_has_session(link->view) ? POLL_MS : SLOW_POLL_MS);
    if (link->view == GUEST_FIND) {
        guest->device = clipboard_device();
        if (!guest_expired(link, GetTickCount64()) && guest->device != INVALID_HANDLE_VALUE) {
            link->view = GUEST_ASK;
        }
        return;
    }

    MorphClipReport r = mc_report(MC_OFF, 0);
    bool ok = HidD_GetFeature(guest->device, &r, sizeof(r)) && mc_valid(&r);
    if (ok && !guest_expired(link, GetTickCount64())) {
        switch (guest_report(link, &r)) {
        case GUEST_REQUEST: {
            /* Older viewers may reject this. Stay available for manual approval. */
            MorphClipReport request = mc_report(MC_REQUEST, r.serial);
            send_report(guest->device, &request);
            break;
        }
        case GUEST_HELLO: {
            guest->seen = GetClipboardSequenceNumber(); /* never send pre-existing text */
            MorphClipReport hello = mc_report(MC_HELLO, r.serial);
            ok = send_report(guest->device, &hello);
            if (ok) {
                link->session = r.serial;
                link->view = GUEST_CONFIRM;
                guest->next_poll = now + POLL_MS;
            }
            break;
        }
        case GUEST_EXCHANGE:
            ok = exchange_text(dialog, guest->device, &guest->seen, &r);
            break;
        case GUEST_IDLE:
            break;
        }
    }
    SecureZeroMemory(&r, sizeof(r));
    guest_poll_result(link, ok);
}

#define RECONNECT L"\n\nTo reconnect, choose Try again and allow sharing here. " \
                  L"Then right-click the host viewer's title bar and choose Share text both ways..."

static const WCHAR *const guest_status[] = {
    [GUEST_FIND] = L"Looking for the MORPH clipboard device. Windows can take a few seconds to find it.",
    [GUEST_ASK] = L"Allow this Windows guest to share new copied text with the host PC?\n\n"
                  L"Both sides can read and replace copied text. Only allow sharing if you trust both systems. "
                  L"Do not copy passwords or other secrets while sharing.",
    [GUEST_WAIT] = L"Approve sharing on the host PC within one minute.\n\n"
                   L"No prompt? Right-click the MORPH viewer's title bar on the host and choose "
                   L"Share text both ways..., then approve there.",
    [GUEST_CONFIRM] = L"Host approved. Connecting...",
    [GUEST_ON] = L"Text sharing is on. Use Ctrl+C and Ctrl+V in either direction. "
                 L"The host viewer must be focused to transfer text.\n\n"
                 L"Do not copy secrets. Stop sharing when you're done.",
    [GUEST_NO_DEVICE] = L"Windows couldn't find the MORPH clipboard device. Sharing is off.\n\n"
                        L"Check that clipboard sharing was enabled when this VM started, then choose Try again.",
    [GUEST_HOST_CHANGED] = L"The host declined or the connection changed. Sharing is off." RECONNECT,
    [GUEST_TIMED_OUT] = L"No host approval arrived in time. Sharing is off." RECONNECT,
    [GUEST_OTHER_SESSION] = L"The host already has a sharing session. Close the other helper, "
                            L"or turn sharing off in the host viewer, before choosing Try again.",
    [GUEST_ENDED] = L"This sharing session ended. Sharing is off." RECONNECT,
    [GUEST_LOST] = L"The clipboard device stopped responding. This helper is no longer sharing.\n\n"
                   L"Check that the VM is running, then choose Try again.",
};

static void guest_show(HWND dialog, enum GuestView view)
{
    HWND action = GetDlgItem(dialog, IDOK);
    bool retry = view >= GUEST_NO_DEVICE;
    SetDlgItemTextW(dialog, 100, guest_status[view]);
    SetDlgItemTextW(dialog, IDCANCEL, guest_has_session(view) ? L"&Stop sharing" :
                    view == GUEST_ASK || retry ? L"&Close" : L"&Cancel");
    if (view == GUEST_ASK || retry) {
        SetWindowTextW(action, retry ? L"Try &again" : L"&Allow sharing");
        ShowWindow(action, SW_SHOW);
    } else {
        if (GetFocus() == action) {
            SendMessageW(dialog, WM_NEXTDLGCTL, (WPARAM)GetDlgItem(dialog, IDCANCEL), TRUE);
        }
        ShowWindow(action, SW_HIDE);
    }
}

static HWND guest_control(HWND dialog, const WCHAR *type, const WCHAR *text, DWORD style,
                          int id, RECT box)
{
    if (!MapDialogRect(dialog, &box)) { return NULL; }
    HWND control = CreateWindowExW(0, type, text, WS_CHILD | style, box.left, box.top,
                                   box.right - box.left, box.bottom - box.top, dialog,
                                   (HMENU)(INT_PTR)id, GetModuleHandleW(NULL), NULL);
    if (control) { SendMessageW(control, WM_SETFONT, SendMessageW(dialog, WM_GETFONT, 0, 0), FALSE); }
    return control;
}

static INT_PTR CALLBACK guest_dialog(HWND dialog, UINT msg, WPARAM wp, LPARAM lp)
{
    enum { TIMER = 1 };
    Guest *guest = (Guest *)GetWindowLongPtrW(dialog, DWLP_USER);
    if (msg == WM_INITDIALOG) {
        guest = (Guest *)lp;
        SetWindowLongPtrW(dialog, DWLP_USER, (LONG_PTR)guest);
        if (!guest_control(dialog, L"STATIC", L"", WS_VISIBLE | SS_NOPREFIX, 100, (RECT){12, 12, 253, 83}) ||
            !guest_control(dialog, L"BUTTON", L"", WS_TABSTOP, IDOK, (RECT){97, 88, 171, 106}) ||
            !guest_control(dialog, L"BUTTON", L"", WS_VISIBLE | WS_TABSTOP | BS_DEFPUSHBUTTON,
                           IDCANCEL, (RECT){179, 88, 253, 106}) ||
            !SetTimer(dialog, TIMER, POLL_MS, NULL)) {
            EndDialog(dialog, -1);
            return TRUE;
        }
        SendMessageW(dialog, DM_SETDEFID, IDCANCEL, 0);
        guest_find(&guest->link, GetTickCount64());
        guest_show(dialog, guest->link.view);
        SetFocus(GetDlgItem(dialog, IDCANCEL)); /* Never default to consent. */
        return FALSE;
    }
    if (!guest) { return FALSE; }
    if (msg == WM_CLOSE || (msg == WM_COMMAND && LOWORD(wp) == IDCANCEL)) {
        EndDialog(dialog, 0);
        return TRUE;
    }
    if (msg == WM_COMMAND && LOWORD(wp) == IDOK) {
        ULONGLONG now = GetTickCount64();
        if (guest->link.view >= GUEST_NO_DEVICE) { guest_find(&guest->link, now); }
        else { guest_allow(&guest->link, now); }
        guest->next_poll = now;
        guest_show(dialog, guest->link.view);
        return TRUE;
    }
    if (msg == WM_TIMER && wp == TIMER && !guest->polling) {
        /* Delayed clipboard rendering can pump messages inside a poll. */
        guest->polling = true;
        enum GuestView before = guest->link.view;
        guest_poll(dialog, guest);
        guest->polling = false;
        enum GuestView after = guest->link.view;
        if (after != before) {
            if (after >= GUEST_NO_DEVICE) {
                guest_close_device(guest, after == GUEST_LOST && guest_has_session(before));
            }
            guest_show(dialog, after);
        }
        return TRUE;
    }
    return FALSE;
}

int main(void)
{
    /* Keep the console build usable from a shell; Explorer's private console
     * isn't needed for the dialog, which owns all status and controls. */
    DWORD console_process;
    if (GetConsoleProcessList(&console_process, 1) == 1) { FreeConsole(); }
    Guest guest = { .device = INVALID_HANDLE_VALUE };
    _Alignas(DWORD) static const struct {
        DLGTEMPLATE dlg;
        WORD menu, window_class;
        WCHAR title[19];
        WORD point_size;
        WCHAR font[9];
    } layout = {
        .dlg = { .style = WS_POPUP | WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX |
                          DS_CENTER | DS_MODALFRAME | DS_SETFONT,
                 .cx = 265, .cy = 118 },
        .title = L"MORPH Text Sharing", .point_size = 9, .font = L"Segoe UI",
    };
    INT_PTR result = DialogBoxIndirectParamW(GetModuleHandleW(NULL), &layout.dlg, NULL,
                                             guest_dialog, (LPARAM)&guest);
    guest_close_device(&guest, guest_has_session(guest.link.view));
    if (result == -1) {
        MessageBoxW(NULL, L"The text sharing window couldn't open. Sharing is off.",
                    L"MORPH Text Sharing", MB_OK | MB_ICONERROR);
    }
    return result == -1;
}
