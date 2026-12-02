"""OpenClaw's version probe goes through run_command's exec gate.

On a root scan the detector finds ``openclaw`` under each user's home (the npm,
pnpm and nvm fallbacks) and runs it with ``--version``. Launching it directly would
hand root to whoever wrote that file; run_command refuses a binary another account
could have planted, which costs only the version, never the install.
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.coding_discovery_tools.linux.openclaw.detect_openclaw import LinuxOpenClawDetector
from scripts.coding_discovery_tools.macos.openclaw.detect_openclaw import MacOSOpenClawDetector

_UTILS = "scripts.coding_discovery_tools.utils"


@unittest.skipIf(os.name == "nt", "the gate is POSIX-only")
class TestOpenClawVersionExecGate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.marker = Path(self.tmp.name) / "ran"
        self.binary = Path(self.tmp.name) / "openclaw"
        self.binary.write_text(f"#!/bin/sh\ntouch '{self.marker}'\necho 2026.11.13\n")
        self.binary.chmod(0o755)

    def _detectors(self):
        return (LinuxOpenClawDetector(), MacOSOpenClawDetector())

    def test_root_scan_does_not_run_a_planted_binary(self):
        for detector in self._detectors():
            with self.subTest(type(detector).__name__), \
                    patch(f"{_UTILS}._running_as_root", return_value=True), \
                    patch(f"{_UTILS}._is_safe_exec_path", return_value=False):
                self.assertIsNone(detector.get_version(str(self.binary)))
                self.assertFalse(self.marker.exists())

    def test_root_scan_does_not_run_a_planted_binary_given_a_relative_path(self):
        # which() returns a relative path when PATH has a relative entry.
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.tmp.name)
        for detector in self._detectors():
            with self.subTest(type(detector).__name__), \
                    patch(f"{_UTILS}._running_as_root", return_value=True), \
                    patch(f"{_UTILS}._is_safe_exec_path", return_value=False):
                self.assertIsNone(detector.get_version("./openclaw"))
                self.assertFalse(self.marker.exists())

    def test_root_scan_still_reads_a_safe_binary(self):
        for detector in self._detectors():
            with self.subTest(type(detector).__name__), \
                    patch(f"{_UTILS}._running_as_root", return_value=True), \
                    patch(f"{_UTILS}._is_safe_exec_path", return_value=True):
                self.assertEqual(detector.get_version(str(self.binary)), "2026.11.13")

    def test_user_scan_is_not_gated(self):
        for detector in self._detectors():
            with self.subTest(type(detector).__name__), \
                    patch(f"{_UTILS}._running_as_root", return_value=False), \
                    patch(f"{_UTILS}._is_safe_exec_path", return_value=False) as gate:
                self.assertEqual(detector.get_version(str(self.binary)), "2026.11.13")
                gate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
