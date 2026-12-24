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
REPO_ROOT = SCRIPTS_DIR.parents[2]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import release_broker as rb  # noqa: E402
import self_update_bootstrap as bootstrap  # noqa: E402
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
        assert paths, "commit must pass explicit paths so new bootstrap files are staged"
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
    with_chart_apps: bool = True,
    has_flux: bool = False,
    has_configsync: bool = False,
    dev_tag: str = "dev-test-123",
    extra_env: list[dict[str, str]] | None = None,
    shell_runtime_class: str = "",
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
                "env": extra_env
                if extra_env is not None
                else [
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
    litellm_dep = {
        "spec": {
            "template": {
                "spec": {
                    "serviceAccountName": "kubeagents-litellm",
                    "containers": [
                        {
                            "name": "litellm",
                            "env": [
                                {"name": "VERTEXAI_PROJECT", "value": "vertex-proj"},
                                {"name": "VERTEXAI_LOCATION", "value": "global"},
                                {"name": "LITELLM_OTEL_V2", "value": "true"},
                            ],
                        }
                    ],
                }
            }
        }
    }
    minter_dep = {
        "spec": {
            "template": {
                "spec": {
                    "serviceAccountName": "kubeagents-github-minter",
                    "containers": [
                        {
                            "name": "token-minter",
                            "env": [
                                {
                                    "name": "KMS_KEY_NAME",
                                    "value": "projects/demo-proj/locations/us-east4/keyRings/kr/cryptoKeys/k/cryptoKeyVersions/2",
                                }
                            ],
                        }
                    ],
                }
            }
        }
    }
    crds = {"podmonitorings.monitoring.googleapis.com", "certificates.cert-manager.io"}
    if has_argocd:
        crds.add("applications.argoproj.io")
    if has_flux:
        crds.add("ocirepositories.source.toolkit.fluxcd.io")
        crds.add("kustomizations.kustomize.toolkit.fluxcd.io")
    if has_configsync:
        crds.add("rootsyncs.configsync.gke.io")

    apps = (
        [
            {
                "metadata": {"name": "chart-apps", "namespace": "argocd"},
                "spec": {
                    "source": {"repoURL": "https://github.com/acme/infra.git", "path": "argocd/apps"},
                    "destination": {"server": "https://kubernetes.default.svc", "namespace": "argocd"},
                },
            }
        ]
        if with_chart_apps
        else []
    )

    if extra_apps:
        apps.extend(extra_apps)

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
        if args == ["-n", "kubeagents-system", "get", "deployment", "litellm", "-o", "json"]:
            return 0, json.dumps(litellm_dep), ""
        if args == ["-n", "kubeagents-system", "get", "configmap", "litellm-config", "-o", "json"]:
            return 0, json.dumps({"data": {"config.yaml": "model_list:\n  - model_name: model-default\n    litellm_params:\n      model: vertex_ai/claude-sonnet-5\n"}}), ""
        if args == ["-n", "kubeagents-system", "get", "serviceaccount", "kubeagents-litellm", "-o", "json"]:
            return 0, json.dumps({"metadata": {"annotations": {"iam.gke.io/gcp-service-account": "kubeagents-litellm-gsa@demo-proj.iam.gserviceaccount.com"}}}), ""
        if args == ["-n", "kubeagents-system", "get", "deployment", "github-token-minter", "-o", "json"]:
            return 0, json.dumps(minter_dep), ""
        if args == ["-n", "kubeagents-system", "get", "serviceaccount", "kubeagents-github-minter", "-o", "json"]:
            return 0, json.dumps({"metadata": {"annotations": {"iam.gke.io/gcp-service-account": "kubeagents-github-minter-gsa@demo-proj.iam.gserviceaccount.com"}}}), ""
        if len(args) >= 3 and args[0] == "get" and args[1] == "crd":
            return (0, f"crd/{args[2]}\n", "") if args[2] in crds else (1, "", "not found")
        if args[:3] == ["get", "applications.argoproj.io", "-A"]:
            return 0, json.dumps({"items": apps}), ""
        if args[:2] == ["get", "kustomizations.kustomize.toolkit.fluxcd.io"]:
            return 0, json.dumps({"items": []}), ""
        if args[:2] == ["get", "gitrepositories.source.toolkit.fluxcd.io"]:
            return 0, json.dumps({"items": []}), ""
        if args == ["-n", "kubeagents-system", "get", "statefulset", "platform-agent-shell", "-o", "json"]:
            spec_body: dict[str, Any] = {}
            if shell_runtime_class:
                spec_body["runtimeClassName"] = shell_runtime_class
            return 0, json.dumps({"spec": {"template": {"spec": spec_body}}}), ""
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

    def test_bootstrap_then_update_single_pr_then_bump_lifecycle(self) -> None:
        fake = FakeVcsAndForge({"README.md": "# infra\n"})
        self.addCleanup(fake.cleanup)
        kubectl = _fake_kubectl(version="0.33.0")

        # 1. Imperative install -> opens bootstrap PR #1 at 0.60.0.
        r1 = worker.run_worker(
            mode=worker.MODE_ON,
            kubectl=kubectl,
            release_check=lambda p: _fake_release_data("0.60.0", since="0.33.0", etag='"e60"'),
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
        )
        self.assertEqual(r1["status"], worker.STATUS_PR_OPENED)
        self.assertEqual(r1["action"], worker.ACTION_BOOTSTRAP)
        self.assertEqual(r1["rel_path"], "argocd/apps/kube-agents.yaml")
        self.assertEqual(len(fake.proposals), 1)
        body1 = fake.proposals[0]["body"]
        self.assertNotIn("\u2014", body1)
        self.assertIn("https://github.com/gke-labs/kube-agents/compare/0.33.0...0.60.0", body1)
        self.assertIn("## Pre-merge tasks", body1)
        self.assertIn("## Post-merge verification", body1)
        self.assertIn("<!-- task:credentials-present -->", body1)
        self.assertIn("- [x] Confirm required Kubernetes credentials exist", body1)
        self.assertIn("- [x] Keep `syncPolicy.automated.prune: false`", body1)
        self.assertIn("<!-- task:nats-bus-hop -->", body1)
        branch = r1["branch"]
        self.assertFalse(branch.startswith("platform-agent/schedule"))
        manifest_text = fake.branches[branch]["argocd/apps/kube-agents.yaml"]
        self.assertNotIn("should-be-filtered", manifest_text)
        self.assertNotIn("dev-123", manifest_text)
        parsed = yaml.safe_load(manifest_text)
        self.assertFalse(parsed["spec"]["source"]["helm"]["valuesObject"]["platformAgent"]["credentials"]["create"])
        self.assertFalse(parsed["spec"]["source"]["helm"]["valuesObject"]["litellm"]["masterKey"]["generate"])
        self.assertEqual(parsed["spec"]["source"]["targetRevision"], "0.60.0")
        self.assertFalse(parsed["spec"]["syncPolicy"]["automated"]["prune"])
        self.assertEqual(
            parsed["metadata"]["annotations"]["argocd.argoproj.io/compare-options"],
            "ServerSideDiff=true",
        )
        self.assertEqual(
            parsed["spec"]["source"]["helm"]["valuesObject"]["platformAgent"]["harness"]["experimental"]["shellSandbox"]["runtimeClassName"],
            "",
        )

        # Validate the bootstrapped valuesObject against the real Helm chart if helm is installed.
        if shutil.which("helm"):
            with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as vf:
                yaml.safe_dump(parsed["spec"]["source"]["helm"]["valuesObject"], vf)
                vf_path = vf.name
            try:
                proc = subprocess.run(
                    [
                        "helm",
                        "template",
                        "kube-agents",
                        str(REPO_ROOT / "charts" / "kube-agents"),
                        "-n",
                        "kubeagents-system",
                        "--api-versions",
                        "kubeagents.x-k8s.io/v1alpha1/Tier",
                        "-f",
                        vf_path,
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, f"helm template failed:\n{proc.stderr}")
            finally:
                Path(vf_path).unlink(missing_ok=True)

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

        # 3. Newer release 0.61.0 while PR #1 is still open -> updates PR #1 in place!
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

    def test_no_repo_returns_notify_only_and_placeholder_skips(self) -> None:
        r = worker.run_worker(
            mode=worker.MODE_ON,
            kubectl=_fake_kubectl(version="0.23.0", has_argocd=False),
            release_check=lambda p: _fake_release_data("0.61.0", since="0.23.0"),
            managed_repos_fn=lambda: [],
        )
        self.assertEqual(r["status"], worker.STATUS_NOTIFY_ONLY)
        self.assertEqual(r["current_version"], "0.23.0")
        self.assertEqual(r["target_version"], "0.61.0")

        r_dev = worker.run_worker(
            mode=worker.MODE_ON,
            kubectl=_fake_kubectl(version="0.1.0"),
            release_check=lambda p: (_ for _ in ()).throw(AssertionError("should not fetch")),
        )
        self.assertEqual(r_dev["status"], worker.STATUS_SKIPPED_DEV)

    def test_bootstrap_rejects_credential_shape(self) -> None:
        # safe_deployment_env strips both sensitive names and credential-shaped values directly.
        filtered = bootstrap.safe_deployment_env(
            [
                {"name": "BENIGN_NAME", "value": "ghp_" + "a" * 36},
                {"name": "MY_WEBHOOK_URL", "value": "https://example.com"},
                {"name": "SAFE_FLAG", "value": "true"},
            ]
        )
        self.assertEqual(filtered, [{"name": "SAFE_FLAG", "value": "true"}])

        # Even if safe_deployment_env were bypassed, render_bootstrap_manifest refuses the manifest.
        fake = FakeVcsAndForge({})
        self.addCleanup(fake.cleanup)
        kubectl = _fake_kubectl(version="0.33.0")
        with mock.patch.object(bootstrap, "safe_deployment_env", return_value=[{"name": "X", "value": "ghp_" + "a" * 36}]):
            with self.assertRaises(worker.WorkerError):
                worker.run_worker(
                    mode=worker.MODE_ON,
                    kubectl=kubectl,
                    release_check=lambda p: _fake_release_data("0.61.0", since="0.33.0"),
                    managed_repos_fn=lambda: ["acme/infra"],
                    forge_factory=lambda _r: fake.forge,
                    vcs=fake,
                    dry_run=True,
                )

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

    def test_pre_merge_preserves_reviewer_checks_and_reopens_on_new_breaking(self) -> None:
        fake = FakeVcsAndForge({"README.md": "# infra\n"})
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

        r1 = worker.run_worker(
            mode=worker.MODE_ON,
            kubectl=kubectl,
            release_check=lambda _p: rel_with_breaking("0.60.0", ["0.57.0"]),
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
        )
        self.assertEqual(r1["status"], worker.STATUS_PR_OPENED)
        # Simulate reviewer checking terraform-ownership, nats-bus-hop, and upgrade-guide-reviewed (0.57.0).
        body = fake.proposals[0]["body"]
        for needle in (
            "verify-uninspectable-values",
            "terraform-ownership",
            "nats-bus-hop",
            "upgrade-guide-reviewed:0.33.0..0.60.0:0.57.0",
        ):
            body = "\n".join(
                line.replace("- [ ] ", "- [x] ", 1) if f"<!-- task:{needle} -->" in line else line
                for line in body.splitlines()
            ) + "\n"
        fake.proposals[0]["body"] = body
        self.assertEqual(worker.count_unchecked_pre_merge_tasks(body), 0)

        # Re-running the same 0.60.0 target preserves all reviewer checkmarks.
        worker.run_worker(
            mode=worker.MODE_ON,
            kubectl=kubectl,
            release_check=lambda _p: rel_with_breaking("0.60.0", ["0.57.0"]),
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
            force=True,
        )
        body2 = fake.proposals[0]["body"]
        self.assertEqual(worker.count_unchecked_pre_merge_tasks(body2), 0)
        self.assertIn("- [x] Hand off Terraform Helm ownership safely", body2)
        self.assertIn("- [x] Acknowledge the A2A NATS", body2)
        self.assertIn("- [x] Review the pinned upgrade guide", body2)

        # New breaking release 0.62.0 re-opens upgrade-guide-reviewed only and updates body before publish.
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
        self.assertLess(fake.event_log.index("proposal-update:1"), fake.event_log.index("publish:platform-agent/kube-agents-update-kube-agents-host:True"))
        self.assertIn("- [x] Hand off Terraform Helm ownership safely", body3)
        self.assertIn("- [x] Acknowledge the A2A NATS", body3)

    def test_post_merge_verification_pending_verified_stalled_and_closed(self) -> None:
        fake = FakeVcsAndForge({"README.md": "# infra\n"})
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
            mode=worker.MODE_ON,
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
            mode=worker.MODE_ON,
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
            mode=worker.MODE_ON,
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
            mode=worker.MODE_ON,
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
            mode=worker.MODE_ON,
            kubectl=_fake_kubectl(version="0.33.0"),
            release_check=lambda _p: {"status": "not_modified"},
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
            tracked_pr=tracked,
            verify_only=True,
        )
        self.assertEqual(r_closed["status"], worker.STATUS_PR_CLOSED)

    def test_scan_repo_terraform_helm_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "active.tf").write_text('resource "helm_release" "kube_agents" {}\n', encoding="utf-8")
            (root / "disabled.tf").write_text(
                'module "ka" {\n  source = "git::https://github.com/gke-labs/kube-agents.git//terraform"\n  install_helm_releases = false\n}\n',
                encoding="utf-8",
            )
            active, disabled = worker._scan_repo_terraform_helm(root)
            self.assertEqual(active, ["active.tf"])
            self.assertEqual(disabled, ["disabled.tf"])

            # Default install_helm_releases is true; commented-out false does not disable it.
            (root / "default_true.tf").write_text(
                'module "ka" {\n  source = "git::https://github.com/gke-labs/kube-agents.git//terraform"\n  # install_helm_releases = false\n}\n',
                encoding="utf-8",
            )
            active2, _ = worker._scan_repo_terraform_helm(root)
            self.assertIn("default_true.tf", active2)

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

            # Argo CD spec.path traversal is ignored by choose_bootstrap_target.
            snap = worker.ClusterSnapshot(
                cluster_name="prod",
                has_argocd=True,
                argocd_apps=[
                    {
                        "spec": {
                            "source": {"repoURL": "https://github.com/acme/infra.git", "path": "../../../.ssh"},
                            "destination": {"namespace": "argocd", "server": "https://kubernetes.default.svc"},
                        }
                    }
                ],
            )
            _, rel, synced, _ = worker.choose_bootstrap_target(snap, root, "acme/infra")
            self.assertFalse(synced)
            self.assertNotIn("..", rel)
            self.assertEqual(rel, "argocd/apps/kube-agents.yaml")

            # Dangling symlink at argocd/apps/kube-agents.yaml is disambiguated via lexists.
            (root / "argocd" / "apps").mkdir(parents=True)
            os.symlink(Path(td) / "dangling", root / "argocd" / "apps" / "kube-agents.yaml")
            _, rel2, _, res_name = worker.choose_bootstrap_target(snap, root, "acme/infra")
            self.assertEqual(rel2, "argocd/apps/kube-agents-prod.yaml")
            self.assertEqual(res_name, "kube-agents-prod")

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

    def test_select_declaration_filters_other_cluster_and_bootstrap_fidelity(self) -> None:
        other = worker.Declaration(
            rel_path="apps/staging.yaml", kind="Application", reconciler="argocd", doc_index=0,
            version_path=("spec", "source", "targetRevision"), current_version="0.60.0", line_index=5,
            repo_url="ghcr.io/gke-labs/kube-agents/charts", name="ka", namespace="argocd",
            destination_matches=False, is_official=True, destination_explicit=True,
        )
        self.assertIsNone(worker.select_declaration([other], "prod"))

        # Disabled LiteLLM emits explicit enabled: false; webhooks not OR'd with has_cert_manager; mcpServer False kept.
        snap = worker.ClusterSnapshot(
            cluster_name="prod",
            project_id="p1",
            location="us-east4-a",
            litellm_present=False,
            has_cert_manager=True,
            operator_webhooks=False,
            operator_mcp_server=False,
            platform_agent_spec={
                "harness": {
                    "hermes": {"apiServerSecretRef": {"name": "custom-creds"}},
                    "memory": {"memoryEnabled": True, "provider": "multiuser_memory"},
                    "tuning": {"busReplicas": 1},
                }
            },
            minter_present=True,
            minter_kms_location="global",
            minter_kms_keyring="kr",
            minter_kms_key="k",
            minter_kms_version="2",
            minter_gsa_email="minter@other-proj.iam.gserviceaccount.com",
        )
        vals = worker.build_bootstrap_values(snap)
        self.assertEqual(vals["litellm"], {"enabled": False, "masterKey": {"generate": False}})
        self.assertFalse(vals["operator"]["webhooks"]["enabled"])
        self.assertEqual(vals["operator"]["mcpServer"], {"enabled": False})
        self.assertEqual(vals["platformAgent"]["credentials"]["secretName"], "custom-creds")
        self.assertTrue(vals["platformAgent"]["harness"]["memory"]["enabled"])
        self.assertEqual(vals["platformAgent"]["harness"]["tuning"], {"busReplicas": 1})
        self.assertEqual(vals["githubMinter"]["kms"]["location"], "global")
        self.assertNotIn("gsaName", vals["githubMinter"])
        self.assertTrue(bootstrap.minter_gsa_is_cross_project(snap))

        # HCL escaping neutralizes quotes and interpolations; newlines sanitized in comments.
        snap_tf = worker.ClusterSnapshot(
            cluster_name='c1"\n${file("/etc/passwd")}',
            project_id='p1"',
            location="us-east4-a",
            litellm_provider="vertex_ai",
            litellm_model="gemini-4-neon",
        )
        tf = worker.render_bootstrap_manifest("terraform", snap_tf, "0.61.0", synced_automatically=False)
        self.assertIn("$${file(", tf)
        self.assertIn('cluster_mode          = "standard"', tf)
        self.assertIn("helm_upgrade_install  = true", tf)
        self.assertTrue(tf.splitlines()[0].startswith("# "))
        self.assertTrue(tf.splitlines()[1].startswith("# "))
        module_body = tf.split('module "kube_agents" {', 1)[1]
        self.assertNotIn("${file", module_body.replace("$${file", ""))

        # valueFrom secretKeyRef preserves `key` while literal sensitive env vars are dropped.
        cleaned_env = bootstrap.safe_deployment_env(
            [
                {"name": "API_TOKEN", "value": "inline-nope"},
                {"name": "API_TOKEN", "valueFrom": {"secretKeyRef": {"name": "pa-secrets", "key": "api-token"}}},
            ]
        )
        self.assertEqual(
            cleaned_env,
            [{"name": "API_TOKEN", "valueFrom": {"secretKeyRef": {"name": "pa-secrets", "key": "api-token"}}}],
        )

        # canonical_repo_key matches bare GitHub slugs and URLs while preserving host and subgroups.
        self.assertEqual(report.canonical_repo_key("acme/infra"), "github.com/acme/infra")
        self.assertEqual(report.canonical_repo_key("https://github.com/acme/infra.git"), "github.com/acme/infra")
        self.assertEqual(report.canonical_repo_key("git@github.com:acme/infra.git"), "github.com/acme/infra")
        self.assertEqual(report.canonical_repo_key("my.org/infra"), "github.com/my.org/infra")
        self.assertEqual(report.canonical_repo_key("gitlab.example.com/grp/sub/infra.git"), "gitlab.example.com/grp/sub/infra")
        self.assertNotEqual(report.canonical_repo_key("gitlab.com/acme/infra"), report.canonical_repo_key("github.com/acme/infra"))
        self.assertEqual(report.canonical_repo_key("www.github.com/acme"), "")

    def test_orphan_branch_recovery_and_declined_pr_and_stalled_unblock(self) -> None:
        fake = FakeVcsAndForge({"README.md": "# infra\n"})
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
                action=worker.ACTION_BUMP, snap=snap, current_version="0.60.0", target_version="0.61.0",
                rel_path="apps/ka.yaml", reconciler="argocd", release_data=rel_data,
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
                "reason": "Terraform managed (acme/infra:infra/main.tf); bump image_tag/ref there",
            }
        )
        self.assertIn("Terraform", notify_msg)
        self.assertNotIn("infra/main.tf", notify_msg)
        self.assertNotIn("image_tag/ref", notify_msg)
        stalled_msg = watch.format_chat_message(
            {
                "status": worker.STATUS_POST_MERGE_STALLED,
                "target_version": "0.61.0",
                "pr_url": "https://github.com/acme/infra/pull/1",
                "tasks": [{"id": "post-unknown-internal-id", "checked": False}],
            }
        )
        self.assertNotIn("post-unknown-internal-id", stalled_msg)

    def test_bootstrap_mcp_servers_availability_ca_bundle_terraform_and_minter_forges(self) -> None:
        # 1. mcpServers kept as list; availability key/topologyKey kept; credential-shaped values dropped.
        snap = worker.ClusterSnapshot(
            agent_name="custom-agent",
            cluster_name="prod",
            project_id="p1",
            location="us-east4",
            litellm_present=True,
            litellm_provider="hosted_vllm",
            litellm_model="qwen-coder",
            litellm_api_base="https://llm.internal/v1",
            litellm_ca_bundle_name="corp-ca",
            litellm_ca_bundle_key="ca.crt",
            has_cert_manager=False,
            operator_webhooks=False,
            minter_present=True,
            minter_kms_location="us-east4",
            minter_kms_keyring="kr",
            minter_kms_key="k",
            minter_kms_version="1",
            platform_agent_spec={
                "deployment": {
                    "availability": {
                        "tolerations": [
                            {"key": "dedicated", "operator": "Equal", "value": "agents", "effect": "NoSchedule"},
                            {"key": "ghp_" + "a" * 36, "operator": "Exists", "effect": "NoSchedule"},
                        ],
                        "affinity": {
                            "nodeAffinity": {
                                "requiredDuringSchedulingIgnoredDuringExecution": {
                                    "nodeSelectorTerms": [
                                        {
                                            "matchExpressions": [{"key": "pool", "operator": "In", "values": ["gpu"]}],
                                            "matchFields": [{"key": "metadata.name", "operator": "In", "values": ["n1"]}],
                                        }
                                    ]
                                }
                            },
                            "podAntiAffinity": {
                                "preferredDuringSchedulingIgnoredDuringExecution": [
                                    {
                                        "weight": 100,
                                        "podAffinityTerm": {"topologyKey": "topology.kubernetes.io/zone"},
                                    }
                                ]
                            },
                        },
                        "apiKey": "must-be-dropped",
                    }
                },
                "integration": {
                    "forges": [
                        {"name": "gl", "provider": "gitlab", "host": "gitlab.example.com"},
                        {"name": "ghes", "provider": "github", "host": "ghe.corp.com", "namespace": "platform"},
                    ],
                    "repositories": [
                        {"forge": "gl", "repository": "grp/infra", "role": "gitops"},
                        {"forge": "ghes", "repository": "ctx/docs", "role": "context"},
                        {"forge": "ghes", "repository": "fleet", "role": "gitops"},
                    ],
                    "mcpServers": [
                        {"name": "docs", "site": "docs.internal", "credentialsRef": {"name": "mcp-sec", "key": "token"}}
                    ],
                },
            },
        )
        vals = worker.build_bootstrap_values(snap)
        self.assertEqual(
            vals["platformAgent"]["integration"]["mcpServers"],
            [{"name": "docs", "site": "docs.internal", "credentialsRef": {"name": "mcp-sec", "key": "token"}}],
        )
        avail = vals["platformAgent"]["deployment"]["availability"]
        self.assertNotIn("apiKey", avail)
        self.assertEqual(avail["tolerations"][0]["key"], "dedicated")
        self.assertNotIn("key", avail["tolerations"][1])
        term = avail["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"][0]
        self.assertEqual(term["matchExpressions"][0]["key"], "pool")
        self.assertEqual(term["matchFields"][0]["key"], "metadata.name")
        self.assertEqual(
            avail["affinity"]["podAntiAffinity"]["preferredDuringSchedulingIgnoredDuringExecution"][0][
                "podAffinityTerm"
            ]["topologyKey"],
            "topology.kubernetes.io/zone",
        )

        compat = vals["litellm"]["openaiCompatible"]
        self.assertEqual(compat, {"apiBase": "https://llm.internal/v1", "caBundleSecretRef": {"name": "corp-ca", "key": "ca.crt"}})
        self.assertNotIn("sslVerify", compat)
        self.assertEqual(vals["githubMinter"]["org"], "platform")
        self.assertEqual(vals["githubMinter"]["repo"], "fleet")

        # Unknown host without a GitHub forge entry is ignored; bare GitHub and GHES URLs work.
        self.assertEqual(
            bootstrap._infer_minter_org_repo(
                {"repositories": [{"repository": "gitlab.example.com/grp/infra", "role": "gitops"}]}
            ),
            ("", ""),
        )
        self.assertEqual(
            bootstrap._infer_minter_org_repo(
                {
                    "forges": [{"name": "gh", "provider": "github"}],
                    "repositories": [{"forge": "gh", "repository": "https://ghe.corp.com/org/repo", "role": "managed"}],
                }
            ),
            ("org", "repo"),
        )
        self.assertEqual(
            bootstrap._infer_minter_org_repo(
                {
                    "forges": [{"name": "github"}],
                    "repositories": [{"forge": "github", "repository": "acme/infra", "role": "gitops"}],
                }
            ),
            ("acme", "infra"),
        )

        # Terraform enable_cert_manager / enable_webhooks matrix + openai_compatible vars.
        tf_no_cm_no_wh = worker.render_bootstrap_manifest("terraform", snap, "0.61.0", synced_automatically=False)
        self.assertIn("enable_cert_manager   = false", tf_no_cm_no_wh)
        self.assertIn("enable_webhooks       = false", tf_no_cm_no_wh)
        self.assertIn('openai_compatible_api_base = "https://llm.internal/v1"', tf_no_cm_no_wh)
        self.assertIn('openai_compatible_ca_secret_name = "corp-ca"', tf_no_cm_no_wh)
        argo_manifest = worker.render_bootstrap_manifest("argocd", snap, "0.61.0", synced_automatically=True)
        self.assertIn("custom-agent-shell-authorized-keys", argo_manifest)

        snap.has_cert_manager = False
        snap.operator_webhooks = True
        snap.litellm_ca_bundle_key = "custom.pem"
        tf_need_cm = worker.render_bootstrap_manifest("terraform", snap, "0.61.0", synced_automatically=False)
        self.assertIn("enable_cert_manager   = true", tf_need_cm)
        self.assertIn("enable_webhooks       = true", tf_need_cm)
        self.assertNotIn("openai_compatible_ca_secret_name", tf_need_cm)

        snap.has_cert_manager = True
        snap.operator_webhooks = True
        tf_has_cm = worker.render_bootstrap_manifest("terraform", snap, "0.61.0", synced_automatically=False)
        self.assertIn("enable_cert_manager   = false", tf_has_cm)
        self.assertIn("enable_webhooks       = true", tf_has_cm)

        # Pre-merge credential check uses custom <agent>-shell-authorized-keys Secret name.
        tasks = report.evaluate_pre_merge_tasks(
            action=worker.ACTION_BOOTSTRAP,
            snap=snap,
            current_version="0.60.0",
            target_version="0.61.0",
            reconciler="argocd",
            rel_path="argocd/apps/kube-agents.yaml",
            repo_name="acme/infra",
            repo_root=None,
            desired_text=argo_manifest,
            release_data=_fake_release_data("0.61.0"),
            synced_automatically=True,
        )
        cred_task = next(t for t in tasks if t.task_id == "credentials-present")
        self.assertIn("custom-agent-shell-authorized-keys", cred_task.evidence)
        self.assertNotIn("platform-agent-shell-authorized-keys", cred_task.evidence)

        # inspect_cluster reads openai-compatible-ca volume Secret name and key without reading Secrets.
        base_kubectl = _fake_kubectl(version="0.61.0")

        def kubectl_with_ca(argv: list[str] | tuple[str, ...]) -> tuple[int, str, str]:
            args = list(argv)
            if args == ["-n", "kubeagents-system", "get", "deployment", "litellm", "-o", "json"]:
                dep = {
                    "spec": {
                        "template": {
                            "spec": {
                                "volumes": [
                                    {
                                        "name": "openai-compatible-ca",
                                        "secret": {"secretName": "corp-ca", "items": [{"key": "root.crt", "path": "root.crt"}]},
                                    }
                                ],
                                "containers": [{"name": "litellm", "env": []}],
                            }
                        }
                    }
                }
                return 0, json.dumps(dep), ""
            return base_kubectl(args)

        inspected = worker.inspect_cluster(kubectl_with_ca, namespace="kubeagents-system")
        self.assertEqual(inspected.litellm_ca_bundle_name, "corp-ca")
        self.assertEqual(inspected.litellm_ca_bundle_key, "root.crt")

        # Validate rendered valuesObject against the real chart schema when jsonschema is installed.
        schema_path = REPO_ROOT / "charts" / "kube-agents" / "values.schema.json"
        if schema_path.is_file():
            try:
                import jsonschema
            except ImportError:
                jsonschema = None
            if jsonschema is not None:
                schema = json.loads(schema_path.read_text(encoding="utf-8"))
                jsonschema.validate(instance=vals, schema=schema)

    def test_scan_repo_terraform_helm_per_directory_vars(self) -> None:
        mod = 'module "ka" {\n  source = "git::https://github.com/gke-labs/kube-agents.git//terraform"\n}\n'
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for sub, extra in (
                ("tfvars_false", {"terraform.tfvars": "install_helm_releases = false\n"}),
                ("tfvars_json_false", {"auto.tfvars.json": '{"install_helm_releases": false}\n'}),
                ("var_default_false", {"variables.tf": 'variable "install_helm_releases" {\n  default = false\n}\n'}),
                (
                    "tfvars_true_override",
                    {
                        "variables.tf": 'variable "install_helm_releases" {\n  default = false\n}\n',
                        "terraform.tfvars": "install_helm_releases = true\n",
                    },
                ),
            ):
                d = root / sub
                d.mkdir()
                (d / "main.tf").write_text(mod, encoding="utf-8")
                for fname, text in extra.items():
                    (d / fname).write_text(text, encoding="utf-8")
            active, disabled = report.scan_repo_terraform_helm(root)
            self.assertEqual(active, ["tfvars_true_override/main.tf"])
            self.assertEqual(
                disabled,
                ["tfvars_false/main.tf", "tfvars_json_false/main.tf", "var_default_false/main.tf"],
            )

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
                mode=worker.MODE_ON,
                kubectl=_fake_kubectl(version="0.60.0"),
                release_check=lambda _p: {"status": "not_modified"},
                managed_repos_fn=lambda: ["acme/infra"],
                forge_factory=lambda _r: failing_forge,
                vcs=fake,
                tracked_pr={"number": 7, "version": "0.61.0", "repo": "acme/infra"},
                verify_only=True,
            )

        # Orphan branch holding 0.60.0 recovered for 0.61.0 creates PR BEFORE publish(..., advance=True).
        fake2 = FakeVcsAndForge({"README.md": "# infra\n"})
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
            # Another cluster's Argo CD Application with non-SemVer/non-scalar must NOT block host bootstrap.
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

    def test_round2_openai_egress_minter_org_scheduling_keys_and_tf_mixed(self) -> None:
        # 1. inspect_cluster reads kubeagents.x-k8s.io/litellm-upstream-egress (namespace+port vs cidrs+port).
        for ann_val, exp_port, exp_cidrs in (
            ('{"namespace":"ml","port":8000}', 8000, []),
            ('{"cidrs":["10.1.0.0/16"],"port":8443}', 0, ["10.1.0.0/16"]),
        ):
            base_k = _fake_kubectl(version="0.61.0")

            def _k(argv: list[str] | tuple[str, ...], av: str = ann_val) -> tuple[int, str, str]:
                args = list(argv)
                if args == ["-n", "kubeagents-system", "get", "platformagent", "platform-agent", "-o", "json"]:
                    rc, out, err = base_k(args)
                    obj = json.loads(out)
                    obj["metadata"]["annotations"][worker.LITELLM_EGRESS_ANNOTATION_KEY] = av
                    return rc, json.dumps(obj), err
                return base_k(args)

            insp = worker.inspect_cluster(_k, namespace="kubeagents-system")
            self.assertEqual(insp.litellm_target_port, exp_port)
            self.assertEqual(insp.litellm_egress_cidrs, exp_cidrs)

        # Emit targetPort (without egressCIDRs) for in-cluster Service, egressCIDRs (without targetPort) for CIDR.
        snap_svc = worker.ClusterSnapshot(
            cluster_name="prod",
            project_id="p1",
            location="us-east4",
            litellm_present=True,
            litellm_provider="openai_compatible",
            litellm_api_base="http://vllm.ml.svc:8000/v1",
            litellm_target_port=8000,
        )
        vals_svc = worker.build_bootstrap_values(snap_svc)
        self.assertEqual(vals_svc["litellm"]["openaiCompatible"], {"apiBase": "http://vllm.ml.svc:8000/v1", "targetPort": 8000})
        tf_svc = worker.render_bootstrap_manifest("terraform", snap_svc, "0.61.0", synced_automatically=False)
        self.assertIn("openai_compatible_target_port = 8000", tf_svc)
        self.assertNotIn("openai_compatible_egress_cidrs", tf_svc)

        snap_cidr = worker.ClusterSnapshot(
            cluster_name="prod",
            project_id="p1",
            location="us-east4",
            litellm_present=True,
            litellm_provider="openai_compatible",
            litellm_api_base="https://10.1.0.5:8443/v1",
            litellm_egress_cidrs=["10.1.0.0/16"],
        )
        vals_cidr = worker.build_bootstrap_values(snap_cidr)
        self.assertEqual(
            vals_cidr["litellm"]["openaiCompatible"],
            {"apiBase": "https://10.1.0.5:8443/v1", "egressCIDRs": ["10.1.0.0/16"]},
        )
        tf_cidr = worker.render_bootstrap_manifest("terraform", snap_cidr, "0.61.0", synced_automatically=False)
        self.assertIn('openai_compatible_egress_cidrs = ["10.1.0.0/16"]', tf_cidr)
        self.assertNotIn("openai_compatible_target_port", tf_cidr)

        # 2. Legacy integration.github with omitted org and/or full URL.
        self.assertEqual(bootstrap._infer_minter_org_repo({"github": {"gitRepo": "acme/infra"}}), ("acme", "infra"))
        self.assertEqual(bootstrap._infer_minter_org_repo({"github": {"org": "acme", "gitRepo": "infra"}}), ("acme", "infra"))
        self.assertEqual(
            bootstrap._infer_minter_org_repo({"github": {"gitRepo": "https://github.com/acme/infra.git"}}),
            ("acme", "infra"),
        )
        self.assertEqual(
            bootstrap._infer_minter_org_repo({"github": {"org": "myorg", "gitRepo": "https://github.com/acme/infra.git"}}),
            ("myorg", "infra"),
        )
        self.assertEqual(
            bootstrap._infer_minter_org_repo({"github": {"gitRepo": "ghe.corp.com/acme/infra"}}),
            ("acme", "infra"),
        )

        # 3. matchLabelKeys and mismatchLabelKeys preserved inside affinity while credential-shaped strings are dropped.
        cleaned_avail = bootstrap.sanitize_non_credential_tree(
            {
                "apiKey": "drop-me",
                "affinity": {
                    "podAntiAffinity": {
                        "requiredDuringSchedulingIgnoredDuringExecution": [
                            {
                                "topologyKey": "kubernetes.io/hostname",
                                "matchLabelKeys": ["pod-template-hash", "ghp_" + "a" * 36],
                                "mismatchLabelKeys": ["canary"],
                            }
                        ]
                    }
                },
            }
        )
        self.assertNotIn("apiKey", cleaned_avail)
        term = cleaned_avail["affinity"]["podAntiAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"][0]
        self.assertEqual(term["matchLabelKeys"], ["pod-template-hash"])
        self.assertEqual(term["mismatchLabelKeys"], ["canary"])

        # Validate both openaiCompatible shapes and scheduling keys against values.schema.json.
        schema_path = REPO_ROOT / "charts" / "kube-agents" / "values.schema.json"
        if schema_path.is_file():
            try:
                import jsonschema
            except ImportError:
                jsonschema = None
            if jsonschema is not None:
                schema = json.loads(schema_path.read_text(encoding="utf-8"))
                vals_svc["platformAgent"]["deployment"] = {"availability": {"affinity": cleaned_avail["affinity"]}}
                jsonschema.validate(instance=vals_svc, schema=schema)
                jsonschema.validate(instance=vals_cidr, schema=schema)

        # 4. Terraform mixed false/true or two-block file with one omitted fails closed to active.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "mixed.tf").write_text(
                'module "a" {\n  source = "git::https://github.com/gke-labs/kube-agents.git//terraform"\n  install_helm_releases = false\n}\n'
                'module "b" {\n  source = "git::https://github.com/gke-labs/kube-agents.git//terraform"\n  install_helm_releases = true\n}\n',
                encoding="utf-8",
            )
            (root / "two_one_default.tf").write_text(
                'module "a" {\n  source = "git::https://github.com/gke-labs/kube-agents.git//terraform"\n  install_helm_releases = false\n}\n'
                'module "b" {\n  source = "git::https://github.com/gke-labs/kube-agents.git//terraform"\n}\n',
                encoding="utf-8",
            )
            active, disabled = report.scan_repo_terraform_helm(root)
            self.assertEqual(sorted(active), ["mixed.tf", "two_one_default.tf"])
            self.assertEqual(disabled, [])

    def test_round2_write_mode_none_orphan_verify_only_error_and_sandbox_msg(self) -> None:
        # 1. WRITE_MODE_NONE on branch-delete during orphan check falls back to notify_only (not stale-branch error).
        fake = FakeVcsAndForge({"README.md": "# infra\n"})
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
            mode=worker.MODE_ON,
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


    def test_round3_tf_litellm_parity_parent_reconciler_and_hcl_blocks(self) -> None:
        import re

        # 1. Terraform bootstrap emits litellm_env_secret_name and model_max_tokens,
        # and every mapped variable exists in terraform/examples/full-install/variables.tf.
        vars_tf = (REPO_ROOT / "terraform" / "examples" / "full-install" / "variables.tf").read_text(encoding="utf-8")
        declared_vars = set(re.findall(r'^variable\s+"([^"]+)"', vars_tf, re.MULTILINE))
        for _path, var_name in bootstrap.TF_LITELLM_VALUE_MAPPINGS:
            self.assertIn(var_name, declared_vars)

        snap = worker.ClusterSnapshot(
            cluster_name="prod",
            project_id="p1",
            location="us-east4",
            litellm_present=True,
            litellm_provider="sap",
            litellm_model="gpt-5",
            litellm_max_tokens=8192,
            litellm_env_from_ref="sap-ai-creds",
            litellm_reasoning_effort="high",
            litellm_drop_params=True,
            litellm_otel=True,
            litellm_replicas=2,
            litellm_fallback_effort="low",
        )
        vals = worker.build_bootstrap_values(snap)
        mapped_top = {p[1] for p, _ in bootstrap.TF_LITELLM_VALUE_MAPPINGS}
        self.assertEqual(set(vals["litellm"].keys()) - mapped_top - bootstrap.TF_UNMAPPED_LITELLM_KEYS, set())
        tf = worker.render_bootstrap_manifest("terraform", snap, "0.61.0", synced_automatically=False)
        self.assertIn('litellm_env_secret_name = "sap-ai-creds"', tf)
        self.assertIn("model_max_tokens = 8192", tf)

        # 2. matching_parent_reconciler skips non-argocd destination namespaces and `clusters` basename.
        snap_argo = worker.ClusterSnapshot(
            cluster_name="prod",
            has_argocd=True,
            argocd_apps=[
                {
                    "metadata": {"name": "workload-root"},
                    "spec": {
                        "source": {"repoURL": "https://github.com/acme/infra.git", "path": "."},
                        "destination": {"server": "https://kubernetes.default.svc", "namespace": "default"},
                    },
                },
                {
                    "metadata": {"name": "clusters-app"},
                    "spec": {
                        "source": {"repoURL": "https://github.com/acme/infra.git", "path": "clusters"},
                        "destination": {"server": "https://kubernetes.default.svc", "namespace": "argocd"},
                    },
                },
                {
                    "metadata": {"name": "chart-apps"},
                    "spec": {
                        "source": {"repoURL": "https://github.com/acme/infra.git", "path": "argocd/apps"},
                        "destination": {"server": "https://kubernetes.default.svc", "namespace": "argocd"},
                    },
                },
            ],
        )
        self.assertEqual(
            report.matching_parent_reconciler(snap_argo, "acme/infra", "argocd/apps/kube-agents.yaml"),
            "argocd/chart-apps",
        )
        self.assertEqual(
            report.matching_parent_reconciler(snap_argo, "acme/infra", "clusters/kube-agents.yaml"),
            "",
        )

        # 3. scan_repo_terraform_helm ignores terraform/modules/* and string literals, and honors gated helm_release.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "submod_only.tf").write_text(
                'module "cluster" {\n  source = "github.com/gke-labs/kube-agents//terraform/modules/gke-cluster?ref=0.61.0"\n}\n'
                'output "doc" {\n  value = "https://github.com/gke-labs/kube-agents"\n}\n',
                encoding="utf-8",
            )
            (root / "paired_disabled.tf").write_text(
                'module "cluster" {\n  source = "github.com/gke-labs/kube-agents//terraform/modules/gke-cluster"\n}\n'
                'module "ka" {\n  source = "git::https://github.com/gke-labs/kube-agents.git//terraform/examples/full-install?ref=0.61.0"\n  install_helm_releases = false\n}\n',
                encoding="utf-8",
            )
            vendored_off = root / "vendored_off"
            vendored_off.mkdir()
            (vendored_off / "main.tf").write_text(
                'resource "helm_release" "kube_agents" {\n  count = var.install_helm_releases ? 1 : 0\n  name = "kube-agents"\n}\n',
                encoding="utf-8",
            )
            (vendored_off / "terraform.tfvars").write_text("install_helm_releases = false\n", encoding="utf-8")
            vendored_on = root / "vendored_on"
            vendored_on.mkdir()
            (vendored_on / "main.tf").write_text(
                'resource "helm_release" "kube_agents" {\n  count = var.install_helm_releases ? 1 : 0\n  name = "kube-agents"\n}\n',
                encoding="utf-8",
            )
            active, disabled = report.scan_repo_terraform_helm(root)
            self.assertEqual(active, ["vendored_on/main.tf"])
            self.assertEqual(sorted(disabled), ["paired_disabled.tf", "vendored_off/main.tf"])


    def test_default_notify_mode_and_unchecked_clean_upgrade_guide_preserved(self) -> None:
        self.assertEqual(worker.DEFAULT_MODE, worker.MODE_NOTIFY)
        for raw in (None, "", "   ", "notify", "disbled-typo"):
            self.assertEqual(worker.normalize_mode(raw), worker.MODE_NOTIFY)
        fake = FakeVcsAndForge({"README.md": "# infra\n"})
        self.addCleanup(fake.cleanup)
        r0 = worker.run_worker(
            kubectl=_fake_kubectl(version="0.60.0"),
            release_check=lambda _p: _fake_release_data("0.61.0", since="0.60.0"),
            managed_repos_fn=lambda: ["acme/infra"],
            forge_factory=lambda _r: fake.forge,
            vcs=fake,
        )
        self.assertEqual(r0["status"], worker.STATUS_NOTIFY_ONLY)
        self.assertEqual(len(fake.proposals), 0)
        self.assertEqual(len(fake.clone_symlinks), 0)
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(worker.MODE_ENV, None)
            seen: list[str] = []
            watch.run_watch(ledger_dir=Path(td), runner=lambda a: (seen.extend(a), {"status": worker.STATUS_UP_TO_DATE})[1])
            self.assertIn("--mode=notify", seen)
        clean_tasks = report.evaluate_pre_merge_tasks(
            action=worker.ACTION_BUMP,
            snap=worker.ClusterSnapshot(cluster_name="prod"),
            current_version="0.60.0",
            target_version="0.61.0",
            rel_path="argocd/apps/kube-agents.yaml",
            reconciler="argocd",
            repo_name="acme/infra",
            repo_root=None,
            desired_text="",
            release_data=_fake_release_data("0.61.0", since="0.60.0"),
            synced_automatically=True,
        )
        ug = next(t for t in clean_tasks if t.task_id == "upgrade-guide-reviewed")
        self.assertFalse(ug.checked)
        self.assertFalse(ug.auto_verified)
        self.assertEqual(ug.scope, "range:0.60.0..0.61.0")


if __name__ == "__main__":
    unittest.main()
