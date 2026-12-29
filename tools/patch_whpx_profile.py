"""Add opt-in, bounded aggregate WHPX timing diagnostics to the pinned QEMU lab."""
import pathlib
import sys

path = pathlib.Path(sys.argv[1]) / "target/arm/whpx/whpx-all.c"
original = path.read_bytes()
if b'MORPH_WHPX_PROFILE' in original:
    raise RuntimeError('WHPX profile already applied')
newline = "\r\n" if b"\r\n" in original else "\n"
source = original.decode("utf-8").replace("\r\n", "\n")


def replace(old, new):
    global source
    if source.count(old) != 1:
        raise RuntimeError(f"Unexpected upstream source: {old[:100]}")
    source = source.replace(old, new, 1)


replace("int whpx_vcpu_run(CPUState *cpu)\n{", r"""
/* MORPH diagnostic variant only. Per-vCPU thread-local counters avoid locks
 * and per-exit logging. WHvRun duration includes actual guest execution;
 * it is not itself a measurement of hypervisor overhead. */
typedef struct MorphWhpxProfile {
    gint64 window_start;
    uint64_t calls, mmio, canceled, reset, other;
    uint64_t read[6], write[6];
    uint64_t region_run_ge_10ms[6], region_handle_ge_10ms[6];
    uint64_t mmio_run_hist[5], run_us, mmio_run_us, handle_us;
    uint64_t max_run_us, max_mmio_run_us, max_handle_us;
    uint64_t mmio_handle_us, max_mmio_handle_us, mmio_handle_hist[5];
    WHV_PROCESSOR_RUNTIME_COUNTERS baseline;
    bool have_baseline;
} MorphWhpxProfile;

static _Thread_local MorphWhpxProfile morph_profile;

/* Query the already loaded WHP API only at window boundaries, never for
 * each exit. Unavailable counters must not look like zero runtime. */
static bool morph_runtime(CPUState *cpu, WHV_PROCESSOR_RUNTIME_COUNTERS *out)
{
    HMODULE module = GetModuleHandleW(L"WinHvPlatform.dll");
    __typeof__(&WHvGetVirtualProcessorCounters) counters = module ?
        (__typeof__(&WHvGetVirtualProcessorCounters))GetProcAddress(
            module, "WHvGetVirtualProcessorCounters") : NULL;
    UINT32 written = 0;

    return counters && SUCCEEDED(counters(whpx_global.partition, cpu->cpu_index,
           WHvProcessorCounterSetRuntime, out, sizeof(*out), &written)) &&
           written == sizeof(*out);
}

static unsigned morph_mmio_region(uint64_t gpa)
{
    if (gpa >= 0x08000000 && gpa < 0x09000000) {
        return 0; /* GIC region */
    }
    if (gpa >= 0x09000000 && gpa < 0x10000000) {
        /* MORPH virt.c maps SP804 here; arm_timer.c declares a 4 KiB region. */
        return gpa >= 0x090d0000 && gpa < 0x090d1000 ? 5 : 1;
    }
    if (gpa >= 0x10000000 && gpa < 0x3f000000) {
        return 2; /* Low PCI MMIO */
    }
    if (gpa >= 0x3f000000 && gpa < 0x40000000) {
        return 3; /* Low PCI ECAM */
    }
    return 4; /* Other; no addresses or data logged */
}

static unsigned morph_duration_bucket(uint64_t us)
{
    return us < 100 ? 0 : us < 1000 ? 1 :
           us < 10000 ? 2 : us < 100000 ? 3 : 4;
}

static void morph_record_exit(CPUState *cpu,
                              WHV_RUN_VP_EXIT_CONTEXT *ctx,
                              gint64 started, gint64 returned)
{
    MorphWhpxProfile *p = &morph_profile;
    gint64 now = g_get_monotonic_time();
    uint64_t run = returned >= started ? returned - started : 0;
    uint64_t handle = now >= returned ? now - returned : 0;
    if (!p->window_start) {
        p->window_start = started;
    }
    p->calls++;
    p->run_us += run;
    p->handle_us += handle;
    p->max_run_us = MAX(p->max_run_us, run);
    p->max_handle_us = MAX(p->max_handle_us, handle);
    switch (ctx->ExitReason) {
    case WHvRunVpExitReasonGpaIntercept:
    case WHvRunVpExitReasonUnmappedGpa: {
        unsigned region = morph_mmio_region(ctx->MemoryAccess.Gpa);
        bool write = FIELD_EX32(ctx->MemoryAccess.Syndrome, DABORT_ISS, WNR);
        unsigned run_bucket = morph_duration_bucket(run);
        unsigned handle_bucket = morph_duration_bucket(handle);
        p->mmio++;
        p->mmio_run_us += run;
        p->max_mmio_run_us = MAX(p->max_mmio_run_us, run);
        p->mmio_run_hist[run_bucket]++;
        p->mmio_handle_us += handle;
        p->max_mmio_handle_us = MAX(p->max_mmio_handle_us, handle);
        p->mmio_handle_hist[handle_bucket]++;
        if (run_bucket >= 3) { /* 10 ms or more */
            p->region_run_ge_10ms[region]++;
        }
        if (handle_bucket >= 3) {
            p->region_handle_ge_10ms[region]++;
        }
        if (write) {
            p->write[region]++;
        } else {
            p->read[region]++;
        }
        break;
    }
    case WHvRunVpExitReasonCanceled:
        p->canceled++;
        break;
    case WHvRunVpExitReasonArm64Reset:
        p->reset++;
        break;
    default:
        p->other++;
        break;
    }
    if (now - p->window_start >= 5 * G_USEC_PER_SEC) {
        WHV_PROCESSOR_RUNTIME_COUNTERS end = { 0 };
        bool have_end = morph_runtime(cpu, &end);
        bool valid = p->have_baseline && have_end &&
                     end.TotalRuntime100ns >= p->baseline.TotalRuntime100ns &&
                     end.HypervisorRuntime100ns >= p->baseline.HypervisorRuntime100ns;
        uint64_t total = valid ? end.TotalRuntime100ns - p->baseline.TotalRuntime100ns : 0;
        uint64_t hv = valid ? end.HypervisorRuntime100ns - p->baseline.HypervisorRuntime100ns : 0;

        g_printerr(
            "MORPH_WHPX_PROFILE cpu=%d window_us=%" PRIi64
            " calls=%" PRIu64 " mmio=%" PRIu64 " canceled=%" PRIu64
            " reset=%" PRIu64 " other=%" PRIu64
            " run_us=%" PRIu64 " mmio_run_us=%" PRIu64
            " handle_us=%" PRIu64 " max_run_us=%" PRIu64
            " max_mmio_run_us=%" PRIu64 " max_handle_us=%" PRIu64
            " mmio_run_hist=%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64
            " read=%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64
            " write=%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64
            " mmio_handle_us=%" PRIu64 " max_mmio_handle_us=%" PRIu64
            " mmio_handle_hist=%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64
            " runtime_valid=%d vp_runtime_100ns=%" PRIu64 " hv_runtime_100ns=%" PRIu64
            " mmio_region_run_ge_10ms=%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64
            " mmio_region_handle_ge_10ms=%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 "\n",
            cpu->cpu_index, now - p->window_start,
            p->calls, p->mmio, p->canceled, p->reset, p->other,
            p->run_us, p->mmio_run_us, p->handle_us, p->max_run_us,
            p->max_mmio_run_us, p->max_handle_us,
            p->mmio_run_hist[0], p->mmio_run_hist[1], p->mmio_run_hist[2],
            p->mmio_run_hist[3], p->mmio_run_hist[4],
            p->read[0], p->read[1], p->read[2], p->read[3], p->read[4], p->read[5],
            p->write[0], p->write[1], p->write[2], p->write[3], p->write[4], p->write[5],
            p->mmio_handle_us, p->max_mmio_handle_us,
            p->mmio_handle_hist[0], p->mmio_handle_hist[1], p->mmio_handle_hist[2],
            p->mmio_handle_hist[3], p->mmio_handle_hist[4], valid, total, hv,
            p->region_run_ge_10ms[0], p->region_run_ge_10ms[1], p->region_run_ge_10ms[2],
            p->region_run_ge_10ms[3], p->region_run_ge_10ms[4], p->region_run_ge_10ms[5],
            p->region_handle_ge_10ms[0], p->region_handle_ge_10ms[1], p->region_handle_ge_10ms[2],
            p->region_handle_ge_10ms[3], p->region_handle_ge_10ms[4], p->region_handle_ge_10ms[5]);
        memset(p, 0, sizeof(*p));
        p->window_start = now;
        p->baseline = end;
        p->have_baseline = have_end;
    }
}

int whpx_vcpu_run(CPUState *cpu)
{""".lstrip())

replace("""        hr = whp_dispatch.WHvRunVirtualProcessor(
            whpx->partition, cpu->cpu_index,
            &vcpu->exit_ctx, sizeof(vcpu->exit_ctx));""",
"""        if (!morph_profile.window_start) {
            morph_profile.have_baseline = morph_runtime(cpu, &morph_profile.baseline);
        }
        gint64 morph_started = g_get_monotonic_time();
        hr = whp_dispatch.WHvRunVirtualProcessor(
            whpx->partition, cpu->cpu_index,
            &vcpu->exit_ctx, sizeof(vcpu->exit_ctx));
        gint64 morph_returned = g_get_monotonic_time();""")

replace("""            whpx_set_reg(cpu, WHvArm64RegisterPc, pc);
        }
    } while (!ret);""",
"""            whpx_set_reg(cpu, WHvArm64RegisterPc, pc);
        }
        morph_record_exit(cpu, &vcpu->exit_ctx, morph_started, morph_returned);
    } while (!ret);""")

path.write_bytes(source.replace("\n", newline).encode("utf-8"))
