"""`gh`'s raw-read flag reaches `gh`'s raw reads, once, and the image's `gh` knows it.

`gh api` refuses a non-JSON body that holds a terminal escape sequence unless
it is passed `--allow-escape-sequences`, and the broker reads one such body: a
pull request's diff. The forge that owns the binary declares the flag
(`Forge.cli_raw_read_args`) and the CLI transport built for it appends the
declaration to a raw read. test_providers_http_transport.py holds that
mechanism with a stand-in flag; this file holds what is `gh`'s own: the exact
command lines, which forge declares the flag, and that the `gh` the image
installs accepts it.

    python3 -m pytest -q agents/platform/scripts/test_providers_cli_raw_flags.py
"""

from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

import providers

SCRIPTS = Path(__file__).resolve().parent
# Read through the package surface: test_providers_boundary.py keeps everything
# outside `providers` from importing a provider's own modules.
GitHubForge = next(forge for forge in providers.AVAILABLE if forge.name == "github")
RAW_READ_FLAG = "--allow-escape-sequences"
# What every `gh api` call ends with: the answer's head, where the quota is
# reported (test_providers_cli_headers.py).
HEADERS_FLAG = "--include"
DIFF_MEDIA_TYPE = "application/vnd.github.v3.diff"
REPO_ROOT = SCRIPTS.parents[2]
DOCKERFILE = REPO_ROOT / "deploy" / "docker" / "Dockerfile"
# The one source file that may spell the flag: the forge that owns `gh`.
FLAG_HOME = SCRIPTS / "providers" / "github" / "forge.py"
PATH = "repos/acme/infra/pulls/9"
ENTERPRISE_HOST = "ghe.example.com"
ARG_RE = r"^ARG {name}=(\S+)$"
# The first `gh` release whose `api` knows the flag; an older one rejects it.
FLAG_FLOOR = (2, 97, 0)


class Recorder:
    """A stand-in for the runner: keeps each argv and answers with text."""

    def __init__(self, text: str = "{}") -> None:
        self.text = text
        self.calls: list[list[str]] = []

    def __call__(self, argv, stdin=None):
        self.calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, self.text, "")


def transport_for(forge, recorder):
    """The CLI transport as `VcsBroker._transport` builds it for a forge."""
    return providers.CliTransport(
        recorder, forge.cli, forge.error_overrides, forge.cli_raw_read_args, headers_args=forge.cli_headers_args
    )


class GitHubRawReadTest(unittest.TestCase):
    def test_the_diff_read_passes_the_flag_once_after_the_media_type(self) -> None:
        recorder = Recorder("diff --git a/x b/x\n+\x1b[31mred\x1b[0m\n")
        text = transport_for(GitHubForge(), recorder).api("GET", PATH, raw=DIFF_MEDIA_TYPE)
        self.assertEqual(
            recorder.calls,
            [["gh", "api", "--method", "GET", PATH, "-H", f"Accept: {DIFF_MEDIA_TYPE}", RAW_READ_FLAG, HEADERS_FLAG]],
        )
        # The body is the caller's as the forge sent it, escape bytes included.
        self.assertEqual(text, recorder.text)

    def test_json_reads_writes_and_whoami_are_unchanged(self) -> None:
        recorder = Recorder()
        transport = transport_for(GitHubForge(), recorder)
        transport.api("GET", PATH)
        transport.api("GET", "repos/acme/infra/issues", params={"state": "open"})
        transport.api("POST", "repos/acme/infra/issues", body={"title": "t"})
        recorder.text = "github.com\n  Logged in to github.com account bot (keyring)\n"
        transport.whoami()
        self.assertEqual(
            recorder.calls,
            [
                ["gh", "api", "--method", "GET", PATH, HEADERS_FLAG],
                ["gh", "api", "--method", "GET", "repos/acme/infra/issues?state=open", HEADERS_FLAG],
                ["gh", "api", "--method", "POST", "repos/acme/infra/issues", "--input", "-", HEADERS_FLAG],
                ["gh", "auth", "status"],
            ],
        )


class OtherForgesTest(unittest.TestCase):
    def test_only_the_github_forge_declares_raw_read_arguments(self) -> None:
        self.assertEqual(providers.Forge.cli_raw_read_args, ())
        self.assertEqual(GitHubForge.cli_raw_read_args, (RAW_READ_FLAG,))
        for forge_class in providers.AVAILABLE:
            if forge_class is GitHubForge:
                continue
            with self.subTest(forge=forge_class.name):
                self.assertEqual(forge_class.cli_raw_read_args, ())
                self.assertEqual(forge_class.cli, "")

    def test_a_github_enterprise_instance_has_no_cli_to_hand_the_flag_to(self) -> None:
        forge = GitHubForge(host=ENTERPRISE_HOST)
        self.assertEqual(forge.cli, "")
        self.assertEqual(forge.transport, "http")


class NothingElseGainsTheFlagTest(unittest.TestCase):
    def test_no_other_script_spells_the_flag(self) -> None:
        # The forge declares it and the transport copies the declaration; a
        # second spelling would be a `gh` call that takes the flag outside a
        # raw read, or another CLI handed a flag it does not know.
        spelled = [
            str(path.relative_to(SCRIPTS))
            for path in SCRIPTS.rglob("*.py")
            if not path.name.startswith("test_") and RAW_READ_FLAG in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(spelled, [str(FLAG_HOME.relative_to(SCRIPTS))])


class ImagePinKnowsTheFlagTest(unittest.TestCase):
    """The broker code and `gh` ship in one image; the build holds them in step."""

    def test_the_image_build_fails_for_a_gh_that_rejects_the_flag(self) -> None:
        text = DOCKERFILE.read_text(encoding="utf-8")
        self.assertRegex(text, rf"gh api --help \| grep -q -- {re.escape(RAW_READ_FLAG)}\b")

    def test_the_pinned_gh_is_at_or_above_the_first_release_with_the_flag(self) -> None:
        match = re.search(ARG_RE.format(name="GH_VERSION"), DOCKERFILE.read_text(encoding="utf-8"), re.MULTILINE)
        self.assertIsNotNone(match, "no ARG GH_VERSION=<version>")
        self.assertGreaterEqual(tuple(int(part) for part in match.group(1).split(".")), FLAG_FLOOR)


if __name__ == "__main__":
    unittest.main()
