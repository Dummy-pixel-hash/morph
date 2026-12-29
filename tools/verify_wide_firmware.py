"""Check the ordered GOP entries in the wide build's uncompressed QemuRamfbDxe FFS."""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import uuid

import patch_ramfb_modes as patcher

DRIVER_GUID = uuid.UUID('dce1b094-7dc6-45d0-9fdd-d7fc3cc3e4ef')
EXPECTED_MODES = ((640, 480), (800, 600), (1024, 768)) + patcher.MODES
# EFI_GRAPHICS_OUTPUT_MODE_INFORMATION: nine UINT32s. At link time only
# HorizontalResolution and VerticalResolution are nonzero in each entry.
TABLE = b''.join(struct.pack('<9I', 0, w, h, 0, 0, 0, 0, 0, 0) for w, h in EXPECTED_MODES)


def size24(data, offset):
    return int.from_bytes(data[offset:offset + 3], 'little')


def driver_pe(ffs):
    # Standalone EFI_FFS_FILE_HEADER (no large-file extension in this recipe).
    if (len(ffs) < 24 or ffs[:16] != DRIVER_GUID.bytes_le or ffs[18] != 0x07
            or ffs[19] & 1 or size24(ffs, 20) != len(ffs) or ffs[23] != 0x07
            or (sum(ffs[:24]) - ffs[17] - ffs[23]) & 0xff):
        raise ValueError('Invalid QemuRamfbDxe FFS header or size')
    checksum = (-sum(ffs[24:]) & 0xff) if ffs[19] & 0x40 else 0xaa
    if ffs[17] != checksum:
        raise ValueError('Invalid QemuRamfbDxe FFS data checksum')

    pe = None
    offset = 24
    while offset < len(ffs):
        size = size24(ffs, offset)
        end = offset + size
        if not 4 <= size < 0xffffff or end > len(ffs):
            raise ValueError('Invalid QemuRamfbDxe FFS section size')
        if ffs[offset + 3] == 0x10:  # EFI_SECTION_PE32 (also for PE32+)
            if pe is not None:
                raise ValueError('Multiple QemuRamfbDxe PE sections')
            pe = ffs[offset + 4:end]
        offset = (end + 3) & ~3
    if pe is None:
        raise ValueError('Missing uncompressed QemuRamfbDxe PE section')
    return pe


def table_offset(pe):
    if len(pe) < 64 or pe[:2] != b'MZ':
        raise ValueError('Invalid QemuRamfbDxe DOS header')
    coff = struct.unpack_from('<I', pe, 60)[0]
    if not 64 <= coff <= len(pe) - 24 or pe[coff:coff + 4] != b'PE\0\0':
        raise ValueError('Invalid QemuRamfbDxe PE header')
    machine, count = struct.unpack_from('<HH', pe, coff + 4)
    opt_size = struct.unpack_from('<H', pe, coff + 20)[0]
    opt = coff + 24
    sections = opt + opt_size
    headers_end = sections + count * 40
    if (machine != 0xaa64 or not count or opt_size < 112 or headers_end > len(pe)
            or struct.unpack_from('<H', pe, opt)[0] != 0x20b
            or struct.unpack_from('<H', pe, opt + 68)[0] != 11):
        raise ValueError('Expected a complete AArch64 PE32+ EFI boot-service driver')

    hits = []
    for offset in range(sections, headers_end, 40):
        vsize, _, raw_size, raw = struct.unpack_from('<IIII', pe, offset + 8)
        flags = struct.unpack_from('<I', pe, offset + 36)[0]
        if raw_size and not headers_end <= raw <= len(pe) - raw_size:
            raise ValueError('Truncated or invalid PE section data')
        # Only real initialized, writable, non-executable data; not raw padding.
        if raw_size and flags & 0xa0000040 == 0x80000040:
            data = pe[raw:raw + min(vsize, raw_size)]
            hit = data.find(TABLE)
            while hit != -1:
                if (raw + hit) % 4 == 0:
                    hits.append(raw + hit)
                hit = data.find(TABLE, hit + 1)
    if len(hits) != 1:
        raise ValueError('Expected one ordered wide GOP table in initialized PE data')
    return hits[0]


def verify(source, ffs):
    source = source.replace(b'\r\n', b'\n')
    if (source.count(patcher.WIDE_END) != 1
            or hashlib.sha256(source.replace(patcher.WIDE_END, patcher.BASE_END, 1)).hexdigest()
            != patcher.SOURCE):
        raise ValueError('Expected the exact widescreen patch of the pinned QemuRamfb source')
    pe = driver_pe(ffs)
    offset = table_offset(pe)
    return {
        'scope': 'Ordered GOP entries in a compiled driver FFS intermediate only',
        'driver_guid': str(DRIVER_GUID),
        'patched_source_lf_sha256': hashlib.sha256(source).hexdigest(),
        'driver_ffs_sha256': hashlib.sha256(ffs).hexdigest(),
        'driver_pe_sha256': hashlib.sha256(pe).hexdigest(),
        'table_pe_file_offset': offset,
        'ordered_gop_entries': EXPECTED_MODES,
    }


def read_artifact(path, limit, label='driver artifact'):
    with path.open('rb') as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f'Unexpectedly large {label}')
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path, help='patched pinned QemuRamfb.c')
    parser.add_argument('driver_ffs', type=Path, help='standalone uncompressed QemuRamfbDxe FFS')
    args = parser.parse_args()
    try:
        report = verify(read_artifact(args.source, 1 << 20), read_artifact(args.driver_ffs, 0xffffff))
    except (ValueError, OSError) as exc:
        parser.exit(1, f'{parser.prog}: {exc}\n')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
