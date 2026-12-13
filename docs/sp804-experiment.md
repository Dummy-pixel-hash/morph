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
