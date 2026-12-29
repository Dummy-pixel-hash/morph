# Offline prerequisites for a clean system lab

A fresh clone is **not** enough to install Windows. The historical Actions binaries are unavailable; the [source recipes](launcher-reference.md#what-a-clone-does-not-contain) are not verified byte-for-byte replacements. The checklist below can find missing or mismatched **local** inputs for a new lab, before provisioning a disk or running any supplied executable. It does not download, build, enroll keys, create files, probe WHPX or launch a guest.

## 1. Stage known inputs and pins

Use fixed local storage, separate directories for the QEMU and worker packages, and a private folder outside the checkout for reviewed references. Do not point the checklist at an existing VM, capture directory, raw disk or physical device. Do not use redirected paths, cloud placeholders or hard links. On non-Windows hosts, make sure the selected files are on local storage; the tool does not identify remote mounts there.

| Input | Where it comes from | Offline check |
| --- | --- | --- |
| Launcher | Reviewed native ARM64 launcher with the system disk guard. The usual release path is `target/release/morph.exe`; other paths in old notes are historical. Keep its independently recorded executable SHA-256. | `--morph` and `--morph-pin`: file hash and ARM64 PE header. |
| QEMU package | Stage the reviewed guarded, dual-gate, private-pipe TPM build. The historical desktop recipe is `sp804-dual-network-d3d11`; workflow defaults differ. Keep `output/qemu-system-aarch64.exe`, `SHA256SUMS`, and all listed EXEs and DLLs together. | `--qemu-dir` and `--manifest`: the independent **hash of `SHA256SUMS`**, then the exact EXE/DLL inventory, member hashes and ARM64 PE headers. No check of WHPX, TPM, graphics or network behavior. |
| Software TPM worker | Stage `morph-tpm-lab.exe` with its matching runtime files, away from the QEMU and guest tools. Obtain the reviewed worker **package fingerprint** used by `--tpm-lab-worker`, not the worker's individual file hash. | `--worker` and `--worker-pin`: the [existing fingerprint](../tools/verify_qemu_tpm.py) covers the worker and all adjacent EXEs/DLLs. The checklist also checks their ARM64 PE headers. |
| Firmware and template | Secure SP804 padded pair from the [EDK2 recipe](../.github/workflows/firmware-lab.yml) and a separate enrolled template from the [Secure Boot lab](secure-boot-lab.md#factory-template). The recipe pair is `edk2-aarch64-code.fd` and pristine `edk2-aarch64-vars.fd`; enrollment produces a different `edk2-aarch64-vars.fd` in a new directory. Do not use a writable VM vars image. | `--firmware` and `--vars-template`: 64 MiB each and fixed code/enrolled SHA-256 pins. Optionally pass `--pristine-vars` to check the known empty template separately; matching the pristine pin does not replace the enrolled template. |
| Installer | Separately obtain and verify licensed Windows ARM64 media and the compatible, separately prepared optical copy described in the [Secure Boot lab](secure-boot-lab.md). | `--iso`: reads the El Torito catalog and checks its UEFI boot image against the controller's fixed pin. Does **not** verify the rest of the ISO, its provenance or its live read-only attachment. |

Never create a pin from an unverified local copy to make this check pass. A `SHA256SUMS` supplied with an untrusted package is not independent evidence. If a pin or known-compatible input is missing, or if a fixed pin differs, stop. Do not edit pins, rename a different emulator to fit, or mix builds.

## 2. Check the private frame inventory

The [blank system disk inventory](nvme-lab.md#blank-system-disk-inventory) uses all three WinPE phases. Give the checklist one or more original QEMU `.ppm` captures per phase, explicitly listed. It checks the extension and file metadata only, rejecting empty files and repeated use of the same file. It does **not** open, hash or decode any frame, find files in capture folders, print paths, or certify which screen a file shows.

| Checklist option (repeat for reviewed alternatives) | What to confirm privately before using it |
| --- | --- |
| `--setup-reference FILE` | Windows Setup in WinPE, before Shift+F10. |
| `--prompt-reference FILE` | The WinPE command prompt after Shift+F10, before `ver`. |
| `--version-reference FILE` | The WinPE prompt displaying the expected `ver` output. |

The live [smoke controller](../tools/launcher_smoke.py) uses exact file bytes to match QEMU captures. Keep the original encoding and pixels, and review the phase and compatibility with your installer and display profile. Do not resize, transcode, or substitute public evidence, another phase's frame, a synthetic frame, or a just-observed frame that you have not reviewed. If the original approved files are unavailable, there is no validated public clean-room acquisition procedure in this checkout. **Stop before the inventory run.**

The later ISO controller's optical prompt is a **separate, optional** input (`--optical-ref FILE --optical-pin SHA256`). If using it, compare the actual file digest privately against the previously reviewed optical pin before the live run. The checklist verifies only presence, metadata and pin syntax; the live controller checks the digest. This prompt is not any of the three WinPE phases and is not used for disk-only sessions.

## 3. Run the offline check

Python 3.11+ and the standard library are sufficient for this check; the **live** system lab requires native Windows ARM64 Python 3.13+ and its own prerequisites. From the repository root, start without options to get the missing-input checklist:

```powershell
python -B tools/lab_prerequisites.py
```

Once staged, set each variable below to your own trusted local path or independent pin. The reference variables point to the previously reviewed private files, not new capture destinations.

```powershell
python -B tools/lab_prerequisites.py `
  --morph $morph --morph-pin $morphPin --qemu-dir $qemuDir --manifest $manifestPin `
  --worker $worker --worker-pin $workerPin --firmware $code --vars-template $enrolledVars `
  --iso $iso --setup-reference $setup --prompt-reference $prompt --version-reference $version
```

- `MATCH` names the artifact checks actually completed. `LAYOUT` means metadata only; no frame is approved by this tool.
- Exit `1` means a required or explicitly supplied input was blocked; exit `2` means bad arguments. Exit `0` means only the automated input checks passed.
- Output uses fixed labels and phase indices, not local paths, filenames or digests. Keep the command line, shell history, pins and files private as appropriate. Run against a stable staging area; this is not a filesystem sandbox or a substitute for checks at time of use.

## 4. Still manual, even after exit 0

Confirm provenance, compatible builds, reviewed media/frames, host and toolchain readiness, and available RAM and disk space with the [system boot checklist](system-boot-lab.md). Only then plan the **new** managed disk, isolated capture destination and [blank WinPE inventory](nvme-lab.md#blank-system-disk-inventory). That inventory is a separate state-changing lab run, not a preflight action. Review its evidence before any offline Setup attempt and keep the VM's disk, firmware and TPM bindings intact. Installation and a reviewed Setup-to-disk-only handoff are not established by this checklist or by public counters.
