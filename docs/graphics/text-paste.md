# Clipboard and text input

## Automatic text sharing (experimental)

**Direct clipboard (V3, experimental).** With a matching manager, engine and guest helper, check **Share text both ways with Ctrl+C / Ctrl+V** before Start. This is your host approval for this boot. Only enable it with a trusted guest.

1. **First use:** in guest Windows, open **This PC → MORPH TOOLS → SHARE.EXE**. Leave **Start at sign-in** off until you have successfully copied text in both directions.
2. **Each session:** keep the MORPH viewer focused when you choose **Connect** in guest Windows. Wait for **Text sharing ON** in the viewer title before switching away. Losing focus can consume the one-time host approval without connecting.
3. **Copy and paste:** use normal **Ctrl+C** and **Ctrl+V** for new text. The helper minimizes when sharing starts. To stop, restore the helper and choose **Stop sharing** or close it.

The helper is necessary because the framebuffer and keyboard do not expose the Windows guest clipboard. Without sign-in startup, open the helper manually each session. With startup enabled, the helper looks for a device for up to 15 seconds at sign-in, exits quietly if absent, and never consents for you. **Remove sign-in startup** removes only the matching guest account's startup entry, not its local file. No guest service, administrator access or network is required. **Known issue:** on a Windows ARM64 trial the helper discovered the HID device but then reported that it stopped responding. Attachment does not establish that text can transfer. The cause remains unconfirmed. Leave sign-in startup off until a round trip succeeds.

**Older builds and manual lab sessions:** use **Allow sharing** or **Connect** in the helper, then approve the separate host prompt within a minute. Older guest drives may name the file **MORPHCLP**.

**Retry after losing focus?** The first V3 connection normally needs no host prompt. If you used up that approval, you may need to approve again: right-click the MORPH viewer's title bar on the host PC and choose **Share text both ways…**, then choose **Try again** and **Connect** in the helper. Skip the title-bar step if the viewer already says **Waiting for guest clipboard**. If the title bar is hidden, press **Ctrl+Alt+Enter** in the viewer first. The automatic prompt appears at most once per viewer, never on USB discovery alone. Older viewers may require the menu every time.

**Sharing stopped?** Don't keep reconnecting or install the helper to work around an error. The updated helper distinguishes failed reads, invalid reports, failed request or handshake writes, and exchange failures. Note the exact message and Windows error number, if present. The diagnostic viewer records a bounded set of `MORPH: clipboard HID` stage labels in the private launcher log, not clipboard contents. `handshake-accepted` alone is not a successful paste. If you previously enabled startup, confirm that you're running the new helper from the tools drive rather than an old local copy. Don't run two copies at once.

**Device not found?** The updated helper checks for up to 15 seconds. Choose **Try again** if Windows is still detecting the device. If the drive or device stays missing, check the [host startup options](#optional-delivery-without-network-access).

**Declined, timed out or disconnected?** Choose **Try again** in the updated helper (or reopen an older helper), allow sharing again in Windows, then use the host menu if there's no prompt. Close any other running helper first. If the viewer already says **Waiting for guest clipboard**, don't toggle the menu item off; allow sharing in the guest. The helper doesn't reconnect automatically.

The host reads and writes clipboard text only while the viewer is focused. A new guest copy requests immediate synchronization; switching away before it arrives can delay transfer until you refocus. If a host copy is still in flight when you press Ctrl+V, the viewer can hold the original key events for up to 750 ms. Focus loss or timeout cancels queued input. Delivery is not guaranteed; verify the pasted text before submitting it. A busy clipboard is retried; a newer pending guest copy replaces the older one, and a new local copy isn't overwritten by an older import waiting to be applied. A VM pause/reset, minimization, disarm or loss of guest heartbeat ends sharing and discards queued text. No automatic paste, Enter, or commands are sent.

Only new `CF_UNICODETEXT` copies are shared, up to 1,000 UTF-16 code units, including Unicode, tabs and line breaks. Oversized or malformed text, images and file lists are not transferred. A clipboard item marked to exclude monitoring, history or cloud sharing is skipped. Imports are marked to exclude monitoring and aren't reflected back. Never copy secrets while sharing: any guest application could access or replace shared text. See the [trust boundary](../security.md#clipboard-trust-boundary).

The wire format is a fixed-size HID feature report. Guest helper and host validate the version, size and UTF-16. Revision checks reject stale replies. With the updated host and helper, an old helper also stops if the host has already started another session. Synthetic Windows tests exercise both peers with fake clipboards and simulated feature reports. Driver enumeration, real focus changes and delivery still require a Windows trial.

### Optional delivery without network access

Use a trusted disk-only build with `--native-view --native-input --shared-clipboard`. The USB HID channel is initially disabled and doesn't require networking or an installed driver. If you already have a verified guest copy of the helper, run it directly; otherwise request the read-only drive below.

Build the helper in a Windows CLANGARM64 development shell with `clang -std=c11 -O2 -s -static -Wall -Wextra -Werror tools/morph_clip_guest.c -lhid -lcfgmgr32 -luser32 -ladvapi32 -o MORPHCLP.EXE`. Keep it in `guest-tools/MORPHCLP.EXE` beside (not inside) the verified `qemu-package` directory. Record the SHA-256 from the trusted build. Add `--clipboard-helper-pin <sha256>` alongside `--shared-clipboard` only if you want to expose this helper in the guest. The controller presents the same pinned bytes as `SHARE.EXE` on an 8 MiB, single-file FAT16 volume under the private capture, holds it read-only, checks the block node before hotplug, and never autoruns or installs the file. This is not installer media or a host folder share. No input, clipboard or helper option is implicit in networking.

## One-way typing without the helper

In the focused native Win32 MORPH viewer, with local input armed and a usable guest display, open the title-bar system menu and choose **Type host clipboard text into guest…**. The viewer asks for confirmation (default **No**). It checks the clipboard sequence number without reading contents before asking. It opens the clipboard only after **Yes**, while the viewer is still eligible, and rejects a changed clipboard. Exit borderless mode to use the menu.

Choose a safe guest text field first. This types virtual keyboard input; it does not set the guest clipboard, check the selected guest application, or submit the field. A US keyboard layout is required. Guest IMEs, sticky keys, macros, application shortcuts, and other input sources can affect how the guest interprets keys. Do not use this to send secrets or commands.

- Accepts only `CF_UNICODETEXT` with 1–128 printable US ASCII characters (space through `~`) and a NUL terminator. Newlines, tabs, other controls, non-ASCII, empty or malformed text, and strings over 128 characters are rejected in full. The viewer checks the text length, not the size of its Windows allocation. There is no truncation and no synthesized Enter.
- The entire validated string must fit into an idle viewer input queue or nothing is queued. A single pending pointer move can be replaced, not a key or button event. It is sent through the existing virtual HID keyboard, one complete keypress at a time, with temporary Shift only as needed. One glyph cannot start until the selected HID queue is empty and has no pressed keys; a stalled keyboard is not flooded. Caps Lock uses the guest keyboard's reported LED state, not the host's.
- Losing viewer focus, pausing, disarming, resetting, invalidating the presented frame, or manually using the guest keyboard or mouse buttons cancels unsent characters. The deadline is three seconds or 100 ms per character, whichever is longer. The guest may already have received a prefix, and complete keypresses already submitted to the virtual keyboard cannot be recalled.
- The typing fallback does not use a guest agent, background sync, reverse transfer, file ingestion, or host-wide input injection. MORPH does not log clipboard contents; ordinary QEMU keyboard tracing, if explicitly enabled, can observe the resulting keystrokes.

## Offline test

Run `python -B tools/check_display.py --native-only` with the Windows Clang/GLib SDK. This includes a hidden-window menu test and a separate `--paste-only` run with synthetic text, focus, confirmation and keyboard queues. Neither accesses the real clipboard or starts QEMU. The viewer patch changes QEMU's `QemuInputHandler` layout; rebuild from a fresh source tree, not by swapping individual objects into an older build.
