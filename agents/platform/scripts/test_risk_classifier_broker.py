"""End-to-end broker, bare-git, and autonomy-dial integration tests for PR risk classification."""

from __future__ import annotations

import base64
import concurrent.futures
import contextlib
import io
import itertools
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import automerge_eligibility
import forge_budget
import risk_classifier
import vcs_broker
from providers import NoCredential
from providers.base import BROKER_VERBS, LIBRARY_VERBS
from providers.errors import UNAVAILABLE, forge_error
from workspace_paths import WorkspaceError

DEPLOY_V1 = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: web
  namespace: shop
spec:
  replicas: 3
  selector:
    matchLabels:
      app: web
  template:
    metadata:
      labels:
        app: web
    spec:
      containers:
        - name: app
          image: gcr.io/acme/web:v1.0.0
          resources:
            requests:
              cpu: "100m"
              memory: "128Mi"
"""

NEW_DEPLOY = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: worker
  namespace: shop
spec:
  replicas: 2
  selector:
    matchLabels:
      app: worker
  template:
    metadata:
      labels:
        app: worker
    spec:
      containers:
        - name: worker
          image: gcr.io/acme/worker:v1.0.0
"""

AUTOMATION_LOW_TEST_MEDIUM_DEV = """\
version: 1
automerge:
  allow:
    - max_risk: low
      environments: [test]
    - max_risk: medium
      environments: [dev]
  deny:
    - fix: "*"
      environments: [prod]
"""


class _FakeForge:
    """Minimal in-memory forge backed by a real local bare git remote."""

    name = "github"
    hosts = ("github.com",)
    labels = True
    commit_statuses = True
    text_sets_labels = False
    credential = NoCredential()
    verbs = frozenset(
        {"proposal-view", "proposal-list", "proposal-commits", "proposal-create", "proposal-update", "label-ensure"}
    )

    def __init__(self, remote_url: str, viewer: str = "kube-agents-bot") -> None:
        self._url = remote_url
        self._viewer = viewer
        self.proposals: dict[int, dict[str, Any]] = {}
        self.commits: dict[int, list[dict[str, Any]]] = {}
        self.ensured_labels: list[str] = []
        self.label_adds: list[tuple[int, list[str]]] = []
        self.label_removes: list[tuple[int, list[str]]] = []
        self.statuses: dict[tuple[str, str], tuple[str, str]] = {}
        self.status_calls: list[dict[str, Any]] = []
        self.fail_status_contexts: set[str] = set()
        self.status_reads: list[tuple[str, str]] = []
        self.fail_status_reads = False
        self.on_label_add: Any = None

    def clone_url(self, repo: str) -> str:
        return self._url

    def whoami(self, api: Any) -> str:
        return self._viewer

    def refuse_labels(self, verb: str, payload: dict[str, Any]) -> None:
        return None

    def proposal_view(self, api: Any, repo: str, payload: dict[str, Any]) -> dict[str, Any]:
        num = int(payload["number"])
        p = dict(self.proposals[num])
        p["labels"] = list(p.get("labels") or [])
        out: dict[str, Any] = {"proposal": p}
        if payload.get("diff"):
            if "_diff" in p:
                out["diff"] = p["_diff"]
            else:
                target = str(p.get("target") or "main")
                src_rev = str(p.get("sourceRevision") or "")
                remote_dir = self._url[len("file://") :] if self._url.startswith("file://") else self._url
                proc = subprocess.run(
                    ["git", "--git-dir=.", "diff", f"refs/heads/{target}...{src_rev}"],
                    cwd=remote_dir,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                out["diff"] = proc.stdout if proc.returncode == 0 else ""
        return out

    def proposal_commits(self, api: Any, repo: str, payload: dict[str, Any]) -> dict[str, Any]:
        num = int(payload["number"])
        if num in self.commits:
            return {"commits": list(self.commits[num])}
        p = self.proposals[num]
        return {"commits": [{"sha": p.get("sourceRevision") or "a" * 40}]}

    def proposal_list(self, api: Any, repo: str, payload: dict[str, Any]) -> dict[str, Any]:
        src = payload.get("source")
        state = payload.get("state")
        out = []
        for p in self.proposals.values():
            if src and p.get("source") != src:
                continue
            if state and state != "all" and p.get("state") != state:
                continue
            cp = dict(p)
            cp["labels"] = list(cp.get("labels") or [])
            out.append(cp)
        return {"proposals": out}

    def proposal_create(self, api: Any, repo: str, payload: dict[str, Any]) -> dict[str, Any]:
        num = max(self.proposals.keys(), default=0) + 1
        # Resolve current source branch tip from remote
        sha = subprocess.check_output(
            ["git", "--git-dir=.", "rev-parse", f"refs/heads/{payload['source']}"],
            cwd=self._url,
            text=True,
        ).strip()
        prop = {
            "number": num,
            "state": "open",
            "author": self._viewer,
            "source": payload["source"],
            "sourceRepo": repo,
            "sourceRevision": sha,
            "target": payload["target"],
            "labels": [],
            "url": f"https://github.com/{repo}/pull/{num}",
            "title": payload.get("title", "test"),
        }
        self.proposals[num] = prop
        return {"proposal": dict(prop)}

    def label_ensure(self, api: Any, repo: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.ensured_labels.append(str(payload["name"]))
        return {"label": payload["name"]}

    def proposal_update(self, api: Any, repo: str, payload: dict[str, Any]) -> dict[str, Any]:
        num = int(payload["number"])
        prop = self.proposals[num]
        labels = list(prop.get("labels") or [])
        if payload.get("labelsAdd"):
            add = list(payload["labelsAdd"])
            self.label_adds.append((num, add))
            for lbl in add:
                if lbl not in labels:
                    labels.append(lbl)
            prop["labels"] = labels
            if self.on_label_add is not None:
                self.on_label_add(prop)
        if payload.get("target") is not None:
            prop["target"] = payload["target"]
        if payload.get("labelsRemove"):
            rem = list(payload["labelsRemove"])
            self.label_removes.append((num, rem))
            prop["labels"] = [lbl for lbl in labels if lbl not in rem]
        return {"proposal": dict(prop)}

    def commit_status_set(self, api: Any, repo: str, payload: dict[str, Any]) -> dict[str, Any]:
        ctx = str(payload["context"])
        if ctx in self.fail_status_contexts:
            raise RuntimeError(f"simulated status failure on {ctx}")
        rev = str(payload["revision"])
        state = str(payload["state"])
        desc = str(payload.get("description") or "")
        self.statuses[(rev, ctx)] = (state, desc)
        self.status_calls.append({"revision": rev, "state": state, "context": ctx, "description": desc})
        return {"status": {"revision": rev, "state": state, "context": ctx, "description": desc}}

    def commit_status_get(self, api: Any, repo: str, payload: dict[str, Any]) -> dict[str, Any]:
        rev, ctx = str(payload["revision"]), str(payload["context"])
        self.status_reads.append((rev, ctx))
        if self.fail_status_reads:
            raise RuntimeError(f"simulated status read failure on {ctx}")
        found = self.statuses.get((rev, ctx))
        if found is None:
            return {"status": None}
        return {"status": {"revision": rev, "state": found[0], "context": ctx, "description": found[1]}}


_HERMETIC_GIT_ENV = {
    "GIT_AUTHOR_NAME": "Bot",
    "GIT_AUTHOR_EMAIL": "bot@example.com",
    "GIT_COMMITTER_NAME": "Bot",
    "GIT_COMMITTER_EMAIL": "bot@example.com",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "safe.bareRepository",
    "GIT_CONFIG_VALUE_0": "explicit",
    "KUBEAGENTS_AUTOMERGE_MAX_RISK": "medium",
}

_SCRUBBED_BROKER_ENV_KEYS = (
    "CREDENTIAL_PROXY_SCOPE_FILE",
    "CREDENTIAL_PROXY_HOLD_FILE",
    "GKE_PROJECT_ID",
    "KUBEAGENTS_AUTOMERGE_MAX_RISK",
    "KUBEAGENTS_AUTONOMY_LEVEL",
)


def _local_git_runner(argv: list[str], cwd: Path, check: bool = True, config: tuple = (), **kw) -> subprocess.CompletedProcess:
    flags = [flag for key, value in config for flag in ("-c", f"{key}={value}")]
    cmd = [argv[0], *flags, *argv[1:]] if flags else argv
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, check=check)


class RiskBrokerIntegrationTests(unittest.TestCase):
    """End-to-end broker tests backed by a real local bare git remote."""

    def setUp(self) -> None:
        clean_env = {k: v for k, v in os.environ.items() if k not in _SCRUBBED_BROKER_ENV_KEYS}
        clean_env.update(_HERMETIC_GIT_ENV)
        self._env_patch = mock.patch.dict(os.environ, clean_env, clear=True)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

        self._tmp = tempfile.TemporaryDirectory(prefix="risk-broker-test-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.remote = self.root / "remote.git"
        self.work = self.root / "work"
        self.scratch = self.root / "scratch"
        self.remote.mkdir()
        self.work.mkdir()
        self.scratch.mkdir()

        subprocess.run(["git", "init", "--bare", "-q", str(self.remote)], check=True)
        subprocess.run(["git", "--git-dir=.", "symbolic-ref", "HEAD", "refs/heads/main"], cwd=self.remote, check=True)
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.work, check=True)
        subprocess.run(["git", "config", "user.email", "bot@example.com"], cwd=self.work, check=True)
        subprocess.run(["git", "config", "user.name", "Bot"], cwd=self.work, check=True)
        subprocess.run(["git", "remote", "add", "origin", str(self.remote)], cwd=self.work, check=True)

        (self.work / ".kube-agents").mkdir()
        (self.work / ".kube-agents" / "automation.yaml").write_text(AUTOMATION_LOW_TEST_MEDIUM_DEV, encoding="utf-8")
        (self.work / "clusters" / "dev-c1").mkdir(parents=True)
        (self.work / "clusters" / "dev-c1" / "web.yaml").write_text(DEPLOY_V1, encoding="utf-8")
        (self.work / "clusters" / "test-c1").mkdir(parents=True)
        (self.work / "clusters" / "test-c1" / "web.yaml").write_text(DEPLOY_V1, encoding="utf-8")
        (self.work / "clusters" / "staging-c1").mkdir(parents=True)
        (self.work / "clusters" / "staging-c1" / "web.yaml").write_text(DEPLOY_V1, encoding="utf-8")
        (self.work / "clusters" / "prod-c1").mkdir(parents=True)
        (self.work / "clusters" / "prod-c1" / "web.yaml").write_text(DEPLOY_V1, encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.work, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=self.work, check=True)
        subprocess.run(["git", "push", "-q", "-u", "origin", "main"], cwd=self.work, check=True)
        self.main_sha = self._rev("HEAD")

        self.forge = _FakeForge(str(self.remote))
        self.reconcilers_by_context: dict[str, dict[str, Any]] = {}
        self.clusters_list = [
            {
                "name": "dev-c1",
                "location": "us-east4",
                "selfLink": "https://container.googleapis.com/v1/projects/my-gcp-project/locations/us-east4/clusters/dev-c1",
                "resourceLabels": {"environment": "dev"},
            },
            {
                "name": "test-c1",
                "location": "us-east4",
                "selfLink": "https://container.googleapis.com/v1/projects/my-gcp-project/locations/us-east4/clusters/test-c1",
                "resourceLabels": {"environment": "test"},
            },
            {
                "name": "staging-c1",
                "location": "us-east4",
                "selfLink": "https://container.googleapis.com/v1/projects/my-gcp-project/locations/us-east4/clusters/staging-c1",
                "resourceLabels": {"environment": "staging"},
            },
            {
                "name": "prod-c1",
                "location": "us-east4",
                "selfLink": "https://container.googleapis.com/v1/projects/my-gcp-project/locations/us-east4/clusters/prod-c1",
                "resourceLabels": {"environment": "prod"},
            },
        ]

    def tearDown(self) -> None:
        pass

    def _rev(self, ref: str) -> str:
        return subprocess.check_output(["git", "rev-parse", ref], cwd=self.work, text=True).strip()

    def _risk_label(self, broker: vcs_broker.VcsBroker, number: int, **extra: Any) -> dict[str, Any]:
        req: dict[str, Any] = {"repository": "acme/infra", "number": number}
        if "expected_head_sha" not in extra:
            req["expected_head_sha"] = self.forge.proposals[number]["sourceRevision"]
        req.update(extra)
        return broker.proposal_risk_label(req)

    def _push_branch(self, branch: str, edits: dict[str, str | None], *, base: str = "main") -> str:
        subprocess.run(["git", "checkout", "-q", "-B", branch, base], cwd=self.work, check=True)
        for rel, content in edits.items():
            target = self.work / rel
            if content is None:
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=self.work, check=True)
        subprocess.run(["git", "commit", "-q", "-m", f"change on {branch}"], cwd=self.work, check=True)
        subprocess.run(["git", "push", "-q", "-f", "origin", branch], cwd=self.work, check=True)
        sha = self._rev("HEAD")
        subprocess.run(["git", "checkout", "-q", "main"], cwd=self.work, check=True)
        return sha

    def _cluster_read(self, argv: list[str], context: str) -> tuple[int, str, str]:
        if argv and argv[0] == "kubectl" and len(argv) >= 3 and argv[1] == "get":
            resource = argv[2]
            cluster_map = self.reconcilers_by_context.get(context)
            if cluster_map is None:
                return 0, json.dumps({"items": []}), ""
            entry = cluster_map.get(resource)
            if isinstance(entry, tuple):
                return entry
            return 0, json.dumps({"items": list(entry or [])}), ""
        if "describe" in argv:
            name = argv[argv.index("describe") + 1]
            for c in self.clusters_list:
                if c["name"] == name:
                    return 0, json.dumps({"resourceLabels": c["resourceLabels"]}), ""
            return 1, "", "not found"
        if "list" in argv:
            filt = next((a for a in argv if a.startswith("--filter=name=")), "")
            if filt:
                want = filt.split("=", 2)[-1]
                matches = [c for c in self.clusters_list if c["name"] == want]
            else:
                matches = list(self.clusters_list)
            return 0, json.dumps(matches), ""
        return 1, "", "unsupported"

    def _make_broker(
        self,
        *,
        switch: str = "on",
        auto_label_risk: bool = False,
        base_branch: str | None = "main",
        git_runner: Any = None,
    ) -> vcs_broker.VcsBroker:
        broker = vcs_broker.VcsBroker(
            self.scratch,
            git_runner=git_runner or _local_git_runner,
            cluster_read=self._cluster_read,
            automerge_switch=lambda: switch,
            auto_label_risk=auto_label_risk,
            base_branch=base_branch,
        )
        class _StubTransport:
            def ensure(self) -> None:
                return None

            def whoami(self) -> str:
                return "kube-agents-bot"

        bound = vcs_broker.Binding(
            self.forge,
            "acme/infra",
            lambda: _StubTransport(),
            broker._git_with(lambda: (), False),
        )
        broker._bind = lambda payload: bound  # type: ignore[method-assign]
        broker._snapshot_git = lambda b, held_to=None: (vcs_broker.ROLE_MANAGED, b.git)  # type: ignore[method-assign]
        return broker

    def test_verb_registration_and_read_only_boundary(self) -> None:
        self.assertIn("proposal-classify-risk", vcs_broker.VCS_VERBS)
        self.assertIn("proposal-classify-risk", BROKER_VERBS)
        self.assertIn("proposal-classify-risk", LIBRARY_VERBS)
        self.assertNotIn("proposal-classify-risk", vcs_broker.WRITE_VERBS)
        self.assertNotIn("proposal-classify-risk", vcs_broker.PROPOSE_VERBS)

        self.assertIn("proposal-risk-label", vcs_broker.VCS_VERBS)
        self.assertIn("proposal-risk-label", vcs_broker.WRITE_VERBS)
        self.assertIn("proposal-risk-label", vcs_broker.PROPOSE_VERBS)

    def test_reserved_risk_labels_cannot_be_forged(self) -> None:
        for lbl in risk_classifier.RISK_LABELS:
            for verb, payload in (
                ("proposal-update", {"number": 1, "labelsAdd": [lbl]}),
                ("proposal-update", {"number": 1, "labelsAdd": [lbl.upper()]}),
                ("proposal-update", {"number": 1, "labels": [f"ok,{lbl}"]}),
                ("label-ensure", {"name": lbl}),
            ):
                refusal = automerge_eligibility.reserved_label_refusal(verb, payload)
                self.assertIsNotNone(refusal, f"{verb} {payload} should be refused")

    def test_autonomy_dial_levels_low_vs_medium_and_prod_deny_with_auto_cluster_resolution(self) -> None:
        # 1. Low-risk bump in test -> allowed by `max_risk: low` in test!
        sha_tst = self._push_branch("platform-agent/tst-bump", {"clusters/test-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")})
        self.forge.proposals[1] = {
            "number": 1, "state": "open", "author": "kube-agents-bot",
            "source": "platform-agent/tst-bump", "sourceRepo": "acme/infra",
            "sourceRevision": sha_tst, "target": "main", "labels": [],
        }
        # 2. Medium-risk new Deployment in dev -> allowed by `max_risk: medium` in dev!
        sha_dev = self._push_branch("platform-agent/dev-new", {"clusters/dev-c1/worker.yaml": NEW_DEPLOY})
        self.forge.proposals[2] = {
            "number": 2, "state": "open", "author": "kube-agents-bot",
            "source": "platform-agent/dev-new", "sourceRepo": "acme/infra",
            "sourceRevision": sha_dev, "target": "main", "labels": [],
        }
        # 3. Medium-risk new Deployment in test -> refused (test only allows `max_risk: low`)!
        sha_tst_med = self._push_branch("platform-agent/tst-new", {"clusters/test-c1/worker.yaml": NEW_DEPLOY})
        self.forge.proposals[3] = {
            "number": 3, "state": "open", "author": "kube-agents-bot",
            "source": "platform-agent/tst-new", "sourceRepo": "acme/infra",
            "sourceRevision": sha_tst_med, "target": "main", "labels": [],
        }
        # 4. Low-risk bump in prod -> denied by `fix: "*"` deny in prod!
        sha_prod = self._push_branch("platform-agent/prod-bump", {"clusters/prod-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")})
        self.forge.proposals[4] = {
            "number": 4, "state": "open", "author": "kube-agents-bot",
            "source": "platform-agent/prod-bump", "sourceRepo": "acme/infra",
            "sourceRevision": sha_prod, "target": "main", "labels": [],
        }

        broker = self._make_broker(switch="on")
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            # Notice NO `cluster` arg passed by caller -- broker resolves cluster from path!
            r1 = self._risk_label(broker, 1)
            self.assertEqual(r1["risk_level"], "low")
            self.assertTrue(r1["labelled"])
            self.assertEqual(r1["label"], automerge_eligibility.AUTOMERGE_LABEL)
            self.assertEqual(sorted(self.forge.proposals[1]["labels"]), ["kube-agents:auto-merge", "risk:low"])
            # Commit statuses bind both risk verdict and auto-merge eligibility to head SHA + base SHA
            sha1 = self.forge.proposals[1]["sourceRevision"]
            self.assertIn((sha1, vcs_broker.RISK_VERDICT_STATUS_CONTEXT), self.forge.statuses)
            am_state, am_desc = self.forge.statuses[(sha1, vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT)]
            self.assertEqual(am_state, "success")
            self.assertIn(f"base:{self.main_sha[:12]}", am_desc)
            self.assertIn("WORKLOAD_REPLICA_BUMP", am_desc)

            r2 = self._risk_label(broker, 2)
            self.assertEqual(r2["risk_level"], "medium")
            self.assertTrue(r2["labelled"])
            self.assertEqual(sorted(self.forge.proposals[2]["labels"]), ["kube-agents:auto-merge", "risk:medium"])

            r3 = self._risk_label(broker, 3)
            self.assertEqual(r3["risk_level"], "medium")
            self.assertFalse(r3["labelled"])
            self.assertEqual(self.forge.proposals[3]["labels"], ["risk:medium"])

            r4 = self._risk_label(broker, 4)
            self.assertFalse(r4["labelled"])
            self.assertIn("risk:medium", self.forge.proposals[4]["labels"])  # prod path escalates low -> medium!

        # Install ceiling KUBEAGENTS_AUTOMERGE_MAX_RISK=low blocks medium in dev
        with mock.patch.dict(os.environ, {"KUBEAGENTS_AUTOMERGE_MAX_RISK": "low"}):
            with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
                r2_clamped = self._risk_label(broker, 2)
                self.assertFalse(r2_clamped["labelled"])
                self.assertEqual(self.forge.proposals[2]["labels"], ["risk:medium"])

        # Dial below Auto-merge blocks `on` label, while `practice` still applies `would-auto-merge`
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=False):
            r1_dial = self._risk_label(broker, 1)
            self.assertFalse(r1_dial["labelled"])
            self.assertEqual(self.forge.proposals[1]["labels"], ["risk:low"])
            # Revoking kube-agents:auto-merge also updates commit status to pending
            self.assertEqual(
                self.forge.statuses[(self.forge.proposals[1]["sourceRevision"], vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT)][0],
                "pending",
            )

            broker_prac = self._make_broker(switch="practice")
            r1_prac = self._risk_label(broker_prac, 1)
            self.assertTrue(r1_prac["labelled"])
            self.assertEqual(r1_prac["label"], automerge_eligibility.PRACTICE_LABEL)

        # Draft mode holds the `on` label the same way, with its own reason.
        self.assertTrue(self._risk_label(broker, 1)["labelled"])
        with mock.patch.dict(os.environ, {vcs_broker.PROPOSAL_DRAFT_ENV: "on"}):
            r1_draft = self._risk_label(broker, 1)
            self.assertFalse(r1_draft["labelled"])
            self.assertEqual(r1_draft["reason"], vcs_broker.DRAFT_MODE_AUTOMERGE_REASON)
            self.assertEqual(self.forge.proposals[1]["labels"], ["risk:low"])

        # A green status with no label beside it (a status-only forge, or the
        # practice step took the label off first) is taken back as well.
        self.assertTrue(self._risk_label(broker, 1)["labelled"])
        am_key = (self.forge.proposals[1]["sourceRevision"], vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT)
        self.assertEqual(self.forge.statuses[am_key][0], "success")
        self.forge.proposals[1]["labels"] = ["risk:low"]
        with mock.patch.dict(os.environ, {vcs_broker.PROPOSAL_DRAFT_ENV: "on"}):
            self.assertFalse(self._risk_label(broker, 1)["labelled"])
        am_state, am_desc = self.forge.statuses[am_key]
        self.assertEqual(am_state, "pending")
        self.assertTrue(am_desc.startswith("held: "), am_desc)

    def test_merged_pr_and_deleted_branch_classify_accurate_historical_delta(self) -> None:
        # Commit PR 10: bump dev-c1 replicas 3 -> 4, merge it to main, delete its branch,
        # then commit a LATER change on main scaling replicas 4 -> 11.
        pr_sha = self._push_branch("platform-agent/old-bump", {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")})
        subprocess.run(["git", "checkout", "-q", "main"], cwd=self.work, check=True)
        subprocess.run(["git", "merge", "-q", "--no-ff", pr_sha, "-m", "Merge PR #10"], cwd=self.work, check=True)
        merge_sha = self._rev("HEAD")
        subprocess.run(["git", "push", "-q", "origin", "main"], cwd=self.work, check=True)
        # Delete the remote branch (GitHub delete-branch-on-merge)
        subprocess.run(["git", "push", "-q", "origin", "--delete", "platform-agent/old-bump"], cwd=self.work, check=True)
        # Advance main further to replicas: 11!
        (self.work / "clusters" / "dev-c1" / "web.yaml").write_text(DEPLOY_V1.replace("replicas: 3", "replicas: 11"), encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.work, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "later bump to 11"], cwd=self.work, check=True)
        subprocess.run(["git", "push", "-q", "origin", "main"], cwd=self.work, check=True)

        self.forge.proposals[10] = {
            "number": 10, "state": "merged", "author": "kube-agents-bot",
            "source": "platform-agent/old-bump", "sourceRepo": "acme/infra",
            "sourceRevision": pr_sha, "mergeCommit": merge_sha, "target": "main", "labels": [],
        }
        broker = self._make_broker(switch="off")
        res = broker.proposal_classify_risk({"repository": "acme/infra", "number": 10})
        # Must accurately see 3 -> 4 (`low`), NOT 11 -> 4 steep scale-down!
        self.assertEqual(res["risk_level"], "low")
        self.assertEqual(res["disruptiveness"], "non_disruptive")

    def test_stale_base_same_file_modification_withholds_automerge(self) -> None:
        pr_sha = self._push_branch("platform-agent/stale-pr", {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")})
        # Now advance main on the SAME file!
        (self.work / "clusters" / "dev-c1" / "web.yaml").write_text(DEPLOY_V1.replace("v1.0.0", "v1.0.1"), encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.work, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "main moved same file"], cwd=self.work, check=True)
        subprocess.run(["git", "push", "-q", "origin", "main"], cwd=self.work, check=True)

        self.forge.proposals[11] = {
            "number": 11, "state": "open", "author": "kube-agents-bot",
            "source": "platform-agent/stale-pr", "sourceRepo": "acme/infra",
            "sourceRevision": pr_sha, "target": "main", "labels": [],
        }
        broker = self._make_broker(switch="on")
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            res = self._risk_label(broker, 11)
        self.assertEqual(res["risk_level"], "low")
        self.assertTrue(res["stale_base"])
        self.assertFalse(res["labelled"])
        self.assertIn("rebase", res["reason"])
        self.assertEqual(self.forge.proposals[11]["labels"], ["risk:low"])

    def test_fleet_audit_proposal_practice_label_preserves_risk_automerge_label(self) -> None:
        sha = self._push_branch("platform-agent/dev-bump", {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")})
        self.forge.proposals[12] = {
            "number": 12, "state": "open", "author": "kube-agents-bot",
            "source": "platform-agent/dev-bump", "sourceRepo": "acme/infra",
            "sourceRevision": sha, "target": "main",
            "labels": ["risk:low", "kube-agents:auto-merge"],
        }
        broker = self._make_broker(switch="on")
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            res = broker.proposal_practice_label({"repository": "acme/infra", "number": 12})
        self.assertTrue(res["labelled"])
        self.assertIn("kube-agents:auto-merge", self.forge.proposals[12]["labels"])

    def test_practice_label_in_draft_mode_takes_back_the_green_status_with_the_label(self) -> None:
        sha = self._push_branch("platform-agent/dev-bump", {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")})
        self.forge.proposals[13] = {
            "number": 13, "state": "open", "author": "kube-agents-bot",
            "source": "platform-agent/dev-bump", "sourceRepo": "acme/infra",
            "sourceRevision": sha, "target": "main", "labels": [],
        }
        broker = self._make_broker(switch="on")
        am_key = (sha, vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT)
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            self.assertTrue(self._risk_label(broker, 13)["labelled"])
            self.assertEqual(self.forge.statuses[am_key][0], "success")
            with mock.patch.dict(os.environ, {vcs_broker.PROPOSAL_DRAFT_ENV: "on"}):
                res = broker.proposal_practice_label({"repository": "acme/infra", "number": 13})
        self.assertFalse(res["labelled"])
        self.assertNotIn("kube-agents:auto-merge", self.forge.proposals[13]["labels"])
        am_state, am_desc = self.forge.statuses[am_key]
        self.assertEqual(am_state, "pending")
        self.assertTrue(am_desc.startswith(vcs_broker.DM_STATUS_HELD_PREFIX), am_desc)

    def test_auto_label_risk_on_proposal_create_and_cluster_spoof_refusal(self) -> None:
        sha = self._push_branch("platform-agent/auto-open", {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")})
        broker = self._make_broker(switch="on", auto_label_risk=True)
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            created = broker.proposal_create(
                {"repository": "acme/infra", "source": "platform-agent/auto-open", "target": "main", "title": "Bump"}
            )
        num = created["proposal"]["number"]
        self.assertEqual(sorted(self.forge.proposals[num]["labels"]), ["kube-agents:auto-merge", "risk:low"])

        # Spoofing dev-c1 cluster coordinate for a staging-c1 PR is refused
        sha_stg = self._push_branch("platform-agent/spoof", {"clusters/staging-c1/worker.yaml": NEW_DEPLOY})
        self.forge.proposals[20] = {
            "number": 20, "state": "open", "author": "kube-agents-bot",
            "source": "platform-agent/spoof", "sourceRepo": "acme/infra",
            "sourceRevision": sha_stg, "target": "main", "labels": [],
        }
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            r_spoof = self._risk_label(broker, 20, cluster="my-gcp-project/us-east4/dev-c1")
        self.assertFalse(r_spoof["labelled"])
        self.assertIn("does not match", r_spoof["reason"])

    _OPEN_PAYLOAD = {"repository": "acme/infra", "source": "platform-agent/retry", "target": "main", "title": "Bump"}

    def _push_retry_branch(self) -> str:
        return self._push_branch(
            "platform-agent/retry", {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")}
        )

    def test_auto_risk_label_is_tried_again_when_the_judge_step_raises_once(self) -> None:
        self._push_retry_branch()
        broker = self._make_broker(switch="on", auto_label_risk=True)
        real = broker.proposal_risk_label
        calls: list[int] = []

        def flaky(payload: dict[str, Any]) -> dict[str, Any]:
            calls.append(1)
            if len(calls) == 1:
                raise forge_error(503, "simulated forge error")
            return real(payload)

        broker.proposal_risk_label = flaky  # type: ignore[method-assign]
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True), \
                mock.patch.object(vcs_broker.time, "sleep") as sleep:
            created = broker.proposal_create(dict(self._OPEN_PAYLOAD))
        num = created["proposal"]["number"]
        self.assertEqual(len(calls), 2)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [vcs_broker._PUBLISH_SYNC_DELAYS[0]])
        self.assertEqual(sorted(self.forge.proposals[num]["labels"]), ["kube-agents:auto-merge", "risk:low"])
        self.assertTrue(created["risk"]["labelled"])

    def test_auto_risk_label_gives_up_after_bounded_tries_and_the_open_still_returns(self) -> None:
        self._push_retry_branch()
        broker = self._make_broker(switch="on", auto_label_risk=True)
        judge = mock.Mock(side_effect=forge_error(503, "simulated forge error"))
        broker.proposal_risk_label = judge  # type: ignore[method-assign]
        with mock.patch.object(vcs_broker.time, "sleep") as sleep, \
                self.assertLogs(vcs_broker.LOGGER, level="WARNING") as logs:
            created = broker.proposal_create(dict(self._OPEN_PAYLOAD))
        num = created["proposal"]["number"]
        self.assertEqual(judge.call_count, 1 + len(vcs_broker._PUBLISH_SYNC_DELAYS))
        self.assertEqual([c.args[0] for c in sleep.call_args_list], list(vcs_broker._PUBLISH_SYNC_DELAYS))
        skipped = [line for line in logs.output if "auto risk label skipped" in line]
        self.assertEqual(len(skipped), 1)
        self.assertIn(f"number={num}", skipped[0])
        self.assertIn(UNAVAILABLE.text[:40], skipped[0])
        self.assertNotIn("risk", created)
        self.assertEqual(self.forge.proposals[num]["labels"], [])

    def test_auto_risk_label_is_not_tried_again_for_a_proposal_that_is_no_longer_open(self) -> None:
        self._push_retry_branch()
        broker = self._make_broker(switch="on", auto_label_risk=True)
        real_create = self.forge.proposal_create

        def create_then_merge(api: Any, repo: str, payload: dict[str, Any]) -> dict[str, Any]:
            out = real_create(api, repo, payload)
            self.forge.proposals[out["proposal"]["number"]]["state"] = "merged"
            return out

        self.forge.proposal_create = create_then_merge  # type: ignore[method-assign]
        real = broker.proposal_risk_label
        judge = mock.Mock(side_effect=real)
        broker.proposal_risk_label = judge  # type: ignore[method-assign]
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True), \
                mock.patch.object(vcs_broker.time, "sleep") as sleep, \
                self.assertLogs(vcs_broker.LOGGER, level="INFO") as logs:
            created = broker.proposal_create(dict(self._OPEN_PAYLOAD))
        num = created["proposal"]["number"]
        self.assertEqual(judge.call_count, 1)
        sleep.assert_not_called()
        self.assertEqual(self.forge.proposals[num]["labels"], [])
        self.assertEqual(self.forge.status_calls, [])
        self.assertFalse(created["risk"]["labelled"])
        self.assertIn("the proposal is not open", created["risk"]["reason"])
        self.assertTrue(
            any(f"number={num}" in line and "the proposal is not open" in line for line in logs.output)
        )

    def test_auto_risk_label_skipped_for_a_missing_source_revision_is_logged(self) -> None:
        self._push_retry_branch()
        broker = self._make_broker(switch="on", auto_label_risk=True)
        real_create = self.forge.proposal_create
        for bad in (None, "abc123"):
            def create_without_revision(api: Any, repo: str, payload: dict[str, Any], bad: Any = bad) -> dict[str, Any]:
                out = real_create(api, repo, payload)
                if bad is None:
                    out["proposal"].pop("sourceRevision")
                else:
                    out["proposal"]["sourceRevision"] = bad
                return out

            self.forge.proposal_create = create_without_revision  # type: ignore[method-assign]
            judge = mock.Mock()
            broker.proposal_risk_label = judge  # type: ignore[method-assign]
            with self.subTest(source_revision=bad), self.assertLogs(vcs_broker.LOGGER, level="WARNING") as logs:
                created = broker.proposal_create(dict(self._OPEN_PAYLOAD))
                num = created["proposal"]["number"]
                judge.assert_not_called()
                self.assertNotIn("risk", created)
                skipped = [line for line in logs.output if "auto risk label skipped" in line]
                self.assertEqual(len(skipped), 1)
                self.assertIn("repo=acme/infra", skipped[0])
                self.assertIn(f"number={num}", skipped[0])
                self.assertIn("source revision", skipped[0])

    def test_auto_risk_label_head_mismatch_retry_is_unchanged(self) -> None:
        broker = self._make_broker(switch="on", auto_label_risk=True)
        bound = broker._bind({})
        mismatch = {"reasons": [{"code": "HEAD_SHA_MISMATCH"}]}
        settled = {"reasons": [], "labelled": True}
        payload = {"repository": "acme/infra"}
        waits = list(vcs_broker._PUBLISH_SYNC_DELAYS)
        for answers, want_calls, want_sleeps, want in (
            ([settled], 1, [], settled),
            ([mismatch, settled], 2, waits[:1], settled),
            ([mismatch, mismatch, settled], 3, waits, settled),
            ([mismatch, mismatch, mismatch], 3, waits, mismatch),
        ):
            judge = mock.Mock(side_effect=list(answers))
            broker.proposal_risk_label = judge  # type: ignore[method-assign]
            with self.subTest(answers=len(answers), settled=want is settled), \
                    mock.patch.object(vcs_broker.time, "sleep") as sleep:
                res = broker._best_effort_risk_label(bound, payload, 7, expected_head_sha="a" * 40)
                self.assertIs(res, want)
                self.assertEqual(judge.call_count, want_calls)
                self.assertEqual([c.args[0] for c in sleep.call_args_list], want_sleeps)
        # A raise and a head mismatch share the one set of waits.
        judge = mock.Mock(side_effect=[forge_error(503, "boom"), mismatch, settled])
        broker.proposal_risk_label = judge  # type: ignore[method-assign]
        with mock.patch.object(vcs_broker.time, "sleep") as sleep:
            res = broker._best_effort_risk_label(bound, payload, 7, expected_head_sha="a" * 40)
        self.assertIs(res, settled)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], waits)

    def test_auto_risk_label_is_not_tried_again_after_a_try_that_raised_late(self) -> None:
        broker = self._make_broker(switch="on", auto_label_risk=True)
        bound = broker._bind({})
        payload = {"repository": "acme/infra"}
        budget = vcs_broker._RISK_LABEL_RETRY_BUDGET_SECONDS
        for spent, want_calls in ((budget - 1.0, 2), (budget, 1), (budget + 60.0, 1)):
            judge = mock.Mock(side_effect=[forge_error(503, "simulated late forge error"), {"reasons": []}])
            broker.proposal_risk_label = judge  # type: ignore[method-assign]
            with self.subTest(spent=spent), \
                    mock.patch.object(vcs_broker.time, "sleep"), \
                    mock.patch.object(
                        vcs_broker.time, "monotonic",
                        side_effect=itertools.chain([100.0], itertools.repeat(100.0 + spent)),
                    ), \
                    self.assertLogs(vcs_broker.LOGGER, level="INFO") as logs:
                res = broker._best_effort_risk_label(bound, payload, 7, expected_head_sha="a" * 40)
            self.assertEqual(judge.call_count, want_calls)
            skipped = [line for line in logs.output if "auto risk label skipped" in line]
            if want_calls == 1:
                self.assertIsNone(res)
                self.assertEqual(len(skipped), 1)
            else:
                self.assertEqual(res, {"reasons": []})
                self.assertEqual(skipped, [])

    def test_auto_risk_label_is_not_tried_again_on_a_rate_limit_refusal(self) -> None:
        broker = self._make_broker(switch="on", auto_label_risk=True)
        bound = broker._bind({})
        limited = {forge_budget.CODE_FIELD: forge_budget.RATE_LIMITED_CODE, forge_budget.RETRY_AT_FIELD: 60}
        for name, fields in (
            ("the forge's refusal", limited),
            ("the broker's own hold", {**limited, forge_budget.HELD_BY_FIELD: forge_budget.HELD_BY_BROKER}),
        ):
            judge = mock.Mock(side_effect=WorkspaceError("rate limited", 429, **fields))
            broker.proposal_risk_label = judge  # type: ignore[method-assign]
            with self.subTest(name), \
                    mock.patch.object(vcs_broker.time, "sleep") as sleep, \
                    self.assertLogs(vcs_broker.LOGGER, level="WARNING") as logs:
                res = broker._best_effort_risk_label(bound, {"repository": "acme/infra"}, 7)
            self.assertIsNone(res)
            self.assertEqual(judge.call_count, 1)
            sleep.assert_not_called()
            self.assertEqual(len([line for line in logs.output if "auto risk label skipped" in line]), 1)

    def test_auto_risk_label_is_tried_again_only_on_the_forges_own_trouble(self) -> None:
        broker = self._make_broker(switch="on", auto_label_risk=True)
        bound = broker._bind({})
        tries = 1 + len(vcs_broker._PUBLISH_SYNC_DELAYS)
        for name, raised, want_calls in (
            ("forge 500", forge_error(500), tries),
            ("forge 503", forge_error(503), tries),
            ("no answer from the forge", forge_error(0, "connection reset"), tries),
            ("forge 401", forge_error(401), 1),
            ("forge 403", forge_error(403), 1),
            ("forge 404", forge_error(404), 1),
            ("forge 409", forge_error(409), 1),
            ("forge 422", forge_error(422), 1),
            ("a refusal of the broker's own", WorkspaceError("not this install's proposal", 403), 1),
            ("an error that is not a forge answer", RuntimeError("simulated defect"), 1),
        ):
            judge = mock.Mock(side_effect=raised)
            broker.proposal_risk_label = judge  # type: ignore[method-assign]
            with self.subTest(name), \
                    mock.patch.object(vcs_broker.time, "sleep"), \
                    self.assertLogs(vcs_broker.LOGGER, level="WARNING") as logs:
                res = broker._best_effort_risk_label(bound, {"repository": "acme/infra"}, 7)
            self.assertIsNone(res)
            self.assertEqual(judge.call_count, want_calls)
            self.assertEqual(len([line for line in logs.output if "auto risk label skipped" in line]), 1)

    def test_auto_risk_label_tried_again_after_a_partial_write_ends_in_one_judgement(self) -> None:
        self._push_retry_branch()
        broker = self._make_broker(switch="on", auto_label_risk=True)
        real_ensure = self.forge.label_ensure
        ensure_calls: list[int] = []

        def ensure_fails_once(api: Any, repo: str, payload: dict[str, Any]) -> dict[str, Any]:
            ensure_calls.append(1)
            if len(ensure_calls) == 1:
                raise forge_error(503, "simulated forge error after the statuses were posted")
            return real_ensure(api, repo, payload)

        with mock.patch.object(self.forge, "label_ensure", side_effect=ensure_fails_once), \
                mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True), \
                mock.patch.object(vcs_broker.time, "sleep") as sleep:
            created = broker.proposal_create(dict(self._OPEN_PAYLOAD))
        num = created["proposal"]["number"]
        rev = self.forge.proposals[num]["sourceRevision"]
        self.assertGreater(len(ensure_calls), 1)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [vcs_broker._PUBLISH_SYNC_DELAYS[0]])
        self.assertEqual(sorted(self.forge.proposals[num]["labels"]), ["kube-agents:auto-merge", "risk:low"])
        self.assertEqual(self.forge.statuses[(rev, vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT)][0], "success")
        self.assertTrue(created["risk"]["labelled"])

    def test_fork_pr_returns_unknown_and_toctou_same_sha_merge_preserves_labels(self) -> None:
        self.forge.proposals[30] = {
            "number": 30, "state": "open", "author": "stranger",
            "source": "patch-1", "sourceRepo": "evil/infra",
            "sourceRevision": "a" * 40, "target": "main", "labels": [],
        }
        broker = self._make_broker(switch="on")
        r_fork = broker.proposal_classify_risk({"repository": "acme/infra", "number": 30})
        self.assertEqual(r_fork["risk_level"], "unknown")
        self.assertFalse(r_fork["supported"])

        # Same-SHA immediate auto-merge on label apply preserves labels
        sha = self._push_branch("platform-agent/instant-merge", {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")})
        self.forge.proposals[31] = {
            "number": 31, "state": "open", "author": "kube-agents-bot",
            "source": "platform-agent/instant-merge", "sourceRepo": "acme/infra",
            "sourceRevision": sha, "target": "main", "labels": [],
        }
        self.forge.on_label_add = lambda prop: prop.update({"state": "merged"})
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            r_merge = self._risk_label(broker, 31)
        self.assertTrue(r_merge["labelled"])
        self.assertEqual(sorted(self.forge.proposals[31]["labels"]), ["kube-agents:auto-merge", "risk:low"])

    def test_empty_source_repo_fork_pr_refused_as_unknown(self) -> None:
        """GitLab fork MRs and deleted GitHub forks set sourceRepo="" and must fail closed."""
        self.forge.proposals[40] = {
            "number": 40, "state": "open", "author": "stranger",
            "source": "main", "sourceRepo": "",
            "sourceRevision": self.main_sha, "target": "main", "labels": [],
        }
        broker = self._make_broker(switch="on")
        res = broker.proposal_classify_risk({"repository": "acme/infra", "number": 40})
        self.assertEqual(res["risk_level"], "unknown")
        self.assertFalse(res["supported"])
        self.assertEqual(res["reasons"][0]["code"], "FORK_PROPOSAL_UNSUPPORTED")

    def test_merged_ff_without_merge_commit_and_multi_commit_single_parent_fail_closed(self) -> None:
        # 1. Fast-forward merge with empty mergeCommit must NOT fall into open-PR branch
        self.forge.proposals[41] = {
            "number": 41, "state": "merged", "author": "kube-agents-bot",
            "source": "platform-agent/ff", "sourceRepo": "acme/infra",
            "sourceRevision": self.main_sha, "target": "main",
            "mergeCommit": "", "labels": [],
        }
        broker = self._make_broker(switch="off")
        r_ff = broker.proposal_classify_risk({"repository": "acme/infra", "number": 41})
        self.assertEqual(r_ff["risk_level"], "unknown")
        self.assertEqual(r_ff["reasons"][0]["code"], "MERGED_PR_NO_MERGE_COMMIT")

        # 2. Multi-commit single-parent mergeCommit (rebase-and-merge) fails closed so commit 1 is never masked
        sha_reb = self._push_branch(
            "main",
            {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
            base="main",
        )
        self.forge.proposals[42] = {
            "number": 42, "state": "merged", "author": "kube-agents-bot",
            "source": "platform-agent/rebased", "sourceRepo": "acme/infra",
            "sourceRevision": sha_reb, "target": "main",
            "mergeCommit": sha_reb, "labels": [],
        }
        self.forge.commits[42] = [{"sha": "1" * 40}, {"sha": sha_reb}]
        r_reb = broker.proposal_classify_risk({"repository": "acme/infra", "number": 42})
        self.assertEqual(r_reb["risk_level"], "unknown")
        self.assertEqual(r_reb["reasons"][0]["code"], "MERGED_PR_MULTI_COMMIT_SINGLE_PARENT")

    def test_no_pdb_denied_never_bypassed_by_max_risk_medium(self) -> None:
        """A `deny: [{fix: no-pdb}]` rule or failed live check can NEVER be bypassed via `max_risk: medium`."""
        rules_deny_nopdb = (
            "version: 1\nautomerge:\n  allow:\n"
            "    - max_risk: medium\n      environments: [dev]\n"
            "  deny:\n    - fix: no-pdb\n      environments: [dev]\n"
        )
        self._push_branch("main", {".kube-agents/automation.yaml": rules_deny_nopdb}, base="main")
        pdb_yaml = (
            "apiVersion: policy/v1\nkind: PodDisruptionBudget\nmetadata:\n"
            "  name: web-pdb\n  namespace: shop\nspec:\n  minAvailable: 1\n"
            "  selector:\n    matchLabels:\n      app: web\n"
        )
        sha = self._push_branch("platform-agent/add-pdb", {"clusters/dev-c1/web-pdb.yaml": pdb_yaml}, base="main")
        broker = self._make_broker(switch="on", auto_label_risk=True)
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            created = broker.proposal_create(
                {
                    "repository": "acme/infra",
                    "source": "platform-agent/add-pdb",
                    "target": "main",
                    "title": "Add PDB",
                    "body": "offline pdb",
                }
            )
            num = created["proposal"]["number"]
            # Must receive risk:medium, MUST NOT receive kube-agents:auto-merge!
            self.assertEqual(self.forge.proposals[num]["labels"], ["risk:medium"])
            # proposal_practice_label must also NOT apply kube-agents:auto-merge!
            prac = broker.proposal_practice_label({"repository": "acme/infra", "number": num})
            self.assertFalse(prac["labelled"])
            self.assertNotIn("kube-agents:auto-merge", self.forge.proposals[num]["labels"])

    def test_malicious_cluster_dir_name_refused_before_gcloud_filter(self) -> None:
        called = []

        def spy_cluster_read(argv: list[str], context: str) -> tuple[int, str, str]:
            called.append(argv)
            return 0, "[]", ""

        sha = self._push_branch(
            "platform-agent/bad-cluster",
            {"clusters/dev OR name=prod/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        self.forge.proposals[45] = {
            "number": 45, "state": "open", "author": "kube-agents-bot",
            "source": "platform-agent/bad-cluster", "sourceRepo": "acme/infra",
            "sourceRevision": sha, "target": "main", "labels": [],
        }
        broker = self._make_broker(switch="on")
        broker._cluster_read = spy_cluster_read
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            res = self._risk_label(broker, 45)
        self.assertFalse(res["labelled"])
        self.assertEqual(called, [])

        # Also verify uppercase/non-GKE cluster directory name is refused before gcloud
        sha2 = self._push_branch(
            "platform-agent/bad-cluster-caps",
            {"clusters/BAD_CLUSTER/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        self.forge.proposals[46] = {
            "number": 46, "state": "open", "author": "kube-agents-bot",
            "source": "platform-agent/bad-cluster-caps", "sourceRepo": "acme/infra",
            "sourceRevision": sha2, "target": "main", "labels": [],
        }
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            res2 = self._risk_label(broker, 46)
        self.assertFalse(res2["labelled"])
        self.assertIn("invalid cluster directory name", res2["reason"])
        self.assertEqual(called, [])

    def test_arbitrary_risk_prefix_and_tuple_labels_cannot_be_forged(self) -> None:
        """Any `risk:*` label (including spoofed tiers like `risk:none`) and tuple payloads are refused."""
        for spoof in ("risk:none", "risk:safe", "RISK:ZERO", "  risk:minimal  "):
            for verb, payload in (
                ("proposal-create", {"title": "t", "labels": [spoof]}),
                ("proposal-update", {"number": 1, "labelsAdd": (spoof,)}),
                ("proposal-update", {"number": 1, "labelsRemove": [spoof]}),
                ("issue-create", {"title": "i", "labels": (f"bug,{spoof}",)}),
                ("issue-update", {"number": 2, "labelsAdd": [spoof]}),
                ("label-ensure", {"name": spoof}),
            ):
                refusal = automerge_eligibility.reserved_label_refusal(verb, payload)
                self.assertIsNotNone(refusal, f"{verb} {payload} must be refused")

    def test_expected_head_sha_pin_prevents_stale_api_toctou_and_strips_stale_labels(self) -> None:
        """If forge API still reports old SHA when caller pins new expected_head_sha, refuse and strip labels."""
        sha_low = self._push_branch(
            "platform-agent/toctou-sha",
            {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        sha_crit = self._push_branch(
            "platform-agent/toctou-sha",
            {"clusters/dev-c1/web.yaml": None},  # Deleting Deployment -> destructive / high-critical
        )
        # Simulate eventual consistency: forge PR view still reports `sha_low` and stale labels!
        self.forge.proposals[50] = {
            "number": 50,
            "state": "open",
            "author": "kube-agents-bot",
            "source": "platform-agent/toctou-sha",
            "sourceRepo": "acme/infra",
            "sourceRevision": sha_low,
            "target": "main",
            "labels": ["risk:low", "kube-agents:auto-merge"],
        }
        broker = self._make_broker(switch="on")
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            c_res = broker.proposal_classify_risk(
                {"repository": "acme/infra", "number": 50, "expected_head_sha": sha_crit}
            )
            self.assertEqual(c_res["risk_level"], "unknown")
            self.assertEqual(c_res["reasons"][0]["code"], "HEAD_SHA_MISMATCH")
            self.assertFalse(c_res["automerge"]["eligible_for_automerge"])

            l_res = broker.proposal_risk_label(
                {"repository": "acme/infra", "number": 50, "expected_head_sha": sha_crit}
            )
        self.assertEqual(l_res["risk_level"], "unknown")
        self.assertIsNone(l_res["risk_label"])
        self.assertFalse(l_res["labelled"])
        self.assertEqual(self.forge.proposals[50]["labels"], [])

    def test_git_branch_moved_ahead_of_forge_revision_fails_closed_without_expected_sha(self) -> None:
        """Even without expected_head_sha, if git branch tip != proposal.sourceRevision, fail closed!"""
        sha_low = self._push_branch(
            "platform-agent/lagging-api",
            {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        # Advance git branch to delete workload while forge proposal metadata still says `sha_low`
        self._push_branch(
            "platform-agent/lagging-api",
            {"clusters/dev-c1/web.yaml": None},
        )
        self.forge.proposals[51] = {
            "number": 51,
            "state": "open",
            "author": "kube-agents-bot",
            "source": "platform-agent/lagging-api",
            "sourceRepo": "acme/infra",
            "sourceRevision": sha_low,
            "target": "main",
            "labels": ["risk:low", "kube-agents:auto-merge"],
        }
        broker = self._make_broker(switch="on")
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            res = self._risk_label(broker, 51)
        self.assertEqual(res["risk_level"], "unknown")
        self.assertEqual(res["reasons"][0]["code"], "PROPOSAL_BRANCH_MOVED")
        self.assertFalse(res["labelled"])
        self.assertIsNone(res["risk_label"])
        self.assertEqual(self.forge.proposals[51]["labels"], [])

    def test_publish_and_proposal_create_return_4_axis_risk_summary_and_reconcile_push(self) -> None:
        """`proposal_create` and `publish` attach 4-axis `risk` summaries and revoke auto-merge on destructive push."""
        pvc_yaml = (
            "apiVersion: v1\nkind: PersistentVolumeClaim\nmetadata:\n"
            "  name: web-data\n  namespace: shop\nspec:\n"
            "  accessModes: [ReadWriteOnce]\n  resources:\n    requests:\n      storage: 10Gi\n"
        )
        self._push_branch("main", {"clusters/dev-c1/data-pvc.yaml": pvc_yaml}, base="main")
        broker = self._make_broker(switch="on", auto_label_risk=True)

        # Build a valid git bundle for round 1 (low-risk replica bump 3 -> 4)
        clone_dir = self.root / "agent_clone"
        subprocess.run(["git", "clone", "-q", str(self.remote), str(clone_dir)], check=True)
        subprocess.run(["git", "config", "user.email", "bot@example.com"], cwd=clone_dir, check=True)
        subprocess.run(["git", "config", "user.name", "Bot"], cwd=clone_dir, check=True)
        base_rev = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=clone_dir, text=True).strip()
        subprocess.run(["git", "checkout", "-q", "-b", "platform-agent/e2e-push"], cwd=clone_dir, check=True)
        (clone_dir / "clusters" / "dev-c1" / "web.yaml").write_text(
            DEPLOY_V1.replace("replicas: 3", "replicas: 4"), encoding="utf-8"
        )
        subprocess.run(["git", "add", "."], cwd=clone_dir, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "bump 3->4"], cwd=clone_dir, check=True)
        b1 = self.root / "r1.bundle"
        subprocess.run(["git", "bundle", "create", str(b1), "platform-agent/e2e-push", f"^{base_rev}"], cwd=clone_dir, check=True)

        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            pub1 = broker.publish({
                "repository": "acme/infra",
                "branch": "platform-agent/e2e-push",
                "target": "main",
                "baseRevision": base_rev,
                "clonedFrom": "main",
                "bundleBase64": base64.b64encode(b1.read_bytes()).decode("ascii"),
            })
            created = broker.proposal_create({
                "repository": "acme/infra",
                "source": "platform-agent/e2e-push",
                "target": "main",
                "title": "Scale web",
            })

        num = created["proposal"]["number"]
        self.assertIn("risk", created)
        self.assertEqual(created["risk"]["risk_level"], "low")
        self.assertEqual(created["risk"]["risk_label"], "risk:low")
        self.assertEqual(created["risk"]["blast_radius"], "low")
        self.assertEqual(created["risk"]["revertability"], "easy")
        self.assertEqual(created["risk"]["disruptiveness"], "non_disruptive")
        self.assertTrue(created["risk"]["labelled"])
        self.assertEqual(sorted(created["proposal"]["labels"]), ["kube-agents:auto-merge", "risk:low"])

        # Round 2: push a destructive commit deleting a stateful PersistentVolumeClaim onto the same open PR!
        (clone_dir / "clusters" / "dev-c1" / "data-pvc.yaml").unlink()
        subprocess.run(["git", "add", "-A"], cwd=clone_dir, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "delete stateful pvc"], cwd=clone_dir, check=True)
        tip2 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=clone_dir, text=True).strip()
        b2 = self.root / "r2.bundle"
        subprocess.run(
            ["git", "bundle", "create", str(b2), "platform-agent/e2e-push", f"^{pub1['revision']}"],
            cwd=clone_dir,
            check=True,
        )
        # Update fake forge's sourceRevision on push when git push lands, or simulate forge updating at push
        orig_git = broker._bind({"repository": "acme/infra"}).git

        labels_at_push_moment: list[list[str]] = []

        def sync_forge_on_push(cwd: Path, *args: str, **kw: Any) -> subprocess.CompletedProcess:
            if args and args[0] == "push":
                labels_at_push_moment.append(list(self.forge.proposals[num]["labels"]))
            proc = orig_git(cwd, *args, **kw)
            if args and args[0] == "push" and proc.returncode == 0:
                self.forge.proposals[num]["sourceRevision"] = tip2
            return proc

        bound = broker._bind({"repository": "acme/infra"})
        bound_synced = vcs_broker.Binding(bound.forge, bound.repo, lambda: bound.api, sync_forge_on_push)
        broker._bind = lambda payload: bound_synced  # type: ignore[method-assign]

        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            pub2 = broker.publish({
                "repository": "acme/infra",
                "branch": "platform-agent/e2e-push",
                "target": "main",
                "baseRevision": pub1["revision"],
                "clonedFrom": "platform-agent/e2e-push",
                "advance": True,
                "bundleBase64": base64.b64encode(b2.read_bytes()).decode("ascii"),
            })

        self.assertIn("risk", pub2)
        self.assertEqual(labels_at_push_moment, [[]])
        self.assertEqual(pub2["risk"]["disruptiveness"], "destructive")
        self.assertFalse(pub2["risk"]["labelled"])
        self.assertNotIn("kube-agents:auto-merge", self.forge.proposals[num]["labels"])
        self.assertNotIn("risk:low", self.forge.proposals[num]["labels"])
        self.assertEqual(self.forge.proposals[num]["labels"], [pub2["risk"]["risk_label"]])

    def test_open_pr_failing_gate_strips_stale_labels_and_preserves_case_insensitive_match(self) -> None:
        """Stale labels are stripped when an open PR fails `_risk_proposal_gate`; matching case-folded label is preserved."""
        sha = self._push_branch(
            "platform-agent/retargeted",
            {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        # Case 1: Open PR carrying mixed/multiple labels but targeting `release-1.0` != `main`
        self.forge.proposals[60] = {
            "number": 60,
            "state": "open",
            "author": "kube-agents-bot",
            "source": "platform-agent/retargeted",
            "sourceRepo": "acme/infra",
            "sourceRevision": sha,
            "target": "release-1.0",
            "labels": ["RISK:LOW", "risk:high", "kube-agents:auto-merge"],
        }
        broker = self._make_broker(switch="on")
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            res = self._risk_label(broker, 60)
        self.assertFalse(res["labelled"])
        self.assertIsNone(res["risk_label"])
        self.assertEqual(self.forge.proposals[60]["labels"], [])
        self.assertEqual(res["applied_labels"], [])

        # Case 2: Open PR on `main` carrying `RISK:LOW` + stale `risk:high` + spoofed `risk:none`
        self.forge.proposals[61] = {
            "number": 61,
            "state": "open",
            "author": "kube-agents-bot",
            "source": "platform-agent/retargeted",
            "sourceRepo": "acme/infra",
            "sourceRevision": sha,
            "target": "main",
            "labels": ["RISK:LOW", "risk:high", "risk:none", "custom:keep"],
        }
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            res2 = self._risk_label(broker, 61)
        self.assertTrue(res2["labelled"])
        self.assertEqual(
            sorted(self.forge.proposals[61]["labels"]),
            ["RISK:LOW", "custom:keep", "kube-agents:auto-merge"],
        )

    def test_scratch_clone_ceiling_and_timeout_cleanup_leave_zero_temp_dirs(self) -> None:
        """Exceeding `max_clone_bytes` or hitting `TimeoutExpired` fails closed as `unknown` and cleans scratch."""
        sha = self._push_branch(
            "platform-agent/ceiling-pr",
            {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        self.forge.proposals[70] = {
            "number": 70,
            "state": "open",
            "author": "kube-agents-bot",
            "source": "platform-agent/ceiling-pr",
            "sourceRepo": "acme/infra",
            "sourceRevision": sha,
            "target": "main",
            "labels": [],
        }
        broker = self._make_broker(switch="on")
        broker.max_clone_bytes = 1
        r_ceil = broker.proposal_classify_risk({"repository": "acme/infra", "number": 70})
        self.assertEqual(r_ceil["risk_level"], "unknown")
        self.assertEqual(r_ceil["reasons"][0]["code"], "CLONE_TOO_LARGE")
        self.assertEqual(list(self.scratch.iterdir()), [])

        # TimeoutExpired during git fetch -> fails closed and cleans up scratch dir!
        def timeout_git_runner(
            argv: list[str], cwd: Path, check: bool = True, config: tuple = (), **kw: Any
        ) -> subprocess.CompletedProcess:
            if "fetch" in argv:
                raise subprocess.TimeoutExpired(cmd=argv, timeout=30)
            return subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True, check=check)

        broker_to = vcs_broker.VcsBroker(
            self.scratch,
            git_runner=timeout_git_runner,
            cluster_read=self._cluster_read,
            automerge_switch=lambda: "on",
            base_branch="main",
        )
        bound = vcs_broker.Binding(
            self.forge,
            "acme/infra",
            lambda: mock.Mock(ensure=lambda: None, whoami=lambda: "kube-agents-bot"),
            broker_to._git_with(lambda: (), False),
        )
        broker_to._bind = lambda payload: bound  # type: ignore[method-assign]
        r_to = broker_to.proposal_classify_risk({"repository": "acme/infra", "number": 70})
        self.assertEqual(r_to["risk_level"], "unknown")
        self.assertEqual(r_to["reasons"][0]["code"], "GIT_CLASSIFICATION_ERROR")
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_merged_pr_deleted_target_branch_and_ambiguous_or_octopus_parents(self) -> None:
        """Merged PRs handle deleted release branches via shallow mergeCommit fetch and fail closed on octopus/mismatched parents."""
        subprocess.run(
            ["git", "--git-dir", str(self.remote), "config", "uploadpack.allowReachableSHA1InWant", "true"],
            check=True,
        )
        subprocess.run(
            ["git", "--git-dir", str(self.remote), "config", "uploadpack.allowAnySHA1InWant", "true"],
            check=True,
        )
        # 1. Merged PR onto `release-1.0`, then `release-1.0` AND feature branch are both deleted (while main still holds merge_sha or tag holds it)
        subprocess.run(["git", "checkout", "-q", "-B", "release-1.0", "main"], cwd=self.work, check=True)
        subprocess.run(["git", "push", "-q", "origin", "release-1.0"], cwd=self.work, check=True)
        pr_sha = self._push_branch(
            "platform-agent/rel-fix",
            {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
            base="release-1.0",
        )
        subprocess.run(["git", "checkout", "-q", "release-1.0"], cwd=self.work, check=True)
        subprocess.run(["git", "merge", "-q", "--no-ff", pr_sha, "-m", "Merge rel fix"], cwd=self.work, check=True)
        rel_merge_sha = self._rev("HEAD")
        # Tag it so remote GC keeps it reachable, then delete BOTH `release-1.0` and `platform-agent/rel-fix`!
        subprocess.run(["git", "tag", "archive/rel-1.0", rel_merge_sha], cwd=self.work, check=True)
        subprocess.run(["git", "push", "-q", "origin", "archive/rel-1.0"], cwd=self.work, check=True)
        subprocess.run(["git", "push", "-q", "origin", "--delete", "release-1.0"], cwd=self.work, check=True)
        subprocess.run(["git", "push", "-q", "origin", "--delete", "platform-agent/rel-fix"], cwd=self.work, check=True)
        subprocess.run(["git", "checkout", "-q", "main"], cwd=self.work, check=True)

        self.forge.proposals[80] = {
            "number": 80,
            "state": "merged",
            "author": "kube-agents-bot",
            "source": "platform-agent/rel-fix",
            "sourceRepo": "acme/infra",
            "sourceRevision": pr_sha,
            "mergeCommit": rel_merge_sha,
            "target": "release-1.0",
            "labels": [],
        }
        # Use file:// remote URL so git honors shallow `--depth=2 <sha>` natively!
        self.forge._url = f"file://{self.remote}"
        broker = self._make_broker(switch="off")
        r_del_target = broker.proposal_classify_risk({"repository": "acme/infra", "number": 80})
        self.assertEqual(r_del_target["risk_level"], "low")
        self.assertEqual(r_del_target["disruptiveness"], "non_disruptive")

        # 2. Mismatched second parent (mergeCommit^2 != sourceRevision) fails closed!
        self.forge.proposals[81] = {
            **self.forge.proposals[80],
            "number": 81,
            "sourceRevision": "b" * 40,
        }
        r_mismatch_p2 = broker.proposal_classify_risk({"repository": "acme/infra", "number": 81})
        self.assertEqual(r_mismatch_p2["risk_level"], "unknown")
        self.assertEqual(r_mismatch_p2["reasons"][0]["code"], "MERGED_PR_AMBIGUOUS_PARENTS")

        # 3. Octopus merge (3 parents) fails closed!
        b_a = self._push_branch(
            "platform-agent/octo-a",
            {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        b_b = self._push_branch(
            "platform-agent/octo-b",
            {"clusters/staging-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        subprocess.run(["git", "checkout", "-q", "main"], cwd=self.work, check=True)
        subprocess.run(["git", "merge", "-q", "--no-ff", b_a, b_b, "-m", "Octopus merge"], cwd=self.work, check=True)
        octo_sha = self._rev("HEAD")
        subprocess.run(["git", "push", "-q", "origin", "main"], cwd=self.work, check=True)
        self.forge.proposals[82] = {
            "number": 82,
            "state": "merged",
            "author": "kube-agents-bot",
            "source": "platform-agent/octo-a",
            "sourceRepo": "acme/infra",
            "sourceRevision": b_a,
            "mergeCommit": octo_sha,
            "target": "main",
            "labels": [],
        }
        r_octo = broker.proposal_classify_risk({"repository": "acme/infra", "number": 82})
        self.assertEqual(r_octo["risk_level"], "unknown")
        self.assertEqual(r_octo["reasons"][0]["code"], "MERGED_PR_OCTOPUS_MERGE")

    def test_concurrent_classifications_are_thread_safe_and_leave_clean_scratch(self) -> None:
        """Concurrent `proposal_classify_risk` requests isolate scratch dirs and `out_context`."""
        sha_low = self._push_branch(
            "platform-agent/conc-low",
            {"clusters/test-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        sha_med = self._push_branch(
            "platform-agent/conc-med",
            {"clusters/dev-c1/worker.yaml": NEW_DEPLOY},
        )
        sha_prod = self._push_branch(
            "platform-agent/conc-prod",
            {"clusters/prod-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        self.forge.proposals[91] = {
            "number": 91, "state": "open", "author": "kube-agents-bot",
            "source": "platform-agent/conc-low", "sourceRepo": "acme/infra",
            "sourceRevision": sha_low, "target": "main", "labels": [],
        }
        self.forge.proposals[92] = {
            "number": 92, "state": "open", "author": "kube-agents-bot",
            "source": "platform-agent/conc-med", "sourceRepo": "acme/infra",
            "sourceRevision": sha_med, "target": "main", "labels": [],
        }
        self.forge.proposals[93] = {
            "number": 93, "state": "open", "author": "kube-agents-bot",
            "source": "platform-agent/conc-prod", "sourceRepo": "acme/infra",
            "sourceRevision": sha_prod, "target": "main", "labels": [],
        }
        broker = self._make_broker(switch="on")
        tasks = [91, 92, 93, 91, 92, 93, 91, 92]
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                results = list(
                    pool.map(
                        lambda n: broker.proposal_classify_risk({"repository": "acme/infra", "number": n}),
                        tasks,
                    )
                )
        expected = {
            91: ("low", True),
            92: ("medium", True),
            93: ("medium", False),
        }
        for n, res in zip(tasks, results):
            exp_risk, exp_elig = expected[n]
            self.assertEqual(res["risk_level"], exp_risk)
            self.assertEqual(res["automerge"]["eligible_for_automerge"], exp_elig)
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_stale_base_diff_tree_truncation_or_nonzero_fails_closed(self) -> None:
        """If `diff-tree` during `stale_base` check is truncated or returns non-zero, `stale_base` fails closed."""
        pr_sha = self._push_branch(
            "platform-agent/stale-trunc",
            {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        # Advance main on an UNRELATED file so `target_tip != diff_base`
        (self.work / "clusters" / "prod-c1" / "web.yaml").write_text(
            DEPLOY_V1.replace("replicas: 3", "replicas: 5"), encoding="utf-8"
        )
        subprocess.run(["git", "add", "."], cwd=self.work, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "advance main unrelated"], cwd=self.work, check=True)
        subprocess.run(["git", "push", "-q", "origin", "main"], cwd=self.work, check=True)

        self.forge.proposals[95] = {
            "number": 95,
            "state": "open",
            "author": "kube-agents-bot",
            "source": "platform-agent/stale-trunc",
            "sourceRepo": "acme/infra",
            "sourceRevision": pr_sha,
            "target": "main",
            "labels": [],
        }

        for mode in ("truncated", "nonzero"):
            def faulty_diff_tree_runner(
                argv: list[str], cwd: Path, check: bool = True, config: tuple = (), _mode: str = mode, **kw: Any
            ) -> subprocess.CompletedProcess:
                if "diff-tree" in argv and "--literal-pathspecs" in argv:
                    proc = subprocess.CompletedProcess(argv, 0 if _mode == "truncated" else 128, "", "err")
                    if _mode == "truncated":
                        proc.truncated = True  # type: ignore[attr-defined]
                    return proc
                return subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True, check=check)

            broker = vcs_broker.VcsBroker(
                self.scratch,
                git_runner=faulty_diff_tree_runner,
                cluster_read=self._cluster_read,
                automerge_switch=lambda: "on",
                base_branch="main",
            )
            bound = vcs_broker.Binding(
                self.forge,
                "acme/infra",
                lambda: mock.Mock(ensure=lambda: None, whoami=lambda: "kube-agents-bot"),
                broker._git_with(lambda: (), False),
            )
            broker._bind = lambda payload: bound  # type: ignore[method-assign]
            with self.subTest(mode=mode), mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
                res = self._risk_label(broker, 95)
                self.assertTrue(res["stale_base"])
                self.assertFalse(res["labelled"])
                self.assertIn("rebase", res["reason"])

    def test_excluded_cluster_and_same_name_steering_refused_and_switch_off_skips_rules(self) -> None:
        """Excluded clusters, caller project steering, and switch=off rules reads are blocked."""
        import scope_exclude

        sha = self._push_branch(
            "platform-agent/dev-excl",
            {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        self.forge.proposals[96] = {
            "number": 96,
            "state": "open",
            "author": "kube-agents-bot",
            "source": "platform-agent/dev-excl",
            "sourceRepo": "acme/infra",
            "sourceRevision": sha,
            "target": "main",
            "labels": [],
        }

        # 1. With KUBEAGENTS_AUTOMERGE=off, `.kube-agents/automation.yaml` is NOT read,
        #    and a base-lookup error in out_context preserves the real `risk:low` verdict.
        broker_off = self._make_broker(switch="off")
        with mock.patch.object(
            broker_off, "_read_rules_from_bare", side_effect=AssertionError("automation.yaml read while off")
        ):
            c_off = broker_off.proposal_classify_risk({"repository": "acme/infra", "number": 96})
            self.assertEqual(c_off["risk_level"], "low")
            l_off = self._risk_label(broker_off, 96)
            self.assertEqual(l_off["risk_level"], "low")
            self.assertEqual(self.forge.proposals[96]["labels"], ["risk:low"])

        with mock.patch.object(broker_off, "_default_branch_of_remote", side_effect=OSError("symref failed")):
            broker_off.base_branch = ""
            l_base_err = self._risk_label(broker_off, 96)
            self.assertEqual(l_base_err["risk_level"], "low")
            self.assertFalse(l_base_err["labelled"])

        # 2. Excluded cluster in `spec.scope.exclude.clusters` is refused auto-merge labelling
        scope_path = self.root / "scope.json"
        scope_path.write_text(
            json.dumps(
                {
                    "exclude": {
                        "clusters": [
                            {"projectId": "acme-proj", "location": "us-east4", "clusterName": "dev-c1"}
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        excl = scope_exclude.Exclusions(path=lambda: str(scope_path))
        self.clusters_list = [
            {
                "name": "dev-c1",
                "location": "us-east4",
                "selfLink": "https://container.googleapis.com/v1/projects/acme-proj/locations/us-east4/clusters/dev-c1",
                "resourceLabels": {"environment": "dev"},
            }
        ]
        broker_excl = vcs_broker.VcsBroker(
            self.scratch,
            git_runner=_local_git_runner,
            cluster_read=self._cluster_read,
            cluster_exclusions=excl,
            automerge_switch=lambda: "on",
            base_branch="main",
        )
        bound = vcs_broker.Binding(
            self.forge,
            "acme/infra",
            lambda: mock.Mock(ensure=lambda: None, whoami=lambda: "kube-agents-bot"),
            broker_excl._git_with(lambda: (), False),
        )
        broker_excl._bind = lambda payload: bound  # type: ignore[method-assign]
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            r_excl = self._risk_label(broker_excl, 96)
            self.assertFalse(r_excl["labelled"])
            self.assertEqual(r_excl["reason"], "the cluster's labels could not be read")

        # 3. Ambiguous same-named clusters cannot be steered by caller-supplied `cluster`
        self.clusters_list = [
            {
                "name": "dev-c1",
                "location": "us-east4",
                "selfLink": "https://container.googleapis.com/v1/projects/dev-proj/locations/us-east4/clusters/dev-c1",
                "resourceLabels": {"environment": "dev"},
            },
            {
                "name": "dev-c1",
                "location": "us-east4",
                "selfLink": "https://container.googleapis.com/v1/projects/prod-proj/locations/us-east4/clusters/dev-c1",
                "resourceLabels": {"environment": "prod"},
            },
        ]
        broker_ambig = self._make_broker(switch="on")
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            r_steer = self._risk_label(broker_ambig, 96, cluster="dev-proj/us-east4/dev-c1")
            self.assertFalse(r_steer["labelled"])
            self.assertEqual(r_steer["reason"], "the cluster's labels could not be read")

            # Non-string `cluster` coordinate fails closed as invalid
            r_bad_type = self._risk_label(broker_ambig, 96, cluster=123)
            self.assertFalse(r_bad_type["labelled"])
            self.assertEqual(r_bad_type["reason"], "invalid cluster coordinate")

            # Unverifiable project (missing selfLink + unset GKE_PROJECT_ID) refuses explicit `cluster`
            self.clusters_list = [
                {"name": "dev-c1", "location": "us-east4", "resourceLabels": {"environment": "dev"}}
            ]
            r_unverified = self._risk_label(broker_ambig, 96, cluster="evil-proj/us-east4/dev-c1")
            self.assertFalse(r_unverified["labelled"])
            self.assertEqual(r_unverified["reason"], "the cluster's labels could not be read")

    def test_unset_ceiling_disables_risk_tier_and_status_failure_or_exception_fails_closed_and_deepens(self) -> None:
        """Unset KUBEAGENTS_AUTOMERGE_MAX_RISK stays off, status errors hold back auto-merge, exceptions strip stale labels, and >64-commit branches deepen."""
        from workspace_paths import WorkspaceError

        sha = self._push_branch(
            "platform-agent/dev-status",
            {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        self.forge.proposals[97] = {
            "number": 97,
            "state": "open",
            "author": "kube-agents-bot",
            "source": "platform-agent/dev-status",
            "sourceRepo": "acme/infra",
            "sourceRevision": sha,
            "target": "main",
            "labels": [],
        }
        broker = self._make_broker(switch="on")

        # 1. Missing expected_head_sha on write verb is refused
        with self.assertRaises(WorkspaceError):
            broker.proposal_risk_label({"repository": "acme/infra", "number": 97})

        # 2. Unset KUBEAGENTS_AUTOMERGE_MAX_RISK disables risk-tier auto-merge even when KUBEAGENTS_AUTOMERGE=on
        env_no_ceiling = {k: v for k, v in os.environ.items() if k != "KUBEAGENTS_AUTOMERGE_MAX_RISK"}
        with (
            mock.patch.dict(os.environ, env_no_ceiling, clear=True),
            mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True),
        ):
            r_unset = self._risk_label(broker, 97)
            self.assertEqual(r_unset["risk_level"], "low")
            self.assertFalse(r_unset["labelled"])
            self.assertEqual(self.forge.proposals[97]["labels"], ["risk:low"])

        # 3. Failing to post kube-agents/auto-merge commit status holds back kube-agents:auto-merge
        self.forge.fail_status_contexts.add(vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT)
        try:
            with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
                r_st_fail = self._risk_label(broker, 97)
                self.assertFalse(r_st_fail["labelled"])
                self.assertNotIn("kube-agents:auto-merge", self.forge.proposals[97]["labels"])
        finally:
            self.forge.fail_status_contexts.clear()

        # 4. Unexpected KeyError inside classifier fails closed to risk:unknown and strips stale auto-merge
        self.forge.proposals[97]["labels"] = ["risk:low", "kube-agents:auto-merge"]
        with (
            mock.patch.object(vcs_broker.risk_classifier, "classify_git_range", side_effect=KeyError("boom")),
            mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True),
        ):
            r_exc = self._risk_label(broker, 97)
            self.assertEqual(r_exc["risk_level"], "unknown")
            self.assertFalse(r_exc["labelled"])
            self.assertEqual(self.forge.proposals[97]["labels"], ["risk:unknown"])

        # 5. Deeply diverged branch (>64 commits on main) deepens shallow fetch cleanly
        subprocess.run(["git", "checkout", "-q", "main"], cwd=self.work, check=True)
        for idx in range(70):
            (self.work / "README.md").write_text(f"tick {idx}\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=self.work, check=True)
            subprocess.run(["git", "commit", "-q", "-m", f"tick {idx}"], cwd=self.work, check=True)
        subprocess.run(["git", "push", "-q", "origin", "main"], cwd=self.work, check=True)
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            r_deep = self._risk_label(broker, 97)
            self.assertEqual(r_deep["risk_level"], "low")
            self.assertTrue(r_deep["labelled"])
            self.assertEqual(sorted(self.forge.proposals[97]["labels"]), ["kube-agents:auto-merge", "risk:low"])

    def test_commit_statuses_reach_text_label_and_labelless_forges_without_touching_labels(self) -> None:
        """Forges where text_sets_labels=True or labels=False still receive SHA-bound commit statuses on create and publish."""
        sha = self._push_branch(
            "platform-agent/status-only",
            {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        for mode_name, has_labels, text_sets in (("text-labels", True, True), ("no-labels", False, False)):
            with self.subTest(mode=mode_name):
                self.forge.labels = has_labels
                # The broker reads the label answer of the class of the forge,
                # so the answer is on the class to the end of the test.
                answer_of_the_class = mock.patch.object(_FakeForge, "text_sets_labels", text_sets)
                answer_of_the_class.start()
                self.addCleanup(answer_of_the_class.stop)
                self.forge.statuses.clear()
                self.forge.label_adds.clear()
                self.forge.ensured_labels.clear()
                self.forge.proposals[110] = {
                    "number": 110,
                    "state": "open",
                    "author": "kube-agents-bot",
                    "source": "platform-agent/status-only",
                    "sourceRepo": "acme/infra",
                    "sourceRevision": sha,
                    "target": "main",
                    "labels": [],
                }
                broker = self._make_broker(switch="on", auto_label_risk=True)
                with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
                    res = self._risk_label(broker, 110)
                    cls_res = broker.proposal_classify_risk({"repository": "acme/infra", "number": 110})
                self.assertEqual(res["risk_level"], "low")
                self.assertTrue(res["commit_status_posted"])
                self.assertTrue(res["automerge_status_posted"])
                self.assertFalse(res["labelled"])
                self.assertIsNone(res["risk_label"])
                self.assertEqual(self.forge.label_adds, [])
                self.assertEqual(self.forge.ensured_labels, [])
                self.assertIn((sha, vcs_broker.RISK_VERDICT_STATUS_CONTEXT), self.forge.statuses)
                self.assertEqual(
                    self.forge.statuses[(sha, vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT)][0],
                    "success",
                )
                self.assertTrue(cls_res["automerge"]["eligible_for_automerge"])
                self.assertIsNone(cls_res["automerge"]["would_label"])
                # `_drop_practice_label` still collects open proposal numbers for status re-evaluation on `publish`
                bound = broker._bind({"repository": "acme/infra"})
                self.assertEqual(broker._drop_practice_label(bound, "platform-agent/status-only"), [110])
        self.forge.labels = True

    def test_a_carried_risk_label_comes_off_by_the_label_answer_of_the_class(self) -> None:
        """`proposal_risk_label` reads `text_sets_labels` of the class of the forge: the object has the other answer."""
        sha = self._push_branch(
            "platform-agent/carried-label",
            {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        for of_the_class, removed in ((True, []), (False, [(111, ["risk:high"])])):
            with self.subTest(of_the_class=of_the_class):
                self.forge.text_sets_labels = not of_the_class
                self.forge.label_removes.clear()
                self.forge.proposals[111] = {
                    "number": 111,
                    "state": "open",
                    "author": "kube-agents-bot",
                    "source": "platform-agent/carried-label",
                    "sourceRepo": "acme/infra",
                    "sourceRevision": sha,
                    "target": "main",
                    "labels": ["risk:high"],
                }
                broker = self._make_broker(switch="on", auto_label_risk=True)
                with (
                    mock.patch.object(_FakeForge, "text_sets_labels", of_the_class),
                    mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True),
                ):
                    self._risk_label(broker, 111)
                self.assertEqual(removed, self.forge.label_removes)

    # -- read-first revocation of the green auto-merge status -----------------

    FORGE_MODES = (
        # name, labels, text_sets_labels
        ("text-labels", True, True),
        ("no-labels", False, False),
        ("broker-labels", True, False),
    )

    def _revocation_proposal(self, number: int, branch: str) -> tuple[str, str]:
        sha = self._push_branch(branch, {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")})
        self.forge.proposals[number] = {
            "number": number,
            "state": "open",
            "author": "kube-agents-bot",
            "source": branch,
            "sourceRepo": "acme/infra",
            "sourceRevision": sha,
            "target": "main",
            "labels": [],
        }
        return (sha, vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT)

    def _restore_forge(self) -> None:
        self.forge.labels = True
        _FakeForge.text_sets_labels = False
        self.forge.fail_status_reads = False
        self.forge.fail_status_contexts.clear()

    def _set_forge_mode(self, has_labels: bool, text_sets: bool) -> None:
        self.forge.labels = has_labels
        # The broker reads the label answer of the class of the forge;
        # `_restore_forge`, which every caller registers, sets it back.
        _FakeForge.text_sets_labels = text_sets

    def _automerge_posts(self) -> list[str]:
        return [c["state"] for c in self.forge.status_calls if c["context"] == vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT]

    def _refusals(self, judge: Any) -> tuple[tuple[str, Any, str], ...]:
        """Three ways the install stops granting: `judge(dial)` runs one judgement under each."""
        env_no_ceiling = {k: v for k, v in os.environ.items() if k != "KUBEAGENTS_AUTOMERGE_MAX_RISK"}
        deny_dev = AUTOMATION_LOW_TEST_MEDIUM_DEV.replace("environments: [prod]", "environments: [dev, prod]")

        def by_dial() -> dict[str, Any]:
            return judge(False)

        def by_unset_ceiling() -> dict[str, Any]:
            with mock.patch.dict(os.environ, env_no_ceiling, clear=True):
                return judge(True)

        def by_rules_deny() -> dict[str, Any]:
            self._push_branch("main", {".kube-agents/automation.yaml": deny_dev}, base="main")
            try:
                return judge(True)
            finally:
                self._push_branch("main", {".kube-agents/automation.yaml": AUTOMATION_LOW_TEST_MEDIUM_DEV}, base="main")

        return (
            ("dial", by_dial, vcs_broker.DIAL_BELOW_AUTOMERGE_REASON),
            ("max-risk-unset", by_unset_ceiling, "KUBEAGENTS_AUTOMERGE_MAX_RISK"),
            ("rules-deny", by_rules_deny, "does not allow this change"),
        )

    def _grant_green(self, number: int, am_key: tuple[str, str]) -> None:
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            self.assertTrue(self._risk_label(self._make_broker(switch="on"), number)["automerge_status_posted"])
        self.assertEqual(self.forge.statuses[am_key][0], "success")

    def _strip_automerge_label(self, number: int) -> None:
        """The label an earlier judgement (the audit's) already took off."""
        self.forge.proposals[number]["labels"] = [
            lbl for lbl in self.forge.proposals[number]["labels"] if lbl != automerge_eligibility.AUTOMERGE_LABEL
        ]

    def test_risk_label_refusal_takes_back_a_green_status_it_reads_on_the_head(self) -> None:
        """Dial, rules or an unset ceiling: the green status goes pending with no label to say it is there."""
        self.addCleanup(self._restore_forge)
        am_key = self._revocation_proposal(111, "platform-agent/read-first-revoke")

        def judge(dial: bool) -> dict[str, Any]:
            with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=dial):
                return self._risk_label(self._make_broker(switch="on"), 111)

        for mode_name, has_labels, text_sets in self.FORGE_MODES:
            self._set_forge_mode(has_labels, text_sets)
            for refusal_name, refuse, reason_part in self._refusals(judge):
                with self.subTest(mode=mode_name, refusal=refusal_name):
                    self._grant_green(111, am_key)
                    self._strip_automerge_label(111)
                    res = refuse()
                    self.assertFalse(res["labelled"])
                    self.assertFalse(res["automerge_status_posted"])
                    am_state, am_desc = self.forge.statuses[am_key]
                    self.assertEqual(am_state, "pending")
                    self.assertTrue(am_desc.startswith("held: "), am_desc)
                    self.assertIn(reason_part, am_desc)
                    self.assertLessEqual(len(am_desc), vcs_broker._MAX_STATUS_DESC_LEN)
                    self.assertNotIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[111]["labels"])
                    # The next judgement reads `pending` and posts nothing more.
                    before = len(self._automerge_posts())
                    refuse()
                    self.assertEqual(len(self._automerge_posts()), before)

    def test_risk_label_switch_left_on_takes_back_a_green_status(self) -> None:
        """`practice` and `off` grant no green status, so one an earlier `on` left is taken back."""
        self.addCleanup(self._restore_forge)
        am_key = self._revocation_proposal(114, "platform-agent/read-first-switch")
        for mode_name, has_labels, text_sets in self.FORGE_MODES:
            self._set_forge_mode(has_labels, text_sets)
            for switch in ("practice", "off"):
                with self.subTest(mode=mode_name, switch=switch):
                    self._grant_green(114, am_key)
                    self._strip_automerge_label(114)
                    with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
                        res = self._risk_label(self._make_broker(switch=switch), 114)
                    self.assertFalse(res["automerge_status_posted"])
                    am_state, am_desc = self.forge.statuses[am_key]
                    self.assertEqual(am_state, "pending")
                    self.assertIn(f"KUBEAGENTS_AUTOMERGE is {switch}", am_desc)

    def test_risk_label_refusal_posts_nothing_on_a_head_that_is_not_green(self) -> None:
        """Never green, or already pending: no `pending` is posted, on any forge under any switch."""
        self.addCleanup(self._restore_forge)
        am_key = self._revocation_proposal(112, "platform-agent/read-first-never-green")
        held = ("pending", "held: earlier")
        for mode_name, has_labels, text_sets in self.FORGE_MODES:
            for switch in ("on", "practice", "off"):
                for standing in (None, held):
                    with self.subTest(mode=mode_name, switch=switch, standing=standing):
                        self._set_forge_mode(has_labels, text_sets)
                        self.forge.statuses.clear()
                        self.forge.status_calls.clear()
                        self.forge.status_reads.clear()
                        self.forge.proposals[112]["labels"] = []
                        if standing is not None:
                            self.forge.statuses[am_key] = standing
                        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=False):
                            res = self._risk_label(self._make_broker(switch=switch), 112)
                        self.assertFalse(res["automerge_status_posted"])
                        self.assertEqual(self._automerge_posts(), [])
                        self.assertEqual(self.forge.statuses.get(am_key), standing)
                        self.assertIn(am_key, self.forge.status_reads)

    def test_risk_label_status_read_or_post_failure_does_not_raise(self) -> None:
        self.addCleanup(self._restore_forge)
        am_key = self._revocation_proposal(113, "platform-agent/read-first-fails")
        for mode_name, has_labels, text_sets in self.FORGE_MODES:
            self._set_forge_mode(has_labels, text_sets)
            for failure in ("read", "post"):
                with self.subTest(mode=mode_name, failure=failure):
                    self._grant_green(113, am_key)
                    self._strip_automerge_label(113)
                    self.forge.status_calls.clear()
                    if failure == "read":
                        self.forge.fail_status_reads = True
                    else:
                        self.forge.fail_status_contexts.add(vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT)
                    try:
                        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=False):
                            res = self._risk_label(self._make_broker(switch="on"), 113)
                    finally:
                        self.forge.fail_status_reads = False
                        self.forge.fail_status_contexts.clear()
                    self.assertFalse(res["labelled"])
                    self.assertFalse(res["automerge_status_posted"])
                    # Unread, nothing is posted; unposted, the old status stands.
                    self.assertEqual(self._automerge_posts(), [])
                    self.assertEqual(self.forge.statuses[am_key][0], "success")

    def test_risk_label_carried_label_is_revoked_without_a_status_read(self) -> None:
        """The label-carried path is as it was: label off, `pending` on, even when the status cannot be read."""
        self.addCleanup(self._restore_forge)
        am_key = self._revocation_proposal(115, "platform-agent/read-first-label-carried")
        self._grant_green(115, am_key)
        self.assertIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[115]["labels"])
        self.forge.fail_status_reads = True
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=False):
            res = self._risk_label(self._make_broker(switch="on"), 115)
        self.assertFalse(res["labelled"])
        self.assertNotIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[115]["labels"])
        self.assertEqual(
            self.forge.statuses[am_key],
            ("pending", f"held: {vcs_broker.DIAL_BELOW_AUTOMERGE_REASON}"[: vcs_broker._MAX_STATUS_DESC_LEN]),
        )

    def _practice(self, number: int, *, switch: str = "on", dial: bool = True) -> dict[str, Any]:
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=dial):
            return self._make_broker(switch=switch).proposal_practice_label({"repository": "acme/infra", "number": number})

    def test_practice_label_refusal_takes_back_a_green_status_on_a_label_forge(self) -> None:
        """The audit's judgement runs first: it takes the label off and the green status with it."""
        self.addCleanup(self._restore_forge)
        am_key = self._revocation_proposal(116, "platform-agent/read-first-practice")

        def judge(dial: bool) -> dict[str, Any]:
            return self._practice(116, dial=dial)

        def risk_judge(dial: bool) -> dict[str, Any]:
            with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=dial):
                return self._risk_label(self._make_broker(switch="on"), 116)

        for (refusal_name, refuse, reason_part), (_, refuse_risk, _) in zip(self._refusals(judge), self._refusals(risk_judge)):
            with self.subTest(refusal=refusal_name):
                self._grant_green(116, am_key)
                self.assertIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[116]["labels"])
                # While everything still grants, the audit leaves label and status alone.
                self.assertTrue(self._practice(116)["labelled"])
                self.assertEqual(self.forge.statuses[am_key][0], "success")
                res = refuse()
                self.assertFalse(res["labelled"])
                self.assertNotIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[116]["labels"])
                am_state, am_desc = self.forge.statuses[am_key]
                self.assertEqual(am_state, "pending")
                self.assertTrue(am_desc.startswith(vcs_broker.DM_STATUS_HELD_PREFIX), am_desc)
                self.assertIn(reason_part, am_desc)
                self.assertLessEqual(len(am_desc), vcs_broker._MAX_STATUS_DESC_LEN)
                # The later `proposal-risk-label` judgement finds it pending and adds nothing.
                before = len(self._automerge_posts())
                self.assertFalse(refuse_risk()["labelled"])
                self.assertEqual(len(self._automerge_posts()), before)
                self.assertEqual(self.forge.statuses[am_key][0], "pending")

    def test_practice_label_takes_back_a_green_status_on_a_status_only_forge_for_install_wide_holds(self) -> None:
        """No label is the broker's there and the rules are not judged: only what holds every proposal revokes."""
        self.addCleanup(self._restore_forge)
        am_key = self._revocation_proposal(117, "platform-agent/read-first-practice-status-only")
        env_no_ceiling = {k: v for k, v in os.environ.items() if k != "KUBEAGENTS_AUTOMERGE_MAX_RISK"}
        for mode_name, has_labels, text_sets in self.FORGE_MODES[:2]:
            self._set_forge_mode(has_labels, text_sets)
            with self.subTest(mode=mode_name, hold="none"):
                self._grant_green(117, am_key)
                self.assertFalse(self._practice(117)["labelled"])
                self.assertEqual(self.forge.statuses[am_key][0], "success")
            for hold, switch, dial, env, reason_part in (
                ("dial", "on", False, None, vcs_broker.DIAL_BELOW_AUTOMERGE_REASON),
                ("max-risk-unset", "on", True, env_no_ceiling, "KUBEAGENTS_AUTOMERGE_MAX_RISK"),
                ("draft", "on", True, {**os.environ, vcs_broker.PROPOSAL_DRAFT_ENV: "on"}, vcs_broker.DRAFT_MODE_AUTOMERGE_REASON[:60]),
                ("switch-practice", "practice", True, None, "KUBEAGENTS_AUTOMERGE is practice"),
                ("switch-off", "off", True, None, "KUBEAGENTS_AUTOMERGE is off"),
            ):
                with self.subTest(mode=mode_name, hold=hold):
                    self._grant_green(117, am_key)
                    with mock.patch.dict(os.environ, env if env is not None else dict(os.environ), clear=True):
                        res = self._practice(117, switch=switch, dial=dial)
                    self.assertFalse(res["labelled"])
                    am_state, am_desc = self.forge.statuses[am_key]
                    self.assertEqual(am_state, "pending")
                    self.assertTrue(am_desc.startswith(vcs_broker.DM_STATUS_HELD_PREFIX), am_desc)
                    self.assertIn(reason_part, am_desc)
                    self.assertEqual(self.forge.label_adds, [])

    def test_practice_label_switch_left_on_takes_back_a_green_status_on_a_label_forge(self) -> None:
        self.addCleanup(self._restore_forge)
        am_key = self._revocation_proposal(118, "platform-agent/read-first-practice-switch")
        for switch in ("practice", "off"):
            with self.subTest(switch=switch):
                self._grant_green(118, am_key)
                self._practice(118, switch=switch)
                self.assertNotIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[118]["labels"])
                am_state, am_desc = self.forge.statuses[am_key]
                self.assertEqual(am_state, "pending")
                self.assertIn(f"KUBEAGENTS_AUTOMERGE is {switch}", am_desc)

    def test_practice_label_refusal_posts_nothing_on_a_head_that_is_not_green(self) -> None:
        self.addCleanup(self._restore_forge)
        am_key = self._revocation_proposal(119, "platform-agent/read-first-practice-never-green")
        held = ("pending", "held: earlier")
        for mode_name, has_labels, text_sets in self.FORGE_MODES:
            for switch in ("on", "practice", "off"):
                for standing in (None, held):
                    with self.subTest(mode=mode_name, switch=switch, standing=standing):
                        self._set_forge_mode(has_labels, text_sets)
                        self.forge.statuses.clear()
                        self.forge.status_calls.clear()
                        self.forge.status_reads.clear()
                        self.forge.proposals[119]["labels"] = []
                        if standing is not None:
                            self.forge.statuses[am_key] = standing
                        res = self._practice(119, switch=switch, dial=False)
                        self.assertFalse(res["label"] == automerge_eligibility.AUTOMERGE_LABEL)
                        self.assertEqual(self._automerge_posts(), [])
                        self.assertEqual(self.forge.statuses.get(am_key), standing)
                        self.assertIn(am_key, self.forge.status_reads)

    def test_practice_label_status_read_or_post_failure_does_not_raise(self) -> None:
        self.addCleanup(self._restore_forge)
        am_key = self._revocation_proposal(120, "platform-agent/read-first-practice-fails")
        for mode_name, has_labels, text_sets in self.FORGE_MODES:
            self._set_forge_mode(has_labels, text_sets)
            for failure in ("read", "post"):
                with self.subTest(mode=mode_name, failure=failure):
                    self._grant_green(120, am_key)
                    self.forge.status_calls.clear()
                    if failure == "read":
                        self.forge.fail_status_reads = True
                    else:
                        self.forge.fail_status_contexts.add(vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT)
                    try:
                        res = self._practice(120, dial=False)
                    finally:
                        self.forge.fail_status_reads = False
                        self.forge.fail_status_contexts.clear()
                    self.assertFalse(res["labelled"])
                    # A carried label is taken off, so its status goes without the read.
                    carried_label = has_labels and not text_sets and failure == "read"
                    self.assertEqual(self._automerge_posts(), ["pending"] if carried_label else [])
                    self.assertEqual(self.forge.statuses[am_key][0], "pending" if carried_label else "success")

    def test_practice_label_takes_back_a_carried_label_and_its_status_when_the_status_read_fails(self) -> None:
        """The label comes off first, so the green status must not wait on a read that fails."""
        self.addCleanup(self._restore_forge)
        am_key = self._revocation_proposal(124, "platform-agent/carried-label-read-fails")
        self._grant_green(124, am_key)
        self.assertIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[124]["labels"])
        self.forge.status_calls.clear()
        self.forge.status_reads.clear()
        self.forge.fail_status_reads = True
        try:
            res = self._practice(124, dial=False)
        finally:
            self.forge.fail_status_reads = False
        self.assertFalse(res["labelled"])
        self.assertNotIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[124]["labels"])
        self.assertEqual(self._automerge_posts(), ["pending"])
        am_state, am_desc = self.forge.statuses[am_key]
        self.assertEqual(am_state, "pending")
        self.assertIn(vcs_broker.DIAL_BELOW_AUTOMERGE_REASON, am_desc)
        # The carried label stands in for the read.
        self.assertNotIn(am_key, self.forge.status_reads)

    def test_practice_label_reads_the_status_of_a_recipe_fix_that_carries_the_label(self) -> None:
        """A recipe's fix carries the label and no status: a failed read leaves it with no first `pending`."""
        self.addCleanup(self._restore_forge)
        am_key = self._revocation_proposal(125, "platform-agent/carried-label-recipe-fix")
        self.forge.proposals[125]["labels"] = [automerge_eligibility.AUTOMERGE_LABEL]
        self.forge.statuses.pop(am_key, None)
        self.forge.status_calls.clear()
        self.forge.fail_status_reads = True
        try:
            with mock.patch.object(vcs_broker.VcsBroker, "_is_recognized_recipe_proposal", return_value=True):
                res = self._practice(125, dial=False)
        finally:
            self.forge.fail_status_reads = False
        self.assertFalse(res["labelled"])
        self.assertNotIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[125]["labels"])
        self.assertEqual(self._automerge_posts(), [])
        self.assertNotIn(am_key, self.forge.statuses)

    def test_practice_label_reads_the_status_where_a_comment_can_set_the_label(self) -> None:
        """Where text sets labels a carried label is anyone's: the read still decides, and a head never green gets no `pending`."""
        self.addCleanup(self._restore_forge)
        am_key = self._revocation_proposal(126, "platform-agent/carried-label-text-forge")
        self._set_forge_mode(True, True)
        for read_fails in (True, False):
            with self.subTest(read_fails=read_fails):
                self.forge.proposals[126]["labels"] = [automerge_eligibility.AUTOMERGE_LABEL]
                self.forge.statuses.pop(am_key, None)
                self.forge.status_calls.clear()
                self.forge.status_reads.clear()
                self.forge.fail_status_reads = read_fails
                try:
                    res = self._practice(126, dial=False)
                finally:
                    self.forge.fail_status_reads = False
                self.assertFalse(res["labelled"])
                self.assertIn(am_key, self.forge.status_reads)
                self.assertEqual(self._automerge_posts(), [])
                self.assertNotIn(am_key, self.forge.statuses)

    def test_risk_label_provenance_refusal_takes_back_a_green_status(self) -> None:
        """Retargeted off the base branch with the same head: refused before the rules, and the green status goes."""
        self.addCleanup(self._restore_forge)
        am_key = self._revocation_proposal(121, "platform-agent/read-first-retargeted")
        self.addCleanup(self.forge.proposals[121].update, {"target": "main", "state": "open"})
        for mode_name, has_labels, text_sets in self.FORGE_MODES:
            self._set_forge_mode(has_labels, text_sets)
            with self.subTest(mode=mode_name, refusal="retargeted"):
                self._grant_green(121, am_key)
                self._strip_automerge_label(121)
                self.forge.proposals[121]["target"] = "release"
                with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
                    res = self._risk_label(self._make_broker(switch="on"), 121)
                self.forge.proposals[121]["target"] = "main"
                self.assertFalse(res["labelled"])
                self.assertFalse(res["automerge_status_posted"])
                am_state, am_desc = self.forge.statuses[am_key]
                self.assertEqual(am_state, "pending")
                self.assertTrue(am_desc.startswith(vcs_broker.DM_STATUS_HELD_PREFIX), am_desc)
                self.assertIn("does not target the repository's base branch", am_desc)
            with self.subTest(mode=mode_name, refusal="base-unread"):
                # The base branch could not be read: that is no retarget, and nothing is taken back.
                self._grant_green(121, am_key)
                self._strip_automerge_label(121)
                self.forge.status_calls.clear()
                broker = self._make_broker(switch="on")
                unread = vcs_broker.WorkspaceError("base lookup failed", status=502, code="FORGE_CALL_FAILED")
                with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True), \
                        mock.patch.object(broker, "_practice_base", side_effect=unread):
                    res = self._risk_label(broker, 121)
                self.assertFalse(res["automerge_status_posted"])
                self.assertEqual(self._automerge_posts(), [])
                self.assertEqual(self.forge.statuses[am_key][0], "success")
            with self.subTest(mode=mode_name, refusal="not-open"):
                # A proposal that is no longer open is refused too, and its head gets no `pending`.
                self._grant_green(121, am_key)
                self._strip_automerge_label(121)
                self.forge.status_calls.clear()
                self.forge.proposals[121]["state"] = "merged"
                with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
                    res = self._risk_label(self._make_broker(switch="on"), 121)
                self.forge.proposals[121]["state"] = "open"
                self.assertFalse(res["automerge_status_posted"])
                self.assertEqual(self._automerge_posts(), [])
                self.assertEqual(self.forge.statuses[am_key][0], "success")

    def test_risk_label_base_refusal_takes_back_a_carried_label_and_its_status_when_the_status_read_fails(self) -> None:
        """Refused for its base branch, the carried label comes off: its status must not wait on a read that fails."""
        self.addCleanup(self._restore_forge)
        am_key = self._revocation_proposal(128, "platform-agent/carried-label-retargeted")
        self.addCleanup(self.forge.proposals[128].update, {"target": "main"})
        unread = vcs_broker.WorkspaceError("base lookup failed", status=502, code="FORGE_CALL_FAILED")
        for refusal in ("retargeted", "base-unread"):
            with self.subTest(refusal=refusal):
                self._grant_green(128, am_key)
                self.assertIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[128]["labels"])
                self.forge.status_calls.clear()
                self.forge.status_reads.clear()
                broker = self._make_broker(switch="on")
                self.forge.fail_status_reads = True
                try:
                    with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
                        if refusal == "retargeted":
                            self.forge.proposals[128]["target"] = "release"
                            res = self._risk_label(broker, 128)
                        else:
                            with mock.patch.object(broker, "_practice_base", side_effect=unread):
                                res = self._risk_label(broker, 128)
                finally:
                    self.forge.fail_status_reads = False
                    self.forge.proposals[128]["target"] = "main"
                self.assertFalse(res["labelled"])
                self.assertNotIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[128]["labels"])
                self.assertEqual(self._automerge_posts(), ["pending"])
                am_state, am_desc = self.forge.statuses[am_key]
                self.assertEqual(am_state, "pending")
                self.assertIn("does not target the repository's base branch", am_desc)
                # The carried label stands in for the read.
                self.assertNotIn(am_key, self.forge.status_reads)

    def test_practice_label_reads_the_status_of_a_proposal_that_is_not_this_credentials_own(self) -> None:
        """Someone else's proposal was never granted a green status here: a label put on it gets no first `pending`."""
        self.addCleanup(self._restore_forge)
        am_key = self._revocation_proposal(129, "platform-agent/carried-label-not-own")
        self.addCleanup(self.forge.proposals[129].update, {"author": "kube-agents-bot", "sourceRepo": "acme/infra"})
        others = (("author", {"author": "a-collaborator"}), ("fork", {"sourceRepo": "someone/infra"}))
        for name, change in others:
            for switch in ("on", "off"):
                for read_fails in (True, False):
                    with self.subTest(other=name, switch=switch, read_fails=read_fails):
                        self.forge.proposals[129].update({"author": "kube-agents-bot", "sourceRepo": "acme/infra"})
                        self.forge.proposals[129].update(change)
                        self.forge.proposals[129]["labels"] = [automerge_eligibility.AUTOMERGE_LABEL]
                        self.forge.statuses.pop(am_key, None)
                        self.forge.status_calls.clear()
                        self.forge.status_reads.clear()
                        self.forge.fail_status_reads = read_fails
                        try:
                            res = self._practice(129, switch=switch)
                        finally:
                            self.forge.fail_status_reads = False
                        self.assertFalse(res["labelled"])
                        self.assertNotIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[129]["labels"])
                        self.assertIn(am_key, self.forge.status_reads)
                        self.assertEqual(self._automerge_posts(), [])
                        self.assertNotIn(am_key, self.forge.statuses)

    def test_practice_label_off_or_a_schedule_takes_back_a_carried_label_when_the_status_read_fails(self) -> None:
        """Off, and a schedule's proposal, take the carried label off too: the status does not wait on a failed read."""
        self.addCleanup(self._restore_forge)
        am_key = self._revocation_proposal(130, "platform-agent/carried-label-switch-off")
        schedule = mock.patch.object(vcs_broker, "schedule_label_refusal", return_value="the head branch is a schedule's")
        for name, switch, words in (
            ("off", "off", "KUBEAGENTS_AUTOMERGE is off"),
            ("schedule", "on", "the head branch is a schedule's"),
        ):
            with self.subTest(refusal=name):
                self._grant_green(130, am_key)
                self.assertIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[130]["labels"])
                self.forge.status_calls.clear()
                self.forge.status_reads.clear()
                self.forge.fail_status_reads = True
                try:
                    if name == "schedule":
                        with schedule:
                            res = self._practice(130, switch=switch)
                    else:
                        res = self._practice(130, switch=switch)
                finally:
                    self.forge.fail_status_reads = False
                self.assertFalse(res["labelled"])
                self.assertNotIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[130]["labels"])
                self.assertEqual(self._automerge_posts(), ["pending"])
                am_state, am_desc = self.forge.statuses[am_key]
                self.assertEqual(am_state, "pending")
                self.assertIn(words, am_desc)
                self.assertNotIn(am_key, self.forge.status_reads)
        with self.subTest(refusal="off", recipe=True):
            # A recipe's fix carries the label and no status: off reads its head, and a failed read posts nothing.
            self.forge.proposals[130]["labels"] = [automerge_eligibility.AUTOMERGE_LABEL]
            self.forge.statuses.pop(am_key, None)
            self.forge.status_calls.clear()
            self.forge.status_reads.clear()
            self.forge.fail_status_reads = True
            try:
                with mock.patch.object(vcs_broker.VcsBroker, "_is_recognized_recipe_proposal", return_value=True):
                    self._practice(130, switch="off")
            finally:
                self.forge.fail_status_reads = False
            self.assertEqual(self._automerge_posts(), [])
            self.assertNotIn(am_key, self.forge.statuses)
            self.assertIn(am_key, self.forge.status_reads)

    def test_practice_label_takes_back_a_carried_label_when_the_owner_or_diff_read_fails_too(self) -> None:
        """A failed read of who owns the proposal, or of its diff, answers nothing: the status still goes `pending` unread."""
        self.addCleanup(self._restore_forge)
        am_key = self._revocation_proposal(131, "platform-agent/carried-label-owner-unread")
        down = vcs_broker.WorkspaceError("whoami failed", status=502, code="FORGE_CALL_FAILED")
        schedule = mock.patch.object(vcs_broker, "schedule_label_refusal", return_value="the head branch is a schedule's")
        viewer_fails = mock.patch.object(vcs_broker.VcsBroker, "_viewer", side_effect=down)
        recipe_fails = mock.patch.object(vcs_broker.VcsBroker, "_is_recognized_recipe_proposal", side_effect=down)
        cases = (
            ("on", "viewer", "on", False, (viewer_fails,)),
            ("off", "viewer", "off", True, (viewer_fails,)),
            ("off", "recipe-check", "off", True, (recipe_fails,)),
            ("schedule", "viewer", "on", True, (schedule, viewer_fails)),
            ("schedule", "recipe-check", "on", True, (schedule, recipe_fails)),
        )
        for name, failed, switch, dial, patches in cases:
            with self.subTest(refusal=name, failed=failed):
                self._grant_green(131, am_key)
                self.assertIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[131]["labels"])
                self.forge.status_calls.clear()
                self.forge.status_reads.clear()
                self.forge.fail_status_reads = True
                try:
                    with contextlib.ExitStack() as stack:
                        for patch in patches:
                            stack.enter_context(patch)
                        res = self._practice(131, switch=switch, dial=dial)
                finally:
                    self.forge.fail_status_reads = False
                self.assertFalse(res["labelled"])
                self.assertNotIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[131]["labels"])
                self.assertEqual(self._automerge_posts(), ["pending"])
                self.assertEqual(self.forge.statuses[am_key][0], "pending")
                self.assertNotIn(am_key, self.forge.status_reads)

    def test_risk_label_base_refusal_reads_the_status_of_a_recipe_fix_that_carries_the_label(self) -> None:
        """A recipe's fix carries the label and no status: refused for its base branch, it gets no first `pending`."""
        self.addCleanup(self._restore_forge)
        am_key = self._revocation_proposal(132, "platform-agent/carried-label-recipe-retargeted")
        self.addCleanup(self.forge.proposals[132].update, {"target": "main"})
        unread = vcs_broker.WorkspaceError("base lookup failed", status=502, code="FORGE_CALL_FAILED")
        for refusal, reads in (("retargeted", True), ("base-unread", False)):
            for read_fails in (True, False):
                with self.subTest(refusal=refusal, read_fails=read_fails):
                    self.forge.proposals[132]["labels"] = [automerge_eligibility.AUTOMERGE_LABEL]
                    self.forge.statuses.pop(am_key, None)
                    self.forge.status_calls.clear()
                    self.forge.status_reads.clear()
                    broker = self._make_broker(switch="on")
                    self.forge.fail_status_reads = read_fails
                    try:
                        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True), \
                                mock.patch.object(vcs_broker.VcsBroker, "_is_recognized_recipe_proposal", return_value=True):
                            if refusal == "retargeted":
                                self.forge.proposals[132]["target"] = "release"
                                res = self._risk_label(broker, 132)
                            else:
                                with mock.patch.object(broker, "_practice_base", side_effect=unread):
                                    res = self._risk_label(broker, 132)
                    finally:
                        self.forge.fail_status_reads = False
                        self.forge.proposals[132]["target"] = "main"
                    self.assertFalse(res["labelled"])
                    self.assertNotIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[132]["labels"])
                    self.assertEqual(self._automerge_posts(), [])
                    self.assertNotIn(am_key, self.forge.statuses)
                    self.assertEqual(am_key in self.forge.status_reads, reads)

    def test_practice_label_posts_nothing_on_a_head_that_merged_while_it_was_judged(self) -> None:
        """No label carried or added: the proposal is read again before `pending` goes on its head."""
        self.addCleanup(self._restore_forge)
        am_key = self._revocation_proposal(122, "platform-agent/read-first-practice-merged")
        self.addCleanup(self.forge.proposals[122].update, {"state": "open"})
        read_status = self.forge.commit_status_get

        def merged_after_the_read(api: Any, repo: str, payload: dict[str, Any]) -> dict[str, Any]:
            answer = read_status(api, repo, payload)
            self.forge.proposals[122]["state"] = "merged"
            return answer

        for mode_name, has_labels, text_sets in self.FORGE_MODES:
            self._set_forge_mode(has_labels, text_sets)
            with self.subTest(mode=mode_name):
                self._grant_green(122, am_key)
                self._strip_automerge_label(122)
                self.forge.status_calls.clear()
                with mock.patch.object(self.forge, "commit_status_get", merged_after_the_read):
                    self._practice(122, switch="off")
                self.forge.proposals[122]["state"] = "open"
                self.assertEqual(self._automerge_posts(), [])
                self.assertEqual(self.forge.statuses[am_key][0], "success")
                # Still open, the same judgement takes it back.
                self._practice(122, switch="off")
                self.assertEqual(self.forge.statuses[am_key][0], "pending")

    def test_practice_label_take_back_does_not_name_a_recipe_refusal_the_rules_did_not_judge(self) -> None:
        """Retargeted, the risk rules are not judged again: the status says so, not that a budget file is missing."""
        self.addCleanup(self._restore_forge)
        am_key = self._revocation_proposal(123, "platform-agent/read-first-practice-retargeted")
        self.addCleanup(self.forge.proposals[123].update, {"target": "main"})
        self._grant_green(123, am_key)
        self.forge.proposals[123]["target"] = "release"
        res = self._practice(123)
        self.assertFalse(res["labelled"])
        self.assertNotIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[123]["labels"])
        self.assertEqual(
            self.forge.statuses[am_key],
            ("pending", f"{vcs_broker.DM_STATUS_HELD_PREFIX}{vcs_broker.AUTOMERGE_NOT_REJUDGED_REASON}"),
        )

    def test_pod_restarting_and_runtime_medium_edits_withheld_from_automerge(self) -> None:
        """Pod-restarting image/resource edits and runtime-risky medium edits never receive auto-merge."""
        cm_base = "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: app-cm\n  namespace: shop\ndata:\n  MODE: fast\n"
        self._push_branch("main", {"clusters/dev-c1/cm.yaml": cm_base}, base="main")
        cases = (
            ("img-bump", {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("v1.0.0", "v1.0.1")}, "low", "disruptive", "easy"),
            ("res-bump", {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace('cpu: "100m"', 'cpu: "150m"')}, "low", "disruptive", "easy"),
            ("res-reduce", {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace('cpu: "100m"', 'cpu: "80m"')}, "medium", "disruptive", "moderate"),
            ("scale-down", {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 2")}, "medium", "non_disruptive", "moderate"),
            ("cm-mod", {"clusters/dev-c1/cm.yaml": cm_base.replace("MODE: fast", "MODE: slow")}, "medium", "non_disruptive", "moderate"),
        )
        broker = self._make_broker(switch="on")
        for idx, (slug, edits, exp_level, exp_disrupt, exp_revert) in enumerate(cases, start=120):
            with self.subTest(case=slug):
                sha = self._push_branch(f"platform-agent/{slug}", edits)
                self.forge.proposals[idx] = {
                    "number": idx,
                    "state": "open",
                    "author": "kube-agents-bot",
                    "source": f"platform-agent/{slug}",
                    "sourceRepo": "acme/infra",
                    "sourceRevision": sha,
                    "target": "main",
                    "labels": [],
                }
                with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
                    res = self._risk_label(broker, idx)
                self.assertEqual(res["risk_level"], exp_level)
                self.assertEqual(res["disruptiveness"], exp_disrupt)
                self.assertEqual(res["revertability"], exp_revert)
                self.assertFalse(res["labelled"], f"{slug} must not auto-merge")
                self.assertNotIn("kube-agents:auto-merge", self.forge.proposals[idx]["labels"])

    def test_edit_manifest_recipe_pr_never_falls_through_to_max_risk(self) -> None:
        """A verified `edit-manifest` recipe PR is blocked from falling through to `max_risk` on both broker paths."""
        import types
        from fix_recipes import registry as fix_reg

        fake_recipe = fix_reg.Recipe(
            kind="scale-floor",
            name="scale floor",
            title="Scale floor",
            dial_environment="dev",
            verify="edit-manifest",
            edit_api_version="apps/v1",
            edit_kind="Deployment",
            edit_paths="spec.replicas",
        )
        fake_fix_mod = types.SimpleNamespace(allowed_edit=lambda path, old, new: True)

        sha = self._push_branch(
            "platform-agent/edit-recipe",
            {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        self.forge.proposals[130] = {
            "number": 130,
            "state": "open",
            "author": "kube-agents-bot",
            "source": "platform-agent/edit-recipe",
            "sourceRepo": "acme/infra",
            "sourceRevision": sha,
            "target": "main",
            "labels": [],
        }
        broker = self._make_broker(switch="on")
        with (
            mock.patch.object(fix_reg, "recipes", return_value=(*fix_reg.recipes(), fake_recipe)),
            mock.patch.object(fix_reg, "generator", return_value=fake_fix_mod),
            mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True),
        ):
            prac = broker.proposal_practice_label({"repository": "acme/infra", "number": 130})
            self.assertFalse(prac["labelled"])
            self.assertIn("scale-floor recipe's", prac["reason"])

            risk_res = self._risk_label(broker, 130)
            self.assertEqual(risk_res["risk_level"], "low")
            self.assertFalse(risk_res["labelled"])
            self.assertIn("fix recipe", risk_res["reason"])
            self.assertEqual(self.forge.proposals[130]["labels"], ["risk:low"])

    RECIPE_CHECK_NOT_READ = "the recipe check could not read the proposal's files, so no risk-based auto-merge label is given"
    RECIPE_CHECK_EDITED_PATH = "clusters/dev-c1/web.yaml"
    RECIPE_CHECK_READ_CASES = ("base", "head", "no-base-name")

    @contextlib.contextmanager
    def _recipe_check_reads(
        self, case: str | None, branch: str, *, edit_kind: str = "Deployment", path: str = RECIPE_CHECK_EDITED_PATH
    ) -> Any:
        """Register an `edit-manifest` recipe for `edit_kind`; the edit of `_revocation_proposal` is a Deployment's.

        `case` "base" or "head": the snapshot of the edited file `path` on
        that ref raises. "no-base-name": the base lookup of the recipe check
        gives no name. None: each read succeeds.
        """
        import types
        from fix_recipes import registry as fix_reg

        fake_recipe = fix_reg.Recipe(
            kind="scale-floor",
            name="scale floor",
            title="Scale floor",
            dial_environment="dev",
            verify="edit-manifest",
            edit_api_version="apps/v1",
            edit_kind=edit_kind,
            edit_paths="spec.replicas",
        )
        fake_fix_mod = types.SimpleNamespace(allowed_edit=lambda path, old, new: True)
        read_snapshot = vcs_broker.VcsBroker.snapshot
        failing_ref = {"base": "main", "head": branch}.get(case or "")

        def snapshot(broker: vcs_broker.VcsBroker, payload: dict[str, Any], *args: Any, **kwargs: Any) -> dict[str, Any]:
            if failing_ref and payload.get("ref") == failing_ref and payload.get("paths") == [path]:
                raise vcs_broker.WorkspaceError("snapshot failed", status=502, code="FORGE_CALL_FAILED")
            return read_snapshot(broker, payload, *args, **kwargs)

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(fix_reg, "recipes", return_value=(*fix_reg.recipes(), fake_recipe)))
            stack.enter_context(mock.patch.object(fix_reg, "generator", return_value=fake_fix_mod))
            stack.enter_context(mock.patch.object(vcs_broker.VcsBroker, "snapshot", snapshot))
            if case == "no-base-name":
                stack.enter_context(mock.patch.object(vcs_broker.VcsBroker, "_practice_base", return_value=""))
            yield

    def _practice_label_when_the_recipe_check_could_not_read(self, case: str) -> None:
        branch = f"platform-agent/recipe-check-practice-{case}"
        self._revocation_proposal(140, branch)
        ask_risk_rules = vcs_broker.VcsBroker._practice_risk_qualifies
        with (
            self._recipe_check_reads(case, branch),
            mock.patch.object(
                vcs_broker.VcsBroker, "_practice_risk_qualifies", autospec=True, side_effect=ask_risk_rules
            ) as risk_rules,
        ):
            res = self._practice(140)
        risk_rules.assert_not_called()
        self.assertFalse(res["labelled"])
        self.assertIsNone(res["label"])
        self.assertEqual(self.forge.proposals[140]["labels"], [])
        self.assertEqual(self._automerge_posts(), [])

    def test_practice_label_asks_no_risk_rules_when_the_recipe_check_base_read_fails(self) -> None:
        self._practice_label_when_the_recipe_check_could_not_read("base")

    def test_practice_label_asks_no_risk_rules_when_the_recipe_check_head_read_fails(self) -> None:
        self._practice_label_when_the_recipe_check_could_not_read("head")

    def test_practice_label_asks_no_risk_rules_when_the_recipe_check_has_no_base_name(self) -> None:
        self._practice_label_when_the_recipe_check_could_not_read("no-base-name")

    def _classify_risk_when_the_recipe_check_could_not_read(self, case: str) -> None:
        branch = f"platform-agent/recipe-check-classify-{case}"
        self._revocation_proposal(141, branch)
        broker = self._make_broker(switch="on")
        with (
            self._recipe_check_reads(case, branch),
            mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True),
        ):
            res = broker.proposal_classify_risk({"repository": "acme/infra", "number": 141})
        self.assertFalse(res["automerge"]["eligible_for_automerge"])
        self.assertIsNone(res["automerge"]["would_label"])
        self.assertEqual(res["automerge"]["reason"], self.RECIPE_CHECK_NOT_READ)

    def test_classify_risk_offers_no_label_when_the_recipe_check_base_read_fails(self) -> None:
        self._classify_risk_when_the_recipe_check_could_not_read("base")

    def test_classify_risk_offers_no_label_when_the_recipe_check_head_read_fails(self) -> None:
        self._classify_risk_when_the_recipe_check_could_not_read("head")

    def test_classify_risk_offers_no_label_when_the_recipe_check_has_no_base_name(self) -> None:
        self._classify_risk_when_the_recipe_check_could_not_read("no-base-name")

    def _risk_label_when_the_recipe_check_could_not_read(self, case: str) -> None:
        branch = f"platform-agent/recipe-check-label-{case}"
        self._revocation_proposal(142, branch)
        broker = self._make_broker(switch="on")
        with (
            self._recipe_check_reads(case, branch),
            mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True),
        ):
            res = self._risk_label(broker, 142)
        self.assertFalse(res["labelled"])
        self.assertIsNone(res["label"])
        self.assertEqual(res["reason"], self.RECIPE_CHECK_NOT_READ)
        self.assertFalse(res["automerge_status_posted"])
        self.assertEqual(self._automerge_posts(), [])
        self.assertEqual(self.forge.proposals[142]["labels"], ["risk:low"])

    def test_risk_label_gives_no_auto_merge_label_when_the_recipe_check_base_read_fails(self) -> None:
        self._risk_label_when_the_recipe_check_could_not_read("base")

    def test_risk_label_gives_no_auto_merge_label_when_the_recipe_check_head_read_fails(self) -> None:
        self._risk_label_when_the_recipe_check_could_not_read("head")

    def test_risk_label_gives_no_auto_merge_label_when_the_recipe_check_has_no_base_name(self) -> None:
        self._risk_label_when_the_recipe_check_could_not_read("no-base-name")

    def test_the_take_back_recipe_answer_is_false_when_the_recipe_check_could_not_read(self) -> None:
        branch = "platform-agent/recipe-check-take-back-answer"
        self._revocation_proposal(143, branch)
        broker = self._make_broker(switch="on")
        bound = broker._bind({})
        payload = {"repository": "acme/infra", "number": 143}
        proposal = self.forge.proposals[143]
        diff = self.forge.proposal_view(None, "acme/infra", {"number": 143, "diff": True})["diff"]
        with self._recipe_check_reads(None, branch):
            self.assertIs(broker._is_recognized_recipe_proposal(bound, payload, proposal, diff), True)
            self.assertIs(broker._surely_a_recipes_fix(bound, payload, 143, proposal), True)
        for case in self.RECIPE_CHECK_READ_CASES:
            with self.subTest(case=case), self._recipe_check_reads(case, branch):
                self.assertIsNone(broker._is_recognized_recipe_proposal(bound, payload, proposal, diff))
                self.assertIs(broker._surely_a_recipes_fix(bound, payload, 143, proposal), False)

    def test_practice_label_takes_back_a_carried_label_unread_when_the_recipe_check_could_not_read(self) -> None:
        """The carried label comes off and `pending` goes on with no status read."""
        self.addCleanup(self._restore_forge)
        branch = "platform-agent/recipe-check-carried-label"
        am_key = self._revocation_proposal(144, branch)
        self._grant_green(144, am_key)
        self.assertIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[144]["labels"])
        self.forge.status_calls.clear()
        self.forge.status_reads.clear()
        ask_risk_rules = vcs_broker.VcsBroker._practice_risk_qualifies
        self.forge.fail_status_reads = True
        try:
            with (
                self._recipe_check_reads("base", branch),
                mock.patch.object(
                    vcs_broker.VcsBroker, "_practice_risk_qualifies", autospec=True, side_effect=ask_risk_rules
                ) as risk_rules,
            ):
                res = self._practice(144)
        finally:
            self.forge.fail_status_reads = False
        risk_rules.assert_not_called()
        self.assertFalse(res["labelled"])
        self.assertNotIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[144]["labels"])
        self.assertEqual(self._automerge_posts(), ["pending"])
        self.assertEqual(
            self.forge.statuses[am_key],
            ("pending", f"{vcs_broker.DM_STATUS_HELD_PREFIX}{vcs_broker.AUTOMERGE_NOT_REJUDGED_REASON}"),
        )
        self.assertNotIn(am_key, self.forge.status_reads)

    def test_risk_label_takes_back_a_carried_label_when_the_recipe_check_could_not_read(self) -> None:
        """The carried label comes off and `pending` goes on with the reason of the recipe check."""
        self.addCleanup(self._restore_forge)
        branch = "platform-agent/recipe-check-label-carried"
        am_key = self._revocation_proposal(146, branch)
        self._grant_green(146, am_key)
        self.assertIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[146]["labels"])
        broker = self._make_broker(switch="on")
        with (
            self._recipe_check_reads("base", branch),
            mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True),
        ):
            res = self._risk_label(broker, 146)
        self.assertFalse(res["labelled"])
        self.assertEqual(res["reason"], self.RECIPE_CHECK_NOT_READ)
        self.assertNotIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[146]["labels"])
        self.assertEqual(
            self.forge.statuses[am_key],
            ("pending", f"{vcs_broker.DM_STATUS_HELD_PREFIX}{self.RECIPE_CHECK_NOT_READ}"),
        )

    def test_risk_label_gives_the_label_when_the_recipe_check_read_the_files_and_no_recipe_matches(self) -> None:
        self.addCleanup(self._restore_forge)
        branch = "platform-agent/recipe-check-no-match"
        am_key = self._revocation_proposal(147, branch)
        broker = self._make_broker(switch="on")
        bound = broker._bind({})
        payload = {"repository": "acme/infra", "number": 147}
        diff = self.forge.proposal_view(None, "acme/infra", {"number": 147, "diff": True})["diff"]
        with (
            self._recipe_check_reads(None, branch, edit_kind="StatefulSet"),
            mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True),
        ):
            self.assertIs(
                broker._is_recognized_recipe_proposal(bound, payload, self.forge.proposals[147], diff), False
            )
            res = self._risk_label(broker, 147)
        self.assertTrue(res["automerge_status_posted"])
        self.assertEqual(self.forge.statuses[am_key][0], "success")

    def test_the_track_record_line_is_removed_when_the_recipe_check_could_not_read(self) -> None:
        branch = "platform-agent/recipe-check-track-record"
        self._revocation_proposal(145, branch)
        marker = vcs_broker.clean_merges.TRACK_RECORD_MARKER
        self.forge.proposals[145]["body"] = f"Raise the floor.\n\n**Track record (scale-floor in this repo):** 3 merged {marker}\n"
        reader = mock.Mock(return_value=(3, 0, 3))
        broker = self._make_broker(switch="on")
        broker._track_record_reader = reader
        bound = broker._bind({})
        payload = {"repository": "acme/infra", "number": 145}
        proposal = dict(self.forge.proposals[145])
        diff = self.forge.proposal_view(None, "acme/infra", {"number": 145, "diff": True})["diff"]
        with (
            self._recipe_check_reads("base", branch),
            mock.patch.object(self.forge, "proposal_update", wraps=self.forge.proposal_update) as update,
        ):
            self.assertEqual(broker._recognized_recipe_kind(bound, payload, proposal, diff), (None, True))
            broker._best_effort_track_record(bound, payload, proposal)
        reader.assert_not_called()
        update.assert_called_once_with(mock.ANY, "acme/infra", {"number": 145, "body": "Raise the floor.\n"})

    @contextlib.contextmanager
    def _recipe_check_file_shape(
        self,
        shape: str | None,
        ref: str,
        branch: str,
        *,
        edit_kind: str = "Deployment",
        path: str = RECIPE_CHECK_EDITED_PATH,
    ) -> Any:
        """As `_recipe_check_reads` with each read succeeding, but the snapshot of the edited file `path` on
        `ref` is packed again with the file in `shape`.

        `shape` "symlink": the path is a symbolic link. "executable": the file has an executable bit.
        "oversize": the file is one byte larger than `automerge_edit.MAX_FILE_BYTES`. "not-utf-8": its
        bytes do not decode. None: the file is packed again as it is.
        """
        with self._recipe_check_reads(None, branch, edit_kind=edit_kind, path=path):
            read_snapshot = vcs_broker.VcsBroker.snapshot

            def snapshot(broker: vcs_broker.VcsBroker, payload: dict[str, Any], *args: Any, **kwargs: Any) -> dict[str, Any]:
                snap = read_snapshot(broker, payload, *args, **kwargs)
                if payload.get("ref") != ref or payload.get("paths") != [path]:
                    return snap
                with tarfile.open(fileobj=io.BytesIO(base64.b64decode(snap["archiveBase64"]))) as tar:
                    member = next(m for m in tar.getmembers() if m.isreg())
                    data = tar.extractfile(member).read()
                info = tarfile.TarInfo(member.name)
                info.mode = member.mode
                if shape == "symlink":
                    info.type, info.linkname, data = tarfile.SYMTYPE, "other.yaml", b""
                elif shape == "executable":
                    info.mode = member.mode | 0o100
                elif shape == "oversize":
                    data += b"#" * (vcs_broker.automerge_edit.MAX_FILE_BYTES + 1 - len(data))
                elif shape == "not-utf-8":
                    data += b"\xff\n"
                info.size = len(data)
                packed = io.BytesIO()
                with tarfile.open(fileobj=packed, mode="w") as out:
                    out.addfile(info, io.BytesIO(data))
                return {**snap, "archiveBase64": base64.b64encode(packed.getvalue()).decode()}

            with mock.patch.object(vcs_broker.VcsBroker, "snapshot", snapshot):
                yield

    def _the_recipe_check_answer_for_a_file_it_cannot_use(self, number: int, shape: str, why: str) -> None:
        """On the base and on the head: the file reader names `why`, and the check answers as for a failed read."""
        branch = f"platform-agent/recipe-check-file-{shape}"
        self._revocation_proposal(number, branch)
        broker = self._make_broker(switch="on")
        bound = broker._bind({})
        payload = {"repository": "acme/infra", "number": number}
        proposal = self.forge.proposals[number]
        diff = self.forge.proposal_view(None, "acme/infra", {"number": number, "diff": True})["diff"]
        for ref in ("main", branch):
            with self.subTest(ref=ref), self._recipe_check_file_shape(shape, ref, branch):
                self.assertEqual(broker._base_file(payload, ref, self.RECIPE_CHECK_EDITED_PATH), (None, why, ""))
                self.assertEqual(broker._recognized_recipe_kind(bound, payload, proposal, diff), (None, True))
                self.assertIsNone(broker._is_recognized_recipe_proposal(bound, payload, proposal, diff))

    def test_the_recipe_check_answers_as_for_a_failed_read_when_the_path_is_not_one_regular_file(self) -> None:
        self._the_recipe_check_answer_for_a_file_it_cannot_use(150, "symlink", "not one regular file")

    def test_the_recipe_check_answers_as_for_a_failed_read_when_the_file_is_executable(self) -> None:
        self._the_recipe_check_answer_for_a_file_it_cannot_use(151, "executable", "executable")

    def test_the_recipe_check_answers_as_for_a_failed_read_when_the_file_is_larger_than_the_limit(self) -> None:
        self._the_recipe_check_answer_for_a_file_it_cannot_use(
            152, "oversize", f"larger than {vcs_broker.automerge_edit.MAX_FILE_BYTES} bytes"
        )

    def test_the_recipe_check_answers_as_for_a_failed_read_when_the_file_is_not_utf_8(self) -> None:
        self._the_recipe_check_answer_for_a_file_it_cannot_use(153, "not-utf-8", "not UTF-8")

    def test_the_recipe_check_answer_does_not_change_for_a_file_it_can_use(self) -> None:
        """The control of the four tests above: the same repacked snapshot, with the file as it is."""
        branch = "platform-agent/recipe-check-file-as-it-is"
        self._revocation_proposal(154, branch)
        broker = self._make_broker(switch="on")
        bound = broker._bind({})
        payload = {"repository": "acme/infra", "number": 154}
        proposal = self.forge.proposals[154]
        diff = self.forge.proposal_view(None, "acme/infra", {"number": 154, "diff": True})["diff"]
        for ref in ("main", branch):
            with self.subTest(ref=ref, recipe="matches"), self._recipe_check_file_shape(None, ref, branch):
                self.assertEqual(broker._recognized_recipe_kind(bound, payload, proposal, diff), ("scale-floor", False))
                self.assertIs(broker._is_recognized_recipe_proposal(bound, payload, proposal, diff), True)
            with (
                self.subTest(ref=ref, recipe="no match"),
                self._recipe_check_file_shape(None, ref, branch, edit_kind="StatefulSet"),
            ):
                self.assertEqual(broker._recognized_recipe_kind(bound, payload, proposal, diff), (None, False))
                self.assertIs(broker._is_recognized_recipe_proposal(bound, payload, proposal, diff), False)

    RECIPE_CHECK_PATH_OUTSIDE_A_CLUSTER_TREE = ".kube-agents/automation.yaml"

    def _recipe_check_outside_a_cluster_tree(self, number: int, branch: str) -> tuple[Any, ...]:
        """A proposal that edits one file outside each cluster tree: `(broker, bound, payload, proposal, diff)`."""
        path = self.RECIPE_CHECK_PATH_OUTSIDE_A_CLUSTER_TREE
        self.assertIsNone(vcs_broker.automerge_edit.cluster_of(path))
        sha = self._push_branch(branch, {path: (self.work / path).read_text(encoding="utf-8") + "# One more line.\n"})
        self.forge.proposals[number] = {
            "number": number,
            "state": "open",
            "author": "kube-agents-bot",
            "source": branch,
            "sourceRepo": "acme/infra",
            "sourceRevision": sha,
            "target": "main",
            "labels": [],
        }
        broker = self._make_broker(switch="on")
        diff = self.forge.proposal_view(None, "acme/infra", {"number": number, "diff": True})["diff"]
        self.assertEqual(vcs_broker.automerge_edit.modified_file_from_diff(diff)[0], path)
        return broker, broker._bind({}), {"repository": "acme/infra", "number": number}, self.forge.proposals[number], diff

    def test_the_recipe_check_answer_is_no_recipe_for_a_file_it_cannot_use_outside_a_cluster_tree(self) -> None:
        """No recipe matches a path outside a cluster tree: there the four shapes answer no recipe, on the base and on the head."""
        path = self.RECIPE_CHECK_PATH_OUTSIDE_A_CLUSTER_TREE
        branch = "platform-agent/recipe-check-file-outside-a-cluster-tree"
        broker, bound, payload, proposal, diff = self._recipe_check_outside_a_cluster_tree(155, branch)
        shapes = (
            ("symlink", "not one regular file"),
            ("executable", "executable"),
            ("oversize", f"larger than {vcs_broker.automerge_edit.MAX_FILE_BYTES} bytes"),
            ("not-utf-8", "not UTF-8"),
        )
        for shape, why in shapes:
            for ref in ("main", branch):
                with self.subTest(shape=shape, ref=ref), self._recipe_check_file_shape(shape, ref, branch, path=path):
                    self.assertEqual(broker._base_file(payload, ref, path), (None, why, ""))
                    self.assertEqual(broker._recognized_recipe_kind(bound, payload, proposal, diff), (None, False))
                    self.assertIs(broker._is_recognized_recipe_proposal(bound, payload, proposal, diff), False)

    def test_the_recipe_check_answer_for_a_failed_read_is_the_same_outside_a_cluster_tree(self) -> None:
        """A read that fails gets the answer of a failed read on each path, also where no recipe matches."""
        path = self.RECIPE_CHECK_PATH_OUTSIDE_A_CLUSTER_TREE
        branch = "platform-agent/recipe-check-read-fails-outside-a-cluster-tree"
        broker, bound, payload, proposal, diff = self._recipe_check_outside_a_cluster_tree(156, branch)
        for case, ref in (("base", "main"), ("head", branch)):
            with self.subTest(case=case), self._recipe_check_reads(case, branch, path=path):
                why = broker._base_file(payload, ref, path)[1]
                self.assertTrue(why.startswith(vcs_broker.BASE_FILE_NOT_READ_PREFIX), why)
                self.assertEqual(broker._recognized_recipe_kind(bound, payload, proposal, diff), (None, True))
                self.assertIsNone(broker._is_recognized_recipe_proposal(bound, payload, proposal, diff))

    def test_declared_environments_paths_and_multi_project_gke_lookup(self) -> None:
        """Repos using `envs/dev/**` or `apps/*/envs/dev/**` and multi-project `GKE_PROJECTS` fleets resolve cleanly."""
        flex_rules = """\
version: 1
environments:
  dev:
    paths: ["envs/dev/**", "apps/*/envs/dev/**"]
    branches: [main]
  prod:
    paths: ["envs/prod/**"]
automerge:
  allow:
    - max_risk: low
      environments: [dev]
  deny:
    - fix: "*"
      environments: [prod]
"""
        self._push_branch(
            "main",
            {
                ".kube-agents/automation.yaml": flex_rules,
                "envs/dev/web.yaml": DEPLOY_V1,
                "apps/shop/envs/dev/web.yaml": DEPLOY_V1,
                "envs/prod/web.yaml": DEPLOY_V1,
            },
            base="main",
        )
        sha_overlay = self._push_branch(
            "platform-agent/overlay-bump",
            {
                "envs/dev/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4"),
                "apps/shop/envs/dev/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4"),
            },
        )
        self.forge.proposals[140] = {
            "number": 140,
            "state": "open",
            "author": "kube-agents-bot",
            "source": "platform-agent/overlay-bump",
            "sourceRepo": "acme/infra",
            "sourceRevision": sha_overlay,
            "target": "main",
            "labels": [],
        }
        broker = self._make_broker(switch="on")
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            r_ov = self._risk_label(broker, 140)
        self.assertEqual(r_ov["risk_level"], "low")
        self.assertTrue(r_ov["labelled"])
        self.assertEqual(sorted(self.forge.proposals[140]["labels"]), ["kube-agents:auto-merge", "risk:low"])

        # Multi-project `GKE_PROJECTS` resolves `dev-c1` across projects cleanly
        sha_mp = self._push_branch(
            "platform-agent/mp-bump",
            {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        self.forge.proposals[141] = {
            "number": 141,
            "state": "open",
            "author": "kube-agents-bot",
            "source": "platform-agent/mp-bump",
            "sourceRepo": "acme/infra",
            "sourceRevision": sha_mp,
            "target": "main",
            "labels": [],
        }

        def mp_cluster_read(argv: list[str], context: str) -> tuple[int, str, str]:
            if argv and argv[0] == "kubectl":
                return self._cluster_read(argv, context)
            proj = argv[argv.index("--project") + 1] if "--project" in argv else ""
            if proj == "empty-fleet-proj":
                return 0, "[]", ""
            if proj == "my-gcp-project":
                return self._cluster_read(argv, context)
            return 1, "", "unexpected project"

        broker._cluster_read = mp_cluster_read
        with (
            mock.patch.dict(os.environ, {"GKE_PROJECTS": "empty-fleet-proj,my-gcp-project"}),
            mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True),
        ):
            r_mp = self._risk_label(broker, 141)
        self.assertTrue(r_mp["labelled"])

    def test_packaging_unsupported_posts_unsupported_status_without_noisy_risk_unknown_label(self) -> None:
        """Helm/Kustomize/Terraform PRs record `unsupported` status without adding `risk:unknown`, while parse errors still apply `risk:unknown`."""
        sha_pkg = self._push_branch(
            "platform-agent/helm-vals",
            {"charts/web/values.yaml": "replicaCount: 4\n"},
        )
        self.forge.proposals[150] = {
            "number": 150,
            "state": "open",
            "author": "kube-agents-bot",
            "source": "platform-agent/helm-vals",
            "sourceRepo": "acme/infra",
            "sourceRevision": sha_pkg,
            "target": "main",
            "labels": ["risk:low", "kube-agents:auto-merge"],
        }
        broker = self._make_broker(switch="on")
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            r_pkg = self._risk_label(broker, 150)
        self.assertEqual(r_pkg["risk_level"], "unknown")
        self.assertFalse(r_pkg["supported"])
        self.assertIsNone(r_pkg["risk_label"])
        self.assertFalse(r_pkg["labelled"])
        self.assertEqual(self.forge.proposals[150]["labels"], [])
        st_state, st_desc = self.forge.statuses[(sha_pkg, vcs_broker.RISK_VERDICT_STATUS_CONTEXT)]
        self.assertEqual(st_state, "success")
        self.assertTrue(st_desc.startswith("unsupported "), st_desc)

        # Genuine YAML syntax error still applies `risk:unknown` PR label!
        sha_bad_yaml = self._push_branch(
            "platform-agent/bad-yaml",
            {"clusters/dev-c1/broken.yaml": "apiVersion: v1\nkind: [unclosed\n"},
        )
        self.forge.proposals[151] = {
            "number": 151,
            "state": "open",
            "author": "kube-agents-bot",
            "source": "platform-agent/bad-yaml",
            "sourceRepo": "acme/infra",
            "sourceRevision": sha_bad_yaml,
            "target": "main",
            "labels": [],
        }
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            r_bad = self._risk_label(broker, 151)
        self.assertEqual(r_bad["risk_level"], "unknown")
        self.assertEqual(r_bad["risk_label"], "risk:unknown")
        self.assertEqual(self.forge.proposals[151]["labels"], ["risk:unknown"])

    def test_reconciler_safety_guard_blocks_cross_cluster_and_cross_env_sync(self) -> None:
        """Pre-merge reconciler guard blocks auto-merge when another cluster/env syncs changed paths or discovery fails."""
        import autonomy_target

        sha_dev = self._push_branch(
            "platform-agent/dev-shared-sync",
            {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        self.forge.proposals[160] = {
            "number": 160,
            "state": "open",
            "author": "kube-agents-bot",
            "source": "platform-agent/dev-shared-sync",
            "sourceRepo": "acme/infra",
            "sourceRevision": sha_dev,
            "target": "main",
            "labels": [],
        }
        prod_ctx = "gke_my-gcp-project_us-east4_prod-c1"
        dev_ctx = "gke_my-gcp-project_us-east4_dev-c1"
        self.reconcilers_by_context = {
            dev_ctx: {
                autonomy_target.CONFIGSYNC_ROOTSYNCS: [
                    {
                        "kind": "RootSync",
                        "metadata": {"name": "root-sync", "namespace": "config-management-system"},
                        "spec": {"git": {"repo": "https://github.com/acme/infra.git", "branch": "main", "dir": "clusters/dev-c1"}},
                    }
                ]
            },
            prod_ctx: {
                autonomy_target.CONFIGSYNC_ROOTSYNCS: [
                    {
                        "kind": "RootSync",
                        "metadata": {"name": "root-sync", "namespace": "config-management-system"},
                        "spec": {"git": {"repo": "https://github.com/acme/infra.git", "branch": "main", "dir": "."}},
                    }
                ]
            },
        }
        broker = self._make_broker(switch="on")
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            cls_blocked = broker.proposal_classify_risk({"repository": "acme/infra", "number": 160})
            lbl_blocked = self._risk_label(broker, 160)
            prac_blocked = broker.proposal_practice_label({"repository": "acme/infra", "number": 160})
        self.assertFalse(cls_blocked["automerge"]["eligible_for_automerge"])
        self.assertIn("another cluster", cls_blocked["automerge"]["reason"])
        self.assertFalse(lbl_blocked["labelled"])
        self.assertEqual(self.forge.proposals[160]["labels"], ["risk:low"])
        self.assertFalse(prac_blocked["labelled"])

        # Reconciler read failure on prod-c1 also fails closed
        self.reconcilers_by_context[prod_ctx] = {
            autonomy_target.CONFIGSYNC_ROOTSYNCS: (1, "", "Forbidden: cannot list rootsyncs")
        }
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            lbl_err = self._risk_label(broker, 160)
        self.assertFalse(lbl_err["labelled"])
        self.assertIn("reconcilers could not be read", lbl_err["reason"])

        # Scoped prod-c1 RootSync to clusters/prod-c1 allows dev-c1 auto-merge
        self.reconcilers_by_context[prod_ctx] = {
            autonomy_target.CONFIGSYNC_ROOTSYNCS: [
                {
                    "kind": "RootSync",
                    "metadata": {"name": "root-sync", "namespace": "config-management-system"},
                    "spec": {"git": {"repo": "https://github.com/acme/infra.git", "branch": "main", "dir": "clusters/prod-c1"}},
                }
            ]
        }
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            lbl_ok = self._risk_label(broker, 160)
        self.assertTrue(lbl_ok["labelled"])
        self.assertEqual(sorted(self.forge.proposals[160]["labels"]), ["kube-agents:auto-merge", "risk:low"])

        # Adding kustomization.yaml under clusters/prod-c1 causes prod-c1 RootSync to block dev-c1 auto-merge
        self._push_branch(
            "main",
            {"clusters/prod-c1/kustomization.yaml": "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nresources:\n  - ../dev-c1/web.yaml\n"},
            base="main",
        )
        sha_dev_after_kust = self._push_branch(
            "platform-agent/dev-shared-sync-2",
            {"clusters/dev-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 5")},
        )
        self.forge.proposals[161] = {
            "number": 161,
            "state": "open",
            "author": "kube-agents-bot",
            "source": "platform-agent/dev-shared-sync-2",
            "sourceRepo": "acme/infra",
            "sourceRevision": sha_dev_after_kust,
            "target": "main",
            "labels": [],
        }
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            lbl_kust_blocked = self._risk_label(broker, 161)
        self.assertFalse(lbl_kust_blocked["labelled"])
        self.assertIn("another cluster", lbl_kust_blocked["reason"])
        self.assertEqual(self.forge.proposals[161]["labels"], ["risk:low"])

        # Switch=off skips _scan_external_ref_paths entirely on proposal_risk_label
        broker_off = self._make_broker(switch="off")
        with mock.patch.object(
            broker_off,
            "_scan_external_ref_paths",
            side_effect=AssertionError("external ref scan ran while automerge is off"),
        ):
            lbl_off = self._risk_label(broker_off, 161)
        self.assertEqual(lbl_off["risk_level"], "low")
        self.assertFalse(lbl_off["labelled"])
    def _seed_okf_on_main(self, rel_path: str, content: str, msg: str) -> None:
        subprocess.run(["git", "checkout", "-q", "main"], cwd=self.work, check=True)
        target = self.work / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        subprocess.run(["git", "add", rel_path], cwd=self.work, check=True)
        subprocess.run(["git", "commit", "-q", "-m", msg], cwd=self.work, check=True)
        subprocess.run(["git", "push", "-q", "origin", "main"], cwd=self.work, check=True)
        self.main_sha = self._rev("HEAD")

    def test_okf_warn_holds_back_risk_automerge_label_and_status(self) -> None:
        """OKF `severity: warn` allows PR creation but holds back auto-merge label and status."""
        self._seed_okf_on_main(
            "knowledge/decisions/DEC-2026-091-replicas-warn.md",
            "---\n"
            "type: decision\n"
            "id: DEC-2026-091\n"
            "title: Warn when web replicas is below 5\n"
            "status: active\n"
            "date: 2026-11-20\n"
            "scope:\n"
            "  paths:\n"
            "    - clusters/test-c1/web.yaml\n"
            "guard:\n"
            "  rule: Keep web replicas >= 5.\n"
            "  severity: warn\n"
            "  expect:\n"
            "    file: clusters/test-c1/web.yaml\n"
            "    path: spec.replicas\n"
            "    op: \">=\"\n"
            "    value: 5\n"
            "---\n\nDouble-check replica count before merging.\n",
            "add warn okf decision on test-c1 web",
        )
        # Low-risk non-disruptive replica bump to 4: violates DEC-2026-091 (warn, < 5)
        sha = self._push_branch(
            "platform-agent/okf-warn-replicas",
            {"clusters/test-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        broker = self._make_broker(switch="on", auto_label_risk=True)
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            # Opening the PR still succeeds under severity: warn, while holding back auto-merge.
            created = broker.proposal_create(
                {
                    "repository": "acme/infra",
                    "title": "bump replicas to 4",
                    "body": "replica scaling update",
                    "source": "platform-agent/okf-warn-replicas",
                    "target": "main",
                }
            )
            num = created["proposal"]["number"]
            self.assertFalse(created["risk"]["labelled"])
            self.assertIn("DEC-2026-091", created["risk"]["reason"])
            self.assertEqual(self.forge.proposals[num]["labels"], ["risk:low"])
            am_state, am_desc = self.forge.statuses[(sha, vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT)]
            self.assertEqual(am_state, "pending")
            self.assertIn("held:", am_desc)
            self.assertIn("DEC-2026-091", am_desc)

            cls_res = broker.proposal_classify_risk(
                {"repository": "acme/infra", "number": num, "expected_head_sha": sha}
            )
            self.assertEqual(cls_res["risk_level"], "low")
            self.assertFalse(cls_res["automerge"]["eligible_for_automerge"])
            self.assertIsNone(cls_res["automerge"]["would_label"])
            self.assertIn("DEC-2026-091", cls_res["automerge"]["reason"])
            self.assertIn("Decision Memory warn finding", cls_res["automerge"]["reason"])

            lbl_res = self._risk_label(broker, num)
            self.assertEqual(lbl_res["risk_level"], "low")
            self.assertEqual(lbl_res["risk_label"], "risk:low")
            self.assertFalse(lbl_res["labelled"])
            self.assertIsNone(lbl_res["label"])
            self.assertIn("DEC-2026-091", lbl_res["reason"])
            self.assertEqual(self.forge.proposals[num]["labels"], ["risk:low"])
            self.assertIn((sha, vcs_broker.RISK_VERDICT_STATUS_CONTEXT), self.forge.statuses)
            am_state, am_desc = self.forge.statuses[(sha, vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT)]
            self.assertEqual(am_state, "pending")
            self.assertIn("held:", am_desc)
            self.assertIn("DEC-2026-091", am_desc)

            # proposal_practice_label fallback must also hold back & strip any carried label
            self.forge.proposals[num]["labels"] = ["risk:low", automerge_eligibility.AUTOMERGE_LABEL]
            prac_res = broker.proposal_practice_label({"repository": "acme/infra", "number": num})
            self.assertFalse(prac_res["labelled"])
            self.assertIsNone(prac_res["label"])
            self.assertIn("DEC-2026-091", prac_res["reason"])
            self.assertNotIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[num]["labels"])

    def test_okf_consistent_guard_allows_risk_automerge_normally(self) -> None:
        """A satisfied (`consistent`) OKF `severity: warn` guard does NOT hold back auto-merge."""
        self._seed_okf_on_main(
            "knowledge/decisions/DEC-2026-092-replicas-ok.md",
            "---\n"
            "type: decision\n"
            "id: DEC-2026-092\n"
            "title: Warn when web replicas is below 4\n"
            "status: active\n"
            "date: 2026-11-20\n"
            "scope:\n"
            "  paths:\n"
            "    - clusters/test-c1/web.yaml\n"
            "guard:\n"
            "  rule: Keep web replicas >= 4.\n"
            "  severity: warn\n"
            "  expect:\n"
            "    file: clusters/test-c1/web.yaml\n"
            "    path: spec.replicas\n"
            "    op: \">=\"\n"
            "    value: 4\n"
            "---\n\nCompliant at >= 4.\n",
            "add warn okf decision satisfied at 4 replicas",
        )
        sha = self._push_branch(
            "platform-agent/okf-ok-replicas",
            {"clusters/test-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 5")},
        )
        self.forge.proposals[161] = {
            "number": 161, "state": "open", "author": "kube-agents-bot",
            "source": "platform-agent/okf-ok-replicas", "sourceRepo": "acme/infra",
            "sourceRevision": sha, "target": "main", "labels": [],
        }
        broker = self._make_broker(switch="on")
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            lbl_res = self._risk_label(broker, 161)
            self.assertTrue(lbl_res["labelled"])
            self.assertEqual(lbl_res["label"], automerge_eligibility.AUTOMERGE_LABEL)
            self.assertIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[161]["labels"])
            am_state, _ = self.forge.statuses[(sha, vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT)]
            self.assertEqual(am_state, "success")

    def test_okf_malformed_record_fails_closed_for_risk_automerge(self) -> None:
        """A malformed active OKF record on main fails closed and holds back auto-merge."""
        self._seed_okf_on_main(
            "knowledge/decisions/DEC-2026-093-bad.md",
            "---\n"
            "type: decision\n"
            "id: DEC-2026-093\n"
            "title: Broken active guard\n"
            "status: active\n"
            "scope:\n"
            "  paths:\n"
            "    - clusters/test-c1/web.yaml\n"
            "guard:\n"
            "  severity: invalid-level\n"
            "---\n\nMalformed.\n",
            "add malformed active okf decision",
        )
        sha = self._push_branch(
            "platform-agent/okf-err-replicas",
            {"clusters/test-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        self.forge.proposals[162] = {
            "number": 162, "state": "open", "author": "kube-agents-bot",
            "source": "platform-agent/okf-err-replicas", "sourceRepo": "acme/infra",
            "sourceRevision": sha, "target": "main", "labels": [],
        }
        broker = self._make_broker(switch="on")
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            lbl_res = self._risk_label(broker, 162)
            self.assertFalse(lbl_res["labelled"])
            self.assertIsNone(lbl_res["label"])
            self.assertEqual(lbl_res["reason"], vcs_broker.DECISION_MEMORY_HOLDBACK_ERROR_REASON)
            self.assertNotIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[162]["labels"])
            am_state, am_desc = self.forge.statuses[(sha, vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT)]
            self.assertEqual(am_state, "pending")
            self.assertIn("held:", am_desc)

    def test_decision_memory_skipped_when_automerge_off_or_no_max_risk_rules(self) -> None:
        """Decision Memory evaluation is skipped when auto-merge is off, ceiling is off, or no max_risk rules exist."""
        self._seed_okf_on_main(
            "knowledge/decisions/DEC-2026-094-skip.md",
            "---\n"
            "type: decision\n"
            "id: DEC-2026-094\n"
            "title: Warn when web replicas is below 5\n"
            "status: active\n"
            "date: 2026-11-20\n"
            "scope:\n"
            "  paths:\n"
            "    - clusters/test-c1/web.yaml\n"
            "guard:\n"
            "  rule: Keep web replicas >= 5.\n"
            "  severity: warn\n"
            "  expect:\n"
            "    file: clusters/test-c1/web.yaml\n"
            "    path: spec.replicas\n"
            "    op: \">=\"\n"
            "    value: 5\n"
            "---\n\nWarn below 5.\n",
            "add okf decision to verify skip gating",
        )
        sha = self._push_branch(
            "platform-agent/okf-skip-off",
            {"clusters/test-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        self.forge.proposals[163] = {
            "number": 163, "state": "open", "author": "kube-agents-bot",
            "source": "platform-agent/okf-skip-off", "sourceRepo": "acme/infra",
            "sourceRevision": sha, "target": "main", "labels": [],
        }

        # 1. KUBEAGENTS_AUTOMERGE=off skips Decision Memory on both risk_label and classify_risk.
        broker_off = self._make_broker(switch="off")
        with mock.patch.object(
            broker_off, "_evaluate_decision_memory_git", wraps=broker_off._evaluate_decision_memory_git
        ) as dm_spy:
            lbl_off = self._risk_label(broker_off, 163)
            cls_off = broker_off.proposal_classify_risk({"repository": "acme/infra", "number": 163})
            dm_spy.assert_not_called()
            self.assertFalse(lbl_off["labelled"])
            self.assertIn("risk:low", self.forge.proposals[163]["labels"])
            self.assertFalse(cls_off["automerge"]["eligible_for_automerge"])

        # 2. KUBEAGENTS_AUTOMERGE=on with KUBEAGENTS_AUTOMERGE_MAX_RISK unset (off) skips Decision Memory.
        broker_on = self._make_broker(switch="on")
        env_no_ceiling = {k: v for k, v in os.environ.items() if k != "KUBEAGENTS_AUTOMERGE_MAX_RISK"}
        with (
            mock.patch.dict(os.environ, env_no_ceiling, clear=True),
            mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True),
            mock.patch.object(
                broker_on, "_evaluate_decision_memory_git", wraps=broker_on._evaluate_decision_memory_git
            ) as dm_spy,
        ):
            lbl_no_ceil = self._risk_label(broker_on, 163)
            dm_spy.assert_not_called()
            self.assertFalse(lbl_no_ceil["labelled"])

        # 3. KUBEAGENTS_AUTOMERGE=on with automation.yaml containing no max_risk rules skips Decision Memory.
        self._seed_okf_on_main(
            ".kube-agents/automation.yaml",
            "version: 1\nautomerge:\n  allow:\n    - fix: no-pdb\n      environments: [dev]\n",
            "replace automation.yaml with no-pdb-only rule",
        )
        sha_no_rules = self._push_branch(
            "platform-agent/okf-skip-no-max-risk",
            {"clusters/test-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        self.forge.proposals[164] = {
            "number": 164, "state": "open", "author": "kube-agents-bot",
            "source": "platform-agent/okf-skip-no-max-risk", "sourceRepo": "acme/infra",
            "sourceRevision": sha_no_rules, "target": "main", "labels": [],
        }
        with (
            mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True),
            mock.patch.object(
                broker_on, "_evaluate_decision_memory_git", wraps=broker_on._evaluate_decision_memory_git
            ) as dm_spy,
        ):
            lbl_no_rules = self._risk_label(broker_on, 164)
            cls_no_rules = broker_on.proposal_classify_risk({"repository": "acme/infra", "number": 164})
            dm_spy.assert_not_called()
            self.assertFalse(lbl_no_rules["labelled"])
            self.assertIn("no max_risk allow rules", lbl_no_rules["reason"])
            self.assertFalse(cls_no_rules["automerge"]["eligible_for_automerge"])

    def test_okf_practice_risk_fails_closed_when_second_base_lookup_fails(self) -> None:
        """`_practice_risk_qualifies` fails closed if the classifier's `ls-remote` fails and skips OKF."""
        self._seed_okf_on_main(
            "knowledge/decisions/DEC-2026-095-ls-remote.md",
            "---\n"
            "type: decision\n"
            "id: DEC-2026-095\n"
            "title: Warn when web replicas is below 5\n"
            "status: active\n"
            "date: 2026-11-20\n"
            "scope:\n"
            "  paths:\n"
            "    - clusters/test-c1/web.yaml\n"
            "guard:\n"
            "  rule: Keep web replicas >= 5.\n"
            "  severity: warn\n"
            "  expect:\n"
            "    file: clusters/test-c1/web.yaml\n"
            "    path: spec.replicas\n"
            "    op: \">=\"\n"
            "    value: 5\n"
            "---\n\nHold auto-merge below 5 replicas.\n",
            "add warn okf decision for second ls-remote failure test",
        )
        sha = self._push_branch(
            "platform-agent/okf-ls-remote-fail",
            {"clusters/test-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        self.forge.proposals[165] = {
            "number": 165, "state": "open", "author": "kube-agents-bot",
            "source": "platform-agent/okf-ls-remote-fail", "sourceRepo": "acme/infra",
            "sourceRevision": sha, "target": "main", "labels": [],
        }
        ls_remote_calls = 0

        def flaky_ls_remote_git(argv, cwd, check=True, config=(), **_kw):
            nonlocal ls_remote_calls
            if "ls-remote" in argv:
                ls_remote_calls += 1
                if ls_remote_calls >= 2:
                    return subprocess.CompletedProcess(argv, 128, "", "fatal: transient ls-remote error")
            return _local_git_runner(argv, cwd, check=check, config=config)

        broker = self._make_broker(switch="on", base_branch=None, git_runner=flaky_ls_remote_git)
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            prac_res = broker.proposal_practice_label({"repository": "acme/infra", "number": 165})
            self.assertGreaterEqual(ls_remote_calls, 2)
            self.assertFalse(prac_res["labelled"])
            self.assertIsNone(prac_res["label"])
            self.assertEqual(prac_res["reason"], vcs_broker.DECISION_MEMORY_HOLDBACK_ERROR_REASON)
            self.assertNotIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[165]["labels"])
            am_state, am_desc = self.forge.statuses[(sha, vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT)]
            self.assertEqual(am_state, "pending")
            self.assertIn("held:", am_desc)

    def test_okf_block_verdict_holds_back_risk_automerge_label_and_status(self) -> None:
        """An active OKF `severity: block` finding on main holds back auto-merge on both label paths."""
        self._seed_okf_on_main(
            "knowledge/decisions/DEC-2026-096-replicas-block.md",
            "---\n"
            "type: decision\n"
            "id: DEC-2026-096\n"
            "title: Block web replicas below 5\n"
            "status: active\n"
            "date: 2026-11-20\n"
            "scope:\n"
            "  paths:\n"
            "    - clusters/test-c1/web.yaml\n"
            "guard:\n"
            "  rule: Keep web replicas >= 5.\n"
            "  severity: block\n"
            "  expect:\n"
            "    file: clusters/test-c1/web.yaml\n"
            "    path: spec.replicas\n"
            "    op: \">=\"\n"
            "    value: 5\n"
            "---\n\nBlock below 5 replicas.\n",
            "add block okf decision on test-c1 web",
        )
        sha = self._push_branch(
            "platform-agent/okf-block-replicas",
            {"clusters/test-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 4")},
        )
        self.forge.proposals[166] = {
            "number": 166, "state": "open", "author": "kube-agents-bot",
            "source": "platform-agent/okf-block-replicas", "sourceRepo": "acme/infra",
            "sourceRevision": sha, "target": "main", "labels": [],
        }
        broker = self._make_broker(switch="on")
        with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
            lbl_res = self._risk_label(broker, 166)
            self.assertFalse(lbl_res["labelled"])
            self.assertIsNone(lbl_res["label"])
            self.assertIn("Decision Memory block finding", lbl_res["reason"])
            self.assertIn("DEC-2026-096", lbl_res["reason"])
            self.assertNotIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[166]["labels"])
            am_state, am_desc = self.forge.statuses[(sha, vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT)]
            self.assertEqual(am_state, "pending")
            self.assertIn("held:", am_desc)
            self.assertIn("DEC-2026-096", am_desc)

            prac_res = broker.proposal_practice_label({"repository": "acme/infra", "number": 166})
            self.assertFalse(prac_res["labelled"])
            self.assertIsNone(prac_res["label"])
            self.assertIn("Decision Memory block finding", prac_res["reason"])
            self.assertIn("DEC-2026-096", prac_res["reason"])

    def test_okf_fail_closed_on_base_archive_and_ls_tree_errors(self) -> None:
        """Non-zero base `ls-tree`, extra-path `ls-tree`, and base `git archive` exits fail closed."""
        self._seed_okf_on_main(
            ".kube-agents/intent.yaml",
            "paths:\n  - docs/decisions\n",
            "add intent.yaml extra knowledge path",
        )
        self._seed_okf_on_main(
            "knowledge/decisions/DEC-2026-097-ok.md",
            "---\n"
            "type: decision\n"
            "id: DEC-2026-097\n"
            "title: Keep web replicas >= 4\n"
            "status: active\n"
            "date: 2026-11-20\n"
            "scope:\n"
            "  paths:\n"
            "    - clusters/test-c1/web.yaml\n"
            "guard:\n"
            "  rule: Keep web replicas >= 4.\n"
            "  severity: warn\n"
            "  expect:\n"
            "    file: clusters/test-c1/web.yaml\n"
            "    path: spec.replicas\n"
            "    op: \">=\"\n"
            "    value: 4\n"
            "---\n\nCompliant at 5 replicas.\n",
            "add compliant okf decision for git failure tests",
        )
        sha = self._push_branch(
            "platform-agent/okf-git-err",
            {"clusters/test-c1/web.yaml": DEPLOY_V1.replace("replicas: 3", "replicas: 5")},
        )
        cases = (
            (
                "base_ls_tree",
                lambda argv: "ls-tree" in argv and vcs_broker.DM_KNOWLEDGE_DIR in argv,
            ),
            (
                "extra_ls_tree",
                lambda argv: "ls-tree" in argv and "docs/decisions" in argv,
            ),
            (
                "base_archive",
                lambda argv: "archive" in argv and "knowledge/decisions/DEC-2026-097-ok.md" in argv,
            ),
        )
        for idx, (label, should_fail) in enumerate(cases, start=167):
            with self.subTest(case=label):
                self.forge.proposals[idx] = {
                    "number": idx, "state": "open", "author": "kube-agents-bot",
                    "source": "platform-agent/okf-git-err", "sourceRepo": "acme/infra",
                    "sourceRevision": sha, "target": "main", "labels": [],
                }
                self.forge.statuses.pop((sha, vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT), None)
                hit = False

                def failing_git(argv, cwd, check=True, config=(), _should_fail=should_fail, **_kw):
                    nonlocal hit
                    if _should_fail(argv):
                        hit = True
                        return subprocess.CompletedProcess(argv, 128, "", "fatal: injected git failure")
                    return _local_git_runner(argv, cwd, check=check, config=config)

                broker = self._make_broker(switch="on", git_runner=failing_git)
                with mock.patch.object(vcs_broker, "dial_allows_automerge", return_value=True):
                    lbl_res = self._risk_label(broker, idx)
                self.assertTrue(hit, f"expected injected failure for {label}")
                self.assertFalse(lbl_res["labelled"])
                self.assertIsNone(lbl_res["label"])
                self.assertEqual(lbl_res["reason"], vcs_broker.DECISION_MEMORY_HOLDBACK_ERROR_REASON)
                self.assertNotIn(automerge_eligibility.AUTOMERGE_LABEL, self.forge.proposals[idx]["labels"])
                am_state, am_desc = self.forge.statuses[(sha, vcs_broker.RISK_AUTOMERGE_STATUS_CONTEXT)]
                self.assertEqual(am_state, "pending")
                self.assertIn("held:", am_desc)


class CommitStatusForgeTests(unittest.TestCase):
    """Verify broker-internal `commit_status_set` across forge providers via the public `providers` surface."""

    def test_commit_status_set_on_supported_and_unsupported_forges(self) -> None:
        from providers import AVAILABLE, Forge, ForgeUnsupported, StubForge
        from workspace_paths import WorkspaceError

        testdata = Path(__file__).resolve().parent / "testdata" / "providers"
        by_name: dict[str, Any] = {}
        for cls in AVAILABLE:
            cfg_file = testdata / cls.name / "config.json"
            cfg = json.loads(cfg_file.read_text(encoding="utf-8")) if cfg_file.is_file() else {}
            insts = list(cls.for_config(cfg))
            self.assertTrue(insts)
            by_name[cls.name] = insts[0]

        self.assertTrue(
            {"github", "gitlab", "gitea", "bitbucket", "bitbucket-datacenter", "azure-devops"}.issubset(set(by_name.keys()))
        )
        sha = "a" * 40
        for name in ("github", "gitlab", "gitea", "bitbucket", "bitbucket-datacenter", "azure-devops"):
            inst = by_name[name]
            self.assertTrue(inst.commit_statuses)
            calls: list[tuple] = []

            def fake_api(method: str, path: str, *, body: Any = None, **kw: Any) -> dict[str, Any]:
                calls.append((method, path, body))
                return {}

            ans = inst.commit_status_set(
                fake_api,
                "acme/infra",
                {
                    "revision": sha,
                    "state": "failure",
                    "context": "kube-agents/auto-merge",
                    "description": "x" * 200,
                },
            )
            self.assertEqual(ans["status"]["revision"], sha)
            self.assertEqual(len(ans["status"]["description"]), 140)
            self.assertEqual(len(calls), 1)
            method, path, body = calls[0]
            self.assertEqual(method, "POST")
            self.assertIn(sha, path)
            if name == "gitlab":
                self.assertEqual(body["state"], "failed")
                self.assertEqual(body["name"], "kube-agents/auto-merge")
            elif name in ("bitbucket", "bitbucket-datacenter"):
                self.assertEqual(body["state"], "FAILED")
                self.assertEqual(body["key"], "kube-agents/auto-merge")
                self.assertEqual(body["name"], "kube-agents/auto-merge")
            elif name == "azure-devops":
                self.assertEqual(body["state"], "failed")
                self.assertEqual(body["context"]["name"], "kube-agents/auto-merge")
            else:
                self.assertEqual(body["state"], "failure")
                self.assertEqual(body["context"], "kube-agents/auto-merge")

            for bad_payload in (
                {"revision": "short", "state": "success", "context": "kube-agents/risk"},
                {"revision": sha, "state": "bogus", "context": "kube-agents/risk"},
                {"revision": sha, "state": "success", "context": "bad context!"},
            ):
                with self.assertRaises(WorkspaceError):
                    inst.commit_status_set(fake_api, "acme/infra", bad_payload)

        with self.assertRaises(ForgeUnsupported):
            Forge().commit_status_set(lambda *a, **k: {}, "acme/infra", {"revision": sha, "state": "success", "context": "c"})
        stub = StubForge("stub", ("stub.example",), "pull request", ("missing token",))
        with self.assertRaises(ForgeUnsupported):
            stub.commit_status_set(lambda *a, **k: {}, "acme/infra", {"revision": sha, "state": "success", "context": "c"})

    # -- `commit_status_get`, the read beside `commit_status_set` -------------

    SHA = "a" * 40
    CONTEXT = "kube-agents/auto-merge"

    @staticmethod
    def _forges() -> dict[str, Any]:
        from providers import AVAILABLE

        testdata = Path(__file__).resolve().parent / "testdata" / "providers"
        by_name: dict[str, Any] = {}
        for cls in AVAILABLE:
            cfg_file = testdata / cls.name / "config.json"
            cfg = json.loads(cfg_file.read_text(encoding="utf-8")) if cfg_file.is_file() else {}
            by_name[cls.name] = list(cls.for_config(cfg))[0]
        return by_name

    def _read(self, name: str, pages: Any) -> tuple[Any, list[tuple[str, str, dict[str, Any]]]]:
        """`commit_status_get` on forge `name`; `pages(path, params, n)` answers the nth GET."""
        calls: list[tuple[str, str, dict[str, Any]]] = []

        def fake_api(method: str, path: str, *, params: Any = None, **kw: Any) -> Any:
            calls.append((method, path, dict(params or {})))
            return pages(path, dict(params or {}), len(calls))

        answer = self._forges()[name].commit_status_get(
            fake_api, "acme/infra", {"revision": self.SHA, "context": self.CONTEXT}
        )
        return answer, calls

    def _assert_status(self, answer: Any, state: str, description: str) -> None:
        self.assertEqual(
            answer,
            {"status": {"revision": self.SHA, "state": state, "context": self.CONTEXT, "description": description}},
        )

    def test_commit_status_get_refuses_bad_input_and_unsupported_forges(self) -> None:
        from providers import Forge, ForgeUnsupported, StubForge
        from workspace_paths import WorkspaceError

        for name, inst in self._forges().items():
            if not inst.commit_statuses:
                continue
            for bad_payload in (
                {"revision": "short", "context": self.CONTEXT},
                {"revision": self.SHA, "context": "bad context!"},
            ):
                with self.subTest(forge=name, payload=bad_payload), self.assertRaises(WorkspaceError):
                    inst.commit_status_get(lambda *a, **k: self.fail("called the forge"), "acme/infra", bad_payload)
        good = {"revision": self.SHA, "context": self.CONTEXT}
        with self.assertRaises(ForgeUnsupported):
            Forge().commit_status_get(lambda *a, **k: {}, "acme/infra", good)
        stub = StubForge("stub", ("stub.example",), "pull request", ("missing token",))
        with self.assertRaises(ForgeUnsupported):
            stub.commit_status_get(lambda *a, **k: {}, "acme/infra", good)

    def test_commit_status_get_github_reads_the_combined_status(self) -> None:
        from workspace_paths import WorkspaceError

        other = [{"context": f"ci/job-{i}", "state": "success", "description": ""} for i in range(100)]
        ours = {"context": self.CONTEXT, "state": "success", "description": "eligible low"}

        answer, calls = self._read("github", lambda path, params, n: {"state": "success", "statuses": [other[0], ours]})
        self._assert_status(answer, "success", "eligible low")
        self.assertEqual(calls, [("GET", f"repos/acme/infra/commits/{self.SHA}/status", {"per_page": 100, "page": 1})])

        # GitHub's `error` is not green; it reads as the broker's `failure`.
        for forge_state, state in (("pending", "pending"), ("failure", "failure"), ("error", "failure")):
            with self.subTest(state=forge_state):
                answer, _ = self._read(
                    "github", lambda path, params, n: {"statuses": [{**ours, "state": forge_state}]}
                )
                self._assert_status(answer, state, "eligible low")

        # Past a full page of other contexts, the next page is read.
        answer, calls = self._read(
            "github", lambda path, params, n: {"statuses": other if params["page"] == 1 else [ours]}
        )
        self._assert_status(answer, "success", "eligible low")
        self.assertEqual([c[2]["page"] for c in calls], [1, 2])

        # No status of this context: a short page ends the read.
        for statuses in ([], None, other[:3]):
            answer, calls = self._read("github", lambda path, params, n: {"statuses": statuses})
            self.assertEqual(answer, {"status": None})
            self.assertEqual(len(calls), 1)

        # Every page full and none of ours: unread, which is not "none".
        with self.assertRaises(WorkspaceError):
            self._read("github", lambda path, params, n: {"statuses": other})

    def test_commit_status_get_gitea_reads_the_combined_status(self) -> None:
        from workspace_paths import WorkspaceError

        other = [{"context": f"ci/job-{i}", "status": "success", "description": ""} for i in range(50)]
        ours = {"context": self.CONTEXT, "status": "pending", "description": "held: dial"}

        # Gitea names the state `status`; only an empty page proves the end.
        answer, calls = self._read(
            "gitea", lambda path, params, n: {"statuses": [other[0], ours] if params["page"] == 1 else []}
        )
        self._assert_status(answer, "pending", "held: dial")
        self.assertEqual(calls, [("GET", f"repos/acme/infra/commits/{self.SHA}/status", {"page": 1, "limit": 50})])

        for forge_state, state in (("success", "success"), ("failure", "failure"), ("error", "failure"), ("warning", "failure")):
            with self.subTest(state=forge_state):
                answer, _ = self._read(
                    "gitea", lambda path, params, n: {"statuses": [{**ours, "status": forge_state}]}
                )
                self._assert_status(answer, state, "held: dial")

        answer, calls = self._read(
            "gitea", lambda path, params, n: {"statuses": {1: other[:5], 2: [ours]}.get(params["page"], [])}
        )
        self._assert_status(answer, "pending", "held: dial")
        self.assertEqual([c[2]["page"] for c in calls], [1, 2])

        for empty in ({"statuses": []}, {"statuses": None}, {}, None):
            answer, calls = self._read("gitea", lambda path, params, n: empty)
            self.assertEqual(answer, {"status": None})
            self.assertEqual(len(calls), 1)

        answer, calls = self._read(
            "gitea", lambda path, params, n: {"statuses": other[:5] if params["page"] == 1 else []}
        )
        self.assertEqual(answer, {"status": None})
        self.assertEqual(len(calls), 2)

        with self.assertRaises(WorkspaceError):
            self._read("gitea", lambda path, params, n: {"statuses": other})

    def test_commit_status_get_combined_status_counts_the_page_as_the_forge_sent_it(self) -> None:
        """A row that is no object still fills its page, and statuses that are no list were not read: neither is "none"."""
        from workspace_paths import WorkspaceError

        gh_ours = {"context": self.CONTEXT, "state": "success", "description": "eligible low"}
        gh_other = [{"context": f"ci/job-{i}", "state": "success", "description": ""} for i in range(99)]
        # GitHub: a full first page with one row that is no object is still full, so page 2 is read.
        answer, calls = self._read(
            "github", lambda path, params, n: {"statuses": gh_other + ["junk"] if params["page"] == 1 else [gh_ours]}
        )
        self._assert_status(answer, "success", "eligible low")
        self.assertEqual([c[2]["page"] for c in calls], [1, 2])

        ea_ours = {"context": self.CONTEXT, "status": "success", "description": "eligible low"}
        # Gitea: a page of rows that are no objects is not the empty page that ends the read.
        answer, calls = self._read(
            "gitea", lambda path, params, n: {"statuses": {1: ["junk", 7], 2: [ea_ours]}.get(params["page"], [])}
        )
        self._assert_status(answer, "success", "eligible low")
        self.assertEqual([c[2]["page"] for c in calls], [1, 2])

        for name in ("github", "gitea"):
            for malformed in ({"statuses": {"0": gh_ours}}, {"statuses": "success"}, {"statuses": 3}, [gh_ours], "ok"):
                with self.subTest(forge=name, malformed=repr(malformed)[:30]):
                    with self.assertRaises(WorkspaceError) as caught:
                        self._read(name, lambda path, params, n: malformed)
                    self.assertEqual(caught.exception.status, 502)

    def test_commit_status_get_gitlab_reads_the_newest_status_of_the_name(self) -> None:
        from workspace_paths import WorkspaceError

        def row(row_id: int, state: str, name: str = self.CONTEXT) -> dict[str, Any]:
            return {"id": row_id, "name": name, "status": state, "description": f"d{row_id}"}

        answer, calls = self._read("gitlab", lambda path, params, n: [row(7, "success")])
        self._assert_status(answer, "success", "d7")
        self.assertEqual(
            calls,
            [(
                "GET",
                f"projects/acme%2Finfra/repository/commits/{self.SHA}/statuses",
                {"name": self.CONTEXT, "order_by": "id", "sort": "desc", "per_page": 100},
            )],
        )

        # The highest id is the newest, whatever order the rows come in, and
        # a row of another name is not ours even if the filter let it through.
        for rows in (
            [row(9, "pending"), row(7, "success")],
            [row(7, "success"), row(9, "pending")],
            [row(12, "success", name="other"), row(7, "success"), row(9, "pending")],
        ):
            answer, _ = self._read("gitlab", lambda path, params, n: rows)
            self._assert_status(answer, "pending", "d9")

        for forge_state, state in (
            ("success", "success"), ("pending", "pending"), ("running", "pending"), ("created", "pending"),
            ("failed", "failure"), ("canceled", "failure"), ("skipped", "failure"),
        ):
            with self.subTest(state=forge_state):
                answer, _ = self._read("gitlab", lambda path, params, n: [row(3, forge_state)])
                self._assert_status(answer, state, "d3")

        for empty in ([], None, [row(4, "success", name="other")]):
            answer, calls = self._read("gitlab", lambda path, params, n: empty)
            self.assertEqual(answer, {"status": None})
            self.assertEqual(len(calls), 1)

        # A full page may have left newer rows unread.
        with self.assertRaises(WorkspaceError):
            self._read("gitlab", lambda path, params, n: [row(i, "success") for i in range(1, 101)])

    def test_commit_status_get_bitbucket_reads_the_build_status_of_the_key(self) -> None:
        from workspace_paths import WorkspaceError

        def row(key: str, state: str, updated: str = "2026-12-01T00:00:00+00:00") -> dict[str, Any]:
            return {"type": "build", "key": key, "state": state, "description": f"{key} {state}", "updated_on": updated}

        api_root = "https://api.bitbucket.org/2.0"
        path = f"repositories/acme/infra/commit/{self.SHA}/statuses"
        answer, calls = self._read(
            "bitbucket", lambda p, params, n: {"values": [row("ci", "FAILED"), row(self.CONTEXT, "SUCCESSFUL")]}
        )
        self._assert_status(answer, "success", f"{self.CONTEXT} SUCCESSFUL")
        self.assertEqual(calls, [("GET", path, {"pagelen": 100})])

        for forge_state, state in (
            ("INPROGRESS", "pending"), ("FAILED", "failure"), ("STOPPED", "failure"), ("SUCCESSFUL", "success"),
        ):
            with self.subTest(state=forge_state):
                answer, _ = self._read("bitbucket", lambda p, params, n: {"values": [row(self.CONTEXT, forge_state)]})
                self._assert_status(answer, state, f"{self.CONTEXT} {forge_state}")

        # The key is on a later page: the `next` link is followed.
        answer, calls = self._read(
            "bitbucket",
            lambda p, params, n: (
                {"values": [row("ci", "FAILED")], "next": f"{api_root}/{path}?page=2"}
                if n == 1
                else {"values": [row(self.CONTEXT, "INPROGRESS")]}
            ),
        )
        self._assert_status(answer, "pending", f"{self.CONTEXT} INPROGRESS")
        self.assertEqual([c[1] for c in calls], [path, f"{path}?page=2"])

        for empty in ({"values": []}, {}, None, {"values": [row("ci", "SUCCESSFUL")]}):
            answer, _ = self._read("bitbucket", lambda p, params, n: empty)
            self.assertEqual(answer, {"status": None})

        # More rows than the read's ceiling and none of ours: unread.
        with self.assertRaises(WorkspaceError):
            self._read(
                "bitbucket",
                lambda p, params, n: {
                    "values": [row(f"ci-{n}-{i}", "SUCCESSFUL") for i in range(100)],
                    "next": f"{api_root}/{path}?page={n + 1}",
                },
            )

    def test_commit_status_get_bitbucket_datacenter_reads_the_build_status_of_the_key(self) -> None:
        from workspace_paths import WorkspaceError

        def row(key: str, state: str, added: int = 1) -> dict[str, Any]:
            return {"key": key, "name": key, "state": state, "description": f"{key} {state}", "dateAdded": added}

        path = f"rest/build-status/1.0/commits/{self.SHA}"
        answer, calls = self._read(
            "bitbucket-datacenter",
            lambda p, params, n: {"values": [row("ci", "FAILED"), row(self.CONTEXT, "SUCCESSFUL")], "isLastPage": True},
        )
        self._assert_status(answer, "success", f"{self.CONTEXT} SUCCESSFUL")
        self.assertEqual([(c[0], c[1]) for c in calls], [("GET", path)])
        self.assertEqual(calls[0][2]["start"], 0)

        for forge_state, state in (
            ("INPROGRESS", "pending"), ("FAILED", "failure"), ("CANCELLED", "failure"), ("UNKNOWN", "failure"),
        ):
            with self.subTest(state=forge_state):
                answer, _ = self._read(
                    "bitbucket-datacenter", lambda p, params, n: {"values": [row(self.CONTEXT, forge_state)]}
                )
                self._assert_status(answer, state, f"{self.CONTEXT} {forge_state}")

        # The key is on a later page: `nextPageStart` is followed.
        answer, calls = self._read(
            "bitbucket-datacenter",
            lambda p, params, n: (
                {"values": [row("ci", "FAILED")], "isLastPage": False, "nextPageStart": 1}
                if params["start"] == 0
                else {"values": [row(self.CONTEXT, "INPROGRESS")], "isLastPage": True}
            ),
        )
        self._assert_status(answer, "pending", f"{self.CONTEXT} INPROGRESS")
        self.assertEqual([c[2]["start"] for c in calls], [0, 1])

        for empty in ({"values": [], "isLastPage": True}, {}, None, {"values": [row("ci", "SUCCESSFUL")]}):
            answer, _ = self._read("bitbucket-datacenter", lambda p, params, n: empty)
            self.assertEqual(answer, {"status": None})

        with self.assertRaises(WorkspaceError):
            self._read(
                "bitbucket-datacenter",
                lambda p, params, n: {
                    "values": [row(f"ci-{params['start']}-{i}", "SUCCESSFUL") for i in range(100)],
                    "isLastPage": False,
                    "nextPageStart": params["start"] + 100,
                },
            )


if __name__ == "__main__":
    unittest.main()
