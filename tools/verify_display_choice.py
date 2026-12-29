"""Check the embedded PlatformDxe for the one-boot display selector, not its execution."""
import hashlib
import json
from pathlib import Path
import struct
import sys
from uuid import UUID

from patch_display_choice import KEY, SIZES
from verify_wide_firmware import read_artifact, size24
from verify_wide_firmware_fd import FD_SIZES, fv_file, main_volume

PLATFORM_GUID = UUID('d9dcc5df-4007-435e-9098-8970935504b2').bytes_le


def check(fd):
    _, volume = main_volume(fd)
    offset, driver = fv_file(volume, 'FVMAIN', PLATFORM_GUID, 7)
    pos = 24
    pe = None
    while pos < len(driver):
        size = size24(driver, pos)
        if not 4 <= size < 0xffffff or pos + size > len(driver):
            raise ValueError('Invalid PlatformDxe section')
        if driver[pos + 3] == 0x10:
            if pe is not None:
                raise ValueError('Multiple PlatformDxe PE sections')
            pe = bytes(driver[pos + 4:pos + size])
        pos = (pos + size + 3) & ~3
    if not pe or len(pe) < 64 or pe[:2] != b'MZ':
        raise ValueError('Missing PlatformDxe PE')
    coff = struct.unpack_from('<I', pe, 60)[0]
    if coff < 64 or pe[coff:coff + 6] != b'PE\0\0\x64\xaa':
        raise ValueError('Expected an ARM64 platform driver')
    if pe.count(KEY.encode('ascii') + b'\0') != 1:
        raise ValueError('Expected one display selector key in PlatformDxe')
    table = b''.join(struct.pack('<II', *mode) for mode in SIZES)
    if pe.count(table) != 1 or pe.index(table) % 4:
        raise ValueError('Expected the exact ordered display selector table')
    return dict(scope='Static PlatformDxe display selector markers only',
                offset_in_fvmain=offset, platform_pe_sha256=hashlib.sha256(pe).hexdigest(),
                selector_modes=SIZES)


if __name__ == '__main__':
    if len(sys.argv) != 2:
        sys.exit('Usage: verify_display_choice.py QEMU_EFI.fd')
    print(json.dumps(check(read_artifact(Path(sys.argv[1]), max(FD_SIZES), 'raw firmware')), indent=2))
