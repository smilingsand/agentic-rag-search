"""Windows-only local-file primitives. No replace or copy/delete fallback."""
from contextlib import contextmanager
from functools import lru_cache
import os


class UnsafeHandle(OSError):
    pass


def extended_path(path):
    raw = str(path)
    return '\\\\?\\UNC\\' + raw[2:] if raw.startswith('\\\\') else '\\\\?\\' + raw


@lru_cache(maxsize=1)
def _api():
    if os.name != 'nt':
        raise OSError('Asset Store currently requires Windows local filesystem semantics')
    import ctypes
    from ctypes import wintypes as w

    class FileInfo(ctypes.Structure):
        _fields_ = [('attributes', w.DWORD), ('created', w.FILETIME), ('accessed', w.FILETIME),
                    ('written', w.FILETIME), ('volume', w.DWORD), ('size_high', w.DWORD),
                    ('size_low', w.DWORD), ('links', w.DWORD), ('index_high', w.DWORD), ('index_low', w.DWORD)]

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    kernel.CreateFileW.restype = w.HANDLE
    kernel.GetFileInformationByHandle.argtypes = [w.HANDLE, ctypes.POINTER(FileInfo)]
    kernel.GetFileInformationByHandle.restype = w.BOOL
    kernel.GetFileType.argtypes = [w.HANDLE]
    kernel.GetFileType.restype = w.DWORD
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.CloseHandle.restype = w.BOOL
    kernel.MoveFileExW.argtypes = [w.LPCWSTR, w.LPCWSTR, w.DWORD]
    kernel.MoveFileExW.restype = w.BOOL
    return ctypes, kernel, FileInfo


def move_noreplace(source, destination):
    ctypes, kernel, _ = _api()
    # WRITE_THROUGH, without REPLACE_EXISTING or COPY_ALLOWED. Cross-volume
    # operations fail, rather than falling back to copy/delete.
    if not kernel.MoveFileExW(extended_path(source), extended_path(destination), 0x8):
        error = ctypes.get_last_error()
        if error in (80, 183):
            raise FileExistsError(error, 'Immutable target already exists')
        raise ctypes.WinError(error)


@contextmanager
def open_read(path):
    import msvcrt
    ctypes, kernel, FileInfo = _api()
    # GENERIC_READ, FILE_SHARE_READ only, OPEN_EXISTING, OPEN_REPARSE_POINT.
    # This handle denies concurrent file data writes/deletes while reading.
    handle = kernel.CreateFileW(extended_path(path), 0x80000000, 0x1, None, 3, 0x00200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = FileInfo()
        if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if kernel.GetFileType(handle) != 1 or info.attributes & (0x10 | 0x400) or info.links != 1:
            raise UnsafeHandle('Asset handle is not a single-link regular disk file')
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        handle = None  # descriptor now owns the handle
        try:
            stream = os.fdopen(fd, 'rb')
        except BaseException:
            os.close(fd)
            raise
        with stream:
            yield stream
    finally:
        if handle is not None:
            kernel.CloseHandle(handle)
