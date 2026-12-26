"""Bounded Windows ARM64 QEMU/TPM lab. Trusted local builds only.

As a standalone test, use no firmware, media, network or guest execution.
Test QMP inventory separately from the TIS FIFO (qtest stdio). The WinPE
launcher imports boot_pipes for separate, persistent guest experiments.
"""
from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from clock_admission import ClockAttemptLimit
from firmware_probe import available_mib
from verify_tpm_state import nv_commands
from verify_tpm_worker import MAX_PACKET, SELECTION, command, pcr, require, response, u32


def arm64(path):
    with path.open('rb') as source:
        require(source.read(2) == b'MZ', 'Not a PE executable')
        source.seek(60)
        source.seek(struct.unpack('<I', source.read(4))[0])
        require(source.read(6) == b'PE\0\0\x64\xaa', 'Expected native ARM64 executable')


def worker_digest(exe):
    """Fingerprint the worker and all adjacent executable dependencies."""
    require(exe.name == 'morph-tpm-lab.exe', 'Unexpected worker name')
    digest = hashlib.sha256()
    for file in sorted(exe.parent.iterdir(), key=lambda p: p.name.lower()):
        if file.suffix.lower() not in ('.exe', '.dll'):
            continue
        info = file.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and
                not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
                'Unexpected worker package entry')
        with file.open('rb') as source:
            digest.update(file.name.lower().encode('ascii') + b'\0' + hashlib.file_digest(source, 'sha256').digest())
    return digest.hexdigest()


def preflight():
    require(os.name == 'nt' and sys.version_info >= (3, 13), 'Use native Windows Python 3.13+')
    busy = subprocess.check_output(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
        '$ErrorActionPreference="Stop"; Get-Process | Where-Object { $_.ProcessName -match "^(qemu|morph)" } | Select-Object -ExpandProperty Id'],
        timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
    require(not busy.strip(), 'Another QEMU or MORPH process is active')
    require(available_mib() >= 1536, 'Insufficient free host RAM')


@contextmanager
def relay_pipes(worker, root, key, fresh, *, session=None, system_window=None):
    from tpm_relay_lab import worker_budget
    worker_budget(boot=session is not None, restore=not fresh,
                  root_name=root.name, system_window=system_window)
    import _winapi
    import msvcrt
    with ExitStack() as ends:
        def pipe():
            read, write = _winapi.CreatePipe(None, 8192)
            ends.callback(_winapi.CloseHandle, read)
            ends.callback(_winapi.CloseHandle, write)
            return read, write
        source, request = pipe()
        reply, dest = pipe()
        mode = '--fresh-lab' if fresh else '--restore-lab'
        if session:
            mode = '--boot-lab' if fresh else '--restore-boot-lab'
        args = [sys.executable, '-B', Path(__file__).with_name('tpm_relay_lab.py').resolve(),
                mode, worker, root, key.hex]
        if session:
            args.append(session.hex)
        if system_window is not None:
            args.append(str(system_window))
        with ExitStack() as files:
            # Popen duplicates only the supervisor's two stdio endpoints.
            def stream(handle, mode):
                proc = _winapi.GetCurrentProcess()
                copy = _winapi.DuplicateHandle(proc, handle, proc, 0, False, _winapi.DUPLICATE_SAME_ACCESS)
                fd = msvcrt.open_osfhandle(copy, os.O_BINARY | mode)
                files.callback(os.close, fd)
                return fd
            relay = subprocess.Popen(args, cwd=root, stdin=stream(source, os.O_RDONLY),
                                     stdout=stream(dest, os.O_WRONLY), stderr=subprocess.DEVNULL,
                                     creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            if session:
                # The worker validates the decrypted checkpoint and refuses
                # manufacture on restore. Do not launch until it confirms mode.
                deadline = time.monotonic() + 15
                while not _winapi.PeekNamedPipe(reply, 0)[0]:
                    require(relay.poll() is None and time.monotonic() < deadline,
                            'TPM startup or checkpoint recovery failed')
                    time.sleep(0.02)
                require(_winapi.ReadFile(reply, 1) == (b'F' if fresh else b'R', 0),
                        'Wrong TPM startup mode')
            for handle in (request, reply):
                os.set_handle_inheritable(handle, True)
            startup = subprocess.STARTUPINFO(lpAttributeList={'handle_list': [request, reply]})
            yield (request, reply), startup, ends
            ends.close()
            require(relay.wait(timeout=6) == 0, 'TPM supervisor failed')
        finally:
            ends.close()
            if relay.poll() is None:
                relay.kill()
            relay.wait(timeout=5)


def fixture_key(identity, worker_digest, manifest, dynamic=False):
    # Rust verifies the whole record and the live file IDs under the VM lock.
    from nvme_fixture import SIZE, DYNAMIC_SIZE
    size = DYNAMIC_SIZE if dynamic else SIZE
    match = re.fullmatch(r'MORPH-TPM-1\nid=([0-9a-f]{32})\nworker=([0-9a-f]{64})\n'
                         r'manifest=([0-9a-f]{64})\ndisk=[0-9a-f]{8}:[0-9a-f]{16}:' + str(size) + '\n'
                         r'flash=[0-9a-f]{8}:[0-9a-f]{16}:67108864\n', identity)
    require(match and match[2] == worker_digest and match[3] == manifest,
            'Invalid combined fixture identity or package pins')
    key = uuid.UUID(match[1])
    require(key.version == 4, 'Unexpected TPM UUID')
    return key


def validate_profile(args):
    from enroll_lab_keys import CODE, ENROLLED
    system = getattr(args, 'system_disk', None)
    window = getattr(args, 'system_window', None)
    if window is not None:
        from tpm_relay_lab import worker_budget
        worker_budget(boot=True, restore=system == 'restore', root_name=args.vm.name,
                      system_window=window)
    query = args.boot_security in ('tpm-acpi', 'tpm-driver', 'secureboot') and not args.nvme_proof
    proof = (args.nvme_proof in ('create', 'read') or
             (args.nvme_proof == 'retry' and getattr(args, 'dynamic_disk', False))) and not args.boot_security
    require(args.dual_gate and not args.diskpart and
            args.experimental_hashes and re.fullmatch('[0-9a-f]{64}', args.experimental_hashes[0]) and
            args.experimental_hashes[1] == CODE and
            args.experimental_vars_template and args.experimental_vars_template[1] == ENROLLED and
            args.boot_seconds and 60 <= args.boot_seconds <= 240, 'Expected pinned TPM lab boot')
    if system:
        require(system in ('create', 'restore') and args.dynamic_disk and args.private_disk and
                args.verify_lock and args.trace_io and args.memory_mib == 4096 and
                not args.nvme_proof and (query or args.disk_inventory) and
                re.fullmatch(r'win11-lab-[a-z0-9-]{1,32}', args.vm.name),
                'System disk requires a separate win11-lab- VM, 4096 MiB, TPM, lock and I/O checks')
    elif args.private_disk:
        require((query or proof) and getattr(args, 'verify_lock', False) and args.trace_io and
                args.memory_mib == 4096 and re.fullmatch(r'nvme-lab-tpm-[a-z0-9-]{1,31}', args.vm.name),
                'Expected a 4096 MiB nvme-lab-tpm- fixture with lock and I/O checks')
        require(getattr(args, 'dynamic_disk', False) == args.vm.name.startswith('nvme-lab-tpm-dyn-'),
                'Dynamic disk requires a separate nvme-lab-tpm-dyn- fixture')
    else:
        require(query, 'Diskless TPM lab requires a security query')


@contextmanager
def boot_pipes(args):
    """Create new lab state or restore a bound fixture or system disk."""
    from tpm_state_lab import plain
    validate_profile(args)
    preflight()
    require(available_mib() >= args.memory_mib + 1024, 'Insufficient RAM for TPM lab')
    worker, digest = args.tpm_lab_worker
    worker = Path(worker).resolve(strict=True)
    require(worker_digest(worker) == digest, 'Worker package SHA256 mismatch')
    arm64(worker)
    parent = Path(os.environ['LOCALAPPDATA']) / 'MORPH' / 'vms'
    require(args.vm.parent == parent, 'Expected a managed VM path')
    for path in (parent, *parent.parents):
        plain(path, True)
    system = getattr(args, 'system_disk', None)
    fresh = system == 'create' or not args.private_disk or args.nvme_proof == 'create'
    fixture_id = None
    if system:
        # Never use the FAT marker, copy or dismount commands on a system disk.
        if fresh:
            subprocess.run([args.morph, 'disk-create', args.vm.name, '--dynamic'],
                           check=True, timeout=20, stdin=subprocess.DEVNULL,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        plain(args.vm, True)
        plain(args.vm / 'dynamic.identity', False)
    elif args.private_disk:
        import nvme_fixture
        if fresh:
            fixture_id = nvme_fixture.prepare(args)
        else:
            fixture_id = nvme_fixture.check_fixture(args.vm, args.nvme_proof != 'retry', args.dynamic_disk)
    else:
        require(re.fullmatch(r'tpm-lab-[A-Za-z0-9-]{1,40}', args.vm.name), 'Expected a new tpm-lab- VM')
        args.vm.mkdir(mode=0o700, exist_ok=False)
    if fresh:
        key = uuid.uuid4()
    else:
        identity = args.vm / 'tpm.identity'
        plain(identity, False)
        require(identity.stat().st_size <= 512, 'Oversized TPM identity')
        key = fixture_key(identity.read_bytes().decode('ascii'), digest, args.experimental_hashes[0], args.dynamic_disk)
    binding = []
    if args.private_disk:
        binding = ['--experimental-tpm-fixture', 'create' if fresh else 'restore', key.hex, digest]
    session = uuid.uuid4()
    summary = {}
    clock_error = None
    folder = args.vm / key.hex
    if system == 'restore':
        plain(folder, True)
        plain(folder / 'permanent.dpapi', False)
        checkpoint_before = hashlib.sha256((folder / 'permanent.dpapi').read_bytes()).digest()
    with relay_pipes(worker, args.vm, key, fresh, session=session,
                     system_window=getattr(args, 'system_window', None)) as pipes:
        try:
            yield pipes, summary, binding, fixture_id
        except ClockAttemptLimit as error:
            # Let the supervisor close normally and prove it saw no commands.
            # A failed relay, missing summary or changed checkpoint is fatal.
            require(system == 'restore' and not fresh, 'Unexpected clock rejection outside system restore')
            clock_error = error
    plain(folder / 'permanent.dpapi', False)
    summary.update(json.loads((folder / f'summary-{session.hex}.json').read_text()))
    require(b'MORPH TPM relay failed' not in (args.capture_dir / 'launcher-stderr.log').read_bytes(),
            'QEMU reported a TPM transport failure')
    if clock_error is not None:
        require(hashlib.sha256((folder / 'permanent.dpapi').read_bytes()).digest() == checkpoint_before,
                'TPM checkpoint changed during clock preflight')
        require(summary.get('restored') is True and summary.get('error_counts') == {}
                and all(type(summary.get(k)) is int and summary[k] == 0
                        for k in ('commands', 'startup', 'pcr_extend', 'errors')),
                'Clock rejection did not have a clean, unused TPM relay')
        raise clock_error
    require(summary['restored'] is (not fresh) and summary['startup'] == 1 and summary['pcr_extend'] > 0,
            'Unexpected TPM restore mode or missing startup/PCR extensions')


@contextmanager
def machine(exe, worker, root, key, fresh, inventory=False):
    preflight()
    args = [exe, '-machine', 'virt,gic-version=3,msi=gicv2m,acpi=on,highmem=off',
            '-S', '-accel', 'tcg', '-cpu', 'max', '-m', '128M', '-nodefaults', '-no-reboot',
            '-display', 'none', '-nic', 'none', '-serial', 'none', '-monitor', 'none']
    args += ['-qmp', 'stdio'] if inventory else ['-qtest', 'stdio', '-qtest-log', 'none']
    with relay_pipes(worker, root, key, fresh) as ((request, reply), startup, ends):
        args += ['-tpmdev', f'morph,id=lab,request={request},reply={reply}',
                 '-device', 'tpm-tis-device,tpmdev=lab,ppi=off']
        with subprocess.Popen(args, cwd=root, startupinfo=startup, close_fds=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              creationflags=subprocess.CREATE_NO_WINDOW) as proc:
            ends.close()
            timer = threading.Timer(25, proc.kill)
            timer.start()
            try:
                yield proc
                if inventory:
                    require(proc.wait(timeout=5) == 0, 'QMP quit failed')
                else:
                    require(proc.poll() is None, 'Unexpected qtest exit')
            finally:
                if proc.poll() is None:
                    proc.kill()  # qtest has no QMP quit; terminate only this paused child
                proc.wait(timeout=5)
                timer.cancel()
                timer.join()


def check_inventory(execute):
    require(execute('query-tpm-types') == ['morph'], 'Unexpected TPM backend inventory')
    require(execute('query-tpm') == [{'id': 'lab', 'model': 'tpm-tis', 'options': {'type': 'morph'}}],
            'Unexpected TPM attachment')


def inventory(proc):
    def execute(name):
        proc.stdin.write(json.dumps({'execute': name}).encode() + b'\n')
        proc.stdin.flush()
        while True:
            message = json.loads(proc.stdout.readline())
            if 'event' not in message:
                require('return' in message, 'QMP command failed: ' + name)
                return message['return']
    require('QMP' in json.loads(proc.stdout.readline()), 'Missing QMP greeting')
    execute('qmp_capabilities')
    require(not execute('query-status')['running'], 'Guest must remain stopped')
    check_inventory(execute)
    execute('quit')


def transmit(proc, packet, locality=0):
    # Pinned virt machine's first sysbus device, as in QEMU tpm-tis-device-test.c.
    base = 0x0c000000 + locality * 4096

    def io(op, offset, value=None):
        line = f'{op} {base + offset:#x}' + ('' if value is None else f' {value:#x}')
        proc.stdin.write(line.encode() + b'\n')
        proc.stdin.flush()
        parts = proc.stdout.readline(128).split()
        require(parts[:1] == [b'OK'] and len(parts) == (2 if value is None else 1), 'Bad qtest response')
        if value is None:
            return int(parts[1], 0)

    io('writeb', 0, 2)
    require(io('readb', 0) & 0xa0 == 0xa0, 'Locality not acquired')
    io('writeb', 0x18, 0x40)
    status = io('readl', 0x18)
    require(status >> 26 & 3 == 1 and status >> 8 & 0xffff >= len(packet), 'Unexpected TIS FIFO')
    for byte in packet:
        io('writeb', 0x24, byte)
    io('writeb', 0x18, 0x20)
    limit = time.monotonic() + 6
    while True:
        status = io('readl', 0x18)
        if status & 0x90 == 0x90:
            break
        require(time.monotonic() < limit, 'TPM command timed out')
        time.sleep(0.002)
    size = status >> 8 & 0xffff
    require(10 <= size <= MAX_PACKET, 'Bad TIS response size')
    data = bytes(io('readb', 0x24) for _ in range(size))
    require(not io('readl', 0x18) & 0x10, 'Trailing FIFO data')
    # Complete the transaction before releasing this locality. QEMU shares
    # one FIFO cursor across localities; an idle locality does not clear it.
    io('writeb', 0x18, 0x40)
    io('writeb', 0, 0x20)
    return data


def exercise(exe, worker, root):
    with machine(exe, worker, root, uuid.uuid4(), True, inventory=True) as proc:
        inventory(proc)
    print('PASS: paused ARM64 QEMU reports only MORPH and one TPM TIS device', flush=True)
    key = uuid.uuid4()
    define, write, read, marker = nv_commands()
    for fresh in (True, False):
        with machine(exe, worker, root, key, fresh) as proc:
            def run(packet, locality=0):
                return response(transmit(proc, packet, locality), packet)
            run(command(0x144, b'\0\0'))
            family = run(command(0x17a, u32(6) + u32(0x100) + u32(1)))
            require(family == b'\x01' + u32(6) + u32(1) + u32(0x100) + b'2.0\0', 'Wrong TPM family')
            measure = command(0x17e, SELECTION)
            require(pcr(run(measure)) == bytes(32), 'PCR not clear at startup')
            if fresh:
                digest = hashlib.sha256(b'MORPH TIS lab').digest()
                extension = u32(1) + b'\0\x0b' + digest
                run(command(0x182, extension, u32(10)))
                require(pcr(run(measure)) == hashlib.sha256(bytes(32) + digest).digest(), 'PCR mismatch')
                restricted = command(0x182, extension, u32(19))
                require(transmit(proc, restricted) == bytes.fromhex('8001 0000000a 00000907'), 'Wrong locality result')
                run(restricted, 2)
                run(define)
                run(write)
            require(run(read) == b'\0\x20' + marker, 'Wrong NV value')
        print('PASS: TPM 2.0 PCR, locality and NV through TIS' if fresh else
              'PASS: encrypted NV restored and PCR reset across fresh QEMU and worker processes', flush=True)


if __name__ == '__main__':
    require(len(sys.argv) == 3, 'Pass trusted QEMU and lab worker executables')
    exe, worker = [Path(arg).resolve(strict=True) for arg in sys.argv[1:]]
    arm64(exe)
    arm64(worker)
    with tempfile.TemporaryDirectory(prefix='morph-qemu-tpm-') as tmp:
        exercise(exe, worker, Path(tmp))
