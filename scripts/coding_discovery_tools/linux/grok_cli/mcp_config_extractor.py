"""MCP config extraction for the Grok CLI on Linux systems.

See the macOS extractor for what the two config roots are and why only the
native one is read here.
"""

import logging
from pathlib import Path
from typing import Dict, List, Optional

from ...agent_host_identity import grok_config_file
from ...coding_tool_base import BaseMCPConfigExtractor
from ...linux_extraction_helpers import (
    get_linux_user_homes,
    should_skip_path,
    should_skip_system_path,
)
from ...toml_mcp_helpers import (
    collect_grok_global_mcp_configs,
    walk_for_grok_toml_mcp_configs,
)

logger = logging.getLogger(__name__)


class LinuxGrokCliMCPConfigExtractor(BaseMCPConfigExtractor):
    """Extractor for Grok CLI MCP config on Linux systems."""

    def extract_mcp_config(self) -> Optional[Dict]:
        projects: List[Dict] = []
        projects.extend(self._extract_global_configs())
        projects.extend(self._extract_project_level_configs())
        return {"projects": projects} if projects else None

    def _extract_global_configs(self) -> List[Dict]:
        return collect_grok_global_mcp_configs(self._user_homes())

    def _extract_project_level_configs(self) -> List[Dict]:
        configs: List[Dict] = []

        def should_skip(item: Path) -> bool:
            return should_skip_path(item) or should_skip_system_path(item)

        for user_home in self._user_homes():
            own_config = grok_config_file(user_home)
            try:
                walk_for_grok_toml_mcp_configs(
                    user_home, user_home, configs,
                    own_config.parent if own_config else None,
                    should_skip, current_depth=0,
                )
            except (PermissionError, OSError) as e:
                logger.debug(f"Skipping {user_home}: {e}")
        return configs

    @staticmethod
    def _user_homes() -> List[Path]:
        """Every home the scan may read, including the scanning user's own.

        ``get_linux_user_homes`` reads ``/etc/passwd``-style homes; a scan run by
        a user it does not list would otherwise skip that user's own config.
        """
        homes = list(get_linux_user_homes())
        own = Path.home()
        if own not in homes:
            homes.append(own)
        return homes
