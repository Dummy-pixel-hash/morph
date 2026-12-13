# ARM64 WHP: intercepted MMIO throughput collapses with architectural virtual timer interrupts

## Environment

- Snapdragon X ARM64 host
- Windows 11 Home Single Language, build 26300
- WinHvPlatform.dll 10.0.26100.10248
- Native ARM64 Rust executable, Windows Hypervisor Platform enabled

## Reproduce

Clone https://github.com/Dummy-pixel-hash/morph and check out commit `072c728`. With an ARM64 Windows Rust toolchain:

```powershell
cargo build --release --target aarch64-pc-windows-msvc
$exe = '.\target\aarch64-pc-windows-msvc\release\morph.exe'
& $exe native-irq-probe --batched
& $exe native-irq-probe --host-pended-ppi
& $exe native-irq-probe --one-then-poll
```

The probes allocate an isolated synthetic single-vCPU partition and run embedded bare-metal AArch64 code. No QEMU, firmware, guest disk, Windows ISO or network is needed. Execution is bounded by a watchdog and exit-count limit.

## Observed behavior

The architectural virtual timer is programmed with a 62.5 ms periodic interval. Foreground code repeatedly reads two unmapped synthetic UART registers. The host emulates each read and advances the guest PC using WHvSetVirtualProcessorRegisters.

| Control | Delivered IRQs | Foreground iterations | MMIO reads above 10 ms |
|---|---:|---:|---:|
| Architectural timer | 64 | 32 | 63 |
| Host-pended PPI27, architectural timer disabled | 64 | 25574 | 0 |
| Repeat host-pended PPI27 | 64 | 23784 | 0 |

The architectural timer run takes approximately four seconds. Changing its first deadline to one second increases the second MMIO exit latency to approximately one second, even though the first read completes in 14 microseconds before any IRQ delivery. Subsequent delayed exits track the periodic deadline.

## Expected behavior

A runnable guest should continue executing foreground instructions and exiting for intercepted memory accesses between timer interrupts, without throughput becoming limited to approximately one intercepted access per timer period.

## Controls already tested

Changing interrupt acknowledgement order, restoring unchanged local GIC state, atomically restoring timer registers with the emulated MMIO result, partition clock suspend/resume, and enabling the alternate GPA fault exit mode did not resolve the behavior. Disabling the architectural timer after one interrupt restored foreground MMIO throughput. Software-pending PPI27 through the documented local GIC state API also avoided the starvation in a cooperative synthetic guest.

The internal cause is unknown. These results do not establish a supported transparent architectural timer replacement or prove that the same mechanism causes every observed Windows boot delay.

## Questions for WHP maintainers

- Is this deadline-coupled MMIO exit behavior expected on ARM64 WHP?
- Is there a supported partition configuration or register synchronization sequence that avoids it?
- Is a fix available in a newer host hypervisor build?

Additional measurements and payload variants: [native timer investigation](native-timer-investigation.md).

## Additional guest-visible counter defect

Checkout 1109df2 or later and run `native-irq-probe --counter-continuity` repeatedly. In 40 trials, three detected guest counter discontinuities despite the architectural timer being disabled and no cancellation exits. Independent guest arithmetic reported 20, 14 and 22 anomalies, matching host observations. The virtual counter occasionally jumped approximately 5.4 hours ahead before returning to its expected range. Consecutive ISB-separated counter reads could disagree. The cause remains unknown; the measurements are consistent with, but do not prove, intermittent virtual counter offset loss. Is there a supported way to diagnose or prevent this behavior?

The stronger counter-only reproducer is `native-irq-probe --counter-no-mmio`. Four of 60 instrumented trials recorded multi-hour forward and backward jumps entirely within guest registers, without foreground MMIO or cancellation exits. Example consecutive samples: 380177429274, 380177429274, 6478812. The timer was disabled throughout the sampling loop.
