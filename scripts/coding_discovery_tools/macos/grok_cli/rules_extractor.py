"""Rules extraction for the Grok CLI on macOS systems.

The CLI keeps its own rules as ``*.md`` files under ``<grok home>/rules/`` and
``<project>/.grok/rules/``, both of which the vendor documents as always
scanned -- unlike the Cursor directories it also reads, which a compatibility
setting can turn off. The global pass runs beside the global ``AGENTS.md``; this
extractor covers the project side, walking for the same ``.grok`` directories
the native MCP extractor walks for.
"""

from pathlib import Path
from typing import Dict, List

from ...agent_host_identity import grok_config_dir
from ...cursor_rules_helpers import (
    extract_grok_rules_from_dir,
    walk_for_grok_rules_dirs,
)
from ...macos_extraction_helpers import (
    extract_project_level_mcp_configs_with_fallback,
    should_skip_path,
    should_skip_system_path,
)
from ...toml_mcp_helpers import GROK_DIR_NAME


class MacOSGrokCliRulesExtractor(object):
    """Extractor for the Grok CLI's own project rules on macOS systems."""

    def extract_all_grok_cli_rules(self) -> List[Dict]:
        def should_skip(item: Path) -> bool:
            return should_skip_path(item) or should_skip_system_path(item)

        # Only this user's global dir is excluded by the walk; another user's is
        # pruned already, because the walk skips every home-level hidden dir.
        own_dir = grok_config_dir(Path.home())
        return extract_project_level_mcp_configs_with_fallback(
            Path("/"),
            GROK_DIR_NAME,
            own_dir,
            extract_grok_rules_from_dir,
            walk_for_grok_rules_dirs,
            should_skip,
        )
