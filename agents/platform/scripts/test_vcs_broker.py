"""Tests for the broker-side version-control routes.

`clone` and `publish` run against a real `git` and real local repositories: the
properties being asserted are properties of what git does with a bundle, and a
mock would assert what this file believes git does. The forge is the seam that makes that possible — a test forge
registered in the host allowlist points `clone_url` at a directory, so the same
code path that would reach github.com reaches a bare repository on disk.

The collaboration verbs go the other way. There is no local GitHub, so those
tests drive a recorder in place of `gh` and assert two things a live call could
not tell apart: the request the forge composed, and the translation it applied to
the answer. The translation is the part with judgement in it.

Several test names say what is not proven. `test_publish_refuses_a_bundle_that
_carries_more_than_the_named_branch` is about the declaration matching the
contents; it is not a claim that the objects are safe, which is what never
checking the tree out is for, and which has its own test.
"""

from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import tarfile
import tempfile
import shutil
import time
import unittest
from types import MappingProxyType, SimpleNamespace
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import automation_rules
import automerge_eligibility
import automerge_switch
import automerge_switch_proposal
import providers
import repo_ref
import forge_budget
import vcs_broker
from providers import (
    BROKER_VERBS,
    LIBRARY_VERBS,
    COLLABORATION_VERBS,
    ForgeUnsupported,
    Registry,
    validate_branch,
    validate_labels,
    validate_limit,
    validate_number,
    validate_revision,
    validate_state,
)
from providers import pinned_base, short_branch
from vcs_broker import VcsBroker, route_table
from workspace_paths import WorkspaceError

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    # The default from Git 3.0, on every git of this file, the broker's
    # included: a call that takes a bare repository from its working directory
    # fails here before a git with that default runs it.
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "safe.bareRepository",
    "GIT_CONFIG_VALUE_0": "explicit",
}


def is_bare(path: Path | str) -> bool:
    """Whether `path` is a bare repository: git's own files are at its top."""
    return (Path(path) / "HEAD").is_file() and (Path(path) / "refs").is_dir()


def git(cwd: Path | str, *args: str, check: bool = True, env_override: dict[str, str] | None = None):
    # A bare repository is named, as `safe.bareRepository=explicit` asks.
    named = [vcs_broker.GIT_DIR_IS_CWD] if is_bare(cwd) else []
    return subprocess.run(
        ["git", *named, *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=check,
        env={**os.environ, **GIT_ENV, **(env_override or {})},
    )


def git_runner(argv, cwd, check=True, config=(), *, allow_http=False, stop=None):
    """The shape the broker's git runner presents.

    `config` is what the forge's credential asked for on this invocation. The
    executor turns it into a `GIT_CONFIG_COUNT` layer; here it becomes `-c`
    flags, which is the same precedence and is visible to an assertion.
    """
    del allow_http, stop
    flags = [flag for key, value in config for flag in ("-c", f"{key}={value}")]
    return subprocess.run(
        [argv[0], *flags, *argv[1:]],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=check,
        env={**os.environ, **GIT_ENV},
    )


class RecordingCredential:
    """A credential that writes down when it was made current.

    The lifecycle tests are about *ordering* -- that nothing is spent before
    the credential is refreshed -- which is observable without a token.
    """

    def __init__(self, log: list) -> None:
        self.log = log
        self.config: tuple[tuple[str, str], ...] = ()

    def ensure(self, repo: str) -> None:
        self.log.append(repo)

    def headers(self, repo: str) -> dict:
        return {}

    def git_config(self, repo: str) -> tuple[tuple[str, str], ...]:
        return self.config


class LocalForge(providers.Forge):
    """A forge whose repositories are directories.

    This is the whole point of the forge seam: `clone` and `publish` contain no
    forge at all, so pointing `clone_url` somewhere else is enough to run them
    for real against a bare repository on disk.
    """

    name = "local"
    hosts = ("local.test",)
    proposal_noun = "change proposal"

    def __init__(self, root: Path, minted: list | None = None) -> None:
        super().__init__()
        self.root = Path(root)
        self.minted: list[str] = [] if minted is None else minted
        self.credential = RecordingCredential(self.minted)

    @classmethod
    def for_config(cls, config):
        return ()

    def parse(self, url: str) -> str:
        return "/".join(providers.repo_segments(url, self.hosts))

    def clone_url(self, repo: str) -> str:
        return str(self.root / repo)


class ProposingLocalForge(LocalForge):
    """`LocalForge` plus the one collaboration verb the `advance` check asks.

    A directory has no proposals, so the plain `LocalForge` above is the forge
    that cannot be asked. This one answers, out of a set the test sets, and it
    is what proves the check is a lookup rather than a reading of the request.
    """

    verbs = ("proposal-list",)

    def __init__(self, root, minted=None, open_sources=(), author=""):
        super().__init__(root, minted)
        self.open_sources = set(open_sources)
        self.author = author
        self.listed: list[dict] = []

    def proposal_list(self, api, repo, payload):
        self.listed.append(dict(payload))
        source = payload.get("source")
        found = (
            [{"id": 1, "source": source, "author": self.author}]
            if source in self.open_sources
            else []
        )
        return {"proposals": found, "truncated": False}


class IdentityRequiredProposingForge(ProposingLocalForge):
    """`ProposingLocalForge` whose credential always belongs to an account."""

    identity_required = True


class NoLabelsNoIssuesForge(LocalForge):
    """A forge with proposals and no issue tracker and no labels: Bitbucket's shape.

    Each verb writes down the payload it was handed, so a test can see that a
    refused label field never reached the forge.
    """

    verbs = (
        "proposal-create",
        "proposal-list",
        "proposal-view",
        "proposal-comment",
        "proposal-update",
        "proposal-close",
        "proposal-commits",
    )
    labels = False

    def __init__(self, root, minted=None):
        super().__init__(root, minted)
        self.received: list[tuple[str, dict]] = []

    def _record(self, verb, payload, answer):
        self.received.append((verb, dict(payload)))
        return answer

    def proposal_list(self, api, repo, payload):
        return self._record("proposal-list", payload, {"proposals": [], "count": 0, "truncated": False})

    def proposal_create(self, api, repo, payload):
        return self._record("proposal-create", payload, {"proposal": {"number": 1, "labels": []}})

    def proposal_update(self, api, repo, payload):
        return self._record("proposal-update", payload, {"proposal": {"number": 1, "labels": []}})


class LabelledLocalForge(NoLabelsNoIssuesForge):
    """The same forge with labels, so the refusal is shown to follow the capability."""

    verbs = (*NoLabelsNoIssuesForge.verbs, "label-ensure")
    labels = True

    def label_ensure(self, api, repo, payload):
        return self._record("label-ensure", payload, {"label": {"name": payload.get("name")}})


class AskingForge(LocalForge):
    """A forge that names its login by a lookup of its own, not the transport's route."""

    identity_required = True

    def whoami(self, api):
        return str(api("GET", "user").get("uuid") or "")


class ApiOnly:
    """A transport whose current-user route must not be asked."""

    def __init__(self, answer: dict) -> None:
        self.answer = answer
        self.calls: list[tuple[str, str]] = []

    def api(self, method, path, **_kwargs):
        self.calls.append((method, path))
        return self.answer

    def whoami(self) -> str:
        raise AssertionError("the forge's own lookup answered; the route is not asked")


class SelfAware:
    """A transport that can say who the credential is. `LocalForge` declares none.

    The directory-backed forge the rest of these tests run against builds no
    transport at all, which is the "cannot say" arm of the author comparison.
    This is the other arm.
    """

    def __init__(self, login: str) -> None:
        self.login = login

    def whoami(self) -> str:
        return self.login

    def api(self, *_args, **_kwargs):
        raise AssertionError("the author check makes no API call of its own")


class LookupFailed:
    """A transport whose `whoami` call did not happen. Not the same as "".

    `<cli> auth status` exits non-zero on a timeout and when the
    token-validation call it makes of its own accord is throttled, and it
    prints no login line in either case -- so the difference between this and
    a credential that answered and named nobody is the exit code, and nothing
    else.
    """

    def whoami(self) -> str:
        raise WorkspaceError(
            "`gh auth status` exited 124 without saying who the credential is",
            status=502,
            code="FORGE_CALL_FAILED",
        )


class Nameless:
    """A transport that answered and named nobody. The documented "" case.

    Exit zero and no login line: a credential a forge accepts and cannot
    introspect. It is the arm `_viewer`'s docstring leads with, and it reaches
    the comparison from the other side of the `except` from `LookupFailed`.
    """

    def whoami(self) -> str:
        return ""

    def api(self, *_args, **_kwargs):
        raise AssertionError("the author check makes no API call of its own")


class Recorder:
    """A stand-in for the forge CLI, holding what it saw and what it answers."""

    def __init__(self, answers: list) -> None:
        self.answers = list(answers)
        self.calls: list[list[str]] = []
        self.stdin: list[str | None] = []

    def __call__(self, argv, stdin=None, *_args, **_kwargs):
        self.calls.append(list(argv))
        self.stdin.append(stdin)
        answer = self.answers.pop(0) if self.answers else None
        if isinstance(answer, subprocess.CompletedProcess):
            return answer
        text = answer if isinstance(answer, str) else json.dumps(answer)
        return subprocess.CompletedProcess(argv, 0, text, "")

    @property
    def path(self) -> str:
        """The API path of the last call, which is what most assertions want."""
        return self.calls[-1][4]

    @property
    def body(self) -> dict:
        """The JSON body of the last call, which never travels in argv."""
        return json.loads(self.stdin[-1] or "null")


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------


class ValidatorTest(unittest.TestCase):
    def test_branch_accepts_ordinary_names(self):
        for good in ("main", "fix/replicas", "release-1.2", "a"):
            self.assertEqual(validate_branch(good), good)
        self.assertEqual(validate_branch("  main  "), "main")

    def test_branch_refuses_what_git_would_read_as_something_else(self):
        for bad in (
            "--upload-pack=touch /tmp/x",
            "fix/..%2fetc",
            "a..b",
            "main@{1}",
            "main.lock",
            "",
            None,
            "/leading",
            "spa ced",
        ):
            with self.subTest(bad=bad), self.assertRaises(WorkspaceError):
                validate_branch(bad)

    def test_revision_wants_a_full_object_id(self):
        full = "0" * 40
        self.assertEqual(validate_revision(full), full)
        for bad in ("0" * 39, "0" * 41, "HEAD", "0" * 40 + "^", "", None):
            with self.subTest(bad=bad), self.assertRaises(WorkspaceError):
                validate_revision(bad)

    def test_number_refuses_a_bool(self):
        # `True` is an int in Python, and `issues/True` is a 404 the caller
        # cannot read as a validation error.
        self.assertEqual(validate_number(7), 7)
        for bad in (True, 0, -1, "3", None, 1.0):
            with self.subTest(bad=bad), self.assertRaises(WorkspaceError):
                validate_number(bad)

    def test_limit_defaults_and_caps(self):
        self.assertEqual(validate_limit(None), providers.DEFAULT_PAGE_SIZE)
        self.assertEqual(validate_limit(5), 5)
        self.assertEqual(validate_limit(10_000), providers.MAX_PAGE_SIZE)
        with self.assertRaises(WorkspaceError):
            validate_limit(0)

    def test_state_and_labels(self):
        self.assertEqual(validate_state(None), "open")
        self.assertEqual(validate_state("  CLOSED "), "closed")
        with self.assertRaises(WorkspaceError):
            validate_state("merged")
        self.assertEqual(validate_labels([" bug ", "p1"]), ["bug", "p1"])
        self.assertEqual(validate_labels(None), [])
        for bad in ("bug", [""], [3]):
            with self.subTest(bad=bad), self.assertRaises(WorkspaceError):
                validate_labels(bad)


class PinnedBaseTest(unittest.TestCase):
    """The branch a proposal onto a repository must target, or None."""

    PINS = {("github.com", "acme/infra"): "gitops-base"}

    def test_the_pinned_repository_answers_its_base(self):
        # The request is the forge's reading of it; case is not identity.
        for host, repo in (
            ("github.com", "acme/infra"),
            ("github.com", "Acme/Infra"),
            ("GitHub.com", "ACME/infra"),
        ):
            with self.subTest(host=host, repo=repo):
                self.assertEqual("gitops-base", pinned_base(self.PINS, host, repo))

    def test_the_same_path_on_another_host_is_not_pinned(self):
        # A second forge's `acme/infra` is another repository.
        pins = {("gitlab.example", "acme/infra"): "release"}
        self.assertEqual("release", pinned_base(pins, "gitlab.example", "acme/infra"))
        self.assertIsNone(pinned_base(pins, "github.com", "acme/infra"))
        self.assertIsNone(pinned_base(self.PINS, "gitlab.example", "acme/infra"))

    def test_each_repository_answers_its_own_base(self):
        pins = {**self.PINS, ("github.com", "acme/apps"): "Release/Q3"}
        self.assertEqual("gitops-base", pinned_base(pins, "github.com", "acme/infra"))
        self.assertEqual("Release/Q3", pinned_base(pins, "github.com", "acme/apps"))

    def test_the_stored_branch_comes_back_as_it_is(self):
        # Canonicalised once, at boot; read again here, `heads/x` and
        # `refs/heads/x` would name a branch other than the one protected.
        for configured in ("Release/Q3", "heads/release", "refs/heads/release"):
            with self.subTest(configured=configured):
                pins = {("github.com", "acme/infra"): configured}
                self.assertEqual(
                    configured, pinned_base(pins, "github.com", "acme/infra")
                )

    def test_only_the_fully_qualified_prefix_is_stripped(self):
        # `heads/x` is a branch of its own that anyone may push, and a forge
        # takes a base as the name it was given, so it is not read as `x`.
        self.assertEqual("release", short_branch("refs/heads/release"))
        self.assertEqual("heads/release", short_branch("heads/release"))
        self.assertEqual("heads/release", short_branch("refs/heads/heads/release"))

    def test_anything_else_answers_none(self):
        for pins, repo in (
            (self.PINS, "acme/other"),
            ({}, "acme/infra"),
            (None, "acme/infra"),
            ({("github.com", "acme/infra"): ""}, "acme/infra"),
            # A request is compared as the forge reads it, never re-parsed.
            (self.PINS, "github.com/acme/infra"),
            (self.PINS, "https://github.com/acme/infra"),
            (self.PINS, None),
        ):
            with self.subTest(pins=pins, repo=repo):
                self.assertIsNone(pinned_base(pins, "github.com", repo))


# ---------------------------------------------------------------------------
# the allowlist
# ---------------------------------------------------------------------------


class HostResolutionTest(unittest.TestCase):
    """The allowlist is the security boundary, so these cases are load-bearing.

    A caller-supplied URL decides which forge a credential is presented to.
    Everything downstream composes its own clone URL from validated segments,
    but only because this step refused the ones it should.
    """

    def setUp(self):
        self.registry = Registry({})

    def resolve_forge(self, url):
        return self.registry.resolve(url)

    def test_scheme_comes_off_before_the_host_is_read(self):
        # `repo_ref` owns the parse; what this suite pins is that the registry
        # reads the host from it rather than searching the string.
        self.assertEqual(repo_ref.parse("https://github.com/acme/infra").host, "github.com")
        self.assertEqual(repo_ref.parse("git@github.com:acme/infra.git").host, "github.com")
        self.assertEqual(repo_ref.parse("ssh://gitlab.com/acme/infra").host, "gitlab.com")
        self.assertEqual(repo_ref.parse("acme/infra").host, "")

    def test_userinfo_cannot_hide_the_host(self):
        # `oauth2:x@evil.example/acme/infra` split at the first `:` reads
        # `oauth2`, which is not a host and would fall through to the
        # bare-name default.
        self.assertEqual(
            repo_ref.parse("https://oauth2:token@evil.example/acme/infra").host,
            "evil.example",
        )
        with self.assertRaises(ForgeUnsupported):
            self.resolve_forge("https://oauth2:token@evil.example/acme/infra")

    def test_a_bare_name_means_github(self):
        forge, repo = self.resolve_forge("acme/infra")
        self.assertEqual(forge.name, "github")
        self.assertEqual(repo, "acme/infra")

    def test_an_unknown_host_is_refused_rather_than_defaulted(self):
        with self.assertRaises(ForgeUnsupported) as caught:
            self.resolve_forge("https://git.internal.example/acme/infra")
        self.assertEqual(caught.exception.status, 501)
        self.assertIn("github.com", str(caught.exception))

    def test_a_recognised_but_unserved_host_names_the_gap(self):
        forge, repo = self.resolve_forge("https://gitlab.com/acme/infra")
        self.assertEqual(forge.name, "gitlab")
        self.assertEqual(repo, "acme/infra")
        with self.assertRaises(ForgeUnsupported) as caught:
            forge.clone_url(repo)
        self.assertIn("no credential is configured", str(caught.exception))

    def test_urls_in_every_form_reach_the_same_repository(self):
        forge = self.registry.default
        for url in (
            "acme/infra",
            "https://github.com/acme/infra",
            "https://github.com/acme/infra.git",
            "https://www.github.com/acme/infra",
            "git@github.com:acme/infra.git",
        ):
            with self.subTest(url=url):
                self.assertEqual(forge.parse(url), "acme/infra")

    def test_a_deeper_path_is_refused(self):
        forge = self.registry.default
        for bad in ("acme", "acme/infra/tree/main", "acme/../etc", ""):
            with self.subTest(bad=bad), self.assertRaises(WorkspaceError):
                forge.parse(bad)

    def test_the_clone_url_is_composed_here_not_taken_from_the_caller(self):
        forge, repo = self.resolve_forge(
            "https://oauth2:token@github.com/acme/infra.git"
        )
        self.assertEqual(forge.clone_url(repo), "https://github.com/acme/infra.git")

    def test_only_a_cli_backed_forge_grants_a_cli(self):
        # What the credentialed process may run is derived from the forges this
        # install actually built, not from the union of every forge that could
        # exist. A stub grants nothing.
        self.assertEqual(self.registry.executables, ("gh",))
        for stub in self.registry.stubs:
            self.assertEqual(stub.cli, "")


# ---------------------------------------------------------------------------
# clone and publish, against a real git
# ---------------------------------------------------------------------------


class ClosingForge(LocalForge):
    """A forge whose `proposal-close` records each call and answers the closed proposal."""

    verbs = ("proposal-close",)

    def __init__(self, root):
        super().__init__(root, [])
        self.closed = []

    def proposal_close(self, api, repo, payload):
        self.closed.append((repo, payload.get("number")))
        return {"proposal": {"number": payload.get("number"), "state": "closed"}}


class ProposalCloseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.broker = VcsBroker(Path(self.tmp.name) / "scratch", git_runner=git_runner)
        self.forge = ClosingForge(Path(self.tmp.name) / "forges")
        self.broker.registry.hosts["local.test"] = self.forge

    def test_proposal_close_is_a_plain_forge_verb(self):
        """Who closed a proposal is read from the forge by the readings sweep;
        the route keeps no mark of its own closes and no outcome counts."""
        answer = self.broker.proposal_close({"repository": "local.test/acme/infra", "number": 7})
        self.assertEqual([("acme/infra", 7)], self.forge.closed)
        self.assertEqual({"number": 7, "state": "closed"}, answer["proposal"])
        self.assertEqual(("local", "acme/infra"), (answer["forge"], answer["repo"]))
        for name in ("merge_observer", "close_observer", "started_at", "_closed_seen", "_merged_seen", "_merged_viewer"):
            self.assertFalse(hasattr(self.broker, name), name)
        with self.assertRaises(TypeError):
            VcsBroker(Path(self.tmp.name) / "other", git_runner=git_runner, merge_observer=print)

    def test_a_refused_close_raises_the_forges_refusal(self):
        def refuse(api, repo, payload):
            raise WorkspaceError("no such proposal", status=404)

        self.forge.proposal_close = refuse
        with self.assertRaises(WorkspaceError) as raised:
            self.broker.proposal_close({"repository": "local.test/acme/infra", "number": 8})
        self.assertEqual(404, raised.exception.status)


class RepositoryVerbTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.forges = base / "forges"
        self.origin = self.forges / "acme/infra"
        self.origin.mkdir(parents=True)
        git(self.origin, "init", "--quiet", "--bare", "--initial-branch=main")

        seed = base / "seed"
        seed.mkdir()
        git(seed, "init", "--quiet", "--initial-branch=main")
        (seed / "README.md").write_text("origin\n")
        (seed / "run.sh").write_text("#!/bin/sh\necho hi\n")
        os.chmod(seed / "run.sh", 0o755)
        git(seed, "add", "-A")
        git(seed, "commit", "--quiet", "-m", "first")
        git(seed, "remote", "add", "origin", str(self.origin))
        git(seed, "push", "--quiet", "origin", "main")
        git(self.origin, "symbolic-ref", "HEAD", "refs/heads/main")
        self.seed = seed
        self.origin_head = git(seed, "rev-parse", "HEAD").stdout.strip()

        self.refreshed: list[str] = []
        self.forge = LocalForge(self.forges, self.refreshed)

        self.scratch = base / "scratch"
        self.broker = VcsBroker(self.scratch, git_runner=git_runner)
        # Registering an extra forge is a dict entry, which is the claim the
        # rest of this class rests on: `clone` and `publish` reach a directory
        # by the same code path that reaches a hosted forge.
        self.broker.registry.hosts["local.test"] = self.forge

    # -- helpers ---------------------------------------------------------

    def clone_locally(self, dest: str = "work") -> tuple[Path, dict]:
        """Do what `vcs.py clone` does: fetch a bundle and unpack it."""
        answer = self.broker.clone({"repository": "local.test/acme/infra"})
        work = Path(self.tmp.name) / dest
        bundle = Path(self.tmp.name) / f"{dest}.bundle"
        bundle.write_bytes(base64.b64decode(answer["bundleBase64"]))
        git(
            self.tmp.name,
            "clone",
            "--quiet",
            "--branch",
            answer["branch"],
            str(bundle),
            str(work),
        )
        git(work, "remote", "remove", "origin")
        return work, answer

    def bundle_of(self, work: Path, branch: str, base: str) -> str:
        out = Path(self.tmp.name) / f"{branch.replace('/', '-')}.out.bundle"
        git(work, "bundle", "create", str(out), branch, f"^{base}")
        return base64.b64encode(out.read_bytes()).decode("ascii")

    def commit_in(self, work: Path, path: str, text: str, message: str) -> str:
        target = work / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        git(work, "add", "--", path)
        git(work, "commit", "--quiet", "-m", message)
        return git(work, "rev-parse", "HEAD").stdout.strip()

    def remote_tip(self, branch: str) -> str:
        return git(self.origin, "rev-parse", f"refs/heads/{branch}").stdout.strip()

    # -- clone -----------------------------------------------------------

    def test_clone_returns_a_bundle_that_restores_the_history(self):
        work, answer = self.clone_locally()
        self.assertEqual(answer["forge"], "local")
        self.assertEqual(answer["repo"], "acme/infra")
        self.assertEqual(answer["branch"], "main")
        self.assertEqual(answer["revision"], self.origin_head)
        self.assertEqual((work / "README.md").read_text(), "origin\n")
        self.assertEqual(
            git(work, "rev-parse", "HEAD").stdout.strip(), self.origin_head
        )

    def test_the_bundle_carries_head_so_the_clone_is_not_unborn(self):
        # A bundle written from a named branch alone has no HEAD ref, and a
        # clone from it lands with nothing checked out and a log that reports no
        # revisions. This is the assertion that pins the `HEAD` in the argv.
        work, _ = self.clone_locally()
        status = git(work, "status", "--porcelain=v2", "--branch")
        self.assertNotIn("branch.oid (initial)", status.stdout)
        self.assertEqual(git(work, "rev-list", "--count", "HEAD").stdout.strip(), "1")

    def test_clone_leaves_nothing_behind(self):
        self.broker.clone({"repository": "local.test/acme/infra"})
        self.assertEqual(sorted(p.name for p in self.scratch.iterdir()), [])

    def test_the_bundle_lives_inside_the_scratch_tree_so_its_removal_takes_it(self):
        # A broker killed between writing the bundle and unlinking it leaves
        # it behind. Inside the scratch tree, the start sweep and the
        # reclaimer remove it with the tree; a sibling under the root matches
        # neither's listing and would hold the state volume's quota for good.
        seen: dict[str, tuple[Path, Path]] = {}

        def recording_git(argv, cwd, check=True, config=()):
            if argv[1] == "bundle" and argv[2] in ("create", "list-heads"):
                seen[argv[2]] = (Path(argv[3]), cwd)
            return git_runner(argv, cwd, check, config)

        broker = VcsBroker(self.scratch / "bundles", git_runner=recording_git)
        broker.registry.hosts["local.test"] = self.forge
        answer = broker.clone({"repository": "local.test/acme/infra"})
        work = Path(self.tmp.name) / "bundled"
        bundle = Path(self.tmp.name) / "bundled.bundle"
        bundle.write_bytes(base64.b64decode(answer["bundleBase64"]))
        git(self.tmp.name, "clone", "--quiet", "--branch", answer["branch"], str(bundle), str(work))
        git(work, "checkout", "--quiet", "-b", "fix/inside")
        self.commit_in(work, "README.md", "inside\n", "change it")
        broker.publish(
            {
                "repository": "local.test/acme/infra",
                "branch": "fix/inside",
                "target": "main",
                "baseRevision": answer["revision"],
                "bundleBase64": self.bundle_of(work, "fix/inside", answer["revision"]),
            }
        )
        self.assertEqual({"create", "list-heads"}, set(seen))
        for verb, (path, cwd) in seen.items():
            self.assertEqual(cwd, path.parent, verb)
            self.assertEqual(broker.scratch_root, cwd.parent, verb)
            self.assertTrue(vcs_broker.SCRATCH_NAME_RE.match(cwd.name), cwd.name)
            self.assertEqual(f"{cwd.name}.bundle", path.name, verb)
        self.assertEqual([], sorted(broker.scratch_root.iterdir()))

    def test_clone_makes_the_credential_current_before_it_spends(self):
        self.broker.clone({"repository": "local.test/acme/infra"})
        self.assertEqual(self.refreshed, ["acme/infra"])

    def test_the_forge_s_git_config_reaches_the_git_the_broker_runs(self):
        # How a credential is *presented* to git differs by forge -- a helper
        # pin, an http header, an insteadOf -- and the seam that carries it is
        # `git_config`. Asserted with a harmless key, because the property under
        # test is that whatever the credential asked for arrives at all, on
        # every invocation and without the broker knowing what it means.
        seen: list[tuple] = []

        def recording_git(argv, cwd, check=True, config=()):
            seen.append(tuple(config))
            return git_runner(argv, cwd, check, config)

        self.forge.credential.config = (("credential.helper", "!true"),)
        broker = VcsBroker(self.scratch / "recorded", git_runner=recording_git)
        broker.registry.hosts["local.test"] = self.forge
        answer = broker.clone({"repository": "local.test/acme/infra"})

        self.assertEqual(answer["revision"], self.origin_head)
        self.assertTrue(seen)
        self.assertTrue(all(call == (("credential.helper", "!true"),) for call in seen))

    def test_clone_refuses_depth_because_a_bundle_cannot_carry_one(self):
        # `git bundle create` in a shallow repository succeeds and writes a
        # bundle whose boundary revisions name parents it does not hold; the
        # clone at the far end then fails with "remote did not send all
        # necessary objects". Refusing here is the answer the caller can act on.
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.clone({"repository": "local.test/acme/infra", "depth": 1})
        self.assertIn("shallow boundary", str(caught.exception))

    def test_a_named_branch_makes_the_clone_single_branch(self):
        git(self.seed, "checkout", "--quiet", "-b", "side")
        self.commit_in(self.seed, "side.txt", "s\n", "side work")
        git(self.seed, "push", "--quiet", "origin", "side")
        answer = self.broker.clone(
            {"repository": "local.test/acme/infra", "branch": "main"}
        )
        self.assertEqual(answer["branch"], "main")
        work = Path(self.tmp.name) / "narrow"
        bundle = Path(self.tmp.name) / "narrow.bundle"
        bundle.write_bytes(base64.b64decode(answer["bundleBase64"]))
        git(self.tmp.name, "clone", "--quiet", "--branch", "main", str(bundle), str(work))
        self.assertNotIn("side", git(work, "branch", "--all").stdout)

    def test_clone_refuses_a_history_over_the_ceiling(self):
        self.broker.max_bundle_bytes = 1
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.clone({"repository": "local.test/acme/infra"})
        self.assertEqual(caught.exception.status, 413)
        self.assertEqual(caught.exception.fields.get("code"), "BUNDLE_TOO_LARGE")
        # And still nothing left behind on the refusal path.
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_a_history_over_the_default_ceiling_gets_a_copy_once_the_setting_is_raised(self):
        """An admin raises the bundle ceiling with the documented variable (#7646).

        The broker reads `CREDENTIAL_PROXY_MAX_BUNDLE_BYTES` when it starts, so
        each half builds a broker under the environment it describes. The
        default is lowered to under this repository's bundle, in place of a
        repository over 64 MiB: that one costs every run of this file seconds
        and hundreds of MB of scratch, and which of the two numbers decides
        does not depend on their size.
        """
        setting = "CREDENTIAL_PROXY_MAX_BUNDLE_BYTES"
        repository = {"repository": "local.test/acme/infra"}
        size = self.broker.clone(repository)["size"]
        ceiling = size // 2

        def started_with(name: str, environ: dict[str, str]) -> VcsBroker:
            with mock.patch.dict(os.environ, environ):
                if not environ:
                    os.environ.pop(setting, None)
                broker = VcsBroker(self.scratch / name, git_runner=git_runner)
            broker.registry.hosts["local.test"] = self.forge
            return broker

        with mock.patch.object(vcs_broker, "DEFAULT_MAX_BUNDLE_BYTES", ceiling):
            at_the_default = started_with("default", {})
            raised = started_with("raised", {setting: str(2 * size)})

        with self.assertRaises(WorkspaceError) as caught:
            at_the_default.clone(repository)
        self.assertEqual(caught.exception.status, 413)
        self.assertEqual(caught.exception.fields.get("code"), "BUNDLE_TOO_LARGE")
        self.assertEqual(
            str(caught.exception),
            f"acme/infra's history on main is {size} bytes, over the {ceiling}-byte "
            "ceiling for a working copy. An admin can raise the ceiling: set "
            "CREDENTIAL_PROXY_MAX_BUNDLE_BYTES in spec.deployment.env of the "
            "PlatformAgent (the chart value platformAgent.deployment.env).",
        )

        answer = raised.clone(repository)
        work = Path(self.tmp.name) / "raised"
        bundle = Path(self.tmp.name) / "raised.bundle"
        bundle.write_bytes(base64.b64decode(answer["bundleBase64"]))
        git(self.tmp.name, "clone", "--quiet", "--branch", answer["branch"], str(bundle), str(work))
        self.assertEqual(git(work, "rev-parse", "HEAD").stdout.strip(), self.origin_head)
        self.assertTrue((work / "README.md").is_file())

    def test_clone_refuses_a_working_tree_over_the_ceiling(self):
        self.broker.max_clone_bytes = 1
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.clone({"repository": "local.test/acme/infra"})
        self.assertEqual(caught.exception.fields.get("code"), "CLONE_TOO_LARGE")

    def test_clone_of_an_unserved_forge_says_what_is_missing(self):
        with self.assertRaises(ForgeUnsupported):
            self.broker.clone({"repository": "https://gitlab.com/acme/infra"})

    # -- publish ---------------------------------------------------------

    def test_publish_puts_the_caller_s_revisions_on_the_remote(self):
        work, answer = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "fix/replicas")
        tip = self.commit_in(work, "README.md", "changed\n", "change it")
        result = self.broker.publish(
            {
                "repository": "local.test/acme/infra",
                "branch": "fix/replicas",
                "target": "main",
                "baseRevision": answer["revision"],
                "bundleBase64": self.bundle_of(
                    work, "fix/replicas", answer["revision"]
                ),
            }
        )
        self.assertEqual(result["revision"], tip)
        self.assertEqual(self.remote_tip("fix/replicas"), tip)

    def test_publish_reads_the_bundle_without_a_transport(self):
        # This one is here because the suite missed the bug. `git_runner` above
        # runs a bare git, and the executor in production does not: it pins
        # `GIT_ALLOW_PROTOCOL=https`, which refuses the `file` transport that a
        # `fetch <path>` of the incoming bundle needs. Publish therefore passed
        # every test here and answered 502 `transport 'file' not allowed` on a
        # real install, while every read verb passed there too -- reading
        # travels as `bundle create`, which fetches nothing.
        #
        # Reproducing the pin inside `git_runner` is not the fix: the origin
        # remotes in these tests *are* local paths, so the pin would refuse the
        # setup rather than the thing under test. What is asserted instead is
        # the property the pin cares about -- the bundle is read by a
        # subcommand that opens no transport, and no git in the publish path
        # takes the bundle's path as a remote.
        seen: list[tuple[str, ...]] = []

        def recording_git(argv, cwd, check=True, config=()):
            seen.append(tuple(argv))
            return git_runner(argv, cwd, check, config)

        broker = VcsBroker(self.scratch / "transport", git_runner=recording_git)
        broker.registry.hosts["local.test"] = self.forge
        work, answer = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "no-transport")
        self.commit_in(work, "README.md", "changed\n", "change it")
        broker.publish(
            {
                "repository": "local.test/acme/infra",
                "branch": "no-transport",
                "target": "main",
                "baseRevision": answer["revision"],
                "bundleBase64": self.bundle_of(
                    work, "no-transport", answer["revision"]
                ),
            }
        )

        unbundled = [argv for argv in seen if argv[1:3] == ("bundle", "unbundle")]
        self.assertEqual(len(unbundled), 1, seen)
        bundles = [argv[3] for argv in unbundled]
        for argv in seen:
            if argv[1] in {"fetch", "clone", "ls-remote", "push"}:
                self.assertFalse(
                    set(argv) & set(bundles),
                    f"{argv[1]} was handed the bundle path as a remote: {argv}",
                )

    def test_publish_preserves_the_executable_bit(self):
        # The mode is the property arm B could not carry, so it gets its own
        # assertion at the other end of the round trip.
        work, answer = self.clone_locally()
        self.assertTrue(os.access(work / "run.sh", os.X_OK))
        git(work, "checkout", "--quiet", "-b", "mode")
        (work / "next.sh").write_text("#!/bin/sh\necho next\n")
        os.chmod(work / "next.sh", 0o755)
        git(work, "add", "-A")
        git(work, "commit", "--quiet", "-m", "add a script")
        self.broker.publish(
            {
                "repository": "local.test/acme/infra",
                "branch": "mode",
                "target": "main",
                "baseRevision": answer["revision"],
                "bundleBase64": self.bundle_of(work, "mode", answer["revision"]),
            }
        )
        listing = git(self.origin, "ls-tree", "mode", "next.sh").stdout
        self.assertTrue(listing.startswith("100755"), listing)

    def test_publish_never_checks_the_incoming_objects_out(self):
        # A hook among the incoming objects is only dangerous if something
        # materialises it. The assertion is on the filesystem the broker used:
        # after the push, its scratch tree is gone and the hook never ran.
        work, answer = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "hooked")
        marker = Path(self.tmp.name) / "hook-ran"
        hooks = work / "shipped-hooks"
        hooks.mkdir()
        (hooks / "post-checkout").write_text(f"#!/bin/sh\ntouch {marker}\n")
        os.chmod(hooks / "post-checkout", 0o755)
        (work / ".gitattributes").write_text("* filter=evil\n")
        git(work, "add", "-A")
        git(work, "commit", "--quiet", "-m", "carry a hook and a filter")
        self.broker.publish(
            {
                "repository": "local.test/acme/infra",
                "branch": "hooked",
                "target": "main",
                "baseRevision": answer["revision"],
                "bundleBase64": self.bundle_of(work, "hooked", answer["revision"]),
            }
        )
        self.assertFalse(marker.exists())
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_publish_refuses_a_bundle_that_does_not_descend_from_the_base(self):
        # An unrelated history: the objects are fine, the claim is not.
        work, answer = self.clone_locally()
        other = Path(self.tmp.name) / "other"
        other.mkdir()
        git(other, "init", "--quiet", "--initial-branch=orphan")
        (other / "x").write_text("x\n")
        git(other, "add", "-A")
        git(other, "commit", "--quiet", "-m", "unrelated")
        out = Path(self.tmp.name) / "orphan.bundle"
        git(other, "bundle", "create", str(out), "orphan")
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.publish(
                {
                    "repository": "local.test/acme/infra",
                    "branch": "orphan",
                    "target": "main",
                    "baseRevision": answer["revision"],
                    "bundleBase64": base64.b64encode(out.read_bytes()).decode(),
                }
            )
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.fields.get("code"), "NOT_FAST_FORWARD")

    def test_publish_survives_the_target_advancing(self):
        # The case this suite used to assert a refusal for, and the reason it
        # is now asserted the other way: requiring the bundle to contain
        # everything on the target means a topic branch must be rebased onto
        # the tip of the shared branch before every publish, so any push by
        # anyone in between refuses a change that would have merged cleanly.
        # On a shared branch that is most of them, and the refusal it handed
        # back said to clone again -- the one operation that discards the work.
        work, answer = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "late")
        tip = self.commit_in(work, "mine.txt", "mine\n", "mine")
        bundle = self.bundle_of(work, "late", answer["revision"])
        # Somebody else pushes to main between the clone and the publish.
        self.commit_in(self.seed, "theirs.txt", "theirs\n", "theirs")
        git(self.seed, "push", "--quiet", "origin", "main")
        result = self.broker.publish(
            {
                "repository": "local.test/acme/infra",
                "branch": "late",
                "target": "main",
                "baseRevision": answer["revision"],
                "bundleBase64": bundle,
            }
        )
        self.assertEqual(result["revision"], tip)
        self.assertEqual(self.remote_tip("late"), tip)

    def test_publish_refuses_when_the_target_was_rewritten(self):
        # What BASE_MOVED is for after the change above: the revision this copy
        # was cloned at is not on the target any more, so the target was
        # replaced rather than advanced and there is nothing to build on.
        # "Clone again and reapply" is the right advice here and only here.
        work, answer = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "late")
        self.commit_in(work, "mine.txt", "mine\n", "mine")
        bundle = self.bundle_of(work, "late", answer["revision"])
        git(self.seed, "checkout", "--quiet", "--orphan", "rewritten")
        self.commit_in(self.seed, "fresh.txt", "fresh\n", "a new root")
        git(self.seed, "push", "--quiet", "--force", "origin", "rewritten:main")
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.publish(
                {
                    "repository": "local.test/acme/infra",
                    "branch": "late",
                    "target": "main",
                    "baseRevision": answer["revision"],
                    "bundleBase64": bundle,
                }
            )
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.fields.get("code"), "BASE_MOVED")

    def test_publish_refuses_to_clobber_a_diverged_branch(self):
        work, answer = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "shared")
        self.commit_in(work, "README.md", "mine\n", "mine")
        bundle = self.bundle_of(work, "shared", answer["revision"])
        # The same branch name, built independently, already on the remote.
        git(self.seed, "checkout", "--quiet", "-b", "shared")
        self.commit_in(self.seed, "other.txt", "theirs\n", "theirs")
        git(self.seed, "push", "--quiet", "origin", "shared")
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.publish(
                {
                    "repository": "local.test/acme/infra",
                    "branch": "shared",
                    "target": "main",
                    "baseRevision": answer["revision"],
                    "bundleBase64": bundle,
                }
            )
        self.assertEqual(caught.exception.fields.get("code"), "BRANCH_DIVERGED")

    def test_publish_accepts_a_fast_forward_of_an_existing_branch(self):
        work, answer = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "rolling")
        first = self.commit_in(work, "a.txt", "a\n", "a")
        self.broker.publish(
            {
                "repository": "local.test/acme/infra",
                "branch": "rolling",
                "target": "main",
                "baseRevision": answer["revision"],
                "bundleBase64": self.bundle_of(work, "rolling", answer["revision"]),
            }
        )
        second = self.commit_in(work, "b.txt", "b\n", "b")
        self.broker.publish(
            {
                "repository": "local.test/acme/infra",
                "branch": "rolling",
                "target": "main",
                "baseRevision": first,
                "bundleBase64": self.bundle_of(work, "rolling", first),
            }
        )
        self.assertEqual(self.remote_tip("rolling"), second)

    def test_publish_to_an_existing_branch_passes_on_the_refusal_of_a_repository_with_another_name(self):
        """Before the push, the broker lists the open proposals of the branch through the
        forge. One refusal of that list is passed on, `RepositoryNameDiffers`, and the push
        does not run. Each other failure of the list is logged, and the push runs."""

        class FailingList(ProposingLocalForge):
            labels = True

            def __init__(self, root, failure):
                super().__init__(root)
                self.failure = failure

            def proposal_list(self, api, repo, payload):
                self.listed.append(dict(payload))
                raise self.failure

        work, answer = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "rolling")
        first = self.commit_in(work, "a.txt", "a\n", "a")
        publish = {"repository": "local.test/acme/infra", "branch": "rolling", "target": "main"}
        self.broker.publish({**publish, "baseRevision": answer["revision"], "bundleBase64": self.bundle_of(work, "rolling", answer["revision"])})
        second = self.commit_in(work, "b.txt", "b\n", "b")
        again = {**publish, "baseRevision": first, "bundleBase64": self.bundle_of(work, "rolling", first)}

        refusing = FailingList(self.forges, providers.RepositoryNameDiffers())
        self.broker.registry.hosts["local.test"] = refusing
        with self.assertRaises(providers.RepositoryNameDiffers) as refused:
            self.broker.publish(again)
        self.assertEqual((502, "FORGE_REDIRECTED"), (refused.exception.status, refused.exception.fields.get("code")))
        self.assertEqual([{"source": "rolling", "state": "open"}], refusing.listed)
        self.assertEqual(self.remote_tip("rolling"), first)

        failing = FailingList(self.forges, WorkspaceError("the forge call failed", status=500, code="FORGE_UNAVAILABLE"))
        self.broker.registry.hosts["local.test"] = failing
        with self.assertLogs(vcs_broker.LOGGER, level="WARNING"):
            self.broker.publish(again)
        self.assertEqual([{"source": "rolling", "state": "open"}], failing.listed)
        self.assertEqual(self.remote_tip("rolling"), second)

    def test_publish_refuses_a_bundle_carrying_more_than_the_named_branch(self):
        work, answer = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "declared")
        self.commit_in(work, "a.txt", "a\n", "a")
        git(work, "branch", "smuggled")
        out = Path(self.tmp.name) / "two.bundle"
        git(work, "bundle", "create", str(out), "declared", "smuggled", f"^{answer['revision']}")
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.publish(
                {
                    "repository": "local.test/acme/infra",
                    "branch": "declared",
                    "target": "main",
                    "baseRevision": answer["revision"],
                    "bundleBase64": base64.b64encode(out.read_bytes()).decode(),
                }
            )
        self.assertIn("exactly refs/heads/declared", str(caught.exception))
        self.assertNotIn("smuggled", git(self.origin, "branch", "--list").stdout)

    def test_publish_refuses_input_that_is_not_a_bundle(self):
        for payload, fragment in (
            ({"bundleBase64": "not base64!!"}, "valid base64"),
            ({"bundleBase64": ""}, "base64 bundle"),
            ({}, "base64 bundle"),
        ):
            with self.subTest(payload=payload), self.assertRaises(WorkspaceError) as c:
                self.broker.publish(
                    {
                        "repository": "local.test/acme/infra",
                        "branch": "x",
                        "target": "main",
                        "baseRevision": "0" * 40,
                        **payload,
                    }
                )
            self.assertIn(fragment, str(c.exception))

    def test_publish_refuses_an_oversized_bundle_before_it_unpacks_anything(self):
        self.broker.max_bundle_bytes = 4
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.publish(
                {
                    "repository": "local.test/acme/infra",
                    "branch": "x",
                    "target": "main",
                    "baseRevision": "0" * 40,
                    "bundleBase64": base64.b64encode(b"much too long").decode(),
                }
            )
        self.assertEqual(caught.exception.fields.get("code"), "BUNDLE_TOO_LARGE")
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_publish_refuses_to_write_to_the_branch_it_was_cloned_from(self):
        """The three ancestry checks cannot catch this one.

        `clone` leaves the working copy on the shared branch, so committing
        without cutting a branch first produces a perfectly valid fast-forward
        of it — which every check below passes and which puts the agent's
        revisions on trunk.
        """
        work, answer = self.clone_locally()
        self.commit_in(work, "README.md", "straight to main\n", "no branch")
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.publish(
                {
                    "repository": "local.test/acme/infra",
                    "branch": "main",
                    "target": "main",
                    "baseRevision": answer["revision"],
                    "bundleBase64": self.bundle_of(work, "main", answer["revision"]),
                }
            )
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.fields.get("code"), "TARGET_IS_BRANCH")
        self.assertEqual(self.remote_tip("main"), answer["revision"])
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_publish_refuses_the_default_branch_whatever_target_says(self):
        """Review finding: the branch/target comparison was bypassable.

        `branch` and `target` are both the caller's fields. Naming any other
        existing branch as `target` skipped the comparison, set `existing_head`
        so the base check was skipped too, and left two ancestry checks that a
        fast-forward of the shared branch satisfies. The broker now asks the
        remote which branch is its default and refuses that one outright.
        """
        git(self.seed, "checkout", "--quiet", "-b", "release")
        git(self.seed, "push", "--quiet", "origin", "release")
        git(self.seed, "checkout", "--quiet", "main")
        work, answer = self.clone_locally()
        self.commit_in(work, "README.md", "straight to main\n", "no branch")
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.publish(
                {
                    "repository": "local.test/acme/infra",
                    "branch": "main",
                    "target": "release",
                    "baseRevision": answer["revision"],
                    "bundleBase64": self.bundle_of(work, "main", answer["revision"]),
                }
            )
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.fields.get("code"), "PROTECTED_BRANCH")
        self.assertEqual(self.remote_tip("main"), answer["revision"])
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_publish_refuses_the_configured_base_branch(self):
        # Run branches (run/**) are protected from direct publication unconditionally (#1498),
        # as are configured base branches (CREDENTIAL_PROXY_BASE_BRANCH or GITOPS_BASE_BRANCH).
        git(self.seed, "checkout", "--quiet", "-b", "run/test-cluster/fix-task")
        git(self.seed, "push", "--quiet", "origin", "run/test-cluster/fix-task")
        git(self.seed, "checkout", "--quiet", "main")
        work, answer = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "run/test-cluster/fix-task")
        self.commit_in(work, "README.md", "direct to run branch\n", "bypass")
        # Refused unconditionally without any env override
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.publish(
                {
                    "repository": "local.test/acme/infra",
                    "branch": "run/test-cluster/fix-task",
                    "target": "main",
                    "baseRevision": answer["revision"],
                    "bundleBase64": self.bundle_of(work, "run/test-cluster/fix-task", answer["revision"]),
                }
            )
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.fields.get("code"), "PROTECTED_BRANCH")

        broker_with_env = vcs_broker.VcsBroker(
            self.scratch, git_runner=self.broker._git_runner, base_branch="custom-broker-base"
        )
        broker_with_env.registry.hosts["local.test"] = self.forge
        self.assertEqual(broker_with_env.base_branch, "custom-broker-base")
        git(work, "checkout", "--quiet", "-b", "custom-broker-base")
        self.commit_in(work, "README.md", "direct to custom base\n", "bypass-custom")
        with self.assertRaises(WorkspaceError) as caught:
            broker_with_env.publish(
                {
                    "repository": "local.test/acme/infra",
                    "branch": "custom-broker-base",
                    "target": "main",
                    "baseRevision": answer["revision"],
                    "bundleBase64": self.bundle_of(work, "custom-broker-base", answer["revision"]),
                }
            )
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.fields.get("code"), "PROTECTED_BRANCH")

        # Refusal via environment variable override (including refs/heads/ prefix normalization)
        git(work, "checkout", "--quiet", "-b", "env-broker-base")
        self.commit_in(work, "README.md", "direct to env base\n", "bypass-env")
        with mock.patch.dict(os.environ, {"CREDENTIAL_PROXY_BASE_BRANCH": "refs/heads/env-broker-base"}):
            self.assertEqual(self.broker.base_branch, "")
            with self.assertRaises(WorkspaceError) as caught:
                self.broker.publish(
                    {
                        "repository": "local.test/acme/infra",
                        "branch": "env-broker-base",
                        "target": "main",
                        "baseRevision": answer["revision"],
                        "bundleBase64": self.bundle_of(work, "env-broker-base", answer["revision"]),
                    }
                )
            self.assertEqual(caught.exception.status, 409)
            self.assertEqual(caught.exception.fields.get("code"), "PROTECTED_BRANCH")

    def test_publish_refuses_hardcoded_protected_branches_and_ref_prefixes(self):
        # VcsBroker.publish refuses main, master, production and refs/heads/ prefixes (#1498, Thread 12)
        work, answer = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "feature")
        self.commit_in(work, "README.md", "direct to protected\n", "bypass")
        bundle_b64 = self.bundle_of(work, "feature", answer["revision"])
        for branch_name in ("master", "production", "refs/heads/main", "refs/heads/master"):
            with self.subTest(branch=branch_name):
                with self.assertRaises(WorkspaceError) as caught:
                    self.broker.publish(
                        {
                            "repository": "local.test/acme/infra",
                            "branch": branch_name,
                            "target": "main",
                            "baseRevision": answer["revision"],
                            "bundleBase64": bundle_b64,
                        }
                    )
                self.assertEqual(caught.exception.status, 409)
                self.assertEqual(caught.exception.fields.get("code"), "PROTECTED_BRANCH")

    def test_publish_refuses_the_branch_the_client_says_it_cloned(self):
        # A non-default branch cloned and published under another target is
        # what the default-branch check cannot see; the client names the
        # cloned branch and the broker refuses it.
        git(self.seed, "checkout", "--quiet", "-b", "release")
        git(self.seed, "push", "--quiet", "origin", "release")
        git(self.seed, "checkout", "--quiet", "main")
        work, answer = self.clone_locally()
        # Stand on the non-default branch the remote has, as a copy cloned
        # from it would; the copy has no remote of its own, by design.
        git(work, "checkout", "--quiet", "-b", "release")
        self.commit_in(work, "README.md", "onto release\n", "no branch")
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.publish(
                {
                    "repository": "local.test/acme/infra",
                    "branch": "release",
                    "target": "main",
                    "clonedFrom": "release",
                    "baseRevision": answer["revision"],
                    "bundleBase64": self.bundle_of(work, "release", answer["revision"]),
                }
            )
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.fields.get("code"), "CLONED_BRANCH")

    def test_publish_still_reaches_a_non_default_branch_of_the_callers_own(self):
        # The guard is about the default branch only; a topic branch that
        # already exists on the remote is the second-publish case and must
        # keep working.
        work, answer = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "topic")
        first = self.commit_in(work, "a.txt", "a\n", "a")
        self.broker.publish(
            {
                "repository": "local.test/acme/infra",
                "branch": "topic",
                "target": "main",
                "baseRevision": answer["revision"],
                "bundleBase64": self.bundle_of(work, "topic", answer["revision"]),
            }
        )
        self.assertEqual(self.remote_tip("topic"), first)

    def test_advance_is_how_a_proposal_branch_gets_a_second_publish(self):
        # The refusal above is about a copy that wandered onto the branch it
        # came down on. A copy taken *of* a proposal branch in order to add to
        # it is the other situation, and it is the whole of how an open
        # proposal gets revised: there is nowhere else its revisions live.
        git(self.seed, "checkout", "--quiet", "-b", "topic")
        git(self.seed, "push", "--quiet", "origin", "topic")
        git(self.seed, "checkout", "--quiet", "main")
        work, answer = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "topic")
        second = self.commit_in(work, "b.txt", "b\n", "another round")
        self.broker.publish(
            {
                "repository": "local.test/acme/infra",
                "branch": "topic",
                "target": "main",
                "clonedFrom": "topic",
                "advance": True,
                "baseRevision": answer["revision"],
                "bundleBase64": self.bundle_of(work, "topic", answer["revision"]),
            }
        )
        self.assertEqual(self.remote_tip("topic"), second)

    def test_publish_reads_the_remote_branch_from_the_ref_with_its_exact_name(self):
        # `ls-remote` matches on the tail; only the exact ref is the branch.
        branch = "topic/replicas"
        git(self.seed, "checkout", "--quiet", "-B", "scratch", "main")
        self.commit_in(self.seed, "other.txt", "x\n", "another ref")
        git(self.seed, "push", "--quiet", "origin", f"scratch:refs/heads/foo/refs/heads/{branch}")
        git(self.seed, "checkout", "--quiet", "main")
        work, answer = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", branch)
        request = {"repository": "local.test/acme/infra", "branch": branch, "target": "main"}
        # The remote does not hold the branch: a first publish.
        first = self.commit_in(work, "a.txt", "a\n", "a change")
        self.broker.publish(
            {**request, "baseRevision": answer["revision"], "bundleBase64": self.bundle_of(work, branch, answer["revision"])}
        )
        self.assertEqual(self.remote_tip(branch), first)
        # The remote holds the branch: the next publish builds on its head.
        second = self.commit_in(work, "b.txt", "b\n", "another round")
        self.broker.publish({**request, "baseRevision": first, "bundleBase64": self.bundle_of(work, branch, first)})
        self.assertEqual(self.remote_tip(branch), second)

    def test_publish_refuses_a_branch_read_whose_answer_is_not_complete(self):
        # `publish` refuses a branch read with the status 0 whose answer the
        # runner cut short, in front of the label step and of the push.
        branch, unlisted = "topic/replicas", "topic/notes"
        git(self.seed, "checkout", "--quiet", "-B", "scratch", "main")
        self.commit_in(self.seed, "other.txt", "x\n", "another ref")
        for other in ("foo", "zoo"):
            git(self.seed, "push", "--quiet", "origin", f"scratch:refs/heads/{other}/refs/heads/{branch}")
        git(self.seed, "checkout", "--quiet", "main")
        # The count of lines that the runner keeps of the answer, or None for the whole answer.
        kept = {"lines": None}
        reads = (f"refs/heads/{branch}", f"refs/heads/{unlisted}")

        def runner(argv, cwd, check=True, config=(), **more):
            done = git_runner(argv, cwd, check=check, config=config, **more)
            if kept["lines"] is not None and "ls-remote" in argv and argv[-1] in reads:
                lines = done.stdout.split("\n")[: kept["lines"]]
                done.stdout, done.truncated = "\n".join(lines) + "\n", True
            return done

        broker = VcsBroker(self.scratch, git_runner=runner)
        broker.registry.hosts["local.test"] = self.forge

        def refused(payload):
            with mock.patch.object(broker, "_drop_practice_label", return_value=[]) as taken_off:
                with self.assertRaises(WorkspaceError) as raised:
                    broker.publish(payload)
            self.assertEqual(502, raised.exception.status)
            self.assertEqual("FORGE_CALL_FAILED", raised.exception.fields.get("code"))
            self.assertEqual(
                f"could not read {branch} from the remote: the list of refs is not complete",
                str(raised.exception),
            )
            self.assertEqual([], taken_off.call_args_list)

        def published(payload):
            # The branches that the label step of one publish was called for.
            with mock.patch.object(broker, "_drop_practice_label", return_value=[]) as taken_off:
                broker.publish(payload)
            return [call.args[1] for call in taken_off.call_args_list]

        work, answer = self.clone_locally()
        request = {"repository": "local.test/acme/infra", "target": "main", "baseRevision": answer["revision"]}
        # A branch read with the status 2: a first publish.
        git(work, "checkout", "--quiet", "-b", unlisted)
        note = self.commit_in(work, "n.txt", "n\n", "a note")
        kept["lines"] = 1
        opening = {**request, "branch": unlisted, "bundleBase64": self.bundle_of(work, unlisted, answer["revision"])}
        self.assertEqual([], published(opening))
        self.assertEqual(self.remote_tip(unlisted), note)
        # The remote does not hold the branch: a first publish.
        git(work, "checkout", "--quiet", "-b", branch, answer["revision"])
        first = self.commit_in(work, "a.txt", "a\n", "a change")
        opening = {**request, "branch": branch, "bundleBase64": self.bundle_of(work, branch, answer["revision"])}
        refused(opening)
        self.assertEqual("", git(self.origin, "for-each-ref", f"refs/heads/{branch}").stdout)
        kept["lines"] = None
        self.assertEqual([], published(opening))
        self.assertEqual(self.remote_tip(branch), first)
        # The remote holds the branch: one kept line, and two.
        second = self.commit_in(work, "b.txt", "b\n", "another round")
        later = {**request, "branch": branch, "baseRevision": first, "bundleBase64": self.bundle_of(work, branch, first)}
        for lines in (1, 2):
            with self.subTest(lines=lines):
                kept["lines"] = lines
                refused(later)
                self.assertEqual(self.remote_tip(branch), first)
        # The whole answer: the same request is published, and the label step runs.
        kept["lines"] = None
        self.assertEqual([branch], published(later))
        self.assertEqual(self.remote_tip(branch), second)

    def test_advance_is_refused_on_a_branch_carrying_no_open_proposal(self):
        """The waiver is for a proposal branch, and the forge is asked whether it is one.

        Without this, `advance` is a field that turns the refusal off: a worker
        that clones `release-1.2`, commits, and publishes `--target main
        --advance` fast-forwards a long-lived shared branch -- the live incident
        the refusal was added for -- and the client's own refusal text names the
        flag to any worker that meets one. What the check buys is exactly that
        much: the same caller could open the proposal first with
        `proposal-create`, so this is a bar (a visible pull request under the
        install's name) rather than a proof, and the default- and
        protected-branch refusals above it are the ones that do not depend on
        the request.
        """
        forge = ProposingLocalForge(self.forges, self.refreshed, open_sources=())
        self.broker.registry.hosts["local.test"] = forge
        git(self.seed, "checkout", "--quiet", "-b", "release-1.2")
        git(self.seed, "push", "--quiet", "origin", "release-1.2")
        git(self.seed, "checkout", "--quiet", "main")
        work, answer = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "release-1.2")
        self.commit_in(work, "b.txt", "b\n", "straight onto the release branch")
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.publish(
                {
                    "repository": "local.test/acme/infra",
                    "branch": "release-1.2",
                    "target": "main",
                    "clonedFrom": "release-1.2",
                    "advance": True,
                    "baseRevision": answer["revision"],
                    "bundleBase64": self.bundle_of(work, "release-1.2", answer["revision"]),
                }
            )
        self.assertEqual(caught.exception.fields.get("code"), "CLONED_BRANCH")
        self.assertEqual(forge.listed[0]["source"], "release-1.2")
        self.assertEqual(self.remote_tip("release-1.2"), self.origin_head)

    def test_advance_is_honoured_when_the_forge_finds_the_proposal(self):
        forge = ProposingLocalForge(
            self.forges, self.refreshed, open_sources={"topic"}
        )
        self.broker.registry.hosts["local.test"] = forge
        git(self.seed, "checkout", "--quiet", "-b", "topic")
        git(self.seed, "push", "--quiet", "origin", "topic")
        git(self.seed, "checkout", "--quiet", "main")
        work, answer = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "topic")
        second = self.commit_in(work, "b.txt", "b\n", "another round")
        self.broker.publish(
            {
                "repository": "local.test/acme/infra",
                "branch": "topic",
                "target": "main",
                "clonedFrom": "topic",
                "advance": True,
                "baseRevision": answer["revision"],
                "bundleBase64": self.bundle_of(work, "topic", answer["revision"]),
            }
        )
        self.assertEqual(self.remote_tip("topic"), second)

    def _advance_onto(self, forge, branch="release-1.2"):
        """Clone, commit on `branch`, and publish it with `advance` set."""
        self.broker.registry.hosts["local.test"] = forge
        git(self.seed, "checkout", "--quiet", "-b", branch)
        git(self.seed, "push", "--quiet", "origin", branch)
        git(self.seed, "checkout", "--quiet", "main")
        work, answer = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", branch)
        made = self.commit_in(work, "b.txt", "b\n", "onto the shared branch")
        self.broker.publish(
            {
                "repository": "local.test/acme/infra",
                "branch": branch,
                "target": "main",
                "clonedFrom": branch,
                "advance": True,
                "baseRevision": answer["revision"],
                "bundleBase64": self.bundle_of(work, branch, answer["revision"]),
            }
        )
        return made

    def test_advance_is_refused_when_the_open_proposal_is_somebody_elses(self):
        """The bar is a pull request under the install's own name, so the name is read.

        `release-1.2 -> main` with a human's open back-merge proposal on it is
        the ordinary shape of a GitOps repository, and a bar that asks only
        whether *some* proposal is open is cleared by it -- leaving the live
        incident the refusal was added for reachable with nothing under this
        install's name at all.
        """
        forge = ProposingLocalForge(
            self.forges, self.refreshed, open_sources={"release-1.2"}, author="a-colleague"
        )
        self.broker._transport = lambda _forge, _repo: SelfAware("kube-agents[bot]")
        with self.assertRaises(WorkspaceError) as caught:
            self._advance_onto(forge)
        self.assertEqual(caught.exception.fields.get("code"), "CLONED_BRANCH")
        self.assertIn("a-colleague", str(caught.exception))
        self.assertIn("kube-agents[bot]", str(caught.exception))
        self.assertEqual(self.remote_tip("release-1.2"), self.origin_head)

    def test_advance_is_honoured_when_the_open_proposal_is_the_installs_own(self):
        """And the marking a forge puts on an automation's login is not a difference.

        The provider strips `[bot]` off every author it emits; the credential
        store keeps it. Compared raw, the install is a stranger to the proposal
        it opened itself an hour ago.
        """
        forge = ProposingLocalForge(
            self.forges, self.refreshed, open_sources={"release-1.2"}, author="Kube-Agents"
        )
        self.broker._transport = lambda _forge, _repo: SelfAware("kube-agents[bot]")
        made = self._advance_onto(forge)
        self.assertEqual(self.remote_tip("release-1.2"), made)

    def test_advance_is_refused_when_a_forge_that_must_name_itself_cannot(self):
        """A forge with no current-user route refuses, and does not fall back.

        The weaker bar below is for a forge that has nowhere to ask. A forge
        that declares `identity_required` has an account behind its token, so
        an empty login is a fault: the branch stays where it was, and the code
        names the fix rather than "retry".
        """
        forge = IdentityRequiredProposingForge(
            self.forges, self.refreshed, open_sources={"release-1.2"}, author="a-colleague"
        )
        self.broker._transport = lambda _forge, _repo: Nameless()
        with self.assertRaises(WorkspaceError) as caught:
            self._advance_onto(forge)
        self.assertEqual(caught.exception.fields.get("code"), "FORGE_IDENTITY_UNKNOWN")
        self.assertEqual(self.remote_tip("release-1.2"), self.origin_head)

    def test_advance_compares_against_the_configured_identity(self):
        """A configured identity is the login the author check compares with."""
        forge = IdentityRequiredProposingForge(
            self.forges, self.refreshed, open_sources={"release-1.2"}, author="a-colleague"
        )
        forge.identity = "kube-agents-bot"
        with self.assertRaises(WorkspaceError) as caught:
            self._advance_onto(forge)
        self.assertEqual(caught.exception.fields.get("code"), "CLONED_BRANCH")
        self.assertIn("kube-agents-bot", str(caught.exception))
        self.assertEqual(self.remote_tip("release-1.2"), self.origin_head)

    def test_advance_keeps_the_weaker_bar_when_the_credential_cannot_say_who_it_is(self):
        """A forge this broker builds no transport for still gets the check it can have.

        `whoami` is documented to answer "" for a credential that cannot
        introspect itself, and `LocalForge` declares no transport at all.
        Refusing there would turn the author comparison into an outage for
        every install whose forge cannot answer the question.
        """
        forge = ProposingLocalForge(
            self.forges, self.refreshed, open_sources={"release-1.2"}, author="a-colleague"
        )
        made = self._advance_onto(forge)
        self.assertEqual(self.remote_tip("release-1.2"), made)

    def test_advance_keeps_the_weaker_bar_when_the_credential_answers_with_no_login(self):
        """The other half of the same sentence, and the one that has a transport.

        The test above reaches "" through `ForgeUnsupported` -- a forge with
        nowhere to ask. This one has somewhere: the call succeeds and names
        nobody, which is what `whoami` is documented to do for a credential
        that cannot introspect itself. Both must leave the comparison
        unmade; only one of them was covered.
        """
        forge = ProposingLocalForge(
            self.forges, self.refreshed, open_sources={"release-1.2"}, author="a-colleague"
        )
        self.broker._transport = lambda _forge, _repo: Nameless()
        made = self._advance_onto(forge)
        self.assertEqual(self.remote_tip("release-1.2"), made)

    def test_advance_is_refused_when_who_the_credential_is_cannot_be_learned(self):
        """A lookup that failed is not a credential that cannot say.

        The weaker bar belongs to a forge with no way to answer the question.
        Taken for a forge that has one and whose answer did not arrive, it
        drops the ownership half of the check on exactly the case it was added
        for -- a stranger's open proposal on a long-lived branch -- and a
        timeout on one `auth status` is the whole of what it takes to get
        there.
        """
        forge = ProposingLocalForge(
            self.forges, self.refreshed, open_sources={"release-1.2"}, author="a-colleague"
        )
        self.broker._transport = lambda _forge, _repo: LookupFailed()
        with self.assertRaises(WorkspaceError) as caught:
            self._advance_onto(forge)
        self.assertEqual(caught.exception.fields.get("code"), "FORGE_CALL_FAILED")
        self.assertIn("who this credential is", str(caught.exception))
        self.assertEqual(self.remote_tip("release-1.2"), self.origin_head)

    def test_advance_does_not_reach_the_default_branch(self):
        # Everything else still applies to it. The default-branch refusal is
        # the one that does not come from the request, so it is the one worth
        # proving the opt-in cannot talk its way past.
        work, answer = self.clone_locally()
        self.commit_in(work, "c.txt", "c\n", "onto main")
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.publish(
                {
                    "repository": "local.test/acme/infra",
                    "branch": "main",
                    "target": "release",
                    "clonedFrom": "main",
                    "advance": True,
                    "baseRevision": answer["revision"],
                    "bundleBase64": self.bundle_of(work, "main", answer["revision"]),
                }
            )
        self.assertEqual(caught.exception.fields.get("code"), "PROTECTED_BRANCH")

    def test_advance_does_not_reach_a_default_branch_of_another_name(self):
        """The refusal above would hold with no remote lookup at all.

        `main` is in the static set, so that test passes whether or not the
        broker ever asks the remote what its default is -- and the whole point
        of asking is the repository whose trunk is called something else. Here
        it is `trunk`, which is in no set: only `_default_branch_of_remote` can
        refuse it, and if that lookup were dropped the publish would land on
        the branch every change is supposed to be proposed against.
        """
        git(self.seed, "checkout", "--quiet", "-b", "trunk")
        git(self.seed, "push", "--quiet", "origin", "trunk")
        git(self.origin, "symbolic-ref", "HEAD", "refs/heads/trunk")
        # A real target, so that a broker which stopped asking the remote fails
        # this on the branch it moved rather than on a fetch of a branch that
        # was never there.
        git(self.seed, "push", "--quiet", "origin", "trunk:release")

        work, answer = self.clone_locally()
        self.assertEqual(answer["branch"], "trunk")
        self.commit_in(work, "c.txt", "c\n", "onto trunk")
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.publish(
                {
                    "repository": "local.test/acme/infra",
                    "branch": "trunk",
                    "target": "release",
                    "clonedFrom": "trunk",
                    "advance": True,
                    "baseRevision": answer["revision"],
                    "bundleBase64": self.bundle_of(work, "trunk", answer["revision"]),
                }
            )
        self.assertEqual(caught.exception.fields.get("code"), "PROTECTED_BRANCH")
        self.assertEqual(self.remote_tip("trunk"), answer["revision"])

    def test_scratch_names_come_from_a_counter_not_from_the_caller(self):
        first = self.broker._scratch("clone")
        second = self.broker._scratch("clone")
        self.assertNotEqual(first, second)
        for path in (first, second):
            self.assertEqual(path.parent, self.scratch)
            self.assertTrue(path.name.startswith("clone-"))


class PinnedBaseRepositoryTest(unittest.TestCase):
    """`clone` and `publish` on a repository with a pinned base.

    The base is a branch other than the remote's default, carrying a commit
    `main` does not, so landing on it and landing on `main` look different.
    The repository half of the pin is spelled in another case, because the
    forge matches owner and name that way and the broker has to as well, and
    the requests name no scheme, so the pin is matched on the forge's host.
    """

    clone_locally = RepositoryVerbTest.clone_locally
    bundle_of = RepositoryVerbTest.bundle_of
    commit_in = RepositoryVerbTest.commit_in
    remote_tip = RepositoryVerbTest.remote_tip

    BASE = "gitops-base"
    REPOSITORY = "local.test/acme/infra"

    def setUp(self):
        RepositoryVerbTest.setUp(self)
        git(self.seed, "checkout", "--quiet", "-b", self.BASE)
        self.base_tip = self.commit_in(self.seed, "base.txt", "base\n", "on the base")
        git(self.seed, "push", "--quiet", "origin", self.BASE)
        git(self.seed, "checkout", "--quiet", "main")
        self.pin(self.BASE)

    def pin(self, branch: str, repository: tuple[str, str] | str = ("local.test", "Acme/Infra")) -> None:
        self.broker.pinned_bases = {repository: branch} if repository else {}

    def remote_has(self, branch: str) -> bool:
        found = git(self.origin, "rev-parse", "--verify", "--quiet",
                    f"refs/heads/{branch}", check=False)
        return found.returncode == 0

    def topic_bundle(self) -> tuple[str, str, dict]:
        """A copy cut from the clone, one commit on `topic`, and its bundle."""
        work, answer = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "topic")
        tip = self.commit_in(work, "a.txt", "a\n", "a")
        return tip, self.bundle_of(work, "topic", answer["revision"]), answer

    # -- clone -----------------------------------------------------------

    def test_a_clone_naming_no_branch_lands_on_the_pinned_base(self):
        work, answer = self.clone_locally()
        self.assertEqual(answer["branch"], self.BASE)
        self.assertEqual(answer["revision"], self.base_tip)
        self.assertEqual(answer["baseBranch"], self.BASE)
        self.assertEqual((work / "base.txt").read_text(), "base\n")

    def test_a_clone_naming_a_branch_still_gets_that_branch(self):
        answer = self.broker.clone({"repository": self.REPOSITORY, "branch": "main"})
        self.assertEqual(answer["branch"], "main")
        self.assertEqual(answer["revision"], self.origin_head)
        # The pin is still reported: it is what the copy's proposal targets.
        self.assertEqual(answer["baseBranch"], self.BASE)

    def test_a_repository_the_pin_does_not_name_clones_as_before(self):
        # The same path on another host is another repository.
        for repository in (("local.test", "acme/other"), ("elsewhere.test", "acme/infra")):
            with self.subTest(repository=repository):
                self.pin(self.BASE, repository)
                answer = self.broker.clone({"repository": self.REPOSITORY})
                self.assertEqual(answer["branch"], "main")
                self.assertEqual(answer["revision"], self.origin_head)
                self.assertIsNone(answer["baseBranch"])

    def test_nothing_pinned_clones_as_before(self):
        # `base_branch` is the older, protection-only setting; it pins nothing.
        for base_branch in ("", self.BASE):
            with self.subTest(base_branch=base_branch):
                self.pin("", "")
                self.broker.base_branch = base_branch
                answer = self.broker.clone({"repository": self.REPOSITORY})
                self.assertEqual(answer["branch"], "main")
                self.assertIsNone(answer["baseBranch"])

    def test_each_pinned_repository_clones_onto_its_own_base(self):
        # Two pins, as a GitOps and a managed repository each get one. The
        # other repository's base is not this one's.
        git(self.seed, "checkout", "--quiet", "-b", "release")
        release_tip = self.commit_in(self.seed, "release.txt", "r\n", "on release")
        git(self.seed, "push", "--quiet", "origin", "release")
        self.broker.pinned_bases = {
            ("local.test", "acme/apps"): self.BASE,
            ("local.test", "acme/infra"): "release",
        }
        answer = self.broker.clone({"repository": self.REPOSITORY})
        self.assertEqual(answer["branch"], "release")
        self.assertEqual(answer["revision"], release_tip)
        self.assertEqual(answer["baseBranch"], "release")

    def record_git(self, answer=None) -> list[list[str]]:
        """Every git argv the broker runs; `answer` may stand in for a call."""
        calls: list[list[str]] = []
        runner = self.broker._git_runner

        def recording(argv, cwd, check=True, config=()):
            calls.append(list(argv))
            stood_in = answer(argv) if answer else None
            return stood_in if stood_in is not None else runner(argv, cwd, check, config)

        self.broker._git_runner = recording
        return calls

    def test_a_pinned_base_the_remote_lacks_is_refused_by_name(self):
        self.pin("platform-agent/trunk")
        calls = self.record_git()
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.clone({"repository": self.REPOSITORY})
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.fields.get("code"), "BASE_BRANCH_MISSING")
        self.assertIn("platform-agent/trunk", str(caught.exception))
        self.assertEqual(list(self.scratch.iterdir()), [])
        # Refused on the remote's answer alone: nothing was cloned for it.
        self.assertEqual([argv[1] for argv in calls], ["ls-remote"])

        # Paired ordinary use: naming a branch that does exist is not refused.
        answer = self.broker.clone({"repository": self.REPOSITORY, "branch": "main"})
        self.assertEqual(answer["branch"], "main")

    def test_a_probe_that_could_not_ask_falls_back_to_the_check_after_the_clone(self):
        self.pin("platform-agent/trunk")
        calls = self.record_git(
            lambda argv: subprocess.CompletedProcess(argv, 128, "", "unreachable")
            if argv[1] == "ls-remote" else None
        )
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.clone({"repository": self.REPOSITORY})
        self.assertEqual(caught.exception.fields.get("code"), "BASE_BRANCH_MISSING")
        # The probe ran, could not ask, and the clone followed it.
        self.assertEqual(["ls-remote", "clone"], [argv[1] for argv in calls][:2])

    # -- publish ---------------------------------------------------------

    def test_a_first_publish_onto_another_target_is_refused_before_anything_moves(self):
        _, bundle, answer = self.topic_bundle()
        refreshed = list(self.refreshed)
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.publish(
                {
                    "repository": self.REPOSITORY,
                    "branch": "topic",
                    "target": "main",
                    "baseRevision": answer["revision"],
                    "bundleBase64": bundle,
                }
            )
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.fields.get("code"), "TARGET_NOT_BASE")
        self.assertIn(self.BASE, str(caught.exception))
        self.assertIn("acme/infra", str(caught.exception))
        self.assertFalse(self.remote_has("topic"))
        # Refused from the request alone: no credential was made current for it.
        self.assertEqual(self.refreshed, refreshed)
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_the_target_is_compared_exactly(self):
        # Git branch names are case-sensitive: `Gitops-Base` is another branch.
        _, bundle, answer = self.topic_bundle()
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.publish(
                {
                    "repository": self.REPOSITORY,
                    "branch": "topic",
                    "target": "Gitops-Base",
                    "baseRevision": answer["revision"],
                    "bundleBase64": bundle,
                }
            )
        self.assertEqual(caught.exception.fields.get("code"), "TARGET_NOT_BASE")

    def test_a_first_publish_onto_the_pinned_base_is_accepted(self):
        tip, bundle, answer = self.topic_bundle()
        self.broker.publish(
            {
                "repository": self.REPOSITORY,
                "branch": "topic",
                "target": f"refs/heads/{self.BASE}",
                "baseRevision": answer["revision"],
                "bundleBase64": bundle,
            }
        )
        self.assertEqual(self.remote_tip("topic"), tip)

    def test_a_first_publish_onto_another_target_is_accepted_when_nothing_is_pinned(self):
        self.pin("", "")
        self.broker.base_branch = self.BASE
        tip, bundle, answer = self.topic_bundle()
        self.broker.publish(
            {
                "repository": self.REPOSITORY,
                "branch": "topic",
                "target": "main",
                "baseRevision": answer["revision"],
                "bundleBase64": bundle,
            }
        )
        self.assertEqual(self.remote_tip("topic"), tip)

    def test_a_later_round_onto_an_open_proposal_keeps_its_own_target(self):
        # A proposal a person opened onto `main` before the pin existed. No
        # verb can move it, so refusing its next round would strand it.
        forge = ProposingLocalForge(self.forges, self.refreshed, open_sources={"topic"})
        self.broker.registry.hosts["local.test"] = forge
        git(self.seed, "push", "--quiet", "origin", f"{self.BASE}:topic")
        work, answer = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "topic")
        second = self.commit_in(work, "b.txt", "b\n", "another round")
        self.broker.publish(
            {
                "repository": self.REPOSITORY,
                "branch": "topic",
                "target": "main",
                "clonedFrom": "topic",
                "advance": True,
                "baseRevision": answer["revision"],
                "bundleBase64": self.bundle_of(work, "topic", answer["revision"]),
            }
        )
        self.assertEqual(self.remote_tip("topic"), second)

    def test_the_pinned_base_is_still_a_branch_no_publish_may_move(self):
        # The pin adds a target rule, and its branch is also protected, as
        # `base_branch` is -- with no `base_branch` set here. Each refusal is
        # the first one the request reaches.
        work, answer = self.clone_locally()
        self.commit_in(work, "README.md", "straight onto the base\n", "no branch")
        bundle = self.bundle_of(work, self.BASE, answer["revision"])
        for target, advance, code in (
            ("main", False, "TARGET_NOT_BASE"),
            (self.BASE, False, "TARGET_IS_BRANCH"),
            ("main", True, "PROTECTED_BRANCH"),
        ):
            with self.subTest(target=target, advance=advance):
                with self.assertRaises(WorkspaceError) as caught:
                    self.broker.publish(
                        {
                            "repository": self.REPOSITORY,
                            "branch": self.BASE,
                            "target": target,
                            "advance": advance,
                            "baseRevision": answer["revision"],
                            "bundleBase64": bundle,
                        }
                    )
                self.assertEqual(caught.exception.fields.get("code"), code)
        self.assertEqual(self.remote_tip(self.BASE), self.base_tip)

    def test_the_pinned_base_cannot_be_published_under_another_spelling(self):
        work, answer = self.clone_locally()
        self.commit_in(work, "README.md", "straight onto the base\n", "no branch")
        bundle = self.bundle_of(work, self.BASE, answer["revision"])
        for branch in (f"refs/heads/{self.BASE}", f"heads/{self.BASE}"):
            with self.subTest(branch=branch):
                with self.assertRaises(WorkspaceError) as caught:
                    self.broker.publish(
                        {
                            "repository": self.REPOSITORY,
                            "branch": branch,
                            "target": "main",
                            "advance": True,
                            "baseRevision": answer["revision"],
                            "bundleBase64": bundle,
                        }
                    )
                self.assertEqual(caught.exception.fields.get("code"), "PROTECTED_BRANCH")
        self.assertEqual(self.remote_tip(self.BASE), self.base_tip)

    def test_a_pin_is_protected_under_the_name_it_is_stored_by(self):
        # The stored pin is the branch proposals are told to target, so it is
        # protected as it is, not read again as another branch. Boot refuses
        # a `heads/` pin; one set here directly shows no door re-reads it as
        # `gitops-base` and leaves `refs/heads/heads/gitops-base` open.
        work, answer = self.clone_locally()
        self.commit_in(work, "README.md", "onto the pinned name\n", "no branch")
        bundle = self.bundle_of(work, self.BASE, answer["revision"])
        self.pin(f"heads/{self.BASE}")
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.publish(
                {
                    "repository": self.REPOSITORY,
                    "branch": f"refs/heads/heads/{self.BASE}",
                    "target": "main",
                    "advance": True,
                    "baseRevision": answer["revision"],
                    "bundleBase64": bundle,
                }
            )
        self.assertEqual(caught.exception.fields.get("code"), "PROTECTED_BRANCH")


# ---------------------------------------------------------------------------
# capabilities
# ---------------------------------------------------------------------------


class HistoryLocalForge(LocalForge):
    """`LocalForge` with a proposal history per branch, open and closed.

    What `branch-delete` reads to decide a branch is spent: whether any proposal
    from it is still open, and which revision the closed ones carried.
    """

    verbs = ("proposal-list",)

    def __init__(self, root, minted=None, history=None):
        super().__init__(root, minted)
        self.history: dict[str, list[dict]] = dict(history or {})
        # Open proposals by the branch they target, which is a separate
        # question from the ones a branch is the source of.
        self.targeting: dict[str, list[dict]] = {}
        self.listed: list[dict] = []

    def proposal_list(self, api, repo, payload):
        self.listed.append(dict(payload))
        if payload.get("target") is not None:
            found = list(self.targeting.get(payload["target"], []))
        else:
            found = list(self.history.get(payload.get("source"), []))
        if payload.get("state") == "open":
            found = [item for item in found if item.get("state") == "open"]
        # One page, as the real forge answers: newest first, `limit` long, and
        # truncated when full.
        limit = int(payload.get("limit") or 100)
        return providers.listing(found[:limit], limit, "proposals")


class BranchVerbTest(unittest.TestCase):
    """`branch-view` and `branch-delete`, against a real bare repository."""

    commit_in = RepositoryVerbTest.commit_in
    remote_tip = RepositoryVerbTest.remote_tip

    SPENT = "platform-agent/remediate-stockout-web"

    def setUp(self):
        RepositoryVerbTest.setUp(self)
        self.forge = HistoryLocalForge(self.forges, self.refreshed)
        self.broker.registry.hosts["local.test"] = self.forge

    def push_branch(self, branch: str, text: str = "fix\n") -> str:
        git(self.seed, "checkout", "--quiet", "-B", branch, "main")
        tip = self.commit_in(self.seed, "fix.txt", text, f"on {branch}")
        git(self.seed, "push", "--quiet", "--force", "origin", branch)
        git(self.seed, "checkout", "--quiet", "main")
        return tip

    def closed(
        self, branch: str, revision: str, state: str = "closed",
        author: str = "kube-agents", source_repo: str = "acme/infra",
    ) -> None:
        self.forge.history.setdefault(branch, []).append(
            {"number": 7, "state": state, "source": branch, "sourceRevision": revision,
             "sourceRepo": source_repo, "author": author,
             "url": "https://local.test/acme/infra/pull/7"}
        )

    def delete(self, branch: str, revision: str) -> dict:
        return self.broker.branch_delete(
            {"repository": "local.test/acme/infra", "branch": branch, "revision": revision}
        )

    def refused(self, branch: str, revision: str) -> str:
        with self.assertRaises(WorkspaceError) as caught:
            self.delete(branch, revision)
        return caught.exception.fields.get("code")

    def exists(self, branch: str) -> bool:
        return git(
            self.origin, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}",
            check=False,
        ).returncode == 0

    # -- revision-contains -----------------------------------------------

    def contains(self, ancestor: str, revision: str) -> dict:
        return self.broker.revision_contains(
            {"repository": "local.test/acme/infra", "ancestor": ancestor, "revision": revision}
        )

    def test_contains_reads_ancestry_on_the_remote(self):
        merge = self.push_branch("main", "first\n")
        later = self.push_branch("main", "second\n")
        self.assertTrue(self.contains(merge, later)["contains"])
        self.assertFalse(self.contains(later, merge)["contains"])
        self.assertTrue(self.contains(merge, merge)["contains"])
        side = self.push_branch(self.SPENT, "side\n")
        self.assertFalse(self.contains(side, later)["contains"])

    def test_contains_refuses_a_revision_the_remote_does_not_have(self):
        merge = self.push_branch("main", "first\n")
        with self.assertRaises(WorkspaceError) as caught:
            self.contains(merge, "f" * 40)
        self.assertEqual(caught.exception.fields.get("code"), "REVISION_NOT_FOUND")
        with self.assertRaises(WorkspaceError):
            self.contains("main", merge)

    def test_contains_takes_an_abbreviated_ancestor(self):
        merge = self.push_branch("main", "first\n")
        later = self.push_branch("main", "second\n")
        self.assertTrue(self.contains(merge[:12], later)["contains"])
        self.assertTrue(self.contains(later[:12], later)["contains"])
        self.assertFalse(self.contains(later[:12], merge)["contains"])

    def test_contains_refuses_a_history_over_the_ceiling(self):
        merge = self.push_branch("main", "first\n")
        later = self.push_branch("main", "second\n")
        self.broker.max_clone_bytes = 1
        with self.assertRaises(WorkspaceError) as caught:
            self.contains(merge, later)
        self.assertEqual(caught.exception.fields.get("code"), "CLONE_TOO_LARGE")
        self.assertNotIn("`branch`", str(caught.exception))

    def test_contains_answers_a_failed_fetch_by_its_cause(self):
        from unittest import mock

        merge = self.push_branch("main", "first\n")
        later = self.push_branch("main", "second\n")
        failed = subprocess.CompletedProcess([], 128, "", "fatal: unable to access: Could not resolve host")
        real = self.broker._git_for

        def runner(*args, **kwargs):
            git = real(*args, **kwargs)

            def wrapped(cwd, *argv, **kw):
                return failed if argv[:1] == ("fetch",) else git(cwd, *argv, **kw)

            return wrapped

        with mock.patch.object(self.broker, "_git_for", side_effect=runner):
            with self.assertRaises(WorkspaceError) as caught:
                self.contains(merge, later)
        self.assertEqual(caught.exception.fields.get("code"), "FORGE_CALL_FAILED")

    # -- branch-view -----------------------------------------------------

    def test_view_says_a_branch_the_remote_does_not_hold_is_absent(self):
        answer = self.broker.branch_view(
            {"repository": "local.test/acme/infra", "branch": self.SPENT}
        )
        self.assertEqual(answer["branch"], {"name": self.SPENT, "exists": False, "revision": None})

    def test_view_names_the_revision_a_held_branch_is_at(self):
        tip = self.push_branch(self.SPENT)
        answer = self.broker.branch_view(
            {"repository": "local.test/acme/infra", "branch": self.SPENT}
        )
        self.assertEqual(answer["branch"], {"name": self.SPENT, "exists": True, "revision": tip})
        self.assertEqual(self.refreshed, ["acme/infra"])

    def test_view_does_not_read_an_unreachable_remote_as_an_absent_branch(self):
        # "Gone" sends the caller on to reuse the name; an outage must not.
        self.forge.root = Path(self.tmp.name) / "nowhere"
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.branch_view({"repository": "local.test/acme/infra", "branch": self.SPENT})
        self.assertEqual(caught.exception.fields.get("code"), "FORGE_CALL_FAILED")

    # -- branch-delete ---------------------------------------------------

    def test_delete_removes_a_branch_whose_closed_proposal_carried_its_tip(self):
        tip = self.push_branch(self.SPENT)
        self.closed(self.SPENT, tip)
        answer = self.delete(self.SPENT, tip)
        self.assertEqual(answer["branch"], {"name": self.SPENT, "deleted": True, "revision": tip})
        self.assertFalse(self.exists(self.SPENT))

    def test_delete_removes_a_squash_merged_proposals_branch(self):
        tip = self.push_branch(self.SPENT)
        self.closed(self.SPENT, tip, state="merged")
        self.delete(self.SPENT, tip)
        self.assertFalse(self.exists(self.SPENT))

    def test_delete_of_a_branch_already_gone_is_an_answer_not_an_error(self):
        self.closed(self.SPENT, "a" * 40)
        answer = self.delete(self.SPENT, "a" * 40)
        self.assertEqual(answer["branch"], {"name": self.SPENT, "deleted": False, "revision": None})

    def test_delete_refuses_a_branch_outside_the_installs_namespace(self):
        tip = self.push_branch("feature/someones")
        self.closed("feature/someones", tip)
        self.assertEqual(self.refused("feature/someones", tip), "BRANCH_NOT_OURS")
        self.assertTrue(self.exists("feature/someones"))
        # Refused before the forge is asked anything or a credential is spent.
        self.assertEqual(self.forge.listed, [])
        self.assertEqual(self.refreshed, [])

    def test_delete_refuses_a_branch_carrying_an_open_proposal(self):
        tip = self.push_branch(self.SPENT)
        self.closed(self.SPENT, tip, state="open")
        self.assertEqual(self.refused(self.SPENT, tip), "OPEN_PROPOSAL")
        self.assertTrue(self.exists(self.SPENT))

    def test_delete_refuses_a_branch_an_open_proposal_targets(self):
        # Somebody stacked a proposal on the spent branch. Deleting a
        # proposal's target closes it, so the branch is not ours to delete.
        tip = self.push_branch(self.SPENT)
        self.closed(self.SPENT, tip)
        self.forge.targeting[self.SPENT] = [
            {"number": 9, "state": "open", "source": "feature/follow-up",
             "target": self.SPENT, "url": "https://local.test/acme/infra/pull/9"}
        ]
        self.assertEqual(self.refused(self.SPENT, tip), "BRANCH_NOT_OURS")
        self.assertTrue(self.exists(self.SPENT))
        self.assertIn({"state": "open", "target": self.SPENT, "limit": 1}, self.forge.listed)

    def test_delete_asks_for_an_open_proposal_rather_than_reading_the_history(self):
        tip = self.push_branch(self.SPENT)
        self.closed(self.SPENT, tip)
        self.assertEqual(self.delete(self.SPENT, tip)["branch"]["deleted"], True)
        self.assertIn({"state": "open", "source": self.SPENT, "limit": 1}, self.forge.listed)

    def test_delete_refuses_an_open_proposal_older_than_the_history_page(self):
        tip = self.push_branch(self.SPENT)
        self.closed(self.SPENT, tip)
        full = self.forge.proposal_list
        # The history page holds only the closed ones; the open one is older.

        def paged(api, repo, payload):
            found = full(api, repo, payload)
            if payload.get("state") == "open":
                return {"proposals": [{"number": 3, "state": "open", "source": self.SPENT,
                                       "url": "https://local.test/acme/infra/pull/3"}]}
            return found

        self.forge.proposal_list = paged
        self.assertEqual(self.refused(self.SPENT, tip), "OPEN_PROPOSAL")
        self.assertTrue(self.exists(self.SPENT))

    def test_view_does_not_take_a_ref_whose_name_merely_ends_in_the_branch(self):
        # `ls-remote` matches on the tail; only the exact ref is the branch.
        git(self.seed, "checkout", "--quiet", "-B", "scratch", "main")
        self.commit_in(self.seed, "other.txt", "x\n", "decoy")
        git(self.seed, "push", "--quiet", "origin", f"scratch:refs/heads/foo/refs/heads/{self.SPENT}")
        git(self.seed, "checkout", "--quiet", "main")
        answer = self.broker.branch_view(
            {"repository": "local.test/acme/infra", "branch": self.SPENT}
        )
        self.assertEqual(answer["branch"], {"name": self.SPENT, "exists": False, "revision": None})

    def test_delete_refuses_a_branch_that_moved_on_after_its_proposal_closed(self):
        carried = self.push_branch(self.SPENT, "first\n")
        self.closed(self.SPENT, carried)
        tip = self.push_branch(self.SPENT, "second\n")
        self.assertEqual(self.refused(self.SPENT, tip), "NOT_SPENT")
        self.assertEqual(self.remote_tip(self.SPENT), tip)

    def test_delete_refuses_a_branch_with_no_proposal_history(self):
        # Pushed and never proposed: a publish in flight looks exactly like this.
        tip = self.push_branch(self.SPENT)
        self.assertEqual(self.refused(self.SPENT, tip), "NOT_SPENT")
        self.assertTrue(self.exists(self.SPENT))

    def test_delete_refuses_when_the_branch_is_not_where_the_caller_read_it(self):
        tip = self.push_branch(self.SPENT)
        self.closed(self.SPENT, tip)
        self.assertEqual(self.refused(self.SPENT, "b" * 40), "BRANCH_MOVED")
        self.assertTrue(self.exists(self.SPENT))

    def test_delete_refuses_a_protected_branch_inside_the_namespace(self):
        tip = self.push_branch("platform-agent/trunk")
        self.closed("platform-agent/trunk", tip)
        self.broker.base_branch = "platform-agent/trunk"
        self.assertEqual(self.refused("platform-agent/trunk", tip), "PROTECTED_BRANCH")
        self.assertTrue(self.exists("platform-agent/trunk"))

    def test_delete_refuses_a_branch_pinned_as_any_repository_s_base(self):
        # Pinned for another repository, and still not deletable here: every
        # pinned name is protected everywhere, as `base_branch` is.
        tip = self.push_branch("platform-agent/trunk")
        self.closed("platform-agent/trunk", tip)
        self.broker.pinned_bases = {("local.test", "acme/apps"): "platform-agent/trunk"}
        self.assertEqual(self.refused("platform-agent/trunk", tip), "PROTECTED_BRANCH")
        self.assertTrue(self.exists("platform-agent/trunk"))

    def test_delete_refuses_on_a_forge_that_cannot_list_proposals(self):
        self.broker.registry.hosts["local.test"] = LocalForge(self.forges, self.refreshed)
        tip = self.push_branch(self.SPENT)
        self.assertEqual(self.refused(self.SPENT, tip), "FORGE_UNSUPPORTED")
        self.assertTrue(self.exists(self.SPENT))

    def test_delete_loses_to_a_publish_that_lands_between_the_read_and_the_push(self):
        # The lease is the whole defence here: every check above passed on the
        # tip read a moment ago, and a sibling moved the branch since.
        tip = self.push_branch(self.SPENT, "first\n")
        self.closed(self.SPENT, tip)
        runner = self.broker._git_runner
        raced = []

        def racing(argv, cwd, check=True, config=()):
            if "push" in argv and not raced:
                raced.append(self.push_branch(self.SPENT, "sibling\n"))
            return runner(argv, cwd, check, config)

        self.broker._git_runner = racing
        # Refused as the move it is, not as a git failure a caller would retry.
        self.assertEqual(self.refused(self.SPENT, tip), "BRANCH_MOVED")
        self.assertEqual(self.remote_tip(self.SPENT), raced[0])

    def test_delete_that_fails_for_another_reason_is_still_a_git_failure(self):
        tip = self.push_branch(self.SPENT)
        self.closed(self.SPENT, tip)
        runner = self.broker._git_runner

        def refusing(argv, cwd, check=True, config=()):
            if "push" in argv:
                argv = [*argv[:-1], ":refs/heads/no/such:thing"]
            return runner(argv, cwd, check, config)

        self.broker._git_runner = refusing
        with self.assertRaises(subprocess.CalledProcessError):
            self.delete(self.SPENT, tip)
        self.assertTrue(self.exists(self.SPENT))

    def test_delete_the_remote_refuses_is_refused_rather_than_left_to_retry(self):
        # A hook or branch rule answers every attempt alike; GIT_FAILED would
        # send the caller round again.
        tip = self.push_branch(self.SPENT)
        self.closed(self.SPENT, tip)
        hook = Path(self.origin) / "hooks" / "pre-receive"
        hook.write_text(
            "#!/bin/sh\n"
            "while read old new ref; do\n"
            "  case $new in 0000000000000000000000000000000000000000)"
            " echo 'deletions are restricted' >&2; exit 1;; esac\n"
            "done\n"
        )
        hook.chmod(0o755)
        with self.assertRaises(WorkspaceError) as caught:
            self.delete(self.SPENT, tip)
        self.assertEqual(caught.exception.fields.get("code"), "DELETE_REFUSED")
        self.assertIn("remote rejected", str(caught.exception))
        self.assertTrue(self.exists(self.SPENT))

    def test_a_transient_remote_rejection_is_a_git_failure_to_retry(self):
        # receive-pack answers a lock race or a backend fault with the same
        # `[remote rejected]` a hook gets. The next attempt clears it, so it
        # is not a verdict on the name.
        tip = self.push_branch(self.SPENT)
        self.closed(self.SPENT, tip)
        runner = self.broker._git_runner
        for reason in ("failed to lock", "failed to update ref", "Internal Server Error"):
            with self.subTest(reason=reason):

                def rejecting(argv, cwd, check=True, config=()):
                    if "push" in argv:
                        return subprocess.CompletedProcess(
                            argv, 1, "",
                            f" ! [remote rejected] {self.SPENT} ({reason})\n"
                            "error: failed to push some refs\n",
                        )
                    return runner(argv, cwd, check, config)

                self.broker._git_runner = rejecting
                with self.assertRaises(subprocess.CalledProcessError):
                    self.delete(self.SPENT, tip)
                self.assertTrue(self.exists(self.SPENT))

    def test_a_ruleset_or_denied_delete_is_still_refused(self):
        tip = self.push_branch(self.SPENT)
        self.closed(self.SPENT, tip)
        runner = self.broker._git_runner
        for reason in (
            "protected branch hook declined",
            "push declined due to repository rule violations",
            "deletion prohibited",
        ):
            with self.subTest(reason=reason):

                def rejecting(argv, cwd, check=True, config=()):
                    if "push" in argv:
                        return subprocess.CompletedProcess(
                            argv, 1, "", f" ! [remote rejected] {self.SPENT} ({reason})\n"
                        )
                    return runner(argv, cwd, check, config)

                self.broker._git_runner = rejecting
                with self.assertRaises(WorkspaceError) as caught:
                    self.delete(self.SPENT, tip)
                self.assertEqual(caught.exception.fields.get("code"), "DELETE_REFUSED")

    def test_delete_whose_push_failed_after_it_landed_answers_gone(self):
        # Not BRANCH_MOVED: nothing moved it, and "whatever moved it is kept"
        # would be false about a branch that is not there.
        tip = self.push_branch(self.SPENT)
        self.closed(self.SPENT, tip)
        runner = self.broker._git_runner

        def landed_then_failed(argv, cwd, check=True, config=()):
            done = runner(argv, cwd, check, config)
            if "push" in argv:
                return subprocess.CompletedProcess(argv, 1, done.stdout, "connection reset")
            return done

        self.broker._git_runner = landed_then_failed
        answer = self.delete(self.SPENT, tip)
        self.assertEqual(answer["branch"], {"name": self.SPENT, "deleted": False, "revision": None})
        self.assertFalse(self.exists(self.SPENT))

    # -- whose branch it is ----------------------------------------------

    def test_delete_refuses_a_branch_whose_spent_proposal_a_person_opened(self):
        # Under the prefix, closed, tip carried -- and somebody else's.
        tip = self.push_branch(self.SPENT)
        self.closed(self.SPENT, tip, author="a-maintainer")
        self.broker._transport = lambda _forge, _repo: SelfAware("kube-agents[bot]")
        self.assertEqual(self.refused(self.SPENT, tip), "BRANCH_NOT_OURS")
        self.assertTrue(self.exists(self.SPENT))

    def test_delete_refuses_a_persons_branch_this_install_then_proposed_from(self):
        # The carrier a caller can mint: a person proposed from the branch and
        # closed it, then this install opened and closed its own proposal at
        # the same tip. The tip is carried and the carrier is ours, but the
        # branch was a person's first.
        tip = self.push_branch(self.SPENT)
        self.closed(self.SPENT, tip, author="a-maintainer")
        self.closed(self.SPENT, tip, author="kube-agents")
        self.broker._transport = lambda _forge, _repo: SelfAware("kube-agents[bot]")
        self.assertEqual(self.refused(self.SPENT, tip), "BRANCH_NOT_OURS")
        self.assertTrue(self.exists(self.SPENT))

    def test_delete_refuses_a_history_longer_than_the_page_it_reads(self):
        # Ten of this install's proposals at the tip, newest first, and a
        # person's before them: the page shows only ours, and says it is a page.
        tip = self.push_branch(self.SPENT)
        for _ in range(vcs_broker.PROPOSAL_HISTORY_ON_A_BRANCH):
            self.closed(self.SPENT, tip, author="kube-agents")
        self.closed(self.SPENT, tip, author="a-maintainer")
        self.broker._transport = lambda _forge, _repo: SelfAware("kube-agents[bot]")
        self.assertEqual(self.refused(self.SPENT, tip), "BRANCH_NOT_OURS")
        self.assertTrue(self.exists(self.SPENT))

    def test_delete_takes_a_fixed_name_that_has_carried_ten_of_its_own(self):
        # One name per workload, reused on every alert: ten rounds of this
        # install's own remediations are a history, not a stranger's branch.
        tip = self.push_branch(self.SPENT)
        for _ in range(10):
            self.closed(self.SPENT, tip, author="kube-agents")
        self.broker._transport = lambda _forge, _repo: SelfAware("kube-agents[bot]")
        self.delete(self.SPENT, tip)
        self.assertFalse(self.exists(self.SPENT))

    def test_a_full_page_of_history_is_refused_for_its_length_not_an_owner(self):
        tip = self.push_branch(self.SPENT)
        for _ in range(vcs_broker.PROPOSAL_HISTORY_ON_A_BRANCH):
            self.closed(self.SPENT, tip, author="kube-agents")
        self.broker._transport = lambda _forge, _repo: SelfAware("kube-agents[bot]")
        with self.assertRaises(WorkspaceError) as caught:
            self.delete(self.SPENT, tip)
        self.assertEqual(caught.exception.fields.get("code"), "BRANCH_NOT_OURS")
        self.assertIn("at least", str(caught.exception))
        self.assertIn("not a proposal found to be somebody else's", str(caught.exception))

    def test_delete_takes_the_installs_own_proposal_whatever_the_bot_marking(self):
        tip = self.push_branch(self.SPENT)
        self.closed(self.SPENT, tip, author="kube-agents")
        self.broker._transport = lambda _forge, _repo: SelfAware("kube-agents[bot]")
        self.delete(self.SPENT, tip)
        self.assertFalse(self.exists(self.SPENT))

    def test_delete_refuses_a_branch_whose_spent_proposal_came_from_a_fork(self):
        tip = self.push_branch(self.SPENT)
        self.closed(self.SPENT, tip, source_repo="stranger/infra")
        self.assertEqual(self.refused(self.SPENT, tip), "BRANCH_NOT_OURS")
        self.assertTrue(self.exists(self.SPENT))

    def test_delete_refuses_when_who_the_credential_is_could_not_be_asked(self):
        tip = self.push_branch(self.SPENT)
        self.closed(self.SPENT, tip)
        self.broker._transport = lambda _forge, _repo: LookupFailed()
        self.assertEqual(self.refused(self.SPENT, tip), "FORGE_CALL_FAILED")
        self.assertTrue(self.exists(self.SPENT))

    def test_delete_refuses_with_its_own_code_when_a_forge_that_must_name_itself_cannot(self):
        # Not `FORGE_CALL_FAILED`, which a client retries: no retry names it.
        tip = self.push_branch(self.SPENT)
        self.closed(self.SPENT, tip)
        self.forge.identity_required = True
        self.broker._transport = lambda _forge, _repo: Nameless()
        self.assertEqual(self.refused(self.SPENT, tip), "FORGE_IDENTITY_UNKNOWN")
        self.assertTrue(self.exists(self.SPENT))

    def test_branch_verbs_read_a_full_ref_as_the_branch_it_names(self):
        tip = self.push_branch(self.SPENT)
        self.closed(self.SPENT, tip)
        view = self.broker.branch_view(
            {"repository": "local.test/acme/infra", "branch": f"refs/heads/{self.SPENT}"}
        )
        self.assertEqual(view["branch"]["name"], self.SPENT)
        answer = self.delete(f"refs/heads/{self.SPENT}", tip)
        self.assertEqual(answer["branch"]["name"], self.SPENT)
        self.assertFalse(self.exists(self.SPENT))


SWITCH_KIND = "no-pdb"
SWITCH_REPOSITORY = "local.test/acme/infra"
SWITCH_STAMP = "20261111000000"


def switch_branch(state: str, environment: str = "dev", kind: str = SWITCH_KIND, stamp: str = SWITCH_STAMP) -> str:
    return f"platform-agent/automerge-switch-{state}-{kind}-{environment}-{stamp}"


def switch_request(**changed) -> dict:
    return {"repo": SWITCH_REPOSITORY, "kind": SWITCH_KIND, "environment": "dev", "state": "on", **changed}


class SwitchForge(HistoryLocalForge):
    """`HistoryLocalForge` that also answers every open proposal, a page at a time, and closes one.

    `writes` holds each write of a switch run in its order: each close that the
    forge was asked for, and each push of the broker's git, which the test's
    runner adds.
    """

    verbs = ("proposal-list", "proposal-close")

    def __init__(self, root, minted=None):
        super().__init__(root, minted)
        self.writes: list[tuple] = []

    def proposal_list(self, api, repo, payload):
        if payload.get("source") is not None or payload.get("target") is not None:
            return super().proposal_list(api, repo, payload)
        self.listed.append(dict(payload))
        opened = [item for items in self.history.values() for item in items if item.get("state") == "open"]
        limit, page = int(payload["limit"]), int(payload["page"])
        return providers.listing(opened[(page - 1) * limit : page * limit], limit, "proposals")

    def proposal_close(self, api, repo, payload):
        self.writes.append(("proposal-close", payload.get("number")))
        for items in self.history.values():
            for item in items:
                if item.get("number") == payload.get("number"):
                    item["state"] = "closed"
        return {"proposal": {"number": payload.get("number"), "state": "closed"}}


class SwitchRunCase(unittest.TestCase):
    """A switch run against a real bare repository and a forge that records each write."""

    commit_in = RepositoryVerbTest.commit_in
    push_branch = BranchVerbTest.push_branch
    exists = BranchVerbTest.exists

    def setUp(self):
        RepositoryVerbTest.setUp(self)
        self.forge = SwitchForge(self.forges, self.refreshed)
        self.broker.registry.hosts["local.test"] = self.forge
        runner = self.broker._git_runner

        def recording(argv, cwd, check=True, config=(), **kwargs):
            if "push" in argv:
                self.forge.writes.append(("push", argv[-1]))
            return runner(argv, cwd, check, config, **kwargs)

        self.broker._git_runner = recording

    def pending(self, branch: str, number: int, author: str = "kube-agents", source_repo: str = "acme/infra") -> str:
        """Push `branch` and open a proposal from it; the revision that the listing names."""
        tip = self.push_branch(branch, f"{number}\n")
        self.forge.history.setdefault(branch, []).append(
            {"number": number, "state": "open", "source": branch, "sourceRevision": tip,
             "sourceRepo": source_repo, "author": author,
             "url": f"https://local.test/acme/infra/pull/{number}"}
        )
        return tip

    def run_switch(self, **changed) -> dict:
        return self.broker.automerge_switch_run(switch_request(**changed))["switch"]

    def refused(self, **changed) -> WorkspaceError:
        with self.assertRaises(WorkspaceError) as caught:
            self.run_switch(**changed)
        return caught.exception


class SwitchBranchFormTest(unittest.TestCase):
    """The broker's form of a switch branch is the form of `automerge_switch.py`."""

    def test_the_form_is_the_scripts_form(self):
        self.assertEqual(automerge_switch.BRANCH_PREFIX, vcs_broker.SWITCH_BRANCH_PREFIX)
        self.assertTrue(vcs_broker.SWITCH_BRANCH_PREFIX.startswith(vcs_broker.AGENT_BRANCH_PREFIX))
        self.assertEqual(automerge_switch_proposal.BRANCH, vcs_broker.SWITCH_BRANCH_HEAD + "{stamp}")
        self.assertEqual({automerge_switch.ON, automerge_switch.OFF}, set(vcs_broker.SWITCH_OPPOSITE_STATE))
        made = automerge_switch._branch("on", SWITCH_KIND, "dev", 0)
        names = (
            made,
            switch_branch("on"),
            switch_branch("off"),
            switch_branch("on", "dev-eu"),
            switch_branch("on", kind="other"),
            switch_branch("on", stamp="2026111100000"),
            switch_branch("on", stamp="202611110000000"),
            switch_branch("on", stamp="2026111100000x"),
            switch_branch("on") + "/more",
            "x" + switch_branch("on"),
            switch_branch("on") + "\n",
            "platform-agent/automerge-switch-on-no-pdb-dev-",
            "platform-agent/automerge-switch-on-noXpdb-dev-" + SWITCH_STAMP,
            "platform-agent/remediate-stockout-web",
            "",
        )
        for name in names:
            for state, kind, environment in (
                ("on", SWITCH_KIND, "dev"), ("off", SWITCH_KIND, "dev"), ("on", SWITCH_KIND, "dev-eu"),
                ("on", "other", "dev"), ("on", "no.pdb", "dev"),
            ):
                with self.subTest(name=name, state=state, kind=kind, environment=environment):
                    self.assertEqual(
                        automerge_switch._is_switch_branch(name, state, kind, environment),
                        vcs_broker.is_switch_branch(name, state, kind, environment),
                    )
        self.assertTrue(vcs_broker.is_switch_branch(made, "on", SWITCH_KIND, "dev"))
        self.assertTrue(vcs_broker.is_switch_branch(switch_branch("off"), "off", SWITCH_KIND, "dev"))

    def test_no_known_kind_is_another_known_kind_with_a_hyphen_and_more_text(self):
        # The name holds `<kind>-<environment>`. With a kind `a` and a kind `a-b`, the
        # name for `a` and the environment `b-c` is also the name for `a-b` and `c`.
        kinds = sorted(automation_rules.KNOWN_FIX_TYPES)
        self.assertEqual([], [(short, long) for short in kinds for long in kinds if long.startswith(short + "-")])

    def test_a_branch_of_dev_eu_is_no_branch_of_dev(self):
        self.assertFalse(vcs_broker.is_switch_branch(switch_branch("on", "dev-eu"), "on", SWITCH_KIND, "dev"))
        self.assertTrue(vcs_broker.is_switch_branch(switch_branch("on", "dev-eu"), "on", SWITCH_KIND, "dev-eu"))

    def test_a_stamp_is_14_ascii_digits(self):
        # The script writes its stamp with strftime, in ASCII digits. `\d` also takes other digits.
        arabic_indic_two = "٢"
        self.assertTrue(arabic_indic_two.isdigit())
        stamp = arabic_indic_two * 14
        self.assertFalse(vcs_broker.is_switch_branch(switch_branch("on", stamp=stamp), "on", SWITCH_KIND, "dev"))

    def test_the_environment_form_is_the_rules_files_form(self):
        self.assertEqual(automation_rules._ENV_RE.pattern, vcs_broker.SWITCH_ENVIRONMENT_RE.pattern)
        self.assertEqual(automation_rules._ENV_RE.flags, vcs_broker.SWITCH_ENVIRONMENT_RE.flags)


class SwitchRunRequestTest(SwitchRunCase):
    """A switch run takes only repo, kind, environment and state."""

    def assert_refused_with_no_call(self, payload) -> None:
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.automerge_switch_run(payload)
        self.assertEqual(
            (400, vcs_broker.SWITCH_RUN_REQUEST_CODE), (caught.exception.status, caught.exception.fields.get("code"))
        )
        self.assertEqual(([], [], []), (self.forge.listed, self.forge.writes, self.refreshed))

    def test_a_field_more_is_refused_before_a_forge_call(self):
        self.pending(switch_branch("off"), 7)
        for field, value in (
            ("branch", switch_branch("off")), ("number", 7), ("revision", "a" * 40), ("source", switch_branch("off")),
            ("repository", SWITCH_REPOSITORY),
        ):
            with self.subTest(field=field):
                self.assert_refused_with_no_call(switch_request(**{field: value}))

    def test_each_missing_field_is_refused(self):
        for field in vcs_broker.SWITCH_RUN_FIELD_NAMES:
            with self.subTest(field=field):
                request = switch_request()
                del request[field]
                self.assert_refused_with_no_call(request)
        for body in ({}, None, [], "on"):
            with self.subTest(body=body):
                self.assert_refused_with_no_call(body)

    def test_a_value_that_is_no_text_is_refused(self):
        for field in vcs_broker.SWITCH_RUN_FIELD_NAMES:
            for value in (7, None, True, ["dev"], {"name": "dev"}):
                with self.subTest(field=field, value=value):
                    self.assert_refused_with_no_call(switch_request(**{field: value}))

    def test_an_unknown_kind_state_or_environment_form_is_refused(self):
        self.assertIn(SWITCH_KIND, automation_rules.KNOWN_FIX_TYPES)
        for field, value in (
            ("kind", "other"), ("kind", ""), ("kind", "*"), ("kind", "no-pdb-dev"),
            ("state", "ON"), ("state", ""), ("state", "enabled"), ("state", "on "),
            ("environment", "Dev"), ("environment", ""), ("environment", "dev eu"), ("environment", "dev/eu"),
            ("environment", "dev\n"), ("environment", "x" * 64), ("environment", "*"),
            ("repo", ""), ("repo", " "),
        ):
            with self.subTest(field=field, value=value):
                self.assert_refused_with_no_call(switch_request(**{field: value}))

    def test_a_refusal_repeats_no_value_of_the_request(self):
        for changed in (
            {"extra": "marker"}, {"marker": "x"}, {"repo": 7, "kind": "marker"}, {"kind": "marker"},
            {"environment": "Marker"}, {"state": "marker"},
        ):
            with self.subTest(changed=changed), self.assertRaises(WorkspaceError) as caught:
                self.broker.automerge_switch_run(switch_request(**changed))
            self.assertNotIn("marker", str(caught.exception).lower())

    def test_the_operation_is_no_verb_of_the_route_table(self):
        self.assertNotIn(self.broker.automerge_switch_run, list(route_table(self.broker).values()))
        for verbs in (
            set(route_table(self.broker)), vcs_broker.VCS_VERBS, vcs_broker.WRITE_VERBS, vcs_broker.PROPOSE_VERBS,
            set(BROKER_VERBS), set(COLLABORATION_VERBS),
        ):
            self.assertEqual([], sorted(verb for verb in verbs if "switch" in verb))


class SwitchRunTest(SwitchRunCase):
    """What a switch run closes and deletes, and what it never does."""

    def test_one_pending_proposal_is_closed_and_then_its_branch_is_deleted(self):
        branch = switch_branch("off")
        tip = self.pending(branch, 7)
        with mock.patch.object(self.broker, "branch_delete", wraps=self.broker.branch_delete) as delete:
            answer = self.broker.automerge_switch_run(switch_request(state="on"))
        self.assertEqual([("proposal-close", 7), ("push", f":refs/heads/{branch}")], self.forge.writes)
        delete.assert_called_once_with({"repository": SWITCH_REPOSITORY, "branch": branch, "revision": tip})
        self.assertFalse(self.exists(branch))
        self.assertEqual(
            {
                "state": "on", "kind": SWITCH_KIND, "environment": "dev",
                "closed": [
                    {"number": 7, "url": "https://local.test/acme/infra/pull/7", "branch": branch, "branchDeleted": True}
                ],
                "skipped": [],
            },
            answer["switch"],
        )
        self.assertEqual(("local", "acme/infra"), (answer["forge"], answer["repo"]))
        self.assertEqual({"state": "open", "limit": providers.MAX_PAGE_SIZE, "page": 1}, self.forge.listed[0])

    def test_the_state_off_closes_the_pending_proposal_of_the_state_on(self):
        self.pending(switch_branch("on"), 7)
        self.assertEqual([7], [entry["number"] for entry in self.run_switch(state="off")["closed"]])
        self.assertFalse(self.exists(switch_branch("on")))

    def test_only_a_switch_branch_of_the_opposite_state_is_closed_or_deleted(self):
        others = (
            "platform-agent/remediate-stockout-web",
            switch_branch("on"),
            switch_branch("off", kind="other"),
            switch_branch("off", "dev-eu"),
            switch_branch("off", "de"),
            switch_branch("off", stamp="2026111100000"),
            switch_branch("off", stamp="202611110000000"),
            switch_branch("off") + "-x",
            "platform-agent/automerge-switch-off-no-pdb-dev",
            "feature/automerge-switch-off-no-pdb-dev-" + SWITCH_STAMP,
        )
        for number, branch in enumerate(others, start=1):
            self.pending(branch, number)
        self.assertEqual({"closed": [], "skipped": []}, {key: self.run_switch(state="on")[key] for key in ("closed", "skipped")})
        self.assertEqual([], self.forge.writes)
        for branch in others:
            self.assertTrue(self.exists(branch), branch)
        # The control: with the one right branch beside them, that one alone goes.
        self.pending(switch_branch("off"), 99)
        self.assertEqual([99], [entry["number"] for entry in self.run_switch(state="on")["closed"]])
        self.assertEqual(
            [("proposal-close", 99), ("push", f":refs/heads/{switch_branch('off')}")], self.forge.writes
        )
        for branch in others:
            self.assertTrue(self.exists(branch), branch)

    def test_two_pending_proposals_are_closed_in_the_order_of_their_number(self):
        later, earlier = switch_branch("off", stamp="20261111000002"), switch_branch("off", stamp="20261111000001")
        self.pending(later, 12)
        self.pending(earlier, 5)
        closed = self.run_switch(state="on")["closed"]
        self.assertEqual([(5, earlier, True), (12, later, True)], [(e["number"], e["branch"], e["branchDeleted"]) for e in closed])
        self.assertEqual(
            [
                ("proposal-close", 5), ("push", f":refs/heads/{earlier}"),
                ("proposal-close", 12), ("push", f":refs/heads/{later}"),
            ],
            self.forge.writes,
        )

    def test_no_pending_proposal_is_a_good_answer_and_the_run_is_safe_to_ask_again(self):
        self.assertEqual(([], []), (self.run_switch()["closed"], self.run_switch()["skipped"]))
        self.pending(switch_branch("off"), 7)
        self.assertEqual([7], [entry["number"] for entry in self.run_switch()["closed"]])
        writes = list(self.forge.writes)
        self.assertEqual(([], []), (self.run_switch()["closed"], self.run_switch()["skipped"]))
        self.assertEqual(writes, self.forge.writes)

    def test_a_delete_that_is_refused_keeps_the_branch_and_the_run_is_still_good(self):
        branch = switch_branch("off")
        self.pending(branch, 7)
        moved = self.push_branch(branch, "moved after the listing\n")
        closed = self.run_switch()["closed"]
        self.assertEqual(
            [{"number": 7, "url": "https://local.test/acme/infra/pull/7", "branch": branch,
              "branchDeleted": False, "branchKept": "BRANCH_MOVED"}],
            closed,
        )
        self.assertEqual([("proposal-close", 7)], self.forge.writes)
        self.assertEqual(moved, RepositoryVerbTest.remote_tip(self, branch))

    def test_a_refusal_of_the_delete_with_no_code_is_named_by_its_status(self):
        branch = switch_branch("off")
        self.pending(branch, 7)
        self.forge.history[branch][0]["sourceRevision"] = ""
        closed = self.run_switch()["closed"]
        self.assertEqual((False, "400"), (closed[0]["branchDeleted"], closed[0]["branchKept"]))
        self.assertTrue(self.exists(branch))

    def test_a_git_failure_of_the_delete_keeps_the_branch_and_the_run_goes_on(self):
        first, second = switch_branch("off", stamp="20261111000001"), switch_branch("off", stamp="20261111000002")
        self.pending(first, 5)
        self.pending(second, 12)
        leaked = "ghs_" + "q" * 36
        recording = self.broker._git_runner

        def failing(argv, cwd, check=True, config=(), **kwargs):
            if "push" in argv and argv[-1].endswith(first):
                self.forge.writes.append(("push", argv[-1]))
                stderr = f"fatal: unable to access 'https://x-access-token:{leaked}@forge.example/acme/infra/': error 500\n"
                return subprocess.CompletedProcess(argv, 1, "", stderr)
            return recording(argv, cwd, check, config, **kwargs)

        self.broker._git_runner = failing
        with self.assertLogs(vcs_broker.LOGGER, level="WARNING") as logs:
            answer = self.broker.automerge_switch_run(switch_request())
        self.assertEqual(
            [
                {"number": 5, "url": "https://local.test/acme/infra/pull/5", "branch": first,
                 "branchDeleted": False, "branchKept": vcs_broker.SWITCH_BRANCH_KEPT_GIT_FAILED},
                {"number": 12, "url": "https://local.test/acme/infra/pull/12", "branch": second, "branchDeleted": True},
            ],
            answer["switch"]["closed"],
        )
        self.assertEqual("GIT_FAILED", vcs_broker.SWITCH_BRANCH_KEPT_GIT_FAILED)
        self.assertEqual(
            [
                ("proposal-close", 5), ("push", f":refs/heads/{first}"),
                ("proposal-close", 12), ("push", f":refs/heads/{second}"),
            ],
            self.forge.writes,
        )
        self.assertEqual((True, False), (self.exists(first), self.exists(second)))
        self.assertEqual(
            ["WARNING:credential-proxy.vcs:switch run kept a branch, git failed on its delete rc=1 repo=acme/infra number=5"],
            logs.output,
        )
        for text in (json.dumps(answer), "\n".join(logs.output)):
            for word in (leaked, "x-access-token", "forge.example", "unable to access"):
                self.assertNotIn(word, text)

    def test_each_close_is_logged_at_once_so_a_run_that_fails_later_leaves_its_record(self):
        first, second = switch_branch("off", stamp="20261111000001"), switch_branch("off", stamp="20261111000002")
        self.pending(first, 5)
        self.pending(second, 12)
        close = self.forge.proposal_close

        def second_fails(api, repo, payload):
            if payload.get("number") == 12:
                raise WorkspaceError("the forge answered 502", status=502, code="FORGE_CALL_FAILED")
            return close(api, repo, payload)

        self.forge.proposal_close = second_fails
        with self.assertLogs(vcs_broker.LOGGER, level="INFO") as logs:
            self.assertEqual(502, self.refused().status)
        self.assertEqual(
            [f"INFO:credential-proxy.vcs:switch run closed repo=acme/infra number=5 branch={first} branchDeleted=True branchKept="],
            logs.output,
        )
        self.assertEqual([("proposal-close", 5), ("push", f":refs/heads/{first}")], self.forge.writes)

    def test_the_line_of_a_close_names_the_code_of_a_kept_branch(self):
        branch = switch_branch("off")
        self.pending(branch, 7)
        self.push_branch(branch, "moved after the listing\n")
        with self.assertLogs(vcs_broker.LOGGER, level="INFO") as logs:
            self.run_switch()
        self.assertEqual(
            [f"INFO:credential-proxy.vcs:switch run closed repo=acme/infra number=7 branch={branch} branchDeleted=False branchKept=BRANCH_MOVED"],
            logs.output,
        )

    def test_a_proposal_that_two_pages_list_is_closed_one_time(self):
        branch = switch_branch("off")
        self.pending(branch, 7)
        listed = self.forge.proposal_list

        def moving(api, repo, payload):
            if payload.get("source") is not None or payload.get("target") is not None:
                return listed(api, repo, payload)
            item = dict(self.forge.history[branch][0])
            self.forge.listed.append(dict(payload))
            if item["state"] != "open":
                return {"proposals": [], "truncated": False}
            filler = {"number": 900, "state": "open", "source": "feature/filler", "sourceRepo": "acme/infra"}
            # The list moved between the two pages: the second page repeats an item of the first.
            return {"proposals": [filler, item], "truncated": payload["page"] == 1}

        self.forge.proposal_list = moving
        answer = self.run_switch()
        self.assertEqual([1, 2], [asked["page"] for asked in self.forge.listed if "page" in asked])
        self.assertEqual([7], [entry["number"] for entry in answer["closed"]])
        self.assertEqual([("proposal-close", 7), ("push", f":refs/heads/{branch}")], self.forge.writes)

    def test_a_close_that_fails_is_raised_and_no_branch_is_deleted(self):
        branch = switch_branch("off")
        self.pending(branch, 7)

        def refuse(api, repo, payload):
            raise WorkspaceError("no such proposal", status=404, code="NOT_FOUND")

        self.forge.proposal_close = refuse
        self.assertEqual(404, self.refused().status)
        self.assertEqual([], self.forge.writes)
        self.assertTrue(self.exists(branch))

    def test_the_open_proposals_are_read_page_by_page(self):
        for number in range(1, providers.MAX_PAGE_SIZE + 1):
            self.forge.history.setdefault("feature/filler", []).append(
                {"number": number, "state": "open", "source": "feature/filler", "sourceRepo": "acme/infra"}
            )
        self.pending(switch_branch("off"), 500)
        self.assertEqual([500], [entry["number"] for entry in self.run_switch()["closed"]])
        self.assertEqual([1, 2], [asked["page"] for asked in self.forge.listed if "page" in asked])

    def test_a_list_longer_than_the_page_bound_is_refused_before_a_write(self):
        self.pending(switch_branch("off"), 7)
        whole = self.forge.proposal_list

        def never_whole(api, repo, payload):
            return {**whole(api, repo, payload), "truncated": True}

        self.forge.proposal_list = never_whole
        refusal = self.refused()
        self.assertEqual(
            (409, vcs_broker.SWITCH_RUN_LIST_INCOMPLETE_CODE), (refusal.status, refusal.fields.get("code"))
        )
        self.assertEqual(list(range(1, vcs_broker.SWITCH_RUN_MAX_PAGES + 1)), [asked["page"] for asked in self.forge.listed])
        self.assertEqual([], self.forge.writes)
        self.assertTrue(self.exists(switch_branch("off")))

    def test_a_forge_that_cannot_list_or_close_is_refused_before_a_write(self):
        self.pending(switch_branch("off"), 7)
        for verbs in ((), ("proposal-list",), ("proposal-close",)):
            with self.subTest(verbs=verbs):
                self.forge.verbs = verbs
                self.forge.listed.clear()
                self.assertEqual("FORGE_UNSUPPORTED", self.refused().fields.get("code"))
                self.assertEqual(([], []), (self.forge.listed, self.forge.writes))
        self.assertTrue(self.exists(switch_branch("off")))


class SwitchRunOwnershipBarTest(SwitchRunCase):
    """The bar of a switch run: it closes only the install's own proposal (`_switch_proposal_not_ours`)."""

    def assert_skipped(self, reason: str) -> None:
        branch = switch_branch("off")
        answer = self.run_switch()
        self.assertEqual(
            ([], [{"number": 7, "url": "https://local.test/acme/infra/pull/7", "branch": branch, "reason": reason}]),
            (answer["closed"], answer["skipped"]),
        )
        self.assertEqual([], self.forge.writes)
        self.assertTrue(self.exists(branch))

    def test_a_proposal_from_a_fork_is_skipped_and_nothing_is_written(self):
        self.pending(switch_branch("off"), 7, source_repo="stranger/infra")
        self.assert_skipped(vcs_broker.SWITCH_SKIPPED_FORK)

    def test_a_proposal_of_another_author_is_skipped_and_nothing_is_written(self):
        self.pending(switch_branch("off"), 7, author="a-maintainer")
        self.broker._transport = lambda _forge, _repo: SelfAware("kube-agents[bot]")
        self.assert_skipped(vcs_broker.SWITCH_SKIPPED_AUTHOR)

    def test_the_installs_own_proposal_passes_whatever_the_bot_marking(self):
        self.pending(switch_branch("off"), 7, author="kube-agents")
        self.broker._transport = lambda _forge, _repo: SelfAware("kube-agents[bot]")
        self.assertEqual([7], [entry["number"] for entry in self.run_switch()["closed"]])
        self.assertFalse(self.exists(switch_branch("off")))

    def test_an_empty_login_leaves_the_same_repository_rule_as_the_bar(self):
        self.pending(switch_branch("off"), 7, author="a-maintainer")
        self.pending(switch_branch("off", stamp="20261111000001"), 8, author="a-maintainer", source_repo="stranger/infra")
        self.broker._transport = lambda _forge, _repo: Nameless()
        answer = self.run_switch()
        self.assertEqual([7], [entry["number"] for entry in answer["closed"]])
        self.assertEqual([(8, vcs_broker.SWITCH_SKIPPED_FORK)], [(e["number"], e["reason"]) for e in answer["skipped"]])

    def test_a_login_lookup_that_failed_is_raised_before_a_write(self):
        class Throttled:
            def whoami(self) -> str:
                raise WorkspaceError("the forge answered 503", status=503, code="FORGE_BUSY")

        # A proposal of another account: read with an empty login, it would be closed.
        self.pending(switch_branch("off"), 7, author="a-maintainer")
        for transport in (LookupFailed(), Throttled()):
            with self.subTest(transport=type(transport).__name__):
                self.broker._transport = lambda _forge, _repo: transport
                refusal = self.refused()
                self.assertEqual((502, "FORGE_CALL_FAILED"), (refusal.status, refusal.fields.get("code")))
                self.assertIn("nothing was closed", str(refusal))
                self.assertEqual([], self.forge.writes)
        self.assertTrue(self.exists(switch_branch("off")))

    def test_a_run_asks_for_the_login_one_time_and_only_for_a_proposal_of_this_repository(self):
        class Counting(SelfAware):
            asked = 0

            def whoami(self) -> str:
                Counting.asked += 1
                return self.login

        self.broker._transport = lambda _forge, _repo: Counting("kube-agents[bot]")
        for number in (1, 2, 3):
            self.pending(switch_branch("off", stamp=f"2026111100000{number}"), number, source_repo="stranger/infra")
        self.assertEqual([1, 2, 3], [entry["number"] for entry in self.run_switch()["skipped"]])
        self.assertEqual(0, Counting.asked, "a run whose proposals are all from forks asked for the login")
        for number in (4, 5, 6):
            self.pending(switch_branch("off", stamp=f"2026111100000{number}"), number, author="a-maintainer")
        # Another account's, so that the run closes nothing: a delete asks for the login itself.
        answer = self.run_switch()
        self.assertEqual(([], []), (answer["closed"], self.forge.writes))
        self.assertEqual(
            [(4, vcs_broker.SWITCH_SKIPPED_AUTHOR), (5, vcs_broker.SWITCH_SKIPPED_AUTHOR), (6, vcs_broker.SWITCH_SKIPPED_AUTHOR)],
            [(entry["number"], entry["reason"]) for entry in answer["skipped"] if entry["number"] > 3],
        )
        self.assertEqual(1, Counting.asked, "three proposals of this repository made more than one login lookup")

    def test_a_forge_that_must_name_itself_and_cannot_is_refused_with_its_own_code(self):
        self.pending(switch_branch("off"), 7)
        self.forge.identity_required = True
        self.broker._transport = lambda _forge, _repo: Nameless()
        self.assertEqual("FORGE_IDENTITY_UNKNOWN", self.refused().fields.get("code"))
        self.assertEqual([], self.forge.writes)


class CapabilitiesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.broker = VcsBroker(Path(self.tmp.name) / "scratch", git_runner=git_runner)

    def test_a_served_forge_lists_every_verb(self):
        answer = self.broker.capabilities({"repository": "acme/infra"})
        self.assertEqual(answer["forge"], self.broker.registry.default.name)
        self.assertEqual(answer["proposalNoun"], "pull request")
        self.assertEqual(
            sorted(answer["verbs"]), sorted({*BROKER_VERBS, *COLLABORATION_VERBS} - LIBRARY_VERBS)
        )
        self.assertEqual(answer["missing"], [])

    def test_gitlab_answers_with_its_own_noun_and_its_gaps(self):
        answer = self.broker.capabilities({"repository": "https://gitlab.com/a/b"})
        self.assertEqual(answer["forge"], "gitlab")
        self.assertEqual(answer["proposalNoun"], "merge request")
        self.assertEqual(answer["verbs"], [])
        self.assertTrue(answer["missing"])

    def test_an_unknown_host_answers_rather_than_raising(self):
        # Discovery is the one verb that must not fail on an unserved host: a
        # caller asking "can you do this" deserves "no, because", not a 501.
        answer = self.broker.capabilities({"repository": "https://git.example/a/b"})
        self.assertIsNone(answer["forge"])
        self.assertEqual(answer["verbs"], [])
        self.assertIn("not a forge this install serves", answer["missing"][0])

    def test_a_forge_that_cannot_list_proposals_does_not_offer_branch_delete(self):
        # The broker refuses the delete there, so it is not advertised.
        verbs = LocalForge(Path(self.tmp.name), []).capabilities("acme/infra")["verbs"]
        self.assertIn("branch-view", verbs)
        self.assertNotIn("branch-delete", verbs)
        listing = HistoryLocalForge(Path(self.tmp.name), []).capabilities("acme/infra")
        self.assertIn("branch-delete", listing["verbs"])

    def test_capabilities_spends_no_credential(self):
        minted = []
        broker = VcsBroker(
            Path(self.tmp.name) / "s2",
            git_runner=git_runner,
            refresh=lambda provider, repo: minted.append((provider, repo)),
        )
        broker.capabilities({"repository": "acme/infra"})
        self.assertEqual(minted, [])

    def test_capabilities_names_the_pinned_base_of_that_repository_only(self):
        self.broker.pinned_bases = {
            ("github.com", "acme/infra"): "gitops-base",
            ("github.com", "acme/apps"): "release",
        }
        for repository, expected in (
            ("acme/infra", "gitops-base"),
            ("https://github.com/ACME/infra", "gitops-base"),
            # Another of the forge's own hosts is the same repository.
            ("https://www.github.com/acme/infra", "gitops-base"),
            ("acme/apps", "release"),
            ("acme/other", None),
            ("https://git.example/acme/infra", None),
            ("https://gitlab.com/acme/infra", None),
        ):
            with self.subTest(repository=repository):
                answer = self.broker.capabilities({"repository": repository})
                self.assertIn("baseBranch", answer)
                self.assertEqual(answer["baseBranch"], expected)

    def test_capabilities_names_no_base_when_nothing_is_pinned(self):
        # `base_branch` alone is the older, protection-only setting.
        for branch in ("", "gitops-base"):
            with self.subTest(branch=branch):
                self.broker.base_branch = branch
                self.broker.pinned_bases = {}
                answer = self.broker.capabilities({"repository": "acme/infra"})
                self.assertIsNone(answer["baseBranch"])


# ---------------------------------------------------------------------------
# the collaboration verbs
# ---------------------------------------------------------------------------


class CollaborationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.minted: list[str] = []

    def broker(self, *answers) -> tuple[VcsBroker, Recorder]:
        recorder = Recorder(list(answers))
        return (
            VcsBroker(
                Path(self.tmp.name) / "scratch",
                git_runner=git_runner,
                cli_runner=recorder,
                refresh=lambda provider, repo: self.minted.append((provider, repo)),
            ),
            recorder,
        )

    def test_every_forge_call_is_counted_by_the_budget_and_a_held_one_is_not_sent(self):
        budget = forge_budget.ForgeBudget()
        recorder = Recorder([{"number": 3, "state": "open"}])
        broker = VcsBroker(Path(self.tmp.name) / "scratch", git_runner=git_runner, cli_runner=recorder, budget=budget)
        broker.proposal_view({"repository": "acme/infra", "number": 3})
        self.assertEqual({(1, "github"): len(recorder.calls)}, budget.calls())
        sent = len(recorder.calls)
        # The owner's quota is at its reserve: a job that names itself waits, and nothing is sent.
        budget.observe(
            forge_budget.QuotaKey("github.com", "acme"), "github",
            SimpleNamespace(limit=5000, remaining=500, reset_at=time.time() + 600),
        )
        with budget.named("readings-sweep"), self.assertRaises(vcs_broker.WorkspaceError) as caught:
            broker.proposal_view({"repository": "acme/infra", "number": 3})
        self.assertTrue(forge_budget.held_by_broker(caught.exception))
        self.assertEqual(sent, len(recorder.calls))
        # With no budget the transport is the bare one, as before.
        bare = VcsBroker(Path(self.tmp.name) / "scratch-bare", git_runner=git_runner, cli_runner=Recorder([]))
        self.assertNotIsInstance(bare._transport(*bare.registry.resolve("acme/infra")), forge_budget.MeteredTransport)

    def test_the_github_request_path_reports_its_quota_to_the_budget(self):
        # `gh api --include` prints the answer's head before the body; the
        # caller gets the body, and the budget the quota the head reported.
        reset = int(time.time()) + 600
        head = (
            "HTTP/2.0 200 OK\n"
            f"X-Ratelimit-Limit: 5000\r\nX-Ratelimit-Remaining: 4321\r\nX-Ratelimit-Reset: {reset}\r\n"
            "X-Ratelimit-Resource: core\r\n\r\n"
        )
        budget = forge_budget.ForgeBudget()
        recorder = Recorder([head + json.dumps({"number": 3, "state": "open"})])
        broker = VcsBroker(Path(self.tmp.name) / "scratch", git_runner=git_runner, cli_runner=recorder, budget=budget)
        plain = VcsBroker(
            Path(self.tmp.name) / "scratch-plain", git_runner=git_runner,
            cli_runner=Recorder([{"number": 3, "state": "open"}]),
        )
        request = {"repository": "acme/infra", "number": 3}
        self.assertEqual(plain.proposal_view(request), broker.proposal_view(request))
        self.assertEqual("--include", recorder.calls[0][-1])
        self.assertEqual({("github", "core"): (5000, 4321)}, budget.quotas())

    def _claim_node(self, **overrides):
        created = datetime.now(timezone.utc) - timedelta(seconds=60)
        node = {
            "number": 7,
            "title": "Bump replicas",
            "state": "open",
            "user": {"login": "kube-agents[bot]"},
            "head": {"ref": "platform-agent/bump"},
            "base": {"ref": "main"},
            "html_url": "https://github.com/acme/infra/pull/7",
            "created_at": created.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        node.update(overrides)
        return node

    CLAIM_STATUS = subprocess.CompletedProcess(
        ["gh"], 0, "", "github.com\n  ✓ Logged in to github.com account kube-agents[bot] (keyring)\n"
    )
    CLAIM = {"repository": "acme/infra", "url": "https://github.com/acme/infra/pull/7", "number": 7}

    def test_proposal_claim_confirms_an_open_recent_proposal_of_its_own(self):
        broker, recorder = self.broker(self.CLAIM_STATUS, self._claim_node())
        answer = broker.proposal_claim(dict(self.CLAIM))
        self.assertEqual(
            {
                "url": "https://github.com/acme/infra/pull/7",
                "number": 7,
                "title": "Bump replicas",
                "state": "open",
                "draft": False,
            },
            answer,
        )
        self.assertEqual(recorder.calls[0][1:3], ["auth", "status"])
        self.assertEqual(recorder.path, "repos/acme/infra/pulls/7")
        self.assertIn("proposal-claim", vcs_broker.VCS_VERBS)
        self.assertNotIn("proposal-claim", vcs_broker.WRITE_VERBS)

    def test_proposal_claim_confirms_a_proposal_already_merged(self):
        # A repository's auto-merge workflow can merge the fix before the hook
        # presents the token; refusing it left the fix without a post-merge
        # record (#6947).
        merged = (datetime.now(timezone.utc) - timedelta(seconds=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
        broker, _ = self.broker(self.CLAIM_STATUS, self._claim_node(state="closed", merged_at=merged))
        answer = broker.proposal_claim(dict(self.CLAIM))
        self.assertEqual(
            {
                "url": "https://github.com/acme/infra/pull/7",
                "number": 7,
                "title": "Bump replicas",
                "state": "merged",
                "draft": False,
            },
            answer,
        )

    def test_proposal_claim_says_when_the_forge_holds_the_proposal_as_a_draft(self):
        broker, _ = self.broker(self.CLAIM_STATUS, self._claim_node(draft=True))
        self.assertIs(broker.proposal_claim(dict(self.CLAIM))["draft"], True)

    def test_write_mode_reads_the_two_tier_values_and_fails_closed(self):
        env = vcs_broker.WRITE_MODE_ENV
        self.assertEqual("KUBEAGENTS_WRITE_MODE", env)
        for raw, mode in (
            (None, "propose"), ("", "propose"), ("  ", "propose"), ("propose", "propose"),
            ("NONE", "none"), (" none\n", "none"), ("off", "none"), ("read-only", "none"),
        ):
            with self.subTest(raw=raw):
                environ = {} if raw is None else {env: raw}
                self.assertEqual(mode, vcs_broker.write_mode(environ)[0])

    def test_capabilities_reports_the_write_mode_for_a_served_and_an_unserved_host(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        broker = vcs_broker.VcsBroker(
            Path(scratch.name), git_runner=lambda *a, **k: None, refresh=lambda provider, repo: None
        )
        for repository in ("acme/infra", "https://git.example.invalid/a/b"):
            with self.subTest(repository=repository):
                with mock.patch.dict(os.environ, {vcs_broker.WRITE_MODE_ENV: "none"}):
                    self.assertEqual("none", broker.capabilities({"repository": repository})["writeMode"])
                with mock.patch.dict(os.environ, {vcs_broker.WRITE_MODE_ENV: ""}):
                    self.assertEqual("propose", broker.capabilities({"repository": repository})["writeMode"])

    def test_capabilities_says_why_a_misspelt_write_mode_reads_none(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        broker = vcs_broker.VcsBroker(
            Path(scratch.name), git_runner=lambda *a, **k: None, refresh=lambda provider, repo: None
        )
        for repository in ("acme/infra", "https://git.example.invalid/a/b"):
            with self.subTest(repository=repository):
                with mock.patch.dict(os.environ, {vcs_broker.WRITE_MODE_ENV: "read-only"}):
                    answer = broker.capabilities({"repository": repository})
                self.assertEqual("none", answer["writeMode"])
                self.assertIn("neither none nor propose", answer["writeModeDetail"])
                for value in ("none", "propose", ""):
                    with mock.patch.dict(os.environ, {vcs_broker.WRITE_MODE_ENV: value}):
                        self.assertNotIn("writeModeDetail", broker.capabilities({"repository": repository}))

    def _dial(self, **extra):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.addCleanup(setattr, vcs_broker, "_dial_level", None)
        self.addCleanup(setattr, vcs_broker, "_dial_reported", False)
        vcs_broker._dial_level = None
        vcs_broker._dial_reported = False
        patcher = mock.patch.object(vcs_broker, "DIAL_STATE_FILE", str(Path(scratch.name) / "dial"))
        patcher.start()
        self.addCleanup(patcher.stop)
        return {vcs_broker.DIAL_ENV: "on", **extra}

    def test_the_dial_is_no_source_while_its_switch_is_off(self):
        environ = self._dial()
        vcs_broker.set_dial_level("explain")
        for value in ("off", "", "true"):
            with self.subTest(value=value):
                off = {**environ, vcs_broker.DIAL_ENV: value}
                self.assertIsNone(vcs_broker.dial_level(off))
                self.assertEqual("propose", vcs_broker.write_mode(off)[0])

    def test_the_dial_fails_closed_until_a_level_is_set(self):
        environ = self._dial()
        self.assertEqual("explain", vcs_broker.dial_level(environ))
        self.assertEqual(("none", vcs_broker.WRITE_MODE_DIAL_RAW), vcs_broker.write_mode(environ))
        detail = vcs_broker.write_mode_detail(vcs_broker.write_mode(environ)[1])
        self.assertIn("autonomy dial is at Explain", detail, "the refusal names the dial, not the env")
        self.assertNotIn("neither", detail)

    def test_an_env_spelt_like_the_dial_marker_is_still_a_misspelt_env(self):
        environ = {vcs_broker.WRITE_MODE_ENV: "dial:explain", vcs_broker.DIAL_ENV: "off"}
        mode, raw = vcs_broker.write_mode(environ)
        self.assertEqual("none", mode)
        self.assertNotEqual(vcs_broker.WRITE_MODE_DIAL_RAW, raw)
        detail = vcs_broker.write_mode_detail(raw)
        self.assertIn("neither none nor propose", detail)
        self.assertNotIn("autonomy dial", detail)

    def test_each_dial_level_applies_at_once_and_only_restricts(self):
        environ = self._dial()
        for level, mode in (("explain", "none"), ("propose", "propose"), ("automerge", "propose")):
            with self.subTest(level=level):
                vcs_broker.set_dial_level(level)
                self.assertEqual(mode, vcs_broker.write_mode(environ)[0])
                # The env's none wins over any level.
                self.assertEqual("none", vcs_broker.write_mode({**environ, vcs_broker.WRITE_MODE_ENV: "none"})[0])

    def test_capabilities_reports_the_dial_restriction(self):
        environ = self._dial()
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        broker = vcs_broker.VcsBroker(
            Path(scratch.name), git_runner=lambda *a, **k: None, refresh=lambda provider, repo: None
        )
        with mock.patch.dict(os.environ, environ):
            vcs_broker.set_dial_level("explain")
            self.assertEqual("none", broker.capabilities({"repository": "acme/infra"})["writeMode"])
            vcs_broker.set_dial_level("propose")
            self.assertEqual("propose", broker.capabilities({"repository": "acme/infra"})["writeMode"])

    def test_a_restarted_broker_reads_the_stored_level(self):
        environ = self._dial()
        vcs_broker.set_dial_level("automerge")
        vcs_broker._dial_level = None
        self.assertEqual("automerge", vcs_broker.dial_level(environ))
        Path(vcs_broker.DIAL_STATE_FILE).write_text("yolo\n")
        self.assertEqual("explain", vcs_broker.dial_level(environ))
        Path(vcs_broker.DIAL_STATE_FILE).write_bytes(b"\xff\xfeautomerge")
        self.assertEqual("explain", vcs_broker.dial_level(environ), "undecodable bytes fail closed")
        self.assertEqual("none", vcs_broker.write_mode(environ)[0])

    def test_a_set_level_is_told_apart_from_none_set(self):
        environ = self._dial()
        self.assertFalse(vcs_broker.dial_reported())
        vcs_broker.set_dial_level("explain")
        self.assertTrue(vcs_broker.dial_reported())

    def test_the_auto_merge_label_is_refused_below_auto_merge(self):
        environ = self._dial()
        adding = (
            {"labels": ["kube-agents:auto-merge"]}, {"labelsAdd": [" KUBE-AGENTS:Auto-Merge "]},
            {"labels": "kube-agents:auto-merge"},
            # The GitLab adapter joins the list with commas, so one element can carry two labels.
            {"labelsAdd": ["bug,kube-agents:auto-merge"]}, {"labels": "bug, Kube-Agents:auto-merge"},
        )
        for level in ("explain", "propose"):
            vcs_broker.set_dial_level(level)
            for payload in adding:
                with self.subTest(level=level, payload=payload), self.assertRaises(vcs_broker.WorkspaceError) as caught:
                    vcs_broker.refuse_dial_gated_labels(payload, environ)
                self.assertEqual((caught.exception.status, caught.exception.fields["code"]), (403, "DIAL_AUTOMERGE_OFF"))
            vcs_broker.refuse_dial_gated_labels({"labelsRemove": ["kube-agents:auto-merge"], "labels": ["bug"]}, environ)
        vcs_broker.set_dial_level("automerge")
        vcs_broker.refuse_dial_gated_labels({"labels": ["kube-agents:auto-merge"]}, environ)
        vcs_broker.refuse_dial_gated_labels({"labels": ["kube-agents:auto-merge"]}, {vcs_broker.DIAL_ENV: "off"})

    def test_the_gated_label_is_the_rules_files_label(self):
        source = (Path(vcs_broker.__file__).parent / "automation_rules.py").read_text(encoding="utf-8")
        self.assertIn('AUTOMERGE_LABEL = "kube-agents:auto-merge"', source)
        self.assertEqual(frozenset({"kube-agents:auto-merge"}), vcs_broker.DIAL_GATED_LABELS)

    def test_every_forge_write_verb_refuses_the_label_before_it_binds(self):
        environ = self._dial()
        vcs_broker.set_dial_level("propose")
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        broker = vcs_broker.VcsBroker(Path(scratch.name), git_runner=lambda *a, **k: None, refresh=lambda p, r: None)
        with mock.patch.dict(os.environ, environ), mock.patch.object(broker, "_bind", side_effect=AssertionError("bound")):
            for method in ("proposal_create", "proposal_update", "issue_create", "issue_update"):
                with self.subTest(method=method), self.assertRaises(vcs_broker.WorkspaceError):
                    getattr(broker, method)({"repository": "acme/infra", "number": 1, "labelsAdd": ["kube-agents:auto-merge"], "labels": ["kube-agents:auto-merge"]})

    def test_a_list_filter_on_the_label_is_a_read_and_passes(self):
        environ = self._dial()
        vcs_broker.set_dial_level("propose")
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        broker = vcs_broker.VcsBroker(Path(scratch.name), git_runner=lambda *a, **k: None, refresh=lambda p, r: None)
        with mock.patch.dict(os.environ, environ), mock.patch.object(broker, "_bind", side_effect=RuntimeError("bound")):
            for method in ("proposal_list", "issue_list"):
                with self.subTest(method=method), self.assertRaisesRegex(RuntimeError, "bound"):
                    getattr(broker, method)({"repository": "acme/infra", "labels": ["kube-agents:auto-merge"]})

    def test_the_practice_label_asks_the_dial_once_both_exist(self):
        # The practice label's verb and this refusal land separately; whichever
        # merges second must make that verb refuse while dial_allows_automerge()
        # is False. Skipped until the verb exists, then a tripwire: a call (not a
        # comment) in the verb or its refusal helper.
        import ast
        import inspect
        import textwrap

        methods = [getattr(vcs_broker.VcsBroker, name, None) for name in ("proposal_practice_label", "_practice_refusal")]
        methods = [m for m in methods if m is not None]
        if not methods:
            self.skipTest("the practice label is not in vcs_broker yet")
        calls = {
            node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            for m in methods
            for node in ast.walk(ast.parse(textwrap.dedent(inspect.getsource(m))))
            if isinstance(node, ast.Call)
        }
        # `automerge_label_hold` is the dial's question and draft mode's in one call.
        self.assertTrue({"dial_allows_automerge", "automerge_label_hold"} & calls)

    def test_the_auto_merge_label_is_held_by_draft_mode_then_by_the_dial(self):
        draft = {vcs_broker.PROPOSAL_DRAFT_ENV: "on"}
        self.assertIsNone(vcs_broker.automerge_label_hold({}))
        self.assertEqual(vcs_broker.DRAFT_MODE_AUTOMERGE_REASON, vcs_broker.automerge_label_hold(draft))
        environ = self._dial()
        vcs_broker.set_dial_level("propose")
        self.assertEqual(vcs_broker.DIAL_BELOW_AUTOMERGE_REASON, vcs_broker.automerge_label_hold(environ))
        self.assertEqual(vcs_broker.DRAFT_MODE_AUTOMERGE_REASON, vcs_broker.automerge_label_hold({**environ, **draft}))

    def test_draft_mode_refuses_a_write_that_adds_the_auto_merge_label(self):
        draft = {vcs_broker.PROPOSAL_DRAFT_ENV: "on"}
        for payload in ({"labels": ["kube-agents:auto-merge"]}, {"labelsAdd": "bug, Kube-Agents:Auto-Merge"}):
            with self.subTest(payload=payload), self.assertRaises(vcs_broker.WorkspaceError) as caught:
                vcs_broker.refuse_dial_gated_labels(payload, draft)
            self.assertEqual((403, "DRAFT_MODE_AUTOMERGE_OFF"), (caught.exception.status, caught.exception.fields["code"]))
            self.assertIn(vcs_broker.PROPOSAL_DRAFT_ENV, str(caught.exception))
        vcs_broker.refuse_dial_gated_labels({"labelsRemove": ["kube-agents:auto-merge"], "labels": ["bug"]}, draft)
        vcs_broker.refuse_dial_gated_labels({"labels": ["kube-agents:auto-merge"]}, {vcs_broker.PROPOSAL_DRAFT_ENV: "off"})

    def test_draft_mode_is_off_only_when_unset_empty_or_off(self):
        for value, on in ((None, False), ("", False), ("  ", False), ("off", False), (" OFF ", False),
                          ("on", True), ("On", True), ("true", True), ("ofd", True), ("0", True), ("false", True)):
            environ = {} if value is None else {vcs_broker.PROPOSAL_DRAFT_ENV: value}
            with self.subTest(value=value):
                self.assertIs(vcs_broker.proposal_draft_mode(environ), on)

    DRAFT_CREATE = {"repository": "acme/infra", "source": "fix/replicas", "target": "main", "title": "Bump", "body": "why"}

    def test_draft_mode_opens_every_proposal_as_a_draft_whatever_the_caller_sent(self):
        for sent in ({}, {"draft": False}, {"draft": None}, {"draft": True}):
            broker, recorder = self.broker({"number": 3, "state": "open", "draft": True})
            with self.subTest(sent=sent), mock.patch.dict(os.environ, {vcs_broker.PROPOSAL_DRAFT_ENV: "on"}):
                created = broker.proposal_create({**self.DRAFT_CREATE, **sent})
                self.assertIs(recorder.body["draft"], True)
                self.assertIs(created["proposal"]["draft"], True)
                self.assertEqual(1, len(recorder.calls))

    def test_a_proposal_draft_mode_opens_as_a_draft_is_added_to_the_kept_listing(self):
        # Draft mode changes what is sent, not whether the listing hears of it:
        # a draft is an open proposal of the install like any other.
        broker, _ = self.broker({"number": 3, "state": "open", "draft": True, "head": {"ref": "fix/replicas"}})
        opened = []
        broker.proposal_listings = SimpleNamespace(opened=lambda forge, repo, proposal: opened.append((forge.name, repo, proposal)))
        with mock.patch.dict(os.environ, {vcs_broker.PROPOSAL_DRAFT_ENV: "on"}):
            created = broker.proposal_create(dict(self.DRAFT_CREATE))
        self.assertIs(created["proposal"]["draft"], True)
        self.assertEqual(1, len(opened))
        self.assertEqual(3, opened[0][2]["number"])

    def test_with_draft_mode_off_the_caller_decides(self):
        for value in (None, "off"):
            environ = {} if value is None else {vcs_broker.PROPOSAL_DRAFT_ENV: value}
            with self.subTest(value=value), mock.patch.dict(os.environ, environ):
                if value is None:
                    os.environ.pop(vcs_broker.PROPOSAL_DRAFT_ENV, None)
                broker, recorder = self.broker({"number": 3, "state": "open"})
                broker.proposal_create(dict(self.DRAFT_CREATE))
                self.assertNotIn("draft", recorder.body)
                broker, recorder = self.broker({"number": 3, "state": "open", "draft": True})
                broker.proposal_create({**self.DRAFT_CREATE, "draft": True})
                self.assertIs(recorder.body["draft"], True)

    def test_draft_mode_refuses_before_opening_on_a_forge_that_cannot_make_drafts(self):
        broker, recorder = self.broker()
        forge_class = type(broker.registry.resolve("acme/infra")[0])
        with mock.patch.dict(os.environ, {vcs_broker.PROPOSAL_DRAFT_ENV: "on"}), \
                mock.patch.object(forge_class, "makes_drafts", return_value=False) as asked:
            with self.assertLogs(vcs_broker.LOGGER, "WARNING") as logged:
                with self.assertRaises(vcs_broker.WorkspaceError) as caught:
                    broker.proposal_create(dict(self.DRAFT_CREATE))
            self.assertEqual((409, "DRAFT_UNSUPPORTED"), (caught.exception.status, caught.exception.fields["code"]))
            self.assertIn("report this once and stop", str(caught.exception))
            self.assertEqual(1, len(logged.records))
            # Remembered: the next refusals ask the forge nothing and log nothing.
            with self.assertNoLogs(vcs_broker.LOGGER, "WARNING"):
                for _ in range(3):
                    with self.assertRaises(vcs_broker.WorkspaceError):
                        broker.proposal_create(dict(self.DRAFT_CREATE))
            self.assertEqual(1, asked.call_count)
        self.assertEqual([], recorder.calls)

    def test_draft_mode_asks_the_forge_again_once_the_memory_is_old(self):
        broker, recorder = self.broker({"number": 3, "state": "open", "draft": True})
        forge_class = type(broker.registry.resolve("acme/infra")[0])
        with mock.patch.dict(os.environ, {vcs_broker.PROPOSAL_DRAFT_ENV: "on"}), \
                mock.patch.object(forge_class, "makes_drafts", side_effect=[False, True]) as asked, \
                mock.patch.object(vcs_broker.time, "monotonic", return_value=1000.0) as clock:
            with self.assertLogs(vcs_broker.LOGGER, "WARNING"), self.assertRaises(vcs_broker.WorkspaceError):
                broker.proposal_create(dict(self.DRAFT_CREATE))
            clock.return_value = 1000.0 + vcs_broker.DRAFT_SUPPORT_MEMORY_SECONDS
            with self.assertLogs(vcs_broker.LOGGER, "WARNING") as logged:
                created = broker.proposal_create(dict(self.DRAFT_CREATE))
            self.assertIn("can open a draft again", logged.output[0])
            self.assertIs(created["proposal"]["draft"], True)
            self.assertEqual(2, asked.call_count)

    def test_draft_mode_opens_the_proposal_when_the_forge_cannot_tell_and_asks_each_time(self):
        for answer in (mock.Mock(return_value=None), mock.Mock(side_effect=vcs_broker.WorkspaceError("down", status=502))):
            broker, recorder = self.broker(
                {"number": 3, "state": "open", "draft": True}, {"number": 4, "state": "open", "draft": True}
            )
            forge_class = type(broker.registry.resolve("acme/infra")[0])
            with self.subTest(answer=answer), mock.patch.dict(os.environ, {vcs_broker.PROPOSAL_DRAFT_ENV: "on"}), \
                    mock.patch.object(forge_class, "makes_drafts", answer):
                broker.proposal_create(dict(self.DRAFT_CREATE))
                broker.proposal_create(dict(self.DRAFT_CREATE))
                self.assertEqual(2, answer.call_count)
                self.assertEqual(2, len(recorder.calls))

    def test_draft_mode_leaves_open_and_reports_a_proposal_the_forge_opened_ready(self):
        # A forge that does not know the field answers the create without it.
        broker, recorder = self.broker({"number": 3, "state": "open", "html_url": "https://github.com/acme/infra/pull/3"})
        with mock.patch.dict(os.environ, {vcs_broker.PROPOSAL_DRAFT_ENV: "on"}), \
                mock.patch.object(vcs_broker.time, "monotonic", return_value=1000.0) as clock:
            with self.assertLogs(vcs_broker.LOGGER, "WARNING"), self.assertRaises(vcs_broker.WorkspaceError) as caught:
                broker.proposal_create(dict(self.DRAFT_CREATE))
            self.assertEqual((409, "DRAFT_NOT_MADE"), (caught.exception.status, caught.exception.fields["code"]))
            self.assertIn("Proposal 3 is open and is not a draft. It is at https://github.com/acme/infra/pull/3.",
                          str(caught.exception))
            self.assertIn(vcs_broker.DRAFT_MODE_WAY_FORWARD, str(caught.exception))
            self.assertEqual((3, "https://github.com/acme/infra/pull/3"),
                             (caught.exception.fields["number"], caught.exception.fields["url"]))
            # Nothing closed it, and the next one is refused unopened: now, and
            # however much later, because this forge's own answer is a constant.
            self.assertEqual(1, len(recorder.calls))
            for later in (0, vcs_broker.DRAFT_SUPPORT_MEMORY_SECONDS, 100 * vcs_broker.DRAFT_SUPPORT_MEMORY_SECONDS):
                clock.return_value = 1000.0 + later
                with self.subTest(later=later), self.assertRaises(vcs_broker.WorkspaceError) as caught:
                    broker.proposal_create(dict(self.DRAFT_CREATE))
                self.assertEqual("DRAFT_UNSUPPORTED", caught.exception.fields["code"])
                self.assertEqual(1, len(recorder.calls))

    def test_a_proposal_the_forge_opened_ready_gets_the_steps_after_a_create_before_the_refusal(self):
        broker, _ = self.broker({"number": 3, "state": "open", "html_url": "https://github.com/acme/infra/pull/3"})
        broker._track_record_reader = object()
        with mock.patch.dict(os.environ, {vcs_broker.PROPOSAL_DRAFT_ENV: "on"}), \
                mock.patch.object(broker, "_best_effort_track_record") as track_record:
            with self.assertLogs(vcs_broker.LOGGER, "WARNING"), \
                    self.assertRaises(vcs_broker.ProposalOpenedNotDraft) as caught:
                broker.proposal_create(dict(self.DRAFT_CREATE))
        track_record.assert_called_once()
        self.assertEqual(3, track_record.call_args.args[2]["number"])
        # The forge's answer travels with the refusal, outside the fields the caller is sent.
        self.assertEqual(3, caught.exception.created["proposal"]["number"])
        self.assertNotIn("created", caught.exception.fields)

    def test_draft_mode_names_a_proposal_the_forge_gave_no_number_without_one(self):
        broker, _ = self.broker({"state": "open"})
        with mock.patch.dict(os.environ, {vcs_broker.PROPOSAL_DRAFT_ENV: "on"}):
            with self.assertLogs(vcs_broker.LOGGER, "WARNING"), self.assertRaises(vcs_broker.WorkspaceError) as caught:
                broker.proposal_create(dict(self.DRAFT_CREATE))
        self.assertEqual("DRAFT_NOT_MADE", caught.exception.fields["code"])
        self.assertIn(vcs_broker.DRAFT_NOT_MADE_OPEN_UNNUMBERED, str(caught.exception))
        self.assertNotIn("None", str(caught.exception))
        self.assertNotIn("number", caught.exception.fields)

    def test_only_a_release_the_forge_read_lifts_a_cannot_learned_from_an_opened_proposal(self):
        broker, recorder = self.broker({"number": 3, "state": "open"}, {"number": 4, "state": "open", "draft": True})
        forge_class = type(broker.registry.resolve("acme/infra")[0])
        with mock.patch.dict(os.environ, {vcs_broker.PROPOSAL_DRAFT_ENV: "on"}), \
                mock.patch.object(forge_class, "reads_draft_support", True), \
                mock.patch.object(forge_class, "makes_drafts", side_effect=[None, None, False, True]) as asked, \
                mock.patch.object(vcs_broker.time, "monotonic", return_value=1000.0) as clock:
            # It could not tell, opened the proposal ready for review, and is remembered as unable.
            with self.assertLogs(vcs_broker.LOGGER, "WARNING"), self.assertRaises(vcs_broker.WorkspaceError) as caught:
                broker.proposal_create(dict(self.DRAFT_CREATE))
            self.assertEqual("DRAFT_NOT_MADE", caught.exception.fields["code"])
            # Asked again once the memory is old; "cannot tell" and "cannot" both keep it refused.
            for _ in range(2):
                clock.return_value += vcs_broker.DRAFT_SUPPORT_MEMORY_SECONDS
                with self.assertRaises(vcs_broker.WorkspaceError) as caught:
                    broker.proposal_create(dict(self.DRAFT_CREATE))
                self.assertEqual("DRAFT_UNSUPPORTED", caught.exception.fields["code"])
            self.assertEqual(1, len(recorder.calls))
            # The forge reads its release and says it can.
            clock.return_value += vcs_broker.DRAFT_SUPPORT_MEMORY_SECONDS
            with self.assertLogs(vcs_broker.LOGGER, "WARNING"):
                created = broker.proposal_create(dict(self.DRAFT_CREATE))
            self.assertIs(created["proposal"]["draft"], True)
            self.assertEqual(4, asked.call_count)

    def test_draft_mode_asks_the_forge_nothing_for_a_create_the_request_alone_refuses(self):
        broker, recorder = self.broker()
        forge_class = type(broker.registry.resolve("acme/infra")[0])
        with mock.patch.dict(os.environ, {vcs_broker.PROPOSAL_DRAFT_ENV: "on"}), \
                mock.patch.object(forge_class, "makes_drafts", return_value=False) as asked:
            with mock.patch.object(broker, "_pinned_base", return_value="gitops-base"):
                with self.assertRaises(vcs_broker.WorkspaceError) as caught:
                    broker.proposal_create(dict(self.DRAFT_CREATE))
            self.assertEqual("TARGET_NOT_BASE", caught.exception.fields["code"])
            with self.assertRaises(vcs_broker.WorkspaceError) as caught:
                broker.proposal_create({**self.DRAFT_CREATE, "labels": ["kube-agents:auto-merge"]})
            self.assertEqual("DRAFT_MODE_AUTOMERGE_OFF", caught.exception.fields["code"])
            self.assertEqual(0, asked.call_count)
        self.assertEqual([], recorder.calls)

    def test_draft_mode_says_why_a_draft_was_asked_for_when_the_forge_rejects_the_create(self):
        rejected = subprocess.CompletedProcess(
            ["gh"], 1, "", "gh: Validation Failed (HTTP 422)\nDraft pull requests are not supported in this repository.\n"
        )
        broker, recorder = self.broker(rejected)
        with mock.patch.dict(os.environ, {vcs_broker.PROPOSAL_DRAFT_ENV: "on"}):
            with self.assertRaises(vcs_broker.WorkspaceError) as caught:
                broker.proposal_create(dict(self.DRAFT_CREATE))
        self.assertEqual(422, caught.exception.status)
        self.assertIn(vcs_broker.DRAFT_MODE_REFUSED_NOTE, str(caught.exception))
        self.assertIn("detail", caught.exception.fields)
        self.assertEqual(1, len(recorder.calls))
        # Off, the forge's refusal is as it was.
        broker, _ = self.broker(rejected)
        with self.assertRaises(vcs_broker.WorkspaceError) as plain:
            broker.proposal_create({**self.DRAFT_CREATE, "draft": True})
        self.assertNotIn(vcs_broker.PROPOSAL_DRAFT_ENV, str(plain.exception))

    QUICK_ACTIONS = ("ready", "draft", "title")

    def test_draft_mode_refuses_text_the_forge_would_run_as_a_ready_or_draft_command(self):
        # On a forge that runs such a line, each route that carries text to a
        # proposal, and nothing is sent to the forge.
        routes = {
            "proposal-create": lambda broker, body: broker.proposal_create({**self.DRAFT_CREATE, "body": body}),
            "proposal-update": lambda broker, body: broker.proposal_update(
                {"repository": "acme/infra", "number": 3, "body": body}),
            "proposal-comment": lambda broker, body: broker.proposal_comment(
                {"repository": "acme/infra", "number": 3, "body": body}),
        }
        self.assertEqual(set(routes), vcs_broker.DRAFT_TEXT_VERBS)
        bodies = ("/ready", "/draft", "why\n/ready\nmore", "why\r\n/READY\r\n", "  /Draft  ", "\t/ready\tnow",
                  "/re\rady", "```\n/ready\n```", "/draft because it is not done", "/title Bump replicas",
                  "why\n/TITLE no prefix\n", "/title")
        for route, call in routes.items():
            for body in bodies:
                broker, recorder = self.broker()
                forge_class = type(broker.registry.resolve("acme/infra")[0])
                with self.subTest(route=route, body=body), \
                        mock.patch.dict(os.environ, {vcs_broker.PROPOSAL_DRAFT_ENV: "on"}), \
                        mock.patch.object(forge_class, "draft_quick_actions", self.QUICK_ACTIONS), \
                        mock.patch.object(forge_class, "makes_drafts") as asked:
                    with self.assertRaises(vcs_broker.WorkspaceError) as caught:
                        call(broker, body)
                    self.assertEqual((403, "DRAFT_MODE_QUICK_ACTION"),
                                     (caught.exception.status, caught.exception.fields["code"]))
                    self.assertIn(vcs_broker.PROPOSAL_DRAFT_ENV, str(caught.exception))
                    self.assertIn("without that line", str(caught.exception))
                    self.assertEqual(0, asked.call_count)
                    self.assertEqual([], recorder.calls)
                    # So the forge is not remembered as one that opens proposals ready for review.
                    self.assertEqual({}, broker._draft_support)

    def test_the_refusal_names_the_command_as_it_was_written(self):
        forge = mock.Mock(draft_quick_actions=self.QUICK_ACTIONS)
        self.assertEqual("/ready", vcs_broker.draft_quick_action(forge, "first\n/ready\n/draft"))
        self.assertEqual("/DRAFT", vcs_broker.draft_quick_action(forge, "  /DRAFT later"))
        with self.assertRaises(vcs_broker.WorkspaceError) as caught:
            vcs_broker.refuse_draft_quick_actions(forge, {"body": "x\n/Ready"})
        self.assertIn("a line that starts with `/Ready`", str(caught.exception))
        with self.assertRaises(vcs_broker.WorkspaceError) as caught:
            vcs_broker.refuse_draft_quick_actions(forge, {"body": "/title New name"})
        self.assertIn("a line that starts with `/title`", str(caught.exception))
        self.assertIn("send the new title as the proposal's title", str(caught.exception))

    def test_text_that_only_mentions_a_ready_or_draft_command_is_not_refused(self):
        forge = mock.Mock(draft_quick_actions=self.QUICK_ACTIONS)
        for body in ("mark it with /ready when done", "`/ready`", "/ready-check", "/readyz", "/draft/notes.md",
                     "/drafts", "> /ready", "- /ready", "ready", "/ ready", "", None, 7, "/label ~x", "/titles",
                     "/title-case the heading", "/title: new", "see /title in the docs"):
            with self.subTest(body=body):
                self.assertIsNone(vcs_broker.draft_quick_action(forge, body))
                vcs_broker.refuse_draft_quick_actions(forge, {"body": body})
        # The title is not text the forge runs, and no other field is read.
        vcs_broker.refuse_draft_quick_actions(forge, {"title": "/ready", "body": "why"})
        vcs_broker.refuse_draft_quick_actions(forge, {"title": "/title x", "body": "why"})

    def test_a_ready_or_draft_line_passes_with_draft_mode_off_and_on_a_forge_that_runs_none(self):
        node = {"number": 3, "state": "open", "draft": True}
        comment = {"id": 1, "body": "/ready", "html_url": "https://github.com/acme/infra/pull/3#c1"}
        for name, environ, actions in (("mode off", {vcs_broker.PROPOSAL_DRAFT_ENV: "off"}, self.QUICK_ACTIONS),
                                       ("unset", {}, self.QUICK_ACTIONS),
                                       ("no such command", {vcs_broker.PROPOSAL_DRAFT_ENV: "on"}, ())):
            broker, recorder = self.broker(node, comment)
            forge_class = type(broker.registry.resolve("acme/infra")[0])
            with self.subTest(name), mock.patch.dict(os.environ, environ), \
                    mock.patch.object(forge_class, "draft_quick_actions", actions):
                if not environ:
                    os.environ.pop(vcs_broker.PROPOSAL_DRAFT_ENV, None)
                broker.proposal_create({**self.DRAFT_CREATE, "body": "why\n/ready", "draft": True})
                broker.proposal_comment({"repository": "acme/infra", "number": 3, "body": "/ready"})
                self.assertEqual(2, len(recorder.calls))

    def test_a_forge_declares_no_ready_or_draft_command_unless_it_runs_one(self):
        self.assertEqual((), providers.Forge.draft_quick_actions)
        broker, _ = self.broker()
        self.assertEqual((), broker.registry.resolve("acme/infra")[0].draft_quick_actions)

    def test_set_dial_level_refuses_anything_but_a_level(self):
        self._dial()
        for level in ("", "EXPLAIN", "on", "none"):
            with self.subTest(level=level), self.assertRaises(ValueError):
                vcs_broker.set_dial_level(level)

    def test_propose_verbs_are_writes_that_move_a_branch_or_touch_a_proposal(self):
        self.assertLess(vcs_broker.PROPOSE_VERBS, vcs_broker.WRITE_VERBS)
        self.assertEqual(
            {"issue-create", "issue-comment", "issue-update", "issue-close", "label-ensure"},
            set(vcs_broker.WRITE_VERBS - vcs_broker.PROPOSE_VERBS),
            "a new write verb must be classified for writeMode: none",
        )

    def test_proposal_claim_refuses_each_failed_forge_check_with_409(self):
        old = (datetime.now(timezone.utc) - timedelta(seconds=vcs_broker.CLAIM_WINDOW_SECONDS + 120))
        ahead = (datetime.now(timezone.utc) + timedelta(seconds=vcs_broker.CLAIM_CLOCK_SKEW_SECONDS + 120))
        for case, node in (
            ("closed", self._claim_node(state="closed")),
            ("too old", self._claim_node(created_at=old.strftime("%Y-%m-%dT%H:%M:%SZ"))),
            ("from the future", self._claim_node(created_at=ahead.strftime("%Y-%m-%dT%H:%M:%SZ"))),
            ("no created time", self._claim_node(created_at="")),
            ("someone else's", self._claim_node(user={"login": "stranger"})),
            ("another url", self._claim_node(html_url="https://github.com/acme/infra/pull/8")),
            ("another number", self._claim_node(number=8)),
        ):
            with self.subTest(case=case):
                broker, _ = self.broker(self.CLAIM_STATUS, node)
                with self.assertRaises(WorkspaceError) as caught:
                    broker.proposal_claim(dict(self.CLAIM))
                self.assertEqual(409, caught.exception.status)
                self.assertEqual("CLAIM_NOT_CONFIRMED", caught.exception.fields.get("code"))
        # A credential that names nobody confirms nothing.
        nameless = subprocess.CompletedProcess(["gh"], 0, "", "github.com\n")
        broker, _ = self.broker(nameless, self._claim_node())
        with self.assertRaises(WorkspaceError) as caught:
            broker.proposal_claim(dict(self.CLAIM))
        self.assertEqual(409, caught.exception.status)

    def test_proposal_claim_on_a_forge_that_cannot_name_its_account_answers_identity_unknown(self):
        # Not a 409: the forge gave no verdict, and the code names the fix.
        broker, recorder = self.broker(self._claim_node())
        whoami = mock.Mock(side_effect=providers.IdentityUnknown("bitbucket"))
        with mock.patch.object(broker, "_viewer", whoami):
            with self.assertRaises(providers.IdentityUnknown) as caught:
                broker.proposal_claim(dict(self.CLAIM))
        self.assertEqual(502, caught.exception.status)
        self.assertEqual("FORGE_IDENTITY_UNKNOWN", caught.exception.fields.get("code"))
        self.assertIn("Configure the forge's identity", str(caught.exception))
        self.assertEqual(1, whoami.call_count, "not retried as transient")
        self.assertEqual([], recorder.calls, "no proposal-view after the refusal")

    BAD_GATEWAY = subprocess.CompletedProcess(["gh"], 1, "", "gh: Bad Gateway (HTTP 502)")

    def test_proposal_claim_asks_the_forge_once_more_after_a_transient_failure(self):
        # The token is spent before the check, so one 502 must not lose the claim.
        for case, answers in (
            ("proposal-view", (self.CLAIM_STATUS, self.BAD_GATEWAY, self._claim_node())),
            ("whoami", (self.BAD_GATEWAY, self.CLAIM_STATUS, self._claim_node())),
        ):
            with self.subTest(case=case):
                broker, recorder = self.broker(*answers)
                answer = broker.proposal_claim(dict(self.CLAIM))
                self.assertEqual(7, answer["number"])
                self.assertEqual(3, len(recorder.calls))

    def test_proposal_claim_fails_with_the_forges_error_after_two_transient_failures(self):
        broker, recorder = self.broker(self.CLAIM_STATUS, self.BAD_GATEWAY, self.BAD_GATEWAY, self._claim_node())
        with self.assertRaises(WorkspaceError) as caught:
            broker.proposal_claim(dict(self.CLAIM))
        self.assertEqual(503, caught.exception.status)
        self.assertEqual("FORGE_UNAVAILABLE", caught.exception.fields.get("code"))
        self.assertEqual(3, len(recorder.calls), "one retry, not two")

    def test_proposal_claim_does_not_retry_a_refusal_that_is_not_transient(self):
        not_found = subprocess.CompletedProcess(["gh"], 1, "", "gh: Not Found (HTTP 404)")
        broker, recorder = self.broker(self.CLAIM_STATUS, not_found, self._claim_node())
        with self.assertRaises(WorkspaceError) as caught:
            broker.proposal_claim(dict(self.CLAIM))
        self.assertEqual("FORGE_NOT_FOUND", caught.exception.fields.get("code"))
        self.assertEqual(2, len(recorder.calls))

    def test_the_claims_transient_codes_are_the_agent_sides(self):
        try:
            import forge
        except ImportError as exc:  # pragma: no cover -- forge imports the sandbox helpers
            self.skipTest(f"forge is not importable here: {exc}")
        self.assertEqual(forge.TRANSIENT_CODES, vcs_broker.CLAIM_TRANSIENT_CODES)

    def test_only_the_api_subcommand_is_ever_invoked(self):
        # A forge CLI's higher-level subcommands infer a repository from a
        # `.git/config` found above the cwd, which is the file this design
        # exists to keep away from the credentialed process.
        broker, recorder = self.broker([], [], {"number": 1}, {"number": 1})
        broker.proposal_list({"repository": "acme/infra"})
        broker.issue_list({"repository": "acme/infra"})
        broker.proposal_view({"repository": "acme/infra", "number": 1})
        broker.issue_view({"repository": "acme/infra", "number": 1})
        for argv in recorder.calls:
            self.assertEqual(argv[1], "api")

    def test_a_proposal_is_translated_into_three_states(self):
        merged = {
            "number": 7,
            "title": "Bump replicas",
            "state": "closed",
            "merged_at": "2026-08-01T00:00:00Z",
            "user": {"login": "kube-agents-bot[bot]"},
            "head": {"ref": "fix/replicas"},
            "base": {"ref": "main"},
            "html_url": "https://github.com/acme/infra/pull/7",
        }
        broker, _ = self.broker(merged)
        answer = broker.proposal_view({"repository": "acme/infra", "number": 7})
        proposal = answer["proposal"]
        self.assertEqual(proposal["state"], "merged")
        self.assertEqual(proposal["source"], "fix/replicas")
        self.assertEqual(proposal["target"], "main")
        # `[bot]` comes off here, not at the caller: `forge.py` records what
        # comparing an unnormalised login costs.
        self.assertEqual(proposal["author"], "kube-agents-bot")
        self.assertEqual(answer["forge"], "github")
        self.assertEqual(answer["repo"], "acme/infra")

    def test_a_proposal_says_where_its_source_branch_lives_and_what_is_on_it(self):
        # `source` is a branch name and nothing else. A proposal opened from a
        # fork carries the bare name, so a caller deciding "is this mine" on
        # the name alone accepts any fork's branch spelled the same way -- and
        # the caller that does this then amends by pushing that name to *this*
        # repository, creating a branch somebody else chose the name of.
        broker, _ = self.broker(
            {
                "number": 7,
                "state": "open",
                "head": {
                    "ref": "platform-agent/bump",
                    "sha": "c0ffee1",
                    "repo": {"full_name": "acme/infra"},
                },
                "base": {"ref": "main"},
                "labels": [{"name": "agent:ignore"}, {"name": "kind/bug"}],
            }
        )
        proposal = broker.proposal_view({"repository": "acme/infra", "number": 7})[
            "proposal"
        ]
        self.assertEqual(proposal["source"], "platform-agent/bump")
        self.assertEqual(proposal["sourceRepo"], "acme/infra")
        self.assertEqual(proposal["sourceRevision"], "c0ffee1")
        self.assertEqual(proposal["labels"], ["agent:ignore", "kind/bug"])

    def test_a_deleted_fork_leaves_the_source_repository_unnamed(self):
        # Not this repository, and not the fork either -- the forge has stopped
        # saying. Answering `""` is what lets a caller fail closed; answering
        # the repository being read would be a claim the forge did not make.
        broker, _ = self.broker(
            {
                "number": 8,
                "state": "open",
                "head": {"ref": "platform-agent/bump", "sha": "c0ffee1", "repo": None},
                "base": {"ref": "main"},
            }
        )
        proposal = broker.proposal_view({"repository": "acme/infra", "number": 8})[
            "proposal"
        ]
        self.assertEqual(proposal["sourceRepo"], "")
        self.assertEqual(proposal["source"], "platform-agent/bump")

    def test_a_comment_carries_an_identity_unique_across_endpoints(self):
        # The numeric id is unique only within the endpoint that issued it, so
        # a conversation comment and a review comment on one proposal can share
        # it. A caller keying "already answered" on the number alone would let
        # an answer to either suppress the other.
        broker, _ = self.broker(
            {"number": 7, "state": "open"},
            [{"id": 111, "user": {"login": "alice"}, "body": "please rebase"}],
            [{"id": 111, "user": {"login": "bob"}, "body": "nit", "path": "a.py"}],
            [],
        )
        comments = broker.proposal_view(
            {"repository": "acme/infra", "number": 7, "comments": True}
        )["comments"]
        refs = {comment["ref"] for comment in comments}
        self.assertEqual(refs, {"issue-111", "review_comment-111"})
        # And the pair it is built from is still there, because that pair is
        # what `proposal-acknowledge` takes back.
        for comment in comments:
            self.assertEqual(comment["ref"], f"{comment['kind']}-{comment['id']}")

    def test_closed_and_merged_are_different_outcomes(self):
        # GitHub encodes the difference in a nullable date field; nowhere else
        # does, and a caller should not have to know that.
        for node, expected in (
            ({"state": "open"}, "open"),
            ({"state": "closed"}, "closed"),
            ({"state": "closed", "merged_at": "2026-01-01T00:00:00Z"}, "merged"),
        ):
            with self.subTest(node=node):
                broker, _ = self.broker(node)
                answer = broker.proposal_view(
                    {"repository": "acme/infra", "number": 1}
                )
                self.assertEqual(answer["proposal"]["state"], expected)

    def test_proposal_create_sends_the_branches_as_head_and_base(self):
        broker, recorder = self.broker({"number": 3, "state": "open"})
        broker.proposal_create(
            {
                "repository": "acme/infra",
                "source": "fix/replicas",
                "target": "main",
                "title": "  Bump replicas  ",
                "body": "why",
                "draft": True,
            }
        )
        argv = recorder.calls[-1]
        self.assertEqual(argv[2:5], ["--method", "POST", "repos/acme/infra/pulls"])
        # The body goes over stdin, not argv: prose a caller wrote must not end
        # up in a `CalledProcessError`, in `ps`, or in a log line written by
        # something that did not know it was handling it.
        self.assertNotIn("Bump replicas", " ".join(argv))
        self.assertEqual(
            recorder.body,
            {
                "title": "Bump replicas",
                "body": "why",
                "head": "fix/replicas",
                "base": "main",
                "draft": True,
            },
        )

    def test_a_proposal_the_broker_opens_is_added_to_the_kept_listing(self):
        broker, _ = self.broker({"number": 3, "state": "open", "head": {"ref": "fix/replicas"}})
        opened = []
        broker.proposal_listings = SimpleNamespace(opened=lambda forge, repo, proposal: opened.append((forge.name, repo, proposal)))
        broker.proposal_create(
            {"repository": "acme/infra", "source": "fix/replicas", "target": "main", "title": "Bump replicas"}
        )
        self.assertEqual([("github", "acme/infra")], [item[:2] for item in opened])
        self.assertEqual((3, "fix/replicas"), (opened[0][2]["number"], opened[0][2]["source"]))

    def test_a_listing_that_cannot_take_the_opened_proposal_does_not_fail_the_create(self):
        broker, _ = self.broker({"number": 3, "state": "open"})

        def broken(forge, repo, proposal):
            raise RuntimeError("listing fault")

        broker.proposal_listings = SimpleNamespace(opened=broken)
        with self.assertLogs(vcs_broker.LOGGER, "WARNING"):
            created = broker.proposal_create(
                {"repository": "acme/infra", "source": "fix/replicas", "target": "main", "title": "Bump replicas"}
            )
        self.assertEqual(3, created["proposal"]["number"])

    def test_proposal_listing_answers_from_the_kept_listing_and_calls_no_forge(self):
        broker, recorder = self.broker()
        reads = []

        def read(max_age=None, scope=None):
            reads.append((max_age, scope))
            return {"interval": 600.0, "repositories": []}

        broker.proposal_listings = SimpleNamespace(read=read, scope=lambda forge, repo: (forge.name, repo.casefold()))
        self.assertEqual({"interval": 600.0, "repositories": []}, broker.proposal_listing({}))
        broker.proposal_listing({"repository": "Acme/Infra", "maxAge": 1200})
        self.assertEqual([(None, None), (1200, ("github", "acme/infra"))], reads)
        self.assertEqual([], recorder.calls)

    def test_proposal_listing_refuses_an_age_that_is_not_a_number_of_seconds(self):
        broker, _ = self.broker()
        broker.proposal_listings = SimpleNamespace(read=lambda **kwargs: self.fail("read"), scope=None)
        for bad in (-1, "600", True, float("nan"), vcs_broker.PROPOSAL_LISTING_MAX_AGE_SECONDS + 1):
            with self.subTest(max_age=bad), self.assertRaises(vcs_broker.WorkspaceError) as caught:
                broker.proposal_listing({"maxAge": bad})
            self.assertEqual(400, caught.exception.status)
            self.assertIn(f"from 0 to {vcs_broker.PROPOSAL_LISTING_MAX_AGE_SECONDS}", str(caught.exception))

    def test_proposal_listing_on_a_broker_that_keeps_none_is_refused_with_its_own_code(self):
        broker, _ = self.broker()
        with self.assertRaises(vcs_broker.WorkspaceError) as caught:
            broker.proposal_listing({})
        self.assertEqual(503, caught.exception.status)
        self.assertEqual("PROPOSAL_LISTING_UNAVAILABLE", caught.exception.fields["code"])
        # Not the install's choice: no detail, so no reader takes it for "off".
        self.assertNotIn("detail", caught.exception.fields)
        self.assertFalse(vcs_broker.VcsBroker.proposal_listing_is_off(caught.exception))

    def test_proposal_listing_turned_off_says_so_and_notes_no_opened_proposal(self):
        broker, recorder = self.broker()
        broker.proposal_listings_off = "CREDENTIAL_PROXY_VCS_PROPOSAL_LISTING"
        with self.assertRaises(vcs_broker.WorkspaceError) as caught:
            broker.proposal_listing({})
        self.assertEqual(503, caught.exception.status)
        self.assertEqual("PROPOSAL_LISTING_UNAVAILABLE", caught.exception.fields["code"])
        self.assertEqual(
            "the listing is off (CREDENTIAL_PROXY_VCS_PROPOSAL_LISTING)", caught.exception.fields["detail"]
        )
        self.assertTrue(vcs_broker.VcsBroker.proposal_listing_is_off(caught.exception))
        self.assertEqual(
            "the listing of open proposals is off on this install "
            "(CREDENTIAL_PROXY_VCS_PROPOSAL_LISTING is off, or unset on an install where neither the readings sweep nor the incident count runs), "
            "so no open proposals are listed and nothing is refreshed",
            str(caught.exception),
        )
        broker._note_opened({"repository": "acme/infra"}, {"number": 7})
        self.assertEqual([], recorder.calls)

    def test_proposal_create_validates_before_it_calls(self):
        broker, recorder = self.broker()
        for payload in (
            {"source": "-x", "target": "main", "title": "t"},
            {"source": "a", "target": "..", "title": "t"},
            {"source": "a", "target": "main", "title": "   "},
            {"source": "a", "target": "main"},
        ):
            with self.subTest(payload=payload), self.assertRaises(WorkspaceError):
                broker.proposal_create({"repository": "acme/infra", **payload})
        self.assertEqual(recorder.calls, [])

    def pinned(self, *answers) -> tuple[VcsBroker, Recorder]:
        broker, recorder = self.broker(*answers)
        broker.pinned_bases = {
            ("github.com", "acme/infra"): "gitops-base",
            ("github.com", "acme/apps"): "release",
        }
        return broker, recorder

    def test_proposal_create_refuses_a_target_that_is_not_the_pinned_base(self):
        broker, recorder = self.pinned()
        # `heads/gitops-base` is a branch of its own, and the forge would open
        # the proposal on it rather than on the base.
        for target in ("main", "Gitops-Base", "refs/heads/main", "heads/gitops-base"):
            with self.subTest(target=target), self.assertRaises(WorkspaceError) as caught:
                broker.proposal_create(
                    {"repository": "acme/infra", "source": "fix/a", "target": target, "title": "t"}
                )
            self.assertEqual(caught.exception.status, 409)
            self.assertEqual(caught.exception.fields.get("code"), "TARGET_NOT_BASE")
            # The client keeps only the text and the code, so the base is in the text.
            self.assertIn("gitops-base", str(caught.exception))
            self.assertIn("acme/infra", str(caught.exception))
        self.assertEqual(recorder.calls, [])
        self.assertEqual(self.minted, [])

    def test_proposal_create_still_validates_the_target_first(self):
        broker, recorder = self.pinned()
        with self.assertRaises(WorkspaceError) as caught:
            broker.proposal_create(
                {"repository": "acme/infra", "source": "fix/a", "target": "..", "title": "t"}
            )
        self.assertEqual(caught.exception.status, 400)
        self.assertEqual(recorder.calls, [])

    def test_proposal_create_onto_the_pinned_base_reaches_the_forge(self):
        # As the bare name, whichever spelling it came in as: the forge opens
        # the proposal on the name it is sent.
        for target in ("gitops-base", "refs/heads/gitops-base"):
            with self.subTest(target=target):
                broker, recorder = self.pinned({"number": 3, "state": "open"})
                broker.proposal_create(
                    {"repository": "acme/infra", "source": "fix/a", "target": target, "title": "t"}
                )
                self.assertEqual(recorder.body["base"], "gitops-base")

    def test_proposal_create_holds_each_repository_to_its_own_base(self):
        broker, recorder = self.pinned({"number": 3, "state": "open"})
        broker.proposal_create(
            {"repository": "acme/apps", "source": "fix/a", "target": "release", "title": "t"}
        )
        self.assertEqual(recorder.body["base"], "release")
        with self.assertRaises(WorkspaceError) as caught:
            broker.proposal_create(
                {"repository": "acme/apps", "source": "fix/a", "target": "gitops-base", "title": "t"}
            )
        self.assertEqual(caught.exception.fields.get("code"), "TARGET_NOT_BASE")
        self.assertIn("release", str(caught.exception))

    def test_proposal_create_on_a_repository_the_pin_does_not_name_is_unchanged(self):
        broker, recorder = self.pinned({"number": 3, "state": "open"})
        broker.proposal_create(
            {"repository": "acme/other", "source": "fix/a", "target": "main", "title": "t"}
        )
        self.assertEqual(recorder.body["base"], "main")

    def test_proposal_create_with_nothing_pinned_is_unchanged(self):
        broker, recorder = self.broker({"number": 3, "state": "open"})
        broker.base_branch = "gitops-base"
        broker.proposal_create(
            {"repository": "acme/infra", "source": "fix/a", "target": "main", "title": "t"}
        )
        self.assertEqual(recorder.body["base"], "main")

    def test_proposal_update_refuses_a_target_that_is_not_the_pinned_base(self):
        broker, recorder = self.pinned()
        with self.assertRaises(WorkspaceError) as caught:
            broker.proposal_update(
                {"repository": "acme/infra", "number": 9, "title": "new", "target": "main"}
            )
        self.assertEqual(caught.exception.fields.get("code"), "TARGET_NOT_BASE")
        self.assertIn("gitops-base", str(caught.exception))
        self.assertEqual(recorder.calls, [])

        # Paired ordinary use: an update naming no target, or the base, goes through.
        for extra in ({}, {"target": "gitops-base"}):
            with self.subTest(extra=extra):
                broker, recorder = self.pinned({"number": 9, "state": "open"})
                answer = broker.proposal_update(
                    {"repository": "acme/infra", "number": 9, "title": "new", **extra}
                )
                self.assertEqual(answer["proposal"]["number"], 9)
                self.assertEqual(recorder.calls[-1][3], "PATCH")

    def test_issue_list_drops_the_proposals_github_mixes_in(self):
        broker, recorder = self.broker(
            [
                {"number": 1, "title": "a bug"},
                {"number": 2, "title": "a PR", "pull_request": {"url": "..."}},
                {"number": 3, "title": "another bug", "labels": [{"name": "p1"}]},
            ]
        )
        answer = broker.issue_list(
            {"repository": "acme/infra", "state": "open", "labels": ["bug"]}
        )
        self.assertEqual([i["number"] for i in answer["issues"]], [1, 3])
        self.assertEqual(answer["count"], 2)
        self.assertFalse(answer["truncated"])
        self.assertEqual(answer["issues"][1]["labels"], ["p1"])
        self.assertIn("labels=bug", recorder.path)
        self.assertIn("state=open", recorder.path)

    def test_issue_list_reads_past_a_page_of_proposals(self):
        # A label that proposals share -- every remediation pull request carries
        # its audit's label -- can fill the first page with proposals alone.
        # Reading that page as "no issues" is how a second ledger gets opened.
        prs = [{"number": n, "pull_request": {"url": "..."}} for n in range(200, 100, -1)]
        broker, recorder = self.broker(prs, [{"number": 3, "title": "the ledger"}])
        answer = broker.issue_list(
            {"repository": "acme/infra", "state": "open", "labels": ["audit:a1"], "limit": 2}
        )
        self.assertEqual([i["number"] for i in answer["issues"]], [3])
        self.assertFalse(answer["truncated"])
        self.assertEqual(len(recorder.calls), 2)
        self.assertIn("page=2", urllib.parse.unquote(recorder.calls[1][4]))

    def test_issue_list_that_runs_out_on_the_limit_is_not_truncated(self):
        # Review finding: the forge ran out on a short second page with exactly
        # `limit` issues read, and that was reported as a page with more behind
        # it, which a verb that takes no page cannot act on.
        prs = [{"number": n, "pull_request": {"url": "..."}} for n in range(200, 101, -1)]
        broker, _ = self.broker(prs + [{"number": 8}], [{"number": 3}])
        answer = broker.issue_list(
            {"repository": "acme/infra", "state": "open", "labels": ["audit:a1"], "limit": 2}
        )
        self.assertEqual([i["number"] for i in answer["issues"]], [8, 3])
        self.assertFalse(answer["truncated"])

    def test_issue_list_reaches_as_far_for_a_small_limit(self):
        # Review finding: the scan read pages of `limit`, so a small limit
        # reached ten times itself past the proposals and no further. Pages are
        # read full-sized and cut to the limit afterwards.
        prs = [{"number": n, "pull_request": {"url": "..."}} for n in range(200, 100, -1)]
        broker, recorder = self.broker(prs, [{"number": 3}, {"number": 2}])
        answer = broker.issue_list({"repository": "acme/infra", "labels": ["audit:a1"], "limit": 1})
        self.assertEqual([i["number"] for i in answer["issues"]], [3])
        self.assertTrue(answer["truncated"])
        for call in recorder.calls:
            self.assertIn("per_page=100", urllib.parse.unquote(call[4]))

    def test_a_conversation_is_read_past_one_page(self):
        # A long-lived ledger passes a hundred comments; the markers that stop
        # a reply going out twice are on the later pages, so one page is not
        # the conversation.
        def note(n):
            return {"id": n, "body": f"c{n}", "user": {"login": "u"}, "created_at": f"2026-01-01T00:{n // 60:02d}:{n % 60:02d}Z"}

        broker, recorder = self.broker(
            {"number": 7, "title": "ledger"},
            [note(n) for n in range(100)],
            [note(n) for n in range(100, 120)],
        )
        answer = broker.issue_view(
            {"repository": "acme/infra", "number": 7, "comments": True, "limit": 500}
        )
        self.assertEqual(answer["commentCount"], 120)
        self.assertFalse(answer["commentsTruncated"])
        self.assertIn("page=2", urllib.parse.unquote(recorder.calls[2][4]))

    def test_a_short_last_page_past_the_limit_is_truncation(self):
        # A limit that is not a multiple of the page size: the second page is
        # short, so it does not look full, but it carries more than the limit
        # keeps. What is cut there is as unseen as an unread page.
        def note(n):
            return {"id": n, "body": f"c{n}", "user": {"login": "u"}, "created_at": f"2026-01-01T00:{n // 60:02d}:{n % 60:02d}Z"}

        broker, _ = self.broker(
            {"number": 7, "title": "ledger"},
            [note(n) for n in range(100)],
            [note(n) for n in range(100, 160)],
        )
        answer = broker.issue_view(
            {"repository": "acme/infra", "number": 7, "comments": True, "limit": 150}
        )
        self.assertEqual(answer["commentCount"], 150)
        self.assertTrue(answer["commentsTruncated"])

    def test_a_listing_says_when_it_is_a_page(self):
        broker, _ = self.broker([{"number": n} for n in range(4)])
        answer = broker.issue_list({"repository": "acme/infra", "limit": 3})
        self.assertEqual(answer["count"], 3)
        self.assertTrue(answer["truncated"])

    def test_issue_view_refuses_a_proposal_number(self):
        broker, _ = self.broker({"number": 4, "pull_request": {"url": "..."}})
        with self.assertRaises(WorkspaceError) as caught:
            broker.issue_view({"repository": "acme/infra", "number": 4})
        self.assertIn("pull request", str(caught.exception))
        self.assertIn("proposal view", str(caught.exception))

    def test_a_proposals_comments_come_from_all_three_places_tagged_by_kind(self):
        # GitHub splits one conversation across the conversation tab, inline
        # review comments and review summaries; a caller reading fewer than
        # three ignores requests at random. Each carries where it came from,
        # and an empty-bodied review (an approval) is not an utterance.
        broker, recorder = self.broker(
            {"number": 9, "state": "open"},
            [{"id": 1, "user": {"login": "someone"}, "body": "looks good", "created_at": "2026-01-01T00:00:02Z"}],
            [{"id": 2, "user": {"login": "someone"}, "body": "off by one", "created_at": "2026-01-01T00:00:01Z", "path": "a.yaml", "line": 3}],
            [{"id": 3, "user": {"login": "someone"}, "body": "", "state": "APPROVED", "submitted_at": "2026-01-01T00:00:03Z"},
             {"id": 4, "user": {"login": "someone"}, "body": "summary", "submitted_at": "2026-01-01T00:00:00Z"}],
        )
        answer = broker.proposal_view(
            {"repository": "acme/infra", "number": 9, "comments": True}
        )
        self.assertEqual(
            [(c["kind"], c["body"]) for c in answer["comments"]],
            [("review", "summary"), ("review_comment", "off by one"), ("issue", "looks good")],
        )
        self.assertEqual(answer["comments"][1]["path"], "a.yaml")
        paths = [call[4] for call in recorder.calls[1:]]
        self.assertTrue(any("issues/9/comments" in p for p in paths))
        self.assertTrue(any("pulls/9/comments" in p for p in paths))
        self.assertTrue(any("pulls/9/reviews" in p for p in paths))

    def test_proposal_update_applies_labels_then_patches(self):
        broker, recorder = self.broker([{"name": "a"}], None, {"number": 9, "state": "open"})
        answer = broker.proposal_update(
            {"repository": "acme/infra", "number": 9, "title": "new", "labelsAdd": ["a"], "labelsRemove": ["b"]}
        )
        self.assertEqual(answer["proposal"]["number"], 9)
        # Labels land first so the PATCH's answer is the proposal as it now stands.
        methods = [call[3] for call in recorder.calls]
        self.assertEqual(methods, ["POST", "DELETE", "PATCH"])
        self.assertEqual(recorder.calls[1][4], "repos/acme/infra/issues/9/labels/b")
        self.assertEqual(recorder.calls[2][4], "repos/acme/infra/pulls/9")
        self.assertEqual(json.loads(recorder.stdin[2])["title"], "new")

    def test_a_removal_of_a_label_already_off_does_not_lose_the_rest_of_the_update(self):
        """The 404 is the state the caller asked for, so the PATCH still runs.

        The resolver finishes an issue with one call --
        `{labelsAdd: [status:<terminal>], labelsRemove: [status:in-progress]}`
        -- and the stale sweep may have taken the claim label off first. Letting
        GitHub's 404 out would abort the update before the PATCH, leaving that
        issue with no terminal label. Any other refusal is not the asked-for
        state and is still an error.
        """
        gone = subprocess.CompletedProcess(["gh"], 1, "", "gh: Not Found (HTTP 404)")
        broker, recorder = self.broker([{"name": "a"}], gone, {"number": 9, "state": "open"})
        answer = broker.proposal_update(
            {"repository": "acme/infra", "number": 9, "title": "new", "labelsAdd": ["a"], "labelsRemove": ["b"]}
        )
        self.assertEqual([call[3] for call in recorder.calls], ["POST", "DELETE", "PATCH"])
        self.assertEqual(answer["proposal"]["number"], 9)

        denied = subprocess.CompletedProcess(["gh"], 1, "", "gh: Forbidden (HTTP 403)")
        broker, recorder = self.broker([{"name": "a"}], denied, {"number": 9, "state": "open"})
        with self.assertRaises(WorkspaceError):
            broker.proposal_update(
                {"repository": "acme/infra", "number": 9, "title": "new", "labelsAdd": ["a"], "labelsRemove": ["b"]}
            )
        self.assertEqual([call[3] for call in recorder.calls], ["POST", "DELETE"])

    def test_issue_close_carries_a_neutral_reason(self):
        broker, recorder = self.broker({"number": 5, "state": "closed"})
        broker.issue_close({"repository": "acme/infra", "number": 5, "reason": "not-planned"})
        self.assertEqual(recorder.calls[-1][3], "PATCH")
        self.assertEqual(recorder.body, {"state": "closed", "state_reason": "not_planned"})
        with self.assertRaises(WorkspaceError):
            broker.issue_close({"repository": "acme/infra", "number": 5, "reason": "wontfix"})

    def test_proposal_commits_is_a_listing_of_commits(self):
        broker, _ = self.broker([{"sha": "a" * 40, "commit": {"message": "m", "committer": {"date": "2026-01-01T00:00:00Z"}}}])
        answer = broker.proposal_commits({"repository": "acme/infra", "number": 9})
        self.assertEqual(answer["count"], 1)
        self.assertEqual(answer["commits"][0]["sha"], "a" * 40)
        self.assertEqual(answer["commits"][0]["committed"], "2026-01-01T00:00:00Z")

    def test_proposal_reviews_lists_every_submitted_review_with_its_state(self):
        broker, recorder = self.broker([
            {"id": 1, "state": "CHANGES_REQUESTED", "user": {"login": "alice", "type": "User"}, "body": ""},
            {"id": 2, "state": "PENDING", "user": {"login": "bob", "type": "User"}},
        ])
        answer = broker.proposal_reviews({"repository": "acme/infra", "number": 9})
        self.assertEqual(recorder.calls[-1][4].split("?")[0], "repos/acme/infra/pulls/9/reviews")
        self.assertEqual([(r["state"], r["author"]) for r in answer["reviews"]], [("changes_requested", "alice")])

    def test_acknowledge_reacts_on_comments_and_declines_reviews(self):
        broker, recorder = self.broker({"id": 1, "content": "eyes"})
        answer = broker.proposal_acknowledge(
            {"repository": "acme/infra", "number": 9, "comment": {"id": 44, "kind": "review_comment"}}
        )
        self.assertTrue(answer["acknowledged"])
        self.assertEqual(recorder.calls[-1][4], "repos/acme/infra/pulls/comments/44/reactions")
        answer = broker.proposal_acknowledge(
            {"repository": "acme/infra", "number": 9, "comment": {"id": 45, "kind": "review"}}
        )
        self.assertFalse(answer["acknowledged"])
        self.assertEqual(len(recorder.calls), 1)

    def test_label_ensure_creates_on_404_and_updates_otherwise(self):
        missing = subprocess.CompletedProcess(["gh"], 1, "", "gh: Not Found (HTTP 404)")
        broker, recorder = self.broker(missing, {"name": "x", "color": "fbca04"})
        answer = broker.label_ensure({"repository": "acme/infra", "name": "x", "color": "#fbca04"})
        self.assertEqual([c[3] for c in recorder.calls], ["GET", "POST"])
        self.assertEqual(answer["label"]["name"], "x")
        self.assertEqual(recorder.body["color"], "fbca04")
        broker, recorder = self.broker({"name": "x"}, {"name": "x", "color": "000000"})
        broker.label_ensure({"repository": "acme/infra", "name": "x", "color": "000000"})
        self.assertEqual([c[3] for c in recorder.calls], ["GET", "PATCH"])

    def test_label_ensure_writes_nothing_when_the_label_is_unchanged(self):
        # GitHub answers the colour in lower case and an empty description as
        # null; neither is a change, so no PATCH follows the read.
        held = {"name": "audit:x", "color": "1d76db", "description": None}
        broker, recorder = self.broker(held)
        answer = broker.label_ensure(
            {"repository": "acme/infra", "name": "audit:x", "color": "#1D76DB", "description": ""}
        )
        self.assertEqual([c[3] for c in recorder.calls], ["GET"])
        self.assertEqual(answer["label"], {"name": "audit:x", "color": "1d76db", "description": ""})
        held = {"name": "audit:x", "color": "1d76db", "description": "Findings"}
        broker, recorder = self.broker(held)
        broker.label_ensure(
            {"repository": "acme/infra", "name": "audit:x", "color": "1d76db", "description": "Findings"}
        )
        self.assertEqual([c[3] for c in recorder.calls], ["GET"])

    def test_label_ensure_patches_a_changed_description_or_name(self):
        for held in (
            {"name": "audit:x", "color": "1d76db", "description": "Old"},
            {"name": "Audit:X", "color": "1d76db", "description": "Findings"},
        ):
            with self.subTest(held=held):
                broker, recorder = self.broker(held, held)
                broker.label_ensure(
                    {"repository": "acme/infra", "name": "audit:x", "color": "1d76db", "description": "Findings"}
                )
                self.assertEqual([c[3] for c in recorder.calls], ["GET", "PATCH"])

    def test_identity_reads_the_login_from_the_cli_and_the_permission_from_the_api(self):
        status = subprocess.CompletedProcess(
            ["gh"], 0, "", "github.com\n  ✓ Logged in to github.com account kube-agents[bot] (keyring)\n"
        )
        broker, recorder = self.broker(status, {"permission": "write"})
        answer = broker.identity({"repository": "acme/infra"})
        self.assertEqual(answer["identity"]["login"], "kube-agents[bot]")
        # The credential's own standing is not asked of the permission endpoint
        # (an App is not a collaborator there): unknown, and one call made.
        self.assertIsNone(answer["identity"]["canWrite"])
        self.assertEqual(recorder.calls[0][1:3], ["auth", "status"])
        self.assertEqual(len(recorder.calls), 1)
        broker, recorder = self.broker(status, {"permission": "write"})
        answer = broker.identity({"repository": "acme/infra", "login": "kube-agents[bot]"})
        self.assertTrue(answer["identity"]["canWrite"])
        self.assertIn("collaborators/kube-agents%5Bbot%5D/permission", recorder.calls[1][4])
        # A login nobody knows is a definitive no; a broker fault is unknown.
        gone = subprocess.CompletedProcess(["gh"], 1, "", "gh: Not Found (HTTP 404)")
        broker, _ = self.broker(status, gone)
        self.assertFalse(broker.identity({"repository": "acme/infra", "login": "stranger"})["identity"]["canWrite"])
        broken = subprocess.CompletedProcess(["gh"], 1, "", "connect: timeout")
        broker, _ = self.broker(status, broken)
        self.assertIsNone(broker.identity({"repository": "acme/infra", "login": "stranger"})["identity"]["canWrite"])

    def test_a_login_lookup_that_failed_is_not_an_empty_login(self):
        """The two are one string apart in the output and worlds apart in meaning.

        Empty is an answer -- an installation token cannot always introspect
        itself -- and every caller reads it as "do not compare". A call that
        timed out or was throttled prints no login either, so reading the
        output without the exit code turns an outage into that answer, and the
        comparisons it governs quietly stop happening.
        """
        timed_out = subprocess.CompletedProcess(["gh"], 124, "", "")
        broker, recorder = self.broker(timed_out)
        with self.assertRaises(WorkspaceError) as caught:
            broker.identity({"repository": "acme/infra"})
        self.assertEqual(caught.exception.fields.get("code"), "FORGE_CALL_FAILED")
        self.assertEqual(recorder.calls[0][1:3], ["auth", "status"])
        silent = subprocess.CompletedProcess(
            ["gh"], 0, "", "github.com\n  - Active account: true\n"
        )
        broker, _ = self.broker(silent)
        self.assertEqual(broker.identity({"repository": "acme/infra"})["identity"]["login"], "")

    def test_a_credential_the_forge_rejected_is_not_a_call_that_failed(self):
        """The other non-zero exit of `auth status`, and it is not transient.

        A revoked or expired token exits 1 with the CLI saying so in prose --
        there is no `(HTTP 401)` to parse, because the CLI phrases that answer
        itself. Read as `FORGE_CALL_FAILED` it comes back as "the forge did not
        answer ... one retry is reasonable", and `identity` is the first call an
        install makes: `github_scan_gate.sweep_pull_requests` asks
        `viewer_login` of every managed repository before it asks anything
        else, so a dead credential reported that way names a forge outage on
        every repository, every tick, and the 401 a later verb would have
        produced is never reached.
        """
        for output in (
            "github.com\n  X github.com: authentication failed\n"
            "  - The github.com token in GH_TOKEN is invalid.\n",
            "gh: Bad credentials\n",
        ):
            with self.subTest(output=output.splitlines()[-1]):
                revoked = subprocess.CompletedProcess(["gh"], 1, "", output)
                broker, _ = self.broker(revoked)
                with self.assertRaises(WorkspaceError) as caught:
                    broker.identity({"repository": "acme/infra"})
                self.assertEqual(
                    caught.exception.fields.get("code"), "FORGE_UNAUTHENTICATED"
                )
        # And a throttle of the validation call `auth status` makes of its own
        # accord still says what it is: the status the CLI printed wins over the
        # default the absence of one stands for.
        throttled = subprocess.CompletedProcess(
            ["gh"], 1, "", "gh: API rate limit exceeded (HTTP 429)\n"
        )
        broker, _ = self.broker(throttled)
        with self.assertRaises(WorkspaceError) as caught:
            broker.identity({"repository": "acme/infra"})
        self.assertEqual(caught.exception.fields.get("code"), "FORGE_RATE_LIMITED")

    def test_identity_asks_about_the_app_account_when_the_login_is_a_bots(self):
        """`bot` puts the suffix back that the translation took off.

        Asked about the bare `renovate`, the permission endpoint answers for
        the *user* of that name -- "is not a user" (404), or a stranger's
        permission -- and never for the App `renovate[bot]` that wrote the
        comment. Seen against the real API: `github-actions[bot]` answers
        `none`; `github-actions` answers 404.
        """
        status = subprocess.CompletedProcess(
            ["gh"], 0, "", "github.com\n  ✓ Logged in to github.com account kube-agents[bot] (keyring)\n"
        )
        broker, recorder = self.broker(status, {"permission": "none"})
        answer = broker.identity({"repository": "acme/infra", "login": "renovate", "bot": True})
        self.assertFalse(answer["identity"]["canWrite"])
        self.assertIn("collaborators/renovate%5Bbot%5D/permission", recorder.calls[1][4])
        # Not doubled when the caller already had the suffix.
        broker, recorder = self.broker(status, {"permission": "none"})
        broker.identity({"repository": "acme/infra", "login": "renovate[bot]", "bot": True})
        self.assertIn("collaborators/renovate%5Bbot%5D/permission", recorder.calls[1][4])
        # And without the flag, the user is the one asked about.
        broker, recorder = self.broker(status, {"permission": "write"})
        broker.identity({"repository": "acme/infra", "login": "renovate"})
        self.assertIn("collaborators/renovate/permission", recorder.calls[1][4])
        broker, _ = self.broker(status)
        with self.assertRaises(WorkspaceError):
            broker.identity({"repository": "acme/infra", "login": "renovate", "bot": "yes"})

    def test_a_listing_asks_for_the_page_it_was_given(self):
        """The two listings a caller reads to the end take a page; the first is implicit.

        A proposal's commits are one call at the caller's own page size, up to
        the 250 GitHub serves: a caller's third page of thirty is GitHub's
        third page of thirty.
        """
        broker, recorder = self.broker([])
        broker.proposal_commits({"repository": "acme/infra", "number": 9})
        self.assertNotIn("&page=", recorder.path)
        broker, recorder = self.broker([])
        broker.proposal_commits({"repository": "acme/infra", "number": 9, "page": 3})
        self.assertEqual(["repos/acme/infra/pulls/9/commits?per_page=30&page=3"], [c[4] for c in recorder.calls])
        broker, recorder = self.broker([])
        broker.proposal_list({"repository": "acme/infra", "page": 2})
        self.assertIn("&page=2", recorder.path)
        broker, recorder = self.broker([])
        with self.assertRaises(WorkspaceError):
            broker.proposal_list({"repository": "acme/infra", "page": 0})
        self.assertEqual(recorder.calls, [])

    # The answer of the read of the repository, which comes before a list by branch.
    THE_REPOSITORY = {"full_name": "acme/infra"}

    def test_proposal_list_asks_for_one_branch_rather_than_filtering_a_page(self):
        broker, recorder = self.broker(self.THE_REPOSITORY, [])
        broker.proposal_list({"repository": "acme/infra", "source": "platform-agent/fix"})
        self.assertEqual(["repos/acme/infra"], [call[4] for call in recorder.calls[:-1]])
        asked = recorder.calls[-1][4]
        self.assertIn("repos/acme/infra/pulls", asked)
        # Owner-qualified, so a fork carrying the same branch name cannot
        # answer for this repository's proposal.
        self.assertIn("head=acme%3Aplatform-agent%2Ffix", asked)

    def test_proposal_list_by_label_reads_the_issues_endpoint_not_search(self):
        # Search lags a write: a sweep that opened a proposal a second ago and
        # lists again must find it, or it opens a second one.
        def pull(number, branch, base="main", owner="acme"):
            return {
                "number": number,
                "state": "open",
                "user": {"login": "u"},
                "head": {"ref": branch, "sha": "abc", "repo": {"full_name": f"{owner}/infra"}},
                "base": {"ref": base},
                "closed_at": None,
            }

        page = [
            {"number": 3, "pull_request": {}},
            {"number": 4},  # an issue carrying the same labels
            {"number": 5, "pull_request": {}},
        ]
        newest = [pull(5, "fix", owner="fork"), pull(3, "fix")]
        broker, recorder = self.broker(page, newest)
        answer = broker.proposal_list(
            {
                "repository": "acme/infra",
                "state": "all",
                "labels": ["audit:a1", "audit:remediation"],
            }
        )
        asked = urllib.parse.unquote(recorder.calls[0][4])
        self.assertTrue(asked.startswith("repos/acme/infra/issues?"))
        self.assertIn("labels=audit:a1,audit:remediation", asked)
        self.assertIn("state=all", asked)
        self.assertNotIn("head=", asked)
        # The pull requests are read back for their heads; the issue is not.
        self.assertEqual(len(recorder.calls), 2)
        scan = urllib.parse.unquote(recorder.calls[1][4])
        self.assertTrue(scan.startswith("repos/acme/infra/pulls?"))
        self.assertIn("state=all", scan)
        self.assertEqual([p["number"] for p in answer["proposals"]], [3, 5])
        self.assertEqual(answer["proposals"][0]["closed"], "")

    def test_a_labelled_source_filter_asks_for_the_branch_and_matches_labels_here(self):
        # Review finding: with labels, the branch was matched against one page
        # of the label's newest hits, so on a label with more carriers than
        # the limit an older branch's proposal answered as absent. The branch
        # is the narrower question: ask `/pulls` for it exactly, as the
        # unlabelled path does, and match the labels on what comes back.
        def pull(number, labels):
            return {
                "number": number,
                "state": "open",
                "user": {"login": "u"},
                "head": {"ref": "fix", "sha": "abc", "repo": {"full_name": "acme/infra"}},
                "base": {"ref": "main"},
                "closed_at": None,
                "labels": [{"name": name} for name in labels],
            }

        broker, recorder = self.broker(
            self.THE_REPOSITORY, [pull(9, ["other"]), pull(3, ["Audit:A1", "audit:remediation"])]
        )
        answer = broker.proposal_list(
            {
                "repository": "Acme/infra",
                "state": "all",
                "labels": ["audit:a1", "audit:remediation"],
                "source": "fix",
                "limit": 1,
            }
        )
        # The read of the repository, then one list call. The name of the
        # request differs from the name of the answer only by letter case.
        self.assertEqual(len(recorder.calls), 2)
        self.assertEqual("repos/Acme/infra", recorder.calls[0][4])
        asked = urllib.parse.unquote(recorder.calls[1][4])
        self.assertTrue(asked.startswith("repos/Acme/infra/pulls?"), asked)
        self.assertIn("head=Acme:fix", asked)
        # A full page, cut to the limit after the labels are matched: a limit
        # of one asked of the forge would return only the unlabelled newer one.
        self.assertIn("per_page=100", asked)
        # GitHub matches label names without regard to case, as the issues
        # filter this stands in for does.
        self.assertEqual([p["number"] for p in answer["proposals"]], [3])

    def test_a_labelled_source_filter_pages_through_the_matches(self):
        # Review finding: the caller's page went to the forge with a page size
        # of a hundred, so page 2 was the branch's proposals 101-200 and the
        # matches between the limit and a hundred were unreachable.
        def pull(number):
            return {
                "number": number,
                "state": "closed",
                "user": {"login": "u"},
                "head": {"ref": "fix", "sha": "abc", "repo": {"full_name": "acme/infra"}},
                "base": {"ref": "main"},
                "closed_at": None,
                "labels": [{"name": "audit:a1"}],
            }

        nodes = [pull(n) for n in range(10, 0, -1)]
        query = {"repository": "acme/infra", "state": "all", "labels": ["audit:a1"], "source": "fix", "limit": 4}
        first, recorder = self.broker(self.THE_REPOSITORY, nodes)
        answer = first.proposal_list(query)
        self.assertEqual([p["number"] for p in answer["proposals"]], [10, 9, 8, 7])
        self.assertTrue(answer["truncated"])
        second, recorder = self.broker(self.THE_REPOSITORY, nodes)
        answer = second.proposal_list({**query, "page": 2})
        self.assertNotRegex(urllib.parse.unquote(recorder.calls[1][4]), r"[?&]page=")
        self.assertEqual([p["number"] for p in answer["proposals"]], [6, 5, 4, 3])
        self.assertTrue(answer["truncated"])
        third, _ = self.broker(self.THE_REPOSITORY, nodes)
        answer = third.proposal_list({**query, "page": 3})
        self.assertEqual([p["number"] for p in answer["proposals"]], [2, 1])
        self.assertFalse(answer["truncated"])

    def test_a_labelled_source_filter_reads_past_the_branchs_newest_hundred(self):
        # Review finding: one request of the branch's newest hundred left the
        # older matches unreachable, and every page answered truncated, so a
        # caller reading until truncated is false never stopped.
        def pull(number, labels):
            return {
                "number": number,
                "state": "closed",
                "user": {"login": "u"},
                "head": {"ref": "fix", "sha": "abc", "repo": {"full_name": "acme/infra"}},
                "base": {"ref": "main"},
                "closed_at": None,
                "labels": [{"name": name} for name in labels],
            }

        newest = [pull(n, ["audit:a1"] if n == 150 else []) for n in range(150, 50, -1)]
        older = [pull(n, ["audit:a1"]) for n in (40, 30)]
        query = {"repository": "acme/infra", "state": "all", "labels": ["audit:a1"], "source": "fix", "limit": 2}
        broker, recorder = self.broker(self.THE_REPOSITORY, newest, older)
        answer = broker.proposal_list(query)
        self.assertEqual([p["number"] for p in answer["proposals"]], [150, 40])
        self.assertTrue(answer["truncated"])
        self.assertRegex(urllib.parse.unquote(recorder.calls[2][4]), r"[?&]page=2(&|$)")
        broker, _ = self.broker(self.THE_REPOSITORY, newest, older)
        answer = broker.proposal_list({**query, "page": 2})
        self.assertEqual([p["number"] for p in answer["proposals"]], [30])
        self.assertFalse(answer["truncated"])

    @staticmethod
    def labelled(numbers):
        return [{"number": n, "pull_request": {}} for n in numbers]

    @staticmethod
    def pulls(numbers):
        return [
            {"number": n, "state": "closed", "head": {"ref": f"b{n}"}, "base": {"ref": "main"}}
            for n in numbers
        ]

    def test_a_label_a_stream_has_used_for_years_costs_pages_not_proposals(self):
        # A hundred hits on the label, all among the newest hundred and fifty
        # pull requests: two pages of `/pulls`, not a hundred reads.
        hits = list(range(250, 150, -1))
        broker, recorder = self.broker(
            self.labelled(hits), self.pulls(range(250, 150, -1)), self.pulls(range(150, 100, -1))
        )
        answer = broker.proposal_list(
            {"repository": "acme/infra", "state": "all", "labels": ["audit:a1"], "limit": 100}
        )
        self.assertEqual([p["number"] for p in answer["proposals"]], hits)
        self.assertEqual(len(recorder.calls), 2)

    def test_a_few_old_hits_in_a_busy_repository_are_read_one_at_a_time(self):
        # Two hits far back: one page of `/pulls` is all the scan is allowed,
        # and what it did not find is read directly.
        broker, recorder = self.broker(
            self.labelled([40, 12]),
            self.pulls(range(900, 800, -1)),
            self.pulls([40])[0],
            self.pulls([12])[0],
        )
        answer = broker.proposal_list(
            {"repository": "acme/infra", "state": "all", "labels": ["audit:a1"]}
        )
        self.assertEqual([p["number"] for p in answer["proposals"]], [40, 12])
        self.assertEqual(
            [c[4] for c in recorder.calls[2:]],
            ["repos/acme/infra/pulls/40", "repos/acme/infra/pulls/12"],
        )

    def test_a_labelled_listing_is_truncated_on_what_the_forge_sent(self):
        # A full page that filters down to fewer proposals still has a next page.
        broker, _ = self.broker([{"number": 4}, {"number": 6}])
        answer = broker.proposal_list(
            {"repository": "acme/infra", "labels": ["audit:a1"], "limit": 2}
        )
        self.assertEqual(answer["proposals"], [])
        self.assertTrue(answer["truncated"])

    def test_issue_list_with_a_query_goes_through_search(self):
        broker, recorder = self.broker({"items": [{"number": 1, "title": "t", "state": "open", "user": {"login": "u"}}]})
        answer = broker.issue_list({"repository": "acme/infra", "query": "drift", "labels": ["kind/bug"]})
        self.assertEqual(recorder.calls[-1][4].split("?")[0], "search/issues")
        self.assertIn("repo%3Aacme%2Finfra", recorder.calls[-1][4])
        self.assertIn("is%3Aissue", recorder.calls[-1][4])
        self.assertEqual(answer["count"], 1)

    def test_issue_list_excludes_labels_at_the_forge_not_on_the_page(self):
        # No query text, only an exclusion: it still has to leave the plain
        # listing endpoint, because that endpoint can say which labels an issue
        # must carry but not which it must not. A poller watching a queue for
        # unclaimed work asks exactly this and nothing else.
        broker, recorder = self.broker({"items": []})
        broker.issue_list(
            {
                "repository": "acme/infra",
                "labels": ["kind/bug"],
                "excludeLabels": ["status:in-progress", "agent:ignore"],
            }
        )
        asked = urllib.parse.unquote_plus(recorder.calls[-1][4])
        self.assertTrue(asked.startswith("search/issues"))
        self.assertIn('label:"kind/bug"', asked)
        self.assertIn('-label:"status:in-progress"', asked)
        self.assertIn('-label:"agent:ignore"', asked)

    def test_the_search_path_orders_its_page_the_way_the_listing_does(self):
        # Left alone this endpoint answers in relevance order, which is not an
        # order a caller can predict and not the one the plain listing uses --
        # so the same verb would hand back differently ordered pages depending
        # on whether a filter was present, and `truncated` would mean a
        # different thing in each.
        broker, recorder = self.broker({"items": []})
        broker.issue_list({"repository": "acme/infra", "query": "drift"})
        asked = recorder.calls[-1][4]
        self.assertIn("sort=created", asked)
        self.assertIn("order=desc", asked)

    def test_a_diff_is_asked_for_by_media_type_and_returned_raw(self):
        broker, recorder = self.broker({"number": 9}, "diff --git a/x b/x\n", {"number": 9})
        answer = broker.proposal_view(
            {"repository": "acme/infra", "number": 9, "diff": True}
        )
        self.assertTrue(answer["diff"].startswith("diff --git"))
        self.assertIn("Accept: application/vnd.github.v3.diff", recorder.calls[-1])
        # gh 2.106 refuses a raw body with ESC or a C1 character unless told
        # to print it; a diff can hold either.
        self.assertIn("--allow-escape-sequences", recorder.calls[-1])
        broker.proposal_view({"repository": "acme/infra", "number": 9})
        self.assertNotIn("--allow-escape-sequences", recorder.calls[-1])

    def test_the_diff_read_alone_lets_gh_print_escape_sequences(self):
        # `gh api` refuses a raw body that holds a terminal escape sequence
        # unless told otherwise, and a diff holds one whenever a changed file
        # does. The flag goes on the raw read and on no JSON read beside it.
        diff = "diff --git a/x b/x\n+\x1b[31mred\x1b[0m\n"
        broker, recorder = self.broker({"number": 9}, diff)
        answer = broker.proposal_view(
            {"repository": "acme/infra", "number": 9, "diff": True}
        )
        self.assertEqual(answer["diff"], diff)
        api_calls = [call for call in recorder.calls if call[:2] == ["gh", "api"]]
        flagged = [call for call in api_calls if "--allow-escape-sequences" in call]
        self.assertEqual(flagged, [api_calls[-1]])
        self.assertIn("Accept: application/vnd.github.v3.diff", flagged[0])
        self.assertEqual(flagged[0].count("--allow-escape-sequences"), 1)

    def test_no_json_verb_passes_the_escape_sequence_flag(self):
        broker, recorder = self.broker({"number": 9}, {"items": []}, {"number": 3})
        broker.proposal_view({"repository": "acme/infra", "number": 9})
        broker.issue_list({"repository": "acme/infra", "query": "drift"})
        broker.issue_view({"repository": "acme/infra", "number": 3})
        self.assertTrue(recorder.calls)
        for call in recorder.calls:
            self.assertNotIn("--allow-escape-sequences", call)

    def test_the_forge_s_own_reason_reaches_the_caller(self):
        failed = subprocess.CompletedProcess(
            ["gh"], 1, "", "gh: Validation Failed (HTTP 422)\nno commits between\n"
        )
        broker, _ = self.broker(failed)
        with self.assertRaises(WorkspaceError) as caught:
            broker.proposal_create(
                {
                    "repository": "acme/infra",
                    "source": "a",
                    "target": "main",
                    "title": "t",
                }
            )
        self.assertEqual(caught.exception.status, 422)
        self.assertEqual(caught.exception.fields.get("code"), "FORGE_REJECTED")
        detail = caught.exception.fields.get("detail")
        self.assertIn("Validation Failed", detail)
        # Review finding: the line that names the reason used to be dropped.
        self.assertIn("no commits between", detail)

    def test_the_reason_in_the_api_s_json_body_reaches_the_caller(self):
        # `gh api` prints the API's JSON body on stdout when the call is
        # refused; the field the guidance tells the agent to fix is in there.
        failed = subprocess.CompletedProcess(
            ["gh"], 1,
            '{"message": "Validation Failed", "errors": [{"resource": "PullRequest", '
            '"code": "custom", "message": "A pull request already exists for acme:fix."}]}',
            "gh: Validation Failed (HTTP 422)\n",
        )
        broker, _ = self.broker(failed)
        with self.assertRaises(WorkspaceError) as caught:
            broker.proposal_create(
                {"repository": "acme/infra", "source": "fix", "target": "main", "title": "t"}
            )
        self.assertEqual(caught.exception.status, 422)
        self.assertIn("A pull request already exists for acme:fix.", caught.exception.fields.get("detail"))

    def test_failures_that_want_different_actions_are_told_apart(self):
        # A missing scope and a throttle are both HTTP 403 from GitHub, and the
        # agent should wait out one and stop on the other. If this test ever
        # collapses to one code, the caller has lost the ability to choose.
        cases = [
            ("gh: Bad credentials (HTTP 401)", 401, "FORGE_UNAUTHENTICATED"),
            ("gh: Resource not accessible (HTTP 403)", 403, "FORGE_FORBIDDEN"),
            ("gh: API rate limit exceeded (HTTP 403)", 429, "FORGE_RATE_LIMITED"),
            ("gh: secondary rate limit (HTTP 429)", 429, "FORGE_RATE_LIMITED"),
            ("gh: Not Found (HTTP 404)", 404, "FORGE_NOT_FOUND"),
            # 422 is the other status GitHub spends twice. `search/issues`
            # answers it, not 404, for a repository that is gone or that this
            # credential cannot see -- so the filtered half of `issue_list`
            # has to report the same fault as the unfiltered half, or an
            # operator is told to fix a field that does not exist.
            (
                "gh: The listed users and repositories cannot be searched "
                "either because the resources do not exist or you do not have "
                "permission to view them. (HTTP 422)",
                404,
                "FORGE_NOT_FOUND",
            ),
            ("gh: Validation Failed (HTTP 422)", 422, "FORGE_REJECTED"),
            ("gh: Conflict (HTTP 409)", 409, "FORGE_CONFLICT"),
            ("gh: Server Error (HTTP 500)", 503, "FORGE_UNAVAILABLE"),
            ("gh: Bad Gateway (HTTP 502)", 503, "FORGE_UNAVAILABLE"),
            ("dial tcp: no such host", 502, "FORGE_CALL_FAILED"),
        ]
        for output, status, code in cases:
            with self.subTest(output=output):
                broker, _ = self.broker(
                    subprocess.CompletedProcess(["gh"], 1, "", output)
                )
                with self.assertRaises(WorkspaceError) as caught:
                    broker.issue_list({"repository": "acme/infra"})
                self.assertEqual(caught.exception.status, status)
                self.assertEqual(caught.exception.fields.get("code"), code)
                self.assertEqual(caught.exception.fields.get("detail"), output)

    def test_a_non_json_answer_is_a_forge_failure_not_a_traceback(self):
        broker, _ = self.broker(subprocess.CompletedProcess(["gh"], 0, "<html>", ""))
        with self.assertRaises(WorkspaceError) as caught:
            broker.issue_list({"repository": "acme/infra"})
        self.assertEqual(caught.exception.fields.get("code"), "FORGE_CALL_FAILED")

    def test_every_credentialed_verb_refreshes_first(self):
        broker, _ = self.broker([], {"number": 1}, {"number": 1})
        broker.issue_list({"repository": "acme/infra"})
        broker.issue_comment({"repository": "acme/infra", "number": 1, "body": "hi"})
        broker.proposal_comment({"repository": "acme/infra", "number": 1, "body": "hi"})
        self.assertEqual(self.minted, [("github", "acme/infra")] * 3)

    def test_a_verb_that_calls_several_times_refreshes_once(self):
        # A proposal's comments are three endpoints; the credential is made
        # current once for the request, not once per call.
        broker, recorder = self.broker({"number": 9}, [], [], [])
        broker.proposal_view(
            {"repository": "acme/infra", "number": 9, "comments": True}
        )
        self.assertEqual(len(recorder.calls), 4)
        self.assertEqual(self.minted, [("github", "acme/infra")])

    def test_an_unserved_forge_refuses_the_collaboration_verbs_by_name(self):
        broker, recorder = self.broker()
        with self.assertRaises(ForgeUnsupported) as caught:
            broker.issue_list({"repository": "https://gitlab.com/acme/infra"})
        self.assertEqual(caught.exception.status, 501)
        self.assertIn("gitlab", str(caught.exception))
        # And nothing was constructed for it on the way to the refusal.
        self.assertEqual(recorder.calls, [])
        self.assertEqual(self.minted, [])


# ---------------------------------------------------------------------------
# routing
# ---------------------------------------------------------------------------


class ForgeWithoutLabelsTest(unittest.TestCase):
    """A forge that declares no labels refuses every label field by name.

    The refusal is the broker's, before the forge is called, so a forge
    package never has to remember to refuse one, and a filter it would have
    ignored never answers a different set of proposals.
    """

    REPO = "local.test/acme/infra"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.broker = VcsBroker(Path(self.tmp.name) / "scratch", git_runner=git_runner)
        self.forge = NoLabelsNoIssuesForge(Path(self.tmp.name) / "forges")
        self.broker.registry.hosts["local.test"] = self.forge

    def refused(self, call, payload):
        with self.assertRaises(providers.LabelsUnsupported) as caught:
            call({"repository": self.REPO, **payload})
        self.assertEqual(caught.exception.status, 501)
        self.assertEqual(caught.exception.fields.get("code"), "LABELS_UNSUPPORTED")
        return caught.exception

    def test_capabilities_say_there_are_no_labels_and_no_issues(self):
        answer = self.broker.capabilities({"repository": self.REPO})
        self.assertIs(answer["labels"], False)
        for verb in providers.ISSUE_VERBS:
            self.assertNotIn(verb, answer["verbs"])
        self.assertNotIn("label-ensure", answer["verbs"])

    def test_github_and_gitlab_declare_labels(self):
        self.assertIs(self.broker.capabilities({"repository": "acme/infra"})["labels"], True)
        for forge in providers.AVAILABLE:
            with self.subTest(forge=forge.name):
                # Bitbucket Cloud, Bitbucket Data Center, and Azure DevOps have
                # no broker-managed labels; every other forge does.
                self.assertIs(forge.labels, not (forge.name.startswith("bitbucket") or forge.name == "azure-devops"))

    def test_every_label_field_is_refused_before_the_forge_is_called(self):
        cases = (
            (self.broker.proposal_list, {"labels": ["audit:x"]}, "labels"),
            (self.broker.proposal_list, {"excludeLabels": ["skip"]}, "excludeLabels"),
            (self.broker.proposal_create, {"source": "b", "title": "t", "labels": ["x"]}, "labels"),
            (self.broker.proposal_update, {"number": 1, "labelsAdd": ["x"]}, "labelsAdd"),
            (self.broker.proposal_update, {"number": 1, "labelsRemove": ["x"]}, "labelsRemove"),
        )
        for call, payload, field in cases:
            with self.subTest(field=field, verb=call.__name__):
                refusal = self.refused(call, payload)
                self.assertIn(field, str(refusal))
        self.assertEqual([], self.forge.received)

    def test_label_ensure_is_refused_with_the_labels_code(self):
        # Not `FORGE_UNSUPPORTED`: the agent side reads that code as "no forge
        # serves this host", and this host is served.
        self.refused(self.broker.label_ensure, {"name": "audit:x"})

    def test_an_empty_label_field_is_no_label_and_passes(self):
        self.broker.proposal_list({"repository": self.REPO, "labels": None, "excludeLabels": []})
        self.broker.proposal_update({"repository": self.REPO, "number": 1, "labelsAdd": [], "body": "b"})
        self.assertEqual(["proposal-list", "proposal-update"], [verb for verb, _ in self.forge.received])

    def test_an_issue_verb_is_refused_as_unsupported(self):
        with self.assertRaises(ForgeUnsupported) as caught:
            self.broker.issue_list({"repository": self.REPO})
        self.assertEqual(caught.exception.fields.get("code"), "FORGE_UNSUPPORTED")

    def test_an_unserved_verb_with_a_label_names_the_missing_verb_first(self):
        # Review: the label was refused first, which sent the caller to drop
        # the label and then meet the real gap on the second call.
        for call, payload in (
            (self.broker.issue_list, {"labels": ["agent:delivery-watch"]}),
            (self.broker.issue_create, {"title": "t", "labels": ["x"]}),
        ):
            with self.subTest(verb=call.__name__):
                with self.assertRaises(ForgeUnsupported) as caught:
                    call({"repository": self.REPO, **payload})
                self.assertEqual(caught.exception.fields.get("code"), "FORGE_UNSUPPORTED")

    def test_an_unconfigured_forge_names_what_is_missing_not_labels(self):
        # gitlab.com on an install with no GitLab: the stub's own gap wins.
        with self.assertRaises(ForgeUnsupported) as caught:
            self.broker.label_ensure({"repository": "https://gitlab.com/a/b", "name": "x"})
        self.assertEqual(caught.exception.fields.get("code"), "FORGE_UNSUPPORTED")
        with self.assertRaises(ForgeUnsupported) as caught:
            self.broker.proposal_list({"repository": "https://gitlab.com/a/b", "labels": ["x"]})
        self.assertEqual(caught.exception.fields.get("code"), "FORGE_UNSUPPORTED")

    def test_a_forge_with_labels_receives_them(self):
        forge = LabelledLocalForge(Path(self.tmp.name) / "forges")
        self.broker.registry.hosts["local.test"] = forge
        self.broker.proposal_list({"repository": self.REPO, "labels": ["audit:x"]})
        self.broker.label_ensure({"repository": self.REPO, "name": "audit:x"})
        self.assertEqual(
            [("proposal-list", ["audit:x"]), ("label-ensure", None)],
            [(verb, payload.get("labels")) for verb, payload in forge.received],
        )


class IdentityWithoutCurrentUserRouteTest(unittest.TestCase):
    """`identity` for a token whose API has no current-user call, or refuses it."""

    REPO = "local.test/acme/infra"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.broker = VcsBroker(Path(self.tmp.name) / "scratch", git_runner=git_runner)

    def register(self, forge):
        self.broker.registry.hosts["local.test"] = forge
        return forge

    def test_a_configured_identity_answers_without_a_transport(self):
        forge = self.register(LocalForge(Path(self.tmp.name)))
        forge.identity = "kube-agents-bot"
        answer = self.broker.identity({"repository": self.REPO})
        self.assertEqual("kube-agents-bot", answer["identity"]["login"])

    def test_a_forge_that_must_name_itself_and_cannot_refuses(self):
        forge = self.register(LocalForge(Path(self.tmp.name)))
        forge.identity_required = True
        self.broker._transport = lambda _forge, _repo: Nameless()
        with self.assertRaises(providers.IdentityUnknown) as caught:
            self.broker.identity({"repository": self.REPO})
        self.assertEqual(caught.exception.fields.get("code"), "FORGE_IDENTITY_UNKNOWN")
        self.assertEqual(caught.exception.status, 502)

    def test_a_forge_that_may_not_know_still_answers_empty(self):
        # The behaviour every forge had before, and GitHub's and GitLab's now.
        self.register(LocalForge(Path(self.tmp.name)))
        self.broker._transport = lambda _forge, _repo: Nameless()
        self.assertEqual("", self.broker.identity({"repository": self.REPO})["identity"]["login"])

    def test_the_forge_s_own_lookup_answers_and_the_route_is_not_asked(self):
        self.register(AskingForge(Path(self.tmp.name)))
        transport = ApiOnly({"uuid": "{7c1d}"})
        self.broker._transport = lambda _forge, _repo: transport
        answer = self.broker.identity({"repository": self.REPO})
        self.assertEqual("{7c1d}", answer["identity"]["login"])
        self.assertEqual([("GET", "user")], transport.calls)

    def test_the_forge_s_own_lookup_with_no_login_refuses(self):
        self.register(AskingForge(Path(self.tmp.name)))
        self.broker._transport = lambda _forge, _repo: ApiOnly({})
        with self.assertRaises(providers.IdentityUnknown):
            self.broker.identity({"repository": self.REPO})

    def test_github_and_gitlab_do_not_require_an_identity(self):
        for forge in providers.AVAILABLE:
            with self.subTest(forge=forge.name):
                # Bitbucket and Azure DevOps tokens always act as an account,
                # so an unknown login there is a fault; GitHub and GitLab keep
                # "" as "do not compare".
                self.assertIs(forge.identity_required, forge.name.startswith("bitbucket") or forge.name == "azure-devops")
                self.assertEqual("", forge.identity)


class FileUrlForge(LocalForge):
    """`LocalForge` reached by a `file://` URL.

    git ignores `--depth` for a clone from a plain path ("use file://
    instead"), so the snapshot tests use this one to see the depth hold.
    """

    def clone_url(self, repo: str) -> str:
        return (self.root / repo).as_uri()


class ReadOnlyCredential(RecordingCredential):
    """What a forge's `read_credential` hands back in these tests: a recorder."""


class ContextReadingForge(FileUrlForge):
    """A forge with a read-only credential, so the context row has one to present."""

    def __init__(self, root, minted=None, read_config=()):
        super().__init__(root, minted)
        self.read_ensured: list[str] = []
        self.read_config = tuple(read_config)

    def read_credential(self, repo):
        credential = ReadOnlyCredential(self.read_ensured)
        credential.config = self.read_config
        return credential


def tar_names(answer: dict) -> list[str]:
    data = base64.b64decode(answer["archiveBase64"])
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        return archive.getnames()


def tar_text(answer: dict, name: str) -> str:
    data = base64.b64decode(answer["archiveBase64"])
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        return archive.extractfile(name).read().decode()


class SnapshotTest(unittest.TestCase):
    """`snapshot`: one revision's tree as a tar, by real git against a bare repository."""

    commit_in = RepositoryVerbTest.commit_in
    REPOSITORY = "local.test/acme/infra"
    HELPER_CLEARED = ("credential.helper", "")

    def setUp(self):
        RepositoryVerbTest.setUp(self)
        # A second revision on main, so a full clone and a depth-1 clone differ.
        (self.seed / "manifests").mkdir()
        self.main_tip = self.commit_in(self.seed, "manifests/app.yaml", "kind: app\n", "second")
        git(self.seed, "tag", "-a", "v1", "-m", "release one")
        self.commit_in(self.seed, "README.md", "after the tag\n", "third")
        self.main_tip = git(self.seed, "rev-parse", "HEAD").stdout.strip()
        self.tag_commit = git(self.seed, "rev-parse", "v1^{commit}").stdout.strip()
        git(self.seed, "push", "--quiet", "origin", "main", "v1")
        self.forge = FileUrlForge(self.forges, self.refreshed)
        self.calls: list[tuple[list[str], tuple]] = []
        self.broker = self.make_broker()

    def make_broker(self, forge=None, **kwargs):
        def recording(argv, cwd, check=True, config=(), *, allow_http=False, stop=None):
            self.calls.append((list(argv), tuple(config)))
            return git_runner(argv, cwd, check, config, allow_http=allow_http)

        broker = VcsBroker(self.scratch, git_runner=recording, **kwargs)
        broker.registry.hosts["local.test"] = forge or self.forge
        return broker

    def configs(self) -> set[tuple]:
        return {config for _argv, config in self.calls}

    def clone_argv(self) -> list[str]:
        return next(argv for argv, _ in self.calls if argv[1] == "clone")

    # -- the tar -----------------------------------------------------------

    def test_the_snapshot_is_the_tree_as_a_tar_with_no_git(self):
        answer = self.broker.snapshot({"repository": self.REPOSITORY})
        names = tar_names(answer)
        self.assertIn("README.md", names)
        self.assertIn("manifests/app.yaml", names)
        self.assertFalse(
            [name for name in names if ".git" in name.lower().split("/")], names
        )
        self.assertEqual("after the tag\n", tar_text(answer, "README.md"))
        self.assertEqual(
            {
                "forge": "local",
                "repo": "acme/infra",
                "role": "unregistered",
                "ref": "main",
                "revision": self.main_tip,
                "history": "none",
            },
            {key: answer[key] for key in ("forge", "repo", "role", "ref", "revision", "history")},
        )
        self.assertEqual(len(base64.b64decode(answer["archiveBase64"])), answer["size"])

    def test_the_clone_is_bare_one_revision_deep_and_one_branch_wide(self):
        depth = []

        def recording(argv, cwd, check=True, config=(), *, allow_http=False, stop=None):
            if "archive" in argv:
                # The clone as `archive` sees it: shallow, one revision.
                depth.append(
                    (
                        (Path(cwd) / "shallow").is_file(),
                        git(cwd, "rev-list", "--count", "--all").stdout.strip(),
                        git(cwd, "rev-parse", "--is-bare-repository").stdout.strip(),
                    )
                )
            return git_runner(argv, cwd, check, config)

        broker = VcsBroker(self.scratch, git_runner=recording)
        broker.registry.hosts["local.test"] = self.forge
        broker.snapshot({"repository": self.REPOSITORY})
        self.assertEqual([(True, "1", "true")], depth)
        self.broker.snapshot({"repository": self.REPOSITORY})
        argv = self.clone_argv()
        for flag in ("--bare", "--single-branch", "--no-recurse-submodules"):
            self.assertIn(flag, argv)
        self.assertEqual("1", argv[argv.index("--depth") + 1])

    def test_snapshot_leaves_nothing_behind(self):
        self.broker.snapshot({"repository": self.REPOSITORY})
        self.assertEqual([], list(self.scratch.iterdir()))

    def test_the_archive_goes_to_a_file_and_not_to_stdout(self):
        # The git runner cuts stdout at its output ceiling.
        self.broker.snapshot({"repository": self.REPOSITORY})
        (argv,) = [argv for argv, _ in self.calls if "archive" in argv]
        self.assertTrue(any(arg.startswith("--output=") for arg in argv), argv)
        self.assertLess(argv.index("--literal-pathspecs"), argv.index("archive"))

    # -- ref ---------------------------------------------------------------

    def test_a_named_branch_is_the_tree_of_that_branch(self):
        git(self.seed, "checkout", "--quiet", "-b", "side")
        side_tip = self.commit_in(self.seed, "side.txt", "s\n", "side work")
        git(self.seed, "push", "--quiet", "origin", "side")
        answer = self.broker.snapshot({"repository": self.REPOSITORY, "ref": "side"})
        self.assertEqual(("side", side_tip), (answer["ref"], answer["revision"]))
        self.assertIn("side.txt", tar_names(answer))
        self.assertEqual("side", self.clone_argv()[self.clone_argv().index("--branch") + 1])

    def test_a_tag_is_the_tree_of_the_commit_it_names(self):
        # A bare clone of a tag leaves HEAD on no branch, so the revision is
        # looked up by the tag's own name.
        answer = self.broker.snapshot({"repository": self.REPOSITORY, "ref": "v1"})
        self.assertEqual(("v1", self.tag_commit), (answer["ref"], answer["revision"]))
        self.assertEqual("origin\n", tar_text(answer, "README.md"))

    def test_a_revision_or_a_bad_name_is_refused_before_anything_runs(self):
        for ref in ("0" * 40, "a" * 64, "A" * 40, "aBc" * 13 + "D", "--upload-pack=touch /tmp/x", "main..x", "HEAD", 7):
            with self.subTest(ref=ref), self.assertRaises(WorkspaceError) as caught:
                self.broker.snapshot({"repository": self.REPOSITORY, "ref": ref})
            self.assertEqual(400, caught.exception.status)
        self.assertEqual([], self.calls)

    def test_a_branch_the_remote_lacks_is_a_git_failure(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.broker.snapshot({"repository": self.REPOSITORY, "ref": "absent"})
        self.assertEqual([], list(self.scratch.iterdir()))

    def test_with_no_ref_a_pinned_base_is_used(self):
        git(self.seed, "checkout", "--quiet", "-b", "gitops-base")
        base_tip = self.commit_in(self.seed, "base.txt", "base\n", "on the base")
        git(self.seed, "push", "--quiet", "origin", "gitops-base")
        self.broker.pinned_bases = {("local.test", "acme/infra"): "gitops-base"}
        answer = self.broker.snapshot({"repository": self.REPOSITORY})
        self.assertEqual(("gitops-base", base_tip), (answer["ref"], answer["revision"]))
        self.assertIn("base.txt", tar_names(answer))
        # A named ref still wins over the pin.
        answer = self.broker.snapshot({"repository": self.REPOSITORY, "ref": "main"})
        self.assertEqual(("main", self.main_tip), (answer["ref"], answer["revision"]))

    def test_a_pinned_base_the_remote_lacks_is_refused_by_name(self):
        self.broker.pinned_bases = {("local.test", "acme/infra"): "gitops-base"}
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.snapshot({"repository": self.REPOSITORY})
        self.assertEqual((409, "BASE_BRANCH_MISSING"), (caught.exception.status, caught.exception.fields.get("code")))
        self.assertFalse([argv for argv, _ in self.calls if argv[1] == "clone"])
        self.assertEqual([], list(self.scratch.iterdir()))

    # -- paths -------------------------------------------------------------

    def test_paths_narrow_the_tar_to_those_paths(self):
        answer = self.broker.snapshot({"repository": self.REPOSITORY, "paths": ["manifests"]})
        data = base64.b64decode(answer["archiveBase64"])
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            files = [member.name for member in archive.getmembers() if member.isreg()]
        self.assertEqual(["manifests/app.yaml"], files)

    def test_a_path_is_a_literal_name_and_not_a_pattern(self):
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.snapshot({"repository": self.REPOSITORY, "paths": ["*.md"]})
        self.assertEqual((400, "PATH_NOT_FOUND"), (caught.exception.status, caught.exception.fields.get("code")))
        whole = self.broker.snapshot({"repository": self.REPOSITORY})
        self.assertEqual(whole["revision"], caught.exception.fields.get("revision"))
        self.assertEqual([], list(self.scratch.iterdir()))

    def test_a_path_too_long_for_a_command_line_is_refused_before_the_clone(self):
        for paths in (["a" * 4097], ["d/" + "b" * 1000 + str(i) for i in range(70)]):
            with self.subTest(count=len(paths)), self.assertRaises(WorkspaceError) as caught:
                self.broker.snapshot({"repository": self.REPOSITORY, "paths": paths})
            self.assertEqual(400, caught.exception.status)
        self.assertFalse([argv for argv, _ in self.calls if argv[1] == "clone"])

    def test_a_path_that_is_not_repository_relative_is_refused(self):
        for paths in (["../x"], ["/etc/passwd"], [".git/config"], ["a/./b"], [], "README.md", [3], ["x"] * 257):
            with self.subTest(paths=paths), self.assertRaises(WorkspaceError) as caught:
                self.broker.snapshot({"repository": self.REPOSITORY, "paths": paths})
            self.assertEqual(400, caught.exception.status)
        self.assertEqual([], self.calls)

    # -- ceilings ----------------------------------------------------------

    def test_a_tar_over_the_ceiling_is_refused_and_nothing_is_left(self):
        self.broker.max_snapshot_bytes = 1
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.snapshot({"repository": self.REPOSITORY})
        self.assertEqual((413, "SNAPSHOT_TOO_LARGE"), (caught.exception.status, caught.exception.fields.get("code")))
        self.assertEqual([], list(self.scratch.iterdir()))

    def test_a_clone_is_stopped_at_the_ceiling_while_it_writes(self):
        # A clone of anyone's repository could fill the scratch volume before
        # it ends; the watch kills it once it passes the ceiling, and a killed
        # git removes what it wrote, as this one does.
        self.broker.max_clone_bytes = 4096
        asked = []

        def growing(argv, cwd, check=True, config=(), *, allow_http=False, stop=None):
            if argv[1] != "clone":
                return git_runner(argv, cwd, check, config)
            target = Path(cwd) / argv[-1]
            target.mkdir()
            for chunk in range(100):
                (target / f"pack-{chunk}").write_bytes(b"x" * 1024)
                asked.append(chunk)
                if stop is not None and stop():
                    shutil.rmtree(target)
                    return subprocess.CompletedProcess(argv, -15, "", "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        self.broker._git_runner = growing
        with mock.patch.object(vcs_broker, "CLONE_WATCH_SECONDS", 0), self.assertRaises(WorkspaceError) as caught:
            self.broker.snapshot({"repository": self.REPOSITORY})
        self.assertEqual((413, "CLONE_TOO_LARGE"), (caught.exception.status, caught.exception.fields.get("code")))
        self.assertLess(len(asked), 10)
        self.assertEqual([], list(self.scratch.iterdir()))

    def test_a_clone_over_the_ceiling_is_refused_and_nothing_is_left(self):
        self.broker.max_clone_bytes = 1
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.snapshot({"repository": self.REPOSITORY})
        self.assertEqual((413, "CLONE_TOO_LARGE"), (caught.exception.status, caught.exception.fields.get("code")))
        # The verb has no `branch` field, and no field makes this clone smaller.
        self.assertNotIn("`branch`", str(caught.exception))
        self.assertIn("no `ref` or `paths`", str(caught.exception))
        self.assertFalse([argv for argv, _ in self.calls if "archive" in argv])
        self.assertEqual([], list(self.scratch.iterdir()))

    def push_tree(self, files: dict[str, bytes], ref: str = "main") -> None:
        """Commit ``files`` on top of main in the seed and push them as ``ref``."""
        for name, data in files.items():
            path = self.seed / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "--quiet", "-m", "more")
        git(self.seed, "push", "--quiet", "origin", f"HEAD:refs/heads/{ref}")

    def test_a_compressible_tree_over_the_ceiling_is_refused_before_the_archive_is_written(self):
        # A small pack, a large tar: the clone ceiling cannot see this, so the
        # tree is sized from its listing before `git archive` writes a byte.
        self.push_tree({f"zeros/{index}.bin": b"\0" * (1 << 20) for index in range(4)})
        self.broker.max_snapshot_bytes = 1 << 20
        written = []

        def recording(argv, cwd, check=True, config=(), *, allow_http=False, stop=None):
            self.calls.append((list(argv), tuple(config)))
            if "archive" in argv:
                written.append(argv)
            return git_runner(argv, cwd, check, config)

        broker = VcsBroker(self.scratch, git_runner=recording)
        broker.registry.hosts["local.test"] = self.forge
        broker.max_snapshot_bytes = 1 << 20
        with self.assertRaises(WorkspaceError) as caught:
            broker.snapshot({"repository": self.REPOSITORY})
        self.assertEqual((413, "SNAPSHOT_TOO_LARGE"), (caught.exception.status, caught.exception.fields.get("code")))
        self.assertGreater(int(str(caught.exception).split(" is ")[1].split(" ")[0]), 4 << 20)
        self.assertEqual([], written)
        self.assertTrue([argv for argv, _ in self.calls if "ls-tree" in argv])
        self.assertEqual([], list(self.scratch.iterdir()))

    def _listing_for(self, paths: list[str] | None) -> str:
        """The `ls-tree` listing a snapshot of ``paths`` measures, under a ceiling it fits."""
        listings = []

        def recording(argv, cwd, check=True, config=(), *, allow_http=False, stop=None):
            done = git_runner(argv, cwd, check, config)
            if "ls-tree" in argv:
                listings.append(done.stdout)
            return done

        broker = VcsBroker(self.scratch, git_runner=recording)
        broker.registry.hosts["local.test"] = self.forge
        broker.snapshot({"repository": self.REPOSITORY, **({"paths": paths} if paths else {})})
        return listings[0]

    def test_a_tree_over_the_ceiling_is_refused_with_its_top_level_entries(self):
        self.push_tree({f"zeros/{index}.bin": b"\0" * (1 << 20) for index in range(4)})
        self.broker.max_snapshot_bytes = 1 << 20
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.snapshot({"repository": self.REPOSITORY})
        fields = caught.exception.fields
        self.assertEqual(1 << 20, fields["ceiling"])
        # The commit measured, as `PATH_NOT_FOUND` carries it.
        self.assertEqual(git(self.seed, "rev-parse", "HEAD").stdout.strip(), fields["revision"])
        self.assertEqual(
            [("README.md", "blob"), ("manifests", "tree"), ("run.sh", "blob"), ("zeros", "tree")],
            [(entry["path"], entry["type"]) for entry in fields["entries"]],
        )
        # Each entry's bytes is what a snapshot of it alone measures, so a
        # caller knows which parts fit before it asks for them.
        for entry in fields["entries"]:
            with self.subTest(entry=entry["path"]):
                self.assertEqual(vcs_broker._tar_bytes(self._listing_for([entry["path"]])), entry["bytes"])
        self.assertEqual(
            {"README.md": 0, "manifests": 1, "run.sh": 0, "zeros": 0},
            {entry["path"]: entry["manifests"] for entry in fields["entries"]},
        )
        by_path = {entry["path"]: entry["bytes"] for entry in fields["entries"]}
        self.assertGreater(by_path["zeros"], 1 << 20)
        self.assertLess(by_path["manifests"], 1 << 20)

    def test_files_past_max_bytes_are_refused_with_the_entries(self):
        self.push_tree({f"zeros/{index}.bin": b"\0" * (1 << 20) for index in range(4)})
        self.broker.max_snapshot_bytes = 64 << 20
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.snapshot({"repository": self.REPOSITORY, "maxBytes": 1 << 20})
        fields = caught.exception.fields
        self.assertEqual(("SNAPSHOT_TOO_LARGE", 64 << 20), (fields["code"], fields["ceiling"]))
        self.assertIn("zeros", [entry["path"] for entry in fields["entries"]])
        self.assertIn("the caller unpacks at most", str(caught.exception))

    def test_max_bytes_bounds_the_files_not_the_tar(self):
        # Many small files: the tar's headers and padding pass the bound, the
        # files do not, so the caller would have taken it and still does.
        self.push_tree({f"small/{index}.txt": b"x" * 10 for index in range(50)})
        self.broker.max_snapshot_bytes = 64 << 20
        listing = self._listing_for([])
        self.assertGreater(vcs_broker._tar_bytes(listing), 8192)
        self.assertLess(vcs_broker._unpacked_bytes(listing), 8192)
        answer = self.broker.snapshot({"repository": self.REPOSITORY, "maxBytes": 8192})
        self.assertTrue(answer["archiveBase64"])

    def test_max_bytes_above_the_ceiling_changes_nothing(self):
        self.push_tree({f"zeros/{index}.bin": b"\0" * (1 << 20) for index in range(4)})
        self.broker.max_snapshot_bytes = 1 << 20
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.snapshot({"repository": self.REPOSITORY, "maxBytes": 64 << 20})
        self.assertEqual(1 << 20, caught.exception.fields["ceiling"])
        self.assertIn("1048576-byte ceiling", str(caught.exception))

    def test_max_bytes_that_is_not_a_whole_number_is_refused(self):
        for raw in (-1, "1024", True, 1.5):
            with self.subTest(raw=raw), self.assertRaises(WorkspaceError) as caught:
                self.broker.snapshot({"repository": self.REPOSITORY, "maxBytes": raw})
            self.assertIn("maxBytes", str(caught.exception))

    def test_with_paths_the_entries_are_the_children_of_each_asked_path(self):
        self.push_tree({
            **{f"deep/zeros/{index}.bin": b"\0" * (1 << 20) for index in range(2)},
            "deep/zeros/sub/a.yaml": b"kind: x\n",
        })
        os.symlink("sub/a.yaml", self.seed / "deep/zeros/link.yaml")
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "--quiet", "-m", "link")
        git(self.seed, "push", "--quiet", "origin", "HEAD:refs/heads/main")
        self.broker.max_snapshot_bytes = 1 << 20
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.snapshot({"repository": self.REPOSITORY, "paths": ["deep/zeros", "README.md"]})
        entries = caught.exception.fields["entries"]
        self.assertEqual(
            [
                ("README.md", "blob"), ("deep/zeros/0.bin", "blob"), ("deep/zeros/1.bin", "blob"),
                ("deep/zeros/link.yaml", "blob"), ("deep/zeros/sub", "tree"),
            ],
            [(entry["path"], entry["type"]) for entry in entries],
        )
        # A link named like a manifest counts, so the caller sees it and can say it skipped it.
        self.assertEqual([0, 0, 0, 1, 1], [entry["manifests"] for entry in entries])
        # The parent directories `ls-tree` and `archive` add are in each measure.
        for entry in entries:
            with self.subTest(entry=entry["path"]):
                self.assertEqual(vcs_broker._tar_bytes(self._listing_for([entry["path"]])), entry["bytes"])

    def test_an_entry_whose_name_did_not_decode_is_marked_unnamed(self):
        # The runner decodes `ls-tree` with replacement: b"caf\xe9" arrives as "caf\ufffd".
        listing = "\0".join([
            "040000 - caf\ufffd", "100644 8 caf\ufffd/a.yaml",
            "040000 - ok", "100644 8 ok/caf\ufffd.yaml",
            "100644 8 top.yaml",
        ]) + "\0"
        entries = {entry["path"]: entry for entry in vcs_broker._snapshot_entries(listing, [])}
        self.assertEqual(vcs_broker.SNAPSHOT_UNNAMED_REASON, entries["caf\ufffd"][vcs_broker.SNAPSHOT_ENTRY_UNNAMED])
        # A name below an entry does not mark it: asking for the entry reads it.
        self.assertNotIn(vcs_broker.SNAPSHOT_ENTRY_UNNAMED, entries["ok"])
        self.assertNotIn(vcs_broker.SNAPSHOT_ENTRY_UNNAMED, entries["top.yaml"])
        asked = vcs_broker._snapshot_entries(listing, ["ok"])
        self.assertEqual(vcs_broker.SNAPSHOT_UNNAMED_REASON, asked[0][vcs_broker.SNAPSHOT_ENTRY_UNNAMED])

    def test_past_the_entry_cap_the_refusal_carries_no_entries(self):
        self.broker.max_snapshot_bytes = 1
        with mock.patch.object(vcs_broker, "MAX_SNAPSHOT_ENTRIES", 1), self.assertRaises(WorkspaceError) as caught:
            self.broker.snapshot({"repository": self.REPOSITORY})
        self.assertEqual("SNAPSHOT_TOO_LARGE", caught.exception.fields["code"])
        self.assertNotIn("entries", caught.exception.fields)
        self.assertEqual(1, caught.exception.fields["ceiling"])

    def test_the_measure_is_never_under_the_tar_and_close_to_it(self):
        # Long names and a long link target take pax headers; a directory
        # entry ends in `/`; a blob at two paths is in the tar twice.
        long_dir = "d" * 120
        self.push_tree({
            f"{long_dir}/{'f' * 130}.txt": b"x" * 700,
            "nested/a/b/c.txt": b"y" * 513,
            "copy1.txt": b"same\n",
            "copy2.txt": b"same\n",
        })
        os.symlink("t" * 150, self.seed / "longlink")
        os.symlink("copy1.txt", self.seed / "shortlink")
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "--quiet", "-m", "links")
        git(self.seed, "push", "--quiet", "origin", "HEAD:refs/heads/main")
        listings = []

        def recording(argv, cwd, check=True, config=(), *, allow_http=False, stop=None):
            done = git_runner(argv, cwd, check, config)
            if "ls-tree" in argv:
                listings.append(done.stdout)
            return done

        broker = VcsBroker(self.scratch, git_runner=recording)
        broker.registry.hosts["local.test"] = self.forge
        answer = broker.snapshot({"repository": self.REPOSITORY})
        (listing,) = listings
        measured = vcs_broker._tar_bytes(listing)
        self.assertGreaterEqual(measured, answer["size"])
        self.assertLessEqual(measured, answer["size"] + vcs_broker.TAR_RECORD_BYTES)
        # With `paths`, the listing is narrowed the same way the tar is.
        listings.clear()
        answer = broker.snapshot({"repository": self.REPOSITORY, "paths": ["nested"]})
        self.assertGreaterEqual(vcs_broker._tar_bytes(listings[0]), answer["size"])
        self.assertNotIn("copy1.txt", listings[0])

    def test_a_listing_the_runner_cut_short_is_refused(self):
        def cutting(argv, cwd, check=True, config=(), *, allow_http=False, stop=None):
            self.calls.append((list(argv), tuple(config)))
            done = git_runner(argv, cwd, check, config)
            if "ls-tree" in argv:
                done.truncated = True
            return done

        broker = VcsBroker(self.scratch, git_runner=cutting)
        broker.registry.hosts["local.test"] = self.forge
        with self.assertRaises(WorkspaceError) as caught:
            broker.snapshot({"repository": self.REPOSITORY})
        self.assertEqual((413, "SNAPSHOT_TOO_LARGE"), (caught.exception.status, caught.exception.fields.get("code")))
        # A partial listing names no entries: their measures would be partial too.
        self.assertNotIn("entries", caught.exception.fields)
        self.assertFalse([argv for argv, _ in self.calls if "archive" in argv])
        self.assertEqual([], list(self.scratch.iterdir()))

    def test_the_written_tar_is_still_checked_after_the_measure(self):
        self.broker.max_snapshot_bytes = 1
        with mock.patch.object(vcs_broker, "_tar_bytes", return_value=0), self.assertRaises(WorkspaceError) as caught:
            self.broker.snapshot({"repository": self.REPOSITORY})
        self.assertEqual((413, "SNAPSHOT_TOO_LARGE"), (caught.exception.status, caught.exception.fields.get("code")))
        self.assertEqual(self.main_tip, caught.exception.fields["revision"])
        self.assertTrue([argv for argv, _ in self.calls if "archive" in argv])
        self.assertEqual([], list(self.scratch.iterdir()))

    def test_the_tar_holds_the_committed_bytes_whatever_the_tree_s_attributes_say(self):
        # `export-subst`, `ident`, `text`/`eol` and `working-tree-encoding`
        # all make `archive` write other bytes, some far more of them, than
        # the listing measured.
        committed = b"$Format:%H %B$\n$Id$\nline one\nline two\n"
        self.push_tree({
            ".gitattributes": b"* export-subst ident text eol=crlf\nutf.txt working-tree-encoding=UTF-16\n",
            "subst.txt": committed,
            # git stores it as UTF-8 and would write it back as UTF-16.
            "utf.txt": "plain ascii\n".encode("utf-16"),
        })
        answer = self.broker.snapshot({"repository": self.REPOSITORY})
        data = base64.b64decode(answer["archiveBase64"])
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            self.assertEqual(committed, archive.extractfile("subst.txt").read())
            self.assertEqual(b"plain ascii\n", archive.extractfile("utf.txt").read())

    def test_the_tar_holds_files_the_tree_marks_export_ignore(self):
        # A repository marks files `export-ignore` for its release tarballs;
        # a snapshot is a read of the tree, so it leaves nothing out.
        self.push_tree({
            ".gitattributes": b"manifests/** export-ignore\nnotes.txt export-ignore\n",
            "manifests/app.yaml": b"kind: app\n",
            "notes.txt": b"kept\n",
        })
        answer = self.broker.snapshot({"repository": self.REPOSITORY})
        data = base64.b64decode(answer["archiveBase64"])
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            names = archive.getnames()
        self.assertIn("manifests/app.yaml", names)
        self.assertIn("notes.txt", names)

    def test_the_tar_ceiling_comes_from_its_own_variable(self):
        with mock.patch.dict(os.environ, {vcs_broker.MAX_SNAPSHOT_BYTES_ENV: "1234"}):
            self.assertEqual(1234, self.make_broker().max_snapshot_bytes)
        with mock.patch.dict(os.environ, {vcs_broker.MAX_SNAPSHOT_BYTES_ENV: ""}):
            self.assertEqual(32 << 20, self.make_broker().max_snapshot_bytes)

    # -- a crafted tree ----------------------------------------------------

    def test_a_tree_carrying_a_git_entry_is_not_served(self):
        # `git archive` refuses to write a path git would not check out, so a
        # tree crafted with a `.GIT` directory fails here as a git error.
        blob = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"], cwd=self.seed, input="[core]\n",
            capture_output=True, text=True, check=True, env={**os.environ, **GIT_ENV},
        ).stdout.strip()
        sub = subprocess.run(
            ["git", "mktree"], cwd=self.seed, input=f"100644 blob {blob}\tconfig\n",
            capture_output=True, text=True, check=True, env={**os.environ, **GIT_ENV},
        ).stdout.strip()
        tree = subprocess.run(
            ["git", "mktree"], cwd=self.seed,
            input=f"040000 tree {sub}\t.GIT\n100644 blob {blob}\tok.txt\n",
            capture_output=True, text=True, check=True, env={**os.environ, **GIT_ENV},
        ).stdout.strip()
        commit = git(self.seed, "commit-tree", "-m", "crafted", "-p", "HEAD", tree).stdout.strip()
        git(self.seed, "push", "--quiet", "origin", f"{commit}:refs/heads/crafted")
        with self.assertRaises(subprocess.CalledProcessError):
            self.broker.snapshot({"repository": self.REPOSITORY, "ref": "crafted"})
        self.assertEqual([], list(self.scratch.iterdir()))

    # -- the credential, by role --------------------------------------------

    def test_a_managed_repository_rides_the_managed_credential(self):
        self.forge.credential.config = (("credential.helper", "!managed"),)
        broker = self.make_broker(repository_role=lambda forge, repo: "managed")
        answer = broker.snapshot({"repository": self.REPOSITORY})
        self.assertEqual("managed", answer["role"])
        self.assertEqual(["acme/infra"], self.refreshed)
        self.assertEqual({(("credential.helper", "!managed"),)}, self.configs())

    def test_a_context_repository_presents_the_read_credential_with_the_helper_cleared(self):
        forge = ContextReadingForge(
            self.forges, self.refreshed, read_config=(("http.extraheader", "AUTHORIZATION: basic eA=="),)
        )
        forge.credential.config = (("credential.helper", "!managed"),)
        broker = self.make_broker(forge, repository_role=lambda forge, repo: "context")
        answer = broker.snapshot({"repository": self.REPOSITORY})
        self.assertEqual("context", answer["role"])
        # The read credential was made current; the managed one never was.
        self.assertEqual(["acme/infra"], forge.read_ensured)
        self.assertEqual([], self.refreshed)
        self.assertEqual(
            {(self.HELPER_CLEARED, ("http.extraheader", "AUTHORIZATION: basic eA=="))},
            self.configs(),
        )

    def test_a_project_repository_presents_the_read_credential_never_the_managed_one(self):
        # The HTTP layer has admitted the caller (project_read_refusal); the
        # clone then rides the read-only credential, as a context one does.
        forge = ContextReadingForge(
            self.forges, self.refreshed, read_config=(("http.extraheader", "AUTHORIZATION: basic eA=="),)
        )
        forge.credential.config = (("credential.helper", "!managed"),)
        broker = self.make_broker(forge, repository_role=lambda forge, repo: "project")
        answer = broker.snapshot({"repository": self.REPOSITORY})
        self.assertEqual("project", answer["role"])
        self.assertEqual(["acme/infra"], forge.read_ensured)
        self.assertEqual([], self.refreshed)
        self.assertEqual(
            {(self.HELPER_CLEARED, ("http.extraheader", "AUTHORIZATION: basic eA=="))},
            self.configs(),
        )

    def test_a_project_repositorys_snapshot_refusals_carry_its_role(self):
        # The curator refuses whatever the broker labels `project`. A refusal
        # made once the role is known (a path not found, over the ceiling)
        # must carry the label too, or the curator reads it as an empty or
        # oversized managed repository. A managed one's refusals are as before.
        for role in ("project", "managed"):
            forge = ContextReadingForge(self.forges, self.refreshed, read_config=(("http.extraheader", "x"),))
            broker = self.make_broker(forge, repository_role=lambda forge, repo, role=role: role)
            with self.subTest(role=role, refusal="PATH_NOT_FOUND"), self.assertRaises(WorkspaceError) as caught:
                broker.snapshot({"repository": self.REPOSITORY, "paths": ["no-such-path"]})
            self.assertEqual((400, "PATH_NOT_FOUND"), (caught.exception.status, caught.exception.fields.get("code")))
            self.assertEqual(role == "project", caught.exception.fields.get("role") == "project")
            broker.max_snapshot_bytes = 1
            with self.subTest(role=role, refusal="SNAPSHOT_TOO_LARGE"), self.assertRaises(WorkspaceError) as caught:
                broker.snapshot({"repository": self.REPOSITORY})
            self.assertEqual((413, "SNAPSHOT_TOO_LARGE"), (caught.exception.status, caught.exception.fields.get("code")))
            self.assertEqual(role == "project", caught.exception.fields.get("role") == "project")
            if role == "managed":
                self.assertNotIn("role", caught.exception.fields)

    def test_a_project_repositorys_clone_rides_the_read_credential_never_the_managed_one(self):
        forge = ContextReadingForge(
            self.forges, self.refreshed, read_config=(("http.extraheader", "AUTHORIZATION: basic eA=="),)
        )
        forge.credential.config = (("credential.helper", "!managed"),)
        broker = self.make_broker(forge, repository_role=lambda forge, repo: "project")
        broker.clone({"repository": self.REPOSITORY})
        self.assertEqual(["acme/infra"], forge.read_ensured)
        self.assertEqual([], self.refreshed, "the managed credential was made current for a project clone")
        self.assertEqual(
            {(self.HELPER_CLEARED, ("http.extraheader", "AUTHORIZATION: basic eA=="))},
            self.configs(),
        )

    def test_a_managed_repositorys_clone_still_rides_the_managed_credential(self):
        forge = ContextReadingForge(self.forges, self.refreshed, read_config=(("http.extraheader", "x"),))
        forge.credential.config = (("credential.helper", "!managed"),)
        broker = self.make_broker(forge, repository_role=lambda forge, repo: "managed")
        broker.clone({"repository": self.REPOSITORY})
        self.assertEqual(["acme/infra"], self.refreshed)
        self.assertEqual([], forge.read_ensured)

    def test_a_clone_whose_role_cannot_be_read_again_never_reaches_the_managed_credential(self):
        # The HTTP layer admits on its own read of the lists; the broker reads
        # them again to choose a credential. A project repository admitted
        # there must not fall through to the write credential when this read
        # fails, or when the repository has since left every list.
        forge = ContextReadingForge(self.forges, self.refreshed, read_config=(("http.extraheader", "x"),))
        forge.credential.config = (("credential.helper", "!managed"),)
        cases = (
            (lambda forge, repo: (_ for _ in ()).throw(RuntimeError("lists")), 503, "REPOSITORY_LISTS_UNAVAILABLE"),
            (lambda forge, repo: "unregistered", 403, "REPOSITORY_NOT_MANAGED"),
            (lambda forge, repo: "context", 403, "REPOSITORY_NOT_MANAGED"),
        )
        for role_of, status, code in cases:
            with self.subTest(code=code, status=status):
                self.calls.clear()
                self.refreshed.clear()
                forge.read_ensured.clear()
                broker = self.make_broker(forge, repository_role=role_of)
                with self.assertRaises(WorkspaceError) as caught:
                    broker.clone({"repository": self.REPOSITORY})
                self.assertEqual(status, caught.exception.status)
                self.assertEqual(code, caught.exception.fields.get("code"))
                self.assertEqual([], self.refreshed)
                self.assertEqual([], forge.read_ensured)
                self.assertEqual([], self.calls)

    def test_a_clone_is_served_for_each_role_of_its_set(self):
        # `held_to` is the set of roles that the dispatcher admits the caller
        # for. A role of the set is served on the credential of that role.
        read_config = (("http.extraheader", "AUTHORIZATION: basic eA=="),)
        for role, held_to in (
            ("managed", frozenset({"managed"})),
            ("managed", frozenset({"managed", "project"})),
            ("project", frozenset({"managed", "project"})),
        ):
            with self.subTest(role=role, held_to=sorted(held_to)):
                self.calls.clear()
                self.refreshed.clear()
                forge = ContextReadingForge(self.forges, self.refreshed, read_config=read_config)
                forge.credential.config = (("credential.helper", "!managed"),)
                broker = self.make_broker(forge, repository_role=lambda forge, repo, role=role: role)
                answer = broker.clone({"repository": self.REPOSITORY}, held_to=held_to)
                self.assertEqual(self.main_tip, answer["revision"])
                if role == "managed":
                    self.assertEqual((["acme/infra"], []), (self.refreshed, forge.read_ensured))
                    self.assertEqual({(("credential.helper", "!managed"),)}, self.configs())
                else:
                    self.assertEqual(([], ["acme/infra"]), (self.refreshed, forge.read_ensured))
                    self.assertEqual({(self.HELPER_CLEARED, *read_config)}, self.configs())

    def test_a_clone_answers_for_a_role_outside_its_set_as_for_an_unregistered_repository(self):
        # The role that `clone` reads is held to `held_to`. Outside the set
        # the answer is the refusal that `clone` has for an unregistered
        # repository, with the same status, code and text; no credential is
        # made current and no git command runs. Lists that cannot be read are
        # a 503 with each set.
        def unreadable(forge, repo):
            raise RuntimeError("kubectl exited 1")

        managed, with_project = frozenset({"managed"}), frozenset({"managed", "project"})
        lists_unavailable = (503, "REPOSITORY_LISTS_UNAVAILABLE", "the repository lists could not be read")
        not_managed = (
            403,
            "REPOSITORY_NOT_MANAGED",
            "this repository is not one the agent manages; register it in the gitops-state ConfigMap first",
        )
        cases = (
            ("a project repository, project not in the set", lambda forge, repo: "project", managed, not_managed),
            ("an unregistered repository", lambda forge, repo: "unregistered", with_project, not_managed),
            ("a context repository", lambda forge, repo: "context", with_project, not_managed),
            ("lists that cannot be read", unreadable, managed, lists_unavailable),
            ("lists that cannot be read, project in the set", unreadable, with_project, lists_unavailable),
        )
        for case, role_of, held_to, want in cases:
            with self.subTest(case=case):
                self.calls.clear()
                self.refreshed.clear()
                forge = ContextReadingForge(self.forges, self.refreshed, read_config=(("http.extraheader", "x"),))
                forge.credential.config = (("credential.helper", "!managed"),)
                broker = self.make_broker(forge, repository_role=role_of)
                with self.assertRaises(WorkspaceError) as caught:
                    broker.clone({"repository": self.REPOSITORY}, held_to=held_to)
                exc = caught.exception
                self.assertEqual(want, (exc.status, exc.fields.get("code"), str(exc)))
                self.assertEqual(([], [], []), (self.refreshed, forge.read_ensured, self.calls))

    def test_a_clone_with_no_role_reader_rides_the_managed_credential_with_each_set(self):
        # A broker with no role reader reads no role, so no set applies.
        for held_to in (None, frozenset({"managed"}), frozenset({"managed", "project"})):
            with self.subTest(held_to=held_to):
                self.calls.clear()
                self.refreshed.clear()
                broker = self.make_broker(repository_role=None)
                answer = broker.clone({"repository": self.REPOSITORY}, held_to=held_to)
                self.assertEqual(self.main_tip, answer["revision"])
                self.assertEqual(["acme/infra"], self.refreshed)

    def test_a_read_credential_that_clears_the_helper_itself_is_not_given_a_second_clear(self):
        config = (("http.extraheader", "x"), self.HELPER_CLEARED)
        forge = ContextReadingForge(self.forges, self.refreshed, read_config=config)
        broker = self.make_broker(forge, repository_role=lambda forge, repo: "context")
        broker.snapshot({"repository": self.REPOSITORY})
        self.assertEqual({config}, self.configs())

    def test_a_context_repository_on_a_forge_with_no_read_credential_presents_none(self):
        # `Forge.read_credential` is `NoCredential`, whose config is empty: the
        # clear is added here, or the ambient helper would answer.
        self.forge.credential.config = (("credential.helper", "!managed"),)
        broker = self.make_broker(repository_role=lambda forge, repo: "context")
        broker.snapshot({"repository": self.REPOSITORY})
        self.assertEqual([], self.refreshed)
        self.assertEqual({(self.HELPER_CLEARED,)}, self.configs())

    def test_an_unregistered_repository_presents_no_credential_and_clears_the_helper(self):
        self.forge.credential.config = (("credential.helper", "!managed"),)
        for role_of in (lambda forge, repo: "unregistered", None):
            with self.subTest(hook=role_of):
                self.calls.clear()
                broker = self.make_broker(repository_role=role_of)
                answer = broker.snapshot({"repository": self.REPOSITORY})
                self.assertEqual("unregistered", answer["role"])
                self.assertEqual([], self.refreshed)
                self.assertEqual({(self.HELPER_CLEARED,)}, self.configs())

    def test_lists_that_cannot_be_read_are_read_as_unregistered(self):
        def unreadable(forge, repo):
            raise RuntimeError("kubectl exited 1")

        self.forge.credential.config = (("credential.helper", "!managed"),)
        broker = self.make_broker(repository_role=unreadable)
        with self.assertLogs(vcs_broker.LOGGER, level="WARNING") as logs:
            answer = broker.snapshot({"repository": self.REPOSITORY})
        self.assertEqual("unregistered", answer["role"])
        self.assertEqual([], self.refreshed)
        self.assertEqual({(self.HELPER_CLEARED,)}, self.configs())
        self.assertIn("could not be read", "\n".join(logs.output))

    def test_the_role_is_asked_of_the_resolved_forge_and_repository(self):
        asked = []
        broker = self.make_broker(
            repository_role=lambda forge, repo: asked.append((forge.name, repo)) or "unregistered"
        )
        broker.snapshot({"repository": "https://local.test/acme/infra"})
        self.assertEqual([("local", "acme/infra")], asked)

    def test_a_host_this_install_does_not_serve_is_refused_before_the_role_is_asked(self):
        asked = []
        broker = self.make_broker(repository_role=lambda forge, repo: asked.append(repo))
        with self.assertRaises(ForgeUnsupported):
            broker.snapshot({"repository": "https://git.example.invalid/acme/infra"})
        self.assertEqual(([], []), (asked, self.calls))

    # -- a caller that the dispatcher holds the verb for ----------------------

    def test_a_held_snapshot_is_served_for_each_role_of_its_set(self):
        # `held_to` is the set of roles that the dispatcher admits the caller
        # for. A role of the set is served on the credential of that role.
        read_config = (("http.extraheader", "AUTHORIZATION: basic eA=="),)
        for role, held_to in (
            ("managed", frozenset({"managed"})),
            ("managed", frozenset({"managed", "project"})),
            ("project", frozenset({"managed", "project"})),
        ):
            with self.subTest(role=role, held_to=sorted(held_to)):
                self.calls.clear()
                self.refreshed.clear()
                forge = ContextReadingForge(self.forges, self.refreshed, read_config=read_config)
                forge.credential.config = (("credential.helper", "!managed"),)
                broker = self.make_broker(forge, repository_role=lambda forge, repo, role=role: role)
                answer = broker.snapshot({"repository": self.REPOSITORY}, held_to=held_to)
                self.assertEqual((role, self.main_tip), (answer["role"], answer["revision"]))
                if role == "managed":
                    # Catches a hold that changes the credential of a managed repository.
                    self.assertEqual((["acme/infra"], []), (self.refreshed, forge.read_ensured))
                    self.assertEqual({(("credential.helper", "!managed"),)}, self.configs())
                else:
                    # Catches a hold that makes the managed credential current for a project repository.
                    self.assertEqual(([], ["acme/infra"]), (self.refreshed, forge.read_ensured))
                    self.assertEqual({(self.HELPER_CLEARED, *read_config)}, self.configs())

    def test_a_held_snapshot_answers_for_the_role_as_clone_does(self):
        # The role that `snapshot` reads is held to `held_to`. Outside the set
        # the answer is one of the two refusals of `clone` (`_clone_role`),
        # with the same status, code and text, and no credential is made
        # current and no git command runs. With no role reader the role stays
        # unregistered, which no set admits.
        def unreadable(forge, repo):
            raise RuntimeError("kubectl exited 1")

        managed, with_project = frozenset({"managed"}), frozenset({"managed", "project"})
        lists_unavailable = (503, "REPOSITORY_LISTS_UNAVAILABLE", "the repository lists could not be read")
        not_managed = (
            403,
            "REPOSITORY_NOT_MANAGED",
            "this repository is not one the agent manages; register it in the gitops-state ConfigMap first",
        )
        cases = (
            ("lists that cannot be read", unreadable, managed, lists_unavailable),
            ("lists that cannot be read, project in the set", unreadable, with_project, lists_unavailable),
            ("an unregistered repository", lambda forge, repo: "unregistered", with_project, not_managed),
            ("a context repository", lambda forge, repo: "context", with_project, not_managed),
            ("a project repository, project not in the set", lambda forge, repo: "project", managed, not_managed),
            ("no role reader", None, with_project, not_managed),
        )

        def refusal(call) -> tuple:
            with self.assertRaises(WorkspaceError) as caught:
                call()
            exc = caught.exception
            return exc.status, exc.fields.get("code"), str(exc)

        for case, role_of, held_to, want in cases:
            with self.subTest(case=case):
                self.calls.clear()
                self.refreshed.clear()
                forge = ContextReadingForge(self.forges, self.refreshed, read_config=(("http.extraheader", "x"),))
                forge.credential.config = (("credential.helper", "!managed"),)
                broker = self.make_broker(forge, repository_role=role_of)
                with self.assertNoLogs(vcs_broker.LOGGER, level="WARNING"):
                    got = refusal(lambda: broker.snapshot({"repository": self.REPOSITORY}, held_to=held_to))
                self.assertEqual(want, got)
                self.assertEqual(([], [], []), (self.refreshed, forge.read_ensured, self.calls))
        # The two refusals are the ones of `clone`, word for word: a changed
        # text in one of the two places fails here.
        for role_of, want in ((unreadable, lists_unavailable), (lambda forge, repo: "unregistered", not_managed)):
            broker = self.make_broker(repository_role=role_of)
            self.assertEqual(want, refusal(lambda: broker.clone({"repository": self.REPOSITORY})))

    # -- a name read from outside the host table ------------------------------

    def test_a_held_snapshot_reads_no_name_from_outside_the_host_table(self):
        url = (self.forges / "acme/infra").as_uri()
        asked = []
        broker = self.make_broker(
            repository_role=lambda forge, repo: asked.append(repo) or "managed",
            bare_name_fallback=lambda repository, forges: ("elsewhere", "acme/infra", url),
        )
        with self.assertRaises(WorkspaceError) as caught:
            broker.snapshot({"repository": "acme/infra"}, held_to=frozenset({"managed", "project"}))
        self.assertEqual((403, "REPOSITORY_NOT_MANAGED"), (caught.exception.status, caught.exception.fields.get("code")))
        self.assertEqual(
            "this repository is not one the agent manages; register it in the gitops-state ConfigMap first",
            str(caught.exception),
        )
        self.assertEqual(([], []), (asked, self.calls))

    # -- a set of roles that holds the unregistered role ----------------------

    SERVED_WITH_NO_HOLD = frozenset({"managed", "context", "unregistered"})

    def test_a_set_with_the_unregistered_role_serves_each_role_of_the_set_as_no_set_does(self):
        # With `held_to`, a role of the set gets the answer and the credential
        # that the verb gives with no set: the managed credential, the
        # read-only one, or none.
        def unreadable(forge, repo):
            raise RuntimeError("kubectl exited 1")

        read_config = (("http.extraheader", "AUTHORIZATION: basic eA=="),)
        cases = (
            ("a managed repository", lambda forge, repo: "managed"),
            ("a context repository", lambda forge, repo: "context"),
            ("an unregistered repository", lambda forge, repo: "unregistered"),
            ("lists that cannot be read", unreadable),
            ("no role reader", None),
        )

        def served(role_of, held_to) -> tuple:
            self.calls.clear()
            self.refreshed.clear()
            forge = ContextReadingForge(self.forges, self.refreshed, read_config=read_config)
            forge.credential.config = (("credential.helper", "!managed"),)
            broker = self.make_broker(forge, repository_role=role_of)
            answer = broker.snapshot({"repository": self.REPOSITORY}, held_to=held_to)
            return answer["role"], answer["revision"], list(self.refreshed), list(forge.read_ensured), self.configs()

        for case, role_of in cases:
            with self.subTest(case=case):
                self.assertEqual(served(role_of, None), served(role_of, self.SERVED_WITH_NO_HOLD))
        # Lists that cannot be read are logged as with no set.
        with self.assertLogs(vcs_broker.LOGGER, level="WARNING") as logs:
            self.assertEqual("unregistered", served(unreadable, self.SERVED_WITH_NO_HOLD)[0])
        self.assertIn("could not be read", "\n".join(logs.output))

    def test_a_set_with_the_unregistered_role_reads_a_name_from_outside_the_host_table(self):
        url = (self.forges / "acme/infra").as_uri()
        broker = self.make_broker(
            repository_role=lambda forge, repo: "managed",
            bare_name_fallback=lambda repository, forges: ("elsewhere", "acme/infra", url),
        )
        answer = broker.snapshot({"repository": "acme/infra"}, held_to=self.SERVED_WITH_NO_HOLD)
        self.assertEqual(("unregistered", self.main_tip), (answer["role"], answer["revision"]))
        self.assertEqual([], self.refreshed)

    def test_a_set_with_the_unregistered_role_and_no_project_role_refuses_a_project_repository(self):
        # The role that the verb reads is held to the set: the project role is
        # outside it, and the answer is the refusal of an unregistered
        # repository. No credential is made current and no git command runs.
        forge = ContextReadingForge(self.forges, self.refreshed, read_config=(("http.extraheader", "x"),))
        forge.credential.config = (("credential.helper", "!managed"),)
        broker = self.make_broker(forge, repository_role=lambda forge, repo: "project")
        with self.assertNoLogs(vcs_broker.LOGGER, level="WARNING"):
            with self.assertRaises(WorkspaceError) as caught:
                broker.snapshot({"repository": self.REPOSITORY}, held_to=self.SERVED_WITH_NO_HOLD)
        exc = caught.exception
        self.assertEqual(
            (
                403,
                "REPOSITORY_NOT_MANAGED",
                "this repository is not one the agent manages; register it in the gitops-state ConfigMap first",
            ),
            (exc.status, exc.fields.get("code"), str(exc)),
        )
        self.assertEqual(([], [], []), (self.refreshed, forge.read_ensured, self.calls))

    def test_a_fallback_name_is_cloned_from_its_url_with_no_credential(self):
        url = (self.forges / "acme/infra").as_uri()
        seen = []

        def fallback(repository, forges):
            seen.append((repository, forges))
            return ("elsewhere", "acme/infra", url) if repository == "acme/infra" else None

        asked = []
        broker = self.make_broker(
            repository_role=lambda forge, repo: asked.append(repo) or "unregistered",
            bare_name_fallback=fallback,
        )
        # The registry would refuse this name: no forge is the install's one.
        answer = broker.snapshot({"repository": "acme/infra"})
        self.assertEqual(("elsewhere", "acme/infra", "unregistered"), (answer["forge"], answer["repo"], answer["role"]))
        self.assertEqual(self.main_tip, answer["revision"])
        self.assertEqual({(self.HELPER_CLEARED,)}, self.configs())
        self.assertEqual(url, self.clone_argv()[-2])
        self.assertEqual(broker.registry.forges, seen[0][1])
        self.assertEqual([], asked)
        # Any other name goes through the registry and asks the role.
        broker.snapshot({"repository": self.REPOSITORY})
        self.assertEqual(["acme/infra"], asked)

    def test_a_name_the_fallback_lifts_is_resolved_in_its_place(self):
        asked = []
        broker = self.make_broker(
            repository_role=lambda forge, repo: asked.append((forge.name, repo)) or "unregistered",
            bare_name_fallback=lambda repository, forges: self.REPOSITORY if repository == "acme/infra" else None,
        )
        answer = broker.snapshot({"repository": "acme/infra"})
        self.assertEqual(("local", "acme/infra"), (answer["forge"], answer["repo"]))
        self.assertEqual([("local", "acme/infra")], asked)
        self.assertEqual((self.REPOSITORY, None), broker.snapshot_source("acme/infra"))
        self.assertEqual(("other/name", None), broker.snapshot_source("other/name"))


class CombiningForge(LocalForge):
    """A forge that answers a batch listing with combined requests of three repositories."""

    name = "combining"
    hosts = ("combined.test",)
    verbs = providers.COLLABORATION_VERBS
    labels = True
    batch_sizes = {shape: 3 for shape in providers.BATCH_SHAPES}
    login = "install-bot"

    def __init__(self, root, minted=None):
        super().__init__(root, minted)
        self.requests: list[tuple[list[str], dict]] = []
        self.lookups = 0
        self.rows: dict[str, list[dict]] = {}
        self.leave_out: set[str] = set()
        self.missing: set[str] = set()
        self.refuse: dict[str, WorkspaceError] = {}

    def whoami(self, api):
        self.lookups += 1
        return self.login

    def batch_list(self, graphql, repos, query):
        self.requests.append((list(repos), dict(query)))
        for repo in repos:
            if repo in self.refuse:
                raise self.refuse[repo]
        answers = {
            repo: {"missing": True}
            for repo in repos
            if repo in self.missing
        }
        answers |= {
            repo: (
                {"revision": f"{len(repo):040x}"}
                if query["shape"] == providers.BATCH_HEAD_REVISION
                else {
                    providers.BATCH_ROWS_KEY[query["shape"]]: self.rows.get(repo, []),
                    "complete": len(self.rows.get(repo, [])) < query["rows"],
                }
            )
            for repo in repos
            if repo not in self.leave_out and repo not in self.missing
        }
        # A repository nobody asked about, as a forge that answered too much would send.
        answers["someone/elses"] = {"revision": "f" * 40, "issues": [{"number": 99}], "proposals": [{"number": 99}]}
        return answers


class OneByOneForge(LocalForge):
    """A forge with no combined request: it is asked once for each repository."""

    name = "onebyone"
    hosts = ("single.test",)
    verbs = providers.COLLABORATION_VERBS
    labels = True
    login = "install-bot[bot]"

    def __init__(self, root, minted=None):
        super().__init__(root, minted)
        self.requests: list[tuple[str, dict]] = []
        self.lookups = 0
        self.rows: dict[str, list[dict]] = {}
        self.refuse: dict[str, WorkspaceError] = {}

    def whoami(self, api):
        self.lookups += 1
        return self.login

    def batch_rows(self, api, repo, query):
        self.requests.append((repo, dict(query)))
        if repo in self.refuse:
            raise self.refuse[repo]
        if query["shape"] == providers.BATCH_HEAD_REVISION:
            return {"revision": "a" * 40}
        return providers.batch_answer(query["shape"], self.rows.get(repo, []), query["rows"])


class IssuesWithoutLabelsForge(OneByOneForge):
    name = "unlabelled"
    hosts = ("unlabelled.test",)
    verbs = tuple(verb for verb in providers.COLLABORATION_VERBS if verb != "label-ensure")
    labels = False


class BatchListTest(unittest.TestCase):
    """`batch-list`: one question asked of several repositories."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.broker = VcsBroker(root / "scratch", git_runner=git_runner)
        self.combining = CombiningForge(root / "forges")
        self.single = OneByOneForge(root / "forges")
        self.bare = NoLabelsNoIssuesForge(root / "forges")
        self.unlabelled = IssuesWithoutLabelsForge(root / "forges")
        for forge in (self.combining, self.single, self.bare, self.unlabelled):
            self.broker.registry.hosts[forge.hosts[0]] = forge

    @staticmethod
    def names(host: str, count: int) -> list[str]:
        return [f"{host}/acme/repo-{index}" for index in range(count)]

    def test_a_forge_with_a_size_is_asked_in_requests_of_at_most_that_many(self):
        named = self.names("combined.test", 7)
        answer = self.broker.batch_list({"repositories": named, "shape": "head-revision"})
        self.assertEqual([3, 3, 1], [len(repos) for repos, _ in self.combining.requests])
        self.assertEqual(
            [f"acme/repo-{index}" for index in range(7)],
            [repo for repos, _ in self.combining.requests for repo in repos],
        )
        self.assertEqual("head-revision", answer["shape"])
        # One entry for each name asked, in the order asked.
        self.assertEqual(named, [entry["repository"] for entry in answer["repositories"]])
        for index, entry in enumerate(answer["repositories"]):
            self.assertEqual({"repository", "forge", "repo", "revision"}, set(entry))
            self.assertEqual(("combining", f"acme/repo-{index}"), (entry["forge"], entry["repo"]))
            self.assertRegex(entry["revision"], r"^[0-9a-f]{40}$")

    def test_every_shape_is_cut_at_the_size_the_forge_declares_for_it(self):
        self.combining.batch_sizes = {
            "issues-updated": 2, "issues-labelled": 4, "issues-unlabelled": 3, "proposals-open": 5, "head-revision": 1,
        }
        asks = {
            "issues-updated": {"since": "2026-01-01T00:00:00Z"},
            "issues-labelled": {"label": "status:in-progress"},
            "issues-unlabelled": {"excludeLabels": ["status:in-progress", "agent:ignore"]},
            "proposals-open": {},
            "head-revision": {},
        }
        for shape, fields in asks.items():
            with self.subTest(shape=shape):
                self.combining.requests.clear()
                self.broker.batch_list({"repositories": self.names("combined.test", 9), "shape": shape, **fields})
                sizes = [len(repos) for repos, _ in self.combining.requests]
                self.assertEqual(9, sum(sizes))
                self.assertLessEqual(max(sizes), self.combining.batch_sizes[shape])
                self.assertEqual(-(-9 // self.combining.batch_sizes[shape]), len(sizes))

    def test_a_forge_without_a_size_is_asked_once_for_each_repository(self):
        named = self.names("single.test", 4)
        answer = self.broker.batch_list({"repositories": named, "shape": "issues-updated", "since": "2026-01-01T00:00:00+00:00"})
        self.assertEqual([f"acme/repo-{index}" for index in range(4)], [repo for repo, _ in self.single.requests])
        # Validated once, and handed on as UTC with the default number of rows.
        self.assertEqual(
            {"shape": "issues-updated", "rows": providers.BATCH_ROWS_DEFAULT, "since": "2026-01-01T00:00:00Z"},
            self.single.requests[0][1],
        )
        for entry in answer["repositories"]:
            self.assertEqual({"repository", "forge", "repo", "issues", "complete"}, set(entry))
            self.assertEqual(([], True), (entry["issues"], entry["complete"]))
        # A size that is no positive whole number is no size.
        for size in (0, -1, True, "3", None):
            with self.subTest(size=size):
                self.combining.batch_sizes = {"head-revision": size}
                self.combining.batch_rows = lambda api, repo, query: {"revision": "b" * 40}
                self.combining.requests.clear()
                self.broker.batch_list({"repositories": self.names("combined.test", 2), "shape": "head-revision"})
                self.assertEqual([], self.combining.requests)

    def test_repositories_of_several_forges_keep_the_order_they_were_named_in(self):
        named = [
            "single.test/acme/a", "combined.test/acme/b", "single.test/acme/c",
            "combined.test/acme/d", "combined.test/acme/e",
        ]
        answer = self.broker.batch_list({"repositories": named, "shape": "head-revision"})
        self.assertEqual(named, [entry["repository"] for entry in answer["repositories"]])
        self.assertEqual(
            ["onebyone", "combining", "onebyone", "combining", "combining"],
            [entry["forge"] for entry in answer["repositories"]],
        )
        self.assertEqual([["acme/b", "acme/d", "acme/e"]], [repos for repos, _ in self.combining.requests])
        self.assertEqual(["acme/a", "acme/c"], [repo for repo, _ in self.single.requests])

    def test_a_row_is_cut_to_the_fields_the_shape_promises(self):
        row = {
            "number": 7, "title": "t", "state": "open", "labels": ["x"], "updated": "2026-01-02T00:00:00Z",
            "body": "text the listing does not carry", "author": "someone", "assignees": ["a"],
        }
        self.single.rows["acme/a"] = [row]
        answer = self.broker.batch_list(
            {"repositories": ["single.test/acme/a"], "shape": "issues-labelled", "label": "x", "rows": 1}
        )
        entry = answer["repositories"][0]
        self.assertEqual(
            [{"number": 7, "title": "t", "state": "open", "labels": ["x"], "updated": "2026-01-02T00:00:00Z"}],
            entry["issues"],
        )
        # One row was asked and one came back, so the forge may hold more.
        self.assertIs(False, entry["complete"])
        self.assertEqual(1, self.single.requests[0][1]["rows"])
        self.assertEqual("x", self.single.requests[0][1]["label"])

    def test_open_proposals_are_the_installs_own_and_the_login_is_looked_up_once_a_forge(self):
        def proposal(number, author):
            return {
                "number": number, "source": f"platform-agent/fix-{number}", "sourceRepo": "acme/a", "labels": [],
                "updated": "2026-01-02T00:00:00Z", "author": author, "title": "dropped",
            }

        for repo in ("acme/a", "acme/b"):
            self.single.rows[repo] = [proposal(1, "install-bot"), proposal(2, "alice"), proposal(3, "Install-Bot[bot]")]
            self.combining.rows[repo] = [proposal(4, "install-bot"), proposal(5, "mallory")]
        named = ["single.test/acme/a", "single.test/acme/b", "combined.test/acme/a", "combined.test/acme/b"]
        answer = self.broker.batch_list({"repositories": named, "shape": "proposals-open", "rows": 3})
        kept = [[row["number"] for row in entry["proposals"]] for entry in answer["repositories"]]
        self.assertEqual([[1, 3], [1, 3], [4], [4]], kept)
        for entry in answer["repositories"]:
            for row in entry["proposals"]:
                self.assertEqual({"number", "source", "sourceRepo", "labels", "updated"}, set(row))
        # Whether the forge may hold more is judged on what it sent, before
        # another author's rows were dropped.
        self.assertEqual([False, False, True, True], [entry["complete"] for entry in answer["repositories"]])
        self.assertEqual((1, 1), (self.single.lookups, self.combining.lookups))
        self.assertEqual("install-bot[bot]", self.single.requests[0][1]["author"])
        self.assertEqual("install-bot", self.combining.requests[0][1]["author"])
        # No other shape asks who the install is.
        self.broker.batch_list({"repositories": named, "shape": "head-revision"})
        self.assertEqual((1, 1), (self.single.lookups, self.combining.lookups))

    def test_open_proposals_are_refused_when_the_install_cannot_be_named(self):
        self.single.login = ""
        with self.assertRaises(providers.IdentityUnknown):
            self.broker.batch_list({"repositories": ["single.test/acme/a"], "shape": "proposals-open"})
        self.assertEqual([], self.single.requests)

    def test_the_answer_holds_the_repositories_named_and_no_other(self):
        self.combining.rows["acme/a"] = [{"number": 1, "updated": "2026-01-02T00:00:00Z"}]
        for shape, fields in (("head-revision", {}), ("issues-labelled", {"label": "x"}), ("proposals-open", {})):
            with self.subTest(shape=shape):
                answer = self.broker.batch_list(
                    {"repositories": ["combined.test/acme/a"], "shape": shape, **fields}
                )
                self.assertEqual(["combined.test/acme/a"], [entry["repository"] for entry in answer["repositories"]])
                self.assertNotIn("someone/elses", json.dumps(answer))
                self.assertNotIn("99", json.dumps(answer))

    def test_a_forge_answer_that_leaves_a_repository_out_is_a_fault(self):
        self.combining.leave_out = {"acme/b"}
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.batch_list({"repositories": self.names("combined.test", 1) + ["combined.test/acme/b"], "shape": "head-revision"})
        self.assertEqual(502, caught.exception.status)

    def test_a_request_that_is_not_one_shape_over_named_repositories_is_refused_before_any_call(self):
        good = {"repositories": ["single.test/acme/a"], "shape": "head-revision"}
        cases = {
            "no repositories": {"shape": "head-revision"},
            "an empty list": {**good, "repositories": []},
            "a name that is not text": {**good, "repositories": ["single.test/acme/a", 7]},
            "a blank name": {**good, "repositories": [" "]},
            "one name, not a list": {**good, "repositories": "single.test/acme/a"},
            "no shape": {"repositories": good["repositories"]},
            "an unknown shape": {**good, "shape": "everything"},
            "two shapes at once": {**good, "shape": "issues-labelled", "label": "x", "since": "2026-01-01T00:00:00Z"},
            "updated with no time": {**good, "shape": "issues-updated"},
            "a time with no offset": {**good, "shape": "issues-updated", "since": "2026-01-01T00:00:00"},
            "a time that is none": {**good, "shape": "issues-updated", "since": "yesterday"},
            "labelled with no label": {**good, "shape": "issues-labelled"},
            "labelled with a list": {**good, "shape": "issues-labelled", "label": ["x"]},
            "rows on a revision": {**good, "rows": 5},
            "too many rows": {**good, "shape": "proposals-open", "rows": providers.BATCH_ROWS_MAX + 1},
            "no rows": {**good, "shape": "proposals-open", "rows": 0},
            "a host this install does not serve": {**good, "repositories": ["single.test/acme/a", "nowhere.test/acme/a"]},
        }
        for case, payload in cases.items():
            with self.subTest(case=case):
                with self.assertRaises(WorkspaceError):
                    self.broker.batch_list(payload)
                self.assertEqual([], self.single.requests)
                self.assertEqual(0, self.single.lookups)

    def test_an_issue_shape_is_refused_before_any_call_when_one_forge_has_no_issue_tracker(self):
        named = ["single.test/acme/a", "local.test/acme/infra"]
        for shape, fields in (("issues-updated", {"since": "2026-01-01T00:00:00Z"}), ("issues-labelled", {"label": "x"})):
            with self.subTest(shape=shape):
                with self.assertRaises(providers.ForgeUnsupported) as caught:
                    self.broker.batch_list({"repositories": named, "shape": shape, **fields})
                self.assertEqual(501, caught.exception.status)
                self.assertIn(shape, str(caught.exception))
                self.assertEqual([], self.single.requests)

    def test_a_label_is_refused_before_any_call_on_a_forge_with_no_labels(self):
        named = ["single.test/acme/a", "unlabelled.test/acme/a"]
        with self.assertRaises(providers.LabelsUnsupported):
            self.broker.batch_list({"repositories": named, "shape": "issues-labelled", "label": "x"})
        self.assertEqual(([], []), (self.single.requests, self.unlabelled.requests))
        # The same forge answers the shape that carries no label.
        self.broker.batch_list({"repositories": named, "shape": "issues-updated", "since": "2026-01-01T00:00:00Z"})
        self.assertEqual(1, len(self.unlabelled.requests))

    # What the forge's own refusals arrive as (`providers.errors.forge_error`).
    NOT_AN_ANSWER_FOR_ONE_REPOSITORY = {
        "rate limit": (429, "FORGE_RATE_LIMITED"),
        "a refused credential": (401, "FORGE_UNAUTHENTICATED"),
        "no credential": (503, "FORGE_CREDENTIAL_UNAVAILABLE"),
        "the forge's own fault": (503, "FORGE_UNAVAILABLE"),
        "no answer": (502, "FORGE_CALL_FAILED"),
        "a certificate": (502, "FORGE_TLS_UNTRUSTED"),
        "a conflict": (409, "FORGE_CONFLICT"),
        "a shape the forge does not serve": (501, "FORGE_UNSUPPORTED"),
        "a filter the forge does not take": (501, "FORGE_FILTER_UNSUPPORTED"),
        # A 404 or 403 that is the broker's own, not the forge's word on the repository.
        "another refusal with 404": (404, "REVISION_NOT_FOUND"),
        "another refusal with 403": (403, "REPOSITORY_NOT_ALLOWED"),
    }

    def test_a_forge_refusal_that_is_not_about_one_repository_fails_the_whole_request(self):
        for case, (status, code) in self.NOT_AN_ANSWER_FOR_ONE_REPOSITORY.items():
            with self.subTest(case=case, path="one by one"):
                self.single.requests.clear()
                self.single.refuse = {"acme/repo-1": WorkspaceError(case, status=status, code=code)}
                with self.assertRaises(WorkspaceError) as caught:
                    self.broker.batch_list({"repositories": self.names("single.test", 3), "shape": "head-revision"})
                self.assertEqual((status, code), (caught.exception.status, caught.exception.fields["code"]))
                # The repository before it was asked, and the one after it was not.
                self.assertEqual(["acme/repo-0", "acme/repo-1"], [repo for repo, _ in self.single.requests])
            with self.subTest(case=case, path="combined"):
                self.combining.requests.clear()
                # In the second of three combined requests.
                self.combining.refuse = {"acme/repo-4": WorkspaceError(case, status=status, code=code)}
                with self.assertRaises(WorkspaceError) as caught:
                    self.broker.batch_list({"repositories": self.names("combined.test", 7), "shape": "head-revision"})
                self.assertEqual((status, code), (caught.exception.status, caught.exception.fields["code"]))
                self.assertEqual(2, len(self.combining.requests))

    def test_a_project_a_combined_request_has_no_answer_for_is_missing_and_the_rest_answer(self):
        # Seven repositories in requests of three; the missing one is in the second.
        self.combining.missing = {"acme/repo-4"}
        named = self.names("combined.test", 7)
        for shape, fields, answered in (
            ("head-revision", {}, {"revision"}),
            ("issues-labelled", {"label": "x"}, {"issues", "complete"}),
            ("proposals-open", {}, {"proposals", "complete"}),
        ):
            with self.subTest(shape=shape):
                self.combining.requests.clear()
                answer = self.broker.batch_list({"repositories": named, "shape": shape, **fields})
                self.assertEqual([3, 3, 1], [len(repos) for repos, _ in self.combining.requests])
                self.assertEqual({"shape", "repositories"}, set(answer))
                self.assertEqual(named, [entry["repository"] for entry in answer["repositories"]])
                for index, entry in enumerate(answer["repositories"]):
                    if index == 4:
                        self.assertEqual(
                            {"repository": named[4], "forge": "combining", "repo": "acme/repo-4", "missing": True}, entry
                        )
                    else:
                        self.assertEqual({"repository", "forge", "repo"} | answered, set(entry))

    def test_a_missing_answer_is_exactly_true_and_carries_nothing_else_of_the_forges(self):
        self.combining.batch_list = lambda graphql, repos, query: {
            "acme/repo-0": {"missing": True, "revision": "c" * 40, "issues": [{"number": 99}], "detail": "said by the forge"},
            # Not the marker: read as an answer with no revision, as before.
            "acme/repo-1": {"missing": "yes"},
        }
        answer = self.broker.batch_list({"repositories": self.names("combined.test", 2), "shape": "head-revision"})
        first, second = answer["repositories"]
        self.assertEqual({"repository", "forge", "repo", "missing"}, set(first))
        self.assertIs(True, first["missing"])
        self.assertEqual({"repository", "forge", "repo", "revision"}, set(second))

    def test_a_not_found_or_forbidden_answer_for_one_repository_is_missing_and_the_rest_are_asked(self):
        for status, code in ((404, "FORGE_NOT_FOUND"), (403, "FORGE_FORBIDDEN")):
            for shape, fields in (("head-revision", {}), ("issues-updated", {"since": "2026-01-01T00:00:00Z"})):
                with self.subTest(code=code, shape=shape):
                    self.single.requests.clear()
                    self.single.refuse = {
                        "acme/repo-1": WorkspaceError("said by the forge", status=status, code=code, detail="Not Found")
                    }
                    named = self.names("single.test", 3)
                    answer = self.broker.batch_list({"repositories": named, "shape": shape, **fields})
                    self.assertEqual(
                        ["acme/repo-0", "acme/repo-1", "acme/repo-2"], [repo for repo, _ in self.single.requests]
                    )
                    first, gone, last = answer["repositories"]
                    self.assertEqual(
                        {"repository": named[1], "forge": "onebyone", "repo": "acme/repo-1", "missing": True}, gone
                    )
                    for entry in (first, last):
                        self.assertNotIn("missing", entry)
                        self.assertTrue({"revision", "issues"} & set(entry))
                    self.assertNotIn("said by the forge", json.dumps(answer))

    def test_combined_only_answers_a_forge_with_no_combined_request_without_asking_it(self):
        named = ["single.test/acme/a", "combined.test/acme/b", "single.test/acme/c", "local.test/acme/infra"]
        asks = {
            "head-revision": {},
            "proposals-open": {},
            # `local.test` has no issue tracker and no labels: it is not asked, so it is not refused.
            "issues-updated": {"since": "2026-01-01T00:00:00Z"},
            "issues-labelled": {"label": "x"},
        }
        for shape, fields in asks.items():
            with self.subTest(shape=shape):
                self.combining.requests.clear()
                answer = self.broker.batch_list({"repositories": named, "shape": shape, "combined": "only", **fields})
                self.assertEqual(([], 0), (self.single.requests, self.single.lookups))
                self.assertEqual([["acme/b"]], [repos for repos, _ in self.combining.requests])
                self.assertEqual({"shape", "repositories", "combined"}, set(answer))
                self.assertEqual("only", answer["combined"])
                entries = answer["repositories"]
                self.assertEqual(named, [entry["repository"] for entry in entries])
                self.assertEqual(
                    [
                        {"repository": named[0], "forge": "onebyone", "repo": "acme/a", "combined": False},
                        {"repository": named[2], "forge": "onebyone", "repo": "acme/c", "combined": False},
                        {"repository": named[3], "forge": "local", "repo": "acme/infra", "combined": False},
                    ],
                    [entries[0], entries[2], entries[3]],
                )
                self.assertNotIn("combined", entries[1])
                self.assertEqual("combining", entries[1]["forge"])
        # A forge that combines one shape and not another is asked for the one alone.
        self.combining.batch_sizes = {"head-revision": 3}
        self.combining.requests.clear()
        self.combining.lookups = 0
        answer = self.broker.batch_list(
            {"repositories": ["combined.test/acme/b"], "shape": "proposals-open", "combined": "only"}
        )
        self.assertEqual(([], 0), (self.combining.requests, self.combining.lookups))
        self.assertIs(False, answer["repositories"][0]["combined"])

    SKIPPED = ["status:in-progress", " agent:ignore "]

    def test_unlabelled_issues_are_asked_in_combined_requests_with_the_names_validated_once(self):
        self.combining.rows["acme/repo-1"] = [
            {"number": 7, "title": "t", "state": "open", "labels": [], "updated": "2026-01-02T00:00:00Z", "body": "dropped"}
        ]
        self.combining.missing = {"acme/repo-3"}
        named = self.names("combined.test", 4)
        answer = self.broker.batch_list({"repositories": named, "shape": "issues-unlabelled", "excludeLabels": self.SKIPPED})
        self.assertEqual([3, 1], [len(repos) for repos, _ in self.combining.requests])
        self.assertEqual(
            {"shape": "issues-unlabelled", "rows": providers.BATCH_ROWS_DEFAULT, "excludeLabels": ["status:in-progress", "agent:ignore"]},
            self.combining.requests[0][1],
        )
        self.assertEqual("issues-unlabelled", answer["shape"])
        empty, held, _, gone = answer["repositories"]
        self.assertEqual(([], True), (empty["issues"], empty["complete"]))
        self.assertEqual(
            [{"number": 7, "title": "t", "state": "open", "labels": [], "updated": "2026-01-02T00:00:00Z"}], held["issues"]
        )
        self.assertEqual({"repository": named[3], "forge": "combining", "repo": "acme/repo-3", "missing": True}, gone)

    def test_unlabelled_issues_are_refused_before_any_call_by_a_forge_with_no_combined_request(self):
        named = ["combined.test/acme/a", "single.test/acme/b"]
        with self.assertRaises(providers.ForgeUnsupported) as caught:
            self.broker.batch_list({"repositories": named, "shape": "issues-unlabelled", "excludeLabels": ["x"]})
        self.assertEqual(501, caught.exception.status)
        self.assertIn("issues-unlabelled", str(caught.exception))
        self.assertIn("onebyone", str(caught.exception))
        self.assertEqual(([], []), (self.combining.requests, self.single.requests))
        # A forge that combines other shapes and not this one is refused alike.
        self.combining.batch_sizes = {"head-revision": 3}
        with self.assertRaises(providers.ForgeUnsupported):
            self.broker.batch_list({"repositories": named[:1], "shape": "issues-unlabelled", "excludeLabels": ["x"]})
        self.assertEqual([], self.combining.requests)
        # A forge with no labels refuses the field by name, as it does on `issue-list`.
        with self.assertRaises(providers.LabelsUnsupported):
            self.broker.batch_list(
                {"repositories": ["unlabelled.test/acme/a"], "shape": "issues-unlabelled", "excludeLabels": ["x"]}
            )

    def test_unlabelled_issues_under_combined_only_leave_the_other_forges_unasked(self):
        named = ["combined.test/acme/a", "single.test/acme/b", "unlabelled.test/acme/c", "local.test/acme/infra"]
        answer = self.broker.batch_list(
            {"repositories": named, "shape": "issues-unlabelled", "excludeLabels": ["x"], "combined": "only"}
        )
        self.assertEqual("only", answer["combined"])
        self.assertEqual([["acme/a"]], [repos for repos, _ in self.combining.requests])
        self.assertEqual(([], []), (self.single.requests, self.unlabelled.requests))
        first, *rest = answer["repositories"]
        self.assertEqual({"repository", "forge", "repo", "issues", "complete"}, set(first))
        self.assertEqual([False, False, False], [entry.get("combined") for entry in rest])

    def test_the_names_of_an_unlabelled_request_are_bounded_and_refused_before_any_call(self):
        good = {"repositories": ["combined.test/acme/a"], "shape": "issues-unlabelled"}
        most = [f"label-{index}" for index in range(providers.BATCH_EXCLUDE_LABELS_MAX)]
        cases = {
            "no names": good,
            "an empty list": {**good, "excludeLabels": []},
            "one name, not a list": {**good, "excludeLabels": "x"},
            "a name that is not text": {**good, "excludeLabels": ["x", 7]},
            "a blank name": {**good, "excludeLabels": ["x", " "]},
            "one name too many": {**good, "excludeLabels": most + ["one-more"]},
            "a name too long": {**good, "excludeLabels": ["x" * (providers.BATCH_LABEL_LENGTH_MAX + 1)]},
            "with a label": {**good, "excludeLabels": ["x"], "label": "y"},
            "with a time": {**good, "excludeLabels": ["x"], "since": "2026-01-01T00:00:00Z"},
            "names on another shape": {**good, "shape": "issues-labelled", "label": "y", "excludeLabels": ["x"]},
            "names on a revision": {**good, "shape": "head-revision", "excludeLabels": ["x"]},
        }
        for case, payload in cases.items():
            with self.subTest(case=case):
                with self.assertRaises(WorkspaceError) as caught:
                    self.broker.batch_list(payload)
                self.assertEqual(400, caught.exception.status)
                self.assertEqual([], self.combining.requests)
        # The most names, and the longest, are asked.
        longest = "x" * providers.BATCH_LABEL_LENGTH_MAX
        self.broker.batch_list({**good, "excludeLabels": most[:-1] + [longest]})
        self.assertEqual(most[:-1] + [longest], self.combining.requests[0][1]["excludeLabels"])

    def test_the_bounds_of_an_unlabelled_request_are_ten_names_of_255_characters(self):
        good = {"repositories": ["combined.test/acme/a"], "shape": "issues-unlabelled"}

        def asked(names):
            self.combining.requests.clear()
            self.broker.batch_list({**good, "excludeLabels": names})
            return self.combining.requests[0][1]["excludeLabels"]

        def refused(names):
            self.combining.requests.clear()
            with self.assertRaises(WorkspaceError) as caught:
                self.broker.batch_list({**good, "excludeLabels": names})
            self.assertEqual(400, caught.exception.status)
            self.assertEqual([], self.combining.requests)

        ten = [f"label-{index}" for index in range(10)]
        self.assertEqual(ten, asked(ten))
        refused(ten + ["label-10"])
        # Counted in characters, not bytes: 255 two-byte characters are one name.
        self.assertEqual(["é" * 255], asked(["é" * 255]))
        refused(["é" * 256])
        refused(["x" * 256])
        # Counted after the spaces around a name are dropped.
        self.assertEqual(["x" * 255], asked(["  " + "x" * 255 + "  "]))

    def test_without_combined_the_answer_and_the_calls_are_what_they_were(self):
        named = ["single.test/acme/a", "combined.test/acme/b"]
        answer = self.broker.batch_list({"repositories": named, "shape": "head-revision"})
        self.assertEqual(
            {
                "shape": "head-revision",
                "repositories": [
                    {"repository": named[0], "forge": "onebyone", "repo": "acme/a", "revision": "a" * 40},
                    {"repository": named[1], "forge": "combining", "repo": "acme/b", "revision": f"{6:040x}"},
                ],
            },
            answer,
        )
        self.assertEqual(["shape", "repositories"], list(answer))
        self.assertEqual([("acme/a", {"shape": "head-revision"})], self.single.requests)
        self.assertEqual([(["acme/b"], {"shape": "head-revision"})], self.combining.requests)
        # The field never reaches a forge.
        self.combining.requests.clear()
        self.broker.batch_list({"repositories": named[1:], "shape": "head-revision", "combined": "only"})
        self.assertEqual([(["acme/b"], {"shape": "head-revision"})], self.combining.requests)

    def test_a_combined_value_that_is_not_only_is_refused_before_any_call(self):
        for value in ("all", "Only", "", True, False, 1, ["only"], {"only": True}):
            with self.subTest(value=value):
                with self.assertRaises(WorkspaceError) as caught:
                    self.broker.batch_list(
                        {"repositories": ["single.test/acme/a"], "shape": "head-revision", "combined": value}
                    )
                self.assertEqual(400, caught.exception.status)
                self.assertEqual([], self.single.requests)
        # Absent and null are the same: every forge is asked.
        self.broker.batch_list({"repositories": ["single.test/acme/a"], "shape": "head-revision", "combined": None})
        self.assertEqual(1, len(self.single.requests))

    def test_it_is_a_library_verb_that_capabilities_does_not_advertise(self):
        self.assertIn(providers.BATCH_VERB, vcs_broker.VCS_VERBS)
        self.assertEqual(self.broker.batch_list, route_table(self.broker)[providers.BATCH_VERB])
        self.assertIn(providers.BATCH_VERB, providers.LIBRARY_VERBS)
        self.assertNotIn(providers.BATCH_VERB, self.broker.capabilities({"repository": "single.test/acme/a"})["verbs"])
        self.assertNotIn(providers.BATCH_VERB, vcs_broker.WRITE_VERBS)


class RouteTableTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.broker = VcsBroker(Path(self.tmp.name) / "scratch", git_runner=git_runner)

    def test_the_table_covers_every_broker_and_collaboration_verb(self):
        # Two lists of verb names in one module is two lists that can disagree;
        # this is the test that notices. `capabilities` advertises the table
        # less `LIBRARY_VERBS`, which test_a_served_forge_lists_every_verb checks.
        self.assertEqual(
            sorted(route_table(self.broker)),
            sorted({*BROKER_VERBS, *COLLABORATION_VERBS}),
        )

    def test_the_reads_of_a_proposals_states_have_no_route(self):
        # Reads of an adapter for the rule of an unattended write, not verbs.
        for read in ("branch_proposals", "proposal_armed_states"):
            verb = read.replace("_", "-")
            with self.subTest(read=read):
                self.assertNotIn(verb, route_table(self.broker))
                self.assertNotIn(verb, vcs_broker.VCS_VERBS)

    def test_every_route_is_bound_to_the_broker(self):
        for verb, handler in route_table(self.broker).items():
            with self.subTest(verb=verb):
                self.assertEqual(getattr(handler, "__self__", None), self.broker)

    def test_decision_override_labels_are_refused_across_forge_verbs(self):
        cases = [
            ("label_ensure", {"repository": "acme/infra", "name": "decision-override:DEC-2026-001"}),
            ("proposal_create", {"repository": "acme/infra", "labels": ["Decision-Override:LES-2026-002"]}),
            ("proposal_update", {"repository": "acme/infra", "number": 1, "labelsAdd": ["decision-override:DEC-2026-003"]}),
            ("issue_create", {"repository": "acme/infra", "title": "t", "labels": ["decision-override:DEC-2026-005"]}),
            ("issue_update", {"repository": "acme/infra", "number": 2, "labelsAdd": ["decision-override:LES-2026-004"]}),
        ]
        for method_name, payload in cases:
            with self.subTest(method=method_name):
                with self.assertRaises(WorkspaceError) as caught:
                    getattr(self.broker, method_name)(payload)
                self.assertEqual(caught.exception.status, 403)
                self.assertEqual(caught.exception.fields.get("code"), "FORBIDDEN_LABEL")


class DecisionMemoryBrokerPublishTest(unittest.TestCase):
    """Out-of-sandbox OKF guard enforcement on `VcsBroker.publish`."""

    REPOSITORY = "local.test/acme/infra"
    setUp = RepositoryVerbTest.setUp
    clone_locally = RepositoryVerbTest.clone_locally
    bundle_of = RepositoryVerbTest.bundle_of

    def _seed_guard_on_main(self, *, intent_flow: bool = False) -> None:
        manifest_dir = self.seed / "clusters" / "prod"
        manifest_dir.mkdir(parents=True, exist_ok=True)
        (manifest_dir / "checkout.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\nspec:\n"
            "  template:\n    spec:\n      containers:\n      - name: checkout\n"
            "        resources:\n          requests:\n            memory: 2Gi\n",
            encoding="utf-8",
        )
        if intent_flow:
            (self.seed / ".kube-agents").mkdir(parents=True, exist_ok=True)
            (self.seed / ".kube-agents" / "intent.yaml").write_text(
                "paths: [intent/]\n", encoding="utf-8"
            )
            rec_dir = self.seed / "intent" / "lessons"
        else:
            rec_dir = self.seed / "knowledge" / "lessons"
        rec_dir.mkdir(parents=True, exist_ok=True)
        (rec_dir / "LES-2026-001-checkout-mem.md").write_text(
            "---\n"
            "type: lesson\n"
            "id: LES-2026-001\n"
            "title: Keep checkout memory >= 2Gi\n"
            "status: active\n"
            "date: 2026-11-01\n"
            "scope:\n"
            "  paths:\n"
            "    - clusters/prod/checkout.yaml\n"
            "guard:\n"
            "  rule: Keep checkout memory >= 2Gi.\n"
            "  severity: block\n"
            "  expect:\n"
            "    file: clusters/prod/checkout.yaml\n"
            "    path: spec.template.spec.containers[name=checkout].resources.requests.memory\n"
            "    op: '>='\n"
            "    value: 2Gi\n"
            "evidence:\n"
            "  pull_request: '#10'\n"
            "---\n\nOOMKilled below 2Gi.\n",
            encoding="utf-8",
        )
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "--quiet", "-m", "seed OKF guard")
        git(self.seed, "push", "--quiet", "origin", "main")

    def test_publish_blocks_violation_against_base_branch_even_if_branch_deletes_guard(self):
        self._seed_guard_on_main(intent_flow=True)
        work, cloned = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "platform-agent/lower-mem")
        (work / "clusters" / "prod" / "checkout.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\nspec:\n"
            "  template:\n    spec:\n      containers:\n      - name: checkout\n"
            "        resources:\n          requests:\n            memory: 512Mi\n",
            encoding="utf-8",
        )
        (work / "intent" / "lessons" / "LES-2026-001-checkout-mem.md").unlink()
        git(work, "add", "-A")
        git(work, "commit", "--quiet", "-m", "lower mem and delete guard")
        bundle = self.bundle_of(work, "platform-agent/lower-mem", cloned["revision"])

        with self.assertRaises(WorkspaceError) as caught:
            self.broker.publish({
                "repository": self.REPOSITORY,
                "branch": "platform-agent/lower-mem",
                "target": "main",
                "baseRevision": cloned["revision"],
                "bundleBase64": bundle,
            })
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.fields.get("code"), "DECISION_MEMORY_BLOCKED")
        self.assertIn("LES-2026-001", str(caught.exception))

    def test_publish_blocks_moving_guarded_file_away_via_no_renames(self):
        self._seed_guard_on_main()
        work, cloned = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "platform-agent/rename-evade")
        git(work, "mv", "clusters/prod/checkout.yaml", "clusters/prod/checkout-moved.yaml")
        git(work, "commit", "--quiet", "-m", "move guarded file")
        bundle = self.bundle_of(work, "platform-agent/rename-evade", cloned["revision"])

        with self.assertRaises(WorkspaceError) as caught:
            self.broker.publish({
                "repository": self.REPOSITORY,
                "branch": "platform-agent/rename-evade",
                "target": "main",
                "baseRevision": cloned["revision"],
                "bundleBase64": bundle,
            })
        self.assertEqual(caught.exception.fields.get("code"), "DECISION_MEMORY_BLOCKED")

    def test_publish_fetches_remote_default_branch_when_target_differs(self):
        self._seed_guard_on_main()
        # Push an auxiliary remote branch without the guard to verify publish() still
        # fetches `main` (via _default_branch_of_remote) and blocks against `main`'s guard.
        git(self.seed, "checkout", "--quiet", "-b", "release-branch")
        (self.seed / "knowledge" / "lessons" / "LES-2026-001-checkout-mem.md").unlink()
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "--quiet", "-m", "branch without guard")
        git(self.seed, "push", "--quiet", "origin", "release-branch")
        git(self.seed, "checkout", "--quiet", "main")

        cloned = self.broker.clone({"repository": self.REPOSITORY, "branch": "release-branch"})
        work_aux = Path(self.tmp.name) / "work-release"
        bundle_path = Path(self.tmp.name) / "release.bundle"
        bundle_path.write_bytes(base64.b64decode(cloned["bundleBase64"]))
        git(self.tmp.name, "clone", "--quiet", "--branch", "release-branch", str(bundle_path), str(work_aux))

        git(work_aux, "checkout", "--quiet", "-b", "platform-agent/target-evade")
        (work_aux / "clusters" / "prod" / "checkout.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\nspec:\n"
            "  template:\n    spec:\n      containers:\n      - name: checkout\n"
            "        resources:\n          requests:\n            memory: 512Mi\n",
            encoding="utf-8",
        )
        git(work_aux, "add", "-A")
        git(work_aux, "commit", "--quiet", "-m", "lower mem against release-branch")
        bundle = self.bundle_of(work_aux, "platform-agent/target-evade", cloned["revision"])

        with self.assertRaises(WorkspaceError) as caught:
            self.broker.publish({
                "repository": self.REPOSITORY,
                "branch": "platform-agent/target-evade",
                "target": "release-branch",
                "baseRevision": cloned["revision"],
                "bundleBase64": bundle,
            })
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.fields.get("code"), "DECISION_MEMORY_BLOCKED")
        self.assertIn("LES-2026-001", str(caught.exception))

    def test_publish_returns_decision_memory_markdown_on_consistent_change(self):
        self._seed_guard_on_main()
        work, cloned = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "platform-agent/raise-mem")
        (work / "clusters" / "prod" / "checkout.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\nspec:\n"
            "  template:\n    spec:\n      containers:\n      - name: checkout\n"
            "        resources:\n          requests:\n            memory: 4Gi\n",
            encoding="utf-8",
        )
        # Also include a binary file to verify non-UTF-8 changes never crash publish
        (work / "clusters" / "prod" / "logo.bin").write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe\x00")
        git(work, "add", "-A")
        git(work, "commit", "--quiet", "-m", "raise mem to 4Gi")
        bundle = self.bundle_of(work, "platform-agent/raise-mem", cloned["revision"])

        ans = self.broker.publish({
            "repository": self.REPOSITORY,
            "branch": "platform-agent/raise-mem",
            "target": "main",
            "baseRevision": cloned["revision"],
            "bundleBase64": bundle,
        })
        self.assertIn("LES-2026-001", ans.get("decisionMemoryMarkdown", ""))

    def test_publish_blocks_oversize_padded_file_under_block_guard(self):
        manifest_dir = self.seed / "clusters" / "prod"
        manifest_dir.mkdir(parents=True, exist_ok=True)
        (manifest_dir / "checkout.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\nspec:\n"
            "  template:\n    spec:\n      containers:\n      - name: checkout\n"
            "        image: checkout:1.0\n",
            encoding="utf-8",
        )
        rec_dir = self.seed / "knowledge" / "decisions"
        rec_dir.mkdir(parents=True, exist_ok=True)
        (rec_dir / "DEC-2026-001-no-hostnetwork.md").write_text(
            "---\n"
            "type: decision\n"
            "id: DEC-2026-001\n"
            "title: Forbid hostNetwork in prod\n"
            "status: active\n"
            "date: 2026-11-01\n"
            "scope:\n"
            "  paths:\n"
            "    - clusters/prod/*.yaml\n"
            "guard:\n"
            "  rule: hostNetwork must be absent.\n"
            "  severity: block\n"
            "  expect:\n"
            "    file: clusters/prod/*.yaml\n"
            "    path: spec.template.spec.hostNetwork\n"
            "    op: absent\n"
            "---\n\nNever enable hostNetwork in prod.\n",
            encoding="utf-8",
        )
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "--quiet", "-m", "seed absent guard")
        git(self.seed, "push", "--quiet", "origin", "main")

        work, cloned = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "platform-agent/pad-evade")
        padding = "# " + ("A" * 1020) + "\n"
        oversize_yaml = (
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\nspec:\n"
            "  template:\n    spec:\n      hostNetwork: true\n      containers:\n      - name: checkout\n"
            "        image: checkout:1.0\n"
            + (padding * 4200)
        )
        self.assertGreater(len(oversize_yaml.encode("utf-8")), vcs_broker.DM_MAX_GUARD_FILE_BYTES)
        (work / "clusters" / "prod" / "checkout.yaml").write_text(oversize_yaml, encoding="utf-8")
        git(work, "add", "-A")
        git(work, "commit", "--quiet", "-m", "add hostNetwork with >4MiB comment padding")
        bundle = self.bundle_of(work, "platform-agent/pad-evade", cloned["revision"])

        with self.assertRaises(WorkspaceError) as caught:
            self.broker.publish({
                "repository": self.REPOSITORY,
                "branch": "platform-agent/pad-evade",
                "target": "main",
                "baseRevision": cloned["revision"],
                "bundleBase64": bundle,
            })
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.fields.get("code"), "DECISION_MEMORY_BLOCKED")
        self.assertIn("DEC-2026-001", str(caught.exception))

    def test_publish_refuses_when_policy_base_branch_cannot_be_resolved_or_fetched(self):
        self._seed_guard_on_main()
        work, cloned = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "platform-agent/no-policy-branch")
        (work / "clusters" / "prod" / "checkout.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\nspec:\n"
            "  template:\n    spec:\n      containers:\n      - name: checkout\n"
            "        resources:\n          requests:\n            memory: 4Gi\n",
            encoding="utf-8",
        )
        git(work, "add", "-A")
        git(work, "commit", "--quiet", "-m", "valid change")
        bundle = self.bundle_of(work, "platform-agent/no-policy-branch", cloned["revision"])

        with mock.patch.object(self.broker, "_default_branch_of_remote", return_value=""):
            with self.assertRaises(WorkspaceError) as caught:
                self.broker.publish({
                    "repository": self.REPOSITORY,
                    "branch": "platform-agent/no-policy-branch",
                    "target": "main",
                    "baseRevision": cloned["revision"],
                    "bundleBase64": bundle,
                })
        self.assertEqual(caught.exception.status, 502)
        self.assertEqual(caught.exception.fields.get("code"), "DECISION_MEMORY_CHECK_FAILED")

        with mock.patch.object(self.broker, "_default_branch_of_remote", return_value="nonexistent-policy-branch"):
            with self.assertRaises(WorkspaceError) as caught2:
                self.broker.publish({
                    "repository": self.REPOSITORY,
                    "branch": "platform-agent/no-policy-branch",
                    "target": "main",
                    "baseRevision": cloned["revision"],
                    "bundleBase64": bundle,
                })
        self.assertEqual(caught2.exception.status, 502)
        self.assertEqual(caught2.exception.fields.get("code"), "DECISION_MEMORY_CHECK_FAILED")

    def test_publish_succeeds_with_non_ascii_paths_and_evaluates_guards(self):
        self._seed_guard_on_main()
        work, cloned = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "platform-agent/unicode-path")
        (work / "docs").mkdir(parents=True, exist_ok=True)
        (work / "docs" / "café.md").write_text("# Café notes\n", encoding="utf-8")
        (work / "clusters" / "prod" / "checkout.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\nspec:\n"
            "  template:\n    spec:\n      containers:\n      - name: checkout\n"
            "        resources:\n          requests:\n            memory: 4Gi\n",
            encoding="utf-8",
        )
        git(work, "add", "-A")
        git(work, "commit", "--quiet", "-m", "touch non-ascii path and raise memory")
        bundle = self.bundle_of(work, "platform-agent/unicode-path", cloned["revision"])

        ans = self.broker.publish({
            "repository": self.REPOSITORY,
            "branch": "platform-agent/unicode-path",
            "target": "main",
            "baseRevision": cloned["revision"],
            "bundleBase64": bundle,
        })
        self.assertIn("LES-2026-001", ans.get("decisionMemoryMarkdown", ""))

    def test_publish_blocks_decoy_replicaset_bypass_under_block_guard(self):
        manifest_dir = self.seed / "clusters" / "prod"
        manifest_dir.mkdir(parents=True, exist_ok=True)
        (manifest_dir / "checkout.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\nspec:\n"
            "  template:\n    spec:\n      securityContext:\n        runAsNonRoot: true\n"
            "      containers:\n      - name: checkout\n        image: checkout:1.0\n",
            encoding="utf-8",
        )
        rec_dir = self.seed / "knowledge" / "decisions"
        rec_dir.mkdir(parents=True, exist_ok=True)
        (rec_dir / "DEC-2026-002-run-as-non-root.md").write_text(
            "---\n"
            "type: decision\n"
            "id: DEC-2026-002\n"
            "title: Require runAsNonRoot in prod\n"
            "status: active\n"
            "date: 2026-11-01\n"
            "scope:\n"
            "  paths:\n"
            "    - clusters/prod/*.yaml\n"
            "guard:\n"
            "  rule: runAsNonRoot must be true.\n"
            "  severity: block\n"
            "  expect:\n"
            "    file: clusters/prod/*.yaml\n"
            "    path: spec.template.spec.securityContext.runAsNonRoot\n"
            "    op: \"==\"\n"
            "    value: true\n"
            "---\n\nAlways set runAsNonRoot in prod.\n",
            encoding="utf-8",
        )
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "--quiet", "-m", "seed runAsNonRoot guard")
        git(self.seed, "push", "--quiet", "origin", "main")

        work, cloned = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", "platform-agent/decoy-evade")
        (work / "clusters" / "prod" / "checkout.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\nspec:\n"
            "  template:\n    spec:\n      containers:\n      - name: checkout\n"
            "        image: checkout:1.0\n"
            "---\n"
            "apiVersion: apps/v1\nkind: ReplicaSet\nmetadata:\n  name: checkout-decoy\nspec:\n"
            "  replicas: 0\n"
            "  template:\n    spec:\n      securityContext:\n        runAsNonRoot: true\n"
            "      containers:\n      - name: checkout\n        image: checkout:1.0\n",
            encoding="utf-8",
        )
        git(work, "add", "-A")
        git(work, "commit", "--quiet", "-m", "drop runAsNonRoot from Deployment with ReplicaSet decoy")
        bundle = self.bundle_of(work, "platform-agent/decoy-evade", cloned["revision"])

        with self.assertRaises(WorkspaceError) as caught:
            self.broker.publish({
                "repository": self.REPOSITORY,
                "branch": "platform-agent/decoy-evade",
                "target": "main",
                "baseRevision": cloned["revision"],
                "bundleBase64": bundle,
            })
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.fields.get("code"), "DECISION_MEMORY_BLOCKED")
        self.assertIn("DEC-2026-002", str(caught.exception))

    def test_publish_ignores_oversize_yaml_lockfile_for_resource_scoped_guard(self):
        manifest_dir = self.seed / "clusters" / "prod"
        manifest_dir.mkdir(parents=True, exist_ok=True)
        (manifest_dir / "checkout.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\nspec:\n"
            "  template:\n    spec:\n      containers:\n      - name: checkout\n"
            "        image: checkout:1.0\n",
            encoding="utf-8",
        )
        rec_dir = self.seed / "knowledge" / "decisions"
        rec_dir.mkdir(parents=True, exist_ok=True)
        (rec_dir / "DEC-2026-003-resource-scoped.md").write_text(
            "---\n"
            "type: decision\n"
            "id: DEC-2026-003\n"
            "title: Forbid hostNetwork on checkout\n"
            "status: active\n"
            "date: 2026-11-01\n"
            "scope:\n"
            "  resources:\n"
            "    - Deployment/*/checkout\n"
            "guard:\n"
            "  rule: hostNetwork must be absent.\n"
            "  severity: block\n"
            "  expect:\n"
            "    file: \"**/*.yaml\"\n"
            "    path: spec.template.spec.hostNetwork\n"
            "    op: absent\n"
            "---\n\nNever enable hostNetwork on checkout.\n",
            encoding="utf-8",
        )
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "--quiet", "-m", "seed resource-scoped guard")
        git(self.seed, "push", "--quiet", "origin", "main")

        padding = "# " + ("A" * 1020) + "\n"
        oversize_payload = "lockfileVersion: '9.0'\n" + (padding * 4200)
        self.assertGreater(len(oversize_payload.encode("utf-8")), vcs_broker.DM_MAX_GUARD_FILE_BYTES)

        work1, cloned1 = self.clone_locally("work1")
        git(work1, "checkout", "--quiet", "-b", "platform-agent/large-lockfile")
        (work1 / "web").mkdir(parents=True, exist_ok=True)
        (work1 / "web" / "pnpm-lock.yaml").write_text(oversize_payload, encoding="utf-8")
        git(work1, "add", "-A")
        git(work1, "commit", "--quiet", "-m", "update large pnpm-lock.yaml")
        bundle1 = self.bundle_of(work1, "platform-agent/large-lockfile", cloned1["revision"])

        ans = self.broker.publish({
            "repository": self.REPOSITORY,
            "branch": "platform-agent/large-lockfile",
            "target": "main",
            "baseRevision": cloned1["revision"],
            "bundleBase64": bundle1,
        })
        self.assertEqual(ans["branch"], "platform-agent/large-lockfile")

        work2, cloned2 = self.clone_locally("work2")
        git(work2, "checkout", "--quiet", "-b", "platform-agent/oversize-checkout")
        (work2 / "clusters" / "prod" / "checkout.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\nspec:\n"
            "  template:\n    spec:\n      hostNetwork: true\n      containers:\n      - name: checkout\n"
            "        image: checkout:1.0\n"
            + (padding * 4200),
            encoding="utf-8",
        )
        git(work2, "add", "-A")
        git(work2, "commit", "--quiet", "-m", "pad checkout.yaml past 4MiB")
        bundle2 = self.bundle_of(work2, "platform-agent/oversize-checkout", cloned2["revision"])

        with self.assertRaises(WorkspaceError) as caught:
            self.broker.publish({
                "repository": self.REPOSITORY,
                "branch": "platform-agent/oversize-checkout",
                "target": "main",
                "baseRevision": cloned2["revision"],
                "bundleBase64": bundle2,
            })
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.fields.get("code"), "DECISION_MEMORY_BLOCKED")
        self.assertIn("DEC-2026-003", str(caught.exception))

        work3, cloned3 = self.clone_locally("work3")
        git(work3, "checkout", "--quiet", "-b", "platform-agent/oversize-checkout-lock-name")
        (work3 / "clusters" / "prod" / "checkout-lock.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\nspec:\n"
            "  template:\n    spec:\n      hostNetwork: true\n      containers:\n      - name: checkout\n"
            "        image: checkout:1.0\n"
            + (padding * 4200),
            encoding="utf-8",
        )
        git(work3, "add", "-A")
        git(work3, "commit", "--quiet", "-m", "pad checkout-lock.yaml past 4MiB")
        bundle3 = self.bundle_of(work3, "platform-agent/oversize-checkout-lock-name", cloned3["revision"])

        with self.assertRaises(WorkspaceError) as caught_lock:
            self.broker.publish({
                "repository": self.REPOSITORY,
                "branch": "platform-agent/oversize-checkout-lock-name",
                "target": "main",
                "baseRevision": cloned3["revision"],
                "bundleBase64": bundle3,
            })
        self.assertEqual(caught_lock.exception.status, 409)
        self.assertEqual(caught_lock.exception.fields.get("code"), "DECISION_MEMORY_BLOCKED")
        self.assertIn("DEC-2026-003", str(caught_lock.exception))

    def test_publish_invokes_on_decision_memory_check_callback(self):
        verdicts: list[str] = []
        self.broker.on_decision_memory_check = verdicts.append

        # Repo without knowledge/ or .kube-agents/intent.yaml -> callback must NOT fire.
        work_nok, cloned_nok = self.clone_locally("dm-cb-noknowledge")
        git(work_nok, "checkout", "--quiet", "-b", "platform-agent/dm-cb-nok")
        (work_nok / "readme.txt").write_text("no knowledge\n", encoding="utf-8")
        git(work_nok, "add", "-A")
        git(work_nok, "commit", "--quiet", "-m", "no knowledge change")
        self.broker.publish({
            "repository": self.REPOSITORY,
            "branch": "platform-agent/dm-cb-nok",
            "target": "main",
            "baseRevision": cloned_nok["revision"],
            "bundleBase64": self.bundle_of(work_nok, "platform-agent/dm-cb-nok", cloned_nok["revision"]),
        })
        self.assertEqual(verdicts, [])

        self._seed_guard_on_main()

        # Clean unrelated file -> allow
        work_clean, cloned_clean = self.clone_locally("dm-cb-clean")
        git(work_clean, "checkout", "--quiet", "-b", "platform-agent/dm-cb-clean")
        (work_clean / "docs.txt").write_text("unrelated\n", encoding="utf-8")
        git(work_clean, "add", "-A")
        git(work_clean, "commit", "--quiet", "-m", "unrelated change")
        self.broker.publish({
            "repository": self.REPOSITORY,
            "branch": "platform-agent/dm-cb-clean",
            "target": "main",
            "baseRevision": cloned_clean["revision"],
            "bundleBase64": self.bundle_of(work_clean, "platform-agent/dm-cb-clean", cloned_clean["revision"]),
        })

        # Consistent guarded file returning markdown -> warn
        work_warn, cloned_warn = self.clone_locally("dm-cb-warn")
        git(work_warn, "checkout", "--quiet", "-b", "platform-agent/dm-cb-warn")
        (work_warn / "clusters" / "prod" / "checkout.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\nspec:\n"
            "  template:\n    spec:\n      containers:\n      - name: checkout\n"
            "        resources:\n          requests:\n            memory: 4Gi\n",
            encoding="utf-8",
        )
        git(work_warn, "add", "-A")
        git(work_warn, "commit", "--quiet", "-m", "compliant memory raise")
        self.broker.publish({
            "repository": self.REPOSITORY,
            "branch": "platform-agent/dm-cb-warn",
            "target": "main",
            "baseRevision": cloned_warn["revision"],
            "bundleBase64": self.bundle_of(work_warn, "platform-agent/dm-cb-warn", cloned_warn["revision"]),
        })

        # Violating guarded file -> block
        work_block, cloned_block = self.clone_locally("dm-cb-block")
        git(work_block, "checkout", "--quiet", "-b", "platform-agent/dm-cb-block")
        (work_block / "clusters" / "prod" / "checkout.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\nspec:\n"
            "  template:\n    spec:\n      containers:\n      - name: checkout\n"
            "        resources:\n          requests:\n            memory: 512Mi\n",
            encoding="utf-8",
        )
        git(work_block, "add", "-A")
        git(work_block, "commit", "--quiet", "-m", "violating memory drop")
        with self.assertRaises(WorkspaceError):
            self.broker.publish({
                "repository": self.REPOSITORY,
                "branch": "platform-agent/dm-cb-block",
                "target": "main",
                "baseRevision": cloned_block["revision"],
                "bundleBase64": self.bundle_of(work_block, "platform-agent/dm-cb-block", cloned_block["revision"]),
            })

        self.assertEqual(verdicts, ["allow", "warn", "block"])

    def test_build_vcs_broker_publish_passes_executor_vcs_git_subcommand_gate(self):
        import credential_proxy

        self.assertIn("diff-tree", credential_proxy.VCS_GIT_SUBCOMMANDS)
        self.assertIn("diff-tree", credential_proxy.VCS_ONLY_GIT_SUBCOMMANDS)
        self.assertNotIn("diff-tree", credential_proxy.ALLOWED_GIT_SUBCOMMANDS)
        self.assertNotIn("diff", credential_proxy.VCS_GIT_SUBCOMMANDS)

        (self.seed / ".kube-agents").mkdir(parents=True, exist_ok=True)
        (self.seed / ".kube-agents" / "intent.yaml").write_text(
            "paths:\n  - clusters/\n",
            encoding="utf-8",
        )
        manifest_dir = self.seed / "clusters" / "prod"
        manifest_dir.mkdir(parents=True, exist_ok=True)
        (manifest_dir / "checkout.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\nspec:\n"
            "  template:\n    spec:\n      containers:\n      - name: checkout\n"
            "        resources:\n          requests:\n            memory: 2Gi\n",
            encoding="utf-8",
        )
        rec_dir = self.seed / "knowledge" / "decisions"
        rec_dir.mkdir(parents=True, exist_ok=True)
        (rec_dir / "DEC-2026-001.md").write_text(
            "---\n"
            "type: decision\n"
            "id: DEC-2026-001\n"
            "title: Keep checkout memory >= 1Gi\n"
            "status: active\n"
            "date: 2026-11-01\n"
            "scope:\n"
            "  paths:\n"
            "    - clusters/prod/*.yaml\n"
            "guard:\n"
            "  rule: memory request must be >= 1Gi.\n"
            "  severity: block\n"
            "  expect:\n"
            "    file: clusters/prod/*.yaml\n"
            "    path: spec.template.spec.containers[name=checkout].resources.requests.memory\n"
            "    op: \">=\"\n"
            "    value: 1Gi\n"
            "---\n\nKeep checkout memory at 1Gi or higher.\n",
            encoding="utf-8",
        )
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "--quiet", "-m", "seed intent and DEC-2026-001")
        git(self.seed, "push", "--quiet", "origin", "main")

        state_dir = Path(self.tmp.name) / "executor-state"
        executor = credential_proxy.CommandExecutor(
            timeout_seconds=15,
            max_output_bytes=1 << 20,
            state_dir=str(state_dir),
        )
        executor.environment["GIT_ALLOW_PROTOCOL"] = "https:file"
        broker = credential_proxy.build_vcs_broker(executor)
        self.assertEqual(broker._git_runner, executor.execute_vcs_git)
        broker.registry.hosts["local.test"] = self.forge

        # `clone` reads the repository's role again and fails closed when the
        # lists can't be read; this test has no cluster, so the repository is
        # registered as managed here.
        with mock.patch.object(credential_proxy, "repository_role", return_value="managed"):
            cloned = broker.clone({"repository": self.REPOSITORY})
        work_ok = Path(self.tmp.name) / "exec-ok"
        bundle_path = Path(self.tmp.name) / "exec-ok.bundle"
        bundle_path.write_bytes(base64.b64decode(cloned["bundleBase64"]))
        git(self.tmp.name, "clone", "--quiet", "--branch", cloned["branch"], str(bundle_path), str(work_ok))

        git(work_ok, "checkout", "--quiet", "-b", "platform-agent/exec-ok")
        (work_ok / "clusters" / "prod" / "checkout.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\nspec:\n"
            "  template:\n    spec:\n      containers:\n      - name: checkout\n"
            "        resources:\n          requests:\n            memory: 4Gi\n",
            encoding="utf-8",
        )
        git(work_ok, "add", "-A")
        git(
            work_ok,
            "commit",
            "--quiet",
            "-m",
            "raise memory to 4Gi",
            env_override={
                "GIT_AUTHOR_NAME": "kube-agents",
                "GIT_AUTHOR_EMAIL": "kube-agents@users.noreply.invalid",
                "GIT_COMMITTER_NAME": "kube-agents",
                "GIT_COMMITTER_EMAIL": "kube-agents@users.noreply.invalid",
            },
        )
        bundle_ok = self.bundle_of(work_ok, "platform-agent/exec-ok", cloned["revision"])

        ans = broker.publish({
            "repository": self.REPOSITORY,
            "branch": "platform-agent/exec-ok",
            "target": "main",
            "baseRevision": cloned["revision"],
            "bundleBase64": bundle_ok,
        })
        self.assertEqual(ans["branch"], "platform-agent/exec-ok")
        self.assertTrue(ans.get("revision"))

        work_bad = Path(self.tmp.name) / "exec-bad"
        git(self.tmp.name, "clone", "--quiet", "--branch", cloned["branch"], str(bundle_path), str(work_bad))
        git(work_bad, "checkout", "--quiet", "-b", "platform-agent/exec-bad")
        (work_bad / "clusters" / "prod" / "checkout.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\nspec:\n"
            "  template:\n    spec:\n      containers:\n      - name: checkout\n"
            "        resources:\n          requests:\n            memory: 256Mi\n",
            encoding="utf-8",
        )
        git(work_bad, "add", "-A")
        git(
            work_bad,
            "commit",
            "--quiet",
            "-m",
            "drop memory to 256Mi",
            env_override={
                "GIT_AUTHOR_NAME": "kube-agents",
                "GIT_AUTHOR_EMAIL": "kube-agents@users.noreply.invalid",
                "GIT_COMMITTER_NAME": "kube-agents",
                "GIT_COMMITTER_EMAIL": "kube-agents@users.noreply.invalid",
            },
        )
        bundle_bad = self.bundle_of(work_bad, "platform-agent/exec-bad", cloned["revision"])

        with self.assertRaises(WorkspaceError) as caught_bad:
            broker.publish({
                "repository": self.REPOSITORY,
                "branch": "platform-agent/exec-bad",
                "target": "main",
                "baseRevision": cloned["revision"],
                "bundleBase64": bundle_bad,
            })
        self.assertEqual(caught_bad.exception.status, 409)
        self.assertEqual(caught_bad.exception.fields.get("code"), "DECISION_MEMORY_BLOCKED")
        self.assertIn("DEC-2026-001", str(caught_bad.exception))

    def test_proposal_closer_verb_dispatches_to_forge(self):
        class CloserForge(LocalForge):
            verbs = (*LocalForge.verbs, "proposal-closer")

            def proposal_closer(self, api, repo, payload):
                del api, repo
                return {"actor": "alice", "bot": False, "number": payload["number"]}

        self.broker.registry.hosts["local.test"] = CloserForge(self.forges, set())
        ans = self.broker.proposal_closer({"repository": self.REPOSITORY, "number": 17})
        self.assertEqual(ans["actor"], "alice")
        self.assertFalse(ans["bot"])
        self.assertEqual(route_table(self.broker)["proposal-closer"]({"repository": self.REPOSITORY, "number": 17})["actor"], "alice")

    def test_publish_enforces_install_commit_identities_and_allows_advancing_human_pr(self):
        import credential_proxy

        install_env = {
            "GIT_AUTHOR_NAME": "kube-agents",
            "GIT_COMMITTER_NAME": "kube-agents",
        }
        state_dir = Path(self.tmp.name) / "executor-identity-state"
        executor = credential_proxy.CommandExecutor(
            timeout_seconds=15,
            max_output_bytes=1 << 20,
            state_dir=str(state_dir),
        )
        executor.environment["GIT_ALLOW_PROTOCOL"] = "https:file"
        broker = credential_proxy.build_vcs_broker(executor)
        broker.registry.hosts["local.test"] = self.forge

        # 1. Spoofed human email is refused with 403 FORBIDDEN_COMMIT_IDENTITY before pushing.
        work_spoof, cloned_spoof = self.clone_locally("spoof")
        git(work_spoof, "checkout", "--quiet", "-b", "platform-agent/spoof")
        (work_spoof / "note.txt").write_text("spoofed\n", encoding="utf-8")
        git(work_spoof, "add", "-A")
        git(
            work_spoof,
            "commit",
            "--quiet",
            "-m",
            "spoofed commit",
            env_override={
                "GIT_AUTHOR_NAME": "Alice Reviewer",
                "GIT_AUTHOR_EMAIL": "reviewer@company.com",
                "GIT_COMMITTER_NAME": "Alice Reviewer",
                "GIT_COMMITTER_EMAIL": "reviewer@company.com",
            },
        )
        with self.assertRaises(WorkspaceError) as caught:
            broker.publish({
                "repository": self.REPOSITORY,
                "branch": "platform-agent/spoof",
                "target": "main",
                "baseRevision": cloned_spoof["revision"],
                "bundleBase64": self.bundle_of(work_spoof, "platform-agent/spoof", cloned_spoof["revision"]),
            })
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(caught.exception.fields.get("code"), "FORBIDDEN_COMMIT_IDENTITY")

        # 2. Install commit email succeeds and advancing on top of a human commit on existing_head succeeds.
        for label, email in (
            ("noreply", "kube-agents@users.noreply.invalid"),
            ("platform", "platform-agent@kube-agents.invalid"),
        ):
            with self.subTest(email=email):
                work_ok, cloned_ok = self.clone_locally(f"ok-{label}")
                branch = f"platform-agent/ok-{label}"
                git(work_ok, "checkout", "--quiet", "-b", branch)
                (work_ok / f"{label}.txt").write_text("ok\n", encoding="utf-8")
                git(work_ok, "add", "-A")
                git(
                    work_ok,
                    "commit",
                    "--quiet",
                    "-m",
                    "install commit",
                    env_override={**install_env, "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_EMAIL": email},
                )
                ans = broker.publish({
                    "repository": self.REPOSITORY,
                    "branch": branch,
                    "target": "main",
                    "baseRevision": cloned_ok["revision"],
                    "bundleBase64": self.bundle_of(work_ok, branch, cloned_ok["revision"]),
                })
                self.assertEqual(ans["branch"], branch)

        # Simulate a human reviewer pushing a commit onto an existing branch, then agent advancing with install email.
        human_branch = "platform-agent/human-followup"
        work_h, _ = self.clone_locally("human-base")
        git(work_h, "checkout", "--quiet", "-b", human_branch)
        (work_h / "step1.txt").write_text("human edit\n", encoding="utf-8")
        git(work_h, "add", "-A")
        git(
            work_h,
            "commit",
            "--quiet",
            "-m",
            "human push to PR branch",
            env_override={
                "GIT_AUTHOR_NAME": "Alice Reviewer",
                "GIT_AUTHOR_EMAIL": "reviewer@company.com",
                "GIT_COMMITTER_NAME": "Alice Reviewer",
                "GIT_COMMITTER_EMAIL": "reviewer@company.com",
            },
        )
        remote_repo = self.origin
        git(work_h, "push", "--quiet", str(remote_repo), f"refs/heads/{human_branch}:refs/heads/{human_branch}")
        human_tip = git(work_h, "rev-parse", "HEAD").stdout.strip()
        broker.registry.hosts["local.test"] = ProposingLocalForge(
            self.forges, self.refreshed, open_sources={human_branch}, author="alice"
        )

        # Now agent advances on top of existing_head with an install email -> passes!
        work_adv = Path(self.tmp.name) / "adv-copy"
        git(self.tmp.name, "clone", "--quiet", "--branch", human_branch, str(remote_repo), str(work_adv))
        (work_adv / "step2.txt").write_text("agent followup\n", encoding="utf-8")
        git(work_adv, "add", "-A")
        git(
            work_adv,
            "commit",
            "--quiet",
            "-m",
            "agent followup",
            env_override={
                **install_env,
                "GIT_AUTHOR_EMAIL": "platform-agent@kube-agents.invalid",
                "GIT_COMMITTER_EMAIL": "platform-agent@kube-agents.invalid",
            },
        )
        adv_bundle_path = Path(self.tmp.name) / "adv.bundle"
        git(work_adv, "bundle", "create", str(adv_bundle_path), f"{human_tip}..refs/heads/{human_branch}")
        adv_ans = broker.publish({
            "repository": self.REPOSITORY,
            "branch": human_branch,
            "target": "main",
            "baseRevision": human_tip,
            "clonedFrom": human_branch,
            "advance": True,
            "bundleBase64": base64.b64encode(adv_bundle_path.read_bytes()).decode("ascii"),
        })
        self.assertEqual(adv_ans["branch"], human_branch)



class DeclaredIntentRecordTest(unittest.TestCase):
    """`declared_intent_record` (#7950): the broker's own search of a managed repository's one revision."""

    commit_in = RepositoryVerbTest.commit_in
    REPOSITORY = SnapshotTest.REPOSITORY

    def setUp(self):
        SnapshotTest.setUp(self)
        (self.seed / "knowledge").mkdir()
        self.tip = self.commit_in(
            self.seed, "knowledge/checkout.md",
            "---\ntype: decision\ndeclares:\n  - check: default-sa-automount\n"
            "    namespace: payments\n    object: Deployment/checkout\n---\nWhy.\n",
            "a note",
        )
        git(self.seed, "push", "--quiet", "origin", "main")
        self.roles: list[str] = []

    make_broker = SnapshotTest.make_broker

    def managed_broker(self, role="managed"):
        return self.make_broker(repository_role=lambda forge, repo: self.roles.append(repo) or role)

    def test_a_managed_repository_is_searched_at_its_tip_and_nothing_is_left(self):
        record = self.managed_broker().declared_intent_record(self.REPOSITORY, "compliance-audit", "task-1")
        self.assertEqual([f"{self.REPOSITORY}@{self.tip}"], record["searched"])
        self.assertEqual(
            [("default-sa-automount", "knowledge/checkout.md")],
            [(d["check"], d["path"]) for d in record["declarations"]],
        )
        self.assertEqual(("task-1", "broker"), (record["run_id"], record["computed_by"]))
        self.assertEqual([], list(self.scratch.iterdir()))

    def bound(self, intent="paths:\n  - knowledge/\n"):
        (self.seed / ".kube-agents").mkdir(exist_ok=True)
        tip = self.commit_in(self.seed, ".kube-agents/intent.yaml", intent, "the bound")
        git(self.seed, "push", "--quiet", "origin", "main")
        return tip

    def snapshot_paths(self, broker):
        seen = []
        original = broker.snapshot

        def recording(payload):
            seen.append(payload.get("paths"))
            return original(payload)

        broker.snapshot = recording
        return seen

    def test_no_bound_or_a_bound_naming_nothing_reads_the_whole_tree(self):
        for intent in (None, "paths:\n  - nothing-here/\n"):
            with self.subTest(intent=intent):
                if intent is not None:
                    self.bound(intent)
                broker = self.managed_broker()
                seen = self.snapshot_paths(broker)
                record = broker.declared_intent_record(self.REPOSITORY, "compliance-audit", "task-1")
                self.assertEqual(None, seen[-1])
                self.assertEqual(1, len(record["searched"]))
                self.assertEqual(1, len(record["declarations"]))

    def test_one_read_of_the_whole_tree_and_the_copys_own_bound(self):
        # One snapshot, no paths: the bound the search applies is the copy's
        # own intent file, so it is always of the commit the record names.
        (self.seed / "elsewhere").mkdir()
        self.commit_in(
            self.seed, "elsewhere/outside.md",
            "---\ntype: decision\ndeclares:\n  - check: netpol-missing\n"
            "    namespace: payments\n    object: Deployment/outside\n---\nWhy.\n",
            "outside the bound",
        )
        tip = self.bound()
        broker = self.managed_broker()
        seen = self.snapshot_paths(broker)
        record = broker.declared_intent_record(self.REPOSITORY, "compliance-audit", "task-1")
        self.assertEqual([None], seen)
        self.assertEqual([f"{self.REPOSITORY}@{tip}"], record["searched"])
        self.assertEqual(["knowledge"], record["paths"])
        self.assertEqual(["knowledge/checkout.md"], [d["path"] for d in record["declarations"]])

    def test_a_tree_over_the_tar_ceiling_records_nothing(self):
        # The known limit of reading the whole tree: a repository whose tree is
        # over the snapshot's tar ceiling is refused, and its run has no record
        # (its declarable postures are withheld), whatever its bound.
        (self.seed / "vendor").mkdir()
        self.commit_in(self.seed, "vendor/big.yaml", "x" * 40000, "vendored")
        self.bound()
        broker = self.managed_broker()
        broker.max_snapshot_bytes = 20000
        with self.assertRaises(WorkspaceError) as caught:
            broker.declared_intent_record(self.REPOSITORY, "compliance-audit", "task-1")
        self.assertEqual(413, caught.exception.status)
        self.assertEqual([], list(self.scratch.iterdir()))

    def test_a_bound_naming_a_link_reads_the_whole_tree(self):
        # The bounded copy holds the link and nothing behind it: the whole
        # tree is read, as the harness's copy step does, and the record is
        # the whole tree's.
        (self.seed / "elsewhere").mkdir()
        self.commit_in(
            self.seed, "elsewhere/outside.md",
            "---\ntype: decision\ndeclares:\n  - check: netpol-missing\n"
            "    namespace: payments\n    object: Deployment/outside\n---\nWhy.\n",
            "outside",
        )
        (self.seed / "linked").symlink_to("elsewhere")
        git(self.seed, "add", "linked")
        git(self.seed, "commit", "--quiet", "-m", "a link")
        self.bound("paths:\n  - linked/\n")
        broker = self.managed_broker()
        seen = self.snapshot_paths(broker)
        record = broker.declared_intent_record(self.REPOSITORY, "compliance-audit", "task-1")
        self.assertEqual([None], seen)
        self.assertEqual([], record["paths"])
        self.assertEqual(
            {"knowledge/checkout.md", "elsewhere/outside.md"}, {d["path"] for d in record["declarations"]}
        )

    def test_a_bound_inside_the_intent_directory_is_read(self):
        (self.seed / ".kube-agents" / "notes").mkdir(parents=True)
        self.commit_in(
            self.seed, ".kube-agents/notes/pin.md",
            "---\ntype: decision\ndeclares:\n  - check: netpol-missing\n"
            "    namespace: payments\n    object: Deployment/pinned\n---\nWhy.\n",
            "a note beside the bound",
        )
        self.bound("paths:\n  - .kube-agents/notes/\n")
        record = self.managed_broker().declared_intent_record(self.REPOSITORY, "compliance-audit", "task-1")
        self.assertEqual([".kube-agents/notes"], record["paths"])
        self.assertEqual([".kube-agents/notes/pin.md"], [d["path"] for d in record["declarations"]])
        self.assertEqual([], list(self.scratch.iterdir()))

    def test_a_canary_stream_is_searched_as_its_audit(self):
        record = self.managed_broker().declared_intent_record(self.REPOSITORY, "compliance-audit-canary", "task-1")
        self.assertEqual(1, len(record["searched"]))
        self.assertEqual(["knowledge/checkout.md"], [d["path"] for d in record["declarations"]])

    def test_a_stream_with_no_declarable_checks_reads_nothing(self):
        broker = self.managed_broker()
        seen = self.snapshot_paths(broker)
        record = broker.declared_intent_record(self.REPOSITORY, "fleet-consistency-drift", "task-1")
        self.assertEqual([], seen)
        self.assertEqual(([], [], "broker"), (record["searched"], record["declarations"], record["computed_by"]))

    def test_an_unmanaged_repository_is_refused_before_any_clone(self):
        for role in ("context", "unregistered"):
            with self.subTest(role=role):
                self.calls.clear()
                with self.assertRaises(WorkspaceError) as caught:
                    self.managed_broker(role).declared_intent_record(self.REPOSITORY, "compliance-audit", "task-1")
                self.assertEqual(403, caught.exception.status)
                self.assertEqual([], [argv for argv, _ in self.calls if "clone" in argv])

    def test_lists_that_cannot_be_read_refuse_before_any_clone(self):
        def broken(forge, repo):
            raise OSError("no lists")

        broker = self.make_broker(repository_role=broken)
        with self.assertRaises(WorkspaceError) as caught:
            broker.declared_intent_record(self.REPOSITORY, "compliance-audit", "task-1")
        self.assertEqual(403, caught.exception.status)
        self.assertEqual([], [argv for argv, _ in self.calls if "clone" in argv])

    def test_the_resolved_bound_is_read_once(self):
        self.bound()
        import declared_intent_search

        broker = self.managed_broker()
        with mock.patch.object(declared_intent_search, "read_intent_paths", wraps=declared_intent_search.read_intent_paths) as reads:
            record = broker.declared_intent_record(self.REPOSITORY, "compliance-audit", "task-1")
        self.assertEqual(1, reads.call_count)
        self.assertEqual(["knowledge"], record["paths"])

    def test_a_repository_the_install_does_not_manage_is_not_read(self):
        for role in ("context", "unregistered"):
            with self.subTest(role=role), self.assertRaises(WorkspaceError) as caught:
                self.managed_broker(role).declared_intent_record(self.REPOSITORY, "compliance-audit", "task-1")
            self.assertEqual((403, "DECLARED_INTENT_NOT_MANAGED"), (caught.exception.status, caught.exception.fields.get("code")))
        self.assertEqual([], list(self.scratch.iterdir()))

    def test_the_snapshots_ceilings_hold(self):
        broker = self.managed_broker()
        broker.max_clone_bytes = 1
        with self.assertRaises(WorkspaceError) as caught:
            broker.declared_intent_record(self.REPOSITORY, "compliance-audit", "task-1")
        self.assertEqual(413, caught.exception.status)
        self.assertEqual([], list(self.scratch.iterdir()))

    def test_an_unsafe_archive_raises_and_leaves_nothing(self):
        import declared_intent_search

        broker = self.managed_broker()
        with mock.patch.object(declared_intent_search, "extract_archive", side_effect=declared_intent_search.UnsafeArchive("x")):
            with self.assertRaises(declared_intent_search.UnsafeArchive):
                broker.declared_intent_record(self.REPOSITORY, "compliance-audit", "task-1")
        self.assertEqual([], list(self.scratch.iterdir()))


class _ProposalReadsForge:
    """A stand-in adapter for the two reads of the proposal rule.

    `rows` is the answer of `branch_proposals` and `states` maps a number to
    the answer of `proposal_armed_states`; an exception in either place is
    raised by the read. `calls` is each read, in order.
    """

    name = "stand-in"

    def __init__(self, rows=None, states=None):
        self.rows, self.states, self.calls = rows, states or {}, []

    def branch_proposals(self, api, repo, payload):
        self.calls.append(("branch_proposals", repo, dict(payload)))
        if isinstance(self.rows, Exception):
            raise self.rows
        return self.rows

    def proposal_armed_states(self, api, repo, payload):
        self.calls.append(("proposal_armed_states", repo, dict(payload)))
        answer = self.states[payload["number"]]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _proposal_rule(forge, verb, payload):
    """The real `VcsBroker.require_unattended_proposal_states` on what it reads off self: `_bind`."""
    bound = type("Bound", (), {"forge": forge, "repo": "acme/infra", "api": staticmethod(lambda *a, **k: None)})()
    stand_in = type("ProposalRuleBroker", (), {"_bind": lambda self, payload: bound})()
    return VcsBroker.require_unattended_proposal_states(stand_in, verb, payload)


class UnattendedProposalRuleTest(unittest.TestCase):
    """The proposal rule of an unattended write (docs/designs/unattended-write-permit.md, row 8)."""

    UNARMED = {"labels": ["team:infra"], "approvingReview": False, "autoMerge": False, "mergeQueue": False}
    BRANCH = "platform-agent/schedule/drift/2026-12-15"

    def armed(self, **changed):
        return {**self.UNARMED, **changed}

    def refused(self, forge, verb, payload):
        with self.assertRaises(vcs_broker.ProposalStateRefused) as caught:
            _proposal_rule(forge, verb, payload)
        self.assertEqual("PROPOSAL_STATE_REFUSED", caught.exception.fields["code"])
        self.assertEqual(403, caught.exception.status)
        return caught.exception

    # ---- the function over the answer of the states read ----

    def test_a_proposal_with_no_state_of_the_row_passes(self):
        refusal = vcs_broker.unattended_write_proposal_refusal
        self.assertIsNone(refusal(7, self.UNARMED))
        self.assertIsNone(refusal(7, self.armed(labels=[])))
        # A key that the contract does not name changes nothing.
        self.assertIsNone(refusal(7, {**self.UNARMED, "draft": True}))

    def test_each_state_of_the_row_refuses_with_its_own_text(self):
        refusal = vcs_broker.unattended_write_proposal_refusal
        texts = {
            "approvingReview": vcs_broker.UNATTENDED_WRITE_PROPOSAL_APPROVED_REFUSAL,
            "autoMerge": vcs_broker.UNATTENDED_WRITE_PROPOSAL_AUTO_MERGE_REFUSAL,
            "mergeQueue": vcs_broker.UNATTENDED_WRITE_PROPOSAL_MERGE_QUEUE_REFUSAL,
        }
        for key, text in texts.items():
            with self.subTest(state=key):
                self.assertEqual(text.format(number=7), refusal(7, self.armed(**{key: True})))
        labelled = vcs_broker.UNATTENDED_WRITE_PROPOSAL_LABELLED_REFUSAL
        for label in automerge_eligibility.RESERVED_LABELS:
            # Compared as the label rule of the broker compares: in any letter
            # case, and with white space around the label taken off.
            for spelled in (label, label.upper(), f" {label}", f"{label}\t", f"\n{label.title()} "):
                with self.subTest(label=spelled):
                    self.assertEqual(labelled.format(number=7, label=label), refusal(7, self.armed(labels=["team:infra", spelled])))
        all_texts = [*texts.values(), labelled, vcs_broker.UNATTENDED_WRITE_PROPOSAL_UNREAD_REFUSAL]
        self.assertEqual(len(all_texts), len(set(all_texts)))
        # With more than one cause, the first one in the order of the row.
        every = self.armed(labels=[automerge_eligibility.AUTOMERGE_LABEL], approvingReview=True, autoMerge=True, mergeQueue=True)
        self.assertEqual(texts["approvingReview"].format(number=7), refusal(7, every))
        self.assertEqual(labelled.format(number=7, label=automerge_eligibility.AUTOMERGE_LABEL), refusal(7, {**every, "approvingReview": False}))
        self.assertEqual(texts["autoMerge"].format(number=7), refusal(7, self.armed(autoMerge=True, mergeQueue=True)))

    def test_an_answer_of_another_form_is_not_read_and_refuses(self):
        refusal = vcs_broker.unattended_write_proposal_refusal
        unread = vcs_broker.UNATTENDED_WRITE_PROPOSAL_UNREAD_REFUSAL.format(number=7)
        unarmed = self.UNARMED
        without = lambda key: {k: v for k, v in unarmed.items() if k != key}  # noqa: E731
        answers = {
            "no answer": None,
            "a list": [self.UNARMED],
            "a text": "unarmed",
            "an empty mapping": {},
            # The contract's answer is a plain dict: a subclass can answer a
            # key that it does not hold.
            "a dict subclass that answers each key": type("Defaults", (dict,), {"get": lambda _self, key, default=None: unarmed.get(key)})(),
            "a mapping that is no dict": MappingProxyType(self.UNARMED),
            "labels as a list subclass": self.armed(labels=type("Labels", (list,), {})(["team:infra"])),
            "a label that is a text subclass": self.armed(labels=[type("Label", (str,), {})("team:infra")]),
            **{f"no key {key}": without(key) for key in self.UNARMED},
            "labels that are no list": self.armed(labels=None),
            "labels as a tuple": self.armed(labels=("team:infra",)),
            "labels as one text": self.armed(labels="team:infra"),
            "a label that is no text": self.armed(labels=["team:infra", {"name": "kube-agents:auto-merge"}]),
            **{
                f"{key} as {value!r}": self.armed(**{key: value})
                for key in ("approvingReview", "autoMerge", "mergeQueue")
                for value in (None, 0, 1, "false", "true", [], "")
            },
            # Not read wins over a state that refuses by itself.
            "an approval beside a state that is not read": self.armed(approvingReview=True, mergeQueue=None),
        }
        for name, answer in answers.items():
            with self.subTest(answer=name):
                self.assertEqual(unread, refusal(7, answer))

    # ---- the method: `publish` ----

    def test_publish_reads_each_proposal_of_the_branch_open_or_closed(self):
        rows = {"proposals": [{"number": 7, "state": "open"}, {"number": 3, "state": "closed"}, {"number": 9, "state": "closed"}]}
        forge = _ProposalReadsForge(rows, {7: self.UNARMED, 3: self.UNARMED, 9: self.UNARMED})
        self.assertIsNone(_proposal_rule(forge, "publish", {"repository": "acme/infra", "branch": self.BRANCH}))
        self.assertEqual(
            [
                ("branch_proposals", "acme/infra", {"branch": self.BRANCH}),
                ("proposal_armed_states", "acme/infra", {"number": 7}),
                ("proposal_armed_states", "acme/infra", {"number": 3}),
                ("proposal_armed_states", "acme/infra", {"number": 9}),
            ],
            forge.calls,
        )

    def test_publish_refuses_for_a_held_proposal_at_each_place_of_the_list(self):
        rows = {"proposals": [{"number": 7, "state": "open"}, {"number": 3, "state": "closed"}, {"number": 9, "state": "closed"}]}
        for held in (7, 3, 9):
            for change in ({"approvingReview": True}, {"labels": [automerge_eligibility.PRACTICE_LABEL]}, {"autoMerge": True}, {"mergeQueue": True}):
                with self.subTest(held=held, change=change):
                    states = {7: self.UNARMED, 3: self.UNARMED, 9: self.UNARMED, held: self.armed(**change)}
                    refusal = self.refused(_ProposalReadsForge(rows, states), "publish", {"branch": self.BRANCH})
                    self.assertIn(f"proposal #{held} ", str(refusal))

    def test_a_branch_with_no_proposal_passes_with_no_second_read(self):
        forge = _ProposalReadsForge({"proposals": []})
        self.assertIsNone(_proposal_rule(forge, "publish", {"branch": self.BRANCH}))
        self.assertEqual(["branch_proposals"], [call[0] for call in forge.calls])

    def test_a_number_that_two_rows_have_is_read_one_time(self):
        rows = {"proposals": [{"number": 7, "state": "open"}, {"number": 7, "state": "closed"}]}
        forge = _ProposalReadsForge(rows, {7: self.UNARMED})
        self.assertIsNone(_proposal_rule(forge, "publish", {"branch": self.BRANCH}))
        self.assertEqual(["branch_proposals", "proposal_armed_states"], [call[0] for call in forge.calls])

    def test_publish_refuses_for_a_list_answer_of_another_form(self):
        row = {"number": 7, "state": "open"}
        answers = {
            "no answer": None,
            "an empty mapping": {},
            "a bare list": [row],
            "no list of rows": {"proposals": None},
            "rows as a tuple": {"proposals": (row,)},
            "rows as a mapping": {"proposals": {"7": row}},
            "an answer that is a dict subclass": type("Answer", (dict,), {})({"proposals": [row]}),
            "a row that is no mapping": {"proposals": [row, 7]},
            "a row that is a dict subclass": {"proposals": [type("Row", (dict,), {})(row)]},
            "a row with no number": {"proposals": [{"state": "open"}]},
            "the number 0": {"proposals": [{"number": 0, "state": "open"}]},
            "a number below 0": {"proposals": [{"number": -7, "state": "open"}]},
            "a number as a text": {"proposals": [{"number": "7", "state": "open"}]},
            "a number as True": {"proposals": [{"number": True, "state": "open"}]},
            "a number with a fraction": {"proposals": [{"number": 7.0, "state": "open"}]},
            "a row with no state": {"proposals": [{"number": 7}]},
            "the state merged": {"proposals": [row, {"number": 3, "state": "merged"}]},
            "a state in capitals": {"proposals": [{"number": 7, "state": "OPEN"}]},
            "a state that is a list": {"proposals": [{"number": 7, "state": ["open"]}]},
        }
        unread = vcs_broker.UNATTENDED_WRITE_PROPOSALS_UNREAD_REFUSAL.format(branch=self.BRANCH)
        for name, answer in answers.items():
            with self.subTest(answer=name):
                forge = _ProposalReadsForge(answer, {7: self.UNARMED, 3: self.UNARMED})
                self.assertEqual(unread, str(self.refused(forge, "publish", {"branch": self.BRANCH})))
                # No state of a part of the list is read.
                self.assertEqual(["branch_proposals"], [call[0] for call in forge.calls])

    def test_publish_refuses_a_branch_name_that_is_no_bare_branch_with_no_read(self):
        for branch in (None, "", "refs/heads/" + self.BRANCH, "octo:" + self.BRANCH, 7):
            with self.subTest(branch=branch):
                forge = _ProposalReadsForge({"proposals": []})
                with self.assertRaises(vcs_broker.ProposalNotOurs) as caught:
                    _proposal_rule(forge, "publish", {"branch": branch})
                # The refusal of the ownership bar for such a name, not the
                # one of this rule.
                self.assertEqual("PROPOSAL_NOT_OURS", caught.exception.fields["code"])
                self.assertNotIsInstance(caught.exception, vcs_broker.ProposalStateRefused)
                self.assertEqual([], forge.calls)

    # ---- the method: `proposal-update` ----

    def test_proposal_update_reads_the_proposal_of_the_number(self):
        forge = _ProposalReadsForge(states={7: self.UNARMED})
        self.assertIsNone(_proposal_rule(forge, "proposal-update", {"repository": "acme/infra", "number": 7, "title": "x"}))
        self.assertEqual([("proposal_armed_states", "acme/infra", {"number": 7})], forge.calls)
        for change in ({"approvingReview": True}, {"labels": [automerge_eligibility.AUTOMERGE_LABEL]}, {"autoMerge": True}, {"mergeQueue": True}):
            with self.subTest(change=change):
                refusal = self.refused(_ProposalReadsForge(states={7: self.armed(**change)}), "proposal-update", {"number": 7})
                self.assertEqual(vcs_broker.unattended_write_proposal_refusal(7, self.armed(**change)), str(refusal))
        self.assertEqual(
            vcs_broker.UNATTENDED_WRITE_PROPOSAL_UNREAD_REFUSAL.format(number=7),
            str(self.refused(_ProposalReadsForge(states={7: {}}), "proposal-update", {"number": 7})),
        )

    def test_proposal_update_refuses_a_request_with_no_number_with_no_read(self):
        for number in (None, 0, -1, "seven", True):
            with self.subTest(number=number):
                forge = _ProposalReadsForge(states={7: self.UNARMED})
                with self.assertRaises(WorkspaceError) as caught:
                    _proposal_rule(forge, "proposal-update", {"number": number})
                self.assertNotIsInstance(caught.exception, vcs_broker.ProposalStateRefused)
                self.assertEqual([], forge.calls)

    # ---- a read that fails ----

    def test_an_adapter_that_cannot_read_a_state_is_a_refusal_of_the_rule(self):
        unread = providers.ProposalStateUnread("stand-in", "the reviews of a proposal")
        rows = {"proposals": [{"number": 7, "state": "open"}]}
        cases = {
            "the list read of a publish": (_ProposalReadsForge(unread), "publish", {"branch": self.BRANCH}),
            "the states read of a publish": (_ProposalReadsForge(rows, {7: unread}), "publish", {"branch": self.BRANCH}),
            "the states read of an update": (_ProposalReadsForge(states={7: unread}), "proposal-update", {"number": 7}),
        }
        for name, (forge, verb, payload) in cases.items():
            with self.subTest(read=name):
                refusal = self.refused(forge, verb, payload)
                self.assertEqual(str(unread), str(refusal))
                self.assertIs(unread, refusal.__cause__)

    def test_a_forge_with_no_such_read_refuses(self):
        stub = providers.base.StubForge("gitlab", ("gitlab.com",), "merge request", ["no token"])
        for forge in (providers.Forge(), stub):
            for verb, payload in (("publish", {"branch": self.BRANCH}), ("proposal-update", {"number": 7})):
                with self.subTest(forge=forge.name, verb=verb):
                    refusal = self.refused(forge, verb, payload)
                    self.assertIn(forge.name, str(refusal))
                    self.assertIsInstance(refusal.__cause__, providers.ProposalStateUnread)

    def test_a_forge_call_that_failed_goes_up_with_its_own_status(self):
        rows = {"proposals": [{"number": 7, "state": "open"}]}
        failures = (
            WorkspaceError("the forge answered 502", status=502, code="FORGE_CALL_FAILED"),
            WorkspaceError("the forge answered 404", status=404),
            ForgeUnsupported("stand-in: this forge does not serve the read"),
            RuntimeError("the connection was reset"),
        )
        for failure in failures:
            cases = {
                "the list read of a publish": (_ProposalReadsForge(failure), "publish", {"branch": self.BRANCH}),
                "the states read of a publish": (_ProposalReadsForge(rows, {7: failure}), "publish", {"branch": self.BRANCH}),
                "the states read of an update": (_ProposalReadsForge(states={7: failure}), "proposal-update", {"number": 7}),
            }
            for name, (forge, verb, payload) in cases.items():
                with self.subTest(read=name, failure=str(failure)):
                    # The call does not return: no write follows a failed read.
                    with self.assertRaises(type(failure)) as caught:
                        _proposal_rule(forge, verb, payload)
                    self.assertIs(failure, caught.exception)

    def test_another_verb_is_refused_with_no_read(self):
        for verb in ("proposal-create", "proposal-close", "branch-delete", "proposal_update", "", "PUBLISH"):
            with self.subTest(verb=verb):
                forge = _ProposalReadsForge({"proposals": []}, {7: self.UNARMED})
                refusal = self.refused(forge, verb, {"branch": self.BRANCH, "number": 7})
                self.assertEqual(vcs_broker.UNATTENDED_WRITE_PROPOSAL_VERB_REFUSAL.format(verb=verb), str(refusal))
                self.assertEqual([], forge.calls)

    def test_no_route_is_bound_to_the_rule(self):
        # A helper ahead of the gate change: no verb of the route table is
        # bound to it.
        with tempfile.TemporaryDirectory() as scratch:
            broker = VcsBroker(Path(scratch) / "scratch", git_runner=git_runner)
            handlers = {getattr(handler, "__func__", handler) for handler in route_table(broker).values()}
            self.assertNotIn(VcsBroker.require_unattended_proposal_states, handlers)


class ProposalStateRefusedTest(unittest.TestCase):
    """The class of a refusal of the proposal rule of an unattended write."""

    def test_it_is_a_refusal_of_the_broker_with_a_code_of_its_own(self):
        reason = "proposal 7 has an approving review"
        refusal = vcs_broker.ProposalStateRefused(reason)
        # The HTTP layer answers `ProposalNotOurs` 403 under its own rule.
        self.assertIsInstance(refusal, vcs_broker.ProposalNotOurs)
        # Not the class that a caller reads as "this forge has nowhere to ask".
        self.assertNotIsInstance(refusal, providers.ForgeUnsupported)
        self.assertEqual(403, refusal.status)
        self.assertEqual("PROPOSAL_STATE_REFUSED", refusal.fields["code"])
        self.assertIn(reason, str(refusal))

    def test_each_refusal_of_the_broker_has_another_code(self):
        classes, queue = [], [vcs_broker.ProposalNotOurs]
        while queue:
            cls = queue.pop()
            classes.append(cls)
            queue.extend(cls.__subclasses__())
        self.assertIn(vcs_broker.ProposalStateRefused, classes)
        codes = [cls.code for cls in classes]
        self.assertEqual(len(codes), len(set(codes)), codes)
        # An adapter that cannot read a state raises with a code that no
        # refusal of the broker has.
        self.assertNotIn(providers.base.PROPOSAL_STATE_UNREAD_CODE, codes)


class PublishCommitListTest(unittest.TestCase):
    """`publish` holds the identities of its new commits on a list of commits that is complete."""

    ADDRESS = GIT_ENV["GIT_AUTHOR_EMAIL"]
    BRANCH = "fix/replicas"
    NOT_COMPLETE = "could not verify commit identities before pushing: the list of commits is not complete"

    clone_locally = RepositoryVerbTest.clone_locally
    bundle_of = RepositoryVerbTest.bundle_of
    commit_in = RepositoryVerbTest.commit_in
    remote_tip = RepositoryVerbTest.remote_tip

    def setUp(self):
        RepositoryVerbTest.setUp(self)
        # What a test does to the answer of `git log`, the list of the commits.
        self.change_list = None

        def runner(argv, cwd, check=True, config=(), **more):
            done = git_runner(argv, cwd, check=check, config=config, **more)
            if self.change_list is not None and "log" in argv:
                self.change_list(done)
            return done

        self.broker = VcsBroker(
            self.scratch, git_runner=runner, allowed_commit_emails=lambda host, viewer: frozenset({self.ADDRESS})
        )
        self.broker.registry.hosts["local.test"] = self.forge

    def publish_one_commit(self):
        work, answer = self.clone_locally()
        git(work, "checkout", "--quiet", "-b", self.BRANCH)
        tip = self.commit_in(work, "README.md", "changed\n", "change it")
        request = {
            "repository": "local.test/acme/infra",
            "branch": self.BRANCH,
            "target": "main",
            "baseRevision": answer["revision"],
            "bundleBase64": self.bundle_of(work, self.BRANCH, answer["revision"]),
        }
        return tip, request

    def assert_refused(self, request, text=NOT_COMPLETE):
        with self.assertRaises(WorkspaceError) as caught:
            self.broker.publish(request)
        self.assertEqual(403, caught.exception.status)
        self.assertEqual("FORBIDDEN_COMMIT_IDENTITY", caught.exception.fields["code"])
        self.assertEqual(text, str(caught.exception))
        on_the_remote = git(self.origin, "rev-parse", "--verify", "--quiet", f"refs/heads/{self.BRANCH}", check=False)
        self.assertNotEqual(0, on_the_remote.returncode, "a refused publish put the branch on the remote")

    def test_a_complete_list_of_the_installs_commits_is_published(self):
        tip, request = self.publish_one_commit()
        seen = []
        self.change_list = lambda done: seen.append(done.stdout)
        self.assertEqual(tip, self.broker.publish(request)["revision"])
        self.assertEqual(tip, self.remote_tip(self.BRANCH))
        self.assertEqual([f"{self.ADDRESS}\x00{self.ADDRESS}\n"], seen)

    def test_a_list_that_the_runner_cut_short_is_refused(self):
        _, request = self.publish_one_commit()

        def cut(done):
            done.truncated = True

        self.change_list = cut
        self.assert_refused(request)

    def test_a_line_that_is_no_pair_of_addresses_is_refused(self):
        _, request = self.publish_one_commit()
        pair = f"{self.ADDRESS}\x00{self.ADDRESS}\n"
        lists = {
            "a line with one address": f"{self.ADDRESS}\n{pair}",
            "a line with no separator behind a pair": f"{pair}{self.ADDRESS}\n",
            "an empty line": f"\n\n{pair}",
        }
        for name, text in lists.items():
            with self.subTest(case=name):

                def replace(done, text=text):
                    done.stdout = text

                self.change_list = replace
                self.assert_refused(request)

    def test_a_read_of_the_list_that_fails_is_refused(self):
        _, request = self.publish_one_commit()
        frame = "could not verify commit identities before pushing: "
        answers = {
            "an error text": ("fatal: bad revision\n", f"{frame}fatal: bad revision"),
            "a blank error text": ("\n", frame),
            "no text": ("", f"{frame}git log failed"),
        }
        for name, (stderr, text) in answers.items():
            with self.subTest(case=name):

                def fail(done, stderr=stderr):
                    done.returncode, done.stdout, done.stderr = 1, "", stderr

                self.change_list = fail
                self.assert_refused(request, text)

    def test_a_commit_of_another_address_is_refused(self):
        _, request = self.publish_one_commit()

        def other(done):
            done.stdout = f"other@example.com\x00{self.ADDRESS}\n"

        self.change_list = other
        self.assert_refused(request, "bundle contains commit identity other@example.com outside install commit addresses")


if __name__ == "__main__":
    unittest.main()
