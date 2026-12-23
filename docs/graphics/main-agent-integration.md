# Main-agent integration: experimental native graphics

**Handoff status:** The original graphics source handoff started at aa453ab. The launcher, controller and manual CI variants are now integrated; see [current runtime options and report behavior](../performance.md#d3d11-and-host-counters). A combined ARM64 image was linked separately. This does not establish live GPU or networking support. Apply these instructions only in an approved fresh build/fixture, never on the installed VM or existing QEMU output. The previous pinned RAMFB package doesn't know the new properties.

## Runtime switches and ownership

| Interface | Behavior |
|---|---|
| QEMU RAMFB `x-morph-view=on` | Existing opt-in standalone window; GDI by default. With native view off no graphics window is started |
| `x-morph-d3d11=on` | New, default off. Requires native view and a build with embedded trusted shader blobs. Hardware FL10+ only; no WARP/software fallback |
| `x-morph-stats=on` | New, default off; requires native view. Emit one `morph_graphics:1` JSON at normal teardown, QPC permitting |
| QOM `x-morph-input` | Existing runtime Boolean, separate from graphics properties and initially disarmed; set only after the main agent's resource, device identity, disk-only and controller gates |
| Host keyboard shortcut | Focused Ctrl+Alt+Enter toggles borderless presentation; it does not grant guest input |
| Example device string | `ramfb,id=morph-ramfb,x-morph-view=on,x-morph-d3d11=on,x-morph-stats=on` (not a standalone launch command) |

**Original launcher integration requirements (now implemented):** in src/main.rs extend the existing disk-only native-view selection (Media::framebuffer or equivalent) with `--experimental-native-d3d11` and `--experimental-graphics-stats`; reject each without existing `--experimental-native-view`, reject duplicates/unknown values and ISO paths, and check a package capability/manifest before adding properties. In tools/system_boot_lab.py add `--native-d3d11` and `--graphics-stats`, require `--native-view` and the native disk profile; pass the matching Rust flags. Keep `--native-input` independent. No new runtime file path, network or GPU permission is required. Leave sparse I/O, WHPX, QMP arming, TPM identity, job caps, guest RAM, watchdogs and offline privileges unchanged. Do not silently switch backends when opt-in fails.

## Build contract (not run)

1. Retain pinned QEMU version and all current ordered ARM64/TPM/timer/network patches in the main agent's workflow. Run the RAMFB patch **once**, on a clean disposable source tree, at the existing viewer hook after prior base/timer changes and before QEMU configure. Don't reapply it over a patched tree (`x-morph-view` guard).
2. GDI-only: `python -B tools/patch_ramfb_view.py <fresh-qemu-source>`. No D3D shader tool needed. Native GDI needs Win32 User32/Gdi32 and the existing QEMU/GLib dependencies. No new Rust crate.
3. D3D build: use FXC from an already approved Windows SDK, or produce the two DXBC objects in an independently approved trusted shader-build job. Examples for a new disposable **PowerShell** build directory, current directory the MORPH repository. These are later-use build instructions, not permission to run them:

```powershell
# Set $ShaderOut to a new approved scratch directory; $QemuSrc to fresh pinned QEMU source.
New-Item -ItemType Directory -Path $ShaderOut -ErrorAction Stop
fxc.exe /nologo /T vs_4_0 /E vs_main /O3 /Fo "$ShaderOut/morph_vs.cso" tools/shaders/morph_present.hlsl
if ($LASTEXITCODE) { throw 'Vertex shader compilation failed' }
fxc.exe /nologo /T ps_4_0 /E ps_main /O3 /Fo "$ShaderOut/morph_ps.cso" tools/shaders/morph_present.hlsl
if ($LASTEXITCODE) { throw 'Pixel shader compilation failed' }
python -B tools/patch_ramfb_view.py "$QemuSrc" --shader-dir "$ShaderOut"
if ($LASTEXITCODE) { throw 'Viewer patch failed' }
```

Shader inputs are pinned source and known build products, never user/guest paths or untrusted downloads. The patcher bounds blob size to 64 KiB, checks DXBC offsets and the SM4 program type before encoding bytes into the QEMU translation unit. This is a structural check, **not** authenticity, shader verification or signing. Pin tool versions and source/object hashes in CI. No generated blobs are tracked here. **DXC SM6/DXIL is not a replacement for FXC SM4.**

4. Link D3D variant with **d3d11, dxgi, dxguid, uuid, dwmapi, user32, gdi32** (clang/MinGW: `-ld3d11 -ldxgi -ldxguid -luuid -ldwmapi -luser32 -lgdi32`; MSVC equivalents .lib if using a supported toolchain). Attach to the ARM64 QEMU system target's link dependencies after objects, not to Rust or all host tools. Validate exact import-library layout in the main agent's SDK; keep libs/versioned headers from the same architecture. No runtime d3dcompiler, SDL, Electron, Chromium or Rust dependency. Windows 10/11 supplies D3D11/DXGI/DWM/User32/GDI; hardware driver and required flip/FL10+ path must be available at runtime.
5. The separate `sp804-dual-d3d11` and `sp804-dual-network-d3d11` CI variants sit alongside, not in place of, sp804-dual-view/profile/network. Use the existing fresh-source patch point in .github/workflows/qemu-lab.yml; select the shader option and graphics link dependencies **only** for this new variant. CI currently runs tools/check_display.py after patching. Do not trigger this workflow until test execution is authorized. Preserve package hashes/paths and don't update any installed manifest automatically.

## Memory, errors, observations and rollback

Only little-endian 32-bit XRGB/ARGB pixman surfaces, max 3840×2160, positive padded stride, max source span 64 MiB. CPU master + presenter snapshot max 63.28 MiB requested commit; with 4K source and 4K client, two GPU back buffers plus source texture estimate another 94.92 MiB (driver/OS overhead excluded and shared memory is still a budget). Max guest size does not guarantee high FPS or successful allocation. D3D initialization failure produces an HRESULT, disables presentation/input, and leaves the controller in charge; one bounded recovery attempt on device loss. Check diagnostics for async device initialization, not just the window-created log. See [counter schema](performance.md) for all names, buckets, ambiguities and privacy guarantees. Normal cleanup or explicit user restart is required; abrupt termination may drop the last stats line.

Rollback requires no driver removal: omit the D3D property for GDI, omit native view to return to the pinned screenshot path, and if needed select the existing authorized package/manifest unchanged. Do not reset main, remove unrelated work or modify the guest just to try a display backend.

## Validation commands and scope

From a clean checkout, after explicit approval for each execution scope:

```powershell
# Offline synthetic suite only; sources are present but uncompiled:
python -B tools/check_display.py --native-only
# Existing broader controller/launcher checks, separate scope:
python -B tools/check_display.py
```

The two C fixtures now target the snapshot API and an explicitly dispatched fake main loop. The hidden-window harness uses a mock DXGI backend, injected fallback/recovery results and offscreen GDI paints; it neither creates a D3D device nor validates production shader/COM behavior. The offline fixtures compiled and passed after aligning the producer and window thread DPI contexts. Treat compilation, passing assertions, actual driver compatibility and live performance as separate open gates. Before any real-device run specify fixture, permitted window interactions, resource limits, and stop conditions. No full QEMU build, host probe, driver install, guest driver, VM launch, physical passthrough, network change or guest GPU acceleration is implied. [Validation matrix](validation-plan.md), [guest 3D assessment](guest-3d-feasibility.md).
