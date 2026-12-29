/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Guest only. No writes until the user confirms a specific change. */
#define START_DIR L"\\MorphTextGuest"
#define START_FILE L"\\MORPHCLP.EXE"
#define START_ARG "--sign-in"
#define START_RUN L"Software\\Microsoft\\Windows\\CurrentVersion\\Run"
#define START_NAME L"MorphTextGuest"

typedef struct Startup {
    WCHAR path[MAX_PATH], command[MAX_PATH];
} Startup;

enum StartupState { START_BLOCKED, START_OFF, START_ON };

static bool startup_path(Startup *s, const WCHAR *base)
{
    if (!((base[0] >= L'A' && base[0] <= L'Z') || (base[0] >= L'a' && base[0] <= L'z')) ||
        base[1] != L':' || base[2] != L'\\' ||
        wcslen(base) + ARRAYSIZE(START_DIR START_FILE L"\"\" --sign-in") > MAX_PATH) { return false; }
    for (const WCHAR *p = base + 3; ; ++p) {
        if (!*p || *p == L'\\') {
            if (p[-1] == L'\\' || p[-1] == L'.' || p[-1] == L' ') { return false; }
            if (!*p) { break; }
        } else if (*p < 32 || wcschr(L"\"/:*?<>|%", *p)) { return false; }
    }
    wcscpy(s->path, base);
    wcscat(s->path, START_DIR START_FILE);
    wcscpy(s->command, L"\"");
    wcscat(s->command, s->path);
    wcscat(s->command, L"\" --sign-in");
    return true;
}

static enum StartupState startup_state(const Startup *s, LONG status, DWORD type,
                                        const WCHAR *value, DWORD bytes)
{
    if (status == ERROR_FILE_NOT_FOUND) { return START_OFF; }
    size_t expected = (wcslen(s->command) + 1) * sizeof(WCHAR);
    return status == ERROR_SUCCESS && type == REG_SZ && bytes == expected &&
           !memcmp(value, s->command, expected) ? START_ON : START_BLOCKED;
}

static enum StartupState startup_query(const Startup *s, HKEY key)
{
    WCHAR value[MAX_PATH];
    DWORD type = 0, bytes = sizeof(value);
    LONG status = RegQueryValueExW(key, START_NAME, NULL, &type, (BYTE *)value, &bytes);
    return startup_state(s, status, type, value, bytes);
}

static enum StartupState startup_check(Startup *s)
{
    WCHAR base[MAX_PATH];
    DWORD n = GetEnvironmentVariableW(L"LOCALAPPDATA", base, MAX_PATH);
    if (!n || n >= MAX_PATH || !startup_path(s, base)) { return START_BLOCKED; }
    HKEY key;
    LONG status = RegOpenKeyExW(HKEY_CURRENT_USER, START_RUN, 0, KEY_QUERY_VALUE, &key);
    if (status == ERROR_FILE_NOT_FOUND) { return START_OFF; }
    if (status != ERROR_SUCCESS) { return START_BLOCKED; }
    enum StartupState state = startup_query(s, key);
    RegCloseKey(key);
    return state;
}

static bool startup_local_directory(HANDLE h, const WCHAR *path)
{
    WCHAR final[MAX_PATH + 4];
    DWORD n = GetFinalPathNameByHandleW(h, final, ARRAYSIZE(final), VOLUME_NAME_DOS);
    return n > 4 && n < ARRAYSIZE(final) && !wcsncmp(final, L"\\\\?\\", 4) &&
           !_wcsicmp(final + 4, path);
}

static bool startup_plain(HANDLE h, bool directory)
{
    BY_HANDLE_FILE_INFORMATION info;
    return h != INVALID_HANDLE_VALUE && GetFileType(h) == FILE_TYPE_DISK &&
           GetFileInformationByHandle(h, &info) && !(info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) &&
           !!(info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) == directory &&
           (directory || info.nNumberOfLinks == 1);
}

/* Walk from a fixed drive, holding each ordinary directory against writes
 * and renames until registration completes. Only create the final directory. */
static bool startup_copy(const Startup *s, HKEY key)
{
    WCHAR path[MAX_PATH];
    wcscpy(path, s->path);
    HANDLE dirs[MAX_PATH / 2], src = INVALID_HANDLE_VALUE, dst = INVALID_HANDLE_VALUE;
    unsigned count = 0;
    bool ok = false, created = false;
    WCHAR *last = wcsrchr(path, L'\\');
    for (WCHAR *p = path + 2; p; p = wcschr(p + 1, L'\\')) {
        WCHAR *end = p == path + 2 ? p + 1 : p;
        WCHAR saved = *end;
        *end = 0;
        if (p == path + 2 && GetDriveTypeW(path) != DRIVE_FIXED) { goto done; }
        if (p == last && !CreateDirectoryW(path, NULL) && GetLastError() != ERROR_ALREADY_EXISTS) { goto done; }
        HANDLE dir = CreateFileW(path, FILE_LIST_DIRECTORY | FILE_READ_ATTRIBUTES, FILE_SHARE_READ, NULL, OPEN_EXISTING,
                                 FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT, NULL);
        if (dir == INVALID_HANDLE_VALUE) { goto done; }
        dirs[count++] = dir;
        if (!startup_plain(dir, true) || !startup_local_directory(dir, path)) { goto done; }
        *end = saved;
    }
    DWORD n = GetModuleFileNameW(NULL, path, MAX_PATH);
    if (!n || n >= MAX_PATH) { goto done; }
    src = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT, NULL);
    LARGE_INTEGER size;
    if (!startup_plain(src, false) || !GetFileSizeEx(src, &size) || size.QuadPart < 512 ||
        size.QuadPart > 512 * 1024) { goto done; }
    dst = CreateFileW(s->path, GENERIC_WRITE | DELETE, FILE_SHARE_READ, NULL, CREATE_NEW,
                      FILE_FLAG_OPEN_REPARSE_POINT, NULL);
    created = dst != INVALID_HANDLE_VALUE;
    if (!created && GetLastError() == ERROR_FILE_EXISTS) {
        dst = CreateFileW(s->path, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING,
                          FILE_FLAG_OPEN_REPARSE_POINT, NULL);
        LARGE_INTEGER other;
        if (!startup_plain(dst, false) || !GetFileSizeEx(dst, &other) || other.QuadPart != size.QuadPart) { goto done; }
    }
    if (dst == INVALID_HANDLE_VALUE) { goto done; }
    for (DWORD left = size.LowPart; left;) {
        BYTE a[4096], b[4096];
        DWORD chunk = left < sizeof(a) ? left : sizeof(a), got;
        if (!ReadFile(src, a, chunk, &got, NULL) || got != chunk) { goto done; }
        if (created) {
            if (!WriteFile(dst, a, chunk, &got, NULL) || got != chunk) { goto done; }
        } else if (!ReadFile(dst, b, chunk, &got, NULL) || got != chunk || memcmp(a, b, chunk)) { goto done; }
        left -= chunk;
    }
    if (created && !FlushFileBuffers(dst)) { goto done; }
    ok = startup_query(s, key) == START_OFF &&
         RegSetValueExW(key, START_NAME, 0, REG_SZ, (const BYTE *)s->command,
                        (DWORD)((wcslen(s->command) + 1) * sizeof(WCHAR))) == ERROR_SUCCESS;
done:
    if (!ok && created) {
        FILE_DISPOSITION_INFO remove = { TRUE };
        SetFileInformationByHandle(dst, FileDispositionInfo, &remove, sizeof(remove));
    }
    if (dst != INVALID_HANDLE_VALUE) { CloseHandle(dst); }
    if (src != INVALID_HANDLE_VALUE) { CloseHandle(src); }
    /* Leave an empty directory after a failed copy rather than deleting by path. */
    while (count) { CloseHandle(dirs[--count]); }
    return ok;
}

static bool startup_change(const Startup *s, enum StartupState previous)
{
    HKEY key;
    if (previous == START_BLOCKED) { return false; }
    REGSAM access = KEY_QUERY_VALUE | KEY_SET_VALUE;
    LONG status = previous == START_ON ? RegOpenKeyExW(HKEY_CURRENT_USER, START_RUN, 0, access, &key) :
                  RegCreateKeyExW(HKEY_CURRENT_USER, START_RUN, 0, NULL, 0, access, NULL, &key, NULL);
    if (status != ERROR_SUCCESS) { return false; }
    bool ok = startup_query(s, key) == previous && (previous == START_ON ?
        RegDeleteValueW(key, START_NAME) == ERROR_SUCCESS : startup_copy(s, key));
    RegCloseKey(key);
    return ok;
}
