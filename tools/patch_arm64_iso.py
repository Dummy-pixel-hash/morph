"""Create a separate optical-boot test ISO. No mounting, elevation or in-place edits.

Only the pinned ARM64 El Torito boot image is replaced. This is NOT a full
Microsoft media refresh; extracted USB files, fonts and Windows images are not serviced.
"""
import argparse
import ctypes
import hashlib
import os
from pathlib import Path
import shutil
import stat
import struct
import tempfile

SECTOR = 2048
SIZE = 3360 * 512
OLD = '0be1d959458b3a83ba84c7f58b1f4d0ca080abccecd53eae157c8d2f9bff2f98'
NEW = '30b807837f6394250fd7f7e3275d6a194b5d82f07f8169be383023da79c8f12d'
GUIDE = 'https://support.microsoft.com/help/5053484'
RESERVE = 8 * 1024**3


def require(ok, why):
    if not ok:
        raise ValueError(why)


def locate(src):
    src.seek(17 * SECTOR)
    descriptor = src.read(SECTOR)
    require(len(descriptor) == SECTOR and descriptor.startswith(b'\0CD001\1EL TORITO SPECIFICATION'),
            'Expected an El Torito boot record at sector 17')
    catalog = struct.unpack_from('<I', descriptor, 71)[0]
    require(catalog > 17, 'Invalid boot catalog offset')
    src.seek(catalog * SECTOR)
    entries = src.read(SECTOR)
    require(len(entries) == SECTOR and entries[:2] == b'\x01\xef' and entries[30:32] == b'\x55\xaa'
            and not sum(struct.unpack_from('<16H', entries)) & 0xffff
            and entries[32:34] == b'\x88\0' and not any(entries[64:]),
            'Expected a single bootable UEFI no-emulation entry')
    count, block = struct.unpack_from('<HI', entries, 38)
    offset = block * SECTOR
    require(count * 512 == SIZE and block > catalog and offset + SIZE <= src.seek(0, 2),
            'Unsupported boot image size or range')
    src.seek(offset)
    return offset, hashlib.sha256(src.read(SIZE)).hexdigest()


def regular(path):
    require(path.is_absolute() and '..' not in path.parts and path.drive.endswith(':') and
            ':' not in str(path)[2:] and not str(path).startswith('\\\\'), 'Use a local drive path')
    require(ctypes.windll.kernel32.GetDriveTypeW(path.anchor) == 3, 'Expected a fixed local drive')
    for component in (path, *path.parents):
        require(not component.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT,
                'Refusing redirected paths')
    require(stat.S_ISREG(path.lstat().st_mode), 'Expected a regular file')


def copy_exact(src, dst, count, digest):
    while count:
        chunk = src.read(min(count, 1024 * 1024))
        require(chunk, 'Source truncated during copy')
        require(dst.write(chunk) == len(chunk), 'Short ISO write')
        digest.update(chunk)
        count -= len(chunk)


def rebuild(src, dst, replacement, length):
    offset, old = locate(src)
    require(old == OLD, 'Unknown or already updated source boot image')
    require(len(replacement) == SIZE and hashlib.sha256(replacement).hexdigest() == NEW,
            'Unsupported Microsoft 2023 boot image')
    digest = hashlib.sha256()
    src.seek(0)
    copy_exact(src, dst, offset, digest)
    require(hashlib.sha256(src.read(SIZE)).hexdigest() == OLD, 'Source boot image changed')
    require(dst.write(replacement) == SIZE, 'Short boot image write')
    digest.update(replacement)
    copy_exact(src, dst, length - offset - SIZE, digest)
    require(not src.read(1), 'Source grew during copy')
    return digest.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('iso', type=Path)
    parser.add_argument('--create', action='store_true', help='Write a new sibling .morph-2023.iso; default checks only')
    args = parser.parse_args()
    require(os.name == 'nt', 'Requires Windows')
    source = args.iso.absolute()
    require(source.suffix.lower() == '.iso', 'Expected a .iso file')
    regular(source)
    output = source.with_suffix('.morph-2023.iso')
    with source.open('rb') as src:
        before = os.fstat(src.fileno())
        offset, digest = locate(src)
        print(f'El Torito image: offset {offset}, SHA256 {digest}')
        if digest == NEW and not args.create:
            print('Recognized 2023 optical image. This does not verify the full ISO.')
            return
        require(digest == OLD, 'Only the known 2011-signed ARM64 optical image can be converted')
        boot = Path(os.environ['SystemRoot']) / 'Boot/DVD_EX/EFI/en-US/efisys_EX.bin'
        regular(boot)
        with boot.open('rb') as f:
            replacement = f.read(SIZE+1)
        require(hashlib.sha256(replacement).hexdigest() == NEW, 'Unrecognized 2023 boot image')
        require(not os.path.lexists(output), 'Output already exists; will not overwrite')
        require(shutil.disk_usage(source.parent).free >= before.st_size + RESERVE, 'Insufficient space including 8 GiB reserve')
        if not args.create:
            print('Compatible optical pair. Check only; no file written.')
            return
        with tempfile.TemporaryDirectory(prefix='morph-iso-', dir=source.parent) as tmp:
            stage = Path(tmp) / 'partial.iso'
            with stage.open('xb') as dest:
                expected = rebuild(src, dest, replacement, before.st_size)
                dest.flush()
                os.fsync(dest.fileno())
            after = os.fstat(src.fileno())
            require((before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns), 'Source changed')
            with stage.open('rb') as check:
                require(hashlib.file_digest(check, 'sha256').hexdigest() == expected and
                        locate(check) == (offset, NEW), 'Output verification failed')
            stage.rename(output)  # Windows rename fails if destination exists
        print('Created:', output.name, 'SHA256:', expected)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError) as exc:
        raise SystemExit(f'{exc}. Full Microsoft update instructions: {GUIDE}')
