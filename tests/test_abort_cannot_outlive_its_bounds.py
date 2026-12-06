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

import io
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.coding_discovery_tools.ai_tools_discovery import (  # noqa: E402
    _arm_exit_backstop,
    _backstop_seconds,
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
def _stall(exc=None, context=None, **k):
    # Only the abort's own report stalls. The run calls this from ~50 other
    # places, and blocking one of those would both print the barrier early and
    # wedge the child for reasons that have nothing to do with the abort.
    if not (isinstance(context, dict) and context.get("phase") == "abort"):
        return None
    print("cleanup", flush=True)   # the first abort is in its cleanup from here
    time.sleep(600)
m.report_to_sentry = _stall
m.ABORT_BACKSTOP_SECONDS = {backstop}
if {hide_alarm}:
    del m.signal.alarm          # forces the timer fallback Windows relies on
if {ignore_alarm}:
    # Set but inert, as an inherited disposition leaves it: the alarm fires and
    # nothing happens.
    m.signal.signal(m.signal.SIGALRM, m.signal.SIG_IGN)
if {block_alarm}:
    # Deliverable to nobody, but still reading as the default action.
    m.signal.pthread_sigmask(m.signal.SIG_BLOCK, [m.signal.SIGALRM])
if {stall_log}:
    # Stall in the one statement between the abort claiming the run and its lock
    # release -- the only window where a repeat request's exit can get ahead of
    # that release and strand the lock.
    _real_logger = m.logger
    class _StallsInTheAbortLog(object):
        def __getattr__(self, name):
            return getattr(_real_logger, name)
        def error(self, msg, *a, **k):
            _real_logger.error(msg, *a, **k)
            if "cleaning up and exiting" in str(msg):
                print("in-the-window", flush=True)
                time.sleep(600)
    m.logger = _StallsInTheAbortLog()
if {no_threads}:
    # Thread exhaustion, for the bound's timer only: the watchdog's start() is
    # not guarded in main(), so failing that one would crash before the handlers.
    _Timer = m.threading.Timer
    class _OutOfThreads(_Timer):
        def start(self):
            if self.interval == {backstop}:
                raise RuntimeError("can't start new thread")
            return _Timer.start(self)
    m.threading.Timer = _OutOfThreads
_Detector = m.AIToolsDetector
class _Armed(_Detector):
    def __init__(self, *a, **k):
        # Written from here, not before main(): acquiring the lock can relocate
        # it, and by this point that has settled.
        with open({lock_out!r}, "w") as f:
            f.write(str(m.discovery_cache.LOCK_PATH))
        print("armed", flush=True)
        super().__init__(*a, **k)
m.AIToolsDetector = _Armed
sys.argv = ["ai_tools_discovery", "--api-key", "k", "--domain", "http://127.0.0.1:9"]
m.main()
"""


@unittest.skipIf(os.name == "nt",
                 "Windows has no in-process SIGTERM: send_signal terminates outright")
class ARunWhoseCleanupStalled(unittest.TestCase):

    def _start(self, backstop, hide_alarm=False, no_threads=False,
               ignore_alarm=False, block_alarm=False, stall_log=False):
        self._budget, self._asked_at = backstop, None
        home = tempfile.mkdtemp(prefix="abort-bounds-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        self._home = home
        self._lock_path_file = os.path.join(home, "where-the-lock-is")
        # Kept, not discarded: how the run ended is read from it, not just inferred
        # from the exit code.
        self._stderr_path = os.path.join(home, "stderr.log")
        errors = io.open(self._stderr_path, "wb")
        self.addCleanup(errors.close)
        proc = subprocess.Popen(
            [sys.executable, "-c", _DRIVER.format(
                root=str(REPO_ROOT), backstop=backstop, hide_alarm=bool(hide_alarm),
                no_threads=bool(no_threads), ignore_alarm=bool(ignore_alarm),
                block_alarm=bool(block_alarm), stall_log=bool(stall_log),
                lock_out=self._lock_path_file)],
            cwd=str(REPO_ROOT), env=dict(os.environ, HOME=home, USERPROFILE=home,
                     AI_DISCOVERY_SENTRY_DSN=""),
            text=True, stdout=subprocess.PIPE, stderr=errors,
        )
        self.addCleanup(self._reap, proc)
        # Bounded: a child that stalls before arming must fail, not hang the suite.
        ready, _, _ = select.select([proc.stdout], [], [], 120)
        self.assertTrue(ready, "the driver never reached the handler-installed state")
        self.assertEqual("armed\n", proc.stdout.readline())
        return proc

    def _wait_until_cleanup_has_started(self, proc):
        """Standard signals are not queued: two sent back to back can collapse
        into one handler call, and then a repeat-signal test never re-enters the
        abort it exists to test. Waiting for the first abort to reach its cleanup
        makes the second request a real second request."""
        self._wait_for(proc, "cleanup", "the first abort never reached its cleanup")

    def _wait_for(self, proc, token, why):
        ready, _, _ = select.select([proc.stdout], [], [], 60)
        self.assertTrue(ready, why)
        self.assertEqual(token + "\n", proc.stdout.readline(), why)

    _ACQUIRE = (
        "import sys; sys.path.insert(0, {root!r});"
        " import scripts.coding_discovery_tools.cache as c;"
        " c.acquire_lock(); print(c.last_lock_outcome)"
    )

    def _what_the_next_run_makes_of_the_lock(self):
        """Runs the real acquire in a fresh process on the same HOME, so the
        answer comes from the shipped lock code rather than from this test's
        reading of it."""
        out = subprocess.check_output(
            [sys.executable, "-c", self._ACQUIRE.format(root=str(REPO_ROOT))],
            cwd=str(REPO_ROOT), text=True,
            env=dict(os.environ, HOME=self._home, USERPROFILE=self._home),
        )
        return out.strip().splitlines()[-1]

    def _lock_path(self):
        with io.open(self._lock_path_file, encoding="utf-8") as f:
            return f.read().strip()

    @staticmethod
    def _reap(proc):
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        proc.stdout.close()

    # How the bound ends a run, which has to be asserted and not just the fact
    # that it ended: a child that crashed would also "end". Both halves are armed
    # together and either can win -- measured: the alarm on one macOS runner, the
    # timer on two others -- so the code alone cannot say which, and it cannot
    # separate the timer's os._exit(1) from Python's own exit 1 on a traceback.
    # The log line and the absence of a traceback do both.
    KILLED_BY_THE_ALARM = -getattr(signal, "SIGALRM", 14)
    EXITED_VIA_THE_TIMER = 1
    CLEANUP_RAN = "cleaning up and exiting"

    # Room for process teardown and a loaded runner. Generous, but far inside the
    # bare "it ended eventually" the wait below would otherwise be asserting.
    BUDGET_GRACE_SECONDS = 25

    def _ask_to_terminate(self, proc):
        """Sends the signal and starts the clock, so the budget can be asserted
        from when the exit was first asked for rather than from the run's start."""
        if self._asked_at is None:
            self._asked_at = time.monotonic()
        proc.send_signal(signal.SIGTERM)

    def _assert_ends(self, proc, why, expected=None):
        try:
            proc.wait(timeout=90)
        except subprocess.TimeoutExpired:
            self.fail(why)
        took = time.monotonic() - self._asked_at
        self.assertLessEqual(took, self._budget + self.BUDGET_GRACE_SECONDS,
                             f"ended after {took:.1f}s on a {self._budget}s budget,"
                             " so it ended eventually rather than to the budget")
        allowed = ((self.KILLED_BY_THE_ALARM, self.EXITED_VIA_THE_TIMER)
                   if expected is None else (expected,))
        errors = self._stderr()
        self.assertIn(proc.returncode, allowed,
                      f"the run ended with {proc.returncode}, not by the bound"
                      " under test, so this proves nothing about it")
        self.assertNotIn("Traceback", errors,
                         "the run crashed rather than being ended by its bound")
        self.assertIn(self.CLEANUP_RAN, errors,
                      "the signal hit the default action, not the cleanup path")

    def _stderr(self):
        with io.open(self._stderr_path, encoding="utf-8", errors="replace") as f:
            return f.read()

    def test_one_signal_cannot_outlive_the_budget(self):
        proc = self._start(backstop=5)
        self._ask_to_terminate(proc)
        self._assert_ends(proc, "the budget did not end a run whose cleanup stalled")

    def test_repeated_signals_cannot_outlive_the_budget(self):
        """A repeat request must not extend the bound or restart cleanup."""
        proc = self._start(backstop=5)
        self._ask_to_terminate(proc)
        self._wait_until_cleanup_has_started(proc)
        for _ in range(2):
            self._ask_to_terminate(proc)
        self._assert_ends(proc, "repeated signals outlived the budget")

    def test_a_repeat_signal_does_not_cut_cleanup_short(self):
        """Cleanup owes the backend a failed report, and the bound already
        guarantees the exit -- so a repeat request must leave it running rather
        than exiting on the spot and killing the in-flight report."""
        proc = self._start(backstop=25)
        self._ask_to_terminate(proc)
        self._wait_until_cleanup_has_started(proc)
        self._ask_to_terminate(proc)
        with self.assertRaises(subprocess.TimeoutExpired,
                               msg="a repeat signal exited instead of letting cleanup run"):
            proc.wait(timeout=4)
        self._assert_ends(proc, "the budget did not end it after the repeat signal")

    def test_a_repeat_request_ends_it_when_no_bound_could_be_armed(self):
        """Dropping a repeat request is only safe while a bound holds the exit.
        With no alarm on the platform and no thread to be had -- thread
        exhaustion being a plausible reason the run stalled in the first place --
        nothing holds it, and then the repeat request is the only thing left that
        can end the run. Dropping it there would leave the run harder to kill
        than before any of this."""
        proc = self._start(backstop=5, hide_alarm=True, no_threads=True)
        self._ask_to_terminate(proc)
        self._wait_until_cleanup_has_started(proc)
        self._ask_to_terminate(proc)

        self._assert_ends(proc, "nothing was armed and the repeat request was"
                                " dropped anyway, so the run could not be ended",
                          expected=self.EXITED_VIA_THE_TIMER)

    def test_the_repeat_request_exit_leaves_another_run_s_lock_alone(self):
        """The exit must not clear the lock on its way out. A stall can last
        days, by which time the stale path has let another run take the lock --
        and the release is an unconditional unlink with no check that the lock
        is still ours, so clearing it here would delete a live run's lock and
        let the run after that start a second concurrent scan."""
        proc = self._start(backstop=5, hide_alarm=True, no_threads=True,
                           stall_log=True)
        self._ask_to_terminate(proc)
        self._wait_for(proc, "in-the-window",
                       "the first abort never reached the window before its release")
        lock = Path(self._lock_path())
        # The other run, which this process stands in for: a live PID, and not
        # the child's.
        lock.write_text("%d 2026-01-01T00:00:00Z\n" % os.getpid())

        self._ask_to_terminate(proc)
        self._assert_ends(proc, "the repeat request did not end the stalled run",
                          expected=self.EXITED_VIA_THE_TIMER)
        self.assertTrue(lock.exists(),
                        "the exiting run deleted a lock it no longer owned, so"
                        " the next run can start a second concurrent scan")
        self.assertIn(str(os.getpid()), lock.read_text(),
                      "the exiting run overwrote another run's lock")

    def test_the_lock_left_by_the_exit_does_not_block_the_next_run(self):
        """Why leaving it is safe. The exit skips cleanup, so the lock stays on
        disk with this run's PID in it -- but the next run reads that PID, finds
        it dead and steals the lock at once rather than waiting out the stale
        window. The heartbeat's fresh mtime does not keep it alive: the PID
        answers first."""
        proc = self._start(backstop=5, hide_alarm=True, no_threads=True,
                           stall_log=True)
        self._ask_to_terminate(proc)
        self._wait_for(proc, "in-the-window",
                       "the first abort never reached the window before its release")
        lock = Path(self._lock_path())

        self._ask_to_terminate(proc)
        self._assert_ends(proc, "the repeat request did not end the stalled run",
                          expected=self.EXITED_VIA_THE_TIMER)
        self.assertTrue(lock.exists(),
                        "the run cleared the lock, so this says nothing about"
                        " what a left-behind one costs")
        self.assertEqual("stolen_dead_pid", self._what_the_next_run_makes_of_the_lock(),
                         "the next run did not take the lock straight from the"
                         " dead owner, so the exit does have to clear it")

    def test_an_alarm_that_cannot_fire_does_not_count_as_a_bound(self):
        """The combination the two halves exist to cover for each other, both
        failing at once: the alarm is set but inert, as an inherited SIG_IGN
        leaves it, and no thread can be had for the timer. Counting the alarm
        merely because it was accepted would drop every later request and leave
        the run running indefinitely."""
        proc = self._start(backstop=5, no_threads=True, ignore_alarm=True)
        self._ask_to_terminate(proc)
        self._wait_until_cleanup_has_started(proc)
        self._ask_to_terminate(proc)

        self._assert_ends(proc, "an alarm that cannot fire was counted as a bound,"
                                " so the run could not be ended",
                          expected=self.EXITED_VIA_THE_TIMER)

    def test_a_blocked_alarm_does_not_count_as_a_bound(self):
        """A blocked alarm still reads as the default action, so checking the
        disposition alone is not enough -- and a mask is inherited, so a run can
        start with one already in place. With the timer unable to start too,
        nothing holds the exit and the repeat request has to be honoured."""
        proc = self._start(backstop=5, no_threads=True, block_alarm=True)
        self._ask_to_terminate(proc)
        self._wait_until_cleanup_has_started(proc)
        self._ask_to_terminate(proc)

        self._assert_ends(proc, "an alarm that cannot be delivered was counted as"
                                " a bound, so the run could not be ended",
                          expected=self.EXITED_VIA_THE_TIMER)

    def test_the_timer_fallback_also_ends_it(self):
        """Cover the only backstop a platform without alarm gets."""
        proc = self._start(backstop=5, hide_alarm=True)
        self._ask_to_terminate(proc)
        self._assert_ends(proc, "the timer fallback did not end a stalled cleanup",
                          expected=self.EXITED_VIA_THE_TIMER)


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

    def test_disarming_cancels_the_timer(self):
        from scripts.coding_discovery_tools import ai_tools_discovery as m
        _arm_exit_backstop(60)
        timer = m._exit_backstop[0]
        self.assertIsNotNone(timer, "the timer was never armed")
        _disarm_exit_backstop()
        # cancel() releases the wait; the thread then winds down on its own.
        timer.join(10)
        self.assertFalse(timer.is_alive(), "the timer was left running")
        self.assertIsNone(m._exit_backstop[0], "the cancelled timer was kept")

    def test_arming_again_does_not_leave_the_first_timer_running(self):
        """The slot is module-wide while the abort's flags are per-run, so a
        replaced timer would otherwise outlive every disarm and fire os._exit(1)
        with no run left to own it."""
        from scripts.coding_discovery_tools import ai_tools_discovery as m
        _arm_exit_backstop(60)
        first = m._exit_backstop[0]
        self.assertIsNotNone(first, "nothing was armed")

        _arm_exit_backstop(60)

        first.join(10)
        self.assertFalse(first.is_alive(), "the replaced timer was left running")
        self.assertIsNot(first, m._exit_backstop[0], "the slot was not replaced")

    def test_a_budget_is_never_short_enough_to_disable_the_backstop(self):
        """Zero cancels an alarm and fires a timer at once, so it cannot pass
        through. Asserted on the clamp rather than by arming one: a real alarm
        here would be a process-killer racing the runner."""
        for given in (0, -1, 0.4, None, "x"):
            self.assertGreaterEqual(_backstop_seconds(given), 1, f"{given!r} disarmed it")


class TheRealEntrypointIsBoundToo(unittest.TestCase):
    """The tests above drive main() through a -c harness so they can inject a
    stall. This one goes through the front door a device actually runs, with
    nothing injected, so the handlers being installed at all is what it proves."""

    # Logged immediately after main() installs its handlers, and the only safe
    # barrier here: the single-flight lock is taken well before them, so waiting
    # on the lock file would signal a run that still has the default disposition.
    HANDLERS_INSTALLED = "Scan run_id:"

    @unittest.skipIf(os.name == "nt",
                     "Windows has no in-process SIGTERM: send_signal terminates outright")
    def test_a_sigterm_reaches_the_cleanup_path_through_the_module_entrypoint(self):
        home = tempfile.mkdtemp(prefix="abort-entry-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        # A real run logs far more than a pipe holds, and nothing reads the pipe
        # once the barrier is seen -- a full buffer would wedge the child and be
        # misread as the product failing to exit. A file cannot fill.
        log = os.path.join(home, "stderr.log")
        sink = io.open(log, "wb")
        self.addCleanup(sink.close)
        proc = subprocess.Popen(
            [sys.executable, "-m", "scripts.coding_discovery_tools.ai_tools_discovery",
             "--api-key", "k", "--domain", "http://127.0.0.1:9"],
            cwd=str(REPO_ROOT), env=dict(os.environ, HOME=home, USERPROFILE=home,
                     AI_DISCOVERY_SENTRY_DSN=""),
            text=True, stdout=subprocess.DEVNULL, stderr=sink,
        )
        self.addCleanup(self._reap, proc)

        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            with io.open(log, encoding="utf-8", errors="replace") as f:
                if self.HANDLERS_INSTALLED in f.read():
                    break
            if proc.poll() is not None:
                self.fail("the run ended before it had installed its handlers")
            time.sleep(0.5)
        else:
            self.fail("the run never reached the handler-installed state")

        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=90)
        except subprocess.TimeoutExpired:
            self.fail("a signal to the real entrypoint did not end the run")
        # The handler cleans up and exits 1. Killed by the default action instead
        # (-SIGTERM) would mean the run was signalled before it trapped anything,
        # so the barrier above is wrong rather than the product.
        self.assertEqual(1, proc.returncode,
                         f"ended with {proc.returncode}: the cleanup path never ran")

    @staticmethod
    def _reap(proc):
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)


class TheBoundOwnsOneSlotPerProcess(unittest.TestCase):
    """A process has exactly one alarm, and this suite has another user of it
    (test_claudeai_connector_extraction bounds a read the same way). Arming
    replaces what was pending instead of stacking, so the two must never be
    live at once. Pinned so a future second user shows up as a failure here
    rather than as someone's timeout quietly never arriving."""

    def tearDown(self):
        _disarm_exit_backstop()

    @unittest.skipUnless(hasattr(signal, "alarm"), "no alarm on this platform")
    def test_arming_takes_over_an_alarm_that_was_already_pending(self):
        signal.alarm(45)                      # stands in for the other user
        self.addCleanup(signal.alarm, 0)
        _arm_exit_backstop(90)

        self.assertGreater(signal.alarm(0), 45,
                           "the pending alarm survived, so the bound never armed")


if __name__ == "__main__":
    unittest.main()
