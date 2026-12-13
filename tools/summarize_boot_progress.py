"""Summarize observed boot phases, storage activity and host memory from MORPH traces."""
import argparse
import json
from pathlib import Path


def summarize_progress(rows):
    if not rows:
        raise ValueError('No progress samples')
    if any(b['elapsed_s'] <= a['elapsed_s'] for a, b in zip(rows, rows[1:])):
        raise ValueError('Nonmonotonic sample timestamps')
    transitions = []
    phases = {}
    for row in rows:
        phases.setdefault(row['phase'], row['elapsed_s'])
        if not transitions or transitions[-1]['sha256'] != row['sha256']:
            transitions.append({k: row[k] for k in ('elapsed_s', 'phase', 'frame', 'sha256')})
    devices = {}
    for name in ('install', 'private-disk', 'pflash0', 'pflash1'):
        samples = [(r['elapsed_s'], r['blocks'][name]) for r in rows if name in r['blocks']]
        if not samples:
            continue
        active = []
        for (ta, a), (tb, b) in zip(samples, samples[1:]):
            if any(b.get(k, 0) < a.get(k, 0) for k in ('rd_bytes', 'wr_bytes')):
                raise ValueError(f'Nonmonotonic byte counters: {name}')
            if any(b.get(k, 0) > a.get(k, 0) for k in ('rd_bytes', 'wr_bytes')):
                active.append((ta, tb))
        latest = samples[-1][1]
        devices[name] = {'latest': latest, 'active_intervals': len(active),
                         'last_observed_activity_s': active[-1][1] if active else None}
    return {'samples': len(rows), 'observed_until_s': rows[-1]['elapsed_s'],
            'minimum_sampled_host_ram_mib': min(r['host_available_mib'] for r in rows),
            'phase_first_observed_s': phases, 'frame_transitions': transitions,
            'devices': devices,
            'note': 'Sampled cumulative counters, not precise I/O event timestamps. Unchanged frames and counters do not establish a guest stall.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('trace', type=Path)
    args = parser.parse_args()
    data = args.trace.read_text(encoding='utf-8')
    # A live writer may not yet have completed its final line.
    if not data.endswith('\n'):
        data = data.rsplit('\n', 1)[0] if '\n' in data else ''
    print(json.dumps(summarize_progress([json.loads(s) for s in data.splitlines() if s.strip()]), indent=2))
