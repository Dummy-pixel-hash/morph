/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Vendor-defined, non-boot USB HID collection. No keyboard usages, external
 * sockets, files, passthrough or guest pointers. Only explicit QMP hotplug. */
static const uint8_t mc_hid_report[] = {
    0x06, MC_PAGE & 255, MC_PAGE >> 8, 0x09, 1, 0xa1, 1, /* application */
    0x15, 0, 0x26, 255, 0, 0x75, 8,                    /* unsigned bytes */
    0x85, MC_ID, 0x09, 2, 0x96, (sizeof(MorphClipReport) - 1) & 255,
    (sizeof(MorphClipReport) - 1) >> 8, 0xb1, 2,       /* bidirectional feature */
    0x85, 2, 0x09, 3, 0x95, 1, 0x81, 2, 0xc0,         /* inert input */
};
static const uint8_t mc_hid_desc[] = {
    9, USB_DT_HID, 0x11, 1, 0, 1, USB_DT_REPORT, sizeof(mc_hid_report), 0,
};
static const USBDescIface mc_interface = {
    .bInterfaceClass = USB_CLASS_HID, .bNumEndpoints = 1,
    .ndesc = 1, .descs = (USBDescOther[]) { { .data = mc_hid_desc } },
    .eps = (USBDescEndpoint[]) { {
        .bEndpointAddress = USB_DIR_IN | 1, .bmAttributes = USB_ENDPOINT_XFER_INT,
        .wMaxPacketSize = 2, .bInterval = 100,
    } },
};
static const USBDescDevice mc_device = {
    .bcdUSB = 0x0110, .bMaxPacketSize0 = 64, .bNumConfigurations = 1,
    .confs = (USBDescConfig[]) { {
        .bNumInterfaces = 1, .bConfigurationValue = 1, .bmAttributes = USB_CFG_ATT_ONE,
        .bMaxPower = 1, .nif = 1, .ifs = &mc_interface,
    } },
};
static const USBDesc mc_desc = {
    .id = { .idVendor = MC_VID, .idProduct = MC_PID, .bcdDevice = 0x0100,
            .iManufacturer = 1, .iProduct = 2, .iSerialNumber = 3 },
    .full = &mc_device,
    .str = (USBDescStrings) { NULL, "MORPH", "MORPH Text Clipboard", "MORPH-CLIP-1" },
};

/* BQL only. Use the single disk-boot viewer, never a global host handle. */
static MorphView *mc_view(void)
{
    Object *obj = object_resolve_path_type("/machine/peripheral/morph-ramfb", TYPE_RAMFB_DEVICE, NULL);
    return obj ? RAMFB(obj)->view : NULL;
}

typedef struct MorphClipDevice {
    USBDevice parent;
    bool direct;
} MorphClipDevice;

static const Property mc_properties[] = {
    DEFINE_PROP_BOOL("x-morph-direct-clipboard", MorphClipDevice, direct, false),
};

static void mc_realize(USBDevice *dev, Error **errp)
{
    MorphView *v = mc_view();
    if (!v || !g_atomic_int_get(&v->input.enabled) || v->clip.attached) {
        error_setg(errp, "MORPH clipboard requires one armed native viewer");
        return;
    }
    usb_desc_create_serial(dev);
    usb_desc_init(dev);
    AcquireSRWLockExclusive(&v->clip.lock);
    v->clip.attached = true;
    /* Only the freshly approved host device carries this one-use grant. */
    v->clip_grant = ((MorphClipDevice *)dev)->direct && !v->clip.prompt_used;
    mc_reset_locked(&v->clip, false);
    ReleaseSRWLockExclusive(&v->clip.lock);
    SetEvent(v->changed);
}

static void mc_unrealize(USBDevice *dev)
{
    MorphView *v = mc_view();
    if (v) {
        AcquireSRWLockExclusive(&v->clip.lock);
        v->clip.attached = false;
        v->clip_grant = false;
        mc_reset_locked(&v->clip, false);
        ReleaseSRWLockExclusive(&v->clip.lock);
        SetEvent(v->changed);
    }
    SecureZeroMemory(dev->data_buf, sizeof(dev->data_buf));
}

static void mc_device_reset(USBDevice *dev)
{
    MorphView *v = mc_view();
    if (v) {
        /* USB enumeration resets the device before the user can connect.
         * Revoke every handshake/session; never reissue a used Start grant. */
        AcquireSRWLockExclusive(&v->clip.lock);
        if (v->clip.prompt_used) { v->clip_grant = false; }
        mc_reset_locked(&v->clip, false);
        ReleaseSRWLockExclusive(&v->clip.lock);
        SetEvent(v->changed);
    }
    SecureZeroMemory(dev->data_buf, sizeof(dev->data_buf));
}

static void mc_control(USBDevice *dev, USBPacket *p, int request,
                       int value, int index, int length, uint8_t *data)
{
    if (usb_desc_handle_control(dev, p, request, value, index, length, data) >= 0) {
        return;
    }
    if (!index && request == (InterfaceRequest | USB_REQ_GET_DESCRIPTOR)) {
        if (value == (USB_DT_HID << 8) || value == (USB_DT_REPORT << 8)) {
            bool report = value == (USB_DT_REPORT << 8);
            size_t size = report ? sizeof(mc_hid_report) : sizeof(mc_hid_desc);
            p->actual_length = MIN((size_t)length, size);
            memcpy(data, report ? mc_hid_report : mc_hid_desc, p->actual_length);
            return;
        }
    }
    if (!dev->config || index) { goto stall; }
    if (request == HID_SET_IDLE && !length) { return; }
    if (request == HID_GET_IDLE && length == 1) {
        data[0] = 0;
        p->actual_length = 1;
        return;
    }
    if (request == HID_GET_REPORT && value == 0x0102 && length == 2) {
        data[0] = 2; data[1] = 0; p->actual_length = 2;
        return;
    }
    if (value == (0x0300 | MC_ID) && length == sizeof(MorphClipReport) &&
        (request == HID_GET_REPORT || request == HID_SET_REPORT)) {
        MorphView *v = mc_view();
        bool get = request == HID_GET_REPORT;
        MorphClipReport r = mc_report(MC_OFF, 0);
        bool ok = get;
        if (!get) { memcpy(&r, data, sizeof(r)); }
        if (v && runstate_is_running() && g_atomic_int_get(&v->input.enabled) &&
            !g_atomic_int_get(&v->presentation_failed)) {
            ok = mc_transfer(&v->clip, &r, get, GetTickCount64());
            if (ok && !get && r.kind == MC_REQUEST) {
                /* Never block QEMU on a dialog or send guest-controlled text. */
                ok = v->render_hwnd && PostMessageW(v->render_hwnd, MORPH_CLIP_REQUEST, r.serial, 0);
            } else if (ok && !get && !g_atomic_int_exchange(&v->clip_changed, 1)) {
                /* Wake immediately for a guest copy or ACK; never queue clipboard contents. */
                SetEvent(v->changed);
            }
        }
        if (get) {
            memcpy(data, &r, sizeof(r));
            p->actual_length = sizeof(r);
        } else {
            SecureZeroMemory(data, sizeof(r));
        }
        SecureZeroMemory(&r, sizeof(r));
        if (ok) { return; }
    }
stall:
    p->status = USB_RET_STALL;
}

static void mc_data(USBDevice *dev, USBPacket *p)
{
    p->status = p->pid == USB_TOKEN_IN && p->ep->nr == 1 ? USB_RET_NAK : USB_RET_STALL;
}

static void mc_class_init(ObjectClass *klass, const void *opaque)
{
    USBDeviceClass *uc = USB_DEVICE_CLASS(klass);
    DeviceClass *dc = DEVICE_CLASS(klass);
    device_class_set_props(dc, mc_properties);
    uc->realize = mc_realize;
    uc->unrealize = mc_unrealize;
    uc->handle_reset = mc_device_reset;
    uc->handle_attach = usb_desc_attach;
    uc->handle_control = mc_control;
    uc->handle_data = mc_data;
    uc->usb_desc = &mc_desc;
    uc->product_desc = "MORPH Text Clipboard";
    set_bit(DEVICE_CATEGORY_INPUT, dc->categories);
}
static const TypeInfo mc_type = {
    .name = "morph-usb-clipboard", .parent = TYPE_USB_DEVICE,
    .class_init = mc_class_init, .instance_size = sizeof(MorphClipDevice), .secure = true,
};
