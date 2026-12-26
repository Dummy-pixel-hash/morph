"""Add the opt-in Win32 ramfb observer to the pinned QEMU Windows source."""
from pathlib import Path
import argparse
import struct


def _shader(root, name, stage):
    # Build outputs are trusted pipeline inputs, never guest assets. Do not
    # splice generated C text or include paths into a QEMU translation unit.
    path = Path(root) / (name + '.cso')
    with path.open('rb') as stream:
        data = stream.read(65537)
    if not 36 <= len(data) <= 65536 or data[:4] != b'DXBC':
        raise ValueError('Expected bounded FXC DXBC: ' + name)
    total, count = struct.unpack_from('<II', data, 24)
    if total != len(data) or not 0 < count <= 64 or 32 + 4 * count > total:
        raise ValueError('Invalid shader directory: ' + name)
    found = False
    for i in range(count):
        off, = struct.unpack_from('<I', data, 32 + 4 * i)
        if off < 32 + 4 * count or off + 8 > total:
            raise ValueError('Invalid shader chunk offset')
        size, = struct.unpack_from('<I', data, off + 4)
        if off + 8 + size > total:
            raise ValueError('Invalid shader chunk size')
        if data[off:off+4] in (b'SHDR', b'SHEX') and size >= 8:
            version, = struct.unpack_from('<I', data, off + 8)
            if found or version >> 16 != stage or (version & 255) != 0x40:
                raise ValueError('Expected one shader of requested stage/model 4.0')
            found = True
    if not found:
        raise ValueError('No SM4 shader program: ' + name)
    rows = [','.join(str(b) for b in data[i:i+24]) for i in range(0, len(data), 24)]
    return 'static const unsigned char ' + name + '[] = {\n' + ',\n'.join(rows) + '\n};'


def patch(root, shader_dir=None):
    path = Path(root) / 'hw/display/ramfb-standalone.c'
    source = path.read_text(encoding='utf-8')
    if 'x-morph-view' in source:
        raise ValueError('MORPH viewer already applied')

    def replace(old, new):
        nonlocal source
        if source.count(old) != 1:
            raise ValueError('Unexpected standalone ramfb source: ' + old[:60])
        source = source.replace(old, new)

    # Before emitting a glyph, check the selected keyboard's real queue
    # and held keys under the same BQL. Backends without the check are denied.
    keyboard_changes = {}
    for name, old, new in (
        ('include/ui/input.h', '    QemuInputHandlerSync   sync;\n};', '''    QemuInputHandlerSync   sync;
    bool (*paste_idle)(DeviceState *dev);
};

bool qemu_input_keyboard_paste_idle(const QemuConsole *con);'''),
        ('ui/input.c', 'uint32_t qemu_input_get_leds_mask', '''bool qemu_input_keyboard_paste_idle(const QemuConsole *con)
{
    QemuInputHandlerState *s = qemu_input_find_handler(INPUT_EVENT_MASK_KEY, con);
    return replay_mode == REPLAY_MODE_NONE && s && s->handler->paste_idle &&
           QTAILQ_EMPTY(&kbd_queue) &&
           s->handler->paste_idle(s->dev);
}

uint32_t qemu_input_get_leds_mask'''),
        ('hw/input/hid.c', '''static const QemuInputHandler hid_keyboard_handler = {
    .name  = "QEMU HID Keyboard",
    .mask  = INPUT_EVENT_MASK_KEY,
    .event = hid_keyboard_event,
};''', '''static bool hid_keyboard_paste_idle(DeviceState *dev)
{
    HIDState *hs = (HIDState *)dev; /* same opaque value as hid_keyboard_event */
    return QUEUE_LENGTH >= 4 && !hs->n && !hs->kbd.modifiers && !hs->kbd.keys;
}

static const QemuInputHandler hid_keyboard_handler = {
    .name  = "QEMU HID Keyboard",
    .mask  = INPUT_EVENT_MASK_KEY,
    .event = hid_keyboard_event,
    .paste_idle = hid_keyboard_paste_idle,
};'''),
    ):
        change = Path(root) / name
        text = change.read_text(encoding='utf-8')
        if text.count(old) != 1:
            raise ValueError('Unexpected QEMU keyboard source: ' + name)
        keyboard_changes[change] = text.replace(old, new)
    tools = Path(__file__).parent
    # Inline fragments so the generated source diff is self-contained.
    viewer = '\n'.join((tools / name).read_text(encoding='utf-8')
                       for name in ('morph_frame_stats.h', 'morph_frame.h', 'morph_text_paste.inc', 'morph_input.inc',
                                    'morph_clipboard.h', 'morph_clip_channel.inc', 'morph_graphics_surface.inc',
                                    'morph_graphics_window.h', 'morph_present_d3d11.inc', 'qemu_ramfb_view.inc'))
    if shader_dir:
        # Limit graphics imports to the system emulator, not host tools or Rust.
        meson = Path(root) / 'meson.build'
        build = meson.read_text(encoding='utf-8')
        link = '               link_args: link_args,\n               win_subsystem: exe[\'win_subsystem\'])'
        if build.count(link) != 1:
            raise ValueError('Unexpected QEMU emulator link target')
        build = build.replace(link, '''               link_args: link_args + (exe_name == 'qemu-system-aarch64' ?
                  ['-ld3d11', '-ldxgi', '-ldxguid', '-luuid', '-ldwmapi', '-luser32', '-lgdi32'] : []),
               win_subsystem: exe['win_subsystem'])''')
        viewer = ('#define MORPH_WITH_D3D11 1\n' + _shader(shader_dir,'morph_vs',1) +
                  '\n' + _shader(shader_dir,'morph_ps',0) + '\n' + viewer)
    viewer = viewer.replace('#include "morph_frame_stats.h"', '')
    replace('#include "qom/object.h"', '''#include "qom/object.h"
#include "ui/kbd-state.h"
#include "system/runstate.h"
#include "system/reset.h"
#include "ui/input.h"
#include "system/system.h"
#include "qemu/main-loop.h"
#include "qemu/timer.h"
#include "hw/usb/usb.h"
#include "hw/usb/hid.h"
#include "hw/usb/desc.h"

''' + viewer.rstrip())
    replace('    bool use_legacy_x86_rom;', '''    bool use_legacy_x86_rom;
    bool morph_view;
    bool morph_stats;
    bool morph_d3d11;
    Notifier morph_exit;
    MorphView *view;''')
    usb = (tools / 'qemu_usb_clipboard.inc').read_text(encoding='utf-8')
    replace('static bool display_update_wrapper(void *dev)', usb + '\nstatic bool display_update_wrapper(void *dev)')
    replace('    type_register_static(&ramfb_info);',
            '    type_register_static(&ramfb_info);\n    type_register_static(&mc_type);')
    replace('static void ramfb_realizefn(DeviceState *dev, Error **errp)', '''/* QEMU may exit without unrealizing the machine's devices. */
static void morph_on_exit(Notifier *notifier, void *opaque)
{
    RAMFBStandaloneState *ramfb = container_of(notifier, RAMFBStandaloneState, morph_exit);
    morph_stats_report(&ramfb->view->stats);
}

static bool morph_get_input(Object *obj, Error **errp)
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
        morph_clip_stop(view);
        g_atomic_int_set(&view->input.ready, 0);
        morph_input_reset(&view->input);
        SetEvent(view->changed);
    }
}

static void ramfb_realizefn(DeviceState *dev, Error **errp)''')
    replace('    ramfb->con = qemu_graphic_console_create', '''    if ((ramfb->morph_d3d11 || ramfb->morph_stats) && !ramfb->morph_view) {
        error_setg(errp, "MORPH graphics options require x-morph-view=on");
        return;
    }
#ifndef MORPH_WITH_D3D11
    if (ramfb->morph_d3d11) {
        error_setg(errp, "This build does not include the D3D11 presenter");
        return;
    }
#endif
    ramfb->con = qemu_graphic_console_create''')
    replace('    ramfb->state = ramfb_setup(ramfb->use_legacy_x86_rom, errp);\n}', '''    ramfb->state = ramfb_setup(ramfb->use_legacy_x86_rom, errp);
    if (ramfb->state && ramfb->morph_view) {
        ramfb->view = morph_view_start(ramfb->con, ramfb->morph_stats, ramfb->morph_d3d11, errp);
        if (ramfb->view) {
            if (ramfb->morph_stats) {
                ramfb->morph_exit.notify = morph_on_exit;
                qemu_add_exit_notifier(&ramfb->morph_exit);
            }
            object_property_add_bool(OBJECT(dev), "x-morph-input",
                                     morph_get_input, morph_set_input);
        }
    }
}

static void ramfb_unrealizefn(DeviceState *dev)
{
    RAMFBStandaloneState *ramfb = RAMFB(dev);

    if (ramfb->view) {
        if (ramfb->morph_stats) {
            qemu_remove_exit_notifier(&ramfb->morph_exit);
        }
        object_property_del(OBJECT(dev), "x-morph-input");
    }
    morph_view_stop(ramfb->view);
    ramfb->view = NULL;
}''')
    replace('static const Property ramfb_properties[] = {', '''static const Property ramfb_properties[] = {
    DEFINE_PROP_BOOL("x-morph-d3d11", RAMFBStandaloneState, morph_d3d11, false),
    DEFINE_PROP_BOOL("x-morph-stats", RAMFBStandaloneState, morph_stats, false),
    DEFINE_PROP_BOOL("x-morph-view", RAMFBStandaloneState, morph_view, false),''')
    replace('    dc->realize = ramfb_realizefn;', '''    dc->realize = ramfb_realizefn;
    dc->unrealize = ramfb_unrealizefn;''')
    for change, updated in keyboard_changes.items():
        change.write_text(updated, encoding='utf-8', newline='\n')
    path.write_text(source, encoding='utf-8', newline='\n')
    if shader_dir:
        meson.write_text(build, encoding='utf-8', newline='\n')


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('root')
    ap.add_argument('--shader-dir', help='directory of locally built morph_vs.cso and morph_ps.cso')
    options = ap.parse_args()
    patch(options.root, options.shader_dir)
