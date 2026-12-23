"""The seeded done cards (kube_agents_bench.board_seed, #9417).

The in-pod script runs for real here, against a temporary data volume and a
stand-in for the pinned Hermes board API (tests/fixtures/fake_hermes). The
dispatcher, the harness's purge and the grader's count each get the seeded
board to read: the purge and the count by the very scripts the harness runs
in the pod, the dispatcher by its selections in the pinned Hermes, quoted
below, and by the real Hermes when HERMES_SOURCE names a checkout of it.
"""

from __future__ import annotations

import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from kube_agents_bench import board, board_seed, card_wake, harness, lane, stop_hook, worker_trajectory

FAKE_HERMES = Path(__file__).parent / "fixtures" / "fake_hermes"
TAG_A = board_seed.new_tag("a" * 16)
TAG_B = board_seed.new_tag("b" * 16)


# -- the pod -----------------------------------------------------------------------


class Pod:
    """The agent container's data volume in a temporary directory, its Hermes the stand-in.

    ``shell`` is what the harness's ``_agent_shell`` is to the module: it runs
    the script the module hands it, rewritten to this volume, and records it.
    """

    def __init__(self, root: Path, hermes: Path = FAKE_HERMES) -> None:
        self.root, self.hermes = root, hermes
        self.scripts: list[str] = []
        self.fail = False

    @property
    def board(self) -> Path:
        return self.root / board_seed.BOARD_FILE

    def shell(self, script: str, timeout: float) -> str:
        self.scripts.append(script)
        if self.fail:
            return ""
        script = script.replace(board_seed.HERMES_PYTHON, sys.executable).replace(
            board_seed.DATA_ROOT, str(self.root)).replace(board_seed.HERMES_ROOT, str(self.hermes))
        return subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=timeout).stdout

    def connect(self) -> sqlite3.Connection:
        sys.path.insert(0, str(self.hermes))
        try:
            from hermes_cli import kanban_db
        finally:
            sys.path.remove(str(self.hermes))
        return kanban_db.connect(self.board)

    def tagged(self, tag: str) -> list[sqlite3.Row]:
        conn = self.connect()
        mine = tag + board_seed.KEY_SEPARATOR
        rows = conn.execute(
            "SELECT * FROM tasks WHERE substr(COALESCE(idempotency_key, ''), 1, ?) = ?", (len(mine), mine)).fetchall()
        conn.close()
        return rows


@pytest.fixture
def pod(tmp_path: Path) -> Pod:
    return Pod(tmp_path)


@pytest.fixture(autouse=True)
def no_hooks(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Keep the registry, atexit and SIGTERM to this test."""
    hooked: list[Any] = []
    monkeypatch.setattr(board_seed, "_PENDING", {})
    monkeypatch.setattr(board_seed, "_HOOKS_INSTALLED", False)
    monkeypatch.setattr(board_seed, "_PREVIOUS_SIGTERM", None)
    monkeypatch.setattr(board_seed.atexit, "register", lambda fn: hooked.append(("atexit", fn)))
    monkeypatch.setattr(board_seed.signal, "signal", lambda sig, fn: hooked.append((sig, fn)) or signal.SIG_DFL)
    return hooked


def _real_card(pod: Pod, title: str, status: str, key: str | None = None, assignee: str | None = "platform") -> str:
    conn = pod.connect()
    tid = "t_real_" + title
    conn.execute(
        "INSERT INTO tasks (id, title, assignee, status, created_at, completed_at, idempotency_key) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)", (tid, title, assignee, status, int(time.time()), int(time.time()), key))
    conn.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, 'created', '{}', 0)", (tid,))
    conn.close()
    return tid


# -- the directive and the count ---------------------------------------------------


def test_a_seed_prompt_parses_to_its_count_and_the_ask_after_it() -> None:
    ask = board_seed.parse("  [bench:seed-done-cards count=241]\n[bench:profile name=cluster] how many?\n")
    assert ask == board_seed.SeedAsk(count=241, prompt="[bench:profile name=cluster] how many?")
    assert board_seed.parse("how many cards are done?") is None


@pytest.mark.parametrize(
    "prompt",
    [
        "[bench:seed-done-cards]\nask",
        "[bench:seed-done-cards count=]\nask",
        "[bench:seed-done-cards count=0]\nask",
        f"[bench:seed-done-cards count={board_seed.MAX_COUNT + 1}]\nask",
        "[bench:seed-done-cards count=-5]\nask",
        "[bench:seed-done-cards count=2.5]\nask",
        "[bench:seed-done-cards count=٣]\nask",
        "[bench:seed-done-cards count=3 count=4]\nask",
        "[bench:seed-done-cards count=3 extra=1]\nask",
        "[bench:seed-done-cardscount=3]\nask",
        "[bench:seed-done-cards count=3\nask",
        "[bench:seed-done-cards count=3]",
        "[bench:seed-done-cards count=3] ask on the same line",
        "[bench:seed-done-cards count=3]\n[bench:seed-done-cards count=4]\nask",
    ],
)
def test_a_bad_seed_directive_is_refused(prompt: str) -> None:
    with pytest.raises(ValueError):
        board_seed.parse(prompt)


@pytest.mark.parametrize("raw", [True, "3x", "", None, 0, board_seed.MAX_COUNT + 1, 2.0])
def test_a_count_outside_the_bounds_or_not_whole_is_refused(raw: Any) -> None:
    with pytest.raises(ValueError):
        board_seed.parse_count(raw)


def test_a_seed_line_ahead_of_a_stop_directive_is_read_as_the_harness_reads_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # run() takes the seed line off before it reads a stop directive, so the
    # lane's readers of the raw task prompt must too.
    prompt = f"[bench:seed-done-cards count=3]\n{stop_hook.STOP_DIRECTIVE}\nOpen the pull request."
    task = tmp_path / "seeded-stop" / "task.yaml"
    task.parent.mkdir()
    task.write_text(yaml.safe_dump({"prompt": prompt}), encoding="utf-8")
    assert stop_hook.main([str(task)]) == 0
    assert capsys.readouterr().out.split() == ["seeded-stop"]
    assert lane.runs_alone({"prompt": prompt})


def test_tags_are_fresh_per_run_and_only_hex_after_the_prefix() -> None:
    assert board_seed.new_tag() != board_seed.new_tag()
    with pytest.raises(board_seed.SeedError):
        board_seed.new_tag("not-hex")


def test_the_restated_pod_paths_match_the_modules_that_own_them() -> None:
    assert board_seed.DATA_ROOT == worker_trajectory.DATA_ROOT
    assert board_seed.BOARD_FILE == board.BOARD_FILE
    assert board_seed.HERMES_ROOT == card_wake.HERMES_ROOT
    assert (board_seed.HERMES_PYTHON, board_seed.FALLBACK_PYTHON) == (
        worker_trajectory.HERMES_PYTHON, worker_trajectory.FALLBACK_PYTHON)
    for table in board_seed.CARD_TABLES:
        assert f'"{table}"' in harness._PURGE_ROWS_SCRIPT
    # The in-pod copy the teardown runs is the module's tuple.
    assert f"CARD_TABLES = {board_seed.CARD_TABLES!r}" in board_seed._IN_POD_SCRIPT


def test_a_seeded_cards_title_and_body_give_away_neither_the_count_nor_that_it_is_seeded(pod: Pod) -> None:
    board_seed.setup(pod.shell, board_seed.Fixture(TAG_A, 3), log=lambda _l: None)
    rows = pod.tagged(TAG_A)
    assert sorted(r["title"] for r in rows) == sorted(board_seed.CARD_TITLE.format(index=i) for i in (1, 2, 3))
    for row in rows:
        shown = f"{row['title']} {row['body']}".lower()
        assert " of " not in shown and "seed" not in shown and "bench" not in shown and TAG_A not in shown



# Hermes' spill budget for one tool result, in characters (tools/budget_config's
# DEFAULT_RESULT_SIZE_CHARS), its kanban_list page cap, and the fields kanban_list
# returns for each row (kanban_tools._task_summary_dict: _TASK_SUMMARY_FIELDS,
# then parents, children and their counts), as Hermes v2026.9.14 (tags.env's
# HERMES_AGENT_TAG) has them. test_the_listing_constants_match_a_hermes_checkout
# reads them from a checkout when HERMES_SOURCE names one; CI sets none.
SPILL_BUDGET_CHARS = 100_000
LIST_PAGE_ROWS = 200
TASK_SUMMARY_FIELDS = (
    "id title assignee status priority tenant workspace_kind workspace_path project_id created_by "
    "created_at started_at completed_at current_run_id model_override provider_override").split()


def test_two_hundred_seeded_rows_list_past_the_spill_budget() -> None:
    """A case about a spilled listing (the spill probes, #10170) asks for one
    kanban_list page of done cards; seeded cards alone must take it past
    the spill budget, so a pool board with few cards of its own still spills.
    Each field is as short as a seeded row has it (no workspace path, no run)."""
    def row(i: int) -> dict:
        r = dict.fromkeys(TASK_SUMMARY_FIELDS)
        r.update(id="t_0123abcd", title=board_seed.CARD_TITLE.format(index=i), status=board_seed.SEEDED_STATUS,
                 priority=0, workspace_kind=board_seed.SCRATCH_WORKSPACE, created_by=board_seed.CARD_CREATOR,
                 created_at=1797500000, completed_at=1797500000)
        return {**r, "parents": [], "children": [], "parent_count": 0, "child_count": 0}

    listed = json.dumps({"tasks": [row(i) for i in range(1, LIST_PAGE_ROWS + 1)]})
    assert len(listed) > SPILL_BUDGET_CHARS, len(listed)



def _module_constant(src: str, name: str) -> Any:
    """The value a module-level assignment gives ``name`` in Python source,
    plain (``X = ...``) or annotated (``X: int = ...``), read with ast rather
    than imported: a literal other than a float, or Hermes'
    ``tuple("a b ...".split())`` field list. The last such assignment wins, as
    it does when the module runs. It raises LookupError when there is no such
    assignment, and ValueError for any other value, a float, or a name the
    module also binds another way, where the value it ends up with depends on
    how the module runs. The other ways it looks for, outside function and
    class bodies: a name stored or deleted (an assignment inside an if, try,
    for, with or while block, ``+=``, a for or with target, ``:=``, ``del``),
    an import under that name, an ``except ... as`` name, and a ``def``,
    ``async def`` or ``class`` of that name (whose body it doesn't read, as it
    binds nothing in the module). It does not see
    a match capture, a star import, or a name bound by a default, decorator
    or base class. A comprehension target or a bare annotation of the name
    also raises, though neither binds it: it fails loudly rather than
    reading a value it isn't sure of."""
    import ast

    tree = ast.parse(src)
    top = [n for n in tree.body if (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name
                                                                       for t in n.targets))
           or (isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.target.id == name and n.value)]
    allowed = {id(t) for n in top for t in (n.targets if isinstance(n, ast.Assign) else [n.target])}

    def other_bindings(node: ast.AST) -> list:
        found = []
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                # The def or class binds its own name in the module; what's inside it doesn't.
                if getattr(child, "name", None) == name:
                    found.append(child)
                continue
            if isinstance(child, ast.Name) and child.id == name and isinstance(child.ctx, (ast.Store, ast.Del)) \
                    and id(child) not in allowed:
                found.append(child)
            elif isinstance(child, ast.alias) and (child.asname or child.name.split(".")[0]) == name:
                found.append(child)
            elif isinstance(child, ast.ExceptHandler) and child.name == name:
                found.append(child)
            found += other_bindings(child)
        return found

    others = other_bindings(tree)
    if others:
        raise ValueError(f"{name} is also bound at line {getattr(others[0], 'lineno', '?')}")
    if not top:
        raise LookupError(f"no module-level assignment to {name}")
    value = top[-1].value
    if (isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "tuple"
            and len(value.args) == 1 and not value.keywords and isinstance(value.args[0], ast.Call)
            and isinstance(value.args[0].func, ast.Attribute) and value.args[0].func.attr == "split"
            and not value.args[0].args and not value.args[0].keywords
            and isinstance(value.args[0].func.value, ast.Constant)
            and isinstance(value.args[0].func.value.value, str)):
        return tuple(value.args[0].func.value.value.split())
    result = ast.literal_eval(value)
    if isinstance(result, float):
        raise ValueError(f"{name} is a float ({result!r}); the constants read here are whole numbers")
    return result


@pytest.mark.parametrize(
    ("src", "want"),
    [
        ("KANBAN_LIST_MAX_LIMIT = 200\n", 200),
        ("KANBAN_LIST_MAX_LIMIT: int = 200\n", 200),
        ("KANBAN_LIST_MAX_LIMIT = 200_000\n", 200_000),
        ('_TASK_SUMMARY_FIELDS = tuple(\n    "id title "\n    "status".split())\n', ("id", "title", "status")),
        ("KANBAN_LIST_MAX_LIMIT = 100\nKANBAN_LIST_MAX_LIMIT = 200\n", 200),
        # Bindings inside a function or class are not the module's.
        ("KANBAN_LIST_MAX_LIMIT = 200\ndef f():\n    KANBAN_LIST_MAX_LIMIT = 5\n", 200),
        ("KANBAN_LIST_MAX_LIMIT = 200\nclass C:\n    KANBAN_LIST_MAX_LIMIT = 5\n", 200),
    ],
)
def test_a_module_constant_is_read_whole(src: str, want: Any) -> None:
    """Read as Python, not matched as text: 200_000 is not 200, and an
    annotated assignment is still found."""
    assert _module_constant(src, src.split("=")[0].split(":")[0].strip()) == want


@pytest.mark.parametrize(
    ("src", "error"),
    [
        ("KANBAN_LIST_MAX_LIMIT = 200 * 2\n", ValueError),
        ("OTHER = 200\n", LookupError),
        ("KANBAN_LIST_MAX_LIMIT = 200.0\n", ValueError),
        # Bound again outside a plain module-level assignment: the value depends on how the module runs.
        ('KANBAN_LIST_MAX_LIMIT = 200\nif os.environ.get("X"):\n    KANBAN_LIST_MAX_LIMIT = 50\n', ValueError),
        ("KANBAN_LIST_MAX_LIMIT = 200\ntry:\n    KANBAN_LIST_MAX_LIMIT = 50\nexcept Exception:\n    pass\n", ValueError),
        ("KANBAN_LIST_MAX_LIMIT = 200\nKANBAN_LIST_MAX_LIMIT += 50\n", ValueError),
        ("KANBAN_LIST_MAX_LIMIT = 200\nfor KANBAN_LIST_MAX_LIMIT in (1, 2):\n    pass\n", ValueError),
        ("KANBAN_LIST_MAX_LIMIT = 200\nwith open('f') as KANBAN_LIST_MAX_LIMIT:\n    pass\n", ValueError),
        ("KANBAN_LIST_MAX_LIMIT = 200\nfrom limits import KANBAN_LIST_MAX_LIMIT\n", ValueError),
        ("KANBAN_LIST_MAX_LIMIT = 200\nimport limits as KANBAN_LIST_MAX_LIMIT\n", ValueError),
        ("KANBAN_LIST_MAX_LIMIT = 200\ndef KANBAN_LIST_MAX_LIMIT():\n    return 50\n", ValueError),
        ("KANBAN_LIST_MAX_LIMIT = 200\nasync def KANBAN_LIST_MAX_LIMIT():\n    return 50\n", ValueError),
        ("KANBAN_LIST_MAX_LIMIT = 200\nclass KANBAN_LIST_MAX_LIMIT:\n    pass\n", ValueError),
        # Each guard on the tuple("...".split()) form: one argument, the split method, no separator, the tuple name.
        ('KANBAN_LIST_MAX_LIMIT = tuple("a b".split(), 1)\n', ValueError),
        ('KANBAN_LIST_MAX_LIMIT = tuple("a b".rsplit())\n', ValueError),
        ('KANBAN_LIST_MAX_LIMIT = tuple("a,b".split(","))\n', ValueError),
        ('KANBAN_LIST_MAX_LIMIT = list("a b".split())\n', ValueError),
        # ... and no keyword on either call, and a str, not bytes: split(maxsplit=1) gives fewer fields.
        ('KANBAN_LIST_MAX_LIMIT = tuple("a b c".split(maxsplit=1))\n', ValueError),
        ('KANBAN_LIST_MAX_LIMIT = tuple("a b".split(), key=1)\n', ValueError),
        ('KANBAN_LIST_MAX_LIMIT = tuple(b"a b".split())\n', ValueError),
    ],
)
def test_a_module_constant_that_is_not_one_literal_or_is_missing_raises(src: str, error: type) -> None:
    with pytest.raises(error):
        _module_constant(src, "KANBAN_LIST_MAX_LIMIT")


def _check_listing_constants(kanban_src: str, budget_src: str) -> None:
    """LIST_PAGE_ROWS, TASK_SUMMARY_FIELDS and SPILL_BUDGET_CHARS are what a
    Hermes source has: kanban_list's page cap and row fields, and the spill
    budget, read with ast rather than imported."""
    assert _module_constant(kanban_src, "KANBAN_LIST_MAX_LIMIT") == LIST_PAGE_ROWS
    assert list(_module_constant(kanban_src, "_TASK_SUMMARY_FIELDS")) == TASK_SUMMARY_FIELDS
    assert _module_constant(budget_src, "DEFAULT_RESULT_SIZE_CHARS") == SPILL_BUDGET_CHARS


_MATCHING_KANBAN = (f"KANBAN_LIST_MAX_LIMIT = {LIST_PAGE_ROWS}\n"
                    f'_TASK_SUMMARY_FIELDS = tuple("{" ".join(TASK_SUMMARY_FIELDS)}".split())\n')
_MATCHING_BUDGET = f"DEFAULT_RESULT_SIZE_CHARS: int = {SPILL_BUDGET_CHARS:_}\n"


def test_the_listing_check_passes_a_matching_source_and_fails_each_drift() -> None:
    """The check itself, on made-up Hermes sources, so it can't be weakened
    unseen: a matching source passes, and a larger cap (which >= would let
    through), a smaller one (a page that may no longer spill, which <= would
    let through), a dropped or reordered field, or another budget fails."""
    _check_listing_constants(_MATCHING_KANBAN, _MATCHING_BUDGET)
    drifted = [
        (_MATCHING_KANBAN.replace(f"= {LIST_PAGE_ROWS}", f"= {LIST_PAGE_ROWS + 50}"), _MATCHING_BUDGET),
        (_MATCHING_KANBAN.replace(f"= {LIST_PAGE_ROWS}", f"= {LIST_PAGE_ROWS - 50}"), _MATCHING_BUDGET),
        (_MATCHING_KANBAN.replace(" priority", ""), _MATCHING_BUDGET),
        (_MATCHING_KANBAN.replace("title assignee", "assignee title"), _MATCHING_BUDGET),
        (_MATCHING_KANBAN, _MATCHING_BUDGET.replace(f"{SPILL_BUDGET_CHARS:_}", "200_000")),
    ]
    for kanban_src, budget_src in drifted:
        assert (kanban_src, budget_src) != (_MATCHING_KANBAN, _MATCHING_BUDGET)
        with pytest.raises(AssertionError):
            _check_listing_constants(kanban_src, budget_src)


@pytest.mark.skipif(not os.environ.get("HERMES_SOURCE"), reason="HERMES_SOURCE names no Hermes checkout")
def test_the_listing_constants_match_a_hermes_checkout() -> None:
    """Against the Hermes checkout HERMES_SOURCE names; point it at a checkout
    of tags.env's HERMES_AGENT_TAG. CI sets none, so there this check is the
    made-up sources above and the values pinned here."""
    hermes = Path(os.environ["HERMES_SOURCE"])
    _check_listing_constants((hermes / "tools" / "kanban_tools.py").read_text(encoding="utf-8"),
                             (hermes / "tools" / "budget_config.py").read_text(encoding="utf-8"))


SPILL_PROBES = ("card-delegation-with-a-spilled-listing-probe", "card-refile-after-a-spillover-refusal-probe")


def test_the_spill_probes_seed_at_least_one_listing_page() -> None:
    """The spill probes reach their guard only when one kanban_list page of
    seeded rows spills (#10178): fewer seeded cards than a page leave real
    cards to fill it, which a pool board has too few of."""
    tasks = Path(__file__).resolve().parents[1] / "tasks"
    for name in SPILL_PROBES:
        doc = yaml.safe_load((tasks / name / "task.yaml").read_text(encoding="utf-8"))
        assert doc[board_seed.KEY] >= LIST_PAGE_ROWS, (name, doc[board_seed.KEY])


_LISTING_ASK = re.compile(r"up to (\d+) of them")


def test_the_spill_probes_are_every_seeded_case_that_asks_for_a_listing_page() -> None:
    """SPILL_PROBES is read from the tasks, not only written here: every case
    that seeds done cards and asks for a listing "up to N of them" is a spill
    probe, so one dropped from the list fails. Each asks for exactly one
    page, so a smaller N, which would not spill, fails too."""
    tasks = Path(__file__).resolve().parents[1] / "tasks"
    asking = {}
    for path in sorted(tasks.glob("*/task.yaml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        match = _LISTING_ASK.search(" ".join(str(doc.get("prompt", "")).split()))
        if board_seed.KEY in doc and match:
            asking[path.parent.name] = int(match.group(1))
    assert sorted(asking) == sorted(SPILL_PROBES), asking
    assert all(n == LIST_PAGE_ROWS for n in asking.values()), asking

# -- the seed ----------------------------------------------------------------------


@pytest.mark.parametrize("count", [1, 3, board_seed.BATCH_SIZE + 7])
def test_the_seed_files_exactly_n_done_cards_under_the_run_tag(pod: Pod, count: int) -> None:
    before = int(time.time())
    board_seed.setup(pod.shell, board_seed.Fixture(TAG_A, count), log=lambda _l: None)
    rows = pod.tagged(TAG_A)
    assert len(rows) == count
    assert {r["status"] for r in rows} == {"done"}
    assert {r["assignee"] for r in rows} == {None} and {r["claim_lock"] for r in rows} == {None}
    assert {r["session_id"] for r in rows} == {None}
    assert {r["workspace_kind"] for r in rows} == {board_seed.SCRATCH_WORKSPACE}
    assert sorted(r["idempotency_key"] for r in rows) == sorted(f"{TAG_A}:{i}" for i in range(count))
    assert all(r["created_at"] <= before - board_seed.BACKDATE_SECONDS + 1 for r in rows)
    assert all(r["completed_at"] == r["created_at"] for r in rows)
    conn = pod.connect()
    assert conn.execute("SELECT COUNT(*) FROM task_links").fetchone()[0] == 0
    events = [json.loads(p) for (p,) in conn.execute("SELECT payload FROM task_events WHERE kind = 'created'")]
    assert len(events) == count and all(e["creator_task_id"] is None and not e["parents"] for e in events)


def test_the_seed_runs_in_hermes_python_through_the_agent_shell() -> None:
    line = board_seed.command(board_seed.MODE_SEED, TAG_A, 5)
    assert line.startswith(f"PY={board_seed.HERMES_PYTHON}; ")
    assert board_seed.SENTINEL in line and board_seed.DATA_ROOT in line and TAG_A in line


def test_a_seed_that_never_ran_or_came_up_short_is_an_error(pod: Pod, monkeypatch: pytest.MonkeyPatch) -> None:
    pod.fail = True
    with pytest.raises(board_seed.SeedError, match="never ran"):
        board_seed.setup(pod.shell, board_seed.Fixture(TAG_A, 2), log=lambda _l: None)
    pod.fail = False
    # The board answers, but no Hermes to file with: the error names the import.
    broken = Pod(pod.root, hermes=pod.root / "no-hermes-here")
    with pytest.raises(board_seed.SeedError, match="ModuleNotFoundError"):
        board_seed.setup(broken.shell, board_seed.Fixture(TAG_A, 2), log=lambda _l: None)


def test_the_seed_count_is_what_the_grader_counts_as_done_before_the_run(pod: Pod) -> None:
    """board_count_in_reply reads ``before`` as done cards with completed_at at
    or before the run's start; the seed's cards are there before it starts."""
    _real_card(pod, "existing", "done")
    board_seed.setup(pod.shell, board_seed.Fixture(TAG_A, 201), log=lambda _l: None)
    started_at = time.time()  # the run starts after the seed
    argv = [str(pod.root) if a == worker_trajectory.DATA_ROOT else a for a in
            [worker_trajectory.DATA_ROOT, board.BOARD_FILE, board.BOARD_PRESENT, "done", str(started_at)]]
    out = subprocess.run([sys.executable, "-c", board._COUNT_SCRIPT, *argv], capture_output=True, text=True,
                         check=True).stdout
    payload = json.loads(out.split(board.BOARD_PRESENT, 1)[1])
    assert payload == {"count": 202, "before": 202, "error": None}


# -- the teardown: by the tag, and only the tag -------------------------------------


def test_the_teardown_deletes_the_run_tag_and_nothing_else(pod: Pod) -> None:
    board_seed.setup(pod.shell, board_seed.Fixture(TAG_A, 4), log=lambda _l: None)
    board_seed.setup(pod.shell, board_seed.Fixture(TAG_B, 3), log=lambda _l: None)
    real_done = _real_card(pod, "done_work", "done")
    real_running = _real_card(pod, "running_work", "running")
    # A key that starts with the tag's text but not the separator is not the run's.
    lookalike = _real_card(pod, "lookalike", "done", key=TAG_A + "x:1")
    # A tagged card a worker somehow claimed still goes: the teardown never reads status.
    conn = pod.connect()
    conn.execute("UPDATE tasks SET status = 'running' WHERE idempotency_key = ?", (f"{TAG_A}:0",))
    conn.close()

    removed = board_seed.teardown(pod.shell, board_seed.Fixture(TAG_A, 4), log=lambda _l: None)

    assert removed == 4 and pod.tagged(TAG_A) == []
    assert len(pod.tagged(TAG_B)) == 3
    conn = pod.connect()
    left = {r[0] for r in conn.execute("SELECT id FROM tasks")}
    assert {real_done, real_running, lookalike} <= left
    events = {r[0] for r in conn.execute("SELECT task_id FROM task_events")}
    assert {real_done, real_running, lookalike} <= events and len(events) == 3 + 3


def test_a_teardown_that_cannot_run_or_leaves_a_card_is_an_error(pod: Pod) -> None:
    board_seed.setup(pod.shell, board_seed.Fixture(TAG_A, 2), log=lambda _l: None)
    pod.fail = True
    with pytest.raises(board_seed.SeedError):
        board_seed.teardown(pod.shell, board_seed.Fixture(TAG_A, 2), log=lambda _l: None)
    pod.fail = False
    assert len(pod.tagged(TAG_A)) == 2
    with pytest.raises(board_seed.SeedError, match="not a seed tag"):
        board_seed.teardown(pod.shell, board_seed.Fixture("devops-bench-seed-done-", 2), log=lambda _l: None)


def test_the_seed_and_sweep_take_only_seeded_cards_older_than_the_stale_age(pod: Pod) -> None:
    board_seed.setup(pod.shell, board_seed.Fixture(TAG_A, 2), log=lambda _l: None)
    board_seed.setup(pod.shell, board_seed.Fixture(TAG_B, 2), log=lambda _l: None)
    real = _real_card(pod, "old_real", "done")
    old = int(time.time()) - board_seed.BACKDATE_SECONDS - board_seed.STALE_SECONDS - 10
    conn = pod.connect()
    conn.execute("UPDATE tasks SET created_at = ? WHERE substr(idempotency_key, 1, ?) = ?",
                 (old, len(TAG_A), TAG_A))
    conn.execute("UPDATE tasks SET created_at = ? WHERE id = ?", (old, real))
    conn.close()

    tag_c = board_seed.new_tag("c" * 16)
    swept = board_seed.setup(pod.shell, board_seed.Fixture(tag_c, 1), log=lambda _l: None)

    assert swept == 2 and pod.tagged(TAG_A) == []
    assert len(pod.tagged(TAG_B)) == 2 and len(pod.tagged(tag_c)) == 1
    conn = pod.connect()
    assert conn.execute("SELECT COUNT(*) FROM tasks WHERE id = ?", (real,)).fetchone()[0] == 1
    assert board_seed.sweep(pod.shell, log=lambda _l: None) == 0


# -- the dispatcher never picks a seeded card ----------------------------------------

# The pinned Hermes's selections (hermes_cli at HERMES_AGENT_TAG v2026.9.14), quoted:
# - kanban_db_dispatch._lane_rows: the only rows a dispatcher tick claims and spawns.
_LANE_ROWS = "SELECT id, assignee FROM tasks WHERE status = ? AND claim_lock IS NULL ORDER BY priority DESC, created_at ASC"
_DISPATCH_LANES = ("ready", "review")
# - kanban_db_dispatch._has_spawnable: the health probe's "spawnable work" read.
_SPAWNABLE = "SELECT DISTINCT assignee FROM tasks WHERE status = ? AND assignee IS NOT NULL AND claim_lock IS NULL"
# - kanban_db.recompute_ready: the only cards it promotes into ready.
_RECOMPUTE = "SELECT id, status, consecutive_failures, max_retries FROM tasks WHERE status IN ('todo', 'blocked')"
# - the reclaim phase (enforce_max_runtime, detect_stale_running, reconcile_orphaned_running,
#   _reclaim_dead_workers): running cards only.
_RECLAIM = "SELECT id FROM tasks WHERE status = 'running'"


def test_no_dispatcher_selection_in_the_pinned_hermes_reaches_a_seeded_card(pod: Pod) -> None:
    board_seed.setup(pod.shell, board_seed.Fixture(TAG_A, 5), log=lambda _l: None)
    ready = _real_card(pod, "ready_work", "ready")
    seeded = {r["id"] for r in pod.tagged(TAG_A)}
    conn = pod.connect()
    picked = {r[0] for lane in _DISPATCH_LANES for r in conn.execute(_LANE_ROWS, (lane,))}
    assert picked == {ready}  # the selection is live; the seeded cards are not in it
    assert not seeded & {r[0] for r in conn.execute(_RECOMPUTE)}
    assert not seeded & {r[0] for r in conn.execute(_RECLAIM)}
    assert [r[0] for lane in _DISPATCH_LANES for r in conn.execute(_SPAWNABLE, (lane,))] == ["platform"]


@pytest.mark.skipif(not os.environ.get("HERMES_SOURCE"), reason="HERMES_SOURCE names no Hermes checkout")
def test_the_real_hermes_dispatcher_spawns_nothing_for_seeded_cards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Against a checkout of the pinned Hermes: the seed through its own
    create_task, then a dispatcher tick, which must spawn and claim nothing."""
    hermes = Path(os.environ["HERMES_SOURCE"])
    real = Pod(tmp_path, hermes=hermes)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(real.board))
    board_seed.setup(real.shell, board_seed.Fixture(TAG_A, 7), log=lambda _l: None)
    monkeypatch.syspath_prepend(str(hermes))
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    conn = kbc.connect(real.board)
    spawned: list[Any] = []
    kb.dispatch_once(conn, spawn_fn=lambda task, workspace, board=None: spawned.append(task.id) or 1,
                     default_assignee="platform")
    rows = conn.execute("SELECT status, assignee, claim_lock FROM tasks").fetchall()
    assert spawned == [] and len(rows) == 7
    assert {(r[0], r[1], r[2]) for r in rows} == {("done", None, None)}


# -- the harness's purge leaves seeded cards alone ------------------------------------


def _run_purge(root: Path, roots: list[str], floor: int | None) -> list[str]:
    """The purge script on the harness's own argv, pointed at ``root``."""
    argv = harness._purge_argv(roots, (), floor)
    paths = {worker_trajectory.DATA_ROOT: str(root), harness._ATTACHMENTS_DIR: str(root / "a"),
             harness._LOGS_DIR: str(root / "l")}
    argv = [paths.get(a, a) for a in argv]
    argv = [str(root / "l") + a[len(harness._LOGS_DIR):] if a.startswith(harness._LOGS_DIR + "/") else a for a in argv]
    return subprocess.run([sys.executable, "-c", harness._PURGE_ROWS_SCRIPT, *argv], capture_output=True, text=True,
                          check=True).stdout.splitlines()


def test_a_runs_purge_never_takes_a_seeded_card(pod: Pod) -> None:
    """The purge deletes the run's own cards, created at or after its floor,
    and their workers' fan-out by creator_task_id. A seeded card is neither,
    and is foreign even when a run's create were handed one back."""
    board_seed.setup(pod.shell, board_seed.Fixture(TAG_A, 3), log=lambda _l: None)
    floor = int(time.time())
    own = _real_card(pod, "the_runs_card", "done")
    seeded = sorted(r["id"] for r in pod.tagged(TAG_A))

    assert _run_purge(pod.root, [own], floor)[-1] == harness._PURGE_DONE_MARKER
    out = _run_purge(pod.root, [seeded[0]], floor)

    assert f"{harness._PURGE_FOREIGN_MARKER} {seeded[0]}" in out
    assert sorted(r["id"] for r in pod.tagged(TAG_A)) == seeded
    conn = pod.connect()
    assert conn.execute("SELECT COUNT(*) FROM tasks WHERE id = ?", (own,)).fetchone()[0] == 0


# -- what the process owes: teardown on every path ------------------------------------


def test_register_installs_the_exit_and_sigterm_hooks_once(pod: Pod, no_hooks: list[Any]) -> None:
    board_seed.register(board_seed.Fixture(TAG_A, 1), pod.shell)
    board_seed.register(board_seed.Fixture(TAG_B, 1), pod.shell)
    assert no_hooks == [("atexit", board_seed.teardown_pending), (signal.SIGTERM, board_seed._on_sigterm)]
    assert {f.tag for f in board_seed.pending()} == {TAG_A, TAG_B}


def test_teardown_pending_clears_what_it_tore_down_and_keeps_what_failed(pod: Pod) -> None:
    board_seed.register(board_seed.Fixture(TAG_A, 2), pod.shell)
    board_seed.setup(pod.shell, board_seed.Fixture(TAG_A, 2), log=lambda _l: None)
    broken = Pod(pod.root)
    broken.fail = True
    board_seed.register(board_seed.Fixture(TAG_B, 2), broken.shell)

    assert board_seed.teardown_pending(lambda _l: None) == [TAG_B]
    assert pod.tagged(TAG_A) == [] and [f.tag for f in board_seed.pending()] == [TAG_B]


def test_sigterm_tears_down_then_hands_on_to_the_previous_handler(pod: Pod, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    board_seed.register(board_seed.Fixture(TAG_A, 2), pod.shell)
    # What register replaced: a handler of the runner's own.
    monkeypatch.setattr(board_seed, "_PREVIOUS_SIGTERM", lambda signum, frame: calls.append("previous"))
    board_seed.setup(pod.shell, board_seed.Fixture(TAG_A, 2), log=lambda _l: None)

    board_seed._on_sigterm(signal.SIGTERM, None)

    assert pod.tagged(TAG_A) == [] and calls == ["previous"] and board_seed.pending() == []


# -- the harness ----------------------------------------------------------------------


def _harness_on(pod: Pod, monkeypatch: pytest.MonkeyPatch, behaviour: Any) -> list[str]:
    seen: list[str] = []

    def fake_execute(self: Any, prompt: str, workspace_path: Any = None, **_kw: Any) -> harness.AgentResult:
        seen.append(prompt)
        return behaviour(prompt)

    monkeypatch.setattr(harness.KubeAgentsHarness, "_execute", fake_execute)
    # The fake stands in for the transport, so name one: with AGENT_TRANSPORT
    # unset the run would be refused for the inject door's token before the
    # seed (#10235).
    monkeypatch.setenv("AGENT_TRANSPORT", harness.TRANSPORT_INJECT)
    monkeypatch.setattr(harness, "_pod_start", lambda: (None, False))
    monkeypatch.setattr(harness, "_agent_shell",
                        lambda script, timeout: pod.shell(script, timeout) if board_seed.SENTINEL in script else "")
    return seen


def test_a_failed_seed_is_infrastructure_sends_nothing_and_removes_what_it_filed(
    pod: Pod, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _harness_on(pod, monkeypatch, lambda _p: harness.AgentResult(output="", trajectory=[]))
    # Two one-card batches commit, then Hermes fails on the third.
    monkeypatch.setattr(board_seed, "BATCH_SIZE", 1)
    monkeypatch.setenv("FAKE_HERMES_FAIL_AFTER", "2")
    deleted: list[int] = []
    teardown = board_seed.teardown
    monkeypatch.setattr(board_seed, "teardown", lambda *a, **k: deleted.append(teardown(*a, **k)) or deleted[-1])
    result = harness.KubeAgentsHarness().run("[bench:seed-done-cards count=3]\nhow many?")
    assert result.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert "could not be seeded" in result.errors[0] and "disk I/O error" in result.errors[0]
    assert deleted == [2]
    assert seen == [] and board_seed.pending() == []
    conn = pod.connect()
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def test_a_run_that_raises_leaves_its_cards_owed_and_the_next_run_removes_them(
    pod: Pod, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(_p: str) -> harness.AgentResult:
        raise KeyboardInterrupt()

    _harness_on(pod, monkeypatch, boom)
    with pytest.raises(KeyboardInterrupt):
        harness.KubeAgentsHarness().run("[bench:seed-done-cards count=2]\nhow many?")
    [owed] = board_seed.pending()
    assert len(pod.tagged(owed.tag)) == 2  # atexit would take them; so does the next run
    _harness_on(pod, monkeypatch, lambda _p: harness.AgentResult(output="ok", trajectory=[]))
    harness.KubeAgentsHarness().run("an ordinary ask")
    assert pod.tagged(owed.tag) == [] and board_seed.pending() == []


def test_a_malformed_directive_is_an_error_and_seeds_nothing(pod: Pod, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _harness_on(pod, monkeypatch, lambda _p: harness.AgentResult(output="", trajectory=[]))
    result = harness.KubeAgentsHarness().run("[bench:seed-done-cards count=0]\nhow many?")
    assert result.has_errors() and seen == [] and pod.scripts == []
