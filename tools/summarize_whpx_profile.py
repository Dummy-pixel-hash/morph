"""Validate and summarize bounded MORPH_WHPX_PROFILE records from QEMU stderr."""
import argparse
import json
import pathlib

SCALARS = ("cpu", "window_us", "calls", "mmio", "canceled", "reset", "other",
           "run_us", "mmio_run_us", "handle_us", "max_run_us",
           "max_mmio_run_us", "max_handle_us")
VECTORS = ("mmio_run_hist", "read", "write")
TIMING = ("mmio_handle_us", "max_mmio_handle_us", "runtime_valid", "vp_runtime_100ns", "hv_runtime_100ns")
HIST = "mmio_handle_hist"
REGIONAL = ("mmio_region_run_ge_10ms", "mmio_region_handle_ge_10ms")
REGIONS = ("gic", "platform", "pci_mmio", "pci_ecam", "other")
# The newer vectors keep the old index order, but split SP804 out of platform.
SPLIT_REGIONS = ("gic", "platform_other", "pci_mmio", "pci_ecam", "other", "sp804")
BUCKETS = ("under_100us", "100us_to_1ms", "1_to_10ms", "10_to_100ms", "100ms_plus")


def parse(line):
    if not line.startswith("MORPH_WHPX_PROFILE "):
        return None
    tokens = line.split()[1:]
    fields = dict(field.split("=", 1) for field in tokens)
    regional = any(k in fields for k in REGIONAL)
    extended = HIST in fields or regional
    scalars = SCALARS + TIMING if extended else SCALARS
    vectors = VECTORS + (HIST,) if extended else VECTORS
    if regional:
        vectors += REGIONAL
    if len(fields) != len(tokens) or set(fields) != set(scalars + vectors):
        raise ValueError('Unexpected or duplicate profile fields')
    row = {key: int(fields[key]) for key in scalars}
    row.update({key: [int(n) for n in fields[key].split(",")] for key in vectors})
    region_count = len(SPLIT_REGIONS if regional else REGIONS)
    if (any(row[k] < 0 for k in scalars)
            or any(len(row[k]) != (len(BUCKETS) if k in ("mmio_run_hist", HIST) else region_count)
                   or any(n < 0 for n in row[k]) for k in vectors)
            or row["window_us"] < 5_000_000
            or row["calls"] != sum(row[k] for k in ("mmio", "canceled", "reset", "other"))
            or row["mmio"] != sum(row["mmio_run_hist"])
            or row["mmio"] != sum(row["read"]) + sum(row["write"])
            or row["mmio_run_us"] > row["run_us"]
            or row["max_mmio_run_us"] > row["max_run_us"]):
        raise ValueError(f"Inconsistent profile record: {row}")
    if extended and (row['mmio'] != sum(row[HIST])
                     or row['mmio_handle_us'] > row['handle_us']
                     or row['max_mmio_handle_us'] > min(row['mmio_handle_us'], row['max_handle_us'])
                     or row['runtime_valid'] not in (0, 1)
                     or not row['runtime_valid'] and (row['vp_runtime_100ns'] or row['hv_runtime_100ns'])):
        raise ValueError('Inconsistent MMIO handling or VP runtime counters')
    if regional:
        accesses = [r + w for r, w in zip(row['read'], row['write'])]
        for key, hist in zip(REGIONAL, ('mmio_run_hist', HIST)):
            if (sum(row[key]) != sum(row[hist][3:])
                    or any(n > count for n, count in zip(row[key], accesses))):
                raise ValueError(f'Inconsistent regional MMIO counters: {key}')
    return row


def runtime_summary(windows):
    valid = [r for r in windows if r['runtime_valid']]
    vp = sum(r['vp_runtime_100ns'] for r in valid)
    hv = sum(r['hv_runtime_100ns'] for r in valid)
    return {'valid_windows': len(valid), 'missing_windows': len(windows) - len(valid),
            'covered_window_us': sum(r['window_us'] for r in valid),
            'vp_runtime_us': vp / 10 if valid else None,
            'hv_runtime_us': hv / 10 if valid else None}


def summarize(rows):
    if not rows:
        raise ValueError("No valid WHPX profile records")
    if any((HIST in r) != (HIST in rows[0]) for r in rows):
        raise ValueError('Do not mix legacy and extended profile records')
    regional = REGIONAL[0] in rows[0]
    if any((REGIONAL[0] in r) != regional for r in rows):
        raise ValueError('Do not mix profile records with and without regional timing')
    result = {}
    for cpu in sorted({row["cpu"] for row in rows}):
        windows = [r for r in rows if r["cpu"] == cpu]
        total = {k: sum(r[k] for r in windows)
                 for k in SCALARS if k not in ("cpu", "max_run_us", "max_mmio_run_us", "max_handle_us")}
        total.update({k: max(r[k] for r in windows)
                      for k in ("max_run_us", "max_mmio_run_us", "max_handle_us")})
        hist = [sum(r["mmio_run_hist"][i] for r in windows) for i in range(5)]
        total["mmio_run_hist"] = dict(zip(BUCKETS, hist))
        total["mmio_runs_10ms_or_more"] = sum(hist[3:])
        if HIST in windows[0]:
            handling = [sum(r[HIST][i] for r in windows) for i in range(5)]
            total[HIST] = dict(zip(BUCKETS, handling))
            total['mmio_handles_10ms_or_more'] = sum(handling[3:])
            total['mmio_handle_us'] = sum(r['mmio_handle_us'] for r in windows)
            total['max_mmio_handle_us'] = max(r['max_mmio_handle_us'] for r in windows)
            total['runtime'] = runtime_summary(windows)
        total["regions"] = {}
        for i, name in enumerate(SPLIT_REGIONS if regional else REGIONS):
            counts = {"reads": sum(r["read"][i] for r in windows),
                      "writes": sum(r["write"][i] for r in windows)}
            if regional:
                for key, label in zip(REGIONAL, ("runs_10ms_or_more", "handles_10ms_or_more")):
                    counts[label] = sum(r[key][i] for r in windows)
            total["regions"][name] = counts
        total["windows"] = len(windows)
        total["mmio_per_second"] = round(total["mmio"] * 1_000_000 / total["window_us"], 2)
        result[str(cpu)] = total
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=pathlib.Path)
    parser.add_argument("--json-out", type=pathlib.Path)
    args = parser.parse_args()
    rows = [row for line in args.log.read_text(encoding="utf-8", errors="replace").splitlines()
            if (row := parse(line)) is not None]
    report = {"note": "WHvRun duration includes guest execution, not just exit handling; CPU windows are not wall-clock additive.",
              "per_cpu": summarize(rows)}
    output = json.dumps(report, indent=2)
    print(output)
    if args.json_out:
        with args.json_out.open("x", encoding="utf-8") as stream:
            stream.write(output + "\n")
