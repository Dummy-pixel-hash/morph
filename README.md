# MORPH

MORPH is an experimental open-source virtualization toolkit for Windows on ARM. It pairs a Rust launcher with patched ARM64 QEMU and Windows Hypervisor Platform (WHPX) to run ARM64 guests on Snapdragon laptops.

**Desktop proof of concept:** Windows 11 Home ARM64 booted from virtual NVMe without the installer ISO. The operator reached the desktop and loaded the Google homepage over HTTPS in Microsoft Edge using MORPH's virtual CDC-NCM Ethernet adapter and opt-in NAT. The session used two virtual CPUs, 4 GiB of guest RAM and a native D3D11 host window. Network requests and desktop interactions still felt slow.

**[Read the proof of concept](docs/proof-of-concept.md)** · [Inspect the run counters](docs/evidence/windows-arm64-desktop.json) · [Try the network code without a VM](docs/proof-of-concept.md#try-the-network-code-without-a-vm) · [Security limits](docs/security.md)

The Rust build below produces the launcher, not a bundled Windows VM. The [full lab procedure](docs/proof-of-concept.md#reproduce-the-full-lab-on-a-separate-machine) requires separate firmware, QEMU, a software TPM and licensed Windows media. No physical device passthrough or guest GPU acceleration is required for this demonstration.

## Build

On ARM64 Windows with native Rust and the Windows SDK:

```powershell
cargo build --release --offline
.\target\release\morph.exe doctor
.\target\release\morph.exe qemu-check C:\path\to\qemu-system-aarch64.exe
```

`doctor` creates a temporary WHPX partition, configures the ARM64 interrupt controller, creates and deletes a virtual CPU, then explicitly releases the partition. No guest RAM, disk or resident service is created. `qemu-check` reads only the PE header to reject non-ARM64 executables, then checks whether the build advertises WHPX. It does not establish guest boot compatibility.

To inspect managed VMs without starting a guest or probing WHPX, run `.\target\release\morph.exe manager`. The [read-only Windows VM Manager](docs/manager.md) shows host allocation and logical disk capacity side by side. Press `Alt+R` to refresh.

WHPX reference: https://learn.microsoft.com/en-us/virtualization/api/hypervisor-platform/funcs/whvpartitionpropertydatatypes

## Design constraints

- Zero third-party Rust dependencies; native ARM64; no background process when closed.
- Hardware acceleration only for ARM64 guests; no silent fallback to CPU emulation.
- User-provided Windows media and license; preserve host security settings.
- System lab profile: 2 vCPUs, 4 GiB guest RAM, sparse virtual NVMe, UEFI, virtual TPM and a RAM framebuffer. The installer smoke test uses a smaller, separate profile.
- Measure controller overhead separately from guest and hypervisor costs; report real boot times, idle CPU, working set, and storage consumption before making performance claims. See the [optimization priorities and opt-in system profiler](docs/performance.md).
- Keep VM storage out of the source repository and cloud-sync folders.

## Experimental native display

The disk-only lab offers a [native GDI or hardware D3D11 viewer](docs/performance.md#d3d11-and-host-counters) on compatible builds. This presents existing framebuffer pixels on the host, not a virtual 3D adapter for the guest. Input, graphics counters and networking are independent opt-ins. For [two-way Unicode clipboard sharing](docs/graphics/text-paste.md), opt in with `--shared-clipboard` and run the guest helper. The separate typing fallback accepts up to 128 printable US ASCII characters without a helper. The title bar reports actual guest pixels; [firmware mode selection](docs/graphics/widescreen.md) is separate from window scaling.

## Experimental networking

Networking is off by default. The [disk-only network lab](docs/network-lab.md) supports virtual USB Ethernet with restricted networking or opt-in IPv4 NAT. The desktop trial demonstrated web browsing with CDC-NCM. RNDIS previously acquired a lease but timed out on DNS. Neither the adapter's packet counters nor the browser observation establish sustained performance. Never replace a bound package in place. See the [offline engine upgrade and rollback procedure](docs/engine-upgrade.md) for an existing system lab.

## Windows ARM64 installer

[Download Windows 11 ARM64 from Microsoft](https://www.microsoft.com/software-download/windows11arm64). For older media, see [Microsoft's UEFI CA 2023 update instructions](https://support.microsoft.com/help/5053484) or [MORPH's experimental optical ISO patcher](docs/secure-boot-lab.md#optical-iso-patcher). The patcher creates a separate file, never edits the original, and supports only one verified boot-image pair.

## Installer smoke test

```powershell
.\target\release\morph.exe boot-test C:\path\to\qemu-system-aarch64.exe C:\path\to\Windows-arm64.iso C:\path\to\test-vm
```

Defaults to WHPX, one vCPU and 2 GiB RAM for the installer smoke test only. `--diagnostic-tcg` explicitly selects software emulation with two vCPUs. `--headless` exposes QMP over stdio without a network listener. No guest disk or network is attached by default. Optional `--cpus N` and `--memory-mib N` configure 1–4 vCPUs and 1024–8192 MiB of guest RAM (256 MiB increments). MORPH checks available host memory and requires an additional 1024 MiB reserve before launching. The VM process is assigned to a Windows Job Object at creation time using PROC_THREAD_ATTRIBUTE_JOB_LIST, with a committed-memory cap equal to guest RAM plus 1024 MiB and kill-on-close cleanup. The handle list is limited to standard streams plus two dedicated pipes only in the opt-in TPM lab. Forced launcher termination was tested against its exact QEMU child. Job limits are not guarantees of total hypervisor memory, working set or power consumption, or a security sandbox. This is not a complete Windows 11 installation profile; the normal installation requires more memory, disk and TPM/security configuration.

QEMU `virt` RAM starts at 1 GiB. WHPX and experimental firmware profiles keep `highmem=off` up to 3072 MiB; larger requests enable high RAM while keeping GIC redistributors, PCI ECAM and PCI MMIO low. Standard diagnostic TCG retains its default mapping. `tools/launcher_smoke.py` checks the configured RAM via QMP before input. In the [4096 MiB WHPX test](docs/secure-boot-lab.md#four-gib-cold-boots), WinPE independently reported 4086.18 MiB of physical memory ranges extending above 4 GiB. Launch requires at least 5120 MiB of available host RAM.

Status: On Snapdragon X, two [experimental dual-vCPU WHPX cold boots](docs/native-timer-investigation.md#experimental-qemu-dual-vp-clock-gate) first matched the Windows 11 Setup screen at 46.1 and 46.2 seconds. WinPE reported `10.0.26100.9457` and `NUMBER_OF_PROCESSORS=2`. A [separate NVMe test](docs/nvme-lab.md) verified that WinPE wrote a file and read it back after a fresh cold boot on the same private disk. Neither clock experiment is enabled by default. This is an installer environment, not an installed Windows system. [Guest Secure Boot was off](docs/sp804-experiment.md#guest-secure-boot-baseline) with the empty firmware template. [Enrolled firmware](docs/secure-boot-lab.md#enrolled-winpe-cold-boot) rejected unsigned EFI code and the legacy-signed installer. With the updated 2023 optical copy, WinPE reported Secure Boot **on** under WHPX. With the [experimental Windows QEMU TPM backend](docs/tpm-lab.md#windows-qemu-backend), WinPE identified **Trusted Platform Module 2.0** and reported its `tpm.inf` driver started. A [combined 4096 MiB test](docs/tpm-lab.md#combined-4-gib-cold-boots) verified a guest file, Secure Boot and the TPM driver across four ISO cold boots of one VM with persistent flash, encrypted TPM state and a disposable 256 MiB NVMe disk.

The separate [Windows 11 Home installation](docs/system-boot-lab.md#first-iso-free-boot) reached [first-run setup](docs/system-boot-lab.md#first-run-setup) and later the [desktop](docs/proof-of-concept.md). These are different milestones from the WinPE smoke test above.

Experimental headless boot (paired QEMU artifact from Actions run 49039256495 and EDK2 artifact from run 49035527834):

```powershell
.\target\release\morph.exe boot-test C:\path\to\qemu.exe C:\path\to\Windows-arm64.iso C:\path\to\test-vm --headless --experimental-firmware C:\path\to\QEMU_EFI.fd --cpus 2 --memory-mib 2048
```

Use the matching, independently hash-verified diagnostic artifacts. Experimental mode checks the pinned QEMU SHA256SUMS manifest, all listed executable/DLL bytes, and firmware before executing QEMU, and rejects additional unlisted executables/DLLs in its directory. For a different independently verified diagnostic build, supply `--experimental-hashes MANIFEST_SHA256 FIRMWARE_SHA256`. This is integrity checking, not signature verification or validation of all QEMU data files and dependencies. This direct-BIOS mode does not persist UEFI variables and has no graphical frontend beyond QMP framebuffer capture. No automatic TCG fallback occurs. See `docs/boot-lab.md` and `docs/sp804-experiment.md` for measured results and limitations.

## Persistent experimental firmware

CI run 49072788418 produces separate 64 MiB code and variable images in `edk2-sp804-pflash` and a distinct security-capable `edk2-sp804-secure` variant. Use `--experimental-firmware` with the padded code image, `--experimental-hashes` with independent QEMU manifest and code SHA256 pins, and `--experimental-vars-template VARS.fd SHA256` with the matching padded variable template. The VM must be a managed directory under `%LOCALAPPDATA%\MORPH\vms`. The private writable flash is initialized once; its firmware code/template identity is checked on subsequent boots. Existing unbound experimental variable files are preserved and rejected rather than implicitly adopted. Use a new test VM directory for a new firmware pair. This identity is not a cryptographic authentication of guest variable contents. Use the [enrolled lab template](docs/secure-boot-lab.md) for the Secure Boot experiment; a secure-capable build alone does not enroll keys or provide a virtual TPM.

## Optional private NVMe disk (experimental)

**Storage report:** `morph storage-report` shows the host space allocated to VM disks, other VM state, recovery backups and other files under `%LOCALAPPDATA%\MORPH`, plus volume free space above the 20 GiB system reserve. It does not read guest contents, delete anything or start a VM. Development builds under `target/` are separate. This snapshot skips reparse points and reports inaccessible files; it is not a launch admission check.

**Dynamic storage:** `disk-create <name> --dynamic` creates a blank, sparse NTFS file in a new managed VM directory. The guest sees 64 GiB; NTFS allocates space as the guest writes. `disk-info <name>` shows logical size, physical allocation and remaining possible growth while the VM is stopped. Use `--dynamic-disk` instead of `--private-disk` in `boot-test`. No file is converted or overwritten.

```powershell
.\target\release\morph.exe disk-create win11-test --dynamic
.\target\release\morph.exe disk-info win11-test
```

Allow **at least 52 GiB free for a new Windows system lab** (`win11-lab-*`) or **72 GiB for an ordinary dynamic disk**, plus space for flash and other VM state. The [guarded Windows profile](docs/nvme-lab.md#guarded-system-disk) requires a matching QEMU build and checks growth in 1 GiB windows while retaining a 20 GiB reserve. Ordinary sparse disks still require all remaining growth plus 8 GiB. Neither policy physically reserves space. Run `py -3.14 -B tools/system_boot_lab.py --check-resources` to check fresh system disk headroom without launching anything. This saves allocation, not a license to overcommit. See the [dynamic NVMe tests](docs/nvme-lab.md#dynamic-ntfs-storage) for results and limits. For TPM-bound Windows media inventory, use the [blank system disk procedure](docs/nvme-lab.md#blank-system-disk-inventory) instead of precreating a disk. The [bounded QCOW2 lab](docs/disk-ceiling.md) is separate and not part of `boot-test`.

**Fixed storage:**

```powershell
.\target\release\morph.exe disk-create nvme-test 256
.\target\release\morph.exe boot-test C:\path\to\qemu.exe C:\path\to\Windows-arm64.iso "$env:LOCALAPPDATA\MORPH\vms\nvme-test" --headless --experimental-firmware C:\path\to\QEMU_EFI.fd --private-disk --memory-mib 1024 --cpus 1
```

This is a hardware smoke test, not a Windows installation configuration. Numeric disk creation allocates and zero-fills a fixed raw file, 256–131072 MiB in 256 MiB increments (up to 128 GiB), verifying full filesystem allocation before attachment, keeping at least 8 GiB free on the local volume. It refuses overwrite, backing chains, sparse/compressed/encrypted disks, reparse-point disk files and hard links. Writable storage is opt-in and confined to the managed VM directory; no physical host disks are attached. An exclusive handle locks the VM directory against other cooperating MORPH processes. QMP confirmed the writable 256 MiB raw NVMe device, read-only installer, and clean shutdown on the WHPX backend. In the experimental host-origin boot, WinPE DiskPart showed Disk 0 online with 256 MB free. The [later NVMe fixture test](docs/nvme-lab.md) also verified writes and cold-read persistence. The runtime memory watchdog checks available host RAM once per second and terminates this VM after three consecutive readings below 512 MiB; this is emergency protection, not a graceful shutdown or a host-wide quota. The launcher also checks the VM volume's 8 GiB storage reserve before launch and once per second during execution. This sampled watchdog is not a hard disk quota.

## License

The Rust launcher is [MIT-licensed](LICENSE). Files carrying their own SPDX identifiers, including GPL-2.0-or-later QEMU integration code and fixtures, follow those terms. QEMU is an external GPL-licensed dependency. This repository does not distribute QEMU binaries, Windows media, installed disks or firmware. Supply your own media and comply with its licensing terms.
