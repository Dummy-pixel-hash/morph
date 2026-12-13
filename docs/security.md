# Security and hardware access

MORPH is an experimental virtualization toolkit, not a security-certified sandbox. Do not use it to execute hostile guests at this stage.

## Current controls

- ARM64 WHPX is explicitly selected for hardware acceleration; no automatic fallback to TCG.
- Guest memory and vCPU allocation are validated before launching QEMU.
- A Windows Job Object limits process-tree committed memory and terminates assigned processes when its final handle closes. Attachment immediately after spawn leaves a launch-time race and is not a security boundary.
- The installer smoke test uses read-only installation media and firmware, private writable UEFI variable storage, no guest disk, and no network.
- No host security protections are disabled. QMP is available over stdio only in headless mode.

## Hardware-access policy

| Device | Planned access | Current status |
| --- | --- | --- |
| CPU | Native ARM64 through WHPX | Bare-metal execution and interactive WinPE evidence; full installation unverified |
| RAM | Dedicated guest memory with allocation bounds | Basic guest access verified |
| Storage | Private sparse virtual disk through virtual NVMe | Not yet implemented |
| Graphics | Linear virtual framebuffer | TCG and experimental WHPX installer framebuffer observed |
| Network | Off by default; explicit restricted virtual networking | Off in current launcher |
| USB | Virtual keyboard and tablet; opt-in physical-device access later | Guest keyboard response observed; physical passthrough unverified |
| Audio | Optional virtual output device | Not implemented |
| TPM and Secure Boot | Per-VM TPM state and validated signed boot chain | Unsupported by current QEMU package or unverified |
| GPU and NPU | Capability-dependent mediated access | No validated passthrough implementation |

Do not expose raw host disks, arbitrary host directories, microphones, cameras or physical USB devices by default. Virtual devices are not equivalent to unrestricted physical hardware passthrough.

## Remaining hardening

Validate executable provenance, use a dedicated low-privilege process identity or appropriate OS sandbox, eliminate the process-assignment race, enforce per-VM storage quotas, validate secure firmware and TPM support, and implement explicit device authorization. Test cleanup under interruption and resource exhaustion. Keep QEMU and firmware updated. Diagnostic TCG is not a validated isolation mechanism.

Reference: https://www.qemu.org/docs/master/system/security.html
