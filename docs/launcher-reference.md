# Launcher and lab reference

[Build the launcher](../README.md#build) first. **This is a reference for lab operators, not a Windows installation tutorial.** Paths under `C:\path\to` stand for independently prepared inputs. The smoke-test and disk examples below execute external software, start guests or create persistent files; they are not part of the offline demo. Use a disposable fixture, never an existing VM. Read [security limits](security.md) before any live work.

## Diagnostics are separate from compilation

| Command after building | Side effects and limits |
| --- | --- |
| `morph.exe --help` | Prints CLI usage only. In experimental profiles the QEMU executable must be named `qemu-system-aarch64.exe` even where help uses a generic placeholder. |
| `morph.exe manager` | Opens the [read-only manager](manager.md). Refresh with Alt+R. No boot or WHPX probe. The separate [desktop supervisor](desktop-session.md) can start a reviewed disk-only session after explicit approval. |
| `morph.exe doctor` | **Hardware probe.** Creates a temporary [WHPX partition](https://learn.microsoft.com/en-us/virtualization/api/hypervisor-platform/funcs/whvpartitionpropertydatatypes), sets up the ARM64 interrupt controller, creates and deletes a virtual CPU and releases the partition. No guest RAM, disk or service. |
| `morph.exe qemu-check C:\path\to\qemu-system-aarch64.exe` | Checks the PE machine type, then **executes** the supplied binary with `-accel help`. Use only an independently trusted package. This checks advertised WHPX support, not integrity or guest boot compatibility. |

## What a clone does not contain

These are source references for the desktop profile, not guaranteed rebuilds of the historical binaries. Defaults in the manual workflows select other variants. Build dependencies and toolchain versions also matter. Use the [offline prerequisites checklist](lab-prerequisites.md) before running any lab commands.

| Input | Recipe and expected layout |
| --- | --- |
| Launcher | Native Windows ARM64 Rust MSVC + Windows SDK. The normal release output is `target/release/morph.exe`. Local `target/guard-build` paths in older records and paths in dated checkpoints are not checkout contents. |
| [QEMU recipe](../.github/workflows/qemu-lab.yml) | `20c0565dea3cafee2ac9f1e9e28b4ee2b1df7746`, MSYS2 CLANGARM64, Windows SDK FXC and libslirp for `sp804-dual-network-d3d11`. Keep `output/qemu-system-aarch64.exe`, its packaged DLLs, other tools and `SHA256SUMS` together, separate from guest tools. Check [new desktop candidates](desktop-engine.md) offline before selecting a package. |
| [EDK2 recipe](../.github/workflows/firmware-lab.yml) | `3d244c3b364bd4e21261380662186d064659161c`, Ubuntu 24.04 AArch64 cross-GCC, `sp804-secure`. The padded pair in `output/` is `edk2-aarch64-code.fd` and `edk2-aarch64-vars.fd`. [Enrollment](../tools/enroll_lab_keys.py) checks exact code and pristine variable hashes before writing a new template. |
| [Software TPM](../.github/workflows/libtpms-lab.yml) | libtpms `49284ed738df59ef25716a084d57e9d97c4a2702`, native CLANGARM64 worker `libtpms/morph-tpm-lab.exe`. Keep the trusted worker pin and matching dependencies. See the [TPM lab](tpm-lab.md). |

A manifest from the same untrusted download is not an independent trust source. **Stop on missing or mismatched pins.** A source revision alone does not establish byte identity. Do not rename another emulator to satisfy the [name check](../src/artifacts.rs), mix builds, change expected hashes or reuse writable firmware state.

The [NVMe lab](nvme-lab.md) also relies on locally reviewed reference frames. These are not packaged test fixtures. The system controller checks a supplied optical reference against its reviewed pin and accepts it only with installer media. A public reproduction still needs a validated clean-room procedure to prepare those inputs, a verified toolchain and package set, and a fresh inventory and Setup handoff. Never substitute the [public counters](evidence/windows-arm64-desktop.json) for a handoff.

[ISO installation](system-boot-lab.md) stays offline. Only a reviewed [disk-only session](system-boot-lab.md#optional-network-variant) can opt into networking. NAT can reach host-accessible LAN and VPN services.

## Design constraints

- Zero third-party Rust dependencies; native ARM64; no background process when closed.
- Hardware acceleration only for ARM64 guests; no silent fallback to CPU emulation.
- User-provided Windows media and license; preserve host security settings.
- System lab profile: 2 vCPUs, 4 GiB guest RAM, sparse virtual NVMe, UEFI, virtual TPM and a RAM framebuffer. The installer smoke test uses a smaller, separate profile.
- Measure controller overhead separately from guest and hypervisor costs; report real boot times, idle CPU, working set, and storage consumption before making performance claims. See the [optimization priorities and opt-in system profiler](performance.md).
- Keep VM storage out of the source repository and cloud-sync folders.

## Experimental native display

The disk-only lab offers a [native GDI or hardware D3D11 viewer](performance.md#d3d11-and-host-counters) on compatible builds. This presents existing framebuffer pixels on the host, not a virtual 3D adapter for the guest. Input, graphics counters and networking are independent opt-ins. For synthetically tested [two-way Unicode clipboard sharing](graphics/text-paste.md), opt in with `--shared-clipboard` and run the guest helper only on trusted systems. End-to-end guest behavior remains unverified. The separate typing fallback accepts up to 128 printable US ASCII characters without a helper. The title bar reports actual guest pixels; [firmware mode selection](graphics/widescreen.md) is separate from window scaling.

## Experimental networking

Networking is off by default. The [disk-only network lab](network-lab.md) supports virtual USB Ethernet with restricted networking or opt-in IPv4 NAT. The desktop trial demonstrated web browsing with CDC-NCM. RNDIS previously acquired a lease but timed out on DNS. Neither the adapter's packet counters nor the browser observation establish sustained performance. Never replace a bound package in place. See the [offline engine upgrade and rollback procedure](engine-upgrade.md) for an existing system lab.

## Windows ARM64 installer

[Download Windows 11 ARM64 from Microsoft](https://www.microsoft.com/software-download/windows11arm64). For older media, see [Microsoft's UEFI CA 2023 update instructions](https://support.microsoft.com/help/5053484) or [MORPH's experimental optical ISO patcher](secure-boot-lab.md#optical-iso-patcher). The patcher creates a separate file, never edits the original, and supports only one verified boot-image pair.

## Installer smoke test

```powershell
.\target\release\morph.exe boot-test C:\path\to\qemu-system-aarch64.exe C:\path\to\Windows-arm64.iso C:\path\to\test-vm
```

Defaults to WHPX, one vCPU and 2 GiB RAM for the installer smoke test only. `--diagnostic-tcg` explicitly selects software emulation with two vCPUs. `--headless` exposes QMP over stdio without a network listener. No guest disk or network is attached by default. Optional `--cpus N` and `--memory-mib N` configure 1–4 vCPUs and 1024–8192 MiB of guest RAM (256 MiB increments). MORPH checks available host memory and requires an additional 1024 MiB reserve before launching. The VM process is assigned to a Windows Job Object at creation time using PROC_THREAD_ATTRIBUTE_JOB_LIST, with a committed-memory cap equal to guest RAM plus 1024 MiB and kill-on-close cleanup. The handle list is limited to standard streams plus two dedicated pipes only in the opt-in TPM lab. Forced launcher termination was tested against its exact QEMU child. Job limits are not guarantees of total hypervisor memory, working set or power consumption, or a security sandbox. This is not a complete Windows 11 installation profile; the normal installation requires more memory, disk and TPM/security configuration.

QEMU `virt` RAM starts at 1 GiB. WHPX and experimental firmware profiles keep `highmem=off` up to 3072 MiB; larger requests enable high RAM while keeping GIC redistributors, PCI ECAM and PCI MMIO low. Standard diagnostic TCG retains its default mapping. `tools/launcher_smoke.py` checks the configured RAM via QMP before input. In the [4096 MiB WHPX test](secure-boot-lab.md#four-gib-cold-boots), WinPE independently reported 4086.18 MiB of physical memory ranges extending above 4 GiB. Launch requires at least 5120 MiB of available host RAM.

Status: On Snapdragon X, two [experimental dual-vCPU WHPX cold boots](native-timer-investigation.md#experimental-qemu-dual-vp-clock-gate) first matched the Windows 11 Setup screen at 46.1 and 46.2 seconds. WinPE reported `10.0.26100.9457` and `NUMBER_OF_PROCESSORS=2`. A [separate NVMe test](nvme-lab.md) verified that WinPE wrote a file and read it back after a fresh cold boot on the same private disk. Neither clock experiment is enabled by default. This is an installer environment, not an installed Windows system. [Guest Secure Boot was off](sp804-experiment.md#guest-secure-boot-baseline) with the empty firmware template. [Enrolled firmware](secure-boot-lab.md#enrolled-winpe-cold-boot) rejected unsigned EFI code and the legacy-signed installer. With the updated 2023 optical copy, WinPE reported Secure Boot **on** under WHPX. With the [experimental Windows QEMU TPM backend](tpm-lab.md#windows-qemu-backend), WinPE identified **Trusted Platform Module 2.0** and reported its `tpm.inf` driver started. A [combined 4096 MiB test](tpm-lab.md#combined-4-gib-cold-boots) verified a guest file, Secure Boot and the TPM driver across four ISO cold boots of one VM with persistent flash, encrypted TPM state and a disposable 256 MiB NVMe disk.

The separate [Windows 11 Home installation](system-boot-lab.md#first-iso-free-boot) reached [first-run setup](system-boot-lab.md#first-run-setup) and later the [desktop](proof-of-concept.md). These are different milestones from the WinPE smoke test above.

Historical direct-BIOS invocation. The paired QEMU and EDK2 artifacts from Actions runs `49039256495` and `49035527834` have expired. This example records the argument layout; a clone does not supply matching inputs:

```powershell
.\target\release\morph.exe boot-test C:\path\to\qemu-system-aarch64.exe C:\path\to\Windows-arm64.iso C:\path\to\test-vm --headless --experimental-firmware C:\path\to\QEMU_EFI.fd --cpus 2 --memory-mib 2048
```

Stop unless you have matching, independently hash-verified diagnostic artifacts. Experimental mode checks the pinned QEMU SHA256SUMS manifest, all listed executable/DLL bytes, and firmware before executing QEMU, and rejects additional unlisted executables/DLLs in its directory. The diagnostic `--experimental-hashes MANIFEST_SHA256 FIRMWARE_SHA256` option is for separately qualified builds with pre-established trusted pins, never for working around a failed verification. It does not relax the system lab’s enrollment checks. This is integrity checking, not signature verification or validation of all QEMU data files and dependencies. This direct-BIOS mode does not persist UEFI variables and has no graphical frontend beyond QMP framebuffer capture. No automatic TCG fallback occurs. See [boot lab](boot-lab.md) and [SP804 experiment](sp804-experiment.md) for measured results and limitations.

## Persistent experimental firmware

Historical CI run `49072788418` (artifacts expired) produced separate 64 MiB code and variable images in `edk2-sp804-pflash` and a distinct security-capable `edk2-sp804-secure` variant. Use `--experimental-firmware` with the padded code image, `--experimental-hashes` with independent QEMU manifest and code SHA256 pins, and `--experimental-vars-template VARS.fd SHA256` with the matching padded variable template. The VM must be a managed directory under `%LOCALAPPDATA%\MORPH\vms`. The private writable flash is initialized once; its firmware code/template identity is checked on subsequent boots. Existing unbound experimental variable files are preserved and rejected rather than implicitly adopted. Use a new test VM directory for a new firmware pair. This identity is not a cryptographic authentication of guest variable contents. Use the [enrolled lab template](secure-boot-lab.md) for the Secure Boot experiment; a secure-capable build alone does not enroll keys or provide a virtual TPM.

## Optional private NVMe disk (experimental)

**Storage report:** `morph storage-report` shows the host space allocated to VM disks, other VM state, recovery backups and other files under `%LOCALAPPDATA%\MORPH`, plus volume free space above the 20 GiB system reserve. It does not read guest contents, delete anything or start a VM. Development builds under `target/` are separate. This snapshot skips reparse points and reports inaccessible files; it is not a launch admission check.

**Dynamic storage:** `disk-create <name> --dynamic` creates a blank, sparse NTFS file in a new managed VM directory. The guest sees 64 GiB; NTFS allocates space as the guest writes. `disk-info <name>` shows logical size, physical allocation and remaining possible growth while the VM is stopped. Use `--dynamic-disk` instead of `--private-disk` in `boot-test`. No file is converted or overwritten.

```powershell
.\target\release\morph.exe disk-create win11-test --dynamic
.\target\release\morph.exe disk-info win11-test
```

Allow **at least 52 GiB free for a new Windows system lab** (`win11-lab-*`) or **72 GiB for an ordinary dynamic disk**, plus space for flash and other VM state. The [guarded Windows profile](nvme-lab.md#guarded-system-disk) requires a matching QEMU build and checks growth in 1 GiB windows while retaining a 20 GiB reserve. Ordinary sparse disks still require all remaining growth plus 8 GiB. Neither policy physically reserves space. Run `py -3.14 -B tools/system_boot_lab.py --check-resources` to check fresh system disk headroom without launching anything. This saves allocation, not a license to overcommit. See the [dynamic NVMe tests](nvme-lab.md#dynamic-ntfs-storage) for results and limits. For TPM-bound Windows media inventory, use the [blank system disk procedure](nvme-lab.md#blank-system-disk-inventory) instead of precreating a disk. The [bounded QCOW2 lab](disk-ceiling.md) is separate and not part of `boot-test`.

**Fixed storage:**

```powershell
.\target\release\morph.exe disk-create nvme-test 256
.\target\release\morph.exe boot-test C:\path\to\qemu-system-aarch64.exe C:\path\to\Windows-arm64.iso "$env:LOCALAPPDATA\MORPH\vms\nvme-test" --headless --experimental-firmware C:\path\to\QEMU_EFI.fd --private-disk --memory-mib 1024 --cpus 1
```

This is a hardware smoke test, not a Windows installation configuration. Numeric disk creation allocates and zero-fills a fixed raw file, 256–131072 MiB in 256 MiB increments (up to 128 GiB), verifying full filesystem allocation before attachment, keeping at least 8 GiB free on the local volume. It refuses overwrite, backing chains, sparse/compressed/encrypted disks, reparse-point disk files and hard links. Writable storage is opt-in and confined to the managed VM directory; no physical host disks are attached. An exclusive handle locks the VM directory against other cooperating MORPH processes. QMP confirmed the writable 256 MiB raw NVMe device, read-only installer, and clean shutdown on the WHPX backend. In the experimental host-origin boot, WinPE DiskPart showed Disk 0 online with 256 MB free. The [later NVMe fixture test](nvme-lab.md) also verified writes and cold-read persistence. The runtime memory watchdog checks available host RAM once per second and terminates this VM after three consecutive readings below 512 MiB; this is emergency protection, not a graceful shutdown or a host-wide quota. The launcher also checks the VM volume's 8 GiB storage reserve before launch and once per second during execution. This sampled watchdog is not a hard disk quota.
