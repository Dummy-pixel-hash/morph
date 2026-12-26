/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Standalone synthetic data only: no QEMU, window, firmware or VM. */
#include <assert.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <windows.h>
/* Isolated fault injection: no memory pressure or global allocator changes. */
static int fail_commit;
static LPVOID fixture_alloc(LPVOID base,SIZE_T size,DWORD type,DWORD protect)
{
    if (fail_commit && type == MEM_COMMIT) { return NULL; }
    return VirtualAlloc(base,size,type,protect);
}
/* Count the explicit copies in the mailbox, without timing them. */
static size_t copy_calls, copy_bytes;
static void *fixture_copy(void *dst, const void *src, size_t bytes)
{
    ++copy_calls;
    copy_bytes += bytes;
    return memcpy(dst, src, bytes);
}
#define VirtualAlloc fixture_alloc
#define memcpy fixture_copy
#include "morph_frame.h"
#undef memcpy
#undef VirtualAlloc

static DWORD WINAPI try_publish(void *opaque)
{
    uint8_t next[16] = { 0 };
    return morph_frame_publish(opaque, next, 2, 2, 8);
}

static void test_offscreen_paint(MorphFrame *frame)
{
    RECT client = { 0, 0, 6, 4 };
    MorphSnapshot snapshot = {0};
    HDC dc = CreateCompatibleDC(NULL);
    HBITMAP bitmap = CreateBitmap(6, 4, 1, 32, NULL);
    assert(dc && bitmap);
    HGDIOBJ original = SelectObject(dc, bitmap);
    assert(original);
    assert(FillRect(dc, &client, GetStockObject(WHITE_BRUSH)));
    assert(morph_frame_take(frame,&snapshot)==MORPH_TAKEN);
    assert(morph_snapshot_draw(dc,&client,&snapshot));
    assert(GetPixel(dc, 0, 0) == RGB(0, 0, 0));
    assert(GetPixel(dc, 5, 3) == RGB(0, 0, 0));
    assert(GetPixel(dc, 1, 0) == RGB(3, 2, 1));
    assert(GetPixel(dc, 4, 3) == RGB(15, 14, 13));
    assert(morph_frame_publish(frame, NULL, 0, 0, 0));
    assert(morph_frame_take(frame,&snapshot)==MORPH_TAKEN);
    assert(morph_snapshot_draw(dc,&client,&snapshot));
    assert(GetPixel(dc, 1, 0) == RGB(0, 0, 0));
    SelectObject(dc, original);
    DeleteObject(bitmap);
    DeleteDC(dc);
    morph_snapshot_destroy(&snapshot);
}

/* Two intervening publications with disjoint bands must survive coalescing.
 * Check nominal traffic (not hardware counters) on a three-row local image. */
static void test_latest_snapshot(void)
{
    MorphFrame f={0}; MorphSnapshot s={0};
    MorphStats st={0}; morph_stats_init(&st,true); f.stats=&st;
    uint8_t px[12]={0};
    assert(morph_frame_publish_format(&f,px,1,3,4,MORPH_BGRX));
    uint64_t g=f.generation;
    assert(g && morph_frame_take(&f,&s)==MORPH_TAKEN);
    for(unsigned y=0;y<3;y++) { assert(morph_dirty(&s.damage,y)); }
    px[0]=12; assert(morph_frame_publish(&f,px,1,3,4));
    px[8]=34; assert(morph_frame_publish(&f,px,1,3,4));
    assert(morph_frame_take(&f,&s)==MORPH_TAKEN && s.sequence==3);
    assert(morph_dirty(&s.damage,0) && !morph_dirty(&s.damage,1) && morph_dirty(&s.damage,2));
    assert(s.pixels[0]==12 && s.pixels[8]==34 && s.generation==g);
    assert(morph_frame_take(&f,&s)==MORPH_UNCHANGED);
    if(st.enabled) {
        assert(st.counter[MS_COALESCE]==1 && st.counter[MS_COMPARE]==24);
        assert(st.counter[MS_COPY]==40 && st.counter[MS_REGIONS]==3);
        assert(st.counter[MS_MEM_MASTER]==12 && st.counter[MS_MEM_SNAPSHOT]==12);
    }
    assert(morph_frame_publish_format(&f,px,1,3,4,MORPH_BGRA));
    assert(f.generation!=g && morph_frame_take(&f,&s)==MORPH_TAKEN);
    for(unsigned y=0;y<3;y++) { assert(morph_dirty(&s.damage,y)); }
    assert(morph_frame_publish_format(&f,px,1,3,4,99));
    assert(morph_frame_take(&f,&s)==MORPH_TAKEN && !s.width && !s.height);
    assert(morph_frame_publish(&f,px,1,3,4));
    assert(morph_frame_take(&f,&s)==MORPH_TAKEN && s.pixels[8]==34);
    morph_snapshot_destroy(&s); morph_frame_destroy(&f);
}

/* Simulate scrolling one pane and updating a bottom status strip between
 * snapshots. Keep the padded source and packed snapshot strides distinct. */
static void test_snapshot_band_copies(void)
{
    enum { w = 1920, h = 1080, row = w * 4, stride = row + 16,
           scroll_top = 160, scroll_end = 880, step = 24, status_top = h - 4 };
    MorphFrame f = {0}; MorphSnapshot s = {0};
    uint8_t *src = malloc((size_t)h * stride);
    assert(src);
    memset(src, 0x1f, (size_t)h * stride);
    for (int y = 0; y < h; ++y) { memset(src + y * stride, y % 251, row); }
    assert(morph_frame_publish(&f, src, w, h, stride));
    copy_calls = copy_bytes = 0;
    assert(morph_frame_take(&f, &s) == MORPH_TAKEN);
    assert(copy_calls == 1 && copy_bytes == (size_t)h * row);

    memmove(src + scroll_top * stride, src + (scroll_top + step) * stride,
            (scroll_end - scroll_top - step) * stride);
    memset(src + (scroll_end - step) * stride, 0xff, step * stride);
    assert(morph_frame_publish(&f, src, w, h, stride));
    memset(src + status_top * stride, 0xff, (h - status_top) * stride);
    assert(morph_frame_publish(&f, src, w, h, stride));
    copy_calls = copy_bytes = 0;
    assert(morph_frame_take(&f, &s) == MORPH_TAKEN && s.sequence == 3);
    assert(copy_calls == 2);
    assert(copy_bytes == (size_t)(scroll_end - scroll_top + h - status_top) * row);
    for (int y = 0; y < h; ++y) {
        bool changed = (y >= scroll_top && y < scroll_end) || y >= status_top;
        assert(morph_dirty(&s.damage, y) == changed);
        assert(memcmp(s.pixels + y * row, src + y * stride, row) == 0);
    }
    morph_snapshot_destroy(&s); morph_frame_destroy(&f); free(src);
}

static void test_allocation_failure(void)
{
    uint8_t px[32]={0};
    MorphFrame f={0}; MorphSnapshot s={0};
    assert(morph_frame_publish(&f,px,2,2,8));
    fail_commit=1;
    assert(morph_frame_take(&f,&s)==MORPH_NO_MEMORY);
    assert(!s.sequence && morph_dirty(&f.damage,0) && morph_dirty(&f.damage,1));
    fail_commit=0;
    assert(morph_frame_take(&f,&s)==MORPH_TAKEN && s.width==2);
    fail_commit=1;
    assert(morph_frame_publish(&f,px,2,4,8)); /* master growth fails -> blank */
    assert(morph_frame_take(&f,&s)==MORPH_TAKEN && !s.width);
    fail_commit=0;
    assert(morph_frame_publish(&f,px,2,4,8));
    assert(morph_frame_take(&f,&s)==MORPH_TAKEN && s.height==4);
    morph_snapshot_destroy(&s); morph_frame_destroy(&f);
}

static void test_histogram(void)
{
    MorphStats st={0}; st.enabled=true; st.frequency=1000000;
    const int64_t samples[]={0,100,101,500,501,1000,4001,16668,33334};
    for(unsigned i=0;i<sizeof(samples)/sizeof(samples[0]);i++) {
        morph_time(&st,MT_INPUT,1,1+samples[i]);
    }
    const LONG64 wanted[]={2,2,2,0,1,0,1,1};
    for(unsigned i=0;i<8;i++) { assert(st.hist[MT_INPUT][i]==wanted[i]); }
    morph_time(&st,MT_INPUT,0,10); morph_time(&st,MT_INPUT,2,1);
    assert(st.hist[MT_INPUT][0]==2); /* non-monotonic/missing durations ignored */
}

int main(void)
{
    test_latest_snapshot(); test_snapshot_band_copies();
    test_allocation_failure(); test_histogram();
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
    puts("PASS: mailbox damage union, allocation recovery, generation, stride, QPC buckets, bounds and offscreen paint");
    return 0;
}
