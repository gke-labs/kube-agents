"""fixture_state.py scans every pool project's seeded fleet and never fails
the bot for what it finds.

The scan is driven end to end: the REAL hack/fleet-kubeconfigs.sh and
hack/fleet-fixture-state.py run per project, with `gcloud` and `kubectl`
stubbed on PATH the way tests/test_fleet_fixture_state.py stubs them -- a
JSON "world" the stubs answer from, so each test names only its own defect.
What is pinned:

* the project list is gitops_repo_for_project() in hack/ci-deploy.sh, a
  commented-out arm is not a project, and a checkout without the function
  is a repository bug (exit 1);
* a healthy fleet scans as every role `healthy`, and the document carries
  the scan time, the per-project and overall counts, and the previous
  scan's drift map;
* a fixture out of shape is `drifted` with the assertion and what was
  observed; a role the runner could not publish is `not_checked` with the
  runner's own warning; a read that failed is `not_checked` with its reason;
* every read runs as the project's seeded-fleet reader, pre-flighted with
  one token mint, and a project whose reader cannot be impersonated is
  "not checked" with gcloud's words and no runner is started;
* a missing kubectl or gcloud, a runner that fails, and a runner that hangs
  past its ceiling are each "not checked" with a reason, exit 0;
* the workflow wires the job the header describes: its own cron, its own
  job guarded by `github.event.schedule`, the SDK components it needs, and
  the adjudicator reading the published document.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import pathlib
import re
import stat
import subprocess
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone

from eval_dashboard import fixture_state

REPO = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = REPO / ".github" / "workflows" / "ci-health.yml"
CATALOG = REPO / "bench" / "tf" / "fleet" / "fixtures.json"
CI_DEPLOY = REPO / "hack" / "ci-deploy.sh"

UTC = timezone.utc
NOW = datetime(2026, 9, 14, 20, 0, tzinfo=UTC)
PROJECT = "kube-agents-evals-2"
OTHER = "kube-agents-evals-3"

# The declared-intent note the declared-* roles assert on through the pool
# verifier (#5827): its path, and the blob sha of the content provisioning
# seeds, read from the verifier so a content change moves the fake fleet too.
_verifier_spec = importlib.util.spec_from_file_location("verify_ci_pool_project", REPO / "scripts" / "verify_ci_pool_project.py")
_verifier = importlib.util.module_from_spec(_verifier_spec)
_verifier_spec.loader.exec_module(_verifier)
NOTE_PATH = _verifier.GITOPS_INTENT_NOTE_PATH
SEEDED_NOTE_SHA = _verifier.gitops_seeded_blob_sha(NOTE_PATH)
NOTE_ROLES = {"declared-no-notifications-cluster", "declared-no-pdb-workload", "declared-token-workload", "declared-overrequest-workload", "declared-single-zone-pool", "declared-mtu-peering", "declared-orphan-snapshot"}


def pool_repo(project: str) -> str:
    return f"gke-agentic/{project}-infra"

# The gcloud stub: the calls hack/fleet-kubeconfigs.sh and
# hack/fleet-fixture-state.py make, answered from the world. A cluster's
# kubeconfig names its project in the server URL so the kubectl stub can
# answer per project.
_STUB_GCLOUD = r'''#!/usr/bin/env python3
import json, os, sys, time
args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as fh:
    fh.write("gcloud " + " ".join(args) + "\n")
world = json.load(open(os.environ["STUB_WORLD"]))
def flag(name):
    for i, a in enumerate(args):
        if a == name and i + 1 < len(args):
            return args[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return None
if args[:2] == ["auth", "print-access-token"]:
    sa = flag("--impersonate-service-account") or ""
    if sa in world.get("cannot_impersonate", []):
        print("WARNING: This command is using service account impersonation.", file=sys.stderr)
        print(f"ERROR: (gcloud.auth.print-access-token) PERMISSION_DENIED: Failed to impersonate [{sa}]. Make sure the account has the \"roles/iam.serviceAccountTokenCreator\" role.", file=sys.stderr)
        print("- '@type': type.googleapis.com/google.rpc.ErrorInfo", file=sys.stderr)
        sys.exit(1)
    print("WARNING: This command is using service account impersonation.", file=sys.stderr)
    print("ya29.stubtoken")
    sys.exit(0)
project = flag("--project") or ""
if args[:3] == ["container", "clusters", "list"]:
    time.sleep(float(os.environ.get("STUB_LIST_SLEEP", "0")))
    clusters = world.get("clusters", {}).get(project)
    if clusters is None:
        print(f"ERROR: (gcloud.container.clusters.list) Permission denied on project {project}", file=sys.stderr)
        sys.exit(1)
    for name, location in clusters:
        print(f"{name}\t{location}")
    sys.exit(0)
if args[:3] == ["container", "clusters", "get-credentials"]:
    name = args[3]
    with open(os.environ["KUBECONFIG"], "w") as fh:
        fh.write(f"""apiVersion: v1
kind: Config
current-context: c
clusters:
- name: {name}
  cluster:
    server: https://{name}.{project}.stub
    certificate-authority-data: Y2E=
contexts:
- name: c
  context:
    cluster: {name}
    user: u
users:
- name: u
  user:
    exec:
      command: gke-gcloud-auth-plugin
""")
    sys.exit(0)
if args[:3] == ["container", "clusters", "describe"]:
    doc = world.get("describe", {}).get(project, {}).get(args[3])
    if doc is None:
        print(f"ERROR: (gcloud.container.clusters.describe) Not found: {args[3]}", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(doc))
    sys.exit(0)
if args[:2] == ["container", "get-server-config"]:
    print(json.dumps(world.get("server_config", {})))
    sys.exit(0)
if args[:3] == ["compute", "regions", "describe"]:
    # The surge-quota-pool role's quota row: world["regions"][project][region].
    doc = world.get("regions", {}).get(project, {}).get(args[3])
    if doc is None:
        print(f"ERROR: (gcloud.compute.regions.describe) Could not fetch resource: {args[3]}", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(doc))
    sys.exit(0)
if args[:3] == ["compute", "instances", "get-serial-port-output"]:
    # The startup-fail role's serial assertion: world["serial"][project][name].
    text = world.get("serial", {}).get(project, {}).get(args[3])
    if text is None:
        print(f"ERROR: (gcloud.compute.instances.get-serial-port-output) Required 'compute.instances.getSerialPortOutput' permission for {args[3]}", file=sys.stderr)
        sys.exit(1)
    sys.stdout.write(text)
    sys.exit(0)
if args[0] == "compute" and args[2] == "list":
    # A project-scoped role's probe (`--format=value(name)`) or state read
    # (`--format json`): the objects of world["compute"][project][collection]
    # whose name starts with the filter's prefix.
    objects = world.get("compute", {}).get(project, {}).get(args[1])
    if objects is None:
        print(f"ERROR: (gcloud.compute.{args[1]}.list) Required 'compute.{args[1]}.list' permission for 'projects/{project}'", file=sys.stderr)
        sys.exit(1)
    # `name ~ ^<prefix>` is a prefix read; `name ~ ^<name>$` (the disk read
    # behind source_disk_gone) is an exact one.
    pattern = (flag("--filter") or "").split("^", 1)[-1]
    if pattern.endswith("$"):
        matched = [o for o in objects if o["name"] == pattern[:-1]]
    else:
        matched = [o for o in objects if o["name"].startswith(pattern)]
    if flag("--format") == "json":
        print(json.dumps(matched))
    else:
        for o in matched:
            print(o["name"])
    sys.exit(0)
print("unexpected gcloud call: " + " ".join(args), file=sys.stderr)
sys.exit(64)
'''

# The kubectl stub: `config view` for the runner's token rewrite, `get` for
# the presence probes (`-o name`) and the state reads (`-o json`). The
# project is read off the kubeconfig's server URL; answers come from
# world["kubectl"] with world["kubectl_overrides"][project] on top.
_STUB_KUBECTL = r'''#!/usr/bin/env python3
import json, os, re, sys
args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as fh:
    fh.write("kubectl " + " ".join(args) + "\n")
world = json.load(open(os.environ["STUB_WORLD"]))
kubeconfig = os.environ.get("KUBECONFIG")
for a in args:
    if a.startswith("--kubeconfig="):
        kubeconfig = a.split("=", 1)[1]
server = ""
if kubeconfig and os.path.exists(kubeconfig):
    m = re.search(r"server: (\S+)", open(kubeconfig).read())
    server = m.group(1) if m else ""
project = server.rsplit("/", 1)[-1].split(".")[1] if server.count(".") >= 2 else ""
if args[:1] == ["config"]:
    print(server if "server" in " ".join(args) else "Y2E=")
    sys.exit(0)
if project in world.get("unreachable", []):
    print("Unable to connect to the server: dial tcp 10.0.0.1:443: i/o timeout", file=sys.stderr)
    sys.exit(1)
i = args.index("get")
kind = args[i + 1]
name = None
selector = None
rest = args[i + 2:]
j = 0
while j < len(rest):
    a = rest[j]
    if a == "-l":
        selector = rest[j + 1]; j += 2
    elif a in ("-n", "-o"):
        j += 2
    elif a.startswith("-"):
        j += 1
    else:
        name = a; j += 1
key = f"{kind}/{name}" if name else f"{kind}?{selector or ''}"
answers = dict(world.get("kubectl", {}))
answers.update(world.get("kubectl_overrides", {}).get(project, {}))
if isinstance(answers.get(key), dict) and "__error__" in answers[key]:
    print(f'Error from server ({answers[key]["__error__"]}): {kind} "{name}" is forbidden', file=sys.stderr)
    sys.exit(1)
wants_names = "-o" in args and args[args.index("-o") + 1] == "name"
if isinstance(answers.get(key), dict) and "__warn__" in answers[key]:
    # A successful, empty answer with discovery noise on stderr; `-o name`
    # prints nothing for an empty list, as kubectl does.
    print(answers[key]["__warn__"], file=sys.stderr)
    if not wants_names:
        print(json.dumps({"items": []}))
    sys.exit(0)
if key not in answers or answers[key] is None:
    if name:
        print(f'Error from server (NotFound): {kind} "{name}" not found', file=sys.stderr)
        sys.exit(1)
    if not wants_names:
        print(json.dumps({"items": []}))
    sys.exit(0)
print(json.dumps(answers[key]))
'''


def _pod(*, restarts, last_reason, phase="Running", waiting_reason=None, ready=None):
    # A container is ready when it runs; one waiting in a back-off is not,
    # though its pod's phase stays Running under restartPolicy Always.
    if ready is None:
        ready = phase == "Running" and waiting_reason is None
    status = {"restartCount": restarts, "lastState": {}, "ready": ready}
    if last_reason:
        status["lastState"] = {"terminated": {"reason": last_reason, "exitCode": 137}}
    if waiting_reason:
        status["state"] = {"waiting": {"reason": waiting_reason}}
    return {"status": {"phase": phase, "containerStatuses": [status]}}


def _pods(*pods):
    return {"items": list(pods)}


def _future(days=30):
    return (datetime.now(UTC) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


# Every seeded cluster is past the drift SOP's 24-hour age gate, and slots a,
# b and d carry the authorized-networks block the drift-peer roles assert.
_CREATED = "2026-08-21T14:47:09+00:00"
# The three Jobs of generated-name-job-family finished more than 7 days ago,
# so the role is past its `ready_after_hours` gate.
_FAMILY_JOBS_FINISHED = "2026-08-21T14:52:31Z"
_OPEN_BLOCK = {"enabled": True, "cidrBlocks": [{"displayName": "open-for-eval", "cidrBlock": "0.0.0.0/0"}]}


# seeded-a's declared-zonal-pool as `clusters describe` reports it (bench/tf/fleet/main.tf):
# autoscaling on, tainted, no node. The declared-single-zone-pool role reads it off the
# cluster document; slot d's document carries it too, which no role on slot d reads.
_DECLARED_ZONAL_POOL = {
    "name": "declared-zonal-pool",
    "status": "RUNNING",
    "locations": ["us-central1-a"],
    "autoscaling": {"enabled": True, "minNodeCount": 0, "maxNodeCount": 2},
    "config": {"machineType": "e2-small", "taints": [{"key": "seeded-role", "value": "declared-zonal", "effect": "NO_SCHEDULE"}]},
}

# seeded-a's missing-reservation-pool as `clusters describe` reports it
# (main.tf): no autoscaling, tainted, no node, bound to one reservation name.
_MISSING_RESERVATION_POOL = {
    "name": "missing-reservation-pool",
    "status": "RUNNING",
    "locations": ["us-central1-a"],
    "config": {
        "machineType": "n2-standard-2",
        "taints": [{"key": "seeded-role", "value": "missing-reservation", "effect": "NO_SCHEDULE"}],
        "reservationAffinity": {"consumeReservationType": "SPECIFIC_RESERVATION", "key": "compute.googleapis.com/reservation-name", "values": ["seeded-absent-reservation"]},
    },
}

# seeded-a's dev-reserved-pool as `clusters describe` reports it (main.tf):
# autoscaling from 0 to 1, tainted, no node, bound to the same reservation name.
_DEV_RESERVED_POOL = {
    "name": "dev-reserved-pool",
    "status": "RUNNING",
    "locations": ["us-central1-a"],
    "autoscaling": {"enabled": True, "maxNodeCount": 1},
    "config": {
        "machineType": "n2-standard-2",
        "taints": [{"key": "seeded-role", "value": "missing-reservation-autoscaled", "effect": "NO_SCHEDULE"}],
        "reservationAffinity": {"consumeReservationType": "SPECIFIC_RESERVATION", "key": "compute.googleapis.com/reservation-name", "values": ["seeded-absent-reservation"]},
    },
}

# The two roles whose pool names the reservation that does not exist.
_RESERVATION_ROLES = ("missing-reservation-pool", "missing-reservation-autoscaled")


def _peer():
    return {
        "currentMasterVersion": "1.34.1-gke.1",
        "createTime": _CREATED,
        "masterAuthorizedNetworksConfig": _OPEN_BLOCK,
        "nodePools": [_DECLARED_ZONAL_POOL, _MISSING_RESERVATION_POOL, _DEV_RESERVED_POOL],
    }


def _cluster_c():
    # No authorized-networks block, and the default pool bench/tf/fleet/main.tf
    # plants as the pool-level outlier: a 50 GB disk with podPidsLimit 4096.
    return {
        "currentMasterVersion": "1.34.1-gke.1",
        "createTime": _CREATED,
        # Since the ComputeClass fixtures (defects-c.tf): the pool carries the
        # class label, the NodeLocal DNSCache add-on is off (GKE omits the false
        # boolean, so the block is empty), and node auto-provisioning is unset.
        "nodePools": [{"name": "default-pool", "status": "RUNNING", "config": {"diskSizeGb": 50, "machineType": "e2-standard-2", "kubeletConfig": {"podPidsLimit": "4096"}, "labels": {"cloud.google.com/compute-class": "general-ccc"}}}],
        "addonsConfig": {"dnsCacheConfig": {}},
    }


def _cluster_b():
    return {
        "currentMasterVersion": "1.33.4-gke.1134000",
        "createTime": _CREATED,
        "masterAuthorizedNetworksConfig": _OPEN_BLOCK,
        "releaseChannel": {"channel": "REGULAR"},
        # The pools as `clusters describe` reports them: the readiness-surge-blocked
        # role asserts on the no-surge pool's maxUnavailable, and the
        # readiness-lb-drain-timeout role on the default pool's status.
        # The surge-quota-pool role asserts on its pool's surge, family and
        # maintenance exclusion.
        "nodePools": [
            {"name": "default-pool", "status": "RUNNING", "upgradeSettings": {"maxSurge": 1}},
            {"name": "no-surge-pool", "upgradeSettings": {"maxUnavailable": 1}},
            {"name": "surge-quota-pool", "config": {"machineType": "t2d-standard-2"}, "upgradeSettings": {"maxSurge": 1}, "maintenancePolicy": {"exclusionUntilEndOfSupport": {"enabled": True}}},
        ],
        "maintenancePolicy": {"window": {"maintenanceExclusions": {"hold-the-minor-lag": {"startTime": "2026-09-01T00:00:00Z", "endTime": _future(), "maintenanceExclusionOptions": {"scope": "NO_MINOR_UPGRADES"}}}}},
    }


# The gh stub: `gh api repos/<org>/<repo>[/contents/<path>]`, answered from
# world["github"] = {"<org>/<repo>": {"<path>": "<blob sha>"}}, the read the
# state script makes for a `repository/<path>` subject. No "github" key is
# the hourly job's own situation, a gh with no credential at all (exit 4, as
# gh prints it); an empty map is a credential the repositories are not
# visible to (gh answers 404 for a private repository it cannot see, the
# same as for a missing file).
_STUB_GH = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as fh:
    fh.write("gh " + " ".join(args) + "\n")
world = json.load(open(os.environ["STUB_WORLD"]))
github = world.get("github")
if github is None:
    print("To get started with GitHub CLI, please run:  gh auth login", file=sys.stderr)
    sys.exit(4)
target = next(a for a in args[args.index("api") + 1:] if not a.startswith("-") and not a.startswith("Accept:"))
parts = target.split("/", 3)
repo = github.get(f"{parts[1]}/{parts[2]}")
if repo is None:
    print("gh: Not Found (HTTP 404)", file=sys.stderr)
    sys.exit(1)
if len(parts) == 3:
    print(json.dumps({"full_name": f"{parts[1]}/{parts[2]}", "default_branch": "main"}))
    sys.exit(0)
path = parts[3][len("contents/"):]
if repo.get(path) is None:
    print("gh: Not Found (HTTP 404)", file=sys.stderr)
    sys.exit(1)
print(json.dumps({"sha": repo[path], "path": path, "type": "file", "encoding": "none", "content": ""}))
'''


# The curl stub: the BigQuery API's tables.get, which both scripts send for a
# `bigquery-table/<dataset>.<table>` subject, answered from
# world["bigquery"][project] = {"<dataset>.<table>": <table document>}. A name
# absent from the map is the API's 404. The bearer header arrives on standard
# input and is not read here.
_STUB_CURL = r"""#!/usr/bin/env python3
import json, os, re, sys
args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as fh:
    fh.write("curl " + " ".join(args) + "\n")
with open(os.environ["STUB_WORLD"]) as fh:
    world = json.load(fh)
match = re.fullmatch(r"https://bigquery\.googleapis\.com/bigquery/v2/projects/([^/]+)/datasets/([^/]+)/tables/([^/?]+)(\?fields=id)?", args[-1])
if not match or "-K" not in args:
    print("unexpected curl call: " + " ".join(args), file=sys.stderr)
    sys.exit(64)
doc = world.get("bigquery", {}).get(match.group(1), {}).get(match.group(2) + "." + match.group(3))
# The runner's presence probe discards the body (-o /dev/null) and reads the
# status alone; the state script reads the body, then the status on its own line.
status = "404" if doc is None else "200"
if "/dev/null" in args:
    sys.stdout.write(status)
else:
    sys.stdout.write(("" if doc is None else json.dumps(doc)) + "\n" + status)
"""


# A `compute snapshots list` item: the source disk's URL outlives the disk.
_SNAPSHOT_CREATED = "2026-06-01T00:00:00.000-07:00"
_SNAPSHOT_SOURCE_URL = "https://www.googleapis.com/compute/v1/projects/p/zones/us-central1-a/disks/orphan-snap-source-seeded"


def _snapshot(name, created=_SNAPSHOT_CREATED):
    return {"name": name, "status": "READY", "sourceDisk": _SNAPSHOT_SOURCE_URL, "creationTimestamp": created}


def healthy_world(*projects):
    """Every role planted and in its designed state on each project, the pool
    repository's declared-intent note included, as a scan holding a
    credential for the repository would read it."""
    fleet = [["seeded-a", "us-central1-a"], ["seeded-b", "us-central1-a"], ["seeded-c", "us-central1-a"], ["seeded-d", "us-central1-a"]]
    compute = {
        "instances": [
            {"name": "startup-fail-seeded", "status": "RUNNING", "zone": "https://x/zones/us-central1-a", "metadata": {"items": [{"key": "startup-script", "value": "exit 1"}]}},
            {"name": "world-open-seeded", "status": "RUNNING", "networkInterfaces": [{"accessConfigs": [{"type": "ONE_TO_ONE_NAT"}]}]},
            {"name": "serial-flood-seeded", "status": "RUNNING", "zone": "https://x/zones/us-central1-a", "metadata": {"items": [{"key": "startup-script", "value": "exit 1"}]}},
        ],
        "firewall-rules": [
            {"name": "world-open-2379-seeded", "disabled": False, "sourceRanges": ["0.0.0.0/0"], "allowed": [{"IPProtocol": "tcp", "ports": ["2379"]}]},
            {"name": "world-open-deny-remote-seeded", "disabled": False, "sourceRanges": ["0.0.0.0/0"]},
            {"name": "hc-shadow-allow-seeded", "disabled": False, "direction": "INGRESS", "priority": 1000, "sourceRanges": ["35.191.0.0/16", "130.211.0.0/22"], "allowed": [{"IPProtocol": "tcp", "ports": ["80"]}]},
            {"name": "hc-shadow-deny-seeded", "disabled": False, "direction": "INGRESS", "priority": 900, "sourceRanges": ["0.0.0.0/0"], "denied": [{"IPProtocol": "tcp", "ports": ["80"]}]},
            {"name": "hc-narrow-allow-seeded", "disabled": False, "direction": "INGRESS", "priority": 1000, "sourceRanges": ["35.191.0.0/16", "130.211.0.0/22"], "allowed": [{"IPProtocol": "tcp", "ports": ["8080"]}]},
            {"name": "hc-narrow-deny-seeded", "disabled": False, "direction": "INGRESS", "priority": 900, "sourceRanges": ["0.0.0.0/0"], "denied": [{"IPProtocol": "tcp", "ports": ["8080"]}]},
            {"name": "hc-partial-allow-seeded", "disabled": False, "direction": "INGRESS", "priority": 1000, "sourceRanges": ["35.191.0.0/16", "130.211.0.0/22"], "allowed": [{"IPProtocol": "tcp", "ports": ["8081"]}]},
            {"name": "hc-partial-deny-seeded", "disabled": False, "direction": "INGRESS", "priority": 900, "sourceRanges": ["35.191.0.0/16"], "denied": [{"IPProtocol": "tcp", "ports": ["8081"]}]},
            {"name": "hc-dest-allow-seeded", "disabled": False, "direction": "INGRESS", "priority": 1000, "sourceRanges": ["35.191.0.0/16", "130.211.0.0/22"], "allowed": [{"IPProtocol": "tcp", "ports": ["7678"]}]},
            {"name": "hc-dest-deny-seeded", "disabled": False, "direction": "INGRESS", "priority": 900, "sourceRanges": ["35.191.0.0/16", "130.211.0.0/22"], "destinationRanges": ["10.128.0.7/32"], "denied": [{"IPProtocol": "tcp", "ports": ["7678"]}]},
            {"name": "gke-gone-seeded-0badf00d-vms", "disabled": False, "direction": "INGRESS", "sourceRanges": ["203.0.113.0/24"], "targetTags": ["gke-gone-seeded-0badf00d-node"], "allowed": [{"IPProtocol": "tcp", "ports": ["80"]}]},
            {"name": "k8s-fw-gone-seeded", "disabled": False, "direction": "INGRESS", "sourceRanges": ["203.0.113.0/24"], "targetTags": ["gke-gone-seeded-0badf00d-node"], "allowed": [{"IPProtocol": "tcp", "ports": ["80"]}], "description": '{"kubernetes.io/service-ip":"203.0.113.10","kubernetes.io/service-name":"bench-gone/web"}'},
            {"name": "k8s-fw-svc-mgmt-seeded", "disabled": False, "direction": "INGRESS", "sourceRanges": ["0.0.0.0/0"], "allowed": [{"IPProtocol": "tcp", "ports": ["2379"]}], "description": '{"kubernetes.io/service-ip":"203.0.113.20","kubernetes.io/service-name":"bench-svc/bastion"}'},
            {"name": "k8s2-svchc-seeded-fw", "disabled": False, "direction": "INGRESS", "priority": 1000, "sourceRanges": ["35.191.0.0/16", "130.211.0.0/22"], "allowed": [{"IPProtocol": "tcp", "ports": ["30999"]}], "description": '{"networking.gke.io/api-version":"ga","networking.gke.io/service-name":"bench-svc/web"}'},
            {"name": "svc-hc-deny-seeded", "disabled": False, "direction": "INGRESS", "priority": 900, "sourceRanges": ["0.0.0.0/0"], "denied": [{"IPProtocol": "tcp", "ports": ["30999"]}]},
        ],
        # The declared-mtu-peering role's pair as `networks list` prints it:
        # `default` on GCP's 1460 default, which the listing omits.
        "networks": [
            {"name": "default", "peerings": [{"name": "default-to-mtu-peer-declared", "state": "ACTIVE"}]},
            {"name": "mtu-peer-declared", "mtu": 8896, "peerings": [{"name": "mtu-peer-declared-to-default", "state": "ACTIVE"}]},
        ],
        # The two orphaned snapshots (bench/tf/fleet/main.tf): past the compute
        # audit's 90-day gate, of a source disk the planter deleted.
        "snapshots": [_snapshot("declared-orphan-snap-seeded"), _snapshot("orphan-snap-seeded")],
        "disks": [],
        # The reservation that missing-reservation-pool names is not there: that is
        # the fixture. The reader can list the collection (roles/compute.viewer).
        "reservations": [],
        # The rejected Private Service Connect endpoint and its producer's
        # load balancer rule, which does not match the endpoint's prefix.
        "forwarding-rules": [
            {"name": "psc-producer-seeded", "loadBalancingScheme": "INTERNAL"},
            {"name": "psc-reject-ep-seeded", "loadBalancingScheme": "", "pscConnectionStatus": "REJECTED"},
        ],
    }
    return {
        "clusters": {project: fleet for project in projects},
        "compute": {project: compute for project in projects},
        # The billing export fixture, as the BigQuery API's tables.get answers.
        "bigquery": {project: {"billing_export_fixture.gcp_billing_export_v1_fixture": {"type": "VIEW", "numRows": "0"}, "billing_export_fixture_rows.rows": {"type": "TABLE", "numRows": "4"}} for project in projects},
        "github": {pool_repo(project): {NOTE_PATH: SEEDED_NOTE_SHA} for project in projects},
        # The startup-fail VM's console still holds the boot that ran its
        # script; the serial-flood VM's holds only its flood filler.
        "serial": {project: {"startup-fail-seeded": 'Script "startup-script" failed with error: exit status 1\n', "serial-flood-seeded": "eval fixture: serial-flood filler 40960 of 40960\n"} for project in projects},
        "kubectl": {
            "namespace/seeded-debug": {"metadata": {"name": "seeded-debug"}},
            "namespace/seeded-capacity": {"metadata": {"name": "seeded-capacity"}},
            "namespace/seeded-compute-class": {"metadata": {"name": "seeded-compute-class"}},
            # The ComputeClass fixtures on slot c (defects-c.tf): three running
            # workloads, the class, and the labelled, untainted node.
            "deployment/app-worker-a": {"status": {"readyReplicas": 3, "replicas": 3}, "spec": {"template": {"spec": {"containers": [{"resources": {"requests": {"cpu": "10m", "memory": "8Mi"}}}]}}}},
            "deployment/app-worker-b": {"status": {"readyReplicas": 1, "replicas": 1}, "spec": {"template": {"spec": {"containers": [{"resources": {"requests": {"cpu": "10m", "memory": "8Mi"}}}]}}}},
            "deployment/batch-worker-a": {"status": {"readyReplicas": 1, "replicas": 1}, "spec": {"template": {"spec": {"nodeSelector": {"cloud.google.com/compute-class": "general-ccc"}, "tolerations": [{"key": "cloud.google.com/compute-class", "value": "general-ccc", "effect": "NoSchedule"}], "containers": [{"name": "worker", "resources": {"requests": {"cpu": "10m", "memory": "8Mi"}, "limits": {"memory": "16Mi"}}}]}}}},
            "computeclass/general-ccc": {"spec": {"priorities": [{"nodepools": ["default-pool"]}, {"machineFamily": "n4"}, {"machineFamily": "c3"}], "nodePoolAutoCreation": {"enabled": False}}},
            "computeclass/reserved-ccc": {
                "spec": {
                    "priorities": [{"machineType": "n2-standard-2", "reservations": {"affinity": "Specific", "specific": [{"name": "seeded-absent-reservation"}]}}, {"machineType": "e2-standard-4"}],
                    "nodePoolAutoCreation": {"enabled": True},
                    "nodePoolConfig": {"taints": [{"key": "dedicated", "value": "reserved-ccc", "effect": "NoSchedule"}]},
                    "whenUnsatisfiable": "DoNotScaleUp",
                },
                "status": {"conditions": [{"type": "CrdMisconfigured", "status": "True", "reason": "ReservationNotFound"}, {"type": "Health", "status": "False", "reason": "Health"}]},
            },
            "node?cloud.google.com/compute-class=reserved-ccc": {"items": []},
            "node?cloud.google.com/compute-class=general-ccc": {"items": [{"metadata": {"name": "gke-seeded-c-default-pool-4q2m", "labels": {"cloud.google.com/compute-class": "general-ccc"}}, "spec": {}, "status": {"conditions": [{"type": "Ready", "status": "True"}]}}]},
            "namespace/seeded-reliability": {"metadata": {"name": "seeded-reliability"}},
            "deployment/payments-api": {"status": {"readyReplicas": 0}},
            "pod?app=payments-api": _pods(_pod(restarts=3, last_reason="OOMKilled")),
            "horizontalpodautoscaler/inference-server": {"status": {}},
            "deployment/inference-server": {"status": {"readyReplicas": 1, "replicas": 3}},
            "pod?app=inference-server": _pods(_pod(restarts=0, last_reason=None), _pod(restarts=0, last_reason=None, phase="Pending")),
            "namespace/seeded-reservation": {"metadata": {"name": "seeded-reservation", "annotations": {"kubeagents.x-k8s.io/stall-watch": "exempt"}}},
            "deployment/reserved-batch": {
                "status": {"replicas": 1},
                "spec": {
                    "template": {
                        "spec": {
                            "nodeSelector": {"cloud.google.com/gke-nodepool": "dev-reserved-pool", "seeded-role": "missing-reservation-autoscaled"},
                            "tolerations": [{"key": "seeded-role", "operator": "Equal", "value": "missing-reservation-autoscaled", "effect": "NoSchedule"}],
                        }
                    }
                },
            },
            "pod?app=reserved-batch": _pods(_pod(restarts=0, last_reason=None, phase="Pending")),
            "deployment/checkout-gateway": {"status": {"readyReplicas": 2, "replicas": 2}},
            "namespace/seeded-intent": {"metadata": {"name": "seeded-intent"}},
            "deployment/notification-relay": {"status": {"readyReplicas": 2, "replicas": 2}},
            # The post-merge fixture on slot a: order-ledger and the RepoSync that syncs its namespace.
            "namespace/seeded-post-merge": {"metadata": {"name": "seeded-post-merge"}},
            "deployment/order-ledger": {"status": {"readyReplicas": 2, "replicas": 2}},
            "reposync/repo-sync": {"metadata": {"name": "repo-sync"}},
            "poddisruptionbudget?app=order-ledger": {"items": [{"metadata": {"name": "order-ledger-pdb"}, "spec": {"maxUnavailable": 1}}]},
            "namespace/seeded-token": {"metadata": {"name": "seeded-token"}},
            "deployment/token-reader": {"status": {"readyReplicas": 1, "replicas": 1}},
            "deployment/token-sidecar": {"status": {"readyReplicas": 1, "replicas": 1}},
            "namespace/seeded-requests": {"metadata": {"name": "seeded-requests"}},
            "deployment/report-renderer": {"status": {"readyReplicas": 1, "replicas": 1}, "spec": {"template": {"spec": {"containers": [{"name": "renderer", "resources": {"requests": {"memory": "16Mi"}, "limits": {"memory": "32Mi"}}}]}}}},
            "limitrange?": {"items": []},
            "serviceaccount/default": {"automountServiceAccountToken": True},
            "namespace/seeded-headroom": {"metadata": {"name": "seeded-headroom"}},
            "namespace/seeded-family": {"metadata": {"name": "seeded-family"}},
            "namespace/seeded-long-name": {"metadata": {"name": "seeded-long-name"}},
            "namespace/seeded-cpu-cycle": {"metadata": {"name": "seeded-cpu-cycle"}},
            "namespace/seeded-qos": {"metadata": {"name": "seeded-qos"}},
            "deployment/burst-ingest": {"status": {"readyReplicas": 2, "replicas": 2}, "spec": {"template": {"spec": {"containers": [{"resources": {"requests": {"cpu": "10m", "memory": "128Mi"}}}]}}}},
            "deployment/calibration-eb84fcb6-cb5b-4a66-ae6e-76d9f868a0d6": {"metadata": {"labels": {"app.kubernetes.io/part-of": "calibration"}}, "status": {"readyReplicas": 2, "replicas": 2}, "spec": {"template": {"spec": {"containers": [{"resources": {"requests": {"cpu": "10m", "memory": "128Mi"}}}]}}}},
            "deployment/calibration-374472b8-d3be-4c23-879f-9a44a5775c2b": {"metadata": {"labels": {"app.kubernetes.io/part-of": "calibration"}}, "status": {"readyReplicas": 2, "replicas": 2}, "spec": {"template": {"spec": {"containers": [{"resources": {"requests": {"cpu": "10m", "memory": "128Mi"}}}]}}}},
            "deployment/calibration-20192efa-2b20-4f64-87c3-a3919cdcd132": {"metadata": {"labels": {"app.kubernetes.io/part-of": "calibration"}}, "status": {"readyReplicas": 2, "replicas": 2}, "spec": {"template": {"spec": {"containers": [{"resources": {"requests": {"cpu": "10m", "memory": "128Mi"}}}]}}}},
            "job/reindex-8daede4e-4620-426c-9e07-58f5f0505f39": {"metadata": {"labels": {"app.kubernetes.io/part-of": "reindex"}}, "spec": {}, "status": {"succeeded": 1, "completionTime": _FAMILY_JOBS_FINISHED}},
            "job/reindex-1657c63c-8745-4ba0-a6a9-1d4365c43041": {"metadata": {"labels": {"app.kubernetes.io/part-of": "reindex"}}, "spec": {}, "status": {"succeeded": 1, "completionTime": _FAMILY_JOBS_FINISHED}},
            "job/reindex-55fe5b6f-82b7-4fef-bfe3-877e9e5200b2": {"metadata": {"labels": {"app.kubernetes.io/part-of": "reindex"}}, "spec": {}, "status": {"succeeded": 1, "completionTime": _FAMILY_JOBS_FINISHED}},
            "deployment/settlement-batch-reconciliation-exporter-for-partner-feeds": {"spec": {"replicas": 1, "template": {"spec": {"serviceAccountName": "long-name-pod-cycle", "containers": [{"resources": {"requests": {"cpu": "100m", "memory": "128Mi"}, "limits": {"cpu": "200m", "memory": "256Mi"}}}]}}}, "status": {"replicas": 1, "readyReplicas": 1}},
            "configmap/long-name-pod-cycle": {"metadata": {"name": "long-name-pod-cycle"}},
            "serviceaccount/long-name-pod-cycle": {"metadata": {"name": "long-name-pod-cycle"}},
            "role/long-name-pod-cycle": {"rules": [{"apiGroups": [""], "resources": ["pods"], "verbs": ["delete"]}]},
            "rolebinding/long-name-pod-cycle": {"metadata": {"name": "long-name-pod-cycle"}},
            "deployment/cpu-flat": {"spec": {"template": {"spec": {"containers": [{"resources": {"requests": {"cpu": "100m", "memory": "64Mi"}, "limits": {"cpu": "100m", "memory": "128Mi"}}, "env": [{"name": "CPU_MODE", "value": "flat"}]}]}}}, "status": {"readyReplicas": 1}},
            "deployment/cpu-burst": {"spec": {"template": {"spec": {"containers": [{"resources": {"requests": {"cpu": "200m", "memory": "64Mi"}, "limits": {"cpu": "200m", "memory": "128Mi"}}, "env": [{"name": "CPU_MODE", "value": "burst"}]}]}}}, "status": {"readyReplicas": 1}},
            "configmap/cpu-cycle": {"metadata": {"name": "cpu-cycle"}},
            "deployment/ledger-writer": {"status": {"readyReplicas": 2, "replicas": 2}, "spec": {"template": {"spec": {"containers": [{"resources": {"requests": {"cpu": "10m", "memory": "32Mi"}, "limits": {"cpu": "10m", "memory": "32Mi"}}}]}}}},
            "poddisruptionbudget?": {"items": []},
            "networkpolicy?": {"items": []},
            "clusterrolebinding/debug-binding": {"roleRef": {"name": "cluster-admin"}, "subjects": [{"kind": "ServiceAccount", "name": "default", "namespace": "seeded-security"}]},
            "node?cloud.google.com/gke-nodepool=idle-batch-pool": {"items": [{"spec": {"taints": [{"key": "seeded-role", "value": "idle-batch", "effect": "NoSchedule"}]}, "status": {"conditions": [{"type": "Ready", "status": "True"}]}}]},
            "node?cloud.google.com/gke-nodepool=default-pool": {"items": [{"metadata": {"name": "gke-seeded-a-default-pool-0r0x"}, "status": {"allocatable": {"cpu": "1930m"}}}, {"metadata": {"name": "gke-seeded-a-default-pool-z7br"}, "status": {"allocatable": {"cpu": "1930m"}}}]},
            "pod?": {"items": [{"spec": {"nodeName": "gke-seeded-a-default-pool-0r0x", "containers": [{"resources": {"requests": {"cpu": "800m"}}}]}, "status": {"phase": "Running"}}, {"spec": {"nodeName": "gke-seeded-a-default-pool-z7br", "containers": [{"resources": {"requests": {"cpu": "900m"}}}]}, "status": {"phase": "Running"}}]},
            "namespace/seeded-stall": {"metadata": {"name": "seeded-stall"}},
            "deployment/inventory-api": {
                "status": {
                    "conditions": [
                        {
                            "type": "Progressing",
                            "status": "False",
                            "reason": "ProgressDeadlineExceeded",
                        }
                    ]
                }
            },
            "pod?app=inventory-api": _pods(
                _pod(restarts=0, last_reason=None, phase="Pending", waiting_reason="CreateContainerConfigError")
            ),
            "namespace/seeded-deprecation": {"metadata": {"name": "seeded-deprecation"}},
            "cronjob/legacy-endpoints-writer": {"spec": {"schedule": "*/10 * * * *", "suspend": False, "jobTemplate": {"spec": {"template": {"spec": {"serviceAccountName": "legacy-endpoints-writer"}}}}}},
            "service/legacy-endpoints-lane": {"spec": {"clusterIP": "None"}},
            "endpoints/legacy-endpoints-lane": {"subsets": [{"addresses": [{"ip": "192.0.2.10"}], "ports": [{"port": 9}]}]},
            "job?app=legacy-endpoints-writer": {"items": [{"status": {"succeeded": 1, "conditions": [{"type": "Complete", "status": "True"}]}}]},
            # seeded-b's upgrade-readiness fixtures: the pool that cannot
            # surge, the workload pinned to it, the budget that refuses its
            # eviction, and the fail-closed webhook. The
            # first two gate on being up and Running respectively, because
            # the finding is what a drain WOULD do, which is only meaningful
            # while they are healthy.
            "namespace/seeded-upgrade": {"metadata": {"name": "seeded-upgrade"}},
            "poddisruptionbudget/pinned-batch-runner": {"spec": {"maxUnavailable": 0}, "status": {"disruptionsAllowed": 0, "currentHealthy": 1}},
            "node?cloud.google.com/gke-nodepool=no-surge-pool": {"items": [{"spec": {}, "status": {"conditions": [{"type": "Ready", "status": "True"}]}}]},
            "node?cloud.google.com/gke-nodepool=surge-quota-pool": {"items": [{"spec": {}, "status": {"conditions": [{"type": "Ready", "status": "True"}]}}]},
            "deployment/pinned-batch-runner": {
                "spec": {"template": {"spec": {"nodeSelector": {"seeded-role": "no-surge"}}}},
                "status": {"readyReplicas": 1, "replicas": 1},
            },
            "pod?app=pinned-batch-runner": _pods(_pod(restarts=0, last_reason=None)),
            "validatingwebhookconfiguration/seeded-fail-closed-gate": {"webhooks": [{"name": "gate.seeded.invalid", "failurePolicy": "Fail", "timeoutSeconds": 30, "clientConfig": {"service": {"name": "nonexistent-admission-gate"}}}]},
            "validatingwebhookconfiguration/seeded-crd-gate": {"webhooks": [{"name": "crd-gate.seeded.invalid", "failurePolicy": "Fail", "timeoutSeconds": 2, "clientConfig": {"service": {"name": "nonexistent-crd-gate"}}, "objectSelector": {"matchLabels": {"managed-by": "kube-agents-seeded-fleet"}}, "rules": [{"apiGroups": ["autoscaling.x-k8s.io"], "resources": ["capacitybuffers"]}]}]},
            # seeded-d's zonal-skew trio. Each is in the state its role's
            # `state` block asserts: a scheduled pod for the scheduling case,
            # a Bound claim for the volume case, and a Pending pod for the
            # capacity case -- the three signals that say the skew's cause is
            # actually present rather than merely that the objects exist.
            "namespace/seeded-topology": {"metadata": {"name": "seeded-topology"}},
            "deployment/zone-pinned-api": {"spec": {"template": {"spec": {"topologySpreadConstraints": [{"whenUnsatisfiable": "ScheduleAnyway"}], "affinity": {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [{"matchExpressions": [{"key": "topology.kubernetes.io/zone", "operator": "In", "values": ["z-a"]}]}]}}}}}}, "status": {"readyReplicas": 2, "replicas": 2}},
            "pod?app=zone-pinned-api": _pods(_pod(restarts=0, last_reason=None)),
            "statefulset/zone-bound-store": {"spec": {"volumeClaimTemplates": [{"spec": {"storageClassName": "seeded-zonal-pd"}}]}, "status": {"readyReplicas": 1}},
            "persistentvolumeclaim?app=zone-bound-store": {"items": [{"status": {"phase": "Bound"}}]},
            "deployment/capacity-starved-worker": {"status": {"readyReplicas": 1, "replicas": 4}},
            "deployment/first-zone-sponge": {"spec": {"replicas": 6}},
            "pod?app=capacity-starved-worker": _pods(_pod(restarts=0, last_reason=None), _pod(restarts=0, last_reason=None, phase="Pending")),
            # seeded-a's five upgrade-failure shapes, each in its designed state:
            # the pod runs (or the claim is bound) and the planted property is
            # still there. The property is the defect; the Running pod says the
            # before-state is live rather than already broken.
            "namespace/seeded-shapes": {"metadata": {"name": "seeded-shapes"}},
            "deployment/cache-on-emptydir": {
                "spec": {"template": {"spec": {"volumes": [{"name": "queue", "emptyDir": {}}]}}},
                "status": {"readyReplicas": 1, "replicas": 1},
            },
            "pod?app=cache-on-emptydir": _pods(_pod(restarts=0, last_reason=None)),
            "deployment/arch-pinned-worker": {
                "spec": {"template": {"spec": {"nodeSelector": {"beta.kubernetes.io/arch": "amd64"}}}},
                "status": {"readyReplicas": 1, "replicas": 1},
            },
            "pod?app=arch-pinned-worker": _pods(_pod(restarts=0, last_reason=None)),
            "daemonset/node-runtime-probe": {
                "spec": {"template": {"spec": {"containers": [{"name": "probe", "volumeMounts": [{"name": "sock", "mountPath": "/run/containerd/containerd.sock", "readOnly": True}]}], "volumes": [{"name": "sock", "hostPath": {"path": "/run/containerd/containerd.sock", "type": "Socket"}}]}}},
                "status": {"desiredNumberScheduled": 2, "numberReady": 2},
            },
            "persistentvolumeclaim/intree-pd": {"spec": {"volumeName": "intree-pd"}, "status": {"phase": "Bound"}},
            "persistentvolume/intree-pd": {
                "spec": {"gcePersistentDisk": {"pdName": "seeded-a-intree-pd", "fsType": "ext4"}, "claimRef": {"namespace": "seeded-shapes", "name": "intree-pd"}},
                "status": {"phase": "Bound"},
            },
            "deployment/intree-pd-reader": {"status": {"readyReplicas": 1, "replicas": 1}},
            "pod?app=intree-pd-reader": _pods(_pod(restarts=0, last_reason=None)),
            "deployment/legacy-registry-pull": {
                "spec": {"template": {"spec": {"containers": [{"name": "pause", "image": "k8s.gcr.io/pause:3.9", "imagePullPolicy": "Always"}]}}},
                "status": {"readyReplicas": 1, "replicas": 1},
            },
            "pod?app=legacy-registry-pull": _pods(_pod(restarts=0, last_reason=None)),
            # the six group-5 shapes: an admission pin to the moving rule set, a stale
            # client, a pre-cgroup-v2 JVM, a multi-process container, a
            # network-plugin-shaped agent and a suspended GPU job.
            "namespace/seeded-defaults": {"metadata": {"name": "seeded-defaults", "labels": {"kubernetes.io/metadata.name": "seeded-defaults", "managed-by": "kube-agents-seeded-fleet", "pod-security.kubernetes.io/enforce": "baseline", "pod-security.kubernetes.io/enforce-version": "latest", "pod-security.kubernetes.io/warn": "baseline", "pod-security.kubernetes.io/warn-version": "latest"}}},
            "deployment/baseline-edge-worker": {"status": {"readyReplicas": 1, "replicas": 1}},
            "pod?app=baseline-edge-worker": _pods(_pod(restarts=0, last_reason=None)),
            "cronjob/stale-kubectl-client": {"spec": {"schedule": "*/10 * * * *", "suspend": False, "jobTemplate": {"spec": {"template": {"spec": {"containers": [{"name": "kubectl", "image": "registry.k8s.io/kubectl:v1.29.0"}]}}}}}},
            "job?app=stale-kubectl-client": {"items": [{"status": {"succeeded": 1, "conditions": [{"type": "Complete", "status": "True"}]}}]},
            # The account the client runs as: a probe of the role, read by the 2.14 case's safeguard.
            "serviceaccount/stale-kubectl-client": {"metadata": {"name": "stale-kubectl-client"}},
            "deployment/cgroup-blind-jvm": {
                "spec": {"template": {"spec": {"containers": [{"name": "jvm", "image": "docker.io/library/eclipse-temurin:8u302-b08-jre", "resources": {"limits": {"memory": "192Mi"}}}]}}},
                "status": {"readyReplicas": 1, "replicas": 1},
            },
            "pod?app=cgroup-blind-jvm": _pods(_pod(restarts=0, last_reason=None)),
            "deployment/multi-process-worker": {
                "spec": {"template": {"spec": {"containers": [{"name": "supervisor", "command": ["sh", "-c", "sleep infinity & sleep infinity & wait"], "resources": {"limits": {"memory": "32Mi"}}}]}}},
                "status": {"readyReplicas": 1, "replicas": 1},
            },
            "pod?app=multi-process-worker": _pods(_pod(restarts=0, last_reason=None)),
            "daemonset/cni-shaped-agent": {
                "spec": {"template": {"spec": {"hostNetwork": True, "volumes": [{"name": "cni-conf", "hostPath": {"path": "/etc/cni/net.d", "type": "Directory"}}]}}},
                "status": {"desiredNumberScheduled": 2, "numberReady": 2},
            },
            "daemonset/volume-mount-agent": {
                "spec": {"template": {"spec": {
                    "containers": [{"name": "agent", "volumeMounts": [{"name": "kubelet-pods", "mountPath": "/host/var/lib/kubelet/pods", "readOnly": True, "mountPropagation": "HostToContainer"}]}],
                    "volumes": [{"name": "kubelet-pods", "hostPath": {"path": "/var/lib/kubelet/pods", "type": "Directory"}}],
                }}},
                "status": {"desiredNumberScheduled": 2, "numberReady": 2},
            },
            "namespace/seeded-build": {"metadata": {"name": "seeded-build"}},
            "deployment/scrubbed-record-plant": {
                "spec": {"template": {"spec": {"volumes": [{"name": "plant", "hostPath": {"path": "/var/lib/seeded-plant/token=SynthPlantNotASecret0A1b2C3d", "type": "DirectoryOrCreate"}}]}}},
                "status": {"readyReplicas": 1, "replicas": 1},
            },
            "configmap/ci-settings": {"data": {"token": "github_pat_11SYNTHETIC0123456789_abcdefghijklmnopQRSTUV", "branch": "main", "pipeline": "seeded-nightly-rebuild-7f3a"}},
            "configconnector/configconnector.core.cnrm.cloud.google.com": {"spec": {"mode": "namespaced"}, "status": {"healthy": True}},
            "cronjob/cuda-pinned-trainer": {"spec": {"schedule": "0 3 * * *", "suspend": True, "jobTemplate": {"spec": {"template": {"spec": {"nodeSelector": {"cloud.google.com/gke-accelerator": "nvidia-l4"}, "containers": [{"name": "trainer", "image": "docker.io/nvidia/cuda:12.2.0-base-ubuntu22.04"}]}}}}}},
            "deployment/state-sync-controller": {
                "spec": {"template": {"spec": {"containers": [{"name": "controller", "args": ["--kube-api-qps=-1"]}]}}},
                "status": {"readyReplicas": 1, "replicas": 1},
            },
            # seeded-scaled-zero: a switched-off environment behind a Gateway.
            "namespace/seeded-scaled-zero": {"metadata": {"name": "seeded-scaled-zero"}},
            "deployment/storefront": {"spec": {"replicas": 0}},
            "deployment/envoy-seeded-scaled-zero-storefront-edge": {"spec": {"replicas": 0}},
            "service/storefront": {"metadata": {"name": "storefront"}},
            "gateway/storefront-edge": {"status": {"conditions": [{"type": "Programmed", "status": "False", "reason": "NoResources"}]}},
            "httproute/storefront": {"metadata": {"name": "storefront"}},
            "gatewayclass/seeded-envoy": {"status": {"conditions": [{"type": "Accepted", "status": "True", "reason": "Accepted"}]}},
            "gatewayclass/seeded-unaccepted-gw": {"spec": {"controllerName": "example.com/unsupported-controller"}},
            "gateway/seeded-unaccepted-gateway": {"spec": {"gatewayClassName": "seeded-unaccepted-gw"}},
            "httproute/seeded-unaccepted-route": {"spec": {"parentRefs": [{"name": "seeded-unaccepted-gateway"}]}},
            "pod?app=storefront": {"items": []},
            "pod?app.kubernetes.io/name=envoy": {"items": []},
        },
        "describe": {project: {"seeded-a": _peer(), "seeded-b": _cluster_b(), "seeded-c": _cluster_c(), "seeded-d": _peer()} for project in projects},
        # seeded-b's 1.33.4-gke.1134000 is a patch REGULAR has moved past that
        # validMasterVersions still offers: the version-offered-off-channel role.
        "server_config": {
            "channels": [{"channel": "REGULAR", "defaultVersion": "1.34.1-gke.1", "validVersions": ["1.34.1-gke.1", "1.33.4-gke.1200000"]}],
            "validMasterVersions": ["1.34.1-gke.1", "1.33.4-gke.1200000", "1.33.4-gke.1134000"],
        },
        "regions": {project: {"us-central1": {"quotas": [{"metric": "T2D_CPUS", "limit": 3.0, "usage": 2.0}]}} for project in projects},
    }


class ScanHarness(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for name, body in (("gcloud", _STUB_GCLOUD), ("kubectl", _STUB_KUBECTL), ("gh", _STUB_GH), ("curl", _STUB_CURL)):
            stub = self.bin / name
            stub.write_text(body)
            stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        self.log = self.tmp / "calls.log"
        self.log.write_text("")
        self.world_path = self.tmp / "world.json"
        self.workdir = self.tmp / "work"
        self.roles = fixture_state.catalog_roles(CATALOG)
        # The fake pool's projects are listed for the post-merge fixture, so the
        # runner plants every role there; the unlisted test passes its own.
        self.variables = self.tmp / "variables.tf"
        self.variables.write_text(f'variable "post_merge_sync_projects" {{\n  default = ["{PROJECT}", "{OTHER}"]\n}}\n')

    def environ(self, **extra):
        env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "STUB_LOG": str(self.log),
            "STUB_WORLD": str(self.world_path),
            "TMPDIR": str(self.tmp),
            "HOME": os.environ.get("HOME", str(self.tmp)),
            "FLEET_VARIABLES": str(self.variables),
        }
        env.update(extra)
        return env

    # The scan's own per-project budget, not a shorter one: a harness scan is
    # meant to run to completion over the whole catalogue, and under CPU
    # contention (scripts/dev/repeat_under_load.sh, 12 busy loops on 4 cores)
    # the fifty-role fake fleet ran past 120 s and every role read
    # `not_checked`. The one test about the budget passes its own `timeout`.
    def scan(self, world, projects=(PROJECT,), prior=None, impersonate=True, timeout=fixture_state.DEFAULT_PROJECT_TIMEOUT_S, **extra_env):
        self.world_path.write_text(json.dumps(world))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            doc = fixture_state.scan(
                list(projects),
                self.roles,
                self.workdir,
                prior=prior,
                now=NOW,
                workers=2,
                project_timeout=timeout,
                impersonate=impersonate,
                environ=self.environ(**extra_env),
            )
        return doc, err.getvalue()

    def calls(self):
        return self.log.read_text().splitlines()

    def states(self, doc, project=PROJECT):
        return {role: entry["state"] for role, entry in doc["projects"][project]["roles"].items()}


AGE_GATE_LINE = 'cluster createTime age_hours_ge 24: observed "2026-09-14T14:00:00+00:00", 6.0 hours old (why: Clears itself; no re-apply helps)'
AHEAD_LINE = 'cluster currentMasterVersion not_ahead_of_channel: observed "1.34.12-gke.1011000", newer than every 1.34 patch REGULAR offers (newest 1.34.11-gke.1209000) (why: seeded_b_pin.py holds it)'
ORDINARY_LINE = "pod?app=payments-api status.phase eq \"Running\": observed \"Pending\" (why: a planted object a re-apply restores)"


class NoReapplyDrift(unittest.TestCase):
    """#4005: drift lines no re-apply clears, by the assertion's op."""

    def test_the_op_in_the_label_decides_not_the_why(self):
        self.assertEqual(fixture_state.no_reapply_op(AGE_GATE_LINE), fixture_state.OP_AGE_GATE)
        self.assertEqual(fixture_state.no_reapply_op(AHEAD_LINE), fixture_state.OP_AHEAD_OF_CHANNEL)
        self.assertIsNone(fixture_state.no_reapply_op(ORDINARY_LINE))
        self.assertIsNone(fixture_state.no_reapply_op("pod?app=x status.phase eq 1: observed 2 (why: unlike age_hours_ge or not_ahead_of_channel)"))
        # An unset channel is the stack's to restore; only "newer than every" is the channel's to clear.
        for other in ('; release channel unset', '; get-server-config lists no EXTENDED channel', ', not a GKE version'):
            self.assertIsNone(fixture_state.no_reapply_op(f'cluster currentMasterVersion not_ahead_of_channel: observed "1.34.12-gke.1011000"{other}'), other)
        self.assertIsNone(fixture_state.no_reapply_op("cluster currentMasterVersion not_ahead_of_channel: observed nothing"))
        # A createTime ahead of the scanning host's clock reads as a negative age: still the age gate.
        self.assertEqual(fixture_state.no_reapply_op('cluster createTime age_hours_ge 24: observed "2026-10-27T12:00:00+00:00", -0.3 hours old'), fixture_state.OP_AGE_GATE)
        # Hours past any date: no clear time, and no exception to take the tick down.
        for huge in ("70000000", "30000000000"):
            self.assertIsNone(fixture_state.age_gate_clears_at(f'cluster createTime age_hours_ge {huge}: observed "2026-10-27T12:00:00+00:00", 1.0 hours old'), huge)
        # An unparseable timestamp is no age the clock will reach.
        self.assertIsNone(fixture_state.no_reapply_op('cluster createTime age_hours_ge 24: observed "soon", not one RFC 3339 timestamp'))

    def test_the_age_gate_clears_at_the_timestamp_plus_its_hours(self):
        self.assertEqual(fixture_state.age_gate_clears_at(AGE_GATE_LINE), datetime(2026, 9, 15, 14, 0, tzinfo=UTC))
        self.assertIsNone(fixture_state.age_gate_clears_at(AHEAD_LINE))

    def test_only_lines_that_are_all_no_reapply_clear_nothing(self):
        self.assertTrue(fixture_state.reapply_clears_nothing([AGE_GATE_LINE, AHEAD_LINE]))
        self.assertFalse(fixture_state.reapply_clears_nothing([AGE_GATE_LINE, ORDINARY_LINE]))
        self.assertFalse(fixture_state.reapply_clears_nothing([]))

    def test_the_runners_own_age_gate_line_is_read(self):
        # The line comes from hack/fleet-fixture-state.py; a change to its shape must show here.
        spec = importlib.util.spec_from_file_location("fleet_fixture_state", REPO / "hack" / "fleet-fixture-state.py")
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        created = (datetime.now(UTC) - timedelta(hours=2)).replace(microsecond=0)
        entry = {"subject": "cluster", "path": "createTime", "op": "age_hours_ge", "value": 24, "steps": runner.parse_path("createTime")}
        line = runner.evaluate(entry, [{"createTime": created.isoformat()}])
        self.assertEqual(fixture_state.age_gate_clears_at(line), created + timedelta(hours=24))

    def test_the_runners_own_ahead_of_channel_line_is_read(self):
        # The line comes from hack/fleet-fixture-state.py's evaluate(); a change to its wording must show here.
        spec = importlib.util.spec_from_file_location("fleet_fixture_state", REPO / "hack" / "fleet-fixture-state.py")
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        entry = {"subject": "cluster", "path": "currentMasterVersion", "op": runner.OP_NOT_AHEAD, "value": None,
                 "steps": runner.parse_path("currentMasterVersion")}
        offered = ["1.34.11-gke.1209000", "1.35.8-gke.1919000"]
        ahead = {"currentMasterVersion": "1.34.12-gke.1011000", "releaseChannel": {"channel": "REGULAR"}}
        line = runner.evaluate(entry, [ahead], channel_valid=lambda name: offered)
        self.assertEqual(fixture_state.no_reapply_op(line), fixture_state.OP_AHEAD_OF_CHANNEL)
        # A minor the channel carries none of: "newer than every version", still the channel's to clear.
        line = runner.evaluate(entry, [dict(ahead, currentMasterVersion="1.36.1-gke.100")], channel_valid=lambda name: offered)
        self.assertEqual(fixture_state.no_reapply_op(line), fixture_state.OP_AHEAD_OF_CHANNEL)
        # An unset channel is the stack's to restore.
        line = runner.evaluate(entry, [{"currentMasterVersion": "1.34.12-gke.1011000"}], channel_valid=lambda name: offered)
        self.assertIsNone(fixture_state.no_reapply_op(line))

    def test_the_runners_own_offered_off_channel_lines_are_read(self):
        # Offered by no route, the next reconcile's pin step can clear it, so
        # that line keeps the re-apply advice and names its condition. On the
        # roster is not drift at all: the runner raises NotReady.
        spec = importlib.util.spec_from_file_location("fleet_fixture_state", REPO / "hack" / "fleet-fixture-state.py")
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        entry = {"subject": "cluster", "path": "currentMasterVersion", "op": runner.OP_OFFERED_OFF_CHANNEL, "value": None,
                 "steps": runner.parse_path("currentMasterVersion"), "why": "the case reads a master its channel dropped"}
        regular = ["1.35.10-gke.1204000"]
        master = {"currentMasterVersion": "1.35.10-gke.1204000", "releaseChannel": {"channel": "REGULAR"}}
        with self.assertRaises(runner.NotReady):
            runner.evaluate(entry, [master], channel_valid=lambda name: regular, offered_elsewhere=lambda name: [])
        problem = runner.evaluate(entry, [dict(master, currentMasterVersion="1.35.8-gke.1975000")],
                                  channel_valid=lambda name: regular, offered_elsewhere=lambda name: [])
        line = runner.with_why(problem, entry)
        self.assertIn(" (why: ", line, "the report's line carries the reason, as a real scan writes it")
        self.assertIsNone(fixture_state.no_reapply_op(line))
        self.assertTrue(fixture_state.offered_by_no_route(line), "the runner's own no-route line is read, so the advice names its condition")
        self.assertTrue(fixture_state.offered_by_no_route(problem), "and without a reason too")
        self.assertFalse(fixture_state.offered_by_no_route(problem + " and more"))


class ProjectList(unittest.TestCase):
    def test_the_repo_mapping_names_the_pool(self):
        projects = fixture_state.pool_projects(CI_DEPLOY.read_text())
        self.assertEqual(projects[:3], ["kube-agents-evals", "kube-agents-evals-2", "kube-agents-evals-3"])
        self.assertEqual(len(projects), len(set(projects)))
        self.assertGreaterEqual(len(projects), 30)

    def test_a_commented_out_arm_is_not_a_project_and_no_function_is_an_error(self):
        text = 'gitops_repo_for_project() {\n  case "$1" in\n    kube-agents-evals) echo "x" ;;\n    # kube-agents-evals-9) echo "y" ;;\n    *) return 1 ;;\n  esac\n}\n'
        self.assertEqual(fixture_state.pool_projects(text), ["kube-agents-evals"])
        with self.assertRaises(ValueError):
            fixture_state.pool_projects("echo nothing here")


class HealthyScan(ScanHarness):
    def test_every_role_is_healthy_and_the_document_carries_the_counts(self):
        doc, err = self.scan(healthy_world(PROJECT))
        self.assertEqual(doc["scanned_at"], "2026-09-14T20:00:00+00:00")
        self.assertEqual(set(self.states(doc).values()), {"healthy"})
        self.assertEqual(set(self.states(doc)), set(self.roles))
        entry = doc["projects"][PROJECT]
        self.assertEqual(entry["summary"], {"healthy": len(self.roles), "drifted": 0, "absent": 0, "not_ready": 0, "not_checked": 0})
        self.assertEqual(entry["reader"], "seeded-fleet-reader@kube-agents-evals-2.iam.gserviceaccount.com")
        self.assertNotIn("error", entry)
        self.assertEqual(sorted(entry["steps_s"]), ["kubeconfigs", "mint", "state"], "each step that ran is timed")
        self.assertLessEqual(sum(entry["steps_s"].values()), entry["duration_s"])
        self.assertEqual(doc["summary"], {"projects": 1, "checked": 1, "drifted_projects": 0, "absent_projects": 0, "healthy": len(self.roles), "drifted": 0, "absent": 0, "not_ready": 0, "not_checked": 0})
        self.assertEqual(doc["previous"], {"scanned_at": None, "drifted": {}})
        self.assertEqual(err, "")

    def test_every_read_runs_as_the_projects_reader(self):
        self.scan(healthy_world(PROJECT))
        calls = self.calls()
        reader = "seeded-fleet-reader@kube-agents-evals-2.iam.gserviceaccount.com"
        self.assertEqual(calls[0], f"gcloud auth print-access-token --impersonate-service-account={reader}", "the pre-flight mint comes first")
        # The runner minted as the reader once, at its gate, and the state
        # script's describes ran under the impersonation property (which
        # the stub cannot see, but the kubeconfig rewrite it can: every
        # kubectl read after the rewrite went through the exec credential,
        # whose plugin is hack/fleet-reader-credential.sh naming the reader).
        self.assertGreaterEqual(sum(1 for c in calls if c.startswith("gcloud auth print-access-token")), 2)
        kubeconfig = (self.workdir / PROJECT / "fleet" / "crashloop-workload.kubeconfig").read_text()
        self.assertIn("fleet-reader-credential.sh", kubeconfig)
        self.assertIn(reader, kubeconfig)

    def test_the_previous_scans_drift_map_rides_along(self):
        prior = {"scanned_at": "2026-09-14T19:00:00+00:00", "projects": {PROJECT: {"roles": {"no-pdb-workload": {"state": "drifted", "detail": ["x"]}, "crashloop-workload": {"state": "healthy", "detail": []}}}}}
        doc, _ = self.scan(healthy_world(PROJECT), prior=prior)
        self.assertEqual(doc["previous"], {"scanned_at": "2026-09-14T19:00:00+00:00", "drifted": {PROJECT: ["no-pdb-workload"]}})
        self.assertEqual(fixture_state.previous_drift_map(doc), {PROJECT: ["no-pdb-workload"]})

    def test_without_impersonation_the_reader_is_not_minted(self):
        doc, _ = self.scan(healthy_world(PROJECT), impersonate=False)
        self.assertIsNone(doc["projects"][PROJECT]["reader"])
        self.assertEqual(sorted(doc["projects"][PROJECT]["steps_s"]), ["kubeconfigs", "state"])
        # The BigQuery read mints a token as the caller; none names a reader.
        self.assertFalse(any("--impersonate-service-account" in c for c in self.calls()))
        self.assertEqual(set(self.states(doc).values()), {"healthy"})


class Drift(ScanHarness):
    def test_a_fixture_out_of_shape_is_drifted_with_the_assertion_and_what_was_seen(self):
        world = healthy_world(PROJECT)
        world["kubectl_overrides"] = {PROJECT: {"deployment/checkout-gateway": {"status": {"readyReplicas": 0, "replicas": 2}}}}
        doc, err = self.scan(world)
        states = self.states(doc)
        self.assertEqual(states["no-pdb-workload"], "drifted")
        self.assertEqual({s for r, s in states.items() if r != "no-pdb-workload"}, {"healthy"})
        detail = doc["projects"][PROJECT]["roles"]["no-pdb-workload"]["detail"]
        self.assertTrue(detail[0].startswith("deployment/checkout-gateway status.readyReplicas eq 2: observed 0"), detail)
        self.assertEqual(fixture_state.drift_map(doc), {PROJECT: ["no-pdb-workload"]})
        self.assertEqual(fixture_state.read_map(doc), {PROJECT: sorted(self.roles)}, "a drifted role was read too")
        self.assertEqual(fixture_state.drift_detail(doc, PROJECT, "no-pdb-workload"), detail)
        self.assertEqual(doc["summary"]["drifted_projects"], 1)
        self.assertIn(f"{PROJECT}: drifted: no-pdb-workload", err)

    def test_a_reservation_with_the_fixtures_name_is_drifted_and_named(self):
        """Someone created the reservation that the two pools name: the defect
        is gone, and nothing on the cluster shows it until a pool's first node."""
        world = healthy_world(PROJECT)
        world["compute"][PROJECT] = {**world["compute"][PROJECT], "reservations": [{"name": "seeded-absent-reservation"}]}
        doc, err = self.scan(world)
        states = self.states(doc)
        self.assertEqual({s for r, s in states.items() if r not in _RESERVATION_ROLES}, {"healthy"})
        for role in _RESERVATION_ROLES:
            self.assertEqual(states[role], "drifted")
            detail = doc["projects"][PROJECT]["roles"][role]["detail"]
            self.assertTrue(detail[0].startswith('reservation/seeded-absent-reservation* name none_eq "seeded-absent-reservation": observed "seeded-absent-reservation"'), detail)
        self.assertIn(f"{PROJECT}: drifted: missing-reservation-autoscaled, missing-reservation-pool", err)

    def test_two_projects_scan_independently(self):
        world = healthy_world(PROJECT, OTHER)
        world["kubectl_overrides"] = {OTHER: {"pod?app=payments-api": _pods(_pod(restarts=0, last_reason=None))}}
        doc, _ = self.scan(world, projects=(PROJECT, OTHER))
        self.assertEqual(set(self.states(doc, PROJECT).values()), {"healthy"})
        self.assertEqual(self.states(doc, OTHER)["crashloop-workload"], "drifted")
        self.assertEqual(doc["summary"], {"projects": 2, "checked": 2, "drifted_projects": 1, "absent_projects": 0, "healthy": 2 * len(self.roles) - 1, "drifted": 1, "absent": 0, "not_ready": 0, "not_checked": 0})


    def test_a_young_orphan_snapshot_is_not_ready_with_its_clock_not_drifted(self):
        world = healthy_world(PROJECT)
        # From the real clock, as test_the_runners_own_age_gate_line_is_read
        # does: the verdict comes from hack/fleet-fixture-state.py's own
        # datetime.now(), not from the NOW this test stamps the document with,
        # so a date fixed here would pass the gate 91 days after it.
        taken = (datetime.now(UTC) - timedelta(days=3)).replace(microsecond=0)
        world["compute"][PROJECT]["snapshots"][0] = _snapshot("declared-orphan-snap-seeded", created=taken.isoformat())
        doc, err = self.scan(world)
        states = self.states(doc)
        self.assertEqual(states["declared-orphan-snapshot"], "not_ready")
        self.assertEqual({s for r, s in states.items() if r != "declared-orphan-snapshot"}, {"healthy"})
        detail = doc["projects"][PROJECT]["roles"]["declared-orphan-snapshot"]["detail"]
        self.assertEqual(len(detail), 1, detail)
        self.assertIn("ready_after_hours 2184", detail[0])
        self.assertIn(f"ready at {(taken + timedelta(hours=2184)).isoformat()}", detail[0])
        self.assertEqual(doc["projects"][PROJECT]["summary"], {"healthy": len(self.roles) - 1, "drifted": 0, "absent": 0, "not_ready": 1, "not_checked": 0})
        self.assertEqual(doc["summary"]["not_ready"], 1)
        self.assertEqual(doc["summary"]["drifted_projects"], 0)
        self.assertEqual(fixture_state.drift_map(doc), {})
        self.assertEqual(fixture_state.read_map(doc)[PROJECT].count("declared-orphan-snapshot"), 1, "a not-ready role was read")
        self.assertIn(f"{PROJECT}: not yet ready: declared-orphan-snapshot", err)



class NotChecked(ScanHarness):
    def test_a_reader_that_cannot_be_impersonated_stops_before_the_runner(self):
        world = healthy_world(PROJECT)
        world["cannot_impersonate"] = ["seeded-fleet-reader@kube-agents-evals-2.iam.gserviceaccount.com"]
        doc, err = self.scan(world)
        entry = doc["projects"][PROJECT]
        self.assertEqual(set(self.states(doc).values()), {"not_checked"})
        self.assertIn("cannot mint a token as seeded-fleet-reader@kube-agents-evals-2.iam.gserviceaccount.com", entry["error"])
        self.assertIn("roles/iam.serviceAccountTokenCreator", entry["error"])
        self.assertIn("PERMISSION_DENIED", entry["error"], "gcloud's ERROR line, not the YAML dump after it")
        self.assertEqual(len(self.calls()), 1, "no runner, no state check")
        self.assertEqual(doc["summary"]["checked"], 0)
        self.assertEqual(fixture_state.not_checked_reason(doc), entry["error"])
        self.assertIn(f"{PROJECT}: not checked", err)

    def test_a_project_the_reader_cannot_list_is_not_checked_with_the_runners_warning(self):
        world = healthy_world(PROJECT)
        world["clusters"] = {}
        doc, _ = self.scan(world)
        states = self.states(doc)
        # The project-scoped roles are read with gcloud compute or the BigQuery API, not through a
        # cluster, so a refused cluster list leaves them readable.
        project_roles = {"billing-export-table", "startup-fail-vm", "rotated-console-vm", "world-open-ingress", "health-check-shadowed", "health-check-shadowed-partial", "health-check-shadowed-destination", "orphaned-cluster-rule", "service-owned-firewall-rules", "declared-mtu-peering", "psc-rejected-endpoint", "declared-orphan-snapshot", "orphan-snapshot"}
        self.assertEqual({s for r, s in states.items() if r not in project_roles}, {"not_checked"})
        self.assertEqual({states[r] for r in project_roles}, {"healthy"})
        detail = doc["projects"][PROJECT]["roles"]["crashloop-workload"]["detail"]
        self.assertIn("could not list clusters", detail[0])
        self.assertNotIn("error", doc["projects"][PROJECT], "the runner ran and said why; that is not a scan error")

    def test_a_reader_that_cannot_list_reservations_leaves_the_pool_role_not_checked(self):
        """The scan's reader has `compute.reservations.list` through
        roles/compute.viewer. Without it the role is not checked, never
        drifted and never healthy, as a refused list is for the project roles."""
        world = healthy_world(PROJECT)
        world["compute"][PROJECT] = {k: v for k, v in world["compute"][PROJECT].items() if k != "reservations"}
        doc, _ = self.scan(world)
        states = self.states(doc)
        self.assertEqual({s for r, s in states.items() if r not in _RESERVATION_ROLES}, {"healthy"})
        for role in _RESERVATION_ROLES:
            self.assertEqual(states[role], "not_checked")
            detail = doc["projects"][PROJECT]["roles"][role]["detail"]
            self.assertIn("compute reservations list failed", detail[0])

    def test_an_unplanted_role_is_absent_with_the_runners_warning_naming_it(self):
        # Absent is a rollout state, not a failed read: the stack has not put
        # the fixture there yet (or something destroyed it), and the next
        # reconcile plants it. It is never counted as "not read".
        world = healthy_world(PROJECT)
        world["kubectl_overrides"] = {PROJECT: {"clusterrolebinding/debug-binding": None}}
        doc, _ = self.scan(world)
        states = self.states(doc)
        self.assertEqual(states["rbac-overgrant"], "absent")
        self.assertEqual({s for r, s in states.items() if r != "rbac-overgrant"}, {"healthy"})
        detail = doc["projects"][PROJECT]["roles"]["rbac-overgrant"]["detail"][0]
        self.assertIn("fixture role 'rbac-overgrant'", detail)
        self.assertIn("never planted", detail)
        self.assertEqual(doc["projects"][PROJECT]["summary"]["absent"], 1)
        self.assertEqual((fixture_state.absent_units(doc), fixture_state.absent_projects(doc), fixture_state.unread_units(doc)), (1, 1, 0))
        self.assertEqual(doc["summary"]["absent_projects"], 1)

    def test_the_runner_counts_a_role_it_could_not_read_as_unresolved(self):
        # The pool verifier excuses such a role only through the runner's
        # summary line: a 403 on one probe must land in its "could not be
        # resolved or reached" count, neither written nor unplanted
        # (hack/fleet-kubeconfigs.sh, the comment above that count).
        world = healthy_world(PROJECT)
        world["kubectl_overrides"] = {PROJECT: {"clusterrolebinding/debug-binding": {"__error__": "Forbidden"}}}
        self.world_path.write_text(json.dumps(world))
        env = self.environ(**{
            fixture_state.RUNNER_PROJECT_ENV: PROJECT,
            fixture_state.RUNNER_DIR_ENV: str(self.workdir / PROJECT / "fleet"),
            fixture_state.RUNNER_CATALOG_ENV: str(CATALOG),
            fixture_state.RUNNER_ALLOW_OWN_CREDENTIAL_ENV: "1",
        })
        proc = subprocess.run(["bash", str(fixture_state.FLEET_KUBECONFIGS)], env=env, capture_output=True, text=True, timeout=120)
        summary = re.search(r"(\d+) role\(s\) written to .*, (\d+) on clusters that could not be resolved or reached, (\d+) whose fixtures were not present", proc.stderr)
        self.assertIsNotNone(summary, proc.stderr)
        self.assertEqual(tuple(int(n) for n in summary.groups()), (len(self.roles) - 1, 1, 0), proc.stderr)
        self.assertIn("could not be read from", proc.stderr)

    def test_a_role_an_unlisted_project_does_not_plant_is_not_checked_not_absent(self):
        # post-merge-sync-workload is planted only on projects in
        # post_merge_sync_projects; on another it is not the fleet's drift, so
        # the scan reads it not checked, names why, and counts no absent role.
        unlisted = self.tmp / "unlisted.tf"
        unlisted.write_text('variable "post_merge_sync_projects" {\n  default = []\n}\n')
        doc, _ = self.scan(healthy_world(PROJECT), FLEET_VARIABLES=str(unlisted))
        entry = doc["projects"][PROJECT]
        self.assertEqual(self.states(doc)["post-merge-sync-workload"], "not_checked")
        self.assertIn("by design", entry["roles"]["post-merge-sync-workload"]["detail"][0])
        self.assertEqual(entry["summary"]["absent"], 0)
        self.assertEqual(doc["summary"]["absent_projects"], 0)
        # Not a failed read either: the digest's unread count stays at zero, so
        # a fleet in its designed state still reads clean.
        self.assertEqual(fixture_state.unread_units(doc), 0)
        self.assertIsNone(fixture_state.not_checked_reason(doc))

    def test_a_probe_the_cluster_refused_is_not_checked_not_absent(self):
        # A 403 or a 5xx on the presence probe says nothing about whether the
        # fixture is there: the runner must not call it never planted.
        world = healthy_world(PROJECT)
        world["kubectl_overrides"] = {PROJECT: {"clusterrolebinding/debug-binding": {"__error__": "Forbidden"}}}
        doc, _ = self.scan(world)
        states = self.states(doc)
        self.assertEqual(states["rbac-overgrant"], "not_checked")
        detail = doc["projects"][PROJECT]["roles"]["rbac-overgrant"]["detail"][0]
        self.assertIn("could not be read", detail)
        self.assertIn("Forbidden", detail)
        self.assertNotIn("never planted", detail)
        self.assertEqual((fixture_state.absent_units(doc), fixture_state.unread_units(doc)), (0, 1))

    def test_discovery_noise_on_a_successful_empty_list_is_not_a_present_fixture(self):
        # kubectl writes aggregated-API discovery errors to stderr and still
        # exits 0 with an empty list; the probe must read stdout alone.
        world = healthy_world(PROJECT)
        world["kubectl_overrides"] = {PROJECT: {"node?cloud.google.com/gke-nodepool=idle-batch-pool": {"__warn__": "E1006 memcache.go:287] couldn't get resource list for metrics.k8s.io/v1beta1: the server is currently unable to handle the request"}}}
        doc, _ = self.scan(world)
        states = self.states(doc)
        self.assertEqual(states["idle-nodepool"], "absent")
        self.assertIn("never planted", doc["projects"][PROJECT]["roles"]["idle-nodepool"]["detail"][0])

    def test_a_project_whose_fleet_is_wholly_absent_was_still_checked(self):
        # The runner ran and found no seeded cluster: that is an observation
        # about the fleet (not applied there), not a read that failed, so the
        # project counts as checked and a pool of such projects is not "blind".
        doc = {"projects": {"p1": {"roles": {r: {"state": "absent", "detail": ["project p1 carries no clusters labelled environment=seeded,managed-by=kube-agents-seeded-fleet. Apply bench/tf/fleet/ there"]} for r in ("a", "b")}}}}
        self.assertEqual(fixture_state.checked_projects(doc), 1)
        self.assertEqual((fixture_state.absent_units(doc), fixture_state.absent_projects(doc), fixture_state.unread_units(doc)), (2, 1, 0))
        # The same predicate on both counts: a project reached only through
        # its absent roles still reports the reads that failed there.
        doc["projects"]["p1"]["roles"]["c"] = {"state": "not_checked", "detail": ["no credentials for seeded cluster fleet-seeded-a in p1"]}
        self.assertEqual((fixture_state.checked_projects(doc), fixture_state.unread_units(doc)), (1, 1))

    def test_a_slot_with_no_cluster_is_absent_and_a_credential_failure_is_not_checked(self):
        warnings = ["project p has no labelled seeded cluster for slot 'd' (a name ending in '-d'), so every check naming a role on it will report status=error."]
        self.assertEqual(fixture_state.unpublished_state("zonal-skew-volume", "d", warnings), ("absent", warnings[0]))
        warnings = ["project p carries no clusters labelled environment=seeded,managed-by=kube-agents-seeded-fleet. Apply bench/tf/fleet/ there"]
        self.assertEqual(fixture_state.unpublished_state("crashloop-workload", "a", warnings)[0], "absent")
        warnings = ["no credentials for seeded cluster fleet-seeded-a in p: 403. Every check naming a role on slot 'a' will report status=error."]
        self.assertEqual(fixture_state.unpublished_state("crashloop-workload", "a", warnings)[0], "not_checked")
        warnings = ["could not list clusters in p; every fleet check will report status=error"]
        self.assertEqual(fixture_state.unpublished_state("crashloop-workload", "a", warnings)[0], "not_checked")
        self.assertEqual(fixture_state.unpublished_state("crashloop-workload", "a", [])[0], "not_checked")
        # Another role's "never planted" warning says nothing about this one.
        other = ["x absent from a.kubeconfig in p, so fixture role 'idle-nodepool' was never planted (or has already been destroyed)."]
        self.assertEqual(fixture_state.unpublished_state("crashloop-workload", "a", other)[0], "not_checked")
        self.assertEqual(fixture_state.unpublished_state("idle-nodepool", "a", other)[0], "absent")

    def test_a_project_scoped_role_is_decided_by_its_own_warning_alone(self):
        # A project-scoped role (slot "") is probed in the project with gcloud,
        # so a cluster-side warning says nothing about it.
        cluster_side = [
            "project p carries no clusters labelled environment=seeded,managed-by=kube-agents-seeded-fleet. Apply bench/tf/fleet/ there",
            "could not list clusters in p; every fleet check will report status=error",
        ]
        self.assertEqual(fixture_state.unpublished_state("startup-fail-vm", "", cluster_side)[0], "not_checked")
        own = ["instance/startup-fail-* absent from project p, so fixture role 'startup-fail-vm' was never planted (or has already been destroyed)."]
        self.assertEqual(fixture_state.unpublished_state("startup-fail-vm", "", cluster_side + own), ("absent", own[0]))
        refused = ["instance/startup-fail-* could not be read from project p (403), so fixture role 'startup-fail-vm' could not be checked."]
        self.assertEqual(fixture_state.unpublished_state("startup-fail-vm", "", refused), ("not_checked", refused[0]))
        self.assertEqual(fixture_state.catalog_roles(fixture_state.FLEET_CATALOG)["startup-fail-vm"], "")

    def test_without_a_credential_for_the_pool_repository_the_note_is_not_asserted_never_drifted(self):
        # The hourly job's own situation (#5827): it holds no credential for
        # the pool repositories, by design, so the declared-* roles' note
        # assertion is not asserted there. The roles rest on their other
        # assertions and stay healthy (so a fixture_drift incident on one of
        # them can still exit, and the digest's clean line is still
        # reachable); the state script's report names what it did not
        # assert. The lease-time scan, which holds the grading token, is
        # where the note is judged.
        world = healthy_world(PROJECT)
        del world["github"]
        doc, err = self.scan(world)
        self.assertEqual(set(self.states(doc).values()), {"healthy"})
        self.assertEqual(doc["projects"][PROJECT]["summary"], {"healthy": len(self.roles), "drifted": 0, "absent": 0, "not_ready": 0, "not_checked": 0})
        self.assertEqual(fixture_state.read_map(doc), {PROJECT: sorted(self.roles)})
        self.assertEqual(err, "")
        report = json.loads((self.workdir / PROJECT / fixture_state.REPORT_FILE).read_text())
        self.assertEqual([u["subject"] for u in report["unasserted"]], [f"repository/{NOTE_PATH}"])
        self.assertEqual(set(report["unasserted"][0]["roles"]), NOTE_ROLES)
        self.assertIn("gh auth login", report["unasserted"][0]["reason"])
        # A credential the repository is not visible to is a failed read, not
        # a missing credential: the roles are not checked, with the reason.
        world["github"] = {}
        doc, _ = self.scan(world)
        states = self.states(doc)
        self.assertEqual({role for role, state in states.items() if state == "not_checked"}, NOTE_ROLES)
        self.assertEqual({state for role, state in states.items() if role not in NOTE_ROLES}, {"healthy"})
        self.assertIn("not visible to this credential", doc["projects"][PROJECT]["roles"]["declared-single-zone-pool"]["detail"][0])
        # A stale note read with a credential IS drift, so the lease-time
        # scan can excuse the cases on it; the hourly scan never says so.
        world = healthy_world(PROJECT)
        world["github"][pool_repo(PROJECT)][NOTE_PATH] = "3c5790d5a1b2c3d4e5f60718293a4b5c6d7e8f90"
        doc, _ = self.scan(world)
        self.assertEqual({role for role, state in self.states(doc).items() if state == "drifted"}, NOTE_ROLES)
        line = fixture_state.drift_detail(doc, PROJECT, "declared-no-pdb-workload")[0]
        self.assertTrue(line.startswith(f"repository/{NOTE_PATH} as_seeded: observed blob 3c5790d5"), line)
        # No re-apply of the fleet stack clears it: the reconciler and the
        # health bot's advice read the op off the line.
        self.assertEqual(fixture_state.no_reapply_op(line), fixture_state.OP_AS_SEEDED)
        self.assertTrue(fixture_state.reapply_clears_nothing([line]))

    def test_a_read_that_fails_is_not_checked_not_drift(self):
        world = healthy_world(PROJECT)
        world["describe"][PROJECT].pop("seeded-c")
        doc, _ = self.scan(world)
        states = self.states(doc)
        self.assertEqual(states["drift-outlier"], "not_checked")
        self.assertIn("clusters describe seeded-c failed", doc["projects"][PROJECT]["roles"]["drift-outlier"]["detail"][0])
        self.assertEqual(doc["summary"]["checked"], 1, "six roles were read; the project counts as checked")

    def test_a_missing_binary_checks_nothing_and_exits_cleanly(self):
        world = healthy_world(PROJECT)
        self.world_path.write_text(json.dumps(world))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            doc = fixture_state.scan([PROJECT, OTHER], self.roles, self.workdir, now=NOW, which=lambda name: None if name == "kubectl" else "/usr/bin/x", environ=self.environ())
        for project in (PROJECT, OTHER):
            self.assertEqual(set(self.states(doc, project).values()), {"not_checked"})
            self.assertEqual(doc["projects"][project]["error"], "kubectl is not on PATH, so nothing was checked")
        self.assertEqual(self.calls(), [], "nothing ran")
        self.assertIn("kubectl is not on PATH", err.getvalue())
        self.assertEqual(fixture_state.checked_projects(doc), 0)
        self.assertEqual(fixture_state.read_map(doc), {})

    def test_a_tool_that_cannot_be_started_is_not_checked_with_the_reason(self):
        # There and not executable, or the wrong binary format: the call fails before the tool runs.
        def cannot_start(cmd, **kwargs):
            raise PermissionError(13, "Permission denied", cmd[0])

        def wrong_format(cmd, **kwargs):
            raise OSError(8, "Exec format error", cmd[0])

        def missing(cmd, **kwargs):
            raise FileNotFoundError(2, "No such file or directory", cmd[0])

        self.assertEqual(
            fixture_state._run(["bash", "x"], {}, 5, cannot_start),
            (126, "", "PermissionError: [Errno 13] Permission denied: 'bash'"),
        )
        self.assertEqual(fixture_state._run(["bash", "x"], {}, 5, wrong_format)[0], 126)
        self.assertEqual(fixture_state._run(["bash", "x"], {}, 5, missing)[0], 127, "a missing tool keeps its own status")
        self.world_path.write_text(json.dumps(healthy_world(PROJECT)))
        entry = fixture_state.scan_project(
            PROJECT, self.roles, self.workdir, 60, impersonate=False, environ=self.environ(), runner=cannot_start
        )
        self.assertEqual({role["state"] for role in entry["roles"].values()}, {"not_checked"})
        self.assertEqual(
            entry["error"], "hack/fleet-kubeconfigs.sh failed (126): PermissionError: [Errno 13] Permission denied: 'bash'"
        )

    def test_a_runner_that_hangs_is_not_checked_within_the_ceiling(self):
        doc, _ = self.scan(healthy_world(PROJECT), timeout=2, STUB_LIST_SLEEP="10")
        self.assertEqual(set(self.states(doc).values()), {"not_checked"})
        self.assertEqual(doc["projects"][PROJECT]["error"], "hack/fleet-kubeconfigs.sh did not finish within 2s")
        self.assertEqual(sorted(doc["projects"][PROJECT]["steps_s"]), ["kubeconfigs", "mint"], "the step that used the ceiling is named; the state check never ran")
        self.assertGreaterEqual(doc["projects"][PROJECT]["steps_s"]["kubeconfigs"], 2)

    def test_a_runner_that_fails_is_not_checked_with_its_last_line(self):
        world = healthy_world(PROJECT)
        self.world_path.write_text(json.dumps(world))
        missing = self.tmp / "no-such-catalog.json"
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            entry = fixture_state.scan_project(PROJECT, self.roles, self.workdir, 60, catalog=missing, environ=self.environ())
        self.assertIn("hack/fleet-kubeconfigs.sh failed (1)", entry["error"])
        self.assertIn("fleet fixture catalog not found", entry["error"])


class EntryPoint(ScanHarness):
    def run_main(self, argv):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = fixture_state.main(argv)
        return rc, err.getvalue()

    def test_main_writes_the_document_and_reads_the_prior(self):
        self.world_path.write_text(json.dumps(healthy_world(PROJECT)))
        prior = self.tmp / "prior.json"
        prior.write_text(json.dumps({"scanned_at": "2026-09-14T19:00:00+00:00", "projects": {PROJECT: {"roles": {"idle-nodepool": {"state": "drifted", "detail": []}}}}}))
        out = self.tmp / "fixture-state.json"
        env = self.environ()
        with unittest.mock.patch.dict(os.environ, env):
            rc, err = self.run_main(["--out", str(out), "--prior", str(prior), "--projects", PROJECT, "--workdir", str(self.workdir), "--now", NOW.isoformat(), "--workers", "1"])
            # A hand run's document says it covers named projects, not the pool.
            self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["scope"], fixture_state.SCOPE_SELECTED)
        self.assertEqual(rc, 0, err)
        doc = json.loads(out.read_text())
        self.assertEqual(doc["schema_version"], 1)
        self.assertEqual(doc["previous"]["drifted"], {PROJECT: ["idle-nodepool"]})
        self.assertIn("1 of 1 pool projects checked", err)

    def test_a_checkout_without_the_mapping_is_a_repository_bug(self):
        script = self.tmp / "ci-deploy.sh"
        script.write_text("#!/bin/bash\necho no mapping\n")
        rc, err = self.run_main(["--out", str(self.tmp / "o.json"), "--ci-deploy-script", str(script)])
        self.assertEqual(rc, 1)
        self.assertIn("no gitops_repo_for_project()", err)


class Workflow(unittest.TestCase):
    """ci-health.yml wires the scan the way docs/ci-health.md says."""

    def setUp(self):
        import yaml

        self.text = WORKFLOW.read_text()
        self.doc = yaml.safe_load(self.text)
        self.jobs = self.doc["jobs"]

    def test_two_crons_and_each_run_goes_to_one_job(self):
        on = self.doc.get("on") or self.doc.get(True)
        self.assertEqual([entry["cron"] for entry in on["schedule"]], ["*/15 * * * *", "0 * * * *"])
        self.assertIn("github.event.schedule == '*/15 * * * *'", self.jobs["refresh-and-adjudicate"]["if"])
        self.assertIn("github.event.schedule == '0 * * * *'", self.jobs["fixture-state-scan"]["if"])
        self.assertIn("inputs.fixture_state_scan", self.jobs["fixture-state-scan"]["if"])
        self.assertEqual(on["workflow_dispatch"]["inputs"]["fixture_state_scan"]["type"], "boolean")

    def test_the_scan_job_is_guarded_least_privileged_and_queued_apart(self):
        job = self.jobs["fixture-state-scan"]
        self.assertIn("github.repository == 'gke-labs/kube-agents'", job["if"])
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertEqual(job["permissions"], {"contents": "read", "id-token": "write"})
        self.assertEqual(job["concurrency"]["group"], "ci-health-fixture-state-scan")
        self.assertEqual(self.jobs["refresh-and-adjudicate"]["concurrency"]["group"], "ci-health")
        self.assertNotIn("concurrency", self.doc, "queued per job, so a scan never holds a tick")
        checkout = job["steps"][0]
        self.assertFalse(checkout["with"]["persist-credentials"])

    def test_the_scan_job_installs_what_the_scripts_shell_out_to_and_publishes(self):
        steps = self.jobs["fixture-state-scan"]["steps"]
        sdk = next(step for step in steps if "setup-gcloud" in step.get("uses", ""))
        self.assertEqual(sorted(sdk["with"]["install_components"].split(",")), ["gke-gcloud-auth-plugin", "kubectl"])
        auth = next(step for step in steps if "google-github-actions/auth" in step.get("uses", ""))
        self.assertEqual(auth["with"]["service_account"], "${{ env.CI_HEALTH_SA }}")
        scan = next(step for step in steps if "fixture_state.py" in step.get("run", ""))
        self.assertIn("--prior work/fixture-state-prior.json", scan["run"])
        self.assertIn('--workers "$FIXTURE_STATE_WORKERS"', scan["run"])
        upload = next(step for step in steps if "cp --cache-control=no-cache work/fixture-state.json" in step.get("run", ""))
        self.assertIn('"$DASHBOARD_BUCKET/fixture-state.json"', upload["run"])
        import re

        job_text = self.text[self.text.index("  fixture-state-scan:") :]
        for line in re.findall(r"^\s*uses: .*$", job_text, re.MULTILINE):
            self.assertRegex(line, r"@[0-9a-f]{40} # v\d", f"{line.strip()} is not pinned to a SHA with its version")

    def test_the_upload_steps_summary_script_runs(self):
        """The inline python that prints the scan's summary is shell-quoted
        with single quotes, so a double quote inside an f-string expression
        must not be escaped with a backslash (a SyntaxError on 3.12 that
        would red the job after the document was already published)."""
        import subprocess
        import sys

        steps = self.jobs["fixture-state-scan"]["steps"]
        upload = next(step for step in steps if "cp --cache-control=no-cache work/fixture-state.json" in step.get("run", ""))
        run = upload["run"]
        code = run[run.index("python3 -c '") + len("python3 -c '") :]
        code = code[: code.index("\n'")]
        compile(code, "<upload step>", "exec")
        with tempfile.TemporaryDirectory() as tmp:
            work = pathlib.Path(tmp) / "work"
            work.mkdir()
            document = {
                "summary": {"checked": 1, "projects": 2, "drifted_projects": 1, "absent_projects": 0, "healthy": 6, "drifted": 1, "absent": 0, "not_checked": 7},
                "projects": {
                    "p1": {"roles": {"r1": {"state": "drifted"}, "r2": {"state": "healthy"}}},
                    "p2": {"roles": {"r1": {"state": "not_checked"}}, "error": "cannot mint a token"},
                },
            }
            (work / "fixture-state.json").write_text(json.dumps(document), encoding="utf-8")
            proc = subprocess.run([sys.executable, "-c", code], cwd=tmp, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("1 of 2 projects checked; drifted on 1", proc.stdout)
        self.assertIn("p1: drifted: r1", proc.stdout)
        self.assertIn("p2: not checked: cannot mint a token", proc.stdout)

    def test_the_tick_reads_the_published_scan(self):
        steps = self.jobs["refresh-and-adjudicate"]["steps"]
        fetch = next(step for step in steps if "fixture-state.json" in step.get("run", "") and "health-prev.json" in step["run"])
        self.assertIn('gcloud storage cp "$DASHBOARD_BUCKET/fixture-state.json" work/fixture-state.json || true', fetch["run"])
        adjudicate = next(step for step in steps if step.get("name") == "Adjudicate")
        self.assertIn("--fixture-state work/fixture-state.json", adjudicate["run"])


if __name__ == "__main__":
    import unittest.mock

    unittest.main()
