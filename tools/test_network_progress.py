"""Network progress checks using fixed log fragments and synthetic QMP only."""
import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import network_progress as progress
import system_boot_lab as lab


RECORD = dict(network_mode='nat', network_attached=True,
              rndis_data_observed=False, dhcp_ack_observed=False)


class ProgressTests(unittest.TestCase):
    def test_profile_from_native_ncm_fixture(self):
        compiler = shutil.which('clang') or shutil.which('cc')
        if not compiler:
            self.skipTest('C compiler not on PATH')
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp)/'check.exe'
            source = Path(__file__).with_name('test_dns_profile.c')
            subprocess.run([compiler, '-std=c11', '-Wall', '-Wextra', '-Werror', source, '-o', exe],
                           check=True, timeout=30)
            data = subprocess.check_output([exe], timeout=5)
        self.assertNotIn(b'private', data)
        self.assertNotIn(b'49152', data)
        self.assertNotIn(b'12345', data)
        row = RECORD | dict(network_adapter='ncm', ncm_data_observed=True)
        result = progress.evidence(row, data)
        self.assertIsNone(result['internet_verified'])
        self.assertNotIn('ncm_profile', progress.evidence(row, b''))
        self.assertNotIn('ncm_profile', progress.evidence(RECORD, data))
        self.assertNotIn('ncm_profile', progress.evidence(row | dict(network_mode='isolated'), data))
        summary = result['ncm_profile']
        self.assertEqual(summary['status'], 'observed')
        self.assertEqual(summary['dns'], {'queries': 6, 'repeated_keys': 1, 'retired': 1,
            'pending_at_exit': 0, 'unmatched_replies': 1, 'matched_replies': 4,
            'with_answers': 1, 'no_answers': 1, 'error_rcode': 1, 'truncated': 1,
            'query_to_adapter': [1, 0, 1, 1, 1], 'adapter_to_usb': [3, 1, 0, 0, 0]})
        self.assertEqual(summary['usb_in'], {'completed_blocks': 4, 'multi_frame_blocks': 1, 'frames': 6})

    def test_bad_ncm_counters_never_appear_in_report(self):
        line = (b'MORPH: NCM profile v1 queries=0 repeats=0 retired=0 unmatched=0 '
                b'answers=0 empty=0 errors=0 truncated=0 resolver_ms=0,0,0,0,0 '
                b'usb_ms=0,0,0,0,0 blocks=0 batched=0 datagrams=0')
        self.assertEqual(progress.ncm_profile(line)['status'], 'observed')
        for invalid in (line + b' private', line + b'\n' + line, line[:-1], line + b'0'*600,
                        line.replace(b'queries=0', b'queries=65'), line.replace(b'repeats=0', b'repeats=1'),
                        line.replace(b'unmatched=0', b'unmatched=4294967296'),
                        line.replace(b'errors=0', b'errors=1'), line.replace(b'usb_ms=0', b'usb_ms=1'),
                        line.replace(b'batched=0', b'batched=1'), line.replace(b'datagrams=0', b'datagrams=1')):
            with self.subTest(invalid=invalid):
                self.assertEqual(progress.ncm_profile(invalid), {'status': 'invalid'})

    def test_profile_only_for_explicit_profiled_ncm_nat_disk_boot(self):
        name = 'MORPH_EXPERIMENTAL_NCM_PROFILE'
        with patch.dict(lab.os.environ, {name: '1', 'MORPH_EXPERIMENTAL_EXTRA': '1'}, clear=True):
            for mode in ('off', 'nat', 'isolated'):
                for adapter in ('rndis', 'ncm', None):
                    for profile in (False, True):
                        for iso in (None, 'installer.iso'):
                            args = SimpleNamespace(network=mode, adapter=adapter, profile=profile, iso=iso)
                            env = lab.launcher_environment(args)
                            self.assertEqual(env['MORPH_EXPERIMENTAL_DUAL_GATE'], '1')
                            self.assertNotIn('MORPH_EXPERIMENTAL_EXTRA', env)
                            self.assertEqual(env.get(name), '1' if mode == 'nat' and adapter == 'ncm'
                                             and profile and not iso else None)

    def test_control_errors_are_not_driver_identification(self):
        lines = [b'usbnet: failed control transaction: request ' + text for text in [
            b'0x8006 value 0x600 index 0x0 length 0xa',
            b'0xa121 value 0x0 index 0x0 length 0x7',
            b'0x2120 value 0x0 index 0x0 length 0x7',
            b'0x2122 value 0x1 index 0x0 length 0x0',
            b'0x201 value 0x0 index 0x2 length 0x0',
            b'0x201 value 0x0 index 0x81 length 0x0',
            b'0x201 value 0x0 index 0x82 length 0x0',
            b'0x201 value 0x0 index 0x1 length 0x0']]
        result = progress.evidence(RECORD, b'\r\n'.join(lines))
        self.assertEqual(result['stage'], 'adapter-attached-only')
        self.assertEqual(result['failed_usb_controls'], dict(serial=3, endpoint_clear=3,
                                                            device_qualifier=1, other=1))
        self.assertIsNone(result['internet_verified'])

    def test_requests_never_infer_success_or_expose_log_data(self):
        data = (b'private-value MORPH: RNDIS query requested\n'
                b'MORPH: RNDIS initialize requested\r\r\n'
                b'MORPH: RNDIS initialize requested\n'
                b'MORPH: RNDIS set requested\nMORPH: RNDIS halt requested\n')
        result = progress.evidence(RECORD, data)
        self.assertEqual(result['requests'], ['initialize', 'set', 'halt'])
        self.assertEqual(result['stage'], 'set-requested')
        self.assertFalse(result['rndis_data_observed'])
        self.assertFalse(result['dhcp_ack_observed'])
        self.assertNotIn('private-value', json.dumps(result))
        self.assertEqual(progress.evidence(RECORD | dict(rndis_data_observed=True), data)['stage'],
                         'data-enabled-no-ack-observed')
        # A short-lived filter may have cleared between samples.
        ack = progress.evidence(RECORD | dict(dhcp_ack_observed=True), data)
        self.assertEqual(ack['stage'], 'dhcp-ack-observed')
        self.assertFalse(ack['rndis_data_observed'])
        self.assertIsNone(ack['internet_verified'])

    def test_before_and_after_dhcp_are_independent_and_do_not_log_addresses(self):
        lines = (b'MORPH: Ethernet gateway-arp read\n'
                 b'MORPH: post-DHCP gateway out matched\n'
                 b'MORPH: post-DHCP gateway out matched\n'
                 b'MORPH: post-DHCP gateway read unmatched\n'
                 b'MORPH: post-DHCP resolver in matched\n'
                 b'MORPH: post-DHCP gateway read matched private\n')
        self.assertEqual(progress.data_path(lines), [
            'gateway-arp-read', 'post-dhcp-gateway-out-matched',
            'post-dhcp-gateway-read-unmatched', 'post-dhcp-resolver-in-matched'])
        self.assertIsNone(progress.evidence(RECORD, lines)['internet_verified'])

    def test_oid_outcomes_are_bounded_and_do_not_infer_driver_start(self):
        data = (b'MORPH: RNDIS set requested\nMORPH: RNDIS set filter accepted\n'
                b'MORPH: RNDIS set filter accepted\nMORPH: RNDIS set config rejected\n'
                b'MORPH: RNDIS query multicast accepted\nMORPH: RNDIS query private rejected\n')
        result = progress.evidence(RECORD, data)
        self.assertEqual(result['oid_results'], ['set-filter-accepted', 'set-config-rejected',
                                                 'query-multicast-accepted'])
        self.assertEqual(result['stage'], 'set-requested')
        self.assertFalse(result['rndis_data_observed'])
        self.assertNotIn('private', json.dumps(result))

    def test_socket_pressure_is_a_fixed_one_shot_not_a_dns_verdict(self):
        line = b'MORPH: Winsock multi-batch poll'
        report = progress.evidence(RECORD, b'\n'.join([line, line, line + b' private']))
        self.assertEqual(report['data_path'], ['winsock-multi-batch'])
        self.assertIsNone(report['internet_verified'])

    def test_only_fixed_data_categories_are_emitted(self):
        data = (b'MORPH: Ethernet framing padding\r\nMORPH: Ethernet gateway-arp out\n'
                b'MORPH: Ethernet gateway-arp in\nMORPH: Ethernet gateway-arp read\n'
                b'MORPH: Ethernet dns out\nMORPH: Ethernet dns out\n'
                b'MORPH: Ethernet dns in private\nMORPH: Ethernet unknown read\n'
                b'MORPH: Ethernet framing discard\nMORPH: Ethernet tcp read\n')
        result = progress.evidence(RECORD | dict(rndis_data_observed=True, dhcp_ack_observed=True), data)
        self.assertEqual(result['data_path'], ['framing-padding', 'gateway-arp-out', 'gateway-arp-in',
                                               'gateway-arp-read', 'dns-out', 'framing-discard', 'tcp-read'])
        self.assertNotIn('private', json.dumps(result))
        self.assertIsNone(result['internet_verified'])
        self.assertEqual(progress.data_path(b''), [])

    def test_read_only_summary_of_old_capture(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'launcher-stderr.log').write_bytes(b'MORPH: RNDIS query requested\n')
            (root/'result.json').write_text(json.dumps(RECORD | {'vm_binding_sha256': 'private-value'}))
            result = progress.summarize(root)
            self.assertEqual(result['stage'], 'query-requested')
            self.assertNotIn('private-value', json.dumps(result))
            self.assertEqual(len(list(root.iterdir())), 2)
            (root/'result.json').write_bytes(b' ' * 65537)
            with self.assertRaisesRegex(ValueError, 'Oversized'):
                progress.summarize(root)

    def test_ncm_interface_does_not_imply_a_lease_or_rndis(self):
        row = RECORD | dict(network_adapter='ncm', ncm_data_observed=True)
        result = progress.evidence(row, b'MORPH: RNDIS set requested\nMORPH: Ethernet gateway-arp out\n')
        self.assertEqual(result['adapter'], 'ncm')
        self.assertEqual(result['requests'], [])
        self.assertEqual(result['stage'], 'data-enabled-no-ack-observed')
        self.assertEqual(result['data_path'], ['gateway-arp-out'])
        self.assertNotIn('rndis_data_observed', result)
        self.assertTrue(result['ncm_data_observed'])
        self.assertFalse(result['dhcp_ack_observed'])
        with self.assertRaises(ValueError):
            progress.evidence(row | dict(rndis_data_observed=True), b'')

    def test_missing_or_inconsistent_observations_fail_closed(self):
        for changes in (dict(network_mode='off'), dict(network_attached=1), dict(rndis_data_observed=None),
                        dict(network_attached=False, dhcp_ack_observed=True)):
            with self.assertRaises(ValueError):
                progress.evidence(RECORD | changes, b'')

    def test_bound_native_session_emits_each_marker_once_and_keeps_final_halt(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            directory = Path(tmp)
            args = SimpleNamespace(capture_dir=directory, vm=directory, iso=None,
                                   optical_ref=None, maximum_seconds=60, native_view=True,
                                   network='isolated', network_identity='a' * 64)
            log = directory/'launcher-stderr.log'
            log.write_bytes(b'MORPH: dual clock bounds accepted attempt=1\n'
                            b'MORPH: dual clock preflight complete\nMORPH: native ramfb window created\n')
            clock = stack.enter_context(patch.object(lab.time, 'monotonic', return_value=100))
            def advance(_):
                clock.return_value += 2
                with log.open('ab') as output:
                    if clock.return_value == 102:
                        output.write(b'MORPH: RNDIS initialize requested\n')
                    if clock.return_value == 106:
                        output.write(b'MORPH: Ethernet resolver-arp out\n')
                    if clock.return_value == 108:
                        output.write(b'MORPH: Ethernet resolver-arp in\n')
                    if clock.return_value == 110:
                        output.write(b'MORPH: Ethernet resolver-arp read\n'
                                     b'MORPH: RNDIS halt requested\nMORPH: native ramfb close requested\n')
            stack.enter_context(patch.object(lab.time, 'sleep', side_effect=advance))
            stack.enter_context(patch.object(lab, 'available_mib', return_value=4096))
            stack.enter_context(patch.object(lab.shutil, 'disk_usage', return_value=SimpleNamespace(free=50<<30)))
            stack.enter_context(patch.object(lab, 'check_inventory'))
            stack.enter_context(patch.object(lab, 'validate_blocks', return_value=1))
            attach = stack.enter_context(patch.object(lab.system_network, 'attach'))
            observations = stack.enter_context(patch.object(lab.system_network, 'observations',
                                                             side_effect=[(True, False), (True, True)]))
            output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            process = MagicMock()
            process.poll.return_value = None
            process.wait.return_value = 0
            replies = [{}, [], {'base-memory': 4096 << 20}, [{'target': 'aarch64'}] * 2,
                       *([{'running': True}] * 5), {}, {}]
            process.stdout = [json.dumps({'QMP': {}})] + [
                json.dumps({'id': i, 'return': value}) for i, value in enumerate(replies, 1)]
            result = lab.run_qmp(args, process, 1)
            attach.assert_called_once()
            self.assertEqual(observations.call_count, 2)
            self.assertEqual(output.getvalue().count('RNDIS request observed: initialize'), 1)
            self.assertEqual(result['reason'], 'operator-stop')
            self.assertEqual(result['network_progress']['requests'], ['initialize', 'halt'])
            self.assertEqual(output.getvalue().count('Ethernet observed: resolver-arp-out'), 1)
            self.assertIn('Ethernet observed: resolver-arp-in', output.getvalue())
            self.assertEqual(result['network_progress']['data_path'],
                             ['resolver-arp-out', 'resolver-arp-in', 'resolver-arp-read'])
            self.assertEqual(result['network_progress']['stage'], 'dhcp-ack-observed')
            self.assertEqual(result['captures'], 0)
