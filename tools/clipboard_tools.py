"""Optional guest-helper delivery: one pinned ARM64 binary on a non-bootable FAT16 volume."""
from contextlib import contextmanager
import hashlib
from pathlib import Path
import re
import stat
import struct

from launcher_smoke import local_path_key

SIZE = 8 << 20
NODE = 'morph-clip-media'


def make_image(program, pin):
    if not (re.fullmatch('[0-9a-f]{64}', pin) and 512 <= len(program) <= 512 * 1024
            and hashlib.sha256(program).hexdigest() == pin and program[:2] == b'MZ'):
        raise ValueError('Invalid or unpinned clipboard helper')
    pe = struct.unpack_from('<I', program, 60)[0]
    if (pe < 64 or program[pe:pe+6] != b'PE\0\0\x64\xaa'
            or program[pe+24:pe+26] != b'\x0b\x02' or program[pe+92:pe+94] != b'\x03\0'):
        raise ValueError('Expected an ARM64 console helper')
    # One file, two identical FATs, no autorun, EFI directory or other host data.
    data = bytearray(SIZE)
    data[:11] = b'\xeb\x3c\x90MORPH   '
    struct.pack_into('<HBHBHHBHHHII', data, 11, 512, 1, 1, 2, 512, 16384, 0xf8, 64, 32, 16, 0, 0)
    data[36:62] = b'\x80\0\x29CLP1MORPH TOOLS' + b'FAT16   '
    data[510:512] = b'\x55\xaa'
    last = 1 + (len(program) + 511) // 512
    for sector in (1, 65):
        start = sector * 512
        struct.pack_into('<HH', data, start, 0xfff8, 0xffff)
        for i in range(2, last + 1):
            struct.pack_into('<H', data, start + 2*i, i+1 if i < last else 0xffff)
    struct.pack_into('<11sB', data, 129*512, b'MORPH TOOLS', 0x08)
    # Give the single guest-facing file an action name. The host artifact
    # remains MORPHCLP.EXE and must still match the explicit pin.
    struct.pack_into('<11sB14xHI', data, 129*512 + 32, b'SHARE   EXE', 0x21, 2, len(program))
    data[161*512:161*512+len(program)] = program
    return data


def local_directory(path):
    if not path.is_absolute() or not re.fullmatch('[a-zA-Z]:', path.drive) or '..' in path.parts:
        raise ValueError('Clipboard tools require a local build directory')
    for parent in reversed([path, *path.parents]):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError('Unexpected clipboard tools directory')


@contextmanager
def media(a):
    pin = getattr(a, 'clipboard_helper_pin', None)
    if pin is None:
        yield
        return
    # Reuse the existing no-reparse, no-delete, no-write Windows file lease.
    from engine_upgrade import locked_file
    folder = Path(a.qemu).parent.parent/'guest-tools'
    local_directory(folder)
    local_directory(a.capture_dir)
    exe = folder/'MORPHCLP.EXE'
    with locked_file(exe) as (_, sizes, _, _):
        if not 512 <= sizes.size <= 512 * 1024:
            raise ValueError('Unexpected clipboard helper size')
        image = make_image(exe.read_bytes(), pin)
    path = a.capture_dir/'clipboard-tools.img'
    with path.open('xb') as file:
        file.write(image)
    with locked_file(path) as (_, sizes, _, _):
        if sizes.size != SIZE or path.read_bytes() != image:
            raise ValueError('Clipboard media changed')
        del image
        yield


def attach(execute, directory):
    """Called after disk/CPU/TPM checks. Never accept a caller-provided image."""
    path = directory/'clipboard-tools.img'
    execute('blockdev-add', {'node-name': NODE, 'driver': 'raw', 'read-only': True,
                             'file': {'driver': 'file', 'read-only': True, 'filename': str(path)}}, timeout=2)
    nodes = execute('query-named-block-nodes', {'flat': True}, timeout=2)
    if not isinstance(nodes, list) or not all(isinstance(n, dict) for n in nodes):
        raise RuntimeError('Unexpected clipboard block inventory')
    items = [n for n in nodes if n.get('node-name') == NODE]
    if len(items) != 1:
        raise RuntimeError('Missing clipboard helper volume')
    node = items[0]
    if (node.get('drv') != 'raw' or node.get('ro') is not True or node.get('backing_file_depth') != 0
            or type(node.get('backing_file_depth')) is not int or not isinstance(node.get('image'), dict)
            or node.get('backing_file') or node['image'].get('virtual-size') != SIZE
            or local_path_key(node.get('file', '')) != local_path_key(path)):
        raise RuntimeError('Unexpected clipboard helper volume')
    execute('device_add', {'driver': 'usb-storage', 'drive': NODE, 'removable': True,
                           'id': 'morph-clip-tools'}, timeout=2)
    if execute('qom-get', {'path': '/machine/peripheral/morph-clip-tools',
                           'property': 'attached'}, timeout=1) is not True:
        raise RuntimeError('Clipboard tools did not attach')
