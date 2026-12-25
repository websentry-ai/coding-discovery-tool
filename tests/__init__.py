"""Test-package setup, imported by both pytest and `unittest discover` (CI).

Lives here, not conftest.py — `unittest discover` doesn't load conftest.
"""

import atexit
import os
import shutil
import tempfile
from unittest.mock import patch

# Sentry and its GlitchTip copy are off for every test process and its children unless a test sets a DSN itself.
os.environ.setdefault("AI_DISCOVERY_SENTRY_DSN", "")

# The cache settles on ~/.unbound when it is imported, so it is imported with a throwaway home: no test may touch
# the real one. The single-server script loads its own copy of it, by another name.
_home = tempfile.mkdtemp(prefix="ai-discovery-test-home-")
atexit.register(shutil.rmtree, _home, ignore_errors=True)
with patch.dict(os.environ, {"HOME": _home, "USERPROFILE": _home}):
    import scripts.coding_discovery_tools.cache  # noqa: F401
    import scripts.coding_discovery_tools.scan_single_mcp_server  # noqa: F401

# Stub the MCP scanner so config-parsing tests don't spawn real subprocesses.
patch(
    "scripts.coding_discovery_tools.mcp_extraction_helpers._scan_servers_in_mapping",
    return_value={},
).start()

# Hook discovery reads every enumerated home's hook configs; keep the developer's real ones out of
# tool-processing tests (hook extraction is tested with explicit homes in test_hooks_extraction).
patch("scripts.coding_discovery_tools.ai_tools_discovery._scan_user_homes", return_value=[]).start()

# Redirect the report retry queue to a throwaway temp file for the whole session
# so no test can touch the real /var/tmp queue. setdefault lets a test override it.
_queue_dir = tempfile.mkdtemp(prefix="ai-discovery-test-queue-")
atexit.register(shutil.rmtree, _queue_dir, ignore_errors=True)
os.environ.setdefault(
    "AI_DISCOVERY_QUEUE_FILE",
    os.path.join(_queue_dir, "ai-discovery-queue.json"),
)
