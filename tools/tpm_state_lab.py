"""Windows-only TPM checkpoint lab. Use only in a private disposable test directory.

One trusted writer per VM. User-scoped DPAPI plus VM-specific entropy, not
hardware attestation, rollback protection or isolation from the same user.
"""
from contextlib import contextmanager
import ctypes as ct
from ctypes import wintypes as w
import os
import pathlib
import stat
import uuid

MAX_STATE = 512 * 1024
MAX_SEALED = MAX_STATE + 16384
DOMAIN = b'MORPH/libtpms/permanent/v1\0'


class Blob(ct.Structure):
    _fields_ = [('size', w.DWORD), ('data', ct.c_void_p)]


def api(lib, name, args, result=w.BOOL):
    fn = getattr(lib, name)
    fn.argtypes = args
    fn.restype = result
    return fn


def check(ok):
    if not ok:
        raise ct.WinError(ct.get_last_error())


def crypt(payload, vm_id, decrypt=False):
    if not 0 < len(payload) <= (MAX_SEALED if decrypt else MAX_STATE):
        raise ValueError('Invalid checkpoint length')
    lib = ct.WinDLL('crypt32', use_last_error=True)
    kernel = ct.WinDLL('kernel32', use_last_error=True)
    release = api(kernel, 'LocalFree', [ct.c_void_p], ct.c_void_p)
    ptr = ct.POINTER(Blob)
    transform = api(lib, 'CryptUnprotectData' if decrypt else 'CryptProtectData',
                    [ptr, ct.c_void_p, ptr, ct.c_void_p, ct.c_void_p, w.DWORD, ptr])
    entropy = DOMAIN + vm_id.bytes
    src = ct.create_string_buffer(payload)
    extra = ct.create_string_buffer(entropy)
    inp = Blob(len(payload), ct.addressof(src))
    salt = Blob(len(entropy), ct.addressof(extra))
    out = Blob()
    try:
        # CRYPTPROTECT_UI_FORBIDDEN, never CRYPTPROTECT_LOCAL_MACHINE.
        check(transform(ct.byref(inp), None, ct.byref(salt), None, None, 1, ct.byref(out)))
        if not out.data or not 0 < out.size <= (MAX_STATE if decrypt else MAX_SEALED):
            raise ValueError('Invalid DPAPI output size')
        return ct.string_at(out.data, out.size)
    finally:
        ct.memset(ct.addressof(src), 0, len(src))
        if out.data:
            ct.memset(out.data, 0, out.size)
            release(out.data)


def plain(path, directory):
    info = path.lstat()
    if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or not (
            stat.S_ISDIR(info.st_mode) if directory else
            stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= MAX_SEALED):
        raise ValueError('Unexpected TPM checkpoint path or size')


class Checkpoint:
    def __init__(self, root, vm_id, *, fresh=False):
        if not isinstance(vm_id, uuid.UUID) or vm_id.int == 0:
            raise ValueError('Missing VM identity')
        root = pathlib.Path(root)
        if not root.is_absolute() or not root.drive.endswith(':') or '..' in root.parts:
            raise ValueError('Expected a local lab directory')
        for path in (root, *root.parents):
            plain(path, True)
        self.vm_id = vm_id
        self.directory = root / vm_id.hex
        self.path = self.directory / 'permanent.dpapi'
        if fresh:
            # Python 3.13+ on Windows maps 0700 to a private directory ACL.
            # Require this behavior, not the silently ignored older mode.
            import sys
            if sys.version_info < (3, 13):
                raise RuntimeError('Private Windows mkdir requires Python 3.13+')
            self.directory.mkdir(mode=0o700, exist_ok=False)
        plain(self.directory, True)
        self.initial = fresh
        if not fresh:
            plain(self.path, False)  # never manufacture if existing state is missing

    @contextmanager
    def exclusive(self):
        """Hold the lab writer lease across load, worker lifetime and all commits."""
        plain(self.directory, True)
        kernel = ct.WinDLL('kernel32', use_last_error=True)
        create = api(kernel, 'CreateFileW', [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID,
                                            w.DWORD, w.DWORD, w.HANDLE], w.HANDLE)
        close = api(kernel, 'CloseHandle', [w.HANDLE])
        # OPEN_ALWAYS, share mode zero, non-inheritable, no reparse traversal.
        # Never unlink the lock name: an abandoned handle closes on process exit.
        path = self.directory / 'writer.lock'
        handle = create(str(path), 0xc0000000, 0, None, 4, 0x00200000, None)
        check(handle != w.HANDLE(-1).value)
        try:
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size or
                    info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise ValueError('Unexpected TPM lock file')
            yield self
        finally:
            check(close(handle))

    def load(self):
        plain(self.directory, True)
        plain(self.path, False)
        with self.path.open('rb') as src:
            sealed = src.read(MAX_SEALED + 1)
        return crypt(sealed, self.vm_id, decrypt=True)

    def save(self, state):
        plain(self.directory, True)
        if not self.initial:
            plain(self.path, False)
        sealed = crypt(state, self.vm_id)
        stage = self.directory / (uuid.uuid4().hex + '.new')
        move = api(ct.WinDLL('kernel32', use_last_error=True), 'MoveFileExW',
                   [w.LPCWSTR, w.LPCWSTR, w.DWORD])
        created = False
        try:
            with stage.open('xb') as dest:
                created = True
                if dest.write(sealed) != len(sealed):
                    raise OSError('Short checkpoint write')
                dest.flush()
                os.fsync(dest.fileno())
            # Same-directory rename, WRITE_THROUGH and (only on update) REPLACE_EXISTING.
            check(move(str(stage), str(self.path), 8 if self.initial else 9))
            self.initial = False
            created = False
        finally:
            if created:
                stage.unlink(missing_ok=True)
