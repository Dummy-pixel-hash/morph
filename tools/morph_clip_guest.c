/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Run inside the Windows guest only. No networking; startup is opt-in. */
#include <windows.h>
#include <cfgmgr32.h>
#include <hidsdi.h>
#include <stdlib.h>
#include <wchar.h>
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
#include "morph_clip_startup.inc"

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
    /* Another request requires another explicit Connect. */
    *link = (GuestLink){ .view = GUEST_FIND, .deadline = now + DISCOVERY_MS };
}

static bool guest_quiet_start(int argc, char **argv)
{
    return argc == 2 && !strcmp(argv[1], START_ARG);
}

static void guest_connect(GuestLink *link, ULONGLONG now)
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

static bool guest_discovered(GuestLink *link, ULONGLONG now, bool found)
{
    if (link->view != GUEST_FIND || guest_expired(link, now) || !found) { return false; }
    link->view = GUEST_ASK;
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
    bool polling, changing_startup, stop_pending, close_pending, listening;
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

static void guest_show(HWND dialog, enum GuestView view);

static void guest_listen(HWND dialog, Guest *guest, bool enable)
{
    /* Notifications only while sharing. Polling remains the fallback and heartbeat. */
    if (enable && !guest->listening) {
        guest->listening = !!AddClipboardFormatListener(dialog);
    } else if (!enable && guest->listening) {
        RemoveClipboardFormatListener(dialog);
        guest->listening = false;
    }
}

static void guest_stop(HWND dialog, Guest *guest, bool close)
{
    if (guest->polling) {
        guest->stop_pending = true;
        guest->close_pending |= close;
        return;
    }
    guest_listen(dialog, guest, false);
    guest_close_device(guest, guest_has_session(guest->link.view));
    guest->link = (GuestLink){ .view = GUEST_ENDED };
    if (close) { EndDialog(dialog, 0); }
    else { guest_show(dialog, guest->link.view); }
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
        guest_discovered(link, GetTickCount64(), guest->device != INVALID_HANDLE_VALUE);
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

#define RECONNECT L"\n\nTo reconnect, choose Try again, then Connect."

static const WCHAR *const guest_status[] = {
    [GUEST_FIND] = L"Looking for the MORPH clipboard device. Windows can take a few seconds to find it.",
    [GUEST_ASK] = L"Connect to share newly copied text with the host PC for this session only.\n\n"
                  L"Both systems can read and replace copied text. Connect only if you trust both. "
                  L"Do not copy passwords or other secrets while sharing.",
    [GUEST_WAIT] = L"Waiting for the host to connect.\n\n"
                   L"On an older viewer, approve the host prompt. If none appears, right-click "
                   L"the host viewer's title bar and choose Share text both ways...",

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

enum { ID_STARTUP = 101 };

static void guest_show_startup(HWND dialog, enum StartupState state)
{
    SetDlgItemTextW(dialog, ID_STARTUP, state == START_ON ? L"&Remove sign-in startup" :
                    state == START_OFF ? L"Start at &sign-in..." : L"Sign-in startup unavailable");
    EnableWindow(GetDlgItem(dialog, ID_STARTUP), state != START_BLOCKED);
}

static void guest_change_startup(HWND dialog)
{
    Startup s;
    enum StartupState state = startup_check(&s);
    if (state != START_BLOCKED && MessageBoxW(dialog, state == START_OFF ?
            L"Copy this helper to MorphTextGuest in your local app data and run it at every "
            L"Windows sign-in for this account?\n\n"
            L"It will wait briefly for the MORPH device. It will not share text until you "
            L"choose Connect each session. You can remove sign-in startup here at any time." :
            L"Remove startup for this Windows account? A copy will remain in "
            L"%LOCALAPPDATA%\\MorphTextGuest. To stop the current session, use Stop sharing.",
            L"MORPH Text Sharing", MB_YESNO | MB_ICONQUESTION | MB_DEFBUTTON2) == IDYES &&
            !startup_change(&s, state)) {
        MessageBoxW(dialog, L"Couldn't change sign-in startup. Check that your local app data "
                    L"is accessible and that MORPH's startup path and entry are not in use.",
                    L"MORPH Text Sharing", MB_OK | MB_ICONERROR);
    }
    guest_show_startup(dialog, startup_check(&s));
}

static void guest_show(HWND dialog, enum GuestView view)
{
    HWND action = GetDlgItem(dialog, IDOK);
    bool retry = view >= GUEST_NO_DEVICE;
    SetWindowTextW(dialog, view == GUEST_ON ? L"MORPH Text Sharing — On" : L"MORPH Text Sharing");
    SetDlgItemTextW(dialog, 100, guest_status[view]);
    SetDlgItemTextW(dialog, IDCANCEL, guest_has_session(view) ? L"&Stop sharing" :
                    view == GUEST_ASK || retry ? L"&Close" : L"&Cancel");
    if (view == GUEST_ASK || retry) {
        SetWindowTextW(action, retry ? L"Try &again" : L"&Connect");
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
        if (!guest_control(dialog, L"STATIC", L"", WS_VISIBLE | SS_NOPREFIX, 100, (RECT){12, 12, 269, 78}) ||
            !guest_control(dialog, L"BUTTON", L"", WS_VISIBLE | WS_TABSTOP,
                           ID_STARTUP, (RECT){12, 83, 117, 101}) ||
            !guest_control(dialog, L"BUTTON", L"", WS_TABSTOP, IDOK, (RECT){123, 83, 193, 101}) ||
            !guest_control(dialog, L"BUTTON", L"", WS_VISIBLE | WS_TABSTOP | BS_DEFPUSHBUTTON,
                           IDCANCEL, (RECT){199, 83, 269, 101}) ||
            !SetTimer(dialog, TIMER, POLL_MS, NULL)) {
            EndDialog(dialog, -1);
            return TRUE;
        }
        SendMessageW(dialog, DM_SETDEFID, IDCANCEL, 0);
        Startup s;
        guest_show_startup(dialog, startup_check(&s));
        guest_show(dialog, guest->link.view);
        SetFocus(GetDlgItem(dialog, IDCANCEL)); /* Never default to consent. */
        return FALSE;
    }
    if (!guest) { return FALSE; }
    if (msg == WM_CLOSE || (msg == WM_COMMAND && LOWORD(wp) == IDCANCEL)) {
        guest_stop(dialog, guest, msg == WM_CLOSE || !guest_has_session(guest->link.view));
        return TRUE;
    }
    if (msg == WM_COMMAND && wp == ID_STARTUP && !guest->changing_startup && !guest->polling) {
        enum GuestView before = guest->link.view;
        guest->changing_startup = true;
        guest_change_startup(dialog);
        guest->changing_startup = false;
        if (before != GUEST_ON && guest->link.view == GUEST_ON) { ShowWindow(dialog, SW_MINIMIZE); }
        return TRUE;
    }
    if (msg == WM_COMMAND && wp == IDOK && !guest->changing_startup) {
        ULONGLONG now = GetTickCount64();
        if (guest->link.view >= GUEST_NO_DEVICE) { guest_find(&guest->link, now); }
        else { guest_connect(&guest->link, now); }
        guest->next_poll = now;
        guest_show(dialog, guest->link.view);
        return TRUE;
    }
    bool copied = msg == WM_CLIPBOARDUPDATE && guest->listening && guest->link.view == GUEST_ON;
    if (((msg == WM_TIMER && wp == TIMER) || copied) && !guest->polling) {
        if (copied) {
            if (GetClipboardSequenceNumber() == guest->seen) { return TRUE; }
            guest->next_poll = 0; /* publish Ctrl+C without waiting for the next heartbeat */
        }
        /* Delayed clipboard rendering can pump messages inside a poll. */
        guest->polling = true;
        enum GuestView before = guest->link.view;
        guest_poll(dialog, guest);
        guest->polling = false;
        enum GuestView after = guest->link.view;
        if (guest->stop_pending) {
            guest->stop_pending = false;
            if (guest_has_session(before) && !guest_has_session(after)) {
                guest_close_device(guest, after == GUEST_LOST);
            }
            guest_stop(dialog, guest, guest->close_pending);
        } else if (after != before) {
            guest_listen(dialog, guest, after == GUEST_ON);
            if (after >= GUEST_NO_DEVICE) {
                guest_close_device(guest, after == GUEST_LOST && guest_has_session(before));
            }
            guest_show(dialog, after);
            if (after == GUEST_ON && !guest->changing_startup) { ShowWindow(dialog, SW_MINIMIZE); }
        }
        return TRUE;
    }
    return FALSE;
}

int main(int argc, char **argv)
{
    /* Keep the console build usable from a shell; Explorer's private console
     * isn't needed for the dialog, which owns all status and controls. */
    DWORD console_process;
    if (GetConsoleProcessList(&console_process, 1) == 1) { FreeConsole(); }
    Guest guest = { .device = INVALID_HANDLE_VALUE };
    guest_find(&guest.link, GetTickCount64());
    bool quiet = guest_quiet_start(argc, argv);
    if (quiet) {
        while (!guest_expired(&guest.link, GetTickCount64())) {
            guest.device = clipboard_device();
            if (guest_discovered(&guest.link, GetTickCount64(), guest.device != INVALID_HANDLE_VALUE)) { break; }
            guest_close_device(&guest, false);
            if (guest.link.view != GUEST_FIND) { break; }
            Sleep(SLOW_POLL_MS);
        }
        if (guest.link.view != GUEST_ASK) { return 0; }
    }
    _Alignas(DWORD) static const struct {
        DLGTEMPLATE dlg;
        WORD menu, window_class;
        WCHAR title[19];
        WORD point_size;
        WCHAR font[9];
    } layout = {
        .dlg = { .style = WS_POPUP | WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX |
                          DS_CENTER | DS_MODALFRAME | DS_SETFONT,
                 .cx = 281, .cy = 113 },
        .title = L"MORPH Text Sharing", .point_size = 9, .font = L"Segoe UI",
    };
    INT_PTR result = DialogBoxIndirectParamW(GetModuleHandleW(NULL), &layout.dlg, NULL,
                                             guest_dialog, (LPARAM)&guest);
    guest_close_device(&guest, guest_has_session(guest.link.view));
    if (result == -1 && !quiet) {
        MessageBoxW(NULL, L"The text sharing window couldn't open. Sharing is off.",
                    L"MORPH Text Sharing", MB_OK | MB_ICONERROR);
    }
    return result == -1;
}
