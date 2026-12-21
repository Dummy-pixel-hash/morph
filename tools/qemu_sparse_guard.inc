/* SPDX-License-Identifier: GPL-2.0-or-later */
/* MORPH: guard writes to a single managed, 64 GiB NTFS sparse image.
 * Never infer physical allocation from the highest written guest address.
 * The launcher holds the VM lock; one synchronous thread-pool writer at a
 * time can spend this file's budget. External volume users are not locked. */
#define MORPH_CAPACITY (UINT64_C(64) << 30)
#define MORPH_WINDOW (UINT64_C(1) << 30)
#define MORPH_BUFFER (UINT64_C(256) << 20)
#define MORPH_UNIT UINT64_C(65536)

static int64_t morph_allocated(HANDLE file)
{
    FILE_STANDARD_INFO info;

    if (!GetFileInformationByHandleEx(file, FileStandardInfo, &info,
                                      sizeof(info)) || info.DeletePending ||
        info.Directory || info.NumberOfLinks != 1 ||
        info.EndOfFile.QuadPart != MORPH_CAPACITY ||
        info.AllocationSize.QuadPart < 0 ||
        info.AllocationSize.QuadPart > MORPH_CAPACITY) {
        return -EIO;
    }
    return info.AllocationSize.QuadPart;
}

static bool morph_guard_init(BDRVRawState *s)
{
    BY_HANDLE_FILE_INFORMATION info;
    WCHAR fs[32];
    WCHAR path[512];
    WCHAR *end;
    DWORD length, sectors, bytes, unused1, unused2;
    DWORD mask = FILE_ATTRIBUTE_REPARSE_POINT | FILE_ATTRIBUTE_SPARSE_FILE |
                 FILE_ATTRIBUTE_COMPRESSED | FILE_ATTRIBUTE_ENCRYPTED;

    if (s->morph_reserve < (UINT64_C(20) << 30) ||
        !GetFileInformationByHandle(s->hfile, &info) ||
        (info.dwFileAttributes & mask) != FILE_ATTRIBUTE_SPARSE_FILE ||
        morph_allocated(s->hfile) < 0) {
        return false;
    }
    length = GetFinalPathNameByHandleW(s->hfile, path, ARRAY_SIZE(path),
                                       VOLUME_NAME_GUID);
    if (!length || length >= ARRAY_SIZE(path) ||
        !GetVolumeInformationByHandleW(s->hfile, NULL, 0, NULL, NULL, NULL,
                                       fs, ARRAY_SIZE(fs)) || wcscmp(fs, L"NTFS")) {
        return false;
    }
    end = wcschr(path, L'}');
    if (!end || end[1] != L'\\' || end - path + 3 > ARRAY_SIZE(s->morph_volume)) {
        return false;
    }
    end[2] = 0;
    memcpy(s->morph_volume, path, (end - path + 3) * sizeof(WCHAR));
    if (GetDriveTypeW(path) != DRIVE_FIXED ||
        !GetDiskFreeSpaceW(path, &sectors, &bytes, &unused1, &unused2) ||
        !sectors || !bytes || (uint64_t)sectors * bytes > MORPH_UNIT) {
        return false;
    }
    InitializeSRWLock(&s->morph_writer);
    return true;
}

static int morph_guarded_write(BDRVRawState *s, RawWin32AIOData *req)
{
    uint64_t start = req->aio_offset, bytes = req->aio_nbytes;
    uint64_t worst, remaining, free_bytes, growth;
    int64_t used;
    ULARGE_INTEGER available;
    int ret = -EIO;

    AcquireSRWLockExclusive(&s->morph_writer);
    if (s->morph_failed || start > MORPH_CAPACITY ||
        bytes > MORPH_CAPACITY - start || bytes > MORPH_WINDOW) {
        goto out;
    }
    used = morph_allocated(s->hfile);
    if (used < 0 || !GetDiskFreeSpaceExW(s->morph_volume, &available, NULL, NULL)) {
        goto out;
    }
    /* Count all touched 64 KiB units, including an unaligned first/last
     * unit. Even overwrites are charged conservatively before dispatch.
     * Only actual NTFS allocation consumes the window across requests. */
    remaining = MORPH_CAPACITY - used;
    worst = MIN(remaining, ROUND_UP((start % MORPH_UNIT) + bytes, MORPH_UNIT));
    free_bytes = available.QuadPart;
    if (free_bytes < s->morph_reserve ||
        free_bytes - s->morph_reserve < MORPH_BUFFER + worst) {
        ret = -ENOSPC;
        goto out;
    }
    if (used + worst > s->morph_ceiling) {
        growth = MIN(remaining, MAX(MORPH_WINDOW, worst));
        if (free_bytes - s->morph_reserve < MORPH_BUFFER + growth) {
            ret = -ENOSPC;
            goto out;
        }
        s->morph_ceiling = used + growth;
    }
    if (handle_aiocb_rw(req) == bytes) {
        ret = 0;
    }
out:
    if (ret && !s->morph_failed) {
        s->morph_failed = true;
        error_report("MORPH sparse guard stopped writes: %s", strerror(-ret));
    }
    ReleaseSRWLockExclusive(&s->morph_writer);
    return ret;
}
