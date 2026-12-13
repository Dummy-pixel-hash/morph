//! Isolated diagnostic for ARM64 WHP execution and synthetic MMIO.
//! Only executes internally generated instructions, never external guest code.
mod clocks;
pub(super) mod dual_clock;
use super::{
    GicParameters, Partition, WHvCreatePartition, WHvCreateVirtualProcessor,
    WHvSetPartitionProperty, WHvSetupPartition, check,
};
use std::{
    ffi::c_void,
    ptr,
    sync::mpsc,
    time::{Duration, Instant},
};

type Handle = *mut c_void;
const BASE: u64 = 0x40200000;
const MMIO: u64 = 0x09000000;
const SIZE: usize = 65536;
const X0: u32 = 0x20000;
const PC: u32 = 0x20022;
const PSTATE: u32 = 0x20023;
const ACTIVITY: u32 = 4;
#[repr(C, align(16))]
#[derive(Clone, Copy, Default)]
struct Value {
    low: u64,
    high: u64,
}
#[repr(C, align(16))]
struct ExitContext([u8; 272]);
#[repr(C)]
struct InterruptControl {
    target_partition: u64,
    control: u64,
    destination: u64,
    vector: u32,
    reserved: u32,
}
#[link(name = "WinHvPlatform")]
unsafe extern "system" {
    fn WHvRequestInterrupt(p: Handle, control: *const InterruptControl, size: u32) -> i32;
    fn WHvSuspendPartitionTime(p: Handle) -> i32;
    fn WHvSetVirtualProcessorState(
        p: Handle,
        vp: u32,
        kind: u32,
        buffer: *const c_void,
        size: u32,
    ) -> i32;
    fn WHvGetPartitionProperty(
        p: Handle,
        code: u32,
        buffer: *mut c_void,
        size: u32,
        written: *mut u32,
    ) -> i32;
    fn WHvAdviseGpaRange(
        p: Handle,
        ranges: *const u64,
        count: u32,
        advice: u32,
        buffer: *const c_void,
        size: u32,
    ) -> i32;
    fn WHvResumePartitionTime(p: Handle) -> i32;
    fn WHvMapGpaRange(p: Handle, address: *mut c_void, gpa: u64, size: u64, flags: u32) -> i32;
    fn WHvUnmapGpaRange(p: Handle, gpa: u64, size: u64) -> i32;
    fn WHvRunVirtualProcessor(p: Handle, vp: u32, context: *mut c_void, size: u32) -> i32;
    fn WHvCancelRunVirtualProcessor(p: Handle, vp: u32, flags: u32) -> i32;
    fn WHvGetVirtualProcessorCounters(
        p: Handle,
        vp: u32,
        counter_set: u32,
        buffer: *mut c_void,
        buffer_size: u32,
        bytes_written: *mut u32,
    ) -> i32;
    fn WHvGetVirtualProcessorState(
        p: Handle,
        vp: u32,
        state_type: u32,
        buffer: *mut c_void,
        buffer_size: u32,
        bytes_written: *mut u32,
    ) -> i32;
    fn WHvSetVirtualProcessorRegisters(
        p: Handle,
        vp: u32,
        names: *const u32,
        count: u32,
        values: *const Value,
    ) -> i32;
    fn WHvGetVirtualProcessorRegisters(
        p: Handle,
        vp: u32,
        names: *const u32,
        count: u32,
        values: *mut Value,
    ) -> i32;
}
#[link(name = "kernel32")]
unsafe extern "system" {
    fn VirtualAlloc(
        address: *mut c_void,
        size: usize,
        allocation: u32,
        protect: u32,
    ) -> *mut c_void;
    fn VirtualFree(address: *mut c_void, size: usize, free_type: u32) -> i32;
    fn CreateWaitableTimerExW(
        attributes: Handle,
        name: *const u16,
        flags: u32,
        access: u32,
    ) -> Handle;
    fn SetWaitableTimerEx(
        timer: Handle,
        due: *const i64,
        period: i32,
        callback: Handle,
        argument: Handle,
        context: Handle,
        tolerable_delay: u32,
    ) -> i32;
    fn WaitForSingleObject(handle: Handle, milliseconds: u32) -> u32;
    fn CloseHandle(handle: Handle) -> i32;
    fn GetCurrentProcess() -> Handle;
    fn GetCurrentThread() -> Handle;
    fn GetProcessAffinityMask(
        process: Handle,
        process_mask: *mut usize,
        system_mask: *mut usize,
    ) -> i32;
    fn SetThreadAffinityMask(thread: Handle, mask: usize) -> usize;
}
struct ThreadAffinity(usize);
impl Drop for ThreadAffinity {
    fn drop(&mut self) {
        unsafe {
            SetThreadAffinityMask(GetCurrentThread(), self.0);
        }
    }
}
fn pin_probe_thread(last: bool) -> Result<ThreadAffinity, String> {
    let mut allowed = 0usize;
    let mut system = 0usize;
    if unsafe { GetProcessAffinityMask(GetCurrentProcess(), &mut allowed, &mut system) } == 0
        || allowed == 0
    {
        return Err("Cannot query process affinity".into());
    }
    let cpu = if last {
        usize::BITS - 1 - allowed.leading_zeros()
    } else {
        allowed.trailing_zeros()
    };
    let previous = unsafe { SetThreadAffinityMask(GetCurrentThread(), 1usize << cpu) };
    if previous == 0 {
        return Err(format!(
            "Cannot pin diagnostic thread: {}",
            std::io::Error::last_os_error()
        ));
    }
    println!("Diagnostic calling thread pinned to logical CPU {cpu}, allowed mask={allowed:#x}");
    Ok(ThreadAffinity(previous))
}
struct Memory(Handle);
impl Drop for Memory {
    fn drop(&mut self) {
        unsafe {
            VirtualFree(self.0, 0, 0x8000);
        }
    }
}
fn set(p: Handle, names: &[u32], values: &[u64]) -> Result<(), String> {
    set_vp(p, 0, names, values)
}
fn set_vp(p: Handle, vp: u32, names: &[u32], values: &[u64]) -> Result<(), String> {
    assert_eq!(names.len(), values.len());
    let v: Vec<Value> = values.iter().map(|&low| Value { low, high: 0 }).collect();
    check(
        unsafe {
            WHvSetVirtualProcessorRegisters(p, vp, names.as_ptr(), names.len() as u32, v.as_ptr())
        },
        "set VP registers",
    )
}
fn get(p: Handle, names: &[u32]) -> Result<Vec<Value>, String> {
    get_vp(p, 0, names)
}
fn get_vp(p: Handle, vp: u32, names: &[u32]) -> Result<Vec<Value>, String> {
    let mut v = vec![Value::default(); names.len()];
    check(
        unsafe {
            WHvGetVirtualProcessorRegisters(
                p,
                vp,
                names.as_ptr(),
                names.len() as u32,
                v.as_mut_ptr(),
            )
        },
        "get VP registers",
    )?;
    Ok(v)
}
// Read-only diagnostic. ARM64 SDK 10.0.26100: the local interrupt-controller
// state has a 72-byte prefix followed by 32 four-byte banked IRQ records.
fn trace_timer(p: Handle, pc: u64, run_us: u128, reads: u64) {
    match get(p, &[0x5800e, 0x5800f, 0x58011, PSTATE, X0 + 13]) {
        Ok(v) => eprintln!(
            "TIMER read={reads} pc={pc:#x} run_us={run_us} ctl={:#x} cval={:#x} counter={:#x} remaining_ticks={} pstate={:#x} irqs={}",
            v[0].low,
            v[1].low,
            v[2].low,
            v[1].low.wrapping_sub(v[2].low) as i64,
            v[3].low,
            v[4].low
        ),
        Err(e) => eprintln!("Timer register snapshot unavailable: {e}"),
    }
    let buffer = Memory(unsafe { VirtualAlloc(ptr::null_mut(), 4096, 0x3000, 4) });
    if buffer.0.is_null() {
        eprintln!("GIC snapshot allocation failed");
        return;
    }
    let mut written = 0u32;
    let hr = unsafe { WHvGetVirtualProcessorState(p, 0, 0x80000000, buffer.0, 4096, &mut written) };
    if hr < 0 || !(200..=4096).contains(&written) {
        eprintln!("GIC snapshot unavailable: hr={hr:#x} bytes={written}");
        return;
    }
    let bytes = unsafe { std::slice::from_raw_parts(buffer.0.cast::<u8>(), written as usize) };
    if bytes[0] != 1 || bytes[1] != 3 {
        eprintln!(
            "Unrecognized GIC snapshot version={} GIC={}",
            bytes[0], bytes[1]
        );
        return;
    }
    let flags = bytes[72 + 27 * 4];
    eprintln!(
        "GIC PPI27 enabled={} edge={} asserted={} pending={} active={} direct={} group1={:#x} pmr={:#x}",
        flags & 1 != 0,
        flags & 2 != 0,
        flags & 4 != 0,
        flags & 8 != 0,
        flags & 16 != 0,
        flags & 32 != 0,
        word(bytes, 8),
        word(bytes, 32)
    );
}

// Synthetic guest only; called while the VP is stopped at an MMIO exit.
fn pend_diagnostic_ppi(p: Handle) -> Result<bool, String> {
    update_diagnostic_gic(p, true)
}

fn update_diagnostic_gic(p: Handle, pend: bool) -> Result<bool, String> {
    let buffer = Memory(unsafe { VirtualAlloc(ptr::null_mut(), 4096, 0x3000, 4) });
    if buffer.0.is_null() {
        return Err("GIC allocation failed".into());
    }
    let mut written = 0u32;
    check(
        unsafe { WHvGetVirtualProcessorState(p, 0, 0x80000000, buffer.0, 4096, &mut written) },
        "read local GIC state",
    )?;
    if !(200..=4096).contains(&written) {
        return Err("Unexpected GIC state size".into());
    }
    let bytes = unsafe { std::slice::from_raw_parts_mut(buffer.0.cast::<u8>(), written as usize) };
    if bytes[0] != 1 || bytes[1] != 3 {
        return Err("Unexpected GIC state version".into());
    }
    let flags = &mut bytes[72 + 27 * 4];
    if pend {
        if *flags & 1 == 0 || *flags & 0x1c != 0 {
            return Ok(false);
        }
        *flags |= 8;
    }
    check(
        unsafe { WHvSetVirtualProcessorState(p, 0, 0x80000000, buffer.0, written) },
        "update diagnostic GIC state",
    )?;
    Ok(true)
}

fn intercept_counters(p: Handle) -> Option<[u64; 28]> {
    let mut values = [0u64; 28];
    let mut written = 0u32;
    let hr = unsafe {
        WHvGetVirtualProcessorCounters(p, 0, 1, values.as_mut_ptr().cast(), 224, &mut written)
    };
    if hr >= 0 && written == 224 {
        Some(values)
    } else {
        None
    }
}

fn runtime_counters(p: Handle) -> Option<[u64; 2]> {
    let mut values = [0u64; 2];
    let mut written = 0u32;
    let hr = unsafe {
        WHvGetVirtualProcessorCounters(p, 0, 0, values.as_mut_ptr().cast(), 16, &mut written)
    };
    if hr >= 0 && written == 16 {
        Some(values)
    } else {
        None
    }
}

fn word(b: &[u8], offset: usize) -> u64 {
    u64::from_le_bytes(b[offset..offset + 8].try_into().unwrap())
}

fn host_counter() -> Result<u64, String> {
    #[cfg(target_arch = "aarch64")]
    {
        let value: u64;
        unsafe {
            std::arch::asm!("isb", "mrs {value}, cntvct_el0", value = out(reg) value, options(nostack, preserves_flags));
        }
        Ok(value)
    }
    #[cfg(not(target_arch = "aarch64"))]
    {
        Err("Host counter diagnostic requires native ARM64".into())
    }
}

pub fn run(batched: bool, irq: bool, mmu: bool, kick: bool, refresh: &str) -> Result<(), String> {
    let adaptive = matches!(
        refresh,
        "--deadline-wfi-adaptive" | "--deadline-timer-states"
    );
    let hires = adaptive || refresh == "--deadline-wfi-hires";
    let deadline_wfi = hires || refresh == "--deadline-wfi";
    let next_wait_us = std::sync::Arc::new(std::sync::atomic::AtomicU64::new(2000));
    let watchdog_wait_us = next_wait_us.clone();
    let cancel_generation = std::sync::Arc::new(std::sync::atomic::AtomicU64::new(0));
    let watchdog_generation = cancel_generation.clone();
    let bracket = matches!(
        refresh,
        "--bracket-default" | "--bracket-entry" | "--bracket-calibrate"
    );
    let calibrate = matches!(refresh, "--clock-calibrate" | "--bracket-calibrate");
    let at_entry = calibrate || matches!(refresh, "--clock-entry" | "--bracket-entry");
    let clock_probe = bracket || at_entry || matches!(refresh, "--clock-default" | "--clock-early");
    let counter_no_mmio = clock_probe
        || matches!(
            refresh,
            "--counter-no-mmio"
                | "--counter-init"
                | "--counter-init-offset"
                | "--counter-host-sample"
                | "--counter-host-origin"
                | "--counter-host-tuned"
        );
    let host_origin = matches!(
        refresh,
        "--counter-host-origin"
            | "--clock-early"
            | "--timer-host-origin"
            | "--counter-host-tuned"
            | "--timer-host-ahead-1ms"
            | "--timer-host-behind-1ms"
            | "--timer-host-behind-1s"
    );
    let sample_host = host_origin || refresh == "--counter-host-sample";
    let counter_probe = counter_no_mmio
        || matches!(
            refresh,
            "--counter-continuity"
                | "--counter-continuity-kick"
                | "--counter-reference-time"
                | "--counter-affinity-first"
                | "--counter-affinity-last"
        );
    let _affinity = if matches!(
        refresh,
        "--counter-affinity-first" | "--counter-affinity-last"
    ) {
        Some(pin_probe_thread(refresh == "--counter-affinity-last")?)
    } else {
        None
    };
    let kick = kick || deadline_wfi || refresh == "--counter-continuity-kick";
    let ram = Memory(unsafe { VirtualAlloc(ptr::null_mut(), SIZE, 0x3000, 4) });
    if ram.0.is_null() {
        return Err("Guest allocation failed".into());
    }
    // Optional disposable device page, owned by this probe only.
    let device_page = if matches!(
        refresh,
        "--mapped-fault" | "--mapped-read" | "--mapped-write"
    ) {
        let page = Memory(unsafe { VirtualAlloc(ptr::null_mut(), 4096, 0x3000, 4) });
        if page.0.is_null() {
            return Err("Synthetic device page allocation failed".into());
        }
        unsafe {
            page.0.cast::<u32>().add(0x18 / 4).write(0x90);
            page.0.cast::<u32>().add(0x30 / 4).write(0xf01);
        }
        Some(page)
    } else {
        None
    };
    let retry_page = if refresh == "--retry-mmio" {
        let page = Memory(unsafe { VirtualAlloc(ptr::null_mut(), 4096, 0x3000, 4) });
        if page.0.is_null() {
            return Err("Retry page allocation failed".into());
        }
        unsafe {
            page.0.cast::<u32>().add(0x18 / 4).write(0x90);
            page.0.cast::<u32>().add(0x30 / 4).write(0xf01);
        }
        Some(page)
    } else {
        None
    };
    // Partition drops before all mapped memory allocations.
    let mut p = Partition(ptr::null_mut());
    check(unsafe { WHvCreatePartition(&mut p.0) }, "create partition")?;
    let count = 1u32;
    let mut gic = GicParameters {
        mode: 1,
        reserved: 0,
        distributor: 0x08000000,
        its_translator: 0x08080000,
        reserved2: 0,
        lpi_bits: 0,
        timer_ppi: if matches!(
            refresh,
            "--alternate-ppi"
                | "--physical-timer"
                | "--deadline-pended-ppi"
                | "--deadline-wfi"
                | "--deadline-wfi-hires"
                | "--deadline-wfi-adaptive"
                | "--deadline-timer-states"
        ) {
            30
        } else {
            27
        },
        pmu_ppi: 23,
        reserved3: [0; 6],
    };
    check(
        unsafe { WHvSetPartitionProperty(p.0, 0x1fff, (&count as *const u32).cast(), 4) },
        "set processor count",
    )?;
    if refresh == "--no-gic" {
        // Documented None mode, with all unused union fields zeroed.
        gic = unsafe { std::mem::zeroed() };
    }
    check(
        unsafe { WHvSetPartitionProperty(p.0, 0x1012, (&gic as *const GicParameters).cast(), 64) },
        "set GIC",
    )?;
    if refresh == "--gpa-fault-exit" {
        let mut supported = 0u64;
        let mut written = 0u32;
        check(
            unsafe {
                super::WHvGetCapability(2, (&mut supported as *mut u64).cast(), 8, &mut written)
            },
            "query extended VM exits",
        )?;
        println!("Extended VM exit capabilities: {supported:#018x}");
        let requested = 1u64 << 14;
        if written != 8 || supported & requested == 0 {
            return Err("GpaAccessFaultExit is not advertised by this host".into());
        }
        check(
            unsafe { WHvSetPartitionProperty(p.0, 1, (&requested as *const u64).cast(), 8) },
            "enable GPA access fault exits",
        )?;
    }
    if refresh == "--explicit-clock" {
        let mut frequency = 0u64;
        let mut written = 0u32;
        check(
            unsafe {
                super::WHvGetCapability(
                    0x1004,
                    (&mut frequency as *mut u64).cast(),
                    8,
                    &mut written,
                )
            },
            "query host clock frequency",
        )?;
        if written != 8 || frequency == 0 {
            return Err("Invalid host clock frequency".into());
        }
        check(
            unsafe { WHvSetPartitionProperty(p.0, 0x1007, (&frequency as *const u64).cast(), 8) },
            "explicit partition clock frequency",
        )?;
    }
    if refresh == "--counter-reference-time" {
        let reference_time = 0u64;
        check(
            unsafe {
                WHvSetPartitionProperty(p.0, 0x100b, (&reference_time as *const u64).cast(), 8)
            },
            "explicit partition reference time",
        )?;
        println!("Explicit zero ReferenceTime accepted before setup");
    }
    check(unsafe { WHvSetupPartition(p.0) }, "setup partition")?;
    check(unsafe { WHvCreateVirtualProcessor(p.0, 0, 0) }, "create VP")?;
    // x0=synthetic device address, x3=loop count. Read two registers,
    // accumulate iterations, then write a completion marker to the device.
    let code: [u32; 7] = [
        0xb9401804, 0xb9403005, 0x910006f7, 0xf1000463, 0x54ffff81, 0xb9000001, 0x14000000,
    ];
    let external = matches!(
        refresh,
        "--external-irq"
            | "--external-with-timer"
            | "--external-timer-masked"
            | "--external-ppi"
            | "--software-ppi"
    );
    let irq_code = if bracket {
        include_bytes!("native_counter_bracket.bin")
    } else if counter_no_mmio {
        include_bytes!("native_counter_no_mmio.bin")
    } else if counter_probe {
        include_bytes!("native_counter_continuity.bin")
    } else if matches!(refresh, "--deadline-timer-states" | "--native-timer-states") {
        include_bytes!("native_timer_states.bin")
    } else if deadline_wfi || refresh == "--native-wfi" {
        include_bytes!("native_wfi_irq.bin")
    } else if refresh == "--delayed-first-irq" {
        include_bytes!("native_delayed_first_irq.bin")
    } else if refresh == "--one-then-poll" {
        include_bytes!("native_one_then_poll.bin")
    } else if refresh == "--physical-timer" {
        include_bytes!("native_physical_timer.bin")
    } else if refresh == "--alternate-ppi" {
        include_bytes!("native_alternate_ppi.bin")
    } else if matches!(refresh, "--mapped-write" | "--unmapped-write") {
        include_bytes!("native_write_irq.bin")
    } else if refresh == "--sample-ctl" {
        include_bytes!("native_sample_ctl.bin")
    } else if refresh == "--retry-mmio" {
        include_bytes!("native_retry_mmio.bin")
    } else if refresh == "--edge-timer" {
        include_bytes!("native_edge_timer.bin")
    } else if refresh == "--split-eoi" {
        include_bytes!("native_split_eoi.bin")
    } else if refresh == "--software-ppi" {
        include_bytes!("native_software_ppi.bin")
    } else if matches!(refresh, "--external-ppi" | "--host-pended-ppi") {
        include_bytes!("native_external_ppi.bin")
    } else if refresh == "--external-with-timer" {
        include_bytes!("native_external_with_timer.bin")
    } else if refresh == "--external-timer-masked" {
        include_bytes!("native_external_timer_masked.bin")
    } else if external {
        include_bytes!("native_external_irq.bin")
    } else {
        include_bytes!("native_irq.bin")
    };
    let code_size = if irq { irq_code.len() } else { code.len() * 4 };
    unsafe {
        let source = if irq {
            irq_code.as_ptr()
        } else {
            code.as_ptr().cast::<u8>()
        };
        ptr::copy_nonoverlapping(source, ram.0.cast(), code_size);
    }
    if mmu {
        // Stage-1 identity mapping: device below 1 GiB, cacheable RAM above it.
        // Stage-2 mappings remain restricted to the diagnostic guest allocation.
        let table = unsafe { ram.0.cast::<u8>().add(0x4000).cast::<u64>() };
        let device = 1u64 | (1 << 10) | (1 << 53) | (1 << 54);
        let normal = 0x40000000u64 | 1 | (1 << 2) | (1 << 7) | (3 << 8) | (1 << 10);
        unsafe {
            table.write(device);
            table.add(1).write(normal);
        }
    }
    check(
        unsafe { WHvMapGpaRange(p.0, ram.0, BASE, SIZE as u64, 5) },
        "map read/execute guest code",
    )?;
    if let Some(page) = &device_page {
        // Execute-only requests a permission fault on data access; read-only
        // permits constant register loads but still traps serial writes.
        // These flags are experiments, not general device mappings.
        let flags = if refresh == "--mapped-fault" { 4 } else { 1 };
        check(
            unsafe { WHvMapGpaRange(p.0, page.0, MMIO, 4096, flags) },
            "map synthetic device page",
        )?;
    }
    if refresh == "--gpa-fault-exit" {
        let range = [BASE, SIZE as u64];
        let advice = [0u32, 2u32]; // Populate executable guest memory.
        check(
            unsafe { WHvAdviseGpaRange(p.0, range.as_ptr(), 1, 0, advice.as_ptr().cast(), 8) },
            "populate executable guest range",
        )?;
    }
    if refresh == "--clock-properties" {
        for (code, name) in [
            (0x1007, "ProcessorClockFrequency"),
            (0x100b, "ReferenceTime"),
        ] {
            let mut value = 0u64;
            let mut written = 0u32;
            let hr = unsafe {
                WHvGetPartitionProperty(p.0, code, (&mut value as *mut u64).cast(), 8, &mut written)
            };
            println!(
                "Clock property {name}: HRESULT={:#010x}, bytes={written}, value={value}",
                hr as u32
            );
        }
        let mut value = 0u64;
        let mut written = 0u32;
        let hr = unsafe {
            super::WHvGetCapability(0x1004, (&mut value as *mut u64).cast(), 8, &mut written)
        };
        println!(
            "Host clock capability: HRESULT={:#010x}, bytes={written}, value={value}",
            hr as u32
        );
    }
    let original_sctlr = get(p.0, &[0x40002])?[0].low;
    set(
        p.0,
        &[PC, PSTATE, X0, X0 + 1, X0 + 3, X0 + 23, 0x40002, ACTIVITY],
        &[
            BASE,
            0x3c5,
            MMIO,
            0x4d4f5250,
            4096,
            0,
            original_sctlr & !1,
            0,
        ],
    )?;
    if irq && refresh != "--no-gic" {
        set(p.0, &[0x63000, 0x5800e], &[0x080a0000, 0])?;
    }
    if matches!(refresh, "--counter-init" | "--counter-init-offset") {
        let counter = get(p.0, &[0x58011])?[0].low;
        println!("Initial virtual counter: {counter}");
        let requested = if refresh == "--counter-init-offset" {
            19_200_000_000
        } else {
            counter
        };
        println!("Requested virtual counter: {requested}");
        set(p.0, &[0x58011], &[requested])?;
        println!(
            "Virtual counter round trip accepted: {}",
            get(p.0, &[0x58011])?[0].low
        );
    }
    let host_before = if sample_host {
        let before = host_counter()?;
        if host_origin {
            // Diagnostic offsets at the verified 19.2 MHz host frequency.
            // These change the requested counter origin, not CNTVOFF directly.
            let adjustment: i64 = match refresh {
                "--counter-host-tuned" => {
                    let ticks = match std::env::var("MORPH_DIAGNOSTIC_COUNTER_ADJUSTMENT") {
                        Ok(value) => value
                            .parse::<i64>()
                            .map_err(|_| "Invalid diagnostic counter adjustment")?,
                        Err(std::env::VarError::NotPresent) => 2_000,
                        Err(_) => {
                            return Err(
                                "Invalid diagnostic counter adjustment environment variable".into(),
                            );
                        }
                    };
                    if !(-19_200..=19_200).contains(&ticks) {
                        return Err(
                            "Diagnostic counter adjustment must be within +/-19200 ticks".into(),
                        );
                    }
                    ticks
                }
                "--timer-host-ahead-1ms" => 19_200,
                "--timer-host-behind-1ms" => -19_200,
                "--timer-host-behind-1s" => -19_200_000,
                _ => 0,
            };
            let requested = before
                .checked_add_signed(adjustment)
                .ok_or("Counter origin overflow")?;
            set(p.0, &[0x58011], &[requested])?;
            let guest = get(p.0, &[0x58011])?[0].low;
            let after = host_counter()?;
            println!(
                "Host-origin initialization: host_before={before}, guest={guest}, host_after={after}, requested_adjustment={adjustment}"
            );
        }
        Some(before)
    } else {
        None
    };
    if mmu {
        let tcr = 25u64 | (1 << 8) | (1 << 10) | (3 << 12) | (25 << 16) | (1 << 23) | (2 << 30);
        set(
            p.0,
            &[0x4000b, 0x40007, 0x40005],
            &[0xff00, tcr, BASE + 0x4000],
        )?;
        set(
            p.0,
            &[0x40002],
            &[original_sctlr | 1 | (1 << 2) | (1 << 12)],
        )?;
        println!("Guest stage-1 MMU enabled");
    }
    let handle = p.0 as usize;
    let ready = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
    let thread_ready = ready.clone();
    let (irq_stop_tx, irq_stop_rx) = mpsc::channel::<()>();
    let external_ppi = refresh == "--external-ppi";
    let injector = if external {
        Some(std::thread::spawn(move || -> Result<u32, String> {
            let start = Instant::now();
            let mut injected = 0;
            while start.elapsed() < Duration::from_secs(9) && injected < 64 {
                match irq_stop_rx.recv_timeout(Duration::from_millis(62)) {
                    Ok(()) | Err(mpsc::RecvTimeoutError::Disconnected) => break,
                    Err(mpsc::RecvTimeoutError::Timeout) => {}
                }
                if !thread_ready.load(std::sync::atomic::Ordering::Acquire) {
                    continue;
                }
                let mut control = InterruptControl {
                    target_partition: 0,
                    control: 1u64 << 34,
                    destination: 0,
                    vector: if external_ppi { 27 } else { 32 },
                    reserved: 0,
                };
                check(
                    unsafe { WHvRequestInterrupt(handle as Handle, &control, 32) },
                    "assert synthetic interrupt",
                )?;
                if !external_ppi {
                    control.control = 0;
                    check(
                        unsafe { WHvRequestInterrupt(handle as Handle, &control, 32) },
                        "deassert synthetic interrupt",
                    )?;
                }
                injected += 1;
            }
            Ok(injected)
        }))
    } else {
        None
    };
    let (done_tx, done_rx) = mpsc::channel();
    // The watchdog is joined before partition deletion, even on an error.
    let watchdog = std::thread::spawn(move || {
        let start = Instant::now();
        if hires {
            let timer =
                unsafe { CreateWaitableTimerExW(ptr::null_mut(), ptr::null(), 2, 0x100002) };
            if timer.is_null() {
                eprintln!(
                    "High-resolution timer creation failed: {}",
                    std::io::Error::last_os_error()
                );
            } else {
                let due = -20_000i64;
                let armed = unsafe {
                    SetWaitableTimerEx(
                        timer,
                        &due,
                        if adaptive { 0 } else { 2 },
                        ptr::null_mut(),
                        ptr::null_mut(),
                        ptr::null_mut(),
                        0,
                    )
                };
                if armed != 0 {
                    while start.elapsed() < Duration::from_secs(12) {
                        match done_rx.try_recv() {
                            Ok(()) | Err(mpsc::TryRecvError::Disconnected) => break,
                            Err(mpsc::TryRecvError::Empty) => {}
                        }
                        if adaptive {
                            let due = -(watchdog_wait_us.load(std::sync::atomic::Ordering::Acquire)
                                as i64
                                * 10);
                            if unsafe {
                                SetWaitableTimerEx(
                                    timer,
                                    &due,
                                    0,
                                    ptr::null_mut(),
                                    ptr::null_mut(),
                                    ptr::null_mut(),
                                    0,
                                )
                            } == 0
                            {
                                eprintln!("Adaptive timer arming failed");
                                break;
                            }
                        }
                        if unsafe { WaitForSingleObject(timer, 100) } != 0 {
                            eprintln!("High-resolution timer wait failed or timed out");
                            break;
                        }
                        let generation =
                            watchdog_generation.load(std::sync::atomic::Ordering::Acquire);
                        unsafe {
                            WHvCancelRunVirtualProcessor(handle as Handle, 0, 0);
                        }
                        if adaptive {
                            let acknowledged = Instant::now();
                            while watchdog_generation.load(std::sync::atomic::Ordering::Acquire)
                                == generation
                                && acknowledged.elapsed() < Duration::from_millis(5)
                            {
                                match done_rx.try_recv() {
                                    Ok(()) | Err(mpsc::TryRecvError::Disconnected) => {
                                        unsafe {
                                            CloseHandle(timer);
                                        }
                                        return;
                                    }
                                    Err(mpsc::TryRecvError::Empty) => {}
                                }
                                std::thread::yield_now();
                            }
                            if watchdog_generation.load(std::sync::atomic::Ordering::Acquire)
                                == generation
                            {
                                unsafe {
                                    WHvCancelRunVirtualProcessor(handle as Handle, 0, 0);
                                }
                            }
                        }
                    }
                    unsafe {
                        CloseHandle(timer);
                        WHvCancelRunVirtualProcessor(handle as Handle, 0, 0);
                    }
                    return;
                }
                eprintln!(
                    "High-resolution timer arming failed: {}",
                    std::io::Error::last_os_error()
                );
                unsafe {
                    CloseHandle(timer);
                }
            }
            eprintln!("Falling back to ordinary diagnostic watchdog");
        }
        let interval = if kick {
            Duration::from_millis(2)
        } else {
            Duration::from_secs(12)
        };
        loop {
            match done_rx.recv_timeout(interval) {
                Ok(()) | Err(mpsc::RecvTimeoutError::Disconnected) => break,
                Err(mpsc::RecvTimeoutError::Timeout) => {
                    unsafe {
                        WHvCancelRunVirtualProcessor(handle as Handle, 0, 0);
                    }
                    if !kick || start.elapsed() >= Duration::from_secs(12) {
                        break;
                    }
                }
            }
        }
    });
    let result = (|| {
        let mut trace = clock_probe.then(clocks::Trace::new).transpose()?;
        let start = Instant::now();
        let mut reads = 0u64;
        let mut previous_counter: Option<u64> = None;
        let mut counter_anomalies = 0u64;
        let mut max_counter_gap = 0u64;
        let mut host_pended = 0u64;
        let mut next_ppi = start + Duration::from_millis(62);
        let mut mapped_retry_gpa: Option<u64> = None;
        let mut foreground_writes = 0u64;
        let mut slow_writes = 0u64;
        let mut max_write_us = 0u128;
        let mut activity_nonzero = 0u64;
        let mut serial = Vec::new();
        let mut cancellations = 0u64;
        let mut slow_reads = 0u64;
        let mut max_read_us = 0u128;
        let max_exits = if irq { 300_000 } else { 8200 };
        for exit_index in 0..max_exits {
            if start.elapsed() > Duration::from_secs(10) {
                if deadline_wfi {
                    match get(
                        p.0,
                        &[
                            PC,
                            ACTIVITY,
                            X0 + 16,
                            X0 + 17,
                            X0 + 18,
                            X0 + 22,
                            X0 + 24,
                            X0 + 26,
                        ],
                    ) {
                        Ok(v) => {
                            eprintln!(
                                "Timeout state: pc={:#x}, activity={:#x}, foreground={}, deadline={}, hold_until={}, sampled_counter={}, start_counter={}, frequency={}, host_pended={host_pended}",
                                v[0].low,
                                v[1].low,
                                v[2].low,
                                v[3].low,
                                v[4].low,
                                v[5].low,
                                v[6].low,
                                v[7].low
                            );
                            trace_timer(p.0, v[0].low, 0, reads);
                        }
                        Err(err) => eprintln!("Timeout state unavailable: {err}"),
                    }
                }
                return Err(format!(
                    "Guest execution deadline exceeded: reads={reads}, cancellations={cancellations}, serial={:?}",
                    String::from_utf8_lossy(&serial)
                ));
            }
            let mut context = ExitContext([0; 272]);
            let runtime_before = if refresh == "--trace-timer" && reads < 10 {
                runtime_counters(p.0)
            } else {
                None
            };
            let intercept_before = if refresh == "--trace-timer" && reads < 10 {
                intercept_counters(p.0)
            } else {
                None
            };
            let entry = Instant::now();
            let mut run_vp = || unsafe {
                WHvRunVirtualProcessor(p.0, 0, (&mut context as *mut ExitContext).cast(), 272)
            };
            let status = if let Some(trace) = &mut trace {
                if exit_index == 0 && at_entry {
                    clocks::initialize(p.0, 0)?;
                }
                // The unchanged payload has no foreground exits between W and PASS.
                trace.run(serial == b"A\nG\nW\n", run_vp)?
            } else {
                run_vp()
            };
            check(status, "run VP")?;
            let run_us = entry.elapsed().as_micros();
            if let Some(before) = runtime_before {
                if let Some(after) = runtime_counters(p.0) {
                    if run_us > 10_000 {
                        eprintln!(
                            "VP runtime: wall_us={run_us} total_us={} hypervisor_us={}",
                            after[0].saturating_sub(before[0]) / 10,
                            after[1].saturating_sub(before[1]) / 10
                        );
                    }
                }
            }
            if refresh == "--trace-timer" && run_us > 10_000 {
                if let (Some(before), Some(after)) = (intercept_before, intercept_counters(p.0)) {
                    if refresh == "--trace-timer" {
                        for (i, name) in ["other", "pending_irq", "nested_fault", "hypercall"]
                            .iter()
                            .enumerate()
                        {
                            eprintln!(
                                "Intercept {name}: count={} time_us={}",
                                after[i * 2].saturating_sub(before[i * 2]),
                                after[i * 2 + 1].saturating_sub(before[i * 2 + 1]) / 10
                            );
                        }
                    }
                }
            }
            let b = &context.0;
            let reason = u32::from_le_bytes(b[..4].try_into().unwrap());
            if kick && reason == 0xffffffff {
                cancellations += 1;
                if deadline_wfi && host_pended < 64 {
                    let state = get(p.0, &[0x5800e, 0x5800f, 0x58011, X0 + 13])?;
                    if adaptive {
                        let remaining = state[1].low.wrapping_sub(state[2].low) as i64;
                        let delay = if state[0].low & 3 == 1
                            && state[3].low == host_pended
                            && remaining > 0
                        {
                            ((remaining as u128 * 1_000_000 / 19_200_000) as u64).clamp(100, 65_000)
                        } else {
                            500
                        };
                        next_wait_us.store(delay, std::sync::atomic::Ordering::Release);
                    }
                    if state[0].low & 3 == 1
                        && state[2].low.wrapping_sub(state[1].low) as i64 >= 0
                        && state[3].low == host_pended
                        && pend_diagnostic_ppi(p.0)?
                    {
                        host_pended += 1;
                        if host_pended <= 2 || host_pended == 64 {
                            println!(
                                "WFI deadline PPI27: {host_pended}, ctl={:#x}, signed_counter_delta={}",
                                state[0].low,
                                state[2].low.wrapping_sub(state[1].low) as i64
                            );
                        }
                    }
                }
                if adaptive {
                    cancel_generation.fetch_add(1, std::sync::atomic::Ordering::Release);
                }
                continue;
            }
            if refresh == "--no-gic" {
                eprintln!("No-GIC exit: reason={reason:#x}, context={:02x?}", &b[..80]);
                if matches!(reason, 0x80000000 | 0x80000001)
                    && (0x08000000..0x08100000).contains(&word(b, 64))
                {
                    println!(
                        "GIC MMIO intercepted without built-in emulation; system-register interception remains unverified"
                    );
                    return Ok(());
                }
            }
            if !matches!(reason, 0x80000000 | 0x80000001) {
                return Err(format!("Unexpected exit {reason:#x}"));
            }
            // SDK: 16-byte exit prefix, then 64-byte ARM64 memory context.
            let pc = word(b, 24);
            let gpa = word(b, 64);
            let syndrome = word(b, 72);
            if refresh == "--gpa-fault-exit" && syndrome == 0 {
                eprintln!(
                    "GPA fault diagnostic: reason={reason:#x} pc={pc:#x} gpa={gpa:#x} access_type={} access_info={:#x} context={:02x?}",
                    b[21],
                    b[45],
                    &b[..80]
                );
            }
            if !(BASE..BASE + code_size as u64).contains(&pc)
                || syndrome >> 26 & 0x3f != 0x24
                || syndrome & (1 << 24) == 0
            {
                return Err(format!(
                    "Unexpected MMIO context pc={pc:#x} gpa={gpa:#x} syndrome={syndrome:#x}"
                ));
            }
            let activity = get(p.0, &[ACTIVITY])?[0].low;
            if activity != 0 {
                activity_nonzero += 1;
            }
            if syndrome & (1 << 6) != 0 {
                if irq {
                    let reg = ((syndrome >> 16) & 31) as u32;
                    if matches!(refresh, "--mapped-write" | "--unmapped-write")
                        && reg == 14
                        && matches!(gpa, 0x09000018 | 0x09000030)
                    {
                        foreground_writes += 1;
                        max_write_us = max_write_us.max(run_us);
                        slow_writes += u64::from(run_us > 10_000);
                        if foreground_writes <= 4 {
                            eprintln!(
                                "Synthetic store: exit={reason:#x} syndrome={syndrome:#x} run_us={run_us}"
                            );
                        }
                        set(p.0, &[PC], &[pc + 4])?;
                        continue;
                    }
                    if reg == 31 || !matches!(gpa, 0x09000000 | 0x0900002c | 0x09000030) {
                        return Err(format!("Unexpected IRQ guest write {gpa:#x} r{reg}"));
                    }
                    let value = get(p.0, &[X0 + reg])?[0].low;
                    if gpa == MMIO {
                        if serial.len() >= 64 || value > 127 {
                            return Err("Invalid IRQ serial marker".into());
                        }
                        serial.push(value as u8);
                        if calibrate && serial == b"A\nG\nW\n" {
                            clocks::calibrate(p.0, 0)?;
                        }
                        if clock_probe && (serial == b"A\nG\nW\n" || serial == b"A\nG\nW\nP") {
                            let (lo, hi) = clocks::offset(p.0, 0)?;
                            let phase = if value == b'P' as u64 {
                                "after"
                            } else {
                                "before"
                            };
                            println!("Counter offset {phase}: low_ticks={lo} high_ticks={hi}");
                        }
                        if external && serial.ends_with(b"G\nW\n") {
                            ready.store(true, std::sync::atomic::Ordering::Release);
                        }
                        if serial.ends_with(b"FAIL\n") {
                            if let Ok(v) = get(p.0, &[0x40015, 0x40008, 0x40014, X0 + 7, X0 + 13]) {
                                eprintln!(
                                    "Guest diagnostic FAIL: ELR={:#x} ESR={:#x} SPSR={:#x} last IAR={:#x} IRQ count={}",
                                    v[0].low, v[1].low, v[2].low, v[3].low, v[4].low
                                );
                            }
                            return Err("IRQ payload reported FAIL".into());
                        }
                        if serial.ends_with(b"PASS\n") {
                            let v = get(
                                p.0,
                                &[
                                    X0 + 13,
                                    X0 + 16,
                                    X0 + 24,
                                    X0 + 25,
                                    X0 + 26,
                                    X0 + 27,
                                    X0 + 28,
                                ],
                            )?;
                            if let Some(before) = host_before {
                                println!(
                                    "Host counter comparison: host_before={before}, host_after={}, guest_start={}, guest_end={}",
                                    host_counter()?,
                                    v[2].low,
                                    v[3].low
                                );
                            }
                            let expected_irqs = if counter_probe {
                                0
                            } else if refresh == "--one-then-poll" {
                                1
                            } else {
                                64
                            };
                            if counter_probe {
                                let (iterations, expected_reads) = if counter_no_mmio {
                                    (10_000_000, 0)
                                } else {
                                    (4096, 4096)
                                };
                                if v[0].low != 0
                                    || v[1].low != iterations
                                    || reads != expected_reads
                                {
                                    return Err("Counter workload completion mismatch".into());
                                }
                                println!(
                                    "Guest counter origin: start={}, end={}",
                                    v[2].low, v[3].low
                                );
                                let guest_anomalies = get(p.0, &[X0 + 21])?[0].low;
                                println!(
                                    "Counter continuity: anomalies={counter_anomalies}, guest_detected={guest_anomalies}, maximum_gap_ticks={max_counter_gap}, cancellations={cancellations}"
                                );
                                if counter_no_mmio {
                                    let samples =
                                        get(p.0, &[X0 + 9, X0 + 10, X0 + 11, X0 + 12, X0 + 15])?;
                                    println!(
                                        "Guest anomaly evidence: previous={}, first={}, second={}, maximum_forward_delta={}, backward_transitions={}",
                                        samples[0].low,
                                        samples[1].low,
                                        samples[2].low,
                                        samples[3].low,
                                        samples[4].low
                                    );
                                }
                                if let Some(trace) = &trace {
                                    if reads != 0
                                        || cancellations != 0
                                        || serial != b"A\nG\nW\nPASS\n"
                                    {
                                        return Err("Unexpected counter-only exit sequence".into());
                                    }
                                    if bracket {
                                        clocks::guest_brackets(p.0, guest_anomalies != 0)?;
                                    }
                                    trace.report(v[2].low, v[3].low, v[4].low)?;
                                }
                                if counter_anomalies != 0 || guest_anomalies != 0 {
                                    return Err(
                                        "Counter continuity diagnostic detected anomalies".into()
                                    );
                                }
                            }
                            if refresh == "--one-then-poll" && (v[1].low != 4096 || reads < 8192) {
                                return Err("Post-interrupt MMIO completion mismatch".into());
                            }
                            if v[0].low != expected_irqs || v[4].low == 0 || v[3].low < v[2].low {
                                return Err(format!(
                                    "Invalid IRQ completion counters: delivered={}, expected={expected_irqs}, foreground={}, start={}, end={}, frequency={}, host_pended={host_pended}, cancellations={cancellations}",
                                    v[0].low, v[1].low, v[2].low, v[3].low, v[4].low
                                ));
                            }
                            if deadline_wfi || refresh == "--deadline-pended-ppi" {
                                let minimum_ticks = if refresh == "--deadline-timer-states" {
                                    v[4].low.saturating_mul(17) / 4
                                } else {
                                    v[4].low.saturating_mul(4)
                                };
                                let elapsed_ticks = v[3].low - v[2].low;
                                let guest_seconds = elapsed_ticks as f64 / v[4].low as f64;
                                let wall_seconds = start.elapsed().as_secs_f64();
                                if elapsed_ticks < minimum_ticks
                                    || host_pended != expected_irqs
                                    || wall_seconds < minimum_ticks as f64 / v[4].low as f64 - 0.01
                                    || (guest_seconds - wall_seconds).abs() > 0.1
                                {
                                    return Err(format!(
                                        "Timer delivery validation failed: elapsed_ticks={elapsed_ticks}, minimum_ticks={minimum_ticks}, host_pended={host_pended}"
                                    ));
                                }
                            }
                            let elr = if counter_probe {
                                String::new()
                            } else {
                                format!(", first/last ELR={:#x}/{:#x}", v[5].low, v[6].low)
                            };
                            println!(
                                "PASS: IRQs={}, foreground={}, MMIO reads={reads}, guest seconds={:.6}, host ms={}, activity_nonzero={activity_nonzero}{elr}, batched={batched}",
                                v[0].low,
                                v[1].low,
                                (v[3].low - v[2].low) as f64 / v[4].low as f64,
                                start.elapsed().as_millis()
                            );
                            println!(
                                "MMIO run latency: reads over 10ms={slow_reads}, maximum={max_read_us}us, mmu={mmu}, cancellations={cancellations}, kick={kick}"
                            );
                            if matches!(refresh, "--mapped-write" | "--unmapped-write") {
                                println!(
                                    "Foreground intercepted stores={foreground_writes}, slow stores={slow_writes}, max store run={max_write_us}us"
                                );
                            }
                            return Ok(());
                        }
                    }
                    set(p.0, &[PC], &[pc + 4])?;
                    continue;
                }
                if gpa != MMIO || pc != BASE + 20 {
                    return Err("Unexpected guest write".into());
                }
                let v = get(p.0, &[X0 + 1, X0 + 23])?;
                if v[0].low != 0x4d4f5250 || v[1].low != 4096 || reads != 8192 {
                    return Err("Guest completion mismatch".into());
                }
                println!(
                    "PASS: {reads} MMIO reads, {} ms, activity_nonzero={activity_nonzero}, batched={batched}",
                    start.elapsed().as_millis()
                );
                return Ok(());
            }
            let reg = ((syndrome >> 16) & 31) as u32;
            if let Some(page) = &retry_page {
                if reg == 14 && matches!(gpa, 0x09001018 | 0x09002030) {
                    let next = gpa & !0xfff;
                    if mapped_retry_gpa == Some(next) {
                        return Err("Unexpected fault on already mapped retry page".into());
                    }
                    if let Some(previous) = mapped_retry_gpa {
                        check(
                            unsafe { WHvUnmapGpaRange(p.0, previous, 4096) },
                            "unmap previous retry page",
                        )?;
                    }
                    check(
                        unsafe { WHvMapGpaRange(p.0, page.0, next, 4096, 1) },
                        "map next retry page",
                    )?;
                    mapped_retry_gpa = Some(next);
                    reads += 1;
                    max_read_us = max_read_us.max(run_us);
                    slow_reads += u64::from(run_us > 10_000);
                    // Retry the original guest instruction without changing PC or GPRs.
                    continue;
                }
            }
            let permitted_read = if irq {
                matches!((gpa, reg), (0x09000018, 14) | (0x09000030, 14))
            } else {
                matches!((gpa, reg), (0x09000018, 4) | (0x09000030, 5))
            };
            if !permitted_read {
                return Err(format!("Unexpected guest read {gpa:#x}, register {reg}"));
            }
            if counter_probe {
                let v = get(p.0, &[X0 + 22, 0x58011, 0x5800e, X0 + 23])?;
                let guest = v[0].low;
                let host = v[1].low;
                let gap = guest.abs_diff(host);
                max_counter_gap = max_counter_gap.max(gap);
                let discontinuity =
                    previous_counter.is_some_and(|prev| guest < prev || guest - prev > 1_920_000);
                let second = v[3].low;
                let pair_invalid = second < guest
                    || second.abs_diff(guest) > 1_920_000
                    || second.abs_diff(host) > 1_920_000;
                if discontinuity || gap > 1_920_000 || pair_invalid || v[2].low & 1 != 0 {
                    counter_anomalies += 1;
                    if counter_anomalies <= 8 {
                        eprintln!(
                            "Counter anomaly: read={reads}, guest={guest}, second={second}, host={host}, previous={previous_counter:?}, ctl={:#x}, cancellations={cancellations}",
                            v[2].low
                        );
                    }
                }
                if reads < 3 {
                    println!("Counter sample: read={reads}, guest={guest}, host={host}, gap={gap}");
                }
                previous_counter = Some(guest);
            }
            if matches!(
                refresh,
                "--trace-timer" | "--edge-timer" | "--sample-ctl" | "--delayed-first-irq"
            ) && (reads < 2 || (run_us > 10_000 && slow_reads < 8))
            {
                trace_timer(p.0, pc, run_us, reads);
                if refresh == "--sample-ctl" {
                    let v = get(p.0, &[X0 + 21, X0 + 22, X0 + 17])?;
                    eprintln!(
                        "Guest timer sample: ctl={:#x} counter={:#x} deadline={:#x} remaining_ticks={}",
                        v[0].low,
                        v[1].low,
                        v[2].low,
                        v[2].low.wrapping_sub(v[1].low) as i64
                    );
                }
            }
            if refresh == "--mapped-fault" && reads < 4 {
                eprintln!(
                    "Mapped-page read: exit={reason:#x} syndrome={syndrome:#x} run_us={run_us}"
                );
            }
            if refresh == "--host-pended-ppi" && host_pended < 64 && Instant::now() >= next_ppi {
                let delivered = get(p.0, &[X0 + 13])?[0].low;
                if delivered == host_pended && pend_diagnostic_ppi(p.0)? {
                    host_pended += 1;
                    next_ppi = Instant::now() + Duration::from_millis(62);
                    if host_pended <= 2 || host_pended == 64 {
                        println!("Host-pended PPI27: {host_pended}");
                    }
                }
            }
            if refresh == "--deadline-pended-ppi" && host_pended < 64 {
                // Synthetic polling guest only. Hardware timer output is routed
                // to unused PPI30; deliver PPI27 from the actual guest deadline.
                let state = get(p.0, &[0x5800e, 0x5800f, 0x58011, X0 + 13])?;
                let enabled_unmasked = state[0].low & 3 == 1;
                let expired = state[2].low.wrapping_sub(state[1].low) as i64 >= 0;
                if enabled_unmasked
                    && expired
                    && state[3].low == host_pended
                    && pend_diagnostic_ppi(p.0)?
                {
                    host_pended += 1;
                    if host_pended <= 2 || host_pended == 64 {
                        println!(
                            "Deadline-pended PPI27: {host_pended}, lateness_ticks={}",
                            state[2].low.wrapping_sub(state[1].low)
                        );
                    }
                }
            }
            let val = if gpa == MMIO + 0x18 { 0x90 } else { 0xf01 };
            if refresh == "--atomic-timer-resume" {
                // Diagnostic: preserve timer configuration and deadline while
                // completing the intercepted instruction in one register update.
                let timer = get(p.0, &[0x5800e, 0x5800f])?;
                set(
                    p.0,
                    &[X0 + reg, PC, 0x5800f, 0x5800e],
                    &[val, pc + 4, timer[1].low, timer[0].low & 3],
                )?;
            } else if batched {
                set(p.0, &[X0 + reg, PC], &[val, pc + 4])?;
            } else {
                set(p.0, &[X0 + reg], &[val])?;
                set(p.0, &[PC], &[pc + 4])?;
            }
            if irq {
                match refresh {
                    "--refresh-gic" => {
                        // Round-trip the unchanged local interrupt state on the
                        // stopped synthetic VP; leave timer registers untouched.
                        update_diagnostic_gic(p.0, false)?;
                    }
                    "--sync-partition-time" => {
                        // Isolated diagnostic only: test whether the documented
                        // partition clock synchronization path clears stale state.
                        check(
                            unsafe { WHvSuspendPartitionTime(p.0) },
                            "suspend partition time",
                        )?;
                        check(
                            unsafe { WHvResumePartitionTime(p.0) },
                            "resume partition time",
                        )?;
                    }
                    "--clear-activity" => {
                        // Isolated runnable synthetic guest only; never clear
                        // another guest's legitimate WFI or startup suspend.
                        if activity != 0 {
                            return Err("Unexpected suspended diagnostic VP".into());
                        }
                        set(p.0, &[ACTIVITY], &[0])?;
                    }
                    "--reprogram-timer" => {
                        let v = get(p.0, &[0x5800e, 0x5800f])?;
                        let ctl = v[0].low & 3;
                        set(p.0, &[0x5800e], &[0])?;
                        set(p.0, &[0x5800f], &[v[1].low])?;
                        set(p.0, &[0x5800e], &[ctl])?;
                    }
                    "--toggle-timer" => {
                        // Synthetic workload only: explicitly disable and restore
                        // the timer without changing its absolute deadline.
                        let ctl = get(p.0, &[0x5800e])?[0].low & 3;
                        set(p.0, &[0x5800e], &[ctl & !1])?;
                        set(p.0, &[0x5800e], &[ctl])?;
                    }
                    "--refresh-ctl" => {
                        let ctl = get(p.0, &[0x5800e])?[0].low;
                        set(p.0, &[0x5800e], &[ctl & 3])?;
                    }
                    "--refresh-cval" => {
                        let cval = get(p.0, &[0x5800f])?[0].low;
                        set(p.0, &[0x5800f], &[cval])?;
                    }
                    "--refresh-pstate" => {
                        let state = get(p.0, &[PSTATE])?[0].low;
                        set(p.0, &[PSTATE], &[state])?;
                    }
                    _ => {}
                }
            }
            reads += 1;
            max_read_us = max_read_us.max(run_us);
            if run_us > 10_000 {
                slow_reads += 1;
            }
        }
        Err("Maximum exit count exceeded".into())
    })();
    let _ = irq_stop_tx.send(());
    if let Some(thread) = injector {
        match thread.join() {
            Ok(Ok(count)) => println!("Injected interrupts: {count}"),
            Ok(Err(err)) => eprintln!("Interrupt injector: {err}"),
            Err(_) => eprintln!("Interrupt injector panicked"),
        }
    }
    let _ = done_tx.send(());
    let _ = watchdog.join();
    result
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn sdk_layouts() {
        assert_eq!(std::mem::size_of::<Value>(), 16);
        assert_eq!(std::mem::align_of::<Value>(), 16);
        assert_eq!(std::mem::size_of::<ExitContext>(), 272);
        assert_eq!(std::mem::size_of::<InterruptControl>(), 32);
    }
}
