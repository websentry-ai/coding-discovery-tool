r"""Rules extraction for the Grok CLI on Windows systems.

See the macOS extractor for which rules directories the CLI reads and why the
project side is walked here. The native root is ``%USERPROFILE%\.grok`` unless
``$GROK_HOME`` moves it.
"""

from pathlib import Path
from typing import Dict, List

from ...agent_host_identity import grok_config_dir
from ...cursor_rules_helpers import (
    extract_grok_rules_from_dir,
    walk_for_grok_rules_dirs,
)
from ...mcp_extraction_helpers import (
    extract_project_level_mcp_configs_with_fallback_windows,
)
from ...toml_mcp_helpers import GROK_DIR_NAME
from ...windows_extraction_helpers import should_skip_path


class WindowsGrokCliRulesExtractor(object):
    """Extractor for the Grok CLI's own project rules on Windows systems."""

    def extract_all_grok_cli_rules(self) -> List[Dict]:
        own_dir = grok_config_dir(Path.home())
        return extract_project_level_mcp_configs_with_fallback_windows(
            Path(Path.home().anchor),
            GROK_DIR_NAME,
            own_dir,
            extract_grok_rules_from_dir,
            walk_for_grok_rules_dirs,
            should_skip_path,
        )
