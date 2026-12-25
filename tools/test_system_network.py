"""Offline network policy checks. Fake QMP only: no executable, guest or socket."""
import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import system_boot_lab as lab
import system_network as network
import system_view


IDENTITY = 'a' * 64


def topology(mac, restricted, model='morph-usb-rndis'):
    nic = {'name': 'morph-ethernet', 'type': 'nic', 'queue-index': 0, 'filters': [],
           'info-str': f'model={model},macaddr={mac}'}
    backend = {'name': 'morph-user', 'type': 'user', 'queue-index': 0, 'filters': [],
               'info-str': 'net=10.0.2.0,restrict=' + ('on' if restricted else 'off')}
    return {'hubs': [], 'clients': [dict(backend, peer=nic), dict(nic, peer=backend)]}


class NetworkPolicyTests(unittest.TestCase):
    def test_default_does_not_issue_qmp(self):
        qmp = Mock()
        network.attach(qmp, 'off', None, 0)
        for value in (None, 'bridge', 'tap', 'nat,hostfwd=tcp::1234-:22'):
            with self.assertRaises(RuntimeError):
                network.attach(qmp, value, IDENTITY, 0)
        qmp.assert_not_called()

    def test_no_install_media_or_implicit_handoff(self):
        args = SimpleNamespace(iso=Path('installer.iso'), native_view=False,
                               native_input=False, handoff=None, network='nat')
        with patch.object(lab, 'boot_once') as start:
            for iso in (Path('installer.iso'), None):
                args.iso = iso
                with self.assertRaisesRegex(RuntimeError, 'disk-only'):
                    lab.run(args)
            start.assert_not_called()

    def test_ncm_never_enables_network_or_falls_back_to_rndis(self):
        args = SimpleNamespace(iso=None, native_view=False, native_input=False, handoff=Path('result.json'),
                               network='off', adapter='ncm')
        with self.assertRaisesRegex(RuntimeError, 'explicit network'):
            lab.run(args)
        for invalid in ('', 'tap', 'ncm,hostfwd=', 'usb-net', None):
            qmp = Mock()
            with self.assertRaisesRegex(RuntimeError, 'Unknown USB'):
                network.attach(qmp, 'nat', IDENTITY, 101, invalid)
            qmp.assert_not_called()
        with patch.object(network.time, 'monotonic', return_value=100):
            qmp = Mock(side_effect=self.replies())
            with self.assertRaisesRegex(RuntimeError, 'USB Ethernet adapter'):
                network.attach(qmp, 'isolated', IDENTITY, 101, 'ncm')
            self.assertNotIn('cont', [call.args[0] for call in qmp.call_args_list])
            for mode in ('isolated', 'nat'):
                replies = self.replies(mode == 'isolated')
                replies[7] = topology(network.guest_mac(IDENTITY), mode == 'isolated', 'morph-usb-ncm')
                qmp = Mock(side_effect=replies)
                network.attach(qmp, mode, IDENTITY, 101, 'ncm')
                calls = qmp.call_args_list
                self.assertEqual(calls[6].args[1]['driver'], 'morph-usb-ncm')
                self.assertEqual(calls[12].args[1]['property'], 'x-morph-ncm-ready')
                self.assertEqual(calls[13].args[1]['property'], 'x-morph-dhcp-ack')
                self.assertEqual(calls[14].args[0], 'cont')

    def test_identity_derived_unicast_mac(self):
        mac = network.guest_mac(IDENTITY)
        self.assertRegex(mac, r'^02(:[0-9a-f]{2}){5}$')
        self.assertEqual(network.guest_mac(IDENTITY), mac)
        self.assertNotEqual(network.guest_mac('b' * 64), mac)
        for identity in (None, '', 'x' * 64, IDENTITY.upper(), IDENTITY + '\n'):
            with self.assertRaises(RuntimeError):
                network.guest_mac(identity)

    def test_reject_legacy_package_markers_before_launch(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / 'synthetic.bin'
            markers = [b'morph-usb-rndis', b'x-morph-rndis-ready', b'x-morph-dhcp-ack',
                       b'x-query-network', b'x-query-usernet']
            image.write_bytes(b'\0'.join(markers) + b'\0')
            network.check_package(image)
            with self.assertRaisesRegex(RuntimeError, 'lacks'):
                network.check_package(image, 'ncm')
            image.write_bytes(image.read_bytes() + b'morph-usb-ncm\0x-morph-ncm-ready\0')
            network.check_package(image, 'ncm')
            for omitted in markers:
                image.write_bytes(b'\0'.join(m for m in markers if m != omitted) + b'\0')
                with self.assertRaisesRegex(RuntimeError, 'pinned QEMU'):
                    network.check_package(image)

    def test_bundle_requires_pinned_arm64_runtime_and_no_extra_binaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            qemu = root/'qemu-system-aarch64.exe'
            slirp = root/'libslirp-0.dll'
            header = b'MZ' + bytes(58) + (64).to_bytes(4, 'little') + b'PE\0\0\x64\xaa'
            qemu.write_bytes(header + b'morph-usb-rndis\0x-morph-rndis-ready\0x-morph-dhcp-ack\0'
                             b'x-query-network\0x-query-usernet\0')

            def manifest(files):
                data = ''.join(f'{hashlib.sha256(f.read_bytes()).hexdigest()} *{f.name}\n'
                               for f in files).encode('ascii')
                (root/'SHA256SUMS').write_bytes(data)
                return hashlib.sha256(data).hexdigest()

            with self.assertRaisesRegex(RuntimeError, 'Missing libslirp'):
                network.check_network_bundle(qemu, manifest([qemu]))
            slirp.write_bytes(header[:-2] + b'\x64\x86')
            with self.assertRaisesRegex(ValueError, 'ARM64'):
                network.check_network_bundle(qemu, manifest([qemu, slirp]))
            slirp.write_bytes(header)
            pin = manifest([qemu, slirp])
            network.check_network_bundle(qemu, pin)
            with self.assertRaises(ValueError):
                network.check_network_bundle(qemu, 'f' * 64)
            (root/'extra.dll').write_bytes(header)
            with self.assertRaises(ValueError):
                network.check_network_bundle(qemu, pin)

    def test_inventory_rejects_extra_devices_filters_and_wrong_mode(self):
        mac = network.guest_mac(IDENTITY)
        for restricted in (True, False):
            info = topology(mac, restricted)
            network.check_topology(info, mac, restricted)
            info['clients'].reverse()
            network.check_topology(info, mac, restricted)
            for wrong in [None, {}, dict(info, hubs=[{}]), dict(info, clients=info['clients'] * 2),
                          topology(mac, not restricted), topology('02:00:00:00:00:00', restricted)]:
                with self.assertRaises(RuntimeError):
                    network.check_topology(wrong, mac, restricted)
            for key, bad in [('queue-index', False), ('filters', [{}]), ('type', 'tap'), ('name', 'other')]:
                wrong = topology(mac, restricted)
                wrong['clients'][0]['peer'][key] = bad
                with self.assertRaises(RuntimeError):
                    network.check_topology(wrong, mac, restricted)

    def replies(self, restricted=True):
        mac = network.guest_mac(IDENTITY)
        return [dict(running=True), {}, dict(status='paused', running=False),
                dict(hubs=[], clients=[]), [], {}, {}, topology(mac, restricted),
                'morph-user', mac, True, True, False, False, {}, dict(running=True)]

    @patch.object(network.time, 'monotonic', return_value=100)
    def test_paused_attachment_and_fixed_options(self, clock):
        for mode in ('isolated', 'nat'):
            restricted = mode == 'isolated'
            qmp = Mock(side_effect=self.replies(restricted))
            network.attach(qmp, mode, IDENTITY, 101)
            calls = qmp.call_args_list
            self.assertEqual([call.args[0] for call in calls], [
                'query-status', 'stop', 'query-status', 'x-query-network', 'x-query-usernet',
                'netdev_add', 'device_add', 'x-query-network', *(['qom-get'] * 6),
                'cont', 'query-status'])
            self.assertEqual(calls[5].args[1], {'type': 'user', 'id': 'morph-user',
                             'ipv4': True, 'ipv6': False, 'net': '10.0.2.0/24',
                             'host': '10.0.2.2', 'dns': '10.0.2.3', 'dhcpstart': '10.0.2.15',
                             'restrict': restricted})
            self.assertEqual(calls[6].args[1], {'id': 'morph-ethernet', 'driver': 'morph-usb-rndis',
                             'mac': network.guest_mac(IDENTITY), 'netdev': 'morph-user'})
            self.assertTrue(all(0 < call.kwargs['timeout'] <= 1 for call in calls))

    @patch.object(network.time, 'monotonic', return_value=100)
    def test_failed_admission_never_resumes_or_retries(self, clock):
        for index, bad in [(0, {'running': False}), (2, {'running': True}),
                           (3, {'clients': [{}], 'hubs': []}), (4, [{}]),
                           (5, RuntimeError('not supported')), (6, TimeoutError()),
                           (7, {}), (8, 'tap'), (9, 'other'), (10, 1), (11, False),
                           (12, True), (13, True), (13, 0)]:
            replies = self.replies()
            replies[index] = bad
            qmp = Mock(side_effect=replies)
            with self.subTest(index=index, bad=bad), self.assertRaises((RuntimeError, TimeoutError)):
                network.attach(qmp, 'isolated', IDENTITY, 110)
            commands = [call.args[0] for call in qmp.call_args_list]
            self.assertNotIn('cont', commands)
            self.assertLessEqual(commands.count('device_add'), 1)
            self.assertLessEqual(commands.count('netdev_add'), 1)

    def test_total_deadline_covers_entire_pause(self):
        qmp = Mock(side_effect=self.replies())
        with patch.object(network.time, 'monotonic', side_effect=[100, 100, 100, 105]):
            with self.assertRaisesRegex(RuntimeError, 'deadline'):
                network.attach(qmp, 'isolated', IDENTITY, 600)
        self.assertEqual([c.args[0] for c in qmp.call_args_list], ['query-status', 'stop'])

    def test_viewer_distinguishes_dhcp_from_internet_access(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)/'capture'
            digest = hashlib.sha256(b'synthetic').hexdigest()
            for mode in ('nat', 'isolated'):
                for stage, label in [('attached', 'adapter attached'), ('rndis', 'RNDIS'), ('ncm', 'NCM'),
                                     ('dhcp-ack', 'DHCP ACK')]:
                    root.with_suffix('.log').write_text(
                        f'frame 800x600 {digest} next=action-0001.json boot=1 network={mode}:{stage}\n')
                    state, text = system_view.current(root)
                    self.assertEqual(state[0], root.with_name('capture-restart-1'))
                    self.assertIn(label, text)
                    self.assertNotIn('internet', text.lower())
