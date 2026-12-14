"""Build a NEW guest-only EDK2 vars template from pinned public Secure Boot objects.

This is offline factory provisioning for an experiment, not a runtime firmware
update. No private keys, host UEFI APIs, existing VM state or host TPM access.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import struct
import urllib.parse
import urllib.request
import uuid

from inspect_boot_keys import KEYS, STORE_END, inventory

REVISION = '81b51ff1a4bcbba9f61464df6c2d9413b86f687d'
BASE = f'https://raw.githubusercontent.com/microsoft/secureboot_objects/{REVISION}/PreSignedObjects/'
PINS = {
    'PK': ('PK/Certificate/WindowsOEMDevicesPK.der',
           '2f569e8edaf9657dc4951c29598725255c7f821472db71374211fe44d082546f'),
    'KEK': ('KEK/Certificates/microsoft corporation kek 2k ca 2023.der',
            '3cd3f0309edae228767a976dd40d9f4affc4fbd5218f2e8cc3c9dd97e8ac6f9d'),
    'db': ('DB/Certificates/windows uefi ca 2023.der',
           '076f1fea90ac29155ebf77c17682f75f1fdd1be196da302dc8461e350a9ae330'),
    'revoked': ('DBX/Certificates/MicWinProPCA2011_2011-10-19.der',
                'e8e95f0733a55e8bad7be0a1413ee23c51fcea64b3c8fa6a786935fddcc71961'),
    'dbx': ('DBX/dbx_info_msft_latest.json',
            '029fbd1056a5b17c1ef8017ef452996a05ded37ad9dde24503e5a2a3cf9326da'),
}
CODE = '4b9ca1fdae1c803dc205ac4c0319488b4bc652aa66c1db2be9f943755998c0d2'
VARS = 'b3b855c5a80310168051164986855692d1bdb06e67619856177965cd87c6774f'
ENROLLED = '16a4debe6ec04d2714f2b9ea39f1eecdeb30ebd992418d344adff28c8f5325cc'
OWNER = uuid.UUID('77fa9abd-0359-4d32-bd60-28f4e78f784b')
X509 = uuid.UUID('a5c059a1-94e4-4aa7-87b5-ab155c2bf072')
SHA256 = uuid.UUID('c1c41626-504c-4092-aca9-41f936934328')
ENABLE = uuid.UUID('f0a30bc7-af08-4556-99c4-001009c93a44')
CUSTOM = uuid.UUID('c076ec0c-7028-4399-a072-71ee5c448b9f')
MIB = 1024 ** 2


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def fetch(key):
    path, digest = PINS[key]
    with urllib.request.urlopen(BASE + urllib.parse.quote(path), timeout=20) as response:
        data = response.read(MIB)
    require(hashlib.sha256(data).hexdigest() == digest, f'Wrong Microsoft object: {key}')
    return data


def signatures(kind, entries):
    require(entries and all(len(e) == len(entries[0]) and e for e in entries), 'Bad signature sizes')
    size = 16 + len(entries[0])
    data = b''.join(OWNER.bytes_le + entry for entry in entries)
    return kind.bytes_le + struct.pack('<III', 28 + len(data), 0, size) + data


def revocations(info, revoked):
    # Use the firmware provisioning list, not the obsolete KEK 2011 update.
    images = info['images']['aarch64']
    require(len(images) == 26 and all(x['hashType'] == 'SHA256' for x in images), 'Unexpected ARM64 dbx')
    require(len(info['svns']) == 3 and len(info['certificates']) == 1 and
            info['certificates'][0]['value'] == PINS['revoked'][0].split('/')[-1], 'Unexpected revocations')
    hashes = [bytes.fromhex(x['authenticodeHash']) for x in images]
    hashes.extend(bytes.fromhex(x['value']) for x in info['svns'])
    require(len(set(hashes)) == 29 and all(len(h) == 32 for h in hashes), 'Invalid dbx hashes')
    return signatures(SHA256, hashes) + signatures(X509, [revoked])


def variable(name, vendor, value, attributes):
    label = (name + '\0').encode('utf-16le')
    # Initial authenticated variable header, not a time-based update request.
    header = struct.pack('<HBBIQ16sIII16s', 0x55aa, 0x3f, 0, attributes, 0, bytes(16),
                         0, len(label), len(value), vendor.bytes_le)
    entry = header + label + value
    return entry + b'\xff' * (-len(entry) % 4)


def populate(store, payloads):
    require(not any(inventory(store).values()) and store[100:] == b'\xff' * (STORE_END-100),
            'Refusing nonempty variable store')
    records = [variable(name, KEYS[name], payloads[name], 0x27) for name in ('dbx', 'db', 'KEK', 'PK')]
    records += [variable('CustomMode', CUSTOM, b'\0', 3), variable('SecureBootEnable', ENABLE, b'\1', 3)]
    data = b''.join(records)
    require(len(data) <= STORE_END - 100, 'Variable store full')
    result = store[:100] + data + store[100+len(data):]
    require(inventory(result) == {k: len(v) for k, v in payloads.items()}, 'Key inventory mismatch')
    return result


def verify_image(path, digest):
    st = path.lstat()
    require(stat.S_ISREG(st.st_mode) and st.st_size == 64*MIB and
            not getattr(st, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT, 'Invalid flash file')
    with path.open('rb') as src:
        require(hashlib.file_digest(src, 'sha256').hexdigest() == digest, 'Unexpected flash digest')


def provision(firmware, output):
    code = firmware / 'edk2-aarch64-code.fd'
    pristine = firmware / 'edk2-aarch64-vars.fd'
    verify_image(code, CODE)
    verify_image(pristine, VARS)
    require(not output.exists() and shutil.disk_usage(output.parent).free >= (8192 + 64)*MIB,
            'Need a new directory and sufficient free disk space')
    payloads = {key: signatures(X509, [fetch(key)]) for key in ('PK', 'KEK', 'db')}
    payloads['dbx'] = revocations(json.loads(fetch('dbx')), fetch('revoked'))
    output.mkdir(exist_ok=False)
    path = output / 'edk2-aarch64-vars.fd'
    with pristine.open('rb') as src, path.open('xb') as dest:
        dest.write(populate(src.read(STORE_END), payloads))
        shutil.copyfileobj(src, dest, MIB)
        dest.flush()
        os.fsync(dest.fileno())
    verify_image(path, ENROLLED)
    return ENROLLED


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('firmware', type=Path)
    parser.add_argument('output', type=Path, help='New template directory, never an existing VM')
    args = parser.parse_args()
    print('New guest vars SHA256:', provision(args.firmware, args.output))
