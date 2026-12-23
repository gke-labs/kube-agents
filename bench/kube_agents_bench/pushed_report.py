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
"""A reply under a pushed report: the report is stored for the conversation, then the reply is sent.

A prompt whose first line is :data:`DIRECTIVE` is three turns of work for
the harness and two for the agent. ``opening`` goes through the inject door
as the first turn, so the conversation has a gateway session and a Hermes
session behind it. Then ``report`` is stored against that conversation with
the row the kanban notifier writes for a card's report inviting a reply that it
posted into a Slack or Google Chat gateway conversation (``deploy/docker/patches/kanban_notifier.py``,
``store_incident_report``): one ``POST /v1/incidents`` on the agent pod's
Session KV server, keyed by the Hermes session the bridge runs the
conversation in and the conversation key (``kanban_event_routing`` addresses
such a subscription so). No writer posts into an inject conversation, so the
plant supplies the row; what it has is the shape. Then ``reply`` is sent on
the same conversation, and that turn's answer is the run's deliverable.

What it grades is the hermes-bridge's read of that row before the turn
(``a2a/hermes-bridge/incident.go``): under ``spec.mode: next`` a reply under
a report the relay or the notifier pushed reaches the bridge with no link to
the report, and the bridge attaches the stored report ahead of the user's
words, as the Hermes gateway's ``incident_context`` hook did before the bus.
On a live install the gateway relays a card's report it posted into the
thread ahead of the row (``a2a/docs/hermes-bridge.md``); the row is the
fallback, and the one reached here, since nothing posts into an inject
conversation.
A case asks about a detail only the report carries; an agent that has the
report answers it, and one that does not cannot.

A reply turn that hands its work to cards is waited out as a first turn's
is, off the board, before the run is graded: a case can then grade what the
cards did (a finding's state), not only the turn's own answer. The wait reads
the cards of the conversation's session, so a card the opening turn filed is
waited on too, and it runs only under a delegation budget above zero.

Two more fields are optional. ``confirm`` is one more message: the harness
sends it on the same conversation after the agent's answer to ``reply``, as a
person answers a question of that answer, and that last turn's answer is then
the deliverable. The card wait runs once, after the last turn. The harness
records :data:`CONFIRM_ENTRY` between the two turns. A reply turn that did
not complete gets no ``confirm``: the run is the turns so far, with that
entry in ``error`` and an error that says so. A completed reply turn that the
harness read only off the stream, or at its budget, is infrastructure, as it
is for the opening. ``source`` is the writer's name of the stored row
(``source`` in the body of ``POST /v1/incidents``), sent as the case writes
it; without it the row has none, as the notification tool's rows have none.  An ``apply``
acts only on a row whose source is on the apply list, today only the kanban
notifier's ``kanban-triage``, so a case that replies ``apply`` gives that
source. The A2A gateway's ``a2a-triage`` is stored and relayed, but an
``apply`` under it is refused until the source is added to the apply list.

It runs on the inject transport only, which every CI lane uses: the API
server has no conversation the bridge keys the row to.

The plant records :data:`PLANT_ENTRY` on the run's trajectory with status
``completed``, so a case's ``tool_called`` objective with
``require_success`` fails a run where the row was never stored rather than
passing its safeguards vacuously (``cases.HARNESS_WRITTEN_ENTRIES`` names
it, so a lossy door trace does not set that objective aside). A plant
script that never ran to completion is infrastructure
(:class:`PlantUnavailable`); one that ran in the image and failed there is
an errored run (:class:`PlantBroken`), because the fault is the image's.

Imported by ``scripts/test_eval_rosters.py`` in the repository's ``scripts``
test sweep, which installs no ``devops_bench``: nothing here imports it at
module scope.
"""

from __future__ import annotations

import json
import shlex
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from devops_bench.agents import AgentResult

__all__ = [
    "CONFIRM_ENTRY",
    "CONFIRM_SUFFIX",
    "DIRECTIVE",
    "PLANT_ENTRY",
    "REPLY_SUFFIX",
    "PlantBroken",
    "PlantUnavailable",
    "Replay",
    "confirm_entry",
    "fold_turns",
    "is_reply_under_pushed_report",
    "merge",
    "parse",
    "plant",
    "plant_command",
]

# First line of a replay prompt. The ``key: value`` lines under it are its
# fields, each on one line; blank lines are skipped, any other line is an
# authoring error.
DIRECTIVE = "[bench:reply-under-pushed-report]"
_FIELDS = ("opening", "report", "reply", "confirm", "source")
_REQUIRED_FIELDS = ("opening", "report", "reply")
# A field is one line of the prompt, and a stored report can be many (a
# scheduled report with rows and a block under them). ``report`` writes each of
# its line breaks as these two characters; the stored row gets real ones. The
# swap is plain, so a report cannot hold a backslash followed by an n.
REPORT_LINE_BREAK = "\\n"
# The metadata key the harness sets on a result it marks as an infrastructure failure
# (harness._mark_result_infra_failure); spelled here because this module does not import the harness.
INFRA_FAILURE_KEY = "infra_failure"
# The trajectory entry the plant writes, and the message-id suffix of the
# reply turn: the door dedupes on the id, so the reply cannot share the
# opening's.
PLANT_ENTRY = "harness_pushed_report_stored"
REPLY_SUFFIX = "/reply"
# The message-id suffix of the ``confirm`` turn, the message after the answer
# to the reply. The option-click directive uses it for its ``confirm`` too.
CONFIRM_SUFFIX = "/confirm"
# The trajectory entry for the ``confirm`` message, between the entries of the
# turn that it answers and its own turn's: ``completed`` when the message
# went, ``error`` when that turn did not complete and no message went. A
# case's ``tool_called`` on it with ``require_success`` fails a run in which
# the confirm was never sent, as one on :data:`PLANT_ENTRY` does for the plant.
CONFIRM_ENTRY = "harness_confirm_sent"
CONFIRM_SENT = "sent after the answer of that turn"
# The plant script prints this first, so a reply without it is a script
# that never ran (kubectl exec gave out) rather than one that failed.
SENTINEL = "__BENCH_PUSHED_REPORT__"
# The Session KV route the kanban notifier writes through, and its default
# address in the pod.
INCIDENTS_PATH = "/v1/incidents"
SESSION_KV_DEFAULT_URL = "http://127.0.0.1:8699"
POST_TIMEOUT_SECONDS = 10
# How much of a reply that is not JSON, and of a refusal's body, the error quotes.
PLANT_REPLY_TAIL_CHARS = 200

_PLANT_SCRIPT = r"""
import json, os, sys, urllib.error, urllib.request
from http import HTTPStatus
SENTINEL, URL, PATH, SESSION, CONVERSATION, REPORT, TIMEOUT, SOURCE, DETAIL = sys.argv[1:10]
print(SENTINEL)
out = {"stored": False, "status": None, "error": None}
headers = {"Content-Type": "application/json"}
token = (os.environ.get("SESSION_KV_API_KEY") or "").strip()
if token:
    headers["Authorization"] = "Bearer " + token
row = {"chat_id": SESSION, "thread_id": CONVERSATION, "report": REPORT}
if SOURCE:
    row["source"] = SOURCE
body = json.dumps(row).encode()
try:
    request = urllib.request.Request(URL + PATH, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=float(TIMEOUT)) as response:
        out["status"] = response.status
        out["stored"] = response.status == HTTPStatus.OK
except urllib.error.HTTPError as exc:
    # The server's own reason, for a body that it refused (a ``source`` outside its rule).
    out["status"] = exc.code
    out["error"] = f"HTTPError: {exc}: " + exc.read(int(DETAIL)).decode("utf-8", "replace")
except Exception as exc:
    out["error"] = f"{type(exc).__name__}: {exc}"
print(json.dumps(out))
"""


class PlantUnavailable(RuntimeError):
    """The plant script never ran to completion in the pod: infrastructure, not a run."""


class PlantBroken(RuntimeError):
    """The plant script ran in the image and the row was not stored: an errored run."""


@dataclass(frozen=True)
class Replay:
    """The fields of a replay prompt.

    ``confirm`` is one more message, sent after the agent's answer to
    ``reply``; ``""`` sends none. ``source`` is the writer's name that the
    stored row gets; ``""`` stores the row with none.
    """

    opening: str
    report: str
    reply: str
    confirm: str = ""
    source: str = ""


def is_reply_under_pushed_report(prompt: str) -> bool:
    """Whether the prompt's first non-blank line opens with the directive: the
    one test :func:`parse` and every other reader of the grammar share. A
    near miss (the directive with its fields glued onto its line, as a folded
    or one-line prompt produces) is a replay here, so :func:`parse` refuses
    it rather than sending the directive and the report to the agent as an
    ordinary ask, as ``stop_hook.is_stopped_ask`` does for its directive."""
    return prompt.strip().partition("\n")[0].startswith(DIRECTIVE)


def parse(prompt: str) -> Replay | None:
    """The replay ``prompt`` asks for, or ``None`` when it is an ordinary ask.

    Raises :class:`ValueError` for a replay prompt missing a field,
    carrying a line that is not one, or giving ``confirm`` or ``source`` with
    no value: a case authoring error, not a run.
    """
    if not is_reply_under_pushed_report(prompt):
        return None
    lines = prompt.strip().splitlines()
    if lines[0].strip() != DIRECTIVE:
        raise ValueError(f"{DIRECTIVE} must stand alone on the first line; got {lines[0].strip()!r}")
    fields: dict[str, str] = {}
    for line in lines[1:]:
        if not line.strip():
            continue
        key, sep, value = line.partition(":")
        key = key.strip()
        if not sep or key not in _FIELDS:
            raise ValueError(f"{DIRECTIVE} prompt line is not a field: {line.strip()!r}")
        if key in fields:
            raise ValueError(f"{DIRECTIVE} prompt repeats {key}")
        fields[key] = value.strip()
    if "report" in fields:
        fields["report"] = fields["report"].replace(REPORT_LINE_BREAK, "\n")
    # After the line breaks are real: a report of nothing but line breaks is as empty as a blank one.
    missing = [name for name in _REQUIRED_FIELDS if not fields.get(name, "").strip()]
    if missing:
        raise ValueError(f"{DIRECTIVE} prompt is missing {', '.join(missing)}")
    # An optional field that is given says something: a line with no value is an authoring error.
    empty = [name for name in _FIELDS if name in fields and not fields[name].strip()]
    if empty:
        raise ValueError(f"{DIRECTIVE} prompt gives {', '.join(empty)} with no value")
    return Replay(**fields)


def plant_command(session_id: str, conversation: str, report: str, source: str = "") -> str:
    """The in-pod command that stores ``report`` for ``conversation``'s session.

    ``conversation`` is the key as the door handed it back (``inject:…``),
    which is the key the gateway's session record and the bridge's authority
    carry; the harness adopts the door's spelling rather than prefixing it
    here (``inject_transport.InjectTask.submit``).

    ``source`` is the case's own word for the row's writer, sent as it is;
    with ``""`` the body has no such key, as the notification tool's has none
    (the kanban notifier names its rows ``kanban-triage``, the cron relay
    ``cron-relay``).
    The Session KV server refuses a word outside its rule for a source, and
    the plant then fails (:class:`PlantBroken`).
    """
    from kube_agents_bench.worker_trajectory import FALLBACK_PYTHON, HERMES_PYTHON

    args = [
        SENTINEL,
        SESSION_KV_DEFAULT_URL,
        INCIDENTS_PATH,
        session_id,
        conversation,
        report,
        str(POST_TIMEOUT_SECONDS),
        source,
        str(PLANT_REPLY_TAIL_CHARS),
    ]
    quoted = " ".join(shlex.quote(a) for a in args)
    return (
        f'PY={shlex.quote(HERMES_PYTHON)}; [ -x "$PY" ] || PY={shlex.quote(FALLBACK_PYTHON)}; '
        f'"$PY" -c {shlex.quote(_PLANT_SCRIPT)} {quoted}'
    )


def plant(
    shell: Callable[[str, float], str],
    session_id: str,
    conversation: str,
    report: str,
    timeout: float,
    source: str = "",
) -> dict:
    """Store ``report`` for the conversation in the pod; return the script's reply.

    ``shell`` is :func:`harness._agent_shell`. Raises
    :class:`PlantUnavailable` when the script never ran to completion and
    :class:`PlantBroken` when it ran and the row was not stored.
    """
    text = shell(plant_command(session_id, conversation, report, source), timeout)
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines or lines[0].strip() != SENTINEL:
        raise PlantUnavailable("pushed report: the plant script never ran in the agent pod (kubectl exec gave out)")
    try:
        payload = json.loads(lines[-1])
    except ValueError as exc:
        raise PlantBroken(
            f"pushed report: the plant script's reply is not JSON: {lines[-1][:PLANT_REPLY_TAIL_CHARS]!r}"
        ) from exc
    if not isinstance(payload, dict) or not payload.get("stored"):
        detail = payload.get("error") if isinstance(payload, dict) else payload
        raise PlantBroken(f"pushed report: the row was not stored: {detail!r}")
    return payload


def plant_entry(session_id: str, conversation: str, payload: dict, source: str = "") -> dict:
    """The trajectory entry that says the row was stored, with its ``source`` when the case gave one."""
    args = {"session": session_id, "conversation": conversation}
    if source:
        args["source"] = source
    return {
        "name": PLANT_ENTRY,
        "args": args,
        "result": payload,
        "status": "completed",
    }


def merge(
    opening: AgentResult,
    reply: AgentResult,
    entry: dict,
    *,
    reply_wait_covered_session: bool = False,
    confirm: AgentResult | None = None,
    confirm_step: dict | None = None,
) -> AgentResult:
    """One result for the turns, graded on the last turn's answer.

    ``output`` and ``final_message`` are the reply turn's; the opening turn's
    answer is kept in metadata. The trajectory is the opening turn's, the
    plant's entry, then the reply turn's, so a ``tool_called`` on
    :data:`PLANT_ENTRY` reads it and the lane's safeguards read both turns.
    Errors are both turns', the opening's first; a reply that the card wait
    marked as an infrastructure failure leads instead, so its marker is the
    first error, as :func:`card_wake.merge` leads with a failed answer turn.
    Tokens are both turns' too:
    the reply's buckets with the opening's added in, bucket by bucket and
    into the nested ones, as the card-wake merge sums two turns (an inject
    record's tokens are the chain's usage as the door reported it, null
    where the harness holds none, and a null bucket adds nothing).

    With ``confirm``, the turn of the replay's ``confirm`` message, that turn
    is the last one: its answer is the deliverable, its trajectory follows the
    reply turn's behind ``confirm_step`` (:func:`confirm_entry`), and the reply
    turn's answer is kept in metadata beside the opening's.

    ``reply_wait_covered_session`` says that the last turn's card wait ran
    and read the cards of the conversation's session, the earlier turns'
    with them. The last turn's no-worker-calls entry then speaks for each
    turn and is kept.
    """
    record = {
        "opening_final_message": str(opening.metadata.get("final_message") or opening.output),
        "opening_task_id": opening.metadata.get("task_id"),
        "plant": entry["args"],
    }
    if confirm is None:
        merged = fold_turns(opening, reply, [entry], last_wait_covered_session=reply_wait_covered_session)
    else:
        record["reply_final_message"] = str(reply.metadata.get("final_message") or reply.output)
        record["reply_task_id"] = reply.metadata.get("task_id")
        merged = fold_turns(
            fold_turns(opening, reply, [entry]),
            confirm,
            [confirm_step] if confirm_step is not None else [],
            last_wait_covered_session=reply_wait_covered_session,
        )
    merged.metadata["pushed_report"] = record
    return merged


def confirm_entry(conversation: str, answered_task: str | None, not_sent: str = "") -> dict:
    """:data:`CONFIRM_ENTRY` for a ``confirm`` message after the turn of ``answered_task``.

    ``not_sent`` is why no message went (that turn did not complete); the entry
    is then in ``error``.
    """
    args = {"conversation": conversation, "after_task": answered_task or None}
    if not_sent:
        return {"name": CONFIRM_ENTRY, "args": args, "status": "error", "result": not_sent}
    return {"name": CONFIRM_ENTRY, "args": args, "status": "completed", "result": CONFIRM_SENT}


def fold_turns(
    earlier: AgentResult, last: AgentResult, between: list, *, last_wait_covered_session: bool = False
) -> AgentResult:
    """``earlier`` and ``last`` as one result, graded on ``last``'s answer.

    The trajectory is ``earlier``'s, the harness's own entries ``between``,
    then ``last``'s. The metadata is both turns', ``last``'s on top. The
    errors, the tokens and the no-worker-calls entries follow the rules that
    :func:`merge` states. :func:`merge` and ``option_click.merge`` build on
    it.
    """
    from kube_agents_bench import worker_trajectory  # devops_bench-bound, like the import below
    from kube_agents_bench.card_wake import _add_tokens  # devops_bench-bound; imported where a result exists

    def _no_worker_calls(trajectory: list) -> bool:
        return any(isinstance(e, dict) and e.get("name") == worker_trajectory.NO_WORKER_CALLS_ENTRY for e in trajectory)

    tokens = dict(last.tokens)
    _add_tokens(tokens, earlier.tokens)
    # A no-worker-calls entry speaks for the cards of the turn that wrote it;
    # beside a turn without one it would grade that turn's cards too. The last
    # turn's wait reads the whole session's cards, so when it ran its entry
    # speaks for the earlier turns as well.
    trajectory = [*earlier.trajectory, *between, *last.trajectory]
    both_vouched = _no_worker_calls(last.trajectory) and (
        last_wait_covered_session or _no_worker_calls(earlier.trajectory)
    )
    if not both_vouched:
        trajectory = [e for e in trajectory if not (isinstance(e, dict) and e.get("name") == worker_trajectory.NO_WORKER_CALLS_ENTRY)]
    # The card wait can mark the last turn as an infrastructure failure in place. Its marker
    # then leads the errors: behind an earlier turn's warning it would not be the first.
    last_is_infra = last.metadata.get(INFRA_FAILURE_KEY) is not None
    # The result's own class, so this module never imports devops_bench.
    return type(last)(
        output=last.output,
        trajectory=trajectory,
        tokens=tokens,
        errors=[*last.errors, *earlier.errors] if last_is_infra else [*earlier.errors, *last.errors],
        metadata={**earlier.metadata, **last.metadata},
    )
