#!/usr/bin/env python3
"""Unit tests for scripts/check_new_pins.py.

Run: cd scripts && python3 -m unittest test_check_new_pins

Each range is a git repository built in a temporary directory, and each
registry answer is a dictionary the test supplies, so no test reads the
network. The cases are the ones the rule turns on: a name the base did not
have is in the list, a bump is not, an indirect line counts only in a new
go.mod or for a tool the range adds, a release inside the cooldown does not
make a pin behind, and no manifest or registry answer stops the report.
"""

import contextlib
import datetime
import http.client
import io
import json
import os
import subprocess
import unittest
import urllib.error
from pathlib import Path
from tempfile import TemporaryDirectory

import check_new_pins

NOW = datetime.datetime(2026, 12, 7, tzinfo=datetime.timezone.utc)
GIT_IDENTITY = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
# `make test-python` runs this file, and a person may have the target's own variables exported: none
# of them is the inner run's.
MAKE_VARIABLES_OF_THE_OUTER_RUN = ("MAKEFLAGS", "MFLAGS", "MAKELEVEL", "BASE", "LATEST")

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
            [("pip", "rich", "13.0", FLOOR), ("pip", "ruff", "0.9.1", ""), ("pip", "py-yaml", "6.0.2", "")],
        )

    def test_npm_dependency_in_a_new_and_an_existing_package_json(self):
        self.repo.write("site/package.json", json.dumps({"dependencies": {"astro": "^7.4.13", "sharp": "~0.35.5"}}))
        self.repo.write("harness/package.json", json.dumps({"dependencies": {"@scope/sdk": "0.3.236"}}))
        self.assertEqual(
            self.pins(self.repo.commit("npm")),
            [("npm", "@scope/sdk", "0.3.236", ""), ("npm", "sharp", "0.35.5", FLOOR)],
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


    def test_a_dockerfile_image_keeps_its_tag_and_its_digest(self):
        digest = "@sha256:" + "ab" * 32
        self.repo.write("y/Dockerfile", f"FROM debian:trixie-slim{digest} AS base\nFROM busybox{digest}\nFROM nginx:1.29\n")
        self.assertEqual(
            [(name, version) for _, name, version, _ in self.pins(self.repo.commit("digests"))],
            [("debian", f"trixie-slim{digest}"), ("busybox", digest), ("nginx", "1.29")],
        )

    def test_a_registry_port_is_not_the_tag_of_a_dockerfile_image(self):
        digest = "@sha256:" + "ab" * 32
        self.repo.write("z/Dockerfile", f"FROM localhost:5000/repo/image:1.2.3\nFROM registry.example:443/other:2.0{digest} AS build\n")
        self.assertEqual(
            [(name, version) for _, name, version, _ in self.pins(self.repo.commit("port"))],
            [("localhost:5000/repo/image", "1.2.3"), ("registry.example:443/other", f"2.0{digest}")],
        )

    def test_a_dockerfile_comment_names_no_stage(self):
        self.repo.write("z/Dockerfile", "FROM ${BASE}:${V} AS build\n# Same base image as debian\nFROM debian:trixie-slim\nFROM build\n")
        self.assertEqual([(name, version) for _, name, version, _ in self.pins(self.repo.commit("comment"))], [("debian", "trixie-slim")])

    def test_a_comment_after_a_go_mod_block_bracket_does_not_hide_the_block(self):
        self.repo.write(
            "a/go.mod",
            "module example.com/a\n\ngo 1.27.0\n\ntool ( // generators\n\tgithub.com/x/kit/cmd/gen\n) // end of the tools\n\n"
            "require ( // direct\n\tgithub.com/old/dep v1.0.0\n\tgithub.com/new/dep v1.3.0\n) // end\n\n"
            "require github.com/after/close v1.0.0\n\nrequire (\n\tgithub.com/x/kit v1.4.0 // indirect\n"
            "\tgithub.com/other/indirect v0.2.0 // indirect\n)\n",
        )
        self.assertEqual(
            self.pins(self.repo.commit("comments")),
            [
                ("gomod", "github.com/new/dep", "v1.3.0", ""),
                ("gomod", "github.com/after/close", "v1.0.0", ""),
                ("gomod", "github.com/x/kit", "v1.4.0", "indirect, tool"),
            ],
        )

    def test_a_tool_added_to_an_existing_module_is_listed_though_go_marks_it_indirect(self):
        self.repo.write(
            "a/go.mod",
            GOMOD_BASE.replace("require (", "tool github.com/google/go-licenses/v2\n\nrequire (").replace(
                ")\n",
                "\tgithub.com/google/go-licenses/v2 v2.0.1 // indirect\n\tgithub.com/google/licenseclassifier/v2 v2.0.0 // indirect\n)\n",
            ),
        )
        self.assertEqual(
            self.pins(self.repo.commit("tool")),
            [("gomod", "github.com/google/go-licenses/v2", "v2.0.1", "indirect, tool")],
        )

    def test_a_tool_in_a_block_belongs_to_the_longest_module_path_that_is_its_prefix(self):
        self.repo.write(
            "a/go.mod",
            GOMOD_BASE.replace("require (", "tool (\n\tgithub.com/x/kit/cmd/gen/internal/run // generator\n)\n\nrequire (")
            + "\nrequire (\n\tgithub.com/x/kit v1.4.0 // indirect\n\tgithub.com/x/kit/cmd/gen v0.3.0 // indirect\n"
            "\tgithub.com/x/kit/cmd/generic v0.1.0 // indirect\n)\n",
        )
        self.assertEqual(self.pins(self.repo.commit("tool")), [("gomod", "github.com/x/kit/cmd/gen", "v0.3.0", "indirect, tool")])

    def test_a_tool_the_base_already_had_does_not_list_a_new_indirect_line(self):
        with_tool = GOMOD_BASE.replace("require (", "tool github.com/kit/tool/cmd\n\nrequire (")
        self.repo.write("a/go.mod", with_tool)
        self.base = self.repo.commit("the tool is at the base")
        self.repo.write("a/go.mod", with_tool.replace(")\n", "\tgithub.com/kit/tool v1.0.0 // indirect\n)\n"))
        self.assertEqual(self.pins(self.repo.commit("indirect")), [])

    def test_a_manifest_that_is_not_utf8_at_a_commit_does_not_stop_the_report(self):
        (self.repo.root / "requirements.txt").write_bytes("requests==2.0.0\n".encode("utf-16"))
        self.repo.git("add", "-A")
        head = self.repo.commit("utf-16")
        self.pins(head)

    def test_a_sibling_module_replaced_by_a_directory_is_not_a_pin(self):
        self.repo.write(
            "a/go.mod",
            GOMOD_BASE.replace(
                ")\n",
                "\texample.com/sibling v0.0.0\n\texample.com/other v0.0.0-00010101000000-000000000000\n"
                "\tgithub.com/forked/dep v1.1.0\n)\n",
            )
            + "\nreplace example.com/sibling => ../sibling\n"
            "\nreplace (\n\texample.com/other v0.0.0-00010101000000-000000000000 => ./other\n"
            "\tgithub.com/forked/dep => github.com/fork/dep v1.1.1\n)\n",
        )
        self.assertEqual(self.pins(self.repo.commit("replace")), [("gomod", "github.com/forked/dep", "v1.1.0", "")])

    def test_a_workflow_or_action_of_this_repository_is_not_a_pin(self):
        self.repo.write(
            ".github/workflows/call.yml",
            "jobs:\n  a:\n    uses: gke-labs/kube-agents/.github/workflows/reuse.yml@main\n"
            "  b:\n    uses: ./.github/workflows/local.yml # zizmor: ignore[secrets-inherit]\n"
            "  c:\n    steps:\n      - uses: gke-labs/kube-agents@v1\n      - uses: gke-labs/kube-agents-robot/act@v2\n",
        )
        self.assertEqual(self.pins(self.repo.commit("call")), [("actions", "gke-labs/kube-agents-robot/act", "v2", "")])

    def test_an_action_comment_that_is_not_a_version_is_not_the_version(self):
        sha = "3fb12ec12f41e471780db15c232d5dd185dcb514"
        self.repo.write(
            ".github/workflows/x.yml",
            f"jobs:\n  s:\n    steps:\n      - uses: a/bare@{sha}\n      - uses: b/ignored@{sha} # zizmor: ignore[x]\n"
            f"      - uses: c/labelled@{sha} # pin: v2\n      - uses: d/tagged@v3 # zizmor: ignore[x]\n",
        )
        self.assertEqual(
            self.pins(self.repo.commit("x")),
            [("actions", "a/bare", sha, ""), ("actions", "b/ignored", sha, ""), ("actions", "c/labelled", sha, ""), ("actions", "d/tagged", "v3", "")],
        )

    def test_the_working_tree_is_the_head_when_none_is_given(self):
        self.repo.write("c/go.mod", "module example.com/c\n\ngo 1.27.0\n\nrequire github.com/x/y v1.2.3\n")
        self.assertEqual(self.pins(None), [("gomod", "github.com/x/y", "v1.2.3", "")])


MALFORMED_MANIFESTS = {
    "site/package.json": ("[]", '{"dependencies": ["astro"]}', "{not json"),
    "bench/pyproject.toml": ('project = "x"\n', "[project]\ndependencies = 3\n", '[project]\noptional-dependencies = ["a"]\n', "[project\n"),
    "images.json": ('{"images": 3}', "[]", "{"),
}
WELL_FORMED_MANIFESTS = {
    "site/package.json": json.dumps({"dependencies": {"astro": "^7.4.12", "sharp": "~0.35.5"}}),
    "bench/pyproject.toml": '[project]\ndependencies = ["rich>=13.0"]\n',
    "images.json": json.dumps({"images": [{"origin": "third-party", "repository": "docker.io/library/nats", "tag": "2.12.1"}]}),
}


class MalformedManifestTest(RangeCase):
    """A manifest of the wrong shape is one "not read" line; the other files are still read."""

    def read(self, head: str) -> tuple[list[str], list[str]]:
        unread: list[str] = []
        found = check_new_pins.new_pins(self.repo.root, self.base, head, unread)
        return [pin.name for pin in found], unread

    def test_a_malformed_manifest_at_the_head_is_named_and_the_rest_is_read(self):
        for path, texts in MALFORMED_MANIFESTS.items():
            for text in texts:
                with self.subTest(path=path, text=text):
                    self.repo.write(path, text)
                    self.repo.write("b/go.mod", "module example.com/b\n\ngo 1.27.0\n\nrequire github.com/x/y v1.2.3\n")
                    names, unread = self.read(self.repo.commit("malformed"))
                    self.assertEqual(names, ["github.com/x/y"])
                    self.assertEqual(len(unread), 1)
                    self.assertIn(f"- {path}: not read, the file at the head", unread[0])
                    self.repo.git("reset", "-q", "--hard", self.base)

    def test_a_malformed_manifest_at_the_base_is_named(self):
        for path, texts in MALFORMED_MANIFESTS.items():
            for text in texts:
                with self.subTest(path=path, text=text):
                    self.repo.write(path, text)
                    self.base = self.repo.commit("malformed base")
                    self.repo.write(path, WELL_FORMED_MANIFESTS[path])
                    names, unread = self.read(self.repo.commit("repaired"))
                    self.assertEqual(names, [])
                    self.assertEqual(len(unread), 1)
                    self.assertIn(f"- {path}: not read, the file at the base", unread[0])

    def test_the_report_prints_the_line_and_exits_zero(self):
        self.repo.write("site/package.json", "[]")
        head = self.repo.commit("malformed")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = check_new_pins.main(["--root", str(self.repo.root), "--base", self.base, "--head", head, "--latest"], fetch=None, now=NOW)
        self.assertEqual(code, 0)
        self.assertIn("- site/package.json: not read", out.getvalue())
        self.assertNotIn("New pins: none", out.getvalue())
        self.assertNotIn("Summary", out.getvalue())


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

    def test_a_comment_after_the_toolchain_line_does_not_hide_it(self):
        self.repo.write("hack/licenses/go.mod", TOOL_GOMOD.replace("go 1.27.0\n", "go 1.27.0 // floor\n").replace("go1.27.3", "go1.27.4 // note"))
        head = self.repo.commit("tool")
        self.assertEqual(check_new_pins.go_directive_mismatches(self.repo.root, self.base, head), [])


def pin(ecosystem: str, name: str, version: str, note: str = "") -> check_new_pins.Pin:
    return check_new_pins.Pin(ecosystem, "manifest", name, version, note)


def days_ago(days: int) -> str:
    return (NOW - datetime.timedelta(days=days)).isoformat().replace("+00:00", "Z")


def status(found: check_new_pins.Pin, answer: object) -> tuple[str, str]:
    return status_from(found, lambda url, headers: answer)


def status_from(found: check_new_pins.Pin, fetch) -> tuple[str, str]:
    latest = check_new_pins.lookup(found, fetch, NOW)
    return check_new_pins.status_of(found, latest, NOW, check_new_pins.COOLDOWN_DAYS)


class GoProxy:
    """A module proxy: `@latest` is the highest version, `@v/list` is text, `.info` dates one version."""

    def __init__(self, ages: dict[str, int], listing: object = None):
        self.ages = ages
        self.listing = "\n".join(ages) + "\n" if listing is None else listing
        self.urls: list[str] = []

    def __call__(self, url: str, headers: dict) -> object:
        self.urls.append(url)
        if url.endswith("/@latest"):
            newest = max((version for version in self.ages if "-" not in version), key=check_new_pins.version_key)
            return {"Version": newest, "Time": days_ago(self.ages[newest])}
        if url.endswith("/@v/list"):
            if isinstance(self.listing, Exception):
                raise self.listing
            return self.listing
        version = url.rsplit("/", 1)[-1].removesuffix(".info")
        return {"Version": version, "Time": days_ago(self.ages[version])}

    def dated(self) -> list[str]:
        return [url.rsplit("/", 1)[-1].removesuffix(".info") for url in self.urls if url.endswith(".info")]


X_NET = "golang.org/x/net"
COOLDOWN = check_new_pins.COOLDOWN_DAYS
FLOOR = check_new_pins.NOTE_FLOOR


class StatusTest(unittest.TestCase):
    def test_gomod_current_and_behind(self):
        answer = {"Version": "v0.63.0", "Time": days_ago(20)}
        self.assertEqual(status(pin("gomod", "golang.org/x/net", "v0.63.0"), answer), ("current", ""))
        self.assertEqual(status(pin("gomod", "golang.org/x/net", "v0.43.0"), answer)[0], "behind")

    def test_gomod_is_held_to_the_newest_release_outside_the_cooldown(self):
        proxy = GoProxy({"v0.43.0": 400, "v0.62.0": 30, "v0.63.0": 10, "v0.63.1": 5, "v0.64.0": 2})
        behind = status_from(pin("gomod", X_NET, "v0.43.0"), proxy)
        self.assertEqual(behind[0], "behind")
        self.assertIn("v0.63.0", behind[1])
        # Newest first, and no further than the first release outside the cooldown.
        self.assertEqual(proxy.dated(), ["v0.63.1", "v0.63.0"])
        self.assertEqual(status_from(pin("gomod", X_NET, "v0.63.0"), proxy)[0], "cooldown")
        self.assertEqual(status_from(pin("gomod", X_NET, "v0.64.0"), proxy), ("current", ""))

    def test_gomod_reads_the_list_only_when_the_latest_is_inside_the_cooldown(self):
        proxy = GoProxy({"v0.43.0": 400, "v0.63.0": 10, "v0.64.0": COOLDOWN})
        self.assertEqual(status_from(pin("gomod", X_NET, "v0.43.0"), proxy)[0], "behind")
        self.assertEqual(proxy.urls, ["https://proxy.golang.org/golang.org/x/net/@latest"])

    def test_gomod_pre_release_outside_the_cooldown_does_not_make_a_pin_behind(self):
        proxy = GoProxy({"v0.63.0": 40, "v0.64.0-rc.1": 20, "v0.64.0-0.20260101000000-0123456789ab": 20, "v0.64.0": 2})
        self.assertEqual(status_from(pin("gomod", X_NET, "v0.63.0"), proxy)[0], "cooldown")
        self.assertEqual(proxy.dated(), [])

    def test_gomod_version_list_that_cannot_be_read_is_not_checked(self):
        ages = {"v0.63.0": 10, "v0.64.0": 2}
        found = pin("gomod", X_NET, "v0.43.0")
        for listing in (urllib.error.URLError("no route"), {"not": "text"}, ["v0.63.0"]):
            with self.subTest(listing=listing):
                self.assertEqual(status_from(found, GoProxy(ages, listing))[0], "not checked")

        def no_info(url, headers):
            if url.endswith(".info"):
                raise urllib.error.HTTPError(url, 404, "not found", None, None)
            return GoProxy(ages)(url, headers)

        self.assertEqual(status_from(found, no_info)[0], "not checked")

    def test_gomod_dates_a_bounded_number_of_releases(self):
        limit = check_new_pins.GO_INFO_REQUEST_LIMIT
        ages = {f"v1.{minor}.0": 1 for minor in range(1, limit + 3)}
        proxy = GoProxy({"v1.0.0": 300, **ages})
        result = status_from(pin("gomod", "m", "v1.0.0"), proxy)
        self.assertEqual(result, ("not checked", check_new_pins.REASON_TOO_MANY_IN_COOLDOWN.format(limit=limit)))
        self.assertEqual(len(proxy.dated()), limit)
        # At the limit and not over it, every release was dated: nothing older is newer than the pin.
        few = GoProxy({"v1.0.0": 300, **{f"v1.{minor}.0": 1 for minor in range(1, limit + 2)}})
        self.assertEqual(status_from(pin("gomod", "m", "v1.0.0"), few)[0], "cooldown")
        self.assertEqual(len(few.dated()), limit)

    def test_the_cooldown_boundary_is_the_day_the_release_reaches_its_age(self):
        on_the_day = {"dist-tags": {"latest": "2.0.0"}, "time": {"1.0.0": days_ago(90), "2.0.0": days_ago(COOLDOWN)}}
        self.assertEqual(status(pin("npm", "x", "1.0.0"), on_the_day)[0], "behind")
        day_before = {"dist-tags": {"latest": "2.0.0"}, "time": {"1.0.0": days_ago(90), "2.0.0": days_ago(COOLDOWN - 1)}}
        self.assertEqual(status(pin("npm", "x", "1.0.0"), day_before)[0], "cooldown")
        older = {
            "dist-tags": {"latest": "2.0.0"},
            "time": {"1.0.0": days_ago(90), "1.1.0": days_ago(COOLDOWN - 1), "1.2.0": days_ago(COOLDOWN), "2.0.0": days_ago(1)},
        }
        self.assertEqual(status(pin("npm", "x", "1.2.0"), older)[0], "cooldown")
        held = status(pin("npm", "x", "1.0.0"), older)
        self.assertEqual((held[0], "1.2.0" in held[1]), ("behind", True))
        self.assertEqual(status_from(pin("gomod", "m", "v1.0.0"), GoProxy({"v1.0.0": 90, "v1.1.0": COOLDOWN}))[0], "behind")
        self.assertEqual(status_from(pin("gomod", "m", "v1.0.0"), GoProxy({"v1.0.0": 90, "v1.1.0": COOLDOWN - 1}))[0], "cooldown")

    def test_a_pre_release_outside_the_cooldown_does_not_make_a_pin_behind(self):
        answer = {
            "dist-tags": {"latest": "2.0.0"},
            "time": {"1.0.0": days_ago(90), "2.0.0-beta.1": days_ago(30), "2.0.0": days_ago(1)},
        }
        self.assertEqual(status(pin("npm", "x", "1.0.0"), answer)[0], "cooldown")

    def test_a_young_latest_with_no_other_release_to_read_is_not_checked(self):
        latest = check_new_pins.Latest("2.0.0", NOW - datetime.timedelta(days=1))
        self.assertEqual(check_new_pins.status_of(pin("pip", "x", "1.0.0"), latest, NOW, COOLDOWN)[0], "not checked")

    def test_gomod_pseudo_versions_order_by_commit_time(self):
        answer = {"Version": "v0.0.0-20241129210726-2c02b8208cf8", "Time": days_ago(700)}
        found = pin("gomod", "github.com/golang/groupcache", "v0.0.0-20210331224755-41bb18bfe9da")
        self.assertEqual(status(found, answer)[0], "behind")

    def test_a_lower_bound_reads_floor_and_asks_no_registry(self):
        def no_fetch(url, headers):
            raise AssertionError(f"a lower bound asked {url}")

        for ecosystem in ("pip", "npm"):
            found = pin(ecosystem, "x", "1.0.0", FLOOR)
            latest = check_new_pins.lookup(found, no_fetch, NOW)
            self.assertEqual(check_new_pins.status_of(found, latest, NOW, COOLDOWN), ("floor", check_new_pins.REASON_FLOOR))

    def test_the_hash_of_a_pseudo_version_is_not_a_pre_release_mark(self):
        answer = {"Version": "v0.0.0-20261001000000-0123456789ef", "Time": days_ago(60)}
        self.assertEqual(status(pin("gomod", "m", "v0.0.0-20260928230214-8a89bd6388cc"), answer)[0], "behind")
        tagged = {"Version": "v1.1.0", "Time": days_ago(60)}
        self.assertEqual(status(pin("gomod", "m", "v1.0.3-0.20250322232337-35a7c28c31ee"), tagged)[0], "behind")
        self.assertEqual(status(pin("gomod", "m", "v1.0.3-rc.1.0.20250322232337-0123456789ef"), tagged)[0], "ahead")
        # A release whose build metadata or commit reads like a mark is still the release a pin is held to.
        latest = check_new_pins.Latest(
            "2.0.0", NOW - datetime.timedelta(days=1), others=(("1.5.0+build.1a2", NOW - datetime.timedelta(days=30)),)
        )
        self.assertEqual(check_new_pins.status_of(pin("npm", "x", "1.0.0"), latest, NOW, COOLDOWN)[0], "behind")

    def test_a_pseudo_version_before_a_release_orders_below_it_and_above_the_release_under_it(self):
        key = check_new_pins.version_key
        before = "v1.0.3-0.20250322232337-35a7c28c31ee"
        self.assertLess(key("v1.0.2"), key(before))
        self.assertLess(key(before), key("v1.0.3"))
        self.assertLess(key(before), key("v1.0.3-0.20250401000000-0123456789ef"))
        self.assertEqual(status(pin("gomod", "m", before), {"Version": "v1.0.3", "Time": days_ago(60)})[0], "behind")
        self.assertEqual(status(pin("gomod", "m", before), {"Version": "v1.0.2", "Time": days_ago(60)})[0], "ahead")
        young = GoProxy({"v1.0.2": 90, "v1.0.3": 2})
        self.assertEqual(status_from(pin("gomod", "m", before), young)[0], "cooldown")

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

    def test_action_reads_the_highest_stable_release_and_not_a_pre_release(self):
        answer = [
            {"tag_name": "v0.4.0-rc1", "published_at": days_ago(9), "prerelease": True},
            {"tag_name": "v0.5.0-beta.1", "published_at": days_ago(8)},
            {"tag_name": "v9.0.0", "published_at": None, "draft": True},
            {"tag_name": "v0.3.1", "published_at": days_ago(180)},
            {"tag_name": "v0.2.6", "published_at": days_ago(260)},
        ]
        behind = status(pin("actions", "aquasecurity/setup-trivy", "v0.2.6"), answer)
        self.assertEqual(behind[0], "behind")
        self.assertIn("v0.3.1", behind[1])

    def test_action_latest_is_the_highest_version_not_the_last_published(self):
        answer = [
            {"tag_name": "codeql-bundle-v2.99.0", "published_at": days_ago(10)},
            {"tag_name": "v3.28.9", "published_at": days_ago(12)},
            {"tag_name": "v4.31.2", "published_at": days_ago(20)},
            {"tag_name": "v4.31.1", "published_at": days_ago(40)},
        ]
        self.assertEqual(status(pin("actions", "github/codeql-action/init", "v4.31.2"), answer), ("current", ""))
        behind = status(pin("actions", "github/codeql-action/init", "v4.31.1"), answer)
        self.assertEqual((behind[0], "v4.31.2" in behind[1]), ("behind", True))
        only_bundles = [{"tag_name": "codeql-bundle-v2.99.0", "published_at": days_ago(10)}]
        self.assertEqual(
            status(pin("actions", "github/codeql-action/init", "v4.31.1"), only_bundles),
            ("not checked", check_new_pins.REASON_NO_VERSION_TAG),
        )

    def test_an_action_pinned_by_commit_with_no_version_is_not_checked_and_not_looked_up(self):
        def unexpected(url, headers):
            raise AssertionError(f"a pin with no version was looked up: {url}")

        found = pin("actions", "a/bare", "3fb12ec12f41e471780db15c232d5dd185dcb514")
        self.assertEqual(status_from(found, unexpected), ("not checked", check_new_pins.REASON_NO_VERSION_COMMENT))

    def test_no_lookup_failure_is_an_exception(self):
        cut_short = http.client.IncompleteRead(b"{")
        refused_url = http.client.InvalidURL("URL can't contain control characters")
        for failure in (cut_short, refused_url, urllib.error.URLError("no route"), TimeoutError("timed out"), UnicodeError("idna")):
            def refuse(url, headers, failure=failure):
                raise failure

            for ecosystem in ("gomod", "pip", "npm", "actions"):
                with self.subTest(failure=type(failure).__name__, ecosystem=ecosystem):
                    result = status_from(pin(ecosystem, "some name", "1.0.0"), refuse)
                    self.assertEqual(result[0], "not checked")
                    self.assertIn(type(failure).__name__, result[1])
        wrong_shapes = ["<html>busy</html>", [], [3], {}, {"info": 3}, {"info": {"version": "2"}, "releases": {"2": 3}},
                        {"info": {"version": "2"}, "releases": []}, {"dist-tags": 3}, {"dist-tags": {"latest": "2"}, "time": 3},
                        {"Version": "v2", "Time": 3}, {"message": "API rate limit exceeded"}, None, 3]
        for answer in wrong_shapes:
            for ecosystem in ("gomod", "pip", "npm", "actions"):
                with self.subTest(answer=answer, ecosystem=ecosystem):
                    self.assertIn(status(pin(ecosystem, "name", "1.0.0"), answer)[0], ("not checked", "behind"))
        self.assertEqual(status(pin("actions", "o/r", "v1"), {"message": "API rate limit exceeded"})[0], "not checked")
        self.assertEqual(status(pin("pip", "x", "1"), [])[0], "not checked")
        self.assertEqual(status(pin("npm", "x", "1"), {"dist-tags": 3})[0], "not checked")

    def test_a_registry_that_fails_gives_not_checked(self):
        def refuse(url, headers):
            raise urllib.error.URLError("no route")

        found = pin("gomod", "golang.org/x/net", "v0.43.0")
        latest = check_new_pins.lookup(found, refuse, NOW)
        self.assertEqual(check_new_pins.status_of(found, latest, NOW, 7)[0], "not checked")
        self.assertEqual(status(found, {"unexpected": "shape"})[0], "not checked")

    def test_an_image_has_no_lookup(self):
        self.assertEqual(status(pin("image", "alpine", "3.22"), {}), ("not checked", check_new_pins.REASON_NO_REGISTRY))

    def test_the_module_proxy_path_escapes_upper_case(self):
        seen = []

        def record(url, headers):
            seen.append(url)
            return {"Version": "v1.0.0", "Time": days_ago(30)}

        check_new_pins.lookup(pin("gomod", "github.com/BurntSushi/toml", "v1.0.0"), record, NOW)
        self.assertEqual(seen, ["https://proxy.golang.org/github.com/!burnt!sushi/toml/@latest"])


class MainTest(RangeCase):
    def run_main(self, *argv: str, fetch=None) -> tuple[int, str]:
        code, out, _ = self.run_all(*argv, fetch=fetch)
        return code, out

    def run_all(self, *argv: str, fetch=None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = check_new_pins.main(["--root", str(self.repo.root), *argv], fetch=fetch, now=NOW)
        return code, out.getvalue(), err.getvalue()

    def short(self, commit: str) -> str:
        return self.repo.git("rev-parse", "--short", commit)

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
        span = f"{self.short(self.base)} (the merge base with {self.base})..the working tree"
        self.assertEqual((code, out), (0, f"New pins: none in {span}.\n"))

    def test_a_ref_git_cannot_read_exits_two(self):
        self.repo.git("update-ref", "refs/remotes/origin/main", self.base)
        for argv in (("--base", "no-such-ref"), ("--base", "no-such-ref", "--exact-base")):
            code, _ = self.run_main(*argv)
            self.assertEqual(code, 2)

    def test_a_dead_connection_mid_answer_still_exits_zero(self):
        self.repo.write("hack/licenses/go.mod", TOOL_GOMOD)
        head = self.repo.commit("tool")

        def cut_short(url, headers):
            raise http.client.IncompleteRead(b"{")

        code, out = self.run_main("--base", self.base, "--head", head, "--latest", fetch=cut_short)
        self.assertEqual(code, 0)
        self.assertIn("Summary: 2 not checked", out)

    def diverge(self) -> str:
        """`main` moves on with a pin of its own; the change under report branches from the base."""
        self.repo.write("m/go.mod", "module example.com/m\n\ngo 1.27.0\n\ntoolchain go1.27.4\n\nrequire github.com/main/only v1.0.0\n")
        tip = self.repo.commit("main moves")
        self.repo.git("switch", "-q", "-c", "change", self.base)
        self.repo.write("c/go.mod", "module example.com/c\n\ngo 1.27.0\n\ntoolchain go1.27.4\n\nrequire github.com/x/y v1.2.3\n")
        self.repo.commit("change")
        return tip

    def test_the_header_names_the_merge_base_the_pins_are_compared_with(self):
        tip = self.diverge()
        code, out = self.run_main("--base", "main")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines()[0], f"New pins in {self.short(self.base)} (the merge base with main)..the working tree:")
        self.assertIn("github.com/x/y v1.2.3", out)
        self.assertNotIn("github.com/main/only", out)
        code, out = self.run_main("--base", tip, "--exact-base")
        self.assertEqual(out.splitlines()[0], f"New pins in {tip}..the working tree:")

    def test_no_base_given_reads_upstream_main_then_origin_main(self):
        tip = self.diverge()
        self.repo.git("update-ref", "refs/remotes/origin/main", tip)
        code, out, err = self.run_all()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.splitlines()[0], f"New pins in {self.short(self.base)} (the merge base with origin/main)..the working tree:")
        self.repo.git("update-ref", "refs/remotes/upstream/main", "HEAD")
        code, out, _ = self.run_all()
        self.assertEqual((code, out), (0, f"New pins: none in {self.short('HEAD')} (the merge base with upstream/main)..the working tree.\n"))

    def test_no_base_given_and_neither_default_ref_exits_two_and_says_to_pass_one(self):
        code, out, err = self.run_all()
        self.assertEqual((code, out), (2, ""))
        self.assertIn("upstream/main or origin/main", err)
        self.assertIn("BASE=<ref>", err)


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

    def recipe(self, *variables: str) -> str:
        # `make test-python` runs this file: its flags and variables are not this run's.
        env = {name: value for name, value in os.environ.items() if name not in MAKE_VARIABLES_OF_THE_OUTER_RUN}
        done = subprocess.run(
            ["make", "-C", str(check_new_pins.REPO), "--no-print-directory", "-n", "new-pins", *variables],
            capture_output=True, text=True, check=True, env=env,
        )
        return " ".join(done.stdout.split())

    def test_the_make_target_asks_the_registries_only_for_latest_1(self):
        script = "python3 scripts/check_new_pins.py"
        self.assertEqual(self.recipe(), script)
        self.assertEqual(self.recipe("LATEST=0"), script)
        self.assertEqual(self.recipe("LATEST="), script)
        self.assertEqual(self.recipe("LATEST=1"), f"{script} --latest")
        self.assertEqual(self.recipe("BASE=origin/release", "LATEST=1"), f"{script} --base origin/release --latest")

    def test_the_search_for_the_actions_of_the_tree_is_a_posix_pattern(self):
        # Apple's git has no `\s` in `grep -E`: the pattern then matches nothing and every Action reads as new.
        self.assertNotIn("\\", check_new_pins.ACTION_USES_GREP)
        found = check_new_pins.git(check_new_pins.REPO, "grep", "-c", "-E", check_new_pins.ACTION_USES_GREP, "HEAD", "--", ".github")
        self.assertTrue(found.strip())

    def test_the_rule_names_every_status_the_report_prints(self):
        rule = (check_new_pins.REPO / ".agents/rules/dependency_pins.md").read_text(encoding="utf-8")
        statuses = [value for name, value in vars(check_new_pins).items() if name.startswith("STATUS_")]
        self.assertEqual(len(statuses), 6)
        for value in statuses:
            self.assertIn(f"`{value}`", rule)


if __name__ == "__main__":
    unittest.main()
