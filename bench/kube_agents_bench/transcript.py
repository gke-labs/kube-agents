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

"""Per-run transcript stash bridging the harness to the text/trace verifiers.

devops-bench's ``BaseVerifier.verify()`` receives only a timeout: every
upstream verifier reads cluster state, so none of them needed the agent's
transcript, and the eval harness persists the transcript only *after*
verification has run. The verifiers in :mod:`kube_agents_bench.verifiers`
need it *during* verification, and both ends of that gap are code this
package owns — the harness that produces the transcript and the verifiers
that consume it — so a module-level stash closes it without an upstream
change.

Safe because task execution is single-threaded: ``DefaultEvalHarness.run``
iterates tasks serially and ``execute_agent`` / ``_run_verification`` run
sequentially on the same thread (the only thread upstream spawns anywhere is
the chaos-scenario daemon). One process, one task in flight, one stash.

One caveat, and it is why consumers must fail closed: in a multi-task
process, when the eval harness raises AFTER task A completed but BEFORE task
B's ``execute_agent`` ever calls :meth:`KubeAgentsHarness.run`, B's
verification still runs and the stash still holds A's transcript. The
``clear()`` at the top of ``run()`` cannot help there, because ``run()``
never fired for B — the stale window is real and this module cannot close it
from below. Two mitigations, neither a fix: a verifier finding ``None`` must
return ``status="error"`` (never pass, never fail) so the *empty* case
surfaces as ``VerificationCoverage < 1.0``; and every snapshot carries
``seq`` plus the prompt's head, so harness-side code that knows the current
task (this module's consumers do not — a verifier is constructed from the
spec alone and never sees the prompt) can detect the mismatch, and a human
reading a suspicious result can see at a glance which prompt produced it. A
prompt-hash comparison inside the verifiers is NOT feasible for that reason;
the docstring is the mitigation until the upstream ``verify()`` context
argument exists.

The clean long-term fix is an upstream ``verify()`` context argument; this
module is the seam to delete when that lands.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

__all__ = ["TranscriptSnapshot", "clear", "get", "set"]


@dataclass(frozen=True)
class TranscriptSnapshot:
    """What the verifiers may read from the finished agent run.

    Attributes:
        output: Final assistant text, verbatim from ``AgentResult.output``.
        trajectory: Ordered ``ToolCall.to_dict()`` entries from
            ``AgentResult.trajectory``; each carries ``name`` / ``args`` /
            ``result`` / ``status``.
        seq: Monotonic per-process counter, stamped at ``set()`` time. The
            staleness marker for the module-docstring caveat: verifiers
            cannot check it (a verifier never sees the prompt or the task),
            but harness-side code that knows the current task can, and it
            dates a snapshot unambiguously in a debug session.
        prompt_head: First 64 characters of the prompt that produced this
            transcript, for human correlation only — never matched against.
        started_at: Wall-clock ``time.time()`` at which the harness began this
            run, stamped by the caller. Unlike ``seq`` and ``prompt_head``
            this one IS matched against: it is how ``ledger_issue_contains``
            tells the GitHub artifact this run published from the one the
            previous run left behind at the same issue number. Wall clock
            rather than ``time.monotonic()`` deliberately — it is compared to
            a timestamp another machine wrote into an issue body, which a
            process-local monotonic clock cannot be. Left ``0.0`` when the
            caller does not stamp it, and consumers that need it must treat
            that as ``status="error"``, not as "epoch".
    """

    output: str
    trajectory: list[dict[str, Any]] = field(default_factory=list)
    seq: int = 0
    prompt_head: str = ""
    started_at: float = 0.0
    # What the user ultimately receives: the delegating turn's closing
    # message plus, when work was delegated, the delivered card results and
    # artifacts (composed by the harness's _append_final; poll-turn recitals
    # excluded). ``output`` additionally accumulates every settled closer, so
    # a phrase check against it passes on progress chatter; checks default to
    # this field instead.
    final_message: str = ""
    # Every terminal command the delegated workers ran, as ``{"task", "command"}``
    # rows parsed from each card's worker log before the harness purged it.
    # ``None`` means the harness captured nothing -- no card was delegated, or
    # the run ended before settlement -- which ``worker_commands`` reports as
    # ``status="error"``; an empty list means workers ran and typed nothing.
    worker_commands: list[dict[str, str]] | None = None
    # What the worker-trajectory read could not reach (``worker_trajectory.
    # gaps``): a store it could not open for a profile a run was dispatched
    # to, a dispatched card with no session, a fan-out clipped at the card cap. ``None`` when the read did not run;
    # empty when it read everything. ``worker_agents`` reads it to tell a
    # profile that never worked the run from one whose calls went unread.
    worker_capture_gaps: list[str] | None = None
    # Child card to parent card from the same read (``worker_trajectory.
    # parents``), so a check can treat a card and the cards its worker fanned
    # out as one lineage. ``None`` when the read did not run.
    worker_card_parents: dict[str, str] | None = None
    # How each delegated card's attempts ended (``worker_trajectory.runs``):
    # ``task`` / ``profile`` / ``status`` / ``outcome`` / ``error`` per run row,
    # so a check can read the turn budget a worker ran out of. ``None`` when
    # the read did not run.
    worker_runs: list[dict[str, Any]] | None = None
    # Whom the delegating turn's chain delegated to, as the inject door's
    # read route reported it, or a door ask's ended A2A door task: each child task's addressee once, in order, a
    # profile's name or ``platform``. ``None`` when the run could not say --
    # the api transport, or a door older than the field -- which
    # ``delegated_to`` reports as ``status="error"``; empty when the chain
    # delegated nothing.
    child_addressees: list[str] | None = None
    # How many child tasks that chain minted, every delegation counted, so
    # two to ``platform`` count 2 where ``child_addressees`` names it once.
    # ``None`` when the run could not say, for the same reasons, which
    # ``delegated_to``'s count bounds report as ``status="error"``; ``0`` when
    # the chain delegated nothing.
    child_count: int | None = None
    # The chat message the answer was laid out with (kube-agents.chat/v1), as
    # the inject door recorded it (``inject_transport.Fold.answer_chat``):
    # ``{}`` when the answer had none, ``None`` when the run could not say --
    # the api transport, or an answer the door rebuilt after a restart --
    # which ``reply_chat`` reports as ``status="error"``.
    answer_chat: dict[str, Any] | None = None
    # The broker's version-control request counts before the prompt went out
    # (``broker_vcs_request.first_reading``): per broker pod, keyed by its UID
    # and container start. The harness takes it only for a prompt that
    # addresses a profile; ``None`` for any other prompt, and for a run that
    # ended before the agent was invoked, which ``broker_vcs_request`` reports
    # as ``status="error"``. A read that failed is a reading with a gap and no
    # count.
    broker_vcs_first: dict[str, Any] | None = None
    # The broker's task confinement verdict counts before the prompt went out
    # (``broker_confinement.first_reading``): per pod of the stateful broker
    # and of the exec tier, keyed by its UID and container start, every
    # series of the counter. Taken, and ``None``, as ``broker_vcs_first`` is;
    # ``broker_confinement`` reports a missing one as ``status="error"``.
    broker_confinement_first: dict[str, Any] | None = None
    # The turn's own reply, as the console transport records it apart from
    # the card reports folded after it (``harness._execute_console``):
    # ``report_contains`` reads it under ``scope: turn``. ``None`` from any
    # other transport, which can't say.
    turn_reply: str | None = None


_current: TranscriptSnapshot | None = None
_seq = 0


def set(  # noqa: A001 - deliberate, matches get/clear
    output: str,
    trajectory: list[dict[str, Any]],
    prompt: str = "",
    final_message: str = "",
    started_at: float = 0.0,
    worker_commands: list[dict[str, str]] | None = None,
    worker_capture_gaps: list[str] | None = None,
    worker_card_parents: dict[str, str] | None = None,
    worker_runs: list[dict[str, Any]] | None = None,
    child_addressees: list[str] | None = None,
    child_count: int | None = None,
    answer_chat: dict[str, Any] | None = None,
    broker_vcs_first: dict[str, Any] | None = None,
    broker_confinement_first: dict[str, Any] | None = None,
    turn_reply: str | None = None,
) -> None:
    """Stash the just-finished run's transcript for the verifiers.

    ``started_at`` is the wall-clock instant the run BEGAN, which the caller
    has to have captured before invoking the agent; it cannot be taken here,
    where the run is already over.
    """
    global _current, _seq
    _seq += 1
    _current = TranscriptSnapshot(
        output=output,
        trajectory=list(trajectory),
        seq=_seq,
        prompt_head=prompt[:64],
        final_message=final_message or output,
        started_at=started_at,
        worker_commands=None if worker_commands is None else list(worker_commands),
        worker_capture_gaps=None if worker_capture_gaps is None else list(worker_capture_gaps),
        worker_card_parents=None if worker_card_parents is None else dict(worker_card_parents),
        worker_runs=None if worker_runs is None else [dict(r) for r in worker_runs],
        child_addressees=None if child_addressees is None else list(child_addressees),
        child_count=child_count,
        answer_chat=None if answer_chat is None else dict(answer_chat),
        broker_vcs_first=None if broker_vcs_first is None else dict(broker_vcs_first),
        broker_confinement_first=None if broker_confinement_first is None else dict(broker_confinement_first),
        turn_reply=turn_reply,
    )


def get() -> TranscriptSnapshot | None:
    """The current run's transcript, or ``None`` when no run has finished."""
    return _current


def clear() -> None:
    """Empty the stash. Called before each run so stale data cannot be graded."""
    global _current
    _current = None
