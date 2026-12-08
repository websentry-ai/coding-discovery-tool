"""The single-flight lock must survive a corrupt PID and a contested steal.

Both failures end the same way: acquire_lock() runs outside main()'s try block
and before the unlink that would clear a bad lock, so a lock it cannot handle is
not one run's problem but every later run's.

Seams:
  - AnImpossiblePidIsNotAnOwner: a lock naming a number no process can have is
    treated as having no live owner, on both platforms, without throwing.
  - AcquiresAreSerialised: two runs cannot be inside acquire_lock() at once,
    and the guard that ensures it can never go stale or stop discovery running.
  - TwoRunsStealingTheSameLock: the steal when something bypasses the guard --
    the loser backs off rather than scanning lock-less beside the winner.
"""

import errno
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import scripts.coding_discovery_tools.cache as discovery_cache  # noqa: E402


class _LockInAThrowawayDir(unittest.TestCase):

    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="lock-edge-")
        self.addCleanup(shutil.rmtree, self._dir, ignore_errors=True)
        self.lock = Path(self._dir) / "discovery.lock"
        # All four, not just LOCK_PATH: acquire_lock() calls _ensure_state_dir(),
        # which re-resolves the others from _HOME_STATE_DIR and would otherwise
        # drag the test back onto the real state dir mid-call -- and then really
        # take the developer's own lock.
        for name, value in (("_guard_unusable", False),
                            ("_HOME_STATE_DIR", Path(self._dir)),
                            ("UNBOUND_DIR", Path(self._dir)),
                            ("CACHE_PATH", Path(self._dir) / discovery_cache._CACHE_FILENAME),
                            ("LOCK_PATH", self.lock)):
            patcher = patch.object(discovery_cache, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _write_lock(self, body, age_seconds=0):
        self.lock.write_text(body)
        if age_seconds:
            when = time.time() - age_seconds
            os.utime(self.lock, (when, when))


class AnImpossiblePidIsNotAnOwner(_LockInAThrowawayDir):

    def test_one_past_the_ceiling_is_not_alive(self):
        """Stopped by the ceiling before either probe. Windows is why that has to
        happen first: it truncates to a DWORD, and would ask about pid 0."""
        self._write_lock("4294967296 2026-01-01T00:00:00Z\n")
        self.assertFalse(discovery_cache._lock_is_live(),
                         "a lock naming an impossible PID was treated as held")
        self.assertEqual("acquired", discovery_cache.acquire_lock(),
                         "the next run could not take over that lock")

    @unittest.skipIf(os.name == "nt", "os.kill is the POSIX probe")
    def test_one_within_32_bits_but_past_pid_t_is_not_alive(self):
        """POSIX pid_t is a signed 32-bit int, so the 32-bit ceiling alone does
        not cover it: this number gets through to os.kill(), which raises."""
        self._write_lock("2147483653 2026-01-01T00:00:00Z\n")
        self.assertFalse(discovery_cache._lock_is_live(),
                         "a PID past pid_t was treated as held")
        self.assertEqual("acquired", discovery_cache.acquire_lock(),
                         "the next run could not take over that lock")

    def test_it_never_reaches_the_platform_probe(self):
        """The only assertion that means the same on every OS: the truncation
        that makes this dangerous happens inside the Windows probe, so the
        number must not get that far."""
        for probe in ("_pid_alive", "_pid_alive_windows"):
            with patch.object(discovery_cache, probe,
                              side_effect=AssertionError(f"{probe} was asked about it")):
                self.assertIs(False, discovery_cache._owner_alive(2 ** 32),
                              "an out-of-range PID was handed to the platform probe,"
                              " where Windows would truncate it onto a live process")


class AcquiresAreSerialised(_LockInAThrowawayDir):
    """Two runs inside acquire_lock() at once is how both came away holding it.
    A kernel lock on a side file makes the whole check-and-take a single step:
    a second run waits for the first to finish it, then sees what it left."""

    def _stale(self):
        self._write_lock("", age_seconds=discovery_cache.STALE_LOCK_SECONDS + 60)

    def _patch_wait(self, seconds):
        patcher = patch.object(discovery_cache, "_ACQUIRE_GUARD_WAIT_SECONDS", seconds)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _acquire_in_the_background(self):
        result = {}
        thread = threading.Thread(
            target=lambda: result.update(outcome=discovery_cache.acquire_lock()),
            daemon=True)
        thread.start()
        return thread, result

    def test_a_run_waits_for_another_to_finish_acquiring(self):
        """The stale lock is the bait: unguarded, the second run would steal it
        while the first is mid-take, and both would come away holding it."""
        self._stale()
        # Long, so a descheduled runner cannot run the waiter out of patience
        # and turn this into a test of the timeout instead.
        self._patch_wait(30)
        with discovery_cache._acquire_guard() as held:
            self.assertIs(True, held, "the test could not take the guard itself")
            thread, result = self._acquire_in_the_background()
            time.sleep(0.3)
            self.assertTrue(thread.is_alive(),
                            "the second run did not wait, so it is acting while the"
                            " first is still mid-take")
            # The first run finishes its take: a fresh lock, a live PID in it.
            self.lock.write_text(f"{os.getpid()} 2026-01-01T00:00:00Z\n")
        thread.join(10)
        self.assertEqual("contended", result.get("outcome"),
                         "the second run took the lock the first had just taken")
        self.assertIn(str(os.getpid()), self.lock.read_text())

    def test_a_guard_that_never_frees_does_not_stop_discovery(self):
        """The step takes a handful of syscalls, so a guard still busy long
        after is not another run. On Windows it is also exactly how a
        filesystem that refuses locks shows up, since every LockFile failure is
        reported the same way -- and refusing to go on would mean discovery
        never runs there."""
        self._patch_wait(0)
        with patch.object(discovery_cache, "_kernel_lock", return_value=False):
            self.assertEqual("acquired", discovery_cache.acquire_lock(),
                             "a guard that never came free turned the run away,"
                             " which on such a device is every run")

    def test_a_guard_that_never_freed_is_not_waited_on_again(self):
        """On a filesystem that refuses locks the wait is paid on every acquire
        otherwise, and the MCP path acquires repeatedly inside a five-second
        budget -- at two seconds a go it would get two attempts, not fifty."""
        self.assertEqual([], self._asks_on_a_second_acquire(ambiguous=True),
                         "the process kept asking for a guard that had already"
                         " spent a whole wait never freeing")

    def test_a_slow_holder_does_not_switch_the_guard_off_on_posix(self):
        """Giving up only makes sense where a busy guard might be a filesystem
        refusing locks. On POSIX it is always a real holder, so one slow one
        must not turn the guard off for everything after it."""
        self.assertNotEqual([], self._asks_on_a_second_acquire(ambiguous=False),
                            "one slow holder switched the guard off for the rest"
                            " of the process, where a busy guard means a real run")

    def _asks_on_a_second_acquire(self, ambiguous):
        """How often a second acquire asks for a guard the first waited out."""
        self._patch_wait(0)
        calls = []
        with patch.object(discovery_cache, "_LOCK_FAILURES_ARE_AMBIGUOUS", ambiguous), \
                patch.object(discovery_cache, "_kernel_lock",
                             side_effect=lambda fd: calls.append(fd) or False):
            discovery_cache.acquire_lock()
            self.assertTrue(calls, "the guard was never tried, so nothing was tested")
            calls.clear()
            discovery_cache.release_lock()
            discovery_cache.acquire_lock()
        return calls

    def test_a_holder_that_dies_never_leaves_it_stuck(self):
        """The property the lock file itself lacks: a guard held by a process
        that is killed outright is released by the kernel, not left to go stale."""
        guard = self.lock.with_name(self.lock.name + ".guard")
        marker = Path(self._dir) / "held"
        child = subprocess.Popen([sys.executable, "-c", (
            "import os, sys, time\n"
            "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
            "if os.name == 'nt':\n"
            "    import msvcrt; msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)\n"
            "else:\n"
            "    import fcntl; fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "open(sys.argv[2], 'w').close()\n"
            "time.sleep(600)\n"), str(guard), str(marker)])
        self.addCleanup(lambda: child.poll() is None and child.kill())
        deadline = time.monotonic() + 30
        while not marker.exists():
            self.assertLess(time.monotonic(), deadline, "the child never took the guard")
            time.sleep(0.05)

        # Long enough that only a released guard can let it finish in time --
        # Windows frees a dead process's locks asynchronously, so this also
        # gives that its bounded moment.
        self._patch_wait(30)
        thread, result = self._acquire_in_the_background()
        time.sleep(0.5)
        self.assertTrue(thread.is_alive(),
                        "the child's guard did not hold, so this proves nothing")
        child.kill()
        child.wait(timeout=30)
        thread.join(30)
        self.assertEqual("acquired", result.get("outcome"),
                         "a guard whose holder was killed stayed held")

    def test_no_kernel_lock_here_still_gets_a_lock(self):
        """Never worse than before: where the filesystem cannot provide one,
        acquiring goes ahead at once, as it always did."""
        with patch.object(discovery_cache, "_kernel_lock", return_value=None):
            self.assertEqual("acquired", discovery_cache.acquire_lock())

    @unittest.skipIf(os.name == "nt", "fcntl is the POSIX lock")
    def test_an_unsupported_filesystem_reads_as_no_lock_not_contention(self):
        """NFS without lockd answers ENOLCK. That must come back as unavailable,
        so the run goes ahead at once instead of waiting on it."""
        import fcntl
        fd = os.open(str(Path(self._dir) / "probe"), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        with patch.object(fcntl, "flock", side_effect=OSError(errno.ENOLCK, "No locks available")):
            self.assertIsNone(discovery_cache._kernel_lock(fd))

    def test_a_release_racing_this_run_is_not_reported_as_a_recovery(self):
        """A holder releasing its own lock while this run reads the PID --
        release_lock() does not take the guard. There is then nothing to steal,
        and reporting a recovery would count one that never happened. A release
        landing later, between the steal decision and the unlink, still reports
        one; that window is not covered here."""
        self._stale()
        real_read = discovery_cache._read_lock_pid
        released = []

        def released_while_reading():
            if self.lock.exists():
                self.lock.unlink()
                released.append(True)
            return real_read()

        # Liveness is decided first without a read, so the release lands on the
        # read that picks the steal reason. _lock_is_live() reads the PID itself,
        # and a release there would come before either order can differ.
        with patch.object(discovery_cache, "_lock_is_live", return_value=False), \
                patch.object(discovery_cache, "_read_lock_pid", released_while_reading):
            self.assertEqual("acquired", discovery_cache.acquire_lock())
        self.assertTrue(released, "the release never landed, so nothing was tested")
        self.assertEqual("acquired", discovery_cache.last_lock_outcome,
                         "a normal release was reported as a recovered stale lock")


class TwoRunsStealingTheSameLock(_LockInAThrowawayDir):
    """The steal when something bypasses the guard -- an older binary still
    running mid-upgrade, or a filesystem with no kernel locks. The winner here
    acts inside the loser's own critical section, which a guarded run never
    could. Whatever it has done by the time the loser acts, exactly one may come
    away holding the lock, and the loser must never read the winner's work as a
    broken state dir, because main() answers setup_failed by scanning
    lock-less."""

    def _stale(self):
        self._write_lock("", age_seconds=discovery_cache.STALE_LOCK_SECONDS + 60)

    def _the_other_run_steals_it_first(self, and_restamps=False):
        """Lands the winner's unlink in the one window that matters: after this
        run has decided to steal, before its own unlink. acquire_lock() re-checks
        that the lock exists once it has judged it stale, so removing it any
        earlier skips the steal path and tests nothing. The "stealing" log line
        is emitted exactly in that window."""
        real_info = discovery_cache.logger.info
        self._raced = False

        def winner_unlinks_now(msg, *a, **k):
            if str(msg).startswith("stealing") and self.lock.exists():
                self.lock.unlink()
                if and_restamps:
                    # The winner's whole steal: a fresh lock, its live PID in it.
                    self.lock.write_text(f"{os.getpid()} 2026-01-01T00:00:00Z\n")
                self._raced = True
            return real_info(msg, *a, **k)
        return patch.object(discovery_cache.logger, "info", winner_unlinks_now)

    def _assert_the_race_happened(self):
        # Keyed on the steal's log line, so a reworded one would quietly turn
        # this into an uncontested acquire that passes without testing anything.
        self.assertTrue(self._raced, "the winner's unlink never landed, so the race"
                                     " under test never happened")

    def test_the_loser_does_not_fall_back_to_a_lock_less_scan(self):
        self._stale()
        with self._the_other_run_steals_it_first():
            outcome = discovery_cache.acquire_lock()
        self._assert_the_race_happened()
        self.assertNotEqual("setup_failed", outcome,
                            "the run read another run's steal as a broken state"
                            " dir, and main() would now scan with no lock at all")
        self.assertEqual("acquired", outcome)
        # One stale lock was recovered, so exactly one run must report it, and
        # here that is this one: it holds the slot. Clearing the reason because
        # another run did the unlink would leave the recovery counted by nobody.
        self.assertEqual("stolen_stale", discovery_cache.last_lock_outcome,
                         "the recovered stale lock went unreported to the backend")

    def test_the_loser_leaves_alone_a_lock_the_winner_has_already_re_created(self):
        """The ordering the loser cannot see coming: by the time it acts, the
        winner has stolen the lock and stamped a fresh one. Unlinking that would
        put two scans in flight, each believing it holds the lock."""
        self._stale()
        with self._the_other_run_steals_it_first(and_restamps=True):
            outcome = discovery_cache.acquire_lock()
        self._assert_the_race_happened()
        self.assertEqual("contended", outcome,
                         "the loser deleted the winner's fresh lock and took it,"
                         " so both runs now hold it")
        self.assertEqual("contended", discovery_cache.last_lock_outcome)
        self.assertTrue(self.lock.exists(), "the winner's lock was deleted")

    def test_the_loser_backs_off_once_the_winner_holds_it(self):
        """The other order: the winner has already stamped a fresh lock by the
        time the loser gets to create its own, so O_EXCL settles it."""
        self._stale()
        real_open = os.open

        def winner_creates_first(path, flags, *a, **k):
            if str(path) == str(self.lock) and flags & os.O_EXCL and not self.lock.exists():
                self.lock.write_text(f"{os.getpid()} 2026-01-01T00:00:00Z\n")
            return real_open(path, flags, *a, **k)

        with self._the_other_run_steals_it_first(), \
                patch.object(discovery_cache.os, "open", winner_creates_first):
            outcome = discovery_cache.acquire_lock()
        self._assert_the_race_happened()
        self.assertEqual("contended", outcome,
                         "two runs both came away holding the lock")


if __name__ == "__main__":
    unittest.main()
