# Graphics counters: version 1

Statistics are **off by default**. A stats-enabled native view emits one aggregate JSON line on stderr at final release, or from a QEMU process exit notifier when the device has not been unrealized. At process exit the atomic values are sampled individually; the final presenter frame can still be in flight. A kill/crash may produce no line. The outer supervisor owns persistent storage; graphics code writes no file. No pixels, app/window titles, character codes, key counts by type, device serials or per-event logs. QPC is used only when enabled; no telemetry IPC.

Top-level keys: `morph_graphics: 1`, `scope: "host"`, `counters` (object), `bounds_us` (seven upper bounds), `hist` (object). Values are nonnegative counts. The eight buckets are ≤100, ≤500, ≤1000, ≤4000, ≤8333, ≤16667, ≤33333 and >33333 microseconds, applied in order. No wall timestamps or guest-clock subtraction.

| Counter | Meaning |
|---|---|
| frames_requested / frames_received | Visible source polls vs accepted-format pixman surfaces presented to the publisher; receipt is not proof of a new frame |
| frames_changed / frames_presented | Changed master publications (including blank/geometry transitions) vs successful GDI paint or DXGI submission; exposure redraws can count |
| frames_dropped / lock_contention | Publisher try-lock misses. They do not count unknowable guest frames between polls |
| frames_coalesced | Master sequence numbers skipped between snapshots, not GPU scanout losses |
| dirty_regions | Contiguous changed-row bands detected by producer, before renderer promotion |
| bytes_compared / bytes_copied | Nominal bytes offered to memcmp, which can exit early; total bytes copied by both mailbox sides (not imputed memory bus traffic) |
| bytes_uploaded | Bytes offered by D3D texture initialization and updates. Never an estimate of physical bus traffic |
| device_losses / device_recoveries | Removal/reset/hung indications vs successful recreation opens; a subsequent successful present must also be verified |
| mailbox_commit_bytes / snapshot_commit_bytes | Last requested committed high-water prefixes, not OS page-rounded counts |
| gpu_asset_bytes_estimate | Payload estimate: two BGRA client buffers and one BGRA source; no driver overhead, shader allocations, compression or guaranteed residency |
| minimized_us / occluded_us | Separate state durations; overlaps possible, do not sum to infer unique idle time |

Histogram keys: `prepare_us` (host refresh/update, comparison, publish), `input_queue_us` (accepted event enqueue to main-loop delivery; coalesced/discarded events excluded), `present_submit_us` (host presentation work through API return; backend boundaries differ), `present_interval_us` (between successful submissions, includes idle gaps), `init_us` (D3D device/swap-chain initialization). A histogram is bounded, not a trace. Output is **not** guest rendering time, GPU completion or panel display time. On matched workloads compare unique guest-content sequence, observed display time, CPU, memory and tail latency; details and experimental controls are in [the decision record](../research/gpu-acceleration.md).

## Snapshot copy work

The snapshot copies contiguous dirty rows in one `memcpy` per band while holding the mailbox lock. In the 1920×1080 CPU fixture (`tools/test_morph_frame.c`), initial synchronization goes from 1,080 copy calls to one. Coalescing a 720-row pane scroll and a four-row status update goes from 724 calls to two, with the same 5,560,320 bytes copied and the same damage mask. These are copy-call counts, not measured latency or frame rates.
