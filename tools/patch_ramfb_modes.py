"""Build-only widescreen GOP modes for a separate pinned ArmVirt firmware lab."""
import hashlib
from pathlib import Path
import sys

# Normalized LF source at EDK2 3d244c3b364bd4e21261380662186d064659161c.
SOURCE = '9f919af8cfb9861a359197e96c97796169b6509e823a11a1ba196fa4106f03a9'
MODES = ((1280, 720), (1280, 800), (1600, 900), (1920, 1080))
BASE_END = b'    768,  // VerticalResolution\n  }\n};'
ADDITIONS = ''.join(f',{{\n    0,\n    {w},\n    {h},\n  }}' for w, h in MODES).encode('ascii')
WIDE_END = BASE_END.replace(b'\n};', ADDITIONS + b'\n};')


def patch(root):
    source = Path(root)/'OvmfPkg/QemuRamfbDxe/QemuRamfb.c'
    raw = source.read_bytes()
    text = raw.replace(b'\r\n', b'\n')
    if hashlib.sha256(text).hexdigest() != SOURCE:
        raise ValueError('Unexpected or already patched QemuRamfb source')
    # Keep early RAMFB startup at mode 1 (800x600). Appending 1280x800
    # lets GraphicsConsoleDxe select ArmVirt's existing default at bind time.
    # RAMFB reserves pages for the largest entry, not the startup mode.
    if text.count(BASE_END) != 1:
        raise ValueError('Unexpected GOP mode table')
    text = text.replace(BASE_END, WIDE_END, 1)
    if b'\r\n' in raw:
        text = text.replace(b'\n', b'\r\n')
    source.write_bytes(text)


if __name__ == '__main__':
    patch(sys.argv[1])
