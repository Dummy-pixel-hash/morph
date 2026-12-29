import contextlib
import hashlib
import io
import os
from pathlib import Path
import stat
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import enroll_lab_keys
import lab_prerequisites as lab
from patch_arm64_iso import SECTOR, SIZE


def digest(data):
    return hashlib.sha256(data).hexdigest()


class PrerequisitesTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def write(self, name, data):
        path = self.directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return str(path)

    def run_check(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = lab.main(args)
        text = output.getvalue()
        self.assertNotIn(str(self.directory), text)
        return code, text

    def pe(self, machine=b'\x64\xaa'):
        return b'MZ' + bytes(58) + struct.pack('<I', 64) + b'PE\0\0' + machine

    def qemu(self, manifest=None, runtime=None):
        exe = self.pe()
        runtime = runtime or self.pe() + b'synthetic dll'
        self.write('output/qemu-system-aarch64.exe', exe)
        self.write('output/runtime.dll', runtime)
        if manifest is None:
            manifest = (f'{digest(exe)}  qemu-system-aarch64.exe\n'
                        f'{digest(runtime)} *runtime.dll\n').encode()
        path = Path(self.write('output/SHA256SUMS', manifest))
        return ('--qemu-dir', str(path.parent), '--manifest', digest(manifest))

    def optical_iso(self):
        descriptor = bytearray(SECTOR)
        marker = b'\0CD001\1EL TORITO SPECIFICATION'
        descriptor[:len(marker)] = marker
        struct.pack_into('<I', descriptor, 71, 18)
        entries = bytearray(SECTOR)
        entries[:2] = b'\x01\xef'
        entries[30:32] = b'\x55\xaa'
        struct.pack_into('<H', entries, 28, -sum(struct.unpack_from('<16H', entries)) & 0xffff)
        entries[32:34] = b'\x88\0'
        struct.pack_into('<HI', entries, 38, SIZE // 512, 19)
        return self.write('installer.iso', bytes(17 * SECTOR) + descriptor + entries + bytes(SIZE))

    def test_clone_without_inputs_is_blocked(self):
        code, text = self.run_check()
        self.assertEqual(code, 1)
        for label in ('Launcher', 'QEMU package', 'TPM worker package', 'Secure pflash code',
                      'Enrolled vars template', 'ARM64 installer', *('WinPE ' + p for p in lab.PHASES)):
            self.assertIn('BLOCKED ' + label, text)
        self.assertIn('NOT SET Setup optical prompt', text)
        self.assertIn('MANUAL', text)
        self.assertIn('blank disk inventory and Setup handoff', text)

    def test_invalid_cli_does_not_echo_arguments(self):
        output = io.StringIO()
        with contextlib.redirect_stderr(output), self.assertRaises(SystemExit) as exc:
            lab.main([str(self.directory / 'private-argument')])
        self.assertEqual(exc.exception.code, 2)
        self.assertNotIn('private-argument', output.getvalue())

    def test_reference_arguments_check_metadata_without_opening_contents(self):
        setup = self.write('secret-setup.ppm', b'never open this')
        prompt = self.write('secret-prompt.ppm', b'never open this either')
        version = self.write('secret-version.ppm', b'')
        missing = str(self.directory / 'secret-missing.ppm')
        with mock.patch.object(Path, 'open', side_effect=AssertionError('unexpected content read')):
            code, text = self.run_check('--setup-reference', setup, '--setup-reference', missing,
                                        '--prompt-reference', prompt, '--prompt-reference', setup,
                                        '--version-reference', version, '--optical-ref', 'private')
        self.assertEqual(code, 1)
        self.assertIn('LAYOUT  WinPE setup #1', text)
        self.assertIn('BLOCKED WinPE setup #2: file or parent directory missing', text)
        self.assertIn('LAYOUT  WinPE prompt #1', text)
        self.assertIn('BLOCKED WinPE prompt #2: same file', text)
        self.assertIn('BLOCKED WinPE version #1: empty reference file', text)
        self.assertIn('BLOCKED Setup optical prompt: supply --optical-pin', text)
        self.assertNotIn('secret-', text)

    def test_reference_rejects_redirected_parent(self):
        reference = Path(self.write('staged/setup.ppm', b'private'))
        real_lstat = Path.lstat

        for redirected in (SimpleNamespace(st_mode=stat.S_IFLNK),
                           SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)):
            def lstat(path):
                self.assertNotEqual(path, reference, 'descended into a redirected parent')
                return redirected if path == reference.parent else real_lstat(path)

            with mock.patch.object(Path, 'lstat', lstat):
                _, text = self.run_check('--setup-reference', str(reference))
            self.assertIn('BLOCKED WinPE setup #1: use staged local inputs', text)

    def test_reference_rejects_hardlinks(self):
        original = self.write('staged/setup.ppm', b'private')
        alias = self.directory / 'alias.ppm'
        try:
            os.link(original, alias)
        except (NotImplementedError, OSError):
            self.skipTest('host does not permit creating a hardlink')
        _, text = self.run_check('--setup-reference', str(alias))
        self.assertIn('BLOCKED WinPE setup #1: expected a regular file with one link', text)

    def test_qemu_blocks_unpinned_missing_extra_and_changed_members(self):
        args = self.qemu()
        _, text = self.run_check(*args[:-1], '0' * 64)
        self.assertIn('SHA256SUMS mismatch; package member bytes not checked', text)
        extra = self.write('output/private-extra.exe', self.pe())
        _, text = self.run_check(*args)
        self.assertIn('inventory differs from manifest', text)
        self.assertNotIn('private-extra.exe', text)
        Path(extra).unlink()
        (self.directory / 'output' / 'runtime.dll').unlink()
        _, text = self.run_check(*args)
        self.assertIn('inventory differs from manifest', text)
        self.write('output/runtime.dll', b'not the listed data')
        _, text = self.run_check(*args)
        self.assertIn('manifest-listed executable/DLL SHA-256 mismatch', text)

    def test_qemu_rejects_unsafe_pinned_entry(self):
        args = self.qemu(f'{digest(self.pe())}  ../private.exe\n'.encode())
        _, text = self.run_check(*args)
        self.assertIn('invalid SHA256SUMS entry', text)
        self.assertNotIn('private.exe', text)

    def test_launcher_requires_pin_and_arm64(self):
        path = self.write('launcher.exe', self.pe(b'\x64\x86'))
        with mock.patch.object(Path, 'open', side_effect=AssertionError('unexpected content read')):
            _, text = self.run_check('--morph', path)
        self.assertIn('supply --morph-pin; not checked', text)
        _, text = self.run_check('--morph', path, '--morph-pin', digest(self.pe(b'\x64\x86')))
        self.assertIn('expected a native ARM64 PE executable', text)

    def test_pinned_packages_with_wrong_architecture_runtime_are_blocked(self):
        incompatible = self.pe(b'\x64\x86')
        worker = self.write('libtpms/morph-tpm-lab.exe', self.pe())
        self.write('libtpms/runtime.dll', incompatible)
        _, text = self.run_check(*self.qemu(runtime=incompatible), '--worker', worker,
                                 '--worker-pin', lab.worker_digest(Path(worker)))
        self.assertIn('BLOCKED QEMU package: expected a native ARM64 PE', text)
        self.assertIn('BLOCKED TPM worker package: expected a native ARM64 PE', text)
        self.assertNotIn('runtime.dll', text)

    def test_staged_inputs_pass_without_certifying_references_or_install(self):
        exe = self.pe()
        worker = self.write('libtpms/morph-tpm-lab.exe', exe)
        runtime = self.pe() + b'worker dll'
        self.write('libtpms/runtime.dll', runtime)
        fingerprint = digest(b'morph-tpm-lab.exe\0' + hashlib.sha256(exe).digest() +
                             b'runtime.dll\0' + hashlib.sha256(runtime).digest())
        args = (
            '--morph', self.write('morph.exe', exe), '--morph-pin', digest(exe),
            *self.qemu(), '--worker', worker, '--worker-pin', fingerprint,
            '--firmware', self.write('firmware/edk2-aarch64-code.fd', b'c' * 64),
            '--vars-template', self.write('template/edk2-aarch64-vars.fd', b'e' * 64),
            '--pristine-vars', self.write('firmware/edk2-aarch64-vars.fd', b'p' * 64),
            '--iso', self.optical_iso(), '--optical-ref', self.write('optical.png', b'not an image'),
            '--optical-pin', '0' * 64,
        )
        for phase in lab.PHASES:
            args += (f'--{phase}-reference', self.write(phase + '.ppm', b'not an image'))
        real_open = Path.open

        def artifact_reads_only(file, *pos, **kw):
            self.assertNotIn(file.suffix, ('.ppm', '.png'))
            return real_open(file, *pos, **kw)

        with (mock.patch.multiple(lab, CODE=digest(b'c' * 64), ENROLLED=digest(b'e' * 64),
                                  VARS=digest(b'p' * 64), NEW=digest(bytes(SIZE))),
              mock.patch.object(enroll_lab_keys, 'MIB', 1), mock.patch.object(Path, 'open', artifact_reads_only)):
            code, text = self.run_check(*args)
            self.assertEqual(code, 0, text)
            self.assertIn('MATCH   ARM64 installer: El Torito UEFI boot image pin only; not the full ISO', text)
            self.assertIn('LAYOUT  Setup optical prompt', text)
            self.assertIn('manual review and live readiness remain unverified', text)

            (self.directory / 'libtpms' / 'runtime.dll').write_bytes(b'changed bytes')
            code, text = self.run_check(*args)
            self.assertEqual(code, 1)
            self.assertIn('worker package pin mismatch', text)

    def test_legacy_optical_image_is_not_admitted(self):
        with mock.patch.object(lab, 'OLD', digest(bytes(SIZE))):
            _, text = self.run_check('--iso', self.optical_iso(), '--optical-ref', 'private',
                                     '--optical-pin', '0' * 64)
        self.assertIn('BLOCKED ARM64 installer: legacy optical image', text)
        self.assertIn('installer optical check must pass first; reference not checked', text)


if __name__ == '__main__':
    unittest.main()
