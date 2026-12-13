"""Verify the embedded synthetic ARM64 diagnostic payloads are reproducible."""
import hashlib
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
COMMON = ['--periodic', '--stress', '--absolute', '--very-slow-period', '--quiet-irq', '--no-callback', '--poll', '--no-barriers']
VARIANTS = {
    'native_irq.bin': [],
    'native_one_then_poll.bin': ['--one-then-poll'],
    'native_delayed_first_irq.bin': ['--delayed-first-irq'],
    'native_external_irq.bin': ['--external-irq'],
    'native_alternate_ppi.bin': ['--alternate-ppi'],
    'native_physical_timer.bin': ['--physical-timer'],
    'native_split_eoi.bin': ['--split-eoi'],
    'native_write_irq.bin': ['--poll-store'],
    'native_edge_timer.bin': ['--edge-timer'],
    'native_retry_mmio.bin': ['--retry-mmio'],
    'native_sample_ctl.bin': ['--sample-ctl'],
    'native_external_with_timer.bin': ['--external-irq', '--external-with-timer'],
    'native_external_timer_masked.bin': ['--external-irq', '--external-with-timer', '--external-timer-masked'],
    'native_external_ppi.bin': ['--external-irq', '--external-ppi', '--edge-timer'],
    'native_software_ppi.bin': ['--external-irq', '--software-ppi'],
}


class TimerPayloadTests(unittest.TestCase):
    def test_reproducibility(self):
        with tempfile.TemporaryDirectory() as directory:
            for name, flags in VARIANTS.items():
                with self.subTest(name=name):
                    output = pathlib.Path(directory) / name
                    subprocess.run([sys.executable, str(ROOT / 'tools/make_irq_payload.py'), str(output), *COMMON, *flags], check=True, capture_output=True, timeout=15)
                    expected = (ROOT / 'src' / name).read_bytes()
                    self.assertEqual(len(expected), 4096)
                    self.assertEqual(output.read_bytes(), expected)

    def test_dual_wfi_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            output = pathlib.Path(directory) / 'dual.bin'
            flags = [flag for flag in COMMON if flag not in ('--poll', '--no-barriers')]
            cmd = [sys.executable, str(ROOT / 'tools/make_irq_payload.py'), str(output),
                   '--dual-wfi', *flags]
            self.assertNotEqual(subprocess.run([*cmd, '--poll'], capture_output=True, timeout=15).returncode, 0)
            subprocess.run(cmd, check=True, capture_output=True, timeout=15)
            self.assertEqual(output.read_bytes(), (ROOT / 'src/native_dual_wfi.bin').read_bytes())

    def test_dual_mmio_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            output = pathlib.Path(directory) / 'dual-mmio.bin'
            flags = [f for f in COMMON if f not in ('--poll', '--no-barriers')]
            command = [sys.executable, str(ROOT / 'tools/make_irq_payload.py'), str(output),
                       '--dual-mmio', *flags]
            result = subprocess.run([*command, '--dual-wfi'], capture_output=True, timeout=15)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(output.exists())
            subprocess.run(command, check=True, capture_output=True, timeout=15)
            payload = output.read_bytes()
            self.assertEqual(payload, (ROOT / 'src/native_dual_mmio.bin').read_bytes())
            self.assertEqual(len(payload), 4096)
            self.assertEqual(payload[0xc8:0xd0], bytes.fromhex('6e1840b9 df410271'))

    def test_wfi_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            output = pathlib.Path(directory) / 'wfi.bin'
            flags = [flag for flag in COMMON if flag != '--poll']
            subprocess.run([sys.executable, str(ROOT / 'tools/make_irq_payload.py'), str(output), *flags], check=True, capture_output=True, timeout=15)
            self.assertEqual(output.read_bytes(), (ROOT / 'src/native_wfi_irq.bin').read_bytes())

    def test_timer_state_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            output = pathlib.Path(directory) / 'states.bin'
            flags = [flag for flag in COMMON if flag != '--poll'] + ['--timer-state-transitions']
            subprocess.run([sys.executable, str(ROOT / 'tools/make_irq_payload.py'), str(output), *flags], check=True, capture_output=True, timeout=15)
            self.assertEqual(output.read_bytes(), (ROOT / 'src/native_timer_states.bin').read_bytes())

    def test_counter_continuity_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            output = pathlib.Path(directory) / 'counter.bin'
            subprocess.run([sys.executable, str(ROOT / 'tools/make_irq_payload.py'), str(output), *COMMON, '--counter-continuity'], check=True, capture_output=True, timeout=15)
            self.assertEqual(output.read_bytes(), (ROOT / 'src/native_counter_continuity.bin').read_bytes())

    def test_counter_no_mmio_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            output = pathlib.Path(directory) / 'counter-no-mmio.bin'
            subprocess.run([sys.executable, str(ROOT / 'tools/make_irq_payload.py'), str(output), *COMMON, '--counter-continuity', '--counter-no-mmio'], check=True, capture_output=True, timeout=15)
            self.assertEqual(output.read_bytes(), (ROOT / 'src/native_counter_no_mmio.bin').read_bytes())

    def test_counter_bracket_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            output = pathlib.Path(directory) / 'bracket.bin'
            command = [sys.executable, str(ROOT / 'tools/make_irq_payload.py'), str(output),
                       *COMMON, '--counter-bracket']
            wrong = subprocess.run(command, capture_output=True, timeout=15)
            self.assertNotEqual(wrong.returncode, 0)
            self.assertFalse(output.exists())
            subprocess.run([*command, '--counter-continuity', '--counter-no-mmio'],
                           check=True, capture_output=True, timeout=15)
            data = output.read_bytes()
            self.assertEqual(len(data), 4096)
            self.assertEqual(data, (ROOT / 'src/native_counter_bracket.bin').read_bytes())
            for first in (2, 5, 27):
                words = [0xd5033fdf, 0xd53be020 + first, 0xd5033fdf, 0xd53be040 + first + 1,
                         0xd5033fdf, 0xd53be020 + first + 2, 0xd5033fdf]
                self.assertEqual(data.count(b''.join(w.to_bytes(4, 'little') for w in words)), 1)

    def test_original_control_digest(self):
        payload = (ROOT / 'src/native_irq.bin').read_bytes()
        self.assertEqual(hashlib.sha256(payload).hexdigest(), 'b15eb1a32e0935baa79dd6a89f812dff797a837f290cc8940943d78f42ad032c')


if __name__ == '__main__':
    unittest.main()
