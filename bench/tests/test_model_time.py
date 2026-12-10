"""The model-call seconds read from hermes' span store (kube_agents_bench.model_time)."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from kube_agents_bench import board, model_time
from kube_agents_bench.model_time import FrontDoor, SessionTime

SESSION = "db107f83-f6e3-488e-a781-ed1ea78b74b5"
# The live store's table, as hermes_otel's live_store.py creates it at
# model_time.PLUGIN_COMMIT_READ.
_EVENTS_DDL = (
    "CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,"
    " ts INTEGER NOT NULL, data TEXT NOT NULL)"
)
# The columns of hermes' ``sessions`` table the read opens for a front door;
# a worker's read also opens ``ended_at`` (test_worker_trajectory.py).
_SESSIONS_DDL = "CREATE TABLE sessions (id TEXT PRIMARY KEY, parent_session_id TEXT)"
# And of its ``messages`` table, where each turn's user message is a row.
_MESSAGES_DDL = (
    "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,"
    " role TEXT NOT NULL, timestamp REAL NOT NULL)"
)
# The run's floor in the pod's epoch seconds, and row times on either side of it.
FLOOR = 1_800_000_000
NANOS = 1_000_000_000
BEFORE_THE_RUN = (FLOOR - 60) * NANOS
IN_THE_RUN = (FLOOR + 60) * NANOS
# The pod-clock second the opening turn had returned by, where a test holds
# the front door's session to one.
CEILING = FLOOR + 30
STATE_FILE = board.STORE_FILE
# Where the image pins the plugin, and the line that pins it.
_DOCKERFILE = Path(__file__).resolve().parents[2] / "deploy" / "docker" / "Dockerfile"
_PLUGIN_PIN = re.compile(r"^ARG HERMES_OTEL_REF=([0-9a-f]{40})$", re.MULTILINE)
# What a bump of that pin takes, said by the test that goes red on one.
_PIN_MOVED = (
    "the image's hermes_otel pin moved: read the names block of model_time.IN_POD_FUNCTION and the "
    "store layout planted in this file again at the new commit, then move model_time.PLUGIN_COMMIT_READ. "
    "kube_agents_bench/scale/attribution.py reads the same store with its own copy of the names"
)


def _span(name: str, session: str, duration_ms: float | None = None, **extra) -> dict:
    span = {
        "name": name,
        "start_time_unix_nano": 1_000_000_000_000,
        "end_time_unix_nano": 1_000_000_000_000 + int((duration_ms or 0) * 1e6),
        "attributes": {"session.id": session, "session_id": session},
    }
    if duration_ms is not None:
        span["duration_ms"] = duration_ms
    span.update(extra)
    return span


def _span_store(path: Path, spans: list[dict], *, kind: str = "span", ts: int = IN_THE_RUN) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.execute(_EVENTS_DDL)
        conn.executemany(
            "INSERT INTO events (kind, ts, data) VALUES (?, ?, ?)",
            [(kind, ts, json.dumps(s)) for s in spans],
        )


def _trim_oldest(path: Path) -> None:
    """Delete the store's oldest row, as the plugin's periodic trim does to a kind's oldest."""
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM events WHERE seq = (SELECT MIN(seq) FROM events)")


def _session_store(root: Path, rows: list[tuple[str, str | None]] | None = None) -> None:
    """The session store beside the span store: ``SESSION`` alone unless ``rows`` says otherwise."""
    with sqlite3.connect(root / STATE_FILE) as conn:
        conn.execute(_SESSIONS_DDL)
        conn.executemany("INSERT INTO sessions VALUES (?, ?)", [(SESSION, None)] if rows is None else rows)


def _messages(root: Path, rows: list[tuple[str, str, float]]) -> None:
    """The session store's messages, each ``(session, role, epoch seconds)``."""
    with sqlite3.connect(root / STATE_FILE) as conn:
        conn.execute(_MESSAGES_DDL)
        conn.executemany("INSERT INTO messages (session_id, role, timestamp) VALUES (?, ?, ?)", rows)


def _call_at(second: float, ms: float) -> dict:
    """A model call of ``SESSION`` that began ``second`` seconds after the floor and took ``ms``."""
    start = int((FLOOR + second) * NANOS)
    return _span(
        "api.model-default", SESSION, ms, start_time_unix_nano=start, end_time_unix_nano=start + int(ms * 1e6)
    )


def _front_door(root: Path, session: str = SESSION, floor: int | None = FLOOR, ceiling: object = None) -> object:
    """The front-door read under the test interpreter, as the harness runs it in the pod."""
    env = {k: v for k, v in os.environ.items() if k != model_time.FLOOR_ENV}
    if floor is not None:
        env[model_time.FLOOR_ENV] = str(floor)
    held = "" if ceiling is None else str(ceiling)
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            model_time._FRONT_DOOR_SCRIPT,
            str(root),
            STATE_FILE,
            session,
            model_time.READ_PRESENT,
            held,
        ],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    marker, _, body = proc.stdout.partition(model_time.READ_PRESENT)
    assert marker == ""
    return json.loads(body)


def test_the_read_sums_the_sessions_model_call_spans_and_nothing_else(tmp_path: Path) -> None:
    _span_store(
        tmp_path / model_time.SPAN_STORE,
        [
            _span("api.model-default", SESSION, 12210.5),
            _span("api.model-default", SESSION, 1000.0),
            # The turn and the LiteLLM wrapper around the same call: not model calls.
            _span("agent", SESSION, 12400.0),
            _span("llm.model-default", SESSION, 12320.0),
            # Another session, including one whose id holds this one's.
            _span("api.model-default", "other", 5000.0),
            _span("api.model-default", SESSION + "-2", 7000.0),
        ],
    )
    _session_store(tmp_path)
    assert _front_door(tmp_path) == {"calls": 2, "ms": 13210.5, "whole": True}


def test_a_span_without_duration_ms_is_timed_from_its_start_and_end(tmp_path: Path) -> None:
    span = _span("api.model-default", SESSION, None)
    span["end_time_unix_nano"] = span["start_time_unix_nano"] + 2_500_000_000
    _span_store(tmp_path / model_time.SPAN_STORE, [span])
    _session_store(tmp_path)
    assert _front_door(tmp_path) == {"calls": 1, "ms": 2500.0, "whole": True}


def _untimed(**fields: object) -> dict:
    """A model call of ``SESSION`` whose row holds no duration, as the plugin writes a span with no start or no end."""
    return {**_span("api.model-default", SESSION), "duration_ms": None, **fields}


@pytest.mark.parametrize(
    "odd",
    [
        # The pod's clock stepped back inside the call.
        _span("api.model-default", SESSION, -2500.0),
        # No duration, and no start or no end to take one from.
        _untimed(start_time_unix_nano=0),
        _untimed(end_time_unix_nano=0),
        _untimed(end_time_unix_nano=999_999_999_999),
        _untimed(start_time_unix_nano=True, end_time_unix_nano=2_500_000_001),
        _untimed(end_time_unix_nano=1_000_002_500_000.5),
        # A figure that is no count of milliseconds.
        _untimed(duration_ms=float("nan")),
        _untimed(duration_ms=float("inf")),
    ],
    ids=[
        "negative",
        "no-start",
        "no-end",
        "ends-before-it-starts",
        "start-not-a-time",
        "end-not-a-time",
        "nan",
        "infinite",
    ],
)
def test_a_model_call_with_no_seconds_to_sum_is_left_out_and_makes_a_part(tmp_path: Path, odd: dict) -> None:
    """The sum is short by that call, so the session is not whole."""
    _span_store(tmp_path / model_time.SPAN_STORE, [_span("api.model-default", SESSION, 5000.0), odd])
    _session_store(tmp_path)
    assert _front_door(tmp_path) == {"calls": 1, "ms": 5000.0, "whole": False}


def test_a_session_whose_only_model_call_has_no_seconds_to_sum_is_untimed(tmp_path: Path) -> None:
    _span_store(tmp_path / model_time.SPAN_STORE, [_untimed(end_time_unix_nano=0)])
    _session_store(tmp_path)
    assert _front_door(tmp_path) is None


def test_a_model_call_that_took_no_time_is_a_call_all_the_same(tmp_path: Path) -> None:
    _span_store(
        tmp_path / model_time.SPAN_STORE,
        [_span("api.model-default", SESSION, 0.0), _span("api.model-default", SESSION, 5000.0)],
    )
    _session_store(tmp_path)
    assert _front_door(tmp_path) == {"calls": 2, "ms": 5000.0, "whole": True}


@pytest.mark.parametrize(
    "plant",
    ["no-store", "no-span", "metric-only", "bad-json", "attributes-not-a-dict"],
)
def test_a_session_with_no_model_call_span_is_untimed(tmp_path: Path, plant: str) -> None:
    store = tmp_path / model_time.SPAN_STORE
    if plant == "no-span":
        _span_store(store, [_span("agent", SESSION, 100.0)])
    elif plant == "metric-only":
        _span_store(store, [_span("api.model-default", SESSION, 100.0)], kind="metric")
    elif plant == "bad-json":
        _span_store(store, [])
        with sqlite3.connect(store) as conn:
            conn.execute("INSERT INTO events (kind, ts, data) VALUES ('span', 1, ?)", ('{"api.' + SESSION,))
    elif plant == "attributes-not-a-dict":
        # A span whose attributes are not a mapping is skipped, not an error.
        _span_store(store, [_span("api.model-default", SESSION, 100.0, attributes=[SESSION])])
    _session_store(tmp_path)
    assert _front_door(tmp_path) is None


def test_a_store_that_will_not_open_reports_an_error(tmp_path: Path) -> None:
    (tmp_path / model_time.SPAN_STORE).write_text("not a database", encoding="utf-8")
    assert model_time.READ_ERROR in _front_door(tmp_path)


def _store_with_history(root: Path, *, oldest: int, trimmed: bool) -> None:
    """A span store holding an older session's row at ``oldest`` and then ``SESSION``'s call."""
    store = root / model_time.SPAN_STORE
    earlier = [_span("api.model-default", "an-earlier-run", 900.0)]
    if trimmed:
        _span_store(store, earlier, ts=oldest - NANOS)
    _span_store(store, earlier, ts=oldest)
    _span_store(store, [_span("api.model-default", SESSION, 1500.0)])
    if trimmed:
        _trim_oldest(store)
    _session_store(root)


@pytest.mark.parametrize(
    ("oldest", "trimmed", "floor", "whole"),
    [
        # The oldest span left predates the run: every row since is still there.
        (BEFORE_THE_RUN, True, FLOOR, True),
        # The store has trimmed and its oldest span is from inside the run: an
        # earlier call of this session may be gone.
        (IN_THE_RUN, True, FLOOR, False),
        # Never trimmed: nothing is gone, whatever the rows' times.
        (IN_THE_RUN, False, FLOOR, True),
        # No floor: nothing says which calls are the run's, trimmed or not.
        (IN_THE_RUN, False, None, False),
        (BEFORE_THE_RUN, True, None, False),
    ],
    ids=["oldest-predates-run", "trimmed-into-run", "never-trimmed", "never-trimmed-no-floor", "trimmed-no-floor"],
)
def test_a_session_is_whole_only_while_its_store_still_holds_the_runs_rows(
    tmp_path: Path, oldest: int, trimmed: bool, floor: int | None, whole: bool
) -> None:
    _store_with_history(tmp_path, oldest=oldest, trimmed=trimmed)
    assert _front_door(tmp_path, floor=floor) == {"calls": 1, "ms": 1500.0, "whole": whole}


def test_a_store_that_never_deleted_a_row_is_whole_whatever_kinds_it_holds(tmp_path: Path) -> None:
    """The plugin writes spans, metrics and logs to one table and the
    high-water mark counts them all, so the row count held against it does too."""
    store = tmp_path / model_time.SPAN_STORE
    _span_store(store, [_span("gauge", "x")], kind="metric")
    _span_store(store, [_span("api.model-default", SESSION, 1500.0)])
    _span_store(store, [_span("gauge", "x")], kind="metric")
    _session_store(tmp_path)
    assert _front_door(tmp_path) == {"calls": 1, "ms": 1500.0, "whole": True}


def test_a_store_whose_retention_cannot_be_tested_is_a_part(tmp_path: Path) -> None:
    """A table without AUTOINCREMENT leaves no high-water mark to read, so the
    test of what the store kept raises. That is not taken as a yes."""
    with sqlite3.connect(tmp_path / model_time.SPAN_STORE) as conn:
        conn.execute(
            "CREATE TABLE events (seq INTEGER PRIMARY KEY, kind TEXT NOT NULL, ts INTEGER NOT NULL, data TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO events (kind, ts, data) VALUES ('span', ?, ?)",
            (IN_THE_RUN, json.dumps(_span("api.model-default", SESSION, 1500.0))),
        )
    _session_store(tmp_path)
    assert _front_door(tmp_path) == {"calls": 1, "ms": 1500.0, "whole": False}


def test_a_call_that_ended_before_the_run_began_is_not_the_runs(tmp_path: Path) -> None:
    """A row is stamped when its call ends. One from before the floor is left
    out of the sum, and the session that has it is a part; a session with
    nothing else is untimed. Without a floor every call is summed, as a part."""
    store = tmp_path / model_time.SPAN_STORE
    _span_store(store, [_span("api.model-default", SESSION, 900.0)], ts=BEFORE_THE_RUN)
    _span_store(store, [_span("api.model-default", SESSION, 1500.0)])
    _session_store(tmp_path)
    assert _front_door(tmp_path) == {"calls": 1, "ms": 1500.0, "whole": False}
    assert _front_door(tmp_path, floor=None) == {"calls": 2, "ms": 2400.0, "whole": False}
    with sqlite3.connect(store) as conn:
        conn.execute("UPDATE events SET ts = ?", (BEFORE_THE_RUN,))
    assert _front_door(tmp_path) is None


def test_the_front_doors_session_need_not_have_ended(tmp_path: Path) -> None:
    """hermes stamps a session ended when the run that owns it closes. The
    front door's stays open between turns, and its turn has returned by the
    time the harness reads it, so only a worker's session is held to the stamp."""
    _span_store(tmp_path / model_time.SPAN_STORE, [_span("api.model-default", SESSION, 1500.0)])
    with sqlite3.connect(tmp_path / STATE_FILE) as conn:
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, parent_session_id TEXT, ended_at REAL)")
        conn.execute("INSERT INTO sessions VALUES (?, NULL, NULL)", (SESSION,))
    assert _front_door(tmp_path) == {"calls": 1, "ms": 1500.0, "whole": True}


def test_only_span_rows_are_held_against_the_floor(tmp_path: Path) -> None:
    """An old metric row says nothing about which spans the trim has taken."""
    store = tmp_path / model_time.SPAN_STORE
    _span_store(store, [_span("gauge", "x")], kind="metric", ts=BEFORE_THE_RUN - NANOS)
    _span_store(store, [_span("gauge", "x")], kind="metric", ts=BEFORE_THE_RUN)
    _span_store(store, [_span("api.model-default", SESSION, 1500.0)])
    _trim_oldest(store)
    _session_store(tmp_path)
    assert _front_door(tmp_path) == {"calls": 1, "ms": 1500.0, "whole": False}


@pytest.mark.parametrize(
    "plant",
    ["no-session-store", "no-row", "no-parent-column", "continues-another", "continued-by-another"],
)
def test_a_session_is_whole_only_when_its_store_shows_it_standing_alone(tmp_path: Path, plant: str) -> None:
    """A compressed session goes on under a child id and a subagent runs in
    one, so a session with a parent or a child holds only some of the calls."""
    _span_store(tmp_path / model_time.SPAN_STORE, [_span("api.model-default", SESSION, 1500.0)])
    if plant == "no-row":
        _session_store(tmp_path, [("another", None)])
    elif plant == "no-parent-column":
        with sqlite3.connect(tmp_path / STATE_FILE) as conn:
            conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
            conn.execute("INSERT INTO sessions VALUES (?)", (SESSION,))
    elif plant == "continues-another":
        _session_store(tmp_path, [("the-parent", None), (SESSION, "the-parent")])
    elif plant == "continued-by-another":
        _session_store(tmp_path, [(SESSION, None), ("the-child", SESSION)])
    assert _front_door(tmp_path) == {"calls": 1, "ms": 1500.0, "whole": False}


def test_a_session_store_that_will_not_open_leaves_the_session_a_part(tmp_path: Path) -> None:
    _span_store(tmp_path / model_time.SPAN_STORE, [_span("api.model-default", SESSION, 1500.0)])
    (tmp_path / STATE_FILE).write_text("not a database", encoding="utf-8")
    assert _front_door(tmp_path) == {"calls": 1, "ms": 1500.0, "whole": False}


def test_the_front_doors_calls_are_summed_up_to_the_ceiling(tmp_path: Path) -> None:
    """The session goes on after its opening turn (a card's wake, the
    harness's status turn). A call that began once that turn had returned,
    the ceiling's own second included, is a later turn's."""
    _span_store(
        tmp_path / model_time.SPAN_STORE,
        [_call_at(1, 4000.0), _call_at(29.9, 2000.0), _call_at(30, 8000.0), _call_at(75, 16000.0)],
    )
    _session_store(tmp_path)
    _messages(tmp_path, [(SESSION, "user", FLOOR + 0.5)])
    assert _front_door(tmp_path, ceiling=CEILING) == {"calls": 2, "ms": 6000.0, "whole": True, "turns": 1}
    # Without a ceiling every call of the session is summed, and no turn is counted.
    assert _front_door(tmp_path) == {"calls": 4, "ms": 30000.0, "whole": True}


@pytest.mark.parametrize("ceiling", ["soon", "-5", "1.5", "0"], ids=["text", "negative", "fraction", "zero"])
def test_a_ceiling_that_is_not_a_whole_second_is_no_ceiling(tmp_path: Path, ceiling: str) -> None:
    _span_store(tmp_path / model_time.SPAN_STORE, [_call_at(1, 4000.0), _call_at(75, 16000.0)])
    _session_store(tmp_path)
    assert _front_door(tmp_path, ceiling=ceiling) == {"calls": 2, "ms": 20000.0, "whole": True}


def test_a_front_door_with_no_call_before_the_ceiling_is_untimed(tmp_path: Path) -> None:
    _span_store(tmp_path / model_time.SPAN_STORE, [_call_at(30, 8000.0), _call_at(75, 16000.0)])
    _session_store(tmp_path)
    assert _front_door(tmp_path, ceiling=CEILING) is None


@pytest.mark.parametrize("start", [None, "soon", True, 1.8e18], ids=["absent", "text", "bool", "float"])
def test_a_call_with_no_start_to_hold_against_the_ceiling_is_summed_as_a_part(tmp_path: Path, start: object) -> None:
    """Nothing says which turn the call is in, so it is not dropped and the session is not whole."""
    unplaced = _call_at(1, 1500.0)
    if start is None:
        del unplaced["start_time_unix_nano"]
    else:
        unplaced["start_time_unix_nano"] = start
    _span_store(tmp_path / model_time.SPAN_STORE, [unplaced, _call_at(2, 500.0)])
    _session_store(tmp_path)
    assert _front_door(tmp_path, ceiling=CEILING) == {"calls": 2, "ms": 2000.0, "whole": False, "turns": None}
    # With no ceiling no start is asked for.
    assert _front_door(tmp_path) == {"calls": 2, "ms": 2000.0, "whole": True}


@pytest.mark.parametrize(
    ("stamps", "turns"),
    [
        ([0.5], 1),
        # A wake that came early, an attempt at the turn the harness gave up
        # on, the bridge's second message: one more user row before the return.
        ([0.5, 29.9], 2),
        # Turns that began once the opening turn had returned are not counted.
        ([0.5, 30.0, 75.0], 1),
        ([], 0),
    ],
    ids=["the-opening-turn", "a-turn-beside-it", "later-turns", "no-user-message"],
)
def test_the_front_door_read_counts_the_turns_begun_before_the_ceiling(
    tmp_path: Path, stamps: list[float], turns: int
) -> None:
    """hermes writes a turn's user message to the session store before the
    turn's first model call, so a user row stamped before the ceiling is
    counted as a turn begun."""
    _span_store(tmp_path / model_time.SPAN_STORE, [_call_at(1, 1500.0)])
    _session_store(tmp_path)
    _messages(
        tmp_path,
        [(SESSION, "user", FLOOR + s) for s in stamps]
        # Not turns of this session: its other roles, and another session's user message.
        + [(SESSION, "assistant", FLOOR + 2.0), (SESSION, "tool", FLOOR + 2.1), ("another", "user", FLOOR + 3.0)],
    )
    assert _front_door(tmp_path, ceiling=CEILING) == {"calls": 1, "ms": 1500.0, "whole": True, "turns": turns}


@pytest.mark.parametrize("plant", ["no-table", "no-timestamp-column", "not-a-database", "no-store"])
def test_a_session_store_that_cannot_count_the_turns_says_so(tmp_path: Path, plant: str) -> None:
    """``None`` is not a count: the harness takes only a one as the opening turn alone."""
    _span_store(tmp_path / model_time.SPAN_STORE, [_call_at(1, 1500.0)])
    whole = True
    if plant == "no-table":
        _session_store(tmp_path)
    elif plant == "no-timestamp-column":
        _session_store(tmp_path)
        with sqlite3.connect(tmp_path / STATE_FILE) as conn:
            conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT)")
            conn.execute("INSERT INTO messages (session_id, role) VALUES (?, 'user')", (SESSION,))
    elif plant == "not-a-database":
        (tmp_path / STATE_FILE).write_text("not a database", encoding="utf-8")
        whole = False
    else:
        whole = False
    assert _front_door(tmp_path, ceiling=CEILING) == {"calls": 1, "ms": 1500.0, "whole": whole, "turns": None}


def _sh(script: str, timeout: float) -> str:
    """``harness._agent_shell`` without the pod: the line run under ``sh -c``, no floor of its own."""
    env = {k: v for k, v in os.environ.items() if k != model_time.FLOOR_ENV}
    proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=False, env=env)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def test_the_front_door_read_runs_under_sh_and_takes_the_floor_from_its_shell(tmp_path: Path) -> None:
    """The line the harness hands ``kubectl exec ... sh -c``: the fallback
    interpreter is taken when the first is absent, and a shell that exports
    the floor makes the same trimmed store whole."""
    _store_with_history(tmp_path, oldest=BEFORE_THE_RUN, trimmed=True)
    got = [
        model_time.read_front_door(
            shell,
            SESSION,
            5.0,
            root=str(tmp_path),
            state_file=STATE_FILE,
            python=str(tmp_path / "no-such-python"),
            fallback=sys.executable,
        )
        for shell in (model_time.with_floor(_sh, FLOOR), _sh)
    ]
    assert got == [FrontDoor(SessionTime(1, 1500.0, True), None), FrontDoor(SessionTime(1, 1500.0, False), None)]


def test_the_front_door_read_under_sh_holds_the_session_to_the_ceiling(tmp_path: Path) -> None:
    _span_store(tmp_path / model_time.SPAN_STORE, [_call_at(1, 1500.0), _call_at(40, 9000.0)])
    _session_store(tmp_path)
    _messages(tmp_path, [(SESSION, "user", FLOOR + 0.5), (SESSION, "user", FLOOR + 39.0)])
    got = model_time.read_front_door(
        model_time.with_floor(_sh, FLOOR),
        SESSION,
        5.0,
        root=str(tmp_path),
        state_file=STATE_FILE,
        python=sys.executable,
        fallback=sys.executable,
        ceiling=CEILING,
    )
    assert got == FrontDoor(SessionTime(1, 1500.0, True), 1)


def test_with_floor_exports_the_floor_or_returns_the_shell_itself() -> None:
    shell, scripts = _shell_answering("")
    assert model_time.with_floor(shell, None) is shell
    model_time.with_floor(shell, FLOOR)("echo hi", 1.0)
    assert scripts == [f"export {model_time.FLOOR_ENV}={FLOOR}; echo hi"]


def _shell_answering(reply: str):
    scripts: list[str] = []

    def shell(script: str, timeout: float) -> str:
        scripts.append(script)
        return reply

    return shell, scripts


def _read(reply: str, ceiling: int | None = None):
    shell, scripts = _shell_answering(reply)
    got = model_time.read_front_door(
        shell, SESSION, 5.0, root="/opt/data", state_file=STATE_FILE, python="py", fallback="python3", ceiling=ceiling
    )
    return got, scripts


def test_read_front_door_parses_the_reply_after_the_marker() -> None:
    got, scripts = _read("login noise\n" + model_time.READ_PRESENT + '{"calls": 3, "ms": 4500.0, "whole": true}\n')
    assert got == FrontDoor(SessionTime(3, 4500.0, True), None)
    assert SESSION in scripts[0] and "/opt/data" in scripts[0] and STATE_FILE in scripts[0]


def test_read_front_door_hands_the_script_the_ceiling_after_the_marker() -> None:
    """The script's last argument: the pod-clock second, or an empty one when none is known."""
    reply = model_time.READ_PRESENT + "null\n"
    tails = [_read(reply, ceiling)[1][0].rsplit(" ", 2)[1:] for ceiling in (None, CEILING)]
    assert tails == [[model_time.READ_PRESENT, "''"], [model_time.READ_PRESENT, str(CEILING)]]


@pytest.mark.parametrize(
    ("said", "turns"),
    [("1", 1), ("2", 2), ("0", 0), ("null", None), ("true", None), ('"1"', None), ("1.0", None)],
    ids=["one", "two", "none-begun", "store-cannot-say", "a-bool", "text", "a-float"],
)
def test_read_front_door_takes_only_a_whole_number_as_the_turn_count(said: str, turns: int | None) -> None:
    entry = '{"calls": 3, "ms": 4500.0, "whole": true, "turns": %s}\n' % said
    assert _read(model_time.READ_PRESENT + entry)[0] == FrontDoor(SessionTime(3, 4500.0, True), turns)


@pytest.mark.parametrize(
    "entry",
    ['{"calls": 3, "ms": 4500.0}', '{"calls": 3, "ms": 4500.0, "whole": false}', '{"calls": 3, "ms": 4500.0, "whole": 1}'],
    ids=["no-field", "false", "not-a-bool"],
)
def test_a_reply_that_does_not_say_whole_is_a_part(entry: str) -> None:
    assert _read(model_time.READ_PRESENT + entry + "\n")[0].time == SessionTime(3, 4500.0, False)


@pytest.mark.parametrize(
    "reply",
    [
        model_time.READ_PRESENT + "null\n",
        model_time.READ_PRESENT + '{"calls": 0, "ms": 0, "whole": true, "turns": 1}\n',
        model_time.READ_PRESENT + '{"calls": true, "ms": 1, "whole": true, "turns": 1}\n',
    ],
    ids=["untimed", "zero-calls", "bool-calls"],
)
def test_read_front_door_has_no_time_when_the_session_was_not_timed(reply: str) -> None:
    assert _read(reply)[0].time is None


@pytest.mark.parametrize(
    "reply",
    [
        "",
        "login noise and no marker\n",
        model_time.READ_PRESENT,
        model_time.READ_PRESENT + "\n",
        model_time.READ_PRESENT + '{"error": "database is locked"}\n',
        model_time.READ_PRESENT + "not json\n",
        model_time.READ_PRESENT + "[1, 2]\n",
        model_time.READ_PRESENT + '"text"\n',
        model_time.READ_PRESENT + "3\n",
        # Nested past what the parser will descend: a RecursionError, not a decode error.
        model_time.READ_PRESENT + "[" * 100_000,
    ],
    ids=[
        "no-reply",
        "no-marker",
        "nothing-after",
        "blank-after",
        "error",
        "broken",
        "a-list",
        "text",
        "a-number",
        "nested-too-deep",
    ],
)
def test_read_front_door_raises_when_the_read_did_not_answer(reply: str) -> None:
    """Not an untimed session: the script said nothing of the session."""
    with pytest.raises(model_time.Unread):
        _read(reply)


def test_worker_sessions_reads_each_sessions_entry_from_the_summary() -> None:
    summary = {
        "cards": [
            {"sessions": [{"model_time": {"calls": 2, "ms": 3000.0, "whole": True}}, {"model_time": None}]},
            {"sessions": [{"model_time": {"calls": 1, "ms": 500}}]},
            "not a card",
        ]
    }
    assert model_time.worker_sessions(summary) == [SessionTime(2, 3000.0, True), None, SessionTime(1, 500.0, False)]
    assert model_time.worker_sessions(None) == []


def test_shortfalls_names_the_untimed_and_the_cut_sessions() -> None:
    whole, part = SessionTime(1, 1000.0, True), SessionTime(1, 1000.0, False)
    assert model_time.shortfalls([whole, whole]) == []
    assert model_time.shortfalls([]) == []
    assert model_time.shortfalls([whole, None, None]) == ["2 session(s) with no model call to sum"]
    assert model_time.shortfalls([part, whole]) == ["1 session(s) not read in full"]
    assert len(model_time.shortfalls([part, None])) == 2


def test_run_timing_writes_the_sum_as_llm_s_only_when_the_caller_names_no_gap() -> None:
    sessions = [SessionTime(1, 12210.0, True), SessionTime(4, 32600.4, True)]
    assert model_time.run_timing(sessions, []) == {"llm_s": 44.81, "llm_calls": 5}
    assert model_time.run_timing(sessions, ["a gap", "another"]) == {
        "llm_partial_s": 44.81,
        "llm_calls": 5,
        "llm_partial_why": ["a gap", "another"],
    }
    assert model_time.run_timing([SessionTime(1, 1000.0, True), None], ["a gap"]) == {
        "llm_partial_s": 1.0,
        "llm_calls": 1,
        "llm_partial_why": ["a gap"],
    }
    assert model_time.run_timing([None, None], ["a gap"]) is None
    assert model_time.run_timing([], []) is None


def test_the_sidecar_keys_are_all_listed_for_the_write_that_drops_them() -> None:
    """``harness._put_model_time`` drops these before it writes; a key left
    off the list would outlive the run that wrote it."""
    written = set(model_time.run_timing([SessionTime(1, 1.0, True)], [])) | set(
        model_time.run_timing([SessionTime(1, 1.0, True)], ["a gap"])
    )
    assert written == set(model_time.TIMING_KEYS)


def test_the_image_pins_the_plugin_commit_the_names_were_read_at() -> None:
    """The read spells the plugin's table, kinds and span fields itself, and
    the stores planted here copy its layout. A bump of the image's pin fails
    here until both are read again at the new commit (the names block of
    ``IN_POD_FUNCTION``, the layout above) and the constant moves with it.
    ``scale/attribution.py`` spells the same names for the same store and
    has no such test: the message sends the reader there too."""
    (pinned,) = _PLUGIN_PIN.findall(_DOCKERFILE.read_text(encoding="utf-8"))
    assert pinned == model_time.PLUGIN_COMMIT_READ, _PIN_MOVED
