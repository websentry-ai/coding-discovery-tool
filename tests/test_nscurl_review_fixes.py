"""The fixes from the nscurl review, against a real localhost server."""
import os
import platform
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import scripts.coding_discovery_tools.ai_tools_discovery as discovery
import scripts.coding_discovery_tools.nscurl_transport as nscurl
from scripts.coding_discovery_tools.s3_uploader import _curl_post_json, _curl_put_to_s3
from tests.test_nscurl_transport import STAND_IN, _Server, _ServerCase
from tests.test_queue_drain_budget import _DrivesMain


@unittest.skipIf(platform.system() == "Windows", "nscurl is macOS only")
class TestReviewFixes(_ServerCase):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.log = Path(folder.name, "log")
        stand_in = Path(folder.name, "nscurl")
        stand_in.write_text(STAND_IN % sys.executable)
        stand_in.chmod(0o755)
        for patcher in (patch.object(nscurl, "NSCURL_PATH", str(stand_in)),
                        patch.object(nscurl, "usable", return_value=True), patch.object(nscurl, "_failed", False),
                        patch.object(nscurl, "_enabled", True),
                        patch.dict(os.environ, {"STAND_IN_LOG": str(self.log), "STAND_IN_MODE": ""})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def nscurl_runs(self):
        return len(self.log.read_text().splitlines()) if self.log.exists() else 0

    def test_a_body_sent_on_stdin_never_goes_through_nscurl(self):
        self.assertEqual(_curl_post_json(self.url, "s3cret", {"a": 1}, 10, body_on_stdin=True)[:2], (True, 202))
        self.assertEqual((self.nscurl_runs(), len(self.server.seen)), (0, 1))

    def test_a_server_error_in_a_repeatable_step_is_tried_again_with_curl(self):
        self.server.replies = [(502, b"<html>Bad gateway</html>"), (200, b'{"ok": true}')]
        self.assertEqual(_curl_post_json(self.url, "key", {}, 10, retry_with_curl=True)[:2], (True, 200))
        self.assertEqual((self.nscurl_runs(), len(self.server.seen)), (1, 2))

    def test_a_firewalls_403_in_an_upload_is_tried_again_with_curl(self):
        self.server.replies = [(403, b"<html>Blocked</html>"), (200, b"")]
        self.assertEqual(_curl_put_to_s3(self.url, "{}")[:2], (True, 200))
        self.assertEqual((self.nscurl_runs(), len(self.server.seen)), (1, 2))

    def test_a_server_error_in_the_final_step_is_not_sent_twice(self):
        self.server.replies = [(502, b"<html>Bad gateway</html>")]
        self.assertEqual(_curl_post_json(self.url, "key", {}, 10)[:2], (True, 502))
        self.assertEqual((self.nscurl_runs(), len(self.server.seen)), (1, 1))

    def test_an_empty_202_is_a_complete_reply(self):
        reply = b"HTTP/1.1 202 Accepted\r\nContent-Type: application/json\r\n\r\n"
        for code, cut_off in ((b"202", False), (b"500", True)):
            with self.subTest(code=code):
                done = subprocess.CompletedProcess([], 0, reply.replace(b"202", code), b"")
                with patch.object(nscurl.subprocess, "run", return_value=done):
                    result = nscurl._send("POST", self.url, {}, "{}", 10, 10, time.monotonic(), False)
                self.assertEqual(result.returncode == 18, cut_off)

    def test_a_cut_off_json_reply_is_still_asked_for_again(self):
        reply = b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n{"ok'
        with patch.object(nscurl.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, reply, b"")):
            self.assertEqual(nscurl._send("POST", self.url, {}, "{}", 10, 10, time.monotonic(), False).returncode, 18)

    def test_only_this_accounts_regular_files_are_cleaned_up(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(tempfile, "tempdir", folder):
            old = time.time() - 2 * nscurl._LEFTOVER_SECONDS
            victim = Path(folder, "victim")
            victim.write_text("keep")
            os.utime(victim, (old, old))
            Path(folder, "ai-discovery-nscurl-own").write_text("{}")
            Path(folder, "ai-discovery-nscurl-dir").mkdir()
            Path(folder, "ai-discovery-nscurl-link").symlink_to(victim)
            for name in ("ai-discovery-nscurl-own", "ai-discovery-nscurl-dir"):
                os.utime(Path(folder, name), (old, old))
            os.utime(Path(folder, "ai-discovery-nscurl-link"), (old, old), follow_symlinks=False)
            Path(folder, "ai-discovery-nscurl-other").write_text("{}")
            os.utime(Path(folder, "ai-discovery-nscurl-other"), (old, old))
            real = os.lstat

            def lstat(path):
                info = real(path)
                if path.endswith("-other"):
                    return os.stat_result(info[:4] + (info.st_uid + 1,) + info[5:])
                return info

            with patch.object(nscurl.os, "lstat", lstat):
                nscurl._remove_leftover_bodies()
            self.assertEqual(sorted(os.listdir(folder)),
                             ["ai-discovery-nscurl-dir", "ai-discovery-nscurl-link", "ai-discovery-nscurl-other", "victim"])
            self.assertEqual(victim.read_text(), "keep")

    def test_reset_clears_what_one_scan_left_behind(self):
        nscurl._failed, nscurl._enabled = True, True
        nscurl.reset()
        self.assertEqual((nscurl._failed, nscurl._enabled), (False, False))


@unittest.skipIf(os.name == "nt", "nscurl is macOS only")
class TestASecondScanStartsClean(_DrivesMain, unittest.TestCase):
    def test_the_scan_start_ignores_what_an_earlier_scan_enabled(self):
        backend, asked = _Server(b'{"status": "heartbeat_updated"}'), []

        def usable(url):
            asked.append([body.get("scan_event") for body in backend.bodies()])
            return False

        with patch.object(nscurl, "_failed", False), patch.object(nscurl, "_enabled", True), \
                patch.object(nscurl, "usable", usable):
            self.run_main(backend=backend)
        backend.close()
        self.assertEqual(asked, [])


if __name__ == "__main__":
    unittest.main()
