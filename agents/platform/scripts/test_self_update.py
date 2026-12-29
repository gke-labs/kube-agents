"""Unit tests for self_update_worker and self_update_watch."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import yaml

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import release_broker as rb  # noqa: E402
import self_update_report as report  # noqa: E402
import self_update_watch as watch  # noqa: E402
import self_update_worker as worker  # noqa: E402


class FakeVcsAndForge:
    """In-memory multi-branch git simulator matching vcs_client + forge verbs."""

    def __init__(self, initial_files: dict[str, str], base_branch: str = "main") -> None:
        self.base_branch = base_branch
        self.branches: dict[str, dict[str, str]] = {base_branch: dict(initial_files)}
        self.branch_revs: dict[str, str] = {base_branch: "a" * 40}
        self.branch_ancestors: dict[str, set[str]] = {base_branch: {"a" * 40}}
        self.workspaces: dict[str, tuple[str, Path, str]] = {}
        self.proposals: list[dict[str, Any]] = []
        self.comments: list[dict[str, Any]] = []
        self.next_pr = 1
        self.next_rev = 1
        self.publish_calls: list[dict[str, Any]] = []
        self.clone_symlinks: list[bool] = []
        self.deleted_branches: list[str] = []
        self.event_log: list[str] = []
        self.tmp = Path(tempfile.mkdtemp(prefix="ka-fake-vcs-"))
        self.refuse_create_code: str = ""
        self.refuse_delete_branches: set[str] = set()
        self._next_ws = 0

    def cleanup(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _new_sha(self) -> str:
        self.next_rev += 1
        return f"{self.next_rev:040x}"

    def clone(
        self,
        repo: str,
        branch: str | None = None,
        *,
        force: bool = False,
        key: str | None = None,
        symlinks: bool = True,
    ) -> dict[str, Any]:
        br = branch or self.base_branch
        self.clone_symlinks.append(symlinks)
        self._next_ws += 1
        ws = self.tmp / f"ws-{self._next_ws}-{br.replace('/', '_')}"
        ws.mkdir(parents=True, exist_ok=True)
        for rel, content in self.branches[br].items():
            target = ws / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        rev = self.branch_revs[br]
        k = key or repo
        self.workspaces[k] = (br, ws, rev)
        return {"path": str(ws), "branch": br, "baseBranch": self.base_branch, "revision": rev}

    def branch(self, repo: str, new_branch: str, *, key: str | None = None) -> dict[str, Any]:
        k = key or repo
        _, ws, base_rev = self.workspaces[k]
        self.workspaces[k] = (new_branch, ws, base_rev)
        return {"exitCode": 0, "stderr": ""}

    def commit(self, message: str, paths: tuple[str, ...] | list[str] = (), spec: str | None = None, key: str | None = None) -> dict[str, Any]:
        assert paths, "commit must pass explicit paths"
        return {"exitCode": 0}

    def publish(self, spec: str | None = None, target: str | None = None, *, advance: bool = False, key: str | None = None) -> dict[str, Any]:
        k = key or (spec or "")
        br, ws, base_rev = self.workspaces[k]
        if br in self.branches:
            existing_rev = self.branch_revs[br]
            if not advance or existing_rev != base_rev:
                err = RuntimeError("BRANCH_DIVERGED")
                err.code = "BRANCH_DIVERGED"  # type: ignore[attr-defined]
                raise err
            if not any(p["source"] == br and p["state"] == "open" for p in self.proposals):
                err = RuntimeError("CLONED_BRANCH")
                err.code = "CLONED_BRANCH"  # type: ignore[attr-defined]
                raise err
        snapshot: dict[str, str] = {}
        for p in ws.rglob("*"):
            if p.is_file() and not p.is_symlink():
                snapshot[p.relative_to(ws).as_posix()] = p.read_text(encoding="utf-8")
        new_rev = self._new_sha()
        self.branches[br] = snapshot
        self.branch_revs[br] = new_rev
        self.branch_ancestors.setdefault(br, set()).add(new_rev)
        self.workspaces[k] = (br, ws, new_rev)
        self.publish_calls.append({"branch": br, "target": target, "advance": advance})
        self.event_log.append(f"publish:{br}:{advance}")
        return {"branch": br, "revision": new_rev}

    def discard(self, spec: str | None = None, key: str | None = None) -> dict[str, Any]:
        k = key or (spec or "")
        self.workspaces.pop(k, None)
        return {}

    def forge(self, verb: str, payload: dict[str, Any]) -> dict[str, Any]:
        if verb == "identity":
            return {"identity": {"login": "kube-agents-bot[bot]"}}
        if verb == "branch-view":
            br = payload["branch"]
            exists = br in self.branches
            out: dict[str, Any] = {"name": br, "exists": exists}
            if exists:
                out["revision"] = self.branch_revs[br]
            return {"branch": out}
        if verb == "branch-delete":
            br = payload["branch"]
            rev = payload.get("revision")
            assert isinstance(rev, str) and len(rev) == 40, "branch-delete requires 40-char revision"
            assert self.branch_revs.get(br) == rev, f"branch-delete revision mismatch: {rev} != {self.branch_revs.get(br)}"
            if br in self.refuse_delete_branches:
                raise RuntimeError("branch tip never carried a merged or closed proposal")
            self.branches.pop(br, None)
            self.branch_revs.pop(br, None)
            self.deleted_branches.append(br)
            self.event_log.append(f"branch-delete:{br}")
            return {}
        if verb == "proposal-list":
            src = payload.get("source")
            state = payload.get("state", "open")
            items = [
                p
                for p in self.proposals
                if (state == "all" or p["state"] == state) and (not src or p["source"] == src)
            ]
            return {"proposals": items}
        if verb == "proposal-view":
            num = payload["number"]
            for p in self.proposals:
                if p["number"] == num:
                    resp: dict[str, Any] = {"proposal": dict(p)}
                    if payload.get("comments"):
                        resp["comments"] = [dict(c) for c in self.comments if c["number"] == num]
                    return resp
            return {}
        if verb == "proposal-create":
            if self.refuse_create_code:
                err = RuntimeError("refused")
                err.code = self.refuse_create_code  # type: ignore[attr-defined]
                raise err
            num = self.next_pr
            self.next_pr += 1
            prop = {
                "number": num,
                "url": f"https://github.com/acme/infra/pull/{num}",
                "state": "open",
                "title": payload["title"],
                "body": payload["body"],
                "source": payload["source"],
                "sourceRepo": "acme/infra",
                "target": payload["target"],
                "author": "kube-agents-bot[bot]",
            }
            self.proposals.append(prop)
            self.event_log.append(f"proposal-create:{num}")
            return {"proposal": dict(prop)}
        if verb == "proposal-update":
            num = payload["number"]
            for p in self.proposals:
                if p["number"] == num:
                    if "title" in payload:
                        p["title"] = payload["title"]
                    if "body" in payload:
                        p["body"] = payload["body"]
                    self.event_log.append(f"proposal-update:{num}")
                    return {"proposal": dict(p)}
            raise AssertionError(f"missing PR {num}")
        if verb == "proposal-comment":
            comment = {"number": payload["number"], "body": payload["body"], "author": "kube-agents-bot[bot]"}
            self.comments.append(comment)
            self.event_log.append(f"proposal-comment:{payload['number']}")
            return {"comment": comment}
        raise AssertionError(f"unexpected forge verb {verb}")


def _fake_kubectl(
    version: str = "0.33.0",
    *,
    has_argocd: bool = True,
    has_flux: bool = False,
    has_configsync: bool = False,
    dev_tag: str = "dev-test-123",
    pods: list[dict[str, Any]] | None = None,
    pa_conditions: list[dict[str, Any]] | None = None,
    extra_apps: list[dict[str, Any]] | None = None,
) -> worker.KubectlFn:
    pa = {
        "metadata": {
            "name": "platform-agent",
            "namespace": "kubeagents-system",
            "labels": {"app.kubernetes.io/version": version},
            "annotations": {"meta.helm.sh/release-name": "kube-agents"},
        },
        "status": {
            "conditions": pa_conditions
            if pa_conditions is not None
            else [{"type": "Ready", "status": "True", "reason": "Reconciled"}]
        },
        "spec": {
            "deployment": {
                "tag": dev_tag,
                "env": [
                    {"name": "KUBEAGENTS_AUTOMERGE", "value": "practice"},
                    {"name": "KUBEAGENTS_AUTOMERGE_MAX_RISK", "value": "low"},
                    {"name": "MY_API_KEY", "value": "should-be-filtered"},
                ],
            },
            "harness": {
                "clusterName": "kube-agents-host",
                "projectId": "demo-proj",
                "location": "us-east4",
                "driftDetector": {"enabled": True, "subscription": "platform-agent-drift-audit-sub"},
                "experimental": {"shellSandbox": {"image": "us-east4-docker.pkg.dev/demo-proj/ka/sandbox:dev-123"}},
                "hermes": {"agentHome": "/opt/data", "dashboardEnabled": True, "pluginsDebug": False},
                "memory": {"provider": "multiuser_memory", "memoryEnabled": False, "userProfileEnabled": False},
            },
            "integration": {
                "github": {"org": "acme", "gitRepo": "acme/infra"},
                "slack": {"enabled": True, "homeChannel": "C123"},
                "googleChat": {"enabled": False, "homeChannel": "spaces/X"},
            },
            "scope": {"maxProjects": 100, "projects": []},
            "security": {
                "serviceAccountName": "kubeagents-platform-agent",
                "serviceAccountAnnotations": {
                    "iam.gke.io/gcp-service-account": "kubeagents-platform-gsa@demo-proj.iam.gserviceaccount.com"
                },
            },
        },
    }
    op_dep = {
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {
                            "name": "manager",
                            "image": f"ghcr.io/gke-labs/kube-agents/k8s-operator:{version}",
                            "env": [
                                {"name": "ENABLE_WEBHOOKS", "value": "true"},
                                {"name": "A2A_MCP_DOOR", "value": "true"},
                                {"name": "A2A_AGENT_DOOR", "value": "true"},
                                {"name": "OPERATOR_IMAGE", "value": "ghcr.io/gke-labs/kube-agents/k8s-operator:0.33.0"},
                            ],
                        }
                    ]
                }
            }
        }
    }
    crds = {"podmonitorings.monitoring.googleapis.com", "certificates.cert-manager.io"}
    if has_argocd:
        crds.add("applications.argoproj.io")
    if has_flux:
        crds.add("ocirepositories.source.toolkit.fluxcd.io")
    if has_configsync:
        crds.add("rootsyncs.configsync.gke.io")

    apps = list(extra_apps) if extra_apps else []

    default_pods = pods if pods is not None else [
        {
            "metadata": {"name": "kube-agents-controller-manager-abc"},
            "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
            "spec": {"containers": [{"name": "manager"}]},
        },
        {
            "metadata": {"name": "platform-agent-gateway-abc"},
            "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
            "spec": {
                "containers": [
                    {
                        "name": "platform-agent",
                        "env": [{"name": "K", "valueFrom": {"secretKeyRef": {"name": "platform-agent-secrets", "key": "K"}}}],
                    }
                ]
            },
        },
        {
            "metadata": {"name": "platform-agent-credential-proxy-abc"},
            "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
            "spec": {"containers": [{"name": "proxy"}]},
        },
        {
            "metadata": {"name": "platform-agent-shell-0"},
            "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
            "spec": {
                "volumes": [{"name": "keys", "secret": {"secretName": "platform-agent-shell-authorized-keys"}}],
                "containers": [{"name": "shell"}],
            },
        },
        {
            "metadata": {"name": "github-token-minter-abc"},
            "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
            "spec": {
                "containers": [
                    {
                        "name": "minter",
                        "env": [{"name": "A", "valueFrom": {"secretKeyRef": {"name": "github-app-credentials", "key": "A"}}}],
                    }
                ]
            },
        },
    ]

    def fn(argv: list[str] | tuple[str, ...]) -> tuple[int, str, str]:
        args = list(argv)
        if "get" in args and ("secret" in args or "secrets" in args):
            raise AssertionError("self-update must never read Kubernetes Secrets")
        if args == ["-n", "kubeagents-system", "get", "platformagent", "platform-agent", "-o", "json"]:
            return 0, json.dumps(pa), ""
        if args == ["-n", "kubeagents-system", "get", "deployment", "kube-agents-controller-manager", "-o", "json"]:
            return 0, json.dumps(op_dep), ""
        if len(args) >= 3 and args[0] == "get" and args[1] == "crd":
            return (0, f"crd/{args[2]}\n", "") if args[2] in crds else (1, "", "not found")
        if args[:3] == ["get", "applications.argoproj.io", "-A"]:
            return 0, json.dumps({"items": apps}), ""
        if args == ["-n", "kubeagents-system", "get", "pods", "-o", "json"]:
            return 0, json.dumps({"items": default_pods}), ""
        if args[:2] == ["get", "ocirepositories.source.toolkit.fluxcd.io"]:
            return 0, json.dumps({"items": []}), ""
        if args[:2] == ["get", "rootsyncs.configsync.gke.io"]:
            return 0, json.dumps({"items": []}), ""
        if args[:2] == ["get", "reposyncs.configsync.gke.io"]:
            return 0, json.dumps({"items": []}), ""
        return 1, "", "not found"

    return fn


def _fake_release_data(target: str, *, since: str = "0.60.0", etag: str = '"e1"') -> dict[str, Any]:
    rel = {
        "tag": target,
        "name": f"Release {target}",
        "published_at": "2026-12-16T06:34:42Z",
        "html_url": f"https://github.com/gke-labs/kube-agents/releases/tag/{target}",
        "breaking": [],
        "breaking_total": 0,
        "affected_security": [],
        "affected_security_total": 0,
        "not_affected_security_count": 2,
        "known_issues": [],
        "known_issues_total": 0,
        "features": [f"feat: feature in {target} ([#42](https://github.com/gke-labs/kube-agents/pull/42))"],
        "features_total": 1,
        "fixes": [f"fix: bugfix in {target}"],
        "fixes_total": 1,
        "other_count": 0,
        "total_changes": 2,
        "assets": {
            "checksums": f"https://github.com/gke-labs/kube-agents/releases/download/{target}/checksums.txt",
        },
    }
    return {
        "status": rb.STATUS_OK,
        "repository": rb.UPSTREAM_REPO,
        "etag": etag,
        "latest": rel,
        "target": rel,
        "releases": [rel],
        "range_complete": True,
        "links": rb.build_links(since, target, rel["assets"]),
    }


def _argo_app_yaml(version: str = "0.33.0") -> str:
    return (
        "apiVersion: argoproj.io/v1alpha1\n"
        "kind: Application\n"
        "metadata:\n"
        "  name: kube-agents\n"
        "  namespace: argocd\n"
        "spec:\n"
        "  destination:\n"
        "    server: https://kubernetes.default.svc\n"
        "    namespace: kubeagents-system\n"
        "  source:\n"
        "    repoURL: ghcr.io/gke-labs/kube-agents/charts\n"
        "    chart: kube-agents\n"
        f"    targetRevision: \"{version}\"\n"
    )


class SelfUpdateWorkerTest(unittest.TestCase):
    def setUp(self) -> None:
        env_patch = mock.patch.dict(os.environ, {}, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        for env_key in (
            worker.MODE_ENV,
            worker.WRITE_MODE_ENV,
            worker.KUBE_AGENTS_VERSION_ENV,
            worker.CLUSTER_NAME_ENV,
            worker.NAMESPACE_ENV,
            worker.AGENT_NAME_ENV,
            worker.BROKER_URL_ENV,
            watch.HOME_OVERRIDE_ENV,
            watch.HERMES_HOME_ENV,
            watch.SANDBOX_VCS_ROOT_ENV,
        ):
            os.environ.pop(env_key, None)

    def test_scan_and_surgical_bump_preserves_comments_and_quotes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest = (
                "# Keep this comment\n"
                "apiVersion: argoproj.io/v1alpha1\n"
                "kind: Application\n"
                "metadata:\n"
                "  name: kube-agents\n"
                "  namespace: argocd\n"
                "spec:\n"
                "  source:\n"
                "    repoURL: ghcr.io/gke-labs/kube-agents/charts\n"
                "    chart: kube-agents\n"
                '    targetRevision: "0.60.0" # pin comment\n'
                "  destination:\n"
                "    server: https://kubernetes.default.svc\n"
                "    namespace: kubeagents-system\n"
            )
            p = root / "argocd" / "apps" / "kube-agents.yaml"
            p.parent.mkdir(parents=True)
            p.write_text(manifest, encoding="utf-8")

            decls = worker.scan_repo_declarations(root, "kube-agents-host")
            self.assertEqual(len(decls), 1)
            d = decls[0]
            self.assertEqual(d.current_version, "0.60.0")
            self.assertTrue(d.is_official)
            updated = worker.replace_yaml_scalar_on_line(manifest, d.line_index, "targetRevision", "0.61.0")
            self.assertIn('    targetRevision: "0.61.0" # pin comment\n', updated)
            self.assertEqual(updated.replace("0.61.0", "0.60.0"), manifest)

    def test_bump_then_update_single_pr_then_next_release_lifecycle(self) -> None:
        fake = FakeVcsAndForge({"argocd/apps/kube-agents.yaml": _argo_app_yaml("0.33.0")})
        self.addCleanup(fake.cleanup)
        kubectl = _fake_kubectl(version="0.33.0")

        # 0. Default mode is notify: opens no PR and does not clone the repo.
        self.assertEqual(worker.DEFAULT_MODE, worker.MODE_NOTIFY)
        for raw in (None, "", "   ", "notify", "disbled-typo"):
            self.assertEqual(worker.normalize_mode(raw), worker.MODE_NOTIFY)
        self.assertEqual(worker.normalize_mode("on"), worker.MODE_ON)
        self.assertEqual(worker.normalize_mode("off"), worker.MODE_OFF)
        r0 = worker.run_worker(
            kubectl=kubectl,
            release_check=lambda p: _fake_release_data("0.60.0", since="0.33.0", etag='"e60"'),
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
        )
        self.assertEqual(r0["status"], worker.STATUS_NOTIFY_ONLY)
        self.assertEqual(len(fake.proposals), 0)
        self.assertEqual(len(fake.clone_symlinks), 0)

        # 1. Mode on -> opens bump PR #1 at 0.60.0; upgrade-guide-reviewed is NOT auto-verified.
        r1 = worker.run_worker(
            mode=worker.MODE_ON,
            kubectl=kubectl,
            release_check=lambda p: _fake_release_data("0.60.0", since="0.33.0", etag='"e60"'),
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
        )
        self.assertEqual(r1["status"], worker.STATUS_PR_OPENED)
        self.assertEqual(r1["action"], worker.ACTION_BUMP)
        self.assertEqual(r1["rel_path"], "argocd/apps/kube-agents.yaml")
        self.assertEqual(len(fake.proposals), 1)
        body1 = fake.proposals[0]["body"]
        self.assertNotIn("\u2014", body1)
        self.assertIn("https://github.com/gke-labs/kube-agents/compare/0.33.0...0.60.0", body1)
        self.assertIn("## Pre-merge tasks", body1)
        self.assertIn("## Post-merge verification", body1)
        self.assertIn("- [ ] Review the pinned upgrade guide", body1)
        self.assertIn("<!-- task:upgrade-guide-reviewed:range:0.33.0..0.60.0 -->", body1)
        self.assertIn("<!-- task:nats-bus-hop -->", body1)
        ug_task = next(t for t in r1["pre_merge_tasks"] if t["id"] == "upgrade-guide-reviewed")
        self.assertFalse(ug_task["checked"])
        self.assertFalse(ug_task["auto_verified"])
        branch = r1["branch"]
        self.assertFalse(branch.startswith("platform-agent/schedule"))
        self.assertEqual(
            yaml.safe_load(fake.branches[branch]["argocd/apps/kube-agents.yaml"])["spec"]["source"]["targetRevision"],
            "0.60.0",
        )

        # 2. Re-run at same version -> unchanged, no second PR, no second publish.
        r2 = worker.run_worker(
            mode=worker.MODE_ON,
            kubectl=kubectl,
            release_check=lambda p: _fake_release_data("0.60.0", since="0.33.0", etag='"e60"'),
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
            force=True,
        )
        self.assertEqual(r2["status"], worker.STATUS_PR_UNCHANGED)
        self.assertEqual(len(fake.proposals), 1)
        self.assertEqual(len(fake.publish_calls), 1)

        # 3. Newer release 0.61.0 while PR #1 is still open -> updates PR #1 in place.
        r3 = worker.run_worker(
            mode=worker.MODE_ON,
            kubectl=kubectl,
            release_check=lambda p: _fake_release_data("0.61.0", since="0.33.0", etag='"e61"'),
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
        )
        self.assertEqual(r3["status"], worker.STATUS_PR_UPDATED)
        self.assertEqual(r3["pr_number"], 1)
        self.assertEqual(len(fake.proposals), 1)
        self.assertTrue(fake.publish_calls[-1]["advance"])
        self.assertEqual(
            yaml.safe_load(fake.branches[branch]["argocd/apps/kube-agents.yaml"])["spec"]["source"]["targetRevision"],
            "0.61.0",
        )

        # 4. Simulate merging PR #1 into main, leaving a stale branch behind.
        fake.branches["main"] = dict(fake.branches[branch])
        fake.proposals[0]["state"] = "merged"

        # 5. Release 0.62.0 -> deletes stale branch, opens bump PR #2 touching 1 line.
        r4 = worker.run_worker(
            mode=worker.MODE_ON,
            kubectl=_fake_kubectl(version="0.61.0"),
            release_check=lambda p: _fake_release_data("0.62.0", since="0.61.0", etag='"e62"'),
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
        )
        self.assertEqual(r4["status"], worker.STATUS_PR_OPENED)
        self.assertEqual(r4["action"], worker.ACTION_BUMP)
        self.assertEqual(r4["pr_number"], 2)
        self.assertIn(branch, fake.deleted_branches)
        self.assertEqual(
            yaml.safe_load(fake.branches[branch]["argocd/apps/kube-agents.yaml"])["spec"]["source"]["targetRevision"],
            "0.62.0",
        )

    def test_no_repo_or_no_manifest_returns_notify_only_and_placeholder_skips(self) -> None:
        r = worker.run_worker(
            mode=worker.MODE_ON,
            kubectl=_fake_kubectl(version="0.23.0", has_argocd=False),
            release_check=lambda p: _fake_release_data("0.61.0", since="0.23.0"),
            managed_repos_fn=lambda: [],
        )
        self.assertEqual(r["status"], worker.STATUS_NOTIFY_ONLY)
        self.assertEqual(r["current_version"], "0.23.0")
        self.assertEqual(r["target_version"], "0.61.0")

        # Repo with no declarative kube-agents manifest returns notify_only (no bootstrap PR).
        fake_empty = FakeVcsAndForge({"README.md": "# infra\n"})
        self.addCleanup(fake_empty.cleanup)
        r_missing = worker.run_worker(
            mode=worker.MODE_ON,
            kubectl=_fake_kubectl(version="0.60.0"),
            release_check=lambda p: _fake_release_data("0.61.0", since="0.60.0"),
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake_empty.forge,
            vcs=fake_empty,
        )
        self.assertEqual(r_missing["status"], worker.STATUS_NOTIFY_ONLY)
        self.assertIn("no declarative kube-agents", r_missing["reason"])
        self.assertEqual(len(fake_empty.proposals), 0)

        # watch.run_watch passes --mode=notify by default when env var is unset.
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(worker.MODE_ENV, None)
            captured_args: list[str] = []

            def rec(args: list[str]) -> dict[str, Any]:
                captured_args.extend(args)
                return {"status": worker.STATUS_UP_TO_DATE, "target_version": "0.61.0"}

            watch.run_watch(ledger_dir=Path(td), runner=rec)
            self.assertIn("--mode=notify", captured_args)

        r_dev = worker.run_worker(
            mode=worker.MODE_ON,
            kubectl=_fake_kubectl(version="0.1.0"),
            release_check=lambda p: (_ for _ in ()).throw(AssertionError("should not fetch")),
        )
        self.assertEqual(r_dev["status"], worker.STATUS_SKIPPED_DEV)

    def test_watch_ledger_dedup_and_backoff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ldir = Path(td)
            # 1. up_to_date caches its ETag; next tick sends it and stays silent on 304 (preserving ETag if omitted).
            msg_ok, _ = watch.run_watch(
                ledger_dir=ldir,
                runner=lambda args: {"status": worker.STATUS_UP_TO_DATE, "target_version": "0.60.0", "etag": '"e60"'},
                clock=lambda: 500.0,
            )
            self.assertEqual(msg_ok, "")
            self.assertEqual(watch.load_ledger(ldir / watch.LEDGER_FILENAME).get("etag"), '"e60"')

            seen_304_args: list[str] = []

            def r_304(args: list[str]) -> dict[str, Any]:
                seen_304_args.extend(args)
                return {"status": worker.STATUS_NOT_MODIFIED}

            msg_304, _ = watch.run_watch(ledger_dir=ldir, runner=r_304, clock=lambda: 600.0)
            self.assertEqual(msg_304, "")
            self.assertIn('--etag="e60"', seen_304_args)
            self.assertEqual(watch.load_ledger(ldir / watch.LEDGER_FILENAME).get("etag"), '"e60"')

            # 1b. up_to_date without an ETag clears a previously cached ETag.
            watch.run_watch(
                ledger_dir=ldir,
                runner=lambda args: {"status": worker.STATUS_UP_TO_DATE, "target_version": "0.60.0"},
                clock=lambda: 700.0,
            )
            self.assertNotIn("etag", watch.load_ledger(ldir / watch.LEDGER_FILENAME))
            watch.run_watch(
                ledger_dir=ldir,
                runner=lambda args: {"status": worker.STATUS_UP_TO_DATE, "target_version": "0.60.0", "etag": '"e60"'},
                clock=lambda: 800.0,
            )

            # 2. notify_only posts once, saves notes, and clears cached ETag so mode=on re-evaluates cleanly.
            msg, _ = watch.run_watch(
                mode=worker.MODE_NOTIFY,
                ledger_dir=ldir,
                runner=lambda args: {
                    "status": worker.STATUS_NOTIFY_ONLY,
                    "current_version": "0.60.0",
                    "target_version": "0.61.0",
                    "etag": '"e61"',
                    "reason": "mode is notify",
                    "links": {"release": "https://github.com/gke-labs/kube-agents/releases/tag/0.61.0"},
                    "markdown": "# notes\n",
                },
                clock=lambda: 1000.0,
            )
            self.assertIn("0.61.0", msg)
            self.assertTrue((ldir / watch.NOTES_FILENAME).exists())
            self.assertNotIn("etag", watch.load_ledger(ldir / watch.LEDGER_FILENAME))

            # 3. Repeat notify_only omits --etag, stays silent via last_notified_version, and still does not cache ETag.
            seen_notify_args: list[str] = []

            def r_notify_again(args: list[str]) -> dict[str, Any]:
                seen_notify_args.extend(args)
                return {
                    "status": worker.STATUS_NOTIFY_ONLY,
                    "current_version": "0.60.0",
                    "target_version": "0.61.0",
                    "etag": '"e61"',
                    "reason": "mode is notify",
                }

            msg2, _ = watch.run_watch(mode=worker.MODE_NOTIFY, ledger_dir=ldir, runner=r_notify_again, clock=lambda: 2000.0)
            self.assertEqual(msg2, "")
            self.assertFalse(any(a.startswith("--etag=") for a in seen_notify_args))
            self.assertNotIn("etag", watch.load_ledger(ldir / watch.LEDGER_FILENAME))

            # 4. Switching to mode=on sends no stale --etag and opens the PR; pr_opened also leaves ETag uncached.
            seen_on_args: list[str] = []

            def r_open(args: list[str]) -> dict[str, Any]:
                seen_on_args.extend(args)
                return {
                    "status": worker.STATUS_PR_OPENED,
                    "current_version": "0.60.0",
                    "target_version": "0.61.0",
                    "pr_number": 7,
                    "pr_url": "https://github.com/acme/infra/pull/7",
                    "etag": '"e61"',
                }

            msg_on, _ = watch.run_watch(mode=worker.MODE_ON, ledger_dir=ldir, runner=r_open, clock=lambda: 2500.0)
            self.assertIn("pull/7", msg_on)
            self.assertFalse(any(a.startswith("--etag=") for a in seen_on_args))
            self.assertNotIn("etag", watch.load_ledger(ldir / watch.LEDGER_FILENAME))

            # 5. Error with retry_after posts once and skips subsequent run during backoff when no PR is tracked.
            ledger = watch.load_ledger(ldir / watch.LEDGER_FILENAME)
            watch._clear_tracked_pr(ledger)
            watch.save_ledger(ldir / watch.LEDGER_FILENAME, ledger)
            msg3, _ = watch.run_watch(
                ledger_dir=ldir,
                runner=lambda args: {"status": worker.STATUS_ERROR, "error": "rate limited", "retry_after": 600},
                clock=lambda: 3000.0,
            )
            self.assertIn("rate-limited", msg3)
            called = False

            def should_skip(args: list[str]) -> dict[str, Any]:
                nonlocal called
                called = True
                return {}

            msg4, _ = watch.run_watch(ledger_dir=ldir, runner=should_skip, clock=lambda: 3100.0)
            self.assertEqual(msg4, "")
            self.assertFalse(called)

    def test_run_worker_in_sandbox_sets_hermes_vcs_root(self) -> None:
        captured: dict[str, Any] = {}

        def fake_run(argv: list[str], **kwargs: Any) -> Any:
            captured["argv"] = argv
            captured["kwargs"] = kwargs
            return subprocess.CompletedProcess(
                argv, 0, stdout=f"{worker.RESULT_SENTINEL}\n{{\"status\": \"up_to_date\"}}\n", stderr=""
            )

        with (
            mock.patch.object(watch.sandbox_exec, "sandbox_enabled", return_value=True),
            mock.patch.object(watch.sandbox_exec, "run", side_effect=fake_run),
        ):
            out = watch._run_worker_in_sandbox(["--mode", "on"])

        self.assertEqual(out["status"], "up_to_date")
        self.assertEqual(captured["argv"][:3], ["python3", "-I", watch.SANDBOX_WORKER_PATH])
        self.assertEqual(
            captured["kwargs"].get("remote_env"),
            {watch.SANDBOX_VCS_ROOT_ENV: watch.SANDBOX_VCS_ROOT},
        )
        self.assertNotIn("principal", captured["kwargs"])

    def test_pre_merge_preserves_reviewer_checks_and_reopens_on_target_change(self) -> None:
        fake = FakeVcsAndForge({"argocd/apps/kube-agents.yaml": _argo_app_yaml("0.33.0")})
        self.addCleanup(fake.cleanup)
        kubectl = _fake_kubectl(version="0.33.0")

        def rel_with_breaking(target: str, breaking_tags: list[str]) -> dict[str, Any]:
            base = _fake_release_data(target, since="0.33.0", etag=f'"{target}"')
            for tag in breaking_tags:
                base["releases"].append(
                    {
                        "tag": tag,
                        "name": f"Release {tag}",
                        "published_at": "2026-12-10T00:00:00Z",
                        "html_url": f"https://github.com/gke-labs/kube-agents/releases/tag/{tag}",
                        "breaking": [f"feat!: breaking in {tag}"],
                        "breaking_total": 1,
                        "affected_security": [],
                        "affected_security_total": 0,
                        "known_issues": [],
                        "known_issues_total": 0,
                        "features": [],
                        "features_total": 0,
                        "fixes": [],
                        "fixes_total": 0,
                        "other_count": 0,
                        "total_changes": 1,
                    }
                )
            return base

        # Clean releases also leave upgrade-guide-reviewed unchecked and not auto-verified.
        clean_tasks = report.evaluate_pre_merge_tasks(
            current_version="0.60.0",
            target_version="0.61.0",
            release_data=_fake_release_data("0.61.0", since="0.60.0"),
        )
        self.assertEqual(len(clean_tasks), 1)
        self.assertFalse(clean_tasks[0].checked)
        self.assertFalse(clean_tasks[0].auto_verified)
        self.assertEqual(clean_tasks[0].scope, "range:0.60.0..0.61.0")
        # Reviewer tick survives re-evaluation of the exact same target bump, but re-opens on 0.62.0.
        kept = report.evaluate_pre_merge_tasks(
            current_version="0.60.0",
            target_version="0.61.0",
            release_data=_fake_release_data("0.61.0", since="0.60.0"),
            previous_checked={"upgrade-guide-reviewed": "range:0.60.0..0.61.0"},
        )
        self.assertTrue(kept[0].checked)
        self.assertFalse(kept[0].auto_verified)
        reopened_clean = report.evaluate_pre_merge_tasks(
            current_version="0.60.0",
            target_version="0.62.0",
            release_data=_fake_release_data("0.62.0", since="0.60.0"),
            previous_checked={"upgrade-guide-reviewed": "range:0.60.0..0.61.0"},
        )
        self.assertFalse(reopened_clean[0].checked)
        self.assertIn("re-opened", reopened_clean[0].evidence)

        r1 = worker.run_worker(
            mode=worker.MODE_ON,
            kubectl=kubectl,
            release_check=lambda _p: rel_with_breaking("0.60.0", ["0.57.0"]),
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
        )
        self.assertEqual(r1["status"], worker.STATUS_PR_OPENED)
        body = fake.proposals[0]["body"]
        for needle in (
            "nats-bus-hop",
            "upgrade-guide-reviewed:0.33.0..0.60.0:0.57.0",
        ):
            body = "\n".join(
                line.replace("- [ ] ", "- [x] ", 1) if f"<!-- task:{needle} -->" in line else line
                for line in body.splitlines()
            ) + "\n"
        fake.proposals[0]["body"] = body
        self.assertEqual(worker.count_unchecked_pre_merge_tasks(body), 0)

        # Re-running the same 0.60.0 target keeps both reviewer checkmarks intact.
        worker.run_worker(
            mode=worker.MODE_ON,
            kubectl=kubectl,
            release_check=lambda _p: rel_with_breaking("0.60.0", ["0.57.0"]),
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
            force=True,
        )
        body_same = fake.proposals[0]["body"]
        self.assertEqual(worker.count_unchecked_pre_merge_tasks(body_same), 0)
        self.assertIn("- [x] Acknowledge the A2A NATS", body_same)
        self.assertIn("- [x] Review the pinned upgrade guide", body_same)

        # Advancing to 0.62.0 re-opens upgrade-guide-reviewed (and updates body BEFORE publishing)
        # while keeping nats-bus-hop checked.
        fake.event_log.clear()
        worker.run_worker(
            mode=worker.MODE_ON,
            kubectl=kubectl,
            release_check=lambda _p: rel_with_breaking("0.62.0", ["0.57.0", "0.62.0"]),
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
        )
        body3 = fake.proposals[0]["body"]
        self.assertEqual(worker.count_unchecked_pre_merge_tasks(body3), 1)
        self.assertIn("re-opened after target release or flagged entries changed", body3)
        self.assertIn("- [x] Acknowledge the A2A NATS", body3)
        self.assertLess(
            fake.event_log.index("proposal-update:1"),
            fake.event_log.index("publish:platform-agent/kube-agents-update-kube-agents-host:True"),
        )

    def test_post_merge_verification_pending_verified_stalled_and_closed(self) -> None:
        fake = FakeVcsAndForge({"argocd/apps/kube-agents.yaml": _argo_app_yaml("0.33.0")})
        self.addCleanup(fake.cleanup)
        r_open = worker.run_worker(
            mode=worker.MODE_ON,
            kubectl=_fake_kubectl(version="0.33.0", dev_tag="dev-123"),
            release_check=lambda _p: _fake_release_data("0.61.0", since="0.33.0"),
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
        )
        tracked = {
            "number": r_open["pr_number"],
            "version": "0.61.0",
            "repo": "acme/infra",
            "reconciler": "argocd",
            "had_dev_override": True,
        }
        # Merge PR #1 at t=1000.
        fake.proposals[0]["state"] = "merged"
        fake.proposals[0]["mergeCommit"] = "deadbeef"
        fake.proposals[0]["closed"] = "2026-12-19T20:00:00Z"

        # Immediately after merge: cluster still at 0.33.0 -> pending, silent (no comment).
        r_pend = worker.run_worker(
            kubectl=_fake_kubectl(version="0.33.0", dev_tag="dev-123"),
            release_check=lambda _p: {"status": "not_modified", "etag": '"e1"'},
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
            tracked_pr=tracked,
            now=worker._parse_iso_epoch("2026-12-19T20:05:00Z"),
        )
        self.assertEqual(r_pend["status"], worker.STATUS_POST_MERGE_PENDING)
        self.assertEqual(len(fake.comments), 0)

        # Unhealthy pod -> stalled, posts one comment.
        r_stall = worker.run_worker(
            kubectl=_fake_kubectl(
                version="0.61.0",
                dev_tag="",
                pods=[
                    {
                        "metadata": {"name": "platform-agent-gateway-x"},
                        "status": {
                            "phase": "Running",
                            "containerStatuses": [{"state": {"waiting": {"reason": "CrashLoopBackOff"}}}],
                        },
                        "spec": {"containers": []},
                    }
                ],
            ),
            release_check=lambda _p: {"status": "not_modified", "etag": '"e1"'},
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
            tracked_pr=tracked,
            now=worker._parse_iso_epoch("2026-12-19T20:10:00Z"),
        )
        self.assertEqual(r_stall["status"], worker.STATUS_POST_MERGE_STALLED)
        self.assertTrue(r_stall["comment_posted"])
        self.assertEqual(len(fake.comments), 1)

        # Healthy rollout + synced Argo CD Application -> verified, checks off PR body and comments once.
        synced_app = {
            "metadata": {"name": "kube-agents", "namespace": "argocd"},
            "spec": {
                "source": {
                    "repoURL": "ghcr.io/gke-labs/kube-agents/charts",
                    "chart": "kube-agents",
                    "targetRevision": "0.61.0",
                }
            },
            "status": {
                "sync": {"status": "Synced", "revision": "0.61.0"},
                "health": {"status": "Healthy"},
            },
        }
        # A2ABusImageHeld and ShellSandboxPinned prevent post-merge verification from passing.
        r_held = worker.run_worker(
            kubectl=_fake_kubectl(
                version="0.61.0",
                dev_tag="0.61.0",
                extra_apps=[synced_app],
                pa_conditions=[
                    {"type": "Ready", "status": "True", "reason": "Reconciled"},
                    {"type": "A2ABusImageHeld", "status": "True", "reason": "OlderBusImageRefused"},
                    {"type": "ShellSandboxPinned", "status": "True", "reason": "ImageDiffersFromOperator"},
                ],
            ),
            release_check=lambda _p: {"status": "not_modified", "etag": '"e1"'},
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
            tracked_pr=tracked,
            last_post_merge_state=r_stall["post_merge_state"],
        )
        self.assertEqual(r_held["status"], worker.STATUS_POST_MERGE_STALLED)
        held_map = {t["id"]: t for t in r_held["tasks"]}
        self.assertFalse(held_map["post-conditions-healthy"]["checked"])
        self.assertFalse(held_map["post-dev-override-cleared"]["checked"])

        r_ok = worker.run_worker(
            kubectl=_fake_kubectl(version="0.61.0", dev_tag="", extra_apps=[synced_app]),
            release_check=lambda _p: {"status": "not_modified", "etag": '"e1"'},
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
            tracked_pr=tracked,
            last_post_merge_state=r_stall["post_merge_state"],
        )
        self.assertEqual(r_ok["status"], worker.STATUS_POST_MERGE_VERIFIED)
        self.assertTrue(r_ok["verified"])
        self.assertTrue(r_ok["comment_posted"])
        self.assertEqual(len(fake.comments), 2)
        post_block = worker._extract_marked_block(fake.proposals[0]["body"], worker.POST_MERGE_START, worker.POST_MERGE_END)
        self.assertNotIn("- [ ] ", post_block)
        self.assertIn("- [x] Dev `spec.deployment.tag` override cleared", post_block)

        # Closed unmerged PR returns pr_closed under verify_only.
        fake.proposals[0]["state"] = "closed"
        fake.proposals[0]["mergeCommit"] = None
        r_closed = worker.run_worker(
            kubectl=_fake_kubectl(version="0.33.0"),
            release_check=lambda _p: {"status": "not_modified"},
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
            tracked_pr=tracked,
            verify_only=True,
        )
        self.assertEqual(r_closed["status"], worker.STATUS_PR_CLOSED)

    def test_symlink_and_path_traversal_refused(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            outside = Path(td) / "outside.txt"
            outside.write_text("do-not-touch", encoding="utf-8")
            root.mkdir()
            (root / "apps").mkdir()
            os.symlink(outside, root / "apps" / "kube-agents.yaml")
            with self.assertRaises(worker.WorkerError):
                worker._write_text_nofollow(root, "apps/kube-agents.yaml", "pwned")
            with self.assertRaises(worker.WorkerError):
                worker._write_text_nofollow(root, "../outside.txt", "pwned")
            self.assertEqual(outside.read_text(encoding="utf-8"), "do-not-touch")

    def test_yaml_scanner_block_scalar_flow_source_and_crlf(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # `---` inside a ConfigMap block scalar must NOT be scanned as a live Application.
            (root / "example-cm.yaml").write_text(
                "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: docs\ndata:\n  ex: |\n"
                "    ---\n    apiVersion: argoproj.io/v1alpha1\n    kind: Application\n"
                "    spec:\n      source:\n        chart: kube-agents\n        targetRevision: 0.50.0\n",
                encoding="utf-8",
            )
            self.assertEqual(worker.scan_repo_declarations(root, "c1"), [])

            # Multi-source with flow-style sources[0] still finds sources[1].
            (root / "multi.yaml").write_text(
                "apiVersion: argoproj.io/v1alpha1\r\nkind: Application\r\nmetadata:\r\n  name: ka\r\n"
                "spec:\r\n  destination:\r\n    server: https://kubernetes.default.svc\r\n"
                "  sources:\r\n    - {repoURL: https://github.com/acme/infra, ref: values}\r\n"
                "    - repoURL: ghcr.io/gke-labs/kube-agents/charts\r\n"
                "      chart: kube-agents\r\n"
                "      targetRevision: 0.60.0  # pinned\r\n",
                encoding="utf-8",
            )
            decls = worker.scan_repo_declarations(root, "c1")
            self.assertEqual(len(decls), 1)
            self.assertEqual(decls[0].version_path, ("spec", "sources", 1, "targetRevision"))
            updated = worker.replace_yaml_scalar_on_line(
                worker._read_text_nofollow(root, "multi.yaml") or "", decls[0].line_index, "targetRevision", "0.61.0"
            )
            self.assertIn("targetRevision: 0.61.0  # pinned\r\n", updated)
            # Direct line replacement also preserves tab-separated inline comments with CRLF.
            self.assertEqual(
                worker.replace_yaml_scalar_on_line("targetRevision: 0.60.0\t# pinned\r\n", 0, "targetRevision", "0.61.0"),
                "targetRevision: 0.61.0\t# pinned\r\n",
            )

    def test_select_declaration_filters_other_cluster_and_repo_keys(self) -> None:
        other = worker.Declaration(
            rel_path="apps/staging.yaml", kind="Application", reconciler="argocd", doc_index=0,
            version_path=("spec", "source", "targetRevision"), current_version="0.60.0", line_index=5,
            repo_url="ghcr.io/gke-labs/kube-agents/charts", name="ka", namespace="argocd",
            destination_matches=False, is_official=True, destination_explicit=True,
        )
        self.assertIsNone(worker.select_declaration([other], "prod"))

        # canonical_repo_key matches bare GitHub slugs and URLs while preserving host and subgroups.
        self.assertEqual(report.canonical_repo_key("acme/infra"), "github.com/acme/infra")
        self.assertEqual(report.canonical_repo_key("https://github.com/acme/infra.git"), "github.com/acme/infra")
        self.assertEqual(report.canonical_repo_key("git@github.com:acme/infra.git"), "github.com/acme/infra")
        self.assertEqual(report.canonical_repo_key("my.org/infra"), "github.com/my.org/infra")
        self.assertEqual(report.canonical_repo_key("gitlab.example.com/grp/sub/infra.git"), "gitlab.example.com/grp/sub/infra")
        self.assertNotEqual(report.canonical_repo_key("gitlab.com/acme/infra"), report.canonical_repo_key("github.com/acme/infra"))
        self.assertEqual(report.canonical_repo_key("www.github.com/acme"), "")

    def test_orphan_branch_recovery_and_declined_pr_and_stalled_unblock(self) -> None:
        fake = FakeVcsAndForge({"argocd/apps/kube-agents.yaml": _argo_app_yaml("0.33.0")})
        self.addCleanup(fake.cleanup)
        kubectl = _fake_kubectl(version="0.33.0")
        br = worker.branch_name_for("kube-agents-host")

        # Simulate orphan branch left behind after failed proposal-create; branch-delete refused.
        fake.refuse_create_code = "TRANSIENT_502"
        with self.assertRaises(RuntimeError):
            worker.run_worker(
                mode=worker.MODE_ON,
                kubectl=kubectl,
                release_check=lambda _p: _fake_release_data("0.60.0", since="0.33.0"),
                managed_repos_fn=lambda: ["acme/infra"],
                forge_factory=lambda _r: fake.forge,
                vcs=fake,
            )
        self.assertIn(br, fake.branches)
        fake.refuse_create_code = ""
        fake.refuse_delete_branches.add(br)

        # Next tick recovers orphan branch and opens PR #1.
        r_rec = worker.run_worker(
            mode=worker.MODE_ON,
            kubectl=kubectl,
            release_check=lambda _p: _fake_release_data("0.60.0", since="0.33.0"),
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
        )
        self.assertEqual(r_rec["status"], worker.STATUS_PR_OPENED)
        self.assertTrue(all(s is False for s in fake.clone_symlinks))

        # Closing PR #1 declines 0.60.0 so a new ETag does not immediately reopen 0.60.0.
        fake.proposals[0]["state"] = "closed"
        fake.refuse_delete_branches.discard(br)
        tracked = {"number": 1, "version": "0.60.0", "repo": "acme/infra"}
        r_dec = worker.run_worker(
            mode=worker.MODE_ON,
            kubectl=kubectl,
            release_check=lambda _p: _fake_release_data("0.60.0", since="0.33.0", etag='"e60-edited"'),
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
            tracked_pr=tracked,
        )
        self.assertEqual(r_dec["status"], worker.STATUS_UP_TO_DATE)
        self.assertTrue(r_dec["tracked_pr_closed"])
        self.assertEqual(r_dec["declined_version"], "0.60.0")

        # Once 0.61.0 drops, declined 0.60.0 does not block opening PR #2 (and branch-delete passes 40-char revision).
        r_new = worker.run_worker(
            mode=worker.MODE_ON,
            kubectl=kubectl,
            release_check=lambda _p: _fake_release_data("0.61.0", since="0.33.0"),
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
            declined_version="0.60.0",
        )
        self.assertEqual(r_new["status"], worker.STATUS_PR_OPENED)
        self.assertIn(br, fake.deleted_branches)

        # Already-reported stalled PR for 0.61.0 does NOT block opening 0.62.0.
        fake.proposals[1]["state"] = "merged"
        fake.proposals[1]["mergeCommit"] = "cafe"
        fake.proposals[1]["closed"] = "2026-12-19T10:00:00Z"
        r_next = worker.run_worker(
            mode=worker.MODE_ON,
            kubectl=kubectl,
            release_check=lambda _p: _fake_release_data("0.62.0", since="0.33.0"),
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
            tracked_pr={"number": 2, "version": "0.61.0", "repo": "acme/infra"},
            last_post_merge_state="2:0.61.0:stalled",
            now=worker._parse_iso_epoch("2026-12-19T20:00:00Z"),
        )
        self.assertEqual(r_next["status"], worker.STATUS_PR_OPENED)

    def test_watch_sentinel_collision_whitespace_stderr_and_target_etag_isolation(self) -> None:
        # Sentinel string inside release notes JSON must not corrupt parsing.
        payload = {"status": "notify_only", "markdown": f"text {worker.RESULT_SENTINEL} text"}
        parsed = watch._parse_worker_stdout(f"noise\n{worker.RESULT_SENTINEL}\n{json.dumps(payload)}\n", "", 0)
        self.assertEqual(parsed["status"], "notify_only")
        # Whitespace-only stderr must not raise IndexError.
        parsed_ws = watch._parse_worker_stdout("", "   \n  ", 1)
        self.assertEqual(parsed_ws["status"], "error")
        # SandboxUnavailable returns structured error instead of raising.
        with (
            mock.patch.object(watch.sandbox_exec, "sandbox_enabled", return_value=True),
            mock.patch.object(watch.sandbox_exec, "run", side_effect=watch.sandbox_exec.SandboxUnavailable("down")),
        ):
            out = watch._run_worker_in_sandbox(["--mode=on"])
        self.assertEqual(out["status"], "error")
        # --target-version must not overwrite ledger etag or latest_version.
        with tempfile.TemporaryDirectory() as td:
            ldir = Path(td)
            watch.save_ledger(ldir / "ledger.json", {"etag": '"latest-etag"', "latest_version": "0.61.0"})
            watch.run_watch(
                ledger_dir=ldir,
                target_version="0.60.0",
                runner=lambda _a: {"status": "up_to_date", "target_version": "0.60.0", "etag": '"tag-etag"'},
            )
            saved = watch.load_ledger(ldir / "ledger.json")
            self.assertEqual(saved["etag"], '"latest-etag"')
            self.assertEqual(saved["latest_version"], "0.61.0")
        # Unknown mode fails closed to notify.
        self.assertEqual(worker.normalize_mode("disbled-typo"), worker.MODE_NOTIFY)
        # Body truncation preserves pre-merge and post-merge markers.
        snap = worker.ClusterSnapshot(cluster_name="prod")
        rel_data = _fake_release_data("0.61.0", since="0.60.0")
        rel_data["releases"][0]["features"] = ["x" * 200 for _ in range(40)]
        rel_data["releases"][0]["features_total"] = 40
        pre = [worker.TaskCheck("upgrade-guide-reviewed", False, False, "Review")]
        post = [worker.TaskCheck("post-version-live", False, False, "Live")]
        with mock.patch.object(worker._report, "PR_BODY_MAX_CHARS", 2500):
            body = worker.format_pr_body(
                snap=snap, current_version="0.60.0", target_version="0.61.0",
                rel_path="apps/ka.yaml", release_data=rel_data,
                pre_merge_tasks=pre, post_merge_tasks=post,
            )
        self.assertIn(worker.PRE_MERGE_START, body)
        self.assertIn(worker.PRE_MERGE_END, body)
        self.assertIn(worker.POST_MERGE_START, body)
        self.assertIn(worker.POST_MERGE_END, body)
        self.assertLess(body.index(worker.PRE_MERGE_END), body.index("## Breaking changes"))

    def test_default_release_check_uses_one_arg_open_broker_request_and_chat_ux(self) -> None:
        import io

        class _Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        with (
            mock.patch.dict(os.environ, {worker.BROKER_URL_ENV: "http://broker.local:8765"}, clear=False),
            mock.patch.object(worker.credential_proxy_client, "authorization_headers", return_value={"Authorization": "Bearer t"}),
            mock.patch.object(worker.credential_proxy_client, "task_credential_headers", return_value={}),
            mock.patch.object(
                worker.credential_proxy_client,
                "open_broker_request",
                autospec=True,
                return_value=_Resp(b'{"status":"ok","latest":{"tag":"0.61.0"}}'),
            ) as open_mock,
        ):
            out = worker._default_release_check({"etag": '"e1"'})
        self.assertEqual(out["status"], "ok")
        open_mock.assert_called_once()

        # Chat messages avoid internal plumbing and unconditional retry promises.
        err_msg = watch.format_chat_message(
            {"status": worker.STATUS_ERROR, "error": "CREDENTIAL_PROXY_URL is not set; JSON RuntimeError stderr"}
        )
        for forbidden in ("CREDENTIAL_PROXY_URL", "JSON", "RuntimeError", "stderr", "will try again"):
            self.assertNotIn(forbidden, err_msg)
        notify_msg = watch.format_chat_message(
            {
                "status": worker.STATUS_NOTIFY_ONLY,
                "current_version": "0.60.0",
                "target_version": "0.61.0",
                "cluster": "prod",
                "reason": "no declarative kube-agents chart manifest found in managed GitOps repository; notify only",
            }
        )
        self.assertIn("no declarative kube-agents manifest was found in Git", notify_msg)
        self.assertNotIn("managed GitOps repository", notify_msg)
        stalled_msg = watch.format_chat_message(
            {
                "status": worker.STATUS_POST_MERGE_STALLED,
                "target_version": "0.61.0",
                "pr_url": "https://github.com/acme/infra/pull/1",
                "tasks": [{"id": "post-unknown-internal-id", "checked": False}],
            }
        )
        self.assertNotIn("post-unknown-internal-id", stalled_msg)

    def test_select_declaration_ranking_and_non_semver_ranges_unsupported(self) -> None:
        def _decl(rel: str, *, is_official: bool, explicit: bool = False, name: str = "kube-agents") -> worker.Declaration:
            return worker.Declaration(
                rel_path=rel,
                kind="Application",
                reconciler="argocd",
                doc_index=0,
                version_path=("spec", "source", "targetRevision"),
                current_version="0.60.0",
                line_index=1,
                repo_url="ghcr.io/gke-labs/kube-agents/charts" if is_official else "mirror.local/charts",
                name=name,
                namespace="argocd",
                destination_matches=True,
                is_official=is_official,
                destination_explicit=explicit,
            )

        # Slug match beats is_official (mirror prod wins over official dev).
        mirror_prod = _decl("clusters/prod/ka.yaml", is_official=False)
        official_dev = _decl("clusters/dev/ka.yaml", is_official=True)
        self.assertEqual(worker.select_declaration([official_dev, mirror_prod], "prod"), mirror_prod)

        # Two generic in-cluster apps without matching slug return None.
        self.assertIsNone(worker.select_declaration([_decl("a/ka.yaml", is_official=True), _decl("b/ka.yaml", is_official=False)], "prod"))

        # Empty cluster_name does not match "default".
        self.assertIsNone(
            worker.select_declaration(
                [_decl("clusters/default/ka.yaml", is_official=True), _decl("clusters/other/ka.yaml", is_official=True)],
                "",
            )
        )

        # Explicit destination.name match wins over generic in-cluster app.
        explicit_prod = _decl("apps/one.yaml", is_official=False, explicit=True)
        generic = _decl("apps/prod-generic.yaml", is_official=True, explicit=False)
        self.assertEqual(worker.select_declaration([generic, explicit_prod], "prod"), explicit_prod)

        # Non-strict SemVer values route to unsupported across Argo CD, Flux, and Config Sync.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "argo.yaml").write_text(
                "apiVersion: argoproj.io/v1alpha1\nkind: Application\nmetadata:\n  name: a1\n"
                "spec:\n  destination:\n    server: https://kubernetes.default.svc\n"
                "  source:\n    repoURL: ghcr.io/gke-labs/kube-agents/charts\n    chart: kube-agents\n    targetRevision: 0.60.x\n",
                encoding="utf-8",
            )
            (root / "argo-multi.yaml").write_text(
                "apiVersion: argoproj.io/v1alpha1\nkind: Application\nmetadata:\n  name: a2\n"
                "spec:\n  destination:\n    server: https://kubernetes.default.svc\n"
                "  sources:\n    - repoURL: ghcr.io/gke-labs/kube-agents/charts\n      chart: kube-agents\n      targetRevision: HEAD\n",
                encoding="utf-8",
            )
            (root / "oci.yaml").write_text(
                "apiVersion: source.toolkit.fluxcd.io/v1\nkind: OCIRepository\nmetadata:\n  name: o1\n"
                "spec:\n  url: oci://ghcr.io/gke-labs/kube-agents/charts/kube-agents\n  ref:\n    tag: latest\n",
                encoding="utf-8",
            )
            (root / "hr.yaml").write_text(
                "apiVersion: helm.toolkit.fluxcd.io/v2\nkind: HelmRelease\nmetadata:\n  name: h1\n"
                "spec:\n  chart:\n    spec:\n      chart: kube-agents\n      version: '>=0.50.0 <1.0.0'\n",
                encoding="utf-8",
            )
            (root / "rs.yaml").write_text(
                "apiVersion: configsync.gke.io/v1beta1\nkind: RootSync\nmetadata:\n  name: r1\n"
                "spec:\n  sourceType: helm\n  helm:\n    repo: oci://ghcr.io/gke-labs/kube-agents/charts\n    chart: kube-agents\n    version: '*'\n",
                encoding="utf-8",
            )
            found, unsupported = worker._scan_repo(root, "prod")
            self.assertEqual(found, [])
            self.assertEqual(len(unsupported), 5)
            self.assertTrue(all("non-SemVer version" in item for item in unsupported))

    def test_fail_closed_identity_empty_source_repo_and_orphan_create_before_publish(self) -> None:
        # Empty/None sourceRepo fails closed.
        for bad_src in ("", "   ", None):
            with self.subTest(sourceRepo=bad_src):
                self.assertFalse(
                    worker._proposal_is_owned_same_repo(
                        {"author": "kube-agents-bot[bot]", "sourceRepo": bad_src},
                        "kube-agents-bot[bot]",
                        "github.com/acme/infra",
                    )
                )

        # _comment_has_marker and check_tracked_pr fail closed when viewer is empty.
        self.assertFalse(
            worker._comment_has_marker(
                {"comments": [{"body": "<!-- m -->", "author": "kube-agents-bot[bot]"}]},
                "<!-- m -->",
                "",
            )
        )
        fake = FakeVcsAndForge({"README.md": "# infra\n"})
        self.addCleanup(fake.cleanup)
        fake.proposals.append(
            {
                "number": 7,
                "url": "https://github.com/acme/infra/pull/7",
                "state": "open",
                "title": "bump",
                "body": worker._report.PR_MARKER_PREFIX + "x -->",
                "source": worker.branch_name_for("kube-agents-host"),
                "sourceRepo": "acme/infra",
                "target": "main",
                "author": "kube-agents-bot[bot]",
            }
        )
        res_no_viewer = worker.check_tracked_pr(
            snap=worker.ClusterSnapshot(cluster_name="kube-agents-host"),
            tracked={"number": 7, "version": "0.61.0"},
            repo="acme/infra",
            forge=fake.forge,
            viewer="",
            last_post_merge_state="",
        )
        self.assertEqual(res_no_viewer["state"], "none")

        # _viewer_for WorkerError propagates on tracked PR instead of failing open.
        def failing_forge(verb: str, payload: dict[str, Any]) -> dict[str, Any]:
            if verb == "identity":
                raise RuntimeError("boom")
            return fake.forge(verb, payload)

        with self.assertRaises(worker.WorkerError):
            worker.run_worker(
                kubectl=_fake_kubectl(version="0.60.0"),
                release_check=lambda _p: {"status": "not_modified"},
                managed_repos_fn=lambda: ["acme/infra"],
                forge_factory=lambda _r: failing_forge,
                vcs=fake,
                tracked_pr={"number": 7, "version": "0.61.0", "repo": "acme/infra"},
                verify_only=True,
            )

        # Orphan branch holding 0.60.0 recovered for 0.61.0 creates PR BEFORE publish(..., advance=True).
        fake2 = FakeVcsAndForge({"argocd/apps/kube-agents.yaml": _argo_app_yaml("0.33.0")})
        self.addCleanup(fake2.cleanup)
        br = worker.branch_name_for("kube-agents-host")
        fake2.refuse_create_code = "TRANSIENT_502"
        with self.assertRaises(RuntimeError):
            worker.run_worker(
                mode=worker.MODE_ON,
                kubectl=_fake_kubectl(version="0.33.0"),
                release_check=lambda _p: _fake_release_data("0.60.0", since="0.33.0"),
                managed_repos_fn=lambda: ["acme/infra"],
                forge_factory=lambda _r: fake2.forge,
                vcs=fake2,
            )
        fake2.refuse_create_code = ""
        fake2.refuse_delete_branches.add(br)
        fake2.event_log.clear()
        rec = worker.run_worker(
            mode=worker.MODE_ON,
            kubectl=_fake_kubectl(version="0.33.0"),
            release_check=lambda _p: _fake_release_data("0.61.0", since="0.33.0"),
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake2.forge,
            vcs=fake2,
        )
        self.assertEqual(rec["status"], worker.STATUS_PR_OPENED)
        self.assertLess(fake2.event_log.index("proposal-create:1"), fake2.event_log.index(f"publish:{br}:True"))

    def test_watch_sandbox_misconfigured_verified_retry_and_notify_reason_map(self) -> None:
        with mock.patch.object(
            watch.sandbox_exec, "sandbox_enabled", side_effect=watch.sandbox_exec.SandboxMisconfigured("bad")
        ):
            out = watch._run_worker_in_sandbox(["--mode=on"])
        self.assertEqual(out["status"], worker.STATUS_ERROR)

        # Failed post-merge verification comment keeps last_pr_verified unset and does not duplicate chat on retry.
        with tempfile.TemporaryDirectory() as td:
            ldir = Path(td)
            base_res = {
                "status": worker.STATUS_POST_MERGE_VERIFIED,
                "pr_number": 5,
                "pr_url": "https://github.com/acme/infra/pull/5",
                "target_version": "0.61.0",
                "post_merge_state": "5:0.61.0:verified",
                "comment_posted": False,
                "comment_present": False,
            }
            msg1, _ = watch.run_watch(ledger_dir=ldir, runner=lambda _a: dict(base_res))
            self.assertTrue(msg1)
            l1 = watch.load_ledger(ldir / "ledger.json")
            self.assertFalse(l1.get("last_pr_verified"))

            msg2, _ = watch.run_watch(ledger_dir=ldir, runner=lambda _a: dict(base_res))
            self.assertEqual(msg2, "")
            l2 = watch.load_ledger(ldir / "ledger.json")
            self.assertFalse(l2.get("last_pr_verified"))

            ok_res = dict(base_res, comment_posted=True, comment_present=True)
            msg3, _ = watch.run_watch(ledger_dir=ldir, runner=lambda _a: ok_res)
            self.assertEqual(msg3, "")
            l3 = watch.load_ledger(ldir / "ledger.json")
            self.assertTrue(l3.get("last_pr_verified"))
            self.assertEqual(l3.get("last_post_merge_state"), "5:0.61.0:verified")

        self.assertEqual(
            watch._human_notify_reason("multiple candidate kube-agents manifests in acme/infra"),
            "multiple matching manifests were found",
        )
        self.assertEqual(
            watch._human_notify_reason("unsupported pattern (cs.yaml (RootSync/root sourceType=oci))"),
            "the Config Sync layout is not a chart pin",
        )
        self.assertEqual(
            watch._human_notify_reason("broker refused pull request write (WRITE_MODE_NONE)"),
            "automated pull requests are disabled",
        )
        self.assertEqual(
            watch._human_notify_reason("unsupported pattern (hr.yaml (HelmRelease/h1 non-SemVer version '0.60.x'))"),
            "the manifest uses a version range or non-SemVer pin",
        )
        self.assertEqual(
            watch._human_notify_reason("unsupported pattern (hr.yaml (HelmRelease/h1 missing or non-scalar version))"),
            "the manifest does not pin a plain version",
        )

    def test_round2_flux_helmrelease_and_configsync_post_merge(self) -> None:
        # 1. inspect_cluster detects Flux HelmRelease CRD and lists HelmReleases with chunking.
        base_kubectl = _fake_kubectl(version="0.61.0", has_argocd=False, has_flux=False)
        hr_obj = {
            "metadata": {"name": "ka", "namespace": "kubeagents-system"},
            "spec": {"chart": {"spec": {"chart": "kube-agents", "version": "0.61.0"}}},
            "status": {
                "conditions": [{"type": "Ready", "status": "True"}],
                "history": [{"chartVersion": "0.61.0", "status": "deployed"}],
            },
        }
        seen_cmds: list[list[str]] = []

        def flux_kubectl(argv: list[str] | tuple[str, ...]) -> tuple[int, str, str]:
            args = list(argv)
            seen_cmds.append(args)
            if args == ["get", "crd", worker.CRD_FLUX_HELM, "-o", "name"]:
                return 0, f"crd/{worker.CRD_FLUX_HELM}\n", ""
            if args[:2] == ["get", worker.CRD_FLUX_HELM]:
                self.assertIn(worker.KUBECTL_CHUNK_SIZE_ARG, args)
                return 0, json.dumps({"items": [hr_obj]}), ""
            return base_kubectl(args)

        snap = worker.inspect_cluster(flux_kubectl, namespace="kubeagents-system")
        self.assertTrue(snap.has_flux)
        self.assertEqual(len(snap.flux_helm_releases), 1)
        tasks, unhealthy = report.evaluate_post_merge_tasks(
            snap=snap, target_version="0.61.0", reconciler="flux", merged=True
        )
        self.assertFalse(unhealthy)
        sync_task = next(t for t in tasks if t.task_id == "post-reconciler-synced")
        self.assertTrue(sync_task.checked)
        self.assertIn("HelmRelease/ka", sync_task.text)

        # Stalled HelmRelease sets unhealthy=True and leaves task unchecked.
        hr_stalled = {
            "metadata": {"name": "ka", "namespace": "kubeagents-system"},
            "spec": {"chart": {"spec": {"chart": "kube-agents"}}},
            "status": {"conditions": [{"type": "Ready", "status": "False"}, {"type": "Stalled", "status": "True"}]},
        }
        snap.flux_helm_releases = [hr_stalled]
        tasks_s, unhealthy_s = report.evaluate_post_merge_tasks(
            snap=snap, target_version="0.61.0", reconciler="flux", merged=True
        )
        self.assertTrue(unhealthy_s)
        self.assertFalse(next(t for t in tasks_s if t.task_id == "post-reconciler-synced").checked)

        # 2. Config Sync uses real Reconciling=False / Syncing=False / Stalled / errorSummary signals.
        cs_snap = worker.ClusterSnapshot(
            has_configsync=True,
            installed_version="0.61.0",
            configsync_rootsyncs=[
                {
                    "metadata": {"name": "ka-sync", "namespace": "config-management-system"},
                    "spec": {"sourceType": "helm", "helm": {"chart": "kube-agents"}},
                    "status": {
                        "conditions": [
                            {"type": "Reconciling", "status": "False"},
                            {"type": "Syncing", "status": "False", "errorSummary": {}, "message": "Sync Completed"},
                        ],
                        "lastSyncedCommit": "0.61.0",
                        "sync": {"commit": "0.61.0", "errorSummary": {}},
                    },
                }
            ],
        )
        cs_tasks, cs_unhealthy = report.evaluate_post_merge_tasks(
            snap=cs_snap, target_version="0.61.0", reconciler="configsync", merged=True
        )
        self.assertFalse(cs_unhealthy)
        self.assertTrue(next(t for t in cs_tasks if t.task_id == "post-reconciler-synced").checked)

        # Config Sync Stalled=True or non-empty errorSummary marks unhealthy and unchecked.
        cs_snap.configsync_rootsyncs[0]["status"]["conditions"] = [
            {"type": "Reconciling", "status": "True"},
            {"type": "Stalled", "status": "True", "errorSummary": {"totalCount": 1}},
        ]
        cs_tasks_bad, cs_unhealthy_bad = report.evaluate_post_merge_tasks(
            snap=cs_snap, target_version="0.61.0", reconciler="configsync", merged=True
        )
        self.assertTrue(cs_unhealthy_bad)
        self.assertFalse(next(t for t in cs_tasks_bad if t.task_id == "post-reconciler-synced").checked)

    def test_round2_scan_missing_flow_and_other_cluster_argocd(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Omitted, flow-style, and non-string versions in Flux/Config Sync go to unsupported (never dropped).
            (root / "oci-flow.yaml").write_text(
                "apiVersion: source.toolkit.fluxcd.io/v1\nkind: OCIRepository\nmetadata:\n  name: o1\n"
                "spec:\n  url: oci://ghcr.io/gke-labs/kube-agents/charts/kube-agents\n  ref: {tag: '0.60.0'}\n",
                encoding="utf-8",
            )
            (root / "hr-omit.yaml").write_text(
                "apiVersion: helm.toolkit.fluxcd.io/v2\nkind: HelmRelease\nmetadata:\n  name: h1\n"
                "spec:\n  chart:\n    spec:\n      chart: kube-agents\n",
                encoding="utf-8",
            )
            (root / "rs-float.yaml").write_text(
                "apiVersion: configsync.gke.io/v1beta1\nkind: RootSync\nmetadata:\n  name: r1\n"
                "spec:\n  sourceType: helm\n  helm:\n    chart: kube-agents\n    version: 0.60\n",
                encoding="utf-8",
            )
            # Another cluster's Argo CD Application with non-SemVer/non-scalar is ignored for the host cluster.
            (root / "other-staging.yaml").write_text(
                "apiVersion: argoproj.io/v1alpha1\nkind: Application\nmetadata:\n  name: ka-staging\n"
                "spec:\n  destination:\n    name: staging\n  source:\n    chart: kube-agents\n    targetRevision: 0.60.x\n"
                "  sources:\n    - chart: kube-agents\n      targetRevision: HEAD\n",
                encoding="utf-8",
            )
            found, unsupported = worker._scan_repo(root, "prod")
            self.assertEqual(found, [])
            self.assertEqual(len(unsupported), 3)
            self.assertTrue(all("other-staging.yaml" not in u for u in unsupported))
            self.assertTrue(all("missing or non-scalar version" in u for u in unsupported))

    def test_round2_write_mode_none_orphan_verify_only_error_and_sandbox_msg(self) -> None:
        # 1. WRITE_MODE_NONE on branch-delete during orphan check falls back to notify_only (not stale-branch error).
        fake = FakeVcsAndForge({"argocd/apps/kube-agents.yaml": _argo_app_yaml("0.33.0")})
        self.addCleanup(fake.cleanup)
        br = worker.branch_name_for("kube-agents-host")
        fake.branches[br] = {"README.md": "# infra\n", "argocd/apps/kube-agents.yaml": "old\n"}
        fake.branch_revs[br] = "b" * 40

        def refuse_delete_forge(verb: str, payload: dict[str, Any]) -> dict[str, Any]:
            if verb == "branch-delete":
                err = RuntimeError("refused")
                err.code = "WRITE_MODE_NONE"  # type: ignore[attr-defined]
                raise err
            return fake.forge(verb, payload)

        res = worker.run_worker(
            mode=worker.MODE_ON,
            kubectl=_fake_kubectl(version="0.33.0"),
            release_check=lambda _p: _fake_release_data("0.61.0", since="0.33.0"),
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: refuse_delete_forge,
            vcs=fake,
        )
        self.assertEqual(res["status"], worker.STATUS_NOTIFY_ONLY)
        self.assertIn("WRITE_MODE_NONE", res.get("reason", ""))

        # 2. WRITE_MODE_NONE on proposal-create inside orphan recovery also falls back to notify_only.
        fake.refuse_delete_branches.add(br)
        fake.refuse_create_code = "WRITE_MODE_NONE"
        res2 = worker.run_worker(
            mode=worker.MODE_ON,
            kubectl=_fake_kubectl(version="0.33.0"),
            release_check=lambda _p: _fake_release_data("0.61.0", since="0.33.0"),
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
        )
        self.assertEqual(res2["status"], worker.STATUS_NOTIFY_ONLY)
        self.assertIn("WRITE_MODE_NONE", res2.get("reason", ""))

        # 3. verify_only returns STATUS_ERROR when proposal-view raises.
        def fail_view_forge(verb: str, payload: dict[str, Any]) -> dict[str, Any]:
            if verb == "proposal-view":
                raise RuntimeError("forge down")
            return fake.forge(verb, payload)

        res_err = worker.run_worker(
            kubectl=_fake_kubectl(version="0.61.0"),
            release_check=lambda _p: {"status": "not_modified"},
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fail_view_forge,
            vcs=fake,
            tracked_pr={"number": 99, "version": "0.61.0", "repo": "acme/infra"},
            verify_only=True,
        )
        self.assertEqual(res_err["status"], worker.STATUS_ERROR)
        self.assertIn("forge down", res_err.get("error", ""))

        # 4. SandboxUnavailable and TimeoutExpired map to sandbox message, not release-check message.
        for err_text in (
            "sandbox configuration check failed (SandboxUnavailable)",
            "sandbox execution failed (TimeoutExpired)",
        ):
            msg = watch._human_error_message({"status": worker.STATUS_ERROR, "error": err_text})
            self.assertIn("shell sandbox was unavailable", msg)
            self.assertNotIn("release check service", msg)

    def test_disabled_dry_run_verify_pr_and_stale_branch_wording(self) -> None:
        def boom(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("must not be called")

        # 1. MODE_OFF returns STATUS_DISABLED without touching cluster, releases, runner, or ledger.
        rw_off = worker.run_worker(mode=worker.MODE_OFF, kubectl=boom, release_check=boom, managed_repos_fn=boom)
        self.assertEqual(rw_off, {"status": worker.STATUS_DISABLED})
        with tempfile.TemporaryDirectory() as td:
            ldir = Path(td)
            msg_off, res_off = watch.run_watch(mode=worker.MODE_OFF, ledger_dir=ldir, runner=boom)
            self.assertEqual(msg_off, "")
            self.assertEqual(res_off, {"status": worker.STATUS_DISABLED})
            self.assertFalse((ldir / watch.LEDGER_FILENAME).exists())

            # 2. dry_run returns STATUS_DRY_RUN with a diff and zero publish/PR or ledger writes.
            fake = FakeVcsAndForge({"argocd/apps/kube-agents.yaml": _argo_app_yaml("0.60.0")})
            self.addCleanup(fake.cleanup)
            rw_dry = worker.run_worker(
                mode=worker.MODE_ON,
                dry_run=True,
                kubectl=_fake_kubectl(version="0.60.0"),
                release_check=lambda _p: _fake_release_data("0.61.0", since="0.60.0", etag='"e61"'),
                managed_repos_fn=lambda: ["acme/infra"],
                forge_factory=lambda _r: fake.forge,
                vcs=fake,
            )
            self.assertEqual(rw_dry["status"], worker.STATUS_DRY_RUN)
            self.assertIn("0.60.0", rw_dry["diff"])
            self.assertIn("0.61.0", rw_dry["diff"])
            self.assertEqual(len(fake.proposals), 0)
            self.assertEqual(len(fake.publish_calls), 0)

            dry_args: list[str] = []

            def dry_runner(args: list[str]) -> dict[str, Any]:
                dry_args.extend(args)
                return {"status": worker.STATUS_DRY_RUN, "target_version": "0.61.0", "markdown": "# notes\n"}

            msg_dry, res_dry = watch.run_watch(mode=worker.MODE_ON, dry_run=True, ledger_dir=ldir, runner=dry_runner)
            self.assertIn("--dry-run", dry_args)
            self.assertFalse(any(a.startswith("--tracked-pr-json=") for a in dry_args))
            self.assertEqual(json.loads(msg_dry), res_dry)
            self.assertFalse((ldir / watch.LEDGER_FILENAME).exists())
            self.assertFalse((ldir / watch.NOTES_FILENAME).exists())

            # 3. --verify-pr implies verify_only under both mode=off and mode=on (and during backoff), omitting --etag,
            # and an ad-hoc verify_pr leaves shared ledger metadata untouched.
            initial_ledger = {"etag": '"e60"', "retry_after_until": 9999, "last_status": "up_to_date", "last_error_key": "prev"}
            watch.save_ledger(ldir / watch.LEDGER_FILENAME, dict(initial_ledger))
            for mode_val in (worker.MODE_OFF, worker.MODE_ON):
                seen: list[str] = []

                def rec_verify(args: list[str]) -> dict[str, Any]:
                    seen.extend(args)
                    return {"status": worker.STATUS_POST_MERGE_PENDING, "pr_number": 42}

                _, rv = watch.run_watch(mode=mode_val, verify_pr=42, ledger_dir=ldir, runner=rec_verify, clock=lambda: 100.0)
                self.assertEqual(rv["status"], worker.STATUS_POST_MERGE_PENDING)
                self.assertIn("--verify-only", seen)
                self.assertFalse(any(a.startswith("--etag=") for a in seen))
                tracked_arg = next(a for a in seen if a.startswith("--tracked-pr-json="))
                self.assertEqual(json.loads(tracked_arg.split("=", 1)[1])["number"], 42)
                self.assertEqual(watch.load_ledger(ldir / watch.LEDGER_FILENAME), initial_ledger)

            # Ad-hoc --verify-pr still surfaces STATUS_ERROR without mutating the shared ledger.
            msg_adhoc_err, res_adhoc_err = watch.run_watch(
                mode=worker.MODE_OFF,
                verify_pr=42,
                ledger_dir=ldir,
                runner=lambda _a: {"status": worker.STATUS_ERROR, "error": "sandbox execution failed"},
                clock=lambda: 100.0,
            )
            self.assertEqual(res_adhoc_err["status"], worker.STATUS_ERROR)
            self.assertIn("shell sandbox was unavailable", msg_adhoc_err)
            self.assertEqual(watch.load_ledger(ldir / watch.LEDGER_FILENAME), initial_ledger)

            # 3b. --verify-pr with --dry-run still forwards --tracked-pr-json, and check_tracked_pr performs no writes.
            seen_dry_verify: list[str] = []

            def rec_dry_verify(args: list[str]) -> dict[str, Any]:
                seen_dry_verify.extend(args)
                return {"status": worker.STATUS_POST_MERGE_VERIFIED, "pr_number": 42}

            watch.run_watch(mode=worker.MODE_OFF, verify_pr=42, dry_run=True, ledger_dir=ldir, runner=rec_dry_verify)
            self.assertIn("--dry-run", seen_dry_verify)
            self.assertIn("--verify-only", seen_dry_verify)
            self.assertTrue(any(a.startswith("--tracked-pr-json=") for a in seen_dry_verify))

            merged_fake = FakeVcsAndForge({"argocd/apps/kube-agents.yaml": _argo_app_yaml("0.61.0")})
            self.addCleanup(merged_fake.cleanup)
            merged_fake.proposals.append(
                {
                    "number": 42,
                    "title": "Bump",
                    "body": "<!-- kube-agents:self-update:kube-agents-host -->\n",
                    "state": "merged",
                    "head": worker.branch_name_for("kube-agents-host"),
                    "base": "main",
                    "url": "https://github.com/acme/infra/pull/42",
                    "author": "kube-agents-bot[bot]",
                    "mergedAt": "2026-12-20T00:00:00Z",
                }
            )
            synced_app = {
                "metadata": {"name": "kube-agents", "namespace": "argocd"},
                "spec": {
                    "source": {"repoURL": "ghcr.io/gke-labs/kube-agents/charts", "chart": "kube-agents", "targetRevision": "0.61.0"},
                    "destination": {"server": "https://kubernetes.default.svc", "namespace": "kubeagents-system"},
                },
                "status": {"sync": {"status": "Synced", "revision": "0.61.0"}, "health": {"status": "Healthy"}},
            }
            dry_pm = worker.run_worker(
                mode=worker.MODE_OFF,
                verify_only=True,
                dry_run=True,
                tracked_pr={"number": 42, "version": "0.61.0", "repo": "acme/infra", "reconciler": worker.RECONCILER_ARGOCD},
                kubectl=_fake_kubectl(version="0.61.0", dev_tag="", extra_apps=[synced_app]),
                release_check=boom,
                managed_repos_fn=lambda: ["acme/infra"],
                forge_factory=lambda _r: merged_fake.forge,
                vcs=merged_fake,
            )
            self.assertEqual(dry_pm["status"], worker.STATUS_POST_MERGE_VERIFIED)
            self.assertFalse(any(ev.startswith(("proposal-update:", "proposal-comment:")) for ev in merged_fake.event_log))
            self.assertEqual(merged_fake.comments, [])

            # 3c. run_watch does not forward unpinned PLATFORM_AGENT_NAMESPACE / PLATFORM_AGENT_NAME from os.environ.
            env_seen: list[str] = []
            with mock.patch.dict(os.environ, {worker.NAMESPACE_ENV: "evil-ns", worker.AGENT_NAME_ENV: "evil-agent"}):
                watch.run_watch(
                    ledger_dir=ldir,
                    force=True,
                    runner=lambda args: (env_seen.extend(args) or {"status": worker.STATUS_UP_TO_DATE}),
                )
            self.assertFalse(any(a.startswith(("--namespace=", "--agent-name=")) for a in env_seen))

        # 4. _human_error_message distinguishes manual-commit stale branches from other stale-branch failures.
        manual_msg = watch._human_error_message(
            {"status": worker.STATUS_ERROR, "error": "stale branch platform-agent/kube-agents-update-host contains non-bot commits"}
        )
        self.assertIn("manual commits", manual_msg)
        orphan_msg = watch._human_error_message(
            {"status": worker.STATUS_ERROR, "error": "stale branch platform-agent/kube-agents-update-host could not be deleted or reused (403)"}
        )
        self.assertNotIn("manual commits", orphan_msg)
        self.assertIn("could not be removed or reused", orphan_msg)

    def test_valid_flux_and_configsync_bumps(self) -> None:
        cases = [
            (
                "flux-oci",
                "flux/oci.yaml",
                (
                    "apiVersion: source.toolkit.fluxcd.io/v1\n"
                    "kind: OCIRepository\n"
                    "metadata:\n"
                    "  name: kube-agents\n"
                    "  namespace: flux-system\n"
                    "spec:\n"
                    "  url: oci://ghcr.io/gke-labs/kube-agents/charts/kube-agents\n"
                    "  ref:\n"
                    '    tag: "0.60.0" # keep\n'
                ),
                worker.RECONCILER_FLUX,
                ("spec", "ref", "tag"),
                {"has_argocd": False, "has_flux": True},
            ),
            (
                "flux-helmrelease",
                "flux/hr.yaml",
                (
                    "apiVersion: helm.toolkit.fluxcd.io/v2\n"
                    "kind: HelmRelease\n"
                    "metadata:\n"
                    "  name: kube-agents\n"
                    "  namespace: kubeagents-system\n"
                    "spec:\n"
                    "  chart:\n"
                    "    spec:\n"
                    "      chart: kube-agents\n"
                    "      version: '0.60.0'\n"
                ),
                worker.RECONCILER_FLUX,
                ("spec", "chart", "spec", "version"),
                {"has_argocd": False, "has_flux": True},
            ),
            (
                "configsync-rootsync",
                "configsync/root.yaml",
                (
                    "apiVersion: configsync.gke.io/v1beta1\n"
                    "kind: RootSync\n"
                    "metadata:\n"
                    "  name: kube-agents\n"
                    "  namespace: config-management-system\n"
                    "spec:\n"
                    "  sourceType: helm\n"
                    "  helm:\n"
                    "    repo: oci://ghcr.io/gke-labs/kube-agents/charts\n"
                    "    chart: kube-agents\n"
                    '    version: "0.60.0"\n'
                ),
                worker.RECONCILER_CONFIGSYNC,
                ("spec", "helm", "version"),
                {"has_argocd": False, "has_configsync": True},
            ),
            (
                "configsync-reposync",
                "configsync/repo.yaml",
                (
                    "apiVersion: configsync.gke.io/v1beta1\n"
                    "kind: RepoSync\n"
                    "metadata:\n"
                    "  name: kube-agents\n"
                    "  namespace: kubeagents-system\n"
                    "spec:\n"
                    "  sourceType: helm\n"
                    "  helm:\n"
                    "    repo: oci://us-docker.pkg.dev/kube-agents-release/kube-agents/charts\n"
                    "    chart: kube-agents\n"
                    '    version: "0.60.0"\n'
                ),
                worker.RECONCILER_CONFIGSYNC,
                ("spec", "helm", "version"),
                {"has_argocd": False, "has_configsync": True},
            ),
        ]
        for label, rel_path, manifest, expected_reconciler, key_path, kflags in cases:
            with self.subTest(label=label):
                fake = FakeVcsAndForge({rel_path: manifest})
                self.addCleanup(fake.cleanup)
                res = worker.run_worker(
                    mode=worker.MODE_ON,
                    kubectl=_fake_kubectl(version="0.60.0", **kflags),
                    release_check=lambda _p: _fake_release_data("0.61.0", since="0.60.0", etag='"e61"'),
                    managed_repos_fn=lambda: ["acme/infra"],
                    forge_factory=lambda _r: fake.forge,
                    vcs=fake,
                )
                self.assertEqual(res["status"], worker.STATUS_PR_OPENED)
                self.assertEqual(res["reconciler"], expected_reconciler)
                self.assertEqual(res["rel_path"], rel_path)
                updated_text = fake.branches[res["branch"]][rel_path]
                self.assertEqual(updated_text.replace("0.61.0", "0.60.0"), manifest)
                cur: Any = yaml.safe_load(updated_text)
                for part in key_path:
                    cur = cur[part]
                self.assertEqual(cur, "0.61.0")

    def test_a2a_bus_server_version_condition_reasons(self) -> None:
        base_app = {
            "metadata": {"name": "kube-agents", "namespace": "argocd"},
            "spec": {
                "source": {"repoURL": "ghcr.io/gke-labs/kube-agents/charts", "chart": "kube-agents", "targetRevision": "0.61.0"},
                "destination": {"server": "https://kubernetes.default.svc", "namespace": "kubeagents-system"},
            },
            "status": {"sync": {"status": "Synced", "revision": "0.61.0"}, "health": {"status": "Healthy"}},
        }
        cases = [
            ("True", "Current", True, False, "Ready=True"),
            ("True", "Pinned", True, False, "Ready=True"),
            ("False", "Stepping", False, False, "A2ABusServerVersion=Stepping"),
            ("False", "RollPaused", False, True, "A2ABusServerVersion=RollPaused"),
            ("False", "BelowSupportedFloor", False, True, "A2ABusServerVersion=BelowSupportedFloor"),
            ("False", "HopStuck", False, True, "A2ABusServerVersion=HopStuck"),
            ("False", "", False, True, "A2ABusServerVersion=False"),
            ("Unknown", "HopStuck", False, True, "A2ABusServerVersion=HopStuck"),
        ]
        for cstatus, creason, want_checked, want_unhealthy, want_evidence in cases:
            with self.subTest(status=cstatus, reason=creason):
                snap = worker.inspect_cluster(
                    _fake_kubectl(
                        version="0.61.0",
                        dev_tag="",
                        extra_apps=[base_app],
                        pa_conditions=[
                            {"type": "Ready", "status": "True", "reason": "Reconciled"},
                            {"type": "A2ABusServerVersion", "status": cstatus, "reason": creason},
                        ],
                    ),
                    namespace="kubeagents-system",
                )
                tasks, unhealthy = report.evaluate_post_merge_tasks(
                    snap=snap, target_version="0.61.0", reconciler=worker.RECONCILER_ARGOCD, merged=True
                )
                cond_task = next(t for t in tasks if t.task_id == "post-conditions-healthy")
                self.assertEqual(cond_task.checked, want_checked)
                self.assertEqual(unhealthy, want_unhealthy)
                self.assertIn(want_evidence, cond_task.evidence)

    def test_non_editable_yaml_version_spellings_degrade_to_notify_only(self) -> None:
        header = (
            "apiVersion: argoproj.io/v1alpha1\n"
            "kind: Application\n"
            "metadata:\n"
            "  name: kube-agents\n"
            "  namespace: argocd\n"
            "spec:\n"
            "  destination:\n"
            "    server: https://kubernetes.default.svc\n"
            "    namespace: kubeagents-system\n"
            "  source:\n"
            "    repoURL: ghcr.io/gke-labs/kube-agents/charts\n"
            "    chart: kube-agents\n"
        )
        non_editable = {
            "next-line": header + '    targetRevision:\n      "0.60.0"\n',
            "double-quoted-key": header + '    "targetRevision": "0.60.0"\n',
            "single-quoted-key": header + "    'targetRevision': '0.60.0'\n",
            "space-before-colon": header + '    targetRevision : "0.60.0"\n',
            "templated-comment": header + '    targetRevision: "0.60.0" # {{keep}}\n',
            "explicit-key": header + '    ? targetRevision\n    : "0.60.0"\n',
        }
        for label, manifest in non_editable.items():
            with self.subTest(label=label):
                fake = FakeVcsAndForge({"argocd/apps/kube-agents.yaml": manifest})
                self.addCleanup(fake.cleanup)
                res = worker.run_worker(
                    mode=worker.MODE_ON,
                    kubectl=_fake_kubectl(version="0.60.0"),
                    release_check=lambda _p: _fake_release_data("0.61.0", since="0.60.0", etag='"e61"'),
                    managed_repos_fn=lambda: ["acme/infra"],
                    forge_factory=lambda _r: fake.forge,
                    vcs=fake,
                )
                self.assertEqual(res["status"], worker.STATUS_NOTIFY_ONLY)
                self.assertEqual(len(fake.proposals), 0)
                self.assertIn("argocd/apps/kube-agents.yaml", res.get("reason", ""))

        # Another cluster's quoted key is ignored, while a plain sequence-item key still bumps cleanly.
        other_cluster = (
            "apiVersion: argoproj.io/v1alpha1\nkind: Application\nmetadata:\n  name: ka-staging\n"
            "spec:\n  destination:\n    name: staging\n  source:\n"
            '    repoURL: ghcr.io/gke-labs/kube-agents/charts\n    chart: kube-agents\n    "targetRevision": "0.60.0"\n'
        )
        multi_source = (
            "apiVersion: argoproj.io/v1alpha1\nkind: Application\nmetadata:\n  name: kube-agents\n  namespace: argocd\n"
            "spec:\n  destination:\n    server: https://kubernetes.default.svc\n    namespace: kubeagents-system\n"
            "  sources:\n"
            '    - targetRevision: "0.60.0"\n'
            "      repoURL: ghcr.io/gke-labs/kube-agents/charts\n"
            "      chart: kube-agents\n"
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "other.yaml").write_text(other_cluster, encoding="utf-8")
            (root / "host.yaml").write_text(multi_source, encoding="utf-8")
            found, unsupported = worker._scan_repo(root, "kube-agents-host")
            self.assertEqual(unsupported, [])
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0].rel_path, "host.yaml")
            updated = worker.replace_yaml_scalar_on_line(multi_source, found[0].line_index, "targetRevision", "0.61.0")
            self.assertIn('    - targetRevision: "0.61.0"\n', updated)



if __name__ == "__main__":
    unittest.main()
