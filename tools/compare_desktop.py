"""Compare two finalized local MORPH desktop captures without reading their logs."""
import json
import math
import re
import sys
from pathlib import Path

from desktop_report import read_bounded
from lab_prerequisites import Blocked, local
from network_progress import DATA_MARKERS, ncm_profile
from system_graphics import BOUNDS, TIMINGS, parse_report
from system_profile import DISK_FIELDS, summarize

U64 = 1 << 64
DNS_BOUNDS = [10, 50, 250, 1000, None]
USB_MARKERS = frozenset(DATA_MARKERS.values())


def uint(value, limit=U64):
    return type(value) is int and 0 <= value < limit


def number(value, limit):
    return type(value) in (int, float) and 0 <= value <= limit and math.isfinite(value)


def require(ok):
    if not ok:
        raise ValueError('Invalid capture data')


def unique(pairs):
    row = dict(pairs)
    require(len(row) == len(pairs))
    return row


def reject_constant(_):
    raise ValueError('Invalid JSON number')


def finite_float(text):
    value = float(text)
    require(math.isfinite(value))
    return value


def load(folder, name, limit):
    try:
        path = local(folder / (name + '.json'))
    except Blocked:
        raise ValueError('Unsupported capture path') from None
    row = json.loads(read_bounded(path, limit), object_pairs_hook=unique,
                     parse_float=finite_float, parse_constant=reject_constant)
    require(isinstance(row, dict))
    return row


def configuration(row):
    display, mode, adapter = (row[k] for k in ('presentation', 'network_mode', 'network_adapter'))
    require(display in ('screenshot', 'gdi', 'd3d11') and mode in ('off', 'isolated', 'nat')
            and (adapter is None if mode == 'off' else adapter in ('rndis', 'ncm')))
    flags = [row[k] for k in ('iso_attached', 'native_view', 'native_input_armed', 'graphics_stats_requested')]
    iso, native, armed, stats = flags
    require(all(type(v) is bool for v in flags) and native == (display != 'screenshot')
            and (not (armed or stats) or native))
    # Earlier native captures predate both clipboard flags. Retain their network
    # evidence without assuming the same configuration as an explicit opt-out.
    clipboard = None
    if 'clipboard_device_attached' in row or 'clipboard_tools_attached' in row:
        device, helper = row['clipboard_device_attached'], row['clipboard_tools_attached']
        require(type(device) is bool and type(helper) is bool and (not helper or device)
                and (not device or armed))
        clipboard = (device, helper)
    pins = tuple(row[k] for k in ('launcher_sha256', 'vm_binding_sha256', 'handoff_sha256', 'engine_receipt'))
    require(all((v is None and (i == 3 or iso and i == 2)) or
                (type(v) is str and re.fullmatch(r'[a-fA-F0-9]{64}', v)) for i, v in enumerate(pins)))
    require(uint(row.get('restart_index'), 4) and uint(row.get('clock_retry'), 3))
    return {'display': (display, armed, stats), 'network': (mode, adapter), 'clipboard': clipboard,
            'boot-slot': (iso, row['restart_index'], row['clock_retry']),
            'pinned-inputs': tuple(v.lower() if v is not None else None for v in pins)}


def cpu_and_memory(profile, memory, issues):
    summary = profile.get('summary')
    if 'sampling_error' not in profile or profile['sampling_error'] is not None:
        issues.append('sampling-failed')
        return None
    if summary is None:
        issues.append('samples-missing')
        return None
    require(isinstance(summary, dict))
    count = summary.get('samples')
    samples = profile.get('samples')
    require(uint(count, 1441) and count > 0 and isinstance(samples, list) and len(samples) == count)
    fields = ('elapsed_ns', 'cpu_sample_ns', 'qemu_cpu_ns', 'controller_cpu_ns',
              'host_available_mib', 'working_set', 'private', *DISK_FIELDS)
    require(all(isinstance(s, dict) and all(uint(s.get(k)) for k in fields) for s in samples))
    require(summarize(samples) == summary)
    memory_fields = {'sampled_host_available_mib': 'min_host_available_mib',
                     'qemu_working_set_mib': 'max_sampled_working_set_mib',
                     'qemu_private_commit_mib': 'max_sampled_private_mib'}
    measures = {label: summary.get(key) for label, key in memory_fields.items()}
    require(all(number(v, 2**44) for v in measures.values()))
    if memory['session_host_available_mib'] is not None:
        require(measures['sampled_host_available_mib'] >= memory['session_host_available_mib'])
    memory.update(measures)
    if count == 1:
        issues.append('cpu-needs-two-samples')
        return None
    window, controller, qemu = (summary.get(k) for k in ('sample_window_s', 'controller_cpu_cores', 'qemu_cpu_cores'))
    require(number(window, 7200) and window > 0 and number(controller, 65536) and number(qemu, 65536))
    return {'samples': count, 'window_seconds': window, 'controller_cores': controller, 'qemu_cores': qemu}


def screenshot_timings(profile):
    result = {}
    for key in ('screendump', 'frame_preparation', 'input_dispatch'):
        row = profile.get(key)
        require(isinstance(row, dict) and uint(row.get('count')))
        count = row['count']
        if not count:
            require('p50_ms' not in row and 'p95_ms' not in row)
            result[key] = None
        else:
            p50, p95 = row.get('p50_ms'), row.get('p95_ms')
            require(number(p50, 7_200_000) and number(p95, 7_200_000) and p50 <= p95)
            result[key] = {'observations': count, 'p50_ms': p50, 'p95_ms': p95}
    return result


def display_timings(row):
    # The existing parser accepts one compact graphics record in the launcher format.
    compact = {'morph_graphics': row.get('morph_graphics'), **row}
    graphics = parse_report(json.dumps(compact, separators=(',', ':')).encode('ascii'))
    require(graphics is not None)
    return {'upper_bounds_us': BOUNDS + [None],
            'host_buckets': {key: graphics['hist'][key] if any(graphics['hist'][key]) else None
                             for key in sorted(TIMINGS)}}


def dns_usb(row):
    # Reuse the producer's conservation checks on a line built only from bounded integers.
    bounds = row.get('upper_bounds_ms') if isinstance(row, dict) else None
    require(bounds == DNS_BOUNDS and all(uint(v) for v in bounds[:-1]) and row.get('status') == 'observed')
    dns, usb = row['dns'], row['usb_in']
    dns_numbers = [dns[key] for key in ('queries', 'repeated_keys', 'retired', 'unmatched_replies',
                                        'with_answers', 'no_answers', 'error_rcode', 'truncated',
                                        'pending_at_exit', 'matched_replies')]
    blocks = [usb[key] for key in ('completed_blocks', 'multi_frame_blocks', 'frames')]
    resolver, delivery = dns['query_to_adapter'], dns['adapter_to_usb']
    require(all(isinstance(bins, list) and len(bins) == 5 for bins in (resolver, delivery))
            and all(uint(v, 2**32) for v in dns_numbers + blocks + resolver + delivery))
    line = ('MORPH: NCM profile v1 queries={} repeats={} retired={} unmatched={} answers={} empty={} errors={} '
            'truncated={} resolver_ms={} usb_ms={} blocks={} batched={} datagrams={}').format(
                *dns_numbers[:8], ','.join(map(str, resolver)), ','.join(map(str, delivery)), *blocks)
    parsed = ncm_profile(line.encode('ascii'))
    require(parsed['status'] == 'observed' and
            [parsed['dns'][k] for k in ('pending_at_exit', 'matched_replies')] == dns_numbers[8:])
    return {'upper_bounds_ms': DNS_BOUNDS, 'dns_queries': dns_numbers[0], 'dns_repeats': dns_numbers[1],
            'dns_matched_replies': dns_numbers[-1], 'dns_with_answers': dns_numbers[4],
            'dns_retired': dns_numbers[2], 'dns_pending_at_exit': dns_numbers[-2],
            'query_to_adapter_buckets': resolver if any(resolver) else None,
            'adapter_to_usb_buckets': delivery if any(delivery) else None,
            'usb_completed_blocks': blocks[0], 'usb_multi_frame_blocks': blocks[1], 'usb_ethernet_frames': blocks[2]}


def network(row, config, issues):
    mode, adapter = config
    attached, rndis, ncm, ack = (row.get(k) for k in ('network_attached', 'rndis_data_observed',
                                                      'ncm_data_observed', 'dhcp_ack_observed'))
    require(all(type(v) is bool for v in (attached, rndis, ncm, ack)) and
            (mode != 'off' or not attached) and (not rndis or adapter == 'rndis') and
            (not ncm or adapter == 'ncm') and (attached or not (rndis or ncm or ack)))
    if mode == 'off':
        return {'enabled': False}
    result = {'enabled': True, 'usb_attached': attached, 'usb_data_observed': rndis or ncm,
              'dhcp_ack_observed': ack, 'dns_markers': None, 'usb_control_failures': None, 'dns_usb': None}
    if not attached:
        issues.append('usb-attachment-unconfirmed')
    embedded = row.get('network_progress')
    if not (isinstance(embedded, dict) and embedded.get('mode') == mode and embedded.get('adapter') == adapter
            and embedded.get(adapter + '_data_observed') is (rndis or ncm)
            and embedded.get('dhcp_ack_observed') is ack):
        issues.append('network-details-unavailable')
        return result
    markers, failures = embedded.get('data_path'), embedded.get('failed_usb_controls')
    if isinstance(markers, list) and all(type(x) is str and x in USB_MARKERS for x in markers):
        result['dns_markers'] = {k: 'dns-' + k in markers for k in ('out', 'in', 'read')}
    if isinstance(failures, dict):
        controls = {k: failures.get(k) for k in ('serial', 'endpoint_clear', 'device_qualifier', 'other')}
        if all(uint(x) for x in controls.values()):
            result['usb_control_failures'] = controls
    if result['dns_markers'] is None or result['usb_control_failures'] is None:
        issues.append('network-details-unavailable')
    if attached and mode == 'nat' and adapter == 'ncm':
        if 'ncm_profile' not in embedded:
            issues.append('dns-usb-profile-missing')
        else:
            try:
                result['dns_usb'] = dns_usb(embedded['ncm_profile'])
            except (KeyError, TypeError, ValueError):
                issues.append('dns-usb-profile-invalid')
    return result


def capture(folder):
    issues, blockers = [], []
    output = dict(issues=issues, cpu=None, memory=None, display=None, network=None, storage=None)
    try:
        row = load(folder, 'result', 64 << 10)
    except FileNotFoundError:
        return output, None, ['result-missing']
    except (OSError, ValueError, RecursionError):
        return output, None, ['result-invalid']
    try:
        config = configuration(row)
        if config['clipboard'] is None:
            blockers.append('clipboard-configuration-unverified')
    except (KeyError, ValueError):
        config = None
        blockers.append('configuration-unverified')
    reason, exit_code = row.get('reason'), row.get('exit')
    if reason == 'operator-stop':
        stop = 'operator'
    elif reason == 'guest-exited' and row.get('guest_shutdown') is True:
        stop = 'guest-shutdown'
    else:
        stop = None
    if not (type(exit_code) is int and exit_code == 0 and stop):
        blockers.append('session-not-completed')
        if reason == 'resource-guard':
            detail = row.get('stop_detail')
            blockers.append('storage-guard-stop' if detail == 'host-storage' else
                            'memory-guard-stop' if detail == 'host-ram' else 'resource-guard-stop')
        elif reason == 'storage-write-blocked':
            blockers.append('storage-write-blocked')
    elif config is not None:
        config['stop-method'] = stop
    if (row.get('iso_attached') is not False or row.get('gate_verified') is not True
            or row.get('storage_guard_verified') is not True
            or (row.get('native_view') is True and row.get('display_ready_observed') is not True)):
        blockers.append('desktop-not-verified')
    pauses = [row.get(k) for k in ('ram_pauses', 'storage_pauses')]
    if not all(uint(n) for n in pauses):
        blockers.append('pause-history-unverified')
    if any(uint(n) and n for n in pauses) or reason in ('memory-pause-timeout', 'storage-pause-timeout'):
        blockers.append('resource-paused')
    minimum = row.get('minimum_available_mib')
    if not uint(minimum, 2**44):
        minimum = None
        issues.append('host-memory-missing-or-invalid')
    memory = {'session_host_available_mib': minimum}
    free = row.get('minimum_free_bytes')
    initial, final = row.get('initial_allocated'), row.get('final_allocated')
    if uint(free) and uint(initial, (64 << 30) + 1) and uint(final, (64 << 30) + 1):
        output['storage'] = {'min_host_free_mib': free >> 20,
                             'guest_allocation_change_bytes': final - initial}
    else:
        issues.append('storage-summary-missing-or-invalid')

    try:
        profile = load(folder, 'performance', 1 << 20)
        require(uint(profile.get('version')) and profile['version'] == 1)
    except FileNotFoundError:
        issues.append('performance-missing')
    except (OSError, ValueError, RecursionError):
        issues.append('performance-invalid')
    else:
        try:
            output['cpu'] = cpu_and_memory(profile, memory, issues)
        except ValueError:
            issues.append('sample-summary-invalid')
        if row.get('presentation') == 'screenshot':
            try:
                output['display'] = screenshot_timings(profile)
            except ValueError:
                issues.append('screenshot-timings-invalid')
            else:
                if any(output['display'][k] is None for k in ('screendump', 'frame_preparation')):
                    issues.append('screenshot-timings-incomplete')
    if any(v is not None for v in memory.values()):
        output['memory'] = memory

    if row.get('native_view') is True:
        if row.get('graphics_stats_requested') is not True or row.get('graphics_report') != 'saved':
            issues.append('graphics-not-recorded')
        else:
            try:
                output['display'] = display_timings(load(folder, 'graphics', 8 << 10))
            except FileNotFoundError:
                issues.append('graphics-missing')
            except (OSError, ValueError, RecursionError):
                issues.append('graphics-invalid')
            else:
                buckets = output['display']['host_buckets']
                if any(buckets[k] is None for k in ('prepare_us', 'present_submit_us', 'present_interval_us')):
                    issues.append('presentation-timings-incomplete')
    if config is not None:
        try:
            output['network'] = network(row, config['network'], issues)
        except ValueError:
            issues.append('network-evidence-invalid')
    return output, config, blockers


def compare(reference, candidate):
    left, lconfig, lblock = capture(reference)
    right, rconfig, rblock = capture(candidate)
    differences, pair_issues = [], []
    if lconfig and rconfig:
        differences = [k for k in lconfig if k in rconfig and lconfig[k] != rconfig[k]]
        try:
            if reference.samefile(candidate):
                pair_issues.append('same-capture-directory')
        except OSError:
            pair_issues.append('capture-directory-unverified')
    if left['cpu'] is not None and right['cpu'] is not None:
        short, long = sorted(side['cpu']['window_seconds'] for side in (left, right))
        if short < 0.9 * long:
            pair_issues.append('cpu-windows-differ')
    status = ('blocked' if differences or lblock or rblock or pair_issues else
              'partial' if left['issues'] or right['issues'] else 'review')
    return {'schema': 'morph-desktop-comparison-v1', 'status': status,
            'configuration_differences': differences, 'pair_issues': pair_issues,
            'reference': dict(left, blockers=lblock), 'candidate': dict(right, blockers=rblock)}


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    usage = 'Usage: compare_desktop.py REFERENCE_CAPTURE CANDIDATE_CAPTURE'
    if args in (['-h'], ['--help']):
        print(usage)
        return 0
    if len(args) != 2:
        print(usage, file=sys.stderr)
        return 2
    report = compare(Path(args[0]), Path(args[1]))
    print(json.dumps(report, indent=2, allow_nan=False))
    return int(report['status'] == 'blocked')


if __name__ == '__main__':
    sys.exit(main())
