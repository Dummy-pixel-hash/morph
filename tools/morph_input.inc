/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Window messages are produced on the UI thread. Only the QEMU main-loop
 * callback touches the emulated input devices. No hooks or input files. */
typedef enum MorphEventKind {
    MORPH_KEY, MORPH_MOVE, MORPH_BUTTON, MORPH_WHEEL, MORPH_PASTE,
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
    uint64_t paste_epoch; /* invalidates an outstanding confirmation on hard reset */
    HWND paste_owner;
    int64_t paste_next, paste_deadline;
    ULONGLONG clip_deadline; /* Hold the real Ctrl+V and following releases, never inject text. */
    DWORD clip_sequence;
    uint32_t clip_session;
    unsigned ctrl_mask;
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

static void morph_drop_paste_locked(MorphInput *input)
{
    if (input->paste_owner) {
        SecureZeroMemory(input->events, input->count * sizeof(*input->events));
        input->count = 0;
        input->paste_owner = NULL;
    }
}

static void morph_input_reset_locked(MorphInput *input, bool hard)
{
    morph_drop_paste_locked(input);
    input->clip_deadline = 0;
    input->ctrl_mask = 0;
    input->count = 0;
    input->reset = true;
    input->paste_epoch += hard;
    morph_input_kick_locked(input);
}

static void morph_input_reset(MorphInput *input)
{
    AcquireSRWLockExclusive(&input->lock);
    morph_input_reset_locked(input, true);
    ReleaseSRWLockExclusive(&input->lock);
}

static uint64_t morph_input_generation(MorphInput *input)
{
    return (uint64_t)InterlockedCompareExchange64(&input->displayed_generation, 0, 0);
}

static bool morph_paste_allowed(MorphInput *input, HWND hwnd)
{
    return g_atomic_int_get(&input->enabled) && g_atomic_int_get(&input->ready) &&
           GetFocus() == hwnd && GetForegroundWindow() == hwnd &&
           morph_input_generation(input) != 0;
}

static bool morph_enqueue_paste(MorphInput *input, HWND hwnd, uint64_t epoch,
                                uint64_t generation, const uint16_t *scans,
                                unsigned count)
{
    AcquireSRWLockExclusive(&input->lock);
    /* A mouse move on the way back from the confirmation isn't a click.
     * It is safe to replace a pending move but never discard a release. */
    bool idle = !input->count || (input->count == 1 && input->events[0].kind == MORPH_MOVE);
    bool ok = count && count <= MORPH_PASTE_LIMIT && idle &&
              count <= G_N_ELEMENTS(input->events) && input->wake && !input->clip_deadline &&
              morph_paste_allowed(input, hwnd) && input->paste_epoch == epoch &&
              morph_input_generation(input) == generation;
    if (ok) {
        int64_t now = qemu_clock_get_ms(QEMU_CLOCK_REALTIME);
        input->paste_next = now;
        input->paste_deadline = now + MAX(3000, (int)count * 100);
        input->paste_owner = hwnd;
        for (unsigned i = 0; i < count; i++) {
            input->events[i] = (MorphInputEvent) {
                .kind = MORPH_PASTE, .code = scans[i], .generation = generation,
            };
        }
        input->count = count;
        morph_input_kick_locked(input);
    }
    ReleaseSRWLockExclusive(&input->lock);
    return ok;
}

static bool morph_enqueue(MorphInput *input, MorphInputEvent event)
{
    bool accepted = false;
    AcquireSRWLockExclusive(&input->lock);
    if (g_atomic_int_get(&input->ready)) {
        /* Manual keyboard or mouse actions take precedence over paste.
         * Motion alone is ignored during paste so incidental motion is safe. */
        if (input->paste_owner) {
            if (event.kind == MORPH_MOVE) {
                ReleaseSRWLockExclusive(&input->lock);
                return true; /* Consumed: false tells morph_pointer to cancel input. */
            }
            morph_drop_paste_locked(input);
        }
        if (event.kind==MORPH_KEY) {
            event.generation=(uint64_t)InterlockedCompareExchange64(&input->displayed_generation,0,0);
        }
        /* Only coalesce/evict the tail: don't scan or reorder transitions. */
        bool full = input->count == G_N_ELEMENTS(input->events);
        if ((event.kind == MORPH_MOVE || full) && input->count &&
            input->events[input->count - 1].kind == MORPH_MOVE) {
            input->count--;
        }
        if (input->count < G_N_ELEMENTS(input->events)) {
            event.enqueued = morph_tick(input->stats);
            input->events[input->count++] = event;
            if (event.kind == MORPH_KEY && (event.code == 0x1d || event.code == 0x9d)) {
                unsigned bit = event.code == 0x1d ? 1 : 2;
                if (event.down) { input->ctrl_mask |= bit; }
                else { input->ctrl_mask &= ~bit; }
            }
            accepted = true;
        } else if (event.kind == MORPH_MOVE) {
            /* Dropping motion must not reset queued transitions or capture. */
            accepted = true;
        } else {
            /* Never lose a key/button release behind a full queue. */
            morph_input_reset_locked(input, false);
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

static bool morph_paste_glyph(MorphInput *input, QemuConsole *con, unsigned scan)
{
    unsigned key = qemu_input_key_number_to_linux(scan & 0x7f);
    unsigned shift = qemu_input_key_number_to_linux(0x2a);
    if (!key || !shift || !qemu_input_keyboard_paste_idle(con)) {
        return false;
    }
    /* The selected HID queue is empty and contains no held keys. A complete
     * glyph takes at most four slots, all submitted under the BQL without
     * yielding; never leave a synthetic Shift or key awaiting a later pump. */
    bool shifted = !!(scan & MORPH_PASTE_SHIFT);
    if ((scan & MORPH_PASTE_LETTER) &&
        (qemu_input_get_leds_mask(con) & QEMU_CAPS_LOCK_LED)) {
        shifted = !shifted;
    }
    if (shifted) {
        qkbd_state_key_event(input->kbd, shift, true);
    }
    qkbd_state_key_event(input->kbd, key, true);
    qkbd_state_key_event(input->kbd, key, false);
    if (shifted) {
        qkbd_state_key_event(input->kbd, shift, false);
    }
    return true;
}

static unsigned morph_input_pump(MorphInput *input, QemuConsole *con, bool usable,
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
        return 2; /* bounded deferred retry, never a BH spin */
    }
    ready = ready && generation && morph_input_generation(input) == generation;
    if (!ready) {
        morph_drop_paste_locked(input);
        input->clip_deadline = 0;
        input->ctrl_mask = 0;
        input->count = 0;
        input->reset |= g_atomic_int_get(&input->ready) != 0;
    }
    g_atomic_int_set(&input->ready, ready);
    if (input->clip_deadline) {
        if (GetTickCount64() < input->clip_deadline) {
            ReleaseSRWLockExclusive(&input->lock);
            return 20; /* The UI releases the queue after clipboard synchronization. */
        }
        morph_input_reset_locked(input, false); /* timeout: never paste stale text */
    }
    reset = input->reset;
    /* Paused QEMU drops releases. Replay the reset only after resume. */
    input->reset = reset && !running;
    if (input->paste_owner) {
        int64_t now = qemu_clock_get_ms(QEMU_CLOCK_REALTIME);
        if (GetForegroundWindow() != input->paste_owner ||
            input->events[0].generation != generation || now >= input->paste_deadline) {
            morph_drop_paste_locked(input);
        } else if (!reset && now >= input->paste_next &&
                   morph_paste_glyph(input, con, input->events[0].code)) {
            input->count--;
            memmove(input->events, input->events + 1, input->count * sizeof(*batch));
            SecureZeroMemory(input->events + input->count, sizeof(*batch));
            input->paste_next = now + 20;
            *activity = true;
            if (!input->count) {
                input->paste_owner = NULL;
            }
        }
        unsigned retry = input->paste_owner ? 10 : 0;
        ReleaseSRWLockExclusive(&input->lock);
        if (reset) {
            morph_release(input, con);
        }
        return retry;
    }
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
    return more ? 2 : 0;
}

static void morph_cancel_capture(HWND hwnd, MorphInput *input)
{
    input->captured = 0;
    input->wheel = 0;
    AcquireSRWLockExclusive(&input->lock);
    morph_input_reset_locked(input, false);
    ReleaseSRWLockExclusive(&input->lock);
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
