"""Offline checks for public evidence. No host or guest access."""
import json
import unittest
from pathlib import Path

from desktop_report import report
from system_graphics import BOUNDS, COUNTERS, TIMINGS


class DesktopReportTests(unittest.TestCase):
    def setUp(self):
        self.result = dict(iso_attached=False, storage_guard_verified=True, gate_verified=True,
                           gate_attempt=5, reason='operator-stop', exit=0, native_view=True,
                           presentation='d3d11', display_ready_observed=True, native_input_armed=True,
                           graphics_report='saved', network_mode='nat', network_adapter='ncm',
                           network_attached=True, ncm_data_observed=True, dhcp_ack_observed=True,
                           initial_allocated=4096, final_allocated=8192, ram_pauses=2, storage_pauses=0,
                           minimum_available_mib=902, tpm_relay=dict(restored=True, startup=1, pcr_extend=83))
        counters = dict.fromkeys(COUNTERS, 0)
        counters['frames_presented'] = 5
        graphics = dict(morph_graphics=1, scope='host', counters=counters, bounds_us=BOUNDS,
                        hist={key: [0]*8 for key in TIMINGS})
        self.stderr = (b'MORPH: dual clock bounds accepted attempt=5\nMORPH: dual clock preflight complete\n'
                       b'MORPH: D3D11 first frame submitted\nMORPH: Ethernet dns-out-invalid\n'
                       b'MORPH: Ethernet dns out\n' + json.dumps(graphics).encode() + b'\n')

    def test_only_allowlisted_observations_leave_capture(self):
        extra = dict(vm_binding_sha256='private', engine_receipt='private', events=['private'],
                     network_progress={'markers': ['private']}, account='private', hostname='private')
        self.result['tpm_relay']['error_counts'] = {'private': 1}
        result = report(self.result | extra, self.stderr + b'private\nMORPH: Ethernet private read\n')
        self.assertNotIn('private', json.dumps(result))
        self.assertEqual(result['network']['markers'], ['dns-out'])
        self.assertEqual(result['host_display']['frames_presented'], 5)
        self.assertEqual(result['host_memory']['pauses'], 2)
        self.assertNotIn('internet_verified', result['network'])
        self.assertNotIn('desktop_verified', result)

    def test_wrong_run_or_malformed_fields_rejected(self):
        for change in (dict(iso_attached=True), dict(gate_attempt=6), dict(exit=False),
                       dict(initial_allocated=-1), dict(final_allocated=65 << 30),
                       dict(storage_pauses='private'), dict(reason='resource-guard'),
                       dict(tpm_relay=None), dict(network_mode='off'), dict(network_adapter='rndis')):
            with self.subTest(change=change), self.assertRaises(ValueError):
                report(self.result | change, self.stderr)
        for marker in (b'MORPH: D3D11 first frame submitted', b'{"morph_graphics":'):
            with self.assertRaises(ValueError):
                report(self.result, self.stderr.replace(marker, b'absent'))

    def test_public_example_has_no_private_fields(self):
        path = Path(__file__).resolve().parents[1]/'docs/evidence/windows-arm64-desktop.json'
        public = json.loads(path.read_bytes())
        template = report(self.result, self.stderr)
        self.assertEqual(public.keys(), template.keys())
        self.assertEqual(public['schema'], template['schema'])
        for section in ('boot', 'network', 'storage', 'host_display', 'host_memory'):
            self.assertEqual(public[section].keys(), template[section].keys())
        self.assertTrue({'dns-read', 'tcp-read'}.issubset(public['network']['markers']))
