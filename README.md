<a id="morph"></a>
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/brand/header-dark.svg">
  <img src="docs/assets/brand/header.svg" alt="MORPH" width="340">
</picture>

# ARM64 desktop virtualization on Windows

MORPH is an **experimental, source-only** toolkit for running ARM64 virtual machines on Snapdragon PCs with Windows. It pairs a Rust launcher with patched QEMU and Windows Hypervisor Platform (WHPX).

**Windows 11 inside Windows 11:** on a Snapdragon X laptop, an installed Windows 11 Home ARM64 guest booted from virtual NVMe without the installer. The operator reached the desktop and loaded a public HTTPS page in Edge.

[Read the proof of concept](docs/proof-of-concept.md) · [Inspect the run counters](docs/evidence/windows-arm64-desktop.json) · [Try the offline demo](#offline-demo) · [Contribute](CONTRIBUTING.md)

## What works today

| In the lab | Limits |
| --- | --- |
| Two hardware-virtualized ARM64 CPUs, 4 GiB RAM, 64 GiB sparse NVMe, controlled cold restarts | One demonstrated configuration. Clock checks can require retries and memory pressure can pause the VM. |
| Secure Boot enforcement in WinPE, persistent software TPM 2.0 with encrypted state | Separate firmware, enrolled keys, TPM worker and verified builds required. Not a certified sandbox. |
| Win32 keyboard and mouse, fullscreen, hardware D3D11/DXGI host presentation | Sluggish interaction at 800×600. No guest audio, guest Direct3D acceleration or physical GPU passthrough. |
| Experimental USB CDC-NCM Ethernet with opt-in IPv4 NAT | Offline by default. DNS and web requests can be inconsistent. |

The [VM manager](docs/manager.md) is read-only by default. A separate [desktop supervisor](docs/desktop-session.md) offers a Start button for an already installed, pinned lab VM. [Two-way text sharing](docs/graphics/text-paste.md) has synthetic tests, not end-to-end guest verification. There is **no installer or downloadable VM**, and no established near-native performance benchmark.

## Offline demo

Run the virtual Ethernet adapter’s [actual packet codec](tools/morph_ncm.h) from the repository root. Only a C11 compiler is required. No VM, network access or Windows media needed.

```sh
cc -std=c11 -Wall -Wextra -Werror tools/test_ncm.c -o ncm-test
./ncm-test
```

In Windows PowerShell with GCC, replace `cc` with `gcc`, use `-o ncm-test.exe` and run `.\ncm-test.exe`. Expect `PASS: 3002 CDC-NCM round trips, aggregation, short transfers and malformed tables`. This checks framing and error handling, not internet connectivity.

## Build

On Windows ARM64, use native stable Rust 1.88 or newer (`aarch64-pc-windows-msvc`), Visual Studio C++ tools for ARM64 and the Windows SDK with `WinHvPlatform.lib`:

```powershell
cargo build --locked --offline --release
.\target\release\morph.exe --help
cargo test --locked --offline
```

**This builds the launcher only.** The [desktop lab record](docs/proof-of-concept.md#desktop-lab-record) describes separately built components and licensed Windows ARM64 media. Historical artifacts have expired. A fresh clone cannot reproduce that installation on its own.

## Architecture

MORPH’s Rust launcher has no third-party Rust dependencies. It checks resources and starts patched QEMU under Windows process limits. A Python controller verifies the boot configuration and restart handoff. QEMU supplies the virtual machine and devices; Windows Hypervisor Platform (WHPX) runs the ARM64 guest CPUs on ARM64 hardware.

[![Desktop lab architecture: host supervisors, QEMU guest, WHPX, storage, presentation and optional network](docs/assets/architecture.png)](docs/proof-of-concept.md#what-morph-adds)

## Documentation

<a id="design-constraints"></a>
<a id="windows-arm64-installer"></a>
<a id="installer-smoke-test"></a>
<a id="persistent-experimental-firmware"></a>
<a id="optional-private-nvme-disk-experimental"></a>

- **Launcher:** [design constraints](docs/launcher-reference.md#design-constraints), [Windows media](docs/launcher-reference.md#windows-arm64-installer), [smoke test](docs/launcher-reference.md#installer-smoke-test), [persistent firmware](docs/launcher-reference.md#persistent-experimental-firmware), [NVMe](docs/launcher-reference.md#optional-private-nvme-disk-experimental)
- **Boot:** [Setup and disk handoff](docs/system-boot-lab.md), [Secure Boot](docs/secure-boot-lab.md), [TPM](docs/tpm-lab.md), [offline engine changes](docs/engine-upgrade.md)

<a id="experimental-native-display"></a>
<a id="experimental-networking"></a>

- **Desktop:** [native display and input](docs/performance.md#d3d11-and-host-counters), [resolution limits](docs/graphics/widescreen.md), [disk-only networking](docs/network-lab.md), [GPU research](docs/research/gpu-acceleration.md)
- **Research:** [performance plan](docs/performance.md), [standalone ARM64 timer reproducer](docs/whp-timer-reproducer.md), [clock investigation](docs/native-timer-investigation.md)

## Roadmap and contributing

The [roadmap](ROADMAP.md) starts with reproducible inputs and measurements. A useful first contribution is a [timer comparison](CONTRIBUTING.md#compare-arm64-timer-behavior) on a different Windows build. No Snapdragon? Try the codec, improve a synthetic test or report a confusing step. See [contributing](CONTRIBUTING.md) and the [code of conduct](CODE_OF_CONDUCT.md).

## Security

Use trusted guests only. Networking and clipboard sharing cross trust boundaries. Read the [hardware and security limits](docs/security.md) and [reporting guidance](SECURITY.md) before sharing a finding.

## License

The Rust launcher is [MIT-licensed](LICENSE). File-specific SPDX terms apply. Marked QEMU integrations, the guest helper and fixtures are licensed under the [GNU GPL version 2](LICENSES/GPL-2.0.txt) or, at your option, any later version. External components have their own licenses. Supply your own licensed media; no Windows images, firmware or QEMU binaries are included.

MORPH builds on [QEMU](https://www.qemu.org/), [Microsoft WHPX](https://learn.microsoft.com/en-us/virtualization/api/hypervisor-platform/hypervisor-platform), [TianoCore EDK2](https://github.com/tianocore/edk2), [libtpms](https://github.com/stefanberger/libtpms) and [libslirp](https://gitlab.freedesktop.org/slirp/libslirp).
