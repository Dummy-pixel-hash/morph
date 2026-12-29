"""Host-only graphics capability, readiness and optional aggregate reporting."""
import json
import mmap

FIRST_PRESENT = b'MORPH: D3D11 first frame submitted'
WINDOW = b'MORPH: native ramfb window created'
FAILURE = b'MORPH: D3D11 presentation stopped'
COUNTERS = frozenset('''frames_requested frames_received frames_changed frames_presented
    frames_dropped frames_coalesced dirty_regions bytes_compared bytes_copied bytes_uploaded
    lock_contention device_losses device_recoveries mailbox_commit_bytes snapshot_commit_bytes
    gpu_asset_bytes_estimate minimized_us occluded_us'''.split())
TIMINGS = {'prepare_us', 'input_queue_us', 'present_submit_us', 'present_interval_us', 'init_us'}
BOUNDS = [100, 500, 1000, 4000, 8333, 16667, 33333]


def options(a):
    d3d = getattr(a, 'native_d3d11', False)
    stats = getattr(a, 'graphics_stats', False)
    if (d3d or stats) and (not getattr(a, 'native_view', False) or a.iso):
        raise RuntimeError('D3D11 and graphics stats require disk-only --native-view')
    return d3d, stats


CLIPBOARD_DEVICE = 'morph-usb-clipboard'

CLIPBOARD_CONSENT = 'x-morph-direct-clipboard'


def attach_clipboard(execute, *, direct=False):
    """Only V3 Start may preapprove one guest handshake. No text crosses QMP."""
    args = {'driver': CLIPBOARD_DEVICE, 'id': 'morph-clipboard'}
    properties = ['realized', 'attached']
    if direct is True:
        args[CLIPBOARD_CONSENT] = True
        properties.append(CLIPBOARD_CONSENT)
    execute('device_add', args, timeout=2)
    for prop in properties:
        if execute('qom-get', {'path': '/machine/peripheral/morph-clipboard', 'property': prop}, timeout=1) is not True:
            raise RuntimeError('Clipboard device did not attach')


def check_build(qemu, d3d, stats, clipboard=False, direct=False):
    """Reject a known incompatible package before starting the TPM or launcher.

    Markers don't replace Rust's checks of the package manifest and all files.
    """
    if direct and not clipboard:
        raise RuntimeError('Direct clipboard requires a shared clipboard device')
    if not (d3d or stats or clipboard):
        return
    with qemu.open('rb') as source, mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as image:
        if clipboard and image.find(CLIPBOARD_DEVICE.encode('ascii') + b'\0') < 0:
            raise RuntimeError('Pinned QEMU lacks the shared clipboard device')
        if direct and image.find(CLIPBOARD_CONSENT.encode('ascii') + b'\0') < 0:
            raise RuntimeError('Pinned QEMU lacks direct clipboard support')
        if d3d and image.find(FIRST_PRESENT) < 0:
            raise RuntimeError('Pinned QEMU lacks the D3D11 presenter; do not replace a bound package')
        if stats and image.find(b'x-morph-stats\0') < 0:
            raise RuntimeError('Pinned QEMU lacks host graphics statistics')


def display_status(lines, elapsed, d3d):
    if b'MORPH: native ramfb window unavailable' in lines:
        return 'display-unavailable'
    if d3d and any(line.startswith(FAILURE) for line in lines):
        return 'display-failed'
    if b'MORPH: native ramfb close requested' in lines:
        return 'operator-stop'
    if WINDOW not in lines:
        return 'display-unavailable' if elapsed >= 10 else 'waiting'
    if d3d and FIRST_PRESENT not in lines:
        return 'display-timeout' if elapsed >= 30 else 'waiting'
    return 'ready'


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Duplicate graphics field')
    return result


def _count(value):
    return type(value) is int and 0 <= value < 2**64


def parse_report(stderr):
    """Only allow the versioned schema; never copy arbitrary stderr to JSON."""
    lines = [line for line in stderr.splitlines() if line.startswith(b'{"morph_graphics":')]
    if not lines:
        return None
    if len(lines) != 1 or len(lines[0]) > 4096:
        raise ValueError('Unexpected graphics report count or size')
    row = json.loads(lines[0], object_pairs_hook=_unique)
    if (set(row) != {'morph_graphics', 'scope', 'counters', 'bounds_us', 'hist'}
            or not _count(row['morph_graphics']) or row['morph_graphics'] != 1 or row['scope'] != 'host'
            or row['bounds_us'] != BOUNDS or not all(_count(n) for n in row['bounds_us'])):
        raise ValueError('Unexpected graphics schema')
    counters, hist = row['counters'], row['hist']
    if (not isinstance(counters, dict) or set(counters) != COUNTERS
            or not all(_count(n) for n in counters.values())
            or not isinstance(hist, dict) or set(hist) != TIMINGS
            or not all(isinstance(bins, list) and len(bins) == len(BOUNDS) + 1
                       and all(_count(n) for n in bins) for bins in hist.values())):
        raise ValueError('Invalid graphics counter or histogram')
    return row


def save_report(directory, stderr):
    try:
        report = parse_report(stderr)
        if report is None:
            return 'missing'
        with (directory / 'graphics.json').open('x', encoding='utf-8') as output:
            json.dump(report, output, indent=2)
        return 'saved'
    except (ValueError, RecursionError):
        return 'invalid'
    except OSError:
        return 'write-failed'
