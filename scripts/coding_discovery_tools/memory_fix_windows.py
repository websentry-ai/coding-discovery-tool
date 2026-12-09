"""Fix It on Windows: the SYSTEM scan removes confirmed credentials from a user's memory file, through handles only."""
import contextlib
import ctypes
import functools
import hashlib
import ntpath
import os
import re
from ctypes import wintypes
from typing import Dict, Iterator, List, Optional, Tuple

from .memory_fix_helper import MAX_FILE_BYTES, _Failed, _replaced, _valid_spans

_FILE_OPEN, _FILE_CREATE = 1, 2
_DIRECTORY_FILE, _NON_DIRECTORY_FILE, _SYNCHRONOUS_IO, _OPEN_REPARSE_POINT = 0x1, 0x40, 0x20, 0x200000
_GENERIC_READ, _GENERIC_WRITE = 0x80000000, 0x40000000
_DELETE, _READ_CONTROL, _WRITE_DAC, _WRITE_OWNER, _SYNCHRONIZE = 0x10000, 0x20000, 0x40000, 0x80000, 0x100000
_TRAVERSE, _ADD_FILE, _READ_ATTRIBUTES = 0x20, 0x2, 0x80
_SHARE_READ, _SHARE_WRITE, _SHARE_DELETE = 0x1, 0x2, 0x4
_SHARE_ALL = _SHARE_READ | _SHARE_WRITE | _SHARE_DELETE
_FILE_OPTIONS = _NON_DIRECTORY_FILE | _SYNCHRONOUS_IO | _OPEN_REPARSE_POINT
_OBJ_CASE_INSENSITIVE = 0x40
_ATTRIBUTE_READONLY, _ATTRIBUTE_NORMAL, _ATTRIBUTE_REPARSE_POINT = 0x1, 0x80, 0x400
_RENAME_INFORMATION_EX, _DISPOSITION_INFORMATION, _DISPOSITION_INFORMATION_EX = 65, 13, 64
# FILE_DISPOSITION_DELETE | FILE_DISPOSITION_POSIX_SEMANTICS: the name goes at once, even while others hold it open.
_DELETE_NOW = 0x1 | 0x2
_MISSING_STATUSES = (0xC0000034, 0xC000003A)
_SHARING_VIOLATION, _NAME_COLLISION, _ACCESS_DENIED = 0xC0000043, 0xC0000035, 0xC0000022
_ACCESS_SYSTEM_SECURITY = 0x01000000
# Owner, group, DACL and SACL; a new owner needs SeRestorePrivilege, reading and setting a SACL SeSecurityPrivilege.
_SE_FILE_OBJECT, _SECURITY_TO_KEEP = 1, 0x1 | 0x2 | 0x4 | 0x8
# A user run cannot read or set audit entries, so it keeps the integrity label in their place.
_SECURITY_TO_KEEP_AS_USER = 0x1 | 0x2 | 0x4 | 0x10
_TOKEN_USER_CLASS, _SID_BUFFER_BYTES, _DACL_INFO, _LABEL_INFO = 1, 256, 0x4, 0x10
_DACL_AUTO_INHERIT_REQ, _SACL_AUTO_INHERIT_REQ, _DACL_AUTO_INHERITED, _SACL_AUTO_INHERITED = 0x100, 0x200, 0x400, 0x800
# Local and domain accounts only; Entra ID accounts (S-1-12-1-) are not yet tested.
_USER_ACCOUNT = re.compile(r"S-1-5-21-")
_TEMP_PROFILE = re.compile(r"temp(\..*)?", re.IGNORECASE)
_NEEDS_SYSTEM = "needs_system"
_PRIVILEGES = ("SeRestorePrivilege", "SeSecurityPrivilege")
_TOKEN_ADJUST_PRIVILEGES, _TOKEN_QUERY, _PRIVILEGE_ENABLED = 0x20, 0x8, 0x2
_ERROR_NOT_ALL_ASSIGNED = 1300
_FILE_BASIC_INFO, _FILE_STREAM_INFO = 0, 7
_STREAM_LIST_BYTES = 64 * 1024
# SYSTEM, LocalService and NetworkService, as macOS refuses root; an admin's file may be owned by Administrators.
_PRIVILEGED_OWNERS = ("S-1-5-18", "S-1-5-19", "S-1-5-20")
_FINAL_PATH_CHARS = 32768
_LOCAL_DRIVE = re.compile(r"[A-Za-z]:")


class _UnicodeString(ctypes.Structure):
    _fields_ = [("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT), ("Buffer", ctypes.c_void_p)]


class _ObjectAttributes(ctypes.Structure):
    _fields_ = [("Length", wintypes.ULONG), ("RootDirectory", wintypes.HANDLE),
                ("ObjectName", ctypes.POINTER(_UnicodeString)), ("Attributes", wintypes.ULONG),
                ("SecurityDescriptor", ctypes.c_void_p), ("SecurityQualityOfService", ctypes.c_void_p)]


class _IoStatus(ctypes.Structure):
    _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_size_t)]


class _FileInfo(ctypes.Structure):
    """BY_HANDLE_FILE_INFORMATION."""
    _fields_ = [("attributes", wintypes.DWORD), ("created", wintypes.FILETIME), ("accessed", wintypes.FILETIME),
                ("written", wintypes.FILETIME), ("volume", wintypes.DWORD), ("size_high", wintypes.DWORD),
                ("size_low", wintypes.DWORD), ("links", wintypes.DWORD), ("index_high", wintypes.DWORD),
                ("index_low", wintypes.DWORD)]


class _Luid(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class _BasicInfo(ctypes.Structure):
    """FILE_BASIC_INFO; a time of 0 leaves that time as it is."""
    _fields_ = [("CreationTime", ctypes.c_longlong), ("LastAccessTime", ctypes.c_longlong),
                ("LastWriteTime", ctypes.c_longlong), ("ChangeTime", ctypes.c_longlong),
                ("FileAttributes", wintypes.DWORD)]


class _TokenPrivilege(ctypes.Structure):
    """TOKEN_PRIVILEGES holding at most one privilege."""
    _fields_ = [("PrivilegeCount", wintypes.DWORD), ("Luid", _Luid), ("Attributes", wintypes.DWORD)]


class _Api:
    """The Win32 and native calls a fix makes, typed once."""

    def __init__(self) -> None:
        handle, ulong, dword, void = wintypes.HANDLE, wintypes.ULONG, wintypes.DWORD, ctypes.c_void_p
        self.ntdll = ctypes.WinDLL("ntdll")
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        self._type(self.ntdll.NtCreateFile, wintypes.LONG, ctypes.POINTER(handle), dword, void, void, void, ulong,
                   ulong, ulong, ulong, void, ulong)
        self._type(self.ntdll.NtSetInformationFile, wintypes.LONG, handle, void, void, ulong, ctypes.c_int)
        self._type(self.kernel32.CloseHandle, wintypes.BOOL, handle)
        self._type(self.kernel32.ReadFile, wintypes.BOOL, handle, void, dword, ctypes.POINTER(dword), void)
        self._type(self.kernel32.WriteFile, wintypes.BOOL, handle, void, dword, ctypes.POINTER(dword), void)
        self._type(self.kernel32.FlushFileBuffers, wintypes.BOOL, handle)
        self._type(self.kernel32.GetFileInformationByHandle, wintypes.BOOL, handle, ctypes.POINTER(_FileInfo))
        self._type(self.kernel32.GetFileInformationByHandleEx, wintypes.BOOL, handle, ctypes.c_int, void, dword)
        self._type(self.kernel32.SetFileInformationByHandle, wintypes.BOOL, handle, ctypes.c_int, void, dword)
        self._type(self.kernel32.GetFinalPathNameByHandleW, dword, handle, wintypes.LPWSTR, dword, dword)
        self._type(self.kernel32.GetCurrentProcess, handle)
        self._type(self.kernel32.LocalFree, void, void)
        self._type(self.advapi32.GetSecurityInfo, dword, handle, ctypes.c_int, dword, ctypes.POINTER(void), void,
                   ctypes.POINTER(void), void, ctypes.POINTER(void))
        self._type(self.advapi32.SetKernelObjectSecurity, wintypes.BOOL, handle, dword, void)
        self._type(self.advapi32.ConvertSidToStringSidW, wintypes.BOOL, void, ctypes.POINTER(void))
        self._type(self.advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW, wintypes.BOOL, void, dword,
                   dword, ctypes.POINTER(void), void)
        self._type(self.advapi32.GetSecurityDescriptorControl, wintypes.BOOL, void, ctypes.POINTER(wintypes.WORD),
                   ctypes.POINTER(dword))
        self._type(self.advapi32.SetSecurityDescriptorControl, wintypes.BOOL, void, wintypes.WORD, wintypes.WORD)
        self._type(self.advapi32.GetSecurityDescriptorSacl, wintypes.BOOL, void, ctypes.POINTER(wintypes.BOOL),
                   ctypes.POINTER(void), ctypes.POINTER(wintypes.BOOL))
        self._type(self.advapi32.OpenProcessToken, wintypes.BOOL, handle, dword, ctypes.POINTER(handle))
        self._type(self.advapi32.LookupPrivilegeValueW, wintypes.BOOL, wintypes.LPCWSTR, wintypes.LPCWSTR,
                   ctypes.POINTER(_Luid))
        self._type(self.advapi32.AdjustTokenPrivileges, wintypes.BOOL, handle, wintypes.BOOL,
                   ctypes.POINTER(_TokenPrivilege), dword, ctypes.POINTER(_TokenPrivilege), ctypes.POINTER(dword))
        self._type(self.advapi32.GetTokenInformation, wintypes.BOOL, handle, ctypes.c_int, void, dword,
                   ctypes.POINTER(dword))

    @staticmethod
    def _type(function, restype, *argtypes) -> None:
        function.restype, function.argtypes = restype, list(argtypes)


@functools.lru_cache(maxsize=None)
def _api() -> _Api:
    return _Api()


def _status_failure(status: int) -> _Failed:
    status &= 0xFFFFFFFF
    if status in _MISSING_STATUSES:
        return _Failed("missing")
    if status == _NAME_COLLISION:
        return _Failed("changed")
    failure = _Failed("in_use" if status == _SHARING_VIOLATION else "refused")
    # A user run that Windows turns away leaves the file to the SYSTEM scan, which may be let in.
    failure.access_denied = status == _ACCESS_DENIED
    return failure


def _contained(file_path: str, memory_root: str) -> Tuple[str, str]:
    """(folder, name) of a file on a local drive below memory_root once `..` is resolved by text, else refused."""
    path, root = ntpath.normpath(file_path), ntpath.normpath(memory_root)
    # A drive letter only: a UNC or device path could reach another machine or a raw device.
    if not all(_LOCAL_DRIVE.fullmatch(ntpath.splitdrive(each)[0]) for each in (path, root)):
        raise _Failed("refused")
    if not ntpath.normcase(path).startswith(ntpath.normcase(root).rstrip("\\") + "\\"):
        raise _Failed("refused")
    folder, name = ntpath.split(path)
    return folder, name


def _open(root: Optional[int], name: str, access: int, share: int, disposition: int, options: int) -> int:
    """A handle on name inside the root handle's folder, or on the NT path name when root is None."""
    encoded = name.encode("utf-16-le")
    buffer = ctypes.create_string_buffer(encoded + b"\0\0")
    text = _UnicodeString(len(encoded), len(encoded) + 2, ctypes.cast(buffer, ctypes.c_void_p))
    attributes = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), root, ctypes.pointer(text),
                                   _OBJ_CASE_INSENSITIVE, None, None)
    handle = wintypes.HANDLE()
    status = _api().ntdll.NtCreateFile(ctypes.byref(handle), access, ctypes.byref(attributes),
                                       ctypes.byref(_IoStatus()), None, _ATTRIBUTE_NORMAL, share, disposition,
                                       options, None, 0)
    if status != 0:
        raise _status_failure(status)
    return handle.value


def _close(handle: Optional[int]) -> None:
    if handle:
        _api().kernel32.CloseHandle(handle)


def _final_path(handle: int) -> str:
    """Where the handle's file really is, without the \\\\?\\ prefix; empty when it is not on a local drive."""
    buffer = ctypes.create_unicode_buffer(_FINAL_PATH_CHARS)
    length = _api().kernel32.GetFinalPathNameByHandleW(handle, buffer, _FINAL_PATH_CHARS, 0)
    if not 0 < length < _FINAL_PATH_CHARS or not buffer.value.startswith("\\\\?\\"):
        return ""
    return buffer.value[4:]


def _read_single_file(handle: int) -> bytes:
    """The file's bytes, refused for a link, a read-only file or a file with more than one name."""
    api, info = _api(), _FileInfo()
    if not api.kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise _Failed("refused")
    if info.attributes & (_ATTRIBUTE_REPARSE_POINT | _ATTRIBUTE_READONLY) or info.links != 1:
        raise _Failed("refused")
    if (info.size_high << 32 | info.size_low) > MAX_FILE_BYTES:
        raise _Failed("too_large")
    data, chunk, read = b"", ctypes.create_string_buffer(MAX_FILE_BYTES + 1), wintypes.DWORD()
    while len(data) <= MAX_FILE_BYTES:
        if not api.kernel32.ReadFile(handle, chunk, MAX_FILE_BYTES + 1 - len(data), ctypes.byref(read), None):
            raise _Failed("refused")
        if not read.value:
            break
        data += chunk.raw[:read.value]
    if len(data) > MAX_FILE_BYTES:
        raise _Failed("too_large")
    return data


def _write_all(handle: int, data: bytes) -> None:
    api, written = _api(), wintypes.DWORD()
    while data:
        if not api.kernel32.WriteFile(handle, data, len(data), ctypes.byref(written), None) or not written.value:
            raise _Failed("refused")
        data = data[written.value:]
    if not api.kernel32.FlushFileBuffers(handle):
        raise _Failed("refused")


def _set_privilege(token: int, name: str, attributes: int) -> Optional[int]:
    """Sets one privilege's state on the token; returns its state before, or None when the token does not hold it."""
    api, change = _api(), _TokenPrivilege(1, _Luid(), attributes)
    if not api.advapi32.LookupPrivilegeValueW(None, name, ctypes.byref(change.Luid)):
        return None
    before, size = _TokenPrivilege(), wintypes.DWORD()
    ctypes.set_last_error(0)
    if not api.advapi32.AdjustTokenPrivileges(token, False, ctypes.byref(change), ctypes.sizeof(before),
                                              ctypes.byref(before), ctypes.byref(size)):
        return None
    if ctypes.get_last_error() == _ERROR_NOT_ALL_ASSIGNED:
        return None
    # No previous state comes back when the privilege was already in the state asked for.
    return before.Attributes if before.PrivilegeCount else attributes


@contextlib.contextmanager
def _privileges() -> Iterator[None]:
    """Turns on the privileges a fix needs for the block and puts each back as it was; refused when one is missing."""
    api, token, changed = _api(), wintypes.HANDLE(), []
    if not api.advapi32.OpenProcessToken(api.kernel32.GetCurrentProcess(), _TOKEN_ADJUST_PRIVILEGES | _TOKEN_QUERY,
                                         ctypes.byref(token)):
        raise _Failed("refused")
    try:
        for name in _PRIVILEGES:
            before = _set_privilege(token.value, name, _PRIVILEGE_ENABLED)
            if before is None:
                raise _Failed("refused")
            changed.append((name, before))
        yield
    finally:
        for name, before in reversed(changed):
            _set_privilege(token.value, name, before)
        _close(token.value)


def _sid_text(sid: Optional[int]) -> str:
    api, text = _api(), ctypes.c_void_p()
    if not sid or not api.advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)):
        return ""
    try:
        return ctypes.wstring_at(text.value)
    finally:
        api.kernel32.LocalFree(text)


def _process_token(access: int) -> int:
    api, token = _api(), wintypes.HANDLE()
    if not api.advapi32.OpenProcessToken(api.kernel32.GetCurrentProcess(), access, ctypes.byref(token)):
        raise _Failed("refused")
    return token.value


@functools.lru_cache(maxsize=None)
def _token_user_sid() -> str:
    """The SID of the account this process runs as, as text; empty when it cannot be read."""
    token = _process_token(_TOKEN_QUERY)
    try:
        buffer, size = ctypes.create_string_buffer(_SID_BUFFER_BYTES), wintypes.DWORD()
        if not _api().advapi32.GetTokenInformation(token, _TOKEN_USER_CLASS, buffer, _SID_BUFFER_BYTES,
                                                   ctypes.byref(size)):
            return ""
        # TOKEN_USER starts with SID_AND_ATTRIBUTES, whose first field points at the SID.
        return _sid_text(ctypes.c_void_p.from_buffer(buffer).value)
    finally:
        _close(token)


def _profile_directory() -> str:
    """The profile folder Windows records for this process's account; empty when it has none."""
    userenv = ctypes.WinDLL("userenv", use_last_error=True)
    _Api._type(userenv.GetUserProfileDirectoryW, wintypes.BOOL, wintypes.HANDLE, wintypes.LPWSTR,
               ctypes.POINTER(wintypes.DWORD))
    token = _process_token(_TOKEN_QUERY)
    try:
        buffer, size = ctypes.create_unicode_buffer(_FINAL_PATH_CHARS), wintypes.DWORD(_FINAL_PATH_CHARS)
        return buffer.value if userenv.GetUserProfileDirectoryW(token, buffer, ctypes.byref(size)) else ""
    finally:
        _close(token)


def _compared(path: str) -> str:
    return ntpath.normcase(ntpath.normpath(path))


@functools.lru_cache(maxsize=None)
def _own_profile() -> str:
    """This account's profile folder as compared; empty for a temporary, linked or non-local profile."""
    try:
        profile = _profile_directory()
        if not _LOCAL_DRIVE.fullmatch(ntpath.splitdrive(profile)[0]) or _TEMP_PROFILE.fullmatch(
                ntpath.basename(ntpath.normpath(profile))):
            return ""
        folder = _open(None, "\\??\\" + ntpath.normpath(profile), _READ_ATTRIBUTES | _SYNCHRONIZE, _SHARE_ALL,
                       _FILE_OPEN, _DIRECTORY_FILE | _SYNCHRONOUS_IO)
        try:
            real = _final_path(folder)
        finally:
            _close(folder)
        # The open follows a junction, so a profile reached through one is not where Windows says it is.
        return _compared(profile) if real and _compared(real) == _compared(profile) else ""
    except Exception:  # pylint: disable=broad-except
        return ""


def is_own_profile(home: Optional[str]) -> bool:
    """True when home is the profile folder of the account this process runs as."""
    try:
        return bool(home) and bool(_own_profile()) and _compared(home) == _own_profile()
    except Exception:  # pylint: disable=broad-except
        return False


@functools.lru_cache(maxsize=None)
def is_user_run() -> bool:
    """True for a run as a local or domain user account that has its own profile; SYSTEM and services are not."""
    try:
        return bool(_USER_ACCOUNT.match(_token_user_sid())) and bool(_own_profile())
    except Exception:  # pylint: disable=broad-except
        return False


def _dacl_text(descriptor: Optional[int]) -> str:
    api, text = _api(), ctypes.c_void_p()
    if not descriptor or not api.advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, 1, _DACL_INFO, ctypes.byref(text), None):
        return ""
    try:
        return ctypes.wstring_at(text.value)
    finally:
        api.kernel32.LocalFree(text)


def _same_dacl(descriptor: int, temp: int) -> bool:
    """True when the new file already inherited the original's permissions, so setting them would only mark them set."""
    api, own = _api(), ctypes.c_void_p()
    if api.advapi32.GetSecurityInfo(temp, _SE_FILE_OBJECT, _DACL_INFO, None, None, None, None, ctypes.byref(own)):
        return False
    try:
        original = _dacl_text(descriptor)
        return bool(original) and original == _dacl_text(own.value)
    finally:
        api.kernel32.LocalFree(own)


def _kept_as_user(descriptor: int, temp: int) -> int:
    """What a user run sets on the new file: no label the original lacks, no DACL the new file already has."""
    api, control, revision = _api(), wintypes.WORD(), wintypes.DWORD()
    present, sacl, defaulted = wintypes.BOOL(), ctypes.c_void_p(), wintypes.BOOL()
    if not api.advapi32.GetSecurityDescriptorControl(descriptor, ctypes.byref(control), ctypes.byref(revision)) \
            or not api.advapi32.GetSecurityDescriptorSacl(descriptor, ctypes.byref(present), ctypes.byref(sacl),
                                                          ctypes.byref(defaulted)):
        raise _Failed("refused")
    kept = _SECURITY_TO_KEEP_AS_USER
    # Setting an absent label leaves the new file a protected, empty audit list.
    if not present or not sacl.value or not ctypes.c_uint16.from_address(sacl.value + 4).value:
        kept &= ~_LABEL_INFO
    # As a user, setting an inherited-only DACL makes its entries explicit and the DACL protected.
    if _same_dacl(descriptor, temp):
        kept &= ~_DACL_INFO
    # Without the request bits the kernel drops the flags that let the folder's entries keep flowing in.
    auto = 0
    if kept & _DACL_INFO and control.value & _DACL_AUTO_INHERITED:
        auto |= _DACL_AUTO_INHERIT_REQ | _DACL_AUTO_INHERITED
    if kept & _LABEL_INFO and control.value & _SACL_AUTO_INHERITED:
        auto |= _SACL_AUTO_INHERIT_REQ | _SACL_AUTO_INHERITED
    if auto and not api.advapi32.SetSecurityDescriptorControl(descriptor, auto, auto):
        raise _Failed("refused")
    return kept


def _owner_sid(handle: int) -> str:
    api, owner, descriptor = _api(), ctypes.c_void_p(), ctypes.c_void_p()
    if api.advapi32.GetSecurityInfo(handle, _SE_FILE_OBJECT, 0x1, ctypes.byref(owner), None, None, None,
                                    ctypes.byref(descriptor)):
        return ""
    try:
        return _sid_text(owner.value)
    finally:
        api.kernel32.LocalFree(descriptor)


def _keep_security(folder: int, name: str, temp: int, as_user: bool) -> None:
    """Gives the new file the original's owner, group, permissions and audit entries; refused for a privileged owner."""
    api = _api()
    kept = _SECURITY_TO_KEEP_AS_USER if as_user else _SECURITY_TO_KEEP
    # A second handle that reads security only; the held original keeps anything else from taking the name.
    source = _open(folder, name, _READ_CONTROL | _SYNCHRONIZE | (0 if as_user else _ACCESS_SYSTEM_SECURITY),
                   _SHARE_ALL, _FILE_OPEN, _FILE_OPTIONS)
    owner, descriptor = ctypes.c_void_p(), ctypes.c_void_p()
    try:
        if api.advapi32.GetSecurityInfo(source, _SE_FILE_OBJECT, kept, ctypes.byref(owner), None, None,
                                        None, ctypes.byref(descriptor)):
            raise _Failed("refused")
        owner_sid = _sid_text(owner.value)
        if owner_sid in ("",) + _PRIVILEGED_OWNERS:
            raise _Failed("refused")
        # A user run keeps a file only when it is the owner; a SYSTEM run may still fix it.
        if as_user and owner_sid != _token_user_sid():
            raise _Failed(_NEEDS_SYSTEM)
        if as_user:
            kept = _kept_as_user(descriptor.value, temp)
        # The kernel call, not SetSecurityInfo: it sets the descriptor as given, with no inheritance pass.
        if not api.advapi32.SetKernelObjectSecurity(temp, kept, descriptor):
            # A user may be barred from what SYSTEM can set, such as a label above its own.
            raise _Failed(_NEEDS_SYSTEM if as_user else "refused")
    finally:
        if descriptor.value:
            api.kernel32.LocalFree(descriptor)
        _close(source)


def _keep_attributes(original: int, temp: int) -> None:
    """Gives the new file the original's attributes and creation time; its write time is the fix's own."""
    api, basic = _api(), _BasicInfo()
    if not api.kernel32.GetFileInformationByHandleEx(original, _FILE_BASIC_INFO, ctypes.byref(basic),
                                                     ctypes.sizeof(basic)):
        raise _Failed("refused")
    kept = _BasicInfo(basic.CreationTime, 0, 0, 0, basic.FileAttributes)
    if not api.kernel32.SetFileInformationByHandle(temp, _FILE_BASIC_INFO, ctypes.byref(kept), ctypes.sizeof(kept)):
        raise _Failed("refused")


def _has_only_its_data(handle: int) -> bool:
    """True when the file has no alternate data streams, which a new file could not carry over."""
    streams = ctypes.create_string_buffer(_STREAM_LIST_BYTES)
    if not _api().kernel32.GetFileInformationByHandleEx(handle, _FILE_STREAM_INFO, streams, _STREAM_LIST_BYTES):
        return False
    # The first entry's NextEntryOffset: 0 means the unnamed data stream is the only one.
    return ctypes.c_uint32.from_buffer(streams).value == 0


def _rename(handle: int, folder: int, name: str) -> None:
    """Renames the handle's file to name inside the opened folder; fails rather than replace a file already there."""
    length = len(name.encode("utf-16-le"))

    class _RenameInformation(ctypes.Structure):
        _fields_ = [("Flags", wintypes.ULONG), ("RootDirectory", wintypes.HANDLE),
                    ("FileNameLength", wintypes.ULONG), ("FileName", ctypes.c_wchar * (length // 2 + 1))]

    rename = _RenameInformation(0, folder, length, name)
    status = _api().ntdll.NtSetInformationFile(handle, ctypes.byref(_IoStatus()), ctypes.byref(rename),
                                               ctypes.sizeof(rename), _RENAME_INFORMATION_EX)
    if status != 0:
        raise _status_failure(status)


def _delete(handle: int) -> bool:
    """Deletes the handle's file at once where Windows can, else when the last handle on it closes; True if so."""
    api = _api()
    now = wintypes.ULONG(_DELETE_NOW)
    if not api.ntdll.NtSetInformationFile(handle, ctypes.byref(_IoStatus()), ctypes.byref(now), ctypes.sizeof(now),
                                          _DISPOSITION_INFORMATION_EX):
        return True
    on_close = ctypes.c_ubyte(1)
    return not api.ntdll.NtSetInformationFile(handle, ctypes.byref(_IoStatus()), ctypes.byref(on_close), 1,
                                              _DISPOSITION_INFORMATION)


def _scratch_name(kind: str) -> str:
    """A short name for a file the fix keeps beside the original; it does not grow with the original's name."""
    return ".unbound-%s-%s.tmp" % (kind, os.urandom(8).hex())


def _put_back(folder: int, original: int, name: str) -> None:
    """Returns the original to its name; when a newer file took the name meanwhile, that file is kept instead."""
    try:
        _rename(original, folder, name)
    except _Failed as failed:
        # Only a taken name lets the original go; on any other failure it stays under its aside name.
        if failed.reason == "changed":
            _delete(original)
        raise


def _put_in_place(folder: int, original: int, temp: int, name: str) -> None:
    """Moves the held original aside, then the temp file to its name; whatever else appears at the name is kept."""
    try:
        _rename(original, folder, _scratch_name("old"))
        try:
            _rename(temp, folder, name)
        except _Failed:
            _put_back(folder, original, name)
            raise
    except BaseException:
        _delete(temp)
        raise
    if not _delete(original):
        # The old text could not leave the folder: undo, so no hidden copy of the credential stays behind.
        _rename(temp, folder, _scratch_name("fix"))
        try:
            _put_back(folder, original, name)
        except _Failed:
            _rename(temp, folder, name)
            raise
        _delete(temp)
        raise _Failed("refused")


def _replace(folder: int, original: int, name: str, data: bytes, as_user: bool) -> None:
    """Writes data to a new file in the folder, as the original's twin, and puts it in the original's place."""
    with contextlib.nullcontext() if as_user else _privileges():
        temp = _open(folder, _scratch_name("fix"), _GENERIC_WRITE | _DELETE | _WRITE_DAC | _WRITE_OWNER
                     | (_READ_CONTROL if as_user else _ACCESS_SYSTEM_SECURITY) | _SYNCHRONIZE, 0, _FILE_CREATE,
                     _FILE_OPTIONS)
        try:
            _keep_security(folder, name, temp, as_user)
        except BaseException:
            _delete(temp)
            _close(temp)
            raise
    try:
        try:
            _write_all(temp, data)
            _keep_attributes(original, temp)
        except BaseException:
            _delete(temp)
            raise
        _put_in_place(folder, original, temp, name)
    finally:
        _close(temp)


def _fix(file_path: str, memory_root: str, sha256: str, spans: List, handles: List[int], as_user: bool) -> None:
    folder_path, name = _contained(file_path, memory_root)
    folder = _open(None, "\\??\\" + folder_path, _TRAVERSE | _ADD_FILE | _READ_ATTRIBUTES | _SYNCHRONIZE,
                   _SHARE_ALL, _FILE_OPEN, _DIRECTORY_FILE | _SYNCHRONOUS_IO)
    handles.append(folder)
    # The open follows any junction or link on the way, so the folder's real place decides.
    if ntpath.normcase(_final_path(folder)) != ntpath.normcase(folder_path):
        raise _Failed("refused")
    if as_user:
        # A handle that conflicts with no other opener, so a file someone holds open is still checked for its owner.
        probe = _open(folder, name, _READ_CONTROL | _SYNCHRONIZE, _SHARE_ALL, _FILE_OPEN, _FILE_OPTIONS)
        handles.append(probe)
        # Checked before any lock or temp file; a SYSTEM run refuses the same privileged owners.
        owner_sid = _owner_sid(probe)
        if owner_sid in ("",) + _PRIVILEGED_OWNERS:
            raise _Failed("refused")
        if owner_sid != _token_user_sid():
            raise _Failed(_NEEDS_SYSTEM)
    # Shared for reading only, so nothing else can write, rename or replace the file until it is moved aside.
    original = _open(folder, name, _GENERIC_READ | _READ_CONTROL | _DELETE | _SYNCHRONIZE, _SHARE_READ,
                     _FILE_OPEN, _FILE_OPTIONS)
    handles.append(original)
    data = _read_single_file(original)
    if not _has_only_its_data(original):
        raise _Failed("refused")
    if hashlib.sha256(data).hexdigest() != sha256.lower():
        raise _Failed("changed")
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError as error:
        raise _Failed("not_utf8") from error
    if not _valid_spans(spans, len(text)):
        raise _Failed("refused")
    fixed = _replaced(text, spans).encode("utf-8")
    # Checked before the write: past the cap the scan would stop reading the file in full.
    if len(fixed) > MAX_FILE_BYTES:
        raise _Failed("too_large")
    _replace(folder, original, name, fixed, as_user)
    written = _open(folder, name, _GENERIC_READ | _SYNCHRONIZE, _SHARE_ALL, _FILE_OPEN, _FILE_OPTIONS)
    handles.append(written)
    if _read_single_file(written) != fixed:
        raise _Failed("changed")


def fix_file(file_path: str, memory_root: str, sha256: str, spans: List, as_user: bool = False) -> Dict:
    """The outcome of removing spans from the file, which must still hash to sha256."""
    handles: List[int] = []
    try:
        _fix(file_path, memory_root, sha256, spans, handles, as_user)
        return {"outcome": "fixed"}
    except _Failed as failed:
        if failed.reason == _NEEDS_SYSTEM or (as_user and getattr(failed, "access_denied", False)):
            return {"outcome": "deferred", "reason": "needs_system"}
        return {"outcome": "failed", "reason": failed.reason}
    finally:
        for handle in reversed(handles):
            _close(handle)


def available() -> bool:
    """True when this process holds the privileges that keep a fixed file's owner and audit entries."""
    try:
        with _privileges():
            return True
    except Exception:  # pylint: disable=broad-except
        return False
