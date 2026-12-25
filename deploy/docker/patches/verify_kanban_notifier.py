#!/usr/bin/env python3
"""Build gate for the kanban notifier patch.

Run by ``deploy/docker/Dockerfile`` from ``/opt/hermes`` after the applier. It
replaces ``verify_kanban_wake_kinds.py`` and the delivery half of
``verify_kanban_result.py`` (whose remaining sections still gate
``tools/kanban_result_required.py``, a different patch against a different
file), and it additionally covers the clip wiring, which previously had nothing
behind it but two ``grep -q``\\ s in the Dockerfile.

The applier only proves its six anchors matched, and a matched anchor is the
weaker half of every concern here — the five below, the ``KAGE_SLACK_UX``
completion message and held failure lines (sections 11 and 12), and the
blocked-card wake reason (section 13):

* **Clip.** A textual grep proves ``_clip_handoff`` is called; it does not prove
  the name resolves at runtime, and the whole patch exists because a URL arrived
  severed. So the clip is driven, not read.
* **Delivery.** The regression that motivated it was not a failed edit — it was
  a field the model was told not to use — and the follow-on regression was a
  hook that appended where it had to replace. Both are behavioural.
* **Wake.** Every failure mode that costs anything is silent by construction:
  ``resolve_wake_kinds`` fails *towards* upstream, so a ``hermes_cli.config``
  that moved, a ``gateway.wake`` that moved, or a ``DEFAULT_WAKE_KINDS``
  whitelist that fell behind the notifier all present identically to "the
  operator never set ``kanban.wake_on_events``". The symptom is not an
  exception, it is the 5.9 s / 32,460-token redundant turn from task
  ``t_c31a1f00`` quietly coming back.
* **Marker.** Worse again, because it writes into gateway session state that
  nothing else in the build reads back. A note parked on a session *id* instead
  of a session key, a store that dropped ``lookup_by_session_id``, a ``run_turn_runner.py``
  that stopped draining ``sidecar_notes`` — each is a silent no-op producing
  precisely what the unpatched gateway produced, which is the 9m46s of dead wait
  on task ``t_a8f58a2a``.
* **Record.** Silent in both directions. The row is written by one process and
  read by another — the ``incident_context`` plugin — hours later, so a POST
  that 401s, a ``thread_id`` that never made it into the subscription row, or a
  gate that classifies a real triage report as chatter all leave a delivery that
  looks perfect and a reply — "apply Option A", or a bare "apply" where the
  report proposed a single fix — that reaches an agent with no idea what it
  authorises. That is #802.

Since v2026.9.14 the notifier's delivery lives in
``gateway/kanban_watchers_notifier.py`` (``_KanbanNotification``, the
``_EVENT_FORMATTERS`` table); ``gateway/kanban_watchers.py`` only owns the loop.
The source and the names below are read from the former, and the ordering
checks read the method each call sits in rather than a file offset, because the
marker (``build_wake_text``) and the incident row (``_send_pings``) are no
longer in one block.

So this drives the *patched* runtime rather than reading it: the real
``hermes_cli.config.load_config``, the real ``gateway.wake.adapter_supports_push``,
the real ``APIServerAdapter`` whose ``supports_async_delivery = False`` is the
reason the narrowing is scoped to the push path at all, the real
``_clip_handoff`` / ``_kanban_handoff_with_result`` / ``_wake_kinds_for`` names
the notifier loop resolved, and — for the marker — a real ``SessionStore`` with
a real ``SessionEntry`` in it, the real ``GatewayRunner`` sidecar-note methods
and the real ``consume_gateway_turn_context_notes`` the next turn calls.

Usage::

    cd /opt/hermes && python3 verify_kanban_notifier.py
"""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

FAILURES: list[str] = []


def check(label: str, condition: object, detail: str = "") -> None:
    if condition:
        print(f"  ok   {label}")
        return
    FAILURES.append(f"{label}{': ' + detail if detail else ''}")
    print(f"  FAIL {label}{': ' + detail if detail else ''}")


import ast  # noqa: E402

import gateway.kanban_watchers_notifier as notifier  # noqa: E402
from gateway.kanban_notifier import (  # noqa: E402
    CONFIG_KEY,
    DEFAULT_LIMIT,
    DEFAULT_WAKE_KINDS,
    RESULT_LIMIT,
    UNDELIVERED_OUTCOME_KINDS,
    _adapter_can_push,
    _load_kanban_config,
    clip_handoff,
    resolve_wake_kinds,
    result_block,
    wake_kinds_for,
)

with open("gateway/kanban_watchers_notifier.py", encoding="utf-8") as _notifier_src:
    NOTIFIER_SOURCE = _notifier_src.read()

_NOTIFIER_TREE = ast.parse(NOTIFIER_SOURCE)
NOTIFICATION_CLASS = "_KanbanNotification"


def method_source(method_name: str) -> str:
    """Source of one ``_KanbanNotification`` method, or ``""`` when it is gone."""
    for node in _NOTIFIER_TREE.body:
        if isinstance(node, ast.ClassDef) and node.name == NOTIFICATION_CLASS:
            for item in node.body:
                if (
                    isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and item.name == method_name
                ):
                    return ast.get_source_segment(NOTIFIER_SOURCE, item) or ""
    return ""


BUILD_WAKE = method_source("build_wake_text")
SEND_PINGS = method_source("_send_pings")
SEND_EVENT = method_source("_send_event")
DELIVER = method_source("deliver")

FAILURE_ONLY = {"wake_on_events": ["gave_up", "crashed", "timed_out", "blocked"]}


def cfg(kanban):
    return lambda: {"kanban": kanban}


class Event:
    def __init__(self, kind):
        self.kind = kind


# --- 1. The wiring resolved ---------------------------------------------------
# Every name is appended in one import trailer, so one of them failing to
# resolve means none of them did — but they are checked separately because the
# failure that matters is per-symbol: a rename in kanban_notifier.py breaks
# exactly one, and the notifier would then raise on the delivery path.
print("import wiring:")
check(
    "the notifier resolved the clip import",
    hasattr(notifier, "_clip_handoff"),
    "the trailer import did not execute",
)
check(
    "the notifier resolved the delivery import",
    hasattr(notifier, "_kanban_handoff_with_result"),
    "the trailer import did not execute",
)
check(
    "the notifier resolved the wake-handoff delivery import",
    hasattr(notifier, "_kanban_wake_handoff_with_result"),
    "the trailer import did not execute",
)
check(
    "the notifier resolved the wake-kinds import",
    hasattr(notifier, "_wake_kinds_for"),
    "the trailer import did not execute",
)
check(
    "the notifier names exactly one kube-agents notifier module",
    NOTIFIER_SOURCE.count("from gateway.kanban_notifier import") == 1,
    "the merged trailer was applied twice, or a retired module is still wired in",
)
check(
    "the retired modules are no longer referenced",
    "gateway.kanban_wake_kinds" not in NOTIFIER_SOURCE
    and "gateway.kanban_result_delivery" not in NOTIFIER_SOURCE,
)

# --- 2. The clip -------------------------------------------------------------
# Upstream hard-sliced the handoff at a fixed width, which on 2026-08-03 turned
# a published ledger link into ".../is" — the delivered message was exactly 200
# characters and `/issues/30` had been cut down to `/is`. Both slices are
# rewritten; the greps prove the text landed, the drive proves the behaviour.
print("handoff clip:")
check(
    "the summary branch clips on a token boundary",
    "wake_handoff = _clip_handoff(payload_summary)" in NOTIFIER_SOURCE,
)
check(
    "the no-summary branch clips on a token boundary",
    "wake_handoff = _clip_handoff(n.task.result)" in NOTIFIER_SOURCE,
)
check(
    "neither of upstream's hard slices survived",
    "_first_line(str(payload_summary), 200)" not in NOTIFIER_SOURCE
    and "_first_line(n.task.result, 160)" not in NOTIFIER_SOURCE,
    "a surviving slice still severs the URL this patch exists to protect",
)

LEDGER_URL = "https://github.com/gke-agentic/adamparco-infra/issues/30"
PRODUCTION_SUMMARY = (
    "Workload Reliability Audit executed successfully: 44 findings (0 critical, "
    "28 major, 16 minor) across 3 clusters. The audit ledger has been updated at "
    + LEDGER_URL
)
check(
    "the production summary that broke now survives whole",
    notifier._clip_handoff(PRODUCTION_SUMMARY) == PRODUCTION_SUMMARY
    and LEDGER_URL in notifier._clip_handoff(PRODUCTION_SUMMARY),
)
check(
    "a URL is dropped rather than severed when the clip does bite",
    "https://" not in notifier._clip_handoff(PRODUCTION_SUMMARY, 200)
    and len(notifier._clip_handoff(PRODUCTION_SUMMARY, 200)) <= 200,
    "a truncated link is a dead link; the whole token has to go",
)
check(
    "lines after the first are no longer discarded",
    notifier._clip_handoff("First line.\nSecond line.\nThird line.").count("\n") == 2,
)

# --- 3. Delivery --------------------------------------------------------------
print("result delivery:")
check(
    "the completion message's tail is built by the patch",
    "handoff = _kanban_handoff_with_result(handoff, n.task)" in NOTIFIER_SOURCE,
    "an appending hook cannot drop the clip the notifier already built",
)

catalogue = "\n".join(f"{i}. cron-job-{i} — 0 {i} * * *" for i in range(1, 10))
block = result_block("Cataloged all 9 cron jobs.", catalogue)
check("a multi-line result survives whole", block.count("\n") >= 9)
check("the last line is delivered", "cron-job-9" in block)
check(
    "a result already shown in the status line is not repeated",
    result_block(catalogue, catalogue) == "",
)
check("an empty result adds nothing", result_block("status", None) == "")

huge = " ".join(f"token{i}" for i in range(20000))
clipped = result_block("status", huge)
check(
    "a runaway result is clipped and says so",
    len(clipped) <= RESULT_LIMIT + 200 and "clipped" in clipped.lower(),
)
check(
    "clipping never severs a URL",
    "https://" not in result_block("s", huge + " https://example.invalid/issues/27", limit=200),
)
check(
    "a dead task row leaves the status line the notifier already built",
    notifier._kanban_handoff_with_result("\nstatus", None) == "\nstatus",
)

# The branch that has no event summary: _fmt_completed builds the status
# line out of a clip of task.result, so the message used to carry the opening
# of the report and then the report. On the 60-line catalogue below, jobs 1 to
# 19 arrived twice.
long_catalogue = "\n".join(
    f"{i}. cron-job-{i} — schedule `0 {i} * * *` — enabled" for i in range(1, 61)
)


class _ClippedTask:
    result = long_catalogue


check(
    "the fixture is over the status line's budget",
    len(long_catalogue) > DEFAULT_LIMIT,
)
no_summary_tail = notifier._kanban_handoff_with_result(
    "\n" + clip_handoff(long_catalogue), _ClippedTask()
)
check(
    "an over-budget report is delivered once rather than clipped and repeated",
    no_summary_tail.count("1. cron-job-1 ") == 1,
    "the clipped status line was kept above the full report",
)
check(
    "the report the reader gets is the whole one",
    "60. cron-job-60" in no_summary_tail,
)
check(
    "no clip marker is left promising text that is already there",
    "[…]" not in no_summary_tail,
)
check(
    "a status line that is not the report gives way to it too",
    "Cataloged all 9" not in notifier._kanban_handoff_with_result(
        "\nCataloged all 9 cron jobs.", _ClippedTask()
    ),
)
check(
    "the wake handoff is promoted on no-send paths by the patch",
    "wake_handoff = _kanban_wake_handoff_with_result(wake_handoff, handoff, n)"
    in NOTIFIER_SOURCE,
    "without this hook, api_server and delivery_mode='wake' drop task.result "
    "whenever a worker also supplies a summary",
)
check(
    "a push notification with send_passive=True keeps the short wake handoff",
    notifier._kanban_wake_handoff_with_result(
        "Cataloged all 9 cron jobs.",
        no_summary_tail,
        type("_PushN", (), {"send_passive": True, "wake_agent": True, "is_push_adapter": True})(),
    )
    == "Cataloged all 9 cron jobs.",
)
check(
    "a non-push notification promotes the full report into wake_handoff",
    "60. cron-job-60"
    in (
        notifier._kanban_wake_handoff_with_result(
            "Cataloged all 9 cron jobs.",
            no_summary_tail,
            type("_ApiN", (), {"send_passive": True, "wake_agent": True, "is_push_adapter": False})(),
        )
        or ""
    ),
)
check(
    "a wake-only subscription promotes the full report into wake_handoff",
    "60. cron-job-60"
    in (
        notifier._kanban_wake_handoff_with_result(
            "Cataloged all 9 cron jobs.",
            no_summary_tail,
            type("_WakeOnlyN", (), {"send_passive": False, "wake_agent": True, "is_push_adapter": True})(),
        )
        or ""
    ),
)
_fmt_ev = SimpleNamespace(payload={"summary": "Cataloged all 9 cron jobs."})
_fmt_push_card = SimpleNamespace(
    head="[kage-management] Kanban t_1",
    title="cron-catalog",
    task=_ClippedTask(),
    platform_str="slack",
    send_passive=True,
    wake_agent=True,
    is_push_adapter=True,
)
_fmt_api_card = SimpleNamespace(
    head="[kage-management] Kanban t_1",
    title="cron-catalog",
    task=_ClippedTask(),
    platform_str="api_server",
    send_passive=True,
    wake_agent=True,
    is_push_adapter=False,
)
check(
    "patched _fmt_completed keeps wake_handoff[1] short on push adapters and promotes task.result on api_server",
    notifier._fmt_completed(_fmt_ev, _fmt_push_card)[1] == "Cataloged all 9 cron jobs."
    and "60. cron-job-60" in (notifier._fmt_completed(_fmt_ev, _fmt_api_card)[1] or ""),
)

# --- 4. The whitelist still covers every kind the notifier knows about --------
# `resolve_wake_kinds` treats DEFAULT_WAKE_KINDS as a whitelist so a typo in
# config cannot be mistaken for a real kind. The cost of that is drift: if a
# base-image bump teaches the notifier a new wake kind, the whitelist silently
# filters it out and an operator listing it gets a warning about an "unknown"
# kind their gateway plainly understands — and, worse, the no-send paths that
# always apply the *whole* default set would stop waking for it. Since
# v2026.9.14 the notifier enumerates the kinds it can describe as the
# module-level `_WAKE_KINDS` tuple (`build_wake_text` orders its `_parts` by
# it), so that tuple is the source of truth to compare against, and each kind
# needs a locale string for the wake text to say anything.
print("whitelist drift:")
check(
    "the notifier calls the helper with both no-send tests",
    'self.d["events"], adapter=self.adapter, passive_delivered=self.send_passive'
    in BUILD_WAKE,
    "adapter= alone is not enough: delivery_mode='wake' skips the text ping on "
    "a push adapter, and narrowing the wake there drops the completion",
)
# Upstream's own gate, kept verbatim by the patch. It answers a different
# question than the narrowing does — "did this subscriber ask to be woken at
# all" versus "is this kind worth a model turn" — and losing it would wake
# notify-only subscribers on every terminal event without changing anything the
# check above can see.
check(
    "and upstream's per-subscription wake gate still wraps it",
    "if self.wake_agent" in BUILD_WAKE,
    "delivery_mode=notify subscribers would be woken anyway",
)
# `send_passive` is upstream's own name for "this mode gets a text ping". The
# anchor above is worthless if the notifier stopped computing it, which is
# exactly what a future upstream refactor of delivery_mode would do.
check(
    "and send_passive is still what upstream derives from delivery_mode",
    'self.send_passive = mode != "wake"' in NOTIFIER_SOURCE,
    "the anchor above would bind a name that no longer means "
    "'a ping was sent'",
)
check(
    "upstream's hardcoded wake set is gone",
    "in _WAKE_KINDS} if self.wake_agent" not in BUILD_WAKE
    and "in _WAKE_KINDS}" not in BUILD_WAKE,
    "a second computation would shadow the configurable one",
)
notifier_kinds = set(getattr(notifier, "_WAKE_KINDS", ()))
check(
    "the notifier's own kind list was located",
    notifier_kinds,
    "gateway.kanban_watchers_notifier._WAKE_KINDS moved; re-derive this check",
)
check(
    "every kind the notifier can describe is in DEFAULT_WAKE_KINDS",
    notifier_kinds <= set(DEFAULT_WAKE_KINDS),
    f"notifier knows {sorted(notifier_kinds - set(DEFAULT_WAKE_KINDS))}, "
    f"which the whitelist would drop as a typo",
)
check(
    "DEFAULT_WAKE_KINDS claims nothing the notifier cannot describe",
    set(DEFAULT_WAKE_KINDS) <= notifier_kinds,
    f"whitelist has {sorted(set(DEFAULT_WAKE_KINDS) - notifier_kinds)} extra",
)
from agent.i18n import t as _t  # noqa: E402

_unworded = [k for k in DEFAULT_WAKE_KINDS if _t(f"gateway.kanban.wake.{k}") in ("", f"gateway.kanban.wake.{k}")]
check(
    "every default wake kind has a locale string for the wake text",
    not _unworded,
    f"{_unworded} would render as a bare key in the creator's synthetic turn",
)

# --- 5. The real config loader is reachable ----------------------------------
# The exact silent no-op this patch is most exposed to. `_load_kanban_config`
# returns None when `hermes_cli.config` cannot be imported or read, and None
# means DEFAULT_WAKE_KINDS on every single delivery — the key stops working and
# nothing distinguishes that from an operator who never set it.
print("real config path:")
subtree = _load_kanban_config(None)
check(
    "hermes_cli.config.load_config is importable and readable",
    isinstance(subtree, dict),
    "the module falls back to upstream on every call; kanban."
    f"{CONFIG_KEY} would be dead config",
)
check(
    "the no-argument path returns a usable set",
    isinstance(resolve_wake_kinds(), tuple)
    and set(resolve_wake_kinds()) <= set(DEFAULT_WAKE_KINDS),
)

# --- 6. The real push-capability probe ---------------------------------------
# `_adapter_can_push` prefers `gateway.wake.adapter_supports_push` and only
# falls back to re-stating its one-line contract when that import fails —
# which is the host-side test condition, not an in-image one. Drive it with the
# two real adapter classes so a `gateway.wake` that moved is caught here rather
# than by a completed card that never gets announced.
print("push capability:")
from gateway.platforms.api_server import APIServerAdapter  # noqa: E402
from gateway.platforms.base import BasePlatformAdapter  # noqa: E402
from gateway.wake import adapter_supports_push  # noqa: E402

check(
    "the api_server adapter is still the non-push one",
    adapter_supports_push(APIServerAdapter) is False,
    "the whole non-push carve-out is predicated on this adapter existing",
)
check("_adapter_can_push agrees on api_server", _adapter_can_push(APIServerAdapter) is False)
check("_adapter_can_push agrees on the base adapter", _adapter_can_push(BasePlatformAdapter) is True)
check(
    "an adapter that does not declare the flag counts as push",
    _adapter_can_push(object()) is True,
    "reading it as non-push restores the redundant turn on every Slack card",
)

# --- 7. The decision the notifier actually makes ------------------------------
print("wake decision:")
completed = [Event("completed"), Event("commented")]
mixed = [Event("completed"), Event("crashed")]

check(
    "an unset key behaves exactly like upstream",
    wake_kinds_for(completed, cfg({}), adapter=BasePlatformAdapter) == {"completed"},
)
check(
    "a delivered completion costs no turn on a push adapter",
    wake_kinds_for(completed, cfg(FAILURE_ONLY), adapter=BasePlatformAdapter) == set(),
    "this is the 5.9s / 32,460-token hop the patch exists to remove",
)
check(
    "a failure in the same batch still wakes the creator",
    wake_kinds_for(mixed, cfg(FAILURE_ONLY), adapter=BasePlatformAdapter) == {"crashed"},
)
check(
    "a non-push adapter still wakes on completion",
    wake_kinds_for(completed, cfg(FAILURE_ONLY), adapter=APIServerAdapter) == {"completed"},
    "on api_server the wake self-post IS the delivery; narrowing loses the answer",
)
check(
    "even an explicit empty list cannot silence the non-push path",
    wake_kinds_for(completed, cfg({"wake_on_events": []}), adapter=APIServerAdapter)
    == {"completed"},
)
# The second no-send path, and the one that looks like the first case above
# rather than the two before it: a push adapter, so `_adapter_can_push` is True
# and the adapter carve-out does not fire. Only `passive_delivered` separates
# "the ping already said it" from "the wake is all there is".
check(
    "a wake-only subscription still wakes on completion",
    wake_kinds_for(
        completed, cfg(FAILURE_ONLY), adapter=BasePlatformAdapter, passive_delivered=False
    )
    == {"completed"},
    "delivery_mode='wake' skips the text ping, so narrowing the wake away "
    "delivers the card to nobody and then advances the cursor past it",
)
check(
    "and an explicit empty list cannot silence that path either",
    wake_kinds_for(
        completed,
        cfg({"wake_on_events": []}),
        adapter=BasePlatformAdapter,
        passive_delivered=False,
    )
    == {"completed"},
)
check(
    "the default is the delivered case, so a caller that predates the mode "
    "keeps narrowing",
    wake_kinds_for(completed, cfg(FAILURE_ONLY), adapter=BasePlatformAdapter) == set(),
)
# The review-flow kinds are governed by the key like every other kind: the
# deployed config lists the four failure kinds, so on a push adapter a review
# handoff does not wake the creator. Section 9 checks that it is then left
# unrecorded rather than noted as "already delivered".
review = [Event("review_requested")]
check(
    "a review request does not wake the creator under the four-kind config",
    wake_kinds_for(review, cfg(FAILURE_ONLY), adapter=BasePlatformAdapter) == set(),
    "wake_on_events governs all eight kinds on the ping-then-wake path",
)
check(
    "no review-flow kind wakes under an explicit empty list on a push adapter",
    all(
        wake_kinds_for([Event(kind)], cfg({"wake_on_events": []}), adapter=BasePlatformAdapter)
        == set()
        for kind in UNDELIVERED_OUTCOME_KINDS
    ),
)
check(
    "every review-flow kind wakes on the api_server path",
    all(
        wake_kinds_for([Event(kind)], cfg(FAILURE_ONLY), adapter=APIServerAdapter) == {kind}
        for kind in UNDELIVERED_OUTCOME_KINDS
    ),
    "there the wake self-post is the only delivery",
)
check(
    "a review request listed in the key wakes on a push adapter",
    wake_kinds_for(review, cfg({"wake_on_events": ["review_requested"]}),
                   adapter=BasePlatformAdapter) == {"review_requested"},
)
check(
    "the review-flow kinds are all kinds upstream wakes for",
    set(UNDELIVERED_OUTCOME_KINDS) <= notifier_kinds,
    f"UNDELIVERED_OUTCOME_KINDS={UNDELIVERED_OUTCOME_KINDS!r} upstream={sorted(notifier_kinds)!r}",
)

# --- 8. Failure posture -------------------------------------------------------
print("fail-soft posture:")


def raising():
    raise RuntimeError("config unreadable")


check(
    "an unreadable config still wakes on a crash",
    resolve_wake_kinds(raising) == DEFAULT_WAKE_KINDS,
    "failing closed would mean a crashed card silently never escalating",
)
check(
    "a config of the wrong shape still wakes on a crash",
    resolve_wake_kinds(lambda: "not a mapping") == DEFAULT_WAKE_KINDS,
)
check(
    "a value of the wrong shape still wakes on a crash",
    resolve_wake_kinds(cfg({"wake_on_events": {"crashed": True}})) == DEFAULT_WAKE_KINDS,
)
check(
    "an unknown kind is dropped rather than trusted",
    resolve_wake_kinds(cfg({"wake_on_events": ["crashed", "compleeted"]})) == ("crashed",),
)

# --- 9. The suppressed completion is recorded on the creator's session --------
# Section 7's narrowing is only safe because of this one, and this one is the
# most silent thing in the patch: it writes into gateway state that nothing else
# in the build reads back, so a marker parked on the wrong key, a session store
# that no longer exposes the reverse lookup, or a run_turn_runner.py that stopped draining
# the sidecar notes all produce *exactly* what the unpatched gateway produced —
# a creator whose transcript never learns the card finished. That is the 9m46s
# of dead wait on task t_a8f58a2a, and no exception is raised anywhere along the
# way. So the whole chain is driven on real objects rather than described.
print("suppressed-completion marker:")
import threading  # noqa: E402
from datetime import datetime, timezone  # noqa: E402

from gateway.kanban_notifier import (  # noqa: E402
    NOTE_SIGNATURE,
    completion_note,
    note_suppressed_completion,
    suppressed_kinds,
)
from gateway.run import GatewayRunner  # noqa: E402
from gateway.session import SessionEntry, SessionStore  # noqa: E402
from agent.turn_context import consume_gateway_turn_context_notes  # noqa: E402

check(
    "the notifier resolved the marker import",
    hasattr(notifier, "_kanban_note_suppressed"),
    "the trailer import did not execute",
)
check(
    "the marker is called exactly once",
    NOTIFIER_SOURCE.count("_kanban_note_suppressed(") == 1,
    "a second call would announce the same card twice on one turn",
)
check(
    "the marker is called with everything it names the card by",
    'self.runner, self.d["events"], self.wake_kinds, task, sub, self.board_slug,'
    in BUILD_WAKE,
)
_wake_at = BUILD_WAKE.find(
    'self.d["events"], adapter=self.adapter, passive_delivered=self.send_passive'
)
_note_at = BUILD_WAKE.find("_kanban_note_suppressed(")
check(
    "the marker runs after the wake set it reports on",
    0 <= _wake_at < _note_at,
    "it subtracts the wake set from what upstream would have woken for",
)
# deliver() is the only caller of build_wake_text(), and it calls it after
# _send_pings() returned True and before this delivery's unsub — which is what
# makes "its result was already delivered to this conversation" true when the
# note is written, and keeps the subscription row alive while it is.
check(
    "the marker runs once every ping has been sent and before the unsub",
    0
    <= DELIVER.find("self._send_pings()")
    < DELIVER.find("self.build_wake_text()")
    < DELIVER.find("await self.unsub()"),
    "deliver() was reordered; re-derive the wake anchor",
)

# The reverse lookup. task.session_id is a persisted session *id*; per-turn
# state is keyed by the session *key*. Writing to the id would be a no-op that
# nothing anywhere reports.
check(
    "the session store still exposes the id→key lookup",
    callable(getattr(SessionStore, "lookup_by_session_id", None)),
    "without it the marker cannot find the creator and silently writes nothing",
)
check(
    "SessionEntry still carries the session key",
    "session_key" in getattr(SessionEntry, "__dataclass_fields__", {}),
)
for _name in (
    "_set_pending_turn_sidecar_notes",
    "_consume_pending_turn_sidecar_notes",
    "_peek_session_state",
):
    check(
        f"the gateway still has {_name}",
        callable(getattr(GatewayRunner, _name, None)),
    )

# The two links between the note being staged and the model seeing it. Neither
# is reachable from here without booting a turn, and either one going away turns
# the marker into a write nobody reads.
# v2026.9.14 moved the turn runner out of run.py; the drain now reads
# ``runner._consume_pending_turn_sidecar_notes(ctx.session_key)`` there.
RUN_SOURCE = open("gateway/run_turn_runner.py").read()
TURN_CONTEXT_SOURCE = open("agent/turn_context.py").read()
check(
    "run_turn_runner.py still drains the staged notes onto the agent",
    "_gateway_turn_context_notes = " in RUN_SOURCE
    and "_consume_pending_turn_sidecar_notes(ctx.session_key)" in RUN_SOURCE,
    "staged notes would accumulate on the session and never reach a turn",
)
check(
    "turn_context.py still delivers them on the user message",
    "consume_gateway_turn_context_notes(agent)" in TURN_CONTEXT_SOURCE,
    "the agent-side copy would be set and never read",
)

# --- the round trip, on the real classes -------------------------------------
# Bare instances: GatewayRunner._sessions_map is explicitly written to support
# runners built via object.__new__, and SessionStore.lookup_by_session_id needs
# only the lock and the entries dict once _loaded short-circuits the disk read.
CREATOR_ID = "20260808_190725_6714054d"
CREATOR_KEY = "agent:main:slack:dm:T0BLH2UB516:D0BKGRBM6RH:1786216044.637229"
NOW = datetime.now(timezone.utc)

store = object.__new__(SessionStore)
store._lock = threading.Lock()  # what SessionStore.__init__ builds
store._loaded = True  # short-circuits _ensure_loaded_locked's disk read
store._entries = {
    CREATOR_KEY: SessionEntry(
        session_key=CREATOR_KEY, session_id=CREATOR_ID, created_at=NOW, updated_at=NOW,
    )
}
runner = object.__new__(GatewayRunner)
runner.session_store = store


class _Card:
    id = "t_a8f58a2a"
    session_id = CREATOR_ID
    title = "List configured cron jobs"
    status = "done"


SUB = {"task_id": "t_a8f58a2a", "chat_id": "D0BKGRBM6RH"}
COMPLETED = [Event("completed")]

check(
    "the completion the narrowing dropped is the one recorded",
    suppressed_kinds(COMPLETED, wake_kinds_for(COMPLETED, cfg(FAILURE_ONLY),
                                               adapter=BasePlatformAdapter)) == {"completed"},
)
check(
    "a card whose wake still fires is not double-announced",
    suppressed_kinds(COMPLETED, wake_kinds_for(COMPLETED, cfg({}),
                                               adapter=BasePlatformAdapter)) == set(),
)
REVIEW = [Event("review_requested")]
REVIEW_WOKEN = wake_kinds_for(REVIEW, cfg(FAILURE_ONLY), adapter=BasePlatformAdapter)
check(
    "a review request the config does not wake for is not reported as suppressed",
    REVIEW_WOKEN == set() and suppressed_kinds(REVIEW, REVIEW_WOKEN) == set(),
    "the note would tell the creator the result was already delivered while "
    "the card waits in `review` for its decision",
)
check(
    "and no note is staged for it",
    note_suppressed_completion(runner, REVIEW, REVIEW_WOKEN, _Card(), SUB, "") is False,
)
check(
    "the marker was staged on the creator's session",
    note_suppressed_completion(runner, COMPLETED, set(), _Card(), SUB, "") is True,
    "the report reached the user and nothing told the agent",
)
check(
    "it landed on the session key, not the session id",
    runner._peek_session_state(CREATOR_KEY) is not None
    and runner._peek_session_state(CREATOR_ID) is None,
)

# Exactly what gateway/run_turn_runner.py does at the top of the creator's next turn.
staged = runner._consume_pending_turn_sidecar_notes(CREATOR_KEY)
check("the next turn reads back one note", len(staged) == 1, f"got {staged!r}")
check(
    "the note names the card and contradicts 'still running'",
    staged and "t_a8f58a2a" in staged[0] and "NOT still running" in staged[0],
    staged[0] if staged else "nothing was staged",
)
check(
    "the note does not ask the agent to re-post what the user can see",
    staged and "already delivered" in staged[0],
)
check(
    "the marker is one-shot at the session",
    runner._consume_pending_turn_sidecar_notes(CREATOR_KEY) == [],
    "a note replayed every turn would re-announce a card the agent reported",
)


class _Agent:
    pass


note_suppressed_completion(runner, COMPLETED, set(), _Card(), SUB, "")
agent = _Agent()
agent._gateway_turn_context_notes = "\n\n".join(
    runner._consume_pending_turn_sidecar_notes(CREATOR_KEY)
)
delivered = consume_gateway_turn_context_notes(agent)
check(
    "the note survives into the turn's user-message sidecar",
    "t_a8f58a2a" in delivered,
    "the real consume_gateway_turn_context_notes dropped it",
)
check(
    "and is one-shot there too",
    consume_gateway_turn_context_notes(agent) == "",
)

# --- the marker's failure posture --------------------------------------------
# Everything here is layered on top of a delivery that already succeeded, so
# every failure has to degrade to today's behaviour rather than raise into a
# loop that would rewind the claim and re-send the report.
class _Exploding:
    id = "t_a8f58a2a"
    title = "boom"
    status = "done"

    @property
    def session_id(self):
        raise RuntimeError("session row unreadable")


check(
    "a card the marker cannot read does not break the delivery",
    note_suppressed_completion(runner, COMPLETED, set(), _Exploding(), SUB, "") is False,
)
check(
    "a card with no creator session records nothing",
    note_suppressed_completion(runner, COMPLETED, set(), object(), SUB, "") is False,
    "cron and CLI cards have no gateway session to tell",
)
check(
    "a runner with no session store records nothing",
    note_suppressed_completion(object(), COMPLETED, set(), _Card(), SUB, "") is False,
)

# Upstream's own notes share the list, and one of them tells the agent its
# history was reset. A blind assignment would drop it.
RESET = "[System note: The user's previous session expired due to inactivity.]"
runner._set_pending_turn_sidecar_notes(CREATOR_KEY, [RESET])
note_suppressed_completion(runner, COMPLETED, set(), _Card(), SUB, "")
both = runner._consume_pending_turn_sidecar_notes(CREATOR_KEY)
check(
    "an upstream note staged in the same instant is not clobbered",
    RESET in both and any(n.startswith(NOTE_SIGNATURE) for n in both),
    f"got {both!r}",
)
check(
    "the note is small enough to be cheaper than the wake it replaces",
    len(completion_note("t_a8f58a2a", title=_Card.title, status="done",
                        kinds={"completed"})) < 600,
    "the wake it replaces cost 32,460 input tokens; this must stay trivial",
)

# --- 10. The report is keyed to the thread it was posted in -------------------
# The reply half of the same delivery. The notifier posts the report into a chat
# thread; `incident_context` puts it back in front of the agent when someone
# replies there, looking it up by (chat_id, thread_id). Nothing in the build
# reads the row back, and nothing in the delivery notices it is missing, so
# every failure here presents as a user replying "apply" — with or without an
# option letter — and getting an agent that has never seen the report they are
# answering. Drive it with the opener's `open` stubbed: there is
# no session-KV server inside the build, and what is being verified is the
# request this code makes, not the server's answer to it.
print("incident row:")
import urllib.request as _urllib_request  # noqa: E402

from gateway.kanban_notifier import (  # noqa: E402
    SESSION_KV_URL,
    actionable_report,
    store_incident_report,
)

check(
    "the notifier resolved the incident import",
    hasattr(notifier, "_kanban_store_incident"),
    "the trailer import did not execute",
)
check(
    "the incident call was emitted exactly once",
    NOTIFIER_SOURCE.count("_kanban_store_incident(") == 1,
)
check(
    "it is called with this event and the address the report went to",
    "_kanban_store_incident(ev, self.task, self.sub, posted=self.send_passive)"
    in SEND_PINGS,
    "`sub` is the row kanban_event_routing substituted the chat route into, and "
    "any other source of chat_id is the undeliverable api_server one; `ev` "
    "rather than self.d[\"events\"] because _send_pings is the per-event loop, "
    "so the delivery\'s kind set would store the row on its `commented` event "
    "before the `completed` one had sent the report",
)
# `_send_res = await _progress_deliver(` is the one place this loop puts text in
# the thread, for every event kind including the terminal one. Upstream spells
# it `await adapter.send(`; apply_kanban_progress_lines.py rewrote it earlier in
# this same build, and the Dockerfile greps for the patched form, so this is a
# pinned literal rather than a guess about upstream. Checked for presence before
# it is compared: an anchor that moved makes `find` return -1, and the ordering
# check alone would report that as "the row is written before the report", which
# sends the next reader after a bug that is not there.
_send_at = NOTIFIER_SOURCE.find("_send_res = await _progress_deliver(")
check(
    "the send this ordering is measured against is still there",
    _send_at >= 0 and "_send_res = await _progress_deliver(" in SEND_EVENT,
    "kanban_watchers_notifier.py no longer sends through _progress_deliver in "
    "_send_event; re-derive this anchor before trusting the ordering check below",
)
# _send_event is the send; _send_pings awaits it per event and the incident
# call follows that await inside the same try, so a send that raised never
# reaches it.
check(
    "the row is written after the report was sent",
    0 <= SEND_PINGS.find("await self._send_event(ev, msg)") < SEND_PINGS.find("_kanban_store_incident("),
    "a row claiming the reader has a report they were never shown",
)
check(
    "the row is written before this delivery's unsub",
    0 <= DELIVER.find("self._send_pings()") < DELIVER.find("await self.unsub()"),
    "the subscription carrying chat_id/thread_id is deleted there",
)

# The gate. POST /v1/incidents keeps the notifier's FIRST report per thread
# (taking over only a row that names no source), so a row written for a card
# that has nothing to apply is not a
# wasted row — it is the row a later real report cannot replace, for the whole
# of the table's 14-day TTL.
TRIAGE = (
    "## What's wrong\n\nThe `checkout` deployment cannot schedule.\n\n"
    "## Why\n\nEvery node has 4Gi allocatable and the pod requests 8Gi.\n\n"
    "## What to do\n\n"
    "- **Option A (Right-size the request):** drop it to 2Gi.\n"
    "- **Option B (Add a larger node pool):** create an e2-standard-8 pool.\n"
    "- ✅ **Recommended: Option A**\n"
)
check("a triage report earns a row", actionable_report(TRIAGE) is True)
check(
    "so does one proposing a single unlettered fix",
    actionable_report(
        "## What to do\n\n"
        "- **Proposed fix (Right-size the request):** drop it to 2Gi.\n"
        "- **To authorize:** reply **'apply'** to open a GitOps Pull Request "
        "with this fix.\n"
    )
    is True,
    "the template drops the letter when there is one fix, so the call to "
    "action is the only thing left under the heading to recognise it by",
)
check(
    "however the call to action is emphasised",
    all(
        actionable_report(
            "## What to do\n\n"
            "- **Proposed fix (Right-size the request):** drop it to 2Gi.\n"
            "- %s reply **'apply'**.\n" % label
        )
        is True
        for label in ("**To authorize**:", "*To authorize*:", "__To authorize__:")
    ),
    "the template puts the colon inside the emphasis, but an agent moves it as "
    "readily as not; the unlettered shape has no option letter to fall back on",
)
check(
    "a status line does not",
    actionable_report("Checked all 14 clusters. No drift found.") is False,
    "it would shadow the next real report in that thread until the TTL expires",
)
check(
    "a What-to-do section with neither an option nor a call to action does not",
    actionable_report("## What to do\n\n- Restart the pod.\n") is False,
)
check(
    "nor one whose only lettered option is quoted above the heading",
    actionable_report(
        "## Why\n\nThe fix applied as Option A last week has regressed.\n\n"
        "## What to do\n\n- Escalate to the service owner.\n"
    )
    is False,
    "the search starts at the heading, not at the top of the report",
)
check(
    "and neither does an empty result",
    not any(actionable_report(x) for x in (None, "", "   ")),
)

_posted: list[object] = []


class _StubResponse:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _capture(request, timeout=None):
    _posted.append(request)
    return _StubResponse()


def _raise(request, timeout=None):
    raise OSError("connection refused")


SUB_THREADED = {
    "task_id": "t_a8f58a2a",
    "chat_id": "D0BKGRBM6RH",
    "thread_id": "1786216044.637229",
}


class _Reported:
    id = "t_a8f58a2a"
    result = TRIAGE


class _UnreadableResult:
    id = "t_a8f58a2a"

    @property
    def result(self):
        raise RuntimeError("task row unreadable")


# The build has no SESSION_KV_API_KEY -- it is a per-pod secret the operator
# injects at deploy time -- and `_post_incident` reads the environment on every
# call, so an unset key is a request with no `Authorization` header rather than
# an error. That is the right runtime behaviour (the server 401s, the notifier
# logs a warning, the delivery survives) and it is exactly the shape the check
# below is meant to catch, so the value has to be supplied here or the check
# only ever measures the build sandbox.
#
# `_post_incident` posts through its own opener, so the stand-ins replace
# `OpenerDirector.open`. `staticmethod` keeps the opener out of their arguments.
_real_open = _urllib_request.OpenerDirector.open
_real_key = os.environ.get("SESSION_KV_API_KEY")
try:
    os.environ["SESSION_KV_API_KEY"] = "verify-token"
    _urllib_request.OpenerDirector.open = staticmethod(_capture)
    _stored = store_incident_report(Event("completed"), _Reported(), SUB_THREADED)
    check("a completed triage report is posted", _stored is True)
    check(
        "to the session-KV server on loopback",
        _posted and _posted[0].full_url == f"{SESSION_KV_URL}/v1/incidents",
        _posted[0].full_url if _posted else "nothing was posted",
    )
    check("as a POST", _posted and _posted[0].get_method() == "POST")
    if _posted:
        import json as _json  # noqa: E402

        _body = _json.loads(_posted[0].data.decode())
        check(
            "keyed on the thread the report was delivered to",
            _body.get("chat_id") == "D0BKGRBM6RH"
            and _body.get("thread_id") == "1786216044.637229",
            f"got {_body.get('chat_id')!r}/{_body.get('thread_id')!r}",
        )
        check(
            "carrying the options the reply will name",
            "Option B (Add a larger node pool)" in _body.get("report", ""),
            "a report stored without its options answers nothing",
        )
        check(
            "and no longer than what the reader was shown",
            len(_body.get("report", "")) <= RESULT_LIMIT,
        )
    check(
        "the request is authenticated",
        _posted and (_posted[0].get_header("Authorization") or "").startswith("Bearer "),
        "every /v1/incidents route requires the pod's SESSION_KV_API_KEY; "
        "without it the POST 401s and this code swallows it as a warning",
    )

    _posted.clear()
    check(
        "a card with nothing to apply posts nothing",
        store_incident_report(Event("completed"), _ClippedTask(), SUB_THREADED) is False
        and not _posted,
    )
    check(
        "a non-terminal event posts nothing",
        store_incident_report(Event("commented"), _Reported(), SUB_THREADED) is False
        and not _posted,
    )
    check(
        "a wake-only subscription posts nothing",
        store_incident_report(
            Event("completed"), _Reported(), SUB_THREADED, posted=False
        )
        is False
        and not _posted,
        "delivery_mode=\"wake\" puts no message in the thread, so there is no "
        "delivered report to key to it",
    )
    check(
        "an unthreaded delivery posts nothing",
        store_incident_report(
            Event("completed"),
            _Reported(),
            {"task_id": "t_a8f58a2a", "chat_id": "D0BKGRBM6RH"},
        )
        is False
        and not _posted,
        "the by-thread lookup needs both halves; there is no row to write",
    )
    check(
        "a card the store cannot read does not break the delivery",
        store_incident_report(Event("completed"), _UnreadableResult(), SUB_THREADED) is False
        and not _posted,
    )

    _urllib_request.OpenerDirector.open = staticmethod(_raise)
    check(
        "a session-KV server that is down does not break the delivery",
        store_incident_report(Event("completed"), _Reported(), SUB_THREADED) is False,
        "raising here rewinds the notifier cursor and re-posts a report the "
        "user has already read",
    )
finally:
    _urllib_request.OpenerDirector.open = _real_open
    if _real_key is None:
        os.environ.pop("SESSION_KV_API_KEY", None)
    else:
        os.environ["SESSION_KV_API_KEY"] = _real_key

# --- 11. The completion message and KAGE_SLACK_UX ------------------------------
# gateway/slack_ux_reactions.py is installed later in the build than this
# verifier runs, so here the flag reads as off whatever the environment says:
# what this proves is the wiring, and that the message is still upstream's.
# The flag-on text is covered by test_kanban_notifier.py.
print("completion message:")
from types import SimpleNamespace  # noqa: E402

check(
    "the notifier resolved the completion-text import",
    hasattr(notifier, "_kanban_completion_text"),
    "the trailer import did not execute",
)
check(
    "the completion message is built by the patch",
    "return _kanban_completion_text(n.head, n.title, handoff, n.platform_str)"
    in NOTIFIER_SOURCE,
)
_completion_event = SimpleNamespace(payload={"summary": "Both pods are up."})
for _platform in ("slack", "google_chat"):
    _completion_card = SimpleNamespace(
        head="[kage-management] Kanban t_1", title="checkout-gateway",
        task=None, platform_str=_platform,
    )
    check(
        f"a {_platform} completion is upstream's message with the flag off",
        notifier._fmt_completed(_completion_event, _completion_card)[0]
        == "✔ [kage-management] Kanban t_1 done — checkout-gateway\nBoth pods are up.",
    )

# --- 12. A failure held for the wake is still told when the wake fails ------
# Drives the real, patched ``_KanbanNotification.deliver()`` -- the real
# ``_send_pings`` and its ping checkpoint, the real ``_send_event`` routed
# through ``kanban_progress_lines``, the real wake gate and failure accounting
# -- with only the transport faked: the adapter, the wake itself, the cursor
# ops, and ``gateway.slack_ux_reactions``, which is installed later in the build
# and so is stood in here with the flag on. What it proves is that a held
# failure line is not lost to a failed wake: with the flag on, a Slack failure
# the wake was expected to explain posts nothing when the wake lands, and posts
# its line exactly once when the wake raises, however many retries follow.
print("held failure lines:")
import asyncio  # noqa: E402
import types  # noqa: E402

import gateway as _gateway_pkg  # noqa: E402

check(
    "the notifier resolved the held-lines import",
    hasattr(notifier, "_kanban_tell_unexplained"),
    "the trailer import did not execute",
)


class _HeldAdapter:
    def __init__(self):
        self.sent = []

    async def send(self, chat_id, content, metadata=None):
        self.sent.append(content)
        return SimpleNamespace(success=True, message_id=f"m{len(self.sent)}")


class _HeldRunner:
    def __init__(self):
        self.wakes = 0

    def _kanban_sub_op(self, board, op, sub, **kwargs):
        if op == "record_notify_ping":
            sub["last_ping_event_id"] = kwargs["event_id"]


class _HeldNotification(notifier._KanbanNotification):
    async def wake(self):
        self.runner.wakes += 1
        outcome = self.runner.wake_outcomes.pop(0)
        if outcome is not None:
            raise outcome

    async def rewind(self):
        pass

    async def advance(self):
        pass

    async def unsub(self):
        pass


def _held_run(flag, wake_outcomes):
    """Tick a gave_up delivery once per wake outcome; return (sends, wakes)."""
    reactions = types.ModuleType("gateway.slack_ux_reactions")
    reactions.enabled = lambda: flag

    async def _settle(adapter, sub, kind, board=None):
        return None

    reactions.settle_delegated = _settle
    real_route = notifier._adapter_for_subscription
    adapter, runner, fail_counts = _HeldAdapter(), _HeldRunner(), {}
    runner.wake_outcomes = list(wake_outcomes)
    sub = {
        "task_id": "t_held", "platform": "slack", "chat_id": "C1", "thread_id": "1.2",
        "delivery_mode": "notify+wake",
    }
    event = SimpleNamespace(id=7, kind="gave_up", payload={"reason": "retries exhausted"})
    real_module = sys.modules.get("gateway.slack_ux_reactions")
    real_attr = getattr(_gateway_pkg, "slack_ux_reactions", None)
    sys.modules["gateway.slack_ux_reactions"] = reactions
    _gateway_pkg.slack_ux_reactions = reactions
    notifier._adapter_for_subscription = lambda *args: adapter
    try:
        for _ in wake_outcomes:
            delivery = _HeldNotification(
                runner, {"sub": sub, "task": None, "events": [event], "board": None, "cursor": 7},
                platform_cls=lambda name: name, sub_fail_counts=fail_counts,
            )
            asyncio.run(delivery.deliver())
    finally:
        notifier._adapter_for_subscription = real_route
        if real_module is None:
            sys.modules.pop("gateway.slack_ux_reactions", None)
        else:
            sys.modules["gateway.slack_ux_reactions"] = real_module
        if real_attr is None:
            vars(_gateway_pkg).pop("slack_ux_reactions", None)
        else:
            _gateway_pkg.slack_ux_reactions = real_attr
    return adapter.sent, runner.wakes


# The applier pins the binding's text inside the def; this builds a
# notification through whatever constructor Python actually runs, so an
# __init__ replaced or wrapped from outside the def is caught too.
try:
    _built = notifier._KanbanNotification(
        _HeldRunner(),
        {"sub": {"task_id": "t_built", "platform": "Slack", "chat_id": "C1"}, "task": None, "board": None},
        platform_cls=lambda name: name, sub_fail_counts={},
    )
    check(
        "a constructed notification carries the platform_str the completion call reads",
        getattr(_built, "platform_str", None) == "slack",
        f"platform_str is {getattr(_built, 'platform_str', '<unset>')!r}",
    )
except Exception as exc:  # noqa: BLE001 -- report, do not crash past the summary
    check("_KanbanNotification constructs", False, repr(exc))

try:
    _sent, _wakes = _held_run(True, [None])
    check(
        "flag on: a failure whose wake lands posts nothing and wakes once",
        (_sent, _wakes) == ([], 1),
        f"sent {_sent!r}, woke {_wakes}",
    )
    _sent, _wakes = _held_run(True, [RuntimeError("profile gone"), RuntimeError("again"), None])
    check(
        "flag on: a failure whose wake raises posts its line exactly once, without the card id",
        len(_sent) == 1 and "gave up" in _sent[0] and "t_held" not in _sent[0] and _wakes == 3,
        f"sent {_sent!r}, woke {_wakes}",
    )
    _sent_off, _ = _held_run(False, [None])
    check(
        "flag off: the failure line posts as upstream's",
        len(_sent_off) == 1 and "t_held" in _sent_off[0],
        f"sent {_sent_off!r}",
    )
except Exception as exc:  # noqa: BLE001 -- report, do not crash past the summary
    check("the patched deliver() ran", False, repr(exc))

# --- 13. Blocked-card wake reason ---------------------------------------------
print("blocked-card wake reason:")
from gateway.kanban_notifier import (  # noqa: E402
    BLOCK_REASON_MAX_CHARS,
    ELLIPSIS,
    append_block_reason,
)

check(
    "the notifier resolved the block-reason import",
    hasattr(notifier, "_kanban_append_block_reason"),
    "the trailer import did not execute",
)
check(
    "the block-reason helper is called exactly once",
    NOTIFIER_SOURCE.count("_kanban_append_block_reason(") == 1,
    "a second call would duplicate the block-reason hook",
)
_block_reason_at = BUILD_WAKE.find("_kanban_append_block_reason(")
_guidance_at = BUILD_WAKE.find('t("gateway.kanban.wake.guidance")')
check(
    "the block-reason helper runs before the wake guidance footer",
    0 <= _block_reason_at < _guidance_at,
    "Reason: must sit ahead of the guidance footer so web-console and the agent see it",
)
_blocked_ev = SimpleNamespace(
    kind="blocked", payload={"reason": "NO_REGISTERED_REPO: repo missing"}
)
_with_reason = append_block_reason([_blocked_ev], {"blocked"}, "[kanban] Task t_1 blocked.")
check(
    "blocked wake appends Reason: <reason>",
    _with_reason == "[kanban] Task t_1 blocked.\nReason: NO_REGISTERED_REPO: repo missing",
    f"got {_with_reason!r}",
)
_unchanged = append_block_reason([_blocked_ev], {"completed"}, "[kanban] Task t_1 completed.")
check(
    "non-blocked wake leaves synth unchanged",
    _unchanged == "[kanban] Task t_1 completed.",
    f"got {_unchanged!r}",
)
_long_ev = SimpleNamespace(
    kind="blocked",
    payload={"reason": "START " + "word " * (BLOCK_REASON_MAX_CHARS // 4)},
)
_clipped = append_block_reason([_long_ev], {"blocked"}, "hdr")
check(
    "long block reason clips at BLOCK_REASON_MAX_CHARS keeping the start",
    _clipped.startswith("hdr\nReason: START ")
    and _clipped.endswith(ELLIPSIS)
    and len(_clipped.split("\nReason: ", 1)[1]) <= BLOCK_REASON_MAX_CHARS,
    f"len={len(_clipped)}",
)
try:
    _blocked_n = notifier._KanbanNotification(
        _HeldRunner(),
        {
            "sub": {
                "task_id": "t_blocked_verify",
                "platform": "api_server",
                "chat_id": "sess_1",
                "delivery_mode": "notify+wake",
            },
            "task": SimpleNamespace(
                id="t_blocked_verify",
                title="Open PR",
                assignee="platform",
                session_id="sess_1",
                result=None,
            ),
            "events": [_blocked_ev],
            "board": "default",
            "cursor": 1,
        },
        platform_cls=lambda name: name,
        sub_fail_counts={},
    )
    _blocked_n.build_wake_text()
    _synth_text = getattr(_blocked_n, "synth", "") or ""
    _reason_idx = _synth_text.find("\nReason: NO_REGISTERED_REPO: repo missing")
    _guide_idx = _synth_text.find("\n\n")
    check(
        "patched build_wake_text() includes Reason: ahead of the guidance footer",
        _reason_idx > 0 and (_guide_idx < 0 or _reason_idx < _synth_text.rfind("\n\n")),
        f"synth={_synth_text!r}",
    )
except Exception as exc:  # noqa: BLE001 -- report, do not crash past the summary
    check("patched build_wake_text() ran for blocked event", False, repr(exc))

print()
if FAILURES:
    print(f"verify_kanban_notifier: {len(FAILURES)} check(s) FAILED")
    for f in FAILURES:
        print(f"  - {f}")
    sys.exit(1)
print("verify_kanban_notifier: all checks passed")
