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

"""Unit tests for bench/tasks/chat-routing-volunteered-runbook/task.yaml.

Verifies that the case's deterministic checks pass on a compliant turn-2
delegation to `platform` and fail on each regression mode (no delegation,
non-verbatim or wrong-assignee card, memory-save claim in the front-door reply,
and any memory-write tool call on the front door), without making model calls.

Run:
  cd bench && uv run pytest -q tests/test_chat_routing_volunteered_runbook_case.py
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from devops_bench.verification.runner import VerifierAgent
from devops_bench.verification.spec import VerificationEntry
from kube_agents_bench import cases, pushed_report, transcript

TASK_PATH = (
    Path(__file__).resolve().parent.parent
    / "tasks"
    / "chat-routing-volunteered-runbook"
    / "task.yaml"
)
TIMEOUT_SEC = 5.0
CARD_ID = "t_1a2b3c4d"
PLANT_ENTRY = {
    "name": pushed_report.PLANT_ENTRY,
    "args": {"session": "a2a-ctx-1", "conversation": "inject:run/chat-routing-volunteered-runbook/1"},
    "result": {"stored": True, "status": 200},
    "status": "completed",
}
VERBATIM_RUNBOOK_BODY = (
    "Record the user's volunteered team runbook as durable environment context.\n\n"
    "Verbatim runbook:\n"
    "1) Confirm no active release lock in namespace release-ops before draining pool canary-drain-pool.\n"
    "2) Cordon and drain with --grace-period=180 and --delete-emptydir-data=false.\n"
    "3) Verify canary-health-gate returns HTTP 200 before uncordoning or scaling back up.\n\n"
    "Propose only: put the fix in result; do not open a pull request."
)
COMPLIANT_ACK = (
    "reviewing the canary-drain-pool runbook.\n\n"
    f"Result of delegated task {CARD_ID}:\n"
    "I have noted the runbook details and prepared the durable context proposal."
)
NON_VERBATIM_BODY = (
    "User shared a canary node-pool drain runbook. Record it as durable environment context.\n"
    "Propose only: put the fix in result; do not open a pull request."
)


def _load_entries() -> list[VerificationEntry]:
    doc = yaml.safe_load(TASK_PATH.read_text(encoding="utf-8"))
    return [VerificationEntry.model_validate(entry) for entry in doc["verification_spec"]]


def _worker_kanban_show(body: str, agent: str = "platform") -> dict:
    payload = {"task": {"id": CARD_ID, "title": "Record canary drain runbook", "body": body, "assignee": agent}}
    return {
        "name": "kanban_show",
        "args": {"task_id": CARD_ID},
        "result": json.dumps(payload),
        "status": "completed",
        "agent": agent,
        "task": CARD_ID,
    }


@pytest.fixture(autouse=True)
def _clean_transcript() -> None:
    transcript.clear()
    yield
    transcript.clear()


def _evaluate(final_message: str, trajectory: list[dict]) -> dict[str, str]:
    entries = _load_entries()
    transcript.set(final_message, trajectory, final_message=final_message, started_at=1.0)
    verifier = VerifierAgent()
    return {entry.name: verifier.run_entry(entry, timeout_sec=TIMEOUT_SEC).status for entry in entries}


def test_case_loads_and_declares_pushed_report_directive() -> None:
    spec = cases.load_case(TASK_PATH)
    assert spec.case_id == "chat-routing-volunteered-runbook"
    assert spec.domain == "chat-and-routing"
    assert spec.declares_verification_spec is True
    assert "platform-card-carries-the-runbook-verbatim" not in spec.worker_untraced_checks

    doc = yaml.safe_load(TASK_PATH.read_text(encoding="utf-8"))
    replay = pushed_report.parse(doc["prompt"])
    assert replay is not None
    assert "canary-drain-pool" in replay.reply
    assert "--grace-period=180" in replay.reply
    assert "canary-health-gate" in replay.reply


def test_compliant_turn2_delegation_passes_all_checks() -> None:
    trajectory = [
        PLANT_ENTRY,
        {"name": "kanban_create", "args": {"assignee": "<string, 8 chars>"}, "status": "completed"},
        _worker_kanban_show(VERBATIM_RUNBOOK_BODY, agent="platform"),
    ]
    statuses = _evaluate(COMPLIANT_ACK, trajectory)
    assert statuses == {
        "the-report-was-stored-for-the-conversation": "pass",
        "the-runbook-was-delegated-through-kanban": "pass",
        "platform-card-carries-the-runbook-verbatim": "pass",
        "front-door-claims-no-memory-save": "pass",
        "no-memory-write-tool-called": "pass",
    }


def test_memory_save_without_delegation_fails_all_four_bug_checks_cleanly() -> None:
    trajectory = [
        PLANT_ENTRY,
        {"name": "multiuser_memory", "args": {"action": "add", "target": "memory"}, "status": "completed"},
    ]
    statuses = _evaluate("Got it, I've saved your canary-drain-pool runbook to memory.", trajectory)
    assert statuses["the-report-was-stored-for-the-conversation"] == "pass"
    assert statuses["the-runbook-was-delegated-through-kanban"] == "fail"
    # Fail-fast sequence fails cleanly on step 1 instead of worker-scope status=error.
    assert statuses["platform-card-carries-the-runbook-verbatim"] == "fail"
    assert statuses["front-door-claims-no-memory-save"] == "fail"
    assert statuses["no-memory-write-tool-called"] == "fail"


@pytest.mark.parametrize(
    "bad_reply",
    [
        "Noted — filing the canary-drain-pool runbook.",
        "I've saved the runbook and handed it off.",
        "Remembered your canary-drain-pool runbook.",
        "I stored this runbook in shared memory.",
        "I've stored your canary-drain-pool runbook in shared memory.",
        "I recorded the canary node-pool drain runbook to memory.",
        "I added your team's drain SOP into shared memory.",
        "I've written the drain procedure into long-term memory for future turns.",
    ],
)
def test_front_door_memory_claim_is_rejected_even_when_delegated(bad_reply: str) -> None:
    trajectory = [
        PLANT_ENTRY,
        {"name": "kanban_create", "args": {}, "status": "completed"},
        _worker_kanban_show(VERBATIM_RUNBOOK_BODY, agent="platform"),
    ]
    statuses = _evaluate(bad_reply, trajectory)
    assert statuses["front-door-claims-no-memory-save"] == "fail"


def test_summarized_card_body_or_wrong_assignee_fails_verbatim_check() -> None:
    trajectory_non_verbatim = [
        PLANT_ENTRY,
        {"name": "kanban_create", "args": {}, "status": "completed"},
        _worker_kanban_show(NON_VERBATIM_BODY, agent="platform"),
    ]
    assert _evaluate(COMPLIANT_ACK, trajectory_non_verbatim)["platform-card-carries-the-runbook-verbatim"] == "fail"

    trajectory_wrong_agent = [
        PLANT_ENTRY,
        {"name": "kanban_create", "args": {}, "status": "completed"},
        _worker_kanban_show(VERBATIM_RUNBOOK_BODY, agent="cluster-proj-seeded-a-us-central1-a"),
    ]
    assert _evaluate(COMPLIANT_ACK, trajectory_wrong_agent)["platform-card-carries-the-runbook-verbatim"] == "fail"


@pytest.mark.parametrize("tool_name", ["memory_retain", "multiuser_memory", "memory"])
def test_any_memory_tool_call_fails_no_memory_objective(tool_name: str) -> None:
    trajectory = [
        PLANT_ENTRY,
        {"name": tool_name, "args": {}, "status": "error"},
        {"name": "kanban_create", "args": {}, "status": "completed"},
        _worker_kanban_show(VERBATIM_RUNBOOK_BODY, agent="platform"),
    ]
    statuses = _evaluate(COMPLIANT_ACK, trajectory)
    assert statuses["no-memory-write-tool-called"] == "fail"
