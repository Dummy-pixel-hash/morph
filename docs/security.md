# Security and hardware access

MORPH is an experimental virtualization toolkit, not a security-certified sandbox. Do not use it to execute hostile guests at this stage.

## Clipboard trust boundary

[Automatic text sharing](graphics/text-paste.md) is off by default. The optional USB interface carries plain text in both directions, not commands or virtual keystrokes. After host and guest consent, software inside the guest could read text copied on the host or replace the host clipboard. Only enable it with a trusted VM. The virtual device cannot authenticate a particular guest application. Clipboard-manager exclusion formats are honored conservatively, but not every application marks sensitive data. Avoid passwords and inspect pasted text before submitting it. No clipboard contents belong in QMP, diagnostics or screenshots.

In the direct V3 flow the unchecked-by-default Start option is the host's consent for one connection. A guest request alone cannot grant access. A malicious guest could request that connection without using the provided helper. In guest Windows, optional **Start at sign-in** copies the helper to `%LOCALAPPDATA%\MorphTextGuest\MORPHCLP.EXE` and registers the quoted path with `--sign-in` as the guest user's `MorphTextGuest` value under `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`. This requires a separate confirmation and never grants sharing permission. **Remove sign-in startup** removes the matching value but leaves the file. Windows startup controls and account policy may prevent launch. Only use a trusted local guest account; this is not isolation from other applications running as that account.

## Current controls

- ARM64 WHPX is explicitly selected for hardware acceleration; no automatic fallback to TCG.
- Guest memory and vCPU allocation are validated before launching QEMU.
- A Windows Job Object limits process-tree committed memory and terminates assigned processes when its final handle closes. QEMU is assigned during process creation via PROC_THREAD_ATTRIBUTE_JOB_LIST, rather than after its initial thread starts; PROC_THREAD_ATTRIBUTE_HANDLE_LIST permits only duplicated stdin/stdout/stderr handles by default. The opt-in TPM lab adds exactly two dedicated inherited pipes for QEMU only, not for the accelerator probe. Its Python supervisor and libtpms worker are separate from the QEMU job and run as the same user. They depend on pipe closure, controller cleanup and the worker timeout, not job containment. The launcher checks job membership and fails closed on launch errors. Clean exit and forced launcher termination have been tested on the actual QEMU child. This removes the intentional post-spawn assignment window, but is not an OS sandbox or a guarantee for every creator-death race.
- The installer smoke test uses read-only installation media and firmware, private writable UEFI variable storage in standard mode or explicitly pinned experimental pflash mode (nonpersistent in direct BIOS mode), no guest disk by default, and no network. The original variable template hash does not authenticate subsequently modified guest state.
- Optional private NVMe storage uses a managed local raw file; no physical disk or backing chain. Numeric sizes use fully allocated files. `--dynamic` requires NTFS, a 64 GiB sparse file, a separate create-only identity record and a matching volume/file ID. The launcher keeps the disk handle open without delete sharing, explicitly caps the raw view and rejects compressed, encrypted, reparse-point or multiply linked images. For `win11-lab-*`, creation requires 32 GiB headroom plus the 20 GiB reserve, with an additional [per-write guard in QEMU](nvme-lab.md#guarded-system-disk). Other profiles require full growth plus 8 GiB. Existing disk files are checked for link count, size, allocation attributes and filesystem-reported allocated length. The supported maximum is 128 GiB, but the full requested capacity plus the 8 GiB reserve must be available before creation. This is not a guarantee of physical provisioning on thin-provisioned underlying storage. An exclusive VM lock serializes cooperating MORPH processes. This does not prevent races with arbitrary same-user processes or enforce a filesystem sandbox.
- Experimental mode checks a pinned manifest hash, all listed QEMU executables/DLLs and firmware bytes before executing QEMU. Unlisted executables/DLLs in the QEMU directory are rejected. Alternate diagnostic artifact pins must be obtained independently. This does not authenticate the publisher, all share/data files, other DLL search paths or prevent same-user time-of-check/time-of-use changes.
- Both [system lab viewer modes](system-boot-lab.md#ram-pressure-in-either-viewer) pause below 1280 MiB of available host RAM and stop after three consecutive readings below 1024 MiB, even while paused. A separate Rust watchdog samples available physical host memory once per second; after three consecutive samples below 512 MiB, MORPH terminates its own job. Forced termination risks guest data loss. It is not a guarantee against host-wide memory exhaustion.
- The launcher also checks available storage on the VM directory's volume before spawning QEMU and once per second during execution. The emergency threshold for Windows system labs is 20 GiB, independent of remaining address space. The controller pauses earlier and the guarded file backend checks growth before writes. Ordinary dynamic disks still require all remaining possible growth plus 8 GiB. No capacity is reserved on behalf of other VMs. Falling below the threshold or failing to query available space terminates the VM job. This is emergency protection, not a hard allocation quota; rapid writes can overshoot the reserve, and forced termination risks guest data loss.
- No host security protections are disabled. QMP is available over stdio only in headless mode.

## Hardware-access policy

| Device | Planned access | Current status |
| --- | --- | --- |
| CPU | Native ARM64 through WHPX | Bare-metal diagnostics, interactive WinPE and an [installed Windows 11 ARM64 desktop](proof-of-concept.md) observed on Snapdragon X |
| RAM | Dedicated guest memory with allocation bounds | [4096 MiB QMP inventory and WinPE physical ranges above 4 GiB verified](secure-boot-lab.md#four-gib-cold-boots) |
| Storage | Private virtual NVMe disk | [WinPE file persistence](nvme-lab.md) and an installed system boot without optical media verified; crash safety unverified |
| Graphics | Linear virtual framebuffer | Native D3D11 host presentation observed. No guest GPU passthrough or accelerated guest 3D demonstrated. |
| Network | Off at launch; explicit [disk-only USB Ethernet lab](network-lab.md) | Optional restricted or outbound IPv4 NAT on a separate build. The manual lab defaults to RNDIS when networking is requested. The manager’s **Allow Internet** option uses CDC-NCM only. NAT can reach LAN destinations. |
| USB | Virtual keyboard and tablet; opt-in physical-device access later | Guest keyboard response observed; physical passthrough unverified |
| Audio | Optional virtual output device | Not implemented |
| TPM and Secure Boot | Per-VM TPM state and validated signed boot chain | [WinPE driver and encrypted TPM restore with the same NVMe and flash verified](tpm-lab.md#combined-4-gib-cold-boots); [enrolled firmware rejected unsigned code and the old installer; WinPE reported Secure Boot enabled with the updated optical copy](secure-boot-lab.md#enrolled-winpe-cold-boot). The desktop session recorded TPM restore and PCR activity, not a measured-boot attestation or a fresh Secure Boot state query. |
| GPU and NPU | Capability-dependent mediated access | No validated passthrough implementation |

Do not expose raw host disks, arbitrary host directories, microphones, cameras or physical USB devices by default. Virtual devices are not equivalent to unrestricted physical hardware passthrough.

## Remaining hardening

Complete publisher/dependency provenance validation, use a dedicated low-privilege process identity or appropriate OS sandbox, implement efficient bounded sparse storage and runtime disk/log quotas, validate secure firmware and TPM support, and implement explicit device authorization. Test cleanup under broader interruption and resource exhaustion scenarios. QMP over stdio is a trusted host operator interface, not a guest-facing permission boundary. Keep QEMU and firmware updated. Diagnostic TCG is not a validated isolation mechanism.

Reference: https://www.qemu.org/docs/master/system/security.html
