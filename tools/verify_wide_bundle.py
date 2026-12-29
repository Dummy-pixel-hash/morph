"""Check an extracted sp804-secure-wide lab bundle offline; do not deploy or enroll it."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import struct
import sys

if __name__ == '__main__':
    sys.dont_write_bytecode = True

from package_pflash import FLASH_SIZE
from verify_wide_firmware import driver_pe, verify
from verify_wide_firmware_fd import FD_SIZES, verify_fd

EDK2_COMMIT = '3d244c3b364bd4e21261380662186d064659161c'
VARS_SIZE = 0xc0000
CHUNK_SIZE = 1 << 20
PAIRS = (('QEMU_EFI.fd', 'edk2-aarch64-code.fd'),
         ('QEMU_VARS.fd', 'edk2-aarch64-vars.fd'))
FLASH_MEMBERS = {name for pair in PAIRS for name in pair}
ROOT_FILES = FLASH_MEMBERS | {'SHA256SUMS', 'source-commit.txt', 'EDK2-LICENSE.txt',
                              'diagnostic.patch', 'NOTICE.txt'}
GOP_FILES = {'QemuRamfb.c', 'QemuRamfbDxe.ffs', 'evidence.json'}
# Windows reparse, offline and recall attributes, including junctions/placeholders.
REDIRECTED = 0x400 | 0x1000 | 0x40000 | 0x400000


def local_stat(path, *, directory=False):
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (not kind(info.st_mode) or getattr(info, 'st_file_attributes', 0) & REDIRECTED
            or (not directory and info.st_nlink != 1)):
        raise ValueError(f'{path}: expected a regular {"directory" if directory else "file"}, not a link or placeholder')
    return info


def check_inventory(directory, files, directories=()):
    missing = files.union(directories)
    with os.scandir(directory) as entries:
        for entry in entries:
            if entry.name not in missing:
                raise ValueError(f'{directory}: unexpected bundle entry {entry.name!r}')
            local_stat(directory / entry.name, directory=entry.name in directories)
            missing.remove(entry.name)
    if missing:
        raise ValueError(f'{directory}: missing bundle entries: {", ".join(sorted(missing))}')


@contextmanager
def open_member(path):
    before = local_stat(path)
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    flags |= getattr(os, 'O_NONBLOCK', 0)
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        actual = os.fstat(stream.fileno())
        if not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1 or not os.path.samestat(before, actual):
            raise ValueError(f'{path}: bundle member changed while opening')
        yield stream, actual.st_size


def read_member(path, limit, *, sizes=None):
    with open_member(path) as (stream, size):
        if size > limit or (sizes is not None and size not in sizes):
            raise ValueError(f'{path.name}: unexpected size ({size} bytes)')
        data = stream.read(size + 1)
        if len(data) != size:
            raise ValueError(f'{path.name}: bundle member changed size while reading')
        return data


def read_manifest(path, expected):
    data = read_member(path, 4096)
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError('SHA256SUMS: SHA-256 does not match the independently supplied digest')
    members = {}
    if not data.endswith(b'\n'):
        raise ValueError('SHA256SUMS: expected LF-terminated entries')
    for row in data[:-1].split(b'\n'):
        match = re.fullmatch(rb'([0-9a-f]{64})  ([A-Za-z0-9_.-]+)', row)
        if not match:
            raise ValueError('SHA256SUMS: invalid workflow manifest entry')
        digest, name = (part.decode('ascii') for part in match.groups())
        if name not in FLASH_MEMBERS or name in members:
            raise ValueError(f'SHA256SUMS: unexpected or duplicate member {name!r}')
        members[name] = digest
    if members.keys() != FLASH_MEMBERS:
        raise ValueError('SHA256SUMS: expected all four flash members')
    return members


def check_vars_header(raw):
    # The variable-volume layout accepted by package_pflash.py; not a key inventory.
    if (raw[16:32] != bytes.fromhex('8d2bf1ff96768b4ca9852747075b4f50')
            or struct.unpack_from('<Q4s', raw, 32) != (VARS_SIZE, b'_FVH')
            or struct.unpack_from('<H', raw, 48)[0] != 72
            or sum(struct.unpack_from('<36H', raw)) & 0xffff):
        raise ValueError('QEMU_VARS.fd: unsupported variable volume header')


def check_padded(path, raw_name, raw, expected):
    """Bind the digest and the raw-prefix/zero-tail comparisons to the same read."""
    digest = hashlib.sha256()
    with open_member(path) as (stream, size):
        if size != FLASH_SIZE or size < len(raw):
            raise ValueError(f'{path.name}: expected a {FLASH_SIZE}-byte pflash image')
        for offset in range(0, len(raw), CHUNK_SIZE):
            prefix = raw[offset:offset + CHUNK_SIZE]
            block = stream.read(len(prefix))
            if block != prefix:
                raise ValueError(f'{path.name}: prefix differs from {raw_name}')
            digest.update(block)
        remaining = size - len(raw)
        while remaining:
            count = min(remaining, CHUNK_SIZE)
            block = stream.read(count)
            if len(block) != count or block.count(b'\0') != count:
                raise ValueError(f'{path.name}: pflash extension is not entirely zero-filled')
            digest.update(block)
            remaining -= count
        if stream.read(1):
            raise ValueError(f'{path.name}: bundle member changed size while reading')
    if digest.hexdigest() != expected:
        raise ValueError(f'{path.name}: SHA-256 mismatch against SHA256SUMS')


def check_pe_scan_budget(driver):
    # The shared verifier scans PE ranges independently. Do not let overlapping
    # ranges multiply the scan or its list of table hits beyond the PE size.
    pe = driver_pe(driver)
    if len(pe) < 64:
        return  # The shared verifier reports invalid PE headers.
    coff = struct.unpack_from('<I', pe, 60)[0]
    if not 64 <= coff <= len(pe) - 24:
        return
    count = struct.unpack_from('<H', pe, coff + 6)[0]
    start = coff + 24 + struct.unpack_from('<H', pe, coff + 20)[0]
    end = start + 40 * count
    if end <= len(pe) and sum(struct.unpack_from('<I', pe, i + 16)[0]
                              for i in range(start, end, 40)) > len(pe):
        raise ValueError('QemuRamfbDxe.ffs: PE section scan exceeds image size')


def unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate JSON keys')
    return result


def check_evidence(data, expected):
    try:
        evidence = json.loads(data.decode('utf-8'), object_pairs_hook=unique_keys)
        # Normalize tuple/list representation without accepting True or 1.0 as integer 1.
        matches = json.dumps(evidence, sort_keys=True, allow_nan=False) == json.dumps(expected, sort_keys=True)
    except (ValueError, RecursionError) as exc:
        raise ValueError('wide-gop/evidence.json: invalid workflow evidence JSON') from exc
    if not matches:
        raise ValueError('wide-gop/evidence.json: differs from recalculated driver evidence')


def check_staging(directory):
    """Validate the exact upload layout; this does not authenticate any file."""
    directory = Path(directory)
    if '..' in directory.parts or (directory.anchor and not directory.is_absolute()):
        raise ValueError('use a direct bundle directory without parent traversal')
    directory = directory.absolute()
    if os.name == 'nt' and (not re.fullmatch('[A-Za-z]:', directory.drive)
                            or any(':' in part for part in directory.parts[1:])):
        raise ValueError('use a bundle directory on a local drive')
    for component in (*reversed(directory.parents), directory):
        local_stat(component, directory=True)
    check_inventory(directory, ROOT_FILES, ('wide-gop',))
    gop = directory / 'wide-gop'
    check_inventory(gop, GOP_FILES)
    return directory


def verify_bundle(directory, manifest_sha256):
    if not re.fullmatch('[0-9a-fA-F]{64}', manifest_sha256):
        raise ValueError('expected an independent SHA256SUMS SHA-256 (64 hex digits)')
    manifest_sha256 = manifest_sha256.lower()
    directory = check_staging(directory)
    gop = directory / 'wide-gop'
    manifest = read_manifest(directory / 'SHA256SUMS', manifest_sha256)
    if read_member(directory / 'source-commit.txt', 128) != (EDK2_COMMIT + '\n').encode('ascii'):
        raise ValueError('source-commit.txt: unexpected EDK2 revision')

    sizes = {}
    for (raw_name, flash_name), allowed_sizes in zip(PAIRS, (FD_SIZES, (VARS_SIZE,))):
        raw = read_member(directory / raw_name, max(allowed_sizes), sizes=allowed_sizes)
        if hashlib.sha256(raw).hexdigest() != manifest[raw_name]:
            raise ValueError(f'{raw_name}: SHA-256 mismatch against SHA256SUMS')
        if raw_name == 'QEMU_EFI.fd':
            code = raw
        else:
            check_vars_header(raw)
        check_padded(directory / flash_name, raw_name, raw, manifest[flash_name])
        sizes.update({raw_name: len(raw), flash_name: FLASH_SIZE})

    source = read_member(gop / 'QemuRamfb.c', 1 << 20)
    driver = read_member(gop / 'QemuRamfbDxe.ffs', 0xffffff)
    evidence = read_member(gop / 'evidence.json', 16 << 10)
    check_pe_scan_budget(driver)
    check_evidence(evidence, verify(source, driver))
    return {
        'scope': 'Offline consistency check only; not trust enrollment, qualification, or live deployment',
        'edk2_source_commit': EDK2_COMMIT,
        'manifest_sha256': manifest_sha256,
        'flash_members': {name: {'bytes': sizes[name], 'sha256': manifest[name]} for name in manifest},
        'workflow_evidence_sha256': hashlib.sha256(evidence).hexdigest(),
        'raw_code_driver': verify_fd(source, driver, code),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('bundle', type=Path, help='extracted workflow output directory (not a ZIP)')
    parser.add_argument('--manifest-sha256', required=True,
                        help='independently recorded SHA-256 of the reviewed SHA256SUMS file')
    args = parser.parse_args()
    try:
        report = verify_bundle(args.bundle, args.manifest_sha256)
    except (ValueError, OSError) as exc:
        parser.exit(1, f'{parser.prog}: {exc}\n')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
