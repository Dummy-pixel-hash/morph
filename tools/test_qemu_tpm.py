"""Fast TPM lab controls, no QEMU, libtpms or operating system media."""
from io import BytesIO
from pathlib import Path
import tempfile
import types
import unittest
import uuid
from unittest.mock import Mock, patch

from enroll_lab_keys import CODE, ENROLLED
from tpm_relay_lab import relay, worker_budget
from verify_qemu_tpm import boot_pipes, check_inventory, fixture_key, validate_profile, worker_digest
from verify_tpm_checkpoint import transact
from verify_tpm_worker import command, frame, u32


class BackendTests(unittest.TestCase):
    def test_tpm_watchdog_fits_only_bounded_restored_system_boot(self):
        base = dict(boot=True, restore=True, root_name='win11-lab-test')
        self.assertEqual(worker_budget(**base), 300)
        self.assertEqual(worker_budget(**(base | dict(boot=False))), 20)
        for seconds in (60, 900, 1200, 3600):
            self.assertEqual(worker_budget(**base, system_window=seconds), seconds + 90)
        for invalid in [dict(system_window=v) for v in (0, 59, 3601, True, '900')]+[
                dict(boot=False), dict(restore=False), dict(root_name='other')]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                worker_budget(**(base | dict(system_window=900) | invalid))

    def test_system_controller_detects_tpm_transport_failure(self):
        from system_boot_lab import LiveStderr
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp)/'launcher-stderr.log'
            live = LiveStderr()
            log.write_bytes(b'x'*24000 + b'QEMU: MORPH TPM relay')
            live.update(log)
            self.assertFalse(live.tpm_failed)
            with log.open('ab') as f:
                f.write(b' failed\n' + b'x'*32768)
            live.update(log)
            self.assertTrue(live.tpm_failed)
            self.assertFalse(live.storage_blocked)

    def test_reject_absent_duplicate_or_unexpected_backend(self):
        device = {'id': 'lab', 'model': 'tpm-tis', 'options': {'type': 'morph'}}
        replies = {'query-tpm-types': ['morph'], 'query-tpm': [device]}
        check_inventory(replies.__getitem__)
        for types_, devices in [([], []), (['morph', 'passthrough'], [device]),
                                (['morph'], []), (['morph'], [device, device]),
                                (['morph'], [dict(device, model='tpm-crb')]),
                                (['morph'], [dict(device, options={'type': 'emulator'})])]:
            with self.subTest(types=types_, devices=devices), self.assertRaises(ValueError):
                check_inventory({'query-tpm-types': types_, 'query-tpm': devices}.__getitem__)

    def test_disallow_wrong_boot_profile_before_worker(self):
        profile = dict(dual_gate=True, boot_security='tpm-driver', private_disk=False,
                       nvme_proof=None, diskpart=False, experimental_hashes=['a' * 64, CODE],
                       experimental_vars_template=['vars.fd', ENROLLED], boot_seconds=210)
        with patch('verify_qemu_tpm.preflight') as preflight:
            for change in [dict(dual_gate=False), dict(boot_seconds=241), dict(private_disk=True),
                           dict(boot_security=None), dict(nvme_proof='create'), dict(diskpart=True),
                           dict(experimental_vars_template=['vars.fd', 'b' * 64]),
                           dict(experimental_hashes=['a' * 64, 'b' * 64])]:
                with self.subTest(change=change), self.assertRaises(ValueError):
                    with boot_pipes(types.SimpleNamespace(**(profile | change))):
                        self.fail('Invalid boot admitted')
            preflight.assert_not_called()

    def test_combined_profile_requires_fixed_ram_lock_and_fixture(self):
        profile = dict(dual_gate=True, private_disk=True, nvme_proof='create', boot_security=None,
                       diskpart=False, boot_seconds=210, experimental_hashes=['a' * 64, CODE],
                       experimental_vars_template=['vars.fd', ENROLLED], verify_lock=True,
                       trace_io=True, memory_mib=4096, vm=Path('nvme-lab-tpm-01'))
        for proof, query in [('create', None), ('read', None), (None, 'secureboot'), (None, 'tpm-driver')]:
            validate_profile(types.SimpleNamespace(**(profile | dict(nvme_proof=proof, boot_security=query))))
        dynamic = profile | dict(dynamic_disk=True, vm=Path('nvme-lab-tpm-dyn-01'))
        validate_profile(types.SimpleNamespace(**dynamic))
        validate_profile(types.SimpleNamespace(**(dynamic | dict(nvme_proof='retry'))))
        for change in [dict(dynamic_disk=True), dict(vm=dynamic['vm']), dict(nvme_proof='retry'),
                       dict(verify_lock=False), dict(trace_io=False), dict(memory_mib=2048),
                       dict(vm=Path('nvme-lab-old')), dict(vm=Path('nvme-lab-tpm-')),
                       dict(nvme_proof=None), dict(boot_security='tpm-driver'), dict(private_disk=False)]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_profile(types.SimpleNamespace(**(profile | change)))

    def test_system_disk_is_not_a_marker_fixture(self):
        profile = dict(dual_gate=True, private_disk=True, dynamic_disk=True, system_disk='create',
                       disk_inventory=True, nvme_proof=None, boot_security=None, diskpart=False,
                       experimental_hashes=['a' * 64, CODE], experimental_vars_template=['vars.fd', ENROLLED],
                       boot_seconds=210, verify_lock=True, trace_io=True, memory_mib=4096,
                       vm=Path('win11-lab-test'))
        validate_profile(types.SimpleNamespace(**profile))
        validate_profile(types.SimpleNamespace(**(profile | dict(system_disk='restore', disk_inventory=False,
                                                               boot_security='tpm-driver'))))
        for change in [dict(nvme_proof='create'), dict(nvme_proof='retry'), dict(memory_mib=2048),
                       dict(dynamic_disk=False), dict(private_disk=False), dict(verify_lock=False),
                       dict(disk_inventory=False), dict(vm=Path('nvme-lab-tpm-dyn-01'))]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_profile(types.SimpleNamespace(**(profile | change)))

    def test_fixture_identity_is_canonical_and_pinned(self):
        key = uuid.uuid4()
        worker, manifest = 'b' * 64, 'a' * 64
        record = (f'MORPH-TPM-1\nid={key.hex}\nworker={worker}\nmanifest={manifest}\n'
                  'disk=00000001:0000000000000002:268435456\nflash=00000001:0000000000000003:67108864\n')
        self.assertEqual(fixture_key(record, worker, manifest), key)
        dynamic = record.replace('268435456', '68719476736')
        self.assertEqual(fixture_key(dynamic, worker, manifest, True), key)
        with self.assertRaises(ValueError):
            fixture_key(record, worker, manifest, True)
        with self.assertRaises(ValueError):
            fixture_key(dynamic, worker, manifest)
        for bad in [record[:-1], record + 'extra\n', record.replace(key.hex, '0' * 32),
                    record.replace(key.hex, '../other'), record.replace(worker, manifest),
                    record.replace(manifest, worker), record.replace('268435456', '1'),
                    record.replace('67108864', '1'), record.replace('flash=', 'disk=')]:
            with self.assertRaises(ValueError):
                fixture_key(bad, worker, manifest)

    def test_worker_fingerprint_covers_dependencies_and_inventory(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / 'morph-tpm-lab.exe'
            exe.write_bytes(b'worker')
            dll = exe.with_name('a.dll')
            dll.write_bytes(b'first')
            digest = worker_digest(exe)
            dll.write_bytes(b'second')
            self.assertNotEqual(digest, worker_digest(exe))
            dll.write_bytes(b'first')
            exe.with_name('b.DLL').write_bytes(b'extra')
            self.assertNotEqual(digest, worker_digest(exe))

    def test_commit_failure_never_releases_response(self):
        packet = command(0x144, b'\0\0')
        success = bytes.fromhex('8001 0000000a 00000000')
        child = types.SimpleNamespace(stdin=BytesIO(), stdout=BytesIO(frame(b'S', b'state') + frame(b'C', success)))
        with self.assertRaises(OSError):
            transact(child, packet, None, locality=0, commit=Mock(side_effect=OSError('disk full')))
        self.assertEqual(child.stdin.getvalue(), frame(b'L', b'\0' + packet) + frame(b'N'))
        self.assertEqual(child.stdout.read(), frame(b'C', success))

    def test_relay_counts_success_and_tpm_errors_separately(self):
        success = bytes.fromhex('8001 0000000a 00000000')
        error = bytes.fromhex('8001 0000000a 0000018b')
        requests = b''.join(frame(b'\0', command(cc)) for cc in (0x144, 0x182, 0x173))
        replies = b''.join(frame(b'S', b'') + frame(b'C', data) for data in (success, success, error))
        child = types.SimpleNamespace(stdin=BytesIO(), stdout=BytesIO(replies), poll=lambda: None)
        output = BytesIO()
        summary = relay(BytesIO(requests), output, child, Mock(), None)
        self.assertEqual(summary, dict(startup=1, pcr_extend=1, errors=1, commands=3,
                                       error_counts={'0x173/0x18b': 1}))
        self.assertEqual(output.getvalue(), (u32(10) + success) * 2 + u32(10) + error)
