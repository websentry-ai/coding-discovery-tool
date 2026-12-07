"""A lock that was published but never stamped must not hold the next run off.

``acquire_lock()`` creates the lock file with ``O_EXCL`` and writes the owner
PID as a second step. A process killed between the two leaves a 0-byte lock:
there is no PID to probe, so liveness cannot be decided, and believing its
mtime for the full stale window costs the next run 15 minutes on a lock nobody
holds. These pin the short grace that replaces that, and that nothing else
about the lock's behaviour moved.

Seams:
  - TheUnstampedLock: discovery_cache directly, with the whole state dir
    relocated into a throwaway one -- the decision under test is one function's.
  - ALockThatCannotBeParsedNeverCrashesTheRun: reading it must not throw, since
    the throw would outlive the run and take every later one with it.
  - TwoRunsStealingTheSameLock: exactly one comes away holding it, and the
    loser never falls back to scanning lock-less.
  - ARunPausedBeforeItsStamp: one robbed while suspended notices and backs off.
  - TheWriteFailureCleanup: removes its own ghost, never another run's lock.
  - ALockWeCannotReadIsNotUnstamped: a lock whose bytes we cannot see is not a
    lock without an owner, and must keep the long window.
  - AStampedLockIsUnchanged: the same function on the cases that already worked,
    so the grace cannot quietly become the answer for all of them.
  - TheRealRunIsNotTurnedAway: the shipped CLI against an aged unstamped lock in
    a throwaway HOME, which is how a device actually meets one.
"""

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import scripts.coding_discovery_tools.cache as discovery_cache  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent


class _LockInAThrowawayDir(unittest.TestCase):

    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="unstamped-lock-")
        self.addCleanup(self._cleanup)
        self.lock = Path(self._dir) / "discovery.lock"
        # All four, not just LOCK_PATH: acquire_lock() calls _ensure_state_dir(),
        # which re-resolves the three globals from _HOME_STATE_DIR and would
        # otherwise drag the test back onto the real state dir mid-call -- and
        # then really take the developer's own lock.
        for name, value in (("_HOME_STATE_DIR", Path(self._dir)),
                            ("UNBOUND_DIR", Path(self._dir)),
                            ("CACHE_PATH", Path(self._dir) / discovery_cache._CACHE_FILENAME),
                            ("LOCK_PATH", self.lock)):
            patcher = patch.object(discovery_cache, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _cleanup(self):
        import shutil
        shutil.rmtree(self._dir, ignore_errors=True)

    def _write_lock(self, body, age_seconds=0):
        self.lock.write_text(body)
        if age_seconds:
            when = time.time() - age_seconds
            os.utime(self.lock, (when, when))


class TheUnstampedLock(_LockInAThrowawayDir):

    def test_a_just_published_one_is_still_believed(self):
        """The gap it comes from is microseconds wide, so a brand-new unstamped
        lock is far more likely to be an owner mid-create than a corpse. Stealing
        that would start a second concurrent scan."""
        self._write_lock("")
        self.assertTrue(discovery_cache._lock_is_live(),
                        "a lock being created right now was treated as dead,"
                        " which lets a second scan start alongside its owner")

    def test_one_past_the_grace_is_dead_and_not_merely_stale(self):
        """The symptom this fixes: nobody holds it, nothing can prove that from
        the file, and the next run used to wait out the whole stale window."""
        self._write_lock("", age_seconds=discovery_cache.UNSTAMPED_LOCK_GRACE_SECONDS + 30)
        self.assertFalse(discovery_cache._lock_is_live(),
                         "a lock nobody owns held the next run off, and it would"
                         " have gone on doing so for the full stale window")

    def test_the_next_run_takes_it(self):
        """End of the same path, through the real acquire: the run gets in."""
        self._write_lock("", age_seconds=discovery_cache.UNSTAMPED_LOCK_GRACE_SECONDS + 30)
        self.assertEqual("acquired", discovery_cache.acquire_lock())
        self.assertIn(str(os.getpid()), self.lock.read_text(),
                      "the lock was taken but not stamped with the new owner")

    def test_garbage_in_place_of_a_pid_is_treated_the_same_way(self):
        """A truncated or clobbered lock reads as no PID just as an empty one
        does, and deserves the same answer rather than the long window."""
        self._write_lock("not-a-pid\n",
                         age_seconds=discovery_cache.UNSTAMPED_LOCK_GRACE_SECONDS + 30)
        self.assertFalse(discovery_cache._lock_is_live(),
                         "a lock with an unreadable PID held the next run off")


class ALockThatCannotBeParsedNeverCrashesTheRun(_LockInAThrowawayDir):
    """Reading the lock happens in acquire_lock(), which runs OUTSIDE main()'s
    try block and BEFORE the unlink that would clear a bad lock. So a throw in
    here does not just fail one run: the lock survives it and every later run
    dies the same way, with no scan and nothing to clean it up."""

    def test_bytes_that_are_not_text_are_treated_as_having_no_owner(self):
        """UnicodeDecodeError is a ValueError, not an OSError."""
        self.lock.write_bytes(b"\xff\xfe\x00 not utf-8 at all\n")
        when = time.time() - (discovery_cache.UNSTAMPED_LOCK_GRACE_SECONDS + 120)
        os.utime(self.lock, (when, when))

        self.assertFalse(discovery_cache._lock_is_live(),
                         "a corrupt lock was believed instead of being recovered")
        self.assertEqual("acquired", discovery_cache.acquire_lock(),
                         "the next run could not take over a corrupt lock")

    def test_a_pid_too_large_for_the_platform_is_not_alive(self):
        """POSIX raises OverflowError from os.kill(); Windows does something
        worse and truncates to a DWORD, so the same number would ask about an
        unrelated live process."""
        self._write_lock("4294967296000 2026-01-01T00:00:00Z\n")

        self.assertFalse(discovery_cache._lock_is_live(),
                         "a lock naming an impossible PID was treated as held")
        self.assertEqual("acquired", discovery_cache.acquire_lock(),
                         "the next run could not take over that lock")

    def test_an_impossible_pid_never_reaches_the_platform_probe(self):
        """Where it has to be caught, and the only assertion that means the same
        on every OS: the truncation that makes this dangerous happens inside the
        Windows probe, so the number must not get that far."""
        for probe in ("_pid_alive", "_pid_alive_windows"):
            with patch.object(discovery_cache, probe,
                              side_effect=AssertionError(f"{probe} was asked about it")):
                self.assertIs(False, discovery_cache._owner_alive(2 ** 32),
                              "an out-of-range PID was handed to the platform probe,"
                              " where Windows would truncate it onto a live process")


class TwoRunsStealingTheSameLock(_LockInAThrowawayDir):
    """A grace this short makes it ordinary for two runs to judge one lock
    abandoned at once. The loser must not mistake the winner's unlink for a
    broken state dir, because main() answers setup_failed by scanning lock-less.
    Not covered, and not fixed: a winner that has already re-created the lock
    before the loser's unlink. Closing that needs a kernel-held lock."""

    def _the_other_run_steals_it_first(self):
        """Lands the winner's unlink in the one window that matters: after this
        run has decided to steal, before its own unlink. acquire_lock() re-checks
        that the lock exists once it has judged it stale, so removing it any
        earlier skips the steal path and tests nothing. The "stealing" log line
        is emitted exactly in that window."""
        real_info = discovery_cache.logger.info

        def winner_unlinks_now(msg, *a, **k):
            if str(msg).startswith("stealing") and self.lock.exists():
                self.lock.unlink()
            return real_info(msg, *a, **k)
        return patch.object(discovery_cache.logger, "info", winner_unlinks_now)

    def test_the_loser_does_not_fall_back_to_a_lock_less_scan(self):
        self._write_lock("", age_seconds=discovery_cache.UNSTAMPED_LOCK_GRACE_SECONDS + 30)
        with self._the_other_run_steals_it_first():
            outcome = discovery_cache.acquire_lock()
        self.assertNotEqual("setup_failed", outcome,
                            "the run read another run's steal as a broken state"
                            " dir, and main() would now scan with no lock at all")
        self.assertEqual("acquired", outcome)

    def test_the_loser_backs_off_once_the_winner_holds_it(self):
        """The other order: the winner has already stamped a fresh lock by the
        time the loser gets to create its own, so O_EXCL settles it."""
        self._write_lock("", age_seconds=discovery_cache.UNSTAMPED_LOCK_GRACE_SECONDS + 30)
        real_open = os.open

        def winner_creates_first(path, flags, *a, **k):
            if str(path) == str(self.lock) and flags & os.O_EXCL and not self.lock.exists():
                self.lock.write_text(f"{os.getpid()} 2026-01-01T00:00:00Z\n")
            return real_open(path, flags, *a, **k)

        with self._the_other_run_steals_it_first(), \
                patch.object(discovery_cache.os, "open", winner_creates_first):
            outcome = discovery_cache.acquire_lock()
        self.assertEqual("contended", outcome,
                         "two runs both came away holding the lock")


@unittest.skipIf(os.name == "nt", "Windows will not delete a file another handle "
                 "has open, so the lock cannot be taken from a run mid-stamp there")
class ARunPausedBeforeItsStamp(_LockInAThrowawayDir):
    """The cost of the short grace: a run suspended between the create and the
    stamp -- laptop sleep, SIGSTOP, a paused VM -- can have its lock judged
    abandoned and taken. When it wakes, its stamp lands in a file that is no
    longer the lock, so it must notice and back off."""

    def test_it_backs_off_when_the_lock_was_taken_while_it_slept(self):
        real_write = os.write
        mine = str(os.getpid()).encode()
        robbed = []

        def taken_while_asleep(fd, data):
            if not robbed and mine in data:
                robbed.append(True)
                self.lock.unlink()                       # judged abandoned...
                self.lock.write_text("999999 2026-01-01T00:00:00Z\n")  # ...and taken
            return real_write(fd, data)

        with patch.object(discovery_cache.os, "write", taken_while_asleep):
            outcome = discovery_cache.acquire_lock()

        self.assertTrue(robbed, "the stamp was never written, so nothing was tested")
        self.assertEqual("contended", outcome,
                         "a run robbed while paused claimed the lock anyway, and"
                         " would scan beside the run that took it")
        self.assertIn("999999", self.lock.read_text(),
                      "the paused run disturbed the lock that replaced its own")


class TheWriteFailureCleanup(_LockInAThrowawayDir):
    """A failed stamp removes the file it created, so the next run is not
    turned away by a ghost -- but only while that file is still the lock."""

    def test_it_removes_its_own_unstamped_file(self):
        with patch.object(discovery_cache.os, "write", side_effect=OSError("ENOSPC")):
            self.assertEqual("setup_failed", discovery_cache.acquire_lock())
        self.assertFalse(self.lock.exists(), "a failed stamp left a ghost lock behind")

    @unittest.skipIf(os.name == "nt", "Windows will not delete a file another handle "
                     "has open, so the lock cannot be taken from a run mid-stamp there")
    def test_it_leaves_alone_a_lock_another_run_has_taken(self):
        def robbed_then_the_write_fails(fd, data):
            self.lock.unlink()
            self.lock.write_text("999999 2026-01-01T00:00:00Z\n")
            raise OSError("EIO")

        with patch.object(discovery_cache.os, "write", robbed_then_the_write_fails):
            self.assertEqual("setup_failed", discovery_cache.acquire_lock())
        self.assertTrue(self.lock.exists(), "the cleanup deleted another run's live lock")
        self.assertIn("999999", self.lock.read_text())


class ALockWeCannotReadIsNotUnstamped(_LockInAThrowawayDir):
    """The grace is for a lock that HAS no owner PID, not for one we are merely
    unable to read. Locks are created 0600, and the state dir deliberately
    supports a shared home, so a lock belonging to another UID reads as
    unreadable while its owner is perfectly alive. Stealing that would start the
    second concurrent scan the lock exists to prevent."""

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0,
                     "root reads any mode, so the lock would never look unreadable")
    def test_it_keeps_the_full_window(self):
        self._write_lock(f"{os.getpid()} 2026-01-01T00:00:00Z\n",
                         age_seconds=discovery_cache.UNSTAMPED_LOCK_GRACE_SECONDS + 120)
        os.chmod(self.lock, 0)
        self.addCleanup(os.chmod, self.lock, 0o600)
        self.assertTrue(discovery_cache._lock_is_live(),
                        "a lock we simply could not read was treated as having no"
                        " owner, so a live owner's lock would be stolen from under it")

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0,
                     "root reads any mode, so the lock would never look unreadable")
    def test_it_is_still_stealable_once_the_heartbeat_dies(self):
        """It stays on the usual stale path rather than the short grace, so it
        is still recovered once its owner stops heartbeating."""
        self._write_lock(f"{os.getpid()} 2026-01-01T00:00:00Z\n",
                         age_seconds=discovery_cache.STALE_LOCK_SECONDS + 60)
        os.chmod(self.lock, 0)
        self.addCleanup(os.chmod, self.lock, 0o600)
        self.assertFalse(discovery_cache._lock_is_live())


class AStampedLockIsUnchanged(_LockInAThrowawayDir):

    def test_a_live_owner_still_holds_it(self):
        self._write_lock(f"{os.getpid()} 2026-01-01T00:00:00Z\n")
        self.assertTrue(discovery_cache._lock_is_live(),
                        "a lock held by this very process was read as dead")

    def test_a_live_owner_past_the_stale_window_is_still_stale(self):
        """The heartbeat is what keeps a live owner's lock fresh, so a live PID
        with a dead heartbeat stays stealable -- unchanged by the grace."""
        self._write_lock(f"{os.getpid()} 2026-01-01T00:00:00Z\n",
                         age_seconds=discovery_cache.STALE_LOCK_SECONDS + 60)
        self.assertFalse(discovery_cache._lock_is_live())

    def test_a_dead_owner_is_still_stolen_at_once(self):
        """The behaviour the abort path depends on: a dead PID loses the lock
        immediately, fresh mtime or not."""
        dead = self._a_pid_that_is_gone()
        self._write_lock(f"{dead} 2026-01-01T00:00:00Z\n")
        self.assertFalse(discovery_cache._lock_is_live())
        self.assertEqual("acquired", discovery_cache.acquire_lock())
        self.assertEqual("stolen_dead_pid", discovery_cache.last_lock_outcome)

    @staticmethod
    def _a_pid_that_is_gone():
        proc = subprocess.Popen([sys.executable, "-c", ""])
        proc.wait()
        return proc.pid


class TheRealRunIsNotTurnedAway(unittest.TestCase):
    """How a device meets this: the lock sits in the state dir under $HOME, and
    the next scheduled run has to get in rather than report itself skipped."""

    def test_the_shipped_cli_gets_past_an_aged_unstamped_lock(self):
        home = tempfile.mkdtemp(prefix="unstamped-cli-")
        self.addCleanup(__import__("shutil").rmtree, home, ignore_errors=True)
        state = Path(home) / ".unbound"
        state.mkdir(parents=True)
        lock = state / "discovery.lock"
        lock.write_text("")
        when = time.time() - (discovery_cache.UNSTAMPED_LOCK_GRACE_SECONDS + 120)
        os.utime(lock, (when, when))

        proc = subprocess.run(
            [sys.executable, "-m", "scripts.coding_discovery_tools.ai_tools_discovery",
             # A short self-timeout: the lock is decided before any scanning
             # starts, so the run does not have to finish to prove it got in.
             "--api-key", "k", "--domain", "http://127.0.0.1:9", "--timeout", "5"],
            cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=60,
            # The run reports to a closed port, so it walks the whole retry
            # curve. These are the knobs utils exposes for exactly that, and
            # they shorten the sleeps without skipping a single attempt.
            env=dict(os.environ, HOME=home, USERPROFILE=home,
                     AI_DISCOVERY_SENTRY_DSN="",
                     # Its reports cannot be delivered, so they queue -- and the
                     # queue is per-uid outside HOME unless pointed elsewhere.
                     AI_DISCOVERY_QUEUE_FILE=str(Path(home) / "report-queue.json"),
                     AI_DISCOVERY_BACKOFF_BASE_SECONDS="0.01",
                     AI_DISCOVERY_BACKOFF_CAP_SECONDS="0.05"),
        )
        output = proc.stdout + proc.stderr
        # The exact words the CLI prints when the lock turns it away -- asserted
        # against a string it really emits, since the pre-change run was proven
        # to print this one.
        self.assertNotIn("another discovery process is running", output.lower(),
                         "the run was turned away by a lock nobody owns")
        self.assertNotIn("scan skipped", output.lower(),
                         "the run reported itself skipped over an abandoned lock")
        self.assertIn("stealing", output.lower(),
                      "the run did not report taking over the abandoned lock")


if __name__ == "__main__":
    unittest.main()
