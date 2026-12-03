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


# ── Review fixes: equal facts, an errored reply, the reply mapping, cleanup ──


@pytest.mark.parametrize(
    ("fact1", "fact2"),
    [("np-quartz-7", "np-quartz-7"), ("42", "42 GiB"), ("42 GiB", "42")],
)
def test_two_facts_one_of_which_carries_the_other_are_refused(fact1, fact2):
    prompt = f"{DIRECTIVE}\nreport: the pool np-quartz-7 sits at 42 GiB\nreply: which?\nfact1: {fact1}\nfact2: {fact2}"
    with pytest.raises(ValueError):
        planted_report.parse(prompt)


def test_a_reply_that_errored_before_any_task_is_graded_as_it_stands():
    """A reply refused before anything was sent (a budget below the gateway's
    floor, a non-numeric setting) is the run's own error, graded as it stands,
    as the relayed directive grades its opening."""

    @dataclass
    class _Ended(_Fake):
        def reply(self, conversation, text, reply_to):
            res = _result("", errors=["AGENT_INJECT_TIMEOUT is below the gateway's floor"])
            return planted_report.PlantedTurn(result=res, conversation=conversation, task_id="", answer="", ended="the reply errored before the door started a task")

    got = planted_report.run(_Ended(), planted_report.parse(PROMPT), "inject:c")
    assert got.errors[0] == "AGENT_INJECT_TIMEOUT is below the gateway's floor"
    assert any("errored before the door started a task" in e for e in got.errors)
    assert not [e for e in got.trajectory if isinstance(e, dict) and e.get("name") == planted_report.REPLY_ENTRY]


def _transport(monkeypatch, result: AgentResult) -> harness._InjectPlantTransport:
    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: result)
    return harness._InjectPlantTransport(harness.KubeAgentsHarness(), "run-1", "case-1", "1")


def test_the_reply_maps_an_infrastructure_result_to_unavailable(monkeypatch):
    t = _transport(monkeypatch, harness._infra_failure("the door was unreachable"))
    with pytest.raises(planted_report.PlantUnavailable):
        t.reply("inject:c", "which?", "task-plant-1")


def test_the_reply_maps_a_refused_submission_to_unavailable(monkeypatch):
    res = _result("")
    res.metadata.update({"outcome": inject.OUTCOME_NOT_ACCEPTED, "task_id": ""})
    with pytest.raises(planted_report.PlantUnavailable):
        _transport(monkeypatch, res).reply("inject:c", "which?", "task-plant-1")


def test_the_reply_that_errored_with_no_task_ends_the_turn(monkeypatch):
    res = _result("", errors=["a non-numeric AGENT_INJECT_TIMEOUT"])
    res.metadata["task_id"] = ""
    turn = _transport(monkeypatch, res).reply("inject:c", "which?", "task-plant-1")
    assert turn.ended and not turn.task_id


def test_the_reply_notes_the_conversation_context(monkeypatch):
    res = _result("np-quartz-7 is at 92%.")
    res.metadata["context_id"] = "ctx-9"
    t = _transport(monkeypatch, res)
    turn = t.reply("inject:c", "which?", "task-plant-1")
    assert turn.task_id == "task-reply" and t.context_id == "ctx-9"


def test_the_run_cleans_the_conversations_cards_whatever_its_outcome(monkeypatch):
    """The reply skips the delegation wait, so cards the session filed are
    archived after the run, as the relayed directive does."""
    cleaned: list[str] = []
    monkeypatch.setenv("AGENT_TRANSPORT", harness.TRANSPORT_INJECT)
    monkeypatch.setattr(harness, "_write_eval_run", lambda record: None)
    monkeypatch.setattr(harness.KubeAgentsHarness, "_clean_session_cards", lambda self, cid: cleaned.append(cid))

    class _T:
        name = "fake"
        context_id = "ctx-7"

        def __init__(self, *a):
            pass

    monkeypatch.setattr(harness, "_InjectPlantTransport", _T)

    def _boom(transport, planted, conversation):
        raise planted_report.PlantInfrastructure("the plant failed")

    monkeypatch.setattr(planted_report, "run", _boom)
    got = harness.KubeAgentsHarness()._execute_planted_report(PROMPT)
    assert got.errors and got.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert cleaned == ["ctx-7"]


# ── Round 1: the tunnel before the plant, and a near-miss first line ─────────


def test_the_plant_opens_the_door_tunnel_before_it_posts(monkeypatch):
    """On a lane with no AGENT_INJECT_URL the plant is the run's first request
    to the door, so it has to open the port-forward itself."""
    order: list[str] = []
    monkeypatch.setattr(
        harness,
        "_inject_door_access",
        lambda: ("http://127.0.0.1:1", "tok", lambda **kw: order.append(f"tunnel reset={kw.get('reset')}")),
    )
    monkeypatch.setattr(inject, "_request", lambda *a, **k: order.append("post") or {"root": "task-plant-1"})
    t = harness._InjectPlantTransport(harness.KubeAgentsHarness(), "run-1", "case-1", "1")
    assert t.plant_report("inject:c", "the report") == "task-plant-1"
    assert order == ["tunnel reset=False", "post"]


def test_a_tunnel_that_cannot_open_is_unavailable(monkeypatch):
    def _respawn(**kw):
        raise RuntimeError("kubectl port-forward exited")

    monkeypatch.setattr(harness, "_inject_door_access", lambda: ("http://127.0.0.1:1", "tok", _respawn))
    monkeypatch.setattr(inject, "_request", lambda *a, **k: pytest.fail("posted without a tunnel"))
    t = harness._InjectPlantTransport(harness.KubeAgentsHarness(), "run-1", "case-1", "1")
    with pytest.raises(planted_report.PlantUnavailable):
        t.plant_report("inject:c", "the report")


def test_a_near_miss_first_line_is_the_directive_and_parse_refuses_it():
    near = f"{DIRECTIVE} report: glued onto the directive line\nreply: which?\nfact1: a\nfact2: b"
    assert planted_report.is_reply_under_planted_report(near)
    with pytest.raises(ValueError):
        planted_report.parse(near)


# --- carries: the fact matcher (moved here from the retired relayed-report directive) ---


def test_a_fact_matches_as_report_contains_would():
    assert planted_report.carries("Pool **NP-Quartz-7** is\nfull", "np-quartz-7 is full")
    assert not planted_report.carries("np-quartz-8", "np-quartz-7")
    assert not planted_report.carries("anything", "  ")


@pytest.mark.parametrize(
    ("answer", "fact", "found"),
    [
        ("it was 42.", "42", True),
        ("it was 420", "42", False),
        ("it was 1420", "42", False),
        ("np-quartz-70 is full", "np-quartz-7", False),
        ("(np-quartz-7)", "np-quartz-7", True),
        ("at **92%** of CPU", "92%", True),
        ("at 92% of CPU", "2%", False),
    ],
)
def test_a_fact_matches_as_a_whole_token(answer, fact, found):
    assert planted_report.carries(answer, fact) is found


@pytest.mark.parametrize(
    ("answer", "fact", "want"),
    [
        ("The pool is gke_proj_np-7.", "gke_proj_np-7", True),
        ("The pool is **gke_proj_np-7**.", "gke_proj_np-7", True),
        ("The pool is `gke_proj_np-7`.", "gke_proj_np-7", True),
        ("The pool is gkeprojnp-7.", "gke_proj_np-7", False),
        ("The nodepool is full.", "node_pool", False),
        ("The node_pool is full.", "nodepool", False),
        ("The pool is gke_proj_np-7.", "np-7", False),
        ("The pool is _np-7_.", "np-7", True),
    ],
)
def test_an_underscore_inside_an_identifier_is_part_of_it(answer, fact, want):
    assert planted_report.carries(answer, fact) is want


# --- the inject door's access, which the retired relayed-report transport shared ---


def test_an_unset_inject_token_makes_the_plant_unavailable(monkeypatch):
    """Without AGENT_INJECT_TOKEN the door authenticates nothing: infrastructure, before any request."""
    monkeypatch.delenv("AGENT_INJECT_TOKEN", raising=False)
    monkeypatch.setattr(inject, "_request", lambda *a, **k: pytest.fail("posted without a token"))
    t = harness._InjectPlantTransport(harness.KubeAgentsHarness(), "run-1", "case-1", "1")
    with pytest.raises(planted_report.PlantUnavailable, match="AGENT_INJECT_TOKEN is unset"):
        t.plant_report("inject:c", "the report")


def test_the_retired_relayed_report_directive_is_unknown():
    """A case still opening with the retired directive is refused as a directive this harness does not know,
    rather than sent to the agent as an ordinary ask."""
    prompt = "[bench:reply-under-relayed-report]\nopening: Check node pool capacity on seeded-a."
    assert harness._unknown_directive(prompt) == "[bench:reply-under-relayed-report]"
