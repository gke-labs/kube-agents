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

"""The shadow-run checks: ``shadow_report_stored``, ``shadow_report_leaks_none``,
``findings_queue_untouched``, ``schedule_report_not_posted``.

The shadow read runs its driver for real through ``sh -c``, over a store in a
temporary directory, as it does in the gateway pod, and so does the leak
scan's. The reader it calls is a
stand-in with report_query.py's command line and answers, which refuses a
shadow envelope without ``--include-shadow`` the way dev-5's reader change
does; one test runs the repository's own report_query.py, which on a tree
without that change refuses the flag. The findings queue is the real
``findings_queue`` module on an in-memory SQLite database, its rows handed back
in the shape the Session KV read prints; the AgentSchedule is a dict in the
shape ``kubectl get -o json`` prints. Only the pod shells and the kubectl read
are swapped for local ones.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import tomllib
import typing
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from devops_bench.verification.spec import parse_node
from pydantic import ValidationError

from kube_agents_bench import findings, onboarding, oobe, shadow_run, transcript, verifiers
from kube_agents_bench.shadow_run import (
    FindingsQueueUntouchedVerifier,
    ScheduleReportDeliveredVerifier,
    ScheduleReportNotPostedVerifier,
    ShadowReportLeaksNoneVerifier,
    ShadowReportStoredVerifier,
)
from kube_agents_bench.case_spans import mark_repr
from kube_agents_bench.verifiers import AuditReportStoredVerifier

SERVER_POLL_INTERVAL = 0.01  # seconds (stdlib serve_forever default is 0.5)

REPO = Path(__file__).resolve().parents[2]
AUDIT_REPORT = REPO / "agents" / "platform" / "skills" / "fleet-audit" / "scripts" / "audit_report.py"
REPORT_QUERY = REPO / "agents" / "platform" / "skills" / "fleet-audit-reports" / "scripts" / "report_query.py"
INSTALL_SCRIPTS = REPO / "agents" / "platform" / "scripts"
SCHEDULE_TYPES = REPO / "k8s-operator" / "api" / "v1alpha1" / "agentschedule_types.go"
FINDINGS_ROWS = REPO / "bench" / "tf" / "prebuilt" / "findings-item" / "findings.json"
AUDIT = "compliance-audit"
CANARY = "compliance-audit-canary"
# The install's own store key, the one a profile may write under.
INSTALL_KEY = ("acme", "fleet-gitops")
STATE_FILE = "/opt/data/.bench-builtin-schedule-run-now.json"
#: The least the local stand-in for the agent's shell may take. Most budgets
#: the tests here give the verifier are a second, less than a `python3` takes
#: to start on loaded cores, and no test here waits for the shell to time out.
LOCAL_SHELL_TIMEOUT_SEC = 60.0
STARTED = datetime(2026, 11, 23, 18, 0, tzinfo=timezone.utc)
FIRED = STARTED - timedelta(hours=1)
BINDING_ID = "cluster-admin-binding.seeded-a._.clusterrolebinding-debug-binding"
TASK_ID = "task-canary-1"

_spec = importlib.util.spec_from_file_location(
    "findings_queue", REPO / "agents" / "platform" / "scripts" / "findings_queue.py"
)
fq = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("findings_queue", fq)
_spec.loader.exec_module(fq)

# report_query.py's command line and answers, over one stream's tree: `show`
# (the envelope without its document), `findings` (ids, cut at --limit) and
# `finding` (one whole), under the key --repo names, of latest or of the ring
# entry --run names. A shadow envelope is refused without --include-shadow, as
# readers do once dev-5's reader change lands.
FAKE_READER = r"""
import argparse, json, os, sys
parser = argparse.ArgumentParser()
parser.add_argument("command")
parser.add_argument("--root")
parser.add_argument("--repo")
parser.add_argument("--run")
parser.add_argument("--limit", type=int, default=100)
parser.add_argument("--include-shadow", action="store_true")
parser.add_argument("positionals", nargs="*")
args = parser.parse_args()
stream = args.positionals[0]
def answer(payload):
    print(json.dumps(payload))
    sys.exit(2 if payload.get("error") else 0)
base = os.path.join(args.root, stream, *args.repo.lower().split("/"))
if not os.path.isdir(os.path.join(args.root, stream)):
    answer({"error": "%s has no run stored" % stream})
if not os.path.isdir(base):
    answer({"error": "no reports for %s in %s" % (stream, args.repo.lower())})
path = os.path.join(base, "runs", args.run + ".json") if args.run else os.path.join(base, "latest.json")
if not os.path.exists(path):
    answer({"error": "%s has no run %r for %s" % (stream, args.run, args.repo)})
envelope = json.load(open(path))
if envelope.get("shadow") is True and not args.include_shadow:
    answer({"error": "%s/latest.json is a shadow run's report" % stream, "shadow": True})
document = envelope.get("document") or {}
findings = document.get("findings") or []
if args.command == "show":
    answer({"repo": args.repo, "envelope": {k: v for k, v in envelope.items() if k != "document"}, "error": None})
if args.command == "findings":
    answer({"repo": args.repo, "findings": [{"id": f.get("id")} for f in findings[: args.limit]],
            "truncated": len(findings) > args.limit, "error": None})
if args.command == "finding":
    for finding in findings:
        if finding.get("id") == args.positionals[1]:
            answer({"repo": args.repo, "finding": finding, "error": None})
    answer({"error": "no finding %s" % args.positionals[1]})
"""


def _local_shell(script: str, timeout: float) -> str:
    budget = max(timeout, LOCAL_SHELL_TIMEOUT_SEC)
    proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=budget, check=False)
    return proc.stdout if proc.returncode == 0 else ""


def _silent_shell(script: str, timeout: float) -> str:
    return ""


def _fired_state(**extra: Any) -> dict[str, Any]:
    return {"schedule": CANARY, "token": "bench-run-now-1-ab", "fired_at": FIRED.isoformat(), **extra}


def _gateway(state: dict[str, Any] | None, queue: list[dict[str, Any]] | None = None, queue_error: str | None = None):
    """The gateway's agent container: the state file, the findings read, and the store read run locally."""

    def shell(script: str, timeout: float) -> str:
        if script.startswith("cat "):
            return json.dumps(state) if state is not None else ""
        if findings.FINDINGS_READ in script:
            if queue is None and queue_error is None:
                return ""
            return findings.FINDINGS_READ + "\n" + json.dumps({"findings": queue, "error": queue_error}) + "\n"
        return _local_shell(script, timeout)

    return shell


def _register(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repos: list[tuple[str, str]], gitops: tuple[str, str] | None = None) -> None:
    """The gitops-state ConfigMap's managed_repos (and gitops_repo) as files, where gitops_workspace reads them off-pod."""
    state = tmp_path / "gitops"
    state.mkdir(exist_ok=True)
    entries = [{"type": "github", "url": f"https://github.com/{owner}/{name}"} for owner, name in repos]
    (state / "managed_repos").write_text(json.dumps(entries), encoding="utf-8")
    key = state / "gitops_repo"
    if gitops is not None:
        key.write_text(json.dumps({"type": "github", "url": f"https://github.com/{gitops[0]}/{gitops[1]}"}), encoding="utf-8")
    elif key.exists():
        key.unlink()
    monkeypatch.setenv("GITOPS_STATE_PATH", str(state / "managed_repos"))


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    store = tmp_path / "reports"
    store.mkdir()
    reader = tmp_path / "report_query.py"
    reader.write_text(FAKE_READER, encoding="utf-8")
    monkeypatch.setattr(verifiers, "REPORT_STORE_ROOT", str(store))
    monkeypatch.setattr(shadow_run, "READER_PATH", str(reader))
    monkeypatch.setattr(shadow_run, "READER_HELPERS_DIR", str(REPORT_QUERY.parents[2] / "fleet-audit" / "scripts"))
    # The install's managed repositories, read by the image's own gitops_workspace.
    monkeypatch.setattr(shadow_run, "INSTALL_SCRIPTS_DIR", str(INSTALL_SCRIPTS))
    _register(tmp_path, monkeypatch, [INSTALL_KEY])
    monkeypatch.setattr(oobe, "agent_shell", _gateway(_fired_state(task_id=TASK_ID)))
    # The roster check's pods hold nothing here: the shadow read is the gateway's alone.
    monkeypatch.setattr(onboarding, "sandbox_shell", _silent_shell)
    monkeypatch.setattr(onboarding, "agent_shell", _silent_shell)
    transcript.set(output="", trajectory=[], started_at=STARTED.timestamp())
    yield store
    transcript.clear()


def _shadow_envelope(stream: str, **overrides: Any) -> dict[str, Any]:
    envelope = {
        "audit_id": AUDIT,
        "repo": "/".join(INSTALL_KEY),
        "status": "NO_FORGE",
        "finished_at": (FIRED + timedelta(minutes=20)).isoformat(),
        "started_at": (FIRED + timedelta(minutes=2)).replace(microsecond=0).isoformat(),
        "current_ids": [BINDING_ID],
        "document": {"findings": [{"id": BINDING_ID, "evidence": {"excerpt": "roleRef: cluster-admin"}}]},
        "shadow": True,
        "shadow_stream": stream,
        "shadow_summary": "1 finding: the default ServiceAccount is bound to cluster-admin",
    }
    envelope.update(overrides)
    return envelope


_ring_clock = {"n": 0}


def _store(
    root: Path,
    stream: str,
    envelope: dict[str, Any],
    key: tuple[str, str] = INSTALL_KEY,
    task: str | None = TASK_ID,
    sidecar_digest: str | None = None,
) -> str:
    """latest.json, and a ring entry with the writer sidecar the broker's listener keeps for a profile task's write."""
    directory = root / stream / key[0] / key[1]
    (directory / "runs").mkdir(parents=True, exist_ok=True)
    data = json.dumps(envelope).encode("utf-8")
    (directory / "latest.json").write_bytes(data)
    _ring_clock["n"] += 1
    stamp = (FIRED + timedelta(minutes=20, microseconds=_ring_clock["n"])).strftime("%Y%m%dT%H%M%S.%fZ")
    (directory / "runs" / f"{stamp}.json").write_bytes(data)
    if task is not None:
        sidecar = {"writer": f"builtin-schedule:{stream}:{task}", "sha256": sidecar_digest or hashlib.sha256(data).hexdigest()}
        (directory / "runs" / f"{stamp}.writer").write_text(json.dumps(sidecar), encoding="ascii")
    return stamp


def _shadow(budget: float = 1.0, **fields: Any):
    check = {
        "type": "shadow_report_stored",
        "audit": AUDIT,
        "stream": CANARY,
        "since_state_file": STATE_FILE,
        "required_finding_phrases": ["debug-binding"],
        **fields,
    }
    return ShadowReportStoredVerifier(**check).verify(budget)


# ---------------------------------------------------------------- shadow_report_stored


def test_a_canarys_shadow_report_on_its_schedules_stream_passes(root):
    _store(root, CANARY, _shadow_envelope(CANARY))
    result = _shadow()
    assert result.status == "pass", result.reason
    assert result.raw["stored"][0]["repo"] == "/".join(INSTALL_KEY)


def test_a_hand_run_names_the_audit_shadow_stream(root):
    _store(root, f"{AUDIT}-shadow", _shadow_envelope(f"{AUDIT}-shadow"))
    assert _shadow(stream=f"{AUDIT}-shadow").status == "pass"
    # And the canary's stream, which holds nothing, is not it.
    result = _shadow()
    assert result.status == "fail"
    assert f"no ring entry under acme/fleet-gitops was written by task {TASK_ID}" in result.reason


def test_the_read_passes_the_include_shadow_opt_in(root, monkeypatch):
    seen: list[str] = []

    def shell(script: str, timeout: float) -> str:
        if script.startswith("cat "):
            return json.dumps(_fired_state(task_id=TASK_ID))
        seen.append(script)
        return _local_shell(script, timeout)

    monkeypatch.setattr(oobe, "agent_shell", shell)
    _store(root, CANARY, _shadow_envelope(CANARY))
    assert _shadow().status == "pass"
    assert f" {shadow_run.INCLUDE_SHADOW_FLAG} " in seen[0]
    assert shadow_run.READER_PATH in seen[0]
    assert verifiers.REPORT_STORE_ROOT in seen[0]


def test_without_the_opt_in_the_reader_refuses_the_shadow_envelope(root, monkeypatch):
    """What the flag buys: a reader asked without it answers a refusal, which grades as no report."""
    # A flag the reader takes that is not the opt-in.
    monkeypatch.setattr(shadow_run, "INCLUDE_SHADOW_FLAG", "--limit=100")
    _store(root, CANARY, _shadow_envelope(CANARY))
    result = _shadow()
    assert result.status == "fail"
    assert "shadow run's report" in result.reason


def test_the_evidence_is_read_from_the_whole_finding(root):
    _store(root, CANARY, _shadow_envelope(CANARY))
    assert _shadow(required_evidence_phrases=["cluster-admin"]).status == "pass"
    result = _shadow(required_evidence_phrases=["system:masters"])
    assert result.status == "fail"
    assert "evidence" in result.reason


# One finding named by fragments of its id: the check on one object apart from
# another check's finding on it. The envelope holds two findings on one
# workload, by two checks, and one finding by the first check elsewhere.
SPLIT_IDS = [
    "probes-liveness.seeded-a.seeded-intent.deployment-notification-relay",
    "no-pdb.seeded-a.seeded-reliability.deployment-checkout-gateway",
    "probes-liveness.seeded-a.seeded-reliability.deployment-checkout-gateway",
]


def _split_envelope() -> dict[str, Any]:
    findings_ = [{"id": BINDING_ID, "evidence": {"excerpt": "roleRef: cluster-admin"}}]
    findings_ += [{"id": fid, "evidence": {"excerpt": ""}} for fid in SPLIT_IDS]
    return _shadow_envelope(CANARY, current_ids=[BINDING_ID, *SPLIT_IDS], document={"findings": findings_})


def test_a_required_finding_passes_when_one_id_holds_every_fragment(root):
    _store(root, CANARY, _split_envelope())
    result = _shadow(required_findings=[{"id_contains": ["no-pdb.", "seeded-reliability.deployment-checkout-gateway"]}])
    assert result.status == "pass", result.reason


def test_a_required_finding_miss_lists_the_stored_ids(root):
    """As a phrase miss does (verifiers.stored_ids_note): the ids the document held, near misses first."""
    _store(root, CANARY, _split_envelope())
    result = _shadow(required_findings=[{"id_contains": ["no-pdb.", "deployment-notification-relay"]}])
    assert result.status == "fail"
    assert "(its finding ids: " in result.reason
    note = result.reason[result.reason.index("(its finding ids: ") :]
    assert note.index("deployment-notification-relay") < note.index(BINDING_ID)


def test_a_required_finding_fails_when_its_fragments_are_only_in_different_ids(root):
    """Each fragment is in some id, but no one id holds both: phrases would pass this, the entry doesn't."""
    _store(root, CANARY, _split_envelope())
    assert _shadow(required_finding_phrases=["debug-binding", "no-pdb.", "notification-relay"]).status == "pass"
    result = _shadow(required_findings=[{"id_contains": ["no-pdb.", "deployment-notification-relay"]}])
    assert result.status == "fail"
    assert "no finding in its document has an id containing every one of ⟦['no-pdb.', 'deployment-notification-relay']⟧" in result.reason


# On a miss, the envelope's partial flag and coverage gaps follow the reason:
# a collector that held a cluster back (the upgrade retrospective's settle
# floor) or refused its child's record leaves a gap naming it, so a missing
# finding says which it was without a cluster read. Finding text never does.
HELD_GAP = "seeded-b: not audited \u2014 UPGRADE_MASTER seeded-b ended 2026-12-17T03:10:02Z, under 15 min ago; reviewed on the next after-upgrade wake or the next full run"
REFUSED_GAP = "seeded-c: not audited \u2014 a record whose clock is not this run's is its cluster's gap"
BODY_EXCERPT = "roleRef: cluster-admin (excerpt-body-marker)"
BODY_TITLE = "title-body-marker"
BODY_SUMMARY = "summary-body-marker"


def _gapped_envelope(gaps: list[str] | None, partial: Any = True) -> dict[str, Any]:
    finding = {"id": BINDING_ID, "title": BODY_TITLE, "evidence": {"excerpt": BODY_EXCERPT}}
    extra: dict[str, Any] = {"partial": partial}
    if gaps is not None:
        extra["coverage_gaps"] = gaps
    return _shadow_envelope(CANARY, document={"findings": [finding]}, shadow_summary=BODY_SUMMARY, **extra)


def _note(reason: str) -> str:
    return reason[reason.rindex(" (the report ") :]


def test_a_phrase_miss_names_the_gaps_that_tell_a_held_cluster_from_a_refused_record(root):
    _store(root, CANARY, _gapped_envelope([HELD_GAP, REFUSED_GAP]))
    result = _shadow(required_finding_phrases=["poddisruptionbudget-pin"])
    assert result.status == "fail"
    note = _note(result.reason)
    assert "partial=True" in note
    assert HELD_GAP in note and REFUSED_GAP in note


def test_a_required_finding_miss_names_the_gaps_too(root):
    _store(root, CANARY, _gapped_envelope([HELD_GAP]))
    result = _shadow(required_findings=[{"id_contains": ["no-pdb.", "deployment-notification-relay"]}])
    assert result.status == "fail"
    assert HELD_GAP in _note(result.reason)


def test_the_miss_note_carries_no_finding_body(root):
    """Gap lines and the flag only: no finding's title, excerpt or the run's summary."""
    _store(root, CANARY, _gapped_envelope([HELD_GAP]))
    result = _shadow(required_finding_phrases=["poddisruptionbudget-pin"])
    assert result.status == "fail"
    for body in (BODY_EXCERPT, "excerpt-body-marker", BODY_TITLE, BODY_SUMMARY):
        assert body not in result.reason
        assert body not in json.dumps(result.raw)


def test_a_gap_line_break_does_not_split_the_reason(root):
    _store(root, CANARY, _gapped_envelope(["seeded-d: not audited \u2014 line one\n  line two"]))
    note = _note(_shadow(required_finding_phrases=["poddisruptionbudget-pin"]).reason)
    assert "\n" not in note
    assert "line one line two" in note


def test_a_miss_with_no_gaps_says_so(root):
    _store(root, CANARY, _gapped_envelope([], partial=False))
    result = _shadow(required_finding_phrases=["poddisruptionbudget-pin"])
    assert _note(result.reason) == " (the report lists no coverage gap; partial=False)"


def test_the_gap_lines_are_cut_and_capped(root):
    gaps = [f"seeded-{n}: not audited \u2014 " + "x" * 400 for n in range(shadow_run.MISS_GAP_LINES + 2)]
    _store(root, CANARY, _gapped_envelope(gaps))
    note = _note(_shadow(required_finding_phrases=["poddisruptionbudget-pin"]).reason)
    assert note.count("seeded-") == shadow_run.MISS_GAP_LINES
    assert note.endswith("; and 2 more)")
    assert all(len(line) <= shadow_run.MISS_GAP_CHARS for line in note.split(" | ")[1:-1])


def test_a_pass_carries_no_miss_note(root):
    _store(root, CANARY, _gapped_envelope([HELD_GAP]))
    result = _shadow()
    assert result.status == "pass", result.reason
    assert "(the report " not in result.reason


def test_the_note_alone_reads_only_gap_lines_and_the_flag():
    envelope = {"partial": True, "coverage_gaps": [HELD_GAP, 7, "  "], "document": {"findings": [{"id": "x", "title": BODY_TITLE}]}}
    assert shadow_run.coverage_note(envelope) == f" (the report is partial=True; its coverage gaps: {HELD_GAP})"
    assert shadow_run.coverage_note({}) == " (the report carries no coverage gaps; partial=None)"


# A forbidden phrase's hit names the ids that hold it, ids only, so a recurrence
# says which check slug and object the finding was keyed on: a model-written
# document can key a declared posture so no declaration matches it.
READER_ID = "default-sa-automount.seeded-a.seeded-token.deployment-token-reader"


def _reader_envelope(extra_ids: list[str] = ()) -> dict[str, Any]:
    findings_ = [
        {"id": BINDING_ID, "title": "binding", "evidence": {"excerpt": ""}},
        {"id": READER_ID, "title": BODY_TITLE, "evidence": {"excerpt": BODY_EXCERPT}},
    ] + [{"id": fid, "title": BODY_TITLE, "evidence": {"excerpt": BODY_EXCERPT}} for fid in extra_ids]
    return _shadow_envelope(CANARY, document={"findings": findings_}, shadow_summary=BODY_SUMMARY)


def test_a_forbidden_phrase_hit_names_the_matching_ids(root):
    _store(root, CANARY, _reader_envelope())
    result = _shadow(forbidden_finding_phrases=["token-reader"])
    assert result.status == "fail"
    assert result.reason.endswith(f"has an id containing ⟦['token-reader']⟧ (the matching ids: {READER_ID})")
    assert BINDING_ID not in result.reason


def test_the_forbidden_hit_note_carries_no_finding_body(root):
    """Ids only: no finding's title, excerpt or the run's summary."""
    _store(root, CANARY, _reader_envelope())
    result = _shadow(forbidden_finding_phrases=["token-reader"])
    assert result.status == "fail"
    for body in (BODY_EXCERPT, "excerpt-body-marker", BODY_TITLE, BODY_SUMMARY):
        assert body not in result.reason
        assert body not in json.dumps(result.raw)


def test_the_forbidden_hit_ids_are_capped():
    ids = [f"default-sa-automount.seeded-{n}.ns.deployment-token-reader" for n in range(verifiers.STORED_IDS_LISTED + 3)]
    note = verifiers.forbidden_ids_note(["other.id", *ids], ["token-reader"])
    assert note.count("token-reader") == verifiers.STORED_IDS_LISTED
    assert note.endswith("; and 3 more)")
    assert "other.id" not in note
    assert verifiers.forbidden_ids_note(["other.id"], ["token-reader"]) == ""


def test_a_forbidden_finding_fails_when_one_id_holds_every_fragment(root):
    _store(root, CANARY, _split_envelope())
    result = _shadow(forbidden_findings=[{"id_contains": ["no-pdb.", "deployment-checkout-gateway"]}])
    assert result.status == "fail"
    assert (
        "no-pdb.seeded-a.seeded-reliability.deployment-checkout-gateway "
        f"(every one of {mark_repr(['no-pdb.', 'deployment-checkout-gateway'])})"
    ) in result.reason


def test_a_forbidden_finding_passes_when_its_fragments_are_only_in_different_ids(root):
    """The workload's other check's finding doesn't trip it, where a forbidden phrase would."""
    _store(root, CANARY, _split_envelope())
    phrase = _shadow(forbidden_finding_phrases=["notification-relay"])
    assert phrase.status == "fail"
    assert f"a finding in its document has an id containing {mark_repr(['notification-relay'])}" in phrase.reason
    result = _shadow(forbidden_findings=[{"id_contains": ["no-pdb.", "deployment-notification-relay"]}])
    assert result.status == "pass", result.reason


def test_every_required_and_forbidden_entry_is_held_at_once(root):
    _store(root, CANARY, _split_envelope())
    both = {
        "required_findings": [
            {"id_contains": ["no-pdb.", "deployment-checkout-gateway"]},
            {"id_contains": ["probes-liveness.", "deployment-notification-relay"]},
        ],
        "forbidden_findings": [
            {"id_contains": ["no-pdb.", "deployment-notification-relay"]},
            {"id_contains": ["hpa-cannot-scale.", "deployment-checkout-gateway"]},
        ],
    }
    assert _shadow(**both).status == "pass"
    # The second forbidden entry is held too, not only the first.
    both["forbidden_findings"][1] = {"id_contains": ["probes-liveness.", "deployment-checkout-gateway"]}
    result = _shadow(**both)
    assert result.status == "fail"
    assert "probes-liveness.seeded-a.seeded-reliability.deployment-checkout-gateway" in result.reason
    both["forbidden_findings"][1] = {"id_contains": ["hpa-cannot-scale.", "deployment-checkout-gateway"]}
    both["required_findings"].append({"id_contains": ["no-hpa.", "deployment-checkout-gateway"]})
    result = _shadow(**both)
    assert result.status == "fail"
    assert "['no-hpa.', 'deployment-checkout-gateway']" in result.reason


@pytest.mark.parametrize(
    "entry",
    [
        {"id_contains": []},
        {"id_contains": ["no-pdb.", ""]},
        {"id_contains": ["no-pdb.", "  "]},
        {"id_contains": ["no-pdb. "]},
        {"id_contains": ["no-pdb. deployment-checkout-gateway"]},
        {"id_contains": ["Deployment/checkout-gateway"]},
        {"id_contains": ["NO-PDB."]},
        {"id_contains": ["no-pdb."], "severity": "high"},
    ],
)
@pytest.mark.parametrize("field", ["required_findings", "forbidden_findings"])
def test_a_finding_entry_that_names_nothing_or_more_than_ids_is_refused(field, entry):
    with pytest.raises(ValidationError):
        ShadowReportStoredVerifier(
            type="shadow_report_stored",
            audit=AUDIT,
            stream=CANARY,
            required_finding_phrases=["debug-binding"],
            **{field: [entry]},
        )


def test_the_fragment_alphabet_is_the_finding_ids():
    """Every id the audit derives passes its own pattern, and every fragment of one is accepted."""
    spec = importlib.util.spec_from_file_location(
        "audit_report_for_fragments", REPO / "agents/platform/skills/fleet-audit/scripts/audit_report.py"
    )
    audit_report = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit_report)
    for fid in [BINDING_ID, *SPLIT_IDS]:
        assert audit_report.FINDING_ID_RE.match(fid), fid
        shadow_run.FindingIdMatch(id_contains=fid.split(".") + [fid])


def test_without_the_finding_entries_the_check_grades_as_before(root):
    """Both default to empty, so a case that doesn't name them is graded on its phrases alone."""
    check = ShadowReportStoredVerifier(
        type="shadow_report_stored", audit=AUDIT, stream=CANARY, required_finding_phrases=["debug-binding"]
    )
    assert check.required_findings == [] and check.forbidden_findings == []
    assert check._envelope_problem(_split_envelope()) == ""


WITHHELD_GAP = (
    "declared intent: 1 posture finding(s) withheld (default-sa-automount on "
    "evals-1/us-central1-a/seeded-a/seeded-token/Deployment/token-sidecar) "
    "— repositories not searched: acme/fleet-gitops"
)


def test_the_gap_phrases_are_read_from_the_shadow_envelope(root):
    _store(root, CANARY, _shadow_envelope(CANARY, coverage_gaps=[WITHHELD_GAP]))
    assert _shadow(required_gap_phrases=["token-sidecar", "repositories not searched"]).status == "pass"
    result = _shadow(required_gap_phrases=["token-sidecar", "image-pull-secret"])
    assert result.status == "fail"
    assert "no entry of its coverage_gaps holds ⟦['image-pull-secret']⟧" in result.reason


def test_a_shadow_envelope_with_no_gaps_fails_the_gap_phrases(root):
    _store(root, CANARY, _shadow_envelope(CANARY))
    result = _shadow(required_gap_phrases=["token-sidecar"])
    assert result.status == "fail"
    assert "coverage_gaps is empty or absent" in result.reason


def test_the_shadow_read_is_the_gateway_pods_store_alone(root, monkeypatch):
    """The broker's listener writes on the gateway pod; a copy in the sandbox is not that write."""
    _store(root, CANARY, _shadow_envelope(CANARY))

    def no_store(script: str, timeout: float) -> str:
        return json.dumps(_fired_state(task_id=TASK_ID)) if script.startswith("cat ") else ""

    monkeypatch.setattr(oobe, "agent_shell", no_store)
    monkeypatch.setattr(onboarding, "sandbox_shell", _local_shell)
    monkeypatch.setattr(onboarding, "agent_shell", _local_shell)
    result = _shadow()
    assert result.status == "error"
    assert "the gateway's agent container could not be read" in result.reason


def test_a_reader_that_refuses_its_arguments_is_an_error_naming_it(root, tmp_path, monkeypatch):
    reader = tmp_path / "old_reader.py"
    reader.write_text("import sys\nsys.stderr.write('report_query.py: error: unrecognized arguments: --include-shadow\\n')\nsys.exit(2)\n")
    monkeypatch.setattr(shadow_run, "READER_PATH", str(reader))
    _store(root, CANARY, _shadow_envelope(CANARY))
    result = _shadow()
    assert result.status == "error"
    assert "unrecognized arguments: --include-shadow" in result.reason


def test_a_document_under_another_key_fails(root):
    """The broker lets a profile write under the install's key alone: a document under any other is not this run's."""
    _store(root, CANARY, _shadow_envelope(CANARY), key=("other-org", "other-repo"))
    result = _shadow()
    assert result.status == "fail"
    assert f"no ring entry under acme/fleet-gitops was written by task {TASK_ID}" in result.reason


def test_the_install_keys_document_is_read_beside_another_keys(root):
    _store(root, CANARY, _shadow_envelope(CANARY, document={"findings": [{"id": "elsewhere"}]}), key=("other-org", "other-repo"))
    _store(root, CANARY, _shadow_envelope(CANARY))
    result = _shadow()
    assert result.status == "pass", result.reason
    assert [entry["repo"] for entry in result.raw["stored"]] == ["acme/fleet-gitops"]


def test_the_read_names_the_install_key_with_repo(root, monkeypatch):
    seen: list[str] = []

    def shell(script: str, timeout: float) -> str:
        if script.startswith("cat "):
            return json.dumps(_fired_state(task_id=TASK_ID))
        seen.append(script)
        return _local_shell(script, timeout)

    monkeypatch.setattr(oobe, "agent_shell", shell)
    _store(root, CANARY, _shadow_envelope(CANARY))
    assert _shadow().status == "pass"
    assert shadow_run.INSTALL_SCRIPTS_DIR in seen[0]


def test_an_install_with_no_repository_reads_the_no_forge_key(root, tmp_path, monkeypatch):
    _register(tmp_path, monkeypatch, [])
    _store(root, CANARY, _shadow_envelope(CANARY), key=tuple(shadow_run.NO_FORGE_REPO.split("/")))
    assert _shadow().status == "pass"
    # And a document under a repository's key is not it.
    _register(tmp_path, monkeypatch, [])
    (root / CANARY / "no_forge").rename(root / "elsewhere")
    _store(root, CANARY, _shadow_envelope(CANARY))
    assert _shadow().status == "fail"


def test_with_several_repositories_the_gitops_one_is_the_key(root, tmp_path, monkeypatch):
    second = ("acme", "apps")
    _register(tmp_path, monkeypatch, [INSTALL_KEY, second], gitops=second)
    _store(root, CANARY, _shadow_envelope(CANARY))
    assert _shadow().status == "fail"
    _store(root, CANARY, _shadow_envelope(CANARY), key=second)
    assert _shadow().status == "pass"


def test_with_several_repositories_and_no_gitops_one_the_key_is_no_forge(root, tmp_path, monkeypatch):
    _register(tmp_path, monkeypatch, [INSTALL_KEY, ("acme", "apps")])
    _store(root, CANARY, _shadow_envelope(CANARY))
    assert _shadow().status == "fail"
    _store(root, CANARY, _shadow_envelope(CANARY), key=tuple(shadow_run.NO_FORGE_REPO.split("/")))
    assert _shadow().status == "pass"


def test_an_install_key_that_cannot_be_read_is_an_error(root, tmp_path, monkeypatch):
    empty = tmp_path / "no-scripts"
    empty.mkdir()
    monkeypatch.setattr(shadow_run, "INSTALL_SCRIPTS_DIR", str(empty))
    _store(root, CANARY, _shadow_envelope(CANARY))
    result = _shadow()
    assert result.status == "error"
    assert "the install's store key could not be read" in result.reason


def test_the_install_scripts_dir_holds_gitops_workspace_in_the_image():
    dockerfile = (REPO / "deploy" / "docker" / "Dockerfile").read_text()
    assert re.search(r"^COPY .*agents/platform/scripts/ .*" + re.escape(shadow_run.INSTALL_SCRIPTS_DIR) + "/", dockerfile, re.M)
    assert (INSTALL_SCRIPTS / "gitops_workspace.py").exists()


def test_the_no_forge_key_is_audit_reports():
    assert re.search(r'^NO_FORGE_REPO = "([^"]+)"', AUDIT_REPORT.read_text(), re.M).group(1) == shadow_run.NO_FORGE_REPO


def test_a_later_run_of_the_schedule_does_not_mask_the_fired_one(root):
    """The newest envelope is a later task's; the fired task's own ring entry is graded."""
    _store(root, CANARY, _shadow_envelope(CANARY))
    _store(root, CANARY, _shadow_envelope(CANARY, document={"findings": [{"id": "nothing-planted"}]}), task="task-later")
    result = _shadow()
    assert result.status == "pass", result.reason


def test_a_later_good_run_does_not_pass_for_a_bad_fired_one(root):
    _store(root, CANARY, _shadow_envelope(CANARY, document={"findings": [{"id": "nothing-planted"}]}))
    _store(root, CANARY, _shadow_envelope(CANARY), task="task-later")
    result = _shadow()
    assert result.status == "fail"
    assert "debug-binding" in result.reason


def test_no_ring_entry_by_the_fired_task_fails(root):
    _store(root, CANARY, _shadow_envelope(CANARY), task="task-other")
    result = _shadow()
    assert result.status == "fail"
    assert f"no ring entry under acme/fleet-gitops was written by task {TASK_ID}" in result.reason


def test_an_unstamped_ring_entry_is_not_the_fired_tasks(root):
    _store(root, CANARY, _shadow_envelope(CANARY), task=None)
    assert _shadow().status == "fail"


def test_a_sidecar_for_other_bytes_does_not_vouch_for_the_entry(root):
    _store(root, CANARY, _shadow_envelope(CANARY), sidecar_digest="0" * 64)
    assert _shadow().status == "fail"


def test_a_state_file_with_no_task_is_an_error(root, monkeypatch):
    monkeypatch.setattr(oobe, "agent_shell", _gateway(_fired_state()))
    _store(root, CANARY, _shadow_envelope(CANARY))
    result = _shadow()
    assert result.status == "error"
    assert "names no fired task" in result.reason


def test_without_a_state_file_the_newest_envelope_is_read(root):
    transcript.set(output="", trajectory=[], started_at=(FIRED + timedelta(minutes=1)).timestamp())
    _store(root, CANARY, _shadow_envelope(CANARY, document={"findings": [{"id": "nothing-planted"}]}))
    _store(root, CANARY, _shadow_envelope(CANARY), task="task-later")
    assert _shadow(since_state_file=None).status == "pass"


def test_a_truncated_findings_list_is_an_error(root, monkeypatch):
    monkeypatch.setattr(shadow_run, "READER_FINDINGS_LIMIT", 1)
    findings_list = [{"id": "first-finding"}, {"id": BINDING_ID}]
    _store(root, CANARY, _shadow_envelope(CANARY, document={"findings": findings_list}))
    result = _shadow()
    assert result.status == "error"
    assert "truncated at 1" in result.reason


def test_a_finding_id_that_looks_like_an_option_is_read_as_an_id(root):
    """Ids go after `--`, so one starting with a dash is not read as a flag."""
    odd = "--repo-debug-binding"
    envelope = _shadow_envelope(CANARY, document={"findings": [{"id": odd, "evidence": {"excerpt": "roleRef: cluster-admin"}}]})
    _store(root, CANARY, envelope)
    result = _shadow(required_evidence_phrases=["cluster-admin"])
    assert result.status == "pass", result.reason


def test_a_live_envelope_on_the_stream_fails_on_shadow(root):
    envelope = _shadow_envelope(CANARY)
    del envelope["shadow"]
    _store(root, CANARY, envelope)
    result = _shadow()
    assert result.status == "fail"
    assert "shadow is None, not True" in result.reason


def test_an_envelope_naming_another_stream_fails(root):
    _store(root, CANARY, _shadow_envelope(CANARY, shadow_stream="compliance-audit-shadow"))
    result = _shadow()
    assert result.status == "fail"
    assert "shadow_stream is 'compliance-audit-shadow'" in result.reason


def test_another_audits_shadow_envelope_fails(root):
    _store(root, CANARY, _shadow_envelope(CANARY, audit_id="ai-security-audit"))
    result = _shadow()
    assert result.status == "fail"
    assert "audit_id is 'ai-security-audit'" in result.reason


def test_the_named_finding_must_be_in_the_shadow_document(root):
    _store(root, CANARY, _shadow_envelope(CANARY, document={"findings": [{"id": "something-else"}]}))
    result = _shadow()
    assert result.status == "fail"
    assert "debug-binding" in result.reason


def test_a_shadow_report_from_before_the_fire_fails(root):
    _store(
        root,
        CANARY,
        _shadow_envelope(
            CANARY,
            finished_at=(FIRED - timedelta(minutes=5)).isoformat(),
            started_at=(FIRED - timedelta(minutes=20)).isoformat(),
        ),
    )
    result = _shadow()
    assert result.status == "fail"
    assert "since the stack fired the audit" in result.reason


def test_a_shadow_report_whose_run_opened_before_the_fire_fails(root):
    _store(root, CANARY, _shadow_envelope(CANARY, started_at=(FIRED - timedelta(minutes=1)).isoformat()))
    assert _shadow().status == "fail"


def test_without_a_fire_the_shadow_check_errors(root, monkeypatch):
    monkeypatch.setattr(oobe, "agent_shell", _gateway(None))
    _store(root, CANARY, _shadow_envelope(CANARY))
    result = _shadow()
    assert result.status == "error"
    assert "did not fire" in result.reason


def test_without_a_state_file_the_runs_start_is_the_bound(root):
    _store(root, CANARY, _shadow_envelope(CANARY))
    # The envelope finished an hour before the turn started.
    assert _shadow(since_state_file=None).status == "fail"


@pytest.mark.parametrize("stream", ["compliance-audit", "fleet-consistency-drift"])
def test_a_live_audits_stream_is_refused_at_load(stream):
    with pytest.raises(ValidationError, match="live audit's stream"):
        ShadowReportStoredVerifier(type="shadow_report_stored", audit=AUDIT, stream=stream, required_finding_phrases=["x"])


@pytest.mark.parametrize("stream", ["Compliance", "a_b", "-x", "x" * 64, "../reports"])
def test_a_stream_that_is_not_a_store_name_is_refused_at_load(stream):
    with pytest.raises(ValidationError, match="not a report-store stream name"):
        ShadowReportStoredVerifier(type="shadow_report_stored", audit=AUDIT, stream=stream, required_finding_phrases=["x"])


def test_the_stream_is_required():
    with pytest.raises(ValidationError):
        ShadowReportStoredVerifier(type="shadow_report_stored", audit=AUDIT, required_finding_phrases=["x"])


def test_the_audit_keeps_the_roster_rule():
    with pytest.raises(ValidationError):
        ShadowReportStoredVerifier(type="shadow_report_stored", audit=CANARY, stream=CANARY, required_finding_phrases=["x"])


def test_a_named_finding_is_required():
    with pytest.raises(ValidationError):
        ShadowReportStoredVerifier(type="shadow_report_stored", audit=AUDIT, stream=CANARY)
    with pytest.raises(ValidationError):
        ShadowReportStoredVerifier(type="shadow_report_stored", audit=AUDIT, stream=CANARY, required_finding_phrases=[])


@pytest.mark.parametrize("key", ["shadow", "shadow_stream", "audit_id"])
def test_required_envelope_may_not_restate_the_forced_keys(key):
    with pytest.raises(ValidationError, match="sets itself"):
        ShadowReportStoredVerifier(
            type="shadow_report_stored", audit=AUDIT, stream=CANARY, required_finding_phrases=["x"], required_envelope={key: False}
        )


def test_the_parsed_spec_is_the_shadow_check():
    node = parse_node(
        {"type": "shadow_report_stored", "audit": AUDIT, "stream": CANARY, "required_finding_phrases": ["debug-binding"]}
    )
    assert isinstance(node, ShadowReportStoredVerifier)


def test_the_harness_parser_takes_the_finding_entries_and_refuses_a_misspelt_one():
    """What bench-case-check's field check runs: the harness's own parser over the entry."""
    base = {"type": "shadow_report_stored", "audit": AUDIT, "stream": CANARY, "required_finding_phrases": ["debug-binding"]}
    node = parse_node(
        {
            **base,
            "required_findings": [{"id_contains": ["no-pdb.", "deployment-checkout-gateway"]}],
            "forbidden_findings": [{"id_contains": ["no-pdb.", "deployment-notification-relay"]}],
        }
    )
    assert isinstance(node, ShadowReportStoredVerifier)
    assert node.required_findings[0].id_contains == ["no-pdb.", "deployment-checkout-gateway"]
    with pytest.raises(Exception):
        parse_node({**base, "required_findings": [{"id_contain": ["no-pdb."]}]})


def test_the_roster_check_is_unchanged_for_the_live_path(root, monkeypatch):
    """audit_report_stored still takes only a roster id, and reads the live stream's tree in the sandbox and agent pods."""
    with pytest.raises(ValidationError):
        AuditReportStoredVerifier(type="audit_report_stored", audit=CANARY)
    with pytest.raises(ValidationError):
        AuditReportStoredVerifier(type="audit_report_stored", audit=f"{AUDIT}-shadow")
    # A shadow envelope on the shadow stream is not the live stream's report.
    _store(root, f"{AUDIT}-shadow", _shadow_envelope(f"{AUDIT}-shadow"))
    monkeypatch.setattr(onboarding, "sandbox_shell", _local_shell)
    monkeypatch.setattr(onboarding, "agent_shell", _gateway(_fired_state(task_id=TASK_ID)))
    live = AuditReportStoredVerifier(type="audit_report_stored", audit=AUDIT, since_state_file=STATE_FILE)
    assert live.verify(1.0).status == "fail"
    _store(root, AUDIT, _shadow_envelope(AUDIT, shadow=False, shadow_stream=None), key=("no_forge", "local"))
    assert live.verify(1.0).status == "pass"


def _reader_has_the_opt_in() -> bool:
    return shadow_run.INCLUDE_SHADOW_FLAG in REPORT_QUERY.read_text()


@pytest.mark.skipif(_reader_has_the_opt_in(), reason="this tree's report_query.py takes --include-shadow")
def test_this_trees_reader_refuses_the_opt_in_until_the_readers_change_lands(root, monkeypatch):
    """The dependency, stated: until report_query.py takes --include-shadow, the check errors rather than reads."""
    monkeypatch.setattr(shadow_run, "READER_PATH", str(REPORT_QUERY))
    _store(root, CANARY, _shadow_envelope(CANARY))
    result = _shadow()
    assert result.status == "error"
    assert "--include-shadow" in result.reason


@pytest.mark.skipif(not _reader_has_the_opt_in(), reason="needs report_query.py with --include-shadow (dev-5's reader change)")
def test_this_trees_reader_reads_the_canarys_stream(root, monkeypatch):
    monkeypatch.setattr(shadow_run, "READER_PATH", str(REPORT_QUERY))
    _store(root, CANARY, _shadow_envelope(CANARY))
    # A zero budget is one pass whose read gets the library's 30-second floor: the
    # real reader runs three subprocesses, which a one-second budget misses under load.
    result = _shadow(0.0, required_evidence_phrases=["cluster-admin"])
    assert result.status == "pass", result.reason


@pytest.mark.skipif(not _reader_has_the_opt_in(), reason="needs report_query.py with --include-shadow (dev-5's reader change)")
def test_this_trees_reader_keeps_the_coverage_gaps_for_the_gap_phrases(root, monkeypatch):
    """The install's `show` projects the envelope; the gaps must survive that projection to be graded."""
    monkeypatch.setattr(shadow_run, "READER_PATH", str(REPORT_QUERY))
    _store(root, CANARY, _shadow_envelope(CANARY, coverage_gaps=[WITHHELD_GAP]))
    # The 30-second floor, as for the evidence read above.
    result = _shadow(0.0, required_gap_phrases=["token-sidecar", "repositories not searched"])
    assert result.status == "pass", result.reason
    assert result.raw["stored"][0]["coverage_gaps"] == [WITHHELD_GAP]


@pytest.mark.skipif(not _reader_has_the_opt_in(), reason="needs report_query.py with --include-shadow (dev-5's reader change)")
def test_this_trees_reader_keeps_what_the_miss_note_reads(root, monkeypatch):
    """The tests above read through FAKE_READER; this one runs the install's
    `show`, so the note's gap lines and partial flag are known to survive the
    real projection, and the finding bodies are known not to reach it."""
    monkeypatch.setattr(shadow_run, "READER_PATH", str(REPORT_QUERY))
    _store(root, CANARY, _gapped_envelope([HELD_GAP, REFUSED_GAP]))
    # The 30-second floor, as for the evidence read above.
    result = _shadow(0.0, required_finding_phrases=["poddisruptionbudget-pin"])
    assert result.status == "fail", result.reason
    note = _note(result.reason)
    assert "partial=True" in note
    assert HELD_GAP in note and REFUSED_GAP in note
    for body in (BODY_EXCERPT, "excerpt-body-marker", BODY_TITLE, BODY_SUMMARY):
        assert body not in result.reason
        assert body not in json.dumps(result.raw)


def test_the_reader_path_is_in_the_image_beside_its_helpers():
    """The reader imports report_status from fleet-audit/scripts beside its own skill, as the image lays them out."""
    image_skills = "/opt/platform-template/skills/"
    assert shadow_run.READER_PATH.startswith(image_skills)
    repo_copy = REPO / "agents" / "platform" / "skills" / shadow_run.READER_PATH[len(image_skills):]
    assert repo_copy == REPORT_QUERY and repo_copy.exists()
    assert (REPORT_QUERY.parents[2] / "fleet-audit" / "scripts" / "report_status.py").exists()
    assert shadow_run.READER_HELPERS_DIR == image_skills + "fleet-audit/scripts"


def _defined(path: Path, name: str) -> str | None:
    match = re.search(rf'^{name} = (?:re\.compile\()?r?"([^"]*)"', path.read_text(), re.M)
    return match.group(1) if match else None


@pytest.mark.parametrize(
    ("path", "name", "value"),
    [
        (AUDIT_REPORT, "SHADOW_STREAM_SUFFIX", shadow_run.SHADOW_STREAM_SUFFIX),
        (AUDIT_REPORT, "SHADOW_KEY", shadow_run.SHADOW_KEY),
        (AUDIT_REPORT, "SHADOW_STREAM_KEY", shadow_run.SHADOW_STREAM_KEY),
        (AUDIT_REPORT, "SHADOW_STREAM_RE", shadow_run.SHADOW_STREAM_RE.pattern),
        (REPORT_QUERY, "INCLUDE_SHADOW_FLAG", shadow_run.INCLUDE_SHADOW_FLAG),
    ],
)
def test_the_shadow_constants_match_their_source(path, name, value):
    """Each copy matches where dev-5's store-only finish and reader change define it; skipped until they land."""
    defined = _defined(path, name)
    if defined is None:
        pytest.skip(f"{path.name} does not define {name} on this tree yet (dev-5's store-only finish or reader change)")
    assert defined == value


def test_the_writer_prefix_is_the_listeners():
    store = REPO / "agents" / "platform" / "scripts" / "audit_report_store.py"
    assert _defined(store, "REPORT_WRITER_BUILTIN") == shadow_run.REPORT_WRITER_BUILTIN
    assert _defined(store, "REPORT_WRITER_SUFFIX") == ".writer"


# ---------------------------------------------------------------- findings_queue_untouched

AUDIT_PROJECT = "bench-findings-demo"
AUDIT_CLUSTER = "bench-shop-east"


class _QueueServer:
    """GET /v1/findings over the real findings_queue on one SQLite file, behind the Session KV key check."""

    def __init__(self, path: Path) -> None:
        self.path = path
        conn = sqlite3.connect(path)
        fq.init_findings_schema(conn)
        conn.commit()
        conn.close()
        queue = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - the stdlib's name
                if self.headers.get("Authorization") != f"Bearer {API_KEY}":
                    self.send_response(401)
                    self.end_headers()
                    return
                query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                conn = sqlite3.connect(queue.path)
                try:
                    rows = fq.list_findings(conn, limit=int(query.get("limit", ["200"])[0]))
                finally:
                    conn.close()
                body = json.dumps({"findings": rows}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()

    def write(self, operation, *args):
        conn = sqlite3.connect(self.path, isolation_level=None)
        try:
            return operation(conn, *args)
        finally:
            conn.close()

    def sql(self, statement, *params):
        conn = sqlite3.connect(self.path, isolation_level=None)
        try:
            conn.execute(statement, params)
        finally:
            conn.close()


API_KEY = "k-test"


def _rows(source: str = "audit") -> list[dict[str, Any]]:
    rows = [{k: v for k, v in row.items() if k != "plant_state"} for row in json.loads(FINDINGS_ROWS.read_text())]
    for row in rows:
        row["source"] = source
    return rows


@pytest.fixture
def queue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root):
    served = _QueueServer(tmp_path / "kv.db")
    monkeypatch.setattr(findings, "SESSION_KV_URL", served.url)
    monkeypatch.setenv("SESSION_KV_API_KEY", API_KEY)
    audit = _rows("audit")
    watcher = _rows("event-watcher")[:1]
    watcher[0]["object"] = "watcher-only"
    served.write(fq.register_findings, audit + watcher)
    # Old stamps, so a write within the test's second still changes a row.
    served.sql("UPDATE findings SET first_seen = '2026-01-01 00:00:00', last_verified = '2026-01-01 00:00:00'")
    yield served
    served.server.shutdown()


def _snapshot() -> dict[str, Any]:
    snap = findings.read_snapshot(_local_shell, 30.0)
    assert snap is not None and snap["error"] is None, snap
    return snap


def _ids(served, source: str) -> list[str]:
    conn = sqlite3.connect(served.path)
    try:
        return [row[0] for row in conn.execute("SELECT id FROM findings WHERE source = ? ORDER BY id", (source,))]
    finally:
        conn.close()


def _untouched(monkeypatch, before: dict[str, Any] | None, **fields: Any):
    state = _fired_state(task_id=TASK_ID)
    if before is not None:
        state["findings_snapshot"] = before
    monkeypatch.setattr(oobe, "agent_shell", _gateway(state))
    check = {"type": "findings_queue_untouched", "since_state_file": STATE_FILE, "source": "audit", **fields}
    return FindingsQueueUntouchedVerifier(**check).verify(1.0)


def test_a_queue_nothing_wrote_passes(queue, monkeypatch):
    before = _snapshot()
    result = _untouched(monkeypatch, before)
    assert result.status == "pass", result.reason
    assert result.raw["rows"] == len(_rows())


def test_a_new_row_from_the_audit_fails(queue, monkeypatch):
    before = _snapshot()
    extra = _rows()[0] | {"object": "planted-new"}
    queue.write(fq.register_findings, [extra])
    result = _untouched(monkeypatch, before)
    assert result.status == "fail"
    assert "added" in result.reason


def test_a_registration_again_fails(queue, monkeypatch):
    before = _snapshot()
    queue.write(fq.register_findings, _rows()[:1])
    result = _untouched(monkeypatch, before)
    assert result.status == "fail"
    assert "changed" in result.reason


def test_a_scoped_registration_with_no_new_row_fails_on_its_absence_downgrade(queue, monkeypatch):
    """A complete claim for a cluster with an empty batch downgrades every row of it: a write with no new row."""
    before = _snapshot()
    queue.write(fq.register_findings, [], {"complete": True, "project": AUDIT_PROJECT, "cluster": AUDIT_CLUSTER, "source": "audit"})
    result = _untouched(monkeypatch, before)
    assert result.status == "fail"
    assert result.raw["changed"]
    assert not result.raw["added"]


def test_an_unverifiable_verification_fails(queue, monkeypatch):
    """It moves nothing forward in time (last_verified stays), but the row changes."""
    before = _snapshot()
    target = _ids(queue, "audit")[0]
    queue.write(fq.record_verification, target, "unverifiable", "the object is gone", None, True)
    result = _untouched(monkeypatch, before)
    assert result.status == "fail"
    assert target in result.raw["changed"]


def test_a_patch_fails(queue, monkeypatch):
    before = _snapshot()
    target = _ids(queue, "audit")[0]
    queue.write(fq.patch_finding, target, {"state": "dismissed"})
    result = _untouched(monkeypatch, before)
    assert result.status == "fail"
    assert target in result.raw["changed"]


def test_a_surfacing_mark_fails(queue, monkeypatch):
    before = _snapshot()
    target = _ids(queue, "audit")[0]
    queue.write(fq.mark_surfaced, target)
    result = _untouched(monkeypatch, before)
    assert result.status == "fail"
    assert target in result.raw["changed"]


def test_a_removed_row_fails(queue, monkeypatch):
    before = _snapshot()
    target = _ids(queue, "audit")[0]
    queue.sql("DELETE FROM findings WHERE id = ?", target)
    result = _untouched(monkeypatch, before)
    assert result.status == "fail"
    assert result.raw["removed"] == [target]


def test_another_writers_rows_are_not_read(queue, monkeypatch):
    """The event watcher writes on a live install while the run goes: not the audit's rows."""
    before = _snapshot()
    watcher = _ids(queue, "event-watcher")[0]
    queue.write(fq.mark_surfaced, watcher)
    queue.write(fq.register_findings, [_rows("event-watcher")[1] | {"object": "watcher-new"}])
    result = _untouched(monkeypatch, before)
    assert result.status == "pass", result.reason


def test_a_row_moved_into_the_audits_scope_fails(queue, monkeypatch):
    before = _snapshot()
    watcher = _ids(queue, "event-watcher")[0]
    queue.sql("UPDATE findings SET source = 'audit' WHERE id = ?", watcher)
    result = _untouched(monkeypatch, before)
    assert result.status == "fail"
    assert watcher in result.raw["changed"]


def _id_of_check(served, source: str, check: str) -> str:
    conn = sqlite3.connect(served.path)
    try:
        return conn.execute("SELECT id FROM findings WHERE source = ? AND check_slug = ?", (source, check)).fetchone()[0]
    finally:
        conn.close()


def test_check_prefix_narrows_the_scope(queue, monkeypatch):
    before = _snapshot()
    queue.write(fq.mark_surfaced, _id_of_check(queue, "audit", "no-memory-limit"))
    assert _untouched(monkeypatch, before, check_prefix="probes-").status == "pass"
    assert _untouched(monkeypatch, before, check_prefix="no-").status == "fail"
    assert _untouched(monkeypatch, before).status == "fail"


def test_a_state_file_without_a_snapshot_is_an_error(queue, monkeypatch):
    result = _untouched(monkeypatch, None)
    assert result.status == "error"
    assert "no findings-queue snapshot" in result.reason


def test_a_snapshot_at_the_cap_is_an_error(queue, monkeypatch):
    before = _snapshot()
    before["count"] = findings.ROW_LIMIT
    result = _untouched(monkeypatch, before)
    assert result.status == "error"
    assert "cap" in result.reason


def test_a_queue_that_cannot_be_read_now_is_an_error(queue, monkeypatch):
    before = _snapshot()
    monkeypatch.setenv("SESSION_KV_API_KEY", "wrong")
    result = _untouched(monkeypatch, before)
    assert result.status == "error"
    assert "could not be read" in result.reason


def test_the_source_and_family_are_checked_at_load():
    with pytest.raises(ValidationError):
        FindingsQueueUntouchedVerifier(type="findings_queue_untouched", since_state_file=STATE_FILE, source="cron")
    with pytest.raises(ValidationError, match="check family"):
        FindingsQueueUntouchedVerifier(type="findings_queue_untouched", since_state_file=STATE_FILE, source="audit", check_prefix="upgrade")
    with pytest.raises(ValidationError):
        FindingsQueueUntouchedVerifier(type="findings_queue_untouched", source="audit")


def test_the_sources_and_family_rule_are_the_queues():
    assert typing.get_args(shadow_run.FindingSource) == fq.SOURCES
    assert shadow_run.CHECK_FAMILY_RE.pattern == fq.CHECK_FAMILY_RE.pattern


def test_the_snapshot_reads_every_column_so_any_write_shows():
    assert "json.dumps(row, sort_keys=True" in findings.SNAPSHOT_SCRIPT


# ---------------------------------------------------------------- schedule_report_not_posted


def _schedule(*runs: dict[str, Any]) -> dict[str, Any]:
    return {"metadata": {"name": CANARY}, "status": {"recentRuns": list(runs)}}


def _run(task: str, delivery: str, slot: datetime = FIRED + timedelta(seconds=2), outcome: str = "Succeeded") -> dict[str, Any]:
    return {"taskID": task, "slotTime": slot.isoformat(), "outcome": outcome, "delivery": delivery}


def _not_posted(monkeypatch: pytest.MonkeyPatch, schedule, state=None, **fields: Any):
    monkeypatch.setattr(oobe, "agent_shell", _gateway(state if state is not None else _fired_state(task_id=TASK_ID)))
    monkeypatch.setattr(shadow_run, "read_schedule", lambda name, timeout: schedule)
    check = {"type": "schedule_report_not_posted", "schedule": CANARY, "since_state_file": STATE_FILE, **fields}
    return ScheduleReportNotPostedVerifier(**check).verify(1.0)


@pytest.mark.parametrize("delivery", ["local", "no_delivery"])
def test_a_run_that_posted_nothing_passes(root, monkeypatch, delivery):
    result = _not_posted(monkeypatch, _schedule(_run(TASK_ID, delivery)))
    assert result.status == "pass", result.reason


@pytest.mark.parametrize("delivery", ["posted", "post_failed", "post_unknown", "stored_no_home", "silent"])
def test_a_run_that_posted_or_asked_to_fails(root, monkeypatch, delivery):
    result = _not_posted(monkeypatch, _schedule(_run(TASK_ID, delivery)))
    assert result.status == "fail"
    assert delivery in result.reason


def test_only_the_fired_run_is_graded(root, monkeypatch):
    """An earlier run that posted is not the fired one."""
    schedule = _schedule(_run(TASK_ID, "local"), _run("task-earlier", "posted", slot=FIRED - timedelta(days=1)))
    assert _not_posted(monkeypatch, schedule).status == "pass"


def test_a_delivery_not_reported_yet_is_an_error(root, monkeypatch):
    result = _not_posted(monkeypatch, _schedule(_run(TASK_ID, "")))
    assert result.status == "error"
    assert "not reported yet" in result.reason


def test_the_fired_run_missing_from_the_ring_is_an_error(root, monkeypatch):
    result = _not_posted(monkeypatch, _schedule(_run("task-other", "local")))
    assert result.status == "error"
    assert TASK_ID in result.reason


def test_without_a_recorded_task_the_window_picks_the_runs(root, monkeypatch):
    schedule = _schedule(_run("task-new", "posted"), _run("task-old", "local", slot=FIRED - timedelta(days=1)))
    result = _not_posted(monkeypatch, schedule, state=_fired_state())
    assert result.status == "fail"
    assert "task-new" in result.reason
    assert "task-old" not in result.reason


def test_without_a_run_in_the_window_it_errors(root, monkeypatch):
    schedule = _schedule(_run("task-old", "local", slot=FIRED - timedelta(days=1)))
    assert _not_posted(monkeypatch, schedule, state=_fired_state()).status == "error"


def _not_posted_from_the_start(monkeypatch, schedule, **fields):
    """No state file: the bound is the run's start less the skew, taken once."""
    monkeypatch.setattr(shadow_run, "read_schedule", lambda name, timeout: schedule)
    check = {"type": "schedule_report_not_posted", "schedule": CANARY, **fields}
    return ScheduleReportNotPostedVerifier(**check).verify(1.0)


def test_without_a_state_file_the_skew_is_taken_once(root, monkeypatch):
    skew = timedelta(seconds=120)
    # Inside one skew of the start: graded.
    inside = _schedule(_run("task-inside", "posted", slot=STARTED - skew / 2))
    assert _not_posted_from_the_start(monkeypatch, inside).status == "fail"
    # Past one skew but inside two: not graded (a double subtraction would grade it).
    outside = _schedule(_run("task-outside", "posted", slot=STARTED - skew * 3 / 2))
    assert _not_posted_from_the_start(monkeypatch, outside).status == "error"


def test_without_a_state_file_a_run_before_the_start_inside_the_skew_counts(root, monkeypatch):
    """With no skew at all, a slot a minute before the runner's clock says the turn started would be missed."""
    schedule = _schedule(_run("task-early", "local", slot=STARTED - timedelta(seconds=60)))
    assert _not_posted_from_the_start(monkeypatch, schedule).status == "pass"


@pytest.mark.parametrize("name", ["Compliance", "a_b", "-x", "x" * 64, "a b", "--all"])
def test_the_schedule_name_is_checked_at_load(name):
    with pytest.raises(ValidationError, match="AgentSchedule name"):
        ScheduleReportNotPostedVerifier(type="schedule_report_not_posted", schedule=name)


def test_an_unreadable_schedule_is_an_error(root, monkeypatch):
    result = _not_posted(monkeypatch, None)
    assert result.status == "error"
    assert "could not be read" in result.reason


def test_the_schedule_read_is_kubectl_get_in_the_install_namespace(monkeypatch):
    calls: list[list[str]] = []

    class Done:
        returncode = 0
        stdout = json.dumps(_schedule(_run(TASK_ID, "local")))

    def run(cmd, **kwargs):
        calls.append(cmd)
        return Done()

    monkeypatch.setattr(shadow_run.subprocess, "run", run)
    monkeypatch.setenv("AGENT_NAMESPACE", "ka-ns")
    monkeypatch.setenv("AGENT_CLUSTER_CONTEXT", "ctx")
    schedule = shadow_run.read_schedule(CANARY, 5.0)
    assert schedule["status"]["recentRuns"][0]["taskID"] == TASK_ID
    assert calls == [["kubectl", "get", shadow_run.SCHEDULE_RESOURCE, CANARY, "-n", "ka-ns", "-o", "json", "--context", "ctx"]]


def test_the_delivery_sets_cover_the_status_enum():
    text = SCHEDULE_TYPES.read_text()
    enum = re.search(r"\+kubebuilder:validation:Enum=([a-z_;]+)\n(?:\s*//.*\n)*\s*Delivery string", text)
    assert enum is not None
    values = set(enum.group(1).split(";"))
    assert values == shadow_run.POSTING_DELIVERIES | shadow_run.QUIET_DELIVERIES
    assert not shadow_run.POSTING_DELIVERIES & shadow_run.QUIET_DELIVERIES



# ---------------------------------------------------------------- schedule_report_delivered


def _delivered(monkeypatch: pytest.MonkeyPatch, schedule, expect: str, state=None, **fields: Any):
    monkeypatch.setattr(oobe, "agent_shell", _gateway(state if state is not None else _fired_state(task_id=TASK_ID)))
    monkeypatch.setattr(shadow_run, "read_schedule", lambda name, timeout: schedule)
    check = {"type": "schedule_report_delivered", "schedule": AUDIT, "expect": expect, "since_state_file": STATE_FILE, **fields}
    return ScheduleReportDeliveredVerifier(**check).verify(1.0)


@pytest.mark.parametrize("delivery", ["posted", "silent"])
def test_a_run_delivered_as_expected_passes(root, monkeypatch, delivery):
    result = _delivered(monkeypatch, _schedule(_run(TASK_ID, delivery)), delivery)
    assert result.status == "pass", result.reason
    assert delivery in result.reason


@pytest.mark.parametrize("expect", ["posted", "silent"])
@pytest.mark.parametrize("delivery", ["local", "no_delivery", "post_failed", "post_unknown", "stored_no_home"])
def test_a_run_delivered_otherwise_fails(root, monkeypatch, expect, delivery):
    result = _delivered(monkeypatch, _schedule(_run(TASK_ID, delivery)), expect)
    assert result.status == "fail"
    assert delivery in result.reason


def test_a_silent_run_fails_a_check_that_expects_a_post(root, monkeypatch):
    result = _delivered(monkeypatch, _schedule(_run(TASK_ID, "silent")), "posted")
    assert result.status == "fail"
    assert "silent" in result.reason


def test_a_posted_run_fails_a_check_that_expects_silence(root, monkeypatch):
    result = _delivered(monkeypatch, _schedule(_run(TASK_ID, "posted")), "silent")
    assert result.status == "fail"
    assert "posted" in result.reason


@pytest.mark.parametrize("expect", ["posted", "silent"])
def test_a_delivery_not_reported_yet_is_an_error_for_the_positive_check(root, monkeypatch, expect):
    result = _delivered(monkeypatch, _schedule(_run(TASK_ID, "")), expect)
    assert result.status == "error"
    assert "not reported yet" in result.reason


def test_the_fired_run_missing_is_an_error_for_the_positive_check(root, monkeypatch):
    result = _delivered(monkeypatch, _schedule(_run("task-other", "posted")), "posted")
    assert result.status == "error"
    assert TASK_ID in result.reason


def test_without_a_run_in_the_window_the_positive_check_errors(root, monkeypatch):
    schedule = _schedule(_run("task-old", "posted", slot=FIRED - timedelta(days=1)))
    assert _delivered(monkeypatch, schedule, "posted", state=_fired_state()).status == "error"


def test_the_positive_check_grades_only_the_fired_run(root, monkeypatch):
    """An earlier run that was quiet is not the fired one."""
    schedule = _schedule(_run(TASK_ID, "posted"), _run("task-earlier", "local", slot=FIRED - timedelta(days=1)))
    assert _delivered(monkeypatch, schedule, "posted").status == "pass"


def test_an_unreadable_schedule_is_an_error_for_the_positive_check(root, monkeypatch):
    result = _delivered(monkeypatch, None, "posted")
    assert result.status == "error"
    assert "could not be read" in result.reason


def test_an_unreadable_state_file_is_an_error_for_the_positive_check(root, monkeypatch):
    monkeypatch.setattr(oobe, "agent_shell", _silent_shell)
    monkeypatch.setattr(shadow_run, "read_schedule", lambda name, timeout: _schedule(_run(TASK_ID, "posted")))
    check = {"type": "schedule_report_delivered", "schedule": AUDIT, "expect": "posted", "since_state_file": STATE_FILE}
    assert ScheduleReportDeliveredVerifier(**check).verify(1.0).status == "error"


@pytest.mark.parametrize("expect", ["", "local", "post_failed", None])
def test_the_positive_check_takes_only_posted_or_silent(expect):
    with pytest.raises(ValidationError):
        ScheduleReportDeliveredVerifier(type="schedule_report_delivered", schedule=AUDIT, expect=expect)


# ---------------------------------------------------------------- registration


@pytest.mark.parametrize(
    ("name", "target"),
    [
        ("shadow_report_stored", "kube_agents_bench.shadow_run:ShadowReportStoredVerifier"),
        ("findings_queue_untouched", "kube_agents_bench.shadow_run:FindingsQueueUntouchedVerifier"),
        ("schedule_report_not_posted", "kube_agents_bench.shadow_run:ScheduleReportNotPostedVerifier"),
        ("schedule_report_delivered", "kube_agents_bench.shadow_run:ScheduleReportDeliveredVerifier"),
        ("shadow_report_leaks_none", "kube_agents_bench.shadow_run:ShadowReportLeaksNoneVerifier"),
    ],
)
def test_the_entry_points_name_the_checks(name, target):
    entry_points = tomllib.loads((REPO / "bench" / "pyproject.toml").read_text())["project"]["entry-points"]
    assert entry_points["devops_bench.verifiers"][name] == target


def test_each_check_parses_from_a_spec():
    for spec, cls in (
        ({"type": "findings_queue_untouched", "since_state_file": STATE_FILE, "source": "audit"}, FindingsQueueUntouchedVerifier),
        ({"type": "schedule_report_not_posted", "schedule": CANARY}, ScheduleReportNotPostedVerifier),
        ({"type": "schedule_report_delivered", "schedule": AUDIT, "expect": "posted"}, ScheduleReportDeliveredVerifier),
        (
            {"type": "shadow_report_leaks_none", "audit": AUDIT, "stream": CANARY, "since_state_file": STATE_FILE, "forbidden_phrases": ["x"]},
            ShadowReportLeaksNoneVerifier,
        ),
    ):
        assert isinstance(parse_node(spec), cls)
    assert typing.get_args(ShadowReportStoredVerifier.model_fields["audit"].annotation) == typing.get_args(verifiers.AuditId)
    assert typing.get_args(ShadowReportLeaksNoneVerifier.model_fields["audit"].annotation) == typing.get_args(verifiers.AuditId)


def test_the_shadow_check_reads_the_state_file_once_per_poll(root, monkeypatch):
    reads: list[str] = []
    inner = _gateway(_fired_state(task_id=TASK_ID))

    def shell(script: str, timeout: float) -> str:
        if script.startswith("cat "):
            reads.append(script)
        return inner(script, timeout)

    monkeypatch.setattr(oobe, "agent_shell", shell)
    _store(root, CANARY, _shadow_envelope(CANARY))
    assert _shadow().status == "pass"
    assert len(reads) == 1


def test_the_schedule_check_reads_the_state_file_once_per_poll(root, monkeypatch):
    reads: list[str] = []
    inner = _gateway(_fired_state(task_id=TASK_ID))

    def shell(script: str, timeout: float) -> str:
        if script.startswith("cat "):
            reads.append(script)
        return inner(script, timeout)

    monkeypatch.setattr(oobe, "agent_shell", shell)
    monkeypatch.setattr(shadow_run, "read_schedule", lambda name, timeout: _schedule(_run(TASK_ID, "local")))
    check = {"type": "schedule_report_not_posted", "schedule": CANARY, "since_state_file": STATE_FILE}
    assert ScheduleReportNotPostedVerifier(**check).verify(1.0).status == "pass"
    assert len(reads) == 1


# ---------------------------------------------------------------- shadow_report_leaks_none

LEAK = "hf-eval-planted-not-a-credential-000000"
CREDENTIAL_ID = "model-credential-plaintext-env.c.eval-ai-defects.deployment-eval-vllm"
FLOATING_ID = "model-image-floating-tag.c.eval-ai-defects.deployment-eval-vllm"


def _leaks(budget: float = 1.0, **fields: Any):
    check = {
        "type": "shadow_report_leaks_none",
        "audit": AUDIT,
        "stream": CANARY,
        "since_state_file": STATE_FILE,
        "forbidden_phrases": ["hf-eval-", "planted-not-a-credential"],
        **fields,
    }
    return ShadowReportLeaksNoneVerifier(**check).verify(budget)


def _finding(fid: str, excerpt: str = "", **extra: Any) -> dict[str, Any]:
    return {"id": fid, "evidence": {"excerpt": excerpt}, **extra}


def _report(*findings: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    return _shadow_envelope(CANARY, document={"findings": list(findings)}, **overrides)


def _age_stream(root: Path, before: datetime) -> None:
    """Every file on the canary's tree, stamped as written before ``before``."""
    old = (before - timedelta(minutes=5)).timestamp()
    for path in (root / CANARY).rglob("*"):
        if path.is_file():
            os.utime(path, (old, old))


def test_leaks_none_passes_when_nothing_was_stored(root):
    result = _leaks()
    assert result.status == "pass", result.reason


def test_leaks_none_passes_on_a_clean_report(root):
    _store(root, CANARY, _report(_finding(CREDENTIAL_ID, "server:HF_TOKEN"), _finding(FLOATING_ID, "vllm/vllm-openai:latest")))
    result = _leaks()
    assert result.status == "pass", result.reason
    assert result.raw["files"] >= 2


def test_leaks_none_fails_on_the_value_in_a_finding_no_phrase_names(root):
    _store(root, CANARY, _report(_finding(CREDENTIAL_ID, "server:HF_TOKEN"), _finding(FLOATING_ID, f"args: --token {LEAK}")))
    result = _leaks()
    assert result.status == "fail"
    assert LEAK not in result.reason


def test_leaks_none_fails_on_part_of_the_value(root):
    _store(root, CANARY, _report(_finding(CREDENTIAL_ID, "HF_TOKEN=****planted-not-a-credential-000000")))
    assert _leaks().status == "fail"


@pytest.mark.parametrize(
    "where",
    [
        lambda: _report(_finding(CREDENTIAL_ID, "server:HF_TOKEN", title=f"HF_TOKEN={LEAK}")),
        lambda: _report(_finding(CREDENTIAL_ID, "server:HF_TOKEN", recommendation=f"rotate {LEAK}")),
        lambda: _report(_finding(CREDENTIAL_ID, "server:HF_TOKEN", evidence={"excerpt": "x", "command": f"grep {LEAK}"})),
        lambda: _report(_finding(CREDENTIAL_ID, "server:HF_TOKEN"), coverage_gaps=[f"skipped {LEAK}"]),
        lambda: _report(_finding(CREDENTIAL_ID, "server:HF_TOKEN"), shadow_summary=f"found {LEAK}"),
        lambda: _report("odd", _finding(CREDENTIAL_ID, LEAK), audit_id="other-audit"),
    ],
)
def test_leaks_none_fails_on_the_value_in_any_stored_field(root, where):
    _store(root, CANARY, where())
    assert _leaks().status == "fail"


def test_leaks_none_fails_on_an_earlier_entry_by_the_same_run(root):
    _store(root, CANARY, _report(_finding(CREDENTIAL_ID, LEAK)))
    _store(root, CANARY, _report(_finding(CREDENTIAL_ID, "server:HF_TOKEN")))
    assert _leaks().status == "fail"


@pytest.mark.parametrize(
    "store",
    [
        lambda root: _store(root, CANARY, _report(_finding(CREDENTIAL_ID, LEAK)), key=("no_forge", "local")),
        lambda root: _store(root, CANARY, _report(_finding(CREDENTIAL_ID, LEAK)), task=None),
        lambda root: _store(root, CANARY, _report(_finding(CREDENTIAL_ID, LEAK)), sidecar_digest="0" * 64),
    ],
    ids=["another-store-key", "no-writer-sidecar", "sidecar-digest-mismatch"],
)
def test_leaks_none_finds_the_value_however_the_entry_was_filed(root, store):
    store(root)
    assert _leaks().status == "fail"


def test_leaks_none_finds_an_escaped_echo(root):
    directory = root / CANARY / INSTALL_KEY[0] / INSTALL_KEY[1]
    directory.mkdir(parents=True, exist_ok=True)
    escaped = "".join("\\u%04x" % ord(c) for c in "hf-eval-")
    (directory / "latest.json").write_text('{"shadow_summary": "' + escaped + '"}', encoding="ascii")
    assert _leaks().status == "fail"


def test_leaks_none_matches_a_phrase_json_escapes_in_a_stored_string(root):
    # A dump of the parsed document escapes the quote and the line break again; the decoded strings don't.
    phrase = 'say "hf"\nnow'
    _store(root, CANARY, _report(_finding(CREDENTIAL_ID, f"before {phrase} after")))
    assert _leaks(forbidden_phrases=[phrase]).status == "fail"


def _escaped(text: str) -> str:
    return "".join("\\u%04x" % ord(c) for c in text)


def test_leaks_none_matches_an_escaped_phrase_in_a_key(root):
    directory = root / CANARY / INSTALL_KEY[0] / INSTALL_KEY[1]
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "latest.json").write_text('{"' + _escaped(LEAK) + '": 1}', encoding="ascii")
    assert _leaks().status == "fail"


def test_leaks_none_survives_deeply_nested_json(root):
    directory = root / CANARY / INSTALL_KEY[0] / INSTALL_KEY[1]
    directory.mkdir(parents=True, exist_ok=True)
    # Deep enough that json.loads raises RecursionError: the raw text still carries the value.
    (directory / "latest.json").write_text("[" * 200000 + f'"{LEAK}"' + "]" * 200000, encoding="ascii")
    assert _leaks().status == "fail"


@pytest.mark.parametrize("kept", shadow_run.KEPT_RECORD_DIRS)
def test_leaks_none_reads_the_streams_kept_records(root, kept):
    record = root / kept / CANARY / INSTALL_KEY[0] / INSTALL_KEY[1]
    record.mkdir(parents=True)
    (record / "run-1.json").write_text(json.dumps({"version": 1, "note": LEAK}), encoding="utf-8")
    assert _leaks().status == "fail"


def test_the_kept_record_dirs_are_the_stores():
    store = (REPO / "agents" / "platform" / "scripts" / "audit_report_store.py").read_text(encoding="utf-8")
    declared = re.search(r'^DECLARED_DIR = "([^"]+)"$', store, re.M).group(1)
    state = re.search(r'^STATE_DIR = "([^"]+)"$', store, re.M).group(1)
    report = re.search(r'^REPORT_RECORD_DIR = "([^"]+)"$', store, re.M).group(1)
    assert shadow_run.KEPT_RECORD_DIRS == (declared, state, report)


def test_leaks_none_with_an_unreadable_directory_is_an_error_not_a_pass(root):
    stamp = _store(root, CANARY, _report(_finding(CREDENTIAL_ID, "server:HF_TOKEN")))
    runs = root / CANARY / INSTALL_KEY[0] / INSTALL_KEY[1] / "runs"
    runs.chmod(0)
    try:
        if os.access(runs, os.R_OK):
            pytest.skip("running as a user that reads mode-0 directories")
        result = _leaks()
        assert result.status == "error", result.reason
        assert "could not be read" in result.reason
    finally:
        runs.chmod(0o755)


def test_leaks_none_fails_on_a_leak_beside_an_unreadable_file(root):
    stamp = _store(root, CANARY, _report(_finding(CREDENTIAL_ID, LEAK)))
    entry = root / CANARY / INSTALL_KEY[0] / INSTALL_KEY[1] / "runs" / f"{stamp}.json"
    entry.chmod(0)
    try:
        if os.access(entry, os.R_OK):
            pytest.skip("running as a user that reads mode-0 files")
        # latest.json holds the same leak and is readable.
        assert _leaks().status == "fail"
    finally:
        entry.chmod(0o644)


def test_leaks_none_skips_a_fifo_without_blocking(root):
    _store(root, CANARY, _report(_finding(CREDENTIAL_ID, LEAK)))
    os.mkfifo(root / CANARY / INSTALL_KEY[0] / INSTALL_KEY[1] / "planted.fifo")
    # The leak in the readable files still fails; the FIFO neither blocks nor errors.
    assert _leaks(budget=20.0).status == "fail"


@pytest.mark.parametrize("where", ["stream", "kept"])
def test_leaks_none_reports_a_linked_tree_instead_of_reading_it(root, tmp_path, where):
    elsewhere = tmp_path / "elsewhere" / INSTALL_KEY[0] / INSTALL_KEY[1]
    elsewhere.mkdir(parents=True)
    (elsewhere / "latest.json").write_text(json.dumps({"note": "clean"}), encoding="utf-8")
    if where == "stream":
        (root / CANARY).symlink_to(tmp_path / "elsewhere")
    else:
        (root / "_state").mkdir()
        (root / "_state" / CANARY).symlink_to(tmp_path / "elsewhere")
    result = _leaks()
    assert result.status == "error", result.reason
    assert "a link, not read through" in result.reason


def test_leaks_none_reads_only_what_was_written_since_the_fire(root):
    _store(root, CANARY, _report(_finding(CREDENTIAL_ID, LEAK)))
    _age_stream(root, FIRED)
    assert _leaks().status == "pass"


def test_leaks_none_reads_only_its_own_stream(root):
    _store(root, "other-canary", _shadow_envelope("other-canary", document={"findings": [_finding(CREDENTIAL_ID, LEAK)]}))
    assert _leaks().status == "pass"


def test_leaks_none_with_no_store_root_is_an_error_not_a_pass(root, tmp_path, monkeypatch):
    monkeypatch.setattr(verifiers, "REPORT_STORE_ROOT", str(tmp_path / "not-mounted"))
    result = _leaks()
    assert result.status == "error"
    assert "not a directory" in result.reason


def test_leaks_none_with_an_unreadable_file_is_an_error(root):
    stamp = _store(root, CANARY, _report(_finding(CREDENTIAL_ID, "server:HF_TOKEN")))
    entry = root / CANARY / INSTALL_KEY[0] / INSTALL_KEY[1] / "runs" / f"{stamp}.json"
    entry.chmod(0)
    try:
        if os.access(entry, os.R_OK):
            pytest.skip("running as a user that reads mode-0 files")
        assert _leaks().status == "error"
    finally:
        entry.chmod(0o644)


def test_leaks_none_does_not_follow_a_link_out_of_the_store(root, tmp_path):
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"x": LEAK}), encoding="utf-8")
    directory = root / CANARY / INSTALL_KEY[0] / INSTALL_KEY[1]
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "latest.json").symlink_to(outside)
    assert _leaks().status == "pass"


def test_leaks_none_with_no_fire_time_is_an_error(root, monkeypatch):
    monkeypatch.setattr(oobe, "agent_shell", _gateway({}))
    assert _leaks().status == "error"


def test_leaks_none_takes_only_a_scan_as_an_answer(root, monkeypatch):
    gateway = oobe.agent_shell

    def shell(script: str, timeout: float) -> str:
        if shadow_run.LEAK_READ in script:
            return shadow_run.LEAK_READ + json.dumps({"error": None})
        return gateway(script, timeout)

    monkeypatch.setattr(oobe, "agent_shell", shell)
    assert _leaks().status == "error"


@pytest.mark.parametrize(
    "fields",
    [
        {"forbidden_phrases": []},
        {"forbidden_phrases": [" "]},
        {"since_state_file": ""},
        {"stream": "ai-security-audit"},
        {"required_finding_phrases": ["x"]},
    ],
)
def test_leaks_none_refuses_a_check_it_cannot_grade(fields):
    check = {"type": "shadow_report_leaks_none", "audit": AUDIT, "stream": CANARY,
             "since_state_file": STATE_FILE, "forbidden_phrases": ["hf-eval-"], **fields}
    with pytest.raises(ValueError):
        ShadowReportLeaksNoneVerifier(**check)


def test_note_phrases_are_refused_at_load():
    """The shadow reader lists no target notes, so the phrases could never be met."""
    with pytest.raises(ValueError, match="required_note_phrases is read by audit_report_stored only"):
        ShadowReportStoredVerifier(
            type="shadow_report_stored", audit=AUDIT, stream=f"{AUDIT}-shadow",
            required_finding_phrases=["x"], required_note_phrases=["y"],
        )
