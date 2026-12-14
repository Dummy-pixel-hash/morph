"""Offline Secure Boot lab checks: synthetic records and messages only."""
import io
import struct
import unittest
from unittest.mock import patch

import enroll_lab_keys as lab
from inspect_boot_keys import inventory
from test_boot_keys import image, record
from verify_boot_enforcement import MARKER, classify, make_media


class EnrollmentTests(unittest.TestCase):
    def test_wrong_download_rejected(self):
        with patch('enroll_lab_keys.urllib.request.urlopen', return_value=io.BytesIO(b'bad')):
            with self.assertRaisesRegex(ValueError, 'Wrong Microsoft object'):
                lab.fetch('db')

    def test_virgin_store_only(self):
        payloads = {key: lab.signatures(lab.X509, [bytes(range(19))]) for key in lab.KEYS}
        template = image()
        enrolled = lab.populate(template, payloads)
        self.assertEqual(inventory(enrolled), dict.fromkeys(lab.KEYS, 63))
        self.assertEqual(template, image())
        for target in (enrolled, image(record('other', lab.OWNER))):
            with self.assertRaises(ValueError):
                lab.populate(target, payloads)

    def test_revocations_require_arm64_hashes_svn_and_certificate(self):
        info = {'images': {'aarch64': [{'hashType': 'SHA256', 'authenticodeHash': f'{n:064x}'}
                                        for n in range(26)]},
                'svns': [{'value': f'{n:064x}'} for n in range(26, 29)],
                'certificates': [{'value': lab.PINS['revoked'][0].split('/')[-1]}]}
        dbx = lab.revocations(info, b'example')
        self.assertEqual(dbx[:16], lab.SHA256.bytes_le)
        self.assertEqual(struct.unpack_from('<III', dbx, 16), (1420, 0, 48))
        self.assertEqual(dbx[1420:1436], lab.X509.bytes_le)
        info['svns'][0]['value'] = '00' * 32
        with self.assertRaises(ValueError):
            lab.revocations(info, b'example')

    def test_fat_control(self):
        data = make_media(b'example' * 100)
        self.assertEqual(len(data), 8 * lab.MIB)
        self.assertEqual(data[512:65*512], data[65*512:129*512])
        self.assertEqual(struct.unpack_from('<HH', data, 512+8), (5, 0xffff))
        self.assertEqual(data[162*512+64:162*512+75], b'BOOTAA64EFI')
        self.assertEqual(data[163*512:163*512+700], b'example' * 100)

    def test_require_explicit_usb_decision(self):
        start = b'BdsDxe: starting Boot0002 "UEFI QEMU USB"\r\n'
        failed = b'BdsDxe: failed to load Boot0002 "UEFI QEMU USB": '
        denied = failed + b'Access Denied -- rejected probably by Secure Boot\r\n'
        classify(start + MARKER, False)
        classify(denied, True)
        classify(start, True, positive=True)
        for text in (b'', failed + b'Not Found', failed + b'Access Denied', denied + MARKER,
                     denied + start, denied.replace(b'USB', b'other')):
            with self.assertRaises(ValueError):
                classify(text, True)
        with self.assertRaises(ValueError):
            classify(denied, True, positive=True)
        with self.assertRaises(ValueError):
            classify(start, False)
