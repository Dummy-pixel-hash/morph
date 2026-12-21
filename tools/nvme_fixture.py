"""Read-only checks for MORPH's fixed lab layout, never mount or parse arbitrary FAT volumes."""
import os
import pathlib
import re
import stat
import struct
import subprocess

MIB = 1024 * 1024
SIZE = 256 * MIB
DYNAMIC_SIZE = 64 * 1024 * MIB
ROOT = MIB + 513 * 512
DATA = ROOT + 32 * 512
MARKER = b'MORPH NVME PRIVATE WRITE TEST 01\r\n'


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def inspect_disk(source, written, dynamic=False):
    def read(offset, length):
        source.seek(offset)
        data = source.read(length)
        require(len(data) == length, 'Truncated lab disk')
        return data

    reserved = 88 if dynamic else 1
    root = MIB + (reserved + 512) * 512
    data = root + 32 * 512
    require(source.seek(0, 2) == (DYNAMIC_SIZE if dynamic else SIZE) and read(440, 4) == b'MRPH' and
            read(450, 1) == b'\x0e' and read(454, 8) == struct.pack('<II', 2048, 255 * 2048)
            and read(510, 2) == b'\x55\xaa', 'Unexpected lab partition')
    boot = read(MIB, 512)
    require(boot[3:11] == b'MORPH   ' and boot[39:43] == b'LAB1' and
            boot[11:24] == struct.pack('<HBHBHHBH', 512, 8, reserved, 2, 512, 0, 0xf8, 256) and
            boot[510:] == b'\x55\xaa', 'Unexpected lab volume')
    entries = read(root, 32 * 512)
    files = {}
    for pos in range(0, len(entries), 32):
        entry = entries[pos:pos+32]
        if not entry[0]:
            break
        name = entry[:11]
        if entry[0] == 0xe5 or name not in (b'MORPH   ID ', b'PROOF   TXT'):
            continue
        cluster, size = struct.unpack_from('<HI', entry, 26)
        require(name not in files and not entry[11] & 0x18 and entry[20:22] == b'\0\0'
                and size == len(MARKER) and 2 <= cluster < 2 + (SIZE - data) // 4096,
                'Invalid or duplicate marker file')
        for fat in (MIB + reserved * 512, MIB + (reserved + 256) * 512):
            require(int.from_bytes(read(fat + cluster * 2, 2), 'little') >= 0xfff8,
                    'Expected one allocated cluster in both FATs')
        require(read(data + (cluster - 2) * 4096, size) == MARKER, 'Invalid marker bytes')
        files[name] = cluster
    require(files.get(b'MORPH   ID ') == 2 and (b'PROOF   TXT' in files) == written
            and files.get(b'PROOF   TXT') != 2, 'Unexpected NVMe proof state')


def prepare(args):
    require(args.dual_gate and args.private_disk and args.verify_lock and args.trace_io and
            args.experimental_vars_template and args.nvme_proof in ('create', 'read'),
            'NVMe proof needs pinned dual boot, private disk, paired flash, lock and trace')
    root = pathlib.Path(os.environ['LOCALAPPDATA']) / 'MORPH' / 'vms'
    require(args.vm.parent == root and re.fullmatch(r'nvme-lab-[a-z0-9-]{1,35}', args.vm.name),
            'Expected managed nvme-lab- directory')
    dynamic = getattr(args, 'dynamic_disk', False)
    require(dynamic == args.vm.name.startswith(('nvme-lab-tpm-dyn-', 'nvme-lab-dyn-')),
            'Disk mode and lab name mismatch')
    if args.nvme_proof == 'create':
        extra = ['--dynamic'] if dynamic else []
        subprocess.run([str(args.morph), 'disk-fixture', args.vm.name, *extra], check=True, timeout=60,
                       stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    return check_fixture(args.vm, args.nvme_proof == 'read', dynamic)


def check_fixture(vm, written, dynamic=False):
    path = vm / 'disk.raw'
    for item in (vm, path):
        require(not item.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT,
                'Refusing redirected fixture')
    info = path.stat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and
            bool(info.st_file_attributes & stat.FILE_ATTRIBUTE_SPARSE_FILE) == dynamic and
            info.st_size == (DYNAMIC_SIZE if dynamic else SIZE),
            'Invalid fixture file')
    with path.open('rb') as source:
        inspect_disk(source, written, dynamic)
    return info.st_dev, info.st_ino
