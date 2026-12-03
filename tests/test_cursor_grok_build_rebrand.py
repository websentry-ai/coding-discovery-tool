"""Cursor ships as Grok Build after the rebrand; both layouts must be detected.

Only the application bundle was renamed. The bundle id, the executable inside
it, ``~/.cursor`` and the ``cursor-agent`` CLI are unchanged, so this is one
editor under a new label rather than a second tool. Nobody is forced to update,
so every check has to accept either name.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.coding_discovery_tools.vscode_extension_helpers import (  # noqa: E402
    VSCODE_EDITOR_DISPLAY_NAMES, VSCODE_EDITOR_KEYS, VSCODE_EDITOR_ROW_LABELS,
    vscode_family_editor_dirs,
)

class TheRenameDidNotCreateASecondEditor(unittest.TestCase):

    def test_the_editor_keeps_one_key(self):
        self.assertIn("Cursor", VSCODE_EDITOR_KEYS)
        self.assertNotIn("Grok Build", VSCODE_EDITOR_KEYS)

    def test_an_extension_host_row_keeps_the_stable_label(self):
        """The user-data dir name does not rebrand, so a hosted row cannot tell an
        updated install from an un-updated one; it keeps the stable label."""
        self.assertEqual("Cursor", VSCODE_EDITOR_DISPLAY_NAMES["Cursor"])

    def test_no_row_label_hardcodes_the_new_brand(self):
        self.assertEqual(0, sum(1 for name in VSCODE_EDITOR_DISPLAY_NAMES.values()
                                if "Grok Build" in name))


class DetectorsAcceptBothBundles(unittest.TestCase):

    def test_macos_detector_lists_both_bundles(self):
        from scripts.coding_discovery_tools.macos.cursor.cursor import MacOSCursorDetector
        self.assertEqual(MacOSCursorDetector.DEFAULT_APP_PATH.name, "Cursor.app")
        self.assertEqual(MacOSCursorDetector.REBRANDED_APP_PATH.name, "Grok Build.app")

    def test_the_bundle_name_answers_when_no_version_could_be_read(self):
        """The fallback, not the main rule: the version normally decides the brand,
        and the bundle name answers only when the plist could not be read. A
        failed version probe must not rename anything."""
        from pathlib import Path
        from scripts.coding_discovery_tools.macos.cursor.cursor import MacOSCursorDetector
        d = MacOSCursorDetector()
        self.assertEqual("Cursor", d.reported_name(Path("/Applications/Cursor.app")))
        self.assertEqual("Grok Build", d.reported_name(Path("/Applications/Grok Build.app")))

    def test_host_ide_lists_include_the_renamed_bundle(self):
        from scripts.coding_discovery_tools.macos.cline.cline import MacOSClineDetector
        from scripts.coding_discovery_tools.macos.roo_code.roo_code import MacOSRooDetector
        for cls in (MacOSClineDetector, MacOSRooDetector):
            apps = cls.IDE_APP_NAMES["Cursor"]
            self.assertIn("Cursor.app", apps, cls.__name__)
            self.assertIn("Grok Build.app", apps, cls.__name__)

    def test_a_hosted_row_keeps_the_stable_label(self):
        from scripts.coding_discovery_tools.macos.cline.cline import MacOSClineDetector
        self.assertEqual("Cursor", MacOSClineDetector.SUPPORTED_IDES["Cursor"])


class TheStableIdentifierDoesNotMove(unittest.TestCase):
    """Registration, dispatch and fixtures key on tool_name, so it stays put."""

    def test_every_platform_keeps_the_stable_identifier(self):
        from scripts.coding_discovery_tools.linux.cursor.cursor import LinuxCursorDetector
        from scripts.coding_discovery_tools.macos.cursor.cursor import MacOSCursorDetector
        from scripts.coding_discovery_tools.windows.cursor.cursor import WindowsCursorDetector
        for cls in (LinuxCursorDetector, MacOSCursorDetector, WindowsCursorDetector):
            self.assertEqual("Cursor", cls.tool_name.fget(cls), cls.__name__)

    def test_windows_and_linux_cannot_tell_the_builds_apart(self):
        """Neither platform renamed anything, so there is no signal to read."""
        from scripts.coding_discovery_tools.linux.cursor.cursor import LinuxCursorDetector
        from scripts.coding_discovery_tools.windows.cursor.cursor import WindowsCursorDetector
        for cls in (LinuxCursorDetector, WindowsCursorDetector):
            self.assertFalse(hasattr(cls, "REBRANDED_APP_PATH"), cls.__name__)


class PermissionsSurviveTheRename(unittest.TestCase):
    """Permissions arrive backend-ready for this editor, keyed through the alias."""

    def _record(self, name):
        from scripts.coding_discovery_tools.ai_tools_discovery import (
            _permissions_from_own_settings,
        )
        ready = {"allow_rules": ["Bash(ls *)"], "deny_rules": []}
        return _permissions_from_own_settings(name, [ready])

    def test_the_new_name_keeps_its_rules(self):
        self.assertEqual(["Bash(ls *)"], self._record("Grok Build")["allow_rules"])

    def test_the_former_name_keeps_its_rules(self):
        self.assertEqual(["Bash(ls *)"], self._record("Cursor")["allow_rules"])

    def test_the_cli_keeps_its_rules(self):
        self.assertEqual(["Bash(ls *)"], self._record("Cursor CLI")["allow_rules"])


class ArtifactExtractionStillRoutes(unittest.TestCase):
    """The rename must not cost the editor its rules, skills, MCP and hooks."""

    def test_the_new_name_routes_to_the_same_extractors(self):
        from scripts.coding_discovery_tools.ai_tools_discovery import _routing_name
        self.assertEqual("cursor", _routing_name({"name": "Grok Build"}))

    def test_a_row_written_under_the_old_name_still_routes(self):
        from scripts.coding_discovery_tools.ai_tools_discovery import _routing_name
        self.assertEqual("cursor", _routing_name({"name": "Cursor"}))

    def test_the_cli_is_untouched_until_it_rebrands(self):
        from scripts.coding_discovery_tools.ai_tools_discovery import _routing_name
        self.assertEqual("cursor cli", _routing_name({"name": "Cursor CLI"}))


class RowsWrittenBeforeTheRenameStillResolve(unittest.TestCase):

    def test_both_labels_map_to_the_same_editor(self):
        self.assertEqual(["Cursor"], vscode_family_editor_dirs("GitHub Copilot (Cursor)"))
        self.assertEqual(["Cursor"],
                         vscode_family_editor_dirs("GitHub Copilot (Grok Build)"))

    def test_both_brands_are_known_row_labels(self):
        """A canonical Copilot row written under either brand must still be found."""
        self.assertIn("Cursor", VSCODE_EDITOR_ROW_LABELS)
        self.assertIn("Grok Build", VSCODE_EDITOR_ROW_LABELS)

    def test_current_labels_are_preferred_over_alternates(self):
        labels = list(VSCODE_EDITOR_ROW_LABELS)
        self.assertLess(labels.index("Cursor"), labels.index("Grok Build"))


class LinuxFindsTheRenamedLauncher(unittest.TestCase):
    """The Linux package installs ``grok-build`` and keeps ``cursor`` only as a
    compatibility symlink, so detection must not depend on the old name alone."""

    def _detector(self):
        from scripts.coding_discovery_tools.linux.cursor.cursor import LinuxCursorDetector
        return LinuxCursorDetector()

    def test_the_renamed_launcher_is_searched(self):
        from scripts.coding_discovery_tools.linux.cursor import cursor as mod
        # as_posix(), not str(): the list is the same on every host, but a Windows
        # runner renders these paths with backslashes.
        paths = {p.as_posix() for p in mod._SYSTEM_PATHS}
        self.assertIn("/usr/bin/cursor", paths)
        self.assertIn("/usr/bin/grok-build", paths)

    def test_a_home_with_only_the_renamed_launcher_is_detected(self):
        """What a machine looks like once the compatibility symlink goes away.

        The real path list is used, not a patched one, so this fails when the
        renamed launcher is missing from it.
        """
        from unittest.mock import patch
        from scripts.coding_discovery_tools.linux.cursor import cursor as mod
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            launcher = home / ".local" / "bin" / "grok-build"
            launcher.parent.mkdir(parents=True)
            launcher.write_text("#!/bin/sh\n")
            with patch.object(mod, "run_command", return_value=""), \
                 patch.object(mod, "_SYSTEM_PATHS", []), \
                 patch.object(mod, "get_linux_user_homes", return_value=[home]):
                det = self._detector()
                with patch.object(det, "get_version", return_value="3.32.24"):
                    found = det.detect()
        self.assertIsNotNone(found, "the renamed launcher was not searched under a home")
        # The stubbed version is a 3.32 build, and 3.32 is the release that ships
        # as Grok Build, so that is the brand reported. No Linux path says which
        # brand it is -- the package name and install directory are identical
        # across the rename -- so the version is what decides.
        self.assertEqual("Grok Build", found["name"])
        self.assertEqual(str(launcher), found["install_path"])

    def test_the_linux_row_keeps_the_stable_name(self):
        """The install directory and product name did not rebrand on Linux."""
        self.assertEqual("Cursor", self._detector().tool_name)


class HooksStillReachTheRenamedEditor(unittest.TestCase):
    """The hook spec is keyed on the product, so a rebranded row has to be routed
    before it is looked up. Unrouted, the row matches no spec and the editor
    reports no hooks at all — including Unbound's own, so a protected install
    would read as unprotected.
    """

    def test_the_hook_spec_is_found_under_the_routed_name(self):
        from scripts.coding_discovery_tools.ai_tools_discovery import _routing_name
        from scripts.coding_discovery_tools.hooks_extractor import hook_files_for
        self.assertIsNone(hook_files_for("Grok Build"),
                          "the raw brand is not a hook spec key; routing is what makes it one")
        self.assertIsNotNone(hook_files_for(_routing_name({"name": "Grok Build"})))

    def test_both_brands_read_the_same_hook_files(self):
        from scripts.coding_discovery_tools.ai_tools_discovery import _routing_name
        from scripts.coding_discovery_tools.hooks_extractor import hook_files_for
        self.assertEqual(hook_files_for("Cursor"),
                         hook_files_for(_routing_name({"name": "Grok Build"})))

    def test_the_merge_step_looks_the_spec_up_by_routed_name(self):
        """``_merge_hooks_into_projects`` cannot be called in isolation, so its
        lookups are read from source. ``ArtifactExtractionStillRoutes`` covers the
        alias itself."""
        import ast
        path = (Path(__file__).resolve().parent.parent
                / "scripts" / "coding_discovery_tools" / "ai_tools_discovery.py")
        src = path.read_text()
        fn = next(n for n in ast.walk(ast.parse(src))
                  if isinstance(n, ast.FunctionDef) and n.name == "_merge_hooks_into_projects")
        seg = "\n".join(src.split("\n")[fn.lineno - 1:fn.end_lineno])
        for call in ("hook_files_for(", "extract_hooks("):
            for line in (ln for ln in seg.splitlines() if call in ln):
                self.assertNotIn('tool.get("name"', line,
                                 f"a rebranded row reports no hooks here: {line.strip()}")


class SubscriptionEnrichmentSurvivesTheRename(unittest.TestCase):
    """Plan enrichment dispatches on the reported name, so a renamed install
    reaches it only through the routing alias. An unrouted compare there costs a
    rebranded Mac its plan while an un-updated one keeps it.

    ``main`` cannot be called from a unit test, so the dispatch is read from its
    source; that the routed name lands in the tuple is covered separately by
    ``ArtifactExtractionStillRoutes``.
    """

    def _main_source(self):
        import ast
        path = (Path(__file__).resolve().parent.parent
                / "scripts" / "coding_discovery_tools" / "ai_tools_discovery.py")
        src = path.read_text()
        fn = next(n for n in ast.walk(ast.parse(src))
                  if isinstance(n, ast.FunctionDef) and n.name == "main")
        return "\n".join(src.split("\n")[fn.lineno - 1:fn.end_lineno])

    def test_the_plan_dispatch_routes_the_reported_name(self):
        dispatches = [ln for ln in self._main_source().splitlines()
                      if '("cursor", "cursor cli")' in ln]
        self.assertTrue(dispatches, "the Cursor plan dispatch is no longer recognisable")
        for line in dispatches:
            self.assertIn("_routing_name", line,
                          f"a rebranded install loses its plan here: {line.strip()}")


class LinuxReadsTheVersionFromEitherLauncher(unittest.TestCase):
    """The PATH fallback has to try both names, not just the old one.

    Once the compatibility symlink goes away, a box carrying only the renamed
    launcher reported the install with the version "Unknown".
    """

    def _version_via_path(self, which, runner, as_root=True):
        """``get_version`` with nothing on disk, so only the PATH fallback runs.

        Privileged by default, because that is the level the exec guard is for.
        """
        from unittest.mock import patch
        from scripts.coding_discovery_tools.linux.cursor import cursor as mod

        with patch.object(mod, "run_command", side_effect=runner), \
             patch.object(mod, "_running_as_root", return_value=as_root), \
             patch.object(mod, "_which_no_cwd", side_effect=which), \
             patch.object(mod.shutil, "which", side_effect=which), \
             patch.object(mod, "_SYSTEM_PATHS", []), \
             patch.object(mod, "get_linux_user_homes", return_value=[]):
            return mod.LinuxCursorDetector().get_version()

    def test_an_unprivileged_scan_reads_a_version_the_guard_would_refuse(self):
        """The guard stops a root scan being made to run a planted binary.
        Unprivileged the scan already runs as the owner of the PATH it reads, so
        there is nothing to escalate, and applying it anyway only loses the
        version: it refuses a group-writable ancestor, the normal layout of a
        shared store such as /nix/store, and with no version a 3.32 box reports
        as Cursor again.
        """
        from unittest.mock import patch
        from scripts.coding_discovery_tools.linux.cursor import cursor as mod

        def runner(command, _timeout=None):
            return "Grok Build 3.32.24"

        def probe(as_root):
            with patch.object(mod, "run_command", side_effect=runner), \
                 patch.object(mod, "_running_as_root", return_value=as_root), \
                 patch.object(mod, "_which_no_cwd", return_value=None), \
                 patch.object(mod.shutil, "which", return_value="/nix/store/x/bin/grok-build"), \
                 patch.object(mod, "_SYSTEM_PATHS", []), \
                 patch.object(mod, "get_linux_user_homes", return_value=[]):
                return mod.LinuxCursorDetector().get_version()

        self.assertEqual("3.32.24", probe(as_root=False))
        self.assertIsNone(probe(as_root=True))

    def test_a_box_with_only_the_renamed_launcher_reports_its_version(self):
        """Nothing on disk and only ``grok-build`` on PATH: the real fallback runs."""
        def runner(command, _timeout=None):
            return "Grok Build 3.32.24" if command[0].endswith("grok-build") else ""

        version = self._version_via_path(
            lambda name: f"/usr/bin/{name}" if name == "grok-build" else None, runner)
        self.assertEqual("3.32.24", version)

    def test_the_path_fallback_resolves_the_name_before_running_it(self):
        """A bare argv[0] is handed through unchecked -- ``safe_exec_argv`` only
        vets absolute paths -- so the probe has to resolve the name itself and let
        the guard see the real executable.
        """
        calls = []

        def runner(command, _timeout=None):
            calls.append(command)
            return "Grok Build 3.32.24"

        self.assertEqual("3.32.24",
                         self._version_via_path(lambda name: f"/usr/bin/{name}", runner))
        self.assertTrue(calls)
        for command in calls:
            self.assertTrue(os.path.isabs(command[0]),
                            f"a bare name reached run_command: {command}")

    def test_a_launcher_the_exec_guard_refuses_is_never_run(self):
        """``_which_no_cwd`` returns None for a cwd or shared-writable plant."""
        calls = []

        def runner(command, _timeout=None):
            calls.append(command)
            return "Grok Build 3.32.24"

        self.assertIsNone(self._version_via_path(lambda _name: None, runner))
        self.assertEqual([], calls, f"ran a refused launcher: {calls}")

    def test_the_renamed_launcher_in_a_home_is_never_executed(self):
        """Detection may find it; a privileged scan must not run it.

        A path under a user's home is content that user controls, so adding a
        filename to the detection list must not also hand the scanner a new
        thing to execute as root.
        """
        import tempfile
        from unittest.mock import patch
        from scripts.coding_discovery_tools.linux.cursor import cursor as mod

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            planted = home / ".local" / "bin" / "grok-build"
            planted.parent.mkdir(parents=True)
            planted.write_text("#!/bin/sh\nexit 0\n")
            planted.chmod(0o755)

            calls = []

            def spy(command, _timeout=None):
                calls.append(command)
                return ""

            with patch.object(mod, "run_command", side_effect=spy), \
                 patch.object(mod, "_SYSTEM_PATHS", []), \
                 patch.object(mod, "get_linux_user_homes", return_value=[home]):
                mod.LinuxCursorDetector().get_version()

            executed = [c for c in calls if str(planted) in " ".join(str(a) for a in c)]
            self.assertEqual(executed, [], "the planted launcher was executed")

    def test_the_renamed_launcher_resolves_to_the_binary_it_points_at(self):
        """``grok-build`` is an ``update-alternatives`` symlink onto the
        ``cursor`` executable, which the rename left named ``cursor``. The probe
        resolves it, so what is executed is the real binary."""
        import os
        import tempfile
        from unittest.mock import patch
        from scripts.coding_discovery_tools.linux.cursor import cursor as mod

        with tempfile.TemporaryDirectory() as tmp:
            real = os.path.join(tmp, "cursor")
            open(real, "w").close()
            launcher = os.path.join(tmp, "grok-build")
            os.symlink(real, launcher)

            ran = []

            def runner(command, _timeout=None):
                ran.append(command[0])
                return "Grok Build 3.32.24"

            with patch.object(mod, "run_command", side_effect=runner):
                version = mod.LinuxCursorDetector._version_from(launcher)

        self.assertEqual("3.32.24", version)
        # realpath, because a macOS temp dir sits under the /var -> /private/var link
        self.assertEqual([os.path.realpath(real)], ran,
                         "the symlink itself was executed, not its target")

    @unittest.skipIf(os.name == "nt",
                     "safe_exec_argv is a documented no-op on Windows")
    def test_a_renamed_launcher_keeps_its_version_under_root(self):
        """The whole point of resolving. The exec guard refuses a launcher whose
        resolved name differs from its own -- it cannot tell a vendor rename from
        an impersonation -- and with no version a 3.32 box reports as Cursor.

        Ownership and permissions are not the subject here, so the guard's path
        check is taken as passing; what is asserted is that the name no longer
        costs the version. The refusal it contrasts against exists only on POSIX:
        ``safe_exec_argv`` returns the command untouched on Windows, because
        nothing there can refuse a path. The resolving itself is asserted on every
        platform by the sibling test above.
        """
        import os
        import tempfile
        from unittest.mock import patch
        from scripts.coding_discovery_tools import utils as utils_mod
        from scripts.coding_discovery_tools.linux.cursor import cursor as mod

        with tempfile.TemporaryDirectory() as tmp:
            real = os.path.join(tmp, "cursor")
            open(real, "w").close()
            launcher = os.path.join(tmp, "grok-build")
            os.symlink(real, launcher)

            def fake_run(command, _timeout=None):
                # the real guard, then the real version read
                vetted = utils_mod.safe_exec_argv(command)
                return "Grok Build 3.32.24" if vetted else None

            with patch.object(utils_mod, "_is_safe_exec_path", return_value=True), \
                 patch.object(utils_mod, "_running_as_root", return_value=True), \
                 patch.object(mod, "run_command", side_effect=fake_run):
                self.assertEqual("3.32.24", mod.LinuxCursorDetector._version_from(launcher))
                # unresolved, the same launcher is refused outright
                self.assertIsNone(fake_run([launcher, "--version"]))

    @unittest.skipIf(os.name == "nt",
                     "safe_exec_argv is a documented no-op on Windows")
    def test_a_launcher_pointed_off_the_product_is_still_refused(self):
        """Following the link is what lets the rename through, so it is followed
        only onto this product's own launcher names.

        A root scan reads launcher paths under every home. Were any link
        followed, the account that planted one would choose which root-owned
        binary runs as root.
        """
        import os
        import tempfile
        from unittest.mock import patch
        from scripts.coding_discovery_tools import utils as utils_mod
        from scripts.coding_discovery_tools.linux.cursor import cursor as mod

        def probe(launcher_name, target_name):
            with tempfile.TemporaryDirectory() as tmp:
                target = os.path.join(tmp, target_name)
                open(target, "w").close()
                link = os.path.join(tmp, launcher_name)
                os.symlink(target, link)
                ran = []

                def fake_run(command, _timeout=None):
                    vetted = utils_mod.safe_exec_argv(command)
                    if vetted:
                        ran.append(os.path.basename(vetted[0]))
                    return "Grok Build 3.32.24" if vetted else None

                with patch.object(utils_mod, "_is_safe_exec_path", return_value=True), \
                     patch.object(utils_mod, "_running_as_root", return_value=True), \
                     patch.object(mod, "run_command", side_effect=fake_run):
                    return mod.LinuxCursorDetector._version_from(link), ran

        # the rename: one of our names onto another
        version, ran = probe("grok-build", "cursor")
        self.assertEqual("3.32.24", version)
        self.assertEqual(["cursor"], ran)

        # anything else keeps the original path, which the guard then refuses
        for target in ("some-root-tool", "bash", "python3"):
            version, ran = probe("cursor", target)
            self.assertIsNone(version, target)
            self.assertEqual([], ran, f"{target} was executed")

    def test_a_target_differing_only_by_extension_is_not_substituted(self):
        """``cursor.sh`` is not one of this product's launcher names, so the link's
        own path is kept and the exec guard judges that rather than the target."""
        import os
        import tempfile
        from unittest.mock import patch
        from scripts.coding_discovery_tools.linux.cursor import cursor as mod

        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "cursor.sh")
            open(target, "w").close()
            link = os.path.join(tmp, "cursor")
            os.symlink(target, link)
            ran = []

            def runner(command, _timeout=None):
                ran.append(command[0])
                return "Cursor 3.32.24"

            # Unprivileged, so the exec guard passes the path through untouched
            # and what reaches run_command is the probe's own choice.
            with patch.object(mod, "run_command", side_effect=runner):
                mod.LinuxCursorDetector._version_from(link)

        self.assertEqual([link], ran, "the target was substituted for the link")

    def test_the_old_launcher_still_answers_first(self):
        """Backward compatibility: an un-updated box behaves exactly as before."""
        def runner(command, _timeout=None):
            return "Cursor 3.31.0" if command[0].endswith("cursor") else ""

        self.assertEqual("3.31.0",
                         self._version_via_path(lambda name: f"/usr/bin/{name}", runner))


if __name__ == "__main__":
    unittest.main(verbosity=2)
