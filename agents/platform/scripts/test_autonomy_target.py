"""Unit tests for shared target resolution and pre-merge reconciler safety guard."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import automation_rules
import autonomy_target as at
import scope_exclude

REPO_URL = "https://github.com/acme/infra"


def _cluster_item(project: str, location: str, name: str, env: str | None) -> dict:
    labels = {"environment": env} if env is not None else {}
    return {
        "name": name,
        "location": location,
        "selfLink": f"https://container.googleapis.com/v1/projects/{project}/locations/{location}/clusters/{name}",
        "resourceLabels": labels,
    }


def _rootsync(repo: str, directory: str, *, branch: str = "main", source_type: str = "git") -> dict:
    return {
        "kind": "RootSync",
        "metadata": {"name": "root-sync", "namespace": "config-management-system"},
        "spec": {
            "sourceType": source_type,
            "git": {"repo": repo, "branch": branch, "dir": directory},
        },
    }


def _argo_app(
    repo: str,
    path: str,
    *,
    target_revision: str = "HEAD",
    server: str = "https://kubernetes.default.svc",
    dest_name: str = "",
    sources: list[dict] | None = None,
) -> dict:
    spec: dict = {"destination": {"server": server, "name": dest_name, "namespace": "default"}}
    if sources is not None:
        spec["sources"] = sources
    else:
        spec["source"] = {"repoURL": repo, "path": path, "targetRevision": target_revision}
    return {"kind": "Application", "metadata": {"name": "web", "namespace": "argocd"}, "spec": spec}


def _flux_lists(
    repo: str,
    path: str,
    *,
    ref: dict | None = None,
    kube_config: dict | None = None,
) -> dict[str, dict]:
    git_spec: dict = {"url": repo}
    if ref is not None:
        git_spec["ref"] = ref
    kust_spec: dict = {
        "path": path,
        "sourceRef": {"kind": "GitRepository", "name": "infra", "namespace": "flux-system"},
    }
    if kube_config is not None:
        kust_spec["kubeConfig"] = kube_config
    return {
        at.FLUX_GIT_REPOSITORIES: {
            "items": [{"metadata": {"name": "infra", "namespace": "flux-system"}, "spec": git_spec}]
        },
        at.FLUX_KUSTOMIZATIONS: {
            "items": [{"metadata": {"name": "apps", "namespace": "flux-system"}, "spec": kust_spec}]
        },
    }


class TestResolveTarget(unittest.TestCase):
    def setUp(self) -> None:
        self.clusters = [
            _cluster_item("proj-a", "us-east4", "dev-c1", "dev"),
            _cluster_item("proj-a", "us-east4", "prod-c1", "prod"),
        ]

    def _reader(self, clusters_by_project: dict[str, list[dict]] | None = None):
        def _read(argv: list[str], context: str) -> tuple[int, str, str]:
            proj = argv[argv.index("--project") + 1] if "--project" in argv else ""
            pool = clusters_by_project.get(proj, []) if clusters_by_project is not None else self.clusters
            filt = next((a for a in argv if a.startswith("--filter=name=")), "")
            if filt:
                want = filt.split("=", 2)[-1]
                pool = [c for c in pool if c.get("name") == want]
            return 0, json.dumps(pool), ""

        return _read

    def test_cluster_tree_and_multi_project_gke_projects(self) -> None:
        by_proj = {
            "proj-empty": [],
            "proj-a": [_cluster_item("proj-a", "us-east4", "dev-c1", "dev")],
        }
        with mock.patch.dict(os.environ, {"GKE_PROJECTS": "proj-empty,proj-a"}, clear=True):
            res = at.resolve_target(
                ["clusters/dev-c1/web.yaml"],
                explicit_cluster="proj-a/us-east4/dev-c1",
                cluster_read=self._reader(by_proj),
            )
        self.assertTrue(res.ok)
        self.assertEqual(res.environment, "dev")
        self.assertEqual(res.source, at.SOURCE_CLUSTER_TREE)
        self.assertEqual(res.cluster.coordinate, "proj-a/us-east4/dev-c1")

    def test_cluster_tree_failures_fail_closed(self) -> None:
        # Empty paths
        self.assertEqual(at.resolve_target([]).error, at.ERR_NO_FILES)
        # Invalid explicit coordinate
        self.assertEqual(at.resolve_target(["clusters/dev-c1/a.yaml"], explicit_cluster="bad").error, at.ERR_INVALID_COORD)
        # Mismatched explicit coordinate
        self.assertEqual(
            at.resolve_target(
                ["clusters/dev-c1/a.yaml"],
                explicit_cluster="proj-a/us-east4/other-c1",
                cluster_read=self._reader(),
            ).error,
            at.ERR_COORD_MISMATCH,
        )
        # Invalid GKE_PROJECTS fails closed
        with mock.patch.dict(os.environ, {"GKE_PROJECTS": "BAD PROJECT!"}, clear=True):
            self.assertEqual(
                at.resolve_target(["clusters/dev-c1/a.yaml"], cluster_read=self._reader()).error,
                at.ERR_LABELS_UNREAD,
            )
        # Duplicate cluster names across projects fail closed
        dup = {
            "proj-a": [_cluster_item("proj-a", "us-east4", "dev-c1", "dev")],
            "proj-b": [_cluster_item("proj-b", "us-west1", "dev-c1", "prod")],
        }
        with mock.patch.dict(os.environ, {"GKE_PROJECTS": "proj-a,proj-b"}, clear=True):
            self.assertEqual(
                at.resolve_target(["clusters/dev-c1/a.yaml"], cluster_read=self._reader(dup)).error,
                at.ERR_LABELS_UNREAD,
            )
        # Missing environment label fails closed
        unlabelled = [_cluster_item("proj-a", "us-east4", "dev-c1", None)]
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                at.resolve_target(["clusters/dev-c1/a.yaml"], cluster_read=self._reader({"": unlabelled})).error,
                at.ERR_NO_ENV_LABEL,
            )

    def test_declared_environments_and_unnamed_exclusion(self) -> None:
        rules = automation_rules.parse(
            """\
version: 1
environments:
  dev:
    paths: ["envs/dev/**"]
    branches: [main]
"""
        )
        res = at.resolve_target(["envs/dev/web.yaml"], rules=rules, base="main")
        self.assertTrue(res.ok)
        self.assertEqual(res.environment, "dev")
        self.assertEqual(res.source, at.SOURCE_DECLARED_ENV)
        self.assertIsNone(res.cluster)

        # Unreadable scope exclusions file triggers unnamed exclusion failure
        bad_excl = scope_exclude.Exclusions(path=lambda: "/nonexistent/scope/file.json")
        with mock.patch.object(bad_excl, "check_unnamed", side_effect=scope_exclude.ExcludedCluster("scope", "unreadable")):
            blocked = at.resolve_target(["envs/dev/web.yaml"], rules=rules, base="main", cluster_exclusions=bad_excl)
        self.assertFalse(blocked.ok)
        self.assertEqual(blocked.error, at.ERR_LABELS_UNREAD)


class TestMatchingReconcilers(unittest.TestCase):
    def test_argo_flux_configsync_matching_and_external_destinations(self) -> None:
        # Argo CD in-cluster vs external destination + multi-source + traversal
        lists = {
            at.ARGO_APPLICATIONS: {
                "items": [
                    _argo_app("git@github.com:acme/infra.git", "clusters/dev-c1"),
                    _argo_app(REPO_URL, "clusters/dev-c1", server="https://35.1.2.3"),
                    _argo_app(REPO_URL, "clusters/dev-c1", target_revision="release-prod"),
                    _argo_app(
                        REPO_URL,
                        "",
                        sources=[{"repoURL": REPO_URL, "path": "../shared", "targetRevision": "main"}],
                    ),
                ]
            }
        }
        matches = at.matching_reconcilers(REPO_URL, "main", ["clusters/dev-c1/web.yaml"], lists)
        self.assertEqual(len(matches), 3)
        self.assertEqual([m.external_destination for m in matches], [False, True, False])

        # Flux Kustomization with branch, tag, and external kubeConfig
        flux_ok = _flux_lists(REPO_URL, "./clusters/dev-c1", ref={"name": "refs/heads/main"})
        self.assertEqual(len(at.matching_reconcilers(REPO_URL, "main", ["clusters/dev-c1/web.yaml"], flux_ok)), 1)
        flux_tag = _flux_lists(REPO_URL, "clusters/dev-c1", ref={"tag": "v1.2.3"})
        self.assertEqual(at.matching_reconcilers(REPO_URL, "main", ["clusters/dev-c1/web.yaml"], flux_tag), [])
        flux_ext = _flux_lists(REPO_URL, "clusters/dev-c1", kube_config={"secretRef": {"name": "prod-kc"}})
        ext_matches = at.matching_reconcilers(REPO_URL, "main", ["clusters/dev-c1/web.yaml"], flux_ext)
        self.assertEqual(len(ext_matches), 1)
        self.assertTrue(ext_matches[0].external_destination)

        # Config Sync RootSync git vs oci, plus revision overriding branch
        rev_sync = _rootsync(REPO_URL, "clusters/dev-c1", branch="release")
        rev_sync["spec"]["git"]["revision"] = "refs/heads/main"
        cs_lists = {
            at.CONFIGSYNC_ROOTSYNCS: {
                "items": [
                    _rootsync(REPO_URL, "/"),
                    _rootsync(REPO_URL, "clusters/dev-c1", source_type="oci"),
                    _rootsync(REPO_URL, "clusters/prod-c1"),
                    rev_sync,
                ]
            }
        }
        cs_matches = at.matching_reconcilers(REPO_URL, "main", ["clusters/dev-c1/web.yaml"], cs_lists)
        self.assertEqual(len(cs_matches), 2)
        self.assertEqual([m.kind for m in cs_matches], ["RootSync", "RootSync"])

        # Flux spec.ref.name takes precedence over spec.ref.branch, and tag/semver/commit beat branch
        flux_name_wins = _flux_lists(REPO_URL, "clusters/dev-c1", ref={"branch": "other", "name": "refs/heads/main"})
        self.assertEqual(len(at.matching_reconcilers(REPO_URL, "main", ["clusters/dev-c1/web.yaml"], flux_name_wins)), 1)
        for pinned_ref in (
            {"branch": "main", "tag": "v1.2.3"},
            {"branch": "main", "semver": "1.x"},
            {"branch": "main", "commit": "abc123"},
        ):
            flux_pinned = _flux_lists(REPO_URL, "clusters/dev-c1", ref=pinned_ref)
            self.assertEqual(at.matching_reconcilers(REPO_URL, "main", ["clusters/dev-c1/web.yaml"], flux_pinned), [])

        # Trailing-slash and cluster.local in-cluster Argo CD destinations are in-cluster, not external
        in_cluster_variants = {
            at.ARGO_APPLICATIONS: {
                "items": [
                    _argo_app(REPO_URL, "clusters/dev-c1", server="https://kubernetes.default.svc/"),
                    _argo_app(REPO_URL, "clusters/dev-c1", server="https://kubernetes.default.svc.cluster.local"),
                ]
            }
        }
        variant_matches = at.matching_reconcilers(REPO_URL, "main", ["clusters/dev-c1/web.yaml"], in_cluster_variants)
        self.assertEqual([m.external_destination for m in variant_matches], [False, False])

        # Argo CD helm.valueFiles with ../ counts as covering changed_paths
        argo_helm_parent = {
            at.ARGO_APPLICATIONS: {
                "items": [
                    {
                        "kind": "Application",
                        "metadata": {"name": "prod-app", "namespace": "argocd"},
                        "spec": {
                            "destination": {"server": "https://kubernetes.default.svc"},
                            "source": {
                                "repoURL": REPO_URL,
                                "path": "envs/prod",
                                "targetRevision": "main",
                                "helm": {"valueFiles": ["../shared/values.yaml"]},
                            },
                        },
                    }
                ]
            }
        }
        self.assertEqual(len(at.matching_reconcilers(REPO_URL, "main", ["envs/shared/values.yaml"], argo_helm_parent)), 1)

        # Traversal in changed_paths fails closed against non-root reconcilers
        prod_only = {at.CONFIGSYNC_ROOTSYNCS: {"items": [_rootsync(REPO_URL, "clusters/prod-c1")]}}
        self.assertEqual(len(at.matching_reconcilers(REPO_URL, "main", ["../escape.yaml"], prod_only)), 1)

        # Bitbucket DC multi-URL matching matches both /scm/ HTTPS and non-/scm/ URLs
        bb_lists = {
            at.CONFIGSYNC_ROOTSYNCS: {
                "items": [_rootsync("https://bb.example/scm/PROJ/infra.git", "clusters/prod-c1")]
            }
        }
        bb_matches = at.matching_reconcilers(
            ("https://bb.example/scm/PROJ/infra.git", "https://bb.example/PROJ/infra"),
            "main",
            ["clusters/prod-c1/web.yaml"],
            bb_lists,
        )
        self.assertEqual(len(bb_matches), 1)

        # Malformed non-list Argo CD spec.sources does not crash
        bad_argo = {
            at.ARGO_APPLICATIONS: {
                "items": [{"kind": "Application", "metadata": {"name": "x"}, "spec": {"sources": "not-a-list"}}]
            }
        }
        self.assertEqual(at.matching_reconcilers(REPO_URL, "main", ["clusters/dev-c1/web.yaml"], bad_argo), [])


class TestVerifyReconcilerScope(unittest.TestCase):
    def setUp(self) -> None:
        self.dev = at.ClusterRef("proj-a", "us-east4", "dev-c1", "dev")
        self.dev2 = at.ClusterRef("proj-a", "us-east4", "dev-c2", "dev")
        self.prod = at.ClusterRef("proj-a", "us-east4", "prod-c1", "prod")
        self.fleet = [
            _cluster_item("proj-a", "us-east4", "dev-c1", "dev"),
            _cluster_item("proj-a", "us-east4", "dev-c2", "dev"),
            _cluster_item("proj-a", "us-east4", "prod-c1", "prod"),
        ]

    def _make_reader(self, reconcilers: dict[str, dict[str, object]], fleet: list[dict] | None = None):
        seen_contexts: list[str] = []

        def _read(argv: list[str], context: str) -> tuple[int, str, str]:
            if argv[0] == "gcloud":
                return 0, json.dumps(self.fleet if fleet is None else fleet), ""
            seen_contexts.append(context)
            res_map = reconcilers.get(context, {})
            entry = res_map.get(argv[2])
            if isinstance(entry, tuple):
                return entry
            if entry is None:
                return 1, "", "error: the server doesn't have a resource type"
            return 0, json.dumps({"items": entry}), ""

        return _read, seen_contexts

    def test_cluster_tree_blocks_other_cluster_and_allows_own_cluster(self) -> None:
        target = at.ResolvedTarget(environment="dev", cluster=self.dev, source=at.SOURCE_CLUSTER_TREE)

        # Even another dev cluster syncing clusters/dev-c1 is blocked for cluster_tree targets
        reader, _ = self._make_reader(
            {
                self.dev.context: {at.CONFIGSYNC_ROOTSYNCS: [_rootsync(REPO_URL, "clusters/dev-c1")]},
                self.dev2.context: {at.CONFIGSYNC_ROOTSYNCS: [_rootsync(REPO_URL, "clusters")]},
            }
        )
        with mock.patch.dict(os.environ, {}, clear=True):
            res = at.verify_reconciler_scope(
                target, repo_url=REPO_URL, base="main", changed_paths=["clusters/dev-c1/web.yaml"], cluster_read=reader
            )
        self.assertFalse(res.allowed)
        self.assertEqual(res.reason, at.ERR_RECONCILER_OTHER_CLUSTER)

        # When only dev-c1 syncs clusters/dev-c1 (and CRDs not served on others), allowed
        reader_ok, _ = self._make_reader(
            {
                self.dev.context: {at.CONFIGSYNC_ROOTSYNCS: [_rootsync(REPO_URL, "clusters/dev-c1")]},
                self.prod.context: {at.CONFIGSYNC_ROOTSYNCS: [_rootsync(REPO_URL, "clusters/prod-c1")]},
            }
        )
        with mock.patch.dict(os.environ, {}, clear=True):
            res_ok = at.verify_reconciler_scope(
                target, repo_url=REPO_URL, base="main", changed_paths=["clusters/dev-c1/web.yaml"], cluster_read=reader_ok
            )
        self.assertTrue(res_ok.allowed)
        self.assertEqual(res_ok.checked_clusters, 3)
        self.assertEqual(res_ok.matching_clusters, (self.dev.coordinate,))

    def test_declared_environment_allows_same_env_and_blocks_other_env_or_external_dest(self) -> None:
        target = at.ResolvedTarget(environment="dev", cluster=None, source=at.SOURCE_DECLARED_ENV)

        # Both dev-c1 and dev-c2 syncing envs/dev/** is allowed
        reader_ok, _ = self._make_reader(
            {
                self.dev.context: {at.ARGO_APPLICATIONS: [_argo_app(REPO_URL, "envs/dev")]},
                self.dev2.context: {at.ARGO_APPLICATIONS: [_argo_app(REPO_URL, "envs/dev")]},
                self.prod.context: {at.ARGO_APPLICATIONS: [_argo_app(REPO_URL, "envs/prod")]},
            }
        )
        with mock.patch.dict(os.environ, {}, clear=True):
            ok = at.verify_reconciler_scope(
                target, repo_url=REPO_URL, base="main", changed_paths=["envs/dev/web.yaml"], cluster_read=reader_ok
            )
        self.assertTrue(ok.allowed)
        self.assertEqual(ok.matching_clusters, (self.dev.coordinate, self.dev2.coordinate))

        # prod-c1 syncing envs/dev/** is blocked
        reader_prod, _ = self._make_reader(
            {
                self.dev.context: {at.ARGO_APPLICATIONS: [_argo_app(REPO_URL, "envs/dev")]},
                self.prod.context: {at.ARGO_APPLICATIONS: [_argo_app(REPO_URL, "envs")]},
            }
        )
        with mock.patch.dict(os.environ, {}, clear=True):
            blocked = at.verify_reconciler_scope(
                target, repo_url=REPO_URL, base="main", changed_paths=["envs/dev/web.yaml"], cluster_read=reader_prod
            )
        self.assertFalse(blocked.allowed)
        self.assertEqual(blocked.reason, at.ERR_RECONCILER_OTHER_ENV)

        # dev-c1 Argo CD Application targeting an external server is blocked
        reader_ext, _ = self._make_reader(
            {
                self.dev.context: {
                    at.ARGO_APPLICATIONS: [_argo_app(REPO_URL, "envs/dev", server="https://prod-api.example")]
                }
            }
        )
        with mock.patch.dict(os.environ, {}, clear=True):
            ext = at.verify_reconciler_scope(
                target, repo_url=REPO_URL, base="main", changed_paths=["envs/dev/web.yaml"], cluster_read=reader_ext
            )
        self.assertFalse(ext.allowed)
        self.assertEqual(ext.reason, at.ERR_RECONCILER_EXTERNAL_DEST)

        # prod-c1 syncing envs/prod with a kustomization.yaml blocks shared-base edit resolved to dev
        reader_kust, _ = self._make_reader(
            {
                self.dev.context: {at.CONFIGSYNC_ROOTSYNCS: [_rootsync(REPO_URL, "envs/shared")]},
                self.prod.context: {at.CONFIGSYNC_ROOTSYNCS: [_rootsync(REPO_URL, "envs/prod")]},
            }
        )
        with mock.patch.dict(os.environ, {}, clear=True):
            kust_blocked = at.verify_reconciler_scope(
                target,
                repo_url=REPO_URL,
                base="main",
                changed_paths=["envs/shared/cm.yaml"],
                cluster_read=reader_kust,
                external_ref_paths=("envs/prod/kustomization.yaml",),
            )
            unknown_tree_blocked = at.verify_reconciler_scope(
                target,
                repo_url=REPO_URL,
                base="main",
                changed_paths=["envs/shared/cm.yaml"],
                cluster_read=reader_kust,
                external_ref_paths=None,
            )
        self.assertFalse(kust_blocked.allowed)
        self.assertEqual(kust_blocked.reason, at.ERR_RECONCILER_OTHER_ENV)
        self.assertFalse(unknown_tree_blocked.allowed)
        self.assertEqual(unknown_tree_blocked.reason, at.ERR_RECONCILER_OTHER_ENV)

    def test_discovery_errors_and_excluded_clusters(self) -> None:
        target = at.ResolvedTarget(environment="dev", cluster=self.dev, source=at.SOURCE_CLUSTER_TREE)

        # Empty fleet fails closed
        reader_empty, _ = self._make_reader({}, fleet=[])
        with mock.patch.dict(os.environ, {}, clear=True):
            r_empty = at.verify_reconciler_scope(
                target, repo_url=REPO_URL, base="main", changed_paths=["clusters/dev-c1/web.yaml"], cluster_read=reader_empty
            )
        self.assertFalse(r_empty.allowed)
        self.assertEqual(r_empty.reason, at.ERR_RECONCILER_NO_CLUSTERS)

        # Excluded non-target cluster refuses the grant (cannot prove it does not sync changed paths)
        # without running kubectl on the excluded cluster.
        with tempfile.TemporaryDirectory() as tmp:
            scope_path = Path(tmp) / "scope.json"
            scope_path.write_text(
                json.dumps(
                    {
                        "exclude": {
                            "clusters": [
                                {"projectId": "proj-a", "location": "us-east4", "clusterName": "prod-c1"}
                            ]
                        }
                    }
                ),
                encoding="utf-8",
            )
            excl = scope_exclude.Exclusions(path=lambda: str(scope_path))
            reader_excl, seen_contexts = self._make_reader(
                {self.dev.context: {at.CONFIGSYNC_ROOTSYNCS: [_rootsync(REPO_URL, "clusters/dev-c1")]}}
            )
            with mock.patch.dict(os.environ, {}, clear=True):
                r_excl = at.verify_reconciler_scope(
                    target,
                    repo_url=REPO_URL,
                    base="main",
                    changed_paths=["clusters/dev-c1/web.yaml"],
                    cluster_read=reader_excl,
                    cluster_exclusions=excl,
                )
        self.assertFalse(r_excl.allowed)
        self.assertEqual(r_excl.reason, at.ERR_RECONCILER_EXCLUDED_CLUSTER)
        self.assertNotIn(self.prod.context, seen_contexts)

        # Bare NotFound and kubectl 1.35 generic 404 stderr both fail closed (only "doesn't have a resource type"
        # counts as an absent CRD).
        for err_text in (
            "Error from server (NotFound)",
            "Error from server (NotFound): the server could not find the requested resource",
        ):
            with self.subTest(stderr=err_text):
                reader_404, _ = self._make_reader(
                    {self.prod.context: {res: (1, "", err_text) for res in at.RECONCILER_RESOURCES}}
                )
                with mock.patch.dict(os.environ, {}, clear=True):
                    r_404 = at.verify_reconciler_scope(
                        target,
                        repo_url=REPO_URL,
                        base="main",
                        changed_paths=["clusters/dev-c1/web.yaml"],
                        cluster_read=reader_404,
                    )
                self.assertFalse(r_404.allowed)
                self.assertEqual(r_404.reason, at.ERR_RECONCILER_READ_FAILED)

        # Unreadable scope exclusions file fails closed immediately with read-failed reason
        bad_excl = scope_exclude.Exclusions(path=lambda: "/nonexistent/scope.json")
        with (
            mock.patch.object(
                bad_excl,
                "check",
                side_effect=scope_exclude.ExcludedCluster(scope_exclude.RULE_EXCLUDE_UNREADABLE, "unreadable"),
            ),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            r_bad_excl = at.verify_reconciler_scope(
                target,
                repo_url=REPO_URL,
                base="main",
                changed_paths=["clusters/dev-c1/web.yaml"],
                cluster_read=self._make_reader({})[0],
                cluster_exclusions=bad_excl,
            )
        self.assertFalse(r_bad_excl.allowed)
        self.assertEqual(r_bad_excl.reason, at.ERR_RECONCILER_READ_FAILED)


if __name__ == "__main__":
    unittest.main()
