"""Synthetic host graphics admission and report fixtures. No QEMU or GPU."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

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
