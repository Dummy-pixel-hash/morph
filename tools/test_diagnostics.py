"""Fast, deterministic tests for the diagnostic controller and profile parser."""
import contextlib
import io
import pathlib
import tempfile
import types
import unittest
from unittest.mock import patch

from launcher_smoke import (block_progress, check_memory_inventory, check_storage_inventory, local_path_key,
                            validate_dynamic_probe,
                            origin_environment, check_origin_marker, check_dual_gate, reviewed_frame_matches,
                            winpe_acceptance)
from summarize_whpx_profile import parse, summarize
from summarize_boot_progress import summarize_progress


class ProfileTests(unittest.TestCase):
    record = ("MORPH_WHPX_PROFILE cpu=0 window_us=5000000 calls=10 mmio=8 "
              "canceled=2 reset=0 other=0 run_us=3000000 mmio_run_us=100000 "
              "handle_us=1000000 max_run_us=2000000 max_mmio_run_us=50000 "
              "max_handle_us=1000 mmio_run_hist=1,2,3,2,0 read=0,4,1,0,0 write=0,3,0,0,0")

    extended = (record + ' mmio_handle_us=950 max_mmio_handle_us=600'
                ' mmio_handle_hist=7,1,0,0,0 runtime_valid=1 vp_runtime_100ns=20000000'
                ' hv_runtime_100ns=17000001')

    regional = (extended.replace('read=0,4,1,0,0', 'read=0,1,1,0,0,3')
                .replace('write=0,3,0,0,0', 'write=0,2,0,0,0,1')
                .replace('max_handle_us=1000', 'max_handle_us=12000')
                .replace('mmio_handle_us=950 max_mmio_handle_us=600',
                         'mmio_handle_us=12500 max_mmio_handle_us=12000')
                .replace('mmio_handle_hist=7,1,0,0,0', 'mmio_handle_hist=6,1,0,1,0')
                + ' mmio_region_run_ge_10ms=0,0,0,0,0,2'
                  ' mmio_region_handle_ge_10ms=0,1,0,0,0,0')

    def test_regions_split_sp804_and_keep_long_run_and_handler_counts_separate(self):
        row = parse(self.regional)
        result = summarize([row, row, parse(self.regional.replace('cpu=0', 'cpu=1'))])
        self.assertEqual(result['0']['regions']['sp804'], dict(
            reads=6, writes=2, runs_10ms_or_more=4, handles_10ms_or_more=0))
        self.assertEqual(result['0']['regions']['platform_other'], dict(
            reads=2, writes=4, runs_10ms_or_more=0, handles_10ms_or_more=2))
        self.assertEqual(result['1']['regions']['sp804']['runs_10ms_or_more'], 2)
        self.assertNotIn('platform', result['0']['regions'])
        for legacy in (self.record, self.extended):
            old_regions = summarize([parse(legacy)])['0']['regions']
            self.assertNotIn('sp804', old_regions)
            self.assertEqual(old_regions['platform'], dict(reads=4, writes=3))
        with self.assertRaisesRegex(ValueError, 'with and without regional timing'):
            summarize([row, parse(self.extended)])

    def test_reject_incomplete_or_inconsistent_regional_records(self):
        for invalid in (
            self.regional.rsplit(' ', 1)[0],  # Missing one vector
            self.regional.replace('mmio_region_handle_ge_10ms=', 'mmio_region_run_ge_10ms='),
            self.regional.replace('read=0,1,1,0,0,3', 'read=0,1,1,0,3'),
            self.regional.replace('=0,0,0,0,0,2', '=0,0,0,0,2'),
            self.regional.replace('=0,0,0,0,0,2', '=0,0,0,0,0,-2'),
            self.regional.replace('=0,0,0,0,0,2', '=0,0,0,0,0,1'),  # Run histogram mismatch
            self.regional.replace('=0,0,0,0,0,2', '=0,0,2,0,0,0'),  # More than PCI accesses
            self.regional.replace('=0,1,0,0,0,0', '=0,0,0,0,0,0'),  # Handler histogram mismatch
            self.regional.replace('=0,1,0,0,0,0', '=1,0,0,0,0,0'),  # No GIC accesses
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                parse(invalid)

    def test_windows_keep_run_and_handler_time_separate(self):
        first = parse(self.extended)
        missing = parse(self.extended.replace('runtime_valid=1', 'runtime_valid=0')
                        .replace('20000000', '0').replace('17000001', '0'))
        other = parse(self.extended.replace('cpu=0', 'cpu=1'))
        result = summarize([first, missing, other])
        self.assertEqual(result['0']['mmio_runs_10ms_or_more'], 4)
        self.assertEqual(result['0']['mmio_handles_10ms_or_more'], 0)
        self.assertEqual(result['0']['mmio_handle_us'], 1900)
        self.assertEqual(result['0']['max_mmio_handle_us'], 600)
        self.assertEqual(result['1']['mmio_handle_us'], 950)
        self.assertEqual(result['0']['runtime'], dict(valid_windows=1, missing_windows=1,
                         covered_window_us=5000000, vp_runtime_us=2000000, hv_runtime_us=1700000.1))
        self.assertIsNone(summarize([missing])['0']['runtime']['vp_runtime_us'])
        self.assertNotIn('runtime', summarize([parse(self.record)])['0'])
        with self.assertRaises(ValueError):
            summarize([first, parse(self.record)])

    def test_reject_incomplete_or_inconsistent_extended_records(self):
        for invalid in (self.extended + ' cpu=0', self.extended.rsplit(' ', 1)[0],
                        self.extended.replace('7,1,0,0,0', '7,0,0,0,0'),
                        self.extended.replace('runtime_valid=1', 'runtime_valid=0'),
                        self.extended.replace('runtime_valid=1', 'runtime_valid=2'),
                        self.extended.replace('max_mmio_handle_us=600', 'max_mmio_handle_us=951'),
                        self.extended.replace('mmio_handle_us=950', 'mmio_handle_us=1000001')):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                parse(invalid)

    def test_consistent_and_invalid_records(self):
        row = parse(self.record)
        self.assertEqual(summarize([row, row])["0"]["mmio_runs_10ms_or_more"], 4)
        self.assertEqual(summarize([row])["0"]["mmio_per_second"], 1.6)
        with self.assertRaises(ValueError):
            parse(self.record.replace("calls=10", "calls=11"))
        with self.assertRaises(ValueError):
            parse(self.record.replace("read=0,4,1,0,0", "read=0,4,0,0,0"))
        self.assertIsNone(parse("ordinary stderr"))


class PathTests(unittest.TestCase):
    def test_qemu_verbatim_drive_path(self):
        self.assertEqual(local_path_key(r'\\?\C:\Users\Example\code.fd'),
                         local_path_key(r'c:\users\example\code.fd'))
        self.assertNotEqual(local_path_key(r'\\?\C:\Users\Example\code.fd'),
                            local_path_key(r'C:\Users\Example\vars.fd'))


class ProgressTests(unittest.TestCase):
    def test_only_aggregate_known_device_counters(self):
        self.assertEqual(block_progress([
            {"device": "install", "stats": {"rd_bytes": 4096, "wr_bytes": 0,
                "rd_operations": 1, "unrelated": "not captured"}},
            {"device": "floppy0", "stats": {"rd_bytes": 1024}},
            {"device": "private-disk", "stats": {"rd_bytes": 512, "wr_bytes": 0}},
        ]), {"install": {"rd_bytes": 4096, "wr_bytes": 0, "rd_operations": 1},
             "private-disk": {"rd_bytes": 512, "wr_bytes": 0}})


class BootProgressTests(unittest.TestCase):
    def test_progress_summary_and_invalid_counters(self):
        def sample(t, count, digest):
            return {'elapsed_s': t, 'phase': 'setup', 'frame': str(t), 'sha256': digest,
                    'host_available_mib': 4096 - t,
                    'blocks': {'install': {'rd_bytes': count, 'wr_bytes': 0}}}
        rows = [sample(1, 0, 'a'), sample(15, 4096, 'a'), sample(30, 4096, 'b')]
        result = summarize_progress(rows)
        self.assertEqual(result['devices']['install']['last_observed_activity_s'], 15)
        self.assertEqual(result['minimum_sampled_host_ram_mib'], 4066)
        self.assertEqual(len(result['frame_transitions']), 2)
        with self.assertRaises(ValueError):
            summarize_progress(rows + [sample(45, 0, 'b')])
        with self.assertRaises(ValueError):
            summarize_progress(list(reversed(rows)))


class InventoryTests(unittest.TestCase):
    def test_storage_only_dynamic_probe_is_separate(self):
        from enroll_lab_keys import CODE, ENROLLED
        options = dict(dual_gate=True, memory_mib=1536, verify_lock=True, trace_io=True,
                       nvme_proof='create', diskpart=False, vm=pathlib.Path('nvme-lab-dyn-01'),
                       experimental_hashes=['a' * 64, CODE], experimental_vars_template=['a', ENROLLED])
        validate_dynamic_probe(types.SimpleNamespace(**options))
        for change in [dict(vm=pathlib.Path('nvme-lab-tpm-dyn-01')), dict(nvme_proof='retry'),
                       dict(verify_lock=False), dict(experimental_vars_template=None), dict(trace_io=False)]:
            with self.assertRaises(ValueError):
                validate_dynamic_probe(types.SimpleNamespace(**(options | change)))

    def test_fixed_guest_ram(self):
        ram = {'base-memory': 4 * 1024**3}
        check_memory_inventory(ram, 4096)
        check_memory_inventory({**ram, 'plugged-memory': 0}, 4096)
        for bad in ({}, {'base-memory': 3 * 1024**3}, {**ram, 'plugged-memory': 1024**2}):
            with self.assertRaises(RuntimeError):
                check_memory_inventory(bad, 4096)

    def test_sparse_exception_is_specific_to_a_capped_private_disk(self):
        import json
        from nvme_fixture import DYNAMIC_SIZE
        path = r'C:\lab\disk.raw'
        graph = {'driver': 'raw', 'size': str(DYNAMIC_SIZE), 'offset': '0',
                 'file': {'driver': 'file', 'filename': path}}
        disk = {'drv': 'raw', 'ro': False, 'backing_file_depth': 0,
                'image': {'actual-size': 65536, 'virtual-size': DYNAMIC_SIZE}}
        blocks = [{'device': 'install', 'inserted': {'drv': 'raw', 'ro': True, 'backing_file_depth': 0}},
                  {'device': 'private-disk', 'inserted': disk}]
        def configure(spec):
            disk['file'] = disk['image']['filename'] = 'json:' + json.dumps(spec)
        configure(graph)
        check_storage_inventory(blocks, True, False, path)
        with self.assertRaises(RuntimeError):
            check_storage_inventory(blocks, True, False)
        for wrong in [dict(offset='1'), dict(size='512'), dict(driver='qcow2'), dict(backing='other'),
                      dict(file={'driver': 'host_device', 'filename': path}),
                      dict(file={'driver': 'file', 'filename': path + '.other'})]:
            configure(graph | wrong)
            with self.assertRaises(RuntimeError):
                check_storage_inventory(blocks, True, False, path)
        configure(graph)
        for size in [-1, DYNAMIC_SIZE + 1, None]:
            disk['image']['actual-size'] = size
            with self.assertRaises(RuntimeError):
                check_storage_inventory(blocks, True, False, path)

    def test_reject_unexpected_media_and_backing_files(self):
        def block(name, read_only):
            return {"device": name, "inserted": {"ro": read_only, "drv": "raw",
                "backing_file_depth": 0, "image": {"actual-size": 4096, "virtual-size": 4096}}}
        devices = [block("install", True), block("private-disk", False),
                   block("pflash0", True), block("pflash1", False)]
        self.assertEqual(len(check_storage_inventory(devices, True, True)), 4)
        with self.assertRaises(RuntimeError):
            check_storage_inventory(devices + [block("unexpected", False)], True, True)
        with self.assertRaises(RuntimeError):
            check_storage_inventory(devices[:-1], True, True)
        devices[1]["inserted"]["backing_file_depth"] = 1
        with self.assertRaises(RuntimeError):
            check_storage_inventory(devices, True, True)


class ReviewTests(unittest.TestCase):
    def test_exact_phase_and_digest_only(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            digest = "a" * 64
            self.assertFalse(reviewed_frame_matches(root, "prompt", digest))
            path = root / "approved-frames.json"
            path.write_text(json.dumps({"prompt": [digest]}))
            self.assertTrue(reviewed_frame_matches(root, "prompt", digest))
            self.assertFalse(reviewed_frame_matches(root, "version", digest))
            self.assertFalse(reviewed_frame_matches(root, "prompt", "b" * 64))
            path.write_text(json.dumps({"command": ["format"]}))
            with self.assertRaises(ValueError):
                reviewed_frame_matches(root, "prompt", digest)


class OriginTests(unittest.TestCase):
    def test_isolate_environment_and_require_cold_boot_profile(self):
        key = 'MORPH_EXPERIMENTAL_HOST_ORIGIN'
        parent = {key: '1', 'PATH': 'unchanged'}
        args = types.SimpleNamespace(host_origin=None, cpus=1, tcg=False, terminate_launcher=False,
                                     boot_seconds=240, experimental_hashes=['a', 'b'])
        for mode in (None, 'off', 'on'):
            args.host_origin = mode
            env = origin_environment(args, parent)
            self.assertEqual(env.get(key), '1' if mode == 'on' else None)
            self.assertEqual(env['PATH'], 'unchanged')
            self.assertEqual(parent[key], '1')
        for key, value in [('cpus', 2), ('tcg', True), ('boot_seconds', None),
                           ('experimental_hashes', None), ('terminate_launcher', True)]:
            with patch.object(args, key, value), self.assertRaises(ValueError):
                origin_environment(args, parent)

    def test_two_vp_profile_cannot_be_inherited_or_mixed(self):
        key = 'MORPH_EXPERIMENTAL_DUAL_GATE'
        single = 'MORPH_EXPERIMENTAL_HOST_ORIGIN'
        parent = {key.lower(): '1', single: '1', 'PATH': 'unchanged'}
        args = types.SimpleNamespace(host_origin=None, cpus=2, tcg=False, terminate_launcher=False,
                                     boot_seconds=240, experimental_hashes=['a', 'b'], diskpart=False,
                                     firmware_seconds=None, dual_gate=False)
        self.assertEqual(origin_environment(args, parent), {'PATH': 'unchanged'})
        args.dual_gate = True
        self.assertEqual(origin_environment(args, parent), {'PATH': 'unchanged', key: '1'})
        for name, value in [('host_origin', 'on'), ('cpus', 1), ('cpus', 3), ('tcg', True),
                            ('experimental_hashes', None), ('boot_seconds', None), ('diskpart', True),
                            ('terminate_launcher', True), ('firmware_seconds', 10)]:
            with patch.object(args, name, value), self.assertRaises(ValueError):
                origin_environment(args, parent)

    def test_dual_gate_requires_one_bounded_success_in_order(self):
        attempt = b'MORPH: dual clock bounds accepted attempt=64\r\n'
        done = b'MORPH: dual clock preflight complete\r\n'
        ok = attempt + done
        self.assertEqual(check_dual_gate(ok), 64)
        for bad in (b'', done, attempt, done + attempt, ok * 2, ok.replace(b'64', b'65'),
                    ok.replace(b'64', b'0'), ok + b'MORPH: dual clock preflight rejected\n',
                    ok + b'qemu: WHPX: Failed to set register 00063000, hr=c0350015\n',
                    ok + b'MORPH: VP1 redistributor mismatch',
                    b'WHPX experimental host-origin initialized\n' + ok):
            with self.assertRaises(RuntimeError):
                check_dual_gate(bad)

    def test_require_marker_exactly_once_only_when_enabled(self):
        marker = b'WHPX experimental host-origin initialized\r\n'
        check_origin_marker('on', b'other status\n' + marker)
        check_origin_marker('off', b'other status\n')
        for mode, log in [('on', b''), ('on', marker * 2), ('off', marker),
                          ('on', b'not ' + marker)]:
            with self.assertRaises(RuntimeError):
                check_origin_marker(mode, log)

class WinpeTests(unittest.TestCase):
    def test_bounded_reference_gated_commands(self):
        self.run_commands(False)

    def test_count_only_after_version_and_requires_visual_review(self):
        self.run_commands(True)

    def test_nvme_proof_commands_only_after_version(self):
        for mode in ('create', 'retry', 'read'):
            with self.subTest(mode=mode):
                self.run_commands(True, mode)

    def test_security_queries_after_version_require_review(self):
        for query in ('secureboot', 'tpm', 'tpm-acpi', 'tpm-driver'):
            with self.subTest(query=query):
                self.run_commands(True, security=query)

    def test_memory_map_only_after_version_requires_review(self):
        self.run_commands(True, memory_map=True)

    def test_system_inventory_only_lists_disks_after_version(self):
        self.run_commands(True, disk_inventory=True)

    def run_commands(self, dual, proof=None, security=None, memory_map=False, disk_inventory=False):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            vm = root / "vm"
            vm.mkdir()
            captures = root / "captures"
            captures.mkdir()
            references = {}
            for name in ("setup", "prompt", "version"):
                p = root / f"{name}.ppm"
                p.write_bytes(name.encode())
                references[name] = [p]
            (vm / "serial.log").write_bytes(b"BdsDxe: starting Boot")
            args = types.SimpleNamespace(vm=vm, capture_dir=captures, boot_seconds=100,
                setup_reference=references["setup"], prompt_reference=references["prompt"],
                version_reference=references["version"], diskpart=not dual, dual_gate=dual,
                allow_reviewed_frames=True, nvme_proof=proof, boot_security=security, memory_map=memory_map,
                disk_inventory=disk_inventory)
            import hashlib, json
            approved = hashlib.sha256(b'diskpart').hexdigest()
            (captures / 'approved-frames.json').write_text(json.dumps({'diskpart-start': [approved]}))
            clock = [0.0]
            screen = ["unknown"]
            typed = []
            commands = []

            def execute(name, params=None):
                if name == 'query-blockstats':
                    return [{'device': 'private-disk', 'stats': {'failed_wr_operations': 0,
                            'failed_rd_operations': 0, 'wr_bytes': 512 if proof in ('create', 'retry') else 0}}]
                if name == "screendump":
                    pathlib.Path(params["filename"]).write_bytes(screen[0].encode())
                elif name == "send-key":
                    keys = [k["data"] for k in params["keys"]]
                    if keys == ["shift", "f10"]:
                        self.assertEqual(screen[0], "setup")
                        screen[0] = "prompt"
                    elif keys == ["ret"]:
                        if not typed:
                            self.assertEqual(screen[0], "unknown")
                            screen[0] = "setup"
                        else:
                            command = "".join(typed)
                            typed.clear()
                            commands.append(command)
                            if disk_inventory and command != 'ver':
                                self.assertEqual(screen[0], 'version')
                                screen[0] = 'disk-output'
                                return
                            if memory_map and command != 'ver':
                                self.assertEqual(screen[0], 'version')
                                screen[0] = 'memory-output'
                                return
                            if security and command != 'ver':
                                self.assertEqual(screen[0], 'version')
                                screen[0] = 'security-output'
                                return
                            if proof and command != 'ver':
                                self.assertEqual(screen[0], 'version' if len(commands) == 2 else 'copy')
                                screen[0] = 'copy' if proof in ('create', 'retry') and len(commands) == 2 else 'nvme-result'
                                return
                            if command == 'set number':
                                self.assertEqual(screen[0], 'version')
                            screen[0] = {"ver": "version", "diskpart": "diskpart", 'set number': 'count',
                                         "list disk": "diskpart-result"}[command]
                    elif keys == ['shift', 'backslash']:
                        typed.append('|')
                    elif keys == ['shift', 'apostrophe']:
                        typed.append('"')
                    elif keys == ['shift', 'semicolon']:
                        typed.append(':')
                    else:
                        typed.append({'spc': ' ', 'dot': '.', 'backslash': '\\', 'slash': '/', 'minus': '-'}.get(keys[0], keys[0]))

            with patch("launcher_smoke.time.monotonic", side_effect=lambda: clock[0]), \
                 patch("launcher_smoke.time.sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)), \
                 contextlib.redirect_stdout(io.StringIO()):
                result = winpe_acceptance(args, execute, 0)
            if disk_inventory:
                self.assertEqual(commands, ['ver', 'echo list disk | diskpart'])
                self.assertFalse(result['guest_output_verified'])
                self.assertEqual(pathlib.Path(result['inventory_frame']).read_bytes(), b'disk-output')
                return
            if memory_map:
                self.assertEqual(commands, ['ver', r'reg query "hklm\hardware\resourcemap\system resources\physical memory" /v .translated'])
                self.assertFalse(result['guest_output_verified'])
                self.assertEqual(pathlib.Path(result['memory_frame']).read_bytes(), b'memory-output')
                return
            if security:
                expected = {
                    'secureboot': r'reg query hklm\system\currentcontrolset\control\secureboot\state /v uefisecurebootenabled',
                    'tpm': 'tpmtool getdeviceinformation',
                    'tpm-acpi': r'reg query hklm\system\currentcontrolset\enum\acpi\msft0101',
                    'tpm-driver': r'pnputil /enum-devices /instanceid "acpi\msft0101\1"',
                }[security]
                self.assertEqual(commands, ['ver', expected])
                self.assertFalse(result['guest_output_verified'])
                self.assertEqual(result['security_query'], security)
                self.assertEqual(pathlib.Path(result['security_frame']).read_bytes(), b'security-output')
                return
            if proof:
                expected = (r'if exist c:\morph.id copy c:\morph.id c:\proof.txt' if proof in ('create', 'retry')
                            else r'type c:\proof.txt')
                flush = [r'if exist c:\proof.txt fsutil volume dismount c:'] if proof in ('create', 'retry') else []
                self.assertEqual(commands, ['ver', expected, *flush])
                self.assertFalse(result['guest_output_verified'])
                self.assertEqual(pathlib.Path(result['proof_frame']).read_bytes(), b'nvme-result')
                return
            if dual:
                self.assertEqual(commands, ['ver', 'set number'])
                self.assertFalse(result['processor_count_verified'])
                self.assertEqual(pathlib.Path(result['processor_frame']).read_bytes(), b'count')
                return
            self.assertEqual(commands, ["ver", "diskpart", "list disk"])
            self.assertTrue(result["version_reference_matched"])
            self.assertLess(result['matched_s']['setup'], result['matched_s']['prompt'])
            self.assertLess(result['matched_s']['prompt'], result['matched_s']['version'])
            self.assertLess(result['matched_s']['version'], result['matched_s']['diskpart-start'])
            self.assertFalse(result["diskpart_driver_verified"])
            self.assertEqual(pathlib.Path(result["diskpart_frame"]).read_bytes(), b"diskpart-result")


if __name__ == "__main__":
    unittest.main()
