# Native ARM64 software TPM investigation

The unmodified pinned QEMU build disables TPM emulation on Windows in `meson.build`. Its existing emulator backend requires Unix socket descriptor passing, so enabling its build flag alone is insufficient. The host's physical TPM must never be attached to a guest.

The Microsoft/TCG TPM 2.0 reference implementation is a candidate for a native software core. Its simulator uses a TCP protocol, and its CMake build is experimental. The repository describes it as reference/test code, not a production security boundary.

## First gate: native core compilation

`.github/workflows/tpm-lab.yml` pins upstream revision `ee21db0a941decd3cac67925ea3310873af60ab3` and builds only the static TPM core with the CLANGARM64 toolchain and native OpenSSL headers. It checks the target architecture. No simulator, network listener, host TPM, guest state or binary distribution is involved. ARM64 and the chosen compiler combination are experimental; the workflow may uncover upstream portability issues.

CI run 49075303515 configured the native ARM64 build and reached C compilation, but failed in the OpenSSL bignum adapter (`BnToOsslMath.c`): the selected headers expose `BIGNUM` as an incomplete type while the reference adapter allocates it directly. This is a crypto-library compatibility blocker, not proof that ARM64 is unsupported. Do not work around it by inventing private OpenSSL structure layouts or downgrading to an unsupported library. A supported crypto adapter and actual linked command tests are required before proceeding.

## Alternative native library experiment

The pinned libtpms revision `49284ed738df59ef25716a084d57e9d97c4a2702` uses public OpenSSL allocation and conversion APIs rather than directly allocating opaque BIGNUM structures. Its maintained TPM 2.0 implementation is therefore an alternative candidate. Its upstream CI is Linux-focused, and its clock and file interfaces may require Windows portability work. The separate `libtpms-lab.yml` experiment builds a native ARM64 static library with Windows portability changes and tests it before any integration. A successful build alone will not establish secure state handling, Windows compatibility of the complete backend, or TPM compliance.

CI run 49077614707 configured successfully but failed compiling `tpm_library.c` because the native Windows CRT lacks POSIX `dprintf` and `vdprintf`. The next experiment supplies a narrow diagnostic logging adapter using a duplicated CRT descriptor and `vfprintf`, preserving ownership of the original descriptor. This does not modify TPM cryptography or command processing. CI run 49078552422 compiled the logging translation unit successfully, then encountered an unsupported OS branch in the TPM endian configuration and a missing POSIX networking header. The next experiment explicitly verifies the native compiler's little-endian target and uses Windows Winsock byte-order declarations. CI run 49079250181 advanced to TPM 2.0 interface compilation, where the upstream POSIX compiler branch declared SOCKET as int, conflicting with the pointer-sized Windows Winsock definition. The subsequent experiment selects the native Winsock declaration under _WIN32 while retaining the POSIX definition elsewhere. CI run 49086351152 resolved that conflict and reached RuntimeProfile.c, where the native toolchain lacked regex.h. The archived libgnurx package is no longer in the current CLANGARM64 repository. The next experimental build uses the maintained native PCRE2 POSIX adapter with explicit dot/newline and strict end-of-subject handling, fail-closed execution errors and capture-offset validation. PCRE2 does not guarantee POSIX leftmost-longest equivalence; upstream profile tests and additional differential malformed-profile tests are required before integration. CI run 49087014927 compiled the adapted RuntimeProfile.c and numerous TPM cryptographic and platform modules, then stopped at the simulator header's unsupported-platform error. The next build adds a narrow MinGW Windows branch using Winsock2 and Windows headers without defining MSVC compatibility macros. That build did not yet establish native test coverage.

### Native ARM64 test milestone

[Actions run 49114671638](https://github.com/Dummy-pixel-hash/morph/actions/runs/49114671638) at `4cc3b3b` built the static library on Windows ARM64 and passed all 10 upstream tests, with no skips, failures or errors. The test build uses Winsock byte-order declarations, checks `clock_gettime(CLOCK_MONOTONIC)` with MinGW winpthreads instead of Unix librt, and selects GNU `stat` on MSYS2 for the unchanged NVChip size check. Coverage includes primary key creation, PCR read, self-test, profiles, NV layout and upstream regression tests. This is a library milestone, not guest TPM integration. Isolation, persistence across real VM restarts, PCR extend, PCRE2 equivalence on malformed inputs, firmware integration and Windows recognition still need separate tests.

### Private pipe worker

[Actions run 49140147432](https://github.com/Dummy-pixel-hash/morph/actions/runs/49140147432) at `0276e84` passed the 10 upstream tests and verified the ARM64 `tools/tpm_lab_worker.c` executable. `tools/verify_tpm_worker.py` sent real TPM 2.0 commands through anonymous pipes. It checked SHA-256 PCR 10 before and after extend, wrote different values to the same NV index in two fresh TPMs, then restored each permanent blob in a separate process after Shutdown. PCR 10 cleared on cold startup and each NV value survived without crossing instances. Eight malformed/truncated requests were rejected. No fallback NVChip file was observed in the working directory.

The test parent holds the state in memory only. Limits: 4096 bytes per command/response, 128 commands, 512 KiB permanent state, 20 seconds per child. Positive-length entropy requests fail on OpenSSL failure rather than falling back to `rand()`. No TCP listener, physical TPM, QEMU guest or persistent VM state is involved. This is a trusted-parent lab protocol, not an authenticated guest interface or durable storage.

[Actions run 49151421266](https://github.com/Dummy-pixel-hash/morph/actions/runs/49151421266) at `d4de810` repeated these checks and verified the TPM 2.0 family property, nondecreasing `Clock`, incremented `resetCount` and zero `restartCount` across orderly cold starts. `TPMLIB_ValidateState` rejected a truncated and an all-zero permanent blob before startup. This does not authenticate state, prevent rollback or prove clock accuracy.

### Checkpoint before reply

[Actions run 49219429253](https://github.com/Dummy-pixel-hash/morph/actions/runs/49219429253) at `1447e4d` passed all ten upstream tests, the cold-start suite and `tools/verify_tpm_checkpoint.py`. In `--checkpoint-lab` mode each command produces a private state frame (empty if unchanged) before the TPM response. Only the trusted parent may acknowledge the frame. A negative or missing acknowledgement stops the worker without sending the command response. Never expose state or acknowledgement frames to guest software.

The native worker recovered an acknowledged NV value from the parent after forced worker termination without Shutdown or final export. A denied second write returned no TPM reply and restoring the last accepted checkpoint recovered the original value. Both TPM `Time` and `Clock` advanced across a 500 ms parent-thread delay. This tests neither host suspend/resume nor clock drift over long intervals. Checkpoints still live only in the test parent's RAM: parent failure, disk exhaustion, power failure, durable commits and rollback protection are not covered.

### Encrypted state across parent processes

[Actions run 49284782514](https://github.com/Dummy-pixel-hash/morph/actions/runs/49284782514) at `1755e64` passed the preceding suite and an independent Windows ARM64 persistence test. In this separate lab, `tools/tpm_state_lab.py` protects permanent state with current-user DPAPI plus a domain tag and a VM UUID supplied by the parent. The UUID is a binding, not a secret. A new VM gets an exclusive `0700` directory under native Windows Python 3.13+. Every changed checkpoint is encrypted, written to a fresh file, flushed and moved into place in the same directory with `MOVEFILE_WRITE_THROUGH` before the parent acknowledges the worker. Existing state is never silently replaced with a fresh TPM on failed load.

`tools/verify_tpm_state.py` restored a real TPM NV value in two new parent/worker pairs without relying on Shutdown or a final export. An injected `fsync` failure retained the prior encrypted file and withheld the reply. Wrong UUID, missing, oversized, truncated and modified state were rejected. Run `py -3.14 tools/verify_tpm_state.py` on Windows for just the disposable store tests. The CI-only worker argument adds the real NV tests. No production VM state, guest integration or physical TPM is involved.

Limitations: single trusted writer, no rollback prevention, no host power-cut test, and no protection against hostile code running as the same user. Python may retain plaintext in memory. A real integration must use the VM lock, secure the VM identity and parent directories, and plan for Windows profile loss or migration. The test parent does not expose storage controls to QEMU.

### Command-only relay and locality

`tools/tpm_relay_lab.py` is the disposable test supervisor for the opt-in QEMU backend. A trusted harness selects the worker, state directory, UUID and fresh/restore policy. The supervisor holds an exclusive Windows file handle from before loading the checkpoint until after worker exit. Cooperating parents cannot run two writers for one UUID. This lab lock does not replace the managed VM lock or protect against arbitrary same-user processes.

The frontend pipe accepts only one locality byte (0–4), big-endian 32-bit packet length and a TPM 2.0 packet (10–4096 bytes). Replies are a big-endian length and one TPM packet, including genuine TPM errors. The supervisor validates framing and forwards a separate `L` message to the worker. The worker obtains the command locality through the libtpms callback. Legacy `C` commands always use locality 0. Only the supervisor sees the checkpoint and acknowledges it after a successful commit. The lab exits on invalid framing, worker or storage failure. The private mode still caps commands at 128; checkpoint mode caps them at 4096. The standalone worker watchdog is 20 seconds. The diskless boot experiment uses a 300-second worker watchdog and a maximum 240-second guest test, not a long-running VM service.

Run the following with a trusted native build of the current worker in a private directory on Windows ARM64. The manual `libtpms-lab.yml` workflow also runs these checks. No simulator port, physical TPM, VM files or guest are needed.

```powershell
py -3.14 -B tools/verify_tpm_worker.py $worker
py -3.14 -B tools/verify_tpm_checkpoint.py $worker
py -3.14 -B tools/verify_tpm_state.py $worker
py -3.14 -B tools/verify_tpm_relay.py $worker
```

Local Snapdragon X testing used the pinned libtpms revision, Visual Studio LLVM 22.1.3 targeting native AArch64 Windows GNU, MSYS2 ARM64 dependencies and the lab portability changes. This was a separate direct compilation (including skipping the unused `<endian.h>` include in `Volatile.c` on Windows), not a new CI result. PCR 19 extension succeeded at localities 2 and 3 and returned `TPM_RC_LOCALITY` elsewhere, including a legacy command immediately after locality 2. The worker completed 256 consecutive clock reads. A second supervisor was denied while the first held the state; after terminating the first supervisor without export, a new process recovered its acknowledged NV value. Invalid frontend framing and worker control messages returned no response and left the encrypted file unchanged.

**Guest baseline:** the tested ARM64 WinPE `10.0.26100.9457` image lacks `tpmtool`. Use `tools/launcher_smoke.py --boot-security tpm-acpi` with the [pinned dual-gate boot](secure-boot-lab.md#four-gib-cold-boots) for an independent enumeration check. The no-TPM build reported the `HKLM\SYSTEM\CurrentControlSet\Enum\ACPI\MSFT0101` key missing. An ACPI key alone indicates enumeration, not functional TPM commands, measured boot or attestation.

## Windows QEMU backend

The `sp804-dual-tpm` variant in `.github/workflows/qemu-lab.yml` adds `tools/patch_qemu_tpm.py` after the SP804 and dual-VP patches and explicitly enables TPM. This Windows-only experiment builds `tools/qemu_tpm_morph.inc` as the sole TPM backend. The launcher supplies two dedicated pipe handles; QEMU uses the normal `tpm-tis-device` and ARM `virt` ACPI tables. The physical host TPM is never attached. QMP exposes neither pipe handles nor checkpoint controls. A broken transport latches failure rather than retrying commands whose commit status is unknown. Migration and a second startup in the same process are unsupported.

Local build: pinned QEMU `20c0565dea3cafee2ac9f1e9e28b4ee2b1df7746`, MSYS2 CLANGARM64 23.1.7, native Windows ARM64. The local tools-only environment used the matching source archive with its earlier host-origin change reversed, Python's Windows `Scripts` directory and no optional install-tree symlinks. The local executable SHA-256 was `dfdf7c516013e974538a1e46bbe89229962b4bc843e2235845f277bf473f1d80`. This is not an Actions build or a pin for other packages.

### Reproduce with trusted lab binaries

1. Use Windows ARM64 Python 3.13+ with no other MORPH or QEMU process running. First run `py -3.14 -B tools/verify_qemu_tpm.py $qemu $worker` on **trusted local binaries**. This directly executes both paths. The stopped 128 MiB TCG machines have no guest code running, media, network or installer. QMP must report exactly the `morph` backend and a single `tpm-tis` device. Separate qtest processes exercise the FIFO at `0x0c000000`. On Snapdragon X, startup, family 2.0, SHA-256 PCR 10 extend/read, PCR 19 locality rejection/acceptance and a persistent NV write passed. A new QEMU, relay and worker recovered the NV value and had a clear PCR 10. This is a **cold process** test, not a guest reset.
2. For the [enrolled diskless WinPE profile](secure-boot-lab.md#enrolled-winpe-cold-boot), substitute this variant's QEMU and independent `SHA256SUMS` pin. Use `--dual-gate --cpus 2 --memory-mib 2048 --boot-seconds 210 --trace-io --tpm-lab-worker $worker $workerDigest --boot-security tpm-driver` and the usual explicit local references. Use an **absent** `%LOCALAPPDATA%\MORPH\vms\tpm-lab-<id>` directory and a new private capture directory for each attempt. The controller creates a new identity; never use this path to recover an existing VM. Run the controller with Python 3.13+ as well. The worker fingerprint is SHA-256 over the lowercase ASCII filename, NUL and raw SHA-256 digest for every adjacent EXE/DLL, sorted by lowercase name. Obtain the expected fingerprint independently from the trusted build, e.g. from the project root:

   ```powershell
   py -3.14 -B -c "import sys; from pathlib import Path; sys.path.insert(0,'tools'); from verify_qemu_tpm import worker_digest; print(worker_digest(Path(sys.argv[1])))" $worker
   ```

3. The controller checks backend and device inventory before input and requires a successful startup and PCR extension before recording acceptance. Review the console manually. `--boot-security tpm-acpi` and `--boot-security secureboot` are separate fixed queries. The supervisor records aggregate counts only, not TPM packets, secrets or raw state. Keep all VM directories, logs and frames private.

### WHPX evidence and limitations

An initial WHPX test with the default physical-presence interface failed during device realization (`failed to unmap GPA range`). Its optional RAM window is 1024 bytes, below WHPX page granularity. Using `ppi=off` omits that auxiliary interface, not the TPM FIFO or Secure Boot. This variant does not support guest physical-presence operations. Two other launches were rejected by the clock gate; the gate was not relaxed.

Three subsequent cold boots used the 2023 optical copy, secure SP804 firmware, fresh enrolled flash, 2048 MiB and two WHPX VPs. No private disk or network was attached. Each reported 162 TPM transactions, one successful Startup and 84 successful PCR extensions, then clean QMP shutdown. On the two runs with return-code grouping, five non-success responses were `0x18b` (first handle not valid for the use): one NV_Read, two ReadPublic and two NV_ReadPublic. These were TPM responses, not pipe failures. No inference about the missing objects is made.

| WinPE query | Gate attempt | Setup observed | Visually reviewed result |
|---|---:|---:|---|
| `tpm-acpi` | 9 | 46.0 s | `ACPI\MSFT0101\1` present |
| `secureboot` | 11 | 45.8 s | `UEFISecureBootEnabled REG_DWORD 0x1` |
| `tpm-driver` | 39 | 45.8 s | `pnputil` identified Trusted Platform Module 2.0, `Status: Started`, `Driver Name: tpm.inf` |

This establishes driver startup in WinPE and real TPM activity during boot. It does not attribute all commands to Windows, validate an event log against PCRs, prove Setup eligibility or demonstrate persistent Windows installation.

## Combined 4 GiB cold boots

One disposable VM on Snapdragon X ran the secure firmware, read-only updated ARM64 ISO, two WHPX VPs, **4096 MiB**, a private 256 MiB raw NVMe fixture and the software TPM together. The first run created the identity. Three subsequent, independent launcher/QEMU/worker processes reopened the same disk, private variable flash and DPAPI-protected permanent TPM state. Each boot matched Setup, prompt and `ver`, passed the VM lock contention test and offline file check, and quit via QMP. No networking, physical TPM or host disk was attached.

| Diagnostic | Clock attempt | Setup observed | TPM commands | Reviewed WinPE result |
|---|---:|---:|---:|---|
| `--nvme-proof create` | 3 | 45.93 s | 162 | One file copied, prompt returned after dismount |
| `--nvme-proof read` | 6 | 45.88 s | 150 | `MORPH NVME PRIVATE WRITE TEST 01` read back |
| `--boot-security secureboot` | 32 | 45.78 s | 150 | `UEFISecureBootEnabled REG_DWORD 0x1` |
| `--boot-security tpm-driver` | 26 | 45.79 s | 150 | Trusted Platform Module 2.0, `Started`, `tpm.inf` |

Each session recorded one successful Startup and 84 successful PCR extensions. The initial run had five `0x18b` responses as above; each restored session retained one `NV_Read` (`0x14e`) returning `0x18b`. These are TPM status codes, not transport failures. The copy recorded 8 writes (7680 bytes); the read recorded 13 reads (169984 bytes) with zero writes. Neither reported a disk I/O error. The minimum sampled available host RAM across all four runs was 1700 MiB. Console verification was manual, not inferred from QMP or an exit code.

### Repeat this test

Use the trusted binaries, artifact pins, enrolled firmware, reference frames and `--tpm-lab-worker` from [the diskless procedure](#reproduce-with-trusted-lab-binaries). Use an **absent** `%LOCALAPPDATA%\MORPH\vms\nvme-lab-tpm-<id>` path, not a preexisting disk or diskless VM. Use 1–31 lowercase letters, digits or hyphens for the ID. Require at least 5120 MiB available host RAM. For all four passes set `--dual-gate --cpus 2 --memory-mib 4096 --boot-seconds 210 --private-disk --verify-lock --trace-io` and exactly one of the diagnostic options in the table, in order. Keep the same VM path but use a new private capture directory each time. Follow the [NVMe verification steps](nvme-lab.md#procedure). A failed initial pass may leave an incomplete fixture; use a new name rather than reinitializing it.

The first pass writes a create-only `tpm.identity` binding the TPM UUID, worker fingerprint, QEMU manifest pin and disk/flash file IDs and lengths. The firmware pair has its own binding. The launcher checks these under the VM lock, refuses to silently omit the TPM, and requires existing flash on restore. The relay locks the checkpoint before QEMU can inherit the pipes. On first boot it now exports the newly manufactured permanent state, commits it with user-scoped DPAPI and reloads it into the command worker before signalling readiness. Thus even a clock rejection before the first TPM command can leave a restorable identity. The standalone relay test proves this zero-command case. A fresh boot report describes the provisioning decision, not whether the command worker started from bytes. Each boot has a distinct summary file. Missing or damaged state must not produce a ready signal or a replacement TPM. The identity record detects accidental substitutions, not in-place modifications, rollback or hostile same-user changes. This is a cold boot from the **ISO**, not a guest reset, a system disk boot or a test of Windows installation eligibility.

For the [dynamic NVMe fixture](nvme-lab.md#dynamic-ntfs-storage) use `--dynamic-disk` instead of `--private-disk` and a new `nvme-lab-tpm-dyn-<id>` name. The combined test still requires 4096 MiB. After a rejected first launch, `--nvme-proof retry` requests the same copy on the existing fixture only if the proof is absent, the original marker is intact, and all TPM, flash and disk bindings validate. Use a new capture directory. Never use `create` on an existing VM or regenerate a lost TPM. Older incomplete runs without a saved checkpoint cannot be recovered this way.

## Required subsequent gates

1. Verify entropy failure handling and durable recovery across host failures. Do not substitute mock TPM responses for a guest's TPM.
2. Restrict and authenticate local IPC ownership, separate state management from guest commands, implement cancellation and reset semantics, and avoid globally accessible simulator TCP ports.
3. The [system installation profile](system-boot-lab.md) now boots without the ISO and restores the bound software TPM and firmware. The [desktop trial](proof-of-concept.md) used that path. Guest shutdown behavior and repeated recovery under resource pressure still need validation.
4. Use a distinct private state per VM, proper restrictive ACLs, documented backup/reset behavior, and an isolated process identity. Do not claim hardware-backed attestation or resistance to a privileged host administrator.
5. Independently verify signed UEFI boot, key enrollment, measured boot and Windows guest TPM recognition. Secure Boot and measured boot are separate checks. No installation requirement bypass is part of this plan.

Upstream sources:
- https://github.com/microsoft/ms-tpm-20-ref/tree/ee21db0a941decd3cac67925ea3310873af60ab3
- https://github.com/microsoft/ms-tpm-20-ref/blob/ee21db0a941decd3cac67925ea3310873af60ab3/docs/BuildSystems/Build.CMake.md
- https://github.com/qemu/qemu/blob/20c0565dea3cafee2ac9f1e9e28b4ee2b1df7746/meson.build
- https://github.com/qemu/qemu/blob/20c0565dea3cafee2ac9f1e9e28b4ee2b1df7746/backends/tpm/tpm_emulator.c
