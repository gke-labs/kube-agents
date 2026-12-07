#!/usr/bin/env python3
"""Unit tests for scripts/check_new_pins.py.

Run: cd scripts && python3 -m unittest test_check_new_pins

Each range is a git repository built in a temporary directory, and each
registry answer is a dictionary the test supplies, so no test reads the
network. The cases are the ones the rule turns on: a name the base did not
have is in the list, a bump is not, an indirect line counts only in a new
go.mod, and a release inside the cooldown does not make a pin behind.
"""

import contextlib
import datetime
import io
import json
import subprocess
import unittest
import urllib.error
from pathlib import Path
from tempfile import TemporaryDirectory

import check_new_pins

NOW = datetime.datetime(2026, 12, 7, tzinfo=datetime.timezone.utc)
GIT_IDENTITY = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")

GOMOD_BASE = """module example.com/a

go 1.27.0

toolchain go1.27.4

require (
\tgithub.com/old/dep v1.0.0
\tgithub.com/old/indirect v0.1.0 // indirect
)
"""

TOOL_GOMOD = """module example.com/tool

go 1.27.0

toolchain go1.27.3

tool github.com/google/go-licenses/v2

require (
\tgithub.com/google/go-licenses/v2 v2.0.1 // indirect
\tgolang.org/x/net v0.43.0 // indirect
)
"""


class Repo:
    """A git repository with a base commit and the changes of one range."""

    def __init__(self, root: Path):
        self.root = root
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(self.root), *GIT_IDENTITY, *args], capture_output=True, text=True, check=True
        )
        return done.stdout.strip()

    def write(self, path: str, text: str) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")


class RangeCase(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Repo(Path(self.tmp.name))
        self.repo.write("a/go.mod", GOMOD_BASE)
        self.repo.write("requirements-test.txt", "pytest>=8.0.0\nhttpx>=0.28.1,<1\n")
        self.repo.write("site/package.json", json.dumps({"dependencies": {"astro": "^7.4.12"}}))
        self.repo.write(
            ".github/workflows/ci.yml",
            "jobs:\n  a:\n    steps:\n      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n",
        )
        self.repo.write(
            "images.json",
            json.dumps({"images": [{"name": "litellm", "origin": "third-party", "repository": "ghcr.io/x/litellm", "tag": "v1"}]}),
        )
        self.base = self.repo.commit("base")

    def pins(self, head: str | None = None) -> list[tuple[str, str, str, str]]:
        found = check_new_pins.new_pins(self.repo.root, self.base, head)
        return [(pin.ecosystem, pin.name, pin.version, pin.note) for pin in found]


class NewPinsTest(RangeCase):
    def test_a_range_that_adds_no_pin_lists_nothing(self):
        self.repo.write("README.md", "text\n")
        self.assertEqual(self.pins(self.repo.commit("docs")), [])

    def test_a_new_direct_requirement_is_listed_and_a_bump_is_not(self):
        self.repo.write(
            "a/go.mod",
            GOMOD_BASE.replace("github.com/old/dep v1.0.0", "github.com/old/dep v1.2.0\n\tgithub.com/go-jose/go-jose/v4 v4.1.4"),
        )
        self.assertEqual(self.pins(self.repo.commit("add")), [("gomod", "github.com/go-jose/go-jose/v4", "v4.1.4", "")])

    def test_a_new_indirect_line_in_an_existing_module_is_the_resolvers_and_not_listed(self):
        self.repo.write("a/go.mod", GOMOD_BASE.replace(")\n", "\tgithub.com/new/indirect v0.2.0 // indirect\n)\n"))
        self.assertEqual(self.pins(self.repo.commit("indirect")), [])

    def test_a_new_go_mod_lists_its_indirect_lines(self):
        self.repo.write("hack/licenses/go.mod", TOOL_GOMOD)
        self.assertEqual(
            self.pins(self.repo.commit("tool")),
            [
                ("gomod", "github.com/google/go-licenses/v2", "v2.0.1", "indirect, new manifest"),
                ("gomod", "golang.org/x/net", "v0.43.0", "indirect, new manifest"),
            ],
        )

    def test_a_single_line_require_is_read(self):
        self.repo.write("b/go.mod", "module example.com/b\n\ngo 1.27.0\n\nrequire github.com/x/y v1.2.3\n")
        self.assertEqual(self.pins(self.repo.commit("b")), [("gomod", "github.com/x/y", "v1.2.3", "")])

    def test_a_replace_block_is_not_a_requirement(self):
        self.repo.write("a/go.mod", GOMOD_BASE + "\nreplace (\n\tgithub.com/r/r v1.0.0 => ../r\n)\n")
        self.assertEqual(self.pins(self.repo.commit("replace")), [])

    def test_pip_requirement_and_pyproject_dependency(self):
        self.repo.write("requirements-test.txt", "pytest>=8.0.0\nhttpx>=0.29.0,<1\nPy_YAML==6.0.2  # comment\n-r other.txt\n")
        self.repo.write(
            "bench/pyproject.toml",
            '[project]\ndependencies = ["rich>=13.0", "bench @ git+https://example.com/b@abc"]\n'
            '[project.optional-dependencies]\ndev = ["ruff==0.9.1"]\n',
        )
        self.assertEqual(
            self.pins(self.repo.commit("pip")),
            [("pip", "rich", "13.0", ""), ("pip", "ruff", "0.9.1", ""), ("pip", "py-yaml", "6.0.2", "")],
        )

    def test_npm_dependency_in_a_new_and_an_existing_package_json(self):
        self.repo.write("site/package.json", json.dumps({"dependencies": {"astro": "^7.4.13", "sharp": "~0.35.5"}}))
        self.repo.write("harness/package.json", json.dumps({"dependencies": {"@scope/sdk": "0.3.236"}}))
        self.assertEqual(
            self.pins(self.repo.commit("npm")),
            [("npm", "@scope/sdk", "0.3.236", ""), ("npm", "sharp", "0.35.5", "")],
        )

    def test_an_action_new_to_the_tree_is_listed_and_one_the_tree_already_uses_is_not(self):
        self.repo.write(
            ".github/workflows/scan.yml",
            "jobs:\n  s:\n    steps:\n"
            "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
            "      - uses: aquasecurity/setup-trivy@3fb12ec12f41e471780db15c232d5dd185dcb514 # v0.2.6\n"
            "      - uses: ./.github/actions/local\n",
        )
        self.assertEqual(self.pins(self.repo.commit("scan")), [("actions", "aquasecurity/setup-trivy", "v0.2.6", "")])

    def test_an_action_without_a_version_comment_reports_its_ref(self):
        self.repo.write(".github/workflows/x.yml", "jobs:\n  s:\n    steps:\n      - uses: owner/tool/sub@v3\n")
        self.assertEqual(self.pins(self.repo.commit("x")), [("actions", "owner/tool/sub", "v3", "")])

    def test_a_new_third_party_image_is_listed_and_a_first_party_one_is_not(self):
        entries = [
            {"name": "litellm", "origin": "third-party", "repository": "ghcr.io/x/litellm", "tag": "v2"},
            {"name": "agent", "origin": "first-party", "repository": "ghcr.io/us/agent"},
            {"name": "nats", "origin": "third-party", "repository": "docker.io/library/nats", "tag": "2.12.1"},
        ]
        self.repo.write("images.json", json.dumps({"images": entries}))
        self.repo.write("x/Dockerfile", "ARG V=1\nFROM alpine:3.22 AS build\nFROM ${BASE}:${V}\nFROM build\nFROM scratch\n")
        self.assertEqual(
            self.pins(self.repo.commit("images")),
            [
                ("image", "docker.io/library/nats", "2.12.1", check_new_pins.NOTE_LISTED_ONLY),
                ("image", "alpine", "3.22", check_new_pins.NOTE_LISTED_ONLY),
            ],
        )

    def test_the_working_tree_is_the_head_when_none_is_given(self):
        self.repo.write("c/go.mod", "module example.com/c\n\ngo 1.27.0\n\nrequire github.com/x/y v1.2.3\n")
        self.assertEqual(self.pins(None), [("gomod", "github.com/x/y", "v1.2.3", "")])


class GoDirectiveTest(RangeCase):
    def test_a_new_module_on_another_toolchain_than_the_tree_is_named(self):
        self.repo.write("hack/licenses/go.mod", TOOL_GOMOD)
        head = self.repo.commit("tool")
        self.assertEqual(
            check_new_pins.go_directive_mismatches(self.repo.root, self.base, head),
            ["hack/licenses/go.mod: `toolchain go1.27.3`, the tree has `toolchain go1.27.4`"],
        )

    def test_a_new_module_that_matches_the_tree_is_not(self):
        self.repo.write("hack/licenses/go.mod", TOOL_GOMOD.replace("go1.27.3", "go1.27.4"))
        head = self.repo.commit("tool")
        self.assertEqual(check_new_pins.go_directive_mismatches(self.repo.root, self.base, head), [])


def pin(ecosystem: str, name: str, version: str) -> check_new_pins.Pin:
    return check_new_pins.Pin(ecosystem, "manifest", name, version)


def days_ago(days: int) -> str:
    return (NOW - datetime.timedelta(days=days)).isoformat().replace("+00:00", "Z")


def status(found: check_new_pins.Pin, answer: object) -> tuple[str, str]:
    latest = check_new_pins.lookup(found, lambda url, headers: answer)
    return check_new_pins.status_of(found, latest, NOW, check_new_pins.COOLDOWN_DAYS)


class StatusTest(unittest.TestCase):
    def test_gomod_current_and_behind(self):
        answer = {"Version": "v0.63.0", "Time": days_ago(20)}
        self.assertEqual(status(pin("gomod", "golang.org/x/net", "v0.63.0"), answer), ("current", ""))
        self.assertEqual(status(pin("gomod", "golang.org/x/net", "v0.43.0"), answer)[0], "behind")

    def test_gomod_release_inside_the_cooldown_is_not_behind(self):
        answer = {"Version": "v0.64.0", "Time": days_ago(2)}
        self.assertEqual(status(pin("gomod", "golang.org/x/net", "v0.63.0"), answer)[0], "cooldown")

    def test_gomod_pseudo_versions_order_by_commit_time(self):
        answer = {"Version": "v0.0.0-20241129210726-2c02b8208cf8", "Time": days_ago(700)}
        found = pin("gomod", "github.com/golang/groupcache", "v0.0.0-20210331224755-41bb18bfe9da")
        self.assertEqual(status(found, answer)[0], "behind")

    def test_a_pin_newer_than_the_registrys_latest_or_a_pre_release_is_ahead(self):
        answer = {"Version": "v1.4.0", "Time": days_ago(30)}
        self.assertEqual(status(pin("gomod", "m", "v1.5.0"), answer)[0], "ahead")
        self.assertEqual(status(pin("gomod", "m", "v1.4.0-rc.1"), answer)[0], "ahead")

    def test_npm_is_held_to_the_newest_release_outside_the_cooldown(self):
        answer = {
            "dist-tags": {"latest": "0.3.337"},
            "time": {"created": days_ago(400), "0.3.236": days_ago(60), "0.3.333": days_ago(8), "0.3.337": days_ago(3)},
        }
        behind = status(pin("npm", "@scope/sdk", "0.3.236"), answer)
        self.assertEqual(behind[0], "behind")
        self.assertIn("0.3.333", behind[1])
        self.assertEqual(status(pin("npm", "@scope/sdk", "0.3.333"), answer)[0], "cooldown")
        self.assertEqual(status(pin("npm", "@scope/sdk", "0.3.337"), answer)[0], "current")

    def test_pip_reads_the_latest_version_and_its_upload_time(self):
        answer = {
            "info": {"version": "6.0.3"},
            "releases": {
                "6.0.2": [{"upload_time_iso_8601": days_ago(300)}],
                "6.0.3": [{"upload_time_iso_8601": days_ago(40)}],
                "7.0.0rc1": [{"upload_time_iso_8601": days_ago(20)}],
            },
        }
        self.assertEqual(status(pin("pip", "pyyaml", "6.0.2"), answer)[0], "behind")
        self.assertEqual(status(pin("pip", "pyyaml", "6.0.3"), answer), ("current", ""))

    def test_action_reads_the_newest_release_that_is_not_a_draft_or_a_pre_release(self):
        answer = [
            {"tag_name": "v0.4.0-rc1", "published_at": days_ago(9), "prerelease": True},
            {"tag_name": "v0.3.1", "published_at": days_ago(180)},
            {"tag_name": "v0.2.6", "published_at": days_ago(260)},
        ]
        behind = status(pin("actions", "aquasecurity/setup-trivy", "v0.2.6"), answer)
        self.assertEqual(behind[0], "behind")
        self.assertIn("v0.3.1", behind[1])

    def test_a_registry_that_fails_gives_not_checked(self):
        def refuse(url, headers):
            raise urllib.error.URLError("no route")

        found = pin("gomod", "golang.org/x/net", "v0.43.0")
        latest = check_new_pins.lookup(found, refuse)
        self.assertEqual(check_new_pins.status_of(found, latest, NOW, 7)[0], "not checked")
        self.assertEqual(status(found, {"unexpected": "shape"})[0], "not checked")

    def test_an_image_has_no_lookup(self):
        self.assertEqual(status(pin("image", "alpine", "3.22"), {}), ("not checked", check_new_pins.REASON_NO_REGISTRY))

    def test_the_module_proxy_path_escapes_upper_case(self):
        seen = []

        def record(url, headers):
            seen.append(url)
            return {"Version": "v1.0.0", "Time": days_ago(30)}

        check_new_pins.lookup(pin("gomod", "github.com/BurntSushi/toml", "v1.0.0"), record)
        self.assertEqual(seen, ["https://proxy.golang.org/github.com/!burnt!sushi/toml/@latest"])


class MainTest(RangeCase):
    def run_main(self, *argv: str, fetch=None) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = check_new_pins.main(["--root", str(self.repo.root), *argv], fetch=fetch, now=NOW)
        return code, out.getvalue()

    def test_the_report_names_the_pin_its_status_and_the_toolchain_line(self):
        self.repo.write("hack/licenses/go.mod", TOOL_GOMOD)
        head = self.repo.commit("tool")
        answers = {"go-licenses": {"Version": "v2.0.1", "Time": days_ago(400)}, "x/net": {"Version": "v0.63.0", "Time": days_ago(20)}}

        def fetch(url, headers):
            return next(answer for key, answer in answers.items() if key in url)

        code, out = self.run_main("--base", self.base, "--head", head, "--latest", fetch=fetch)
        self.assertEqual(code, 0)
        self.assertIn("github.com/google/go-licenses/v2 v2.0.1 (indirect, new manifest) -> current", out)
        self.assertIn("golang.org/x/net v0.43.0 (indirect, new manifest) -> behind: latest stable is v0.63.0", out)
        self.assertIn("go directive hack/licenses/go.mod: `toolchain go1.27.3`", out)
        self.assertIn("Summary: 1 behind, 1 current", out)

    def test_a_behind_pin_and_a_dead_registry_still_exit_zero(self):
        self.repo.write("hack/licenses/go.mod", TOOL_GOMOD)
        head = self.repo.commit("tool")

        def refuse(url, headers):
            raise OSError("down")

        code, out = self.run_main("--base", self.base, "--head", head, "--latest", fetch=refuse)
        self.assertEqual(code, 0)
        self.assertIn("not checked", out)

    def test_no_new_pin_prints_the_one_line(self):
        code, out = self.run_main("--base", self.base)
        self.assertEqual((code, out), (0, f"New pins: none in {self.base}..the working tree.\n"))

    def test_a_ref_git_cannot_read_exits_two(self):
        code, _ = self.run_main("--base", "no-such-ref")
        self.assertEqual(code, 2)


class RepositoryAgreementTest(unittest.TestCase):
    """The numbers and names this script shares with the tree."""

    def test_the_cooldown_is_dependabots(self):
        config = (check_new_pins.REPO / check_new_pins.DEPENDABOT_CONFIG).read_text(encoding="utf-8")
        days = {int(value) for value in check_new_pins.COOLDOWN_KEY_RE.findall(config)}
        self.assertEqual(days, {check_new_pins.COOLDOWN_DAYS})

    def test_the_rule_file_and_the_make_target_name_this_script(self):
        rule = (check_new_pins.REPO / ".agents/rules/dependency_pins.md").read_text(encoding="utf-8")
        self.assertIn("make new-pins", rule)
        self.assertIn("scripts/check_new_pins.py", rule)
        makefile = (check_new_pins.REPO / "Makefile").read_text(encoding="utf-8")
        self.assertRegex(makefile, r"(?m)^new-pins:.*## ")


if __name__ == "__main__":
    unittest.main()
