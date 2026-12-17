import json
import ntpath
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import Mock, patch

import scripts.coding_discovery_tools.ai_tools_discovery as adm
import scripts.coding_discovery_tools.console_user as cu
import scripts.coding_discovery_tools.utils as utils_mod
from scripts.coding_discovery_tools.ai_tools_discovery import AIToolsDetector


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.requests.append(json.loads(body))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok": true}')

    def log_message(self, format, *args):
        pass


class _ServerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), _Handler)
        cls.server.requests = []
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.queue_dir = tempfile.mkdtemp(prefix="console-user-queue-")
        cls._prior_queue = os.environ.get("AI_DISCOVERY_QUEUE_FILE")
        os.environ["AI_DISCOVERY_QUEUE_FILE"] = os.path.join(cls.queue_dir, "queue.json")

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join(timeout=5)
        if cls._prior_queue is None:
            os.environ.pop("AI_DISCOVERY_QUEUE_FILE", None)
        else:
            os.environ["AI_DISCOVERY_QUEUE_FILE"] = cls._prior_queue
        shutil.rmtree(cls.queue_dir, ignore_errors=True)

    def setUp(self):
        self.server.requests.clear()


def _resolve(system, runner, elevated, outputs):
    def fake_run(command, timeout=None):
        for key, value in outputs.items():
            if key in " ".join(command):
                if isinstance(value, Exception):
                    raise value
                return value
        return None

    with patch.object(cu.platform, "system", return_value=system), \
         patch.object(cu, "get_audit_user", return_value=runner), \
         patch.object(cu, "_running_as_root", return_value=elevated), \
         patch.object(cu, "in_container", return_value=False), \
         patch.object(cu, "_windows_system_dir", return_value="C:\\Windows\\System32"), \
         patch.object(shutil, "which", return_value="/usr/bin/loginctl"), \
         patch.object(cu, "run_command", side_effect=fake_run):
        return cu.resolve_system_user()


class TestResolveSystemUser(unittest.TestCase):
    def test_windows_without_system_dir_runs_nothing(self):
        with patch.object(cu, "_windows_system_dir", return_value=None), \
             patch.object(cu, "run_command") as run:
            self.assertIsNone(cu._windows_console_user())
        run.assert_not_called()

    def test_root_runner_gets_macos_console_user(self):
        self.assertEqual(("alice", "console"), _resolve("Darwin", None, True, {"/dev/console": "alice"}))

    def test_root_runner_with_loginwindow_or_root_console_has_no_user(self):
        for nobody in ("loginwindow", "root"):
            self.assertEqual((None, None), _resolve("Darwin", None, True, {"/dev/console": nobody}))

    def test_human_non_elevated_runner_kept_without_kind(self):
        self.assertEqual(("bob", None), _resolve("Darwin", "bob", False, {"/dev/console": "alice"}))

    def test_elevated_technician_prefers_console_user(self):
        self.assertEqual(("alice", "console"), _resolve("Windows", "aregan", True, {"Win32_ComputerSystem": "CORP\\alice"}))

    def test_elevated_technician_without_console_user_sends_no_name(self):
        self.assertEqual((None, None), _resolve("Windows", "aregan", True, {"Win32_ComputerSystem": None}))

    def test_windows_domain_prefix_stripped(self):
        self.assertEqual(("alice", "console"), _resolve("Windows", None, True, {"Win32_ComputerSystem": "CORP\\alice"}))

    def test_windows_service_accounts_rejected(self):
        for raw in ("NT AUTHORITY\\SYSTEM", "root", "CORP\\SRV01$", "   "):
            self.assertEqual((None, None), _resolve("Windows", None, True, {"Win32_ComputerSystem": raw}))

    def test_unicode_console_name_kept(self):
        self.assertEqual(("zoë", "console"), _resolve("Windows", None, True, {"Win32_ComputerSystem": "CORP\\zoë"}))

    def test_lookup_exception_falls_back_without_crash(self):
        self.assertEqual((None, None), _resolve("Windows", "aregan", True, {"Win32_ComputerSystem": OSError("boom")}))
        self.assertEqual((None, None), _resolve("Darwin", None, True, {"/dev/console": TimeoutError()}))

    def test_runner_lookup_exception_gives_none(self):
        with patch.object(cu, "get_audit_user", side_effect=RuntimeError("x")), \
             patch.object(cu, "_running_as_root", return_value=False):
            self.assertEqual((None, None), cu.resolve_system_user())

    def test_linux_picks_active_local_graphical_session(self):
        outputs = {
            "list-sessions": "c1 1000 alice seat0 -\n4 1001 bob - pts/0\n",
            "show-session c1 -p Active": "yes",
            "show-session c1 -p Remote": "no",
            "show-session c1 -p Type": "wayland",
            "show-session c1 -p Class": "user",
        }
        self.assertEqual(("alice", "console"), _resolve("Linux", None, True, outputs))

    def test_linux_skips_non_human_session_for_a_later_human_one(self):
        outputs = {
            "list-sessions": "1 0 root seat0 tty1\nc2 1000 alice seat0 -\n",
            "show-session 1 -p Active": "yes",
            "show-session 1 -p Remote": "no",
            "show-session 1 -p Type": "tty",
            "show-session c2 -p Active": "yes",
            "show-session c2 -p Remote": "no",
            "show-session c2 -p Type": "x11",
            "show-session c2 -p Class": "user",
        }
        self.assertEqual(("alice", "console"), _resolve("Linux", None, True, outputs))

    def test_linux_skips_remote_and_inactive_sessions(self):
        outputs = {
            "list-sessions": "4 1001 bob - pts/0\n5 1002 carol seat0 -\n",
            "show-session 4 -p Active": "yes",
            "show-session 4 -p Remote": "yes",
            "show-session 4 -p Type": "tty",
            "show-session 5 -p Active": "no",
            "show-session 5 -p Remote": "no",
            "show-session 5 -p Type": "x11",
        }
        self.assertEqual((None, None), _resolve("Linux", None, True, outputs))

    def test_linux_lookup_stops_when_loginctl_is_slow(self):
        clock = [0.0]
        commands = []
        sessions = "".join(f"s{i} {1000 + i} user{i} seat0 -\n" for i in range(5))

        def slow_run(command, timeout=None):
            commands.append(command)
            clock[0] += 6.0
            if "list-sessions" in command:
                return sessions
            return {"Active": "yes", "Remote": "no", "Type": "x11", "Class": "user"}[command[4]]

        with patch.object(cu.platform, "system", return_value="Linux"), \
             patch.object(cu, "get_audit_user", return_value=None), \
             patch.object(cu, "_running_as_root", return_value=True), \
             patch.object(cu, "in_container", return_value=False), \
             patch.object(shutil, "which", return_value="/usr/bin/loginctl"), \
             patch.object(cu, "run_command", side_effect=slow_run), \
             patch.object(time, "monotonic", side_effect=lambda: clock[0]):
            result = cu.resolve_system_user()
        self.assertEqual((None, None), result)
        self.assertLessEqual(len(commands), 3)

    def test_expired_deadline_runs_no_commands(self):
        for system in ("Darwin", "Windows", "Linux"):
            with patch.object(cu.platform, "system", return_value=system), \
                 patch.object(cu, "get_audit_user", return_value=None), \
                 patch.object(cu, "_running_as_root", return_value=True), \
                 patch.object(cu, "in_container", return_value=False), \
                 patch.object(cu, "run_command", return_value="alice") as run:
                result = cu.resolve_system_user(deadline=time.monotonic() - 1)
            self.assertEqual((None, None), result)
            run.assert_not_called()

    def test_every_lookup_runs_an_absolute_binary(self):
        def fake_run(command, timeout=None):
            if "list-sessions" in command:
                return "c1 1000 alice seat0 -"
            return {"Active": "yes", "Remote": "no", "Type": "x11", "Class": "user"}.get(command[4] if len(command) > 4 else "", "alice")

        for system, isabs in (("Darwin", os.path.isabs), ("Windows", ntpath.isabs), ("Linux", os.path.isabs)):
            with patch.object(cu.platform, "system", return_value=system), \
                 patch.object(cu, "get_audit_user", return_value=None), \
                 patch.object(cu, "_running_as_root", return_value=True), \
                 patch.object(cu, "in_container", return_value=False), \
                 patch.object(cu, "_windows_system_dir", return_value="C:\\Windows\\System32"), \
                 patch.object(shutil, "which", return_value="/usr/bin/loginctl"), \
                 patch.object(cu, "run_command", side_effect=fake_run) as run:
                self.assertEqual(("alice", "console"), cu.resolve_system_user())
            self.assertTrue(run.call_args_list)
            for call in run.call_args_list:
                self.assertTrue(isabs(call.args[0][0]), (system, call.args[0]))

        with patch.object(cu.platform, "system", return_value="Linux"), \
             patch.object(cu, "get_audit_user", return_value=None), \
             patch.object(cu, "_running_as_root", return_value=True), \
             patch.object(cu, "in_container", return_value=False), \
             patch.object(shutil, "which", return_value=None) as which, \
             patch.object(cu, "run_command", return_value="alice") as run:
            self.assertEqual((None, None), cu.resolve_system_user())
        run.assert_not_called()
        self.assertEqual("/usr/bin:/bin", which.call_args.kwargs["path"])

    def test_audit_user_only_looked_up_for_non_root(self):
        for console, expected in (("alice", ("alice", "console")), (None, (None, None))):
            with patch.object(cu, "get_audit_user", side_effect=AssertionError("called")) as audit, \
                 patch.object(cu, "_running_as_root", return_value=True), \
                 patch.object(cu, "get_console_user", return_value=console):
                self.assertEqual(expected, cu.resolve_system_user())
            audit.assert_not_called()

        with patch.object(cu, "get_audit_user", return_value="bob") as audit, \
             patch.object(cu, "_running_as_root", return_value=False), \
             patch.object(cu, "get_console_user", return_value="alice"):
            self.assertEqual(("bob", None), cu.resolve_system_user())
        audit.assert_called_once()

    def test_linux_skips_greeter_session_for_a_later_user_session(self):
        greeter = {
            "show-session c1 -p Active": "yes",
            "show-session c1 -p Remote": "no",
            "show-session c1 -p Type": "wayland",
            "show-session c1 -p Class": "greeter",
        }
        user = {
            "show-session c2 -p Active": "yes",
            "show-session c2 -p Remote": "no",
            "show-session c2 -p Type": "x11",
            "show-session c2 -p Class": "user",
        }
        both = {"list-sessions": "c1 120 gdm seat0 -\nc2 1000 alice seat0 -\n", **greeter, **user}
        only_greeter = {"list-sessions": "c1 120 gdm seat0 -\n", **greeter}
        self.assertEqual(("alice", "console"), _resolve("Linux", None, True, both))
        self.assertEqual((None, None), _resolve("Linux", None, True, only_greeter))

    def test_linux_without_loginctl_has_no_user(self):
        self.assertEqual((None, None), _resolve("Linux", None, True, {}))

    def test_linux_container_has_no_user(self):
        outputs = {"list-sessions": "c1 1000 alice seat0 -"}
        with patch.object(cu, "in_container", return_value=True):
            self.assertIsNone(cu._linux_console_user())
        self.assertEqual(("alice", None), _resolve("Linux", "alice", False, outputs))


class TestSendScanEventKind(_ServerCase):
    @patch("time.sleep")
    @patch.object(utils_mod, "_SENTRY_DSN", "")
    def _send(self, _sleep, **kw):
        utils_mod.send_scan_event(self.base_url, "k", "DEV", "run", "in_progress", **kw)
        return self.server.requests[0]

    def test_console_kind_sent_with_user(self):
        body = self._send(system_user="alice", system_user_kind="console")
        self.assertEqual(("alice", "console"), (body["system_user"], body["system_user_kind"]))

    def test_kind_omitted_when_not_console(self):
        self.assertNotIn("system_user_kind", self._send(system_user="bob"))
        self.assertNotIn("system_user_kind", self._send(system_user="bob", system_user_kind="other"))

    def test_kind_omitted_without_user(self):
        body = self._send(system_user_kind="console")
        self.assertNotIn("system_user", body)
        self.assertNotIn("system_user_kind", body)


class TestMainEndToEnd(_ServerCase):
    def _run_main(self, runner, elevated, console_out):
        detector = Mock()
        detector.get_device_id.return_value = "dev-1"
        detector.detect_all_tools.return_value = [
            {"name": "ToolOK", "version": "1", "install_path": "/opt/ToolOK", "projects": []}
        ]
        detector.process_single_tool.side_effect = lambda t: t
        detector.filter_tool_projects_by_user.side_effect = lambda t, _home: t
        detector.generate_single_tool_report.side_effect = AIToolsDetector().generate_single_tool_report
        dc = Mock()
        dc.acquire_lock.return_value = "acquired"
        dc.get_cached_hash.return_value = None
        dc.UNBOUND_DIR = "/tmp/unbound-test"
        dc.last_lock_error = None
        dc.last_lock_outcome = "acquired"
        dc.resumable_done.return_value = set()
        dc.read_run.return_value = {}
        argv = ["ai_tools_discovery.py", "--api-key", "k", "--domain", self.base_url]
        with patch.object(adm.platform, "system", return_value="Darwin"), \
             patch.object(adm, "AIToolsDetector", return_value=detector), \
             patch.object(adm, "discovery_cache", dc), \
             patch.object(adm, "get_all_users_macos", return_value=["aregan"]), \
             patch.object(adm, "send_discovery_metrics", Mock()), \
             patch.object(adm, "run_sweep", return_value=(0, 0, 0)), \
             patch.object(adm, "load_pending_reports", return_value=[]), \
             patch.object(adm, "save_failed_reports", Mock()), \
             patch.object(adm, "report_to_sentry", Mock()), \
             patch.object(cu, "get_audit_user", return_value=runner), \
             patch.object(cu, "_running_as_root", return_value=elevated), \
             patch.object(cu, "run_command", return_value=console_out), \
             patch("time.sleep"), \
             patch.object(utils_mod, "_SENTRY_DSN", ""), \
             patch.object(sys, "argv", argv):
            try:
                adm.main()
            except SystemExit:
                pass
        events = [r for r in self.server.requests if "scan_event" in r]
        reports = [r for r in self.server.requests if "tools" in r]
        return events, reports

    def test_root_runner_with_console_user(self):
        events, reports = self._run_main(None, True, "alice")
        start = next(e for e in events if e["scan_event"] == "in_progress")
        self.assertEqual(("alice", "console"), (start["system_user"], start["system_user_kind"]))
        self.assertTrue(reports)
        self.assertTrue(all(r["system_user"] == "alice" for r in reports))

    def test_root_runner_with_nobody_logged_in(self):
        events, reports = self._run_main(None, True, "loginwindow")
        start = next(e for e in events if e["scan_event"] == "in_progress")
        self.assertNotIn("system_user", start)
        self.assertNotIn("system_user_kind", start)
        self.assertTrue(reports)
        self.assertTrue(all("system_user" not in r for r in reports))

    def test_human_non_elevated_runner(self):
        events, reports = self._run_main("bob", False, "alice")
        start = next(e for e in events if e["scan_event"] == "in_progress")
        self.assertEqual("bob", start["system_user"])
        self.assertNotIn("system_user_kind", start)
        self.assertTrue(all(r["system_user"] == "bob" for r in reports))

    def test_elevated_technician_uses_console_user(self):
        events, _ = self._run_main("aregan", True, "alice")
        start = next(e for e in events if e["scan_event"] == "in_progress")
        self.assertEqual(("alice", "console"), (start["system_user"], start["system_user_kind"]))

    def test_elevated_technician_without_console_user(self):
        events, _ = self._run_main("aregan", True, None)
        start = next(e for e in events if e["scan_event"] == "in_progress")
        self.assertNotIn("system_user", start)
        self.assertNotIn("system_user_kind", start)


if __name__ == "__main__":
    unittest.main()
