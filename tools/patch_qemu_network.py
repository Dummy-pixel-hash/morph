"""Add an opt-in Windows ARM64 USB Ethernet model to the pinned network lab."""
from pathlib import Path
import hashlib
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
    USB_NET(obj)->morph_lookahead = MORPH_MTU;
}

/* The standalone model has one configuration and exactly three non-control
 * endpoints. Do not pass unchecked setup indices to usb_ep_get(). */
static void morph_endpoint_control(USBDevice *dev, USBPacket *p, int request,
                                   int value, int index, int length, uint8_t *data)
{
    int pid = index & USB_DIR_IN ? USB_TOKEN_IN : USB_TOKEN_OUT;
    int number = index & 0x0f;

    p->actual_length = 0;
    if (value != 0 || !is_rndis(USB_NET(dev)) ||
        (index != 0x81 && index != 0x82 && index != 0x02)) {
        p->status = USB_RET_STALL;
        return;
    }
    if (request == (EndpointOutRequest | USB_REQ_CLEAR_FEATURE) && length == 0) {
        /* Feature selector zero is ENDPOINT_HALT, not a device reset. */
        usb_ep_set_halted(dev, pid, number, false);
    } else if (request == (EndpointRequest | USB_REQ_GET_STATUS) && length == 2) {
        data[0] = usb_ep_get(dev, pid, number)->halted ? 1 : 0;
        data[1] = 0;
        p->actual_length = 2;
    } else {
        p->status = USB_RET_STALL;
        return;
    }
    p->status = USB_RET_SUCCESS;
}

/* QEMU emits the MS OS 1.0 compatible ID but has no sub-ID field in
 * USBDescMSOS. Fill just the first function's 8-byte sub-ID on this model.
 * A descriptor header probe can request fewer bytes than the full reply. */
static void morph_rndis_control(USBDevice *dev, USBPacket *p, int request,
                                int value, int index, int length, uint8_t *data)
{
    static const uint8_t sub_id[8] = "5162001";
    const int offset = 16 + 2 + 8; /* header, interface + reserved, compat */

    if (request == (EndpointOutRequest | USB_REQ_CLEAR_FEATURE) ||
        request == (EndpointRequest | USB_REQ_GET_STATUS)) {
        morph_endpoint_control(dev, p, request, value, index, length, data);
        return;
    }
    usb_net_handle_control(dev, p, request, value, index, length, data);
    if ((request == (VendorDeviceRequest | 'Q') ||
         request == (VendorInterfaceRequest | 'Q')) && index == 4 &&
        p->status == USB_RET_SUCCESS && p->actual_length > offset &&
        length > offset && !memcmp(data + 18, "RNDIS", 5)) {
        size_t available = MIN((size_t)length, (size_t)p->actual_length);
        memcpy(data + offset, sub_id, MIN(sizeof(sub_id), available - offset));
    }
}

static void morph_rndis_class_init(ObjectClass *klass, const void *data)
{
    USBDeviceClass *uc = USB_DEVICE_CLASS(klass);
    static USBDescDevice device;
    static USBDescConfig config;
    static USBDescIface interfaces[2];
    static USBDescStrings strings;
    static const USBDescMSOS msos = { .CompatibleID = "RNDIS" };
    static USBDesc desc;

    device = desc_device_net;
    device.bDeviceClass = 0xef;
    device.bDeviceSubClass = 0x04;
    device.bDeviceProtocol = 0x01;
    device.bNumConfigurations = 1;
    /* Interface zero must not retain QEMU's 02/02/ff CDC ACM serial ID.
     * Keep the data interface, endpoint layout and CDC union intact. */
    config = device.confs[0];
    QEMU_BUILD_BUG_ON(ARRAY_SIZE(desc_iface_rndis) != ARRAY_SIZE(interfaces));
    memcpy(interfaces, desc_iface_rndis, sizeof(interfaces));
    interfaces[0].bInterfaceClass = device.bDeviceClass;
    interfaces[0].bInterfaceSubClass = device.bDeviceSubClass;
    interfaces[0].bInterfaceProtocol = device.bDeviceProtocol;
    config.ifs = interfaces;
    device.confs = &config;
    desc = desc_net;
    desc.full = &device;
    desc.msos = &msos;
    /* Windows caches OS descriptor support by VID, PID and bcdDevice.
     * Give the revised adapter a stable, distinct PnP instance as well. */
    desc.id.bcdDevice = 0x0101;
    memcpy(strings, usb_net_stringtable, sizeof(strings));
    strings[STRING_SERIALNUMBER] = "MORPH-RNDIS-2";
    desc.str = strings;
    uc->usb_desc = &desc;
    uc->handle_control = morph_rndis_control;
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


def patch_oid_handlers(model):
    """Keep upstream usb-net behavior separate from the Windows subclass."""
    def replace(old, new):
        nonlocal model
        if model.count(old) != 1:
            raise ValueError('Unexpected RNDIS handler: ' + old[:48])
        model = model.replace(old, new)

    helpers = Path(__file__).with_name('morph_rndis_oid.inc').read_text(encoding='utf-8')
    replace('    unsigned morph_stages;', '''    unsigned morph_stages;
    uint32_t morph_oid_seen;
    uint32_t morph_lookahead;
    unsigned morph_multicast_bytes;
    uint8_t morph_multicast[16 * 6];''')
    anchor = 'static int rndis_get_response(USBNetState *s, uint8_t *buf)'
    replace(anchor, helpers + '\n' + anchor)
    replace('    /* oid_supported_list is the largest data reply */\n    uint8_t infobuf[sizeof(oid_supported_list)];',
            '    uint8_t infobuf[sizeof(oid_supported_list) + 3 * sizeof(le32)];')
    bounds = '''    bufoffs = le32_to_cpu(buf->InformationBufferOffset) + 8;
    buflen = le32_to_cpu(buf->InformationBufferLength);
    if (buflen > length || bufoffs >= length || bufoffs + buflen > length) {
        return USB_RET_STALL;
    }'''
    validated = '''    if (s->morph_observe) {
        if (!morph_oid_range((const uint8_t *)buf, length, &bufoffs, &buflen)) {
            return USB_RET_STALL;
        }
    } else {
        bufoffs = le32_to_cpu(buf->InformationBufferOffset) + 8;
        buflen = le32_to_cpu(buf->InformationBufferLength);
        if (buflen > length || bufoffs >= length || bufoffs + buflen > length) {
            return USB_RET_STALL;
        }
    }'''
    replace(bounds + '''

    infobuflen = ndis_query(s, le32_to_cpu(buf->OID),
                            bufoffs + (uint8_t *) buf, buflen, infobuf,
                            sizeof(infobuf));''', validated + '''

    uint32_t oid = le32_to_cpu(buf->OID);
    uint8_t *input = (uint8_t *)buf + bufoffs;
    if (s->morph_observe) {
        infobuflen = morph_oid_query(s, oid, input, buflen, infobuf, sizeof(infobuf));
        morph_oid_result(s, oid, false, infobuflen >= 0);
    } else {
        infobuflen = ndis_query(s, oid, input, buflen, infobuf, sizeof(oid_supported_list));
    }''')
    # Validate before queueing a SET reply, so a stalled command cannot leave
    # an uninitialized completion in front of the next response.
    replace('''    rndis_set_cmplt_type *resp =
            rndis_queue_response(s, sizeof(rndis_set_cmplt_type));
    uint32_t bufoffs, buflen;
    int ret;

    if (!resp)
        return USB_RET_STALL;

''' + bounds + '''

    ret = ndis_set(s, le32_to_cpu(buf->OID),
                    bufoffs + (uint8_t *) buf, buflen);''', '''    rndis_set_cmplt_type *resp;
    uint32_t bufoffs, buflen;
    int ret;

''' + validated + '''
    resp = rndis_queue_response(s, sizeof(*resp));
    if (!resp) {
        return USB_RET_STALL;
    }
    uint32_t oid = le32_to_cpu(buf->OID);
    uint8_t *input = (uint8_t *)buf + bufoffs;
    if (s->morph_observe) {
        ret = morph_oid_set(s, oid, input, buflen);
        morph_oid_result(s, oid, true, ret >= 0);
    } else {
        ret = ndis_set(s, oid, input, buflen);
    }''')
    return model


def patch_data_handlers(model):
    """Isolate full-speed USB transfer boundaries from RNDIS message lengths."""
    def replace(old, new):
        nonlocal model
        if model.count(old) != 1:
            raise ValueError('Unexpected RNDIS data handler: ' + old[:48])
        model = model.replace(old, new)

    helper = Path(__file__).with_name('morph_rndis_data.inc').read_text(encoding='utf-8')
    replace('    unsigned morph_stages;', '    unsigned morph_stages;\n    unsigned morph_data_seen;')
    anchor = 'static void usb_net_handle_datain(USBNetState *s, USBPacket *p)'
    replace(anchor, helper + '\n' + anchor)
    replace('''static void usb_net_handle_dataout(USBNetState *s, USBPacket *p)
{''', '''static void usb_net_handle_dataout(USBNetState *s, USBPacket *p)
{
    if (s->morph_observe && is_rndis(s)) {
        QEMU_BUILD_BUG_ON(sizeof(struct rndis_packet_msg_type) != MORPH_RNDIS_HEADER);
        morph_rndis_out(s, p);
        return;
    }''')
    replace('''    case RNDIS_INITIALIZE_MSG:''', '''    case RNDIS_INITIALIZE_MSG:
        if (s->morph_observe) {
            s->out_ptr = 0;
        }''')
    replace('''    case RNDIS_HALT_MSG:''', '''    case RNDIS_HALT_MSG:
        if (s->morph_observe) {
            s->out_ptr = 0;
        }''')
    replace('''static void usb_net_handle_reset(USBDevice *dev)
{
}''', '''static void usb_net_handle_reset(USBDevice *dev)
{
    USBNetState *s = USB_NET(dev);
    if (s->morph_observe) {
        s->out_ptr = s->in_ptr = s->in_len = 0;
    }
}''')
    replace('''        /* no short packet necessary */
        usb_net_reset_in_buf(s);''', '''        if (s->morph_observe && is_rndis(s) && s->in_len >= MORPH_RNDIS_HEADER) {
            morph_data_stage(s, s->in_buf + MORPH_RNDIS_HEADER,
                             s->in_len - MORPH_RNDIS_HEADER, MORPH_READ);
        }
        usb_net_reset_in_buf(s);''')
    replace('''    memcpy(in_buf, buf, size);
    s->in_len = total_size;''', '''    memcpy(in_buf, buf, size);
    if (s->morph_observe && is_rndis(s)) {
        morph_data_stage(s, buf, size, MORPH_IN);
        total_size = morph_rndis_in_size(s->in_buf, sizeof(s->in_buf), total_size);
    }
    s->in_len = total_size;''')
    return model


def patch_ncm(model):
    realize = 'static void usb_net_realize(USBDevice *dev, Error **errp)'
    client = 's->nic = qemu_new_nic(&net_usbnet_info, &s->conf,'
    init = 'static void usb_net_instance_init(Object *obj)'
    if any(model.count(anchor) != 1 for anchor in (realize, client, init,
            'static const USBDescIface desc_iface_cdc[]', '.ifs = desc_iface_cdc,')):
        raise ValueError('Unexpected USB Ethernet realization or CDC layout')
    model = model.replace(realize, 'static void morph_usb_net_realize(USBDevice *dev, NetClientInfo *info)')
    model = model.replace(client, 's->nic = qemu_new_nic(info, &s->conf,')
    return model.replace(init, realize + '''
{
    morph_usb_net_realize(dev, &net_usbnet_info);
}

''' + init)


def windows_poll(source):
    # The Windows-only path polls libslirp before the ordinary GLib wait.
    if hashlib.sha256(source.encode()).hexdigest() != '1eb913506ae56ce017d52816a3c5b76ad3ce61b586e5f7cfb8d7f56a00c02898':
        raise ValueError('Unexpected or already patched QEMU main loop')
    start = source.index('static int pollfds_fill(GArray *pollfds')
    end = source.index('static int os_host_main_loop_wait', start)
    helper = Path(__file__).with_name('morph_win_poll.inc').read_text(encoding='utf-8')
    # QEMU's getpeername macro takes CRT descriptors; libslirp 4.9 passes
    # full-width native SOCKETs, just like select() here.
    source = (source[:start] + '#pragma push_macro("getpeername")\n#undef getpeername\n'
              + helper + '#pragma pop_macro("getpeername")\n\n' + source[end:])
    start = source.index('    static struct timeval tv0;', start)
    source = source[:start] + source[source.index('\n    g_main_context_acquire(context);', start):]
    start = source.index('    FD_ZERO(&rfds);', start)
    end = source.index('    g_main_context_prepare(context, &max_priority);', start)
    return source[:start] + '''    select_ret = morph_poll_sockets((GPollFD *)gpollfds->data, gpollfds->len);
    if (select_ret != 0) {
        timeout = 0;
    }

''' + source[end:].replace('    return select_ret || g_poll_ret;',
                            '    return select_ret < 0 ? -1 : (select_ret || g_poll_ret);', 1)


def patch(root):
    loop = Path(root)/'util/main-loop.c'
    main_loop = windows_poll(loop.read_text(encoding='utf-8'))
    usb = Path(root)/'hw/usb/dev-network.c'
    slirp = Path(root)/'net/slirp.c'
    model = usb.read_text(encoding='utf-8')
    backend = slirp.read_text(encoding='utf-8')
    anchor = 'static void usb_net_register_types(void)\n{\n    type_register_static(&net_info);\n}'
    device = model.partition('static const USBDescDevice desc_device_net = {')[2].partition('\n};')[0]
    configurations = re.findall(r'\.bConfigurationValue\s*=\s*(\w+),', device)
    if (model.count(anchor) != 1 or 'morph-usb-rndis' in model or
            '    .full = &desc_device_net,' not in model or
            '.ifs = desc_iface_rndis,' not in device or
            'static const USBDescIface desc_iface_rndis[]' not in model or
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
    model = model.replace('#include "qemu/osdep.h"', '#include "qemu/osdep.h"\n#include "qemu/bswap.h"\n#include "qemu/timer.h"')
    model = model.replace(state, state + '\n    bool morph_observe;\n    bool morph_dhcp_seen;\n    unsigned morph_stages;')
    model = patch_oid_handlers(model)
    # These fixed, once-per-device messages distinguish a failed driver bind
    # from a stalled control exchange without logging guest data or addresses.
    stages = [('INITIALIZE', 'initialize'), ('QUERY', 'query'), ('SET', 'set'), ('HALT', 'halt')]
    for bit, (kind, label) in enumerate(stages):
        case = f'    case RNDIS_{kind}_MSG:'
        if model.count(case) != 1:
            raise ValueError('Unexpected RNDIS command dispatch')
        model = model.replace(case, case + f'''
        if (s->morph_observe && !(s->morph_stages & (1u << {bit}))) {{
            s->morph_stages |= 1u << {bit};
            fprintf(stderr, "MORPH: RNDIS {label} requested\\n");
        }}''')
    model = model.replace(receiver, observer + '\n' + receiver)
    model = model.replace(accept, '''    if (s->morph_observe && !s->morph_dhcp_seen && is_rndis(s)) {
        s->morph_dhcp_seen = morph_dhcp_ack(buf, size, s->conf.macaddr.a);
    }
''' + accept)
    model = patch_ncm(patch_data_handlers(model))
    config = '    cfg.restricted = restricted;'
    if backend.count(config) != 1 or 'cfg.disable_host_loopback' in backend:
        raise ValueError('Unexpected or already patched slirp configuration')
    register = anchor.replace('    type_register_static(&net_info);', '''    type_register_static(&net_info);
    type_register_static(&morph_rndis_info);
    type_register_static(&morph_ncm_info);''')
    ncm = '\n'.join(Path(__file__).with_name(name).read_text(encoding='utf-8')
                    for name in ('morph_ncm.h', 'morph_dns_profile.inc', 'qemu_usb_ncm.inc'))
    model = model.replace(anchor, ADAPTER + ncm + '\n' + register)
    backend = backend.replace(config, '''#if !SLIRP_CHECK_VERSION(4, 9, 0)
#error MORPH network lab requires libslirp 4.9 or newer
#endif
    cfg.restricted = restricted;
    cfg.disable_host_loopback = true;
    cfg.disable_dns = restricted;
    cfg.enable_emu = false;''')
    usb.write_text(model, encoding='utf-8', newline='\n')
    slirp.write_text(backend, encoding='utf-8', newline='\n')
    loop.write_text(main_loop, encoding='utf-8', newline='\n')


if __name__ == '__main__':
    patch(sys.argv[1])
