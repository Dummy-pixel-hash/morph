"""Exercise the MORPH OS descriptor completion against synthetic USB replies."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from patch_qemu_network import ADAPTER


STUB = r'''
#include <assert.h>
#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>
#include <string.h>
#define MIN(a,b) ((a)<(b)?(a):(b))
#define VendorDeviceRequest 0xc000
#define VendorInterfaceRequest 0xc100
#define USB_RET_SUCCESS 0
#define USB_RET_STALL -3
#define USB_NET(d) (d)
#define USB_DIR_IN 0x80
#define USB_TOKEN_IN 1
#define USB_TOKEN_OUT 0
#define EndpointRequest 0x8200
#define EndpointOutRequest 0x0200
#define USB_REQ_CLEAR_FEATURE 1
#define USB_REQ_GET_STATUS 0
typedef struct { int count, status; bool configured; } USBDevice;
typedef struct { int actual_length, status; } USBPacket;
typedef struct { bool halted; } USBEndpoint;
static USBEndpoint endpoints[2][3];
static bool is_rndis(USBDevice *dev) { return dev->configured; }
static USBEndpoint *usb_ep_get(USBDevice *dev, int pid, int ep)
{
    assert(dev->configured && (ep==2 || (pid==USB_TOKEN_IN && ep==1)));
    return &endpoints[pid][ep];
}
static void usb_ep_set_halted(USBDevice *dev, int pid, int ep, bool halted)
{
    usb_ep_get(dev,pid,ep)->halted = halted;
}
static void usb_net_handle_control(USBDevice *dev, USBPacket *p, int request,
                                   int value, int index, int length, uint8_t *data)
{
    (void)request; (void)value; (void)index;
    p->actual_length = MIN(length, dev->count);
    p->status = dev->status;
    memset(data, 0, p->actual_length);
    if (p->actual_length >= 23) { memcpy(data + 18, "RNDIS", 5); }
}
'''

CASES = r'''
int main(void)
{
    uint8_t data[64];
    USBPacket p = {0};
    USBDevice dev = {40, 0, true};
    const int addresses[] = {0x02, 0x81, 0x82};
    for (unsigned i=0; i<3; ++i) {
        const int address = addresses[i];
        const int pid = (address & 0x80) ? USB_TOKEN_IN : USB_TOKEN_OUT;
        USBEndpoint *ep = &endpoints[pid][address & 15];
        ep->halted = true;
        morph_rndis_control(&dev,&p,0x8200,0,address,2,data);
        assert(p.status==0 && p.actual_length==2 && data[0]==1 && data[1]==0);
        morph_rndis_control(&dev,&p,0x0201,0,address,0,NULL);
        assert(p.status==0 && p.actual_length==0 && !ep->halted);
        morph_rndis_control(&dev,&p,0x8200,0,address,2,data);
        assert(p.status==0 && p.actual_length==2 && data[0]==0 && data[1]==0);
    }
    endpoints[0][2].halted = endpoints[1][2].halted = true;
    morph_rndis_control(&dev,&p,0x0201,0,0x82,0,NULL);
    assert(endpoints[0][2].halted && !endpoints[1][2].halted);
    const int bad[] = {0, 1, 0x80, 0x83, 0x92, 0x102, 0xffff};
    for (unsigned i=0; i<sizeof(bad)/sizeof(bad[0]); ++i) {
        morph_rndis_control(&dev,&p,0x0201,0,bad[i],0,NULL);
        assert(p.status==USB_RET_STALL && p.actual_length==0);
    }
    morph_rndis_control(&dev,&p,0x0201,1,2,0,NULL);
    assert(p.status==USB_RET_STALL);
    morph_rndis_control(&dev,&p,0x0201,0,2,1,NULL);
    assert(p.status==USB_RET_STALL);
    morph_rndis_control(&dev,&p,0x8200,0,2,1,NULL);
    assert(p.status==USB_RET_STALL);
    dev.configured = false;
    morph_rndis_control(&dev,&p,0x0201,0,2,0,NULL);
    assert(p.status==USB_RET_STALL && endpoints[0][2].halted);
    dev.configured = true;
    const int requests[] = {VendorDeviceRequest | 'Q', VendorInterfaceRequest | 'Q', 0x2122};
    for (int r = 0; r < 3; r++) {
        for (int length = 0; length <= 64; length++) {
            for (int index = 4; index <= 5; index++) {
                for (int status = 0; status <= 1; status++) {
                    dev.status = status;
                    memset(data, 0xa5, sizeof(data));
                    morph_rndis_control(&dev, &p, requests[r], 0, index, length, data);
                    assert(p.actual_length == MIN(40, length));
                    assert(p.status == status);
                    for (int i = 26; i < 64; i++) {
                        uint8_t expected = i >= p.actual_length ? 0xa5 : 0;
                        if (!status && r < 2 && index == 4 && i < 34 && i < p.actual_length) {
                            expected = "5162001"[i-26];
                        }
                        assert(data[i] == expected);
                    }
                }
            }
        }
    }
    return 0;
}
'''


class DescriptorTests(unittest.TestCase):
    def test_endpoint_halts_and_partial_compatible_id_responses(self):
        compiler = shutil.which('clang') or shutil.which('cc')
        if not compiler:
            self.skipTest('C compiler not on PATH')
        start = ADAPTER.index('static void morph_endpoint_control(')
        end = ADAPTER.index('static void morph_rndis_class_init(')
        with tempfile.TemporaryDirectory() as name:
            source = Path(name)/'descriptor.c'
            exe = Path(name)/'descriptor.exe'
            source.write_text(STUB + ADAPTER[start:end] + CASES, encoding='ascii')
            subprocess.run([compiler, '-std=c11', '-Wall', '-Wextra', '-Werror', source, '-o', exe],
                           check=True, timeout=30)
            subprocess.run([exe], check=True, timeout=5)
