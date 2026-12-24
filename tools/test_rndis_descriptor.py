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
#include <stddef.h>
#include <string.h>
#define MIN(a,b) ((a)<(b)?(a):(b))
#define VendorDeviceRequest 0xc000
#define VendorInterfaceRequest 0xc100
#define USB_RET_SUCCESS 0
typedef struct { int count, status; } USBDevice;
typedef struct { int actual_length, status; } USBPacket;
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
    USBDevice dev = {40, 0};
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
    def test_partial_compatible_id_responses(self):
        compiler = shutil.which('clang') or shutil.which('cc')
        if not compiler:
            self.skipTest('C compiler not on PATH')
        start = ADAPTER.index('static void morph_rndis_control(')
        end = ADAPTER.index('static void morph_rndis_class_init(')
        with tempfile.TemporaryDirectory() as name:
            source = Path(name)/'descriptor.c'
            exe = Path(name)/'descriptor.exe'
            source.write_text(STUB + ADAPTER[start:end] + CASES, encoding='ascii')
            subprocess.run([compiler, '-std=c11', '-Wall', '-Wextra', '-Werror', source, '-o', exe],
                           check=True, timeout=30)
            subprocess.run([exe], check=True, timeout=5)
