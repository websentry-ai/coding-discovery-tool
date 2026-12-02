"""
Cursor IDE detection for macOS
"""

import json
import logging
from pathlib import Path
from typing import Optional, Dict, List

from ...coding_tool_base import BaseToolDetector
from ...constants import VERSION_TIMEOUT
from ...cursor_brand import CURSOR_NAME, GROK_BUILD_NAME, cursor_brand_for_version
from ...macos_extraction_helpers import macos_app_candidates
from ...utils import run_command
from .cursor_rules_extractor import MacOSCursorRulesExtractor

logger = logging.getLogger(__name__)


class MacOSCursorDetector(BaseToolDetector):
    """Cursor IDE detector for macOS systems."""

    # Cursor ships as Grok Build.app since the rebrand; older installs keep the
    # original bundle, so both names are accepted. The rebranded bundle is the one
    # a current build runs from, so it answers first and a leftover is the fallback.
    DEFAULT_APP_PATH = Path("/Applications/Cursor.app")
    REBRANDED_APP_PATH = Path("/Applications/Grok Build.app")

    @property
    def tool_name(self) -> str:
        """The stable identifier: registration, dispatch and fixtures key on it."""
        return "Cursor"

    def reported_name(self, app_path, version: Optional[str] = None) -> str:
        """The brand the installed bundle actually ships under.

        The version decides, because a bundle name can disagree with the build
        inside it: an in-place update can leave a copy under the old name
        holding current content, and a managed deployment may install anywhere.
        The bundle name answers only when no version could be read, so a failed
        probe cannot rename the tool.
        """
        return cursor_brand_for_version(
            version,
            default=(GROK_BUILD_NAME
                     if app_path.name == self.REBRANDED_APP_PATH.name
                     else CURSOR_NAME),
        )

    def detect(self) -> Optional[Dict]:
        """
        Detect Cursor installation on macOS.

        Returns:
            Dict with tool info or None if not found
        """
        app_path = self._resolve_app_path()
        if app_path is None:
            return None

        version = self.get_version(app_path)
        return {
            "name": self.reported_name(app_path, version),
            "version": version,
            "install_path": str(app_path)
        }

    def _resolve_app_path(self) -> Optional[Path]:
        """The installed bundle, rebranded name first, then machine-wide before the
        scanned user's own. An in-place update can leave the old bundle behind, so
        brand outranks scope here: a leftover must not answer for a live install."""
        user_home = getattr(self, 'user_home', None)
        candidates = (macos_app_candidates(self.REBRANDED_APP_PATH, user_home)
                      + macos_app_candidates(self.DEFAULT_APP_PATH, user_home))
        for candidate in candidates:
            try:
                if candidate.exists():
                    return candidate
            except (PermissionError, OSError):
                continue
        return None

    def get_version(self, app_path: Optional[Path] = None) -> Optional[str]:
        """
        Extract Cursor version from macOS Info.plist.
        
        Returns:
            Version string or None
        """
        try:
            if app_path is None:
                app_path = self._resolve_app_path()
            if app_path is None:
                return None
            plist_path = app_path / "Contents" / "Info.plist"
            if not plist_path.exists():
                return None

            output = run_command(
                ["defaults", "read", str(plist_path), "CFBundleShortVersionString"],
                VERSION_TIMEOUT
            )
            return output if output else None
        except Exception as e:
            logger.warning(f"Could not extract Cursor version: {e}")
        return None

    def extract_all_cursor_rules(self) -> List[Dict]:
        """
        Extract all Cursor rules from all projects on the machine.
        
        Returns:
            List of rule file dicts with metadata
        """
        extractor = MacOSCursorRulesExtractor()
        return extractor.extract_all_cursor_rules()

