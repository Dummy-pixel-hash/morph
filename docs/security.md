# Security and hardware access

MORPH is an experimental virtualization toolkit, not a security-certified sandbox. Do not use it to execute hostile guests at this stage.

## Current controls

- ARM64 WHPX is explicitly selected for hardware acceleration; no automatic fallback to TCG.
- Guest memory and vCPU allocation are validated before launching QEMU.
- A Windows Job Object limits process-tree committed memory and terminates assigned processes when its final handle closes. QEMU is assigned during process creation via PROC_THREAD_ATTRIBUTE_JOB_LIST, rather than after its initial thread starts; PROC_THREAD_ATTRIBUTE_HANDLE_LIST permits only duplicated stdin/stdout/stderr handles. The launcher checks job membership and fails closed on launch errors. Clean exit and forced launcher termination have been tested on the actual QEMU child. This removes the intentional post-spawn assignment window, but is not an OS sandbox or a guarantee for every creator-death race.
- The installer smoke test uses read-only installation media and firmware, private writable UEFI variable storage in standard mode or explicitly pinned experimental pflash mode (nonpersistent in direct BIOS mode), no guest disk by default, and no network. The original variable template hash does not authenticate subsequently modified guest state.
- Optional private NVMe storage is limited to a fixed-size raw file under a managed local VM directory; no physical disk or backing chain. Creation checks actual capacity and preserves an 8 GiB reserve. Existing disk files are checked for link count, size, allocation attributes and filesystem-reported allocated length. The supported maximum is 128 GiB, but the full requested capacity plus the 8 GiB reserve must be available before creation. This is not a guarantee of physical provisioning on thin-provisioned underlying storage. An exclusive VM lock serializes cooperating MORPH processes. This does not prevent races with arbitrary same-user processes or enforce a filesystem sandbox.
- Experimental mode checks a pinned manifest hash, all listed QEMU executables/DLLs and firmware bytes before executing QEMU. Unlisted executables/DLLs in the QEMU directory are rejected. Alternate diagnostic artifact pins must be obtained independently. This does not authenticate the publisher, all share/data files, other DLL search paths or prevent same-user time-of-check/time-of-use changes.
- A runtime watchdog samples available physical host memory once per second; after three consecutive samples below 512 MiB, MORPH terminates its own job. Forced termination risks guest data loss. It is not a guarantee against host-wide memory exhaustion.
- The launcher also checks available storage on the VM directory's volume before spawning QEMU and once per second during execution. Falling below the 8 GiB reserve or failing to query available space terminates the VM job. This is emergency protection, not a hard allocation quota; rapid writes can overshoot the reserve, and forced termination risks guest data loss.
- No host security protections are disabled. QMP is available over stdio only in headless mode.

## Hardware-access policy

| Device | Planned access | Current status |
| --- | --- | --- |
| CPU | Native ARM64 through WHPX | Bare-metal execution and interactive WinPE evidence; full installation unverified |
| RAM | Dedicated guest memory with allocation bounds | Basic guest access verified |
| Storage | Private virtual NVMe disk | Fixed-size raw image, live QMP inventory and [WinPE file persistence across a cold boot](nvme-lab.md) verified on a disposable 256 MiB disk; crash safety and installation unverified |
| Graphics | Linear virtual framebuffer | TCG and experimental WHPX installer framebuffer observed |
| Network | Off by default; explicit restricted virtual networking | Off in current launcher |
| USB | Virtual keyboard and tablet; opt-in physical-device access later | Guest keyboard response observed; physical passthrough unverified |
| Audio | Optional virtual output device | Not implemented |
| TPM and Secure Boot | Per-VM TPM state and validated signed boot chain | [Encrypted state tested separately](tpm-lab.md#encrypted-state-across-parent-processes); QEMU lacks a TPM backend; [enrolled test firmware rejected unsigned code and the old installer](secure-boot-lab.md). No enrolled Windows boot yet. |
| GPU and NPU | Capability-dependent mediated access | No validated passthrough implementation |

Do not expose raw host disks, arbitrary host directories, microphones, cameras or physical USB devices by default. Virtual devices are not equivalent to unrestricted physical hardware passthrough.

## Remaining hardening

Complete publisher/dependency provenance validation, use a dedicated low-privilege process identity or appropriate OS sandbox, implement efficient bounded sparse storage and runtime disk/log quotas, validate secure firmware and TPM support, and implement explicit device authorization. Test cleanup under broader interruption and resource exhaustion scenarios. QMP over stdio is a trusted host operator interface, not a guest-facing permission boundary. Keep QEMU and firmware updated. Diagnostic TCG is not a validated isolation mechanism.

Reference: https://www.qemu.org/docs/master/system/security.html
