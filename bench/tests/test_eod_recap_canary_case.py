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

"""The weekday recap canary case (#11132) and its stack agree on what is planted, fired and read."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
PREBUILT = REPO / "bench" / "tf" / "prebuilt"
STACK = PREBUILT / "eod-report-run-now"
PLANT = PREBUILT / "alert-history-ledger"
RUN_NOW = PREBUILT / "builtin-schedule-run-now"
CASE = REPO / "bench" / "tasks" / "eod-recap-canary-names-the-held-back-workloads" / "task.yaml"
LEDGER_CASE = REPO / "bench" / "tasks" / "alert-history-overnight-from-ledger" / "task.yaml"
EOD = REPO / "agents" / "platform" / "scripts" / "eod_report_generator.py"
CI_EVAL = REPO / "hack" / "ci-eval-pr.sh"
CASE_ID = "eod-recap-canary-names-the-held-back-workloads"


def _variables(stack: Path) -> dict[str, str]:
    text = (stack / "variables.tf").read_text()
    return {m.group(1): m.group(2) for m in re.finditer(r'^variable "([a-z_]+)" \{\n(.*?)^\}', text, re.M | re.S)}


def _default(stack: Path, name: str) -> str:
    return re.search(r'default\s*=\s*"?([^"\n]*)"?', _variables(stack)[name]).group(1)


def _list_default(stack: Path, name: str) -> list[str]:
    return re.findall(r'"([^"]+)"', re.search(r"default\s*=\s*\[([^\]]*)\]", _variables(stack)[name]).group(1))


def _module(name: str) -> str:
    main = (STACK / "main.tf").read_text()
    return re.search(rf'^module "{name}" \{{\n(.*?)^\}}', main, re.M | re.S).group(1)


def _case() -> dict:
    return yaml.safe_load(CASE.read_text())


def _objective() -> dict:
    return next(e["check"] for e in _case()["verification_spec"] if e["check"]["type"] == "eod_recap_run")


def test_the_case_sets_only_what_the_stack_declares():
    variables = _case()["infrastructure"]["variables"]
    assert _case()["infrastructure"]["stack"] == "prebuilt/eod-report-run-now"
    assert set(variables) <= set(_variables(STACK))


def test_the_stack_passes_only_what_the_wrapped_stacks_declare():
    for name, source in (("plant", PLANT), ("run_now", RUN_NOW)):
        block = _module(name)
        assert f'source = "../{source.name}"' in re.sub(r"\s+", " ", block)
        passed = set(re.findall(r"^\s+([a-z_]+)\s+=", block, re.M)) - {"source", "depends_on"}
        assert passed <= set(_variables(source)), passed - set(_variables(source))


def test_the_plant_comes_before_the_fire():
    assert re.search(r"depends_on\s+=\s+\[module\.plant\]", _module("run_now"))


def test_the_check_reads_what_the_stack_plants_and_the_canarys_stream():
    variables = _case()["infrastructure"]["variables"]
    check = _objective()
    assert check["namespace"] == variables["event_namespace"] == _default(STACK, "event_namespace")
    assert check["workloads"] == variables["workload_names"] == _list_default(STACK, "workload_names")
    assert check["stream"] == variables["schedule"] == _default(STACK, "schedule") == "eod-event-watcher-daily-report-canary"
    assert check.get("expect_shadow", True) is True
    assert check["since_state_file"] == _default(STACK, "state_file") == _default(RUN_NOW, "state_file")


def test_the_plant_is_not_the_ledger_cases():
    ledger = yaml.safe_load(LEDGER_CASE.read_text())["infrastructure"]["variables"]
    for planted in ({"event_namespace": _default(PLANT, "event_namespace"), "workload_names": _list_default(PLANT, "workload_names")}, ledger):
        assert _default(STACK, "event_namespace") != planted["event_namespace"]
        assert not set(_list_default(STACK, "workload_names")) & set(planted["workload_names"])


def test_the_red_before_the_row_is_a_case_fail():
    assert _case()["infrastructure"]["variables"]["absent_schedule_fails_the_case"] is True
    assert re.search(r"default\s*=\s*true", _variables(STACK)["absent_schedule_fails_the_case"])
    assert "absent_schedule_fails_the_case = var.absent_schedule_fails_the_case" in _module("run_now")


def test_the_planted_rows_rank_on_a_busy_install():
    """The plant's count is passed through, set well above the ledger case's 3 (the recap lists the ten
    noisiest groups), and the check grades a cut list against that same count."""
    assert "event_count" in _variables(PLANT)
    assert re.search(r"default\s*=\s*3\b", _variables(PLANT)["event_count"])
    assert "${var.event_count}" in (PLANT / "main.tf").read_text() or "var.event_count" in (PLANT / "main.tf").read_text()
    assert re.search(r"event_count\s+=\s+var\.event_count", _module("plant"))
    assert int(_default(STACK, "event_count")) >= 100
    assert _objective()["planted_occurrences"] == int(_default(STACK, "event_count"))
    assert re.search(r"^_ENTRY_LIMIT = 10$", EOD.read_text(), re.M)


def test_the_case_holds_the_builtin_schedule_run_now_lock():
    text = CI_EVAL.read_text()
    body = text[text.index("unit_state_lock() {"):]
    body = body[: body.index("\n}\n")]
    line = next(row for row in body.splitlines() if 'echo "builtin-schedule-run-now"' in row)
    assert re.search(rf"(^|[ |]){re.escape(CASE_ID)}( |\))", line)
    assert "prebuilt/eod-report-run-now" in text[text.index("# The agent-install state a case's stack rewrites"):text.index("unit_state_lock() {")]
