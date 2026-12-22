/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Standalone synthetic data only: no QEMU, window, firmware or VM. */
#include <assert.h>
#include <limits.h>
#include <stdio.h>
#include "morph_frame.h"

static DWORD WINAPI try_publish(void *opaque)
{
    uint8_t next[16] = { 0 };
    return morph_frame_publish(opaque, next, 2, 2, 8);
}

static void test_offscreen_paint(MorphFrame *frame)
{
    RECT client = { 0, 0, 6, 4 };
    HDC dc = CreateCompatibleDC(NULL);
    HBITMAP bitmap = CreateBitmap(6, 4, 1, 32, NULL);
    assert(dc && bitmap);
    HGDIOBJ original = SelectObject(dc, bitmap);
    assert(original);
    assert(FillRect(dc, &client, GetStockObject(WHITE_BRUSH)));
    morph_frame_draw(dc, &client, frame);
    assert(GetPixel(dc, 0, 0) == RGB(0, 0, 0));
    assert(GetPixel(dc, 5, 3) == RGB(0, 0, 0));
    assert(GetPixel(dc, 1, 0) == RGB(3, 2, 1));
    assert(GetPixel(dc, 4, 3) == RGB(15, 14, 13));
    assert(morph_frame_publish(frame, NULL, 0, 0, 0));
    morph_frame_draw(dc, &client, frame);
    assert(GetPixel(dc, 1, 0) == RGB(0, 0, 0));
    SelectObject(dc, original);
    DeleteObject(bitmap);
    DeleteDC(dc);
}

int main(void)
{
    MorphFrame frame = { 0 };
    uint8_t padded[] = { 1, 2, 3, 4, 5, 6, 7, 8, 99, 99, 99, 99,
                         9, 10, 11, 12, 13, 14, 15, 16 };
    uint8_t packed[16];
    for (int i = 0; i < 16; i++) {
        packed[i] = (uint8_t)(i + 1);
    }
    InitializeSRWLock(&frame.lock);
    assert(morph_frame_publish(&frame, padded, 2, 2, 12));
    assert(frame.width == 2 && frame.height == 2 && frame.capacity == 16);
    assert(memcmp(frame.pixels, packed, sizeof(packed)) == 0);
    padded[8] = 0;
    assert(!morph_frame_publish(&frame, padded, 2, 2, 12));
    assert(!morph_frame_publish(&frame, packed, 2, 2, 8));

    /* A busy paint operation must never block the producer. */
    AcquireSRWLockShared(&frame.lock);
    HANDLE writer = CreateThread(NULL, 0, try_publish, &frame, 0, NULL);
    DWORD result;
    assert(writer && WaitForSingleObject(writer, 3000) == WAIT_OBJECT_0);
    assert(GetExitCodeThread(writer, &result) && result == 0);
    CloseHandle(writer);
    assert(frame.pixels[8] == 9);
    ReleaseSRWLockShared(&frame.lock);
    padded[12] = 55;
    assert(morph_frame_publish(&frame, padded, 2, 2, 12));
    assert(frame.pixels[8] == 55);
    assert(!morph_frame_publish(&frame, padded, 2, 2, 12));

    test_offscreen_paint(&frame);
    /* A resize is a new presentation even when the bytes are identical. */
    assert(morph_frame_publish(&frame, packed, 1, 4, 4));
    assert(morph_frame_publish(&frame, packed, 4, 1, 16));
    assert(frame.width == 4 && frame.height == 1);
    assert(morph_frame_publish(&frame, NULL, 1, 1, 4));
    assert(!frame.width && !frame.height);
    assert(!morph_frame_publish(&frame, packed, -1, 2, 8));
    assert(!morph_frame_publish(&frame, packed, 2, 2, -8));
    assert(!morph_frame_publish(&frame, packed, 2, 2, 7));
    assert(!morph_frame_publish(&frame, packed, 2, 2, INT_MAX));
    assert(!morph_frame_publish(&frame, packed, INT_MAX, 1, 4));
    assert(!morph_frame_publish(&frame, packed, 1, INT_MAX, 4));
    assert(morph_frame_publish(&frame, padded, 1, 5, 4));
    assert(frame.capacity == 20);
    assert(morph_frame_publish(&frame, packed, 1, 1, 4));
    assert(frame.capacity == 20);
    morph_frame_destroy(&frame);

    RECT wide = morph_viewport(800, 600, 1920, 1080);
    RECT tall = morph_viewport(1920, 1080, 800, 600);
    RECT empty = morph_viewport(800, 600, 0, 0);
    assert(wide.left == 240 && wide.top == 0 && wide.right == 1680 && wide.bottom == 1080);
    assert(tall.left == 0 && tall.top == 75 && tall.right == 800 && tall.bottom == 525);
    assert(!empty.right && !empty.bottom);
    puts("PASS: ramfb stride, damage, busy reader, resize, invalid modes, viewport and offscreen paint");
    return 0;
}
