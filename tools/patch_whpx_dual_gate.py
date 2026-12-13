"""Build-only patch: gated two-VP ARM64 WHPX cold boot on the pinned QEMU tree."""
from pathlib import Path
import re
import sys

TOOLS = Path(__file__).resolve().parent


def render():
    # Use the same fixed internal instruction stream as the native WHP lab.
    source = (TOOLS.parent / 'src/native_probe/dual_clock.rs').read_text(encoding='utf-8')
    body = source.split('const CODE: &[u32] = &[', 1)[1].split('];', 1)[0]
    words = [line.split('//')[0].strip().rstrip(',') for line in body.splitlines()]
    words = ['0xb9000062' if w == 'MARKER' else w for w in words if w]
    if (len(words) != 34 or words[0] != words[-1] or words[0] != '0xb9000062'
            or not all(re.fullmatch(r'0x[0-9a-f]{8}', w) for w in words)):
        raise ValueError('Unexpected ARM64 mailbox payload')
    template = (TOOLS / 'whpx_dual_gate.inc').read_text(encoding='utf-8')
    return replace(template, '/* MORPH_MAILBOX_WORDS */', ', '.join(words))


def replace(source, anchor, new):
    if source.count(anchor) != 1:
        raise ValueError('Unexpected or already modified QEMU source: ' + anchor[:80])
    return source.replace(anchor, new, 1)


def patch(root):
    arm = root / 'target/arm/whpx/whpx-all.c'
    header = root / 'include/system/whpx-internal.h'
    gic = root / 'hw/intc/arm_gicv3_whpx.c'
    code = arm.read_text(encoding='utf-8')
    dispatch = header.read_text(encoding='utf-8')
    controller = gic.read_text(encoding='utf-8')
    dispatch = replace(dispatch, '    bool separate_security_domain;',
                       '    bool separate_security_domain;\n    bool morph_dual_prepared;')
    anchor = '        whpx_set_reg(cpu_state, WHvArm64RegisterGicrBaseGpa, val);'
    controller = replace(controller, anchor, '''        if (whpx_global.morph_dual_prepared) {
            /* First VP execution makes the redistributor base immutable. */
            WHV_REGISTER_NAME reg = WHvArm64RegisterGicrBaseGpa;
            WHV_REGISTER_VALUE current = {0};
            HRESULT hr = whp_dispatch.WHvGetVirtualProcessorRegisters(
                whpx_global.partition, cpu_state->cpu_index, &reg, 1, &current);
            if (FAILED(hr) || current.Reg64 != val.Reg64) {
                error_setg(errp, "MORPH: VP%d redistributor mismatch, hr=%08lx",
                           cpu_state->cpu_index, hr);
                return;
            }
        } else {
            whpx_set_reg(cpu_state, WHvArm64RegisterGicrBaseGpa, val);
        }''')
    suspend = '  X(HRESULT, WHvSuspendPartitionTime, (WHV_PARTITION_HANDLE Partition)) \\'
    dispatch = replace(dispatch, suspend, suspend + '\n' + suspend.replace('Suspend', 'Resume'))
    anchor = 'static ARMHostCPUFeatures arm_host_cpu_features;'
    code = replace(code, anchor, anchor + '\n\n' + render())
    code = replace(code, '''    hr = whp_dispatch.WHvCreateVirtualProcessor(
        whpx->partition, cpu->cpu_index, 0);''', '''    /* Only the cold-boot gate has created VPs before machine memory. */
    hr = morph_gate_enabled ? (cpu->cpu_index == 0 || cpu->cpu_index == 1 ? S_OK : E_INVALIDARG)
                            : whp_dispatch.WHvCreateVirtualProcessor(
                                  whpx->partition, cpu->cpu_index, 0);''')
    anchor = '    prop.ProcessorCount = ms->smp.cpus;'
    code = replace(code, anchor, '''    morph_gate_enabled =
        g_strcmp0(g_getenv("MORPH_EXPERIMENTAL_DUAL_GATE"), "1") == 0;
    if (morph_gate_enabled && (ms->smp.cpus != 2 || ms->smp.max_cpus != 2)) {
        error_report("MORPH: dual clock gate requires exactly two VPs");
        ret = -EINVAL;
        goto error;
    }
''' + anchor)
    anchor = '    whpx_memory_init();'
    code = replace(code, anchor, '''    if (morph_gate_enabled) {
        if (!morph_prepare(whpx->partition)) {
            error_report("MORPH: dual clock preflight rejected");
            ret = -EINVAL;
            goto error;
        }
        whpx->morph_dual_prepared = true;
        fprintf(stderr, "MORPH: dual clock preflight complete\\n");
    }
''' + anchor)
    arm.write_bytes(code.encode('utf-8'))
    header.write_bytes(dispatch.encode('utf-8'))
    gic.write_bytes(controller.encode('utf-8'))


if __name__ == '__main__':
    patch(Path(sys.argv[1]))
