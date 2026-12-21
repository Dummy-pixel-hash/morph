/* SPDX-License-Identifier: GPL-2.0-or-later */
/* MORPH: opt-in cold boot only. Run before registering any machine memory.
 * Both VPs are retained; a different partition would invalidate the check. */
#define MORPH_RX UINT64_C(0x40200000)
#define MORPH_RW (MORPH_RX + 4096)
#define MORPH_EXIT UINT64_C(0x09000000)
#define MORPH_SAMPLES 1024

static const uint32_t morph_program[] = { /* MORPH_MAILBOX_WORDS */ };
static bool morph_gate_enabled;

static uint64_t morph_now(void)
{
    uint64_t ticks;
#ifdef _MSC_VER
    __isb(15);
    ticks = _ReadStatusReg(0x5f02);
#else
    __asm__ volatile("isb\n\tmrs %0, cntvct_el0" : "=r"(ticks) :: "memory");
#endif
    return ticks;
}

typedef struct MorphRun {
    WHV_PARTITION_HANDLE partition;
    unsigned vp;
    WHV_RUN_VP_EXIT_CONTEXT ctx;
    HRESULT hr;
} MorphRun;

static DWORD WINAPI morph_worker(void *arg)
{
    MorphRun *run = arg;
    run->hr = whp_dispatch.WHvRunVirtualProcessor(run->partition, run->vp,
                                                &run->ctx, sizeof(run->ctx));
    return 0;
}

/* Same RX guest program as the Rust diagnostic. Only two shared words;
 * the guest publishes its timestamp before releasing the next turn. */
static bool morph_exchange(WHV_PARTITION_HANDLE p, unsigned vp, uint64_t *box,
                           int64_t *lo, int64_t *hi, ULONGLONG until)
{
    WHV_REGISTER_NAME regs[] = { WHvArm64RegisterPc, WHvArm64RegisterX4,
        WHvArm64RegisterX5, WHvArm64RegisterX9, WHvArm64RegisterX10,
        WHvArm64RegisterX11, WHvArm64RegisterX12, WHvArm64RegisterX13,
        WHvArm64RegisterX16 };
    WHV_REGISTER_VALUE val[ARRAY_SIZE(regs)] = {0};
    MorphRun run = { .partition = p, .vp = vp, .hr = E_FAIL };
    HANDLE thread;
    uint64_t limit = GetTickCount64() + 500;
    uint64_t esr;
    bool ok = true;

    val[0].Reg64 = MORPH_RX + 4;
    val[1].Reg64 = 1;
    val[2].Reg64 = MORPH_SAMPLES;
    if (FAILED(whp_dispatch.WHvSetVirtualProcessorRegisters(p, vp, regs,
                                          ARRAY_SIZE(regs), val))) {
        return false;
    }
    box[0] = box[1] = 0;
    thread = CreateThread(NULL, 0, morph_worker, &run, 0, NULL);
    if (!thread) {
        return false;
    }
    for (unsigned i = 0; i < MORPH_SAMPLES; ++i) {
        uint64_t before = morph_now(), guest, after;
        qatomic_set(&box[1], before);
        qatomic_store_release(&box[0], 2 * i + 1);
        while (qatomic_load_acquire(&box[0]) != 2 * i + 2) {
            ULONGLONG now = GetTickCount64();
            if (now >= limit || now >= until) {
                ok = false;
                goto join;
            }
        }
        guest = qatomic_read(&box[1]);
        after = morph_now();
        if (before > after || after > INT64_MAX || guest > INT64_MAX) {
            ok = false;
            goto join;
        }
        *lo = MAX(*lo, (int64_t)before - (int64_t)guest);
        *hi = MIN(*hi, (int64_t)after - (int64_t)guest);
    }
join:
    if (!ok || WaitForSingleObject(thread, 500) != WAIT_OBJECT_0) {
        ok = false;
        for (int i = 0; i < 10; ++i) {
            whp_dispatch.WHvCancelRunVirtualProcessor(p, vp, 0);
            if (WaitForSingleObject(thread, 50) == WAIT_OBJECT_0) {
                break;
            }
        }
        if (WaitForSingleObject(thread, 0) != WAIT_OBJECT_0) {
            /* Never release memory or a live worker's stack after timeout. */
            ExitProcess(1);
        }
    }
    CloseHandle(thread);
    esr = run.ctx.MemoryAccess.Syndrome;
    if (!ok || FAILED(run.hr) || *lo > *hi ||
        run.ctx.ExitReason != WHvRunVpExitReasonUnmappedGpa ||
        run.ctx.MemoryAccess.Header.Pc != MORPH_RX + sizeof(morph_program) - 4 ||
        run.ctx.MemoryAccess.Gpa != MORPH_EXIT ||
        ((esr >> 26) & 63) != 0x24 || !(esr & (1u << 24)) ||
        ((esr >> 22) & 3) != 2 || !(esr & 64) || ((esr >> 16) & 31) != 2 ||
        FAILED(whp_dispatch.WHvGetVirtualProcessorRegisters(p, vp, regs,
                                            ARRAY_SIZE(regs), val))) {
        return false;
    }
    return val[2].Reg64 == 0 && val[3].Reg64 == 0 &&
           val[7].Reg64 == MORPH_SAMPLES && val[8].Reg64 == box[1] &&
           box[0] == 2 * MORPH_SAMPLES;
}

static bool morph_measure(WHV_PARTITION_HANDLE p, unsigned vp, uint64_t *box,
                          int64_t *lo, int64_t *hi, ULONGLONG until)
{
    *lo = INT64_MIN;
    *hi = INT64_MAX;
    for (unsigned i = 0; i < 4; ++i) {
        if (GetTickCount64() >= until ||
            !morph_exchange(p, vp, box, lo, hi, until) ||
            *lo < -19200 || *hi > 19200) {
            error_report("MORPH: inconsistent or incomplete clock probe VP%u", vp);
            return false;
        }
        if (*lo > 0 || *hi < 0 || *hi - *lo <= 1) {
            break;
        }
    }
    return true;
}

static bool morph_timed_origin(WHV_PARTITION_HANDLE p, int64_t correction)
{
    WHV_REGISTER_NAME reg = WHvArm64RegisterCntvctEl0;
    WHV_REGISTER_VALUE value = {0};
    uint64_t target;
    bool ready = false;
    if (FAILED(whp_dispatch.WHvSuspendPartitionTime(p))) {
        return false;
    }
    target = morph_now() + 1920;
    if (target < 19200 || target > INT64_MAX - 19200) {
        goto resume;
    }
    value.Reg64 = (int64_t)target + correction;
    for (unsigned vp = 0; vp < 2; ++vp) {
        if (FAILED(whp_dispatch.WHvSetVirtualProcessorRegisters(p, vp, &reg, 1,
                                                                &value))) {
            goto resume;
        }
    }
    for (unsigned i = 0; i < 8192; ++i) {
        if (morph_now() >= target) {
            ready = true;
            break;
        }
    }
resume:
    return SUCCEEDED(whp_dispatch.WHvResumePartitionTime(p)) && ready;
}

static bool morph_gate(WHV_PARTITION_HANDLE p, uint64_t *box)
{
    ULONGLONG start = GetTickCount64(), until = start + 6000, end;
    int64_t correction = 0;
    int64_t last_vp0_lo = 0, last_vp0_hi = 0, paired_vp0_lo = 0;
    int64_t paired_vp0_hi = 0, last_vp1_lo = 0, last_vp1_hi = 0;
    unsigned attempts = 0, vp0_attempt = 0, vp1_attempt = 0, vp1_probes = 0;
    const char *result = NULL;
    bool accepted = false;

    for (unsigned attempt = 1; attempt <= 64 && GetTickCount64() < until; ++attempt) {
        int64_t lo, hi, other_lo, other_hi;

        attempts = attempt;
        if (correction < -19200 || correction > 19200 ||
            !morph_timed_origin(p, correction)) {
            result = "origin-failed";
            break;
        }
        if (!morph_measure(p, 0, box, &lo, &hi, until)) {
            result = "vp0-probe-failed";
            break;
        }
        vp0_attempt = attempt;
        last_vp0_lo = lo;
        last_vp0_hi = hi;
        if (lo <= 0 && hi >= 0 && hi - lo <= 1) {
            ++vp1_probes;
            if (!morph_measure(p, 1, box, &other_lo, &other_hi, until)) {
                result = "vp1-probe-failed";
                break;
            }
            vp1_attempt = attempt;
            paired_vp0_lo = lo;
            paired_vp0_hi = hi;
            last_vp1_lo = other_lo;
            last_vp1_hi = other_hi;
            if (other_lo <= 0 && other_hi >= 0 && other_hi - other_lo <= 1 &&
                GetTickCount64() < until) {
                accepted = true;
                result = "accepted";
                break;
            }
        }
        correction += (lo + hi) / 2;
    }

    /* Log only after the timing loop. An attempt number of zero means the
     * corresponding interval was not measured successfully. */
    end = GetTickCount64();
    if (!result) {
        result = attempts == 64 ? "attempt-limit" : "deadline";
        error_report("MORPH: no narrow clock interval on both VPs");
    }
    fprintf(stderr, "MORPH: clock calibration summary result=%s attempts=%u elapsed-ms=%" PRIu64
            " deadline-expired=%u vp0-attempt=%u vp0=[%" PRId64 ",%" PRId64
            "] vp1-probes=%u pair-attempt=%u pair-vp0=[%" PRId64 ",%" PRId64
            "] vp1=[%" PRId64 ",%" PRId64 "]\n",
            result, attempts, (uint64_t)(end - start), (unsigned)(end >= until),
            vp0_attempt, last_vp0_lo, last_vp0_hi, vp1_probes, vp1_attempt,
            paired_vp0_lo, paired_vp0_hi, last_vp1_lo, last_vp1_hi);
    if (accepted) {
        fprintf(stderr, "MORPH: dual clock bounds accepted attempt=%u\n", attempts);
    }
    return accepted;
}

/* Before whpx_memory_init: no firmware, machine RAM or device mappings exist.
 * Failed preflight must destroy the partition, never continue uncalibrated. */
static bool morph_prepare(WHV_PARTITION_HANDLE p)
{
    WHV_REGISTER_NAME regs[23] = { WHvArm64RegisterPc, WHvArm64RegisterPstate,
        WHvArm64RegisterSctlrEl1, WHvRegisterInternalActivityState };
    WHV_REGISTER_VALUE saved[2][ARRAY_SIZE(regs)] = {0};
    WHV_REGISTER_VALUE work[ARRAY_SIZE(regs)] = {0};
    WHV_REGISTER_NAME redist = WHvArm64RegisterGicrBaseGpa;
    WHV_CAPABILITY cap = {0};
    uint8_t *mem;
    bool ok = false;

    if (!whp_dispatch.WHvSuspendPartitionTime || !whp_dispatch.WHvResumePartitionTime ||
        FAILED(whp_dispatch.WHvGetCapability(WHvCapabilityCodeProcessorClockFrequency,
                                             &cap, sizeof(cap), NULL)) ||
        cap.ProcessorClockFrequency != 19200000) {
        error_report("MORPH: requires partition time APIs and 19.2 MHz clock");
        return false;
    }
    for (unsigned i = 0; i <= 18; ++i) {
        regs[4 + i] = WHvArm64RegisterX0 + i;
    }
    mem = VirtualAlloc(NULL, 8192, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
    if (!mem) {
        return false;
    }
    memcpy(mem, morph_program, sizeof(morph_program));
    for (unsigned vp = 0; vp < 2; ++vp) {
        WHV_REGISTER_VALUE redist_base = { .Reg64 = 0x080a0000 + vp * 0x20000 };
        if (FAILED(whp_dispatch.WHvCreateVirtualProcessor(p, vp, 0)) ||
            FAILED(whp_dispatch.WHvGetVirtualProcessorRegisters(p, vp, regs,
                                               ARRAY_SIZE(regs), saved[vp])) ||
            FAILED(whp_dispatch.WHvSetVirtualProcessorRegisters(p, vp, &redist,
                                                            1, &redist_base))) {
            error_report("MORPH: cannot prepare VP%u", vp);
            goto release;
        }
        work[0].Reg64 = MORPH_RX + 4;
        work[1].Reg64 = 0x3c5;
        work[2].Reg64 = saved[vp][2].Reg64 & ~UINT64_C(1);
        work[4].Reg64 = MORPH_RW;
        work[7].Reg64 = MORPH_EXIT;
        if (FAILED(whp_dispatch.WHvSetVirtualProcessorRegisters(p, vp, regs,
                                                 ARRAY_SIZE(regs), work))) {
            goto release;
        }
    }
    if (FAILED(whp_dispatch.WHvMapGpaRange(p, mem, MORPH_RX, 4096,
                     WHvMapGpaRangeFlagRead | WHvMapGpaRangeFlagExecute))) {
        goto release;
    }
    if (SUCCEEDED(whp_dispatch.WHvMapGpaRange(p, mem + 4096, MORPH_RW, 4096,
                     WHvMapGpaRangeFlagRead | WHvMapGpaRangeFlagWrite))) {
        ok = morph_gate(p, (uint64_t *)(mem + 4096));
        if (FAILED(whp_dispatch.WHvUnmapGpaRange(p, MORPH_RW, 4096))) {
            return false; /* Keep backing alive until failed process exits. */
        }
    }
    if (FAILED(whp_dispatch.WHvUnmapGpaRange(p, MORPH_RX, 4096))) {
        return false;
    }
    for (unsigned vp = 0; ok && vp < 2; ++vp) {
        ok = SUCCEEDED(whp_dispatch.WHvSetVirtualProcessorRegisters(p, vp, regs,
                                            ARRAY_SIZE(regs), saved[vp]));
    }
release:
    VirtualFree(mem, 0, MEM_RELEASE);
    return ok;
}
