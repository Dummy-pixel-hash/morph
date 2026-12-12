# ARM64 boot lab — 2026-12-13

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
