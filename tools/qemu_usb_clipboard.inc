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
#ifndef MORPH_CLIP_CONTROL_TEST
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
    uint32_t observed; /* bounded, content-free diagnostics; BQL only */
    uint32_t posted_serial;
    bool posted;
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

#endif /* !MORPH_CLIP_CONTROL_TEST */

/* At most one line per fixed stage over the lifetime of the device. Never
 * report bytes, lengths of text, revisions, error strings or timing. */
enum MorphClipStage {
    MC_GET_OK, MC_GET_PADDED, MC_BAD_ID, MC_BAD_LENGTH, MC_UNAVAILABLE,
    MC_BAD_REPORT, MC_REJECTED, MC_REPEATED, MC_POST_LOST, MC_REQUESTED,
    MC_CONNECTED, MC_NO_CONFIG, MC_BAD_INTERFACE,
};

static void mc_observe(USBDevice *dev, enum MorphClipStage stage)
{
    static const char *const labels[] = {
        "feature-read", "feature-read-larger-buffer", "unexpected-report-id",
        "unexpected-length", "viewer-unavailable", "invalid-report", "session-rejected",
        "duplicate-request", "notification-failed", "request-posted", "handshake-accepted",
        "not-configured", "unexpected-interface",
    };
    MorphClipDevice *device = (MorphClipDevice *)dev;
    uint32_t bit = 1u << stage;
    if (!(device->observed & bit)) {
        device->observed |= bit;
        fprintf(stderr, "MORPH: clipboard HID %s\n", labels[stage]);
        fflush(stderr);
    }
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
    if (!dev->config || index) {
        if (request == HID_GET_REPORT || request == HID_SET_REPORT) {
            mc_observe(dev, index ? MC_BAD_INTERFACE : MC_NO_CONFIG);
        }
        goto stall;
    }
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
    if (request == HID_GET_REPORT || request == HID_SET_REPORT) {
        bool get = request == HID_GET_REPORT;
        if (value != (0x0300 | MC_ID)) {
            mc_observe(dev, MC_BAD_ID);
            goto stall;
        }
        /* For IN, wLength is capacity. A host may round it up to an EP0
         * packet boundary. Never return more than the declared report or
         * accept partial reads as heartbeats. OUT must be exact. */
        if (length < (int)sizeof(MorphClipReport) || length > (int)sizeof(dev->data_buf) ||
            (!get && length != (int)sizeof(MorphClipReport))) {
            mc_observe(dev, MC_BAD_LENGTH);
            goto stall;
        }
        MorphView *v = mc_view();
        MorphClipReport r = mc_report(MC_OFF, 0);
        bool ok = get;
        if (!get) {
            memcpy(&r, data, sizeof(r));
            SecureZeroMemory(data, sizeof(r));
            if (!mc_valid(&r)) {
                mc_observe(dev, MC_BAD_REPORT);
                SecureZeroMemory(&r, sizeof(r));
                goto stall;
            }
        }
        if (v && runstate_is_running() && g_atomic_int_get(&v->input.enabled) &&
            !g_atomic_int_get(&v->presentation_failed)) {
            ok = mc_transfer(&v->clip, &r, get, GetTickCount64());
            if (get) {
                mc_observe(dev, length == (int)sizeof(r) ? MC_GET_OK : MC_GET_PADDED);
            } else if (r.kind == MC_REQUEST && ok) {
                /* Never block QEMU on a dialog or send guest-controlled text. */
                ok = v->render_hwnd && PostMessageW(v->render_hwnd, MORPH_CLIP_REQUEST, r.serial, 0);
                MorphClipDevice *device = (MorphClipDevice *)dev;
                device->posted = ok;
                device->posted_serial = r.serial;
                mc_observe(dev, ok ? MC_REQUESTED : MC_POST_LOST);
            } else if (!ok) {
                /* A duplicate notification can race the UI thread. An ACK
                 * here is transport-only: no second prompt or permission. */
                MorphClipDevice *device = (MorphClipDevice *)dev;
                AcquireSRWLockShared(&v->clip.lock);
                ok = r.kind == MC_REQUEST && device->posted && device->posted_serial == r.serial &&
                     v->clip.attached && v->clip.prompt_used &&
                     v->clip.offer.kind == MC_OFF && r.serial == v->clip.offer.serial;
                ReleaseSRWLockShared(&v->clip.lock);
                mc_observe(dev, ok ? MC_REPEATED : MC_REJECTED);
            } else {
                if (r.kind == MC_HELLO) { mc_observe(dev, MC_CONNECTED); }
                if (!g_atomic_int_exchange(&v->clip_changed, 1)) { SetEvent(v->changed); }
            }
        } else {
            mc_observe(dev, MC_UNAVAILABLE);
        }
        if (get) {
            memcpy(data, &r, sizeof(r));
            p->actual_length = sizeof(r);
        }
        SecureZeroMemory(&r, sizeof(r));
        if (ok) { return; }
    }
stall:
    p->status = USB_RET_STALL;
}

#ifndef MORPH_CLIP_CONTROL_TEST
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
#endif /* !MORPH_CLIP_CONTROL_TEST */
