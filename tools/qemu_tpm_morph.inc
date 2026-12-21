/* SPDX-License-Identifier: GPL-2.0-or-later */
/* MORPH lab, Windows only. One cold boot, one trusted supervisor, no state
 * frames or physical TPM handles. QEMU serializes TPMBackendCmd requests. */
#include "qemu/osdep.h"
#include "qemu/error-report.h"
#include "qemu/module.h"
#include "system/tpm_backend.h"
#include "system/tpm_util.h"
#include "migration/blocker.h"
#include "tpm_int.h"

#define TYPE_TPM_MORPH "tpm-morph"
#define MORPH_LIMIT 4096
OBJECT_DECLARE_SIMPLE_TYPE(TPMMorph, TPM_MORPH)

struct TPMMorph {
    TPMBackend parent;
    HANDLE request;
    HANDLE reply;
    Error *blocker;
    bool started;
    bool broken;
};

static bool morph_pipe(HANDLE handle)
{
    DWORD flags;

    return handle && handle != INVALID_HANDLE_VALUE &&
        handle != GetStdHandle(STD_INPUT_HANDLE) &&
        handle != GetStdHandle(STD_OUTPUT_HANDLE) &&
        handle != GetStdHandle(STD_ERROR_HANDLE) &&
        GetHandleInformation(handle, &flags) && (flags & HANDLE_FLAG_INHERIT) &&
        GetFileType(handle) == FILE_TYPE_PIPE &&
        GetNamedPipeInfo(handle, NULL, NULL, NULL, NULL) &&
        SetHandleInformation(handle, HANDLE_FLAG_INHERIT, 0);
}

static TPMBackend *morph_create(QemuOpts *opts)
{
    HANDLE request = (HANDLE)(uintptr_t)qemu_opt_get_number(opts, "request", 0);
    HANDLE reply = (HANDLE)(uintptr_t)qemu_opt_get_number(opts, "reply", 0);
    TPMMorph *s;
    DWORD available;
    Error *err = NULL;

    if (request == reply || !morph_pipe(request) || !morph_pipe(reply) ||
        !PeekNamedPipe(reply, NULL, 0, NULL, &available, NULL) || available) {
        error_report("MORPH TPM requires two dedicated inherited pipes");
        return NULL;
    }
    s = TPM_MORPH(object_new(TYPE_TPM_MORPH));
    s->request = request;
    s->reply = reply;
    error_setg(&s->blocker, "MORPH TPM is cold-boot only");
    if (migrate_add_blocker(&s->blocker, &err) < 0) {
        error_report_err(err);
        object_unref(OBJECT(s));
        return NULL;
    }
    return TPM_BACKEND(s);
}

static bool morph_read(HANDLE pipe, uint8_t *buf, DWORD size, ULONGLONG end)
{
    while (size) {
        DWORD ready, got;

        if (GetTickCount64() >= end ||
            !PeekNamedPipe(pipe, NULL, 0, NULL, &ready, NULL)) {
            return false;
        }
        if (!ready) {
            Sleep(1);
            continue;
        }
        if (!ReadFile(pipe, buf, MIN(size, ready), &got, NULL) || !got) {
            return false;
        }
        buf += got;
        size -= got;
    }
    return true;
}

static bool morph_packet(const uint8_t *data, uint32_t size)
{
    return size >= 10 && size <= MORPH_LIMIT &&
        (tpm_cmd_get_tag(data) == 0x8001 || tpm_cmd_get_tag(data) == 0x8002) &&
        tpm_cmd_get_size(data) == size;
}

static void morph_request(TPMBackend *tb, TPMBackendCmd *cmd, Error **errp)
{
    TPMMorph *s = TPM_MORPH(tb);
    uint8_t frame[5 + MORPH_LIMIT];
    DWORD sent;
    uint32_t size;
    ULONGLONG end = GetTickCount64() + 10000;
    bool selftest;

    cmd->selftest_done = false;
    if (cmd->locty > 4 || !morph_packet(cmd->in, cmd->in_len)) {
        tpm_util_write_fatal_error_response(cmd->out, cmd->out_len, TPM_VERSION_2_0);
        return;
    }
    /* TIS aliases the input and output buffers. Stage both directions and
     * never expose a partial reply. The supervisor provisions an 8 KiB pipe
     * for this single outstanding frame and bounds the process lifetime. */
    selftest = tpm_cmd_get_ordinal(cmd->in) == 0x143; /* TPM2_SelfTest */
    frame[0] = cmd->locty;
    stl_be_p(frame + 1, cmd->in_len);
    memcpy(frame + 5, cmd->in, cmd->in_len);
    if (s->broken || !WriteFile(s->request, frame, 5 + cmd->in_len, &sent, NULL) ||
        sent != 5 + cmd->in_len || !morph_read(s->reply, frame, 4, end)) {
        goto fail;
    }
    size = ldl_be_p(frame);
    if (size < 10 || size > MORPH_LIMIT || size > cmd->out_len ||
        !morph_read(s->reply, frame, size, end) || !morph_packet(frame, size)) {
        goto fail;
    }
    cmd->selftest_done = selftest && !tpm_cmd_get_errcode(frame);
    memcpy(cmd->out, frame, size);
    return;

fail:
    s->broken = true; /* never retry a command with unknown commit status */
    tpm_util_write_fatal_error_response(cmd->out, cmd->out_len, TPM_VERSION_2_0);
    error_setg(errp, "MORPH TPM relay failed");
}

static int morph_startup(TPMBackend *tb, size_t size)
{
    TPMMorph *s = TPM_MORPH(tb);
    if (s->started || size != MORPH_LIMIT) {
        error_report("MORPH TPM requires a fresh process and a 4096-byte FIFO");
        return -1;
    }
    s->started = true;
    return 0;
}

static void morph_cancel(TPMBackend *tb)
{
    /* No out-of-band cancellation. Drain the bounded, serialized request. */
}

static TPMVersion morph_version(TPMBackend *tb)
{
    return TPM_VERSION_2_0;
}

static size_t morph_size(TPMBackend *tb)
{
    return MORPH_LIMIT;
}

static TpmTypeOptions *morph_options(TPMBackend *tb)
{
    TpmTypeOptions *opts = g_new0(TpmTypeOptions, 1);
    opts->type = TPM_TYPE_MORPH;
    return opts;
}

static void morph_finalize(Object *obj)
{
    TPMMorph *s = TPM_MORPH(obj);
    if (s->blocker) {
        migrate_del_blocker(&s->blocker);
    }
    if (s->request) {
        CloseHandle(s->request);
        CloseHandle(s->reply);
    }
}

static const QemuOptDesc morph_opts[] = {
    TPM_STANDARD_CMDLINE_OPTS,
    { .name = "request", .type = QEMU_OPT_NUMBER },
    { .name = "reply", .type = QEMU_OPT_NUMBER },
    { }
};

static void morph_class_init(ObjectClass *klass, const void *data)
{
    TPMBackendClass *bc = TPM_BACKEND_CLASS(klass);
    bc->type = TPM_TYPE_MORPH;
    bc->opts = morph_opts;
    bc->desc = "MORPH private TPM 2.0 pipe lab";
    bc->create = morph_create;
    bc->startup_tpm = morph_startup;
    bc->cancel_cmd = morph_cancel;
    bc->get_tpm_version = morph_version;
    bc->get_buffer_size = morph_size;
    bc->get_tpm_options = morph_options;
    bc->handle_request = morph_request;
}

static const TypeInfo morph_info = {
    .name = TYPE_TPM_MORPH,
    .parent = TYPE_TPM_BACKEND,
    .instance_size = sizeof(TPMMorph),
    .instance_finalize = morph_finalize,
    .class_init = morph_class_init,
};

static void morph_register(void)
{
    type_register_static(&morph_info);
}

type_init(morph_register)
