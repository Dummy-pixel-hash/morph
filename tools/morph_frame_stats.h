/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef MORPH_FRAME_STATS_H
#define MORPH_FRAME_STATS_H
#include <windows.h>
#include <stdint.h>
#include <stdbool.h>
#include <stdio.h>
#include <inttypes.h>
typedef enum {
    MS_REQUEST, MS_RECEIVE, MS_CHANGE, MS_PRESENT, MS_DROP, MS_COALESCE,
    MS_REGIONS, MS_COMPARE, MS_COPY, MS_UPLOAD, MS_LOCK, MS_DEVICE_LOSS,
    MS_RECOVER, MS_MEM_MASTER, MS_MEM_SNAPSHOT, MS_GPU_ESTIMATE, MS_MIN_US,
    MS_OCC_US, MS_N
} MorphCounter;
typedef enum { MT_PREP, MT_INPUT, MT_PRESENT, MT_PACE, MT_INIT, MT_N } MorphTiming;
typedef struct MorphStats {
    bool enabled;
    int64_t frequency;
    volatile LONG64 counter[MS_N];
    volatile LONG64 hist[MT_N][8];
} MorphStats;
static inline void morph_stats_init(MorphStats *s, bool enabled)
{
    LARGE_INTEGER f;
    s->enabled = enabled && QueryPerformanceFrequency(&f) && f.QuadPart > 0;
    if (s->enabled) { s->frequency = f.QuadPart; }
}
static inline int64_t morph_tick(MorphStats *s)
{
    LARGE_INTEGER t;
    return s && s->enabled && QueryPerformanceCounter(&t) ? t.QuadPart : 0;
}
static inline uint64_t morph_us(MorphStats *s, int64_t start, int64_t end)
{
    if (!s || !s->frequency || !start || end < start) { return 0; }
    uint64_t d = (uint64_t)(end - start), f = (uint64_t)s->frequency;
    return (d / f) * UINT64_C(1000000) + ((d % f) * UINT64_C(1000000)) / f;
}
static inline void morph_add(MorphStats *s, MorphCounter k, uint64_t n)
{
    if (s && s->enabled) { InterlockedExchangeAdd64(&s->counter[k], (LONG64)n); }
}
static inline void morph_gauge(MorphStats *s, MorphCounter k, uint64_t n)
{
    if (s && s->enabled) { InterlockedExchange64(&s->counter[k], (LONG64)n); }
}
static inline void morph_time(MorphStats *s, MorphTiming k, int64_t a, int64_t b)
{
    if (!s || !s->enabled || !a || b < a) { return; }
    const uint32_t edges[] = {100,500,1000,4000,8333,16667,33333};
    uint64_t us = morph_us(s,a,b);
    unsigned i=0;
    while (i < 7 && us > edges[i]) { i++; }
    InterlockedIncrement64(&s->hist[k][i]);
}
/* Normal teardown or the process exit notifier. In the latter case the
 * presenter may still be finishing a frame: sample counters atomically. */
static inline void morph_stats_report(MorphStats *s)
{
    if (!s->enabled) { return; }
    static const char *const names[MS_N] = {"frames_requested","frames_received",
        "frames_changed","frames_presented","frames_dropped","frames_coalesced",
        "dirty_regions","bytes_compared","bytes_copied","bytes_uploaded","lock_contention",
        "device_losses","device_recoveries","mailbox_commit_bytes","snapshot_commit_bytes",
        "gpu_asset_bytes_estimate","minimized_us","occluded_us"};
    static const char *const hn[MT_N] = {"prepare_us","input_queue_us","present_submit_us",
        "present_interval_us","init_us"};
    char json[4096]; size_t n=0;
#define MORPH_APPEND(...) do { int z = snprintf(json+n,sizeof(json)-n,__VA_ARGS__); \
    if (z < 0 || (size_t)z >= sizeof(json)-n) { return; } n+=(size_t)z; } while(0)
    MORPH_APPEND("{\"morph_graphics\":1,\"scope\":\"host\",\"counters\":{");
    for (unsigned i=0;i<MS_N;i++) {
        MORPH_APPEND("%s\"%s\":%" PRIu64,i?",":"",names[i],(uint64_t)InterlockedCompareExchange64(&s->counter[i],0,0));
    }
    MORPH_APPEND("},\"bounds_us\":[100,500,1000,4000,8333,16667,33333],\"hist\":{");
    for (unsigned i=0;i<MT_N;i++) {
        MORPH_APPEND("%s\"%s\":[",i?",":"",hn[i]);
        for (unsigned j=0;j<8;j++) {
            MORPH_APPEND("%s%" PRIu64,j?",":"",(uint64_t)InterlockedCompareExchange64(&s->hist[i][j],0,0));
        }
        MORPH_APPEND("]");
    }
    MORPH_APPEND("}}\n"); fputs(json,stderr); fflush(stderr);
#undef MORPH_APPEND
}
#endif
