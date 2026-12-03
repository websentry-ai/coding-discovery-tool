"""Cursor IDE detection for Linux."""

import logging
import os
import shutil
from pathlib import Path
from typing import Dict, List, Optional

from ...coding_tool_base import BaseToolDetector
from ...constants import VERSION_TIMEOUT
from ...cursor_brand import cursor_brand_for_version
from ...utils import (install_from_lookup, run_command, extract_version_number,
                      _running_as_root, _which_no_cwd)
from ...linux_extraction_helpers import get_linux_user_homes

logger = logging.getLogger(__name__)

# Since the rebrand the package creates ``grok-build`` unconditionally and
# ``cursor`` only inside a conditional, so both names are searched and neither is
# relied on alone. Neither name identifies the brand: the package is still called
# ``cursor`` and still installs to ``/usr/share/cursor`` either side of the
# rename, which is why the version decides what gets reported. The legacy name
# leads because it is the one present in every version.
_BINARY_NAMES = ("cursor", "grok-build")

# Common Cursor install locations on Linux.
_SYSTEM_PATHS = [
    Path("/usr/bin/cursor"),
    Path("/usr/bin/grok-build"),
    Path("/usr/local/bin/cursor"),
    Path("/usr/local/bin/grok-build"),
    Path("/opt/cursor/cursor"),
    Path("/usr/share/cursor/bin/grok-build"),
]
# Searched to decide an install is present. Presence is a stat, so a path here
# costs nothing to add; executing one is a separate decision made in
# ``_USER_VERSION_PATHS``.
_USER_RELATIVE_PATHS = [
    Path(".local/bin/cursor"),
    Path(".local/bin/grok-build"),
    Path(".local/share/cursor/cursor"),
    Path(".local/share/Cursor/cursor"),
]

# The subset the version probe may execute. A privileged scan runs these, and a
# path under someone's home is content that user controls, so the rebrand adds
# no new candidate here: `.local/bin/grok-build` stays detection-only until the
# probe stops executing user-owned files altogether. The entries that remain are
# unchanged, long-standing behaviour, not an endorsement of it.
_USER_VERSION_PATHS = [
    Path(".local/bin/cursor"),
    Path(".local/share/cursor/cursor"),
    Path(".local/share/Cursor/cursor"),
]


class LinuxCursorDetector(BaseToolDetector):
    """Cursor IDE detector for Linux systems."""

    @property
    def tool_name(self) -> str:
        return "Cursor"

    def _found(self, install_path: str) -> Dict:
        """One install, with the brand its version says it is.

        The version probe runs once per detection rather than once per candidate
        branch: it executes a binary, so repeating it is not free.
        """
        version = self.get_version()
        return {
            "name": cursor_brand_for_version(version, default=self.tool_name),
            "version": version,
            "install_path": install_path,
        }

    def detect(self) -> Optional[Dict]:
        # 1. PATH check
        for name in _BINARY_NAMES:
            which_out = install_from_lookup(run_command(["which", name], VERSION_TIMEOUT))
            if which_out:
                return self._found(which_out.strip())

        # 2. System-wide paths
        for p in _SYSTEM_PATHS:
            if p.exists() and p.is_file():
                return self._found(str(p))

        # 3. Per-user binary paths.
        # NOTE: do NOT fall back to ``~/.cursor`` existence — that config dir
        # survives uninstall and is shared with Cursor CLI / rules tooling, so it
        # would report a phantom Cursor after the IDE is gone. The macOS/Windows
        # detectors gate on the app/binary only; match them.
        for user_home in get_linux_user_homes():
            for rel in _USER_RELATIVE_PATHS:
                p = user_home / rel
                if p.exists() and p.is_file():
                    return self._found(str(p))

        return None

    @staticmethod
    def _version_from(binary) -> Optional[str]:
        """The version a launcher reports, resolved before it is run.

        The rebrand ships ``grok-build`` as an ``update-alternatives`` symlink
        onto the ``cursor`` executable, and under root the exec guard refuses a
        launcher whose resolved name differs from its own -- a vendor rename it
        cannot tell from an impersonation. So the link is followed only when it
        lands on one of this product's own launcher names, which is all the
        rename ever does -- the whole name, since ``cursor.sh`` is not one of
        them.

        Following it unconditionally would hand the choice of binary to whoever
        planted the link: a root scan reads launcher paths under every home, so
        any account could point one at an unrelated root-owned executable and
        have it run. Off our own names the original path is kept and the guard
        refuses it, exactly as before.
        """
        probe = str(binary)
        resolved = os.path.realpath(probe)
        if Path(resolved).name in _BINARY_NAMES:
            probe = resolved
        out = run_command([probe, "--version"], VERSION_TIMEOUT)
        return extract_version_number(out) if out else None

    def get_version(self) -> Optional[str]:
        for binary in _SYSTEM_PATHS:
            try:
                if binary.exists():
                    version = self._version_from(binary)
                    if version:
                        return version
            except Exception:
                continue

        for user_home in get_linux_user_homes():
            for rel in _USER_VERSION_PATHS:
                binary = user_home / rel
                try:
                    if binary.exists():
                        version = self._version_from(binary)
                        if version:
                            return version
                except Exception:
                    continue

        # A bare argv[0] is passed through unchecked -- the exec guard only vets
        # absolute paths -- so a root scan resolves the name first. Unprivileged
        # there is nothing to escalate, and the guard would refuse a
        # group-writable ancestor (/nix/store's normal layout), costing the
        # version and reporting a 3.32 box as Cursor.
        resolve = _which_no_cwd if _running_as_root() else shutil.which
        for name in _BINARY_NAMES:
            try:
                resolved = resolve(name)
                if not resolved:
                    continue
                version = self._version_from(resolved)
                if version:
                    return version
            except Exception:
                continue
        return None

    def extract_all_cursor_rules(self) -> List[Dict]:
        from .cursor_rules_extractor import LinuxCursorRulesExtractor
        return LinuxCursorRulesExtractor().extract_all_cursor_rules()
