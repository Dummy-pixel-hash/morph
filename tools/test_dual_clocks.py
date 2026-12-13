"""Validate two-VP diagnostics without starting a guest."""
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import compare_dual_clocks as dual


VPS = '''VP0: turns=250000 hz=19200000 local=0 peer=0 max_local_ticks=0 max_peer_ticks=0 guest_s=0.650000
VP1: turns=250000 hz=19200000 local=0 peer=0 max_local_ticks=0 max_peer_ticks=0 guest_s=0.650010
'''
PASS = 'PASS: mode=--frozen ordered_handoffs=499999 wall_ms=651\n'
FAIL = 'morph: Dual-clock ordering or duration failure\n'


class DualClockTests(unittest.TestCase):
    def test_soak_requires_one_gate_and_continuous_checkpoints(self):
        header = ('Exchange VP0: low_ticks=0 high_ticks=1 local=0\n'
                  'Exchange VP1: low_ticks=0 high_ticks=1 local=0\n'
                  'Exchange gate met: attempts=5\n')
        parts = [f'Burst {i}/31 wall_ms={1500*i}\n' + VPS.replace('250000', str(250000*i))
                 .replace('0.6500', f'{1.5*i:.4f}') for i in range(1, 32)]
        done = 'PASS: mode=--timed-soak ordered_handoffs=15499999 wall_ms=46500\n'
        text = header + ''.join(parts) + done
        self.assertEqual(len(dual.parse('timed-soak', text, 0)['bursts']), 31)
        for bad in (header + text, text.replace(parts[1], ''), text.replace(parts[-1], ''),
                    text.replace('turns=500000 ', 'turns=250000 ', 1),
                    text.replace('peer=0 ', 'peer=1 ', 1), text.replace('wall_ms=3000\n', 'wall_ms=1550\n')):
            with self.assertRaises(ValueError):
                dual.parse('timed-soak', bad, 0)
        stopped = header + parts[0] + parts[1].replace('local=0', 'local=1', 1).replace(
            'max_local_ticks=0', 'max_local_ticks=4', 1) + FAIL
        self.assertTrue(dual.parse('timed-soak', stopped, 1)['failed'])

    def test_peer_only_failure(self):
        failed = VPS.replace('peer=0', 'peer=2', 1).replace('max_peer_ticks=0', 'max_peer_ticks=13', 1)
        row = dual.parse('frozen', failed + FAIL, 1)
        self.assertTrue(row['failed'])
        self.assertEqual(row['vps'][0]['max_peer_ticks'], 13)
        with self.assertRaises(ValueError):
            dual.parse('frozen', failed + PASS, 0)

    def test_gate_rejections_are_not_workload_successes(self):
        for reason, text in [('wide', 'No narrow zero-containing interval on both VPs'),
                             ('inconsistent', 'Inconsistent preflight clock samples')]:
            row = dual.parse('timed-gate', 'morph: ' + text + '\n', 1)
            self.assertTrue(row['failed'])
            self.assertEqual(row['rejected'], reason)
            self.assertEqual(row['vps'], [])
        for attempts in [0, 65]:
            with self.assertRaises(ValueError):
                dual.parse('timed-gate', f'Exchange gate met: attempts={attempts}\n' + VPS + FAIL, 1)
        with self.assertRaises(ValueError):
            dual.parse('exchange-gated', VPS + PASS.replace('frozen', 'exchange-gated'), 0)

    def test_adjacent_pairs_are_required_and_can_fail_independently(self):
        header = 'Exchange gate met: attempts=12\n' + VPS
        pairs = ''.join(f'Pairs VP{vp}: pairs=10000000 reversals=0 max_ticks=0\n' for vp in [0, 1])
        success = PASS.replace('frozen', 'timed-pairs')
        row = dual.parse('timed-pairs', header + pairs + success, 0)
        self.assertEqual(row['attempts'], 12)
        self.assertFalse(row['failed'])
        with self.assertRaises(ValueError):
            dual.parse('timed-pairs', header + success, 0)
        bad = pairs.replace('reversals=0 max_ticks=0', 'reversals=1 max_ticks=1', 1)
        with self.assertRaises(ValueError):
            dual.parse('timed-pairs', header + bad + success, 0)
        row = dual.parse('timed-pairs', header + bad + 'morph: Adjacent counter reads failed after mailbox', 1)
        self.assertEqual(row['pairs'][0]['reversals'], 1)
        self.assertTrue(row['failed'])

    def test_reject_invalid_workloads(self):
        self.assertFalse(dual.parse('frozen', VPS + PASS, 0)['failed'])
        for text, code in [(VPS, 0), (VPS + VPS + PASS, 0), (VPS + 'watchdog expired', 1),
                           (VPS.replace('VP1', 'VP0') + PASS, 0),
                           (VPS.replace('19200000', '10000000', 1) + PASS, 0),
                           (VPS.replace('250000', '100') + PASS, 0),
                           (VPS + PASS.replace('frozen', 'entry'), 0)]:
            with self.subTest(text=text), self.assertRaises(ValueError):
                dual.parse('frozen', text, code)

    def test_low_ram_stops_before_spawn_and_otherwise_no_window(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(subprocess, 'CREATE_NO_WINDOW', 0x08000000, create=True), \
                patch.object(dual, 'available_mib', side_effect=[1199, 2000]), \
                patch.object(subprocess, 'run') as run:
            run.return_value = subprocess.CompletedProcess([], 0, VPS + PASS, '')
            for name in ['low', 'ok']:
                args = ['test', '--morph', __file__, '--rounds', '1', '--modes', 'frozen',
                        '--out', str(pathlib.Path(temp) / name)]
                with patch('sys.argv', args):
                    if name == 'low':
                        with self.assertRaises(SystemExit):
                            dual.main()
                        run.assert_not_called()
                    else:
                        dual.main()
            run.assert_called_once()
            self.assertEqual(run.call_args.kwargs['creationflags'], 0x08000000)
            self.assertEqual(run.call_args.kwargs['stdin'], subprocess.DEVNULL)
            self.assertGreater(run.call_args.kwargs['timeout'], 0)


if __name__ == '__main__':
    unittest.main()
