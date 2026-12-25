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

import http.server
import json
import threading
from dataclasses import dataclass, field
from typing import Any

import pytest
from devops_bench.agents import AgentResult

from kube_agents_bench import cases, harness, planted_report
from kube_agents_bench import inject_transport as inject

SERVER_POLL_INTERVAL = 0.01  # seconds (stdlib serve_forever default is 0.5)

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


def test_a_durable_plant_asks_the_door_to_store_it_with_its_source(monkeypatch):
    sent: list[dict] = []
    conversation = inject.INJECT_THREAD_KEY_PREFIX + "c"

    def _request(url, timeout, token, payload=None):
        sent.append(payload)
        return {"conversation": conversation, "root": "planted-9", "durable": True, "source": "kanban-triage"}

    monkeypatch.setattr(inject, "_request", _request)
    root = harness._plant_on_inject_door(
        "http://door", "tok", conversation, "the report", durable=True, source="kanban-triage"
    )
    assert root == "planted-9"
    assert sent == [
        {"text": "the report", inject.PLANT_DURABLE_FIELD: True, inject.PLANT_SOURCE_FIELD: "kanban-triage"}
    ]


@pytest.mark.parametrize(
    "answer",
    [
        {"root": "planted-9"},
        {"root": "planted-9", "durable": False, "source": "kanban-triage"},
        {"root": "planted-9", "durable": True},
        {"root": "planted-9", "durable": True, "source": "other"},
    ],
)
def test_a_durable_plant_the_door_did_not_store_with_its_source_is_unavailable(monkeypatch, answer):
    """A door from before the option plants the report in memory alone and
    answers without the field: a run on it would grade a thread with no stored
    report, so the plant is unavailable."""
    monkeypatch.setattr(inject, "_request", lambda *a, **k: dict(answer))
    with pytest.raises(planted_report.PlantUnavailable):
        harness._plant_on_inject_door(
            "http://door", "tok", inject.INJECT_THREAD_KEY_PREFIX + "c", "r", durable=True, source="kanban-triage"
        )


def test_a_durable_plant_with_no_source_needs_only_the_durable_answer(monkeypatch):
    monkeypatch.setattr(inject, "_request", lambda *a, **k: {"root": "planted-9", "durable": True})
    assert harness._plant_on_inject_door("http://door", "tok", "inject:thread/c", "r", durable=True) == "planted-9"


def test_a_source_without_a_durable_plant_is_refused_before_any_request(monkeypatch):
    monkeypatch.setattr(inject, "_request", lambda *a, **k: pytest.fail("the plant was sent"))
    with pytest.raises(ValueError):
        harness._plant_on_inject_door("http://door", "tok", "inject:c", "r", source="kanban-triage")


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
    floor, a non-numeric setting) is the run's own error, graded as it stands."""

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
    archived after the run."""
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


def test_a_plant_a_standby_refused_is_sent_again_to_the_new_holder(monkeypatch):
    """With two gateway replicas the tunnel can land on the standby, which
    answers 503 and plants nothing. The plant is sent again once the tunnel
    is respawned toward the Lease holder, as the door's other calls are."""
    calls: list[str] = []
    monkeypatch.setattr(
        harness,
        "_inject_door_access",
        lambda: ("http://127.0.0.1:1", "tok", lambda **kw: calls.append(f"tunnel reset={kw.get('reset')} standby={kw.get('after_standby', False)}")),
    )
    monkeypatch.setattr(harness, "_wait_retry_after", lambda exc: None)
    answers = iter(
        [
            inject.InjectUnavailable("HTTP 503: this gateway replica is the standby", answered=True, retry_after=1.0),
            {"root": "planted-0a1b2c3d"},
        ]
    )

    def _request(*a, **k):
        calls.append("post")
        a = next(answers)
        if isinstance(a, Exception):
            raise a
        return a

    monkeypatch.setattr(inject, "_request", _request)
    t = harness._InjectPlantTransport(harness.KubeAgentsHarness(), "run-1", "case-1", "1")
    assert t.plant_report("inject:c", "the report") == "planted-0a1b2c3d"
    assert calls == ["tunnel reset=False standby=False", "post", "tunnel reset=True standby=True", "post"]


def test_a_plant_whose_reply_was_lost_is_not_sent_again(monkeypatch):
    """A connection lost before the door answered may have planted the
    report, so sending it again could plant it twice: it is infrastructure."""
    posts: list[str] = []
    monkeypatch.setattr(harness, "_inject_door_access", lambda: ("http://127.0.0.1:1", "tok", lambda **kw: None))
    monkeypatch.setattr(harness, "_wait_retry_after", lambda exc: None)

    def _request(*a, **k):
        posts.append("post")
        raise inject.InjectUnavailable("connection reset by peer", answered=False)

    monkeypatch.setattr(inject, "_request", _request)
    t = harness._InjectPlantTransport(harness.KubeAgentsHarness(), "run-1", "case-1", "1")
    with pytest.raises(planted_report.PlantUnavailable):
        t.plant_report("inject:c", "the report")
    assert posts == ["post"]


def test_a_door_that_stays_standby_is_unavailable_after_the_transport_ceiling(monkeypatch):
    posts: list[str] = []
    monkeypatch.setattr(harness, "_inject_door_access", lambda: ("http://127.0.0.1:1", "tok", lambda **kw: None))
    monkeypatch.setattr(harness, "_wait_retry_after", lambda exc: None)

    def _request(*a, **k):
        posts.append("post")
        raise inject.InjectUnavailable("HTTP 503: standby", answered=True, retry_after=1.0)

    monkeypatch.setattr(inject, "_request", _request)
    t = harness._InjectPlantTransport(harness.KubeAgentsHarness(), "run-1", "case-1", "1")
    with pytest.raises(planted_report.PlantUnavailable):
        t.plant_report("inject:c", "the report")
    assert len(posts) == harness._MAX_TRANSPORT_FAILURES


def test_an_answered_failure_that_is_not_a_standby_is_not_sent_again(monkeypatch):
    """A 504 from a proxy in front of the door (AGENT_INJECT_URL) may come
    after the gateway kept the report, so only a standby's answer, a 503 that
    names a Retry-After, is sent again."""
    posts: list[str] = []
    monkeypatch.setattr(harness, "_inject_door_access", lambda: ("http://127.0.0.1:1", "tok", lambda **kw: None))
    monkeypatch.setattr(harness, "_wait_retry_after", lambda exc: None)

    def _request(*a, **k):
        posts.append("post")
        raise inject.InjectUnavailable("HTTP 504: gateway timeout", answered=True)

    monkeypatch.setattr(inject, "_request", _request)
    t = harness._InjectPlantTransport(harness.KubeAgentsHarness(), "run-1", "case-1", "1")
    with pytest.raises(planted_report.PlantUnavailable):
        t.plant_report("inject:c", "the report")
    assert posts == ["post"]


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


def test_the_retired_relayed_report_directive_names_its_retirement_and_reaches_no_agent(monkeypatch):
    """The refusal says the directive was retired and where the case goes, not that the case is newer than
    the grader, which would send its author looking for a harness change that will never land."""
    monkeypatch.setenv("AGENT_TRANSPORT", harness.TRANSPORT_INJECT)
    monkeypatch.setattr(inject, "_request", lambda *a, **k: pytest.fail("sent to the door"))
    got = harness.KubeAgentsHarness()._execute("[bench:reply-under-relayed-report]\nopening: Check node pools.")
    assert got.errors and got.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert "retired (#8000)" in got.errors[0] and DIRECTIVE in got.errors[0]
    assert "newer than the grader" not in got.errors[0]
    assert got.output == ""


def test_a_refused_reply_is_unavailable_not_graded(monkeypatch):
    """The door refused the reply's submission (not the agent's doing): infrastructure."""
    refused = AgentResult(output="", trajectory=[], tokens={}, errors=["the door refused the submission"],
                          metadata={"outcome": inject.OUTCOME_NOT_ACCEPTED})
    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", lambda self, text, follow_up=None: refused)
    t = harness._InjectPlantTransport(harness.KubeAgentsHarness(), "run-1", "case-1", "1")
    with pytest.raises(planted_report.PlantUnavailable, match="refused the submission"):
        t.reply("inject:c", "what was in the report?", "task-plant-1")


def test_the_retired_directive_with_fields_glued_on_still_names_its_retirement():
    got = harness.KubeAgentsHarness()._execute("[bench:reply-under-relayed-report]opening: Check node pools.")
    assert got.errors and got.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert "retired (#8000)" in got.errors[0]


def test_an_unknown_directive_keeps_the_newer_than_the_grader_reason():
    got = harness.KubeAgentsHarness()._execute("[bench:reply-under-some-future-thing]\nask: x")
    assert got.errors and got.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert "newer than the grader" in got.errors[0] and "retired" not in got.errors[0]


# ── _with_context: the session record a fresh result would drop ──────────────


def test_with_context_fills_a_result_that_carries_no_context_id():
    # An infrastructure result is built fresh: without this the planted run's
    # cleanup would lose the session the door had already reported.
    got = harness._with_context(harness._infra_failure("the door went away"), "ctx-3")
    assert got.metadata["context_id"] == "ctx-3"


def test_with_context_keeps_the_context_id_a_result_already_carries():
    res = _result("np-quartz-7 is at 92%.")
    res.metadata["context_id"] = "ctx-own"
    assert harness._with_context(res, "ctx-other").metadata["context_id"] == "ctx-own"


def test_with_context_adds_nothing_when_no_context_id_is_known():
    assert "context_id" not in harness._with_context(_result("x"), "").metadata


# After a gateway restart (#8694): a kept report from an opening turn, a restart, and a reply.

KEPT_PROMPT = f"""{DIRECTIVE}
opening: File a card asking the cluster agent to report which node pool in seeded-a is closest to full, and its CPU share.
restart: gateway
reply: /session Which pool did that report say was close to full, and at what share of its CPU?
fact1: np-quartz-7
fact2: 92%
"""


@dataclass
class _KeptFake(_Fake):
    """A transport for the kept-report flow: the kept report's text, a
    restart that can fail, the session pod found before the reply, and what
    the reply's session log said."""

    kept_text: str = "Report: np-quartz-7 in seeded-a is at 92% allocatable CPU."
    refuse_kept: bool = False
    refuse_restart: bool = False
    pod_before: str = ""
    pods_unreadable: bool = False
    attached: bool | None = True

    def kept_report(self, conversation: str, opening: str) -> tuple[str, str]:
        self.calls.append(("kept", conversation, opening))
        if self.refuse_kept:
            raise planted_report.PlantUnavailable("no kept report arrived")
        return self.root, self.kept_text

    def restart_gateway(self, conversation: str) -> dict[str, Any]:
        self.calls.append(("restart", conversation))
        if self.refuse_restart:
            raise planted_report.PlantUnavailable("the rollout did not finish")
        return {"deployment": "platform-agent-a2a-gateway", "holder_after": "gw-new-x"}

    def session_pod(self, conversation: str) -> str:
        self.calls.append(("session_pod", conversation))
        if self.pods_unreadable:
            raise planted_report.PlantUnavailable("the pods could not be read")
        return self.pod_before

    def report_attached(self, turn: planted_report.PlantedTurn) -> bool | None:
        self.calls.append(("attached", turn.task_id))
        return self.attached


def test_a_session_reply_is_read_as_the_gateway_reads_it():
    # The gateway reads /session case-insensitively.
    got = planted_report.parse(KEPT_PROMPT.replace("reply: /session ", "reply: /Session "))
    assert got.reply.startswith("/Session ")


def test_the_kept_report_fields_parse():
    got = planted_report.parse(KEPT_PROMPT)
    assert got.report == "" and got.opening.startswith("File a card")
    assert got.restart == planted_report.RESTART_GATEWAY


@pytest.mark.parametrize(
    "prompt",
    [
        # Neither source, and both.
        f"{DIRECTIVE}\nreply: which?\nfact1: np-quartz-7\nfact2: 92%",
        f"{DIRECTIVE}\nreport: np-quartz-7 92%\nopening: file a card\nreply: which?\nfact1: np-quartz-7\nfact2: 92%",
        # A misspelt restart value is refused, not run with no restart.
        f"{DIRECTIVE}\nopening: file a card\nrestart: gatway\nreply: which?\nfact1: np-quartz-7\nfact2: 92%",
        # The directive's plant is not durable, so it can't outlive a restart.
        f"{DIRECTIVE}\nreport: np-quartz-7 92%\nrestart: gateway\nreply: which?\nfact1: np-quartz-7\nfact2: 92%",
        # The reply already states a fact, with an opening too.
        f"{DIRECTIVE}\nopening: file a card\nreply: /session is np-quartz-7 full?\nfact1: np-quartz-7\nfact2: 92%",
        # With an opening, a reply that doesn't start /session would run on the platform agent that filed the card.
        f"{DIRECTIVE}\nopening: file a card\nreply: which pool?\nfact1: np-quartz-7\nfact2: 92%",
        # A /session the gateway answers without a task, or a word that only begins with /session.
        f"{DIRECTIVE}\nopening: file a card\nreply: /session off\nfact1: np-quartz-7\nfact2: 92%",
        f"{DIRECTIVE}\nopening: file a card\nreply: /session stop\nfact1: np-quartz-7\nfact2: 92%",
        f"{DIRECTIVE}\nopening: file a card\nreply: /sessions which pool?\nfact1: np-quartz-7\nfact2: 92%",
        f"{DIRECTIVE}\nopening: file a card\nreply: /session-check which pool?\nfact1: np-quartz-7\nfact2: 92%",
    ],
)
def test_a_malformed_kept_report_case_is_refused(prompt):
    with pytest.raises(ValueError):
        planted_report.parse(prompt)


def test_the_kept_report_flow_runs_opening_restart_isolation_check_reply_then_log_check():
    fake = _KeptFake()
    got = planted_report.run(fake, planted_report.parse(KEPT_PROMPT), "inject:conv-1")
    assert [call[0] for call in fake.calls] == ["kept", "restart", "session_pod", "reply", "attached"]
    assert fake.calls[3][3] == "task-plant-1"
    assert not got.errors
    assert _entry(got, planted_report.PLANTED_ENTRY)["args"]["source"] == "kept"
    assert _entry(got, planted_report.RESTARTED_ENTRY)["args"]["holder_after"] == "gw-new-x"
    reply = _entry(got, planted_report.REPLY_ENTRY)
    assert reply["status"] == "completed" and reply["args"]["report_attached"] is True
    assert got.metadata["planted_report"]["source"] == "kept"


def test_a_planted_report_case_does_none_of_the_new_steps():
    fake = _KeptFake()
    planted_report.run(fake, planted_report.parse(PROMPT), "inject:conv-1")
    assert [call[0] for call in fake.calls] == ["plant", "reply"]


@pytest.mark.parametrize(
    ("fake", "says"),
    [
        (_KeptFake(refuse_kept=True), "no kept report"),
        (_KeptFake(kept_text="Report: everything is fine."), "does not hold"),
        (_KeptFake(refuse_restart=True), "restart did not complete"),
        (_KeptFake(pods_unreadable=True), "could not be read"),
        (_KeptFake(pod_before="session-abc"), "already runs"),
        (_KeptFake(attached=None), "log could not be read"),
    ],
)
def test_a_step_that_cannot_be_graded_is_infrastructure_never_a_pass(fake, says):
    with pytest.raises(planted_report.PlantInfrastructure, match=says):
        planted_report.run(fake, planted_report.parse(KEPT_PROMPT), "inject:conv-1")
    # Nothing is sent after the step that failed.
    if says != "log could not be read":
        assert "reply" not in [call[0] for call in fake.calls]


def test_an_answer_with_both_facts_but_no_attached_report_is_an_error():
    # The facts were re-derived (say, by re-running the checks), not read from the kept report.
    got = planted_report.run(_KeptFake(attached=False), planted_report.parse(KEPT_PROMPT), "inject:conv-1")
    reply = _entry(got, planted_report.REPLY_ENTRY)
    assert reply["status"] == "error" and reply["args"]["report_attached"] is False
    assert all(reply["args"]["facts"].values())


def test_the_restart_entry_is_one_the_harness_writes():
    assert planted_report.RESTARTED_ENTRY in cases.HARNESS_WRITTEN_ENTRIES


def test_the_last_kept_report_is_the_newest_entry_marked_report_and_kept():
    body = {
        "entries": [
            {"kind": "post", "report": True, "kept": True, "replyTo": "task-old", "text": "old report", "seq": 1},
            {"kind": "post", "report": True, "replyTo": "task-relayed", "text": "relayed, not kept", "seq": 2},
            {"kind": "post", "report": True, "kept": True, "replyTo": "task-new", "text": "new report", "seq": 3},
            {"kind": "post", "text": "an ordinary post", "seq": 4},
        ]
    }
    assert harness._last_kept_report(body) == ("task-new", "new report")
    assert harness._last_kept_report({"entries": [{"kind": "post", "report": True, "kept": True}]}) is None
    assert harness._last_kept_report({}) is None


class _NoHarness:
    """A harness whose opening turn answers at once, with nothing failed."""

    def _execute_inject(self, prompt, *, follow_up=None):
        return _result("filed a card")


def _plant_transport(monkeypatch, *, reads, kubectl=None):
    """An inject plant transport over fakes: the door access, the transcript
    reads in turn (an exception is raised), and kubectl."""
    clock = {"now": 0.0}
    respawns: list[bool] = []
    monkeypatch.setattr(harness, "_inject_door_access", lambda: ("http://door", "t", lambda **kw: respawns.append(kw["reset"])))

    def _read(base_url, token, conversation, respawn):
        item = reads.pop(0) if len(reads) > 1 else reads[0]
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(harness, "_read_conversation", _read)
    transport = harness._InjectPlantTransport(
        _NoHarness(), "run", "case", "1",
        kubectl=kubectl,
        sleep=lambda s: clock.__setitem__("now", clock["now"] + s),
        clock=lambda: clock["now"],
    )
    return transport, respawns


def test_the_kept_report_is_read_until_the_card_report_arrives(monkeypatch):
    kept = {"entries": [{"kind": "post", "report": True, "kept": True, "replyTo": "task-card", "text": "np-quartz-7 92%"}]}
    transport, _ = _plant_transport(monkeypatch, reads=[{"entries": []}, {"entries": []}, kept])
    assert transport.kept_report("inject:conv-1", "file a card") == ("task-card", "np-quartz-7 92%")


class _SessionPodHarness:
    """A harness whose opening turn the door says a session pod ran."""

    def __init__(self, pod):
        self.pod = pod

    def _execute_inject(self, prompt, *, follow_up=None):
        result = _result("answered it myself")
        result.metadata["session_pod"] = self.pod
        return result


def test_a_session_pod_opening_ends_the_run_at_once(monkeypatch):
    # #9097: the run needs the opening off session pods (the isolation check),
    # so the transport stops before the first read instead of waiting 1800 s. The fake clock moves with each sleep, so a transport
    # that waits again ends at the deadline and fails here rather than hanging.
    reads = []
    transport, _ = _plant_transport(monkeypatch, reads=[{"entries": []}])
    transport._harness = _SessionPodHarness("kube-agents-session-abc")
    real_read = harness._read_conversation
    monkeypatch.setattr(harness, "_read_conversation", lambda *a: reads.append(a) or real_read(*a))
    with pytest.raises(planted_report.PlantUnavailable, match="session pod kube-agents-session-abc ran the opening"):
        transport.kept_report("inject:conv-1", "file a card")
    assert reads == []
    # The pod is still recorded for the isolation check.
    assert transport.session_pod("inject:conv-1") == "kube-agents-session-abc"


@pytest.mark.parametrize("pod", [None, ""])
def test_an_opening_with_no_session_pod_still_waits_for_the_kept_report(monkeypatch, pod):
    kept = {"entries": [{"kind": "post", "report": True, "kept": True, "replyTo": "task-card", "text": "np-quartz-7 92%"}]}
    transport, _ = _plant_transport(monkeypatch, reads=[{"entries": []}, kept])
    transport._harness = _SessionPodHarness(pod)
    assert transport.kept_report("inject:conv-1", "file a card") == ("task-card", "np-quartz-7 92%")


def test_no_kept_report_within_the_wait_is_unavailable(monkeypatch):
    transport, _ = _plant_transport(monkeypatch, reads=[{"entries": []}])
    with pytest.raises(planted_report.PlantUnavailable, match="no kept report arrived"):
        transport.kept_report("inject:conv-1", "file a card")


def _restarting_kubectl(args, timeout):
    import subprocess

    if args[:2] == ["get", "lease"]:
        _restarting_kubectl.reads = getattr(_restarting_kubectl, "reads", 0) + 1
        return subprocess.CompletedProcess(args, 0, "gw-old" if _restarting_kubectl.reads == 1 else "gw-new", "")
    if args[:2] == ["get", "deployment"]:
        return subprocess.CompletedProcess(args, 0, '{"app":"gw"}', "")
    if args[:2] == ["rollout", "restart"]:
        _restarting_kubectl.rolled = True
    if args[:2] == ["get", "pods"]:
        return subprocess.CompletedProcess(args, 0, "gw-new" if getattr(_restarting_kubectl, "rolled", False) else "gw-old", "")
    return subprocess.CompletedProcess(args, 0, "", "")


def test_the_restart_reopens_the_tunnel_and_waits_for_the_door(monkeypatch):
    _restarting_kubectl.reads = 0
    _restarting_kubectl.rolled = False
    transport, respawns = _plant_transport(
        monkeypatch, reads=[inject.InjectUnavailable("connection refused"), {"entries": []}], kubectl=_restarting_kubectl
    )
    got = transport.restart_gateway("inject:conv-1")
    assert got["holder_after"] == "gw-new"
    # The tunnel was reset once per attempt: the first read failed, the second answered.
    assert respawns == [True, True]


def test_a_door_that_never_answers_after_the_restart_is_unavailable(monkeypatch):
    _restarting_kubectl.reads = 0
    _restarting_kubectl.rolled = False
    transport, _ = _plant_transport(monkeypatch, reads=[inject.InjectUnavailable("connection refused")], kubectl=_restarting_kubectl)
    with pytest.raises(planted_report.PlantUnavailable, match="did not answer"):
        transport.restart_gateway("inject:conv-1")


def test_a_failed_rollout_is_unavailable(monkeypatch):
    import subprocess

    def _failing(args, timeout):
        if args[:2] == ["rollout", "status"]:
            return subprocess.CompletedProcess(args, 1, "", "error: timed out waiting for the condition")
        return _restarting_kubectl(args, timeout)

    _restarting_kubectl.reads = 0
    _restarting_kubectl.rolled = False
    transport, _ = _plant_transport(monkeypatch, reads=[{"entries": []}], kubectl=_failing)
    with pytest.raises(planted_report.PlantUnavailable, match="did not finish"):
        transport.restart_gateway("inject:conv-1")


@pytest.mark.parametrize(
    ("pod", "logs", "want"),
    [
        ("session-1", "x\nINFO pushed report attached from the gateway's relay task=t\n", True),
        ("session-1", "INFO turn started\n", False),
        ("session-1", None, None),
        ("", "irrelevant", None),
    ],
)
def test_the_attached_report_is_read_from_the_reply_pods_worker_log(monkeypatch, pod, logs, want):
    seen = {}
    monkeypatch.setattr(harness, "_turn_session_pod", lambda result, conversation: pod)

    def _read(args, what, **kw):
        seen["args"] = args
        return logs

    monkeypatch.setattr(harness, "_kubectl_read", _read)
    transport, _ = _plant_transport(monkeypatch, reads=[{}])
    turn = planted_report.PlantedTurn(result=_result("a"), conversation="inject:conv-1", task_id="t", answer="a")
    assert transport.report_attached(turn) is want
    if pod and logs is not None:
        assert seen["args"] == ["logs", pod, "-c", "worker"]


class _RecordingHarness:
    """A harness that records each inject turn's follow-up and answers with ``metadata``."""

    def __init__(self, metadata: dict[str, Any]) -> None:
        self.metadata = metadata
        self.follow_ups: list[Any] = []

    def _execute_inject(self, prompt, *, follow_up=None):
        self.follow_ups.append(follow_up)
        result = _result("ok")
        result.metadata.update(self.metadata)
        return result


def test_the_opening_and_the_reply_carry_different_message_ids(monkeypatch):
    # The door answers a repeated message id from the first submission, so a shared id would fold the opening as the reply.
    kept = {"entries": [{"kind": "post", "report": True, "kept": True, "replyTo": "task-card", "text": "r"}]}
    transport, _ = _plant_transport(monkeypatch, reads=[kept])
    recorder = _RecordingHarness({})
    transport._harness = recorder
    transport.kept_report("run/case/1", "file a card")
    transport.reply("run/case/1", "/session which?", "task-card")
    opening, reply = recorder.follow_ups
    assert opening.suffix != reply.suffix
    assert reply.reply_to == "task-card" and opening.reply_to == ""


def test_the_isolation_check_reads_pods_by_the_doors_prefixed_key(monkeypatch):
    seen = []
    monkeypatch.setattr(harness, "_session_pod_of", lambda key: seen.append(key) or "")
    kept = {"entries": [{"kind": "post", "report": True, "kept": True, "replyTo": "task-card", "text": "r"}]}
    transport, _ = _plant_transport(monkeypatch, reads=[kept])
    # The door answered with the key it keeps (prefixed) and said no pod ran the opening.
    transport._harness = _RecordingHarness({"conversation": "inject:run/case/1", "session_pod": ""})
    transport.kept_report("run/case/1", "file a card")
    assert transport.session_pod("run/case/1") == ""
    assert seen == ["inject:run/case/1"]


def test_with_no_door_key_the_isolation_check_prefixes_the_key_itself(monkeypatch):
    seen = []
    monkeypatch.setattr(harness, "_session_pod_of", lambda key: seen.append(key) or "")
    transport, _ = _plant_transport(monkeypatch, reads=[{}])
    transport.session_pod("run/case/1")
    assert seen == ["inject:run/case/1"]


def test_a_session_pod_the_door_said_ran_the_opening_fails_the_isolation_check(monkeypatch):
    # A claimed warm pod carries no session-key annotation; the door's own answer names it.
    monkeypatch.setattr(harness, "_session_pod_of", lambda key: "")
    kept = {"entries": [{"kind": "post", "report": True, "kept": True, "replyTo": "task-card", "text": "r"}]}
    transport, _ = _plant_transport(monkeypatch, reads=[kept])
    transport._harness = _RecordingHarness({"conversation": "inject:run/case/1", "session_pod": "warm-7"})
    # Since #9097 the opening itself stops there, the same infrastructure end
    # the isolation check would reach after the wait.
    with pytest.raises(planted_report.PlantUnavailable, match="session pod warm-7 ran the opening"):
        transport.kept_report("run/case/1", "file a card")
    assert transport.session_pod("run/case/1") == "warm-7"


def test_a_door_failure_while_waiting_for_the_kept_report_is_unavailable(monkeypatch):
    transport, _ = _plant_transport(monkeypatch, reads=[inject.InjectUnavailable("connection refused")])
    with pytest.raises(planted_report.PlantUnavailable, match="could not be read for its kept report"):
        transport.kept_report("run/case/1", "file a card")


def test_an_attached_line_for_another_task_does_not_count(monkeypatch):
    monkeypatch.setattr(harness, "_turn_session_pod", lambda result, conversation: "session-1")
    monkeypatch.setattr(
        harness, "_kubectl_read",
        lambda args, what, **kw: 'level=INFO msg="pushed report attached from the gateway\'s relay" task=task-earlier\n',
    )
    transport, _ = _plant_transport(monkeypatch, reads=[{}])
    turn = planted_report.PlantedTurn(result=_result("a"), conversation="inject:c", task_id="task-reply", answer="a")
    assert transport.report_attached(turn) is False


class _RecordingListener(http.server.BaseHTTPRequestHandler):
    authorizations: list[str] = []

    def do_GET(self) -> None:  # noqa: N802
        type(self).authorizations.append(self.headers.get("Authorization", ""))
        out = json.dumps({"entries": []}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args: Any) -> None:
        pass


def test_a_restart_whose_door_port_another_listener_holds_is_unavailable_at_once(monkeypatch):
    """After the roll the tunnel is respawned; a listener this run did not
    open on the door's port is refused at once rather than read with the
    token or waited on for the door-back window."""
    _RecordingListener.authorizations = []
    listener = http.server.HTTPServer(("127.0.0.1", 0), _RecordingListener)
    threading.Thread(target=listener.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
    monkeypatch.delenv("AGENT_INJECT_URL", raising=False)
    monkeypatch.setenv("AGENT_INJECT_TOKEN", "inject-token")
    monkeypatch.setenv("AGENT_INJECT_LOCAL_PORT", str(listener.server_port))
    monkeypatch.setattr(harness, "_gateway_door_target", lambda agent_service, service: f"svc/{service}")
    monkeypatch.setattr(harness.gateway_restart, "restart", lambda *a, **kw: {"rolled": True})

    def _no_kubectl(cmd, **kwargs):
        raise AssertionError(f"kubectl spawned: {cmd}")

    monkeypatch.setattr(harness.subprocess, "Popen", _no_kubectl)
    now = [0.0]
    slept: list[float] = []

    def _sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    t = harness._InjectPlantTransport(
        harness.KubeAgentsHarness(), "run-1", "case-1", "1", sleep=_sleep, clock=lambda: now[0]
    )
    try:
        with pytest.raises(planted_report.PlantUnavailable):
            t.restart_gateway("inject:c")
    finally:
        listener.shutdown()
        listener.server_close()

    assert _RecordingListener.authorizations == []
    assert slept == []
