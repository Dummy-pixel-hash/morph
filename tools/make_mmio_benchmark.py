"""Fixed-workload AArch64 MMIO versus RAM benchmark, without IRQs.
Load at 0x40200000. Inspect X20 (counter start), X21 (counter end),
X22 (counter frequency) and X23 (completed iterations) after PASS.
"""
import argparse
import pathlib
import struct

p = argparse.ArgumentParser(description=__doc__)
p.add_argument('output', type=pathlib.Path)
p.add_argument('--mode', choices=['ram','uart','spin'], required=True)
p.add_argument('--count', type=int, default=4096)
p.add_argument('--timer', choices=['off','masked','pending','future-masked','future-unmasked'], default='off')
a = p.parse_args()
assert 1 <= a.count <= 65535
words = []
def emit(w): words.append(w)
def mov(r,v):
    emit(0xd2800000 | ((v & 0xffff) << 5) | r)
    if v >> 16: emit(0xf2a00000 | (((v >> 16) & 0xffff) << 5) | r)
def uart(s):
    for c in s.encode('ascii'):
        mov(1,c)
        emit(0xb9000001)
mov(0,0x09000000)
mov(1,0x60)
emit(0xb9002c01)
mov(1,0x301)
emit(0xb9003001)
mov(2,0x40100000 if a.mode=='ram' else 0x09000000)
mov(3,a.count)
mov(23,0)
uart('START\n')
if a.timer != 'off':
    emit(0xd5034fdf)  # Keep CPU exceptions masked
    mov(7, 0x40000000 if a.timer.startswith('future-') else 1)
    emit(0xd51be307)  # CNTV_TVAL_EL0
    mov(7, 3 if a.timer in ('masked','future-masked') else 1)
    emit(0xd51be327)  # CNTV_CTL_EL0
    emit(0xd5033fdf)
    if a.timer == 'future-unmasked':
        emit(0xd50342ff)  # unmask IRQ; deadline remains far beyond workload
        emit(0xd5033fdf)
emit(0xd53be016)  # CNTFRQ_EL0 x22
emit(0xd5033fdf)  # ISB
emit(0xd53be054)  # CNTVCT_EL0 x20
loop = len(words)
if a.mode != 'spin':
    emit(0xb9401844)  # ldr w4,[x2,#0x18]
    emit(0xd5033dbf)  # dmb ld
    emit(0xb9403045)  # ldr w5,[x2,#0x30]
    emit(0xd5033dbf)
else:
    emit(0xd503201f)
emit(0x910006f7)  # add x23,x23,#1
emit(0xf1000463)  # subs x3,x3,#1
emit(0x54000001 | (((loop-len(words)) & 0x7ffff)<<5))
emit(0xd5033fdf)
emit(0xd53be055)  # CNTVCT_EL0 x21
uart('PASS\n')
emit(0xd503207f)
emit(0x17ffffff)
a.output.parent.mkdir(parents=True,exist_ok=True)
a.output.write_bytes(struct.pack('<'+'I'*len(words),*words))
