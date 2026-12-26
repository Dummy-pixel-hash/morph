# Windows VM Manager

Run `morph manager` to open the read-only inventory. Use **Refresh** (`Alt+R`) to rescan. The list is scrollable and selectable: press `Tab` to focus it and `Ctrl+C` to copy selected text. Press `Esc` to close the window.

The manager lists named VM directories directly under `%LOCALAPPDATA%\MORPH\vms`. It does not create this directory or scan backups, unmanaged VM paths, or files inside the guest. For each readable `disk.raw`, it shows:

- **Allocated:** host filesystem allocation, using the same metric as `morph storage-report`. Sparse holes do not count.
- **Capacity:** the raw image's logical length, not guest free space or proof that the disk is bootable.

A directory can have **No raw disk**. **Disk size unavailable** means MORPH could not safely measure it. Unsafe or inaccessible directory entries are reported as skipped. A missing inventory is empty; a storage access or validation failure is shown as an error. Refresh retries the snapshot; it is not live monitoring.

The manager does not take VM locks, report running state, read disk contents, or change VM state. It cannot start, stop, edit, or delete a VM. Use `morph storage-report` for storage totals, backups and host free space.
