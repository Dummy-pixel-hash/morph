"""Exercise the offline proof validator without a guest, real disk or filesystem mount."""
import io
import os
import pathlib
import struct
import types
import unittest
from unittest.mock import patch

import nvme_fixture as nv


class Image(io.BytesIO):
    # Only model the first two MiB; the validator never needs to scan the disk.
    def seek(self, offset, whence=0):
        if (offset, whence) == (0, 2):
            return nv.SIZE
        return super().seek(offset, whence)


def fixture():
    buf = bytearray(2 * nv.MIB)
    buf[440:444] = b'MRPH'
    buf[450] = 14
    struct.pack_into('<II', buf, 454, 2048, 255*2048)
    buf[510:512] = buf[nv.MIB+510:nv.MIB+512] = b'\x55\xaa'
    buf[nv.MIB+3:nv.MIB+11] = b'MORPH   '
    buf[nv.MIB+11:nv.MIB+24] = bytes.fromhex('0002 08 0100 02 0002 0000 f8 0001')
    buf[nv.MIB+39:nv.MIB+43] = b'LAB1'
    for i, name in enumerate((b'MORPH   ID ', b'PROOF   TXT')):
        cluster = 2 + i
        entry = nv.ROOT + i * 32
        buf[entry:entry+11] = name
        struct.pack_into('<HI', buf, entry+26, cluster, len(nv.MARKER))
        for fat in (nv.MIB + 512, nv.MIB + 257*512):
            struct.pack_into('<H', buf, fat+cluster*2, 0xffff)
        data = nv.DATA + i * 4096
        buf[data:data+len(nv.MARKER)] = nv.MARKER
    return buf


class NvmeFixtureTests(unittest.TestCase):
    def test_proof_must_be_new_and_separately_allocated(self):
        buf = fixture()
        nv.inspect_disk(Image(buf), True)
        with self.assertRaises(ValueError):
            nv.inspect_disk(Image(buf), False)
        buf[nv.ROOT+32] = 0
        nv.inspect_disk(Image(buf), False)
        with self.assertRaises(ValueError):
            nv.inspect_disk(Image(buf), True)

    def test_reject_alias_wrong_content_or_broken_mirror(self):
        for pos, value in ((nv.ROOT+32+26, 2), (nv.ROOT+32+28, 0), (nv.ROOT+32+11, 16),
                           (nv.DATA+4096, 0), (nv.MIB+512+6, 0), (nv.MIB+257*512+6, 0)):
            buf = fixture()
            buf[pos] = value
            with self.subTest(pos=pos), self.assertRaises(ValueError):
                nv.inspect_disk(Image(buf), True)

    def test_sparse_layout_and_proof_must_match(self):
        class SparseImage(Image):
            def seek(self, offset, whence=0):
                if (offset, whence) == (0, 2):
                    return nv.DYNAMIC_SIZE
                return super().seek(offset, whence)

        buf = fixture()
        with self.assertRaises(ValueError):
            nv.inspect_disk(SparseImage(buf), True, dynamic=True)
        # Relocate both FATs, the directory and data by 87 sectors.
        start = nv.MIB + 512
        delta = 87 * 512
        buf[start + delta:] = buf[start:-delta]
        buf[start:start + delta] = bytes(delta)
        struct.pack_into('<H', buf, nv.MIB + 14, 88)
        nv.inspect_disk(SparseImage(buf), True, dynamic=True)
        with self.assertRaises(ValueError):
            nv.inspect_disk(SparseImage(buf), False, dynamic=True)
        buf[nv.DATA + delta + 4096] ^= 1
        with self.assertRaises(ValueError):
            nv.inspect_disk(SparseImage(buf), True, dynamic=True)

    def test_never_create_outside_lab(self):
        args = types.SimpleNamespace(dual_gate=True, private_disk=True, verify_lock=True,
            trace_io=True, experimental_vars_template=['a', 'b'], nvme_proof='create')
        with patch.dict(os.environ, {'LOCALAPPDATA': 'local'}), patch('nvme_fixture.subprocess.run') as run:
            for path in ('local/MORPH/vms/regular', 'elsewhere/nvme-lab-test', 'local/MORPH/vms/nvme-lab-'):
                args.vm = pathlib.Path(path)
                with self.assertRaises(ValueError):
                    nv.prepare(args)
            run.assert_not_called()
