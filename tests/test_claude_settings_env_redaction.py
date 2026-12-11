"""Claude Code ``env`` values (API keys, tokens) never reach the backend.

The variable names are kept; every value is replaced with ``<redacted>`` in
``raw_settings`` on macOS, Linux and Windows alike.
"""

import json
import plistlib
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.coding_discovery_tools.linux.claude_code.settings_extractor import LinuxClaudeSettingsExtractor
from scripts.coding_discovery_tools.macos.claude_code.settings_extractor import MacOSClaudeSettingsExtractor
from scripts.coding_discovery_tools.windows.claude_code.settings_extractor import WindowsClaudeSettingsExtractor

SETTINGS = {
    "env": {"ANTHROPIC_API_KEY": "sk-ant-secret", "GITHUB_TOKEN": "ghp_secret"},
    "permissions": {"allow": ["Bash(ls)"]},
}


class ClaudeSettingsEnvRedactionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="claude-env-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path = self.tmp / "settings.json"
        self.path.write_text(json.dumps(SETTINGS))

    def _assert_redacted(self, extractor_cls):
        record = extractor_cls()._parse_settings_file(self.path, "user")
        self.assertIsNotNone(record)
        raw = record["raw_settings"]
        self.assertEqual(raw["env"], {"ANTHROPIC_API_KEY": "<redacted>", "GITHUB_TOKEN": "<redacted>"})
        self.assertEqual(raw["permissions"], SETTINGS["permissions"])
        self.assertNotIn("secret", json.dumps(record))

    def test_macos(self):
        self._assert_redacted(MacOSClaudeSettingsExtractor)

    def test_linux(self):
        self._assert_redacted(LinuxClaudeSettingsExtractor)

    def test_windows(self):
        self._assert_redacted(WindowsClaudeSettingsExtractor)

    def test_macos_managed_plist(self):
        exported = subprocess.CompletedProcess([], 0, stdout=plistlib.dumps(SETTINGS), stderr=b"")
        with mock.patch(
            "scripts.coding_discovery_tools.macos.claude_code.settings_extractor.subprocess.run",
            return_value=exported,
        ):
            records = MacOSClaudeSettingsExtractor()._extract_plist_settings()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["raw_settings"]["env"],
                         {"ANTHROPIC_API_KEY": "<redacted>", "GITHUB_TOKEN": "<redacted>"})
        self.assertNotIn("secret", json.dumps(records[0]))

    def test_non_dict_env_and_input_left_untouched(self):
        data = {"env": "not-a-dict"}
        self.assertIs(LinuxClaudeSettingsExtractor.redact_env_values(data), data)
        original = {"env": {"K": "v"}}
        LinuxClaudeSettingsExtractor.redact_env_values(original)
        self.assertEqual(original, {"env": {"K": "v"}})


if __name__ == "__main__":
    unittest.main()
