"""Synthetic store checks, not a Secure Boot trust or enrollment test."""
import struct
import unittest

import inspect_boot_keys as keys


def record(name, vendor, state=0x3f, length=5):
    label = (name + '\0').encode('utf-16le')
    blob = bytearray(60)
    struct.pack_into('<HB', blob, 0, 0x55aa, state)
    struct.pack_into('<II', blob, 36, len(label), length)
    blob[44:] = vendor.bytes_le
    blob.extend(label + bytes(length))
    blob.extend(b'\xff' * (-len(blob) % 4))
    return blob


def image(*records):
    header = bytearray(100)
    header[16:32] = bytes.fromhex('8d2bf1ff96768b4ca9852747075b4f50')
    struct.pack_into('<Q4s', header, 32, 0xc0000, b'_FVH')
    struct.pack_into('<H', header, 48, 72)
    struct.pack_into('<H', header, 50, -sum(struct.unpack_from('<36H', header)) & 0xffff)
    header[72:88] = keys.AUTH.bytes_le
    struct.pack_into('<IBB', header, 88, keys.STORE_END - 72, 0x5a, 0xfe)
    return (header + b''.join(records)).ljust(keys.STORE_END, b'\xff')


class BootKeys(unittest.TestCase):
    def test_vendor_and_deleted_records(self):
        entries = [record('PK', keys.IMAGE_DB), record('db', keys.GLOBAL),
                   record('KEK', keys.GLOBAL, 0x3c), record('dbx', keys.IMAGE_DB, 0x3d)]
        self.assertEqual(keys.inventory(image(*entries)), dict.fromkeys(keys.KEYS, 0))
        entries += [record('PK', keys.GLOBAL, 0x3e)]
        entries += [record(name, guid, length=n) for n, (name, guid) in enumerate(keys.KEYS.items(), 1)]
        self.assertEqual(keys.inventory(image(*entries)), {'PK': 1, 'KEK': 2, 'db': 3, 'dbx': 4})

    def test_incomplete_or_ambiguous_is_not_empty(self):
        pk = record('PK', keys.GLOBAL)
        corrupt = image(pk)
        struct.pack_into('<I', corrupt, 140, 0xffffffff)
        for data in (image(pk, pk), image(record('PK', keys.GLOBAL, 0x3e)), corrupt,
                     image(record('PK', keys.GLOBAL, length=0)), image(pk)[:-1],
                     image(record('PK', keys.GLOBAL, 0x7f)), image()[:-1] + b'\0'):
            with self.assertRaises(ValueError):
                keys.inventory(data)
