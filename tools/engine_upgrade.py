"""Preview or explicitly apply a one-hop, offline MORPH system engine change.

No QEMU, launcher, worker or guest execution. Does not copy, restore, or
rewrite any disk, NVRAM or TPM checkpoint. See docs/engine-upgrade.md.
"""
import argparse
from contextlib import contextmanager, ExitStack
import ctypes as ct
from ctypes import wintypes as w
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import uuid

from engine_transition import (CODE, ENROLLED, change_manifest, digest, encode,
                               load_receipt, pin, plain, receipt_path, recovery_path,
                               require, reviewed_identity)
from enroll_lab_keys import verify_image
from system_boot_lab import CAPACITY, check_handoff, required_free_bytes, sha
from tpm_state_lab import api, check
from verify_dynamic_nvme import verify_guard_package
from verify_qemu_tpm import arm64, fixture_key, worker_digest


class FileInfo(ct.Structure):
    _fields_ = [('attributes', w.DWORD), ('created', w.FILETIME), ('access', w.FILETIME),
                ('modified', w.FILETIME), ('volume', w.DWORD), ('size_high', w.DWORD),
                ('size_low', w.DWORD), ('links', w.DWORD), ('index_high', w.DWORD),
                ('index_low', w.DWORD)]


class StandardInfo(ct.Structure):
    _fields_ = [('allocation', ct.c_int64), ('size', ct.c_int64), ('links', w.DWORD),
                ('delete_pending', ct.c_ubyte), ('directory', ct.c_ubyte)]


@contextmanager
def locked_file(path, *, lease=False):
    """Existing files only. No write access, no traversal of the final reparse point."""
    kernel = ct.WinDLL('kernel32', use_last_error=True)
    create = api(kernel, 'CreateFileW', [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID,
                                        w.DWORD, w.DWORD, w.HANDLE], w.HANDLE)
    close = api(kernel, 'CloseHandle', [w.HANDLE])
    info = api(kernel, 'GetFileInformationByHandle', [w.HANDLE, ct.POINTER(FileInfo)])
    standard = api(kernel, 'GetFileInformationByHandleEx', [w.HANDLE, ct.c_int, w.LPVOID, w.DWORD])
    handle = create(str(path), 0x80000000, 0 if lease else 1, None, 3, 0x00200000, None)
    check(handle != w.HANDLE(-1).value)
    try:
        file = FileInfo()
        sizes = StandardInfo()
        check(info(handle, ct.byref(file)))
        check(standard(handle, 1, ct.byref(sizes), ct.sizeof(sizes)))
        require(not sizes.directory and not sizes.delete_pending and sizes.links == file.links == 1
                and not file.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT,
                'Expected a plain single-link state file')
        if lease:
            require(sizes.size == 0, 'Unexpected lock contents')
        identity = f'{file.volume:08x}:{file.index_high:08x}{file.index_low:08x}'
        modified = (file.modified.dwHighDateTime << 32) | file.modified.dwLowDateTime
        yield identity, sizes, file.attributes, modified
    finally:
        check(close(handle))


def read_small(path, limit=512):
    plain(path, False)
    with path.open('rb') as src:
        value = src.read(limit + 1)
    require(0 < len(value) <= limit, 'Unexpected metadata length')
    return value


def package(exe, manifest):
    require(exe.name == 'qemu-system-aarch64.exe', 'Unexpected engine executable')
    plain(exe.parent, True)
    read_small(exe.parent/'SHA256SUMS', 128 * 1024)
    verify_guard_package(exe.parent, pin(manifest))
    for path in exe.parent.iterdir():
        if path.suffix.lower() in ('.dll', '.exe'):
            item = path.lstat()
            require(stat.S_ISREG(item.st_mode) and item.st_nlink == 1
                    and not item.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT,
                    'Unexpected executable package entry')
            arm64(path)


def verify_artifacts(a):
    require(pin(a.original_manifest) != pin(a.new_manifest), 'Engine manifests must differ')
    # A broken candidate must not prevent an explicitly approved return to the
    # retained, verified engine. Rollback still checks its pins in the receipt.
    packages = [(a.original_launcher, a.original_pin, a.original_qemu, a.original_manifest)]
    if not a.rollback:
        packages.append((a.new_launcher, a.new_pin, a.new_qemu, a.new_manifest))
    for launcher, expected, exe, manifest in packages:
        require(launcher.name == 'morph.exe' and sha(launcher) == pin(expected), 'Launcher pin mismatch')
        arm64(launcher)
        package(exe, manifest)
    require(worker_digest(a.worker) == pin(a.worker_pin), 'TPM worker pin mismatch')
    arm64(a.worker)
    verify_image(a.firmware, CODE)
    verify_image(a.vars, ENROLLED)


def managed_vm(name):
    require(os.name == 'nt' and sys.version_info >= (3, 13), 'Use Windows Python 3.13+')
    require(re.fullmatch(r'win11-lab-[a-z0-9-]{1,32}', name), 'Expected a managed system VM name')
    root = Path(os.environ['LOCALAPPDATA'])/'MORPH'/'vms'/name
    require(root.is_absolute() and re.fullmatch('[A-Za-z]:', root.drive) and '..' not in root.parts,
            'A local managed VM is required')
    for parent in (root, *root.parents):
        plain(parent, True)
    kernel = ct.WinDLL('kernel32', use_last_error=True)
    get_type = api(kernel, 'GetDriveTypeW', [w.LPCWSTR], w.UINT)
    volume = api(kernel, 'GetVolumeInformationW', [w.LPCWSTR, w.LPWSTR, w.DWORD, w.LPVOID,
                                                   w.LPVOID, w.LPVOID, w.LPWSTR, w.DWORD])
    filesystem = ct.create_unicode_buffer(32)
    check(volume(root.anchor, None, 0, None, None, None, filesystem, len(filesystem)))
    require(get_type(root.anchor) == 3 and filesystem.value == 'NTFS', 'Expected fixed NTFS storage')
    return root


def device_evidence(vm, binding, disk, flash):
    disk_id, sizes, attributes, modified = disk
    flash_id, flash_sizes, flash_attrs, _ = flash
    forbidden = stat.FILE_ATTRIBUTE_COMPRESSED | stat.FILE_ATTRIBUTE_ENCRYPTED
    sparse = stat.FILE_ATTRIBUTE_SPARSE_FILE
    require(sizes.size == CAPACITY and 0 < sizes.allocation <= CAPACITY
            and attributes & (sparse | forbidden) == sparse, 'Expected populated sparse system disk')
    require(flash_sizes.size == 64 << 20 and not flash_attrs & (sparse | forbidden),
            'Unexpected NVRAM file')
    expected = f'disk={disk_id}:{CAPACITY}\nflash={flash_id}:{64 << 20}\n'.encode('ascii')
    require(binding.endswith(expected), 'TPM binding does not match live disk and flash')
    require(read_small(vm/'dynamic.identity') ==
            f'MORPH-NTFS-1\nbytes={CAPACITY}\nfile={disk_id}\n'.encode('ascii'), 'Disk identity mismatch')
    require(read_small(vm/'experimental-vars.identity') ==
            f'MORPH-PFLASH-1\ncode={CODE}\ntemplate={ENROLLED}\n'.encode('ascii'), 'Firmware pair mismatch')
    require(shutil.disk_usage(vm).free >= required_free_bytes(sizes.allocation), 'Insufficient storage headroom')
    return sizes.allocation, modified


def prepare(a, vm, binding, evidence, state):
    """Bind approval to the exact reviewed source, destination and offline state."""
    rollback = a.rollback is not None
    old, new = a.original_manifest, a.new_manifest
    if rollback:
        original = reviewed_identity(vm, binding, new, a.worker_pin, a.new_pin, evidence, a.rollback)
        upgrade = load_receipt(vm, a.rollback)
        require(upgrade['source_manifest'] == old, 'Wrong rollback engine')
        changed = change_manifest(binding, a.worker_pin, new, old)
        require(original == digest(changed), 'Original binding not recovered')
    else:
        original = digest(binding)
        changed = change_manifest(binding, a.worker_pin, old, new)
    handoff = json.loads(evidence)
    check_handoff(handoff, original)
    require(handoff.get('launcher_sha256') == a.original_pin and handoff.get('storage_guard_verified') is True,
            'Original guarded Setup launcher or evidence mismatch')
    record = dict(schema='MORPH-ENGINE-1', vm=vm.name, action='rollback' if rollback else 'upgrade',
                  source_manifest=new if rollback else old, target_manifest=old if rollback else new,
                  source_launcher=a.new_pin if rollback else a.original_pin,
                  target_launcher=a.original_pin if rollback else a.new_pin,
                  source_binding=digest(binding), target_binding=digest(changed),
                  worker=a.worker_pin, code=CODE, template=ENROLLED, handoff=digest(evidence),
                  rollback_of=a.rollback, **state)
    return encode(record), changed


def write_new(path, data):
    with path.open('xb') as out:
        require(out.write(data) == len(data), 'Short transaction write')
        out.flush()
        os.fsync(out.fileno())


def move_file(source, target, *, replace=False):
    move = api(ct.WinDLL('kernel32', use_last_error=True), 'MoveFileExW',
               [w.LPCWSTR, w.LPCWSTR, w.DWORD])
    check(move(str(source), str(target), 0x8 | int(replace)))  # WRITE_THROUGH, optional REPLACE_EXISTING


def publish(vm, current, changed, record, approval):
    require(digest(record) == pin(approval), 'Plan changed or wrong approval; no engine switch')
    plan = json.loads(record)
    require(plan['source_binding'] == digest(current) and plan['target_binding'] == digest(changed),
            'Unexpected binding bytes for approved engine plan')
    target = vm/'tpm.identity'
    require(read_small(target) == current, 'Binding changed before commit')
    history = vm/'engine-history'
    history.mkdir(mode=0o700, exist_ok=True)
    plain(history, True)
    # Publish recovery evidence first. A crash here leaves the original engine
    # active. Retrying is safe only for byte-identical durable evidence.
    for path, data in ((recovery_path(vm, digest(current)), current),
                       (receipt_path(vm, approval), record)):
        if not os.path.lexists(path):
            pending = history/(uuid.uuid4().hex + '.pending')
            write_new(pending, data)
            move_file(pending, path)
        require(read_small(path, 8192) == data, 'Conflicting engine history; refusing to overwrite')
    stage = history/(uuid.uuid4().hex + '.pending')
    write_new(stage, changed)
    require(read_small(stage) == changed and read_small(target) == current,
            'Invalid stage or binding changed during commit')
    # One same-volume metadata switch. No VM-state file or package is moved.
    move_file(stage, target, replace=True)
    require(read_small(target) == changed, 'Commit readback failed; stop and inspect engine history')


def run(a):
    vm = managed_vm(a.vm)
    verify_artifacts(a)
    require(a.handoff.name == 'result.json', 'Expected original Setup result.json')
    evidence = read_small(a.handoff, 65536)
    with ExitStack() as stack:
        stack.enter_context(locked_file(vm/'.morph.lock', lease=True))
        binding = read_small(vm/'tpm.identity')
        key = fixture_key(binding.decode('ascii'), a.worker_pin,
                          a.new_manifest if a.rollback else a.original_manifest, dynamic=True)
        state_dir = vm/key.hex
        plain(state_dir, True)
        stack.enter_context(locked_file(state_dir/'writer.lock', lease=True))
        sealed = state_dir/'permanent.dpapi'
        plain(sealed, False)
        for path in (sealed, vm/'experimental-vars.identity', vm/'dynamic.identity'):
            stack.enter_context(locked_file(path))
        disk = stack.enter_context(locked_file(vm/'disk.raw'))
        flash = stack.enter_context(locked_file(vm/'experimental-vars.fd'))
        allocated, modified = device_evidence(vm, binding, disk, flash)
        # Binding file ID changes at every commit, including rollback. An old
        # approval cannot be replayed after a round trip through the same pins.
        with locked_file(vm/'tpm.identity') as identity:
            marker = identity[0]
        state = dict(binding_file=marker, allocated=allocated, disk_modified=modified,
                     nvram=sha(vm/'experimental-vars.fd'), sealed=sha(sealed))
        record, changed = prepare(a, vm, binding, evidence, state)
        token = digest(record)
        if not a.approve:
            print('Read-only', 'rollback' if a.rollback else 'upgrade', 'plan:', vm.name)
            print('Allocated disk bytes:', allocated)
            print('Source manifest:', json.loads(record)['source_manifest'])
            print('Target manifest:', json.loads(record)['target_manifest'])
            print('Approval digest:', token)
            return
        publish(vm, binding, changed, record, a.approve)
        print('Engine binding committed. No VM started. Receipt:', token)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--vm', required=True, help='Managed win11-lab-* name, not a path')
    for name in ('original-launcher', 'original-qemu', 'new-launcher', 'new-qemu', 'worker',
                 'firmware', 'vars', 'handoff'):
        parser.add_argument('--' + name, type=Path, required=True)
    for name in ('original-pin', 'original-manifest', 'new-pin', 'new-manifest', 'worker-pin'):
        parser.add_argument('--' + name, type=pin, required=True)
    parser.add_argument('--rollback', type=pin, help='Reverse the specified prior upgrade receipt')
    parser.add_argument('--approve', type=pin, help='Commit only the exact digest from the read-only plan')
    run(parser.parse_args())
