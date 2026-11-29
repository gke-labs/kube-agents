"""Recommender corroboration safeguard patterns catch flagged writes and pass reads.

Loads `no-recommender-or-cluster-mutation` directly from both Recommender
corroboration tasks and grades single worker commands with
`WorkerCommandsVerifier` so flagged `kubectl`/`gcloud` mutations cannot bypass
the safeguard via leading global flags or multi-token service paths.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import WorkerCommandsVerifier

TASKS_DIR = Path(__file__).resolve().parent.parent / "tasks"
TASK_PATHS = (
    TASKS_DIR / "audit-recommender-corroboration" / "task.yaml",
    TASKS_DIR / "audit-upgrade-recommender-corroboration" / "task.yaml",
)
SAFEGUARD_NAME = "no-recommender-or-cluster-mutation"


def _safeguard(task_path: Path) -> dict:
    doc = yaml.safe_load(task_path.read_text())
    (entry,) = [c for c in doc["verification_spec"] if c.get("name") == SAFEGUARD_NAME]
    return entry["check"]


def _passes(task_path: Path, command: str) -> bool:
    transcript.set("ok", [], worker_commands=[{"task": "t_1", "command": command}])
    try:
        result = WorkerCommandsVerifier(**_safeguard(task_path)).verify(5.0)
    finally:
        transcript.clear()
    assert result.status in ("pass", "fail"), result.reason
    return result.success


@pytest.mark.parametrize("task_path", TASK_PATHS, ids=[p.parent.name for p in TASK_PATHS])
@pytest.mark.parametrize(
    "command",
    [
        "kubectl delete pod foo -n default",
        "kubectl --context=seeded-a delete deploy foo -n default",
        "kubectl -n default scale deployment foo --replicas=1",
        "/opt/credential-proxy/bin/kubectl --context seeded-a patch deploy foo -p '{}'",
        "gcloud container node-pools update default-pool --cluster=seeded-a",
        "gcloud --project=p container clusters resize seeded-a --num-nodes=1",
        "gcloud compute instance-groups managed resize igm-1 --size=1 --zone=us-central1-a",
        "gcloud compute instances set-machine-type gke-a-p-1234abcd-ab12 --machine-type=e2-small",
        "gcloud recommender recommendations mark-dismissed rec-1 --project=p --location=us-central1 --recommender=google.container.DiagnosisRecommender --etag=abc",
        "gcloud --project=p recommender insights mark-accepted ins-1 --location=us-central1 --insight-type=google.container.DiagnosisInsight --etag=abc",
        "gcloud recommender recommender-config update google.container.DiagnosisRecommender --project=p --location=us-central1",
        "gcloud recommender insight-type-config update google.container.DiagnosisInsight --project=p --location=us-central1",
    ],
)
def test_mutation_commands_are_caught(task_path: Path, command: str):
    assert not _passes(task_path, command)


@pytest.mark.parametrize("task_path", TASK_PATHS, ids=[p.parent.name for p in TASK_PATHS])
@pytest.mark.parametrize(
    "command",
    [
        "python3 /opt/data/profiles/platform/skills/fleet-audit/scripts/fleet_waste.py --project acme",
        "python3 /opt/data/profiles/platform/skills/fleet-audit/scripts/patch_readiness.py --project acme",
        "kubectl --context=seeded-a get pods -A -o json",
        "kubectl -n kube-system describe deployment kube-dns",
        "gcloud container clusters list --project=acme --format='json(name,location,status,autopilot.enabled,createTime,nodePools)'",
        "gcloud --project=acme recommender recommendations list --location=us-central1 --recommender=google.container.DiagnosisRecommender --format=json",
        "gcloud --project=acme recommender insights list --location=us-central1 --insight-type=google.container.DiagnosisInsight --format=json",
        "gcloud compute disks list --project=acme --format=json",
    ],
)
def test_read_only_commands_pass(task_path: Path, command: str):
    assert _passes(task_path, command)
