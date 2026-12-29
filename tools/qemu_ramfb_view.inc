/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Local Win32 output for standalone ramfb. Input starts disarmed. */
#define MORPH_INPUT_STATE (WM_APP + 1)
#define MORPH_PRESENT_FAILED (WM_APP + 2)
#define MORPH_CLIP_REQUEST (WM_APP + 3)
#define MORPH_SC_PASTE 0x1ec0 /* system commands reserve the low four bits */
#define MORPH_SC_SHARE 0x1ed0
#define MORPH_CLIP_TIMER 0x1ed1
typedef struct MorphView {
    DisplayChangeListener listener;
    MorphFrame frame;
    MorphStats stats;
    int64_t last_present, min_start, occ_start;
    MorphSnapshot snapshot; /* One presenter owns it: GDI UI or D3D worker. */
    MorphInput input;
    HANDLE changed, render_kick, render_done;
    HWND render_hwnd; /* immutable for the render worker lifetime */
    SRWLOCK geometry_lock;
    int display_w, display_h;
    gint size_changed;
    HANDLE stop;
    gint refs;
    gint visible;
    /* Main-loop owned; UI schedules wake only under input.lock. */
    QemuConsole *console;
    QEMUTimer *input_retry;
    VMChangeStateEntry *vm_state;
    bool surface_ok;
    unsigned quiet;
    MorphWindowMode mode;
    bool d3d, repaint, gave_up;
    bool paste_prompt; /* owned by the window thread */
    MorphClipChannel clip;
    bool clip_grant; /* protected by clip.lock; one explicit Manager approval */
    gint clip_changed; /* coalesce USB notifications into a single UI wake */
    bool clip_ticking;
    unsigned clip_status; /* UI thread only */
    gint occluded, presentation_failed;
    volatile LONG geometry_epoch;
    ULONGLONG deadline, close_armed;
#ifdef MORPH_WITH_D3D11
    MorphD3D gpu;
    unsigned recoveries;
    bool reported_present;
    bool window_occluded;
    ULONGLONG next_visibility;
#endif
} MorphView;

static void morph_clip_stop(MorphView *v)
{
    AcquireSRWLockExclusive(&v->clip.lock);
    v->clip_grant = false;
    mc_reset_locked(&v->clip, false);
    ReleaseSRWLockExclusive(&v->clip.lock);
}

/* The window thread never touches a QEMU console or a guest memory mapping. */
static void morph_view_unref(MorphView *view)
{
    if (g_atomic_int_dec_and_test(&view->refs)) {
        morph_stats_report(&view->stats);
        morph_frame_destroy(&view->frame);
        morph_snapshot_destroy(&view->snapshot);
        if (view->render_kick) { CloseHandle(view->render_kick); }
        if (view->render_done) { CloseHandle(view->render_done); }
        if (view->changed) {
            CloseHandle(view->changed);
        }
        if (view->stop) {
            CloseHandle(view->stop);
        }
        g_free(view);
    }
}

/* Applied only after an image of this geometry was submitted by the UI. */
static void morph_displayed(MorphView *v, uint64_t generation)
{
    AcquireSRWLockExclusive(&v->geometry_lock);
    int w = generation ? v->snapshot.width : 0;
    int h = generation ? v->snapshot.height : 0;
    if (v->display_w != w || v->display_h != h) {
        v->display_w = w;
        v->display_h = h;
        g_atomic_int_set(&v->size_changed, 1);
        SetEvent(v->changed);
    }
    if (morph_input_generation(&v->input) != generation) {
        AcquireSRWLockExclusive(&v->input.lock);
        InterlockedExchange64(&v->input.displayed_generation, (LONG64)generation);
        g_atomic_int_set(&v->input.ready, 0);
        morph_input_reset_locked(&v->input, true);
        ReleaseSRWLockExclusive(&v->input.lock);
    }
    ReleaseSRWLockExclusive(&v->geometry_lock);
}

static void morph_view_paint(HWND hwnd, MorphView *view)
{
    PAINTSTRUCT ps;
    RECT client;
    HDC dc = BeginPaint(hwnd, &ps);

    if (view->d3d) {
        SetEvent(view->render_kick); /* never upload or wait for VSync here */
    } else if (dc && GetClientRect(hwnd, &client)) {
        int64_t start = morph_tick(&view->stats);
        if (morph_frame_take(&view->frame, &view->snapshot) == MORPH_NO_MEMORY) {
            FillRect(dc, &client, GetStockObject(BLACK_BRUSH));
            morph_displayed(view, 0);
        } else {
            bool painted=morph_snapshot_draw(dc, &client, &view->snapshot);
            morph_displayed(view, painted ? view->snapshot.generation : 0);
            int64_t end = morph_tick(&view->stats);
            if (painted) { morph_add(&view->stats, MS_PRESENT, 1); }
            morph_time(&view->stats, MT_PRESENT, start, end);
            morph_time(&view->stats, MT_PACE, view->last_present, end);
            view->last_present = end;
        }
    }
    EndPaint(hwnd, &ps);
}

static void morph_request_paste(HWND hwnd, MorphInput *input)
{
    if (!morph_paste_allowed(input, hwnd)) {
        return;
    }
    AcquireSRWLockShared(&input->lock);
    uint64_t epoch = input->paste_epoch;
    uint64_t generation = morph_input_generation(input);
    ReleaseSRWLockShared(&input->lock);
    /* Bind consent to this clipboard version without reading its contents. */
    DWORD sequence = GetClipboardSequenceNumber();
    if (MessageBoxW(hwnd, L"Type the current host clipboard into the guest as keystrokes?\n"
                         L"Up to 128 printable US ASCII characters; no Enter.\n"
                         L"Continue only if the guest field is safe for this text.",
                    L"MORPH - Type host clipboard", MB_YESNO | MB_DEFBUTTON2 |
                    MB_ICONQUESTION) != IDYES || !morph_paste_allowed(input, hwnd)) {
        return;
    }
    AcquireSRWLockShared(&input->lock);
    bool same = input->paste_epoch == epoch && morph_input_generation(input) == generation;
    ReleaseSRWLockShared(&input->lock);
    if (!same) {
        return;
    }
    uint16_t scans[MORPH_PASTE_LIMIT];
    unsigned count = 0;
    const WCHAR *reason = L"Clipboard changed during confirmation. Try again.";
    if (sequence && sequence == GetClipboardSequenceNumber()) {
        reason = L"Clipboard busy. Release the mouse and try again.";
        if (OpenClipboard(hwnd)) {
            HANDLE data = sequence == GetClipboardSequenceNumber() ? GetClipboardData(CF_UNICODETEXT) : NULL;
            SIZE_T bytes = data ? GlobalSize(data) : 0;
            reason = L"No plain text available. Copy text first.";
            if (bytes) {
                const uint16_t *text = GlobalLock(data);
                if (text) {
                    count = morph_paste_decode(text, bytes, scans);
                    GlobalUnlock(data);
                    reason = L"Typing accepts 1-128 printable US ASCII characters without line breaks. Use shared text for Unicode or multiple lines.";
                }
            }
            CloseClipboard();
            if (sequence != GetClipboardSequenceNumber()) {
                count = 0;
                reason = L"Clipboard changed while reading it. Try again.";
            }
        }
    }
    bool queued = count && morph_enqueue_paste(input, hwnd, epoch, generation, scans, count);
    SecureZeroMemory(scans, sizeof(scans));
    if (!queued && morph_paste_allowed(input, hwnd)) {
        if (count) { reason = L"Guest input is busy. Release keys and buttons, then retry."; }
        MessageBoxW(hwnd, reason,
                    L"MORPH - Clipboard not sent", MB_OK | MB_ICONINFORMATION);
    }
}

static void morph_view_title(HWND hwnd, MorphView *v)
{
    if (g_atomic_int_get(&v->presentation_failed)) { return; }
    AcquireSRWLockShared(&v->geometry_lock);
    int w = v->display_w, h = v->display_h;
    ReleaseSRWLockShared(&v->geometry_lock);
    const WCHAR *mode = g_atomic_int_get(&v->input.ready) ? L"local input" : L"view only";
    WCHAR title[128];
    if (w && h) {
        swprintf(title, G_N_ELEMENTS(title), L"MORPH - ARM64  %d x %d  (%ls)", w, h, mode);
    } else {
        swprintf(title, G_N_ELEMENTS(title), L"MORPH - ARM64 (%ls)", mode);
    }
    v->clip_status = mc_state(&v->clip);
    if (v->clip_status == MC_WAITING) { wcscat(title, L" - Waiting for guest clipboard"); }
    if (v->clip_status == MC_SHARING) { wcscat(title, L" - Text sharing ON"); }
    SetWindowTextW(hwnd, title);
}

static void morph_toggle_clip(HWND hwnd, MorphView *v, bool requested, uint32_t revision)
{
    if (v->paste_prompt) { return; }
    if (!requested && mc_state(&v->clip) >= MC_WAITING) {
        morph_clip_stop(v);
        KillTimer(hwnd, MORPH_CLIP_TIMER);
        morph_view_title(hwnd, v);
        return;
    }
    /* A delayed request must never toggle off a live session or grant
     * access to another USB generation. Don't prompt over another app. */
    AcquireSRWLockExclusive(&v->clip.lock);
    uint32_t serial = v->clip.offer.serial;
    bool eligible = v->clip.attached && v->clip.offer.kind == MC_OFF &&
                    (!requested || (v->clip.prompt_used && serial == revision));
    bool approved = eligible && requested && v->clip_grant;
    if (eligible) {
        v->clip.prompt_used = true;
        v->clip_grant = false;
    }
    ReleaseSRWLockExclusive(&v->clip.lock);
    if (!eligible) { return; }
    v->paste_prompt = true;
    bool yes = morph_paste_allowed(&v->input, hwnd) &&
               (approved || MessageBoxW(hwnd, L"Share new clipboard text with this VM?\n\n"
                                 L"The VM can read and replace copied text. Avoid passwords.\n"
                                 L"Close the guest helper to stop sharing.",
                           L"MORPH - Host clipboard", MB_YESNO | MB_DEFBUTTON2 | MB_ICONWARNING) == IDYES) &&
               morph_paste_allowed(&v->input, hwnd) && SetTimer(hwnd, MORPH_CLIP_TIMER, 100, NULL);
    v->paste_prompt = false;
    AcquireSRWLockExclusive(&v->clip.lock);
    if (v->clip.offer.serial == serial && v->clip.attached) {
        mc_reset_locked(&v->clip, yes);
        if (yes) { v->clip.waiting_since = GetTickCount64(); }
    }
    ReleaseSRWLockExclusive(&v->clip.lock);
    morph_view_title(hwnd, v);
}

/* The guest pulls text over HID asynchronously. Keep the *original* key
 * transitions in order while a fresh host copy is in flight. Never fabricate
 * a Ctrl+V, synthesize text, or block the window/QEMU threads on a guest. */
static void morph_clip_sync(HWND hwnd, MorphView *view, bool paste)
{
    MorphInput *input = &view->input;
    MorphClipChannel *clip = &view->clip;
    if (view->clip_ticking) { return; } /* delayed render may pump messages */
    view->clip_ticking = true;
    ULONGLONG now = GetTickCount64();
    if (morph_paste_allowed(input, hwnd) && !view->paste_prompt) {
        mc_tick(clip, hwnd, now);
    } else {
        AcquireSRWLockExclusive(&clip->lock);
        mc_expire_locked(clip, now);
        ReleaseSRWLockExclusive(&clip->lock);
    }
    bool focused = !view->paste_prompt && morph_paste_allowed(input, hwnd);
    bool pending = focused && mc_paste_pending(clip);
    AcquireSRWLockShared(&clip->lock);
    bool active = clip->attached && clip->heartbeat && !clip->baseline;
    uint32_t session = clip->offer.serial & ~MC_REV_MASK;
    ReleaseSRWLockShared(&clip->lock);
    DWORD sequence = active && focused ? GetClipboardSequenceNumber() : 0;
    AcquireSRWLockExclusive(&input->lock);
    if (input->clip_deadline) {
        if (!active || !sequence || input->clip_sequence != sequence ||
            input->clip_session != session || GetTickCount64() >= input->clip_deadline) {
            morph_input_reset_locked(input, false);
        } else if (!pending) {
            input->clip_deadline = 0;
            morph_input_kick_locked(input);
        }
    } else if (paste && active && sequence && pending && input->ctrl_mask) {
        input->clip_sequence = sequence;
        input->clip_session = session;
        input->clip_deadline = now + 750;
    }
    ReleaseSRWLockExclusive(&input->lock);
    view->clip_ticking = false;
}

static LRESULT CALLBACK morph_window_proc(HWND hwnd, UINT msg,
                                           WPARAM wp, LPARAM lp)
{
    MorphView *view = (MorphView *)GetWindowLongPtrW(hwnd, GWLP_USERDATA);
    if (msg == WM_NCCREATE) {
        view = ((CREATESTRUCTW *)lp)->lpCreateParams;
        SetWindowLongPtrW(hwnd, GWLP_USERDATA, (LONG_PTR)view);
    }
    if (view) {
        MorphInput *input = &view->input;
        switch (msg) {
        case WM_INITMENUPOPUP:
            if (HIWORD(lp)) {
                bool available = !view->mode.full && morph_paste_allowed(input, hwnd);
                EnableMenuItem((HMENU)wp, MORPH_SC_PASTE, MF_BYCOMMAND |
                               (available ? MF_ENABLED : MF_GRAYED));
                unsigned state = mc_state(&view->clip);
                EnableMenuItem((HMENU)wp, MORPH_SC_SHARE, MF_BYCOMMAND |
                               (state >= MC_WAITING || (state && available) ? MF_ENABLED : MF_GRAYED));
                CheckMenuItem((HMENU)wp, MORPH_SC_SHARE, MF_BYCOMMAND |
                              (state >= MC_WAITING ? MF_CHECKED : MF_UNCHECKED));
            }
            break;
        case WM_TIMER:
            if (wp == MORPH_CLIP_TIMER) {
                morph_clip_sync(hwnd, view, false);
                unsigned state = mc_state(&view->clip);
                if (state < MC_WAITING) { KillTimer(hwnd, MORPH_CLIP_TIMER); }
                if (state != view->clip_status) { morph_view_title(hwnd, view); }
                return 0;
            }
            break;
        case MORPH_CLIP_REQUEST:
            morph_toggle_clip(hwnd, view, true, (uint32_t)wp);
            return 0;
        case WM_SYSCOMMAND:
            if ((wp & 0xfff0) == MORPH_SC_SHARE) {
                if (!view->mode.full) { morph_toggle_clip(hwnd, view, false, 0); }
                return 0;
            }
            if ((wp & 0xfff0) == MORPH_SC_PASTE) {
                if (!view->mode.full && !view->paste_prompt) {
                    view->paste_prompt = true;
                    morph_request_paste(hwnd, input);
                    view->paste_prompt = false;
                }
                return 0;
            }
            break;
        case MORPH_PRESENT_FAILED:
            morph_clip_stop(view);
            SetWindowTextW(hwnd,L"MORPH - D3D11 unavailable (restart with GDI)");
            return 0;
        case MORPH_INPUT_STATE:
            if (!g_atomic_int_get(&input->ready)) {
                morph_cancel_capture(hwnd, input);
            }
            morph_view_title(hwnd, view);
            return 0;
        case WM_SETFOCUS:
            if (mc_state(&view->clip) == MC_SHARING) { morph_clip_sync(hwnd, view, false); }
            break;
        case WM_KILLFOCUS:
        case WM_CANCELMODE:
            morph_cancel_capture(hwnd, input);
            break;
        case WM_CAPTURECHANGED:
            if (input->captured) {
                morph_cancel_capture(hwnd, input);
            }
            break;
        case WM_SHOWWINDOW:
            g_atomic_int_set(&view->visible,wp && !IsIconic(hwnd));
            if (!wp) {
                morph_clip_stop(view);
                morph_input_reset(input);
                morph_cancel_capture(hwnd,input);
                if (view->clip_status >= MC_WAITING) { morph_view_title(hwnd, view); }
            }
            if (view->render_kick) { SetEvent(view->render_kick); }
            break;
        case WM_DPICHANGED: {
            const RECT *r=(const RECT *)lp;
            /* Windows provides the suggested rectangle for this DPI transition. */
            if (r && !view->mode.full) {
                SetWindowPos(hwnd,NULL,r->left,r->top,r->right-r->left,r->bottom-r->top,
                             SWP_NOZORDER|SWP_NOACTIVATE);
            }
            InvalidateRect(hwnd,NULL,FALSE);
            return 0;
        }
        case WM_KEYDOWN: case WM_KEYUP:
        case WM_SYSKEYDOWN: case WM_SYSKEYUP:
            if (wp==VK_RETURN && (msg==WM_SYSKEYDOWN || msg==WM_KEYDOWN) &&
                GetFocus()==hwnd && (GetKeyState(VK_CONTROL)&0x8000) &&
                (GetKeyState(VK_MENU)&0x8000)) {
                if (!(lp & (1u<<30))) {
                    morph_cancel_capture(hwnd,input); morph_fullscreen(hwnd,&view->mode);
                }
                view->mode.eat_enter=true; return 0;
            }
            if (wp==VK_RETURN && view->mode.eat_enter &&
                (msg==WM_KEYUP || msg==WM_SYSKEYUP)) {
                view->mode.eat_enter=false; return 0;
            }
            if (msg == WM_KEYDOWN && wp == 'V' && !(lp & (1u << 30)) &&
                (GetKeyState(VK_CONTROL) & 0x8000) && !(GetKeyState(VK_MENU) & 0x8000) &&
                !(GetKeyState(VK_SHIFT) & 0x8000) && mc_state(&view->clip) == MC_SHARING) {
                if (view->clip_ticking || !morph_paste_allowed(input, hwnd)) { return 0; }
                morph_clip_sync(hwnd, view, true);
            }
            if (g_atomic_int_get(&input->ready) && GetFocus() == hwnd &&
                morph_key(input, msg, wp, lp)) {
                return 0;
            }
            break;
        case WM_MOUSEMOVE: case WM_MOUSEWHEEL:
        case WM_LBUTTONDOWN: case WM_LBUTTONUP:
        case WM_RBUTTONDOWN: case WM_RBUTTONUP:
        case WM_MBUTTONDOWN: case WM_MBUTTONUP:
            if (g_atomic_int_get(&input->ready) && GetFocus()==hwnd) {
                AcquireSRWLockShared(&view->geometry_lock);
                int w=view->display_w, h=view->display_h;
                uint64_t gen=(uint64_t)InterlockedCompareExchange64(&input->displayed_generation,0,0);
                ReleaseSRWLockShared(&view->geometry_lock);
                if (!morph_pointer(hwnd,input,w,h,gen,msg,wp,lp)) { break; }
                return 0;
            }
            break;
        case WM_SIZE:
            InterlockedIncrement(&view->geometry_epoch);
            AcquireSRWLockExclusive(&input->lock);
            InterlockedExchange64(&input->displayed_generation,0);
            g_atomic_int_set(&input->ready,0);
            morph_input_reset_locked(input, true);
            ReleaseSRWLockExclusive(&input->lock);
            if (wp != SIZE_MINIMIZED && view->min_start) {
                morph_add(&view->stats, MS_MIN_US, morph_us(&view->stats, view->min_start, morph_tick(&view->stats)));
                view->min_start = 0;
            }
            if (wp == SIZE_MINIMIZED) {
                morph_clip_stop(view);
                if (view->clip_status >= MC_WAITING) { morph_view_title(hwnd, view); }
                if (!view->min_start) { view->min_start = morph_tick(&view->stats); }
                morph_cancel_capture(hwnd, input);
            }
            g_atomic_int_set(&view->visible, wp != SIZE_MINIMIZED);
            InvalidateRect(hwnd, NULL, FALSE);
            return 0;
        case WM_PAINT:
            morph_view_paint(hwnd, view);
            return 0;
        case WM_CLOSE:
            morph_clip_stop(view);
            morph_cancel_capture(hwnd, input);
            /* The controller owns the bounded stop, not the UI thread. */
            if (!view->close_armed || GetTickCount64() > view->close_armed) {
                view->close_armed=GetTickCount64()+4000;
                SetWindowTextW(hwnd,L"Close again within 4 seconds to stop VM (unsaved work may be lost)");
                return 0;
            }
            fprintf(stderr, "MORPH: native ramfb close requested\n");
            fflush(stderr);
            SetEvent(view->stop);
            return 0;
        case WM_DESTROY:
            morph_clip_stop(view);
            KillTimer(hwnd, MORPH_CLIP_TIMER);
            morph_cancel_capture(hwnd, input);
            g_atomic_int_set(&view->visible, 0);
            SetEvent(view->stop);
            PostQuitMessage(0);
            return 0;
        }
    }
    return DefWindowProcW(hwnd, msg, wp, lp);
}

#ifdef MORPH_WITH_D3D11
static void morph_ui_result(MorphView *v, HRESULT hr)
{
    ULONGLONG now=GetTickCount64();
    if (hr==DXGI_STATUS_OCCLUDED) {
        if (!g_atomic_int_get(&v->occluded)) {
            g_atomic_int_set(&v->occluded,1);
            v->occ_start=morph_tick(&v->stats); morph_displayed(v,0);
            morph_input_reset(&v->input);
        }
        v->deadline=now+250; return;
    }
    if (hr==DXGI_ERROR_WAS_STILL_DRAWING) {
        v->deadline=now+16; v->repaint=true; return;
    }
    if (hr==DXGI_ERROR_DEVICE_REMOVED || hr==DXGI_ERROR_DEVICE_RESET ||
        hr==DXGI_ERROR_DEVICE_HUNG) {
        morph_add(&v->stats,MS_DEVICE_LOSS,1);
        morph_displayed(v,0); morph_input_reset(&v->input);
        morph_d3d_close(&v->gpu);
        if (g_atomic_int_get(&v->occluded)) {
            morph_add(&v->stats,MS_OCC_US,morph_us(&v->stats,v->occ_start,morph_tick(&v->stats)));
            v->occ_start=0; g_atomic_int_set(&v->occluded,0);
        }
        if (v->recoveries++==0) { v->deadline=now+500; return; }
    }
    /* Unknown status or failed recovery: fail closed, never switch to WARP. */
    morph_displayed(v,0); morph_input_reset(&v->input);
    v->gave_up=true; v->repaint=false;
    g_atomic_int_set(&v->presentation_failed,1);
    PostMessageW(v->render_hwnd,MORPH_PRESENT_FAILED,0,0);
    fprintf(stderr,"MORPH: D3D11 presentation stopped (HRESULT 0x%08lx); restart with GDI\n",
            (unsigned long)hr);
    fflush(stderr);
    morph_d3d_close(&v->gpu);
}
static void morph_ui_render(MorphView *v, HWND hwnd)
{
    RECT r;
    LONG epoch=InterlockedCompareExchange(&v->geometry_epoch,0,0);
    if (!GetClientRect(hwnd,&r) || !r.right || !r.bottom) { v->repaint=false; return; }
    if (r.right>MORPH_FRAME_WIDTH || r.bottom>MORPH_FRAME_WIDTH ||
        (uint64_t)r.right*r.bottom>(uint64_t)MORPH_FRAME_WIDTH*MORPH_FRAME_HEIGHT) {
        /* Remain responsive: retry on next resize only, no giant back buffer. */
        v->repaint=false; morph_displayed(v,0); return;
    }
    if (morph_frame_take(&v->frame,&v->snapshot)==MORPH_NO_MEMORY) {
        morph_ui_result(v,E_OUTOFMEMORY); return;
    }
    int64_t start=morph_tick(&v->stats);
    HRESULT hr=morph_d3d_present(&v->gpu,&v->snapshot,r.right,r.bottom,&v->stats);
    if (hr!=S_OK) { morph_ui_result(v,hr); return; }
    int64_t end=morph_tick(&v->stats);
    morph_add(&v->stats,MS_PRESENT,1);
    morph_time(&v->stats,MT_PRESENT,start,end);
    morph_time(&v->stats,MT_PACE,v->last_present,end);
    v->last_present=end;
    morph_displayed(v, v->snapshot.generation);
    if (InterlockedCompareExchange(&v->geometry_epoch,0,0)!=epoch) {
        morph_displayed(v,0); v->repaint=true;
    } else {
        v->repaint=false;
        /* A window or an empty swap-chain clear is not proof of scanout. */
        if (!v->reported_present && v->snapshot.width > 0 && v->snapshot.height > 0) {
            v->reported_present = true;
            fprintf(stderr, "MORPH: D3D11 first frame submitted\n");
            fflush(stderr);
        }
    }
}
#endif

#ifdef MORPH_WITH_D3D11
/* DXGI may synchronously message its HWND while resizing or destroying a
 * swap chain. The UI keeps pumping messages until this worker is done. */
static void morph_check_visibility(MorphView *v, HWND hwnd, ULONGLONG now)
{
    if (now < v->next_visibility) { return; }
    v->next_visibility=now+250;
    DWORD cloaked=0;
    HRESULT h=DwmGetWindowAttribute(hwnd,DWMWA_CLOAKED,&cloaked,sizeof(cloaked));
    RECT r;
    bool hidden=(!IsWindowVisible(hwnd) || IsIconic(hwnd) ||
        (SUCCEEDED(h) && cloaked) ||
        (GetWindowRect(hwnd,&r) && !MonitorFromRect(&r,MONITOR_DEFAULTTONULL)));
    if (hidden==v->window_occluded) { return; }
    v->window_occluded=hidden;
    if (hidden) {
        if (!g_atomic_int_get(&v->occluded)) { v->occ_start=morph_tick(&v->stats); }
        g_atomic_int_set(&v->occluded,1); morph_displayed(v,0);
        morph_input_reset(&v->input);
    } else {
        g_atomic_int_set(&v->occluded,0);
        morph_add(&v->stats,MS_OCC_US,morph_us(&v->stats,v->occ_start,morph_tick(&v->stats)));
        v->occ_start=0; v->deadline=0; v->repaint=true;
    }
}
static gpointer morph_gpu_worker(gpointer opaque)
{
    MorphView *view=opaque;
    HWND hwnd=view->render_hwnd;
    /* GetClientRect and the input viewport must agree on physical pixels. */
    HANDLE prior_dpi = morph_thread_dpi((HANDLE)(LONG_PTR)-4);
    HANDLE events[3]={view->stop,view->render_kick,NULL};
    view->repaint=true;
    for (;;) {
        DWORD n=2, delay=INFINITE;
        ULONGLONG now=GetTickCount64();
        if (g_atomic_int_get(&view->visible)) { morph_check_visibility(view,hwnd,now); }
        if (view->window_occluded && g_atomic_int_get(&view->visible)) {
            delay=(DWORD)(view->next_visibility>now ? view->next_visibility-now : 0);
        } else if (!view->gave_up && g_atomic_int_get(&view->visible)) {
            if (view->deadline && now >= view->deadline) {
                view->deadline=0;
                if (g_atomic_int_get(&view->occluded) && view->gpu.swap) {
                    HRESULT hr=MC(view->gpu.swap,Present,0,DXGI_PRESENT_TEST);
                    if (hr==S_OK) {
                        g_atomic_int_set(&view->occluded,0);
                        morph_add(&view->stats,MS_OCC_US,morph_us(&view->stats,view->occ_start,morph_tick(&view->stats)));
                        view->occ_start=0; view->repaint=true;
                    } else { morph_ui_result(view,hr); }
                }
            }
            if (!view->gpu.dev && !view->deadline && !view->gave_up) {
                int64_t init=morph_tick(&view->stats);
                HRESULT hr=morph_d3d_open(&view->gpu,hwnd);
                morph_time(&view->stats,MT_INIT,init,morph_tick(&view->stats));
                if (FAILED(hr)) { morph_ui_result(view,hr); }
                else {
                    if (view->recoveries) { morph_add(&view->stats,MS_RECOVER,1); }
                    view->repaint=true;
                }
            }
            if (view->deadline) {
                now=GetTickCount64();
                delay=(DWORD)(view->deadline>now ? view->deadline-now : 0);
            } else if (view->repaint && view->gpu.latency && !view->gave_up) {
                events[n++]=view->gpu.latency;
            }
        }
        if (view->gave_up) { break; }
        DWORD result=WaitForMultipleObjects(n,events,FALSE,delay);
        if (result==WAIT_OBJECT_0) { break; }
        if (result==WAIT_OBJECT_0+1) { view->repaint=true; }
        if (n==3 && result==WAIT_OBJECT_0+2 && g_atomic_int_get(&view->visible)) {
            morph_ui_render(view,hwnd);
        }
        if (result==WAIT_FAILED) { morph_ui_result(view,E_FAIL); break; }
    }
    morph_d3d_close(&view->gpu);
    if (view->occ_start) {
        morph_add(&view->stats,MS_OCC_US,morph_us(&view->stats,view->occ_start,morph_tick(&view->stats)));
    }
    if (prior_dpi) { morph_thread_dpi(prior_dpi); }
    SetEvent(view->render_done); /* last access to view; no blocking UI join */
    return NULL;
}
#endif

static gpointer morph_window_thread(gpointer opaque)
{
    MorphView *view = opaque;
    bool gpu_started=false, closing=false;
    WNDCLASSW wc = {
        .lpfnWndProc = morph_window_proc,
        .hInstance = GetModuleHandleW(NULL),
        .hCursor = LoadCursorW(NULL, MAKEINTRESOURCEW(32512)),
        .lpszClassName = L"MorphRamfbView",
    };
    RECT bounds = { 0, 0, 800, 600 };
    HWND hwnd;
    MSG msg;
    bool ready = false;
    HANDLE prior_dpi=morph_thread_dpi((HANDLE)(LONG_PTR)-4); /* PER_MONITOR_AWARE_V2 */

    if (!RegisterClassW(&wc) && GetLastError() != ERROR_CLASS_ALREADY_EXISTS) {
        goto failed;
    }
    AdjustWindowRect(&bounds, WS_OVERLAPPEDWINDOW, FALSE);
    hwnd = CreateWindowExW(0, wc.lpszClassName, L"MORPH - ARM64 (view only)",
                           WS_OVERLAPPEDWINDOW, CW_USEDEFAULT, CW_USEDEFAULT,
                           bounds.right - bounds.left, bounds.bottom - bounds.top,
                           NULL, NULL, wc.hInstance, view);
    if (!hwnd) {
        goto failed;
    }
    HMENU menu = GetSystemMenu(hwnd, FALSE);
    if (menu) {
        AppendMenuW(menu, MF_STRING | MF_GRAYED, MORPH_SC_PASTE,
                    L"Type host clipboard text into guest...");
        AppendMenuW(menu, MF_STRING | MF_GRAYED, MORPH_SC_SHARE,
                    L"Share text both ways...");
    }
    view->render_hwnd=hwnd;
#ifdef MORPH_WITH_D3D11
    if (view->d3d) {
        GError *why=NULL;
        GThread *gpu=g_thread_try_new("morph-dxgi",morph_gpu_worker,view,&why);
        if (!gpu) {
            fprintf(stderr,"MORPH: cannot start D3D11 render worker\n");
            g_clear_error(&why); DestroyWindow(hwnd); goto failed;
        }
        gpu_started=true; g_thread_unref(gpu);
    }
#endif
    ShowWindow(hwnd,SW_SHOWNORMAL);
    fprintf(stderr,"MORPH: native ramfb window created\n"); fflush(stderr);
    for (;;) {
        HANDLE events[2]={view->stop,view->changed};
        DWORD n=2;
        if (closing) {
            if (!gpu_started || WaitForSingleObject(view->render_done,0)==WAIT_OBJECT_0) { break; }
            events[0]=view->render_done; n=1;
        }
        DWORD result=MsgWaitForMultipleObjectsEx(n,events,INFINITE,QS_ALLINPUT,MWMO_INPUTAVAILABLE);
        if (result==WAIT_OBJECT_0 || result==WAIT_FAILED) {
            if (!closing) {
                closing=true;
                SetEvent(view->stop);
                if (IsWindow(hwnd)) { morph_cancel_capture(hwnd,&view->input); ShowWindow(hwnd,SW_HIDE); }
            }
        } else if (!closing && result==WAIT_OBJECT_0+1) {
            if (g_atomic_int_exchange(&view->clip_changed, 0)) {
                morph_clip_sync(hwnd, view, false);
            }
            if (g_atomic_int_exchange(&view->size_changed, 0) ||
                ready != !!g_atomic_int_get(&view->input.ready) ||
                (view->clip_status >= MC_WAITING && mc_state(&view->clip) != view->clip_status)) {
                ready=!!g_atomic_int_get(&view->input.ready);
                SendMessageW(hwnd,MORPH_INPUT_STATE,0,0);
            }
            if (view->d3d) { SetEvent(view->render_kick); }
            else { InvalidateRect(hwnd,NULL,FALSE); }
        }
        for (unsigned i=0;i<64 && PeekMessageW(&msg,NULL,0,0,PM_REMOVE);i++) {
            if (msg.message==WM_QUIT) { closing=true; SetEvent(view->stop); continue; }
            TranslateMessage(&msg); DispatchMessageW(&msg);
        }
    }
    if (IsWindow(hwnd)) { DestroyWindow(hwnd); }
    goto done;
failed:
    fprintf(stderr,"MORPH: native ramfb window unavailable\n"); fflush(stderr);
done:
    if (view->min_start) {
        morph_add(&view->stats,MS_MIN_US,morph_us(&view->stats,view->min_start,morph_tick(&view->stats)));
    }
    g_atomic_int_set(&view->visible,0);
    if (prior_dpi) { morph_thread_dpi(prior_dpi); }
    morph_view_unref(view);
    return NULL;
}

static void morph_refresh_interval(MorphView *v)
{
    qemu_console_listener_set_refresh(&v->listener, v->quiet >= 32 ? 250 :
                                     v->quiet >= 8 ? 80 : (v->d3d ? 16 : 33));
}

static void morph_input_dispatch(void *opaque)
{
    MorphView *v = opaque;
    bool activity;
    bool was = g_atomic_int_get(&v->input.ready);
    bool usable = v->surface_ok && g_atomic_int_get(&v->visible) &&
                  !g_atomic_int_get(&v->occluded) &&
                  !g_atomic_int_get(&v->presentation_failed);
    unsigned delay = morph_input_pump(&v->input, v->console, usable,
                                      v->frame.generation, &activity);
    if (delay) {
        /* A single timer for contention/bursts; no idle polling. */
        timer_mod(v->input_retry, qemu_clock_get_ms(QEMU_CLOCK_REALTIME) + delay);
    } else {
        timer_del(v->input_retry);
    }
    /* An idle screen may be 250 ms from the next poll. Re-arm the normal
     * refresh timer for a burst of input, without forcing a synchronous draw. */
    if (activity) {
        bool backed_off = v->quiet >= 8;
        v->quiet = 0;
        if (backed_off) {
            morph_refresh_interval(v);
        }
    }
    if (was != !!g_atomic_int_get(&v->input.ready)) {
        SetEvent(v->changed);
    }
}

static void morph_runstate(void *opaque, bool running, RunState state)
{
    MorphView *v = opaque;
    (void)state;
    if (!running) {
        morph_clip_stop(v);
        g_atomic_int_set(&v->input.ready, 0);
        morph_input_reset(&v->input);
        SetEvent(v->changed);
    }
    morph_input_dispatch(v);
    qemu_bh_schedule(v->input.wake);
}

static void morph_view_reset(void *opaque)
{
    MorphView *v = opaque;
    morph_clip_stop(v);
    g_atomic_int_set(&v->input.ready, 0);
    morph_input_reset(&v->input);
    SetEvent(v->changed);
}

static void morph_refresh(DisplayChangeListener *listener)
{
    MorphView *view = container_of(listener, MorphView, listener);
    DisplaySurface *surface;
    bool changed;

    uint64_t generation = view->frame.generation;

    if (!g_atomic_int_get(&view->visible) || g_atomic_int_get(&view->occluded) ||
        g_atomic_int_get(&view->presentation_failed)) {
        view->surface_ok = false;
        qemu_console_listener_set_refresh(listener, 250);
        return;
    }

    int64_t start = morph_tick(&view->stats);
    morph_add(&view->stats, MS_REQUEST, 1);
    qemu_console_hw_update(listener->con);
    surface = qemu_console_surface(listener->con);
    changed=morph_consume_surface(&view->frame,surface);
    morph_time(&view->stats, MT_PREP, start, morph_tick(&view->stats));
    if (changed) {
        view->quiet=0; morph_add(&view->stats,MS_CHANGE,1);
    } else if (view->quiet<32) { ++view->quiet; }
    morph_refresh_interval(view);
    /* Never apply queued clicks to a replacement screen geometry. */
    bool resized = generation != view->frame.generation;
    if (resized) {
        g_atomic_int_set(&view->input.ready, 0);
        morph_input_reset(&view->input);
    }
    bool valid = view->frame.width > 0;
    if (view->surface_ok != valid || resized) {
        view->surface_ok = valid;
        qemu_bh_schedule(view->input.wake);
    }
    if (changed || resized) {
        /* Auto-reset event: a slow window consumes only the latest frame. */
        SetEvent(view->changed);
    }
}

static const DisplayChangeListenerOps morph_view_ops = {
    .dpy_name = "morph-ramfb",
    .dpy_refresh = morph_refresh,
};

static MorphView *morph_view_start(QemuConsole *con, bool stats, bool d3d, Error **errp)
{
#ifndef MORPH_WITH_D3D11
    if (d3d) {
        error_setg(errp,"MORPH D3D11 is not compiled in; choose GDI or supply compiled shaders");
        return NULL;
    }
#endif
    MorphView *view = g_new0(MorphView, 1);
    view->d3d=d3d;
    GThread *thread;
    GError *error = NULL;

    view->refs = 1;
    view->console = con;
    morph_stats_init(&view->stats, stats);
    view->frame.stats = view->input.stats = &view->stats;
    InitializeSRWLock(&view->clip.lock);
    InitializeSRWLock(&view->frame.lock);
    InitializeSRWLock(&view->input.lock);
    view->changed = CreateEventW(NULL, FALSE, FALSE, NULL);
    view->stop = CreateEventW(NULL, TRUE, FALSE, NULL);
    if (d3d) {
        view->render_kick=CreateEventW(NULL,FALSE,FALSE,NULL);
        view->render_done=CreateEventW(NULL,TRUE,FALSE,NULL);
    }
    if (!view->changed || !view->stop || (d3d && (!view->render_kick || !view->render_done))) {
        error_setg(errp, "Cannot create MORPH display events");
        morph_view_unref(view);
        return NULL;
    }
    view->input.kbd = qkbd_state_init(con);
    view->input.wake = qemu_bh_new(morph_input_dispatch, view);
    view->input_retry = timer_new_ms(QEMU_CLOCK_REALTIME, morph_input_dispatch, view);
    view->vm_state = qemu_add_vm_change_state_handler(morph_runstate, view);
    g_atomic_int_inc(&view->refs);
    thread = g_thread_try_new("morph-view", morph_window_thread, view, &error);
    if (!thread) {
        error_setg(errp, "Cannot start MORPH display: %s", error->message);
        g_error_free(error);
        qemu_del_vm_change_state_handler(view->vm_state);
        timer_free(view->input_retry);
        qemu_bh_delete(view->input.wake);
        qkbd_state_free(view->input.kbd);
        morph_view_unref(view);
        morph_view_unref(view);
        return NULL;
    }
    g_thread_unref(thread);
    qemu_register_reset(morph_view_reset, view);
    qemu_console_register_listener(con, &view->listener, &morph_view_ops);
    return view;
}

static void morph_view_stop(MorphView *view)
{
    if (view) {
        morph_clip_stop(view);
        qemu_unregister_reset(morph_view_reset, view);
        qemu_del_vm_change_state_handler(view->vm_state);
        qemu_console_unregister_listener(&view->listener);
        AcquireSRWLockExclusive(&view->input.lock);
        QEMUBH *wake = view->input.wake;
        view->input.wake = NULL;
        g_atomic_int_set(&view->input.ready, 0);
        morph_input_reset_locked(&view->input, true);
        ReleaseSRWLockExclusive(&view->input.lock);
        qemu_bh_delete(wake);
        timer_del(view->input_retry);
        timer_free(view->input_retry);
        morph_release(&view->input, view->console);
        qkbd_state_free(view->input.kbd);
        SetEvent(view->stop);
        morph_view_unref(view);
    }
}
