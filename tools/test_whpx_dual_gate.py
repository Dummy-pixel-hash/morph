"""Build-only checks; no QEMU or Windows installation media required."""
import pathlib
import tempfile
import unittest

from patch_whpx_dual_gate import patch, render


class DualGatePatchTests(unittest.TestCase):
    def test_program_and_cold_boot_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            arm = root / 'target/arm/whpx/whpx-all.c'
            header = root / 'include/system/whpx-internal.h'
            gic = root / 'hw/intc/arm_gicv3_whpx.c'
            for path in (arm, header, gic):
                path.parent.mkdir(parents=True)
            gic.write_text('        whpx_set_reg(cpu_state, WHvArm64RegisterGicrBaseGpa, val);\n')
            header.write_text('    bool separate_security_domain;\n' + '  X(HRESULT, WHvSuspendPartitionTime, (WHV_PARTITION_HANDLE Partition)) ' + chr(92) + '\n')
            arm.write_text('''static ARMHostCPUFeatures arm_host_cpu_features;
    hr = whp_dispatch.WHvCreateVirtualProcessor(
        whpx->partition, cpu->cpu_index, 0);
    prop.ProcessorCount = ms->smp.cpus;
    whpx_memory_init();
''')
            patch(root)
            source = arm.read_text()
            self.assertIn('WHvResumePartitionTime', header.read_text())
            self.assertIn('whpx->morph_dual_prepared = true;', source)
            self.assertIn('FAILED(hr) || current.Reg64 != val.Reg64', gic.read_text())
            self.assertEqual(gic.read_text().count('whpx_set_reg('), 1)
            self.assertIn('ms->smp.cpus != 2 || ms->smp.max_cpus != 2', source)
            self.assertIn('MORPH_EXPERIMENTAL_DUAL_GATE', source)
            self.assertNotIn('MORPH_EXPERIMENTAL_HOST_ORIGIN', source)
            self.assertLess(source.index('if (!morph_prepare(whpx->partition))'),
                            source.index('whpx_memory_init();'))
            self.assertIn('MORPH: dual clock preflight rejected', source)
            self.assertIn('goto error;', source.split('MORPH: dual clock preflight rejected')[1]
                          .split('MORPH: dual clock preflight complete')[0])
            with self.assertRaises(ValueError):
                patch(root)
            self.assertEqual(arm.read_text(), source)

    def test_mailbox_is_fixed_and_bounded(self):
        program = render().split('morph_program[] = { ')[1].split(' };')[0].split(', ')
        self.assertEqual(len(program), 34)
        self.assertEqual(program[0], '0xb9000062')
        self.assertEqual(program[-1], program[0])
        self.assertEqual(program[6], '0xc8dffc0e')
        self.assertEqual(program[28], '0xc89ffc0e')
        self.assertIn('attempt <= 64', render())


    def test_gate_summary_is_bounded_and_outside_attempt_loop(self):
        gate = render().split('static bool morph_gate(', 1)[1]
        gate = gate.split('/* Before whpx_memory_init:', 1)[0]
        loop = gate.split('for (unsigned attempt', 1)[1].split('/* Log only after', 1)[0]
        self.assertNotIn('fprintf', loop)
        self.assertNotIn('error_report', loop)
        self.assertIn('lo <= 0 && hi >= 0 && hi - lo <= 1', loop)
        self.assertIn('other_lo <= 0 && other_hi >= 0 && other_hi - other_lo <= 1', loop)
        self.assertIn('GetTickCount64() < until', loop)
        self.assertIn('correction += (lo + hi) / 2', loop)
        for field in ('attempt-limit', 'deadline', 'vp0-attempt=', 'vp1-probes=',
                      'pair-attempt=', 'pair-vp0=[', 'vp1=['):
            self.assertIn(field, gate)
        self.assertEqual(gate.count('MORPH: clock calibration summary'), 1)

    def test_summary_keeps_controller_gate_markers_compatible(self):
        from launcher_smoke import check_dual_gate

        summary = b'MORPH: clock calibration summary result=accepted attempts=17'
        accepted = b'MORPH: dual clock bounds accepted attempt=17'
        complete = b'MORPH: dual clock preflight complete'
        self.assertEqual(check_dual_gate(b'\n'.join((summary, accepted, complete))), 17)
        with self.assertRaises(RuntimeError):
            check_dual_gate(b'\n'.join((summary, complete)))

if __name__ == '__main__':
    unittest.main()
