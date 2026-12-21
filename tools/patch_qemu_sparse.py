"""Patch the pinned QEMU Windows file backend for guarded sparse writes."""
from pathlib import Path
import sys


def patch(root):
    path = Path(root) / 'block/file-win32.c'
    text = path.read_text(encoding='utf-8')

    def replace(old, new):
        nonlocal text
        if text.count(old) != 1:
            raise ValueError('Unexpected or already patched QEMU Windows file backend: ' + old[:60])
        text = text.replace(old, new)

    replace('#include "trace.h"', '#include "trace.h"\n#include "qemu/error-report.h"')
    replace('} BDRVRawState;', '''    uint64_t morph_reserve;
    uint64_t morph_ceiling;
    WCHAR morph_volume[64];
    SRWLOCK morph_writer;
    bool morph_failed;
} BDRVRawState;''')
    guard = Path(__file__).with_name('qemu_sparse_guard.inc').read_text(encoding='utf-8')
    replace('static int aio_worker(void *arg)', guard + '\nstatic int aio_worker(void *arg)')
    replace('    case QEMU_AIO_WRITE:\n        count = handle_aiocb_rw(aiocb);', '''    case QEMU_AIO_WRITE:
        if (((BDRVRawState *)aiocb->bs->opaque)->morph_reserve) {
            ret = morph_guarded_write(aiocb->bs->opaque, aiocb);
            break;
        }
        count = handle_aiocb_rw(aiocb);''')
    replace('    .head = QTAILQ_HEAD_INITIALIZER(raw_runtime_opts.head),\n    .desc = {', '''    .head = QTAILQ_HEAD_INITIALIZER(raw_runtime_opts.head),
    .desc = {
        {
            .name = "morph-reserve",
            .type = QEMU_OPT_SIZE,
            .help = "MORPH guarded sparse writes: host reserve in bytes",
        },''')
    replace('    if (use_aio) {\n        s->aio = win32_aio_init();', '''    if (qemu_opt_find(opts, "morph-reserve")) {
        s->morph_reserve = qemu_opt_get_size(opts, "morph-reserve", 0);
        if (use_aio || !(flags & BDRV_O_RDWR) || !morph_guard_init(s)) {
            CloseHandle(s->hfile);
            error_setg(errp, "MORPH requires a guarded 64 GiB sparse NTFS disk and threaded I/O");
            ret = -EINVAL;
            goto fail;
        }
    }

    if (use_aio) {
        s->aio = win32_aio_init();''')
    replace('    if (prealloc != PREALLOC_MODE_OFF) {', '''    if (s->morph_reserve) {
        error_setg(errp, "Cannot resize a guarded sparse disk");
        return -ENOTSUP;
    }
    if (prealloc != PREALLOC_MODE_OFF) {''')
    replace('    if (s->type != FTYPE_FILE) {', '''    if (s->morph_reserve) {
        error_setg(errp, "Cannot reopen a guarded sparse disk");
        return -ENOTSUP;
    }
    if (s->type != FTYPE_FILE) {''')
    replace('    /* WinNT support GetCompressedFileSize to determine allocate size */', '''    BDRVRawState *s = bs->opaque;
    if (s->morph_reserve) {
        return morph_allocated(s->hfile);
    }
    /* WinNT support GetCompressedFileSize to determine allocate size */''')
    replace('BlockDriver bdrv_file = {', '''static const char *const morph_file_opts[] = { "morph-reserve", NULL };

BlockDriver bdrv_file = {
    .strong_runtime_opts = morph_file_opts,''')
    path.write_bytes(text.encode('utf-8'))


if __name__ == '__main__':
    patch(sys.argv[1])
