"""Offline Start workflow: fake manager, launch checks and controller only."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import desktop_session as desktop


class DesktopSessionTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.name = 'win11-lab-check'
        self.vm = self.root/'vms'/self.name
        self.config = dict(schema='MORPH-DESKTOP-1', vm=self.name,
                           morph=str(self.root/'launcher/morph.exe'), morph_pin='a'*64,
                           qemu=str(self.root/'qemu/qemu-system-aarch64.exe'), manifest='b'*64,
                           worker=str(self.root/'tpm/morph-tpm-lab.exe'), worker_pin='c'*64,
                           firmware=str(self.root/'code.fd'), vars=str(self.root/'vars.fd'),
                           handoff=str(self.root/'setup/result.json'), handoff_pin='d'*64,
                           engine_receipt='e'*64)
        self.args = NS(profile=self.root/'desktop.json', profile_pin='', check_only=False,
                       manager=self.root/'manager/morph.exe', manager_pin='f'*64)
        self.save()
        self.stack.enter_context(patch.object(desktop, 'ROOT', self.root))
        self.preflight = self.stack.enter_context(patch.object(desktop.lab, 'preflight'))
        self.run_vm = self.stack.enter_context(patch.object(desktop.lab, 'run'))
        self.gui = self.stack.enter_context(patch.object(desktop.subprocess, 'run'))
        self.run_vm.return_value = {'guest_shutdown': True}
        self.gui.return_value = NS(returncode=0, stdout=b'MORPH_START_V1 win11-lab-check\r\n')

    def save(self, raw=None):
        if raw is None:
            raw = json.dumps(self.config).encode()
        self.args.profile.write_bytes(raw)
        self.args.profile_pin = desktop.digest(raw)

    def load(self):
        return desktop.load_profile(self.args.profile, self.args.profile_pin)

    def test_closed_profile_schema_and_exact_hash(self):
        valid = self.args.profile.read_bytes()
        self.assertEqual(self.load().vm, self.name)
        self.args.profile.write_bytes(valid + b' ')
        with self.assertRaisesRegex(ValueError, 'pin mismatch'):
            self.load()
        for bad in (dict(vm='../another'), dict(network='nat'), dict(iso='setup.iso'),
                    dict(max_restarts=1), dict(engine_receipt=None), dict(handoff='result.json'),
                    dict(vm='win11-lab-a\n'), dict(launcher_args=['--diagnostic-tcg']),
                    dict(morph=str(self.root/'other.exe')), dict(worker_pin='bad')):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.save(json.dumps(self.config | bad).encode())
                self.load()
        for raw in (valid[:-1]+b',"vm":"win11-lab-another"}', b' '*16385, b'{}'):
            with self.assertRaises(ValueError):
                self.save(raw)
                self.load()
        self.gui.assert_not_called()
        self.run_vm.assert_not_called()

    def test_policy_and_binary_recipe(self):
        a = desktop.session_args(self.load(), self.vm, self.root/'new')
        self.assertIsNone(a.iso)
        self.assertEqual((a.maximum_seconds, a.max_restarts, a.network), (3600, 0, 'off'))
        self.assertFalse(a.shared_clipboard or a.clipboard_helper_pin or a.adapter or a.firmware_menu)
        self.assertTrue(a.native_input and a.native_view and a.native_d3d11)
        cmd = desktop.lab.binary_recipe(a, (11, 12), [])
        self.assertEqual(cmd[1], 'disk-boot')
        self.assertIn('--experimental-native-d3d11', cmd)
        self.assertNotIn('--diagnostic-tcg', cmd)
        self.assertNotIn('--experimental-firmware-menu', cmd)

    def test_pending_transaction_and_handoff_changes_block_approval(self):
        history = self.vm/'engine-history'
        history.mkdir(parents=True)
        marker = history/'unfinished.pending'
        marker.write_bytes(b'incomplete')
        with patch.object(desktop.engine, 'managed_vm', return_value=self.vm):
            with self.assertRaisesRegex(ValueError, 'transition'):
                desktop.review(self.load())
            marker.unlink()
            evidence = Path(self.config['handoff'])
            evidence.parent.mkdir()
            evidence.write_bytes(b'{}')
            with self.assertRaisesRegex(ValueError, 'evidence changed'):
                desktop.review(self.load())
        self.run_vm.assert_not_called()
        self.gui.assert_not_called()

    @unittest.skipUnless(os.name == 'nt', 'Windows receipt and file validation')
    def test_profile_matches_a_reviewed_upgrade_without_executing_binaries(self):
        from engine_transition import encode, receipt_path, recovery_path
        import hashlib
        import struct
        (self.vm/'engine-history').mkdir(parents=True)
        # Minimal, non-runnable headers exercise the existing offline pin checks.
        pe = b'MZ' + bytes(58) + struct.pack('<I', 64) + b'PE\0\0\x64\xaa'
        for member in ('morph', 'worker', 'qemu', 'firmware', 'vars'):
            path = Path(self.config[member])
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(pe)
        self.config['morph_pin'] = desktop.digest(pe)
        self.config['worker_pin'] = desktop.digest(b'morph-tpm-lab.exe\0' + hashlib.sha256(pe).digest())
        qemu = Path(self.config['qemu'])
        qemu.write_bytes(pe + desktop.system_graphics.FIRST_PRESENT + b'x-morph-stats\0')
        manifest = f'{desktop.digest(qemu.read_bytes())} *{qemu.name}\n'.encode()
        (qemu.parent/'SHA256SUMS').write_bytes(manifest)
        self.config['manifest'] = desktop.digest(manifest)
        binding = (f'MORPH-TPM-1\nid=aaaaaaaaaaaa4aaa8aaaaaaaaaaaaaaa\nworker={self.config["worker_pin"]}\n'
                   f'manifest={"1" * 64}\ndisk=00000001:0000000000000002:{desktop.lab.CAPACITY}\n'
                   'flash=00000001:0000000000000003:67108864\n').encode()
        handoff = encode(dict(iso_attached=True, reason='guest-exited', exit=0,
                              launcher_sha256='2'*64, vm_binding_sha256=desktop.digest(binding),
                              gate_verified=True, storage_guard_verified=True, initial_allocated=0,
                              final_allocated=1234, events=[dict(event='SHUTDOWN',
                              data=dict(guest=True, reason='guest-reset'))],
                              tpm_relay=dict(restored=True, startup=1, pcr_extend=10)))
        evidence = Path(self.config['handoff'])
        evidence.parent.mkdir()
        evidence.write_bytes(handoff)
        self.config['handoff_pin'] = desktop.digest(handoff)
        args = NS(original_manifest='1'*64, new_manifest=self.config['manifest'], original_pin='2'*64,
                  new_pin=self.config['morph_pin'], worker_pin=self.config['worker_pin'], rollback=None)
        receipt, current = desktop.engine.prepare(args, self.vm, binding, handoff, {})
        self.config['engine_receipt'] = desktop.digest(receipt)
        receipt_path(self.vm, self.config['engine_receipt']).write_bytes(receipt)
        recovery_path(self.vm, desktop.digest(binding)).write_bytes(binding)
        (self.vm/'tpm.identity').write_bytes(current)
        self.save()
        with patch.object(desktop.engine, 'managed_vm', return_value=self.vm), \
                patch.object(desktop, 'verify_image') as image:
            self.assertEqual(desktop.review(self.load()), self.vm)
            self.assertEqual([call.args[1] for call in image.call_args_list], [desktop.CODE, desktop.ENROLLED])
            qemu.write_bytes(pe)
            with self.assertRaises(desktop.inputs.Blocked):
                desktop.review(self.load())
            (self.vm/'tpm.identity').write_bytes(binding)
            with self.assertRaisesRegex(ValueError, 'receipt does not match'):
                desktop.review(self.load())
        self.gui.assert_not_called()
        self.run_vm.assert_not_called()

    def test_missing_or_changed_profile_is_not_echoed(self):
        text = io.StringIO()
        with contextlib.redirect_stderr(text):
            self.assertEqual(desktop.main(['--profile', str(self.args.profile), '--profile-pin', '0'*64,
                                           '--check-only']), 1)
        self.assertNotIn(str(self.root), text.getvalue())
        self.gui.assert_not_called()
        self.run_vm.assert_not_called()

    def test_resource_stop_reports_cause_without_paths(self):
        for detail, expected in [('host-storage', '20 GiB reserve'), ('host-ram', 'host RAM'),
                                 ('private info', 'host resource guard')]:
            text = io.StringIO()
            with self.subTest(detail=detail), contextlib.redirect_stderr(text), \
                    patch.object(desktop, 'run', side_effect=desktop.lab.ResourceGuardStop(detail)):
                code = desktop.main(['--profile', str(self.args.profile), '--profile-pin', '0'*64,
                                     '--manager', str(self.args.manager), '--manager-pin', 'f'*64])
                self.assertEqual(code, 1)
                self.assertIn(expected, text.getvalue())
                self.assertNotIn('private info', text.getvalue())
                self.assertNotIn(str(self.root), text.getvalue())

    def simulate(self):
        self.review = self.stack.enter_context(patch.object(desktop, 'review', return_value=self.vm))
        self.stack.enter_context(patch.object(desktop.sys, 'version_info', (3, 14)))
        self.stack.enter_context(patch.object(desktop.inputs, 'launcher'))
        self.stack.enter_context(patch.object(desktop.engine, 'locked_file', side_effect=lambda path: contextlib.nullcontext()))
        self.stack.enter_context(patch.object(desktop.subprocess, 'CREATE_NO_WINDOW', 0, create=True))
        self.allocation = self.stack.enter_context(patch.object(desktop.lab, 'disk_allocation', return_value=2**34))
        self.resources = self.stack.enter_context(patch.object(desktop.lab, 'check_resources', return_value=True))
        (self.root/'target').mkdir()
        for path in [self.args.manager, Path(self.config['morph']), Path(self.config['handoff'])]:
            path.parent.mkdir()
            path.write_bytes(b'not executable')

    @unittest.skipUnless(os.name == 'nt', 'Windows UI gate')
    def test_check_only_and_cancel_never_execute_vm(self):
        self.simulate()
        self.args.check_only = True
        self.assertIn('No VM started', desktop.run(self.args))
        self.gui.assert_not_called()
        self.preflight.assert_not_called()
        self.args.check_only = False
        self.gui.return_value.stdout = b''
        self.assertIn('Cancelled', desktop.run(self.args))
        self.assertEqual(self.gui.call_args.args[0], [self.args.manager, 'manager', '--select-start', self.name])
        self.assertFalse((self.root/'target/desktop-sessions').exists())
        self.allocation.assert_not_called()
        self.run_vm.assert_not_called()

    @unittest.skipUnless(os.name == 'nt', 'Windows UI gate')
    def test_only_exact_click_token_is_accepted(self):
        self.simulate()
        token = self.gui.return_value.stdout
        for code, output in ((1, token), (0, token * 2), (0, token.strip()),
                             (0, b'OK\n'), (0, b'MORPH_START_V1 win11-lab-other\n')):
            self.gui.return_value = NS(returncode=code, stdout=output)
            with self.subTest(output=output), self.assertRaises(ValueError):
                desktop.run(self.args)
        self.run_vm.assert_not_called()
        self.allocation.assert_not_called()

    @unittest.skipUnless(os.name == 'nt', 'Windows UI gate')
    def test_changed_profile_after_approval_is_rejected(self):
        self.simulate()
        def change(*args, **kwargs):
            self.args.profile.write_bytes(b'{}')
            return self.gui.return_value
        self.gui.side_effect = change
        with self.assertRaisesRegex(ValueError, 'pin mismatch'):
            desktop.run(self.args)
        self.run_vm.assert_not_called()
        self.allocation.assert_not_called()

    @unittest.skipUnless(os.name == 'nt', 'Windows UI gate')
    def test_resource_drop_and_blank_disk_veto_click(self):
        self.simulate()
        self.resources.return_value = False
        with self.assertRaisesRegex(ValueError, 'unavailable'):
            desktop.run(self.args)
        self.resources.assert_called_once_with(self.vm, 2**34, interactive=True)
        self.resources.return_value = True
        self.allocation.return_value = 0
        with self.assertRaisesRegex(ValueError, 'unavailable'):
            desktop.run(self.args)
        self.run_vm.assert_not_called()

    @unittest.skipUnless(os.name == 'nt', 'Windows UI gate')
    def test_one_click_one_bounded_run_no_reboot(self):
        self.simulate()
        self.assertEqual(desktop.run(self.args), 'Windows shut down.')
        self.assertEqual(self.review.call_count, 2)
        self.run_vm.assert_called_once()
        attempt = self.run_vm.call_args.args[0]
        self.assertEqual(attempt.vm, self.vm)
        self.assertEqual(attempt.engine_receipt, self.config['engine_receipt'])
        self.assertEqual(attempt.capture_dir.parent, self.root/'target/desktop-sessions')
        self.assertTrue(attempt.capture_dir.with_suffix('.log').is_file())
        self.run_vm.return_value = dict(guest_restart=True)
        self.assertIn('requested a restart', desktop.run(self.args))
        self.assertEqual(self.run_vm.call_count, 2)
        self.assertNotEqual(self.run_vm.call_args.args[0].capture_dir, attempt.capture_dir)
