# Performance work on Windows ARM64

The [desktop proof of concept](proof-of-concept.md) reached Windows 11 and loaded an HTTPS page in Edge. The operator reported slow network requests and sluggish interaction. The run was not a controlled benchmark. Do not boot a guest, run a hypervisor probe, attach devices or change the pinned VM to collect numbers without a specific request. The offline checks below need neither QEMU nor a VM.

## Order of work

| Priority | Work | Evidence needed before changing the default |
| --- | --- | --- |
| 1 · A1 | Separate host CPU, memory, NVMe, display and input costs | Repeatable baseline on the pinned profile; compare with profiling off |
| 2–4 · B1, B2, B3 | Direct display, keyboard, then pointer | Frame pacing, interaction latency, correct key/button releases on focus loss |
| 5 · A3 | Investigate clock and interrupt stalls | Correlate slow intervals with the [timer diagnostics](native-timer-investigation.md); keep clock admission intact |
| 6–7 · C2, C1 | [Virtual USB Ethernet and opt-in IPv4 NAT](network-lab.md), web browsing observed | Measure DNS, connection, TLS and page-load times separately; keep the default offline |
| 8 · C3 | GPU acceleration research | Establish host API, QEMU backend and signed guest-driver compatibility before promising guest 3D |
| 9–12 · D1, A4, A2, A5 | [Bounded restart handling](system-boot-lab.md#following-windows-restarts-d1) implemented early; then memory, CPU, storage | Compare one change at a time; retain guard, TPM and persistence checks |

Physical device assignment is later research, not a prerequisite for display or networking.

Use the [offline comparison tool](desktop-comparison.md) to check two finalized sessions for configuration differences, pauses, missing evidence and resource stops before interpreting their measurements.

## A4: live launcher log reads

The controller scans newly appended launcher stderr for storage, TPM transport, display and network markers. It reads in blocks of at most 16 KiB and keeps marker state rather than the transcript. An unchanged log costs zero bytes on this scan; for example, 100 unchanged polls of an 8 MiB log avoid 800 MiB of reads into Python, not necessarily 800 MiB of physical disk I/O. The launcher owns the append-only log. Admission and final reporting still read the full log. A TPM transport failure found at shutdown vetoes a restart even if the process exited between polls.

This reduces controller work, not the guest memory requirement or the job cap. The desktop trial paused and recorded a minimum of 582 MiB host memory available; that does not establish the cause of the pressure or how much this change will help on a live run.

## A1: optional system profile

`tools/system_boot_lab.py` accepts `--profile` on an explicitly authorized [system lab](system-boot-lab.md) run. It does not change launcher arguments, pinning, RAM, devices, networking or the deadline. Without the flag there are no additional QMP requests, process queries or output files. On controller completion, look for `performance.json` beside the normal private `result.json`. The performance report contains numeric observations and fixed labels only; the surrounding directory still contains private screenshots and VM records. Keep it local. Performance data is never restart evidence.

- `first_capture_ms` is time from just before launcher creation to the first prepared capture, **not** Windows boot time. The first capture may be blank. Measure setup or desktop milestones separately by reviewing the guest state.
- After the first frame, at most once every five seconds of active sampling, the controller queries the process owning both QMP vCPU threads and checks its image path. It uses read-only Windows counters and one `query-blockstats` request. Sampling skips storage pauses and low-memory iterations. It adds no screenshots. The QMP reply budget for stats is 500 ms. Missing counters disable further periodic samples, not the VM safeguards. Check `sampling_error` before comparing runs.
- `qemu_cpu_cores` and `controller_cpu_cores` are process user + kernel time divided by monotonic wall time (1.0 = one busy logical core). They exclude the separate viewer and are not total hypervisor load or guest CPU utilization. Working set and private commit are sampled QEMU bytes, reported as maxima in MiB, not total guest memory or virtualization overhead.
- Disk rates use changes in completed operations, bytes and service time for `private-disk` over the actual sample window. They exclude optical media, firmware, backing nodes and screenshot writes. Mean request time is null when idle. This measures the observed workload, not peak SSD speed. No rate is reported with fewer than two samples. Pauses between samples count as elapsed wall time; compare only like workloads without pauses.
- `screendump`, `frame_preparation` and `input_dispatch` report counts and nearest-rank p50/p95 milliseconds. Preparation includes hashing, decoding and publication where needed. Dispatch measures QMP acknowledgement, not key-to-photon latency. These counters do not measure viewer FPS, guest frame rate, or WHPX exits. Existing instrumented builds use `tools/summarize_whpx_profile.py` for exit windows; the guarded build is not assumed to include those probes.

For later comparisons, keep the build, firmware, vCPU/RAM, backing disk, power mode and screen workload constant. Separate boot, idle and interaction windows. Record stop reason and guard activity alongside the measurements. Never treat a resource stop as a completed benchmark.

## A4: controller event memory

The QMP reader keeps the last 32 events and counts every `SHUTDOWN` before discarding older entries. Events no longer accumulate in the reply queue during frame preparation or pauses. The offline restart fixture feeds 4,098 events around four replies; only the greeting, replies and EOF enter the queue (6 puts instead of 4,104). The duplicate shutdown still disqualifies a restart. This bounds pending event history, not guest RAM or total host memory. It does not establish that event bursts caused the observed low-memory pauses.

## B1: native display preview

The default system controller still uses QMP `screendump`. It hashes each fresh capture but reuses the last published PNG and its dimensions if the pixels and header are identical. A new input number is announced independently of image publication, including after a rejected action. This cuts redundant work on unchanged screens; it is not a real-time display backend.

The separate `sp804-dual-view` build variant applies `tools/patch_ramfb_view.py` to the standalone `ramfb` device. The new property defaults off. Only an authorized disk-only `--native-view` controller run requests `--experimental-native-view` from the launcher, which sets `ramfb,id=morph-ramfb,x-morph-view=on`. The controller retains its QMP inventory, status, resource, clock and lifecycle checks, but never captures a screen or consumes input files in this mode. The viewer remains read-only unless explicitly armed as described below. Confirming window close requests an operator stop, **not a guest shutdown**. Missing or failed window creation stops the preview; there is no automatic fallback.

**Do not replace a bound VM's package in place.** Its TPM identity includes the QEMU manifest. Use a separately qualified fixture or an explicitly approved [offline engine transition](engine-upgrade.md). The launcher still requires the exact active manifest.

`hw/display/ramfb.c` reports whole-screen updates even for identical pixels. The listener compares active rows, accumulates damage in a private buffer and transfers changes to a presenter-owned snapshot. It drops a refresh rather than blocking emulation on a busy mailbox. The visible refresh request is 33 ms for GDI or 16 ms for D3D11, with backoff on quiet or hidden windows. These are polling targets, not measured frame rates. Host scaling preserves aspect ratio; resizing does not change guest resolution. No network endpoint, shared guest memory handle or extra process is needed.

Only little-endian XRGB/ARGB 32-bit surfaces through 3840×2160 with positive stride and a source span up to 64 MiB are displayed. Unsupported surfaces clear the view. Two CPU buffers can commit about 63.3 MiB combined at 4K; GPU assets and driver overhead cost additional shared memory and are not fully covered by the job's private commit cap. An operator used the D3D11 viewer on a live Windows guest. No controlled comparison of frame rate or responsiveness has been made.

### Input after idle

The idle scan interval can reach 250 ms. Dispatching a current-generation input now resets that backoff and requests the active interval on the QEMU main loop (16 ms D3D11, 33 ms GDI). No synchronous draw, upload or new worker is involved. A screenshot viewer or older pinned QEMU package does not gain this change from the Python controller alone. The hidden-window fixture exercises both schedules, not live input-to-display latency.

### D3D11 and host counters

The manual workflow variants `sp804-dual-d3d11` and `sp804-dual-network-d3d11` compile SM4 shaders with the ARM64 Windows SDK FXC, embed DXBC in the QEMU display unit, and link graphics libraries to the system emulator. The latter also includes the [network lab](network-lab.md); runtime networking stays off by default. The SDK version and build input hashes are recorded in `shaders.json`.

On a separately authorized disk-only trial, `--native-view` selects GDI. Adding `--native-d3d11` requests hardware-only presentation. The controller waits for the HWND and the first successful nonempty D3D submission before arming requested input or networking. Window creation alone is insufficient. Missing startup markers or permanent renderer failure stop the session without automatic fallback. `Ctrl+Alt+Enter` toggles borderless fullscreen in the focused viewer.

`--graphics-stats` is independent of `--profile` and works with either native backend. `result.json` identifies the presenter and whether the controller observed readiness. When requested it also records report status (`saved`, `missing`, `invalid`, `write-failed`). A single valid [host counter report](graphics/performance.md) is stored as `graphics.json` in that boot's private capture. Missing reports are not zero counters. These metrics do not measure guest FPS.

Host GPU presentation of this framebuffer and guest 3D acceleration are different projects. The pinned tree's `hw/display/meson.build` checks for both virglrenderer and OpenGL for the virgl backend. A successful host build alone does not establish a signed Windows ARM64 graphics driver or accelerated guest rendering.

### Guest resolution, not just window scaling

The [pinned EDK2 RAMFB driver](https://github.com/tianocore/edk2/blob/3d244c3b364bd4e21261380662186d064659161c/OvmfPkg/QemuRamfbDxe/QemuRamfb.c) initializes 800×600 and lists only 640×480, 800×600 and 1024×768. Its [console defaults](https://github.com/tianocore/edk2/blob/3d244c3b364bd4e21261380662186d064659161c/OvmfPkg/Include/Dsc/OvmfDisplayPcds.dsc.inc) request 1280×800, which is missing from that table. GraphicsConsoleDxe tries 800×600 when the preference is unsupported. Fullscreen scaling cannot add desktop pixels.

The optional `sp804-secure-wide` firmware workflow variant extends the table with 1280×720, 1280×800, 1600×900 and 1920×1080. The existing 800×600 startup mode and indices are retained. Firmware reserves the largest 32-bit framebuffer (about 7.91 MiB instead of 3 MiB). These are firmware GOP modes, **not** live Windows resize or a guarantee Windows will select a mode. Test the native viewer, not the fixed 800×600 screenshot viewer. The firmware must be built and qualified separately with its own approved pins and Secure Boot checks. The engine-only upgrade cannot change a bound VM's firmware. Never edit the existing VM's NVRAM or replace its firmware in place.

## B2/B3: focused local input (experimental)

For an explicitly authorized **manual** trial on a compatible test fixture, `--native-view --native-input` requests both the viewer and input. Neither flag is on by default. The controller checks the disk, TPM, vCPUs, memory, clock gate, window-ready marker and running state first. It then checks that `x-morph-input` is off, enables it via QMP and verifies readback. The title changes to `MORPH - ARM64 (local input)` when the display can accept events. The title includes actual guest dimensions. [Typing host text](graphics/text-paste.md) requires a menu action each time; automatic two-way sharing requires a separate opt-in, a guest helper and session consent. Neither uses a global keyboard hook, keystroke logging, synthetic controller input or network endpoint for input. This is not a sign-in or credential handling workflow.

Only the focused viewer handles Win32 key and pointer messages. Scan codes preserve physical keys and extended modifiers; the guest handles its own layout and repeat. Windows keys and host shortcuts such as Alt+F4 are not grabbed. Mouse coordinates use the same letterboxed viewport as rendering. Presses outside it are ignored; captured drags clamp to the guest edge. Left, middle and right buttons use separate reports, and partial vertical wheel deltas accumulate.

The UI thread coalesces adjacent pointer motion in a bounded queue. QEMU drains at most six events per main-loop callback, independently of frame refresh, with no lifetime input quota. Focus or capture loss, minimize, guest mode changes and overflow discard pending input and request releases. Paused guests defer releases until running. Guest keyboard layouts, USB queue behavior and live input latency remain unverified.

## A3: separate long VP runs from slow device handling

The optional `sp804-dual-profile` lab build applies the WHPX profiler on top of `sp804-dual-view`. For a desktop comparison, the manual QEMU workflow also accepts `variants` set to `["sp804-dual-network-d3d11","sp804-dual-network-profile-d3d11"]`. The second variant adds WHPX counters to the first variant's dual clock gate, TPM, sparse guard, D3D11 viewer and USB network models. Neither uses the legacy MMIO batching experiment. A build does not enable networking or run a guest.

Keep the power mode, guest workload, native display options, explicitly chosen network mode, and controller profiling flags identical across both runs. Only the instrumented engine emits `MORPH_WHPX_PROFILE` lines; `--profile` by itself cannot turn those on. Use `tools/summarize_whpx_profile.py` on the private launcher log. Compare with `performance.json`, `graphics.json` and, for profiled NAT/NCM sessions, [DNS and USB counters](network-lab.md#separate-dns-delay-from-usb-delivery). These reports cover different intervals. Do not equate a long VP run with a slow exit handler, or infer a cause from totals alone.

The combined variant is a build recipe, not a hardware result. Do **not** swap a bound VM's manifest or package. Live comparisons need separate qualified test fixtures and explicit authorization.

For an existing private log, `py -3.14 -B tools/summarize_whpx_profile.py <launcher-stderr.log>` reads counters only. No VM or screenshots are required. Each vCPU reports independently after at least five seconds, on an exit. Partial final windows are not emitted. A long window may represent one long VP run.

- `mmio_run_hist` measures the wall time **inside** a VP run ending in a memory access exit. It includes guest work and waits. `mmio_handle_hist` measures time **after** that exit through QEMU handling and PC update. The two 10 ms counts are independent, not paired events.
- `runtime` reports deltas from the Windows VP total and hypervisor runtime counters, converted from 100 ns ticks to microseconds. The first baseline is taken before the first normal VP run, after admission. Unavailable, short or regressing samples count as missing, not idle. Compare only covered windows within one vCPU. Neither the wall times nor runtime counters alone prove a timer fault.
- Legacy logs still summarize without the new fields. Keep one process per log. The diagnostic variant adds measurement overhead; it changes no clock bounds, IRQ injection, or guest timer settings.

## Offline checks

```powershell
py -3.14 -B -m unittest discover -s tools -p 'test_system*.py'
```

Run the Windows display checks in one command (clang, pkgconf, GLib development files and Rust required):

```powershell
py -3.14 -B tools/check_display.py
```

Use `--native-only` for just the two C tests. The first checks stride, dropped updates while painting, surface changes, malformed dimensions, aspect ratio and offscreen pixel values. The second feeds synthetic console surfaces through the actual listener and a hidden Win32 window thread. It tests minimize/restore, repeated updates, invalid formats, resize and bounded shutdown. It also delivers synthetic messages to that window with simulated focus, capture and QEMU input consumers, checking modifier, button, wheel, overflow and release behavior. It does not take screenshots, start QEMU or measure guest FPS. The full check also runs the Python system tests and the Rust launcher selection test.

The counter tests use synthetic block statistics and, on Windows, two threads of the unit-test process. They do not launch a guest. The desktop run yielded 220 process and disk samples over 1,108 seconds, including two host memory pauses. This mixed workload is not an idle or throughput baseline.
