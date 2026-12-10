import unittest

from scripts.coding_discovery_tools.mcp_extraction_helpers import (
    _sanitize_mcp_args,
    _sanitize_mcp_url,
    transform_mcp_servers_to_array,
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

    def test_empty_url_and_args_stay_empty_in_the_report(self):
        configs = {
            "claude-in-chrome": {"args": []},
            "computer-use": {"args": None},
            "ide": {"url": None},
            "terminal": {"url": "", "args": []},
            "broken": {"url": "not a url", "args": "not-a-list"},
        }
        servers = transform_mcp_servers_to_array(
            configs, _scan_overrides={name: {} for name in configs}, _skip_script_augmentation=True,
        )
        self.assertEqual(
            {
                "claude-in-chrome": (None, []),
                "computer-use": (None, None),
                "ide": (None, None),
                "terminal": ("", []),
                "broken": ("<redacted>", ["<redacted>"]),
            },
            {server["name"]: (server.get("url"), server.get("args")) for server in servers},
        )
