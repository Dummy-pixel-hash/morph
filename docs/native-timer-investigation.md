# Native ARM64 WHP timer investigation

## Reproduction

Tested on Snapdragon X, Windows 11 Home Single Language build 26300, WinHvPlatform.dll 10.0.26100.10248. The isolated `morph native-irq-probe --batched` runs internally generated AArch64 code, without QEMU, firmware, guest disks or network. The unchanged baseline payload SHA-256 is `b15eb1a32e0935baa79dd6a89f812dff797a837f290cc8940943d78f42ad032c`.

The guest normally receives 64 architectural virtual-timer interrupts in four seconds but executes only 32 foreground iterations (64 intercepted MMIO reads). Typically 63 reads take over 10 ms inside WHvRunVirtualProcessor, approximately one 62.5 ms timer period each.

## Experiments

| Diagnostic option | Observed result |
|---|---|
| --one-then-poll | One IRQ, then timer disabled; 4096 foreground iterations and 8194 total reads; post-IRQ guest duration 0.320 s; only one slow read overall |
| --split-eoi | 64 IRQs, 32 iterations; no improvement |
| --toggle-timer | 64 IRQs, 32 iterations |
| --reprogram-timer | 64 IRQs, 32 iterations |
| --clear-activity | 64 IRQs, 32 iterations |
| --mapped-read | 190891–242449 iterations; 64 IRQs |
| --mapped-fault | Execute-only page mapping rejected with HRESULT 0x80070057 |
| --unmapped-write | 64 intercepted stores, 32 iterations |
| --mapped-write | 64 permission-fault stores, 32 iterations |
| --edge-timer | GIC state remains level-triggered; 32 iterations |
| --retry-mmio | 16 iterations, 31 intercepted reads; no improvement without PC advancement |
| --sample-ctl | Guest reads CNTV_CTL=1, host snapshot reports 5; 32 iterations |
| --external-with-timer | 58016 iterations, 64 external SPI interrupts, architectural timer enabled with its PPI disabled |
| --external-timer-masked | 58379 iterations, 64 external SPI interrupts |
| --external-irq | 54957 iterations in the same comparison |
| --external-ppi | Deassertion rejected with 0xC0350005; assertion-only variant timed out despite 64 accepted requests |

The read-only GIC snapshot shows the timer PPI enabled, level-triggered, not asserted, not pending and not active at sampled foreground exits. Runtime counters attribute approximately 57–58 ms of each 62 ms delayed call to hypervisor execution. Interception counters report one nested page fault taking 7–9 microseconds per sampled delayed exit. The remaining hypervisor runtime is unexplained. Guest CNTV_CTL reads correctly report a nonexpired timer; the host status discrepancy is not proven causal.

## Interpretation and constraints

The observations strongly associate starvation with architectural virtual-timer interrupt delivery and intercepted memory accesses, independently of QEMU device models. Neither changing the tested interrupt acknowledgement ordering nor avoiding manual guest-PC advancement resolves it. Timer enablement and rearming alone are insufficient to reproduce the severe starvation when timer PPI delivery is disabled and an external SPI supplies the interrupts.

The delayed-first-IRQ control sets the initial deadline to one second, then uses the normal 62.5 ms periodic interval. It completed 64 IRQs, 32 foreground iterations and 64 MMIO reads in 4.937502 guest seconds. Maximum MMIO run latency increased to 999986 us, strongly suggesting coupling to the next timer deadline even before the first interrupt. The exact internal mechanism remains unverified. A traced repeat recorded the first read at 14 us with zero delivered IRQs, the second at 999649 us with one IRQ, and subsequent reads at approximately 62260 us with one additional IRQ each. At the sampled exits, CNTV_CTL was 5 despite a future deadline and PPI27 was neither asserted, pending nor active.

The one-shot control establishes that MMIO throughput recovers after timer delivery stops. It does not establish a Windows-compatible workaround. The single-vCPU Windows comparison timed out at 1200 seconds: loading animation visible by 829 seconds, black framebuffer after approximately 1085 seconds, no Setup confirmation. ISO reads totaled 642408448 bytes with no failed operations; the private disk received two reads and no writes.

Directly mapped constant reads are a useful synthetic control, not a safe replacement for arbitrary MMIO registers with side effects. External PPI injection is not validated. No documented transparent replacement for architectural timer delivery has been established on this host. Do not disable or suppress Windows architectural interrupts, alter the Windows ACPI timer description, or promote these probes into production device handling.

The firmware-only SP804 workaround remains separate. The synthetic results do not independently establish the cause of Windows boot delays. See the [Windows cold-boot comparison](#windows-cold-boot-comparison) for guest-side evidence.

Additional native controls: atomic timer/MMIO register restoration and partition-time suspend/resume both completed 64 IRQs and 32 foreground iterations in approximately four seconds, with 63 slow MMIO reads. Neither resolved starvation.

Software-pended PPI27 control: the architectural timer remained disabled while each external SPI32 handler pended PPI27 through GICR_ISPENDR0. All 64 PPI deliveries completed, with 25354 foreground iterations and 50708 MMIO reads in 4.822831 guest seconds. Nine reads exceeded 10 ms, maximum 19413 us. This distinguishes ordinary PPI27 delivery from architectural timer-associated starvation; it is not yet a Windows-compatible workaround.

Alternative GPA fault exit control (`--gpa-fault-exit`): the host advertises extended exit capabilities 0x4c20, including GpaAccessFaultExit (bit 14). Enabling it initially caused an execute-access intercept at the mapped guest entry point with syndrome zero. Explicitly populating the executable allocation using WHvAdviseGpaRange resolved that startup fault. The unchanged timer payload then completed 64 IRQs, 32 foreground iterations and 64 MMIO reads in 4.000003 guest seconds, with 63 reads exceeding 10 ms and maximum latency 77446 us. Changing the GPA fault exit mode therefore does not resolve the starvation on this host. The installed ARM64 SDK does not expose a documented timer-register interception configuration.

Clock property diagnostics: both the partition ProcessorClockFrequency and host clock capability report 19200000 Hz; initial ReferenceTime is zero. The read-only clock-properties probe reproduced 64 IRQs, 32 iterations and 63 slow reads. Explicitly setting the same processor clock frequency before partition setup was rejected with HRESULT 0x80070032 (not supported). No clock-frequency mismatch or supported frequency-setting workaround was established.

### Host-pended PPI27 control

The synthetic `native-irq-probe --host-pended-ppi` uses the existing external-PPI payload with its architectural timer disabled. At stopped-VP MMIO exits, it reads the version-1 local GIC state, verifies PPI27 is enabled and neither asserted, pending nor active, and sets only its SetPending bit using WHvSetVirtualProcessorState. Requests are paced at 62 ms and gated on acknowledgement of the previous interrupt.

Two runs delivered all 64 interrupts, with 25,574 and 23,784 foreground iterations, respectively; neither run had an MMIO read above 10 ms. The immediate architectural-timer control delivered 64 interrupts but completed only 32 foreground iterations and had 63 slow reads. This establishes that host-side software-pended PPI27 delivery works on this host without reproducing the starvation. It does not establish a transparent architectural timer replacement: the experiment depends on frequent MMIO exits, a cooperative synthetic guest, and a disabled architectural timer. Guest deadline changes, masking, idle wakeups and multicore behavior remain unresolved. Do not apply this diagnostic mechanism to Windows as a timer replacement.

The `--refresh-gic` control round-trips unchanged local GIC state after each intercepted foreground MMIO read, leaving architectural timer registers untouched. It completed 64 IRQs, 32 foreground iterations and 63 slow reads (maximum 62557 us). The immediate baseline had identical counts (maximum 64164 us). Restoring unchanged GIC state does not resolve starvation.

The `--no-gic` diagnostic requests the documented ARM64 interrupt-controller None mode with unused fields zeroed. WHvSetupPartition rejects this configuration with WHV_E_INVALID_PARTITION_CONFIG (0x80370304), before guest execution. A subsequent normal GICv3 baseline reproduced 64 IRQs, 32 foreground iterations and 63 slow reads. Userspace GIC replacement is therefore not established as an available workaround on this host.

### Deadline-aware software delivery

The `--deadline-pended-ppi` experiment retains the original polling guest and its timer programming, routes architectural output to unused PPI30, and software-pends PPI27 when the guest counter reaches CVAL with the timer enabled and unmasked. Three runs delivered 64 interrupts and completed 23185, 27318 and 28814 foreground iterations in approximately four seconds, versus 32 in the architectural-delivery control. Slow reads numbered 1, 0 and 0, versus 63 in the control.

The separate `--native-wfi` control delivered 64 interrupts in 4.000104 guest seconds without foreground MMIO. `--deadline-wfi` uses the same WFI payload with software delivery at periodic cancellation exits. Two runs delivered all 64 interrupts without foreground MMIO in 4.014790 and 4.004414 guest seconds, with 259 and 258 cancellations. Sampled lateness ranged from 67809 to 281364 ticks at 19.2 MHz. The requested 2 ms cancellation interval was substantially longer in practice. These experiments establish synthetic idle wakeups, not transparent architectural timer replacement. Guest deadline changes, masking transitions, multicore semantics and Windows compatibility remain unverified.

The `--deadline-wfi-hires` diagnostic uses a private high-resolution Windows waitable timer with a 2 ms period. Two runs delivered all 64 interrupts in approximately 4.003 seconds, with 1864 and 1860 cancellation exits. Sampled lateness ranged from 802 to 37974 counter ticks (approximately 0.042–1.978 ms). This improves sampled delivery precision but increases cancellation overhead substantially. It does not change system-wide timer resolution and is not a production scheduling mechanism.

The `--deadline-wfi-adaptive` diagnostic uses high-resolution one-shot waits based on sampled guest counter deadlines, capped at 65 ms, with short resampling after delivery. Two runs completed all 64 interrupts in approximately four seconds with 186 and 184 cancellation exits, versus 1864 and 1860 for periodic high-resolution cancellation. Sampled lateness was below 2.8 ms. The watchdog can observe stale scheduling hints, and arbitrary guest deadline changes are not intercepted. This remains a synthetic diagnostic only.

Timer-state transition experiment: `--native-timer-states` and `--deadline-timer-states` execute the same payload, holding an expired timer masked and then disabled before programming a fresh deadline. Native controls passed. Software delivery passed 20 of 23 runs; one failed completion validation and two exceeded the execution deadline before the first interrupt. The final ten consecutive trials passed, but the failures were not explained or fixed. Timeout diagnostics now capture stopped VP and GIC state. This experiment does not establish production reliability.

## Guest counter discontinuity

The counter-only diagnostic disables the architectural timer, masks exceptions and executes 4096 intercepted reads while sampling CNTVCT_EL0. Initial single-sample trials failed in 2 of 20 runs, including one without cancellation. Paired-sample trials failed in 4 of 30 runs without cancellation. A subsequent guest arithmetic check independently detected discontinuities in 3 of 40 runs, reporting 20, 14 and 22 anomalies, exactly matching host observations. Guest samples occasionally jumped approximately 371 billion ticks ahead of the host-observed virtual counter before returning to the expected range. At 19.2 MHz this represents approximately 5.4 hours. This establishes guest-visible counter discontinuity even with timer delivery disabled, but does not establish its internal cause or a transparent workaround. The adaptive watchdog now acknowledges cancellation processing before rearming, and software timer completion validation checks elapsed time and delivered interrupt counts. These changes are diagnostic safeguards, not a verified fix.

Explicit ReferenceTime control: setting partition property 0x100b to zero before setup succeeded, but the counter-continuity workload still detected 11 host-observed anomalies and 10 guest-detected anomalies, with zero cancellations and CNTV_CTL disabled. Maximum observed guest/host counter difference was 372743157265 ticks. Explicit zero ReferenceTime is therefore not a workaround.

Calling-thread affinity control: 90 interleaved trials produced failures in 3/30 unrestricted runs, 2/30 runs pinned to logical CPU 0 and 2/30 runs pinned to logical CPU 7. All failures included guest-detected discontinuities. One CPU 7 trial recorded 3919 host-observed and 2785 guest-detected anomalies. Restricting the calling thread does not eliminate the defect and does not guarantee physical placement of the virtual processor.

Counter-only control: 40 interleaved trials of 10 million guest iterations without foreground MMIO produced two failures (guest anomaly counts 2 and 7). The intercepted control failed in 5/40 trials. Successful counter-only runs took approximately 0.54-0.64 seconds. No cancellation exits occurred. Repeated foreground MMIO interception is not necessary for guest-detected discontinuities, but the magnitude and direction of the counter-only anomalies require further measurement.

Register-only anomaly capture: 4/60 counter-only trials failed, with 513, 4, 499 and 540 guest-detected anomalies. Maximum forward deltas were 379999841844, 380170951490, 380231316256 and 380388295696 ticks respectively. Backward-transition iterations numbered 286, 2, 275 and 297. Example consecutive samples: 380177429274, 380177429274, 6478812. At 19.2 MHz these discontinuities represent approximately 5.5 hours. No foreground MMIO or cancellation exits were needed. This rules out ordinary long scheduling pauses as the sole explanation.

CNTVCT initialization experiment: WHP accepted a same-value register write before guest execution. In 100 interleaved trials per mode, initialized counter-only guests failed 11/100 and unmodified controls failed 4/100. All failures reported guest counter discontinuities. Same-value initialization is not a workaround; these observations do not establish that initialization increases the underlying failure probability.

Nonzero CNTVCT initialization: setting 19200000000 ticks before execution successfully changed the guest counter origin to approximately 1000 seconds. Initial 20 trials passed, but a subsequent interleaved comparison failed 7/100 initialized trials versus 9/100 controls. Anomalous absolute counter readings remained approximately 385–387 billion ticks in both groups, despite the 19.2-billion-tick difference in normal guest counter origins. This supports, but does not prove, intermittent virtual counter offset loss. Neither same-value nor nonzero initialization fixes continuity.

### Host-origin initialization

The host registry reports CPU identification value 0x512f0011 (Qualcomm implementer 0x51, part 0x001), consistent with the Oryon X1 CPU family targeted by the Linux KVM CNTVOFF_EL2 erratum workaround. Native ARM64 userspace reads of CNTVCT_EL0 succeeded. Initializing the synthetic guest CNTVCT near the host counter before execution eliminated deadline-coupled starvation in ten alternating comparisons: 43,634–45,337 foreground iterations versus 32 in every default control, with 64 interrupts delivered in approximately four seconds. No initialized run had an MMIO read exceeding 10 ms; each default run had 63. This is a diagnostic workaround for the observed throughput problem, not a validated production timer implementation.

In a separate 30-pair counter-only comparison, the default-origin control failed 4/30 trials with multi-hour discontinuities; the anomalous absolute counter samples closely matched the contemporaneous host counter. Host-origin initialization failed 5/30 trials with much smaller backward transitions, including 1,950–6,654 ticks in the captured examples. Thus the workaround does not guarantee monotonicity. The evidence strongly supports intermittent offset loss, but the actual hardware CNTVOFF value is not exposed by the documented WHP interface and exact zero offset has not been established.

A controlled requested-origin sweep (three trials per configuration) retained normal foreground throughput at host origin and at adjustments of plus or minus 1 ms, producing 43,857–45,723 foreground iterations and zero MMIO reads exceeding 10 ms. An adjustment of minus one second reproduced the default starvation in every trial: 32 foreground iterations and 63 slow reads. All fifteen runs delivered 64 interrupts. This establishes offset-dependent behavior rather than an improvement caused merely by writing the counter register. The precise threshold, residual monotonicity failures and multicore behavior remain unresolved.

An additional 40-pair comparison tested a 2000-tick positive compensation (approximately 104 microseconds). Uncompensated host-origin initialization failed 4/40 trials; compensated initialization failed 1/40. The captured compensated backward transition was 127 ticks (approximately 6.6 microseconds). Compensation reduces the observed magnitude of the residual discontinuity but is not a validated monotonicity workaround. The failure-rate difference requires further replication.

A randomized 120-trial sweep tested eight requested adjustments with 15 trials each. Failure counts were: 0 ticks, 0/15; 1600, 3/15; 1800, 1/15; 2000, 3/15; 2100, 2/15; 2200, 0/15; 2400, 0/15; 2800, 1/15. No fixed adjustment is established as reliable. In particular, the zero-failure groups are too small to establish monotonicity, and uncompensated initialization also passed all 15 trials in this batch. Do not select a production compensation from this sweep.

### Host clocks around a single VP call

The `--clock-*` diagnostics reuse the unmodified `native_counter_no_mmio.bin` payload. The whole 10-million-iteration loop fits between the final `W` newline and the first `P` of `PASS`, in **one** `WHvRunVirtualProcessor` call. There are 13 calls total including initialization and serial output. No foreground MMIO, cancellation or timer interrupt occurs in the measured loop. This does not exclude internal hypervisor exits or host preemption.

The probe samples QPC, `QueryUnbiasedInterruptTimePrecise` and host `CNTVCT_EL0` around each call, comparing elapsed durations for the loop in microseconds, not comparing epochs. These are distinct observations, not necessarily independent hardware clocks. The guest counts backward steps and forward gaps over 1,920,000 ticks (100 ms on this machine) internally. Matching endpoint durations cannot establish monotonicity between the endpoints.

| Initialization | Runs with guest reversals | Median absolute pre-loop offset midpoint (ticks) |
|---|---:|---:|
| `--clock-default`: no counter write | 2/32 | 537478891848 |
| `--clock-early`: initialize before worker startup | 1/32 | 3385 |
| `--clock-entry`: initialize just before first VP run | 2/32 | 817.75 |
| `--clock-calibrate`: entry plus bounded feedback at the last startup marker | 0/32 | 4.75 |

The randomized sequence (seed 42) was paused after 66 records to fix console windows, then continued from the next trial/mode without rerunning earlier results. Across 128 loops the largest spread between host duration readings was 2 µs. In one default run the guest recorded a 539,120,922,631-tick forward delta and four backward-transition iterations within a call that all three host measurements timed at 962,985 µs. Thus a long pause **between** VP calls is not required. These measurements do not distinguish an implementation error from silicon behavior.

Calibration uses at most four writes before the first timer read in this disposable payload. It estimates host minus WHP counter from host samples bracketing a stopped-VP register query. A small midpoint is not proof of a zero offset: the median bracket width in that arm was 382.5 ticks. Do not change time after arbitrary guest code has started using it. Neither QEMU nor the normal launcher uses this calibration.

```powershell
cargo build --release --offline --target-dir target/timer-lab
python tools/compare_counter_clocks.py --morph target/timer-lab/release/morph.exe --rounds 32 --out target/timer-lab/clock-run.jsonl
```

Use a new output path each time. The runner starts one windowless diagnostic at a time, records each result before continuing, returns nonzero on observed discontinuities and aborts on unexpected probe failures. `--pair` compares just entry and calibration. Keep raw traces local.

A follow-up `--pair --rounds 80 --seed 31415` produced backward steps in **6/80 entry runs and 3/80 calibrated runs**. Median absolute pre-loop midpoints were 849.25 and 4.25 ticks respectively. The three failed calibrated runs had 445, 571 and 3 iterations with backward steps. Their last anomalous triplets showed reversals of 63, 62 and 62 ticks (about 3.2–3.3 µs), not necessarily the worst step in each run. Maximum spread among host elapsed readings was 4 µs. Even a near-zero estimated midpoint does not guarantee a monotonic clock. The initial 0/32 result did not hold up; these samples do not establish a reliable failure-rate reduction.

### In-guest clock reference check

The separate `--bracket-default`, `--bracket-entry` and `--bracket-calibrate` probes test whether the guest can estimate the residual offset more precisely than the stopped-VP API query. Each captures `CNTPCT_EL0`, `CNTVCT_EL0`, `CNTPCT_EL0` in order with ISBs, saving registers at loop entry, after the last detected anomaly (if present) and at completion. The anomaly snapshot is taken **after** detection and cannot identify the exact moment of a reversal. This uses a separate payload; the original counter workloads and timer delivery remain unchanged.

On this host all 12 trials (four per mode) returned **zero** for both guest-visible physical counter samples at both endpoints, while virtual time advanced. The diagnostic rejects a reference that does not advance. These failures mean the guest physical counter was unusable as a reference on this configuration, not that host physical time stopped or that all 12 runs had virtual clock regressions. This test does not program the physical timer or modify Windows ACPI tables.

### Two-vCPU clock ordering

`native-dual-clock` creates a disposable WHP partition with two VPs, one RX code page and one RW mailbox page. Both VPs stop at startup markers before any counter reads. After initialization, two host threads run the guest concurrently. The VPs take 250,000 turns each, publishing a timestamp followed by a release store of the next turn number. The peer waits with an acquire load, reads that timestamp and executes DSB/ISB before sampling CNTVCT. Each VP counts strict regressions against both its own previous sample and its peer's published sample. Equal timestamps are allowed. The first zero sentinel isn't a handoff. There are 499,999 ordered handoffs and no foreground MMIO during that loop. The host checks both processor IDs, final turn numbers, last handoff, clock rates and elapsed times. The workload is bounded by a six-second cancellation watchdog and a 13-second outer process timeout in the runner.

Initializing VP0 alone is **not** a partition-wide clock change. The `--primary-only` negative control had 250,000 peer reversals on VP1 in a single trial, despite zero local reversals on either VP. Do not remove the one-vCPU restriction on the experimental QEMU build.

First interleaved comparison (seed 3481, 16 fresh partitions per mode; paused after 47 records for host RAM, resumed at the next scheduled trial):

| Mode | Counter initialization | Runs with local reversal | Runs with peer reversal |
|---|---|---:|---:|
| `--default` | No writes | 2 | 2 |
| `--entry` | Separate host sample just before each VP's first run | 0 | 16 |
| `--common` | Same value to both before either runs | 4 | 4 |
| `--frozen` | Same value to both with partition time suspended after both markers | 0 | 0 |
| `--calibrate` | Separate midpoint calibration after both markers | 0 | 1 |

The apparent 0/16 result did not hold up. With seed 118, `frozen` failed 2/32 and `calibrate` failed 4/32. With seed 370, `frozen` failed 4/32 and `shared-calibrate` failed 3/32. Shared calibration repeats the frozen write with a common correction derived from VP0's measured midpoint (at most four passes). **All three shared-calibration failures were invisible to local-only checks.** The largest observed peer reversal in that arm was 14 ticks (~0.73 µs at 19.2 MHz), compared with 878 ticks in its frozen control. This is neither a guaranteed bound nor proof of improvement across hosts. No production path adjusts time, and no Windows SMP, idle wakeup or interrupt behavior is tested by this probe.

```powershell
python tools/compare_dual_clocks.py --morph target/timer-lab/release/morph.exe --rounds 32 --seed 370 --modes frozen shared-calibrate --out target/timer-lab/dual-local.jsonl
```

The runner requires a new output path, uses windowless child processes, stops before the next trial below 1200 MiB available RAM and exits nonzero if any trial fails. Do not run it alongside other guests. The original interleaved batch checked for guest time outrunning host time; the subsequent batches also rejected a guest lag exceeding 100 ms. All reported failures involved actual timestamp reversals.

### Concurrent architectural timer wakeups

`native-dual-clock --irq-default`, `--irq-frozen` and `--irq-shared` use the default, frozen common and shared-calibrated clock origins respectively. Both guest CPUs configure their own GIC redistributors, stop at a startup marker, then run concurrently. Each independently programs absolute CNTV deadlines at 62.5 ms intervals and waits with WFI. The guest rejects unexpected interrupt IDs and counter samples earlier than the current deadline. The host checks identity, completion, 64 PPI27 deliveries per VP, clock frequency, elapsed time and maximum measured lateness below one period. The six-second watchdog is still active.

Three runs per mode passed on Snapdragon X: 9/9 trials, 1,152 guest acknowledgements total, approximately four seconds per run. Maximum sampled handler lateness was 30,051 ticks (~1.57 ms at 19.2 MHz). This tests idle wakeups, **not** cross-VP clock ordering, concurrent foreground MMIO, Windows SMP boot or restart safety. The original `sp804-host-origin` build remains single-vCPU.

### Concurrent timer delivery with intercepted reads

The `native-dual-clock --mmio-default`, `--mmio-frozen` and `--mmio-shared` modes use the same timer schedule as the idle test, replacing WFI with a 32-bit synthetic UART status read and a guest-side check for the expected value. Each VP emulates only the exact load PC, address, size, direction and destination register. The guest can be interrupted between incrementing its loop count and issuing the next read. The controller accepts a one-iteration difference there, not missing IRQs. PASS indicates validated completion, **not** adequate throughput.

Four cold partitions per mode on Snapdragon X (one initial comparison and three interleaved repeats) each completed in about four seconds. All 12 trials delivered 64 architectural timer IRQs per VP. Ranges are per VP, not aggregate:

| Origin | Intercepted reads per VP | Runs returning a read after >10 ms per VP | Longest read run |
|---|---:|---:|---:|
| Default | 64 | 63 | 66,337 µs |
| Frozen common | 105,572–132,224 | 0 | 3,076 µs |
| Shared calibration | 113,375–134,296 | 0 | 4,165 µs |

Both common-origin modes avoided the one-read-per-interrupt pattern in this synthetic workload. The test does not check timestamp ordering between CPUs. Earlier mailbox tests caught regressions in both modes, so these results do not justify enabling two-vCPU Windows boots in the experimental launcher.

### Windows ARM64 suspend/resume comparison

The [VirtualBox ARM64 backend](https://github.com/VirtualBox/virtualbox/blob/c57fed7e5554199090d6145b48cc9d1e75e20c3d/src/VBox/VMM/VMMR3/target-armv8/NEMR3Native-win-armv8.cpp#L2088-L2167) uses a common paused counter on resume and [restores timer registers](https://github.com/VirtualBox/virtualbox/blob/c57fed7e5554199090d6145b48cc9d1e75e20c3d/src/VBox/VMM/VMMR3/target-armv8/NEMR3Native-win-armv8.cpp#L2721-L2734) before execution. This is a timekeeping technique, not a documented Oryon fix. MORPH independently tests that API sequence: stop both VPs, freeze partition time, sample VP0 CNTVCT, save each timer's writable control bits and compare value, set both counters to VP0's paused value, resume partition time, restore and verify each timer before running either VP. It does not write the read-only ISTATUS bit.

`tools/compare_dual_clocks.py --modes resume shared-resume shared-calibrate --rounds 20 --seed 465` (supply `--morph` and a fresh `--out` as above) detected peer reversals in 1/20, 1/20, and 4/20 runs respectively. Largest reversals were 660,688,246,448 ticks for resume alone, 2,032 after shared calibration plus resume and 19 for shared calibration alone. No approach established monotonicity. Pausing moves the guest clock away from the running host counter.

`--mmio-armed` and `--mmio-shared-armed` additionally stop both VPs at their first load *after* the guest programmed the timer. They require enabled, unmasked future deadlines matching the guest's x17, and verify both configurations after resume. The barrier load counts toward throughput but is excluded from latency statistics. One trial each delivered all 64 interrupts per VP. Resume alone still produced just 64 reads per VP with 63 slow calls each. Shared calibration before the pause produced 115,986 and 115,632 reads with zero slow calls. No guest disk, OS, or real VM suspend/restore was involved.

### Host/guest timestamp exchange before dual-VP workloads

The stopped-VP register API alone has a wide sampling window. Instead, `--exchange` temporarily pairs the host with each synthetic VP through the private two-word mailbox. For each of 1,024 exchanges the host samples its architectural counter before publishing the turn and after acquiring the guest's response. Subtracting the guest sample from both readings gives an interval for host minus guest ticks, assuming a constant offset during sampling. Intersect the intervals, checking for host regression, guest regression and an empty intersection. The host restores the scratch registers and clears the mailbox before the actual test. This is an opt-in synthetic diagnostic, not code to run in a Windows guest.

`--exchange-gated` permits the measured workload only when **both** VPs have a zero-containing interval no wider than one tick. It attempts at most 64 shared origins before rejecting the partition. Inconsistent samples cause immediate rejection. `--timed-gate` additionally schedules resume near a fixed target after both writes, and can collect up to three more groups at an unchanged origin to narrow a wide interval. The short bounded spin is for calibration only, not continuous polling. A one-tick bracket does not prove hardware `CNTVOFF_EL2` is zero, and even consistent samples cannot guarantee future ordering.

| Test | Partitions | Rejected before workload | Workload failures / admitted |
|---|---:|---:|---:|
| Shared calibration control (seed 810) | 48 | 0 | 2 / 48 |
| Exchange gate (seed 810) | 48 | 28 | 0 / 20 |
| Exchange gate (seed 2190) | 32 | 24 | 0 / 8 |
| Timed gate (seed 2190) | 32 | 4 | 0 / 28 |
| Timed gate plus adjacent reads (seed 2720) | 32 | 1 | 0 / 31 |

`--timed-pairs` checks 499,999 ordered inter-CPU handoffs, then runs ten million pairs of ISB-separated local reads on **each** VP without recalibrating between workloads. In the last batch one preflight detected inconsistent samples. Across the other 31 runs no regressions were detected in 15,499,969 handoffs or 620 million local pairs. Results are conditional on passing preflight; the runner deliberately returns nonzero even if only preflight failed.

```powershell
python tools/compare_dual_clocks.py --morph target/timer-lab/release/morph.exe --out target/timer-lab/new-pairs.jsonl --rounds 32 --seed 2720 --modes timed-pairs
```

Separate `--irq-timed` and `--mmio-timed` tests each admitted 5/6 partitions. One idle preflight could not narrow the interval; one MMIO preflight detected inconsistent samples. All ten admitted runs delivered 64 interrupts per VP. MMIO runs completed 84,395–88,160 reads per VP with no reads over 10 ms. These modes use a separate temporary RX page for the exchange code. They do not test an installed OS, migration, or timekeeping after a real VM reset. The separate two-VP QEMU experiment below uses a startup check, not a change to the single-VP build.

### Repeated handoffs in one partition

`--timed-soak` gates once and runs 31 bursts of 250,000 turns per VP, with a one-second host sleep between bursts. Both VPs exit at each boundary. Only the PC and remaining loop count are reset: prior timestamps, cumulative counters, mailbox and turn numbers carry over. No clock rewrites or partition-time suspension occur after preflight. Each checkpoint checks ordering and cumulative guest elapsed time against host wall time (100 ms tolerance). The watchdog is 60 seconds; the runner timeout is 68 seconds.

```text
python tools/compare_dual_clocks.py --morph target/timer-lab/release/morph.exe --out target/timer-lab/new-soak.jsonl --rounds 1 --modes timed-soak
```

Two Snapdragon X runs admitted on attempts 5 and 24 completed 15,499,999 ordered handoffs each in 47.590 s and 53.558 s respectively. Neither detected a local or peer regression. Final VP elapsed times were 47.590014/47.589948 s and 53.558782/53.558710 s. This probes discontinuities across repeated exits and idle gaps in one synthetic partition, not guest reset, sustained Windows execution or unobserved instants between samples.

### Experimental QEMU dual-VP clock gate

`sp804-dual-gate` is a separate QEMU lab build, not a replacement for `sp804-host-origin`. It runs only with `MORPH_EXPERIMENTAL_DUAL_GATE=1` and requires two VPs with no additional CPU slots. Use `tools/launcher_smoke.py --dual-gate --cpus 2` with the pinned files below and the same private, bounded WinPE configuration and local references described in the Windows cold-boot comparison. Do not combine with `--host-origin`, TCG or DiskPart. The controller removes inherited clock flags, checks the acceptance and cleanup markers before keyboard input and after shutdown, and rejects WHPX register failures. After matching the guest `ver` response it issues the fixed read-only `set number` command. Check the resulting `NUMBER_OF_PROCESSORS` visually; neither the preflight nor QMP inventory proves guest SMP.

The patch creates both VPs in the target partition **before** QEMU installs the machine memory listener. It maps only a private 4 KiB RX mailbox program (generated from the Rust diagnostic) and a 4 KiB RW data page. The guest and host exchange 1,024 samples per batch. Both VPs must independently produce zero-containing, at-most-one-tick brackets for the same clock initialization within 64 attempts and the time budget. A conflicting sample aborts startup. Afterward QEMU unmaps the scratch pages, restores the touched guest registers (except the intended clock and redistributor configuration), and reuses the VPs. This is a bounded startup observation, not continuous monitoring. Use it only for disposable cold boots with `-no-reboot`, not migration, reset or saved state.

The first build (49131512005) reached UEFI but QEMU tried to set redistributor bases again after the first VP execution. WHP rejected the writes with `STATUS_HV_INVALID_VP_STATE` (`0xc0350015`). The corrected [run 49135284492](https://github.com/Dummy-pixel-hash/morph/actions/runs/49135284492) at `b43e766` reads back each previously configured address at GIC realization and fails if it differs from QEMU's expected address. The ordinary initialization path still writes the register when the gate is disabled.

| SHA-256 pin | Value |
|---|---|
| CI artifact ZIP | `fe68da2992e443cc62e768e796fdfb4a78f86923df034b2d6030e6ec0297b8a1` |
| QEMU SHA256SUMS | `93870d3ca198157636f23438a27ffd59d5e4794f6e0bb7d97794a58f37c6e0c5` |
| qemu-system-aarch64.exe | `eed8906e814e8737834ef7b4616c950d9bbbcf3fe9c1ab9ba504d24284408a2d` |

Verified the ZIP digest against GitHub Actions, the pinned QEMU source commit, ARM64 PE architecture and all 17 executable/DLL hashes. Four 256 MiB no-media firmware probes on the corrected build produced three accepted boots (attempts 46, 13 and 61), each reaching `BdsDxe` without the register error. One incomplete/inconsistent VP0 probe was rejected before firmware startup. A one-VP negative control was also rejected as intended. These firmware trials did not run Windows.

The first Windows ARM64 cold boot with the corrected build used a fresh private 256 MiB NVMe disk, the pinned SP804 pflash pair, a read-only installer, two WHPX VPs, 2048 MiB RAM, a 3072 MiB process-tree commit cap, no network and a 210-second budget. Preflight passed on calibration attempt 19. The ready Setup frame matched at **46.1 s**, the command prompt at 52.9 s and `ver` at 57.5 s. At 64.4 s visual review of the WinPE console confirmed `Microsoft Windows [Version 10.0.26100.9457]` and `NUMBER_OF_PROCESSORS=2`. The controller deliberately leaves automated processor verification false. Eight trace samples showed a minimum of 2079 MiB available host RAM and two private disk reads totaling 1024 bytes, no writes. QMP shutdown succeeded; no guest process remained. This is one successful boot with guest-visible CPU enumeration, not evidence of sustained SMP correctness, installation or a reliable speedup ratio.

A second cold boot with the same settings and another fresh disk admitted on attempt 10. Setup matched at **46.2 s**, prompt at 53.1 s and `ver` at 57.7 s. At 64.6 s the captured console again showed version `10.0.26100.9457` and `NUMBER_OF_PROCESSORS=2` on visual review. Minimum sampled available RAM was 1288 MiB. The private disk again had two reads totaling 1024 bytes and no writes. QMP quit succeeded and no guest or controller remained. Both Setup times are first matching captures, sampled roughly 15 seconds apart.

### Upstream context

[Linux KVM commit 0bc9a9e](https://github.com/torvalds/linux/commit/0bc9a9e85fcf4ffb69846b961273fde4eb0d03ab) reports a virtual timer interrupt storm with nonzero `CNTVOFF_EL2` on Qualcomm X1E under VHE. KVM forces the hardware offset to zero, trapping and emulating guest timer/counter accesses with FEAT_ECV. That is **not** what MORPH does. The [public WHP register interface](https://github.com/microsoft/win32metadata/blob/main/generation/WinSDK/RecompiledIdlHeaders/um/WinHvPlatformDefs.h) exposes `CntvctEl0`, not direct `CNTVOFF_EL2` control. Setting the guest counter near the host's cannot guarantee zero offset, and the Linux report does not identify the internal cause of the Windows behavior.

## Windows cold-boot comparison

[QEMU lab run 49107110975](https://github.com/Dummy-pixel-hash/morph/actions/runs/49107110975) at MORPH `fcbf34a`, variant `sp804-host-origin`, pinned QEMU `20c0565dea3cafee2ac9f1e9e28b4ee2b1df7746`. The same executable supports both arms. No MMIO batching or profiler patch in this variant. The experimental code writes `WHvArm64RegisterCntvctEl0` once just before the first VP run. Firmware uses SP804 only until ExitBootServices; Windows retains the architectural timer. No timer masking or software PPI injection by the launcher.

| SHA-256 pin | Value |
|---|---|
| QEMU SHA256SUMS | `8f6a146ef6b0db15d2a9a458057f6f9ac53c7f71cd6e833fee2473344e860302` |
| qemu-system-aarch64.exe | `db513c4633f02cf3f67884fe19a5c8cab9ff4be8e63903ba2b7736c6a94c4f6d` |
| SP804 pflash code, run 49072788418 | `fe930c846f0b2124fb532a35feeaca4760b782055cc8dc8844921e3a437d2197` |
| Pristine variables | `b3b855c5a80310168051164986855692d1bdb06e67619856177965cd87c6774f` |

Each run used a new managed VM with a fresh variables copy, 256 MiB preallocated raw NVMe disk, read-only Windows ARM64 ISO, WHPX, one vCPU, 2048 MiB guest RAM, 3072 MiB process-tree commit limit and no guest network. Setup time means the first exact ready-screen match, not the first visible window. Captures during setup are approximately 15 seconds apart.

The first enabled run showed the Setup window still loading at 61.3 s. The ready screen matched at 76.3 s, the command prompt at 83.2 s, and `ver` at 87.8 s. Visual inspection confirmed Windows version `10.0.26100.9457`. Only after visually reviewing the `DISKPART>` prompt did the tester approve the exact frame for `list disk`. At 153.2 s the result showed **Disk 0, Online, 256 MB, 256 MB free**. This includes manual review time. Sampled private disk activity: two reads totaling 1024 bytes, no writes. The device was the only guest hard disk. This verifies recognition in WinPE, not formatting, write persistence or installation. Clean QMP shutdown was confirmed.

| Run order | Host origin | Ready Setup | Prompt | Version | Minimum sampled available host RAM |
|---|---|---:|---:|---:|---:|
| 1 | on | 76.3 s | 83.2 s | 87.8 s | 626 MiB |
| 2 | off | no match within 150 s | — | — | 3451 MiB |
| 3 | on | 61.1 s | 67.9 s | 72.5 s | 1922 MiB |

The control still showed TianoCore at the last capture (136.8 s); it timed out before Setup, not necessarily permanently. Its sampled ISO reads stopped increasing at 642406400 bytes and the disk had no sampled I/O. The repeat enabled run stopped after matching `ver` and shut down cleanly. Each enabled log contained exactly one initialization marker; the control had none. No launcher or QEMU remained after the trials. First-run available memory came close to the 512 MiB emergency threshold. These are three observations, not a speedup ratio or a reliability guarantee.

For repeats, use `tools/launcher_smoke.py` with `--host-origin on` or `--host-origin off`, `--cpus 1 --memory-mib 2048 --private-disk --verify-lock --trace-io`, the same hash-pinned experimental package and flash pair, a fresh capture directory, `--boot-seconds` and local Setup/prompt/version references. The controller strips any inherited origin flag and enables it only for `on`. It checks the marker and records matched times in `acceptance.json` after successful QMP shutdown. Runs 1 and 2 used the equivalent child environment directly, with manual log checks. For `--diskpart`, also pass `--allow-reviewed-frames`; approve only the exact visually verified `DISKPART>` frame under `diskpart-start`. Inspect the result manually. Do not use this clock experiment for persistent workloads, migration or multi-vCPU guests.

## Attributing slow WHPX MMIO exits by region

Use an explicit `sp804-dual-profile` or `sp804-dual-network-profile-d3d11` QEMU lab build containing `tools/patch_whpx_profile.py`. The Python controller's `--profile` option alone does not enable WHPX exit counters. The profiler changes no timer delivery or guest clocks. It writes one aggregate line per vCPU after at least five seconds, on an exit; it does not record individual exits, guest addresses or contents. Unfinished windows are not emitted.

For the pinned MORPH `virt` machine, `tools/patch_sp804_qemu.py` places SP804 at `0x090d0000`, and QEMU's `hw/timer/arm_timer.c` declares a `0x1000`-byte MMIO region. Only that half-open 4 KiB range is `sp804`; the rest of the low peripheral bucket is `platform_other`. This classification is specific to that machine, not a test for whether the architectural timer is running.

Run `py -3.14 -B tools/summarize_whpx_profile.py <launcher-stderr.log>` on one private log per process. In `regions`, alongside `reads` and `writes`:

- `runs_10ms_or_more` counts VP calls lasting at least 10 ms **before returning** with an MMIO exit to that region. Guest execution, waits and host scheduling can contribute; the destination region need not have caused the delay.
- `handles_10ms_or_more` counts intervals lasting at least 10 ms **after the VP call returns**, through QEMU's exit path and PC update. This includes scheduling delays and is not time spent solely in device emulation. The two counts are independent, not matched events.

A zero means no such event in the reported windows. Older logs retain the combined `platform` count and lack regional timing fields; they cannot show zero SP804 activity. Do not combine profile formats in one log. SP804 is used by the matching firmware; the counts do not identify boot phases or establish a Windows timer fault. No live measurements from this extension are available here.
