"""Generate a minimal AArch64 guest without requiring a cross-compiler.

Serial markers: A=execution/UART, B=RAM round trip, C=virtual counter
advances, PASS=all checks completed, FAIL=RAM/counter check failed.
This does not test interrupt delivery or Windows compatibility.
"""
import pathlib
import struct
import sys

words = []
labels = {}
fixups = []

def emit(word):
    words.append(word)

def movz(reg, imm, shift=0, wide=True):
    emit((0xd2800000 if wide else 0x52800000) | ((shift // 16) << 21) | (imm << 5) | reg)

def label(name):
    labels[name] = len(words)

def branch(name, opcode, bits, shift):
    fixups.append((len(words), name, opcode, bits, shift))
    emit(0)

def uart(text):
    for char in text.encode('ascii'):
        movz(1, char, wide=False)
        emit(0xb9000001)  # str w1,[x0]

movz(0, 0x900, 16)  # PL011 at 0x09000000
movz(1, 0x60, wide=False)
emit(0xb9002c01)  # str w1,[x0,#0x2c], 8-bit UART
movz(1, 0x301, wide=False)
emit(0xb9003001)  # str w1,[x0,#0x30], enable UART
uart('A\n')
movz(3, 0x4010, 16)
movz(2, 0x1234)
emit(0xf9000062)  # str x2,[x3]
emit(0xf9400064)  # ldr x4,[x3]
emit(0xca020084)  # eor x4,x4,x2
branch('fail', 0xb5000004, 19, 5)  # cbnz x4
uart('B\n')
emit(0xd53be044)  # mrs x4,CNTVCT_EL0
movz(6, 16, 16)
label('timer')
emit(0xd53be045)  # mrs x5,CNTVCT_EL0
emit(0xca050087)  # eor x7,x4,x5
branch('timer_ok', 0xb5000007, 19, 5)
emit(0xf10004c6)  # subs x6,x6,#1
branch('timer', 0x54000001, 19, 5)  # b.ne
branch('fail', 0x14000000, 26, 0)
label('timer_ok')
uart('C\n')
if '--timer' in sys.argv:
    uart('D\n')  # About to program the virtual timer
    emit(0xd53be006)  # mrs x6,CNTFRQ_EL0
    emit(0xd344fcc6)  # lsr x6,x6,#4 (62.5 ms)
    branch('fail', 0xb4000006, 19, 5)  # cbz x6
    emit(0xd51be306)  # msr CNTV_TVAL_EL0,x6
    movz(8, 3)  # ENABLE | IMASK
    emit(0xd51be328)  # msr CNTV_CTL_EL0,x8
    emit(0xd5033fdf)  # isb
    label('timer_expiration')
    emit(0xd53be327)  # mrs x7,CNTV_CTL_EL0
    branch('timer_expired', 0x37100007, 14, 5)  # tbnz x7,#2 (ISTATUS)
    branch('timer_expiration', 0x14000000, 26, 0)
    label('timer_expired')
    emit(0xd51be33f)  # msr CNTV_CTL_EL0,xzr
    emit(0xd5033fdf)  # isb
    uart('T\n')
uart('PASS\n')
branch('idle', 0x14000000, 26, 0)
label('fail')
uart('FAIL\n')
label('idle')
emit(0xd503207f)  # wfi
branch('idle', 0x14000000, 26, 0)
for index, name, opcode, bits, shift in fixups:
    offset = labels[name] - index
    assert -(1 << (bits - 1)) <= offset < (1 << (bits - 1))
    words[index] = opcode | ((offset & ((1 << bits)-1)) << shift)
if __name__ == '__main__':
    output = pathlib.Path(sys.argv[1])
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(struct.pack('<'+'I'*len(words), *words))
    print(f'Generated {len(words)*4} bytes: {output}')
