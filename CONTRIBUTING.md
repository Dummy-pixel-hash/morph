# Contributing to MORPH

Start with a small, observable result. You can contribute without a VM: run the [C11 network demo](README.md#offline-demo), add a malformed-frame fixture, or report where the [build instructions](README.md#build) stopped making sense. See the [roadmap](ROADMAP.md) and [code of conduct](CODE_OF_CONDUCT.md).

## Compare ARM64 timer behavior

On one Snapdragon X host, foreground code completed **32 iterations** with the architectural timer and **25,574** with host-pended interrupts. Both runs delivered 64 interrupts. We do not know why. A result without this slowdown is just as useful.

This is an **optional hardware experiment**, not a unit test. Only on a host you are authorized to test, with Windows Hypervisor Platform already enabled, follow the [three-probe reproducer](docs/whp-timer-reproducer.md#reproduce) in a separate fresh clone. Use `072c728` for comparison. The probes execute synthetic ARM64 code in a WHP partition; no QEMU, Windows ISO, guest disk or network is needed to run them.

[Search existing reports](https://github.com/Dummy-pixel-hash/morph/issues?q=is%3Aissue+timer) or [open a hardware report](https://github.com/Dummy-pixel-hash/morph/issues/new?template=hardware_report.yml). Include:

- CPU model, Windows edition and build, `WinHvPlatform.dll` version and exact MORPH revision.
- Each probe option and its `PASS:` and `MMIO run latency:` lines, or a sanitized error. `PASS` means completion, not normal latency. Separate repeated runs and note missing results.

Remove identifying paths, hostnames, serials and account details. Never upload raw logs, screencaptures, disks, firmware variables, TPM state, clipboard text, keys or license information. See [hardware access limits](docs/security.md). For suspected vulnerabilities, use [security guidance](SECURITY.md), not an issue.

## Test a change offline

Work from current `main` on a topic branch, **not** the comparison revision. On ARM64 Windows with native stable Rust MSVC, Visual Studio ARM64 C++ tools, Windows SDK and Python 3.11+, run from the repository root:

```powershell
cargo test --locked --offline
python -B -m unittest discover -s tools -v
```

These tests do not boot a guest. Python discovery uses the standard library. The RNDIS descriptor and [DNS profiling](docs/network-lab.md#separate-dns-delay-from-usb-delivery) fixtures can skip without `clang` or `cc`; [firmware source checks](docs/graphics/widescreen.md) can skip without a pinned `MORPH_EDK2_SOURCE`. The [opt-in WHPX fast-path checks](docs/whpx-fastpath.md) require pinned QEMU source under `target/upstream/qemu` or `MORPH_QEMU_SOURCE`. Report skips separately. The bounded storage utility experiment is not part of this suite. Do not run lab workflows or hardware tests just to satisfy a PR checklist.

## Submit a patch

1. For a new device, permission, format or workflow, discuss the use case, trust boundary and failure behavior before writing a large patch.
2. Keep the diff focused. Preserve SPDX notices, resource guards, offline defaults and independently established pins. Include a regression test or explain why one is missing.
3. Describe expected and observed behavior, commands, toolchain and untested paths. For hardware changes include the host build if tested. Distinguish synthetic tests, explicit software emulation and WHPX execution. Never infer hardware success from compilation.
4. Review the staged diff for private data and generated files. Submit a pull request with enough context for someone else to repeat the safe checks.
