# Windows ARM64 networking lab (C2 / C1)

**Desktop milestone:** In a later revision 6 trial, the operator loaded the Google homepage over HTTPS in Microsoft Edge inside Windows 11 ARM64. [The desktop report](proof-of-concept.md) separates that observation from the adapter's packet markers. Requests were noticeably slow; latency and reliability are still open issues. Revision 5 acquired a lease over RNDIS but its gateway neighbor was incomplete, the resolver neighbor unreachable and DNS timed out. The original guarded QEMU package did not include libslirp. Its package is part of the disk/firmware/TPM identity. Never replace it in place, hand-edit that identity, or initialize the existing disk again. Use a separately qualified fixture or an explicitly approved [offline engine transition](engine-upgrade.md) with the original Setup evidence.

## Controller policy

`tools/system_boot_lab.py` accepts a fixed `--network` choice. The Rust launcher always starts with `-nic none`. No profile is inferred from the host NIC, environment, package name or a prior session.

| Choice | What it requests |
| --- | --- |
| `off` (default) | No virtual adapter and no user-mode network backend. This is the only option for the ISO installer. |
| `isolated` | A USB Ethernet adapter with restricted libslirp. Local DHCP stays enabled; the DNS proxy is disabled. Intended for examining driver and lease behavior without external connectivity. |
| `nat` | The same adapter with explicit outbound IPv4 NAT and DNS proxying. This is **not** an internet-only firewall. The guest can contact destinations reachable from the host, potentially including LAN, VPN and host interface addresses. |

In the manual lab, `isolated` and `nat` use `--adapter rndis` by default for compatibility. Select `--adapter ncm` for the experimental revision 6 adapter. The [supervised manager](desktop-session.md#start-options) uses only CDC-NCM with NAT when you check **Allow Internet**. Specifying an adapter alone does not grant network access; it is rejected with `off` or ISO Setup. The selection lasts for the bounded disk session, including any admitted cold restarts. Subsequent independent sessions default to off. No physical NIC is assigned. Neither mode configures inbound port forwarding, SMB, a TAP interface, bridging, a host network listener, IPv6 or USB passthrough. The patched user-mode backend disables the host loopback mapping and libslirp's legacy protocol emulation. These controls are not an OS sandbox. Use only trusted guests. NAT can allow Windows to download updates, consume host bandwidth and contact external services. It does not authorize sign-in, activation, acceptance of agreements or changes to the host network.

## Adapter and package

`sp804-dual-network` is an explicit variant of the manual QEMU workflow. It retains the dual clock gate, TPM, guarded storage and optional native display patches. Its build enables libslirp and disables the SMB helper. The packaging step includes runtime DLLs in the existing hash manifest and records the libslirp version and copyright notice. `tools/patch_qemu_network.py` adds a separate `morph-usb-rndis` subclass rather than modifying the normal `usb-net` descriptor. It exposes only QEMU's first (RNDIS) configuration and advertises `USB\Class_EF&SubClass_04&Prot_01` to match the ARM64 model listed in Microsoft's `rndiscmp.inf`. This is a driver candidate, not proof that a particular Windows image includes the driver or will load it. No host INF, driver, physical MAC or certificate is copied to Windows.

### USB enumeration correction (revision 0101)

During the first NAT trial QEMU reported CDC `SET_LINE_CODING` (0x2120), `GET_LINE_CODING` (0xa121) and `SET_CONTROL_LINE_STATE` (0x2122) requests. This suggests a serial-class driver was probing the adapter; it does not identify the guest driver conclusively. The first model changed the device-level class but left interface zero at CDC ACM `02/02/ff`, which also matches the generic USB serial class.

The revised model copies the RNDIS configuration and interface table, advertises `ef/04/01` on the control interface as well as the device, and retains the original CDC data interface and endpoints. It supplies the alternative Microsoft OS 1.0 ID `USB\\MS_COMP_RNDIS&MS_SUBCOMP_5162001` from the ARM64 `rndiscmp.inf` model list. A new `bcdDevice` and stable USB serial prefix distinguish this revision from the earlier cached instance. The VM-derived Ethernet MAC is unchanged. In the second live trial the serial-class requests disappeared, but Windows Setup still could not proceed. The revised adapter rejected `CLEAR_FEATURE(ENDPOINT_HALT)` on bulk OUT `0x02`, interrupt IN `0x81` and bulk IN `0x82`. Neither RNDIS data nor DHCP ACK was observed. Those requests alone do not identify the guest driver or establish the cause of the failure.

### Endpoint handling candidate

The next build accepts the standard zero-length halt clear and two-byte endpoint status query only for those three addresses in the RNDIS configuration. It preserves the USB serial, device revision, MAC, other endpoints and protocol state. An unsupported device-qualifier query on this full-speed-only model is separate from endpoint halt handling. The adapter emits a one-time marker for each RNDIS initialize, query, set or halt command that reaches the dispatcher, without logging command payloads. These markers do not imply successful completion. The synthetic endpoint fixture and static package checks passed; live behavior remains unverified.

## Revision 3 and 4 guest evidence

In the revision 3 NAT trial the previous endpoint clear failures disappeared. The guest issued RNDIS initialize, query and set commands, including after a guest-requested restart. Windows `pnputil` showed a Microsoft **Remote NDIS Compatible Device**, `rndiscmp.inf`, Code 10 (`CM_PROB_FAILED_START`), status `0xC0000001`. This establishes driver selection, not successful startup. The status is generic. Neither data activation nor DHCP ACK was observed. The Setup prompt does not establish a missing driver.

Revision 4 addresses candidate interoperability problems in the MORPH-only OID path. The pinned upstream path rejected a zero-length buffer positioned at the end of a request, including an empty multicast list, and could queue a SET completion before validation. The candidate validates against the declared message length first, uses a 1500-byte maximum Ethernet payload, implements lookahead, returns a four-byte MAC options value, and round-trips multicast lists in six-byte entries. It does not report success for unsupported configuration requests. Whether any of these caused the guest failure is unknown.

`oid_results` reports fixed query/set categories and handler decisions once per category and outcome. An accepted packet filter may be zero (disabled); only the separate data-state observation means the filter was sampled enabled. No raw values or multicast addresses are recorded.

On revision 4 the controller observed a nonzero packet filter and DHCP ACK. Guest diagnostics showed the expected address, on-link subnet, DNS server and default route, but no dynamic ARP entries for the gateway or resolver at the time of inspection. The direct-IP HTTPS command was visible without a result, so it establishes neither success nor failure. A missing neighbor entry alone does not prove packets were dropped by the VM.

## Revision 5: USB framing and passive path markers

The previous bulk OUT path retained a USB termination byte after a packet-aligned RNDIS message. In an offline replay of a 128-byte message with a zero terminator followed by a 104-byte gateway ARP message, revision 4 delivered only the first message and retained 105 bytes. Without the terminator both messages passed. The revision 5 handler delivered both in either case, with no residue. This reproduces a specific interoperability issue; whether the Windows guest exercised that exact sequence is unknown.

The MORPH-only handler now accounts for the 64-byte endpoint size, handles a trailing USB byte separately from RNDIS lengths, bounds message and payload offsets, and drops partial state on reset. The single-packet limit follows the advertised transfer model. The receive path appends a terminator for aligned messages without increasing the RNDIS message or Ethernet payload length.

## Revision 5 guest evidence and the next diagnostic build

Guest `netsh` reported a connected Ethernet interface, MTU 1500 and a preferred DHCP IPv4 address. The neighbor table lacked a usable link-layer address for both the gateway and resolver. The live log recorded `gateway-arp-out`, `gateway-arp-in`, `gateway-arp-read` and DHCP ACK, but no resolver ARP, DNS or TCP markers. The one-time gateway markers do not distinguish a pre-lease probe from resolution after configuration. The controller's polling order is not necessarily the guest's packet order.

The next adapter adds independent `post-dhcp-{gateway,resolver}-{out,in,read}-{matched,unmatched}` markers after the adapter has seen a DHCP ACK. Matched means the local ARP address is within the fixed DHCP pool, the local Ethernet and ARP hardware addresses match the virtual NIC, and, on a reply, the sender hardware address is unicast and matches the Ethernet source. Unmatched can include a legitimate address probe. This records only category bits, not the addresses themselves. It cannot prove that Windows accepted a reply or that separate markers came from the same exchange.

## Revision 6: alternative CDC-NCM adapter

The network build includes `morph-usb-ncm` as a separate USB model. Its communication interface advertises `USB\Class_02&SubClass_0D&Prot_00` and the MS OS compatible ID `WINNCM`, both listed in the inspected Windows ARM64 `usbncm.inf`. This is a driver candidate, not confirmation of binding in the guest. The virtual USB serial differs from RNDIS. The MAC, protected VM identity and fixed libslirp policy do not change with adapter choice. No host driver is copied or installed.

The implementation uses CDC-NCM 1.0 NTB16 without CRC, with full-speed and high-speed USB descriptors. The alternate data interface starts inactive. `x-morph-ncm-ready` means Windows selected data alternate setting 1, not that it has an IP address. Each direction has a separate bounded 16 KiB buffer. Guest submissions may contain up to 16 Ethernet datagrams in a single pointer table. The decoder validates the complete table, bounds and overlap before sending any frame. Host replies still wake the endpoint as soon as the first datagram is ready. If more frames are already queued when a fresh bulk-IN read requests at least the negotiated NTB size, the adapter appends as many as fit (up to 16), without waiting for new arrivals. The block ends with a short packet unless it fills the negotiated buffer exactly. Smaller or partial reads retain the original drain behavior.

Before this change, each inbound frame needed a separate USB completion. When the NIC returned zero for a busy receive slot, QEMU marked it blocked and queued that frame and subsequent libslirp replies; the USB completion cleared backpressure and flushed the queue until the next refusal. An empty IN is NAKed, and the first-frame wakeup lets xHCI retry it. With batching, the full-size IN read flushes already queued frames into the unread block before copying; the completion still flushes again to seed the next block. This reduces completions for qualifying bursts, not the queueing before the read, and does not establish why the desktop trial was slow. A live comparison should count datagrams per NTB and bulk-IN completions as well as DNS, TCP and TLS timings.

Run `python tools/test_ncm_receive.py` with a host C compiler on `PATH` (or pass `--cc PATH`) for the offline receive-path regression. It compiles the production receive, bulk-IN and reset handlers against a synthetic QEMU FIFO, USB endpoint and clock. It checks immediate wakeup, burst batching and the negotiated size limit, split reads, FIFO delivery after reset or rejection, and per-frame and DNS accounting. No QEMU build, VM or network is needed; this does not test Windows driver behavior.

For a separately approved trial, use `--network isolated --adapter ncm` on an eligible package to check `ncm_data_observed` and `dhcp_ack_observed`. Restricted mode is not an internet test. NAT requires its own explicit choice. Failed model checks never select RNDIS as a fallback.

On December 26 the upgraded Windows ARM64 installation ran with `--network nat --adapter ncm`, native D3D11 and focused input. On both the initial boot and the subsequent cold restart, Windows activated the data interface. The adapter observed a DHCP ACK, matching post-lease ARP traffic for both virtual services, and outbound, inbound and USB-read markers for DNS and TCP. Neither boot recorded failed USB controls. No hostname lookup result, HTTP response or OOBE completion was verified.

The first boot ended in a verified guest reset. The restarted session ended under the host RAM safeguard with a 955 MiB minimum. That explains why the VM stopped, not why networking failed.

A subsequent disk-only session reached the Windows desktop. The operator opened Edge and saw the Google homepage at an HTTPS URL. The [aggregate counters](evidence/windows-arm64-desktop.json) show NCM activation, DHCP acknowledgement, post-lease ARP matches and DNS and TCP traffic for this run. Browser success is a separate manual observation. The controller did not record domains, HTTP status, certificate details or network latency. Future trials should time DNS, TCP, TLS and page loading separately and compare them with an equivalent host workload.

## Slow page loads on Windows hosts

A later guest trial showed a failed hostname lookup, followed by resolution and ICMP timeouts. ICMP echo is not a reliable connectivity test through user-mode NAT. Neither a cached answer nor the one-shot DNS and TCP markers measure end-to-end latency.

On the tested Windows build `FD_SETSIZE` is 64. The pinned QEMU main loop puts all libslirp sockets in a single set per direction. Winsock silently omits additional entries, so a busy browser can leave a new socket unpolled. Network builds now poll in nonblocking batches before the same GLib wait. `winsock-multi-batch` in `network_progress.py` means more than one batch was needed, **not** that the prior trial exceeded a set or that DNS is fixed. `tools/test_win_poll.c` simulates readiness after both boundaries without creating sockets.

For an authorized NAT session compare a first and repeat lookup with `nslookup google.com 10.0.2.3` inside the guest. In the guest's PowerShell run `curl.exe -4 -sS -o NUL -m 15 -w 'dns=%{time_namelookup} connect=%{time_connect} tls=%{time_appconnect} first=%{time_starttransfer} status=%{http_code}' https://www.google.com/` and compare with the host. Times are cumulative seconds; do not disable certificate validation or change the host resolver. This is a separate HTTP client, not an Edge benchmark.

### Winsock connect failures

The December 27 desktop session reached a second Winsock batch. This confirms the multi-batch path ran, not that the earlier browser delays were all caused by the socket limit. There is a separate edge case: [libslirp 4.9.8](https://gitlab.freedesktop.org/slirp/libslirp/-/blob/v4.9.8/src/slirp.c) requests `OUT | ERR` for a pending TCP connection. Windows `select` puts a refused connect in `exceptfds`, not `writefds`. MORPH now reports that exception as an error when the socket is not connected, without clearing `SO_ERROR` or misreporting urgent data on an established connection. The default `tools/test_win_poll.c` test uses no sockets. Its optional `--loopback` mode checks refusal and success on an exclusive loopback port owned by the test process. Neither test measures browsing speed.

### Separate DNS delay from USB delivery

On a compatible build, the combination `--network nat --adapter ncm --profile` produces an optional `ncm_profile` in `network_progress.py` output after shutdown. It generates no queries, changes no resolver settings and makes no additional QMP calls. Older packages or missing shutdown lines produce no profile, not zero timings. Only fixed counters and histograms are emitted; no names, addresses, ports, IDs, payloads or timestamps are logged.

- `dns.query_to_adapter` measures the first observed outbound query through arrival of its matching response at the virtual NIC. This includes libslirp, the network, the resolver and any backend queueing. It is **not** a pure DNS-server benchmark.
- `dns.adapter_to_usb` measures from the first DNS reply buffered in each block to completion of that block's USB read. Several replies can share a block. `usb_in` counts completed blocks, multi-frame blocks and datagrams for all inbound traffic.
- Both histograms count virtual-time delays of ≤10, ≤50, ≤250, ≤1,000 and >1,000 ms, excluding VM pauses. Only unfragmented IPv4 UDP between the default lease and virtual resolver is eligible. Encrypted DNS, cached lookups, other leases and TCP DNS aren't measured.
- Correlation uses at most 64 temporary client-port/transaction-ID pairs. Keys are cleared on a match or reset, replaced on overflow, and aged out on the next observation after 30 seconds. Reused keys can be ambiguous. `retired` and `pending_at_exit` are **not** confirmed packet losses. The answer counts only classify response headers, not correctness, resolver acceptance or internet access.

Offline check: `python -B -m unittest discover -s tools -p test_network_progress.py` with Clang or `cc` on PATH compiles the C observer against synthetic frames and checks its actual report in Python.

## Offline DHCP and ARP check

`tools/test_ncm.c` covers ordered bursts at both USB packet sizes, the 16-datagram cap, the negotiated byte limit, and short-transfer padding. It also checks that a rejected append leaves the pending block unchanged.

`tools/test_slirp_dhcp.c` sends a synthetic DHCP DISCOVER and REQUEST directly to an in-memory restricted libslirp stack. It checks the OFFER and ACK independently, then checks the production `morph_dhcp_ack` observer against the real replies, a different client MAC and truncated inputs. It then recreates the stack with the lab's IPv4 NAT settings and submits synthetic gateway and resolver ARP requests through the production RNDIS OUT helper with stubbed USB and queue interfaces. The test checks both libslirp replies, including the second request after a padded transfer. It also runs synthetic DHCP and post-lease gateway/resolver ARP through the CDC-NCM codec with 64- and 512-byte USB packet sizes. It sends no routable IP packets in NAT mode. Unexpected poll socket registration fails the test. This does not test Windows, the actual USB controller, DNS forwarding or internet access.

In the Windows CLANGARM64 development shell, with libslirp 4.9+ available through pkgconf:

```bash
clang -std=c11 -Wall -Wextra -Werror tools/test_ncm.c -o target/ncm-test.exe
timeout 15 ./target/ncm-test.exe
clang -std=c11 -Wall -Wextra -Werror tools/test_slirp_dhcp.c \
  $(pkgconf --cflags --libs slirp) -lws2_32 -o target/dhcp-test.exe
timeout 15 ./target/dhcp-test.exe
```

The local checks with libslirp 4.9.8 and the lab subnet passed. Network build variants also run this fixture and the USB endpoint/descriptor checks before compiling QEMU.

## Read-only package preflight

Before provisioning any fixture, an operator can inspect the package without executing it:

```powershell
py -3.14 -B tools/system_network.py --qemu <package>\qemu-system-aarch64.exe --manifest <independent-SHA256SUMS-pin> --adapter ncm
```

This checks the pinned inventory, hashes, native ARM64 PE headers, packaged `libslirp-0.dll` and model/QMP markers. The markers are not proof of functionality. Record the digest from a trusted build, not by hashing a package you are about to trust. This command does not open a VM or change its binding.

## Admission and observation

1. A network request requires a disk-only handoff. A read-only package compatibility check rejects binaries without the expected model and QMP markers before starting the VM. These markers are not a trust check; the regular hash, binding, TPM, storage and resource checks still apply.
2. After the boot inventory and clock gate, the controller pauses a running guest before accepting input. It requires an empty virtual network, adds exactly one user-mode backend and one USB NIC, checks both peer directions, filters, MAC, realization and USB attachment, then confirms the guest resumed. The sequence has a five-second QMP budget bounded by the session deadline. A failed request must stop the session, not silently fall back to a different NIC or a more permissive network.
3. The private IPv4 subnet is `10.0.2.0/24`, with gateway `.2`, DNS `.3` when enabled and DHCP leases starting at `.15`. The locally administered unicast MAC is derived from the VM binding and remains stable across cold boots. The controller does not store packets, DNS names or connection tables.
4. The result fields `network_mode`, `network_adapter` and `network_attached` describe the request and completed QEMU attachment. Older captures without an adapter field are treated as RNDIS. `rndis_data_observed` records an active RNDIS packet filter; `ncm_data_observed` records an active NCM data interface. `dhcp_ack_observed` records whether a DHCPv4 acknowledgement for this adapter reached its inbound buffer. The compatible viewer shows these milestones, not a claim of internet access. The controller samples the two read-only properties every two seconds until it observes an ACK. It can miss brief RNDIS transitions. No automated network probes are sent.

`tools/morph_dhcp.inc` examines only untagged, unfragmented IPv4 UDP server replies for the configured MAC. The observer retains a single boolean for the life of the adapter. It does not retain a lease, packet bytes, addresses or timestamps. An ACK is neither proof of a configured Windows IP address nor proof of successful DNS or internet routing.

## Diagnosing a network boot without screenshots

Network-enabled runs add `network_progress` to each boot's `result.json`. The controller also prints each observed RNDIS request type once during polling. To summarize one completed capture, including an older capture without the embedded summary:

```powershell
py -3.14 -B tools/network_progress.py <capture-directory>
```

The command reads only the selected result and launcher log. It returns fixed labels and counts, never raw log lines. The stage is the strongest evidence observed, **not** a current link indication. Request markers are available only from revision 3 onward. The `requests` list records first occurrences, including `halt`; it is not a complete timeline. An empty list on an old build says nothing about which commands Windows attempted.

| Observation | What to examine next |
| --- | --- |
| `attachment-not-confirmed` | Controller admission, package and QMP inventory; do not assume a driver problem. |
| `adapter-attached-only` | USB enumeration and driver selection. Serial control failures and endpoint clears are counted separately from device-qualifier probes. |
| `initialize-requested`, `query-requested`, `set-requested` | The USB command reached the dispatcher. Check for a later data-enabled observation; the request is not a successful reply. |
| `data-enabled-no-ack-observed` | The RNDIS filter or NCM data interface was sampled active. Check DHCP and delivery to the virtual adapter separately. |
| `dhcp-ack-observed` | Check Windows address configuration, DNS and routing. The observer cannot establish any of them. |

For revision 5, `data_path` includes at most one marker per category and direction. `gateway-arp` and `resolver-arp` refer only to the two virtual services. `dns` means UDP to or from the virtual DNS port; `tcp` means an IPv4 TCP packet. `out` means offered to the backend, `in` means buffered by the adapter, and `read` means copied into USB IN requests. These are independent milestones, not matched request/response pairs or proof of guest receipt. `framing-padding` and `framing-discard` indicate that a terminator or invalid transfer was observed. Live controller output continues to report these events after DHCP without additional QMP requests. Older captures have no data-path markers.

`internet_verified` stays null: no external connectivity probe runs. A successful attachment alone is insufficient. Do not bypass a missing driver or Windows network requirement.
