# Start a reviewed desktop from VM Manager

**Experimental, Windows ARM64 only.** This is for a previously installed, [engine-bound](engine-upgrade.md) system lab with a reviewed upgrade receipt and D3D11-capable QEMU. It cannot create a machine, install Windows or change engines. Plain `morph manager` remains read-only.

## Daily use

Open the supervisor with the reviewed arguments below, or save that command in a private shortcut. Check the VM name, then choose **Start**. If the button is disabled, check RAM and disk headroom, close unused applications and choose **Refresh**. Escape or closing the manager cancels. The dialog times out after 15 minutes. A successful click closes the manager before the Python controller performs final checks.

This profile has **no network or clipboard**, two ARM64 vCPUs, 4 GiB guest RAM, D3D11 presentation, focused input and a 60-minute limit. Use **Start → Power → Shut down** inside Windows before the deadline. A guest restart ends this session; start again manually. Closing the viewer twice is a forced stop, not a Windows shutdown. Keep the supervisor running until Windows exits.

A supervised disk-only trial on December 29 reached the first D3D11 frame and armed local input. The storage watchdog then stopped the VM when free space fell below the 20 GiB host reserve. This was not a clean Windows shutdown or a verified desktop login. The check before launch does not reserve space: leave headroom for other host activity. No clipboard or network options are inherited from other desktop sessions.

## One-time local setup

Use native Windows Python 3.13+ and a trusted checkout. The new manager can be a separate build from the older launcher bound to the VM. Build the manager with `cargo build --release --locked --offline`, then stage a **copy**, not a hard link, of `morph.exe` in a new private directory outside Cargo output. Stage a byte-identical copy of the already approved launcher separately if its build output has multiple file links. Never replace the original launcher or edit the engine binding. Keep the original approved QEMU and worker package layouts. Paths must be on fixed local storage, not symlinks, junctions or cloud placeholders. Keep the existing checkout's `target` directory available for private session diagnostics.

Create a private UTF-8 JSON file outside the repository. Replace every example value below with the actual reviewed input. All pins are lowercase 64-character SHA-256 hex strings. This is a schema example, **not a bootable profile**.

```json
{
  "schema": "MORPH-DESKTOP-1",
  "vm": "win11-lab-example",
  "morph": "C:/lab/launcher/morph.exe",
  "morph_pin": "APPROVED_LAUNCHER_SHA256",
  "qemu": "C:/lab/qemu-package/qemu-system-aarch64.exe",
  "manifest": "APPROVED_SHA256SUMS_SHA256",
  "worker": "C:/lab/tpm-package/morph-tpm-lab.exe",
  "worker_pin": "APPROVED_WORKER_PACKAGE_FINGERPRINT",
  "firmware": "C:/lab/firmware/edk2-aarch64-code.fd",
  "vars": "C:/lab/enrolled/edk2-aarch64-vars.fd",
  "handoff": "C:/lab/original-setup/result.json",
  "handoff_pin": "ORIGINAL_SETUP_RESULT_SHA256",
  "engine_receipt": "ACTIVE_APPROVED_UPGRADE_RECEIPT_SHA256"
}
```

Use the original ISO Setup result, **not** a disk-only result. `vars` is the enrolled template, never the VM's writable flash. Obtain the [component pins](lab-prerequisites.md) and receipt from trusted build and transition records. Review the profile's exact bytes and store its digest and the manager executable digest independently. Do not calculate fresh expected values on every start. Keep the profile, command and logs private.

From the repository root, first check the inputs without executing the manager or launcher:

```powershell
py -3.14 -B tools/desktop_session.py --profile $Profile --profile-pin $ProfilePin --check-only
```

Then, only for an authorized launch, supply the absolute path to the separate manager and its pin:

```powershell
py -3.14 -B tools/desktop_session.py --profile $Profile --profile-pin $ProfilePin --manager $Manager --manager-pin $ManagerPin
```

`--check-only` verifies the profile, supplied component packages and original handoff against the approved binding. It does not prove the VM is bootable or check available resources. The supervisor rejects additional fields, duplicate keys, wrong or missing pins, unfinished engine transitions and unexpected manager responses. After approval the existing [disk-only controller](system-boot-lab.md) still enforces resource gates, identity, TPM restore, clock admission and storage guards. A failed check never silently changes profile or switches engines. Session records and logs under `target/desktop-sessions/` are private. Keep the checkout and local packages trusted: this is not isolation from another application running as the same user.
