"""Which agent the ``cursor-agent`` / ``grok`` / ``agent`` commands really run.

The Cursor CLI can turn itself into the Grok CLI. ``cursor-agent update
--channel grok`` installs an agent host under the Grok home and repoints the
commands ``agent``, ``grok`` and ``cursor-agent`` at it, **keeping their
names**; ``--channel cursor`` undoes it. Separately, ``x.ai/cli/install.sh``
lands the same agent host with no Cursor CLI involved.

So a command name proves nothing about the product behind it, and
``cursor-agent`` is the name that actively misleads, because it survives the
switch. Only where the real file lives settles it:

====================================  ============
Real path of the command              Product
====================================  ============
``<grok home>/...``                   the Grok CLI
``~/.local/share/cursor-agent/...``   the Cursor CLI
anything else                         undecided
====================================  ============

``undecided`` is deliberate rather than a gap. An unrecognised layout leaves
the caller's existing verdict alone, so a future change in either vendor's
install shape can cost us a label we would have improved, never an install we
already report.

Stdlib only: this module runs on customer machines.
"""

import os
import re
import shutil
from pathlib import Path
from typing import List, Mapping, Optional

from .path_containment import home_for_path, is_within, owned_boundary
from .utils import _is_own_passwd_home

#: What a switched or freshly installed Grok CLI reports as.
GROK_CLI_TOOL_NAME = "Grok CLI"

#: Verdicts from :func:`agent_command_product`.
PRODUCT_GROK = "grok"
PRODUCT_CURSOR_CLI = "cursor-cli"

#: Commands the switch takes over, so each one can carry either product.
SWITCHABLE_COMMANDS = ("cursor-agent", "grok", "agent")

#: The switch names the agent host after its version; a fresh install does not.
#: Three numeric parts only, matching the vendor's own check on this filename —
#: widening it to accept a prerelease suffix would instead swallow the platform
#: that follows, turning 1.0.82-darwin-arm64 into the version "1.0.82-darwin".
_AGENT_HOST_VERSION = re.compile(r"^agent-host-(\d+\.\d+\.\d+)-")


def _real(path) -> str:
    """Normalised real path, matching how ``path_containment`` compares."""
    return os.path.normcase(os.path.realpath(str(path)))


def _rooted_override(env: Mapping[str, str], name: str) -> Optional[Path]:
    """An override directory, counted only when it names one from a root.

    A working-directory-relative one names whatever sits under the scan's own
    cwd, which is not where the CLI ran, and no home test can see through it --
    so an unrelated directory would be read and keyed to this user.

    Rooted is the test. ``is_absolute`` is too strict, calling ``\\opt\\grok``
    relative because it is rooted on the current drive rather than naming one;
    ``anchor`` is too loose, accepting ``C:temp``, which has a drive and is still
    resolved against the working directory on it.
    """
    value = (env.get(name) or "").strip()
    if not value:
        return None
    candidate = Path(value)
    return candidate if candidate.root else None


def grok_home(user_home, environ: Optional[Mapping[str, str]] = None) -> Path:
    """The Grok CLI's config root, ``$GROK_HOME`` or ``~/.grok``.

    The config root only. ``$GROK_HOME`` does not move the install: the switch
    leaves the agent host in ``~/.grok/bin`` and keeps the commands pointing
    there, so use :func:`_grok_install_boundaries` to decide what a command runs.
    """
    env = os.environ if environ is None else environ
    override = _rooted_override(env, "GROK_HOME")
    return override if override is not None else Path(user_home) / ".grok"


def grok_bin_dir(user_home, environ: Optional[Mapping[str, str]] = None) -> Path:
    """Where a fresh install puts ``grok``, ``$GROK_BIN_DIR`` or ``<grok home>/bin``."""
    env = os.environ if environ is None else environ
    override = _rooted_override(env, "GROK_BIN_DIR")
    return override if override is not None else grok_home(user_home, env) / "bin"


def cursor_cli_install_roots(user_home) -> List[Path]:
    """Where the Cursor CLI keeps its own versioned builds, per platform.

    Both candidates are returned regardless of the running platform: a root or
    MDM scan walks other users' homes, and ``LOCALAPPDATA`` then names the
    scanner's home rather than the home being scanned.
    """
    home = Path(user_home)
    return [
        home / ".local" / "share" / "cursor-agent",
        home / "AppData" / "Local" / "cursor-agent",
    ]


def _grok_install_boundaries(
    user_home,
    environ: Optional[Mapping[str, str]] = None,
) -> List[str]:
    """Real paths a Grok CLI install can legitimately live under.

    Both roots, because ``$GROK_HOME`` moves the config and not the install: the
    switch leaves the agent host at ``~/.grok/bin/agent-host`` and keeps ``grok``
    pointing there whatever the variable says. Reading the install out of the
    relocated root alone found nothing, so a user who sets it had their switched
    CLI reported as an unswitched Cursor CLI -- the device left the inventory
    rather than changing which product it reported.

    Each root on its own terms. The default has to resolve inside the home it was
    built from: a user can point their own ``~/.grok`` at another user's, and a
    root scan would otherwise credit that install, and its version, to whoever
    planted the link. An explicit relocation is a deliberate act and is taken as
    given -- for the account that set it, as in :func:`grok_config_dir`: the
    variable describes this process, so a privileged scan would otherwise credit
    every home it walks with the scanner's own relocation.
    """
    if environ is None:
        environ = os.environ if _is_own_passwd_home(Path(user_home)) else {}
    env = environ
    roots = []
    default = owned_boundary(user_home, Path(user_home) / ".grok")
    if default is not None:
        roots.append(default)
    if _rooted_override(env, "GROK_HOME") is not None:
        relocated = _real(grok_home(user_home, env))
        if relocated not in roots:
            roots.append(relocated)
    return roots


def grok_config_dir(user_home, environ: Optional[Mapping[str, str]] = None) -> Optional[Path]:
    """One user's Grok config directory, or None when it is not theirs.

    Two rules, both needed. ``$GROK_HOME`` describes the account this process
    runs as, so it is honoured for that account's own home and ignored for the
    other homes a privileged scan walks, which would otherwise all be credited
    with the scanner's relocation; privilege alone is no reason to ignore it,
    which only costs a privileged scan its own config. And it must resolve inside
    that user's own home, because a report carries only projects under the home
    it belongs to.

    A ``$GROK_HOME`` out of every home is still this account's own config, so it
    is read and keyed to the home that owns the account. A root the account did
    not declare, or one naming a DIFFERENT home, is refused: a default root that
    lands outside the home is a link, and the config it points at is not this
    user's.

    Returned as the path a reader would recognise, not resolved, because that is
    what the report keys projects by. Resolve it for a containment boundary.
    """
    if environ is None:
        environ = os.environ if _is_own_passwd_home(Path(user_home)) else {}
    config_dir = grok_home(user_home, environ)
    if owned_boundary(user_home, config_dir):
        return config_dir
    # Only an override is a relocation the account declared, and only the account
    # being scanned can set one. A default root that lands outside the home got
    # there by a link, which on a root scan may point into another user's files.
    if _rooted_override(environ, "GROK_HOME") is None:
        return None
    # Both spellings: macOS resolves ``/home`` through a firmlink, so the
    # resolved path alone would not show that one named another user's home.
    for named in (config_dir, _real(config_dir)):
        other_home = home_for_path(named)
        if other_home is not None and _real(other_home) != _real(user_home):
            return None
    return config_dir


def agent_command_product(
    binary,
    user_home,
    environ: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """Which product ``binary`` runs, by where it really lives.

    Returns :data:`PRODUCT_GROK`, :data:`PRODUCT_CURSOR_CLI`, or ``None`` when
    the layout is not one we recognise.
    """
    try:
        target = _real(binary)
    except (OSError, ValueError):
        return None

    for boundary in _grok_install_boundaries(user_home, environ):
        if is_within(target, boundary):
            return PRODUCT_GROK
    for root in cursor_cli_install_roots(user_home):
        if is_within(target, _real(root)):
            return PRODUCT_CURSOR_CLI
    return None


def grok_cli_candidates(
    user_home,
    environ: Optional[Mapping[str, str]] = None,
) -> List[Path]:
    """Paths a Grok CLI may be reachable at, most specific first.

    ``<grok bin>/grok`` is a fresh install. The three switchable commands in
    ``~/.local/bin`` are a Cursor CLI that switched, and each still has to be
    confirmed with :func:`agent_command_product` because the same names carry
    an unswitched Cursor CLI.

    The agent host itself is deliberately not a candidate. A switch points all
    three of those commands at it, so it is already reachable through them --
    while switching back restores the commands and leaves the agent host behind,
    where treating it as an install reported the device as both products at once.

    Both ``~/.grok/bin`` and any relocated bin directory are tried, because
    ``$GROK_HOME`` moves the config root and not an install already in the
    default one.
    """
    bin_dir = grok_bin_dir(user_home, environ)
    bin_dirs = [bin_dir]
    default_bin = Path(user_home) / ".grok" / "bin"
    if _real(default_bin) != _real(bin_dir):
        bin_dirs.append(default_bin)
    candidates = [d / name for d in bin_dirs for name in ("grok", "grok.exe")]
    local_bin = Path(user_home) / ".local" / "bin"
    candidates += [local_bin / name for name in SWITCHABLE_COMMANDS]
    return candidates


def find_grok_cli_binary_for_user(
    user_home,
    environ: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """The Grok CLI command for ``user_home``, or None.

    Every candidate is confirmed by where it really points, never by its name,
    because the three switchable commands carry an unswitched Cursor CLI just as
    readily. Executability is checked the POSIX way only: on Windows ``X_OK`` is
    true for any file, so it cannot tell a binary from a text file.
    """
    for candidate in grok_cli_candidates(user_home, environ):
        try:
            if not candidate.exists():
                continue
            if os.name != "nt" and not os.access(str(candidate), os.X_OK):
                continue
            if agent_command_product(candidate, user_home, environ) == PRODUCT_GROK:
                return str(candidate)
        except (PermissionError, OSError):
            continue
    return None


def find_grok_cli_on_path(
    user_home,
    environ: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """A switched command reachable on ``PATH``, wherever it was installed.

    The switch keeps the path the Cursor CLI already occupied, which need not be
    one of the names :func:`grok_cli_candidates` knows. Whatever is withheld as
    not-Cursor has to be reported here, or a switched device leaves the
    inventory instead of changing which product it reports.
    """
    for name in SWITCHABLE_COMMANDS:
        found = shutil.which(name)
        if found and agent_command_product(found, user_home, environ) == PRODUCT_GROK:
            return found
    return None


def version_from_agent_host_link(binary) -> Optional[str]:
    """Version of a switched install, from the agent host file it points at.

    The switch downloads ``agent-host-<version>-<platform>`` and links the
    command at it, so the version is readable without executing anything. A
    fresh install downloads ``grok-<platform>`` with no version in the name,
    and gets ``None`` here.
    """
    try:
        basename = os.path.basename(_real(binary))
    except (OSError, ValueError):
        return None
    match = _AGENT_HOST_VERSION.match(basename)
    return match.group(1) if match else None
