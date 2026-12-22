/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Single producer, single Win32 paint thread. Never retain a guest pointer. */
#ifndef MORPH_FRAME_H
#define MORPH_FRAME_H

#include <windows.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>

#define MORPH_FRAME_WIDTH 3840
#define MORPH_FRAME_HEIGHT 2160
#define MORPH_FRAME_BYTES (MORPH_FRAME_WIDTH * MORPH_FRAME_HEIGHT * 4u)

typedef struct MorphFrame {
    SRWLOCK lock;
    int width;
    int height;
    uint8_t *pixels;
    size_t capacity;
} MorphFrame;

static void morph_frame_destroy(MorphFrame *frame)
{
    if (frame->pixels) {
        VirtualFree(frame->pixels, 0, MEM_RELEASE);
    }
}

/* Source and destination are little-endian XRGB/ARGB (B,G,R,unused).
 * The last source row need not have padding. A busy reader costs one tick,
 * never a wait on the emulation thread. False means no repaint is needed. */
static bool morph_frame_publish(MorphFrame *frame, const uint8_t *source,
                                int width, int height, int stride)
{
    bool changed, resize;
    size_t row, bytes;

    if (!TryAcquireSRWLockExclusive(&frame->lock)) {
        return false;
    }
    if (!source || width < 1 || width > MORPH_FRAME_WIDTH ||
        height < 1 || height > MORPH_FRAME_HEIGHT ||
        stride < width * 4 || stride > MORPH_FRAME_WIDTH * 4) {
        changed = frame->width != 0;
        frame->width = frame->height = 0;
        ReleaseSRWLockExclusive(&frame->lock);
        return changed;
    }

    row = (size_t)width * 4;
    bytes = row * height;
    if (bytes > frame->capacity) {
        /* Reserve once. Commit only the high-water mark for this session. */
        if (!frame->pixels) {
            frame->pixels = VirtualAlloc(NULL, MORPH_FRAME_BYTES,
                                         MEM_RESERVE, PAGE_READWRITE);
        }
        if (!frame->pixels || !VirtualAlloc(frame->pixels, bytes,
                                             MEM_COMMIT, PAGE_READWRITE)) {
            changed = frame->width != 0;
            frame->width = frame->height = 0;
            ReleaseSRWLockExclusive(&frame->lock);
            return changed;
        }
        frame->capacity = bytes;
    }
    resize = frame->width != width || frame->height != height;
    changed = resize;
    for (int y = 0; y < height; y++) {
        const uint8_t *src = source + (size_t)y * stride;
        uint8_t *dst = frame->pixels + (size_t)y * row;

        if (resize || memcmp(dst, src, row) != 0) {
            memcpy(dst, src, row);
            changed = true;
        }
    }
    frame->width = width;
    frame->height = height;
    ReleaseSRWLockExclusive(&frame->lock);
    return changed;
}

/* Keep the guest aspect ratio, including during live window resizing. */
static RECT morph_viewport(int width, int height, int client_w, int client_h)
{
    RECT r = { 0 };
    if (width <= 0 || height <= 0 || client_w <= 0 || client_h <= 0) {
        return r;
    }
    int w = client_w;
    int h = client_h;
    if ((int64_t)client_w * height > (int64_t)client_h * width) {
        w = (int)((int64_t)client_h * width / height);
    } else {
        h = (int)((int64_t)client_w * height / width);
    }
    r.left = (client_w - w) / 2;
    r.top = (client_h - h) / 2;
    r.right = r.left + w;
    r.bottom = r.top + h;
    return r;
}

/* Paint only the current clip, including letterbox bars. Never retain the
 * caller's DC or change its clip or scaling settings after returning. */
static void morph_frame_draw(HDC dc, const RECT *client, MorphFrame *frame)
{
    BITMAPINFO bitmap = { 0 };
    BITMAPINFOHEADER *header = &bitmap.bmiHeader;
    int saved = SaveDC(dc);

    if (!saved) {
        return;
    }
    AcquireSRWLockShared(&frame->lock);
    RECT dest = morph_viewport(frame->width, frame->height,
                               client->right, client->bottom);
    if (dest.right > dest.left && dest.bottom > dest.top) {
        header->biSize = sizeof(*header);
        header->biWidth = frame->width;
        header->biHeight = -frame->height; /* top-down DIB */
        header->biPlanes = 1;
        header->biBitCount = 32;
        header->biCompression = BI_RGB;
        SetStretchBltMode(dc, COLORONCOLOR);
        int lines = StretchDIBits(dc, dest.left, dest.top,
                                  dest.right - dest.left, dest.bottom - dest.top,
                                  0, 0, frame->width, frame->height, frame->pixels,
                                  &bitmap, DIB_RGB_COLORS, SRCCOPY);
        if (lines > 0) {
            ExcludeClipRect(dc, dest.left, dest.top, dest.right, dest.bottom);
        }
    }
    ReleaseSRWLockShared(&frame->lock);
    FillRect(dc, client, GetStockObject(BLACK_BRUSH));
    RestoreDC(dc, saved);
}

#endif
