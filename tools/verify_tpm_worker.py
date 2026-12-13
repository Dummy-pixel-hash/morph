"""CI-only cold restarts of disposable libtpms workers via anonymous pipes."""
import hashlib
import pathlib
import struct
import subprocess
import sys
import tempfile

MAX_STATE = 512 * 1024
MAX_PACKET = 4096
INDEX = 0x01500020
OWNER = 0x40000001
SELECTION = bytes.fromhex('00000001 000b 03 000400')  # SHA-256, PCR 10
PASSWORD = bytes.fromhex('00000009 40000009 0000 00 0000')


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def u32(n):
    return struct.pack('>I', n)


def frame(op, payload=b''):
    return op + u32(len(payload)) + payload


def command(cc, parameters=b'', handles=b''):
    body = (handles + PASSWORD if handles else b'') + parameters
    return struct.pack('>HII', 0x8002 if handles else 0x8001, len(body) + 10, cc) + body


def transfer(exe, folder, request):
    return subprocess.run([str(exe), '--private-lab'], cwd=folder, input=request,
                          capture_output=True, timeout=20,
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def take(data, expected, limit):
    require(len(data) >= 5 and data[:1] == expected, 'Wrong or missing response frame')
    n = int.from_bytes(data[1:5], 'big')
    require(n <= limit and len(data) >= 5 + n, 'Response length invalid')
    return data[5:5+n], data[5+n:]


def response(packet, request):
    require(10 <= len(packet) <= MAX_PACKET, 'Bad response size')
    tag, length, rc = struct.unpack_from('>HII', packet)
    cc = int.from_bytes(request[6:10], 'big')
    require(length == len(packet) and rc == 0, f'TPM command {cc:#x} failed: {rc:#x}')
    require(packet[:2] == request[:2], 'Wrong success tag')
    if tag == 0x8001:
        return packet[10:]
    require(tag == 0x8002 and len(packet) >= 19, 'Invalid session response')
    n = int.from_bytes(packet[10:14], 'big')
    require(len(packet) == 19 + n and packet[14+n:] == bytes.fromhex('0000 01 0000'),
            'Wrong parameter or password session size')
    return packet[14:14+n]


def session(exe, folder, packets, state=None):
    if state is not None:
        require(0 < len(state) <= MAX_STATE, 'Missing or oversized restore state')
    op = b'F' if state is None else b'R'
    batch = [command(0x144, b'\0\0'), *packets, command(0x145, b'\0\0')]
    data = frame(op, state or b'') + b''.join(frame(b'C', p) for p in batch) + frame(b'E')
    proc = transfer(exe, folder, data)
    require(proc.returncode == 0, f'Worker exit {proc.returncode} during {op.decode()}')
    _, stream = take(proc.stdout, op, 0)
    answers = []
    for request in batch:
        reply, stream = take(stream, b'C', MAX_PACKET)
        answers.append(response(reply, request))
    snapshot, tail = take(stream, b'E', MAX_STATE)
    require(snapshot and not tail and not answers[0] and not answers[-1], 'Bad session boundary')
    require(not any(folder.iterdir()), 'Unexpected file in empty worker directory')
    return answers[1:-1], snapshot


def pcr(reply):
    require(len(reply) == 4 + len(SELECTION) + 6 + 32 and
            reply[4:-32] == SELECTION + u32(1) + b'\0\x20', 'Wrong PCR selection or length')
    return reply[-32:]


def exercise(exe, folder):
    read = command(0x17e, SELECTION)
    digest = hashlib.sha256(b'MORPH disposable boot measurement').digest()
    extend = command(0x182, u32(1) + b'\0\x0b' + digest, u32(10))
    # NV_DefineSpace: owner read/write, no DA, SHA-256, 32 bytes, empty policy.
    public = struct.pack('>IHIHH', INDEX, 0x000b, 0x02020002, 0, 32)
    define = command(0x12a, b'\0\0' + struct.pack('>H', len(public)) + public, u32(OWNER))
    handles = u32(OWNER) + u32(INDEX)
    nv_read = command(0x14e, b'\0\x20\0\0', handles)
    family = command(0x17a, u32(6) + u32(0x100) + u32(1))
    clock = command(0x181)
    saved = {}
    for label in (b'A', b'B'):
        value = hashlib.sha256(b'private test state ' + label).digest()
        write = command(0x137, b'\0\x20' + value + b'\0\0', handles)
        results, snapshot = session(exe, folder, [read, extend, read, define, write, nv_read, family, clock])
        require(pcr(results[0]) == bytes(32), 'Initial PCR not clear')
        require(pcr(results[2]) == hashlib.sha256(bytes(32) + digest).digest(), 'Wrong PCR extension')
        require(results[5] == b'\0\x20' + value, 'NV write/read failed')
        require(results[6] == b'\x01' + u32(6) + u32(1) + u32(0x100) + b'2.0\0',
                'Unexpected TPM family property')
        saved[label] = snapshot, struct.unpack('>QQIIB', results[7])
    for label, (state, previous) in saved.items():
        results, _ = session(exe, folder, [read, nv_read, clock], state)
        _, ticks, resets, restarts, safe = struct.unpack('>QQIIB', results[2])
        require(ticks >= previous[1] and resets == previous[2] + 1 and restarts == 0
                and safe in (0, 1), 'Clock or reset counters inconsistent after cold start')
        require(pcr(results[0]) == bytes(32), 'Volatile PCR survived a cold start')
        value = hashlib.sha256(b'private test state ' + label).digest()
        require(results[1] == b'\0\x20' + value, 'NV state lost or mixed between workers')
    print('PASS: SHA-256 PCR10 extend/read, two isolated NV states, cold process restarts')

    print('PASS: TPM 2.0 family, nondecreasing Clock and cold reset counters')
    sample, _ = saved[b'A']
    for invalid in (sample[:16], bytes(len(sample))):
        proc = transfer(exe, folder, frame(b'R', invalid) + frame(b'E'))
        require(proc.returncode == 3 and not proc.stdout, 'Invalid state not rejected before startup')
    print('PASS: truncated and zeroed state rejected before startup')

    for request in (b'', frame(b'R'), b'R' + u32(MAX_STATE+1), b'R' + u32(64) + b'x',
                    frame(b'F') + b'C' + u32(MAX_PACKET+1), frame(b'F') + frame(b'C', read[:-1]),
                    frame(b'F') + frame(b'C', b'\x80\x00' + read[2:]), frame(b'F') + frame(b'Z')):
        proc = transfer(exe, folder, request)
        require(proc.returncode == 2 and proc.stdout in (b'', frame(b'F')), 'Malformed frame accepted')
    require(not any(folder.iterdir()), 'Unexpected worker file')
    print('PASS: eight malformed or truncated inputs rejected; no NVChip fallback files')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='morph-tpm-check-') as tmp:
        exercise(pathlib.Path(sys.argv[1]).resolve(strict=True), pathlib.Path(tmp))
