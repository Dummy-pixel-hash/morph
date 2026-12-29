"""One bounded, offline display check. No QEMU, WHPX, guest or screenshots."""
import argparse
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def run(label, *cmd, timeout=30):
    try:
        result = subprocess.run(cmd, cwd=ROOT, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors='replace', timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SystemExit(f'{label}: {exc}') from exc
    if result.returncode:
        raise SystemExit(f'{label} failed ({result.returncode}):\n{result.stdout[-1800:]}')
    return result.stdout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--native-only', action='store_true', help='Only build and run native C tests')
    args = parser.parse_args()
    if os.name != 'nt':
        parser.error('Requires Windows with clang and GLib development files')
    sdk = ROOT/'target/tpm-lab/qsdk/clangarm64/bin'
    if (sdk/'clang.exe').is_file() and (sdk/'pkgconf.exe').is_file():
        os.environ['PATH'] = str(sdk) + os.pathsep + os.environ['PATH']
    clang = shutil.which('clang')
    pkgconf = shutil.which('pkgconf') or shutil.which('pkg-config')
    if not clang or not pkgconf:
        parser.error('Put clang and pkgconf from the same Windows SDK on PATH')
    flags = shlex.split(run('GLib flags', pkgconf, '--cflags', '--libs', 'glib-2.0'))
    with tempfile.TemporaryDirectory(prefix='morph-display-') as directory:
        hid = ['-lhid', '-lcfgmgr32', '-ladvapi32']
        for name, extra in [('morph_frame', []), ('ramfb_view', flags), ('clipboard', []),
                            ('clip_guest', hid), ('clip_control', hid)]:
            exe = Path(directory)/f'{name}.exe'
            run(f'compile {name}', clang, '-Wall', '-Wextra', '-Werror',
                f'tools/test_{name}.c', *extra, '-lgdi32', '-luser32', '-o', exe)
            print(run(name, exe, timeout=15).strip().splitlines()[-1], flush=True)
            if name == 'ramfb_view':
                print(run('paste', exe, '--paste-only', timeout=15).strip(), flush=True)
    if not args.native_only:
        output = run('controller', sys.executable, '-B', '-m', 'unittest', 'discover',
                     '-s', 'tools', '-p', 'test_system*.py')
        print('PASS: controller and profiling:', next(line for line in output.splitlines() if line.startswith('Ran ')))
        output = run('launcher', 'cargo', 'test', '--locked', '--offline',
                     'native_view_is_explicit_and_disk_only', timeout=90)
        if '1 passed; 0 failed' not in output:
            raise SystemExit('Expected one disk-only launcher test to run')
        print('PASS: disk-only launcher selection')


if __name__ == '__main__':
    main()
