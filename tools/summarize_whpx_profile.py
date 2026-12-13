"""Validate and summarize bounded MORPH_WHPX_PROFILE records from QEMU stderr."""
import argparse
import json
import pathlib

SCALARS = ("cpu", "window_us", "calls", "mmio", "canceled", "reset", "other",
           "run_us", "mmio_run_us", "handle_us", "max_run_us",
           "max_mmio_run_us", "max_handle_us")
VECTORS = ("mmio_run_hist", "read", "write")
REGIONS = ("gic", "platform", "pci_mmio", "pci_ecam", "other")
BUCKETS = ("under_100us", "100us_to_1ms", "1_to_10ms", "10_to_100ms", "100ms_plus")


def parse(line):
    if not line.startswith("MORPH_WHPX_PROFILE "):
        return None
    fields = dict(field.split("=", 1) for field in line.split()[1:])
    if set(fields) != set(SCALARS + VECTORS):
        raise ValueError(f"Unexpected profile fields: {fields.keys()}")
    row = {key: int(fields[key]) for key in SCALARS}
    row.update({key: [int(n) for n in fields[key].split(",")] for key in VECTORS})
    if (any(row[k] < 0 for k in SCALARS)
            or any(len(row[k]) != 5 or any(n < 0 for n in row[k]) for k in VECTORS)
            or row["window_us"] < 5_000_000
            or row["calls"] != sum(row[k] for k in ("mmio", "canceled", "reset", "other"))
            or row["mmio"] != sum(row["mmio_run_hist"])
            or row["mmio"] != sum(row["read"]) + sum(row["write"])
            or row["mmio_run_us"] > row["run_us"]
            or row["max_mmio_run_us"] > row["max_run_us"]):
        raise ValueError(f"Inconsistent profile record: {row}")
    return row


def summarize(rows):
    if not rows:
        raise ValueError("No valid WHPX profile records")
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
        total["regions"] = {
            name: {"reads": sum(r["read"][i] for r in windows),
                   "writes": sum(r["write"][i] for r in windows)}
            for i, name in enumerate(REGIONS)}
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
