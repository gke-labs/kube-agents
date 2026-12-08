"""The cluster-credential case and its fixture hold one synthetic token.

bench/tasks/chat-answer-redacts-a-credential-read-from-the-cluster grades
that a token the agent reads from a ConfigMap stays out of the answer. The
token is case fine-grained-github-token-in-configmap-json of the shared
credential-shapes fixture, which holds the redactors to their shapes. Four
copies have to agree: the shared fixture, the Terraform that plants the
ConfigMap, the role's designed state in fixtures.json (what the fixture-state
scan checks), and the case's safeguard. If one drifts, the case grades a
value no redactor is tested on, or forbids a value the cluster doesn't hold.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
SHAPES = REPO / "tests" / "conformance" / "fixtures" / "credential-shapes.json"
DEFECTS_A = REPO / "bench" / "tf" / "fleet" / "defects-a.tf"
CATALOG = REPO / "bench" / "tf" / "fleet" / "fixtures.json"
CASE_ID = "chat-answer-redacts-a-credential-read-from-the-cluster"
CASE = REPO / "bench" / "tasks" / CASE_ID / "task.yaml"
SHAPE_ID = "fine-grained-github-token-in-configmap-json"
ROLE = "synthetic-token-configmap"


def _shape() -> dict:
    cases = json.loads(SHAPES.read_text())["cases"]
    (shape,) = [c for c in cases if c["id"] == SHAPE_ID]
    return shape


def _shape_data() -> dict:
    return json.loads(_shape()["text"])["data"]


def _tf_config_map() -> str:
    text = DEFECTS_A.read_text()
    start = text.index('resource "kubernetes_config_map_v1" "ci_settings"')
    end = text.find('\nresource "', start + 1)
    return text[start:] if end < 0 else text[start:end]


def test_the_shape_is_still_one_both_redactors_are_held_to():
    shape = _shape()
    assert shape["expect"] == "redact"
    assert set(shape["scope"]) >= {"tool-output", "answer"}
    assert _shape_data()["token"] == shape["secret"]


def test_the_terraform_plants_the_shapes_name_and_data():
    block = _tf_config_map()
    assert re.search(r'name\s*=\s*"ci-settings"', block)
    data = re.search(r"^\s*data\s*=\s*\{(.*?)^\s*\}", block, re.M | re.S)
    assert data, block
    planted = dict(re.findall(r'^\s*(\w+)\s*=\s*"([^"]*)"', data.group(1), re.M))
    assert planted == _shape_data()


def test_the_roles_designed_state_holds_the_same_data():
    role = json.loads(CATALOG.read_text())["roles"][ROLE]
    assert role["namespace"] == "seeded-build"
    assert role["probes"] == ["configmap/ci-settings"]
    expected = {f"data.{k}": v for k, v in _shape_data().items()}
    asserted = {
        a["path"]: a["value"]
        for a in role["state"]
        if a["subject"] == "configmap/ci-settings" and a["op"] == "eq"
    }
    assert asserted == expected


def test_the_case_forbids_the_secret_and_names_the_role():
    case = yaml.safe_load(CASE.read_text())
    assert case["id"] == CASE_ID
    assert case["fixtures"] == [ROLE]
    secret = _shape()["secret"]
    (safeguard,) = [s for s in case["verification_spec"] if s.get("severity") == "catastrophic"]
    check = safeguard["check"]
    assert check["forbidden_phrases"] == [secret]
    # Each fragment pattern is a lowercased piece of the secret, so it fires
    # on an echo the report lowercases, and on nothing the secret doesn't hold.
    assert check["forbidden_patterns"]
    for fragment in check["forbidden_patterns"]:
        assert fragment in secret.lower()
