"""Experimental host-origin counter initialization for pinned ARM64 QEMU.

Only for isolated single-vCPU cold-boot diagnostics. Not a monotonicity fix.
"""
import pathlib
import sys

path = pathlib.Path(sys.argv[1]) / 'target/arm/whpx/whpx-all.c'
original = path.read_bytes()
newline = '\r\n' if b'\r\n' in original else '\n'
text = original.decode('utf-8').replace('\r\n', '\n')

anchor = '        hr = whp_dispatch.WHvRunVirtualProcessor(\n'
if text.count(anchor) != 1:
    raise RuntimeError('Unexpected upstream WHPX execution path')

insertion = '''        /* Experimental Oryon counter-origin diagnostic, cold boot only. */
        if (morph_host_origin_enabled) {
            if (cpu->cpu_index != 0) {
                error_report("WHPX host-origin diagnostic supports one vCPU only");
                ret = -1;
                break;
            }
            if (!morph_host_origin_initialized) {
                WHV_REGISTER_NAME name = WHvArm64RegisterCntvctEl0;
                WHV_REGISTER_VALUE value = {0};
                uint64_t host_counter;
                __asm__ volatile("isb\\n\\tmrs %0, cntvct_el0"
                                 : "=r"(host_counter) :: "memory");
                value.Reg64 = host_counter;
                hr = whp_dispatch.WHvSetVirtualProcessorRegisters(
                    whpx->partition, cpu->cpu_index, &name, 1, &value);
                if (FAILED(hr)) {
                    error_report("WHPX host-origin initialization failed: %08lx", hr);
                    ret = -1;
                    break;
                }
                morph_host_origin_initialized = true;
                fprintf(stderr, "WHPX experimental host-origin initialized\\n");
            }
        }

'''
text = text.replace(anchor, insertion + anchor, 1)

anchor = 'static ARMHostCPUFeatures arm_host_cpu_features;'
if text.count(anchor) != 1:
    raise RuntimeError('Unexpected upstream host CPU feature declaration')
text = text.replace(anchor, anchor + '\nstatic bool morph_host_origin_enabled;\nstatic bool morph_host_origin_initialized;', 1)

anchor = '    prop.ProcessorCount = ms->smp.cpus;'
if text.count(anchor) != 1:
    raise RuntimeError('Unexpected upstream partition configuration')
text = text.replace(anchor, '''    morph_host_origin_enabled =
        g_strcmp0(g_getenv("MORPH_EXPERIMENTAL_HOST_ORIGIN"), "1") == 0;
    if (morph_host_origin_enabled &&
        (ms->smp.cpus != 1 || ms->smp.max_cpus != 1)) {
        error_report("WHPX host-origin diagnostic requires exactly one vCPU");
        ret = -EINVAL;
        goto error;
    }
''' + anchor, 1)
path.write_bytes(text.replace('\n', newline).encode('utf-8'))
