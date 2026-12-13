"""Run interleaved single-VP clock probes, one disposable partition at a time."""
import argparse
import collections
import json
import pathlib
import random
import re
import statistics
import subprocess

MODES = ('default', 'early', 'entry', 'calibrate')


def fields(output, prefix):
    rows = [line for line in output.splitlines() if line.startswith(prefix)]
    if len(rows) != 1:
        raise ValueError(f'Expected one {prefix} record')
    return {k: int(v) for k, v in re.findall(r'(\w+)=(-?\d+)', rows[0])}


def parse(output, code):
    trace = fields(output, 'Counter loop:')
    continuity = fields(output, 'Counter continuity:')
    evidence = fields(output, 'Guest anomaly evidence:')
    before = fields(output, 'Counter offset before:')
    after = fields(output, 'Counter offset after:')
    # A malfunctioning harness or a missing report isn't a clean guest run.
    if (trace['calls'] != 13 or continuity['cancellations'] != 0
            or continuity['anomalies'] or trace['guest_hz'] != trace['arch_hz']
            or min(trace[k] for k in ('qpc_hz', 'arch_hz', 'qpc_us', 'unbiased_us', 'arch_us')) <= 0
            or any(b['low_ticks'] > b['high_ticks'] for b in (before, after))
            or not 0 <= evidence['backward_transitions'] <= continuity['guest_detected'] <= 10_000_000):
        raise ValueError('Unexpected counter workload')
    if code == 0:
        if continuity['guest_detected'] or 'PASS: IRQs=0, foreground=10000000, MMIO reads=0,' not in output:
            raise ValueError('Incomplete counter workload')
    elif (code != 1 or not continuity['guest_detected'] or not any(reason in output for reason in (
            'morph: Counter continuity diagnostic detected anomalies',
            'morph: Counter loop elapsed time mismatch'))):
        raise ValueError('Unexpected diagnostic failure')
    # The guest retains only its last anomalous triplet, not the worst reversal.
    last_reverse = max(0, evidence['previous'] - evidence['first'],
                       evidence['first'] - evidence['second'])
    if last_reverse and not evidence['backward_transitions']:
        raise ValueError('Inconsistent guest counter evidence')
    return dict(trace, detected=continuity['guest_detected'], last_reverse_ticks=last_reverse,
                backward=evidence['backward_transitions'], forward_ticks=evidence['maximum_forward_delta'],
                before=before, after=after)


def probe(exe, mode):
    # Redirection alone does not prevent a console window for a detached parent.
    return subprocess.run([str(exe), 'native-irq-probe', '--clock-' + mode],
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                          stdin=subprocess.DEVNULL, timeout=18, text=True, capture_output=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--morph', type=pathlib.Path, required=True)
    parser.add_argument('--out', type=pathlib.Path, required=True, help='New local JSONL file')
    parser.add_argument('--rounds', type=int, default=10)
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--pair', action='store_true', help='Compare entry and calibrate only')
    args = parser.parse_args()
    modes = ('entry', 'calibrate') if args.pair else MODES
    if not 1 <= args.rounds <= 100:
        parser.error('rounds must be 1–100')
    exe = args.morph.resolve(strict=True)
    rng = random.Random(args.seed)
    grouped = collections.defaultdict(list)
    with args.out.open('x', encoding='utf-8') as log:
        for i in range(args.rounds):
            for mode in rng.sample(modes, len(modes)):
                proc = probe(exe, mode)
                try:
                    row = parse(proc.stdout + proc.stderr, proc.returncode)
                except (KeyError, ValueError) as exc:
                    raise RuntimeError(f'Round {i+1}, {mode}: {proc.stdout}{proc.stderr}') from exc
                grouped[mode].append(row)
                print(json.dumps(dict(row, mode=mode, trial=i+1, seed=args.seed)), file=log, flush=True)
    for mode in modes:
        rows = grouped[mode]
        print(mode, 'runs', len(rows), 'anomalous', sum(bool(r['detected']) for r in rows),
              'with_reverse', sum(bool(r['backward']) for r in rows),
              'max_forward_ticks', max(r['forward_ticks'] for r in rows),
              'median_abs_midpoint_ticks', statistics.median(
                  abs(r['before']['low_ticks'] + r['before']['high_ticks']) / 2 for r in rows),
              'max_host_spread_us', max(max(r[k] for k in ('qpc_us','arch_us','unbiased_us'))
                                        - min(r[k] for k in ('qpc_us','arch_us','unbiased_us')) for r in rows))
    if any(r['detected'] for rows in grouped.values() for r in rows):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
