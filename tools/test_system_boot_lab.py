"""Offline regression tests for the Windows Setup -> cold boot checkpoint."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import system_boot_lab as lab


class LiveStderrTests(unittest.TestCase):
    def test_reads_only_appends_and_matches_whole_log_detectors(self):
        transcript = b''
        reads = []

        class Reader(io.BytesIO):
            def read(self, size):
                data = super().read(size)
                reads.append((size, len(data)))
                return data

        path = MagicMock()
        path.open.side_effect = lambda *args, **kwargs: Reader(transcript)
        live = lab.LiveStderr()
        graphics = lab.system_graphics
        request = b'MORPH: RNDIS query requested'
        data = b'MORPH: Ethernet dns out'
        with patch.object(lab, 'LIVE_READ_SIZE', 7):
            for part in (b'x' * 1024 + graphics.WINDOW + b'\n',
                         graphics.WINDOW[:13], graphics.WINDOW[13:], b' extra\r', b'\n',
                         graphics.WINDOW + b'\r\n' + graphics.FIRST_PRESENT + b'\n',
                         request[:8], request[8:] + b'\n' + data + b'\r',
                         b'\nMORPH: Ethernet dns in\n' + data + b'\n',
                         b'MORPH: native ramfb close requested\n' + graphics.FAILURE[:9],
                         graphics.FAILURE[9:] + b': ' + b'x' * 1024,
                         b'\nMORPH: native ramfb window unavailable\n',
                         b'x' * 1024 + lab.GUARD_FAILURE[:11], lab.GUARD_FAILURE[11:] + b'\n'):
                transcript += part
                with self.subTest(size=len(transcript)):
                    reads.clear()
                    live.update(path)
                    self.assertEqual(sum(count for _, count in reads), len(part))
                    self.assertTrue(all(0 < size <= 7 for size, _ in reads))
                    self.assertEqual(live.size, len(transcript))
                    self.assertEqual(live.storage_blocked, lab.GUARD_FAILURE in transcript)
                    lines = live.lines()
                    for d3d in (False, True):
                        for elapsed in (0, 10, 30):
                            self.assertEqual(graphics.display_status(lines, elapsed, d3d),
                                             graphics.display_status(transcript.splitlines(), elapsed, d3d))
                    for parse in (lab.network_progress.requests_seen, lab.network_progress.data_path):
                        self.assertEqual(parse(b'\n'.join(lines)), parse(transcript))
                    reads.clear()
                    live.update(path)
                    self.assertEqual(reads, [])


class ResourceTests(unittest.TestCase):
    def test_rust_resource_watchdog_can_win_the_race_with_live_polling(self):
        prefix = b'morph: QEMU launch or resource enforcement: '
        disk = prefix + (b'VM stopped by host storage reserve watchdog: Insufficient storage: '
                         b'19683 MiB free; 20480 MiB required including 20 GiB reserve\r\n')
        ram = prefix + b'VM stopped after three consecutive critical host RAM samples (<512 MiB)\n'
        self.assertEqual(lab.launcher_guard(1, b'other\n' + disk), 'host-storage')
        self.assertEqual(lab.launcher_guard(1, ram), 'host-ram')
        self.assertIsNone(lab.launcher_guard(0, disk))
        self.assertIsNone(lab.launcher_guard(1, b'other ' + disk))
        self.assertIsNone(lab.launcher_guard(1, prefix + b'unknown failure'))
        self.assertEqual(str(lab.ResourceGuardStop('host-storage')),
                         'Resource guard stopped VM: host-storage')

    def test_incremental_system_admission(self):
        gib = 1024**3
        self.assertEqual(lab.required_free_bytes(0), 52 * gib)
        self.assertEqual(lab.required_free_bytes(1303445504), 23 * gib)
        self.assertEqual(lab.required_free_bytes(63 * gib), 22 * gib)
        self.assertEqual(lab.required_free_bytes(64 * gib), 21 * gib)
        for allocated in (-1, lab.CAPACITY + 1, True, 0.5):
            with self.assertRaises(RuntimeError):
                lab.required_free_bytes(allocated)

    def test_low_space_pause_hysteresis_and_previous_watchdog_failure(self):
        gib = 1024**3
        self.assertEqual(lab.storage_transition(84380 << 20, 1525481472, False), 'run')
        self.assertEqual(lab.storage_transition(21 * gib, 0, False), 'pause')
        self.assertEqual(lab.storage_transition(22 * gib - 1, 0, True), 'wait')
        self.assertEqual(lab.storage_transition(22 * gib, 0, True), 'resume')
        self.assertEqual(lab.storage_transition(21 * gib, 64 * gib, False), 'run')
        for paused in (True, False):
            self.assertEqual(lab.storage_transition(20 * gib - 1, 0, paused), 'abort')

    def test_admission_boundary_and_deficit_round_up(self):
        with patch.object(lab, 'available_mib', return_value=5120) as memory, \
                patch.object(lab.shutil, 'disk_usage') as disk, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            disk.return_value.free = lab.required_free_bytes(0)
            self.assertTrue(lab.check_resources('volume'))
            disk.return_value.free -= 1
            self.assertFalse(lab.check_resources('volume'))
            self.assertIn('required: 1 MiB', output.getvalue())
            memory.return_value = 5119
            disk.return_value.free += 1
            self.assertFalse(lab.check_resources('volume'))


class FrameTests(unittest.TestCase):
    def test_native_input_requires_explicit_view_and_disarmed_device(self):
        with self.assertRaisesRegex(RuntimeError, '--native-view'):
            lab.run(SimpleNamespace(native_view=False, native_input=True, iso=None))
        with self.assertRaisesRegex(RuntimeError, 'disk-only'):
            lab.run(SimpleNamespace(native_view=True, native_input=True, iso='install.iso'))
        for invalid in (True, 0, None):
            execute = MagicMock(return_value=invalid)
            with self.assertRaisesRegex(RuntimeError, 'already armed'):
                lab.arm_native_input(execute)
            self.assertEqual(execute.call_count, 1)
        with self.assertRaisesRegex(RuntimeError, 'did not arm'):
            lab.arm_native_input(MagicMock(side_effect=[False, {}, False]))

    def test_native_view_does_not_capture_or_consume_input(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            directory = Path(tmp)
            args = SimpleNamespace(capture_dir=directory, vm=directory, iso=None,
                                   optical_ref=None, maximum_seconds=60, native_view=True)
            log = directory/'launcher-stderr.log'
            gate = b'MORPH: dual clock bounds accepted attempt=1\nMORPH: dual clock preflight complete\n'
            ready = gate + b'MORPH: native ramfb window created\n'
            (directory/'action-0001.json').write_text('not an input')
            stack.enter_context(patch.dict('sys.modules', {'PIL': None}))
            stack.enter_context(patch.object(lab, 'check_inventory'))
            stack.enter_context(patch.object(lab, 'validate_blocks', return_value=1))
            memory = stack.enter_context(patch.object(lab, 'available_mib'))
            stack.enter_context(patch.object(lab.shutil, 'disk_usage', return_value=SimpleNamespace(free=100 << 30)))
            sleep = stack.enter_context(patch.object(lab.time, 'sleep'))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            late_markers = {'operator-stop': b'MORPH: native ramfb close requested',
                            'storage-write-blocked': lab.GUARD_FAILURE,
                            'tpm-transport-failed': b'MORPH TPM relay failed'}
            for reason, ram, initial, polls, allow, share in (
                    ('operator-stop', 4096, ready, 1, False, False),
                    ('operator-stop', 4096, ready, 1, True, False),
                    ('operator-stop', 4096, ready, 1, True, True),
                    ('storage-write-blocked', 4096, ready, 1, False, False),
                    ('tpm-transport-failed', 4096, ready, 1, False, False),
                    ('clipboard-setup-failed', 4096, ready, 1, True, True),
                    ('display-unavailable', 4096, gate + b'MORPH: native ramfb window unavailable\n', 0, True, False)):
                args.native_input = allow
                args.shared_clipboard = share
                armed = allow and reason != 'display-unavailable'
                attached = share and reason == 'operator-stop'
                log.write_bytes(initial)
                memory.return_value = ram
                sleep.side_effect = None
                if reason in late_markers:
                    def append_marker(_):
                        with log.open('ab') as output:
                            output.write(late_markers[reason] + b'\n')
                    sleep.side_effect = append_marker
                process = MagicMock()
                process.poll.return_value = None
                process.wait.return_value = 0
                replies = [{}, [], {'base-memory': 4096 << 20}, [{'target': 'aarch64'}] * 2,
                           *([{'running': True}] * polls), *([False, {}, True] if armed else []),
                           *([{}, True, attached] if share else []), {}, {}]
                process.stdout = [json.dumps({'QMP': {}})] + [
                    json.dumps({'id': i, 'return': value}) for i, value in enumerate(replies, 1)]
                result = lab.run_qmp(args, process, 1)
                self.assertTrue(result['native_view'])
                self.assertEqual(result['reason'], reason)
                commands = [json.loads(c.args[0])['execute'] for c in process.stdin.write.call_args_list]
                self.assertEqual(result['native_input_armed'], armed)
                arm = ['qom-get', 'qom-set', 'qom-get'] if armed else []
                self.assertEqual(result['clipboard_device_attached'], attached)
                self.assertFalse(result['clipboard_tools_attached'])
                channel = ['device_add', 'qom-get', 'qom-get'] if share else []
                self.assertEqual(commands[4:], ['query-status'] * polls + arm + channel + ['stop', 'quit'])
                if armed:
                    request = json.loads(process.stdin.write.call_args_list[6].args[0])
                    self.assertEqual(request['arguments'], dict(path='/machine/peripheral/morph-ramfb',
                                                               property='x-morph-input', value=True))
                self.assertFalse((directory/'live.ppm').exists())

    def test_native_view_pauses_before_arming_and_keeps_critical_stop(self):
        paused = dict(status='paused', running=False)
        running = dict(status='running', running=True)
        for ram, recover in [([1250, 1430, 1536], True), ([1250, 940, 955, 963], False)]:
            with self.subTest(ram=ram), tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
                directory = Path(tmp)
                args = SimpleNamespace(capture_dir=directory, vm=directory, iso=None, native_view=True,
                                       native_input=True, native_d3d11=True, optical_ref=None, maximum_seconds=60)
                log = directory/'launcher-stderr.log'
                ready = (b'MORPH: dual clock bounds accepted attempt=1\nMORPH: dual clock preflight complete\n'
                         b'MORPH: native ramfb window created\nMORPH: D3D11 first frame submitted\n')
                log.write_bytes(ready)
                stack.enter_context(patch.object(lab, 'check_inventory'))
                stack.enter_context(patch.object(lab, 'validate_blocks', return_value=1))
                stack.enter_context(patch.object(lab, 'available_mib', side_effect=[4096, *ram, 2048]))
                stack.enter_context(patch.object(lab.shutil, 'disk_usage', return_value=SimpleNamespace(free=100 << 30)))
                sleep = stack.enter_context(patch.object(lab.time, 'sleep'))
                output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                def advance(_):
                    if recover and sleep.call_count == 3:
                        log.write_bytes(ready + b'MORPH: native ramfb close requested\n')
                sleep.side_effect = advance
                proc = MagicMock()
                proc.poll.return_value = None
                proc.wait.return_value = 0
                replies = [{}, [], {'base-memory': 4096 << 20}, [{'target': 'aarch64'}] * 2,
                           running, {}, paused, paused, paused]
                if recover:
                    replies.extend([{}, running, False, {}, True])
                replies.extend([{}, {}])
                proc.stdout = [json.dumps({'QMP': {}})] + [
                    json.dumps({'id': i, 'return': value}) for i, value in enumerate(replies, 1)]
                result = lab.run_qmp(args, proc, 1)
                commands = [json.loads(c.args[0])['execute'] for c in proc.stdin.write.call_args_list]
                self.assertEqual(result['reason'], 'operator-stop' if recover else 'resource-guard')
                self.assertEqual(result['ram_pauses'], 1)
                self.assertEqual(result['native_input_armed'], recover)
                self.assertEqual(result['minimum_available_mib'], min(ram))
                self.assertEqual(output.getvalue().count('Low host RAM:'), 1)
                self.assertEqual(commands[4:9], ['query-status', 'stop'] + ['query-status'] * 3)
                resume = ['cont', 'query-status', 'qom-get', 'qom-set', 'qom-get'] if recover else []
                self.assertEqual(commands[9:], resume + ['stop', 'quit'])
                self.assertFalse(lab.guest_restart(result))

    def test_duplicate_frames_acknowledge_input_without_reencoding(self):
        # Feed only in-memory QMP replies. No subprocess, guest or Pillow needed.
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            directory = Path(tmp)
            args = SimpleNamespace(capture_dir=directory, vm=directory, iso=None,
                                   optical_ref=None, maximum_seconds=60)
            (directory/'launcher-stderr.log').write_bytes(
                b'MORPH: dual clock bounds accepted attempt=1\nMORPH: dual clock preflight complete\n')
            def action(index, frame, **fields):
                (directory/f'action-{index:04}.json').write_text(json.dumps(
                    dict(hash=hashlib.sha256(frame).hexdigest(), **fields)))
            action(1, b'first', key='tab')
            action(2, b'stale', key='ret')
            action(3, b'changed', stop=True)
            captures = iter((b'first', b'first', b'changed'))
            process = MagicMock()
            process.poll.return_value = None
            process.wait.return_value = 0
            commands = []
            def request(line):
                name = json.loads(line)['execute']
                commands.append(name)
                if name == 'screendump':
                    (directory/'live.ppm').write_bytes(next(captures))
            process.stdin.write.side_effect = request
            replies = [{}, [], {'base-memory': 4096 << 20}, [{'target': 'aarch64'}] * 2,
                       {}, {}, {}, {}, {}, {}]
            process.stdout = [json.dumps({'QMP': {}})] + [
                json.dumps({'id': i, 'return': value}) for i, value in enumerate(replies, 1)]
            image = MagicMock()
            image.open.return_value.__enter__.return_value.size = (800, 600)
            stack.enter_context(patch.dict('sys.modules', {'PIL': SimpleNamespace(Image=image, ImageChops=None)}))
            stack.enter_context(patch.object(lab, 'check_inventory'))
            stack.enter_context(patch.object(lab, 'validate_blocks', return_value=1))
            stack.enter_context(patch.object(lab, 'available_mib', return_value=4096))
            stack.enter_context(patch.object(lab.shutil, 'disk_usage', return_value=SimpleNamespace(free=100 << 30)))
            stack.enter_context(patch.object(lab.time, 'sleep'))
            def publish(im, path):
                (path/'latest.png').write_bytes((path/'live.ppm').read_bytes())
                return True
            publish_mock = stack.enter_context(patch.object(lab, 'publish_frame', side_effect=publish))
            output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            result = lab.run_qmp(args, process, 1)
            self.assertEqual(result['reason'], 'operator-stop')
            self.assertEqual(commands.count('screendump'), 3)
            self.assertEqual(commands.count('send-key'), 1)
            self.assertNotIn('query-blockstats', commands)
            self.assertEqual(image.open.call_count, 2)
            self.assertEqual(publish_mock.call_count, 2)
            self.assertEqual((directory/'input-0001.png').read_bytes(), b'first')
            self.assertEqual((directory/'latest.png').read_bytes(), b'changed')
            self.assertIn('Rejected stale', output.getvalue())
            for index in range(1, 4):
                self.assertIn(f'next=action-{index:04}.json', output.getvalue())


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.identity = 'c' * 64
        self.restart = {'event': 'SHUTDOWN', 'data': {'guest': True, 'reason': 'guest-reset'}}
        self.record = dict(reason='guest-exited', exit=0, iso_attached=True, gate_verified=True,
                           events=[{'event': 'STOP'}, self.restart], initial_allocated=0,
                           final_allocated=2**34, vm_binding_sha256=self.identity,
                           tpm_relay=dict(restored=True, startup=1, pcr_extend=84))

    def test_clean_guest_restart_is_not_a_generic_exit(self):
        lab.check_handoff(self.record, self.identity)
        # The interrupted December 17 run had exit 1, no shutdown and a populated disk.
        for change in (dict(exit=1, events=[], final_allocated=1303445504), dict(exit=1),
                       dict(exit=False), dict(reason='operator-stop'), dict(reason='deadline'),
                       dict(reason='resource-guard'), dict(reason='tpm-transport-failed'),
                       dict(events=[]), dict(events=[self.restart] * 2),
                       dict(events=[dict(event='RESET', data=self.restart['data'])]),
                       dict(events=[dict(event='SHUTDOWN', data=dict(guest=False, reason='guest-reset'))]),
                       dict(events=[dict(event='SHUTDOWN', data=dict(guest=True, reason='guest-shutdown'))]),
                       dict(events=[dict(event='SHUTDOWN', data=dict(guest=False, reason='host-qmp-quit'))])):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                lab.check_handoff(self.record | change, self.identity)

    def test_clean_shutdown_is_disk_only_and_never_restart_evidence(self):
        shutdown = dict(event='SHUTDOWN', data=dict(guest=True, reason='guest-shutdown'))
        record = self.record | dict(iso_attached=False, native_view=False, events=[shutdown],
                                    shutdown_count=1, shutdown_stream_clean=True,
                                    storage_guard_verified=True)
        self.assertTrue(lab.guest_shutdown(record))
        self.assertFalse(lab.guest_restart(record))
        self.assertFalse(lab.guest_shutdown(record | dict(events=[self.restart])))
        with self.assertRaisesRegex(RuntimeError, 'Missing clean Setup restart evidence'):
            lab.check_handoff(record | dict(iso_attached=True), self.identity)
        for change in (dict(iso_attached=True), dict(iso_attached=0), dict(exit=False), dict(exit=0.0),
                       dict(exit=1), dict(reason='operator-stop'), dict(reason='deadline'),
                       dict(reason='resource-guard'), dict(reason='display-failed'),
                       dict(reason='tpm-transport-failed'), dict(shutdown_count=True),
                       dict(shutdown_count=2), dict(shutdown_stream_clean=False),
                       dict(events=[]), dict(events=[shutdown, shutdown]),
                       dict(events=[dict(event='SHUTDOWN')]), dict(events=[dict(event='STOP'), shutdown]),
                       dict(gate_verified=False), dict(storage_guard_verified=False),
                       dict(tpm_relay=None), dict(native_view=True, display_ready_observed=False)):
            with self.subTest(change=change):
                self.assertFalse(lab.guest_shutdown(record | change))
        for field in ('iso_attached', 'exit', 'events', 'shutdown_count', 'shutdown_stream_clean',
                      'gate_verified', 'storage_guard_verified', 'tpm_relay'):
            with self.subTest(missing=field):
                self.assertFalse(lab.guest_shutdown({k: v for k, v in record.items() if k != field}))
        for data in (dict(reason='guest-shutdown'), dict(guest=1, reason='guest-shutdown'),
                     dict(guest=False, reason='guest-shutdown'), dict(guest=True),
                     *(dict(guest=True, reason=r) for r in ('host-qmp-quit', 'host-ui', 'guest-panic',
                                                            'host-qmp-system-reset', 'GUEST-SHUTDOWN'))):
            with self.subTest(data=data):
                self.assertFalse(lab.guest_shutdown(record | dict(events=[shutdown | dict(data=data)])))

    def test_missing_or_mismatched_vm_evidence_is_rejected(self):
        for change in (dict(iso_attached=False), dict(vm_binding_sha256='d' * 64),
                       dict(initial_allocated=65536), dict(final_allocated=0), dict(final_allocated=True),
                       dict(gate_verified=False), dict(tpm_relay=None),
                       dict(tpm_relay=dict(restored=False, startup=1, pcr_extend=84)),
                       dict(tpm_relay=dict(restored=True, startup=1, pcr_extend=0))):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                lab.check_handoff(self.record | change, self.identity)

    def test_optical_media_is_required_only_for_the_installer(self):
        args = SimpleNamespace(morph='morph.exe', qemu='qemu.exe', vm=Path('win11-lab-test'),
                               firmware=Path('code.fd'), vars='template.fd', manifest='a' * 64,
                               iso=Path('windows.iso'))
        recipe = lab.binary_recipe(args, (10, 11), [])
        self.assertEqual(recipe[1:5], ['install-boot', 'qemu.exe', 'windows.iso', 'win11-lab-test'])
        self.assertNotIn('--experimental-native-view', recipe)
        args.native_view = True
        with self.assertRaisesRegex(RuntimeError, 'disk-only'):
            lab.binary_recipe(args, (10, 11), [])
        args.native_view = False
        file = str(args.vm / 'disk.raw')
        spec = 'json:' + json.dumps(dict(driver='raw', size=str(lab.CAPACITY), offset='0',
                                         file={'driver':'file', 'filename':file, 'morph-reserve':str(lab.RESERVE)}))

        def block(name, path, read_only):
            return dict(device=name, inserted=dict(drv='raw', ro=read_only, file=str(path),
                        backing_file_depth=0, image={'filename': str(path), 'virtual-size': lab.CAPACITY,
                                                     'actual-size': 0}))

        disks = [block('private-disk', spec, False), block('pflash0', args.firmware, True),
                 block('pflash1', args.vm / 'experimental-vars.fd', False)]
        optical = block('install', args.iso, True)
        self.assertEqual(lab.validate_blocks(disks + [optical], args), 0)
        for reserve in [None, '0', str(lab.RESERVE - 1)]:
            graph = json.loads(spec[5:])
            graph['file']['morph-reserve'] = reserve
            wrong = block('private-disk', 'json:' + json.dumps(graph), False)
            with self.assertRaises(RuntimeError):
                lab.validate_blocks([wrong, *disks[1:], optical], args)
        with self.assertRaises(RuntimeError):
            lab.validate_blocks(disks, args)
        args.iso = None
        disk_recipe = lab.binary_recipe(args, (10, 11), [])
        self.assertEqual(disk_recipe[1:4], ['disk-boot', 'qemu.exe', 'win11-lab-test'])
        args.native_view = True
        self.assertEqual(lab.binary_recipe(args, (10, 11), []), disk_recipe + ['--experimental-native-view'])
        self.assertEqual(lab.validate_blocks(disks, args), 0)
        with self.assertRaises(RuntimeError):
            lab.validate_blocks(disks + [optical], args)

    def test_disk_navigation_has_no_installer_action_cap(self):
        for index in (24, 25, 26, 10000):
            lab.check_input_budget(index, installer=False)
        lab.check_input_budget(24, installer=True)
        with self.assertRaisesRegex(RuntimeError, 'installer input limit'):
            lab.check_input_budget(25, installer=True)

    def test_reviewed_scroll_is_bounded_and_never_clicks(self):
        click = dict(hash='current', x=799, y=0)
        for extra, button, count in (({}, 'left', 1), ({'wheel': 12}, 'wheel-down', 12),
                                     ({'wheel': -1}, 'wheel-up', 1)):
            action = click | extra
            self.assertTrue(lab.validate_action(action, 'current', 800, 600))
            events = lab.pointer_events(action, 800, 600)
            self.assertEqual([e['data']['value'] for e in events[:2]], [32767, 0])
            self.assertEqual(events[2:], [{'type': 'btn', 'data': {'button': button, 'down': down}}
                                          for down in (True, False)] * count)
        for wheel in (0, 13, -13, True, 1.5, '1', None):
            self.assertFalse(lab.validate_action(dict(click, wheel=wheel), 'current', 800, 600))
        for change in (dict(hash='old'), dict(x=-1), dict(y=600), dict(key='ret'), dict(stop=True)):
            self.assertFalse(lab.validate_action(dict(click, wheel=1) | change, 'current', 800, 600))

    def test_tablet_click_uses_separate_reports_but_scroll_stays_one_gesture(self):
        reports = []
        def execute(command, args):
            self.assertEqual(command, 'input-send-event')
            reports.append(args['events'])
        click = dict(hash='current', x=320, y=200)
        lab.send_pointer(execute, click, 800, 600)
        self.assertEqual([len(events) for events in reports], [3, 1])
        self.assertEqual(reports[0] + reports[1], lab.pointer_events(click, 800, 600))
        reports.clear()
        scroll = dict(click, wheel=3)
        lab.send_pointer(execute, scroll, 800, 600)
        self.assertEqual(reports, [lab.pointer_events(scroll, 800, 600)])

    def test_only_current_bounded_navigation_actions(self):
        self.assertTrue(lab.validate_action({'hash': 'current', 'key': 'ret'}, 'current', 800, 600))
        for action in (dict(hash='old', key='ret'), dict(hash='current', key='a'),
                       dict(hash='current', x=True, y=0), dict(hash='current', x=800, y=0),
                       dict(hash='current', stop=True, key='ret')):
            self.assertFalse(lab.validate_action(action, 'current', 800, 600))
