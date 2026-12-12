"""Apply one controlled MMIO register-batching experiment to pinned QEMU source."""
import pathlib
import sys

path = pathlib.Path(sys.argv[1]) / 'target/arm/whpx/whpx-all.c'
original = path.read_bytes()
newline = '\r\n' if b'\r\n' in original else '\n'
text = original.decode('utf-8').replace('\r\n', '\n')

def replace(old, new):
    global text
    if text.count(old) != 1:
        raise RuntimeError(f'Unexpected upstream source: {old[:100]}')
    text = text.replace(old, new, 1)

replace('static void whpx_set_gp_reg(CPUState *cpu, int rt, uint64_t val)\n{\n    assert(rt < 31);\n    WHV_REGISTER_NAME reg = WHvArm64RegisterX0 + rt;\n    WHV_REGISTER_VALUE reg_val = {.Reg64 = val};\n\n    whpx_set_reg(cpu, reg, reg_val);\n}\n\n', '')
replace('static int whpx_handle_mmio(CPUState *cpu, WHV_MEMORY_ACCESS_CONTEXT *ctx)', 'static int whpx_handle_mmio(CPUState *cpu, WHV_MEMORY_ACCESS_CONTEXT *ctx,\n                            bool *advance_pc)')
replace('        whpx_set_gp_reg(cpu, srt, val);', '''        /* Diagnostic experiment: commit the MMIO result and next PC together. */
        if (srt != 31) {
            WHV_REGISTER_NAME regs[] = {
                WHvArm64RegisterX0 + srt, WHvArm64RegisterPc,
            };
            WHV_REGISTER_VALUE values[] = {
                {.Reg64 = val}, {.Reg64 = ctx->Header.Pc + 4},
            };
            HRESULT hr;

            whpx_flush_cpu_state(cpu);
            *advance_pc = false;
            hr = whp_dispatch.WHvSetVirtualProcessorRegisters(
                whpx_global.partition, cpu->cpu_index, regs, 2, values);
            if (FAILED(hr)) {
                error_report("WHPX: batched MMIO register update failed: %08lx", hr);
                return -1;
            }
        }
        /* Loads to XZR discard the data and use the ordinary PC advance. */''')
replace('ret = whpx_handle_mmio(cpu, &vcpu->exit_ctx.MemoryAccess);', 'ret = whpx_handle_mmio(cpu, &vcpu->exit_ctx.MemoryAccess,\n                                  &advance_pc);')
path.write_bytes(text.replace('\n', newline).encode('utf-8'))
