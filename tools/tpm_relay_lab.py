"""Disposable Windows lab: isolate a command pipe from the trusted TPM worker.

The test parent chooses the executable, private root, VM ID and fresh/restore
mode. The frontend gets none of those controls. One request at a time:
locality byte, big-endian u32 length, TPM packet. Only a big-endian u32
length and TPM response travel back. No TCP, named endpoint or host TPM.
"""
import json
import os
import re
from pathlib import Path
import sys
import tempfile
import uuid

from tpm_state_lab import Checkpoint
from verify_tpm_checkpoint import receive, send, transact, worker
from verify_tpm_worker import MAX_PACKET, MAX_STATE, require, u32


# The operator's bounded install/disk-only window is longer than smoke boots.
# Keep a hard limit, plus a small margin for starting and closing the process.
SYSTEM_WINDOW_MAX = 3600


def worker_budget(*, boot, restore, root_name, system_window=None):
    if system_window is None:
        return 300 if boot else 20
    require(boot and restore and re.fullmatch(r'win11-lab-[a-z0-9-]{1,32}', root_name)
            and type(system_window) is int and 60 <= system_window <= SYSTEM_WINDOW_MAX,
            'Invalid system TPM watchdog window')
    return system_window + 90


def packet_ok(packet):
    return (10 <= len(packet) <= MAX_PACKET and packet[:2] in (b'\x80\x01', b'\x80\x02')
            and int.from_bytes(packet[2:6], 'big') == len(packet))


def relay(source, dest, child, store, saved):
    counts = {'commands': 0, 'startup': 0, 'pcr_extend': 0, 'errors': 0, 'error_counts': {}}
    while True:
        header = source.read(5)
        if not header:
            require(child.poll() is None, 'Worker exited early')
            return counts
        require(len(header) == 5 and header[0] <= 4, 'Invalid TIS command header')
        size = int.from_bytes(header[1:], 'big')
        require(10 <= size <= MAX_PACKET, 'Invalid TIS command size')
        request = source.read(size)
        require(len(request) == size and packet_ok(request), 'Invalid TPM request')
        # TPM errors are legitimate guest responses. A broken worker, protocol
        # error or failed commit must instead terminate the whole session.
        packet, saved = transact(child, request, saved, commit=store.save, locality=header[0])
        require(packet_ok(packet), 'Invalid TPM response')
        require(dest.write(u32(len(packet)) + packet) == len(packet) + 4, 'Short TPM response write')
        dest.flush()
        counts['commands'] += 1
        if packet[6:10] != bytes(4):
            counts['errors'] += 1
            # Aggregate only standard TPM command/return codes, not packet contents.
            code = int.from_bytes(request[6:10], 'big')
            rc = int.from_bytes(packet[6:10], 'big')
            category = f'{code:#x}/{rc:#x}' if 0x11f <= code <= 0x19f and rc < 0x1000 else 'other'
            errors = counts['error_counts']
            errors[category] = errors.get(category, 0) + 1
        elif request[6:10] == u32(0x144):
            counts['startup'] += 1
        elif request[6:10] == u32(0x182):
            counts['pcr_extend'] += 1


def main():
    if os.name != 'nt' or sys.version_info < (3, 13):
        raise RuntimeError('Native Windows Python 3.13+ required')
    boot = len(sys.argv) > 1 and sys.argv[1] in ('--boot-lab', '--restore-boot-lab')
    if boot:
        if len(sys.argv) not in (6, 7):
            raise ValueError('Expected boot session ID and optional bounded system window')
        session = uuid.UUID(sys.argv[5]).hex
    elif len(sys.argv) != 5 or sys.argv[1] not in ('--fresh-lab', '--restore-lab'):
        raise ValueError('Expected lab mode, worker, disposable root and UUID')
    import ctypes
    import msvcrt
    from ctypes import wintypes
    get_type = ctypes.WinDLL('kernel32').GetFileType
    get_type.argtypes = [wintypes.HANDLE]
    get_type.restype = wintypes.DWORD
    for stream in (sys.stdin, sys.stdout):
        require(get_type(msvcrt.get_osfhandle(stream.fileno())) == 3, 'Expected pipe handles')
        msvcrt.setmode(stream.fileno(), os.O_BINARY)
    fresh = sys.argv[1] in ('--fresh-lab', '--boot-lab')
    exe = Path(sys.argv[2]).resolve(strict=True)
    root = Path(sys.argv[3])
    window = None
    if boot and len(sys.argv) == 7:
        if not re.fullmatch(r'[1-9][0-9]{1,3}', sys.argv[6]):
            raise ValueError('Expected a bounded numeric system window')
        window = int(sys.argv[6])
    timeout = worker_budget(boot=boot, restore=sys.argv[1] == '--restore-boot-lab',
                            root_name=root.name, system_window=window)
    with Checkpoint(root, uuid.UUID(sys.argv[4]), fresh=fresh).exclusive() as store:
        if boot and fresh:
            # Provision before the WHPX clock gate. A rejected guest launch
            # must not require manufacturing another TPM on the next attempt.
            with tempfile.TemporaryDirectory(dir=root) as cwd, worker(exe, cwd) as seed:
                send(seed, b'E')
                initial = receive(seed, b'E', MAX_STATE)
                require(initial and seed.wait(timeout=5) == 0, 'TPM provisioning failed')
                store.save(initial)
        saved = None if fresh and not boot else store.load()
        with tempfile.TemporaryDirectory(dir=root) as cwd, worker(
                exe, cwd, saved, timeout=timeout) as child:
            if boot:
                # Consumed by the trusted controller before QEMU inherits the pipe.
                sys.stdout.buffer.write(b'F' if fresh else b'R')
                sys.stdout.buffer.flush()
            counts = relay(sys.stdin.buffer, sys.stdout.buffer, child, store, saved)
        if boot:
            # Never log commands, handles, response payloads or state.
            counts['restored'] = not fresh
            with (store.directory / f'summary-{session}.json').open('x') as report:
                json.dump(counts, report)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError):
        # Do not send protocol details, secrets or filesystem paths to the frontend.
        sys.exit(2)
