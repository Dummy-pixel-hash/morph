"""Negative controls for bounded_disk_lab; no QEMU process or virtual disk."""
import pathlib
import struct
import tempfile
import unittest
from unittest.mock import patch

import bounded_disk_lab as lab


def header():
    data = bytearray(104)
    struct.pack_into('>4sIQIIQI', data, 0, b'QFI\xfb', 3, 0, 0, 16, lab.VIRTUAL, 0)
    return data


class DiskCeilingTests(unittest.TestCase):
    def test_reject_unexpected_header_fields(self):
        lab.check_header(header())
        for offset in (0, 7, 15, 19, 23, 31, 35, 63, 71, 79):
            data = header()
            data[offset] ^= 1
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                lab.check_header(data)
        with self.assertRaises(ValueError):
            lab.check_header(header()[:-1])

    def test_wrong_capacity_and_low_space_never_extend(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'arena'
            path.write_bytes(header())
            with self.assertRaises(ValueError):
                lab.extend(path, lab.GROWN)
            with patch('bounded_disk_lab.shutil.disk_usage') as usage:
                usage.return_value.free = lab.RESERVE
                with self.assertRaisesRegex(ValueError, 'Insufficient'):
                    lab.extend(path, lab.CAP)
            self.assertEqual(path.read_bytes(), header())

    def test_fixed_raw_filter_and_filename_escaping(self):
        opts = lab.options(pathlib.Path('test,file.size=1') / 'disk', lab.CAP)
        self.assertIn(f'file.driver=raw,file.offset=0,file.size={lab.CAP},', opts)
        self.assertTrue(opts.endswith('test,,file.size=1/disk'))
        with self.assertRaises(ValueError):
            lab.options(pathlib.Path('disk'), lab.VIRTUAL)

    def test_graph_requires_both_limits_and_one_nvme(self):
        nodes = [{'node-name': name, 'drv': drv, 'ro': False, 'backing_file_depth': 0,
                  'image': {'virtual-size': size}}
                 for name, drv, size in [('arena', 'file', lab.CAP), ('ceiling', 'raw', lab.CAP),
                                         ('private-disk', 'qcow2', lab.VIRTUAL)]]
        devices = [{'qdev': '/machine/peripheral/morph-nvme', 'inserted': {'node-name': 'private-disk'}}]
        lab.verify_graph(nodes, devices, lab.CAP)
        for invalid, attachments in ((nodes[1:], devices), (nodes + nodes[:1], devices),
                                     (nodes, devices * 2), (nodes, [])):
            with self.assertRaises(ValueError):
                lab.verify_graph(invalid, attachments, lab.CAP)
        for wrong in ({'drv': 'file'}, {'image': {'virtual-size': lab.VIRTUAL}},
                      {'backing_file_depth': 1}, {'backing_file': 'extra'}, {'ro': True}):
            with patch.dict(nodes[1], wrong), self.assertRaises(ValueError):
                lab.verify_graph(nodes, devices, lab.CAP)
