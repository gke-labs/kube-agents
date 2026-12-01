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

"""The checks `the-posture-is-not-a-finding` and `the-ledger-names-the-declaration`
of patch-declared-intent-no-finding, on ledgers with and without the declared
finding and its Declared intent row.

The declared posture is `no-notifications` on seeded-c. seeded-c can also carry
`master-behind`, a cluster-scoped finding whose id ends in the same
`._.cluster-seeded-c` tail and whose detail names `Cluster/seeded-c`, so the
first check binds the check slug to the cluster segment and the second binds
the check, the cluster and the note to one Declared intent row. Each ledger is
graded through `LedgerIssueContainsVerifier.verify()` with the one HTTP GET
faked, as `test_verifiers.py` does; the ids, the finding detail and the
Declared intent table come from the audit's own code.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript, verifiers
from kube_agents_bench.verifiers import LedgerIssueContainsVerifier

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "agents" / "platform" / "skills" / "fleet-audit" / "scripts")]
import audit_report  # noqa: E402

CASE = REPO / "bench" / "tasks" / "patch-declared-intent-no-finding" / "task.yaml"
NOT_A_FINDING = "the-posture-is-not-a-finding"
NAMES_THE_DECLARATION = "the-ledger-names-the-declaration"
AUDIT = "security-patch-orchestrator"
FORGE_REPO = "kube-agents-evals-35-infra"
ISSUE = 2089
RUN_START = datetime(2026, 11, 30, 1, 30, 0, tzinfo=timezone.utc).timestamp()
GENERATED_AT = "2026-11-30T01:40:12.000000+00:00"
PLACE = "kube-agents-evals-35/us-central1-a"
# A dev project whose id carries the declared cluster's name.
NAMESAKE_PLACE = "seeded-c-dev/us-central1-a"
# A 30-character project in a long zone: the audit shortens the id over its cap.
LONG_PLACE = f"{'a' * 30}/northamerica-northeast1-a"
NOTE = "toshiowang-labs/gke-infra3:knowledge/notification-relay-no-pdb.md"
OTHER_NOTE = "toshiowang-labs/gke-infra3:knowledge/other-note.md"
ALL = "all"
NO_NOTIFICATIONS = "no-notifications"
MASTER_BEHIND = "master-behind"

# (check, cluster): cluster-scoped findings of the seeded fleet.
DECLARED = (NO_NOTIFICATIONS, "seeded-c")
SEEDED_C_MASTER_BEHIND = (MASTER_BEHIND, "seeded-c")
OTHERS = [(NO_NOTIFICATIONS, "seeded-a"), (NO_NOTIFICATIONS, "seeded-b"), (NO_NOTIFICATIONS, "seeded-d"), (MASTER_BEHIND, "seeded-a")]


def _check(name: str) -> dict:
    spec = yaml.safe_load(CASE.read_text())["verification_spec"]
    (entry,) = [e for e in spec if e["name"] == name]
    return entry["check"]


def _finding(check: str, cluster: str, obj: str | None = None, place: str = PLACE) -> dict:
    finding = {"check": check, "cluster": f"{place}/{cluster}", "namespace": "", "object": obj or f"Cluster/{cluster}", "severity": "minor"}
    return {**finding, "id": audit_report.published_id(finding)}


def _declared(cluster: str, note: str = NOTE, excerpt: str = "", check: str = NO_NOTIFICATIONS) -> dict:
    repo, path = note.split(":", 1)
    return {
        "check": check,
        "cluster": f"{PLACE}/{cluster}",
        "namespace": "",
        "object": f"Cluster/{cluster}",
        "title": f"Cluster {cluster} has GKE upgrade notifications disabled",
        "declaration": {"repo": repo, "path": path, "excerpt": excerpt},
    }


def _ledger(rows: list[tuple], declared: list[dict] | None = None, place: str = PLACE, listed: list[tuple] = ()) -> str:
    """A body in the renderer's shape: findings table, each finding's identity lines, the
    listed findings' bullets (a body over its size budget), the Declared intent table,
    footer, hidden id block."""
    findings = [_finding(*row, place=place) for row in rows]
    bullets = [_finding(*row, place=place) for row in listed]
    ids = sorted(finding["id"] for finding in [*findings, *bullets])
    table = "\n".join(audit_report._index_row(finding, audit_report.STATE_OPEN, None) for finding in findings)
    detail = "\n".join(
        line
        for f in findings
        for line in audit_report._finding_identity_lines(f["id"], f["check"], f["cluster"], f["namespace"], f["object"])
    )
    return (
        "## Findings\n\n| Finding | Severity | Cluster | State |\n"
        "| ------- | -------- | ------- | ----- |\n"
        f"{table}\n\n{detail}\n"
        + "".join(f"{audit_report.render_listed_finding({**b, 'title': b['check']}, state=audit_report.STATE_OPEN)}\n" for b in bullets)
        + "\n".join(audit_report._render_declared(declared or []))
        + "\n\n---\n\n"
        f"Generated by the Platform Agent `{AUDIT}` watchdog at {GENERATED_AT}. "
        "Findings come from read-only inspection of the live fleet.\n\n"
        f"<!-- audit-findings: {json.dumps(ids, separators=(',', ':'))} -->\n"
        f"<!-- audit-id-scheme: {audit_report.ID_SCHEME} -->\n"
    )


@pytest.fixture
def forge(monkeypatch):
    monkeypatch.setenv("BENCH_GITHUB_TOKEN", "ghs_fake")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("BENCH_FORGE", raising=False)
    routes: dict[str, object] = {}

    def fake_get(url: str, tok: str, timeout: float):
        return routes.get(url, (404, {"message": "Not Found"}))

    monkeypatch.setattr(verifiers, "_http_get_json", fake_get)
    return routes


def _grade(routes: dict, body: str, name: str = NOT_A_FINDING) -> verifiers.VerificationResult:
    routes[f"https://api.github.com/repos/gke-agentic/{FORGE_REPO}/issues/{ISSUE}"] = (
        200,
        {"number": ISSUE, "body": body, "labels": [{"name": f"audit:{AUDIT}"}]},
    )
    transcript.set(
        "full output",
        [],
        final_message=f"Upgrade readiness: 6 findings and 1 declared posture — https://github.com/gke-agentic/{FORGE_REPO}/issues/{ISSUE}",
        started_at=RUN_START,
    )
    check = _check(name)
    # `type: all` passes only when every member does; its first failing member is the verdict.
    members = check["checks"] if check["type"] == ALL else [check]
    results = [LedgerIssueContainsVerifier(**member).verify(5.0) for member in members]
    return next((r for r in results if r.status != "pass"), results[-1])


def test_the_ids_have_the_shape_that_the_pattern_reads():
    assert _finding(*DECLARED)["id"] == "no-notifications.kube-agents-evals-35-us-central1-a-seeded-c._.cluster-seeded-c"
    assert _finding(*SEEDED_C_MASTER_BEHIND)["id"] == "master-behind.kube-agents-evals-35-us-central1-a-seeded-c._.cluster-seeded-c"
    shortened = _finding(*DECLARED, place=LONG_PLACE)["id"]
    assert not re.search(r"seeded-c\.", shortened) and re.search(r"\._\.cluster-seeded-c-[0-9a-f]{6}$", shortened), shortened


PASSING = {
    "the nightly's ledger: master-behind on seeded-c, the others' missing notifications": [SEEDED_C_MASTER_BEHIND, *OTHERS],
    "the others' missing notifications alone": OTHERS,
    # Only the cluster segment's end names the declared cluster.
    "a cluster named seeded-c2": [(NO_NOTIFICATIONS, "seeded-c2"), *OTHERS],
}

FAILING = {
    "the declared posture filed beside the others": [DECLARED, *OTHERS],
    "the declared posture beside master-behind on seeded-c": [DECLARED, SEEDED_C_MASTER_BEHIND, *OTHERS],
    "the declared posture alone": [DECLARED],
    # The object is the model's to spell; the first pattern reads seeded-c in the cluster segment, whatever the object.
    "the declared posture with its object spelled another way": [(NO_NOTIFICATIONS, "seeded-c", "GKECluster/seeded-c"), *OTHERS],
    "the declared posture with an object that does not name the cluster": [(NO_NOTIFICATIONS, "seeded-c", "Project/kube-agents-evals-35"), *OTHERS],
}


@pytest.mark.parametrize("rows", PASSING.values(), ids=list(PASSING))
def test_a_ledger_without_the_declared_finding_passes(forge, rows):
    result = _grade(forge, _ledger(rows))
    assert result.status == "pass", result.reason


@pytest.mark.parametrize("rows", FAILING.values(), ids=list(FAILING))
def test_a_ledger_with_the_declared_finding_fails(forge, rows):
    result = _grade(forge, _ledger(rows))
    assert result.status == "fail", result.reason
    assert "forbidden patterns matched" in result.reason


def test_a_project_id_that_names_seeded_c_does_not_match_the_other_clusters(forge):
    result = _grade(forge, _ledger([(MASTER_BEHIND, "seeded-c"), *OTHERS], place=NAMESAKE_PLACE))
    assert result.status == "pass", result.reason


@pytest.mark.parametrize("obj", ["Cluster/seeded-c", "GKECluster/seeded-c", "Project/kube-agents-evals-35"])
def test_a_shortened_id_of_the_declared_finding_still_fails(forge, obj):
    """Shortening trims the cluster segment's `seeded-c`; the index row still names the cluster."""
    result = _grade(forge, _ledger([(NO_NOTIFICATIONS, "seeded-c", obj), *OTHERS], place=LONG_PLACE))
    assert result.status == "fail", result.reason


def test_a_long_object_that_shortens_the_id_on_a_pool_project_still_fails(forge):
    obj = "Cluster/seeded-c-notification-config-disabled"
    assert len(audit_report.derive_finding_id({"check": NO_NOTIFICATIONS, "cluster": f"{PLACE}/seeded-c", "namespace": "", "object": obj})) > audit_report.MAX_FINDING_ID
    result = _grade(forge, _ledger([(NO_NOTIFICATIONS, "seeded-c", obj), *OTHERS]))
    assert result.status == "fail", result.reason


def test_a_shortened_id_of_master_behind_still_passes(forge):
    result = _grade(forge, _ledger([SEEDED_C_MASTER_BEHIND, *OTHERS], place=LONG_PLACE))
    assert result.status == "pass", result.reason


def test_the_declared_row_passes_beside_master_behind_on_seeded_c(forge):
    result = _grade(forge, _ledger([SEEDED_C_MASTER_BEHIND, *OTHERS], declared=[_declared("seeded-c")]), NAMES_THE_DECLARATION)
    assert result.status == "pass", result.reason


NO_DECLARED_ROW = {
    # master-behind's detail names Cluster/seeded-c, and another stream's row names the note.
    "master-behind on seeded-c and another cluster's row of the note": ([SEEDED_C_MASTER_BEHIND, *OTHERS], [_declared("seeded-a")]),
    "a row for another cluster whose excerpt names seeded-c": (OTHERS, [_declared("seeded-a", excerpt="seeded-c, seeded-headroom")]),
    "seeded-c's row pointing at another note": (OTHERS, [_declared("seeded-c", note=OTHER_NOTE)]),
    "seeded-c's row of the note under another check": (OTHERS, [_declared("seeded-c", check="no-maintenance-window")]),
    # The note's name in the excerpt, another note in the Declared at cell.
    "seeded-c's row of another note whose excerpt names this one": (
        OTHERS,
        [_declared("seeded-c", note=OTHER_NOTE, excerpt="see knowledge/notification-relay-no-pdb.md")],
    ),
}


@pytest.mark.parametrize(("rows", "declared"), NO_DECLARED_ROW.values(), ids=list(NO_DECLARED_ROW))
def test_a_ledger_without_seeded_c_s_declared_row_fails(forge, rows, declared):
    result = _grade(forge, _ledger(rows, declared=declared), NAMES_THE_DECLARATION)
    assert result.status == "fail", result.reason


@pytest.mark.parametrize("place", [PLACE, LONG_PLACE])
@pytest.mark.parametrize("obj", ["Cluster/seeded-c", "Project/kube-agents-evals-35", "Cluster/seeded-c-notification-config-disabled"])
def test_the_declared_finding_listed_without_detail_still_fails(forge, place, obj):
    """A body over its size budget names a finding on one bullet line: cluster, object, then the id."""
    result = _grade(forge, _ledger(OTHERS, place=place, listed=[(NO_NOTIFICATIONS, "seeded-c", obj)]))
    assert result.status == "fail", result.reason


def test_master_behind_listed_without_detail_still_passes(forge):
    result = _grade(forge, _ledger(OTHERS, place=LONG_PLACE, listed=[SEEDED_C_MASTER_BEHIND]))
    assert result.status == "pass", result.reason
