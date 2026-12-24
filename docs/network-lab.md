# Windows ARM64 networking lab (C2 / C1)

**First NAT trial:** the controller confirmed attachment of the user-mode backend and the virtual adapter on a live ARM64 guest. No RNDIS data state or DHCP acknowledgement was observed, and Windows Setup could not advance. The original guarded QEMU package did not include libslirp. Its package is part of the disk/firmware/TPM identity. Never replace it in place, hand-edit that identity, or initialize the existing disk again. Use a separately qualified fixture or an explicitly approved [offline engine transition](engine-upgrade.md) with the original Setup evidence.

## Controller policy

`tools/system_boot_lab.py` accepts a fixed `--network` choice. The Rust launcher always starts with `-nic none`. No profile is inferred from the host NIC, environment, package name or a prior session.

| Choice | What it requests |
| --- | --- |
| `off` (default) | No virtual adapter and no user-mode network backend. This is the only option for the ISO installer. |
| `isolated` | A USB Ethernet adapter with restricted libslirp. Local DHCP stays enabled; the DNS proxy is disabled. Intended for examining driver and lease behavior without external connectivity. |
| `nat` | The same adapter with explicit outbound IPv4 NAT and DNS proxying. This is **not** an internet-only firewall. The guest can contact destinations reachable from the host, potentially including LAN, VPN and host interface addresses. |

The selection lasts for the bounded disk session, including any admitted cold restarts. Subsequent independent sessions default to off. No physical NIC is assigned. Neither mode configures inbound port forwarding, SMB, a TAP interface, bridging, a host network listener, IPv6 or USB passthrough. The patched user-mode backend disables the host loopback mapping and libslirp's legacy protocol emulation. These controls are not an OS sandbox. Use only trusted guests. NAT can allow Windows to download updates, consume host bandwidth and contact external services. It does not authorize sign-in, activation, acceptance of agreements or changes to the host network.

## Adapter and package

`sp804-dual-network` is an explicit variant of the manual QEMU workflow. It retains the dual clock gate, TPM, guarded storage and optional native display patches. Its build enables libslirp and disables the SMB helper. The packaging step includes runtime DLLs in the existing hash manifest and records the libslirp version and copyright notice. `tools/patch_qemu_network.py` adds a separate `morph-usb-rndis` subclass rather than modifying the normal `usb-net` descriptor. It exposes only QEMU's first (RNDIS) configuration and advertises `USB\Class_EF&SubClass_04&Prot_01` to match the ARM64 model listed in Microsoft's `rndiscmp.inf`. This is a driver candidate, not proof that a particular Windows image includes the driver or will load it. No host INF, driver, physical MAC or certificate is copied to Windows.

### USB enumeration correction (revision 0101)

During the first NAT trial QEMU reported CDC `SET_LINE_CODING` (0x2120), `GET_LINE_CODING` (0xa121) and `SET_CONTROL_LINE_STATE` (0x2122) requests. This suggests a serial-class driver was probing the adapter; it does not identify the guest driver conclusively. The first model changed the device-level class but left interface zero at CDC ACM `02/02/ff`, which also matches the generic USB serial class.

The revised model copies the RNDIS configuration and interface table, advertises `ef/04/01` on the control interface as well as the device, and retains the original CDC data interface and endpoints. It supplies the alternative Microsoft OS 1.0 ID `USB\\MS_COMP_RNDIS&MS_SUBCOMP_5162001` from the ARM64 `rndiscmp.inf` model list. A new `bcdDevice` and stable USB serial prefix distinguish this revision from the earlier cached instance. The VM-derived Ethernet MAC is unchanged. In the second live trial the serial-class requests disappeared, but Windows Setup still could not proceed. The revised adapter rejected `CLEAR_FEATURE(ENDPOINT_HALT)` on bulk OUT `0x02`, interrupt IN `0x81` and bulk IN `0x82`. Neither RNDIS data nor DHCP ACK was observed. Those requests alone do not identify the guest driver or establish the cause of the failure.

### Endpoint handling candidate

The next build accepts the standard zero-length halt clear and two-byte endpoint status query only for those three addresses in the RNDIS configuration. It preserves the USB serial, device revision, MAC, other endpoints and protocol state. An unsupported device-qualifier query on this full-speed-only model is separate from endpoint halt handling. The adapter emits a one-time marker for each RNDIS initialize, query, set or halt command that reaches the dispatcher, without logging command payloads. These markers do not imply successful completion. The synthetic endpoint fixture and static package checks passed; live behavior remains unverified.

## Revision 3 guest evidence and revision 4 candidate

In the revision 3 NAT trial the previous endpoint clear failures disappeared. The guest issued RNDIS initialize, query and set commands, including after a guest-requested restart. Windows `pnputil` showed a Microsoft **Remote NDIS Compatible Device**, `rndiscmp.inf`, Code 10 (`CM_PROB_FAILED_START`), status `0xC0000001`. This establishes driver selection, not successful startup. The status is generic. Neither data activation nor DHCP ACK was observed. The Setup prompt does not establish a missing driver.

Revision 4 addresses candidate interoperability problems in the MORPH-only OID path. The pinned upstream path rejected a zero-length buffer positioned at the end of a request, including an empty multicast list, and could queue a SET completion before validation. The candidate validates against the declared message length first, uses a 1500-byte maximum Ethernet payload, implements lookahead, returns a four-byte MAC options value, and round-trips multicast lists in six-byte entries. It does not report success for unsupported configuration requests. Whether any of these caused the guest failure is unknown.

`oid_results` reports fixed query/set categories and handler decisions once per category and outcome. An accepted packet filter may be zero (disabled); only the separate data-state observation means the filter was sampled enabled. No raw values or multicast addresses are recorded. The candidate requires an approved engine change and live driver check before any claim of a fix.

## Offline DHCP check

`tools/test_slirp_dhcp.c` sends a synthetic DHCP DISCOVER and REQUEST directly to an in-memory restricted libslirp stack. It checks the OFFER and ACK independently, then checks the production `morph_dhcp_ack` observer against the real replies, a different client MAC and truncated inputs. The fixture has no guest, physical NIC or network peer; DNS and IPv6 are disabled and unexpected poll socket registration fails the test. It does not test Windows, the USB transport, DNS forwarding or internet access.

In the Windows CLANGARM64 development shell, with libslirp 4.9+ available through pkgconf:

```bash
clang -std=c11 -Wall -Wextra -Werror tools/test_slirp_dhcp.c \
  $(pkgconf --cflags --libs slirp) -lws2_32 -o target/dhcp-test.exe
timeout 15 ./target/dhcp-test.exe
```

The local check with the revision 3 package's libslirp 4.9.8 and the lab subnet passed. Network build variants also run this fixture and the USB endpoint/descriptor checks before compiling QEMU.

## Read-only package preflight

Before provisioning any fixture, an operator can inspect the package without executing it:

```powershell
py -3.14 -B tools/system_network.py --qemu <package>\qemu-system-aarch64.exe --manifest <independent-SHA256SUMS-pin>
```

This checks the pinned inventory, hashes, native ARM64 PE headers, packaged `libslirp-0.dll` and model/QMP markers. The markers are not proof of functionality. Record the digest from a trusted build, not by hashing a package you are about to trust. This command does not open a VM or change its binding.

## Admission and observation

1. A network request requires a disk-only handoff. A read-only package compatibility check rejects binaries without the expected model and QMP markers before starting the VM. These markers are not a trust check; the regular hash, binding, TPM, storage and resource checks still apply.
2. After the boot inventory and clock gate, the controller pauses a running guest before accepting input. It requires an empty virtual network, adds exactly one user-mode backend and one USB NIC, checks both peer directions, filters, MAC, realization and USB attachment, then confirms the guest resumed. The sequence has a five-second QMP budget bounded by the session deadline. A failed request must stop the session, not silently fall back to a different NIC or a more permissive network.
3. The private IPv4 subnet is `10.0.2.0/24`, with gateway `.2`, DNS `.3` when enabled and DHCP leases starting at `.15`. The locally administered unicast MAC is derived from the VM binding and remains stable across cold boots. The controller does not store packets, DNS names or connection tables.
4. The result fields `network_mode` and `network_attached` describe the requested network and completed QEMU attachment. `rndis_data_observed` records whether the controller sampled an active RNDIS packet filter. `dhcp_ack_observed` records whether a DHCPv4 acknowledgement for this adapter reached its inbound buffer. The compatible viewer shows these milestones, not a claim of internet access. The controller samples the two read-only properties every two seconds until it observes an ACK. It can miss brief RNDIS transitions. No automated network probes are sent.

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
| `data-enabled-no-ack-observed` | The filter was sampled active. Check DHCP and delivery to the virtual adapter separately. |
| `dhcp-ack-observed` | Check Windows address configuration, DNS and routing. The observer cannot establish any of them. |

`internet_verified` stays null: no external connectivity probe runs. A successful attachment alone is insufficient. Do not bypass a missing driver or Windows network requirement.
