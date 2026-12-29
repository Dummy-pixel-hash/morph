"""Offline checks for the one-boot fw_cfg preference, never a VM test."""
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
import unittest

import patch_display_choice as patcher
import verify_display_choice as verifier
from test_verify_wide_firmware import ffs_file, pe_image
from test_verify_wide_firmware_fd import compressed, image, section, volume, wrapper


class DisplayChoiceTests(unittest.TestCase):
    def test_wire_order_matches_launcher_and_manager(self):
        src = Path(__file__).resolve().parents[1]/'src'
        expected = [f'{w}x{h}' for w, h in patcher.SIZES]
        for filename, name in [('main.rs', 'DISPLAY_MODES'), ('manager/options.rs', 'MODES')]:
            text = (src/filename).read_text(encoding='utf-8')
            block = text.split(f'const {name}:', 1)[1].split('];', 1)[0]
            self.assertEqual(re.findall(r'"([0-9]+x[0-9]+)"', block), expected)
        self.assertIn('name=' + patcher.KEY + ',string={code}', (src/'main.rs').read_text(encoding='utf-8'))

    def test_marker_must_be_in_platform_driver_and_table_must_match(self):
        key = patcher.KEY.encode('ascii') + b'\0'
        table = b''.join(struct.pack('<II', *pair) for pair in patcher.SIZES)
        def verify(data, guid=verifier.PLATFORM_GUID):
            main = volume([ffs_file(pe_image(data), guid=guid)], size=2048)
            return verifier.check(image(wrapper(compressed(section(0x17, main)))))
        self.assertEqual(verify(table + key)['selector_modes'], patcher.SIZES)
        for data in (key, table, table + key + key, b'!' + table + key, table[8:] + key):
            with self.assertRaises(ValueError):
                verify(data)
        with self.assertRaises(ValueError):
            verify(table + key, bytes(16))

    @unittest.skipUnless(os.environ.get('MORPH_EDK2_SOURCE'), 'requires pinned platform sources')
    def test_only_dxe_startup_is_overridden(self):
        src = Path(os.environ['MORPH_EDK2_SOURCE'])
        if not (src/'Platform.c').exists():
            src = src/'OvmfPkg/PlatformDxe'
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)/'OvmfPkg/PlatformDxe'
            out.mkdir(parents=True)
            for name in ('Platform.c', 'Platform.inf'):
                shutil.copyfile(src/name, out/name)
            patcher.patch(tmp)
            patched = (out/'Platform.c').read_text(encoding='utf-8')
            original = (src/'Platform.c').read_text(encoding='utf-8')
            self.assertEqual(patched.replace(patcher.selector(), patcher.LOAD).replace(
                '#include <Library/QemuFwCfgLib.h>\n', ''), original)
            self.assertIn('  QemuFwCfgLib\n', (out/'Platform.inf').read_text())
            self.assertIn(patcher.KEY, patched.split('ExecutePlatformConfig (\n', 1)[1])
            with self.assertRaises(ValueError):
                patcher.patch(tmp)

    @unittest.skipUnless(shutil.which('cc') or shutil.which('clang'), 'requires a C compiler')
    def test_generated_c_defaults_and_every_byte(self):
        program = r'''
#include <stdint.h>
#include <stddef.h>
#include <string.h>
#include <assert.h>
#define STATIC static
#define CONST const
#define UINT32 uint32_t
#define UINT8 uint8_t
#define UINTN size_t
#define FIRMWARE_CONFIG_ITEM unsigned
#define RETURN_ERROR(x) (x)
#define EFI_SUCCESS 0
#define PLATFORM_CONFIG_F_GRAPHICS_RESOLUTION 1
#define ARRAY_SIZE(a) (sizeof(a)/sizeof(a[0]))
static int available, missing, reads, stored;
static size_t size;
static unsigned char byte;
static int QemuFwCfgIsAvailable(void) {return available;}
static int QemuFwCfgFindFile(const char *key, unsigned *item, size_t *len) {
    assert(!strcmp(key,"opt/org.morph/DisplayModeV1")); *item = 7; *len = size; return missing;
}
static void QemuFwCfgSelectItem(unsigned item) {assert(item == 7);}
static void QemuFwCfgReadBytes(size_t n, unsigned char *p) {assert(n == 1); ++reads; *p = byte;}
#define PlatformConfigLoad(p,e) (++stored, 42)
static void run(int expected) {
  int Status, OptionalElements = 0;
  struct {unsigned HorizontalResolution, VerticalResolution;} PlatformConfig = {0,0};
  /*selection*/
  assert(reads == (available && !missing && size == 1));
  assert(stored == !expected && Status == (expected ? 0 : 42));
  assert(OptionalElements == !!expected);
  if (expected) {
    assert(PlatformConfig.HorizontalResolution == Modes[expected-1][0]);
    assert(PlatformConfig.VerticalResolution == Modes[expected-1][1]);
  }
}
int main(void) {
  for (int i=0;i<256;i++) for (int j=0;j<12;j++) {
    available = j & 1; missing = (j >> 1) & 1; size = j >> 2; byte = i; stored = reads = 0;
    run(available && !missing && size == 1 && i >= '1' && i <= '7' ? i - '0' : 0);
  }
  return 0;
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)/'selector.c'
            source.write_text(program.replace('/*selection*/', patcher.selector()), encoding='ascii')
            exe = Path(tmp)/'selector.exe'
            subprocess.run([shutil.which('cc') or shutil.which('clang'), '-std=c11', '-Wall', '-Werror',
                            str(source), '-o', str(exe)], check=True, timeout=30)
            subprocess.run([exe], check=True, timeout=5)
