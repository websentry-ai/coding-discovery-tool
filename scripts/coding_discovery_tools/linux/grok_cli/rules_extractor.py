"""Rules extraction for the Grok CLI on Linux systems.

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
from ...linux_extraction_helpers import (
    build_project_list,
    get_linux_user_homes,
    should_skip_path,
    should_skip_system_path,
)

logger = logging.getLogger(__name__)


class LinuxGrokCliRulesExtractor(object):
    """Extractor for the Grok CLI's own project rules on Linux systems."""

    def extract_all_grok_cli_rules(self) -> List[Dict]:
        def should_skip(item: Path) -> bool:
            return should_skip_path(item) or should_skip_system_path(item)

        projects_by_root: Dict[str, List[Dict]] = {}
        homes = list(get_linux_user_homes())
        own = Path.home()
        if own not in homes:
            homes.append(own)
        for user_home in homes:
            try:
                found = collect_grok_project_rules(
                    user_home, should_skip, is_home_dotdir_descendant,
                    dispatch_matches, _MCP_PROJECT_SKIP_ID,
                    grok_config_dir(user_home),
                )
            except (PermissionError, OSError) as e:
                logger.debug(f"Skipping {user_home}: {e}")
                continue
            for root, rules in found.items():
                projects_by_root.setdefault(root, []).extend(rules)
        return build_project_list(projects_by_root)
