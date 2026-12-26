"""Offline GOP checks; set MORPH_EDK2_SOURCE to also check pinned EDK2 sources."""
import hashlib
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

import patch_ramfb_modes as modes

RAMFB = Path('OvmfPkg/QemuRamfbDxe/QemuRamfb.c')
DISPLAY_PCDS = Path('OvmfPkg/Include/Dsc/OvmfDisplayPcds.dsc.inc')
BASE_MODES = [(640, 480), (800, 600), (1024, 768)]
WIDE_MODES = BASE_MODES + [(1280, 720), (1280, 800), (1600, 900), (1920, 1080)]
STARTUP = 'QemuRamfbGraphicsOutputSetMode (&mQemuRamfbGraphicsOutput, 1);'
FIXTURE = (b'STATIC EFI_GRAPHICS_OUTPUT_MODE_INFORMATION mQemuRamfbModeInfo[] = {\n'
           b'  {0, 640, 480}, {0, 800, 600}, {0, 1024,\n    768,  // VerticalResolution\n  }\n};\n'
           + STARTUP.encode('ascii') + b'\n')


def mode_table(source):
    table = source.split('mQemuRamfbModeInfo[] = {', 1)[1].split('\n};', 1)[0]
    entries = re.sub(r'//[^\n]*', '', table)
    return [(int(w), int(h)) for w, h in re.findall(r'\{\s*0,\s*(\d+),\s*(\d+),?\s*\}', entries)]


class RamfbModesTests(unittest.TestCase):
    def test_preserves_order_startup_and_line_endings(self):
        for newline in (b'\n', b'\r\n'):
            with self.subTest(newline=newline), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / RAMFB
                path.parent.mkdir(parents=True)
                initial = FIXTURE.replace(b'\n', newline)
                path.write_bytes(initial)
                with patch.object(modes, 'SOURCE', hashlib.sha256(FIXTURE).hexdigest()):
                    modes.patch(tmp)
                    result = path.read_bytes()
                    with self.assertRaisesRegex(ValueError, 'already patched'):
                        modes.patch(tmp)
                    self.assertEqual(path.read_bytes(), result)
                self.assertNotIn(b'\n', result.replace(newline, b''))
                self.assertNotIn(b'\r', result.replace(newline, b''))
                before, after = initial.split(newline + b'};')
                self.assertTrue(result.startswith(before + b',{'))
                self.assertTrue(result.endswith(newline + b'};' + after))
                self.assertEqual(mode_table(result.decode('ascii').replace('\r\n', '\n')), WIDE_MODES)

    def test_rejects_bad_source_or_anchor_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / RAMFB
            path.parent.mkdir(parents=True)
            path.write_bytes(FIXTURE)
            with self.assertRaisesRegex(ValueError, 'Unexpected or already patched'):
                modes.patch(tmp)
            self.assertEqual(path.read_bytes(), FIXTURE)
            no_anchor = FIXTURE.replace(b'// VerticalResolution', b'// Unexpected')
            path.write_bytes(no_anchor)
            with patch.object(modes, 'SOURCE', hashlib.sha256(no_anchor).hexdigest()):
                with self.assertRaisesRegex(ValueError, 'Unexpected GOP mode table'):
                    modes.patch(tmp)
            self.assertEqual(path.read_bytes(), no_anchor)

    @unittest.skipUnless(os.environ.get('MORPH_EDK2_SOURCE'), 'set MORPH_EDK2_SOURCE for pinned-source checks')
    def test_pinned_console_selection_and_framebuffer(self):
        root = Path(os.environ['MORPH_EDK2_SOURCE'])
        flat = (root / RAMFB.name).is_file()

        def source(path):
            path = Path(path)
            return root / (path.name if flat else path)

        dsc = source('ArmVirtPkg/ArmVirtQemu.dsc').read_text(encoding='utf-8')
        self.assertIn(f'!include {DISPLAY_PCDS.as_posix()}\n', dsc)
        pcds = dict(re.findall(r'^  gEfiMdeModulePkgTokenSpaceGuid\.(\w+)\|(\d+)$',
                               source(DISPLAY_PCDS).read_text(encoding='utf-8'), re.MULTILINE))
        preferred = (int(pcds['PcdVideoHorizontalResolution']), int(pcds['PcdVideoVerticalResolution']))
        self.assertEqual(preferred, (1280, 800))
        self.assertEqual(preferred, (int(pcds['PcdSetupVideoHorizontalResolution']),
                                     int(pcds['PcdSetupVideoVerticalResolution'])))

        console_path = source('MdeModulePkg/Universal/Console/GraphicsConsoleDxe/GraphicsConsole.c')
        console = console_path.read_text(encoding='utf-8')
        self.assertIn('PcdGet32 (PcdVideoHorizontalResolution)', console)
        self.assertIn('PcdGet32 (PcdVideoVerticalResolution)', console)
        self.assertRegex(console, r'HorizontalResolution = 800;\s+VerticalResolution\s+= 600;\s+'
                                  r'Status\s+= CheckModeSupported')
        self.assertRegex(console, r'\(Info->HorizontalResolution == HorizontalResolution\) &&\s+'
                                  r'\(Info->VerticalResolution == VerticalResolution\)')
        self.assertIn('Status = GraphicsOutput->SetMode (GraphicsOutput, ModeNumber);', console)

        raw = source(RAMFB).read_bytes()
        original = raw.replace(b'\r\n', b'\n').decode('utf-8')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / RAMFB
            path.parent.mkdir(parents=True)
            path.write_bytes(raw)
            modes.patch(tmp)
            wide = path.read_text(encoding='utf-8')

        base, expanded = mode_table(original), mode_table(wide)
        self.assertEqual(base, BASE_MODES)
        self.assertEqual(expanded, WIDE_MODES)
        self.assertIn(STARTUP, wide)
        self.assertEqual(expanded[1], (800, 600))
        self.assertNotIn(preferred, base)  # Upstream console must try 800x600 instead.
        self.assertEqual(expanded.index(preferred), 4)

        self.assertIn('ARRAY_SIZE (mQemuRamfbModeInfo),', wide)  # GOP MaxMode
        bpp = int(re.search(r'^#define RAMFB_BPP\s+(\d+)$', wide, re.MULTILINE)[1])
        self.assertEqual(bpp, 4)
        self.assertIn('ModeInfo->HorizontalResolution * RAMFB_BPP', wide)
        self.assertIn('Index < ARRAY_SIZE (mQemuRamfbModeInfo)', wide)
        self.assertRegex(wide, r'FbSize = RAMFB_BPP \*\s+'
                         r'mQemuRamfbModeInfo\[Index\]\.HorizontalResolution \*\s+'
                         r'mQemuRamfbModeInfo\[Index\]\.VerticalResolution;\s+'
                         r'if \(MaxFbSize < FbSize\) \{\s+MaxFbSize = FbSize;')
        self.assertIn('EFI_SIZE_TO_PAGES (MaxFbSize)', wide)
        self.assertIn('AllocateReservedPages (Pages)', wide)
        self.assertEqual(preferred[0] * bpp, 5120)
        for entries, expected_pages in ((base, 768), (expanded, 2025)):
            max_bytes = max(w * h * bpp for w, h in entries)
            self.assertEqual((max_bytes + 4095) // 4096, expected_pages)
