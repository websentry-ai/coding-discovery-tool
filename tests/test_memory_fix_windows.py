"""Memory file Fix It on Windows: the SYSTEM scan's handle-only edit, its refusals, and the poll that drives it."""

import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

if sys.platform != "win32":
    raise unittest.SkipTest("Windows only")

from ctypes import wintypes  # noqa: E402

import scripts.coding_discovery_tools.memory_fix as memory_fix  # noqa: E402
import scripts.coding_discovery_tools.memory_fix_windows as windows_fix  # noqa: E402
from scripts.coding_discovery_tools.memory_fix_helper import MARKER, MAX_FILE_BYTES  # noqa: E402

SECRET = "ghp_" + "a1B2c3D4" * 4 + "e5F6"
USERS_SID = "S-1-5-32-545"
_KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
_KERNEL32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                  wintypes.DWORD, wintypes.HANDLE]
_KERNEL32.CreateFileW.restype = wintypes.HANDLE
_KERNEL32.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                               ctypes.c_void_p]
_KERNEL32.CloseHandle.argtypes = [wintypes.HANDLE]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _span(text: str, part: str) -> list:
    start = text.index(part)
    return [start, start + len(part)]


def _security(path: Path) -> tuple:
    """(owner and group, permission entries) in SDDL, read by name; the descriptor's control flags are left out."""
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    descriptor, text = ctypes.c_void_p(), wintypes.LPWSTR()
    error = advapi32.GetNamedSecurityInfoW(str(path), 1, 0x1 | 0x2 | 0x4, None, None, None, None,
                                           ctypes.byref(descriptor))
    if error or not advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, 1, 0x1 | 0x2 | 0x4, ctypes.byref(text), None):
        raise ctypes.WinError(error or ctypes.get_last_error())
    owner, permissions = text.value.split("D:", 1)
    return owner, re.findall(r"\([^)]*\)", permissions)


def _sddl(path: Path, information: int = 0x1 | 0x2 | 0x4) -> str:
    """The file's security in SDDL, with the control flags, read by name."""
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    descriptor, text = ctypes.c_void_p(), wintypes.LPWSTR()
    error = advapi32.GetNamedSecurityInfoW(str(path), 1, information, None, None, None, None,
                                           ctypes.byref(descriptor))
    if error or not advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, 1, information, ctypes.byref(text), None):
        raise ctypes.WinError(error or ctypes.get_last_error())
    return text.value


def _owner(path: Path) -> str:
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    owner, descriptor = ctypes.c_void_p(), ctypes.c_void_p()
    error = advapi32.GetNamedSecurityInfoW(str(path), 1, 0x1, ctypes.byref(owner), None, None, None,
                                           ctypes.byref(descriptor))
    if error:
        raise ctypes.WinError(error)
    return windows_fix._sid_text(owner.value)


def _own(path: Path) -> None:
    """Makes this process's account the file's owner, as a user run's own file is."""
    subprocess.run(["icacls", str(path), "/setowner", "*" + windows_fix._token_user_sid()], capture_output=True,
                   check=True)
    assert _owner(path) == windows_fix._token_user_sid(), _owner(path)


def _usable_by_this_user(folder: Path) -> None:
    """A user run's folder: SYSTEM is never one, and mkdtemp's owner-rights-only DACL would lock the user out."""
    if windows_fix._token_user_sid() in windows_fix._PRIVILEGED_OWNERS:
        raise unittest.SkipTest("a user run never runs as SYSTEM")
    subprocess.run(["icacls", str(folder), "/reset", "/T"], capture_output=True, check=True)


def _set_group(path: Path, sid_text: str) -> None:
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    sid = ctypes.c_void_p()
    if not advapi32.ConvertStringSidToSidW(sid_text, ctypes.byref(sid)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        error = advapi32.SetNamedSecurityInfoW(str(path), 1, 0x2, None, sid, None, None)
        if error:
            raise ctypes.WinError(error)
    finally:
        ctypes.windll.kernel32.LocalFree(sid)


def _audit_entries(path: Path, sddl: str = None) -> list:
    """The file's audit entries (SACL) in SDDL, without its control flags; sets them from sddl first when given."""
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    with windows_fix._privileges():
        if sddl is not None:
            descriptor, sacl = ctypes.c_void_p(), ctypes.c_void_p()
            present, defaulted = wintypes.BOOL(), wintypes.BOOL()
            advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(descriptor), None)
            advapi32.GetSecurityDescriptorSacl(descriptor, ctypes.byref(present), ctypes.byref(sacl),
                                               ctypes.byref(defaulted))
            error = advapi32.SetNamedSecurityInfoW(str(path), 1, 0x8, None, None, None, sacl)
            if error:
                raise ctypes.WinError(error)
        descriptor, text = ctypes.c_void_p(), wintypes.LPWSTR()
        error = advapi32.GetNamedSecurityInfoW(str(path), 1, 0x8, None, None, None, None, ctypes.byref(descriptor))
        if error or not advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                descriptor, 1, 0x8, ctypes.byref(text), None):
            raise ctypes.WinError(error or ctypes.get_last_error())
    return re.findall(r"\([^)]*\)", text.value)


def _hold(path: Path, access: int, share: int):
    """An open handle on path from another opener, closed when the test ends."""
    handle = _KERNEL32.CreateFileW(str(path), access, share, None, 3, 0x80, None)
    if handle in (None, wintypes.HANDLE(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


class _Folder(unittest.TestCase):
    """A memory folder on a local drive, under a real path with no link in it."""
    as_user, needs_privileges = False, True

    def setUp(self):
        if self.needs_privileges and not windows_fix.available():
            # CI runs elevated, so a skip there would hide every SYSTEM-path test.
            if os.environ.get("CI"):
                self.fail("the SYSTEM path needs SeRestorePrivilege and SeSecurityPrivilege")
            self.skipTest("the SYSTEM path needs SeRestorePrivilege and SeSecurityPrivilege")
        self.base = Path(os.path.realpath(tempfile.mkdtemp(prefix="memory-fix-")))
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.root = self.base / "memory"
        self.root.mkdir()

    def write(self, name: str, data: bytes) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def fix(self, path: Path, data: bytes, spans: list, sha: str = None) -> dict:
        return windows_fix.fix_file(str(path), str(self.root), sha or _sha(data), spans, as_user=self.as_user)

    def assert_only(self, *names: str):
        self.assertEqual(sorted(os.listdir(self.root)), sorted(names))

    def hold(self, path: Path, access: int, share: int) -> int:
        handle = _hold(path, access, share)
        self.addCleanup(_KERNEL32.CloseHandle, handle)
        return handle


class WindowsFixEditsTheFile(_Folder):

    def test_only_the_value_changes_and_crlf_emoji_and_bom_are_kept_byte_for_byte(self):
        text = "\ufeff# note \U0001F511 caf\u00e9\r\nkey: " + SECRET + "\r\n"
        path = self.write("MEMORY.md", text.encode("utf-8"))

        self.assertEqual(self.fix(path, text.encode("utf-8"), [_span(text, SECRET)]), {"outcome": "fixed"})

        self.assertEqual(path.read_bytes(), text.replace(SECRET, MARKER).encode("utf-8"))
        self.assert_only("MEMORY.md")

    def test_a_name_at_the_length_limit_is_fixed(self):
        text = "t " + SECRET
        path = self.root / ("n" * 252 + ".md")
        Path("\\\\?\\" + str(path)).write_bytes(text.encode())

        self.assertEqual(self.fix(path, text.encode(), [_span(text, SECRET)]), {"outcome": "fixed"})

        self.assertEqual(Path("\\\\?\\" + str(path)).read_text(), "t " + MARKER)
        self.assert_only(path.name)

    def test_a_name_outside_the_basic_plane_is_fixed_in_place(self):
        text = "t " + SECRET
        path = self.write("keys-\U0001F511.md", text.encode())

        self.assertEqual(self.fix(path, text.encode(), [_span(text, SECRET)]), {"outcome": "fixed"})

        self.assertEqual(path.read_text(encoding="utf-8"), "t " + MARKER)
        self.assert_only("keys-\U0001F511.md")

    def test_the_owner_group_and_permissions_are_kept_even_when_set_by_hand(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        subprocess.run(["icacls", str(path), "/setowner", "*" + USERS_SID], capture_output=True, check=True)
        subprocess.run(["icacls", str(path), "/grant", "*" + USERS_SID + ":(R)"], capture_output=True, check=True)
        _set_group(path, USERS_SID)
        before = _security(path)

        self.assertEqual(self.fix(path, text.encode(), [_span(text, SECRET)]), {"outcome": "fixed"})

        self.assertEqual(_security(path), before)
        self.assertEqual(before[0], "O:BUG:BU")
        self.assertIn("(A;;FR;;;BU)", before[1])

    def test_the_system_path_sets_the_permissions_without_comparing_them(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())

        with patch.object(windows_fix, "_same_dacl", side_effect=AssertionError("a user-run step")):
            self.assertEqual(self.fix(path, text.encode(), [_span(text, SECRET)]), {"outcome": "fixed"})

    def test_audit_entries_are_kept(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        before = _audit_entries(path, "S:(AU;SAFA;FA;;;WD)")

        self.assertEqual(self.fix(path, text.encode(), [_span(text, SECRET)]), {"outcome": "fixed"})

        self.assertEqual(_audit_entries(path), before)
        self.assertEqual(before, ["(AU;SAFA;FA;;;WD)"])

    def test_attributes_and_creation_time_are_kept(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x2 | 0x20)  # hidden, archive
        created = os.stat(path).st_ctime_ns

        self.assertEqual(self.fix(path, text.encode(), [_span(text, SECRET)]), {"outcome": "fixed"})

        self.assertEqual(ctypes.windll.kernel32.GetFileAttributesW(str(path)) & 0x2, 0x2)
        self.assertEqual(os.stat(path).st_ctime_ns, created)

    def test_a_reader_that_shares_delete_does_not_block_the_fix_and_keeps_reading_the_old_text(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        reader = self.hold(path, 0x80000000, 0x7)

        self.assertEqual(self.fix(path, text.encode(), [_span(text, SECRET)]), {"outcome": "fixed"})

        buffer, read = ctypes.create_string_buffer(64), wintypes.DWORD()
        _KERNEL32.ReadFile(reader, buffer, 64, ctypes.byref(read), None)
        self.assertEqual((buffer.raw[:read.value], path.read_text()), (text.encode(), "t " + MARKER))

    def test_a_path_past_260_characters_is_fixed(self):
        self.root = self.base / ("p" * 250) / "memory"
        os.makedirs("\\\\?\\" + str(self.root))
        path = self.root / "MEMORY.md"
        text = "t " + SECRET
        with open("\\\\?\\" + str(path), "wb") as f:
            f.write(text.encode())
        self.assertGreater(len(str(path)), 260)

        self.assertEqual(self.fix(path, text.encode(), [_span(text, SECRET)]), {"outcome": "fixed"})

        with open("\\\\?\\" + str(path), "rb") as f:
            self.assertEqual(f.read(), ("t " + MARKER).encode())


class WindowsFixRefusesAndLeavesTheFileAlone(_Folder):

    def assert_failed(self, answer: dict, reason: str):
        self.assertEqual(answer, {"outcome": "failed", "reason": reason})

    def test_a_file_held_open_without_delete_sharing_is_in_use(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        self.hold(path, 0x80000000, 0x1 | 0x2)

        self.assert_failed(self.fix(path, text.encode(), [_span(text, SECRET)]), "in_use")

        self.assertEqual(path.read_bytes(), text.encode())
        self.assert_only("m.md")

    def test_a_file_open_for_writing_elsewhere_is_in_use(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        self.hold(path, 0x40000000, 0x7)

        self.assert_failed(self.fix(path, text.encode(), [_span(text, SECRET)]), "in_use")

        self.assertEqual(path.read_bytes(), text.encode())

    def test_a_junction_on_the_way_is_refused_and_its_target_is_untouched(self):
        outside = self.base / "outside"
        outside.mkdir()
        target = outside / "m.md"
        text = "t " + SECRET
        target.write_bytes(text.encode())
        subprocess.run(["cmd", "/c", "mklink", "/J", str(self.root / "sub"), str(outside)], capture_output=True,
                       check=True)

        answer = windows_fix.fix_file(str(self.root / "sub" / "m.md"), str(self.root), _sha(text.encode()),
                                      [_span(text, SECRET)])

        self.assert_failed(answer, "refused")
        self.assertEqual(sorted(os.listdir(outside)), ["m.md"])
        self.assertEqual(target.read_bytes(), text.encode())

    def test_a_file_with_an_alternate_data_stream_is_refused_and_keeps_it(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        with open(str(path) + ":Zone.Identifier", "w") as stream:
            stream.write("[ZoneTransfer]\nZoneId=3\n")

        self.assert_failed(self.fix(path, text.encode(), [_span(text, SECRET)]), "refused")

        self.assertEqual(path.read_bytes(), text.encode())
        with open(str(path) + ":Zone.Identifier") as stream:
            self.assertIn("ZoneId=3", stream.read())

    def test_nothing_else_can_rename_replace_or_write_the_file_while_it_is_fixed(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        newer = self.write("newer.md", b"newer")
        write_all, blocked = windows_fix._write_all, []

        def try_to_change_it(handle, data):
            for change in (lambda: os.rename(path, self.root / "moved.md"), lambda: os.replace(newer, path),
                           lambda: path.open("ab").close()):
                try:
                    change()
                except PermissionError:
                    blocked.append(True)
            write_all(handle, data)

        with patch.object(windows_fix, "_write_all", side_effect=try_to_change_it):
            self.assertEqual(self.fix(path, text.encode(), [_span(text, SECRET)]), {"outcome": "fixed"})

        self.assertEqual(blocked, [True, True, True])
        self.assertEqual(path.read_text(), "t " + MARKER)
        self.assert_only("m.md", "newer.md")

    def test_a_file_that_appears_at_the_name_while_it_is_free_is_kept_and_the_fix_is_changed(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        rename, calls = windows_fix._rename, []

        def save_a_newer_file_first(handle, folder, name):
            calls.append(name)
            if len(calls) == 2:
                path.write_bytes(b"newer")
            rename(handle, folder, name)

        with patch.object(windows_fix, "_rename", side_effect=save_a_newer_file_first):
            self.assert_failed(self.fix(path, text.encode(), [_span(text, SECRET)]), "changed")

        self.assertEqual(path.read_bytes(), b"newer")
        self.assert_only("m.md")

    def test_a_failed_move_into_place_puts_the_original_back(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        rename, calls = windows_fix._rename, []

        def refuse_the_second_rename(handle, folder, name):
            calls.append(name)
            if len(calls) == 2:
                raise windows_fix._Failed("refused")
            rename(handle, folder, name)

        with patch.object(windows_fix, "_rename", side_effect=refuse_the_second_rename):
            self.assert_failed(self.fix(path, text.encode(), [_span(text, SECRET)]), "refused")

        self.assertEqual(path.read_bytes(), text.encode())
        self.assert_only("m.md")

    def test_a_failed_put_back_keeps_the_original_under_its_aside_name(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        rename, calls = windows_fix._rename, []

        def refuse_after_the_move_aside(handle, folder, name):
            calls.append(name)
            if len(calls) > 1:
                raise windows_fix._Failed("refused")
            rename(handle, folder, name)

        with patch.object(windows_fix, "_rename", side_effect=refuse_after_the_move_aside):
            self.assert_failed(self.fix(path, text.encode(), [_span(text, SECRET)]), "refused")

        aside = os.listdir(self.root)
        self.assertEqual(len(aside), 1)
        self.assertTrue(aside[0].startswith(".unbound-old-"), aside)
        self.assertEqual((self.root / aside[0]).read_bytes(), text.encode())

    def test_old_text_that_cannot_be_deleted_is_put_back_and_no_copy_is_left(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        delete, calls = windows_fix._delete, []

        def fail_the_first_delete(handle):
            calls.append(handle)
            return len(calls) > 1 and delete(handle)

        with patch.object(windows_fix, "_delete", side_effect=fail_the_first_delete):
            self.assert_failed(self.fix(path, text.encode(), [_span(text, SECRET)]), "refused")

        self.assertEqual(path.read_bytes(), text.encode())
        self.assert_only("m.md")

    def test_a_read_only_file_is_refused(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x1)
        self.addCleanup(ctypes.windll.kernel32.SetFileAttributesW, str(path), 0x80)

        self.assert_failed(self.fix(path, text.encode(), [_span(text, SECRET)]), "refused")

        self.assertEqual(path.read_bytes(), text.encode())
        self.assert_only("m.md")

    def test_a_file_owned_by_system_is_refused(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        subprocess.run(["icacls", str(path), "/setowner", "*S-1-5-18"], capture_output=True, check=True)

        self.assert_failed(self.fix(path, text.encode(), [_span(text, SECRET)]), "refused")

        self.assertEqual(path.read_bytes(), text.encode())

    def test_a_hard_link_is_refused(self):
        text = "t " + SECRET
        other = self.base / "other.md"
        other.write_bytes(text.encode())
        path = self.root / "m.md"
        os.link(other, path)

        self.assert_failed(self.fix(path, text.encode(), [_span(text, SECRET)]), "refused")

        self.assertEqual(other.read_bytes(), text.encode())

    def test_a_wrong_hash_is_changed(self):
        text = b"t " + SECRET.encode()
        path = self.write("m.md", text)

        self.assert_failed(self.fix(path, text, [[2, len(text)]], sha="0" * 64), "changed")

        self.assertEqual(path.read_bytes(), text)

    def test_a_missing_file_or_folder_is_missing(self):
        self.assert_failed(self.fix(self.root / "gone.md", b"x", [[0, 1]]), "missing")
        self.assert_failed(self.fix(self.root / "gone" / "m.md", b"x", [[0, 1]]), "missing")

    def test_too_large_not_utf8_and_bad_spans(self):
        big = b"a" * (MAX_FILE_BYTES + 1)
        self.assert_failed(self.fix(self.write("big.md", big), big, [[0, 1]]), "too_large")
        grows = b"x" * (MAX_FILE_BYTES - 10)
        self.assert_failed(self.fix(self.write("grows.md", grows), grows, [[0, 1]]), "too_large")
        broken = b"\xff\xfe broken"
        self.assert_failed(self.fix(self.write("bad.md", broken), broken, [[0, 1]]), "not_utf8")
        text = b"t " + SECRET.encode()
        path = self.write("m.md", text)
        for spans in ([], [[5, 2]], [[0, len(text) + 1]], [[0, 4], [2, 6]], [["0", 4]]):
            self.assert_failed(self.fix(path, text, spans), "refused")
        self.assertEqual(path.read_bytes(), text)

    def test_paths_outside_the_root_or_off_a_local_drive_are_refused(self):
        text = b"t " + SECRET.encode()
        path = self.write("m.md", text)
        for file_path, root in ((str(path), str(self.base / "elsewhere")),
                                (str(self.root / ".." / "m.md"), str(self.root)),
                                ("\\\\server\\share\\memory\\m.md", "\\\\server\\share\\memory"),
                                ("\\\\?\\" + str(path), "\\\\?\\" + str(self.root)),
                                ("memory\\m.md", "memory")):
            self.assert_failed(windows_fix.fix_file(file_path, root, _sha(text), [[0, 1]]), "refused")


class WindowsUserRunFix(_Folder):
    """A user run's fix: no privileges, no audit entries, and only a file the run's own account owns."""
    as_user, needs_privileges = True, False

    def setUp(self):
        super().setUp()
        _usable_by_this_user(self.base)

    def write(self, name: str, data: bytes) -> Path:
        path = super().write(name, data)
        _own(path)
        return path

    def assert_fixed_and_unchanged(self, path: Path, text: str, information: int = 0x1 | 0x2 | 0x4):
        before = _sddl(path, information)

        self.assertEqual(self.fix(path, text.encode(), [_span(text, SECRET)]), {"outcome": "fixed"})

        self.assertEqual(path.read_text(), text.replace(SECRET, MARKER))
        self.assertEqual(_sddl(path, information), before)
        self.assert_only(path.name)

    def test_an_inherited_dacl_is_kept_inherited(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        self.assertIn("ID;", _sddl(path))

        self.assert_fixed_and_unchanged(path, text)

    def test_a_protected_dacl_is_kept(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        subprocess.run(["icacls", str(path), "/inheritance:d"], capture_output=True, check=True)
        self.assertIn("D:P", _sddl(path))

        self.assert_fixed_and_unchanged(path, text)

    def test_a_group_set_to_another_sid_is_kept(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        _set_group(path, USERS_SID)
        self.assertIn("G:BU", _sddl(path))

        self.assert_fixed_and_unchanged(path, text)

    def test_a_low_integrity_label_is_kept(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        subprocess.run(["icacls", str(path), "/setintegritylevel", "low"], capture_output=True, check=True)
        self.assertIn("(ML;;NW;;;LW)", _sddl(path, 0x10))

        self.assert_fixed_and_unchanged(path, text, 0x1 | 0x2 | 0x4 | 0x10)

    def test_a_file_another_account_owns_is_left_for_a_system_run(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())

        with patch.object(windows_fix, "_token_user_sid", return_value="S-1-5-21-1-2-3-1001"), \
                patch.object(windows_fix, "_replace", side_effect=AssertionError("no temp file for another owner")):
            answer = self.fix(path, text.encode(), [_span(text, SECRET)])

        self.assertEqual(answer, {"outcome": "deferred", "reason": "needs_system"})
        self.assertEqual(path.read_bytes(), text.encode())
        self.assert_only("m.md")

    def test_security_a_user_run_may_not_set_is_left_for_a_system_run(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())

        with patch.object(windows_fix._api().advapi32, "SetKernelObjectSecurity", return_value=0):
            answer = self.fix(path, text.encode(), [_span(text, SECRET)])

        self.assertEqual(answer, {"outcome": "deferred", "reason": "needs_system"})
        self.assertEqual(path.read_bytes(), text.encode())
        self.assert_only("m.md")

    def test_a_file_a_user_run_may_not_open_is_left_for_a_system_run(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        real_open = windows_fix._open

        def denied_for_the_file(folder, name, *args, **kwargs):
            if name == "m.md":
                raise windows_fix._status_failure(0xC0000022)
            return real_open(folder, name, *args, **kwargs)

        with patch.object(windows_fix, "_open", side_effect=denied_for_the_file):
            as_user = self.fix(path, text.encode(), [_span(text, SECRET)])
            self.as_user = False
            as_system = self.fix(path, text.encode(), [_span(text, SECRET)])

        self.assertEqual(as_user, {"outcome": "deferred", "reason": "needs_system"})
        self.assertEqual(as_system, {"outcome": "failed", "reason": "refused"})
        self.assertEqual(path.read_bytes(), text.encode())

    def test_a_file_another_account_owns_is_left_for_a_system_run_even_while_held_open(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        self.hold(path, 0x80000000, 0)

        with patch.object(windows_fix, "_token_user_sid", return_value="S-1-5-21-1-2-3-1001"):
            answer = self.fix(path, text.encode(), [_span(text, SECRET)])

        self.assertEqual(answer, {"outcome": "deferred", "reason": "needs_system"})

    def test_a_file_a_service_account_owns_is_refused_without_a_temp_file(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())

        with patch.object(windows_fix, "_owner_sid", return_value="S-1-5-18"), \
                patch.object(windows_fix, "_replace", side_effect=AssertionError("no temp file for SYSTEM's file")):
            answer = self.fix(path, text.encode(), [_span(text, SECRET)])

        self.assertEqual(answer, {"outcome": "failed", "reason": "refused"})
        self.assertEqual(path.read_bytes(), text.encode())

    def test_the_fix_needs_no_privilege(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())

        with patch.object(windows_fix, "_privileges", side_effect=AssertionError("a user run has no privileges")):
            self.assertEqual(self.fix(path, text.encode(), [_span(text, SECRET)]), {"outcome": "fixed"})

    def test_no_handle_asks_for_audit_entries(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        open_handle, access_masks = windows_fix._open, []

        def record(root, name, access, *rest):
            access_masks.append(access)
            return open_handle(root, name, access, *rest)

        with patch.object(windows_fix, "_open", side_effect=record):
            self.assertEqual(self.fix(path, text.encode(), [_span(text, SECRET)]), {"outcome": "fixed"})

        self.assertGreaterEqual(len(access_masks), 4)
        self.assertEqual([mask for mask in access_masks if mask & windows_fix._ACCESS_SYSTEM_SECURITY], [])


class WindowsGateAndFiles(unittest.TestCase):

    @patch.object(memory_fix, "_user_run", return_value=False)
    def test_a_system_run_that_can_keep_owners_supports_fixes(self, _run_mode):
        with patch("scripts.coding_discovery_tools.windows_extraction_helpers._running_as_local_system",
                   return_value=True), patch.object(windows_fix, "available", return_value=True):
            self.assertTrue(memory_fix.supports_fixes([]))
        with patch("scripts.coding_discovery_tools.windows_extraction_helpers._running_as_local_system",
                   return_value=False):
            self.assertFalse(memory_fix.supports_fixes([]))
        with patch("scripts.coding_discovery_tools.windows_extraction_helpers._running_as_local_system",
                   return_value=True), patch.object(windows_fix, "available", return_value=False):
            self.assertFalse(memory_fix.supports_fixes([]))

    def test_a_file_with_no_home_user_gets_no_answer(self):
        self.assertIsNone(memory_fix._outcome({"home_user": ""}, [[0, 1]], False))

    @patch.object(memory_fix, "_user_run", return_value=False)
    def test_user_scope_files_under_the_claude_folder_are_held_whatever_the_case(self, _run_mode):
        home = Path("C:\\Users\\Ann")
        auto = "c:\\users\\ann\\.CLAUDE\\projects\\-w\\memory"
        memories = {"folders": [
            {"path": auto, "scope": "user", "index": {"file_path": auto + "\\MEMORY.md"}, "flagged": []},
            {"path": "C:\\Users\\Ann\\notes\\memory", "scope": "user",
             "index": {"file_path": "C:\\Users\\Ann\\notes\\memory\\a.md"}, "flagged": []},
        ]}

        self.assertEqual(memory_fix.held_files("Ann", home, memories), [
            {"home_user": "Ann", "home": str(home), "file_path": auto + "\\MEMORY.md", "memory_root": auto}])

    def test_only_a_user_account_with_its_own_profile_is_a_user_run(self):
        self.addCleanup(windows_fix.is_user_run.cache_clear)
        for sid, profile, expected in (("S-1-5-21-1-2-3-1001", "c:\\users\\ann", True),
                                       ("S-1-5-21-1-2-3-1001", "", False), ("S-1-5-18", "c:\\windows", False),
                                       ("S-1-5-19", "c:\\users\\ls", False), ("S-1-5-20", "c:\\users\\ns", False),
                                       ("S-1-5-80-1-2-3-4-5", "c:\\users\\svc", False),
                                       ("S-1-5-82-1-2-3-4-5", "c:\\users\\pool", False),
                                       ("S-1-12-1-1-2-3-4", "c:\\users\\entra", False), ("", "c:\\users\\ann", False)):
            windows_fix.is_user_run.cache_clear()
            with patch.object(windows_fix, "_token_user_sid", return_value=sid), \
                    patch.object(windows_fix, "_own_profile", return_value=profile):
                self.assertEqual(windows_fix.is_user_run(), expected, sid)

    def test_a_service_account_does_not_support_fixes(self):
        self.addCleanup(windows_fix.is_user_run.cache_clear)
        for sid in ("S-1-5-19", "S-1-5-20", "S-1-5-80-1-2-3-4-5", "S-1-12-1-1-2-3-4"):
            windows_fix.is_user_run.cache_clear()
            with patch("scripts.coding_discovery_tools.windows_extraction_helpers._running_as_local_system",
                       return_value=False), patch.object(windows_fix, "_token_user_sid", return_value=sid), \
                    patch.object(windows_fix, "_own_profile", return_value="c:\\users\\svc"), \
                    patch.object(memory_fix, "windows_home_for_user", side_effect=lambda user: Path("C:\\Users", user)):
                self.assertFalse(memory_fix.supports_fixes(["svc"]), sid)

    def test_a_user_run_supports_fixes_only_when_its_profile_is_a_scanned_home(self):
        with patch.object(memory_fix, "_user_run", return_value=True), \
                patch.object(windows_fix, "_own_profile", return_value="c:\\users\\ann"), \
                patch.object(memory_fix, "windows_home_for_user", side_effect=lambda user: Path("C:\\Users", user)):
            self.assertFalse(memory_fix.supports_fixes(["Bob"]))
            self.assertFalse(memory_fix.supports_fixes([]))
            self.assertTrue(memory_fix.supports_fixes(["Bob", "Ann"]))

    def test_the_own_home_matches_whatever_the_case_or_trailing_slash(self):
        with patch.object(windows_fix, "_own_profile", return_value="c:\\users\\ann"):
            for home in ("C:\\Users\\Ann", "C:\\Users\\Ann\\", "c:/users/ANN"):
                self.assertTrue(windows_fix.is_own_profile(home), home)
            for home in ("C:\\Users\\Ann2", "\\\\?\\C:\\Users\\Ann", "D:\\Users\\Ann", "", None):
                self.assertFalse(windows_fix.is_own_profile(home), home)
        with patch.object(windows_fix, "_own_profile", return_value=""):
            self.assertFalse(windows_fix.is_own_profile("C:\\Users\\Ann"))

    def test_a_temporary_linked_or_non_local_profile_is_no_profile(self):
        base = Path(os.path.realpath(tempfile.mkdtemp(prefix="memory-fix-")))
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        self.addCleanup(windows_fix._own_profile.cache_clear)
        (base / "ann").mkdir()
        (base / "TEMP.CORP.000").mkdir()
        subprocess.run(["cmd", "/c", "mklink", "/J", str(base / "linked"), str(base / "ann")], capture_output=True,
                       check=True)
        for profile, expected in ((str(base / "ann") + "\\", windows_fix._compared(str(base / "ann"))),
                                  (str(base / "linked"), ""), (str(base / "TEMP.CORP.000"), ""),
                                  ("\\\\?\\" + str(base / "ann"), ""), ("\\\\server\\share\\ann", ""),
                                  (str(base / "gone"), ""), ("", "")):
            windows_fix._own_profile.cache_clear()
            with patch.object(windows_fix, "_profile_directory", return_value=profile):
                self.assertEqual(windows_fix._own_profile(), expected, profile)

    def test_this_account_has_its_own_profile(self):
        self.addCleanup(windows_fix._own_profile.cache_clear)
        windows_fix._own_profile.cache_clear()
        self.assertEqual(windows_fix._own_profile(), windows_fix._compared(os.path.realpath(os.environ["USERPROFILE"])))


class WindowsPollAppliesTheFix(_Folder):
    """The poll asks a localhost backend over real curl and makes the fix in this process."""
    needs_privileges = False

    def setUp(self):
        super().setUp()
        self.posts = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                outer.posts.append((self.path, body))
                reply = outer.reply(body) if self.path == memory_fix.FIXES_PATH else {"recorded": 1}
                data = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    @patch.object(memory_fix, "_user_run", return_value=False)
    def test_a_ready_fix_is_made_without_a_helper_and_its_result_posted(self, _run_mode):
        if not windows_fix.available():
            if os.environ.get("CI"):
                self.fail("the SYSTEM path needs SeRestorePrivilege and SeSecurityPrivilege")
            self.skipTest("the SYSTEM path needs SeRestorePrivilege and SeSecurityPrivilege")
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        held = {"home_user": "ann", "home": str(self.base), "file_path": str(path), "memory_root": str(self.root)}
        self.reply = lambda body: {"fixes": [{"id": 7, "home_user": "ann", "file_path": str(path), "status": "ready",
                                              "token": "T", "spans": [{"start": 2, "end": len(text)}]}]}
        url = f"http://127.0.0.1:{self.server.server_address[1]}"

        with patch.object(memory_fix, "run_helper", side_effect=AssertionError("no helper on Windows")):
            counts = memory_fix.apply_pending_fixes(url, "key", "dev-1", [held])

        self.assertEqual(counts, {"rounds": 1, "fixed": 1})
        self.assertEqual(path.read_text(), "t " + MARKER)
        self.assertEqual([body for route, body in self.posts if route == memory_fix.RESULTS_PATH], [
            {"device_discovery_id": "dev-1", "results": [{"id": 7, "outcome": "fixed", "token": "T"}]}])

    def test_a_user_run_fixes_its_own_file_and_logs_its_mode(self):
        _usable_by_this_user(self.base)
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        _own(path)
        held = {"home_user": "ann", "home": str(self.base), "file_path": str(path), "memory_root": str(self.root)}
        self.reply = lambda body: {"fixes": [{"id": 7, "home_user": "ann", "file_path": str(path), "status": "ready",
                                              "token": "T", "spans": [{"start": 2, "end": len(text)}]}]}
        url = f"http://127.0.0.1:{self.server.server_address[1]}"

        with patch.object(memory_fix, "_user_run", return_value=True), \
                patch.object(windows_fix, "_own_profile", return_value=windows_fix._compared(str(self.base))), \
                patch.object(windows_fix, "_privileges", side_effect=AssertionError("a user run has no privileges")), \
                self.assertLogs(memory_fix.logger, "INFO") as logs:
            counts = memory_fix.apply_pending_fixes(url, "key", "dev-1", [held])

        self.assertEqual(counts, {"rounds": 1, "fixed": 1})
        self.assertEqual(path.read_text(), "t " + MARKER)
        self.assertEqual([body for route, body in self.posts if route == memory_fix.RESULTS_PATH], [
            {"device_discovery_id": "dev-1", "results": [{"id": 7, "outcome": "fixed", "token": "T"}]}])
        self.assertIn("Memory file fixes: mode=user, fixed=1, rounds=1", "\n".join(logs.output))

    def test_a_user_run_leaves_a_file_it_does_not_own_to_the_system_scan(self):
        _usable_by_this_user(self.base)
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        held = {"home_user": "ann", "home": str(self.base), "file_path": str(path), "memory_root": str(self.root)}
        self.reply = lambda body: {"fixes": [{"id": 7, "home_user": "ann", "file_path": str(path), "status": "ready",
                                              "token": "T", "spans": [{"start": 2, "end": len(text)}]}]}
        url = f"http://127.0.0.1:{self.server.server_address[1]}"

        with patch.object(memory_fix, "_user_run", return_value=True), \
                patch.object(windows_fix, "_own_profile", return_value=windows_fix._compared(str(self.base))), \
                patch.object(windows_fix, "_token_user_sid", return_value="S-1-5-21-1-2-3-1001"):
            counts = memory_fix.apply_pending_fixes(url, "key", "dev-1", [held])

        self.assertEqual(counts, {"rounds": 1, "deferred_needs_system": 1})
        self.assertEqual(path.read_text(), text)
        self.assertEqual([body for route, body in self.posts if route == memory_fix.RESULTS_PATH], [
            {"device_discovery_id": "dev-1",
             "results": [{"id": 7, "outcome": "deferred", "reason": "needs_system", "token": "T"}]}])

    def test_a_user_run_never_holds_or_fixes_another_users_file(self):
        text = "t " + SECRET
        path = self.write("m.md", text.encode())
        held = {"home_user": "bob", "home": str(self.base), "file_path": str(path), "memory_root": str(self.root)}
        memories = {"folders": [{"path": str(self.root), "scope": "user", "index": {"file_path": str(path)}}]}
        self.reply = lambda body: {"fixes": [{"id": 7, "home_user": "bob", "file_path": str(path), "status": "ready",
                                              "token": "T", "spans": [{"start": 2, "end": len(text)}]}]}
        url = f"http://127.0.0.1:{self.server.server_address[1]}"

        with patch.object(memory_fix, "_user_run", return_value=True), \
                patch.object(windows_fix, "_own_profile", return_value="c:\\users\\ann"):
            self.assertEqual(memory_fix.held_files("bob", self.base, memories), [])
            counts = memory_fix.apply_pending_fixes(url, "key", "dev-1", [held])

        self.assertEqual(counts, {"rounds": 1, "no_answer": 1})
        self.assertEqual([body for route, body in self.posts if route == memory_fix.RESULTS_PATH], [])
        self.assertEqual(path.read_text(), text)
