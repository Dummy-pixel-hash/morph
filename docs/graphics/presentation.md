# Host presentation

**Default native backend: GDI. Experimental D3D11 requires both a shader-enabled build and an explicit device property.** Neither creates a guest GPU. Frame rate, power, visual quality, alpha treatment and driver compatibility have not been measured on the Zenbook.

| Aspect | GDI | D3D11 |
|---|---|---|
| Transport | Private CPU snapshot, letterboxed StretchDIBits | Same pixels; single BGRA8 texture with contiguous dirty-row uploads. More than 16 disjoint spans promotes to one full update |
| Scaling | GDI COLORONCOLOR | Linear clamp sampler and shader-model-4 oversized triangle; output alpha forced opaque |
| Threads | Paint on UI | HWND and input on UI; a separate per-view render worker owns every COM object |
| Pacing | Windows invalidation/exposure | IDXGISwapChain2 latency handle, two buffers, maximum one queued frame, VSync=1, DO_NOT_WAIT. No repeat submits when nothing changed |
| Failures | Black on invalid or unavailable snapshot; do not arm on failed blit | No WARP fallback. One delayed device-loss recreation attempt; stop D3D presentation with a reason on failure or recurrent loss. Choose GDI on next run |

The sample cadence is 16 ms (active D3D) or 33 ms (active GDI), then 80 ms after eight unchanged polls and 250 ms after 32; minimized and DXGI-occluded views skip guest pixel acquisition. A static RAMFB has no trusted damage signal: even at four polls/s, a 4K scene can remain bandwidth-heavy. This is not “zero idle CPU.” When the source changes after idle, discovery can take one backoff interval. Input does not share that clock.

The Windows worker checks the hardware adapter and supported feature level, refuses a software adapter, creates two BGRA8 flip-discard buffers and caps latency at one. Hardware FL10.0 is the minimum for these shaders; no particular Qualcomm feature level is assumed. During resize unbind/release the old RTV before ResizeBuffers; skip empty/oversize destinations. Rotated destination geometry is capped at a longest side of 3840 and total area of 3840×2160. A same-size repaint draws from the persistent texture. DXGI_STATUS_OCCLUDED triggers a coarse 250 ms TEST-only visibility check, not rendering. Files contain HLSL source only; no generated shader blobs are checked in, no runtime shader compiler required.

Per-thread per-monitor-v2 DPI is requested if available; WM_DPICHANGED adopts the suggested window rectangle. Host viewport preserves scanout aspect and clears letterboxes. Focused **Ctrl+Alt+Enter** toggles borderless monitor coverage and restores saved placement/style. This never changes the host display mode or guest resolution. Pointer mapping uses the displayed guest size and the same letterbox transform; releases during capture may clamp to the edge. Close twice within four seconds to confirm the existing controller-owned abrupt lab termination; use guest shutdown for data safety.

[DXGI flip model](https://learn.microsoft.com/en-us/windows/win32/direct3ddxgi/dxgi-flip-model), [waitable swap-chain handle](https://learn.microsoft.com/en-us/windows/win32/api/dxgi1_3/nf-dxgi1_3-idxgiswapchain2-getframelatencywaitableobject), [D3D11 device creation](https://learn.microsoft.com/en-us/windows/win32/api/d3d11/nf-d3d11-d3d11createdevice), [thread DPI awareness](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-setthreaddpiawarenesscontext).
