"""Read-only candidate package admission, not a launch or rollback check."""
import argparse
import ctypes
import hashlib
import ntpath
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import struct
import sys


BASE = 'sp804-dual-network-d3d11'
PROFILE = 'sp804-dual-network-profile-d3d11'
QEMU = 'qemu-system-aarch64.exe'
HELPER = 'morphclp.exe'
RUNTIME = frozenset((QEMU, 'libslirp-0.dll'))
CORE = RUNTIME | {'qemu-img.exe', 'qemu-io.exe'}
MANIFEST_LIMIT = 128 << 10  # Matches the launcher.
ENTRY_LIMIT = 1024         # Includes unpinned sidecars; no recursive traversal.
FILE_LIMIT = 1 << 30
PACKAGE_LIMIT = 2 << 30
HELPER_LIMIT = 512 << 10   # Matches clipboard_tools.py.
CHUNK = 128 << 10
REDIRECTED = 0x400 | 0x1000 | 0x40000 | 0x400000  # Reparse/offline/recall.
DIGEST = re.compile(r'[0-9a-f]{64}')
ENTRY = re.compile(r'([0-9a-f]{64}) [ *]([A-Za-z0-9_-][A-Za-z0-9_.-]{0,99})')

# Use linked strings, not sidecar claims. See system_graphics.py, system_network.py,
# patch_whpx_dual_gate.py, qemu_sparse_guard.inc, qemu_tpm_morph.inc and the
# NCM, Winsock, WHPX and clipboard sources referenced in the desktop engine notes.
DESKTOP = {
    'native D3D11 presenter': (b'x-morph-view\0', b'x-morph-d3d11\0',
                               b'MORPH: D3D11 first frame submitted\n\0'),
    'graphics statistics': (b'x-morph-stats\0',),
    'sparse-disk guard': (b'morph-reserve\0', b'MORPH sparse guard stopped writes:'),
    'MORPH TPM relay': (b'tpm-morph\0', b'MORPH TPM requires two dedicated inherited pipes\0'),
    'SP804 and dual clock gate': (b'sp804\0', b'MORPH_EXPERIMENTAL_DUAL_GATE\0',
                                  b'MORPH: dual clock preflight complete\n\0'),
    'CDC-NCM readiness and QMP network inventory': (b'morph-usb-ncm\0', b'x-morph-ncm-ready\0',
                                                     b'x-morph-dhcp-ack\0', b'x-query-network\0',
                                                     b'x-query-usernet\0'),
    'RNDIS compatibility': (b'morph-usb-rndis\0', b'x-morph-rndis-ready\0'),
    'NCM DNS and USB delivery timing': (b'MORPH_EXPERIMENTAL_NCM_PROFILE\0',
                                        b'MORPH: NCM profile v1 ', b' resolver_ms=', b' usb_ms='),
    # The update calls raw Winsock getpeername; the earlier batching message alone
    # predates it. These names are only clues, not proof of the changed call site.
    'Winsock multi-batch and connection-error evidence': (b'MORPH: Winsock multi-batch poll\n\0',
                                                           b'getpeername\0', b'WSAGetLastError\0'),
}
WHPX = (b'MORPH_WHPX_PROFILE cpu=', b' mmio_region_run_ge_10ms=', b' mmio_region_handle_ge_10ms=')
HOST_SHARING = (b'morph-usb-clipboard\0', b'MORPH-CLIP-1\0',
                'MORPH - Host clipboard\0'.encode('utf-16-le'))
GUEST_SHARING = ('Approve sharing on the host PC within one minute.'.encode('utf-16-le'),
                 'The host already has a sharing session. Close the other helper, '.encode('utf-16-le'))


DIRECT_HOST = b'x-morph-direct-clipboard\0'
DIRECT_GUEST = ('Connect to share newly copied text with the host PC for this session only.'.encode('utf-16-le'),
                'Start at &sign-in...\0'.encode('utf-16-le'), GUEST_SHARING[1])


class Blocked(ValueError):
    """Fixed diagnostics only. Never put a local path or input bytes in a message."""


class Parser(argparse.ArgumentParser):
    def error(self, message):
        super().error('invalid or incomplete arguments; see --help')


def reserved(name):
    # Apply Windows rules even when validating a package on another OS.
    if hasattr(ntpath, 'isreserved'):
        return ntpath.isreserved(name)
    return PureWindowsPath(name).is_reserved()


def local_directory(path):
    path = Path(path)
    if '..' in path.parts or (path.drive and not path.is_absolute()):
        raise Blocked('use a direct local directory without parent traversal')
    path = path.absolute()
    if os.name == 'nt':
        if (not re.fullmatch(r'[A-Za-z]:', path.drive) or ':' in str(path)[2:]
                or any(reserved(part) or part.endswith((' ', '.')) for part in path.parts[1:])
                or ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(path.anchor)) != 3):
            raise Blocked('stage the directory on a fixed local drive')
    for parent in (*reversed(path.parents), path):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & REDIRECTED:
            raise Blocked('use ordinary local directories, not links or offline placeholders')
    return path


def regular(path, label, limit):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, 'st_file_attributes', 0) & REDIRECTED):
        raise Blocked(f'{label}: expected a local regular file with one link')
    if not 0 < info.st_size <= limit:
        raise Blocked(f'{label}: empty or over the size limit')
    return info.st_size


def manifest_entries(folder, pin):
    path = folder / 'SHA256SUMS'
    regular(path, 'SHA256SUMS', MANIFEST_LIMIT)
    with path.open('rb') as source:
        manifest = source.read(MANIFEST_LIMIT + 1)
    if len(manifest) > MANIFEST_LIMIT:
        raise Blocked('SHA256SUMS exceeds the size limit')
    if hashlib.sha256(manifest).hexdigest() != pin:
        raise Blocked('SHA256SUMS does not match the independent pin; do not use this package')
    try:
        lines = manifest.decode('ascii').removesuffix('\n').split('\n')
    except UnicodeDecodeError:
        raise Blocked('SHA256SUMS must contain ASCII sha256sum entries') from None
    if len(lines) > ENTRY_LIMIT:
        raise Blocked('SHA256SUMS has too many entries')
    entries = {}
    for number, line in enumerate(lines, 1):
        match = ENTRY.fullmatch(line.removesuffix('\r'))
        if match:
            digest, name = match.groups()
            key = name.lower()
            if (key.endswith(('.exe', '.dll')) and key not in entries
                    and not reserved(name)):
                entries[key] = (name, digest, number)
                continue
        raise Blocked(f'SHA256SUMS line {number}: invalid or duplicate EXE/DLL entry')
    return entries


def inventory(folder, entries, helper, runtime_only=False):
    expected = {HELPER} if helper else (RUNTIME if runtime_only else CORE)
    if missing := expected - entries.keys():
        raise Blocked('required manifest members missing: ' + ', '.join(sorted(missing)))
    if any(key not in expected and (helper or key.endswith('.exe')) for key in entries):
        raise Blocked('unexpected manifest member for this artifact; keep guest tools separate')
    names = set()
    with os.scandir(folder) as staged:
        for count, item in enumerate(staged, 1):
            if count > ENTRY_LIMIT:
                raise Blocked('too many directory entries; stage only one extracted artifact')
            key = item.name.rstrip(' .').lower()
            if not key.endswith(('.dll', '.exe')):
                continue
            if key in names or key not in entries or item.name != entries[key][0]:
                raise Blocked('EXE/DLL inventory differs from SHA256SUMS; use a clean extraction')
            names.add(key)
    if names != entries.keys():
        raise Blocked('manifest-listed EXE/DLL missing; stage the complete artifact')


def arm64_pe(source, size, dll, console):
    # Like verify_qemu_tpm.arm64, check the machine type, with bounded offsets
    # and PE32+/image flags. The console subsystem matches clipboard_tools.py.
    dos = source.read(64)
    if len(dos) != 64 or not dos.startswith(b'MZ'):
        return False
    offset, = struct.unpack_from('<I', dos, 60)
    if not 64 <= offset <= size - 94:
        return False
    source.seek(offset)
    pe = source.read(94)
    if len(pe) != 94 or not pe.startswith(b'PE\0\0\x64\xaa'):
        return False
    optional, flags, magic = struct.unpack_from('<HHH', pe, 20)
    return (70 <= optional <= size - offset - 24 and magic == 0x20b
            and bool(flags & 0x0002) and bool(flags & 0x2000) == dll
            and (not console or pe[92:94] == b'\x03\0'))


def check_member(path, size, digest, label, markers, helper):
    todo = set(markers)
    overlap = max(map(len, todo), default=1) - 1
    tail = b''
    sha = hashlib.sha256()
    with path.open('rb') as source:
        native = arm64_pe(source, size, path.suffix.lower() == '.dll', helper)
        source.seek(0)
        remaining = size
        while remaining:
            chunk = source.read(min(CHUNK, remaining))
            if not chunk:
                raise Blocked(f'{label}: file changed during verification; restage and retry')
            sha.update(chunk)
            remaining -= len(chunk)
            if todo:
                window = tail + chunk
                todo = {marker for marker in todo if marker not in window}
                tail = window[-overlap:] if overlap else b''
        if source.read(1):
            raise Blocked(f'{label}: file changed during verification; restage and retry')
    if sha.hexdigest() != digest:
        raise Blocked(f'{label}: member SHA-256 mismatch; restage from the pinned artifact')
    if not native or (helper and size < 512):
        kind = 'ARM64 console helper' if helper else 'native ARM64 PE32+ image'
        raise Blocked(f'{label}: expected a {kind}')
    return set(markers) - todo


def verify_bundle(directory, pin, helper=False, *, runtime_only=False):
    if not isinstance(pin, str) or DIGEST.fullmatch(pin) is None:
        raise Blocked('supply an independently recorded lowercase SHA-256 manifest pin')
    folder = local_directory(directory)
    entries = manifest_entries(folder, pin)
    inventory(folder, entries, helper, runtime_only)
    known = CORE | {HELPER}
    limit = HELPER_LIMIT if helper else FILE_LIMIT
    members = []
    total = 0
    for key, (name, digest, number) in entries.items():
        label = key if key in known else f'SHA256SUMS line {number}'
        path = folder / name
        size = regular(path, label, limit)
        total += size
        if total > PACKAGE_LIMIT:
            raise Blocked('EXE/DLLs exceed the total package size limit')
        members.append((key, path, size, digest, label))
    found = set()
    for key, path, size, digest, label in members:
        markers = ()
        if key == QEMU:
            markers = tuple(marker for group in DESKTOP.values() for marker in group) + WHPX + HOST_SHARING + (DIRECT_HOST,)
        elif helper:
            markers = GUEST_SHARING + DIRECT_GUEST
        found.update(check_member(path, size, digest, label, markers, helper))
    return found


def verify_candidate(directory, pin, variant=BASE, require_sharing=False,
                     helper_directory=None, helper_pin=None, *, runtime_only=False):
    if variant not in (BASE, PROFILE):
        raise Blocked('select a supported desktop-engine variant')
    if (helper_directory is None) != (helper_pin is None):
        raise Blocked('supply both --helper-dir and --helper-manifest to check the optional helper')
    found = verify_bundle(directory, pin, runtime_only=runtime_only)
    missing = [feature for feature, markers in DESKTOP.items() if not found.issuperset(markers)]
    if missing:
        raise Blocked('QEMU missing linked evidence for: ' + '; '.join(missing)
                      + '; use a current candidate artifact')
    if found.intersection(WHPX) and not found.issuperset(WHPX):
        raise Blocked('incomplete current WHPX profiler markers; use a matched current candidate')
    if (variant == PROFILE) != found.issuperset(WHPX):
        raise Blocked('WHPX profiler markers do not match --variant; check the selected artifact and pin')
    host_sharing = found.issuperset(HOST_SHARING)
    if (require_sharing or helper_directory is not None) and not host_sharing:
        raise Blocked('QEMU lacks complete host sharing markers; use a matching clipboard-enabled candidate')
    if helper_directory is not None:
        expected = DIRECT_GUEST if DIRECT_HOST in found else GUEST_SHARING
        if not verify_bundle(helper_directory, helper_pin, helper=True).issuperset(expected):
            raise Blocked('MORPHCLP.EXE lacks current guest sharing markers; stage the matching guest-tools artifact')
    return host_sharing


def main(argv=None):
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--qemu-dir', type=Path, required=True, help='extracted local QEMU artifact directory')
    parser.add_argument('--manifest', required=True, help='independently recorded SHA256SUMS digest')
    parser.add_argument('--variant', choices=(BASE, PROFILE), default=BASE, help='expected recipe (default: %(default)s)')
    parser.add_argument('--runtime-only', action='store_true',
                        help='local runtime layout: require the emulator and DLLs, reject all other EXEs')
    parser.add_argument('--require-sharing', action='store_true', help='require host clipboard compatibility markers')
    parser.add_argument('--helper-dir', type=Path, help='separately extracted guest-tools artifact directory')
    parser.add_argument('--helper-manifest', help='independently recorded guest-tools SHA256SUMS digest')
    args = parser.parse_args(argv)
    try:
        sharing = verify_candidate(args.qemu_dir, args.manifest, args.variant, args.require_sharing,
                                   args.helper_dir, args.helper_manifest, runtime_only=args.runtime_only)
    except Blocked as error:
        print(f'BLOCKED: {error}', file=sys.stderr)
        return 1
    except FileNotFoundError:
        print('BLOCKED: staged directory or input missing; check artifact extraction', file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print('BLOCKED: could not read a staged local package; check layout and access', file=sys.stderr)
        return 1
    profiler = 'present' if args.variant == PROFILE else 'absent as expected'
    host = 'present' if sharing else 'not established (optional)'
    helper = 'pinned with current markers' if args.helper_dir else 'not checked (optional)'
    layout = 'local runtime' if args.runtime_only else 'workflow bundle'
    print(f'PASS: {args.variant} {layout} pin, complete EXE/DLL inventory, hashes, ARM64 headers and desktop markers')
    print(f'NCM DNS timing markers present; WHPX profiler markers {profiler}.')
    print(f'Host sharing markers {host}; guest helper {helper}.')
    print('Static checks only; no functionality, boot, runtime compatibility or upgrade validation.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
