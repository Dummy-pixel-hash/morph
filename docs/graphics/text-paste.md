# Clipboard and text input

## Automatic text sharing (experimental)

1. Inside Windows, open **This PC → MORPH TOOLS → SHARE**. Approve the guest and host prompts only if you trust both systems.
2. When the title says **Text sharing ON**, use **Ctrl+C / Ctrl+V** in either direction. Close the helper to stop.

**No host prompt?** Older builds call the file **MORPHCLP**. Right-click the viewer title bar → **Share text both ways…**. The automatic prompt appears at most once per viewer, never on USB discovery alone. If sharing stops, reopen the helper and use the menu to reconnect.

The host reads and writes clipboard text only while the viewer is focused. A busy clipboard is retried; a newer pending guest copy replaces the older one, and a new local copy isn't overwritten by an older import waiting to be applied. A VM pause/reset, minimization, disarm or loss of guest heartbeat ends sharing and discards queued text. No automatic paste, Enter, or commands are sent.

Only new `CF_UNICODETEXT` copies are shared, up to 1,000 UTF-16 code units, including Unicode, tabs and line breaks. Oversized or malformed text, images and file lists are not transferred. A clipboard item marked to exclude monitoring, history or cloud sharing is skipped. Imports are marked to exclude monitoring and aren't reflected back. Never copy secrets while sharing: any guest application could access or replace shared text. See the [trust boundary](../security.md#clipboard-trust-boundary).

The wire format is a fixed-size HID feature report. Guest helper and host validate the version, size and UTF-16. Revision checks reject stale replies. With the updated host and helper, an old helper also stops if the host has already started another session. Synthetic Windows tests exercise both peers with fake clipboards and simulated feature reports. Driver enumeration, real focus changes and delivery still require a Windows trial.

### Optional delivery without network access

Use a trusted disk-only build with `--native-view --native-input --shared-clipboard`. The USB HID channel is initially disabled and doesn't require networking or an installed driver. If you already have a verified guest copy of the helper, run it directly; otherwise request the read-only drive below.

Build the helper in a Windows CLANGARM64 development shell with `clang -std=c11 -O2 -s -static -Wall -Wextra -Werror tools/morph_clip_guest.c -lhid -lcfgmgr32 -luser32 -o MORPHCLP.EXE`. Keep it in `guest-tools/MORPHCLP.EXE` beside (not inside) the verified `qemu-package` directory. Record the SHA-256 from the trusted build. Add `--clipboard-helper-pin <sha256>` alongside `--shared-clipboard` only if you want to expose this helper in the guest. The controller presents the same pinned bytes as `SHARE.EXE` on an 8 MiB, single-file FAT16 volume under the private capture, holds it read-only, checks the block node before hotplug, and never autoruns or installs the file. This is not installer media or a host folder share. No input, clipboard or helper option is implicit in networking.

## One-way typing without the helper

In the focused native Win32 MORPH viewer, with local input armed and a usable guest display, open the title-bar system menu and choose **Type host clipboard text into guest…**. The viewer asks for confirmation (default **No**). It checks the clipboard sequence number without reading contents before asking. It opens the clipboard only after **Yes**, while the viewer is still eligible, and rejects a changed clipboard. Exit borderless mode to use the menu.

Choose a safe guest text field first. This types virtual keyboard input; it does not set the guest clipboard, check the selected guest application, or submit the field. A US keyboard layout is required. Guest IMEs, sticky keys, macros, application shortcuts, and other input sources can affect how the guest interprets keys. Do not use this to send secrets or commands.

- Accepts only `CF_UNICODETEXT` with 1–128 printable US ASCII characters (space through `~`) and a NUL terminator. Newlines, tabs, other controls, non-ASCII, empty or malformed text, and strings over 128 characters are rejected in full. The viewer checks the text length, not the size of its Windows allocation. There is no truncation and no synthesized Enter.
- The entire validated string must fit into an idle viewer input queue or nothing is queued. A single pending pointer move can be replaced, not a key or button event. It is sent through the existing virtual HID keyboard, one complete keypress at a time, with temporary Shift only as needed. One glyph cannot start until the selected HID queue is empty and has no pressed keys; a stalled keyboard is not flooded. Caps Lock uses the guest keyboard's reported LED state, not the host's.
- Losing viewer focus, pausing, disarming, resetting, invalidating the presented frame, or manually using the guest keyboard or mouse buttons cancels unsent characters. The deadline is three seconds or 100 ms per character, whichever is longer. The guest may already have received a prefix, and complete keypresses already submitted to the virtual keyboard cannot be recalled.
- The typing fallback does not use a guest agent, background sync, reverse transfer, file ingestion, or host-wide input injection. MORPH does not log clipboard contents; ordinary QEMU keyboard tracing, if explicitly enabled, can observe the resulting keystrokes.

## Offline test

Run `python -B tools/check_display.py --native-only` with the Windows Clang/GLib SDK. This includes a hidden-window menu test and a separate `--paste-only` run with synthetic text, focus, confirmation and keyboard queues. Neither accesses the real clipboard or starts QEMU. The viewer patch changes QEMU's `QemuInputHandler` layout; rebuild from a fresh source tree, not by swapping individual objects into an older build.
