"""Test-package setup, imported by both pytest and `unittest discover` (CI).

Lives here, not conftest.py — `unittest discover` doesn't load conftest.
"""

import atexit
import os
import shutil
import tempfile
from unittest.mock import patch

# Sentry is off for every test process and its children unless a test sets a DSN itself.
os.environ.setdefault("AI_DISCOVERY_SENTRY_DSN", "")

# Stub the MCP scanner so config-parsing tests don't spawn real subprocesses.
patch(
    "scripts.coding_discovery_tools.mcp_extraction_helpers._scan_servers_in_mapping",
    return_value={},
).start()

# Hook discovery reads every enumerated home's hook configs; keep the developer's real ones out of
# tool-processing tests (hook extraction is tested with explicit homes in test_hooks_extraction).
patch("scripts.coding_discovery_tools.ai_tools_discovery._scan_user_homes", return_value=[]).start()

# The GlitchTip copy of Sentry events stays off unless a test turns it on.
patch("scripts.coding_discovery_tools.utils._GLITCHTIP_DSN", "").start()

# Redirect the report retry queue to a throwaway temp file for the whole session
# so no test can touch the real /var/tmp queue. setdefault lets a test override it.
_queue_dir = tempfile.mkdtemp(prefix="ai-discovery-test-queue-")
atexit.register(shutil.rmtree, _queue_dir, ignore_errors=True)
os.environ.setdefault(
    "AI_DISCOVERY_QUEUE_FILE",
    os.path.join(_queue_dir, "ai-discovery-queue.json"),
)
