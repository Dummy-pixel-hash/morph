"""Opt-in only: inline the pinned WHPX dirty check before ARM64 PC writeback."""
import hashlib
from pathlib import Path
import sys
import textwrap

ARM = 'target/arm/whpx/whpx-all.c'
COMMON = 'accel/whpx/whpx-common.c'
ARM_SHA256 = '68e77163543ae97ec44f71bca7e1a7bcdc3e76e21301aaf008626f02bee7199e'
COMMON_SHA256 = 'ef485e29068a7cba2abdfb5ce6151fa2ffc21f5bc82d28862bc5ca0886b36d0a'
CALL = b'            whpx_flush_cpu_state(cpu);\n'


def pinned(path, digest):
    raw = path.read_bytes()
    if hashlib.sha256(raw.replace(b'\r\n', b'\n')).hexdigest() != digest:
        raise ValueError(f'Expected unmodified QEMU 20c0565: {path}')
    return raw


def apply(root):
    path = root / ARM
    arm = pinned(path, ARM_SHA256)
    common = pinned(root / COMMON, COMMON_SHA256).decode('utf-8').replace('\r\n', '\n')
    # Keep the post-device dirty test, including the original slow path.
    body = common.split('void whpx_flush_cpu_state(CPUState *cpu)\n{\n')[1].split('\n}')[0]
    inline = (textwrap.indent(body, ' ' * 8) + '\n').encode('utf-8')
    newline = b'\r\n' if CALL.replace(b'\n', b'\r\n') in arm else b'\n'
    call = CALL.replace(b'\n', newline)
    if arm.count(call) != 1:
        raise ValueError('Unexpected WHPX runtime flush site')
    path.write_bytes(arm.replace(call, inline.replace(b'\n', newline), 1))


if __name__ == '__main__':
    if len(sys.argv) != 2:
        sys.exit('usage: patch_whpx_fastpath.py DISPOSABLE_QEMU_SOURCE')
    apply(Path(sys.argv[1]))
