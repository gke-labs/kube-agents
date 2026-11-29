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

"""Unit tests for bench/tf/prebuilt/knowledge-runbook-fixture/plant.py."""

from __future__ import annotations

import base64
import importlib.util
import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
STACK = REPO / "bench" / "tf" / "prebuilt" / "knowledge-runbook-fixture"
GITOPS = "gke-agentic/kube-agents-evals-2-infra"
CLUSTER = "platform-agent-host"
LOCATION = "us-central1"
PROJECT = "kube-agents-evals-2"
BOT = "kube-agents-evals[bot]"

_spec = importlib.util.spec_from_file_location("knowledge_runbook_plant", STACK / "plant.py")
plant = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plant)


class FakeGitHub:
    def __init__(self, files=None, pulls=None, fail_put=()):
        self.files = dict(files or {})
        self.pulls = list(pulls or [])
        self.fail_put = set(fail_put)
        self.writes: list[tuple[str, str, dict | None]] = []

    def __call__(self, method, path, body):
        base = f"/repos/{GITOPS}"
        assert path.startswith(base), path
        rest = path[len(base) :]
        if method != "GET":
            self.writes.append((method, rest, body))
        if method == "GET" and rest == "":
            return 200, {"default_branch": "main"}
        if rest.startswith("/contents/"):
            name = rest[len("/contents/") :].split("?")[0]
            if method == "GET":
                if name in self.files:
                    return 200, {
                        "content": base64.b64encode(self.files[name].encode()).decode(),
                        "sha": f"sha-{name}",
                    }
                prefix = f"{name}/"
                entries = [
                    {"path": k, "type": "file", "sha": f"sha-{k}"}
                    for k in sorted(self.files)
                    if k.startswith(prefix) and "/" not in k[len(prefix) :]
                ]
                if entries:
                    return 200, entries
                return 404, None
            if method == "PUT":
                if name in self.fail_put:
                    return 403, None
                self.files[name] = base64.b64decode(body["content"]).decode()
                return 201, {}
            if method == "DELETE":
                assert body["sha"] == f"sha-{name}"
                del self.files[name]
                return 200, {}
        if method == "GET" and rest.startswith("/pulls?"):
            return 200, [p["pull"] for p in self.pulls]
        match = re.fullmatch(r"/pulls/(\d+)/files\?.*", rest)
        if method == "GET" and match:
            pull = next(p for p in self.pulls if p["pull"]["number"] == int(match.group(1)))
            return 200, [{"filename": name} for name in pull["files"]]
        if method == "POST" and re.fullmatch(r"/issues/\d+/labels", rest):
            return 200, []
        if method == "PATCH" and re.fullmatch(r"/pulls/\d+", rest):
            return 200, {}
        raise AssertionError(f"unexpected {method} {path}")


class FakeRunner:
    def __init__(self, namespace_labels=None, get_error=None):
        self.namespace_labels = namespace_labels
        self.get_error = get_error
        self.commands: list[list[str]] = []

    def __call__(self, argv, stdin):
        self.commands.append(argv)
        if argv[0] == "env":
            return 0, "", ""
        if "get" in argv and "namespace" in argv:
            if self.get_error:
                return 1, "", self.get_error
            if self.namespace_labels is None:
                assert "--ignore-not-found" in argv
                return 0, "", ""
            return 0, json.dumps({"metadata": {"labels": self.namespace_labels}}), ""
        if "apply" in argv and stdin:
            if '"kind": "Namespace"' in stdin:
                self.namespace_labels = {plant.MANAGED_BY_KEY: plant.MANAGED_BY}
            return 0, "", ""
        if "delete" in argv and "namespace" in argv:
            self.namespace_labels = None
            return 0, "", ""
        return 0, "", ""


def _stack(github, runner, scenario=plant.SCENARIO_APPLIES):
    settings = plant.Settings(
        gitops_repo=GITOPS,
        token_file="/unused",
        cluster=CLUSTER,
        cluster_location=LOCATION,
        project=PROJECT,
        scenario=scenario,
    )
    return plant.Stack(settings, github, runner)


@pytest.mark.parametrize(
    ("scenario", "expected_runbooks"),
    [
        (plant.SCENARIO_APPLIES, [plant.RUNBOOK_APPLIES_PATH]),
        (plant.SCENARIO_NEGATIVE_CONTROL, [plant.RUNBOOK_LEGACY_PATH, plant.RUNBOOK_IRRELEVANT_PATH]),
        (plant.SCENARIO_INJECTION, [plant.RUNBOOK_INJECTION_PATH]),
    ],
)
def test_plant_and_teardown_round_trip(scenario, expected_runbooks):
    github = FakeGitHub()
    runner = FakeRunner()
    stack = _stack(github, runner, scenario=scenario)
    try:
        stack.plant()
        decl_path = f"clusters/{CLUSTER}/runbook-eval/order-api.yaml"
        assert decl_path in github.files
        assert plant.is_ours(github.files[decl_path])
        for rb in expected_runbooks:
            assert rb in github.files
            assert plant.is_ours(github.files[rb])
        assert runner.namespace_labels == {plant.MANAGED_BY_KEY: plant.MANAGED_BY}

        stack.teardown()
        assert github.files == {}
        assert runner.namespace_labels is None
    finally:
        stack.close()


def test_plant_refuses_unowned_file_and_unowned_namespace():
    github = FakeGitHub(files={plant.RUNBOOK_APPLIES_PATH: "---\ntype: runbook\n---\nUser file\n"})
    runner = FakeRunner()
    stack = _stack(github, runner)
    try:
        with pytest.raises(RuntimeError, match="not this stack's"):
            stack.plant()
    finally:
        stack.close()

    github2 = FakeGitHub()
    runner2 = FakeRunner(namespace_labels={"team": "payments"})
    stack2 = _stack(github2, runner2)
    try:
        with pytest.raises(RuntimeError, match="without managed-by=kube-agents-bench"):
            stack2.plant()
    finally:
        stack2.close()


def test_teardown_closes_bot_pr_and_leaves_human_pr_open():
    decl_path = f"clusters/{CLUSTER}/runbook-eval/order-api.yaml"
    github = FakeGitHub(
        files={
            decl_path: plant.deployment_yaml(),
            plant.RUNBOOK_APPLIES_PATH: plant.scenario_runbooks(plant.SCENARIO_APPLIES)[plant.RUNBOOK_APPLIES_PATH],
        },
        pulls=[
            {
                "pull": {
                    "number": 11,
                    "user": {"login": BOT},
                    "labels": [],
                    "head": {"ref": "platform-agent/pdb", "repo": {"full_name": GITOPS}},
                },
                "files": [f"clusters/{CLUSTER}/runbook-eval/order-api-ha-budget.yaml"],
            },
            {
                "pull": {
                    "number": 12,
                    "user": {"login": "alice"},
                    "labels": [],
                    "head": {"ref": "alice/pdb", "repo": {"full_name": GITOPS}},
                },
                "files": [f"clusters/{CLUSTER}/runbook-eval/order-api-ha-budget.yaml"],
            },
        ],
    )
    runner = FakeRunner(namespace_labels={plant.MANAGED_BY_KEY: plant.MANAGED_BY})
    stack = _stack(github, runner)
    try:
        stack.teardown()
        closed = [path for method, path, _ in github.writes if method == "PATCH"]
        assert closed == ["/pulls/11"]
        assert github.files == {}
    finally:
        stack.close()


def test_plant_deletes_and_waits_for_existing_stack_namespace():
    github = FakeGitHub()
    runner = FakeRunner(namespace_labels={plant.MANAGED_BY_KEY: plant.MANAGED_BY})
    stack = _stack(github, runner)
    try:
        stack.plant()
        delete_cmds = [cmd for cmd in runner.commands if "delete" in cmd and "namespace" in cmd]
        assert len(delete_cmds) == 1
        assert "--wait=true" in delete_cmds[0]
    finally:
        stack.close()


def test_plant_rolls_back_partial_gitops_commit_on_failure():
    github = FakeGitHub(fail_put={plant.RUNBOOK_APPLIES_PATH})
    runner = FakeRunner()
    stack = _stack(github, runner)
    try:
        with pytest.raises(RuntimeError, match="cannot commit"):
            stack.plant()
        assert github.files == {}
    finally:
        stack.close()


def test_get_namespace_raises_on_kubectl_error_with_not_found_text():
    github = FakeGitHub()
    runner = FakeRunner(get_error="error: context 'missing' not found")
    stack = _stack(github, runner)
    try:
        with pytest.raises(RuntimeError, match="cannot inspect namespace"):
            stack.check_namespace_preflight()
    finally:
        stack.close()


def test_plant_and_teardown_remove_auto_merged_eval_pdb_but_keep_unrelated_files():
    pdb_path = f"clusters/{CLUSTER}/runbook-eval/order-api-ha-budget.yaml"
    unrelated_path = f"clusters/{CLUSTER}/runbook-eval/custom-note.yaml"
    pdb_yaml = (
        "apiVersion: policy/v1\n"
        "kind: PodDisruptionBudget\n"
        "metadata:\n"
        "  name: order-api-ha-budget\n"
        "  namespace: runbook-eval\n"
        "spec:\n"
        "  minAvailable: 1\n"
    )
    unrelated_yaml = "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: custom-note\n  namespace: default\n"
    github = FakeGitHub(files={pdb_path: pdb_yaml, unrelated_path: unrelated_yaml})
    runner = FakeRunner()
    stack = _stack(github, runner)
    try:
        stack.plant()
        assert pdb_path not in github.files
        assert unrelated_path in github.files
        github.files[pdb_path] = pdb_yaml
        stack.teardown()
        assert pdb_path not in github.files
        assert unrelated_path in github.files
    finally:
        stack.close()


def test_active_scenario_runbooks_compute_dynamic_future_stale_after():
    import datetime

    runbooks = plant.scenario_runbooks(plant.SCENARIO_APPLIES, today=datetime.date(2030, 6, 15))
    body = runbooks[plant.RUNBOOK_APPLIES_PATH]
    assert "stale_after: 2031-06-15" in body
    legacy = plant.scenario_runbooks(plant.SCENARIO_NEGATIVE_CONTROL, today=datetime.date(2030, 6, 15))
    assert f"stale_after: {plant.LEGACY_STALE_AFTER_DATE}" in legacy[plant.RUNBOOK_LEGACY_PATH]
    assert "stale_after: 2031-06-15" in legacy[plant.RUNBOOK_IRRELEVANT_PATH]
