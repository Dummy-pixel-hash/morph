# ARM64 boot lab — 2026-12-13

These are historical installer experiments. For the later installed Windows guest and browser session, see the [desktop proof of concept](proof-of-concept.md).

Host: Snapdragon X, native Windows ARM64 build 26300, 16 GB installed RAM. WHPX partition and virtual CPU creation succeeded in MORPH doctor. The guest ISO was an existing local Windows ARM64 ISO; no Windows binaries are distributed here.

Portable QEMU builds retrieved from https://qemu.weilnetz.de/aarch64/ (2026-12-11 development build 11.1.94 and 2026-08-11 stable 11.1.0). Both installer SHA-512 values matched publisher checksums. The installers were extracted into `%LOCALAPPDATA%\MORPH`, not installed globally.

| Trial | Result |
| --- | --- |
| 11.1.94 WHPX, 2 vCPU, 2 GiB, ramfb, GICv3/MSI GICv2m | UEFI started; repeated PC in firmware around fw_cfg DMA. No Windows UI. |
| 11.1.94 WHPX, DMA disabled, virtio GPU | UEFI started; inactive display, no Windows UI. |
| 11.1.94 TCG, 2 vCPU, 2 GiB, ramfb, USB ISO | Windows 11 Setup and Shift+F10 command prompt reached. `Microsoft Windows [Version 10.0.26100.9457]`, `X:\sources>`. |
| 11.1.0 WHPX, pflash or -bios | Firmware progressed but no guest UI during observed window. |
| 11.1.94 WHPX, 1 vCPU, highmem=off, copied initialized UEFI variables | Advanced farther in UEFI; accelerated Windows boot not yet verified. |

Verified WinPE screenshot: `%LOCALAPPDATA%\MORPH\arm64-boot-test\verified-winpe.png`. The TCG VM used roughly 2.8 GiB resident memory at setup despite 2 GiB guest allocation; host free memory fell below 0.5 GiB. TCG was stopped after capturing evidence. Avoid running two VMs simultaneously.

No Windows disk was installed; TPM/Secure Boot support remains to be validated. No host security setting was modified. No claim of near-native performance is made. The [AQEMU ARM64 guide](https://chronic8000.github.io/aqemu/docs/guest-os-windows-11-arm.html) warns of host crashes with `-cpu host` on some Insider builds, so this lab used `-cpu max` instead.

## Upstream research and next discriminating experiments

- [QEMU WHPX documentation](https://www.qemu.org/docs/master/system/whpx.html): ARM64 requires a sufficiently updated Windows host; the reference uses a linear ramfb display and NEC xHCI. Virtio GPU is not a suitable substitute for the Windows UEFI framebuffer. Host build 26300.10248 exceeds the documented minimum, so that minimum alone does not explain the failure.
- [AQEMU ARM64 guide](https://chronic8000.github.io/aqemu/docs/guest-os-windows-11-arm.html): recommends max CPU, GICv3 with GICv2m MSI under WHPX, and private UEFI variables. Avoid changing to host CPU on this machine given reported crashes.
- [ARM WHPX upstream patch series](https://patchew.org/QEMU/20260205152432.78208-1-mohamed%40unpredictable.fr/): ARM backend reached upstream in 2026; not all firmware paths were functional in the initial implementation.
- [ARM physical-address-width fix](https://www.mail-archive.com/qemu-devel%40nongnu.org/msg1227112.html) and [ARM partition-reset fix](https://lore-kernel.gnuweeb.org/qemu-devel/87ik27i1vx.fsf@draig.linaro.org/T/): demonstrate recent backend maturity issues, but neither is established as the cause of this cold-boot failure.
- The same ISO reached WinPE in TCG. Repeated WHPX PCs during UEFI and the fw_cfg DMA observation support investigation of firmware/MMIO, CPU state or interrupt delivery. None of these is yet proven causal. Missing TPM is a separate installation requirement, not a demonstrated cause of the pre-boot stall.

Next: isolate firmware-only WHPX boot, then add USB controller, ISO and display one at a time. Compare QEMU's documented NEC xHCI to qemu-xhci; retain matching firmware and NVRAM for each run. Capture serial, guest PC and display at bounded intervals. Do not run multiple guests or disable host security mitigations to force progress.

### Firmware-only WHPX follow-up

With QEMU 11.1.94, one vCPU, 2 GiB, ramfb and no USB controller, ISO, network or disk, firmware reported `ArmTrngLib could not be correctly initialized`, followed by EFI image start failures (`Unsupported`, `Not Found`). Three samples five seconds apart showed changing PCs and resident memory of 215–217 MiB. This rules out a complete CPU freeze during that observation window, but does not establish a successful firmware boot or a root cause. The VM was terminated after collecting the samples. Next compare the same minimal machine with TCG and extend the observation window to distinguish slow firmware progress from a permanent stall.

### Controlled 256 MiB firmware comparison

Using the same development QEMU, firmware, fresh NVRAM, one vCPU, GICv3, GICv2m MSI, highmem=off and ramfb, with no boot media:

- WHPX: serial output increased from 202 bytes at 5 seconds to 466 bytes at 35 seconds, with changing guest PCs. Boot manager arrival was not observed within 45 seconds.
- TCG: reached the UEFI `No bootable option or device was found` message by 10 seconds, then waited for input.
- Both emitted RNG initialization, EFI image-load and missing TPM warnings. These warnings alone therefore cannot explain the WHPX-specific delay.
- Disabling fw_cfg DMA while retaining ramfb is an invalid QEMU configuration. The attempted test exited before guest boot; it is not evidence about DMA performance.
- Available host RAM fell below 350 MiB during this investigation, making timing comparisons potentially confounded by paging. Results are preliminary, not a performance benchmark.

The next controlled comparison will omit ramfb in both runs, vary DMA alone, avoid register polling where possible, and use adequate host memory headroom. The diagnostic script is `tools/firmware_probe.py`.

### DMA isolation and extended observation

With ramfb omitted and register polling disabled, WHPX with DMA enabled produced 552 serial bytes in 60 seconds; DMA disabled produced only 202 bytes and no further serial output after five seconds. These single runs suggest disabling DMA does not improve this firmware path. With ramfb restored and DMA enabled, a 180-second WHPX run stopped emitting serial output at 500 bytes around 50 seconds, while available host RAM remained above 2.7 GiB. Boot-manager arrival was not confirmed. Screen captures and matched USB-controller experiments are needed to distinguish silent execution from a stall.

Upstream `target/arm/whpx/whpx-all.c` handles intercepted MMIO via guest register accesses and address-space reads/writes. High exit overhead is a hypothesis requiring measurement; source inspection alone does not establish causality.

### Bare-metal execution verified

A 216-byte AArch64 payload generated by `tools/make_payload.py` was loaded at GPA 0x40200000, bypassing UEFI. Both WHPX and TCG produced all serial markers and PASS within the first 0.2-second sample, using 128 MiB of guest RAM and one vCPU. This independently validates basic native execution, a RAM round trip, UART MMIO writes and an advancing virtual counter. Subsequent bare-metal tests verified masked virtual timer expiration and a single virtual timer interrupt (PPI 27) delivered through GICv3, waking the guest from WFI. Both WHPX and TCG passed. Eight consecutive virtual timer interrupts also passed under both accelerators, including while continuously polling UARTFR and UARTCR with load barriers. Sustained timer accuracy, firmware-specific interrupt behavior and Windows compatibility remain unverified.

The direct BIOS-loading experiment still produced identical black framebuffer captures and stopped emitting serial output. Register samples repeatedly showed PC 0x46693DD0 after approximately 50 seconds, with occasional register changes. A subsequent disassembly identified the repeated PC as `dmb ld`, immediately following `ldr w0, [x0]` in a conventional MMIO read helper. The UART flag register returned 0x90 when inspected from the monitor. This suggests further investigation of device polling and the calling function, rather than establishing a memory-barrier failure.

### MMIO and timer stress isolation

Serial input injection, disabling the serial backend, direct BIOS loading and a two-vCPU expanded-memory-layout trial did not establish successful firmware boot. The stable QEMU package progressed more slowly than the development build in the observed runs.

Repeated virtual timer interrupts passed with both early and late EOI, including UART-heavy callbacks. In the quiet, light-callback absolute-timer workload, the WHPX foreground UART loop completed one iteration versus approximately 3.6 million under TCG; replacing foreground MMIO with a pure CPU loop allowed approximately 867,000 WHPX iterations. This demonstrates starvation in this synthetic workload, not definitive causation of the firmware stall.

A fixed 4,096-iteration benchmark (`tools/make_mmio_benchmark.py`) measured two UART register reads per iteration with load barriers, using the guest architectural counter. TCG took 1.089 ms and WHPX took 297.634 ms. The corresponding RAM workload took 0.087 ms and 1.250 ms respectively. These single-run measurements are preliminary; guest counter timing and host scheduling require further validation. No host security mitigations were disabled.

### Further interrupt isolation

Debian EDK2 2022.11 and 2025.02 firmware images reached their shell under TCG but did not reach it within 100–120 seconds under WHPX. The 2025 release stopped partway through the same console escape sequence as the bundled firmware. These older releases are diagnostic controls, not production firmware recommendations.

With interrupt-handler serial output removed, relative and absolute timer rearming both exhibited severe foreground MMIO starvation. At a 62.5 ms timer interval, the no-callback workload delivered 64 interrupts in approximately four guest seconds, but completed only 32 foreground iterations under WHPX. Explicitly masking IRQs around the two MMIO reads increased this to 64, without resolving starvation. One separate early-EOI trial timed out without delivering its first interrupt; reproducibility requires further investigation.

The fixed MMIO benchmark with CPU exceptions masked completed 4096 iterations under WHPX in 295–301 ms, regardless of whether the virtual timer was off, masked or pending. This distinguishes pending timer state alone from the interaction with actual interrupt delivery and guest execution. The root cause remains unresolved.

### Controlled EDK2 source builds

GitHub Actions run 49030387702 successfully built three variants from EDK2 commit 3d244c3b364bd4e21261380662186d064659161c: unchanged control, serial polling interval increased to one second, and firmware timer period increased to 100 ms. Each artifact was checked against its build SHA-256 manifest. With the same QEMU binary and 256 MiB guest RAM, all three produced 236 serial bytes within 10 seconds under TCG. Under WHPX, the control produced 92 bytes and the modified variants each produced 59 bytes within 90 seconds. No variant established hardware-accelerated Windows boot. These results do not establish an underlying hypervisor defect, but the two tested firmware adjustments did not resolve the stall.

With 64 timer interrupts over four guest seconds and no MMIO in the interrupt handler, WHPX completed 168467526 pure spin iterations, 247495 RAM polling iterations, and 32 UART polling iterations. TCG completed 1661091755, 712867891, and 15433959 respectively. These single-run measurements suggest an execution slowdown particularly severe with MMIO; they do not identify the root cause. Disabling unused virtio-mmio transports, disabling MSI, and selecting virt-10.2 did not produce successful WHPX firmware boot.

Removing the foreground DMB instructions from the four-second, 64-interrupt diagnostic did not improve UART polling under WHPX (32 iterations with or without barriers). RAM polling also remained slow (212650 iterations without barriers). The tested barriers are therefore not sufficient to explain the observed starvation. This diagnostic does not justify removing memory barriers from production code.

The timer interval scaling experiment (64 interrupts, foreground UART polling, no callback MMIO or barriers) produced exactly 32 foreground iterations under WHPX at all three tested durations: approximately 0.0635, 1.0000 and 4.0000 guest seconds. TCG produced 302563, 3665473 and 15142075 iterations respectively. The invariant WHPX iteration count warrants further investigation of MMIO resumption and interrupt delivery rather than simple timer-frequency tuning.

Varying foreground MMIO loads per loop produced 64, 32 and 16 iterations for one, two and four loads respectively under WHPX, with 64 delivered interrupts in each run. TCG produced 30005935, 13163476 and 6588331 iterations respectively. This is consistent with approximately one foreground MMIO access per delivered timer interrupt. It is a reproducible failure signature, not proof of a specific WHPX implementation defect.

An independently compiled, native ARM64 QEMU control from upstream commit 20c0565dea3cafee2ac9f1e9e28b4ee2b1df7746 reproduces the 32 foreground UART iterations across 64 timer IRQs, as well as the firmware stall (555 serial bytes in 90 seconds versus 721 bytes and BDS reached under TCG). The corrected fixed-workload benchmark completed 4096 UART polling iterations in 0.3075658 guest seconds under WHPX and 0.0011366 under TCG. Rapid probe directory collisions were corrected; these were harness errors, not accelerator failures. The custom build lacks PNG support, so the diagnostic harness supports PPM capture as a fallback.

The batched MMIO register-update experiment built successfully in Actions run 49032042668. On the same host, its 4096-iteration WHPX UART benchmark took 0.2053234 guest seconds versus 0.3075658 for the control (33.2% lower elapsed guest time, single measurements). All twelve bare-metal comparisons passed, but WHPX still completed only 32 foreground UART iterations across 64 timer IRQs. Register batching alone does not resolve the interrupt-associated starvation; the experimental executable is not promoted to the production launcher.

### Native MORPH WHP execution

The standalone Rust native-probe command successfully executes internally generated ARM64 instructions through WHvRunVirtualProcessor without QEMU. Both modes completed all 8192 synthetic MMIO reads and validated the completion marker and loop counter. Separate register updates took 391 ms; batched updates took 297 ms in single host-wall-clock measurements. InternalActivityState was zero at every sampled exit. This is a bounded bare-metal diagnostic, not a general-purpose VM or evidence of Windows boot.

The native-irq-probe diagnostic reproduces the same timer-associated MMIO starvation without QEMU: 64 delivered interrupts, 64 MMIO reads and 32 foreground iterations in approximately four seconds, in both separate and batched register-update modes. InternalActivityState remained zero at sampled exits. QEMU is therefore not required to reproduce this behavior. This does not yet distinguish a Windows hypervisor defect from guest configuration or architectural memory-attribute effects.

Regenerate the embedded 4096-byte payload using `python tools/make_irq_payload.py src/native_irq.bin --periodic --stress --absolute --very-slow-period --quiet-irq --no-callback --poll --no-barriers`. Expected SHA256: b15eb1a32e0935baa79dd6a89f812dff797a837f290cc8940943d78f42ad032c.

Enabling the guest EL1 stage-1 MMU with identity-mapped device memory and cacheable normal memory did not alter the native IRQ reproducer: both modes produced 32 foreground iterations and 64 MMIO reads. In each mode, 63 reads spent more than 10 ms inside WHvRunVirtualProcessor, with maximum measured durations of 62485 us (MMU off) and 62477 us (MMU on), close to the 62.5 ms guest timer interval. This isolates the delay to the WHP execution call rather than the userspace MMIO handler. The tested guest memory attributes do not resolve it.

Rewriting existing CNTV_CTL_EL0, CNTV_CVAL_EL0 or PSTATE after synthetic MMIO exits did not change the native IRQ failure signature. Periodic host-side WHvCancelRunVirtualProcessor calls initially hit the probe deadline; a later run completed with 254 cancellation exits but still only 32 foreground iterations. Host cancellation is therefore not adopted as a workaround.

Relative periodic timers, absolute periodic timers and absolute timers rearmed before EOI all delivered 64 interrupts and produced 32 foreground iterations under WHPX. Their TCG controls completed over 13 million foreground iterations. Changing the tested acknowledgement and rearm ordering does not resolve the starvation.

A one-shot virtual timer interrupt followed by timer disable and 4096 foreground UART polling iterations completed successfully in both accelerators. WHPX took 0.3130681 guest seconds for the post-interrupt workload; TCG took 0.0010764 seconds. The WHPX result is close to its ordinary no-interrupt MMIO workload, suggesting the severe starvation requires the ongoing timer condition rather than a persistent post-interrupt state.

A fixed 4096-iteration UART benchmark with the virtual timer disabled, enabled and masked with a distant deadline, or enabled and unmasked with a distant deadline took 0.2955383, 0.2952062 and 0.2955439 guest seconds respectively under WHPX. All TCG controls completed in approximately 1.09 ms. Merely enabling the timer with a distant deadline does not reproduce the severe slowdown in this benchmark; interrupt delivery or its interaction with GIC configuration remains relevant.

### External interrupt control experiment

The native external-IRQ payload disables CNTV and uses SPI 32, configured as an edge-triggered group-1 interrupt. A bounded host thread injects 64 interrupts through WHvRequestInterrupt at approximately 62 ms intervals. The guest acknowledged all 64 interrupts and completed 52487 foreground iterations (104974 MMIO reads) in 4.053943 guest seconds. No sampled MMIO run exceeded 10 ms; maximum was 387 us. The architectural timer control completed only 32 foreground iterations and 64 MMIO reads, with maximum run latency 63622 us. These results distinguish the tested architectural timer delivery path from ordinary external SPI delivery on this host. They do not establish a transparent timer virtualization workaround or Windows boot compatibility.

Regenerate the external interrupt payload with `python tools/make_irq_payload.py src/native_external_irq.bin --external-irq --periodic --stress --absolute --very-slow-period --quiet-irq --no-callback --poll --no-barriers`.

## Physical architectural timer control

The earlier alternate-PPI test only changed interrupt routing. A separate physical-timer payload now uses CNTPCT_EL0, CNTP_CVAL_EL0 and CNTP_CTL_EL0 with PPI30, rather than the CNTV registers. Regenerate it with `python tools/make_irq_payload.py src/native_physical_timer.bin --physical-timer --periodic --stress --absolute --very-slow-period --quiet-irq --no-callback --poll --no-barriers`. SHA256: feb8542b10114c33c82e863d4ef91637b3d61bf0e163c01495c8d4eab0be1c95. The original virtual-timer payload remains byte-identical.

The TCG control completed the generated payload and emitted PASS. Direct WHP execution using `morph native-irq-probe --physical-timer` instead emitted FAIL before any timer IRQ, with ELR 0x402000f4 and ESR 0x02000000 (undefined/unknown instruction exception class). The instruction at that address is 0xd51be251, MSR CNTP_CVAL_EL0, X17. The same host's virtual-timer baseline still completed with 63 MMIO reads above 10 ms and maximum run duration 62722 us. This does not prove physical timers are unsupported on every WHP host; it rules out this particular direct-WHP physical-timer path on the tested configuration. Do not change Windows GTDT or suppress timer/interrupt behavior based on this result.

Changing the architectural timer routing from PPI 27 to PPI 30 in both the native partition configuration and guest payload produced the same 64 interrupts and 32 foreground iterations. Guest-side masking or disabling CNTV around individual MMIO operations improved foreground progress but did not complete the required interrupt workload within 15 seconds. Neither is adopted as a production workaround.

Hyper-V enlightenments (`-accel whpx,hyperv=on`) initialized successfully with the synchronized QMP runner. Both enabled and disabled configurations produced 32 foreground iterations in the periodic architectural timer benchmark. A separate 120-second Windows ISO test using 2048 MiB and enlightenments enabled stalled at the same firmware PC (0x46693dd0) and 555 serial bytes. Windows boot remains unverified under WHPX. No host security settings were changed.
