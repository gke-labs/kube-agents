"""Unit tests for the submit-suggestion skill's PR submitter.

The subject lives in `agents/platform/skills/submit-suggestion/scripts/`, but
the test lives here: CI discovers tests in exactly two directories
(.github/workflows/python-tests.yml), and that is not one of them. Loading it by
path keeps the coverage without a third discovery step.

Run:
  python3 -m unittest discover -s agents/platform/scripts -p 'test_submit_suggestion.py' -v

Real git against a local repository throughout, with the broker faked at the
one seam the script has: `vcs_client.call`. A recorded runner on this side
would make most of it vacuous — whether a second round extends a branch or
diverges from it is a question only real objects answer — while a real broker
would need a credential CI does not have. So the fake serves bundles out of a
real repository and pushes them back into it, and the proposals it keeps are a
table.
"""

from __future__ import annotations

import base64
import importlib.util
import io
import argparse
import json
import errno
import os
import re
import shutil
import subprocess
import sys
import tempfile
from unittest import mock
import unittest
from contextlib import redirect_stdout
from itertools import count
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import gitops_workspace  # noqa: E402
import vcs_broker  # noqa: E402
import vcs_client  # noqa: E402
from test_vcs_broker import LocalForge, git_runner  # noqa: E402
from workspace_paths import WorkspaceError  # noqa: E402

#: The real `call`, which the setUp replaces with the stub broker; the record tests put it back.
REAL_CALL = vcs_client.call
from providers import validate_branch  # noqa: E402

SUBJECT = (
    HERE.parent / "skills" / "submit-suggestion" / "scripts" / "submit_suggestion.py"
)
REAL_GIT = shutil.which("git") or "/usr/bin/git"


def _load_subject():
    spec = importlib.util.spec_from_file_location("submit_suggestion", SUBJECT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


submit_suggestion = _load_subject()

#: A valid evidence file's content; `run_subject` passes it to every submit that writes a body.
EVIDENCE = {
    "finding": "checkout-gateway runs 2 replicas and no PodDisruptionBudget selects it.",
    "checks": [
        {
            "command": "kubectl get pdb -n seeded-reliability",
            "output": "No resources found in seeded-reliability namespace.",
        }
    ],
    "change": "Adds a PodDisruptionBudget with minAvailable: 1 selecting app=checkout-gateway.",
    "verify": [
        {
            "command": "kubectl get pdb checkout-gateway -n seeded-reliability",
            "expect": "ALLOWED DISRUPTIONS is 1",
        }
    ],
}

GIT_ENV = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@x",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@x",
}


def git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=check,
        env={**os.environ, **GIT_ENV},
    )


#: A workload the attribution tests seed in the origin and then edit.
ATTRIBUTION_DEPLOYMENT = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: web
  namespace: shop
  labels:
    app: web
spec:
  replicas: 2
  selector:
    matchLabels:
      app: web
  template:
    metadata:
      labels:
        app: web
    spec:
      containers:
        - name: web
          image: web:1
"""
#: A new object the attribution tests add beside it.
# The tail of submit's one line naming the files the attribution step does not edit.
LEFT_AS_WRITTEN = (
    "files the step leaves as written (templates, anchors, aliases, tags, flow-style metadata, "
    "no Kubernetes object, or an identity that does not read as one string)"
)
ATTRIBUTION_PDB = """\
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata:
  name: web-pdb
  namespace: shop
spec:
  maxUnavailable: 1
  selector: {"matchLabels": {"app": "web"}}
"""


class FakeBroker:
    """A real repository on one side, a table of proposals on the other.

    Faithful where the script can tell the difference: `clone` bundles from a
    working copy the way the broker does, `publish` unbundles and pushes so the
    next clone sees the branch, and the proposals answer in the neutral shape
    with the forge's own vocabulary nowhere in them.
    """

    def __init__(self, origin: Path, scratch: Path):
        self.origin = origin
        self.scratch = scratch
        # What the remote calls its default. The real broker reads it from the
        # remote's HEAD, and a fleet whose trunk is not `main` is exactly the
        # case the protected-branch list cannot cover.
        self.default_branch = "main"
        # The base the operator configured for this repository, which the
        # broker answers as `baseBranch` and holds every new proposal to. None
        # is an install that configures nothing.
        self.base_branch: str | None = None
        self.proposals: list[dict] = []
        self.calls: list[tuple[str, dict]] = []
        self.numbers = count(101)
        self.serial = count()
        self.create_fails_with: Exception | None = None
        self.update_fails_with: Exception | None = None
        self.identity_fails_with: Exception | None = None
        self.delete_fails_with: Exception | None = None
        # Runs as the delete arrives, to stand in for a sibling acting first.
        self.before_delete = None
        self.view_fails_with: Exception | None = None
        # Who the credential authenticates as, which is what `proposal_create`
        # records as the author. Set it to somebody else and the proposals this
        # fake already holds become a stranger's.
        self.viewer = "kube-agents"
        # The install's write mode, as the broker's `capabilities` reports it.
        self.write_mode = "propose"

    def __call__(self, verb: str, payload: dict) -> dict:
        self.calls.append((verb, dict(payload)))
        return getattr(self, verb.replace("-", "_"))(payload)

    def payloads(self, verb: str) -> list[dict]:
        return [payload for seen, payload in self.calls if seen == verb]

    # -- repository verbs ------------------------------------------------

    def _serving_copy(self) -> Path:
        work = self.scratch / f"serve-{next(self.serial)}"
        git(self.scratch, "clone", "--quiet", str(self.origin), work.name)
        return work

    def _refuse_off_base(self, target: str) -> None:
        """`vcs_broker._refuse_off_base`: a new proposal goes onto the base or nowhere."""
        if self.base_branch is not None and target != self.base_branch:
            raise vcs_client.VcsError(
                f"acme/infra takes proposals onto {self.base_branch} only, the base "
                f"branch this install is configured with, and {target} is not it. "
                f"Use {self.base_branch} as the target.",
                code="TARGET_NOT_BASE",
            )

    def clone(self, payload):
        branch = payload.get("branch")
        work = self._serving_copy()
        if branch is None and self.base_branch is not None:
            # A clone with no branch named comes down on the configured base,
            # and a base the remote does not have is refused by name.
            if not self._tip(self.base_branch):
                raise vcs_client.VcsError(
                    f"acme/infra has no branch {self.base_branch}, the base branch "
                    "this install is configured with.",
                    code="BASE_BRANCH_MISSING",
                )
            branch = self.base_branch
        branch = branch or self.default_branch
        git(work, "checkout", "--quiet", "-B", branch, f"origin/{branch}")
        bundle = work.parent / f"{work.name}.bundle"
        git(work, "bundle", "create", str(bundle), "HEAD", branch)
        blob = bundle.read_bytes()
        return {
            "forge": "local",
            "repo": payload["repository"],
            "branch": branch,
            "revision": git(work, "rev-parse", "HEAD").stdout.strip(),
            "size": len(blob),
            "bundleBase64": base64.b64encode(blob).decode("ascii"),
            "baseBranch": self.base_branch,
        }

    def publish(self, payload):
        branch = payload["branch"]
        if payload.get("advance") and not [
            proposal
            for proposal in self.proposals
            if proposal["state"] == "open" and proposal["source"] == branch
        ]:
            # `vcs_broker._require_open_proposal`, which runs on every
            # `advance` publish: the flag says this copy was taken of a
            # proposal branch in order to add to it, so a branch carrying no
            # open proposal is refused before anything is pushed. Kept here
            # because a fake that pushes anyway can prove a route the shipped
            # broker refuses -- which it did, for a refusal whose advice was a
            # dead end on the real thing.
            raise vcs_client.VcsError(
                f"`advance` says {branch} is a proposal branch this copy was "
                "cloned in order to add to, but no open proposal on this "
                "repository has it as its source.",
                code="CLONED_BRANCH",
            )
        if not payload.get("advance"):
            # A later round adds to a proposal that already exists, so only the
            # first publish is held to the base -- before anything is pushed.
            self._refuse_off_base(payload["target"])
        work = self._serving_copy()
        bundle = work.parent / f"{work.name}.in.bundle"
        bundle.write_bytes(base64.b64decode(payload["bundleBase64"]))
        git(work, "fetch", "--quiet", str(bundle), f"refs/heads/{branch}:refs/heads/{branch}")
        git(work, "push", "--quiet", "origin", f"refs/heads/{branch}:refs/heads/{branch}")
        tip = git(work, "rev-parse", f"refs/heads/{branch}").stdout.strip()
        return {"forge": "local", "repo": payload["repository"], "branch": branch, "revision": tip}

    # -- collaboration verbs ---------------------------------------------

    def capabilities(self, payload):
        return {"forge": "local", "repo": payload["repository"], "baseBranch": self.base_branch,
                "writeMode": self.write_mode}

    def identity(self, payload):
        if self.identity_fails_with:
            raise self.identity_fails_with
        return {"identity": {"login": self.viewer, "canWrite": True}}

    def proposal_list(self, payload):
        found = [
            proposal
            for proposal in self.proposals
            if payload.get("source") in (None, proposal["source"])
            and payload.get("state", "open") in ("all", proposal["state"])
            and payload.get("target") in (None, proposal["target"])
        ]
        return {"proposals": found, "count": len(found), "truncated": False}

    def proposal_create(self, payload):
        if self.create_fails_with:
            raise self.create_fails_with
        self._refuse_off_base(payload["target"])
        number = next(self.numbers)
        proposal = {
            "number": number,
            "title": payload["title"],
            "body": payload.get("body", ""),
            "state": "open",
            "draft": False,
            "author": self.viewer,
            "source": payload["source"],
            # Where the branch is when the proposal is read, which is what
            # `translate.proposal` reports as the forge does: the last
            # revision the branch was at, merged or not.
            "sourceRevision": self._tip(payload["source"]),
            "target": payload["target"],
            "url": f"https://forge.test/acme/infra/pull/{number}",
            "created": "2026-09-15T00:00:00Z",
            "updated": "2026-09-15T00:00:00Z",
        }
        self.proposals.append(proposal)
        return {"proposal": proposal}

    def proposal_update(self, payload):
        if self.update_fails_with:
            raise self.update_fails_with
        if payload.get("target") is not None:
            self._refuse_off_base(payload["target"])
        for proposal in self.proposals:
            if proposal["number"] == payload["number"]:
                for field in ("title", "body"):
                    if payload.get(field) is not None:
                        proposal[field] = payload[field]
                return {"proposal": proposal}
        raise AssertionError(f"no proposal {payload['number']}")

    def branch_view(self, payload):
        if self.view_fails_with:
            raise self.view_fails_with
        tip = self._tip(payload["branch"])
        return {"branch": {"name": payload["branch"], "exists": bool(tip), "revision": tip or None}}

    def branch_delete(self, payload):
        """`vcs_broker.branch_delete`'s refusals, in its order.

        Kept whole because the caller's advice depends on which one it gets,
        and a fake that deletes anything would prove a route the broker refuses.
        """
        if self.before_delete:
            self.before_delete()
        if self.delete_fails_with:
            raise self.delete_fails_with
        branch, expected = payload["branch"], payload["revision"]
        if not branch.startswith("platform-agent/"):
            raise vcs_client.VcsError(f"{branch} is not ours.", code="BRANCH_NOT_OURS")
        history = [proposal for proposal in self.proposals if proposal["source"] == branch]
        if [proposal for proposal in history if proposal["state"] == "open"]:
            raise vcs_client.VcsError(f"{branch} has an open proposal.", code="OPEN_PROPOSAL")
        tip = self._tip(branch)
        if not tip:
            return {"branch": {"name": branch, "deleted": False, "revision": None}}
        if tip != expected:
            raise vcs_client.VcsError(f"{branch} is at {tip}.", code="BRANCH_MOVED")
        if tip not in {proposal.get("sourceRevision") for proposal in history}:
            raise vcs_client.VcsError(f"{branch} moved on after its proposal.", code="NOT_SPENT")
        git(self.origin, "update-ref", "-d", f"refs/heads/{branch}", tip)
        return {"branch": {"name": branch, "deleted": True, "revision": tip}}

    def _tip(self, branch: str) -> str:
        shown = git(self.origin, "rev-parse", f"refs/heads/{branch}", check=False)
        return shown.stdout.strip() if shown.returncode == 0 else ""


@unittest.skipIf(shutil.which("git") is None, "git is not on PATH")
class SubmitSuggestionTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)

        self.origin = base / "origin"
        self.origin.mkdir()
        git(self.origin, "init", "--quiet", "--initial-branch=main")
        (self.origin / "app.yaml").write_text("replicas: 1\n")
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "--quiet", "-m", "seed")

        self.served = base / "served"
        self.served.mkdir()
        self.broker = FakeBroker(self.origin, self.served)

        root = base / "vcs"
        for attribute, value in (
            ("ROOT", root),
            ("SESSIONS", root / ".sessions"),
            ("LOCAL_GIT", REAL_GIT),
            ("call", self.broker),
        ):
            patch = mock.patch.object(vcs_client, attribute, value)
            patch.start()
            self.addCleanup(patch.stop)

        self.scratch = base / "scratch"
        self.scratch.mkdir()
        patch = mock.patch.object(submit_suggestion, "SCRATCH_DIR", str(self.scratch))
        patch.start()
        self.addCleanup(patch.stop)

        self.logged: list[str] = []
        patch = mock.patch.object(submit_suggestion, "log", self.logged.append)
        patch.start()
        self.addCleanup(patch.stop)

        for name, value in (
            ("resolve_repo", lambda workspace=None: "acme/infra"),
            ("get_managed_repos", lambda: []),
        ):
            patch = mock.patch.object(gitops_workspace, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    # -- helpers ----------------------------------------------------------

    def run_subject(self, *argv, evidence: bool = True) -> tuple[int, str]:
        """Dispatch argv. A call that writes a body gets a valid `--evidence-file`
        unless it names one or `evidence=False`: the evidence gate has tests of
        its own below, and every other test is about something else."""
        argv = list(argv)
        writes_body = any(flag in argv for flag in ("--body", "--body-file"))
        if evidence and writes_body and "--evidence-file" not in argv:
            argv += ["--evidence-file", self.evidence_file()]
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = submit_suggestion.dispatch(argv)
        return code, buffer.getvalue().strip()

    def evidence_file(self, evidence=None, name: str = "evidence.json") -> str:
        path = self.scratch / name
        path.write_text(evidence if isinstance(evidence, str) else json.dumps(evidence or EVIDENCE))
        return str(path)

    @staticmethod
    def description(body: str) -> str:
        """The caller's own text, without the evidence section appended to it."""
        return body.split("\n\n" + submit_suggestion.EVIDENCE_HEADING, 1)[0]

    def prepare(self, branch="platform-agent/scale-web", **extra) -> dict:
        argv = ["prepare", "--branch", branch]
        for flag, value in extra.items():
            argv += [f"--{flag.replace('_', '-')}"] + ([] if value is True else [str(value)])
        _, out = self.run_subject(*argv)
        return json.loads(out)

    def edit(self, prepared: dict, text: str = "replicas: 3\n") -> None:
        (Path(prepared["workspace"]) / "app.yaml").write_text(text)

    def body_file(self, text: str = "why this change\n") -> str:
        path = self.scratch / "body.md"
        path.write_text(text)
        return str(path)

    def remote_branches(self) -> list[str]:
        listing = git(self.origin, "branch", "--format=%(refname:short)")
        return listing.stdout.split()

    def existing_proposal(self, branch: str, target: str = "main", **fields) -> dict:
        # Opened on the forge, not through the broker, so no configured base
        # stands in its way: a person can open a pull request onto anything.
        configured, self.broker.base_branch = self.broker.base_branch, None
        try:
            return self.broker.proposal_create(
                {"title": "under review", "body": "somebody else wrote this", "source": branch, "target": target, **fields}
            )["proposal"]
        finally:
            self.broker.base_branch = configured

    def configure_base(self, base: str = "release") -> None:
        """Give the repository a `base` ahead of `main` and pin proposals to it."""
        git(self.origin, "checkout", "--quiet", "-b", base)
        (self.origin / "release.txt").write_text("only on the base\n")
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "--quiet", "-m", "base moves ahead")
        git(self.origin, "checkout", "--quiet", "main")
        self.broker.base_branch = base

    # -- prepare ----------------------------------------------------------

    def _gitea_only(self):
        for name, value in (
            ("get_managed_repos", lambda: [GITEA_REPO]),
            ("resolve_repo", lambda workspace=None: GITEA_REPO),
            ("validate_repo_org", lambda repo: repo),
        ):
            patch = mock.patch.object(gitops_workspace, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_a_gitea_only_install_sends_the_broker_the_host_qualified_name(self):
        self._gitea_only()
        branch = "platform-agent/incident-abc"
        prepared = self.prepare(branch, repo=GITEA_REPO)
        self.assertEqual(prepared["repo"], GITEA_REPO)
        self.edit(prepared)
        code, _ = self.run_subject(
            "submit", "--branch", branch, "--repo", GITEA_REPO,
            "--title", "t", "--body", "b",
        )
        self.assertEqual(code, 0)
        self.assertIn(branch, self.remote_branches())
        named = {payload["repository"] for _, payload in self.broker.calls if "repository" in payload}
        self.assertEqual(named, {GITEA_REPO})

    def test_a_gitea_only_install_needs_no_repo_flag(self):
        self._gitea_only()
        prepared = self.prepare("platform-agent/incident-def")
        self.assertEqual(prepared["repo"], GITEA_REPO)

    def test_prepare_cuts_a_new_branch_from_the_base(self):
        prepared = self.prepare()
        self.assertEqual(prepared["repo"], "acme/infra")
        self.assertEqual(prepared["branch"], "platform-agent/scale-web")
        self.assertEqual(prepared["base"], "main")
        self.assertEqual(prepared["started_from"], "main")
        self.assertEqual(prepared["proposal"], "")
        copy = Path(prepared["workspace"])
        self.assertTrue((copy / "app.yaml").is_file())
        self.assertEqual(
            git(copy, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
            "platform-agent/scale-web",
        )

    def test_the_setting_a_too_large_refusal_names_leads_to_a_prepared_copy(self):
        """The remedy in `BUNDLE_TOO_LARGE` is one the submit path accepts (#7646).

        The real broker answers `clone` here, because the refusal's text is the
        broker's and the fake has none; the fake keeps every other verb. The
        test does only what the refusal says: it reads the setting's name and
        the size out of the text, starts a broker with that setting above that
        size, and runs the same `prepare` again. The default is lowered in
        place of a history over 64 MiB, as in `test_vcs_broker.py`.
        """
        repo = "local.test/acme/infra"
        for name, value in (
            ("get_managed_repos", lambda: [repo]),
            ("resolve_repo", lambda workspace=None: repo),
            ("validate_repo_org", lambda named: named),
        ):
            patch = mock.patch.object(gitops_workspace, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        forges = Path(self.tmp.name) / "forges"
        (forges / "acme").mkdir(parents=True)
        (forges / "acme" / "infra").symlink_to(self.origin)

        def prepare_through(environ: dict[str, str]) -> dict:
            """`prepare`, with a broker that started under `environ` behind `clone`."""
            with mock.patch.object(vcs_broker, "DEFAULT_MAX_BUNDLE_BYTES", 1), \
                    mock.patch.dict(os.environ, environ):
                if not environ:
                    os.environ.pop(vcs_broker.MAX_BUNDLE_BYTES_ENV, None)
                real = vcs_broker.VcsBroker(
                    Path(self.tmp.name) / f"broker-{len(environ)}", git_runner=git_runner
                )
            real.registry.hosts["local.test"] = LocalForge(forges)

            def call(verb, payload, *rest, **more):
                if verb != "clone":
                    return self.broker(verb, payload)
                try:
                    return real.clone(payload)
                except WorkspaceError as refused:
                    # What `vcs_client._call` keeps of a refusal: its text and its code.
                    raise vcs_client.VcsError(
                        str(refused), code=refused.fields.get("code")
                    ) from refused

            with mock.patch.object(vcs_client, "call", call):
                return self.prepare(repo=repo)

        with self.assertRaises(vcs_client.VcsError) as refused:
            prepare_through({})
        self.assertEqual(refused.exception.code, "BUNDLE_TOO_LARGE")
        text = str(refused.exception)
        setting = re.search(r"\bset (\w+) in spec\.deployment\.env\b", text).group(1)
        size = int(re.search(r"\bis (\d+) bytes\b", text).group(1))

        prepared = prepare_through({setting: str(2 * size)})
        copy = Path(prepared["workspace"])
        self.assertTrue((copy / "app.yaml").is_file())
        self.assertEqual(prepared["started_from"], "main")
        self.assertEqual(
            git(copy, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
            "platform-agent/scale-web",
        )

    def test_prepare_leaves_nothing_behind_when_it_refuses_the_name(self):
        """The refusal says to use another name, so this one must be free to retry.

        The copy has to come down before the spent-branch question can be
        answered -- it is a question about the copy. Keeping it after the
        refusal left a tree and a session record under the very name the caller
        was just told to stop using, and the next `prepare` of it refused for
        having found a copy instead.
        """
        branch = "platform-agent/scale-web"
        git(self.origin, "checkout", "--quiet", "-b", branch)
        (self.origin / "app.yaml").write_text("replicas: 9\n")
        git(self.origin, "commit", "--quiet", "-am", "round one")
        git(self.origin, "checkout", "--quiet", "main")
        (self.origin / "app.yaml").write_text("replicas: 7\n")
        git(self.origin, "commit", "--quiet", "-am", "round one, squashed")
        self.existing_proposal(branch)["state"] = "merged"
        # Somebody pushed to the branch after its proposal was merged, so its
        # tip is no longer the one a spent proposal carried and the broker will
        # not delete it: that commit is nobody's record but the branch's.
        git(self.origin, "checkout", "--quiet", branch)
        (self.origin / "app.yaml").write_text("replicas: 8\n")
        git(self.origin, "commit", "--quiet", "-am", "after the merge")
        git(self.origin, "checkout", "--quiet", "main")

        with self.assertRaises(ValueError) as caught:
            self.prepare(branch)
        self.assertIn("NOT_SPENT", str(caught.exception))
        self.assertIn("has not used", str(caught.exception))
        self.assertEqual(list(vcs_client.ROOT.glob("*/.git")), [])
        with self.assertRaises(vcs_client.VcsError):
            vcs_client.resolve_session("acme/infra", key=branch)
        # And the name works on the next attempt once the branch is gone, with
        # no copy or session left over to refuse it for.
        git(self.origin, "branch", "--quiet", "-D", branch)
        self.assertEqual(self.prepare(branch)["branch"], branch)

    def test_prepare_takes_a_copy_of_a_branch_that_already_has_a_proposal(self):
        # Step 5 of the SKILL: another round on a proposal under review. The
        # branch's own revisions have to come down with it -- cutting it afresh
        # from the base is what replaced every reviewed revision.
        branch = "platform-agent/scale-web"
        self.edit(self.prepare(branch))
        self.run_subject("submit", "--branch", branch, "--title", "first round", "--body", "b")
        reviewed = git(self.origin, "rev-parse", f"refs/heads/{branch}").stdout.strip()

        again = self.prepare(branch, force=True)
        self.assertEqual(again["started_from"], branch)
        self.assertEqual(again["base"], "main")
        self.assertTrue(again["proposal"].endswith("/101"))
        self.assertEqual(
            git(Path(again["workspace"]), "rev-parse", "HEAD").stdout.strip(), reviewed
        )

    def test_prepare_refuses_a_branch_whose_open_proposal_is_somebody_elses(self):
        """The refusal the broker makes at `publish`, made before the work.

        `prepare` reads an open proposal on the branch as "this run is adding
        to it" and never asked whose it was; `publish --advance` is then
        refused `CLONED_BRANCH` by the broker because the author is not this
        credential. Between them the whole turn is written into a copy of
        somebody else's branch and thrown away at the end of it. Reachable
        because branch names here are derived, so a human can have opened a
        pull request from one.
        """
        branch = "platform-agent/scale-web"
        self.edit(self.prepare(branch))
        self.run_subject("submit", "--branch", branch, "--title", "first round", "--body", "b")
        # The same branch, the same open proposal -- and now the credential is
        # somebody else, which is the collision seen from this side.
        self.broker.viewer = "a-colleague"

        cloned = len(self.broker.payloads("clone"))
        with self.assertRaises(ValueError) as caught:
            self.run_subject("prepare", "--branch", branch, "--force")
        self.assertIn("a-colleague", str(caught.exception))
        self.assertIn("kube-agents", str(caught.exception))
        self.assertIn("branch name of your own", str(caught.exception))
        # And it stopped before the copy: nothing was cloned for this call.
        self.assertEqual(len(self.broker.payloads("clone")), cloned)

    def test_prepare_still_adds_to_the_install_s_own_proposal_under_another_spelling(self):
        """`kube-agents[bot]` and `kube-agents` are one account.

        The provider strips an automation's marking off every author it emits
        and the credential store keeps it, so the raw comparison makes an
        install a stranger to its own proposals and refuses every second round
        on an App-authenticated install -- which is all of them.
        """
        branch = "platform-agent/scale-web"
        self.edit(self.prepare(branch))
        self.run_subject("submit", "--branch", branch, "--title", "first round", "--body", "b")
        self.broker.viewer = "kube-agents[bot]"

        again = self.prepare(branch, force=True)
        self.assertEqual(again["started_from"], branch)

    def test_the_marking_rule_is_the_broker_s_and_not_a_narrower_copy(self):
        """Any bracketed suffix, because that is what `vcs_broker._login_key` folds.

        This side cannot import the broker, so the rule is restated -- and a
        restatement that is narrower is worse than none: the broker would
        accept the `advance` while this side refuses the round outright, and
        which of the two answers the agent gets would depend on how the forge
        happens to spell its automations.
        """
        self.assertEqual(
            submit_suggestion._login_key("kube-agents[bot]"),
            submit_suggestion._login_key("Kube-Agents"),
        )
        for marking in ("[bot]", "[app]", "[BOT]", "[service account]"):
            with self.subTest(marking=marking):
                self.assertEqual(
                    submit_suggestion._login_key(f"kube-agents{marking}"),
                    "kube-agents",
                )
        # Not a suffix, so not a marking: two accounts stay two.
        self.assertNotEqual(
            submit_suggestion._login_key("kube-agents[bot]-staging"),
            submit_suggestion._login_key("kube-agents"),
        )

    def test_prepare_deletes_a_squash_merged_branch_that_is_still_there(self):
        """The reuse the docstring promises, on the forge default that breaks it.

        Squash-merge leaves the source branch on the remote at a revision the
        base does not contain, so a branch cut fresh from the base does not
        build on it and `publish` would be refused as `BRANCH_DIVERGED` --
        after the agent has written the whole change. The branch is spent, so
        `prepare` deletes it before the work, at the revision it read.
        """
        branch = "platform-agent/scale-web"
        # The first round: a branch with a commit on it, and a proposal that is
        # then squash-merged -- the content lands on main as a new revision and
        # the branch is left where it was.
        git(self.origin, "checkout", "--quiet", "-b", branch)
        (self.origin / "app.yaml").write_text("replicas: 2\n")
        git(self.origin, "commit", "--quiet", "-am", "round one")
        git(self.origin, "checkout", "--quiet", "main")
        (self.origin / "app.yaml").write_text("replicas: 2\n")
        git(self.origin, "commit", "--quiet", "-am", "round one, squashed")
        merged = self.existing_proposal(branch)
        merged["state"] = "merged"

        prepared = self.prepare(branch)

        self.assertEqual(prepared["branch"], branch)
        self.assertEqual(self.broker._tip(branch), "")
        # Deleted at the revision the spent proposal carried, so a push that
        # landed between the read and the delete would have been refused.
        self.assertEqual(
            self.broker.payloads("branch-delete"),
            [{"branch": branch, "revision": merged["sourceRevision"], "repository": "acme/infra"}],
        )
        said = "\n".join(self.logged)
        self.assertIn(merged["url"], said)
        self.assertIn(f"Deleted the spent branch at {merged['sourceRevision'][:12]}", said)

    def test_a_delete_the_forge_did_not_answer_says_retry_not_rename(self):
        # An outage is not a verdict on the name; renaming over it would give
        # up a name the next attempt clears.
        branch = "platform-agent/scale-web"
        git(self.origin, "checkout", "--quiet", "-b", branch)
        (self.origin / "app.yaml").write_text("replicas: 2\n")
        git(self.origin, "commit", "--quiet", "-am", "round one")
        git(self.origin, "checkout", "--quiet", "main")
        self.existing_proposal(branch)["state"] = "closed"
        self.broker.delete_fails_with = vcs_client.VcsError(
            "the forge did not answer", code="FORGE_CALL_FAILED"
        )
        with self.assertRaises(ValueError) as caught:
            self.prepare(branch)
        self.assertIn("run prepare again", str(caught.exception))
        self.assertNotIn("has not used", str(caught.exception))
        self.assertNotEqual(self.broker._tip(branch), "")

    def test_a_delete_that_did_not_finish_says_retry_not_rename(self):
        # FORGE_CALL_FAILED can follow a push the remote took, so the helper
        # must not claim nothing was deleted; the others say nothing about the
        # name either, and a codeless error is a broker that was not reached.
        for code in ("FORGE_CALL_FAILED", "GIT_FAILED", "BRANCH_MOVED", ""):
            with self.subTest(code=code):
                branch = f"platform-agent/scale-web-{code.lower() or 'unreached'}"
                git(self.origin, "checkout", "--quiet", "-b", branch)
                (self.origin / "app.yaml").write_text(f"replicas: {len(code) + 2}\n")
                git(self.origin, "commit", "--quiet", "-am", "round one")
                git(self.origin, "checkout", "--quiet", "main")
                self.existing_proposal(branch)["state"] = "closed"
                self.broker.delete_fails_with = vcs_client.VcsError(
                    "did not finish", code=code or None
                )
                with self.assertRaises(ValueError) as caught:
                    self.prepare(branch)
                said = str(caught.exception)
                self.assertIn("run prepare again", said)
                self.assertNotIn("has not used", said)
                self.assertNotIn("Nothing was deleted", said)

    def test_a_throttled_delete_says_wait_and_retry_not_rename(self):
        # The delete lists proposals on the forge, and a listing can be
        # throttled or 5xx'd; the transport keeps its own code for that, which
        # says nothing about the name.
        for code in ("FORGE_RATE_LIMITED", "FORGE_UNAVAILABLE"):
            with self.subTest(code=code):
                branch = f"platform-agent/scale-web-{code.lower()}"
                git(self.origin, "checkout", "--quiet", "-b", branch)
                (self.origin / "app.yaml").write_text(f"replicas: {len(code)}\n")
                git(self.origin, "commit", "--quiet", "-am", "round one")
                git(self.origin, "checkout", "--quiet", "main")
                self.existing_proposal(branch)["state"] = "closed"
                self.broker.delete_fails_with = vcs_client.VcsError(
                    "try later", code=code
                )
                with self.assertRaises(ValueError) as caught:
                    self.prepare(branch)
                said = str(caught.exception)
                self.assertIn("wait a few minutes, then run prepare again", said)
                self.assertIn(code, said)
                self.assertNotIn("has not used", said)

    def test_a_credential_fault_on_the_delete_keeps_its_code_not_rename(self):
        # The delete lists proposals before it pushes, and the forge can turn
        # the credential away there. A new name meets the same refusal, so it
        # is not advice; the code reaches the skill's own rule for it.
        for code in ("FORGE_UNAUTHENTICATED", "FORGE_FORBIDDEN", "FORGE_REJECTED"):
            with self.subTest(code=code):
                branch = f"platform-agent/scale-web-{code.lower()}"
                git(self.origin, "checkout", "--quiet", "-b", branch)
                (self.origin / "app.yaml").write_text(f"replicas: {len(code) + 1}\n")
                git(self.origin, "commit", "--quiet", "-am", "round one")
                git(self.origin, "checkout", "--quiet", "main")
                self.existing_proposal(branch)["state"] = "closed"
                self.broker.delete_fails_with = vcs_client.VcsError("turned away", code=code)
                with self.assertRaises(vcs_client.VcsError) as caught:
                    self.prepare(branch)
                self.assertEqual(caught.exception.code, code)

    def test_a_proposal_opened_before_the_delete_says_run_prepare_again(self):
        # `prepare` read no open proposal, then one was opened on the name
        # before the broker's own check. A second `prepare` joins it.
        branch = "platform-agent/scale-web"
        git(self.origin, "checkout", "--quiet", "-b", branch)
        (self.origin / "app.yaml").write_text("replicas: 2\n")
        git(self.origin, "commit", "--quiet", "-am", "round one")
        git(self.origin, "checkout", "--quiet", "main")
        self.existing_proposal(branch)["state"] = "closed"
        self.broker.delete_fails_with = vcs_client.VcsError(
            "an open proposal", code="OPEN_PROPOSAL"
        )
        with self.assertRaises(ValueError) as caught:
            self.prepare(branch)
        said = str(caught.exception)
        self.assertIn("run prepare again", said)
        self.assertNotIn("has not used", said)

    def test_a_branch_gone_before_the_delete_is_not_logged_as_deleted(self):
        # A sibling `prepare` on the same name deleted it between this run's
        # view and its delete; the broker answers `deleted: false`.
        branch = "platform-agent/scale-web"
        git(self.origin, "checkout", "--quiet", "-b", branch)
        (self.origin / "app.yaml").write_text("replicas: 2\n")
        git(self.origin, "commit", "--quiet", "-am", "round one")
        git(self.origin, "checkout", "--quiet", "main")
        self.existing_proposal(branch)["state"] = "closed"
        self.broker.before_delete = lambda: git(
            self.origin, "update-ref", "-d", f"refs/heads/{branch}"
        )

        prepared = self.prepare(branch)

        self.assertEqual(prepared["branch"], branch)
        said = "\n".join(self.logged)
        self.assertNotIn("Deleted the spent branch", said)
        self.assertIn("went from the repository while this run was deleting it", said)

    def test_a_failed_read_of_the_branch_says_retry_not_rename(self):
        # The same moves as the delete's own failures: a read that did not
        # finish, or a forge throttling it, is no verdict on the name.
        moves = {
            "FORGE_CALL_FAILED": "run prepare again",
            "GIT_FAILED": "run prepare again",
            "": "run prepare again",
            "FORGE_RATE_LIMITED": "wait a few minutes, then run prepare again",
            "FORGE_UNAVAILABLE": "wait a few minutes, then run prepare again",
        }
        for code, move in moves.items():
            with self.subTest(code=code):
                branch = f"platform-agent/scale-web-read-{code.lower() or 'unreached'}"
                git(self.origin, "checkout", "--quiet", "-b", branch)
                (self.origin / "app.yaml").write_text(f"replicas: {len(code) + 3}\n")
                git(self.origin, "commit", "--quiet", "-am", "round one")
                git(self.origin, "checkout", "--quiet", "main")
                self.existing_proposal(branch)["state"] = "closed"
                self.broker.view_fails_with = vcs_client.VcsError(
                    "could not read", code=code or None
                )
                with self.assertRaises(ValueError) as caught:
                    self.prepare(branch)
                said = str(caught.exception)
                self.assertIn(move, said)
                self.assertIn("was the source of", said)
                self.assertNotIn("has not used", said)
                self.assertEqual(self.broker.payloads("branch-delete"), [])

    def test_a_read_refused_with_a_code_that_is_not_a_text_is_a_read_that_did_not_finish(self):
        """The helper looks the refusal's code up in a set, and a list cannot enter one: the
        lookup raised TypeError. `vcs_client.VcsError` keeps a code only when it is a text, so
        such a refusal reads as one with no code."""
        for number, code in enumerate((["FORGE_CALL_FAILED"], {"name": "GIT_FAILED"})):
            with self.subTest(code=code):
                branch = f"platform-agent/scale-web-read-odd-{number}"
                git(self.origin, "checkout", "--quiet", "-b", branch)
                (self.origin / "app.yaml").write_text(f"replicas: {number + 9}\n")
                git(self.origin, "commit", "--quiet", "-am", "round one")
                git(self.origin, "checkout", "--quiet", "main")
                self.existing_proposal(branch)["state"] = "closed"
                self.broker.view_fails_with = vcs_client.VcsError("could not read", code=code)
                with self.assertRaises(ValueError) as caught:
                    self.prepare(branch)
                self.assertIn("run prepare again", str(caught.exception))
                self.assertEqual(self.broker.payloads("branch-delete"), [])

    def test_a_broker_without_the_branch_verbs_refuses_the_name_by_code(self):
        branch = "platform-agent/scale-web"
        git(self.origin, "checkout", "--quiet", "-b", branch)
        (self.origin / "app.yaml").write_text("replicas: 2\n")
        git(self.origin, "commit", "--quiet", "-am", "round one")
        git(self.origin, "checkout", "--quiet", "main")
        self.existing_proposal(branch)["state"] = "closed"
        self.broker.view_fails_with = vcs_client.VcsError(
            "no such route", code=vcs_client.BROKER_ROUTE_UNSUPPORTED
        )
        with self.assertRaises(ValueError) as caught:
            self.prepare(branch)
        self.assertIn("BROKER_ROUTE_UNSUPPORTED", str(caught.exception))
        self.assertIn("has not used", str(caught.exception))
        self.assertEqual(self.broker.payloads("branch-delete"), [])

    def test_a_repository_that_deletes_merged_branches_can_reuse_the_name(self):
        """The delete above is needed only while the remote still holds the branch.

        GitHub's "automatically delete head branches" is on in plenty of
        repositories, and there it deletes the branch as it squash-merges. The
        name is then free, `publish` creates it and succeeds, and `prepare`
        finds that out by asking rather than by trying to delete it.
        """
        branch = "platform-agent/scale-web"
        git(self.origin, "checkout", "--quiet", "-b", branch)
        (self.origin / "app.yaml").write_text("replicas: 2\n")
        git(self.origin, "commit", "--quiet", "-am", "round one")
        git(self.origin, "checkout", "--quiet", "main")
        (self.origin / "app.yaml").write_text("replicas: 2\n")
        git(self.origin, "commit", "--quiet", "-am", "round one, squashed")
        merged = self.existing_proposal(branch)
        merged["state"] = "merged"
        # What deleting the head branch looks like from here: the remote no
        # longer has it, and the revision it was at is still unreachable from
        # the base, so `stale_tip` answers exactly as it does above.
        git(self.origin, "branch", "--quiet", "-D", branch)

        prepared = self.prepare(branch)

        self.assertEqual(prepared["branch"], branch)
        standing = git(Path(prepared["workspace"]), "rev-parse", "--abbrev-ref", "HEAD")
        self.assertEqual(standing.stdout.strip(), branch)
        self.assertEqual(self.broker.payloads("branch-delete"), [])
        said = "\n".join(self.logged)
        self.assertIn(merged["url"], said)
        self.assertIn("no longer holds the branch", said)

    def test_the_retired_reuse_switch_is_accepted_and_says_so(self):
        """A card that learned `--allow-reused-branch` before the rollout still prepares.

        A switch, so it must not swallow the argument after it the way a
        retired flag that takes a value would.
        """
        _, out = self.run_subject("prepare", "--allow-reused-branch", "--branch", "platform-agent/scale-web")
        prepared = json.loads(out)
        self.assertEqual(prepared["branch"], "platform-agent/scale-web")
        self.assertIn("--allow-reused-branch is no longer read", "\n".join(self.logged))

    def test_prepare_names_the_real_tip_of_a_long_spent_branch(self):
        """The tip is the proposal's `sourceRevision`, not the last commit of a page.

        `proposal-commits` is oldest first and bounded, so for a proposal past
        the page its last entry was an old revision -- one the base may well
        contain while the real tip is not. Six commits, then a squash-merge:
        the branch has to be found in the way at all, and deleted at the sixth.
        """
        branch = "platform-agent/scale-web"
        git(self.origin, "checkout", "--quiet", "-b", branch)
        for n in range(6):
            (self.origin / "app.yaml").write_text(f"replicas: {n + 2}\n")
            git(self.origin, "commit", "--quiet", "-am", f"round one, step {n}")
        tip = git(self.origin, "rev-parse", "HEAD").stdout.strip()
        git(self.origin, "checkout", "--quiet", "main")
        (self.origin / "app.yaml").write_text("replicas: 7\n")
        git(self.origin, "commit", "--quiet", "-am", "round one, squashed")
        merged = self.existing_proposal(branch)
        merged["state"] = "merged"

        self.prepare(branch)
        self.assertEqual(
            self.broker.payloads("branch-delete"), [{"branch": branch, "revision": tip, "repository": "acme/infra"}]
        )
        # Answered off the proposal itself. Asserting the whole sequence and
        # not the absence of one verb: `submit_suggestion` issues no
        # `proposal-commits` on any path, so a check for that alone passes
        # however many calls `prepare` makes.
        self.assertEqual(
            [verb for verb, _ in self.broker.calls],
            ["capabilities", "proposal-list", "proposal-list", "clone", "branch-view", "branch-delete"],
        )

    def test_prepare_reuses_a_name_whose_branch_was_merged_whole(self):
        """The case that works, and it must keep working.

        A proposal merged with a merge commit leaves its tip reachable from the
        base, so a fresh cut descends from what the remote holds and `publish`
        fast-forwards it. Refusing here on the mere existence of a spent
        proposal would stop the reuse the naming convention is built on.

        The accepting direction of the `merge-base` check, and the test has to
        show the check ran: an earlier shape of this test passed because the
        fake answered an empty commit list and `stale_tip` returned before
        comparing anything.
        """
        branch = "platform-agent/scale-web"
        git(self.origin, "checkout", "--quiet", "-b", branch)
        (self.origin / "app.yaml").write_text("replicas: 2\n")
        git(self.origin, "commit", "--quiet", "-am", "round one")
        tip = git(self.origin, "rev-parse", "HEAD").stdout.strip()
        git(self.origin, "checkout", "--quiet", "main")
        git(self.origin, "merge", "--quiet", "--no-ff", "-m", "merge round one", branch)
        merged = self.existing_proposal(branch)
        merged["state"] = "merged"

        with mock.patch.object(
            submit_suggestion.vcs_client, "local", wraps=vcs_client.local
        ) as local:
            prepared = self.prepare(branch)
        self.assertEqual(prepared["branch"], branch)
        self.assertEqual(prepared["base"], "main")
        compared = [
            call.args[1] for call in local.call_args_list
            if call.args[1][:2] == ["merge-base", "--is-ancestor"]
        ]
        self.assertEqual(compared, [["merge-base", "--is-ancestor", tip, "HEAD"]])

    def test_prepare_is_unbothered_by_a_name_nobody_has_used(self):
        """The ordinary card, and the one the extra lookup must not cost anything.

        One `capabilities` for the write mode, one `proposal-list` for the open
        proposal, one for the name's history, and nothing else across the seam. The open-proposal lookup is the first
        of the two -- it decides which arm `prepare` takes -- and the
        spent-name lookup is the second, which is the whole of what the check
        added here.
        """
        self.prepare()
        self.assertEqual(
            [verb for verb, _ in self.broker.calls],
            ["capabilities", "proposal-list", "proposal-list", "clone"],
        )

    def test_prepare_reads_the_base_off_the_open_proposal_not_the_default_branch(self):
        git(self.origin, "checkout", "--quiet", "-b", "release")
        git(self.origin, "checkout", "--quiet", "main")
        branch = "platform-agent/scale-web"
        self.existing_proposal(branch, target="release")
        git(self.origin, "branch", branch, "main")
        self.assertEqual(self.prepare(branch)["base"], "release")

    def test_check_branch_refuses_an_empty_name_before_the_protected_list(self):
        # `--branch ""` and `--branch "  "` reach here as a falsy name. Without
        # this arm `_short_branch("")` is "", which is in no protected set, and
        # the empty name goes on to be a directory key and a `switch --create`.
        for branch in ("", "   ", None):
            with self.subTest(branch=branch):
                with self.assertRaises(ValueError) as caught:
                    submit_suggestion.check_branch(branch)
                self.assertIn("must not be empty", str(caught.exception))

    def test_check_branch_refuses_the_standing_protected_names(self):
        # The list that needs no environment to be set, and the `refs/heads/`
        # and `heads/` spellings of it -- a caller that passes a full ref would
        # otherwise walk straight past a set holding only the short names.
        for name in submit_suggestion.PROTECTED_BRANCHES:
            for branch in (name, f"refs/heads/{name}", f"heads/{name}"):
                with self.subTest(branch=branch):
                    with self.assertRaises(ValueError) as caught:
                        submit_suggestion.check_branch(branch)
                    self.assertIn("CRITICAL SECURITY REFUSAL", str(caught.exception))

    def test_check_branch_accepts_a_suggestion_branch_and_hands_back_a_trimmed_name(self):
        # The accepting direction, and the return value: every caller uses what
        # comes back rather than what it passed in, so the trim is load-bearing.
        self.assertEqual(
            submit_suggestion.check_branch("  platform-agent/scale-web  "),
            "platform-agent/scale-web",
        )

    def test_check_branch_refuses_a_run_branch(self):
        # `run/**` is the harness's own namespace. A suggestion pushed there is
        # not reviewed by anyone; it is picked up as if a run had produced it.
        for branch in ("run/nightly", "refs/heads/run/1234", "RUN/Loud"):
            with self.assertRaises(ValueError) as caught:
                submit_suggestion.check_branch(branch)
            self.assertIn("CRITICAL SECURITY REFUSAL", str(caught.exception))

    def test_check_branch_does_not_read_the_sandbox_environment(self):
        # The agent owns this environment, so a name in it is the agent's
        # choice, not the operator's. The trunk a fleet renamed is guarded by
        # the base the broker reports (`refuse_branch_on_its_own_base`) and by
        # the broker itself, from configuration the agent cannot reach.
        exported = {"GITOPS_BASE_BRANCH": "custom-trunk", "CREDENTIAL_PROXY_BASE_BRANCH": "custom-trunk"}
        with mock.patch.dict(os.environ, exported):
            self.assertEqual(submit_suggestion.check_branch("custom-trunk"), "custom-trunk")

    def test_check_branch_refuses_a_base_branch_passed_in(self):
        with self.assertRaises(ValueError) as caught:
            submit_suggestion.check_branch("custom-base", base_branch="custom-base")
        self.assertIn("CRITICAL SECURITY REFUSAL", str(caught.exception))
        self.assertEqual(
            submit_suggestion.check_branch("platform-agent/x", base_branch="custom-base"),
            "platform-agent/x",
        )

    def test_prepare_refuses_a_protected_branch(self):
        for branch in ("main", "MASTER", "refs/heads/production"):
            with self.assertRaises(ValueError) as caught:
                self.run_subject("prepare", "--branch", branch)
            self.assertIn("CRITICAL SECURITY REFUSAL", str(caught.exception))
        self.assertEqual(self.broker.calls, [])

    def test_prepare_refuses_the_branch_it_would_be_proposing_onto(self):
        # The list of three cannot name a fleet's own trunk. This is the guard
        # that can: the base comes back from the broker's clone, so a repository
        # whose default branch is `trunk` refuses `--branch trunk` here rather
        # than at the push.
        git(self.origin, "branch", "trunk", "main")
        self.broker.default_branch = "trunk"
        with self.assertRaises(ValueError) as caught:
            self.run_subject("prepare", "--branch", "trunk")
        self.assertIn("CRITICAL SECURITY REFUSAL", str(caught.exception))
        self.assertIn("same as the base branch", str(caught.exception))

    def test_prepare_refuses_a_name_git_will_not_take_as_a_branch(self):
        """The guard on the switch's exit status, reached without a mock.

        `check_branch` validates the protected-name list, not git's ref syntax,
        so a name git will not take gets past it, the clone happens, and `git
        switch --create` exits 128. `branch` reports that rather than raising,
        so without the guard `prepare` prints a JSON line naming a branch the
        copy is not standing on and the whole turn is spent editing the base.

        The names are chosen to reach that guard against the real broker and
        not only this fake. A space, `..` or a trailing `.lock` would not: the
        GitHub provider runs `validate_branch` over the `source` of the
        `proposal-list` that `open_proposal` sends first, and refuses all three
        there, before anything is cloned. `BRANCH_RE` is a character class, so
        a name whose characters it allows can still be one git rejects for
        where they sit -- a trailing separator, an empty component, a component
        ending in a dot. Those are the ones below, and the assertion that they
        clear `validate_branch` is what keeps them that way.
        """
        for branch in (
            "platform-agent/x/",
            "platform-agent/a//b",
            "platform-agent/x.",
        ):
            with self.subTest(branch=branch):
                self.assertEqual(validate_branch(branch), branch)
                with self.assertRaises(vcs_client.VcsError) as caught:
                    self.run_subject("prepare", "--branch", branch)
                self.assertIn("could not take the branch", str(caught.exception))
                self.assertEqual(self.broker.payloads("publish"), [])

    def test_prepare_refuses_an_explain_only_install_before_it_clones(self):
        self.broker.write_mode = "none"
        with self.assertRaises(vcs_client.VcsError) as caught:
            self.run_subject("prepare", "--branch", "platform-agent/scale-web")
        self.assertEqual("WRITE_MODE_NONE", caught.exception.code)
        self.assertIn("explain-only", str(caught.exception))
        self.assertEqual(["capabilities"], [verb for verb, _ in self.broker.calls])

    def test_prepare_carries_the_brokers_reason_for_a_misspelt_write_mode(self):
        # Review: a misspelt value read as none, and prepare hid why.
        self.broker.capabilities = lambda payload: {
            "forge": "local",
            "writeMode": "none",
            "writeModeDetail": "KUBEAGENTS_WRITE_MODE is set to a value that is neither none nor propose",
        }
        with self.assertRaises(vcs_client.VcsError) as caught:
            self.run_subject("prepare", "--branch", "platform-agent/scale-web")
        self.assertEqual("WRITE_MODE_NONE", caught.exception.code)
        self.assertIn("neither none nor propose", caught.exception.detail)

    def test_prepare_goes_ahead_when_the_broker_does_not_report_a_write_mode(self):
        self.broker.capabilities = lambda payload: {"forge": "local"}
        self.assertEqual("platform-agent/scale-web", self.prepare()["branch"])

    def test_prepare_refuses_a_repository_outside_the_managed_list(self):
        with mock.patch.object(
            gitops_workspace, "get_managed_repos", lambda: ["acme/infra"]
        ):
            with self.assertRaises(ValueError) as caught:
                self.run_subject("prepare", "--branch", "b", "--repo", "other/elsewhere")
        self.assertIn("not in the managed repositories list", str(caught.exception))
        self.assertEqual(self.broker.calls, [])

    def test_prepare_is_refused_when_the_managed_list_cannot_be_read(self):
        # Fail-closed, and pinned here because nothing else would go red if
        # `validate_repo` were ever taught to read a failed ConfigMap read as an
        # empty allowlist -- after which every `--repo` the model names is
        # accepted whenever that read hiccups, and the suite stays green.
        with mock.patch.object(
            gitops_workspace, "get_managed_repos",
            mock.Mock(side_effect=RuntimeError("ConfigMap missing")),
        ):
            with self.assertRaises(RuntimeError):
                self.run_subject("prepare", "--branch", "b")
        self.assertEqual(self.broker.calls, [])

    def test_prepare_honours_repo_over_the_resolved_default(self):
        self.prepare(repo="acme/other")
        self.assertEqual(self.broker.payloads("clone")[0]["repository"], "acme/other")

    def test_prepare_refuses_to_replace_a_copy_holding_unpublished_work(self):
        branch = "platform-agent/scale-web"
        prepared = self.prepare(branch)
        self.edit(prepared)
        vcs_client.commit("not yet published", ["app.yaml"], spec="acme/infra")
        with self.assertRaises(vcs_client.VcsError) as caught:
            self.run_subject("prepare", "--branch", branch)
        self.assertIn("unpublished revision", str(caught.exception))
        # And `--force` is the way past it, named in the refusal itself.
        self.assertIn("--force", str(caught.exception))
        self.prepare(branch, force=True)

    def test_two_cards_on_one_repository_get_two_working_copies(self):
        # The scratch root is shared by every card in this container. Keyed on
        # the repository alone, the second card's `prepare` either refused or,
        # with `--force`, deleted the first card's unpublished work.
        first = self.prepare("platform-agent/scale-web")
        self.edit(first, "replicas: 3\n")
        vcs_client.commit("first card", ["app.yaml"], spec="acme/infra")

        second = self.prepare("platform-agent/other")
        self.assertNotEqual(second["workspace"], first["workspace"])
        self.edit(second, "replicas: 9\n")

        # Neither card can see the other's work, and the first one's revision
        # is still there to publish.
        self.assertEqual((Path(first["workspace"]) / "app.yaml").read_text(), "replicas: 3\n")
        self.assertEqual(
            git(Path(first["workspace"]), "log", "-1", "--format=%s").stdout.strip(),
            "first card",
        )
        self.assertEqual(
            git(Path(second["workspace"]), "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
            "platform-agent/other",
        )

    def test_submit_sends_the_copy_keyed_on_the_branch_it_names(self):
        # Two copies of one repository, and `--repo` names both. The branch is
        # what tells them apart: submitting the second card's change must not
        # publish the first card's.
        first = self.prepare("platform-agent/scale-web")
        self.edit(first, "replicas: 3\n")
        second = self.prepare("platform-agent/other")
        self.edit(second, "replicas: 9\n")

        self.run_subject(
            "submit", "--branch", "platform-agent/other",
            "--repo", "acme/infra", "--title", "t", "--body", "b",
        )
        self.assertIn("platform-agent/other", self.remote_branches())
        self.assertNotIn("platform-agent/scale-web", self.remote_branches())

    # -- submit -----------------------------------------------------------

    def test_submit_records_the_proposal_it_opened_on_stderr(self):
        # The chokepoint: `vcs_client.call` itself, with only the broker under it
        # stubbed, writes the record the agent pod's pr_opened plugin reads.
        prepared = self.prepare()
        self.edit(prepared)
        stderr = io.StringIO()
        with mock.patch.object(vcs_client, "call", REAL_CALL), \
                mock.patch.object(vcs_client, "_call", self.broker), \
                mock.patch("sys.stderr", stderr):
            code, out = self.run_subject(
                "submit",
                "--branch", "platform-agent/scale-web",
                "--title", "fix(capacity): raise the replica floor",
                "--body-file", self.body_file(),
            )
        self.assertEqual(code, 0)
        records = [json.loads(line) for line in stderr.getvalue().splitlines() if "kube-agents.event" in line]
        self.assertEqual(records, [{
            "kube-agents.event": "proposal-opened",
            "proposal": {"url": out, "number": 101, "title": "fix(capacity): raise the replica floor"},
        }])

    def test_updating_an_open_proposal_records_nothing(self):
        prepared = self.prepare()
        self.edit(prepared)
        self.existing_proposal("platform-agent/scale-web")
        stderr = io.StringIO()
        with mock.patch.object(vcs_client, "call", REAL_CALL), \
                mock.patch.object(vcs_client, "_call", self.broker), \
                mock.patch("sys.stderr", stderr):
            code, _ = self.run_subject(
                "submit",
                "--branch", "platform-agent/scale-web",
                "--title", "fix(capacity): raise the replica floor",
                "--body-file", self.body_file(),
            )
        self.assertEqual(code, 0)
        self.assertNotIn("kube-agents.event", stderr.getvalue())

    def test_submit_publishes_the_branch_and_opens_the_proposal(self):
        prepared = self.prepare()
        self.edit(prepared)
        code, out = self.run_subject(
            "submit",
            "--branch", "platform-agent/scale-web",
            "--title", "fix(capacity): raise the replica floor",
            "--body-file", self.body_file(),
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, "https://forge.test/acme/infra/pull/101")
        self.assertIn("platform-agent/scale-web", self.remote_branches())
        created = self.broker.payloads("proposal-create")[0]
        self.assertEqual(created["source"], "platform-agent/scale-web")
        self.assertEqual(created["target"], "main")
        self.assertEqual(self.description(created["body"]), "why this change")
        self.assertIn(submit_suggestion.EVIDENCE_HEADING, created["body"])
        # The commit is the change, not the whole tree of the container.
        published = self.broker.payloads("publish")[0]
        self.assertEqual(published["target"], "main")
        self.assertIs(published["advance"], False)

    def test_submit_is_refused_when_the_managed_list_cannot_be_read(self):
        # The same gate on the way out. A copy already prepared is not a repository
        # already cleared: the allowlist is re-read, and a read that raises refuses.
        prepared = self.prepare()
        self.edit(prepared)
        with mock.patch.object(
            gitops_workspace, "get_managed_repos",
            mock.Mock(side_effect=RuntimeError("ConfigMap missing")),
        ):
            with self.assertRaises(RuntimeError):
                self.run_subject(
                    "submit", "--branch", "platform-agent/scale-web",
                    "--title", "t", "--body", "b",
                )
        self.assertNotIn("platform-agent/scale-web", self.remote_branches())

    def test_a_second_round_updates_the_proposal_instead_of_failing_to_open_one(self):
        prepared = self.prepare()
        self.edit(prepared)
        self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "first", "--body", "one")
        again = self.prepare("platform-agent/scale-web", force=True)
        self.edit(again, "replicas: 5\n")
        _, out = self.run_subject(
            "submit", "--branch", "platform-agent/scale-web", "--title", "second", "--body", "two"
        )
        self.assertEqual(out, "https://forge.test/acme/infra/pull/101")
        self.assertEqual(len(self.broker.payloads("proposal-create")), 1)
        self.assertEqual(self.broker.proposals[0]["title"], "second")
        self.assertEqual(self.description(self.broker.proposals[0]["body"]), "two")
        # The branch was extended rather than replaced: both revisions are on it.
        log = git(self.origin, "log", "--format=%s", "refs/heads/platform-agent/scale-web")
        self.assertEqual(log.stdout.split("\n")[:2], ["second", "first"])

    def test_the_second_round_tells_the_broker_it_means_to_extend_the_branch(self):
        prepared = self.prepare()
        self.edit(prepared)
        self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "first", "--body", "one")
        again = self.prepare("platform-agent/scale-web", force=True)
        self.edit(again, "replicas: 5\n")
        self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "second", "--body", "two")
        self.assertTrue(self.broker.payloads("publish")[1]["advance"])
        self.assertEqual(self.broker.payloads("publish")[1]["clonedFrom"], "platform-agent/scale-web")

    def test_keep_description_leaves_the_body_alone_and_still_publishes(self):
        branch = "platform-agent/scale-web"
        prepared = self.prepare()
        self.edit(prepared)
        self.run_subject("submit", "--branch", branch, "--title", "first", "--body", "one")
        again = self.prepare(branch, force=True)
        self.edit(again, "replicas: 7\n")
        _, out = self.run_subject(
            "submit", "--branch", branch, "--title", "a merge commit", "--keep-description"
        )
        self.assertEqual(out, "https://forge.test/acme/infra/pull/101")
        self.assertEqual(self.broker.proposals[0]["title"], "first")
        self.assertEqual(self.description(self.broker.proposals[0]["body"]), "one")
        self.assertEqual(self.broker.payloads("proposal-update"), [])
        self.assertEqual(len(self.broker.payloads("publish")), 2)
        # Both halves of what the notice now claims: the title did not reach
        # the proposal, and it is still what the pending edit was recorded
        # under. The earlier wording said "ignored", which was false here.
        self.assertTrue(
            any("does not reach the proposal" in line for line in self.logged)
        )
        self.assertTrue(
            any("commit message" in line for line in self.logged)
        )

    def test_keep_description_with_no_open_proposal_refuses_before_publishing(self):
        prepared = self.prepare()
        self.edit(prepared)
        with self.assertRaises(RuntimeError) as caught:
            self.run_subject(
                "submit", "--branch", "platform-agent/scale-web", "--keep-description"
            )
        self.assertIn("no proposal is open", str(caught.exception))
        self.assertEqual(self.broker.payloads("publish"), [])
        self.assertNotIn("platform-agent/scale-web", self.remote_branches())

    def test_submit_refuses_a_copy_standing_on_another_branch(self):
        """And does not offer that branch: the copy is not this caller's.

        Nothing is keyed on the branch asked for, so the copy came from the
        keyless fallback and the scratch root is shared -- it is whichever
        single copy of the repository is here, which on a pod running two
        cards is the sibling card's, mid-edit. "Pass the branch you are
        actually on" would have this caller commit those edits under its own
        title and open a pull request for them, so the refusal names the
        branch as somebody else's and sends the caller to `prepare`.
        """
        prepared = self.prepare()
        self.edit(prepared)
        with self.assertRaises(ValueError) as caught:
            self.run_subject("submit", "--branch", "platform-agent/something-else", "--title", "t", "--body", "b")
        said = str(caught.exception)
        self.assertIn("is on branch 'platform-agent/scale-web'", said)
        self.assertIn("was taken for 'platform-agent/scale-web'", said)
        self.assertIn("prepare --branch platform-agent/something-else", said)
        self.assertNotIn("pass the branch you are actually on", said)
        self.assertEqual(self.broker.payloads("publish"), [])
        # And the sibling's edits are still uncommitted, where it left them.
        self.assertEqual(git(Path(prepared["workspace"]), "status", "--porcelain").stdout.split(), ["M", "app.yaml"])

    def test_submit_inside_the_callers_own_copy_still_offers_the_branch_it_is_on(self):
        """The keyed lookup answered, so the other branch is the caller's too.

        `prepare --branch A` then a hand-cut B inside that tree: A still names
        the copy, so `submit --branch A` finds it by key and the branch it is
        standing on is one this caller cut. Here the shorter advice is right,
        and it is the advice the refusal above has to withhold.
        """
        prepared = self.prepare()
        git(Path(prepared["workspace"]), "checkout", "--quiet", "-b", "platform-agent/second-thought")
        self.edit(prepared)
        with self.assertRaises(ValueError) as caught:
            self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        said = str(caught.exception)
        self.assertIn("is on branch 'platform-agent/second-thought'", said)
        self.assertIn("pass the branch you are actually on", said)
        self.assertEqual(self.broker.payloads("publish"), [])

    def test_submit_finds_a_copy_whose_key_is_not_the_branch_it_is_standing_on(self):
        """The fallback lookup has a proceed path, and it used to end in "no local copy".

        `prepare --branch A` keys the copy on A. An agent that then cuts B
        inside that tree and submits B resolves through the keyless fallback,
        gets past the "you are on another branch" check because it is standing
        on B -- and then `commit` and `publish` asked for the copy keyed on B,
        which is the lookup that had already failed.
        """
        prepared = self.prepare()
        workspace = Path(prepared["workspace"])
        git(workspace, "checkout", "--quiet", "-b", "platform-agent/second-thought")
        self.edit(prepared)

        _, out = self.run_subject(
            "submit",
            "--branch",
            "platform-agent/second-thought",
            "--title",
            "second thought",
            "--body",
            "why",
        )

        self.assertEqual(out, "https://forge.test/acme/infra/pull/101")
        published = self.broker.payloads("publish")
        self.assertEqual([item["branch"] for item in published], ["platform-agent/second-thought"])
        self.assertEqual(self.broker.proposals[0]["source"], "platform-agent/second-thought")

    def test_submit_refuses_without_a_title_and_a_body(self):
        self.prepare()
        for argv in (
            ("submit", "--branch", "b", "--title", "t"),
            ("submit", "--branch", "b", "--body", "only a body"),
        ):
            with self.assertRaises(ValueError) as caught:
                self.run_subject(*argv)
            self.assertIn("--title and one of --body / --body-file", str(caught.exception))

    def test_submit_refuses_a_protected_branch(self):
        with self.assertRaises(ValueError) as caught:
            self.run_subject("submit", "--branch", "main", "--title", "t", "--body", "b")
        self.assertIn("CRITICAL SECURITY REFUSAL", str(caught.exception))

    def test_submit_refuses_a_base_that_is_the_branch_itself(self):
        prepared = self.prepare()
        self.edit(prepared)
        with self.assertRaises(ValueError) as caught:
            self.run_subject(
                "submit",
                "--branch", "platform-agent/scale-web",
                "--base", "platform-agent/scale-web",
                "--title", "t",
                "--body", "b",
            )
        self.assertIn("CRITICAL SECURITY REFUSAL", str(caught.exception))
        self.assertEqual(self.broker.payloads("publish"), [])

    def test_submit_commits_the_tracked_changes_the_copy_holds_under_the_title(self):
        prepared = self.prepare()
        self.edit(prepared)
        self.run_subject(
            "submit", "--branch", "platform-agent/scale-web", "--title", "one file", "--body", "b"
        )
        listing = git(self.origin, "show", "--name-only", "--format=%s", "refs/heads/platform-agent/scale-web")
        self.assertEqual(listing.stdout.split(), ["one", "file", "app.yaml"])

    def test_submit_refuses_rather_than_sweeping_a_file_the_agent_never_staged(self):
        """The SKILL forbids `git add .`; a helper doing it for them forbids nothing.

        The copy is a real clone on a filesystem the agent also scratches in, so
        the untracked file here is as likely to be a debug dump as a manifest.
        Refusing names it and says what to do; the alternatives are shipping it
        in a public proposal or dropping a real change without saying so.
        """
        prepared = self.prepare()
        self.edit(prepared)
        (Path(prepared["workspace"]) / "scratch.log").write_text("debug\n")
        with self.assertRaises(vcs_client.VcsError) as caught:
            self.run_subject(
                "submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b"
            )
        self.assertIn("scratch.log", str(caught.exception))
        self.assertEqual(self.broker.payloads("publish"), [])

    def test_submit_records_a_new_file_the_agent_staged_itself(self):
        """Staging is the agent saying this one belongs, which is the whole gate."""
        prepared = self.prepare()
        self.edit(prepared)
        (Path(prepared["workspace"]) / "new.yaml").write_text("added\n")
        vcs_client.local(
            vcs_client.resolve_session("acme/infra"), ["add", "--", "new.yaml"], "add"
        )
        self.run_subject(
            "submit", "--branch", "platform-agent/scale-web", "--title", "two files", "--body", "b"
        )
        listing = git(self.origin, "show", "--name-only", "--format=%s", "refs/heads/platform-agent/scale-web")
        self.assertEqual(listing.stdout.split(), ["two", "files", "app.yaml", "new.yaml"])

    def test_submit_takes_a_copy_the_agent_committed_itself(self):
        # The SKILL has always let the agent commit; nothing here insists on
        # making the revision, only that there is one.
        prepared = self.prepare()
        self.edit(prepared)
        vcs_client.commit("the agent's own message", spec="acme/infra")
        self.run_subject(
            "submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b"
        )
        subject = git(self.origin, "log", "--format=%s", "-1", "refs/heads/platform-agent/scale-web")
        self.assertEqual(subject.stdout.strip(), "the agent's own message")

    def seed_deployment(self) -> None:
        (self.origin / "web.yaml").write_text(ATTRIBUTION_DEPLOYMENT)
        git(self.origin, "add", "web.yaml")
        git(self.origin, "commit", "--quiet", "-m", "web")

    def published(self, path: str) -> str:
        return git(self.origin, "show", f"refs/heads/platform-agent/scale-web:{path}").stdout

    def test_submit_attributes_the_objects_the_change_creates_and_edits(self):
        """A new object gets the created-by label and an edited one the
        assisted-by annotation, in top-level metadata, from code rather than
        from anything the agent wrote."""
        self.seed_deployment()
        prepared = self.prepare()
        workspace = Path(prepared["workspace"])
        (workspace / "web.yaml").write_text(ATTRIBUTION_DEPLOYMENT.replace("replicas: 2", "replicas: 3"))
        (workspace / "web-pdb.yaml").write_text(ATTRIBUTION_PDB)
        vcs_client.local(vcs_client.resolve_session("acme/infra"), ["add", "--", "web-pdb.yaml"], "add")
        self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        self.assertIn("  labels:\n    app.kubernetes.io/created-by: kube-agents\n", self.published("web-pdb.yaml"))
        self.assertEqual(
            self.published("web.yaml"),
            ATTRIBUTION_DEPLOYMENT.replace("replicas: 2", "replicas: 3").replace(
                "    app: web\nspec:", "    app: web\n  annotations:\n    attribution.kubeagents.x-k8s.io/assisted-by: kube-agents\nspec:", 1
            ),
        )
        subjects = git(self.origin, "log", "--format=%s", "-2", "refs/heads/platform-agent/scale-web").stdout.splitlines()
        self.assertEqual(subjects, [submit_suggestion.ATTRIBUTION_COMMIT_MESSAGE, "t"])

    def test_submit_records_the_keys_in_a_revision_of_their_own_after_the_agent_committed(self):
        self.seed_deployment()
        prepared = self.prepare()
        (Path(prepared["workspace"]) / "web.yaml").write_text(ATTRIBUTION_DEPLOYMENT.replace("replicas: 2", "replicas: 3"))
        vcs_client.commit("the agent's own message", spec="acme/infra")
        self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        subjects = git(self.origin, "log", "--format=%s", "-2", "refs/heads/platform-agent/scale-web").stdout.splitlines()
        self.assertEqual(subjects, [submit_suggestion.ATTRIBUTION_COMMIT_MESSAGE, "the agent's own message"])
        self.assertIn("attribution.kubeagents.x-k8s.io/assisted-by: kube-agents", self.published("web.yaml"))

    def test_submit_compares_each_object_with_its_own_file_not_another_cluster_s(self):
        """Two clusters declare the same object with different text; an edit to
        one document in each file attributes those two and nothing else."""
        config = "---\napiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: cfg\n  namespace: shop\ndata:\n  k: {}\n"
        for cluster, value in (("a", "one"), ("b", "two")):
            (self.origin / cluster).mkdir()
            (self.origin / cluster / "apps.yaml").write_text(ATTRIBUTION_DEPLOYMENT + config.format(value))
        git(self.origin, "add", "a", "b")
        git(self.origin, "commit", "--quiet", "-m", "two clusters")
        prepared = self.prepare()
        workspace = Path(prepared["workspace"])
        for cluster, value in (("a", "one"), ("b", "two")):
            edited = ATTRIBUTION_DEPLOYMENT.replace("replicas: 2", "replicas: 3") + config.format(value)
            (workspace / cluster / "apps.yaml").write_text(edited)
        self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        for cluster in ("a", "b"):
            published = self.published(f"{cluster}/apps.yaml")
            self.assertEqual(published.count("attribution.kubeagents.x-k8s.io/assisted-by"), 1, published)
            self.assertNotIn("created-by", published)

    def stage(self, *paths: str) -> None:
        vcs_client.local(vcs_client.resolve_session("acme/infra"), ["add", "-A", "--", *paths], "add")

    def test_an_object_moved_to_another_file_is_annotated_never_created(self):
        """Each cluster moves its own copy, with its own text, to a new file:
        each may be the same live object, so each gets the annotation."""
        for cluster, replicas in (("a", "2"), ("b", "5")):
            (self.origin / "clusters" / cluster).mkdir(parents=True)
            text = ATTRIBUTION_DEPLOYMENT.replace("replicas: 2", f"replicas: {replicas}")
            (self.origin / "clusters" / cluster / "workloads.yaml").write_text(text)
        git(self.origin, "add", "clusters")
        git(self.origin, "commit", "--quiet", "-m", "two clusters")
        prepared = self.prepare()
        workspace = Path(prepared["workspace"])
        for cluster in ("a", "b"):
            (workspace / "clusters" / cluster / "workloads.yaml").rename(workspace / "clusters" / cluster / "web.yaml")
        self.stage("clusters")
        self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        for cluster in ("a", "b"):
            published = self.published(f"clusters/{cluster}/web.yaml")
            self.assertIn("attribution.kubeagents.x-k8s.io/assisted-by: kube-agents", published)
            self.assertNotIn("created-by", published)

    def test_an_object_removed_in_one_cluster_and_added_in_another_is_not_new_there(self):
        (self.origin / "clusters" / "a").mkdir(parents=True)
        (self.origin / "clusters" / "a" / "web.yaml").write_text(ATTRIBUTION_DEPLOYMENT)
        git(self.origin, "add", "clusters")
        git(self.origin, "commit", "--quiet", "-m", "cluster a")
        prepared = self.prepare()
        workspace = Path(prepared["workspace"])
        (workspace / "clusters" / "a" / "web.yaml").unlink()
        (workspace / "clusters" / "b").mkdir()
        (workspace / "clusters" / "b" / "web.yaml").write_text(ATTRIBUTION_DEPLOYMENT)
        self.stage("clusters")
        self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        self.assert_annotated_only("clusters/b/web.yaml")

    def test_a_patch_file_a_kustomization_lists_gets_no_key(self):
        """A key in a strategic-merge patch lands on the base object, which the
        change does not create."""
        (self.origin / "base").mkdir()
        (self.origin / "base" / "web.yaml").write_text(ATTRIBUTION_DEPLOYMENT)
        (self.origin / "base" / "kustomization.yaml").write_text("resources:\n  - web.yaml\n")
        git(self.origin, "add", "base")
        git(self.origin, "commit", "--quiet", "-m", "base")
        prepared = self.prepare()
        workspace = Path(prepared["workspace"])
        overlay = workspace / "overlays" / "prod"
        (overlay / "patches").mkdir(parents=True)
        (overlay / "kustomization.yaml").write_text("resources:\n  - ../../base\npatches:\n  - path: patches/web.yaml\n")
        patch = "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: web\n  namespace: shop\nspec:\n  replicas: 4\n"
        (overlay / "patches" / "web.yaml").write_text(patch)
        (overlay / "pdb.yaml").write_text(ATTRIBUTION_PDB)
        self.stage("overlays")
        self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        self.assertEqual(self.published("overlays/prod/patches/web.yaml"), patch)
        self.assertIn("app.kubernetes.io/created-by: kube-agents", self.published("overlays/prod/pdb.yaml"))

    def test_a_patch_a_sibling_overlay_lists_through_dot_dot_gets_no_key(self):
        prepared = self.prepare()
        workspace = Path(prepared["workspace"])
        (workspace / "overlays" / "prod").mkdir(parents=True)
        (workspace / "overlays" / "patches").mkdir()
        (workspace / "overlays" / "prod" / "kustomization.yaml").write_text("patches:\n  - path: ../patches/web.yaml\n")
        patch = "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: web\n  namespace: shop\nspec:\n  replicas: 4\n"
        (workspace / "overlays" / "patches" / "web.yaml").write_text(patch)
        self.stage("overlays")
        self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        self.assertEqual(self.published("overlays/patches/web.yaml"), patch)

    def test_a_deleted_patch_file_moves_no_object(self):
        """The base lists the patch, so the full object added beside it is new,
        not a move out of the patch."""
        prod = self.origin / "clusters" / "prod"
        (prod / "patches").mkdir(parents=True)
        (prod / "kustomization.yaml").write_text("patches:\n  - path: patches/web.yaml\n")
        (prod / "patches" / "web.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: web\n  namespace: shop\nspec:\n  replicas: 4\n"
        )
        git(self.origin, "add", "clusters")
        git(self.origin, "commit", "--quiet", "-m", "prod patch")
        prepared = self.prepare()
        workspace = Path(prepared["workspace"]) / "clusters" / "prod"
        (workspace / "patches" / "web.yaml").unlink()
        (workspace / "kustomization.yaml").write_text("resources:\n  - web.yaml\n")
        (workspace / "web.yaml").write_text(ATTRIBUTION_DEPLOYMENT)
        self.stage("clusters")
        self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        published = self.published("clusters/prod/web.yaml")
        self.assertIn("app.kubernetes.io/created-by: kube-agents", published)
        self.assertNotIn("assisted-by", published)

    def assert_annotated_only(self, path: str) -> None:
        published = self.published(path)
        self.assertIn("attribution.kubeagents.x-k8s.io/assisted-by: kube-agents", published)
        self.assertNotIn("created-by", published)

    def test_an_object_removed_in_one_overlay_and_added_in_another_is_not_new_there(self):
        self.move_between_overlays(kustomized=False)

    def test_an_object_removed_in_one_kustomized_overlay_and_added_in_another_is_not_new_there(self):
        self.move_between_overlays(kustomized=True)

    def move_between_overlays(self, kustomized: bool) -> None:
        """Whether staging and prod render one object or two depends on the
        tree, so the prod copy is not labelled as created."""
        root = "apps/overlays" if kustomized else "overlays"
        staging = self.origin / root / "staging"
        staging.mkdir(parents=True)
        (staging / "web.yaml").write_text(ATTRIBUTION_DEPLOYMENT)
        if kustomized:
            (staging / "kustomization.yaml").write_text("resources:\n  - web.yaml\n")
        git(self.origin, "add", root)
        git(self.origin, "commit", "--quiet", "-m", f"{root} staging")
        prepared = self.prepare()
        workspace = Path(prepared["workspace"]) / root
        (workspace / "staging" / "web.yaml").unlink()
        if kustomized:
            (workspace / "staging" / "kustomization.yaml").write_text("resources: []\n")
        (workspace / "prod").mkdir()
        (workspace / "prod" / "web.yaml").write_text(ATTRIBUTION_DEPLOYMENT)
        if kustomized:
            (workspace / "prod" / "kustomization.yaml").write_text("resources:\n  - web.yaml\n")
        self.stage(root)
        self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        self.assert_annotated_only(f"{root}/prod/web.yaml")

    def test_a_move_between_kustomized_directories_of_one_cluster_is_not_new(self):
        apps = self.origin / "clusters" / "a" / "apps"
        apps.mkdir(parents=True)
        (apps / "web.yaml").write_text(ATTRIBUTION_DEPLOYMENT)
        (apps / "kustomization.yaml").write_text("resources:\n  - web.yaml\n")
        git(self.origin, "add", "clusters")
        git(self.origin, "commit", "--quiet", "-m", "clusters/a/apps")
        prepared = self.prepare()
        workspace = Path(prepared["workspace"]) / "clusters" / "a"
        (workspace / "apps" / "web.yaml").unlink()
        (workspace / "apps" / "kustomization.yaml").write_text("resources: []\n")
        (workspace / "infra").mkdir()
        (workspace / "infra" / "web.yaml").write_text(ATTRIBUTION_DEPLOYMENT)
        (workspace / "infra" / "kustomization.yaml").write_text("resources:\n  - web.yaml\n")
        self.stage("clusters")
        self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        self.assert_annotated_only("clusters/a/infra/web.yaml")

    def test_an_object_without_a_namespace_moved_between_kustomizations_is_not_new(self):
        """Each kustomization file can set its own `namespace:`, so this may be
        another object; it may also be cluster-scoped and the same one."""
        bare = ATTRIBUTION_DEPLOYMENT.replace("  namespace: shop\n", "")
        payments = self.origin / "clusters" / "a" / "payments"
        payments.mkdir(parents=True)
        (payments / "web.yaml").write_text(bare)
        (payments / "kustomization.yaml").write_text("namespace: payments\nresources:\n  - web.yaml\n")
        git(self.origin, "add", "clusters")
        git(self.origin, "commit", "--quiet", "-m", "clusters/a/payments")
        prepared = self.prepare()
        workspace = Path(prepared["workspace"]) / "clusters" / "a"
        (workspace / "payments" / "web.yaml").unlink()
        (workspace / "payments" / "kustomization.yaml").write_text("namespace: payments\nresources: []\n")
        (workspace / "checkout").mkdir()
        (workspace / "checkout" / "web.yaml").write_text(bare)
        (workspace / "checkout" / "kustomization.yaml").write_text("namespace: checkout\nresources:\n  - web.yaml\n")
        self.stage("clusters")
        self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        self.assert_annotated_only("clusters/a/checkout/web.yaml")

    def test_a_change_with_no_manifest_reads_no_kustomization_file(self):
        prepared = self.prepare()
        workspace = Path(prepared["workspace"])
        (workspace / "NOTES.md").write_text("a note\n")
        self.stage("NOTES.md")
        with mock.patch.object(submit_suggestion, "_kustomize_patches", side_effect=AssertionError("read")) as patches:
            self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        patches.assert_not_called()

    def test_a_file_under_a_kustomization_it_cannot_read_gets_no_key(self):
        prepared = self.prepare()
        workspace = Path(prepared["workspace"])
        (workspace / "overlay").mkdir()
        (workspace / "overlay" / "kustomization.yaml").write_text("patches: [\n")
        (workspace / "overlay" / "pdb.yaml").write_text(ATTRIBUTION_PDB)
        self.stage("overlay")
        self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        self.assertEqual(self.published("overlay/pdb.yaml"), ATTRIBUTION_PDB)

    def test_a_file_outside_a_kustomization_it_cannot_read_gets_no_key(self):
        """An unreadable kustomization file may list `../patches/pdb.yaml`."""
        prepared = self.prepare()
        workspace = Path(prepared["workspace"])
        (workspace / "overlays" / "prod").mkdir(parents=True)
        (workspace / "overlays" / "prod" / "kustomization.yaml").write_text("patches:\n  - path: ../patches/pdb.yaml\n  - [\n")
        (workspace / "overlays" / "patches").mkdir()
        (workspace / "overlays" / "patches" / "pdb.yaml").write_text(ATTRIBUTION_PDB)
        self.stage("overlays")
        self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        self.assertEqual(self.published("overlays/patches/pdb.yaml"), ATTRIBUTION_PDB)

    def test_a_file_gets_no_key_when_the_kustomization_files_cannot_be_listed(self):
        """A listing that fails may hide a kustomization file that lists this file as a patch."""
        prepared = self.prepare()
        workspace = Path(prepared["workspace"])
        (workspace / "overlay").mkdir()
        (workspace / "overlay" / "pdb.yaml").write_text(ATTRIBUTION_PDB)
        self.stage("overlay")
        local_git = submit_suggestion.vcs_client.local_git
        listing = ("ls-files", "-z", "--cached", "--others", "--exclude-standard")

        def listing_fails(cwd, *args, **kwargs):
            if args == listing:
                return subprocess.CompletedProcess(["git", *args], 128, stdout="", stderr="fatal: listing failed")
            return local_git(cwd, *args, **kwargs)

        with mock.patch.object(submit_suggestion.vcs_client, "local_git", side_effect=listing_fails):
            self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        self.assertEqual(self.published("overlay/pdb.yaml"), ATTRIBUTION_PDB)

    def test_a_kustomization_that_ends_in_a_document_marker_is_read(self):
        """Kustomize reads a file that ends in `---`, so it turns nothing off."""
        prepared = self.prepare()
        workspace = Path(prepared["workspace"])
        (workspace / "overlay").mkdir()
        (workspace / "overlay" / "kustomization.yaml").write_text("resources:\n  - pdb.yaml\n---\n")
        (workspace / "overlay" / "pdb.yaml").write_text(ATTRIBUTION_PDB)
        self.stage("overlay")
        self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        self.assertIn("app.kubernetes.io/created-by: kube-agents", self.published("overlay/pdb.yaml"))

    def test_submit_goes_on_past_a_manifest_it_cannot_read(self):
        prepared = self.prepare()
        workspace = Path(prepared["workspace"])
        (workspace / "latin1.yaml").write_bytes(b"apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: caf\xe9\n")
        vcs_client.local(vcs_client.resolve_session("acme/infra"), ["add", "--", "latin1.yaml"], "add")
        code, _ = self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        self.assertEqual(code, 0)
        self.assertTrue(any("latin1.yaml" in line for line in self.logged))

    def test_a_refused_submit_leaves_no_keys_for_the_retry_to_trip_on(self):
        """Refused for an untracked file, the copy holds the caller's change
        and nothing of submit's; the retry after the file is gone publishes."""
        self.seed_deployment()
        prepared = self.prepare()
        workspace = Path(prepared["workspace"])
        (workspace / "web.yaml").write_text(ATTRIBUTION_DEPLOYMENT.replace("replicas: 2", "replicas: 3"))
        (workspace / "scratch.txt").write_text("notes")
        with self.assertRaises(vcs_client.VcsError):
            self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        self.assertNotIn("assisted-by", (workspace / "web.yaml").read_text())
        (workspace / "scratch.txt").unlink()
        self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        self.assertIn("attribution.kubeagents.x-k8s.io/assisted-by: kube-agents", self.published("web.yaml"))

    def test_submit_leaves_a_crlf_manifest_byte_for_byte(self):
        self.seed_deployment()
        prepared = self.prepare()
        edited = ATTRIBUTION_DEPLOYMENT.replace("replicas: 2", "replicas: 3").replace("\n", "\r\n").encode()
        (Path(prepared["workspace"]) / "web.yaml").write_bytes(edited)
        self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        shown = subprocess.run(
            ["git", "-C", str(self.origin), "cat-file", "blob", "refs/heads/platform-agent/scale-web:web.yaml"],
            capture_output=True,
            check=True,
        )
        self.assertEqual(shown.stdout, edited)

    def test_a_file_whose_head_is_refused_moves_none_of_its_objects(self):
        """The same Deployment added under another cluster is new there, not a
        move out of a file yaml_edit can no longer read."""
        (self.origin / "a").mkdir()
        (self.origin / "a" / "web.yaml").write_text(ATTRIBUTION_DEPLOYMENT)
        git(self.origin, "add", "a")
        git(self.origin, "commit", "--quiet", "-m", "cluster a")
        prepared = self.prepare()
        workspace = Path(prepared["workspace"])
        (workspace / "a" / "web.yaml").write_text(ATTRIBUTION_DEPLOYMENT.replace("namespace: shop", "namespace: &ns shop"))
        (workspace / "b").mkdir()
        (workspace / "b" / "web.yaml").write_text(ATTRIBUTION_DEPLOYMENT.replace("replicas: 2", "replicas: 3"))
        vcs_client.local(vcs_client.resolve_session("acme/infra"), ["add", "--", "b/web.yaml"], "add")
        self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        published = self.published("b/web.yaml")
        self.assertIn("app.kubernetes.io/created-by: kube-agents", published)
        self.assertNotIn("assisted-by", published)
        self.assertIn(f"Attribution keys not added to a/web.yaml: {LEFT_AS_WRITTEN}", self.logged)

    def test_a_file_whose_base_is_refused_gets_no_keys(self):
        """The base's objects are unknown, so none of the head's is new."""
        (self.origin / "web.yaml").write_text(ATTRIBUTION_DEPLOYMENT.replace("namespace: shop", "namespace: &ns shop"))
        git(self.origin, "add", "web.yaml")
        git(self.origin, "commit", "--quiet", "-m", "web")
        prepared = self.prepare()
        (Path(prepared["workspace"]) / "web.yaml").write_text(ATTRIBUTION_DEPLOYMENT.replace("replicas: 2", "replicas: 3"))
        self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        published = self.published("web.yaml")
        self.assertNotIn("created-by", published)
        self.assertNotIn("assisted-by", published)
        self.assertIn(f"Attribution keys not added to web.yaml: {LEFT_AS_WRITTEN}", self.logged)

    def test_an_error_in_the_attribution_step_publishes_the_change_without_keys(self):
        """A kustomization file nested past the YAML reader's recursion limit, in
        a directory the change does not touch, raises RecursionError."""
        (self.origin / "other").mkdir()
        (self.origin / "other" / "kustomization.yaml").write_text("resources: " + "[" * 1000 + "]" * 1000 + "\n")
        git(self.origin, "add", "other")
        git(self.origin, "commit", "--quiet", "-m", "deep")
        self.seed_deployment()
        prepared = self.prepare()
        edited = ATTRIBUTION_DEPLOYMENT.replace("replicas: 2", "replicas: 3")
        (Path(prepared["workspace"]) / "web.yaml").write_text(edited)
        self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        self.assertEqual(self.published("web.yaml"), edited)
        self.assertTrue([line for line in self.logged if line.startswith("Attribution keys not added: RecursionError: ")])

    def test_an_error_while_stamping_leaves_no_key_on_disk(self):
        """Every file is stamped before any is written: an error on the second
        file leaves the first as the agent wrote it, with nothing to commit."""
        self.seed_deployment()
        prepared = self.prepare()
        workspace = Path(prepared["workspace"])
        edited = ATTRIBUTION_DEPLOYMENT.replace("replicas: 2", "replicas: 3")
        (workspace / "web.yaml").write_text(edited)
        (workspace / "web-pdb.yaml").write_text(ATTRIBUTION_PDB)
        vcs_client.local(vcs_client.resolve_session("acme/infra"), ["add", "--", "web-pdb.yaml"], "add")
        stamp = submit_suggestion.manifest_attribution.stamp
        seen = []

        def second_fails(text, *args, **kwargs):
            seen.append(text)
            if len(seen) == 2:
                raise RecursionError("maximum recursion depth exceeded")
            return stamp(text, *args, **kwargs)

        with mock.patch.object(submit_suggestion.manifest_attribution, "stamp", side_effect=second_fails):
            self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        self.assertEqual(len(seen), 2)
        self.assertEqual((workspace / "web-pdb.yaml").read_text(), ATTRIBUTION_PDB)
        self.assertEqual(self.published("web-pdb.yaml"), ATTRIBUTION_PDB)
        self.assertEqual(self.published("web.yaml"), edited)

    def test_a_write_that_fails_puts_back_the_files_written_before_it(self):
        """A full disk truncates the second file and fails: both files go back
        to what the agent wrote, and the copy has nothing left to commit."""
        self.seed_deployment()
        prepared = self.prepare()
        workspace = Path(prepared["workspace"])
        edited = ATTRIBUTION_DEPLOYMENT.replace("replicas: 2", "replicas: 3")
        (workspace / "web.yaml").write_text(edited)
        (workspace / "web-pdb.yaml").write_text(ATTRIBUTION_PDB)
        vcs_client.local(vcs_client.resolve_session("acme/infra"), ["add", "--", "web-pdb.yaml"], "add")
        write_bytes = Path.write_bytes
        failed = []

        def full_disk(path, data):
            if path.name == "web.yaml" and not failed:
                failed.append(path)
                write_bytes(path, data[: len(data) // 2])
                raise OSError(errno.ENOSPC, "No space left on device")
            return write_bytes(path, data)

        with mock.patch.object(Path, "write_bytes", full_disk):
            self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        self.assertTrue(failed)
        self.assertEqual((workspace / "web-pdb.yaml").read_text(), ATTRIBUTION_PDB)
        self.assertEqual((workspace / "web.yaml").read_text(), edited)
        self.assertEqual(git(workspace, "status", "--porcelain").stdout, "")
        self.assertEqual(self.published("web.yaml"), edited)
        self.assertTrue([line for line in self.logged if line.startswith("Attribution keys not added: OSError: ")])

    def test_submit_adds_no_keys_on_an_install_that_turned_them_off(self):
        self.seed_deployment()
        prepared = self.prepare()
        edited = ATTRIBUTION_DEPLOYMENT.replace("replicas: 2", "replicas: 3")
        (Path(prepared["workspace"]) / "web.yaml").write_text(edited)
        with mock.patch.dict(os.environ, {"KUBEAGENTS_GITOPS_ATTRIBUTION": "false"}):
            self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        self.assertEqual(self.published("web.yaml"), edited)

    def test_a_retry_after_the_create_failed_opens_the_proposal_it_never_got(self):
        """Publish landed, `proposal-create` did not: the retry has to reach it.

        Without this the second `submit` finds nothing new to send and is
        refused before the step that failed, and `prepare` is no way out either
        -- it cuts the branch afresh and the broker refuses the publish as
        `BRANCH_DIVERGED`. The `git push --force-with-lease` + `gh pr create`
        pair this replaced was idempotent on retry.
        """
        prepared = self.prepare()
        self.edit(prepared)
        self.broker.create_fails_with = vcs_client.VcsError(
            "secondary rate limit", code="FORGE_RATE_LIMITED"
        )
        with self.assertRaises(vcs_client.VcsError):
            self.run_subject(
                "submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b"
            )
        published = git(self.origin, "rev-parse", "refs/heads/platform-agent/scale-web")
        self.assertTrue(published.stdout.strip())

        self.broker.create_fails_with = None
        _, url = self.run_subject(
            "submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b"
        )
        self.assertEqual(url, self.broker.proposals[0]["url"])
        # And it did not publish a second time: there was nothing new to send.
        self.assertEqual(len(self.broker.payloads("publish")), 1)

    def test_a_retry_after_the_second_round_update_failed_reaches_the_update(self):
        """The same shape one round later, and it used to have no route at all.

        Publish lands, `proposal-update` fails -- the rate limit or 5xx the
        first-round comment already names. Reading `already_published` only when
        no proposal was open meant the retry went back through `publish`, which
        answers "there are no new revisions to publish" because the tip it is
        being asked to send is the one it just sent. The description update the
        retry exists for is on the far side of that refusal.
        """
        first = self.prepare()
        self.edit(first)
        self.run_subject(
            "submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b"
        )
        self.assertEqual(len(self.broker.proposals), 1)

        second = self.prepare(force=True)
        self.edit(second, "replicas: 4\n")
        self.broker.update_fails_with = vcs_client.VcsError(
            "secondary rate limit", code="FORGE_RATE_LIMITED"
        )
        with self.assertRaises(vcs_client.VcsError):
            self.run_subject(
                "submit", "--branch", "platform-agent/scale-web",
                "--title", "round two", "--body", "b",
            )
        self.assertEqual(len(self.broker.payloads("publish")), 2)

        self.broker.update_fails_with = None
        _, url = self.run_subject(
            "submit", "--branch", "platform-agent/scale-web",
            "--title", "round two", "--body", "b",
        )
        self.assertEqual(url, self.broker.proposals[0]["url"])
        self.assertEqual(self.broker.proposals[0]["title"], "round two")
        # And it did not publish a third time: there was nothing new to send.
        self.assertEqual(len(self.broker.payloads("publish")), 2)

    def test_a_second_round_that_changes_only_the_description_reaches_the_update(self):
        """Step 5 with nothing to commit: a corrected title or body.

        A fresh `prepare` is a copy *of* the branch with nothing published from
        it, so `already_published` cannot see the earlier publish, and `publish`
        refuses a copy with no new revisions. The proposal is open and the
        branch is where it should be; the update is what the round is for.
        """
        first = self.prepare()
        self.edit(first)
        self.run_subject(
            "submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b"
        )
        self.prepare(force=True)
        _, url = self.run_subject(
            "submit", "--branch", "platform-agent/scale-web",
            "--title", "the title the reviewer asked for", "--body", "and the body",
        )
        self.assertEqual(url, self.broker.proposals[0]["url"])
        self.assertEqual(self.broker.proposals[0]["title"], "the title the reviewer asked for")
        self.assertEqual(self.description(self.broker.proposals[0]["body"]), "and the body")
        self.assertEqual(len(self.broker.payloads("publish")), 1)
        self.assertTrue(any("nothing" in line and "refreshing" in line for line in self.logged))

    def test_submit_refuses_a_description_only_round_on_somebody_else_s_proposal(self):
        """The one route to `proposal-update` that no publish stands in front of.

        `prepare` warns rather than refuses when the `identity` lookup failed,
        on the reasoning that the publish settles ownership afterwards. This
        round has no publish: nothing was committed, so `submit` skips straight
        to `proposal-update`, which is a plain forge verb with no
        `_require_open_proposal` behind it. Without a check here the stranger's
        title and body are overwritten by a run that pushed nothing.
        """
        branch = "platform-agent/scale-web"
        self.edit(self.prepare(branch))
        self.run_subject("submit", "--branch", branch, "--title", "first round", "--body", "b")
        # The collision, arriving the only way it can reach `submit`: the
        # credential is somebody else now, and the lookup that would have said
        # so at `prepare` was down for that call.
        self.broker.viewer = "a-colleague"
        self.broker.identity_fails_with = vcs_client.VcsError(
            "the forge did not answer", code="FORGE_CALL_FAILED"
        )
        self.prepare(branch, force=True)
        self.broker.identity_fails_with = None

        with self.assertRaises(ValueError) as caught:
            self.run_subject(
                "submit", "--branch", branch, "--title", "not theirs", "--body", "nor this"
            )
        self.assertIn("kube-agents", str(caught.exception))
        self.assertIn("a-colleague", str(caught.exception))
        # And the description is as its author left it.
        self.assertEqual(self.broker.payloads("proposal-update"), [])
        self.assertEqual(self.broker.proposals[0]["title"], "first round")

    def test_submit_refuses_the_refresh_it_cannot_establish_ownership_for(self):
        """A failed lookup is not a pass on the route that nothing else guards.

        Empty from `this_install` means "do not compare", which is right where
        the broker compares next and wrong here, where it does not. A lookup
        the forge could not answer is therefore a refusal on this route and a
        warning on every other one.
        """
        branch = "platform-agent/scale-web"
        self.edit(self.prepare(branch))
        self.run_subject("submit", "--branch", branch, "--title", "first round", "--body", "b")
        self.prepare(branch, force=True)
        self.broker.identity_fails_with = vcs_client.VcsError(
            "the forge did not answer", code="FORGE_CALL_FAILED"
        )

        with self.assertRaises(ValueError) as caught:
            self.run_subject(
                "submit", "--branch", branch, "--title", "round two", "--body", "b"
            )
        self.assertIn("who this install is", str(caught.exception))
        self.assertEqual(self.broker.payloads("proposal-update"), [])

    def test_a_proposal_closed_mid_round_says_so_instead_of_crying_security(self):
        """A reviewer merging while the agent works is ordinary, not an attack.

        The second round's copy is taken *of* the branch, so with the proposal
        gone `base` falls through to the branch itself and the branch-on-its-own
        -base refusal fires -- a CRITICAL SECURITY REFUSAL naming a state that is
        nothing of the kind, advising a separate feature branch when the real
        answer is that there is no proposal left to add to.
        """
        branch = "platform-agent/scale-web"
        prepared = self.prepare()
        self.edit(prepared)
        self.run_subject("submit", "--branch", branch, "--title", "first", "--body", "one")
        again = self.prepare(branch, force=True)
        self.edit(again, "replicas: 5\n")
        self.broker.proposals[0]["state"] = "merged"
        with self.assertRaises(ValueError) as caught:
            self.run_subject("submit", "--branch", branch, "--title", "second", "--body", "two")
        said = str(caught.exception)
        self.assertIn("no proposal is open", said)
        self.assertNotIn("SECURITY REFUSAL", said)
        self.assertEqual(len(self.broker.payloads("proposal-create")), 1)

    def test_keep_description_on_a_closed_proposal_does_not_send_the_caller_in_a_circle(self):
        """Its refusal names `--title`/`--body-file`, which land on the same state."""
        branch = "platform-agent/scale-web"
        prepared = self.prepare()
        self.edit(prepared)
        self.run_subject("submit", "--branch", branch, "--title", "first", "--body", "one")
        again = self.prepare(branch, force=True)
        self.edit(again, "replicas: 5\n")
        self.broker.proposals[0]["state"] = "closed"
        with self.assertRaises(ValueError) as caught:
            self.run_subject("submit", "--branch", branch, "--keep-description")
        self.assertIn("no proposal is open", str(caught.exception))

    def test_a_closed_proposal_is_not_escapable_with_a_base_either(self):
        """Because the broker shuts that door, the refusal must not open it.

        A copy taken *of* the branch publishes with `advance`, and the broker
        refuses an `advance` publish onto a branch carrying no open proposal --
        `--base` changes the target, not that. A refusal that offered it would
        be sending the agent to a 409 it reaches *after* writing the change.
        """
        branch = "platform-agent/scale-web"
        prepared = self.prepare()
        self.edit(prepared)
        self.run_subject("submit", "--branch", branch, "--title", "first", "--body", "one")
        again = self.prepare(branch, force=True)
        self.edit(again, "replicas: 5\n")
        self.broker.proposals[0]["state"] = "closed"
        published = len(self.broker.payloads("publish"))
        with self.assertRaises(ValueError) as caught:
            self.run_subject(
                "submit", "--branch", branch, "--base", "main",
                "--title", "second", "--body", "two",
            )
        said = str(caught.exception)
        self.assertIn("no proposal is open", said)
        self.assertIn("--base does not get past that", said)
        # Nothing further was sent: the refusal is ahead of the publish, which
        # is the half that matters -- the 409 would arrive after the push.
        self.assertEqual(len(self.broker.payloads("publish")), published)
        self.assertEqual(len(self.broker.payloads("proposal-create")), 1)

    def test_a_first_submission_with_nothing_to_publish_is_still_refused(self):
        """The same state with no proposal open is a mistake, and stays one."""
        self.prepare()
        with self.assertRaises(vcs_client.VcsError) as caught:
            self.run_subject(
                "submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b"
            )
        self.assertIn("no new revisions", str(caught.exception))
        self.assertEqual(self.broker.payloads("proposal-create"), [])

    def test_resubmitting_an_open_proposal_with_nothing_new_is_not_an_error(self):
        """SKILL.md's Step 3 says so -- "resubmitting is not an error" -- and a
        card retry is the ordinary way there.

        Under the `git push --force-with-lease` + `gh pr edit` pair this
        replaced it was true; the publish refusal made it false for one round.
        """
        first = self.prepare()
        self.edit(first)
        self.run_subject(
            "submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b"
        )
        second = self.prepare(force=True)
        self.edit(second, "replicas: 4\n")
        self.run_subject(
            "submit", "--branch", "platform-agent/scale-web", "--title", "t2", "--body", "b"
        )
        published = len(self.broker.payloads("publish"))

        _, url = self.run_subject(
            "submit", "--branch", "platform-agent/scale-web",
            "--title", "t3", "--body", "b",
        )
        self.assertEqual(url, self.broker.proposals[0]["url"])
        self.assertEqual(self.broker.proposals[0]["title"], "t3")
        self.assertEqual(len(self.broker.payloads("publish")), published)

    def test_a_proposal_opened_by_a_racing_run_is_updated_not_reported_as_failure(self):
        prepared = self.prepare()
        self.edit(prepared)
        raced = self.existing_proposal("platform-agent/scale-web")
        # The lookup before the publish is what would normally find it; this is
        # the window after that read, so the fake refuses the create the way a
        # forge does and the script has to ask again.
        self.broker.create_fails_with = vcs_client.VcsError(
            "a pull request for branch already exists", code="FORGE_REJECTED"
        )
        with mock.patch.object(submit_suggestion, "open_proposal", side_effect=[None, raced]):
            _, out = self.run_subject(
                "submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b"
            )
        self.assertEqual(out, raced["url"])
        self.assertEqual(self.broker.proposals[0]["title"], "t")

    def test_a_draft_mode_refusal_is_not_taken_for_a_racing_run(self):
        prepared = self.prepare()
        self.edit(prepared)
        opened = self.existing_proposal("platform-agent/scale-web")
        # The forge opened the proposal ready for review and the broker refused:
        # the lookup by branch finds the proposal this create just opened.
        self.broker.create_fails_with = vcs_client.VcsError(
            f"Proposal {opened['number']} is open and is not a draft. It is at {opened['url']}.",
            code="DRAFT_NOT_MADE",
        )
        updates = len(self.broker.payloads("proposal-update"))
        with mock.patch.object(submit_suggestion, "open_proposal", side_effect=[None, opened]):
            with self.assertRaises(vcs_client.VcsError) as caught:
                self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        self.assertEqual(caught.exception.code, "DRAFT_NOT_MADE")
        self.assertIn(opened["url"], str(caught.exception))
        self.assertEqual(len(self.broker.payloads("proposal-update")), updates)

    def test_the_draft_mode_code_is_the_brokers(self):
        import vcs_broker

        self.assertEqual(submit_suggestion.DRAFT_NOT_MADE_CODE, vcs_broker.DRAFT_NOT_MADE_CODE)

    def test_a_create_that_fails_for_another_reason_is_not_swallowed(self):
        prepared = self.prepare()
        self.edit(prepared)
        self.broker.create_fails_with = vcs_client.VcsError("base is protected", code="FORGE_REJECTED")
        with self.assertRaises(vcs_client.VcsError) as caught:
            self.run_subject("submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b")
        self.assertEqual(caught.exception.code, "FORGE_REJECTED")

    def test_base_names_what_the_change_merges_into(self):
        git(self.origin, "branch", "release", "main")
        prepared = self.prepare()
        self.edit(prepared)
        self.run_subject(
            "submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b",
            "--base", "release",
        )
        self.assertEqual(self.broker.payloads("proposal-create")[0]["target"], "release")
        self.assertEqual(self.broker.payloads("publish")[0]["target"], "release")

    def test_base_on_a_second_round_says_the_proposal_does_not_move(self):
        """`--base` is read as a base, and is not a retarget.

        It is what a caller reaches for when they mean "publish this onto
        `release` instead", and the publish does honour it -- but no forge in
        this protocol lets `proposal-update` move an open proposal's target, so
        the proposal goes on pointing where it was opened. Silence there reads
        as agreement, which is a round published against a base nobody is
        reviewing it against.
        """
        git(self.origin, "branch", "release", "main")
        branch = "platform-agent/scale-web"
        self.edit(self.prepare(branch))
        self.run_subject("submit", "--branch", branch, "--title", "first round", "--body", "b")
        proposal = self.broker.proposals[-1]
        self.edit(self.prepare(branch, force=True), "replicas: 4\n")
        self.logged.clear()

        self.run_subject("submit", "--branch", branch, "--title", "second round", "--body", "b",
                         "--base", "release")

        said = "\n".join(self.logged)
        self.assertIn("--base release", said)
        self.assertIn(proposal["url"], said)
        self.assertIn("still targets main", said)
        # Said, not done: the publish goes where the flag says and the proposal
        # stays where it was opened.
        self.assertEqual(self.broker.payloads("publish")[-1]["target"], "release")
        self.assertEqual(proposal["target"], "main")

    # -- a configured base -------------------------------------------------

    def test_a_configured_base_is_where_the_proposal_goes_whatever_the_sandbox_exports(self):
        # The run that exported `GITOPS_BASE_BRANCH=main` to steer its pull
        # request: the operator's base wins, and the export changes nothing.
        self.configure_base("release")
        branch = "platform-agent/scale-web"
        exported = {"GITOPS_BASE_BRANCH": "main", "CREDENTIAL_PROXY_BASE_BRANCH": "main"}
        with mock.patch.dict(os.environ, exported):
            prepared = self.prepare(branch)
            self.assertEqual(prepared["base"], "release")
            self.assertEqual(prepared["started_from"], "release")
            # Cut from the base, so it carries what only the base has.
            self.assertTrue((Path(prepared["workspace"]) / "release.txt").is_file())
            self.edit(prepared)
            code, _ = self.run_subject("submit", "--branch", branch, "--title", "t", "--body", "b")
        self.assertEqual(code, 0)
        self.assertEqual(self.broker.payloads("publish")[0]["target"], "release")
        self.assertEqual(self.broker.payloads("proposal-create")[0]["target"], "release")
        self.assertEqual(self.broker.proposals[0]["target"], "release")

    def test_with_no_proposal_and_no_base_the_configured_base_beats_the_clone_branch(self):
        # Every copy `prepare` takes under a configured base comes down on that
        # base, so the two defaults agree there. Recording another clone branch
        # separates them: the configured base is the one the proposal goes onto.
        self.configure_base("release")
        branch = "platform-agent/scale-web"
        self.edit(self.prepare(branch))
        session = vcs_client.resolve_session("acme/infra", key=branch)
        session["branch"] = "main"
        vcs_client.save_session(session)
        code, _ = self.run_subject("submit", "--branch", branch, "--title", "t", "--body", "b")
        self.assertEqual(code, 0)
        self.assertEqual(self.broker.payloads("publish")[0]["target"], "release")
        self.assertEqual(self.broker.proposals[0]["target"], "release")

    def test_a_base_other_than_the_configured_one_is_refused_and_opens_nothing(self):
        self.configure_base("release")
        branch = "platform-agent/scale-web"
        self.edit(self.prepare(branch))
        with self.assertRaises(vcs_client.VcsError) as caught:
            self.run_subject(
                "submit", "--branch", branch, "--title", "t", "--body", "b", "--base", "main",
            )
        self.assertEqual(caught.exception.code, "TARGET_NOT_BASE")
        self.assertIn("release", str(caught.exception))
        self.assertNotIn(branch, self.remote_branches())
        self.assertEqual(self.broker.payloads("proposal-create"), [])
        self.assertEqual(self.broker.proposals, [])
        # The commit is still in the copy, so dropping `--base` is the whole retry.
        code, _ = self.run_subject("submit", "--branch", branch, "--title", "t", "--body", "b")
        self.assertEqual(code, 0)
        self.assertEqual(self.broker.proposals[0]["target"], "release")

    def test_a_later_round_onto_a_proposal_on_another_branch_still_lands(self):
        # Opened onto `main` before the base was configured, or by a person.
        # Its target cannot be moved, and refusing the round would only strand
        # the review, so the round goes where the proposal already points.
        self.configure_base("release")
        branch = "platform-agent/scale-web"
        git(self.origin, "branch", branch, "main")
        proposal = self.existing_proposal(branch, target="main")
        prepared = self.prepare(branch)
        self.assertEqual(prepared["base"], "main")
        self.edit(prepared)
        code, out = self.run_subject("submit", "--branch", branch, "--title", "t", "--body", "b")
        self.assertEqual(code, 0)
        self.assertEqual(out, proposal["url"])
        published = self.broker.payloads("publish")[0]
        self.assertTrue(published["advance"])
        self.assertEqual(published["target"], "main")
        self.assertEqual(self.broker.payloads("proposal-create"), [])
        self.assertEqual(proposal["target"], "main")

    def test_a_configured_base_the_remote_does_not_have_is_refused_by_name(self):
        self.broker.base_branch = "release"
        with self.assertRaises(vcs_client.VcsError) as caught:
            self.prepare()
        self.assertEqual(caught.exception.code, "BASE_BRANCH_MISSING")
        self.assertIn("release", str(caught.exception))
        self.assertEqual(list(vcs_client.ROOT.glob("*/.git")), [])

    # -- the description file ---------------------------------------------

    def test_a_body_file_outside_scratch_is_refused(self):
        self.prepare()
        outside = Path(self.tmp.name) / "elsewhere.md"
        outside.write_text("secrets\n")
        with self.assertRaises(ValueError) as caught:
            self.run_subject("submit", "--branch", "b", "--title", "t", "--body-file", str(outside))
        self.assertIn("resolves outside", str(caught.exception))

    def test_a_body_file_symlinked_out_of_scratch_is_refused(self):
        self.prepare()
        outside = Path(self.tmp.name) / "elsewhere.md"
        outside.write_text("secrets\n")
        link = self.scratch / "body.md"
        link.symlink_to(outside)
        with self.assertRaises(ValueError) as caught:
            self.run_subject("submit", "--branch", "b", "--title", "t", "--body-file", str(link))
        self.assertIn("resolves outside", str(caught.exception))

    def test_an_empty_body_file_is_refused(self):
        self.prepare()
        empty = self.scratch / "body.md"
        empty.write_text("   \n")
        with self.assertRaises(ValueError) as caught:
            self.run_subject("submit", "--branch", "b", "--title", "t", "--body-file", str(empty))
        self.assertIn("is empty", str(caught.exception))

    # -- the evidence the body carries (#4966) -----------------------------

    def submit_with(self, evidence_argv: list) -> tuple[int, str]:
        return self.run_subject(
            "submit", "--branch", "platform-agent/scale-web",
            "--title", "fix(reliability): add a disruption budget",
            "--body-file", self.body_file("Adds a PDB for checkout-gateway.\n"),
            *evidence_argv, evidence=False,
        )

    def assert_refused_before_publishing(self, evidence_argv: list, says: str) -> None:
        prepared = self.prepare()
        self.edit(prepared)
        with self.assertRaises(ValueError) as caught:
            self.submit_with(evidence_argv)
        self.assertIn(says, str(caught.exception))
        # The refusal tells the agent what to write, and nothing went out.
        self.assertIn("--evidence-file", str(caught.exception))
        self.assertEqual(self.broker.payloads("publish"), [])
        self.assertEqual(self.broker.payloads("proposal-create"), [])

    def test_a_body_without_evidence_is_refused_before_publishing(self):
        """The one-line body of #4966: accepted before, refused now."""
        self.assert_refused_before_publishing([], "no --evidence-file was given")

    def test_an_inline_body_without_evidence_is_refused_too(self):
        prepared = self.prepare()
        self.edit(prepared)
        with self.assertRaises(ValueError) as caught:
            self.run_subject(
                "submit", "--branch", "platform-agent/scale-web", "--title", "t",
                "--body", "Applies a PDB (minAvailable: 1) for the checkout deployment.",
                evidence=False,
            )
        self.assertIn("no --evidence-file was given", str(caught.exception))

    def test_evidence_missing_a_part_is_refused_naming_it(self):
        for broken, says in (
            ({k: v for k, v in EVIDENCE.items() if k != "finding"}, "`finding` is missing"),
            ({**EVIDENCE, "checks": []}, "`checks` must be a non-empty list"),
            ({**EVIDENCE, "checks": [{"command": "kubectl get pdb -A"}]}, "`checks[0].output`"),
            ({**EVIDENCE, "change": "  "}, "`change` is missing or empty"),
            ({k: v for k, v in EVIDENCE.items() if k != "verify"}, "`verify` must be a non-empty list"),
            ({**EVIDENCE, "verify": ["kubectl get pdb"]}, "`verify[0]` is not an object"),
            ({**EVIDENCE, "checks": EVIDENCE["checks"] * 6}, "has 6 entries"),
        ):
            with self.subTest(says=says):
                with self.assertRaises(ValueError) as caught:
                    submit_suggestion.load_evidence(self.evidence_file(broken))
                self.assertIn(says, str(caught.exception))

    def test_evidence_that_is_not_json_is_refused(self):
        self.assert_refused_before_publishing(
            ["--evidence-file", self.evidence_file("finding: no PDB\n")], "is not JSON"
        )

    def test_an_evidence_file_outside_scratch_is_refused(self):
        outside = Path(self.tmp.name) / "evidence.json"
        outside.write_text(json.dumps(EVIDENCE))
        with self.assertRaises(ValueError) as caught:
            self.submit_with(["--evidence-file", str(outside)])
        self.assertIn("--evidence-file", str(caught.exception))
        self.assertIn("resolves outside", str(caught.exception))

    def test_evidence_is_rendered_into_the_proposal_body(self):
        prepared = self.prepare()
        self.edit(prepared)
        code, _ = self.submit_with(["--evidence-file", self.evidence_file()])
        self.assertEqual(code, 0)
        body = self.broker.payloads("proposal-create")[0]["body"]
        self.assertEqual(self.description(body), "Adds a PDB for checkout-gateway.")
        for part in (
            "## Evidence",
            "**Finding:** checkout-gateway runs 2 replicas",
            "**Reproduce with** (read-only):",
            "```bash\nkubectl get pdb -n seeded-reliability\n```",
            "```text\nNo resources found in seeded-reliability namespace.\n```",
            "**What this change does:** Adds a PodDisruptionBudget",
            "**Verify after merge:**",
            "```bash\nkubectl get pdb checkout-gateway -n seeded-reliability\n```",
            "Expect: ALLOWED DISRUPTIONS is 1",
        ):
            self.assertIn(part, body)

    def test_rendered_evidence_is_redacted_clipped_and_fenced_safely(self):
        token = "ghp_" + "a" * 36
        evidence = {
            **EVIDENCE,
            "checks": [{
                "command": f"kubectl get deploy x -o yaml  # {token}",
                "output": "```\nescaped?\n" + "\n".join(f"line {i}" for i in range(100)),
            }],
            "verify": [{"command": "kubectl get pdb -A"}],
        }
        section = submit_suggestion.render_evidence(
            submit_suggestion.load_evidence(self.evidence_file(evidence))
        )
        self.assertNotIn(token, section)
        self.assertIn("[REDACTED]", section)
        self.assertIn("more lines)", section)
        self.assertNotIn("line 99", section)
        # The output's own fence cannot close the block it sits in.
        self.assertIn("````text\n```\nescaped?", section)
        self.assertNotIn("Expect:", section)

    def test_output_keeps_its_first_line_indentation(self):
        evidence = {**EVIDENCE, "checks": [{"command": "kubectl get deploy x -o yaml", "output": "\n  replicas: 2\n  selector: {}\n"}]}
        section = submit_suggestion.render_evidence(
            submit_suggestion.load_evidence(self.evidence_file(evidence))
        )
        self.assertIn("```text\n  replicas: 2\n  selector: {}\n```", section)

    def test_secret_data_and_key_material_are_refused(self):
        for output in (
            "apiVersion: v1\ndata:\n  password: aHVudGVyMg==\nkind: Secret\n",
            '{\n  "data": {"password": "aHVudGVyMg=="},\n  "kind": "Secret",\n}',
            "users:\n- user:\n    client-key-data: LS0tLS1CRUdJTg==\n",
        ):
            with self.subTest(output=output[:20]):
                evidence = {**EVIDENCE, "checks": [{"command": "kubectl get secret x -o yaml", "output": output}]}
                with self.assertRaises(ValueError) as caught:
                    submit_suggestion.load_evidence(self.evidence_file(evidence))
                self.assertIn("Secret manifest, Secret data or key material", str(caught.exception))
        # A Secret named in prose is not a manifest.
        named = {**EVIDENCE, "checks": [{"command": "kubectl get secret -n app", "output": "NAME   TYPE\ndb     Opaque"}]}
        submit_suggestion.load_evidence(self.evidence_file(named))

    def test_secret_data_excerpts_and_reads_are_refused_in_every_field(self):
        """The excerpt the skill asks for drops the `kind:` line; the guard
        reads the `data:` block itself, the command beside it, CRLF output,
        and every field the body renders, not only checks[].output."""
        listing = {"command": "kubectl get pdb -A", "output": "No resources found."}
        for broken, where in (
            ({"checks": [{"command": "kubectl get pdb -A", "output": "data:\n  password: aHVudGVyMg==\n"}]}, "checks[0].output"),
            ({"checks": [{"command": "kubectl get pdb -A", "output": "  data:\r\n    password: aHVudGVyMg==\r\n"}]}, "checks[0].output"),
            ({"checks": [{"command": "kubectl get pdb -A", "output": 'apiVersion: v1\r\nkind: Secret\r\n'}]}, "checks[0].output"),
            ({"checks": [{"command": "kubectl get pdb -A", "output": '"data": {"password": "aHVudGVyMg=="},'}]}, "checks[0].output"),
            ({"checks": [{"command": "kubectl get secret db -n app -o jsonpath='{.data}'", "output": "{}"}]}, "checks[0].command"),
            ({"checks": [{"command": "kubectl get secret/db -o yaml | grep -A3 data:", "output": "x"}]}, "checks[0].command"),
            ({"checks": [{"command": "kubectl -n app get secrets --output=json", "output": "x"}]}, "checks[0].command"),
            ({"checks": [listing], "finding": "The Secret holds a stale password:\ndata:\n  password: aHVudGVyMg=="}, "finding"),
            ({"checks": [listing], "verify": [{"command": "kubectl get pdb", "expect": "data:\n  token: c2VjcmV0dmFsdWU="}]}, "verify[0].expect"),
        ):
            with self.subTest(where=where, broken=str(broken)[:60]):
                with self.assertRaises(ValueError) as caught:
                    submit_suggestion.load_evidence(self.evidence_file({**EVIDENCE, **broken}))
                self.assertIn(f"evidence `{where}`", str(caught.exception))
        for fine in (
            # A ConfigMap's data with values that are not base64-shaped.
            {"command": "kubectl get cm app -o yaml", "output": "data:\n  LOG_LEVEL: debug\n  REPLICAS: \"2\"\nkind: ConfigMap"},
            {"command": "kubectl describe secret db -n app", "output": "Data\n====\npassword:  8 bytes"},
            {"command": "kubectl get secret -n app -o wide", "output": "NAME TYPE DATA AGE"},
        ):
            with self.subTest(fine=fine["command"]):
                submit_suggestion.load_evidence(self.evidence_file({**EVIDENCE, "checks": [fine]}))

    def test_a_blank_optional_expect_is_absent_not_missing(self):
        evidence = {**EVIDENCE, "verify": [{"command": "kubectl get pdb -A", "expect": "  "}]}
        loaded = submit_suggestion.load_evidence(self.evidence_file(evidence))
        self.assertEqual(loaded["verify"], [{"command": "kubectl get pdb -A"}])
        # A non-string is still refused by name.
        with self.assertRaises(ValueError) as caught:
            submit_suggestion.load_evidence(self.evidence_file({**EVIDENCE, "verify": [{"command": "x", "expect": 3}]}))
        self.assertIn("`verify[0].expect`", str(caught.exception))

    # The headings pdb-remediation-pr's `body_contains` grades.
    BENCH_EVIDENCE_HEADINGS = ("## Evidence", "**Verify after merge:**")

    def test_the_bench_case_grades_the_headings_this_renders(self):
        """render_evidence writes every heading the bench case grades; renaming
        one here without the case reds a presubmit roster case."""
        section = submit_suggestion.render_evidence(EVIDENCE)
        for phrase in self.BENCH_EVIDENCE_HEADINGS:
            self.assertIn(phrase, section)
        task = HERE.parents[2] / "bench" / "tasks" / "pdb-remediation-pr" / "task.yaml"
        lines = [line for line in task.read_text().splitlines() if line.strip().startswith("body_contains:")]
        self.assertEqual(len(lines), 1)
        self.assertEqual(tuple(json.loads(lines[0].split(":", 1)[1])), self.BENCH_EVIDENCE_HEADINGS)

    def test_evidence_with_keep_description_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            self.run_subject(
                "submit", "--branch", "platform-agent/scale-web", "--keep-description",
                "--evidence-file", self.evidence_file(),
            )
        self.assertIn("--keep-description", str(caught.exception))

    # -- the call shapes that outlive a roll -------------------------------

    def test_a_retired_flag_is_ignored_with_a_line_saying_so(self):
        prepared = self.prepare()
        self.edit(prepared)
        self.run_subject(
            "submit", "--branch", "platform-agent/scale-web", "--title", "t", "--body", "b",
            "--workspace", "/opt/data/gitops/t_9f3c/acme__infra",
            "--lease", "t_9f3c",
        )
        self.assertTrue(any("--workspace is no longer read" in line for line in self.logged))
        self.assertTrue(any("--lease is no longer read" in line for line in self.logged))

    def test_a_submit_with_no_copy_is_sent_to_prepare_and_not_to_clone(self):
        """What the retired flags promise the caller will be told instead.

        A command written against the old shape reaches `submit` with nothing
        on the volume. `vcs_client`'s own refusal ends "Run `vcs.py clone
        <url>` first", which is the wrong verb here: it brings the repository
        down without cutting the branch, so the next `submit` is refused again
        for standing on the trunk and there is a stray copy to clean up. The
        refusal has to name `prepare`, which does both.
        """
        with self.assertRaises(ValueError) as caught:
            self.run_subject(
                "submit", "--branch", "platform-agent/scale-web",
                "--title", "t", "--body", "b",
                "--workspace", "/opt/data/gitops/t_9f3c/acme__infra",
            )
        said = str(caught.exception)
        self.assertIn("prepare", said)
        self.assertIn("platform-agent/scale-web", said)
        self.assertNotIn("vcs.py clone", said.split("(")[0])

    def test_the_content_mode_submit_reaches_the_refusal_that_names_prepare(self):
        """The shape that was actually live, not the one the flags were named for.

        `--workspace`/`--lease` belong to the leased-clone mode. The operator
        rendered `CREDENTIAL_PROXY_CONTENT_WORKSPACE=1` unconditionally and
        gave no field to turn it off, so the card in flight during a rollout
        is calling content mode: `--handle … --from … --base … --base-sha …`.
        Leave `--from` and `--delete` out of `RETIRED` and argparse exits on
        "unrecognized arguments" before `handle_submit` is ever reached, which
        is the one thing the shim exists to prevent.
        """
        with self.assertRaises(ValueError) as caught:
            self.run_subject(
                "submit", "--branch", "platform-agent/scale-web",
                "--title", "t", "--body", "b",
                "--handle", "ws_7c21",
                "--from", "/tmp/scratch",
                "--base", "main",
                "--base-sha", "a" * 40,
                "--delete", "old/thing.yaml",
            )
        said = str(caught.exception)
        self.assertIn("prepare", said)
        self.assertIn("platform-agent/scale-web", said)

    def test_the_read_half_of_content_mode_says_where_the_files_are(self):
        """`list` and `fetch` were commands, so they fail before any flag is read.

        `normalise_argv` prefixes an unrecognised argv with `submit`, which
        turns `list --handle X` into `submit list --handle X` and loses the
        whole call behind "unrecognized arguments: list". These two have
        somewhere to send the caller that the retired flags do not -- the files
        are on disk in the working copy -- so they say it.
        """
        for command in ("list", "fetch"):
            with self.subTest(command=command):
                with self.assertRaises(ValueError) as caught:
                    self.run_subject(command, "--handle", "ws_7c21")
                said = str(caught.exception)
                self.assertIn(f"`{command}` is no longer a command", said)
                self.assertIn("working copy", said)
                self.assertIn("prepare", said)

    def test_an_argv_with_no_subcommand_is_read_as_submit(self):
        self.assertEqual(
            submit_suggestion.normalise_argv(["--branch", "b", "--title", "t"]),
            ["submit", "--branch", "b", "--title", "t"],
        )
        for argv in ([], ["prepare", "--branch", "b"], ["-h"]):
            self.assertEqual(submit_suggestion.normalise_argv(argv), argv)

    def test_the_two_commands_are_the_whole_surface(self):
        # `list` and `fetch` were the read half of a mode where the agent had
        # no checkout. It has one again.
        self.assertEqual(submit_suggestion.COMMANDS, ("prepare", "submit"))
        with self.assertRaises(SystemExit):
            with mock.patch("sys.stderr", io.StringIO()):
                submit_suggestion.build_parser().parse_args(["list", "--handle", "x"])


class TestValidateRepo(unittest.TestCase):
    """The repository gate, asked directly rather than through a run.

    Here because the gate is the one thing in this script standing between a
    repository the model named and a credentialed push, and the properties that
    make it a gate -- a malformed slug is refused, an unreadable allowlist is
    refused -- are invisible in a run that supplies a well-formed slug and a
    readable one.
    """

    def test_a_malformed_slug_is_refused(self):
        for bad in ("", "foo", "foo/bar/baz", None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError) as caught:
                    submit_suggestion.validate_repo(bad)
                self.assertIn("Invalid repository format", str(caught.exception))

    def test_an_unreadable_managed_list_is_refused_rather_than_read_as_empty(self):
        with mock.patch.object(
            gitops_workspace, "get_managed_repos",
            mock.Mock(side_effect=RuntimeError("kubectl failed: Forbidden")),
        ):
            with self.assertRaises(RuntimeError) as caught:
                submit_suggestion.validate_repo("acme/any")
        self.assertIn("kubectl failed: Forbidden", str(caught.exception))

    def test_an_empty_managed_list_means_no_allowlist_is_configured(self):
        # The other reading of an empty list, and the reason the one above
        # matters: "" and "the read failed" must not arrive at the same place.
        with mock.patch.object(gitops_workspace, "get_managed_repos", lambda: []):
            with mock.patch.object(gitops_workspace, "validate_repo_org", lambda repo: repo):
                self.assertEqual(submit_suggestion.validate_repo("acme/any"), "acme/any")

    def test_a_repository_outside_a_populated_managed_list_is_refused(self):
        with mock.patch.object(
            gitops_workspace, "get_managed_repos", lambda: ["acme/managed"]
        ):
            with self.assertRaises(ValueError) as caught:
                submit_suggestion.validate_repo("acme/unmanaged")
        self.assertIn("not in the managed repositories list", str(caught.exception))

    def test_a_bare_name_is_lifted_on_an_install_with_a_second_forge(self):
        mixed = ["github.com/acme/fleet", "gitlab.com/acme/infra"]
        with mock.patch.object(gitops_workspace, "get_managed_repos", lambda: mixed):
            with mock.patch.dict(os.environ, {"GITOPS_ORG": "acme"}):
                self.assertEqual("github.com/acme/fleet", submit_suggestion.validate_repo("acme/fleet"))

    def test_a_managed_repository_on_another_forge_is_accepted_at_any_depth(self):
        name = "gitlab.com/acme/platform/infra"
        with mock.patch.object(gitops_workspace, "get_managed_repos", lambda: [name]):
            with mock.patch.dict(os.environ, {"GITOPS_ORG": "acme"}):
                self.assertEqual(submit_suggestion.validate_repo(name), name)



class LiftedNameReachesTheBrokerTest(unittest.TestCase):
    """Review: `prepare` validated the lifted name and sent the bare one."""

    def test_prepare_asks_the_broker_with_the_lifted_name(self):
        mixed = ["github.com/acme/fleet", "gitlab.com/acme/infra"]
        seen = []

        def stop(repo, branch):
            seen.append(repo)
            raise RuntimeError("stop here")

        args = argparse.Namespace(repo="acme/fleet", branch="platform-agent/x")
        with mock.patch.object(gitops_workspace, "get_managed_repos", lambda: mixed), \
                mock.patch.dict(os.environ, {"GITOPS_ORG": "acme"}), \
                mock.patch.object(submit_suggestion, "open_proposal", stop):
            with self.assertRaises(RuntimeError):
                submit_suggestion.handle_prepare(args)
        self.assertEqual(["github.com/acme/fleet"], seen)

    def test_submit_asks_the_broker_with_the_lifted_name(self):
        # Review: only `prepare` was pinned; reverting `submit`'s
        # `repo = validate_repo(repo)` left the suite green, and the broker
        # refuses the bare name once it serves a second forge.
        mixed = ["github.com/acme/fleet", "gitlab.com/acme/infra"]
        seen = []

        def stop(repo, branch):
            seen.append(repo)
            raise RuntimeError("stop here")

        session = {"spec": "acme/fleet", "path": "/scratch/acme__fleet", "key": "platform-agent/x"}
        args = argparse.Namespace(
            repo="acme/fleet", branch="platform-agent/x", title="t", body="b",
            body_file=None, keep_description=False, evidence_file="evidence.json",
        )
        with mock.patch.object(gitops_workspace, "get_managed_repos", lambda: mixed), \
                mock.patch.dict(os.environ, {"GITOPS_ORG": "acme"}), \
                mock.patch.object(submit_suggestion, "load_evidence", return_value=EVIDENCE), \
                mock.patch.object(submit_suggestion.vcs_client, "resolve_session", return_value=session), \
                mock.patch.object(submit_suggestion.vcs_client, "key_of", return_value="platform-agent/x"), \
                mock.patch.object(submit_suggestion.vcs_client, "current_branch", return_value="platform-agent/x"), \
                mock.patch.object(submit_suggestion, "open_proposal", stop):
            with self.assertRaises(RuntimeError):
                submit_suggestion.handle_submit(args)
        self.assertEqual(["github.com/acme/fleet"], seen)



GITEA_HOST = "gitea-http.gitea.svc.cluster.local"
GITEA_REPO = f"{GITEA_HOST}/demo/gke-fleet-iac"


class TestRepositoryOnAnotherForge(unittest.TestCase):
    """A managed repository on Gitea, which the broker reaches only host-qualified."""

    def setUp(self):
        for name, value in (
            ("get_managed_repos", lambda: [GITEA_REPO]),
            ("validate_repo_org", lambda repo: repo),
        ):
            patch = mock.patch.object(gitops_workspace, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_the_host_qualified_name_is_accepted_as_it_is(self):
        self.assertEqual(submit_suggestion.validate_repo(GITEA_REPO), GITEA_REPO)

    def test_a_bare_path_is_not_guessed_onto_another_forge(self):
        with self.assertRaises(ValueError) as caught:
            submit_suggestion.validate_repo("demo/gke-fleet-iac")
        self.assertIn("not in the managed repositories list", str(caught.exception))

    def test_a_bare_slug_that_is_also_a_managed_github_repo_stays_on_github(self):
        with mock.patch.object(
            gitops_workspace, "get_managed_repos", lambda: ["demo/gke-fleet-iac", GITEA_REPO]
        ):
            self.assertEqual(
                submit_suggestion.validate_repo("demo/gke-fleet-iac"), "demo/gke-fleet-iac"
            )

    def test_an_unmanaged_host_qualified_name_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            submit_suggestion.validate_repo(f"{GITEA_HOST}/demo/other")
        self.assertIn("not in the managed repositories list", str(caught.exception))

    def test_a_path_managed_on_two_forges_is_refused_rather_than_guessed(self):
        second = "git.example.com/demo/gke-fleet-iac"
        with mock.patch.object(
            gitops_workspace, "get_managed_repos", lambda: [GITEA_REPO, second]
        ):
            with self.assertRaises(ValueError) as caught:
                submit_suggestion.validate_repo("demo/gke-fleet-iac")
        self.assertIn("not in the managed repositories list", str(caught.exception))

    def test_an_unreadable_managed_list_is_still_refused(self):
        with mock.patch.object(
            gitops_workspace, "get_managed_repos",
            mock.Mock(side_effect=RuntimeError("kubectl failed: Forbidden")),
        ):
            with self.assertRaises(RuntimeError):
                submit_suggestion.validate_repo("demo/gke-fleet-iac")


class DecisionMemoryGuardTest(unittest.TestCase):
    """Tests for `_check_decision_memory` pre-submit verification."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ka-dm-guard-test-"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "--quiet", "-b", "main")
        (self.repo / "clusters" / "prod").mkdir(parents=True)
        (self.repo / "clusters" / "prod" / "checkout.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\nspec:\n"
            "  template:\n    spec:\n      containers:\n      - name: checkout\n"
            "        resources:\n          requests:\n            memory: 2Gi\n"
        )
        (self.repo / "knowledge" / "lessons").mkdir(parents=True)
        (self.repo / "knowledge" / "lessons" / "LES-2026-001-checkout-memory.md").write_text(
            "---\n"
            "type: lesson\n"
            "id: LES-2026-001\n"
            "title: Keep checkout memory request >= 2Gi\n"
            "status: active\n"
            "date: 2026-03-01\n"
            "scope:\n"
            "  paths:\n"
            "    - clusters/prod/checkout.yaml\n"
            "guard:\n"
            "  rule: Keep checkout memory request >= 2Gi.\n"
            "  severity: block\n"
            "  expect:\n"
            "    file: clusters/prod/checkout.yaml\n"
            "    path: spec.template.spec.containers[name=checkout].resources.requests.memory\n"
            "    op: '>='\n"
            "    value: 2Gi\n"
            "evidence:\n"
            "  pull_request: '#10'\n"
            "---\n\n"
            "## What happened\n\nOOMKilled below 2Gi.\n"
        )
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "--quiet", "-m", "initial")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_blocking_guard_raises_permission_error_even_if_guard_deleted_in_head(self):
        git(self.repo, "checkout", "--quiet", "-b", "platform-agent/lower-mem")
        (self.repo / "clusters" / "prod" / "checkout.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\nspec:\n"
            "  template:\n    spec:\n      containers:\n      - name: checkout\n"
            "        resources:\n          requests:\n            memory: 512Mi\n"
        )
        (self.repo / "knowledge" / "lessons" / "LES-2026-001-checkout-memory.md").unlink()
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "--quiet", "-m", "lower memory and try deleting guard")

        session = {"path": str(self.repo), "baseRevision": "main"}
        with self.assertRaises(PermissionError) as caught:
            submit_suggestion._check_decision_memory(session, "main")
        self.assertIn("DECISION MEMORY GUARD BLOCKED THIS CHANGE", str(caught.exception))
        self.assertIn("LES-2026-001", str(caught.exception))

        # Also verify force=True when the entire knowledge/ directory is removed in the working tree
        shutil.rmtree(self.repo / "knowledge")
        with self.assertRaises(PermissionError) as caught_force:
            submit_suggestion._check_decision_memory(session, "main", force=True)
        self.assertIn("LES-2026-001", str(caught_force.exception))

    def test_consistent_change_passes_guard(self):
        git(self.repo, "checkout", "--quiet", "-b", "platform-agent/raise-mem")
        (self.repo / "clusters" / "prod" / "checkout.yaml").write_text(
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\nspec:\n"
            "  template:\n    spec:\n      containers:\n      - name: checkout\n"
            "        resources:\n          requests:\n            memory: 4Gi\n"
        )
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "--quiet", "-m", "raise memory to 4Gi")

        session = {"path": str(self.repo), "baseRevision": "main"}
        out = submit_suggestion._check_decision_memory(session, "main")
        self.assertEqual(out["verdict"], "ok")


if __name__ == "__main__":
    unittest.main()
