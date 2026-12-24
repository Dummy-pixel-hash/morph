"""Evidence for one explicitly approved system-engine transition, not a VM snapshot.

The binding stays in the exact MORPH-TPM-1 format verified by the Rust launcher.
Only the manifest line may differ from the reviewed Setup identity.
"""
import hashlib
import json
from pathlib import Path
import re

from enroll_lab_keys import CODE, ENROLLED
from tpm_state_lab import plain
from verify_qemu_tpm import fixture_key


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def pin(value):
    require(isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value), 'Invalid engine SHA256 pin')
    return value


def change_manifest(binding, worker, old, new):
    """Never rebuild disk/flash IDs from whatever files happen to be present."""
    require(pin(old) != pin(new), 'Source and target engines are identical')
    key = fixture_key(binding.decode('ascii'), pin(worker), old, dynamic=True)
    changed = binding.replace(b'\nmanifest=' + old.encode() + b'\n', b'\nmanifest=' + new.encode() + b'\n', 1)
    require(fixture_key(changed.decode('ascii'), worker, new, dynamic=True) == key,
            'Engine transition changed the TPM identity')
    return changed


def encode(record):
    return (json.dumps(record, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode('ascii')


def receipt_path(vm, receipt):
    return Path(vm)/'engine-history'/(pin(receipt) + '.json')


def recovery_path(vm, original_digest):
    return Path(vm)/'engine-history'/(pin(original_digest) + '.binding')


def load_receipt(vm, receipt):
    path = receipt_path(vm, receipt)
    plain(path.parent, True)
    plain(path, False)
    with path.open('rb') as source:
        data = source.read(8193)
    require(len(data) <= 8192 and digest(data) == receipt, 'Missing or altered engine receipt')
    record = json.loads(data)
    require(isinstance(record, dict) and record.get('schema') == 'MORPH-ENGINE-1'
            and encode(record) == data, 'Unexpected engine receipt format')
    return record


def reviewed_identity(vm, current, manifest, worker, launcher, evidence, receipt):
    """Return the original handoff identity only after proving the exact transition."""
    record = load_receipt(vm, receipt)
    require(record.get('vm') == vm.name and record.get('action') == 'upgrade'
            and record.get('worker') == worker and record.get('code') == CODE
            and record.get('template') == ENROLLED and record.get('handoff') == digest(evidence)
            and record.get('target_manifest') == manifest and record.get('target_launcher') == launcher
            and record.get('target_binding') == digest(current),
            'Engine receipt does not match this boot')
    original = change_manifest(current, worker, manifest, record.get('source_manifest'))
    setup = json.loads(evidence)
    require(isinstance(setup, dict) and setup.get('storage_guard_verified') is True
            and record.get('source_binding') == digest(original)
            and record.get('source_launcher') == pin(setup.get('launcher_sha256'))
            and setup.get('vm_binding_sha256') == digest(original),
            'Engine receipt does not match the original Setup launcher or devices')
    backup = recovery_path(vm, digest(original))
    plain(backup, False)
    with backup.open('rb') as source:
        require(source.read(513) == original, 'Original engine recovery record mismatch')
    return digest(original)
