"""Tiny inputs only; never read or run a real QEMU package."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

import verify_desktop_engine as engine


def pe(*markers, machine=0xaa64, dll=False, subsystem=3, magic=0x20b, offset=64):
    data = bytearray(512)
    data[:2] = b'MZ'
    struct.pack_into('<I', data, 60, offset)
    data[64:68] = b'PE\0\0'
    struct.pack_into('<H', data, 68, machine)
    struct.pack_into('<HHH', data, 84, 240, 0x2022 if dll else 0x22, magic)
    struct.pack_into('<H', data, 156, subsystem)
    return bytes(data) + b'\xff'.join(markers)


def digest(data):
    return hashlib.sha256(data).hexdigest()


class DesktopEngine(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.qemu = self.root / 'private-engine-directory'
        self.qemu.mkdir()
        self.helper = self.root / 'private-helper-directory'
        self.helper.mkdir()

    def manifest(self, folder, raw):
        (folder / 'SHA256SUMS').write_bytes(raw)
        return digest(raw)

    def package(self, *groups, omit=(), replace=None):
        markers = [marker for group in engine.DESKTOP.values() for marker in group]
        markers.extend(marker for group in groups for marker in group)
        files = {name: pe(dll=name.endswith('.dll')) for name in engine.CORE}
        files[engine.QEMU] = pe(*(marker for marker in markers if marker not in omit))
        files.update(replace or {})
        return self.bundle(self.qemu, files)

    def bundle(self, folder, files):
        entries = []
        for index, (name, body) in enumerate(sorted(files.items())):
            (folder / name).write_bytes(body)
            separator = ' *' if index % 2 else '  '
            entries.append(f'{digest(body)}{separator}{name}\n')
        return self.manifest(folder, ''.join(entries).encode('ascii'))

    def command(self, pin, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = engine.main(['--qemu-dir', str(self.qemu), '--manifest', pin, *args])
        return code, out.getvalue(), err.getvalue()

    def test_runtime_layout_is_explicit_and_never_mixes_in_old_tools(self):
        full = self.package(engine.HOST_SHARING)
        with self.assertRaisesRegex(engine.Blocked, 'unexpected manifest member'):
            engine.verify_candidate(self.qemu, full, runtime_only=True)
        for name in engine.CORE - engine.RUNTIME:
            (self.qemu / name).unlink()
        runtime = self.bundle(self.qemu, {name: (self.qemu / name).read_bytes() for name in engine.RUNTIME})
        with self.assertRaisesRegex(engine.Blocked, 'required manifest members missing'):
            engine.verify_candidate(self.qemu, runtime)
        code, out, err = self.command(runtime, '--runtime-only', '--require-sharing')
        self.assertEqual((code, err), (0, ''))
        self.assertIn('local runtime', out)
        (self.qemu / 'qemu-img.exe').write_bytes(pe())
        with self.assertRaisesRegex(engine.Blocked, 'inventory differs'):
            engine.verify_candidate(self.qemu, runtime, runtime_only=True)

    def test_base_with_dns_timing_but_without_whpx_and_optional_files(self):
        pin = self.package(replace={'Runtime-Extra.DLL': pe(dll=True)})
        (self.qemu / 'NOTICE.txt').write_text('not an executable')
        code, out, err = self.command(pin)
        self.assertEqual((code, err), (0, ''))
        self.assertIn('DNS timing markers present; WHPX profiler markers absent', out)
        self.assertIn('Static checks only', out)
        self.assertIn('guest helper not checked', out)
        self.assertNotIn(str(self.qemu), out)
        self.assertNotIn(pin, out)

    def test_exact_pin_is_checked_before_inventory_or_binary_reads(self):
        pin = self.package()
        manifest = self.qemu / 'SHA256SUMS'
        manifest.write_bytes(manifest.read_bytes().replace(b'\n', b'\r\n'))
        (self.qemu / engine.QEMU).unlink()
        with self.assertRaisesRegex(engine.Blocked, 'independent pin'):
            engine.verify_candidate(self.qemu, pin)
        with self.assertRaisesRegex(engine.Blocked, 'lowercase'):
            engine.verify_candidate(self.qemu, pin.upper())

    def test_bad_inventory(self):
        pin = self.package()
        extra = self.qemu / 'private-machine-name.DLL'
        extra.write_bytes(pe(dll=True))
        code, _, err = self.command(pin)
        self.assertEqual(code, 1)
        self.assertIn('inventory differs', err)
        self.assertNotIn(extra.name, err)
        extra.unlink()
        (self.qemu / 'qemu-img.exe').unlink()
        with self.assertRaisesRegex(engine.Blocked, 'listed EXE/DLL missing'):
            engine.verify_candidate(self.qemu, pin)

    def test_manifest_rejects_unsafe_entries(self):
        for name in ('../private.dll', 'a/b.dll', 'C:private.dll', 'AUX.dll', 'data.txt', engine.QEMU.upper()):
            with self.subTest(name=name):
                self.package()
                raw = (self.qemu / 'SHA256SUMS').read_bytes() + f'{"0" * 64}  {name}\n'.encode()
                pin = self.manifest(self.qemu, raw)
                with self.assertRaisesRegex(engine.Blocked, 'invalid or duplicate'):
                    engine.verify_candidate(self.qemu, pin)

    def test_core_is_required_and_guest_artifact_is_separate(self):
        pin = self.bundle(self.qemu, {engine.QEMU: pe()})
        with self.assertRaisesRegex(engine.Blocked, 'required manifest members missing'):
            engine.verify_candidate(self.qemu, pin)
        pin = self.package(replace={'MORPHCLP.EXE': pe()})
        with self.assertRaisesRegex(engine.Blocked, 'keep guest tools separate'):
            engine.verify_candidate(self.qemu, pin)

    def test_hash_reconciles_mixed_member_and_redacts_unknown_name(self):
        name = 'private-runtime.dll'
        pin = self.package(replace={name: pe(b'old', dll=True)})
        (self.qemu / name).write_bytes(pe(b'new', dll=True))
        code, _, err = self.command(pin)
        self.assertEqual(code, 1)
        self.assertIn('SHA256SUMS line', err)
        self.assertIn('member SHA-256 mismatch', err)
        self.assertNotIn(name, err)
        self.assertNotIn(pin, err)

    def test_every_member_must_be_native_arm64(self):
        for name, payload in (('qemu-img.exe', pe(machine=0x8664)),
                              ('qemu-io.exe', pe(machine=0xa641)),
                              ('libslirp-0.dll', pe(dll=True, magic=0x10b)),
                              ('qemu-img.exe', pe(offset=0xffffffff)),
                              ('libslirp-0.dll', pe()), ('qemu-io.exe', b'MZ')):
            with self.subTest(name=name):
                pin = self.package(replace={name: payload})
                with self.assertRaisesRegex(engine.Blocked, 'ARM64 PE32\\+'):
                    engine.verify_candidate(self.qemu, pin)

    def test_each_desktop_capability_is_required_in_qemu_not_a_sidecar_or_dll(self):
        for feature, markers in engine.DESKTOP.items():
            with self.subTest(feature=feature):
                pin = self.package(omit=markers[-1:], replace={'libslirp-0.dll': pe(*markers, dll=True)})
                (self.qemu / 'diagnostic.patch').write_bytes(b'\n'.join(markers))
                with self.assertRaisesRegex(engine.Blocked, feature):
                    engine.verify_candidate(self.qemu, pin)

    def test_old_poll_and_view_options_alone_are_not_current_evidence(self):
        for marker, reason in ((b'getpeername\0', 'Winsock'),
                               (b'MORPH: D3D11 first frame submitted\n\0', 'D3D11'),
                               (b' usb_ms=', 'NCM DNS')):
            with self.subTest(reason=reason):
                pin = self.package(omit=(marker,))
                with self.assertRaisesRegex(engine.Blocked, reason):
                    engine.verify_candidate(self.qemu, pin)

    def test_guest_messages_are_wide_strings_not_ascii_sidecar_text(self):
        pin = self.package(engine.HOST_SHARING)
        helper = pe('Approve sharing on the host PC within one minute.\0'.encode('utf-16-le'),
                    'The host already has a sharing session. Close the other helper, '.encode('utf-16-le'))
        guest_pin = self.bundle(self.helper, {'MORPHCLP.EXE': helper})
        code, out, err = self.command(pin, '--helper-dir', str(self.helper), '--helper-manifest', guest_pin)
        self.assertEqual((code, err), (0, ''))
        self.assertIn('guest helper pinned', out)

    def test_direct_host_requires_matching_guest_onboarding(self):
        pin = self.package(engine.HOST_SHARING, (engine.DIRECT_HOST,))
        for expected, markers in [(False, engine.GUEST_SHARING), (True, engine.DIRECT_GUEST)]:
            helper_pin = self.bundle(self.helper, {'MORPHCLP.EXE': pe(*markers)})
            code, _, err = self.command(pin, '--helper-dir', str(self.helper), '--helper-manifest', helper_pin)
            self.assertEqual(code == 0, expected, err)

    def test_marker_scan_spans_chunks(self):
        pin = self.package()
        with patch.object(engine, 'CHUNK', 17):
            self.assertFalse(engine.verify_candidate(self.qemu, pin))

    def test_profiler_is_expected_only_for_profiled_recipe_and_must_be_current(self):
        pin = self.package()
        with self.assertRaisesRegex(engine.Blocked, 'do not match --variant'):
            engine.verify_candidate(self.qemu, pin, engine.PROFILE)
        pin = self.package(engine.WHPX)
        with self.assertRaisesRegex(engine.Blocked, 'do not match --variant'):
            engine.verify_candidate(self.qemu, pin)
        code, out, err = self.command(pin, '--variant', engine.PROFILE)
        self.assertEqual((code, err), (0, ''))
        self.assertIn('WHPX profiler markers present', out)
        pin = self.package(engine.WHPX[:-1])
        for variant in (engine.BASE, engine.PROFILE):
            with self.assertRaisesRegex(engine.Blocked, 'incomplete current WHPX'):
                engine.verify_candidate(self.qemu, pin, variant)

    def test_sharing_is_optional_and_helper_checks_are_independently_pinned(self):
        pin = self.package()
        with self.assertRaisesRegex(engine.Blocked, 'host sharing markers'):
            engine.verify_candidate(self.qemu, pin, require_sharing=True)
        with self.assertRaisesRegex(engine.Blocked, 'supply both'):
            engine.verify_candidate(self.qemu, pin, helper_directory=self.helper)
        pin = self.package(engine.HOST_SHARING)
        self.assertTrue(engine.verify_candidate(self.qemu, pin, require_sharing=True))
        args = {'helper_directory': self.helper}
        helper_pin = self.bundle(self.helper, {'MORPHCLP.EXE': pe(*engine.GUEST_SHARING)})
        with self.assertRaisesRegex(engine.Blocked, 'independent pin'):
            engine.verify_candidate(self.qemu, pin, helper_pin=pin, **args)
        self.assertTrue(engine.verify_candidate(self.qemu, pin, helper_pin=helper_pin, **args))
        helper_pin = self.bundle(self.helper, {'MORPHCLP.EXE': pe(engine.GUEST_SHARING[0])})
        with self.assertRaisesRegex(engine.Blocked, 'current guest sharing'):
            engine.verify_candidate(self.qemu, pin, helper_pin=helper_pin, **args)
        helper_pin = self.bundle(self.helper, {'MORPHCLP.EXE': pe(*engine.GUEST_SHARING, subsystem=2)})
        with self.assertRaisesRegex(engine.Blocked, 'ARM64 console'):
            engine.verify_candidate(self.qemu, pin, helper_pin=helper_pin, **args)

    def test_bounds_without_large_files(self):
        pin = self.package()
        for name, limit, message in (('MANIFEST_LIMIT', 32, 'size limit'),
                                     ('FILE_LIMIT', 32, 'size limit'),
                                     ('PACKAGE_LIMIT', 32, 'total package size'),
                                     ('ENTRY_LIMIT', 4, 'too many directory entries')):
            with self.subTest(name=name), patch.object(engine, name, limit):
                with self.assertRaisesRegex(engine.Blocked, message):
                    engine.verify_candidate(self.qemu, pin)

    def test_rejects_linked_executable_and_parent_traversal(self):
        pin = self.package()
        with self.assertRaisesRegex(engine.Blocked, 'parent traversal'):
            engine.verify_candidate(self.qemu / '..' / self.qemu.name, pin)
        binary = self.qemu / 'qemu-img.exe'
        target = self.root / 'outside.exe'
        try:
            target.hardlink_to(binary)
        except (OSError, NotImplementedError):
            self.skipTest('hard links unavailable on the fixture volume')
        with self.assertRaisesRegex(engine.Blocked, 'regular file with one link'):
            engine.verify_candidate(self.qemu, pin)


if __name__ == '__main__':
    unittest.main()
