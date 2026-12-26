# Widescreen guest mode (build-only)

`firmware-lab.yml` already accepts `workflow_dispatch` with `variants` set to `["sp804-secure-wide"]`. The default remains `["sp804"]`. The wide recipe keeps the `sp804-secure` timer patch and Secure Boot/TPM build flags. It adds GOP modes without changing early RAMFB startup.

- **Early DXE:** RAMFB sets mode 1 (800×600). Existing indices 0–2 are unchanged. The added indices 3–6 are 1280×720, 1280×800, 1600×900 and 1920×1080.
- **Firmware console:** When GraphicsConsoleDxe binds to RAMFB with no saved resolution override, its mode-selection path requests ArmVirt's existing 1280×800 default and calls `SetMode` for mode 4 rather than merely listing it. The unpatched table lacks that pair, so the console tries 800×600. This fallback is a firmware console selection path, not a Windows resize mechanism.
- **Memory:** XRGB8888 uses four bytes per pixel. At 1280×800 the stride is 5,120 bytes; firmware reserves for the largest mode, 1920×1080: 8,294,400 bytes (2,025 EFI pages), up from 3,145,728 bytes (768 pages).

From the repository root, run `python -B -m unittest discover -s tools -p test_ramfb_modes.py -v` for offline patch tests. To include static selection and allocation checks, set `MORPH_EDK2_SOURCE` to an existing pinned EDK2 checkout or its flat `target/edk2-display-source` reference; the wide-only workflow step uses the pinned checkout. The patch test writes only to temporary copies.

**Still unverified:** A separately authorized pinned firmware build and artifact review, then qualification on a disposable matching SP804/TPM fixture with fresh variable storage. Check Secure Boot, early 800×600 and firmware-console 1280×800, and measure the actual guest framebuffer after Windows boot and reboot in the native viewer. Host-window scaling or the fixed-size screenshot viewer is not evidence of guest resolution. Do not change an existing VM's firmware or NVRAM in place.
