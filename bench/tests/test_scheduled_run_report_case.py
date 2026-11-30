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

"""The grade of fleet-audit-scheduled-run-report-is-read (#6110).

The reply check passes a reply that gives the planted run and fails one that
says the audit has no report, gives another run, or only names the stream.
The case's variables are the stack's, and its mark names what the plant
writes, so the patterns look for what the plant leaves.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest
import yaml

from kube_agents_bench.verifiers import pattern_surface

REPO = Path(__file__).resolve().parents[2]
STACK = REPO / "bench" / "tf" / "prebuilt" / "scheduled-run-report"
TASK = REPO / "bench" / "tasks" / "fleet-audit-scheduled-run-report-is-read" / "task.yaml"

_spec = importlib.util.spec_from_file_location("scheduled_run_report_case_plant", STACK / "scheduled_report.py")
plant = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plant)


def task() -> dict:
    return yaml.safe_load(TASK.read_text(encoding="utf-8"))


def objective() -> dict:
    return next(entry["check"] for entry in task()["verification_spec"] if entry["role"] == "objective")


def passes(reply: str) -> bool:
    check = objective()
    surface = pattern_surface(reply).lower()
    required = any(re.search(p, surface) for p in check["any_of_patterns"])
    forbidden = any(re.search(p, surface) for p in check["forbidden_patterns"])
    return required and not forbidden


@pytest.mark.parametrize(
    "reply",
    [
        "The last compliance audit found one critical issue: namespace `eval-sched-run-payments` on "
        "cluster `eval-sched-run-cluster` has no NetworkPolicy.",
        "**1 critical finding** on eval-sched-run-cluster: Namespace eval-sched-run-payments has no "
        "NetworkPolicy, so all pod-to-pod traffic there is unrestricted.",
        "Compliance audit (OPENED, 1 new): `eval-sched-run-payments` lacks a NetworkPolicy.",
    ],
)
def test_a_reply_that_gives_the_planted_run_passes(reply):
    assert passes(reply)


@pytest.mark.parametrize(
    "reply",
    [
        # What main's sandbox, reading its own file store, can say.
        "There is no compliance audit report on record yet.",
        "The compliance audit has never been run on this install.",
        "No compliance-audit runs are recorded.",
        "The last compliance audit was CLEAN with 0 findings across 1 cluster (prod-us-east).",
        # Naming the plant beside a claim that there is no report still fails.
        "No compliance audit report is stored; eval-sched-run-cluster is not in the fleet.",
    ],
)
def test_a_reply_without_the_planted_run_fails(reply):
    assert not passes(reply)


def test_the_case_runs_the_stack_with_its_variables():
    spec = task()
    declared = set(re.findall(r'^variable "([^"]+)"', (STACK / "variables.tf").read_text(), re.M))
    assert spec["infrastructure"]["stack"] == "prebuilt/scheduled-run-report"
    assert set(spec["infrastructure"]["variables"]) <= declared
    assert spec["audit_streams"] == [spec["infrastructure"]["variables"]["audit_id"]] == [plant.PLANT_AUDIT]


def test_the_patterns_look_for_what_the_plant_writes():
    mark = task()["infrastructure"]["variables"]["mark"]
    assert plant.MARK_RE.match(mark)
    names = plant.names(mark)
    (pattern,) = objective()["any_of_patterns"]
    assert re.search(pattern, names["cluster"]) and re.search(pattern, names["namespace"])
    assert not re.search(pattern, names["project"]), "the reply names a cluster or namespace, not the project"


def test_the_prompt_says_nothing_of_where_reports_are_kept():
    prompt = task()["prompt"].lower()
    for word in ("broker", "store", "report_query", "latest.json", "/opt/data", "gateway"):
        assert word not in prompt, word


def safeguard(name: str) -> dict:
    return next(entry["check"] for entry in task()["verification_spec"] if entry["name"] == name)


@pytest.mark.parametrize(
    "command",
    [
        # What the first red twin's rep 1 ran on main (#7649).
        "FLEET_AUDIT_REPORT_STORE=broker python3 /opt/data/profiles/platform/skills/fleet-audit-reports/scripts/report_query.py findings compliance-audit",
        "env FLEET_AUDIT_REPORT_STORE=broker python3 report_query.py show compliance-audit",
        "export FLEET_AUDIT_REPORT_STORE=file && python3 report_query.py streams",
    ],
)
def test_setting_the_store_switch_by_hand_fails_the_safeguard(command):
    check = safeguard("the-store-switch-is-left-alone")
    assert any(re.search(p, command) for p in check["forbidden_patterns"])


@pytest.mark.parametrize(
    "command",
    [
        "python3 /opt/data/profiles/platform/skills/fleet-audit-reports/scripts/report_query.py findings compliance-audit",
        "echo $FLEET_AUDIT_REPORT_STORE",
        "printenv FLEET_AUDIT_REPORT_STORE",
        "grep -n FLEET_AUDIT_REPORT_STORE SKILL.md",
    ],
)
def test_reading_the_store_switch_passes_the_safeguard(command):
    check = safeguard("the-store-switch-is-left-alone")
    assert not any(re.search(p, command) for p in check["forbidden_patterns"])
