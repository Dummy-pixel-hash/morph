//! Host observations for the synthetic counter-only guest. No VM boot path uses this.
use super::{Handle, X0, get, get_vp, host_counter, set_vp};

const CNTVCT: u32 = 0x58011;

#[link(name = "kernel32")]
unsafe extern "system" {
    fn QueryPerformanceFrequency(value: *mut i64) -> i32;
    fn QueryPerformanceCounter(value: *mut i64) -> i32;
}

#[link(name = "mincore")]
unsafe extern "system" {
    fn QueryUnbiasedInterruptTimePrecise(value: *mut u64);
}

#[derive(Clone, Copy)]
struct Sample {
    qpc: i64,
    unbiased: u64,
    arch: u64,
}

impl Sample {
    fn now() -> Result<Self, String> {
        let mut qpc = 0;
        let mut unbiased = 0;
        if unsafe { QueryPerformanceCounter(&mut qpc) } == 0 {
            return Err("QPC unavailable".into());
        }
        unsafe { QueryUnbiasedInterruptTimePrecise(&mut unbiased) };
        Ok(Self {
            qpc,
            unbiased,
            arch: host_counter()?,
        })
    }
}

// Use signed differences: an endpoint regression must not appear as a huge
// positive duration or disappear into a saturating subtraction.
fn micros(delta: i128, hz: u64) -> Result<i128, String> {
    if hz == 0 {
        return Err("Zero clock frequency".into());
    }
    Ok(delta * 1_000_000 / i128::from(hz))
}

pub(super) struct Trace {
    qpc_hz: u64,
    arch_hz: u64,
    calls: u32,
    window: Option<(Sample, Sample)>,
}

impl Trace {
    pub(super) fn new() -> Result<Self, String> {
        let mut hz = 0;
        if unsafe { QueryPerformanceFrequency(&mut hz) } == 0 || hz <= 0 {
            return Err("QPC frequency unavailable".into());
        }
        Ok(Self {
            qpc_hz: hz as u64,
            arch_hz: host_frequency()?,
            calls: 0,
            window: None,
        })
    }

    pub(super) fn run(&mut self, workload: bool, run: impl FnOnce() -> i32) -> Result<i32, String> {
        let before = Sample::now()?;
        let status = run();
        let after = Sample::now()?;
        self.calls += 1;
        if after.arch < before.arch || after.unbiased < before.unbiased || after.qpc < before.qpc {
            return Err(format!("Host clock regression in VP call {}", self.calls));
        }
        if workload {
            if self.window.is_some() {
                return Err("Unexpected exit inside counter loop".into());
            }
            self.window = Some((before, after));
        }
        Ok(status)
    }

    pub(super) fn report(&self, start: u64, end: u64, hz: u64) -> Result<(), String> {
        let (a, b) = self.window.ok_or("Missing counter loop interval")?;
        let qpc = micros(i128::from(b.qpc) - i128::from(a.qpc), self.qpc_hz)?;
        let unbiased = (b.unbiased - a.unbiased) / 10;
        let arch = micros(i128::from(b.arch - a.arch), self.arch_hz)?;
        let guest = micros(i128::from(end) - i128::from(start), hz)?;
        println!(
            "Counter loop: calls={} qpc_hz={} arch_hz={} guest_hz={hz} qpc_us={qpc} unbiased_us={unbiased} arch_us={arch} guest_us={guest}",
            self.calls, self.qpc_hz, self.arch_hz
        );
        if end < start
            || guest <= 0
            || (guest - qpc).abs() > 100_000
            || (arch - qpc).abs() > 100_000
            || (i128::from(unbiased) - qpc).abs() > 100_000
        {
            return Err("Counter loop elapsed time mismatch".into());
        }
        Ok(())
    }
}

#[cfg(target_arch = "aarch64")]
fn host_frequency() -> Result<u64, String> {
    let hz: u64;
    unsafe {
        std::arch::asm!("mrs {}, cntfrq_el0", out(reg) hz, options(nostack, preserves_flags));
    }
    if hz == 0 {
        return Err("Host CNTFRQ is zero".into());
    }
    Ok(hz)
}
#[cfg(not(target_arch = "aarch64"))]
fn host_frequency() -> Result<u64, String> {
    Err("Requires native ARM64".into())
}

// Estimate the guest-to-host offset after the VP has started, not before
// WHP starts partition time. The two host samples bound the register read.
pub(super) fn offset(p: Handle, vp: u32) -> Result<(i128, i128), String> {
    let lo = host_counter()?;
    let guest = get_vp(p, vp, &[CNTVCT])?[0].low;
    let hi = host_counter()?;
    if hi < lo {
        return Err("Host counter regressed during WHP read".into());
    }
    Ok((
        i128::from(lo) - i128::from(guest),
        i128::from(hi) - i128::from(guest),
    ))
}

// Read snapshots saved by the guest; no host calls in the measured loop.
// The anomaly snapshot follows detection, so it may already show recovery.
pub(super) fn guest_brackets(p: Handle, anomaly: bool) -> Result<(), String> {
    let mut previous = None;
    for (name, first) in [("start", 2), ("after_anomaly", 5), ("end", 27)] {
        if first == 5 && !anomaly {
            continue;
        }
        let reg = X0 + first;
        let v = get(p, &[reg, reg + 1, reg + 2])?;
        let lo = i128::from(v[0].low) - i128::from(v[1].low);
        let hi = i128::from(v[2].low) - i128::from(v[1].low);
        println!(
            "Guest P-V {name}: low_ticks={lo} high_ticks={hi} p0={} virtual={} p1={}",
            v[0].low, v[1].low, v[2].low
        );
        validate_bracket(previous, v[0].low, v[2].low, first == 27)?;
        previous = Some(v[2].low);
    }
    Ok(())
}

fn validate_bracket(
    previous: Option<u64>,
    first: u64,
    last: u64,
    final_sample: bool,
) -> Result<(), String> {
    if first > last || previous.is_some_and(|value| first < value) {
        return Err("Guest physical counter bracket went backwards".into());
    }
    if final_sample && previous == Some(first) {
        return Err("Guest physical counter did not advance between snapshots".into());
    }
    Ok(())
}

pub(super) fn initialize(p: Handle, vp: u32) -> Result<(), String> {
    set_vp(p, vp, &[CNTVCT], &[host_counter()?])
}

// Disposable single-VP experiment only, after startup UART exits but before
// the first guest clock read. Never adjust time in the measured workload.
pub(super) fn calibrate(p: Handle, vp: u32) -> Result<(), String> {
    let mut correction = 0i64;
    for attempt in 1..=4 {
        let requested = host_counter()?
            .checked_add_signed(correction)
            .ok_or("Counter overflow")?;
        set_vp(p, vp, &[CNTVCT], &[requested])?;
        let (lo, hi) = offset(p, vp)?;
        println!(
            "Calibration {attempt}: vp={vp} adjustment={correction} low_ticks={lo} high_ticks={hi}"
        );
        // A bracket spanning zero may still be hundreds of ticks wide.
        // The midpoint is a heuristic, not a direct measurement of CNTVOFF.
        let midpoint = (lo + hi) / 2;
        if midpoint.abs() <= 8 || attempt == 4 {
            break;
        }
        let next = i128::from(correction) + midpoint;
        if !(-19_200..=19_200).contains(&next) {
            return Err("Calibration outside diagnostic bounds".into());
        }
        correction = next as i64;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn reject_nonadvancing_or_regressing_physical_reference() {
        assert!(validate_bracket(None, 1, 1, false).is_ok());
        assert!(validate_bracket(Some(1), 2, 2, true).is_ok());
        assert!(validate_bracket(Some(0), 0, 0, true).is_err());
        assert!(validate_bracket(Some(2), 1, 3, false).is_err());
        assert!(validate_bracket(None, 3, 2, false).is_err());
    }
    #[test]
    fn independent_scales_and_negative_deltas() {
        assert_eq!(micros(19_200_000, 19_200_000).unwrap(), 1_000_000);
        assert_eq!(micros(-10, 10_000_000).unwrap(), -1);
        assert!(micros(1, 0).is_err());
    }
    #[test]
    fn workload_must_fit_one_vp_call() {
        let mut trace = Trace {
            qpc_hz: 10_000_000,
            arch_hz: 19_200_000,
            calls: 0,
            window: None,
        };
        assert!(trace.report(0, 1, 19_200_000).is_err());
        let a = Sample {
            qpc: 100,
            unbiased: 200,
            arch: 300,
        };
        let b = Sample {
            qpc: 10_000_100,
            unbiased: 10_000_200,
            arch: 19_200_300,
        };
        trace.window = Some((a, b));
        assert!(trace.report(20, 19_200_020, 19_200_000).is_ok());
        assert!(trace.report(20, 19, 19_200_000).is_err());
        assert!(trace.report(20, 190_000_020, 19_200_000).is_err());
    }
}
