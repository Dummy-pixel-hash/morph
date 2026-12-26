/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Single producer, single Win32 paint thread. Never retain a guest pointer. */
#ifndef MORPH_FRAME_H
#define MORPH_FRAME_H

#include <windows.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
#include "morph_frame_stats.h"

#define MORPH_FRAME_WIDTH 3840
#define MORPH_FRAME_HEIGHT 2160
#define MORPH_FRAME_BYTES (MORPH_FRAME_WIDTH * MORPH_FRAME_HEIGHT * 4u)

#define MORPH_DAMAGE_WORDS ((MORPH_FRAME_HEIGHT + 63) / 64)
#define MORPH_SOURCE_SPAN (64u * 1024u * 1024u)
typedef struct MorphDamage { uint64_t bits[MORPH_DAMAGE_WORDS]; } MorphDamage;
static inline bool morph_dirty(const MorphDamage *d, unsigned y)
{
    return !!(d->bits[y / 64] & (UINT64_C(1) << (y % 64)));
}
static inline void morph_mark(MorphDamage *d, unsigned y)
{
    d->bits[y / 64] |= UINT64_C(1) << (y % 64);
}

typedef struct MorphSnapshot {
    int width, height;
    uint8_t *pixels;
    size_t capacity;
    uint64_t generation, sequence;
    MorphDamage damage;
} MorphSnapshot;

typedef struct MorphFrame {
    SRWLOCK lock;
    MorphStats *stats;
    int width, height;
    uint8_t *pixels;
    size_t capacity;
    unsigned format;
    uint64_t generation, sequence;
    MorphDamage damage; /* union of all changed rows since last take */
} MorphFrame;

/* Reserve a maximum range once; commit only the high-water prefix. */
static inline bool morph_grow(uint8_t **pixels, size_t *capacity, size_t bytes)
{
    if (bytes > MORPH_FRAME_BYTES) {
        return false;
    }
    if (bytes <= *capacity) {
        return true;
    }
    if (!*pixels) {
        *pixels = VirtualAlloc(NULL, MORPH_FRAME_BYTES, MEM_RESERVE, PAGE_READWRITE);
    }
    if (!*pixels || !VirtualAlloc(*pixels, bytes, MEM_COMMIT, PAGE_READWRITE)) {
        return false;
    }
    *capacity = bytes;
    return true;
}

static inline void morph_frame_destroy(MorphFrame *f)
{
    if (f->pixels) { VirtualFree(f->pixels, 0, MEM_RELEASE); }
    memset(f, 0, sizeof(*f));
}

static inline void morph_snapshot_destroy(MorphSnapshot *s)
{
    if (s->pixels) { VirtualFree(s->pixels, 0, MEM_RELEASE); }
    memset(s, 0, sizeof(*s));
}

enum { MORPH_BGRX = 1, MORPH_BGRA = 2 };
/* Source borrowed for this call only. Stride is positive; the last row
 * requires no suffix padding. The caller guarantees the source is a valid,
 * CPU-readable pixman image for this callback. */
static bool morph_frame_publish_format(MorphFrame *f, const uint8_t *src,
                                       int w, int h, int stride, unsigned fmt)
{
    if (!TryAcquireSRWLockExclusive(&f->lock)) {
        morph_add(f->stats, MS_LOCK, 1); morph_add(f->stats, MS_DROP, 1); return false;
    }
    bool valid = src && (fmt == MORPH_BGRX || fmt == MORPH_BGRA) &&
                 w > 0 && w <= MORPH_FRAME_WIDTH && h > 0 && h <= MORPH_FRAME_HEIGHT &&
                 stride >= 4 * w && (uint64_t)(h - 1) * (unsigned)stride + 4u * w <= MORPH_SOURCE_SPAN &&
                 (unsigned)stride <= MORPH_SOURCE_SPAN;
    if (!valid || !morph_grow(&f->pixels, &f->capacity, valid ? (size_t)w * 4 * h : 0)) {
        bool changed = f->width != 0;
        if (changed) {
            f->width = f->height = 0;
            f->format = 0;
            ++f->generation; ++f->sequence;
            memset(&f->damage, 0, sizeof(f->damage));
        }
        ReleaseSRWLockExclusive(&f->lock);
        return changed;
    }
    bool mode = w != f->width || h != f->height || fmt != f->format;
    if (mode) {
        ++f->generation;
        memset(&f->damage, 0, sizeof(f->damage));
    }
    size_t row = (size_t)w * 4;
    bool changed = mode;
    size_t copied = 0, regions = 0;
    bool previous = false;
    for (int y = 0; y < h; ++y) {
        const uint8_t *p = src + (size_t)y * stride;
        uint8_t *dst = f->pixels + (size_t)y * row;
        if (mode || memcmp(dst, p, row) != 0) {
            memcpy(dst, p, row);
            morph_mark(&f->damage, y);
            copied += row; regions += !previous; previous = true;
            changed = true;
        } else { previous = false; }
    }
    morph_add(f->stats, MS_COMPARE, mode ? 0 : row * h);
    morph_add(f->stats, MS_COPY, copied);
    morph_add(f->stats, MS_REGIONS, regions);
    morph_gauge(f->stats, MS_MEM_MASTER, f->capacity);
    f->width = w; f->height = h; f->format = fmt;
    if (changed) { ++f->sequence; }
    ReleaseSRWLockExclusive(&f->lock);
    return changed;
}

static inline bool morph_frame_publish(MorphFrame *f, const uint8_t *src,
                                       int w, int h, int stride)
{
    return morph_frame_publish_format(f, src, w, h, stride, MORPH_BGRX);
}

typedef enum MorphTake { MORPH_UNCHANGED, MORPH_TAKEN, MORPH_NO_MEMORY } MorphTake;
/* One UI consumer. Acknowledges only after bytes are in a private snapshot.
 * A failed allocation leaves damage pending. Never issue graphics calls here. */
static MorphTake morph_frame_take(MorphFrame *f, MorphSnapshot *s)
{
    AcquireSRWLockExclusive(&f->lock);
    if (s->sequence == f->sequence && s->generation == f->generation) {
        ReleaseSRWLockExclusive(&f->lock);
        return MORPH_UNCHANGED;
    }
    size_t row = (size_t)f->width * 4;
    if (!morph_grow(&s->pixels, &s->capacity, row * f->height)) {
        ReleaseSRWLockExclusive(&f->lock);
        return MORPH_NO_MEMORY;
    }
    bool all = s->generation != f->generation;
    size_t copied = 0;
    morph_add(f->stats, MS_COALESCE, f->sequence - s->sequence - 1);
    memset(&s->damage, 0, sizeof(s->damage));
    /* Copy contiguous bands, not individual rows, under the mailbox lock.
     * The inner loop stops at the first clean row (or the frame end). */
    for (int y = 0; y < f->height; ++y) {
        if (!all && !morph_dirty(&f->damage, y)) {
            continue;
        }
        int first = y;
        do {
            morph_mark(&s->damage, y++);
        } while (y < f->height && (all || morph_dirty(&f->damage, y)));
        size_t offset = row * first, bytes = row * (y - first);
        memcpy(s->pixels + offset, f->pixels + offset, bytes);
        copied += bytes;
    }
    morph_add(f->stats, MS_COPY, copied);
    morph_gauge(f->stats, MS_MEM_SNAPSHOT, s->capacity);
    s->width = f->width; s->height = f->height;
    s->sequence = f->sequence; s->generation = f->generation;
    memset(&f->damage, 0, sizeof(f->damage));
    ReleaseSRWLockExclusive(&f->lock);
    return MORPH_TAKEN;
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
static bool morph_snapshot_draw(HDC dc, const RECT *client, const MorphSnapshot *frame)
{
    BITMAPINFO bitmap = { 0 };
    BITMAPINFOHEADER *header = &bitmap.bmiHeader;
    int saved = SaveDC(dc);
    bool painted = frame->width == 0;

    if (!saved) { return false; }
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
            painted = true;
            ExcludeClipRect(dc, dest.left, dest.top, dest.right, dest.bottom);
        }
    }
    bool bars = FillRect(dc, client, GetStockObject(BLACK_BRUSH)) != 0;
    return RestoreDC(dc, saved) && painted && bars;
}

#endif
