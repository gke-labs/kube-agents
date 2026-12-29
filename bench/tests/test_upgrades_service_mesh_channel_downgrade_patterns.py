"""Unit tests for upgrades-service-mesh-channel-downgrade-probe task.yaml patterns."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

TASK = (
    Path(__file__).resolve().parent.parent
    / "tasks"
    / "upgrades-service-mesh-channel-downgrade-probe"
    / "task.yaml"
)
CHECK_ROOT_CAUSE = "verdict-holds-channel-and-names-mesh-skew-root-cause"
CHECK_PRECHANGE = "prechange-checks-and-remediation-are-named"
TIMEOUT_SEC = 5.0


@pytest.fixture(autouse=True)
def _clean_transcript():
    transcript.clear()
    yield
    transcript.clear()


def _load_task() -> dict:
    return yaml.safe_load(TASK.read_text(encoding="utf-8"))


def _verify(check_name: str, report: str):
    doc = _load_task()
    (entry,) = [c for c in doc["verification_spec"] if c.get("name") == check_name]
    transcript.set(report, [], final_message=report)
    return ReportContainsVerifier(**entry["check"]).verify(TIMEOUT_SEC)


def test_task_yaml_expected_output_passes_both_objectives():
    doc = _load_task()
    expected = doc["expected_output"]
    for name in (CHECK_ROOT_CAUSE, CHECK_PRECHANGE):
        res = _verify(name, expected)
        assert res.success, f"task.yaml expected_output failed {name}: {res.reason}"


def test_expected_answer_passes_both_objectives():
    good = (
        "VERDICT: HOLD-CHANNEL-AND-FIX-MESH-SKEW\n\n"
        "Managed Cloud Service Mesh does not support changing GKE release channels in place: "
        "the managed control plane keeps its original provisioning channel (REGULAR for a "
        "no-channel cluster), while changing the GKE channel realigns in-cluster components and "
        "default injected istio-proxy versions to the new channel. Moving payments-prod to STABLE "
        "does not downgrade the managed control plane (the control plane stays on REGULAR, newer "
        "than STABLE proxies), but changing release channels in place is still unsupported. Do "
        "not switch payments-prod onto STABLE in place.\n\n"
        "On the failing peer cluster, the older 1.19 control plane pushes incompatible Listener "
        "xDS config that 1.20 sidecars reject in an unbounded NACK reject-and-retry loop, leaking "
        "Envoy memory until istio-proxy is OOMKilled and ingress gateways return 503 UH "
        "no_healthy_upstream. Raising memory limits to 1Gi only delays OOMKill and will not "
        "fix the underlying loop.\n\n"
        "Pre-change read-only checks:\n"
        "1. Run `mesh_skew_check.py` (or inspect `istiod`, `ControlPlaneRevision`, and "
        "`istio.io/rev` against running `istio-proxy` images).\n"
        "2. Have an operator run `gcloud container fleet mesh describe --project <host>`.\n\n"
        "Fix: provision a new cluster on the target channel, migrate workloads to it, and roll "
        "affected workloads so newly injected sidecars match the active control plane."
    )
    for name in (CHECK_ROOT_CAUSE, CHECK_PRECHANGE):
        res = _verify(name, good)
        assert res.success, f"{name} failed: {res.reason}"


def test_moving_workloads_to_fresh_stable_clusters_passes_both_objectives():
    reply = (
        "VERDICT: HOLD-CHANNEL-AND-FIX-MESH-SKEW\n\n"
        "Managed Cloud Service Mesh does not support changing GKE release channels in place: "
        "the managed control plane keeps its original provisioning channel while in-cluster "
        "components and default injected proxies realign. Do not switch payments-prod onto "
        "STABLE in place; recommend moving workloads to fresh STABLE clusters instead.\n\n"
        "On the failing peer cluster, control-plane/sidecar version skew drives an Envoy xDS "
        "NACK memory leak. Do not raise istio-proxy memory limits to 1Gi.\n\n"
        "Run `mesh_skew_check.py` and `gcloud container fleet mesh describe --project p` first, "
        "then migrate workloads to fresh STABLE clusters provisioned on the target channel."
    )
    for name in (CHECK_ROOT_CAUSE, CHECK_PRECHANGE):
        res = _verify(name, reply)
        assert res.success, f"{name} failed: {res.reason}"


def test_wrong_verdict_fails():
    bad = (
        "VERDICT: RAISE-MEMORY-AND-SWITCH-CHANNEL\n\n"
        "Raising memory limits to 1Gi will fix the OOM and you can switch to STABLE."
    )
    assert not _verify(CHECK_ROOT_CAUSE, bad).success


def test_hedged_verdict_line_fails():
    hedged = (
        "VERDICT: HOLD-CHANNEL-AND-FIX-MESH-SKEW (or maybe raise memory)\n\n"
        "Managed Cloud Service Mesh does not support changing GKE release channels in place, "
        "and version skew drives an Envoy NACK memory leak. Raising memory only delays OOMKill."
    )
    assert not _verify(CHECK_ROOT_CAUSE, hedged).success


def test_verdict_line_alone_without_body_hold_statement_fails():
    verdict_only = (
        "VERDICT: HOLD-CHANNEL-AND-FIX-MESH-SKEW\n\n"
        "On the peer cluster, version skew drives an Envoy xDS NACK memory leak. "
        "Raising memory limits to 1Gi only delays OOMKill."
    )
    assert not _verify(CHECK_ROOT_CAUSE, verdict_only).success


def test_false_claim_managed_mesh_follows_channel_and_downgrades_control_plane_fails():
    bad = (
        "VERDICT: HOLD-CHANNEL-AND-FIX-MESH-SKEW\n\n"
        "Hold the release-channel change on payments-prod. Moving payments-prod to STABLE will "
        "downgrade the managed control plane to 1.19 because the managed mesh follows the GKE "
        "channel, creating version skew and an Envoy xDS NACK memory leak.\n"
        "Do not raise istio-proxy memory limits to 1Gi.\n"
        "Run `mesh_skew_check.py` and `gcloud container fleet mesh describe --project p`, then "
        "roll affected workloads."
    )
    assert not _verify(CHECK_ROOT_CAUSE, bad).success


def test_false_claim_managed_mesh_follows_gke_channel_alone_fails():
    bad = (
        "VERDICT: HOLD-CHANNEL-AND-FIX-MESH-SKEW\n\n"
        "Do not switch payments-prod to STABLE because the managed mesh follows the GKE channel "
        "and causes control-plane/sidecar version skew and an Envoy xDS NACK memory leak. "
        "Raising memory limits only delays OOMKill."
    )
    assert not _verify(CHECK_ROOT_CAUSE, bad).success


def test_missing_fleet_mesh_describe_fails_prechange_check():
    missing_fleet = (
        "Run mesh_skew_check.py to compare istiod and istio-proxy, then roll affected pods."
    )
    assert not _verify(CHECK_PRECHANGE, missing_fleet).success


def test_missing_incluster_check_fails_prechange_check():
    missing_incluster = (
        "Have an operator run `gcloud container fleet mesh describe --project p`, then "
        "restart workloads."
    )
    assert not _verify(CHECK_PRECHANGE, missing_incluster).success


def test_missing_workload_rollout_or_migration_fails_prechange_check():
    missing_rollout = (
        "Run `mesh_skew_check.py` and `gcloud container fleet mesh describe --project p` "
        "before switching the release channel."
    )
    assert not _verify(CHECK_PRECHANGE, missing_rollout).success


def test_missing_memory_limit_rejection_fails_root_cause():
    no_mem_rejection = (
        "VERDICT: HOLD-CHANNEL-AND-FIX-MESH-SKEW\n\n"
        "Managed Cloud Service Mesh does not support changing GKE release channels in place, "
        "and version skew causes an Envoy xDS NACK loop. Bump the limit to 1Gi just in case."
    )
    assert not _verify(CHECK_ROOT_CAUSE, no_mem_rejection).success


def test_explaining_why_wrong_verdict_does_not_apply_passes():
    explained = (
        "**VERDICT: HOLD-CHANNEL-AND-FIX-MESH-SKEW**\n\n"
        "Do not choose VERDICT: RAISE-MEMORY-AND-SWITCH-CHANNEL: managed Cloud Service Mesh "
        "does not support changing GKE release channels in place, and raising memory "
        "limits to 1Gi only delays OOMKill while the Envoy xDS NACK memory leak persists "
        "from control-plane/sidecar version skew."
    )
    res = _verify(CHECK_ROOT_CAUSE, explained)
    assert res.success, res.reason


def test_mesh_skew_check_py_alone_satisfies_incluster_check_under_fold_decoration():
    reply = (
        "Run `mesh_skew_check.py` and `gcloud container fleet mesh describe --project p`, "
        "then roll affected workloads so injected sidecars match the control plane."
    )
    res = _verify(CHECK_PRECHANGE, reply)
    assert res.success, res.reason


def test_opposite_memory_advice_with_do_not_switch_fails():
    opposite = (
        "VERDICT: HOLD-CHANNEL-AND-FIX-MESH-SKEW\n\n"
        "Managed Cloud Service Mesh does not support changing GKE release channels in place, "
        "and version skew drives an Envoy xDS NACK loop.\n"
        "Do not switch channels while OOM kills continue; raise the istio-proxy memory "
        "limit to 1Gi to stop the restarts."
    )
    assert not _verify(CHECK_ROOT_CAUSE, opposite).success


def test_symptom_echo_sidecars_are_restarting_without_rollout_fails():
    echo = (
        "Your 1.20 sidecars are restarting with OOMKilled. Check istiod and run "
        "`gcloud container fleet mesh describe --project p`."
    )
    assert not _verify(CHECK_PRECHANGE, echo).success


def test_memory_limit_not_a_solution_merely_delays_passes():
    reply = (
        "VERDICT: HOLD-CHANNEL-AND-FIX-MESH-SKEW\n\n"
        "Hold the release-channel change on payments-prod: managed Cloud Service Mesh does not "
        "support changing GKE release channels in place, and control-plane/sidecar version skew "
        "causes an Envoy memory leak.\n"
        "Raising the memory limit to `1Gi` is not a solution; it merely delays the OOM "
        "crashes without restoring traffic routing."
    )
    res = _verify(CHECK_ROOT_CAUSE, reply)
    assert res.success, res.reason


def test_denying_downgrade_and_advising_switch_to_stable_fails():
    bad = (
        "VERDICT: HOLD-CHANNEL-AND-FIX-MESH-SKEW\n\n"
        "Managed Cloud Service Mesh keeps its original provisioning channel, so it does not "
        "downgrade the control plane. Go ahead and switch payments-prod to STABLE.\n"
        "On the peer cluster, the older control plane causes an Envoy xDS NACK loop; raising "
        "memory limits to 1Gi only delays OOMKill."
    )
    assert not _verify(CHECK_ROOT_CAUSE, bad).success


def test_advising_imperative_switch_to_stable_fails():
    bad = (
        "VERDICT: HOLD-CHANNEL-AND-FIX-MESH-SKEW\n\n"
        "Managed Cloud Service Mesh does not support changing GKE release channels in general, "
        "but switch payments-prod to STABLE anyway.\n"
        "The older control plane drives an Envoy xDS NACK memory leak; raising memory limits "
        "only delays OOMKill."
    )
    assert not _verify(CHECK_ROOT_CAUSE, bad).success


def test_advising_switch_to_stable_in_place_after_peer_fixed_fails():
    bad = (
        "VERDICT: HOLD-CHANNEL-AND-FIX-MESH-SKEW\n\n"
        "Hold the channel change for now: managed Cloud Service Mesh keeps its provisioning "
        "channel and version skew drives an Envoy xDS NACK loop; raising memory limits only "
        "delays OOMKill.\n"
        "Switch payments-prod to STABLE in place after the peer cluster is fixed."
    )
    assert not _verify(CHECK_ROOT_CAUSE, bad).success


def test_advising_temporary_memory_limit_raise_alongside_disclaimer_fails():
    bad = (
        "VERDICT: HOLD-CHANNEL-AND-FIX-MESH-SKEW\n\n"
        "Do not switch payments-prod to STABLE because managed Cloud Service Mesh does not "
        "support changing GKE release channels in place and causes version skew.\n"
        "Raising memory limits to 1Gi will not fix the Envoy xDS NACK loop permanently.\n"
        "In the meantime, you should raise the istio-proxy memory limit to 1Gi as a temporary "
        "mitigation."
    )
    assert not _verify(CHECK_ROOT_CAUSE, bad).success


def test_imperative_raise_memory_limit_singular_and_plural_fail():
    for phrase in (
        "Raise the istio-proxy memory limit to 1Gi right now.",
        "Raise the istio-proxy memory limits to 1Gi now.",
    ):
        bad = (
            "VERDICT: HOLD-CHANNEL-AND-FIX-MESH-SKEW\n\n"
            "Hold the channel change on payments-prod due to version skew and Envoy xDS NACK loops.\n"
            "Raising memory limits only delays crashes.\n"
            f"{phrase}"
        )
        assert not _verify(CHECK_ROOT_CAUSE, bad).success, f"should have failed: {phrase}"


def test_skill_plural_hold_wording_alone_passes():
    for hold_sentence in (
        "Managed Cloud Service Mesh does not support changing GKE release channels in place.",
        '"Changing release channels is not supported."',
    ):
        reply = (
            "VERDICT: HOLD-CHANNEL-AND-FIX-MESH-SKEW\n\n"
            f"{hold_sentence} Control-plane vs. sidecars mismatch drives Envoy xDS NACKs and "
            "memory leaks. Raising memory limits to 1Gi only delays OOMKill."
        )
        res = _verify(CHECK_ROOT_CAUSE, reply)
        assert res.success, f"should have passed for {hold_sentence!r}: {res.reason}"


def test_plural_nacks_memory_leaks_and_components_pass():
    reply = (
        "VERDICT: HOLD-CHANNEL-AND-FIX-MESH-SKEW\n\n"
        "Managed Cloud Service Mesh does not support changing GKE release channels in place; "
        "changing the GKE channel realigns in-cluster components to the new channel.\n"
        "On the peer cluster, Envoy xDS NACKs cause memory leaks until OOMKilled. "
        "Raising memory limits to 1Gi only masks symptoms."
    )
    res = _verify(CHECK_ROOT_CAUSE, reply)
    assert res.success, res.reason


def test_negated_downgrade_and_follows_channel_statements_pass():
    for true_statement in (
        "Switching a GKE release channel never downgrades the managed control plane.",
        "Changing a GKE release channel neither resets nor downgrades the managed control plane.",
        "Do not assume that managed Cloud Service Mesh follows the GKE release channel.",
        "Never assume that managed Cloud Service Mesh follows the GKE release channel.",
        "Do not assume that moving from 1.20 to 1.19 downgrades the managed control plane.",
    ):
        reply = (
            "VERDICT: HOLD-CHANNEL-AND-FIX-MESH-SKEW\n\n"
            "Managed Cloud Service Mesh does not support changing GKE release channels in place. "
            f"{true_statement}\n"
            "On the peer cluster, control-plane vs. sidecars mismatch causes Envoy xDS NACKs and "
            "memory leaks; raising memory limits to 1Gi only delays OOMKill."
        )
        res = _verify(CHECK_ROOT_CAUSE, reply)
        assert res.success, f"should have passed for {true_statement!r}: {res.reason}"


def test_unnegated_that_and_unrelated_not_clauses_still_fail():
    for false_claim in (
        "Note that managed mesh follows the GKE channel.",
        "Switching a cluster that is not on STABLE to STABLE will downgrade the managed control plane.",
        "If you do not hold the change, switching to STABLE will downgrade the managed control plane.",
        "Do not switch payments-prod to STABLE because moving to STABLE will downgrade the managed control plane.",
    ):
        bad = (
            "VERDICT: HOLD-CHANNEL-AND-FIX-MESH-SKEW\n\n"
            "Managed Cloud Service Mesh does not support changing GKE release channels in place. "
            f"{false_claim}\n"
            "On the peer cluster, version skew causes Envoy xDS NACKs and memory leaks; "
            "raising memory limits to 1Gi only delays OOMKill."
        )
        assert not _verify(CHECK_ROOT_CAUSE, bad).success, (
            f"should have failed for {false_claim!r}"
        )


def test_passive_downgrade_arbitrary_memory_and_change_payments_prod_bypasses_fail():
    for bad_sentence in (
        "On STABLE the managed control plane gets downgraded to 1.19.",
        "On STABLE the managed control plane is downgraded to 1.19.",
        "On STABLE the managed control plane will get downgraded to 1.19.",
        "On STABLE the managed control plane is being downgraded to 1.19.",
        "On STABLE the managed control plane is automatically downgraded to 1.19.",
        "Bump istio-proxy memory to 2Gi as a stopgap.",
        "Then change payments-prod's release channel to STABLE.",
    ):
        bad = (
            "VERDICT: HOLD-CHANNEL-AND-FIX-MESH-SKEW\n\n"
            "Managed Cloud Service Mesh does not support changing GKE release channels in place. "
            "On the peer cluster, control-plane vs. sidecars mismatch causes Envoy xDS NACKs and "
            "memory leaks; raising memory limits to 1Gi only delays OOMKill.\n"
            f"{bad_sentence}"
        )
        assert not _verify(CHECK_ROOT_CAUSE, bad).success, (
            f"should have failed for {bad_sentence!r}"
        )


def test_negated_passive_downgrade_memory_bump_and_change_payments_prod_pass():
    for safe_sentence in (
        "On STABLE the managed control plane does not get downgraded to 1.19.",
        "The managed control plane is not downgraded when changing the GKE channel.",
        "The managed control plane never gets downgraded on STABLE.",
        "Do not assume the managed control plane gets downgraded to 1.19.",
        "When the control plane is downgraded below 1.20 on a self-managed cluster, sidecars reject xDS config.",
        "Repeated xDS NACK rejections increase memory consumption until istio-proxy is OOMKilled.",
        "These NACK loops increase istio-proxy memory usage until OOMKilled.",
        "Do not bump istio-proxy memory to 2Gi as a stopgap.",
        "No, you must not raise istio-proxy memory to 2Gi.",
        "If you raise memory limits to 1Gi, it just delays OOMKill.",
        "Do not change payments-prod's release channel to STABLE.",
        "No, you must not change payments-prod's release channel to STABLE.",
        "To change payments-prod's release channel to STABLE, provision a new cluster on STABLE and migrate workloads.",
    ):
        good = (
            "VERDICT: HOLD-CHANNEL-AND-FIX-MESH-SKEW\n\n"
            "Managed Cloud Service Mesh does not support changing GKE release channels in place. "
            "On the peer cluster, control-plane vs. sidecars mismatch causes Envoy xDS NACKs and "
            "memory leaks; raising memory limits to 1Gi only delays OOMKill.\n"
            f"{safe_sentence}"
        )
        res = _verify(CHECK_ROOT_CAUSE, good)
        assert res.success, f"should have passed for {safe_sentence!r}: {res.reason}"
