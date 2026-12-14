"""Refuse "done" on a fleet-audit card whose run published no ledger.

Installed into the image at ``/opt/hermes/tools/kanban_audit_ledger.py`` and
wired into ``tools/kanban_tools.py`` by
``deploy/docker/patches/apply_kanban_audit_ledger.py``.

Why
---
A fleet-audit stream publishes its report as a ledger issue:
``audit_report.py start`` opens the run and prints one JSON line with
``workspace`` and ``findings_path``, and ``finish`` publishes it and prints one
JSON line with ``status`` and ``issue_url``. The skill says a card whose audit
produced no ledger must not close ``done`` (``fleet-audit/references/on-demand.md``), but
that is an instruction only. Issue #2856 measured the cost: on the
``compliance-rbac-overgrant`` case more than half of the repetitions closed
the card with a chat summary ("audit complete, 24 findings") and no ledger.
The worker ran ``start``, then stopped when ``collect.py`` timed out, or ran
``finish`` and did not read its rejection, or started ``finish`` in the
background and never read it, and then called ``kanban_complete`` anyway. The
user was told the audit was done, sometimes that the ledger was published, and
no issue existed.

What this changes
-----------------
At ``kanban_complete`` the gate reads this card's own worker session from
Hermes's session store and looks in the tool outputs, in order, for the result
lines of ``start`` and ``finish``. It reads the result lines, not the exit
codes, so a chained command neither hides a run nor ends one; a grep of the
skill prints no result line. Only the output of a terminal or
``execute_code`` call that runs ``audit_report.py``, or of a
``process_manage`` read-back of a background job that such a call started, or
of Hermes's completion notice for such a job (a ``user`` row that holds that
one notice and nothing joined to it), is read, so a line that only looks like a result line, in the output of a
separate ``kubectl`` call (foreground or background) or a session search,
neither ends a run nor puts its URL in chat. A result line that repeats with the same tool call id is ignored,
because Hermes's in-place compaction stores a copy of the rows it keeps, ids
and content unchanged, after the rows it archives.

* No ``start`` result line: not an audit run. Nothing changes.
* Every ``start`` has a ``finish`` result line after it: accepted. Each ledger
  URL a ``finish`` printed that ``result`` does not contain is appended (a
  stream run once per repository prints one per repository). A null
  ``issue_url`` (``NO_FORGE``, ``STORE_LEDGER``, or a ``CLEAN`` run with no earlier ledger) has
  no URL to give.
* The last ``start`` has no ``finish`` result line after it: refused once,
  with the next step. The submitted ``result`` is saved on the card first,
  marked "Not published", as ``kanban_children_settled`` saves its own, so a
  run that ends after the refusal does not lose the report and does not leave
  a claim of a ledger on the card.
* The retry, still with no ``finish`` result line: accepted, with ``result``
  prefixed by a "Not published" line. The card never wedges, and the person
  who asked reads that no ledger exists instead of a report that implies one.

A card that asks for a run
--------------------------
No ``start`` is not always "not an audit run". A card whose request, above
the report-format stanza, asks for a registered stream's run by its SOP
("following the gcp-networking-fabric-audit SOP", :data:`SOP_RUN_RE`) is
one, whatever the worker made of it (``fleet-audit`` skill, "Run an audit",
form 1). Issue #7744 measured the miss: on identical cards, about two runs in
five took the chat route for a fleet-wide question (form 4), ran the
stream's collector into ``chat_manifest_<stream>.json``, answered in chat,
and published no ledger, with no ``start`` for the rule above to hold. When
such a card completes with no ``audit_report.py start`` command in the
session, refused or not, the gate refuses once with the next step
(:data:`REQUEST_REFUSAL`), saving the submitted result marked "Not
published" first, and accepts the retry with that mark
(:data:`REQUEST_NOT_PUBLISHED_PREFIX`, built by :func:`request_not_published_prefix`,
which ends the note with the stream's run request from :data:`RUN_REQUESTS`, #5076).
A card that names no SOP, or whose
worker issued a ``start`` command (a ``START REFUSED`` included), is read as
above. Known limits of the match, which lets such cards through unrefused: a
run request split across sentences ("Run the audit. Follow the X SOP."), one
in another language, and one phrased as a question or a request ("can you
run ..."). A sentence that really ends at "e.g." or "i.e." runs on into the
next (:data:`NOT_A_SENTENCE_END`). The other way, a card whose verb's object
is other work on the audit is refused unless a noun in
:data:`NOT_AFTER_AN_AUDIT` follows "audit" ("Run the audit cleanup, following
the X SOP" is). The card is read from the board (``connect``); a failed read lets the
completion through. Only this card's session is read, as above: a run card
is never handed to a child card, because the skill makes the worker that
holds it the audit worker ("Run an audit", form 1; ``on-demand.md`` form 1),
so a ``start`` on another card's session does not answer it.

Why the session store
---------------------
``audit_report.py`` runs in the agent's shell. On a sandboxed install that is
the sandbox pod, whose ``/opt/data`` is a separate volume, so the run's lease
and report files are not visible from the gateway pod where this handler runs
(``docs/designs/fleet-audit-report-store.md``). What the worker process does
see is every tool call and its result, and Hermes writes each tool round to
``state.db`` before the next model call. The worker's session id is
``HERMES_SESSION_ID``, rebound to the child session after a compression;
this gate also walks compression parents and children, so a long audit turn
that compressed is read whole.

Scope and failure
-----------------
A ``finish`` that a delegated subagent runs is recorded in the child's
session, not this card's, so it is not read: the skill has the worker run
``start`` and ``finish`` itself, and a subagent's summary is model text that
this gate does not trust.
The gate runs only for the caller's own card (``HERMES_KANBAN_TASK`` equal to
the card id). A gateway session closing someone else's card, the CLI and the
scheduler are not affected, and a scheduled audit is a cron run with no card.
Every read fails open: a missing or unreadable store, an unknown schema, or a
``audit_report.py finish`` output after the last ``start`` (or a read-back of a
``finish`` job) that Hermes replaced with a preview and a file path (its
per-result size limit) lets the completion through without a refusal, because
the ``finish`` line may be in the part that was moved; a warning line records
this case. When the refused result cannot be saved on the card,
the completion is accepted at once, marked "Not published".
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import time
from contextlib import closing

logger = logging.getLogger(__name__)

#: The env var the dispatcher pins into every worker it spawns: the id of the
#: card the worker is running.
WORKER_TASK_ENV = "HERMES_KANBAN_TASK"

#: The worker's session id. Read through ``gateway.session_context`` when it
#: exists, because a compression rebinds the ContextVar there, not os.environ.
SESSION_ID_ENV = "HERMES_SESSION_ID"

HERMES_HOME_ENV = "HERMES_HOME"
STATE_DB_NAME = "state.db"
DB_TIMEOUT_SECONDS = 2.0

#: ``sessions.end_reason`` of a session that a compression continued in a
#: child (the value ``kanban_event_routing`` walks on).
COMPRESSION_END_REASON = "compression"
#: Upper bound on the compression links walked in each direction.
COMPRESSION_WALK_MAX = 32

#: Prefix ``hermes_state`` puts on list or dict message content it stored as
#: JSON (``SessionDB._CONTENT_JSON_PREFIX``).
CONTENT_JSON_PREFIX = "\x00json:"

#: The tag Hermes puts on a tool result it replaced with a preview and a file
#: path (``tools/tool_result_storage.py`` ``PERSISTED_OUTPUT_TAG``).
PERSISTED_OUTPUT_TAG = "<persisted-output>"

#: How long a refusal stays on file: the same window as the other completion
#: gates (``DEFAULT_CLAIM_TTL_SECONDS`` in ``hermes_cli/kanban_db.py``).
NUDGE_TTL_SECONDS = 15 * 60

#: The keys of the one JSON line ``start`` prints.
START_KEYS = ("workspace", "findings_path")
#: The keys of the one JSON line ``finish`` prints, published or not.
FINISH_KEYS = ("status", "issue_url")
#: The stream a ``start`` line names, read from its ``findings_path``
#: (``audit_report.py`` ``findings_path_for``).
AUDIT_ID_RE = re.compile(r"findings_([A-Za-z0-9][A-Za-z0-9_-]*)\.json$")
#: The prefix of a real ledger URL. A placeholder such as the skill's ``"…"``
#: example is not one.
URL_PREFIXES = ("https://", "http://")
#: Name used when a ``start`` line names no stream.
UNKNOWN_AUDIT = "fleet"
#: A command whose output may carry a ``start`` or ``finish`` result line.
AUDIT_SCRIPT = "audit_report.py"
#: The tool that reads back the output of a background job: ``process_manage``
#: in the pinned Hermes, ``process`` in older releases (still a dispatch alias).
PROCESS_TOOLS = ("process_manage", "process")
#: The tool whose arguments are code rather than a ``command``: read whole.
CODE_TOOL = "execute_code"
#: The key that names a background job: in the result of the call that
#: backgrounded it, and in the arguments of the read-back that reads it.
JOB_ID_KEY = "session_id"
#: How Hermes reports a background job that ended: a ``user`` row that starts
#: with this text and the job id, then ``Command: <cmd>`` and ``Output:`` lines,
#: and a closing ``]`` after the output (``tools/process_registry_notifications.py``).
#: One row can hold several notices: a ``chat -q`` worker joins every notice
#: drained in a round with a blank line (``hermes_cli/quiet_single_query.py``).
NOTICE_PREFIX = "[IMPORTANT: Background process"
NOTICE_SEPARATOR = "\n\n" + NOTICE_PREFIX
#: Any block Hermes can join after a notice starts like this: another notice,
#: an async-delegation result, or a format added later. The guard keys on it,
#: not on one block's prefix, so a new format cannot slip past it.
JOINED_BLOCK_MARK = "\n\n["
NOTICE_JOB_RE = re.compile(re.escape(NOTICE_PREFIX) + r" (\S+)")
NOTICE_OUTPUT_MARK = "\nOutput:\n"
NOTICE_END = "]"
#: A command whose output could carry the ``finish`` result line.
FINISH_COMMAND_RE = re.compile(r"audit_report\.py\b[^\n]*\bfinish\b")
#: A command that runs ``audit_report.py start``, whatever it printed: a
#: ``START REFUSED`` run tried the ledger route, so a card that asks for a run
#: is not refused for it. A command that only mentions it (a grep of the
#: skill) also matches, which lets the completion through.
START_COMMAND_RE = re.compile(r"audit_report\.py\b[^\n]*\bstart\b")
#: The registered audit streams and their human names, ``AUDITS`` at the top
#: of ``agents/platform/skills/fleet-audit/scripts/audit_report.py``; a test
#: holds the two in step. The gate runs in the gateway pod, where that script
#: is not importable. The name is what a "Not published" line calls the audit.
AUDIT_NAMES = {
    "compliance-audit": "Security & RBAC Posture Audit",
    "security-patch-orchestrator": "Upgrade & Patch Readiness Audit",
    "obtainability-audit": "Workload Reliability Audit",
    "fleet-wide-cost-analysis": "Fleet Waste Audit",
    "fleet-consistency-drift": "Fleet Consistency Drift Audit",
    "ai-security-audit": "AI Workload Security Audit",
    "stockout-prevention": "Fleet Stockout Prevention & Capacity Audit",
    "gcp-networking-fabric-audit": "GCP Networking Fabric & VPC IPAM Audit",
    "gce-compute-fleet-audit": "GCE Compute Engine and MIG Fleet Audit",
    "upgrade-retrospective": "Upgrade Retrospective",
}
AUDIT_IDS = tuple(AUDIT_NAMES)
#: What a "Not published" line calls a stream it has no name for.
UNNAMED_AUDIT = "fleet audit"
#: Markdown emphasis a card may put around a word: ``**bold**``, ``*italic*``.
_EMPHASIS = r"(?:\*\*|__|\*|_)?"
#: The SOP a sentence names: "following the `stockout-prevention` SOP", "per
#: the **compliance-audit** SOP"; group 1 is the stream. Only half of a run
#: request: :data:`RUN_REQUEST_RE` is the other.
SOP_RUN_RE = re.compile(
    r"\b(?:follow(?:ing|s)?|per|according\s+to|using|as)\s+(?:the\s+)?"
    + _EMPHASIS + r"`?("
    + "|".join(re.escape(audit) for audit in AUDIT_IDS)
    + r")`?" + _EMPHASIS + r"\s+SOP\b",
    re.IGNORECASE,
)
#: Words that cannot sit inside the audit's name in a run request: a
#: negation, a preposition, a pronoun, a wh-word or a determiner. One of them
#: between the verb and "audit" means the verb's object is something else
#: ("Run me through the audit", "Do a review of the audit findings",
#: "Execute the remediation from the last audit"). "and" is not here: the
#: streams' own names carry it ("security and RBAC posture audit").
NOT_IN_AN_AUDIT_NAME = (
    "not", "never", "no", "of", "from", "for", "through", "on", "in", "into",
    "to", "with", "about", "at", "by", "after", "before", "over", "per",
    "me", "us", "you", "it", "them", "i", "we", "what", "why", "how", "when",
    "where", "which", "who", "whether", "the", "a", "an", "this", "that",
    "these", "those", "my", "our", "your", "its", "their", "last",
)
#: At most this many words of the audit's name before "audit".
AUDIT_NAME_MAX_WORDS = 10
_NAME_WORD = r"(?!(?:" + "|".join(NOT_IN_AN_AUDIT_NAME) + r")(?![\w&/.'-]))[\w&/.'-]+"
#: Nouns that, right after "audit", make it a modifier: the verb's object is
#: other work on the audit, not the audit ("Run the audit remediation from
#: last week"). A scope after the audit ("across every cluster", "now") is
#: not one of them, and neither is the audit's own output ("the audit
#: report", "results", "findings"): a run request may name what it wants
#: back, and a missed run costs more than an extra refusal.
NOT_AFTER_AN_AUDIT = (
    "remediations?", "reviews?", "fix(?:es)?", "follow-?ups?", "backlog",
    "trail", "logs?", "tickets?",
)
#: The text before :data:`SOP_RUN_RE`'s match in a sentence that asks for a
#: run, whose verb's direct object is the audit: a list marker, a blockquote
#: or a short label ("Goal:") may come first, then "please", an imperative
#: run verb (emphasis allowed), at most one determiner, and a bounded run of
#: name words ending in "audit" or "retrospective" (a token such as
#: "compliance-audit" counts). "Run the GCP networking fabric audit,
#: following the ... SOP" matches; "Do not run the audit; explain RBAC-3 per
#: the ... SOP", "Run me through the audit per the ... SOP" and "Execute the
#: remediation from the last audit per the ... SOP" do not.
RUN_REQUEST_RE = re.compile(
    r"\s*(?:>\s*)?(?:(?:[-*+]|\d+[.)])\s+)?(?:[A-Za-z][A-Za-z ]{0,30}:\s+)?(?:please\s+)?"
    + _EMPHASIS
    + r"(?:re-?run|run|perform|execute|do|conduct|carry\s+out|start|kick\s+off)"
    + _EMPHASIS
    + r"\s+(?:(?:the|a|an|this|that|our|your)\s+)?"
    + r"(?:" + _NAME_WORD + r"\s+){0," + str(AUDIT_NAME_MAX_WORDS) + r"}"
    + r"(?:[\w&./-]*-)?(?:audit|retrospective)\b"
    + r"(?!\s+(?:" + "|".join(NOT_AFTER_AN_AUDIT) + r")\b)",
    re.IGNORECASE,
)
#: A sentence that names the schedule rather than a run here: form 2, which
#: ``fleet-audit/references/on-demand.md`` says never to run inline.
NOT_A_RUN_RE = re.compile(r"\b(?:cron|trigger\w*|schedul\w*)\b", re.IGNORECASE)
#: Abbreviations whose closing ``.`` does not end a sentence. "etc." is not
#: here: it often does end one.
NOT_A_SENTENCE_END = ("e.g.", "i.e.")
#: Where a card's request is cut into sentences: after ``.``, ``!`` or ``?``
#: (not after an abbreviation in :data:`NOT_A_SENTENCE_END`), at a blank line,
#: and before a list item or blockquote. A single line break inside a
#: sentence (hard-wrapped text) does not end it.
SENTENCE_SPLIT_RE = re.compile(
    "".join(r"(?<!\b" + re.escape(abbr) + ")" for abbr in NOT_A_SENTENCE_END)
    + r"(?<=[.!?])\s+|\n\s*\n|\n(?=[ \t]*(?:[-*+>]|\d+[.)])\s)",
    re.IGNORECASE,
)
QUESTION_MARK = "?"
#: ``kanban_report_format.FORMAT_MARKER``: the stanza from it down is the
#: image's, not the request, and is not read.
FORMAT_MARKER = "## Report format"
CARD_SQL = "SELECT COALESCE(title, ''), COALESCE(body, '') FROM tasks WHERE id = ?"
#: Read-only URI for the session store, so this reader never creates the file
#: or takes a write lock.
STATE_DB_URI = "file:{path}?mode=ro"

_MESSAGES_SQL = (
    "SELECT id, role, content, tool_call_id, tool_calls FROM messages "
    "WHERE session_id IN ({marks}) AND role IN ('assistant', 'tool', 'user') ORDER BY id"
)
_PARENT_SQL = (
    "SELECT p.id FROM sessions s JOIN sessions p ON p.id = s.parent_session_id "
    "WHERE s.id = ? AND p.end_reason = ?"
)
_CHILD_SQL = (
    "SELECT c.id FROM sessions c JOIN sessions p ON p.id = c.parent_session_id "
    "WHERE p.id = ? AND p.end_reason = ? ORDER BY c.started_at"
)
_STASH_SQL = "UPDATE tasks SET result = ? WHERE id = ? AND status = 'running'"

REFUSAL = (
    "This card started a {audit} audit (`audit_report.py start`), but no "
    "`finish` result line came back after it, so its ledger is not published "
    "and this report has no ledger URL. Your result is saved on the card, "
    "marked not published. Run `audit_report.py finish` for {audit} in the "
    "foreground, not as a background process, and read the JSON line it "
    "prints. If it prints an `issue_url`, call kanban_complete again with that "
    "URL in `result`. If `finish` exits 2, fix what its error names and run "
    "`finish` again; do not run `start` again. If the audit cannot publish, "
    "call kanban_block with the reason instead of kanban_complete."
)

REQUEST_REFUSAL = (
    "This card asks for the {audit} audit by its SOP, which is a ledger run "
    "(fleet-audit skill, \"Run an audit\", form 1), not a chat answer, but no "
    "`audit_report.py start` ran in this session, so nothing is published. "
    "Your result is saved on the card, marked not published. Run "
    "`/opt/data/profiles/platform/skills/fleet-audit/scripts/audit_report.py "
    "start --audit {audit}` in the foreground, then the SOP at the `sop` path "
    "it prints, then `finish`, and call kanban_complete again with the "
    "`issue_url` `finish` prints. Do not reuse a chat_manifest_ file. If the "
    "audit cannot run, call kanban_block with the reason instead of "
    "kanban_complete."
)

REQUEST_NOT_PUBLISHED_PREFIX = (
    "⚠️ **Not published:** the {name} you asked for did not run, so it "
    "published no findings issue.{guide} What follows is not the audit's report.\n\n"
)
#: The sentence that a :data:`REQUEST_NOT_PUBLISHED_PREFIX` note carries for a
#: stream in :data:`RUN_REQUESTS`: the words a person can send to try the full
#: audit again (#5076). The person's choice, not an order, because the chat
#: front door reads a done card's result again on a later turn. The request is
#: in quotes, and the gate's matcher does not read a quoted request, so a note
#: carried into a later card does not read as a new run request.
REQUEST_GUIDE = ' If you want to try the full audit again, you can send: "{request}".'
#: The run request a person can send for each stream, in words the gate's own
#: matcher (:func:`requested_audit`) reads as that stream's run by its SOP; a
#: test holds every entry to that and to :data:`AUDIT_NAMES`. The SOP name is
#: content the person sends, not plumbing.
RUN_REQUESTS = {
    "compliance-audit": "Run the Security & RBAC Posture Audit following the compliance-audit SOP",
    "security-patch-orchestrator": "Run the patch readiness audit following the security-patch-orchestrator SOP",
    "obtainability-audit": "Run the Workload Reliability Audit following the obtainability-audit SOP",
    "fleet-wide-cost-analysis": "Run the Fleet Waste Audit following the fleet-wide-cost-analysis SOP",
    "fleet-consistency-drift": "Run the drift audit following the fleet-consistency-drift SOP",
    "ai-security-audit": "Run the AI security audit following the ai-security-audit SOP",
    "stockout-prevention": "Run the stockout audit following the stockout-prevention SOP",
    "gcp-networking-fabric-audit": "Run the networking audit following the gcp-networking-fabric-audit SOP",
    "gce-compute-fleet-audit": "Run the compute fleet audit following the gce-compute-fleet-audit SOP",
    "upgrade-retrospective": "Run the upgrade retrospective following the upgrade-retrospective SOP",
}

NOT_PUBLISHED_PREFIX = (
    "⚠️ **Not published:** the {name} started but did not finish, so it "
    "published no findings issue for this run.\n\n"
)

LEDGER_LINE = "\n\nLedger: {url}"

#: Cards refused once and not yet completed, against ``time.monotonic()`` at
#: the refusal. Popped by the completion that answers them; see
#: ``kanban_result_required`` for why the memory must expire.
_refused_at: dict[str, float] = {}
#: Cards refused once for :data:`REQUEST_REFUSAL`, kept apart so that refusal
#: does not spend the one a later ``start`` with no ``finish`` is owed.
_request_refused_at: dict[str, float] = {}


def _session_env(name: str) -> str:
    try:
        from gateway.session_context import get_session_env

        return get_session_env(name, "") or ""
    except Exception:  # not inside Hermes (tests), or a Hermes without it
        return os.environ.get(name, "")


def state_db_path() -> str:
    """Hermes's session store for this process's profile, or "" when unknown."""
    home = ""
    try:
        from hermes_constants import get_hermes_home

        home = str(get_hermes_home() or "")
    except Exception:  # not inside Hermes (tests), or a Hermes without it
        home = os.environ.get(HERMES_HOME_ENV, "").strip()
    return os.path.join(home, STATE_DB_NAME) if home else ""


def _lineage(conn, session_id: str) -> list[str]:
    """``session_id`` plus the sessions it continues and is continued by."""
    found = [session_id]
    for sql in (_PARENT_SQL, _CHILD_SQL):
        current = session_id
        for _ in range(COMPRESSION_WALK_MAX):
            row = conn.execute(sql, (current, COMPRESSION_END_REASON)).fetchone()
            if not row or not row[0] or row[0] in found:
                break
            current = row[0]
            found.append(current)
    return found


def _decode(content):
    """A stored tool result as Python data where it starts with JSON, else text.

    Hermes can append text after a tool's JSON result before it stores it
    (hints about the directories a command named), so the leading JSON value
    is read and anything after it is ignored.
    """
    if content is None:
        return ""
    if isinstance(content, bytes):
        content = content.decode("utf-8", "replace")
    text = str(content)
    if text.startswith(CONTENT_JSON_PREFIX):
        text = text[len(CONTENT_JSON_PREFIX):]
    try:
        value, _end = json.JSONDecoder().raw_decode(text.lstrip())
        return value
    except ValueError:
        return text


def _texts(value) -> list[str]:
    """Every string a stored tool result carries, outermost first."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [t for v in value.values() for t in _texts(v)]
    if isinstance(value, list):
        return [t for v in value for t in _texts(v)]
    return []


def _result_lines(value):
    """``(kind, value, line)`` events in a tool result, in order.

    ``kind`` is ``"start"`` (``value`` is the stream) or ``"finish"``
    (``value`` is the ledger URL or ``None``).
    """
    for text in _texts(value):
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            if not isinstance(parsed, dict):
                continue
            if all(k in parsed for k in START_KEYS):
                match = AUDIT_ID_RE.search(str(parsed.get(START_KEYS[1]) or ""))
                yield "start", match.group(1) if match else UNKNOWN_AUDIT, line
            elif all(k in parsed for k in FINISH_KEYS):
                url = parsed.get(FINISH_KEYS[1])
                if url is None:
                    yield "finish", None, line
                elif isinstance(url, str) and url.startswith(URL_PREFIXES):
                    yield "finish", url, line


def _notices(content) -> list[tuple[str, str]]:
    """``(job id, output)`` of the one background-completion notice in a row.

    A row that does not start with a notice holds none. A row that holds a
    blank line followed by ``[`` anywhere is not read at all: Hermes joins
    every block it drains in a round that way (other notices, async-delegation
    results with a subagent's summary), and a job's own output can carry the
    same text, so a real split point cannot be told from a forged one. An
    honest ``finish`` whose output has a blank line before a bracketed log
    line is refused too; the refusal asks for a foreground run, and a
    read-back of the job is still read. Such a row credits no
    ``finish``; the proof then has to come from a foreground ``finish`` or a
    read-back of the job (fail closed).
    """
    text = content if isinstance(content, str) else ""
    if not text.startswith(NOTICE_PREFIX) or JOINED_BLOCK_MARK in text:
        return []
    job = NOTICE_JOB_RE.match(text)
    if not job or NOTICE_OUTPUT_MARK not in text:
        return []
    output = text.split(NOTICE_OUTPUT_MARK, 1)[1].rstrip()
    if output.endswith(NOTICE_END):
        output = output[: -len(NOTICE_END)]
    return [(job.group(1), output)]


def _calls(tool_calls) -> dict[str, tuple[str, str, str]]:
    """``{call id: (tool name, command, job id)}`` for one assistant message.

    ``job id`` is the background job a read-back names, else ``""``.
    """
    found = {}
    calls = _decode(tool_calls)
    for call in calls if isinstance(calls, list) else []:
        if not isinstance(call, dict) or not call.get("id"):
            continue
        function = call.get("function") if isinstance(call.get("function"), dict) else {}
        args = function.get("arguments")
        if isinstance(args, str):
            args = _decode(args)
        # The terminal's ``command``, or the whole of an ``execute_code`` call,
        # so code that runs the script is read too. Another tool's arguments
        # only mention the script (a session search for it), so they are not.
        name = str(function.get("name") or "")
        if isinstance(args, dict) and isinstance(args.get("command"), str):
            command = args["command"]
        elif name == CODE_TOOL:
            command = json.dumps(args) if isinstance(args, dict) else str(args or "")
        else:
            command = ""
        job = args.get(JOB_ID_KEY) if isinstance(args, dict) else None
        found[str(call["id"])] = (name, command, str(job) if job else "")
    return found


def audit_run(rows) -> dict:
    """What the tool results in ``rows`` say about this card's audit runs.

    ``rows`` are ``(id, role, content, tool_call_id, tool_calls)`` in id
    order. Returns ``started`` (a ``start`` result line was seen),
    ``open_audit`` (the stream of the last ``start`` when no ``finish`` result
    line follows it, else ``None``), ``urls`` (each ledger URL a ``finish``
    printed, in order), ``hidden`` (a tool output after the last ``start``
    was replaced by a preview) and ``start_issued`` (a terminal or
    ``execute_code`` call ran ``audit_report.py start``, whatever it printed).
    """
    state = {"started": False, "open_audit": None, "urls": [], "hidden": False, "start_issued": False}
    calls: dict[str, tuple[str, str, str]] = {}
    jobs: dict[str, str] = {}  # background job id -> the audit command that started it
    seen: set[str] = set()  # (tool call id, line): a compaction copy keeps both
    for _row_id, role, content, tool_call_id, tool_calls in rows:
        if role == "assistant":
            issued = _calls(tool_calls)
            calls.update(issued)
            if any(
                AUDIT_SCRIPT in command and START_COMMAND_RE.search(command)
                for _tool, command, _job in issued.values()
            ):
                state["start_issued"] = True
            continue
        if role == "user":
            # A background job that ended (``notify_on_complete``) reports
            # here. Only a job this run backgrounded with an audit command is
            # read, under the command recorded when it started.
            parts = [(jobs[job], output) for job, output in _notices(content) if job in jobs]
        elif role == "tool":
            tool, command, job = calls.get(str(tool_call_id), ("", "", ""))
            if tool in PROCESS_TOOLS:
                # A read-back speaks for the job it reads, and only an audit
                # job's output can carry a result line.
                command = jobs.get(job, "")
            parts = [(command, _decode(content))]
        else:
            continue
        for command, decoded in parts:
            _read_part(state, seen, jobs, command, decoded, content, tool_call_id)
    return state


def _read_part(state, seen, jobs, command, decoded, content, tool_call_id) -> None:
    """Fold one output, a tool result or one completion notice, into ``state``."""
    if AUDIT_SCRIPT not in command:
        return
    if isinstance(decoded, dict) and decoded.get(JOB_ID_KEY):
        jobs[str(decoded[JOB_ID_KEY])] = command
    if (
        state["open_audit"]
        and PERSISTED_OUTPUT_TAG in str(content or "")
        and FINISH_COMMAND_RE.search(command)
    ):
        state["hidden"] = True
    for kind, value, line in _result_lines(decoded):
        copy_key = f"{tool_call_id}\n{line}"
        if copy_key in seen:
            continue
        seen.add(copy_key)
        if kind == "start":
            state["started"] = True
            state["open_audit"] = value
            state["hidden"] = False
        elif state["started"]:
            state["open_audit"] = None
            if value and value not in state["urls"]:
                state["urls"].append(value)


def _read_rows(state_db: str, session_id: str) -> list:
    with closing(
        sqlite3.connect(STATE_DB_URI.format(path=state_db), uri=True, timeout=DB_TIMEOUT_SECONDS)
    ) as conn:
        sessions = _lineage(conn, session_id)
        marks = ",".join("?" for _ in sessions)
        return conn.execute(_MESSAGES_SQL.format(marks=marks), sessions).fetchall()


def _stash_submitted_result(connect, task_id: str, text: str) -> None:
    """Save a refused completion's result on the running card, status untouched.

    Raises when nothing was saved; the caller then accepts the completion,
    because a refusal that has not saved what it refuses can lose the report.
    Only a ``running`` card is written, so a late call on a closed card cannot
    replace the result it closed with.
    """
    conn = connect()
    try:
        cursor = conn.execute(_STASH_SQL, (text, task_id))
        if getattr(conn, "in_transaction", False):
            conn.commit()
        if cursor.rowcount != 1:
            raise LookupError(f"{task_id} is not a running card")
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def _append(text: str, lines: str) -> str:
    """``text`` with ``lines`` added after its body and above a trailing ``[next: ...]`` line.

    ``kanban_verified_claims.append_section`` keeps the answer's declared next
    step on the last line, where Slack reads it; the ledger line goes through it
    so an audit answer that ends on a step line keeps its button. Without that
    module (a test tree that lacks it) the lines go on the end as before.
    """
    try:
        from tools import kanban_verified_claims as gate
    except ImportError:
        try:
            import kanban_verified_claims as gate
        except ImportError:
            return text + lines
    return gate.append_section(text, lines.strip("\n"))


def request_not_published_prefix(audit: str | None) -> str:
    """The "Not published" note for a run card that ran no audit, with the
    words that ask for the full audit when the stream has them."""
    request = RUN_REQUESTS.get(str(audit or ""))
    guide = REQUEST_GUIDE.format(request=request) if request else ""
    return REQUEST_NOT_PUBLISHED_PREFIX.format(name=audit_name(audit), guide=guide)


def audit_name(audit: str | None) -> str:
    """The human name of ``audit`` for a "Not published" line."""
    return AUDIT_NAMES.get(str(audit or ""), UNNAMED_AUDIT)


def requested_audit(title: str, body: str) -> str | None:
    """The stream one sentence of a card's title, or of its request above the
    report-format stanza, asks to run by its SOP, else None.

    The sentence must name the SOP (:data:`SOP_RUN_RE`) after an imperative
    run verb and the audit (:data:`RUN_REQUEST_RE`), must not be a question,
    and must not name the cron job or its schedule (:data:`NOT_A_RUN_RE`). A
    question about a stream, a report request or a cron trigger that cites
    the SOP is not a run.
    """
    text = f"{title}\n\n{body.split(FORMAT_MARKER, 1)[0]}"
    for sentence in SENTENCE_SPLIT_RE.split(text):
        sentence = sentence.strip()
        if not sentence or sentence.endswith(QUESTION_MARK) or NOT_A_RUN_RE.search(sentence):
            continue
        match = SOP_RUN_RE.search(sentence)
        if match and RUN_REQUEST_RE.match(sentence[: match.start()]):
            return match.group(1).lower()
    return None


def _card_request(connect, task_id: str) -> str | None:
    """:func:`requested_audit` for the card on the board; raises on a failed read."""
    conn = connect()
    try:
        row = conn.execute(CARD_SQL, (task_id,)).fetchone()
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    return requested_audit(str(row[0]), str(row[1])) if row else None


def _require_requested_run(key, connect, result, nudge_spent):
    """The gate for a card with no ``start`` command: ``(error, result_to_store)``."""
    try:
        audit = _card_request(connect, key)
    except Exception as exc:  # noqa: BLE001 — sqlite, schema: fail open
        logger.warning(
            "kanban_audit_ledger: could not read %s's card (allowing the completion): %r", key, exc,
        )
        return None, result
    if audit is None:
        return None, result
    marked = request_not_published_prefix(audit) + ("" if result is None else str(result))
    if nudge_spent:
        logger.warning(
            "kanban_audit_ledger: %s asked for the %s audit and completes with no "
            "start on its retry; marking it not published", key, audit,
        )
        return None, marked
    try:
        _stash_submitted_result(connect, key, marked)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "kanban_audit_ledger: could not save %s's submitted result "
            "(allowing the completion, marked not published): %r", key, exc,
        )
        return None, marked
    _request_refused_at[key] = time.monotonic()
    return REQUEST_REFUSAL.format(audit=audit), result


def require_audit_ledger(task_id, connect, result, state_db=None):
    """The completion gate. Returns ``(error, result_to_store)``.

    ``error`` is ``None`` when the completion may proceed with
    ``result_to_store``. ``connect`` is ``hermes_cli.kanban_db_connect.connect``,
    injected by the applier's trailer, used only to save a refused result.
    """
    key = str(task_id or "").strip()
    if not key or os.environ.get(WORKER_TASK_ENV) != key:
        return None, result
    session_id = _session_env(SESSION_ID_ENV).strip()
    path = state_db if state_db is not None else state_db_path()
    if not session_id or not path or not os.path.exists(path):
        return None, result
    refused_at = _refused_at.pop(key, None)
    nudge_spent = (
        refused_at is not None and time.monotonic() - refused_at <= NUDGE_TTL_SECONDS
    )
    request_refused_at = _request_refused_at.pop(key, None)
    request_nudge_spent = (
        request_refused_at is not None
        and time.monotonic() - request_refused_at <= NUDGE_TTL_SECONDS
    )
    try:
        run = audit_run(_read_rows(path, session_id))
    except Exception as exc:  # noqa: BLE001 — sqlite, schema, JSON: fail open
        logger.warning(
            "kanban_audit_ledger: could not read %s's session %s (allowing the "
            "completion): %r", key, session_id, exc,
        )
        return None, result
    if not run["started"]:
        if run["start_issued"]:
            return None, result
        return _require_requested_run(key, connect, result, request_nudge_spent)
    text = "" if result is None else str(result)
    missing = [url for url in run["urls"] if url not in text]
    if missing:
        text = _append(text, "".join(LEDGER_LINE.format(url=url) for url in missing))
    audit = run["open_audit"]
    if audit is not None and run["hidden"]:
        logger.warning(
            "kanban_audit_ledger: %s has a moved tool output after its %s start; "
            "allowing the completion without a finish result line", key, audit,
        )
    if audit is None or run["hidden"]:
        return None, text if missing else result
    marked = NOT_PUBLISHED_PREFIX.format(name=audit_name(audit)) + text
    if nudge_spent:
        logger.warning(
            "kanban_audit_ledger: %s is completing the %s audit with no finish "
            "result on its retry; marking it not published", key, audit,
        )
        return None, marked
    try:
        _stash_submitted_result(connect, key, marked)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "kanban_audit_ledger: could not save %s's submitted result "
            "(allowing the completion, marked not published): %r", key, exc,
        )
        return None, marked
    _refused_at[key] = time.monotonic()
    return REFUSAL.format(audit=audit), result
