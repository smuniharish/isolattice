"""Windows ACL checks for a remote journal's existing storage."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from ..errors import SandboxBackendError

if TYPE_CHECKING:
    from pathlib import Path

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)

    _SYSTEM = "S-1-5-18"
    _ADMINISTRATORS = "S-1-5-32-544"
    _TRUSTED_INSTALLER = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
    _OWNER_RIGHTS = "S-1-3-4"
    _NO_TOKEN = 1008
    _INSUFFICIENT_BUFFER = 122
    _OWNER_AND_DACL = 0x00000005
    _OBJECT_INHERIT = 0x01
    _INHERIT_ONLY = 0x08
    _ANCESTOR_MUTATION = 0x500D0150

    class _SidAndAttributes(ctypes.Structure):
        _fields_ = (("sid", ctypes.c_void_p), ("attributes", wintypes.DWORD))

    class _AclSizeInformation(ctypes.Structure):
        _fields_ = (
            ("ace_count", wintypes.DWORD),
            ("bytes_in_use", wintypes.DWORD),
            ("bytes_free", wintypes.DWORD),
        )

    class _AceHeader(ctypes.Structure):
        _fields_ = (
            ("kind", wintypes.BYTE),
            ("flags", wintypes.BYTE),
            ("size", wintypes.WORD),
        )

    class _AllowedAce(ctypes.Structure):
        _fields_ = (("header", _AceHeader), ("mask", wintypes.DWORD), ("sid_start", wintypes.DWORD))

    _advapi.OpenProcessToken.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    )
    _advapi.OpenProcessToken.restype = wintypes.BOOL
    _advapi.OpenThreadToken.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.BOOL,
        ctypes.POINTER(wintypes.HANDLE),
    )
    _advapi.OpenThreadToken.restype = wintypes.BOOL
    _advapi.GetTokenInformation.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    )
    _advapi.GetTokenInformation.restype = wintypes.BOOL
    _advapi.GetNamedSecurityInfoW.argtypes = (
        wintypes.LPCWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    )
    _advapi.GetNamedSecurityInfoW.restype = wintypes.DWORD
    _advapi.GetAclInformation.argtypes = (
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_int,
    )
    _advapi.GetAclInformation.restype = wintypes.BOOL
    _advapi.GetAce.argtypes = (ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p))
    _advapi.GetAce.restype = wintypes.BOOL
    _advapi.IsValidSid.argtypes = (ctypes.c_void_p,)
    _advapi.IsValidSid.restype = wintypes.BOOL
    _advapi.GetLengthSid.argtypes = (ctypes.c_void_p,)
    _advapi.GetLengthSid.restype = wintypes.DWORD
    _advapi.ConvertSidToStringSidW.argtypes = (
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_wchar_p),
    )
    _advapi.ConvertSidToStringSidW.restype = wintypes.BOOL
    _kernel.GetCurrentProcess.argtypes = ()
    _kernel.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel.GetCurrentThread.argtypes = ()
    _kernel.GetCurrentThread.restype = wintypes.HANDLE
    _kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel.CloseHandle.restype = wintypes.BOOL
    _kernel.LocalFree.argtypes = (ctypes.c_void_p,)
    _kernel.LocalFree.restype = ctypes.c_void_p
    _kernel.GetDriveTypeW.argtypes = (wintypes.LPCWSTR,)
    _kernel.GetDriveTypeW.restype = wintypes.UINT

    def _error(operation: str, code: int | None = None) -> SandboxBackendError:
        value = ctypes.get_last_error() if code is None else code
        return SandboxBackendError(f"remote journal {operation} failed with Windows error {value}")

    def _sid_string(sid: int | None) -> str:
        if not sid or not _advapi.IsValidSid(sid):
            raise SandboxBackendError("remote journal security descriptor contains an invalid SID")
        text = ctypes.c_wchar_p()
        if not _advapi.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            raise _error("SID conversion")
        try:
            if text.value is None:
                raise SandboxBackendError("remote journal SID conversion returned no value")
            return text.value
        finally:
            if _kernel.LocalFree(text):
                raise _error("SID memory release")

    def _token_sid(token: wintypes.HANDLE, kind: int) -> str:
        size = wintypes.DWORD()
        if _advapi.GetTokenInformation(token, kind, None, 0, ctypes.byref(size)):
            raise SandboxBackendError("remote journal token size query unexpectedly succeeded")
        if ctypes.get_last_error() != _INSUFFICIENT_BUFFER or not size.value:
            raise _error("token information size")
        buffer = ctypes.create_string_buffer(size.value)
        if not _advapi.GetTokenInformation(token, kind, buffer, size, ctypes.byref(size)):
            raise _error("token information inspection")
        return _sid_string(ctypes.cast(buffer, ctypes.POINTER(_SidAndAttributes)).contents.sid)

    def _trusted_sids() -> frozenset[str]:
        token = wintypes.HANDLE()
        if not _advapi.OpenThreadToken(
            _kernel.GetCurrentThread(), 0x0008, True, ctypes.byref(token)
        ):
            error = ctypes.get_last_error()
            if error != _NO_TOKEN:
                raise _error("thread token inspection", error)
            if not _advapi.OpenProcessToken(
                _kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)
            ):
                raise _error("process token inspection")
        try:
            trusted = frozenset(
                (_token_sid(token, 1), _SYSTEM, _ADMINISTRATORS, _TRUSTED_INSTALLER)
            )
            if _token_sid(token, 4) not in trusted:
                raise SandboxBackendError(
                    "remote journal token has an untrusted default file owner"
                )
            return trusted
        finally:
            if not _kernel.CloseHandle(token):
                raise _error("token handle release")

    def _validate_acl(path: Path, trusted: frozenset[str], *, private: bool) -> None:
        owner = ctypes.c_void_p()
        dacl = ctypes.c_void_p()
        descriptor = ctypes.c_void_p()
        result = _advapi.GetNamedSecurityInfoW(
            str(path),
            1,
            _OWNER_AND_DACL,
            ctypes.byref(owner),
            None,
            ctypes.byref(dacl),
            None,
            ctypes.byref(descriptor),
        )
        try:
            if result:
                raise _error("security descriptor inspection", result)
            if _sid_string(owner.value) not in trusted or not dacl.value:
                raise SandboxBackendError(
                    "remote journal storage has an untrusted owner or null DACL"
                )
            info = _AclSizeInformation()
            if not _advapi.GetAclInformation(dacl, ctypes.byref(info), ctypes.sizeof(info), 2):
                raise _error("DACL inspection")
            inheritable = False
            for index in range(info.ace_count):
                pointer = ctypes.c_void_p()
                if not _advapi.GetAce(dacl, index, ctypes.byref(pointer)) or not pointer.value:
                    raise _error("DACL entry inspection")
                header = ctypes.cast(pointer, ctypes.POINTER(_AceHeader)).contents
                if header.kind == 1:
                    continue
                if header.kind != 0 or header.size < _AllowedAce.sid_start.offset + 8:
                    raise SandboxBackendError("remote journal DACL contains an unsupported entry")
                ace = ctypes.cast(pointer, ctypes.POINTER(_AllowedAce)).contents
                sid = pointer.value + _AllowedAce.sid_start.offset
                if not _advapi.IsValidSid(sid) or (
                    _advapi.GetLengthSid(sid) > header.size - _AllowedAce.sid_start.offset
                ):
                    raise SandboxBackendError("remote journal DACL contains an invalid SID")
                allowed = (trustee := _sid_string(sid)) == _OWNER_RIGHTS or trustee in trusted
                if private:
                    if not allowed and ace.mask:
                        raise SandboxBackendError("remote journal storage DACL is not private")
                    inheritable |= bool(allowed and ace.mask and header.flags & _OBJECT_INHERIT)
                elif (
                    not allowed
                    and not header.flags & _INHERIT_ONLY
                    and ace.mask & _ANCESTOR_MUTATION
                ):
                    raise SandboxBackendError("remote journal ancestor DACL allows replacement")
            if private and path.is_dir() and not inheritable:
                raise SandboxBackendError("remote journal directory lacks private file inheritance")
        finally:
            if descriptor.value and _kernel.LocalFree(descriptor):
                raise _error("security descriptor memory release")

    def validate_directory(path: Path) -> None:
        """Refuse remote drives and directories whose ACLs do not protect the journal."""
        if _kernel.GetDriveTypeW(path.anchor) == 4:
            raise SandboxBackendError("remote journal storage must not use a network drive")
        trusted = _trusted_sids()
        for ancestor in reversed((path, *path.parents)):
            _validate_acl(ancestor, trusted, private=ancestor == path)

    def validate_file(path: Path) -> None:
        """Refuse existing journal files with an untrusted owner or DACL."""
        trusted = _trusted_sids()
        _validate_acl(path, trusted, private=True)
