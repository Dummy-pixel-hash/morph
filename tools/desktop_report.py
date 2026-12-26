"""Print a shareable subset of one completed MORPH desktop lab capture.

This is an offline report, not an attestation or a login / internet detector.
Only fixed labels, booleans and bounded counts may leave the capture directory.
"""
import argparse
import json
from pathlib import Path

from launcher_smoke import check_dual_gate
from network_progress import evidence
from system_graphics import FIRST_PRESENT, parse_report


def count(record, key, maximum=2**63 - 1):
    value = record.get(key)
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError(f'Invalid counter: {key}')
    return value


def report(result, stderr):
    if (not isinstance(result, dict) or result.get('iso_attached') is not False
            or result.get('storage_guard_verified') is not True
            or result.get('gate_verified') is not True or result.get('reason') != 'operator-stop'
            or count(result, 'exit') != 0 or result.get('native_view') is not True
            or result.get('presentation') != 'd3d11' or result.get('display_ready_observed') is not True
            or result.get('native_input_armed') is not True or result.get('graphics_report') != 'saved'):
        raise ValueError('Expected a completed disk-only D3D11 session with an operator stop')
    gate = check_dual_gate(stderr)
    if gate != count(result, 'gate_attempt', 64) or FIRST_PRESENT not in stderr.splitlines():
        raise ValueError('Inconsistent clock or presentation evidence')
    graphics = parse_report(stderr)
    if not graphics or not graphics['counters']['frames_presented']:
        raise ValueError('Missing host frame submissions')
    initial = count(result, 'initial_allocated', 64 << 30)
    final = count(result, 'final_allocated', 64 << 30)
    if not initial or not final:
        raise ValueError('Expected a populated system disk')
    net = evidence(result, stderr)
    if net['mode'] != 'nat' or net['adapter'] != 'ncm' or not result['network_attached']:
        raise ValueError('Expected CDC-NCM with user-mode NAT')
    tpm = result.get('tpm_relay')
    if (not isinstance(tpm, dict) or tpm.get('restored') is not True or count(tpm, 'startup') != 1
            or not count(tpm, 'pcr_extend')):
        raise ValueError('Missing restored TPM activity')

    # Construct a new record. Never copy a path, guest identifier, receipt,
    # raw event, command, image, network address or free-form log message.
    return {
        'schema': 'morph-desktop-observations-v1',
        'boot': {'iso_attached': False, 'dual_clock_attempt': gate, 'tpm_restored': True,
                 'pcr_extensions': count(tpm, 'pcr_extend'), 'stop': 'operator-stop'},
        'storage': {'guard_verified': True, 'allocated_bytes_at_start': initial,
                    'allocated_bytes_at_exit': final,
                    'pauses': count(result, 'storage_pauses')},
        'host_memory': {'minimum_available_mib': count(result, 'minimum_available_mib'),
                        'pauses': count(result, 'ram_pauses')},
        'host_display': {'backend': 'd3d11', 'input_armed': True,
                         **{key: graphics['counters'][key] for key in
                            ('frames_presented', 'frames_dropped', 'frames_coalesced', 'device_losses')}},
        'network': {'mode': 'nat', 'adapter': 'ncm', 'data_interface_active': net['ncm_data_observed'],
                    'dhcp_ack_observed': net['dhcp_ack_observed'], 'markers': net['data_path']},
    }


def read_bounded(path, limit):
    with path.open('rb') as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError('Capture exceeds report size limit')
    return data


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('capture', type=Path, help='One private, finalized capture directory')
    folder = parser.parse_args().capture
    try:
        result = json.loads(read_bounded(folder / 'result.json', 65536))
        stderr = read_bounded(folder / 'launcher-stderr.log', 4 << 20)
        print(json.dumps(report(result, stderr), indent=2))
    except (OSError, ValueError, RuntimeError, RecursionError) as error:
        # The underlying diagnostics may contain operator-specific paths.
        parser.exit(1, f'Cannot produce a report from this capture ({type(error).__name__}).\n')
