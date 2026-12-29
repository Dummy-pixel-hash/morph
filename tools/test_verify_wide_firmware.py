"""Deterministic synthetic source and driver artifacts; no EDK2 build required."""
import hashlib
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

from test_ramfb_modes import FIXTURE, WIDE_MODES, BASE_MODES
import verify_wide_firmware as verifier

GUID = UUID('dce1b094-7dc6-45d0-9fdd-d7fc3cc3e4ef').bytes_le
DATA_OFFSET = 0x200
WIDE_SOURCE = FIXTURE.replace(
    b'  }\n};',
    b'  },{\n    0,\n    1280,\n    720,\n  },{\n    0,\n    1280,\n    800,\n  },{\n'
    b'    0,\n    1600,\n    900,\n  },{\n    0,\n    1920,\n    1080,\n  }\n};',
)


def records(modes):
    return b''.join(struct.pack('<III24x', 0, w, h) for w, h in modes)


def pe_image(data, *, machine=0xaa64, data_flags=0xc0000040, virtual_size=None):
    image = bytearray(DATA_OFFSET + 0x200)
    image[:2] = b'MZ'
    struct.pack_into('<I', image, 60, 0x80)
    struct.pack_into('<4sHH12xHH', image, 0x80, b'PE\0\0', machine, 1, 0xf0, 0x2022)
    opt = 0x80 + 24
    struct.pack_into('<H', image, opt, 0x20b)
    struct.pack_into('<H', image, opt + 68, 11)
    struct.pack_into('<8sIIII12xI', image, opt + 0xf0, b'.data',
                     len(data) if virtual_size is None else virtual_size,
                     0x1000, 0x200, DATA_OFFSET, data_flags)
    image[DATA_OFFSET:DATA_OFFSET + len(data)] = data
    return bytes(image)


def ffs_file(image, *, guid=GUID, section_type=0x10, checksum=True):
    # A small DXE DEPEX section and two alignment bytes before the PE section.
    body = b'\x06\x00\x00\x13\x06\x08\0\0' + (len(image) + 4).to_bytes(3, 'little')
    body += bytes([section_type]) + image
    header = bytearray(guid + b'\0\0\x07' + bytes([0x40 if checksum else 0])
                       + (len(body) + 24).to_bytes(3, 'little') + b'\x07')
    header[16] = (7 - sum(header)) & 0xff
    header[17] = (-sum(body) & 0xff) if checksum else 0xaa
    return bytes(header) + body


class WideFirmwareTests(unittest.TestCase):
    def setUp(self):
        override = patch.object(verifier.patcher, 'SOURCE', hashlib.sha256(FIXTURE).hexdigest())
        override.start()
        self.addCleanup(override.stop)
        self.pe = pe_image(records(WIDE_MODES))
        self.ffs = ffs_file(self.pe)

    def test_file_limits_allow_exact_size_but_reject_excess(self):
        with tempfile.TemporaryDirectory() as temp:
            file = Path(temp)/'driver.ffs'
            file.write_bytes(self.ffs)
            self.assertEqual(verifier.read_artifact(file, len(self.ffs)), self.ffs)
            with self.assertRaisesRegex(ValueError, 'large driver artifact'):
                verifier.read_artifact(file, len(self.ffs) - 1)

    def test_compiled_table_and_deterministic_evidence(self):
        expected = {
            'scope': 'Ordered GOP entries in a compiled driver FFS intermediate only',
            'driver_guid': str(UUID(bytes_le=GUID)),
            'patched_source_lf_sha256': hashlib.sha256(WIDE_SOURCE).hexdigest(),
            'driver_ffs_sha256': hashlib.sha256(self.ffs).hexdigest(),
            'driver_pe_sha256': hashlib.sha256(self.pe).hexdigest(),
            'table_pe_file_offset': DATA_OFFSET,
            'ordered_gop_entries': tuple(WIDE_MODES),
        }
        self.assertEqual(verifier.verify(WIDE_SOURCE, self.ffs), expected)
        self.assertEqual(verifier.verify(WIDE_SOURCE.replace(b'\n', b'\r\n'), self.ffs), expected)
        # Small FFS files may use the fixed checksum rather than checksumming data.
        fixed = ffs_file(self.pe, checksum=False)
        self.assertEqual(verifier.verify(WIDE_SOURCE, fixed)['table_pe_file_offset'], DATA_OFFSET)

    def test_rejects_stale_modified_and_truncated_sources(self):
        sources = (FIXTURE, WIDE_SOURCE.replace(b'1080', b'1081'), WIDE_SOURCE + b'\n', WIDE_SOURCE[:-1])
        for source in sources:
            with self.subTest(source=source):
                with self.assertRaisesRegex(ValueError, 'exact widescreen patch'):
                    verifier.verify(source, self.ffs)

    def test_rejects_stale_or_mismatched_compiled_table(self):
        cases = (pe_image(records(BASE_MODES)), pe_image(records(WIDE_MODES[::-1])),
                 pe_image(records(WIDE_MODES) * 2), pe_image(records(WIDE_MODES), virtual_size=32),
                 pe_image(records(WIDE_MODES), data_flags=0x40000040))
        for index, case in enumerate(cases):
            with self.subTest(case=index):
                with self.assertRaisesRegex(ValueError, 'one ordered wide GOP table'):
                    verifier.verify(WIDE_SOURCE, ffs_file(case))

    def test_rejects_wrong_driver_guid_section_or_architecture(self):
        cases = ((ffs_file(self.pe, guid=bytes(16)), 'FFS header'),
                 (ffs_file(self.pe, section_type=0x19), 'Missing uncompressed'),
                 (ffs_file(pe_image(records(WIDE_MODES), machine=0x8664)), 'AArch64 PE32\\+'))
        for ffs, error in cases:
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                verifier.verify(WIDE_SOURCE, ffs)

    def test_rejects_corrupt_or_truncated_artifacts_even_with_table_bytes(self):
        cases = ((self.ffs[:-1], 'FFS header'),
                 (self.ffs[:-1] + b'\x01', 'FFS data checksum'),
                 (ffs_file(self.pe[:-1]), 'Truncated or invalid PE section data'))
        for ffs, error in cases:
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                verifier.verify(WIDE_SOURCE, ffs)
