"""Fixed disk-only network profiles; no arbitrary QEMU options or host interfaces."""
import argparse
import hashlib
import mmap
from pathlib import Path
import re
import time

MODEL = 'morph-usb-rndis'
NIC = 'morph-ethernet'
BACKEND = 'morph-user'
MODES = ('off', 'isolated', 'nat')
ATTACH_TIMEOUT = 5.0


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def check_package(qemu):
    # Early incompatibility check, not authentication. The normal package
    # manifest, TPM binding and launcher pins are still mandatory.
    with qemu.open('rb') as src, mmap.mmap(src.fileno(), 0, access=mmap.ACCESS_READ) as image:
        for marker in (MODEL, 'x-morph-rndis-ready', 'x-morph-dhcp-ack', 'x-query-network', 'x-query-usernet'):
            require(image.find(marker.encode('ascii') + b'\0') >= 0,
                    'This pinned QEMU lacks the network lab; do not replace a bound package')


def check_network_bundle(qemu, pin):
    """Read-only preflight. No VM, subprocess, Windows device or network access."""
    from verify_dynamic_nvme import verify_guard_package
    from verify_qemu_tpm import arm64

    require(qemu.name == 'qemu-system-aarch64.exe', 'Expected a QEMU ARM64 package')
    require(re.fullmatch(r'[0-9a-f]{64}', pin), 'Expected an independent SHA256SUMS pin')
    verify_guard_package(qemu.parent, pin)
    libraries = [p for p in qemu.parent.iterdir() if p.suffix.lower() == '.dll']
    require(any(p.name.lower() == 'libslirp-0.dll' for p in libraries), 'Missing libslirp runtime')
    for binary in [qemu, *libraries]:
        arm64(binary)
    check_package(qemu)


def guest_mac(identity):
    require(isinstance(identity, str) and re.fullmatch('[0-9a-f]{64}', identity),
            'Invalid VM binding for network adapter')
    # Locally administered unicast, stable for this VM. Do not expose the host MAC.
    suffix = hashlib.sha256(b'MORPH USB network v1\0' + bytes.fromhex(identity)).digest()[:5]
    return '02:' + suffix.hex(':')


def adapter_property(execute, name):
    return execute('qom-get', {'path': '/machine/peripheral/' + NIC, 'property': name})


def observations(execute):
    ready = adapter_property(execute, 'x-morph-rndis-ready')
    ack = adapter_property(execute, 'x-morph-dhcp-ack')
    require(type(ready) is bool and type(ack) is bool, 'Invalid USB Ethernet state')
    return ready, ack


def check_topology(info, mac, restricted):
    require(isinstance(info, dict) and set(info) == {'hubs', 'clients'} and info['hubs'] == [] and
            isinstance(info['clients'], list) and len(info['clients']) == 2,
            'Unexpected network topology')
    nic = {'name': NIC, 'type': 'nic', 'queue-index': 0, 'filters': [],
           'info-str': f'model={MODEL},macaddr={mac}'}
    backend = {'name': BACKEND, 'type': 'user', 'queue-index': 0, 'filters': [],
               'info-str': 'net=10.0.2.0,restrict=' + ('on' if restricted else 'off')}
    expected = [dict(nic, peer=backend), dict(backend, peer=nic)]
    require(info['clients'] in (expected, expected[::-1]) and
            all(type(node['queue-index']) is int for client in info['clients']
                for node in (client, client['peer'])),
            'Expected exactly one USB Ethernet adapter and its user-mode peer')


def attach(qmp, mode, identity, session_deadline):
    """Called only after the boot inventory and dual clock gate have passed."""
    require(mode in MODES, 'Unknown network mode')
    if mode == 'off':
        return
    deadline = min(session_deadline, time.monotonic() + ATTACH_TIMEOUT)

    def execute(name, arguments=None):
        # Bound the entire pause, not just each command's response time.
        remaining = deadline - time.monotonic()
        require(remaining > 0, 'Network attachment deadline expired')
        return qmp(name, arguments, timeout=min(remaining, 1.0))

    mac = guest_mac(identity)
    restricted = mode == 'isolated'
    status = execute('query-status')
    require(isinstance(status, dict) and status.get('running') is True,
            'Cannot attach to a stopped guest')
    execute('stop')
    # The controller owns this pause. On failure it stops the whole session
    # rather than retrying, falling back or resuming a partial configuration.
    status = execute('query-status')
    require(isinstance(status, dict) and status.get('status') == 'paused' and status.get('running') is False,
            'Could not pause for network configuration')
    require(execute('x-query-network') == {'clients': [], 'hubs': []},
            'Network inventory was not empty at boot')
    require(execute('x-query-usernet') == [], 'Unexpected existing user-mode backend')
    execute('netdev_add', {'type': 'user', 'id': BACKEND, 'ipv4': True, 'ipv6': False,
                           'net': '10.0.2.0/24', 'host': '10.0.2.2', 'dns': '10.0.2.3',
                           'dhcpstart': '10.0.2.15', 'restrict': restricted})
    execute('device_add', {'driver': MODEL, 'id': NIC, 'netdev': BACKEND, 'mac': mac})
    check_topology(execute('x-query-network'), mac, restricted)
    for prop, expected in (('netdev', BACKEND), ('mac', mac), ('realized', True), ('attached', True)):
        actual = adapter_property(execute, prop)
        require(type(actual) is type(expected) and actual == expected, 'USB Ethernet readback mismatch')
    require(observations(execute) == (False, False), 'Unexpected guest network state before resume')
    execute('cont')
    status = execute('query-status')
    require(isinstance(status, dict) and status.get('running') is True,
            'Guest did not resume after network attachment')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Read-only network package inventory. Does not launch QEMU.')
    parser.add_argument('--qemu', type=Path, required=True)
    parser.add_argument('--manifest', required=True, help='Independently recorded SHA256SUMS digest')
    options = parser.parse_args()
    check_network_bundle(options.qemu, options.manifest)
    print('ARM64 network package inventory matches pin. No guest or connectivity checks performed.')
