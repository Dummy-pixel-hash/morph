# Guest resolution and widescreen modes

## Pick a firmware mode on a later, authorized boot

Windows running on the firmware framebuffer may show only one mode. Enlarging the host window or using `Ctrl+Alt+Enter` scales that image. It does not change the pixel dimensions Windows sees.

With a matching launcher, add `--firmware-menu` to the disk-only `--native-view --native-input` controller profile. This requests a ten-second [EDK2 boot menu wait](https://github.com/tianocore/edk2/blob/3d244c3b364bd4e21261380662186d064659161c/OvmfPkg/Library/QemuBootOrderLib/QemuBootOrderLib.c) on the first boot only. It does not send keys or choose a mode.

1. Focus the viewer once local input is armed. Press **Esc** or **F2** during firmware startup. Select **EFI Firmware Setup** if a boot picker appears.
2. Look under **Device Manager → OVMF Platform Configuration → Change Preferred Resolution for Next Boot**. The original RAMFB table offers at most **1024×768**. If the option is missing, exit without saving.
3. Only if you intend to save the guest's firmware preference, choose an offered mode and **Commit Changes and Exit**. Leave all security and boot-order settings alone. On the next approved cold boot check the viewer's reported pixel size and Windows Display settings. The OS may retain or change the firmware mode.

This path is source-checked, not verified on the installed VM. Live Windows mode switching requires a compatible guest display driver. No firmware or variable file should be edited from the host.

## Separate wide firmware recipe (build-only)

`firmware-lab.yml` already accepts `workflow_dispatch` with `variants` set to `["sp804-secure-wide"]`. The default remains `["sp804"]`. The wide recipe keeps the `sp804-secure` timer patch and Secure Boot/TPM build flags. It adds GOP modes without changing early RAMFB startup.

- **Early DXE:** RAMFB sets mode 1 (800×600). Existing indices 0–2 are unchanged. The added indices 3–6 are 1280×720, 1280×800, 1600×900 and 1920×1080.
- **Firmware console:** When GraphicsConsoleDxe binds to RAMFB with no saved resolution override, its mode-selection path requests ArmVirt's existing 1280×800 default and calls `SetMode` for mode 4 rather than merely listing it. The unpatched table lacks that pair, so the console tries 800×600. This fallback is a firmware console selection path, not a Windows resize mechanism.
- **Memory:** XRGB8888 uses four bytes per pixel. At 1280×800 the stride is 5,120 bytes; firmware reserves for the largest mode, 1920×1080: 8,294,400 bytes (2,025 EFI pages), up from 3,145,728 bytes (768 pages).

From the repository root, run `python -B -m unittest discover -s tools -p test_ramfb_modes.py -v` for offline patch tests. To include static selection and allocation checks, set `MORPH_EDK2_SOURCE` to an existing pinned EDK2 checkout or its flat `target/edk2-display-source` reference; the wide-only workflow step uses the pinned checkout. The patch test writes only to temporary copies.

**Still unverified:** A separately authorized pinned firmware build and artifact review, then qualification on a disposable matching SP804/TPM fixture with fresh variable storage. Check Secure Boot, early 800×600 and firmware-console 1280×800, and measure the actual guest framebuffer after Windows boot and reboot in the native viewer. Host-window scaling or the fixed-size screenshot viewer is not evidence of guest resolution. Do not change an existing VM's firmware or NVRAM in place.
