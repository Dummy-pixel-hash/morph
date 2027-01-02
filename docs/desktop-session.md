# Start a reviewed desktop from VM Manager

**Experimental, Windows ARM64 only.** This is for a previously installed, [engine-bound](engine-upgrade.md) system lab with a reviewed upgrade receipt and D3D11-capable QEMU. It cannot create a machine, install Windows or change engines. Plain `morph manager` remains read-only.

## Daily use

Open the supervisor with the reviewed arguments below, or save that command in a private shortcut. Check the VM name, then choose **Start**. If the button is disabled, check RAM and disk headroom, close unused applications and choose **Refresh**. Escape or closing the manager cancels. The dialog times out after 15 minutes. A successful click closes the manager before the Python controller performs final checks.

All profiles start with **networking and clipboard sharing off**, two ARM64 vCPUs, 4 GiB guest RAM, D3D11 presentation, focused input and a 60-minute limit. The original V1 profile stays offline. V2 and V3 offer [Start options](#start-options). Use **Start → Power → Shut down** inside Windows before the deadline. A guest restart ends this session; start again manually. Closing the viewer twice is a forced stop, not a Windows shutdown. Keep the supervisor running until Windows exits.

A supervised disk-only trial on December 29 reached the first D3D11 frame and armed local input. The storage watchdog then stopped the VM when free space fell below the 20 GiB host reserve. This was not a clean Windows shutdown or a verified desktop login. The check before launch does not reserve space: leave headroom for other host activity. No clipboard or network options are inherited from other desktop sessions.

## Start options

Only the V2 and V3 options dialogs present these controls. They apply to the named VM on the next supervised Start, not to an already running guest.

- **Preferred firmware resolution**: leave **Firmware default** to keep the current guest setting. Choosing 640×480, 800×600 or 1024×768 requests a ten-second firmware menu on this start. It does **not** write a resolution into the installed firmware. Focus the viewer, press **Esc** or **F2** at startup and follow the [firmware instructions](graphics/widescreen.md#pick-a-firmware-mode-on-a-later-authorized-boot). After saving a mode in firmware, return the manager to **Firmware default** to skip the menu. Fullscreen (`Ctrl+Alt+Enter`) only scales the image. 1080p requires separate firmware qualification.
- **Allow Internet**: attaches one [CDC-NCM adapter with outbound IPv4 NAT](network-lab.md). Reachable LAN and VPN services may also be accessible. No port forwarding. Unchecked means no virtual NIC.
- **Share text both ways with Ctrl+C / Ctrl+V** (V3): checking this box before Start is the host consent. In guest Windows, open **MORPH TOOLS → SHARE.EXE**. Keep the viewer focused when choosing **Connect** and until **Text sharing ON** appears. Switching away can use up the one-time approval. A retry may require **Share text both ways…** from the host viewer’s title bar. See [direct clipboard](graphics/text-paste.md) for troubleshooting and optional sign-in startup. A saved hint cannot enable it.
- **Allow two-way clipboard** (V2): offers the USB text device and a pinned read-only helper. In Windows, open **This PC → MORPH TOOLS → SHARE.EXE**. Approve in the guest and on the host. On older viewers, right-click the viewer title bar and choose **Share text both ways…**. Wait for **Text sharing ON** before copying new text. [Limits and troubleshooting](graphics/text-paste.md). This is independent of networking.
- **Remember these options**: saves the resolution selection and hints about previously checked sharing options in a private `morph-<profile-pin>.prefs` beside the profile, after approval and resource checks. Both sharing boxes still start unchecked. Starting with **Remember** unchecked clears previous hints. Cancel changes nothing. A new profile digest starts fresh. This file is not an authorization token or a source of launch arguments.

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

For an options-capable profile, make a **separate** copy with `"schema": "MORPH-DESKTOP-2"` and two additional required fields: `"network_capability": "ncm"` or `"off"`, and `"clipboard_helper_pin"` set to the independently reviewed SHA-256 of the sibling `guest-tools/MORPHCLP.EXE` or `"off"`. These are capabilities, not defaults. V2 requires a launcher with the firmware-menu option. Enabled capabilities are validated during profile review; a missing package or incorrect pin fails the review rather than falling back. Use the matching V2 manager pin and a separate private shortcut. Never edit the pinned V1 file in place.

For direct text sharing, use a new `MORPH-DESKTOP-3` profile with the same fields. A matching direct-capable engine, current pinned helper (not `off`) and matching manager are required. Only the V3 approval protocol authorizes one host handshake, and only if the box was checked. A mismatched package or protocol fails closed. Creating a new profile cannot change an installed VM's engine binding.

Use the original ISO Setup result, **not** a disk-only result. `vars` is the enrolled template, never the VM's writable flash. Obtain the [component pins](lab-prerequisites.md) and receipt from trusted build and transition records. Review the profile's exact bytes and store its digest and the manager executable digest independently. Do not calculate fresh expected values on every start. Keep the profile, command and logs private.

From the repository root, first check the inputs without executing the manager or launcher. Use `python --version` to confirm that `python` selects your native Windows Python 3.13 or newer. Otherwise replace `python` in both commands with the appropriate launcher command, such as `py -3.13` or `py -3.14`.

```powershell
python -B tools/desktop_session.py --profile $Profile --profile-pin $ProfilePin --check-only
```

Then, only for an authorized launch, supply the absolute path to the separate manager and its pin:

```powershell
python -B tools/desktop_session.py --profile $Profile --profile-pin $ProfilePin --manager $Manager --manager-pin $ManagerPin
```

`--check-only` verifies the profile, supplied component packages and original handoff against the approved binding. It does not prove the VM is bootable or check available resources. The supervisor rejects additional fields, duplicate keys, wrong or missing pins, unfinished engine transitions and unexpected manager responses. After approval the existing [disk-only controller](system-boot-lab.md) still enforces resource gates, identity, TPM restore, clock admission and storage guards. A failed check never silently changes profile or switches engines. Session records and logs under `target/desktop-sessions/` are private. Keep the checkout and local packages trusted: this is not isolation from another application running as the same user.
