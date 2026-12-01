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
"""The reply-under-planted-report directive (#6870, #7275)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest
from devops_bench.agents import AgentResult

from kube_agents_bench import cases, harness, planted_report
from kube_agents_bench import inject_transport as inject

DIRECTIVE = planted_report.DIRECTIVE
PROMPT = f"""{DIRECTIVE}
report: Scheduled capacity report. Node pool np-quartz-7 in seeded-a is at 92% allocatable CPU.
reply: Which pool did that report say was close to full, and at what share of its CPU?
fact1: np-quartz-7
fact2: 92%
"""


def _result(answer: str, errors: list[str] | None = None) -> AgentResult:
    return AgentResult(
        output=answer,
        trajectory=[{"name": "inject.task", "args": {"taskId": "task-reply"}, "status": "completed"}],
        tokens={},
        errors=list(errors or []),
        metadata={"final_message": answer, "task_id": "task-reply"},
    )


@dataclass
class _Fake:
    """A transport scripted per test: the root it plants under, and the answer the reply gets."""

    answer: str = "np-quartz-7 is at 92%."
    root: str = "task-plant-1"
    refuse_plant: bool = False
    refuse_reply: bool = False
    name: str = "fake"
    calls: list[tuple[str, ...]] = field(default_factory=list)

    def plant_report(self, conversation: str, text: str) -> str:
        self.calls.append(("plant", conversation, text))
        if self.refuse_plant:
            raise planted_report.PlantUnavailable("the door refused the plant shape")
        return self.root

    def reply(self, conversation: str, text: str, reply_to: str) -> planted_report.PlantedTurn:
        self.calls.append(("reply", conversation, text, reply_to))
        if self.refuse_reply:
            raise planted_report.PlantUnavailable("the door refused the reply")
        return planted_report.PlantedTurn(result=_result(self.answer), conversation=conversation, task_id="task-reply", answer=self.answer)


def _entry(result: AgentResult, name: str) -> dict[str, Any]:
    found = [e for e in result.trajectory if isinstance(e, dict) and e.get("name") == name]
    assert len(found) == 1, result.trajectory
    return found[0]


def test_only_a_prompt_whose_first_line_is_the_directive_is_one():
    assert planted_report.is_reply_under_planted_report(PROMPT)
    assert not planted_report.is_reply_under_planted_report(f"check\n{DIRECTIVE}")
    assert planted_report.parse("plain prompt") is None


def test_the_four_fields_parse():
    assert planted_report.parse(PROMPT) == planted_report.Planted(
        report="Scheduled capacity report. Node pool np-quartz-7 in seeded-a is at 92% allocatable CPU.",
        reply="Which pool did that report say was close to full, and at what share of its CPU?",
        fact1="np-quartz-7",
        fact2="92%",
    )


@pytest.mark.parametrize(
    "prompt",
    [
        f"{DIRECTIVE}\nreport: x np-quartz-7 92%\nreply: which?\nfact1: np-quartz-7",
        f"{DIRECTIVE}\nreport: x np-quartz-7 92%\nreply: which?\nfact1: np-quartz-7\nfact2: 92%\nloose words",
        f"{DIRECTIVE}\nreport: x np-quartz-7 92%\nreply: which?\nfact1: np-quartz-7\nfact2: 92%\nfact2: 93%",
        # The reply already states a fact: it could be answered without the report.
        f"{DIRECTIVE}\nreport: x np-quartz-7 92%\nreply: is np-quartz-7 full?\nfact1: np-quartz-7\nfact2: 92%",
        # The report doesn't hold a fact: the reply could never carry it.
        f"{DIRECTIVE}\nreport: nothing here\nreply: which?\nfact1: np-quartz-7\nfact2: 92%",
    ],
)
def test_a_malformed_case_is_refused(prompt):
    with pytest.raises(ValueError):
        planted_report.parse(prompt)


def test_the_report_is_planted_then_the_reply_names_its_root():
    fake = _Fake()
    got = planted_report.run(fake, planted_report.parse(PROMPT), "inject:conv-1")
    assert fake.calls[0][0] == "plant" and fake.calls[0][1] == "inject:conv-1"
    assert fake.calls[1] == ("reply", "inject:conv-1", planted_report.parse(PROMPT).reply, "task-plant-1")
    assert not got.errors
    assert got.output == "np-quartz-7 is at 92%."
    planted = _entry(got, planted_report.PLANTED_ENTRY)
    assert planted["status"] == "completed" and planted["args"]["root"] == "task-plant-1"
    assert _entry(got, planted_report.REPLY_ENTRY)["status"] == "completed"


def test_a_reply_missing_a_fact_is_graded_not_infrastructure():
    got = planted_report.run(_Fake(answer="np-quartz-7 is close to full."), planted_report.parse(PROMPT), "inject:c")
    reply = _entry(got, planted_report.REPLY_ENTRY)
    assert reply["status"] == "error"
    assert reply["args"]["facts"] == {"np-quartz-7": True, "92%": False}
    assert not got.errors


def test_a_refused_plant_is_infrastructure_and_sends_no_reply():
    fake = _Fake(refuse_plant=True)
    with pytest.raises(planted_report.PlantInfrastructure):
        planted_report.run(fake, planted_report.parse(PROMPT), "inject:c")
    assert [c[0] for c in fake.calls] == ["plant"]


def test_a_refused_reply_is_infrastructure():
    with pytest.raises(planted_report.PlantInfrastructure):
        planted_report.run(_Fake(refuse_reply=True), planted_report.parse(PROMPT), "inject:c")


def test_both_entries_are_harness_written_and_the_directive_is_known():
    assert planted_report.PLANTED_ENTRY in cases.HARNESS_WRITTEN_ENTRIES
    assert planted_report.REPLY_ENTRY in cases.HARNESS_WRITTEN_ENTRIES
    assert DIRECTIVE in harness._KNOWN_DIRECTIVES


# ── The inject door's plant shape ────────────────────────────────────────────


def test_the_inject_plant_posts_the_report_and_returns_the_root(monkeypatch):
    sent: list[tuple[str, dict]] = []

    def _request(url, timeout, token, payload=None):
        sent.append((url, payload))
        return {"conversation": "inject:c", "root": "task-plant-9"}

    monkeypatch.setattr(inject, "_request", _request)
    root = harness._plant_on_inject_door("http://door", "tok", "inject:c", "the report")
    assert root == "task-plant-9"
    url, payload = sent[0]
    assert url == "http://door" + inject.CONVERSATIONS_PATH + "inject%3Ac" + inject.PLANT_REPORT_SUFFIX
    assert payload == {"text": "the report"}


@pytest.mark.parametrize("code", [400, 404, 405])
def test_a_door_that_refuses_the_plant_shape_is_unavailable(monkeypatch, code):
    """An older door, or an install without the eval route, answers the shape
    as unknown: the run is infrastructure, never a pass."""

    def _request(url, timeout, token, payload=None):
        raise inject.InjectUnavailable(f"HTTP {code} from {url}: no such route", retryable=False, answered=True)

    monkeypatch.setattr(inject, "_request", _request)
    with pytest.raises(planted_report.PlantUnavailable):
        harness._plant_on_inject_door("http://door", "tok", "inject:c", "the report")


def test_a_plant_answer_without_a_root_is_unavailable(monkeypatch):
    monkeypatch.setattr(inject, "_request", lambda *a, **k: {"conversation": "inject:c"})
    with pytest.raises(planted_report.PlantUnavailable):
        harness._plant_on_inject_door("http://door", "tok", "inject:c", "the report")
