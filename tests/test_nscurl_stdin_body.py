"""A request that keeps its body off the process list never goes through nscurl."""
import os
import platform
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import scripts.coding_discovery_tools.nscurl_transport as nscurl
from scripts.coding_discovery_tools.s3_uploader import _curl_post_json
from tests.test_nscurl_transport import STAND_IN, _ServerCase


@unittest.skipIf(platform.system() == "Windows", "nscurl is macOS only")
class TestStdinBody(_ServerCase):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.log = Path(folder.name, "log")
        stand_in = Path(folder.name, "nscurl")
        stand_in.write_text(STAND_IN % sys.executable)
        stand_in.chmod(0o755)
        for patcher in (patch.object(nscurl, "NSCURL_PATH", str(stand_in)),
                        patch.object(nscurl, "usable", return_value=True), patch.object(nscurl, "_failed", False),
                        patch.object(nscurl, "_enabled", True),
                        patch.dict(os.environ, {"STAND_IN_LOG": str(self.log), "STAND_IN_MODE": ""})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_body_sent_on_stdin_never_goes_through_nscurl(self):
        self.assertEqual(_curl_post_json(self.url, "s3cret", {"a": 1}, 10, body_on_stdin=True)[:2], (True, 202))
        self.assertFalse(self.log.exists())
        self.assertEqual(len(self.server.seen), 1)

    def test_nothing_is_sent_past_the_deadline(self):
        past = time.monotonic() - 1
        self.assertEqual(_curl_post_json(self.url, "key", {}, 10, body_on_stdin=True, deadline=past),
                         (False, None, "", "timeout"))
        self.assertEqual(self.server.seen, [])


if __name__ == "__main__":
    unittest.main()
