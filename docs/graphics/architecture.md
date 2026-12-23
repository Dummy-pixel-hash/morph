# MORPH native graphics: architecture

**Status: source only, not compiled or exercised.** This changes a selectable host display path, not Windows guest rendering. The installed package, networking build and VM state are untouched.

```mermaid
flowchart LR
  guest["Guest DWM / app"] --> ram["RAMFB linear guest scanout"]
  ram --> listener["QEMU display callback / BQL"]
  listener --> master["Bounded master + accumulated row damage"]
  master --> snapshot["Single presenter-owned snapshot"]
  snapshot --> gdi["GDI on HWND thread"]
  snapshot --> dxgi["Optional D3D11 worker / flip swap chain"]
  dxgi --> host["Host hardware / compositor"]
  ui["Focused HWND messages"] --> queue["128-event queue + reset latch"]
  queue --> bh["Main-loop bottom half, bounded retry timer"]
  bh --> usb["Virtual USB keyboard and tablet"]
```

### Ownership and limits

The emulation thread borrows a CPU-readable pixman image only during the callback. A format-aware adapter accepts BGRX/BGRA, positive stride and a checked last-row extent. Maximum source width/height is 3840×2160; source span/stride are separately limited to 64 MiB, including padding. Caller must supply a valid pixman surface. Tight, host-owned rows drop padding. The producer try-locks, compares rows and unions changes across publications. Generation advances on mode/format/invalidation; sequence advances on change. Unsupported format and producer allocation failure publish a blank generation when required.

The single consumer copies only dirty rows (all on a new generation); no GDI, D3D or DXGI call occurs under the mailbox lock. Its snapshot persists across exposures. Failed snapshot allocation leaves damage unacknowledged. There is no frame queue or shared guest pointer. Two 31.64 MiB maximum virtual reservations are committed to their observed high water; damage masks occupy 272 bytes apiece. Windows allocation granularity, page tables, GPU buffers and system/driver allocations are additional. There is no zero-copy claim for unified memory.

### Input, pause and shutdown

Only focused messages in this HWND are accepted. Motion coalesces; overflow drops the queue and latches a full release. Keyboard input is never tapped globally. The UI schedules a QEMU bottom half under the input lock; the protected pointer is detached before deletion. A bottom half drains at most six events; a one-shot 2 ms main-loop timer handles remaining events or contention. No idle input timer. Focus/capture loss, minimize, VM pause/resume, view resizes and explicit disarm reset the input state. Release is retained while paused and applied after resume. There is no lifetime input quota. Events are stamped with displayed surface generation; stale geometry is not dispatched.

The D3D worker owns the device, immediate context, flip chain, uploads and submission; the Win32 thread pumps input, window messages and shutdown even during GPU calls. A Win32 stop event takes precedence. The UI keeps the HWND alive and pumps messages until the worker finishes releasing DXGI; the QEMU main loop never joins a device driver thread. QEMU release disconnects the VM handler/listener, detaches the bottom half, cancels the timer and frees the keyboard before dropping its reference. No new process or service is started. A hung kernel driver cannot be made responsive by user-mode C; retain existing job watchdogs. GDI paints synchronously on the UI thread (a limitation of the baseline); its device injection still runs independently on the main loop.

### Future virtio-gpu 2D, not implemented

`morph_consume_surface` accepts a validated QEMU DisplaySurface rather than a RAMFB address. A later alternative console could use the same entry point; this commit does not attach a second device, listener, cursor or guest driver. For ARM use virtio-gpu-pci rather than VGA assumptions. Evaluate EDID negotiation, QEMU mode/hotplug notifications, 2D RESOURCE_CREATE/ATTACH_BACKING/TRANSFER_TO_HOST_2D/SET_SCANOUT/RESOURCE_FLUSH, cursor queue and f/w boot-to-driver handoff. Damage notifications from a trusted bounded CPU scanout could reduce static row scans; never treat a texture handle as a linear pixman mapping. Verify matching ARM64 INF, PCI ID, catalog, publisher and Windows acceptance before any later independent fixture. [QEMU device](https://www.qemu.org/docs/master/system/devices/virtio/virtio-gpu.html), [virtio-win](https://github.com/virtio-win/kvm-guest-drivers-windows), [virtio specification](https://docs.oasis-open.org/virtio/virtio/v1.3/virtio-v1.3.html). A display-only driver enables modes, not guest D3D.
