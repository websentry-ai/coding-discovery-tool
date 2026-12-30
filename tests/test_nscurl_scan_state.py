"""A scan starts with a clean nscurl state, and cleanup spares what is not this account's."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import scripts.coding_discovery_tools.nscurl_transport as nscurl
from tests.test_nscurl_transport import _Server
from tests.test_queue_drain_budget import _DrivesMain


class TestCleanup(unittest.TestCase):
    def test_only_this_accounts_regular_files_are_cleaned_up(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(tempfile, "tempdir", folder):
            old = time.time() - 2 * nscurl._LEFTOVER_SECONDS
            victim = Path(folder, "victim")
            victim.write_text("keep")
            Path(folder, "ai-discovery-nscurl-own").write_text("{}")
            Path(folder, "ai-discovery-nscurl-dir").mkdir()
            Path(folder, "ai-discovery-nscurl-link").symlink_to(victim)
            for name in ("victim", "ai-discovery-nscurl-own", "ai-discovery-nscurl-dir"):
                os.utime(Path(folder, name), (old, old))
            os.utime(Path(folder, "ai-discovery-nscurl-link"), (old, old), follow_symlinks=False)
            nscurl._remove_leftover_bodies()
            self.assertEqual(sorted(os.listdir(folder)),
                             ["ai-discovery-nscurl-dir", "ai-discovery-nscurl-link", "victim"])
            self.assertEqual(victim.read_text(), "keep")


@unittest.skipIf(os.name == "nt", "nscurl is macOS only")
class TestASecondScanStartsClean(_DrivesMain, unittest.TestCase):
    def test_a_scan_ignores_what_an_earlier_scan_enabled(self):
        backend, asked = _Server(b'{"status": "heartbeat_updated"}'), []

        def usable(url):
            asked.append(url)
            return False

        with patch.object(nscurl, "_failed", False), patch.object(nscurl, "_enabled", True), \
                patch.object(nscurl, "usable", usable):
            self.run_main(backend=backend)
        backend.close()
        self.assertEqual(asked, [])


if __name__ == "__main__":
    unittest.main()
