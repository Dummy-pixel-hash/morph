/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Local Win32 output for standalone ramfb. Input starts disarmed. */
#define MORPH_INPUT_STATE (WM_APP + 1)
typedef struct MorphView {
    DisplayChangeListener listener;
    MorphFrame frame;
    MorphInput input;
    HANDLE changed;
    HANDLE stop;
    gint refs;
    gint visible;
} MorphView;

/* The window thread never touches a QEMU console or a guest memory mapping. */
static void morph_view_unref(MorphView *view)
{
    if (g_atomic_int_dec_and_test(&view->refs)) {
        morph_frame_destroy(&view->frame);
        if (view->changed) {
            CloseHandle(view->changed);
        }
        if (view->stop) {
            CloseHandle(view->stop);
        }
        g_free(view);
    }
}

static void morph_view_paint(HWND hwnd, MorphFrame *frame)
{
    PAINTSTRUCT ps;
    RECT client;
    HDC dc = BeginPaint(hwnd, &ps);

    if (dc && GetClientRect(hwnd, &client)) {
        morph_frame_draw(dc, &client, frame);
    }
    EndPaint(hwnd, &ps);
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
        case MORPH_INPUT_STATE:
            if (!g_atomic_int_get(&input->ready)) {
                morph_cancel_capture(hwnd, input);
            }
            SetWindowTextW(hwnd, g_atomic_int_get(&input->ready) ?
                           L"MORPH - ARM64 (local input)" : L"MORPH - ARM64 (view only)");
            return 0;
        case WM_KILLFOCUS:
        case WM_CANCELMODE:
            morph_cancel_capture(hwnd, input);
            break;
        case WM_CAPTURECHANGED:
            if (input->captured) {
                morph_cancel_capture(hwnd, input);
            }
            break;
        case WM_KEYDOWN: case WM_KEYUP:
        case WM_SYSKEYDOWN: case WM_SYSKEYUP:
            if (g_atomic_int_get(&input->ready) && GetFocus() == hwnd &&
                morph_key(input, msg, wp, lp)) {
                return 0;
            }
            break;
        case WM_MOUSEMOVE: case WM_MOUSEWHEEL:
        case WM_LBUTTONDOWN: case WM_LBUTTONUP:
        case WM_RBUTTONDOWN: case WM_RBUTTONUP:
        case WM_MBUTTONDOWN: case WM_MBUTTONUP:
            if (g_atomic_int_get(&input->ready) && GetFocus() == hwnd &&
                morph_pointer(hwnd, input, &view->frame, msg, wp, lp)) {
                return 0;
            }
            break;
        case WM_SIZE:
            if (wp == SIZE_MINIMIZED) {
                morph_cancel_capture(hwnd, input);
            }
            g_atomic_int_set(&view->visible, wp != SIZE_MINIMIZED);
            InvalidateRect(hwnd, NULL, FALSE);
            return 0;
        case WM_PAINT:
            morph_view_paint(hwnd, &view->frame);
            return 0;
        case WM_CLOSE:
            morph_cancel_capture(hwnd, input);
            /* The controller owns the bounded stop, not the UI thread. */
            if (MessageBoxW(hwnd, L"Stop the VM now? This ends the lab session "
                            L"without a Windows shutdown. Unsaved work may be lost.",
                            L"MORPH - Stop VM", MB_YESNO | MB_ICONWARNING |
                            MB_DEFBUTTON2) != IDYES) {
                return 0;
            }
            fprintf(stderr, "MORPH: native ramfb close requested\n");
            fflush(stderr);
            DestroyWindow(hwnd);
            return 0;
        case WM_DESTROY:
            morph_cancel_capture(hwnd, input);
            g_atomic_int_set(&view->visible, 0);
            PostQuitMessage(0);
            return 0;
        }
    }
    return DefWindowProcW(hwnd, msg, wp, lp);
}

static gpointer morph_window_thread(gpointer opaque)
{
    MorphView *view = opaque;
    HANDLE events[] = { view->stop, view->changed };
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
    ShowWindow(hwnd, SW_SHOWNORMAL);
    fprintf(stderr, "MORPH: native ramfb window created\n");
    fflush(stderr);
    for (;;) {
        DWORD result = MsgWaitForMultipleObjectsEx(2, events, INFINITE,
                                                  QS_ALLINPUT, MWMO_INPUTAVAILABLE);
        if (result == WAIT_FAILED) {
            DestroyWindow(hwnd);
            goto failed;
        }
        if (result == WAIT_OBJECT_0) {
            DestroyWindow(hwnd);
            break;
        }
        if (result == WAIT_OBJECT_0 + 1) {
            if (ready != g_atomic_int_get(&view->input.ready)) {
                ready = !ready;
                SendMessageW(hwnd, MORPH_INPUT_STATE, 0, 0);
            }
            InvalidateRect(hwnd, NULL, FALSE);
        }
        while (PeekMessageW(&msg, NULL, 0, 0, PM_REMOVE)) {
            if (msg.message == WM_QUIT) {
                goto done;
            }
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
    }
    goto done;
failed:
    fprintf(stderr, "MORPH: native ramfb window unavailable\n");
    fflush(stderr);
done:
    g_atomic_int_set(&view->visible, 0);
    morph_view_unref(view);
    return NULL;
}

static void morph_refresh(DisplayChangeListener *listener)
{
    MorphView *view = container_of(listener, MorphView, listener);
    DisplaySurface *surface;
    bool changed;
    bool was_ready = g_atomic_int_get(&view->input.ready);
    int width = view->frame.width;
    int height = view->frame.height;

    if (!g_atomic_int_get(&view->visible)) {
        morph_input_pump(&view->input, listener->con, false);
        if (was_ready) {
            SetEvent(view->changed);
        }
        qemu_console_listener_set_refresh(listener, 250);
        return;
    }
    qemu_console_listener_set_refresh(listener, 33);
    qemu_console_hw_update(listener->con);
    surface = qemu_console_surface(listener->con);
    if (surface && (surface_format(surface) == PIXMAN_x8r8g8b8 ||
                    surface_format(surface) == PIXMAN_a8r8g8b8)) {
        changed = morph_frame_publish(&view->frame, surface_data(surface),
                                      surface_width(surface), surface_height(surface),
                                      surface_stride(surface));
    } else {
        changed = morph_frame_publish(&view->frame, NULL, 0, 0, 0);
    }
    /* Never apply queued clicks to a replacement screen geometry. */
    bool resized = width != view->frame.width || height != view->frame.height;
    morph_input_pump(&view->input, listener->con,
                     view->frame.width > 0 && !(was_ready && resized));
    if (changed || was_ready != g_atomic_int_get(&view->input.ready)) {
        /* Auto-reset event: a slow window consumes only the latest frame. */
        SetEvent(view->changed);
    }
}

static const DisplayChangeListenerOps morph_view_ops = {
    .dpy_name = "morph-ramfb",
    .dpy_refresh = morph_refresh,
};

static MorphView *morph_view_start(QemuConsole *con, Error **errp)
{
    MorphView *view = g_new0(MorphView, 1);
    GThread *thread;
    GError *error = NULL;

    view->refs = 1;
    InitializeSRWLock(&view->frame.lock);
    InitializeSRWLock(&view->input.lock);
    view->changed = CreateEventW(NULL, FALSE, FALSE, NULL);
    view->stop = CreateEventW(NULL, TRUE, FALSE, NULL);
    if (!view->changed || !view->stop) {
        error_setg(errp, "Cannot create MORPH display events");
        morph_view_unref(view);
        return NULL;
    }
    g_atomic_int_inc(&view->refs);
    thread = g_thread_try_new("morph-view", morph_window_thread, view, &error);
    if (!thread) {
        error_setg(errp, "Cannot start MORPH display: %s", error->message);
        g_error_free(error);
        morph_view_unref(view);
        morph_view_unref(view);
        return NULL;
    }
    g_thread_unref(thread);
    view->input.kbd = qkbd_state_init(con);
    qemu_console_register_listener(con, &view->listener, &morph_view_ops);
    return view;
}

static void morph_view_stop(MorphView *view)
{
    if (view) {
        g_atomic_int_set(&view->input.ready, 0);
        morph_release(&view->input, view->listener.con);
        qemu_console_unregister_listener(&view->listener);
        qkbd_state_free(view->input.kbd);
        SetEvent(view->stop);
        morph_view_unref(view);
    }
}
