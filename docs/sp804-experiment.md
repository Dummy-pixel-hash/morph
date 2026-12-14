# Experimental firmware timer workaround

## Rationale

On the tested Snapdragon X host, native WHP architectural timer interrupts reduce foreground MMIO progress to one read per interrupt. Externally delivered SPI interrupts do not reproduce this severe starvation. The experimental QEMU and EDK2 variants reuse a virtual SP804 timer for firmware boot only.

## Interface

- Guest physical address: 0x090d0000, 4 KiB.
- Interrupt: GIC INTID 43 (SPI 11), level triggered.
- Frequency: 1 MHz.
- Firmware validates the peripheral ID, disables the architectural timer, clears the device interrupt before EOI, and stops the replacement timer at ExitBootServices.
- The architectural timer and its ACPI description remain unchanged for Windows.

## Acceptance gates

1. Verify the pinned upstream source revisions and downloaded artifact hashes.
2. Confirm 64 timer interrupts, at least 1000 foreground polling iterations, expected elapsed time, and disabled timer/cleared interrupt status in both TCG and WHPX.
3. Verify firmware reaches BDS without stalling, including a fresh framebuffer capture.
4. Boot user-provided Windows ARM64 installation media under explicit WHPX acceleration, first without a guest disk or network.
5. Confirm the Windows installer or WinPE actually runs. Firmware progress alone is insufficient.
6. Verify repeated boot, clean shutdown, resource use, and timer behavior after the operating system takes control.

## Limitations

The experimental QEMU machine and firmware must be used together. They are not a stable machine ABI or security-certified configuration. Migration, Secure Boot, TPM, GPU passthrough, and full Windows installation remain unvalidated. The firmware workaround may not solve the same architectural timer problem once Windows takes control. Do not expose physical devices or host directories during these tests.

Build runs: QEMU 49035185598; EDK2 49035268051.

## Standalone acceptance results

The initial EDK2 workflow failed because the repository checkout step was missing. Commit aa3b358 fixed that configuration error; replacement firmware run 49035527834 and QEMU run 49035185598 both succeeded. Artifact hashes and source revisions were verified.

| Accelerator | Interrupts | Foreground iterations | Guest elapsed seconds | Shutdown |
| --- | ---: | ---: | ---: | --- |
| TCG | 64 | 15,636,423 | 4.001929 | Passed |
| WHPX | 64 | 52,090 | 4.001130 | Passed |

The architectural timer WHPX control achieved 32 iterations, so SP804 improves foreground progress by approximately 1,628 times in this synthetic benchmark. This is not an overall Windows performance measurement. Firmware and Windows boot remain to be verified.

## Firmware and Windows kernel milestone

The paired firmware and QEMU artifacts reached UEFI BDS within 10 seconds under both WHPX and TCG. The no-media framebuffer hashes matched. With Windows installation media attached, both accelerators initially returned an EFI boot timeout because the guest boot confirmation was not sent. Bounded QMP guest keyboard input (commit 7471967) resolved this obstacle. WHPX subsequently entered the Windows kernel address space at approximately 22 seconds, continued progressing through kernel initialization at 90 seconds, and remained alive in a separate 300-second run. The TCG comparison reached user-mode execution within 66 seconds. The accelerated installer interface, full installation and runtime device support are not yet verified. A single earlier ISO run exited unexpectedly without a recorded exit code; later controlled runs did not reproduce that exit.

## Combined MMIO batching result

GitHub Actions run 49039256495 produced the combined SP804 and batched-MMIO native ARM64 build from the same pinned QEMU revision. Artifact hashes passed. The SP804 regression suite delivered 64 interrupts and passed shutdown checks under both accelerators. WHPX completed 74,755 foreground iterations in 4.001844 seconds versus 52,090 iterations in the earlier unbatched SP804 run (approximately 43.5% higher throughput in this narrow benchmark). TCG completed 15,571,318 iterations in 4.001453 seconds. These figures are not general guest performance estimates.

A separate unbatched WHPX run with two vCPUs and 2048 MiB guest RAM reached a stable graphical window at the 590-second capture. Its SHA256 was bfd0170e8d519e39ea1f783b79aa1292deccd33623ac7a0e718cf24c99666c58. Exact UI contents and responsiveness remain to be verified. The new optional Shift+F10 diagnostic sends only guest keyboard events, without modifying the installation media.

## MORPH launcher acceptance

The paired combined QEMU and SP804 firmware ran through the native Rust launcher with explicit WHPX, 2 vCPUs, 2048 MiB RAM, read-only ISO, no disk or network, and a 3072 MiB Job Object commit limit. QMP reported a running ARM64 guest with two virtual CPUs. At 631.4 seconds the framebuffer matched the prior graphical reference; at 636.4 seconds it changed after guest-only Shift+F10; at 641.6 seconds it changed again after sending the guest version command. QMP quit returned launcher exit code zero. No QEMU or MORPH processes were present on the subsequent host check. Visual inspection of the final screenshot confirmed Windows 11 Setup and the guest prompt at X:\\sources> with the output Microsoft Windows [Version 10.0.26100.9457]. This is interactive WinPE evidence, not a completed Windows installation. The measured boot time is unacceptable for a production accelerated VM; batching did not improve Windows boot time in this run.

## Private disk smoke test

A separate short launcher run with one vCPU, 1024 MiB guest RAM and a 256 MiB preallocated raw disk confirmed the running ARM64 guest, NVMe PCI class 0x0108, writable raw device with virtual and actual size 268435456 bytes and backing depth zero, read-only installer ISO, and clean QMP quit. A concurrent disk-create attempt failed at the exclusive VM lock. The test passed again after adding experimental artifact hash enforcement and the host memory watchdog; deliberately wrong manifest pins were rejected. No guest partitioning or installation was performed. The Windows NVMe driver itself is not yet verified.

The same short test subsequently passed with creation-time job assignment and explicit standard handle inheritance. An initial launch failed because the verbatim executable path broke QEMU's relocated config path; the launcher now validates the equivalent local DOS path and disables implicit user configuration. A separate disposable run forcibly terminated MORPH and verified that the exact QEMU process identified by its QMP vCPU thread was signaled within five seconds, without touching unrelated processes.

## Aggregate WHPX profiling

GitHub Actions run 49045342863 successfully built the `sp804-profile` variant from the pinned QEMU source. The patch adds per-vCPU thread-local aggregate counters, coarse MMIO region buckets, read/write counts, run-duration histograms and host-side exit handling duration. It emits one record per approximately five-second active window, without logging guest addresses or data. WHvRun duration includes guest execution, so long returns alone do not establish a hypervisor stall. The package manifest SHA256 is 36627154d317680b9a28ba13d539e39af979ff2d2a3051b525a97cf572c3edc7 and executable SHA256 is 0bb770b8f39d84a5ac8a5d9726d67161a30ad0241350a95df7b46dfa673b5226. All listed artifacts and the pinned revision were checked.

The SP804 regression passed under both TCG (15,476,952 foreground iterations, 4.000938 s) and WHPX (73,454, 4.001143 s), with all 64 IRQs delivered and timer stopped/interrupt cleared. The WHPX profiler produced a consistent 5.004139 s window: 146,994 exits, of which 146,992 MMIO and 2 canceled; 146,922 MMIO returns below 100 us, 69 at 100 us–1 ms, one at 1–10 ms, and none at or above 10 ms. Maximum MMIO run duration was 2864 us. These are controlled SP804 payload results, not Windows kernel performance measurements. The profiler's foreground throughput is approximately 1.7% lower than the preceding uninstrumented combined run; run-to-run variance is not characterized.

`tools/summarize_whpx_profile.py` checks counter conservation and reports per-vCPU totals. `tools/launcher_smoke.py` now supports bounded longer acceptance with explicit setup, prompt and version framebuffer references, captured stderr and optional guest-only diskpart/list disk diagnostics. Exact references are intentionally specific to the ISO, firmware and resolution; unfamiliar frames do not trigger setup/prompt/version commands. Disk recognition requires visual verification of the resulting screenshot. A planned 2048 MiB profiled Windows boot with the private NVMe disk was rejected by the admission policy (2465 MiB available, 3072 MiB required). No guest was started. The Windows-stage profiling and guest-side NVMe recognition remain pending sufficient host memory.

A subsequent architectural-timer control using the same instrumented QEMU build reproduced exactly 64 interrupts and 32 foreground iterations. Its 5.004991-second profiling window contained 77 MMIO exits, including 64 reads lasting 10–100 ms and 13 short writes. Maximum MMIO run duration was 64,240 us; maximum host-side exit handling duration was only 154 us. The corresponding SP804 control had no MMIO returns above 10 ms. This independently validates the profiler's ability to distinguish the reproduced timer-associated starvation from normal device emulation. These measurements do not yet identify the specific cause of Windows-stage slowdown.

## Persistent firmware and security preparation

The pinned upstream QEMU ARM64 firmware build configuration specifies separate 64 MiB code and variable flash images, zero-extended using truncate. `tools/package_pflash.py` validates the ARM64 entry instruction, variable-store GUID, length and header checksum before packaging matching images. A local packaging test verified preservation of the original image bytes and zero padding. CI run 49072788418 builds the paired SP804 images and a separate experimental variant with Secure Boot and TPM firmware support compiled in.

The launcher accepts `--experimental-vars-template VARS.fd SHA256` only with explicit experimental firmware and hash pins. It restricts the writable variable image to a managed VM directory, copies the verified template once, preserves existing guest state and rejects invalid file sizes or attributes. The code image is attached read-only. Persistent-flash unit tests pass; runtime persistence and firmware compatibility still require acceptance testing. Existing guest variables are not authenticated by the original template hash.

The pinned QEMU source explicitly disables TPM emulation on Windows hosts in Meson, and the current ARM64 Windows executable rejects `-tpmdev`. The existing emulator backend also depends on Unix socket pairs and descriptor transfer. Building TPM-aware EDK2 does not provide a usable virtual TPM by itself. A Windows-compatible isolated TPM backend and secure state management are separate engineering requirements; no physical host TPM passthrough or Windows installation requirement bypass is used.

## Persistent-flash WinPE acceptance

Both firmware variants in CI run 49072788418 built successfully; the downloaded artifacts and source revision matched their manifests. A short WHPX run using the non-secure SP804 pflash pair verified two separate 64 MiB raw flash devices (code read-only, per-VM variables writable), the 256 MiB private NVMe disk and read-only ISO, reached the ISO boot prompt, and shut down through QMP. The private variable image hash differed from the pristine template after the run. This shows guest flash writes, not authentication of variable contents.

A longer run using the instrumented QEMU build, two vCPUs, 2048 MiB RAM, the persistent pflash pair and private NVMe reached Windows 11 Setup at 619.7 seconds, matching the previous installer reference exactly. Shift+F10 opened the guest command prompt; visual inspection confirmed the startup banner `Microsoft Windows [Version 10.0.26100.9457]` and `X:\sources>`. The exact full-frame prompt hashes differed from the old reference, so the controller withheld further input and timed out in the prompt phase after 90 seconds. The VM was stopped and no MORPH or QEMU process remained. This is interactive WinPE evidence with persistent flash and NVMe attached, not Windows-side NVMe recognition or installation. The new controller supports explicit operator-reviewed phase-specific frame hashes and optional aggregate block I/O tracing.

The full profiling records covered approximately 706 s for CPU 0 and 708 s for CPU 1 (overlapping, not additive). CPU 0 recorded 307,559 MMIO returns, 698.284 s inside WHvRun and 7.637 s handling exits; CPU 1 recorded 1,727 MMIO returns, 707.540 s inside WHvRun and 0.103 s handling exits. Longest runs were 205.762 and 227.679 s respectively. The guest remained active and eventually reached Setup. WHvRun includes guest execution and waiting, so these measurements narrow the investigation but do not establish the cause of the Windows-stage slowdown. This test is not an apples-to-apples speed comparison with the earlier direct-BIOS run.

The separate security-capable firmware pair reached BDS in a fresh managed VM with 1024 MiB and one vCPU; QMP confirmed the isolated storage inventory, and clean shutdown passed. The ISO confirmation timed out intentionally in this short no-input test. The new firmware identity file recorded the code and template hashes. Attempting to launch the same VM with the non-secure firmware pair was rejected, and the private variable image remained byte-identical. This is a compatibility and state-isolation test, not evidence of Secure Boot enforcement or a functional TPM.

## Guest Secure Boot baseline

The security-capable artifact from [run 49072788418](https://github.com/Dummy-pixel-hash/morph/actions/runs/49072788418) was checked against its GitHub ZIP SHA-256 `6cecdaef64889bd8f54ccb3be5c547fbebd3b35aef714a5c59881a5ed9ddfd76`. Code SHA-256: `4b9ca1fdae1c803dc205ac4c0319488b4bc652aa66c1db2be9f943755998c0d2`. Pristine variable image SHA-256: `b3b855c5a80310168051164986855692d1bdb06e67619856177965cd87c6774f`.

On Snapdragon X, the [pinned dual-gate QEMU build](native-timer-investigation.md#experimental-qemu-dual-vp-clock-gate) with this pair, two WHPX VPs and 2048 MiB admitted on attempt 28. A fresh private variable image, read-only installer, no guest disk and no network were used. Setup matched at 76.9 s, prompt at 83.8 s, version at 88.4 s. At 114.7 s visual review showed WinPE `10.0.26100.9457` reporting **`UEFISecureBootEnabled REG_DWORD 0x0`**. The guest ran with Secure Boot **off**, despite firmware support being compiled in. Minimum sampled available host RAM was 2774 MiB. QMP quit succeeded.

For this query add `--boot-security secureboot` to the pinned dual-gate long-boot harness with paired flash and local reference frames. A separate `--boot-security tpm` requests a read-only TPM tool query; a missing utility is not evidence of a missing device. Review the captured console: neither flag automatically establishes security status.

After exit, `python tools/inspect_boot_keys.py <path-to-experimental-vars.fd>` reported no active `PK`, `KEK`, `db` or `dbx` in the expected namespaces. The pristine template was also empty. This inspector reads only the pinned authenticated store layout and reports payload lengths, not key contents. It does not verify trust, revocation freshness or enforcement. Next: enroll appropriate trust material in **new private guest flash only**, verify the signed boot path and test rejection of an unsigned test image. Neither host firmware settings nor host TPM state are used.

## Repeated NVMe boot acceptance

A subsequent fresh managed VM with the same profiled QEMU, persistent non-secure firmware, 256 MiB private NVMe disk, two vCPUs and 2048 MiB RAM did not reach Setup within its 900-second acceptance window. Visual inspection showed the TianoCore logo, Windows loading animation from approximately 634 seconds, and a black framebuffer from the 846-second sample through the final 891.5-second sample. No guest diagnostic commands were sent. This is a bounded unsuccessful acceptance run, not proof of a permanent hang.

The 60 sampled observations recorded a minimum available host RAM of 1994 MiB. Installer reads totaled 642408448 bytes across 10039 operations, with cumulative read time of 0.902356 seconds. The private NVMe disk recorded two reads totaling 1024 bytes and no writes. Both devices last showed increased activity at the 664.25-second sample. These counters establish block activity, not Windows NVMe driver recognition.

The longest WHvRun intervals were 626.233 seconds on vCPU 0 and 650.816 seconds on vCPU 1, compared with 205.762 and 227.679 seconds in the earlier successful run. vCPU 0 spent approximately 9.360 seconds handling exits during its 898.678-second observed profiling window. This makes userspace MMIO handling an insufficient explanation for the overall delay. Architectural timer behavior remains a diagnostic hypothesis, not established causation. Repeat controlled tests when host resources permit; do not weaken admission limits or suppress architectural interrupts.
