"""Bounded, windowless A/B test for two synthetic ARM64 VPs in one partition."""
import argparse
import collections
import json
import pathlib
import random
import re
import subprocess

from firmware_probe import available_mib

MODES = ('default', 'entry', 'common', 'frozen', 'calibrate')
GATED = ('exchange-gated', 'timed-gate', 'timed-pairs')


def parse(mode, output, code):
    if mode in GATED:
        gates = re.findall(r'^Exchange gate met: attempts=(\d+)$', output, re.MULTILINE)
        if not gates and code == 1 and not re.search(r'^VP[01]:', output, re.MULTILINE):
            for message, reason in [('Inconsistent preflight clock samples', 'inconsistent'),
                                    ('No narrow zero-containing interval on both VPs', 'wide')]:
                if output.strip().endswith('morph: ' + message):
                    return dict(mode=mode, failed=True, rejected=reason, vps=[])
        if len(gates) != 1 or not 1 <= int(gates[0]) <= 64:
            raise ValueError('Missing or invalid clock gate')
    stats = re.findall(r'^VP([01]): turns=(\d+) hz=(\d+) local=(\d+) peer=(\d+) '
                       r'max_local_ticks=(\d+) max_peer_ticks=(\d+) guest_s=(-?[\d.]+)$',
                       output, re.MULTILINE)
    if [s[0] for s in stats] != ['0', '1'] or stats[0][2] != stats[1][2]:
        raise ValueError('Missing or inconsistent VP results')
    vps = []
    for vp, turns, hz, local, peer, ml, mp, elapsed in stats:
        if int(turns) != 250000 or int(hz) <= 0:
            raise ValueError('Invalid workload')
        vps.append(dict(vp=int(vp), hz=int(hz), local=int(local), peer=int(peer),
                        max_local_ticks=int(ml), max_peer_ticks=int(mp), seconds=float(elapsed)))
    pairs = []
    ordering_failure = 'morph: Dual-clock ordering or duration failure' in output
    if mode == 'timed-pairs' and not ordering_failure:
        samples = re.findall(r'^Pairs VP([01]): pairs=10000000 reversals=(\d+) max_ticks=(\d+)$',
                             output, re.MULTILINE)
        if [s[0] for s in samples] != ['0', '1']:
            raise ValueError('Missing adjacent counter results')
        for vp, count, worst in samples:
            if bool(int(count)) != bool(int(worst)) or int(count) > 20_000_000:
                raise ValueError('Inconsistent adjacent counter evidence')
            pairs.append(dict(vp=int(vp), reversals=int(count), max_ticks=int(worst)))
    if code == 0:
        if (ordering_failure or any(s['reversals'] for s in pairs)
                or f'PASS: mode=--{mode} ordered_handoffs=499999 ' not in output
                or any(v['peer'] or v['local'] or v['seconds'] <= 0 for v in vps)):
            raise ValueError('Invalid success record')
    elif code != 1 or not (ordering_failure or (pairs and 'morph: Adjacent counter reads failed after mailbox' in output)):
        raise ValueError('Unexpected diagnostic failure')
    row = dict(mode=mode, failed=bool(code), vps=vps)
    if pairs:
        row['pairs'] = pairs
    if mode in GATED:
        row['attempts'] = int(gates[0])
    return row


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--morph', type=pathlib.Path, required=True)
    ap.add_argument('--out', type=pathlib.Path, required=True, help='New local JSONL file')
    ap.add_argument('--rounds', type=int, default=8)
    ap.add_argument('--seed', type=int, default=3481)
    ap.add_argument('--modes', nargs='+', default=MODES,
                    choices=MODES + GATED + ('shared-calibrate', 'stopped', 'resume', 'shared-resume'))
    args = ap.parse_args()
    if not 1 <= args.rounds <= 100 or len(set(args.modes)) != len(args.modes):
        ap.error('Use 1-100 rounds with no duplicate modes')
    exe = args.morph.resolve(strict=True)
    rng = random.Random(args.seed)
    results = collections.defaultdict(list)
    with args.out.open('x', encoding='utf-8') as log:
        for trial in range(1, args.rounds + 1):
            for mode in rng.sample(args.modes, len(args.modes)):
                if available_mib() < 1200:
                    raise SystemExit('Stopped before next probe: less than 1200 MiB available')
                run = subprocess.run([str(exe), 'native-dual-clock', '--' + mode], timeout=13,
                                     creationflags=subprocess.CREATE_NO_WINDOW,
                                     stdin=subprocess.DEVNULL, capture_output=True, text=True)
                try:
                    row = parse(mode, run.stdout + run.stderr, run.returncode)
                except ValueError as exc:
                    raise RuntimeError(f'Round {trial} {mode}: {run.stdout}{run.stderr}') from exc
                print(json.dumps(dict(row, trial=trial, seed=args.seed)), file=log, flush=True)
                results[mode].append(row)
    for mode, rows in results.items():
        print(mode, 'partitions', len(rows), 'rejected', sum('rejected' in r for r in rows),
              'workload_failures', sum(r['failed'] and 'rejected' not in r for r in rows),
              'local_reversal_runs', sum(any(v['local'] for v in r['vps']) for r in rows),
              'peer_reversal_runs', sum(any(v['peer'] for v in r['vps']) for r in rows),
              'max_peer_ticks', max((v['max_peer_ticks'] for r in rows for v in r['vps']), default=None),
              'pair_reversal_runs', sum(any(v['reversals'] for v in r.get('pairs', [])) for r in rows))
    if any(row['failed'] for rows in results.values() for row in rows):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
