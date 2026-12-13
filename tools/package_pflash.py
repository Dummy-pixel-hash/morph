"""Package matching EDK2 code/variable flash images using QEMU's upstream 64 MiB layout.

The pinned QEMU roms/edk2-build.config specifies 64m for both ARM64
flash files; roms/edk2-build.py uses truncate, i.e. zero extension.
This does not enroll Secure Boot keys or establish TPM support.
"""
import pathlib
import struct
import sys

FLASH_SIZE = 64 * 1024 * 1024


def package(directory):
    directory = pathlib.Path(directory)
    code = (directory / 'QEMU_EFI.fd').read_bytes()
    variables = (directory / 'QEMU_VARS.fd').read_bytes()
    if len(code) not in (2 * 1024 * 1024, 3 * 1024 * 1024):
        raise ValueError('Unexpected EDK2 code image size')
    if code[:4] != bytes.fromhex('00040014'):
        raise ValueError('Unexpected ARM64 firmware entry instruction')
    if (len(variables) != 0xc0000 or variables[40:44] != b'_FVH'
            or struct.unpack_from('<Q', variables, 32)[0] != len(variables)
            or variables[16:32] != bytes.fromhex('8d2bf1ff96768b4ca9852747075b4f50')):
        raise ValueError('Unexpected EDK2 variable store layout')
    header_length = struct.unpack_from('<H', variables, 48)[0]
    if header_length != 72 or sum(struct.unpack_from('<36H', variables)) & 0xffff:
        raise ValueError('Invalid firmware volume header checksum')
    for name, data in [('edk2-aarch64-code.fd', code), ('edk2-aarch64-vars.fd', variables)]:
        path = directory / name
        with path.open('xb') as stream:
            stream.write(data)
            stream.truncate(FLASH_SIZE)
        print(f'{name}: {len(data)} bytes extended to {FLASH_SIZE}')


if __name__ == '__main__':
    package(sys.argv[1])
