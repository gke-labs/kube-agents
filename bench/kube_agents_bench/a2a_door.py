"""The bench's one client for the gateway's A2A door.

Card-wait stopped asks use it, and so do door asks (:data:`DIRECTIVE`, #2478):
a turn sent through the door as a named caller and read to its terminal.
Any case that drives the door builds on this module, not on a second client.

The bench drives the agent through the inject door (:mod:`inject_transport`),
whose turns no longer hold for their Kanban cards (#5179). A2A door turns
still hold (``waitsForCardsInTurn`` in ``a2a/hermes-bridge``), so a case that
stops a turn during that hold (:data:`stop_hook.CARD_WAIT_DIRECTIVE`, #5407)
has to go through the door. The client speaks JSON-RPC ``message/send``
(non-blocking), ``tasks/get`` and ``tasks/cancel`` on ``POST /a2a``
(``a2a/gateway/a2awire.go``), with the door's bearer token and its caller
header, which each call may name (``caller=``) over the client's default.

A door ask runs a whole turn as one caller (:func:`await_terminal`). The
operator maps ``external-agent`` for eval installs; with #8084 it maps
``external-agent-other`` too and an install can list the first on the door's
delegation list, so one case can delegate and another be refused.
Whom the turn delegated to is read from the ended task's metadata
(:func:`chain_of`), which the gateway shows only to the task's own caller.

The token is the door's own, per install (Secret ``<agent>-a2a-door``, key
``token``). It is sent only in the ``Authorization`` header and never appears
in a message, an exception, a repr or a trajectory entry.
"""

from __future__ import annotations

import http.client
import json
import math
import re
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from kube_agents_bench import inject_transport as inject

#: The door's path, and the header that names the caller.
RPC_PATH = "/a2a"
CALLER_HEADER = "X-A2A-Caller"
#: The caller the operator maps for eval installs (a2aDoorCaller in
#: k8s-operator's platformagent_a2a_manifests.go).
DEFAULT_CALLER = "external-agent"
#: The second caller the operator maps for eval installs once #8084 lands
#: (a2aDoorOtherCaller): meant to stay off the eval install's delegation list.
OTHER_CALLER = "external-agent-other"
#: A caller name as the door takes one from the header (callerOf in
#: a2a/gateway/a2adoor.go): no colon, which only a token-signed caller's
#: prefix carries, and nothing the header can't hold.
CALLER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
#: The Service suffix, port and token Secret the operator renders for the door.
SERVICE_SUFFIX = "-a2a-door"
REMOTE_PORT = 8098
TOKEN_SECRET_SUFFIX = "-a2a-door"
TOKEN_SECRET_KEY = "token"  # a Secret key name, not a credential
#: The card-stop data part's key (lib.CardStopPart in a2a/lib), and the one
#: version there is.
CARD_STOP_KEY = "cardStop"
CARD_STOP_VERSION = 1

#: Task states the door reports that end a task.
TERMINAL_STATES = frozenset({"completed", "failed", "canceled", "rejected"})
#: The state of a task an executor is running.
STATE_WORKING = "working"
#: The state of a task its cancel ended.
STATE_CANCELED = "canceled"
#: The state of a task that ended with an answer.
STATE_COMPLETED = "completed"
#: The state of a task its executor refused to run.
STATE_REJECTED = "rejected"
#: The JSON-RPC code the door refuses a cancel with (the gateway's
#: a2aErrTaskNotCancelable): a task already ended, or a cancel it could not
#: publish.
ERR_TASK_NOT_CANCELABLE = -32002
#: The JSON-RPC code the door answers for a task it doesn't hold for the
#: caller (the protocol's TaskNotFoundError).
ERR_TASK_NOT_FOUND = -32001
#: The ended task's metadata keys naming its delegation chain (the gateway's
#: readChainOnce): whom it delegated to, once each, and how many child tasks
#: it minted.
META_CHILD_ADDRESSEES = "childAddressees"
META_CHILD_COUNT = "childCount"

#: The door-ask directive: ``[bench:a2a-door caller=<name>]`` on the prompt's
#: first line, the ask after it.
DIRECTIVE = "[bench:a2a-door"
DIRECTIVE_END = "]"
CALLER_FIELD = "caller"


class DoorUnavailable(RuntimeError):
    """The exchange didn't reach the door, or the door refused it. Never the
    agent's answer. ``retryable`` says whether the same call could succeed
    after the tunnel is respawned."""

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


class DoorError(RuntimeError):
    """A JSON-RPC error the door answered with: ``code`` and its message."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"A2A door error {code}: {message}")
        self.code = code
        self.reason = message


def refused_as_already_canceled(exc: DoorError) -> bool:
    """Whether a cancel was refused because the task is already canceled: the
    gateway checks a task's terminal before the cancel it already published,
    so a cancel retried after a lost response, once the bridge has emitted
    the terminal, is refused this way though the first one took."""
    return exc.code == ERR_TASK_NOT_CANCELABLE and exc.reason.endswith(f" is already {STATE_CANCELED}")


@dataclass
class Door:
    """The door at ``base_url``, called as ``caller``, with ``token``."""

    base_url: str
    token: str = field(repr=False)
    caller: str = DEFAULT_CALLER
    timeout: float = 30.0

    def send(
        self, text: str, *, message_id: str, context_id: str | None = None, caller: str | None = None
    ) -> dict[str, Any]:
        """``message/send``, non-blocking: the task the door started. ``caller``
        names the caller for this call; the client's own when not given."""
        message: dict[str, Any] = {
            "role": "user",
            "parts": [{"kind": "text", "text": text}],
            "messageId": message_id,
        }
        if context_id:
            message["contextId"] = context_id
        return self._call("message/send", {"message": message, "configuration": {"blocking": False}}, caller)

    def get(self, task_id: str, *, caller: str | None = None) -> dict[str, Any]:
        """``tasks/get``: the task as the door reports it now. The door answers
        only the caller that started the task; any other is not found."""
        return self._call("tasks/get", {"id": task_id}, caller)

    def cancel(self, task_id: str, *, caller: str | None = None) -> dict[str, Any]:
        """``tasks/cancel``: returns once the cancel is on the bus. The task's
        terminal comes later, through :meth:`get`."""
        return self._call("tasks/cancel", {"id": task_id}, caller)

    def _call(self, method: str, params: dict[str, Any], caller: str | None = None) -> dict[str, Any]:
        body = json.dumps({"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": method, "params": params})
        request = urllib.request.Request(
            self.base_url.rstrip("/") + RPC_PATH,
            data=body.encode("utf-8"),
            headers={
                inject.AUTHORIZATION_HEADER: inject.BEARER_PREFIX + self.token,
                CALLER_HEADER: caller or self.caller,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with inject._OPENER.open(request, timeout=self.timeout) as response:
                reply = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise DoorUnavailable(
                    f"the A2A door refused the bearer token on {method}: read it from the "
                    f"<agent>{TOKEN_SECRET_SUFFIX} Secret's `{TOKEN_SECRET_KEY}` key",
                    retryable=False,
                ) from None
            raise DoorUnavailable(
                f"HTTP {exc.code} from the A2A door on {method}",
                retryable=exc.code in inject.RETRYABLE_STATUSES,
            ) from None
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise DoorUnavailable(f"{type(exc).__name__} calling the A2A door's {method}") from None
        if not isinstance(reply, dict):
            raise DoorUnavailable(f"the A2A door answered {method} with non-object JSON", retryable=False)
        if reply.get("error"):
            err = reply["error"] if isinstance(reply["error"], dict) else {}
            raise DoorError(int(err.get("code") or 0), str(err.get("message") or ""))
        result = reply.get("result")
        if not isinstance(result, dict):
            raise DoorUnavailable(f"the A2A door's {method} answer carries no result object", retryable=False)
        return result


def task_state(task: dict[str, Any]) -> str:
    """A task's state, ``""`` when the door named none."""
    status = task.get("status")
    return str(status.get("state") or "") if isinstance(status, dict) else ""


def task_text(task: dict[str, Any]) -> str:
    """The text of a task's status message, or of its result artifact when the
    status carries none: what the agent said."""
    status = task.get("status") if isinstance(task.get("status"), dict) else {}
    texts = [_parts_text(status.get("message"))]
    for artifact in task.get("artifacts") or []:
        if isinstance(artifact, dict):
            texts.append(_parts_text(artifact))
    return next((t for t in texts if t), "")


def card_stop_result(task: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """A canceled task's card-stop result (#5528): its artifact's text and the
    ``cardStop`` part's result form, or ``None`` when the task carries none.
    The request form (no ``stopped`` list) is not a result."""
    for artifact in task.get("artifacts") or []:
        if not isinstance(artifact, dict):
            continue
        for part in artifact.get("parts") or []:
            if not isinstance(part, dict) or part.get("kind") != "data" or not isinstance(part.get("data"), dict):
                continue
            found = part["data"].get(CARD_STOP_KEY)
            if isinstance(found, dict) and found.get("v") == CARD_STOP_VERSION and isinstance(found.get("stopped"), list):
                return _parts_text(artifact), found
    return None


def _parts_text(holder: Any) -> str:
    if not isinstance(holder, dict):
        return ""
    return "\n".join(
        str(p.get("text") or "") for p in holder.get("parts") or [] if isinstance(p, dict) and p.get("kind") == "text"
    ).strip()


def task_result(task: dict[str, Any]) -> str:
    """A completed task's deliverable: its result artifact's text, ``""`` when
    it carries none. The door renders the whole deliverable as one artifact;
    its history holds the same text in chat-sized chunks, and the status line
    is the door's own end line, so neither stands in for it."""
    for artifact in task.get("artifacts") or []:
        if isinstance(artifact, dict) and (text := _parts_text(artifact)):
            return text
    return ""


def infrastructure_end(task: dict[str, Any]) -> str:
    """Why an ended door task is not the model's answer, or ``""`` when it is.

    The inject transport's rules (``inject_transport.Fold``), read off the
    door's Task: an end the gateway declared, whatever its state (the gateway,
    the supervisor or the never-started heal; or no source at all); a rejected
    end; a failed end whose reason (the status line, which the door sets to
    the executor's ``reason: <token>[ - detail]``) is the executor's own
    failure (``inject.INFRASTRUCTURE_REASONS``) or a cancel out of the queue.
    And two of the door's own: any canceled end, since a door ask never
    cancels the turn it grades, so a cancel came from outside the run; and a
    completed end with no result artifact, which leaves nothing whole to
    grade (a heal or a recovery that carried none)."""
    state = task_state(task)
    meta = task.get("metadata") if isinstance(task.get("metadata"), dict) else {}
    source = str(meta.get("terminalSource") or "")
    if source != inject.TERMINAL_SOURCE_EXECUTOR:
        return f"the A2A door task ended {state} on the gateway's word ({source or 'no source'}), not the executor's"
    if state == STATE_REJECTED:
        return "the executor rejected the task before running it"
    if state == STATE_CANCELED:
        return "the A2A door task was canceled, and a door ask cancels nothing it grades"
    if state == STATE_COMPLETED:
        return "" if task_result(task) else "the A2A door task completed with no result artifact to grade"
    token = inject.parse_reason(task_text(task))
    if token in inject.INFRASTRUCTURE_REASONS:
        return f"the executor's own failure ({token})"
    if token == inject.REASON_CANCELED_BEFORE_START:
        return "the bridge cancelled the task out of its queue before it ran"
    return ""


def chain_of(task: dict[str, Any]) -> tuple[list[str] | None, int | None]:
    """Whom an ended task's delegation chain delegated to, and how many child
    tasks it minted, from its metadata. ``(None, None)`` when the task carries
    neither (a running task, a gateway older than the keys, or a read the
    gateway could not make): "can't say", never "delegated nothing". A
    malformed value reads as absent too."""
    meta = task.get("metadata") if isinstance(task.get("metadata"), dict) else {}
    names, count = meta.get(META_CHILD_ADDRESSEES), meta.get(META_CHILD_COUNT)
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        return None, None
    if type(count) is not int or count < 0:
        return None, None
    return list(names), count


@dataclass(frozen=True)
class DoorOutcome:
    """How a door task's wait ended. ``infra`` is ``None`` when the task reached
    a terminal (a graded run, whatever the state) and otherwise says why the
    run never reached one: an infrastructure failure, never a pass or a fail.
    ``task`` is the last task read, ``{}`` when none was."""

    task: dict[str, Any]
    state: str
    infra: str | None


def await_terminal(
    get: Callable[[], dict[str, Any]],
    *,
    deadline_s: float,
    poll_s: float = 2.0,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    transport_errors: tuple[type[BaseException], ...] = (),
) -> DoorOutcome:
    """Poll ``get`` (one ``tasks/get`` of the task, as its own caller) until the
    task ends or ``deadline_s`` passes.

    Graded: a terminal state, any of :data:`TERMINAL_STATES`. Infrastructure:
    no terminal by the deadline; a not-found for the task (the door evicted or
    lost it, since the caller is its own); any other JSON-RPC error; a
    :class:`DoorUnavailable` that isn't retryable, or a retryable one still
    failing at the deadline; or one of ``transport_errors`` (the caller's own
    retry wrapper giving up). A retryable :class:`DoorUnavailable` that
    reaches this wait is polled again inside the deadline; a caller whose
    ``get`` retries on its own (the harness's wrapper) gives up first, and
    names its error in ``transport_errors``.

    Raises:
        ValueError: ``deadline_s`` is not a finite positive number, which
            would wait forever or not at all.
    """
    if not math.isfinite(deadline_s) or deadline_s <= 0:
        raise ValueError(f"the A2A door wait needs a finite positive deadline, got {deadline_s!r}")
    # Looked up at call time, so a test that patches the module's clock
    # patches this wait's too.
    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    end = clock() + deadline_s
    last: dict[str, Any] = {}
    state = ""
    failing = ""
    while True:
        try:
            last = get()
            state, failing = task_state(last), ""
        except DoorError as exc:
            if exc.code == ERR_TASK_NOT_FOUND:
                return DoorOutcome(last, state, f"the A2A door no longer holds the task: {exc}")
            return DoorOutcome(last, state, f"the A2A door refused tasks/get: {exc}")
        except DoorUnavailable as exc:
            if not exc.retryable:
                return DoorOutcome(last, state, f"A2A door tasks/get: {exc}")
            failing = str(exc)
        except transport_errors as exc:
            return DoorOutcome(last, state, f"A2A door tasks/get: {exc}")
        if not failing and state in TERMINAL_STATES:
            return DoorOutcome(last, state, None)
        if clock() >= end:
            if failing:
                return DoorOutcome(last, state, f"A2A door tasks/get still failing at the deadline: {failing}")
            return DoorOutcome(
                last, state, f"the A2A door task did not end within {deadline_s:.0f}s (last state {state or 'unknown'})"
            )
        sleep(max(0.0, poll_s))


@dataclass(frozen=True)
class DoorAsk:
    """A door ask: ``prompt`` sent through the A2A door as ``caller``."""

    caller: str
    prompt: str


def is_door_ask(prompt: str) -> bool:
    """Whether the prompt's first line opens with :data:`DIRECTIVE`."""
    return prompt.lstrip().startswith(DIRECTIVE)


def parse(prompt: str) -> DoorAsk | None:
    """The prompt's door-ask directive, or ``None`` when it has none.

    Raises:
        ValueError: The directive is there but malformed: unclosed, a field
            that isn't ``key=value``, a key other than ``caller``, a repeated
            key, no caller or one the door wouldn't take as a name, nothing to
            ask, or another bench directive after it.
    """
    text = prompt.lstrip()
    if not text.startswith(DIRECTIVE):
        return None
    rest = text[len(DIRECTIVE):]
    if rest[:1] not in (" ", DIRECTIVE_END):
        raise ValueError(f"{DIRECTIVE} must be followed by a space or {DIRECTIVE_END}")
    end = rest.find(DIRECTIVE_END)
    if end < 0 or "\n" in rest[:end]:
        raise ValueError(f"{DIRECTIVE} ... has no closing {DIRECTIVE_END} on its line")
    body, ask = rest[:end], rest[end + len(DIRECTIVE_END):].strip()
    fields: dict[str, str] = {}
    for item in body.split():
        key, sep, value = item.partition("=")
        if not sep or not key or not value:
            raise ValueError(f"{DIRECTIVE}: {item!r} is not key=value")
        if key != CALLER_FIELD:
            raise ValueError(f"{DIRECTIVE}: {key!r} is not a field it takes (only {CALLER_FIELD}=)")
        if key in fields:
            raise ValueError(f"{DIRECTIVE}: {key} is given twice")
        fields[key] = value
    caller = fields.get(CALLER_FIELD, "")
    if not caller:
        raise ValueError(f"{DIRECTIVE}: {CALLER_FIELD}= is required")
    if not CALLER_NAME.match(caller):
        raise ValueError(f"{DIRECTIVE}: {caller!r} is not a caller name the door takes")
    if not ask:
        raise ValueError(f"{DIRECTIVE}: nothing to ask after the directive")
    if ask.startswith("[bench:"):
        raise ValueError(f"no other [bench:...] directive may follow {DIRECTIVE}")
    return DoorAsk(caller=caller, prompt=ask)
