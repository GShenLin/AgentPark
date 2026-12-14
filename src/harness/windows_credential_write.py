"""Write a generic CREDENTIALW without transcoding its application-owned blob."""
import ctypes
from ctypes import wintypes as w

import win32cred


class _CredentialW(ctypes.Structure):
    _fields_ = [
        ('Flags', w.DWORD), ('Type', w.DWORD), ('TargetName', w.LPWSTR), ('Comment', w.LPWSTR),
        ('LastWritten', w.FILETIME), ('CredentialBlobSize', w.DWORD),
        ('CredentialBlob', ctypes.POINTER(ctypes.c_ubyte)), ('Persist', w.DWORD),
        ('AttributeCount', w.DWORD), ('Attributes', ctypes.c_void_p),
        ('TargetAlias', w.LPWSTR), ('UserName', w.LPWSTR),
    ]


_write = ctypes.WinDLL('advapi32', use_last_error=True).CredWriteW
_write.argtypes = [ctypes.POINTER(_CredentialW), w.DWORD]
_write.restype = w.BOOL


def write_generic(target: str, blob: bytes, username: str, persist: int) -> None:
    buffer = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    record = _CredentialW(Type=win32cred.CRED_TYPE_GENERIC, TargetName=target, UserName=username,
                          Persist=persist, CredentialBlobSize=len(blob), CredentialBlob=buffer)
    try:
        if not _write(ctypes.byref(record), 0):
            raise RuntimeError(f'Windows credential write failed (error {ctypes.get_last_error()}).')
    finally:
        ctypes.memset(buffer, 0, len(blob))
