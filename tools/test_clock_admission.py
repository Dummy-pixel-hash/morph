"""Reproduce a pre-QMP clock miss without running WHPX, QEMU or a worker."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
import uuid

from clock_admission import ClockAttemptLimit, exhausted
import system_boot_lab as lab
import system_view
import verify_qemu_tpm as tpm


# Same failure shape as the December 26 native restart, without local paths.
MISS = b'''Experimental QEMU package manifest, binaries and firmware match expected SHA256 pins
QEMU: native ARM64; WHPX accelerator available
WARNING: experimental paired SP804 firmware/QEMU required; launch does not verify guest Secure Boot or TPM status.
MORPH: 4096 MiB, 2 vCPU(s), installed disk only (no installer media), WHPX, no fallback (dynamic 64 GiB NVMe disk, no network at launch).
MORPH: process-tree committed-memory cap 5120 MiB
qemu-system-aarch64.exe: -accel whpx: MORPH: no narrow clock interval on both VPs
MORPH: clock calibration summary result=attempt-limit attempts=64 elapsed-ms=62 deadline-expired=0 vp0-attempt=64 vp0=[6,9] vp1-probes=0 pair-attempt=0 pair-vp0=[0,0] vp1=[0,0]
qemu-system-aarch64.exe: -accel whpx: MORPH: dual clock preflight rejected
qemu-system-aarch64.exe: -accel whpx: failed to initialize whpx: Invalid argument
morph: QEMU exited: exit code: 1
'''


class ClockAdmissionTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.capture = self.root/'boot'
        self.capture.mkdir()
        self.log = self.capture/'launcher-stderr.log'
        self.log.write_bytes(MISS)
        self.args = SimpleNamespace(capture_dir=self.capture, iso=None, handoff=self.root/'result.json',
                                    native_input=False, native_view=False, maximum_seconds=900, max_restarts=1)
        self.reset = dict(reason='guest-exited', exit=0, events=[dict(event='SHUTDOWN',
                          data=dict(guest=True, reason='guest-reset'))])
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def test_only_exhausted_search_not_probe_or_hypervisor_failure(self):
        self.assertTrue(exhausted(MISS.replace(b'\n', b'\r\n'), 1))
        paired = MISS.replace(b'vp1-probes=0 pair-attempt=0', b'vp1-probes=3 pair-attempt=31')
        self.assertTrue(exhausted(paired.replace(b'vp1=[0,0]', b'vp1=[1,3]'), 1))
        for bad in (paired, MISS + MISS, MISS[:-6], MISS + b'WHPX: Failed\n',
                    MISS + b'MORPH: dual clock preflight complete\n', MISS + b'MORPH TPM relay failed\n',
                    MISS.replace(b'64', b'63'), MISS.replace(b'vp0=[6,9]', b'vp0=[0,1]'),
                    MISS.replace(b'attempt-limit', b'vp0-probe-failed'),
                    MISS.replace(b'deadline-expired=0', b'deadline-expired=1'),
                    MISS.replace(b'elapsed-ms=62', b'elapsed-ms=6000'),
                    MISS.replace(b'installed disk only', b'installation stage')):
            self.assertFalse(exhausted(bad, 1))
        for code in (0, None, True, -1, 2):
            self.assertFalse(exhausted(MISS, code))

    def test_empty_pipe_and_natural_exit_required(self):
        for output, code, iso, expected in [([], 1, None, ClockAttemptLimit),
                                            ([], 0, None, RuntimeError),
                                            (['not json'], 1, None, RuntimeError),
                                            (['{"event":"STOP"}'], 1, None, RuntimeError),
                                            ([], 1, 'installer.iso', RuntimeError)]:
            proc = MagicMock(stdout=output)
            proc.wait.return_value = code
            self.args.iso = iso
            with self.assertRaises(RuntimeError) as raised:
                lab.run_qmp(self.args, proc, 1)
            self.assertIs(type(raised.exception), expected)
            proc.stdin.write.assert_not_called()
            proc.kill.assert_not_called()

    @patch.object(lab, 'boot_once')
    def test_does_not_retry_initial_launch_or_ordinary_eof(self, boot):
        boot.side_effect = ClockAttemptLimit('initial miss')
        with self.assertRaises(ClockAttemptLimit):
            lab.run(self.args)
        self.assertEqual(boot.call_count, 1)
        boot.reset_mock()
        boot.side_effect = [self.reset, EOFError('QMP closed')]
        with self.assertRaises(EOFError):
            lab.run(self.args)
        self.assertEqual(boot.call_count, 2)

    @patch.object(lab, 'boot_once')
    def test_retries_use_fresh_captures_original_reset_and_deadline(self, boot):
        stop = dict(reason='operator-stop')
        boot.side_effect = [self.reset, ClockAttemptLimit(), ClockAttemptLimit(), stop]
        with patch.object(lab.time, 'monotonic', side_effect=[10, 10, 150, 175, 200]):
            self.assertIs(lab.run(self.args), stop)
        calls = boot.call_args_list[1:]
        self.assertEqual([c.args[0].capture_dir.name for c in calls],
                         ['boot-restart-1', 'boot-restart-1-clock-1', 'boot-restart-1-clock-2'])
        self.assertEqual([c.args[0].maximum_seconds for c in calls], [760, 735, 710])
        self.assertTrue(all(c.args[1] is self.reset and c.args[0].session_deadline == 910 for c in calls))
        self.assertFalse((self.capture/'result.json').exists())

    @patch.object(lab, 'boot_once')
    def test_repeated_rejection_and_deadline_fail_closed(self, boot):
        boot.side_effect = [self.reset] + [ClockAttemptLimit()] * 3
        with self.assertRaisesRegex(ClockAttemptLimit, 'all restart partitions'):
            lab.run(self.args)
        self.assertEqual(boot.call_count, 4)
        boot.reset_mock()
        boot.side_effect = [self.reset, ClockAttemptLimit()]
        with patch.object(lab.time, 'monotonic', side_effect=[0, 0, 830, 841]), \
                self.assertRaisesRegex(RuntimeError, 'Insufficient session time'):
            lab.run(self.args)
        self.assertEqual(boot.call_count, 2)

    def test_viewer_never_routes_input_to_rejected_capture(self):
        log = self.capture.with_suffix('.log')
        log.write_text('Retrying cold restart 1: fresh clock preflight 1/2\n')
        self.assertIsNone(system_view.current(self.capture)[0])
        log.write_text('frame 800x600 ' + 'a'*64 + ' next=action-0001.json boot=1 clock=2 network=nat:ncm\n')
        state, _ = system_view.current(self.capture)
        self.assertEqual(state[0], self.root/'boot-restart-1-clock-2')
        self.assertFalse(system_view.submit(self.capture, (self.capture, *state[1:]), dict(key='ret')))

    def test_clock_miss_requires_untouched_restored_tpm(self):
        key = uuid.uuid4()
        vm = self.root/'MORPH'/'vms'/'win11-lab-test'
        folder = vm/key.hex
        folder.mkdir(parents=True)
        (vm/'tpm.identity').write_bytes(b'placeholder')
        checkpoint = folder/'permanent.dpapi'
        checkpoint.write_bytes(b'sealed')
        args = SimpleNamespace(vm=vm, capture_dir=self.capture, private_disk=True, system_disk='restore',
                               nvme_proof=None, dynamic_disk=True, memory_mib=4096,
                               experimental_hashes=('a'*64, 'b'*64), tpm_lab_worker=(self.log, 'c'*64))
        clean = dict(commands=0, startup=0, pcr_extend=0, errors=0, error_counts={}, restored=True)
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, LOCALAPPDATA=str(self.root)))
            for name in ('preflight', 'validate_profile', 'arm64'):
                stack.enter_context(patch.object(tpm, name))
            stack.enter_context(patch('tpm_state_lab.plain'))
            stack.enter_context(patch.object(tpm, 'available_mib', return_value=8192))
            stack.enter_context(patch.object(tpm, 'worker_digest', return_value='c'*64))
            stack.enter_context(patch.object(tpm, 'fixture_key', return_value=key))
            for changes, expected in [({}, ClockAttemptLimit), (dict(commands=1), ValueError),
                                      (dict(startup=False), ValueError), (dict(restored=False), ValueError),
                                      (dict(errors=1), ValueError), (dict(modified=True), ValueError)]:
                @contextlib.contextmanager
                def relay(*unused, session, **kwargs):
                    yield (None, None, None)
                    if changes.get('modified'):
                        checkpoint.write_bytes(b'changed')
                    (folder/f'summary-{session.hex}.json').write_text(json.dumps(clean | changes))
                with self.subTest(changes=changes), patch.object(tpm, 'relay_pipes', relay), \
                        self.assertRaises(expected):
                    with tpm.boot_pipes(args):
                        raise ClockAttemptLimit()
