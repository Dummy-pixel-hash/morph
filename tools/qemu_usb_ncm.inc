/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Separate Windows CDC-NCM model. Inherit the USB NIC properties and
 * lifetime from usb-net, but never use its RNDIS or ECM packet handlers. */
#define TYPE_MORPH_NCM "morph-usb-ncm"

typedef struct MorphNcm {
    USBNetState parent;
    uint8_t rx[MN_NTB_MAX], tx[MN_NTB_MAX];
    size_t rx_size, rx_pos, tx_size;
    uint32_t input_limit;
    uint16_t sequence;
    bool active, rx_filling;
    unsigned notification;
    MnDnsProfile *profile;
    Notifier profile_exit;
} MorphNcm;

static void mn_profile_exit(Notifier *notifier, void *opaque)
{
    MorphNcm *n = container_of(notifier, MorphNcm, profile_exit);
    mn_dns_report(n->profile, stderr);
}

static void mn_unrealize(USBDevice *dev)
{
    MorphNcm *n = (MorphNcm *)dev;
    if (n->profile) {
        qemu_remove_exit_notifier(&n->profile_exit);
        mn_dns_report(n->profile, stderr);
        g_clear_pointer(&n->profile, g_free);
    }
    usb_net_unrealize(dev);
}

static void mn_reset(USBDevice *dev)
{
    MorphNcm *n = (MorphNcm *)dev;
    n->rx_size = n->rx_pos = n->tx_size = 0;
    if (n->profile) { mn_dns_reset(n->profile); }
    n->input_limit = MN_NTB_MAX;
    n->sequence = 0;
    n->active = n->rx_filling = false;
    n->notification = 0;
    n->parent.filter = 0;
}

static bool mn_ready(Object *obj, Error **errp)
{
    MorphNcm *n = (MorphNcm *)USB_NET(obj);
    return n->parent.dev.config && n->active;
}

static void mn_interface(USBDevice *dev, int iface, int old, int alt)
{
    MorphNcm *n = (MorphNcm *)dev;
    if (iface != 1) {
        return;
    }
    if (n->profile) { mn_dns_reset(n->profile); }
    n->active = alt == 1;
    n->rx_filling = false;
    n->rx_size = n->rx_pos = n->tx_size = 0;
    n->notification = n->active ? 2 : 1;
    usb_wakeup(n->parent.intr, 0);
    if (n->active) {
        qemu_flush_queued_packets(qemu_get_queue(n->parent.nic));
    }
}

static void mn_control(USBDevice *dev, USBPacket *p, int request,
                       int value, int index, int length, uint8_t *data)
{
    MorphNcm *n = (MorphNcm *)dev;
    if (request == (DeviceOutRequest | USB_REQ_SET_CONFIGURATION)) {
        if (value > 1 || index || length) {
            goto fail;
        }
        mn_reset(dev);
    }
    if (usb_desc_handle_control(dev, p, request, value, index, length, data) >= 0) {
        return;
    }
    if (!dev->config) {
        goto fail;
    }
    if (request == (EndpointOutRequest | USB_REQ_CLEAR_FEATURE) ||
        request == (EndpointRequest | USB_REQ_GET_STATUS)) {
        if ((index != 0x81 && !n->active) || value ||
            (index != 0x81 && index != 2 && index != 0x82)) {
            goto fail;
        }
        int pid = index & USB_DIR_IN ? USB_TOKEN_IN : USB_TOKEN_OUT;
        if (request == (EndpointOutRequest | USB_REQ_CLEAR_FEATURE) && !length) {
            usb_ep_set_halted(dev, pid, index & 15, false);
            if (index == 2) { n->tx_size = 0; }
            return;
        }
        if (request == (EndpointRequest | USB_REQ_GET_STATUS) && length == 2) {
            mn_put16(data, usb_ep_get(dev, pid, index & 15)->halted ? 1 : 0);
            p->actual_length = 2;
            return;
        }
        goto fail;
    }
    if (index != 0) {
        goto fail;
    }
    if (request == (ClassInterfaceOutRequest | USB_CDC_SET_ETHERNET_PACKET_FILTER) && !length) {
        n->parent.filter = value;
        return;
    }
    if (value != 0) {
        goto fail;
    }
    switch (request) {
    case ClassInterfaceRequest | 0x80: /* GET_NTB_PARAMETERS */
        if (length < 28) { goto fail; }
        memset(data, 0, 28);
        mn_put16(data, 28);
        mn_put16(data + 2, 1); /* NTB16 only */
        stl_le_p(data + 4, MN_NTB_MAX);
        mn_put16(data + 8, 4); /* payload divisor */
        mn_put16(data + 12, 4); /* NDP alignment */
        stl_le_p(data + 16, MN_NTB_MAX);
        mn_put16(data + 20, 4);
        mn_put16(data + 24, 4);
        mn_put16(data + 26, MN_FRAMES);
        p->actual_length = 28;
        return;
    case ClassInterfaceRequest | 0x83: /* GET_NTB_FORMAT */
    case ClassInterfaceRequest | 0x89: /* GET_CRC_MODE */
        if (length != 2) { goto fail; }
        mn_put16(data, 0);
        p->actual_length = 2;
        return;
    case ClassInterfaceOutRequest | 0x84: /* SET_NTB_FORMAT: NTB16 */
    case ClassInterfaceOutRequest | 0x8a: /* SET_CRC_MODE: disabled */
        if (length) { goto fail; }
        return;
    case ClassInterfaceRequest | 0x85: /* GET_NTB_INPUT_SIZE */
        if (length != 4) { goto fail; }
        stl_le_p(data, n->input_limit);
        p->actual_length = 4;
        return;
    case ClassInterfaceOutRequest | 0x86: /* SET_NTB_INPUT_SIZE */
        if (length != 4 || ldl_le_p(data) < MN_NTB_MIN || ldl_le_p(data) > MN_NTB_MAX) {
            goto fail;
        }
        n->input_limit = ldl_le_p(data);
        return;
    default:
        break;
    }
fail:
    p->status = USB_RET_STALL;
}

static void mn_notify(MorphNcm *n, USBPacket *p)
{
    uint8_t response[16] = { 0xa1 };
    if (!n->notification) {
        p->status = USB_RET_NAK;
        return;
    }
    bool speed = n->notification == 2;
    size_t length = speed ? 16 : 8;
    if (usb_packet_size(p) < length) {
        p->status = USB_RET_STALL;
        return;
    }
    if (speed) {
        uint32_t rate = n->parent.dev.speed == USB_SPEED_HIGH ? 480000000 : 12000000;
        response[1] = 0x2a; /* CONNECTION_SPEED_CHANGE */
        response[6] = 8;
        stl_le_p(response + 8, rate);
        stl_le_p(response + 12, rate);
    } else {
        response[1] = USB_CDC_NETWORK_CONNECTION;
        response[2] = n->active;
    }
    n->notification--;
    usb_packet_copy(p, response, length);
}

static size_t mn_mps(MorphNcm *n)
{
    return n->parent.dev.speed == USB_SPEED_HIGH ? 512 : 64;
}

static ssize_t mn_receive(NetClientState *nc, const uint8_t *buf, size_t size)
{
    MorphNcm *n = qemu_get_nic_opaque(nc);
    USBNetState *s = &n->parent;
    if (!n->active || !s->dev.config) {
        return -1;
    }
    bool first = !n->rx_size;
    if (first) {
        n->rx_size = mn_encode(n->rx, n->input_limit, n->sequence, mn_mps(n), buf, size);
        if (!n->rx_size) {
            return -1;
        }
        n->sequence++;
    } else {
        if (!n->rx_filling) {
            return 0;
        }
        size_t block = mn_append(n->rx, n->input_limit, mn_mps(n), buf, size);
        if (!block) {
            return 0;
        }
        n->rx_size = block;
    }
    if (n->profile) { mn_dns_observe(n->profile, buf, size, false); }
    morph_data_stage(s, buf, size, MORPH_IN);
    if (!s->morph_dhcp_seen) {
        s->morph_dhcp_seen = morph_dhcp_ack(buf, size, s->conf.macaddr.a);
    }
    if (first) {
        usb_wakeup(s->bulk_in, 0);
    }
    return size;
}

static void mn_bulk_in(MorphNcm *n, USBPacket *p)
{
    if (!n->rx_size) {
        p->status = USB_RET_NAK;
        return;
    }
    NetClientState *nc = qemu_get_queue(n->parent.nic);
    size_t requested = usb_packet_size(p);
    if (!n->rx_pos && requested >= n->input_limit && !qemu_can_receive_packet(nc)) {
        /* Only grow a fresh NTB when this guest read can finish it. The
         * blocked NIC already has a backlog; do not wait for more traffic. */
        n->rx_filling = true;
        qemu_flush_queued_packets(nc);
        n->rx_filling = false;
    }
    size_t bytes = MIN(requested, n->rx_size - n->rx_pos);
    usb_packet_copy(p, n->rx + n->rx_pos, bytes);
    n->rx_pos += bytes;
    if (n->rx_pos == n->rx_size) {
        /* Own encoder: walk the local NDP, excluding its zero terminator. */
        const uint8_t *ndp = n->rx + mn_get16(n->rx + 10);
        size_t table = mn_get16(ndp + 4);
        if (n->profile) { mn_dns_read(n->profile, (table - 12) / 4); }
        for (size_t i = 8; i + 4 < table; i += 4) {
            morph_data_stage(&n->parent, n->rx + mn_get16(ndp + i),
                             mn_get16(ndp + i + 2), MORPH_READ);
        }
        n->rx_size = n->rx_pos = 0;
        qemu_flush_queued_packets(nc);
    }
}

static void mn_bulk_out(MorphNcm *n, USBPacket *p)
{
    MorphNcmSpan spans[MN_FRAMES];
    size_t bytes = usb_packet_size(p);
    if (bytes > sizeof(n->tx) - n->tx_size) {
        n->tx_size = 0;
        p->status = USB_RET_STALL;
        return;
    }
    if (bytes) {
        usb_packet_copy(p, n->tx + n->tx_size, bytes);
        n->tx_size += bytes;
    }
    if (n->tx_size < MN_NTH) {
        n->tx_size = 0;
        return;
    }
    size_t declared = mn_get16(n->tx + 8);
    if (bytes && !(bytes % mn_mps(n)) && n->tx_size < sizeof(n->tx) &&
        (declared == 0 || n->tx_size < declared)) {
        return;
    }
    unsigned count = mn_decode(n->tx, n->tx_size, spans);
    n->tx_size = 0;
    if (!count) {
        morph_framing_event(&n->parent, false);
        return;
    }
    for (unsigned i = 0; i < count; i++) {
        const uint8_t *frame = n->tx + spans[i].offset;
        if (n->profile) { mn_dns_observe(n->profile, frame, spans[i].length, true); }
        morph_data_stage(&n->parent, frame, spans[i].length, MORPH_OUT);
        qemu_send_packet(qemu_get_queue(n->parent.nic), frame, spans[i].length);
    }
}

static void mn_data(USBDevice *dev, USBPacket *p)
{
    MorphNcm *n = (MorphNcm *)dev;
    if (p->pid == USB_TOKEN_IN && p->ep->nr == 1 && dev->config) {
        mn_notify(n, p);
    } else if (!dev->config || !n->active || p->ep->nr != 2) {
        p->status = USB_RET_STALL;
    } else if (p->pid == USB_TOKEN_OUT) {
        mn_bulk_out(n, p);
    } else if (p->pid == USB_TOKEN_IN) {
        mn_bulk_in(n, p);
    } else {
        p->status = USB_RET_STALL;
    }
}

static NetClientInfo morph_ncm_net_info = {
    .type = NET_CLIENT_DRIVER_NIC,
    .size = sizeof(NICState),
    .receive = mn_receive,
    .cleanup = usbnet_cleanup,
};

/* Reuse only the CDC Ethernet functional descriptor and endpoints. The
 * control subclass, data protocol, header and NCM functional descriptor
 * are specific to CDC-NCM. No OS driver files are supplied by MORPH. */
static void mn_descriptors(USBDescDevice *device, USBDescConfig *config,
                           USBDescIface *ifs, USBDescEndpoint *eps, bool high)
{
    static USBDescOther descriptors[4];
    static uint8_t header[] = { 5, USB_DT_CS_INTERFACE, USB_CDC_HEADER_TYPE, 0x20, 1 };
    static uint8_t ncm[] = { 6, USB_DT_CS_INTERFACE, 0x1a, 0, 1, 1 };
    descriptors[0].data = header;
    descriptors[1] = desc_iface_cdc[0].descs[1]; /* union */
    descriptors[2] = desc_iface_cdc[0].descs[2]; /* Ethernet */
    descriptors[3].data = ncm;
    QEMU_BUILD_BUG_ON(ARRAY_SIZE(desc_iface_cdc) != 3);
    memcpy(ifs, desc_iface_cdc, sizeof(desc_iface_cdc));
    ifs[0].bInterfaceSubClass = 0x0d;
    ifs[0].ndesc = ARRAY_SIZE(descriptors);
    ifs[0].descs = descriptors;
    ifs[1].bInterfaceProtocol = ifs[2].bInterfaceProtocol = 1;
    eps[0] = ifs[0].eps[0];
    eps[0].bInterval = high ? 8 : 16;
    eps[1] = ifs[2].eps[0];
    eps[2] = ifs[2].eps[1];
    eps[1].wMaxPacketSize = eps[2].wMaxPacketSize = high ? 512 : 64;
    ifs[0].eps = eps;
    ifs[2].eps = eps + 1;
    *config = desc_device_net.confs[1];
    config->ifs = ifs;
    *device = desc_device_net;
    device->bDeviceSubClass = 0x0d;
    device->bNumConfigurations = 1;
    device->confs = config;
}

static void mn_realize(USBDevice *dev, Error **errp)
{
    MorphNcm *n = (MorphNcm *)dev;
    mn_reset(dev);
    morph_usb_net_realize(dev, &morph_ncm_net_info);
    if (g_strcmp0(g_getenv("MORPH_EXPERIMENTAL_NCM_PROFILE"), "1") == 0) {
        n->profile = g_new0(MnDnsProfile, 1);
        n->profile_exit.notify = mn_profile_exit;
        qemu_add_exit_notifier(&n->profile_exit);
    }
}

static void mn_class_init(ObjectClass *klass, const void *data)
{
    USBDeviceClass *uc = USB_DEVICE_CLASS(klass);
    static USBDescDevice full, high;
    static USBDescConfig configs[2];
    static USBDescIface ifs[2][3];
    static USBDescEndpoint eps[2][3];
    static USBDescStrings strings;
    static const USBDescMSOS msos = { .CompatibleID = "WINNCM" };
    static USBDesc desc;

    mn_descriptors(&full, &configs[0], ifs[0], eps[0], false);
    mn_descriptors(&high, &configs[1], ifs[1], eps[1], true);
    desc = desc_net;
    desc.full = &full;
    desc.high = &high;
    desc.msos = &msos;
    desc.id.bcdDevice = 0x0200;
    memcpy(strings, usb_net_stringtable, sizeof(strings));
    strings[STRING_SERIALNUMBER] = "MORPH-NCM-1";
    strings[STRING_PRODUCT] = "MORPH CDC-NCM Ethernet";
    desc.str = strings;
    uc->usb_desc = &desc;
    uc->product_desc = strings[STRING_PRODUCT];
    uc->realize = mn_realize;
    uc->unrealize = mn_unrealize;
    uc->handle_attach = usb_desc_attach;
    uc->handle_reset = mn_reset;
    uc->handle_control = mn_control;
    uc->handle_data = mn_data;
    uc->set_interface = mn_interface;
    object_class_property_add_bool(klass, "x-morph-ncm-ready", mn_ready, NULL);
    object_class_property_add_bool(klass, "x-morph-dhcp-ack", morph_rndis_dhcp_seen, NULL);
}

static const TypeInfo morph_ncm_info = {
    .name = TYPE_MORPH_NCM,
    .parent = TYPE_USB_NET,
    .instance_size = sizeof(MorphNcm),
    .class_init = mn_class_init,
};
