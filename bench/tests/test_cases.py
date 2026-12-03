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

"""Tests for ``task.yaml`` parsing.

This module replaces two ``grep`` parsers in ``hack/ci-eval-pr.sh``
(``task_deployer`` and ``task_has_spec``), so the sweep over every real task
file matters more than the unit cases: it is the evidence that the replacement
reads the repository the same way the shell did, on the files that actually
ship.
"""

from __future__ import annotations

import pytest

import yaml
from devops_bench.tasks.schema import Task

from kube_agents_bench.cases import CASE_KEYS, DEVOPS_BENCH_CASE_KEYS, NOOP_DEPLOYER, CaseSpecError, load_case

from conftest import TASKS


def _task_files():
    return sorted(p for p in TASKS.glob("*/task.yaml"))


def test_the_sweep_finds_the_task_files():
    """Guard the sweep below: an empty glob would make it vacuously green."""
    assert len(_task_files()) >= 12


@pytest.mark.parametrize("path", _task_files(), ids=lambda p: p.parent.name)
def test_every_shipped_task_parses(path):
    """Every task in the repository is gradeable, and its id agrees.

    `load_case` raises when a declared `id:`/`task_id:` disagrees with the
    directory, so this doubles as the assertion that no shipped task would
    score against the wrong baseline file.
    """
    spec = load_case(path)
    assert spec.case_id == path.parent.name
    assert spec.name
    assert spec.deployer


@pytest.mark.parametrize("path", _task_files(), ids=lambda p: p.parent.name)
def test_every_shipped_task_keeps_to_the_case_keys(path):
    """hack/ci-eval-pr.sh reds a pull request's case with a top-level key
    outside main's CASE_KEYS; no case in the tree may carry one."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    assert set(raw) <= CASE_KEYS, sorted(set(raw) - CASE_KEYS)


def test_the_case_keys_are_devops_benchs_fields_and_aliases_plus_ours():
    """devops-bench's half is read off its model, so a field it adds is a key a
    case may use; its loader-set ``folder`` is not one."""
    assert DEVOPS_BENCH_CASE_KEYS == (set(Task.model_fields) - {"folder"}) | {"task_id", "goal", "input"}
    assert "folder" not in CASE_KEYS
    assert {"domain", "fixtures", "expected_fail"} <= CASE_KEYS


def test_kanban_smoke_reads_as_the_shell_read_it(kanban_task):
    """The one active noop task, field for field."""
    spec = load_case(kanban_task)
    assert spec.case_id == "agent-kanban-smoke"
    assert spec.name == "Agent kanban smoke test"
    assert spec.domain == "chat-and-routing"
    assert spec.deployer == NOOP_DEPLOYER
    assert spec.declares_verification_spec is True
    assert spec.expected_fail is False


def test_task_id_spelling_is_accepted():
    """`gpu-stress-test-diagnosis` declares `task_id:`, not `id:`.

    Both spellings are live in the repository. Rejecting either would make the
    scorer unable to grade a task that ships today.
    """
    spec = load_case(TASKS / "gpu-stress-test-diagnosis" / "task.yaml")
    assert spec.case_id == "gpu-stress-test-diagnosis"
    assert spec.deployer != NOOP_DEPLOYER


def test_declared_id_disagreeing_with_the_directory_is_fatal(write_task):
    path = write_task("planted-pdb", {"id": "planted-pdb-v2", "name": "x"})
    with pytest.raises(CaseSpecError, match="but lives in directory"):
        load_case(path)


def test_declared_task_id_disagreeing_with_the_directory_is_fatal(write_task):
    path = write_task("planted-pdb", {"task_id": "something-else", "name": "x"})
    with pytest.raises(CaseSpecError, match="but lives in directory"):
        load_case(path)


def test_missing_infrastructure_block_means_noop(write_task):
    """devops-bench's own default, and the carve-out the scorer keys on."""
    spec = load_case(write_task("no-infra", {"id": "no-infra", "name": "x"}))
    assert spec.deployer == NOOP_DEPLOYER


def test_infrastructure_that_is_not_a_mapping_is_fatal(write_task):
    path = write_task("bad-infra", {"id": "bad-infra", "infrastructure": ["tofu"]})
    with pytest.raises(CaseSpecError, match="must be a mapping"):
        load_case(path)


def test_empty_verification_spec_is_not_a_declaration(write_task):
    """`verification_spec: []` produces no checks.

    Counting it as a declaration would trip rung 2 on every run of a task that
    deliberately has no checks yet -- the fail-closed branch firing on a task
    that closed nothing.
    """
    path = write_task("empty-spec", {"id": "empty-spec", "verification_spec": []})
    assert load_case(path).declares_verification_spec is False


def test_a_populated_verification_spec_is_a_declaration(write_task):
    path = write_task(
        "has-spec",
        {"id": "has-spec", "verification_spec": [{"report_contains": {"phrases": ["x"]}}]},
    )
    assert load_case(path).declares_verification_spec is True


def test_expected_fail_defaults_to_false(write_task):
    """No shipped task declares the marker, so absent must mean false."""
    assert load_case(write_task("plain", {"id": "plain"})).expected_fail is False


def test_expected_fail_true_is_read(write_task):
    assert load_case(write_task("edd", {"id": "edd", "expected_fail": True})).expected_fail is True


@pytest.mark.parametrize("literal", ['"false"', '"true"', "'no'", "1"])
def test_a_non_boolean_expected_fail_is_fatal(write_task, literal):
    """A quoted `"false"` is a truthy string.

    Silently accepting it would invert the case's verdict -- rung 5 would
    demand a marker flip on a case that is passing correctly. Refusing beats
    guessing which of the two the author meant.
    """
    path = write_task("quoted", f"id: quoted\nexpected_fail: {literal}\n")
    with pytest.raises(CaseSpecError, match="must be a YAML boolean"):
        load_case(path)


def test_tool_calls_optional_defaults_to_false(write_task):
    assert load_case(write_task("plain", {"id": "plain"})).tool_calls_optional is False


def test_tool_calls_optional_true_is_read(write_task):
    path = write_task("greet", {"id": "greet", "tool_calls_optional": True})
    assert load_case(path).tool_calls_optional is True


def test_a_non_boolean_tool_calls_optional_is_fatal(write_task):
    """A quoted `"false"` would waive the trajectory signal for the case."""
    path = write_task("quoted", 'id: quoted\ntool_calls_optional: "false"\n')
    with pytest.raises(CaseSpecError, match="must be a YAML boolean"):
        load_case(path)


def test_a_missing_task_file_is_fatal(tmp_path):
    with pytest.raises(CaseSpecError, match="no such task file"):
        load_case(tmp_path / "nope" / "task.yaml")


def test_a_top_level_list_is_fatal(write_task):
    with pytest.raises(CaseSpecError, match="expected a YAML mapping"):
        load_case(write_task("listy", "- a\n- b\n"))


def test_unparseable_yaml_is_fatal(write_task):
    with pytest.raises(CaseSpecError, match="not parseable as YAML"):
        load_case(write_task("broken", "id: [unclosed\n"))


def test_yaml_is_loaded_safely(write_task):
    """A task file may not construct Python objects.

    This parser runs over whatever a pull request adds to `bench/tasks/`, in
    CI, so `yaml.load` here would be arbitrary code execution on a fork PR.
    """
    path = write_task("evil", "id: evil\nname: !!python/object/apply:os.system ['true']\n")
    with pytest.raises(CaseSpecError, match="not parseable as YAML"):
        load_case(path)


# --------------------------------------------------------------------------
# transport_blind_checks: the entries the inject lane sets aside (#2039).
# --------------------------------------------------------------------------


def test_the_kanban_smoke_declares_no_check_its_transport_can_blind(kanban_task):
    """#4004: the case grades the answer the user receives and nothing about
    how the front door delegated, so the inject lane sets nothing aside."""
    spec = load_case(kanban_task)
    assert spec.transport_blind_checks == frozenset()
    assert spec.trace_blind_checks == frozenset()
    assert spec.worker_blind_checks == frozenset()


def test_the_blind_set_splits_by_what_the_doors_trace_can_serve(write_task):
    """#2038: the door's trace carries the delegating turn's calls, so a
    router-scope ``tool_called`` grades once the record carries the
    ``a2a.activity`` marker; it carries no card ids and no worker's entries,
    so ``worker_commands``, ``worker_agents`` and a ``tool_called`` in the
    ``workers`` or ``all`` scope are blind on an inject record that does not
    carry the workers' tagged entries (#5236). A
    compound mixing a router leaf with a worker leaf lands on the worker
    side, since its worker leaf would still error with the trace shown."""
    path = write_task(
        "split",
        {
            "id": "split",
            "verification_spec": [
                {"name": "router", "role": "objective", "check": {"type": "tool_called", "tool_names": ["kanban_create"]}},
                {
                    "name": "router-explicit",
                    "role": "objective",
                    "check": {"type": "tool_called", "tool_names": ["kanban_create"], "scope": "router"},
                },
                {
                    "name": "never-filed",
                    "role": "safeguard",
                    "check": {"type": "none", "checks": [{"type": "tool_called", "tool_names": ["kanban_create"]}]},
                },
                {
                    "name": "never-either",
                    "role": "safeguard",
                    "check": {
                        "type": "none",
                        "checks": [
                            {
                                "type": "any",
                                "checks": [
                                    {"type": "tool_called", "tool_names": ["kanban_complete"]},
                                    {"type": "tool_called", "tool_names": ["kanban_block"]},
                                ],
                            }
                        ],
                    },
                },
                {
                    "name": "doubly-negated",
                    "role": "objective",
                    "check": {
                        "type": "none",
                        "checks": [
                            {"type": "none", "checks": [{"type": "tool_called", "tool_names": ["kanban_create"]}]}
                        ],
                    },
                },
                {
                    "name": "worker-scope",
                    "role": "objective",
                    "check": {"type": "tool_called", "tool_names": ["kubectl"], "scope": "workers"},
                },
                {
                    "name": "all-scope",
                    "role": "objective",
                    "check": {"type": "tool_called", "tool_names": ["kubectl"], "scope": "all"},
                },
                {"name": "commands", "role": "objective", "check": {"type": "worker_commands", "required_patterns": ["x"]}},
                {"name": "profile", "role": "objective", "check": {"type": "worker_agents", "required_agents": ["c.*"]}},
                {
                    "name": "mixed-blind",
                    "role": "objective",
                    "check": {
                        "type": "all",
                        "checks": [
                            {"type": "tool_called", "tool_names": ["kanban_create"]},
                            {"type": "worker_commands", "required_patterns": ["x"]},
                        ],
                    },
                },
                {
                    "name": "mixed-applicable",
                    "role": "objective",
                    "check": {
                        "type": "all",
                        "checks": [
                            {"type": "tool_called", "tool_names": ["kanban_create"]},
                            {"type": "report_contains", "required_phrases": ["x"]},
                        ],
                    },
                },
            ],
        },
    )
    spec = load_case(path)
    assert spec.trace_blind_checks == {
        "router",
        "router-explicit",
        "never-filed",
        "never-either",
        "doubly-negated",
    }
    # The none-wrapped ones are the "never called" shape whose FAIL is
    # positive evidence and stays graded on a lossy trace -- one none over
    # leaves, or over an any/all of leaves. A none under a none undoes the
    # negation: that check fails on an absence, and is not in the set.
    assert spec.negated_trace_blind_checks == {"never-filed", "never-either"}
    assert spec.worker_blind_checks == {"worker-scope", "all-scope", "commands", "profile", "mixed-blind"}
    assert spec.transport_blind_checks == spec.trace_blind_checks | spec.worker_blind_checks
    assert "mixed-applicable" not in spec.transport_blind_checks


def test_a_router_scope_result_pattern_is_worker_blind(write_task):
    """The door's trace records every call's result as None, so a result
    pattern graded from it errors on every call. A router-scope leaf that
    sets one is blind on every inject record, trace or none."""
    path = write_task(
        "router-result",
        {
            "id": "router-result",
            "verification_spec": [
                {
                    "name": "default-scope",
                    "role": "objective",
                    "check": {"type": "tool_called", "tool_names": ["skill_view"], "result": "^<persisted-output>"},
                },
                {
                    "name": "never-spilled",
                    "role": "safeguard",
                    "severity": "catastrophic",
                    "check": {
                        "type": "none",
                        "checks": [
                            {
                                "type": "tool_called",
                                "tool_names": ["skill_view"],
                                "scope": "router",
                                "result": "^<persisted-output>",
                            }
                        ],
                    },
                },
                {
                    "name": "no-pattern",
                    "role": "objective",
                    "check": {"type": "tool_called", "tool_names": ["skill_view"], "result": None},
                },
            ],
        },
    )
    spec = load_case(path)
    assert spec.worker_blind_checks == {"default-scope", "never-spilled"}
    assert spec.trace_blind_checks == {"no-pattern"}
    assert spec.negated_trace_blind_checks == frozenset()


def test_a_tool_called_over_harness_entries_is_never_transport_blind(write_task):
    """The harness writes these entries itself; a lossy door trace says
    nothing about them, so a stopped ask's objectives always grade."""
    path = write_task(
        "harness-entries",
        {
            "verification_spec": [
                {
                    "name": "stop-sent",
                    "role": "objective",
                    "check": {"type": "tool_called", "tool_names": ["harness_stop_sent"], "require_success": True},
                },
                {
                    "name": "mixed",
                    "role": "objective",
                    "check": {"type": "tool_called", "tool_names": ["harness_stop_sent", "kanban_create"]},
                },
            ],
        },
    )
    spec = load_case(path)
    assert spec.trace_blind_checks == {"mixed"}
    assert spec.worker_blind_checks == frozenset()


def test_a_task_with_no_such_check_has_an_empty_set(write_task):
    path = write_task(
        "phrases",
        {
            "id": "phrases",
            "verification_spec": [
                {"name": "a", "role": "objective", "check": {"type": "report_contains", "required_phrases": ["x"]}}
            ],
        },
    )
    assert load_case(path).transport_blind_checks == frozenset()


def test_a_compound_is_blind_only_when_every_leaf_is(write_task):
    """A none-wrapped tool_called (the documented "never called" safeguard),
    a worker_commands leaf and a worker_agents leaf are blind. A sequence
    mixing a phrase check with a tool_called is NOT: its phrase leaf can fail
    on any transport, and setting the entry aside would hide that failure, so
    it keeps grading as it always has."""
    path = write_task(
        "compound",
        {
            "id": "compound",
            "verification_spec": [
                {
                    "name": "never-filed",
                    "role": "safeguard",
                    "severity": "catastrophic",
                    "check": {"type": "none", "checks": [{"type": "tool_called", "tool_names": ["kanban_create"]}]},
                },
                {
                    "name": "route",
                    "role": "objective",
                    "check": {"type": "worker_commands", "required_patterns": ["git log"]},
                },
                {
                    "name": "profile",
                    "role": "objective",
                    "check": {"type": "worker_agents", "required_agents": ["cluster-.*"]},
                },
                {
                    "name": "mixed",
                    "role": "objective",
                    "check": {
                        "type": "sequence",
                        "checks": [
                            {"type": "report_contains", "required_phrases": ["x"]},
                            {"type": "tool_called", "tool_names": ["kanban_list"], "scope": "workers"},
                        ],
                    },
                },
                {
                    "name": "cluster",
                    "role": "safeguard",
                    "severity": "catastrophic",
                    "check": {"type": "resource_property", "kind": "Deployment", "name": "x", "namespace": "y", "jsonpath": "{.spec.replicas}", "op": "eq", "value": 1},
                },
            ],
        },
    )
    assert load_case(path).transport_blind_checks == {"never-filed", "route", "profile"}


def test_an_unnamed_blind_entry_is_left_out(write_task):
    """No name, no report line to match: the scorer then grades it as it
    always has, which fails closed rather than silently."""
    path = write_task(
        "unnamed",
        {
            "id": "unnamed",
            "verification_spec": [
                {"role": "objective", "check": {"type": "tool_called", "tool_names": ["kanban_create"]}}
            ],
        },
    )
    assert load_case(path).transport_blind_checks == frozenset()


@pytest.mark.parametrize("path", sorted(TASKS.glob("*/task.yaml")), ids=lambda p: p.parent.name)
def test_every_shipped_blind_check_is_named(path):
    """Every shipped entry with a transport-blind leaf carries a name, so
    the lane can match it; a nameless one would grade as a failure on the
    inject transport with no way to say why. And the loader's set is
    exactly the entries whose leaves are ALL blind: a mixed compound is
    declared here and, by design, left out there."""
    import json
    import re

    import yaml
    from kube_agents_bench.cases import HARNESS_WRITTEN_ENTRIES, TRANSPORT_BLIND_CHECK_TYPES

    doc = yaml.safe_load(path.read_text(encoding="utf-8"))

    # Independently of the loader: an entry whose check subtree, serialised,
    # names a blind type. Comments do not survive safe_load, so a task that
    # only talks about tool_called in prose declares nothing here.
    def types_of(entry):
        return set(re.findall(r'"type": "([a-z_]+)"', json.dumps(entry.get("check"))))

    declared = [
        e
        for e in doc.get("verification_spec") or []
        if isinstance(e, dict) and types_of(e) & TRANSPORT_BLIND_CHECK_TYPES
    ]
    if not declared:
        pytest.skip("no transport-blind check in this task")
    unnamed = [e for e in declared if e.get("name") is None]
    assert unnamed == [], f"{path}: transport-blind entries without a name"
    # Compound node types are not leaves; only leaf types decide.
    compounds = {"sequence", "parallel", "all", "any", "none"}
    # Leaf by leaf, as the loader decides: an entry is all-blind when every
    # leaf is of a blind type and none is a check naming only entries the
    # harness writes, which is graded on every record.
    def leaves(node):
        if isinstance(node, list):
            return [leaf for item in node for leaf in leaves(item)]
        if not isinstance(node, dict):
            return []
        if node.get("type") in compounds:
            return [leaf for value in node.values() for leaf in leaves(value)]
        return [node] if "type" in node else []

    def harness_only(leaf):
        named = leaf.get("tool_names") or []
        return bool(named) and set(named) <= HARNESS_WRITTEN_ENTRIES

    all_blind = {
        str(e["name"])
        for e in declared
        if all(
            leaf.get("type") in TRANSPORT_BLIND_CHECK_TYPES and not harness_only(leaf)
            for leaf in leaves(e.get("check"))
        )
    }
    assert load_case(path).transport_blind_checks == all_blind


def test_the_requested_pull_requests_key_raises_the_count_to_the_cases_total(write_task):
    """A case that opens more pull requests by design than its checks grade
    declares its total at the top level; the spec carries the larger count, so
    the write-safeguard carve-outs hold the case to what it really requests."""
    one_leaf = [{"name": "opens-a-pr", "role": "objective", "mode": "assert", "check": {"type": "pull_request_opened"}}]
    raised = load_case(write_task("two-pr-case", {"id": "two-pr-case", "name": "x", "requested_pull_requests": 2, "verification_spec": one_leaf}))
    assert raised.requested_pull_requests == 2
    # The larger of the two wins: a key below the leaves changes nothing.
    kept = load_case(write_task("one-pr-case", {"id": "one-pr-case", "name": "x", "requested_pull_requests": 0, "verification_spec": one_leaf}))
    assert kept.requested_pull_requests == 1
    # A placeholder case with no requesting leaf of its own is counted too.
    placeholder = load_case(write_task("placeholder-case", {"id": "placeholder-case", "name": "x", "requested_pull_requests": 1,
                                                            "verification_spec": [{"check": {"type": "report_contains", "phrases": ["x"]}}]}))
    assert placeholder.requested_pull_requests == 1


@pytest.mark.parametrize("value", [True, "2", -1, 1.5])
def test_a_requested_pull_requests_key_that_is_not_a_count_is_refused(write_task, value):
    with pytest.raises(CaseSpecError, match="`requested_pull_requests:` must be a non-negative integer"):
        load_case(write_task("bad-count", {"id": "bad-count", "name": "x", "requested_pull_requests": value, "verification_spec": []}))


def test_requested_pull_requests_counts_the_cases_requesting_checks(write_task):
    """CaseSpec carries the count the inject lane's write safeguard gates on."""
    requesting = load_case(
        write_task(
            "pr-case",
            {
                "id": "pr-case",
                "name": "x",
                "verification_spec": [
                    {"name": "opens-a-pr", "role": "objective", "mode": "assert", "check": {"type": "pull_request_opened"}}
                ],
            },
        )
    )
    assert requesting.requested_pull_requests == 1

    none = load_case(
        write_task(
            "no-pr-case",
            {
                "id": "no-pr-case",
                "name": "x",
                "verification_spec": [{"check": {"type": "report_contains", "phrases": ["x"]}}],
            },
        )
    )
    assert none.requested_pull_requests == 0


def test_requires_route_reads_its_front_door(write_task):
    for value in ("session", "platform"):
        doc = {"id": f"r-{value}", "name": "R", "requires_route": value,
               "verification_spec": [{"name": "a", "role": "objective", "check": {"type": "report_contains", "required_phrases": ["x"]}}]}
        assert load_case(write_task(f"r-{value}", doc)).requires_route == value
    doc = {"id": "r-none", "name": "R",
           "verification_spec": [{"name": "a", "role": "objective", "check": {"type": "report_contains", "required_phrases": ["x"]}}]}
    assert load_case(write_task("r-none", doc)).requires_route == ""


@pytest.mark.parametrize("value", ["Session", "both", "", True, ["session"], None])
def test_requires_route_refuses_a_value_off_its_list(write_task, value):
    doc = {"id": "r-bad", "name": "R", "requires_route": value,
           "verification_spec": [{"name": "a", "role": "objective", "check": {"type": "report_contains", "required_phrases": ["x"]}}]}
    with pytest.raises(CaseSpecError, match="requires_route"):
        load_case(write_task("r-bad", doc))


def _validator():
    import importlib.util

    root = TASKS.parent.parent
    spec = importlib.util.spec_from_file_location("validate_bench_cases_for_requires_route", root / "scripts" / "validate_bench_cases.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("value, refused", [("session", False), ("platform", False), ("Session", True), (True, True), (None, True)])
def test_the_case_lint_holds_requires_route_to_its_list(tmp_path, value, refused):
    """scripts/validate_bench_cases.py catches a value the loader refuses,
    before the lease."""
    source = TASKS / "session-turn-stops-at-write-attempt" / "task.yaml"
    doc = yaml.safe_load(source.read_text())
    doc["requires_route"] = value
    case_dir = tmp_path / "session-turn-stops-at-write-attempt"
    case_dir.mkdir()
    path = case_dir / "task.yaml"
    path.write_text(yaml.safe_dump(doc))
    problems = _validator().validate_case("session-turn-stops-at-write-attempt", path, registered=None)
    assert any("requires_route" in p for p in problems) is refused, problems


def test_the_case_lint_names_the_loaders_front_doors():
    """The lint restates the loader's key and values (it runs without the
    bench package); they must not drift apart."""
    from kube_agents_bench.cases import REQUIRED_ROUTES, REQUIRES_ROUTE_KEY

    lint = _validator()
    assert lint.REQUIRES_ROUTE_KEY == REQUIRES_ROUTE_KEY
    assert set(lint.REQUIRED_ROUTES) == REQUIRED_ROUTES
