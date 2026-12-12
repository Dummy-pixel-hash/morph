"""Validate the experimental SP804 machine before attempting firmware boot."""
import argparse
import hashlib
import pathlib
import re
import subprocess
import sys

from firmware_probe import available_mib


def verify(directory):
    manifest = directory / 'SHA256SUMS'
    for line in manifest.read_text().splitlines():
        digest, name = line.split(maxsplit=1)
        name = name.lstrip('*')
        if pathlib.Path(name).name != name:
            raise ValueError(f'Unexpected manifest path: {name}')
        with (directory / name).open('rb') as f:
            actual = hashlib.file_digest(f, 'sha256').hexdigest()
        if actual != digest:
            raise RuntimeError(f'Hash mismatch: {name}')
    print('Artifact hashes verified:', directory, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qemu', type=pathlib.Path, required=True)
    parser.add_argument('--out', type=pathlib.Path, required=True)
    args = parser.parse_args()
    qemu = args.qemu.resolve()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    verify(qemu.parent)
    expected = '20c0565dea3cafee2ac9f1e9e28b4ee2b1df7746'
    if (qemu.parent / 'source-commit.txt').read_text().strip() != expected:
        raise RuntimeError('Unexpected QEMU source revision')
    tools = pathlib.Path(__file__).resolve().parent
    payload = out / 'irq-sp804.bin'
    subprocess.run([sys.executable, str(tools / 'make_irq_payload.py'), str(payload), '--sp804', '--periodic', '--stress', '--absolute', '--very-slow-period', '--quiet-irq', '--no-callback', '--poll', '--no-barriers'], check=True)
    for accel in ('tcg', 'whpx'):
        if available_mib() < 896:
            raise RuntimeError('Insufficient host memory reserve')
        run = subprocess.run([sys.executable, str(tools / 'firmware_probe.py'), '--qemu', str(qemu), '--out', str(out / 'probes'), '--accel', accel, '--memory', '128', '--seconds', '15', '--payload', str(payload), '--serial-only', '--inspect'], capture_output=True, text=True, timeout=60)
        log = run.stdout + run.stderr
        (out / f'sp804-{accel}.log').write_text(log, encoding='utf-8')
        regs = {int(k): int(v, 16) for k, v in re.findall(r'X(\d{2})=([0-9a-fA-F]+)', log)}
        print(accel, 'exit', run.returncode, 'registers', {k: regs.get(k) for k in (13, 16, 22, 23, 24, 25, 26)}, flush=True)
        if run.returncode or regs.get(13) != 64 or regs.get(22) != 0 or regs.get(23) != 0:
            raise RuntimeError(f'{accel}: interrupt delivery or timer shutdown failed; see log')
        elapsed = (regs[25] - regs[24]) / regs[26]
        if not 3.5 <= elapsed <= 6.0:
            raise RuntimeError(f'{accel}: unexpected elapsed time {elapsed}')
        if regs.get(16, 0) < 1000:
            raise RuntimeError(f'{accel}: foreground starvation persists')
        print(f'{accel}: PASS, foreground={regs[16]}, seconds={elapsed:.6f}, timer stopped and interrupt cleared', flush=True)


if __name__ == '__main__':
    main()
