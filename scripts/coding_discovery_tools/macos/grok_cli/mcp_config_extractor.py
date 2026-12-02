"""MCP config extraction for the Grok CLI on macOS systems.

The Grok CLI keeps its own MCP servers in ``[mcp_servers.*]`` tables inside
``<grok home>/config.toml`` (global) and ``<project>/.grok/config.toml``, the
same TOML shape Codex uses. Cursor's ``~/.cursor/mcp.json`` is a second,
independent source the CLI reads through ``[compat.cursor]``; the Cursor CLI
extractor collects that one.
"""

import logging
from pathlib import Path
from typing import Dict, List, Optional

from ...agent_host_identity import grok_config_file
from ...coding_tool_base import BaseMCPConfigExtractor
from ...macos_extraction_helpers import (
    extract_project_level_mcp_configs_with_fallback,
    is_running_as_root,
    scan_user_directories,
    should_skip_path,
    should_skip_system_path,
)
from ...toml_mcp_helpers import (
    GROK_DIR_NAME,
    collect_grok_global_mcp_configs,
    extract_grok_mcp_from_dir,
    walk_for_grok_toml_mcp_configs,
)

logger = logging.getLogger(__name__)


class MacOSGrokCliMCPConfigExtractor(BaseMCPConfigExtractor):
    """Extractor for Grok CLI MCP config on macOS systems."""

    def extract_mcp_config(self) -> Optional[Dict]:
        projects: List[Dict] = []
        projects.extend(self._extract_global_configs())
        projects.extend(self._extract_project_level_configs())
        return {"projects": projects} if projects else None

    def _extract_global_configs(self) -> List[Dict]:
        homes: List[Path] = []
        if is_running_as_root():
            scan_user_directories(homes.append)
        homes.append(Path.home())
        return collect_grok_global_mcp_configs(homes)

    def _extract_project_level_configs(self) -> List[Dict]:
        def should_skip(item: Path) -> bool:
            return should_skip_path(item) or should_skip_system_path(item)

        # Only this user's global dir is excluded by the walk; another user's is
        # pruned already, because the walk skips every home-level hidden dir.
        own_config = grok_config_file(Path.home())
        return extract_project_level_mcp_configs_with_fallback(
            Path("/"),
            GROK_DIR_NAME,
            own_config.parent if own_config else None,
            extract_grok_mcp_from_dir,
            walk_for_grok_toml_mcp_configs,
            should_skip,
        )
