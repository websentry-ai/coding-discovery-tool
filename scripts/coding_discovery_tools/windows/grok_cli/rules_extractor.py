"""Rules extraction for the Grok CLI on Windows systems.

The CLI keeps its own rules as ``*.md`` files under ``<grok home>/rules/`` and
``<project>/.grok/rules/``, both of which the vendor documents as always
scanned -- unlike the Cursor directories it also reads, which a compatibility
setting can turn off. The global pass runs beside the global ``AGENTS.md``; this
extractor covers the project side.
"""

import logging
from pathlib import Path
from typing import Dict, List

from ...agent_host_identity import grok_config_dir
from ...cursor_rules_helpers import collect_grok_project_rules
from ...mcp_extraction_helpers import _MCP_PROJECT_SKIP_ID, is_home_dotdir_descendant
from ...project_dir_index import dispatch_matches
from ...windows_extraction_helpers import (
    build_project_list,
    should_skip_path,
)

logger = logging.getLogger(__name__)


class WindowsGrokCliRulesExtractor(object):
    """Extractor for the Grok CLI's own project rules on Windows systems."""

    def extract_all_grok_cli_rules(self) -> List[Dict]:
        try:
            projects_by_root = collect_grok_project_rules(
                Path(Path.home().anchor), should_skip_path,
                is_home_dotdir_descendant, dispatch_matches,
                _MCP_PROJECT_SKIP_ID, grok_config_dir(Path.home()),
            )
        except (PermissionError, OSError) as e:
            logger.debug(f"Grok CLI project rules walk stopped: {e}")
            return []
        return build_project_list(projects_by_root)
