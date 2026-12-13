"""Clock-report validation without launching a hypervisor or console."""
import subprocess
import unittest
from unittest.mock import patch

from compare_counter_clocks import parse, probe


REPORT = '''Counter offset before: low_ticks=-15 high_ticks=23
Counter offset after: low_ticks=-10 high_ticks=22
Counter continuity: anomalies=0, guest_detected=0, maximum_gap_ticks=0, cancellations=0
Guest anomaly evidence: previous=0, first=0, second=0, maximum_forward_delta=0, backward_transitions=0
Counter loop: calls=13 qpc_hz=10000000 arch_hz=19200000 guest_hz=19200000 qpc_us=600000 unbiased_us=600001 arch_us=600001 guest_us=599980
'''
PASS = 'PASS: IRQs=0, foreground=10000000, MMIO reads=0, guest seconds=0.599980\n'


class ClockTests(unittest.TestCase):
    def test_quiet_windows_child(self):
        with patch.object(subprocess, 'CREATE_NO_WINDOW', 0x08000000, create=True), \
                patch.object(subprocess, 'run') as run:
            probe('morph.exe', 'entry')
        self.assertEqual(run.call_args.args[0], ['morph.exe', 'native-irq-probe', '--clock-entry'])
        self.assertEqual(run.call_args.kwargs['creationflags'], 0x08000000)
        self.assertEqual(run.call_args.kwargs['stdin'], subprocess.DEVNULL)
        self.assertTrue(run.call_args.kwargs['capture_output'])
        self.assertGreater(run.call_args.kwargs['timeout'], 0)

    def test_normal_and_reverse_samples(self):
        row = parse(REPORT + PASS, 0)
        self.assertEqual(row['before']['low_ticks'], -15)
        self.assertEqual(row['detected'], 0)
        for triplet in ('previous=105, first=100, second=101',
                        'previous=103, first=105, second=100'):
            bad = (REPORT.replace('guest_detected=0', 'guest_detected=1')
                   .replace('backward_transitions=0', 'backward_transitions=1')
                   .replace('previous=0, first=0, second=0', triplet))
            row = parse(bad + 'morph: Counter continuity diagnostic detected anomalies\n', 1)
            self.assertEqual(row['last_reverse_ticks'], 5)
            with self.assertRaises(ValueError):
                parse(bad + PASS, 0)

    def test_abort_on_harness_errors(self):
        for output, code in [(REPORT, 0), (REPORT + PASS, 1), (REPORT + REPORT + PASS, 0),
                             (REPORT.replace('calls=13', 'calls=15') + PASS, 0),
                             (REPORT.replace('low_ticks=-15', 'low_ticks=40') + PASS, 0),
                             (REPORT.replace('cancellations=0', 'cancellations=1') + PASS, 0),
                             (REPORT.replace('guest_hz=19200000', 'guest_hz=0') + PASS, 0),
                             (REPORT + 'morph: Guest execution deadline exceeded', 1)]:
            with self.subTest(code=code, output=output), self.assertRaises(ValueError):
                parse(output, code)


if __name__ == '__main__':
    unittest.main()
