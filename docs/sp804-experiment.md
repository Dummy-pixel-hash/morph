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
