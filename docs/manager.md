# Windows VM Manager

Run `morph manager` to open the read-only inventory. Use **Refresh** (`Alt+R`) to update host headroom and rescan the list. The list is scrollable and selectable: press `Tab` to focus it and `Ctrl+C` to copy selected text. Press `Esc` to close the window.

**Host headroom** shows available physical RAM and free space available to your account on the managed volume. It shows how much RAM is missing from the desktop lab's 6144 MiB target with the viewer (the headless lab uses 5120 MiB), and any shortfall below the system lab's 20 GiB disk reserve. If a metric can't be measured safely, it is shown as unavailable.

The manager lists named VM directories directly under `%LOCALAPPDATA%\MORPH\vms`. It does not create this directory or scan backups, unmanaged VM paths, or files inside the guest. For each readable `disk.raw`, it shows:

- **Allocated:** host filesystem allocation, using the same metric as `morph storage-report`. Sparse holes do not count.
- **Capacity:** the raw image's logical length, not guest free space or proof that the disk is bootable.

A directory can have **No raw disk**. **Disk size unavailable** means MORPH could not safely measure it. Unsafe or inaccessible directory entries are reported as skipped. A missing inventory is empty; a storage access or validation failure is shown as an error. Refresh retries the snapshot; it is not live monitoring.

For `win11-lab-*` rows with a measured 64 GiB sparse disk, the manager also shows a storage target and any shortfall. A disk with zero host allocation has a **52 GiB** target (32 GiB for Setup plus the 20 GiB reserve). A disk with nonzero allocation has a **21–23 GiB** target (the same reserve, 1 GiB of headroom, and up to 2 GiB for remaining growth). Sizes can be rounded for display; storage shortfalls are calculated in bytes. The labels describe host allocation, not whether an OS is installed or bootable. Meeting the targets is not launch approval or a reservation; see the [system boot lab](system-boot-lab.md) for launch requirements.

The standalone manager does not take VM locks, report running state, read disk contents, or change VM state. It cannot start, stop, edit, or delete a VM on its own. Use `morph storage-report` for storage totals and backups.

## Desktop session consent

For a [desktop session](desktop-session.md), use the supervisor with native Windows Python 3.13 or newer. If `python` points to an older interpreter, use the [version selection instructions](desktop-session.md#one-time-local-setup).

```text
python -B tools/desktop_session.py --profile <file> --profile-pin <sha256> --manager <exe> --manager-pin <sha256>
```

For an offline V1 profile, the supervisor verifies the pinned profile and calls `morph manager --select-start <vm-name>` for one exact `win11-lab-[a-z0-9-]{1,32}` name. This internal mode alone never boots anything. It shows the target and a fixed offline session: 2 vCPUs, 4 GiB RAM, D3D11, local input, 60 minutes, no automatic restarts.

**Start** is enabled only when the exact name has a populated 64 GiB sparse disk, its storage target is met and at least 6144 MiB of RAM is available. Refresh updates eligibility. Click **Start**, press `Alt+S`, or focus it and press `Space` to recheck and approve. Enter never approves. Only approval prints `MORPH_START_V1 <vm-name>` followed by one newline for V1. Escape or closing the window cancels successfully with no stdout. The supervisor remains responsible for launch checks and starting the VM.

A separately reviewed [V2 profile](desktop-session.md#start-options) uses `--select-options` instead. Its dialog offers a firmware resolution guide, independent Internet and clipboard checkboxes, and an optional local preference record. Neither saved settings nor opening the dialog grants access. Only explicit Start emits `MORPH_START_V2 <vm-name> <mode> <internet> <clipboard> <remember>` with one newline and three `0`/`1` bits. The pinned supervisor rejects a wrong target, unsupported mode, unavailable capability or different protocol version.

A V3 profile uses `d` in the clipboard capability position and expects `MORPH_START_V3` with the same fields. Here the checkbox explicitly approves the VM reading and replacing new text for one connection. It is always unchecked initially. The guest user must still connect. This is not enabled in V1, V2 or the standalone manager.
