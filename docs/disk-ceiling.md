# Bounded QCOW2 storage experiment

**QCOW2 lab only.** The launcher uses managed raw disks, either fully allocated or [explicitly sparse on NTFS](nvme-lab.md#dynamic-ntfs-storage). It does not attach QCOW2. The lab creates its own temporary image, never an existing VM or physical drive. It does not attempt to install Windows.

```powershell
python tools/bounded_disk_lab.py target/dual-ci-49135284492 --paused-inventory
```

Use the local package from [Actions 49135284492](https://github.com/Dummy-pixel-hash/morph/actions/runs/49135284492). The tool checks its pinned manifest SHA-256 and executable/DLL inventory and hashes before running any binaries. Without `--paused-inventory` it uses only `qemu-img` and `qemu-io`. The optional inventory creates a stopped 128 MiB QEMU machine (`-S`, TCG, no installer, no network) and inspects it via private QMP stdio before quitting. No guest instructions are needed. Do not run alongside other guests.

## Design and observed behavior on Windows ARM64

The block graph is `NVMe → qcow2 (64 GiB logical) → raw (offset 0, explicit size) → ordinary host file`. The raw layer rejects I/O past its fixed range. This is different from an unconstrained sparse QCOW2 file and from a watchdog that notices an exhausted host volume after the fact. This experiment reserves all bytes of the current **physical extent**, not all 64 GiB of logical space. The 8 GiB host reserve remains a separate check.

`qemu-img create` marked the seed sparse on this host. The probe copies only the initial metadata into a new regular file, checks the header and writes actual zero padding. It rejects sparse, compressed, encrypted, redirected or multi-link extents. The lab only handles its own short-lived files. Its header check is not a validator for imported images.

On Snapdragon X, both 32 MiB and 48 MiB extents appeared in QMP with the same 64 GiB logical size, one NVMe attachment and no backing chain. The probe wrote distinct patterns at the start, middle and last 4 KiB of the virtual address space, plus an 8 MiB range. A subsequent 28 MiB write hit `ENOSPC` without expanding the host file. Previously committed data survived reopening, an untouched region read as zero and an in-place overwrite worked. Offline growth to 48 MiB let the entire failed range be retried and read back. A second oversized write hit the new ceiling. `qemu-img check` passed at each checkpoint. Both extents and all test data were disposable.

## Before enabling installation

- A failed multi-cluster request may be partially written. Passing `qemu-img check` verifies image metadata, not a guest filesystem or the atomicity of the failed request. The lab retries the entire range.
- Prove how the actual NVMe frontend reports a full extent to the guest. Do not assume a generic block error policy pauses the VM. Test early low-space warnings and a controlled stop, timeouts, interrupted allocation and recovery before enabling overcommit.
- Integrate under the launcher's VM lock, path, full-allocation, job and reserve checks. Persist and validate the approved extent separately; never auto-grow or silently fall back to uncapped QCOW2. Restrict metadata and backing/data-file references before opening existing images.
- A 64 GiB address space backed by a few MiB is not installation capacity. Use adequate real storage for the Windows image, guest updates, QCOW2 overhead and host reserve. The existing 64 GiB fully allocated raw path needs at least 72 GiB free before firmware and other overhead.
