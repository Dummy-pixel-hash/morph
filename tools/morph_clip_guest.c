/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Run inside the Windows guest only. No installation, network or startup task. */
#include <windows.h>
#include <cfgmgr32.h>
#include <hidsdi.h>
#include <stdio.h>
#include <conio.h>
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

int main(void)
{
    HANDLE device = clipboard_device();
    if (device == INVALID_HANDLE_VALUE) {
        fputs("No MORPH clipboard device. Use --shared-clipboard on a native disk boot.\n", stderr);
        return 1;
    }
    if (MessageBoxW(NULL, L"Share new clipboard text with the host PC?\n\n"
                          L"Both sides can read and replace copied text. Avoid passwords.",
                    L"MORPH - Guest clipboard", MB_YESNO | MB_DEFBUTTON2 | MB_ICONWARNING) != IDYES) {
        CloseHandle(device);
        return 0;
    }
    HWND owner = CreateWindowExW(0, L"STATIC", L"MORPH Text", 0, 0, 0, 0, 0,
                                 HWND_MESSAGE, NULL, GetModuleHandleW(NULL), NULL);
    if (!owner) { CloseHandle(device); return 1; }
    SetConsoleTitleW(L"MORPH Clipboard");
    bool linked = false, asked = false;
    uint32_t request_revision = 0;
    DWORD seen = 0;
    unsigned failures = 0;
    uint32_t revision = 0;
    while (failures < 5) {
        MSG msg;
        while (PeekMessageW(&msg, NULL, 0, 0, PM_REMOVE)) { DispatchMessageW(&msg); }
        if (_kbhit() && _getch() == 27) { break; }
        MorphClipReport r = mc_report(MC_OFF, 0);
        bool ok = HidD_GetFeature(device, &r, sizeof(r)) && mc_valid(&r);
        if (ok) {
            revision = r.serial;
            if (r.kind == MC_OFF && !linked) {
                if (!asked) {
                    asked = true;
                    request_revision = revision;
                    MorphClipReport request = mc_report(MC_REQUEST, revision);
                    if (send_report(device, &request)) {
                        puts("Confirm sharing on your host PC.");
                    } else {
                        puts("Right-click the MORPH title bar and choose Share text both ways.");
                    }
                } else if (revision != request_revision) {
                    SecureZeroMemory(&r, sizeof(r));
                    break; /* declined or reset */
                }
            } else if (r.kind == MC_HELLO && !linked) {
                seen = GetClipboardSequenceNumber(); /* never send pre-existing text */
                MorphClipReport hello = mc_report(MC_HELLO, revision);
                linked = ok = send_report(device, &hello);
                if (linked) { puts("Clipboard on. Use Ctrl+C and Ctrl+V. Close this window to stop."); }
            } else if (linked && (r.kind == MC_ON || r.kind == MC_TEXT)) {
                ok = exchange_text(owner, device, &seen, &r);
            } else if (linked) {
                SecureZeroMemory(&r, sizeof(r));
                break;
            }
        }
        SecureZeroMemory(&r, sizeof(r));
        failures = ok ? 0 : failures + 1;
        Sleep(linked ? 125 : 500);
    }
    if (linked) {
        /* A guest copy may have advanced the host revision since GET. */
        MorphClipReport last = mc_report(MC_OFF, 0);
        if (HidD_GetFeature(device, &last, sizeof(last)) && mc_valid(&last)) {
            revision = last.serial;
        }
        SecureZeroMemory(&last, sizeof(last));
        MorphClipReport bye = mc_report(MC_BYE, revision);
        send_report(device, &bye);
    }
    DestroyWindow(owner);
    CloseHandle(device);
    puts("Clipboard disconnected.");
    return failures >= 5 ? 1 : 0;
}
