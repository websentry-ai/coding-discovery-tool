"""Grok CLI detection — the terminal agent the Cursor CLI switches into.

One class serves all three platforms, which is a deliberate departure from the
per-OS detector modules around it. Those exist because most tools are found in
genuinely different ways per platform: a macOS app bundle, a Windows registry
key or ``Program Files`` directory, a Linux package path. This one is not. Both
of its install shapes are described entirely by paths under the user's own home
(the Windows executable name is already among the candidates), so three copies
would differ only in their class name.

Version comes from the agent host's filename wherever possible, so the common
case reads a symlink instead of executing a downloaded binary.
"""

import logging
import os
from pathlib import Path
from typing import Dict, Optional

from .agent_host_identity import (
    GROK_CLI_TOOL_NAME,
    find_grok_cli_binary_for_user,
    find_grok_cli_on_path,
    version_from_agent_host_link,
)
from .coding_tool_base import BaseToolDetector
from .constants import VERSION_TIMEOUT
from .utils import extract_version_number, run_command

logger = logging.getLogger(__name__)


class GrokCliDetector(BaseToolDetector):
    """Detector for the Grok CLI on macOS, Linux and Windows."""

    @property
    def tool_name(self) -> str:
        return GROK_CLI_TOOL_NAME

    def detect(self) -> Optional[Dict]:
        """Detect a Grok CLI install for the user running the scan."""
        home = Path.home()
        # ``Path.home()`` is the environment's own answer, so the environment
        # describes this account: without it a relocated install is found here
        # and then disowned when the confirmation re-derives the account.
        binary = (find_grok_cli_binary_for_user(home, os.environ)
                  or find_grok_cli_on_path(home, os.environ))
        if not binary:
            return None
        version = version_from_agent_host_link(binary) or self.get_version(binary)
        return {
            "name": self.tool_name,
            "version": version or "Unknown",
            "install_path": binary,
        }

    def get_version(self, binary: Optional[str] = None) -> Optional[str]:
        """Version via ``--version``, for a fresh install whose filename has none.

        Only ever called with a resolved path: there is no bare-PATH fallback,
        because the names this tool answers to are shared with the Cursor CLI
        and a PATH probe could not tell which one replied.
        """
        if not binary:
            return None
        try:
            output = run_command([str(binary), "--version"], VERSION_TIMEOUT)
            if output:
                return extract_version_number(output.strip())
        except Exception as e:
            logger.debug(f"Could not extract Grok CLI version: {e}")
        return None
