"""Tests for apply_python_overrides.py.

Run: python3 -m unittest discover -s deploy/docker/patches -p 'test_apply_python_overrides.py'
"""

from __future__ import annotations

import contextlib
import io
import pathlib
import shutil
import tempfile
import types
import unittest

import apply_python_overrides as overrides

# The v2026.9.14 shape of the three files that pin a package exactly, reduced
# to something that parses on its own.
LAZY_DEPS = '''\
"""Lazy deps. A docstring may say aiohttp==3.14.3 without being a pin."""

LAZY_DEPS: dict[str, tuple[str, ...]] = {
    "platform.slack": (
        "slack-bolt==1.28.0",
        "aiohttp==3.14.3",
    ),
    "platform.matrix": ("mautrix[encryption]==0.21.0", "aiohttp==3.14.3"),
    "tool.vision": ("Pillow==12.3.0",),
    "tool.computer_use": (
        "mcp==2.0.0",
        "httpx2==2.7.0",  # sync with pyproject
    ),
    "platform.telegram": ("python-telegram-bot[webhooks]==22.8",),
}
'''
# Named for what it holds, the source text of Hermes' Google Chat sign-in helper.
# CodeQL reads `oauth` in an identifier as a password (.agents/rules/core_engineering.md),
# and this text is written to a file.
CHAT_SIGN_IN_SOURCE = '''\
_REQUIRED_PACKAGES = [
    "google-auth==2.55.1",
    "pyasn1==0.6.4",
]
'''
SETUP = '''\
REQUIRED_PACKAGES = [
    "httplib2==0.32.0",
    'pyasn1==0.6.4',
]
'''
DOCKERFILE = pathlib.Path(__file__).resolve().parents[1] / "Dockerfile"
UV_INSTALL = "uv pip install"
OVERRIDE_OPTION = "--override /tmp/python-security-overrides.txt"
UNFILTERED_CALL = "unfiltered /tmp/python-security-overrides.txt"
# hermes-cleaned raises the lines; agent-base installs the image's own packages,
# then asks uv for the settings of that install (`--show-settings`).
INSTALLS_THAT_READ_THE_FILE = 3

RAISED = {"aiohttp": "3.14.4", "pillow": "13.0.0", "mcp": "2.2.0", "httpx2": "2.12.0", "pyasn1": "0.6.5"}


class ParseTest(unittest.TestCase):
    def test_lines_comments_and_blanks(self):
        text = "# a comment\n\naiohttp==3.14.4\n  # indented comment\nmcp-types==2.2.0\n"
        self.assertEqual({"aiohttp": "3.14.4", "mcp-types": "2.2.0"}, overrides.parse_overrides(text))

    def test_an_empty_file_is_no_lines(self):
        self.assertEqual({}, overrides.parse_overrides("# nothing left to raise\n"))

    def test_a_line_that_freeze_would_not_print_is_refused(self):
        for line in (
            "aiohttp==3.14.4  # why",
            "aiohttp[speedups]==3.14.4",
            'aiohttp==3.14.4; python_version > "3"',
            "Pillow==13.0.0",
            "mcp_types==2.2.0",
            "aiohttp>=3.14.4",
            "aiohttp",
            " aiohttp==3.14.4",
            "aiohttp==not.a.version",
        ):
            with self.subTest(line=line), self.assertRaises(SystemExit):
                overrides.parse_overrides(line + "\n")

    def test_a_name_with_two_lines_is_refused(self):
        with self.assertRaises(SystemExit):
            overrides.parse_overrides("aiohttp==3.14.4\naiohttp==3.14.5\n")

    def test_the_freeze_drops_the_editable_install_and_normalizes_names(self):
        freeze = "-e file:///opt/hermes\nPyJWT==2.13.0\nmcp_types==2.0.0\n"
        self.assertEqual({"pyjwt": "2.13.0", "mcp-types": "2.0.0"}, overrides.parse_freeze(freeze))


class PlanTest(unittest.TestCase):
    def test_an_upgrade_is_planned(self):
        self.assertEqual(["aiohttp==3.14.4"], overrides.plan({"aiohttp": "3.14.4"}, {"aiohttp": "3.14.3"}))

    def test_no_line_plans_nothing(self):
        self.assertEqual([], overrides.plan({}, {"aiohttp": "3.14.3"}))

    def test_a_package_hermes_does_not_ship_is_not_installed_by_name(self):
        lines = {"aiohttp": "3.14.4", "propcache": "0.5.0"}
        self.assertEqual(["aiohttp==3.14.4"], overrides.plan(lines, {"aiohttp": "3.14.3"}))
        self.assertEqual([], overrides.plan({"kubernetes": "40.0.0"}, {"aiohttp": "3.14.3"}))

    def test_a_line_hermes_reached_or_passed_says_drop_the_line(self):
        for shipped in ("3.14.4", "3.14.5", "3.14.4.post1", "1!1.0"):
            with self.subTest(shipped=shipped), self.assertRaises(SystemExit) as raised:
                overrides.plan({"aiohttp": "3.14.4"}, {"aiohttp": shipped})
            self.assertIn("drop the line", str(raised.exception))

    def test_an_equal_version_written_differently_is_reached(self):
        with self.assertRaises(SystemExit) as raised:
            overrides.plan({"brotlicffi": "1.2.1.0"}, {"brotlicffi": "1.2.1"})
        self.assertIn("the version the line", str(raised.exception))

    def test_a_pre_release_of_the_fixed_version_is_raised(self):
        for shipped in ("3.14.4rc1", "3.14.4.dev2", "3.14.4a1"):
            with self.subTest(shipped=shipped):
                self.assertEqual(["aiohttp==3.14.4"], overrides.plan({"aiohttp": "3.14.4"}, {"aiohttp": shipped}))


class UnfilteredTest(unittest.TestCase):
    def test_each_line_gets_one_option_and_no_other_package_does(self):
        self.assertEqual(
            ["--exclude-newer-package", "aiohttp=false", "--exclude-newer-package", "mcp-types=false"],
            overrides.unfiltered({"aiohttp": "3.14.4", "mcp-types": "2.2.0"}),
        )

    def test_no_line_gives_no_option(self):
        self.assertEqual([], overrides.unfiltered({}))

    def test_the_subcommand_prints_the_options_on_one_line(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "overrides.txt"
            path.write_text("# a comment\naiohttp==3.14.4\nmcp-types==2.2.0\n", encoding="utf-8")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                status = overrides.main(["apply_python_overrides.py", "unfiltered", str(path)])
        self.assertEqual(0, status)
        self.assertEqual(
            "--exclude-newer-package aiohttp=false --exclude-newer-package mcp-types=false\n", output.getvalue()
        )

    def test_plan_says_which_of_the_two_empty_plans_it_has(self):
        for lines, message in (
            ("# a comment\n", "the override file has no line"),
            ("opentelemetry-exporter-otlp-common==0.66b3\n", "no line of the override file names a package"),
        ):
            with self.subTest(lines=lines), tempfile.TemporaryDirectory() as directory:
                path = pathlib.Path(directory) / "overrides.txt"
                path.write_text(lines, encoding="utf-8")
                freeze = pathlib.Path(directory) / "freeze.txt"
                freeze.write_text("aiohttp==3.14.4\n", encoding="utf-8")
                output, errors = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                    status = overrides.main(["apply_python_overrides.py", "plan", str(path), str(freeze)])
                self.assertEqual(0, status)
                self.assertEqual("", output.getvalue())
                self.assertIn(message, errors.getvalue())
                self.assertEqual(1, errors.getvalue().count("\n"))

    def test_every_install_that_reads_the_file_passes_the_options(self):
        installs = [
            command
            for command in DOCKERFILE.read_text(encoding="utf-8").replace("\\\n", " ").splitlines()
            if UV_INSTALL in command and OVERRIDE_OPTION in command
        ]
        self.assertEqual(INSTALLS_THAT_READ_THE_FILE, sum(command.count(UV_INSTALL) for command in installs))
        for command in installs:
            self.assertEqual(command.count(UV_INSTALL), command.count(UNFILTERED_CALL), command[:200])


class ClosedTest(unittest.TestCase):
    BEFORE = {"aiohttp": "3.14.3", "yarl": "1.22.0", "idna": "3.11"}

    def test_only_the_lines_moved(self):
        after = {"aiohttp": "3.14.4", "yarl": "1.25.1", "idna": "3.11"}
        overrides.closed({"aiohttp": "3.14.4", "yarl": "1.25.1"}, self.BEFORE, after)

    def test_a_dependency_that_moved_without_a_line_is_refused(self):
        after = {"aiohttp": "3.14.4", "yarl": "1.25.1", "idna": "3.11"}
        with self.assertRaises(SystemExit) as raised:
            overrides.closed({"aiohttp": "3.14.4"}, self.BEFORE, after)
        self.assertIn("also moved yarl: 1.22.0 -> 1.25.1", str(raised.exception))

    def test_a_new_or_removed_package_is_refused(self):
        for after in (
            {"aiohttp": "3.14.4", "yarl": "1.22.0", "idna": "3.11", "propcache": "0.5.0"},
            {"aiohttp": "3.14.4", "yarl": "1.22.0"},
        ):
            with self.subTest(after=after), self.assertRaises(SystemExit):
                overrides.closed({"aiohttp": "3.14.4"}, self.BEFORE, after)

    def test_a_dependency_a_raised_package_adds_passes_with_a_line(self):
        after = {"aiohttp": "3.14.4", "yarl": "1.22.0", "idna": "3.11", "propcache": "0.5.0"}
        overrides.closed({"aiohttp": "3.14.4", "propcache": "0.5.0"}, self.BEFORE, after)

    def test_an_added_dependency_at_another_version_is_refused(self):
        after = {"aiohttp": "3.14.4", "yarl": "1.22.0", "idna": "3.11", "propcache": "0.5.1"}
        with self.assertRaises(SystemExit) as raised:
            overrides.closed({"aiohttp": "3.14.4", "propcache": "0.5.0"}, self.BEFORE, after)
        self.assertIn("not at its override: propcache==0.5.0 (installed: 0.5.1)", str(raised.exception))

    def test_a_line_for_a_package_nothing_brought_is_refused(self):
        after = {"aiohttp": "3.14.4", "yarl": "1.22.0", "idna": "3.11"}
        for lines in ({"aiohttp": "3.14.4", "kubernetes": "40.0.0"}, {"aiohttp": "3.14.4", "aiohtpp": "3.14.4"}):
            with self.subTest(lines=lines), self.assertRaises(SystemExit) as raised:
                overrides.closed(lines, self.BEFORE, after)
            self.assertIn("does not hold, and no raised package brought it", str(raised.exception))

    def test_a_line_that_did_not_take_is_refused(self):
        with self.assertRaises(SystemExit) as raised:
            overrides.closed({"aiohttp": "3.14.4"}, self.BEFORE, dict(self.BEFORE))
        self.assertIn("not at its override", str(raised.exception))


class PinsTest(unittest.TestCase):
    def tree(self, files: dict[str, str] | None = None) -> pathlib.Path:
        root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        sources = {
            "tools/lazy_deps.py": LAZY_DEPS,
            "plugins/platforms/google_chat/oauth.py": CHAT_SIGN_IN_SOURCE,
            "skills/productivity/google-workspace/scripts/setup.py": SETUP,
        }
        sources.update(files or {})
        for relative, source in sources.items():
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source, encoding="utf-8")
        return root

    def load(self, root: pathlib.Path, relative: str) -> dict:
        scope: dict = {}
        exec(compile((root / relative).read_text(encoding="utf-8"), relative, "exec"), scope)
        return scope

    def test_every_pin_of_a_raised_package_is_rewritten_and_the_rest_stay(self):
        root = self.tree()
        overrides.apply_pins(root, RAISED)
        table = self.load(root, "tools/lazy_deps.py")["LAZY_DEPS"]
        self.assertEqual(("slack-bolt==1.28.0", "aiohttp==3.14.4"), table["platform.slack"])
        self.assertEqual(("mautrix[encryption]==0.21.0", "aiohttp==3.14.4"), table["platform.matrix"])
        self.assertEqual(("Pillow==13.0.0",), table["tool.vision"])
        self.assertEqual(("mcp==2.2.0", "httpx2==2.12.0"), table["tool.computer_use"])
        self.assertEqual(("python-telegram-bot[webhooks]==22.8",), table["platform.telegram"])
        sign_in = self.load(root, "plugins/platforms/google_chat/oauth.py")
        self.assertEqual(["google-auth==2.55.1", "pyasn1==0.6.5"], sign_in["_REQUIRED_PACKAGES"])
        setup = self.load(root, "skills/productivity/google-workspace/scripts/setup.py")
        self.assertEqual(["httplib2==0.32.0", "pyasn1==0.6.5"], setup["REQUIRED_PACKAGES"])

    def test_the_docstring_mention_is_left_alone(self):
        root = self.tree()
        overrides.apply_pins(root, RAISED)
        self.assertIn("aiohttp==3.14.3 without being a pin", (root / "tools/lazy_deps.py").read_text())

    def test_a_second_run_is_refused(self):
        root = self.tree()
        overrides.apply_pins(root, RAISED)
        with self.assertRaises(SystemExit) as raised:
            overrides.apply_pins(root, RAISED)
        self.assertIn("already patched", str(raised.exception))

    def test_no_line_changes_no_file(self):
        root = self.tree()
        overrides.apply_pins(root, {})
        self.assertEqual(LAZY_DEPS, (root / "tools/lazy_deps.py").read_text())

    def test_a_file_with_no_raised_pin_is_left_unmarked(self):
        root = self.tree()
        overrides.apply_pins(root, {"aiohttp": "3.14.4"})
        self.assertEqual(CHAT_SIGN_IN_SOURCE, (root / "plugins/platforms/google_chat/oauth.py").read_text())

    def test_a_missing_table_file_fails(self):
        root = self.tree()
        (root / "plugins/platforms/google_chat/oauth.py").unlink()
        with self.assertRaises(SystemExit) as raised:
            overrides.apply_pins(root, RAISED)
        self.assertIn("does not exist", str(raised.exception))

    def test_a_renamed_table_fails(self):
        root = self.tree({"tools/lazy_deps.py": LAZY_DEPS.replace("LAZY_DEPS:", "LAZY_INSTALLS:")})
        with self.assertRaises(SystemExit) as raised:
            overrides.apply_pins(root, RAISED)
        self.assertIn("no longer binds LAZY_DEPS", str(raised.exception))

    def test_a_pin_newer_than_the_line_says_drop_the_line(self):
        root = self.tree({"tools/lazy_deps.py": LAZY_DEPS.replace("aiohttp==3.14.3", "aiohttp==3.14.5")})
        with self.assertRaises(SystemExit) as raised:
            overrides.apply_pins(root, RAISED)
        self.assertIn("drop the line", str(raised.exception))

    def test_a_pin_in_a_file_the_applier_does_not_know_fails_and_names_it(self):
        root = self.tree({"gateway/new_table.py": 'NEEDS = ("aiohttp==3.14.3",)\n'})
        with self.assertRaises(SystemExit) as raised:
            overrides.apply_pins(root, RAISED)
        self.assertIn('gateway/new_table.py: "aiohttp==3.14.3"', str(raised.exception))

    def test_tests_and_installed_packages_are_not_read(self):
        root = self.tree(
            {
                "tests/test_pins.py": 'PIN = "aiohttp==3.14.3"\n',
                ".venv/lib/python3.13/site-packages/x/pins.py": 'PIN = "aiohttp==3.14.3"\n',
                "node_modules/x/pins.py": 'PIN = "aiohttp==3.14.3"\n',
            }
        )
        overrides.apply_pins(root, RAISED)

    def test_a_pin_already_at_the_line_is_not_a_stray(self):
        root = self.tree({"gateway/new_table.py": 'NEEDS = ("aiohttp==3.14.4",)\n'})
        overrides.apply_pins(root, RAISED)


class GatesTest(unittest.TestCase):
    CHECK = (
        "Checked 150 packages in 100ms\n"
        "Found 4 incompatibilities\n"
        "The package `hermes-agent` requires `certifi==2026.5.20`, but `2026.10.18` is installed\n"
        "The package `hermes-agent` requires `pyjwt[crypto]==2.13.0`, but `2.15.0` is installed\n"
        "The package `hermes-agent` requires `pillow==12.3.0`, but `13.0.0` is installed\n"
        "The package `msal` requires `cryptography>=2.5,<49`, but `50.0.0` is installed\n"
    )
    LINES = {"certifi": "2026.10.18", "pyjwt": "2.15.0", "pillow": "13.0.0"}

    def test_hermes_pins_on_the_lines_and_the_known_conflict_are_expected(self):
        self.assertEqual([], overrides.unexpected_conflicts(self.CHECK, self.LINES))

    def test_a_hermes_pin_on_a_package_with_no_line_is_reported(self):
        lines = {"certifi": "2026.10.18", "pyjwt": "2.15.0"}
        self.assertEqual(
            ["The package `hermes-agent` requires `pillow==12.3.0`, but `13.0.0` is installed"],
            overrides.unexpected_conflicts(self.CHECK, lines),
        )

    def test_another_package_bounded_out_by_a_line_is_reported(self):
        check = "The package `aiohttp` requires `multidict>=4.5,<7.0`, but `7.2.1` is installed\n"
        self.assertEqual([check.strip()], overrides.unexpected_conflicts(check, {"multidict": "7.2.1"}))

    def test_a_missing_dependency_is_reported(self):
        check = "The package `aiohttp` requires `yarl>=1.25.1`, but it's not installed\n"
        self.assertEqual([check.strip()], overrides.unexpected_conflicts(check, {"aiohttp": "3.14.4"}))

    def test_a_clean_report_is_clean(self):
        self.assertEqual([], overrides.unexpected_conflicts("Checked 150 packages\nAll installed packages are compatible\n", {}))

    def lazy_deps(self, installed: dict[str, str], table: dict[str, tuple[str, ...]]) -> types.SimpleNamespace:
        def name_of(spec: str) -> str:
            return spec.split("==")[0].split("[")[0].lower()

        return types.SimpleNamespace(
            LAZY_DEPS=table,
            _installed_version=lambda spec: installed.get(name_of(spec)),
            _is_satisfied=lambda spec: installed.get(name_of(spec)) == spec.split("==")[1],
        )

    def test_an_installed_package_at_a_refused_version_is_reported(self):
        module = self.lazy_deps({"aiohttp": "3.14.4"}, {"platform.slack": ("aiohttp==3.14.3",)})
        self.assertEqual(
            ["platform.slack: aiohttp==3.14.3 (installed: 3.14.4)"], overrides.refused_installed_pins(module)
        )

    def test_a_package_that_is_not_installed_is_not_this_checks_business(self):
        module = self.lazy_deps({}, {"memory.mem0": ("mem0ai==2.0.10",)})
        self.assertEqual([], overrides.refused_installed_pins(module))

    def test_a_satisfied_pin_is_clean(self):
        module = self.lazy_deps({"aiohttp": "3.14.4"}, {"platform.slack": ("aiohttp==3.14.4",)})
        self.assertEqual([], overrides.refused_installed_pins(module))

    def test_a_lazy_deps_module_without_the_names_fails(self):
        with self.assertRaises(SystemExit) as raised:
            overrides.refused_installed_pins(types.SimpleNamespace(LAZY_DEPS={}))
        self.assertIn("changed shape", str(raised.exception))


class ExcludedTest(unittest.TestCase):
    MISSING = "The package `hermes-agent` requires `pillow-heif>=1.4.0,<2`, but it's not installed\n"
    EXCLUDED = frozenset({"pillow-heif"})

    def test_names_comments_and_blanks(self):
        text = "# why\n\npillow-heif\n  # indented comment\nmcp\n"
        self.assertEqual({"pillow-heif", "mcp"}, overrides.parse_excluded(text))

    def test_a_line_that_is_not_a_name_as_freeze_prints_it_is_refused(self):
        for line in (
            "pillow-heif==1.5.0",
            "pillow-heif>=1",
            "pillow_heif",
            "Pillow-Heif",
            " pillow-heif",
            "pillow-heif  # why",
            "pillow-heif[extra]",
            "pillow-heif\npillow-heif",
        ):
            with self.subTest(line=line), self.assertRaises(SystemExit):
                overrides.parse_excluded(line + "\n")

    def test_the_missing_requirement_of_an_excluded_package_is_expected(self):
        self.assertEqual([], overrides.unexpected_conflicts(self.MISSING, {}, self.EXCLUDED))
        self.assertEqual([], overrides.excluded_problems(self.MISSING, {"pillow": "13.0.0"}, self.EXCLUDED))

    def test_without_the_line_the_missing_requirement_is_reported(self):
        self.assertEqual([self.MISSING.strip()], overrides.unexpected_conflicts(self.MISSING, {}))
        self.assertEqual([self.MISSING.strip()], overrides.unexpected_conflicts(self.MISSING, {}, frozenset({"mcp"})))

    def test_another_package_that_misses_an_excluded_package_is_reported(self):
        check = "The package `some-plugin` requires `pillow-heif`, but it's not installed\n"
        self.assertEqual([check.strip()], overrides.unexpected_conflicts(check, {}, self.EXCLUDED))

    def test_a_version_conflict_on_an_excluded_package_is_reported(self):
        check = "The package `hermes-agent` requires `pillow-heif>=1.4.0,<2`, but `2.0.0` is installed\n"
        self.assertEqual([check.strip()], overrides.unexpected_conflicts(check, {}, self.EXCLUDED))

    def test_an_excluded_package_that_is_installed_is_reported(self):
        self.assertEqual(
            ["left out of the image and installed again: pillow-heif==1.8.1"],
            overrides.excluded_problems("All installed packages are compatible\n", {"pillow-heif": "1.8.1"}, self.EXCLUDED),
        )

    def test_a_line_hermes_no_longer_requires_is_reported(self):
        for check in (
            "All installed packages are compatible\n",
            "The package `some-plugin` requires `pillow-heif`, but it's not installed\n",
        ):
            with self.subTest(check=check):
                problems = overrides.excluded_problems(check, {}, self.EXCLUDED)
                self.assertEqual(1, len(problems))
                self.assertIn("drop the line", problems[0])

    def test_no_line_asks_nothing(self):
        self.assertEqual([], overrides.excluded_problems(self.MISSING, {"pillow-heif": "1.5.0"}, frozenset()))


class ImportsTest(unittest.TestCase):
    def test_the_modules_come_from_the_installed_metadata(self):
        self.assertIn("packaging", overrides.import_names({"packaging": "0"}))

    def test_a_package_that_is_not_installed_fails(self):
        with self.assertRaises(SystemExit):
            overrides.import_names({"no-such-distribution-kube-agents": "1"})

    def test_a_module_that_does_not_import_fails_and_names_it(self):
        with self.assertRaises(SystemExit) as raised:
            overrides.import_all({}, pathlib.Path("."), ["no_such_module_kube_agents"])
        self.assertIn("import no_such_module_kube_agents failed", str(raised.exception))


class AtLeastTest(unittest.TestCase):
    def run_main(self, have: str, want: str) -> int:
        return overrides.main(["apply_python_overrides.py", "at-least", have, want])

    def test_a_newer_or_equal_version_meets_the_floor(self):
        for have in ("11.21.3", "11.22.0", "12.0.0", "0.13.13"):
            with self.subTest(have=have):
                self.assertEqual(0, self.run_main(have, "0.13.13" if have.startswith("0") else "11.21.3"))

    def test_an_older_version_or_a_pre_release_does_not(self):
        for have in ("11.17.0", "11.21.3-rc.1", "0"):
            with self.subTest(have=have):
                self.assertEqual(1, self.run_main(have, "11.21.3"))

    def test_a_version_that_cannot_be_read_has_an_exit_code_of_its_own(self):
        for have, want in (
            ("unknown", "11.21.3"),
            ("", "26.15.0"),
            ("27.0.0-alpha.0.2.0", "26.15.0"),
            ("26.15.0", "not-a-version"),
        ):
            with self.subTest(have=have, want=want):
                with contextlib.redirect_stderr(io.StringIO()) as stderr:
                    code = self.run_main(have, want)
                self.assertEqual(overrides.EXIT_UNREADABLE, code)
                self.assertNotIn(code, (0, 1))
                self.assertIn("cannot read a version", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
