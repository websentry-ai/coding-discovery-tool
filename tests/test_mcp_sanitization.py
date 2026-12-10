import unittest

from scripts.coding_discovery_tools.mcp_extraction_helpers import (
    _sanitize_mcp_args,
    _sanitize_mcp_url,
)


class TestMcpSanitization(unittest.TestCase):
    def test_url_preserves_port_and_brackets_ipv6(self):
        self.assertEqual(
            "https://[::1]:8443/mcp",
            _sanitize_mcp_url("https://user:pass@[::1]:8443/mcp?token=secret#fragment"),
        )

    def test_separate_secret_flag_is_case_insensitive(self):
        self.assertEqual(
            ["--TOKEN", "<redacted>"],
            _sanitize_mcp_args(["--TOKEN", "secret"]),
        )

    def test_npx_package_flag_value_is_kept(self):
        args = ["-y", "-p", "@upstash/context7-mcp", "context7-mcp"]
        self.assertEqual(args, _sanitize_mcp_args(args))

    def test_flag_with_url_value_keeps_flag_name(self):
        self.assertEqual(
            ["--registry=https://npm.corp/", "unscoped-mcp"],
            _sanitize_mcp_args(["--registry=https://u:p@npm.corp/?t=1", "unscoped-mcp"]),
        )
