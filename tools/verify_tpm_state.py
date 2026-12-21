"""Native Windows Python 3.13+; disposable encrypted TPM state tests only."""
from functools import partial
import hashlib
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
from unittest.mock import patch
import uuid

from tpm_state_lab import Checkpoint, MAX_SEALED, MAX_STATE
from verify_tpm_checkpoint import execute, worker
from verify_tpm_worker import INDEX, OWNER, command, require, u32


def reject(call):
    try:
        call()
    except (OSError, ValueError):
        return
    raise RuntimeError('Invalid checkpoint operation unexpectedly succeeded')


def test_store(root):
    key = uuid.uuid4()
    store = Checkpoint(root, key, fresh=True)
    reject(lambda: Checkpoint(root, key, fresh=True))
    reject(lambda: Checkpoint(root, key))
    reject(lambda: store.save(b''))
    reject(lambda: store.save(bytes(MAX_STATE + 1)))
    first = os.urandom(256)
    store.save(first)
    require(first not in store.path.read_bytes(), 'Plaintext marker exposed')
    with patch('tpm_state_lab.os.fsync', side_effect=OSError('simulated failure')):
        reject(lambda: store.save(b'not committed'))
    require(store.load() == first and list(store.directory.iterdir()) == [store.path],
            'Failed write damaged the previous checkpoint')
    second = os.urandom(MAX_STATE)
    store.save(second)
    require(Checkpoint(root, key).load() == second, 'Update did not persist')
    other = Checkpoint(root, uuid.uuid4(), fresh=True)
    sealed = store.path.read_bytes()
    other.path.write_bytes(sealed)
    reject(other.load)
    for bad in (b'', sealed[:16], sealed[:-1] + bytes([sealed[-1] ^ 1]), bytes(MAX_SEALED+1)):
        other.path.write_bytes(bad)
        reject(other.load)
    with store.exclusive():
        with Checkpoint(root, uuid.uuid4(), fresh=True).exclusive():
            try:
                with Checkpoint(root, key).exclusive():
                    raise RuntimeError('Second writer admitted')
            except OSError as exc:
                require(exc.winerror == 32, 'Expected sharing violation')
    with store.exclusive():
        require(store.load() == second, 'Lock changed checkpoint')
    store.path.unlink()
    reject(lambda: Checkpoint(root, key))
    reject(lambda: store.save(first))
    print('PASS: DPAPI round trip, VM binding, exclusive writer, failed flush, invalid and missing state')


def nv_commands():
    public = struct.pack('>IHIHH', INDEX, 0x000b, 0x02020002, 0, 32)
    define = command(0x12a, b'\0\0' + struct.pack('>H', len(public)) + public, u32(OWNER))
    handles = u32(OWNER) + u32(INDEX)
    marker = hashlib.sha256(b'MORPH encrypted checkpoint lab').digest()
    write = command(0x137, b'\0\x20' + marker + b'\0\0', handles)
    read = command(0x14e, b'\0\x20\0\0', handles)
    return define, write, read, marker


def run_parent(exe, root, key, fresh):
    with Checkpoint(root, key, fresh=fresh).exclusive() as store:
        run_locked(exe, root, store, fresh)


def run_locked(exe, root, store, fresh):
    saved = None if fresh else store.load()
    define, write, read, marker = nv_commands()
    with tempfile.TemporaryDirectory(dir=root) as cwd, worker(exe, cwd, saved) as child:
        request = partial(execute, child, commit=store.save)
        _, saved = request(command(0x144, b'\0\0'), saved, True)
        if fresh:
            _, saved = request(define, saved, True)
            _, saved = request(write, saved, True)
            require(marker not in store.path.read_bytes(), 'Plaintext NV marker exposed')
        result, saved = request(read, saved)
        require(result == b'\0\x20' + marker, 'Missing encrypted NV value')
        if not fresh:
            old = store.path.read_bytes()
            failed = command(0x137, b'\0\x20' + bytes(32) + b'\0\0', u32(OWNER) + u32(INDEX))
            with patch('tpm_state_lab.os.fsync', side_effect=OSError('simulated failure')):
                reject(lambda: request(failed, saved, True))
            require(child.wait(timeout=5) == 2 and not child.stdout.read(1), 'Uncommitted reply escaped')
            require(store.path.read_bytes() == old, 'Failed write replaced state')
        # No TPM shutdown or export: the worker context terminates only this child.


def main():
    if os.name != 'nt' or sys.version_info < (3, 13):
        raise RuntimeError('Use native Windows Python 3.13 or later')
    if len(sys.argv) == 5 and sys.argv[1] in ('--create-child', '--restore-child'):
        run_parent(Path(sys.argv[2]), Path(sys.argv[3]), uuid.UUID(sys.argv[4]),
                   sys.argv[1] == '--create-child')
        return
    require(len(sys.argv) in (1, 2), 'Expected optional path to the CI-built worker')
    with tempfile.TemporaryDirectory(prefix='morph-sealed-lab-') as tmp:
        test_store(Path(tmp))
        if len(sys.argv) == 2:
            exe = Path(sys.argv[1]).resolve(strict=True)
            key = uuid.uuid4().hex
            for mode in ['--create-child', '--restore-child', '--restore-child']:
                subprocess.run([sys.executable, str(Path(__file__).resolve()), mode, exe, tmp, key],
                               creationflags=subprocess.CREATE_NO_WINDOW, timeout=35, check=True)
            print('PASS: encrypted NV restored in two fresh parent/worker pairs; flush failure withheld reply')


if __name__ == '__main__':
    main()
