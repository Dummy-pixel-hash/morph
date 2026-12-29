# Windows 11 ARM64 desktop and web browsing on Snapdragon X

**MORPH booted an installed Windows 11 Home ARM64 guest from virtual NVMe on a Windows ARM64 laptop.** The operator reached the desktop, opened Microsoft Edge and loaded the Google homepage over HTTPS. The installation ISO was detached. The guest used WHPX hardware virtualization, not x64 translation or a fallback to TCG.

This was one operator-observed run on December 26, 2026. Network requests were slow and the desktop still felt laggy. It demonstrates a working path, not production readiness or a performance guarantee.

[Run counters (JSON)](evidence/windows-arm64-desktop.json) · [Offline codec demo](#try-the-network-code-without-a-vm) · [What it took](#desktop-lab-record) · [Security limits](security.md)

## From installer to desktop

These are milestones across multiple trials, not one uninterrupted boot. The small WinPE test disk was not the installed Windows disk.

| Stage | Evidence | Why it matters |
| --- | --- | --- |
| 01 · Installer | [Enrolled firmware](secure-boot-lab.md#enrolled-winpe-cold-boot) rejected unsigned EFI code and the legacy installer. Updated media reached WinPE with Secure Boot on. | Enforcement, not just a firmware setting. |
| 02 · Persistence | [Four cold boots](tpm-lab.md#combined-4-gib-cold-boots) with a disposable NVMe disk, firmware variables and encrypted TPM state. | A file survived a fresh process and WinPE saw the TPM driver. |
| 03 · Installation | On a fresh 64 GiB sparse disk, Setup requested a reset. [Windows Boot Manager started from NVMe](system-boot-lab.md#first-iso-free-boot) without an optical drive. | The controller checked the reset and device identities before a new process continued installation. A stopped process alone is not a restart request. |
| 04 · First run | [December 22](system-boot-lab.md#first-run-setup): the region screen appeared after another disk boot. | First-run setup is not yet a desktop. |
| 05 · Desktop | [December 26](network-lab.md#revision-6-alternative-cdc-ncm-adapter): Edge displayed an HTTPS page over virtual USB Ethernet and optional NAT. | A browser worked in this session. It does not establish reliable DNS, speed or compatibility. |

## What MORPH adds

Windows Hypervisor Platform runs the ARM64 virtual CPUs. QEMU supplies the virtual machine and devices. MORPH adds a Rust launcher, a controller that checks each boot, and changes to QEMU for storage, trusted boot, graphics, input and networking.

**Native ARM64** means the host and guest use the same instruction set. The Windows hypervisor executes guest instructions on the processor, while software still handles operations such as access to a virtual device. MORPH does not replace the hypervisor. Native execution does not tell us how often the guest must stop and wait.

![Architecture illustration: Rust and Python supervise a QEMU VM with WHPX, sparse NVMe, TPM, a RAM framebuffer and optional USB networking](assets/architecture.png)

One example is timekeeping. A guest expects to keep working between timer interrupts. In a [separate single-CPU experiment](whp-timer-reproducer.md), code reading two virtual device registers made just 32 passes with the architectural timer, versus 25,574 when the host signaled the interrupt instead. Both delivered 64 interrupts. This is a question about that host and workload, not a diagnosis of desktop lag or a speedup for Windows.

| Component | Configuration and source |
| --- | --- |
| Host | Snapdragon X, Windows 11 ARM64, 16 GiB RAM |
| CPU and memory | [Native launcher](../src/main.rs), 2 vCPUs, 4 GiB guest RAM, [dual-vCPU clock check](../tools/whpx_dual_gate.inc) before guest execution |
| Boot and persistence | [EDK2 with enrolled keys](secure-boot-lab.md), [per-VM software TPM with encrypted persistence](tpm-lab.md), [guarded sparse NVMe](nvme-lab.md#guarded-system-disk) |
| Display and input | [Host D3D11 presentation](../tools/morph_present_d3d11.inc) and [focused keyboard and pointer input](../tools/morph_input.inc). No physical GPU passthrough or guest 3D driver |
| Network | [CDC-NCM USB device](../tools/qemu_usb_ncm.inc), [NTB16 framing](../tools/morph_ncm.h) and [libslirp NAT policy](../tools/system_network.py). Networking is off by default |

## Evidence from the desktop session

The desktop and webpage are **manual observations**. The controller does not inspect browser contents, simulate account sign-in or make its own web requests. Its [sanitized report](evidence/windows-arm64-desktop.json) records a different set of facts:

| Observation | What it establishes |
| --- | --- |
| ISO absent, dual clock check accepted on attempt 5 | A disk-only session passed CPU admission. |
| TPM restored, 83 successful PCR extensions | The virtual TPM processed commands. This is not a measured-boot attestation. |
| NVMe allocation grew from 16.70 to 17.36 GiB | The 64 GiB disk consumed host space as the guest wrote to it. |
| 15,918 host submissions, 140 coalesced frames, no device losses | The host presenter ran. These counts are not guest FPS or a latency measurement. |
| NCM data interface active, DHCP ACK, gateway and resolver ARP, DNS and TCP in both directions | Traffic crossed the virtual adapter. Only the operator's browser observation shows that a page loaded. |
| Two host memory pauses, 902 MiB minimum available, operator stop | The session resumed under memory pressure. It did not end in a verified Windows shutdown. |

The [report generator](../tools/desktop_report.py) reads a **completed** private capture and exports selected counters and fixed event labels. It omits screenshots, paths, VM and account identifiers, raw logs, TPM state and packet contents. The report is a maintainer-provided record, not independent attestation. It is not a boot authorization file.

## Try the network code without a VM

The transition from RNDIS to CDC-NCM is a small part of the project that can be reproduced without Windows, QEMU, firmware, a network connection or a guest disk. From the repository root, use any C11 compiler:

```sh
cc -std=c11 -Wall -Wextra -Werror tools/test_ncm.c -o ncm-test
./ncm-test
```

On Windows with Clang, use `clang` in place of `cc`, output `ncm-test.exe` and run `.\ncm-test.exe`.

```text
PASS: 3002 CDC-NCM round trips, aggregation, short transfers and malformed tables
```

This compiles the **same codec** used by the virtual NIC. It checks every Ethernet frame length from 14 through 1,514 bytes at both supported USB packet sizes, independently constructed aggregate frames and malformed tables. The [libslirp fixture](network-lab.md#offline-dhcp-and-arp-check) additionally exercises DHCP and ARP in memory. Neither test establishes guest internet connectivity.

For the controller and reporting tests, use Python 3.11+ with the standard library:

```sh
python -B -m unittest discover -s tools -p "test_system*.py"
python -B -m unittest discover -s tools -p "test_desktop_report.py"
```

<a id="reproduce-the-full-lab-on-a-separate-machine"></a>

## Desktop lab record

**Not a reproducible installation guide.** The sequence below records the inputs and checks for an authorized experiment. Historical Actions artifacts have expired. Local build directories, reviewed reference frames and private state are not in this repository. Rebuilding from source does not guarantee the exact firmware hashes required by enrollment. See [source pins and missing inputs](launcher-reference.md#what-a-clone-does-not-contain). Stop if the verified components or evidence are missing; do not weaken checks or substitute hashes.

The lab requires a Windows ARM64 host with WHPX, licensed Windows ARM64 media and a new disposable managed VM. Never point these procedures at a physical disk or an existing Windows installation.

1. Follow the [build instructions](../README.md#build). The Rust launcher alone is not the complete VM. The lab uses [patched QEMU](../.github/workflows/qemu-lab.yml) (`sp804-dual-network-d3d11`), [matched EDK2 firmware](../.github/workflows/firmware-lab.yml) (`sp804-secure`) and the [software TPM worker](tpm-lab.md#windows-qemu-backend). Verify the selected artifacts and maintain their pins throughout the run.
2. Follow [Secure Boot enrollment](secure-boot-lab.md) and [blank system disk inventory](nvme-lab.md#blank-system-disk-inventory). The controller requires at least 52 GiB free for a blank system disk and 6 GiB available host RAM for the native viewer. Allow extra headroom.
3. Use the [Setup and disk-only handoff procedure](system-boot-lab.md). Keep the installer offline. Check for a guest-requested restart, not just a process exit. Continue from the same disk with no ISO. The original installation was later moved to the NCM-capable build using an [approved offline engine change](engine-upgrade.md).
4. For an authorized disk-only session, the desktop trial used these **additional controller options** alongside the required package, VM, firmware, TPM and handoff arguments:

   ```text
   --native-view --native-d3d11 --native-input --graphics-stats --profile
   --network nat --adapter ncm --maximum-seconds 3600 --max-restarts 2
   ```

   NAT can reach destinations on the host's network, including LAN services. The operator handles Windows setup and account choices directly. No credentials belong in MORPH or the repository.
5. Confirm that the guest reaches an interactive desktop. Open a public HTTPS page in the guest and verify that content loads. Record network delays and pauses as well as success. After a reviewed operator stop, `python -B tools/desktop_report.py <capture-directory>` prints the selected counters for this profile. Review the output before sharing; keep the capture directory private.

## What still needs work

- **Latency:** measure guest execution, DNS, connection setup, downloads and host presentation separately. A fast frame submission does not mean a responsive guest.
- **Reliability:** memory pressure can still interrupt a session. The bounded [restart recovery](system-boot-lab.md#following-windows-restarts-d1) for clock admission failures needs further hardware coverage.
- **Display:** the demonstrated guest resolution was 800×600. Fullscreen scales that image. The original firmware offers up to 1024×768. [Widescreen modes through 1920×1080](graphics/widescreen.md) are a separate build recipe, not deployed or hardware-qualified. D3D11/DXGI presents pixels on the host; there is no guest 3D acceleration or physical GPU passthrough.
- **Integration:** the [manager](manager.md) lists VMs by default. The [offline Start workflow](desktop-session.md) for a reviewed desktop still needs live validation. [Automatic two-way clipboard text](graphics/text-paste.md) has synthetic coverage, not a verified guest round trip. Both are separate from the browser evidence. See the [implemented versus planned comparison](../ROADMAP.md).

Independent reproductions are useful, especially on a different Snapdragon model or Windows build. The [standalone timer reproducer](whp-timer-reproducer.md) needs an ARM64 Windows host but no Windows ISO or QEMU. Share only non-identifying results and note which hardware paths you actually exercised.
