/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Window messages are produced on the UI thread. Only the QEMU main-loop
 * callback touches the emulated input devices. No hooks or input files. */
typedef enum MorphEventKind {
    MORPH_KEY, MORPH_MOVE, MORPH_BUTTON, MORPH_WHEEL,
} MorphEventKind;

typedef struct MorphInputEvent {
    MorphEventKind kind;
    int code, x, y;
    bool down;
    int64_t enqueued;
    uint64_t generation;
} MorphInputEvent;

typedef struct MorphInput {
    SRWLOCK lock;
    MorphStats *stats;
    volatile LONG64 displayed_generation;
    MorphInputEvent events[128];
    unsigned count;
    bool reset;
    QEMUBH *wake; /* Protected by lock, including scheduling and detach. */
    gint enabled;
    gint ready;
    /* Owned by the window thread. */
    unsigned captured;
    int wheel;
    /* Owned by the QEMU thread. */
    QKbdState *kbd;
    unsigned buttons;
} MorphInput;

static const InputButton morph_buttons[] = {
    INPUT_BUTTON_LEFT, INPUT_BUTTON_RIGHT, INPUT_BUTTON_MIDDLE,
};

static void morph_input_kick_locked(MorphInput *input)
{
    if (input->wake) {
        qemu_bh_schedule(input->wake);
    }
}

static void morph_input_reset(MorphInput *input)
{
    AcquireSRWLockExclusive(&input->lock);
    input->count = 0;
    input->reset = true;
    morph_input_kick_locked(input);
    ReleaseSRWLockExclusive(&input->lock);
}

static bool morph_enqueue(MorphInput *input, MorphInputEvent event)
{
    bool accepted = false;
    AcquireSRWLockExclusive(&input->lock);
    if (g_atomic_int_get(&input->ready)) {
        if (event.kind==MORPH_KEY) {
            event.generation=(uint64_t)InterlockedCompareExchange64(&input->displayed_generation,0,0);
        }
        if (event.kind == MORPH_MOVE && input->count &&
            input->events[input->count - 1].kind == MORPH_MOVE) {
            input->count--;
        }
        if (input->count < G_N_ELEMENTS(input->events)) {
            event.enqueued = morph_tick(input->stats);
            input->events[input->count++] = event;
            accepted = true;
        } else {
            /* Never lose a key/button release behind a full queue. */
            input->count = 0;
            input->reset = true;
        }
        morph_input_kick_locked(input);
    }
    ReleaseSRWLockExclusive(&input->lock);
    return accepted;
}

static void morph_release(MorphInput *input, QemuConsole *con)
{
    qkbd_state_lift_all_keys(input->kbd);
    if (input->buttons) {
        for (unsigned i = 0; i < G_N_ELEMENTS(morph_buttons); i++) {
            if (input->buttons & (1u << i)) {
                qemu_input_queue_btn(con, morph_buttons[i], false);
            }
        }
        qemu_input_event_sync();
        input->buttons = 0;
    }
}

static void morph_send_event(MorphInput *input, QemuConsole *con,
                             const MorphInputEvent *event)
{
    if (event->kind == MORPH_KEY) {
        if (event->code <= 0 || event->code > 255) { return; }
        unsigned key = qemu_input_key_number_to_linux(event->code);
        if (key) {
            qkbd_state_key_event(input->kbd, key, event->down);
        }
        return;
    }
    if (event->x < 0 || event->x > INPUT_EVENT_ABS_MAX ||
        event->y < 0 || event->y > INPUT_EVENT_ABS_MAX ||
        (event->kind != MORPH_MOVE && event->kind != MORPH_BUTTON && event->kind != MORPH_WHEEL) ||
        (event->kind == MORPH_BUTTON && (event->code < 0 || (unsigned)event->code >= G_N_ELEMENTS(morph_buttons))) ||
        (event->kind == MORPH_WHEEL && (event->code < -12 || event->code > 12))) { return; }
    qemu_input_queue_abs(con, INPUT_AXIS_X, event->x, 0, INPUT_EVENT_ABS_MAX);
    qemu_input_queue_abs(con, INPUT_AXIS_Y, event->y, 0, INPUT_EVENT_ABS_MAX);
    if (event->kind == MORPH_BUTTON) {
        unsigned bit = 1u << event->code;
        input->buttons = event->down ? input->buttons | bit : input->buttons & ~bit;
        qemu_input_queue_btn(con, morph_buttons[event->code], event->down);
    } else if (event->kind == MORPH_WHEEL) {
        InputButton button = event->code > 0 ? INPUT_BUTTON_WHEEL_UP : INPUT_BUTTON_WHEEL_DOWN;
        for (int i = 0; i < abs(event->code); i++) {
            qemu_input_queue_btn(con, button, true);
            qemu_input_queue_btn(con, button, false);
        }
    }
    qemu_input_event_sync();
}

static bool morph_input_pump(MorphInput *input, QemuConsole *con, bool usable,
                             uint64_t generation, bool *activity)
{
    /* Keep bursts smaller than the HID device queue. */
    MorphInputEvent batch[6];
    unsigned n;
    bool reset;
    bool running = runstate_is_running();
    bool ready = running && usable && g_atomic_int_get(&input->enabled);

    *activity = false;
    if (!TryAcquireSRWLockExclusive(&input->lock)) {
        return true; /* bounded deferred retry, never a BH spin */
    }
    if (!ready) {
        input->count = 0;
        input->reset |= g_atomic_int_get(&input->ready) != 0;
    }
    g_atomic_int_set(&input->ready, ready);
    reset = input->reset;
    /* Paused QEMU drops releases. Replay the reset only after resume. */
    input->reset = reset && !running;
    n = MIN(input->count, G_N_ELEMENTS(batch));
    memcpy(batch, input->events, n * sizeof(*batch));
    input->count -= n;
    bool more = input->count != 0;
    memmove(input->events, input->events + n, input->count * sizeof(*batch));
    ReleaseSRWLockExclusive(&input->lock);
    if (running && reset) {
        morph_release(input, con);
    }
    for (unsigned i = 0; i < n; i++) {
        if (batch[i].generation != generation || !generation) {
            morph_release(input,con);
            continue;
        }
        morph_time(input->stats, MT_INPUT, batch[i].enqueued, morph_tick(input->stats));
        morph_send_event(input, con, &batch[i]);
        *activity = true;
    }
    return more;
}

static void morph_cancel_capture(HWND hwnd, MorphInput *input)
{
    input->captured = 0;
    input->wheel = 0;
    morph_input_reset(input);
    if (GetCapture() == hwnd) {
        ReleaseCapture();
    }
}

static bool morph_key(MorphInput *input, UINT msg, WPARAM vk, LPARAM flags)
{
    bool down = msg == WM_KEYDOWN || msg == WM_SYSKEYDOWN;
    unsigned scan = (flags >> 16) & 0xff;
    bool extended = (flags & (1u << 24)) != 0;
    /* Leave host OS shortcuts alone. Windows supplies Set 1 scan codes;
     * QEMU qnums encode an E0 prefix in the high bit. */
    if (vk == VK_LWIN || vk == VK_RWIN || vk == VK_PACKET ||
        ((msg == WM_SYSKEYDOWN || msg == WM_SYSKEYUP) &&
         (vk == VK_F4 || vk == VK_TAB || vk == VK_SPACE))) {
        return false;
    }
    if (!scan || scan > 0x7f) {
        return false;
    }
    if (down && (flags & (1u << 30))) {
        return true; /* The guest handles typematic repeat. */
    }
    int code = vk == VK_PAUSE ? 0xc6 : vk == VK_NUMLOCK ? 0x45 :
               (int)(scan | (extended ? 0x80 : 0));
    morph_enqueue(input, (MorphInputEvent){
        .kind = MORPH_KEY, .code = code, .down = down,
    });
    return true;
}

static bool morph_pointer(HWND hwnd, MorphInput *input, int display_w, int display_h, uint64_t generation,
                          UINT msg, WPARAM wp, LPARAM lp)
{
    POINT point = { (short)LOWORD(lp), (short)HIWORD(lp) };
    RECT client;
    MorphInputEvent event = { .kind = MORPH_MOVE, .generation=generation };
    if (msg == WM_MOUSEWHEEL && !ScreenToClient(hwnd, &point)) {
        return false;
    }
    if (!GetClientRect(hwnd, &client)) {
        return false;
    }
    RECT r = morph_viewport(display_w, display_h, client.right, client.bottom);
    if (r.right - r.left < 2 || r.bottom - r.top < 2) {
        morph_cancel_capture(hwnd, input);
        return false;
    }
    if (!input->captured && !PtInRect(&r, point)) {
        return false;
    }
    /* Clamp a captured drag, including a release outside the client. */
    event.x = MulDiv(CLAMP(point.x, r.left, r.right - 1) - r.left,
                     INPUT_EVENT_ABS_MAX, r.right - r.left - 1);
    event.y = MulDiv(CLAMP(point.y, r.top, r.bottom - 1) - r.top,
                     INPUT_EVENT_ABS_MAX, r.bottom - r.top - 1);
    if (msg == WM_MOUSEWHEEL) {
        input->wheel += GET_WHEEL_DELTA_WPARAM(wp);
        event.kind = MORPH_WHEEL;
        event.code = CLAMP(input->wheel / WHEEL_DELTA, -12, 12);
        input->wheel %= WHEEL_DELTA;
        if (!event.code) {
            return true;
        }
    } else if (msg != WM_MOUSEMOVE) {
        event.kind = MORPH_BUTTON;
        event.down = msg == WM_LBUTTONDOWN || msg == WM_RBUTTONDOWN || msg == WM_MBUTTONDOWN;
        event.code = msg == WM_LBUTTONDOWN || msg == WM_LBUTTONUP ? 0 :
                     msg == WM_RBUTTONDOWN || msg == WM_RBUTTONUP ? 1 : 2;
        unsigned bit = 1u << event.code;
        if (event.down) {
            SetCapture(hwnd);
            if (GetCapture() != hwnd) {
                return false;
            }
            input->captured |= bit;
        } else {
            if (!(input->captured & bit)) {
                return false;
            }
            input->captured &= ~bit;
        }
    }
    if (!morph_enqueue(input, event)) {
        morph_cancel_capture(hwnd, input);
    } else if (!input->captured && GetCapture() == hwnd) {
        ReleaseCapture();
    }
    return true;
}
