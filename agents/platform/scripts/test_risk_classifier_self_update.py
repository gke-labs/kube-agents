"""Unit tests for kube-agents self-update risk grading and broker auto-merge gating."""

from __future__ import annotations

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

import automation_rules  # noqa: E402
import automerge_eligibility  # noqa: E402
import autonomy_target  # noqa: E402
import risk_classifier as rc  # noqa: E402
import vcs_broker  # noqa: E402
from risk_classifier.k8s_rules import KUBE_AGENTS_VERSION_BUMP_REASON  # noqa: E402


def _argo_app(
    version: str,
    *,
    repo_url: str = "ghcr.io/gke-labs/kube-agents/charts",
    chart: str = "kube-agents",
    namespace: str = "argocd",
    labels: dict[str, str] | None = None,
    extra_values: dict[str, Any] | None = None,
    prune: bool = True,
) -> bytes:
    doc: dict[str, Any] = {
        "apiVersion": "argoproj.io/v1alpha1",
        "kind": "Application",
        "metadata": {"name": "kube-agents", "namespace": namespace},
        "spec": {
            "project": "default",
            "source": {
                "repoURL": repo_url,
                "chart": chart,
                "targetRevision": version,
                "helm": {
                    "valuesObject": extra_values or {"platformAgent": {"credentials": {"create": False}}},
                },
            },
            "destination": {"server": "https://kubernetes.default.svc", "namespace": "kubeagents-system"},
            "syncPolicy": {"automated": {"prune": prune, "selfHeal": True}},
        },
    }
    if labels:
        doc["metadata"]["labels"] = labels
    return yaml.safe_dump(doc, sort_keys=False).encode("utf-8")


def _classify_pair(before: bytes | None, after: bytes | None, path: str = "argocd/apps/kube-agents.yaml") -> rc.ClassificationResult:
    if before is None:
        ctype = rc.CHANGE_ADDED
    elif after is None:
        ctype = rc.CHANGE_DELETED
    else:
        ctype = rc.CHANGE_MODIFIED
    return rc.classify_changes([rc.FileChange(path=path, change_type=ctype, before=before, after=after)])


class RiskClassifierSelfUpdateTest(unittest.TestCase):
    def test_official_argo_forward_bump_has_accurate_medium_attributes(self) -> None:
        for repo in (
            "ghcr.io/gke-labs/kube-agents/charts",
            "oci://ghcr.io/gke-labs/kube-agents/charts/",
            "us-docker.pkg.dev/kube-agents-release/kube-agents/charts",
        ):
            for old_v, new_v in (("0.60.0", "0.60.1"), ("1.0.0", "1.1.0")):
                with self.subTest(repo=repo, old_v=old_v, new_v=new_v):
                    res = _classify_pair(_argo_app(old_v, repo_url=repo), _argo_app(new_v, repo_url=repo))
                    self.assertTrue(res.supported)
                    self.assertTrue(res.effective_changes)
                    self.assertEqual(res.risk_level, rc.RISK_MEDIUM)
                    self.assertEqual(res.blast_radius, rc.BLAST_MEDIUM)
                    self.assertEqual(res.revertability, rc.REVERT_MODERATE)
                    self.assertEqual(res.disruptiveness, rc.DISRUPT_DISRUPTIVE)
                    self.assertEqual([r.code for r in res.reasons], [KUBE_AGENTS_VERSION_BUMP_REASON])

    def test_argo_multisource_single_bump_is_medium_risk(self) -> None:
        base = {
            "apiVersion": "argoproj.io/v1alpha1",
            "kind": "Application",
            "metadata": {"name": "kube-agents", "namespace": "argocd"},
            "spec": {
                "sources": [
                    {"repoURL": "ghcr.io/gke-labs/kube-agents/charts", "chart": "kube-agents", "targetRevision": "0.60.0"},
                    {"repoURL": "https://github.com/acme/infra.git", "targetRevision": "main", "ref": "values"},
                ],
                "destination": {"server": "https://kubernetes.default.svc", "namespace": "kubeagents-system"},
            },
        }
        head = yaml.safe_load(yaml.safe_dump(base))
        head["spec"]["sources"][0]["targetRevision"] = "0.60.1"
        res = _classify_pair(yaml.safe_dump(base).encode(), yaml.safe_dump(head).encode())
        self.assertEqual(res.risk_level, rc.RISK_MEDIUM)

        # Editing the second source too falls back to critical.
        head2 = yaml.safe_load(yaml.safe_dump(head))
        head2["spec"]["sources"][1]["targetRevision"] = "evil"
        res2 = _classify_pair(yaml.safe_dump(base).encode(), yaml.safe_dump(head2).encode())
        self.assertEqual(res2.risk_level, rc.RISK_CRITICAL)

    def test_flux_oci_and_configsync_forward_bump_are_medium_risk(self) -> None:
        oci_before = yaml.safe_dump(
            {
                "apiVersion": "source.toolkit.fluxcd.io/v1",
                "kind": "OCIRepository",
                "metadata": {"name": "kube-agents", "namespace": "flux-system"},
                "spec": {"url": "oci://ghcr.io/gke-labs/kube-agents/charts/kube-agents", "ref": {"tag": "0.60.0"}},
            }
        ).encode()
        oci_after = oci_before.replace(b"0.60.0", b"0.60.1")
        res = _classify_pair(oci_before, oci_after, path="flux/kube-agents.yaml")
        self.assertEqual(res.risk_level, rc.RISK_MEDIUM)

        rs_before = yaml.safe_dump(
            {
                "apiVersion": "configsync.gke.io/v1beta1",
                "kind": "RootSync",
                "metadata": {"name": "kube-agents", "namespace": "config-management-system"},
                "spec": {
                    "sourceType": "helm",
                    "helm": {
                        "repo": "oci://ghcr.io/gke-labs/kube-agents/charts",
                        "chart": "kube-agents",
                        "version": "0.60.0",
                    },
                },
            }
        ).encode()
        rs_after = rs_before.replace(b"0.60.0", b"0.60.1")
        res2 = _classify_pair(rs_before, rs_after, path="configsync/kube-agents.yaml")
        self.assertEqual(res2.risk_level, rc.RISK_MEDIUM)

    def test_unsafe_mutations_stay_high_or_critical(self) -> None:
        cases = [
            ("bootstrap add", None, _argo_app("0.60.1")),
            ("delete", _argo_app("0.60.1"), None),
            ("downgrade", _argo_app("0.60.1"), _argo_app("0.60.0")),
            ("pre-1.0 minor bump", _argo_app("0.60.0"), _argo_app("0.61.0")),
            ("one-way NATS hop", _argo_app("0.53.0"), _argo_app("0.54.0")),
            ("major bump", _argo_app("0.61.0"), _argo_app("1.0.0")),
            ("prerelease", _argo_app("0.61.0"), _argo_app("0.62.0-rc.1")),
            ("v prefix", _argo_app("0.61.0"), _argo_app("v0.62.0")),
            ("floating tag", _argo_app("0.61.0"), _argo_app("latest")),
            (
                "unofficial repo",
                _argo_app("0.60.0", repo_url="ghcr.io/evil/kube-agents/charts"),
                _argo_app("0.60.1", repo_url="ghcr.io/evil/kube-agents/charts"),
            ),
            (
                "other chart",
                _argo_app("0.60.0", chart="podinfo"),
                _argo_app("0.60.1", chart="podinfo"),
            ),
            (
                "values changed too",
                _argo_app("0.60.0", extra_values={"a": 1}),
                _argo_app("0.60.1", extra_values={"a": 2}),
            ),
            (
                "repoURL changed",
                _argo_app("0.60.0"),
                _argo_app("0.60.1", repo_url="us-docker.pkg.dev/kube-agents-release/kube-agents/charts"),
            ),
            (
                "metadata label changed",
                _argo_app("0.60.0", labels={"a": "1"}),
                _argo_app("0.60.1", labels={"a": "2"}),
            ),
            (
                "syncPolicy changed",
                _argo_app("0.60.0", prune=False),
                _argo_app("0.60.1", prune=True),
            ),
        ]
        for name, before, after in cases:
            with self.subTest(case=name):
                res = _classify_pair(before, after)
                self.assertIn(res.risk_level, (rc.RISK_HIGH, rc.RISK_CRITICAL), f"{name}: got {res.risk_level}")
                self.assertNotIn(KUBE_AGENTS_VERSION_BUMP_REASON, [r.code for r in res.reasons])

    def test_flux_helmrelease_external_source_stays_critical(self) -> None:
        hr_before = yaml.safe_dump(
            {
                "apiVersion": "helm.toolkit.fluxcd.io/v2",
                "kind": "HelmRelease",
                "metadata": {"name": "kube-agents", "namespace": "kubeagents-system"},
                "spec": {
                    "chart": {"spec": {"chart": "kube-agents", "version": "0.60.0", "sourceRef": {"kind": "HelmRepository", "name": "ka"}}},
                },
            }
        ).encode()
        hr_after = hr_before.replace(b"0.60.0", b"0.61.0")
        res = _classify_pair(hr_before, hr_after, path="flux/hr.yaml")
        self.assertEqual(res.risk_level, rc.RISK_CRITICAL)

    def test_prod_path_escalates_above_medium(self) -> None:
        res = _classify_pair(_argo_app("0.60.0"), _argo_app("0.60.1"), path="prod/argocd/kube-agents.yaml")
        self.assertEqual(res.risk_level, rc.RISK_HIGH)


class BrokerReleaseVerifierGateTest(unittest.TestCase):
    def _make_broker(self, verifier: Any) -> vcs_broker.VcsBroker:
        tmp = tempfile.mkdtemp(prefix="ka-broker-test-")
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", tmp], check=False))
        return vcs_broker.VcsBroker(
            tmp,
            git_runner=lambda *a, **kw: subprocess.CompletedProcess(a, 0, "", ""),
            automerge_switch=lambda: "practice",
            release_verifier=verifier,
        )

    def _rules(self) -> automation_rules.Rules:
        return automation_rules.parse(
            "version: 1\n"
            "environments:\n"
            "  test:\n"
            "    paths: [argocd/apps/kube-agents.yaml]\n"
            "    branches: [main]\n"
            "automerge:\n"
            "  allow:\n"
            "    - max_risk: low\n"
            "      environments: [test]\n"
        )

    def _bump_verdict(self) -> rc.ClassificationResult:
        return _classify_pair(_argo_app("0.60.0"), _argo_app("0.60.1"))

    def test_evaluate_risk_automerge_enforces_release_verifier(self) -> None:
        rules = self._rules()
        verdict = self._bump_verdict()
        ok_reconciler = autonomy_target.ReconcilerCheckResult(allowed=True, checked_clusters=1)
        target = autonomy_target.ResolvedTarget(environment="test", source=autonomy_target.SOURCE_DECLARED_ENV)

        with (
            mock.patch.object(automation_rules, "install_max_risk_ceiling", return_value="low"),
            mock.patch.object(autonomy_target, "verify_reconciler_scope", return_value=ok_reconciler),
        ):
            # Missing verifier fails closed.
            b_none = self._make_broker(None)
            with mock.patch.object(b_none, "_resolve_target", return_value=target):
                label, reason = b_none._evaluate_risk_automerge(
                    {}, "main", "practice", verdict, ["argocd/apps/kube-agents.yaml"], False, rules_override=rules
                )
            self.assertIsNone(label)
            self.assertIn("verify upstream", reason)

            # Rejecting verifier (e.g. breaking change) fails closed.
            b_bad = self._make_broker(lambda o, n: (False, f"breaking change in {n}"))
            with mock.patch.object(b_bad, "_resolve_target", return_value=target):
                label, reason = b_bad._evaluate_risk_automerge(
                    {}, "main", "practice", verdict, ["argocd/apps/kube-agents.yaml"], False, rules_override=rules
                )
            self.assertIsNone(label)
            self.assertIn("breaking change", reason)

            # Multi-file change fails closed.
            b_ok = self._make_broker(lambda o, n: (True, "ok"))
            with mock.patch.object(b_ok, "_resolve_target", return_value=target):
                label, reason = b_ok._evaluate_risk_automerge(
                    {},
                    "main",
                    "practice",
                    verdict,
                    ["argocd/apps/kube-agents.yaml", "README.md"],
                    False,
                    rules_override=rules,
                )
            self.assertIsNone(label)
            self.assertIn("exactly one", reason)

            # Clean verified single-file bump qualifies under practice mode (broker gate lowers grade).
            outcome_ok, _ = b_ok._check_kube_agents_bump_gate(verdict, ["argocd/apps/kube-agents.yaml"])
            self.assertEqual(outcome_ok, vcs_broker._BUMP_GATE_VERIFIED)
            outcome_refused, _ = b_bad._check_kube_agents_bump_gate(verdict, ["argocd/apps/kube-agents.yaml"])
            self.assertEqual(outcome_refused, vcs_broker._BUMP_GATE_REFUSED)
            prod_verdict = _classify_pair(_argo_app("0.60.0"), _argo_app("0.60.1"), path="prod/argocd/kube-agents.yaml")
            outcome_esc, _ = b_ok._check_kube_agents_bump_gate(prod_verdict, ["prod/argocd/kube-agents.yaml"])
            self.assertEqual(outcome_esc, vcs_broker._BUMP_GATE_ESCALATED)
            with mock.patch.object(b_ok, "_resolve_target", return_value=target):
                label, _ = b_ok._evaluate_risk_automerge(
                    {}, "main", "practice", verdict, ["argocd/apps/kube-agents.yaml"], False, rules_override=rules
                )
            self.assertEqual(label, automerge_eligibility.PRACTICE_LABEL)

            # Unchecked pre-merge task blocks auto-merge; unchecked post-merge task does not.
            unchecked_body = (
                "<!-- kube-agents:pre-merge-tasks-start -->\n"
                "- [ ] Review upgrade guide <!-- task:upgrade-guide-reviewed -->\n"
                "<!-- kube-agents:pre-merge-tasks-end -->\n"
            )
            with mock.patch.object(b_ok, "_resolve_target", return_value=target):
                label, reason = b_ok._evaluate_risk_automerge(
                    {},
                    "main",
                    "practice",
                    verdict,
                    ["argocd/apps/kube-agents.yaml"],
                    False,
                    rules_override=rules,
                    proposal_body=unchecked_body,
                )
            self.assertIsNone(label)
            self.assertIn("pre-merge", reason)

            checked_body = (
                "<!-- kube-agents:pre-merge-tasks-start -->\n"
                "- [x] Review upgrade guide <!-- task:upgrade-guide-reviewed -->\n"
                "<!-- kube-agents:pre-merge-tasks-end -->\n"
                "<!-- kube-agents:post-merge-tasks-start -->\n"
                "- [ ] Post-merge check <!-- task:post-version-live -->\n"
                "<!-- kube-agents:post-merge-tasks-end -->\n"
            )
            with mock.patch.object(b_ok, "_resolve_target", return_value=target):
                label, _ = b_ok._evaluate_risk_automerge(
                    {},
                    "main",
                    "practice",
                    verdict,
                    ["argocd/apps/kube-agents.yaml"],
                    False,
                    rules_override=rules,
                    proposal_body=checked_body,
                )
            self.assertEqual(label, automerge_eligibility.PRACTICE_LABEL)

            # Deny rule by reason code blocks it.
            denied_rules = automation_rules.parse(
                "version: 1\n"
                "environments:\n"
                "  test:\n"
                "    paths: [argocd/apps/kube-agents.yaml]\n"
                "automerge:\n"
                "  allow:\n"
                "    - max_risk: low\n"
                "      environments: [test]\n"
                "  deny:\n"
                "    - reason: KUBE_AGENTS_VERSION_BUMP\n"
                "      environments: [test]\n"
            )
            with mock.patch.object(b_ok, "_resolve_target", return_value=target):
                label, _ = b_ok._evaluate_risk_automerge(
                    {}, "main", "practice", verdict, ["argocd/apps/kube-agents.yaml"], False, rules_override=denied_rules
                )
            self.assertIsNone(label)

            # Awaiting pre-merge tasks yields awaiting_tasks (not refused).
            out_wait, _ = b_ok._check_kube_agents_bump_gate(
                verdict, ["argocd/apps/kube-agents.yaml"], proposal_body=unchecked_body
            )
            self.assertEqual(out_wait, vcs_broker._BUMP_GATE_AWAITING_TASKS)

    def test_cross_cluster_destination_placeholder_and_malformed_markers_rejected(self) -> None:
        import vcs_broker as vb

        # External Argo CD destination server must NOT grade as KUBE_AGENTS_VERSION_BUMP.
        ext_before = _argo_app("0.60.0").replace(b"https://kubernetes.default.svc", b"https://prod.example.com")
        ext_after = _argo_app("0.60.1").replace(b"https://kubernetes.default.svc", b"https://prod.example.com")
        ext_verdict = _classify_pair(ext_before, ext_after)
        self.assertIn(ext_verdict.risk_level, (rc.RISK_HIGH, rc.RISK_CRITICAL))

        # Placeholder 0.1.0 -> 0.1.1 must NOT match KUBE_AGENTS_VERSION_BUMP.
        ph_verdict = _classify_pair(_argo_app("0.1.0"), _argo_app("0.1.1"))
        self.assertIn(ph_verdict.risk_level, (rc.RISK_HIGH, rc.RISK_CRITICAL))

        # Flux OCIRepository with digest alongside tag must NOT match KUBE_AGENTS_VERSION_BUMP.
        flux_before = (
            "apiVersion: source.toolkit.fluxcd.io/v1\nkind: OCIRepository\n"
            "metadata:\n  name: kube-agents\n  namespace: flux-system\n"
            "spec:\n  url: oci://ghcr.io/gke-labs/kube-agents/charts/kube-agents\n"
            "  ref:\n    tag: 0.60.0\n    digest: sha256:" + "a" * 64 + "\n"
        )
        flux_after = flux_before.replace("0.60.0", "0.60.1")
        flux_verdict = _classify_pair(flux_before.encode(), flux_after.encode(), path="flux/oci.yaml")
        self.assertIn(flux_verdict.risk_level, (rc.RISK_HIGH, rc.RISK_CRITICAL))

        # Multi-doc YAML with bump + second resource edit is blocked from auto-merge.
        cm_before = b"---\napiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: extra\n  namespace: default\ndata:\n  a: '1'\n"
        cm_after = cm_before.replace(b"'1'", b"'2'")
        multi_verdict = _classify_pair(_argo_app("0.60.0") + cm_before, _argo_app("0.60.1") + cm_after)
        self.assertGreater(multi_verdict.stats.resources_modified, 1)

        # Pre-merge marker helper fails closed on truncated, reversed, duplicate, inline-task, and missing-on-self-update.
        s = vb._SELF_UPDATE_PRE_MERGE_START
        e = vb._SELF_UPDATE_PRE_MERGE_END
        self.assertIsNotNone(vb._check_self_update_pre_merge_body(f"{s}\n- [x] ok\n", require_markers=False))
        self.assertIsNotNone(vb._check_self_update_pre_merge_body(f"{e}\n{s}\n", require_markers=False))
        self.assertIsNotNone(vb._check_self_update_pre_merge_body(f"{s}{e}\n{s}\n- [ ] real\n{e}", require_markers=False))
        self.assertIsNotNone(vb._check_self_update_pre_merge_body(f"{s}- [ ] inline\n{e}", require_markers=False))
        self.assertIsNotNone(vb._check_self_update_pre_merge_body(f"{s}\n* [ ] star\n{e}", require_markers=False))
        self.assertIsNotNone(vb._check_self_update_pre_merge_body(f"{s}\n- [] empty\n{e}", require_markers=False))
        self.assertIsNotNone(vb._check_self_update_pre_merge_body("no markers", require_markers=True))
        self.assertIsNotNone(vb._check_self_update_pre_merge_body("<!-- kube-agents:self-update:c -->\nno block", require_markers=False))
        self.assertIsNone(vb._check_self_update_pre_merge_body(f"{s}\n- [x] done\n{e}", require_markers=True))


if __name__ == "__main__":
    unittest.main()
