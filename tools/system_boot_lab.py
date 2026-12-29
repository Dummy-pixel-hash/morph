"""Interactive Windows ARM64 Setup/disk-only lab for a bound MORPH VM. Offline by default.

Every guest input requires a fresh, exact screenshot hash and one bounded
navigation action. No account, key, license, bypass or shell input is sent
by this controller. Inspect the actual guest frame before requesting input.
"""
import argparse
from collections import deque
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import clipboard_tools
from clock_admission import ClockAttemptLimit, exhausted
from engine_transition import reviewed_identity
import network_progress
import system_graphics
import system_network
from enroll_lab_keys import CODE, ENROLLED, verify_image
from firmware_probe import available_mib
from launcher_smoke import (SYSTEM_RESERVE, check_dual_gate, check_dynamic_disk,
                            check_memory_inventory, local_path_key)
from patch_arm64_iso import locate, NEW
from tpm_relay_lab import SYSTEM_WINDOW_MAX
from verify_qemu_tpm import arm64, boot_pipes, check_inventory, preflight, worker_digest


GIB = 1024**3
CAPACITY = 64 * GIB
RESERVE = SYSTEM_RESERVE
GUARD_FAILURE = b'MORPH sparse guard stopped writes'
VIEWER_START_MIB = 6144
RAM_WARN_MIB = 1792
RAM_PAUSE_MIB = 1280
RAM_RESUME_MIB = 1536
RESTART_WAIT_SECONDS = 30
CLOCK_RETRIES = 2  # additional pre-guest partitions per verified restart
KEYS = {'ret', 'spc', 'tab', 'esc', 'up', 'down', 'left', 'right'}
SHUTDOWN_CONFLICTS = ('POWERDOWN', 'RESET', 'WATCHDOG',
                      'SUSPEND', 'SUSPEND_DISK', 'WAKEUP', 'GUEST_PANICKED', 'GUEST_CRASHLOADED')


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


class ResourceGuardStop(RuntimeError):
    """A protection stopped the guest, even if the launcher exited nonzero."""
    def __init__(self, detail):
        self.detail = detail if detail in ('host-storage', 'host-ram') else 'unknown'
        super().__init__('Resource guard stopped VM: ' + self.detail)


def launcher_guard(exit_code, stderr):
    # The Rust watchdog can terminate the job between controller polls. Only
    # classify the launcher's actual failure message, never an arbitrary exit.
    if exit_code != 1:
        return None
    prefix = b'morph: QEMU launch or resource enforcement: '
    for line in reversed(stderr.splitlines()):
        if line.startswith(prefix + b'VM stopped by host storage reserve watchdog: '):
            return 'host-storage'
        if line == prefix + b'VM stopped after three consecutive critical host RAM samples (<512 MiB)':
            return 'host-ram'
    return None


def required_free_bytes(allocated):
    require(type(allocated) is int and 0 <= allocated <= CAPACITY, 'Unexpected allocation')
    # Match src/storage/dynamic.rs. Setup gets a larger initial budget than
    # an already populated disk. Neither threshold is a runtime kill switch.
    return RESERVE + (32 * GIB if not allocated else GIB + min(CAPACITY - allocated, 2 * GIB))


def storage_transition(free, allocated, paused):
    """Keep room for the next 1 GiB grant and 256 MiB write buffer.

    Leave hysteresis for normal host fluctuations, even near a full disk.
    Only resume a pause that this controller issued itself.
    """
    if free < RESERVE:
        return 'abort'
    threshold = RESERVE + min(CAPACITY - allocated, GIB) + GIB // 2
    if paused:
        return 'resume' if free >= threshold + GIB // 2 else 'wait'
    return 'pause' if free < threshold else 'run'


def interactive_wait(quiet_frames, has_input):
    """Seconds to wait after a capture; back off on idle screens."""
    if has_input:
        return .035
    if quiet_frames < 3:
        return .10
    return .25 if quiet_frames < 8 else .5


def memory_pause(available, paused):
    # Proactively pause before the existing 1024 MiB stop threshold. A paused
    # VM still consumes RAM, so both host watchdogs must continue sampling.
    return available < (RAM_RESUME_MIB if paused else RAM_PAUSE_MIB)


def viewer_mode(a):
    return getattr(a, 'interactive', False) or getattr(a, 'native_view', False)


def wait_for_restart_memory(deadline):
    """Wait only between verified cold boots, with no launcher or worker alive."""
    until = min(deadline - 60, time.monotonic() + RESTART_WAIT_SECONDS)
    announced = False
    while available_mib() < VIEWER_START_MIB:
        remaining = until - time.monotonic()
        if remaining <= 0:
            return False
        if not announced:
            print(f'Waiting for {VIEWER_START_MIB} MiB of available RAM before restart.', flush=True)
            announced = True
        time.sleep(min(1, remaining))
    return True


def check_resources(volume, allocated=0, *, interactive=False):
    """Read-only admission check; never provision a disk or start a guest."""
    required = required_free_bytes(allocated)
    free = shutil.disk_usage(volume).free
    available = available_mib()
    required_ram = VIEWER_START_MIB if interactive else 5120
    print(f'Host RAM {available} MiB (need {required_ram} MiB); disk {free/2**30:.2f} GiB free '
          f'(need {required/2**30:.2f} GiB including 20 GiB reserve)', flush=True)
    if available < required_ram:
        print(f'Additional available RAM required: {required_ram - available} MiB', flush=True)
    if free < required:
        print(f'Additional free storage required: {(required-free+2**20-1)//2**20} MiB', flush=True)
    return available >= required_ram and free >= required


def disk_allocation(a):
    status = subprocess.run([a.morph, 'disk-info', a.vm.name], text=True, capture_output=True,
                            check=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
    match = re.fullmatch(r'Dynamic NVMe: (\d+) logical bytes, (\d+) allocated bytes, '
                         r'(\d+) bytes remaining growth\s*', status.stdout)
    require(match and int(match[1]) == CAPACITY and int(match[2]) + int(match[3]) == CAPACITY,
            'Unexpected sparse disk inventory')
    return int(match[2])


def _guest_exit(record, reason, *, legacy_count=False):
    events = record.get('events', [])
    if not isinstance(events, list) or not all(isinstance(e, dict) for e in events):
        return False
    shutdowns = [e.get('data') for e in events if e.get('event') == 'SHUTDOWN']
    count = record.get('shutdown_count', len(shutdowns) if legacy_count else None)
    return (type(count) is int and count == 1
            and record.get('reason') == 'guest-exited' and type(record.get('exit')) is int
            and record['exit'] == 0 and len(shutdowns) == 1 and isinstance(shutdowns[0], dict)
            and shutdowns[0].get('guest') is True and shutdowns[0].get('reason') == reason)

def guest_restart(record):
    """With -no-reboot, only a guest-reset SHUTDOWN is a restart request."""
    # Older reviewed Setup records predate the stream-wide count.
    return _guest_exit(record, 'guest-reset', legacy_count=True)

def guest_shutdown(record):
    """Accept a normal guest power-off only as the end of a disk-only run."""
    # QEMU's pinned ShutdownCause distinguishes guest-shutdown from guest-reset.
    native_view = record.get('native_view')
    if not _guest_exit(record, 'guest-shutdown'):
        return False
    # The bounded history may start inside a verified pause. The reader checks
    # the full sequence; a visible STOP must still have a matching RESUME.
    pairs = record.get('verified_pause_pairs', 0)
    if type(pairs) is not int or pairs < 0:
        return False
    pauses = [e['event'] for e in record['events'] if e.get('event') in ('STOP', 'RESUME', 'SHUTDOWN')]
    if pauses.pop() != 'SHUTDOWN' or len(pauses) > 2 * pairs:
        return False
    if any(event != ('RESUME', 'STOP')[i % 2] for i, event in enumerate(reversed(pauses))):
        return False
    return (record.get('iso_attached') is False and record.get('shutdown_stream_clean') is True
            and not any(e.get('event') in SHUTDOWN_CONFLICTS for e in record['events'])
            and record.get('gate_verified') is True and record.get('storage_guard_verified') is True
            and (native_view is False or (native_view is True and record.get('display_ready_observed') is True))
            and restored_tpm(record))


def restored_tpm(record):
    tpm = record.get('tpm_relay')
    return (isinstance(tpm, dict) and tpm.get('restored') is True
            and type(tpm.get('startup')) is int and tpm['startup'] == 1
            and type(tpm.get('pcr_extend')) is int and tpm['pcr_extend'] > 0)


def check_handoff(record, identity):
    """Operator evidence, not authentication or a claim the OS is installed."""
    require(isinstance(record, dict), 'Invalid Setup result')
    require(record.get('iso_attached') is True and guest_restart(record)
            and record.get('vm_binding_sha256') == identity and record.get('gate_verified') is True
            and type(record.get('initial_allocated')) is int and record['initial_allocated'] == 0
            and type(record.get('final_allocated')) is int and 0 < record['final_allocated'] <= CAPACITY
            and restored_tpm(record),
            'Missing clean Setup restart evidence for this VM; do not boot a partial disk')


def check_disk_restart(record, identity, launcher, allocated):
    """Check the completed disk boot, not the original ISO handoff."""
    require(record.get('iso_attached') is False and guest_restart(record)
            and record.get('guest_restart') is True and record.get('gate_verified') is True
            and record.get('storage_guard_verified') is True
            and record.get('vm_binding_sha256') == identity and record.get('launcher_sha256') == launcher
            and type(allocated) is int and 0 < allocated <= CAPACITY
            and type(record.get('final_allocated')) is int and record['final_allocated'] == allocated
            and restored_tpm(record),
            'Missing clean disk restart or VM identity/allocation changed; not restarting')


def sha(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


TPM_FAILURE = b'MORPH TPM relay failed'
FAILURE_OVERLAP = max(len(GUARD_FAILURE), len(TPM_FAILURE)) - 1


# The live consumers need only these exact lines and one failure prefix.
LIVE_LINES = {*network_progress.REQUESTS, *network_progress.DATA_MARKERS,
              system_graphics.WINDOW, system_graphics.FIRST_PRESENT,
              b'MORPH: native ramfb window unavailable', b'MORPH: native ramfb close requested'}
LIVE_LINE_LIMIT = max(map(len, LIVE_LINES | {system_graphics.FAILURE})) + 1
LIVE_READ_SIZE = 16 * 1024


class LiveStderr:
    """Scan an append-only launcher log without holding or replaying its contents."""
    def __init__(self):
        self.size = 0
        self.storage_blocked = self.tpm_failed = False
        self._tail = self._line = b''
        self._seen = {}

    @staticmethod
    def _marker(line):
        if line.startswith(system_graphics.FAILURE):
            return system_graphics.FAILURE
        if line in LIVE_LINES:
            return line

    def lines(self):
        # splitlines() used to include the last line even before its newline.
        pending = self._marker(self._line)
        lines = tuple(self._seen)
        return lines + (pending,) if pending is not None and pending not in self._seen else lines

    def update(self, path):
        with path.open('rb', buffering=0) as source:
            end = source.seek(0, 2)
            if end < self.size:
                self.__init__()
            if end == self.size:
                return
            source.seek(self.size)
            while self.size < end:
                block = source.read(min(LIVE_READ_SIZE, end - self.size))
                if not block:
                    break
                self.size += len(block)
                # Both failures can appear inside a longer diagnostic. Scan the
                # entire append, including bursts larger than one read block.
                boundary = self._tail + block[:FAILURE_OVERLAP]
                self.storage_blocked |= GUARD_FAILURE in block or GUARD_FAILURE in boundary
                self.tpm_failed |= TPM_FAILURE in block or TPM_FAILURE in boundary
                self._tail = (self._tail + block[-FAILURE_OVERLAP:])[-FAILURE_OVERLAP:]
                for part in block.splitlines(keepends=True):
                    # The extra byte rules out exact matches with trailing text.
                    self._line += part[:LIVE_LINE_LIMIT - len(self._line)].rstrip(b'\r\n')
                    if part.endswith((b'\r', b'\n')):
                        marker = self._marker(self._line)
                        if marker is not None:
                            self._seen[marker] = None
                        self._line = b''


def check_input_budget(index, *, installer):
    # Operator stops are always allowed, including at the installer limit.
    require(not installer or index <= 24, 'Reached installer input limit')


def validate_action(value, digest, width, height):
    if not isinstance(value, dict) or value.get('hash') != digest:
        return False
    if set(value) == {'hash', 'key'}:
        return isinstance(value['key'], str) and value['key'] in KEYS
    if set(value) in ({'hash', 'x', 'y'}, {'hash', 'x', 'y', 'wheel'}):
        if 'wheel' in value and not (type(value['wheel']) is int and 1 <= abs(value['wheel']) <= 12):
            return False
        return (
            type(value['x']) is int and type(value['y']) is int
            and 0 <= value['x'] < width and 0 <= value['y'] < height
        )
    return set(value) == {'hash', 'stop'} and value['stop'] is True


def pointer_events(value, width, height):
    """One validated pointer gesture. A scroll never presses the left button."""
    events = [{'type':'abs', 'data':{'axis':axis, 'value':round(value[axis]*32767/(size-1))}}
              for axis, size in (('x', width), ('y', height))]
    ticks = value.get('wheel', 0)
    button = 'left' if not ticks else ('wheel-down' if ticks > 0 else 'wheel-up')
    for _ in range(abs(ticks) or 1):
        events.extend({'type':'btn', 'data':{'button':button, 'down':down}} for down in (True, False))
    return events


def send_pointer(execute, value, width, height):
    events = pointer_events(value, width, height)
    if 'wheel' in value:
        execute('input-send-event', {'events': events})
        return
    # QEMU syncs the USB tablet once per QMP command. A press and release
    # in the same report leave the guest seeing only a pointer move.
    execute('input-send-event', {'events': events[:-1]})
    execute('input-send-event', {'events': events[-1:]})


def publish_frame(image, directory):
    """Keep the prior frame if Windows is lending it to a screenshot reader."""
    pending = directory/'latest.next.png'
    image.save(pending)
    try:
        os.replace(pending, directory/'latest.png')
    except PermissionError:
        return False
    return True


def binary_recipe(a, handles, binding):
    command = [str(a.morph), 'install-boot' if a.iso else 'disk-boot', str(a.qemu)]
    if a.iso:
        command.append(str(a.iso))
    command.extend([
        str(a.vm), '--headless', '--cpus', '2', '--memory-mib', '4096',
        '--experimental-firmware', str(a.firmware), '--dynamic-disk',
        '--experimental-hashes', a.manifest, CODE,
        '--experimental-vars-template', str(a.vars), ENROLLED,
        '--experimental-tpm-pipes', *map(str, handles), *binding,
    ])
    d3d, stats = system_graphics.options(a)
    display_mode = getattr(a, 'display_mode', None)
    if display_mode is not None:
        import desktop_options
        require(desktop_options.direct_selector() and display_mode in desktop_options.WIDE_MODES[1:]
                and a.native_view and not a.iso and not a.firmware_menu and a.handoff,
                'Unqualified firmware display request')
        command.extend(['--experimental-display-mode', display_mode])
    if getattr(a, 'native_view', False):
        require(not a.iso, 'Native display preview requires disk-only boot')
        command.append('--experimental-native-view')
        if d3d:
            command.append('--experimental-native-d3d11')
        if stats:
            command.append('--experimental-graphics-stats')
        if getattr(a, 'firmware_menu', False) and not getattr(a, 'restart_index', 0):
            command.append('--experimental-firmware-menu')
    return command


def validate_blocks(blocks, a):
    paths = {
        'private-disk': (a.vm / 'disk.raw', False),
        'pflash0': (a.firmware, True),
        'pflash1': (a.vm / 'experimental-vars.fd', False),
    }
    if a.iso:
        paths['install'] = (a.iso, True)
    seen = set()
    for block in blocks:
        if 'inserted' not in block:
            continue
        key = block.get('device')
        require(key in paths and key not in seen, 'Unexpected attached storage')
        seen.add(key)
        path, read_only = paths[key]
        item = block['inserted']
        require(item['drv'] == 'raw' and item['ro'] == read_only
                and item.get('backing_file_depth') == 0 and not item.get('backing_file'),
                'Unexpected block mode or backing chain')
        if key == 'private-disk':
            check_dynamic_disk(item, path, guarded=True)
            allocated = item['image']['actual-size']
            require(0 <= allocated <= CAPACITY, 'Unexpected allocation')
        else:
            require(local_path_key(item['file']) == local_path_key(path), 'Wrong attached path')
    require(seen == set(paths), 'Missing expected attached storage')
    return allocated



def optical_prompt_image(im):
    from PIL import ImageDraw
    image=im.convert('RGB')
    # Prompt progress dots are harmless animation, not different text.
    ImageDraw.Draw(image).rectangle((374,0,445,23),fill=(30,30,30))
    return image


def arm_native_input(execute):
    # Only called after the bound disk, TPM, CPU, memory and clock checks.
    prop = {'path': '/machine/peripheral/morph-ramfb', 'property': 'x-morph-input'}
    require(execute('qom-get', prop) is False, 'Native input was already armed')
    execute('qom-set', dict(prop, value=True))
    require(execute('qom-get', prop) is True, 'Native input did not arm')


def run_qmp(a, process, expected_start, performance=None):
    messages = queue.Queue()
    recent_events = deque(maxlen=32)
    shutdown_count = 0
    shutdown_stream_clean = True
    # Only allow STOP/RESUME after the corresponding controller command.
    # Network hotplug and resource recovery both perform a temporary pause.
    expected_transitions = queue.SimpleQueue()
    observed_transitions = verified_pairs = 0
    stream_drained = False
    serial = 0

    def remember(message):
        nonlocal shutdown_count, shutdown_stream_clean, observed_transitions
        event = message['event']
        if event == 'SHUTDOWN':
            shutdown_count += 1
        elif event in ('STOP', 'RESUME'):
            try:
                expected = expected_transitions.get_nowait()
            except queue.Empty:
                expected = None
            if shutdown_count or event != expected:
                shutdown_stream_clean = False
            observed_transitions += 1
        if not isinstance(event, str) or event in SHUTDOWN_CONFLICTS:
            shutdown_stream_clean = False
        recent_events.append({'event': event, 'data': message.get('data', {})})

    def qmp_object(pairs):
        nonlocal shutdown_stream_clean
        obj = dict(pairs)
        if len(obj) != len(pairs):
            shutdown_stream_clean = False
        return obj

    empty_stream = False

    def read():
        nonlocal empty_stream, shutdown_stream_clean, stream_drained
        received = False
        try:
            for line in process.stdout:
                received = True
                try:
                    message = json.loads(line, object_pairs_hook=qmp_object)
                except ValueError:
                    shutdown_stream_clean = False
                    continue
                if not isinstance(message, dict):
                    shutdown_stream_clean = False
                # Fold asynchronous events into the bounded history immediately,
                # even while the controller sleeps or prepares a frame. Only this
                # reader writes the history; the controller reads it after join.
                if isinstance(message, dict) and 'event' in message:
                    remember(message)
                else:
                    messages.put(message)
            empty_stream = not received
            stream_drained = True
        finally:
            messages.put(None)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()

    def receive(deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise queue.Empty
        message = messages.get(timeout=remaining)
        if message is None:
            raise EOFError('QMP closed')
        require(isinstance(message, dict), 'Expected a QMP object')
        return message

    def execute(name, arguments=None, *, timeout=12):
        nonlocal serial, shutdown_stream_clean
        if name in ('stop', 'cont'):
            expected_transitions.put('STOP' if name == 'stop' else 'RESUME')
        elif name == 'quit':
            shutdown_stream_clean = False
        serial += 1
        request = {'execute': name, 'id': serial}
        if arguments is not None:
            request['arguments'] = arguments
        process.stdin.write(json.dumps(request)+'\n')
        process.stdin.flush()
        until = time.monotonic()+timeout
        while time.monotonic() < until:
            reply = receive(until)
            if reply.get('id') == serial:
                require('error' not in reply, f'QMP failed: {name} {reply.get("error")}')
                return reply['return']
        raise TimeoutError(name)

    try:
        greeting = receive(time.monotonic() + 20)
    except EOFError as error:
        # EOF alone is never a retry signal. Wait for the launcher to exit on
        # its own and flush the transcript; no input or QMP commands sent yet.
        if empty_stream and not a.iso:
            code = process.wait(timeout=5)
            with (a.capture_dir/'launcher-stderr.log').open('rb') as source:
                if exhausted(source.read(16385), code):
                    raise ClockAttemptLimit('WHPX clock calibration exhausted 64 attempts before boot') from error
        raise RuntimeError('Launcher closed before QMP greeting; inspect launcher-stderr.log') from error
    require('QMP' in greeting, 'Missing QMP greeting')
    execute('qmp_capabilities')
    check_inventory(execute)
    allocated = validate_blocks(execute('query-block'), a)
    # Disk-only Windows may already have issued writes by the first QMP query.
    require(allocated == expected_start or (not a.iso and allocated > expected_start),
            'Unexpected initial allocation')
    check_memory_inventory(execute('query-memory-size-summary'), 4096)
    cpus = execute('query-cpus-fast')
    require(len(cpus) == 2 and all(x['target']=='aarch64' for x in cpus), 'Wrong CPU profile')
    log = a.capture_dir/'launcher-stderr.log'
    gate = check_dual_gate(log.read_bytes())
    live_stderr = LiveStderr()
    network = getattr(a, 'network', 'off')
    adapter = getattr(a, 'adapter', None) or 'rndis'
    network_attached = False
    data_observed = False
    dhcp_ack_observed = False
    next_network_check = 0
    reported_requests = set()
    reported_data = set()
    network_log_size = 0
    print(f'PASS: bound offline ARM64 profile, gate attempt {gate}, initial allocation {allocated}', flush=True)

    native_view = getattr(a, 'native_view', False)
    d3d, stats = system_graphics.options(a)
    display_ready = False
    interactive = getattr(a, 'interactive', False)
    native_input = getattr(a, 'native_input', False)
    require(not native_input or (native_view and not a.iso), 'Native input requires disk-only native view')
    armed = False
    clipboard_attached = tools_attached = False
    if not native_view:
        from PIL import Image, ImageChops
    optical_ref = None
    if a.optical_ref:
        with Image.open(a.optical_ref) as im:
            optical_ref = optical_prompt_image(im)
    action_index = 1
    published = None
    announced = None
    low_memory = 0
    minimum = available_mib()
    started = time.monotonic()
    deadline = getattr(a, 'session_deadline', started + a.maximum_seconds)
    reason = 'deadline'
    storage_paused = False
    storage_pauses = 0
    ram_paused = False
    ram_pauses = 0
    pressure_warning = False
    quiet_frames = 0
    captures = 0
    stop_detail = None
    minimum_free = shutil.disk_usage(a.vm).free
    while time.monotonic() < deadline:
        if process.poll() is not None:
            reason = 'guest-exited'
            break
        free_ram = available_mib()
        minimum = min(minimum, free_ram)
        low_memory = low_memory+1 if free_ram < 1024 else 0
        free = shutil.disk_usage(a.vm).free
        minimum_free = min(free, minimum_free)
        transition = storage_transition(free, allocated, storage_paused)
        if low_memory >= 3 or transition == 'abort':
            reason = 'resource-guard'
            stop_detail = 'host-ram' if low_memory >= 3 else 'host-storage'
            break
        live_stderr.update(log)
        if live_stderr.tpm_failed:
            reason = 'tpm-transport-failed'
            break
        if live_stderr.storage_blocked:
            reason = 'storage-write-blocked'
            break
        if native_view:
            state = system_graphics.display_status(live_stderr.lines(), time.monotonic() - started, d3d)
            if state not in ('ready', 'waiting'):
                reason = state
                break
            display_ready = state == 'ready'
        try:
            was_paused = storage_paused or ram_paused
            need_ram = (interactive or native_view) and memory_pause(free_ram, ram_paused)
            need_disk = transition in ('pause', 'wait')
            if native_view and free_ram < RAM_WARN_MIB and not pressure_warning:
                print(f'Low host RAM: {free_ram} MiB available. Close unused host apps.', flush=True)
                pressure_warning = True
            elif free_ram >= RAM_WARN_MIB:
                pressure_warning = False
            if need_ram or need_disk:
                if not was_paused:
                    require(execute('query-status')['running'], 'Guest already stopped')
                    execute('stop')
                if need_ram and not ram_paused:
                    ram_pauses += 1
                if need_disk and not storage_paused:
                    storage_pauses += 1
                if (ram_paused, storage_paused) != (need_ram, need_disk):
                    causes = []
                    if need_ram:
                        causes.append(f'low host RAM (resume at {RAM_RESUME_MIB} MiB)')
                    if need_disk:
                        causes.append('low host storage')
                    print('Paused: ' + ' and '.join(causes), flush=True)
                ram_paused, storage_paused = need_ram, need_disk
            if was_paused or need_ram or need_disk:
                status = execute('query-status')
                require(status['status'] == 'paused' and not status['running'], 'Unexpected VM stop state')
                if need_ram or need_disk:
                    time.sleep(1)
                    continue
                execute('cont')
                verified_pairs += 1
                ram_paused = storage_paused = False
                # Never replay a click that arrived as the session paused.
                if interactive:
                    action_index += 1
                announced = None
                print('Resources recovered: resumed the same guest.', flush=True)
            # Passive USB milestones can arrive long after DHCP. Reuse the
            # markers collected with the storage check; no extra QMP polling.
            if network_attached and live_stderr.size != network_log_size:
                network_log_size = live_stderr.size
                for marker in network_progress.data_path(b'\n'.join(live_stderr.lines())):
                    if marker not in reported_data:
                        reported_data.add(marker)
                        print(f'Ethernet observed: {marker}', flush=True)
                        announced = None
            # The launcher always starts with -nic none. Only this explicitly
            # requested disk session may add a NIC, before presenting input.
            if (network != 'off' and not dhcp_ack_observed and time.monotonic() >= next_network_check
                    and (not native_view or display_ready)):
                if low_memory:
                    time.sleep(1)
                    continue
                try:
                    if not network_attached:
                        system_network.attach(execute, network, a.network_identity, deadline, adapter)
                        verified_pairs += 1
                        network_attached = True
                        print(f'Network attached: {network} ({adapter}, guest driver unverified)', flush=True)
                    else:
                        # Revision 3 exposes four one-shot markers. Keep these
                        # separate from confirmed data and DHCP observations.
                        for name in network_progress.requests_seen(b'\n'.join(live_stderr.lines())):
                            if name not in reported_requests:
                                reported_requests.add(name)
                                print(f'RNDIS request observed: {name}', flush=True)
                                announced = None
                        ready, ack = system_network.observations(
                            lambda name, args: execute(name, args, timeout=.5), adapter)
                        if ready and not data_observed:
                            data_observed = True
                            print(f'Guest enabled {adapter.upper()} data', flush=True)
                            announced = None
                        if ack:
                            dhcp_ack_observed = True
                            print('DHCP acknowledgement reached the adapter; connectivity unverified', flush=True)
                            announced = None
                    next_network_check = time.monotonic() + 2
                except (RuntimeError, TimeoutError, queue.Empty) as error:
                    # Keep dynamic device details and guest identifiers out of the log.
                    stop_detail = 'network-timeout' if isinstance(error, (TimeoutError, queue.Empty)) else 'network-inventory'
                    print(f'Network setup failed: {stop_detail}', flush=True)
                    reason = 'network-setup-failed'
                    break
            # Native mode has no screenshot or file-driven input channel.
            # Arm local input once, only with a running VM and a ready window.
            if performance is not None and not low_memory:
                if native_view or performance.first_frame_ms is not None:
                    performance.sample(cpus, a.qemu, free_ram, execute)
            if native_view:
                # Drain QMP events and detect transport closure without a frame dump.
                status = execute('query-status')
                if (native_input and not armed and not low_memory and status.get('running') is True
                        and display_ready and (network == 'off' or network_attached)):
                    arm_native_input(execute)
                    armed = True
                    if getattr(a, 'shared_clipboard', False):
                        try:
                            system_graphics.attach_clipboard(execute, direct=getattr(a, 'direct_clipboard', False))
                            clipboard_attached = True
                            if getattr(a, 'clipboard_helper_pin', None) is not None:
                                clipboard_tools.attach(execute, a.capture_dir)
                                tools_attached = True
                                if getattr(a, 'direct_clipboard', False):
                                    print('Connect in Windows for Ctrl+C / Ctrl+V. First use: MORPH TOOLS > SHARE.EXE.', flush=True)
                                else:
                                    print('In Windows, open MORPH TOOLS and run SHARE.EXE.', flush=True)
                            else:
                                print('Clipboard device attached. Run the guest helper to share text.', flush=True)
                        except (RuntimeError, TimeoutError, queue.Empty) as error:
                            reason = 'clipboard-setup-failed'
                            stop_detail = ('clipboard-timeout' if isinstance(error, (TimeoutError, queue.Empty))
                                           else 'clipboard-tools' if clipboard_attached else 'clipboard-device')
                            print(f'Clipboard setup failed: {stop_detail}', flush=True)
                            break
                time.sleep(1)
                continue
            if performance is not None:
                frame_started = time.monotonic_ns()
            execute('screendump', {'filename': str(a.capture_dir/'live.ppm')})
            if performance is not None:
                dumped = time.monotonic_ns()
        except (EOFError, BrokenPipeError, queue.Empty):
            if process.poll() is None:
                process.wait(timeout=5)
            reason = 'guest-exited'
            break
        tmp = a.capture_dir/'live.ppm'
        captures += 1
        raw_hash = sha(tmp)
        # A new action number needs a new announcement, not a new PNG.
        # Still hash every fresh QMP capture before accepting any input.
        changed = published is None or raw_hash != published[0]
        if interactive and changed:
            # Tk can present QEMU's PPM directly. Keep PNG evidence for
            # reviewed actions only, not every animation frame.
            with Image.open(tmp) as im:
                published = (raw_hash, im.size)
        elif changed or optical_ref is not None:
            with Image.open(tmp) as im:
                if optical_ref and im.size == optical_ref.size and not ImageChops.difference(
                        optical_ref, optical_prompt_image(im)).getbbox():
                    copy = a.capture_dir/'reviewed-optical-confirmation.png'
                    require(not copy.exists(), 'Reviewed optical prompt already used')
                    im.save(copy)
                    execute('send-key', {'keys':[{'type':'qcode','data':'spc'}],'hold-time':100})
                    optical_ref = None
                    print('Observed pre-approved installer boot prompt; sent one optical boot key', flush=True)
                if changed:
                    if not publish_frame(im, a.capture_dir):
                        time.sleep(.25)
                        continue
                    published = (raw_hash, im.size)
        width, height = published[1]
        if performance is not None:
            performance.frame(frame_started, dumped)
        control = a.capture_dir/f'action-{action_index:04}.json'
        memory_warning = interactive and free_ram < RAM_WARN_MIB
        if announced != (raw_hash, action_index, memory_warning):
            index = getattr(a, 'restart_index', 0)
            suffix = f' boot={index}' if index else ''
            if getattr(a, 'clock_retry', 0):
                suffix += f' clock={a.clock_retry}'
            if network_attached:
                stage = 'dhcp-ack' if dhcp_ack_observed else adapter if data_observed else 'attached'
                suffix += f' network={network}:{stage}'
            if memory_warning:
                suffix += ' low-ram'
            print(f'frame {width}x{height} {raw_hash} next={control.name}{suffix}', flush=True)
            announced = (raw_hash, action_index, memory_warning)
        has_input = control.exists()
        if has_input:
            require(not control.is_symlink() and control.stat().st_size <= 256, 'Invalid action file')
            try:
                value = json.loads(control.read_bytes())
            except (PermissionError, json.JSONDecodeError):
                # The operator may still be completing this one small input.
                time.sleep(.15)
                continue
            action_index += 1
            if not validate_action(value, raw_hash, width, height):
                if performance is not None:
                    performance.rejected += 1
                print('Rejected stale or unsupported input', flush=True)
            elif 'stop' in value:
                reason = 'operator-stop'
                break
            else:
                check_input_budget(action_index - 1, installer=bool(a.iso))
                record = a.capture_dir/f'input-{action_index-1:04}.png'
                require(not record.exists(), 'An input capture already exists')
                if interactive:
                    with Image.open(tmp) as im:
                        im.save(record, compress_level=1)
                else:
                    shutil.copyfile(a.capture_dir/'latest.png',record)
                if performance is not None:
                    dispatch_started = time.monotonic_ns()
                if 'key' in value:
                    execute('send-key', {'keys':[{'type':'qcode','data':value['key']}],'hold-time':100})
                else:
                    send_pointer(execute, value, width, height)
                if performance is not None:
                    performance.dispatch.append(time.monotonic_ns() - dispatch_started)
                print(f'accepted reviewed input {action_index-1:04}',flush=True)
        if a.iso or low_memory:
            time.sleep(1)
        elif interactive:
            quiet_frames = 0 if changed or has_input else quiet_frames + 1
            # Wake early for new input, but always verify a new capture first.
            delay = interactive_wait(quiet_frames, has_input)
            if has_input:
                time.sleep(delay)
            else:
                wake = time.monotonic() + delay
                while time.monotonic() < wake and not control.exists():
                    time.sleep(.01)
        elif has_input:
            time.sleep(.15)
        else:
            # Wake on a new action, then capture a fresh frame for validation.
            for _ in range(20):
                if control.exists():
                    break
                time.sleep(.05)
    if process.poll() is None:
        shutdown_stream_clean = False
        # Pause before disconnecting on a bounded stop; no host process is
        # terminated unless the enclosing launcher cannot close its own job.
        try:
            execute('stop')
            execute('quit')
        except (EOFError, BrokenPipeError):
            pass
    exit_code = process.wait(timeout=15)
    # Wait for the reader to drain the last SHUTDOWN event before classifying
    # the exit. A process exit alone says nothing about the guest's intent.
    reader.join(timeout=5)
    require(not reader.is_alive(), 'QMP stream did not close after launcher exit')
    final_stderr = log.read_bytes()
    watchdog = launcher_guard(exit_code, final_stderr)
    if GUARD_FAILURE in final_stderr:
        reason = 'storage-write-blocked'
    elif TPM_FAILURE in final_stderr:
        # The process may have exited between polls. Never classify a reset
        # alongside a failed TPM transport as permission for a fresh boot.
        reason = 'tpm-transport-failed'
    elif d3d and any(line.startswith(system_graphics.FAILURE) for line in final_stderr.splitlines()):
        reason = 'display-failed'
    elif watchdog and reason in ('guest-exited', 'resource-guard'):
        reason, stop_detail = 'resource-guard', watchdog
    elif d3d and reason == 'guest-exited' and not display_ready:
        reason = 'display-unconfirmed'
    elif ram_paused and reason == 'deadline':
        reason = 'memory-pause-timeout'
    elif storage_paused and reason == 'deadline':
        reason = 'storage-pause-timeout'
    if reason == 'guest-exited' and native_view and display_ready:
        # The launcher may have exited before the live poll saw a display failure or close.
        display_ready = system_graphics.display_status(final_stderr.splitlines(), 0, d3d) == 'ready'
    record = {'reason':reason,'exit':exit_code,'gate_attempt':gate, 'native_view':native_view,
            'native_input_armed':armed, 'shutdown_count':shutdown_count,
            'verified_pause_pairs':verified_pairs,
            'shutdown_stream_clean':(stream_drained and shutdown_stream_clean and expected_transitions.empty()
                                     and observed_transitions == 2 * verified_pairs),
            'clipboard_device_attached':clipboard_attached, 'clipboard_tools_attached':tools_attached,
            'presentation':'d3d11' if d3d else 'gdi' if native_view else 'screenshot',
            'display_ready_observed':display_ready, 'graphics_stats_requested':stats,
            'network_mode':network, 'network_attached':network_attached,
            'network_adapter':adapter if network != 'off' else None,
            'rndis_data_observed':adapter == 'rndis' and data_observed,
            'ncm_data_observed':adapter == 'ncm' and data_observed, 'dhcp_ack_observed':dhcp_ack_observed,
            'minimum_available_mib':minimum,'events':list(recent_events),
            'storage_pauses':storage_pauses, 'minimum_free_bytes':minimum_free,
            'ram_pauses':ram_pauses, 'stop_detail':stop_detail, 'captures':captures,
            'storage_guard_verified':True}
    if network != 'off':
        record['network_progress'] = network_progress.evidence(record, final_stderr)
    return record


def launcher_environment(a):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith('MORPH_EXPERIMENTAL_')}
    env['MORPH_EXPERIMENTAL_DUAL_GATE'] = '1'
    if (getattr(a, 'profile', False) and not a.iso and getattr(a, 'network', 'off') == 'nat'
            and getattr(a, 'adapter', None) == 'ncm'):
        env['MORPH_EXPERIMENTAL_NCM_PROFILE'] = '1'
    return env


def boot_once(a, previous=None):
    preflight()
    for name in ('morph','qemu','worker','firmware','vars','vm','capture_dir'):
        setattr(a,name,getattr(a,name).absolute())
    require(a.vm.parent == Path(os.environ['LOCALAPPDATA'])/'MORPH'/'vms'
            and re.fullmatch(r'win11-lab-[a-z0-9-]{1,32}',a.vm.name), 'Unexpected VM path')
    require(a.capture_dir.parent.parent.name == 'target', 'Capture must be isolated under target')
    require(a.capture_dir.parent.is_dir() and not a.capture_dir.exists(), 'Capture requires a new path')
    require(sha(a.morph) == a.morph_pin, 'Launcher does not match the expected build')
    arm64(a.morph);arm64(a.qemu);arm64(a.worker)
    require(sha(a.qemu.parent/'SHA256SUMS') == a.manifest, 'Manifest does not match pin')
    system_graphics.check_build(a.qemu, *system_graphics.options(a),
                                clipboard=getattr(a, 'shared_clipboard', False),
                                direct=getattr(a, 'direct_clipboard', False))
    network = getattr(a, 'network', 'off')
    if network != 'off':
        require(network in system_network.MODES and not a.iso and a.handoff,
                'Networking requires a reviewed disk-only handoff')
        system_network.check_network_bundle(a.qemu, a.manifest, getattr(a, 'adapter', None) or 'rndis')
    require(worker_digest(a.worker) == a.worker_pin, 'Worker does not match pin')
    verify_image(a.firmware,CODE);verify_image(a.vars,ENROLLED)
    require(not a.optical_ref or a.iso, 'Optical reference requires installer media')
    if a.optical_ref:
        require(sha(a.optical_ref) == a.optical_pin, 'Reviewed optical reference changed')
    if a.iso:
        a.iso = a.iso.absolute()
        with a.iso.open('rb') as image:
            require(locate(image)[1]==NEW, 'Unexpected read-only ARM64 ISO')
    allocated = disk_allocation(a)
    require((allocated == 0) == bool(a.iso), 'Install requires a blank disk; disk-only requires disk content')
    binding_digest = sha(a.vm / 'tpm.identity')
    setup_binding = binding_digest
    receipt = getattr(a, 'engine_receipt', None)
    handoff_digest = None
    if not a.iso:
        require(a.handoff and a.handoff.name == 'result.json' and a.handoff.stat().st_size <= 65536,
                'Disk-only boot requires the reviewed Setup result.json')
        evidence = a.handoff.read_bytes()
        if receipt is not None:
            identity = a.vm/'tpm.identity'
            require(identity.stat().st_size <= 512, 'Oversized engine binding')
            current = identity.read_bytes()
            require(hashlib.sha256(current).hexdigest() == binding_digest, 'Engine binding changed')
            setup_binding = reviewed_identity(a.vm, current, a.manifest, a.worker_pin,
                                              a.morph_pin, evidence, receipt)
        check_handoff(json.loads(evidence), setup_binding)
        handoff_digest = hashlib.sha256(evidence).hexdigest()
        if network != 'off':
            a.network_identity = setup_binding
        if previous is not None:
            expected_adapter = (getattr(a, 'adapter', None) or 'rndis') if network != 'off' else None
            require(previous.get('network_mode', 'off') == network and
                    previous.get('network_adapter') == expected_adapter and
                    previous.get('network_attached', False) is (network != 'off'),
                    'Network mode or attachment changed between boots')
            require(previous.get('engine_receipt') == receipt, 'Engine receipt changed between boots')
            require(previous['handoff_sha256'] == handoff_digest, 'Setup handoff changed between boots')
            check_disk_restart(previous, binding_digest, a.morph_pin, allocated)
    require(check_resources(a.vm, allocated, interactive=viewer_mode(a)),
            'Insufficient RAM or storage')
    a.capture_dir.mkdir()
    profile=SimpleNamespace(
        dual_gate=True,diskpart=False,experimental_hashes=(a.manifest,CODE),
        experimental_vars_template=(a.vars,ENROLLED),boot_seconds=210,system_disk='restore',
        nvme_proof=None,boot_security=None,disk_inventory=True,dynamic_disk=True,
        private_disk=True,verify_lock=True,trace_io=True,memory_mib=4096,
        tpm_lab_worker=(a.worker,a.worker_pin),vm=a.vm,capture_dir=a.capture_dir,
        system_window=a.maximum_seconds
    )
    env = launcher_environment(a)
    with clipboard_tools.media(a), boot_pipes(profile) as ((handles,startup,ends),summary,binding,_):
        with (a.capture_dir/'launcher-stderr.log').open('wb') as err:
            if previous is not None:
                require(a.session_deadline - time.monotonic() >= 60,
                        'Insufficient session time remaining for another boot')
            performance = None
            if a.profile:
                from system_profile import SystemProfile
                performance = SystemProfile()
            proc = subprocess.Popen(binary_recipe(a,handles,binding),env=env,startupinfo=startup,
                                    close_fds=True,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                                    stderr=err,text=True,encoding='utf-8',errors='replace',
                                    creationflags=subprocess.CREATE_NO_WINDOW)
            ends.close()
            try:
                record=run_qmp(a,proc,allocated,performance)
                record.update(iso_attached=bool(a.iso), initial_allocated=allocated,
                              vm_binding_sha256=binding_digest, launcher_sha256=a.morph_pin,
                              engine_receipt=receipt, handoff_sha256=handoff_digest,
                              restart_index=getattr(a, 'restart_index', 0),
                              clock_retry=getattr(a, 'clock_retry', 0))
                (a.capture_dir/'result-before-tpm.json').write_text(json.dumps(record,indent=2))
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=8)
    record['tpm_relay'] = summary
    record['final_allocated'] = disk_allocation(a)
    record['guest_restart'] = guest_restart(record)
    try:
        record['gate_verified'] = (check_dual_gate((a.capture_dir/'launcher-stderr.log').read_bytes())
                                   == record['gate_attempt'])
    except RuntimeError:
        record['gate_verified'] = False
    record['guest_shutdown'] = guest_shutdown(record)
    if record['graphics_stats_requested']:
        record['graphics_report'] = system_graphics.save_report(
            a.capture_dir, (a.capture_dir/'launcher-stderr.log').read_bytes())
    (a.capture_dir/'result.json').write_text(json.dumps(record, indent=2))
    if performance is not None:
        try:
            performance.save(a.capture_dir)
        except OSError:
            print('Performance report could not be written', file=sys.stderr)
    print(json.dumps(record), flush=True)
    if record['reason'] == 'resource-guard':
        raise ResourceGuardStop(record['stop_detail'])
    require(record['exit'] == 0, 'Launcher failed; the captured result is not a successful boot')
    require(record['gate_verified'], 'Clock gate changed during boot')
    if a.iso:
        check_handoff(record, binding_digest)
    else:
        if record['reason'].startswith('display-'):
            raise RuntimeError('Native presentation stopped without fallback: ' + record['reason'])
        if record['reason'] == 'clipboard-setup-failed':
            raise RuntimeError('Clipboard setup failed; VM stopped without fallback')
        if record['reason'] == 'network-setup-failed':
            raise RuntimeError('Network setup failed; VM stopped without fallback')
        require(record['guest_restart'] or record['guest_shutdown'] or record['reason'] == 'operator-stop',
                'Disk boot ended without a verified guest restart, shutdown or reviewed stop')
    return record


def follow_reset(attempt, previous):
    """Only a proven pre-guest clock miss may reuse the prior restart request."""
    directory = attempt.capture_dir
    for retry in range(CLOCK_RETRIES + 1):
        current = SimpleNamespace(**vars(attempt))
        if retry:
            if viewer_mode(current):
                require(wait_for_restart_memory(current.session_deadline),
                        'Insufficient host RAM for clock retry; VM stopped')
            current.maximum_seconds = int(current.session_deadline - time.monotonic())
            require(current.maximum_seconds >= 60, 'Insufficient session time for clock retry; VM stopped')
            current.capture_dir = directory.with_name(f'{directory.name}-clock-{retry}')
            current.clock_retry = retry
            print(f'Retrying cold restart {current.restart_index}: fresh clock preflight {retry}/{CLOCK_RETRIES}',
                  flush=True)
        try:
            return boot_once(current, previous)
        except ClockAttemptLimit:
            # boot_once has already unwound the launcher, job and TPM relay.
            # Re-entering it revalidates the original handoff, disk allocation,
            # binding, live file IDs, package pins, memory and free space.
            if retry == CLOCK_RETRIES:
                raise ClockAttemptLimit('WHPX clock attempts exhausted on all restart partitions; VM stopped') from None


def run(a):
    if getattr(a, 'engine_receipt', None) is not None:
        require(not a.iso and a.handoff and re.fullmatch('[0-9a-f]{64}', a.engine_receipt),
                'Engine receipt requires a disk-only handoff and reviewed digest')
    system_graphics.options(a)
    require(not a.native_view or not a.iso, 'Native display preview requires disk-only boot')
    require(not a.native_input or a.native_view, 'Native input requires --native-view')
    require(not getattr(a, 'shared_clipboard', False) or (a.native_input and a.handoff),
            'Shared clipboard requires disk-only --native-view --native-input')
    helper = getattr(a, 'clipboard_helper_pin', None)
    # No CLI switch: a fresh supervised approval never spans a guest reset.
    if getattr(a, 'direct_clipboard', False):
        require(a.direct_clipboard is True and helper and getattr(a, 'shared_clipboard', False) and not a.max_restarts
                and not getattr(a, 'restart_index', 0), 'Direct clipboard requires one approved disk session')
    require(helper is None or (getattr(a, 'shared_clipboard', False) and re.fullmatch('[0-9a-f]{64}', helper)),
            'Guest helper requires --shared-clipboard and a reviewed SHA256 pin')
    require(not getattr(a, 'firmware_menu', False) or (a.native_input and a.handoff),
            'Firmware menu requires disk-only --native-view --native-input')
    require(not getattr(a, 'interactive', False) or not (a.iso or a.native_view),
            'Interactive viewer requires disk-only boot without native view')
    network = getattr(a, 'network', 'off')
    require(network in system_network.MODES, 'Unknown network mode')
    require(network == 'off' or (not a.iso and a.handoff), 'Networking requires disk-only boot')
    if getattr(a, 'adapter', None) is not None:
        require(network != 'off', '--adapter requires an explicit network mode')
        system_network.adapter_name(a.adapter)
    limit = a.max_restarts
    require(type(limit) is int and 0 <= limit <= 3, 'Unsupported restart limit')
    require(not limit or (a.handoff and not a.iso), 'Automatic restart requires disk-only boot')
    require(60 <= a.maximum_seconds <= SYSTEM_WINDOW_MAX, 'Unsupported time budget')
    if not limit:
        return boot_once(a)

    # Keep -no-reboot. Each pass fully closes the launcher and TPM relay before
    # re-running all admission checks against the original Setup handoff.
    root = a.capture_dir.absolute()
    deadline = time.monotonic() + a.maximum_seconds
    previous = None
    for index in range(limit + 1):
        if index and viewer_mode(a):
            require(wait_for_restart_memory(deadline),
                    'Insufficient host RAM for viewer restart within the session budget; VM stopped')
        remaining = int(deadline - time.monotonic())
        if index and remaining < 60:
            print('Restart skipped: less than 60 seconds remain.', flush=True)
            break
        attempt = SimpleNamespace(**vars(a))
        attempt.capture_dir = root if not index else root.with_name(f'{root.name}-restart-{index}')
        attempt.session_deadline = deadline
        attempt.restart_index = index
        if index:
            attempt.maximum_seconds = remaining
            print(f'Checking cold restart {index}/{limit}', flush=True)
        previous = follow_reset(attempt, previous) if index else boot_once(attempt, None)
        if not guest_restart(previous):  # A clean shutdown is terminal, not a reset.
            break
        if index == limit:
            print('Restart limit reached.', flush=True)
    return previous


if __name__ == '__main__':
    if sys.argv[1:] == ['--check-resources']:
        sys.exit(0 if check_resources(Path(os.environ['LOCALAPPDATA'])) else 1)
    p=argparse.ArgumentParser(description=__doc__, epilog='Use --check-resources alone for a read-only blank-VM capacity check.')
    for flag in ('morph','qemu','worker','firmware','vars','vm','capture-dir'):
        p.add_argument('--'+flag,type=Path,required=True)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument('--iso', type=Path, help='Read-only Setup ISO; requires a blank bound disk')
    mode.add_argument('--handoff', type=Path, help='Disk-only boot: reviewed Setup result.json for this VM')
    p.add_argument('--engine-receipt', help='Exact approved upgrade digest for the original disk-only Setup handoff')
    p.add_argument('--morph-pin', required=True, help='SHA256 of the trusted system-reserve launcher')
    p.add_argument('--optical-ref',type=Path)
    p.add_argument('--optical-pin')
    p.add_argument('--manifest',required=True)
    p.add_argument('--worker-pin',required=True)
    p.add_argument('--maximum-seconds',type=int,default=900)
    p.add_argument('--max-restarts', type=int, choices=range(4), default=0,
                   help='Disk-only: follow up to 3 verified guest resets within the same time budget')
    p.add_argument('--adapter', choices=system_network.ADAPTERS,
                   help='With --network isolated or nat only: rndis (default) or experimental ncm')
    p.add_argument('--network', choices=system_network.MODES, default='off',
                   help='Disk-only network lab: off (default), isolated (restricted), or nat (outbound IPv4 including LAN)')
    p.add_argument('--profile', action='store_true', help='Collect host, NVMe and controller timings; include passive DNS/USB counters on supported NAT/NCM builds')
    p.add_argument('--interactive', action='store_true', help='Adaptive disk-only PPM viewer with early RAM pause')
    p.add_argument('--native-view', action='store_true', help='Disk-only Win32 display; no screenshot or input files')
    p.add_argument('--native-input', action='store_true', help='Allow focused local keyboard and pointer input with --native-view')
    p.add_argument('--shared-clipboard', action='store_true', help='Offer an opt-in USB text channel to the guest helper; sharing starts disabled')
    p.add_argument('--clipboard-helper-pin', help='Also present the exact pinned MORPHCLP.EXE on a read-only, non-bootable USB volume')
    p.add_argument('--firmware-menu', action='store_true', help='Allow 10 seconds for Esc/F2 on the first native disk boot; no automatic key presses')
    p.add_argument('--native-d3d11', action='store_true', help='Hardware D3D11 host presentation with --native-view; no fallback')
    p.add_argument('--graphics-stats', action='store_true', help='Save native host presentation counters in graphics.json')
    a=p.parse_args()
    try:
        result = run(a)
    except Exception:
        print('Session failed', flush=True)
        raise
    if a.max_restarts:
        end_reason = 'guest-shutdown' if result.get('guest_shutdown') else result['reason']
        print('Session ended: ' + end_reason, flush=True)
