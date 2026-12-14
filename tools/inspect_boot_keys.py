"""Read-only key inventory for the pinned EDK2 pflash layout after QEMU exits.

Report only presence and length, never key material or unrelated variables.
Presence does not validate signing authorities, revocations or enforcement.
"""
import argparse
import json
from pathlib import Path
import stat
import struct
import uuid

STORE_END = 0x40000
AUTH = uuid.UUID('aaf32c78-947b-439a-a180-2e144ec37792')
GLOBAL = uuid.UUID('8be4df61-93ca-11d2-aa0d-00e098032b8c')
IMAGE_DB = uuid.UUID('d719b2cb-3d3a-4596-a3bc-dad00e67656f')
KEYS = {'PK': GLOBAL, 'KEK': GLOBAL, 'db': IMAGE_DB, 'dbx': IMAGE_DB}


def inventory(data):
    if (len(data) != STORE_END or data[40:44] != b'_FVH' or
            data[16:32] != bytes.fromhex('8d2bf1ff96768b4ca9852747075b4f50') or
            struct.unpack_from('<Q', data, 32)[0] != 0xc0000 or
            struct.unpack_from('<H', data, 48)[0] != 72 or
            sum(struct.unpack_from('<36H', data)) & 0xffff or
            data[72:88] != AUTH.bytes_le or
            struct.unpack_from('<IBB', data, 88) != (STORE_END - 72, 0x5a, 0xfe)):
        raise ValueError('Unexpected EDK2 authenticated store')
    current = {}
    pending = set()
    pos = 100
    while pos < STORE_END:
        if data[pos:pos+2] == b'\xff\xff':
            if data[pos:] != b'\xff' * (STORE_END - pos):
                raise ValueError('Nonempty data after end of variable list')
            break
        if pos + 60 > STORE_END or data[pos:pos+2] != b'\xaa\x55':
            raise ValueError('Invalid authenticated variable header')
        state = data[pos+2]
        # Added, in deleted transition, and the two possible deleted states.
        if state not in (0x3f, 0x3e, 0x3d, 0x3c):
            raise ValueError('Incomplete or unrecognized variable state')
        size, length = struct.unpack_from('<II', data, pos+36)
        start = pos + 60
        end = start + size + length
        if size < 4 or size % 2 or end > STORE_END:
            raise ValueError('Invalid variable bounds')
        name = data[start:start+size].decode('utf-16le')
        if not name.endswith('\0') or '\0' in name[:-1]:
            raise ValueError('Invalid variable name')
        name = name[:-1]
        if name in KEYS and data[pos+44:pos+60] == KEYS[name].bytes_le:
            if state == 0x3e:
                pending.add(name)
            elif state == 0x3f:
                if name in current or length == 0:
                    raise ValueError('Ambiguous or empty active key variable')
                current[name] = length
        pos = (end + 3) & ~3
    if pending.difference(current):
        raise ValueError('Unresolved key update')
    return {key: current.get(key, 0) for key in KEYS}


def inspect(path):
    info = path.lstat()
    if (path.name != 'experimental-vars.fd' and path.name != 'edk2-aarch64-vars.fd') or (
            not stat.S_ISREG(info.st_mode) or info.st_size != 64 * 1024**2 or
            getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError('Expected a regular 64 MiB EDK2 variable image')
    with path.open('rb') as src:
        return inventory(src.read(STORE_END))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('vars', type=Path)
    print(json.dumps({'active_variable_bytes': inspect(parser.parse_args().vars)}, sort_keys=True))
