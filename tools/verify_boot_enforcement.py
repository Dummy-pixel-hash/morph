"""Bounded, offline A/B test of unsigned ARM64 EFI boot on the pinned lab pair.

Use only after other VMs exit. No host mounts or guest network. Optional
read-only local Windows ISO for a positive firmware launch check; no input.
"""
import argparse
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import time

from bounded_disk_lab import verify_package
from enroll_lab_keys import CODE, ENROLLED, VARS, MIB, require, verify_image
from firmware_probe import available_mib

MARKER = b'MORPH UNSIGNED CONTROL RAN'
REJECTION = re.compile(rb'BdsDxe: failed to load Boot[0-9A-F]{4}[^\r\n]*USB[^\r\n]*: '
                       rb'(?:Security Violation|Access Denied -- rejected probably by Secure Boot)(?:\r?\n|$)', re.I)
STARTED = re.compile(rb'BdsDxe: starting Boot[0-9A-F]{4}[^\r\n]*USB', re.I)


def build(msvc, folder):
    source = Path(__file__).resolve().with_name('unsigned_lab.c')
    for cmd in ([msvc/'cl.exe', '/nologo', '/c', '/O1', '/GS-', '/Zl', '/W4', '/WX', source],
                [msvc/'link.exe', '/nologo', '/nodefaultlib', '/subsystem:efi_application',
                 '/entry:EfiMain', '/machine:arm64', '/fixed:no', '/out:bootaa64.efi', 'unsigned_lab.obj']):
        subprocess.run(cmd, cwd=folder, check=True, stdin=subprocess.DEVNULL, timeout=25,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    image = (folder/'bootaa64.efi').read_bytes()
    require(256 <= len(image) <= 64*1024 and image[:2] == b'MZ', 'Unexpected control image')
    pe = struct.unpack_from('<I', image, 60)[0]
    opt = pe + 24
    require(image[pe:pe+6] == b'PE\0\0\x64\xaa' and image[opt:opt+2] == b'\x0b\x02' and
            image[opt+68:opt+70] == b'\x0a\0' and image[opt+144:opt+152] == bytes(8),
            'Control must be unsigned ARM64 EFI PE32+')
    return image


def read_signed(path, digest):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and 512 <= info.st_size <= 6*MIB and
            not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT and
            path.suffix.lower() == '.efi', 'Expected regular ARM64 EFI file')
    image = path.read_bytes()
    require(hashlib.sha256(image).hexdigest() == digest and image[:2] == b'MZ', 'EFI pin mismatch')
    pe = struct.unpack_from('<I', image, 60)[0]
    opt = pe + 24
    require(image[pe:pe+6] == b'PE\0\0\x64\xaa' and image[opt:opt+2] == b'\x0b\x02' and
            image[opt+68:opt+70] == b'\x0a\0', 'Expected ARM64 EFI application')
    off, length = struct.unpack_from('<II', image, opt + 144)
    require(off >= opt + 152 and length >= 8 and off + length <= len(image), 'Missing signature table')
    # Structural check only; firmware must actually accept the signature.
    return image


def make_media(image):
    # Fixed 8 MiB FAT16 removable media: EFI/BOOT/BOOTAA64.EFI only.
    require(0 < len(image) <= 6*MIB, 'Invalid EFI file length')
    data = bytearray(8*MIB)
    data[:11] = b'\xeb\x3c\x90MORPH   '
    struct.pack_into('<HBHBHHBHHHII', data, 11, 512, 1, 1, 2, 512, 16384, 0xf8, 64, 32, 16, 0, 0)
    data[36:62] = b'\x80\0\x29LAB1NO NAME    FAT16   '
    data[510:512] = b'\x55\xaa'
    last = 3 + (len(image) + 511) // 512
    for sector in (1, 65):
        start = sector * 512
        struct.pack_into('<4H', data, start, 0xfff8, 0xffff, 0xffff, 0xffff)
        for i in range(4, last + 1):
            struct.pack_into('<H', data, start+i*2, i+1 if i < last else 0xffff)

    def entry(sector, index, name, cluster, size=0):
        pos = sector * 512 + index * 32
        struct.pack_into('<11sB14xHI', data, pos, name, 0x20 if size else 0x10, cluster, size)

    entry(129, 0, b'EFI        ', 2)
    for sector, parent in [(161, 0), (162, 2)]:
        entry(sector, 0, b'.          ', sector-159)
        entry(sector, 1, b'..         ', parent)
    entry(161, 2, b'BOOT       ', 3)
    entry(162, 2, b'BOOTAA64EFI', 4, len(image))
    data[163*512:163*512+len(image)] = image
    require(len(data) == 8*MIB, 'FAT image size mismatch')
    return data


def classify(serial, enrolled, positive=False):
    if positive:
        require(enrolled and STARTED.search(serial) and not REJECTION.search(serial) and MARKER not in serial,
                'Enrolled firmware did not reach the EFI start step')
    elif enrolled:
        require(MARKER not in serial and REJECTION.search(serial) and not STARTED.search(serial),
                'Missing explicit USB rejection, or unsigned code started')
    else:
        require(STARTED.search(serial) and MARKER in serial and not REJECTION.search(serial),
                'Unsigned positive control failed')


def trial(qemu, code, template, folder, enrolled, iso=None, signed=False):
    require(available_mib() >= 2560, 'Deferring 256 MiB firmware probe under host memory pressure')
    shutil.copyfile(template, folder/'vars.fd')
    positive = iso is not None or signed
    media = 'control.img'
    if iso is not None:
        info = iso.lstat()
        require(enrolled and iso.suffix.lower() == '.iso' and stat.S_ISREG(info.st_mode) and
                not info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT and
                iso.resolve().drive.endswith(':'), 'Expected a local installer file')
        media = str(iso.resolve()).replace(',', ',,') + ',media=cdrom'
    args = [qemu, '-nodefaults', '-no-user-config', '-display', 'none', '-no-reboot',
            '-machine', 'virt,gic-version=3,msi=gicv2m,acpi=on,highmem=off', '-accel', 'tcg',
            '-cpu', 'max', '-m', '256M', '-smp', '1', '-nic', 'none', '-monitor', 'none',
            '-serial', 'file:serial.log', '-drive', 'if=pflash,format=raw,readonly=on,file=' +
            str(code).replace(',', ',,'), '-drive', 'if=pflash,format=raw,file=vars.fd',
            '-device', 'nec-usb-xhci', '-drive', 'if=none,format=raw,readonly=on,id=lab,file=' + media,
            '-device', 'usb-storage,drive=lab,bootindex=1']
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith('MORPH_EXPERIMENTAL_')}
    serial = folder/'serial.log'
    flags = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
    with subprocess.Popen(args, cwd=folder, env=env, creationflags=flags, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as child:
        try:
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                if child.poll() is not None:
                    raise RuntimeError('Unexpected QEMU exit: ' + child.stderr.read(400).decode(errors='replace'))
                require(available_mib() >= 1792, 'Stopping firmware probe: low host memory')
                if serial.is_file():
                    require(serial.stat().st_size <= MIB, 'Serial limit exceeded')
                    text = serial.read_bytes()
                    if MARKER in text or REJECTION.search(text) or (positive and STARTED.search(text)):
                        break
                time.sleep(0.25)
        finally:
            # No writable guest disk or persistent state; discard this process and its private vars.
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
    with serial.open('rb') as stream:
        text = stream.read(MIB + 1)
    require(len(text) <= MIB, 'Serial limit exceeded')
    for line in text.splitlines():
        if b'BdsDxe:' in line or MARKER in line:
            print(ascii(line[:240]))
    classify(text, enrolled, positive)
    if positive:
        print('PASS: firmware accepted EFI load and attempted start; not evidence of a bootable OS')
    else:
        print('PASS: unsigned control ' + ('rejected' if enrolled else 'executed'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('package', 'firmware', 'enrolled', 'msvc'):
        parser.add_argument(name, type=Path)
    parser.add_argument('--iso', type=Path, help='Optional positive control; no key is sent')
    parser.add_argument('--signed-efi', nargs=2, metavar=('LOCAL_EFI', 'SHA256'),
                        help='Additional standalone positive control, not installation media')
    args = parser.parse_args()
    package = args.package.resolve(strict=True)
    verify_package(package)
    code = args.firmware.resolve(strict=True)/'edk2-aarch64-code.fd'
    verify_image(code, CODE)
    pristine = code.with_name('edk2-aarch64-vars.fd')
    seeded = args.enrolled / pristine.name
    verify_image(pristine, VARS)
    verify_image(seeded, ENROLLED)
    require(available_mib() >= 2560, 'Insufficient headroom')
    busy = subprocess.check_output(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
        "$ErrorActionPreference='Stop'; Get-Process | Where-Object { $_.ProcessName -match '^(qemu|morph)' } "
        "| Select-Object -ExpandProperty Id"], creationflags=subprocess.CREATE_NO_WINDOW, timeout=12)
    require(not busy.strip(), 'Another QEMU or MORPH process is active')
    with tempfile.TemporaryDirectory(prefix='morph-efi-') as tmp:
        root = Path(tmp)
        require(shutil.disk_usage(root).free > 8400*MIB, 'Insufficient disk reserve')
        control = make_media(build(args.msvc.resolve(strict=True), root))
        for mode, template in [('baseline', pristine), ('enrolled', seeded)]:
            folder = root/mode
            folder.mkdir()
            (folder/'control.img').write_bytes(control)
            trial(package/'qemu-system-aarch64.exe', code, template, folder, mode == 'enrolled')
        if args.signed_efi:
            folder = root/'signed'
            folder.mkdir()
            path, digest = args.signed_efi
            image = read_signed(Path(path), digest)
            (folder/'control.img').write_bytes(make_media(image))
            trial(package/'qemu-system-aarch64.exe', code, seeded, folder, True, signed=True)
        if args.iso:
            folder = root/'installer'
            folder.mkdir()
            trial(package/'qemu-system-aarch64.exe', code, seeded, folder, True, args.iso)


if __name__ == '__main__':
    main()
