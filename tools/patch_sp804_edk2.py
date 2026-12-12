"""Replace the firmware timer backend for the matching experimental QEMU build."""
import pathlib
import sys

p = pathlib.Path(sys.argv[1]) / 'ArmPkg/Drivers/TimerDxe/TimerDxe.c'
s = p.read_text()

def replace(old, new):
    global s
    assert s.count(old) == 1, old
    s = s.replace(old, new, 1)

replace('#include "TimerDxe.h"', '''#include "TimerDxe.h"

// Experimental MORPH firmware timer: SP804 at 1 MHz, GIC INTID 43.
#define MORPH_TIMER_BASE  0x090D0000U
#define MORPH_TIMER_IRQ   43U
#define SP804_LOAD        (MORPH_TIMER_BASE + 0x00)
#define SP804_CTRL        (MORPH_TIMER_BASE + 0x08)
#define SP804_CLEAR       (MORPH_TIMER_BASE + 0x0C)
#define SP804_MIS         (MORPH_TIMER_BASE + 0x14)
#define SP804_PERIODIC    0xE2U

STATIC UINT64  mLastCount;

STATIC
VOID
StopSp804 (
  VOID
  )
{
  MmioWrite32 (SP804_CTRL, 0);
  MmioWrite32 (SP804_CLEAR, 1);
  ArmDataSynchronizationBarrier ();
}''')
replace('  ArmGenericTimerDisableTimer ();\n}', '''  StopSp804 ();
  ArmGenericTimerDisableTimer ();
  gInterrupt->DisableInterruptSource (gInterrupt, MORPH_TIMER_IRQ);
}''')
start = s.index('  UINT64   CounterValue;', s.index('TimerDriverSetTimerPeriod ('))
end = s.index('\n  return EFI_SUCCESS;', start)
s = s[:start] + '''  UINT64   Ticks;
  EFI_TPL  OriginalTPL;

  // The SP804 period is expressed in microseconds. Round up to preserve
  // the minimum requested period. Reject values outside its 32-bit range.
  if (TimerPeriod > MultU64x32 (MAX_UINT32, 10)) {
    return EFI_UNSUPPORTED;
  }

  Ticks = DivU64x32 (TimerPeriod + 9, 10);
  OriginalTPL = gBS->RaiseTPL (TPL_HIGH_LEVEL);
  StopSp804 ();
  ArmGenericTimerDisableTimer ();
  mTimerTicks = Ticks;
  mTimerPeriod = MultU64x32 (Ticks, 10);
  mElapsedPeriod = 1;
  mLastCount = ArmGenericTimerGetSystemCount ();
  if (Ticks != 0) {
    MmioWrite32 (SP804_LOAD, (UINT32)Ticks);
    MmioWrite32 (SP804_CTRL, SP804_PERIODIC);
    ArmDataSynchronizationBarrier ();
  }

  gBS->RestoreTPL (OriginalTPL);
''' + s[end:]
start = s.index('  EFI_TPL  OriginalTPL;', s.index('TimerInterruptHandler ('))
end = s.index('\n}', start)
s = s[:start] + '''  EFI_TPL  OriginalTPL;
  UINT64   Now;
  UINT64   Elapsed;
  UINT64   Frequency;
  BOOLEAN  Pending;

  OriginalTPL = gBS->RaiseTPL (TPL_HIGH_LEVEL);
  Pending = (MmioRead32 (SP804_MIS) & 1) != 0;
  // Deassert the level-triggered SPI before EOI.
  MmioWrite32 (SP804_CLEAR, 1);
  ArmDataSynchronizationBarrier ();
  gInterrupt->EndOfInterrupt (gInterrupt, Source);

  if (Pending && (mTimerPeriod != 0)) {
    Now = ArmGenericTimerGetSystemCount ();
    Frequency = ArmGenericTimerGetTimerFreq ();
    Elapsed = Now - mLastCount;
    mLastCount = Now;
    if ((Frequency != 0) && (Elapsed <= MAX_UINT64 / 10000000U)) {
      Elapsed = DivU64x64Remainder (MultU64x32 (Elapsed, 10000000U), Frequency, NULL);
    } else {
      Elapsed = mTimerPeriod;
    }

    if (mTimerNotifyFunction != NULL) {
      mTimerNotifyFunction (Elapsed);
    }
  }

  gBS->RestoreTPL (OriginalTPL);''' + s[end:]
for declaration in ('  UINT32      TimerHypIntrNum;\n','  UINT32      TimerVirtIntrNum;\n','  UINT32      TimerSecIntrNum;\n','  UINT32      TimerIntrNum;\n'):
    replace(declaration, '')
start = s.index('  if (ArmHasGicV5SystemRegisters ())', s.index('TimerInitialize ('))
end = s.index('  // Set up default timer', start)
s = s[:start] + '''  // Only the matching experimental QEMU machine provides this device.
  if ((MmioRead32 (MORPH_TIMER_BASE + 0xFE0) & 0xFF) != 0x04 ||
      (MmioRead32 (MORPH_TIMER_BASE + 0xFE4) & 0xFF) != 0x18) {
    return EFI_UNSUPPORTED;
  }

  Status = gInterrupt->RegisterInterruptSource (gInterrupt, MORPH_TIMER_IRQ, TimerInterruptHandler);
  if (EFI_ERROR (Status)) {
    return Status;
  }

''' + s[end:]
# Move device identification ahead of the first MMIO write.
start = s.index('  // Only the matching experimental QEMU machine')
end = s.index('  Status = gInterrupt->RegisterInterruptSource', start)
check = s[start:end]
s = s[:start] + s[end:]
replace('  // Disable the timer\n  TimerCtrlReg', check + '  // Disable the timer\n  TimerCtrlReg')
replace('  TimerCtrlReg = ARM_ARCH_TIMER_ENABLE;\n  ArmGenericTimerSetTimerCtrlReg (TimerCtrlReg);', '  // Architectural timer remains disabled until the operating system takes over.')
p.write_text(s)
