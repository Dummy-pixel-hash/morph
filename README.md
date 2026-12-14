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

## Windows ARM64 installer

[Download Windows 11 ARM64 from Microsoft](https://www.microsoft.com/software-download/windows11arm64). For older media, see [Microsoft's UEFI CA 2023 update instructions](https://support.microsoft.com/help/5053484) or [MORPH's experimental optical ISO patcher](docs/secure-boot-lab.md#optical-iso-patcher). The patcher creates a separate file, never edits the original, and supports only one verified boot-image pair.

## Installer smoke test

```powershell
.\target\release\morph.exe boot-test C:\path\to\qemu-system-aarch64.exe C:\path\to\Windows-arm64.iso C:\path\to\test-vm
```

Defaults to WHPX, one vCPU and 2 GiB RAM for the installer smoke test only. `--diagnostic-tcg` explicitly selects software emulation with two vCPUs. `--headless` exposes QMP over stdio without a network listener. No guest disk or network is attached by default. Optional `--cpus N` and `--memory-mib N` configure 1–4 vCPUs and 1024–8192 MiB of guest RAM (256 MiB increments). MORPH checks available host memory and requires an additional 1024 MiB reserve before launching. The VM process is assigned to a Windows Job Object at creation time using PROC_THREAD_ATTRIBUTE_JOB_LIST, with a committed-memory cap equal to guest RAM plus 1024 MiB and kill-on-close cleanup. Only explicit standard stream handles are inherited. Forced launcher termination was tested against its exact QEMU child. Job limits are not guarantees of total hypervisor memory, working set or power consumption, or a security sandbox. This is not a complete Windows 11 installation profile; the normal installation requires more memory, disk and TPM/security configuration.

Status: On Snapdragon X, two [experimental dual-vCPU WHPX cold boots](docs/native-timer-investigation.md#experimental-qemu-dual-vp-clock-gate) first matched the Windows 11 Setup screen at 46.1 and 46.2 seconds. WinPE reported `10.0.26100.9457` and `NUMBER_OF_PROCESSORS=2`. A [separate NVMe test](docs/nvme-lab.md) verified that WinPE wrote a file and read it back after a fresh cold boot on the same private disk. Neither clock experiment is enabled by default. This is an installer environment, not an installed Windows system. [Guest Secure Boot was off](docs/sp804-experiment.md#guest-secure-boot-baseline) with the empty firmware template. A [separate enrolled firmware test](docs/secure-boot-lab.md) rejected unsigned EFI code and the legacy-signed installer; updated installation media is needed. [Encrypted software TPM checkpoints](docs/tpm-lab.md#encrypted-state-across-parent-processes) passed standalone tests, but the TPM is not yet connected to QEMU. Long-term clock correctness, full installation and reboot remain unverified.

Experimental headless boot (paired QEMU artifact from Actions run 49039256495 and EDK2 artifact from run 49035527834):

```powershell
.\target\release\morph.exe boot-test C:\path\to\qemu.exe C:\path\to\Windows-arm64.iso C:\path\to\test-vm --headless --experimental-firmware C:\path\to\QEMU_EFI.fd --cpus 2 --memory-mib 2048
```

Use the matching, independently hash-verified diagnostic artifacts. Experimental mode checks the pinned QEMU SHA256SUMS manifest, all listed executable/DLL bytes, and firmware before executing QEMU, and rejects additional unlisted executables/DLLs in its directory. For a different independently verified diagnostic build, supply `--experimental-hashes MANIFEST_SHA256 FIRMWARE_SHA256`. This is integrity checking, not signature verification or validation of all QEMU data files and dependencies. This direct-BIOS mode does not persist UEFI variables and has no graphical frontend beyond QMP framebuffer capture. No automatic TCG fallback occurs. See `docs/boot-lab.md` and `docs/sp804-experiment.md` for measured results and limitations.

## Persistent experimental firmware

CI run 49072788418 produces separate 64 MiB code and variable images in `edk2-sp804-pflash` and a distinct security-capable `edk2-sp804-secure` variant. Use `--experimental-firmware` with the padded code image, `--experimental-hashes` with independent QEMU manifest and code SHA256 pins, and `--experimental-vars-template VARS.fd SHA256` with the matching padded variable template. The VM must be a managed directory under `%LOCALAPPDATA%\MORPH\vms`. The private writable flash is initialized once; its firmware code/template identity is checked on subsequent boots. Existing unbound experimental variable files are preserved and rejected rather than implicitly adopted. Use a new test VM directory for a new firmware pair. This identity is not a cryptographic authentication of guest variable contents. Secure Boot key enrollment and a functional virtual TPM remain unvalidated.

## Optional private NVMe disk (experimental)

A separate [bounded QCOW2 lab](docs/disk-ceiling.md) tests virtual capacity, hard write limits and offline growth without booting Windows. It is not enabled in `boot-test`.

```powershell
.\target\release\morph.exe disk-create nvme-test 256
.\target\release\morph.exe boot-test C:\path\to\qemu.exe C:\path\to\Windows-arm64.iso "$env:LOCALAPPDATA\MORPH\vms\nvme-test" --headless --experimental-firmware C:\path\to\QEMU_EFI.fd --private-disk --memory-mib 1024 --cpus 1
```

This is a hardware smoke test, not a Windows installation configuration. Disk creation allocates and zero-fills a fixed raw file, 256–131072 MiB in 256 MiB increments (up to 128 GiB), verifying full filesystem allocation before attachment, keeping at least 8 GiB free on the local volume. It refuses overwrite, backing chains, sparse/compressed/encrypted disks, reparse-point disk files and hard links. Writable storage is opt-in and confined to the managed VM directory; no physical host disks are attached. An exclusive handle locks the VM directory against other cooperating MORPH processes. QMP confirmed the writable 256 MiB raw NVMe device, read-only installer, and clean shutdown on the WHPX backend. In the experimental host-origin boot, WinPE DiskPart showed Disk 0 online with 256 MB free. This verifies recognition, not writes or persistence. The runtime memory watchdog checks available host RAM once per second and terminates this VM after three consecutive readings below 512 MiB; this is emergency protection, not a graceful shutdown or a host-wide quota. The launcher also checks the VM volume's 8 GiB storage reserve before launch and once per second during execution. This sampled watchdog is not a hard disk quota.

## License

MORPH's own source code is MIT-licensed. QEMU is an external GPL-licensed dependency and is not bundled with this repository. Windows installation media and firmware are not distributed here; supply your own media and comply with its licensing terms.
