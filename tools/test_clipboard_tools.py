"""No QEMU, live VM, executable access, driver or clipboard required."""
import hashlib
import os
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import clipboard_tools as tools
import system_boot_lab as lab


def program():
    # A synthetic ARM64 console PE header and a partial final sector.
    exe = bytearray(1057)
    exe[:2] = b'MZ'
    struct.pack_into('<I', exe, 60, 128)
    exe[128:134] = b'PE\0\0\x64\xaa'
    exe[152:154] = b'\x0b\x02'
    exe[220:222] = b'\x03\0'
    exe[-1] = 71
    return bytes(exe)


class GuestToolsTests(unittest.TestCase):
    def setUp(self):
        self.exe = program()
        self.pin = hashlib.sha256(self.exe).hexdigest()

    def test_single_nonbootable_file(self):
        image = tools.make_image(self.exe, self.pin)
        self.assertEqual(len(image), 8 << 20)
        self.assertEqual(image[510:512], b'\x55\xaa')
        self.assertEqual(image[512:65*512], image[65*512:129*512])
        self.assertEqual(struct.unpack_from('<6H', image, 512), (0xfff8, 0xffff, 3, 4, 0xffff, 0))
        directory = image[129*512:161*512]
        self.assertEqual(directory[:12], b'MORPH TOOLS\x08')
        self.assertEqual(directory[32:44], b'MORPHCLPEXE\x21')
        self.assertEqual(struct.unpack_from('<HI', directory, 58), (2, len(self.exe)))
        self.assertFalse(any(directory[64:]))
        self.assertEqual(image[161*512:161*512+len(self.exe)], self.exe)
        self.assertFalse(any(image[161*512+len(self.exe):]))

    def test_pin_and_header(self):
        with self.assertRaises(ValueError):
            tools.make_image(self.exe, 'd'*64)
        for pos in (0, 60, 128, 132, 152, 220):
            data = bytearray(self.exe)
            data[pos] ^= 1
            with self.subTest(pos=pos), self.assertRaises(ValueError):
                tools.make_image(data, hashlib.sha256(data).hexdigest())

    def test_opt_in_and_no_implicit_media(self):
        args = SimpleNamespace(iso=None, native_view=True, native_input=True,
                               handoff=Path('result.json'), max_restarts=0, maximum_seconds=60)
        with tools.media(args):
            pass
        args.clipboard_helper_pin = self.pin
        with self.assertRaisesRegex(RuntimeError, 'shared-clipboard'):
            lab.run(args)
        args.shared_clipboard = True
        with patch.object(lab, 'boot_once') as start:
            lab.run(args)
            start.assert_called_once_with(args)
        args.clipboard_helper_pin = '../fake.img'
        with self.assertRaisesRegex(RuntimeError, 'SHA256'):
            lab.run(args)

    @unittest.skipUnless(os.name == 'nt', 'Windows lease required')
    def test_media_lease_denies_writes_and_rejects_reuse(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            args = SimpleNamespace(capture_dir=base/'capture', qemu=base/'qemu-package'/'qemu.exe',
                                   clipboard_helper_pin=self.pin)
            args.capture_dir.mkdir()
            (base/'guest-tools').mkdir()
            (base/'guest-tools'/'MORPHCLP.EXE').write_bytes(self.exe)
            path = args.capture_dir/'clipboard-tools.img'
            with tools.media(args):
                self.assertEqual(path.stat().st_size, tools.SIZE)
                with self.assertRaises(PermissionError):
                    path.write_bytes(b'no')
            with self.assertRaises(FileExistsError), tools.media(args):
                self.fail('reused image')

    def test_verify_readonly_before_exposure(self):
        folder = Path('capture').absolute()
        node = {'node-name': tools.NODE, 'file': str(folder/'clipboard-tools.img'), 'drv': 'raw',
                'ro': True, 'image': {'virtual-size': tools.SIZE}, 'backing_file_depth': 0}
        qmp = Mock(side_effect=[{}, [node], {}, True])
        tools.attach(qmp, folder)
        self.assertEqual([c.args[0] for c in qmp.call_args_list],
                         ['blockdev-add', 'query-named-block-nodes', 'device_add', 'qom-get'])
        graph = qmp.call_args_list[0].args[1]
        self.assertIs(graph['read-only'], True)
        self.assertIs(graph['file']['read-only'], True)
        self.assertNotIn('bootindex', qmp.call_args_list[2].args[1])
        for wrong in (dict(ro=1), dict(ro=False), dict(file='other'), dict(drv='qcow2'),
                      dict(image=None), dict(backing_file_depth=False),
                      dict(backing_file='private'), dict(image={'virtual-size': tools.SIZE+1})):
            qmp = Mock(side_effect=[{}, [node | wrong]])
            with self.subTest(wrong=wrong), self.assertRaises(RuntimeError):
                tools.attach(qmp, folder)
            self.assertEqual(qmp.call_count, 2)
