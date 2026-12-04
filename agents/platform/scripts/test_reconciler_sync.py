"""Unit tests for reconciler_sync: has the reconciler applied a merge commit yet?"""

import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import reconciler_sync as rs

MERGE = "3d1a1b0bf1b13e4e40a0301114750aadf81bae38"
BEFORE = "4a33bccb104c971749e0025bc0b454a09c119b83"
LATER = "9f0c2d6e1a7b4c3d2e1f0a9b8c7d6e5f4a3b2c1d"
T_BEFORE = "2026-12-01T09:50:00Z"
T_ARTIFACT = "2026-12-01T10:00:05Z"
T_DEPLOYED = "2026-12-01T10:00:25Z"

# Trimmed from the live `argocd/mcp-demo` Application on jayantid-gkedemos-3,
# 2026-11-06, after the PDB fix merged as MERGE and Argo synced it.
ARGO_SYNCED_AT_MERGE = {
    "apiVersion": "argoproj.io/v1alpha1",
    "kind": "Application",
    "metadata": {"name": "mcp-demo", "namespace": "argocd"},
    "spec": {
        "source": {
            "path": "clusters/platform-agent-host/mcp-demo",
            "repoURL": "https://github.com/gke-agentic/jayantid-gkedemos-2-infra.git",
            "targetRevision": "main",
        },
        "syncPolicy": {"automated": {"prune": True, "selfHeal": True}},
    },
    "status": {
        "sync": {"revision": MERGE, "status": "Synced"},
        "health": {"status": "Healthy"},
        "operationState": {
            "phase": "Succeeded",
            "message": "successfully synced (all tasks run)",
            "syncResult": {"revision": MERGE},
        },
    },
}


def argo(sync_status="Synced", revision=MERGE, **status):
    obj = copy.deepcopy(ARGO_SYNCED_AT_MERGE)
    obj["status"]["sync"] = {"status": sync_status, "revision": revision}
    obj["status"].update(status)
    return obj


def flux(last_applied="", conditions=(), suspend=False):
    status = {"conditions": list(conditions)}
    if last_applied:
        status["lastAppliedRevision"] = last_applied
    return {
        "apiVersion": "kustomize.toolkit.fluxcd.io/v1",
        "kind": "Kustomization",
        "metadata": {"name": "apps", "namespace": "flux-system"},
        "spec": {"suspend": suspend},
        "status": status,
    }


def git_repo(revision=f"main@sha1:{MERGE}", updated=T_ARTIFACT, conditions=(), suspend=False):
    status = {"conditions": list(conditions)}
    if revision is not None:
        artifact = {"revision": revision}
        if updated is not None:
            artifact["lastUpdateTime"] = updated
        status["artifact"] = artifact
    return {
        "apiVersion": "source.toolkit.fluxcd.io/v1",
        "kind": "GitRepository",
        "metadata": {"name": "apps", "namespace": "flux-system"},
        "spec": {"url": "https://github.com/acme/infra", "suspend": suspend},
        "status": status,
    }


def helmrelease(
    conditions=({"type": "Ready", "status": "True", "reason": "UpgradeSucceeded", "lastTransitionTime": T_DEPLOYED},),
    history=({"version": 2, "chartVersion": f"1.2.3+{MERGE[:12]}", "status": "deployed", "lastDeployed": T_DEPLOYED},),
    source_kind="GitRepository",
    suspend=False,
    api_version="helm.toolkit.fluxcd.io/v2",
    generation=1,
    observed_generation=1,
    last_applied="",
    last_attempted="",
    use_chart_ref=False,
):
    spec = {"suspend": suspend}
    if use_chart_ref:
        spec["chartRef"] = {"kind": source_kind, "name": "apps", "namespace": "flux-system"}
    else:
        spec["chart"] = {
            "spec": {
                "chart": "./charts/web",
                "sourceRef": {"kind": source_kind, "name": "apps", "namespace": "flux-system"},
            }
        }
    status = {"conditions": list(conditions), "observedGeneration": observed_generation}
    if history is not None:
        status["history"] = list(history)
    if last_applied:
        status["lastAppliedRevision"] = last_applied
    if last_attempted:
        status["lastAttemptedRevision"] = last_attempted
    return {
        "apiVersion": api_version,
        "kind": "HelmRelease",
        "metadata": {"name": "web", "namespace": "apps", "generation": generation},
        "spec": spec,
        "status": status,
    }


def configsync(last_synced="", conditions=(), kind="RootSync", **extra):
    status = {"conditions": list(conditions), **extra}
    if last_synced:
        status["lastSyncedCommit"] = last_synced
    return {
        "apiVersion": "configsync.gke.io/v1beta1",
        "kind": kind,
        "metadata": {"name": "root-sync", "namespace": "config-management-system"},
        "status": status,
    }


def ancestry(answer):
    """An is_ancestor that answers `answer` and records its calls."""
    return mock.Mock(return_value=answer)


class ArgoTest(unittest.TestCase):
    def test_synced_at_the_merge_commit_is_applied_and_carries_health(self):
        reading = rs.read_sync(ARGO_SYNCED_AT_MERGE, MERGE)
        self.assertEqual((reading.state, reading.reconciler, reading.revision, reading.health),
                         (rs.APPLIED, rs.ARGOCD, MERGE, "Healthy"))

    def test_synced_at_the_commit_before_the_merge_is_never_applied(self):
        # The 2026-11-05 failure: Argo still at the old commit must not read as the fix.
        self.assertEqual(rs.read_sync(argo(revision=BEFORE), MERGE, ancestry(False)).state, rs.PENDING)
        self.assertEqual(rs.read_sync(argo(revision=BEFORE), MERGE).state, rs.UNCONFIRMED)

    def test_a_later_commit_that_contains_the_merge_is_applied(self):
        check = ancestry(True)
        reading = rs.read_sync(argo(revision=LATER), MERGE, check)
        self.assertEqual((reading.state, reading.revision), (rs.APPLIED, LATER))
        check.assert_called_once_with(MERGE, LATER)

    def test_ancestry_is_not_asked_when_the_revision_is_the_merge_commit(self):
        check = ancestry(False)
        rs.read_sync(ARGO_SYNCED_AT_MERGE, MERGE, check)
        check.assert_not_called()

    def test_an_unanswered_ancestry_is_unconfirmed(self):
        self.assertEqual(rs.read_sync(argo(revision=LATER), MERGE, ancestry(None)).state, rs.UNCONFIRMED)

    def test_out_of_sync_at_the_merge_commit_is_pending(self):
        reading = rs.read_sync(argo(sync_status="OutOfSync"), MERGE)
        self.assertEqual(reading.state, rs.PENDING)
        self.assertIn("waiting for Argo CD", reading.detail)

    def test_manual_sync_says_someone_has_to_sync_it(self):
        obj = argo(sync_status="OutOfSync")
        del obj["spec"]["syncPolicy"]
        self.assertIn("automated sync is off", rs.read_sync(obj, MERGE).detail)
        obj["spec"]["syncPolicy"] = {"automated": {"enabled": False}}
        self.assertIn("automated sync is off", rs.read_sync(obj, MERGE).detail)

    def test_a_running_sync_is_pending(self):
        obj = argo(sync_status="OutOfSync", operationState={"phase": "Running", "operation": {"sync": {"revision": MERGE}}})
        reading = rs.read_sync(obj, MERGE)
        self.assertEqual(reading.state, rs.PENDING)
        self.assertIn("running", reading.detail)

    def test_a_failed_sync_of_the_merge_commit_is_an_error(self):
        obj = argo(sync_status="OutOfSync", operationState={
            "phase": "Failed", "message": "one or more objects failed to apply", "syncResult": {"revision": MERGE}})
        reading = rs.read_sync(obj, MERGE)
        self.assertEqual(reading.state, rs.ERROR)
        self.assertIn("failed to apply", reading.detail)

    def test_a_failed_sync_of_an_older_commit_is_not_this_merges_error(self):
        obj = argo(sync_status="OutOfSync", operationState={"phase": "Failed", "syncResult": {"revision": BEFORE}})
        self.assertEqual(rs.read_sync(obj, MERGE).state, rs.PENDING)

    def test_a_failed_sync_that_names_no_revision_is_an_error(self):
        for operation in ({}, {"operation": {"sync": {"revision": "HEAD"}}}):
            with self.subTest(operation=operation):
                obj = argo(sync_status="OutOfSync", revision=BEFORE,
                           operationState={"phase": "Failed", "message": "rpc error", **operation})
                reading = rs.read_sync(obj, MERGE, ancestry(False))
                self.assertEqual(reading.state, rs.ERROR)
                self.assertIn("names no revision", reading.detail)

    def test_a_comparison_error_condition_is_an_error_and_a_warning_is_not(self):
        err = argo(sync_status="Unknown", conditions=[{"type": "ComparisonError", "message": "repo not found"}])
        self.assertEqual(rs.read_sync(err, MERGE).state, rs.ERROR)
        warn = argo(sync_status="OutOfSync", conditions=[{"type": "SharedResourceWarning", "message": "x"}])
        self.assertEqual(rs.read_sync(warn, MERGE).state, rs.PENDING)

    def test_synced_at_the_merge_wins_over_a_stale_error_condition(self):
        obj = argo(conditions=[{"type": "SyncError", "message": "old"}])
        self.assertEqual(rs.read_sync(obj, MERGE).state, rs.APPLIED)

    def test_an_error_condition_during_a_running_sync_is_pending(self):
        obj = argo(sync_status="OutOfSync", revision=BEFORE,
                   conditions=[{"type": "SyncError", "message": f"Failed last sync attempt to {BEFORE}"}],
                   operationState={"phase": "Running", "operation": {"sync": {"revision": MERGE}}})
        self.assertEqual(rs.read_sync(obj, MERGE).state, rs.PENDING)

    def test_a_failed_multi_source_sync_of_the_merge_is_an_error(self):
        obj = argo(sync_status="OutOfSync",
                   operationState={"phase": "Failed", "message": "boom", "syncResult": {"revisions": ["1.4.2", MERGE]}})
        obj["status"]["sync"] = {"status": "OutOfSync", "revisions": ["1.4.2", BEFORE]}
        self.assertEqual(rs.read_sync(obj, MERGE).state, rs.ERROR)

    def test_multi_source_pending_names_the_git_revision(self):
        obj = argo()
        obj["status"]["sync"] = {"status": "OutOfSync", "revisions": ["1.4.2", BEFORE]}
        self.assertIn(BEFORE[:8], rs.read_sync(obj, MERGE).detail)

    def test_a_helm_chart_revision_is_unknown(self):
        self.assertEqual(rs.read_sync(argo(revision="1.4.2"), MERGE).state, rs.UNKNOWN)

    def test_multi_source_applies_when_any_source_is_at_the_merge(self):
        obj = argo()
        obj["status"]["sync"] = {"status": "Synced", "revisions": ["1.4.2", MERGE]}
        self.assertEqual(rs.read_sync(obj, MERGE).state, rs.APPLIED)

    def test_no_sync_status_is_unknown(self):
        obj = argo()
        obj["status"] = {}
        self.assertEqual(rs.read_sync(obj, MERGE).state, rs.UNKNOWN)

    def test_single_source_git_helm_chart_is_applied(self):
        obj = argo()
        obj["spec"]["source"]["helm"] = {"valueFiles": ["values-prod.yaml"]}
        self.assertEqual(rs.read_sync(obj, MERGE).state, rs.APPLIED)

    def test_non_git_helm_chart_and_oci_sources_fail_closed_to_unknown(self):
        helm_repo = argo(sync_status="OutOfSync", revision="")
        helm_repo["spec"]["source"] = {"repoURL": "https://charts.example.com/helm", "chart": "shop", "targetRevision": "1.4.2"}
        self.assertEqual(rs.read_sync(helm_repo, MERGE).state, rs.UNKNOWN)

        oci_repo = argo(sync_status="OutOfSync", revision="")
        oci_repo["spec"]["source"] = {"repoURL": "oci://ghcr.io/acme/charts/shop", "targetRevision": "1.4.2"}
        self.assertEqual(rs.read_sync(oci_repo, MERGE).state, rs.UNKNOWN)

        multi_non_git = argo(sync_status="Synced", revision="")
        del multi_non_git["spec"]["source"]
        multi_non_git["spec"]["sources"] = [
            {"repoURL": "https://charts.example.com/helm", "chart": "shop", "targetRevision": "1.4.2"},
            {"repoURL": "oci://ghcr.io/acme/charts", "chart": "common", "targetRevision": "0.2.0"},
        ]
        multi_non_git["status"]["sync"] = {"status": "Synced", "revisions": ["1.4.2", "0.2.0"]}
        self.assertEqual(rs.read_sync(multi_non_git, MERGE).state, rs.UNKNOWN)

    def test_multi_source_helm_and_values_ref_pairs_by_repo(self):
        repo = "https://github.com/acme/fleet"
        obj = argo()
        del obj["spec"]["source"]
        obj["metadata"]["ownerReferences"] = [
            {"apiVersion": "argoproj.io/v1alpha1", "kind": "ApplicationSet", "name": "shop-appset", "controller": True}
        ]
        obj["spec"]["sources"] = [
            {
                "repoURL": "https://charts.example.com/helm",
                "chart": "shop",
                "targetRevision": "1.4.2",
                "helm": {"valueFiles": ["$values/clusters/prod/shop/values.yaml"]},
            },
            {"repoURL": repo + ".git", "targetRevision": "main", "ref": "values"},
        ]
        obj["status"]["sync"] = {"status": "Synced", "revisions": ["1.4.2", MERGE]}
        reading = rs.read_sync(obj, MERGE, repo=repo)
        self.assertEqual((reading.state, reading.revision), (rs.APPLIED, MERGE))

        obj["status"]["sync"] = {"status": "Synced", "revisions": ["1.4.2", BEFORE]}
        check = ancestry(False)
        reading = rs.read_sync(obj, MERGE, check, repo=repo)
        self.assertEqual((reading.state, reading.revision), (rs.PENDING, BEFORE))
        check.assert_called_once_with(MERGE, BEFORE)

        obj["status"]["sync"] = {"status": "Synced", "revisions": ["1.4.2", "not-a-commit"]}
        self.assertEqual(rs.read_sync(obj, MERGE, repo=repo).state, rs.UNKNOWN)

    def test_multi_source_two_git_repos_checks_only_the_matching_repo(self):
        fleet = "https://github.com/acme/fleet"
        charts = "https://github.com/acme/charts"
        other_sha = "b" * 40
        obj = argo()
        del obj["spec"]["source"]
        obj["spec"]["sources"] = [
            {"repoURL": charts, "path": "charts/shop", "targetRevision": "main"},
            {"repoURL": fleet + ".git", "targetRevision": "main", "ref": "values"},
        ]
        obj["status"]["sync"] = {"status": "Synced", "revisions": [other_sha, BEFORE]}
        check = ancestry(False)
        reading = rs.read_sync(obj, MERGE, check, repo=fleet)
        self.assertEqual((reading.state, reading.revision), (rs.PENDING, BEFORE))
        check.assert_called_once_with(MERGE, BEFORE)

        # A failed sync where only the other repo moved is not this merge's error.
        obj["status"]["sync"] = {"status": "OutOfSync", "revisions": [other_sha, BEFORE]}
        obj["status"]["operationState"] = {
            "phase": "Failed",
            "message": "other repo failed",
            "syncResult": {"revisions": [other_sha, BEFORE]},
        }
        self.assertEqual(rs.read_sync(obj, MERGE, ancestry(False), repo=fleet).state, rs.PENDING)

        # syncResult.sources overrides index order if spec.sources changed since the sync ran.
        obj["status"]["operationState"] = {
            "phase": "Failed",
            "message": "values schema error",
            "syncResult": {
                "revisions": [MERGE, other_sha],
                "sources": [
                    {"repoURL": fleet + ".git", "targetRevision": "main", "ref": "values"},
                    {"repoURL": charts, "path": "charts/shop", "targetRevision": "main"},
                ],
            },
        }
        reading = rs.read_sync(obj, MERGE, ancestry(False), repo=fleet)
        self.assertEqual(reading.state, rs.ERROR)
        self.assertIn("values schema error", reading.detail)

        # A running sync names the matching repo's target revision, not the other repo's.
        obj["status"]["operationState"] = {
            "phase": "Running",
            "operation": {"sync": {"revisions": [other_sha, MERGE]}},
        }
        reading = rs.read_sync(obj, MERGE, repo=fleet)
        self.assertEqual(reading.state, rs.PENDING)
        self.assertIn(MERGE[:8], reading.detail)

    def test_multi_source_mismatched_revision_count_or_repo_fails_closed(self):
        fleet = "https://github.com/acme/fleet"
        obj = argo()
        del obj["spec"]["source"]
        obj["spec"]["sources"] = [
            {"repoURL": "https://charts.example.com/helm", "chart": "shop", "targetRevision": "1.4.2"},
            {"repoURL": fleet, "targetRevision": "main", "ref": "values"},
        ]
        # Length mismatch between spec.sources and status.sync.revisions -> unknown.
        obj["status"]["sync"] = {"status": "Synced", "revisions": [MERGE]}
        self.assertEqual(rs.read_sync(obj, MERGE, repo=fleet).state, rs.UNKNOWN)

        # Repo not in spec.sources -> unknown.
        obj["status"]["sync"] = {"status": "Synced", "revisions": ["1.4.2", MERGE]}
        self.assertEqual(rs.read_sync(obj, MERGE, repo="https://github.com/acme/other").state, rs.UNKNOWN)

        # Unparseable repo -> unknown.
        self.assertEqual(rs.read_sync(obj, MERGE, repo="not-a-repo").state, rs.UNKNOWN)

        # Application with no spec.source(s) and a repo filter -> unknown.
        bare = {"apiVersion": "argoproj.io/v1alpha1", "kind": "Application", "status": {"sync": {"status": "Synced", "revision": MERGE}}}
        self.assertEqual(rs.read_sync(bare, MERGE, repo=fleet).state, rs.UNKNOWN)

    def test_applicationset_itself_is_refused(self):
        appset = {"apiVersion": "argoproj.io/v1alpha1", "kind": "ApplicationSet", "status": {}}
        with self.assertRaises(ValueError):
            rs.read_sync(appset, MERGE)

    def test_multi_source_edge_cases_fail_closed_and_prefer_sources(self):
        fleet = "https://github.com/acme/fleet"
        obj = argo()
        # spec.sources takes precedence over a stale spec.source.
        obj["spec"]["source"] = {"repoURL": "https://charts.example.com/helm", "chart": "stale", "targetRevision": "0.1.0"}
        obj["spec"]["sources"] = [
            {"repoURL": "https://charts.example.com/helm", "chart": "shop", "targetRevision": "1.4.2"},
            {"repoURL": fleet + ".git", "targetRevision": "main", "ref": "values"},
        ]
        # Read without repo= still skips the Helm chart source and reads the Git source.
        obj["status"]["sync"] = {"status": "Synced", "revisions": ["1.4.2", MERGE]}
        self.assertEqual(rs.read_sync(obj, MERGE).state, rs.APPLIED)

        # Missing/empty status.sync.revisions on a multi-source Application reads pending, not applied.
        obj["status"]["sync"] = {"status": "Synced", "revisions": []}
        self.assertEqual(rs.read_sync(obj, MERGE, repo=fleet).state, rs.PENDING)

        # Failed sync with mismatched syncResult.revisions length fails closed to error.
        obj["status"]["sync"] = {"status": "OutOfSync", "revisions": ["1.4.2", BEFORE]}
        obj["status"]["operationState"] = {
            "phase": "Failed",
            "message": "sync failed",
            "syncResult": {"revisions": [BEFORE]},
        }
        self.assertEqual(rs.read_sync(obj, MERGE, ancestry(False), repo=fleet).state, rs.ERROR)

        # Failed multi-source sync with only scalar revision (no revisions list) fails closed to error.
        obj["status"]["operationState"] = {
            "phase": "Failed",
            "message": "sync failed without revisions list",
            "syncResult": {"revision": BEFORE},
            "operation": {"sync": {"revision": BEFORE}},
        }
        reading = rs.read_sync(obj, MERGE, ancestry(False), repo=fleet)
        self.assertEqual(reading.state, rs.ERROR)
        self.assertIn("names no revision", reading.detail)

    def test_empty_repo_url_is_not_a_git_source(self):
        for bad_source in ({"path": "k8s"}, {"repoURL": "", "path": "k8s"}, {"repoURL": "   ", "path": "k8s"}):
            with self.subTest(source=bad_source):
                obj = argo()
                obj["spec"]["source"] = bad_source
                self.assertEqual(rs.read_sync(obj, MERGE).state, rs.UNKNOWN)

        # In a multi-source app, an entry with empty repoURL is ignored as non-Git.
        obj = argo()
        del obj["spec"]["source"]
        obj["spec"]["sources"] = [
            {"repoURL": "   ", "path": "broken"},
            {"repoURL": "https://github.com/acme/fleet.git", "targetRevision": "main"},
        ]
        obj["status"]["sync"] = {"status": "Synced", "revisions": [BEFORE, MERGE]}
        reading = rs.read_sync(obj, MERGE)
        self.assertEqual((reading.state, reading.revision), (rs.APPLIED, MERGE))

    def test_running_sync_prefers_requested_revision_over_stale_sync_result(self):
        obj = argo(
            sync_status="OutOfSync",
            revision=BEFORE,
            operationState={
                "phase": "Running",
                "syncResult": {"revision": BEFORE},
                "operation": {"sync": {"revision": MERGE}},
            },
        )
        reading = rs.read_sync(obj, MERGE)
        self.assertEqual(reading.state, rs.PENDING)
        self.assertIn(MERGE[:8], reading.detail)
        self.assertNotIn(BEFORE[:8], reading.detail)

        # Multi-source running sync also prefers operation.sync.revisions over stale syncResult.revisions.
        fleet = "https://github.com/acme/fleet"
        other_sha = "b" * 40
        multi = argo()
        del multi["spec"]["source"]
        multi["spec"]["sources"] = [
            {"repoURL": "https://github.com/acme/charts", "path": "charts/shop"},
            {"repoURL": fleet + ".git", "ref": "values"},
        ]
        multi["status"]["sync"] = {"status": "OutOfSync", "revisions": [other_sha, BEFORE]}
        multi["status"]["operationState"] = {
            "phase": "Running",
            "syncResult": {"revisions": [other_sha, BEFORE]},
            "operation": {"sync": {"revisions": [other_sha, MERGE]}},
        }
        reading = rs.read_sync(multi, MERGE, repo=fleet)
        self.assertEqual(reading.state, rs.PENDING)
        self.assertIn(MERGE[:8], reading.detail)
        self.assertNotIn(BEFORE[:8], reading.detail)

        # Falls back to syncResult when operation.sync names a non-commit ref like HEAD.
        fallback = argo(
            sync_status="OutOfSync",
            revision=BEFORE,
            operationState={
                "phase": "Running",
                "syncResult": {"revision": MERGE},
                "operation": {"sync": {"revision": "HEAD"}},
            },
        )
        reading = rs.read_sync(fallback, MERGE)
        self.assertEqual(reading.state, rs.PENDING)
        self.assertIn(MERGE[:8], reading.detail)


class FluxTest(unittest.TestCase):
    def test_both_revision_formats_at_the_merge_are_applied(self):
        for rev in (f"main@sha1:{MERGE}", f"main/{MERGE}", f"sha1:{MERGE}", MERGE.upper()):
            with self.subTest(rev=rev):
                self.assertEqual(rs.read_sync(flux(rev), MERGE).state, rs.APPLIED)

    def test_an_older_revision_needs_ancestry(self):
        self.assertEqual(rs.read_sync(flux(f"main@sha1:{BEFORE}"), MERGE).state, rs.UNCONFIRMED)
        self.assertEqual(rs.read_sync(flux(f"main@sha1:{BEFORE}"), MERGE, ancestry(False)).state, rs.PENDING)
        self.assertEqual(rs.read_sync(flux(f"main@sha1:{LATER}"), MERGE, ancestry(True)).state, rs.APPLIED)

    def test_a_short_or_prefixed_sha_is_not_a_commit(self):
        self.assertEqual(rs.read_sync(flux(f"main@sha1:{MERGE[:12]}"), MERGE).state, rs.UNKNOWN)
        self.assertEqual(rs.read_sync(flux(f"main@sha1:x{MERGE}"), MERGE).state, rs.UNKNOWN)

    def test_a_sha256_commit_from_a_named_repository_source_is_applied(self):
        sha256 = "c" * 64
        obj = flux(f"main@sha256:{sha256}")
        obj["spec"]["sourceRef"] = {"kind": "GitRepository", "name": "apps"}
        self.assertEqual(rs.read_sync(obj, sha256).state, rs.APPLIED)

    def test_an_oci_source_or_digest_is_unknown(self):
        self.assertEqual(rs.read_sync(flux("latest@sha256:" + "ab" * 32), MERGE).state, rs.UNKNOWN)
        obj = flux(f"main@sha1:{MERGE}")
        obj["spec"]["sourceRef"] = {"kind": "OCIRepository", "name": "apps"}
        self.assertEqual(rs.read_sync(obj, MERGE).state, rs.UNKNOWN)

    def test_a_failure_left_over_from_the_commit_before_the_merge_is_not_the_merges(self):
        cond = {"type": "Ready", "status": "False", "reason": "BuildFailed", "message": "old"}
        obj = flux(f"main@sha1:{BEFORE}", [cond])
        obj["status"]["lastAttemptedRevision"] = f"main@sha1:{BEFORE}"
        self.assertEqual(rs.read_sync(obj, MERGE, ancestry(False)).state, rs.PENDING)
        self.assertEqual(rs.read_sync(obj, MERGE).state, rs.UNCONFIRMED)
        obj["status"]["lastAttemptedRevision"] = f"main@sha1:{MERGE}"
        self.assertEqual(rs.read_sync(obj, MERGE, ancestry(False)).state, rs.ERROR)

    def test_a_failed_health_check_after_applying_the_merge_is_applied(self):
        cond = {"type": "Ready", "status": "False", "reason": "HealthCheckFailed", "message": "Deployment/x not ready"}
        obj = flux(f"main@sha1:{BEFORE}", [cond])
        obj["status"]["lastAttemptedRevision"] = f"main@sha1:{MERGE}"
        reading = rs.read_sync(obj, MERGE, ancestry(False))
        self.assertEqual((reading.state, reading.revision), (rs.APPLIED, MERGE))
        self.assertIn("health check failing", reading.detail)

    def test_suspended_wins_over_an_old_failure(self):
        cond = {"type": "Ready", "status": "False", "reason": "BuildFailed"}
        reading = rs.read_sync(flux(f"main@sha1:{BEFORE}", [cond], suspend=True), MERGE)
        self.assertEqual(reading.state, rs.PENDING)
        self.assertIn("suspended", reading.detail)

    def test_ready_false_with_a_failure_reason_is_an_error(self):
        cond = {"type": "Ready", "status": "False", "reason": "BuildFailed", "message": "kustomize build failed"}
        reading = rs.read_sync(flux(f"main@sha1:{BEFORE}", [cond]), MERGE)
        self.assertEqual(reading.state, rs.ERROR)
        self.assertIn("BuildFailed", reading.detail)

    def test_ready_false_while_progressing_is_not_an_error(self):
        cond = {"type": "Ready", "status": "False", "reason": "Progressing"}
        self.assertEqual(rs.read_sync(flux(f"main@sha1:{BEFORE}", [cond]), MERGE, ancestry(False)).state, rs.PENDING)

    def test_a_reconcile_of_the_merge_in_flight_is_pending_with_or_without_ancestry(self):
        cond = {"type": "Ready", "status": "Unknown", "reason": "Progressing"}
        obj = flux(f"main@sha1:{BEFORE}", [cond])
        obj["status"]["lastAttemptedRevision"] = f"main@sha1:{MERGE}"
        for check in (None, ancestry(False)):
            with self.subTest(ancestry=check):
                reading = rs.read_sync(obj, MERGE, check)
                self.assertEqual(reading.state, rs.PENDING)
                self.assertIn("reconcile", reading.detail)
                self.assertIn("running", reading.detail)

    def test_stalled_is_an_error(self):
        cond = {"type": "Stalled", "status": "True", "reason": "InvalidPath", "message": "path not found"}
        self.assertEqual(rs.read_sync(flux("", [cond]), MERGE).state, rs.ERROR)

    def test_suspended_is_pending_and_says_so(self):
        reading = rs.read_sync(flux(f"main@sha1:{BEFORE}", suspend=True), MERGE)
        self.assertEqual(reading.state, rs.PENDING)
        self.assertIn("suspended", reading.detail)

    def test_no_status_is_unknown(self):
        obj = flux()
        obj["status"] = {}
        self.assertEqual(rs.read_sync(obj, MERGE).state, rs.UNKNOWN)


class FluxHelmReleaseTest(unittest.TestCase):
    def test_applied_when_git_repository_has_merge_and_release_matches_commit(self):
        reading = rs.read_sync(helmrelease(), MERGE, source=git_repo())
        self.assertEqual((reading.state, reading.reconciler, reading.revision), (rs.APPLIED, rs.FLUX, MERGE))

    def test_applied_for_v2beta2_using_last_applied_revision_without_history(self):
        hr = helmrelease(
            api_version="helm.toolkit.fluxcd.io/v2beta2",
            history=None,
            last_applied=f"1.2.3+{MERGE[:12]}",
            last_attempted=f"1.2.3+{MERGE[:12]}",
        )
        reading = rs.read_sync(hr, MERGE, source=git_repo())
        self.assertEqual((reading.state, reading.revision), (rs.APPLIED, MERGE))

    def test_git_repository_ancestry_governs_later_and_older_commits(self):
        check = ancestry(True)
        hr_later = helmrelease(
            history=({"version": 3, "chartVersion": f"1.2.4+{LATER[:12]}", "status": "deployed", "lastDeployed": T_DEPLOYED},),
        )
        reading = rs.read_sync(hr_later, MERGE, check, source=git_repo(f"main@sha1:{LATER}"))
        self.assertEqual((reading.state, reading.revision), (rs.APPLIED, LATER))
        self.assertGreaterEqual(check.call_count, 1)
        check.assert_called_with(MERGE, LATER)
        self.assertEqual(
            rs.read_sync(helmrelease(), MERGE, ancestry(False), source=git_repo(f"main@sha1:{BEFORE}")).state,
            rs.PENDING,
        )
        self.assertEqual(
            rs.read_sync(helmrelease(), MERGE, None, source=git_repo(f"main@sha1:{BEFORE}")).state,
            rs.UNCONFIRMED,
        )

    def test_earlier_commit_upgrade_finishing_after_artifact_update_is_not_applied(self):
        # Defect 1a: upgrade of commit BEFORE starts at 10:00, GitRepository moves to MERGE
        # at 10:02, upgrade finishes at 10:05 with Ready=True and chartVersion 1.0.0+<BEFORE>.
        hr = helmrelease(
            conditions=({"type": "Ready", "status": "True", "reason": "UpgradeSucceeded", "lastTransitionTime": T_DEPLOYED},),
            history=({"version": 1, "chartVersion": f"1.0.0+{BEFORE[:12]}", "status": "deployed", "lastDeployed": T_DEPLOYED},),
        )
        self.assertEqual(
            rs.read_sync(hr, MERGE, ancestry(False), source=git_repo(updated=T_ARTIFACT)).state,
            rs.PENDING,
        )
        self.assertEqual(
            rs.read_sync(hr, MERGE, None, source=git_repo(updated=T_ARTIFACT)).state,
            rs.UNCONFIRMED,
        )

    def test_ready_reason_change_without_new_release_is_not_applied(self):
        # Defect 1b: Ready transitions to True after DependencyNotReady clears with no new
        # release; history[0].chartVersion still points at BEFORE.
        hr = helmrelease(
            conditions=({"type": "Ready", "status": "True", "reason": "ReconciliationSucceeded", "lastTransitionTime": T_DEPLOYED},),
            history=({"version": 1, "chartVersion": f"1.0.0+{BEFORE[:12]}", "status": "deployed", "lastDeployed": T_BEFORE},),
        )
        self.assertEqual(
            rs.read_sync(hr, MERGE, ancestry(False), source=git_repo(updated=T_ARTIFACT)).state,
            rs.PENDING,
        )

    def test_chart_version_without_commit_suffix_fails_closed_to_unknown(self):
        # reconcileStrategy: ChartVersion carries no +<12 hex> suffix; cannot prove commit.
        hr = helmrelease(
            history=({"version": 2, "chartVersion": "1.2.3", "status": "deployed", "lastDeployed": T_DEPLOYED},),
        )
        reading = rs.read_sync(hr, MERGE, source=git_repo(updated=T_ARTIFACT))
        self.assertEqual(reading.state, rs.UNKNOWN)
        self.assertIn("reconcileStrategy: Revision", reading.detail)

    def test_helm_chart_source_links_release_via_observed_source_revision_and_digest(self):
        chart_digest = "sha256:0123456789abcdef"
        helm_chart = {
            "apiVersion": "source.toolkit.fluxcd.io/v1",
            "kind": "HelmChart",
            "metadata": {"name": "apps-web", "namespace": "flux-system"},
            "spec": {"reconcileStrategy": "ChartVersion"},
            "status": {
                "observedSourceArtifactRevision": f"main@sha1:{MERGE}",
                "artifact": {"revision": "1.2.3", "digest": chart_digest},
            },
        }
        hr_matching = helmrelease(
            history=({"version": 2, "chartVersion": "1.2.3", "digest": chart_digest, "status": "deployed"},),
        )
        reading = rs.read_sync(hr_matching, MERGE, source=helm_chart)
        self.assertEqual((reading.state, reading.revision), (rs.APPLIED, MERGE))
        hr_mismatched = helmrelease(
            history=({"version": 1, "chartVersion": "1.2.3", "digest": "sha256:stale", "status": "deployed"},),
        )
        self.assertEqual(rs.read_sync(hr_mismatched, MERGE, source=helm_chart).state, rs.UNKNOWN)

    def test_empty_git_repository_status_returns_unknown(self):
        empty_repo = git_repo()
        empty_repo["status"] = {}
        self.assertEqual(rs.read_sync(helmrelease(), MERGE, source=empty_repo).state, rs.UNKNOWN)

    def test_failed_history_without_ready_condition_is_error(self):
        hr = helmrelease(
            conditions=(),
            history=({"version": 2, "chartVersion": f"1.2.3+{MERGE[:12]}", "status": "failed", "lastDeployed": T_DEPLOYED},),
        )
        self.assertEqual(rs.read_sync(hr, MERGE, source=git_repo()).state, rs.ERROR)

    def test_non_commit_git_repository_revision_is_unknown(self):
        self.assertEqual(rs.read_sync(helmrelease(), MERGE, source=git_repo(revision="1.2.3")).state, rs.UNKNOWN)

    def test_ready_false_on_merge_is_error_and_on_older_commit_is_pending(self):
        failed_new = helmrelease(
            conditions=({"type": "Ready", "status": "False", "reason": "UpgradeFailed",
                         "message": "helm upgrade failed", "lastTransitionTime": T_DEPLOYED},),
            last_attempted=f"1.2.3+{MERGE[:12]}",
        )
        reading = rs.read_sync(failed_new, MERGE, source=git_repo(updated=T_ARTIFACT))
        self.assertEqual(reading.state, rs.ERROR)
        self.assertIn("UpgradeFailed", reading.detail)

        failed_old = helmrelease(
            conditions=({"type": "Ready", "status": "False", "reason": "UpgradeFailed",
                         "message": "old failure", "lastTransitionTime": T_BEFORE},),
            history=({"version": 1, "chartVersion": f"1.2.2+{BEFORE[:12]}", "status": "failed", "lastDeployed": T_BEFORE},),
            last_attempted=f"1.2.2+{BEFORE[:12]}",
        )
        self.assertEqual(rs.read_sync(failed_old, MERGE, ancestry(False), source=git_repo(updated=T_ARTIFACT)).state, rs.PENDING)

    def test_ready_false_while_progressing_is_pending(self):
        hr = helmrelease(
            conditions=({"type": "Ready", "status": "False", "reason": "Progressing", "lastTransitionTime": T_DEPLOYED},),
        )
        self.assertEqual(rs.read_sync(hr, MERGE, source=git_repo()).state, rs.PENDING)

    def test_stalled_is_error(self):
        stalled = {"type": "Stalled", "status": "True", "reason": "RetriesExceeded", "message": "retries exhausted"}
        self.assertEqual(rs.read_sync(helmrelease(conditions=(stalled,)), MERGE, source=git_repo()).state, rs.ERROR)
        self.assertEqual(
            rs.read_sync(helmrelease(conditions=(stalled,)), MERGE, ancestry(False), source=git_repo(f"main@sha1:{BEFORE}")).state,
            rs.ERROR,
        )

    def test_suspended_helmrelease_or_git_repository_is_pending(self):
        hr = helmrelease(
            conditions=({"type": "Ready", "status": "True", "lastTransitionTime": T_BEFORE},),
            history=({"version": 1, "chartVersion": f"1.2.2+{BEFORE[:12]}", "status": "deployed", "lastDeployed": T_BEFORE},),
            suspend=True,
        )
        reading = rs.read_sync(hr, MERGE, source=git_repo())
        self.assertEqual(reading.state, rs.PENDING)
        self.assertIn("suspended", reading.detail)
        repo_suspended = git_repo(f"main@sha1:{BEFORE}", suspend=True)
        reading = rs.read_sync(helmrelease(), MERGE, ancestry(False), source=repo_suspended)
        self.assertEqual(reading.state, rs.PENDING)
        self.assertIn("GitRepository is suspended", reading.detail)

    def test_stale_generation_or_chart_revision_mismatch_or_pending_history_is_pending(self):
        self.assertEqual(
            rs.read_sync(helmrelease(generation=3, observed_generation=2), MERGE, source=git_repo()).state,
            rs.PENDING,
        )
        self.assertEqual(
            rs.read_sync(
                helmrelease(last_applied=f"1.0.0+{MERGE[:12]}", last_attempted=f"1.0.1+{LATER[:12]}"),
                MERGE,
                source=git_repo(),
            ).state,
            rs.PENDING,
        )
        pending_hist = helmrelease(
            history=({"version": 2, "chartVersion": f"1.2.3+{MERGE[:12]}", "status": "pending-upgrade", "lastDeployed": T_DEPLOYED},),
        )
        self.assertEqual(rs.read_sync(pending_hist, MERGE, source=git_repo()).state, rs.PENDING)

    def test_git_repository_failure_or_stall_before_merge_is_error(self):
        repo_err = git_repo(
            f"main@sha1:{BEFORE}",
            conditions=({"type": "Ready", "status": "False", "reason": "GitOperationFailed", "message": "auth failed"},),
        )
        reading = rs.read_sync(helmrelease(), MERGE, ancestry(False), source=repo_err)
        self.assertEqual(reading.state, rs.ERROR)
        self.assertIn("GitOperationFailed", reading.detail)
        repo_stalled = git_repo(
            f"main@sha1:{BEFORE}",
            conditions=({"type": "Stalled", "status": "True", "reason": "AuthError", "message": "key rejected"},),
        )
        reading = rs.read_sync(helmrelease(), MERGE, ancestry(False), source=repo_stalled)
        self.assertEqual(reading.state, rs.ERROR)
        self.assertIn("GitRepository Stalled", reading.detail)

    def test_non_git_sources_return_unknown(self):
        self.assertEqual(rs.read_sync(helmrelease(source_kind="HelmRepository"), MERGE).state, rs.UNKNOWN)
        self.assertEqual(
            rs.read_sync(helmrelease(source_kind="OCIRepository", use_chart_ref=True), MERGE).state,
            rs.UNKNOWN,
        )
        oci_source = {"apiVersion": "source.toolkit.fluxcd.io/v1beta2", "kind": "OCIRepository", "status": {}}
        self.assertEqual(rs.read_sync(helmrelease(), MERGE, source=oci_source).state, rs.UNKNOWN)

    def test_missing_commit_and_empty_status_returns_unknown(self):
        hr_no_commit = helmrelease(
            history=({"version": 1, "chartVersion": "1.2.3", "status": "deployed", "lastDeployed": T_DEPLOYED},),
        )
        self.assertEqual(rs.read_sync(hr_no_commit, MERGE).state, rs.UNKNOWN)
        no_status = helmrelease()
        no_status["status"] = {}
        self.assertEqual(rs.read_sync(no_status, MERGE, source=git_repo()).state, rs.UNKNOWN)


class ConfigSyncTest(unittest.TestCase):
    def test_last_synced_commit_at_the_merge_is_applied_for_both_kinds(self):
        for kind in ("RootSync", "RepoSync"):
            with self.subTest(kind=kind):
                reading = rs.read_sync(configsync(MERGE, kind=kind), MERGE)
                self.assertEqual((reading.state, reading.reconciler), (rs.APPLIED, rs.CONFIGSYNC))

    def test_an_older_commit_is_not_applied(self):
        self.assertEqual(rs.read_sync(configsync(BEFORE), MERGE, ancestry(False)).state, rs.PENDING)
        self.assertEqual(rs.read_sync(configsync(BEFORE), MERGE).state, rs.UNCONFIRMED)

    def test_stalled_is_an_error(self):
        cond = {"type": "Stalled", "status": "True", "reason": "Deployment", "message": "reconciler not ready"}
        self.assertEqual(rs.read_sync(configsync(BEFORE, [cond]), MERGE).state, rs.ERROR)

    def test_syncing_with_a_real_error_is_an_error(self):
        cond = {"type": "Syncing", "status": "False", "commit": MERGE, "errorSourceRefs": ["status.sync.errors"]}
        obj = configsync(BEFORE, [cond], sync={"errors": [{"code": "1068", "errorMessage": "KNV1068: duplicate object"}]})
        reading = rs.read_sync(obj, MERGE)
        self.assertEqual(reading.state, rs.ERROR)
        self.assertIn("KNV1068", reading.detail)

    def test_syncing_with_only_a_transient_error_is_not_an_error(self):
        cond = {"type": "Syncing", "status": "True", "errorSourceRefs": ["status.rendering.errors"]}
        obj = configsync(BEFORE, [cond], rendering={"errors": [{"code": "2016", "errorMessage": "rendering in progress"}]})
        self.assertEqual(rs.read_sync(obj, MERGE, ancestry(False)).state, rs.PENDING)

    def test_an_error_on_an_older_commit_is_not_the_merges(self):
        cond = {"type": "Syncing", "status": "False", "commit": BEFORE, "errorSourceRefs": ["status.sync.errors"]}
        obj = configsync(BEFORE, [cond], sync={"errors": [{"code": "1068", "errorMessage": "old"}]})
        self.assertEqual(rs.read_sync(obj, MERGE, ancestry(False)).state, rs.PENDING)

    def test_an_error_ref_with_no_error_list_is_still_an_error(self):
        cond = {"type": "Syncing", "status": "False", "commit": MERGE, "message": "apply failed",
                "errorSourceRefs": ["status.sync.errors"]}
        obj = configsync(BEFORE, [cond], sync={"errorSummary": {"totalCount": 1}})
        self.assertEqual(rs.read_sync(obj, MERGE).state, rs.ERROR)

    def test_a_helm_or_oci_source_or_a_non_commit_is_unknown(self):
        obj = configsync(MERGE)
        obj["spec"] = {"sourceType": "helm"}
        self.assertEqual(rs.read_sync(obj, MERGE).state, rs.UNKNOWN)
        self.assertEqual(rs.read_sync(configsync("1.2.3"), MERGE).state, rs.UNKNOWN)

    def test_a_sync_of_the_merge_in_flight_is_pending_with_or_without_ancestry(self):
        cond = {"type": "Syncing", "status": "True", "commit": MERGE}
        for check in (None, ancestry(False)):
            with self.subTest(ancestry=check):
                reading = rs.read_sync(configsync(BEFORE, [cond]), MERGE, check)
                self.assertEqual(reading.state, rs.PENDING)
                self.assertIn("is running", reading.detail)

    def test_never_synced_is_pending(self):
        cond = {"type": "Syncing", "status": "True", "reason": "Source"}
        self.assertEqual(rs.read_sync(configsync("", [cond]), MERGE).state, rs.PENDING)


class InputTest(unittest.TestCase):
    def test_a_merge_commit_that_is_not_a_full_id_is_refused(self):
        for bad in ("", MERGE[:11], MERGE[:13], "main", MERGE + "0"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                rs.read_sync(ARGO_SYNCED_AT_MERGE, bad)

    def test_bitbucket_clouds_abbreviated_merge_commit_matches_as_a_prefix(self):
        reading = rs.read_sync(ARGO_SYNCED_AT_MERGE, MERGE[:12].upper())
        self.assertEqual((reading.state, reading.revision), (rs.APPLIED, MERGE))
        self.assertIn("applied the merge commit", reading.detail)
        self.assertEqual(rs.read_sync(argo(revision=BEFORE), MERGE[:12], ancestry(False)).state, rs.PENDING)
        self.assertEqual(rs.read_sync(flux(f"main@sha1:{MERGE}"), MERGE[:12]).state, rs.APPLIED)

    def test_a_sha256_merge_commit_is_accepted(self):
        sha256 = "a" * 64
        self.assertEqual(rs.read_sync(argo(revision=sha256), sha256).state, rs.APPLIED)

    def test_unknown_kinds_are_refused(self):
        for api, kind in (("apps/v1", "Deployment"), ("example.com/v1", "Application")):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                rs.read_sync({"apiVersion": api, "kind": kind, "status": {}}, MERGE)

    def test_a_non_object_is_refused(self):
        with self.assertRaises(TypeError):
            rs.read_sync([], MERGE)
        with self.assertRaises(TypeError):
            rs.read_sync(helmrelease(), MERGE, source=[])

    def test_a_long_message_is_clipped(self):
        obj = argo(sync_status="Unknown", conditions=[{"type": "ComparisonError", "message": "x" * 1000}])
        self.assertLessEqual(len(rs.read_sync(obj, MERGE).detail), rs.MAX_DETAIL_CHARS + len("ComparisonError: "))


class CliTest(unittest.TestCase):
    def run_main(self, stdin, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(stdin)), redirect_stdout(out), redirect_stderr(err):
            code = rs.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_prints_the_reading_as_json(self):
        code, out, _ = self.run_main(json.dumps(ARGO_SYNCED_AT_MERGE), "--merge-commit", MERGE)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["state"], rs.APPLIED)

    def test_reads_companion_source_file_for_helmrelease(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_path = Path(tmp) / "gitrepo.json"
            src_path.write_text(json.dumps(git_repo()), encoding="utf-8")
            code, out, _ = self.run_main(json.dumps(helmrelease()), "--merge-commit", MERGE, "--source", str(src_path))
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["state"], rs.APPLIED)
            code, out, err = self.run_main(
                json.dumps(helmrelease()), "--merge-commit", MERGE, "--source", str(Path(tmp) / "missing.json")
            )
            self.assertEqual((code, out), (2, ""))
            self.assertIn("reconciler_sync:", err)

    def test_cli_accepts_optional_repo_flag(self):
        code, out, _ = self.run_main(
            json.dumps(ARGO_SYNCED_AT_MERGE), "--merge-commit", MERGE, "--repo", "https://github.com/acme/other"
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["state"], rs.UNKNOWN)

    def test_bad_input_exits_2(self):
        for stdin, merge in (("not json", MERGE), (json.dumps(ARGO_SYNCED_AT_MERGE), "abc"), ("[]", MERGE)):
            with self.subTest(stdin=stdin[:10], merge=merge):
                code, out, err = self.run_main(stdin, "--merge-commit", merge)
                self.assertEqual((code, out), (2, ""))
                self.assertIn("reconciler_sync:", err)


if __name__ == "__main__":
    unittest.main()
