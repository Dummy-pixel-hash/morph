# ARM64 guest Secure Boot enforcement lab

This is a firmware test, **not** an installer or a host configuration change. The [baseline WHPX WinPE run](sp804-experiment.md#guest-secure-boot-baseline) reported Secure Boot off with empty variables. This follow-up changes only a new guest template and tests it with small TCG firmware processes. Existing VM variables are never modified.

## Factory template

`tools/enroll_lab_keys.py` accepts only the pinned secure-capable EDK2 code and empty vars images from [run 49072788418](https://github.com/Dummy-pixel-hash/morph/actions/runs/49072788418). It fetches five public objects from [Microsoft's pinned Secure Boot repository](https://github.com/microsoft/secureboot_objects/tree/81b51ff1a4bcbba9f61464df6c2d9413b86f687d/PreSignedObjects) and checks each SHA-256. It provisions a fresh copy with the Windows OEM Devices PK, Microsoft Corporation KEK 2K CA 2023, Windows UEFI CA 2023 as the only `db` certificate, and a `dbx` containing the snapshot's 26 AArch64 hashes, three SVN records and the revoked Microsoft Windows Production PCA 2011 certificate. It requests Secure Boot and standard mode. This selects Microsoft-managed public trust material, not an owner-generated signing key. No private keys are generated or shipped.

Expected output SHA-256: `16a4debe6ec04d2714f2b9ea39f1eecdeb30ebd992418d344adff28c8f5325cc`. Active payload lengths: PK 1575, KEK 1506, db 1498, dbx 2963 bytes. This fixed snapshot is not an update service. It does not provide firmware write protection against a privileged guest, rollback protection or attestation. Do not use it as a production trust policy.

```powershell
# Set these to the verified secure firmware directory, an absent output directory,
# the pinned dual-gate QEMU package, and the MSVC Hostarm64/arm64 bin directory.
python tools/enroll_lab_keys.py $firmware $newTemplate
python tools/inspect_boot_keys.py "$newTemplate/edk2-aarch64-vars.fd"
python tools/verify_boot_enforcement.py $package $firmware $newTemplate $msvc
```

## What was tested

The harness compiles `tools/unsigned_lab.c` as an unsigned ARM64 EFI app that prints one marker. It builds a disposable read-only FAT16 volume, runs one process at a time at below-normal priority, and discards private variables per trial. Each TCG trial uses one VP, 256 MiB RAM, no network, no persistent guest disk, a 25-second deadline, a 2560 MiB pre-launch RAM check and a 1792 MiB low-memory cutoff. Run only when no other MORPH or QEMU VM is active. The probe terminates only the child it created. It is not the Rust production launcher or a WHPX test.

| Trial on Snapdragon X | Observed result |
|---|---|
| Empty template, unsigned control | Firmware entered the app and the serial marker appeared. |
| Enrolled template, identical unsigned control | `Access Denied -- rejected probably by Secure Boot`; no start or app marker. |
| Enrolled template, standalone Windows UEFI CA 2023 boot manager | Firmware accepted the load and attempted start. The standalone app then returned an error; no OS or boot configuration was provided. |
| Enrolled template, existing read-only ARM64 ISO | Firmware rejected the installer EFI load with the same explicit access-denied message. No WinPE boot. |

Optional `--signed-efi <local-efi> <sha256>` tests a separate, independently pinned public boot application as a load-only positive control. `--iso <local-iso>` expects installer EFI load acceptance and fails on rejection. Neither sends boot keys or installs anything. A timeout is not considered rejection. Neither a serial start message nor a certificate's presence proves Windows booted.

Read-only inspection of the local ISO's El Torito FAT12 `EFI/BOOT/BOOTAA64.EFI` certificate table found the exact 2011 PCA certificate in `dbx`. The separate accepted ARM64 boot manager contained the exact 2023 CA certificate in `db`. These are certificate fingerprints, not an independent validation of all signatures. Neither the ISO nor application binaries are part of this repository.

## Optical ISO patcher

For general use, get [Windows 11 ARM64](https://www.microsoft.com/software-download/windows11arm64) and follow [Microsoft's full conversion procedure](https://support.microsoft.com/help/5053484) ([Microsoft script](https://github.com/microsoft/secureboot_objects/blob/81b51ff1a4bcbba9f61464df6c2d9413b86f687d/scripts/windows/Make2023BootableMedia.ps1)). Use trusted Microsoft media and verify its published hash first.

MORPH's narrower Windows-only experiment tests the **optical EFI boot path**. It recognizes one exact 2011-signed ARM64 El Torito FAT image and one exact same-size 2023-signed `efisys_EX.bin` from `%SystemRoot%\Boot\DVD_EX\EFI\en-US`. Both are SHA-256 pinned. It does not service the WIM, replace extracted USB boot files, update fonts, or establish that later boot stages are compatible. If either pin differs, use Microsoft's method; do not relax the checks.

```powershell
python tools/patch_arm64_iso.py C:\Media\Windows11.iso          # inspect only
python tools/patch_arm64_iso.py C:\Media\Windows11.iso --create # new Windows11.morph-2023.iso
```

No admin rights or mounts are needed. The tool streams a sibling copy, verifies its SHA-256 and boot-image digest and refuses overwrite. Keep space for one extra ISO plus an 8 GiB reserve. A local copy passed read-back verification; this is not a Windows boot test. Keep all images private.

## Next gate

Use current Windows ARM64 media with a Windows UEFI CA 2023 boot path or prepare a **separate** updated ISO via [Microsoft KB5053484](https://support.microsoft.com/help/5053484). Validate it against this policy before a full WHPX WinPE run. Do not remove revocations, disable Secure Boot, or change host firmware to make older media pass. The TPM backend and operating system installation are separate gates.
