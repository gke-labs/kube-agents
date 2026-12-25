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

"""Tests for the harness entry that holds a turn's web search count
(``web_searches``), and for the case that grades it."""

from __future__ import annotations

from typing import Any

import pytest
from kube_agents_bench import cases, harness, web_searches
from kube_agents_bench import inject_transport as inject
from test_session_trajectory import TASKS, _case_check, _grade

TASK = "task-7"
CASE = "cluster-profile-searches-the-web-for-a-fresh-fact"
LEAF = "the-turn-recorded-a-web-search"
TOKENS = {"input": 1500, "output": 200}


def fold_of(count: int | None, *, usage: dict[str, int | None] | None = TOKENS, partial: bool = False) -> inject.Fold:
    """A fold whose usage read answered, with ``count`` as its web searches."""
    fold = inject.Fold(TASK)
    fold.usage_read = inject.USAGE_READ_ANSWERED
    fold.usage, fold.web_searches, fold.usage_partial = usage, count, partial
    return fold


def entry_of(count: int) -> dict[str, Any]:
    return {"name": "harness_web_searches", "args": {"count": count}, "result": {"task": TASK}, "status": "completed"}


@pytest.mark.parametrize("count", [1, 12])
def test_a_whole_usage_with_a_count_gives_the_entry(count: int) -> None:
    assert web_searches.entry(TASK, fold_of(count)) == entry_of(count)


@pytest.mark.parametrize(
    "fold",
    [
        inject.Fold(TASK),
        fold_of(None),
        fold_of(3, partial=True),
        fold_of(3, usage=None),
    ],
    ids=["no-usage", "no-count", "partial", "count-with-no-front-door-usage"],
)
def test_every_other_fold_gives_no_entry(fold: inject.Fold) -> None:
    """No usage read, a usage that names no search, a partial sum, and a
    count with no usage object for the front door."""
    assert web_searches.entry(TASK, fold) is None


def exchange_of(fold: inject.Fold, task_id: str = TASK) -> inject.Exchange:
    return inject.Exchange(fold=fold, outcome=inject.OUTCOME_TERMINAL, conversation="inject:run/case/1", task_id=task_id)


def test_inject_result_puts_the_entry_last_on_the_trajectory() -> None:
    fold = fold_of(2)
    fold.route = inject.ROUTE_PLATFORM
    result = harness._inject_result(exchange_of(fold), {})
    assert [e for e in result.trajectory if e["name"] == web_searches.ENTRY] == [entry_of(2)]
    assert result.trajectory[-1] == entry_of(2)


def test_inject_result_writes_no_entry_for_a_turn_with_no_task() -> None:
    fold = fold_of(2)
    fold.route = inject.ROUTE_PLATFORM
    result = harness._inject_result(exchange_of(fold, task_id=""), {})
    assert web_searches.ENTRY not in {e["name"] for e in result.trajectory}


def test_the_entry_is_a_harness_written_entry() -> None:
    """A lossy trace says nothing about it, so a leaf naming it alone is
    graded on every record; and it is no action of the front door."""
    assert web_searches.ENTRY in cases.HARNESS_WRITTEN_ENTRIES
    assert web_searches.ENTRY in harness._FRONT_DOOR_NON_ACTION_TOOLS
    assert LEAF not in cases.load_case(TASKS / CASE / "task.yaml").transport_blind_checks


@pytest.mark.parametrize(
    "entry, status",
    [
        # A record with no entry of the name: a turn that recorded no search,
        # or a turn whose whole usage the harness does not hold.
        ({"name": inject.ROUTE_ENTRY, "args": {"route": inject.ROUTE_PLATFORM}, "status": "completed"}, "fail"),
        (entry_of(1), "pass"),
        (entry_of(12), "pass"),
    ],
    ids=["no-entry", "one", "twelve"],
)
def test_the_cases_leaf_grades_the_record(entry: dict[str, Any], status: str) -> None:
    """The leaf as the case file holds it: a fail, never an error, with no entry."""
    assert _grade(_case_check(CASE, LEAF), entry) == status
