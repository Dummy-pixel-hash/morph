# Windows ARM64 networking lab (C2 / C1)

**Implementation only.** No live driver binding, lease, DNS, internet access or OOBE progress is established. The existing guarded VM's QEMU was built without libslirp. Its package is part of the disk/firmware/TPM identity. Never replace it, rewrite that identity, or initialize the existing disk again. The network variant needs a separately authorized fixture, qualified offline from the start with its own package pins and original Setup restart evidence.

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

The next evidence needed is offline package and policy validation, followed by a separately authorized isolated guest driver and DHCP trial before considering NAT. Keep the existing VM offline and do not bypass a missing driver or Windows network requirement.
