# MORPH

Experimental native ARM64 Windows virtualization toolkit. Phase 1: establish a reliable, measurable WHPX baseline before building a VM manager or attempting x64 emulation.

## Build

On ARM64 Windows with native Rust and the Windows SDK:

```powershell
cargo build --release --offline
.\target\release\morph.exe doctor
.\target\release\morph.exe qemu-check C:\path\to\qemu-system-aarch64.exe
```

`doctor` creates a temporary WHPX partition, configures the ARM64 interrupt controller, creates and deletes a virtual CPU, then explicitly releases the partition. No guest RAM, disk or resident service is created. `qemu-check` reads only the PE header to reject non-ARM64 executables, then checks whether the build advertises WHPX. It does not establish guest boot compatibility.

WHPX reference: https://learn.microsoft.com/en-us/virtualization/api/hypervisor-platform/funcs/whvpartitionpropertydatatypes

## Design constraints

- Zero third-party Rust dependencies; native ARM64; no background process when closed.
- Hardware acceleration only for ARM64 guests; no silent fallback to CPU emulation.
- User-provided Windows media and license; preserve host security settings.
- First boot target: 2 vCPUs, 4 GiB guest RAM, sparse virtual disk, simple framebuffer. Validate Windows 11 TPM and UEFI requirements before installation.
- Measure controller overhead separately from guest and hypervisor costs; report real boot times, idle CPU, working set, and storage consumption before making performance claims.
- Keep VM storage out of the source repository and cloud-sync folders.

## Installer smoke test

```powershell
.\target\release\morph.exe boot-test C:\path\to\qemu-system-aarch64.exe C:\path\to\Windows-arm64.iso C:\path\to\test-vm
```

Defaults to WHPX, one vCPU and 2 GiB RAM for the installer smoke test only. `--diagnostic-tcg` explicitly selects software emulation with two vCPUs. `--headless` exposes QMP over stdio without a network listener. No guest disk or network is attached. Optional `--cpus N` and `--memory-mib N` configure 1–4 vCPUs and 1024–8192 MiB of guest RAM (256 MiB increments). MORPH checks available host memory and requires an additional 1024 MiB reserve before launching. The VM process is also assigned to a Windows Job Object with a committed-memory cap equal to guest RAM plus 1024 MiB and kill-on-close cleanup. Job limits are not guarantees of total hypervisor memory, working set or power consumption. Job assignment is immediately after process creation, not an atomic security sandbox. This is not a complete Windows 11 installation profile; the normal installation requires more memory, disk and TPM/security configuration.

Status: Experimental interactive Windows ARM64 WinPE under WHPX has been demonstrated through MORPH on Snapdragon X. The installer framebuffer appeared at 631.4 seconds, changed in response to Shift+F10 and a guest-only version command, and the launcher exited cleanly. The latest version text has not been independently read. Full installation, Secure Boot, TPM and acceptable accelerated performance remain unverified.

Experimental headless boot (paired QEMU artifact from Actions run 49039256495 and EDK2 artifact from run 49035527834):

```powershell
.\target\release\morph.exe boot-test C:\path\to\qemu.exe C:\path\to\Windows-arm64.iso C:\path\to\test-vm --headless --experimental-firmware C:\path\to\QEMU_EFI.fd --cpus 2 --memory-mib 2048
```

Use the matching, independently hash-verified diagnostic artifacts. This direct-BIOS mode does not persist UEFI variables and has no graphical frontend beyond QMP framebuffer capture. No automatic TCG fallback occurs. See `docs/boot-lab.md` and `docs/sp804-experiment.md` for measured results and limitations.

## License

MORPH's own source code is MIT-licensed. QEMU is an external GPL-licensed dependency and is not bundled with this repository. Windows installation media and firmware are not distributed here; supply your own media and comply with its licensing terms.
