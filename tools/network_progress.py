"""Privacy-limited USB Ethernet evidence for a single MORPH disk boot.

Only consumes existing controller observations and fixed stderr markers. No
network probes, QMP commands, guest screens, or raw log lines in the report.
"""
import argparse
import json
from pathlib import Path
import re


REQUESTS = {f'MORPH: RNDIS {name} requested'.encode('ascii'): name
            for name in ('initialize', 'query', 'set', 'halt')}
DATA_MARKERS = {f'MORPH: Ethernet {kind} {direction}'.encode('ascii'): f'{kind}-{direction}'
                for kind in ('gateway-arp', 'resolver-arp', 'dns', 'tcp')
                for direction in ('out', 'in', 'read')}
DATA_MARKERS.update({f'MORPH: post-DHCP {service} {direction} {status}'.encode('ascii'):
                     f'post-dhcp-{service}-{direction}-{status}'
                     for service in ('gateway', 'resolver') for direction in ('out', 'in', 'read')
                     for status in ('matched', 'unmatched')})
DATA_MARKERS.update({b'MORPH: Winsock multi-batch poll': 'winsock-multi-batch',
                     b'MORPH: Ethernet framing padding': 'framing-padding',
                     b'MORPH: Ethernet framing discard': 'framing-discard'})
OID_RESULT = re.compile(rb'MORPH: RNDIS (query|set) (filter|multicast|lookahead|config|frame-size|other) '
                        rb'(accepted|rejected)')
CONTROL = re.compile(rb'usbnet: failed control transaction: request 0x([0-9a-f]{1,4}) '
                     rb'value 0x([0-9a-f]{1,4}) index 0x([0-9a-f]{1,4}) length 0x([0-9a-f]{1,4})')


def requests_seen(stderr):
    """Keep first-seen order; the markers are not per-command counters."""
    return list(dict.fromkeys(REQUESTS[line] for line in stderr.splitlines() if line in REQUESTS))


def data_path(stderr):
    """First observations at USB boundaries, not a trace of individual packets."""
    return list(dict.fromkeys(DATA_MARKERS[line] for line in stderr.splitlines() if line in DATA_MARKERS))


def oid_results(stderr):
    """Only fixed handler outcomes, not guest-provided identifiers or buffers."""
    outcomes = []
    for line in stderr.splitlines():
        match = OID_RESULT.fullmatch(line)
        if match:
            label = '-'.join(field.decode('ascii') for field in match.groups())
            if label not in outcomes:
                outcomes.append(label)
    return outcomes


def failed_controls(stderr):
    """Classify known failures without treating a qualifier probe as a driver fault."""
    counts = dict(serial=0, endpoint_clear=0, device_qualifier=0, other=0)
    for line in stderr.splitlines():
        match = CONTROL.fullmatch(line)
        if not match:
            continue
        request, value, index, length = (int(n, 16) for n in match.groups())
        if (request, value, index, length) == (0x8006, 0x600, 0, 10):
            counts['device_qualifier'] += 1
        elif (request, length) in ((0x2120, 7), (0xa121, 7), (0x2122, 0)) and index == 0:
            counts['serial'] += 1
        elif (request, value, length) == (0x201, 0, 0) and index in (2, 0x81, 0x82):
            counts['endpoint_clear'] += 1
        else:
            counts['other'] += 1
    return counts


# One line at normal teardown. No per-request records, destinations or IDs.
_NCM = re.compile(
    rb'MORPH: NCM profile v1 queries=(\d+) repeats=(\d+) retired=(\d+) unmatched=(\d+) '
    rb'answers=(\d+) empty=(\d+) errors=(\d+) truncated=(\d+) '
    rb'resolver_ms=(\d+,\d+,\d+,\d+,\d+) usb_ms=(\d+,\d+,\d+,\d+,\d+) '
    rb'blocks=(\d+) batched=(\d+) datagrams=(\d+)')


def ncm_profile(stderr):
    lines = [line for line in stderr.splitlines() if line.startswith(b'MORPH: NCM profile')]
    if not lines:
        return None  # old package, disabled or incomplete run; not zero counts
    if len(lines) != 1 or len(lines[0]) > 512 or not (match := _NCM.fullmatch(lines[0])):
        return {'status': 'invalid'}
    values = [int(n) for field in match.groups() for n in field.split(b',')]
    queries, repeats, retired, unmatched, answers, empty, errors, truncated = values[:8]
    resolver, usb = values[8:13], values[13:18]
    blocks, batched, datagrams = values[18:]
    matched = sum(resolver)
    pending = queries - repeats - retired - matched
    if (max(values) >= 2**32 or not 0 <= pending <= 64 or
            matched != answers + empty + errors + truncated or
            sum(usb) > min(blocks, matched + unmatched) or batched > blocks or
            not blocks + batched <= datagrams <= blocks + 15 * batched):
        return {'status': 'invalid'}
    return {'status': 'observed', 'upper_bounds_ms': [10, 50, 250, 1000, None],
            'dns': {'queries': queries, 'repeated_keys': repeats, 'pending_at_exit': pending,
                    'retired': retired, 'unmatched_replies': unmatched, 'matched_replies': matched,
                    'with_answers': answers, 'no_answers': empty, 'error_rcode': errors,
                    'truncated': truncated, 'query_to_adapter': resolver, 'adapter_to_usb': usb},
            'usb_in': {'completed_blocks': blocks, 'multi_frame_blocks': batched, 'frames': datagrams}}


def evidence(record, stderr):
    mode = record.get('network_mode')
    attached = record.get('network_attached')
    adapter = record.get('network_adapter', 'rndis')
    if adapter not in ('rndis', 'ncm'):
        raise ValueError('Unexpected network adapter')
    ready = record.get(adapter + '_data_observed')
    other = 'ncm' if adapter == 'rndis' else 'rndis'
    if record.get(other + '_data_observed', False) is not False:
        raise ValueError('Conflicting USB network evidence')
    ack = record.get('dhcp_ack_observed')
    if (mode not in ('isolated', 'nat') or not all(type(v) is bool for v in (attached, ready, ack))
            or (not attached and (ready or ack))):
        raise ValueError('Expected consistent network-enabled boot evidence')
    requests = requests_seen(stderr) if adapter == 'rndis' else []
    failures = failed_controls(stderr)
    if not attached:
        stage = 'attachment-not-confirmed'
    elif ack:
        stage = 'dhcp-ack-observed'
    elif ready:
        stage = 'data-enabled-no-ack-observed'
    elif 'set' in requests:
        stage = 'set-requested'
    elif 'query' in requests:
        stage = 'query-requested'
    elif 'initialize' in requests:
        stage = 'initialize-requested'
    else:
        stage = 'adapter-attached-only'
    result = {'mode': mode, 'adapter': adapter, 'stage': stage, 'requests': requests,
              'oid_results': oid_results(stderr) if adapter == 'rndis' else [], 'data_path': data_path(stderr),
              'failed_usb_controls': failures, adapter + '_data_observed': ready,
              'dhcp_ack_observed': ack, 'internet_verified': None}
    if attached and adapter == 'ncm' and mode == 'nat':
        profile = ncm_profile(stderr)
        if profile is not None:
            result['ncm_profile'] = profile
    return result


def summarize(directory):
    """Read one completed capture, including older ones without embedded diagnostics."""
    with (directory/'result.json').open('rb') as source:
        data = source.read(65537)
    if len(data) > 65536:
        raise ValueError('Oversized result record')
    record = json.loads(data)
    if not isinstance(record, dict):
        raise ValueError('Expected a boot result')
    with (directory/'launcher-stderr.log').open('rb') as source:
        stderr = source.read(4 * 1024 * 1024 + 1)
    if len(stderr) > 4 * 1024 * 1024:
        raise ValueError('Oversized launcher log; refusing a partial diagnosis')
    return evidence(record, stderr)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('capture', type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.capture), indent=2))
