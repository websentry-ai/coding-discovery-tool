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

    def setUp(self):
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
        return windows_fix.fix_file(str(path), str(self.root), sha or _sha(data), spans)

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


class WindowsGateAndFiles(unittest.TestCase):

    def test_a_system_run_that_can_keep_owners_supports_fixes(self):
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

    def test_user_scope_files_under_the_claude_folder_are_held_whatever_the_case(self):
        home = Path("C:\\Users\\Ann")
        auto = "c:\\users\\ann\\.CLAUDE\\projects\\-w\\memory"
        memories = {"folders": [
            {"path": auto, "scope": "user", "index": {"file_path": auto + "\\MEMORY.md"}, "flagged": []},
            {"path": "C:\\Users\\Ann\\notes\\memory", "scope": "user",
             "index": {"file_path": "C:\\Users\\Ann\\notes\\memory\\a.md"}, "flagged": []},
        ]}

        self.assertEqual(memory_fix.held_files("Ann", home, memories), [
            {"home_user": "Ann", "home": str(home), "file_path": auto + "\\MEMORY.md", "memory_root": auto}])


class WindowsPollAppliesTheFix(_Folder):
    """The poll asks a localhost backend over real curl and makes the fix in this process."""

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

    def test_a_ready_fix_is_made_without_a_helper_and_its_result_posted(self):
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
