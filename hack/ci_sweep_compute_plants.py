#!/usr/bin/env python3
"""Sweep leftover GKE clusters, Compute instances, load-balancing objects, security policies, routers, network peerings, networks, subnets, addresses and alert policies planted by killed bench runs.

A bench stack that plants project-level Compute resources (such as
prebuilt subnet exhaustion stacks) creates a VPC network, subnet,
and internal addresses. A run killed hard between `tofu apply` and
`tofu destroy` (e.g. deadline, node loss, SIGKILL) leaves those project-level
resources behind.

Why nothing in-job reaches them:
- `hack/ci-teardown.sh` reaches the host cluster alone (Helm uninstall, CRD
  deletes, label sweeps of in-cluster resources, and the host's node pools
  through hack/ci_sweep_bench_plants.sh).
- `reap_orphans` in `bench/tf/modules/cluster/gke/main.tf` only lists and
  reaps GKE clusters with `resourceLabels.managed-by=kube-agents-bench`; it
  does not run for stacks that create no cluster.
- The Boskos janitor is disabled for the pool (`docs/ci-pool-projects.md`).

Leftover VPCs and subnets count against project quotas and cause subsequent
networking audit evaluations (SOP 2.1) to file false positive critical
`subnet-ip-exhaustion` findings.

This script sweeps Compute addresses, subnets, and networks whose
`description` starts with `kube-agents-bench plant`, and ahead of them the
kinds a PSC or cluster fixture plants (bench/README.md fixture rule 8):
GKE clusters labelled `managed-by=kube-agents-bench`, and forwarding
rules, service attachments, backend services and health checks that carry
the description prefix (a forwarding rule may carry the label instead;
it takes both). In `--project` mode, it
acquires the named project from Boskos out of `free` into `cleaning` and refuses
if it is leased, busy, or not registered there, ensuring active evaluation runs are not swept. Gating is
rooted on the VPC network: plant networks older than `max_age_hours` (default: 4 hours,
with unparseable or missing timestamps treated as old) are selected along with their
child plant subnets and internal addresses, while plant subnets and addresses attached
to non-plant networks (or orphaned) are gated on their own creation timestamp.

Four more kinds are swept so that a stack which plants one can be applied: a
VM, a Cloud Router (its NAT goes with it), a security policy and a network
peering. A VM and a router go with their plant network, and a security policy
with the plant backend service that names it, each by its mark. A VM is
matched on the description alone, never the label: a bench cluster's node VMs
carry the label, and they go with their cluster. A peering takes no mark: the
peerings listed on a selected plant network go before it, and so does the
half another network of the project holds towards it.

Deletion order: a kind goes before whatever it holds, as each step says.
Neighbouring steps that hold nothing of each other (1 to 3, 7 to 9, 11 and
12) run in the order below, which nothing requires:
1. Clusters (`--async`: a synchronous delete takes minutes; their firewall
   rules and secondary ranges hold the network, so a network whose cluster
   is still deleting fails this run and clears the next).
2. Instances (a VM holds its subnet).
3. Consumer forwarding rules (a PSC endpoint holds its service attachment).
4. Service attachments (hold the producer forwarding rule).
5. Producer forwarding rules (hold the backend service).
6. Backend services (hold their health checks and their security policy).
7. Security policies.
8. Health checks.
9. Routers (hold the network, and a NAT's reserved addresses).
10. Addresses (releasing in-use IP reservations on the subnet).
11. Subnets (removing the subnet from the VPC).
12. Peerings (a peered network is refused its delete).
13. Networks (deleting the empty VPC).

A refused list of one of the kinds in steps 1 to 9 is recorded as that
kind's failure and the sweep goes on, so a project whose sweeper role lags
the code still gets the rest of its sweep before the run fails it. Not
swept, so named here: a forwarding rule's target proxy and URL map (no
stack plants one; its backend service then stays), four kinds the vendor's
VPC page lists among those that reference a network (a firewall rule, a
custom static route, a Cloud VPN gateway and a Serverless VPC Access
connector: no stack plants one on a plant network, and a network one
references would stay; the cluster module's IAP rule sits on the default
network), the Service
LoadBalancer objects a killed cluster leaves (`k8s-fw-*`, no mark), and a
deleted cluster's node service account and bindings, which the sweeper
role cannot touch; the sweep prints and returns the account's name.

Cloud Monitoring alert policies come last and depend on nothing. A stack that
plants one (bench/tf/prebuilt/monitoring-alert-policy) labels it
`managed-by=kube-agents-bench`, the label the per-run clusters carry; the
sweep deletes a labelled policy older than `max_age_hours` by its creation
time. A leftover is disabled and names no channel, so it costs clutter in a
shared project, never a page (gke-labs/kube-agents#3797).
"""

import argparse
from datetime import datetime, timezone
import json
import math
import os
import pathlib
import re
import signal
import subprocess
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import boskos_pool  # noqa: E402

# Fixed description prefix set by bench plant stacks (e.g.
# bench/tf/prebuilt/subnet-range-exhaustion/main.tf) so leftovers from killed runs
# can be safely identified and swept.
PLANT_DESCRIPTION_PREFIX = "kube-agents-bench plant"
# The label the bench's per-run clusters and the alert-policy stack set
# (bench/tf/prebuilt/monitoring-alert-policy/main.tf, user_labels), and the
# JSON key `gcloud monitoring policies list` carries it under.
PLANT_LABEL_KEY = "managed-by"
PLANT_LABEL_VALUE = "kube-agents-bench"
ALERT_POLICY_LABELS_FIELD = "userLabels"
# An alert policy's creation time sits under creationRecord.mutateTime.
ALERT_POLICY_CREATED_FIELD = "creationRecord"
ALERT_POLICY_CREATED_TIME_FIELD = "mutateTime"
# The entry a refused list leaves in a kind's failed list, in place of a name.
LIST_FAILURE_NAME = "list"
ALERT_POLICY_LIST_FAILURE_NAME = LIST_FAILURE_NAME
# The kinds, by their key in the deleted and failed dicts and the report.
# KIND_SUMMARY below holds them in delete order.
KIND_CLUSTERS = "clusters"
KIND_INSTANCES = "instances"
KIND_FORWARDING_RULES = "forwarding_rules"
KIND_SERVICE_ATTACHMENTS = "service_attachments"
KIND_BACKEND_SERVICES = "backend_services"
KIND_HEALTH_CHECKS = "health_checks"
KIND_SECURITY_POLICIES = "security_policies"
KIND_ROUTERS = "routers"
KIND_PEERINGS = "peerings"
KIND_ADDRESSES = "addresses"
KIND_SUBNETS = "subnets"
KIND_NETWORKS = "networks"
KIND_ALERT_POLICIES = "alert_policies"
# (key, the gcloud compute noun, the word the log lines use) for the kinds
# one generic list-and-delete handles; the rest have their own shapes.
COMPUTE_CHAIN_KINDS = (
    (KIND_FORWARDING_RULES, "forwarding-rules", "forwarding rule"),
    (KIND_SERVICE_ATTACHMENTS, "service-attachments", "service attachment"),
    (KIND_BACKEND_SERVICES, "backend-services", "backend service"),
    (KIND_HEALTH_CHECKS, "health-checks", "health check"),
)
# Three more kinds of that shape, each with its own parent rule in
# sweep_project: a VM, a security policy a backend service names, and a Cloud
# Router (its NAT goes with it).
INSTANCE_KIND = (KIND_INSTANCES, "instances", "instance")
SECURITY_POLICY_KIND = (KIND_SECURITY_POLICIES, "security-policies", "security policy")
ROUTER_KIND = (KIND_ROUTERS, "routers", "router")
# (key, the plural the summary lines print), in delete order.
KIND_SUMMARY = (
    (KIND_CLUSTERS, "cluster(s)"),
    (KIND_INSTANCES, "instance(s)"),
    (KIND_FORWARDING_RULES, "forwarding rule(s)"),
    (KIND_SERVICE_ATTACHMENTS, "service attachment(s)"),
    (KIND_BACKEND_SERVICES, "backend service(s)"),
    (KIND_SECURITY_POLICIES, "security policy(ies)"),
    (KIND_HEALTH_CHECKS, "health check(s)"),
    (KIND_ROUTERS, "router(s)"),
    (KIND_ADDRESSES, "address(es)"),
    (KIND_SUBNETS, "subnet(s)"),
    (KIND_PEERINGS, "peering(s)"),
    (KIND_NETWORKS, "network(s)"),
    (KIND_ALERT_POLICIES, "alert polic(y|ies)"),
)
KIND_KEYS = tuple(key for key, _ in KIND_SUMMARY)
RULE_KIND, ATTACHMENT_KIND, BACKEND_KIND, CHECK_KIND = COMPUTE_CHAIN_KINDS
# The key under which sweep_project returns the node service accounts of the
# clusters it deleted; not a count the report carries (see the docstring).
ORPHANED_ACCOUNTS_KEY = "orphaned_service_accounts"
# `gcloud container clusters list` JSON: the labels, the creation time, the
# location the delete needs, the status, and the default pool's account.
CLUSTER_LABELS_FIELD = "resourceLabels"
CLUSTER_CREATED_FIELD = "createTime"
CLUSTER_LOCATION_FIELD = "location"
CLUSTER_STATUS_FIELD = "status"
CLUSTER_NODE_CONFIG_FIELD = "nodeConfig"
CLUSTER_NODE_ACCOUNT_FIELD = "serviceAccount"
# A cluster whose delete is already in flight; a second delete is refused,
# and the next run no longer lists it.
CLUSTER_DELETING_STATUS = "STOPPING"
# The project's default compute account is not the cluster's own.
DEFAULT_NODE_ACCOUNT = "default"
# A forwarding rule whose target is a service attachment is a PSC consumer
# endpoint; every other plant rule is a producer rule.
SERVICE_ATTACHMENT_TARGET_MARK = "/serviceAttachments/"
# The field of a service attachment that names its producer forwarding rule,
# and the field of a backend service that lists its health checks.
SERVICE_ATTACHMENT_TARGET_FIELD = "targetService"
BACKEND_SERVICE_HEALTH_CHECKS_FIELD = "healthChecks"
# The field of a backend service that names its Cloud Armor security policy, the
# fields of an instance that hold its zone and list its network interfaces, the
# field of a network that lists its peerings, of a peering its peer network, and
# of a network interface its network.
BACKEND_SERVICE_SECURITY_POLICY_FIELD = "securityPolicy"
BACKEND_SERVICE_EDGE_SECURITY_POLICY_FIELD = "edgeSecurityPolicy"
BACKEND_SERVICE_POLICY_FIELDS = (
    BACKEND_SERVICE_SECURITY_POLICY_FIELD, BACKEND_SERVICE_EDGE_SECURITY_POLICY_FIELD)
INSTANCE_INTERFACE_SUBNETWORK_FIELD = "subnetwork"
INSTANCE_ZONE_FIELD = "zone"
INSTANCE_INTERFACES_FIELD = "networkInterfaces"
NETWORK_PEERINGS_FIELD = "peerings"
PEERING_NETWORK_FIELD = "network"
INSTANCE_INTERFACE_NETWORK_FIELD = "network"
# The name and the description every Compute object carries, and the region
# of a regional one.
COMPUTE_NAME_FIELD = "name"
COMPUTE_REGION_FIELD = "region"
COMPUTE_DESCRIPTION_FIELD = "description"
# The path a peering's peer ends with when the peer is a network of this
# project, once a slash stands before a partial URL; a network of the same
# name in another project does not match.
PROJECT_NETWORK_PATH_TEMPLATE = "/projects/{project}/global/networks/{name}"
# datetime.fromisoformat before Python 3.11 accepts at most six fractional
# digits; a Monitoring creationRecord.mutateTime carries up to nine.
FRACTIONAL_SECONDS_RE = re.compile(r"(\.\d{6})\d+")
DEFAULT_MAX_AGE_HOURS = 4.0
MIN_MAX_AGE_HOURS = 2.0
SECONDS_PER_HOUR = 3600.0

REPORT_FILE = "compute-sweep.json"
REPORT_SCHEMA_VERSION = 1
MODE_PROJECT = "project"
MODE_POOL = "pool"
EXIT_NAME_OK = "ok"
EXIT_NAME_FAILED = "failed"
EXIT_NAME_TERMINATED = "terminated"
EXIT_NAME_ERROR = "error"
ISO_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
ARTIFACTS_ENV = "ARTIFACTS"

BOSKOS_DEFAULT_SERVER = boskos_pool.DEFAULT_SERVER
BOSKOS_SWEEP_STATE = "cleaning"
DEFAULT_BOSKOS_OWNER = "ci-kube-agents-compute-sweep"
BOSKOS_STRANDED_AFTER = "5m"
TERMINATED_EXIT_CODE = boskos_pool.TERMINATED_EXIT_CODE
Terminated = boskos_pool.Terminated

CI_DEPLOY_SCRIPT = pathlib.Path(__file__).resolve().parent / "ci-deploy.sh"
MAPPING_FUNCTION = "gitops_repo_for_project"
MAPPING_LINE_RE = re.compile(r'^\s+([A-Za-z0-9-]+)\)\s+echo "([^"/]+/[^"]+)"\s+;;\s*$')
PROJECT_ID_PATTERN = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")


class SweepError(Exception):
    """A sweep operation failed for a project."""

    def __init__(self, message: str, deleted: dict | None = None):
        super().__init__(message)
        self.deleted = deleted or empty_kinds()


def empty_kinds() -> dict:
    """One empty list per kind, keyed as the report keys them."""
    return {key: [] for key in KIND_KEYS}


def parse_timestamp(ts_str: str | None) -> datetime | None:
    """Parse an RFC 3339 / ISO 8601 timestamp string from GCP."""
    if not ts_str or not isinstance(ts_str, str):
        return None
    try:
        # Handles Z and explicit timezone offsets (+00:00, -07:00)
        dt = datetime.fromisoformat(FRACTIONAL_SECONDS_RE.sub(r"\1", ts_str).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, TypeError):
        return None


def is_older_than(ts_str: str | None, max_age_hours: float, now: datetime | None = None) -> bool:
    """Check if the given GCP creationTimestamp is older than max_age_hours.

    An unreadable or missing creationTimestamp on a plant resource is treated
    as old so an unparseable timestamp does not leave leftover plant leaks
    unselected forever.
    """
    dt = parse_timestamp(ts_str)
    if dt is None:
        return True
    if now is None:
        now = datetime.now(timezone.utc)
    return (now - dt).total_seconds() >= max_age_hours * SECONDS_PER_HOUR


def matches_plant_description(description: str | None) -> bool:
    """True if description starts with the fixed bench plant prefix."""
    if not description or not isinstance(description, str):
        return False
    return description.strip().startswith(PLANT_DESCRIPTION_PREFIX)


def matches_plant_labels(labels: dict | None) -> bool:
    """True if the resource's user labels carry managed-by=kube-agents-bench."""
    if not isinstance(labels, dict):
        return False
    return labels.get(PLANT_LABEL_KEY) == PLANT_LABEL_VALUE


def alert_policy_created(policy: dict) -> str | None:
    """The policy's creation time (creationRecord.mutateTime), or None."""
    record = policy.get(ALERT_POLICY_CREATED_FIELD)
    if not isinstance(record, dict):
        return None
    value = record.get(ALERT_POLICY_CREATED_TIME_FIELD)
    return value if isinstance(value, str) else None


def resource_name(url_or_name: str | None) -> str:
    """Extract trailing resource name from a full GCP URL, URI, or name."""
    if not url_or_name or not isinstance(url_or_name, str):
        return ""
    return url_or_name.rstrip("/").split("/")[-1]


def resource_region(url_or_name: str | None) -> str:
    """Extract region name from a full GCP URL, URI, or resource path."""
    if not url_or_name or not isinstance(url_or_name, str):
        return ""
    parts = url_or_name.rstrip("/").split("/")
    if "regions" in parts:
        idx = parts.index("regions")
        if idx + 1 < len(parts):
            return parts[idx + 1]
    return ""


def pool_projects(ci_deploy_script=CI_DEPLOY_SCRIPT) -> set[str]:
    """Set of project IDs mapped in gitops_repo_for_project() in hack/ci-deploy.sh."""
    projects = set()
    try:
        text = pathlib.Path(ci_deploy_script).read_text(encoding="utf-8")
    except OSError as exc:
        raise SweepError("could not read %s: %s" % (ci_deploy_script, exc))
    in_func = False
    for line in text.splitlines():
        if not in_func:
            if MAPPING_FUNCTION in line and "()" in line:
                in_func = True
            continue
        if line.strip() == "}":
            break
        m = MAPPING_LINE_RE.match(line)
        if m:
            projects.add(m.group(1))
    if not projects:
        raise SweepError("no project mappings found in %s:%s()" % (ci_deploy_script, MAPPING_FUNCTION))
    return projects


def _list_json(cmd: list[str], what: str, project: str, runner=subprocess.run) -> list[dict]:
    """Run a gcloud list command and return its JSON array, or raise SweepError."""
    proc = runner(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        raise SweepError(f"could not list {what} in {project}: {err}")
    try:
        items = json.loads(proc.stdout or "[]")
    except ValueError as exc:
        raise SweepError(f"gcloud output for {what} in {project} is not JSON: {exc}")
    if not isinstance(items, list):
        raise SweepError(f"gcloud output for {what} in {project} is not a list")
    return items


def list_compute_resources(project: str, resource_type: str, runner=subprocess.run) -> list[dict]:
    """List Compute resources of a given type in a project as JSON dicts."""
    cmd = ["gcloud", "compute", *resource_type.split(), "list", f"--project={project}", "--format=json"]
    return _list_json(cmd, resource_type, project, runner=runner)


def list_alert_policies(project: str, runner=subprocess.run) -> list[dict]:
    """List a project's Cloud Monitoring alert policies as JSON dicts."""
    cmd = ["gcloud", "monitoring", "policies", "list", f"--project={project}", "--format=json"]
    return _list_json(cmd, "alert policies", project, runner=runner)


def list_clusters(project: str, runner=subprocess.run) -> list[dict]:
    """List a project's GKE clusters, every location, as JSON dicts."""
    cmd = ["gcloud", "container", "clusters", "list", f"--project={project}", "--format=json"]
    return _list_json(cmd, KIND_CLUSTERS, project, runner=runner)


def _list_or_record(kind: str, lister, failed: dict) -> list[dict]:
    """A refused list is that kind's failure, not the end of the project's sweep."""
    try:
        return lister()
    except SweepError as exc:
        print(f"  {exc}", file=sys.stderr)
        failed[kind].append((LIST_FAILURE_NAME, str(exc)))
        return []


def is_plant_object(item: dict) -> bool:
    """True for a Compute object that carries the description prefix or the label."""
    return matches_plant_description(item.get("description")) or matches_plant_labels(item.get("labels"))


def is_consumer_rule(rule: dict) -> bool:
    """True for a forwarding rule whose target is a service attachment (a PSC endpoint)."""
    target = rule.get("target")
    return isinstance(target, str) and SERVICE_ATTACHMENT_TARGET_MARK in target


def select_chain(
    items: list[dict],
    label: str,
    parent_of,
    selected_parents: set,
    plant_parents: set,
    max_age_hours: float,
    now: datetime,
) -> list[dict]:
    """The plant objects among items to delete, by the rule subnets follow.

    An object whose parent (per parent_of) is a selected plant object goes
    with it whatever its own age, one whose parent is a plant object that is
    still young is protected, and one with no plant parent is gated on its
    own creationTimestamp. parent_of may return one parent or a collection of
    them; with several, any young plant parent protects the object, otherwise
    any selected one selects it.
    """
    selected = []
    for item in items:
        if not is_plant_object(item):
            continue
        found = parent_of(item)
        parents = {found} if isinstance(found, str) else set(found or ())
        parents.discard("")
        young = sorted(parent if isinstance(parent, str) else parent[-1] for parent in parents & plant_parents - selected_parents)
        if young:
            print(f"  skipping {label} {item.get('name', '')}: parent plant {young[0]} is younger than {max_age_hours}h")
        elif parents & selected_parents:
            selected.append(item)
        elif is_older_than(item.get("creationTimestamp"), max_age_hours, now=now):
            selected.append(item)
    return selected


def _run_delete(
    cmd: list[str], kind: str, name: str, what: str, project: str,
    dry_run: bool, runner, deleted: dict, failed: dict,
):
    """Run one delete command, or only name it in a dry run, and record the outcome under kind."""
    if dry_run:
        print(f"  would delete {what} in {project}")
        deleted[kind].append(name)
        return
    del_proc = runner(cmd, capture_output=True, text=True, check=False)
    if del_proc.returncode == 0:
        print(f"  deleted {what} in {project}")
        deleted[kind].append(name)
    else:
        err = (del_proc.stderr or "").strip()
        print(f"  could not delete {what} in {project}: {err}", file=sys.stderr)
        failed[kind].append((name, err))


def _delete_compute(
    kind: str, noun: str, label: str, item: dict, project: str,
    dry_run: bool, runner, deleted: dict, failed: dict,
):
    """Delete one zonal, regional or global Compute object and record the outcome."""
    name = item.get(COMPUTE_NAME_FIELD, "")
    region_name = resource_name(item.get(COMPUTE_REGION_FIELD))
    zone_name = resource_name(item.get(INSTANCE_ZONE_FIELD))
    if zone_name:
        scope = f"--zone={zone_name}"
    else:
        scope = f"--region={region_name}" if region_name else "--global"
    cmd = ["gcloud", "compute", noun, "delete", name, f"--project={project}", scope, "--quiet"]
    _run_delete(cmd, kind, name, f"{label} {name}", project, dry_run, runner, deleted, failed)


def _delete_cluster(cluster: dict, project: str, dry_run: bool, runner, deleted: dict, failed: dict):
    """Fire one cluster delete without waiting, and name the account it leaves."""
    name = cluster.get("name", "")
    location = cluster.get(CLUSTER_LOCATION_FIELD, "")
    if dry_run:
        print(f"  would delete cluster {name} ({location}) in {project}")
        deleted[KIND_CLUSTERS].append(name)
        return
    cmd = [
        "gcloud", "container", "clusters", "delete", name,
        f"--project={project}", f"--location={location}", "--async", "--quiet",
    ]
    del_proc = runner(cmd, capture_output=True, text=True, check=False)
    if del_proc.returncode != 0:
        err = (del_proc.stderr or "").strip()
        print(f"  could not delete cluster {name} in {project}: {err}", file=sys.stderr)
        failed[KIND_CLUSTERS].append((name, err))
        return
    print(f"  deleting cluster {name} ({location}) in {project}")
    deleted[KIND_CLUSTERS].append(name)
    node_config = cluster.get(CLUSTER_NODE_CONFIG_FIELD)
    account = node_config.get(CLUSTER_NODE_ACCOUNT_FIELD) if isinstance(node_config, dict) else None
    if isinstance(account, str) and account and account != DEFAULT_NODE_ACCOUNT:
        print(f"  cluster {name} leaves its node service account {account}; the sweeper role cannot delete it")
        deleted.setdefault(ORPHANED_ACCOUNTS_KEY, []).append(account)


def sweep_project(
    project: str,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
    dry_run: bool = False,
    runner=subprocess.run,
    now: datetime | None = None,
) -> dict:
    """Sweep planted Compute resources in one project older than max_age_hours.

    Gating is rooted on the VPC network: plant networks older than max_age_hours
    are selected, and all plant subnets and addresses belonging to those networks
    are selected regardless of their individual creation timestamp (avoiding
    red runs when tofu apply creates the dependency chain oldest-first across
    the age threshold). Standalone/orphaned subnets or addresses are gated by
    their own creationTimestamp.

    Ahead of those, labelled clusters older than max_age_hours (an async
    delete; one already STOPPING is left to finish), then the load-balancing
    chain in the order each link holds the next: consumer forwarding rules,
    service attachments, producer forwarding rules, backend services, health
    checks. A chain object under a selected plant network (a rule's or a
    backend service's network, an attachment's producer rule, a backend
    service's health checks) goes with it, as a subnet does; one with no
    plant parent is gated on its own creationTimestamp. A refused list of one
    of these kinds is recorded as its failure and the sweep goes on.

    Instances and routers follow the same rule under their network, and a
    security policy under the plant backend service that names it; a refused
    list of one of them is recorded the same way. The module docstring gives
    the place of each in the order. An instance is a plant by its description
    alone.

    Deletes addresses next, then subnets, then the peerings of the selected
    networks (their own, and the half another network of the project holds
    towards one), then networks, then the alert
    policies labelled managed-by=kube-agents-bench and older than
    max_age_hours (gated on their own creation time; they depend on nothing).
    The policies are listed after the Compute deletes, so a project whose
    sweeper role predates the alert-policy permissions still gets its Compute
    sweep before the refused list fails it.
    Returns a dict with one list of deleted names per kind (KIND_KEYS), plus
    ORPHANED_ACCOUNTS_KEY when a deleted cluster had its own node account.
    """
    if now is None:
        now = datetime.now(timezone.utc)
    deleted = empty_kinds()
    failed = empty_kinds()

    # 0. Clusters: their own age gate; one already deleting is skipped.
    clusters_to_delete = []
    for cluster in _list_or_record(KIND_CLUSTERS, lambda: list_clusters(project, runner=runner), failed):
        if not matches_plant_labels(cluster.get(CLUSTER_LABELS_FIELD)):
            continue
        if cluster.get(CLUSTER_STATUS_FIELD) == CLUSTER_DELETING_STATUS:
            print(f"  skipping cluster {cluster.get('name', '')}: already deleting")
        elif is_older_than(cluster.get(CLUSTER_CREATED_FIELD), max_age_hours, now=now):
            clusters_to_delete.append(cluster)

    # 1. Inspect networks first (root of dependency chain)
    raw_networks = list_compute_resources(project, "networks", runner=runner)
    plant_network_names = {
        net.get("name") for net in raw_networks
        if net.get("name") and matches_plant_description(net.get("description"))
    }
    networks_to_delete = [
        net for net in raw_networks
        if matches_plant_description(net.get("description"))
        and is_older_than(net.get("creationTimestamp"), max_age_hours, now=now)
    ]
    selected_network_names = {
        net.get("name") for net in networks_to_delete if net.get("name")
    }

    # 2. Inspect subnets
    raw_subnets = list_compute_resources(project, "networks subnets", runner=runner)
    subnets_to_delete = []
    for sub in raw_subnets:
        if not matches_plant_description(sub.get("description")):
            continue
        sub_name = sub.get("name", "")
        net_name = resource_name(sub.get("network"))
        if net_name and net_name in selected_network_names:
            subnets_to_delete.append(sub)
        elif net_name and net_name in plant_network_names and net_name not in selected_network_names:
            # Parent is a plant network younger than max_age_hours: protect it
            print(f"  skipping subnet {sub_name}: parent plant network {net_name} is younger than {max_age_hours}h")
        elif is_older_than(sub.get("creationTimestamp"), max_age_hours, now=now):
            # Parent is not a plant network (e.g. standalone/mock without network,
            # parent already deleted, or parent is a standing non-plant network like default):
            # gate on the subnet's own age
            subnets_to_delete.append(sub)

    selected_subnet_keys = {
        (resource_name(sub.get("region")), sub.get("name"))
        for sub in subnets_to_delete
        if sub.get("name")
    }
    plant_subnet_keys = {
        (resource_name(sub.get("region")), sub.get("name"))
        for sub in raw_subnets
        if sub.get("name") and matches_plant_description(sub.get("description"))
    }

    # 3. Inspect addresses
    raw_addresses = list_compute_resources(project, "addresses", runner=runner)
    addresses_to_delete = []
    for addr in raw_addresses:
        if not matches_plant_description(addr.get("description")):
            continue
        addr_name = addr.get("name", "")
        sub_ref = addr.get("subnetwork")
        sub_name = resource_name(sub_ref)
        addr_region = resource_name(addr.get("region")) or resource_region(sub_ref)
        net_name = resource_name(addr.get("network"))

        if net_name and net_name in selected_network_names:
            addresses_to_delete.append(addr)
            continue

        if sub_name and (addr_region, sub_name) in selected_subnet_keys:
            addresses_to_delete.append(addr)
            continue

        # If the address explicitly references an active (unselected) plant network, protect it
        if net_name and net_name in plant_network_names and net_name not in selected_network_names:
            print(f"  skipping address {addr_name}: parent plant network {net_name} is younger than {max_age_hours}h")
            continue

        # If the address explicitly references an active (unselected) plant subnet, protect it
        if sub_name and (addr_region, sub_name) in plant_subnet_keys:
            print(f"  skipping address {addr_name}: parent plant subnet {sub_name} is younger than {max_age_hours}h")
            continue

        # Otherwise (parent is a non-plant network/subnet, or parent deleted, or standalone):
        # gate on the address's own age
        if is_older_than(addr.get("creationTimestamp"), max_age_hours, now=now):
            addresses_to_delete.append(addr)

    # 4. The load-balancing chain, each kind rooted on the one that holds it.
    def chain_list(key, noun):
        return _list_or_record(key, lambda: list_compute_resources(project, noun, runner=runner), failed)

    def network_of(item):
        return resource_name(item.get("network"))

    raw_rules = chain_list(RULE_KIND[0], RULE_KIND[1])
    rules_to_delete = select_chain(
        raw_rules, RULE_KIND[2], network_of, selected_network_names, plant_network_names, max_age_hours, now)
    consumer_rules = [rule for rule in rules_to_delete if is_consumer_rule(rule)]
    producer_rules = [rule for rule in rules_to_delete if not is_consumer_rule(rule)]
    selected_rule_names = {rule.get("name") for rule in producer_rules if rule.get("name")}
    plant_rule_names = {rule.get("name") for rule in raw_rules if rule.get("name") and is_plant_object(rule)}

    raw_attachments = chain_list(ATTACHMENT_KIND[0], ATTACHMENT_KIND[1])
    attachments_to_delete = select_chain(
        raw_attachments, ATTACHMENT_KIND[2],
        lambda item: resource_name(item.get(SERVICE_ATTACHMENT_TARGET_FIELD)),
        selected_rule_names, plant_rule_names, max_age_hours, now)

    raw_backends = chain_list(BACKEND_KIND[0], BACKEND_KIND[1])
    backends_to_delete = select_chain(
        raw_backends, BACKEND_KIND[2], network_of, selected_network_names, plant_network_names, max_age_hours, now)

    # A health check's parent is the plant backend service that names it.
    plant_backends = [backend for backend in raw_backends if is_plant_object(backend)]
    backend_of_check = {
        resource_name(check): backend.get("name")
        for backend in plant_backends
        for check in (backend.get(BACKEND_SERVICE_HEALTH_CHECKS_FIELD) or [])
        if isinstance(check, str)
    }
    raw_checks = chain_list(CHECK_KIND[0], CHECK_KIND[1])
    checks_to_delete = select_chain(
        raw_checks, CHECK_KIND[2], lambda item: backend_of_check.get(item.get("name")),
        {backend.get("name") for backend in backends_to_delete if backend.get("name")},
        {backend.get("name") for backend in plant_backends if backend.get("name")},
        max_age_hours, now)

    # A VM and a router sit on a network; a security policy's parent is the
    # plant backend service that names it.
    # An instance's parents are every network and subnet its interfaces sit on:
    # a network by name, a subnet by (region, name).
    def instance_parents(item):
        parents = set()
        for nic in item.get(INSTANCE_INTERFACES_FIELD) or []:
            if not isinstance(nic, dict):
                continue
            parents.add(resource_name(nic.get(INSTANCE_INTERFACE_NETWORK_FIELD)))
            subnet_ref = nic.get(INSTANCE_INTERFACE_SUBNETWORK_FIELD)
            if resource_name(subnet_ref):
                parents.add((resource_region(subnet_ref), resource_name(subnet_ref)))
        return parents

    # An instance is a plant by its description alone: a bench cluster's node
    # VMs carry the managed-by label too, and those go with their cluster.
    plant_instances = [
        item for item in chain_list(INSTANCE_KIND[0], INSTANCE_KIND[1])
        if matches_plant_description(item.get(COMPUTE_DESCRIPTION_FIELD))
    ]
    instances_to_delete = select_chain(
        plant_instances, INSTANCE_KIND[2], instance_parents,
        selected_network_names | selected_subnet_keys, plant_network_names | plant_subnet_keys,
        max_age_hours, now)
    routers_to_delete = select_chain(
        chain_list(ROUTER_KIND[0], ROUTER_KIND[1]), ROUTER_KIND[2], network_of,
        selected_network_names, plant_network_names, max_age_hours, now)
    # A policy's holders are the plant backend services that name it in either
    # field, keyed by (region, name) so a global and a regional object of one
    # name stay apart; a policy has none, one or several.
    def backend_key(backend):
        return (resource_name(backend.get(COMPUTE_REGION_FIELD)), backend.get(COMPUTE_NAME_FIELD))

    holders_of_policy = {}
    for backend in plant_backends:
        for field in BACKEND_SERVICE_POLICY_FIELDS:
            ref = backend.get(field)
            if isinstance(ref, str) and resource_name(ref):
                holders_of_policy.setdefault((resource_region(ref), resource_name(ref)), set()).add(backend_key(backend))
    policies_selected = select_chain(
        chain_list(SECURITY_POLICY_KIND[0], SECURITY_POLICY_KIND[1]), SECURITY_POLICY_KIND[2],
        lambda item: holders_of_policy.get(
            (resource_name(item.get(COMPUTE_REGION_FIELD)), item.get(COMPUTE_NAME_FIELD))),
        {backend_key(backend) for backend in backends_to_delete},
        {backend_key(backend) for backend in plant_backends},
        max_age_hours, now)
    # A peering goes before the network that holds it: every peering a selected
    # network lists. The half a network that stays (a standing one such as
    # default, or a plant network still young) holds towards a selected network
    # of this project would be left inactive, so it goes too. The peer is a
    # full URL or a partial one (projects/<id>/global/networks/<name>, no
    # leading slash); a peer that names this project by its number is not
    # matched, and that half stays, inactive. An entry of any other shape is
    # skipped.
    selected_network_paths = tuple(
        PROJECT_NETWORK_PATH_TEMPLATE.format(project=project, name=name) for name in selected_network_names
    )
    peerings_to_delete = []
    for net in raw_networks:
        net_name = net.get(COMPUTE_NAME_FIELD)
        peerings = net.get(NETWORK_PEERINGS_FIELD)
        if not net_name or not isinstance(net_name, str) or not isinstance(peerings, list):
            continue
        for peering in peerings:
            peering_name = peering.get(COMPUTE_NAME_FIELD) if isinstance(peering, dict) else None
            if not peering_name or not isinstance(peering_name, str):
                continue
            peer = peering.get(PEERING_NETWORK_FIELD)
            towards_selected = isinstance(peer, str) and f"/{peer}".endswith(selected_network_paths)
            if net_name in selected_network_names or towards_selected:
                peerings_to_delete.append((net_name, peering_name))

    try:
        for cluster in clusters_to_delete:
            _delete_cluster(cluster, project, dry_run, runner, deleted, failed)
        chain = (
            (INSTANCE_KIND, instances_to_delete),
            (RULE_KIND, consumer_rules),
            (ATTACHMENT_KIND, attachments_to_delete),
            (RULE_KIND, producer_rules),
            (BACKEND_KIND, backends_to_delete),
            (SECURITY_POLICY_KIND, policies_selected),
            (CHECK_KIND, checks_to_delete),
            (ROUTER_KIND, routers_to_delete),
        )
        for (kind, noun, label), items in chain:
            for item in items:
                _delete_compute(kind, noun, label, item, project, dry_run, runner, deleted, failed)

        # Step 1: Delete addresses
        for addr in addresses_to_delete:
            name = addr.get("name", "")
            region_name = resource_name(addr.get("region")) or resource_region(addr.get("subnetwork"))
            if dry_run:
                print(f"  would delete address {name} in {project}")
                deleted["addresses"].append(name)
                continue

            cmd = ["gcloud", "compute", "addresses", "delete", name, f"--project={project}"]
            if region_name:
                cmd.append(f"--region={region_name}")
            else:
                cmd.append("--global")
            cmd.append("--quiet")

            del_proc = runner(cmd, capture_output=True, text=True, check=False)
            if del_proc.returncode == 0:
                print(f"  deleted address {name} in {project}")
                deleted["addresses"].append(name)
            else:
                err = (del_proc.stderr or "").strip()
                print(f"  could not delete address {name} in {project}: {err}", file=sys.stderr)
                failed["addresses"].append((name, err))

        # Step 2: Delete subnets
        for sub in subnets_to_delete:
            name = sub.get("name", "")
            region = sub.get("region")
            if dry_run:
                print(f"  would delete subnet {name} in {project}")
                deleted["subnets"].append(name)
                continue

            cmd = ["gcloud", "compute", "networks", "subnets", "delete", name, f"--project={project}"]
            region_name = resource_name(region)
            if region_name:
                cmd.append(f"--region={region_name}")
            cmd.append("--quiet")

            del_proc = runner(cmd, capture_output=True, text=True, check=False)
            if del_proc.returncode == 0:
                print(f"  deleted subnet {name} in {project}")
                deleted["subnets"].append(name)
            else:
                err = (del_proc.stderr or "").strip()
                print(f"  could not delete subnet {name} in {project}: {err}", file=sys.stderr)
                failed["subnets"].append((name, err))

        # Peerings of the networks about to go: a peered network is refused its delete.
        for net_name, name in peerings_to_delete:
            cmd = ["gcloud", "compute", "networks", "peerings", "delete", name,
                   f"--network={net_name}", f"--project={project}", "--quiet"]
            _run_delete(
                cmd, KIND_PEERINGS, name, f"peering {name} on network {net_name}",
                project, dry_run, runner, deleted, failed)

        # Step 3: Delete networks
        for net in networks_to_delete:
            name = net.get("name", "")
            if dry_run:
                print(f"  would delete network {name} in {project}")
                deleted["networks"].append(name)
                continue

            cmd = ["gcloud", "compute", "networks", "delete", name, f"--project={project}", "--quiet"]
            del_proc = runner(cmd, capture_output=True, text=True, check=False)
            if del_proc.returncode == 0:
                print(f"  deleted network {name} in {project}")
                deleted["networks"].append(name)
            else:
                err = (del_proc.stderr or "").strip()
                print(f"  could not delete network {name} in {project}: {err}", file=sys.stderr)
                failed["networks"].append((name, err))

        # Step 4: Delete alert policies (independent of the Compute chain). A
        # refused list is recorded as a failure rather than raised here, so the
        # error raised below still carries the Compute deletes and failures.
        try:
            raw_policies = list_alert_policies(project, runner=runner)
        except SweepError as exc:
            print(f"  {exc}", file=sys.stderr)
            failed["alert_policies"].append((ALERT_POLICY_LIST_FAILURE_NAME, str(exc)))
            raw_policies = []
        policies_to_delete = [
            pol for pol in raw_policies
            if matches_plant_labels(pol.get(ALERT_POLICY_LABELS_FIELD))
            and is_older_than(alert_policy_created(pol), max_age_hours, now=now)
        ]
        for pol in policies_to_delete:
            full_name = pol.get("name", "")
            name = resource_name(full_name)
            if dry_run:
                print(f"  would delete alert policy {name} in {project}")
                deleted["alert_policies"].append(name)
                continue

            cmd = ["gcloud", "monitoring", "policies", "delete", full_name, f"--project={project}", "--quiet"]
            del_proc = runner(cmd, capture_output=True, text=True, check=False)
            if del_proc.returncode == 0:
                print(f"  deleted alert policy {name} in {project}")
                deleted["alert_policies"].append(name)
            else:
                err = (del_proc.stderr or "").strip()
                print(f"  could not delete alert policy {name} in {project}: {err}", file=sys.stderr)
                failed["alert_policies"].append((name, err))
    except Terminated as exc:
        setattr(exc, "deleted", deleted)
        raise

    total_failed = sum(len(v) for v in failed.values())
    if total_failed > 0:
        fault_msgs = []
        for kind, err_list in failed.items():
            if err_list:
                fault_msgs.append(f"{kind}: {', '.join(f'{n} ({e})' for n, e in err_list)}")
        raise SweepError(f"{project}: {'; '.join(fault_msgs)}", deleted=deleted)

    verb = "would delete" if dry_run else "deleted"
    print(f"{project}: {verb} " + ", ".join(f"{len(deleted[key])} {plural}" for key, plural in KIND_SUMMARY))
    return deleted


def _counts(resources: dict | None, allow_empty: bool = False) -> dict | None:
    """Extract one count per kind (KIND_KEYS) from a resources or deleted dict.

    If allow_empty is False, returns None when all counts are zero.
    """
    if not resources and not allow_empty:
        return None
    counts = {key: len((resources or {}).get(key, [])) for key in KIND_KEYS}
    return counts if (allow_empty or any(counts.values())) else None


def boskos_reset_stranded(server: str):
    """Return projects left in BOSKOS_SWEEP_STATE by an earlier dead sweep run to free."""
    return boskos_pool.reset_stranded(server, BOSKOS_SWEEP_STATE, BOSKOS_STRANDED_AFTER, "sweep")


def sweep_pool(
    server: str,
    owner: str,
    max_age_hours: float,
    projects: set[str],
    dry_run: bool = False,
    runner=subprocess.run,
    report: dict | None = None,
    now: datetime | None = None,
) -> tuple[dict, dict, list]:
    """Sweep every free project Boskos hands out.

    Returns (deleted_by_project, failures_by_project, unmapped).
    """
    boskos_reset_stranded(server)
    report = report if report is not None else {}
    deleted = report.setdefault("deleted", {})
    failures = report.setdefault("failures", {})
    unmapped = report.setdefault("unmapped", [])
    skipped = report.setdefault("skipped", [])
    report.setdefault("ended_early", None)

    def visit(name: str):
        if name not in projects:
            print(f"skipping {name}: not in mapped pool projects")
            unmapped.append(name)
            return
        print(f"sweeping {name}")
        try:
            res = sweep_project(name, max_age_hours=max_age_hours, dry_run=dry_run, runner=runner, now=now)
            deleted[name] = _counts(res, allow_empty=True)
        except Terminated as exc:
            report["ended_early"] = str(exc)
            c = _counts(getattr(exc, "deleted", None))
            if c:
                deleted[name] = c
            failures[name] = str(exc)
            raise
        except Exception as exc:
            print(f"  {name}: {boskos_pool.describe(exc)}", file=sys.stderr)
            c = _counts(getattr(exc, "deleted", None))
            if c:
                deleted[name] = c
            failures[name] = boskos_pool.describe(exc)

    boskos_pool.walk(
        server,
        owner,
        BOSKOS_SWEEP_STATE,
        len(projects),
        visit,
        heartbeat=True,
        release_failures=failures,
    )

    totals = ", ".join(
        f"{sum(d.get(key, 0) for d in deleted.values())} {plural}" for key, plural in KIND_SUMMARY)
    print(
        f"swept {len(set(deleted) | set(failures))} project(s): deleted {totals}; "
        f"{len(failures)} failed, {len(unmapped)} unmapped, {len(skipped)} skipped"
    )
    return deleted, failures, unmapped


def default_report_path() -> str | None:
    artifacts = os.environ.get(ARTIFACTS_ENV)
    return str(pathlib.Path(artifacts) / REPORT_FILE) if artifacts else None


def write_report(path: str | None, args: argparse.Namespace, run: dict, code: int, error: str | None, started: float):
    """Write run summary as a JSON document."""
    if not path:
        return
    names = {0: EXIT_NAME_OK, 1: EXIT_NAME_FAILED, TERMINATED_EXIT_CODE: EXIT_NAME_TERMINATED}
    document = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "mode": MODE_PROJECT if args.project else MODE_POOL,
        "dry_run": bool(args.dry_run),
        "max_age_hours": args.max_age_hours,
        "started_at": time.strftime(ISO_UTC_FORMAT, time.gmtime(started)),
        "finished_at": time.strftime(ISO_UTC_FORMAT, time.gmtime(time.time())),
        "exit": names.get(code, EXIT_NAME_ERROR),
        "exit_code": code,
        "error": error,
        "ended_early": run.get("ended_early"),
        "deleted": run.get("deleted", {}),
        "failures": run.get("failures", {}),
        "unmapped": run.get("unmapped", []),
        "skipped": run.get("skipped", []),
    }
    try:
        target = pathlib.Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"could not write report to {path}: {exc}", file=sys.stderr)


def parse_max_age_hours(val: str) -> float:
    """Parse and validate --max-age-hours: positive, finite, at or above MIN_MAX_AGE_HOURS."""
    try:
        v = float(val)
    except (ValueError, TypeError):
        raise argparse.ArgumentTypeError(f"invalid float value: {val!r}")
    if math.isnan(v) or math.isinf(v) or v < MIN_MAX_AGE_HOURS:
        raise argparse.ArgumentTypeError(
            f"--max-age-hours must be a finite number >= {MIN_MAX_AGE_HOURS} (got {val!r}): "
            "a lower threshold risks sweeping active runs"
        )
    return v


def parse_project_name(val: str) -> str:
    """Parse and validate --project: legal GCP project ID (6-30 chars, no commas)."""
    cleaned = (val or "").strip()
    if not cleaned:
        raise argparse.ArgumentTypeError("project name cannot be empty")
    if "," in cleaned:
        raise argparse.ArgumentTypeError(f"project name cannot contain commas: {cleaned!r}")
    if not PROJECT_ID_PATTERN.match(cleaned):
        raise argparse.ArgumentTypeError(
            f"invalid GCP project ID {cleaned!r}: must match {PROJECT_ID_PATTERN.pattern}"
        )
    return cleaned


def main(argv=None) -> int:
    description = (__doc__ or "").splitlines()[0]
    parser = argparse.ArgumentParser(description=description)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--pool", action="store_true", help="sweep every project Boskos reports free")
    mode.add_argument("--project", type=parse_project_name, help="sweep one project after acquiring it from Boskos")
    parser.add_argument(
        "--max-age-hours",
        type=parse_max_age_hours,
        default=DEFAULT_MAX_AGE_HOURS,
        help=f"minimum age in hours of a plant object to sweep (default: {DEFAULT_MAX_AGE_HOURS}, min: {MIN_MAX_AGE_HOURS})",
    )
    parser.add_argument("--dry-run", action="store_true", help="report what would be deleted, delete nothing")
    parser.add_argument(
        "--ci-deploy-script",
        default=str(CI_DEPLOY_SCRIPT),
        help="where gitops_repo_for_project() lives (default: beside this script)",
    )
    parser.add_argument(
        "--boskos-server",
        default=os.environ.get("BOSKOS_SERVER", BOSKOS_DEFAULT_SERVER),
        help=f"Boskos API endpoint (default: $BOSKOS_SERVER, else {BOSKOS_DEFAULT_SERVER})",
    )
    parser.add_argument(
        "--boskos-owner",
        default=os.environ.get("BOSKOS_OWNER") or DEFAULT_BOSKOS_OWNER,
        help=f"owner name the acquisitions are recorded under (default: $BOSKOS_OWNER, else {DEFAULT_BOSKOS_OWNER})",
    )
    parser.add_argument(
        "--report",
        default=default_report_path(),
        help="where to write the JSON report (default: $ARTIFACTS/compute-sweep.json when set)",
    )

    args = parser.parse_args(argv)
    for sig in boskos_pool.TERMINATION_SIGNALS:
        signal.signal(sig, boskos_pool.terminate)
    started = time.time()
    run = {"deleted": {}, "failures": {}, "unmapped": [], "skipped": []}
    code = 0
    error = None

    try:
        projects = pool_projects(args.ci_deploy_script)
        if args.project is not None:
            if args.project not in projects:
                code = 1
                error = f"project {args.project} is not mapped in {args.ci_deploy_script}"
                run["failures"][args.project] = error
                print(f"ERROR: {error}", file=sys.stderr)
            else:
                boskos_reset_stranded(args.boskos_server)

                visited_project = None

                def visit(p: str):
                    nonlocal visited_project
                    visited_project = p
                    print(f"sweeping {p}")
                    try:
                        res = sweep_project(p, max_age_hours=args.max_age_hours, dry_run=args.dry_run)
                        run["deleted"][p] = _counts(res, allow_empty=True)
                    except Terminated as exc:
                        run["ended_early"] = str(exc)
                        c = _counts(getattr(exc, "deleted", None))
                        if c:
                            run["deleted"][p] = c
                        run["failures"][p] = str(exc)
                        raise
                    except Exception as exc:
                        print(f"  {p}: {boskos_pool.describe(exc)}", file=sys.stderr)
                        c = _counts(getattr(exc, "deleted", None))
                        if c:
                            run["deleted"][p] = c
                        run["failures"][p] = boskos_pool.describe(exc)

                outcome = boskos_pool.acquire_and_hold(
                    args.boskos_server,
                    args.boskos_owner,
                    BOSKOS_SWEEP_STATE,
                    lambda: boskos_pool.acquire(
                        args.boskos_server, args.boskos_owner, BOSKOS_SWEEP_STATE, name=args.project
                    ),
                    visit,
                    run["failures"],
                    heartbeat=True,
                )

                target_project = visited_project or args.project
                if outcome is boskos_pool.NOT_ACQUIRED:
                    code = 1
                    error = f"project {args.project} is not free in Boskos (leased, busy, or not registered there)"
                    run["failures"][args.project] = error
                    print(f"ERROR: {error}", file=sys.stderr)
                elif target_project in run["failures"]:
                    code = 1
                    error = run["failures"][target_project]
                    print(f"ERROR: {error}", file=sys.stderr)
                elif run["failures"]:
                    code = 1
                    error = next(iter(run["failures"].values()))
                    print(f"ERROR: {error}", file=sys.stderr)
        else:
            deleted, failures, unmapped = sweep_pool(
                args.boskos_server,
                args.boskos_owner,
                args.max_age_hours,
                projects,
                dry_run=args.dry_run,
                report=run,
            )
            if failures:
                code = 1
                error = f"{len(failures)} project(s) not fully swept: {', '.join(sorted(failures))}"
                print(f"ERROR: {error}", file=sys.stderr)
    except Terminated as exc:
        code = TERMINATED_EXIT_CODE
        error = f"terminated ({exc})"
        print(f"ERROR: {error}", file=sys.stderr)
    except Exception as exc:
        code = 1
        error = f"{type(exc).__name__}: {exc}"
        print(f"ERROR: {error}", file=sys.stderr)
    except BaseException as exc:
        code = 1
        error = f"{type(exc).__name__}: {exc}"
        print(f"ERROR: {error}", file=sys.stderr)
        raise
    finally:
        write_report(args.report, args, run, code, error, started)

    return code


if __name__ == "__main__":
    sys.exit(main())
