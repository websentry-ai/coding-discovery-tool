"""Rules extraction for the Grok CLI on Linux systems.

See the macOS extractor for which rules directories the CLI reads and why the
project side is walked here.
"""

import logging
from pathlib import Path
from typing import Dict, List

from ...agent_host_identity import grok_config_dir
from ...cursor_rules_helpers import walk_for_grok_rules_dirs
from ...linux_extraction_helpers import (
    get_linux_user_homes,
    should_skip_path,
    should_skip_system_path,
)

logger = logging.getLogger(__name__)


class LinuxGrokCliRulesExtractor(object):
    """Extractor for the Grok CLI's own project rules on Linux systems."""

    def extract_all_grok_cli_rules(self) -> List[Dict]:
        projects: List[Dict] = []

        def should_skip(item: Path) -> bool:
            return should_skip_path(item) or should_skip_system_path(item)

        for user_home in self._user_homes():
            own_dir = grok_config_dir(user_home)
            try:
                walk_for_grok_rules_dirs(
                    user_home, user_home, projects,
                    own_dir,
                    should_skip, current_depth=0,
                )
            except (PermissionError, OSError) as e:
                logger.debug(f"Skipping {user_home}: {e}")
        return projects

    @staticmethod
    def _user_homes() -> List[Path]:
        """Every home the scan may read, including the scanning user's own.

        ``get_linux_user_homes`` reads ``/etc/passwd``-style homes; a scan run by
        a user it does not list would otherwise skip that user's own rules.
        """
        homes = list(get_linux_user_homes())
        own = Path.home()
        if own not in homes:
            homes.append(own)
        return homes
