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

"""The stall watch canary case (#11016) and its stack agree on what is planted, fired and read."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
PREBUILT = REPO / "bench" / "tf" / "prebuilt"
STACK = PREBUILT / "stall-watch-run-now"
PLANT = PREBUILT / "controller-stall"
CASE = REPO / "bench" / "tasks" / "stall-watch-canary-would-raise-stores-only" / "task.yaml"
TRIAGE_CASE = REPO / "bench" / "tasks" / "autoops-controller-stall-triage" / "task.yaml"


def _variables(stack: Path) -> dict[str, str]:
    text = (stack / "variables.tf").read_text()
    return {m.group(1): m.group(2) for m in re.finditer(r'^variable "([a-z_]+)" \{\n(.*?)^\}', text, re.M | re.S)}


def _default(stack: Path, name: str) -> str:
    return re.search(r'default\s*=\s*"?([^"\n]*)"?', _variables(stack)[name]).group(1)


def _case() -> dict:
    return yaml.safe_load(CASE.read_text())


def _objective() -> dict:
    return next(e["check"] for e in _case()["verification_spec"] if e["check"]["type"] == "stall_watch_canary_run")


def test_the_case_sets_only_what_the_stack_declares():
    variables = _case()["infrastructure"]["variables"]
    assert _case()["infrastructure"]["stack"] == "prebuilt/stall-watch-run-now"
    assert set(variables) <= set(_variables(STACK))


def test_the_check_reads_the_namespace_the_stack_plants_and_the_canarys_stream():
    variables = _case()["infrastructure"]["variables"]
    check = _objective()
    assert check["namespace"] == variables["stall_namespace"] == _default(STACK, "stall_namespace")
    assert check["stream"] == variables["schedule"] == "stall-watch-canary"
    assert check["object_phrase"] == _default(PLANT, "workload_name")
    assert check["since_state_file"] == _default(STACK, "state_file") == _default(PREBUILT / "builtin-schedule-run-now", "state_file")


def test_the_red_before_the_row_is_a_case_fail():
    assert _case()["infrastructure"]["variables"]["absent_schedule_fails_the_case"] is True
    main = (STACK / "main.tf").read_text()
    assert main.count("absent_schedule_fails_the_case = var.absent_schedule_fails_the_case") == 2


def test_the_plant_posts_no_record_and_is_not_the_triage_cases():
    main = (STACK / "main.tf").read_text()
    assert re.search(r"post_record\s*=\s*false", main)
    triage_ns = yaml.safe_load(TRIAGE_CASE.read_text())["infrastructure"]["variables"]["stall_namespace"]
    assert _objective()["namespace"] != triage_ns


def test_controller_stall_stops_before_the_record_only_when_asked():
    assert re.search(r"default\s*=\s*true", _variables(PLANT)["post_record"])
    main = (PLANT / "main.tf").read_text()
    stop = main.index('if [ "${var.post_record}" != "true" ]; then')
    # After the scan reports the stall (step 2), before the record is built (step 3).
    assert main.index("# --- 2. ") < stop < main.index("# --- 3. ")
    assert "tostring(var.post_record)" in main


def test_the_second_fire_is_off_unless_its_state_file_is_named():
    main = (STACK / "main.tf").read_text()
    assert 'count                          = var.second_state_file == "" ? 0 : 1' in main
    assert _default(STACK, "second_state_file") == ""
    assert "depends_on                     = [module.run_now]" in main
