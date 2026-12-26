"""Refuse, once, a re-filed card that still carries none of the refused listing.

Installed into the image at ``/opt/hermes/tools/kanban_spillover_refile.py``
and wired in by ``deploy/docker/patches/apply_kanban_spillover_refile.py`` at
two places:

- ``gateway/platforms/api_server.py``: ``_run_agent``'s executor call runs the
  turn under :func:`turn_scoped`, which gives the turn a fresh
  :class:`TurnState`;
- ``tools/kanban_tools.py``: ``kanban_create`` tells :func:`note_refusal` when
  ``kanban_spillover_guard`` refuses a card, and consults
  :func:`refuse_refile` for every card that guard lets through.

Why
---
``kanban_spillover_guard`` refuses a card that points its worker at the
creator's saved tool result, and tells the caller to re-run the call narrower
and copy the facts into the card. On a live probe (issue #9579) the front door
usually did that: it re-listed with a smaller limit and pasted the cards. But
sometimes it re-filed straight away with a body that only restated the request
("a summary of the done cards, up to 200"). A platform worker has no
board-listing tool and can't read the board from its sandbox, so it blocked on
that card, and the person got a blocked card instead of an answer.

What this changes
-----------------
When the guard refuses a card, the paths it named are read in the caller's own
process, where the saved file exists, and the task IDs in it (``t_`` and eight
hex digits, the board's own form) are kept for the rest of the turn. The next
``kanban_create`` in that turn that re-files the refused card (the same
assignee, repeating at least half of its title's or body's words) is refused
once more unless its title or body carries at least one of those IDs, the
plainest sign that some of the listing was copied in. A card that isn't a
re-file (another assignee, another subject, as in a fan-out) passes and leaves
the state armed for the real re-file. The refusal describes an ID's shape
rather than naming one from the listing, which the model could echo to pass.

Only the caller's own saved results are read: a path is opened only if it
resolves to a regular file inside the caller's spillover directory
(``tools.tool_result_storage.get_spillover_dir``), after trailing punctuation
and markup are stripped from it.

At most one such refusal per refused listing: a second re-file goes through,
so a model that can't produce the facts doesn't loop. A saved file that
can't be read, or that holds no task IDs (a result from a tool other than a
board listing), arms nothing, and the turn behaves as before.

Why per turn: the state belongs to the turn that was refused. A later turn in
the same session is the person asking again, and starts clean. Upstream runs
each tool call in a copy of the turn's context
(``tools/thread_context.propagate_context_to_thread``), so a value set inside
one tool call isn't seen by the next. The turn therefore gets one mutable
:class:`TurnState`, set once by :func:`turn_scoped` on the turn's executor
thread, which every tool call's copied context shares. Only turns the API
server runs through ``_run_agent`` are armed (the hermes-bridge's
chat-completions turns and the web console's). Elsewhere (a worker's CLI
session, another platform adapter, a test) there is no state, and nothing is
armed: the behaviour there is as before.
"""

from __future__ import annotations

import contextvars
import functools
import os
import re
import stat
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

#: A task ID as the board writes it.
TASK_ID = re.compile(r"\bt_[0-9a-f]{8}\b")
#: A path under a saved-result directory, as kanban_spillover_guard matches
#: them: everything up to the next space, quote, backtick or bracket.
SAVED_PATH = re.compile(r"(?:~|/)?[^\s`'\"()\[\]<>]*(?:cache/spillover|/hermes-results)/[^\s`'\"()\[\]<>]+")
#: How much of a saved file is read for IDs. A board listing spills at about
#: 100,000 characters; a few MiB covers any listing kanban_list returns.
READ_LIMIT_BYTES = 4 * 1024 * 1024
#: How many IDs are kept per turn.
IDS_MAX = 2000
#: Characters a sentence or markup can leave around a path: stripped before
#: the path is opened, so "Read …/call_1.txt." still arms.
PATH_TRAIL = ".,;:!?*)]}>"
PATH_LEAD = "*([{<"
#: How alike a card must be to the refused one to count as its re-file: the
#: share of the refused card's words (three letters or more) it repeats, in its
#: title or in its body.
SIMILAR_MIN = 0.5
#: And at least this many of those words: a title left with one word once the
#: saved path is out ("Read <path>") would otherwise match any card using it.
SHARED_MIN = 2
WORD = re.compile(r"[a-z0-9_]{3,}")


@dataclass
class TurnState:
    """What a turn's refused listing held, the refused card, and whether its one re-refusal is spent."""

    ids: set = field(default_factory=set)
    assignee: str = ""
    title_words: set = field(default_factory=set)
    body_words: set = field(default_factory=set)
    refused_again: bool = False


_TURN: contextvars.ContextVar[Optional[TurnState]] = contextvars.ContextVar(
    "kube_agents_spillover_refile_turn", default=None
)


def turn_scoped(fn: Callable) -> Callable:
    """Run ``fn`` (a turn's ``_run``) with a fresh :class:`TurnState`."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        token = _TURN.set(TurnState())
        try:
            return fn(*args, **kwargs)
        finally:
            _TURN.reset(token)

    return wrapper


def current() -> Optional[TurnState]:
    return _TURN.get()


def spillover_dir() -> str:
    """The caller's own saved-result directory: upstream's, or ``$HERMES_HOME/cache/spillover``."""
    try:
        from tools.tool_result_storage import get_spillover_dir
        return str(get_spillover_dir())
    except Exception:
        return os.path.join(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")), "cache", "spillover")


def _clean(path: str) -> str:
    # Markup first, so a `file:` URI inside bold or braces still loses its scheme.
    path = path.lstrip(PATH_LEAD).rstrip(PATH_TRAIL)
    if path.startswith("file:"):
        path = path[len("file:"):]
    return path.lstrip(PATH_LEAD)


def _read_ids(path: str) -> set:
    """Task IDs in a saved result, read only if it is a regular file in the caller's own spillover dir.

    A path that resolves anywhere else (another directory that happens to be
    named cache/spillover, a ``..`` escape, the sandbox fallback, which this
    process doesn't hold) is not read.
    """
    base = os.path.realpath(spillover_dir())
    real = os.path.realpath(os.path.expanduser(_clean(path)))
    if os.path.commonpath([base, real]) != base:
        return set()
    try:
        if not stat.S_ISREG(os.stat(real).st_mode):
            return set()
        with open(real, "rb") as fh:
            text = fh.read(READ_LIMIT_BYTES).decode("utf-8", "replace")
    except (OSError, ValueError):
        return set()
    return set(TASK_ID.findall(text))


def _words(text: Any) -> set:
    return set(WORD.findall(text.lower())) if isinstance(text, str) else set()


def note_refusal(title: Any, body: Any, assignee: Any = "") -> None:
    """Keep the task IDs of the saved results a refused card named, and the card's shape, for this turn."""
    state = current()
    if state is None:
        return
    ids: set = set()
    for text in (title, body):
        if isinstance(text, str):
            for path in SAVED_PATH.findall(text):
                ids |= _read_ids(path)
    if not ids:
        return
    state.ids = set(sorted(ids)[:IDS_MAX])
    state.assignee = str(assignee or "").strip().lower()
    # Without the saved path: a re-file can't repeat it, so its tokens would only dilute the overlap.
    state.title_words = _words(SAVED_PATH.sub(" ", title)) if isinstance(title, str) else set()
    state.body_words = _words(SAVED_PATH.sub(" ", body)) if isinstance(body, str) else set()
    state.refused_again = False


def _is_refile(state: TurnState, title: Any, body: Any, assignee: Any) -> bool:
    """Whether a card is the refused card filed again: same assignee, and repeating most of its title or body."""
    if str(assignee or "").strip().lower() != state.assignee:
        return False
    for before, now in ((state.title_words, _words(title)), (state.body_words, _words(body))):
        if len(before & now) >= SHARED_MIN and len(before & now) / len(before) >= SIMILAR_MIN:
            return True
    return False


def refusal_text() -> str:
    # No real ID from the listing: a model shown one could echo it and pass
    # without copying anything.
    return (
        "kanban_create refused: this card is the one just refused, filed again with none "
        "of the listing in it: no task ID from that listing (they look like `t_` and "
        "eight hex digits) is in the title or body. The worker can't list the board or "
        "read your saved copy, so a card without the cards in it would block. Re-run the "
        "board listing with a smaller limit so it comes back whole, and copy the cards the "
        "worker needs into the body; or answer from them yourself."
    )


def refuse_refile(title: Any, body: Any, assignee: Any = "") -> Optional[str]:
    """The re-refusal for a re-file of the refused card that carries none of its listing, else None.

    A card that isn't a re-file of it (another assignee, another subject)
    passes and leaves the state armed. A re-file disarms the state when it
    carries an ID from the listing, and after its one re-refusal.
    """
    state = current()
    if state is None or not state.ids or not _is_refile(state, title, body, assignee):
        return None
    text = " ".join(t for t in (title, body) if isinstance(t, str))
    if state.refused_again or state.ids & set(TASK_ID.findall(text)):
        state.ids = set()
        state.refused_again = False
        return None
    state.refused_again = True
    return refusal_text()
