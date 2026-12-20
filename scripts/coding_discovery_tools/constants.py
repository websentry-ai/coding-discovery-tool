"""
Constants used across the AI tools discovery system
"""

import os
import stat

# Reparse tags that REDIRECT to another location. Windows-only concept; the
# ``stat`` constants are absent on POSIX (and on some builds), so fall back to
# the documented literals. Cloud placeholders (e.g. OneDrive) are reparse points
# too but are NOT redirects — they must stay traversable or a OneDrive-redirected
# Documents folder would silently stop being scanned.
_IO_REPARSE_TAG_MOUNT_POINT = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
_IO_REPARSE_TAG_SYMLINK = getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C)
_REDIRECTING_REPARSE_TAGS = frozenset({_IO_REPARSE_TAG_MOUNT_POINT, _IO_REPARSE_TAG_SYMLINK})
_HIDDEN_SYSTEM = getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 0x2) | getattr(stat, "FILE_ATTRIBUTE_SYSTEM", 0x4)


def is_symlink_or_junction(path) -> bool:
    """True for POSIX symlinks and Windows symlinks *and directory junctions*.

    ``Path.is_symlink()`` returns False for an NTFS directory junction
    (``IO_REPARSE_TAG_MOUNT_POINT``) — which any user can create with
    ``mklink /J``, no admin required — and ``Path.is_junction()`` only exists on
    Python 3.12+ (this project supports 3.9+). So the reparse tag is inspected
    directly via ``lstat``. Without this, a planted junction bypasses the symlink
    guards and can redirect a privileged/all-user scan into another user's tree.

    Uses a SINGLE ``lstat`` (not ``is_symlink()`` + ``lstat``) because this runs
    once per directory entry of a whole-disk walk — the extra syscall is not free.

    Conservative: any ``lstat`` failure returns True (do not traverse). Never raises.
    """
    try:
        st = os.lstat(path)
    except OSError:
        return True

    # POSIX symlinks (and Windows symlinks, which lstat reports as S_IFLNK).
    if stat.S_ISLNK(st.st_mode):
        return True

    # ``st_reparse_tag`` exists only on Windows; 0 elsewhere -> not a redirect.
    # Junctions come back as S_IFDIR with a MOUNT_POINT tag, so S_ISLNK misses them.
    tag = getattr(st, "st_reparse_tag", 0)
    return bool(tag) and tag in _REDIRECTING_REPARSE_TAGS


def is_link_back_into_drive(entry) -> bool:
    """True if a walk should not descend into this directory: a symlink, or a
    Windows junction that would re-walk folders (see :func:`is_junction_into_drive`).
    Takes an ``os.DirEntry`` (no extra syscall) or a ``Path``. Never raises; an
    unreadable entry is not descended.
    """
    try:
        if isinstance(entry, os.DirEntry):
            return entry.is_symlink() or is_junction_into_drive(entry)
        st = os.lstat(entry)
        return stat.S_ISLNK(st.st_mode) or is_junction_into_drive(entry, st)
    except (OSError, TypeError):
        return True


def is_junction_into_drive(entry, st=None, unreadable: bool = True) -> bool:
    """True for a Windows junction that would re-walk folders: one Windows made
    for compatibility (hidden + system, to the same drive, like a profile's
    ``Application Data``), whose target is walked by its real path, or one to the
    folder holding it or a folder above, which loops. Other junctions, such as repos linked in from
    elsewhere, are walked. ``st`` is the entry's ``lstat`` if already taken.
    Never raises; an unreadable entry (a dangling or offline target) returns
    ``unreadable``."""
    if os.name != "nt":
        return False
    try:
        if st is None:
            st = entry.stat(follow_symlinks=False) if isinstance(entry, os.DirEntry) else os.lstat(entry)
        if getattr(st, "st_reparse_tag", 0) != _IO_REPARSE_TAG_MOUNT_POINT:
            return False
        path = os.path.abspath(os.fspath(entry))
        folder = os.path.dirname(path)
        here = os.stat(folder)
        # A compatibility junction names a folder on its own drive. Check the
        # link's drive letter (C:\Users may itself be a junction to D:) or its
        # volume (the walk may reach a D: profile through C:\Users).
        if st.st_file_attributes & _HIDDEN_SYSTEM == _HIDDEN_SYSTEM:
            link = os.readlink(path)
            if link.startswith("\\\\?\\") and link[5:6] == ":":  # not \\?\Volume{...}
                link = link[4:]
            if (os.path.splitdrive(link)[0].lower() == os.path.splitdrive(path)[0].lower()
                    or os.lstat(link).st_dev == here.st_dev):
                return True
        target = os.stat(path)
        if not target.st_ino:  # the volume reports no file id: identity unknown
            return False
        # Compare folder identity, not path text, up both the walked path and
        # the real one: either may pass through another junction or a mount.
        for folder in {folder, os.path.realpath(folder)}:
            while True:
                here = os.stat(folder)
                if (here.st_dev, here.st_ino) == (target.st_dev, target.st_ino):
                    return True
                parent = os.path.dirname(folder)
                if parent == folder:
                    break
                folder = parent
        return False
    except (OSError, ValueError, TypeError):
        return unreadable


# Invalid serial number values that should be ignored
INVALID_SERIAL_VALUES = [
    "",
    "0",
    "00000000",
    "000000000",
    "0000000000",
    "000000000000",
    "NONE",
    "NA",
    "N/A",
    "UNKNOWN",
    "DEFAULT",
    "DEFAULT STRING",
    "TO BE FILLED BY O.E.M.",
    "TO BE FILLED BY OEM",
    "SERIALNUMBER",
    "SYSTEM SERIAL NUMBER",
    "SERIAL NUMBER",
    "CHASSIS SERIAL NUMBER",
    "SYSTEM MANUFACTURER",
    "NOT APPLICABLE",
    "NOT SPECIFIED",
    "NOT AVAILABLE",
    "OEM",
    "O.E.M.",
    "INVALID",
    "123456789",
    "XXXXXXXX",
    "XXXXXXXXXXXXXX",
]

# Command execution timeouts
COMMAND_TIMEOUT = 30
VERSION_TIMEOUT = 30
AUTH_STATUS_TIMEOUT = 15
KEYCHAIN_TIMEOUT = 5
KEYCHAIN_SERVICE_NAME = "Claude Code-credentials"

# Cursor rules extraction settings
MAX_CONFIG_FILE_SIZE = 50 * 1024  # 50KB in bytes
MAX_SEARCH_DEPTH = 10  # Maximum directory depth to search recursively
SKIP_DIRS = frozenset[str]({
    '.git', 'node_modules', 'venv', '__pycache__', '.venv', 'vendor', '.idea', '.vscode', 'Library', '.Trash', '.cache', 
    'Photos', 'Music', 'Movies', 'Pictures', 'Videos'
})
# System directories to skip when searching from root (macOS/Unix). Helpers
# derive a startswith-prefix tuple from this and rebuild it when it is swapped.
SKIP_SYSTEM_DIRS = frozenset({
    '/System', '/Library', '/private', '/usr', '/bin', '/sbin', '/opt',
    '/var', '/etc', '/tmp', '/cores', '/dev', '/home', '/net', '/Volumes',
    '/.fseventsd', '/.Spotlight-V100', '/.Trashes', '/.vol'
})

# Per-user AI-tool config directories (``~/.<tool>``). A project-rules/skills
# walk must not descend into a DIFFERENT tool's config dir: its contents —
# including installed extension/plugin packages like
# ``~/.antigravity/extensions/<pkg>/.github`` or
# ``~/.codex/.tmp/plugins/<pkg>/.agents/skills`` — belong to that tool, not to
# the scanned user's repositories. Each SKILL.md-reading tool still collects its
# OWN dir because the skills walk passes ``allow = SHARED_SKILL_DIRS | <own
# parent dirs>`` (so e.g. Kilo keeps ``.kilo``, OpenCode keeps ``.opencode``).
# Must list EVERY tool's per-user config dir — an omission lets other tools'
# walks over-collect bundled ``.agents``/``.claude`` skills from it. (Kept
# separate from the scope-classification set in
# ``macos_extraction_helpers._detect_rule_scope`` so scope rules don't change.)
OTHER_TOOL_CONFIG_DIRS = frozenset({
    ".cursor", ".claude", ".windsurf", ".devin", ".antigravity", ".roo", ".cline",
    ".clinerules", ".kilocode", ".kilo", ".gemini", ".codeium", ".junie",
    ".codex", ".opencode", ".copilot", ".grok",
    # NOTE: ``.augment`` is intentionally omitted. The Augment extractor consults
    # this set but passes ``allow=SHARED_SKILL_DIRS`` (not its own ``.augment``),
    # so adding it here would make Augment skip its OWN dir. Add ``.augment`` only
    # once the Augment extractor allows its own parent dir (as the newer per-tool
    # extractors do).
})

# Shared cross-tool skill dirs the Copilot CLI skills walk legitimately collects
# from a repository root (the open Agent Skills convention). Exempted from the
# other-tool-config-dir skip in the SKILLS walk only — rules never read these.
SHARED_SKILL_DIRS = frozenset({".claude", ".agents"})


def traverses_other_tool_config_dir(path, allow=frozenset()):
    """True if any component of ``path`` is another tool's config dir.

    Stops a project walk from descending into a different AI tool's per-user
    config dir (``~/.<tool>``) — e.g. ``~/.antigravity/extensions/<pkg>`` —
    whose bundled ``.github``/``.claude`` files are that tool's, not the scanned
    user's projects. ``allow`` names dirs to NOT skip: the skills walk passes
    ``SHARED_SKILL_DIRS`` (``.claude``/``.agents``) it must still collect from a
    real repo root. Operates on ``path.parts`` so it is OS-agnostic.
    """
    skip = OTHER_TOOL_CONFIG_DIRS - allow
    return any(part in skip for part in path.parts)

# Cursor plan detection
CURSOR_DB_TIMEOUT = 5  # seconds
CURSOR_PLAN_KEY = "cursorAuth/stripeMembershipType"

# User filtering constants
MACOS_MIN_HUMAN_UID = 500
MACOS_SKIP_USER_DIRS = frozenset({"Shared"})
NON_INTERACTIVE_SHELLS = frozenset({
    "/usr/bin/false", "/usr/sbin/nologin", "/dev/null",
    "/bin/false", "/sbin/nologin",
})
DSCL_TIMEOUT = 5
WINDOWS_SKIP_USER_DIRS = frozenset({
    "Public", "Default", "Default User", "All Users", "TEMP",
})
_WINDOWS_SKIP_USER_DIRS_LOWER = frozenset(name.lower() for name in WINDOWS_SKIP_USER_DIRS)


def is_skipped_windows_user_dir(name: str) -> bool:
    """Whether ``name`` is a Windows-owned profile folder rather than a person's.

    Windows paths are case-insensitive and ``ProfileImagePath`` records whatever
    casing created the profile, so the names are matched case-insensitively.
    """
    return name.lower() in _WINDOWS_SKIP_USER_DIRS_LOWER


def scan_dir_entries(directory):
    """``os.scandir`` as a drop-in for ``Path.iterdir()`` in the scan walks.

    Yields ``DirEntry``, whose ``is_dir()``/``is_file()``/``is_symlink()`` read
    the dirent instead of re-stat-ing -- the same predicates on a ``Path`` cost a
    syscall each, and Windows ``stat`` is ~63us. Raises exactly where
    ``iterdir()`` did, so callers keep their existing error handling.

    On Windows a junction that would re-walk folders is left out (see
    :func:`is_junction_into_drive`), so no walk loops through one. One that
    can't be judged (a dangling target) stays listed, as before.
    """
    with os.scandir(directory) as it:
        for entry in it:
            if not is_junction_into_drive(entry, unreadable=False):
                yield entry


GITHUB_COPILOT_GROUP_ID = "github-copilot"
