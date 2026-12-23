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
                       for name in ('morph_frame_stats.h', 'morph_frame.h', 'morph_input.inc', 'qemu_ramfb_view.inc'))
    viewer = viewer.replace('#include "morph_frame_stats.h"', '')
    replace('#include "qom/object.h"', '''#include "qom/object.h"
#include "ui/kbd-state.h"
#include "system/runstate.h"
#include "qemu/main-loop.h"
#include "qemu/timer.h"

''' + viewer.rstrip())
    replace('    bool use_legacy_x86_rom;', '''    bool use_legacy_x86_rom;
    bool morph_view;
    bool morph_stats;
    MorphView *view;''')
    replace('static void ramfb_realizefn(DeviceState *dev, Error **errp)', '''static bool morph_get_input(Object *obj, Error **errp)
{
    MorphView *view = RAMFB(obj)->view;
    return view && g_atomic_int_get(&view->input.enabled);
}

static void morph_set_input(Object *obj, bool enabled, Error **errp)
{
    MorphView *view = RAMFB(obj)->view;
    if (!view) {
        error_setg(errp, "MORPH display unavailable");
        return;
    }
    g_atomic_int_set(&view->input.enabled, enabled);
    qemu_bh_schedule(view->input.wake);
    if (!enabled) {
        g_atomic_int_set(&view->input.ready, 0);
        morph_input_reset(&view->input);
        SetEvent(view->changed);
    }
}

static void ramfb_realizefn(DeviceState *dev, Error **errp)''')
    replace('    ramfb->state = ramfb_setup(ramfb->use_legacy_x86_rom, errp);\n}', '''    ramfb->state = ramfb_setup(ramfb->use_legacy_x86_rom, errp);
    if (ramfb->state && ramfb->morph_view) {
        ramfb->view = morph_view_start(ramfb->con, ramfb->morph_stats, errp);
        if (ramfb->view) {
            object_property_add_bool(OBJECT(dev), "x-morph-input",
                                     morph_get_input, morph_set_input);
        }
    }
}

static void ramfb_unrealizefn(DeviceState *dev)
{
    RAMFBStandaloneState *ramfb = RAMFB(dev);

    if (ramfb->view) {
        object_property_del(OBJECT(dev), "x-morph-input");
    }
    morph_view_stop(ramfb->view);
    ramfb->view = NULL;
}''')
    replace('static const Property ramfb_properties[] = {', '''static const Property ramfb_properties[] = {
    DEFINE_PROP_BOOL("x-morph-stats", RAMFBStandaloneState, morph_stats, false),
    DEFINE_PROP_BOOL("x-morph-view", RAMFBStandaloneState, morph_view, false),''')
    replace('    dc->realize = ramfb_realizefn;', '''    dc->realize = ramfb_realizefn;
    dc->unrealize = ramfb_unrealizefn;''')
    path.write_text(source, encoding='utf-8', newline='\n')


if __name__ == '__main__':
    patch(sys.argv[1])
