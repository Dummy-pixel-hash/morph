/* MORPH lab only: one real software TPM per process, no host TPM or sockets.
 * The trusted test parent owns all state. This is not a guest-facing protocol.
 * Wire format: one operation byte, big-endian uint32 length, then payload.
 * Fresh/restore must come first. Export ends the session. No state on disk.
 * Checkpoint mode also accepts L: one TIS locality byte plus a TPM request.
 * The trusted parent supplies locality; the TPM command cannot select it.
 */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <fcntl.h>
#include <io.h>
#include <libtpms/tpm_library.h>
#include <libtpms/tpm_memory.h>
#include <libtpms/tpm_error.h>
#include <libtpms/tpm_nvfilename.h>

#define STATE_LIMIT (512u * 1024u)
#define PACKET_LIMIT 4096u
#define MAX_COMMANDS 128u
#define MAX_CHECKPOINT_COMMANDS 4096u

static unsigned char permanent[STATE_LIMIT];
static uint32_t used;
static int state_error;
static int dirty;
static TPM_MODIFIER_INDICATOR command_locality;

static TPM_RESULT get_locality(TPM_MODIFIER_INDICATOR *out, uint32_t number)
{
    *out = command_locality;
    if (number) {
        state_error = 1;
        return TPM_FAIL;
    }
    return TPM_SUCCESS;
}

static uint32_t be32(const unsigned char *p)
{
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) |
           ((uint32_t)p[2] << 8) | p[3];
}

static TPM_RESULT load_state(unsigned char **out, uint32_t *len,
                             uint32_t number, const char *name)
{
    *out = NULL;
    *len = 0;
    if (number || !name) {
        state_error = 1;
        return TPM_FAIL;
    }
    if (!strcmp(name, TPM_VOLATILESTATE_NAME) || !strcmp(name, TPM_SAVESTATE_NAME))
        return TPM_RETRY; /* deliberately cold start, not snapshot resume */
    if (strcmp(name, TPM_PERMANENT_ALL_NAME)) {
        state_error = 1;
        return TPM_FAIL;
    }
    if (!used)
        return TPM_RETRY;
    /* The statically linked libtpms frees the returned copy with free(). */
    *out = malloc(used);
    if (!*out) {
        state_error = 1;
        return TPM_FAIL;
    }
    memcpy(*out, permanent, used);
    *len = used;
    return TPM_SUCCESS;
}

static TPM_RESULT store_state(const unsigned char *data, uint32_t len,
                              uint32_t number, const char *name)
{
    if (number || !name || strcmp(name, TPM_PERMANENT_ALL_NAME) ||
        !data || !len || len > STATE_LIMIT) {
        state_error = 1;
        return TPM_FAIL;
    }
    memcpy(permanent, data, len);
    used = len;
    dirty = 1;
    return TPM_SUCCESS;
}

static int send_frame(unsigned char op, const unsigned char *data, uint32_t n)
{
    unsigned char h[5] = {op, n >> 24, n >> 16, n >> 8, n};
    return fwrite(h, 1, sizeof(h), stdout) == sizeof(h) &&
           (!n || fwrite(data, 1, n, stdout) == n) && fflush(stdout) == 0;
}

static int valid_packet(const unsigned char *p, uint32_t n)
{
    return n >= 10 && n <= PACKET_LIMIT && p[0] == 0x80 &&
           (p[1] == 1 || p[1] == 2) && be32(p + 2) == n;
}

/* In checkpoint mode only the trusted parent sees S frames. It must save
 * changed permanent state and acknowledge it before forwarding a C reply.
 * A missing/negative acknowledgement terminates this worker. */
static int checkpoint(void)
{
    unsigned char ack[5];
    if (!send_frame('S', permanent, dirty ? used : 0) ||
        fread(ack, 1, sizeof(ack), stdin) != sizeof(ack) ||
        ack[0] != 'A' || be32(ack + 1) != 0)
        return 0;
    dirty = 0;
    return 1;
}

static int commands(int checkpoints)
{
    unsigned char h[5], cmd[PACKET_LIMIT];
    unsigned char *resp = NULL, *snapshot = NULL;
    uint32_t size = 0, capacity = 0, state_size = 0;
    int result = 2;
    const unsigned limit = checkpoints ? MAX_CHECKPOINT_COMMANDS : MAX_COMMANDS;
    for (unsigned i = 0; i <= limit; ++i) {
        if (fread(h, 1, sizeof(h), stdin) != sizeof(h))
            break;
        uint32_t n = be32(h + 1);
        if (h[0] == 'E' && n == 0) {
            if (TPMLIB_GetState(TPMLIB_STATE_PERMANENT, &snapshot, &state_size) ||
                state_error || !snapshot || !state_size || state_size > STATE_LIMIT ||
                !send_frame('E', snapshot, state_size))
                break;
            result = 0;
            break;
        }
        if (i == limit)
            break;
        command_locality = 0; /* no carry-over into legacy C commands */
        if (checkpoints && h[0] == 'L') {
            if (n < 11 || n > sizeof(cmd) + 1)
                break;
            int locality = fgetc(stdin);
            if (locality < 0 || locality > 4)
                break;
            command_locality = (TPM_MODIFIER_INDICATOR)locality;
            --n;
        } else if (h[0] != 'C') {
            break;
        }
        if (n < 10 || n > sizeof(cmd) || fread(cmd, 1, n, stdin) != n || !valid_packet(cmd, n))
            break;
        if (TPMLIB_Process(&resp, &size, &capacity, cmd, n) || state_error ||
            !resp || size > capacity || !valid_packet(resp, size) ||
            (checkpoints && !checkpoint()) || !send_frame('C', resp, size))
            break;
    }
    if (snapshot) TPM_Free(snapshot);
    if (resp) TPM_Free(resp);
    return result;
}

int main(int argc, char **argv)
{
    unsigned char h[5];
    struct libtpms_callbacks callbacks = {
        .sizeOfStruct = sizeof(callbacks),
        .tpm_nvram_loaddata = load_state,
        .tpm_nvram_storedata = store_state,
        .tpm_io_getlocality = get_locality,
    };
    int checkpoints = argc == 2 && !strcmp(argv[1], "--checkpoint-lab");
    if (argc != 2 || (!checkpoints && strcmp(argv[1], "--private-lab")) ||
        _isatty(_fileno(stdin)) || _isatty(_fileno(stdout)) ||
        _setmode(_fileno(stdin), _O_BINARY) == -1 ||
        _setmode(_fileno(stdout), _O_BINARY) == -1 ||
        fread(h, 1, sizeof(h), stdin) != sizeof(h))
        return 2;
    used = be32(h + 1);
    if (!((h[0] == 'F' && used == 0) ||
          (h[0] == 'R' && used && used <= STATE_LIMIT)) ||
        (used && fread(permanent, 1, used, stdin) != used))
        return 2;
    if (TPMLIB_ChooseTPMVersion(TPMLIB_TPM_VERSION_2) ||
        TPMLIB_RegisterCallbacks(&callbacks) ||
        (used && TPMLIB_ValidateState(TPMLIB_STATE_PERMANENT, 0)) ||
        state_error || TPMLIB_MainInit())
        return 3;
    int rc = 3;
    if (!state_error && (!!TPMLIB_WasManufactured() == (h[0] == 'F')) &&
        send_frame(h[0], NULL, 0))
        rc = commands(checkpoints);
    TPMLIB_Terminate();
    return rc;
}
