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


def parse(mode, output, code):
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
    if code == 0:
        if (f'PASS: mode=--{mode} ordered_handoffs=499999 ' not in output
                or any(v['peer'] or v['local'] or v['seconds'] <= 0 for v in vps)):
            raise ValueError('Invalid success record')
    elif code != 1 or 'morph: Dual-clock ordering or duration failure' not in output:
        raise ValueError('Unexpected diagnostic failure')
    return dict(mode=mode, failed=bool(code), vps=vps)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--morph', type=pathlib.Path, required=True)
    ap.add_argument('--out', type=pathlib.Path, required=True, help='New local JSONL file')
    ap.add_argument('--rounds', type=int, default=8)
    ap.add_argument('--seed', type=int, default=3481)
    ap.add_argument('--modes', nargs='+', default=MODES,
                    choices=MODES + ('shared-calibrate', 'stopped', 'resume', 'shared-resume'))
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
        print(mode, 'runs', len(rows), 'failed', sum(r['failed'] for r in rows),
              'local_reversal_runs', sum(any(v['local'] for v in r['vps']) for r in rows),
              'peer_reversal_runs', sum(any(v['peer'] for v in r['vps']) for r in rows),
              'max_peer_ticks', max(v['max_peer_ticks'] for r in rows for v in r['vps']))
    if any(row['failed'] for rows in results.values() for row in rows):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
