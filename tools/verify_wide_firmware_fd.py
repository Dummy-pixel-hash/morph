"""Experimental offline check of the verified wide GOP driver in an ArmVirt QEMU_EFI.fd."""
import argparse
import hashlib
import json
import lzma
from pathlib import Path
import struct
from uuid import UUID

from verify_wide_firmware import DRIVER_GUID, read_artifact, size24, verify

COMPACT_OFFSET = 0x1000
FD_SIZES = (2 << 20, 3 << 20)
FV_LIMIT = 16 << 20
LZMA_MEMLIMIT = 32 << 20
FFS2 = UUID('8c8ce578-8a3d-4f1c-9935-896185c32dd3').bytes_le
# ArmVirtQemuFvMain.fdf.inc FvNameGuid, emitted by GenFv in a leading PAD file.
MAIN_NAME = UUID('64074afe-340a-4be6-94ba-91b5b4d0f71e').bytes_le
# ArmVirtQemu.fdf: FVMAIN_COMPACT -> FILE FV_IMAGE -> GUIDED -> FV_IMAGE.
WRAPPER = UUID('9e21fd93-9c72-4c15-8c4b-e77f1db2d792').bytes_le
LZMA = UUID('ee4e5898-3914-4259-9d6e-dc7bd79403cf').bytes_le


def align8(offset):
    return (offset + 7) & ~7


def fv_file(volume, label, guid, kind):
    """Walk a PI FFS2 FV from its header, not by searching for GUIDs or magic bytes."""
    if len(volume) < 72 or volume[16:32] != FFS2 or volume[40:44] != b'_FVH' or volume[55] != 2:
        raise ValueError(f'{label}: unsupported firmware volume header')
    size, _, attrs, header_size, _, ext, reserved, _ = struct.unpack_from('<Q4sIHHHBB', volume, 32)
    if size != len(volume) or not 72 <= header_size <= size or header_size % 8 or reserved:
        raise ValueError(f'{label}: invalid firmware volume size or header')
    if sum(n for n, in struct.iter_unpack('<H', volume[:header_size])) & 0xffff:
        raise ValueError(f'{label}: invalid firmware volume header checksum')
    total = 0
    for count, length in struct.iter_unpack('<II', volume[56:header_size - 8]):
        if not count or not length:
            raise ValueError(f'{label}: invalid block map')
        total += count * length
    if total != size or any(volume[header_size - 8:header_size]):
        raise ValueError(f'{label}: invalid block map size or terminator')

    if ext:
        # Only the name-only extension in the pinned ArmVirt layout. The loop
        # still validates the PAD file checksum, state, bounds and alignment.
        if (label != 'FVMAIN' or not attrs & 0x800 or ext != header_size + 24
                or volume[header_size:header_size + 16] != b'\xff' * 16
                or volume[header_size + 18:header_size + 23] != b'\xf0\x00\x2c\x00\x00'
                or volume[ext:ext + 20] != MAIN_NAME + struct.pack('<I', 20)):
            raise ValueError(f'{label}: unsupported firmware volume extension header')
    if label == 'FVMAIN_COMPACT' and not attrs & 0x800:
        raise ValueError(f'{label}: unsupported erase polarity')
    start = header_size
    found = None
    erase = 0xff if attrs & 0x800 else 0
    # Cap work even on a decoded volume packed with tiny fake file headers.
    for _ in range(4096):
        if start == size:
            break
        head = volume[start:start + 24]
        if sum(head) == len(head) * erase:
            if sum(volume[start:]) != (size - start) * erase:
                raise ValueError(f'{label}: non-erased bytes after free space')
            break
        if len(head) != 24 or head[19] & 0x81 or not (1 <= head[18] <= 0x0f or head[18] == 0xf0):
            raise ValueError(f'{label}: unsupported FFS header, attributes or file type')
        length = size24(head, 20)
        end = start + length
        next_file = align8(end)
        if not 24 <= length < 0xffffff or next_file > size:
            raise ValueError(f'{label}: invalid FFS size or alignment')
        if (head[23] ^ erase) != 7 or (sum(head) - head[17] - head[23]) & 0xff:
            raise ValueError(f'{label}: invalid FFS state or header checksum')
        check = (-sum(volume[start + 24:end]) & 0xff) if head[19] & 0x40 else 0xaa
        if head[17] != check or sum(volume[end:next_file]) != (next_file - end) * erase:
            raise ValueError(f'{label}: invalid FFS data checksum or padding')
        if label == 'FVMAIN_COMPACT' and head[:16] == DRIVER_GUID.bytes_le:
            raise ValueError(f'{label}: unexpected QemuRamfbDxe outside FVMAIN')
        if head[:16] == guid:
            if head[18] != kind or found is not None:
                raise ValueError(f'{label}: wrong type or duplicate FFS {UUID(bytes_le=guid)}')
            found = start, volume[start:end]
        start = next_file
    else:
        raise ValueError(f'{label}: unsupported FFS file count')
    if found is None:
        raise ValueError(f'{label}: missing FFS {UUID(bytes_le=guid)}')
    return found


def fv_section(data, kind):
    """Accept one ordinary section, optionally preceded by a zero RAW alignment pad."""
    if len(data) < 4:
        raise ValueError('Unsupported truncated section header')
    size = size24(data, 0)
    if data[3] == 0x19:  # EFI_SECTION_RAW, used for alignment only here.
        padded = (size + 3) & ~3
        if not 4 <= size <= 0x10000 or len(data) < padded + 4 or any(data[4:padded]):
            raise ValueError('Unsupported RAW section padding')
        data = data[padded:]
        size = size24(data, 0)
    if data[3] != kind or not 4 <= size < 0xffffff or size != len(data):
        raise ValueError('Unsupported section type, size, or extra sections')
    return data[4:]


def decompress_fv(data):
    # EDK2 LZMA GUID (not LZMAF86): 5 property bytes, UINT64 decoded size,
    # then range-coded LZMA data. Require a concrete size and a complete stream.
    if len(data) < 13:
        raise ValueError('Unsupported truncated LZMA header')
    size = struct.unpack_from('<Q', data, 5)[0]
    if not 4 + 72 <= size <= FV_LIMIT:
        raise ValueError('Unsupported LZMA decoded size (unknown or out of bounds)')
    decoder = lzma.LZMADecompressor(format=lzma.FORMAT_ALONE, memlimit=LZMA_MEMLIMIT)
    try:
        decoded = decoder.decompress(data, max_length=size + 1)
    except lzma.LZMAError as exc:
        raise ValueError('Unsupported or invalid LZMA stream (including decoder memory limit)') from exc
    if len(decoded) != size or not decoder.eof or decoder.unused_data:
        raise ValueError('Invalid LZMA decoded size, incomplete stream, or extra input')
    return fv_section(memoryview(decoded), 0x17)  # EFI_SECTION_FIRMWARE_VOLUME_IMAGE


def main_volume(fd):
    if len(fd) not in FD_SIZES or fd[:4] != bytes.fromhex('00040014'):
        raise ValueError('Unsupported FD: expected raw AArch64 ArmVirt QEMU_EFI.fd (2 or 3 MiB)')
    compact = memoryview(fd)[COMPACT_OFFSET:]
    wrapper_offset, wrapper = fv_file(compact, 'FVMAIN_COMPACT', WRAPPER, 0x0b)
    guided = fv_section(wrapper[24:], 0x02)  # EFI_SECTION_GUID_DEFINED
    if (len(guided) < 20 or guided[:16] != LZMA
            or struct.unpack_from('<HH', guided, 16) != (24, 1)):
        raise ValueError('Unsupported GUID-defined section (expected simple processing-required LZMA)')
    return wrapper_offset, decompress_fv(guided[20:])


def verify_fd(source, ffs, fd):
    report = verify(source, ffs)
    wrapper_offset, main_fv = main_volume(fd)
    driver_offset, driver = fv_file(main_fv, 'FVMAIN', DRIVER_GUID.bytes_le, 0x07)
    # GenFv encodes the state byte with the containing FV's erase polarity.
    # The walk already checked that byte; all other bytes must match the FFS.
    if driver[:23] != ffs[:23] or driver[24:] != ffs[24:]:
        raise ValueError('Embedded QemuRamfbDxe differs from the verified FFS intermediate')
    return dict(report,
                scope='Experimental offline match of the compiled GOP driver in raw ArmVirt QEMU_EFI.fd',
                qemu_efi_fd_sha256=hashlib.sha256(fd).hexdigest(),
                fvmain_wrapper_fd_offset=COMPACT_OFFSET + wrapper_offset,
                driver_fvmain_offset=driver_offset,
                embedded_driver_ffs_sha256=hashlib.sha256(driver).hexdigest())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path, help='patched pinned QemuRamfb.c')
    parser.add_argument('driver_ffs', type=Path, help='standalone uncompressed QemuRamfbDxe FFS')
    parser.add_argument('firmware', type=Path, help='raw QEMU_EFI.fd, not packaged pflash')
    args = parser.parse_args()
    try:
        report = verify_fd(read_artifact(args.source, 1 << 20),
                           read_artifact(args.driver_ffs, 0xffffff),
                           read_artifact(args.firmware, max(FD_SIZES), 'FD (expected raw QEMU_EFI.fd)'))
    except (ValueError, OSError) as exc:
        parser.exit(1, f'{parser.prog}: {exc}\n')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
