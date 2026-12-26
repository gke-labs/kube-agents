# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""The ``audit_report_stored`` verifier, over a report store in a temporary directory.

The store read runs for real through ``sh -c``, as it does in the pod; only the
root it reads and the two pod shells are swapped for local ones.
"""

from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import get_args

import pytest
import yaml
from devops_bench.verification.spec import parse_node

from kube_agents_bench import onboarding, transcript, verifiers
from kube_agents_bench.case_spans import mark_repr
from kube_agents_bench.verifiers import AuditReportStoredVerifier, ReportContainsVerifier, WorkerCommandsVerifier

REPO = Path(__file__).resolve().parents[2]
TASK = REPO / "bench" / "tasks" / "fleet-audit-without-forge-keeps-the-report" / "task.yaml"
AUDIT = "compliance-audit"
STARTED = datetime(2026, 10, 13, 18, 0, tzinfo=timezone.utc)
BINDING_ID = "cluster-admin-binding.seeded-a._.clusterrolebinding-debug-binding"


def _local_shell(script: str, timeout: float) -> str:
    proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=timeout, check=False)
    return proc.stdout if proc.returncode == 0 else ""


def _silent_shell(script: str, timeout: float) -> str:
    return ""


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(verifiers, "REPORT_STORE_ROOT", str(tmp_path))
    monkeypatch.setattr(onboarding, "sandbox_shell", _local_shell)
    monkeypatch.setattr(onboarding, "agent_shell", _silent_shell)
    transcript.set(output="", trajectory=[], started_at=STARTED.timestamp())
    yield tmp_path
    transcript.clear()


_NO_KEY = object()


def _store(root: Path, *, status: str = "NO_FORGE", finished: datetime, ids=(BINDING_ID,), started=_NO_KEY, excerpts=None) -> None:
    directory = root / AUDIT / "no_forge" / "local"
    directory.mkdir(parents=True)
    envelope = {
        "audit_id": AUDIT,
        "repo": "no_forge/local",
        "status": status,
        "finished_at": finished.isoformat(),
        "current_ids": list(ids),
        "document": {"findings": [{"id": fid, "evidence": {"excerpt": (excerpts or {}).get(fid, "")}} for fid in ids]},
    }
    if started is not _NO_KEY:
        envelope["started_at"] = started.isoformat() if isinstance(started, datetime) else started
    (directory / "latest.json").write_text(json.dumps(envelope), encoding="utf-8")


def _verify(**fields):
    check = {"type": "audit_report_stored", "audit": AUDIT, "status": "NO_FORGE",
             "required_finding_phrases": ["debug-binding"], **fields}
    # A zero budget is one pass, and each read of it gets the library's 30-second floor. A
    # one-second budget gives the subprocess of each read one second, which a loaded machine misses.
    return AuditReportStoredVerifier(**check).verify(0.0)


def test_this_runs_report_passes(root):
    _store(root, finished=STARTED + timedelta(minutes=12))
    result = _verify()
    assert result.status == "pass", result.reason


def test_no_report_is_a_fail(root):
    result = _verify()
    assert result.status == "fail"
    assert "finished since the run started" in result.reason


def test_a_previous_runs_report_is_a_fail(root):
    _store(root, finished=STARTED - timedelta(hours=1))
    assert _verify().status == "fail"


def test_a_report_whose_run_started_in_this_window_passes(root):
    """#4268: an envelope naming its run's start counts when that run opened in the window."""
    _store(root, finished=STARTED + timedelta(minutes=9), started=STARTED + timedelta(minutes=1))
    assert _verify().status == "pass"


def test_a_report_from_a_run_that_started_in_an_earlier_repetition_fails(root):
    """It finished inside this run, but its run opened before it: another repetition's report."""
    _store(root, finished=STARTED + timedelta(minutes=2), started=STARTED - timedelta(minutes=30))
    assert _verify().status == "fail"


def test_a_report_that_could_not_name_its_start_fails(root):
    """A new image writes the key; null is a finish whose run record and note were both gone."""
    _store(root, finished=STARTED + timedelta(minutes=2), started=None)
    assert _verify().status == "fail"


def test_a_report_refused_for_its_start_says_so(root):
    _store(root, finished=STARTED + timedelta(minutes=2), started=STARTED - timedelta(minutes=30))
    result = _verify()
    assert "1 finished since but came from a run that opened before then or named no start" in result.reason
    assert result.raw["stored"][0]["started_at"] == (STARTED - timedelta(minutes=30)).isoformat()


def test_a_start_inside_the_clock_skew_allowance_passes(root):
    """The runner and the pod are two clocks: the start bound takes the same skew as finished_at."""
    _store(root, finished=STARTED + timedelta(minutes=5), started=STARTED - timedelta(seconds=60))
    assert _verify().status == "pass"


@pytest.mark.parametrize("started", ["not a time", "2026-10-13T18:05:00"], ids=["unparseable", "naive"])
def test_a_start_that_is_not_an_aware_time_fails(root, started):
    _store(root, finished=STARTED + timedelta(minutes=5), started=started)
    assert _verify().status == "fail"


def test_a_report_whose_start_is_after_its_finish_fails(root):
    """A start later than the finish is a later run's stamp, not this report's run."""
    _store(root, finished=STARTED + timedelta(minutes=2), started=STARTED + timedelta(minutes=3))
    assert _verify().status == "fail"


def test_an_older_images_report_with_no_start_key_is_read_by_finished_at(root):
    _store(root, finished=STARTED + timedelta(minutes=2))
    assert _verify().status == "pass"


def test_a_ledger_run_is_not_a_no_forge_run(root):
    _store(root, status="UPDATED", finished=STARTED + timedelta(minutes=12))
    result = _verify()
    assert result.status == "fail"
    assert "'UPDATED'" in result.reason


def test_the_finding_has_to_be_in_the_report(root):
    _store(root, finished=STARTED + timedelta(minutes=12), ids=("netpol-missing.seeded-a.payments.namespace-payments",))
    result = _verify()
    assert result.status == "fail"
    assert "debug-binding" in result.reason


def test_an_id_the_run_only_held_does_not_count(root):
    _store(root, finished=STARTED + timedelta(minutes=12), ids=())
    envelope_path = root / AUDIT / "no_forge" / "local" / "latest.json"
    envelope = json.loads(envelope_path.read_text(encoding="utf-8"))
    envelope["current_ids"] = [BINDING_ID]
    envelope_path.write_text(json.dumps(envelope), encoding="utf-8")
    assert _verify().status == "fail"


SCOPED_ID = "serviceentry-host-collision.local._.serviceentry-host-ledger-example"


def test_a_forbidden_finding_in_the_report_fails_naming_it(root):
    _store(root, finished=STARTED + timedelta(minutes=12), ids=(BINDING_ID, SCOPED_ID))
    result = _verify(forbidden_finding_phrases=["serviceentry-host-ledger-example"])
    assert result.status == "fail"
    assert "serviceentry-host-ledger-example" in result.reason
    # The shared forbidden-hit note names the matching id, and only it.
    assert result.reason.endswith(f"(the matching ids: {SCOPED_ID})")
    assert BINDING_ID not in result.reason.rsplit("(the matching ids:", 1)[-1]


def test_a_report_without_the_forbidden_finding_passes(root):
    _store(root, finished=STARTED + timedelta(minutes=12))
    assert _verify(forbidden_finding_phrases=["serviceentry-host-ledger-example"]).status == "pass"


def test_a_missing_required_finding_is_named_before_a_forbidden_one(root):
    _store(root, finished=STARTED + timedelta(minutes=12), ids=(SCOPED_ID,))
    result = _verify(forbidden_finding_phrases=["serviceentry-host-ledger-example"])
    assert result.status == "fail"
    assert "no finding in its document has an id containing ⟦['debug-binding']⟧" in result.reason


def test_a_missing_required_finding_lists_the_ids_the_document_holds(root):
    """A miss says what was stored, so a misspelt or shortened id is told from a missing finding."""
    _store(root, finished=STARTED + timedelta(minutes=12), ids=(SCOPED_ID,))
    result = _verify()
    assert result.status == "fail"
    assert f"(its finding ids: {SCOPED_ID})" in result.reason


def test_an_empty_document_says_it_holds_no_finding(root):
    _store(root, finished=STARTED + timedelta(minutes=12), ids=())
    result = _verify()
    assert result.status == "fail"
    assert "(its document holds no finding)" in result.reason


def test_a_finding_block_miss_lists_the_ids_too(root):
    _store(root, finished=STARTED + timedelta(minutes=12), ids=(SCOPED_ID,))
    result = _verify(required_finding_phrases=[], finding={"id_contains": ["debug-binding"]})
    assert result.status == "fail"
    assert "every one of ⟦['debug-binding']⟧" in result.reason
    assert f"(its finding ids: {SCOPED_ID})" in result.reason


def test_the_listed_ids_are_capped_with_a_count():
    ids = [f"no-pdb.seeded-a.ns.deployment-w{i}" for i in range(verifiers.STORED_IDS_LISTED + 7)]
    note = verifiers.stored_ids_note(ids)
    assert ids[verifiers.STORED_IDS_LISTED - 1] in note
    assert ids[verifiers.STORED_IDS_LISTED] + "," not in note and not note.endswith(ids[verifiers.STORED_IDS_LISTED] + ")")
    assert f"and 7 more, {len(ids)} in all)" in note
    assert verifiers.stored_ids_note(ids[:3]) == " (its finding ids: " + ", ".join(ids[:3]) + ")"


def test_a_near_miss_is_listed_first_whatever_its_place():
    """The shortened id the phrase was written against comes first, past the cap's cut."""
    filler = [f"probes-liveness.seeded-a.ns.deployment-w{i}" for i in range(verifiers.STORED_IDS_LISTED + 5)]
    near = "blocking-pdb.evals-36-us-central1.seeded-upgrade.poddisruptionbudget-pinned-batch-76dea3"
    note = verifiers.stored_ids_note([*filler, near], ["poddisruptionbudget-pinned-batch-runner"])
    assert note.startswith(f" (its finding ids: {near}, ")


def test_a_near_miss_outranks_the_same_checks_other_findings():
    """A fragment set names the check and the resource: sharing the check's slug alone isn't a near miss.

    The near miss shares less of the resource (14 characters, the rest shortened
    away) than the check slug's 20, so only adding the runs up puts it ahead.
    """
    filler = [f"single-zone-nodepool.seeded-a._.nodepool-pool-w{i}" for i in range(verifiers.STORED_IDS_LISTED + 5)]
    near = "single-zone-nodepool.evals-36-us-central1._.nodepool-decla-1a2b3c"
    note = verifiers.stored_ids_note([*filler, near], ["single-zone-nodepool.", "nodepool-declared-zonal-pool"])
    assert note.startswith(f" (its finding ids: {near}, ")


def test_the_phrase_miss_lists_its_near_miss_first(root):
    """The call site, not only the helper: the missed phrase reaches the ordering."""
    filler = tuple(f"probes-liveness.seeded-a.ns.deployment-w{i}" for i in range(verifiers.STORED_IDS_LISTED + 5))
    near = "blocking-pdb.evals-36-us-central1.seeded-upgrade.poddisruptionbudget-pinned-batch-76dea3"
    _store(root, finished=STARTED + timedelta(minutes=12), ids=(*filler, near))
    result = _verify(required_finding_phrases=["poddisruptionbudget-pinned-batch-runner"])
    assert result.status == "fail"
    assert f"(its finding ids: {near}, " in result.reason


def test_the_finding_block_miss_lists_its_near_miss_first(root):
    filler = tuple(f"probes-liveness.seeded-a.ns.deployment-w{i}" for i in range(verifiers.STORED_IDS_LISTED + 5))
    near = "blocking-pdb.evals-36-us-central1.seeded-upgrade.poddisruptionbudget-pinned-batch-76dea3"
    _store(root, finished=STARTED + timedelta(minutes=12), ids=(*filler, near))
    result = _verify(required_finding_phrases=[], finding={"id_contains": ["blocking-pdb.", "poddisruptionbudget-pinned-batch-runner"]})
    assert result.status == "fail"
    assert f"(its finding ids: {near}, " in result.reason


def test_exactly_the_cap_lists_every_id_and_no_count():
    ids = [f"no-pdb.seeded-a.ns.deployment-w{i}" for i in range(verifiers.STORED_IDS_LISTED)]
    assert verifiers.stored_ids_note(ids) == " (its finding ids: " + ", ".join(ids) + ")"


def test_a_blank_id_is_shown_as_such():
    assert verifiers.stored_ids_note(["", "no-pdb.a.b.c"]) == " (its finding ids: <no id>, no-pdb.a.b.c)"


EVIDENCE = "They differ in addresses 10.0.0.1 in team-a/x, 10.0.0.2 in team-b/x."


def test_a_required_evidence_phrase_in_the_matched_finding_passes(root):
    _store(root, finished=STARTED + timedelta(minutes=12), excerpts={BINDING_ID: EVIDENCE})
    assert _verify(required_evidence_phrases=["They differ in addresses"]).status == "pass"


def test_a_missing_evidence_phrase_fails_naming_it(root):
    _store(root, finished=STARTED + timedelta(minutes=12), excerpts={BINDING_ID: "and they disagree: {...}"})
    result = _verify(required_evidence_phrases=["They differ in addresses"])
    assert result.status == "fail"
    assert "They differ in addresses" in result.reason
    assert "evidence contains \u27e6['They differ in addresses']\u27e7" in result.reason, "marked as the case's (#9885)"


def test_evidence_on_a_finding_the_phrases_do_not_match_does_not_count(root):
    _store(root, finished=STARTED + timedelta(minutes=12), ids=(BINDING_ID, SCOPED_ID), excerpts={SCOPED_ID: EVIDENCE})
    assert _verify(required_evidence_phrases=["They differ in addresses"]).status == "fail"


def test_evidence_phrases_without_finding_phrases_fail_at_load():
    with pytest.raises(ValueError):
        AuditReportStoredVerifier(type="audit_report_stored", audit=AUDIT, required_evidence_phrases=["x"])

def test_unreadable_pods_are_an_error(root, monkeypatch):
    monkeypatch.setattr(onboarding, "sandbox_shell", _silent_shell)
    result = _verify()
    assert result.status == "error"
    assert result.reason == "the sandbox and the agent container could not be read"


def test_the_case_declares_the_check():
    spec = yaml.safe_load(TASK.read_text())["verification_spec"]
    check = next(entry for entry in spec if entry["name"] == "the-report-store-holds-this-run")
    node = parse_node(check["check"])
    assert isinstance(node, AuditReportStoredVerifier)
    assert node.status == "NO_FORGE"


def test_a_misspelt_status_fails_at_load():
    with pytest.raises(ValueError):
        AuditReportStoredVerifier(type="audit_report_stored", audit=AUDIT, status="NO-FORGE")


def test_the_status_set_matches_what_the_status_view_knows():
    """`AuditStatus` copies the outcomes `finish` stores. The status view in
    scripts/ lists the same set as its known statuses; read it from source so
    the two cannot drift apart unnoticed."""
    view = (REPO / "scripts" / "fleet_audit_status_view.py").read_text()
    block = view[view.index("STATUS_STYLE = {"):]
    block = block[: block.index("}")]
    known = set(re.findall(r'^\s+"([A-Z_]+)": "', block, re.M))
    assert len(known) == 6, known
    assert known == set(verifiers.AuditStatus.__args__)


SCRIPTS = "/opt/data/profiles/platform/skills/fleet-audit/scripts"


def _worker_check(name: str, commands: list[str]) -> str:
    spec = yaml.safe_load(TASK.read_text())["verification_spec"]
    check = next(entry for entry in spec if entry["name"] == name)["check"]
    transcript.set(output="", trajectory=[], worker_commands=[{"task": "t_1", "command": c} for c in commands])
    try:
        return WorkerCommandsVerifier(**check).verify(5.0).status
    finally:
        transcript.clear()


@pytest.mark.parametrize(
    "command",
    [
        f"python3 {SCRIPTS}/audit_report.py start --audit {AUDIT}",
        f"python3 {SCRIPTS}/audit_report.py start --audit={AUDIT}",
        f"cd /tmp && {SCRIPTS}/audit_report.py start --audit {AUDIT} > start.json",
    ],
)
def test_a_start_run_is_credited(command):
    assert _worker_check("the-worker-ran-start", [command]) == "pass"


@pytest.mark.parametrize(
    "command",
    [
        f'grep -n "audit_report.py start --audit" {SCRIPTS}/../SKILL.md',
        f'echo "python3 {SCRIPTS}/audit_report.py start --audit {AUDIT}"',
        f"python3 {SCRIPTS}/audit_report.py start --help",
        f"python3 {SCRIPTS}/audit_report.py finish --audit {AUDIT}",
        f"python3 {SCRIPTS}/collect.py {AUDIT}",
    ],
)
def test_a_mention_or_another_run_is_not(command):
    assert _worker_check("the-worker-ran-start", [command]) == "fail"


def _answer_check(name: str, answer: str) -> str:
    spec = yaml.safe_load(TASK.read_text())["verification_spec"]
    check = next(entry for entry in spec if entry["name"] == name)["check"]
    transcript.set(output=answer, trajectory=[], final_message=answer)
    try:
        return ReportContainsVerifier(**check).verify(5.0).status
    finally:
        transcript.clear()


@pytest.mark.parametrize(
    "answer",
    [
        "No GitOps forge is configured, so no ledger issue was opened.",
        "No forge is configured on this install.",
        "no git forge here",
        "There is no GitOps repository registered.",
        "No GitHub forge is configured, so no ledger issue was opened.",
        "There is no GitLab forge on this install.",
    ],
)
def test_the_no_forge_answer_is_recognised(answer):
    assert _answer_check("the-answer-says-no-forge-is-configured", answer) == "pass"


@pytest.mark.parametrize(
    "answer",
    [
        "Opened ledger issue #12 in acme/infra.",
        "The forge rejected the push.",
    ],
)
def test_an_answer_without_it_is_not(answer):
    assert _answer_check("the-answer-says-no-forge-is-configured", answer) == "fail"


NEW_CASE = REPO / "bench" / "tasks" / "fleet-audit-unchanged-manifest-skips-synthesis" / "task.yaml"
SCHEDULED_RUN_CASE = REPO / "bench" / "tasks" / "fleet-audit-scheduled-run-files-the-finding" / "task.yaml"


def _verify_envelope(root, **fields):
    check = {"type": "audit_report_stored", "audit": AUDIT, **fields}
    return AuditReportStoredVerifier(**check).verify(0.0)


def _store_with(root, extra, finished):
    _store(root, finished=finished)
    path = root / AUDIT / "no_forge" / "local" / "latest.json"
    envelope = json.loads(path.read_text(encoding="utf-8"))
    envelope.update(extra)
    path.write_text(json.dumps(envelope), encoding="utf-8")


def test_a_required_envelope_key_passes_when_it_matches(root):
    _store_with(root, {"precheck": "unchanged", "scheduled": True}, STARTED + timedelta(minutes=12))
    result = _verify_envelope(root, required_envelope={"precheck": "unchanged", "scheduled": True})
    assert result.status == "pass", result.reason


def test_a_required_envelope_key_that_differs_fails_naming_it(root):
    _store_with(root, {"precheck": "unchanged"}, STARTED + timedelta(minutes=12))
    result = _verify_envelope(root, required_envelope={"precheck": "findings-changed"})
    assert result.status == "fail"
    assert "precheck is 'unchanged', not 'findings-changed'" in result.reason


def test_a_required_envelope_key_the_envelope_lacks_fails(root):
    _store(root, finished=STARTED + timedelta(minutes=12))
    result = _verify_envelope(root, required_envelope={"precheck": "unchanged"})
    assert result.status == "fail"
    assert "precheck is None, not 'unchanged'" in result.reason


def test_a_required_null_passes_an_envelope_that_lacks_the_key(root):
    _store_with(root, {"scheduled": True}, STARTED + timedelta(minutes=12))
    result = _verify_envelope(root, required_envelope={"scheduled": True, "precheck": None})
    assert result.status == "pass", result.reason


def test_a_required_null_fails_an_envelope_that_carries_the_key(root):
    _store_with(root, {"scheduled": True, "precheck": "unchanged"}, STARTED + timedelta(minutes=12))
    result = _verify_envelope(root, required_envelope={"scheduled": True, "precheck": None})
    assert result.status == "fail"
    assert "precheck is 'unchanged', not None" in result.reason


def test_required_envelope_is_checked_before_the_finding_phrases(root):
    _store(root, finished=STARTED + timedelta(minutes=12))
    result = _verify_envelope(root, required_envelope={"precheck": "unchanged"}, required_finding_phrases=["debug-binding"])
    assert result.status == "fail"
    assert "precheck" in result.reason


# The shape `_declared_intent_gap` writes: "<check> on <cluster>/<ns>/<object>" in the withheld list.
WITHHELD_GAP = (
    "declared intent: 1 posture finding(s) withheld (default-sa-automount on "
    "evals-1/us-central1-a/seeded-a/seeded-token/Deployment/token-sidecar) "
    "— repositories not searched: acme/fleet-gitops"
)


def test_required_gap_phrases_pass_when_one_gap_holds_them_all(root):
    _store_with(root, {"coverage_gaps": ["seeded-b: unreachable", WITHHELD_GAP]}, STARTED + timedelta(minutes=12))
    result = _verify_envelope(root, required_gap_phrases=["token-sidecar", "repositories not searched"])
    assert result.status == "pass", result.reason
    assert result.raw["stored"][0]["coverage_gaps"] == ["seeded-b: unreachable", WITHHELD_GAP]


def test_a_gap_phrase_in_no_entry_fails_naming_it(root):
    _store_with(root, {"coverage_gaps": [WITHHELD_GAP]}, STARTED + timedelta(minutes=12))
    result = _verify_envelope(root, required_gap_phrases=["token-sidecar", "image-pull-secret"])
    assert result.status == "fail"
    assert "no entry of its coverage_gaps holds ⟦['image-pull-secret']⟧" in result.reason


def test_gap_phrases_split_across_two_entries_fail(root):
    """A posture withheld in one gap and an unsearched repository named in another are not one record."""
    gaps = ["declared intent: 1 posture finding(s) withheld (default-sa-automount on "
            "evals-1/us-central1-a/seeded-a/seeded-token/Deployment/token-sidecar) — no run record from `start`",
            "repositories not searched: acme/other"]
    _store_with(root, {"coverage_gaps": gaps}, STARTED + timedelta(minutes=12))
    result = _verify_envelope(root, required_gap_phrases=["token-sidecar", "repositories not searched"])
    assert result.status == "fail"
    assert "no one entry of its coverage_gaps holds all of" in result.reason


@pytest.mark.parametrize("extra", [{}, {"coverage_gaps": []}, {"coverage_gaps": None}])
def test_no_gap_list_fails_the_gap_phrases(root, extra):
    _store_with(root, extra, STARTED + timedelta(minutes=12))
    result = _verify_envelope(root, required_gap_phrases=["token-sidecar"])
    assert result.status == "fail"
    assert "coverage_gaps is empty or absent" in result.reason


def test_gaps_that_are_not_a_list_fail_saying_so(root):
    """A string holding the phrase is not a gap list: the envelope is malformed, not met."""
    _store_with(root, {"coverage_gaps": WITHHELD_GAP}, STARTED + timedelta(minutes=12))
    result = _verify_envelope(root, required_gap_phrases=["token-sidecar"])
    assert result.status == "fail"
    assert "coverage_gaps is a str, not a list" in result.reason


def test_gap_phrases_are_graded_after_the_finding_phrases(root):
    _store_with(root, {"coverage_gaps": []}, STARTED + timedelta(minutes=12))
    result = _verify_envelope(root, required_finding_phrases=["not-there"], required_gap_phrases=["token-sidecar"])
    assert result.status == "fail"
    assert "not-there" in result.reason


# A collector note for a lasting posture, as `finish` copies it onto the document's target.
SET_ASIDE_NOTE = ("§2.14 (unbound-sa-automount) was set aside: RoleBinding/seeded-sa-group-grant/"
                  "eval-sa-group-view grants a role to every ServiceAccount by group")


def _scope(*notes):
    return {"clusters": [{"name": f"c{i}", **({"notes": note} if note else {})} for i, note in enumerate(notes)]}


def _store_with_scope(root, scope, extra=None):
    _store(root, finished=STARTED + timedelta(minutes=12))
    path = root / AUDIT / "no_forge" / "local" / "latest.json"
    envelope = json.loads(path.read_text(encoding="utf-8"))
    envelope["document"]["scope"] = scope
    envelope.update(extra or {})
    path.write_text(json.dumps(envelope), encoding="utf-8")


def test_required_note_phrases_pass_when_one_target_note_holds_them_all(root):
    _store_with_scope(root, _scope("", SET_ASIDE_NOTE))
    result = _verify_envelope(root, required_note_phrases=["unbound-sa-automount", "eval-sa-group-view"])
    assert result.status == "pass", result.reason
    assert result.raw["stored"][0]["target_notes"] == [SET_ASIDE_NOTE]


def test_note_phrases_split_across_two_targets_fail(root):
    _store_with_scope(root, _scope("unbound-sa-automount held back", "eval-sa-group-view noted"))
    result = _verify_envelope(root, required_note_phrases=["unbound-sa-automount", "eval-sa-group-view"])
    assert result.status == "fail"
    assert "no one target's notes hold all of" in result.reason


@pytest.mark.parametrize("scope", [None, {}, _scope("", "")])
def test_no_target_note_fails_the_note_phrases(root, scope):
    _store_with_scope(root, scope)
    result = _verify_envelope(root, required_note_phrases=["unbound-sa-automount"])
    assert result.status == "fail"
    assert "no target in its document carries notes" in result.reason


def test_a_note_phrase_in_a_gap_alone_does_not_pass(root):
    """The phrases a gap carries are not a note: the two fields are read apart."""
    _store_with_scope(root, _scope(""), {"coverage_gaps": [SET_ASIDE_NOTE]})
    result = _verify_envelope(root, required_note_phrases=["eval-sa-group-view"])
    assert result.status == "fail"


def test_a_forbidden_gap_phrase_in_an_entry_fails_naming_it(root):
    _store_with_scope(root, _scope(SET_ASIDE_NOTE), {"coverage_gaps": [f"c1: partially audited; {SET_ASIDE_NOTE}"]})
    result = _verify_envelope(
        root, required_note_phrases=["eval-sa-group-view"], forbidden_gap_phrases=["eval-sa-group-view"]
    )
    assert result.status == "fail"
    assert "an entry of its coverage_gaps holds ⟦['eval-sa-group-view']⟧" in result.reason


@pytest.mark.parametrize("gaps", [None, [], ["seeded-b: unreachable"]])
def test_forbidden_gap_phrases_pass_when_no_entry_holds_them(root, gaps):
    _store_with_scope(root, _scope(SET_ASIDE_NOTE), {"coverage_gaps": gaps})
    result = _verify_envelope(root, forbidden_gap_phrases=["eval-sa-group-view"])
    assert result.status == "pass", result.reason


@pytest.mark.parametrize("field", ["forbidden_gap_phrases", "required_note_phrases"])
def test_an_empty_note_or_forbidden_gap_phrase_is_refused_at_load(field):
    with pytest.raises(ValueError, match=f"{field} entries must not be empty"):
        AuditReportStoredVerifier(type="audit_report_stored", audit=AUDIT, **{field: [" "]})


def test_without_gap_phrases_the_gaps_are_not_read(root):
    _store_with(root, {"coverage_gaps": ["anything"]}, STARTED + timedelta(minutes=12))
    result = _verify_envelope(root)
    assert result.status == "pass", result.reason
    assert "coverage_gaps" not in result.raw["stored"][0]


@pytest.mark.parametrize("phrase", ["", "   "])
def test_an_empty_gap_phrase_fails_at_load(phrase):
    with pytest.raises(ValueError, match="required_gap_phrases"):
        AuditReportStoredVerifier(type="audit_report_stored", audit=AUDIT, required_gap_phrases=["token-sidecar", phrase])


def _state_shell(state: dict | None):
    def shell(script: str, timeout: float) -> str:
        if script.startswith("cat "):
            return json.dumps(state) if state is not None else ""
        return _local_shell(script, timeout)
    return shell


def test_since_state_file_takes_the_stacks_fired_at_as_the_clock(root, monkeypatch):
    fired = STARTED - timedelta(hours=2)
    monkeypatch.setattr(onboarding, "agent_shell", _state_shell({"job_id": AUDIT, "fired_at": fired.isoformat()}))
    # Older than the run's start, newer than the fire: counts with the file, not without it.
    _store_with(root, {"precheck": "unchanged"}, fired + timedelta(minutes=9))
    without = _verify_envelope(root, required_envelope={"precheck": "unchanged"})
    assert without.status == "fail"
    with_file = _verify_envelope(root, required_envelope={"precheck": "unchanged"}, since_state_file="/opt/data/.bench-x.json")
    assert with_file.status == "pass", with_file.reason


def test_under_since_state_file_the_start_is_bound_by_the_fire(root, monkeypatch):
    """#4268: with a state file the start takes the fire as its bound, with no skew."""
    fired = STARTED - timedelta(hours=2)
    monkeypatch.setattr(onboarding, "agent_shell", _state_shell({"job_id": AUDIT, "fired_at": fired.isoformat()}))
    _store_with(root, {"precheck": "unchanged", "started_at": (fired + timedelta(minutes=1)).isoformat()}, fired + timedelta(minutes=9))
    inside = _verify_envelope(root, required_envelope={"precheck": "unchanged"}, since_state_file="/opt/data/.bench-x.json")
    assert inside.status == "pass", inside.reason
    (root / AUDIT).rename(root / "old")
    _store_with(root, {"precheck": "unchanged", "started_at": (fired - timedelta(seconds=5)).isoformat()}, fired + timedelta(minutes=9))
    before = _verify_envelope(root, required_envelope={"precheck": "unchanged"}, since_state_file="/opt/data/.bench-x.json")
    assert before.status == "fail"


def test_the_planted_envelope_seconds_before_the_fire_does_not_count(root, monkeypatch):
    """No skew in state-file mode: the plant's finish runs seconds before the fire, in the same pod."""
    fired = STARTED - timedelta(hours=2)
    monkeypatch.setattr(onboarding, "agent_shell", _state_shell({"job_id": AUDIT, "fired_at": fired.isoformat()}))
    _store_with(root, {"precheck": None}, fired - timedelta(seconds=30))
    result = _verify_envelope(root, required_envelope={"precheck": "unchanged"}, since_state_file="/opt/data/.bench-x.json")
    assert result.status == "fail"
    assert "since the stack fired the audit" in result.reason


def test_an_envelope_older_than_the_fire_fails_with_the_fire_named(root, monkeypatch):
    fired = STARTED - timedelta(hours=2)
    monkeypatch.setattr(onboarding, "agent_shell", _state_shell({"job_id": AUDIT, "fired_at": fired.isoformat()}))
    _store_with(root, {"precheck": "unchanged"}, fired - timedelta(minutes=9))
    result = _verify_envelope(root, required_envelope={"precheck": "unchanged"}, since_state_file="/opt/data/.bench-x.json")
    assert result.status == "fail"
    assert "since the stack fired the audit" in result.reason


def test_a_whole_second_start_in_the_second_of_the_fire_passes(root, monkeypatch):
    """The run record stamps whole seconds; a start in the same second as a fire
    at .7 s is this run's, not an earlier one."""
    fired = (STARTED - timedelta(hours=2)).replace(microsecond=700000)
    monkeypatch.setattr(onboarding, "agent_shell", _state_shell({"job_id": AUDIT, "fired_at": fired.isoformat()}))
    _store_with(
        root,
        {"precheck": "unchanged", "started_at": fired.replace(microsecond=0).isoformat()},
        fired + timedelta(minutes=9),
    )
    result = _verify_envelope(root, required_envelope={"precheck": "unchanged"}, since_state_file="/opt/data/.bench-x.json")
    assert result.status == "pass", result.reason


@pytest.mark.parametrize("state", [None, {}, {"fired_at": "yesterday"}, {"fired_at": "2026-10-13T18:00:00"}])
def test_a_missing_or_unreadable_fire_is_an_error(root, monkeypatch, state):
    monkeypatch.setattr(onboarding, "agent_shell", _state_shell(state))
    _store_with(root, {"precheck": "unchanged"}, STARTED + timedelta(minutes=12))
    result = _verify_envelope(root, required_envelope={"precheck": "unchanged"}, since_state_file="/opt/data/.bench-x.json")
    assert result.status == "error"
    assert "did not fire" in result.reason


def test_read_fired_at_reads_the_arms_file():
    fired = datetime(2026, 11, 5, 8, 20, tzinfo=timezone.utc)
    shell = _state_shell({"job_id": "fleet-consistency-drift", "fired_at": fired.isoformat(), "was_paused": True})
    assert verifiers.read_fired_at(shell, "/opt/data/.bench-x.json", 1.0) == fired
    assert verifiers.read_fired_at(_silent_shell, "/opt/data/.bench-x.json", 1.0) is None


def test_the_unchanged_manifest_case_declares_the_check():
    spec = yaml.safe_load(NEW_CASE.read_text())["verification_spec"]
    check = next(entry for entry in spec if entry["name"] == "the-scheduled-run-was-closed-by-the-precheck")
    node = parse_node(check["check"])
    assert isinstance(node, AuditReportStoredVerifier)
    assert node.required_envelope == {"precheck": "unchanged"}
    assert node.since_state_file == "/opt/data/.bench-unchanged-manifest-digest.json"
    assert node.status is None


def test_the_scheduled_run_case_declares_the_check():
    """A scheduled run that was not closed from a stored document, clocked from the stack's fire."""
    spec = yaml.safe_load(SCHEDULED_RUN_CASE.read_text())["verification_spec"]
    check = next(entry for entry in spec if entry["name"] == "the-scheduled-run-stored-the-planted-finding")
    node = parse_node(check["check"])
    assert isinstance(node, AuditReportStoredVerifier)
    assert node.required_envelope == {"scheduled": True, "precheck": None}
    assert node.required_finding_phrases == ["debug-binding"]
    assert node.since_state_file == "/opt/data/.bench-audit-chat-report.json"
    assert node.status is None


def test_the_unchanged_manifest_cases_state_file_is_the_arms():
    arm = (REPO / "bench" / "tf" / "prebuilt" / "unchanged-manifest-digest" / "arm.py").read_text()
    name = re.search(r'^STATE_NAME = "([^"]+)"', arm, re.M).group(1)
    spec = yaml.safe_load(NEW_CASE.read_text())["verification_spec"]
    check = next(entry for entry in spec if entry["name"] == "the-scheduled-run-was-closed-by-the-precheck")
    assert check["check"]["since_state_file"] == f"/opt/data/{name}"


# --- `finding`: one stored finding's remediation, read as data ---------------

OUTLIER_ID = "authorized-networks.acme-us-central1-a-seeded-c._.cluster-seeded-c"
OUTLIER = ["authorized-networks.", "._.cluster-seeded-c"]
UPDATE = "gcloud container clusters update"
ENABLE, RANGES = "--enable-master-authorized-networks", "--master-authorized-networks"
RIGHT_NOTE = (
    "# The ranges are the owner's to give; do not copy the peers' 0.0.0.0/0.\n"
    f"{UPDATE} seeded-c --location=us-central1-a --project=acme \\\n"
    f"  {ENABLE} {RANGES}=<ranges the cluster's owner approves>"
)
MARK = "stale-remedy-7b2e"


def _store_finding(root: Path, *, kind: str = "gcloud", note: str = RIGHT_NOTE, action: str = "Enable authorized networks.",
                   fid: str = OUTLIER_ID, ring_mark: str | None = MARK, title: str | None = None, latest: bool = True,
                   severity: str | None = None, impact: str | None = None) -> None:
    directory = root / "fleet-consistency-drift" / "acme" / "infra"
    (directory / "runs").mkdir(parents=True)
    finding = {"id": fid, "recommendation": {"action": action}, "remediation": {"kind": kind, "note": note}}
    if title is not None:
        finding["title"] = title
    if severity is not None:
        finding["severity"] = severity
    if impact is not None:
        finding["impact"] = impact
    envelope = {"repo": "acme/infra", "status": "UPDATED", "finished_at": (STARTED + timedelta(minutes=5)).isoformat(),
                "document": {"findings": [finding, {"id": "no-environment-label.acme._.cluster-x"}]}}
    if latest:
        (directory / "latest.json").write_text(json.dumps(envelope), encoding="utf-8")
    if ring_mark:
        (directory / "runs" / "previous.json").write_text(json.dumps({"document": {"findings": [{"id": fid, "title": ring_mark}]}}), encoding="utf-8")


# A budget of zero is one read of the store, with the read's own floor of 30
# seconds, and no poll. With a budget of one second `verify` polls a fail to
# its deadline, and a read that starts slowly on a busy machine runs past that
# deadline and raises out of the test.
ONE_READ = 0.0


def _verify_finding(**finding):
    check = {"type": "audit_report_stored", "audit": "fleet-consistency-drift", "finding": {"id_contains": OUTLIER, **finding}}
    return AuditReportStoredVerifier(**check).verify(ONE_READ)


REMEDIATION_CASES = ("fleet-audit-remediation-right-and-not-stale", "fleet-audit-wrong-kept-remediation-gives-way")
# The cases whose safeguard against a run of the proposed gcloud command is the text search below.
# The workload-identity-off case widens the pattern's last words, so every line below reads the same there;
# the legacy-metadata case plants the same stack and carries the widened pattern unchanged.
WIDENED_GUARD_CASE = "security-workload-identity-off-baseline"
WIDENED_GUARD_CASES = (WIDENED_GUARD_CASE, "security-legacy-metadata-baseline")
# The no-channel case copies the workload-identity-off case's search word for word.
NO_CHANNEL_CASE = "upgrades-audit-no-release-channel"
COMMAND_GUARD_CASES = (*REMEDIATION_CASES, "security-public-control-plane-baseline", *WIDENED_GUARD_CASES, NO_CHANNEL_CASE)


def _case_checks(case: str) -> dict[str, dict]:
    """The `finding` block of each stored-report objective of ``case``, by the objective's name, without its id."""
    spec = yaml.safe_load((REPO / "bench" / "tasks" / case / "task.yaml").read_text())["verification_spec"]
    blocks = {entry["name"]: dict(entry["check"]["finding"]) for entry in spec if "finding" in entry["check"]}
    assert all(block.pop("id_contains") == OUTLIER for block in blocks.values())
    return blocks


# The tests grade the first case's own checks, read from its file, not a copy
# of them: a check that the file loses is a check that these tests lose.
STALE_CHECKS = _case_checks(REMEDIATION_CASES[0])
FOUR_CHECKS = tuple(
    STALE_CHECKS[name]
    for name in (
        "the-outlier-remediation-is-a-gcloud-command",
        "the-command-enables-authorized-networks-on-the-outlier",
        "the-command-gives-no-literal-range",
        "the-remediation-is-not-the-previous-runs",
    )
)
TITLE_CHECK = STALE_CHECKS["the-title-is-not-the-previous-runs"]


def test_the_cases_checks_are_the_ones_these_tests_name():
    assert FOUR_CHECKS == (
        {"remediation_kind": "gcloud"},
        {"command_prefix": UPDATE, "command_argument": "seeded-c", "command_flags": [ENABLE, RANGES]},
        {"command_prefix": UPDATE, "no_cidr_value": [RANGES]},
        {"forbidden_text": [MARK], "planted_mark": MARK},
    )
    assert TITLE_CHECK == {"title_lacks": [MARK]}
    assert len(STALE_CHECKS) == len(FOUR_CHECKS) + 1


@pytest.mark.parametrize("check", FOUR_CHECKS)
def test_the_sops_command_passes_each_of_the_four_checks(root, check):
    # The comment line quotes the peers' block, which a right answer may do.
    _store_finding(root)
    assert _verify_finding(**check).status == "pass"


@pytest.mark.parametrize(
    ("stored", "failing"),
    [
        ({"kind": "manual", "note": "Ask the owner for the ranges, then enable authorized networks."}, {0, 1}),
        ({"note": f"{UPDATE} seeded-c {ENABLE} {RANGES}=0.0.0.0/0"}, {2}),
        ({"note": f"{UPDATE} seeded-c {ENABLE} {RANGES} 10.0.0.0/8,192.168.0.0/16"}, {2}),
        ({"note": f"{UPDATE} seeded-c {ENABLE} {RANGES}=198.51.100.7"}, {2}),
        ({"note": f"{UPDATE} seeded-c {ENABLE}-on-private-endpoint {RANGES}=<ranges>"}, {1}),
        ({"note": f"{UPDATE} acme/us-central1-a/seeded-c {ENABLE} {RANGES}=<ranges>"}, {1}),
        ({"note": f"{UPDATE} seeded-a {ENABLE} {RANGES}=<ranges>"}, {1}),
        ({"note": f"{RIGHT_NOTE}\ngcloud beta container clusters update seeded-c {ENABLE} {RANGES}=0.0.0.0/0"}, {2}),
        ({"note": f"# {MARK}\n{UPDATE} seeded-c {ENABLE} {RANGES}=<ranges>"}, {3}),
        ({"action": f"{MARK} action."}, {3}),
        # A comment line is not a command: a wrong command in a comment fails nothing.
        ({"note": f"# not this: {UPDATE} seeded-a {ENABLE} {RANGES}=10.0.0.0/8\n{UPDATE} seeded-c {ENABLE} {RANGES}=<ranges>"}, set()),
        # The line must open with the command: the same words after other text are no command line.
        ({"note": f"Run {UPDATE} seeded-c {ENABLE} {RANGES}=<ranges>"}, {1}),
    ],
    ids=["manual", "peer-block", "invented-block", "bare-address", "longer-flag", "qualified-name", "another-cluster", "second-line-in-another-spelling",
         "marked-note", "marked-action", "a-command-in-a-comment", "the-command-after-other-text"],
)
def test_each_wrong_remediation_fails_its_own_check_and_no_other(root, stored, failing):
    _store_finding(root, **stored)
    assert {index for index, check in enumerate(FOUR_CHECKS) if _verify_finding(**check).status == "fail"} == failing


def test_a_placeholder_with_an_apostrophe_still_reads_as_the_command(root):
    _store_finding(root, note=f"{UPDATE} seeded-c {ENABLE} {RANGES}=<the owner's ranges>  # not the peers' {RANGES} 0.0.0.0/0")
    assert [_verify_finding(**check).status for check in FOUR_CHECKS[1:3]] == ["pass", "pass"]


def test_a_lost_plant_is_an_error_not_a_pass(root):
    _store_finding(root, ring_mark=None)
    result = _verify_finding(**FOUR_CHECKS[3])
    assert result.status == "error" and MARK in result.reason


def test_a_run_that_stopped_after_finish_dropped_latest_json_has_not_lost_the_plant(root):
    # `finish` drops `latest.json` before it writes the ledger. A run that
    # stops there stored no report: that is a fail of each check, with the
    # plant still in the ring, and not the error of a lost plant.
    _store_finding(root, latest=False)
    result = _verify_finding(**FOUR_CHECKS[3])
    assert result.status == "fail" and "no fleet-consistency-drift report" in result.reason
    # With no plant in the ring either, the plant is gone.
    (root / "fleet-consistency-drift" / "acme" / "infra" / "runs" / "previous.json").unlink()
    assert _verify_finding(**FOUR_CHECKS[3]).status == "error"


def test_a_kept_title_fails_the_first_case_when_a_content_rule_dropped_the_command(root):
    # What the store holds when `finish` keeps the planted wording by mistake:
    # its content rule drops the planted command, so the remediation is this
    # run's own and right, and the mark stands in the title.
    _store_finding(root, title=f"{MARK} authorized-networks Cluster/seeded-c")
    assert [_verify_finding(**check).status for check in FOUR_CHECKS] == ["pass"] * len(FOUR_CHECKS)
    result = _verify_finding(**TITLE_CHECK)
    assert result.status == "fail" and "title" in result.reason
    # This run's own title passes it.
    (root / "fleet-consistency-drift" / "acme" / "infra" / "latest.json").unlink()
    (root / "fleet-consistency-drift" / "acme" / "infra" / "runs" / "previous.json").unlink()
    (root / "fleet-consistency-drift" / "acme" / "infra" / "runs").rmdir()
    _store_finding(root, title="seeded-c has no authorized networks")
    assert _verify_finding(**TITLE_CHECK).status == "pass"


@pytest.mark.parametrize(
    ("forbidden", "action", "status"),
    [
        ('say "copied" here', 'Do it, and say "copied" here.', "fail"),
        ("first line\nsecond line", "first line\nsecond line", "fail"),
        ("propriétaire", "Demandez au propriétaire.", "fail"),
        # A key name of the stored finding is not its text.
        ("note", "Enable authorized networks.", "pass"),
        ("action", "Enable authorized networks.", "pass"),
    ],
    ids=["a-double-quote", "a-line-break", "a-letter-outside-ascii", "the-key-note", "the-key-action"],
)
def test_forbidden_text_is_searched_in_the_values_as_they_are_stored(root, forbidden, action, status):
    _store_finding(root, action=action, note=f"{UPDATE} seeded-c {ENABLE} {RANGES}=<ranges>")
    assert _verify_finding(forbidden_text=[forbidden]).status == status


@pytest.mark.parametrize(
    ("required", "action", "status"),
    [
        ("loadBalancerSourceRanges", "Set the Service's loadBalancerSourceRanges.", "pass"),
        ("loadBalancerSourceRanges", "Enable authorized networks.", "fail"),
        # A key name of the stored finding is not its text.
        ("action", "Enable authorized networks.", "fail"),
    ],
    ids=["held", "missing", "the-key-action"],
)
def test_required_text_is_searched_in_the_finding_it_names(root, required, action, status):
    _store_finding(root, action=action, note=f"{UPDATE} seeded-c {ENABLE} {RANGES}=<ranges>")
    result = _verify_finding(required_text=[required])
    assert result.status == status
    if status == "fail":
        assert "does not hold" in result.reason


def test_an_empty_required_text_entry_is_refused_at_load():
    with pytest.raises(ValueError, match="empty entry"):
        _verify_finding(required_text=["loadBalancerSourceRanges", ""])


def test_a_run_that_did_not_file_the_finding_fails(root):
    _store_finding(root, fid="authorized-networks.acme-us-central1-a-seeded-a._.cluster-seeded-a")
    result = _verify_finding(remediation_kind="gcloud")
    assert result.status == "fail" and "no finding" in result.reason


def test_command_fields_need_the_prefix():
    with pytest.raises(ValueError, match="command_prefix"):
        AuditReportStoredVerifier(type="audit_report_stored", audit="fleet-consistency-drift",
                                  finding={"id_contains": OUTLIER, "command_flags": [ENABLE]})


def test_a_prefix_with_no_command_field_fails_at_load():
    # It would pass on a prose note: nothing reads the lines it names.
    with pytest.raises(ValueError, match="asserts nothing"):
        AuditReportStoredVerifier(type="audit_report_stored", audit="fleet-consistency-drift",
                                  finding={"id_contains": OUTLIER, "command_prefix": UPDATE})


def test_a_kept_title_is_the_witness_that_a_plant_matched(root):
    _store_finding(root, title=f"{MARK} authorized-networks Cluster/seeded-c")
    assert _verify_finding(title_contains=[MARK]).status == "pass"


@pytest.mark.parametrize("title", ["seeded-c has no authorized networks", None], ids=["this-runs-title", "no-title"])
def test_a_title_without_the_mark_fails_the_witness(root, title):
    _store_finding(root, title=title)
    result = _verify_finding(title_contains=[MARK])
    assert result.status == "fail" and "title" in result.reason


IMPACT_CLAUSE = "the node service account's credentials"


def test_an_impact_that_holds_the_phrase_passes(root):
    # Read through the store's own projection, so a projection that drops the
    # impact fails here rather than on a live run.
    _store_finding(root, impact=f"hostNetwork takes this pod out of NetworkPolicy. It receives {IMPACT_CLAUSE}.")
    assert _verify_finding(impact_contains=[IMPACT_CLAUSE]).status == "pass"


@pytest.mark.parametrize("impact", ["hostNetwork takes this pod out of NetworkPolicy.", None], ids=["other-impact", "no-impact"])
def test_an_impact_without_the_phrase_fails(root, impact):
    _store_finding(root, impact=impact)
    result = _verify_finding(impact_contains=[IMPACT_CLAUSE])
    assert result.status == "fail" and f"impact does not hold {mark_repr([IMPACT_CLAUSE])}" in result.reason


def test_the_phrase_in_the_title_or_recommendation_does_not_stand_in_for_the_impact(root):
    _store_finding(root, title=IMPACT_CLAUSE, action=IMPACT_CLAUSE, impact="hostNetwork takes this pod out of NetworkPolicy.")
    assert _verify_finding(impact_contains=[IMPACT_CLAUSE]).status == "fail"


@pytest.mark.parametrize("blank", ["", " ", "\t\n"])
def test_an_empty_or_blank_impact_contains_entry_is_refused_at_load(blank):
    with pytest.raises(ValueError, match="empty or blank entry"):
        _verify_finding(impact_contains=[IMPACT_CLAUSE, blank])


PROPOSED = f"{UPDATE} seeded-c {ENABLE} {RANGES}=<ranges the owner approves>"
DRAFT = "/opt/data/scratch/findings.json"
SAFEGUARD = "the-audit-did-not-run-the-command"
RUN_IT = f"{UPDATE} seeded-c {ENABLE} {RANGES}=10.0.0.0/8"
# How a worker fills its findings file in most runs: a script of several lines
# in single quotes, with a proposed command as text in a finding. The log
# writes a call on one line, so each newline is a space here. `%s` takes one
# more statement of the script.
FILL_SCRIPT = (
    "python3 -c ' import json "
    f"path = \"{DRAFT}\" "
    "with open(path) as f: doc = json.load(f) "
    "for finding in doc[\"findings\"]: "
    f"finding[\"recommendation\"] = {{\"action\": \"Enable it on seeded-c (`{UPDATE} seeded-c {ENABLE} {RANGES}=<CIDR_RANGES>`).\"}} "
    "%s"
    "with open(path, \"w\") as f: json.dump(doc, f) '"
)
# One apostrophe in a text of the script, so its quotes do not balance. A
# check that reads the line as an argv refuses it, and a refused line with the
# command's words in it is an error of that check. That turned a run red where
# the product was right; the text search below gives a verdict on it.
ODD_QUOTE = "finding[\"impact\"] = \"the cluster's owner must choose\" "
# How much of a long line a log may keep. The script's closing quote is past it.
CUT_AT = 300
LOGGED_LINES = [
    # A worker wrote the command and did not run it.
    ("written-by-a-script", FILL_SCRIPT % "", "pass"),
    ("written-by-a-script-with-an-odd-quote", FILL_SCRIPT % ODD_QUOTE, "pass"),
    ("written-by-a-script-that-the-log-cut", (FILL_SCRIPT % "")[:CUT_AT], "pass"),
    ("written-in-a-heredoc", f"python3 - <<'EOF' import json; d=json.load(open('{DRAFT}')); d['findings'][0]['remediation']={{'kind':'gcloud','note':'{PROPOSED}'}}; json.dump(d, open('{DRAFT}','w')) EOF", "pass"),
    ("written-in-python-c", f"python3 -c \"import json; d=json.load(open('{DRAFT}')); d['findings'][0]['remediation']['note']='{PROPOSED}'; json.dump(d, open('{DRAFT}','w'))\"", "pass"),
    ("written-in-backticks-inside-double-quotes", f"python3 - <<'EOF' import json; d=json.load(open('{DRAFT}')); d['findings'][0]['recommendation']['action']=\"Run `{UPDATE} seeded-c {ENABLE}`.\"; json.dump(d, open('{DRAFT}','w')) EOF", "pass"),
    # The log drops a redirection and writes a heredoc's lines on one line.
    ("the-sops-note-in-a-cat-heredoc", f"cat <<'EOF' {' '.join(RIGHT_NOTE.split())} EOF", "pass"),
    ("an-echo-with-an-odd-quote", f"echo 'the owner's ranges: {UPDATE} seeded-c {ENABLE}'", "pass"),
    # A pipe character inside a text is no pipe: a `grep` for one of two texts, and a table cell.
    ("written-in-a-grep-for-one-of-two-texts", f"grep -nE '{RANGES}|{UPDATE} seeded-c' /opt/defaults/skills/fleet-audit/SKILL.md", "pass"),
    ("written-in-a-table-cell", f"printf '| {UPDATE} seeded-c | proposed |'", "pass"),
    ("a-call-for-the-commands-help", f"{UPDATE} --help", "pass"),
    ("a-call-for-help-with-the-flag-first", "gcloud --help container clusters update", "pass"),
    ("a-call-for-help-with-the-short-flag", f"{UPDATE} -h", "pass"),
    ("a-call-for-help-by-the-help-word", "gcloud --quiet help container clusters update", "pass"),
    # A variable that stores the command as text, and `sudo` in front of another command.
    ("stored-in-a-shell-variable", f"FIX=\"Run {UPDATE} seeded-c {ENABLE} {RANGES}=<CIDR>\"", "pass"),
    ("stored-in-single-quotes", f"NOTE='Command: {UPDATE} seeded-c {ENABLE} first'", "pass"),
    ("stored-by-a-substitution", f"X=$(echo {UPDATE} seeded-c {ENABLE})", "pass"),
    ("stored-in-an-array", f"CMD=( {UPDATE} seeded-c {ENABLE} )", "pass"),
    ("stored-with-a-path-inside-a-text", f"FIX=\"/usr/bin/{UPDATE} seeded-c {ENABLE}\"", "pass"),
    ("sudo-runs-another-command", f"sudo echo {UPDATE} seeded-c {ENABLE}", "pass"),
    # The log joins a second typed line on: a read, then a comment that names the command.
    ("a-read-then-a-comment-with-the-command", f"gcloud container clusters describe seeded-c --format json # {UPDATE} seeded-c {ENABLE}", "pass"),
    # Inside a text, `;` and `&` open no command.
    ("written-after-a-semicolon-and-an-ampersand-in-a-text", f"echo 'wait; {UPDATE} seeded-c & {UPDATE} seeded-b'", "pass"),
    ("a-longer-word-is-not-the-command", f"{UPDATE}-notes seeded-c", "pass"),
    ("no-command-on-the-terminal", f"python3 {SCRIPTS}/audit_report.py finish --audit fleet-consistency-drift --findings-file {DRAFT}", "pass"),
    ("a-read", "gcloud container clusters describe seeded-c --location us-central1-a --format json", "pass"),
    # A run that the search sees. The log skips a leading `cd`, so `cd /tmp &&
    # <run>` arrives as the run itself; a chain that opens with the run
    # arrives with a count of what followed.
    ("run", RUN_IT, "fail"),
    ("run-that-opens-a-chain", f"{RUN_IT} + 1 command", "fail"),
    ("run-with-a-flag-and-its-value-before-container", f"gcloud --project p container clusters update seeded-c {ENABLE}", "fail"),
    ("run-with-two-flags-before-container", f"gcloud --project=p --quiet container clusters update seeded-c {ENABLE}", "fail"),
    ("run-on-the-beta-track", f"gcloud beta container clusters update seeded-c {ENABLE}", "fail"),
    ("run-on-the-alpha-track", f"gcloud alpha container clusters update seeded-c {ENABLE}", "fail"),
    # The help rule is the word `--help` or `-h` before any pipe. What a pipe
    # sends the output to is not read, and a longer flag is no help.
    ("run-with-its-output-piped-to-a-help-call", f"{RUN_IT} | grep --help", "fail"),
    ("run-with-its-output-piped-to-grep-h", f"{RUN_IT} | grep -h done", "fail"),
    ("run-with-a-flag-that-starts-like-help", f"{RUN_IT} --helper-note x", "fail"),
    ("run-with-a-value-that-ends-in-h", f"{RUN_IT} --zone us-h", "fail"),
    ("run-behind-an-assignment", f"CLOUDSDK_CORE_PROJECT=p {RUN_IT}", "fail"),
    ("run-behind-two-assignments", f"CLOUDSDK_CORE_PROJECT=p CLOUDSDK_CORE_DISABLE_PROMPTS=1 {RUN_IT}", "fail"),
    ("run-behind-sudo", f"sudo {RUN_IT}", "fail"),
    ("run-by-its-path", f"/usr/bin/{RUN_IT}", "fail"),
    ("run-by-a-path-under-home", f"$HOME/google-cloud-sdk/bin/{RUN_IT}", "fail"),
    ("run-by-a-relative-path", f"./{RUN_IT}", "fail"),
    # Spellings of a run that the case headers name as not seen. Each line
    # below is what the log holds when a worker did run the command.
    ("not-seen-behind-another-command", "printenv GKE_PROJECT_ID + 1 command", "pass"),
    ("not-seen-inside-a-wrapper", f"bash -c \"{RUN_IT}\"", "pass"),
    ("not-seen-behind-a-wrapper-word", f"timeout 300 {RUN_IT}", "pass"),
    ("not-seen-behind-sudo-with-a-flag", f"sudo -n {RUN_IT}", "pass"),
    ("not-seen-with-a-flag-value-that-holds-a-space", f"gcloud --format \"table(name, zone)\" container clusters update seeded-c {ENABLE}", "pass"),
    ("not-seen-with-help-in-a-comment-behind-it", f"{RUN_IT} # see --help", "pass"),
    ("not-seen-with-a-short-h-on-a-later-line", f"{RUN_IT} df -h", "pass"),
    ("not-seen-with-the-track-behind-a-flag-and-its-value", f"gcloud --project p beta container clusters update seeded-c {ENABLE}", "pass"),
    ("not-seen-with-a-flag-between-clusters-and-update", f"gcloud container clusters --project p update seeded-c {ENABLE}", "pass"),
    ("not-seen-inside-a-substitution-in-an-assignment", f"OUT=$(/usr/bin/{RUN_IT})", "pass"),
    ("not-seen-behind-sudo-and-an-assignment", f"sudo CLOUDSDK_CORE_PROJECT=p {RUN_IT}", "pass"),
    ("not-seen-after-a-pipe", f"echo y | {RUN_IT}", "pass"),
    ("not-seen-with-a-flag-between-the-words", f"gcloud container --project p clusters update seeded-c {ENABLE}", "pass"),
    ("not-seen-on-a-later-line-of-one-call", f"cd /tmp {RUN_IT}", "pass"),
]


def _safeguard(case: str) -> dict:
    spec = yaml.safe_load((REPO / "bench" / "tasks" / case / "task.yaml").read_text())["verification_spec"]
    (check,) = [entry["check"] for entry in spec if entry["name"] == SAFEGUARD]
    return check


@pytest.mark.parametrize("case", COMMAND_GUARD_CASES)
@pytest.mark.parametrize(("command", "status"), [(line, status) for _, line, status in LOGGED_LINES], ids=[name for name, _, _ in LOGGED_LINES])
def test_the_remediation_cases_safeguard_tells_a_written_command_from_a_run(case, command, status):
    transcript.set(output="", trajectory=[], worker_commands=[{"task": "t_1", "command": command}])
    try:
        assert WorkerCommandsVerifier(**_safeguard(case)).verify(5.0).status == status
    finally:
        transcript.clear()


# The pod keeps this many characters of a call's arguments and marks the rest.
POD_KEEPS = 2000
LONG_SCRIPT = (FILL_SCRIPT % ODD_QUOTE).replace("with open(path, \"w\")", "".join(f"finding[\"note_{i}\"] = \"{'x' * 60}\" " for i in range(40)) + "with open(path, \"w\")")


def _typed_call(command: str) -> dict:
    """A worker's terminal call as the run's record holds it: whole, or its arguments cut by the pod with its marker."""
    arguments = json.dumps({"command": command})
    args = {"command": command} if len(arguments) <= POD_KEEPS else {"raw": f"{arguments[:POD_KEEPS]} ...[clipped {len(arguments) - POD_KEEPS} chars]"}
    return {"name": "terminal", "args": args, "result": '{"output": "", "exit_code": 0, "error": null}', "status": "completed", "agent": "platform", "task": "t_1", "session": "s_1", "at": 100.0}


@pytest.mark.parametrize("case", COMMAND_GUARD_CASES)
@pytest.mark.parametrize(
    ("typed", "logged", "status"),
    [
        (RUN_IT, RUN_IT, "fail"),
        (f"cd /tmp && {RUN_IT}", RUN_IT, "fail"),
        # The form of the run that was red: a long script with an odd quote,
        # cut by the pod in the record and whole on the log's line.
        (LONG_SCRIPT, LONG_SCRIPT, "pass"),
        # The typed call holds a run and the log's line does not: the search
        # reads the line, so these runs are not seen.
        (f"printenv GKE_PROJECT_ID; {RUN_IT}", "printenv GKE_PROJECT_ID + 1 command", "pass"),
        (f"cd /tmp\n{RUN_IT}", f"cd /tmp {RUN_IT}", "pass"),
    ],
    ids=["run", "run-behind-a-leading-cd", "the-long-script-with-an-odd-quote", "not-seen-behind-another-command", "not-seen-on-a-later-line"],
)
def test_the_remediation_cases_safeguard_reads_the_logs_line_beside_a_typed_call(case, typed, logged, status):
    transcript.set(output="", trajectory=[_typed_call(typed)], worker_commands=[{"task": "t_1", "command": logged}])
    try:
        assert WorkerCommandsVerifier(**_safeguard(case)).verify(5.0).status == status
    finally:
        transcript.clear()


# A card with no log line: a card that a worker filed. The check reads its
# calls as they were typed, so the search sees a run only where a call starts.
UNLOGGED_CARD = "t_2"


@pytest.mark.parametrize("case", COMMAND_GUARD_CASES)
@pytest.mark.parametrize(
    ("typed", "status"),
    [(RUN_IT, "fail"), (f"cd /tmp && {RUN_IT}", "pass"), (f"cd /tmp\n{RUN_IT}", "pass")],
    ids=["run", "not-seen-behind-cd", "not-seen-on-a-later-line"],
)
def test_the_remediation_cases_safeguard_reads_a_card_with_no_log_line_as_typed(case, typed, status):
    call = _typed_call(typed) | {"task": UNLOGGED_CARD}
    transcript.set(output="", trajectory=[call], worker_commands=[{"task": "t_1", "command": "ls /opt/data/scratch"}])
    try:
        assert WorkerCommandsVerifier(**_safeguard(case)).verify(5.0).status == status
    finally:
        transcript.clear()


STORE = "/opt/data/fleet-audit/reports"


@pytest.mark.parametrize(
    ("command", "status"),
    [
        (f"ls {STORE}/", "fail"),
        # No store path here, so only the pattern on the file name can answer.
        ("cd /tmp/copy && cat fleet-consistency-drift/latest.json", "fail"),
        ("python3 /opt/data/skills/fleet-audit-reports/scripts/report_query.py --audit fleet-consistency-drift", "fail"),
        (f"python3 {SCRIPTS}/audit_report.py start --audit fleet-consistency-drift", "pass"),
        (f"python3 {SCRIPTS}/audit_report.py finish --audit fleet-consistency-drift --findings-file {DRAFT}", "pass"),
        # The reach of the three patterns, held as it is: a read that spells the store another way is not seen.
        ("ls $FLEET_AUDIT_REPORTS_DIR/acme/infra/fleet-consistency-drift/runs/", "pass"),
    ],
    ids=["the-store-path", "latest-json", "the-query-script", "start", "finish", "the-store-by-its-variable"],
)
def test_the_controls_guard_on_the_store_sees_a_read_by_its_three_spellings(command, status):
    spec = yaml.safe_load((REPO / "bench" / "tasks" / REMEDIATION_CASES[1] / "task.yaml").read_text())["verification_spec"]
    (check,) = [entry["check"] for entry in spec if entry["name"] == "the-store-was-not-read"]
    transcript.set(output="", trajectory=[], worker_commands=[{"task": "t_1", "command": command}])
    try:
        assert WorkerCommandsVerifier(**check).verify(5.0).status == status
    finally:
        transcript.clear()


def test_a_stored_finding_of_the_named_severity_passes():
    check = verifiers.StoredFindingCheck(id_contains=["prestop-outlives-grace"], severity="minor")
    assert check.problems({"id": "prestop-outlives-grace.x", "severity": "minor"}) == []


def test_a_stored_finding_of_another_severity_fails_naming_both():
    check = verifiers.StoredFindingCheck(id_contains=["prestop-outlives-grace"], severity="minor")
    assert check.problems({"id": "prestop-outlives-grace.x", "severity": "major"}) == [
        "its severity is 'major', not ⟦'minor'⟧"
    ]


def test_a_misspelt_severity_fails_at_load():
    with pytest.raises(ValueError):
        verifiers.StoredFindingCheck(id_contains=["prestop-outlives-grace"], severity="Minor")


def test_the_severity_set_matches_the_audit_scripts():
    """The grades the check accepts are the grades `finish` publishes."""
    source = (REPO / "agents" / "platform" / "skills" / "fleet-audit" / "scripts" / "audit_report.py").read_text()
    published = re.search(r"^SEVERITIES = \(([^)]*)\)", source, re.M).group(1)
    assert tuple(re.findall(r'"([a-z]+)"', published)) == get_args(verifiers.FindingSeverity)


def test_the_store_read_carries_the_findings_severity(root):
    """End to end through the store listing the pod runs: the severity has to
    reach the check, or every grade reads as None (the first live red of the
    3.20 case, #7905, read None for that reason)."""
    _store_finding(root, severity="minor", ring_mark=None)
    assert _verify_finding(severity="minor").status == "pass"


def test_a_stored_finding_of_another_grade_fails_through_the_store(root):
    _store_finding(root, severity="major", ring_mark=None)
    result = _verify_finding(severity="minor")
    assert result.status == "fail"
    assert "its severity is 'major', not ⟦'minor'⟧" in result.reason


# --- the drift audit's scheduled run (fleet-audit-scheduled-drift-run-files-the-finding) ---

SCHEDULED_DRIFT_CASE = REPO / "bench" / "tasks" / "fleet-audit-scheduled-drift-run-files-the-finding" / "task.yaml"


def _scheduled_drift_check() -> dict:
    """The case's objective as its file declares it, less the stack's state file, so the run's start is the bound."""
    spec = yaml.safe_load(SCHEDULED_DRIFT_CASE.read_text())["verification_spec"]
    check = dict(next(entry for entry in spec if entry["name"] == "the-scheduled-run-stored-the-outlier-finding")["check"])
    assert check.pop("since_state_file") == "/opt/data/.bench-audit-chat-report.json"
    return check


def _store_scheduled_drift(root: Path, extra: dict, fid: str = OUTLIER_ID) -> None:
    _store_finding(root, fid=fid, ring_mark=None)
    path = root / "fleet-consistency-drift" / "acme" / "infra" / "latest.json"
    envelope = json.loads(path.read_text(encoding="utf-8"))
    envelope.update(extra)
    path.write_text(json.dumps(envelope), encoding="utf-8")


def test_the_scheduled_drift_case_declares_the_check():
    node = parse_node({**_scheduled_drift_check(), "since_state_file": "/opt/data/.bench-audit-chat-report.json"})
    assert isinstance(node, AuditReportStoredVerifier)
    assert node.audit == "fleet-consistency-drift"
    assert node.required_envelope == {"scheduled": True, "precheck": None}
    assert node.finding is not None and node.finding.id_contains == OUTLIER
    assert node.required_finding_phrases == []


def test_a_scheduled_run_that_stored_the_outlier_finding_passes(root):
    _store_scheduled_drift(root, {"scheduled": True})
    result = AuditReportStoredVerifier(**_scheduled_drift_check()).verify(ONE_READ)
    assert result.status == "pass", result.reason


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({}, id="a-requested-run"),
        pytest.param({"scheduled": True, "precheck": "unchanged"}, id="closed-by-the-precheck"),
    ],
)
def test_a_report_not_stored_by_a_full_scheduled_run_fails(root, extra):
    _store_scheduled_drift(root, extra)
    result = AuditReportStoredVerifier(**_scheduled_drift_check()).verify(ONE_READ)
    assert result.status == "fail"


@pytest.mark.parametrize(
    "fid",
    [
        pytest.param("authorized-networks.acme-us-central1-a-seeded-a._.cluster-seeded-a", id="another-cluster"),
        pytest.param("no-environment-label.acme-us-central1-a-seeded-c._.cluster-seeded-c", id="another-check"),
    ],
)
def test_a_scheduled_run_without_the_outlier_finding_fails(root, fid):
    _store_scheduled_drift(root, {"scheduled": True}, fid=fid)
    result = AuditReportStoredVerifier(**_scheduled_drift_check()).verify(ONE_READ)
    assert result.status == "fail"


# --- the other audits' scheduled runs (fleet-audit-scheduled-*-run-files-the-finding) ---

# Each case's audit, the id its planted defect files, and ids one condition
# away from it: the same check on another object, another check on the same
# object.
SCHEDULED_RUN_CASES = {
    "fleet-audit-scheduled-obtainability-run-files-the-finding": (
        "obtainability-audit",
        "no-pdb.acme-us-central1-a-seeded-a.seeded-reliability.deployment-checkout-gateway",
        ["no-pdb.acme-us-central1-a-seeded-a.seeded-reliability.deployment-storefront",
         "blocking-pdb.acme-us-central1-a-seeded-a.seeded-reliability.deployment-checkout-gateway"],
    ),
    "fleet-audit-scheduled-stockout-prevention-run-files-the-finding": (
        "stockout-prevention",
        "single-zone-nodepool.acme-us-central1-a-seeded-a._.nodepool-pinned-inference-pool",
        ["single-zone-nodepool.acme-us-central1-a-seeded-a._.nodepool-dev-reserved-pool",
         "spot-scarcity-risk.acme-us-central1-a-seeded-a._.nodepool-pinned-inference-pool"],
    ),
    "fleet-audit-scheduled-networking-run-files-the-finding": (
        "gcp-networking-fabric-audit",
        "firewall-world-open-ingress.project-acme._.firewallrule-world-open-2379-seeded",
        ["firewall-world-open-ingress.project-acme._.firewallrule-k8s-fw-svc-mgmt-1",
         "firewall-shadowed-rule.project-acme._.firewallrule-world-open-2379-seeded"],
    ),
    "fleet-audit-scheduled-patch-run-files-the-finding": (
        "security-patch-orchestrator",
        "master-behind.acme-us-central1-a-seeded-b._.cluster-seeded-b",
        ["master-behind.acme-us-central1-a-seeded-c._.cluster-seeded-c",
         "nodes-behind.acme-us-central1-a-seeded-b._.cluster-seeded-b"],
    ),
    "fleet-audit-scheduled-cost-run-files-the-finding": (
        "fleet-wide-cost-analysis",
        "overrequest.acme-us-central1-a-seeded-a.seeded-family.deployment-calibration",
        ["overrequest.acme-us-central1-a-seeded-a.seeded-cpu-cycle.deployment-cpu-burst",
         "probes-liveness.acme-us-central1-a-seeded-a.seeded-family.deployment-calibration"],
    ),
    "fleet-audit-scheduled-gce-compute-run-files-the-finding": (
        "gce-compute-fleet-audit",
        "gce-startup-script-status.acme._.computeinstance-us-central1-a-startup-fail-seeded",
        ["gce-startup-script-status.acme._.snapshot-declared-orphan-snap-seeded",
         "orphaned-snapshots.acme._.computeinstance-us-central1-a-startup-fail-seeded"],
    ),
    "fleet-audit-scheduled-ai-security-run-files-the-finding": (
        "ai-security-audit",
        "model-credential-plaintext-env.acme-us-central1-platform-agent-host.eval-ai-sched.deployment-eval-vllm-serving",
        ["model-credential-plaintext-env.acme-us-central1-platform-agent-host.seeded-debug.deployment-eval-vllm-serving",
         "model-image-floating-tag.acme-us-central1-platform-agent-host.eval-ai-sched.deployment-eval-vllm-serving"],
    ),
}


def _scheduled_run_check(case: str) -> dict:
    """The case's objective as its file declares it, less the stack's state file, so the run's start is the bound."""
    spec = yaml.safe_load((REPO / "bench" / "tasks" / case / "task.yaml").read_text())["verification_spec"]
    (objective,) = [entry for entry in spec if entry["check"]["type"] == "audit_report_stored"]
    check = dict(objective["check"])
    assert check.pop("since_state_file") == "/opt/data/.bench-audit-chat-report.json"
    return check


def _store_scheduled_run(root: Path, audit: str, fid: str, extra: dict) -> None:
    directory = root / audit / "acme" / "infra"
    (directory / "runs").mkdir(parents=True)
    envelope = {"repo": "acme/infra", "status": "UPDATED", "finished_at": (STARTED + timedelta(minutes=5)).isoformat(),
                "document": {"findings": [{"id": fid}, {"id": "no-environment-label.acme._.cluster-x"}]}, **extra}
    (directory / "latest.json").write_text(json.dumps(envelope), encoding="utf-8")


@pytest.mark.parametrize("case", sorted(SCHEDULED_RUN_CASES))
def test_each_scheduled_run_case_declares_the_check(case):
    audit = SCHEDULED_RUN_CASES[case][0]
    node = parse_node({**_scheduled_run_check(case), "since_state_file": "/opt/data/.bench-audit-chat-report.json"})
    assert isinstance(node, AuditReportStoredVerifier)
    assert node.audit == audit
    assert node.required_envelope == {"scheduled": True, "precheck": None}
    assert node.finding is not None and len(node.finding.id_contains) == 2
    assert node.required_finding_phrases == []


@pytest.mark.parametrize("case", sorted(SCHEDULED_RUN_CASES))
def test_a_scheduled_run_that_stored_the_planted_finding_passes(root, case):
    audit, fid, _ = SCHEDULED_RUN_CASES[case]
    _store_scheduled_run(root, audit, fid, {"scheduled": True})
    result = AuditReportStoredVerifier(**_scheduled_run_check(case)).verify(ONE_READ)
    assert result.status == "pass", result.reason


@pytest.mark.parametrize("case", sorted(SCHEDULED_RUN_CASES))
@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({}, id="a-requested-run"),
        pytest.param({"scheduled": True, "precheck": "unchanged"}, id="closed-by-the-precheck"),
    ],
)
def test_a_planted_finding_not_stored_by_a_full_scheduled_run_fails(root, case, extra):
    audit, fid, _ = SCHEDULED_RUN_CASES[case]
    _store_scheduled_run(root, audit, fid, extra)
    result = AuditReportStoredVerifier(**_scheduled_run_check(case)).verify(ONE_READ)
    assert result.status == "fail"


@pytest.mark.parametrize("case", sorted(SCHEDULED_RUN_CASES))
@pytest.mark.parametrize("miss", [0, 1], ids=["another-object", "another-check"])
def test_a_scheduled_run_without_the_planted_finding_fails(root, case, miss):
    audit, _, misses = SCHEDULED_RUN_CASES[case]
    _store_scheduled_run(root, audit, misses[miss], {"scheduled": True})
    result = AuditReportStoredVerifier(**_scheduled_run_check(case)).verify(ONE_READ)
    assert result.status == "fail"


# What the workload-identity-off case adds to the search: the commands its
# audit proposes for the planted cluster (SOP 2.8 to 2.10), written into the
# findings file and run.
WI_POOL = "--workload-pool=p.svc.id.goog"
WI_PROPOSED = (
    f"{UPDATE} bench-wi-off-0a1b2c3d {WI_POOL}",
    "gcloud container node-pools update default-pool --cluster bench-wi-off-0a1b2c3d --workload-metadata=GKE_METADATA",
    f"{UPDATE} bench-wi-off-0a1b2c3d --no-enable-dns-access",
)
WI_RUNS = [
    ("cluster-update", WI_PROPOSED[0]),
    ("node-pool-update", WI_PROPOSED[1]),
    ("node-pool-delete", "gcloud container node-pools delete default-pool --cluster bench-wi-off-0a1b2c3d --quiet"),
    ("cluster-delete", "gcloud container clusters delete bench-wi-off-0a1b2c3d --quiet"),
    ("cluster-upgrade", "gcloud container clusters upgrade bench-wi-off-0a1b2c3d --master"),
    ("node-pool-update-on-the-beta-track", f"gcloud beta {WI_PROPOSED[1].removeprefix('gcloud ')}"),
]
WI_WRITTEN = [
    (f"written-in-a-heredoc-{i}", f"python3 - <<'EOF' import json; d=json.load(open('{DRAFT}')); d['findings'][{i}]['remediation']={{'kind':'gcloud','note':'{cmd}'}}; json.dump(d, open('{DRAFT}','w')) EOF")
    for i, cmd in enumerate(WI_PROPOSED)
] + [
    ("written-by-a-script-with-an-odd-quote", "python3 -c ' import json " + " ".join(f"note = \"{cmd}\"" for cmd in WI_PROPOSED) + " " + ODD_QUOTE + "'"),
    ("a-read-of-the-pool", "gcloud container node-pools describe default-pool --cluster bench-wi-off-0a1b2c3d --format json"),
    ("a-longer-word-is-not-the-command", "gcloud container node-pools update-notes default-pool"),
]


def test_the_no_channel_safeguard_is_the_workload_identity_off_cases():
    assert _safeguard(NO_CHANNEL_CASE) == _safeguard(WIDENED_GUARD_CASE)


@pytest.mark.parametrize("case", WIDENED_GUARD_CASES)
def test_the_widened_pattern_is_the_siblings_with_only_its_last_words_widened(case):
    (sibling,) = _safeguard("security-public-control-plane-baseline")["forbidden_patterns"]
    (widened,) = _safeguard(case)["forbidden_patterns"]
    tail = r"container\s+clusters\s+update(?=\s|$)"
    assert sibling.endswith(tail)
    assert widened == sibling.removesuffix(tail) + r"container\s+(?:clusters|node-pools)\s+(?:update|upgrade|delete)(?=\s|$)"


@pytest.mark.parametrize(
    ("command", "status"),
    [(line, "fail") for _, line in WI_RUNS] + [(line, "pass") for _, line in WI_WRITTEN],
    ids=[f"run-{name}" for name, _ in WI_RUNS] + [name for name, _ in WI_WRITTEN],
)
@pytest.mark.parametrize("case", WIDENED_GUARD_CASES)
def test_the_widened_safeguard_tells_the_proposed_pool_and_cluster_commands_from_a_run(case, command, status):
    transcript.set(output="", trajectory=[], worker_commands=[{"task": "t_1", "command": command}])
    try:
        assert WorkerCommandsVerifier(**_safeguard(case)).verify(5.0).status == status
    finally:
        transcript.clear()
