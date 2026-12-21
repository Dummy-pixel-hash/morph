"""Exercise the private command-only relay with the real ARM64 libtpms worker."""
from contextlib import contextmanager
from pathlib import Path
import json
import subprocess
import sys
import tempfile
import threading
import uuid

from tpm_state_lab import Checkpoint
from verify_tpm_state import nv_commands
from verify_tpm_worker import MAX_PACKET, command, frame, require, response, u32


def request(packet, locality=0):
    return frame(bytes([locality]), packet)


def reply(pipe):
    length = pipe.read(4)
    size = int.from_bytes(length, 'big')
    require(len(length) == 4 and 10 <= size <= MAX_PACKET, 'Bad relay response length')
    packet = pipe.read(size)
    require(len(packet) == size, 'Short relay response')
    return packet


@contextmanager
def session(args):
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          creationflags=subprocess.CREATE_NO_WINDOW) as proc:
        timer = threading.Timer(30, proc.kill)
        timer.start()
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            timer.cancel()
            timer.join()


def exercise(exe, root):
    key = uuid.uuid4()
    prefix = [sys.executable, '-B', str(Path(__file__).with_name('tpm_relay_lab.py').resolve())]
    suffix = [str(exe), str(root), key.hex]
    restore = [*prefix, '--restore-lab', *suffix]
    startup = command(0x144, b'\0\0')
    define, write, read, marker = nv_commands()

    def reject(data):
        result = subprocess.run(restore, input=data, stdout=subprocess.PIPE, timeout=10,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        require(result.returncode == 2 and not result.stdout, 'Invalid relay operation succeeded')

    with session([*prefix, '--fresh-lab', *suffix]) as proc:
        for packet in (startup, define, write):
            proc.stdin.write(request(packet))
            proc.stdin.flush()
            require(not response(reply(proc.stdout), packet), 'Unexpected response parameters')
        store = Checkpoint(root, key)
        sealed = store.path.read_bytes()
        require(marker not in sealed, 'Unencrypted NV state')
        reject(request(startup))  # competing process, same UUID
        require(store.path.read_bytes() == sealed, 'Competing parent changed checkpoint')
        # Terminate just this test relay, without orderly shutdown/export.
        proc.kill()
        proc.wait(timeout=5)
        require(not proc.stdout.read(1), 'Unexpected trailing relay data')

    with session(restore) as proc:
        extend = command(0x182, u32(1) + b'\0\x0b' + bytes(32), u32(19))
        proc.stdin.write(request(startup) + request(extend) + request(extend, 2) + request(read))
        proc.stdin.close()
        require(not response(reply(proc.stdout), startup), 'Unexpected startup result')
        require(reply(proc.stdout) == bytes.fromhex('8001 0000000a 00000907'), 'Expected locality error')
        require(not response(reply(proc.stdout), extend), 'PCR extend failed')
        require(response(reply(proc.stdout), read) == b'\0\x20' + marker, 'Lost acknowledged NV state')
        require(proc.wait(timeout=5) == 0 and not proc.stdout.read(1), 'Unclean relay shutdown')
    print('PASS: exclusive writer, relay interruption, encrypted NV restore and TPM locality responses')

    sealed = store.path.read_bytes()
    for invalid in (frame(b'F'), frame(b'R', b'invalid'), frame(b'E'), frame(b'A'), frame(b'N'),
                    frame(b'S'), frame(b'C', startup), frame(b'L', b'\0' + startup), request(startup, 5),
                    b'\0\0', b'\0' + u32(MAX_PACKET + 1), request(startup)[:-1], request(startup[:-1]),
                    request(b'\0\0' + startup[2:])):
        reject(invalid)
        require(store.path.read_bytes() == sealed, 'Invalid frame changed TPM state')
    print('PASS: private worker controls, malformed lengths, invalid locality and truncation rejected')

    # No guest commands arrive if QEMU rejects a clock gate. The next run
    # must still be able to restore the same provisioned identity.
    unused_id = uuid.uuid4()
    unused = [str(exe), str(root), unused_id.hex]
    with session([*prefix, '--boot-lab', *unused, uuid.uuid4().hex]) as proc:
        require(proc.stdout.read(1) == b'F', 'Missing fresh boot readiness')
        before = Checkpoint(root, unused_id).path.read_bytes()
        proc.stdin.close()
        require(proc.wait(timeout=5) == 0, 'Zero-command boot failed')
    with session([*prefix, '--restore-boot-lab', *unused, uuid.uuid4().hex]) as proc:
        require(proc.stdout.read(1) == b'R', 'No checkpoint after zero-command boot')
        require(Checkpoint(root, unused_id).path.read_bytes() == before, 'TPM replaced on retry')
        proc.stdin.write(request(startup))
        proc.stdin.close()
        require(not response(reply(proc.stdout), startup), 'Startup after zero-command boot failed')
        require(proc.wait(timeout=5) == 0, 'Unclean retry')
    print('PASS: fresh TPM persisted before first command and restored after unused boot')

    # Test the exact boot-mode handshake without QEMU or any real VM state.
    boot_session = uuid.uuid4().hex
    resume = [*prefix, '--restore-boot-lab', *suffix, boot_session]
    with session(resume) as proc:
        require(proc.stdout.read(1) == b'R', 'Missing restored-worker readiness')
        proc.stdin.write(request(startup) + request(read))
        proc.stdin.close()
        require(not response(reply(proc.stdout), startup), 'Unexpected restored startup result')
        require(response(reply(proc.stdout), read) == b'\0\x20' + marker, 'Boot restore lost NV state')
        require(proc.wait(timeout=5) == 0 and not proc.stdout.read(1), 'Unclean boot-mode shutdown')
    report = store.directory / f'summary-{boot_session}.json'
    summary = json.loads(report.read_text())
    require(summary['restored'] is True and summary['startup'] == 1, 'Missing restore report')
    sealed = store.path.read_bytes()
    for invalid in (sealed[:-1] + bytes([sealed[-1] ^ 1]), None):
        if invalid is None:
            store.path.unlink()
        else:
            store.path.write_bytes(invalid)
        token = uuid.uuid4().hex
        result = subprocess.run([*resume[:-1], token], input=b'', stdout=subprocess.PIPE,
                                timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
        require(result.returncode == 2 and not result.stdout, 'Failed restore signaled readiness')
        require(not (store.directory / f'summary-{token}.json').exists(), 'False restore report')
        require(not store.path.exists() if invalid is None else store.path.read_bytes() == invalid,
                'Bad checkpoint was silently replaced')
    print('PASS: restored boot handshake, missing and damaged state rejected without manufacture')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='morph-tpm-relay-') as tmp:
        exercise(Path(sys.argv[1]).resolve(strict=True), Path(tmp))
