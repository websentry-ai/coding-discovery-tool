r"""MCP config extraction for the Grok CLI on Windows systems.

See the macOS extractor for what the two config roots are and why only the
native one is read here. The native root is ``%USERPROFILE%\.grok`` unless
``$GROK_HOME`` moves it.
"""

import logging
from pathlib import Path
from typing import Dict, List, Optional

from ...agent_host_identity import grok_config_file
from ...coding_tool_base import BaseMCPConfigExtractor
from ...mcp_extraction_helpers import (
    extract_project_level_mcp_configs_with_fallback_windows,
)
from ...toml_mcp_helpers import (
    GROK_DIR_NAME,
    collect_grok_global_mcp_configs,
    extract_grok_mcp_from_dir,
    walk_for_grok_toml_mcp_configs,
)
from ...windows_extraction_helpers import (
    scan_windows_user_directories,
    should_skip_path,
)

logger = logging.getLogger(__name__)


class WindowsGrokCliMCPConfigExtractor(BaseMCPConfigExtractor):
    """Extractor for Grok CLI MCP config on Windows systems."""

    def extract_mcp_config(self) -> Optional[Dict]:
        projects: List[Dict] = []
        projects.extend(self._extract_global_configs())
        projects.extend(self._extract_project_level_configs())
        return {"projects": projects} if projects else None

    def _extract_global_configs(self) -> List[Dict]:
        # Enumerates every profile when elevated and this user's alone otherwise,
        # so the own-home entry only adds anything on a filtered-token run.
        homes: List[Path] = []
        scan_windows_user_directories(homes.append)
        homes.append(Path.home())
        return collect_grok_global_mcp_configs(homes)

    def _extract_project_level_configs(self) -> List[Dict]:
        own_config = grok_config_file(Path.home())
        return extract_project_level_mcp_configs_with_fallback_windows(
            Path(Path.home().anchor),
            GROK_DIR_NAME,
            own_config.parent if own_config else None,
            extract_grok_mcp_from_dir,
            walk_for_grok_toml_mcp_configs,
            should_skip_path,
        )
