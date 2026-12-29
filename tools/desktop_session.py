"""Open the native manager for one reviewed installed desktop. No implicit boot."""
from contextlib import redirect_stdout
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
from types import SimpleNamespace
import uuid

import desktop_options as options
import engine_upgrade as engine
import lab_prerequisites as inputs
import system_boot_lab as lab
import system_graphics
from engine_transition import digest, pin, require, reviewed_identity
from enroll_lab_keys import CODE, ENROLLED, verify_image

ROOT = Path(__file__).resolve().parents[1]
FIELDS = {'schema', 'vm', 'morph', 'morph_pin', 'qemu', 'manifest', 'worker', 'worker_pin',
          'firmware', 'vars', 'handoff', 'handoff_pin', 'engine_receipt'}


def unique_fields(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), 'Duplicate desktop profile field')
    return result


def load_profile(path, expected):
    """Only the reviewed, fixed fields are data. Never accept extra launch arguments."""
    with inputs.local(path).open('rb') as stream:
        raw = stream.read(16385)
    require(0 < len(raw) <= 16384 and digest(raw) == pin(expected), 'Desktop profile pin mismatch')
    obj = json.loads(raw.decode('utf-8'), object_pairs_hook=unique_fields)
    require(isinstance(obj, dict), 'Expected desktop profile object')
    if obj.get('schema') in ('MORPH-DESKTOP-2', 'MORPH-DESKTOP-3'):
        require(set(obj) == FIELDS | {'network_capability', 'clipboard_helper_pin'},
                'Unexpected desktop profile schema')
        require(obj['network_capability'] in ('ncm', 'off'), 'Invalid network capability')
        if obj['schema'] == 'MORPH-DESKTOP-3' or obj['clipboard_helper_pin'] != 'off':
            pin(obj['clipboard_helper_pin'])
    else:
        require(set(obj) == FIELDS and obj.get('schema') == 'MORPH-DESKTOP-1',
                'Unexpected desktop profile schema')
    require(all(isinstance(value, str) and value and not any(ord(ch) < 32 for ch in value)
                for value in obj.values()), 'Expected nonempty text fields')
    require(re.fullmatch(r'win11-lab-[a-z0-9-]{1,32}', obj['vm']), 'Invalid system VM name')
    for field in ('morph_pin', 'manifest', 'worker_pin', 'handoff_pin', 'engine_receipt'):
        pin(obj[field])
    for field in ('morph', 'qemu', 'worker', 'firmware', 'vars', 'handoff'):
        path = Path(obj[field])
        require(path.is_absolute(), 'Expected absolute artifact paths')
        obj[field] = path
    require(obj['morph'].name == 'morph.exe' and obj['qemu'].name == inputs.QEMU and
            obj['worker'].name == inputs.WORKER and obj['handoff'].name == 'result.json',
            'Unexpected desktop component name')
    return SimpleNamespace(**obj)


def review(profile):
    """Revalidate the installed binding and all pins; no subprocess or guest execution."""
    vm = engine.managed_vm(profile.vm)
    inputs.local(vm/'engine-history', directory=True)
    with os.scandir(vm/'engine-history') as entries:
        require(not any(entry.name.lower().endswith('.pending') for entry in entries),
                'Unfinished engine transition')
    evidence = engine.read_small(inputs.local(profile.handoff), 65536)
    require(digest(evidence) == profile.handoff_pin, 'Setup evidence changed')
    current = engine.read_small(vm/'tpm.identity')
    original = reviewed_identity(vm, current, profile.manifest, profile.worker_pin,
                                 profile.morph_pin, evidence, profile.engine_receipt)
    lab.check_handoff(json.loads(evidence), original)
    # Rust release outputs can have a Cargo hard link. Use a dedicated,
    # single-link copy of the byte-identical reviewed launcher and manager.
    inputs.launcher(profile.morph, profile.morph_pin)
    inputs.qemu_package(profile.qemu.parent, profile.manifest)
    inputs.worker_package(profile.worker, profile.worker_pin)
    verify_image(inputs.local(profile.firmware), CODE)
    verify_image(inputs.local(profile.vars), ENROLLED)
    optional = profile.schema != 'MORPH-DESKTOP-1'
    clipboard = optional and profile.clipboard_helper_pin != 'off'
    system_graphics.check_build(profile.qemu, True, True, clipboard=clipboard,
                                direct=options.direct_clipboard(profile))
    if optional:
        # A marker is only a compatibility check on an already pinned launcher.
        marker = b'opt/org.morph/DisplayModeV1' if options.direct_selector() else b'menu=on,splash-time=10000'
        require(marker in profile.morph.read_bytes(), 'Launcher lacks the display option')
        if profile.network_capability == 'ncm':
            lab.system_network.check_network_bundle(profile.qemu, profile.manifest, 'ncm')
        if clipboard:
            helper = inputs.local(profile.qemu.parent.parent/'guest-tools'/'MORPHCLP.EXE')
            program = engine.read_small(helper, 512 * 1024)
            lab.clipboard_tools.make_image(program, profile.clipboard_helper_pin)
            if options.direct_clipboard(profile):
                from verify_desktop_engine import DIRECT_GUEST
                require(all(marker in program for marker in DIRECT_GUEST), 'Expected the direct clipboard helper')
    return vm


def approved(manager, manager_pin, profile, preferences):
    # Never parse display text, shell commands, or a selected index into a VM name.
    require(manager.is_absolute() and manager.name == 'morph.exe', 'Expected the native manager')
    name = profile.vm
    command = [manager, 'manager', '--select-start', name]
    if preferences is not None:
        hints = options.saved(profile, preferences)
        caps = options.capabilities(profile) + ('w' if options.direct_selector() else '')
        command = [manager, 'manager', '--select-options', name, caps, *hints.fields()]
    with engine.locked_file(inputs.local(manager)):
        inputs.launcher(manager, manager_pin)
        result = subprocess.run(command, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=manager.parent,
                                creationflags=subprocess.CREATE_NO_WINDOW, timeout=900)
    require(result.returncode == 0, 'Manager failed')
    if not result.stdout:
        return None
    if preferences is not None:
        return options.response(profile, result.stdout)
    token = f'MORPH_START_V1 {name}'.encode('ascii')
    require(result.stdout in (token + b'\n', token + b'\r\n'), 'Unexpected manager response')
    return options.Selection()


def session_args(profile, vm, directory, choice=options.Selection()):
    # Only capabilities approved for this exact session reach the controller.
    if profile.schema in ('MORPH-DESKTOP-2', 'MORPH-DESKTOP-3'):
        choice = options.validate(profile, *choice.fields(), str(int(choice.remember)))
    else:
        require(choice == options.Selection(), 'Offline profile cannot request desktop options')
    return SimpleNamespace(morph=profile.morph, morph_pin=profile.morph_pin, qemu=profile.qemu,
                           manifest=profile.manifest, worker=profile.worker, worker_pin=profile.worker_pin,
                           firmware=profile.firmware, vars=profile.vars, handoff=profile.handoff,
                           vm=vm, engine_receipt=profile.engine_receipt, capture_dir=directory,
                           iso=None, optical_ref=None, optical_pin=None,
                           network='nat' if choice.internet else 'off', adapter='ncm' if choice.internet else None,
                           shared_clipboard=choice.clipboard,
                           direct_clipboard=choice.clipboard and options.direct_clipboard(profile),
                           clipboard_helper_pin=profile.clipboard_helper_pin if choice.clipboard else None,
                           firmware_menu=choice.mode != 'default' and not options.direct_selector(),
                           display_mode=choice.mode if choice.mode != 'default' and options.direct_selector() else None,
                           native_view=True, native_d3d11=True, native_input=True, interactive=False,
                           graphics_stats=True, profile=False, maximum_seconds=3600, max_restarts=0)


def run(args):
    require(os.name == 'nt' and sys.version_info >= (3, 13), 'Requires Windows Python 3.13+')
    profile = load_profile(args.profile, args.profile_pin)
    vm = review(profile)
    if args.check_only:
        return 'Profile, artifacts and Setup binding match. No VM started. Resources not checked.'
    require(args.manager is not None and args.manager_pin, 'A pinned manager is required')
    lab.preflight()
    preferences = options.preference_path(args) if profile.schema != 'MORPH-DESKTOP-1' else None
    choice = approved(args.manager, args.manager_pin, profile, preferences)
    if choice is None:
        return 'Cancelled. No VM started.'
    # Don't keep the manager alive during preflight. A formerly valid profile
    # must not start after an operator switches bindings or changes the file.
    lab.preflight()
    require(load_profile(args.profile, args.profile_pin) == profile, 'Desktop profile changed')
    with engine.locked_file(inputs.local(profile.morph)), engine.locked_file(inputs.local(profile.handoff)):
        require(review(profile) == vm, 'Target changed while the manager was open')
        return start(profile, vm, choice, preferences)


def start(profile, vm, choice, preferences):
    target = inputs.local(ROOT/'target', directory=True)
    parent = target/'desktop-sessions'
    directory = parent/('desktop-' + uuid.uuid4().hex)
    attempt = session_args(profile, vm, directory, choice)
    allocated = lab.disk_allocation(attempt)
    require(0 < allocated <= lab.CAPACITY and lab.check_resources(vm, allocated, interactive=True),
            'Desktop resources unavailable')
    parent.mkdir(mode=0o700, exist_ok=True)
    inputs.local(parent, directory=True)
    if preferences is not None:
        options.store(profile, preferences, choice)
    # The existing controller owns all exit handling, VM lock, encrypted TPM,
    # storage checks and job limits. The manager never constructs QEMU options.
    with directory.with_suffix('.log').open('x', encoding='utf-8') as log, redirect_stdout(log):
        if attempt.firmware_menu:
            print(f'Firmware setup requested: select {choice.mode} manually. No mode was forced.', flush=True)
        record = lab.run(attempt)
    if record.get('guest_shutdown') is True:
        return 'Windows shut down.'
    if record.get('guest_restart') is True:
        return 'Windows requested a restart. Open the manager to start again.'
    require(record.get('reason') == 'operator-stop', 'Unexpected desktop session result')
    return 'Session stopped by operator.'


def main(argv=None):
    parser = inputs.Parser(prog='desktop_session.py', description=__doc__, allow_abbrev=False)
    parser.add_argument('--profile', type=Path, required=True)
    parser.add_argument('--profile-pin', required=True)
    parser.add_argument('--check-only', action='store_true', help='Verify files without starting the manager or VM')
    parser.add_argument('--manager', type=Path)
    parser.add_argument('--manager-pin')
    args = parser.parse_args(argv)
    if not args.check_only and not (args.manager and args.manager_pin):
        parser.error('missing manager')
    try:
        print(run(args))
    except lab.ResourceGuardStop as error:
        message = {'host-storage': 'VM stopped to protect host disk space. Free space on the managed '
                                  'volume before restarting. Keep extra space above the 20 GiB reserve.',
                   'host-ram': 'VM stopped to protect host RAM. Close unused host apps before restarting.'}
        print(message.get(error.detail, 'VM stopped by a host resource guard.'), file=sys.stderr)
        return 1
    except (inputs.Blocked, ValueError, RuntimeError, OSError, subprocess.SubprocessError,
            RecursionError, TypeError, KeyError, OverflowError, struct.error) as error:
        # Keep CLI errors free of private profile data, local paths and QMP output.
        print(f'Desktop request stopped ({type(error).__name__}). Check the profile, resources '
              'and private controller log if a session was created.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
