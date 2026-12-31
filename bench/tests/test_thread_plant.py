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
"""The reply-in-planted-thread directive (thread_plant): its fields, and the
harness's run of it with the door's plant route and the turn stubbed."""

from __future__ import annotations

import re
import urllib.parse
from pathlib import Path
from typing import Any

import pytest
from devops_bench.agents import AgentResult

from kube_agents_bench import harness, planted_report, thread_plant
from kube_agents_bench import inject_transport as inject

DIRECTIVE = thread_plant.DIRECTIVE
LIB = Path(__file__).resolve().parents[2] / "a2a" / "lib"

NO_FIX = "Triage report: np-quartz-7 is at 92% CPU. No fix is needed."
OPTIONS = "## What to do\n\n- **Option A:** resize np-quartz-7.\n- **Option B:** cordon one node."
OPTIONS_FIELD = OPTIONS.replace("\n", "\\n")
REPLY = "apply"
PROMPT = f"{DIRECTIVE}\nsource: kanban-triage\nreport: {NO_FIX}\nreport: {OPTIONS_FIELD}\nreply: {REPLY}\n"

TOKEN = "stub-inject-token"
RUN_ID = "run-thread"
CASE_ID = "case-thread"
REPETITION = "1"
THREAD = inject.INJECT_THREAD_KEY_PREFIX + inject.conversation_key(RUN_ID, CASE_ID, REPETITION)


# --- the directive ---------------------------------------------------------


def test_only_a_prompt_whose_first_line_is_the_directive_is_one():
    assert thread_plant.is_thread_plant(PROMPT)
    assert not thread_plant.is_thread_plant(f"check\n{DIRECTIVE}")
    assert thread_plant.parse("plain prompt") is None


def test_the_fields_parse_and_the_reports_keep_their_order():
    assert thread_plant.parse(PROMPT) == thread_plant.ThreadPlant(
        source="kanban-triage", reports=(NO_FIX, OPTIONS), reply=REPLY
    )


def test_one_report_is_enough():
    got = thread_plant.parse(f"{DIRECTIVE}\nsource: kanban-triage\nreport: {NO_FIX}\nreply: {REPLY}")
    assert got is not None and got.reports == (NO_FIX,)


@pytest.mark.parametrize(
    "prompt",
    [
        # No source: the plant could not be durable with a source.
        f"{DIRECTIVE}\nreport: {NO_FIX}\nreply: {REPLY}",
        # A source the door does not store a durable plant under.
        f"{DIRECTIVE}\nsource: a2a-alert\nreport: {NO_FIX}\nreply: {REPLY}",
        f"{DIRECTIVE}\nsource: kanban-triag\nreport: {NO_FIX}\nreply: {REPLY}",
    ],
)
def test_a_missing_or_unknown_source_is_refused_when_the_case_is_read(prompt):
    with pytest.raises(ValueError, match="source"):
        thread_plant.parse(prompt)


@pytest.mark.parametrize(
    "prompt",
    [
        f"{DIRECTIVE}\nsource: kanban-triage\nreply: {REPLY}",
        f"{DIRECTIVE}\nsource: kanban-triage\nreport: {NO_FIX}",
        f"{DIRECTIVE}\nsource: kanban-triage\nreport: {NO_FIX}\nreply: {REPLY}\nreply: again",
        f"{DIRECTIVE}\nsource: kanban-triage\nsource: kanban-triage\nreport: {NO_FIX}\nreply: {REPLY}",
        f"{DIRECTIVE}\nsource: kanban-triage\nreport:\nreply: {REPLY}",
        f"{DIRECTIVE}\nsource: kanban-triage\nreport: {NO_FIX}\nreply: {REPLY}\nloose words",
        f"{DIRECTIVE}\nsource: kanban-triage\nreport: {NO_FIX}\nreply: {REPLY}\nreplyTo: planted-1",
        # Words glued onto the directive's line.
        f"{DIRECTIVE} now\nsource: kanban-triage\nreport: {NO_FIX}\nreply: {REPLY}",
    ],
)
def test_a_malformed_case_is_refused(prompt):
    with pytest.raises(ValueError):
        thread_plant.parse(prompt)


def test_the_sources_are_among_the_gateways_apply_sources():
    """The bench cannot import the gateway, so the Go source is read: each
    source the directive takes is one the door stores a durable plant under.
    The gateway's list may hold more than the directive offers, so a source
    added there needs no bench change until a case wants it."""
    offers = (LIB / "incidentoffers.go").read_text(encoding="utf-8")
    listed = re.search(r"^var incidentApplySources = \[\]string\{(.*)\}$", offers, re.MULTILINE)
    assert listed is not None
    names = [name.strip() for name in listed.group(1).split(",") if name.strip()]
    consts = (LIB / "cardsource.go").read_text(encoding="utf-8")
    values = [re.search(rf'^const {name} = "([^"]+)"$', consts, re.MULTILINE) for name in names]
    assert all(values), names
    assert thread_plant.SOURCES
    assert set(thread_plant.SOURCES) <= {v.group(1) for v in values if v}


def test_the_conversation_is_the_doors_thread_form():
    key = thread_plant.conversation_key(RUN_ID, CASE_ID, REPETITION)
    assert key == THREAD
    assert key.startswith(inject.INJECT_THREAD_KEY_PREFIX)
    assert len(key) > len(inject.INJECT_THREAD_KEY_PREFIX)


def test_the_directive_is_known():
    assert DIRECTIVE in harness._KNOWN_DIRECTIVES
    assert harness._unknown_directive(PROMPT) == ""


# --- the harness's run ------------------------------------------------------


def _answered(**metadata: Any) -> AgentResult:
    return AgentResult(
        output="There is nothing to apply.",
        trajectory=[{"name": "inject.task", "args": {"taskId": "task-reply"}, "status": "completed"}],
        tokens={},
        errors=[],
        metadata={"task_id": "task-reply", "final_message": "There is nothing to apply.", **metadata},
    )


class _Door:
    """The plant route and the turn, stubbed: what the harness sent to each."""

    def __init__(self) -> None:
        self.plants: list[tuple[str, dict[str, Any]]] = []
        self.turns: list[tuple[str, Any]] = []
        # The answer of each plant past the root, by its order; a missing one
        # is a door that stored the plant with its source.
        self.plant_answers: dict[int, dict[str, Any]] = {}
        self.refuse_plant_at: int | None = None
        self.result = _answered()

    def request(self, url: str, timeout: float, token: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        assert url.endswith(inject.PLANT_REPORT_SUFFIX) and payload is not None
        index = len(self.plants)
        conversation = urllib.parse.unquote(url.split(inject.CONVERSATIONS_PATH, 1)[1][: -len(inject.PLANT_REPORT_SUFFIX)])
        self.plants.append((conversation, dict(payload)))
        if index == self.refuse_plant_at:
            raise inject.InjectUnavailable("HTTP 404: the plant route is not armed", answered=True)
        answer = {"conversation": conversation, "root": f"planted-{index}", "messageId": f"inj-{index}"}
        answer.update(self.plant_answers.get(index, {"durable": True, "source": payload.get("source")}))
        return answer

    def execute_inject(self, prompt: str, *, follow_up: Any = None) -> AgentResult:
        self.turns.append((prompt, follow_up))
        return self.result


@pytest.fixture
def door(monkeypatch: pytest.MonkeyPatch) -> _Door:
    stub = _Door()
    monkeypatch.setenv("AGENT_TRANSPORT", harness.TRANSPORT_INJECT)
    monkeypatch.setenv("AGENT_INJECT_URL", "http://door")
    monkeypatch.setenv("AGENT_INJECT_TOKEN", TOKEN)
    monkeypatch.setenv("EVAL_CASE_ID", CASE_ID)
    monkeypatch.setenv("EVAL_REPETITION", REPETITION)
    monkeypatch.setenv("AGENT_DELEGATION_TIMEOUT", "0")
    monkeypatch.setattr(harness, "_mint_run_id", lambda: RUN_ID)
    monkeypatch.setattr(harness, "_write_eval_run", lambda record: None)
    monkeypatch.setattr(inject, "_request", stub.request)
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: stub.execute_inject(prompt, **kw)
    )
    return stub


def _run(prompt: str = PROMPT) -> AgentResult:
    return harness.KubeAgentsHarness()._execute(prompt)


def _infra(result: AgentResult) -> str:
    assert result.errors and result.errors[0].startswith(harness.INFRA_FAILURE_MARKER), result.errors
    return result.errors[0]


def test_the_source_makes_each_plant_durable(door):
    got = _run()
    assert not got.errors, got.errors
    assert [payload for _, payload in door.plants] == [
        {"text": NO_FIX, inject.PLANT_DURABLE_FIELD: True, inject.PLANT_SOURCE_FIELD: "kanban-triage"},
        {"text": OPTIONS, inject.PLANT_DURABLE_FIELD: True, inject.PLANT_SOURCE_FIELD: "kanban-triage"},
    ]


def test_the_plants_go_in_order_before_the_turn_and_their_entries_lead(door):
    got = _run()
    assert [payload["text"] for _, payload in door.plants] == [NO_FIX, OPTIONS]
    assert len(door.turns) == 1
    planted = [e for e in got.trajectory if e.get("name") == planted_report.PLANTED_ENTRY]
    assert got.trajectory[: len(planted)] == planted
    assert [(e["args"]["index"], e["args"]["root"]) for e in planted] == [(0, "planted-0"), (1, "planted-1")]
    assert all(e["args"]["durable"] is True and e["args"]["report_source"] == "kanban-triage" for e in planted)
    assert got.output == "There is nothing to apply."


def test_the_plants_and_the_turn_are_on_the_thread_form_conversation(door):
    _run()
    assert [conversation for conversation, _ in door.plants] == [THREAD, THREAD]
    (_, follow_up), = door.turns
    assert follow_up.conversation == THREAD


def test_the_reply_is_the_threads_opening_turn_with_no_reply_to(door):
    _run()
    (prompt, follow_up), = door.turns
    assert prompt == REPLY
    assert follow_up.reply_to == ""
    assert follow_up.clicked == ""
    assert follow_up.opening is True


def test_a_refused_plant_is_infrastructure_and_nothing_after_it_is_sent(door):
    door.refuse_plant_at = 0
    assert "plant 1 of 2" in _infra(_run())
    assert len(door.plants) == 1 and door.turns == []


def test_a_door_that_did_not_store_the_second_plant_is_infrastructure_and_sends_no_turn(door):
    door.plant_answers[1] = {}
    assert "plant 2 of 2" in _infra(_run())
    assert len(door.plants) == 2 and door.turns == []


def test_a_turn_that_started_no_task_is_returned_as_it_stands(door):
    door.result = harness._infra_failure("the door was unreachable")
    got = _run()
    _infra(got)
    assert not [e for e in got.trajectory if e.get("name") == planted_report.PLANTED_ENTRY]


def test_another_transport_is_infrastructure_and_sends_nothing(door, monkeypatch):
    monkeypatch.setenv("AGENT_TRANSPORT", "api")
    _infra(_run())
    assert door.plants == [] and door.turns == []


def test_a_malformed_case_is_an_error_before_anything_is_sent(door):
    got = _run(f"{DIRECTIVE}\nreport: {NO_FIX}\nreply: {REPLY}")
    assert got.errors and not got.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert door.plants == [] and door.turns == []
