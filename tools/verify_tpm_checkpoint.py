"""Run a disposable TPM worker interactively. Checkpoints stay in trusted parent RAM."""
from contextlib import contextmanager
import hashlib
import pathlib
import struct
import subprocess
import sys
import tempfile
import threading
import time

from verify_tpm_worker import (INDEX, OWNER, MAX_PACKET, MAX_STATE, command, frame,
                               require, response, u32)


def send(child, op, data=b''):
    child.stdin.write(frame(op, data))
    child.stdin.flush()


def receive(child, op, limit):
    header = child.stdout.read(5)
    require(len(header) == 5 and header[:1] == op, 'Missing or unexpected worker frame')
    size = int.from_bytes(header[1:], 'big')
    require(size <= limit, 'Oversized worker frame')
    payload = child.stdout.read(size)
    require(len(payload) == size, 'Truncated worker frame')
    return payload


@contextmanager
def worker(exe, folder, saved=None, *, timeout=20):
    with subprocess.Popen([str(exe), '--checkpoint-lab'], cwd=folder,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as child:
        timer = threading.Timer(timeout, child.kill)
        timer.start()
        try:
            op = b'F' if saved is None else b'R'
            send(child, op, saved or b'')
            receive(child, op, 0)
            yield child
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
            timer.cancel()
            timer.join()


def transact(child, request, saved, must_commit=False, *, commit=None, locality=None):
    if locality is None:
        send(child, b'C', request)
    else:
        require(type(locality) is int and 0 <= locality <= 4, 'Invalid TIS locality')
        send(child, b'L', bytes([locality]) + request)
    state = receive(child, b'S', MAX_STATE)
    if must_commit:
        require(state and state != saved, 'Missing changed permanent state')
    if state:
        if commit is not None:
            try:
                commit(state)
            except (OSError, ValueError):
                send(child, b'N')
                raise
        saved = state
    send(child, b'A')
    return receive(child, b'C', MAX_PACKET), saved


def execute(child, request, saved, must_commit=False, *, commit=None, locality=None):
    packet, saved = transact(child, request, saved, must_commit, commit=commit, locality=locality)
    return response(packet, request), saved


def check_locality(exe, folder):
    startup = command(0x144, b'\0\0')
    clock = command(0x181)
    # The pinned platform permits PCR 19 extend only at localities 2 and 3.
    extend = command(0x182, u32(1) + b'\0\x0b' + bytes(32), u32(19))
    with worker(exe, folder) as child:
        _, saved = execute(child, startup, None, True, locality=0)
        for locality in (0, 1, 2, None, 3, 4):
            packet, saved = transact(child, extend, saved, locality=locality)
            if locality in (2, 3):
                require(not response(packet, extend), 'Unexpected PCR extend output')
            else:
                require(packet == struct.pack('>HII', 0x8001, 10, 0x907), 'Expected TPM_RC_LOCALITY')
        for _ in range(256):
            ticks, saved = execute(child, clock, saved, locality=0)
            require(len(ticks) == 25, 'Unexpected clock response')
        send(child, b'L', b'\0' + clock)
        receive(child, b'S', MAX_STATE)
        send(child, b'N')
        require(child.wait(timeout=5) == 2 and not child.stdout.read(1), 'Reply after denied locality checkpoint')
    for invalid in (frame(b'L', b'\x05' + startup), frame(b'L', b'\xff' + startup),
                    frame(b'L', b'\0' + startup[:9]), b'L' + u32(MAX_PACKET + 2)):
        with worker(exe, folder, saved) as child:
            child.stdin.write(invalid)
            child.stdin.flush()
            require(child.wait(timeout=5) == 2 and not child.stdout.read(1), 'Invalid locality frame accepted')
    require(not any(folder.iterdir()), 'Unexpected worker file')
    print('PASS: per-command locality, 256 clock reads, denied checkpoint and invalid locality frames')


def exercise(exe, folder):
    startup = command(0x144, b'\0\0')
    clock = command(0x181)
    public = struct.pack('>IHIHH', INDEX, 0x000b, 0x02020002, 0, 32)
    define = command(0x12a, b'\0\0' + struct.pack('>H', len(public)) + public, u32(OWNER))
    handles = u32(OWNER) + u32(INDEX)
    marker = hashlib.sha256(b'MORPH acknowledged checkpoint').digest()
    write = command(0x137, b'\0\x20' + marker + b'\0\0', handles)
    read = command(0x14e, b'\0\x20\0\0', handles)
    with worker(exe, folder) as child:
        _, saved = execute(child, startup, None, True)
        before, saved = execute(child, clock, saved)
        start = time.monotonic()
        time.sleep(0.5)
        after, saved = execute(child, clock, saved)
        elapsed = (time.monotonic() - start) * 1000
        for a, b in zip(struct.unpack('>QQIIB', before)[:2], struct.unpack('>QQIIB', after)[:2]):
            require(350 <= b - a <= elapsed + 250, 'TPM Time or Clock did not track elapsed time')
        _, saved = execute(child, define, saved, True)
        _, saved = execute(child, write, saved, True)
        # No Shutdown or export. Kill only this disposable child after its reply.
        require(child.poll() is None, 'Worker unexpectedly exited before interruption')
        child.kill()
        require(child.wait(timeout=5) != 0, 'Worker not interrupted')
    print('PASS: TPM Time and Clock advanced across host sleep')
    with worker(exe, folder, saved) as child:
        _, current = execute(child, startup, saved)
        value, current = execute(child, read, current)
        require(value == b'\0\x20' + marker, 'Acknowledged NV write lost after worker termination')
        other = command(0x137, b'\0\x20' + bytes(32) + b'\0\0', handles)
        send(child, b'C', other)
        require(receive(child, b'S', MAX_STATE), 'Missing tentative write checkpoint')
        send(child, b'N')  # parent refuses the checkpoint
        require(child.wait(timeout=5) == 2 and not child.stdout.read(1), 'Reply escaped after failed commit')
    with worker(exe, folder, current) as child:
        _, current = execute(child, startup, current)
        value, _ = execute(child, read, current)
        require(value == b'\0\x20' + marker, 'Rejected write replaced the accepted checkpoint')
    require(not any(folder.iterdir()), 'Unexpected worker file')
    print('PASS: acknowledged NV write recovered after kill; denied checkpoint withheld reply')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='morph-tpm-checkpoint-') as tmp:
        exe = pathlib.Path(sys.argv[1]).resolve(strict=True)
        exercise(exe, pathlib.Path(tmp))
        check_locality(exe, pathlib.Path(tmp))
