"""Opt-in Windows TPM backend for the pinned QEMU lab tree only."""
from pathlib import Path
import sys


def patch(root):
    root = Path(root)
    changes = {}

    def replace(name, old, new):
        path = root / name
        text = changes[path] if path in changes else path.read_text(encoding='utf-8')
        if text.count(old) != 1:
            raise ValueError('Unexpected or already patched QEMU source: ' + name)
        changes[path] = text.replace(old, new)

    # Only explicitly enabled Windows builds; do not build Unix socket or
    # passthrough backends in the lab variant.
    replace('meson.build',
            ".require(host_os != 'windows', error_message: 'TPM emulation only available on POSIX systems')",
            ".require(host_os != 'windows' or get_option('tpm').enabled())")
    replace('backends/tpm/meson.build',
            "  system_ss.add(when: 'CONFIG_TPM_EMULATOR', if_true: files('tpm_emulator.c'))",
            """  if host_os == 'windows'
    system_ss.add(files('tpm_morph.c'))
  else
    system_ss.add(when: 'CONFIG_TPM_EMULATOR', if_true: files('tpm_emulator.c'))
  endif""")
    replace('qapi/tpm.json', '# @emulator: Software Emulator TPM type (since 2.11)',
            '# @emulator: Software Emulator TPM type (since 2.11)\n#\n# @morph: Experimental private Windows pipe backend (since 11.2)')
    replace('qapi/tpm.json', "'data': [ 'passthrough', 'emulator' ]", "'data': [ 'passthrough', 'emulator', 'morph' ]")
    replace('qapi/tpm.json', '##\n# @TpmTypeOptions:', """##
# @TPMMorphOptions:
#     MORPH pipe handles are private to the launching process.
#
# Since: 11.2
##
{ 'struct': 'TPMMorphOptions', 'data': {}, 'if': 'CONFIG_TPM' }

##
# @TpmTypeOptions:""")
    replace('qapi/tpm.json', "'emulator': 'TPMEmulatorOptionsWrapper' }",
            "'emulator': 'TPMEmulatorOptionsWrapper',\n            'morph': 'TPMMorphOptions' }")
    replace('system/tpm-hmp-cmds.c', '        case TPM_TYPE__MAX:',
            '        case TPM_TYPE_MORPH:\n        case TPM_TYPE__MAX:')
    dest = root / 'backends/tpm/tpm_morph.c'
    backend = Path(__file__).with_name('qemu_tpm_morph.inc').read_bytes()
    with dest.open('xb') as target:
        target.write(backend)
    for path, text in changes.items():
        path.write_bytes(text.encode('utf-8'))


if __name__ == '__main__':
    patch(sys.argv[1])
