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
                            ("CACHE_PATH", Path(self._dir) / "ai_tools_cache.json"),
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
             "--api-key", "k", "--domain", "http://127.0.0.1:9", "--timeout", "45"],
            cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=600,
            env=dict(os.environ, HOME=home, USERPROFILE=home,
                     AI_DISCOVERY_SENTRY_DSN=""),
        )
        output = proc.stdout + proc.stderr
        self.assertNotIn("another discovery run", output.lower(),
                         "the run was turned away by a lock nobody owns")
        self.assertIn("stealing", output.lower(),
                      "the run did not report taking over the abandoned lock")


if __name__ == "__main__":
    unittest.main()
