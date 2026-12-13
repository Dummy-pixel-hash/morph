//! Isolated diagnostic for ARM64 WHP execution and synthetic MMIO.
//! Only executes internally generated instructions, never external guest code.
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
    fn WHvMapGpaRange(p: Handle, address: *mut c_void, gpa: u64, size: u64, flags: u32) -> i32;
    fn WHvRunVirtualProcessor(p: Handle, vp: u32, context: *mut c_void, size: u32) -> i32;
    fn WHvCancelRunVirtualProcessor(p: Handle, vp: u32, flags: u32) -> i32;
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
    assert_eq!(names.len(), values.len());
    let v: Vec<Value> = values.iter().map(|&low| Value { low, high: 0 }).collect();
    check(
        unsafe {
            WHvSetVirtualProcessorRegisters(p, 0, names.as_ptr(), names.len() as u32, v.as_ptr())
        },
        "set VP registers",
    )
}
fn get(p: Handle, names: &[u32]) -> Result<Vec<Value>, String> {
    let mut v = vec![Value::default(); names.len()];
    check(
        unsafe {
            WHvGetVirtualProcessorRegisters(
                p,
                0,
                names.as_ptr(),
                names.len() as u32,
                v.as_mut_ptr(),
            )
        },
        "get VP registers",
    )?;
    Ok(v)
}
fn word(b: &[u8], offset: usize) -> u64 {
    u64::from_le_bytes(b[offset..offset + 8].try_into().unwrap())
}

pub fn run(batched: bool, irq: bool, mmu: bool, kick: bool, refresh: &str) -> Result<(), String> {
    let ram = Memory(unsafe { VirtualAlloc(ptr::null_mut(), SIZE, 0x3000, 4) });
    if ram.0.is_null() {
        return Err("Guest allocation failed".into());
    }
    // Partition drops before its mapped memory allocation.
    let mut p = Partition(ptr::null_mut());
    check(unsafe { WHvCreatePartition(&mut p.0) }, "create partition")?;
    let count = 1u32;
    let gic = GicParameters {
        mode: 1,
        reserved: 0,
        distributor: 0x08000000,
        its_translator: 0x08080000,
        reserved2: 0,
        lpi_bits: 0,
        timer_ppi: if matches!(refresh, "--alternate-ppi" | "--physical-timer") {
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
    check(
        unsafe { WHvSetPartitionProperty(p.0, 0x1012, (&gic as *const GicParameters).cast(), 64) },
        "set GIC",
    )?;
    check(unsafe { WHvSetupPartition(p.0) }, "setup partition")?;
    check(unsafe { WHvCreateVirtualProcessor(p.0, 0, 0) }, "create VP")?;
    // x0=synthetic device address, x3=loop count. Read two registers,
    // accumulate iterations, then write a completion marker to the device.
    let code: [u32; 7] = [
        0xb9401804, 0xb9403005, 0x910006f7, 0xf1000463, 0x54ffff81, 0xb9000001, 0x14000000,
    ];
    let external = refresh == "--external-irq";
    let irq_code = if refresh == "--physical-timer" {
        include_bytes!("native_physical_timer.bin")
    } else if refresh == "--alternate-ppi" {
        include_bytes!("native_alternate_ppi.bin")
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
    if irq {
        set(p.0, &[0x63000, 0x5800e], &[0x080a0000, 0])?;
    }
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
                    vector: 32,
                    reserved: 0,
                };
                check(
                    unsafe { WHvRequestInterrupt(handle as Handle, &control, 32) },
                    "assert synthetic SPI",
                )?;
                control.control = 0;
                check(
                    unsafe { WHvRequestInterrupt(handle as Handle, &control, 32) },
                    "deassert synthetic SPI",
                )?;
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
        let start = Instant::now();
        let mut reads = 0u64;
        let mut activity_nonzero = 0u64;
        let mut serial = Vec::new();
        let mut cancellations = 0u64;
        let mut slow_reads = 0u64;
        let mut max_read_us = 0u128;
        let max_exits = if irq { 300_000 } else { 8200 };
        for _ in 0..max_exits {
            if start.elapsed() > Duration::from_secs(10) {
                return Err(format!(
                    "Guest execution deadline exceeded: reads={reads}, cancellations={cancellations}, serial={:?}",
                    String::from_utf8_lossy(&serial)
                ));
            }
            let mut context = ExitContext([0; 272]);
            let entry = Instant::now();
            check(
                unsafe {
                    WHvRunVirtualProcessor(p.0, 0, (&mut context as *mut ExitContext).cast(), 272)
                },
                "run VP",
            )?;
            let run_us = entry.elapsed().as_micros();
            let b = &context.0;
            let reason = u32::from_le_bytes(b[..4].try_into().unwrap());
            if kick && reason == 0xffffffff {
                cancellations += 1;
                continue;
            }
            if !matches!(reason, 0x80000000 | 0x80000001) {
                return Err(format!("Unexpected exit {reason:#x}"));
            }
            // SDK: 16-byte exit prefix, then 64-byte ARM64 memory context.
            let pc = word(b, 24);
            let gpa = word(b, 64);
            let syndrome = word(b, 72);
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
                    if reg == 31 || !matches!(gpa, 0x09000000 | 0x0900002c | 0x09000030) {
                        return Err(format!("Unexpected IRQ guest write {gpa:#x} r{reg}"));
                    }
                    let value = get(p.0, &[X0 + reg])?[0].low;
                    if gpa == MMIO {
                        if serial.len() >= 64 || value > 127 {
                            return Err("Invalid IRQ serial marker".into());
                        }
                        serial.push(value as u8);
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
                            if v[0].low != 64 || v[4].low == 0 || v[3].low < v[2].low {
                                return Err("Invalid IRQ completion counters".into());
                            }
                            println!(
                                "PASS: IRQs={}, foreground={}, MMIO reads={reads}, guest seconds={:.6}, host ms={}, activity_nonzero={activity_nonzero}, first/last ELR={:#x}/{:#x}, batched={batched}",
                                v[0].low,
                                v[1].low,
                                (v[3].low - v[2].low) as f64 / v[4].low as f64,
                                start.elapsed().as_millis(),
                                v[5].low,
                                v[6].low
                            );
                            println!(
                                "MMIO run latency: reads over 10ms={slow_reads}, maximum={max_read_us}us, mmu={mmu}, cancellations={cancellations}, kick={kick}"
                            );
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
            let permitted_read = if irq {
                matches!((gpa, reg), (0x09000018, 14) | (0x09000030, 14))
            } else {
                matches!((gpa, reg), (0x09000018, 4) | (0x09000030, 5))
            };
            if !permitted_read {
                return Err(format!("Unexpected guest read {gpa:#x}, register {reg}"));
            }
            let val = if gpa == MMIO + 0x18 { 0x90 } else { 0xf01 };
            if batched {
                set(p.0, &[X0 + reg, PC], &[val, pc + 4])?;
            } else {
                set(p.0, &[X0 + reg], &[val])?;
                set(p.0, &[PC], &[pc + 4])?;
            }
            if irq {
                match refresh {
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
