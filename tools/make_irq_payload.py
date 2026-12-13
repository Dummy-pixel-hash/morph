"""Bare-metal GICv3 virtual timer IRQ test for QEMU virt, EL1h.

Load at 0x40200000. UART markers: A=execution, G=GIC configured,
W=waiting for IRQ, I=virtual timer IRQ acknowledged, PASS=success.
No firmware, disk, network or host configuration changes.
"""
import pathlib
import struct
import sys

words = []
labels = {}
fixups = []

def emit(w):
    words.append(w)

def mov(reg, value):
    emit(0xd2800000 | ((value & 0xffff) << 5) | reg)
    for shift in (16, 32, 48):
        part = (value >> shift) & 0xffff
        if part:
            emit(0xf2800000 | ((shift // 16) << 21) | (part << 5) | reg)

def msr(op0, op1, crn, crm, op2, reg):
    emit(0xd5100000 | (op0 << 19) | (op1 << 16) | (crn << 12) | (crm << 8) | (op2 << 5) | reg)

def mrs(op0, op1, crn, crm, op2, reg):
    emit(0xd5300000 | (op0 << 19) | (op1 << 16) | (crn << 12) | (crm << 8) | (op2 << 5) | reg)

def store(reg, base, offset=0, byte=False):
    scale = 1 if byte else 4
    assert offset % scale == 0 and offset // scale < 4096
    emit((0x39000000 if byte else 0xb9000000) | ((offset // scale) << 10) | (base << 5) | reg)

def load(reg, base, offset=0):
    assert offset % 4 == 0
    emit(0xb9400000 | ((offset // 4) << 10) | (base << 5) | reg)

def label(name):
    labels[name] = len(words)

def branch(name, opcode=0x14000000, bits=26, shift=0):
    fixups.append((len(words), name, opcode, bits, shift))
    emit(0)

def uart(text):
    for c in text.encode('ascii'):
        mov(1, c)
        store(1, 0)

def isb():
    emit(0xd5033fdf)

def dsb():
    emit(0xd5033f9f)

def counter_bracket(first):
    # Read the guest-visible physical, virtual, physical counts in order.
    # Do not assume the guest physical count has the host clock's origin.
    for register, op2 in enumerate((1, 2, 1), first):
        isb()
        mrs(3, 3, 14, 0, op2, register)
    isb()

bracket = '--counter-bracket' in sys.argv
if bracket and not ('--counter-continuity' in sys.argv and '--counter-no-mmio' in sys.argv
                    and '--physical-timer' not in sys.argv):
    raise SystemExit('Counter bracket requires the virtual counter-only no-MMIO workload')

dual_mmio = '--dual-mmio' in sys.argv
dual_timer = dual_mmio or '--dual-wfi' in sys.argv
if dual_timer and set(sys.argv[2:]) != {'--dual-mmio' if dual_mmio else '--dual-wfi',
                                     '--absolute', '--periodic', '--stress',
                                     '--very-slow-period', '--quiet-irq', '--no-callback'}:
    raise SystemExit('Dual timer requires the fixed absolute 64-IRQ profile')
if not dual_timer:
    mov(0, 0x09000000)
    mov(1, 0x60)
    store(1, 0, 0x2c)
    mov(1, 0x301)
    store(1, 0, 0x30)
    uart('A\n')
# EL1 exception vector table at 0x40200800.
mov(12, 0x40200800)
msr(3, 0, 12, 0, 0, 12)
isb()
# Dual mode gets the VP's own redistributor frames in x10/x11 from WHP setup.
mov(9, 0x08000000)
if not dual_timer:
    mov(10, 0x080a0000)
    mov(11, 0x080b0000)
store(31, 10, 0x14)  # GICR_WAKER: clear ProcessorSleep
label('wake')
load(7, 10, 0x14)
branch('wake', 0x37100007, 14, 5)  # tbnz w7,#2 (ChildrenAsleep)
sp804 = '--sp804' in sys.argv
external = '--external-irq' in sys.argv or sp804
external_timer = '--external-with-timer' in sys.argv
external_ppi = '--external-ppi' in sys.argv
software_ppi = '--software-ppi' in sys.argv
assert not software_ppi or (external and not external_ppi and not external_timer and not sp804)
assert not external_ppi or (external and not sp804 and not external_timer)
assert not external_timer or (external and not sp804 and '--absolute' in sys.argv)
physical_timer = '--physical-timer' in sys.argv
assert not (physical_timer and external), 'physical timer test must not use external interrupts'
timer_crm = 2 if physical_timer else 3
counter_op2 = 1 if physical_timer else 2
spi = 43 if sp804 else 32
assert not sp804 or ('--periodic' in sys.argv and '--absolute' in sys.argv and '--early-eoi' not in sys.argv and '--rearm-before-eoi' not in sys.argv)
timer_ppi = 30 if physical_timer or '--alternate-ppi' in sys.argv else 27
mov(1, 1 << timer_ppi)
store(1, 11, 0x80)   # GICR_IGROUPR0: timer PPI as group 1
store(1, 11, 0x180)  # GICR_ICENABLER0
store(1, 11, 0x280)  # GICR_ICPENDR0
mov(2, 0x80)
store(2, 11, 0x400 + timer_ppi, byte=True)  # PPI 27 priority
if '--edge-timer' in sys.argv:
    # Diagnostic only: request edge-triggered PPI configuration while disabled.
    # Architectural timers normally require level triggering.
    mov(2, 2 << (2 * (timer_ppi - 16)))
    store(2, 11, 0xc04)  # GICR_ICFGR1
if not external_timer:
    store(1, 11, 0x100)  # GICR_ISENABLER0
if external and not external_ppi:
    # External SPI, group 1, routed to affinity 0.
    mov(1, 1 << (spi - 32))
    store(1, 9, 0x84)
    store(1, 9, 0x184)
    store(1, 9, 0x284)
    mov(2, 0x80)
    store(2, 9, 0x400 + spi, byte=True)
    mov(2, 0 if sp804 else 2)
    store(2, 9, 0xc08)
    mov(2, 0x08006000 + 8 * spi)
    store(31, 2)
    store(31, 2, 4)
    store(1, 9, 0x104)
dsb()
mov(1, 0x13)
store(1, 9)  # GICD_CTLR: affinity routing and group enable
label('distributor_ready')
load(7, 9)
branch('distributor_ready', 0x37f80007, 14, 5)  # tbnz w7,#31 (RWP)
# CPU interface, system register access and priority mask.
mov(1, 1)
msr(3, 0, 12, 12, 5, 1)  # ICC_SRE_EL1
isb()
mov(1, 0xff)
msr(3, 0, 4, 6, 0, 1)  # ICC_PMR_EL1
mov(1, 0)
msr(3, 0, 12, 12, 3, 1)  # ICC_BPR1_EL1
split_eoi = '--split-eoi' in sys.argv
assert not split_eoi or ('--early-eoi' not in sys.argv and '--rearm-before-eoi' not in sys.argv)
if split_eoi:
    mov(1, 2)  # ICC_CTLR_EL1.EOImode=1
msr(3, 0, 12, 12, 4, 1)  # ICC_CTLR_EL1
mov(1, 1)
msr(3, 0, 12, 12, 7, 1)  # ICC_IGRPEN1_EL1
isb()
if dual_timer:
    mrs(3, 0, 0, 0, 5, 19)  # MPIDR_EL1
    mov(20, 0)  # maximum observed IRQ lateness
    label('dual_ready')
    store(2, 3)  # host barrier before either VP starts its timer
else:
    uart('G\nW\n')
# Program virtual timer to expire after 1/16 second.
mrs(3, 3, 14, 0, 0, 6)  # CNTFRQ_EL0
emit(0xd344fcc6 if '--very-slow-period' in sys.argv else (0xd346fcc6 if '--slow-period' in sys.argv else (0xd34afcc6 if '--stress' in sys.argv else 0xd344fcc6)))
mrs(3, 3, 14, 0, 0, 26)  # Record architectural counter frequency
mrs(3, 3, 14, 0, counter_op2, 24)  # Record starting counter
if '--absolute' in sys.argv:
    mrs(3, 3, 14, 0, counter_op2, 17)
    if '--delayed-first-irq' in sys.argv:
        emit(0x8b061231)  # add x17,x17,x6,lsl #4: initial deadline 1 second away
    else:
        emit(0x8b060231)  # add x17,x17,x6
    msr(3, 3, 14, timer_crm, 2, 17)
else:
    msr(3, 3, 14, timer_crm, 0, 6)
mov(8, (3 if '--external-timer-masked' in sys.argv else 1) if external_timer else (0 if external else 1))
msr(3, 3, 14, timer_crm, 1, 31 if '--counter-continuity' in sys.argv else 8)  # Keep counter-only control disabled
isb()
if sp804:
    mov(21, 0x090d0000)
    store(31, 21, 8)  # disable
    mov(1, 1)
    store(1, 21, 12)  # clear
    mov(1, 62500)
    store(1, 21)  # 62.5 ms at 1 MHz
    mov(1, 0xe2)
    store(1, 21, 8)  # periodic, 32-bit, interrupt enable
    dsb()
if '--retry-mmio' in sys.argv:
    mov(19, 0x09001000)
    mov(20, 0x09002000)
mov(13, 0)  # Count delivered interrupts
mov(16, 0)  # Count foreground loop iterations
if '--counter-continuity' not in sys.argv:
    emit(0xd50342ff)  # msr daifclr,#2: unmask IRQ
if '--timer-state-transitions' in sys.argv:
    assert '--absolute' in sys.argv and '--periodic' in sys.argv
    # Hold an expired timer masked, then disabled. Neither state may deliver an IRQ.
    mov(20, 3)
    msr(3, 3, 14, timer_crm, 1, 20)
    isb()
    for phase in ('masked', 'disabled'):
        if phase == 'disabled':
            msr(3, 3, 14, timer_crm, 1, 31)
            isb()
        mrs(3, 3, 14, 0, counter_op2, 18)
        emit(0x8b060652)  # add x18,x18,x6,lsl #1
        label('hold_' + phase)
        branch('fail', 0xb500000d, 19, 5)  # cbnz x13
        mrs(3, 3, 14, 0, counter_op2, 22)
        emit(0xeb1202df)  # cmp x22,x18
        branch('hold_' + phase, 0x54000003, 19, 5)  # b.lo
    mrs(3, 3, 14, 0, counter_op2, 17)
    emit(0x8b060231)  # add x17,x17,x6
    msr(3, 3, 14, timer_crm, 2, 17)
    msr(3, 3, 14, timer_crm, 1, 8)
    isb()
if '--counter-continuity' in sys.argv:
    emit(0xd5034fdf)  # Mask all exceptions
    msr(3, 3, 14, timer_crm, 1, 31)
    isb()
    if bracket:
        counter_bracket(2)  # x2..4 at workload entry
    mov(19, 10000000 if '--counter-no-mmio' in sys.argv else 4096)
    mrs(3, 3, 14, 0, counter_op2, 24)
    mov(20, 1920000)  # Maximum permitted sample interval: 100 ms
    mov(21, 0)  # Guest-observed discontinuity count
    if '--counter-no-mmio' in sys.argv:
        for reg in (9, 10, 11, 12, 15):
            mov(reg, 0)
    emit(0xaa1803f1)  # mov x17,x24: previous sample
    label('counter_loop')
    isb()
    mrs(3, 3, 14, 0, counter_op2, 22)
    isb()
    mrs(3, 3, 14, 0, counter_op2, 23)
    emit(0xcb1102d2)  # sub x18,x22,x17
    emit(0xeb14025f)  # cmp x18,x20
    branch('counter_bad', 0x54000008, 19, 5)  # b.hi
    emit(0xcb1602f2)  # sub x18,x23,x22
    emit(0xeb14025f)  # cmp x18,x20
    branch('counter_good', 0x54000009, 19, 5)  # b.ls
    label('counter_bad')
    emit(0x910006b5)  # add x21,x21,#1
    if '--counter-no-mmio' in sys.argv:
        if bracket:
            counter_bracket(5)  # x5..7 after the latest detected anomaly
        emit(0xaa1103e9)  # mov x9,x17: previous sample
        emit(0xaa1603ea)  # mov x10,x22: first sample
        emit(0xaa1703eb)  # mov x11,x23: second sample
        emit(0xeb1102df)  # cmp x22,x17
        branch('counter_backward', 0x54000003, 19, 5)  # b.lo
        emit(0xeb1602ff)  # cmp x23,x22
        branch('counter_backward', 0x54000003, 19, 5)
        emit(0xcb1102f2)  # sub x18,x23,x17
        emit(0xeb0c025f)  # cmp x18,x12
        branch('counter_good', 0x54000009, 19, 5)
        emit(0xaa1203ec)  # mov x12,x18: maximum forward delta
        branch('counter_good')
        label('counter_backward')
        emit(0x910005ef)  # add x15,x15,#1
    label('counter_good')
    emit(0xaa1703f1)  # mov x17,x23
    if '--counter-no-mmio' not in sys.argv:
        load(14, 0, 0x18)
    emit(0x91000610)  # Increment foreground count
    emit(0xf1000673)  # Decrement remaining iterations
    branch('counter_loop', 0x54000001, 19, 5)
    branch('done')
label('wait')
if '--one-then-poll' in sys.argv:
    branch('post_irq', 0xb500000d, 19, 5)  # cbnz x13
emit(0x91000610)  # add x16,x16,#1
if '--poll' in sys.argv:
    timer_guard = '--timer-mask-mmio' in sys.argv or '--timer-disable-mmio' in sys.argv
    if timer_guard:
        emit(0xd50342df)  # mask IRQ while changing timer state
        mov(20, 3 if '--timer-mask-mmio' in sys.argv else 0)
        msr(3, 3, 14, timer_crm, 1, 20)
        isb()
    if '--mask-mmio' in sys.argv:
        emit(0xd50342df)  # msr daifset,#2: mask IRQ around MMIO
    if '--sample-ctl' in sys.argv:
        mrs(3, 3, 14, timer_crm, 1, 21)  # Guest-observed CNTV_CTL
        mrs(3, 3, 14, 0, counter_op2, 22)
    if '--poll-store' in sys.argv:
        store(14, 0, 0x18)  # Synthetic write-interception experiment
    else:
        load(14, 19 if '--retry-mmio' in sys.argv else (12 if '--poll-ram' in sys.argv else 0), 0x18)  # RAM or UARTFR
    if '--no-barriers' not in sys.argv:
        emit(0xd5033dbf)  # dmb ld
    if '--single-load' not in sys.argv:
        if '--sample-ctl' in sys.argv:
            mrs(3, 3, 14, timer_crm, 1, 21)
            mrs(3, 3, 14, 0, counter_op2, 22)
        if '--poll-store' in sys.argv:
            store(14, 0, 0x30)
        else:
            load(14, 20 if '--retry-mmio' in sys.argv else (12 if '--poll-ram' in sys.argv else 0), 0x30)  # RAM or UARTCR
        if '--no-barriers' not in sys.argv:
            emit(0xd5033dbf)
    if '--four-loads' in sys.argv:
        load(14, 0, 0x18)
        load(14, 0, 0x30)
    if timer_guard:
        msr(3, 3, 14, timer_crm, 1, 8)  # restore timer enable
        isb()
        emit(0xd50342ff)
        isb()
    if '--mask-mmio' in sys.argv:
        emit(0xd50342ff)  # msr daifclr,#2
        isb()
elif dual_mmio:
    label('dual_read')
    load(14, 3, 0x18)  # x3 is the synthetic UART base on both VPs
    emit(0x710241df)  # cmp w14,#0x90
    branch('fail', 0x54000001, 19, 5)  # b.ne
elif '--spin' not in sys.argv:
    emit(0xd503207f)  # wfi
branch('wait')
if '--one-then-poll' in sys.argv:
    label('post_irq')
    mov(16, 0)
    mov(19, 4096)
    mrs(3, 3, 14, 0, counter_op2, 24)
    label('post_irq_loop')
    load(14, 0, 0x18)
    load(14, 0, 0x30)
    emit(0x91000610)  # add x16,x16,#1
    emit(0xf1000673)  # subs x19,x19,#1
    branch('post_irq_loop', 0x54000001, 19, 5)
    branch('done')
label('irq')
mrs(3, 0, 4, 0, 1, 28)  # ELR_EL1: interrupted instruction address
branch('recorded_first_irq', 0xb500000d, 19, 5)  # cbnz x13
emit(0xaa1c03fb)  # mov x27,x28: first interrupt return address
label('recorded_first_irq')
mrs(3, 0, 12, 12, 0, 7)  # ICC_IAR1_EL1
if software_ppi:
    emit(0x710000ff | (spi << 10))  # cmp w7,#32
    branch('software_ppi_delivery', 0x54000001, 19, 5)
    mov(1, 1 << timer_ppi)
    store(1, 11, 0x200)  # GICR_ISPENDR0: software-pend PPI27
    dsb()
    msr(3, 0, 12, 12, 1, 7)  # EOI external SPI
    isb()
    emit(0xd69f03e0)  # eret; PPI must be delivered separately
    label('software_ppi_delivery')
emit(0x710000ff | ((spi if external and not external_ppi and not software_ppi else timer_ppi) << 10))  # cmp expected INTID
branch('fail', 0x54000001, 19, 5)  # b.ne
if dual_timer:
    isb()
    mrs(3, 3, 14, 0, 2, 21)
    emit(0xeb1102b5)  # subs x21,x21,x17: sample minus programmed deadline
    branch('fail', 0x54000003, 19, 5)  # b.lo: early delivery
    emit(0xeb1402bf)  # cmp x21,x20
    emit(0x9a9482b4)  # csel x20,x21,x20,hi
rearm_first = '--rearm-before-eoi' in sys.argv
if rearm_first and not ('--periodic' in sys.argv and '--absolute' in sys.argv and '--early-eoi' not in sys.argv):
    raise SystemExit('--rearm-before-eoi requires periodic absolute timer and late EOI')
if '--early-eoi' in sys.argv:
    msr(3, 0, 12, 12, 1, 7)  # EDK2-style early EOI
    isb()
if '--stress' in sys.argv and '--no-callback' not in sys.argv:
    mov(15, 1 if '--light' in sys.argv else 64)
    label('callback')
    load(14, 0, 0x18)
    emit(0xd5033dbf)
    load(14, 0, 0x30)
    emit(0xd5033dbf)
    emit(0xf10005ef)  # subs x15,x15,#1
    branch('callback', 0x54000001, 19, 5)
if not rearm_first:
    msr(3, 3, 14, timer_crm, 1, 31)  # disable selected timer
    isb()
if sp804:
    mov(1, 1)
    store(1, 21, 12)  # deassert before EOI
    dsb()
if '--early-eoi' not in sys.argv and not rearm_first:
    msr(3, 0, 12, 12, 1, 7)  # ICC_EOIR1_EL1
    isb()
    if split_eoi:
        msr(3, 0, 12, 11, 1, 7)  # ICC_DIR_EL1: deactivate interrupt
        isb()
if '--quiet-irq' not in sys.argv:
    uart('I\n')
if '--one-then-poll' in sys.argv:
    emit(0x910005ad)  # one interrupt, timer remains disabled
    emit(0xd69f03e0)  # eret
elif '--periodic' in sys.argv:
    emit(0x910005ad)  # add x13,x13,#1
    emit(0xf10101bf if '--stress' in sys.argv else 0xf10021bf)  # cmp x13,#64 or #8
    branch('done', 0x54000000, 19, 5)  # b.eq
    if external and not external_timer:
        pass
    elif '--absolute' in sys.argv:
        mrs(3, 3, 14, 0, counter_op2, 18)
        label('catch_up')
        emit(0x8b060231)  # add x17,x17,x6
        emit(0xeb12023f)  # cmp x17,x18
        branch('catch_up', 0x54000009, 19, 5)  # b.ls
        msr(3, 3, 14, timer_crm, 2, 17)
    else:
        msr(3, 3, 14, timer_crm, 0, 6)
    if not rearm_first:
        msr(3, 3, 14, timer_crm, 1, 8)  # enable timer
    isb()
    if rearm_first:
        msr(3, 0, 12, 12, 1, 7)  # acknowledge after programming next deadline
        isb()
    emit(0xd69f03e0)  # eret
label('done')
if bracket:
    counter_bracket(27)  # x27..29 at completion (no IRQ return addresses)
if sp804:
    store(31, 21, 8)
    mov(1, 1)
    store(1, 21, 12)
    dsb()
    load(22, 21, 8)  # report disabled control
    load(23, 21, 0x14)  # report cleared MIS
if rearm_first:
    msr(3, 3, 14, timer_crm, 1, 31)
    isb()
    msr(3, 0, 12, 12, 1, 7)
    isb()
mrs(3, 3, 14, 0, counter_op2, 25)  # Record final counter
if dual_timer:
    label('dual_complete')
    store(2, 3)
else:
    uart('PASS\n')
branch('idle')
label('fail')
if dual_timer:
    store(2, 3)  # distinct PC: host rejects this marker
else:
    uart('FAIL\n')
label('idle')
emit(0xd5034fdf)  # msr daifset,#0xf
emit(0xd503207f)
branch('idle')
# All exception vectors fail except the current EL/SPx IRQ vector.
assert len(words) <= 0x800 // 4
while len(words) < 0x800 // 4:
    emit(0xd503201f)
for vector in range(16):
    branch('irq' if vector == 5 else 'fail')
    for _ in range(31):
        emit(0xd503201f)
for index, name, opcode, bits, shift in fixups:
    offset = labels[name] - index
    assert -(1 << (bits-1)) <= offset < (1 << (bits-1))
    words[index] = opcode | ((offset & ((1 << bits)-1)) << shift)
if __name__ == '__main__':
    output = pathlib.Path(sys.argv[1])
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(struct.pack('<' + 'I'*len(words), *words))
    print(f'Generated {len(words)*4} bytes: {output}')
    print('Labels:', {name: hex(0x40200000 + offset*4) for name, offset in labels.items()})
