"""Cursor CLI detection for Linux.

Cursor CLI is the standalone agentic terminal tool ``cursor-agent`` — distinct
from the Cursor IDE's ``cursor`` launcher. Gating on ``cursor-agent`` avoids
mislabelling the IDE launcher as the CLI.
"""

import logging
import os
from pathlib import Path
from typing import Optional, Dict

from ...agent_host_identity import PRODUCT_GROK, agent_command_product
from ...coding_tool_base import BaseToolDetector
from ...constants import VERSION_TIMEOUT
from ...utils import install_from_lookup, run_command, extract_version_number

logger = logging.getLogger(__name__)


class LinuxCursorCliDetector(BaseToolDetector):
    """Detector for Cursor CLI installations on Linux systems."""

    @property
    def tool_name(self) -> str:
        return "Cursor CLI"

    def detect(self) -> Optional[Dict]:
        install_path = self._check_cursor_command()
        if not install_path:
            return None

        # ``cursor-agent update --channel grok`` repoints this very name at the
        # Grok CLI's agent host, so the name alone cannot tell the two apart.
        # The environment answers for the home resolved out of it, as it does in
        # ``GrokCliDetector``: disagree and one install reports as both products.
        if agent_command_product(install_path, Path.home(), os.environ) == PRODUCT_GROK:
            logger.debug(f"{install_path} runs the Grok CLI, not the Cursor CLI")
            return None

        return {
            "name": self.tool_name,
            "version": self.get_version() or "Unknown",
            "install_path": install_path,
        }

    def get_version(self, binary: Optional[str] = None) -> Optional[str]:
        """Extract Cursor CLI version using ``cursor-agent --version``. Best-effort.

        Args:
            binary: When provided, probe this exact ``cursor-agent`` path. Under a
                root/MDM scan the user's ``cursor-agent`` isn't on root's PATH, so
                the bare probe reads "Unknown" — the resolved path populates it.
                When ``None``, keep the legacy bare-PATH probe.
        """
        try:
            command = [str(binary), "--version"] if binary else ["cursor-agent", "--version"]
            output = run_command(command, VERSION_TIMEOUT)
            if output:
                return extract_version_number(output.strip())
        except Exception as e:
            logger.debug(f"Could not extract Cursor CLI version: {e}")
        return None

    def _check_cursor_command(self) -> Optional[str]:
        try:
            output = install_from_lookup(run_command(["which", "cursor-agent"], VERSION_TIMEOUT))
            if output:
                path = output.strip()
                if Path(path).exists():
                    logger.debug(f"Found Cursor CLI (cursor-agent) at: {path}")
                    return path
        except Exception as e:
            logger.debug(f"Could not check for Cursor CLI command: {e}")
        return None
