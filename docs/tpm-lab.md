# Native ARM64 software TPM investigation

The pinned QEMU build disables TPM emulation on Windows in `meson.build`. Its existing emulator backend requires Unix socket descriptor passing, so enabling its build flag alone is insufficient. The host's physical TPM must never be attached to a guest.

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

## Required subsequent gates

1. Verify entropy failure handling and durable recovery across host failures. Do not substitute mock TPM responses for a guest's TPM.
2. Restrict and authenticate local IPC ownership, separate state management from guest commands, implement cancellation and reset semantics, and avoid globally accessible simulator TCP ports.
3. Integrate the Windows-compatible backend with QEMU's TPM frontend and ARM64 ACPI/device model. Test real TPM startup, capabilities, PCR extend/read, NV state and reboot persistence.
4. Use a distinct private state per VM, proper restrictive ACLs, documented backup/reset behavior, and an isolated process identity. Do not claim hardware-backed attestation or resistance to a privileged host administrator.
5. Independently verify signed UEFI boot, key enrollment, measured boot and Windows guest TPM recognition. Secure Boot and measured boot are separate checks. No installation requirement bypass is part of this plan.

Upstream sources:
- https://github.com/microsoft/ms-tpm-20-ref/tree/ee21db0a941decd3cac67925ea3310873af60ab3
- https://github.com/microsoft/ms-tpm-20-ref/blob/ee21db0a941decd3cac67925ea3310873af60ab3/docs/BuildSystems/Build.CMake.md
- https://github.com/qemu/qemu/blob/20c0565dea3cafee2ac9f1e9e28b4ee2b1df7746/meson.build
- https://github.com/qemu/qemu/blob/20c0565dea3cafee2ac9f1e9e28b4ee2b1df7746/backends/tpm/tpm_emulator.c
