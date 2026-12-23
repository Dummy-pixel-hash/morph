/* SPDX-License-Identifier: GPL-2.0-or-later */
/* UI-thread only. No process-wide DPI or display-mode changes. */
typedef struct MorphWindowMode {
    WINDOWPLACEMENT placement;
    LONG_PTR style;
    bool full, eat_enter;
} MorphWindowMode;
typedef HANDLE (WINAPI *MorphThreadDpiFn)(HANDLE);
static HANDLE morph_thread_dpi(HANDLE context)
{
    /* Windows 10+ optional API; leave old context alone when not available. */
    HMODULE user=GetModuleHandleW(L"user32.dll");
    MorphThreadDpiFn fn=NULL;
    if (user) {
        FARPROC proc=GetProcAddress(user,"SetThreadDpiAwarenessContext");
        /* Avoid incompatible-function-pointer cast warnings on Clang/MinGW. */
        if (sizeof(fn)==sizeof(proc)) { memcpy(&fn,&proc,sizeof(fn)); }
    }
    return fn ? fn(context) : NULL;
}
static bool morph_window_style(HWND hwnd, LONG_PTR style)
{
    SetLastError(ERROR_SUCCESS);
    return SetWindowLongPtrW(hwnd,GWL_STYLE,style)!=0 || GetLastError()==ERROR_SUCCESS;
}
static bool morph_fullscreen(HWND hwnd, MorphWindowMode *m)
{
    if (!m->full) {
        MONITORINFO monitor={.cbSize=sizeof(monitor)};
        m->placement.length=sizeof(m->placement);
        if (!GetWindowPlacement(hwnd,&m->placement) ||
            !GetMonitorInfoW(MonitorFromWindow(hwnd,MONITOR_DEFAULTTONEAREST),&monitor)) {
            return false;
        }
        m->style=GetWindowLongPtrW(hwnd,GWL_STYLE);
        if (!morph_window_style(hwnd,(m->style & ~WS_OVERLAPPEDWINDOW)|WS_POPUP)) {
            return false;
        }
        RECT r=monitor.rcMonitor;
        if (!SetWindowPos(hwnd,NULL,r.left,r.top,r.right-r.left,r.bottom-r.top,
                         SWP_NOZORDER|SWP_NOACTIVATE|SWP_FRAMECHANGED)) {
            morph_window_style(hwnd,m->style); SetWindowPlacement(hwnd,&m->placement);
            return false;
        }
        m->full=true;
    } else {
        if (!morph_window_style(hwnd,m->style) || !SetWindowPlacement(hwnd,&m->placement) ||
            !SetWindowPos(hwnd,NULL,0,0,0,0,SWP_NOMOVE|SWP_NOSIZE|SWP_NOZORDER|
                          SWP_NOACTIVATE|SWP_FRAMECHANGED)) { return false; }
        m->full=false;
    }
    return true;
}
