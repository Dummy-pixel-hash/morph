"""Synthetic disk-only viewer and pressure tests; no guest or Tk window."""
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
import system_view as viewer


class InteractiveTests(unittest.TestCase):
    def test_viewer_headroom_applies_to_native_and_screenshot_sessions(self):
        with patch.object(lab, 'available_mib', return_value=6143) as ram, \
                patch.object(lab.shutil, 'disk_usage', return_value=SimpleNamespace(free=50 * lab.GIB)), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(lab.check_resources('volume', 1))
            for args in (SimpleNamespace(native_view=True), SimpleNamespace(interactive=True)):
                self.assertFalse(lab.check_resources('volume', 1, interactive=lab.viewer_mode(args)))
            self.assertTrue(lab.check_resources('volume', 1, interactive=lab.viewer_mode(SimpleNamespace())))
            ram.return_value = 6144
            self.assertTrue(lab.check_resources('volume', 1, interactive=True))

    def test_timing_and_hysteresis(self):
        self.assertLess(lab.interactive_wait(20, True), lab.interactive_wait(0, False))
        self.assertLess(lab.interactive_wait(0, False), lab.interactive_wait(4, False))
        self.assertLess(lab.interactive_wait(4, False), lab.interactive_wait(20, False))
        self.assertTrue(lab.memory_pause(1279, False))
        self.assertFalse(lab.memory_pause(1280, False))
        self.assertTrue(lab.memory_pause(1535, True))
        self.assertFalse(lab.memory_pause(1536, True))

    def test_compatible_viewer_rejects_partial_or_stale_ppm(self):
        raw = b'P6\n800 600\n255\n' + bytes(800 * 600 * 3)
        digest = hashlib.sha256(raw).hexdigest()
        self.assertTrue(viewer.valid_ppm(raw, digest))
        self.assertFalse(viewer.valid_ppm(raw, 'b' * 64))
        for invalid in (raw[:-1], raw + b'x', raw.replace(b'800', b'801', 1)):
            self.assertFalse(viewer.valid_ppm(invalid, hashlib.sha256(invalid).hexdigest()))

    def test_progress_and_stop_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)/'boot'
            root.mkdir()
            log = root.with_suffix('.log')
            log.write_text('frame 800x600 ' + 'c'*64 + ' next=action-0004.json boot=1 low-ram\n')
            state, message = viewer.current(root)
            self.assertEqual(state[0].name, 'boot-restart-1')
            self.assertIn('Low host RAM', message)
            for line, word in [('Paused: low host RAM', 'Paused'),
                               ('RuntimeError: Resource guard stopped VM: host-ram', '1,024'),
                               ('RuntimeError: Resource guard stopped VM: host-storage', 'storage')]:
                log.write_text(line + '\n')
                state, message = viewer.current(root)
                self.assertIsNone(state)
                self.assertIn(word, message)

    def exercise(self, ram, disk, replies):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        args = SimpleNamespace(capture_dir=directory, vm=directory, iso=None,
                               optical_ref=None, maximum_seconds=60, interactive=True)
        (directory/'launcher-stderr.log').write_bytes(
            b'MORPH: dual clock bounds accepted attempt=1\nMORPH: dual clock preflight complete\n')
        raw = b'for-test-only'
        digest = hashlib.sha256(raw).hexdigest()
        for i, fields in enumerate([dict(key='ret'), dict(key='tab'), dict(stop=True)], 1):
            (directory/f'action-{i:04}.json').write_text(json.dumps(dict(hash=digest, **fields)))
        proc = MagicMock()
        proc.poll.return_value = None
        proc.wait.return_value = 0
        commands = []
        def request(line):
            value = json.loads(line)
            commands.append(value)
            if value['execute'] == 'screendump':
                (directory/'live.ppm').write_bytes(raw)
        proc.stdin.write.side_effect = request
        replies = [{}, [], {'base-memory': 4096 << 20}, [{'target': 'aarch64'}] * 2, *replies, {}, {}]
        proc.stdout = [json.dumps({'QMP': {}})] + [
            json.dumps({'id': i, 'return': value}) for i, value in enumerate(replies, 1)]
        images = MagicMock()
        image = images.open.return_value.__enter__.return_value
        image.size = (800, 600)
        stack.enter_context(patch.dict('sys.modules', {'PIL': SimpleNamespace(Image=images, ImageChops=None)}))
        stack.enter_context(patch.object(lab, 'check_inventory'))
        stack.enter_context(patch.object(lab, 'validate_blocks', return_value=1))
        stack.enter_context(patch.object(lab, 'available_mib', side_effect=[4096, *ram]))
        stack.enter_context(patch.object(lab.shutil, 'disk_usage', side_effect=[
            SimpleNamespace(free=n * lab.GIB) for n in [50, *disk]]))
        stack.enter_context(patch.object(lab.time, 'sleep'))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        result = lab.run_qmp(args, proc, 1)
        self.assertFalse((directory/'latest.png').exists())
        return result, commands[4:], image

    def test_pause_recovery_waits_for_both_resources_and_rejects_old_click(self):
        paused = dict(status='paused', running=False)
        result, commands, image = self.exercise(
            [1250, 1400, 1600, 1700, 1800], [50, 21, 21, 22, 22],
            [dict(running=True), {}, paused, paused, paused, paused, {}, {}, {}, {}])
        self.assertEqual(result['reason'], 'operator-stop')
        self.assertEqual((result['ram_pauses'], result['storage_pauses']), (1, 1))
        self.assertEqual(result['captures'], 2)
        self.assertEqual([cmd['execute'] for cmd in commands], [
            'query-status', 'stop', 'query-status', 'query-status', 'query-status',
            'query-status', 'cont', 'screendump', 'send-key', 'screendump', 'stop', 'quit'])
        self.assertEqual(commands[8]['arguments']['keys'][0]['data'], 'tab')
        image.save.assert_called_once()
        self.assertEqual(image.save.call_args.args[0].name, 'input-0002.png')

    def test_critical_stop_still_applies_during_pause(self):
        paused = dict(status='paused', running=False)
        result, commands, image = self.exercise([901, 706, 980], [50]*3,
                                                 [dict(running=True), {}, paused, paused])
        self.assertEqual(result['reason'], 'resource-guard')
        self.assertEqual(result['stop_detail'], 'host-ram')
        self.assertEqual(result['minimum_available_mib'], 706)
        self.assertFalse(lab.guest_restart(result))
        self.assertNotIn('cont', [cmd['execute'] for cmd in commands])
        self.assertEqual(result['captures'], 0)
        image.save.assert_not_called()
