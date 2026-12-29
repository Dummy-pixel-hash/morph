"""Synthetic ArmVirt FD cases; no build, firmware, or guest required."""
import hashlib
import struct
import unittest
from unittest.mock import patch

from test_verify_wide_firmware import FIXTURE, WIDE_MODES, WIDE_SOURCE, ffs_file, pe_image, records
import verify_wide_firmware as verifier
import verify_wide_firmware_fd as fd


def volume(files, size=4096, erase=0xff):
    header = bytearray(16) + fd.FFS2 + bytearray(struct.pack(
        '<Q4sIHHHBBIIII', size, b'_FVH', 0x800 if erase else 0, 72, 0, 0, 0, 2, 1, size, 0, 0))
    struct.pack_into('<H', header, 50, -sum(struct.unpack('<36H', header)) & 0xffff)
    for file in files:
        header.extend(file)
        header[-len(file) + 23] ^= erase
        header.extend(bytes([erase]) * (-len(header) % 8))
    return bytes(header).ljust(size, bytes([erase]))


def section(kind, body):
    return (4 + len(body)).to_bytes(3, 'little') + bytes([kind]) + body


def compressed(data):
    # Python's FORMAT_ALONE encoder always writes an end marker and unknown
    # length. Generate a tiny known-size, no-marker fixture instead. Use only
    # literal symbols with lc=lp=pb=0 and no dictionary references.
    low, span = 0, 0xffffffff
    probs = [1024] * 256
    flush_bytes = 5
    for byte in data:
        node = 1
        for index in range(8, -1, -1):
            context = 0 if index == 8 else node
            bit = (byte >> index) & 1
            bound = (span >> 11) * probs[context]
            if bit:
                low += bound
                span -= bound
                probs[context] -= probs[context] >> 5
            else:
                span = bound
                probs[context] += (2048 - probs[context]) >> 5
            node = (node << 1) | bit if index != 8 else 1
            if span < 1 << 24:
                flush_bytes += 1
                span <<= 8
                low <<= 8
    return struct.pack('<BIQ', 0, 4096, len(data)) + low.to_bytes(flush_bytes, 'big')


def wrapper(stream, *, guid=fd.LZMA, offset=24, flags=1):
    body = section(2, guid + struct.pack('<HH', offset, flags) + stream)
    head = bytearray(fd.WRAPPER + b'\0\xaa\x0b\0' + (24 + len(body)).to_bytes(3, 'little') + b'\x07')
    head[16] = (0xaa + 7 - sum(head)) & 0xff
    return bytes(head) + body


def image(*files, size=2 << 20):
    return bytes.fromhex('00040014').ljust(4096, b'\xff') + volume(files, size - 4096)


class WideFdTests(unittest.TestCase):
    def setUp(self):
        source = patch.object(verifier.patcher, 'SOURCE', hashlib.sha256(FIXTURE).hexdigest())
        source.start()
        self.addCleanup(source.stop)
        self.driver = ffs_file(pe_image(records(WIDE_MODES)))
        self.main = volume([self.driver])
        self.stream = compressed(section(0x17, self.main))
        self.wrapper = wrapper(self.stream)

    def check(self, data):
        return fd.verify_fd(WIDE_SOURCE, self.driver, data)

    def test_matches_only_after_erase_polarity_normalization(self):
        for erase in (0xff, 0):
            with self.subTest(erase=erase):
                main = volume([self.driver], erase=erase)
                data = image(wrapper(compressed(section(0x17, main))))
                report = self.check(data)
                self.assertEqual(report['qemu_efi_fd_sha256'], hashlib.sha256(data).hexdigest())
                self.assertEqual(report['fvmain_wrapper_fd_offset'], 4096 + 72)
                self.assertEqual(report['driver_fvmain_offset'], 72)
                self.assertEqual(report['embedded_driver_ffs_sha256'],
                                 hashlib.sha256(main[72:72 + len(self.driver)]).hexdigest())

    def test_armvirt_fv_name_must_be_the_complete_first_pad_payload(self):
        pad = bytes.fromhex('ff'*16 + 'f4aaf0002c000007' + 'fe4a07640a34e64b94ba91b5b4d0f71e14000000')
        main = bytearray(volume([pad, self.driver]))
        struct.pack_into('<H', main, 52, 96)
        checksum = struct.unpack_from('<H', main, 50)[0]
        struct.pack_into('<H', main, 50, (checksum - 96) & 0xffff)
        report = self.check(image(wrapper(compressed(section(0x17, main)))))
        self.assertEqual(report['driver_fvmain_offset'], 120)
        for index in (72, 88, 90, 91, 92, 95, 96, 112, 116):
            bad = main.copy()
            bad[index] ^= 1
            with self.subTest(index=index), self.assertRaisesRegex(ValueError, 'FVMAIN:'):
                fd.fv_file(bad, 'FVMAIN', fd.DRIVER_GUID.bytes_le, 7)
        with self.assertRaisesRegex(ValueError, 'unsupported firmware volume extension'):
            fd.fv_file(main, 'FVMAIN_COMPACT', fd.WRAPPER, 11)

    def test_three_megabyte_fd_accepts_zero_raw_section_alignment(self):
        aligned = section(0x19, bytes(8)) + section(0x17, self.main)
        self.check(image(wrapper(compressed(aligned)), size=3 << 20))
        bad = section(0x19, b'not zero') + section(0x17, self.main)
        with self.assertRaisesRegex(ValueError, 'RAW section padding'):
            self.check(image(wrapper(compressed(bad))))

    def test_rejects_a_different_valid_driver_with_the_same_modes(self):
        other_pe = pe_image(records(WIDE_MODES))[:-1] + b'\x01'
        other = ffs_file(other_pe)
        verifier.verify(WIDE_SOURCE, other)
        with self.assertRaisesRegex(ValueError, 'differs'):
            self.check(image(wrapper(compressed(section(0x17, volume([other]))))))

    def test_rejects_missing_duplicate_or_misplaced_files(self):
        for inner in ([], [self.driver, self.driver], [ffs_file(self.driver, guid=bytes(16))]):
            with self.subTest(count=len(inner)), self.assertRaisesRegex(ValueError, 'FVMAIN:'):
                self.check(image(wrapper(compressed(section(0x17, volume(inner))))))
        for files in ([], [self.driver, self.wrapper], [self.wrapper, self.wrapper]):
            with self.subTest(count=len(files)), self.assertRaisesRegex(ValueError, 'FVMAIN_COMPACT:'):
                self.check(image(*files))

    def test_rejects_bad_fd_layout_and_outer_header(self):
        data = image(self.wrapper)
        for bad in (data[:-1], bytes(4) + data[4:]):
            with self.assertRaisesRegex(ValueError, 'Unsupported FD'):
                self.check(bad)
        for index in (4096 + 40, 4096 + 50, 4096 + 72 + 16, 4096 + 72 + 23, -1):
            bad = bytearray(data)
            bad[index] ^= 1
            with self.subTest(index=index), self.assertRaisesRegex(ValueError, 'FVMAIN_COMPACT:'):
                self.check(bad)

    def test_rejects_bad_block_map_or_unsupported_extension_with_valid_checksum(self):
        for offset, error in ((56, 'block map'), (52, 'unsupported firmware volume extension')):
            main = bytearray(self.main)
            main[offset] ^= 2
            checksum = struct.unpack_from('<H', main, 50)[0]
            struct.pack_into('<H', main, 50, (checksum - sum(struct.unpack_from('<36H', main))) & 0xffff)
            with self.subTest(offset=offset), self.assertRaisesRegex(ValueError, error):
                self.check(image(wrapper(compressed(section(0x17, main)))))

    def test_rejects_unsupported_guided_headers(self):
        for args in (dict(guid=bytes(16)), dict(offset=23), dict(flags=0)):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, 'GUID-defined'):
                self.check(image(wrapper(self.stream, **args)))

    def test_rejects_truncation_trailing_data_and_decompression_limits(self):
        cases = (self.stream[:12], self.stream[:-2], self.stream + b'!',
                 self.stream[:5] + b'\xff' * 8 + self.stream[13:],
                 self.stream[:5] + struct.pack('<Q', fd.FV_LIMIT + 1) + self.stream[13:],
                 self.stream[:1] + struct.pack('<I', 1 << 28) + self.stream[5:],
                 self.stream[:5] + struct.pack('<Q', 100) + self.stream[13:])
        for index, stream in enumerate(cases):
            with self.subTest(index=index), self.assertRaisesRegex(ValueError, 'LZMA'):
                self.check(image(wrapper(stream)))

    def test_rejects_invalid_section_and_inner_file_structure(self):
        for data in (section(0x19, self.main), section(0x17, self.main) + b'\0',
                     section(0x17, self.main[:-1])):
            with self.assertRaises(ValueError):
                self.check(image(wrapper(compressed(data))))
        for index in (72 + 17, 72 + 23, 72 + 25, -1):
            main = bytearray(self.main)
            main[index] ^= 1
            with self.subTest(index=index), self.assertRaisesRegex(ValueError, 'FVMAIN:'):
                self.check(image(wrapper(compressed(section(0x17, main)))))
