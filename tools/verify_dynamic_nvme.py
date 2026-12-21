"""Exercise a new MORPH sparse disk through the ARM virt NVMe controller.

Windows lab only. No ISO, firmware, network, running vCPUs or existing VM.
Use the trusted local launcher and pinned dual-gate package. qtest commands
are restricted to the fixed virtual PCI slot and private test RAM below.
"""
import argparse
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import os
import re
import struct
import subprocess
import threading
import time
import uuid

from bounded_disk_lab import verify_package
from launcher_smoke import SYSTEM_RESERVE, check_dynamic_disk
from nvme_fixture import DYNAMIC_SIZE, require
from verify_qemu_tpm import arm64, preflight

# QEMU virt, highmem=off, slot 1 function 0. Queue pairs have 16 entries.
PCI = 0x3f000000 + (1 << 15)
BAR = 0x10000000
ADMIN = 0x40200000
IO = ADMIN + 0x2000
BUFFER = IO + 0x2000
SECTORS = DYNAMIC_SIZE // 512
PATTERNS = [(0, 0x5a), (SECTORS // 2, 0x3c), (SECTORS - 8, 0xa5)]


class Controller:
    def __init__(self, proc):
        self.proc = proc
        self.next_slot = [0, 0]
        require(self.readl(PCI + 8) >> 8 == 0x010802, 'Expected a virtual NVMe controller')
        self.writel(PCI + 0x10, BAR)
        self.writel(PCI + 0x14, 0)
        self.call(f'writew {PCI + 4} 6')  # memory and bus master
        require(self.readl(BAR + 4) & 15 == 0, 'Unexpected doorbell stride')
        self.writel(BAR + 0x24, 0x000f000f)
        self.call(f'writeq {BAR + 0x28} {ADMIN}')
        self.call(f'writeq {BAR + 0x30} {ADMIN + 4096}')
        self.writel(BAR + 0x14, 0x00460001)  # 64-byte commands and 16-byte completions
        require(self.readl(BAR + 0x1c) & 3 == 1, 'Controller not ready')
        self.submit(0, 6, BUFFER, 0, 0, 0)  # Identify Namespace 1
        require(int(self.call(f'readq {BUFFER}'), 0) == SECTORS and
                int(self.call(f'readb {BUFFER + 26}'), 0) & 15 == 0 and
                int(self.call(f'readb {BUFFER + 130}'), 0) == 9, 'Wrong namespace size or LBA format')
        self.submit(0, 5, IO + 4096, 0x000f0001, 1, 0)  # Create CQ 1
        self.submit(0, 1, IO, 0x000f0001, 0x10001, 0)  # Create SQ 1

    def call(self, text):
        self.proc.stdin.write(text.encode('ascii') + b'\n')
        self.proc.stdin.flush()
        row = self.proc.stdout.readline(16384).split()
        require(row[:1] == [b'OK'] and len(row) in (1, 2), 'Bad qtest response')
        return row[1] if len(row) == 2 else None

    def readl(self, address):
        return int(self.call(f'readl {address}'), 0)

    def writel(self, address, number):
        self.call(f'writel {address} {number}')

    def submit(self, queue, opcode, prp, cdw10, cdw11, cdw12, expected=0):
        slot = self.next_slot[queue]
        require(slot < 15, 'Probe exceeded its fixed queue budget')
        self.next_slot[queue] += 1
        base = (ADMIN, IO)[queue]
        nsid = int(queue == 1 or opcode == 6)
        entry = struct.pack('<BBHI16xQ8xIII12x', opcode, 0, slot + 1, nsid, prp, cdw10, cdw11, cdw12)
        self.call(f'write {base + slot * 64} 64 0x{entry.hex()}')
        bell = BAR + 0x1000 + queue * 8
        self.writel(bell, slot + 1)
        deadline = time.monotonic() + 4
        while True:
            word = self.readl(base + 4096 + slot * 16 + 12)
            if word & 0x10000:  # phase 1, no wraps
                break
            require(time.monotonic() < deadline, 'NVMe request timed out')
            time.sleep(0.002)
        self.writel(bell + 4, slot + 1)
        require(word & 0xffff == slot + 1 and word >> 17 == expected,
                f'Unexpected NVMe completion: queue {queue}, command {slot + 1}, status {word >> 17:#x}')

    def transfer(self, lba, pattern, *, write=False, rejected=False, space_fault=False):
        self.call(f'memset {BUFFER} 4096 {pattern if write else pattern ^ 255}')
        # LBA Range | Do Not Retry, not a transport failure or host ENOSPC.
        status = 0x4080 if rejected else (0x280 if space_fault else 0)
        self.submit(1, 1 if write else 2, BUFFER, lba, 0, 7, status)
        if not write:
            require(self.call(f'read {BUFFER} 4096') == b'0x' + f'{pattern:02x}'.encode() * 4096,
                    'Wrong NVMe data')


@contextmanager
def paused(qemu, directory, *, reserve=None, inventory=False):
    import _winapi
    preflight()
    # Lock out other cooperating MORPH processes during direct qtest I/O.
    lock = _winapi.CreateFile(str(directory / '.morph.lock'), 0xc0000000, 0, 0, 3, 0x00200000, 0)
    try:
        file = 'file=disk.raw' if reserve is None else (
            f'file.driver=file,file.morph-reserve={reserve},file.filename=' +
            str(directory / 'disk.raw').replace(',', ',,'))
        args = [qemu, '-S', '-no-user-config', '-nodefaults', '-accel', 'tcg',
                '-machine', 'virt,gic-version=3,highmem=off', '-m', '128M', '-cpu', 'max',
                '-nic', 'none', '-display', 'none', '-serial', 'none', '-monitor', 'none',
                '-drive', f'if=none,id=private-disk,format=raw,offset=0,size={DYNAMIC_SIZE},discard=ignore,detect-zeroes=off,{file}',
                '-device', 'nvme,id=morph-nvme,drive=private-disk,serial=MORPH-LAB,addr=01.0']
        args += ['-qmp', 'stdio'] if inventory else ['-qtest', 'stdio', '-qtest-log', 'none']
        with subprocess.Popen(args, cwd=directory, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              creationflags=subprocess.CREATE_NO_WINDOW) as proc:
            timer = threading.Timer(20, proc.kill)
            timer.start()
            try:
                if inventory:
                    yield proc
                    require(proc.wait(timeout=5) == 0, 'QMP quit failed')
                else:
                    yield Controller(proc)
                    require(proc.poll() is None, 'Unexpected qtest exit')
            finally:
                if proc.poll() is None:
                    proc.kill()  # qtest has no QMP quit, only this stopped child
                proc.wait(timeout=5)
                timer.cancel()
                timer.join()
    finally:
        _winapi.CloseHandle(lock)


def guarded_inventory(proc, directory, expected, *, rollover=False):
    def execute(name, **arguments):
        proc.stdin.write(json.dumps({'execute': name, 'arguments': arguments}).encode() + b'\n')
        proc.stdin.flush()
        while True:
            message = json.loads(proc.stdout.readline())
            if 'event' not in message:
                return message['return']
    require('QMP' in json.loads(proc.stdout.readline()), 'Missing QMP greeting')
    execute('qmp_capabilities')
    require(not execute('query-status')['running'], 'Guest should remain paused')
    blocks = [b for b in execute('query-block') if 'inserted' in b]
    require(len(blocks) == 1 and blocks[0]['device'] == 'private-disk', 'Wrong device')
    image = blocks[0]['inserted']
    check_dynamic_disk(image, directory / 'disk.raw', guarded=True)
    require(image['image']['actual-size'] == expected, 'Inconsistent allocation')
    if rollover:
        # Fixed workload against this probe's own empty region. Cross a real
        # 1 GiB grant in a single process, then verify both sides after reopen.
        for i in range(65):
            execute('x-qemu-io', device='private-disk', command=f'write -q -P 109 {1024 + i*16}M 16M')
        execute('x-qemu-io', device='private-disk', command='flush')
        image = next(b['inserted'] for b in execute('query-block') if b['device'] == 'private-disk')
        require(image['image']['actual-size'] == expected + 1040 * 1024**2, 'Window rollover failed')
    execute('quit')


def verify_guard_package(package, pin):
    manifest = (package / 'SHA256SUMS').read_bytes()
    require(hashlib.sha256(manifest).hexdigest() == pin, 'Unrecognized QEMU package')
    entries = {}
    for line in manifest.decode('ascii').splitlines():
        digest, name = line.split()
        name = name.removeprefix('*')
        require(re.fullmatch(r'[a-zA-Z0-9_.-]+\.(dll|exe)', name) and name not in entries,
                'Invalid QEMU package entry')
        entries[name] = digest
    files = {p.name for p in package.iterdir() if p.suffix.lower() in ('.exe', '.dll')}
    require(files == set(entries) and 'qemu-system-aarch64.exe' in files, 'Unexpected package inventory')
    for name, digest in entries.items():
        with (package / name).open('rb') as src:
            require(hashlib.file_digest(src, 'sha256').hexdigest() == digest, 'Unverified executable')


def exercise(morph, package, pin=None, rollover=False):
    require(not rollover or pin, 'Rollover requires the guarded package')
    preflight()
    arm64(morph)
    if pin:
        verify_guard_package(package, pin)
    else:
        verify_package(package)
    qemu = package / 'qemu-system-aarch64.exe'
    arm64(qemu)
    reserve = SYSTEM_RESERVE if pin else None
    name = ('win11-lab-' if pin else 'dynamic-test-') + uuid.uuid4().hex
    directory = Path(os.environ['LOCALAPPDATA']) / 'MORPH' / 'vms' / name

    def cli(*args):
        return subprocess.run([morph, *args], check=True, timeout=12, text=True, stdout=subprocess.PIPE,
                              stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW).stdout

    def allocated():
        line = cli('disk-info', name)
        match = re.fullmatch(r'Dynamic NVMe: (\d+) logical bytes, (\d+) allocated bytes, (\d+) bytes remaining growth\s*', line)
        require(match and int(match[1]) == DYNAMIC_SIZE and int(match[2]) + int(match[3]) == DYNAMIC_SIZE,
                'Unexpected disk inventory')
        return int(match[2])

    cli('disk-create', name, '--dynamic')  # requires an absent directory
    require(allocated() == 0, 'Expected an empty sparse image')
    if pin:
        with paused(qemu, directory, reserve=reserve, inventory=True) as proc:
            guarded_inventory(proc, directory, 0)
    with paused(qemu, directory, reserve=reserve) as controller:
        for lba, value in PATTERNS:
            controller.transfer(lba, value, write=True)
        controller.transfer(SECTORS - 4, 0x81, write=True, rejected=True)
        controller.transfer(SECTORS, 0x81, write=True, rejected=True)
        controller.submit(1, 0, 0, 0, 0, 0)  # NVMe Flush
    used = allocated()
    require(3 * 4096 <= used <= 3 * 1024**2, 'Unexpected sparse growth')
    if pin:
        # A higher synthetic floor forces denial without filling the host.
        with paused(qemu, directory, reserve=1 << 60) as controller:
            controller.transfer(SECTORS // 4, 0x81, write=True, space_fault=True)
            controller.transfer(0, 0x81, write=True, space_fault=True)
        require(allocated() == used, 'Denied writes changed allocation')
        with paused(qemu, directory, reserve=reserve, inventory=True) as proc:
            guarded_inventory(proc, directory, used, rollover=rollover)
        if rollover:
            used += 1040 * 1024**2
        print('PASS: guarded QMP inventory and simulated low-space NVMe Write Fault without host exhaustion')
    with paused(qemu, directory, reserve=reserve) as controller:
        for lba, value in PATTERNS:
            controller.transfer(lba, value)
        controller.transfer(SECTORS // 4, 0)
        if rollover:
            for offset in (1024, 2047, 2048, 2063):
                controller.transfer(offset * 2048, 109)
            print('PASS: verified data across a 1 GiB growth window after reopening')
    require(allocated() == used, 'Unexpected allocation on read')
    for file in ('disk.raw', 'dynamic.identity', '.morph.lock'):
        (directory / file).unlink()
    directory.rmdir()
    print(f'PASS: 64 GiB NVMe, {used} bytes allocated; out-of-range requests rejected; flush, reopen and holes verified')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('morph', type=Path)
    parser.add_argument('package', type=Path)
    parser.add_argument('--guard-manifest', help='Independent SHA256 of a trusted guarded Windows QEMU build')
    parser.add_argument('--rollover', action='store_true', help='Write an additional 1040 MiB on the disposable test disk')
    args = parser.parse_args()
    exercise(args.morph.resolve(strict=True), args.package.resolve(strict=True), args.guard_manifest, args.rollover)
