"""Offline source parity and post-MMIO trace checks. No QEMU execution."""
import os
from pathlib import Path
import tempfile
import textwrap
import unittest

import patch_whpx_fastpath as patch


PIN = Path(os.environ.get('MORPH_QEMU_SOURCE', Path(__file__).resolve().parents[1] / 'target/upstream/qemu'))


@unittest.skipUnless((PIN / patch.ARM).is_file() and (PIN / patch.COMMON).is_file(),
                     'requires the local pinned QEMU sources')
class Fastpath(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in (patch.ARM, patch.COMMON):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((PIN / name).read_bytes())
        self.arm = self.root / patch.ARM
        self.common = self.root / patch.COMMON
        self.before = self.arm.read_text(encoding='utf-8')

    def test_exact_expansion(self):
        common = self.common.read_bytes()
        body = common.decode().replace('\r\n', '\n').split(
            'void whpx_flush_cpu_state(CPUState *cpu)\n{\n')[1].split('\n}')[0]
        for nl in ('\n', '\r\n'):
            self.arm.write_bytes(self.before.replace('\n', nl).encode())
            patch.apply(self.root)
            expected = self.before.replace('            whpx_flush_cpu_state(cpu);',
                                           textwrap.indent(body, ' ' * 8))
            self.assertEqual(self.arm.read_bytes(), expected.replace('\n', nl).encode())
            self.assertEqual(self.common.read_bytes(), common)
            with self.assertRaises(ValueError):
                patch.apply(self.root)

    def test_drift_rejected_before_write(self):
        for path in (self.common, self.arm):
            saved = path.read_bytes()
            path.write_bytes(saved + b'/* drift */')
            before = self.arm.read_bytes()
            with self.assertRaises(ValueError):
                patch.apply(self.root)
            self.assertEqual(self.arm.read_bytes(), before)
            path.write_bytes(saved)

    def test_postlude(self):
        patch.apply(self.root)
        after = self.arm.read_text(encoding='utf-8')
        common = self.common.read_text(encoding='utf-8')
        # Interpret just the affected statements. Device work has already run;
        # use the dirty bit *at that boundary*, not the one at VP entry.
        def trace(source, advance, dirty, pc, fail):
            events = []
            calls = 0
            block = source.split('if (advance_pc) {')[1].split('} while (!ret);')[0]
            if not advance:
                return calls, events, dirty
            if 'whpx_flush_cpu_state(cpu);' in block:
                calls += 1
                block = block.replace('whpx_flush_cpu_state(cpu);', common.split(
                    'void whpx_flush_cpu_state(CPUState *cpu)\n{\n')[1].split('\n}')[0])
            self.assertEqual(block.split(), '''WHV_REGISTER_VALUE pc;
                if (cpu->vcpu_dirty) {
                    whpx_set_registers(cpu, WHPX_LEVEL_RUNTIME_STATE);
                    cpu->vcpu_dirty = false;
                }
                pc.Reg64 = vcpu->exit_ctx.MemoryAccess.Header.Pc + 4;
                whpx_set_reg(cpu, WHvArm64RegisterPc, pc);
            }'''.split())
            if dirty:
                events.append('runtime sync')
                dirty = False
            events.append(('set PC', (pc + 4) % (1 << 64)))
            if fail:
                events.append('report PC failure')
            return calls, events, dirty

        for label, args, events, dirty_after in [
            ('clean load', (True, False, 4, False), [('set PC', 8)], False),
            ('clean store', (True, False, 8, False), [('set PC', 12)], False),
            ('dirty callback', (True, True, 12, False), ['runtime sync', ('set PC', 16)], False),
            ('cached-access diagnostic', (True, False, 16, False), [('set PC', 20)], False),
            ('PC write failure', (True, True, 20, True),
             ['runtime sync', ('set PC', 24), 'report PC failure'], False),
            ('PC wrap', (True, False, (1 << 64) - 4, False), [('set PC', 0)], False),
            ('canceled', (False, True, 0, False), [], True),
            ('failed VP run', (False, False, 0, False), [], False),
        ]:
            with self.subTest(label=label):
                self.assertEqual(trace(self.before, *args), (int(args[0]), events, dirty_after))
                self.assertEqual(trace(after, *args), (0, events, dirty_after))


if __name__ == '__main__':
    unittest.main()
