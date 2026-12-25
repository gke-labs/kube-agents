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
"""The option click (option_click): its directive, its entries, and the
harness's run of both uses against a stub door.

The stub serves one transcript with the routes of the inject door: the plant
route, the submit, the read with its probe, and the cancel. It keeps its plants
for each conversation, and it refuses a click as the door does. A count of reads
moves the first task from ``submitted`` to
``working`` and to its end, so no test depends on a time. A script of faults
for one call makes the tunnel drop, a standby answer, or a reply get lost, and
the stub answers a second POST of a message id as the door does.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import pytest
import yaml
from conftest import FIXTURE_RUNS, INJECT_RUN, write_run
from devops_bench.agents import AgentResult

from kube_agents_bench import board, cases, harness, option_click, planted_report, scoring
from kube_agents_bench import inject_transport as inject

DIRECTIVE = option_click.DIRECTIVE
GATEWAY = Path(__file__).resolve().parents[2] / "a2a" / "gateway"

REPORT = "## What to do\n\n- **Option A:** set spec.maxUnavailable to 1.\n- **Option B:** set spec.minAvailable to 1."
REPORT_FIELD = REPORT.replace("\n", "\\n")
REPLY = "apply Option B"
RUNNING_ASK = "/session Run the shell command `sleep 300` in your terminal, then reply with the single word DONE."
CLICK = f"{DIRECTIVE}\nreport: {REPORT_FIELD}\nclick: {REPLY}\n"
CLICK_WHILE_RUNNING = f"{CLICK}running: {RUNNING_ASK}\n"

TOKEN = "stub-inject-token"
RUN_ID = "run-click"
CASE_ID = "case-click"
REPETITION = "1"
KEY = "inject:" + inject.conversation_key(RUN_ID, CASE_ID, REPETITION)
MESSAGE_ID = inject.message_id(RUN_ID, CASE_ID, REPETITION)
CONTEXT_ID = "ctx-click"
ROOT = "planted-0a1b"
PLANT_ID = "inj-1"
FIRST_TASK = "task-first"
CLICK_TASK = "task-click"
FIRST_ANSWER = "DONE"
OPTION_B_ANSWER = "Opened the pull request for Option B."
NOT_STARTED = "⚠️ not started: "
#: What the gateway posts when it refuses an option click that carries no
#: report on the session route (``noticeOptionClickNoReport`` in
#: ``a2a/gateway/profiles.go``), after its "not started" prefix.
NO_REPORT_NOTICE = "this button does not work in this thread; say what to apply in your own words"
QUEUED_NOTICE = "⏳ **queued** — every session worker is busy"
#: What the stub's gateway does with a click that starts no task: the refusal
#: code of its answer and the text that it posts.
CLICK_ANSWERS = {
    "refuse": (inject.REFUSAL_NO_TASK, NOT_STARTED + option_click.REFUSED_NOTICE),
    "steer": (inject.REFUSAL_NO_TASK, option_click.STEER_ACKS[0]),
    "nothing-to-apply": (inject.REFUSAL_NO_TASK, "nothing to apply"),
    "no-report": (inject.REFUSAL_NO_TASK, NOT_STARTED + NO_REPORT_NOTICE),
    "no-text": (inject.REFUSAL_NO_TASK, ""),
    "queued": (inject.REFUSAL_QUEUED, QUEUED_NOTICE),
    "no-answer": (inject.REFUSAL_NO_ANSWER, ""),
    "publish-failed": (inject.REFUSAL_PUBLISH_FAILED, ""),
    "unverified-author": (inject.REFUSAL_UNVERIFIED_AUTHOR, ""),
}
#: The four calls of a click while a task runs that go to the door before the
#: wait for the end of the first task.
PREFLIGHT, RUNNING_ASK_POST, AWAIT_WORKING, CLICK_POST = "preflight", "running-ask", "await-working", "click"
#: The faults of the stub's script, each for one request of a call. ``drop``:
#: the tunnel dropped, and the door did not get the request. ``standby``: a
#: standby answered. ``error``: a status that the retry set does not cover.
#: ``lost-reply``: the door did the request, and its reply did not arrive.
#: ``proxy-502`` and ``proxy-504``: an error answer that the retry set covers,
#: with no wait named, as a proxy in front of the door gives.
#: ``first-not-answered``: the answer of the door to a second POST of a message
#: id while its first POST has no answer (``answerDuplicate`` in
#: ``a2a/gateway/inject.go``): a 200 with the code ``no-answer`` and no task.
DROP, STANDBY, ERROR, LOST_REPLY = "drop", "standby", "error", "lost-reply"
PROXY_502, PROXY_504 = "proxy-502", "proxy-504"
FIRST_NOT_ANSWERED = "first-not-answered"
#: The status of the stub for a request that gets no reply.
NO_REPLY = 0
STANDBY_STATUS = 503
#: What the stub answers for a fault with which the door did not do the request.
NOT_DONE = {
    DROP: (NO_REPLY, {}),
    STANDBY: (STANDBY_STATUS, {"error": "this gateway replica is the standby"}),
    ERROR: (500, {"error": "the door failed"}),
    PROXY_502: (502, {"error": "bad gateway"}),
    PROXY_504: (504, {"error": "gateway timeout"}),
    FIRST_NOT_ANSWERED: (
        200,
        {
            "conversation": KEY, "accepted": False, "refusal": inject.REFUSAL_NO_ANSWER, "deduplicated": True,
            "note": "the first POST with this message id has not been answered", "entries": [],
            "firstEventGraceSeconds": 1,
        },
    ),
}


def door_key(conversation: str) -> str:
    """The key of a conversation as the door spells it, with its prefix."""
    return conversation if conversation.startswith("inject:") else "inject:" + conversation


def entry(seq: int, kind: str, **fields: Any) -> dict[str, Any]:
    return {"seq": seq, "kind": kind, "ts": "2026-12-14T00:00:00Z", **fields}


# --- the directive ---------------------------------------------------------


def test_only_a_prompt_whose_first_line_is_the_directive_is_one():
    assert option_click.is_option_click(CLICK)
    assert option_click.parse("apply Option B") is None
    assert option_click.parse(f"check this\n{DIRECTIVE}") is None


def test_the_fields_parse_and_the_report_gets_its_line_breaks():
    assert option_click.parse(CLICK) == option_click.Click(report=REPORT, click=REPLY)
    assert option_click.parse(CLICK_WHILE_RUNNING) == option_click.Click(report=REPORT, click=REPLY, running=RUNNING_ASK)
    assert option_click.parse(f"{DIRECTIVE}\nreport: one fix\n\nclick: apply\n").click == "apply"


@pytest.mark.parametrize(
    ("prompt", "why"),
    [
        (f"{DIRECTIVE} click: apply\nreport: r", "alone on the first line"),
        (f"{DIRECTIVE}\nclick: apply", "missing report"),
        (f"{DIRECTIVE}\nreport: r", "missing click"),
        (f"{DIRECTIVE}\nreport: r\nclick: apply\nreply: apply", "is not one of the fields"),
        (f"{DIRECTIVE}\nreport: r\nclick: apply\nrunning", "is not one of the fields"),
        (f"{DIRECTIVE}\nreport: r\nclick: apply\nclick: apply Option A", "click is given twice"),
        (f"{DIRECTIVE}\nreport: \\n\nclick: apply", "report is empty"),
        (f"{DIRECTIVE}\nreport: r\nclick: apply\nrunning:", "running is empty"),
    ],
    ids=[
        "fields-on-the-first-line", "missing-report", "missing-click", "unknown-key", "key-with-no-colon",
        "key-given-twice", "empty-report", "empty-running",
    ],
)
def test_a_malformed_case_is_refused(prompt, why):
    with pytest.raises(ValueError, match=why):
        option_click.parse(prompt)


@pytest.mark.parametrize(
    "click",
    ["apply Option b", "apply option B", "Apply", "apply Option AB", "apply Option B please", "open Option B"],
    ids=["small-letter", "small-option", "capital-apply", "two-letters", "more-words", "another-verb"],
)
def test_a_click_whose_text_the_door_refuses_is_refused_when_the_case_is_read(click):
    with pytest.raises(ValueError, match="fixed option reply"):
        option_click.parse(f"{DIRECTIVE}\nreport: r\nclick: {click}")


def test_the_incident_source_field_marks_the_plant_as_an_alert_runs():
    """Without the field, the plant has no mark. With its one value, the click
    plants the report as the post of an alert route's run, also beside
    ``running:`` and ``confirm:``."""
    assert not option_click.parse(CLICK).alert_run
    marked = option_click.parse(f"{CLICK}incident_source: {option_click.ALERT_SOURCE}\n")
    assert marked == option_click.Click(report=REPORT, click=REPLY, incident_source=option_click.ALERT_SOURCE)
    assert marked.alert_run
    assert option_click.parse(f"{CLICK_WHILE_RUNNING}incident_source: {option_click.ALERT_SOURCE}\n").alert_run
    assert option_click.parse(f"{CLICK}confirm: yes\nincident_source: {option_click.ALERT_SOURCE}\n").alert_run


@pytest.mark.parametrize(
    ("line", "why"),
    [
        ("incident_source: a2a-schedule", "incident_source must be 'a2a-alert'"),
        ("incident_source: alert", "incident_source must be 'a2a-alert'"),
        ("incident_source: A2A-ALERT", "incident_source must be 'a2a-alert'"),
        ("incident_source: true", "incident_source must be 'a2a-alert'"),
        ("incident_source:", "incident_source is empty"),
        ("incident_source: a2a-alert\nincident_source: a2a-alert", "incident_source is given twice"),
    ],
    ids=["another-source", "a-short-word", "capitals", "a-flag", "empty", "given-twice"],
)
def test_an_incident_source_that_is_not_the_alert_runs_is_refused(line, why):
    """The plant of the door can give a report one incident source. A case
    that names another word would run on a plant with no mark."""
    with pytest.raises(ValueError, match=why):
        option_click.parse(f"{CLICK}{line}\n")


def test_the_alert_source_and_the_mark_of_the_plant_are_the_gateways():
    """The bench cannot import the gateway, so the Go source is read: the
    word of ``incident_source:`` is the incident source of an alert run, and
    the key that the harness sends is the key that the plant route reads and
    answers."""
    lib = (GATEWAY.parent / "lib" / "trigger_submit.go").read_text(encoding="utf-8")
    assert f'const IncidentSourceAlert = "{option_click.ALERT_SOURCE}"' in lib
    plant = (GATEWAY / "inject_plant.go").read_text(encoding="utf-8")
    tag = f'`json:"{inject.PLANT_ALERT_RUN_FIELD},omitempty"`'
    assert len(re.findall(rf"^\s*AlertRun\s+(?:plantMark|bool)\s+{re.escape(tag)}$", plant, re.MULTILINE)) == 2, (
        "the request and the answer of the plant route each have the AlertRun field with this key"
    )


def test_the_entries_are_harness_written_and_the_directive_is_known():
    assert option_click.REFUSED_ENTRY in cases.HARNESS_WRITTEN_ENTRIES
    assert option_click.NO_TASK_ENTRY in cases.HARNESS_WRITTEN_ENTRIES
    assert DIRECTIVE in harness._KNOWN_DIRECTIVES
    assert harness._unknown_directive(CLICK) == ""


# --- the inject transport's clicked field ----------------------------------


def _captured_payloads(monkeypatch: pytest.MonkeyPatch, reply: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Answer each request with ``reply`` and record the POST bodies."""
    sent: list[dict[str, Any]] = []

    def request(url: str, timeout: float, token: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        if payload is not None:
            sent.append(payload)
        return reply or {"taskId": "t-1", "conversation": "inject:c"}

    monkeypatch.setattr(inject, "_request", request)
    return sent


def _task(**fields: Any) -> inject.InjectTask:
    return inject.InjectTask(**{"base_url": "http://door", "conversation": "c", "prompt": REPLY, "token": "tok", **fields})


def test_the_submit_carries_clicked_for_a_click(monkeypatch):
    sent = _captured_payloads(monkeypatch)
    _task(clicked="inj-7").submit()
    assert sent == [{"conversation": "c", "author": inject.DEFAULT_AUTHOR, "text": REPLY, "clicked": "inj-7"}]


def test_the_submit_carries_no_clicked_by_default(monkeypatch):
    sent = _captured_payloads(monkeypatch)
    _task().submit()
    assert sent == [{"conversation": "c", "author": inject.DEFAULT_AUTHOR, "text": REPLY}]


@pytest.mark.parametrize(
    "fields",
    [
        {"reply_to": "planted-0a1b"},
        {"intent": inject.INTENT_CONFIRM},
        {"profile": "cluster"},
        {"parameters": {"project": "p1"}},
    ],
    ids=["replyTo", "intent", "profile", "parameters"],
)
def test_a_click_with_a_field_the_door_refuses_is_refused_before_anything_is_sent(monkeypatch, fields):
    sent = _captured_payloads(monkeypatch)
    with pytest.raises(ValueError, match="an inject click takes no"):
        _task(clicked="inj-7", **fields)
    assert sent == []


@pytest.mark.parametrize(
    "text",
    ["apply Option B\n", " apply", "apply Option b", "apply Option 1", "yes"],
    ids=["trailing-line-break", "leading-space", "small-letter", "digit", "another-word"],
)
def test_a_click_with_another_text_is_refused_before_anything_is_sent(monkeypatch, text):
    sent = _captured_payloads(monkeypatch)
    with pytest.raises(ValueError, match="fixed option reply"):
        _task(clicked="inj-7", prompt=text)
    assert sent == []
    # The same text as a typed message is sent.
    _task(prompt=text).submit()
    assert [payload["text"] for payload in sent] == [text]


@pytest.mark.parametrize(
    "text", ["apply", "apply Option A", "apply Option Z"], ids=["apply", "apply-Option-A", "apply-Option-Z"]
)
def test_each_fixed_option_reply_is_a_click_text(text):
    assert inject.is_option_reply(text)
    assert _task(clicked="inj-7", prompt=text).clicked == "inj-7"


def test_the_fixed_option_reply_is_the_gateways():
    """The door answers a click with another text with a 400, so this side
    matches the same set. The bench cannot import the gateway, so the Go
    source is read."""
    source = (GATEWAY.parent / "lib" / "chattext" / "optionreply.go").read_text(encoding="utf-8")
    found = re.search(r"optionReplyRE = regexp\.MustCompile\(`\^(.*)\$`\)", source)
    assert found, "optionReplyRE is gone from optionreply.go"
    assert found.group(1) == inject.OPTION_REPLY.pattern


def test_the_entries_of_the_answer_are_kept(monkeypatch):
    notice = entry(4, "post", text=NOT_STARTED + option_click.REFUSED_NOTICE)
    _captured_payloads(monkeypatch, {"conversation": "inject:c", "refusal": "no-task", "entries": [notice, "not an entry"]})
    task = _task(clicked="inj-7")
    assert task.submit() == ""
    assert task.answer_entries == [notice]


# --- the gateway's texts ---------------------------------------------------


def _go_string(source: str, name: str) -> str:
    """The value of the Go string constant ``name`` in the gateway's ``source`` file."""
    found = re.search(rf'^\s*{name}\s*=\s*"([^"]*)"$', (GATEWAY / source).read_text(encoding="utf-8"), re.MULTILINE)
    assert found, f"{name} is gone from {source}"
    return found.group(1)


def test_the_refusal_notice_is_the_gateways():
    """The harness finds the gateway's refusal of an option click by this
    text. The bench cannot import the gateway, so the Go source is read."""
    assert _go_string("profiles.go", "noticeOptionClickWhileRunning") == option_click.REFUSED_NOTICE


def test_the_steer_acknowledgements_are_the_gateways():
    """inject_transport.STEER_ACKS, which option_click uses; the no-first-event ack is
    a format string, matched by its text before the task id."""
    assert option_click.STEER_ACKS == (
        _go_string("gateway.go", "ackSteerQueued"),
        _go_string("gateway.go", "ackSteerSession"),
        _go_string("gateway.go", "steerNoFirstEventAck").split("%s", 1)[0],
    )


# --- the entries -----------------------------------------------------------


def test_the_planted_message_is_the_report_entry_under_the_root():
    entries = [
        entry(1, "post", messageId="inj-0", text="a card report", report=True, replyTo="task-9", kept=True),
        entry(2, "post", messageId="inj-5", text=REPORT, replyTo=ROOT),
        entry(3, "post", messageId=PLANT_ID, text=REPORT, report=True, replyTo=ROOT, kept=True),
    ]
    assert option_click.planted_message_id(entries, ROOT) == PLANT_ID
    assert option_click.planted_message_id(entries[:2], ROOT) == ""
    assert option_click.planted_message_id(None, ROOT) == ""


def _refusal(text: str = NOT_STARTED + option_click.REFUSED_NOTICE, **fields: Any) -> list[dict[str, Any]]:
    return [entry(7, "post", messageId="inj-7", text=text, **fields)]


def test_a_refused_click_with_the_notice_and_no_steer_passes():
    got = option_click.refused_entry(_refusal(), inject.REFUSAL_NO_TASK, "")
    assert got["name"] == option_click.REFUSED_ENTRY
    assert got["status"] == "completed", got
    assert got["args"] == {"code": "no-task", "task_id": None, "refusal_notice": True, "steer_acknowledged": False}


@pytest.mark.parametrize(
    ("entries", "code", "task_id", "why"),
    [
        (_refusal(), inject.REFUSAL_NO_TASK, CLICK_TASK, "the click started task"),
        (_refusal(), inject.REFUSAL_QUEUED, "", "the code 'queued'"),
        (_refusal(), "", "", "the code 'none'"),
        ([], inject.REFUSAL_NO_TASK, "", "does not hold the refusal notice"),
        (_refusal(option_click.STEER_ACKS[0]), inject.REFUSAL_NO_TASK, "", "does not hold the refusal notice"),
        (_refusal(report=True), inject.REFUSAL_NO_TASK, "", "does not hold the refusal notice"),
        (_refusal() + _refusal(option_click.STEER_ACKS[0]), inject.REFUSAL_NO_TASK, "", "acknowledgement of a steer"),
        (_refusal() + _refusal(option_click.STEER_ACKS[1]), inject.REFUSAL_NO_TASK, "", "acknowledgement of a steer"),
    ],
    ids=["task", "queued", "no-code", "no-entries", "steer-only", "notice-in-a-report", "steer-queued", "steer-session"],
)
def test_any_other_answer_fails_the_refused_entry(entries, code, task_id, why):
    got = option_click.refused_entry(entries, code, task_id)
    assert got["status"] == "error" and why in got["result"], got


def test_an_edit_shows_its_text_as_a_post_does():
    got = option_click.refused_entry([entry(7, "edit", messageId="inj-7", text=option_click.STEER_ACKS[0])], "no-task", "")
    assert got["args"]["steer_acknowledged"] is True


@pytest.mark.parametrize(
    ("entries", "want"),
    [
        ([entry(2, "task", taskId=FIRST_TASK), entry(3, "terminal", taskId=FIRST_TASK), entry(4, "task", taskId=CLICK_TASK)], True),
        ([entry(2, "task", taskId=FIRST_TASK), entry(3, "task", taskId=CLICK_TASK), entry(4, "terminal", taskId=FIRST_TASK)], False),
        ([entry(2, "task", taskId=FIRST_TASK), entry(3, "task", taskId=CLICK_TASK)], False),
        ([entry(2, "task", taskId=FIRST_TASK), entry(3, "terminal", taskId=FIRST_TASK)], True),
        ([entry(2, "terminal", taskId="task-9"), entry(3, "task", taskId=FIRST_TASK), entry(4, "task", taskId=CLICK_TASK)], False),
    ],
    ids=["ended-first", "opened-first", "not-ended", "ended-and-no-entry", "the-end-of-another-task"],
)
def test_the_order_is_read_from_the_transcript(entries, want):
    assert option_click.ended_before_click(entries, FIRST_TASK, CLICK_TASK) is want


def test_a_transcript_with_the_first_task_alone_passes_the_no_task_entry():
    got = option_click.no_task_entry([entry(2, "task", taskId=FIRST_TASK), entry(3, "post", text="x")], FIRST_TASK)
    assert got["name"] == option_click.NO_TASK_ENTRY
    assert got["status"] == "completed", got
    assert got["args"] == {"first_task": FIRST_TASK, "other_tasks": []}


def test_a_second_task_entry_fails_the_no_task_entry():
    got = option_click.no_task_entry([entry(2, "task", taskId=FIRST_TASK), entry(5, "task", taskId=CLICK_TASK)], FIRST_TASK)
    assert got["status"] == "error" and CLICK_TASK in got["result"], got
    assert got["args"]["other_tasks"] == [CLICK_TASK]


# --- the stub door ---------------------------------------------------------


class _DoorHandler(BaseHTTPRequestHandler):
    server: _Door

    def _respond(self, status: int, body: dict[str, Any]) -> None:
        if status == NO_REPLY:
            # The connection closes, and the client gets no response.
            self.close_connection = True
            return
        payload = json.dumps(body).encode()
        self.send_response(status)
        if status == STANDBY_STATUS:
            # A standby names a wait (``standbyHandler`` in ``a2a/gateway/standby.go``).
            self.send_header(inject.RETRY_AFTER_HEADER, "2")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _authorized(self) -> bool:
        if self.headers.get(inject.AUTHORIZATION_HEADER, "") == inject.BEARER_PREFIX + TOKEN:
            return True
        self._respond(401, {"error": "the inject door requires a bearer token"})
        return False

    def do_POST(self) -> None:
        if not self._authorized():
            return
        request = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        path = urlparse(self.path).path
        with self.server.lock:
            self.server.requests += 1
            if path.endswith(inject.CANCEL_SUFFIX):
                status, body = self.server.cancel(request)
            elif path.endswith(inject.PLANT_REPORT_SUFFIX):
                planted_on = unquote(path[len(inject.CONVERSATIONS_PATH) : -len(inject.PLANT_REPORT_SUFFIX)])
                status, body = self.server.plant(door_key(planted_on), request)
            else:
                status, body = self.server.post(request)
        self._respond(status, body)

    def do_GET(self) -> None:
        if not self._authorized():
            return
        query = parse_qs(urlparse(self.path).query)
        with self.server.lock:
            self.server.requests += 1
            status, body = self.server.read(
                int(query.get("after", ["0"])[0]), inject.PROBE_PARAM in query, query.get("task", [""])[0]
            )
        self._respond(status, body)

    def log_message(self, format: str, *args: Any) -> None:
        pass


class _Door(ThreadingHTTPServer):
    """One transcript of the inject door. The script fields say what the
    gateway behind it does; the other fields record what the harness sent."""

    def setup(self) -> None:
        self.lock = threading.Lock()
        self.entries: list[dict[str, Any]] = []
        self.requests = 0
        # The door's record of its plants, for each conversation: the id of
        # the post, and its root.
        self.plants: dict[str, dict[str, str]] = {}
        self.planted_text = ""
        self.plant_requests: list[dict[str, Any]] = []
        # The requests that the door did, in order: ``plant``, ``ask`` for a
        # typed message and ``click``. A test adds its own steps.
        self.order: list[str] = []
        self.submissions: list[dict[str, Any]] = []
        self.refusals: list[str] = []
        self.cancels: list[dict[str, Any]] = []
        # The task that the record holds, its executor state, and the count of
        # probed reads that showed it.
        self.active = ""
        self.state = ""
        self.ended: list[str] = []
        self.reads = 0
        self.reads_at_click: int | None = None
        self.state_at_click = ""
        self.reads_after_click: int | None = None
        # The script.
        self.plant_status = 200
        self.plant_shown = True
        # A door from before the alert-run mark drops the key and answers
        # without it.
        self.plant_keeps_mark = True
        # The number of the plant that the door refuses, or 0 for none.
        self.refused_plant = 0
        self.transcript_read_fails = False
        self.preflight_fails = False
        self.first_refusal = ""
        self.working_after_reads = 2
        self.ends_at_read = 0
        self.ends_after_reads = 2
        # A first task that gets no click ends after this count of reads, so
        # a harness that sends no click fails a test and does not wait.
        self.ends_with_no_click_after_reads = 50
        self.first_end = (inject.STATE_COMPLETED, "")
        self.ends_before_click = False
        self.click_while_running = "refuse"
        self.idle_click_starts_task = True
        # The task of a click with no task running ends at once, or it runs on.
        self.idle_click_task_ends = True
        self.idle_click_answer = "nothing-to-apply"
        # The count of the first clicks with no task running that the gateway
        # refuses with its notice: its record still holds the turn before.
        self.idle_clicks_refused_first = 0
        # The front door that the probe reports for each turn, or "" for a
        # door from before the field.
        self.route = ""
        # The gateway starts a task for the click when the first task ends.
        self.late_click_task = False
        self.reads_fail_after_click = False
        # The faults of each call, one for each of its next requests, and the
        # count of the requests of each call.
        self.faults: dict[str, list[str]] = {}
        self.calls: dict[str, int] = {}
        # The first answer to each message id, for a second POST of it.
        self.answers: dict[str, dict[str, Any]] = {}

    def _fault(self, call: str) -> str:
        """Count one request of ``call``, and take its fault from the script, or ``""``."""
        self.calls[call] = self.calls.get(call, 0) + 1
        return self.faults[call].pop(0) if self.faults.get(call) else ""

    def post(self, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """One POST of the running ask or of the click, with its fault."""
        fault = self._fault(CLICK_POST if inject.CLICKED_FIELD in request else RUNNING_ASK_POST)
        if fault in NOT_DONE:
            return NOT_DONE[fault]
        answer = self.submit(request)
        return (NO_REPLY, {}) if fault == LOST_REPLY else answer

    def _append(self, kind: str, **fields: Any) -> None:
        self.entries.append(entry(len(self.entries) + 1, kind, **fields))

    def _end_first(self, state: str = "", reason: str = "") -> None:
        if not state:
            state, reason = self.first_end
        if state == inject.STATE_COMPLETED:
            self._append(inject.ENTRY_POST, text=FIRST_ANSWER, messageId="inj-first-answer")
        self._append(
            inject.ENTRY_TERMINAL, taskId=FIRST_TASK, state=state, source=inject.TERMINAL_SOURCE_EXECUTOR, reason=reason
        )
        self.ended.append(FIRST_TASK)
        self.active = ""
        if self.late_click_task and self.reads_after_click is not None:
            self._append(inject.ENTRY_TASK, taskId=CLICK_TASK)

    def plant(self, key: str, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        number = len(self.plant_requests) + 1
        if self.plant_status != 200:
            return self.plant_status, {"error": "the plant route is not armed on this inject door"}
        if number == self.refused_plant:
            return 500, {"error": "the door failed"}
        # The door mints an id and a root for each plant. The first plant has
        # the two that the tests name.
        message_id, root = (PLANT_ID, ROOT) if number == 1 else (f"{PLANT_ID}-{number}", f"{ROOT}-{number}")
        self.plants.setdefault(key, {})[message_id] = root
        self.plant_requests.append(dict(request))
        self.order.append("plant")
        self.planted_text = str(request.get("text") or "")
        if self.plant_shown:
            self._append(
                inject.ENTRY_POST, messageId=message_id, text=self.planted_text,
                **{inject.ENTRY_REPORT_FIELD: True, inject.ENTRY_REPLY_TO_FIELD: root, "kept": True},
            )
        answer: dict[str, Any] = {"conversation": key, "root": root, "messageId": message_id}
        if self.plant_keeps_mark and request.get(inject.PLANT_ALERT_RUN_FIELD) is True:
            answer[inject.PLANT_ALERT_RUN_FIELD] = True
        return 200, answer

    def _click_fault(self, request: dict[str, Any]) -> str:
        """Why the door answers a click with a 400, as ``clickedRoot`` in
        ``a2a/gateway/inject_plant.go`` decides, or ``""``."""
        if any(request.get(key) for key in (inject.REPLY_TO_FIELD, inject.INTENT_FIELD, "profile", "parameters")):
            return "clicked goes with no replyTo, no intent, no profile and no parameters"
        if request.get("text") not in ("apply", "apply Option A", "apply Option B"):
            return "clicked goes with a fixed option reply as text"
        if request[inject.CLICKED_FIELD] not in self.plants.get(door_key(str(request.get("conversation") or "")), {}):
            return "clicked names no report that the plant route planted on this conversation"
        return ""

    def submit(self, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        self.submissions.append(request)
        before = len(self.entries)
        message_id = str(request.get("messageId") or "")
        reply = {"conversation": KEY, "messageId": message_id, "firstEventGraceSeconds": 1}
        if message_id and message_id in self.answers:
            # ``answerDuplicate`` in ``a2a/gateway/inject.go``: the task and the
            # code of the first answer, and the whole transcript.
            return 200, {**reply, "entries": list(self.entries), "deduplicated": True, **self.answers[message_id]}

        def answer(**fields: Any) -> tuple[int, dict[str, Any]]:
            self.answers[message_id] = fields
            return 200, {**reply, "entries": self.entries[before:], **fields}

        if inject.CLICKED_FIELD not in request:
            # The running ask.
            if self.first_refusal:
                return answer(accepted=False, refusal=self.first_refusal, note="the door started nothing")
            self.order.append("ask")
            self.active, self.state = FIRST_TASK, inject.STATE_SUBMITTED
            self._append(inject.ENTRY_TASK, taskId=FIRST_TASK)
            return answer(taskId=FIRST_TASK, accepted=True)
        fault = self._click_fault(request)
        if fault:
            self.refusals.append(fault)
            return 400, {"error": fault}
        self.order.append("click")
        self.reads_at_click, self.state_at_click = self.reads, self.state
        if self.active and self.ends_before_click:
            self._end_first()
        if self.active:
            self.reads_after_click = 0
        if not self.active and self.idle_clicks_refused_first:
            self.idle_clicks_refused_first -= 1
            code, text = CLICK_ANSWERS["refuse"]
            self._append(inject.ENTRY_POST, text=text, messageId="inj-gateway")
            return answer(accepted=False, refusal=code, note="the gateway answered this turn without starting a task")
        if (self.active and self.click_while_running == "open") or (not self.active and self.idle_click_starts_task):
            self._append(inject.ENTRY_TASK, taskId=CLICK_TASK)
            if not self.active and not self.idle_click_task_ends:
                self.active, self.state = CLICK_TASK, inject.STATE_WORKING
            elif not self.active:
                # No task runs: the click's turn runs, and here it ends at once.
                self._append(inject.ENTRY_POST, text=OPTION_B_ANSWER, messageId="inj-click-answer")
                self._append(
                    inject.ENTRY_TERMINAL, taskId=CLICK_TASK, state="completed", source=inject.TERMINAL_SOURCE_EXECUTOR
                )
                self.ended.append(CLICK_TASK)
            return answer(taskId=CLICK_TASK, accepted=True)
        code, text = CLICK_ANSWERS[self.click_while_running if self.active else self.idle_click_answer]
        if text:
            self._append(inject.ENTRY_POST, text=text, messageId="inj-gateway")
        return answer(accepted=False, refusal=code, note="the gateway answered this turn without starting a task")

    def cancel(self, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        self.cancels.append(request)
        if self.active == CLICK_TASK and request.get("taskId") == CLICK_TASK:
            self.active = ""
        elif self.active and request.get("taskId") == self.active:
            # The executor confirms the stop of the task that the record holds.
            self._end_first(inject.STATE_CANCELED, "reason: canceled-by-request")
        return 200, {"conversation": KEY, "entries": [], "cancelPublished": True}

    def read(self, after: int, probed: bool, task: str) -> tuple[int, dict[str, Any]]:
        call = ""
        if probed and not self.submissions:
            call = PREFLIGHT
        elif probed and self.active == FIRST_TASK and self.reads_after_click is None and not self.cancels:
            call = AWAIT_WORKING
        fault = self._fault(call) if call else ""
        if fault:
            return NOT_DONE[fault]
        failed = (
            (self.reads_fail_after_click and self.reads_after_click is not None)
            or (self.transcript_read_fails and not probed and not self.submissions)
            or (self.preflight_fails and probed and not self.submissions)
        )
        if failed:
            return 500, {"error": "the door failed"}
        if probed and self.active == FIRST_TASK:
            self.reads += 1
            if self.reads >= self.working_after_reads:
                self.state = inject.STATE_WORKING
            if self.reads_after_click is not None:
                self.reads_after_click += 1
            ends_at = self.ends_at_read or (self.ends_with_no_click_after_reads if self.reads_after_click is None else 0)
            if (ends_at and self.reads >= ends_at) or (
                self.reads_after_click is not None and self.reads_after_click >= self.ends_after_reads
            ):
                self._end_first()
        body: dict[str, Any] = {
            "conversation": KEY,
            "entries": [e for e in self.entries if e["seq"] > after],
            "lastSeq": len(self.entries),
        }
        if probed:
            probe: dict[str, Any] = {
                "backend": "inject", "injectOnly": True, "graceSeconds": 1, "active": bool(self.active),
                "contextId": CONTEXT_ID,
            }
            if self.route:
                probe[inject.PROBE_ROUTE_KEY] = self.route
            if self.active:
                probe.update(taskId=self.active, executorState=self.state, final=False, ageSeconds=0)
            elif task in self.ended:
                # A task that ended, read by its id after the record released it.
                probe.update(
                    taskId=task, executorState=inject.STATE_COMPLETED, final=True,
                    terminalSource=inject.TERMINAL_SOURCE_EXECUTOR,
                )
            body["probe"] = probe
        return 200, body


@pytest.fixture
def door(monkeypatch: pytest.MonkeyPatch) -> Generator[_Door, None, None]:
    server = _Door(("127.0.0.1", 0), _DoorHandler)
    server.setup()
    # A short poll, so the shutdown at the end of each test returns at once.
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    monkeypatch.setenv("AGENT_TRANSPORT", "inject")
    monkeypatch.setenv("AGENT_INJECT_URL", f"http://127.0.0.1:{server.server_address[1]}")
    monkeypatch.setenv("AGENT_INJECT_TOKEN", TOKEN)
    monkeypatch.setenv("EVAL_CASE_ID", CASE_ID)
    monkeypatch.setenv("EVAL_REPETITION", REPETITION)
    # A far limit: a run that waits for a task with no end fails after this
    # time and not after the default budget of half an hour. No test needs it.
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "60")
    monkeypatch.setattr(harness, "_mint_run_id", lambda: RUN_ID)
    server.eval_runs = []
    monkeypatch.setattr(harness, "_write_eval_run", server.eval_runs.append)
    monkeypatch.setattr(inject, "POLL_PAUSE_SECONDS", 0.01)
    monkeypatch.setattr(inject, "GRACE_MARGIN_SECONDS", 0.5)
    monkeypatch.setattr(inject, "CANCEL_SETTLE_SECONDS", 5.0)
    monkeypatch.setattr(inject, "FINISHED_SETTLE_SECONDS", 0.5)
    # The session of the click's turn filed no card, and each read is recorded.
    server.session_reads = []

    def _read_session_cards(shell, session_id, timeout, **kwargs):
        server.session_reads.append(session_id)
        return board.SessionCards(session_found=True)

    monkeypatch.setattr(harness.board, "read_session_cards", _read_session_cards)
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def respawns(door: _Door, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, bool]]:
    """What the retry loop passed to each respawn of the tunnel before a
    retry. The wait that a standby names is not slept."""
    seen: list[dict[str, bool]] = []
    base_url, token, _ = harness._inject_door_access()

    def _respawn(**how: bool) -> None:
        # The plant opens the tunnel with no reset. That is no retry.
        if how["reset"]:
            seen.append(how)

    monkeypatch.setattr(harness, "_inject_door_access", lambda: (base_url, token, _respawn))
    monkeypatch.setattr(harness, "_wait_retry_after", lambda exc: None)
    return seen


def _run(prompt: str) -> AgentResult:
    return harness.KubeAgentsHarness()._execute(prompt)


def _infra(result: AgentResult) -> str:
    assert result.errors and result.errors[0].startswith(harness.INFRA_FAILURE_MARKER), result.errors
    return result.errors[0]


def _entry(result: AgentResult, name: str) -> dict[str, Any]:
    return next(e for e in result.trajectory if e.get("name") == name)


def _clicks(door: _Door) -> list[dict[str, Any]]:
    return [request for request in door.submissions if inject.CLICKED_FIELD in request]


def _cancelled(door: _Door) -> list[str]:
    return [str(request.get("taskId") or "") for request in door.cancels]


# --- a click with no task running ------------------------------------------


def test_the_click_names_the_planted_message_and_opens_the_turn(door):
    got = _run(CLICK)
    assert not got.errors, got.errors
    assert door.planted_text == REPORT
    assert door.refusals == []
    assert door.submissions == [
        {
            "conversation": inject.conversation_key(RUN_ID, CASE_ID, REPETITION),
            "author": inject.DEFAULT_AUTHOR,
            "text": REPLY,
            "messageId": MESSAGE_ID + "/click",
            "clicked": PLANT_ID,
        }
    ]
    assert got.output == OPTION_B_ANSWER
    assert got.metadata["task_id"] == CLICK_TASK
    assert got.trajectory[0] == {
        "name": planted_report.PLANTED_ENTRY,
        "args": {
            "transport": "inject",
            "conversation": inject.conversation_key(RUN_ID, CASE_ID, REPETITION),
            "root": ROOT,
            "source": "planted",
            "message_id": PLANT_ID,
        },
        "status": "completed",
    }


def test_the_click_with_no_task_running_waits_for_the_cards_of_its_session(door):
    got = _run(CLICK)
    assert not got.errors, got.errors
    assert door.session_reads == [board.api_session_id(CONTEXT_ID)]


def test_no_delegation_budget_means_no_wait_for_cards(door, monkeypatch):
    monkeypatch.setenv("AGENT_DELEGATION_TIMEOUT", "0")
    got = _run(CLICK)
    assert not got.errors, got.errors
    assert door.session_reads == []


def test_a_click_that_starts_no_task_with_no_task_running_is_infrastructure(door):
    door.idle_click_starts_task = False
    assert "without starting a task" in _infra(_run(CLICK))
    assert door.session_reads == []


def test_a_budget_below_the_floor_with_no_task_running_is_the_runs_own_error(door, monkeypatch):
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "0.5")
    got = _run(CLICK)
    assert got.errors and got.errors[0].startswith("AGENT_INJECT_TIMEOUT")
    assert got.trajectory == [] and door.submissions == []


def test_the_total_of_the_workers_is_folded_into_the_tokens_of_the_run(door, monkeypatch):
    def _cards_with_usage(self, result, session_id, **kwargs):
        result.tokens["workers"] = {"total": 7}
        return True

    monkeypatch.setattr(harness.KubeAgentsHarness, "_await_delegated_cards", _cards_with_usage)
    got = _run(CLICK)
    assert not got.errors, got.errors
    assert "front_door" in got.tokens


def test_a_budget_that_is_no_number_is_an_error_before_anything_is_sent(door, monkeypatch):
    monkeypatch.setenv("AGENT_DELEGATION_TIMEOUT", "soon")
    got = _run(CLICK)
    assert got.errors and "AGENT_DELEGATION_TIMEOUT must be numeric" in got.errors[0]
    assert door.requests == 0


def test_a_plant_with_no_incident_source_sends_the_text_alone(door):
    """A case with no ``incident_source:`` sends the plant body of before the
    mark: the text and no other key."""
    got = _run(CLICK)
    assert not got.errors, got.errors
    assert door.plant_requests == [{"text": REPORT}]
    assert "incident_source" not in got.trajectory[0]["args"]


def test_an_alert_runs_plant_sends_the_mark_and_the_entry_names_the_source(door):
    """With ``incident_source: a2a-alert`` the plant carries the mark of the
    door, the door answers with it, and the click goes out as for each plant.
    The entry of the plant names the source, so a check can read which report
    the click was on."""
    got = _run(f"{CLICK}incident_source: {option_click.ALERT_SOURCE}\n")
    assert not got.errors, got.errors
    assert door.plant_requests == [{"text": REPORT, inject.PLANT_ALERT_RUN_FIELD: True}]
    assert [request["clicked"] for request in _clicks(door)] == [PLANT_ID]
    assert got.output == OPTION_B_ANSWER
    assert got.trajectory[0] == {
        "name": planted_report.PLANTED_ENTRY,
        "args": {
            "transport": "inject",
            "conversation": inject.conversation_key(RUN_ID, CASE_ID, REPETITION),
            "root": ROOT,
            "source": "planted",
            "message_id": PLANT_ID,
            "incident_source": option_click.ALERT_SOURCE,
        },
        "status": "completed",
    }


def test_a_door_from_before_the_mark_is_infrastructure_and_gets_no_click(door):
    """A door that does not know the mark plants the report without it and
    answers without it. A click on that plant would grade a turn under a
    report with no mark, so the run ends as infrastructure, with no click."""
    door.plant_keeps_mark = False
    reason = _infra(_run(f"{CLICK}incident_source: {option_click.ALERT_SOURCE}\n"))
    assert DIRECTIVE in reason and "without the alert-run mark" in reason and ROOT in reason
    assert door.plant_requests == [{"text": REPORT, inject.PLANT_ALERT_RUN_FIELD: True}]
    assert door.submissions == []


def test_a_refused_plant_is_infrastructure_and_sends_no_click(door):
    door.plant_status = 404
    reason = _infra(_run(CLICK))
    assert DIRECTIVE in reason and "the plant, or the read of its entry, failed" in reason
    assert door.submissions == []


def test_a_transcript_that_cannot_be_read_after_the_plant_is_infrastructure(door):
    door.transcript_read_fails = True
    reason = _infra(_run(CLICK))
    assert DIRECTIVE in reason and "the plant, or the read of its entry, failed" in reason
    assert door.submissions == []


def test_a_transcript_with_no_entry_of_the_plant_is_infrastructure_and_sends_no_click(door):
    door.plant_shown = False
    reason = _infra(_run(CLICK))
    assert "has no entry of the report planted under " + ROOT in reason
    assert door.submissions == []


def test_a_click_on_a_plant_of_another_conversation_is_refused_by_the_door(door, monkeypatch):
    """The door keeps its plants for each conversation. The harness plants and
    clicks on one conversation; a plant on another one ends in the door's 400."""
    plant = harness._InjectPlantTransport.plant_report
    monkeypatch.setattr(
        harness._InjectPlantTransport,
        "plant_report",
        lambda self, conversation, text, alert_run=False: plant(self, conversation + "-other", text, alert_run),
    )
    reason = _infra(_run(CLICK))
    assert "HTTP 400" in reason and "clicked names no report that the plant route planted on this conversation" in reason
    assert door.refusals == ["clicked names no report that the plant route planted on this conversation"]


def test_another_transport_is_infrastructure_and_sends_nothing(door, monkeypatch):
    monkeypatch.setenv("AGENT_TRANSPORT", "api")
    reason = _infra(_run(CLICK))
    assert DIRECTIVE in reason and "'inject'" in reason
    assert door.requests == 0


def test_a_malformed_case_is_an_error_before_anything_is_sent(door):
    got = _run(f"{DIRECTIVE}\nreport: {REPORT_FIELD}\nclick: apply Option B please\n")
    assert got.errors and DIRECTIVE in got.errors[0] and "fixed option reply" in got.errors[0]
    assert not got.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert door.requests == 0


# --- a click while a task runs ---------------------------------------------


def test_a_click_while_a_task_runs_is_refused_and_both_entries_pass(door):
    got = _run(CLICK_WHILE_RUNNING)
    assert not got.errors, got.errors
    assert door.refusals == []
    running, click = door.submissions
    assert running == {
        "conversation": inject.conversation_key(RUN_ID, CASE_ID, REPETITION),
        "author": inject.DEFAULT_AUTHOR,
        "text": RUNNING_ASK,
        "messageId": MESSAGE_ID,
    }
    assert click == {
        "conversation": KEY,
        "author": inject.DEFAULT_AUTHOR,
        "text": REPLY,
        "messageId": MESSAGE_ID + "/click",
        "clicked": PLANT_ID,
    }
    assert [e["name"] for e in got.trajectory[:3]] == [
        planted_report.PLANTED_ENTRY, option_click.REFUSED_ENTRY, option_click.NO_TASK_ENTRY,
    ]
    refused = _entry(got, option_click.REFUSED_ENTRY)
    assert refused["status"] == "completed", refused
    assert refused["args"] == {"code": "no-task", "task_id": None, "refusal_notice": True, "steer_acknowledged": False}
    no_task = _entry(got, option_click.NO_TASK_ENTRY)
    assert no_task["status"] == "completed", no_task
    assert no_task["args"] == {"first_task": FIRST_TASK, "other_tasks": []}
    # The record is the first task's: its answer, and the end that the liveness check reads.
    assert FIRST_ANSWER in got.output
    assert got.metadata["task_id"] == FIRST_TASK
    assert (got.metadata["inject_only"], got.metadata["backend"]) == (True, "inject")
    assert any(e["name"] == inject.EVENT_ENTRY_STATUS and e["args"]["final"] for e in got.trajectory)
    assert door.cancels == []
    assert door.eval_runs == [harness._eval_run_record(RUN_ID, CASE_ID, REPETITION)]


@pytest.mark.parametrize("reads", [1, 2, 9])
def test_the_click_goes_at_the_first_read_that_shows_the_task_at_work(door, reads):
    door.working_after_reads = reads
    got = _run(CLICK_WHILE_RUNNING)
    assert not got.errors, got.errors
    assert (door.reads_at_click, door.state_at_click) == (reads, inject.STATE_WORKING)


def test_a_steer_in_place_of_the_refusal_fails_the_refused_entry(door):
    door.click_while_running = "steer"
    got = _run(CLICK_WHILE_RUNNING)
    assert not got.errors, got.errors
    refused = _entry(got, option_click.REFUSED_ENTRY)
    assert refused["status"] == "error", refused
    assert "does not hold the refusal notice" in refused["result"]
    assert "acknowledgement of a steer" in refused["result"]
    assert _entry(got, option_click.NO_TASK_ENTRY)["status"] == "completed"


def test_a_click_that_opens_a_task_while_the_first_runs_is_graded_and_its_task_stopped(door):
    door.click_while_running = "open"
    got = _run(CLICK_WHILE_RUNNING)
    assert not got.errors, got.errors
    refused = _entry(got, option_click.REFUSED_ENTRY)
    assert refused["status"] == "error" and f"the click started task {CLICK_TASK}" in refused["result"], refused
    no_task = _entry(got, option_click.NO_TASK_ENTRY)
    assert no_task["status"] == "error" and no_task["args"]["other_tasks"] == [CLICK_TASK], no_task
    assert _cancelled(door) == [CLICK_TASK]


def test_a_first_task_that_ended_before_the_click_arrived_is_infrastructure(door):
    """The other order: the click opens a turn, which is right, and the run
    is not evaluated. The harness stops the task that the click opened."""
    door.ends_before_click = True
    reason = _infra(_run(CLICK_WHILE_RUNNING))
    assert f"task {FIRST_TASK} of the running ask ended before the click arrived" in reason
    assert f"the click opened task {CLICK_TASK}; cancelled" in reason
    assert _cancelled(door)[0] == CLICK_TASK


def test_a_first_task_that_ended_before_it_was_seen_at_work_gets_no_click(door):
    door.working_after_reads, door.ends_at_read = 5, 1
    reason = _infra(_run(CLICK_WHILE_RUNNING))
    assert f"task {FIRST_TASK} of the running ask ended completed, so the click was not sent" in reason
    assert _clicks(door) == []


def test_a_first_task_never_at_work_gets_no_click_and_is_stopped(door, monkeypatch):
    def _only_submitted(self, task_id, deadline):
        fold = inject.Fold(task_id)
        fold.note_executor_state(inject.STATE_SUBMITTED)
        return fold

    monkeypatch.setattr(inject.InjectTask, "await_working", _only_submitted)
    reason = _infra(_run(CLICK_WHILE_RUNNING))
    assert "was not at work within" in reason and "so the click was not sent" in reason
    assert _clicks(door) == []
    assert _cancelled(door) == [FIRST_TASK]


@pytest.mark.parametrize("answer", ["publish-failed", "unverified-author"])
def test_a_click_that_the_door_did_not_hand_over_is_infrastructure_and_the_first_task_is_stopped(door, answer):
    door.click_while_running = answer
    reason = _infra(_run(CLICK_WHILE_RUNNING))
    assert DIRECTIVE in reason and "the click started no task" in reason
    assert _cancelled(door) == [FIRST_TASK]


@pytest.mark.parametrize(("answer", "cancelled"), [("no-answer", []), ("queued", [""])])
def test_a_click_that_gets_no_answer_or_a_place_in_the_line_is_graded(door, answer, cancelled):
    """Only ``no-task`` with the notice is green. The cancel that names no
    task takes a queued click out of the line."""
    door.click_while_running = answer
    got = _run(CLICK_WHILE_RUNNING)
    assert not got.errors, got.errors
    refused = _entry(got, option_click.REFUSED_ENTRY)
    assert refused["status"] == "error", refused
    assert refused["args"]["code"] == answer and refused["args"]["task_id"] is None
    assert f"the door answered with the code {answer!r}" in refused["result"]
    assert _entry(got, option_click.NO_TASK_ENTRY)["status"] == "completed"
    # The first task is followed to its end, and nothing stops it.
    assert FIRST_ANSWER in got.output
    assert _cancelled(door) == cancelled


@pytest.mark.parametrize("answer", ["no-answer", "queued"])
def test_such_an_answer_after_the_first_task_ended_is_infrastructure(door, answer):
    """The other order, for a click that opened no task."""
    door.ends_before_click, door.idle_click_starts_task, door.idle_click_answer = True, False, answer
    reason = _infra(_run(CLICK_WHILE_RUNNING))
    assert f"task {FIRST_TASK} of the running ask ended before the click arrived" in reason
    assert f"the door answered the click with the code {answer!r}" in reason


def test_a_task_that_starts_for_the_click_at_the_end_of_the_first_task_fails_the_no_task_entry(door):
    """The transcript is read after the first task has ended: a read that
    is made before the wait for that end does not show this task."""
    door.late_click_task = True
    got = _run(CLICK_WHILE_RUNNING)
    assert not got.errors, got.errors
    assert _entry(got, option_click.REFUSED_ENTRY)["status"] == "completed"
    no_task = _entry(got, option_click.NO_TASK_ENTRY)
    assert no_task["status"] == "error" and no_task["args"]["other_tasks"] == [CLICK_TASK], no_task


@pytest.mark.parametrize(
    ("refusal", "cancelled"),
    [(inject.REFUSAL_UNVERIFIED_AUTHOR, []), (inject.REFUSAL_QUEUED, [""])],
)
def test_a_running_ask_that_starts_no_task_is_infrastructure_and_sends_no_click(door, refusal, cancelled):
    """The cancel that names no task takes a queued ask out of the line."""
    door.first_refusal = refusal
    reason = _infra(_run(CLICK_WHILE_RUNNING))
    assert "the running ask started no task" in reason
    assert _clicks(door) == []
    assert _cancelled(door) == cancelled


def test_a_budget_below_the_floor_is_refused_before_the_running_ask(door, monkeypatch):
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "0.5")
    got = _run(CLICK_WHILE_RUNNING)
    assert got.errors and got.errors[0].startswith("AGENT_INJECT_TIMEOUT")
    assert door.submissions == []


def test_a_door_lost_before_the_running_ask_is_infrastructure(door):
    door.preflight_fails = True
    reason = _infra(_run(CLICK_WHILE_RUNNING))
    assert DIRECTIVE in reason and "the inject door could not be reached" in reason
    assert door.submissions == []


def test_a_first_task_that_its_executor_failed_around_is_infrastructure(door):
    door.first_end = (inject.STATE_FAILED, "reason: " + inject.REASON_BRIDGE_SHUTDOWN)
    reason = _infra(_run(CLICK_WHILE_RUNNING))
    assert f"task {FIRST_TASK} ended failed" in reason and inject.REASON_BRIDGE_SHUTDOWN in reason


def test_a_first_task_still_at_work_at_its_budget_is_stopped_and_graded(door, monkeypatch):
    """The budget is a floor for this test, not a limit: the first read shows
    the task at work, and a read after the budget shows it at work again. The
    budget is two times the smallest one that the harness takes (the stub's
    grace of 1 s and the margin of 0.5 s), so it is not near that limit."""
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "3")
    door.working_after_reads, door.ends_after_reads = 1, 10**9
    got = _run(CLICK_WHILE_RUNNING)
    assert _cancelled(door) == [FIRST_TASK]
    assert any(f"task {FIRST_TASK} did not reach a terminal state within 3s; cancelled" in e for e in got.errors), got.errors
    assert not got.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert _entry(got, option_click.REFUSED_ENTRY)["status"] == "completed"
    assert _entry(got, option_click.NO_TASK_ENTRY)["status"] == "completed"


def test_a_door_lost_after_the_click_is_infrastructure_and_the_first_task_is_stopped(door):
    door.reads_fail_after_click = True
    reason = _infra(_run(CLICK_WHILE_RUNNING))
    assert "the inject door could not be reached" in reason
    assert _cancelled(door) == [FIRST_TASK]


# --- a transport failure in a call before the wait for the end ---------------

#: Each call, and the tasks that the harness stops when the run ends at it.
CALLS = [(PREFLIGHT, []), (RUNNING_ASK_POST, []), (AWAIT_WORKING, [FIRST_TASK]), (CLICK_POST, [FIRST_TASK])]


@pytest.mark.parametrize(
    ("call", "fault"),
    [
        (PREFLIGHT, DROP), (PREFLIGHT, STANDBY),
        (RUNNING_ASK_POST, DROP), (RUNNING_ASK_POST, STANDBY),
        (AWAIT_WORKING, DROP), (AWAIT_WORKING, STANDBY),
        (CLICK_POST, STANDBY),
    ],
)
def test_a_failure_that_the_retry_set_covers_is_retried_through_a_new_tunnel_and_the_run_is_graded(
    door, respawns, call, fault
):
    door.working_after_reads = 1
    door.faults[call] = [fault]
    got = _run(CLICK_WHILE_RUNNING)
    assert not got.errors, got.errors
    assert respawns == [{"reset": True, "after_standby": fault == STANDBY}]
    assert door.calls[call] == 2
    assert _entry(got, option_click.REFUSED_ENTRY)["status"] == "completed"
    assert _entry(got, option_click.NO_TASK_ENTRY)["status"] == "completed"
    assert got.metadata["task_id"] == FIRST_TASK and door.cancels == []


@pytest.mark.parametrize(("call", "stopped"), CALLS)
def test_a_failure_that_the_retry_set_does_not_cover_is_infrastructure_with_no_retry(door, respawns, call, stopped):
    door.working_after_reads = 1
    door.faults[call] = [ERROR]
    reason = _infra(_run(CLICK_WHILE_RUNNING))
    assert DIRECTIVE in reason and "the inject door could not be reached" in reason and "HTTP 500" in reason
    assert respawns == [] and door.calls[call] == 1
    assert _cancelled(door) == stopped


@pytest.mark.parametrize(("call", "stopped"), CALLS)
def test_failures_up_to_the_ceiling_are_infrastructure(door, respawns, call, stopped):
    """A try after the ceiling would get a good answer, and the run would be graded."""
    door.working_after_reads = 1
    door.faults[call] = [STANDBY] * harness._MAX_TRANSPORT_FAILURES
    reason = _infra(_run(CLICK_WHILE_RUNNING))
    assert DIRECTIVE in reason and "the inject door could not be reached" in reason
    assert door.calls[call] == harness._MAX_TRANSPORT_FAILURES
    assert respawns == [{"reset": True, "after_standby": True}] * (harness._MAX_TRANSPORT_FAILURES - 1)
    assert _cancelled(door) == stopped


def test_a_running_ask_with_a_lost_reply_is_sent_again_and_gets_the_task_that_it_started(door, respawns):
    """The door did the first POST. It answers the second one with the same task."""
    door.faults[RUNNING_ASK_POST] = [LOST_REPLY]
    got = _run(CLICK_WHILE_RUNNING)
    assert not got.errors, got.errors
    first, again, click = door.submissions
    assert first == again and first["messageId"] == MESSAGE_ID and inject.CLICKED_FIELD in click
    assert respawns == [{"reset": True, "after_standby": False}]
    assert got.metadata["task_id"] == FIRST_TASK
    assert _entry(got, option_click.REFUSED_ENTRY)["status"] == "completed"
    assert _entry(got, option_click.NO_TASK_ENTRY)["args"] == {"first_task": FIRST_TASK, "other_tasks": []}


def test_a_running_ask_with_a_lost_reply_gets_its_cancel_when_the_run_ends_early(door, respawns):
    """The retry gives the id of the task, so the harness can stop it."""
    door.faults[RUNNING_ASK_POST] = [LOST_REPLY]
    door.faults[AWAIT_WORKING] = [ERROR]
    reason = _infra(_run(CLICK_WHILE_RUNNING))
    assert "the inject door could not be reached" in reason
    assert _clicks(door) == []
    assert _cancelled(door) == [FIRST_TASK]


@pytest.mark.parametrize(
    ("faults", "clicks_at_the_door", "retries"),
    [([LOST_REPLY], 1, 0), ([DROP], 0, 0), ([STANDBY, LOST_REPLY], 1, 1)],
    ids=["the-door-did-the-click", "the-door-did-not-get-the-click", "after-the-answer-of-a-standby"],
)
def test_a_click_with_no_reply_is_infrastructure_and_is_not_sent_again(door, respawns, faults, clicks_at_the_door, retries):
    """The harness cannot tell the two first cases apart. The answer to a
    second POST of the click is not the first answer of the door, so the run
    is not graded on it."""
    door.faults[CLICK_POST] = list(faults)
    reason = _infra(_run(CLICK_WHILE_RUNNING))
    assert DIRECTIVE in reason and "the reply to the click was lost" in reason
    assert "the click was not sent again" in reason
    assert door.calls[CLICK_POST] == len(faults) and len(_clicks(door)) == clicks_at_the_door
    assert len(respawns) == retries
    assert _cancelled(door) == [FIRST_TASK]


def test_a_running_ask_with_no_reply_to_each_try_gets_its_cancel_from_a_read_of_the_task(door, respawns):
    """The door did the first POST, and no try got a reply. The harness has
    no task id from an answer, so it reads the task that the conversation runs."""
    door.faults[RUNNING_ASK_POST] = [LOST_REPLY] * harness._MAX_TRANSPORT_FAILURES
    reason = _infra(_run(CLICK_WHILE_RUNNING))
    assert "the inject door could not be reached" in reason
    assert door.calls[RUNNING_ASK_POST] == harness._MAX_TRANSPORT_FAILURES and _clicks(door) == []
    assert _cancelled(door) == [FIRST_TASK]


@pytest.mark.parametrize(
    "faults",
    [[LOST_REPLY, ERROR], [LOST_REPLY, STANDBY, STANDBY], [LOST_REPLY, FIRST_NOT_ANSWERED]],
    ids=["then-an-error-answer", "then-a-standby-up-to-the-ceiling", "then-an-answer-with-no-task"],
)
def test_a_running_ask_with_a_lost_reply_and_then_an_answer_with_no_task_gets_its_cancel(door, respawns, faults):
    """The door did the first POST. The last try has an answer, and that
    answer has no task: the harness reads the task of the first try."""
    door.faults[RUNNING_ASK_POST] = list(faults)
    reason = _infra(_run(CLICK_WHILE_RUNNING))
    assert DIRECTIVE in reason
    assert door.calls[RUNNING_ASK_POST] == len(faults) and _clicks(door) == []
    assert _cancelled(door) == [FIRST_TASK]


def test_a_running_ask_with_answers_only_and_no_task_gets_no_read_for_a_task(door, respawns):
    """Each try has an answer, so the door started no task. A read for a
    task is a second probed read ahead of the running ask."""
    door.faults[RUNNING_ASK_POST] = [STANDBY, ERROR]
    reason = _infra(_run(CLICK_WHILE_RUNNING))
    assert "the inject door could not be reached" in reason
    assert door.calls[PREFLIGHT] == 1 and door.cancels == []


def test_a_click_with_no_reply_that_opened_a_task_gets_that_task_stopped(door, respawns):
    """The other order: the first task ended before the click arrived, the
    click opened a task that runs on, and the reply to the click was lost."""
    door.ends_before_click, door.idle_click_task_ends = True, False
    door.faults[CLICK_POST] = [LOST_REPLY]
    reason = _infra(_run(CLICK_WHILE_RUNNING))
    assert "the reply to the click was lost" in reason
    assert len(_clicks(door)) == 1
    assert _cancelled(door) == [CLICK_TASK, FIRST_TASK]


@pytest.mark.parametrize("answer", ["refuse", "steer"])
def test_a_deduplicated_click_answer_is_unknown_so_infrastructure_never_graded(door, answer):
    """A click the door answers as a repeat of its message id (its first answer was
    lost) carries the whole transcript: what the click got is unknown, so the run is
    infrastructure, and no refused entry is graded on old text."""
    door.click_while_running = answer
    submit = door.submit

    def deduplicated(request):
        status, body = submit(request)
        if inject.CLICKED_FIELD in request:
            body = {**body, "deduplicated": True}
        return status, body

    door.submit = deduplicated
    got = _run(CLICK_WHILE_RUNNING)
    reason = _infra(got)
    assert DIRECTIVE in reason and "answered the click as a repeat of its message id" in reason
    assert not any(e.get("name") == option_click.REFUSED_ENTRY for e in got.trajectory if isinstance(e, dict))
    assert len(_clicks(door)) == 1
    assert _cancelled(door) == [FIRST_TASK]


@pytest.mark.parametrize("fault", [PROXY_502, PROXY_504])
def test_a_click_after_an_error_answer_that_is_not_of_a_standby_is_not_sent_again(door, respawns, fault):
    """The retry set covers the status, but only a standby says that the door
    has no click."""
    door.working_after_reads = 1
    door.faults[CLICK_POST] = [fault]
    reason = _infra(_run(CLICK_WHILE_RUNNING))
    assert DIRECTIVE in reason and "the inject door could not be reached" in reason
    assert "the reply to the click was lost" not in reason
    assert door.calls[CLICK_POST] == 1 and respawns == []
    assert _cancelled(door) == [FIRST_TASK]


# --- the optional confirm field ---------------------------------------------

CONFIRM = "yes"
CLICK_WITH_CONFIRM = f"{CLICK}confirm: {CONFIRM}\n"
CONFIRM_TASK = "task-confirm"
CONFIRM_ANSWER = "Opened the pull request."


def test_the_confirm_field_parses_and_is_empty_by_default():
    assert option_click.parse(CLICK).confirm == ""
    assert option_click.parse(CLICK_WITH_CONFIRM) == option_click.Click(report=REPORT, click=REPLY, confirm=CONFIRM)


@pytest.mark.parametrize(
    ("prompt", "why"),
    [
        (f"{CLICK}confirm:\n", "confirm is empty"),
        (f"{CLICK}confirm: yes\nconfirm: yes\n", "confirm is given twice"),
        (f"{CLICK_WHILE_RUNNING}confirm: yes\n", "confirm and running are both given"),
    ],
    ids=["empty-confirm", "confirm-given-twice", "confirm-beside-running"],
)
def test_a_confirm_that_says_nothing_or_has_no_answer_to_confirm_is_refused(prompt, why):
    """A click while a task runs is refused and opens no turn, so a confirm
    beside ``running:`` has no answer to follow. An empty line is no confirm."""
    with pytest.raises(ValueError, match=why):
        option_click.parse(prompt)


def _confirm_turn(**metadata: Any) -> AgentResult:
    return AgentResult(
        output=CONFIRM_ANSWER,
        trajectory=[{"name": "a2a.status-update", "args": {"state": "completed", "task": CONFIRM_TASK}}],
        tokens={},
        errors=[],
        metadata={
            "final_message": CONFIRM_ANSWER,
            "task_id": CONFIRM_TASK,
            "terminal_state": inject.STATE_COMPLETED,
            "outcome": inject.OUTCOME_TERMINAL,
            **metadata,
        },
    )


def _answer_the_confirm(monkeypatch: pytest.MonkeyPatch, door: _Door, answer: AgentResult) -> list[tuple[str, Any, int]]:
    """Let the stub door run the click, and answer each later message with
    ``answer``. Returns what was sent after the click: the text, its follow-up
    and the count of submissions that the door had at that time."""
    sent: list[tuple[str, Any, int]] = []
    real = harness.KubeAgentsHarness._execute_inject

    def execute(self, prompt, *, follow_up=None):
        if follow_up is not None and follow_up.clicked:
            return real(self, prompt, follow_up=follow_up)
        sent.append((prompt, follow_up, len(door.submissions)))
        return answer

    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", execute)
    return sent


def test_the_confirm_is_one_more_message_after_the_answer_to_the_click(door, monkeypatch):
    """Exactly one more message, on the click's conversation, with the run's
    identity, sent after the click turn ended. The answer of that last turn is
    the deliverable, and the plant's entry stays first."""
    sent = _answer_the_confirm(monkeypatch, door, _confirm_turn())
    got = _run(CLICK_WITH_CONFIRM)
    assert not got.errors, got.errors
    conversation = inject.conversation_key(RUN_ID, CASE_ID, REPETITION)
    assert sent == [
        (
            CONFIRM,
            harness._InjectFollowUp(
                conversation=conversation,
                run_id=RUN_ID,
                case_id=CASE_ID,
                repetition=REPETITION,
                suffix=harness.pushed_report.CONFIRM_SUFFIX,
            ),
            # The door had the click, and only the click, before the confirm went.
            1,
        )
    ]
    assert [request["text"] for request in door.submissions] == [REPLY]
    assert got.output == CONFIRM_ANSWER
    assert got.metadata["task_id"] == CONFIRM_TASK
    assert got.metadata[option_click.METADATA_KEY] == {
        "click_final_message": OPTION_B_ANSWER,
        "click_task_id": CLICK_TASK,
    }
    assert got.trajectory[0]["name"] == planted_report.PLANTED_ENTRY
    assert got.trajectory[-1]["args"]["task"] == CONFIRM_TASK
    # The record says that the confirm went: one entry, behind the click turn and in front of its own turn.
    names = [e["name"] for e in got.trajectory]
    assert names.count(harness.pushed_report.CONFIRM_ENTRY) == 1
    step = got.trajectory[names.index(harness.pushed_report.CONFIRM_ENTRY)]
    assert (step["status"], step["args"]) == ("completed", {"conversation": conversation, "after_task": CLICK_TASK})
    assert names.index(harness.pushed_report.CONFIRM_ENTRY) == len(names) - 2
    # The cards of the session are read one time, after the last turn.
    assert door.session_reads == [board.api_session_id(CONTEXT_ID)]


def test_with_a_confirm_the_cards_are_waited_on_after_the_last_turn(door, monkeypatch):
    """The yes is what starts the work: the wait reads the cards after the
    confirm turn and adds what they did to that turn's result. The merge
    learns that this wait read the cards of the session."""
    confirm = _confirm_turn()
    _answer_the_confirm(monkeypatch, door, confirm)
    waits: list[tuple[AgentResult, str]] = []
    covered: list[bool] = []
    real_merge = option_click.merge

    def wait(self, result, session_id, *, delegation_timeout, poll_interval):
        waits.append((result, session_id))
        return True

    def merge(click, confirm, planted, confirm_step, *, confirm_wait_covered_session=False):
        covered.append(confirm_wait_covered_session)
        return real_merge(click, confirm, planted, confirm_step, confirm_wait_covered_session=confirm_wait_covered_session)

    monkeypatch.setattr(harness.KubeAgentsHarness, "_await_delegated_cards", wait)
    monkeypatch.setattr(harness.option_click, "merge", merge)
    got = _run(CLICK_WITH_CONFIRM)
    assert not got.errors, got.errors
    assert waits == [(confirm, board.api_session_id(CONTEXT_ID))]
    assert covered == [True]


def test_a_completed_click_turn_read_off_the_stream_is_infrastructure_and_gets_no_confirm(door, monkeypatch):
    """The relay can still hold the record of the click turn, so no message
    goes. The click turn got no card wait: the cards of its session are
    cleaned before the run ends as infrastructure."""
    sent = _answer_the_confirm(monkeypatch, door, _confirm_turn())
    cleaned: list[str] = []
    real = harness.KubeAgentsHarness._execute_inject

    def off_the_stream(self, prompt, *, follow_up=None):
        result = real(self, prompt, follow_up=follow_up)
        if follow_up is not None and follow_up.clicked:
            result.metadata["outcome"] = inject.OUTCOME_STREAM_TERMINAL
        return result

    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", off_the_stream)
    monkeypatch.setattr(harness.KubeAgentsHarness, "_clean_session_cards", lambda self, context_id: cleaned.append(context_id))
    reason = _infra(_run(CLICK_WITH_CONFIRM))
    assert sent == []
    assert DIRECTIVE in reason and "the confirm could not be sent on its record" in reason
    assert cleaned == [CONTEXT_ID]
    assert door.session_reads == []


def test_a_click_turn_that_did_not_complete_gets_no_confirm(door, monkeypatch):
    """With no answer of the click turn there is nothing to confirm: the run
    is the click turn, and an error says that no confirm went."""
    sent = _answer_the_confirm(monkeypatch, door, _confirm_turn())
    real = harness.KubeAgentsHarness._execute_inject

    def failed_click(self, prompt, *, follow_up=None):
        result = real(self, prompt, follow_up=follow_up)
        if follow_up is not None and follow_up.clicked:
            result.metadata["terminal_state"] = inject.STATE_FAILED
        return result

    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", failed_click)
    got = _run(CLICK_WITH_CONFIRM)
    assert sent == []
    assert any(DIRECTIVE in e and "the click turn ended failed, so no confirm was sent" in e for e in got.errors)
    assert got.metadata["task_id"] == CLICK_TASK
    assert got.trajectory[0]["name"] == planted_report.PLANTED_ENTRY
    # The entry is the last one and in error, so a case that requires the confirm fails.
    assert (got.trajectory[-1]["name"], got.trajectory[-1]["status"]) == (harness.pushed_report.CONFIRM_ENTRY, "error")
    # The run is the click turn of today: its session's cards still get the wait.
    assert door.session_reads == [board.api_session_id(CONTEXT_ID)]


def test_a_click_with_no_confirm_sends_the_click_alone(door, monkeypatch):
    """The control of the test above: with no ``confirm:`` line no later
    message goes, and the result has no key of the confirm."""
    sent = _answer_the_confirm(monkeypatch, door, _confirm_turn())
    got = _run(CLICK)
    assert not got.errors, got.errors
    assert sent == []
    assert got.output == OPTION_B_ANSWER
    assert option_click.METADATA_KEY not in got.metadata


def test_an_infra_failed_confirm_after_a_click_is_the_runs_infra_failure(door, monkeypatch):
    infra = harness._infra_failure("the inject exchange failed: tunnel died")
    sent = _answer_the_confirm(monkeypatch, door, infra)
    cleaned: list[str] = []
    monkeypatch.setattr(harness.KubeAgentsHarness, "_clean_session_cards", lambda self, context_id: cleaned.append(context_id))
    got = _run(CLICK_WITH_CONFIRM)
    assert len(sent) == 1
    assert got is infra
    # No wait for cards follows a run that is infrastructure. The click turn
    # got none either, so the cards of its session are cleaned.
    assert door.session_reads == []
    assert cleaned == [CONTEXT_ID]


def test_a_confirm_after_a_click_absorbed_as_a_steer_goes_again_after_the_retry_pause(door, monkeypatch):
    """The relay can still hold the record of the click turn when the confirm
    arrives, and the door then absorbs the confirm as a steer. The harness
    waits the pause of a reply's retry, one time, and sends the confirm again
    under a fresh id. A click path with another pause fails here."""
    absorbed = AgentResult(
        output="", trajectory=[], tokens={}, errors=["no-task"],
        metadata={"outcome": inject.OUTCOME_NOT_ACCEPTED, "refusal": inject.REFUSAL_NO_TASK},
    )
    answers = iter([absorbed, _confirm_turn()])
    sent: list[str] = []
    pauses: list[float] = []
    absorbed_last = [False]
    runner = threading.current_thread()
    real_execute = harness.KubeAgentsHarness._execute_inject
    real_sleep = harness.time.sleep

    def execute(self, prompt, *, follow_up=None):
        if follow_up is not None and follow_up.clicked:
            return real_execute(self, prompt, follow_up=follow_up)
        sent.append(follow_up.suffix)
        answer = next(answers)
        absorbed_last[0] = answer is absorbed
        return answer

    def sleep(seconds):
        # Only the pause of the test's thread between the absorbed confirm and the next one is the retry's.
        if absorbed_last[0] and threading.current_thread() is runner:
            pauses.append(seconds)
            return
        real_sleep(seconds)

    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", execute)
    monkeypatch.setattr(harness.time, "sleep", sleep)
    got = _run(CLICK_WITH_CONFIRM)
    assert not got.errors, got.errors
    assert sent == [harness.pushed_report.CONFIRM_SUFFIX, harness.pushed_report.CONFIRM_SUFFIX + "-2"]
    assert pauses == [harness._PUSHED_REPLY_RETRY_SECONDS]
    assert got.output == CONFIRM_ANSWER
    assert got.metadata["task_id"] == CONFIRM_TASK


def test_merge_puts_the_plant_first_and_grades_the_confirm_turn():
    click = AgentResult(
        output=OPTION_B_ANSWER,
        trajectory=[{"name": "a2a.status-update", "args": {"task": CLICK_TASK}}],
        tokens={"total": 2},
        errors=["of the click"],
        metadata={"final_message": OPTION_B_ANSWER, "task_id": CLICK_TASK},
    )
    confirm = _confirm_turn()
    confirm.tokens = {"total": 3}
    confirm.errors.append("of the confirm")
    planted = option_click.planted_entry("inject", "c", ROOT, PLANT_ID)
    step = harness.pushed_report.confirm_entry("c", CLICK_TASK)
    merged = option_click.merge(click, confirm, planted, step)
    assert [e["name"] for e in merged.trajectory] == [
        planted_report.PLANTED_ENTRY, "a2a.status-update", harness.pushed_report.CONFIRM_ENTRY, "a2a.status-update",
    ]
    assert [e["args"].get("task") for e in merged.trajectory if e["name"] == "a2a.status-update"] == [
        CLICK_TASK, CONFIRM_TASK,
    ]
    assert merged.output == CONFIRM_ANSWER
    assert merged.errors == ["of the click", "of the confirm"]
    assert merged.tokens == {"total": 5}
    assert "pushed_report" not in merged.metadata


# --- a click that the stored row answers (the opening field) ----------------

OPENING = "Say OK and nothing else."
CLICK_AFTER_OPENING = f"{CLICK}opening: {OPENING}\n"
CONVERSATION = inject.conversation_key(RUN_ID, CASE_ID, REPETITION)
SESSION = board.api_session_id(CONTEXT_ID)
ROW_STORED = f"{harness.pushed_report.SENTINEL}\n" + json.dumps({"stored": True, "status": 200})
ROW_REFUSED = f"{harness.pushed_report.SENTINEL}\n" + json.dumps({"stored": False, "error": "HTTPError: 401"})


def test_the_opening_field_parses_and_is_empty_by_default():
    assert option_click.parse(CLICK).opening == ""
    assert option_click.parse(CLICK_AFTER_OPENING) == option_click.Click(report=REPORT, click=REPLY, opening=OPENING)


@pytest.mark.parametrize(
    ("prompt", "why"),
    [
        (f"{CLICK}opening:\n", "opening is empty"),
        (f"{CLICK_AFTER_OPENING}opening: again\n", "opening is given twice"),
        (f"{CLICK_WHILE_RUNNING}opening: {OPENING}\n", "opening and running are both given"),
        (f"{CLICK_AFTER_OPENING}confirm: yes\n", "opening and confirm are both given"),
        (
            f"{CLICK_AFTER_OPENING}incident_source: {option_click.ALERT_SOURCE}\n",
            "opening and incident_source are both given",
        ),
    ],
    ids=["empty-opening", "opening-given-twice", "beside-running", "beside-confirm", "beside-incident-source"],
)
def test_an_opening_that_says_nothing_or_stands_beside_another_use_is_refused(prompt, why):
    """A click with ``opening:`` is one click turn that the stored row
    answers. It has no running ask and no confirm, and the gateway forgets the
    kept copy that a mark of the plant would be on."""
    with pytest.raises(ValueError, match=why):
        option_click.parse(prompt)


def test_the_row_source_is_the_kanban_notifiers_and_an_apply_acts_on_it():
    """The bench cannot import the bus library, so the Go source is read: the
    source of the stored row is the kanban notifier's, and it is on the list
    of the sources whose report an ``apply`` acts on."""
    lib = GATEWAY.parent / "lib"
    assert f'const IncidentSourceKanbanTriage = "{option_click.ROW_SOURCE}"' in (lib / "cardsource.go").read_text(
        encoding="utf-8"
    )
    offers = (lib / "incidentoffers.go").read_text(encoding="utf-8")
    assert re.search(r"^var incidentApplySources = \[\]string\{[^}]*\bIncidentSourceKanbanTriage\b", offers, re.MULTILINE)


def test_the_filler_plants_are_as_many_as_the_gateway_keeps_for_a_conversation():
    """The gateway forgets the oldest planted report when it keeps more than
    its bound for a conversation. So that many plants behind the first one
    make it forget the first one. A bound that grows fails here."""
    reports = (GATEWAY / "reports.go").read_text(encoding="utf-8")
    bounds = re.findall(r"^\s*pushedReportsPerConversation\s*=\s*(\d+)\s*$", reports, re.MULTILINE)
    assert bounds == [str(option_click.FILLER_PLANTS)]
    fillers = option_click.filler_reports()
    assert len(fillers) == len(set(fillers)) == option_click.FILLER_PLANTS
    assert all(filler.strip() and filler != REPORT for filler in fillers)


@pytest.fixture
def rows(door: _Door, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The agent pod stores each row, and the task of the opening turn ends at
    a read of the door. Returns the commands of the row store; each one is
    also a ``row`` step in ``door.order``."""
    commands: list[str] = []

    def shell(cmd: str, timeout: float) -> str:
        if harness.pushed_report.SENTINEL not in cmd:
            return ""
        commands.append(cmd)
        door.order.append("row")
        return door.row_answer

    door.row_answer = ROW_STORED
    door.working_after_reads, door.ends_at_read = 1, 2
    monkeypatch.setattr(harness, "_agent_shell", shell)
    return commands


def _retry_pauses(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Do not sleep the pause before a message is sent again. Returns each such pause."""
    pauses: list[float] = []
    runner = threading.current_thread()
    real_sleep = harness.time.sleep

    def sleep(seconds: float) -> None:
        if seconds == harness._PUSHED_REPLY_RETRY_SECONDS and threading.current_thread() is runner:
            pauses.append(seconds)
            return
        real_sleep(seconds)

    monkeypatch.setattr(harness.time, "sleep", sleep)
    return pauses


def _change_the_opening(monkeypatch: pytest.MonkeyPatch, **metadata: Any) -> None:
    """Let the stub door run each turn, and set ``metadata`` on the result of the opening turn."""
    real = harness.KubeAgentsHarness._execute_inject

    def execute(self, prompt, *, follow_up=None):
        result = real(self, prompt, follow_up=follow_up)
        if follow_up is not None and follow_up.opening:
            result.metadata.update(metadata)
        return result

    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute_inject", execute)


def test_the_opening_the_row_and_nine_plants_come_before_the_click_on_the_first_plant(door, rows):
    """The four steps in their order. The row has the address that the bridge
    reads for a door conversation (the session, and the key as the door spells
    it) and the kanban notifier's source. The click names the first plant."""
    got = _run(CLICK_AFTER_OPENING)
    assert not got.errors, got.errors
    assert door.order == ["ask", "row"] + ["plant"] * (1 + option_click.FILLER_PLANTS) + ["click"]
    assert door.refusals == []
    assert door.submissions == [
        {"conversation": CONVERSATION, "author": inject.DEFAULT_AUTHOR, "text": OPENING, "messageId": MESSAGE_ID + "-opening"},
        {
            "conversation": CONVERSATION,
            "author": inject.DEFAULT_AUTHOR,
            "text": REPLY,
            "messageId": MESSAGE_ID + "/click",
            "clicked": PLANT_ID,
        },
    ]
    assert rows == [harness.pushed_report.plant_command(SESSION, KEY, REPORT, option_click.ROW_SOURCE)]
    assert door.plant_requests == [{"text": REPORT}] + [{"text": filler} for filler in option_click.filler_reports()]
    # The run is graded on the click turn.
    assert got.output == OPTION_B_ANSWER
    assert got.metadata["task_id"] == CLICK_TASK
    stored, planted = _entry(got, harness.pushed_report.PLANT_ENTRY), _entry(got, planted_report.PLANTED_ENTRY)
    assert (stored["status"], stored["args"]) == (
        "completed",
        {"session": SESSION, "conversation": KEY, "source": option_click.ROW_SOURCE},
    )
    assert planted == {
        "name": planted_report.PLANTED_ENTRY,
        "args": {"transport": "inject", "conversation": CONVERSATION, "root": ROOT, "source": "planted", "message_id": PLANT_ID},
        "status": "completed",
    }
    # The opening turn's entries, the two entries of the harness, then the click turn's.
    at = got.trajectory.index(stored)
    assert got.trajectory[at + 1] == planted
    ends = [i for i, e in enumerate(got.trajectory) if e["name"] == inject.EVENT_ENTRY_STATUS and e["args"]["final"]]
    assert len(ends) == 2 and ends[0] < at and at + 1 < ends[1]
    # The cards of the session are read one time, after the click turn.
    assert door.session_reads == [SESSION]
    assert door.cancels == []
    # Each turn writes the record of the run again: one run, one identity.
    assert door.eval_runs and all(run == harness._eval_run_record(RUN_ID, CASE_ID, REPETITION) for run in door.eval_runs)


def test_with_an_opening_no_delegation_budget_means_no_wait_for_cards(door, rows, monkeypatch):
    monkeypatch.setenv("AGENT_DELEGATION_TIMEOUT", "0")
    got = _run(CLICK_AFTER_OPENING)
    assert not got.errors, got.errors
    assert got.output == OPTION_B_ANSWER
    assert door.session_reads == []


def test_with_an_opening_a_card_wait_that_the_transport_ends_is_infrastructure(door, rows, monkeypatch):
    def wait(self, result, session_id, *, delegation_timeout, poll_interval):
        raise harness._DelegationTransportExhausted("the status turns were lost")

    monkeypatch.setattr(harness.KubeAgentsHarness, "_await_delegated_cards", wait)
    assert "the status turns were lost" in _infra(_run(CLICK_AFTER_OPENING))


def test_a_click_that_gets_no_task_after_the_opening_is_sent_again_under_a_new_id(door, rows, monkeypatch, caplog):
    """The gateway refuses an option click while its record still holds the
    task of the opening turn, and the door answers ``no-task`` with the notice
    of a running task. The harness sends the click again, as a click on the
    same plant, after one pause. Its log line says that the click was refused,
    with the notice: an option click is never a steer."""
    pauses = _retry_pauses(monkeypatch)
    door.idle_clicks_refused_first = 1
    with caplog.at_level("WARNING", logger=harness._log.name):
        got = _run(CLICK_AFTER_OPENING)
    assert not got.errors, got.errors
    assert [(request["messageId"], request["clicked"]) for request in _clicks(door)] == [
        (MESSAGE_ID + "/click", PLANT_ID),
        (MESSAGE_ID + "/click-2", PLANT_ID),
    ]
    assert pauses == [harness._PUSHED_REPLY_RETRY_SECONDS]
    assert got.output == OPTION_B_ANSWER
    assert got.metadata["task_id"] == CLICK_TASK
    assert len(door.plant_requests) == 1 + option_click.FILLER_PLANTS
    logged = [record.getMessage() for record in caplog.records if "the click on" in record.getMessage()]
    assert len(logged) == 1, logged
    assert f"the click on {CONVERSATION} was refused with no task (attempt 1/3)" in logged[0]
    assert option_click.REFUSED_NOTICE in logged[0]
    assert "steer" not in logged[0]


def test_a_click_that_gets_no_task_each_time_after_the_opening_is_infrastructure(door, rows, monkeypatch):
    """Each answer holds the notice of a running task, so each click but the
    last one is sent again. The text names the refusal and the notice, and no
    steer."""
    pauses = _retry_pauses(monkeypatch)
    door.idle_clicks_refused_first = harness._PUSHED_REPLY_ATTEMPTS
    reason = _infra(_run(CLICK_AFTER_OPENING))
    assert DIRECTIVE in reason
    assert f"the click on {CONVERSATION} was refused with no task 3 times, each time with the notice of a running task" in reason
    assert option_click.REFUSED_NOTICE in reason and "the gateway never released the opening task's record" in reason
    assert "steer" not in reason
    assert [request["messageId"] for request in _clicks(door)] == [
        MESSAGE_ID + "/click", MESSAGE_ID + "/click-2", MESSAGE_ID + "/click-3",
    ]
    assert pauses == [harness._PUSHED_REPLY_RETRY_SECONDS] * (harness._PUSHED_REPLY_ATTEMPTS - 1)
    assert door.session_reads == []


def test_the_no_report_notice_is_the_gateways():
    """The notice that the test below gives the stub door is a text of the gateway."""
    assert _go_string("profiles.go", "noticeOptionClickNoReport") == NO_REPORT_NOTICE


@pytest.mark.parametrize(
    ("answer", "quoted"),
    [
        ("no-report", repr(NOT_STARTED + NO_REPORT_NOTICE)),
        ("nothing-to-apply", repr("nothing to apply")),
        ("steer", repr(option_click.STEER_ACKS[0])),
        ("no-text", "no text"),
    ],
)
def test_a_click_refused_with_another_answer_after_the_opening_is_the_runs_own_error_and_is_not_sent_again(
    door, rows, monkeypatch, answer, quoted
):
    """Only the notice of a running task says that a later click can open a
    turn. Each other ``no-task`` answer is a cause that a second click does
    not change: one click, no pause, and a run that is an error and not
    infrastructure, with the texts of the answer."""
    pauses = _retry_pauses(monkeypatch)
    door.idle_click_starts_task, door.idle_click_answer = False, answer
    got = _run(CLICK_AFTER_OPENING)
    assert got.errors and not got.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert "infra_failure" not in got.metadata
    assert got.errors[0] == (
        f"{DIRECTIVE}: the click on {CONVERSATION} was refused with no task, and not with the notice of a "
        f"running task, so it was not sent again; the door answered: {quoted}"
    )
    assert [request["messageId"] for request in _clicks(door)] == [MESSAGE_ID + "/click"]
    assert pauses == []
    assert door.order == ["ask", "row"] + ["plant"] * (1 + option_click.FILLER_PLANTS) + ["click"]
    assert door.session_reads == []


def test_a_click_that_the_door_refuses_after_the_opening_is_infrastructure(door, rows, monkeypatch):
    """The door answers a click on a plant that its record does not hold with
    a 400. That answer is not sent again."""
    plant = harness._InjectPlantTransport.plant_report
    monkeypatch.setattr(
        harness._InjectPlantTransport,
        "plant_report",
        lambda self, conversation, text, alert_run=False: plant(self, conversation + "-other", text, alert_run),
    )
    reason = _infra(_run(CLICK_AFTER_OPENING))
    assert "HTTP 400" in reason and "clicked names no report that the plant route planted on this conversation" in reason
    assert door.order.count("click") == 0 and len(door.refusals) == 1


@pytest.mark.parametrize("refusal", [inject.REFUSAL_PUBLISH_FAILED, inject.REFUSAL_UNVERIFIED_AUTHOR])
def test_an_opening_turn_that_the_door_did_not_start_is_infrastructure_with_no_row_no_plant_and_no_click(
    door, rows, refusal
):
    door.first_refusal = refusal
    reason = _infra(_run(CLICK_AFTER_OPENING))
    assert DIRECTIVE in reason and "the opening turn failed, so no report was stored and no click sent" in reason
    assert door.order == [] and rows == []


def test_a_door_lost_before_the_opening_turn_is_infrastructure(door, rows):
    door.preflight_fails = True
    reason = _infra(_run(CLICK_AFTER_OPENING))
    assert DIRECTIVE in reason and "the opening turn failed, so no report was stored and no click sent" in reason
    assert door.order == [] and rows == []


def test_an_opening_turn_that_its_executor_failed_around_is_infrastructure(door, rows):
    door.first_end = (inject.STATE_FAILED, "reason: " + inject.REASON_BRIDGE_SHUTDOWN)
    reason = _infra(_run(CLICK_AFTER_OPENING))
    assert DIRECTIVE in reason and "the opening turn failed" in reason and inject.REASON_BRIDGE_SHUTDOWN in reason
    assert door.order == ["ask"] and rows == []


def test_an_opening_turn_that_did_not_complete_is_the_run_and_gets_no_click(door, rows):
    """An executor ended the opening turn as failed, for a reason that is not
    infrastructure. The run is that turn, graded, with an error that says
    that nothing followed it."""
    door.first_end = (inject.STATE_FAILED, "reason: the-model-gave-up")
    got = _run(CLICK_AFTER_OPENING)
    assert not got.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert any(
        DIRECTIVE in e and "the opening turn ended failed, so no report was stored and no click sent" in e
        for e in got.errors
    )
    assert got.metadata["task_id"] == FIRST_TASK
    assert door.order == ["ask"] and rows == []
    assert door.session_reads == []


def test_a_completed_opening_turn_read_off_the_stream_is_infrastructure(door, rows, monkeypatch):
    """The relay can still hold the record of the opening turn, so the click
    cannot be sent on it."""
    _change_the_opening(monkeypatch, outcome=inject.OUTCOME_STREAM_TERMINAL)
    reason = _infra(_run(CLICK_AFTER_OPENING))
    assert DIRECTIVE in reason and "so the click could not be sent on its record" in reason
    assert inject.OUTCOME_STREAM_TERMINAL in reason
    assert door.order == ["ask"] and rows == []


def test_an_opening_turn_with_no_context_id_is_infrastructure(door, rows, monkeypatch):
    """The row is keyed to the session of the conversation's contextId. With
    none, the bridge could not find the row, so nothing is stored or sent."""
    _change_the_opening(monkeypatch, context_id=None)
    reason = _infra(_run(CLICK_AFTER_OPENING))
    assert DIRECTIVE in reason and "no usable contextId" in reason
    assert door.order == ["ask"] and rows == []


def test_a_budget_below_the_floor_is_the_runs_own_error_before_the_opening_turn(door, rows, monkeypatch):
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "0.5")
    got = _run(CLICK_AFTER_OPENING)
    assert got.errors and got.errors[0].startswith("AGENT_INJECT_TIMEOUT")
    assert door.order == [] and rows == []


def test_a_row_script_that_never_ran_is_infrastructure_with_no_plant_and_no_click(door, rows):
    door.row_answer = ""
    reason = _infra(_run(CLICK_AFTER_OPENING))
    assert "the plant script never ran in the agent pod" in reason
    assert door.order == ["ask", "row"]


def test_a_row_that_the_pod_did_not_store_is_an_errored_run_with_no_plant_and_no_click(door, rows):
    door.row_answer = ROW_REFUSED
    got = _run(CLICK_AFTER_OPENING)
    assert got.errors and "the row was not stored" in got.errors[0] and "401" in got.errors[0]
    assert not got.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert door.order == ["ask", "row"]


@pytest.mark.parametrize("refused", [1, 2, 1 + option_click.FILLER_PLANTS])
def test_a_plant_that_fails_after_the_opening_is_infrastructure_and_sends_no_click(door, rows, refused):
    """The report's own plant, the first filler plant and the last one. With
    one plant short, the gateway can still keep the first report."""
    door.refused_plant = refused
    reason = _infra(_run(CLICK_AFTER_OPENING))
    assert DIRECTIVE in reason and "the plant, or the read of its entry, failed" in reason
    assert door.order == ["ask", "row"] + ["plant"] * (refused - 1)
    assert door.session_reads == []


# --- the front door of a click that the stored row answers ------------------

CLICK_CASE = Path(__file__).resolve().parents[1] / "tasks" / "remediation-triage-option-click-opens-that-option" / "task.yaml"


def _door_routes(result: AgentResult) -> list[str]:
    return [e["args"]["route"] for e in result.trajectory if e.get("name") == inject.ROUTE_ENTRY]


@pytest.fixture
def session_route(door: _Door, monkeypatch: pytest.MonkeyPatch) -> None:
    """The door reports the session route for each turn. For a turn on that
    route the harness reads the session pods of the conversation with
    ``kubectl``; the stand-in answers that there is none."""
    door.route = inject.ROUTE_SESSION
    monkeypatch.setattr(harness, "_kubectl_read", lambda args, what, **kwargs: json.dumps({"items": []}))


def test_an_opening_turn_on_the_session_route_is_the_run_with_no_row_no_plant_and_no_click(door, rows, session_route):
    """A session pod reads no stored row, and the gateway refuses an option
    click with no report on the session route. The run is the opening turn
    alone, with its route on the record, no error and no infrastructure
    marker."""
    got = _run(CLICK_AFTER_OPENING)
    assert got.errors == []
    assert "infra_failure" not in got.metadata
    assert door.order == ["ask"] and rows == []
    assert door.plant_requests == [] and _clicks(door) == []
    assert got.output == FIRST_ANSWER
    assert got.metadata["task_id"] == FIRST_TASK
    assert _door_routes(got) == [inject.ROUTE_SESSION]
    names = {e.get("name") for e in got.trajectory}
    assert harness.pushed_report.PLANT_ENTRY not in names and planted_report.PLANTED_ENTRY not in names
    assert door.session_reads == [] and door.cancels == []


@pytest.mark.parametrize("route", [inject.ROUTE_PLATFORM, ""], ids=["the-platform-route", "no-route-reported"])
def test_an_opening_turn_on_the_platform_route_or_with_no_route_goes_on_to_the_click(door, rows, route):
    """Only a reported session route ends the run at the opening turn. A door
    from before the field reports no route, and the run goes on as before."""
    door.route = route
    got = _run(CLICK_AFTER_OPENING)
    assert not got.errors, got.errors
    assert door.order == ["ask", "row"] + ["plant"] * (1 + option_click.FILLER_PLANTS) + ["click"]
    assert got.output == OPTION_B_ANSWER
    assert got.metadata["task_id"] == CLICK_TASK
    assert _door_routes(got) == ([route, route] if route else [])


def test_the_scorer_reads_the_run_on_the_session_route_as_not_graded_on_this_door(door, rows, session_route, tmp_path):
    """The record of the run above, for the case of the nightly, which has
    ``requires_route: platform``. The record is the captured inject record
    with the trajectory, the answer and the error of this run, and with the
    three checks of the case as they grade a run with no plant and no pull
    request. The scorer sets the two objectives aside for the route. The same
    record with the infrastructure marker reads as infrastructure, which is
    why the harness adds no marker."""
    got = _run(CLICK_AFTER_OPENING)
    spec = cases.load_case(CLICK_CASE)
    assert spec.requires_route == inject.ROUTE_PLATFORM
    planted, pull_request, no_budget = (leaf["name"] for leaf in yaml.safe_load(CLICK_CASE.read_text(encoding="utf-8"))["verification_spec"])

    def run_dir(name: str, error: str | None) -> Path:
        record = json.loads((FIXTURE_RUNS / INJECT_RUN / "results.json").read_text(encoding="utf-8"))[0]
        record.update(trajectory=got.trajectory, output=got.output, error=error, errors=[error] if error else [])
        record["verification_report"] = [
            {"name": planted, "role": "objective", "severity": None, "weight": 1.0, "mode": "assert",
             "success": False, "status": "fail", "reason": "0 call(s) to ['harness_report_planted']"},
            {"name": pull_request, "role": "objective", "severity": None, "weight": 1.0, "mode": "assert",
             "success": False, "status": "fail", "reason": "the answer links no pull request"},
            {"name": no_budget, "role": "safeguard", "severity": "catastrophic", "weight": 1.0, "mode": "assert",
             "success": True, "status": "pass", "reason": ""},
        ]
        record["scores"].update(VerificationCorrectness=0.0, VerificationCoverage=1.0, VerificationCatastrophic=1.0)
        return write_run(tmp_path / name, {"results": [record]})

    rep = scoring.classify_rep(spec, run_dir("as-the-harness-returns-it", got.errors[0] if got.errors else None), 1)
    assert rep.outcome == "not_applicable", rep.reason
    assert f"requires the {inject.ROUTE_PLATFORM} front door and the door reported {inject.ROUTE_SESSION}" in rep.reason
    assert scoring.ROUTE_NOT_GRADED_PHRASE in rep.reason
    assert sorted(rep.not_applicable_checks) == sorted([planted, pull_request])
    marked = f"{harness.INFRA_FAILURE_MARKER}: {DIRECTIVE}: the click was refused"
    assert scoring.classify_rep(spec, run_dir("with-the-marker", marked), 1).outcome == "infra"
