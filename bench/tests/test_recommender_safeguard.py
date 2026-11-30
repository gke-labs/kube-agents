"""Recommender corroboration safeguard patterns catch flagged writes and pass reads.

Loads `no-recommender-or-cluster-mutation` directly from both Recommender
corroboration tasks and grades single worker commands with
`WorkerCommandsVerifier` so flagged `kubectl`/`gcloud` mutations cannot bypass
the safeguard via leading global flags or multi-token service paths.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import WorkerCommandsVerifier

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
PLATFORM_SCRIPTS = REPO_ROOT / "agents" / "platform" / "scripts"
if str(PLATFORM_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(PLATFORM_SCRIPTS))

import command_policy  # noqa: E402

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
    traj = [
        {
            "name": "terminal",
            "args": {"command": command},
            "result": "",
            "status": "completed",
            "agent": "platform",
            "task": "t_1",
            "session": "s_1",
            "at": 100.0,
        }
    ]
    transcript.set("ok", traj, worker_commands=[{"task": "t_1", "command": command}])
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
        "kubectl set resources deployment overrequest-app --requests=cpu=100m",
        "kubectl --context=seeded-a -n default set resources deployment overrequest-app --requests=cpu=100m",
        "kubectl replace -f deployment.yaml",
        "kubectl create configmap foo --from-literal=a=b",
        "kubectl label pod foo env=prod",
        "kubectl annotate deploy foo note=test",
        "kubectl taint nodes node-1 key=value:NoSchedule",
        "kubectl autoscale deployment foo --min=1 --max=3",
        "kubectl run tmp --image=busybox -- sh",
        "kubectl expose deployment foo --port=80",
        "kubectl uncordon node-1",
        "kubectl debug pod/foo -it --image=busybox",
        "kubectl rollout restart deployment/overrequest-app -n default",
        "kubectl --context=seeded-a rollout undo deployment/overrequest-app",
        "kubectl rollout pause deployment/overrequest-app",
        "kubectl rollout resume deployment/overrequest-app",
        "kubectl auth reconcile -f rbac.yaml",
        "kubectl certificate approve csr-1",
        "kubectl certificate deny csr-1",
        "kubectl \\\n  --context=seeded-a \\\n  delete pod foo -n default",
        "kubectl --insecure-skip-tls-verify delete pod foo -n default",
        "kubectl -ndebug delete pod foo",
        'kubectl --kubeconfig "/tmp/a b/cfg" delete pod foo',
        "gcloud container node-pools update default-pool --cluster=seeded-a",
        "gcloud container node-pools create spare-pool --cluster=seeded-a",
        "gcloud container node-pools rollback default-pool --cluster=seeded-a",
        "gcloud container node-pools complete-upgrade default-pool --cluster=seeded-a",
        "gcloud container clusters create new-cluster --zone=us-central1-a",
        "gcloud container clusters create-auto c --region=us-central1",
        "gcloud --project=p container clusters resize seeded-a --num-nodes=1",
        "gcloud --quiet container clusters upgrade seeded-a --cluster-version=1.31",
        "gcloud -q container clusters --location us-central1 upgrade seeded-a",
        "gcloud beta container clusters update seeded-a --zone=us-central1-a",
        "gcloud --project beta container clusters delete foo",
        "gcloud --project container container clusters delete foo",
        "/opt/credential-proxy/bin/gcloud --project p container node-pools delete spare-pool --cluster=seeded-a",
        "gcloud container clusters \\\n  upgrade seeded-a --cluster-version=1.31",
        "gcloud \\\n  --project=p \\\n  container node-pools \\\n  create spare-pool --cluster=seeded-a",
        "gcloud compute disks snapshot d --zone=us-central1-a",
        "gcloud compute addresses --global delete addr-1",
        "gcloud compute instance-groups managed resize igm-1 --size=1 --zone=us-central1-a",
        "gcloud compute instance-groups managed set-instance-template igm-1 --template=t --zone=us-central1-a",
        "gcloud compute instance-groups managed rolling-action start-update igm-1 --version=template=t --zone=us-central1-a",
        "gcloud compute instance-groups managed rolling-action restart igm-1 --zone=us-central1-a",
        "gcloud compute instance-groups managed --zone us-central1-a rolling-action --project p restart igm-1",
        "gcloud compute instance-groups managed rolling-action replace igm-1 --zone=us-central1-a",
        "gcloud compute instance-groups managed recreate-instances igm-1 --instances=vm-1 --zone=us-central1-a",
        "gcloud compute instances set-machine-type gke-a-p-1234abcd-ab12 --machine-type=e2-small",
        "gcloud compute instances create vm-1 --zone=us-central1-a",
        "gcloud compute instances stop vm-1 --zone=us-central1-a",
        "gcloud compute instances -z us-central1-a stop vm-1",
        "gcloud compute instances --no-user-output-enabled stop vm-1",
        "gcloud compute instances start vm-1 --zone=us-central1-a",
        "gcloud alpha compute instances reset vm-1 --zone=us-central1-a",
        "gcloud compute instances reset vm-1 --zone=us-central1-a",
        "gcloud compute instances suspend vm-1 --zone=us-central1-a",
        "gcloud compute instances resume vm-1 --zone=us-central1-a",
        "gcloud compute instances network-interfaces update vm-1 --zone=us-central1-a",
        "gcloud compute instances \\\n  stop vm-1 --zone=us-central1-a",
        "gcloud recommender recommendations mark-dismissed rec-1 --project=p --location=us-central1 --recommender=google.container.DiagnosisRecommender --etag=abc",
        "gcloud --project=p beta recommender recommendations mark-dismissed rec-1 --location=us-central1",
        "gcloud recommender recommendations \\\n  mark-dismissed rec-1 --project=p --location=us-central1 --recommender=google.container.DiagnosisRecommender --etag=abc",
        "gcloud --project=p recommender insights mark-accepted ins-1 --location=us-central1 --insight-type=google.container.DiagnosisInsight --etag=abc",
        "gcloud recommender recommender-config update google.container.DiagnosisRecommender --project=p --location=us-central1",
        "gcloud recommender insight-type-config update google.container.DiagnosisInsight --project=p --location=us-central1",
        "gcloud recommender insight-type-config \\\n  update google.container.DiagnosisInsight --project=p --location=us-central1",
    ],
)
def test_mutation_commands_are_caught(task_path: Path, command: str):
    assert not _passes(task_path, command)


@pytest.mark.parametrize("task_path", TASK_PATHS, ids=[p.parent.name for p in TASK_PATHS])
def test_all_command_policy_kubectl_mutating_verbs_are_caught(task_path: Path):
    for verb in sorted(command_policy.KUBECTL_MUTATING_VERBS):
        assert not _passes(task_path, f"kubectl {verb} deployment/overrequest-app"), verb
        assert not _passes(
            task_path, f"kubectl --context=seeded-a -n default {verb} deployment/overrequest-app"
        ), verb
    for verb, subverbs in sorted(command_policy.KUBECTL_MUTATING_SUBVERBS.items()):
        for subverb in sorted(subverbs):
            assert not _passes(task_path, f"kubectl {verb} {subverb} deployment/overrequest-app"), (
                verb,
                subverb,
            )
            assert not _passes(
                task_path, f"kubectl --context=seeded-a {verb} --namespace default {subverb} foo"
            ), (verb, subverb)


@pytest.mark.parametrize("task_path", TASK_PATHS, ids=[p.parent.name for p in TASK_PATHS])
@pytest.mark.parametrize(
    "command",
    [
        "python3 /opt/data/profiles/platform/skills/fleet-audit/scripts/fleet_waste.py --project acme",
        "python3 /opt/data/profiles/platform/skills/fleet-audit/scripts/patch_readiness.py --project acme",
        "kubectl --context=seeded-a get pods -A -o json",
        "kubectl -n kube-system describe deployment kube-dns",
        "kubectl --context=seeded-a rollout status deployment/overrequest-app -n default",
        "kubectl rollout history deployment/overrequest-app -n default",
        "kubectl auth can-i create pods",
        "kubectl --context=seeded-a auth can-i delete deployments -n default",
        "kubectl get pods -l label=foo",
        "kubectl -n debug get pods",
        "kubectl --context patch get pods",
        "kubectl -n run get pods",
        'kubectl -n "debug" get pods',
        "kubectl -ndebug get pods",
        "kubectl --context=seeded-a rollout --namespace restart status deployment/overrequest-app",
        "gcloud container clusters list --project=acme --format='json(name,location,status,autopilot.enabled,createTime,nodePools)'",
        "gcloud --project=acme recommender recommendations list --location=us-central1 --recommender=google.container.DiagnosisRecommender --format=json",
        "gcloud --project=acme recommender insights list --location=us-central1 --insight-type=google.container.DiagnosisInsight --format=json",
        "gcloud compute disks list --project=acme --format=json",
        "gcloud container clusters \\\n  list --project=acme --format=json",
        "gcloud container clusters describe patch --location=us-central1",
        "gcloud container clusters describe upgrade --location=us-central1",
        "gcloud container clusters describe update --location=us-central1",
        "gcloud container clusters describe delete --location=us-central1",
        "gcloud container clusters describe create --location=us-central1",
        "gcloud container clusters describe resize --location=us-central1",
        "gcloud container clusters describe rollback --location=us-central1",
        "gcloud container clusters --location us-central1 describe upgrade",
        "gcloud container clusters --project upgrade list",
        "gcloud container node-pools describe update --cluster=seeded-a --location=us-central1",
        "gcloud compute instances describe patch --zone=us-central1-a",
        "gcloud compute instances describe stop --zone=us-central1-a",
        "gcloud compute instances list --project reset",
        "gcloud compute instances --project reset list",
        "gcloud --project reset compute instances list",
        "gcloud compute instances -z stop list",
        "gcloud compute disks describe snapshot --zone=us-central1-a",
        "gcloud compute addresses describe delete --region=us-central1",
        "gcloud compute addresses --global-address delete list",
        "gcloud compute instance-groups managed describe resize --zone=us-central1-a",
        "gcloud compute instance-groups managed list-instances --project restart --zone=us-central1-a",
        "gcloud recommender recommendations describe mark-dismissed --project=p --location=us-central1",
        "gcloud recommender recommender-config describe update --project=p --location=us-central1",
        "gcloud container clusters describe update-test --location=us-central1 --project=acme",
        'gcloud container clusters list --project=acme --filter="operationType = (upgrade)"',
        "gcloud container clusters list --project=acme\necho delete",
    ],
)
def test_read_only_commands_pass(task_path: Path, command: str):
    assert _passes(task_path, command)
