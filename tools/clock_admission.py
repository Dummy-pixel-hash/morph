"""Identify an exhausted *pre-guest* WHPX clock search, not a failed boot."""
import re


class ClockAttemptLimit(RuntimeError):
    """The launcher exited without starting the machine or sending QMP data."""


# Only the complete, known disk-boot failure transcript qualifies. In
# particular reject probe failures, deadlines, mixed/accepted gate markers,
# driver errors, and truncated or ambiguous records. Do not log local paths.
SUMMARY = re.compile(
    rb'MORPH: clock calibration summary result=attempt-limit attempts=64 '
    rb'elapsed-ms=(\d{1,4}) deadline-expired=0 vp0-attempt=64 '
    rb'vp0=\[(-?\d{1,19}),(-?\d{1,19})\] vp1-probes=(\d{1,2}) '
    rb'pair-attempt=(\d{1,2}) pair-vp0=\[(-?\d{1,19}),(-?\d{1,19})\] '
    rb'vp1=\[(-?\d{1,19}),(-?\d{1,19})\]')


def exhausted(stderr, exit_code):
    if type(exit_code) is not int or exit_code != 1 or len(stderr) > 16384:
        return False
    lines = [line for line in stderr.splitlines() if line]
    if len(lines) != 10 or lines[:5] != [
            b'Experimental QEMU package manifest, binaries and firmware match expected SHA256 pins',
            b'QEMU: native ARM64; WHPX accelerator available',
            b'WARNING: experimental paired SP804 firmware/QEMU required; launch does not verify guest Secure Boot or TPM status.',
            b'MORPH: 4096 MiB, 2 vCPU(s), installed disk only (no installer media), WHPX, no fallback '
            b'(dynamic 64 GiB NVMe disk, no network at launch).',
            b'MORPH: process-tree committed-memory cap 5120 MiB']:
        return False
    prefix, marker, tail = lines[5].partition(b': -accel whpx: ')
    if (prefix.replace(b'\\', b'/').rsplit(b'/', 1)[-1] != b'qemu-system-aarch64.exe' or not marker
            or tail != b'MORPH: no narrow clock interval on both VPs'
            or lines[7:] != [prefix + marker + b'MORPH: dual clock preflight rejected',
                             prefix + marker + b'failed to initialize whpx: Invalid argument',
                             b'morph: QEMU exited: exit code: 1']):
        return False
    match = SUMMARY.fullmatch(lines[6])
    if not match:
        return False
    elapsed, lo, hi, probes, pair, a, b, c, d = map(int, match.groups())
    if elapsed >= 6000 or lo > hi or not 0 <= probes <= pair <= 64:
        return False
    # A qualifying VP0 on the last attempt must have triggered a VP1 probe.
    if (lo <= 0 <= hi and hi - lo <= 1) != (pair == 64):
        return False
    if not probes:
        return pair == a == b == c == d == 0
    return (a <= 0 <= b and b - a <= 1 and c <= d
            and not (c <= 0 <= d and d - c <= 1)
            and (pair != 64 or (a, b) == (lo, hi)))
