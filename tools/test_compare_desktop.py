"""Synthetic offline fixtures; no VM, performance probe or private capture needed."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from compare_desktop import compare, main
from network_progress import evidence
from system_graphics import BOUNDS, COUNTERS, TIMINGS
from system_profile import DISK_FIELDS, summarize


class CompareDesktopTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.ref, self.cand = [Path(directory.name) / name for name in ('private-reference', 'private-candidate')]
        self.result = dict(reason='operator-stop', exit=0, iso_attached=False, native_view=True,
                           native_input_armed=True, display_ready_observed=True, presentation='d3d11',
                           graphics_stats_requested=True, graphics_report='saved', storage_guard_verified=True,
                           gate_verified=True, clipboard_device_attached=False, clipboard_tools_attached=False,
                           network_mode='nat', network_adapter='ncm', network_attached=True,
                           rndis_data_observed=False, ncm_data_observed=True, dhcp_ack_observed=True,
                           launcher_sha256='a' * 64, vm_binding_sha256='b' * 64, handoff_sha256='c' * 64,
                           engine_receipt='d' * 64, restart_index=0, clock_retry=0, ram_pauses=0, storage_pauses=0,
                           minimum_available_mib=2048, minimum_free_bytes=27 << 30,
                           initial_allocated=16 << 30, final_allocated=17 << 30,
                           events=[{'private-event': 'private-value'}])
        self.result['network_progress'] = evidence(self.result, (
            b'MORPH: Ethernet dns out\n'
            b'MORPH: NCM profile v1 queries=2 repeats=0 retired=0 unmatched=0 '
            b'answers=1 empty=0 errors=0 truncated=0 resolver_ms=0,1,0,0,0 usb_ms=1,0,0,0,0 '
            b'blocks=2 batched=1 datagrams=3\n'
        ))
        self.samples = [dict.fromkeys(DISK_FIELDS, 0) | dict(
            elapsed_ns=ns, cpu_sample_ns=ns, qemu_cpu_ns=ns // 2, controller_cpu_ns=ns // 10,
            host_available_mib=2200, working_set=200 << 20, private=400 << 20)
            for ns in (1_000_000_000, 6_000_000_000, 11_000_000_000)]
        self.profile = dict(version=1, sampling_error=None, samples=self.samples, summary=summarize(self.samples),
                            screendump={'count': 0}, frame_preparation={'count': 0}, input_dispatch={'count': 0})
        self.graphics = dict(morph_graphics=1, scope='host', bounds_us=BOUNDS,
                             counters=dict.fromkeys(COUNTERS, 0), hist={key: [0] * 8 for key in TIMINGS})
        self.graphics['counters']['frames_presented'] = 250
        self.graphics['hist']['prepare_us'][1] = 10
        self.graphics['hist']['present_submit_us'][1] = 5
        self.graphics['hist']['present_interval_us'][6] = 4
        for folder in (self.ref, self.cand):
            folder.mkdir()
            self.put(folder, 'result', self.result)
            self.put(folder, 'performance', self.profile)
            self.put(folder, 'graphics', self.graphics)

    @staticmethod
    def put(folder, name, value):
        (folder / (name + '.json')).write_text(json.dumps(value, indent=2), encoding='utf-8')

    def test_matched_uses_only_aggregate_observations(self):
        samples = [sample | {'controller_cpu_ns': 2 * sample['controller_cpu_ns']} for sample in self.samples]
        self.put(self.cand, 'performance', self.profile | {'samples': samples, 'summary': summarize(samples),
                 'first_capture_ms': 1234, 'private-account': 'private-name'})
        row = compare(self.ref, self.cand)
        self.assertEqual(row['status'], 'review')
        left, right = row['reference'], row['candidate']
        self.assertEqual(left['cpu'], dict(samples=3, window_seconds=10, controller_cores=.1, qemu_cores=.5))
        self.assertEqual(right['cpu']['controller_cores'], .2)
        self.assertEqual(right['memory'], dict(session_host_available_mib=2048, sampled_host_available_mib=2200,
                                               qemu_working_set_mib=200, qemu_private_commit_mib=400))
        self.assertEqual(left['display']['upper_bounds_us'], BOUNDS + [None])
        self.assertEqual(left['display']['host_buckets']['present_interval_us'], [0, 0, 0, 0, 0, 0, 4, 0])
        self.assertIsNone(left['display']['host_buckets']['input_queue_us'])
        self.assertTrue(left['network']['dns_markers']['out'])
        self.assertFalse(left['network']['dns_markers']['read'])
        traffic = left['network']['dns_usb']
        self.assertEqual(traffic['query_to_adapter_buckets'], [0, 1, 0, 0, 0])
        self.assertEqual(traffic['adapter_to_usb_buckets'], [1, 0, 0, 0, 0])
        self.assertEqual(traffic['usb_multi_frame_blocks'], 1)
        serialized = json.dumps(row)
        for forbidden in ('private-', 'first_capture', 'frames_presented', 'fps', 'sha256', 'engine_receipt', 'd' * 64):
            self.assertNotIn(forbidden, serialized)

    def test_changes_pauses_and_abort_are_not_comparable(self):
        self.put(self.cand, 'result', self.result | dict(presentation='gdi', ram_pauses=1,
                 launcher_sha256='f' * 64, reason='private-sensitive-stop', exit=1))
        row = compare(self.ref, self.cand)
        self.assertEqual(row['status'], 'blocked')
        self.assertEqual(row['configuration_differences'], ['display', 'pinned-inputs'])
        self.assertEqual(row['candidate']['blockers'], ['session-not-completed', 'resource-paused'])
        self.assertNotIn('private-', json.dumps(row))

    def test_guard_stop_keeps_storage_evidence_separate_from_guest_growth(self):
        self.put(self.cand, 'result', self.result | dict(reason='resource-guard', exit=1,
                 stop_detail='host-storage', minimum_free_bytes=19683 << 20, final_allocated=16 << 30))
        row = compare(self.ref, self.cand)
        self.assertEqual(row['status'], 'blocked')
        self.assertEqual(row['candidate']['blockers'], ['session-not-completed', 'storage-guard-stop'])
        self.assertEqual(row['candidate']['storage'], {'min_host_free_mib': 19683,
                                                      'guest_allocation_change_bytes': 0})
        self.assertEqual(row['reference']['storage']['guest_allocation_change_bytes'], 1 << 30)
        self.put(self.cand, 'result', self.result | dict(reason='resource-guard', exit=1,
                 stop_detail='private-value', minimum_free_bytes=True))
        row = compare(self.ref, self.cand)
        self.assertIsNone(row['candidate']['storage'])
        self.assertIn('resource-guard-stop', row['candidate']['blockers'])
        self.assertNotIn('private-value', json.dumps(row))

    def test_legacy_clipboard_state_blocks_comparison_but_preserves_network_evidence(self):
        del self.result['clipboard_device_attached'], self.result['clipboard_tools_attached']
        self.put(self.ref, 'result', self.result)
        row = compare(self.ref, self.cand)
        self.assertEqual(row['status'], 'blocked')
        self.assertIn('clipboard-configuration-unverified', row['reference']['blockers'])
        self.assertIn('clipboard', row['configuration_differences'])
        self.assertTrue(row['reference']['network']['dns_markers']['out'])

    def test_hardlinked_capture_is_rejected(self):
        (self.cand / 'alias').hardlink_to(self.cand / 'result.json')
        row = compare(self.ref, self.cand)
        self.assertEqual(row['candidate']['blockers'], ['result-invalid'])

    def test_window_mismatch_is_symmetric_and_same_capture_is_blocked(self):
        self.put(self.cand, 'performance', self.profile | {'samples': self.samples[:2], 'summary': summarize(self.samples[:2])})
        for left, right in ((self.ref, self.cand), (self.cand, self.ref)):
            self.assertEqual(compare(left, right)['pair_issues'], ['cpu-windows-differ'])
        self.assertEqual(compare(self.ref, self.ref)['pair_issues'], ['same-capture-directory'])

    def test_missing_and_short_reports_do_not_become_zero(self):
        (self.cand / 'graphics.json').unlink()
        (self.cand / 'performance.json').unlink()
        embedded = self.result['network_progress'].copy()
        del embedded['ncm_profile']
        self.put(self.cand, 'result', self.result | {'network_progress': embedded})
        row = compare(self.ref, self.cand)
        self.assertEqual(row['status'], 'partial')
        data = row['candidate']
        self.assertIsNone(data['cpu'])
        self.assertIsNone(data['display'])
        self.assertIsNone(data['network']['dns_usb'])
        self.assertEqual(data['issues'], ['performance-missing', 'graphics-missing', 'dns-usb-profile-missing'])
        self.put(self.cand, 'performance', self.profile | {'samples': self.samples[:1], 'summary': summarize(self.samples[:1])})
        data = compare(self.ref, self.cand)['candidate']
        self.assertIsNone(data['cpu'])
        self.assertIn('cpu-needs-two-samples', data['issues'])
        self.assertEqual(data['memory']['qemu_working_set_mib'], 200)
        self.put(self.cand, 'performance', self.profile | {'sampling_error': 'private-error'})
        data = compare(self.ref, self.cand)['candidate']
        self.assertIn('sampling-failed', data['issues'])
        self.assertIsNone(data['cpu'])
        self.assertNotIn('qemu_working_set_mib', data['memory'])

    def test_unverified_samples_cannot_supply_cpu_rates(self):
        for samples in (self.samples[:-1], self.samples[::-1],
                        self.samples[:-1] + [self.samples[-1] | {'qemu_cpu_ns': 10_000_000_000}],
                        self.samples[:-1] + [self.samples[-1] | {'rd_bytes': False}]):
            self.put(self.cand, 'performance', self.profile | {'samples': samples})
            row = compare(self.ref, self.cand)['candidate']
            self.assertIsNone(row['cpu'])
            self.assertIn('sample-summary-invalid', row['issues'])

    def test_wrong_numeric_types_and_invalid_ncm_conservation(self):
        for value in (True, '2', -1, float('inf'), float('nan')):
            with self.subTest(value=value):
                self.put(self.cand, 'performance', self.profile | {
                    'summary': self.profile['summary'] | {'qemu_cpu_cores': value}})
                row = compare(self.ref, self.cand)['candidate']
                self.assertIsNone(row['cpu'])
                self.assertTrue({'performance-invalid', 'sample-summary-invalid'} & set(row['issues']))
        self.graphics['hist']['present_submit_us'][0] = False
        self.put(self.cand, 'graphics', self.graphics)
        self.result['network_progress']['ncm_profile']['usb_in']['frames'] = 1
        self.put(self.cand, 'result', self.result)
        row = compare(self.ref, self.cand)['candidate']
        self.assertIn('graphics-invalid', row['issues'])
        self.assertIsNone(row['display'])
        self.assertIn('dns-usb-profile-invalid', row['issues'])
        self.assertIsNone(row['network']['dns_usb'])

    def test_screenshot_profile_and_offline_session(self):
        for folder in (self.ref, self.cand):
            self.put(folder, 'result', self.result | dict(presentation='screenshot', native_view=False,
                     native_input_armed=False, graphics_stats_requested=False, network_mode='off',
                     network_adapter=None, network_attached=False, ncm_data_observed=False, dhcp_ack_observed=False))
            self.put(folder, 'performance', self.profile | {
                'screendump': {'count': 30, 'p50_ms': 8, 'p95_ms': 13},
                'frame_preparation': {'count': 30, 'p50_ms': 4, 'p95_ms': 7}})
            (folder / 'graphics.json').write_text('irrelevant private data', encoding='utf-8')
        row = compare(self.ref, self.cand)
        self.assertEqual(row['status'], 'review')
        self.assertEqual(row['reference']['display']['screendump'], dict(observations=30, p50_ms=8, p95_ms=13))
        self.assertIsNone(row['reference']['display']['input_dispatch'])
        self.assertEqual(row['reference']['network'], {'enabled': False})

    def test_quiet_network_has_recorded_zeros_but_no_latency_samples(self):
        self.result['network_progress'] = evidence(self.result, (
            b'MORPH: NCM profile v1 queries=0 repeats=0 retired=0 unmatched=0 '
            b'answers=0 empty=0 errors=0 truncated=0 resolver_ms=0,0,0,0,0 usb_ms=0,0,0,0,0 '
            b'blocks=0 batched=0 datagrams=0\n'
        ))
        self.put(self.cand, 'result', self.result)
        traffic = compare(self.ref, self.cand)['candidate']['network']['dns_usb']
        self.assertEqual(traffic['dns_queries'], 0)
        self.assertEqual(traffic['usb_completed_blocks'], 0)
        self.assertIsNone(traffic['query_to_adapter_buckets'])
        self.assertIsNone(traffic['adapter_to_usb_buckets'])

    def test_bounded_json_and_cli_errors_have_no_input_text(self):
        target = self.cand / 'result.json'
        for raw in (b'{"private":"unterminated', b'{"exit":0,"exit":1}',
                    b'{"value":1e400}', b' ' * ((64 << 10) + 1)):
            with self.subTest(length=len(raw)):
                target.write_bytes(raw)
                self.assertEqual(compare(self.ref, self.cand)['candidate']['blockers'], ['result-invalid'])
        target.unlink()
        target.mkdir()
        self.assertEqual(compare(self.ref, self.cand)['candidate']['blockers'], ['result-invalid'])
        target.rmdir()
        # Files that may exist in an actual directory are deliberately not read.
        (self.cand / 'launcher-stderr.log').mkdir()
        (self.cand / 'latest.png').mkdir()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(main([str(self.ref), str(self.cand)]), 1)
            self.assertEqual(main(['--private-argument']), 2)
        self.assertEqual(json.loads(out.getvalue())['candidate']['blockers'], ['result-missing'])
        self.assertNotIn('private-', out.getvalue() + err.getvalue())


if __name__ == '__main__':
    unittest.main()
