"""Compare locally built QEMU variants using identical ARM64 diagnostic workloads."""
import argparse
import hashlib
import json
import pathlib
import re
import subprocess
import sys
import time

TOOLS = pathlib.Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qemu', type=pathlib.Path, required=True)
    parser.add_argument('--out', type=pathlib.Path, required=True)
    parser.add_argument('--firmware', type=pathlib.Path, required=True)
    parser.add_argument('--iso', type=pathlib.Path)
    args = parser.parse_args()
    args.qemu = args.qemu.resolve(strict=True)
    args.firmware = args.firmware.resolve(strict=True)
    root = args.out.resolve() / time.strftime('comparison-%Y%m%d-%H%M%S')
    root.mkdir(parents=True)
    results = {'qemu_sha256': hashlib.sha256(args.qemu.read_bytes()).hexdigest(), 'firmware_sha256': hashlib.sha256(args.firmware.read_bytes()).hexdigest(), 'cases': []}

    def execute(name, accel, seconds, extra, memory=128):
        command = [sys.executable, str(TOOLS / 'firmware_probe.py'), '--qemu', str(args.qemu), '--out', str(root / 'probes'), '--accel', accel, '--seconds', str(seconds), '--memory', str(memory), '--serial-only', *extra]
        print(name, accel, flush=True)
        start = time.monotonic()
        try:
            proc = subprocess.run(command, capture_output=True, text=True, timeout=seconds+45, errors='replace')
            output = proc.stdout + proc.stderr
            code = proc.returncode
        except subprocess.TimeoutExpired:
            output = 'Comparison subprocess timed out; inspect probe directory before retrying.'
            code = -1
        (root / f'{name}-{accel}.log').write_text(output, encoding='utf-8')
        registers = {int(k): int(v, 16) for k, v in re.findall(r'X(13|16|20|21|22|23|24|25|26)=([0-9a-fA-F]+)', output)}
        entry = {'case': name, 'accel': accel, 'exit': code, 'wall_seconds': time.monotonic()-start, 'registers': registers}
        if name.startswith('irq-') and registers.get(26) and registers.get(25):
            entry['guest_seconds'] = (registers[25]-registers[24])/registers[26]
        if name.startswith('mmio-') and registers.get(22) and registers.get(21):
            entry['guest_seconds'] = (registers[21]-registers[20])/registers[22]
        results['cases'].append(entry)
        (root / 'results.json').write_text(json.dumps(results, indent=2))
        print(json.dumps(entry), flush=True)
        if code == -1:
            raise RuntimeError('Aborting comparison after timeout')

    for mode in ('spin', 'ram', 'uart'):
        payload = root / f'mmio-{mode}.bin'
        subprocess.run([sys.executable, str(TOOLS/'make_mmio_benchmark.py'), str(payload), '--mode', mode, '--count', '4096'], check=True)
        for accel in ('tcg', 'whpx'):
            execute(f'mmio-{mode}', accel, 15, ['--payload', str(payload), '--inspect'])
    for mode, flags in [('spin', ['--spin']), ('ram', ['--poll', '--poll-ram']), ('uart', ['--poll'])]:
        payload = root / f'irq-{mode}.bin'
        subprocess.run([sys.executable, str(TOOLS/'make_irq_payload.py'), str(payload), '--periodic', '--stress', '--absolute', '--very-slow-period', '--quiet-irq', '--no-callback', *flags], check=True)
        for accel in ('tcg', 'whpx'):
            execute(f'irq-{mode}', accel, 15, ['--payload', str(payload), '--inspect'])
    for accel in ('tcg', 'whpx'):
        execute('firmware', accel, 30 if accel=='tcg' else 90, ['--bios', '--firmware', str(args.firmware), '--ramfb', '--capture'], 256)
    if args.iso:
        execute('windows-iso', 'whpx', 120, ['--bios', '--firmware', str(args.firmware), '--ramfb', '--capture', '--iso', str(args.iso.resolve(strict=True))], 2048)
    print('Comparison artifacts:', root)


if __name__ == '__main__':
    main()
