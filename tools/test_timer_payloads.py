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

    def test_original_control_digest(self):
        payload = (ROOT / 'src/native_irq.bin').read_bytes()
        self.assertEqual(hashlib.sha256(payload).hexdigest(), 'b15eb1a32e0935baa79dd6a89f812dff797a837f290cc8940943d78f42ad032c')


if __name__ == '__main__':
    unittest.main()
