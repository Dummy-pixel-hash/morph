# Offline engine upgrade for an installed system lab

`tools/engine_upgrade.py` changes which verified QEMU package a single installed `win11-lab-*` VM can use. It never starts QEMU or a TPM worker. It supports one hop away from the original Setup engine and an explicit return to it, not arbitrary upgrade chains. The normal boot path still rejects a mismatched package. Do not substitute binaries in place or hand-edit any identity.

**Scope of recovery:** This is an engine switch, not a guest snapshot. Rollback restores the original binding against the **current** disk, NVRAM and encrypted TPM. It cannot undo Windows updates, driver changes, disk damage or other writes made on a later boot. Before the first live trial, arrange a consistent private backup of all guest state if you need point-in-time recovery. Do not independently restore old TPM or firmware files. The utility does not claim power-loss recovery, tamper resistance against another process running as the same user, or cryptographic rollback protection.

## 1. Plan without writing

Close the VM. Keep the original and candidate packages and launchers in separate directories. Record the expected SHA-256 pins independently from the trusted builds, not from files of unknown origin. Use the exact reviewed ISO Setup result; a disk-only result or watchdog exit cannot replace it. The VM name is a direct child of `%LOCALAPPDATA%\MORPH\vms`, not a disk path. Use Windows Python 3.13+.

```powershell
$engine = @(
  '--vm', $VmName,
  '--original-launcher', $OriginalMorph, '--original-pin', $OriginalMorphPin,
  '--original-qemu', $OriginalQemu, '--original-manifest', $OriginalManifestPin,
  '--new-launcher', $CandidateMorph, '--new-pin', $CandidateMorphPin,
  '--new-qemu', $CandidateQemu, '--new-manifest', $CandidateManifestPin,
  '--worker', $Worker, '--worker-pin', $WorkerPin,
  '--firmware', $Code, '--vars', $EnrolledTemplate, '--handoff', $SetupResult
)
py -3.14 -B tools/engine_upgrade.py @engine
```

The plan checks the ARM64 packages, launcher hashes, pinned worker, firmware and original Setup evidence. It acquires the existing VM and TPM writer locks exclusively and opens state files without write/delete sharing. The disk must be populated, sparse and 64 GiB logical on local NTFS. Disk and flash file IDs must match the binding and the separate storage and firmware records must agree. The checkpoint is hashed as ciphertext only. The plan records allocation and last-write metadata, **not a full disk content hash**. A successful plan is not proof of a bootable guest, valid decrypted TPM state, driver support or GPU functionality.

## 2. Approve the exact plan separately

Review the source and target manifests and the VM name. Keep the plan digest private. Only after explicit approval of the change, repeat the same command with `--approve $UpgradeDigest`. This recomputes the plan under both locks. If state changed, review a new plan rather than substituting the new token automatically.

The utility writes the original binding and the exact approval receipt first in the VM's private `engine-history` directory. A staged binding is flushed and read back. One same-volume write-through rename replaces `tpm.identity`, changing **only** its manifest line. The UUID, worker, disk and flash fields stay byte-identical. The disk, flash, encrypted checkpoint, original Setup evidence and both packages are untouched. No boot or networking is enabled by committing the change.

Interrupted before promotion: the old binding stays authoritative. Pending files are never boot authorizations. If interrupted around promotion, compare the current binding hash with the source and target binding hashes in the reviewed receipt. If neither matches, stop; do not regenerate state. A retry will not overwrite a conflicting archive. The file ID of the active binding is included in each plan to prevent accidental reuse after a completed switch and rollback.

## 3. Boot and return

Only when a live session is authorized, use the [disk-only controller](system-boot-lab.md) with the candidate launcher and package pins, the unchanged `--handoff` and `--engine-receipt $UpgradeDigest`. Start offline. The controller validates the receipt digest, current binding, archived original binding, VM name, worker, firmware and original Setup hash. It independently checks that undoing just the manifest substitution reproduces the approved Setup identity. Rust and the TPM supervisor still enforce the current binding directly. The same receipt is required on controlled cold restarts. Guest networking and graphics remain separate opt-ins.

For engine rollback, stop the VM and run `py -3.14 -B tools/engine_upgrade.py @engine --rollback $UpgradeDigest`. Review the **new** rollback digest; only then repeat with `--approve $RollbackDigest` as well. The retained original package and launcher must still verify. Rollback can proceed even if the candidate binaries are missing; their original pins must match the receipt. Once the original identity is restored, use the original launcher/package and Setup handoff **without** `--engine-receipt`.
