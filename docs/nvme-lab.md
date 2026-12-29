# Disposable NVMe write and cold-read test

This checks private raw disks. It is not an installation profile or a host disk utility. WinPE boots from the read-only installer on both passes. Keep `-no-reboot`, the [pinned dual-VP lab configuration](native-timer-investigation.md#experimental-qemu-dual-vp-clock-gate), no network, and the paired SP804 pflash images. Run one bounded guest at a time. Check available RAM and disk space first.

## Procedure

These hardware tests require [separate verified builds and private reference frames](launcher-reference.md#what-a-clone-does-not-contain). A fresh checkout alone is insufficient. For a system installation inventory, skip the marker tests and go to [blank system disk inventory](#blank-system-disk-inventory).

1. Use `tools/launcher_smoke.py` with the normal pinned dual-gate boot arguments, local reference frames, `--cpus 2 --memory-mib 2048 --boot-seconds 210 --private-disk --verify-lock --trace-io --nvme-proof create`. Supply an **absent** `%LOCALAPPDATA%\MORPH\vms\nvme-lab-<id>` directory as `--vm` and an unused local capture directory. Use lowercase ASCII letters, digits and hyphens for the ID. The `nvme-lab-tpm-` prefix is reserved for the [combined TPM fixture](tpm-lab.md#combined-4-gib-cold-boots). Do not precreate the disk. Do not combine with DiskPart.
2. The launcher invokes `morph disk-fixture` to create a new directory and 256 MiB fully allocated raw file. Its non-active MBR partition contains a fixed 255 MiB FAT16 volume with one marker, `MORPH.ID`. No host mount, physical disk or host format command is used. `disk-create` still makes a blank disk. A failed launch may leave a disposable fixture; use a new name for each create attempt.
3. The controller verifies the QMP media and NVMe inventory, expected path, lock and gate. After matching Setup, prompt and version frames, it asks guest cmd.exe to copy the existing `C:\MORPH.ID` to `C:\PROOF.TXT`. A second fixed command requests `fsutil volume dismount c:` only if the proof exists, allowing WinPE to flush filesystem metadata before QMP quit. Review the actual copy and dismount frames. If the disk is not C:, do not assume a successful write.
4. After launcher exit, the offline reader checks the same file identity, fixed layout, both FATs, distinct allocated clusters, lengths and exact marker bytes. It never mounts the image. This is a fixture-specific check, not a filesystem consistency checker. A `PASS` does not certify guest console output.
5. For a second cold boot use the same VM path, a **new** capture directory and `--nvme-proof read`. The controller verifies the existing proof before launch and after shutdown. It sends `type C:\PROOF.TXT`, not another copy. Confirm `MORPH NVME PRIVATE WRITE TEST 01` appears as output in the new guest frame. Keep VM state, captures, ISO and logs local.

## Observations

One create attempt rejected before firmware because preflight found no narrow clock interval. A subsequent attempt admitted on calibration 64. WinPE reported one file copied. After a 12-second wait and QMP quit, two successful writes totaling 1024 bytes and marker data in a new cluster were **not** enough: neither FAT allocated the cluster and the root directory lacked the new entry. The offline validator correctly rejected it. This motivated the guest dismount step. QMP quit is not a guest OS shutdown.

With the dismount step and a longer wait, a fresh write pass admitted on attempt 26. Setup matched at 76.7 s and `ver` at 88.2 s. Visual review showed one file copied and a return to the prompt after dismount. Eight writes totaling 7680 bytes were recorded, with no reported I/O errors. After clean QMP exit the offline check found both the original and the independent proof file.

A separate launcher process cold-booted WinPE on the same private disk and variable flash. Preflight admitted on attempt 26, Setup matched at 46.0 s and `ver` at 57.4 s. At 65.6 s visual review showed `type c:\proof.txt` returning `MORPH NVME PRIVATE WRITE TEST 01`. The read pass recorded 13 reads totaling 169984 bytes, no writes and no I/O errors. Offline checks passed before and after; no VM or controller remained. This demonstrates one guest file surviving a clean process restart, not crash safety, a bootable installed disk or in-place WHPX reset.

### Four GiB retest

With the [updated ISO and enrolled firmware](secure-boot-lab.md#four-gib-cold-boots), repeat steps 1–5 using `--memory-mib 4096 --boot-seconds 240`, the secure code and enrolled template pins, and a new disposable fixture. The write run recorded 8 writes (7680 bytes); visual review showed one file copied and a return to the prompt after dismount. A separate cold read returned the exact marker with 13 reads (169984 bytes) and no writes. No I/O errors were reported. Both lock checks, offline file checks and QMP shutdowns passed. The disk was still a 256 MiB test fixture, not an installation target.

## Dynamic NTFS storage

`morph disk-create <name> --dynamic` creates an empty 64 GiB sparse `disk.raw` on local NTFS. The first `disk-info <name>` reported **0 allocated bytes** on the test host. NTFS, not a QCOW2 overlay, supplies zero-filled holes. Creation marks the new file sparse before setting EOF directly, then checks allocation and writes the completion record last. Existing directories and unknown or incomplete images are not adopted. `--dynamic-disk` uses QEMU's raw offset 0 and explicit size 68719476736. The fixed disk path continues to reject sparse files. Guest discard is ignored: deleting guest files does not guarantee host reclamation. Copying a sparse disk with an unaware tool can allocate its entire logical size.

Ordinary sparse disks still need room for all remaining growth plus 8 GiB. Only `win11-lab-*` uses the incremental policy below. Neither policy reserves physical space against other processes. Avoid concurrent large allocations.

### Guarded system disk

Use the `sp804-dual-tpm` variant with `tools/patch_qemu_sparse.py` applied to the pinned Windows backend. The Rust launcher requests `file.morph-reserve=21474836480` on the system NVMe file only. An old QEMU fails on this option. Inventory and Setup check the QMP graph, including the reserve, underlying file, raw offset and 64 GiB limit. The virtual size never changes. No disk format conversion or persistent counter is needed.

- The launcher requires 52 GiB available for a new blank system disk. For a populated system disk the minimum is 21 GiB plus the lesser of remaining growth and 2 GiB. These are launch checks, not recurring shutdown thresholds.
- QEMU serializes threaded writes for that image. Before dispatch it samples actual NTFS allocation and free space on the volume identified by the open handle. It charges touched 64 KiB allocation units conservatively, including partial units, checks a 256 MiB buffer above the 20 GiB reserve and grants up to 1 GiB of additional growth at a time. Rewrites may also be denied near the limit. Failed checks latch a write failure; subsequent writes cannot be silently replayed. Physical capacity exhaustion, other users consuming the same volume and power loss are not covered by a global quota.
- The system controller pauses at less than 21.5 GiB free and resumes at 22 GiB (lower thresholds near full virtual capacity). A pause retains the original session deadline. A blocked write is terminal, not a pause. The launcher retains the independent emergency stop below 20 GiB. Neither stop guarantees filesystem consistency.

On the guarded ARM64 build, the following disposable test verified the QMP graph, simulated a denial with an intentionally impossible **higher** reserve, received NVMe Write Fault without growth, then reopened normally, crossed a full growth window, flushed and cold-read the expected patterns. The 1040 MiB write plus three sparse allocation units occupied 1,090,715,648 bytes. Expected negative controls print `No space left on device` and `Input/output error`; these do not mean the host was filled.

The original command used the [local guarded build](system-boot-lab.md) under `target/guard-build`. Those binaries are not included. For a separately qualified build, `$Launcher` is the trusted `morph.exe`, `$GuardedPackage` is the matching QEMU directory and `$ManifestPin` is the independently verified SHA-256 of its `SHA256SUMS`. This test creates a disposable image and writes over 1 GiB. Do not run it alongside a VM.

```powershell
py -3.14 -B tools/verify_dynamic_nvme.py $Launcher $GuardedPackage --guard-manifest $ManifestPin --rollover
```

### Device test without Windows media

This earlier test used a [specific pinned package](disk-ceiling.md) in the local directory `target/dual-ci-49135284492`. It is not a substitute for guarded system storage. Run only with the matching verified package, a trusted launcher and no other VM.

```powershell
py -3.14 -B tools/verify_dynamic_nvme.py $Launcher $PinnedDualPackage
```

The test verifies the package, creates a unique disposable managed disk and uses QEMU's qtest stdio protocol on a stopped, isolated 128 MiB ARM `virt` machine. No installer, firmware execution, physical device or host mount. It checks the actual NVMe namespace and issues 4 KiB writes at the beginning, midpoint and last legal range. Crossing the boundary and starting beyond it both returned `0x4080` (LBA Range, Do Not Retry). After Flush and a new QEMU process the three patterns matched, an untouched area read zero, and allocation remained 196608 bytes. Successful runs remove only their generated files.

### Blank system disk inventory

`tools/launcher_smoke.py --system-disk create --disk-inventory` provisions an **absent** `win11-lab-<id>` directory under the managed VM root. Supply the [combined profile](tpm-lab.md#repeat-this-test) pins, TPM worker, reference frames, lock and trace flags, 4096 MiB RAM and two VPs. Replace `--private-disk` and `--nvme-proof` with these two options; do not precreate a disk. The new disk has no test partition. Its allocated length must be zero before the initial binding. Use `--system-disk restore` for the same VM on subsequent boots; missing identities are not regenerated.

The controller verifies the QMP disk path, logical limit, allocation and TPM inventory. After matching Setup, prompt and `ver`, it sends only `echo list disk | diskpart` to WinPE and captures the console for manual review. It does **not** partition, format or install Windows. The system profile cannot run fixture copy/dismount commands. This is separate from the marker tests below. The [December 17 inventory](system-install-checkpoint-20261217.md) showed a single 64 GB unallocated disk with zero host data allocation before and after. Use the [current system boot checklist](system-boot-lab.md) for a new attempt; inventory restore is for still-blank disks only.

### WinPE storage-only test

Follow the [marker procedure](#procedure), **not** the blank system inventory, with the secure SP804 code, enrolled template, updated read-only ISO, `--dynamic-disk` **in place of** `--private-disk`, and an absent `nvme-lab-dyn-<id>` VM path. This test does not attach a TPM. It uses a 255 MiB FAT16 marker partition on the sparse 64 GiB disk, not an installation volume. The reserved sector count positions the next file cluster at a new 64 KiB boundary. `--nvme-proof create` and `read` retain the raw disk, lock, reference-frame, offline marker and reserve checks. The [combined TPM profile](tpm-lab.md#repeat-this-test) uses a different namespace and requires 4096 MiB.

On Snapdragon X, one initial attempt failed clock admission. Two subsequent WHPX boots with 1536 MiB reached Setup at 76.44 s and 61.38 s. The copy pass reported 8 writes totaling 7680 bytes; QMP allocation increased from 262144 to 327680 bytes. The cold read recorded 14 reads totaling 169984 bytes, zero writes and no further allocation. No disk I/O errors were reported. The console showed one file copied, then the expected marker on the next boot; both offline checks passed. This demonstrates sparse growth and cold persistence, not installation eligibility.
