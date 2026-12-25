"""Tests for the sandbox side of the version-control abstraction.

`vcs.py` is two halves and they are tested differently. The local half runs a
real `git` against a real working copy, because what it claims is that the
sandbox holds a repository rather than a directory listing — `log`, `annotate`
and the file modes are the evidence, and a mock would supply them for free. The
broker half is replaced by a recorder that speaks the same JSON, so the tests can
assert the request that would have gone over loopback.

The recorder is not a second implementation of the broker. It answers `clone`
with a bundle built from a real repository and records everything else, which is
enough for these tests and deliberately not enough to hide a protocol mismatch:
`test_vcs_broker.py` runs the real thing against the real payloads.

One class here asserts about the source text rather than about behaviour.
`AbstractionTest` is the check that this container names no forge — the property
the whole design exists for, and the one a behavioural test cannot see, because
code that shells out to `gh` for the one case the abstraction missed passes every
other test in this file.
"""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(
    0, str(Path(__file__).resolve().parents[4] / "scripts")
)

import vcs  # noqa: E402
import vcs_client  # noqa: E402

#: The copies of `vcs.py` the profile personas ship, each the same bytes as the one imported above.
PERSONA_COPIES = tuple(
    Path(__file__).resolve().parents[5] / "agents" / persona / "persona/skills/version-control/scripts/vcs.py"
    for persona in ("cluster", "project-planner")
)

#: The real `call`, which the setUp replaces with the stub broker; the record tests put it back.
REAL_CALL = vcs_client.call

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}

REAL_GIT = shutil.which("git") or "/usr/bin/git"

# The hosts `AbstractionTest` reads the sandbox source for.
FORGE_HOST_RE = re.compile(r"github\.com|gitlab\.com")


def git(cwd: Path, *args: str, check: bool = True):
    return subprocess.run(
        [REAL_GIT, *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=check,
        env={**os.environ, **GIT_ENV},
    )


class Broker:
    """A recorder in the shape of `POST /v1/vcs/<verb>`.

    `clone` is answered for real, from a repository on disk, because everything
    the local half does afterwards depends on getting a usable bundle. The rest
    records the payload and returns a canned object; what those tests are about
    is the request, which is the only thing this container composes.
    """

    def __init__(self, origin: Path, branch: str = "main") -> None:
        self.origin = origin
        self.branch = branch
        self.calls: list[tuple[str, dict]] = []
        self.answers: dict[str, dict] = {}
        self.fail: dict[str, str] = {}
        # The base the operator configured for this repository, or None. The
        # refusals it brings are the broker's own: a clone with no branch named
        # comes down on it, and a new proposal may target nothing else.
        self.base_branch: str | None = None

    def __call__(self, verb: str, payload: dict) -> dict:
        self.calls.append((verb, payload))
        if verb in self.fail:
            raise vcs.VcsError(self.fail[verb])
        if verb == "clone":
            return self._clone(payload)
        if verb == "publish":
            if not payload.get("advance"):
                # A later round adds to a proposal that already exists; only
                # the first publish starts one, so only it is held to the base.
                self._refuse_off_base(payload["target"])
            return {
                "forge": "local",
                "repo": "acme/infra",
                "branch": payload["branch"],
                "revision": self._tip_of(payload),
            }
        if verb == "capabilities":
            return {
                "forge": "local",
                "repo": "acme/infra",
                "proposalNoun": "change proposal",
                "verbs": ["clone", "publish"],
                "missing": [],
                "baseBranch": self.base_branch,
            }
        if verb == "proposal-create":
            self._refuse_off_base(payload["target"])
        return self.answers.get(verb, {"forge": "local", "repo": "acme/infra"})

    def _refuse_off_base(self, target: str) -> None:
        if self.base_branch is not None and target != self.base_branch:
            raise vcs.VcsError(
                f"acme/infra takes proposals onto {self.base_branch} only, the base "
                f"branch this install is configured with, and {target} is not it. "
                f"Use {self.base_branch} as the target.",
                code="TARGET_NOT_BASE",
            )

    def _clone(self, payload: dict) -> dict:
        branch = payload.get("branch")
        if branch is None and self.base_branch is not None:
            if git(self.origin, "rev-parse", "--verify", "--quiet",
                   f"refs/heads/{self.base_branch}", check=False).returncode != 0:
                raise vcs.VcsError(
                    f"acme/infra has no branch {self.base_branch}, the base branch "
                    "this install is configured with.",
                    code="BASE_BRANCH_MISSING",
                )
            branch = self.base_branch
        branch = branch or self.branch
        bundle = self.origin.parent / "served.bundle"
        git(self.origin, "bundle", "create", str(bundle), "HEAD", branch)
        blob = bundle.read_bytes()
        return {
            "forge": "local",
            "repo": "acme/infra",
            "branch": branch,
            "revision": git(self.origin, "rev-parse", branch).stdout.strip(),
            "size": len(blob),
            "bundleBase64": base64.b64encode(blob).decode("ascii"),
            "baseBranch": self.base_branch,
        }

    def _tip_of(self, payload: dict) -> str:
        """Read the bundle the caller sent, the way the broker would."""
        scratch = self.origin.parent / "received.bundle"
        scratch.write_bytes(base64.b64decode(payload["bundleBase64"]))
        listed = git(self.origin, "bundle", "list-heads", str(scratch)).stdout
        return listed.split()[0] if listed.split() else ""

    def payload(self, verb: str) -> dict:
        for name, payload in reversed(self.calls):
            if name == verb:
                return payload
        raise AssertionError(f"{verb} was never called; saw {[c[0] for c in self.calls]}")

    @property
    def verbs(self) -> list[str]:
        return [verb for verb, _ in self.calls]


class VcsTestCase(unittest.TestCase):
    """A working copy, a recorder, and `vcs.py` pointed at both."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)

        self.origin = base / "origin"
        self.origin.mkdir()
        git(self.origin, "init", "--quiet", "--initial-branch=main")
        (self.origin / "README.md").write_text("first line\nsecond line\n")
        (self.origin / "rotate-keys.sh").write_text("#!/bin/sh\necho rotate\n")
        os.chmod(self.origin / "rotate-keys.sh", 0o755)
        (self.origin / "inventory").mkdir()
        (self.origin / "inventory/clusters.yaml").write_text("replicas: 2\n")
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "--quiet", "-m", "seed the repository")
        (self.origin / "README.md").write_text("first line\nchanged line\n")
        git(self.origin, "commit", "--quiet", "-a", "-m", "change the second line")
        self.origin_head = git(self.origin, "rev-parse", "HEAD").stdout.strip()

        self.root = base / "vcsroot"
        self.broker = Broker(self.origin)
        for attribute, value in (
            ("ROOT", self.root),
            ("SESSIONS", self.root / ".sessions"),
            ("LOCAL_GIT", REAL_GIT),
            ("call", self.broker),
        ):
            patch = mock.patch.object(vcs_client, attribute, value)
            patch.start()
            self.addCleanup(patch.stop)

    def run_vcs(self, *argv: str) -> tuple[int, dict]:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = vcs.main(list(argv))
        return code, json.loads(buffer.getvalue())

    def clone(self, *extra: str) -> dict:
        code, answer = self.run_vcs("clone", "local.test/acme/infra", *extra)
        self.assertEqual(code, 0, answer)
        return answer

    def tree(self) -> Path:
        return Path(vcs_client.all_sessions()[0]["path"])


class IdentityWithNoRepositoryTest(VcsTestCase):
    """`identity` with nothing named and nothing cloned asks with no repository (#6389).

    A profile worker's broker answers that with the install's managed
    repositories; a named repository or a working copy keeps the old resolution.
    """

    def setUp(self):
        super().setUp()
        # A profile worker: the dispatcher's task credential file is named.
        patch = mock.patch.dict(os.environ, {"CREDENTIAL_PROXY_TASK_TOKEN_FILE": "/var/run/task/token"})
        patch.start()
        self.addCleanup(patch.stop)

    def test_nothing_named_and_nothing_cloned_sends_no_repository(self):
        code, _ = self.run_vcs("identity")
        self.assertEqual(code, 0)
        self.assertNotIn("repository", self.broker.payload("identity"))

    def test_off_a_profile_worker_the_clone_hint_stands(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("CREDENTIAL_PROXY_TASK_TOKEN_FILE", None)
            with redirect_stderr(io.StringIO()):
                buffer = io.StringIO()
                with redirect_stdout(buffer):
                    code = vcs.main(["identity"])
        self.assertNotEqual(code, 0)
        self.assertFalse(any(name == "identity" for name, _ in self.broker.calls))

    def test_a_named_repository_is_sent(self):
        code, _ = self.run_vcs("identity", "--repo", "local.test/acme/infra")
        self.assertEqual(code, 0)
        self.assertEqual(self.broker.payload("identity")["repository"], "local.test/acme/infra")

    def test_a_working_copy_still_names_its_repository(self):
        self.clone()
        code, _ = self.run_vcs("identity")
        self.assertEqual(code, 0)
        self.assertIn("repository", self.broker.payload("identity"))

    def test_managed_sends_no_repository_with_a_working_copy_present(self):
        self.clone()
        code, _ = self.run_vcs("identity", "--managed")
        self.assertEqual(code, 0)
        self.assertEqual(self.broker.payload("identity"), {})

    def test_managed_off_a_profile_worker_is_refused_without_a_call(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("CREDENTIAL_PROXY_TASK_TOKEN_FILE", None)
            code, answer = self.run_vcs("identity", "--managed")
        self.assertEqual(code, 1)
        self.assertIn("profile worker", answer["error"])
        self.assertFalse(any(name == "identity" for name, _ in self.broker.calls))

    def test_managed_takes_no_repository_login_or_bot(self):
        for extra in (("--repo", "local.test/acme/infra"), ("--login", "someone"), ("--bot",)):
            with self.subTest(extra=extra):
                code, answer = self.run_vcs("identity", "--managed", *extra)
                self.assertEqual(code, 1)
                self.assertIn("--managed", answer["error"])
        self.assertFalse(any(name == "identity" for name, _ in self.broker.calls))


# ---------------------------------------------------------------------------
# clone
# ---------------------------------------------------------------------------


class CloneTest(VcsTestCase):
    def test_a_clone_lands_as_a_repository_not_a_listing(self):
        answer = self.clone()
        self.assertEqual(answer["revision"], self.origin_head)
        self.assertEqual(answer["history"], "complete")
        self.assertEqual(answer["files"], 3)
        tree = Path(answer["path"])
        self.assertEqual(
            git(tree, "rev-list", "--count", "HEAD").stdout.strip(), "2"
        )
        self.assertEqual((tree / "inventory/clusters.yaml").read_text(), "replicas: 2\n")

    def test_the_copy_has_no_remote_to_be_talked_into_using(self):
        # A remote is a thing a later command can fetch from or push to. There
        # is nothing in this container that should ever do either; revisions go
        # up through `publish`.
        answer = self.clone()
        self.assertEqual(answer["remotes"], [])
        self.assertEqual(git(Path(answer["path"]), "remote").stdout.strip(), "")

    def test_the_agent_can_commit_in_the_copy_with_no_identity_of_its_own(self):
        """SKILL Step 2 has the agent run the sandbox git directly, not this module.

        That git reads no global or system config -- the image has neither --
        and `local_git` passes `user.name` and `user.email` as `-c` flags,
        which covers only what this module itself runs. So the pair is written
        into the copy at clone time, and this runs git the way the agent's
        shell does: no `GIT_AUTHOR_*`, no config files.

        The defect wears two faces and this is red for both. Without the
        repository-local pair, git falls back to the account: on a developer
        machine that succeeds and records somebody's personal name on an
        automation's commit, and on the sandbox image it does not succeed at
        all -- `useradd --create-home ... --uid 1000 agent` passes no
        `--comment`, so the GECOS is empty and git refuses with "empty ident
        name" after the "Please tell me who you are" hint. The Dockerfile's own
        commit guard passes `-c user.name=g -c user.email=g@x` for that reason.
        Asserting on the author covers both; asserting on the exit code would
        pass on the machine this suite usually runs on.
        """
        answer = self.clone()
        tree = Path(answer["path"])
        (tree / "inventory/clusters.yaml").write_text("replicas: 4\n")
        bare = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.root / "no-home"),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
        }
        for verb in (("add", "inventory/clusters.yaml"), ("commit", "-m", "by hand")):
            done = subprocess.run(
                [REAL_GIT, *verb], cwd=str(tree), capture_output=True, text=True, env=bare
            )
            self.assertEqual(done.returncode, 0, done.stderr)
        who = subprocess.run(
            [REAL_GIT, "log", "-1", "--format=%an <%ae>"],
            cwd=str(tree), capture_output=True, text=True, env=bare,
        )
        self.assertEqual(who.stdout.strip(), f"{vcs_client.AUTHOR_NAME} <{vcs_client.AUTHOR_EMAIL}>")

    def test_the_executable_bit_survives_the_bundle(self):
        answer = self.clone()
        self.assertTrue(os.access(Path(answer["path"]) / "rotate-keys.sh", os.X_OK))

    def test_a_second_clone_replaces_a_clean_first(self):
        first = self.clone()
        second = self.clone()
        self.assertEqual(first["path"], second["path"])
        self.assertEqual(len(vcs_client.all_sessions()), 1)

    def test_a_second_clone_refuses_to_discard_work(self):
        # It used to replace the tree silently, so a commit made here and never
        # published was gone with no message. Worse in context: the publish
        # refusals say to clone again, which pointed the caller straight at it.
        first = self.clone()
        (Path(first["path"]) / "stale.txt").write_text("x")
        code, answer = self.run_vcs("clone", "local.test/acme/infra")
        self.assertEqual(code, 1)
        self.assertIn("--force", answer["error"])
        self.assertTrue((Path(first["path"]) / "stale.txt").exists())

    def test_force_replaces_it_anyway(self):
        first = self.clone()
        (Path(first["path"]) / "stale.txt").write_text("x")
        second = self.clone("--force")
        self.assertEqual(first["path"], second["path"])
        self.assertFalse((Path(second["path"]) / "stale.txt").exists())
        self.assertEqual(len(vcs_client.all_sessions()), 1)

    def test_the_bundle_file_is_not_left_behind(self):
        self.clone()
        leftovers = [p.name for p in self.root.glob("*.bundle")]
        self.assertEqual(leftovers, [])

    def test_a_named_branch_is_passed_through(self):
        answer = self.clone("--branch", "main")
        self.assertEqual(self.broker.payload("clone")["branch"], "main")
        self.assertEqual(answer["branch"], "main")

    def test_there_is_no_depth_option_to_reach_for(self):
        # A bundle cannot carry a shallow boundary -- `git bundle create` in a
        # shallow repository writes one whose boundary revisions name parents it
        # does not hold. So the option that would produce that does not exist,
        # rather than failing at the far end where the caller cannot act on it.
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            vcs.main(["clone", "acme/infra", "--depth", "1"])

    def test_the_base_revision_is_what_the_broker_handed_out(self):
        self.clone()
        self.assertEqual(vcs_client.all_sessions()[0]["baseRevision"], self.origin_head)


# ---------------------------------------------------------------------------
# reading history, locally
# ---------------------------------------------------------------------------


class CloneOfAManagedRepositoryThatCannotBeReadTest(VcsTestCase):
    """A clone the broker fails for a managed repository names it and says to stop.

    Without that, a worker read `{"error": "vcs clone failed"}` for the
    repository a change belonged to, and opened the change on the install's
    other managed repository.
    """

    MANAGED = [
        {"type": "github", "url": "https://github.com/acme/target"},
        {"type": "gitlab", "url": "https://gitlab.com/acme/infra"},
    ]

    def setUp(self):
        super().setUp()
        import gitops_workspace

        patch = mock.patch.object(gitops_workspace, "mounted_repo_entries", self.entries)
        patch.start()
        self.addCleanup(patch.stop)
        self.managed = self.MANAGED

    def entries(self, key):
        return self.managed if key == "managed_repos" else []

    def failing_clone(self, repository: str, code: str | None = "GIT_FAILED", message: str = "vcs clone failed"):
        def call(verb, payload):
            raise vcs.VcsError(message, code=code)

        with mock.patch.object(vcs_client, "call", call):
            return self.run_vcs("clone", repository)

    def test_the_answer_names_the_repository_and_says_stop(self):
        for spelling in ("github.com/acme/target", "acme/target", "https://github.com/acme/target.git"):
            with self.subTest(spelling=spelling):
                code, answer = self.failing_clone(spelling)
                self.assertEqual(1, code)
                error = answer["error"]
                # By the managed list's own name, whatever the spelling of the argument.
                self.assertTrue(error.startswith("REPO_UNREACHABLE: acme/target: "), error)
                self.assertIn("the broker could not read it (GIT_FAILED: vcs clone failed)", error)
                self.assertIn("do not open it on another repository", error)
                self.assertTrue(error.endswith(vcs_client.STOP), error)
                self.assertEqual(1, error.count("Stop now:"))

    def test_off_a_profile_worker_the_stop_names_the_block_call(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("CREDENTIAL_PROXY_TASK_TOKEN_FILE", None)
            _, answer = self.failing_clone("acme/target")
        self.assertTrue(answer["error"].endswith(vcs_client.STOP), answer)
        self.assertIn('kanban_block(kind="needs_input")', answer["error"])

    def test_on_a_profile_worker_the_stop_names_no_tool(self):
        """A profile persona has no kanban_block: every copy of the script says to report in the answer."""
        for path in (Path(vcs.__file__), *PERSONA_COPIES):
            with self.subTest(str(path)):
                spec = importlib.util.spec_from_file_location("vcs_copy_under_test", path)
                copy = importlib.util.module_from_spec(spec)
                # No bytecode beside a persona copy: its directory is the persona content.
                with mock.patch.object(sys, "dont_write_bytecode", True):
                    spec.loader.exec_module(copy)

                def call(verb, payload):
                    raise vcs.VcsError("vcs clone failed", code="GIT_FAILED")

                buffer = io.StringIO()
                with mock.patch.dict(os.environ, {"CREDENTIAL_PROXY_TASK_TOKEN_FILE": "/var/run/task/token"}), \
                        mock.patch.object(vcs_client, "call", call), redirect_stdout(buffer):
                    code = copy.main(["clone", "acme/target"])
                error = json.loads(buffer.getvalue())["error"]
                self.assertEqual(1, code)
                self.assertTrue(error.startswith("REPO_UNREACHABLE: acme/target: "), error)
                self.assertIn("do not open it on another repository", error)
                self.assertNotIn("kanban", error)
                self.assertEqual(1, error.count("Stop now: run no further commands."))
                self.assertTrue(error.endswith(vcs_client.PROFILE_STOP), error)

    def test_a_user_and_a_token_in_the_clone_url_are_printed_nowhere(self):
        for spelling in (
            "https://deploy:ghp_s3cr3tT0ken@github.com/acme/target.git",
            "https://ghp_s3cr3tT0ken@www.github.com/acme/target?token=ghp_s3cr3tT0ken",
            "ssh://deploy:ghp_s3cr3tT0ken@ssh.github.com:443/acme/target.git",
        ):
            with self.subTest(spelling=spelling):
                code, answer = self.failing_clone(spelling)
                self.assertEqual(1, code)
                self.assertTrue(answer["error"].startswith("REPO_UNREACHABLE: acme/target: "), answer)
                self.assertNotIn("ghp_s3cr3tT0ken", json.dumps(answer))
                self.assertNotIn("deploy", json.dumps(answer))

    def test_the_code_stays_the_brokers(self):
        _, answer = self.failing_clone("acme/target")
        self.assertEqual("GIT_FAILED", answer["code"])
        self.assertEqual({"error", "code"}, set(answer))

    def test_the_forges_refusals_of_the_repository_say_it_too(self):
        for code in ("FORGE_NOT_FOUND", "FORGE_FORBIDDEN", "FORGE_UNAUTHENTICATED"):
            with self.subTest(code=code):
                _, answer = self.failing_clone("gitlab.com/acme/infra", code=code, message="HTTP 404")
                self.assertTrue(answer["error"].startswith("REPO_UNREACHABLE: gitlab.com/acme/infra: "), answer)
                self.assertEqual(code, answer["code"])

    def test_a_repository_that_is_not_managed_fails_as_it_did(self):
        for spelling in ("acme/elsewhere", "github.com/kubernetes-sigs/kustomize", "gitlab.com/acme/target"):
            with self.subTest(spelling=spelling):
                code, answer = self.failing_clone(spelling)
                self.assertEqual((1, {"error": "vcs clone failed", "code": "GIT_FAILED"}), (code, answer))

    def test_no_managed_list_fails_as_it_did(self):
        self.managed = []
        code, answer = self.failing_clone("acme/target")
        self.assertEqual((1, {"error": "vcs clone failed", "code": "GIT_FAILED"}), (code, answer))

    def test_a_refusal_that_is_not_about_reaching_the_repository_is_unchanged(self):
        for code, message in (
            ("FORGE_RATE_LIMITED", "wait"),
            ("REPOSITORY_NOT_MANAGED", "not managed"),
            (None, "the broker at x could not be reached: refused"),
        ):
            with self.subTest(code=code):
                _, answer = self.failing_clone("acme/target", code=code, message=message)
                self.assertEqual(message, answer["error"])

    def test_a_copy_holding_work_still_names_force(self):
        self.managed = [{"type": "gitlab", "url": "https://local.test/acme/infra"}]
        first = self.clone()
        (Path(first["path"]) / "stale.txt").write_text("x")
        code, answer = self.run_vcs("clone", "local.test/acme/infra")
        self.assertEqual(1, code)
        self.assertIn("--force", answer["error"])
        self.assertNotIn("Stop now", answer["error"])


class HistoryTest(VcsTestCase):
    def setUp(self):
        super().setUp()
        self.clone()
        self.broker.calls.clear()

    def test_reading_history_asks_the_broker_nothing(self):
        # This is the arm-C claim in one assertion: every question about the
        # past is answered in this container, with no credential spent.
        for argv in (
            ["log"],
            ["history", "-n", "1"],
            ["show", "HEAD"],
            ["annotate", "README.md"],
            ["blame", "README.md"],
            ["files"],
            ["manifest"],
            ["grep", "replicas"],
            ["search", "replicas"],
            ["status"],
            ["diff"],
            ["branch"],
        ):
            with self.subTest(argv=argv):
                code, answer = self.run_vcs(*argv)
                self.assertEqual(code, 0, answer)
        self.assertEqual(self.broker.calls, [])

    def test_log_prints_revisions_rather_than_an_ambiguous_argument(self):
        # `--format` carries a format string. Appended raw it becomes a
        # positional and git reads it as a revision.
        code, answer = self.run_vcs("log", "--format", "%h %s")
        self.assertEqual(code, 0)
        self.assertEqual(answer["exitCode"], 0)
        self.assertNotIn("ambiguous argument", answer["stderr"])
        self.assertIn("change the second line", answer["stdout"])

    def test_log_restricted_to_a_path(self):
        code, answer = self.run_vcs("log", "--", "inventory/clusters.yaml")
        self.assertEqual(code, 0)
        self.assertEqual(len(answer["stdout"].splitlines()), 1)

    def test_annotate_attributes_each_line_to_a_revision(self):
        code, answer = self.run_vcs("annotate", "README.md")
        self.assertEqual(code, 0)
        lines = answer["stdout"].splitlines()
        self.assertEqual(len(lines), 2)
        self.assertNotEqual(lines[0].split()[0], lines[1].split()[0])

    def test_files_reports_the_mode_the_revision_records(self):
        code, answer = self.run_vcs("files")
        self.assertEqual(code, 0)
        modes = {entry["path"]: entry["mode"] for entry in answer["files"]}
        self.assertEqual(modes["rotate-keys.sh"], "100755")
        self.assertEqual(modes["README.md"], "100644")
        self.assertEqual(answer["count"], 3)
        self.assertNotIn("stdout", answer)

    def test_grep_with_no_match_is_an_answer_not_a_failure(self):
        code, answer = self.run_vcs("grep", "nothing-matches-this")
        self.assertEqual(code, 0)
        self.assertEqual(answer["exitCode"], 0)
        self.assertEqual(answer["matches"], 0)

    def test_grep_counts_its_matches(self):
        code, answer = self.run_vcs("grep", "line")
        self.assertEqual(code, 0)
        self.assertEqual(answer["matches"], 2)

    def test_grep_treats_the_pattern_as_text_unless_asked(self):
        code, plain = self.run_vcs("grep", "replicas:")
        self.assertEqual(plain["matches"], 1)
        code, regex = self.run_vcs("grep", "--regex", "replicas: *[0-9]")
        self.assertEqual(code, 0)
        self.assertEqual(regex["matches"], 1)

    def test_status_separates_state_from_path(self):
        (self.tree() / "new.txt").write_text("x\n")
        code, answer = self.run_vcs("status")
        self.assertEqual(code, 0)
        self.assertEqual(answer["changes"], [{"state": "??", "path": "new.txt"}])


# ---------------------------------------------------------------------------
# writing, locally, then publishing
# ---------------------------------------------------------------------------


class WriteTest(VcsTestCase):
    def setUp(self):
        super().setUp()
        self.clone()
        self.broker.calls.clear()

    def change(self, path: str, text: str) -> None:
        target = self.tree() / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def test_branch_and_commit_are_local(self):
        code, branched = self.run_vcs("branch", "fix/replicas")
        self.assertEqual(code, 0)
        self.assertTrue(branched["created"])
        self.assertEqual(branched["branch"], "fix/replicas")
        self.change("inventory/clusters.yaml", "replicas: 5\n")
        code, committed = self.run_vcs("commit", "-m", "raise the replica count")
        self.assertEqual(code, 0)
        self.assertEqual(committed["files"], ["inventory/clusters.yaml"])
        self.assertFalse(committed["published"])
        self.assertEqual(self.broker.calls, [])

    def test_a_branch_of_several_changes_stays_several_revisions(self):
        # The reason `commit` is local. A protocol that only carries file
        # contents flattens the work into one revision at the far end.
        self.run_vcs("branch", "fix/replicas")
        for index in range(3):
            self.change("inventory/clusters.yaml", f"replicas: {index}\n")
            self.run_vcs("commit", "-m", f"step {index}")
        code, answer = self.run_vcs("log")
        self.assertEqual(code, 0)
        self.assertEqual(len(answer["stdout"].splitlines()), 5)
        code, published = self.run_vcs("publish")
        self.assertEqual(code, 0)
        self.assertEqual(published["revisions"], 3)

    def test_branch_switches_back_to_one_that_exists(self):
        self.run_vcs("branch", "fix/replicas")
        code, answer = self.run_vcs("branch", "main")
        self.assertEqual(code, 0)
        self.assertFalse(answer["created"])
        self.assertEqual(answer["branch"], "main")
        code, listing = self.run_vcs("branch")
        self.assertEqual(sorted(listing["branches"]), ["fix/replicas", "main"])

    def test_commit_refuses_when_nothing_changed(self):
        code, answer = self.run_vcs("commit", "-m", "nothing")
        self.assertEqual(code, 1)
        self.assertIn("nothing to record", answer["error"])

    def test_commit_with_no_paths_refuses_rather_than_sweeping_an_untracked_file(self):
        """`add --all` is what the skill forbids the agent to type by hand.

        The working copy is also where scratch output lands, so the untracked
        file is as likely to be a log as a manifest. Refusing names it; the
        alternatives are publishing it or dropping it, both silently.
        """
        self.change("inventory/clusters.yaml", "replicas: 9\n")
        self.change("debug.log", "noise\n")
        code, answer = self.run_vcs("commit", "-m", "everything")
        self.assertEqual(code, 1)
        self.assertIn("debug.log", answer["error"])

    def test_commit_with_no_paths_records_tracked_changes_including_deletions(self):
        self.change("inventory/clusters.yaml", "replicas: 9\n")
        (self.tree() / "README.md").unlink()
        code, answer = self.run_vcs("commit", "-m", "tracked only")
        self.assertEqual(code, 0, answer)
        self.assertEqual(
            sorted(answer["files"]), ["README.md", "inventory/clusters.yaml"]
        )

    def test_commit_takes_named_paths_only(self):
        self.change("inventory/clusters.yaml", "replicas: 9\n")
        self.change("untouched.txt", "leave me\n")
        code, answer = self.run_vcs(
            "commit", "inventory/clusters.yaml", "-m", "one file"
        )
        self.assertEqual(code, 0)
        self.assertEqual(answer["files"], ["inventory/clusters.yaml"])
        code, status = self.run_vcs("status")
        self.assertEqual([c["path"] for c in status["changes"]], ["untouched.txt"])

    def test_publish_sends_a_bundle_of_what_came_after_the_base(self):
        self.run_vcs("branch", "fix/replicas")
        self.change("inventory/clusters.yaml", "replicas: 5\n")
        code, committed = self.run_vcs("commit", "-m", "raise it")
        code, answer = self.run_vcs("publish")
        self.assertEqual(code, 0)
        payload = self.broker.payload("publish")
        self.assertEqual(payload["branch"], "fix/replicas")
        self.assertEqual(payload["target"], "main")
        self.assertEqual(payload["baseRevision"], self.origin_head)
        self.assertEqual(answer["revisions"], 1)
        # The bundle really is a bundle, and it really carries that revision.
        blob = base64.b64decode(payload["bundleBase64"])
        self.assertTrue(blob.startswith(b"# v2 git bundle"), blob[:20])
        self.assertIn(committed["revision"], blob.decode("latin-1"))

    def test_publish_refuses_the_cloned_branch_whatever_the_target(self):
        # Seen live: on the cloned branch, `publish --target main` passed the
        # branch==target check and fast-forwarded the branch the copy came from.
        self.change("inventory/clusters.yaml", "replicas: 5\n")
        self.run_vcs("commit", "-m", "straight onto the cloned branch")
        code, answer = self.run_vcs("publish", "--target", "release")
        self.assertEqual(code, 1)
        self.assertIn("cloned from", answer["error"])
        self.assertNotIn("publish", [name for name, _ in self.broker.calls])

    def test_publish_advance_is_the_one_way_onto_the_cloned_branch(self):
        """The flag has to reach `client.publish`, or the refusal above is a wall.

        A copy taken *of* a proposal branch in order to add to it is the one
        reason to publish the branch it came down on, and `--advance` is the
        whole of how a caller says so. Accepted by the parser and dropped on
        the way through, the second round of every review is refused with
        advice that does not work.
        """
        self.change("inventory/clusters.yaml", "replicas: 5\n")
        self.run_vcs("commit", "-m", "another round on the proposal branch")
        code, answer = self.run_vcs("publish", "--target", "release", "--advance")
        self.assertEqual(code, 0, answer)
        payload = self.broker.payload("publish")
        self.assertTrue(payload["advance"])
        self.assertEqual((payload["branch"], payload["target"]), ("main", "release"))
        # Absent, it is false rather than missing: the broker reads it either way.
        self.assertFalse(
            vcs.build_parser().parse_args(["publish", "--target", "release"]).advance
        )

    def test_publish_tells_the_broker_which_branch_the_copy_was_cloned_from(self):
        self.run_vcs("branch", "fix/replicas")
        self.change("inventory/clusters.yaml", "replicas: 5\n")
        self.run_vcs("commit", "-m", "raise it")
        code, _ = self.run_vcs("publish")
        self.assertEqual(code, 0)
        self.assertEqual(self.broker.payload("publish")["clonedFrom"], "main")

    def test_publish_advances_the_base_so_a_second_one_sends_only_the_rest(self):
        self.run_vcs("branch", "fix/replicas")
        self.change("a.txt", "a\n")
        self.run_vcs("commit", "a.txt", "-m", "a")
        self.run_vcs("publish")
        first_base = vcs_client.all_sessions()[0]["published"]["fix/replicas"]
        self.assertNotEqual(first_base, self.origin_head)
        self.change("b.txt", "b\n")
        self.run_vcs("commit", "b.txt", "-m", "b")
        code, answer = self.run_vcs("publish")
        self.assertEqual(code, 0)
        self.assertEqual(answer["revisions"], 1)
        self.assertEqual(self.broker.payload("publish")["baseRevision"], first_base)

    def test_a_second_branch_publishes_from_the_clone_point_not_the_first_tip(self):
        # Found live. The published tip used to be one scalar on the session, so
        # a branch made after another was published inherited that branch's tip
        # as its base -- a revision on no target, which the broker's ancestry
        # check reads as a rewritten target and refuses.
        self.run_vcs("branch", "fix/one")
        self.change("a.txt", "a\n")
        self.run_vcs("commit", "a.txt", "-m", "a")
        self.run_vcs("publish")
        first_tip = vcs_client.all_sessions()[0]["published"]["fix/one"]

        self.run_vcs("branch", "fix/two")
        self.change("b.txt", "b\n")
        self.run_vcs("commit", "b.txt", "-m", "b")
        code, answer = self.run_vcs("publish")
        self.assertEqual(code, 0, answer)
        payload = self.broker.payload("publish")
        self.assertEqual(payload["branch"], "fix/two")
        self.assertEqual(payload["baseRevision"], self.origin_head)
        self.assertNotEqual(payload["baseRevision"], first_tip)
        # And the first branch keeps its own answer.
        self.assertEqual(vcs_client.all_sessions()[0]["published"]["fix/one"], first_tip)

    def test_publish_refuses_when_there_is_nothing_new(self):
        code, answer = self.run_vcs("publish")
        self.assertEqual(code, 1)
        self.assertIn("no new revisions", answer["error"])
        self.assertEqual(self.broker.verbs, [])

    def test_publish_leaves_no_bundle_behind_even_when_the_broker_refuses(self):
        self.run_vcs("branch", "fix/replicas")
        self.change("a.txt", "a\n")
        self.run_vcs("commit", "a.txt", "-m", "a")
        self.broker.fail["publish"] = "main has moved on the remote"
        code, answer = self.run_vcs("publish")
        self.assertEqual(code, 1)
        self.assertIn("moved on", answer["error"])
        self.assertEqual([p.name for p in self.root.glob("*.bundle")], [])
        # And the base is not advanced by a publish that did not happen.
        self.assertEqual(vcs_client.all_sessions()[0]["baseRevision"], self.origin_head)

    def test_discard_removes_the_copy_and_its_session(self):
        path = self.tree()
        code, answer = self.run_vcs("discard")
        self.assertEqual(code, 0)
        self.assertEqual(answer["removed"], str(path))
        self.assertFalse(path.exists())
        self.assertEqual(vcs_client.all_sessions(), [])
        # Nothing is released on the credential side because nothing was held.
        self.assertEqual(self.broker.calls, [])

    def test_discard_names_which_copy_when_the_repository_is_cloned_twice(self):
        """`--branch` is the only way to say it, and a discarded copy cannot be stood in.

        The read verbs can be run from inside the copy they are about. This one
        removes the directory, so the caller is standing somewhere else by
        definition -- and with two copies of one repository and no name, there
        is nothing to resolve on.
        """
        git(self.origin, "branch", "release", "main")
        first = self.clone("--branch", "main")
        second = self.clone("--branch", "release")
        self.assertNotEqual(first["path"], second["path"])

        code, answer = self.run_vcs("discard")
        self.assertEqual(code, 1)
        self.assertIn("several working copies are here", answer["error"])

        code, answer = self.run_vcs("discard", "--branch", "release")
        self.assertEqual(code, 0, answer)
        self.assertEqual(answer["removed"], second["path"])
        self.assertFalse(Path(second["path"]).exists())
        # And only that one.
        self.assertTrue(Path(first["path"]).exists())
        self.assertEqual([s["branch"] for s in vcs_client.all_sessions()], ["main"])


# ---------------------------------------------------------------------------
# which working copy a verb is about
# ---------------------------------------------------------------------------


class SessionTest(VcsTestCase):
    def test_a_verb_needs_no_repository_when_there_is_only_one(self):
        self.clone()
        code, _ = self.run_vcs("log")
        self.assertEqual(code, 0)

    def test_the_spec_the_caller_typed_finds_the_copy(self):
        self.clone()
        for spec in ("acme/infra", "infra", "local.test/acme/infra"):
            with self.subTest(spec=spec):
                code, answer = self.run_vcs("log", "--repo", spec)
                self.assertEqual(code, 0, answer)

    def test_an_unknown_repository_says_how_to_get_one(self):
        self.clone()
        code, answer = self.run_vcs("log", "--repo", "someone/else")
        self.assertEqual(code, 1)
        self.assertIn("clone", answer["error"])

    def test_with_no_copy_at_all_the_error_says_so(self):
        code, answer = self.run_vcs("log")
        self.assertEqual(code, 1)
        self.assertIn("no local copy of anything", answer["error"])

    def test_two_copies_and_no_repo_asks_which(self):
        self.clone()
        second = dict(vcs_client.all_sessions()[0])
        second.update({"repo": "acme/other", "spec": "acme/other"})
        vcs_client.save_session(second)
        code, answer = self.run_vcs("log")
        self.assertEqual(code, 1)
        self.assertIn("--repo", answer["error"])
        self.assertIn("acme/other", answer["error"])

    def test_a_session_whose_tree_is_gone_says_to_clone_again(self):
        self.clone()
        shutil.rmtree(self.tree())
        code, answer = self.run_vcs("log")
        self.assertEqual(code, 1)
        self.assertIn("clone", answer["error"])

    def test_an_unreadable_session_file_is_skipped_not_fatal(self):
        self.clone()
        (self.root / ".sessions/broken.json").write_text("{not json")
        code, _ = self.run_vcs("log")
        self.assertEqual(code, 0)


# ---------------------------------------------------------------------------
# the collaboration verbs
# ---------------------------------------------------------------------------


class CollaborationTest(VcsTestCase):
    def setUp(self):
        super().setUp()
        self.clone()
        self.broker.calls.clear()

    def test_proposal_create_defaults_both_branches_from_the_copy(self):
        self.run_vcs("branch", "fix/replicas")
        code, _ = self.run_vcs("proposal", "create", "--title", "Raise replicas")
        self.assertEqual(code, 0)
        payload = self.broker.payload("proposal-create")
        self.assertEqual(payload["source"], "fix/replicas")
        self.assertEqual(payload["target"], "main")
        self.assertEqual(payload["title"], "Raise replicas")

    def test_proposal_create_records_the_proposal_on_stderr_and_keeps_stdout_json(self):
        # `vcs_client.call` itself, with only the broker under it stubbed: the record
        # goes to stderr for the agent pod's pr_opened plugin, and stdout stays the
        # one JSON document the model reads.
        url = "https://github.com/acme/infra/pull/12"
        self.broker.answers["proposal-create"] = {
            "proposal": {"number": 12, "title": "Raise replicas", "url": url, "state": "open"},
        }
        self.run_vcs("branch", "fix/replicas")
        stderr = io.StringIO()
        with mock.patch.object(vcs_client, "call", REAL_CALL), \
                mock.patch.object(vcs_client, "_call", self.broker), \
                redirect_stderr(stderr):
            code, out = self.run_vcs("proposal", "create", "--title", "Raise replicas")
        self.assertEqual(code, 0)
        self.assertEqual(out["proposal"]["url"], url)
        self.assertEqual(
            [json.loads(line) for line in stderr.getvalue().splitlines()],
            [{"kube-agents.event": "proposal-opened", "proposal": {"url": url, "number": 12, "title": "Raise replicas"}}],
        )

    def test_proposal_create_with_an_answer_nested_too_deep_is_one_json_error_and_no_record(self):
        """Through the real `call` and the real `vcs_call`: the broker's reply to `proposal-create` holds
        a title that nests deeper than the bound. The proposal can be open, so the text does not say "retry"."""
        bound = vcs_client.credential_proxy_client.MAX_VCS_BODY_DEPTH
        title = b"[" * bound + b"]" * bound
        deep = b'{"proposal": {"number": 12, "title": %s, "url": "https://github.com/acme/infra/pull/12"}, "claim": "c"}' % title

        def reply(request, *args, **kwargs):
            verb = request.full_url.rsplit("/", 1)[1]
            answer = self.broker(verb, json.loads(request.data))
            return io.BytesIO(deep if verb == "proposal-create" else json.dumps(answer).encode())

        self.run_vcs("branch", "fix/replicas")
        stderr = io.StringIO()
        environment = {"CREDENTIAL_PROXY_URL": "http://127.0.0.1:1", "CREDENTIAL_PROXY_TOKEN_FILE": ""}
        with mock.patch.object(vcs_client, "call", REAL_CALL), mock.patch.dict(os.environ, environment), mock.patch.object(
            vcs_client.credential_proxy_client, "open_broker_request", reply
        ), redirect_stderr(stderr):
            code, out = self.run_vcs("proposal", "create", "--title", "Raise replicas")
        self.assertEqual(code, 1)
        self.assertEqual(out, {"error": vcs_client.ANSWER_TOO_DEEP_TEXT})
        self.assertEqual(stderr.getvalue(), "")
        self.assertIn("proposal-create", [verb for verb, _ in self.broker.calls])

    def test_a_proposal_read_records_nothing(self):
        stderr = io.StringIO()
        with mock.patch.object(vcs_client, "call", REAL_CALL), \
                mock.patch.object(vcs_client, "_call", self.broker), \
                redirect_stderr(stderr):
            self.run_vcs("proposal", "list")
        self.assertEqual(stderr.getvalue(), "")

    def test_pr_and_mr_reach_the_same_verb(self):
        # The neutral noun is the command; a caller who knows one forge's word
        # for it should not have to unlearn it.
        for alias in ("pr", "mr", "proposal"):
            with self.subTest(alias=alias):
                self.broker.calls.clear()
                code, _ = self.run_vcs(alias, "list")
                self.assertEqual(code, 0)
                self.assertEqual(self.broker.verbs, ["proposal-list"])

    def test_absent_options_are_not_sent_as_nulls(self):
        code, _ = self.run_vcs("proposal", "view", "7")
        self.assertEqual(code, 0)
        payload = self.broker.payload("proposal-view")
        self.assertEqual(payload["number"], 7)
        self.assertNotIn("comments", payload)
        self.assertNotIn("diff", payload)
        self.assertNotIn("limit", payload)

    def test_flags_are_sent_when_given(self):
        code, _ = self.run_vcs("proposal", "view", "7", "--comments", "--diff", "-n", "5")
        self.assertEqual(code, 0)
        payload = self.broker.payload("proposal-view")
        self.assertTrue(payload["comments"])
        self.assertTrue(payload["diff"])
        self.assertEqual(payload["limit"], 5)

    def test_the_two_listings_read_to_the_end_take_a_page(self):
        code, _ = self.run_vcs("proposal", "list", "--page", "2")
        self.assertEqual(code, 0)
        self.assertEqual(self.broker.payload("proposal-list")["page"], 2)
        code, _ = self.run_vcs("proposal", "commits", "7", "--page", "3")
        self.assertEqual(code, 0)
        payload = self.broker.payload("proposal-commits")
        self.assertEqual((payload["number"], payload["page"]), (7, 3))
        # Absent, it is not sent as a null: the first page is the default.
        code, _ = self.run_vcs("proposal", "commits", "7")
        self.assertEqual(code, 0)
        self.assertNotIn("page", self.broker.payload("proposal-commits"))

    def test_proposal_list_can_ask_about_one_branch(self):
        """`--source`/`--target` reached the parser and not the payload once.

        The broker filters at the forge, so a flag the command line accepts
        and drops is a listing of every open proposal presented as the answer
        about one branch -- which `submit-suggestion` reads to decide whether
        a second round has somewhere to go.
        """
        code, _ = self.run_vcs(
            "proposal", "list", "--source", "fix/replicas", "--target", "release"
        )
        self.assertEqual(code, 0)
        payload = self.broker.payload("proposal-list")
        self.assertEqual((payload["source"], payload["target"]), ("fix/replicas", "release"))
        # Absent, neither is sent: an unfiltered listing is the default.
        code, _ = self.run_vcs("proposal", "list")
        self.assertEqual(code, 0)
        payload = self.broker.payload("proposal-list")
        self.assertNotIn("source", payload)
        self.assertNotIn("target", payload)

    def test_proposal_list_filters_by_labels_at_the_forge(self):
        code, _ = self.run_vcs("proposal", "list", "--labels", "audit:a1", "audit:remediation")
        self.assertEqual(code, 0)
        self.assertEqual(
            self.broker.payload("proposal-list")["labels"], ["audit:a1", "audit:remediation"]
        )
        code, _ = self.run_vcs("proposal", "list")
        self.assertEqual(code, 0)
        self.assertNotIn("labels", self.broker.payload("proposal-list"))

    def test_identity_says_when_the_login_is_an_automations(self):
        code, _ = self.run_vcs("identity", "--login", "renovate", "--bot")
        self.assertEqual(code, 0)
        payload = self.broker.payload("identity")
        self.assertEqual((payload["login"], payload["bot"]), ("renovate", True))
        code, _ = self.run_vcs("identity", "--login", "renovate")
        self.assertEqual(code, 0)
        self.assertNotIn("bot", self.broker.payload("identity"))

    def test_remote_branch_view_and_delete_carry_the_branch_and_revision(self):
        code, _ = self.run_vcs("remote-branch", "view", "platform-agent/fix")
        self.assertEqual(code, 0)
        self.assertEqual(self.broker.payload("branch-view")["branch"], "platform-agent/fix")
        code, _ = self.run_vcs(
            "remote-branch", "delete", "platform-agent/fix", "--revision", "a" * 40
        )
        self.assertEqual(code, 0)
        payload = self.broker.payload("branch-delete")
        self.assertEqual((payload["branch"], payload["revision"]), ("platform-agent/fix", "a" * 40))

    def test_remote_branch_delete_will_not_go_without_the_revision_it_read(self):
        with self.assertRaises(SystemExit):
            self.run_vcs("remote-branch", "delete", "platform-agent/fix")

    def test_issue_list_carries_state_and_labels(self):
        code, _ = self.run_vcs(
            "issue", "list", "--state", "closed", "--labels", "bug", "p1"
        )
        self.assertEqual(code, 0)
        payload = self.broker.payload("issue-list")
        self.assertEqual(payload["state"], "closed")
        self.assertEqual(payload["labels"], ["bug", "p1"])

    def test_issue_list_carries_the_labels_to_skip(self):
        code, _ = self.run_vcs(
            "issue", "list", "--without-labels", "status:in-progress", "agent:ignore"
        )
        self.assertEqual(code, 0)
        payload = self.broker.payload("issue-list")
        self.assertEqual(
            payload["excludeLabels"], ["status:in-progress", "agent:ignore"]
        )

    def test_issue_create_and_comment(self):
        code, _ = self.run_vcs("issue", "create", "--title", "Drift", "--body", "why")
        self.assertEqual(code, 0)
        self.assertEqual(self.broker.payload("issue-create")["title"], "Drift")
        code, _ = self.run_vcs("issue", "comment", "12", "--body", "fixed by #13")
        self.assertEqual(code, 0)
        self.assertEqual(self.broker.payload("issue-comment")["number"], 12)

    def test_the_migration_verbs_reach_the_broker_with_their_payloads(self):
        code, _ = self.run_vcs("proposal", "update", "7", "--title", "t2", "--add-label", "a", "--remove-label", "b")
        self.assertEqual(code, 0)
        payload = self.broker.payload("proposal-update")
        self.assertEqual((payload["number"], payload["title"], payload["labelsAdd"], payload["labelsRemove"]), (7, "t2", ["a"], ["b"]))
        self.assertNotIn("body", payload)
        code, _ = self.run_vcs("proposal", "close", "7")
        self.assertEqual(self.broker.payload("proposal-close")["number"], 7)
        code, _ = self.run_vcs("proposal", "commits", "7", "-n", "3")
        self.assertEqual(self.broker.payload("proposal-commits")["limit"], 3)
        code, _ = self.run_vcs("proposal", "ack", "7", "--comment-id", "55", "--kind", "review_comment")
        self.assertEqual(self.broker.payload("proposal-acknowledge")["comment"], {"id": 55, "kind": "review_comment"})
        code, _ = self.run_vcs("issue", "edit", "12", "--body", "more")
        self.assertEqual(self.broker.payload("issue-update")["body"], "more")
        code, _ = self.run_vcs("issue", "close", "12", "--reason", "not-planned")
        self.assertEqual(self.broker.payload("issue-close")["reason"], "not-planned")
        code, _ = self.run_vcs("issue", "list", "--query", "drift")
        self.assertEqual(self.broker.payload("issue-list")["query"], "drift")
        code, _ = self.run_vcs("label", "ensure", "status:in-progress", "--color", "fbca04")
        self.assertEqual(self.broker.payload("label-ensure")["name"], "status:in-progress")
        code, _ = self.run_vcs("whoami", "--login", "someone")
        self.assertEqual(code, 0)
        self.assertEqual(self.broker.payload("identity")["login"], "someone")

    def test_the_repository_is_the_only_thing_resolved_locally(self):
        # Which forge this is, what it calls a proposal, and how to reach its
        # API are all decided on the credential side.
        self.run_vcs("issue", "list")
        payload = self.broker.payload("issue-list")
        self.assertEqual(payload["repository"], "local.test/acme/infra")
        self.assertNotIn("forge", payload)

    def test_an_explicit_repo_needs_no_local_copy(self):
        self.run_vcs("discard")
        code, _ = self.run_vcs("issue", "list", "--repo", "other/repo")
        self.assertEqual(code, 0)
        self.assertEqual(self.broker.payload("issue-list")["repository"], "other/repo")

    def test_a_broker_refusal_reaches_the_caller_as_its_own_message(self):
        self.broker.fail["issue-view"] = "#4 is a pull request, not an issue"
        code, answer = self.run_vcs("issue", "view", "4")
        self.assertEqual(code, 1)
        self.assertIn("pull request", answer["error"])


class ConfiguredBaseTest(VcsTestCase):
    """A repository the operator pinned to `release`, as the broker reports it."""

    def setUp(self):
        super().setUp()
        git(self.origin, "branch", "release", "main")
        git(self.origin, "branch", "fix/under-review", "main")
        self.broker.base_branch = "release"

    def start_a_change(self) -> None:
        self.clone()
        self.run_vcs("branch", "fix/replicas")
        (self.tree() / "inventory/clusters.yaml").write_text("replicas: 5\n")
        self.run_vcs("commit", "-m", "raise it")

    def test_a_clone_comes_down_on_the_base_and_says_which_it_is(self):
        answer = self.clone()
        self.assertEqual(answer["branch"], "release")
        self.assertEqual(answer["baseBranch"], "release")

    def test_with_nothing_configured_the_base_is_null(self):
        self.broker.base_branch = None
        answer = self.clone()
        self.assertEqual(answer["branch"], "main")
        self.assertIsNone(answer["baseBranch"])

    def test_capabilities_answers_the_base_with_no_copy(self):
        code, answer = self.run_vcs("capabilities", "--repo", "local.test/acme/infra")
        self.assertEqual(code, 0, answer)
        self.assertEqual(answer["baseBranch"], "release")

    def test_publish_and_proposal_create_default_to_the_base(self):
        self.start_a_change()
        code, answer = self.run_vcs("publish")
        self.assertEqual(code, 0, answer)
        self.assertEqual(self.broker.payload("publish")["target"], "release")
        code, answer = self.run_vcs("proposal", "create", "--title", "Raise replicas")
        self.assertEqual(code, 0, answer)
        self.assertEqual(self.broker.payload("proposal-create")["target"], "release")

    def test_a_proposal_from_a_copy_of_another_branch_still_goes_onto_the_base(self):
        # The copy came down on fix/under-review, so the branch it was cloned
        # from is not the base. Defaulting to that branch would propose onto
        # fix/under-review, which the broker refuses; the default is the base.
        self.clone("--branch", "fix/under-review")
        code, answer = self.run_vcs("proposal", "create", "--title", "t")
        self.assertEqual(code, 0, answer)
        self.assertEqual(self.broker.payload("proposal-create")["source"], "fix/under-review")
        self.assertEqual(self.broker.payload("proposal-create")["target"], "release")

    def test_a_copy_of_another_branch_is_refused_a_default_publish_locally(self):
        # Defaulted onto release, the broker would compare the copy's clone
        # point (main's tip) with release and answer BASE_MOVED, a refusal that
        # names the wrong cause. The copy knows both branches and says so.
        self.clone("--branch", "main")
        self.run_vcs("branch", "fix/x")
        (self.tree() / "inventory/clusters.yaml").write_text("replicas: 7\n")
        self.run_vcs("commit", "-m", "raise it")
        code, answer = self.run_vcs("publish")
        self.assertEqual(code, 1)
        self.assertIn("cloned from main", answer["error"])
        self.assertIn("go onto release", answer["error"])
        self.assertIn("Clone again with no branch", answer["error"])
        self.assertNotIn("publish", self.broker.verbs)

    def test_with_nothing_configured_a_copy_of_any_branch_publishes_onto_it(self):
        self.broker.base_branch = None
        self.clone("--branch", "fix/under-review")
        self.run_vcs("branch", "fix/x")
        (self.tree() / "inventory/clusters.yaml").write_text("replicas: 7\n")
        self.run_vcs("commit", "-m", "raise it")
        code, answer = self.run_vcs("publish")
        self.assertEqual(code, 0, answer)
        self.assertEqual(self.broker.payload("publish")["target"], "fix/under-review")

    def test_another_target_for_a_new_proposal_is_refused_naming_the_base(self):
        self.start_a_change()
        for argv in (
            ("publish", "--target", "main"),
            ("proposal", "create", "--title", "t", "--target", "main"),
        ):
            with self.subTest(argv=argv):
                code, answer = self.run_vcs(*argv)
                self.assertEqual(code, 1)
                self.assertEqual(answer["code"], "TARGET_NOT_BASE")
                self.assertIn("release", answer["error"])

    def test_a_later_round_keeps_the_target_its_proposal_already_has(self):
        self.clone("--branch", "fix/under-review")
        (self.tree() / "inventory/clusters.yaml").write_text("replicas: 6\n")
        self.run_vcs("commit", "-m", "another round")
        code, answer = self.run_vcs("publish", "--target", "main", "--advance")
        self.assertEqual(code, 0, answer)
        self.assertEqual(self.broker.payload("publish")["target"], "main")

    def test_a_base_the_remote_does_not_have_is_refused_by_name(self):
        self.broker.base_branch = "nope"
        code, answer = self.run_vcs("clone", "local.test/acme/infra")
        self.assertEqual(code, 1)
        self.assertEqual(answer["code"], "BASE_BRANCH_MISSING")
        self.assertIn("nope", answer["error"])


# ---------------------------------------------------------------------------
# talking to the broker
# ---------------------------------------------------------------------------


class BrokerCallTest(unittest.TestCase):
    """`vcs.call` itself, which the other classes replace."""

    def test_without_an_endpoint_the_error_says_where_this_runs(self):
        with mock.patch.dict(os.environ, {"CREDENTIAL_PROXY_URL": ""}):
            with self.assertRaises(vcs.VcsError) as caught:
                vcs_client.call("clone", {})
        self.assertIn("shell sandbox", str(caught.exception))

    def test_a_broker_without_the_routes_is_named_as_an_old_image(self):
        # The shape an old credential-proxy actually answers with: a 404 with
        # no code of its own, either from the route lookup or from the generic
        # handler on an image older than the `/v1/vcs/` namespace. This test
        # asserted the `VCS_UNAVAILABLE` arm instead, which `build_vcs_broker`
        # says a running broker never takes -- so the message it pinned
        # ("older than this skill") described a path the code did not reach,
        # and the skew it was written for was reported as `BROKER_UNREACHABLE`.
        #
        # There is no switch, so the refusal must not read like one. "Turned
        # off" would send whoever hit it looking for a configuration field that
        # does not exist.
        with mock.patch.dict(
            os.environ, {"CREDENTIAL_PROXY_URL": "http://127.0.0.1:8080"}
        ), mock.patch.object(
            vcs_client.credential_proxy_client,
            "vcs_call",
            side_effect=vcs_client.credential_proxy_client.WorkspaceRequestError(
                404, {"status": "not_found"}
            ),
        ):
            with self.assertRaises(vcs.VcsError) as caught:
                vcs_client.call("clone", {})
        self.assertIn("older than this skill", str(caught.exception))
        self.assertNotIn("turned off", str(caught.exception))
        # Coded, because every consumer reports a codeless refusal as
        # `BROKER_UNREACHABLE` -- and this broker answered.
        self.assertEqual(caught.exception.code, "BROKER_ROUTE_UNSUPPORTED")

    def test_version_control_unbuilt_says_to_report_it_rather_than_roll(self):
        """`VCS_UNAVAILABLE` keeps an arm, and stops claiming to be the skew.

        `build_vcs_broker` is "Always built; there is no switch", so a broker
        serving requests cannot send this. It is still not a broker that is
        down, so it keeps the code -- but telling an operator to roll an image
        forward would send them after a version skew that is not what happened.
        """
        with mock.patch.dict(
            os.environ, {"CREDENTIAL_PROXY_URL": "http://127.0.0.1:8080"}
        ), mock.patch.object(
            vcs_client.credential_proxy_client,
            "vcs_call",
            side_effect=vcs_client.credential_proxy_client.WorkspaceUnavailable(
                "VCS_UNAVAILABLE"
            ),
        ):
            with self.assertRaises(vcs.VcsError) as caught:
                vcs_client.call("clone", {})
        self.assertEqual(caught.exception.code, "BROKER_ROUTE_UNSUPPORTED")
        self.assertIn("report it", str(caught.exception))
        self.assertNotIn("older than this skill", str(caught.exception))

    def test_a_request_error_surfaces_the_broker_s_own_wording(self):
        error = vcs_client.credential_proxy_client.WorkspaceRequestError(
            "publish failed",
            payload={"error": "fix/x has diverged", "code": "BRANCH_DIVERGED", "detail": "at 1234abcd"},
        )
        with mock.patch.dict(
            os.environ, {"CREDENTIAL_PROXY_URL": "http://127.0.0.1:8080"}
        ), mock.patch.object(
            vcs_client.credential_proxy_client, "vcs_call", side_effect=error
        ):
            with self.assertRaises(vcs.VcsError) as caught:
                vcs_client.call("publish", {})
        self.assertEqual(str(caught.exception), "fix/x has diverged")
        # Review finding: the code and detail SKILL.md tells the agent to act on
        # were stripped here. They travel, and main() prints them.
        self.assertEqual(caught.exception.code, "BRANCH_DIVERGED")
        self.assertEqual(
            caught.exception.as_json(),
            {"error": "fix/x has diverged", "code": "BRANCH_DIVERGED", "detail": "at 1234abcd"},
        )

    def test_main_prints_the_refusal_code_when_the_broker_sent_one(self):
        error = vcs_client.credential_proxy_client.WorkspaceRequestError(
            "refused", payload={"error": "main is the remote's default branch.", "code": "PROTECTED_BRANCH"}
        )
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            vcs_client, "ROOT", Path(tmp)
        ), mock.patch.dict(
            os.environ, {"CREDENTIAL_PROXY_URL": "http://127.0.0.1:8080"}
        ), mock.patch.object(
            vcs_client.credential_proxy_client, "vcs_call", side_effect=error
        ), redirect_stdout(out):
            code = vcs.main(["capabilities", "acme/infra"])
        self.assertEqual(code, 1)
        printed = json.loads(out.getvalue())
        self.assertEqual(printed["code"], "PROTECTED_BRANCH")
        self.assertNotIn("detail", printed)


    @staticmethod
    def nested_lists(levels):
        document = []
        for _ in range(levels - 1):
            document = [document]
        return document

    def main_with_the_broker_answer(self, **vcs_call):
        """Run `capabilities` with `vcs_call` as a stand-in; the exit code and the one JSON object on stdout."""
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            vcs_client, "ROOT", Path(tmp)
        ), mock.patch.dict(
            os.environ, {"CREDENTIAL_PROXY_URL": "http://127.0.0.1:8080"}
        ), mock.patch.object(
            vcs_client.credential_proxy_client, "vcs_call", **vcs_call
        ), redirect_stdout(out):
            code = vcs.main(["capabilities", "acme/infra"])
        return code, json.loads(out.getvalue())

    ANSWER_TOO_DEEP = {
        "error": "the answer is nested too deep to print; the request reached the broker and may have taken effect"
    }

    def test_an_answer_nested_deeper_than_the_bound_is_one_json_error_that_says_the_request_may_have_taken_effect(self):
        # The bound is a decision: under the limit of each encoder that the skill runs on,
        # and far above the depth of an answer of the broker.
        self.assertEqual(vcs.MAX_PRINT_DEPTH, 500)
        # The answer object is one level; its `entries` hold the rest.
        at_the_bound = self.nested_lists(vcs.MAX_PRINT_DEPTH - 1)
        code, printed = self.main_with_the_broker_answer(return_value={"entries": at_the_bound})
        self.assertEqual(code, 0)
        # assertTrue, not assertEqual: a failure report of 500 levels is a RecursionError of pprint.
        self.assertTrue(printed["entries"] == at_the_bound)

        code, printed = self.main_with_the_broker_answer(
            return_value={"entries": self.nested_lists(vcs.MAX_PRINT_DEPTH)}
        )
        self.assertEqual(code, 1)
        self.assertEqual(printed, self.ANSWER_TOO_DEEP)

    def refusal_with_detail(self, detail):
        return vcs_client.credential_proxy_client.WorkspaceRequestError(
            422, payload={"error": "the forge refused the change", "code": "FORGE_REJECTED", "detail": detail}
        )

    def test_a_refusal_whose_detail_nests_deeper_than_the_bound_keeps_its_error_and_its_code(self):
        at_the_bound = self.nested_lists(vcs.MAX_PRINT_DEPTH - 1)
        code, printed = self.main_with_the_broker_answer(side_effect=self.refusal_with_detail(at_the_bound))
        self.assertEqual(code, 1)
        self.assertEqual((printed["error"], printed["code"]), ("the forge refused the change", "FORGE_REJECTED"))
        self.assertTrue(printed["detail"] == at_the_bound)

        code, printed = self.main_with_the_broker_answer(
            side_effect=self.refusal_with_detail(self.nested_lists(vcs.MAX_PRINT_DEPTH))
        )
        self.assertEqual(code, 1)
        self.assertEqual(
            printed,
            {
                "error": "the forge refused the change",
                "code": "FORGE_REJECTED",
                "detail": "left out: nested too deep to print",
            },
        )

    def test_the_depth_is_counted_over_objects_and_lists_and_a_wide_document_is_not_deep(self):
        self.assertFalse(vcs._nests_deeper_than("text", 0))
        self.assertTrue(vcs._nests_deeper_than([], 0))
        self.assertFalse(vcs._nests_deeper_than([], 1))
        self.assertTrue(vcs._nests_deeper_than({"a": [1]}, 1))
        self.assertFalse(vcs._nests_deeper_than({"a": [1], "b": {"c": 2}}, 2))
        self.assertTrue(vcs._nests_deeper_than({"a": [1], "b": {"c": [2]}}, 2))
        self.assertFalse(vcs._nests_deeper_than([{"n": index} for index in range(5000)], 2))
        # An object at the level over the bound, with no list in the document.
        self.assertTrue(vcs._nests_deeper_than({"a": {}}, 1))
        self.assertFalse(vcs._nests_deeper_than({"a": {}}, 2))

    def main_with_the_broker_body(self, status: int, body: bytes):
        """Run `capabilities` through the real `vcs_call` with `body` as the broker's reply; as above."""

        def reply(request, *args, **kwargs):
            if status == 200:
                return io.BytesIO(body)
            raise urllib.error.HTTPError(request.full_url, status, "refused", {}, io.BytesIO(body))

        out = io.StringIO()
        environment = {"CREDENTIAL_PROXY_URL": "http://127.0.0.1:1", "CREDENTIAL_PROXY_TOKEN_FILE": ""}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(vcs_client, "ROOT", Path(tmp)), mock.patch.dict(
            os.environ, environment
        ), mock.patch.object(vcs_client.credential_proxy_client, "open_broker_request", reply), redirect_stdout(out):
            code = vcs.main(["capabilities", "acme/infra"])
        return code, json.loads(out.getvalue())

    def test_a_broker_body_nested_deeper_than_the_bound_ends_in_one_json_object(self):
        """The broker client holds the body to its bound before a verb uses it; the skill prints the result."""
        bound = vcs_client.credential_proxy_client.MAX_VCS_BODY_DEPTH
        # The object is one level; its value holds the rest.
        deep = b"[" * bound + b"]" * bound
        code, printed = self.main_with_the_broker_body(200, b'{"baseBranch": "main", "verbs": %s}' % deep)
        self.assertEqual(code, 1)
        self.assertEqual(printed, {"error": vcs_client.ANSWER_TOO_DEEP_TEXT})

        code, printed = self.main_with_the_broker_body(422, b'{"error": %s, "code": "FORGE_REJECTED"}' % deep)
        self.assertEqual(code, 1)
        self.assertEqual(printed, {"error": "HTTP 422", "code": "FORGE_REJECTED"})

        code, printed = self.main_with_the_broker_body(
            409, b'{"error": "the base branch moved", "code": "BASE_MOVED", "detail": %s}' % deep
        )
        self.assertEqual(code, 1)
        self.assertEqual(
            printed,
            {"error": "the base branch moved", "code": "BASE_MOVED", "detail": "left out: nested too deep to read"},
        )

        at_the_bound = b"[" * (bound - 1) + b"]" * (bound - 1)
        code, printed = self.main_with_the_broker_body(200, b'{"baseBranch": "main", "verbs": %s}' % at_the_bound)
        self.assertEqual(code, 0)
        self.assertEqual(printed["baseBranch"], "main")

    def test_a_refusal_part_that_is_a_number_is_kept_beside_a_detail_that_is_left_out(self):
        # The number is a `revision`: a `code` that is not a text is no code (`vcs_client.VcsError`).
        error = vcs.VcsError("the forge refused the change", revision=422, detail=self.nested_lists(vcs.MAX_PRINT_DEPTH))
        with mock.patch.object(vcs_client, "call", side_effect=error):
            code, printed = self.main_with_the_broker_answer(return_value={})
        self.assertEqual(code, 1)
        self.assertEqual(
            printed,
            {"error": "the forge refused the change", "revision": 422, "detail": "left out: nested too deep to print"},
        )

    def test_an_encoder_that_gives_up_before_the_bound_gives_the_same_two_answers(self):
        """The clause behind the bound: `json.dumps` raises RecursionError for a document that the bound lets pass."""
        real_dumps = json.dumps

        def dumps(document, **options):
            if "too deep for this encoder" in real_dumps(document):
                raise RecursionError("maximum recursion depth exceeded while encoding a JSON object")
            return real_dumps(document, **options)

        with mock.patch.object(vcs.json, "dumps", dumps):
            code, printed = self.main_with_the_broker_answer(return_value={"entries": ["too deep for this encoder"]})
            self.assertEqual(code, 1)
            self.assertEqual(printed, self.ANSWER_TOO_DEEP)
            code, printed = self.main_with_the_broker_answer(
                side_effect=self.refusal_with_detail(["too deep for this encoder"])
            )
            self.assertEqual(code, 1)
            self.assertEqual(printed["code"], "FORGE_REJECTED")
            self.assertEqual(printed["detail"], "left out: nested too deep to print")

    def test_an_encoder_error_that_is_not_a_recursion_error_gets_out_of_the_print_step(self):
        """The clause behind the bound takes RecursionError only: another error of the encoder
        is not printed as an answer that is nested too deep."""
        with self.assertRaises(TypeError):
            vcs._as_text({"entries": {1, 2}})
        # RecursionError is a RuntimeError; the parent type is not taken either.
        fault = RuntimeError("another fault of the encoder")
        with mock.patch.object(vcs.json, "dumps", side_effect=fault), self.assertRaises(RuntimeError) as caught:
            vcs._as_text({"baseBranch": "main"})
        self.assertIs(caught.exception, fault)

    def test_an_answer_and_a_refusal_that_can_be_printed_are_printed_as_before(self):
        code, printed = self.main_with_the_broker_answer(return_value={"baseBranch": "main", "entries": [[1], {"a": 2}]})
        self.assertEqual(code, 0)
        self.assertEqual(printed["baseBranch"], "main")
        self.assertEqual(printed["entries"], [[1], {"a": 2}])
        error = vcs_client.credential_proxy_client.WorkspaceRequestError(
            422, payload={"error": "the forge refused the change", "code": "FORGE_REJECTED", "detail": {"field": "title"}}
        )
        code, printed = self.main_with_the_broker_answer(side_effect=error)
        self.assertEqual(code, 1)
        self.assertEqual(
            printed, {"error": "the forge refused the change", "code": "FORGE_REJECTED", "detail": {"field": "title"}}
        )

    def test_an_unreachable_broker_is_a_json_error_not_a_traceback(self):
        # Review finding: URLError from a refused connect escaped main().
        error = urllib.error.URLError("connection refused")
        with mock.patch.dict(
            os.environ, {"CREDENTIAL_PROXY_URL": "http://127.0.0.1:8080"}
        ), mock.patch.object(
            vcs_client.credential_proxy_client, "vcs_call", side_effect=error
        ):
            with self.assertRaises(vcs.VcsError) as caught:
                vcs_client.call("clone", {})
        self.assertIn("could not be reached", str(caught.exception))

    def test_a_missing_token_is_a_json_error_not_a_traceback(self):
        error = vcs_client.credential_proxy_client.TokenUnavailable("token file is empty")
        with mock.patch.dict(
            os.environ, {"CREDENTIAL_PROXY_URL": "http://127.0.0.1:8080"}
        ), mock.patch.object(
            vcs_client.credential_proxy_client, "vcs_call", side_effect=error
        ):
            with self.assertRaises(vcs.VcsError) as caught:
                vcs_client.call("clone", {})
        self.assertIn("credential is not readable", str(caught.exception))

    def test_a_non_json_answer_is_a_json_error_not_a_traceback(self):
        with mock.patch.dict(
            os.environ, {"CREDENTIAL_PROXY_URL": "http://127.0.0.1:8080"}
        ), mock.patch.object(
            vcs_client.credential_proxy_client, "vcs_call", side_effect=ValueError("x")
        ):
            with self.assertRaises(vcs.VcsError) as caught:
                vcs_client.call("clone", {})
        self.assertIn("not JSON", str(caught.exception))

class SkillTextTest(unittest.TestCase):
    def test_the_skill_never_advises_a_shell_alias(self):
        # Review finding: every command reaches the sandbox as a fresh
        # non-interactive `bash -c`, which does not expand aliases, so an
        # aliased `git` followed by `git log` ran the credentialed shim. The
        # name is the local git's now, so nothing needs aliasing.
        text = (Path(__file__).resolve().parents[1] / "SKILL.md").read_text()
        self.assertNotIn("alias git", text)

class LocalGitTest(VcsTestCase):
    def test_a_missing_local_git_names_the_fallback(self):
        with mock.patch.object(vcs_client, "LOCAL_GIT", str(self.root / "no-such-git")):
            with self.assertRaises(vcs.VcsError) as caught:
                vcs_client.local_git(self.root, "status")
        self.assertIn("inspect-repository", str(caught.exception))

    def test_hooks_are_pointed_at_an_empty_directory(self):
        # A hook is the one thing among the incoming objects that would not need
        # a config entry to have been supplied, so the path is set rather than
        # left to default.
        self.clone()
        tree = self.tree()
        marker = self.root / "hook-ran"
        hooks = tree / ".git/hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        (hooks / "post-commit").write_text(f"#!/bin/sh\ntouch {marker}\n")
        os.chmod(hooks / "post-commit", 0o755)
        (tree / "x.txt").write_text("x\n")
        # Named, and the exit code checked. `commit` with no paths refuses a
        # working copy holding an untracked file, so the pathless form would
        # never reach `git commit` here and the assertion below would hold
        # whatever `core.hooksPath` said.
        code, answer = self.run_vcs("commit", "x.txt", "-m", "with a hook present")
        self.assertEqual(code, 0, answer)
        self.assertFalse(marker.exists())

    def test_the_copy_inherits_no_user_configuration(self):
        self.clone()
        done = vcs_client.local_git(self.tree(), "config", "--get", "user.email")
        self.assertEqual(done.stdout.strip(), vcs_client.AUTHOR_EMAIL)


# ---------------------------------------------------------------------------
# the abstraction itself
# ---------------------------------------------------------------------------


class AbstractionTest(unittest.TestCase):
    """What this container is not allowed to know.

    These read the source rather than run it. The property is that no verb here
    names a forge or shells out to a network client — and a behavioural test
    cannot see the one code path that does, because that path works.
    """

    source = Path(vcs.__file__).read_text()
    client_source = Path(vcs_client.__file__).read_text()

    def test_no_forge_client_is_invoked(self):
        for binary in ("gh", "glab", "hub", "tea"):
            with self.subTest(binary=binary):
                for source in (self.source, self.client_source):
                    self.assertNotIn(f'"{binary}"', source)
                    self.assertNotIn(f"'{binary}'", source)

    def test_no_forge_host_appears_outside_an_example(self):
        # `github.com` may appear in the help text as something a caller types.
        # It may not appear anywhere a URL is composed, which is what the
        # broker's allowlist decides.
        # Both halves: the client after its module docstring (which names a
        # host as something a caller types), and the front after its imports.
        body = (
            self.client_source.split("# ---- the broker")[1]
            + self.source.split("import argparse", 1)[1]
        )
        for line in body.splitlines():
            if FORGE_HOST_RE.search(line):
                self.assertTrue(
                    line.lstrip().startswith("#") or '"""' in line,
                    f"a forge host reached the code: {line.strip()}",
                )

    def test_the_only_network_client_is_the_broker(self):
        # Both halves. The talking moved into `vcs_client`, so a check that
        # read only the front would now be inspecting the file that no longer
        # reaches anything.
        for module in ("requests", "urllib.request", "http.client", "socket"):
            for source in (self.source, self.client_source):
                with self.subTest(module=module):
                    self.assertNotIn(f"import {module}", source)

    def test_every_verb_the_broker_serves_has_a_command(self):
        """Read off the broker's own route table rather than a list kept here.

        The hand-kept list this replaces had gone stale in exactly the way a
        hand-kept list does: `label-ensure` and `identity` were being served
        and did have commands, and the test that says "every verb" said nothing
        about either. Deriving the names means a verb added to the broker with
        no command fails here on the day it is added.

        `route_table` is built from a broker instance only to name its bound
        methods, so a stand-in that answers every attribute is enough.
        """
        import vcs_broker  # local: the broker is the other side of the proxy

        parser = vcs.build_parser()
        commands = parser._subparsers._group_actions[0].choices  # noqa: SLF001
        # The two spelled otherwise. `branch` is the local verb and takes a
        # branch name, so `branch view` would be a branch called "view".
        spelled_otherwise = {
            "branch-view": ("remote-branch", "view"),
            "branch-delete": ("remote-branch", "delete"),
        }
        # Served to library callers only, through `vcs_client.snapshot`: no
        # `vcs.py` command, and `capabilities` does not advertise them
        # (test_vcs_broker checks that half).
        from providers import LIBRARY_VERBS as library_only
        for verb in vcs_broker.route_table(mock.Mock()):
            if verb in library_only:
                continue
            # `proposal-create` is `proposal create`: the hyphen is the space.
            command, _, action = verb.partition("-")
            command, action = spelled_otherwise.get(verb, (command, action))
            with self.subTest(verb=verb):
                self.assertIn(command, commands)
                if not action:
                    continue
                under = commands[command]._subparsers  # noqa: SLF001
                self.assertIsNotNone(under, f"`{command}` takes no action")
                self.assertIn(action, under._group_actions[0].choices)  # noqa: SLF001

        # And the local verbs, which no broker route covers because they never
        # leave the container.
        for verb in (
            "log",
            "show",
            "diff",
            "annotate",
            "files",
            "grep",
            "status",
            "branch",
            "commit",
            "discard",
        ):
            with self.subTest(verb=verb):
                self.assertIn(verb, commands)

    def test_the_familiar_spelling_is_an_alias_of_the_concept(self):
        parser = vcs.build_parser()
        choices = parser._subparsers._group_actions[0].choices  # noqa: SLF001
        for alias, concept in (
            ("blame", "annotate"),
            ("history", "log"),
            ("manifest", "files"),
            ("search", "grep"),
            ("push", "publish"),
            ("close", "discard"),
            ("pr", "proposal"),
            ("mr", "proposal"),
        ):
            with self.subTest(alias=alias):
                self.assertIn(alias, choices)
                self.assertIs(choices[alias], choices[concept])
        # The nested pair SKILL.md advertises too. Review found it missing:
        # `proposal open` died in argparse with no JSON.
        for family in ("proposal", "issue"):
            actions = choices[family]._subparsers._group_actions[0].choices  # noqa: SLF001
            with self.subTest(alias=f"{family} open"):
                self.assertIn("open", actions)
                self.assertIs(actions["open"], actions["create"])
            with self.subTest(alias=f"{family} edit"):
                self.assertIs(actions["edit"], actions["update"])
        self.assertIs(choices["whoami"], choices["identity"])


if __name__ == "__main__":
    unittest.main()
