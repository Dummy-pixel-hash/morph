"""Synthetic bundle checks; small pflash stand-ins and no build or guest required."""
import hashlib
import json
from pathlib import Path
import stat
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_verify_wide_firmware import FIXTURE, WIDE_MODES, WIDE_SOURCE, ffs_file, pe_image, records
from test_verify_wide_firmware_fd import compressed, image, section, volume, wrapper
import verify_wide_bundle as bundle
from verify_wide_firmware import patcher, verify


def digest(data):
    return hashlib.sha256(data).hexdigest()


def vars_image():
    raw = bytearray(b'\xff' * bundle.VARS_SIZE)
    raw[:72] = struct.pack('<16x16sQ4sIHHHBBIIII',
                           bytes.fromhex('8d2bf1ff96768b4ca9852747075b4f50'),
                           len(raw), b'_FVH', 0x800, 72, 0, 0, 0, 2, 1, len(raw), 0, 0)
    struct.pack_into('<H', raw, 50, -sum(struct.unpack_from('<36H', raw)) & 0xffff)
    return bytes(raw)


class WideBundleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.parent = Path(tmp.name)
        self.root = self.parent / 'bundle'
        self.gop = self.root / 'wide-gop'
        self.gop.mkdir(parents=True)
        for override in (patch.object(patcher, 'SOURCE', digest(FIXTURE)),
                         patch.object(bundle, 'FLASH_SIZE', 4 << 20),
                         patch.object(bundle, 'CHUNK_SIZE', 64 << 10)):
            override.start()
            self.addCleanup(override.stop)
        self.driver = ffs_file(pe_image(records(WIDE_MODES)))
        self.wrapped = wrapper(compressed(section(0x17, volume([self.driver]))))
        self.code = image(self.wrapped)
        self.variables = vars_image()
        (self.gop / 'QemuRamfb.c').write_bytes(WIDE_SOURCE)
        (self.gop / 'QemuRamfbDxe.ffs').write_bytes(self.driver)
        self.evidence = verify(WIDE_SOURCE, self.driver)
        self.write_evidence()
        (self.root / 'source-commit.txt').write_bytes((bundle.EDK2_COMMIT + '\n').encode('ascii'))
        for name in ('EDK2-LICENSE.txt', 'diagnostic.patch', 'NOTICE.txt'):
            (self.root / name).write_bytes(b'synthetic test fixture\n')
        self.pack(0, self.code)
        self.pack(1, self.variables)
        self.pin = self.seal()

    def pack(self, index, raw):
        raw_name, padded_name = bundle.PAIRS[index]
        (self.root / raw_name).write_bytes(raw)
        self.pad(padded_name, raw)

    def pad(self, name, raw):
        with (self.root / name).open('wb') as stream:
            stream.write(raw)
            stream.truncate(bundle.FLASH_SIZE)

    def manifest(self):
        rows = []
        for name in (name for pair in bundle.PAIRS for name in pair):
            with (self.root / name).open('rb') as stream:
                sha = hashlib.sha256()
                for block in iter(lambda: stream.read(64 << 10), b''):
                    sha.update(block)
            rows.append(f'{sha.hexdigest()}  {name}\n'.encode('ascii'))
        return rows

    def seal(self, rows=None):
        data = b''.join(self.manifest() if rows is None else rows)
        (self.root / 'SHA256SUMS').write_bytes(data)
        return digest(data)

    def write_evidence(self):
        (self.gop / 'evidence.json').write_bytes(json.dumps(self.evidence, indent=2).encode() + b'\n')

    def check(self, pin=None):
        return bundle.verify_bundle(self.root, self.pin if pin is None else pin)

    def test_reports_exact_reviewed_flash_pair_and_driver(self):
        report = self.check(self.pin.upper())
        self.assertEqual(report['manifest_sha256'], self.pin)
        self.assertEqual(report['edk2_source_commit'], bundle.EDK2_COMMIT)
        self.assertEqual(report['raw_code_driver']['driver_ffs_sha256'], digest(self.driver))
        self.assertEqual(report['raw_code_driver']['qemu_efi_fd_sha256'], digest(self.code))
        self.assertEqual(report['workflow_evidence_sha256'], digest((self.gop / 'evidence.json').read_bytes()))
        self.assertIn('not trust enrollment', report['scope'])
        for row in self.manifest():
            sha, name = row.decode().strip().split('  ')
            self.assertEqual(report['flash_members'][name],
                             {'bytes': (self.root / name).stat().st_size, 'sha256': sha})
        self.pack(0, image(self.wrapped, size=3 << 20))
        self.check(self.seal())

    def test_manifest_pin_detects_coherently_repackaged_code_or_vars(self):
        for index, raw in enumerate((self.code[:4] + b'\0' + self.code[5:], self.variables[:-1] + b'\0')):
            with self.subTest(pair=bundle.PAIRS[index]):
                self.pack(index, raw)
                self.assertNotEqual(self.seal(), self.pin)
                with self.assertRaisesRegex(ValueError, 'independently supplied digest'):
                    self.check()
                self.pack(index, (self.code, self.variables)[index])

    def test_wrong_code_or_vars_prefix_even_when_all_digests_match(self):
        for index, wrong in enumerate((self.code[:4] + b'\0' + self.code[5:], self.variables[:-1] + b'\0')):
            raw_name, padded = bundle.PAIRS[index]
            with self.subTest(pair=raw_name):
                self.pad(padded, wrong)
                with self.assertRaisesRegex(ValueError, f'prefix differs from {raw_name}'):
                    self.check(self.seal())
                self.pack(index, (self.code, self.variables)[index])

    def test_requires_pin_and_exact_manifest_inventory(self):
        with self.assertRaisesRegex(ValueError, '64 hex digits'):
            self.check('')
        rows = self.manifest()
        for bad in (rows[:-1], rows + rows[:1], rows[:-1] + [rows[-1].replace(b'vars.fd', b'other.fd')],
                    [rows[0].replace(b'QEMU_EFI.fd', b'../QEMU_EFI.fd')] + rows[1:]):
            with self.subTest(rows=bad), self.assertRaisesRegex(ValueError, 'SHA256SUMS'):
                self.check(self.seal(bad))

    def test_checks_raw_and_padded_member_hashes(self):
        rows = self.manifest()
        for index in range(len(rows)):
            with self.subTest(row=rows[index]):
                bad = rows.copy()
                bad[index] = b'0' * 64 + rows[index][64:]
                with self.assertRaisesRegex(ValueError, 'SHA-256 mismatch against SHA256SUMS'):
                    self.check(self.seal(bad))

    def test_nonzero_byte_at_end_of_pflash_is_rejected_even_if_pinned(self):
        with (self.root / 'edk2-aarch64-vars.fd').open('r+b') as stream:
            stream.seek(-1, 2)
            stream.write(b'\xff')
        with self.assertRaisesRegex(ValueError, 'extension is not entirely zero-filled'):
            self.check(self.seal())

    def test_unexpected_real_sizes(self):
        for name in ('QEMU_EFI.fd', 'QEMU_VARS.fd', 'edk2-aarch64-code.fd', 'edk2-aarch64-vars.fd'):
            with self.subTest(name=name):
                with (self.root / name).open('r+b') as stream:
                    stream.truncate((self.root / name).stat().st_size - 1)
                with self.assertRaisesRegex(ValueError, 'unexpected size|expected a .*pflash image'):
                    self.check(self.seal())
                self.pack(0, self.code)
                self.pack(1, self.variables)

    def test_revision_and_variable_layout_are_checked(self):
        revision = self.root / 'source-commit.txt'
        revision.write_bytes(b'0' * 40 + b'\n')
        with self.assertRaisesRegex(ValueError, 'unexpected EDK2 revision'):
            self.check()
        revision.write_bytes((bundle.EDK2_COMMIT + '\n').encode('ascii'))
        self.pack(1, bytes(bundle.VARS_SIZE))
        with self.assertRaisesRegex(ValueError, 'unsupported variable volume header'):
            self.check(self.seal())

    def test_requires_matching_and_unambiguous_workflow_evidence(self):
        self.evidence['table_pe_file_offset'] += 4
        self.write_evidence()
        with self.assertRaisesRegex(ValueError, 'differs from recalculated driver evidence'):
            self.check()
        (self.gop / 'evidence.json').write_bytes(b'{"scope":1,"scope":2}')
        with self.assertRaisesRegex(ValueError, 'invalid workflow evidence JSON'):
            self.check()

    def test_rejects_different_embedded_driver_and_unsupported_fd_layout(self):
        pe = pe_image(records(WIDE_MODES))
        other = ffs_file(pe[:-1] + b'\x01')  # still contains the same wide GOP table
        for fd, error in ((image(wrapper(compressed(section(0x17, volume([other]))))), 'differs from'),
                          (image(), 'missing FFS')):
            self.pack(0, fd)
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                self.check(self.seal())

    def test_rejects_excessive_pe_scan_from_overlapping_sections(self):
        pe = bytearray(pe_image(records(WIDE_MODES)))
        struct.pack_into('<H', pe, 0x80 + 6, 3)
        first = 0x80 + 24 + 0xf0
        pe[first + 40:first + 120] = pe[first:first + 40] * 2
        (self.gop / 'QemuRamfbDxe.ffs').write_bytes(ffs_file(pe))
        with self.assertRaisesRegex(ValueError, 'PE section scan exceeds image size'):
            self.check()

    def test_rejects_unexpected_files_and_missing_members(self):
        for directory in (self.root, self.gop):
            extra = directory / 'extra.fd'
            extra.touch()
            with self.assertRaisesRegex(ValueError, 'unexpected bundle entry'):
                self.check()
            extra.unlink()
        (self.gop / 'QemuRamfb.c').unlink()
        with self.assertRaisesRegex(ValueError, 'missing bundle entries'):
            self.check()

    def test_path_policy_rejects_links_and_reparse_points(self):
        lstat = Path.lstat
        for path, info in ((self.root, SimpleNamespace(st_mode=stat.S_IFLNK)),
                           (self.gop, SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)),
                           (self.gop / 'evidence.json', SimpleNamespace(st_mode=stat.S_IFLNK)),
                           (self.root / 'QEMU_EFI.fd', SimpleNamespace(st_mode=stat.S_IFREG,
                                                                     st_file_attributes=0x400000))):
            with self.subTest(path=path), patch.object(Path, 'lstat', lambda p: info if p == path else lstat(p)):
                with self.assertRaisesRegex(ValueError, 'not a link or placeholder'):
                    self.check()

    def test_workflow_staging_checks_layout_not_trust(self):
        (self.root / 'SHA256SUMS').write_bytes(b'not authenticated')
        self.assertEqual(bundle.check_staging(self.root), self.root)
        with self.assertRaises(ValueError):
            self.check()
        (self.gop / 'stale.ffs').write_bytes(b'unexpected')
        with self.assertRaisesRegex(ValueError, 'unexpected bundle entry'):
            bundle.check_staging(self.root)

    def test_rejects_hard_linked_members(self):
        alias = self.parent / 'alias.fd'
        alias.hardlink_to(self.root / 'QEMU_EFI.fd')
        with self.assertRaisesRegex(ValueError, 'not a link'):
            self.check()

    def test_rejects_symlink_ancestors_and_member_links(self):
        alias = self.parent / 'alias'
        try:
            alias.symlink_to(self.parent, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f'cannot create symlink: {exc}')
        with self.assertRaisesRegex(ValueError, 'not a link'):
            bundle.verify_bundle(alias / self.root.name, self.pin)
        for path in (self.gop, self.root / 'edk2-aarch64-code.fd'):
            target = self.parent / path.name
            path.rename(target)
            path.symlink_to(target, target_is_directory=target.is_dir())
            with self.assertRaisesRegex(ValueError, 'not a link'):
                self.check()
            path.unlink()
            target.rename(path)


if __name__ == '__main__':
    unittest.main()
