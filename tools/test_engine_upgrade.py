"""Offline upgrade fixtures: temporary metadata only; never open a real VM."""
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import engine_transition as transition
import engine_upgrade as upgrade
import system_boot_lab as lab


class TransitionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.vm = Path(tmp.name)/'win11-lab-synthetic'
        self.vm.mkdir()
        self.args = SimpleNamespace(original_manifest='a'*64, new_manifest='b'*64,
                                    original_pin='c'*64, new_pin='d'*64, worker_pin='e'*64,
                                    rollback=None)
        self.source = (f'MORPH-TPM-1\nid=aaaaaaaaaaaa4aaa8aaaaaaaaaaaaaaa\nworker={"e"*64}\n'
                       f'manifest={"a"*64}\ndisk=00000001:0000000000000002:{lab.CAPACITY}\n'
                       'flash=00000001:0000000000000003:67108864\n').encode()
        self.target = self.source.replace(b'a'*64, b'b'*64)
        self.identity = self.vm/'tpm.identity'
        self.identity.write_bytes(self.source)
        self.evidence = transition.encode(dict(iso_attached=True, reason='guest-exited', exit=0,
            launcher_sha256=self.args.original_pin, vm_binding_sha256=transition.digest(self.source),
            gate_verified=True, storage_guard_verified=True, initial_allocated=0, final_allocated=1234,
            events=[dict(event='SHUTDOWN', data=dict(guest=True, reason='guest-reset'))],
            tpm_relay=dict(restored=True, startup=1, pcr_extend=10)))
        self.state = dict(binding_file='file1', allocated=1234, disk_modified=100,
                          nvram='1'*64, sealed='2'*64)

    def plan(self, **kwargs):
        record, target = upgrade.prepare(self.args, self.vm, self.identity.read_bytes(),
                                         self.evidence, self.state | kwargs)
        return record, target, transition.digest(record)

    def test_plan_is_deterministic_and_only_manifest_changes(self):
        plan, target, pin = self.plan()
        self.assertEqual(target, self.target)
        self.assertEqual(self.plan(), (plan, target, pin))
        self.assertEqual(list(self.vm.iterdir()), [self.identity])
        for key in self.state:
            self.assertNotEqual(self.plan(**{key: 'changed'})[2], pin)
        with self.assertRaises(ValueError):
            upgrade.publish(self.vm, self.source, target, plan, 'f'*64)
        self.assertEqual(list(self.vm.iterdir()), [self.identity])

    def test_wrong_worker_manifest_or_setup_denied(self):
        for key in ('original_manifest', 'original_pin', 'worker_pin'):
            with patch.object(self.args, key, '9'*64), self.assertRaises(ValueError):
                self.plan()
        with patch.object(self.args, 'new_manifest', self.args.original_manifest), self.assertRaises(ValueError):
            self.plan()
        for change in (dict(reason='resource-guard'), dict(iso_attached=False), dict(gate_verified=False),
                       dict(vm_binding_sha256='0'*64), dict(storage_guard_verified=False)):
            evidence = transition.encode(json.loads(self.evidence) | change)
            with self.subTest(change=change), self.assertRaises((ValueError, RuntimeError)):
                upgrade.prepare(self.args, self.vm, self.source, evidence, self.state)
        with self.assertRaises(ValueError):
            transition.change_manifest(self.source + b'extra\n', 'e'*64, 'a'*64, 'b'*64)

    def test_receipt_not_accepted_for_iso(self):
        args = SimpleNamespace(engine_receipt='0'*64, iso=Path('installer.iso'))
        with self.assertRaisesRegex(RuntimeError, 'disk-only'):
            lab.run(args)

    @unittest.skipUnless(os.name == 'nt', 'Win32 write-through publication')
    def test_original_handoff_chain_and_explicit_rollback(self):
        record, target, pin = self.plan()
        upgrade.publish(self.vm, self.source, target, record, pin)
        self.assertEqual(self.identity.read_bytes(), self.target)
        self.assertEqual(transition.recovery_path(self.vm, transition.digest(self.source)).read_bytes(), self.source)
        with self.assertRaises(RuntimeError):
            lab.check_handoff(json.loads(self.evidence), transition.digest(self.target))
        args = [self.vm, self.target, 'b'*64, 'e'*64, 'd'*64, self.evidence, pin]
        original = transition.reviewed_identity(*args)
        lab.check_handoff(json.loads(self.evidence), original)
        self.assertEqual(original, transition.digest(self.source))
        for index, bad in [(1, self.target.replace(b':0000000000000002:', b':0000000000000004:')),
                           (2, '9'*64), (3, '9'*64), (4, '9'*64), (5, self.evidence + b' '), (6, '../')]:
            with self.subTest(index=index), self.assertRaises(ValueError):
                transition.reviewed_identity(*args[:index], bad, *args[index+1:])
        self.args.rollback = pin
        reverse, restored, reverse_pin = self.plan(binding_file='file2', allocated=5678)
        self.assertNotEqual(pin, reverse_pin)
        self.assertEqual(restored, self.source)
        upgrade.publish(self.vm, target, restored, reverse, reverse_pin)
        self.assertEqual(self.identity.read_bytes(), self.source)
        self.assertEqual(transition.receipt_path(self.vm, pin).read_bytes(), record)
        self.assertEqual(transition.receipt_path(self.vm, reverse_pin).read_bytes(), reverse)
        with self.assertRaises(ValueError):
            transition.reviewed_identity(self.vm, restored, *args[2:])

    @unittest.skipUnless(os.name == 'nt', 'Win32 write-through publication')
    def test_interrupt_before_commit_is_retryable_and_history_is_not_replaced(self):
        record, changed, pin = self.plan()
        real_move = upgrade.move_file
        def fail_commit(source, target, *, replace=False):
            if replace:
                raise OSError('simulated interruption')
            real_move(source, target)
        with patch.object(upgrade, 'move_file', side_effect=fail_commit), self.assertRaises(OSError):
            upgrade.publish(self.vm, self.source, changed, record, pin)
        self.assertEqual(self.identity.read_bytes(), self.source)
        self.assertEqual(transition.receipt_path(self.vm, pin).read_bytes(), record)
        upgrade.publish(self.vm, self.source, changed, record, pin)
        self.assertEqual(self.identity.read_bytes(), self.target)
        with self.assertRaises(ValueError):
            upgrade.publish(self.vm, self.source, changed, record, pin)
        transition.receipt_path(self.vm, pin).write_bytes(b'corrupt')
        with self.assertRaises(ValueError):
            transition.load_receipt(self.vm, pin)

    @unittest.skipUnless(os.name == 'nt', 'Win32 exclusive leases')
    def test_lease_and_replacement_protection(self):
        lock = self.vm/'writer.lock'
        lock.touch()
        with upgrade.locked_file(lock, lease=True):
            with self.assertRaises(OSError), upgrade.locked_file(lock, lease=True):
                pass
        with upgrade.locked_file(self.identity) as (identity, info, _, _):
            self.assertRegex(identity, r'^[0-9a-f]{8}:[0-9a-f]{16}$')
            self.assertEqual(info.size, len(self.source))
            with self.assertRaises(OSError):
                self.identity.write_bytes(b'changed')
        os.link(self.identity, self.vm/'copy')
        with self.assertRaises(ValueError), upgrade.locked_file(self.identity):
            pass
