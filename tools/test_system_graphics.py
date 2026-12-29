"""Synthetic host graphics admission and report fixtures. No QEMU or GPU."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import system_boot_lab as lab
import system_graphics as graphics


class GraphicsTests(unittest.TestCase):
    def test_independent_selection(self):
        args = SimpleNamespace(morph='morph.exe', qemu='qemu.exe', vm='win11-lab-test',
                               firmware='code.fd', vars='template.fd', manifest='a'*64,
                               iso=None, native_view=True)
        plain = lab.binary_recipe(args, (12, 13), [])
        self.assertEqual(plain[-1], '--experimental-native-view')
        for d3d, stats in ((True, False), (False, True), (True, True)):
            args.native_view, args.iso = True, None
            args.native_d3d11, args.graphics_stats = d3d, stats
            flags = lab.binary_recipe(args, (12, 13), [])
            self.assertEqual(flags[:len(plain)], plain)
            self.assertEqual('--experimental-native-d3d11' in flags, d3d)
            self.assertEqual('--experimental-graphics-stats' in flags, stats)
            self.assertNotIn('--native-input', flags)
            args.native_view = False
            with self.assertRaisesRegex(RuntimeError, 'native-view'):
                lab.run(args)
            args.native_view, args.iso = True, 'setup.iso'
            with self.assertRaisesRegex(RuntimeError, 'disk-only'):
                lab.run(args)

    def test_menu_only_on_first_interactive_disk_boot(self):
        args = SimpleNamespace(morph='morph.exe', qemu='qemu.exe', vm='win11-lab-test',
                               firmware='code.fd', vars='template.fd', manifest='a'*64,
                               iso=None, handoff=Path('result.json'), native_view=True,
                               native_input=False, firmware_menu=True)
        with self.assertRaisesRegex(RuntimeError, 'Firmware menu'):
            lab.run(args)
        args.native_input = True
        self.assertIn('--experimental-firmware-menu', lab.binary_recipe(args, (12, 13), []))
        args.restart_index = 1
        self.assertNotIn('--experimental-firmware-menu', lab.binary_recipe(args, (12, 13), []))
        args.iso = 'install.iso'
        with self.assertRaisesRegex(RuntimeError, 'disk-only'):
            lab.run(args)

    def test_new_properties_do_not_imply_hardware_support(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp)/'synthetic.bin'
            image.write_bytes(b'x-morph-stats\0x-morph-d3d11\0')
            graphics.check_build(image, False, True)
            with self.assertRaisesRegex(RuntimeError, 'D3D11'):
                graphics.check_build(image, True, False)
            image.write_bytes(graphics.FIRST_PRESENT)
            with self.assertRaisesRegex(RuntimeError, 'statistics'):
                graphics.check_build(image, True, True)
            image.write_bytes(graphics.FIRST_PRESENT + b'\0x-morph-stats\0')
            graphics.check_build(image, True, True)

    def test_direct_grant_cannot_be_reused_across_restarts(self):
        args = SimpleNamespace(native_view=True, native_input=True, iso=None, handoff=Path('result.json'),
                               shared_clipboard=True, direct_clipboard=True, clipboard_helper_pin='1'*64,
                               max_restarts=1)
        for patch in ({}, {'max_restarts': 0, 'restart_index': 1},
                      {'max_restarts': 0, 'clipboard_helper_pin': None},
                      {'max_restarts': 0, 'shared_clipboard': False}):
            with self.subTest(change=patch), self.assertRaisesRegex(RuntimeError, 'one approved disk session'):
                lab.run(SimpleNamespace(**(vars(args) | patch)))

    def test_direct_clipboard_requires_explicit_device_property_and_readback(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp)/'test.exe'
            image.write_bytes(b'morph-usb-clipboard\0')
            with self.assertRaisesRegex(RuntimeError, 'direct clipboard'):
                graphics.check_build(image, False, False, clipboard=True, direct=True)
            image.write_bytes(image.read_bytes() + b'x-morph-direct-clipboard\0')
            graphics.check_build(image, False, False, clipboard=True, direct=True)
            with self.assertRaisesRegex(RuntimeError, 'requires'):
                graphics.check_build(image, False, False, direct=True)
        execute = Mock(side_effect=[{}, True, True, True])
        graphics.attach_clipboard(execute, direct=True)
        self.assertIs(execute.call_args_list[0].args[1]['x-morph-direct-clipboard'], True)
        self.assertEqual(execute.call_args_list[-1].args[1]['property'], 'x-morph-direct-clipboard')
        for value in (False, 1, None):
            with self.assertRaisesRegex(RuntimeError, 'did not attach'):
                graphics.attach_clipboard(Mock(side_effect=[{}, True, True, value]), direct=True)

    def test_clipboard_is_separate_from_typing_and_network(self):
        args = SimpleNamespace(iso=None, native_view=True, native_input=False,
                               handoff=Path('result.json'), shared_clipboard=True)
        with self.assertRaisesRegex(RuntimeError, 'Shared clipboard'):
            lab.run(args)
        args.native_input = True
        args.maximum_seconds, args.max_restarts = 60, 0
        with patch.object(lab, 'boot_once') as start:
            lab.run(args)
            start.assert_called_once_with(args)
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp)/'fake.bin'
            image.write_bytes(b'x-morph-input\0')
            with self.assertRaisesRegex(RuntimeError, 'shared clipboard'):
                graphics.check_build(image, False, False, clipboard=True)
            image.write_bytes(b'morph-usb-clipboard\0')
            graphics.check_build(image, False, False, clipboard=True)
        execute = Mock(side_effect=[{}, True, True])
        graphics.attach_clipboard(execute)
        self.assertEqual(execute.call_args_list[0].args, ('device_add', {
            'driver': 'morph-usb-clipboard', 'id': 'morph-clipboard'}))
        self.assertEqual([entry.args[1]['property'] for entry in execute.call_args_list[1:]],
                         ['realized', 'attached'])
        for replies in ([{}, False], [{}, True, 1]):
            with self.assertRaisesRegex(RuntimeError, 'did not attach'):
                graphics.attach_clipboard(Mock(side_effect=replies))

    def test_first_submission_is_not_window_creation(self):
        lines = [graphics.WINDOW]
        self.assertEqual(graphics.display_status(lines, 1, False), 'ready')
        self.assertEqual(graphics.display_status(lines, 1, True), 'waiting')
        self.assertEqual(graphics.display_status(lines, 30, True), 'display-timeout')
        self.assertEqual(graphics.display_status([], 10, True), 'display-unavailable')
        lines.append(graphics.FIRST_PRESENT)
        self.assertEqual(graphics.display_status(lines, 30, True), 'ready')
        lines.append(graphics.FAILURE + b' (HRESULT 0x80004005); restart with GDI')
        self.assertEqual(graphics.display_status(lines, 31, True), 'display-failed')

    def test_bounded_host_only_report(self):
        row = dict(morph_graphics=1, scope='host', bounds_us=graphics.BOUNDS,
                   counters=dict.fromkeys(graphics.COUNTERS, 0),
                   hist={name: [0]*8 for name in graphics.TIMINGS})
        def encode(value):
            return json.dumps(value, separators=(',', ':')).encode() + b'\n'
        valid = encode(row)
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.assertEqual(graphics.save_report(directory, b''), 'missing')
            for bad in [valid*2, valid[:-10], valid.replace(b'"host"', b'"guest"'),
                        encode(row | {'extra': 'unexpected'}), encode(row | {'bounds_us': [0]}),
                        encode(row | {'hist': row['hist'] | {'prepare_us': [0]*9}}),
                        encode(row | {'counters': row['counters'] | {'bytes_uploaded': True}}),
                        encode(row | {'counters': row['counters'] | {'device_losses': -1}})]:
                self.assertEqual(graphics.save_report(directory, bad), 'invalid')
            self.assertEqual(graphics.save_report(directory, b'unrelated stderr\n' + valid), 'saved')
            self.assertEqual(json.loads((directory/'graphics.json').read_bytes()), row)
            self.assertEqual(graphics.save_report(directory, valid), 'write-failed')
