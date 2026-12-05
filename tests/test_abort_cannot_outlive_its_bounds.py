"""A run whose cleanup stalls must still end, and must not end anything else.

Every trapped signal and the watchdog funnel into one cleanup path. If that
path blocks, nothing downstream of it runs -- so the bound has to be proven
against a cleanup that really is stalled, not a mocked one. These drive the
shipped ``main()`` with its real handlers installed, and the only thing stood
in for is one collaborator the cleanup calls, which is made to block.

Each run gets its own HOME so it takes its own single-flight lock: the state
dir is derived from ``Path.home()`` at import, and sharing the real one would
both wait on whatever holds it and leave a lock behind for the next run.
"""

import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.coding_discovery_tools.ai_tools_discovery import (  # noqa: E402
    _arm_exit_backstop,
    _disarm_exit_backstop,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

# "armed" is printed from the detector's constructor, which main() reaches only
# after installing its signal handlers -- signalling before that point would hit
# the default action instead of the cleanup path under test.
_DRIVER = """
import sys, time
sys.path.insert(0, {root!r})
import scripts.coding_discovery_tools.ai_tools_discovery as m
# Cleanup calls this before it can reach its exit; blocking here is the stall.
m.report_to_sentry = lambda *a, **k: time.sleep(600)
m.ABORT_BACKSTOP_SECONDS = {backstop}
if {hide_alarm}:
    del m.signal.alarm          # forces the timer fallback Windows relies on
_Detector = m.AIToolsDetector
class _Armed(_Detector):
    def __init__(self, *a, **k):
        print("armed", flush=True)
        super().__init__(*a, **k)
m.AIToolsDetector = _Armed
sys.argv = ["ai_tools_discovery", "--api-key", "k", "--domain", "http://127.0.0.1:9"]
m.main()
"""


@unittest.skipIf(os.name == "nt",
                 "Windows has no in-process SIGTERM: send_signal terminates outright")
class ARunWhoseCleanupStalled(unittest.TestCase):

    def _start(self, backstop, hide_alarm=False):
        home = tempfile.mkdtemp(prefix="abort-bounds-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        proc = subprocess.Popen(
            [sys.executable, "-c", _DRIVER.format(
                root=str(REPO_ROOT), backstop=backstop, hide_alarm=bool(hide_alarm))],
            cwd=str(REPO_ROOT), env=dict(os.environ, HOME=home, USERPROFILE=home),
            text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(self._reap, proc)
        # Bounded: a child that stalls before arming must fail, not hang the suite.
        ready, _, _ = select.select([proc.stdout], [], [], 120)
        self.assertTrue(ready, "the driver never reached the handler-installed state")
        self.assertEqual("armed\n", proc.stdout.readline())
        return proc

    @staticmethod
    def _reap(proc):
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        proc.stdout.close()

    def _assert_ends(self, proc, why):
        try:
            proc.wait(timeout=90)
        except subprocess.TimeoutExpired:
            self.fail(why)

    def test_one_signal_cannot_outlive_the_budget(self):
        proc = self._start(backstop=5)
        proc.send_signal(signal.SIGTERM)
        self._assert_ends(proc, "the budget did not end a run whose cleanup stalled")

    def test_repeated_signals_cannot_outlive_the_budget(self):
        """A repeat request must not extend the bound or restart cleanup."""
        proc = self._start(backstop=5)
        proc.send_signal(signal.SIGTERM)
        proc.send_signal(signal.SIGTERM)
        proc.send_signal(signal.SIGTERM)
        self._assert_ends(proc, "repeated signals outlived the budget")

    def test_the_timer_fallback_also_ends_it(self):
        """Cover the only backstop a platform without alarm gets."""
        proc = self._start(backstop=5, hide_alarm=True)
        proc.send_signal(signal.SIGTERM)
        self._assert_ends(proc, "the timer fallback did not end a stalled cleanup")


class TheBackstopLeavesNothingArmed(unittest.TestCase):
    """Disarming matters as much as arming: a pending backstop kills whatever
    carries on instead of exiting, which on a test runner is the runner."""

    def tearDown(self):
        _disarm_exit_backstop()

    @unittest.skipUnless(hasattr(signal, "alarm"), "no alarm on this platform")
    def test_disarming_clears_a_pending_alarm(self):
        _arm_exit_backstop(60)
        _disarm_exit_backstop()
        self.assertEqual(0, signal.alarm(0), "an alarm was left pending")

    def test_disarming_cancels_the_timer_fallback(self):
        from scripts.coding_discovery_tools import ai_tools_discovery as m
        real_alarm = getattr(signal, "alarm", None)
        if real_alarm is not None:
            del signal.alarm
        try:
            _arm_exit_backstop(60)
            timer = m._exit_backstop[0]
            self.assertIsNotNone(timer, "the fallback timer was never armed")
            _disarm_exit_backstop()
            # cancel() releases the wait; the thread then winds down on its own.
            timer.join(10)
            self.assertFalse(timer.is_alive(), "the fallback timer was left running")
            self.assertIsNone(m._exit_backstop[0], "the cancelled timer was kept")
        finally:
            if real_alarm is not None:
                signal.alarm = real_alarm

    def test_a_zero_budget_does_not_disable_the_backstop(self):
        """Zero cancels an alarm, so it must not be passed through as one."""
        _arm_exit_backstop(0)
        if hasattr(signal, "alarm"):
            self.assertGreater(signal.alarm(0), 0, "a zero budget disarmed the backstop")


if __name__ == "__main__":
    unittest.main()
