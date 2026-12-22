"""Add the opt-in Win32 ramfb observer to the pinned QEMU Windows source."""
from pathlib import Path
import sys


def patch(root):
    path = Path(root) / 'hw/display/ramfb-standalone.c'
    source = path.read_text(encoding='utf-8')
    if 'x-morph-view' in source:
        raise ValueError('MORPH viewer already applied')

    def replace(old, new):
        nonlocal source
        if source.count(old) != 1:
            raise ValueError('Unexpected standalone ramfb source: ' + old[:60])
        source = source.replace(old, new)

    tools = Path(__file__).parent
    # Inline both fragments so the generated source diff is self-contained.
    viewer = '\n'.join((tools / name).read_text(encoding='utf-8')
                       for name in ('morph_frame.h', 'qemu_ramfb_view.inc'))
    replace('#include "qom/object.h"', '#include "qom/object.h"\n\n' + viewer.rstrip())
    replace('    bool use_legacy_x86_rom;', '''    bool use_legacy_x86_rom;
    bool morph_view;
    MorphView *view;''')
    replace('    ramfb->state = ramfb_setup(ramfb->use_legacy_x86_rom, errp);\n}', '''    ramfb->state = ramfb_setup(ramfb->use_legacy_x86_rom, errp);
    if (ramfb->state && ramfb->morph_view) {
        ramfb->view = morph_view_start(ramfb->con, errp);
    }
}

static void ramfb_unrealizefn(DeviceState *dev)
{
    RAMFBStandaloneState *ramfb = RAMFB(dev);

    morph_view_stop(ramfb->view);
    ramfb->view = NULL;
}''')
    replace('static const Property ramfb_properties[] = {', '''static const Property ramfb_properties[] = {
    DEFINE_PROP_BOOL("x-morph-view", RAMFBStandaloneState, morph_view, false),''')
    replace('    dc->realize = ramfb_realizefn;', '''    dc->realize = ramfb_realizefn;
    dc->unrealize = ramfb_unrealizefn;''')
    path.write_text(source, encoding='utf-8', newline='\n')


if __name__ == '__main__':
    patch(sys.argv[1])
