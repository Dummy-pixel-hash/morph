# Compare finalized MORPH desktop captures offline

From the checkout root, pass two **local, finalized, single-boot capture directories** in reference/candidate order. Do not pass a parent directory of restarted boots or a capture the controller is still writing.

```text
python -B tools/compare_desktop.py "captures/reference" "captures/candidate"
python -B -m unittest discover -s tools -p test_compare_desktop.py
```

The second command uses synthetic captures only. The first reads `result.json` (64 KiB limit), `performance.json` when available (1 MiB), and `graphics.json` when declared saved by a native session (8 KiB). It does not scan directories, read screenshots or launcher logs, probe hardware or start a guest. Keep the captures private; the comparison emits only selected aggregates, fixed labels and booleans. Pins are compared locally and never printed. Use ordinary files on a fixed local disk, not links, placeholders or network shares. Do not edit inputs while comparing them. On non-Windows platforms, check for remote mounts yourself.

## Check status before reading the numbers

- **`blocked` (exit 1):** Do not compare for performance. Check the fixed configuration-difference labels and per-side blockers. The report checks recorded display mode, input/stats state, network adapter/mode, clipboard attachment, optical attachment and boot slot, pinned launcher/binding/Setup/engine inputs, and stop method. It requires verified clock/storage guards and native display readiness, no resource pauses, and either a successful operator stop or recorded verified guest shutdown. The same directory cannot stand in for a second run. CPU windows are flagged if the shorter is less than 90% of the longer. Older captures without clipboard state remain blocked, but their network observations can still be reviewed. Other observations are still shown for diagnosis.
- **`partial` (exit 0):** One or more measurements are unavailable or invalid. Read each side's issues; do not compare missing observations as if they were zero. `null` also denotes an empty histogram, such as an input-queue bucket family during an idle run. A genuine recorded zero in a counter or a sampled rate remains zero.
- **`review` (exit 0):** Recorded checks passed. This is not a speedup, pass/fail benchmark or proof of a matched workload. The report deliberately shows the sides separately rather than computing a gain. Invalid command usage exits 2 without echoing arguments.

The capture format does not establish host load, power/thermal state, screenshot viewer mode, screen resolution or visibility, cache state, workload, or the length of each workload phase. Even equal CPU windows may cover different work. Keep these factors and the recorded configuration fixed, use the same stop method, and repeat separate boot, idle and interaction trials. A build/engine or backend change is shown as a mismatch, not silently treated as a matched comparison. See [Performance work on Windows ARM64](performance.md) for the capture counters and their scope.

## Read the comparisons

| Observation | What to check next |
| --- | --- |
| **Controller vs QEMU CPU** | Each rate is process CPU time divided by elapsed wall time (1.0 = one logical core in use), over the recorded sample window. At least two samples are required. The tool recomputes the summary from the recorded samples and rejects discrepancies. Compare the two processes separately; neither rate includes the separate viewer or measures guest CPU or total host virtualization overhead. |
| **Memory** | Compare the whole-session minimum available host RAM separately from the periodic minimum. QEMU working set and private commit are maxima of periodic samples, not peaks measured continuously, and not guest RAM or total host memory use. |
| **Storage** | `min_host_free_mib` is the controller's lowest recorded free space. `guest_allocation_change_bytes` is the final minus initial host allocation for the virtual disk. Zero does not mean there were no guest writes. A `storage-guard-stop` with no disk growth warrants checking other host allocations; it does not identify the cause. |
| **Display** | Native buckets are counts in fixed, inclusive upper bounds (microseconds), then an overflow bucket (`null` bound). Look at preparation and submission time separately from the interval between host submissions. Compare like window visibility and input work. Neither counts nor host submission intervals measure guest FPS, panel scanout or input-to-photon latency. Screenshot mode instead shows host screendump/preparation and QMP input-dispatch p50/p95 with observation counts; these are not interchangeable with native buckets. |
| **DNS / USB** | Enabled runs may include USB attachment/data and DHCP observations, fixed DNS boundary markers and USB control-failure counts. On profiled NAT/NCM runs, compare query-to-adapter and adapter-to-USB buckets separately (milliseconds, then overflow), alongside reply and USB block/batching counts. The buckets cover observed replies only, not timeouts or end-to-end page loads. Inspect counts and comparable request volumes before interpreting a shift. A missing profile is not a zero, a device-qualifier probe alone is not a driver failure, and packet markers or DNS answers do not verify Internet access. |
