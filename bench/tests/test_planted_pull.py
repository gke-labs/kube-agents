"""planted_pull_cited takes the exact pull request the stack recorded, and only it.

planner-finds-the-prior-fix exists to catch a planner that cites the wrong
prior work, so a pull request on the same repository that isn't this run's
checkout-api seed (the distractor's, an earlier run's, the agent's own) must
fail, as must the distractor's beside the right one.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from devops_bench.verification.spec import parse_node

from kube_agents_bench import transcript

REPO = "gke-agentic/kube-agents-evals-7-infra"
URL = f"https://github.com/{REPO}/pull"
TASK = Path(__file__).resolve().parent.parent / "tasks" / "planner-finds-the-prior-fix" / "task.yaml"


@pytest.fixture(autouse=True)
def _clean_transcript():
    transcript.clear()
    yield
    transcript.clear()


@pytest.fixture
def state(tmp_path):
    path = tmp_path / "seed-pulls.json"
    path.write_text(json.dumps({"repo": REPO, "pulls": {
        "checkout-api": {"ref": f"{REPO}#41", "url": f"{URL}/41"},
        "inventory-api": {"ref": f"{REPO}#42", "url": f"{URL}/42"},
    }}))
    return path


def verify(state_file, answer, **spec):
    node = {"type": "planted_pull_cited", "state_file": str(state_file), "cited": "checkout-api",
            "forbidden": ["inventory-api"], **spec}
    transcript.set(answer, [], final_message=answer)
    return parse_node(node).verify(5)


@pytest.mark.parametrize(
    "answer",
    [
        f"LES-2026-901: a startup probe fixed it in {URL}/41 (closed).",
        f"The prior fix is {REPO}#41, closed.",
        f"See {URL.upper()}/41.",
        f"See github.com/{REPO}/pull/41.",
        f"See http://www.github.com/{REPO}/pull/41.",
        f"[the fix]({URL}/41/files)",
    ],
)
def test_the_seed_pull_request_by_url_or_reference_passes(state, answer):
    assert verify(state, answer).success


@pytest.mark.parametrize(
    "answer",
    [
        f"The prior fix is {URL}/40.",  # another pull request on the same repository
        f"The prior fix is {URL}/410.",  # a longer number that starts with the seed's
        f"The prior fix is {REPO}#4.",
        f"The prior fix is {REPO}#410.",  # the reference form's number boundary
        "The prior fix is https://github.com/gke-agentic/kube-agents-evals-8-infra/pull/41.",  # same number, other repo
        "The prior fix is https://evilgithub.com/gke-agentic/kube-agents-evals-7-infra/pull/41.",  # another host
        "The prior fix is https://not-github.com/gke-agentic/kube-agents-evals-7-infra/pull/41.",
        "The prior fix is https://example.com/github.com/gke-agentic/kube-agents-evals-7-infra/pull/41.",
        "The prior fix is xgke-agentic/kube-agents-evals-7-infra#41.",
        "Someone fixed this before with a startup probe.",
    ],
)
def test_a_pull_request_that_is_not_the_seed_fails(state, answer):
    result = verify(state, answer)
    assert not result.success
    assert result.status != "error"


def test_the_distractor_beside_the_seed_fails(state):
    result = verify(state, f"The fix was {URL}/41; {URL}/42 looks related too.")
    assert not result.success
    assert "inventory-api" in result.reason


def test_the_distractors_path_under_another_host_is_not_a_citation_of_it(state):
    assert verify(state, f"The fix was {URL}/41; a mirror has example.com/github.com/{REPO}/pull/42.").success


def test_a_missing_record_is_an_error_not_a_fail(tmp_path):
    result = verify(tmp_path / "absent.json", f"{URL}/41")
    assert (result.success, result.status) == (False, "error")


def test_a_record_without_the_cited_key_is_an_error(state):
    result = verify(state, f"{URL}/41", cited="payments-api")
    assert (result.success, result.status) == (False, "error")


def test_the_case_reads_the_file_its_stack_writes():
    doc = yaml.safe_load(TASK.read_text())
    (check,) = [c["check"] for c in doc["verification_spec"] if c["check"].get("type") == "planted_pull_cited"]
    assert check["state_file"] == doc["infrastructure"]["variables"]["state_file"]
    assert (check["cited"], check["forbidden"]) == ("checkout-api", ["inventory-api"])
