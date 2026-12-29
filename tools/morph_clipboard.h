/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Shared by the Windows guest helper and the native viewer. No clipboard
 * data in QMP, paths, keyboard events or log records. Mark imports private. */
#ifndef MORPH_CLIPBOARD_H
#define MORPH_CLIPBOARD_H
#include <windows.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>

enum {
    MC_VID = 0x0627, MC_PID = 0x4d43, MC_PAGE = 0xff4d,
    MC_VERSION = 1, MC_ID = 1, MC_UNITS = 1000,
    MC_OFF = 0, MC_HELLO, MC_ON, MC_TEXT, MC_ACK, MC_BYE, MC_REQUEST,
};

/* Fixed-size HID feature report, little-endian on both ARM64 endpoints.
 * serial identifies the host session and its current revision. Older peers
 * can still treat it as opaque and echo it unchanged. */
#define MC_REV_MASK UINT32_C(0x000fffff)
typedef struct MorphClipReport {
    uint8_t id, version, kind, reserved;
    uint32_t serial, units;
    uint16_t text[MC_UNITS];
} MorphClipReport;
_Static_assert(sizeof(MorphClipReport) == 2012, "Unexpected clipboard report layout");

static inline MorphClipReport mc_report(unsigned kind, uint32_t serial)
{
    return (MorphClipReport){ .id = MC_ID, .version = MC_VERSION, .kind = kind, .serial = serial };
}

static inline bool mc_valid(const MorphClipReport *r)
{
    if (r->id != MC_ID || r->version != MC_VERSION || r->reserved || r->kind > MC_REQUEST ||
        r->units > MC_UNITS || (r->kind == MC_TEXT) != (r->units != 0)) {
        return false;
    }
    for (unsigned i = 0; i < r->units; i++) {
        uint16_t ch = r->text[i];
        if (ch < 32 && ch != '\r' && ch != '\n' && ch != '\t') { return false; }
        if (ch >= 0xd800 && ch < 0xe000) {
            if (ch >= 0xdc00 || ++i == r->units || r->text[i] < 0xdc00 || r->text[i] >= 0xe000) {
                return false;
            }
        }
    }
    return true;
}

static inline bool mc_text(MorphClipReport *r, const uint16_t *text, size_t bytes)
{
    size_t available = bytes / sizeof(*text);
    unsigned n = 0;
    if (!text) { return false; }
    while (n < available && n <= MC_UNITS && text[n]) { n++; }
    if (!n || n > MC_UNITS || n == available) { return false; }
    r->units = n;
    memcpy(r->text, text, n * sizeof(*text));
    return mc_valid(r);
}

/* Avoid file-list conversion, clipboard-manager exclusions, and sensitive
 * formats. An application may still put sensitive text on an unmarked clipboard. */
static inline bool mc_shareable(void)
{
    static const WCHAR *const exclusions[] = {
        L"ExcludeClipboardContentFromMonitorProcessing", L"Clipboard Viewer Ignore",
        L"CanIncludeInClipboardHistory", L"CanUploadToCloudClipboard",
    };
    if (IsClipboardFormatAvailable(CF_HDROP) || !IsClipboardFormatAvailable(CF_UNICODETEXT)) {
        return false;
    }
    for (unsigned i = 0; i < sizeof(exclusions) / sizeof(exclusions[0]); i++) {
        UINT fmt = RegisterClipboardFormatW(exclusions[i]);
        if (!fmt || IsClipboardFormatAvailable(fmt)) { return false; }
    }
    return true;
}

typedef enum MorphClipResult { MC_BUSY, MC_IGNORE, MC_OK } MorphClipResult;
typedef bool (*MorphClipPermit)(HWND owner, void *opaque);

/* Only inspect a new version. Retry on contention or interrupted access. */
static inline MorphClipResult mc_read(HWND owner, DWORD *seen, MorphClipReport *r,
                                     MorphClipPermit permit, void *opaque)
{
    DWORD sequence = GetClipboardSequenceNumber();
    if (!sequence || sequence == *seen) { return MC_IGNORE; }
    if (!OpenClipboard(owner)) { return MC_BUSY; }
    if (permit && !permit(owner, opaque)) {
        CloseClipboard();
        return MC_BUSY;
    }
    MorphClipResult result = MC_IGNORE;
    sequence = GetClipboardSequenceNumber();
    if (sequence && sequence != *seen && GetClipboardOwner() != owner && mc_shareable()) {
        HANDLE data = GetClipboardData(CF_UNICODETEXT);
        const uint16_t *text = data ? GlobalLock(data) : NULL;
        if (text) {
            if (mc_text(r, text, GlobalSize(data))) { result = MC_OK; }
            GlobalUnlock(data);
        }
    }
    sequence = GetClipboardSequenceNumber();
    CloseClipboard();
    if (!sequence) { return MC_BUSY; }
    *seen = sequence;
    return result;
}

/* MC_OK is committed, MC_IGNORE is a deliberate drop, MC_BUSY is retryable. */
static inline MorphClipResult mc_write(HWND owner, DWORD *seen, const MorphClipReport *r,
                                      MorphClipPermit permit, void *opaque)
{
    if (r->kind != MC_TEXT || !mc_valid(r)) { return MC_IGNORE; }
    DWORD sequence = GetClipboardSequenceNumber();
    if (!sequence || sequence != *seen) {
        return MC_IGNORE; /* Never overwrite a new local copy, even if it holds the lock. */
    }
    UINT exclude = RegisterClipboardFormatW(L"ExcludeClipboardContentFromMonitorProcessing");
    if (!exclude) { return MC_IGNORE; }
    SIZE_T bytes = (r->units + 1) * sizeof(uint16_t);
    HGLOBAL data = GlobalAlloc(GMEM_MOVEABLE | GMEM_ZEROINIT, bytes);
    HGLOBAL privacy = GlobalAlloc(GMEM_MOVEABLE | GMEM_ZEROINIT, sizeof(DWORD));
    MorphClipResult result = MC_BUSY;
    if (data && privacy && OpenClipboard(owner)) {
        if (GetClipboardSequenceNumber() != *seen) {
            result = MC_IGNORE;
        } else {
            void *dst = GlobalLock(data);
            if (dst) {
                memcpy(dst, r->text, bytes - sizeof(uint16_t));
                GlobalUnlock(data);
                if ((!permit || permit(owner, opaque)) && EmptyClipboard()) {
                    /* Do not empty the clipboard over and over on a publish failure. */
                    result = MC_IGNORE;
                    if (SetClipboardData(exclude, privacy)) {
                        privacy = NULL;
                        if (SetClipboardData(CF_UNICODETEXT, data)) {
                            data = NULL;
                            result = MC_OK;
                        }
                    }
                    *seen = GetClipboardSequenceNumber();
                }
            }
        }
        CloseClipboard();
    }
    if (data) {
        void *dst = GlobalLock(data);
        if (dst) { SecureZeroMemory(dst, bytes); GlobalUnlock(data); }
        GlobalFree(data);
    }
    if (privacy) { GlobalFree(privacy); }
    return result;
}
#endif
