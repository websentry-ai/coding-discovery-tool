"""Which brand a Cursor install reports, decided by its version.

The editor renamed to Grok Build in 3.32, and the vendor's own packages are what
establish it: the 3.32 Linux package installs a ``grok-build`` launcher
unconditionally and keeps ``cursor`` only inside a conditional, while 3.31
installs ``cursor`` alone. The 3.32 macOS build ships as ``Grok Build.app``.

The version therefore identifies the brand on every platform, which no path
does. Linux keeps the same package name (``cursor``) and the same install
directory (``/usr/share/cursor``) across the rename, and Windows keeps its
directory and executable names, so on those two platforms nothing in a path
distinguishes the brands at all.

A path can also disagree with the build sitting at it. An in-place update can
leave a copy of the bundle under the old name holding current content, and a
managed deployment may install a current build wherever it likes. Reading the
version avoids having to predict either.
"""

import re
from typing import Optional, Tuple

CURSOR_NAME = "Cursor"
GROK_BUILD_NAME = "Grok Build"

# The first release that ships as Grok Build. Compared as (major, minor) so a
# patch release cannot fall on the wrong side of it.
_GROK_BUILD_FIRST = (3, 32)

_LEADING_VERSION = re.compile(r"(\d+)\.(\d+)")


def _major_minor(version: Optional[str]) -> Optional[Tuple[int, int]]:
    """``(major, minor)`` from a version string, or None when it has none.

    Matches the first ``N.N`` rather than requiring the whole string to be a
    version: the probes feed this values like ``3.32.24`` and occasionally a
    whole ``--version`` line.
    """
    if not version:
        return None
    match = _LEADING_VERSION.search(str(version))
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def cursor_brand_for_version(version: Optional[str],
                             default: str = CURSOR_NAME) -> str:
    """The brand ``version`` ships under, or ``default`` when it cannot be read.

    An unreadable version returns ``default`` so a failed version probe cannot
    rename a tool: the caller keeps whatever answer it had without this.
    """
    parts = _major_minor(version)
    if parts is None:
        return default
    return GROK_BUILD_NAME if parts >= _GROK_BUILD_FIRST else CURSOR_NAME
