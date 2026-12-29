# Desktop engine candidate check

Use `tools/verify_desktop_engine.py` **before selecting a new build** from
[the QEMU lab recipe](../.github/workflows/qemu-lab.yml). It does not run a
binary, install anything, inspect a VM, update a pin or change boot/rollback
requirements. Do not repin a bound installation to pass this check. Keep the
original package and its records for [rollback](engine-upgrade.md).

Extract one candidate into a quiet, ordinary local directory. Use Python 3.11+
and an independently trusted lowercase SHA-256 digest of the **exact bytes of
`SHA256SUMS`** from that build, not the ZIP hash, a member hash, or a digest
computed from the extraction under review. Retain the workflow revision, build
identity and matching source separately. Example PowerShell (variables below
are placeholders for local directories and independently recorded pins):

```powershell
python -B tools/verify_desktop_engine.py --qemu-dir $engine --manifest $enginePin
python -B tools/verify_desktop_engine.py --qemu-dir $profileEngine --manifest $profilePin --variant sp804-dual-network-profile-d3d11
python -B tools/verify_desktop_engine.py --qemu-dir $engine --manifest $enginePin --require-sharing --helper-dir $guestTools --helper-manifest $guestPin
```

By default the verifier expects a **complete workflow artifact**. For a separately built local engine configured with `--disable-tools`, add `--runtime-only`. That layout requires `qemu-system-aarch64.exe` and `libslirp-0.dll`, rejects *every* other EXE, and retains the independent manifest pin, DLL inventory, hash, architecture and capability checks. It never auto-detects a missing tool or accepts a partial copy of the workflow artifact under its original pin. Do not fill in missing tools from another build.

The default `sp804-dual-network-d3d11` expects **no WHPX profiler**. The
instrumented variant requires the CPU tag and both current per-region long-run
and long-handler fields from `patch_whpx_profile.py`. Both need NCM DNS
resolver and USB timing markers. Neither check enables profiling.

- The checker compares the flat EXE/DLL inventory with the pinned manifest,
  verifies every member's SHA-256 and native ARM64 PE32+ headers, and by default requires
  `qemu-system-aarch64.exe`, `qemu-img.exe`, `qemu-io.exe` and `libslirp-0.dll`.
  Nonbinary sidecars such as shader metadata, source patches and notices are
  **not** covered by the workflow manifest or trusted as feature evidence.
  Stage a plain extraction without links, cloud placeholders or aliases. Use
  at most 1,024 directory entries, 128 KiB per manifest, 1 GiB per engine
  member and 2 GiB total binaries. Do not modify files while checking.
- Only the system EXE supplies engine markers: native D3D11 frame submission
  (not just a graphics option), stats, sparse guard, TPM relay, SP804 and
  dual clock preflight, NCM/RNDIS readiness and QMP inventory, and the DNS
  report in `morph_dns_profile.inc`. The Winsock batching diagnostic plus
  `getpeername` and `WSAGetLastError` names are consistent with
  `morph_win_poll.inc`. Other code might import them. They **cannot prove**
  the refused-connect fix; confirm source provenance and build linkage.
- Host sharing markers are reported separately. `--require-sharing` makes
  them mandatory. Supplying the helper pair also requires them and checks a
  separate guest-tools `SHA256SUMS` pin and its sole binary `MORPHCLP.EXE`
  (512 bytes–512 KiB, ARM64 console, approval and other-session messages).
  `SHARE.EXE` is a guest media name, not a package member. The host HID and
  consent markers do not distinguish every revision of the session protocol;
  use the matching helper from the same reviewed build. Never mix artifacts.

Exit 0 means static checks passed, 1 means blocked, 2 means invalid arguments.
A mismatch calls for checking the independent record and staging a clean
candidate, not changing a historical package. Marker presence does not prove
functionality, freshness, DLL resolution, safe clipboard behavior or recipe
provenance. Compiler or wording changes may also require marker review.
Continue to use [lab prerequisites](lab-prerequisites.md) and the existing
launcher, TPM binding and transition checks. No runtime or hardware evidence
is produced here.

Synthetic tests: `python -B -m unittest discover -s tools -p test_verify_desktop_engine.py`.
