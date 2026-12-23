# Graphics validation plan (not executed)

**Hold point:** no tests, hardware queries, shaders compiled, QEMU runs, VMs, or full builds were authorized for this assignment. The framebuffer and hidden-window fixture sources have been migrated. They are uncompiled and unexecuted. Do not count any historical pass against this code. Run a test only after explicit authorization for that kind of test.

| Fixture | Deterministic input | Required observation |
|---|---|---|
| Padded rows | 2×2 BGRA, stride 12, no trailing padding on last row; mutate padding only | CPU snapshot exactly tight 16 bytes; no new sequence/copies from padding |
| Coalesced damage | Three rows: take initial, change row 0, then row 2 before consuming | One latest snapshot has both changes. Next take unchanged. GPU upload covers both, not the stale middle frame |
| Mode/invalidation | Same pixels, exactly equal size but XRGB→ARGB; then unsupported format, then return | Generation bumps on format change and blank; snapshot zero geometry while invalid; full refresh on recovery |
| Memory/limits | Zero/negative/oversized dims, invalid stride, excessive source span, allocator-failure injection | No out-of-bounds operation; no acknowledged damaged rows on failed snapshot; producer never waits for paint |
| Input without refresh | Explicit enable, visible drawn generation, focused test HWND; enqueue A-down and only invoke scheduled main-context work | Device consumes on main thread with no refresh/GPU/VSync. No event with hidden/unfocused HWND or unarmed QOM state |
| Release | Hold key/button then focus loss, minimize, pause/resume, resize and destroy during a pending notification | Never inject across stale geometry; releases replay after resume, no stale callback, no busy retry on idle |
| Queue storm | 129 noncoalescible downs, drag with many redundant motions, then releases; pause halfway | Overflow produces bounded reset, ≤6 events/dispatch, retry yields, repeated commands work with no lifetime quota |
| Presenter fixture | Mock swap results S_OK, OCCLUDED, STILL_DRAWING, DEVICE_REMOVED, recovery success/failure | Correct pacing/backoff, no WARP, no spinning, renders newest snapshot after resume/recreation; releases stale resources |
| DPI / layout | 800×600→1920×1080, 100/150/200% DPI, negative monitor origin, fullscreen toggle and restore | Letterbox at x=240–1680 in 1920×1080; pointer center/edges map correctly; no forced guest mode change |
| Shutdown | Quit during idle, busy input, pending frame, occlusion retry and DXGI window callback | UI continues pumping until worker release; no lingering QEMU input callbacks, no worker after teardown |
| Counters | Feed known timestamps and known two-row publishes | Exact fixed buckets, monotonic seq, privacy-safe single JSON (no key contents, pixel bytes, titles), nominal vs actual metric labels |

### Later gates

1. **Offline-only, first:** compile and run the two prepared sources via the native-only command below once authorized. tools/test_morph_frame.c covers padded stride, damage union, format changes, allocation-failure recovery, timing buckets and offscreen GDI. tools/test_ramfb_view.c dispatches fake BH/timer and VM-state callbacks on its synthetic consumer, uses a private hidden HWND, and feeds a mock DXGI backend backpressure, occlusion, removal, recovery, a blocked upload and a second loss. These fixtures do not instantiate the real GPU device/COM pipeline. High-DPI multi-monitor movement and live-driver cleanup remain manual follow-ups. Never substitute a live guest here.
2. **Compile/package only:** approved isolated ARM64 build, build-time shaders from pinned HLSL, independent manifest/hash; verify both compile-time configurations. Keep older QEMU and the main agent's network package intact.
3. **Hardware presenter only:** only after separate consent; fixed synthetic pixels, no VM. Test UI responsiveness while render worker is delayed, window messages during DXGI teardown, non-default DPI, memory bounds, static-screen issue rate and failure recovery.
4. **Live guest:** independent disposable disk, explicitly authorized, no existing VM state. Compare native GDI and D3D11 on identical output cadence before measuring adaptive mode. Correlate unique guest content/sequence, host CPU, private commit, GPU memory and host API latency. Confirm no new guest adapter. Do not infer gameplay/browser GPU rendering or 60 FPS from a host submission count.

Commands and readiness blockers: [integration instructions](main-agent-integration.md). No screenshots or keyboard contents are required.
