"""Add an opt-in Windows ARM64 USB Ethernet model to the pinned network lab."""
from pathlib import Path
import re
import sys


# Preserve usb-net unchanged. The first configuration in QEMU's descriptor
# implements RNDIS; this model does not expose its alternate CDC ECM mode.
ADAPTER = '''/* MORPH: standard USB compatible ID from rndiscmp.inf. */
static bool morph_rndis_data_ready(Object *obj, Error **errp)
{
    USBNetState *s = USB_NET(obj);

    /* Report protocol state only. No packets or addresses are retained. */
    return is_rndis(s) && s->rndis_state == RNDIS_DATA_INITIALIZED;
}

static bool morph_rndis_dhcp_seen(Object *obj, Error **errp)
{
    return USB_NET(obj)->morph_dhcp_seen;
}

static void morph_rndis_init(Object *obj)
{
    USB_NET(obj)->morph_observe = true;
}

static void morph_rndis_class_init(ObjectClass *klass, const void *data)
{
    USBDeviceClass *uc = USB_DEVICE_CLASS(klass);
    static USBDescDevice device;
    static USBDesc desc;

    device = desc_device_net;
    device.bDeviceClass = 0xef;
    device.bDeviceSubClass = 0x04;
    device.bDeviceProtocol = 0x01;
    device.bNumConfigurations = 1;
    desc = desc_net;
    desc.full = &device;
    uc->usb_desc = &desc;
    uc->product_desc = "MORPH USB Ethernet";
    object_class_property_add_bool(klass, "x-morph-rndis-ready",
                                   morph_rndis_data_ready, NULL);
    object_class_property_add_bool(klass, "x-morph-dhcp-ack",
                                   morph_rndis_dhcp_seen, NULL);
}

static const TypeInfo morph_rndis_info = {
    .name = "morph-usb-rndis",
    .parent = TYPE_USB_NET,
    .instance_init = morph_rndis_init,
    .class_init = morph_rndis_class_init,
};

'''


def patch(root):
    usb = Path(root)/'hw/usb/dev-network.c'
    slirp = Path(root)/'net/slirp.c'
    model = usb.read_text(encoding='utf-8')
    backend = slirp.read_text(encoding='utf-8')
    anchor = 'static void usb_net_register_types(void)\n{\n    type_register_static(&net_info);\n}'
    device = model.partition('static const USBDescDevice desc_device_net = {')[2].partition('\n};')[0]
    configurations = re.findall(r'\.bConfigurationValue\s*=\s*(\w+),', device)
    if (model.count(anchor) != 1 or 'morph-usb-rndis' in model or
            '    .full = &desc_device_net,' not in model or
            'static int is_rndis(USBNetState *s)' not in model or
            's->rndis_state = RNDIS_DATA_INITIALIZED;' not in model or
            configurations != ['DEV_RNDIS_CONFIG_VALUE', 'DEV_CONFIG_VALUE']):
        raise ValueError('Unexpected USB network model or RNDIS configuration order')
    state = 'struct USBNetState {\n    USBDevice dev;'
    receiver = 'static ssize_t usbnet_receive(NetClientState *nc, const uint8_t *buf, size_t size)'
    accept = '    memcpy(in_buf, buf, size);\n    s->in_len = total_size;'
    if any(model.count(line) != 1 for line in (state, receiver, accept, '#include "qemu/osdep.h"')):
        raise ValueError('Unexpected USB network receive path')
    observer = Path(__file__).with_name('morph_dhcp.inc').read_text(encoding='utf-8')
    model = model.replace('#include "qemu/osdep.h"', '#include "qemu/osdep.h"\n#include "qemu/bswap.h"')
    model = model.replace(state, state + '\n    bool morph_observe;\n    bool morph_dhcp_seen;')
    model = model.replace(receiver, observer + '\n' + receiver)
    model = model.replace(accept, '''    if (s->morph_observe && !s->morph_dhcp_seen && is_rndis(s)) {
        s->morph_dhcp_seen = morph_dhcp_ack(buf, size, s->conf.macaddr.a);
    }
''' + accept)
    config = '    cfg.restricted = restricted;'
    if backend.count(config) != 1 or 'cfg.disable_host_loopback' in backend:
        raise ValueError('Unexpected or already patched slirp configuration')
    register = anchor.replace('    type_register_static(&net_info);', '''    type_register_static(&net_info);
    type_register_static(&morph_rndis_info);''')
    model = model.replace(anchor, ADAPTER + register)
    backend = backend.replace(config, '''#if !SLIRP_CHECK_VERSION(4, 9, 0)
#error MORPH network lab requires libslirp 4.9 or newer
#endif
    cfg.restricted = restricted;
    cfg.disable_host_loopback = true;
    cfg.disable_dns = restricted;
    cfg.enable_emu = false;''')
    usb.write_text(model, encoding='utf-8', newline='\n')
    slirp.write_text(backend, encoding='utf-8', newline='\n')


if __name__ == '__main__':
    patch(sys.argv[1])
