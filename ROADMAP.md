# MORPH roadmap

The goal is a desktop VM that a Windows-on-ARM developer can set up, inspect and run on a Snapdragon PC. These are engineering priorities, not release dates or compatibility promises. The [desktop record](docs/proof-of-concept.md) describes one configuration.

| Area | Implemented or observed | What would count as progress |
| --- | --- | --- |
| Getting started | Offline launcher build and network codec demo. Full VM inputs are separate. | Rebuild a matched set from a clean checkout. Document exact toolchain, trusted pins, reference preparation and output layout; have a second operator reproduce it on a disposable fixture. |
| Boot and state | Disk-only Windows boot, sparse NVMe, encrypted software TPM state and controlled guest-requested cold restarts. Secure Boot enforced in WinPE. | Repeat the handoff and bounded restart path across builds. Record clock retries, guard stops and failures as well as successes. |
| Responsiveness | [Host counters](docs/graphics/performance.md) and [timer controls](docs/whp-timer-reproducer.md). Interaction can lag. | Collect independent hardware reports. Compare the same workload with and without profiling, separating guest progress, host memory pressure, storage, input and frame pacing. |
| Networking | Experimental CDC-NCM with opt-in IPv4 NAT. Edge loaded a page; lookups can fail. [DNS and USB timing counters](docs/network-lab.md#separate-dns-delay-from-usb-delivery) have synthetic coverage. | Compare guest DNS, TCP, TLS and page load times with the host. Repeat after cold boots before claiming a fix. Keep offline as the default. |
| Display | 800×600 guest, host GDI or D3D11, focused input and fullscreen scaling. | Qualify [widescreen firmware](docs/graphics/widescreen.md) on fresh state and verify actual guest pixels. Evaluate a signed ARM64 display driver separately from [guest 3D research](docs/research/gpu-acceleration.md). |
| Integration | Read-only inventory, [supervised offline Start](docs/desktop-session.md) for a reviewed desktop, and consent-based text sharing tested with synthetic peers. | Validate Start, cancellation, guest shutdown and clipboard reconnection on a disposable guest before recommending them. |

## First contributions

- Run the [codec demo](README.md#offline-demo) on another compiler, or add a small synthetic boundary case.
- Review a [lab prerequisite](docs/launcher-reference.md#what-a-clone-does-not-contain) from a clean checkout. Report the first missing input without substituting files.
- With suitable hardware and permission, [compare the timer controls](CONTRIBUTING.md#compare-arm64-timer-behavior). A result without the slowdown matters too.

Binary distribution, a consumer installer, GPU passthrough and a certified isolation boundary are not deliverables of this source milestone. Review [security limits](docs/security.md) and distribution obligations before proposing a package.
