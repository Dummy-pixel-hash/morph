# Windows VM Manager

Run `morph manager` to open the read-only inventory. Use **Refresh** (`Alt+R`) to update host headroom and rescan the list. The list is scrollable and selectable: press `Tab` to focus it and `Ctrl+C` to copy selected text. Press `Esc` to close the window.

**Host headroom** shows available physical RAM and free space available to your account on the managed volume. It shows how much RAM is missing from the desktop lab's 6144 MiB target with the viewer (the headless lab uses 5120 MiB), and any shortfall below the system lab's 20 GiB disk reserve. If a metric can't be measured safely, it is shown as unavailable.

The manager lists named VM directories directly under `%LOCALAPPDATA%\MORPH\vms`. It does not create this directory or scan backups, unmanaged VM paths, or files inside the guest. For each readable `disk.raw`, it shows:

- **Allocated:** host filesystem allocation, using the same metric as `morph storage-report`. Sparse holes do not count.
- **Capacity:** the raw image's logical length, not guest free space or proof that the disk is bootable.

A directory can have **No raw disk**. **Disk size unavailable** means MORPH could not safely measure it. Unsafe or inaccessible directory entries are reported as skipped. A missing inventory is empty; a storage access or validation failure is shown as an error. Refresh retries the snapshot; it is not live monitoring.

For `win11-lab-*` rows with a measured 64 GiB sparse disk, the manager also shows a storage target and any shortfall. A disk with zero host allocation has a **52 GiB** target (32 GiB for Setup plus the 20 GiB reserve). A disk with nonzero allocation has a **21–23 GiB** target (the same reserve, 1 GiB of headroom, and up to 2 GiB for remaining growth). Sizes can be rounded for display; storage shortfalls are calculated in bytes. The labels describe host allocation, not whether an OS is installed or bootable. Meeting the targets is not launch approval or a reservation; see the [system boot lab](system-boot-lab.md) for launch requirements.

The manager does not take VM locks, report running state, read disk contents, or change VM state. It cannot start, stop, edit, or delete a VM. Use `morph storage-report` for storage totals and backups.
