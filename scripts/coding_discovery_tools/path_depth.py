"""Depth of a path below a root, without ``Path.relative_to``.

Every folder walker limits how deep it goes with
``len(item.relative_to(root).parts)``, once per directory entry. On CPython
3.12 ``relative_to`` builds a Path object for every parent of ``item``, which
made that one line the biggest CPU cost of a scan. ``relative_depth`` gives the
same number by comparing the two paths as strings.

It matches ``relative_to`` exactly: it raises ValueError in the same cases, and
on Windows it compares case-insensitively and accepts either slash. Inputs it
cannot settle with a prefix check (a relative root, a Windows root with no
drive letter such as a UNC share, a POSIX ``//`` anchor) go through
``relative_to`` itself, so they keep its exact behaviour, only not its cost.

Stdlib only: this module runs on customer machines.
"""

import os
from pathlib import PurePath, PurePosixPath, PureWindowsPath
from typing import Union

PathLike = Union[str, "os.PathLike[str]"]

_IS_WINDOWS = os.name == "nt"


def relative_depth(item: PathLike, root: PathLike, *, windows: bool = _IS_WINDOWS) -> int:
    """Return ``len(PurePath(item).relative_to(root).parts)``, computed on strings.

    ``windows`` selects Windows path rules and defaults to the running OS; it
    exists so tests can check both rule sets on any machine.

    Raises ValueError when ``item`` is not ``root`` or below it, like
    ``relative_to``.
    """
    flavour = PureWindowsPath if windows else PurePosixPath
    s = _normalized(item, flavour)
    r = _normalized(root, flavour)
    if windows:
        # WindowsPath.relative_to ignores case (str.lower) and accepts either
        # slash; Windows paths are already backslashed by _normalized.
        sep = "\\"
        s, r = s.lower(), r.lower()
        # Fast path only for a drive root ("c:\\...") and an item with no
        # other colon. Colons elsewhere (an extended "\\\\?\\" prefix, or a
        # name pathlib would re-read as a drive) and roots with no drive
        # letter (UNC shares, "\\", "c:") follow pathlib's anchor rules.
        fast = (
            len(r) >= 3 and r[1] == ":" and r[2] == sep
            and r.find(":", 2) == -1 and s.find(":", 2) == -1
        )
    else:
        # Fast path only for an absolute root. POSIX keeps a leading "//" as
        # its own anchor, and relative roots are rare.
        sep = "/"
        fast = r[:1] == sep and r[1:2] != sep and s[:2] != "//"
    if not fast:
        return len(flavour(item).relative_to(root).parts)

    if s == r:
        return 0
    prefix = r if r.endswith(sep) else r + sep
    if not s.startswith(prefix):
        raise ValueError(f"{os.fspath(item)!r} is not in the subpath of {os.fspath(root)!r}")
    rest = s[len(prefix):].strip(sep)
    return rest.count(sep) + 1 if rest else 0


def _normalized(path: PathLike, flavour: type) -> str:
    """String form of ``path`` as the given path flavour would print it.

    Path objects are already normalized, so their string is used as is (the
    fast path the walkers take). Plain strings go through the flavour once, so
    that doubled slashes, ``.`` parts and trailing slashes count the same way
    ``relative_to`` counts them.
    """
    if isinstance(path, PurePath) and (
        isinstance(path, PureWindowsPath) == (flavour is PureWindowsPath)
    ):
        return str(path)
    return str(flavour(path))
