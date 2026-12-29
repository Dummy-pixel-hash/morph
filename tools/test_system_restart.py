"""Offline cold restart simulations. No QEMU, TPM worker or VM is started."""
import contextlib
import hashlib
import io
import json
import queue
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import system_boot_lab as lab
import system_view as viewer


class RestartTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.args = SimpleNamespace(native_view=False, native_input=False, iso=None,
                                    handoff=root/'setup'/'result.json', capture_dir=root/'boot',
                                    maximum_seconds=900, max_restarts=2, morph_pin='a' * 64)
        self.reset = dict(event='SHUTDOWN', data=dict(guest=True, reason='guest-reset'))
        self.record = dict(reason='guest-exited', exit=0, guest_restart=True, events=[self.reset],
                           shutdown_count=1, gate_verified=True, storage_guard_verified=True,
                           iso_attached=False, final_allocated=2**34, vm_binding_sha256='b' * 64,
                           launcher_sha256=self.args.morph_pin,
                           tpm_relay=dict(restored=True, startup=1, pcr_extend=80))

    def test_restart_evidence_and_exact_reopened_disk(self):
        def check(record, identity='b' * 64, launcher='a' * 64, allocated=2**34):
            lab.check_disk_restart(record, identity, launcher, allocated)
        check(self.record)
        for change in (dict(iso_attached=True), dict(gate_verified=False), dict(exit=1),
                       dict(shutdown_count=2), dict(events=[]), dict(guest_restart=False),
                       dict(storage_guard_verified=False), dict(tpm_relay=None),
                       dict(tpm_relay=dict(restored=True, startup=True, pcr_extend=80)),
                       dict(tpm_relay=dict(restored=True, startup=1, pcr_extend=0)),
                       dict(tpm_relay=dict(restored=False, startup=1, pcr_extend=80))):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                check(self.record | change)
        for change in (dict(identity='c' * 64), dict(launcher='d' * 64), dict(allocated=2**34+1)):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                check(self.record, **change)

    def test_duplicate_shutdown_before_recent_event_ring_is_not_lost(self):
        directory = self.args.capture_dir
        directory.mkdir()
        (directory/'launcher-stderr.log').write_bytes(
            b'MORPH: dual clock bounds accepted attempt=1\nMORPH: dual clock preflight complete\n')
        args = SimpleNamespace(capture_dir=directory, vm=directory, native_view=True,
                               maximum_seconds=120, optical_ref=None)
        replies = [{}, [], {'base-memory': 4096 << 20}, [{'target': 'aarch64'}] * 2]
        messages = [{'QMP': {}}, self.reset]
        messages.extend(dict(id=i, **{'return': reply}) for i, reply in enumerate(replies, 1))
        messages.extend([{'event': 'STOP'}] * 4096 + [self.reset])
        proc = MagicMock()
        proc.stdout = [json.dumps(item) for item in messages]
        proc.poll.return_value = proc.wait.return_value = 0
        inbox = MagicMock(wraps=lab.queue.Queue())
        with patch.object(lab, 'check_inventory'), patch.object(lab, 'validate_blocks', return_value=1), \
                patch.object(lab, 'available_mib', return_value=4096), \
                patch.object(lab.queue, 'Queue', return_value=inbox):
            record = lab.run_qmp(args, proc, 1)
        # Only the greeting, replies and EOF cross the thread-safe queue.
        self.assertEqual(inbox.put.call_count, len(replies) + 2)
        self.assertEqual(record['events'], [{'event': 'STOP', 'data': {}}] * 31 + [self.reset])
        self.assertEqual(record['shutdown_count'], 2)
        self.assertFalse(lab.guest_restart(record))

    def test_shutdown_requires_clean_stream_even_beyond_recent_history(self):
        directory = self.args.capture_dir
        directory.mkdir()
        log = directory/'launcher-stderr.log'
        gate = b'MORPH: dual clock bounds accepted attempt=1\nMORPH: dual clock preflight complete\n'
        args = SimpleNamespace(capture_dir=directory, vm=directory, iso=None, native_view=True,
                               maximum_seconds=120, optical_ref=None)
        replies = [{}, [], {'base-memory': 4096 << 20}, [{'target': 'aarch64'}] * 2, {'running': True}]
        start = [json.dumps({'QMP': {}})] + [json.dumps({'id': i, 'return': v})
                                               for i, v in enumerate(replies, 1)]
        shutdown = dict(event='SHUTDOWN', data=dict(guest=True, reason='guest-shutdown'))
        noise = [json.dumps(dict(event='DEVICE_DELETED'))] * 40
        for conflict in (None, 'SHUTDOWN', 'RESET', 'WATCHDOG', 'POWERDOWN', 'STOP', 'SUSPEND_DISK',
                         'GUEST_PANICKED', 'malformed', 'duplicate-key', 'close', 'storage', 'tpm', 'graphics'):
            with self.subTest(conflict=conflict), contextlib.ExitStack() as stack:
                log.write_bytes(gate + lab.system_graphics.WINDOW + b'\n' + lab.system_graphics.FIRST_PRESENT + b'\n')
                args.native_d3d11 = True
                proc = MagicMock()
                proc.poll.side_effect = [None, 0, 0]
                proc.wait.return_value = 0
                prefix = []
                if conflict == 'malformed':
                    prefix = ['{"event":"SHUTDOWN"']
                elif conflict == 'duplicate-key':
                    prefix = ['{"event":"SHUTDOWN","event":"DEVICE_DELETED"}']
                elif conflict in ('close', 'storage', 'tpm', 'graphics'):
                    marker = {'close': b'MORPH: native ramfb close requested', 'storage': lab.GUARD_FAILURE,
                              'tpm': lab.TPM_FAILURE, 'graphics': lab.system_graphics.FAILURE}[conflict]
                    def late_failure(timeout):
                        with log.open('ab') as stream:
                            stream.write(marker + b'\n')
                        return 0
                    proc.wait.side_effect = late_failure
                elif conflict:
                    prefix = [json.dumps(dict(event=conflict))]
                proc.stdout = start + prefix + noise + [json.dumps(shutdown)]
                stack.enter_context(patch.object(lab, 'check_inventory'))
                stack.enter_context(patch.object(lab, 'validate_blocks', return_value=1))
                stack.enter_context(patch.object(lab, 'available_mib', return_value=4096))
                stack.enter_context(patch.object(lab.shutil, 'disk_usage', return_value=SimpleNamespace(free=100 << 30)))
                stack.enter_context(patch.object(lab.time, 'sleep'))
                record = self.record | lab.run_qmp(args, proc, 1)
                self.assertEqual(len(record['events']), 32)
                self.assertEqual(record['shutdown_count'], 2 if conflict == 'SHUTDOWN' else 1)
                self.assertEqual(lab.guest_shutdown(record), conflict is None)
                self.assertFalse(lab.guest_restart(record))
                self.assertNotIn('quit', [json.loads(c.args[0])['execute'] for c in proc.stdin.write.call_args_list])

    def test_network_pause_and_recovered_ram_pause_before_shutdown(self):
        directory = self.args.capture_dir
        directory.mkdir()
        (directory/'launcher-stderr.log').write_bytes(
            b'MORPH: dual clock bounds accepted attempt=1\nMORPH: dual clock preflight complete\n'
            b'MORPH: native ramfb window created\n')
        args = SimpleNamespace(capture_dir=directory, vm=directory, iso=None, native_view=True,
                               maximum_seconds=120, optical_ref=None, network='nat', adapter='ncm',
                               network_identity='a' * 64)
        running, paused = {'running': True}, {'running': False, 'status': 'paused'}
        def attach(execute, *args):
            execute('stop')
            execute('cont')
        for recover, events, clean in [
                (False, ['STOP', 'RESUME'], True),
                (True, ['STOP', 'RESUME'] * 2, True),
                (False, ['STOP', 'RESUME'] * 2, False),
                (False, ['RESUME', 'STOP'], False),
                (False, ['STOP'], False),
                (False, [], False),
                (True, ['STOP', 'STOP', 'RESUME', 'RESUME'], False),
                (False, ['early', 'STOP', 'RESUME'], False)]:
            with self.subTest(events=events, recover=recover), contextlib.ExitStack() as stack:
                proc = MagicMock()
                proc.poll.side_effect = [None] * (2 if recover else 1) + [0, 0]
                proc.wait.return_value = 0
                replies = [{}, [], {'base-memory': 4096 << 20}, [{'target': 'aarch64'}] * 2]
                if recover:
                    replies.extend([running, {}, paused, paused, {}])
                replies.extend([{}, {}, running])
                requests = queue.SimpleQueue()
                proc.stdin.write.side_effect = lambda line: requests.put(json.loads(line))
                def stream():
                    yield json.dumps({'QMP': {}})
                    transitions = iter(events)
                    if events[:1] == ['early']:
                        next(transitions)
                        for event in transitions:  # unsolicited pair before controller stop
                            yield json.dumps({'event': event})
                    for value in replies:
                        request = requests.get(timeout=2)
                        if request['execute'] in ('stop', 'cont'):
                            event = next(transitions, None)
                            if event:
                                yield json.dumps({'event': event})
                        yield json.dumps({'id': request['id'], 'return': value})
                    for event in transitions:
                        yield json.dumps({'event': event})
                    for _ in range(40):  # evict the pause evidence
                        yield json.dumps({'event': 'DEVICE_DELETED'})
                    yield json.dumps({'event': 'SHUTDOWN', 'data': {'guest': True, 'reason': 'guest-shutdown'}})
                proc.stdout = stream()
                stack.enter_context(patch.object(lab, 'check_inventory'))
                stack.enter_context(patch.object(lab, 'validate_blocks', return_value=1))
                stack.enter_context(patch.object(lab, 'available_mib', side_effect=(
                    [4096, 1200, 4096] if recover else [4096, 4096])))
                stack.enter_context(patch.object(lab.shutil, 'disk_usage', return_value=SimpleNamespace(free=100 << 30)))
                stack.enter_context(patch.object(lab.time, 'sleep'))
                stack.enter_context(patch.object(lab.system_network, 'attach', side_effect=attach))
                record = self.record | lab.run_qmp(args, proc, 1)
                self.assertEqual(record['verified_pause_pairs'], 2 if recover else 1)
                self.assertEqual(lab.guest_shutdown(record), clean)
                self.assertFalse(lab.guest_restart(record))

    def test_final_tpm_failure_disqualifies_otherwise_clean_reset(self):
        directory = self.args.capture_dir
        directory.mkdir()
        log = directory/'launcher-stderr.log'
        log.write_bytes(b'MORPH: dual clock bounds accepted attempt=1\nMORPH: dual clock preflight complete\n')
        args = SimpleNamespace(capture_dir=directory, vm=directory, native_view=True,
                               maximum_seconds=120, optical_ref=None)
        replies = [{}, [], {'base-memory': 4096 << 20}, [{'target': 'aarch64'}] * 2]
        messages = [{'QMP': {}}] + [dict(id=i, **{'return': value}) for i, value in enumerate(replies, 1)]
        proc = MagicMock()
        proc.stdout = [json.dumps(item) for item in [*messages, self.reset]]
        proc.poll.return_value = 0
        def late_failure(timeout):
            with log.open('ab') as stream:
                stream.write(b'QEMU: MORPH TPM relay failed\n')
            return 0
        proc.wait.side_effect = late_failure
        with patch.object(lab, 'check_inventory'), patch.object(lab, 'validate_blocks', return_value=1), \
                patch.object(lab, 'available_mib', return_value=4096):
            record = lab.run_qmp(args, proc, 1)
        self.assertEqual(record['reason'], 'tpm-transport-failed')
        self.assertTrue(lab.guest_restart(record | dict(reason='guest-exited')))
        self.assertFalse(lab.guest_restart(record))

    def test_events_without_greeting_are_not_an_empty_clock_attempt(self):
        proc = MagicMock()
        proc.stdout = [json.dumps(self.reset)] * 64
        with self.assertRaisesRegex(RuntimeError, 'closed before QMP greeting'):
            lab.run_qmp(self.args, proc, 1)
        proc.wait.assert_not_called()
        proc.stdin.write.assert_not_called()

    def test_recheck_before_second_worker_or_process(self):
        # Model only the on-disk admission records, never start an executable.
        root = self.args.capture_dir.parent
        vm = root/'MORPH'/'vms'/'win11-lab-mock'
        vm.mkdir(parents=True)
        (vm/'tpm.identity').write_bytes(b'identity')
        identity = lab.sha(vm/'tpm.identity')
        tools = root/'package'
        tools.mkdir()
        for name in ('SHA256SUMS', 'morph.exe'):
            (tools/name).write_bytes(b'test')
        pin = lab.sha(tools/'morph.exe')
        self.args.handoff.parent.mkdir()
        setup = self.record | dict(iso_attached=True, initial_allocated=0, vm_binding_sha256=identity)
        self.args.handoff.write_text(json.dumps(setup))
        previous = self.record | dict(vm_binding_sha256=identity, launcher_sha256=pin,
                                      handoff_sha256=lab.sha(self.args.handoff))
        self.args.__dict__.update(vm=vm, morph=tools/'morph.exe', morph_pin=pin, manifest=pin,
                                  qemu=tools/'qemu.exe', worker=tools/'worker.exe', worker_pin=pin,
                                  firmware=tools/'code', vars=tools/'vars', optical_ref=None,
                                  capture_dir=root/'target'/'capture'/'retry')
        self.args.capture_dir.parent.mkdir(parents=True)
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.dict(lab.os.environ, LOCALAPPDATA=str(root)))
            for name in ('preflight', 'arm64', 'verify_image'):
                stack.enter_context(patch.object(lab, name))
            stack.enter_context(patch.object(lab, 'worker_digest', return_value=pin))
            disk = stack.enter_context(patch.object(lab, 'disk_allocation', return_value=2**34 + 1))
            stack.enter_context(patch.object(lab, 'check_resources', return_value=False))
            worker = stack.enter_context(patch.object(lab, 'boot_pipes'))
            launch = stack.enter_context(patch.object(lab.subprocess, 'Popen'))
            with self.assertRaisesRegex(RuntimeError, 'identity/allocation'):
                lab.boot_once(self.args, previous)
            disk.return_value = 2**34
            with self.assertRaisesRegex(RuntimeError, 'Insufficient RAM'):
                lab.boot_once(self.args, previous)
            self.args.handoff.write_text(json.dumps(setup, indent=2))
            with self.assertRaisesRegex(RuntimeError, 'handoff changed'):
                lab.boot_once(self.args, previous)
            worker.assert_not_called()
            launch.assert_not_called()
            self.assertFalse(self.args.capture_dir.exists())

    @patch.object(lab, 'boot_once')
    def test_cold_boot_limit_and_shared_deadline(self, boot):
        boot.return_value = self.record
        with patch.object(lab.time, 'monotonic', side_effect=[100, 100, 145, 260]):
            lab.run(self.args)
        calls = boot.call_args_list
        attempts = [call.args[0] for call in calls]
        self.assertEqual([a.capture_dir.name for a in attempts], ['boot', 'boot-restart-1', 'boot-restart-2'])
        self.assertEqual([a.maximum_seconds for a in attempts], [900, 855, 740])
        self.assertTrue(all(a.session_deadline == 1000 and a.handoff == self.args.handoff for a in attempts))
        self.assertIsNone(calls[0].args[1])
        self.assertIs(calls[1].args[1], self.record)
        self.assertEqual(self.args.capture_dir.name, 'boot')

    @patch.object(lab, 'boot_once')
    def test_native_restart_waits_without_renewing_the_session(self, boot):
        self.args.native_view = True
        boot.side_effect = [self.record, self.record | dict(reason='operator-stop', guest_restart=False)]
        with patch.object(lab.time, 'monotonic', side_effect=[0, 0, 100, 100, 101, 102]), \
                patch.object(lab, 'available_mib', side_effect=[5156, 6143, 6144]), \
                patch.object(lab.time, 'sleep') as sleep:
            lab.run(self.args)
        self.assertEqual(boot.call_count, 2)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(boot.call_args.args[0].session_deadline, 900)
        self.assertEqual(boot.call_args.args[0].maximum_seconds, 798)

    @patch.object(lab, 'boot_once')
    def test_no_restart_under_persistent_pressure_or_if_time_runs_out(self, boot):
        self.args.native_view = True
        boot.return_value = self.record
        for start, stop in [(100, 130), (839, 840)]:
            boot.reset_mock()
            with patch.object(lab.time, 'monotonic', side_effect=[0, 0, start, start, stop]), \
                    patch.object(lab, 'available_mib', return_value=5156), \
                    patch.object(lab.time, 'sleep') as sleep:
                with self.assertRaisesRegex(RuntimeError, 'Insufficient host RAM'):
                    lab.run(self.args)
            self.assertEqual(boot.call_count, 1)
            sleep.assert_called_once_with(1)

    @patch.object(lab, 'boot_once')
    def test_stops_do_not_loop_or_reset_deadline(self, boot):
        for reason in ('operator-stop', 'deadline', 'resource-guard', 'tpm-transport-failed',
                       'storage-write-blocked', 'storage-pause-timeout', 'display-unavailable'):
            boot.reset_mock()
            boot.return_value = self.record | dict(reason=reason)
            lab.run(self.args)
            self.assertEqual(boot.call_count, 1)
        boot.reset_mock()
        boot.return_value = self.record
        with patch.object(lab.time, 'monotonic', side_effect=[0, 0, 841]):
            lab.run(self.args)
        self.assertEqual(boot.call_count, 1)
        boot.reset_mock()
        boot.side_effect = [self.record, RuntimeError('clock gate failed')]
        with self.assertRaisesRegex(RuntimeError, 'clock gate failed'):
            lab.run(self.args)
        self.assertEqual(boot.call_count, 2)

    @patch.object(lab, 'boot_once')
    def test_guest_shutdown_ends_first_or_following_partition(self, boot):
        shutdown = self.record | dict(guest_restart=False, guest_shutdown=True, native_view=False,
                                      shutdown_stream_clean=True, events=[dict(event='SHUTDOWN',
                                      data=dict(guest=True, reason='guest-shutdown'))])
        self.assertTrue(lab.guest_shutdown(shutdown))
        with self.assertRaises(RuntimeError):
            lab.check_disk_restart(shutdown | dict(guest_restart=True), 'b' * 64, 'a' * 64, 2**34)
        for results in ([shutdown], [self.record, shutdown]):
            boot.reset_mock()
            boot.side_effect = results
            self.assertIs(lab.run(self.args), shutdown)
            self.assertEqual(boot.call_count, len(results))

    @patch.object(lab, 'boot_once')
    def test_no_implicit_restart_or_iso_replay(self, boot):
        for limit in (4, -1, True, 1.5):
            self.args.max_restarts = limit
            with self.assertRaises(RuntimeError):
                lab.run(self.args)
        self.args.max_restarts = 1
        self.args.iso = Path('install.iso')
        with self.assertRaisesRegex(RuntimeError, 'disk-only'):
            lab.run(self.args)
        boot.assert_not_called()
        self.args.max_restarts = 0
        lab.run(self.args)
        boot.assert_called_once_with(self.args)

    def test_no_action_replay_across_identical_first_frames(self):
        root = self.args.capture_dir
        following = root.with_name('boot-restart-1')
        for directory in (root, following):
            directory.mkdir()
            (directory/'live.ppm').write_bytes(b'same')
        log = root.with_suffix('.log')
        digest = hashlib.sha256(b'same').hexdigest()
        line = f'frame 800x600 {digest} next=action-0001.json'
        log.write_text(line + '\n')
        first, _ = viewer.current(root)
        self.assertTrue(viewer.submit(root, first, dict(key='tab')))
        (root/'result.json').write_text('{}')
        log.write_text('Checking cold restart 1/2\n')
        self.assertIsNone(viewer.current(root)[0])
        log.write_text(line + ' boot=1\n')
        second, _ = viewer.current(root)
        self.assertEqual(second[0], following)
        self.assertFalse(viewer.submit(root, first, dict(key='ret')))
        self.assertFalse((following/'action-0001.json').exists())
        self.assertTrue(viewer.submit(root, second, dict(stop=True)))
        self.assertTrue(json.loads((following/'action-0001.json').read_bytes())['stop'])
        log.write_text('Session ended: operator-stop\n')
        self.assertIsNone(viewer.current(root)[0])
