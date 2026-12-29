"""Build and run the offline NCM receive fixture without a QEMU build."""
import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

TOOLS = Path(__file__).resolve().parent


def receive_source():
    # Extract whole top-level definitions, not a range that can silently lose
    # a hook or pick up an unrelated one. Fail on changes to the source shape.
    filename = 'qemu_usb_ncm.inc'
    source = (TOOLS / filename).read_text(encoding='ascii')
    definitions = [('typedef struct MorphNcm {', '} MorphNcm;')]
    definitions += [(signature + '\n{', '}') for signature in (
        'static void mn_reset(USBDevice *dev)',
        'static void mn_interface(USBDevice *dev, int iface, int old, int alt)',
        'static void mn_control(USBDevice *dev, USBPacket *p, int request,\n'
        '                       int value, int index, int length, uint8_t *data)',
        'static size_t mn_mps(MorphNcm *n)',
        'static ssize_t mn_receive(NetClientState *nc, const uint8_t *buf, size_t size)',
        'static void mn_bulk_in(MorphNcm *n, USBPacket *p)',
    )]
    for start, end in definitions:
        body = r'(?:[ \t][^\n]*\n|[a-zA-Z_][a-zA-Z_0-9]*:\n|\n)*'
        pattern = '^' + re.escape(start) + '\n' + body + re.escape(end) + '$'
        matches = list(re.finditer(pattern, source, re.MULTILINE))
        if len(matches) != 1:
            raise ValueError(f'{filename}: expected one complete definition for {start.splitlines()[0]}')
        match, = matches
        line = source.count('\n', 0, match.start()) + 1
        yield f'#line {line} "{filename}"\n{match[0]}\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cc', default=os.environ.get('CC') or shutil.which('clang') or shutil.which('cc'))
    args = parser.parse_args()
    compiler = shutil.which(args.cc) if args.cc else None
    if not compiler:
        parser.error('no C compiler found; pass --cc')
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / 'ncm_receive_source.h').write_text(''.join(receive_source()), encoding='ascii')
        exe = work / ('ncm_receive.exe' if os.name == 'nt' else 'ncm_receive')
        subprocess.run([Path(compiler).resolve(), '-std=c11', '-Wall', '-Wextra', '-Werror',
                        '-Wno-unused-parameter', '-I', work, TOOLS / 'test_ncm_receive.c', '-o', exe],
                       check=True, timeout=30)
        try:
            subprocess.run([exe], check=True, timeout=5)
        finally:
            # Windows may still have the executable mapped briefly after exit.
            # Retry only this fixture's file; keep persistent errors visible.
            if os.name == 'nt':
                for attempt in range(6):
                    try:
                        exe.unlink(missing_ok=True)
                        break
                    except PermissionError:
                        if attempt == 5:
                            raise
                        time.sleep(.025 * 2**attempt)


if __name__ == '__main__':
    main()
