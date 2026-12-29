"""Offline input checklist for a clean MORPH system lab (not a boot check)."""
import argparse
import ctypes
import hashlib
import os
from pathlib import Path
import re
import stat
import struct
import sys

if __name__ == '__main__':
    sys.dont_write_bytecode = True

from enroll_lab_keys import CODE, ENROLLED, VARS, verify_image
from patch_arm64_iso import NEW, OLD, locate
from verify_dynamic_nvme import verify_guard_package
from verify_qemu_tpm import arm64, worker_digest

PHASES = ('setup', 'prompt', 'version')
DIGEST = r'[0-9a-f]{64}'
BINARY = r'[A-Za-z0-9_-][A-Za-z0-9_.-]{0,99}'
QEMU = 'qemu-system-aarch64.exe'
WORKER = 'morph-tpm-lab.exe'
# Reparse, offline, recall-on-open and recall-on-data-access.
REDIRECTED = 0x400 | 0x1000 | 0x40000 | 0x400000


class Blocked(Exception):
    """Fixed, path-free diagnostic."""


class Parser(argparse.ArgumentParser):
    def error(self, message):
        super().error('invalid or incomplete arguments; see --help')


def local(path, directory=False):
    path = Path(path)
    if '..' in path.parts or (path.drive and not path.is_absolute()):
        raise Blocked('use a direct local path without parent traversal')
    path = path.absolute()
    if os.name == 'nt':
        reserved = getattr(os.path, 'isreserved', lambda p: Path(p).is_reserved())
        if (not re.fullmatch(r'[A-Za-z]:', path.drive) or ':' in str(path)[2:]
                or any(reserved(part) for part in path.parts[1:])
                or ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(path.anchor)) != 3):
            raise Blocked('use an ordinary path on a fixed local drive')
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & REDIRECTED:
            raise Blocked('use staged local inputs, not links or offline placeholders')
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise Blocked('expected an input directory')
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise Blocked('expected a regular file with one link')
    return path


def pin(value):
    if not re.fullmatch(DIGEST, value):
        raise Blocked('expected an independently recorded lowercase SHA-256 pin')
    return value


def sha(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def match(path, expected):
    if sha(path) != expected:
        raise Blocked('SHA-256 mismatch; stop and reconcile with the independent pin')


def native(path):
    try:
        arm64(path)
    except (ValueError, struct.error):
        raise Blocked('expected a native ARM64 PE executable') from None


def launcher(path, expected):
    expected = pin(expected)
    path = local(path)
    match(path, expected)
    native(path)


def binaries(directory):
    seen = set()
    for path in directory.iterdir():
        name = path.name.lower()
        if name.endswith(('.exe', '.dll')):
            if not re.fullmatch(BINARY, path.name) or name in seen:
                raise Blocked('unsafe or duplicate executable/DLL name in package')
            seen.add(name)
            yield path


def qemu_package(directory, expected):
    expected = pin(expected)
    directory = local(directory, directory=True)
    if local(directory / 'SHA256SUMS').stat().st_size > 128 * 1024:
        raise Blocked('SHA256SUMS exceeds the launcher size limit')
    members = [local(file) for file in binaries(directory)]
    try:
        verify_guard_package(directory, expected)
    except ValueError as exc:
        raise Blocked({
            'Unrecognized QEMU package': 'SHA256SUMS mismatch; package member bytes not checked',
            'Unexpected package inventory': f'EXE/DLL inventory differs from manifest; stage the complete package with {QEMU}',
            'Unverified executable': 'manifest-listed executable/DLL SHA-256 mismatch',
        }.get(str(exc), 'invalid SHA256SUMS entry')) from None
    for file in members:
        native(file)


def worker_package(path, expected):
    expected = pin(expected)
    if path.name != WORKER:
        raise Blocked(f'expected {WORKER} with its adjacent dependencies')
    path = local(path)
    members = [local(file) for file in binaries(path.parent)]
    if worker_digest(path) != expected:
        raise Blocked('worker package pin mismatch; check the worker and all adjacent EXE/DLLs')
    for file in members:
        native(file)


def iso_boot_image(path):
    with local(path).open('rb') as source:
        _, digest = locate(source)
    if digest == OLD:
        raise Blocked('legacy optical image; see the Secure Boot media preparation notes')
    if digest != NEW:
        raise Blocked('optical boot image does not match the controller pin')


def reference(path, seen, *, winpe=False):
    if winpe and path.suffix.lower() != '.ppm':
        raise Blocked('expected an original WinPE QMP capture (.ppm)')
    path = local(path)
    info = path.stat()
    if not info.st_size:
        raise Blocked('empty reference file')
    identity = info.st_dev, info.st_ino
    if path in seen or (info.st_ino and identity in seen):
        raise Blocked('same file supplied more than once; use distinct reviewed frames')
    seen.add(path)
    if info.st_ino:
        seen.add(identity)


def main(argv=None):
    parser = Parser(prog='lab_prerequisites.py', description=__doc__, allow_abbrev=False)
    for flag in ('morph', 'qemu-dir', 'worker', 'firmware', 'vars-template', 'pristine-vars', 'iso'):
        parser.add_argument('--' + flag, type=Path)
    parser.add_argument('--morph-pin', help='independent launcher SHA-256')
    parser.add_argument('--manifest', help='independent SHA256SUMS SHA-256')
    parser.add_argument('--worker-pin', help='independent worker package fingerprint, not the EXE hash')
    for phase in PHASES:
        parser.add_argument(f'--{phase}-reference', type=Path, action='append',
                            help='explicit reviewed WinPE reference; repeat for alternatives (metadata only)')
    parser.add_argument('--optical-ref', type=Path, help='optional separately reviewed Setup optical prompt')
    parser.add_argument('--optical-pin', help='previously reviewed optical reference SHA-256 (syntax only)')
    a = parser.parse_args(argv)
    blocked = False

    def check(label, function, values, flags, verified, invalid='input is invalid or unreadable', status='MATCH'):
        nonlocal blocked
        missing = [flag for flag, value in zip(flags, values) if value is None]
        try:
            if missing:
                raise Blocked('supply ' + ' and '.join(missing) + '; not checked')
            function(*values)
        except Blocked as exc:
            detail = str(exc)
        except FileNotFoundError:
            detail = 'file or parent directory missing; verify the staged layout'
        except (OSError, ValueError):
            detail = invalid
        else:
            print(f'{status:<7} {label}: {verified}')
            return True
        print(f'BLOCKED {label}: {detail}')
        blocked = True
        return False

    check('Launcher', launcher, (a.morph, a.morph_pin), ('--morph', '--morph-pin'),
          'SHA-256 and ARM64 PE header', 'could not read launcher')
    check('QEMU package', qemu_package, (a.qemu_dir, a.manifest), ('--qemu-dir', '--manifest'),
          'manifest pin, complete EXE/DLL inventory, hashes and ARM64 PE headers',
          'unreadable package or invalid SHA256SUMS')
    check('TPM worker package', worker_package, (a.worker, a.worker_pin), ('--worker', '--worker-pin'),
          'worker and adjacent EXE/DLL fingerprint and ARM64 PE headers', 'could not read worker package')
    for label, path, flag, digest in (
        ('Secure pflash code', a.firmware, '--firmware', CODE),
        ('Enrolled vars template', a.vars_template, '--vars-template', ENROLLED),
        ('Pristine vars', a.pristine_vars, '--pristine-vars', VARS),
    ):
        if label == 'Pristine vars' and path is None:
            continue
        check(label, lambda file: verify_image(local(file), digest), (path,), (flag,),
              '64 MiB and built-in firmware SHA-256',
              'expected a readable 64 MiB image matching the built-in firmware SHA-256')
    checked_iso = check('ARM64 installer', iso_boot_image, (a.iso,), ('--iso',),
                        'El Torito UEFI boot image pin only; not the full ISO',
                        'unreadable ISO or unsupported El Torito layout')

    seen = set()
    for phase in PHASES:
        flag = f'--{phase}-reference'
        refs = getattr(a, f'{phase}_reference') or [None]
        for index, path in enumerate(refs, 1):
            check(f'WinPE {phase} #{index}', lambda file: reference(file, seen, winpe=True), (path,), (flag,),
                  'nonempty .ppm file; bytes never opened, review still required', status='LAYOUT')

    if a.optical_ref is not None or a.optical_pin is not None:
        def optical(file, expected):
            if not checked_iso:
                raise Blocked('installer optical check must pass first; reference not checked')
            pin(expected)
            reference(file, seen)

        check('Setup optical prompt', optical, (a.optical_ref, a.optical_pin),
              ('--optical-ref', '--optical-pin'),
              'nonempty file and pin syntax; bytes never opened, verify pin privately', status='LAYOUT')
    else:
        print('NOT SET Setup optical prompt: optional separate reviewed reference')

    print('MANUAL  Confirm provenance, media and reference review, compatible host/builds, '
          'resources, blank disk inventory and Setup handoff; see docs/lab-prerequisites.md.')
    print('RESULT  Blocked on local inputs.' if blocked else
          'RESULT  Automated input checks passed; manual review and live readiness remain unverified.')
    return int(blocked)


if __name__ == '__main__':
    sys.exit(main())
