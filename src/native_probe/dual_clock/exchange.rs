//! Measure host minus guest time by temporarily making the host the mailbox
//! peer. Only for internally generated diagnostics, before their workload.
use super::{BASE, CODE, Handle, Instant, Memory, PC, PSTATE, X0, get_vp, marker, set_vp};
use crate::native_probe::host_counter;
use std::{
    sync::atomic::{AtomicU64, Ordering},
    thread,
    time::Duration,
};

const SAMPLES: u64 = 1024;

#[derive(Clone, Copy, Debug)]
struct Bounds {
    lo: i128,
    hi: i128,
}

impl Bounds {
    fn add(&mut self, before: u64, guest: u64, after: u64) -> Result<(), String> {
        if after < before {
            return Err("Host clock regressed during exchange".into());
        }
        self.lo = self.lo.max(i128::from(before) - i128::from(guest));
        self.hi = self.hi.min(i128::from(after) - i128::from(guest));
        Ok(())
    }
}

// No raw guest-supplied addresses: only the two aligned words at the start of
// the zeroed, page-aligned allocation mapped into the disposable partition.
fn sample(turn: &AtomicU64, stamp: &AtomicU64) -> Result<Bounds, String> {
    let mut bounds = Bounds {
        lo: i128::MIN,
        hi: i128::MAX,
    };
    let start = Instant::now();
    for i in 0..SAMPLES {
        let before = host_counter()?;
        stamp.store(before, Ordering::Relaxed);
        turn.store(2 * i + 1, Ordering::Release);
        while turn.load(Ordering::Acquire) != 2 * i + 2 {
            if start.elapsed() >= Duration::from_millis(500) {
                return Err("Host/guest timestamp exchange timed out".into());
            }
            std::hint::spin_loop();
        }
        let guest = stamp.load(Ordering::Relaxed);
        let after = host_counter()?;
        bounds.add(before, guest, after)?;
    }
    Ok(bounds)
}

pub(super) fn estimate(p: Handle, data: &Memory, vp: u32) -> Result<(i128, i128), String> {
    // Both VPs are stopped after executing the first marker. Save every
    // register used by the short exchange and restore before measurement.
    let mut names = vec![PC, PSTATE];
    names.extend(X0 + 4..=X0 + 18);
    let saved: Vec<_> = get_vp(p, vp, &names)?.iter().map(|v| v.low).collect();
    let code = match saved[0] {
        pc if pc == BASE + 4 => BASE,
        pc if pc == super::TIMER_READY + 4 => super::PROBE_BASE,
        _ => return Err("Not at synthetic preflight".into()),
    };
    set_vp(
        p,
        vp,
        &[
            PC,
            X0 + 4,
            X0 + 5,
            X0 + 9,
            X0 + 10,
            X0 + 11,
            X0 + 12,
            X0 + 13,
        ],
        &[code + 4, 1, SAMPLES, 0, 0, 0, 0, 0],
    )?;
    // SAFETY: this private page outlives the scoped worker; both guest and
    // host use aligned 64-bit accesses with acquire/release ownership transfer.
    let (turn, stamp) = unsafe {
        let addr = data.0.cast::<u64>();
        (AtomicU64::from_ptr(addr), AtomicU64::from_ptr(addr.add(1)))
    };
    let handle = p as usize;
    let finish = code + 4 * (CODE.len() as u64 - 1);
    let bounds = thread::scope(|scope| -> Result<Bounds, String> {
        let worker = scope.spawn(move || marker(handle as Handle, vp, finish));
        let result = sample(turn, stamp);
        // On error the outer watchdog remains armed until the VP exits.
        worker.join().map_err(|_| "Exchange worker panicked")??;
        result
    })?;
    let registers = get_vp(p, vp, &[X0 + 13, X0 + 16, X0 + 9])?;
    if registers[0].low != SAMPLES
        || registers[1].low != stamp.load(Ordering::Acquire)
        || turn.load(Ordering::Acquire) != 2 * SAMPLES
    {
        return Err("Incomplete host/guest exchange".into());
    }
    turn.store(0, Ordering::Relaxed);
    stamp.store(0, Ordering::Relaxed);
    set_vp(p, vp, &names, &saved)?;
    println!(
        "Exchange VP{vp}: low_ticks={} high_ticks={} local={}",
        bounds.lo, bounds.hi, registers[2].low
    );
    // Never hide reversals by rerunning calibration until a trial passes.
    if bounds.lo > bounds.hi || registers[2].low != 0 {
        return Err("Inconsistent preflight clock samples".into());
    }
    Ok((bounds.lo, bounds.hi))
}

// Exploratory admission condition, NOT proof of an exact hardware offset.
// Never accept a wide interval merely because its midpoint is zero.
fn near_zero((lo, hi): (i128, i128)) -> bool {
    lo <= 0 && hi >= 0 && hi - lo <= 1
}

// Leave the two register writes out of the final timing-critical interval.
// This is bounded to ~100 us per attempt at 19.2 MHz, before guest startup.
fn timed_origin(p: Handle, correction: i64) -> Result<(), String> {
    let target = host_counter()?
        .checked_add(1920)
        .ok_or("Counter overflow")?;
    let origin = target
        .checked_add_signed(correction)
        .ok_or("Counter overflow")?;
    for vp in 0..2 {
        set_vp(p, vp, &[super::CNTVCT], &[origin])?;
    }
    // Bound the spin even if the host counter itself stops advancing.
    for _ in 0..8192 {
        if host_counter()? >= target {
            return Ok(());
        }
    }
    Err("Host counter target not reached".into())
}

// If sampling latency obscures zero, tighten the same interval before
// changing the counter again. Never discard a conflicting observation.
fn refine(p: Handle, data: &Memory, vp: u32) -> Result<(i128, i128), String> {
    let (mut lo, mut hi) = estimate(p, data, vp)?;
    for _ in 0..3 {
        if lo > 0 || hi < 0 || near_zero((lo, hi)) {
            break;
        }
        let next = estimate(p, data, vp)?;
        lo = lo.max(next.0);
        hi = hi.min(next.1);
        if lo > hi {
            return Err("Inconsistent preflight clock samples".into());
        }
    }
    Ok((lo, hi))
}

pub(super) fn preflight(p: Handle, data: &Memory, timed: bool) -> Result<(), String> {
    let mut correction = 0;
    for attempt in 1..=64 {
        super::with_frozen_time(p, || {
            if timed {
                timed_origin(p, correction)
            } else {
                super::common_origin(p, correction)
            }
        })?;
        let bounds = if timed {
            refine(p, data, 0)?
        } else {
            estimate(p, data, 0)?
        };
        if near_zero(bounds)
            && near_zero(if timed {
                refine(p, data, 1)?
            } else {
                estimate(p, data, 1)?
            })
        {
            println!("Exchange gate met: attempts={attempt}");
            return Ok(());
        }
        let next = i128::from(correction) + (bounds.0 + bounds.1) / 2;
        if !(-19_200..=19_200).contains(&next) {
            return Err("Exchange correction outside diagnostic bounds".into());
        }
        correction = next as i64;
    }
    Err("No narrow zero-containing interval on both VPs".into())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn require_tight_zero_bracket() {
        assert!(near_zero((-1, 0)) && near_zero((0, 1)) && near_zero((0, 0)));
        for b in [(-1, 1), (-2, -1), (1, 2), (1, -1), (-100, 100)] {
            assert!(!near_zero(b));
        }
    }
    #[test]
    fn signed_intersection_detects_inconsistent_samples() {
        let mut b = Bounds {
            lo: i128::MIN,
            hi: i128::MAX,
        };
        b.add(190, 200, 210).unwrap();
        b.add(300, 305, 303).unwrap();
        assert_eq!((b.lo, b.hi), (-5, -2));
        b.add(1000, 900, 1010).unwrap();
        assert!(b.lo > b.hi);
        assert!(b.add(200, 100, 199).is_err());
    }
}
