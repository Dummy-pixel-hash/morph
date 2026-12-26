"""Build-only table checks; no firmware, QEMU or Windows guest execution."""
import hashlib
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

import patch_ramfb_modes as modes


class RamfbModesTests(unittest.TestCase):
    def test_preserve_original_modes_and_line_endings(self):
        source = (b'STATIC EFI_GRAPHICS_OUTPUT_MODE_INFORMATION mQemuRamfbModeInfo[] = {\n'
                  b'  {0, 640, 480}, {0, 800, 600}, {0, 1024,\n    768,  // VerticalResolution\n  }\n};\n'
                  b'QemuRamfbGraphicsOutputSetMode (&mQemuRamfbGraphicsOutput, 1);\n')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'OvmfPkg/QemuRamfbDxe/QemuRamfb.c'
            path.parent.mkdir(parents=True)
            for newline in (b'\n', b'\r\n'):
                initial = source.replace(b'\n', newline)
                path.write_bytes(initial)
                with self.assertRaises(ValueError):
                    modes.patch(tmp)
                self.assertEqual(path.read_bytes(), initial)
                with patch.object(modes, 'SOURCE', hashlib.sha256(source).hexdigest()):
                    modes.patch(tmp)
                    with self.assertRaises(ValueError):
                        modes.patch(tmp)
                result = path.read_bytes()
                self.assertNotIn(b'\r\r', result)
                if newline == b'\r\n':
                    self.assertNotIn(b'\n', result.replace(newline, b''))
                before, after = initial.split(newline + b'};')
                self.assertTrue(result.startswith(before + b',{'))
                self.assertTrue(result.endswith(newline + b'};' + after))
                entries = re.findall(rb'\{\s*0,\s*(\d+),\s*(\d+),\s*\}', result)
                self.assertEqual([(int(w), int(h)) for w, h in entries],
                                 [(1280, 720), (1280, 800), (1600, 900), (1920, 1080)])
                self.assertLess(max(w*h*4 for w, h in modes.MODES), 8 << 20)
