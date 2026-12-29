"""Add a one-boot, allowlisted RAMFB preference to the wide ArmVirt build only."""
import hashlib
from pathlib import Path
import sys

from patch_ramfb_modes import MODES

PLATFORM = '2b2b5b3af2011f4233e13cdb1df1dfd77b30d57f7fcd12d805a93e59dce30c4c'
INF = '4b95db3968848c42dc5ac163221a0675cbd75e368c72ee21017efff403ca00c9'
SIZES = ((640, 480), (800, 600), (1024, 768), *MODES)
KEY = 'opt/org.morph/DisplayModeV1'
LOAD = '  Status = PlatformConfigLoad (&PlatformConfig, &OptionalElements);'


def selector():
    table = ''.join(f'    {{ {width}, {height} }},\n' for width, height in SIZES)
    return '''  // MORPH: only a single ASCII digit may select a known RAMFB mode.
  // Override the in-memory console PCD preference, not the stored variable.
  STATIC CONST UINT32  Modes[][2] = {
''' + table + '''  };
  FIRMWARE_CONFIG_ITEM  Item;
  UINTN                 Size;
  UINT8                 Choice;

  Choice = 0;
  if (QemuFwCfgIsAvailable () &&
      !RETURN_ERROR (QemuFwCfgFindFile ("''' + KEY + '''", &Item, &Size)) &&
      (Size == 1)) {
    QemuFwCfgSelectItem (Item);
    QemuFwCfgReadBytes (1, &Choice);
  }

  if ((Choice >= '1') && ((UINTN)(Choice - '1') < ARRAY_SIZE (Modes))) {
    PlatformConfig.HorizontalResolution = Modes[Choice - '1'][0];
    PlatformConfig.VerticalResolution   = Modes[Choice - '1'][1];
    OptionalElements                    = PLATFORM_CONFIG_F_GRAPHICS_RESOLUTION;
    Status                              = EFI_SUCCESS;
  } else {
    ''' + LOAD.strip() + '''
  }'''


def patch(root):
    folder = Path(root)/'OvmfPkg/PlatformDxe'
    changes = {}
    for file, pin in [('Platform.c', PLATFORM), ('Platform.inf', INF)]:
        path = folder/file
        raw = path.read_bytes()
        data = raw.replace(b'\r\n', b'\n')
        if hashlib.sha256(data).hexdigest() != pin:
            raise ValueError('Unexpected or already patched PlatformDxe source')
        text = data.decode('utf-8')
        if file == 'Platform.inf':
            text = text.replace('[LibraryClasses]\n', '[LibraryClasses]\n  QemuFwCfgLib\n', 1)
        else:
            text = text.replace('#include "PlatformConfig.h"',
                                '#include <Library/QemuFwCfgLib.h>\n#include "PlatformConfig.h"', 1)
            # The HII form still reads/writes the guest's preference. Only
            # override the separate code that applies it during DXE startup.
            before, after = text.split('ExecutePlatformConfig (\n', 1)
            if after.count(LOAD) != 1:
                raise ValueError('Unexpected platform display configuration')
            text = before + 'ExecutePlatformConfig (\n' + after.replace(LOAD, selector(), 1)
        changes[path] = text.replace('\n', '\r\n' if b'\r\n' in raw else '\n').encode('utf-8')
    for path, data in changes.items():
        path.write_bytes(data)


if __name__ == '__main__':
    patch(sys.argv[1])
