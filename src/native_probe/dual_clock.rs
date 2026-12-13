//! Two synthetic VPs exchange timestamps through a private shared mailbox.
//! No firmware, storage, networking or changes to the QEMU boot path.
mod exchange;
use super::{
    ACTIVITY, BASE, ExitContext, GicParameters, Handle, Instant, MMIO, Memory, PC, PSTATE,
    Partition, VirtualAlloc, WHvCancelRunVirtualProcessor, WHvCreatePartition,
    WHvCreateVirtualProcessor, WHvMapGpaRange, WHvRunVirtualProcessor, WHvSetPartitionProperty,
    WHvSetupPartition, X0, check, clocks, get_vp, mpsc, ptr, set_vp, word,
};
use std::{thread, time::Duration};

const PAGE: u64 = 4096;
const PROBE_BASE: u64 = BASE + 2 * PAGE;
const ROUNDS: u64 = 250_000;
const CNTVCT: u32 = 0x58011;
const MPIDR: u32 = 0x40001;
const SCTLR: u32 = 0x40002;
const MARKER: u32 = 0xb9000062; // str w2, [x3]

// Each VP owns alternate turns. Release the next turn only after publishing
// the timestamp. Acquire the peer's turn before reading its timestamp. A zero
// timestamp on the initial turn is a sentinel, not an observation from VP1.
const CODE: &[u32] = &[
    MARKER,     // both VPs stop here before the first timestamp
    0xd53be006, // mrs x6, cntfrq_el0
    0xd53800a7, // mrs x7, mpidr_el1
    0xd5033fdf, // isb
    0xd53be048, // mrs x8, cntvct_el0
    0xaa0803f2, // mov x18, x8 (start)
    0xc8dffc0e, // 6: ldar x14, [x0] (turn)
    0xeb0401df, // cmp x14, x4
    0x54ffffc1, // b.ne 6
    0xf940040f, // ldr x15, [x0,#8] (peer timestamp)
    0xd5033f9f, // dsb sy
    0xd5033fdf, // isb
    0xd53be050, // mrs x16, cntvct_el0
    0xeb08021f, // cmp x16, x8 (previous local timestamp)
    0x540000a2, // b.hs 19
    0x91000529, // add x9, x9, #1 (local reversals)
    0xcb100111, // sub x17, x8, x16
    0xeb0c023f, // cmp x17, x12
    0x9a8c822c, // csel x12, x17, x12, hi (max local reversal)
    0xeb0f021f, // 19: cmp x16, x15
    0x540000a2, // b.hs 25
    0x9100054a, // add x10, x10, #1 (peer reversals)
    0xcb1001f1, // sub x17, x15, x16
    0xeb0b023f, // cmp x17, x11
    0x9a8b822b, // csel x11, x17, x11, hi (max peer reversal)
    0xaa1003e8, // 25: mov x8, x16
    0xf9000410, // str x16, [x0,#8]
    0x9100048e, // add x14, x4, #1
    0xc89ffc0e, // stlr x14, [x0]
    0x91000884, // add x4, x4, #2
    0x910005ad, // add x13, x13, #1
    0xf10004a5, // subs x5, x5, #1
    0x54fffcc1, // b.ne 6
    MARKER,     // burst complete; soak resumes at the acquire (index 6)
];

// After the mailbox run, check adjacent reads on each VP without waiting
// on a peer. The counter origin is not changed between these two workloads.
const LOCAL_BASE: u64 = BASE + 0x400;
const LOCAL_PAIRS: u64 = 10_000_000;
const LOCAL: &[u32] = &[
    0xd5033fdf, // isb
    0xd53be048, // mrs x8, cntvct_el0
    0xaa0803f2, // mov x18, x8
    0xd5033fdf, // 3: isb
    0xd53be049, // mrs x9, cntvct_el0
    0xd5033fdf, // isb
    0xd53be04a, // mrs x10, cntvct_el0
    0xeb08013f, // cmp x9, x8
    0x540000a2, // b.hs 13
    0x9100056b, // add x11, x11, #1
    0xcb09010d, // sub x13, x8, x9
    0xeb0c01bf, // cmp x13, x12
    0x9a8c81ac, // csel x12, x13, x12, hi
    0xeb09015f, // 13: cmp x10, x9
    0x540000a2, // b.hs 19
    0x9100056b, // add x11, x11, #1
    0xcb0a012d, // sub x13, x9, x10
    0xeb0c01bf, // cmp x13, x12
    0x9a8c81ac, // csel x12, x13, x12, hi
    0xaa0a03e8, // 19: mov x8, x10
    0x910005ce, // add x14, x14, #1
    0xf1000484, // subs x4, x4, #1
    0x54fffda1, // b.ne 3
    MARKER,
];

fn local_pairs(p: Handle) -> Result<(), String> {
    for vp in 0..2 {
        set_vp(
            p,
            vp,
            &[PC, X0 + 4, X0 + 11, X0 + 12, X0 + 14],
            &[LOCAL_BASE, LOCAL_PAIRS, 0, 0, 0],
        )?;
    }
    let finish = LOCAL_BASE + 4 * (LOCAL.len() as u64 - 1);
    let handle = p as usize;
    let (first, other) = thread::scope(|scope| {
        let worker = scope.spawn(move || marker(handle as Handle, 1, finish));
        let first = marker(p, 0, finish);
        (first, worker.join())
    });
    first?;
    other.map_err(|_| "VP1 pair worker panicked")??;
    let mut failed = false;
    for vp in 0..2 {
        let v = get_vp(p, vp, &[X0 + 4, X0 + 14, X0 + 11, X0 + 12, X0 + 18, X0 + 8])?;
        let [remaining, pairs, reversals, worst, begin, end] = std::array::from_fn(|i| v[i].low);
        if remaining != 0
            || pairs != LOCAL_PAIRS
            || (reversals == 0) != (worst == 0)
            || reversals > 2 * LOCAL_PAIRS
        {
            return Err(format!("VP{vp}: invalid local pair completion"));
        }
        println!("Pairs VP{vp}: pairs={pairs} reversals={reversals} max_ticks={worst}");
        failed |= reversals != 0 || end <= begin;
    }
    if failed {
        return Err("Adjacent counter reads failed after mailbox".into());
    }
    Ok(())
}

fn page() -> Result<Memory, String> {
    let memory = Memory(unsafe { VirtualAlloc(ptr::null_mut(), PAGE as usize, 0x3000, 4) });
    if memory.0.is_null() {
        return Err("Dual-clock memory allocation failed".into());
    }
    Ok(memory)
}

fn run_to_exit(p: Handle, vp: u32) -> Result<ExitContext, String> {
    let mut exit = ExitContext([0; 272]);
    check(
        unsafe { WHvRunVirtualProcessor(p, vp, (&mut exit as *mut ExitContext).cast(), 272) },
        "run dual-clock VP",
    )?;
    Ok(exit)
}

fn marker(p: Handle, vp: u32, expected_pc: u64) -> Result<(), String> {
    check_marker(&run_to_exit(p, vp)?, vp, expected_pc)
}

fn check_marker(exit: &ExitContext, vp: u32, expected_pc: u64) -> Result<(), String> {
    let b = &exit.0;
    let reason = u32::from_le_bytes(b[..4].try_into().unwrap());
    let pc = word(b, 24);
    let esr = word(b, 72);
    if reason != 0x80000000
        || pc != expected_pc
        || word(b, 64) != MMIO
        || (esr >> 26) & 63 != 0x24
        || esr & (1 << 24) == 0
        || (esr >> 22) & 3 != 2
        || esr & 64 == 0
        || (esr >> 16) & 31 != 2
    {
        return Err(format!(
            "VP{vp}: unexpected exit reason={reason:#x} pc={pc:#x} esr={esr:#x}"
        ));
    }
    Ok(())
}

const WFI_CODE: &[u8; 4096] = include_bytes!("../native_dual_wfi.bin");
const TIMER_READY: u64 = BASE + 0x8c;
const WFI_COMPLETE: u64 = BASE + 0x140;
const MMIO_CODE: &[u8; 4096] = include_bytes!("../native_dual_mmio.bin");
const READ_PC: u64 = BASE + 0xc8;
const MMIO_COMPLETE: u64 = BASE + 0x148;

#[derive(Clone, Copy, PartialEq)]
enum Workload {
    Mailbox,
    Wfi,
    Poll,
}

#[derive(Default)]
struct PollStats {
    reads: u64,
    slow: u64,
    max_us: u128,
}

fn is_poll_read(exit: &ExitContext) -> bool {
    let b = &exit.0;
    let esr = word(b, 72);
    u32::from_le_bytes(b[..4].try_into().unwrap()) == 0x80000000
        && word(b, 24) == READ_PC
        && word(b, 64) == MMIO + 0x18
        && (esr >> 26) & 63 == 0x24
        && esr & (1 << 24) != 0
        && (esr >> 22) & 3 == 2
        && esr & (1 << 6) == 0
        && (esr >> 16) & 31 == 14
}

fn finish_workload(
    p: Handle,
    vp: u32,
    workload: Workload,
    start: Instant,
) -> Result<PollStats, String> {
    let mut stats = PollStats::default();
    let finish = match workload {
        Workload::Mailbox => BASE + 4 * (CODE.len() as u64 - 1),
        Workload::Wfi => WFI_COMPLETE,
        Workload::Poll => MMIO_COMPLETE,
    };
    loop {
        if start.elapsed() >= Duration::from_secs(6) || stats.reads > 300_000 {
            return Err(format!("VP{vp}: workload limit exceeded"));
        }
        let entry = Instant::now();
        let exit = run_to_exit(p, vp)?;
        let us = entry.elapsed().as_micros();
        if workload != Workload::Poll || !is_poll_read(&exit) {
            check_marker(&exit, vp, finish)?;
            return Ok(stats);
        }
        set_vp(p, vp, &[X0 + 14, PC], &[0x90, READ_PC + 4])?;
        stats.reads += 1;
        stats.slow += u64::from(us > 10_000);
        stats.max_us = stats.max_us.max(us);
    }
}

fn validate_irq_counts(
    hz: u64,
    count: u64,
    start: u64,
    end: u64,
    late: u64,
    wall: Duration,
) -> bool {
    let Some(elapsed) = end.checked_sub(start) else {
        return false;
    };
    let period = hz / 16;
    count == 64
        && period != 0
        && late < period
        && elapsed >= period.saturating_mul(64)
        && (elapsed as f64 / hz as f64 - wall.as_secs_f64()).abs() <= 0.1
        && (3.99..=4.1).contains(&wall.as_secs_f64())
}

fn check_timers(p: Handle, wall: Duration, polling: Option<[PollStats; 2]>) -> Result<(), String> {
    let mut valid = true;
    let mut freq = None;
    for vp in 0..2 {
        let values = get_vp(
            p,
            vp,
            &[
                X0 + 19,
                X0 + 13,
                X0 + 16,
                X0 + 24,
                X0 + 25,
                X0 + 26,
                X0 + 20,
                X0 + 7,
                0x5800e,
            ],
        )?;
        let [id, count, waits, start, end, hz, late, intid, ctl] =
            std::array::from_fn(|i| values[i].low);
        if let Some(stats) = &polling {
            let s = &stats[vp as usize];
            // The final IRQ may occur between the loop increment and the load.
            valid &= s.reads > 0 && (s.reads..=s.reads + 1).contains(&waits);
            println!(
                "VP{vp} MMIO: reads={} over_10ms={} max_run_us={}",
                s.reads, s.slow, s.max_us
            );
        }
        println!(
            "VP{vp}: irqs={count} last_intid={intid} loops={waits} hz={hz} elapsed_ticks={} max_late_ticks={late} wall_ms={}",
            i128::from(end) - i128::from(start),
            wall.as_millis()
        );
        valid &= id & 255 == u64::from(vp)
            && intid == 27
            && ctl & 1 == 0
            && waits > 0
            && freq.is_none_or(|f| f == hz)
            && validate_irq_counts(hz, count, start, end, late, wall);
        freq = Some(hz);
    }
    if !valid {
        return Err("Dual timer delivery or timing validation failed".into());
    }
    println!("PASS: both VPs completed 64 virtual timer interrupts each");
    Ok(())
}

const TIMER_REGS: [u32; 2] = [0x5800e, 0x5800f]; // CNTV_CTL, CNTV_CVAL

// Only called while both synthetic VPs are stopped. Always attempt to resume
// partition time, including when a register read or write fails.
fn with_frozen_time<T>(
    p: Handle,
    operation: impl FnOnce() -> Result<T, String>,
) -> Result<T, String> {
    check(
        unsafe { super::WHvSuspendPartitionTime(p) },
        "freeze dual-clock partition",
    )?;
    let result = operation();
    check(
        unsafe { super::WHvResumePartitionTime(p) },
        "resume dual-clock partition",
    )?;
    result
}

fn timer_state(p: Handle, vp: u32) -> Result<[u64; 2], String> {
    let state = get_vp(p, vp, &TIMER_REGS)?;
    // ISTATUS is read-only and may disagree with the guest. Never restore it.
    Ok([state[0].low & 3, state[1].low])
}

fn resume_from_primary(p: Handle, armed: bool) -> Result<(), String> {
    let saved = with_frozen_time(p, || {
        let ticks = get_vp(p, 0, &[CNTVCT])?[0].low;
        let saved = [timer_state(p, 0)?, timer_state(p, 1)?];
        if armed {
            for (vp, state) in saved.iter().enumerate() {
                // x17 is the guest's programmed absolute compare value. Do not
                // infer expiry from the unreliable host-side ISTATUS snapshot.
                let cval = get_vp(p, vp as u32, &[X0 + 17])?[0].low;
                if !armed_deadline(*state, cval, ticks) {
                    return Err(format!("VP{vp}: no matching future deadline at pause"));
                }
            }
        }
        for vp in 0..2 {
            set_vp(p, vp, &[CNTVCT], &[ticks])?;
        }
        Ok(saved)
    })?;
    for (vp, state) in saved.iter().enumerate() {
        let vp = vp as u32;
        set_vp(p, vp, &TIMER_REGS, state)?;
        if timer_state(p, vp)? != *state {
            return Err(format!("VP{vp}: timer configuration changed on resume"));
        }
    }
    Ok(())
}

fn armed_deadline(state: [u64; 2], programmed: u64, paused: u64) -> bool {
    state == [1, programmed] && (programmed.wrapping_sub(paused) as i64) > 0
}

fn pause_at_first_read(p: Handle) -> Result<(), String> {
    // Both timer workloads are still stopped at TIMER_READY. Stop each VP
    // again at its first foreground load, with its own timer now running.
    for vp in 0..2 {
        let exit = run_to_exit(p, vp)?;
        if !is_poll_read(&exit) || get_vp(p, vp, &[X0 + 13])?[0].low != 0 {
            return Err(format!("VP{vp}: expected the first load before any IRQ"));
        }
    }
    resume_from_primary(p, true)?;
    for vp in 0..2 {
        set_vp(p, vp, &[X0 + 14, PC], &[0x90, READ_PC + 4])?;
    }
    println!("Restored both guest-programmed deadlines after the first read exit");
    Ok(())
}

fn measurement(p: Handle, mode: &str, workload: Workload, data: &Memory) -> Result<(), String> {
    let ready = if workload == Workload::Mailbox {
        BASE
    } else {
        TIMER_READY
    };
    if mode == "--common" {
        // Before the first run, partition time normally has not started yet.
        common_origin(p, 0)?;
    }
    // The primary-only negative control tests whether a VP0 write also
    // initializes VP1. Entry mode samples the host separately per VP.
    for vp in 0..2 {
        if mode == "--entry" || (mode == "--primary-only" && vp == 0) {
            clocks::initialize(p, vp)?;
        }
        marker(p, vp, ready)?;
        set_vp(p, vp, &[PC], &[ready + 4])?;
    }
    if matches!(
        mode,
        "--frozen" | "--shared-calibrate" | "--shared-resume" | "--shared-armed" | "--exchange"
    ) {
        // Both VPs are stopped before any guest clock access. Never rewrite
        // clocks in the workload or correct timestamps already observed.
        let attempts = if mode == "--frozen" { 1 } else { 4 };
        let mut correction = 0;
        for attempt in 1..=attempts {
            with_frozen_time(p, || common_origin(p, correction))?;
            if attempt == attempts {
                break;
            }
            let (lo, hi) = if mode == "--exchange" {
                exchange::estimate(p, data, 0)?
            } else {
                clocks::offset(p, 0)?
            };
            let midpoint = (lo + hi) / 2;
            let tolerance = if mode == "--exchange" { 1 } else { 8 };
            if midpoint.abs() <= tolerance {
                break;
            }
            let next = i128::from(correction) + midpoint;
            if !(-19_200..=19_200).contains(&next) {
                return Err("Shared calibration outside diagnostic bounds".into());
            }
            correction = next as i64;
        }
    }
    if matches!(
        mode,
        "--exchange-gated" | "--timed-gate" | "--timed-pairs" | "--timed-soak"
    ) {
        exchange::preflight(p, data, mode != "--exchange-gated")?;
    }
    if mode == "--exchange" {
        for vp in 0..2 {
            exchange::estimate(p, data, vp)?;
        }
    }
    if matches!(mode, "--resume" | "--shared-resume") {
        resume_from_primary(p, false)?;
    }
    for vp in 0..2 {
        match mode {
            "--stopped" => clocks::initialize(p, vp)?,
            "--calibrate" => clocks::calibrate(p, vp)?,
            _ => {}
        }
    }
    let (lo, hi) = clocks::offset(p, 0)?;
    let before = get_vp(p, 0, &[CNTVCT])?[0].low;
    let secondary = get_vp(p, 1, &[CNTVCT])?[0].low;
    let after = get_vp(p, 0, &[CNTVCT])?[0].low;
    println!(
        "Stopped clocks: primary_offset=[{lo},{hi}] secondary_minus_primary=[{},{}]",
        i128::from(secondary) - i128::from(after),
        i128::from(secondary) - i128::from(before)
    );
    let start = Instant::now();
    let armed = matches!(mode, "--armed" | "--shared-armed");
    if armed {
        pause_at_first_read(p)?;
    }
    let mut stats = run_burst(p, workload, start)?;
    let mut wall = start.elapsed();
    if armed {
        // Count the load serviced at the barrier but keep setup time out of
        // the steady-state latency histogram.
        for s in &mut stats {
            s.reads += 1;
        }
    }
    if workload != Workload::Mailbox {
        return check_timers(p, wall, (workload == Workload::Poll).then_some(stats));
    }
    let bursts = if mode == "--timed-soak" { 31 } else { 1 };
    for burst in 1..=bursts {
        if burst > 1 {
            // Both VPs exited. Preserve turn, prior samples, origin, counts and
            // mailbox across the gap. Never suspend partition time or regate.
            thread::sleep(Duration::from_secs(1));
            for vp in 0..2 {
                set_vp(p, vp, &[PC, X0 + 5], &[BASE + 6 * 4, ROUNDS])?;
            }
            run_burst(p, workload, Instant::now())?;
            wall = start.elapsed();
        }
        if bursts > 1 {
            println!("Burst {burst}/{bursts} wall_ms={}", wall.as_millis());
        }
        check_mailbox(p, ROUNDS * burst, wall)?;
    }
    if mode == "--timed-pairs" {
        local_pairs(p)?;
    }
    println!(
        "PASS: mode={mode} ordered_handoffs={} wall_ms={}",
        2 * ROUNDS * bursts - 1,
        wall.as_millis()
    );
    Ok(())
}

fn run_burst(p: Handle, workload: Workload, start: Instant) -> Result<[PollStats; 2], String> {
    let handle = p as usize;
    thread::scope(|scope| {
        let other = scope.spawn(move || finish_workload(handle as Handle, 1, workload, start));
        let first = finish_workload(p, 0, workload, start);
        let second = other.join().map_err(|_| "VP1 worker panicked")?;
        Ok([first?, second?])
    })
}

fn check_mailbox(p: Handle, turns: u64, wall: Duration) -> Result<(), String> {
    let mut last = None;
    let mut frequency = None;
    let mut failed = false;
    for vp in 0..2 {
        let regs: Vec<_> = (4..=18).map(|n| X0 + n).collect();
        let v = get_vp(p, vp, &regs)?;
        let x = |n: usize| v[n - 4].low;
        let id = u64::from(vp);
        if x(4) != turns * 2 + id
            || x(5) != 0
            || x(6) == 0
            || x(7) & 0xff != id
            || x(13) != turns
            || x(14) != turns * 2 + id - 1
            || x(15) == 0
            || x(16) != x(8)
            || last.is_some_and(|stamp| x(15) != stamp)
            || frequency.is_some_and(|hz| x(6) != hz)
            || x(9) > turns
            || x(10) > turns
            || (x(9) == 0) != (x(12) == 0)
            || (x(10) == 0) != (x(11) == 0)
        {
            return Err(format!(
                "VP{vp} failed mailbox, identity or completion validation"
            ));
        }
        last = Some(x(16));
        frequency = Some(x(6));
        let elapsed = (i128::from(x(16)) - i128::from(x(18))) as f64 / x(6) as f64;
        println!(
            "VP{vp}: turns={} hz={} local={} peer={} max_local_ticks={} max_peer_ticks={} guest_s={elapsed:.6}",
            x(13),
            x(6),
            x(9),
            x(10),
            x(12),
            x(11)
        );
        failed |= !ordered(x(9), x(10), elapsed, wall);
    }
    if failed {
        return Err("Dual-clock ordering or duration failure".into());
    }
    Ok(())
}

fn ordered(local: u64, peer: u64, seconds: f64, wall: Duration) -> bool {
    // The VPs may start at slightly different times, but neither should lose
    // a substantial part of the shared workload or outrun wall time.
    local == 0 && peer == 0 && seconds > 0.0 && (seconds - wall.as_secs_f64()).abs() <= 0.1
}

fn common_origin(p: Handle, correction: i64) -> Result<(), String> {
    let origin = super::host_counter()?
        .checked_add_signed(correction)
        .ok_or("Counter overflow")?;
    for vp in 0..2 {
        set_vp(p, vp, &[CNTVCT], &[origin])?;
    }
    Ok(())
}

pub(crate) fn run(mode: &str) -> Result<(), String> {
    let (mode, workload) = match mode {
        "--irq-default" => ("--default", Workload::Wfi),
        "--irq-gated" => ("--exchange-gated", Workload::Wfi),
        "--mmio-gated" => ("--exchange-gated", Workload::Poll),
        "--irq-timed" => ("--timed-gate", Workload::Wfi),
        "--mmio-timed" => ("--timed-gate", Workload::Poll),
        "--irq-shared" => ("--shared-calibrate", Workload::Wfi),
        "--irq-resume" => ("--resume", Workload::Wfi),
        "--irq-shared-resume" => ("--shared-resume", Workload::Wfi),
        "--irq-frozen" => ("--frozen", Workload::Wfi),
        "--mmio-default" => ("--default", Workload::Poll),
        "--mmio-shared" => ("--shared-calibrate", Workload::Poll),
        "--mmio-resume" => ("--resume", Workload::Poll),
        "--mmio-armed" => ("--armed", Workload::Poll),
        "--mmio-shared-armed" => ("--shared-armed", Workload::Poll),
        "--mmio-shared-resume" => ("--shared-resume", Workload::Poll),
        "--mmio-frozen" => ("--frozen", Workload::Poll),
        other => (other, Workload::Mailbox),
    };
    let timers = workload != Workload::Mailbox;
    if !(workload == Workload::Poll && matches!(mode, "--armed" | "--shared-armed"))
        && !matches!(
            mode,
            "--default"
                | "--primary-only"
                | "--entry"
                | "--stopped"
                | "--calibrate"
                | "--common"
                | "--frozen"
                | "--shared-calibrate"
                | "--resume"
                | "--shared-resume"
                | "--exchange"
                | "--exchange-gated"
                | "--timed-gate"
                | "--timed-pairs"
                | "--timed-soak"
        )
    {
        return Err("Invalid dual-clock mode; see docs/native-timer-investigation.md".into());
    }
    let code = page()?;
    let data = page()?;
    let preflight = (timers && matches!(mode, "--exchange-gated" | "--timed-gate"))
        .then(page)
        .transpose()?;
    // Drop the partition before either mapped allocation, including on error.
    let mut p = Partition(ptr::null_mut());
    check(
        unsafe { WHvCreatePartition(&mut p.0) },
        "create dual-clock partition",
    )?;
    let cpus = 2u32;
    let gic = GicParameters {
        mode: 1,
        reserved: 0,
        distributor: 0x08000000,
        its_translator: 0x08080000,
        reserved2: 0,
        lpi_bits: 0,
        timer_ppi: 27,
        pmu_ppi: 23,
        reserved3: [0; 6],
    };
    check(
        unsafe { WHvSetPartitionProperty(p.0, 0x1fff, (&cpus as *const u32).cast(), 4) },
        "set two processors",
    )?;
    check(
        unsafe { WHvSetPartitionProperty(p.0, 0x1012, (&gic as *const GicParameters).cast(), 64) },
        "set GICv3",
    )?;
    check(
        unsafe { WHvSetupPartition(p.0) },
        "set up dual-clock partition",
    )?;
    assert!(std::mem::size_of_val(CODE) <= PAGE as usize);
    if let Some(probe) = &preflight {
        unsafe {
            ptr::copy_nonoverlapping(CODE.as_ptr(), probe.0.cast::<u32>(), CODE.len());
        }
        check(
            unsafe { WHvMapGpaRange(p.0, probe.0, PROBE_BASE, PAGE, 5) },
            "map RX clock preflight",
        )?;
    }
    unsafe {
        if timers {
            let payload = if workload == Workload::Poll {
                MMIO_CODE
            } else {
                WFI_CODE
            };
            ptr::copy_nonoverlapping(payload.as_ptr(), code.0.cast::<u8>(), payload.len());
        } else {
            ptr::copy_nonoverlapping(CODE.as_ptr(), code.0.cast::<u32>(), CODE.len());
            if mode == "--timed-pairs" {
                let offset = (LOCAL_BASE - BASE) as usize;
                assert!(offset >= std::mem::size_of_val(CODE));
                assert!(offset + std::mem::size_of_val(LOCAL) <= PAGE as usize);
                ptr::copy_nonoverlapping(
                    LOCAL.as_ptr(),
                    code.0.cast::<u8>().add(offset).cast::<u32>(),
                    LOCAL.len(),
                );
            }
        }
    }
    check(
        unsafe { WHvMapGpaRange(p.0, code.0, BASE, PAGE, 5) },
        "map RX guest code",
    )?;
    check(
        unsafe { WHvMapGpaRange(p.0, data.0, BASE + PAGE, PAGE, 3) },
        "map RW mailbox",
    )?;
    for vp in 0..2 {
        check(
            unsafe { WHvCreateVirtualProcessor(p.0, vp, 0) },
            "create dual-clock VP",
        )?;
        let id = u64::from(vp);
        let sctlr = get_vp(p.0, vp, &[SCTLR])?[0].low;
        set_vp(
            p.0,
            vp,
            &[
                PC,
                PSTATE,
                SCTLR,
                MPIDR,
                ACTIVITY,
                0x63000,
                0x5800e,
                X0,
                X0 + 2,
                X0 + 3,
                X0 + 4,
                X0 + 5,
                X0 + 9,
                X0 + 10,
                X0 + 11,
                X0 + 12,
                X0 + 13,
            ],
            &[
                BASE,
                0x3c5,
                sctlr & !1,
                0x80000000 | id,
                0,
                0x080a0000 + id * 0x20000,
                0,
                BASE + PAGE,
                0x4d,
                MMIO,
                id,
                ROUNDS,
                0,
                if timers { 0x080a0000 + id * 0x20000 } else { 0 },
                if timers { 0x080b0000 + id * 0x20000 } else { 0 },
                0,
                0,
            ],
        )?;
    }
    let handle = p.0 as usize;
    thread::scope(|scope| {
        let (tx, rx) = mpsc::channel();
        let watchdog = scope.spawn(move || {
            let seconds = if mode == "--timed-soak" { 60 } else { 6 };
            if rx.recv_timeout(Duration::from_secs(seconds)).is_ok() {
                return false;
            }
            // Retry cancellation if a VP was between its setup and workload run.
            loop {
                for vp in 0..2 {
                    unsafe {
                        WHvCancelRunVirtualProcessor(handle as Handle, vp, 0);
                    }
                }
                if !matches!(
                    rx.recv_timeout(Duration::from_millis(100)),
                    Err(mpsc::RecvTimeoutError::Timeout)
                ) {
                    return true;
                }
            }
        });
        let result = measurement(p.0, mode, workload, &data);
        let _ = tx.send(());
        if watchdog
            .join()
            .map_err(|_| "Dual-clock watchdog panicked")?
        {
            return Err(format!("Dual-clock deadline exceeded: {result:?}"));
        }
        result
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn armed_checkpoint_requires_a_live_guest_deadline() {
        assert!(armed_deadline([1, 120], 120, 100));
        assert!(!armed_deadline([0, 120], 120, 100));
        assert!(!armed_deadline([3, 120], 120, 100));
        assert!(!armed_deadline([1, 120], 121, 100));
        assert!(!armed_deadline([1, 120], 120, 120));
        assert!(!armed_deadline([1, 120], 120, 121));
        assert!(armed_deadline([1, 5], 5, u64::MAX - 2));
    }

    #[test]
    fn reject_peer_only_reversal_and_bad_elapsed_time() {
        let wall = Duration::from_millis(680);
        assert!(ordered(0, 0, 0.679, wall));
        assert!(!ordered(0, 1, 0.679, wall));
        assert!(!ordered(1, 0, 0.679, wall));
        assert!(!ordered(0, 0, 0.1, wall));
        assert!(!ordered(0, 0, 1.0, wall));
        assert!(!ordered(0, 0, -1.0, wall));
    }

    #[test]
    fn only_the_expected_poll_load_can_be_emulated() {
        for pc in [TIMER_READY, MMIO_COMPLETE] {
            let offset = (pc - BASE) as usize;
            assert_eq!(MMIO_CODE[offset..offset + 4], MARKER.to_le_bytes());
        }
        let mut exit = ExitContext([0; 272]);
        exit.0[..4].copy_from_slice(&0x80000000u32.to_le_bytes());
        exit.0[24..32].copy_from_slice(&READ_PC.to_le_bytes());
        exit.0[64..72].copy_from_slice(&(MMIO + 0x18).to_le_bytes());
        exit.0[72..80].copy_from_slice(&0x938e0006u64.to_le_bytes());
        assert!(is_poll_read(&exit));
        for (byte, bit) in [
            (0, 1),
            (24, 4),
            (64, 8),
            (72, 64),
            (74, 1),
            (74, 64),
            (75, 1),
        ] {
            exit.0[byte] ^= bit;
            assert!(!is_poll_read(&exit));
            exit.0[byte] ^= bit;
        }
    }

    #[test]
    fn dual_wfi_validation_and_markers() {
        for pc in [TIMER_READY, WFI_COMPLETE] {
            let offset = (pc - BASE) as usize;
            assert_eq!(WFI_CODE[offset..offset + 4], MARKER.to_le_bytes());
        }
        let wall = Duration::from_secs(4);
        let valid = |count, end, late| validate_irq_counts(19_200_000, count, 1, end, late, wall);
        assert!(valid(64, 76_800_001, 200));
        assert!(!valid(63, 76_800_001, 200));
        assert!(!valid(64, 76_800_000, 200));
        assert!(!valid(64, 76_800_001, 1_200_000));
        assert!(!valid(64, 0, 0));
    }

    #[test]
    fn local_pair_branches_and_completion() {
        assert_eq!(LOCAL.len(), 24);
        assert_eq!(LOCAL[23], MARKER);
        for (pc, target, cond) in [(8, 13, 2), (14, 19, 2), (22, 3, 1)] {
            let op = LOCAL[pc];
            assert_eq!(op & 0xff00001f, 0x54000000 | cond);
            assert_eq!(pc as i32 + (((op << 8) as i32) >> 13), target);
        }
    }

    #[test]
    fn guest_branch_targets_and_handshake() {
        assert_eq!(CODE.len(), 34);
        assert_eq!(CODE[0], MARKER);
        assert_eq!(CODE[33], MARKER);
        assert_eq!(CODE[6], 0xc8dffc0e); // acquire turn
        assert_eq!(CODE[28], 0xc89ffc0e); // publish turn
        for (pc, target, cond) in [(8, 6, 1), (14, 19, 2), (20, 25, 2), (32, 6, 1)] {
            let op = CODE[pc];
            assert_eq!(op & 0xff00001f, 0x54000000 | cond);
            let relative = ((op << 8) as i32) >> 13;
            assert_eq!(pc as i32 + relative, target);
        }
    }
}
