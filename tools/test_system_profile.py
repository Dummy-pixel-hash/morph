"""Offline profiler checks: synthetic QMP data and the test runner itself only."""
import json
import queue
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import system_profile as perf


def block(n):
    return {'device': 'private-disk', 'file': 'not-for-report', 'stats': {
        'rd_bytes': n * perf.MIB, 'wr_bytes': 0, 'rd_operations': n * 2,
        'wr_operations': 0, 'rd_total_time_ns': n * 8_000_000,
        'wr_total_time_ns': 0, 'extra': 'not-for-report'}}


class SystemProfileTests(unittest.TestCase):
    def test_rates_use_deltas_and_elapsed_time_not_nominal_interval(self):
        def row(t, n):
            return dict(elapsed_ns=t * perf.SECOND, cpu_sample_ns=t * perf.SECOND, qemu_cpu_ns=n * perf.SECOND,
                        controller_cpu_ns=n * 100_000_000, working_set=n * perf.MIB,
                        private=2 * n * perf.MIB, host_available_mib=5000 - n,
                        **perf.disk_counters([block(n)]))
        rows = [row(1, 100), row(7, 102), row(11, 115)]
        result = perf.summarize(rows)
        self.assertEqual(result['sample_window_s'], 10)
        self.assertEqual(result['qemu_cpu_cores'], 1.5)
        self.assertEqual(result['controller_cpu_cores'], .15)
        delayed = perf.summarize(rows[:-1] + [rows[-1] | dict(elapsed_ns=12 * perf.SECOND)])
        self.assertEqual(delayed['qemu_cpu_cores'], 1.5)
        self.assertEqual(delayed['read_mib_s'], 1.364)
        self.assertEqual(result['read_mib_s'], 1.5)
        self.assertEqual(result['read_iops'], 3)
        self.assertEqual(result['read_mean_ms'], 4)
        self.assertEqual(result['write_mib_s'], 0)
        self.assertIsNone(result['write_mean_ms'])
        self.assertEqual(result['max_sampled_working_set_mib'], 115)
        self.assertEqual(result['max_sampled_private_mib'], 230)
        self.assertEqual(result['min_host_available_mib'], 4885)
        self.assertIsNone(perf.summarize([]))
        self.assertNotIn('read_mib_s', perf.summarize(rows[:1]))
        for change in (dict(elapsed_ns=0), dict(wr_operations=-1), dict(qemu_cpu_ns=0)):
            with self.assertRaises(ValueError):
                perf.summarize(rows + [row(20, 200) | change])

    @patch('system_profile.process_counters', return_value=(42, 99, 128, 256))
    @patch('system_profile.time.monotonic_ns')
    def test_throttled_samples_capture_cost_and_no_sensitive_data(self, clock, counters):
        clock.return_value = 0
        profile = perf.SystemProfile()
        execute = Mock(return_value=[block(1), {'device': 'install', 'file': 'not-for-report'}])
        profile.sample([], 'not-for-report', 2345, execute)
        clock.return_value = 10_000_000
        profile.frame(2_000_000, 8_000_000)
        profile.sample([], 'not-for-report', 2345, execute)
        execute.assert_called_once_with('query-blockstats', timeout=.5)
        self.assertEqual(counters.call_count, 1)
        clock.return_value = perf.SAMPLE_INTERVAL
        profile.sample([], 'not-for-report', 2000, execute)
        self.assertEqual(execute.call_count, 2)
        with tempfile.TemporaryDirectory() as tmp:
            profile.save(Path(tmp))
            text = (Path(tmp)/'performance.json').read_text()
            self.assertNotIn('not-for-report', text)
            report = json.loads(text)
            self.assertEqual(report['summary']['samples'], 2)
            self.assertIsNone(report['sampling_error'])
            self.assertEqual(report['first_capture_ms'], 10)
            self.assertEqual(report['screendump']['p95_ms'], 6)
            self.assertEqual(report['frame_preparation']['p50_ms'], 2)
            self.assertEqual(report['input_dispatch'], {'count': 0})
            with self.assertRaises(FileExistsError):
                profile.save(Path(tmp))

    @patch('system_profile.process_counters', return_value=(42, 99, 128, 256))
    def test_optional_sampling_disables_on_timeout_or_bad_counters(self, counters):
        for reply in (queue.Empty(), RuntimeError('unsupported'), [], [block(-1)],
                      [{'device': 'private-disk', 'stats': {'rd_bytes': True}}]):
            profile = perf.SystemProfile()
            execute = Mock(side_effect=[reply])
            profile.sample([], '', 1400, execute)
            profile.sample([], '', 1400, execute)
            self.assertEqual(execute.call_count, 1)
            self.assertEqual(profile.failure, 'disk-counters-unavailable')
            self.assertFalse(profile.samples)
        counters.side_effect = OSError('not available')
        execute = Mock()
        profile = perf.SystemProfile()
        profile.sample([], '', 1400, execute)
        execute.assert_not_called()
        self.assertEqual(profile.failure, 'process-counters-unavailable')

    @patch('system_profile.process_counters', side_effect=[(1, 3, 4, 5), (2, 4, 5, 6)])
    def test_process_change_stops_sampling_and_transport_closure_propagates(self, counters):
        profile = perf.SystemProfile()
        execute = Mock(return_value=[block(1)])
        profile.sample([], '', 2000, execute)
        profile.next_sample = 0
        profile.sample([], '', 2000, execute)
        self.assertEqual(profile.failure, 'process-counters-unavailable')
        self.assertEqual(len(profile.samples), 1)
        counters.side_effect = [(1, 3, 4, 5)]
        execute.side_effect = EOFError()
        with self.assertRaises(EOFError):
            perf.SystemProfile().sample([], '', 2000, execute)

    def test_bad_thread_ids_rejected_before_open(self):
        for tids in ([], [1], [1, 1], [-1, 2], [True, 2], [1, 2**32]):
            with self.assertRaises(ValueError):
                perf.process_counters([{'thread-id': t} for t in tids], '')

    @unittest.skipUnless(sys.platform == 'win32', 'Windows process counters')
    def test_read_only_counters_for_this_test_process(self):
        done = threading.Event()
        worker = threading.Thread(target=done.wait, args=(5,))
        worker.start()
        try:
            cpus = [{'thread-id': threading.get_native_id()}, {'thread-id': worker.native_id}]
            created, cpu, working_set, private = perf.process_counters(cpus, sys.executable)
            self.assertGreater(created, 0)
            self.assertGreaterEqual(cpu, 0)
            self.assertGreater(working_set, 0)
            self.assertGreater(private, 0)
            with self.assertRaisesRegex(ValueError, 'owner image'):
                perf.process_counters(cpus, 'wrong.exe')
        finally:
            done.set()
            worker.join()
