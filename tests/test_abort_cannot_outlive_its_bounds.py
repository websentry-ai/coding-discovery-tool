"""A run whose cleanup stalls must still end.

Every trapped signal and the watchdog funnel into one cleanup path. If that
path blocks, nothing downstream of it runs -- so the guards have to be proven
against a cleanup that really is stalled, not a mocked one. These drive the
shipped ``main()`` with its real handlers installed, and the only thing stood
in for is one collaborator the cleanup calls, which is made to block.

Each run gets its own HOME so it takes its own single-flight lock: the state
dir is derived from ``Path.home()`` at import, and sharing the real one would
both wait on whatever holds it and leave a lock behind for the next run.
"""

import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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

    def _start(self, backstop):
        home = tempfile.mkdtemp(prefix="abort-bounds-")
        env = dict(os.environ, HOME=home, USERPROFILE=home)
        proc = subprocess.Popen(
            [sys.executable, "-c",
             _DRIVER.format(root=str(REPO_ROOT), backstop=backstop)],
            cwd=str(REPO_ROOT), env=env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(self._reap, proc)
        self.assertEqual("armed\n", proc.stdout.readline(),
                         "the driver never reached the handler-installed state")
        return proc

    @staticmethod
    def _reap(proc):
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        proc.stdout.close()

    def test_a_second_signal_ends_it(self):
        """The second request must not queue behind the stalled first one."""
        proc = self._start(backstop=600)  # far out, so it is not what ends this
        proc.send_signal(signal.SIGTERM)
        with self.assertRaises(subprocess.TimeoutExpired):
            proc.wait(timeout=8)          # still alive: cleanup really is stalled
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.fail("a second signal did not end a run whose cleanup stalled")

    def test_the_backstop_ends_it_without_a_second_signal(self):
        """One signal is enough: the budget is enforced from outside Python."""
        proc = self._start(backstop=5)
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            self.fail("the backstop did not end a run whose cleanup stalled")


if __name__ == "__main__":
    unittest.main()
