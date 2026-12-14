"""Exercise a 64 GiB QCOW2 address space inside a disposable 32–48 MiB raw extent.

No guest execution, user-supplied image, backing file, host mount or physical disk.
Only the pinned native Windows ARM64 QEMU lab package is accepted.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import struct
import shutil
import subprocess
import tempfile
import threading

MIB = 1024 ** 2
VIRTUAL = 64 * 1024 * MIB
CAP = 32 * MIB
GROWN = 48 * MIB
RESERVE = 8 * 1024 * MIB
MANIFEST = '93870d3ca198157636f23438a27ffd59d5e4794f6e0bb7d97794a58f37c6e0c5'


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def verify_package(package):
    manifest = (package / 'SHA256SUMS').read_bytes()
    require(hashlib.sha256(manifest).hexdigest() == MANIFEST, 'Unrecognized package manifest')
    entries = {name.removeprefix('*'): digest for digest, name in
               (line.split() for line in manifest.decode('ascii').splitlines())}
    binaries = {p.name for p in package.iterdir() if p.suffix.lower() in ('.dll', '.exe')}
    require(binaries == set(entries) and {'qemu-img.exe', 'qemu-io.exe'} <= binaries,
            'Unexpected executable or DLL inventory')
    for name, digest in entries.items():
        with (package / name).open('rb') as source:
            require(hashlib.file_digest(source, 'sha256').hexdigest() == digest, 'Package hash mismatch')


def options(path, limit):
    # A raw subrange is the hard ceiling, not a periodic free-space check.
    require(limit in (CAP, GROWN), 'Invalid lab limit')
    return (f'driver=qcow2,file.driver=raw,file.offset=0,file.size={limit},'
            'file.discard=ignore,file.file.driver=file,file.file.filename=' +
            path.as_posix().replace(',', ',,'))


def check_header(header):
    # Only our newly created QCOW2 v3 image, never an arbitrary import.
    require(len(header) == 104, 'Incomplete QCOW2 header')
    magic, version, backing, length, bits, capacity, crypt = struct.unpack_from('>4sIQIIQI', header)
    require((magic, version, backing, length, bits, capacity, crypt) ==
            (b'QFI\xfb', 3, 0, 0, 16, VIRTUAL, 0), 'Unexpected QCOW2 header')
    require(header[60:80] == bytes(20), 'Snapshots or incompatible QCOW2 features')


def extent_info(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and
            not getattr(info, 'st_file_attributes', 0) & (stat.FILE_ATTRIBUTE_REPARSE_POINT |
                stat.FILE_ATTRIBUTE_COMPRESSED | stat.FILE_ATTRIBUTE_SPARSE_FILE |
                stat.FILE_ATTRIBUTE_ENCRYPTED), 'Unsafe extent')
    return info


def extend(path, target):
    # The only writer during capacity changes. Never truncate, never grow online.
    require(target in (CAP, GROWN), 'Unsupported extent')
    info = extent_info(path)
    require((target == CAP and 0 < info.st_size < CAP) or
            (target == GROWN and info.st_size == CAP), 'Unexpected initial extent size')
    with path.open('r+b') as dest:
        check_header(dest.read(104))
        require(dest.seek(0, 2) == info.st_size, 'Extent changed')
        left = target - info.st_size
        while left:
            require(shutil.disk_usage(path.parent).free >= RESERVE + left, 'Insufficient free space')
            n = min(left, MIB)
            require(dest.write(bytes(n)) == n, 'Short extent write')
            left -= n
        dest.flush()
        os.fsync(dest.fileno())
    require(extent_info(path).st_size == target, 'Incomplete extent')


def paused_inventory(package, path, limit):
    """Check a stopped, firmware-free QEMU machine, not a Windows boot."""
    from firmware_probe import available_mib
    require(available_mib() >= 2048 and shutil.disk_usage(path.parent).free >= RESERVE,
            'Insufficient resources for paused inventory')
    require(extent_info(path).st_size == limit, 'Incorrect extent before attach')
    nodes = [
        {'node-name': 'arena', 'driver': 'file', 'filename': str(path), 'discard': 'ignore'},
        {'node-name': 'ceiling', 'driver': 'raw', 'file': 'arena', 'offset': 0, 'size': limit,
         'discard': 'ignore'},
        {'node-name': 'private-disk', 'driver': 'qcow2', 'file': 'ceiling', 'backing': None,
         'discard': 'ignore', 'detect-zeroes': 'off'},
    ]
    command = [str(package / 'qemu-system-aarch64.exe'), '-no-user-config', '-nodefaults',
               '-machine', 'virt,gic-version=3', '-cpu', 'cortex-a57', '-accel', 'tcg',
               '-S', '-no-reboot', '-m', '128M', '-nic', 'none', '-display', 'none',
               '-serial', 'none', '-monitor', 'none', '-qmp', 'stdio']
    for node in nodes:
        command.extend(['-blockdev', json.dumps(node, separators=(',', ':'))])
    command.extend(['-device', 'nvme,id=morph-nvme,drive=private-disk,serial=MORPH-LAB'])
    requests = ('qmp_capabilities', 'query-status', 'query-named-block-nodes', 'query-block', 'quit')
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith('MORPH_EXPERIMENTAL_')}
    # Keep stdin open until quit. Closing it after a pipelined batch can make
    # the Windows stdio monitor disconnect before all replies are available.
    with subprocess.Popen(command, cwd=path.parent, env=env, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as proc:
        deadline = threading.Timer(15, proc.kill)
        deadline.start()
        replies = {}
        try:
            require('QMP' in json.loads(proc.stdout.readline()), 'Missing QMP greeting')
            for key in requests:
                proc.stdin.write(json.dumps({'execute': key, 'id': key}).encode() + b'\n')
                proc.stdin.flush()
                while True:
                    reply = json.loads(proc.stdout.readline())
                    if 'event' not in reply:
                        require(reply.get('id') == key and 'return' in reply, 'Failed QMP request: ' + key)
                        replies[key] = reply['return']
                        break
            require(proc.wait(timeout=5) == 0, 'QEMU exit failure')
        finally:
            if proc.poll() is None:
                proc.kill()
            deadline.cancel()
            deadline.join()
    require(not replies['query-status']['running'] and replies['query-status']['status'] == 'prelaunch',
            'Unexpected guest execution')
    verify_graph(replies['query-named-block-nodes'], replies['query-block'], limit)
    print(f'PASS: paused NVMe inventory, 64 GiB virtual / {limit // MIB} MiB extent')


def verify_graph(nodes, devices, limit):
    expected = {'arena': ('file', limit), 'ceiling': ('raw', limit),
                'private-disk': ('qcow2', VIRTUAL)}
    require(len(nodes) == 3 and {n['node-name'] for n in nodes} == set(expected),
            'Unexpected block graph nodes')
    for node in nodes:
        require(not node['ro'] and node.get('backing_file_depth') == 0 and 'backing_file' not in node and
                (node['drv'], node['image']['virtual-size']) == expected[node['node-name']],
                'Incorrect block graph limits')
    require(len(devices) == 1 and devices[0]['inserted']['node-name'] == 'private-disk' and
            'morph-nvme' in devices[0]['qdev'].split('/'), 'Unexpected NVMe attachment')


def exercise(package, directory, inventory=False):
    path = directory / 'arena.qcow2'
    limit = CAP
    opts = options(path, limit)

    def run(tool, *args, full=False):
        from firmware_probe import available_mib
        require(available_mib() >= 1536, 'Insufficient available RAM for storage probe')
        require(shutil.disk_usage(directory).free >= RESERVE, 'Host reserve reached')
        proc = subprocess.run([str(package / (tool + '.exe')), *args], cwd=directory,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=25,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        message = (proc.stdout + proc.stderr).strip()
        if full:
            require(proc.returncode != 0 and 'no space left on device' in message.lower(),
                    'Expected ENOSPC, got: ' + message[:400])
        else:
            require(proc.returncode == 0, f'{tool} exit {proc.returncode}: ' + message[:400])
        return proc.stdout

    def check():
        info = json.loads(run('qemu-img', 'info', '--image-opts', '--output=json', opts))
        require(info['format'] == 'qcow2' and info['virtual-size'] == VIRTUAL and
                info['actual-size'] == limit and 'backing-filename' not in info and
                info['children'][0]['info']['format'] == 'raw' and
                info['children'][0]['info']['virtual-size'] == limit, 'Unexpected block graph')
        run('qemu-img', 'check', '--image-opts', opts)
        require(extent_info(path).st_size == limit and set(directory.iterdir()) == {path},
                'Image escaped its allocation')

    def io(cmd, full=False):
        # Open a new process for each readback so a cache cannot stand in for persistence.
        out = run('qemu-io', '--image-opts', '-c', cmd, opts, full=full)
        require(extent_info(path).st_size == limit, 'Unexpected host file growth')
        if not full:
            require('pattern verification failed' not in out.lower() and 'bytes at offset' in out,
                    'No verified I/O completion: ' + out[:200])

    require(not any(directory.iterdir()), 'Expected an empty test directory')
    # qemu-img marks its Windows output sparse. Copy just the small initial
    # metadata into a new regular file; never rely on sparse padding for a cap.
    seed = directory / 'seed.qcow2'
    run('qemu-img', 'create', '-f', 'qcow2', '-o', 'cluster_size=65536', str(seed), str(VIRTUAL))
    require(104 <= seed.stat().st_size <= MIB, 'Unexpected seed size')
    with seed.open('rb') as source, path.open('xb') as dest:
        shutil.copyfileobj(source, dest)
    seed.unlink()
    extend(path, limit)
    check()
    if inventory:
        paused_inventory(package, path, limit)
    edges = [(0, 90), (VIRTUAL // 2, 60), (VIRTUAL - 4096, 165)]
    for offset, value in edges:
        io(f'write -f -P {value} {offset} 4096')
    io('write -f -P 37 1M 8M')
    check()
    io('write -f -P 126 9M 28M', full=True)
    check()
    for offset, value in edges:
        io(f'read -P {value} {offset} 4096')
    io('read -P 37 1M 8M')
    io('read -P 0 48G 4096')
    io('write -f -P 17 0 4096')
    io('read -P 17 0 4096')
    check()
    print('PASS: 64 GiB virtual, 32 MiB extent, ENOSPC, reopen, edge patterns and in-place overwrite')
    # No VM or utility holds the image. Reopen with a new explicit ceiling and
    # retry the entire failed range; failed multi-cluster writes need not be atomic.
    extend(path, GROWN)
    limit = GROWN
    opts = options(path, limit)
    check()
    if inventory:
        paused_inventory(package, path, limit)
    io('write -f -P 126 9M 28M')
    io('read -P 126 9M 28M')
    io('read -P 17 0 4096')
    io('read -P 37 1M 8M')
    for offset, value in edges[1:]:
        io(f'read -P {value} {offset} 4096')
    check()
    io('write -f -P 101 128M 16M', full=True)
    check()
    io('read -P 126 9M 28M')
    print('PASS: offline growth to 48 MiB, retry, preserved data and second ENOSPC')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('package', type=Path)
    parser.add_argument('--paused-inventory', action='store_true',
                        help='Also inspect an isolated stopped QEMU machine via QMP, no guest execution')
    args = parser.parse_args()
    package = args.package.resolve(strict=True)
    verify_package(package)
    with tempfile.TemporaryDirectory(prefix='morph-arena-') as tmp:
        require(shutil.disk_usage(tmp).free >= RESERVE + 2 * GROWN, 'Insufficient free space')
        directory = Path(tmp) / 'test, arena'
        directory.mkdir()
        exercise(package, directory, args.paused_inventory)


if __name__ == '__main__':
    main()
