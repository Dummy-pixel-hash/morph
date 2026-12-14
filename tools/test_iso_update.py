"""Synthetic El Torito fixtures only; never touch an actual installer."""
import hashlib
from io import BytesIO
import struct
import unittest
from unittest.mock import patch

import patch_arm64_iso as iso


def fixture():
    b = bytearray(24 * iso.SECTOR + iso.SIZE)
    record = 17 * iso.SECTOR
    header = b'\0CD001\1EL TORITO SPECIFICATION'
    b[record:record+len(header)] = header
    struct.pack_into('<I', b, record+71, 22)
    c = 22 * iso.SECTOR
    b[c:c+2] = b'\x01\xef'
    b[c+30:c+32] = b'\x55\xaa'
    struct.pack_into('<H', b, c+28, -sum(struct.unpack_from('<16H', b, c)) & 65535)
    b[c+32] = 0x88
    struct.pack_into('<HI', b, c+38, iso.SIZE // 512, 23)
    b[-6:] = b'ending'
    return b


class OpticalUpdate(unittest.TestCase):
    def test_only_exact_range_replaced(self):
        original = fixture()
        dst = BytesIO()
        new = b'x' * iso.SIZE
        with patch.object(iso, 'OLD', hashlib.sha256(bytes(iso.SIZE)).hexdigest()), \
             patch.object(iso, 'NEW', hashlib.sha256(new).hexdigest()):
            result = iso.rebuild(BytesIO(original), dst, new, len(original))
        at = 23 * iso.SECTOR
        self.assertEqual(dst.getvalue(), original[:at] + new + original[at+iso.SIZE:])
        self.assertEqual(result, hashlib.sha256(dst.getvalue()).hexdigest())

    def test_unrecognized_input_or_replacement_never_writes(self):
        src = fixture()
        dst = BytesIO()
        with self.assertRaises(ValueError):
            iso.rebuild(BytesIO(src), dst, bytes(iso.SIZE), len(src))
        with patch.object(iso, 'OLD', hashlib.sha256(bytes(iso.SIZE)).hexdigest()), self.assertRaises(ValueError):
            iso.rebuild(BytesIO(src), dst, bytes(iso.SIZE), len(src))
        self.assertEqual(dst.getvalue(), b'')

    def test_reject_bad_catalog_or_bounds(self):
        for i in (0, 1, 28, 30, 32, 33, 38, 43, 64):
            src = fixture()
            src[22 * iso.SECTOR + i] ^= 1
            with self.subTest(i=i), self.assertRaises(ValueError):
                iso.locate(BytesIO(src))
        with self.assertRaises(ValueError):
            iso.locate(BytesIO(fixture()[:-4096]))
