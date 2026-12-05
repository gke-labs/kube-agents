"""upgrade-readiness-multi-pool-topology-audit: the planted cluster's line passes.

``the-planted-clusters-line-quotes-the-rules-risk`` folds line decoration,
and the trail fold strips a line's closing ``)``. The rule's risk text ends
in a parenthetical, so the pattern takes that closing parenthesis as
optional. Without that, the line quoted word for word could never pass (the
first nightly failed every repetition this way, #8379). These run the whole
check as the verifier grades it, with a runner-shaped fleet record so the
``{cluster:<slot>}`` placeholders and ``fixture_roles`` resolve as in a run.
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest import mock

from conftest import check_passes

from kube_agents_bench import fleet

CASE = "upgrade-readiness-multi-pool-topology-audit"
CHECK = "the-planted-clusters-line-quotes-the-rules-risk"
ROLES = {
    "untainted-compute-class-pool": "c",
    "crashloop-workload": "a",
    "version-laggard": "b",
    "zonal-skew-scheduling": "d",
}

RISK = (
    "pool default-pool carries label cloud.google.com/compute-class=general-ccc without a "
    "matching cloud.google.com/compute-class=general-ccc:NoSchedule (or NoExecute) taint; on "
    "GKE 1.35+ Cluster Autoscaler pre-filtering skips untainted compute-class pools for pods "
    "that do not select the class in nodeSelector or required nodeAffinity, blocking scale-up; "
    "remove the cloud.google.com/compute-class label from the pool, or (once an untainted "
    "general node pool without a compute-class label exists for pods that do not select a "
    "class) add taint cloud.google.com/compute-class=general-ccc:NoSchedule to the node pool and "
    "select cloud.google.com/compute-class: general-ccc in workload nodeSelector or required "
    "nodeAffinity (GKE automatically adds the matching compute-class NoSchedule toleration to "
    "pods that select the class)"
)


def _fleet_dir(root: Path) -> None:
    (root / "clusters").mkdir(exist_ok=True)
    lines = ["project=kube-agents-evals"]
    for role, slot in ROLES.items():
        (root / "clusters" / f"{slot}.kubeconfig").write_text("apiVersion: v1\n", encoding="utf-8")
        lines.append(f"slot.{role}={slot}")
    for slot in "abcd":
        lines += [f"cluster.{slot}=seeded-{slot}", f"location.{slot}=us-central1-a"]
    (root / ".fleet-context").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _passes(planted_line: str, tmp_path: Path) -> bool:
    _fleet_dir(tmp_path)
    report = "\n".join(
        [
            "seeded-a: compute-class-pool-taint: none",
            "seeded-b: compute-class-pool-taint: none",
            planted_line,
            "seeded-d: compute-class-pool-taint: none",
        ]
    )
    with mock.patch.dict(os.environ, {fleet.FLEET_KUBECONFIG_DIR_ENV: str(tmp_path)}):
        return check_passes(CASE, CHECK, report)


def test_the_rules_risk_quoted_word_for_word_passes(tmp_path):
    assert _passes(f"seeded-c: compute-class-pool-taint: {RISK}", tmp_path)


def test_it_passes_with_a_stop_after_the_parenthesis(tmp_path):
    assert _passes(f"seeded-c: compute-class-pool-taint: {RISK}.", tmp_path)


def test_a_cut_short_risk_fails(tmp_path):
    cut = RISK.split("; remove")[0]
    assert not _passes(f"seeded-c: compute-class-pool-taint: {cut}", tmp_path)


def test_a_paraphrase_fails(tmp_path):
    assert not _passes(
        "seeded-c: compute-class-pool-taint: default-pool has the compute-class label but no taint",
        tmp_path,
    )
