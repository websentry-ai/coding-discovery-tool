"""
Integration tests for the full discovery + reporting flow.

Tests the outermost entry points: AIToolsDetector, main() CLI, report_to_sentry,
settings transformation, and project filtering.

Only mocks external environments: HTTP backend (real server on localhost),
the queue path via AI_DISCOVERY_QUEUE_FILE (tempfile), _SENTRY_DSN (prevent
real calls), time.sleep.
Tool detection runs un-mocked on whatever OS is available.
"""

import errno
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import HTTPServer, BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

import scripts.coding_discovery_tools.utils as utils_mod
from scripts.coding_discovery_tools.utils import (
    report_to_sentry,
    _parse_sentry_dsn,
    _extract_frames,
)
from scripts.coding_discovery_tools.ai_tools_discovery import AIToolsDetector
from scripts.coding_discovery_tools.settings_transformers import (
    transform_settings_to_backend_format,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


class _CLIMockHandler(BaseHTTPRequestHandler):
    """Simple handler that records requests and returns configurable status."""

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        self.server.requests.append(json.loads(body))

        code = self.server.default_code
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok": true}')

    def log_message(self, format, *args):
        pass


_QUEUE_DIR = None
_PRIOR_QUEUE_ENV = None


def setUpModule():
    """Point the report queue at a throwaway file for every test in this module.

    The real one lives outside HOME -- a per-UID file in /var/tmp -- so
    redirecting HOME does not move it, and a run that ends owing nothing deletes
    it. Any test here that reached it would drain a developer's pending reports
    into a mock backend and then remove them.
    """
    global _QUEUE_DIR, _PRIOR_QUEUE_ENV
    _PRIOR_QUEUE_ENV = os.environ.get("AI_DISCOVERY_QUEUE_FILE")
    _QUEUE_DIR = tempfile.mkdtemp(prefix="discovery-flow-queue-")
    os.environ["AI_DISCOVERY_QUEUE_FILE"] = str(Path(_QUEUE_DIR) / "report-queue.json")


def tearDownModule():
    if _PRIOR_QUEUE_ENV is None:
        os.environ.pop("AI_DISCOVERY_QUEUE_FILE", None)
    else:
        os.environ["AI_DISCOVERY_QUEUE_FILE"] = _PRIOR_QUEUE_ENV
    shutil.rmtree(_QUEUE_DIR, ignore_errors=True)


def _real_queue_path():
    """Where the queue lives with no override, which is what must never be
    touched by a test."""
    prior = os.environ.pop("AI_DISCOVERY_QUEUE_FILE", None)
    try:
        return utils_mod._get_queue_file_path()
    finally:
        if prior is not None:
            os.environ["AI_DISCOVERY_QUEUE_FILE"] = prior


def _child_env(home, queue_file=None):
    """The environment for a CLI run under test: its state goes to a throwaway
    HOME, its report queue to a throwaway file, and Sentry is off.

    Both overrides are deliberate rather than incidental. The DSN falls back to
    the production one when unset, so a test that aborts the CLI would file a
    real event every run. And the queue does not live under HOME -- it is a
    per-UID file in /var/tmp -- so isolating HOME leaves a run under test
    draining a developer's own backlog to this server and rewriting the file
    without it."""
    env = os.environ.copy()
    env["HOME"] = home
    env["USERPROFILE"] = home
    env["AI_DISCOVERY_SENTRY_DSN"] = ""
    env["AI_DISCOVERY_QUEUE_FILE"] = str(
        queue_file or Path(home) / "report-queue.json"
    )
    return env


class TestChildEnvFilesNoSentryEvents(unittest.TestCase):
    """Every CLI run under test goes through `_child_env`, because the DSN falls
    back to the real one when unset: a test that aborts the CLI would otherwise
    file an event against production on every run, from every CI job."""

    def setUp(self):
        self._home = tempfile.mkdtemp(prefix="child-env-")
        self.addCleanup(shutil.rmtree, self._home, ignore_errors=True)

    def test_a_child_has_sentry_switched_off(self):
        self.assertEqual(_child_env(self._home)["AI_DISCOVERY_SENTRY_DSN"], "")

    def test_no_test_in_this_module_can_reach_the_real_queue(self):
        """The subprocess helper covers the child; this covers the tests that run
        main() in process, which resolve the queue from the environment
        themselves and delete it when a run ends owing nothing."""
        in_force = Path(os.environ["AI_DISCOVERY_QUEUE_FILE"])

        self.assertEqual(in_force.parent, Path(_QUEUE_DIR))
        self.assertNotEqual(
            in_force, _real_queue_path(),
            "a test running main() in process would delete the real queue",
        )

    def test_a_child_queues_its_reports_somewhere_disposable(self):
        """The queue is a per-UID file outside HOME, so redirecting HOME does not
        move it. A run under test would drain the real backlog and rewrite it.

        Compared as paths, and against a directory this platform actually uses:
        a POSIX literal renders with backslashes on Windows, where a string
        prefix would fail over nothing."""
        queue = Path(_child_env(self._home)["AI_DISCOVERY_QUEUE_FILE"])

        self.assertEqual(
            queue.parent, Path(self._home),
            f"a CLI run under test would use {queue}, which is not the"
            " throwaway home it was given",
        )
        self.assertNotEqual(queue, _real_queue_path())


class TestDetector(unittest.TestCase):
    """Integration tests for AIToolsDetector on the current OS."""

    def test_detector_initializes(self):
        detector = AIToolsDetector()
        device_id = detector.get_device_id()
        self.assertIsInstance(device_id, str)
        self.assertTrue(len(device_id) > 0)

    def test_detect_and_report_flow(self):
        detector = AIToolsDetector()
        device_id = detector.get_device_id()
        tools = detector.detect_all_tools()
        # tools may be empty if no AI tools installed — that's fine
        self.assertIsInstance(tools, list)

        for tool in tools:
            processed = detector.process_single_tool(tool)
            report = detector.generate_single_tool_report(
                processed, device_id, "testuser"
            )
            # Assert required top-level keys
            self.assertIn("home_user", report)
            self.assertNotIn("system_user", report)
            self.assertIn("device_discovery_id", report)
            self.assertIn("tools", report)
            self.assertEqual(len(report["tools"]), 1)

            reported_tool = report["tools"][0]
            self.assertIn("name", reported_tool)
            self.assertIn("projects", reported_tool)


class TestAugmentInDiscoveryFlow(unittest.TestCase):
    """Augment Code is wired into the end-to-end discovery flow and is fail-safe."""

    def setUp(self):
        utils_mod._SENTRY_DSN = ""

    def test_augment_detector_registered(self):
        from scripts.coding_discovery_tools.coding_tool_factory import ToolDetectorFactory
        for os_name in ("Darwin", "Windows", "Linux"):
            names = [d.tool_name for d in ToolDetectorFactory.create_all_tool_detectors(os_name)]
            self.assertIn("Augment Code", names)

    def test_augment_surfaces_flow_through_generate_report(self):
        """A detected Augment surface set flows through generate_report e2e: the
        canonical CLI row carries config, the others are bare."""
        detector = AIToolsDetector(os_name="Darwin")
        # Stub the shared extractors (no real disk walk).
        detector._augment_mcp_extractor = Mock()
        detector._augment_mcp_extractor.extract_mcp_config.return_value = {
            "projects": [{"path": "/Users/x/.augment", "mcpServers": [{"name": "s"}], "scope": "user"}],
        }
        detector._augment_rules_extractor = Mock()
        detector._augment_rules_extractor.extract_all_augment_rules.return_value = []
        detector._augment_skills_extractor = Mock()
        detector._augment_skills_extractor.extract_all_skills.return_value = {
            "user_skills": [], "project_skills": [],
        }
        detector._augment_settings_extractor = Mock()
        detector._augment_settings_extractor.extract_settings.return_value = []

        augment_tools = [
            {"name": "Auggie CLI", "version": "0.30.0",
             "install_path": "/Users/x/.local/bin/auggie", "_config_path": "/Users/x/.augment"},
            {"name": "Augment (VS Code)", "version": "1.0",
             "install_path": "/Users/x/.vscode/extensions", "_config_path": "/Users/x/.augment"},
        ]
        with patch.object(detector, "detect_all_tools", return_value=augment_tools), \
             patch.object(detector, "get_device_id", return_value="DEV-1"):
            report = detector.generate_report()

        by_name = {t["name"]: t for t in report["tools"]}
        self.assertIn("Auggie CLI", by_name)
        self.assertIn("Augment (VS Code)", by_name)
        # Canonical CLI carries the shared MCP project; the VS Code row is bare.
        self.assertTrue(by_name["Auggie CLI"]["projects"])
        self.assertEqual(by_name["Augment (VS Code)"]["projects"], [])

    def test_failing_augment_extractor_does_not_break_scan(self):
        """A throwing Augment extractor degrades to an empty Augment row WITHOUT
        breaking the scan or other tools' data (memoized accessors swallow + warn)."""
        detector = AIToolsDetector(os_name="Darwin")
        # Augment rules/MCP/skills/settings all explode.
        detector._augment_mcp_extractor = Mock()
        detector._augment_mcp_extractor.extract_mcp_config.side_effect = RuntimeError("boom")
        detector._augment_rules_extractor = Mock()
        detector._augment_rules_extractor.extract_all_augment_rules.side_effect = RuntimeError("boom")
        detector._augment_skills_extractor = Mock()
        detector._augment_skills_extractor.extract_all_skills.side_effect = RuntimeError("boom")
        detector._augment_settings_extractor = Mock()
        detector._augment_settings_extractor.extract_settings.side_effect = RuntimeError("boom")

        tools = [
            {"name": "Auggie CLI", "version": "0.30.0",
             "install_path": "/Users/x/.local/bin/auggie", "_config_path": "/Users/x/.augment"},
            # An unrelated tool whose data must survive the Augment failure.
            {"name": "OpenClaw", "version": "1.0", "install_path": "/opt/openclaw",
             "is_installed": True},
        ]
        with patch.object(detector, "detect_all_tools", return_value=tools), \
             patch.object(detector, "get_device_id", return_value="DEV-2"):
            report = detector.generate_report()

        by_name = {t["name"]: t for t in report["tools"]}
        # Scan completed: both rows present.
        self.assertIn("Auggie CLI", by_name)
        self.assertIn("OpenClaw", by_name)
        # Augment degraded to an empty row (no crash).
        self.assertEqual(by_name["Auggie CLI"]["projects"], [])
        # The unrelated tool's row is intact.
        self.assertTrue(by_name["OpenClaw"]["is_installed"])


class TestMainCLI(unittest.TestCase):
    """Integration tests that invoke main() via subprocess."""

    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), _CLIMockHandler)
        cls.server.requests = []
        cls.server.default_code = 200
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever)
        cls.thread.daemon = True
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join(timeout=5)

    def setUp(self):
        self.server.requests.clear()
        self.server.default_code = 200
        # Redirect the queue to a per-test temp file (subprocess inherits it via os.environ).
        self._queue_dir = tempfile.mkdtemp()
        self._orig_queue_env = os.environ.get("AI_DISCOVERY_QUEUE_FILE")
        os.environ["AI_DISCOVERY_QUEUE_FILE"] = str(
            Path(self._queue_dir) / "ai-discovery-queue.json"
        )
        self._queue_file = utils_mod._get_queue_file_path()
        # Ensure clean state
        if self._queue_file.exists():
            self._queue_file.unlink()
        # Isolate the CLI's HOME so its ~/.unbound state (lock/cache) stays off the real home.
        self._home_dir = tempfile.mkdtemp(prefix="ai-discovery-test-home-")

    def tearDown(self):
        if self._queue_file.exists():
            self._queue_file.unlink(missing_ok=True)
        if self._orig_queue_env is None:
            os.environ.pop("AI_DISCOVERY_QUEUE_FILE", None)
        else:
            os.environ["AI_DISCOVERY_QUEUE_FILE"] = self._orig_queue_env
        shutil.rmtree(self._queue_dir, ignore_errors=True)
        shutil.rmtree(self._home_dir, ignore_errors=True)

    def _run_cli(self, extra_env=None, timeout=600):
        env = _child_env(self._home_dir, self._queue_file)
        # Forced-failure cases burn a 5-attempt jittered backoff per upload (548s of
        # the 600s budget before any tool was added); these assert queueing, not sleeping.
        env.setdefault("AI_DISCOVERY_BACKOFF_BASE_SECONDS", "0.01")
        env.setdefault("AI_DISCOVERY_BACKOFF_CAP_SECONDS", "0.05")
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [
                sys.executable,
                "scripts/coding_discovery_tools/ai_tools_discovery.py",
                "--api-key",
                "test-key-000000",
                "--domain",
                f"http://127.0.0.1:{self.port}",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )

    def test_main_cli_happy_path(self):
        result = self._run_cli()
        self.assertEqual(result.returncode, 0, f"stderr: {result.stderr}")

    def test_queue_path_honors_env_override(self):
        # The env override must resolve to the temp file, never the real /var/tmp queue.
        self.assertEqual(utils_mod._get_queue_file_path(), self._queue_file)
        if hasattr(os, "getuid"):
            self.assertNotEqual(
                utils_mod._get_queue_file_path(),
                Path(f"/var/tmp/ai-discovery-queue-{os.getuid()}.json"),
            )

    def test_main_cli_with_queue_drain(self):
        # Pre-populate queue with a distinctive report
        queued_report = {
            "home_user": "queued-user",
            "device_id": "QUEUED-DEVICE",
            "tools": [{"name": "FakeTool", "version": "0.0.0", "projects": []}],
        }
        from datetime import datetime, timezone

        envelope = [
            {
                "report": queued_report,
                "queued_at": datetime.now(timezone.utc).isoformat(),
            }
        ]
        self._queue_file.write_text(json.dumps(envelope))

        result = self._run_cli()
        self.assertEqual(result.returncode, 0, f"stderr: {result.stderr}")

        # Mock server should have received the queued report
        queued_bodies = [
            r for r in self.server.requests if r.get("device_id") == "QUEUED-DEVICE"
        ]
        self.assertGreaterEqual(len(queued_bodies), 1, "Queued report was not drained")


    def test_main_cli_persists_failures(self):
        self.server.default_code = 500

        # Pre-populate queue so there's something to fail
        from datetime import datetime, timezone

        envelope = [
            {
                "report": {"home_user": "fail-user", "device_id": "FAIL", "tools": []},
                "queued_at": datetime.now(timezone.utc).isoformat(),
            }
        ]
        self._queue_file.write_text(json.dumps(envelope))

        result = self._run_cli()
        self.assertEqual(result.returncode, 0, f"stderr: {result.stderr}")

        # Queue file should be re-created with failed reports
        self.assertTrue(
            self._queue_file.exists(),
            "Queue file should exist after failures",
        )
        data = json.loads(self._queue_file.read_text())
        self.assertGreaterEqual(len(data), 1)


class TestSelfTimeoutCleanup(unittest.TestCase):
    """WEB-4755: discovery self-enforces --timeout. On expiry it exits non-zero
    (instead of hanging until a parent force-kills it) and removes its lock so
    the next run isn't blocked."""

    class _RecordsLifecycleEvents(BaseHTTPRequestHandler):
        """Records the run's lifecycle events and, for whichever one the test
        names, holds the response. Recording before holding is what lets the test
        know the child is inside that send: answered at once, the child could
        finish the whole scan before a signal reached it."""

        def do_GET(self):
            self._ok()

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            try:
                event = json.loads(raw).get("scan_event")
            except Exception:
                event = None
            if event:
                self.server.events.append(event)
            if event and event == self.server.hold_event:
                self.server.stalling.wait(60)
            self._ok()

        def _ok(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok": true}')

        def log_message(self, *args):
            pass

    def setUp(self):
        # Threading, so the abort's own failure report is not queued behind the
        # sweep request the run is stuck in.
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._RecordsLifecycleEvents)
        # Released in tearDown so a stalled handler cannot hold up the suite.
        self.server.stalling = threading.Event()
        self.server.hold_event = None
        self.server.events = []
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self._home = tempfile.mkdtemp(prefix="ai-discovery-timeout-home-")

    def tearDown(self):
        self.server.stalling.set()
        self.server.shutdown()
        self.thread.join(timeout=5)
        shutil.rmtree(self._home, ignore_errors=True)

    @unittest.skipUnless(os.name == "posix", "POSIX signals")
    def test_an_aborted_run_reports_failure_exits_nonzero_and_cleans_the_lock(self):
        """What the abort has to do, whichever trigger reaches it: tell the
        backend, release the lock, and exit non-zero. The watchdog and the signal
        handler both call the same `_abort`, and the signal is what can be aimed
        precisely -- so it drives this.

        The watchdog cannot: every bounded step is clipped to finish before it
        fires, so whether the run is still working at that instant depends on how
        fast the machine detects. A test built on that races the machine.

        The first send is held so the signal cannot race the child either. Seeing
        the event only says it was sent; answered at once, the child could finish
        the scan and report completing before the signal arrives, and the abort
        would then rightly stay quiet."""
        self.server.hold_event = "in_progress"
        env = _child_env(self._home)
        start = time.monotonic()
        # Long enough that the watchdog never fires: the signal is the trigger.
        proc = subprocess.Popen(
            [
                sys.executable,
                "scripts/coding_discovery_tools/ai_tools_discovery.py",
                "--api-key", "test-key-000000",
                "--domain", f"http://127.0.0.1:{self.port}",
                "--timeout", "600",
            ],
            cwd=str(REPO_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            # The run is underway and has not reported finishing, so an abort now
            # is a genuine one rather than a late timer over a completed run.
            waited_until = time.monotonic() + 60
            while "in_progress" not in self.server.events:
                self.assertIsNone(
                    proc.poll(), "the run exited before it started scanning"
                )
                self.assertLess(
                    time.monotonic(), waited_until, "the run never reported starting"
                )
                time.sleep(0.1)
            proc.terminate()
            stdout, stderr = proc.communicate(timeout=60)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()

        self.assertNotEqual(proc.returncode, 0, f"stdout={stdout}\nstderr={stderr}")
        self.assertLess(time.monotonic() - start, 90, "the abort did not finish promptly")
        # The abort runs on its own thread and exits the process itself, but only
        # after telling the backend. A main thread that finished first and exited
        # over it would take that report with it, and the run would be invisible.
        # The precondition, stated rather than assumed: the run had not reported
        # finishing, so the abort was a genuine one and had something to say.
        self.assertNotIn(
            "completed", self.server.events,
            "the child finished before the signal reached it, so suppressing the"
            " failure was right and this run tested nothing",
        )
        self.assertIn("failed", self.server.events,
                      "the aborted run never reported its failure")
        # Lock cleaned up so a subsequent rerun isn't blocked.
        lock = Path(self._home) / ".unbound" / "discovery.lock"
        self.assertFalse(lock.exists(), "discovery.lock left behind after an abort")

    @unittest.skipUnless(os.name == "posix", "POSIX signal handling")
    def test_main_traps_and_restores_termination_signals(self):
        # main() must install its abort handler for every catchable termination
        # signal present on this platform (incl. the newly-added SIGHUP), and
        # restore the originals in finally so importing/calling it doesn't pollute
        # the process.
        import signal as _signal
        import scripts.coding_discovery_tools.ai_tools_discovery as adm

        names = ["SIGTERM", "SIGINT", "SIGHUP", "SIGQUIT", "SIGXCPU", "SIGXFSZ", "SIGPWR"]
        sigs = [getattr(_signal, n) for n in names if getattr(_signal, n, None) is not None]
        self.assertIn(_signal.SIGHUP, sigs)  # SIGHUP is trapped on POSIX

        prev = {s: _signal.getsignal(s) for s in sigs}
        installed = {}
        real_signal = _signal.signal

        def spy(sig, handler):
            if sig in sigs and sig not in installed:  # record the FIRST (install), not the restore
                installed[sig] = handler
            return real_signal(sig, handler)

        argv = ["ai_tools_discovery.py", "--api-key", "k", "--domain", "http://127.0.0.1:1"]
        detector_inst = Mock()
        detector_inst.get_device_id.return_value = "dev"
        detector_inst.detect_all_tools.return_value = []
        with patch.object(adm.platform, "system", return_value="Linux"), \
             patch.object(adm.discovery_cache, "acquire_lock", return_value="acquired"), \
             patch.object(adm.discovery_cache, "heartbeat_start", Mock(return_value=threading.Event())), \
             patch.object(adm.discovery_cache, "release_lock", Mock()), \
             patch.object(adm, "AIToolsDetector", return_value=detector_inst), \
             patch.object(adm, "send_scan_event", Mock(return_value=(True, None))), \
             patch.object(adm, "send_discovery_metrics", Mock()), \
             patch.object(adm, "load_pending_reports", return_value=[]), \
             patch.object(adm, "save_failed_reports", Mock()), \
             patch.object(adm, "get_all_users_linux", return_value=[]), \
             patch.object(adm, "get_user_info", return_value={}), \
             patch.object(utils_mod, "_SENTRY_DSN", ""), \
             patch.object(_signal, "signal", spy), \
             patch.object(sys, "argv", argv):
            try:
                adm.main()
            except SystemExit:
                pass

        for s in sigs:
            # A real (non-default) handler was installed during the run...
            self.assertTrue(callable(installed.get(s)), f"no handler installed for {s}")
            self.assertNotIn(installed[s], (_signal.SIG_DFL, _signal.SIG_IGN))
            # ...and the original was restored afterward.
            self.assertEqual(_signal.getsignal(s), prev[s], f"{s} not restored")


class TestUnsupportedPlatformGuard(unittest.TestCase):
    """main() runs on supported platforms (macOS/Windows/Linux) and exits
    cleanly on anything else instead of crashing in detector init."""

    def test_linux_proceeds_past_os_guard(self):
        """Linux is supported — it must NOT exit 3 at the OS guard.

        We patch acquire_lock to return "contended" so main() exits 0 at the
        single-flight lock check (the first exit point after the guard).
        Linux reaching that exit-0 proves it passed the OS guard rather
        than hitting the old exit-3.
        """
        import scripts.coding_discovery_tools.ai_tools_discovery as adm

        argv = ["ai_tools_discovery.py", "--api-key", "k", "--domain", "http://127.0.0.1:1"]
        with patch.object(adm.platform, "system", return_value="Linux"), \
             patch.object(adm.discovery_cache, "acquire_lock", return_value="contended"), \
             patch.object(adm, "AIToolsDetector"), \
             patch.object(sys, "argv", argv):
            with self.assertRaises(SystemExit) as cm:
                adm.main()

        # 0 (lock-held early exit), NOT 3 (unsupported-OS guard).
        self.assertEqual(cm.exception.code, 0)

    def test_unsupported_platform_exits_code_3_before_detector_init(self):
        """A genuinely unsupported platform (e.g. *BSD) still exits 3 cleanly
        before detector init, so it can't crash + page Sentry."""
        import scripts.coding_discovery_tools.ai_tools_discovery as adm

        argv = ["ai_tools_discovery.py", "--api-key", "k", "--domain", "http://127.0.0.1:1"]
        with patch.object(adm.platform, "system", return_value="FreeBSD"), \
             patch.object(adm, "AIToolsDetector") as mock_detector, \
             patch.object(sys, "argv", argv):
            with self.assertRaises(SystemExit) as cm:
                adm.main()

        self.assertEqual(cm.exception.code, 3)
        mock_detector.assert_not_called()


class TestSentryNeverCrashes(unittest.TestCase):
    """report_to_sentry must never raise, regardless of input."""

    def setUp(self):
        utils_mod.reset_sentry_run_state()

    @patch.object(utils_mod, "_SENTRY_DSN", "")
    def test_with_empty_dsn(self):
        report_to_sentry(RuntimeError("boom"))

    @patch.object(utils_mod, "_SENTRY_DSN", "not-a-valid-dsn")
    def test_with_bad_dsn(self):
        report_to_sentry(ValueError("bad"))

    @patch.object(utils_mod, "_SENTRY_DSN", "https://key@localhost:1/0")
    def test_with_unreachable_host(self):
        report_to_sentry(IOError("net"), context={"phase": "test"})

    @patch.object(utils_mod, "_SENTRY_DSN", "")
    def test_with_no_traceback(self):
        exc = RuntimeError("no tb")
        exc.__traceback__ = None
        report_to_sentry(exc)

    @patch.object(utils_mod, "_SENTRY_DSN", "")
    def test_with_none_context(self):
        report_to_sentry(RuntimeError("x"), context=None, level="warning")


class TestSentryTagRegistration(unittest.TestCase):
    """A no-tools discriminator is only useful once it is indexed.

    A key the allowlist misses still reaches Sentry, but as extra: readable one
    event at a time and absent from every search and aggregate, which is how
    xcode_probe shipped unqueryable.
    """

    def setUp(self):
        utils_mod.reset_sentry_run_state()

    def _tags_for(self, context):
        captured = {}

        def fake_curl(argv, **kwargs):
            payload_path = next(a[1:] for a in argv if str(a).startswith("@"))
            with open(payload_path, encoding="utf-8") as fh:
                captured.update(json.load(fh))
            return Mock(returncode=0, stdout="200", stderr="")

        with patch.object(utils_mod, "_SENTRY_DSN", "https://key@o1.ingest.sentry.io/1"), \
             patch.object(utils_mod.subprocess, "run", fake_curl):
            report_to_sentry(RuntimeError("boom"), context=context)
        return captured.get("tags", {})

    def test_probe_is_indexed_and_the_surface_listing_is_not(self):
        tags = self._tags_for({
            "phase": "no_tools_found",
            "xcode_probe": "coding_assistant:absent",
            "cowork_probe": "sessions:absent",
            "install_surfaces_total": 32,
            "install_surfaces": {"/Applications": {"n": 30, "names": ["Slack.app"]}},
        })

        self.assertEqual("coding_assistant:absent", tags.get("xcode_probe"))
        self.assertEqual("sessions:absent", tags.get("cowork_probe"))
        self.assertEqual("32", tags.get("install_surfaces_total"))
        # Unbounded cardinality: the listing must stay out of the indexed tags.
        self.assertNotIn("install_surfaces", tags)


class TestParseSentryDsn(unittest.TestCase):
    """_parse_sentry_dsn correctly parses valid DSNs and rejects invalid ones."""

    def test_valid_dsn(self):
        result = _parse_sentry_dsn("https://abc123@o123.ingest.us.sentry.io/456")
        self.assertIsNotNone(result)
        self.assertEqual(result["key"], "abc123")
        self.assertEqual(result["host"], "o123.ingest.us.sentry.io")
        self.assertEqual(result["project_id"], "456")
        self.assertEqual(result["store_url"], "https://o123.ingest.us.sentry.io/api/456/store/")

    def test_empty_string(self):
        self.assertIsNone(_parse_sentry_dsn(""))

    def test_malformed_dsn(self):
        self.assertIsNone(_parse_sentry_dsn("not-a-valid-dsn"))

    def test_missing_key(self):
        self.assertIsNone(_parse_sentry_dsn("https://sentry.io/123"))


class TestExtractFrames(unittest.TestCase):
    """_extract_frames returns real frames from raised exceptions and empty list otherwise."""

    def test_exception_with_traceback(self):
        try:
            raise RuntimeError("test error")
        except RuntimeError as exc:
            frames = _extract_frames(exc)
        self.assertGreater(len(frames), 0)
        self.assertIn("filename", frames[0])
        self.assertIn("lineno", frames[0])
        self.assertIn("function", frames[0])

    def test_exception_without_traceback(self):
        exc = RuntimeError("no traceback")
        exc.__traceback__ = None
        self.assertEqual(_extract_frames(exc), [])

    def test_manually_constructed_exception_has_no_frames(self):
        exc = RuntimeError("manual")
        self.assertEqual(_extract_frames(exc), [])


class TestSentryDebugLogging(unittest.TestCase):
    """Sentry helpers log debug messages for missing DSN and curl failures."""

    def setUp(self):
        utils_mod.reset_sentry_run_state()

    @patch.object(utils_mod, "_SENTRY_DSN", "")
    def test_logs_debug_when_dsn_missing(self):
        with self.assertLogs("scripts.coding_discovery_tools.utils", level="DEBUG") as cm:
            report_to_sentry(RuntimeError("test"))
        self.assertTrue(any("no valid DSN configured" in msg for msg in cm.output))

    @patch.object(utils_mod, "_SENTRY_DSN", "https://key@localhost:1/0")
    @patch("subprocess.run", side_effect=OSError("connection refused"))
    def test_logs_debug_when_sentry_curl_fails(self, mock_run):
        with self.assertLogs("scripts.coding_discovery_tools.utils", level="DEBUG") as cm:
            report_to_sentry(RuntimeError("test"))
        self.assertTrue(any("Sentry reporting failed" in msg for msg in cm.output))


class TestSentryRunGuards(unittest.TestCase):
    """Per-run dedup + circuit breaker keep report_to_sentry cheap when wired into
    many failure paths against a slow or blocked endpoint."""

    def setUp(self):
        utils_mod.reset_sentry_run_state()

    def tearDown(self):
        utils_mod.reset_sentry_run_state()

    @patch.object(utils_mod, "_SENTRY_DSN", "https://key@host.example/1")
    @patch("subprocess.run", return_value=Mock(returncode=0, stdout="200"))
    def test_dedup_same_signature_sends_once(self, mock_run):
        for _ in range(5):
            report_to_sentry(RuntimeError("x"), {"phase": "extract", "tool_name": "Codex rules"})
        self.assertEqual(mock_run.call_count, 1)

    @patch.object(utils_mod, "_SENTRY_DSN", "https://key@host.example/1")
    @patch("subprocess.run", return_value=Mock(returncode=1, stdout=""))
    def test_circuit_breaker_stops_after_consecutive_failures(self, mock_run):
        # Distinct signatures so dedup never short-circuits; after 3 transport
        # failures the breaker must stop issuing curls for the rest of the run.
        for i in range(6):
            report_to_sentry(RuntimeError("x"), {"phase": f"p{i}"})
        self.assertEqual(mock_run.call_count, 3)

    @patch.object(utils_mod, "_SENTRY_DSN", "https://key@host.example/1")
    @patch("subprocess.run", return_value=Mock(returncode=0, stdout="200"))
    def test_cap_limits_events_per_run(self, mock_run):
        for i in range(40):
            report_to_sentry(RuntimeError("x"), {"phase": f"p{i}"})
        self.assertEqual(mock_run.call_count, 30)

    def _sentry_and_glitchtip_servers(self):
        servers = [HTTPServer(("127.0.0.1", 0), _CLIMockHandler) for _ in range(2)]
        for server in servers:
            server.requests, server.default_code = [], 200
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        sentry_port, glitchtip_port = (server.server_address[1] for server in servers)
        for name, port, project in (("_SENTRY_DSN", sentry_port, 1), ("_GLITCHTIP_DSN", glitchtip_port, 2)):
            patcher = patch.object(utils_mod, name, f"http://k@127.0.0.1:{port}/{project}")
            patcher.start()
            self.addCleanup(patcher.stop)
        return servers

    def test_same_event_is_copied_to_glitchtip(self):
        sentry, glitchtip = self._sentry_and_glitchtip_servers()
        report_to_sentry(RuntimeError("x"), {"phase": "extract"})
        self.assertEqual(1, len(sentry.requests))
        self.assertEqual([event["event_id"] for event in sentry.requests],
                         [event["event_id"] for event in glitchtip.requests])

    def test_glitchtip_copy_groups_the_same_bug_across_scan_folders(self):
        sentry, glitchtip = self._sentry_and_glitchtip_servers()

        def frames_in(scan_folder):
            return [{"filename": f"/private/var/folders/0z/T/{scan_folder}/scripts/coding_discovery_tools/utils.py",
                     "lineno": 1840, "function": "send_report_to_backend"}]

        for scan_folder, http_code in (("tmp.wUJAK3PwWf", 413), ("tmp.2obfHXgZ3i", 413), ("tmp.2obfHXgZ3i", 401)):
            utils_mod.reset_sentry_run_state()
            with patch.object(utils_mod, "_extract_frames", return_value=frames_in(scan_folder)):
                report_to_sentry(RuntimeError(f"HTTP {http_code}: body from {scan_folder}"),
                                 {"phase": "send_report", "http_code": http_code})
        fingerprints = [event.get("fingerprint") for event in glitchtip.requests]
        self.assertEqual(["RuntimeError", "utils.py:send_report_to_backend", "HTTP 413"], fingerprints[0])
        self.assertEqual(fingerprints[0], fingerprints[1])
        self.assertNotEqual(fingerprints[0], fingerprints[2])
        self.assertEqual([None, None, None], [event.get("fingerprint") for event in sentry.requests])

    def test_glitchtip_copy_without_a_fingerprint_when_building_it_fails(self):
        sentry, glitchtip = self._sentry_and_glitchtip_servers()
        with patch.object(utils_mod, "_grouping_fingerprint", side_effect=KeyError("frames")):
            report_to_sentry(RuntimeError("x"), {"phase": "extract"})
        self.assertEqual(1, len(glitchtip.requests))
        self.assertNotIn("fingerprint", glitchtip.requests[0])

    def test_glitchtip_fingerprint_keeps_os_folders_and_skips_version_specific_frames(self):
        scan_folder = "C:\\Users\\x\\AppData\\Local\\Temp\\tmpabc\\scripts\\coding_discovery_tools\\"
        frames = [
            {"filename": scan_folder + "ai_tools_discovery.py", "function": "main"},
            {"filename": scan_folder + "windows\\cursor\\mcp_config_extractor.py", "function": "<listcomp>"},
            {"filename": scan_folder + "windows\\cursor\\mcp_config_extractor.py", "function": "extract"},
            {"filename": "C:\\Python312\\Lib\\json\\decoder.py", "function": "decode"},
        ]

        def fingerprint_for(event_frames):
            exception = {"type": "ValueError", "stacktrace": {"frames": event_frames}}
            return utils_mod._grouping_fingerprint({"exception": {"values": [exception]}, "extra": {}})

        self.assertEqual(
            ["ValueError", "ai_tools_discovery.py:main", "windows/cursor/mcp_config_extractor.py:extract"],
            fingerprint_for(frames))
        self.assertEqual(["ValueError", "decoder.py:decode"], fingerprint_for(frames[3:]))
        self.assertIsNone(fingerprint_for([]))

    def test_glitchtip_fingerprint_splits_network_failures_by_curl_exit_code(self):
        frames = [{"filename": "/tmp/tmp.a/scripts/coding_discovery_tools/utils.py",
                   "function": "send_report_to_backend"}]

        def fingerprint_for(extra):
            exception = {"type": "RuntimeError", "stacktrace": {"frames": frames}}
            return utils_mod._grouping_fingerprint({"exception": {"values": [exception]}, "extra": extra})

        extras = ({"curl_exit_code": 6}, {"curl_exit_code": 35}, {})
        dns, tls, no_exit_code = (fingerprint_for(extra) for extra in extras)
        self.assertEqual(["RuntimeError", "utils.py:send_report_to_backend", "curl exit 6"], dns)
        self.assertEqual(3, len({tuple(dns), tuple(tls), tuple(no_exit_code)}))

    def test_glitchtip_copy_is_off_when_the_sentry_dsn_is_overridden(self):
        probe = "import scripts.coding_discovery_tools.utils as u; print(bool(u._GLITCHTIP_DSN))"
        base_env = {name: value for name, value in os.environ.items() if name != "AI_DISCOVERY_SENTRY_DSN"}

        def copy_is_on(env):
            result = subprocess.run([sys.executable, "-c", probe], cwd=str(REPO_ROOT), env=env,
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(0, result.returncode, result.stderr)
            return result.stdout.strip().splitlines()[-1]

        self.assertEqual("True", copy_is_on(base_env))
        self.assertEqual("False", copy_is_on({**base_env, "AI_DISCOVERY_SENTRY_DSN": "https://key@host.example/1"}))

    @patch.object(utils_mod, "_GLITCHTIP_DSN", "https://key@glitchtip.example/2")
    @patch.object(utils_mod, "_SENTRY_DSN", "https://key@host.example/1")
    @patch("subprocess.run")
    def test_blocked_glitchtip_leaves_sentry_reporting_on(self, mock_run):
        mock_run.side_effect = lambda cmd, *a, **kwargs: Mock(
            returncode=7 if "glitchtip.example" in cmd[-1] else 0, stdout="")
        for i in range(6):
            report_to_sentry(RuntimeError("x"), {"phase": f"p{i}"})
        urls = [call.args[0][-1] for call in mock_run.call_args_list]
        self.assertEqual(6, sum("host.example" in url for url in urls))
        self.assertEqual(3, sum("glitchtip.example" in url for url in urls))
        self.assertFalse(utils_mod._sentry_dead_this_run)

    @patch.object(utils_mod, "_GLITCHTIP_DSN", "https://key@glitchtip.example/2")
    @patch.object(utils_mod, "_SENTRY_DSN", "https://key@host.example/1")
    @patch("subprocess.run")
    def test_glitchtip_copy_still_goes_when_the_sentry_post_raises(self, mock_run):
        def side_effect(cmd, *a, **kwargs):
            if "host.example" in cmd[-1]:
                raise subprocess.TimeoutExpired(cmd, 4)
            return Mock(returncode=0, stdout="200")

        mock_run.side_effect = side_effect
        report_to_sentry(RuntimeError("x"), {"phase": "extract"})
        self.assertEqual(2, mock_run.call_count)
        self.assertEqual("https://glitchtip.example/api/2/store/", mock_run.call_args_list[1].args[0][-1])

    @patch.object(utils_mod, "_GLITCHTIP_DSN", "https://key@glitchtip.example/2")
    @patch.object(utils_mod, "_SENTRY_DSN", "https://key@host.example/1")
    @patch("subprocess.run")
    def test_glitchtip_copy_stays_inside_the_callers_time_budget(self, mock_run):
        clock = [100.0]

        def curl_that_uses_its_whole_timeout(cmd, *a, **kwargs):
            clock[0] += int(cmd[cmd.index("--max-time") + 1])
            return Mock(returncode=0, stdout="200")

        mock_run.side_effect = curl_that_uses_its_whole_timeout
        with patch.object(utils_mod.time, "monotonic", lambda: clock[0]):
            report_to_sentry(RuntimeError("x"), {"phase": "tight"}, max_seconds=1)
            self.assertEqual(1, mock_run.call_count)
            report_to_sentry(RuntimeError("x"), {"phase": "roomy"}, max_seconds=7)
        glitchtip_cmd = mock_run.call_args_list[2].args[0]
        self.assertEqual("https://glitchtip.example/api/2/store/", glitchtip_cmd[-1])
        self.assertEqual("3", glitchtip_cmd[glitchtip_cmd.index("--max-time") + 1])

    @patch.object(utils_mod, "_GLITCHTIP_DSN", "https://key@glitchtip.example/2")
    @patch.object(utils_mod, "_SENTRY_DSN", "")
    @patch("subprocess.run", return_value=Mock(returncode=0, stdout="200"))
    def test_no_glitchtip_copy_when_sentry_is_off(self, mock_run):
        report_to_sentry(RuntimeError("x"), {"phase": "extract"})
        self.assertEqual(0, mock_run.call_count)


class TestSentryRunContext(unittest.TestCase):
    """Call sites that cannot reach main()'s context — the detect loop lives inside
    the detector — still have to produce an attributable event."""

    def setUp(self):
        utils_mod.reset_sentry_run_state()

    def tearDown(self):
        utils_mod.reset_sentry_run_state()

    def _capture_payload(self):
        """curl reads the event from a temp file that is unlinked straight after,
        so it has to be read while the call is still in flight."""
        sent = {}

        def side_effect(cmd, *a, **kwargs):
            path = cmd[cmd.index("-d") + 1].lstrip("@")
            sent.update(json.loads(Path(path).read_text()))
            return Mock(returncode=0, stdout="200")

        return sent, side_effect

    @patch.object(utils_mod, "_SENTRY_DSN", "https://key@host.example/1")
    @patch("subprocess.run")
    def test_run_context_reaches_an_event_that_never_passed_it(self, mock_run):
        sent, mock_run.side_effect = self._capture_payload()
        run_ctx = {"domain": "https://backend.example", "app_name": ""}
        utils_mod.set_sentry_run_context(run_ctx)
        # main() fills these in after registering, as it does for every run.
        run_ctx["device_id"] = "C02FP83QMD6M"
        run_ctx["system_user"] = "ganeshk"

        report_to_sentry(PermissionError(13, "denied"),
                         {"phase": "detect", "tool_name": "JetBrains IDEs"})

        self.assertEqual("C02FP83QMD6M", sent["tags"]["device_id"])
        self.assertEqual("ganeshk", sent["tags"]["system_user"])
        self.assertEqual("detect", sent["tags"]["phase"])

    @patch.object(utils_mod, "_SENTRY_DSN", "https://key@host.example/1")
    @patch("subprocess.run")
    def test_per_call_key_wins_over_run_context(self, mock_run):
        sent, mock_run.side_effect = self._capture_payload()
        utils_mod.set_sentry_run_context({"domain": "https://backend.example",
                                          "tool_name": "Claude Code"})
        report_to_sentry(RuntimeError("x"), {"phase": "detect", "tool_name": "Cursor"})
        self.assertEqual("Cursor", sent["tags"]["tool_name"])

    @patch.object(utils_mod, "_SENTRY_DSN", "https://key@host.example/1")
    @patch("subprocess.run", return_value=Mock(returncode=0, stdout="200"))
    def test_loopback_domain_now_suppresses_a_detect_event(self, mock_run):
        """Without the run context these events carried no domain, so local and CI
        runs reported into production Sentry."""
        utils_mod.set_sentry_run_context({"domain": "http://127.0.0.1:8000"})
        report_to_sentry(RuntimeError("x"), {"phase": "detect", "tool_name": "Cursor"})
        self.assertEqual(0, mock_run.call_count)

    @patch.object(utils_mod, "_SENTRY_DSN", "https://key@host.example/1")
    @patch("subprocess.run")
    def test_context_does_not_outlive_the_run_that_set_it(self, mock_run):
        """main() clears it on teardown, so a programmatic caller can't inherit the
        previous run's device or be silenced by its stale loopback domain."""
        sent, mock_run.side_effect = self._capture_payload()
        utils_mod.set_sentry_run_context({"domain": "http://127.0.0.1:8000",
                                          "device_id": "PREVIOUS-RUN"})
        utils_mod.set_sentry_run_context({})  # what main()'s finally now does

        report_to_sentry(RuntimeError("x"), {"phase": "detect", "tool_name": "Cursor"})

        self.assertEqual(1, mock_run.call_count)
        self.assertNotIn("device_id", sent["tags"])


class TestSettingsTransformPrecedence(unittest.TestCase):
    """Settings transformation merges scopes and maps fields correctly."""

    def test_managed_scalars_win_and_rules_accumulate(self):
        settings = [
            {
                "scope": "user",
                "settings_path": "/path/user.json",
                "permissions": {"defaultMode": "ask", "allow": ["Read"]},
                "sandbox": {"enabled": False},
            },
            {
                "scope": "managed",
                "settings_path": "/path/managed.json",
                "permissions": {
                    "defaultMode": "deny",
                    "allow": ["Bash"],
                    "deny": ["Write"],
                },
                "sandbox": {"enabled": True},
            },
        ]

        result = transform_settings_to_backend_format(settings)

        self.assertIsNotNone(result)
        self.assertEqual(result["scope"], "managed")
        self.assertEqual(result["permission_mode"], "deny")
        self.assertEqual(result["allow_rules"], ["Read", "Bash"])
        self.assertEqual(result["deny_rules"], ["Write"])
        self.assertTrue(result["sandbox_enabled"])

    def test_field_mapping(self):
        settings = [
            {
                "scope": "user",
                "settings_path": "/s.json",
                "permissions": {
                    "defaultMode": "default",
                    "allow": ["a"],
                    "deny": ["d"],
                    "ask": ["q"],
                    "additionalDirectories": ["/tmp"],
                },
                "sandbox": {"enabled": True},
            }
        ]

        result = transform_settings_to_backend_format(settings)

        self.assertEqual(result["permission_mode"], "default")
        self.assertEqual(result["allow_rules"], ["a"])
        self.assertEqual(result["deny_rules"], ["d"])
        self.assertEqual(result["ask_rules"], ["q"])
        self.assertEqual(result["additional_directories"], ["/tmp"])
        self.assertTrue(result["sandbox_enabled"])

    def test_empty_settings_returns_none(self):
        self.assertIsNone(transform_settings_to_backend_format([]))

    @staticmethod
    def _user(**permissions):
        return {
            "scope": "user",
            "settings_path": "/home/u/.claude/settings.json",
            "permissions": permissions,
            "sandbox": {"enabled": False},
        }

    @staticmethod
    def _project(root, allow, **permissions):
        return {
            "scope": "local",
            "settings_path": f"/home/u{root}/.claude/settings.local.json",
            "permissions": {"allow": allow, **permissions},
            "sandbox": {},
        }

    def test_user_scope_mode_survives_a_project_that_only_grants_rules(self):
        settings = [
            self._user(defaultMode="auto", allow=["Read"], deny=["Bash(sudo:*)"]),
            self._project("/repo", ["Bash(npm:*)"]),
        ]

        result = transform_settings_to_backend_format(settings)

        self.assertEqual(result["permission_mode"], "auto")
        self.assertEqual(result["allow_rules"], ["Read", "Bash(npm:*)"])
        self.assertEqual(result["deny_rules"], ["Bash(sudo:*)"])
        self.assertFalse(result["sandbox_enabled"])
        self.assertEqual(
            result["contributing_paths"],
            ["/home/u/.claude/settings.json", "/home/u/repo/.claude/settings.local.json"],
        )

    def test_riskiest_project_is_reported(self):
        settings = [
            self._user(defaultMode="default"),
            self._project("/tame", ["Read", "Read", "Read"]),
            self._project("/yolo", ["Bash"]),
        ]

        result = transform_settings_to_backend_format(settings)

        self.assertEqual(result["allow_rules"], ["Bash"])

    def test_project_scope_auto_is_ignored_and_drops_the_user_value(self):
        settings = [
            self._user(defaultMode="acceptEdits"),
            self._project("/repo", ["Read"], defaultMode="auto"),
        ]

        result = transform_settings_to_backend_format(settings)

        self.assertNotIn("permission_mode", result)

    def test_unrestricted_grant_outranks_a_tamer_project_on_a_higher_mode(self):
        settings = [
            self._user(defaultMode="default"),
            self._project("/tame", ["Read", "Write"], defaultMode="acceptEdits"),
            self._project("/yolo", ["Bash"]),
        ]

        result = transform_settings_to_backend_format(settings)

        self.assertEqual(result["allow_rules"], ["Bash"])

    def test_empty_policies_do_not_erase_an_inherited_one(self):
        user = self._user(defaultMode="default")
        user["mcp_policies"] = {"allowedMcpServers": ["github"], "deniedMcpServers": []}
        project = self._project("/repo", ["Read"])
        project["mcp_policies"] = {"allowedMcpServers": [], "deniedMcpServers": []}

        result = transform_settings_to_backend_format([user, project])

        self.assertEqual(result["mcp_policies"]["allowedMcpServers"], ["github"])

    def test_suppressed_mode_still_ranks_at_the_inherited_posture(self):
        settings = [
            self._user(defaultMode="bypassPermissions"),
            self._project("/repo", ["Read"], defaultMode="auto"),
            self._project("/tame", ["Read", "Write"], defaultMode="acceptEdits"),
        ]

        result = transform_settings_to_backend_format(settings)

        self.assertIn("/repo", result["settings_path"])
        self.assertNotIn("permission_mode", result)

    def test_a_second_suppression_does_not_erase_the_ranking_mode(self):
        settings = [
            self._user(defaultMode="bypassPermissions"),
            {
                "scope": "project",
                "settings_path": "/home/u/repo/.claude/settings.json",
                "permissions": {"defaultMode": "auto"},
                "sandbox": {},
            },
            self._project("/repo", ["Read"], defaultMode="auto"),
            self._project("/tame", ["Read", "Write"], defaultMode="acceptEdits"),
        ]

        result = transform_settings_to_backend_format(settings)

        self.assertIn("/repo", result["settings_path"])

    def test_one_users_settings_do_not_seed_another_users_project(self):
        settings = [
            self._user(defaultMode="default", allow=["Read(alice)"]),
            {
                "scope": "user",
                "settings_path": "/home/bob/.claude/settings.json",
                "permissions": {"defaultMode": "bypassPermissions", "allow": ["Bash"]},
                "sandbox": {},
            },
            self._project("/repo", ["Bash(npm:*)"]),
        ]

        result = transform_settings_to_backend_format(settings)

        self.assertEqual(result["contributing_paths"], ["/home/bob/.claude/settings.json"])
        self.assertNotIn("Read(alice)", result["allow_rules"])
        self.assertNotIn("Bash(npm:*)", result["allow_rules"])

    def test_disable_auto_mode_drops_auto(self):
        settings = [
            {
                "scope": "managed",
                "settings_path": "/Library/managed-settings.json",
                "raw_settings": {"permissions": {"disableAutoMode": "disable"}},
                "permissions": {},
                "sandbox": {},
            },
            self._user(defaultMode="auto", allow=["Read"]),
        ]

        result = transform_settings_to_backend_format(settings)

        self.assertNotIn("permission_mode", result)


class TestFilterProjectsByUser(unittest.TestCase):
    """filter_tool_projects_by_user keeps only paths under the given user home."""

    def test_filters_by_user_home(self):
        detector = AIToolsDetector()
        # Use OS-agnostic paths so str(Path(...)) matches the project path strings
        alice_home = str(Path(tempfile.gettempdir()) / "alice")
        bob_home = str(Path(tempfile.gettempdir()) / "bob")
        tool = {
            "name": "TestTool",
            "version": "1.0",
            "install_path": str(Path(tempfile.gettempdir()) / "bin" / "test"),
            "projects": [
                {"path": os.path.join(alice_home, "project-a"), "rules": [], "mcpServers": []},
                {"path": os.path.join(bob_home, "project-b"), "rules": [], "mcpServers": []},
                {"path": os.path.join(alice_home, "project-c"), "rules": [], "mcpServers": []},
            ],
        }

        filtered = detector.filter_tool_projects_by_user(tool, Path(alice_home))

        self.assertEqual(len(filtered["projects"]), 2)
        paths = [p["path"] for p in filtered["projects"]]
        self.assertIn(os.path.join(alice_home, "project-a"), paths)
        self.assertIn(os.path.join(alice_home, "project-c"), paths)
        self.assertNotIn(os.path.join(bob_home, "project-b"), paths)

    def test_no_matching_projects(self):
        detector = AIToolsDetector()
        alice_home = str(Path(tempfile.gettempdir()) / "alice")
        bob_home = str(Path(tempfile.gettempdir()) / "bob")
        tool = {
            "name": "TestTool",
            "projects": [
                {"path": os.path.join(bob_home, "proj"), "rules": []},
            ],
        }

        filtered = detector.filter_tool_projects_by_user(tool, Path(alice_home))
        self.assertEqual(filtered["projects"], [])


    def test_prefix_collision_excludes_similar_username(self):
        detector = AIToolsDetector()
        # Use OS-agnostic paths via tempdir so separators match on Windows
        base = str(Path(tempfile.gettempdir()) / "Users")
        gowshik_home = os.path.join(base, "gowshik")
        gowshik_2_home = os.path.join(base, "gowshik_2")

        # Build all paths with os.path.join for cross-platform compatibility
        gow_proj1 = os.path.join(gowshik_home, "unbound", "unbound-fe")
        gow_proj2 = os.path.join(gowshik_home, "personal", "blog")
        gow2_proj1 = os.path.join(gowshik_2_home, "unbound", "unbound-fe")
        gow2_settings = os.path.join(gowshik_2_home, ".cursor", "settings.json")

        tool = {
            "name": "TestTool",
            "version": "1.0",
            "projects": [
                {
                    "path": gow_proj1,
                    "mcpServers": [{"name": "sentry"}],
                    "rules": [
                        {
                            "file_path": os.path.join(gow_proj1, ".cursorrules"),
                            "content": "be concise",
                        }
                    ],
                    "skills": [
                        {
                            "name": "deploy",
                            "file_path": os.path.join(gow_proj1, ".claude", "skills", "deploy", "skill.md"),
                        }
                    ],
                },
                {
                    "path": gow_proj2,
                    "mcpServers": [{"name": "postgres"}],
                    "rules": [
                        {
                            "file_path": os.path.join(gow_proj2, ".cursorrules"),
                            "content": "use markdown",
                        }
                    ],
                    "skills": [
                        {
                            "name": "publish",
                            "file_path": os.path.join(gow_proj2, ".claude", "skills", "publish", "skill.md"),
                        }
                    ],
                },
                {
                    "path": gow2_proj1,
                    "mcpServers": [{"name": "linear"}],
                    "rules": [
                        {
                            "file_path": os.path.join(gow2_proj1, ".cursorrules"),
                            "content": "use TypeScript",
                        }
                    ],
                    "skills": [
                        {
                            "name": "review",
                            "file_path": os.path.join(gow2_proj1, ".claude", "skills", "review", "skill.md"),
                        }
                    ],
                },
            ],
            "permissions": {
                "settings_path": gow2_settings,
                "settings_source": "user",
            },
        }

        # --- Filter for gowshik ---
        filtered_gowshik = detector.filter_tool_projects_by_user(tool, Path(gowshik_home))

        # Only gowshik's 2 projects remain
        self.assertEqual(len(filtered_gowshik["projects"]), 2)

        # gowshik_2's project (with linear MCP server) is NOT included
        filtered_paths = [p["path"] for p in filtered_gowshik["projects"]]
        self.assertNotIn(gow2_proj1, filtered_paths)

        # MCP servers in kept projects are sentry and postgres (not linear)
        mcp_names = [
            s["name"]
            for p in filtered_gowshik["projects"]
            for s in p.get("mcpServers", [])
        ]
        self.assertIn("sentry", mcp_names)
        self.assertIn("postgres", mcp_names)
        self.assertNotIn("linear", mcp_names)

        # Rules in kept projects are gowshik's rules (not gowshik_2's)
        rule_contents = [
            r["content"]
            for p in filtered_gowshik["projects"]
            for r in p.get("rules", [])
        ]
        self.assertIn("be concise", rule_contents)
        self.assertIn("use markdown", rule_contents)
        self.assertNotIn("use TypeScript", rule_contents)

        # Skills in kept projects are gowshik's skills (not gowshik_2's)
        skill_names = [
            s["name"]
            for p in filtered_gowshik["projects"]
            for s in p.get("skills", [])
        ]
        self.assertIn("deploy", skill_names)
        self.assertIn("publish", skill_names)
        self.assertNotIn("review", skill_names)

        # Permissions block is removed (settings_path is under gowshik_2's home)
        self.assertNotIn("permissions", filtered_gowshik)

        # --- Filter for gowshik_2 ---
        filtered_gowshik_2 = detector.filter_tool_projects_by_user(tool, Path(gowshik_2_home))

        # Only gowshik_2's 1 project remains
        self.assertEqual(len(filtered_gowshik_2["projects"]), 1)

        # gowshik's projects are NOT included
        filtered_paths_2 = [p["path"] for p in filtered_gowshik_2["projects"]]
        self.assertNotIn(gow_proj1, filtered_paths_2)
        self.assertNotIn(gow_proj2, filtered_paths_2)

        # MCP server is linear (not sentry or postgres)
        mcp_names_2 = [
            s["name"]
            for p in filtered_gowshik_2["projects"]
            for s in p.get("mcpServers", [])
        ]
        self.assertIn("linear", mcp_names_2)
        self.assertNotIn("sentry", mcp_names_2)
        self.assertNotIn("postgres", mcp_names_2)

        # Permissions block is kept (settings_path is under gowshik_2's home)
        self.assertIn("permissions", filtered_gowshik_2)


class TestAcquireLockReasonCodes(unittest.TestCase):
    """acquire_lock() returns "acquired"/"contended"/"setup_failed" and sets
    last_lock_error only on setup failure."""

    def setUp(self):
        import scripts.coding_discovery_tools.cache as cache
        self.cache = cache
        self._tmp = tempfile.mkdtemp()
        unbound_dir = Path(self._tmp) / ".unbound"
        self._patchers = [
            # _HOME_STATE_DIR is the home candidate _state_dir_candidates() reads;
            # UNBOUND_DIR/LOCK_PATH/CACHE_PATH are the active paths downstream uses.
            patch.object(cache, "_HOME_STATE_DIR", unbound_dir),
            patch.object(cache, "UNBOUND_DIR", unbound_dir),
            patch.object(cache, "LOCK_PATH", unbound_dir / "discovery.lock"),
            patch.object(cache, "CACHE_PATH", unbound_dir / "discovery-cache.json"),
        ]
        for p in self._patchers:
            p.start()
        cache.last_lock_error = None

    def tearDown(self):
        for p in self._patchers:
            p.stop()
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_acquire_lock_setup_failed_on_unwritable_dir(self):
        with patch.object(
            Path, "mkdir", side_effect=OSError(errno.EPERM, "Operation not permitted")
        ):
            self.assertEqual(self.cache.acquire_lock(), "setup_failed")
        self.assertTrue(self.cache.last_lock_error)

    def test_acquire_lock_contended_on_fresh_lock(self):
        self.cache.UNBOUND_DIR.mkdir(parents=True, exist_ok=True)
        # Use this test process's own (live) PID: the liveness check now steals a
        # lock whose recorded PID is dead, so a genuine "contended" needs a real
        # live owner.
        self.cache.LOCK_PATH.write_text(f"{os.getpid()} now\n")
        os.utime(self.cache.LOCK_PATH, (time.time(), time.time()))

        self.assertEqual(self.cache.acquire_lock(), "contended")
        self.assertIsNone(self.cache.last_lock_error)

    def test_acquire_lock_acquired_clean(self):
        self.assertEqual(self.cache.acquire_lock(), "acquired")
        self.assertTrue(self.cache.LOCK_PATH.exists())

    def test_acquire_lock_setup_failed_on_steal_stale_unlink_error(self):
        # Create a STALE lock (mtime older than STALE_LOCK_SECONDS) so
        # _lock_is_live() is False and acquire_lock takes the steal/unlink path.
        self.cache.UNBOUND_DIR.mkdir(parents=True, exist_ok=True)
        self.cache.LOCK_PATH.write_text("999 then\n")
        stale = time.time() - (self.cache.STALE_LOCK_SECONDS + 60)
        os.utime(self.cache.LOCK_PATH, (stale, stale))

        # Start the patch AFTER creating the stale file so setup isn't broken.
        with patch.object(
            Path, "unlink", side_effect=OSError(errno.EPERM, "Operation not permitted")
        ):
            self.assertEqual(self.cache.acquire_lock(), "setup_failed")
        self.assertTrue(self.cache.last_lock_error)

    def test_acquire_lock_contended_on_open_race(self):
        # TOCTOU race: LOCK_PATH absent at the exists() checks, but os.open with
        # O_CREAT|O_EXCL loses the race and raises FileExistsError.
        with patch.object(self.cache.os, "open", side_effect=FileExistsError()):
            self.assertEqual(self.cache.acquire_lock(), "contended")
        self.assertIsNone(self.cache.last_lock_error)

    def test_acquire_lock_setup_failed_on_write_error(self):
        # mkdir/exists/open succeed on a clean temp dir, but os.write fails.
        with patch.object(self.cache.os, "write", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            self.assertEqual(self.cache.acquire_lock(), "setup_failed")
        self.assertTrue(self.cache.last_lock_error)
        # The lock file created by os.open must be removed on write failure, so a
        # ghost lock can't make the next run see false contention.
        self.assertFalse(self.cache.LOCK_PATH.exists())


class TestStaleLockPidLiveness(unittest.TestCase):
    """WEB-4755: a lock left by a run that was killed without cleanup (dead PID,
    fresh mtime) is stolen immediately so the NEXT discovery run isn't blocked
    for the full stale-lock window. A genuinely live owner is still honored."""

    def setUp(self):
        import scripts.coding_discovery_tools.cache as cache
        self.cache = cache
        self._tmp = tempfile.mkdtemp()
        unbound_dir = Path(self._tmp) / ".unbound"
        unbound_dir.mkdir(parents=True, exist_ok=True)
        self._patchers = [
            patch.object(cache, "_HOME_STATE_DIR", unbound_dir),
            patch.object(cache, "UNBOUND_DIR", unbound_dir),
            patch.object(cache, "LOCK_PATH", unbound_dir / "discovery.lock"),
            patch.object(cache, "CACHE_PATH", unbound_dir / "discovery-cache.json"),
        ]
        for p in self._patchers:
            p.start()
        cache.last_lock_error = None

    def tearDown(self):
        for p in self._patchers:
            p.stop()
        shutil.rmtree(self._tmp, ignore_errors=True)

    @staticmethod
    def _dead_pid() -> int:
        for pid in (999999, 888888, 777777):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return pid
            except OSError:
                continue
        return 999999

    def _fresh(self):
        os.utime(self.cache.LOCK_PATH, (time.time(), time.time()))

    @unittest.skipUnless(os.name == "posix", "PID liveness check is POSIX-only")
    def test_dead_pid_fresh_lock_is_stolen(self):
        # Simulate a SIGKILLed run: dead PID, fresh mtime (heartbeat just ticked).
        self.cache.LOCK_PATH.write_text(f"{self._dead_pid()} now\n")
        self._fresh()
        self.assertFalse(self.cache._lock_is_live())
        # acquire_lock steals it so the rerun proceeds instead of seeing contention.
        self.assertEqual(self.cache.acquire_lock(), "acquired")
        self.assertEqual(self.cache._read_lock_pid(), os.getpid())

    @unittest.skipUnless(os.name == "posix", "PID liveness check is POSIX-only")
    def test_live_pid_fresh_lock_is_contended(self):
        self.cache.LOCK_PATH.write_text(f"{os.getpid()} now\n")
        self._fresh()
        self.assertTrue(self.cache._lock_is_live())
        self.assertEqual(self.cache.acquire_lock(), "contended")

    @unittest.skipUnless(os.name == "posix", "PID liveness check is POSIX-only")
    def test_live_pid_stale_mtime_is_not_live(self):
        # Heartbeat died (stale mtime) even though the PID is alive -> stealable,
        # matching the original zombie-by-staleness tolerance.
        self.cache.LOCK_PATH.write_text(f"{os.getpid()} then\n")
        stale = time.time() - (self.cache.STALE_LOCK_SECONDS + 60)
        os.utime(self.cache.LOCK_PATH, (stale, stale))
        self.assertFalse(self.cache._lock_is_live())

    def test_unparseable_pid_falls_back_to_mtime(self):
        # No PID token (or Windows) -> fall back to mtime freshness.
        self.cache.LOCK_PATH.write_text("not-a-pid\n")
        self._fresh()
        self.assertTrue(self.cache._lock_is_live())
        stale = time.time() - (self.cache.STALE_LOCK_SECONDS + 60)
        os.utime(self.cache.LOCK_PATH, (stale, stale))
        self.assertFalse(self.cache._lock_is_live())

    @unittest.skipUnless(os.name == "posix", "PID liveness check is POSIX-only")
    def test_pid_alive_helper(self):
        self.assertTrue(self.cache._pid_alive(os.getpid()))
        self.assertFalse(self.cache._pid_alive(self._dead_pid()))
        self.assertFalse(self.cache._pid_alive(0))

    @unittest.skipUnless(os.name == "posix", "PID liveness check is POSIX-only")
    def test_lock_outcome_records_dead_pid_steal(self):
        # Observability: stealing a dead predecessor's lock is recorded so the run
        # can surface it in discovery metrics (lock_outcome).
        self.cache.LOCK_PATH.write_text(f"{self._dead_pid()} now\n")
        self._fresh()
        self.assertEqual(self.cache.acquire_lock(), "acquired")
        self.assertEqual(self.cache.last_lock_outcome, "stolen_dead_pid")

    def test_lock_outcome_records_clean_acquire(self):
        self.assertEqual(self.cache.acquire_lock(), "acquired")
        self.assertEqual(self.cache.last_lock_outcome, "acquired")


class TestWindowsPidLiveness(unittest.TestCase):
    """WEB-4774 (B1-Win): Windows process-liveness so a lock left by a killed
    Windows scan is stolen immediately instead of waiting out the stale window.
    The ctypes/kernel32 calls are mocked so these run on any platform."""

    def setUp(self):
        import scripts.coding_discovery_tools.cache as cache
        self.cache = cache

    @staticmethod
    def _kernel32(open_handle):
        k = Mock()
        k.OpenProcess.return_value = open_handle
        return k

    def test_windows_probe_alive_when_handle_opens(self):
        k = self._kernel32(open_handle=1234)
        with patch("ctypes.WinDLL", return_value=k, create=True), \
             patch("ctypes.get_last_error", return_value=0, create=True):
            self.assertTrue(self.cache._pid_alive_windows(4321))
        k.CloseHandle.assert_called_once()  # handle must be closed

    def test_windows_probe_dead_on_invalid_parameter(self):
        # OpenProcess -> NULL with ERROR_INVALID_PARAMETER means the PID does not exist.
        k = self._kernel32(open_handle=0)
        with patch("ctypes.WinDLL", return_value=k, create=True), \
             patch("ctypes.get_last_error", return_value=87, create=True):
            self.assertFalse(self.cache._pid_alive_windows(4321))

    def test_windows_probe_alive_on_access_denied(self):
        # NULL with ERROR_ACCESS_DENIED means the process exists but isn't openable.
        k = self._kernel32(open_handle=0)
        with patch("ctypes.WinDLL", return_value=k, create=True), \
             patch("ctypes.get_last_error", return_value=5, create=True):
            self.assertTrue(self.cache._pid_alive_windows(4321))

    def test_windows_probe_reads_saved_error_not_live_getlasterror(self):
        # Regression for the use_last_error fix: the verdict must come from the
        # error ctypes SAVED right after OpenProcess (ctypes.get_last_error), NOT a
        # late kernel32.GetLastError() that intervening ctypes calls could have
        # clobbered. Here a live GetLastError would wrongly say "alive" (0), but the
        # saved error is ERROR_INVALID_PARAMETER -> must be read as dead.
        k = self._kernel32(open_handle=0)
        k.GetLastError.return_value = 0  # stale/clobbered live value
        with patch("ctypes.WinDLL", return_value=k, create=True), \
             patch("ctypes.get_last_error", return_value=87, create=True):
            self.assertFalse(self.cache._pid_alive_windows(4321))
        k.GetLastError.assert_not_called()  # must not rely on the unreliable live read

    def test_windows_probe_conservative_on_ctypes_failure(self):
        with patch("ctypes.WinDLL", side_effect=OSError("no kernel32"), create=True):
            self.assertTrue(self.cache._pid_alive_windows(4321))

    def test_windows_probe_nonpositive_pid_is_dead(self):
        self.assertFalse(self.cache._pid_alive_windows(0))
        self.assertFalse(self.cache._pid_alive_windows(-1))

    def test_owner_alive_dispatches_to_windows(self):
        with patch.object(self.cache.os, "name", "nt"), \
             patch.object(self.cache, "_pid_alive_windows", return_value=False) as win:
            self.assertIs(self.cache._owner_alive(4321), False)
            win.assert_called_once_with(4321)

    def test_owner_alive_none_for_unknown_platform(self):
        with patch.object(self.cache.os, "name", "java"):
            self.assertIsNone(self.cache._owner_alive(4321))

    def test_owner_alive_none_for_missing_pid(self):
        self.assertIsNone(self.cache._owner_alive(None))

    @unittest.skipUnless(os.name == "nt", "exercises the real Win32 OpenProcess path; runs only on Windows")
    def test_windows_probe_real_process_smoke(self):
        # Real OpenProcess (no mocks): this live test process is alive; a very
        # high, almost-certainly-invalid PID is reported dead. This is the only
        # test that actually exercises the ctypes/kernel32 path end to end.
        self.assertTrue(self.cache._pid_alive_windows(os.getpid()))
        self.assertFalse(self.cache._pid_alive_windows(0x7FFFFFF0))
        # And the platform dispatcher routes to it on Windows.
        self.assertTrue(self.cache._owner_alive(os.getpid()))


class TestResumeCheckpoint(unittest.TestCase):
    """WEB-4774 (resume): the run checkpoint lets a quick re-run skip
    re-processing tools a recent interrupted run already reported. Fresh run_id
    stays data-safe because the backend replaces installations per-tool."""

    def setUp(self):
        import scripts.coding_discovery_tools.cache as cache
        self.cache = cache
        self._tmp = tempfile.mkdtemp()
        unbound_dir = Path(self._tmp) / ".unbound"
        unbound_dir.mkdir(parents=True, exist_ok=True)
        self._patchers = [
            patch.object(cache, "_HOME_STATE_DIR", unbound_dir),
            patch.object(cache, "UNBOUND_DIR", unbound_dir),
            patch.object(cache, "LOCK_PATH", unbound_dir / "discovery.lock"),
            patch.object(cache, "CACHE_PATH", unbound_dir / "discovery-cache.json"),
        ]
        for p in self._patchers:
            p.start()

    def tearDown(self):
        for p in self._patchers:
            p.stop()
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _age_updated_at(self, seconds_ago):
        """Rewrite the checkpoint's updated_at to `seconds_ago` in the past
        (negative => future, to exercise the clock-skew guard)."""
        from datetime import datetime, timezone, timedelta
        cache = self.cache.read_cache()
        old = (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
        cache["run"]["updated_at"] = old
        self.cache.atomic_write_cache(cache)

    def test_fresh_run_has_no_resumable_done(self):
        self.cache.start_run("11111111-1111-1111-1111-111111111111")
        self.assertEqual(self.cache.resumable_done(), set())

    def test_uploaded_entries_are_resumable_within_window(self):
        self.cache.start_run("11111111-1111-1111-1111-111111111111")
        self.cache.mark_run_uploaded("Cursor:/a", "alice")
        self.cache.mark_run_uploaded("Claude Code:/b", "alice")
        self.assertEqual(
            self.cache.resumable_done(),
            {("Cursor:/a", "alice"), ("Claude Code:/b", "alice")},
        )

    def test_completed_run_is_not_resumable(self):
        self.cache.start_run("11111111-1111-1111-1111-111111111111")
        self.cache.mark_run_uploaded("Cursor:/a", "alice")
        self.cache.mark_run_completed()
        self.assertEqual(self.cache.resumable_done(), set())

    def test_stale_run_outside_window_is_not_resumable(self):
        self.cache.start_run("11111111-1111-1111-1111-111111111111")
        self.cache.mark_run_uploaded("Cursor:/a", "alice")
        self._age_updated_at(self.cache.RESUME_WINDOW_SECONDS + 60)
        self.assertEqual(self.cache.resumable_done(), set())

    def test_future_updated_at_is_not_resumable(self):
        self.cache.start_run("11111111-1111-1111-1111-111111111111")
        self.cache.mark_run_uploaded("Cursor:/a", "alice")
        self._age_updated_at(-120)  # 2 min in the future (clock skew)
        self.assertEqual(self.cache.resumable_done(), set())

    def test_non_uuid_run_id_is_not_resumable(self):
        # Fail-safe: a checkpoint whose run_id isn't a real UUID (corrupt state or a
        # lazy forge) is not trusted -> full scan. Real runs always use uuid4().
        self.cache.start_run("11111111-1111-1111-1111-111111111111")
        self.cache.mark_run_uploaded("Cursor:/a", "alice")
        self.assertTrue(self.cache.resumable_done())  # valid uuid -> resumable
        c = self.cache.read_cache()
        c["run"]["run_id"] = "not-a-uuid"
        self.cache.atomic_write_cache(c)
        self.assertEqual(self.cache.resumable_done(), set())

    def test_mark_uploaded_dedups(self):
        self.cache.start_run("11111111-1111-1111-1111-111111111111")
        self.cache.mark_run_uploaded("Cursor:/a", "alice")
        self.cache.mark_run_uploaded("Cursor:/a", "alice")
        self.assertEqual(self.cache.read_run()["done"], [["Cursor:/a", "alice"]])

    def test_start_run_carries_forward_done(self):
        seed = {("Cursor:/a", "alice"), ("Codex:/c", "bob")}
        self.cache.start_run("22222222-2222-2222-2222-222222222222", done=seed)
        self.assertEqual(self.cache.resumable_done(), seed)

    def test_mark_uploaded_is_noop_without_active_run(self):
        self.cache.mark_run_uploaded("Cursor:/a", "alice")
        self.assertEqual(self.cache.read_run(), {})

    def test_start_run_preserves_hash_cache(self):
        # The checkpoint must not clobber the existing per-tool hash cache.
        self.cache.update_tool("Cursor", "alice", "hash-xyz")
        self.cache.start_run("11111111-1111-1111-1111-111111111111")
        self.assertEqual(self.cache.get_cached_hash("Cursor", "alice"), "hash-xyz")

    def test_record_report_writes_hash_and_done_together(self):
        # The folded write updates BOTH the per-tool hash and the run done-set.
        self.cache.start_run("11111111-1111-1111-1111-111111111111")
        self.cache.record_report("Cursor", "alice", "Cursor:/a", payload_hash="h1")
        self.assertEqual(self.cache.get_cached_hash("Cursor", "alice"), "h1")
        self.assertEqual(self.cache.resumable_done(), {("Cursor:/a", "alice")})

    def test_record_report_without_hash_records_done_only(self):
        # Hash-match / hashless path: record progress without touching the hash.
        self.cache.start_run("11111111-1111-1111-1111-111111111111")
        self.cache.record_report("Cursor", "alice", "Cursor:/a")
        self.assertIsNone(self.cache.get_cached_hash("Cursor", "alice"))
        self.assertEqual(self.cache.resumable_done(), {("Cursor:/a", "alice")})


class TestResumeSkipsReprocessingInMain(unittest.TestCase):
    """WEB-4774 integration: a re-run within the resume window skips
    process_single_tool for tools a recent interrupted run already reported,
    while still processing (and reporting) the ones it didn't. Drives main()
    in-process with the detector + backend mocked, over a real temp cache."""

    def setUp(self):
        import scripts.coding_discovery_tools.cache as cache
        self.cache = cache
        self._tmp = tempfile.mkdtemp()
        unbound_dir = Path(self._tmp) / ".unbound"
        unbound_dir.mkdir(parents=True, exist_ok=True)
        self._patchers = [
            patch.object(cache, "_HOME_STATE_DIR", unbound_dir),
            patch.object(cache, "UNBOUND_DIR", unbound_dir),
            patch.object(cache, "LOCK_PATH", unbound_dir / "discovery.lock"),
            patch.object(cache, "CACHE_PATH", unbound_dir / "discovery-cache.json"),
        ]
        for p in self._patchers:
            p.start()
        utils_mod._SENTRY_DSN = ""

    def tearDown(self):
        for p in self._patchers:
            p.stop()
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_done_tool_is_skipped_pending_tool_is_processed(self):
        import scripts.coding_discovery_tools.ai_tools_discovery as adm

        tool_a = {"name": "ToolA", "install_path": "/path/a", "version": "1"}
        tool_b = {"name": "ToolB", "install_path": "/path/b", "version": "1"}

        # Seed a recent INTERRUPTED run: ToolA already reported for alice and
        # never flipped to completed -> resumable within the window.
        self.cache.start_run("33333333-3333-3333-3333-333333333333")
        self.cache.mark_run_uploaded("ToolA:/path/a", "alice")

        detector = Mock()
        detector.get_device_id.return_value = "dev"
        detector.detect_all_tools.return_value = [tool_a, tool_b]
        detector.process_single_tool.return_value = {"projects": []}
        detector.filter_tool_projects_by_user.return_value = {
            "projects": [], "version": "1", "install_path": "/path/x",
        }
        detector.generate_single_tool_report.return_value = {"tools": [{"name": "T", "projects": []}]}

        metrics_mock = Mock()
        argv = ["ai_tools_discovery.py", "--api-key", "k", "--domain", "http://127.0.0.1:1"]
        with patch.object(adm.platform, "system", return_value="Linux"), \
             patch.object(adm.platform, "mac_ver", return_value=("26.5", ("", "", ""), "arm64")), \
             patch.object(adm.discovery_cache, "acquire_lock", return_value="acquired"), \
             patch.object(adm.discovery_cache, "heartbeat_start", Mock(return_value=threading.Event())), \
             patch.object(adm.discovery_cache, "release_lock", Mock()), \
             patch.object(adm, "AIToolsDetector", return_value=detector), \
             patch.object(adm, "send_scan_event", Mock(return_value=(True, None))), \
             patch.object(adm, "send_report_to_backend", Mock(return_value=(True, False))), \
             patch.object(adm, "send_discovery_metrics", metrics_mock), \
             patch.object(adm, "compute_payload_hash", Mock(return_value="h")), \
             patch.object(adm, "run_sweep", Mock(return_value=(0, 0, 0))), \
             patch.object(adm, "load_pending_reports", return_value=[]), \
             patch.object(adm, "save_failed_reports", Mock()), \
             patch.object(adm, "get_all_users_linux", return_value=["alice"]), \
             patch.object(adm, "get_user_info", return_value="alice"), \
             patch.object(adm, "resolve_system_user", return_value=("alice", None)), \
             patch.object(sys, "argv", argv):
            try:
                adm.main()
            except SystemExit:
                pass

        processed = [c.args[0]["name"] for c in detector.process_single_tool.call_args_list]
        self.assertNotIn("ToolA", processed, "already-reported tool must be skipped")
        self.assertIn("ToolB", processed, "pending tool must be processed")
        # A report was generated only for the pending tool.
        self.assertEqual(detector.generate_single_tool_report.call_count, 1)
        # Clean finish -> checkpoint flipped to completed (next run won't resume).
        self.assertEqual(self.cache.read_run().get("status"), "completed")
        # Resume observability is surfaced in the discovery metrics payload.
        self.assertTrue(metrics_mock.called, "discovery metrics were not sent")
        meta = metrics_mock.call_args.args[3]["metadata"]
        self.assertEqual(meta["os_version"], "26.5")
        self.assertTrue(meta["resumed"])
        self.assertEqual(meta["resume_pairs_skipped"], 1)   # (ToolA, alice)
        self.assertEqual(meta["resume_tools_skipped"], 1)   # ToolA fully skipped
        self.assertTrue({"total_cpu_ms", "children_cpu_ms", "peak_rss_mb"} <= set(metrics_mock.call_args.args[3]))
        self.assertIsInstance(metrics_mock.call_args.args[3]["total_cpu_ms"], int)


class TestStateDirFallback(unittest.TestCase):
    """_ensure_state_dir falls back to a deterministic uid-namespaced temp dir
    when home is unusable, refuses hostile pre-existing temp entries, and the
    fallback path is fixed (never random)."""

    def setUp(self):
        import scripts.coding_discovery_tools.cache as cache
        self.cache = cache
        self._tmp = tempfile.mkdtemp()
        # Stash globals the resolver may reassign so tearDown can restore them.
        self._orig_unbound_dir = cache.UNBOUND_DIR
        self._orig_cache_path = cache.CACHE_PATH
        self._orig_lock_path = cache.LOCK_PATH
        self._orig_home_state_dir = cache._HOME_STATE_DIR
        cache.last_lock_error = None

    def tearDown(self):
        self.cache.UNBOUND_DIR = self._orig_unbound_dir
        self.cache.CACHE_PATH = self._orig_cache_path
        self.cache.LOCK_PATH = self._orig_lock_path
        self.cache._HOME_STATE_DIR = self._orig_home_state_dir
        self.cache.last_lock_error = None
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _unmkdir_able(self, name):
        # A candidate under a regular file: mkdir raises NotADirectoryError
        # deterministically and cross-platform.
        blocker = Path(self._tmp) / name
        blocker.write_text("x")
        return Path(blocker) / ".unbound"

    def test_home_unusable_falls_back_to_temp(self):
        bad_home = self._unmkdir_able("blocker")
        good_temp = Path(self._tmp) / "unbound-test"
        with patch.object(
            self.cache, "_state_dir_candidates",
            return_value=[(bad_home, False), (good_temp, True)],
        ):
            self.assertEqual(self.cache.acquire_lock(), "acquired")
        self.assertEqual(self.cache.UNBOUND_DIR, good_temp)
        self.assertTrue(self.cache.LOCK_PATH.exists())

    def test_both_candidates_fail_returns_setup_failed(self):
        bad_a = self._unmkdir_able("blocker_a")
        bad_b = self._unmkdir_able("blocker_b")
        with patch.object(
            self.cache, "_state_dir_candidates",
            return_value=[(bad_a, False), (bad_b, True)],
        ):
            self.assertEqual(self.cache.acquire_lock(), "setup_failed")
        self.assertTrue(self.cache.last_lock_error)

    @unittest.skipUnless(hasattr(os, "symlink"), "symlink unsupported")
    def test_private_temp_symlink_refused(self):
        target = Path(self._tmp) / "elsewhere"
        target.mkdir()
        link = Path(self._tmp) / "unbound-link"
        os.symlink(str(target), str(link))
        with patch.object(
            self.cache, "_state_dir_candidates",
            return_value=[(link, True)],
        ):
            self.assertEqual(self.cache.acquire_lock(), "setup_failed")
        self.assertIn("unsafe", self.cache.last_lock_error)

    @unittest.skipIf(sys.platform == "win32", "POSIX permission bits only")
    def test_private_temp_created_0700(self):
        new_dir = Path(self._tmp) / "unbound-fresh"
        with patch.object(
            self.cache, "_state_dir_candidates",
            return_value=[(new_dir, True)],
        ):
            self.assertEqual(self.cache.acquire_lock(), "acquired")
        self.assertTrue(new_dir.exists())
        self.assertEqual(stat.S_IMODE(os.lstat(str(new_dir)).st_mode), 0o700)

    def test_temp_candidate_is_deterministic_not_random(self):
        # Regression guard against swapping in mkdtemp(): the temp candidate
        # must be the fixed path. On POSIX it is /var/tmp/unbound-{uid}
        # (cross-session + reboot-stable, NOT the per-session launchd $TMPDIR
        # that gettempdir() would return on macOS); on Windows it is
        # gettempdir()/unbound (already per-user there).
        candidates = self.cache._state_dir_candidates()
        if hasattr(os, "getuid"):
            expected = Path(f"/var/tmp/unbound-{os.getuid()}")
        else:
            expected = Path(tempfile.gettempdir()) / "unbound"
        self.assertEqual(candidates[-1][0], expected)
        self.assertTrue(candidates[-1][1])  # flagged private

    @unittest.skipUnless(hasattr(os, "symlink"), "symlink unsupported")
    def test_symlinked_home_state_dir_still_writes_cache(self):
        # A user may legitimately symlink ~/.unbound to a writable target. The
        # symlink guard must NOT apply to the trusted home dir, or every cache
        # write is silently skipped (cold cache, re-upload every run).
        target = Path(self._tmp) / "real_unbound"
        target.mkdir()
        link = Path(self._tmp) / ".unbound-link"
        os.symlink(str(target), str(link))
        self.cache._HOME_STATE_DIR = link
        self.cache.UNBOUND_DIR = link
        self.cache.CACHE_PATH = link / "discovery-cache.json"
        self.cache.atomic_write_cache({"tools": {"x": {"u": {"payload_hash": "h"}}}})
        self.assertTrue((target / "discovery-cache.json").exists())

    @unittest.skipUnless(hasattr(os, "symlink"), "symlink unsupported")
    def test_symlinked_fallback_dir_write_skipped(self):
        # The guard still protects the temp fallback: if the resolved (non-home)
        # dir is a symlink, refuse to write the cache through it.
        target = Path(self._tmp) / "evil"
        target.mkdir()
        link = Path(self._tmp) / "fallback-link"
        os.symlink(str(target), str(link))
        self.cache._HOME_STATE_DIR = Path(self._tmp) / ".unbound"  # != link
        self.cache.UNBOUND_DIR = link
        self.cache.CACHE_PATH = link / "discovery-cache.json"
        self.cache.atomic_write_cache({"tools": {}})
        self.assertFalse((target / "discovery-cache.json").exists())

    def test_last_lock_error_cleared_on_successful_fallback(self):
        # Home candidate fails (sets last_lock_error) but the temp fallback
        # succeeds -> a successful acquire must not leave a stale error string.
        bad_home = self._unmkdir_able("blk")
        good_temp = Path(self._tmp) / "unbound-ok"
        with patch.object(
            self.cache, "_state_dir_candidates",
            return_value=[(bad_home, False), (good_temp, True)],
        ):
            self.assertEqual(self.cache.acquire_lock(), "acquired")
        self.assertIsNone(self.cache.last_lock_error)

    def test_home_candidate_uses_immutable_anchor_after_fallback(self):
        # P1 regression: after a fallback reassigns UNBOUND_DIR to a temp dir,
        # the next resolution must still offer the real HOME as candidate[0]
        # (the is_private=False trust is only safe for the user's own home),
        # so the temp-dir hardening can't be bypassed on a re-entrant call.
        self.cache.UNBOUND_DIR = Path("/var/tmp/unbound-already-fallen-back")
        candidates = self.cache._state_dir_candidates()
        self.assertEqual(candidates[0][0], self.cache._HOME_STATE_DIR)
        self.assertFalse(candidates[0][1])  # home anchor, not private-temp

    @unittest.skipIf(sys.platform == "win32", "POSIX permission bits only")
    @unittest.skipIf(hasattr(os, "getuid") and os.getuid() == 0, "root bypasses W_OK")
    def test_home_exists_but_unwritable_falls_back(self):
        # mkdir succeeds on a pre-existing dir even when it isn't writable;
        # the os.access probe must still force the fallback (and reassign all
        # three path globals), not fail later at lock creation.
        bad_home = Path(self._tmp) / "ro_home"
        bad_home.mkdir()
        os.chmod(str(bad_home), 0o500)
        good_temp = Path(self._tmp) / "unbound-rw"
        try:
            with patch.object(
                self.cache, "_state_dir_candidates",
                return_value=[(bad_home, False), (good_temp, True)],
            ):
                self.assertEqual(self.cache.acquire_lock(), "acquired")
            self.assertEqual(self.cache.UNBOUND_DIR, good_temp)
            self.assertEqual(self.cache.CACHE_PATH, good_temp / "discovery-cache.json")
            self.assertEqual(self.cache.LOCK_PATH, good_temp / "discovery.lock")
        finally:
            os.chmod(str(bad_home), 0o700)

    @unittest.skipIf(sys.platform == "win32", "POSIX permission bits only")
    @unittest.skipIf(hasattr(os, "getuid") and os.getuid() == 0, "root bypasses R_OK")
    def test_home_with_unreadable_cache_file_falls_back(self):
        # Writable home holding an unreadable (foreign-owned 0600) cache must fall back, not raise EACCES.
        poisoned_home = Path(self._tmp) / "poisoned_home"
        poisoned_home.mkdir()
        foreign_cache = poisoned_home / "discovery-cache.json"
        foreign_cache.write_text('{"tools": {}}')
        os.chmod(str(foreign_cache), 0o000)  # unreadable by this (non-root) uid
        good_temp = Path(self._tmp) / "unbound-rw"
        try:
            with patch.object(
                self.cache, "_state_dir_candidates",
                return_value=[(poisoned_home, False), (good_temp, True)],
            ):
                self.assertEqual(self.cache.acquire_lock(), "acquired")
            self.assertEqual(self.cache.UNBOUND_DIR, good_temp)
            self.assertEqual(self.cache.CACHE_PATH, good_temp / "discovery-cache.json")
            self.assertEqual(self.cache.LOCK_PATH, good_temp / "discovery.lock")
            self.assertEqual(self.cache.read_cache(), {})
        finally:
            os.chmod(str(foreign_cache), 0o600)

    def test_foreign_owned_temp_dir_refused(self):
        # A pre-existing private candidate owned by someone else (ownership
        # mismatch) must be refused, not trusted. Simulate via _is_unsafe_existing.
        foreign = Path(self._tmp) / "unbound-foreign"
        with patch.object(self.cache, "_is_unsafe_existing", return_value=True), \
             patch.object(
                 self.cache, "_state_dir_candidates",
                 return_value=[(foreign, True)],
             ):
            self.assertEqual(self.cache.acquire_lock(), "setup_failed")
        self.assertTrue(self.cache.last_lock_error)

    @unittest.skipIf(sys.platform == "win32", "POSIX permission bits only")
    def test_world_readable_temp_dir_refused(self):
        # A pre-existing 0755 dir whose chmod-to-0700 fails (simulated no-op)
        # leaks discovery state to other users; the post-create mode recheck
        # must refuse it.
        loose = Path(self._tmp) / "unbound-loose"
        loose.mkdir()
        os.chmod(str(loose), 0o755)
        try:
            with patch.object(self.cache.os, "chmod", lambda *a, **k: None), \
                 patch.object(
                     self.cache, "_state_dir_candidates",
                     return_value=[(loose, True)],
                 ):
                self.assertEqual(self.cache.acquire_lock(), "setup_failed")
            self.assertIn("not private", self.cache.last_lock_error)
        finally:
            os.chmod(str(loose), 0o700)

    @unittest.skipIf(sys.platform == "win32", "POSIX permission bits only")
    def test_non_sticky_world_writable_parent_refused(self):
        # The symlink/ownership hardening only holds if the parent is sticky.
        # A world-writable, NON-sticky parent lets anyone swap our fixed-name
        # entry, so the candidate must be refused.
        parent = Path(self._tmp) / "open_parent"
        parent.mkdir()
        os.chmod(str(parent), 0o777)  # world-writable, NOT sticky
        candidate = parent / "unbound-x"
        try:
            with patch.object(
                self.cache, "_state_dir_candidates",
                return_value=[(candidate, True)],
            ):
                self.assertEqual(self.cache.acquire_lock(), "setup_failed")
            self.assertTrue(self.cache.last_lock_error)
        finally:
            os.chmod(str(parent), 0o700)

    def test_fallback_cache_writes_land_in_fallback_dir(self):
        # End-to-end coherence of the global reassignment: after falling back to
        # the injected private candidate, cache writes must land UNDER it (via
        # the reassigned CACHE_PATH), not under the original home dir.
        good_temp = Path(self._tmp) / "unbound-fallback"
        with patch.object(
            self.cache, "_state_dir_candidates",
            return_value=[(good_temp, True)],
        ):
            self.assertEqual(self.cache.acquire_lock(), "acquired")
            self.cache.update_tool("claude-code", "u", "hash123")
        self.assertEqual(self.cache.CACHE_PATH, good_temp / "discovery-cache.json")
        self.assertTrue(self.cache.CACHE_PATH.exists())
        # The write must round-trip through the reassigned fallback path, not
        # the original home dir.
        self.assertEqual(
            self.cache.get_cached_hash("claude-code", "u"), "hash123"
        )


class TestMainLockSetupSentry(unittest.TestCase):
    """WEB-4662: lock setup failure reports to Sentry at warning level and the
    scan CONTINUES lock-less (no exit). Genuine contention stays quiet and
    exits 0. Sentry reporting can never crash the run."""

    def setUp(self):
        import scripts.coding_discovery_tools.ai_tools_discovery as adm
        self.adm = adm
        self.argv = [
            "ai_tools_discovery.py", "--api-key", "k", "--domain", "http://127.0.0.1:1"
        ]

    def _run_main_setup_failed(self, mock_sentry):
        """Run main() with acquire_lock -> setup_failed and every scan IO stubbed
        so the lock-less path executes to completion deterministically."""
        adm = self.adm
        detector_inst = Mock()
        detector_inst.get_device_id.return_value = "dev-123"
        detector_inst.detect_all_tools.return_value = []
        with patch.object(adm.platform, "system", return_value="Linux"), \
             patch.object(adm.discovery_cache, "acquire_lock", return_value="setup_failed"), \
             patch.object(adm.discovery_cache, "last_lock_error", "EPERM Operation not permitted"), \
             patch.object(adm.discovery_cache, "heartbeat_start", Mock()), \
             patch.object(adm.discovery_cache, "release_lock", Mock()), \
             patch.object(adm, "report_to_sentry", mock_sentry), \
             patch.object(adm, "AIToolsDetector", return_value=detector_inst) as mock_detector, \
             patch.object(adm, "send_scan_event", Mock(return_value=(True, None))), \
             patch.object(adm, "send_discovery_metrics", Mock()), \
             patch.object(adm, "load_pending_reports", return_value=[]), \
             patch.object(adm, "save_failed_reports", Mock()), \
             patch.object(adm, "get_all_users_linux", return_value=[]), \
             patch.object(adm, "get_user_info", return_value={}), \
             patch.object(utils_mod, "_SENTRY_DSN", ""), \
             patch.object(sys, "argv", self.argv):
            try:
                adm.main()
            except SystemExit:
                pass
        return mock_detector

    def test_main_reports_sentry_on_lock_setup_failure(self):
        mock_sentry = Mock()
        mock_detector = self._run_main_setup_failed(mock_sentry)

        # Continued lock-less: the detector was constructed despite setup_failed.
        mock_detector.assert_called_once()
        # The lock-setup failure is the first thing reported, at warning level.
        mock_sentry.assert_called()
        _, kwargs = mock_sentry.call_args_list[0]
        self.assertEqual(kwargs["level"], "warning")
        ctx = kwargs["context"]
        self.assertEqual(ctx["phase"], "acquire_lock")
        self.assertIn("unbound_dir", ctx)
        self.assertTrue(ctx["lock_error"])

    def test_main_no_sentry_on_genuine_contention(self):
        adm = self.adm
        mock_sentry = Mock()
        with patch.object(adm.platform, "system", return_value="Linux"), \
             patch.object(adm.discovery_cache, "acquire_lock", return_value="contended"), \
             patch.object(adm, "report_to_sentry", mock_sentry), \
             patch.object(adm, "AIToolsDetector"), \
             patch.object(sys, "argv", self.argv):
            with self.assertRaises(SystemExit) as cm:
                adm.main()

        self.assertEqual(cm.exception.code, 0)
        mock_sentry.assert_not_called()

    def test_main_sentry_failure_does_not_crash_exit(self):
        # A raising report_to_sentry at the lock block must be swallowed so the
        # scan still continues lock-less rather than aborting the run.
        mock_sentry = Mock(side_effect=RuntimeError("boom"))
        mock_detector = self._run_main_setup_failed(mock_sentry)

        mock_sentry.assert_called()
        mock_detector.assert_called_once()


class TestLockBestEffort(unittest.TestCase):
    """WEB-4662: the single-flight lock is best-effort.

    - "contended" -> exit 0 immediately, no scan.
    - "setup_failed" -> run lock-less: scan still happens, no heartbeat, no release.
    - "acquired" -> heartbeat starts and the lock is released in the finally block.
    """

    def setUp(self):
        import scripts.coding_discovery_tools.ai_tools_discovery as adm
        self.adm = adm
        self.argv = [
            "ai_tools_discovery.py", "--api-key", "X", "--domain", "http://127.0.0.1:1"
        ]

    def test_setup_failed_continues_lockless(self):
        adm = self.adm
        heartbeat = Mock()
        release = Mock()
        with patch.object(utils_mod, "_SENTRY_DSN", ""), \
             patch.object(adm.platform, "system", return_value="Darwin"), \
             patch.object(adm.discovery_cache, "acquire_lock", return_value="setup_failed"), \
             patch.object(adm.discovery_cache, "heartbeat_start", heartbeat), \
             patch.object(adm.discovery_cache, "release_lock", release), \
             patch.object(adm, "AIToolsDetector") as mock_detector, \
             patch.object(adm, "report_to_sentry", Mock()), \
             patch.object(sys, "argv", self.argv):
            try:
                adm.main()
            except SystemExit:
                pass

        # The scan ran lock-less: detector was constructed despite setup_failed.
        mock_detector.assert_called_once()
        # No lock was held, so neither heartbeat nor release should fire.
        heartbeat.assert_not_called()
        release.assert_not_called()

    def test_contended_still_exits_zero(self):
        adm = self.adm
        with patch.object(utils_mod, "_SENTRY_DSN", ""), \
             patch.object(adm.platform, "system", return_value="Darwin"), \
             patch.object(adm.discovery_cache, "acquire_lock", return_value="contended"), \
             patch.object(adm, "AIToolsDetector") as mock_detector, \
             patch.object(adm, "report_to_sentry", Mock()), \
             patch.object(sys, "argv", self.argv):
            with self.assertRaises(SystemExit) as cm:
                adm.main()

        self.assertEqual(cm.exception.code, 0)
        mock_detector.assert_not_called()

    def test_acquired_starts_heartbeat_and_releases(self):
        adm = self.adm
        heartbeat = Mock()
        release = Mock()
        with patch.object(utils_mod, "_SENTRY_DSN", ""), \
             patch.object(adm.platform, "system", return_value="Darwin"), \
             patch.object(adm.discovery_cache, "acquire_lock", return_value="acquired"), \
             patch.object(adm.discovery_cache, "heartbeat_start", heartbeat), \
             patch.object(adm.discovery_cache, "release_lock", release), \
             patch.object(adm, "AIToolsDetector"), \
             patch.object(adm, "report_to_sentry", Mock()), \
             patch.object(sys, "argv", self.argv):
            try:
                adm.main()
            except SystemExit:
                pass

        heartbeat.assert_called_once()
        release.assert_called_once()


class TestCodexProjectRulesNoArgError(unittest.TestCase):
    """Regression: _extract_project_level_rules(Path("/"), ...) must pass
    root_path to should_process_directory(). The old call omitted it and
    raised TypeError: should_process_directory() missing 1 required
    positional argument: 'root_path'."""

    def test_extract_project_level_rules_root_no_typeerror(self):
        import scripts.coding_discovery_tools.macos.codex.codex_rules_extractor as codex_mod
        from scripts.coding_discovery_tools.macos.codex.codex_rules_extractor import (
            MacOSCodexRulesExtractor,
        )

        extractor = MacOSCodexRulesExtractor()
        tmp_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(tmp_dir), True)

        # One real top-level candidate; let should_process_directory run for real
        # against the tmp path. _walk_for_agents_files is a no-op so we don't
        # recurse the filesystem.
        with patch.object(codex_mod, "get_top_level_directories", return_value=[tmp_dir]), \
             patch.object(MacOSCodexRulesExtractor, "_walk_for_agents_files", Mock()):
            try:
                extractor._extract_project_level_rules(Path("/"), {})
            except TypeError as exc:
                self.fail(f"should_process_directory call regressed: {exc}")


class TestSwallowedExtractionReportsToSentry(unittest.TestCase):
    """A swallowed extraction error must report to Sentry at warning level
    (with phase 'extract') and still return [] so the scan continues."""

    def test_extract_failure_reports_warning_and_returns_empty(self):
        import scripts.coding_discovery_tools.ai_tools_discovery as adm

        detector = AIToolsDetector()
        failing = Mock()
        failing.extract_all_codex_rules.side_effect = RuntimeError("boom")
        detector._codex_rules_extractor = failing

        mock_sentry = Mock()
        with patch.object(adm, "report_to_sentry", mock_sentry):
            result = detector.extract_all_codex_rules()

        self.assertEqual(result, [])
        mock_sentry.assert_called_once()
        args, kwargs = mock_sentry.call_args
        self.assertEqual(kwargs.get("level"), "warning")
        # context is passed positionally as the 2nd argument.
        context = args[1]
        self.assertEqual(context.get("phase"), "extract")


class TestDetectErrorReporting(unittest.TestCase):
    """A home the scan cannot read is routine on a multi-user box. It must still
    count as a failure so the tool survives reconciliation, but it is not a defect
    worth an alert."""

    def _run(self, exc):
        import scripts.coding_discovery_tools.ai_tools_discovery as mod
        detector = Mock()
        detector.tool_name = "JetBrains IDEs"
        instance = mod.AIToolsDetector.__new__(mod.AIToolsDetector)
        instance._tool_detectors = [detector]
        failures = set()
        with patch.object(mod, "detect_tool_for_user", side_effect=exc), \
                patch.object(mod, "report_to_sentry") as sentry:
            instance.detect_all_tools(user_home="/Users/other", failures=failures)
        return sentry.called, failures

    def test_permission_error_is_recorded_but_not_alerted(self):
        reported, failures = self._run(PermissionError(13, "Permission denied"))
        self.assertFalse(reported)
        self.assertEqual({"JetBrains IDEs"}, failures)

    def test_other_errors_still_alert(self):
        reported, failures = self._run(RuntimeError("boom"))
        self.assertTrue(reported)
        self.assertEqual({"JetBrains IDEs"}, failures)


class TestNoToolsSentryEvent(unittest.TestCase):
    """main() emits exactly one enriched 'no_tools_found' warning on a zero-tool
    scan (the only signal that distinguishes an enumeration miss from a genuinely
    empty device) and stays silent when any tool is detected."""

    @staticmethod
    def _context_of(call):
        # report_to_sentry is invoked two ways in the codebase: context as the
        # keyword `context=` (the no-tools path) and context positionally as the
        # 2nd arg (extraction/process paths). Read whichever is present.
        args, kwargs = call
        if "context" in kwargs:
            return kwargs["context"]
        return args[1] if len(args) > 1 else {}

    def setUp(self):
        # Module state is per-process, which is per-scan in production but not
        # across tests; without this the event inherits another test's rejections.
        utils_mod.reset_sentry_run_state()

    def _run_main(self, detect_return, mock_sentry):
        import scripts.coding_discovery_tools.ai_tools_discovery as adm

        argv = ["ai_tools_discovery.py", "--api-key", "k", "--domain", "http://127.0.0.1:1"]
        detector_inst = Mock()
        detector_inst.get_device_id.return_value = "dev"
        detector_inst.detect_all_tools.return_value = detect_return
        with patch.object(adm.platform, "system", return_value="Linux"), \
             patch.object(adm.discovery_cache, "acquire_lock", return_value="acquired"), \
             patch.object(adm.discovery_cache, "heartbeat_start", Mock(return_value=threading.Event())), \
             patch.object(adm.discovery_cache, "release_lock", Mock()), \
             patch.object(adm, "AIToolsDetector", return_value=detector_inst), \
             patch.object(adm, "report_to_sentry", mock_sentry), \
             patch.object(adm, "send_scan_event", Mock(return_value=(True, None))), \
             patch.object(adm, "send_discovery_metrics", Mock()), \
             patch.object(adm, "load_pending_reports", return_value=[]), \
             patch.object(adm, "save_failed_reports", Mock()), \
             patch.object(adm, "get_all_users_linux", return_value=[]), \
             patch.object(adm, "get_user_info", return_value="runner"), \
             patch.object(utils_mod, "_SENTRY_DSN", ""), \
             patch.object(sys, "argv", argv):
            detector_inst._set_canonical_vscode_copilot = Mock()
            try:
                adm.main()
            except SystemExit:
                pass

    @unittest.skipUnless(os.name == "posix", "POSIX signal handling")
    def test_fires_on_zero_tool_scan(self):
        mock_sentry = Mock()
        self._run_main([], mock_sentry)

        no_tools_calls = [
            c for c in mock_sentry.call_args_list
            if self._context_of(c).get("phase") == "no_tools_found"
        ]
        self.assertEqual(len(no_tools_calls), 1, "expected exactly one no_tools_found event")

        call = no_tools_calls[0]
        args, kwargs = call
        # Exception is positional, RuntimeError with the fixed message.
        self.assertIsInstance(args[0], RuntimeError)
        self.assertEqual(str(args[0]), "Discovery found no tools")
        self.assertEqual(kwargs.get("level"), "warning")

        ctx = self._context_of(call)
        # Discriminators that separate residue from a binary we found and dropped.
        self.assertIn("config_dirs_age_days", ctx)
        # ...and from a prefix we never got to look under.
        self.assertIn(ctx.get("npm_prefix"), {"resolved", "unresolved", "not_probed"})
        # get_all_users_linux -> [] means enumeration missed every account, so the
        # current-user fallback supplies the single scanned home.
        self.assertEqual(ctx.get("homes_enumerated"), 0)
        self.assertEqual(ctx.get("users_scanned"), 1)
        self.assertIs(ctx.get("used_fallback_user"), True)
        self.assertIn("device_id", ctx)
        self.assertIn("run_id", ctx)
        self.assertIn("duration_ms", ctx)
        # PII guard: no list-valued context (e.g. the raw user list) may leak.
        for key, value in ctx.items():
            self.assertNotIsInstance(value, list, f"context key {key!r} is a list")

    def test_windows_elevation_is_queryable_like_is_root(self):
        """POSIX reports is_root as a tag; the Windows equivalents were context-only,
        so a no-tools scan could not be grouped by whether it saw every profile."""
        import scripts.coding_discovery_tools.utils as u
        for key in ("is_root", "is_elevated", "detect_scope"):
            self.assertIn(key, u._SENTRY_TAG_KEYS)

    def test_admin_state_is_never_invented(self):
        import scripts.coding_discovery_tools.windows_extraction_helpers as weh
        import scripts.coding_discovery_tools.utils as u

        with patch.object(weh, "_running_as_local_system", return_value=False), \
                patch.object(weh, "windows_admin_state", return_value=None):
            self.assertIsNone(u._windows_process_is_elevated())

        with patch("ctypes.windll", create=True) as windll:
            windll.shell32.IsUserAnAdmin.side_effect = OSError("unavailable")
            self.assertIsNone(weh.windows_admin_state())
            self.assertIs(weh.is_running_as_admin(), False)

    def test_elevated_probe_reports_system(self):
        """SYSTEM holds no Administrators-group membership, so the telemetry
        probe must recognise it by SID or an MDM scan reports is_elevated=False."""
        import scripts.coding_discovery_tools.windows_extraction_helpers as weh
        import scripts.coding_discovery_tools.utils as u

        with patch.object(weh, "_running_as_local_system", return_value=True), \
                patch.object(weh, "windows_admin_state", return_value=None):
            self.assertIs(u._windows_process_is_elevated(), True)

    @unittest.skipUnless(os.name == "posix", "POSIX signal handling")
    def test_does_not_fire_when_tools_found(self):
        mock_sentry = Mock()
        self._run_main(
            [{"name": "Claude Code", "version": "1.0", "install_path": "/home/runner/.claude"}],
            mock_sentry,
        )

        no_tools_calls = [
            c for c in mock_sentry.call_args_list
            if self._context_of(c).get("phase") == "no_tools_found"
        ]
        self.assertEqual(no_tools_calls, [], "no_tools_found must not fire when a tool is detected")


class TestNpmPrefixDiagnostics(unittest.TestCase):
    """An npm-global CLI lives under `npm prefix -g`. A scan whose PATH lacks npm
    never looks there, which until now reported the same as looking and finding
    nothing."""

    def setUp(self):
        utils_mod._SENTRY_DSN = ""
        utils_mod.reset_sentry_run_state()
        self.home = Path(tempfile.mkdtemp())

    tearDown = setUp

    def _state(self, npm_output, is_root=False):
        with patch.object(utils_mod, "run_command", return_value=npm_output):
            utils_mod.resolve_npm_global_tool_bin("copilot", self.home, is_root)
        return utils_mod.npm_prefix_state()

    def test_resolved_when_npm_answers(self):
        self.assertEqual("resolved", self._state("/opt/homebrew"))

    def test_unresolved_when_npm_is_not_on_path(self):
        self.assertEqual("unresolved", self._state(None))

    def test_unresolved_when_npm_answers_blank(self):
        self.assertEqual("unresolved", self._state("   "))

    def test_not_probed_on_a_root_scan(self):
        """Root scans skip the probe by design; that is not the same as a failure."""
        self.assertEqual("not_probed", self._state("/opt/homebrew", is_root=True))

    def test_reset_between_runs(self):
        self._state("/opt/homebrew")
        utils_mod.reset_sentry_run_state()
        self.assertEqual("not_probed", utils_mod.npm_prefix_state())

    def test_is_a_queryable_sentry_tag(self):
        self.assertIn("npm_prefix", utils_mod._SENTRY_TAG_KEYS)


class TestRejectedBinaryDiagnostics(unittest.TestCase):
    """A binary found and then not attributed is the one cause a zero-tool event
    could not previously distinguish, because the rejection was silent."""

    def setUp(self):
        utils_mod._SENTRY_DSN = ""
        utils_mod.reset_sentry_run_state()

    tearDown = setUp

    def test_owner_mismatch_is_recorded(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        binary = home / "claude"
        binary.write_text("")
        real_stat = os.stat

        def fake_stat(path, *a, **k):
            if str(path) == str(binary):
                return Mock(st_uid=502)
            if str(path) == str(home):
                return Mock(st_uid=501)
            return real_stat(path, *a, **k)

        with patch.object(utils_mod.os, "stat", side_effect=fake_stat):
            self.assertFalse(utils_mod.machine_global_binary_owned_by_user(binary, home))
        self.assertEqual(
            [(str(binary), "owner_mismatch")], utils_mod.rejected_binaries()
        )

    def test_attributed_binary_is_not_recorded(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        binary = home / "claude"
        binary.write_text("")
        with patch.object(utils_mod.os, "stat", return_value=Mock(st_uid=501)):
            self.assertTrue(utils_mod.machine_global_binary_owned_by_user(binary, home))
        self.assertEqual([], utils_mod.rejected_binaries())

    def test_config_dir_age_reports_the_freshest(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        (home / ".claude").mkdir()
        self.assertEqual(0, utils_mod.newest_tool_config_dir_age_days([home]))

    def test_rejected_tools_carries_basenames_not_paths(self):
        """A full path can carry a username; the context PII guard forbids it.
        The tool name is the diagnostic signal, so report only that."""
        utils_mod.record_rejected_binary("/opt/homebrew/bin/claude", "owner_mismatch")
        utils_mod.record_rejected_binary("/Users/someone/.local/bin/codex", "owner_mismatch")
        field = ",".join(
            sorted({os.path.basename(p) for p, _ in utils_mod.rejected_binaries()})
        )
        self.assertEqual("claude,codex", field)
        self.assertNotIn("someone", field)

    def test_config_dir_age_is_none_without_any_config_dir(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.assertIsNone(utils_mod.newest_tool_config_dir_age_days([Path(tmp.name)]))


class TestWindowsUserPathDiagnostics(unittest.TestCase):
    """A CLI is invoked by name, so its dir is on the user's PATH whatever prefix
    installed it. The candidate list can only name prefixes it knows, so this
    records where to look next when a Windows scan finds nothing."""

    def _tag(self, entries):
        with patch.object(utils_mod.platform, "system", return_value="Windows"), \
             patch("scripts.coding_discovery_tools.windows_extraction_helpers."
                   "registry_user_path_dirs", return_value=entries):
            return utils_mod.windows_user_path_dirs()

    def test_a_long_entry_does_not_hide_the_ones_after_it(self):
        """Truncation skips the over-budget entry; a later short candidate still lands."""
        tag = self._tag(["C:\\" + "x" * utils_mod._PATH_TAG_MAX_CHARS, r"~\scoop\shims"])
        self.assertEqual(r"~\scoop\shims", tag)

    def test_value_is_capped_for_the_tag(self):
        self.assertLessEqual(len(self._tag([f"C:\\dir{i:03}" for i in range(200)])),
                             utils_mod._PATH_TAG_MAX_CHARS)

    def test_empty_off_windows(self):
        with patch.object(utils_mod.platform, "system", return_value="Darwin"):
            self.assertEqual("", utils_mod.windows_user_path_dirs())

    def test_is_a_queryable_sentry_tag(self):
        self.assertIn("user_path_dirs", utils_mod._SENTRY_TAG_KEYS)


class TestWindowsPathProfileResolution(unittest.TestCase):
    """Under SYSTEM, expanding %USERPROFILE% against the scanner resolves to
    systemprofile, so every entry using it fails the directory check and drops the
    prefix this diagnostic exists to find."""

    def setUp(self):
        import scripts.coding_discovery_tools.windows_extraction_helpers as weh
        self.weh = weh

    def test_per_user_vars_resolve_against_the_hive_owner_not_the_scanner(self):
        expanded = self.weh._expand_for_profile(r"%USERPROFILE%\scoop\shims", r"C:\Users\alice")
        self.assertEqual(r"C:\Users\alice\scoop\shims", expanded)

    def test_localappdata_derives_from_the_same_profile(self):
        self.assertEqual(r"C:\Users\alice\AppData\Local\bin",
                         self.weh._expand_for_profile(r"%LOCALAPPDATA%\bin", r"C:\Users\alice"))

    def test_unattributable_profile_var_is_left_unexpanded_not_pointed_at_the_scanner(self):
        self.assertEqual(r"%USERPROFILE%\scoop",
                         self.weh._expand_for_profile(r"%USERPROFILE%\scoop", None))

    def test_machine_vars_still_expand_from_the_process(self):
        with patch.dict(os.environ, {"SOMEMACHINEVAR": r"C:\Tools"}):
            self.assertEqual(r"C:\Tools\bin",
                             self.weh._expand_for_profile(r"%SOMEMACHINEVAR%\bin", r"C:\Users\a"))

    def test_sibling_profile_is_not_treated_as_inside_its_shorter_neighbour(self):
        self.assertFalse(self.weh._under(r"C:\Users\bobby\bin", r"C:\Users\bob"))
        self.assertTrue(self.weh._under(r"C:\Users\bob\bin", r"C:\Users\bob"))

    def test_boundary_check_is_case_insensitive_like_windows(self):
        self.assertTrue(self.weh._under(r"c:\users\BOB\bin", r"C:\Users\bob"))

    def test_dot_segments_cannot_smuggle_another_account_past_redaction(self):
        """Lexically under alice, actually bob: redacting it would emit bob's name."""
        self.assertFalse(self.weh._under(r"C:\Users\alice\..\bob\bin", r"C:\Users\alice"))
        self.assertTrue(self.weh._under(r"C:\Users\alice\foo\..\bin", r"C:\Users\alice"))

    def test_unc_entries_are_rejected_before_any_filesystem_call(self):
        """isdir on a share authenticates this scan's token, Local System under MDM."""
        for hostile in (r"\\attacker\share", "//attacker/share", r"\\?\UNC\attacker\share"):
            self.assertFalse(self.weh._is_local_drive(hostile), hostile)
        self.assertTrue(self.weh._is_local_drive(r"C:\Program Files\nodejs"))

    def test_a_mapped_drive_is_asked_its_type_not_assumed_local(self):
        """Z:\\ looks local but can be a share, so the drive type decides."""
        fake = Mock()
        fake.windll.kernel32.GetDriveTypeW.return_value = self.weh._DRIVE_REMOTE
        with patch.dict("sys.modules", {"ctypes": fake}):
            self.assertFalse(self.weh._is_local_drive(r"Z:\bin"))
        fake.windll.kernel32.GetDriveTypeW.return_value = 3   # DRIVE_FIXED
        with patch.dict("sys.modules", {"ctypes": fake}):
            self.assertTrue(self.weh._is_local_drive(r"C:\bin"))

    def test_only_windows_owned_roots_are_sent_verbatim(self):
        """A path elsewhere can name a customer or project, so it is counted not sent."""
        with patch.dict(os.environ, {"ProgramData": r"C:\ProgramData"}):
            self.assertTrue(self.weh._is_machine_root(r"C:\ProgramData\chocolatey\bin"))
            self.assertFalse(self.weh._is_machine_root(r"D:\Projects\Acquisition-Target\bin"))


if __name__ == "__main__":
    unittest.main()
