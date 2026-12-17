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

"""Seed done cards on the eval install's board for one run of a case (#9417).

A case about a busy board (a done count over one ``kanban_list`` page, a
listing big enough to spill) needs more cards than a pool install's board
holds. The harness puts them there for the run and takes them away after it.

A case declares it in two places, and scripts/validate_bench_cases.py holds
them together, as it does ``delegating_profile``:

- ``seed_done_cards: <n>`` at the top level of task.yaml (KEY), the
  declaration the case tooling reads;
- ``[bench:seed-done-cards count=<n>]`` as the prompt's first line
  (DIRECTIVE), which is all the harness sees: devops-bench hands it the
  prompt alone. The rest of the prompt is the ask, and may open with any
  other directive.

The case also declares ``writes_alone: true``, so the lane runs it in its
serial phase with no other unit beside it: the seeded cards are on the board
from the seed until the teardown, and no other case's board read should count
them.

Where the cards go: the board file ``kanban.db`` on the agent's data volume
(DATA_ROOT), reached by ``kubectl exec`` into the agent container through the
agent Service, the same exec the harness's purge, its board reads and
``board_count_in_reply`` use (``harness._agent_shell``). The seed runs in the
image's Hermes python and files each card with Hermes' own
``kanban_db.create_task``, so the rows have every column and the ``created``
event the pinned board expects. Each batch of BATCH_SIZE cards is filed and
moved to ``done`` inside one ``write_txn`` (``create_task`` nests under it as a
savepoint), so no other connection ever sees a seeded card in ``ready``: the
dispatcher's tick claims only ``ready`` and ``review`` cards
(``kanban_db_dispatch._lane_rows``), and ``recompute_ready`` promotes only
``todo`` and ``blocked`` ones. A seeded card has no assignee, no parent, no
creator card, no session and no runs, so no worker is spawned for it, no
notification subscription is inherited, and it adds nothing to a profile's
role-history digest. Its ``created_at`` and ``completed_at`` are set
BACKDATE_SECONDS before the seed, on the pod's clock, so
``board_count_in_reply`` counts it as done before the run started, and so the
harness's purge, which takes a listed card only when it was created at or
after the run's floor, would leave one alone as foreign even if a run's
create were handed it back.

Which cards are the run's: every seeded card's ``idempotency_key`` is the
run's tag (TAG_PREFIX, then TAG_TOKEN_BYTES random bytes in hex), the
separator, and the card's index. The teardown deletes the cards whose key
starts with the run's tag and separator, and nothing else: never by status,
age or title, so another run's seeded cards and real work survive on a
shared install. It deletes in one transaction from ``tasks`` and the tables
keyed on a card, as the purge's board step does, without the purge's
capture read or fan-out walk: a seeded card filed nothing.

When the teardown runs: after the grading, because a check may read the board
itself (``board_count_in_reply`` counts it at grading time). The harness
registers the fixture before it seeds (:func:`register`), so a seed that fails
halfway is removed too, and :func:`teardown_pending` runs at the start of the
next run in the same process, at process exit (``atexit``; devops-bench runs
one task per invocation in the lanes, so that is right after the grading),
and on SIGTERM before the previous handler. A run killed outright (SIGKILL)
runs none of them; its cards carry the prefix, and the next seed sweeps every
seeded card older than STALE_SECONDS first (``sweep`` below does the same by
hand). A teardown that fails is logged, and the fixture stays registered for
the next attempt.

Subcommands, each exiting 1 with the reason on stderr::

    python -m kube_agents_bench.board_seed remove --tag <tag>
    python -m kube_agents_bench.board_seed sweep

They exec into the agent container the way the harness does, from
AGENT_CLUSTER_CONTEXT, AGENT_NAMESPACE, AGENT_SERVICE_NAME and AGENT_CONTAINER.

This module imports nothing from devops-bench or the rest of the package, so
the case validator can load it by path.
"""

from __future__ import annotations

import argparse
import atexit
import json
import os
import re
import secrets
import shlex
import signal
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

__all__ = [
    "DIRECTIVE",
    "KEY",
    "Fixture",
    "SeedAsk",
    "SeedError",
    "is_seed_ask",
    "new_tag",
    "parse",
    "register",
    "setup",
    "sweep",
    "teardown",
    "teardown_pending",
    "without_directive",
]

#: The task.yaml key a case declares the seed under: the card count, a bare integer.
KEY = "seed_done_cards"
#: The prompt's first line opens with this; ``count=<n>`` and the closing bracket follow.
DIRECTIVE = "[bench:seed-done-cards"
DIRECTIVE_END = "]"
COUNT_FIELD = "count="
#: How many cards a case may ask for. The ceiling keeps one seed inside
#: SEED_TIMEOUT_SECONDS and one teardown inside REMOVE_TIMEOUT_SECONDS; the
#: busiest board seen on a dev install held about 1,060 cards.
MIN_COUNT = 1
MAX_COUNT = 2000
#: A seeded card's ``idempotency_key``: the run's tag, KEY_SEPARATOR, its index.
TAG_PREFIX = "devops-bench-seed-done-"
TAG_TOKEN_BYTES = 8
TAG_PATTERN = re.compile(r"\A" + re.escape(TAG_PREFIX) + r"[0-9a-f]{%d}\Z" % (2 * TAG_TOKEN_BYTES))
KEY_SEPARATOR = ":"
#: What the board shows for a seeded card. Neutral on purpose: a title that
#: named the seeded count would hand a counting case its answer on the first
#: page (kanban_list returns titles, oldest first, and the seed is backdated),
#: and one that called the cards fake would invite the agent to leave them out.
#: The run's tag is in the key, not the title. Long on purpose too: a case
#: about a listing that spills needs 200 seeded rows (one kanban_list page)
#: to pass Hermes' spill budget, and a row's title is its only free text
#: (test_two_hundred_seeded_rows_list_past_the_spill_budget).
CARD_CREATOR = "devops-bench"
CARD_TITLE = (
    "Closed item {index}: routine maintenance finished and reviewed, with the change notes, "
    "follow-up checks and owner sign-off recorded here for later reference"
)
CARD_BODY = "Closed."
SEEDED_STATUS = "done"
#: Hermes' workspace kind for a card with no project and no directory: an
#: explicit one, so a project-scoped board does not give a seeded card a worktree.
SCRATCH_WORKSPACE = "scratch"
#: How far before the seed a seeded card's created_at and completed_at are,
#: so the run's start (taken after the seed, on the runner's clock) is after
#: them even with clock skew between the runner and the pod.
BACKDATE_SECONDS = 60 * 60
#: Cards filed per transaction: short enough that the write lock is never held
#: for long on a board Hermes also writes to.
BATCH_SIZE = 100
#: How old another run's seeded cards must be, by when they were seeded,
#: before a seed or ``sweep`` deletes them: past the longest a run can hold
#: them (a 600 s turn, a 1800 s delegation, then the grading), so a run going
#: on beside this one on the same install keeps its cards.
STALE_SECONDS = 2 * 60 * 60
#: Bounds on the execs: a seed (a Hermes import in the sandboxed container,
#: then up to MAX_COUNT creates) and a delete.
SEED_TIMEOUT_SECONDS = 600
REMOVE_TIMEOUT_SECONDS = 120
#: How long a statement waits on another writer's lock.
SQLITE_BUSY_TIMEOUT_SECONDS = 10
#: The in-pod script prints this before its JSON; an answer without it is a
#: script that never ran (the exec gave out).
SENTINEL = "__BENCH_SEED_DONE_CARDS__"
MODE_SEED = "seed"
MODE_REMOVE = "remove"
MODE_SWEEP = "sweep"
#: The agent's data volume, its board file, where the image installs Hermes,
#: and the interpreters: worker_trajectory.DATA_ROOT, board.BOARD_FILE,
#: card_wake.HERMES_ROOT, worker_trajectory.HERMES_PYTHON and FALLBACK_PYTHON,
#: restated so the validator can load this module alone (the tests pin them).
DATA_ROOT = "/opt/data"
BOARD_FILE = "kanban.db"
HERMES_ROOT = "/opt/hermes"
HERMES_PYTHON = "/opt/hermes/.venv/bin/python3"
FALLBACK_PYTHON = "python3"
#: The tables keyed on a card that the harness's purge clears
#: (``BY_TASK`` in ``harness._PURGE_ROWS_SCRIPT``), then the two keyed on pairs.
CARD_TABLES = ("task_comments", "task_events", "task_runs", "task_attachments", "kanban_notify_subs")
#: The kubectl exec the CLI uses, as the harness's: the agent Service and container.
DEFAULT_NAMESPACE = "kubeagents-system"
DEFAULT_SERVICE = "platform-agent"
DEFAULT_CONTAINER = "platform-agent"

# Runs inside the agent container. Positional arguments: the sentinel, the
# mode, the data root, the board file, the Hermes root, the tag prefix, the
# run's tag, the key separator, the count, the backdate, the batch size, the
# stale age, the lock wait, the creator, the title template, the body, the
# status and the workspace kind. Prints the sentinel, then one JSON object.
_IN_POD_SCRIPT = r"""
import json, sqlite3, sys, time
(SENTINEL, MODE, ROOT, BOARD, HERMES, PREFIX, TAG, SEP, COUNT, BACKDATE, BATCH, STALE, BUSY,
 CREATOR, TITLE, BODY, STATUS, WORKSPACE) = sys.argv[1:19]
CARD_TABLES = ('task_comments', 'task_events', 'task_runs', 'task_attachments', 'kanban_notify_subs')
PATH = "%s/%s" % (ROOT, BOARD)
NOW = int(time.time())
STAMP = NOW - int(BACKDATE)
out = {"seeded": 0, "matching": None, "removed": None, "left": None, "swept": None,
       "sweep_error": None, "error": None}
OWN = "substr(COALESCE(idempotency_key, ''), 1, ?) = ?"


def remove(where, args):
    # Every card the clause selects, with its rows in the tables keyed on it,
    # in one transaction. Returns (removed, still matching).
    conn = sqlite3.connect(PATH, timeout=float(BUSY), isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            ids = [r[0] for r in conn.execute("SELECT id FROM tasks WHERE " + where, args)]
            for tid in ids:
                if "task_links" in tables:
                    conn.execute("DELETE FROM task_links WHERE parent_id = ? OR child_id = ?", (tid, tid))
                for table in CARD_TABLES:
                    if table in tables:
                        conn.execute("DELETE FROM %s WHERE task_id = ?" % table, (tid,))
                if "kanban_worker_children" in tables:
                    conn.execute("DELETE FROM kanban_worker_children WHERE creator_id = ? OR child_id = ?",
                                 (tid, tid))
                conn.execute("DELETE FROM tasks WHERE id = ?", (tid,))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        left = conn.execute("SELECT COUNT(*) FROM tasks WHERE " + where, args).fetchone()[0]
        return len(ids), left
    finally:
        conn.close()


def own_clause():
    mine = TAG + SEP
    return OWN, (len(mine), mine)


def stale_clause():
    # Seeded by any run (the prefix), and seeded longer than STALE ago: the
    # card's created_at is the seed's time less the backdate.
    return OWN + " AND COALESCE(created_at, 0) <= ?", (len(PREFIX), PREFIX, NOW - int(BACKDATE) - int(STALE))


try:
    if MODE == "remove":
        out["removed"], out["left"] = remove(*own_clause())
    elif MODE == "sweep":
        out["removed"], out["left"] = remove(*stale_clause())
    elif MODE == "seed":
        try:
            out["swept"] = remove(*stale_clause())[0]
        except Exception as exc:
            out["sweep_error"] = "%s: %s" % (type(exc).__name__, exc)
        sys.path.insert(0, HERMES)
        from pathlib import Path
        from hermes_cli import kanban_db as kb
        try:
            from hermes_cli.kanban_db_connect import connect
        except ImportError:
            connect = kb.connect
        count, batch = int(COUNT), int(BATCH)
        conn = connect(Path(PATH))
        try:
            for start in range(0, count, batch):
                end = min(start + batch, count)
                # create_task opens a savepoint under this transaction, so the
                # card is done before any other connection can see it.
                with kb.write_txn(conn):
                    for i in range(start, end):
                        tid = kb.create_task(
                            conn, title=TITLE.format(index=i + 1), body=BODY,
                            created_by=CREATOR, idempotency_key=TAG + SEP + str(i), workspace_kind=WORKSPACE)
                        conn.execute(
                            "UPDATE tasks SET status = ?, assignee = NULL, claim_lock = NULL, "
                            "created_at = ?, completed_at = ? WHERE id = ?", (STATUS, STAMP, STAMP, tid))
                out["seeded"] = end
        finally:
            conn.close()
        ro = sqlite3.connect("file:%s?mode=ro" % PATH, uri=True, timeout=float(BUSY))
        try:
            where, args = own_clause()
            out["matching"] = ro.execute(
                "SELECT COUNT(*) FROM tasks WHERE " + where + " AND status = ? AND assignee IS NULL "
                "AND claim_lock IS NULL AND completed_at <= ?", (*args, STATUS, STAMP)).fetchone()[0]
        finally:
            ro.close()
    else:
        out["error"] = "unknown mode %r" % MODE
except Exception as exc:
    out["error"] = "%s: %s" % (type(exc).__name__, exc)
print(SENTINEL)
print(json.dumps(out))
"""

Shell = Callable[[str, float], str]
Log = Callable[[str], None]


class SeedError(Exception):
    """A seed or teardown could not do or confirm its work: infrastructure."""


@dataclass(frozen=True)
class SeedAsk:
    """A prompt that asks for a seeded board: the card count and the ask after the directive."""

    count: int
    prompt: str


@dataclass(frozen=True)
class Fixture:
    """One run's seeded cards: the tag their keys open with, and how many."""

    tag: str
    count: int


def is_seed_ask(prompt: str) -> bool:
    """Whether ``prompt``'s first non-blank line opens with the directive. A
    near miss (the directive glued to its field) is one here, so :func:`parse`
    refuses it rather than sending the directive to the agent."""
    return prompt.strip().partition("\n")[0].startswith(DIRECTIVE)


def parse_count(raw: Any) -> int:
    """``raw`` as a card count, or ValueError: a whole number from MIN_COUNT to
    MAX_COUNT, decimal digits only when it is text."""
    if isinstance(raw, bool):
        raise ValueError(f"a card count is a whole number, not {raw!r}")
    if isinstance(raw, str):
        if not raw.isascii() or not raw.isdigit():
            raise ValueError(f"a card count is a whole number, not {raw!r}")
        raw = int(raw)
    if not isinstance(raw, int) or not MIN_COUNT <= raw <= MAX_COUNT:
        raise ValueError(f"a card count is a whole number from {MIN_COUNT} to {MAX_COUNT}, not {raw!r}")
    return raw


def parse(prompt: str) -> SeedAsk | None:
    """The seeded-board ask ``prompt`` holds, or ``None`` for an ordinary ask.

    Raises:
        ValueError: The directive stands glued to a field, has no closing
            bracket, carries anything but one ``count=<n>`` in range, or no
            ask follows it, or the ask opens with the directive again.
    """
    if not is_seed_ask(prompt):
        return None
    first, _, rest = prompt.strip().partition("\n")
    first = first.rstrip()
    head = first.split()[0]
    if head != DIRECTIVE and not head.startswith(DIRECTIVE + DIRECTIVE_END):
        raise ValueError(f"{DIRECTIVE} must stand alone, then a space before its fields; got {head}")
    if not first.endswith(DIRECTIVE_END):
        raise ValueError(f"{DIRECTIVE} ...] has no closing {DIRECTIVE_END!r} at the end of its line")
    fields = first[len(DIRECTIVE) : -len(DIRECTIVE_END)].split()
    if len(fields) != 1 or not fields[0].startswith(COUNT_FIELD):
        raise ValueError(f"{DIRECTIVE} takes one {COUNT_FIELD}<n> field, got {fields}")
    count = parse_count(fields[0][len(COUNT_FIELD) :])
    ask = rest.strip()
    if not ask:
        raise ValueError(f"{DIRECTIVE} needs the ask on the lines after it")
    if is_seed_ask(ask):
        raise ValueError(f"{DIRECTIVE} may appear once")
    return SeedAsk(count=count, prompt=ask)


def without_directive(prompt: str) -> str:
    """``prompt`` as :meth:`harness.KubeAgentsHarness.run` hands it on: the ask
    after a well-formed seed line, else ``prompt`` itself. Every reader of a raw
    case prompt for a directive reads this (the validator through
    ``without_seed_directive``), so it sees the directives the harness acts on."""
    try:
        ask = parse(prompt)
    except ValueError:
        return prompt
    return prompt if ask is None else ask.prompt


def new_tag(token: str | None = None) -> str:
    """A run-unique tag: TAG_PREFIX, then TAG_TOKEN_BYTES random bytes in hex."""
    tag = TAG_PREFIX + (token if token is not None else secrets.token_hex(TAG_TOKEN_BYTES))
    if not TAG_PATTERN.match(tag):
        raise SeedError(f"{tag!r} is not a seed tag")
    return tag


def argv(mode: str, tag: str = "", count: int = 0) -> list[str]:
    """The in-pod script's positional arguments, in the order it reads them."""
    return [
        SENTINEL, mode, DATA_ROOT, BOARD_FILE, HERMES_ROOT, TAG_PREFIX, tag, KEY_SEPARATOR, str(count),
        str(BACKDATE_SECONDS), str(BATCH_SIZE), str(STALE_SECONDS), str(SQLITE_BUSY_TIMEOUT_SECONDS),
        CARD_CREATOR, CARD_TITLE, CARD_BODY, SEEDED_STATUS, SCRATCH_WORKSPACE,
    ]


def command(mode: str, tag: str = "", count: int = 0) -> str:
    """The ``sh -c`` line that runs the in-pod script in the image's Hermes python."""
    args = " ".join(shlex.quote(a) for a in argv(mode, tag, count))
    return (
        f'PY={shlex.quote(HERMES_PYTHON)}; [ -x "$PY" ] || PY={shlex.quote(FALLBACK_PYTHON)}; '
        f'"$PY" -c {shlex.quote(_IN_POD_SCRIPT)} {args}'
    )


def _answer(reply: str, what: str) -> dict[str, Any]:
    marker = reply.find(SENTINEL)
    if marker < 0:
        raise SeedError(f"the {what} never ran in the agent container (no answer from the exec)")
    try:
        payload = json.loads(reply[marker + len(SENTINEL) :].strip())
    except json.JSONDecodeError as exc:
        raise SeedError(f"the {what}'s answer is not JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise SeedError(f"the {what}'s answer is not an object")
    if payload.get("error"):
        raise SeedError(f"the {what} failed: {payload['error']}")
    return payload


def _whole(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def setup(shell: Shell, fixture: Fixture, *, log: Log = print) -> int:
    """File ``fixture.count`` done cards under ``fixture.tag`` and confirm them; return how many stale ones went first.

    Raises:
        SeedError: The seed did not run, failed, or the board does not hold
            exactly ``fixture.count`` done, unassigned, unclaimed, backdated
            cards under the tag afterwards.
    """
    if not TAG_PATTERN.match(fixture.tag):
        raise SeedError(f"{fixture.tag!r} is not a seed tag")
    parse_count(fixture.count)
    out = _answer(shell(command(MODE_SEED, fixture.tag, fixture.count), SEED_TIMEOUT_SECONDS), "seed")
    if out.get("sweep_error"):
        log(f"seed {fixture.tag}: the sweep of stale seeded cards failed: {out['sweep_error']}")
    swept = _whole(out.get("swept")) or 0
    if swept:
        log(f"seed {fixture.tag}: deleted {swept} seeded card(s) older than {STALE_SECONDS} s that an earlier run left")
    matching = _whole(out.get("matching"))
    if matching != fixture.count:
        raise SeedError(
            f"the board holds {matching} done card(s) under {fixture.tag} after the seed, not {fixture.count}"
        )
    log(f"seed {fixture.tag}: filed {fixture.count} done card(s)")
    return swept


def teardown(shell: Shell, fixture: Fixture, *, log: Log = print) -> int:
    """Delete every card under ``fixture.tag``, and only those; return how many went.

    Raises:
        SeedError: The delete did not run or failed, or a card under the tag
            is still on the board.
    """
    if not TAG_PATTERN.match(fixture.tag):
        raise SeedError(f"{fixture.tag!r} is not a seed tag")
    out = _answer(shell(command(MODE_REMOVE, fixture.tag), REMOVE_TIMEOUT_SECONDS), "teardown")
    removed, left = _whole(out.get("removed")), _whole(out.get("left"))
    if removed is None or left is None:
        raise SeedError("the teardown's answer has no counts")
    if left:
        raise SeedError(f"{left} card(s) under {fixture.tag} are still on the board after the teardown")
    log(f"seed {fixture.tag}: deleted {removed} card(s)")
    return removed


def sweep(shell: Shell, *, log: Log = print) -> int:
    """Delete every seeded card older than STALE_SECONDS, whichever run seeded it; return how many went."""
    out = _answer(shell(command(MODE_SWEEP), REMOVE_TIMEOUT_SECONDS), "sweep")
    removed = _whole(out.get("removed")) or 0
    log(f"swept {removed} seeded card(s) older than {STALE_SECONDS} s")
    return removed


# --- the fixtures this process still owes a teardown -------------------------

_PENDING: dict[str, tuple[Fixture, Shell]] = {}
# Re-entrant: the SIGTERM handler runs on the main thread, which may be inside
# a ``with _PENDING_LOCK`` when the signal lands.
_PENDING_LOCK = threading.RLock()
_HOOKS_INSTALLED = False
_PREVIOUS_SIGTERM: Any = None


def register(fixture: Fixture, shell: Shell) -> None:
    """Owe ``fixture`` a teardown: at the next :func:`teardown_pending`, at
    process exit, and on SIGTERM. Called before the seed, so a seed that fails
    partway is still removed."""
    global _HOOKS_INSTALLED, _PREVIOUS_SIGTERM
    with _PENDING_LOCK:
        _PENDING[fixture.tag] = (fixture, shell)
        if _HOOKS_INSTALLED:
            return
        _HOOKS_INSTALLED = True
    atexit.register(teardown_pending)
    if threading.current_thread() is threading.main_thread():
        _PREVIOUS_SIGTERM = signal.signal(signal.SIGTERM, _on_sigterm)


def pending() -> list[Fixture]:
    """The fixtures still owed a teardown."""
    with _PENDING_LOCK:
        return [fixture for fixture, _ in _PENDING.values()]


def teardown_pending(log: Log | None = None) -> list[str]:
    """Tear down every registered fixture; return the tags whose teardown failed (they stay registered)."""
    emit = log or (lambda line: print(line, file=sys.stderr))
    with _PENDING_LOCK:
        owed = list(_PENDING.items())
    failed = []
    for tag, (fixture, shell) in owed:
        try:
            teardown(shell, fixture, log=emit)
        except SeedError as exc:
            emit(f"seed {tag}: the seeded cards were not torn down, and stay owed: {exc}")
            failed.append(tag)
            continue
        with _PENDING_LOCK:
            _PENDING.pop(tag, None)
    return failed


def _on_sigterm(signum: int, frame: Any) -> None:
    """Tear down, then do what the handler this one replaced would have done."""
    teardown_pending()
    previous = _PREVIOUS_SIGTERM
    if callable(previous):
        previous(signum, frame)
        return
    if previous == signal.SIG_IGN:
        return
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    os.kill(os.getpid(), signum)


def _kubectl_shell() -> Shell:
    """``kubectl exec`` into the agent container, addressed as the harness addresses it."""
    import subprocess

    def run(script: str, timeout: float) -> str:
        cmd = [
            "kubectl", "exec", f"svc/{os.environ.get('AGENT_SERVICE_NAME') or DEFAULT_SERVICE}",
            "-n", os.environ.get("AGENT_NAMESPACE") or DEFAULT_NAMESPACE,
        ]
        if os.environ.get("AGENT_CLUSTER_CONTEXT"):
            cmd += ["--context", os.environ["AGENT_CLUSTER_CONTEXT"]]
        cmd += ["-c", os.environ.get("AGENT_CONTAINER") or DEFAULT_CONTAINER, "--", "sh", "-c", script]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        except (OSError, subprocess.SubprocessError):
            return ""
        return proc.stdout if proc.returncode == 0 else ""

    return run


def main(args: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m kube_agents_bench.board_seed", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    remove = sub.add_parser("remove", help="delete one run's seeded cards, by its tag")
    remove.add_argument("--tag", required=True)
    sub.add_parser("sweep", help=f"delete every seeded card older than {STALE_SECONDS} s")
    opts = parser.parse_args(args)
    shell = _kubectl_shell()
    try:
        if opts.cmd == "remove":
            teardown(shell, Fixture(tag=opts.tag, count=MIN_COUNT))
        else:
            sweep(shell)
    except SeedError as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
