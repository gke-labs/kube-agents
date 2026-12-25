#!/usr/bin/env python3
"""
networking_audit.py — collector for the GCP networking fabric and VPC IPAM audit.

Sweeps every project in scope for all eleven checks of
governance/gcp_networking_fabric_sop.md and writes the run manifest
docs/designs/fleet-audit-collector-manifest.md §2 specifies, so
`audit_report.py finish --manifest-file` cross-checks the worker's
`checks_run` against what ran and adopts the evidence computed here.

Two target shapes, matching `AuditSpec.scopes` for this stream:

- `<project>/<region>/<subnet>` owes `subnet-ip-exhaustion` alone. The sweep
  behind it reads GKE's own Pod-range utilization from `container clusters
  list` and counts each primary range as a lower bound from VM NICs, internal
  addresses and forwarding rules, across every project in scope so a Shared VPC
  host subnet counts its service projects' use (`read_subnet_usage`,
  `audit_subnet_capacity`). A declared host outside the sweep is counted the
  same way, and its entries name whose use the count lacks. No Network Analyzer insight and no
  `subnets list-usable`: both need grants the agent does not hold.
- `project/<project>` owes the other ten: `cloud-nat-exhaustion`
  (`routers list`, then `get-status` and a per-gateway `get-nat-mapping-info`
  for each dynamic-allocation gateway), `psc-routing-deadlock`
  (`forwarding-rules list`, unfiltered), `mtu-packet-fragmentation`
  (`networks list`, comparing ACTIVE peerings), `cloud-armor-false-positive`
  (`security-policies list` against `backend-services list`),
  `firewall-world-open-ingress` and `firewall-health-check-shadowed` (both
  `firewall-rules list` against `instances list`, read once),
  `missing-nodelocal-dnscache` (the sweep's `container clusters list`),
  `firewall-orphaned-cluster-rule` (the firewall rules against every project's
  clusters list), `firewall-orphaned-service-rule` (a per-Service rule
  against the Services of the one listed cluster its node tag names, read with
  `kubectl get --raw '/api/v1/services?limit=500' --context=gke_<project>_<location>_<cluster>`
  only for a cluster such a rule targets: the collector's one Kubernetes read),
  and `firewall-default-deny-missing-gke-rules` (`firewall-rules list` against
  `container clusters list`, `routers list`, `forwarding-rules list` and
  `backend-services list`).
  A firewall rule GKE wrote for one Service names it in the
  excerpt, from the rule's own description. A failed read costs only the checks that use it. Each such check
  goes in the target's `checks_unevaluated`, and the other checks keep their
  verdicts. The target is `gate-failed` only when no read passes.

`--check` narrows a run to the subnet sweep or to the project-level checks;
the default runs both. With `--output` the manifest is written there and a
one-line summary printed; without it the manifest goes to stdout.
"""

import argparse
import datetime
import hashlib
import ipaddress
import json
import math
import os
import pathlib
import re
import shlex
import subprocess
import sys
import time

MONITORED_PROJECTS_ENV = "MONITORED_PROJECT_IDS"
PROJECT_ENV_VARS = ("GCP_PROJECT_ID", "GKE_PROJECT_ID", "PROJECT_ID")
GCLOUD = "gcloud"
PROJECT_ID_FORMAT = "--format=value(projectId)"
PROJECTS_LIST_CMD = (GCLOUD, "projects", "list", PROJECT_ID_FORMAT)
CONFIG_PROJECT_CMD = (GCLOUD, "config", "get-value", "project")
PSC_REJECTED_STATUSES = ("REJECTED", "CLOSED")
SERVICE_ATTACHMENT_SUBSTR = "serviceAttachments"
AUDIT_SLUG = "gcp-networking-fabric-audit"
PSC_CHECK_SLUG = "psc-routing-deadlock"
PROJECT_TARGET_PREFIX = "project/"
GLOBAL_LOCATION = "global"
UNKNOWN_PROJECT = "unknown"
# The skipped-target name for "every project `gcloud projects list` would have
# named": the listing failed, so how many other projects the fleet holds is
# unknown and the run must read as partial rather than as a full sweep. Same
# name fleet_drift.py uses, so every stream reports it alike.
UNENUMERATED_PROJECTS = "UNENUMERATED_PROJECTS"
# Where the image and the shell sandbox ship the scripts the collectors share
# (deploy/docker/Dockerfile and deploy/sandbox/Dockerfile copy them to
# /opt/defaults/scripts), then the checkout's own copy for a run from the
# repository.
# The checkout's copy only when there is a checkout: a file three or fewer
# directories below `/` has no parents[3], as collect.py guards the same path.
SHARED_SCRIPT_DIRS = (
    "/opt/defaults/scripts",
    "/opt/data/scripts",
    *([str(pathlib.Path(__file__).resolve().parents[3] / "scripts")] if len(pathlib.Path(__file__).resolve().parents) > 3 else []),
)

# The install's declared scope, handed in by the agent from the platform_control
# `fleet_scope` tool (the collectors run in the shell sandbox and cannot read
# the reconcile's snapshot themselves): the flags, their parsing and the note
# live in fleet_scope_args, shared with every collector. `--scope-projects` is
# the sweep, complete coverage; `--scope-unread` names each declared project
# the install could not read, recorded as a coverage gap. Without them the
# collector enumerates every project the identity can list, which is right on
# a checkout and on an install that declares no scope; on a sandbox whose
# operator says a scope is declared (KUBEAGENTS_SCOPE_DECLARED, forwarded into
# the session) a run without them refuses instead, and so does a --project
# the scope does not list.
for _shared_dir in SHARED_SCRIPT_DIRS:
    if _shared_dir not in sys.path:
        sys.path.append(_shared_dir)
import fleet_scope_args  # noqa: E402
# The paged Kubernetes list reader the fleet-audit collectors share, for the
# one Kubernetes read this collector makes (SOP 2.10's Services read).
import collector_run  # noqa: E402
Run = collector_run.Run
list_argv = collector_run.list_argv
paged_list = collector_run.paged_list

# The scope this collector was handed, set by main from the scope flags.
declared_scope = fleet_scope_args.DeclaredScope()

# A run narrowed on purpose -- `--project-id` or `MONITORED_PROJECT_IDS` --
# skips discovery, so it reads the named projects and no other. Without a row
# saying so the document reads as the whole fleet, and `finish` resolves every
# ledger finding on a project the run never looked at. fleet_drift.py records
# the same `project/UNENUMERATED_PROJECTS` row for its `--project` runs.
SCOPED_RUN_NOTE = (
    "scope narrowed to {projects} by {source}: discovery was skipped, so no other project "
    "in this fleet was named or read"
)
ERROR_EXCERPT_CHARS = 300
API_DISABLED = "API_DISABLED"
API_DISABLED_MARKERS = (
    "SERVICE_DISABLED",
    "accessNotConfigured",
    "has not been used in project",
)
# A disabled-API refusal names the consumer project -- by number in gcloud's
# usual phrasing, by id in some. With a quota project set, that consumer is the
# quota project rather than `--project`, so the marker alone cannot say whose
# API is off. fleet_waste.refusal_owner draws the same line.
REFUSED_PROJECT_NUMBER_RE = re.compile(r"\bprojects?[ /](\d+)\b")
PROJECT_DESCRIBE_CMD = (GCLOUD, "projects", "describe")
# A project's number cannot change within a run, and every refused read asks
# for it: a project with the Compute Engine API off refuses five reads here.
# fleet_waste._describing_once answers the repeats from the first result too.
PROJECT_NUMBERS: dict[str, tuple[int, str, str]] = {}
# Each project target's firewall and instance reads, kept for the run so
# `collect_fleet` can measure a Shared VPC host's rules against its service
# projects' instances: `{project: (firewalls, instances, command)}`.
FIREWALL_READS: dict[str, dict] = {}
# Each project target's firewall, cluster, router, forwarding-rule, and
# backend-service reads for `firewall-default-deny-missing-gke-rules`, kept
# even when `instances list` fails so Shared VPC clusters evaluate against
# their host VPC's rules, Cloud NAT gateways, and load balancers.
DEFAULT_DENY_READS: dict[str, dict] = {}
# Each listed subnet's primary IPv4 CIDR, keyed by `(project, region, subnet)`,
# populated before `default_deny_gke` and `apply_fleet_firewall_reads` run (by
# `read_subnet_usage` on `all` runs and by `default_deny_gke` on
# `psc-routing-deadlock` runs) so `firewall-default-deny-missing-gke-rules`
# can match INGRESS `destinationRanges` against a cluster's node subnet CIDR.
SUBNET_CIDRS: dict[tuple[str, str, str], ipaddress.IPv4Network] = {}
# Projects whose `subnets list` has already been read in this run so
# `default_deny_gke` does not re-list subnets that `read_subnet_usage` read.
SUBNET_LISTED_PROJECTS: set[str] = set()
PROJECT_NUMBER_FORMAT = "--format=value(projectNumber)"
PROJECT_FLAG = "--project"
JSON_INDENT = 2
# The project-level reads take the whole object: each check reads several fields.
JSON_FORMAT = "--format=json"
# Long enough for an aggregated `instances list` over every zone of a large
# project, which pages 500 VMs at a time; a read past it is a failed read and
# is named in `limitations`.
GCLOUD_TIMEOUT_SECONDS = 300
CHECK_ALL = "all"
SUBNET_CHECK_SLUG = "subnet-ip-exhaustion"
SUBNET_SEVERITY = "critical"
# `psc-routing-deadlock` runs every project-level check (`PROJECT_CHECKS_CHOICE`).
CHECK_CHOICES = (CHECK_ALL, PSC_CHECK_SLUG, SUBNET_CHECK_SLUG)
# SOP 2.1: a range is flagged when less than this share of it is still free.
AVAILABLE_FRACTION_FLOOR = 0.15
# GCP keeps the network, gateway, second-to-last and broadcast addresses of
# every subnet primary range, so they are used before anything is deployed.
GCP_RESERVED_PRIMARY_ADDRESSES = 4
IPV4_BITS = 32
# Subnets whose addresses VMs, internal addresses and forwarding rules draw
# from. Proxy-only, PSC and private NAT subnets are allocated by Google out of
# band, so no read here can count what they hold.
COUNTABLE_SUBNET_PURPOSES = ("", "PRIVATE", "PRIVATE_RFC_1918")
# The skipped-target leaf for a project whose subnets could not be listed.
UNENUMERATED_SUBNETS = "UNENUMERATED_SUBNETS"
# The skipped-target leaf for a project whose subnet-usage reads failed and
# which owns no subnet entry its failure could be named on.
UNREAD_SUBNET_USAGE = "UNREAD_SUBNET_USAGE"
COMMAND_JOINER = " && "
LIMITATION_JOINER = "; "
SUBNETS_FORMAT = "--format=json(name,region,ipCidrRange,secondaryIpRanges,purpose,selfLink)"
# `id` is for the orphaned-rule check: the first 8 hex of it are in the node tag.
# `nodePoolAutoConfig` (Autopilot's node network tags) and `nodePools` (each
# pool's `config.tags`) name the tags a live cluster's nodes still carry.
CLUSTERS_FORMAT = (
    "--format=json(name,id,location,network,subnetwork,networkConfig,privateClusterConfig,ipAllocationPolicy,nodePools,"
    "autopilot,addonsConfig,nodePoolAutoConfig)"
)
ADDRESSES_FILTER = "--filter=addressType=INTERNAL"
ADDRESSES_FORMAT = "--format=json(address,subnetwork)"
FORWARDING_RULES_FORMAT = "--format=json(IPAddress,subnetwork)"
# The project target's control-plane lists, projected to the fields their
# checks read (`check_router_nat`, `check_mtu_mismatch`, `check_cloud_armor`,
# `check_default_deny_gke_rules`)
# so a project with many of them costs the credential proxy's reply and this
# process a few fields per object. The forwarding-rule and firewall-rule
# lists stay whole: the world-open-ingress check walks most of their fields.
ROUTERS_FORMAT = "--format=json(name,region,network,nats)"
NETWORKS_FORMAT = "--format=json(name,selfLink,mtu,peerings)"
SECURITY_POLICIES_FORMAT = "--format=json(name,rules)"
BACKEND_SERVICES_FORMAT = "--format=json(name,network,securityPolicy)"
# A gcloud list (clusters, subnets, instances, addresses, forwarding rules)
# exits 0 when some zones or regions time out and names them on stderr, so the
# listing is partial. Same markers as stall_watch.py's
# INCOMPLETE_LISTING_MARKERS.
INCOMPLETE_LISTING_MARKERS = ("did not respond", "may be incomplete")
# Decimals a free share is rounded to before it is floored to a percentage, so
# float noise (1 - 0.9 = 0.0999...) does not read as one percent less.
PERCENT_ROUNDING_DIGITS = 6
# `[projects/<p>/]regions/<r>/subnetworks/<s>` at the end of a subnet URL or
# partial path; the project is absent from some partial paths.
SUBNET_LINK_RE = re.compile(r"(?:projects/([^/]+)/)?regions/([^/]+)/subnetworks/([^/]+)$")
ZONE_RE = re.compile(r"([a-z]+-[a-z]+\d+)-[a-z]")
MANIFEST_VERSION = 1
# A digest of this file, published as `checks_revision`. The manifest contract
# carries it unread today, reserved for the run-over-run comparison that tells
# a finding that stopped reproducing from a check that stopped looking.
REVISION_DIGEST_CHARS = 12
CHECKS_REVISION = hashlib.sha256(pathlib.Path(__file__).read_bytes()).hexdigest()[:REVISION_DIGEST_CHARS]
OUTCOME_COLLECTED = "collected"
OUTCOME_GATE_FAILED = "gate-failed"
TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
# `audit_report.validate_check_command`'s ceiling, restated because this script
# ships standalone. An over-length `command` is refused, not clipped, so a
# project with enough Cloud Routers to overflow the joined NAT reads would
# publish nothing.
MAX_COMMAND_CHARS = 2000
# Room left at the end of a clipped join for the count of the reads cut.
JOIN_TAIL_BUDGET_CHARS = 64
# What the `project/UNENUMERATED_PROJECTS` row says after its notes. The notes
# are clipped, not this: it is what says the fleet's size is unknown.
UNENUMERATED_TAIL = "How many other projects the fleet holds is unknown."
NOTE_SEPARATOR = "; "
SENTENCE_END = ". "

NAT_CHECK_SLUG = "cloud-nat-exhaustion"
MTU_CHECK_SLUG = "mtu-packet-fragmentation"
ARMOR_CHECK_SLUG = "cloud-armor-false-positive"
FIREWALL_CHECK_SLUG = "firewall-world-open-ingress"
HC_SHADOW_CHECK_SLUG = "firewall-health-check-shadowed"
# The source ranges of Google Cloud health-check probes, from
# https://cloud.google.com/load-balancing/docs/health-check-concepts (probe IP
# ranges): the ranges every load balancer probes from, the regional external
# passthrough Network Load Balancer ranges (209.85.152.0/22 also serves target
# pools), the global external passthrough Network Load Balancer ranges, and the
# IPv6 ranges.
# 130.211.0.0/22 has left the probe table, but GKE still writes it and the
# managed instance group autohealing page still names it as a probe source, so
# it counts as a probe range like the others.
HEALTH_CHECK_SOURCE_RANGES = (
    "35.191.0.0/16",
    "130.211.0.0/22",
    "209.85.152.0/22",
    "209.85.204.0/22",
    "136.124.104.0/22",
    "136.124.108.0/22",
    "2600:2d00:1:b029::/64",
    "2600:1901:8001::/48",
    "2600:1904:7::/48",
    "2600:1904:8::/48",
)
# The same ranges parsed once, for the containment tests.
HEALTH_CHECK_NETWORKS = tuple(ipaddress.ip_network(r) for r in HEALTH_CHECK_SOURCE_RANGES)
# The whole TCP port space, which an `allowed[]` or `denied[]` entry with no
# `ports` key covers.
TCP_PORT_MIN = 1
TCP_PORT_MAX = 65535
# How many shadowed health-check allows an excerpt names before it summarises
# the rest.
MAX_NAMED_SHADOWED_ALLOWS = 3
# What the health-check check cannot see: no load balancer is read, so an
# instance in both rules' targets counts whether or not one sends to it; an
# allow in a hierarchical firewall policy is evaluated before the VPC rules and
# can admit the probes,
# and an Envoy-based load balancer's probes to hybrid or regional internet NEGs
# come from the proxy-only subnet, not from these ranges. The probe's port is not read,
# so a DENY that covers only some of an allow's ports is not reported.
HC_SHADOW_BLIND_SPOT = (
    "no load balancer was read, so these instances may not be backends of one; "
    "firewall policies were not read, and an allow in a hierarchical one can admit the probes first; "
    "Envoy-based load balancers probe hybrid or regional internet NEGs from the proxy-only subnet, not these ranges; "
    "the probe's port is not read, so a DENY covering only some of the allow's ports is not reported"
)
ORPHAN_CHECK_SLUG = "firewall-orphaned-cluster-rule"
# The name prefixes of the firewall rules GKE writes: `gke-<cluster>-<id>-*`
# for the cluster itself, `k8s-*` (kubernetes/cloud-provider-gcp,
# providers/gce/gce_loadbalancer_naming.go) and `k8s2-*` (kubernetes/ingress-gce,
# pkg/utils/namer/l4_namer.go) for its load balancers. Only these are judged
# orphaned; a rule a person wrote is theirs to keep.
GKE_MANAGED_RULE_PREFIXES = ("gke-", "k8s-", "k8s2-")
# The prefixes of the rules GKE writes for one Service. `k8s-fw-l7--<uid>`
# (ingress-gce `Namer.FirewallRule`) also starts `k8s-`, but its description is
# the plain "GCE L7 firewall rule", so it names no Service.
SERVICE_RULE_PREFIXES = ("k8s-", "k8s2-")
# The keys of a per-Service rule's JSON description that hold `<namespace>/<name>`:
# cloud-provider-gcp `makeFirewallDescription` (legacy `k8s-fw-*` and the
# per-Service `k8s-*-http-hc` rules) writes the first; ingress-gce
# `L4LBResourceDescription` (`MakeL4LBFirewallDescription`, `k8s2-*`) the second.
SERVICE_NAME_KEYS = ("kubernetes.io/service-name", "networking.gke.io/service-name")
# A Service reference as the description holds it. Anything else is refused, so
# a hand-written description cannot put free text into an excerpt.
SERVICE_REF_RE = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?/[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
# The node tag GKE gives every node of a cluster and that each of its rules
# targets: `gke-<cluster name>-<first 8 hex of the cluster id>-node`. The name
# part can be cut short, so the cluster is matched on the id alone.
CLUSTER_ID_PREFIX_CHARS = 8
GKE_NODE_TAG_RE = re.compile(rf"gke-(?P<cluster>[a-z0-9-]+)-(?P<id>[0-9a-f]{{{CLUSTER_ID_PREFIX_CHARS}}})-node")
# The cluster field the node tag's id comes from.
CLUSTER_ID_FIELD = "id"
# What the orphaned-rule check cannot tell, named in its excerpt. A Shared VPC
# host's rules are never decided (ORPHAN_XPN_HOST), so the clusters that can
# own a decided rule are its own project's, all of which were listed.
# `{templates}` is ORPHAN_TEMPLATES_CLAUSE, or "" when the project id cannot be
# printed as one.
ORPHAN_BLIND_SPOT = (
    "the rule is judged by its GKE name and node tag, so a rule a person named like GKE's reads as GKE's; "
    "the verdict holds for the clusters and instances listed when the run read them, and instance templates "
    "are not read, so a managed instance group scaled to zero whose template carries the tag is not seen"
    "{templates}; confirm before deleting the rule"
)
# The read that lists the templates the collector does not: the rule's project
# and its dead node tag(s), one tag bare or several as gcloud's `=(a,b)`
# any-of list (`gcloud topic filters`).
ORPHAN_TEMPLATES_CLAUSE = " (`{command}` lists those templates{rest})"
# How many dead tags the command names; the rest are counted. Fewer are named,
# down to none, when the excerpt would pass EXCERPT_CHARS_CAP, so `finish`
# (trim_excerpt) never cuts the command or the closing "confirm" clause.
MAX_TEMPLATE_TAGS = 3
# fleet-audit's audit_report.MAX_EXCERPT_CHARS; each script ships standalone,
# so the test suite pins the copy.
EXCERPT_CHARS_CAP = 2000
TEMPLATE_TAGS_REST = " for {named} of its {total} dead tags; list the other {rest} the same way"
TEMPLATES_LIST_ARGV = (GCLOUD, "compute", "instance-templates", "list")
TEMPLATE_TAGS_FILTER = "--filter=properties.tags.items={tags}"
TEMPLATE_TAGS_ANY_OF = "({tags})"
TEMPLATE_TAGS_SEPARATOR = ","
# A project id the excerpt's command can name (agents/platform/scripts/
# autonomy_target.py GKE_PROJECT_ID_RE). A domain-scoped id (`example.com:p`)
# is left out of the command rather than quoted into it.
PROJECT_ID_RE = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
# A partial or failed instances read can leave out a VM that carries the tag.
ORPHAN_INSTANCES_UNREAD = "the instances read was partial or failed in {projects}, so a VM there can carry the tag"
# The carrier labels in ORPHAN_TAG_CARRIED.
CARRIER_INSTANCE = "instance {name}"
CARRIER_INSTANCE_PROJECT = " ({project})"
CARRIER_CLUSTER = "cluster {ref}"
CARRIER_NODE_POOL = "node pool {ref}/{pool}"
# What follows the named carriers when there are more.
MORE_SUFFIX = ", +{count} more"
# The listing fields the carrier read walks.
INSTANCE_TAGS_FIELD = "tags"
TAG_ITEMS_FIELD = "items"
NODE_POOLS_FIELD = "nodePools"
NODE_POOL_CONFIG_FIELD = "config"
NODE_POOL_TAGS_FIELD = "tags"
AUTO_CONFIG_FIELD = "nodePoolAutoConfig"
AUTO_NETWORK_TAGS_FIELD = "networkTags"
AUTO_TAGS_FIELD = "tags"
# Why a rule that names no live cluster is still undecided.
ORPHAN_FLEET_INCOMPLETE = "the run did not read every project in scope"
ORPHAN_CLUSTERS_UNREAD = "the clusters read failed or was partial in {projects}"
ORPHAN_IDS_UNREAD = "the clusters listing of {projects} carries no cluster id"
# A rule whose dead tag a live VM or node pool still carries is in use: GKE
# can have kept the tag on a node pool (a blue/green move, a cloned template),
# and a person can give it to a VM.
ORPHAN_TAG_CARRIED = "its target tag is still carried by {carriers}"
# How many carriers that reason names before it summarises the rest.
MAX_NAMED_TAG_CARRIERS = 3
# A rule created after the run began can belong to a cluster the run's
# clusters read did not yet return.
ORPHAN_CREATED_DURING_RUN = "the rule was created at {created}, after the run began at {started}"
# A creationTimestamp the collector could not read: the rule's age is unknown.
ORPHAN_CREATED_UNREAD = "the rule's creationTimestamp {created!r} could not be read"
ORPHAN_SHARED_NETWORK = "its network is shared with {projects}, whose host can serve projects outside the scope"
ORPHAN_XPN_HOST = (
    "this project is a Shared VPC host, so its GKE rules can serve clusters in service projects "
    "the scope does not hold"
)
ORPHAN_XPN_UNREAD = "whether this project is a Shared VPC host could not be read: {error}"
ORPHAN_DECLARED_HOST = (
    "this project is a declared Shared VPC host, so its GKE rules serve clusters in its service projects"
)
# The project read that says whether a project is a Shared VPC host. It needs
# compute.projects.get, which roles/compute.viewer holds.
XPN_STATUS_FORMAT = "--format=json(xpnProjectStatus)"
XPN_STATUS_FIELD = "xpnProjectStatus"
XPN_HOST = "HOST"
# The excerpt clause naming the Service(s) GKE wrote a rule for, read from the
# rule's description (`owning_service`). SOP §2.6, §2.8 and §2.9 quote it.
SERVICE_CLAUSE = "; {subject} written by GKE for Service(s) {services}"
# Its subject in the §2.6 and §2.9 excerpts, where it is the finding's own rule,
# and in the §2.8 excerpt, where it is the allows the DENY shadows.
SERVICE_SUBJECT_RULE = "the rule"
SERVICE_SUBJECT_SHADOWED = "the shadowed allow(s)"
# The excerpt clause that says which way a flagged rule would act on a VM that
# later carries its tag; the impact is one line for the check, so the
# direction is here.
ORPHAN_ALLOW_CLAUSE = "it is an allow, so a VM that later carries the tag is opened to what it allows"
ORPHAN_DENY_CLAUSE = "it is a DENY, so a VM that later carries the tag loses the traffic it denies"
# The creationTimestamp form gcloud prints, offset included.
TIMESTAMP_ZULU = "Z"
UTC_OFFSET = "+00:00"
# The hand check names the clusters read with the two fields a dead tag can
# still sit in (tag_carriers): each project that can use the rule's network,
# for a host each one `shared-vpc list-associated-resources` names, which the
# install may not read.
UNDECIDED_ORPHAN_LIMITATION = (
    "firewall-orphaned-cluster-rule could not decide {count} GKE rule(s) whose target node tags "
    "name no cluster the audit read; confirm by hand that the cluster is gone: in each project that can "
    "use the rule's network, `gcloud container clusters list --project=<each> "
    "'--format=json(name,location,id,nodePools,nodePoolAutoConfig)'` lists no cluster whose id starts "
    "with the tag's 8 hex characters, and no nodePools[].config.tags or "
    "nodePoolAutoConfig.networkTags.tags carries the tag: {names}"
)
# SOP 2.10: a per-Service rule GKE wrote for a LoadBalancer Service that no
# longer exists in the cluster the rule targets. GKE deletes those rules with
# the Service, except where the delete is refused: on a Shared VPC whose host
# does not grant it firewall rights, the controller raises a "firewall change
# needed" event and lets the Service go (cloud-provider-gcp
# providers/gce/gce_loadbalancer_external.go `ensureExternalLoadBalancerDeleted`,
# gce_loadbalancer_internal.go `ensureInternalLoadBalancerDeleted`; ingress-gce
# pkg/l4/resources/l4.go `deleteFirewall` on a `FirewallXPNError`).
SERVICE_RULE_CHECK_SLUG = "firewall-orphaned-service-rule"
# The rules that always carry a Service-naming description when GKE wrote
# them: cloud-provider-gcp's `k8s-fw-<lb>` and `k8s-fw-<lb>-deny`
# (`MakeFirewallName`, `makeFirewallDescription`) and ingress-gce's `k8s2-*`
# (`MakeL4LBFirewallDescription`). One of these with no such description is a
# rule the run cannot attribute, not a rule that names no Service. The L7 rule
# `k8s-fw-l7--<uid>` shares the prefix but describes itself in plain text and
# serves every Ingress of its cluster.
DESCRIBED_SERVICE_RULE_PREFIXES = ("k8s-fw-", "k8s2-")
L7_RULE_PREFIX = "k8s-fw-l7-"
# The Services read of a cluster a per-Service rule targets: one paged raw
# list (collector_run.paged_list, the shape command_policy's
# KUBECTL_RAW_COLLECTIONS admits), addressed by the cluster's GKE context name,
# which the credential-proxy shim resolves without a kubeconfig file of ours.
SERVICES_RESOURCE = "services"
GKE_CONTEXT_FORMAT = "gke_{project}_{location}_{name}"
KUBECTL_CONTEXT_FLAG = "--context"
# One page's ceiling: one broker admission wait and one kubectl run, with a margin.
SERVICES_PAGE_TIMEOUT_SECONDS = 125
# Why a per-Service rule was left undecided, one per input class (SOP 2.10).
# The description's value is never echoed: a hand-written description must not
# put free text into a note the worker reads and `finish` publishes.
SVC_UNDECIDED_BAD_REF = "its description's Service field is not a namespace/name"
SVC_UNDECIDED_NO_DESCRIPTION = "it is named like a GKE per-Service rule but carries no Service-naming JSON description"
SVC_UNDECIDED_NO_NODE_TAG = "it targets something other than GKE node tags only, so its cluster cannot be told"
# A rule none of whose node tags carries a listed cluster's id is 2.9's
# (a finding, a limitation or `checks_unevaluated` there), not this check's.
# These two are the mixed cases 2.9 does not cover.
SVC_UNDECIDED_PARTLY_LISTED = "its node tag {tag} names no listed cluster, though another of its tags does"
SVC_UNDECIDED_OTHER_NAME = "its node tag {tag} carries the id of listed cluster(s) {clusters} under another name"
# The transient form of the 2.9 case: while some clusters read failed, a rule
# whose tags name no listed cluster may be a live cluster's, so a previous
# finding on it is held rather than resolved.
SVC_UNDECIDED_UNLISTED_INCOMPLETE = "its node tags name no listed cluster, and {gap}"
SVC_CLUSTERS_UNREAD_GAP = "the clusters read failed or was partial in {projects}"
SVC_FLEET_INCOMPLETE_GAP = "the run did not read every project in scope"
SVC_IDS_UNREAD_GAP = "the clusters listing of {projects} carries no cluster id"
SVC_UNDECIDED_AMBIGUOUS = "its node tag {tag} matches more than one listed cluster ({clusters})"
SVC_UNDECIDED_SEVERAL_CLUSTERS = "it targets the nodes of more than one cluster ({clusters})"
SVC_UNDECIDED_NETWORK_UNKNOWN = "the clusters listing gave cluster {cluster} no network to tie the rule to"
SVC_UNDECIDED_OTHER_NETWORK = "it is on network {rule_network}, and cluster {cluster} is on {cluster_network}"
# The tail of a `_network_key` built from no network reference at all.
NETWORK_KEY_EMPTY_TAIL = "/networks/"
SVC_UNDECIDED_EXCLUDED = "cluster {cluster} is excluded by spec.scope.exclude.clusters, so its Services are not read"
SVC_UNDECIDED_SERVICES_UNREAD = "the Services of cluster {cluster} could not be read: {error}"
# The `notes` sentence for the undecided rules whose class lasts as long as the
# rule does: not a coverage gap, because a limitation would pin the daily run
# partial for good. A failed read, a rule created during the run and an
# incomplete clusters view pass, so those go in `limitations` instead
# (SVC_UNDECIDED_LIMITATION), as any check's failed read does. Every undecided
# rule is under `noted_objects`, so a previous finding on one is carried
# rather than resolved.
SVC_UNDECIDED_NOTE = (
    "firewall-orphaned-service-rule could not decide {count} per-Service firewall rule(s), so none of them is "
    "reported: {named}"
)
# Named in the sentence, which `finish` cuts at its note ceiling;
# `noted_objects` lists every one.
SVC_UNDECIDED_LIMITATION = (
    "firewall-orphaned-service-rule could not decide {count} per-Service firewall rule(s) this run, so none of "
    "them is reported: {named}"
)
MAX_NAMED_UNDECIDED_SERVICE_RULES = 5
MORE_UNDECIDED_SUFFIX = "; and {count} more"
NOTED_OBJECTS_KEY = "noted_objects"
# The type of the Services whose firewall rules GKE writes: a Service changed
# to another type leaves its rules behind through the same refused delete.
LOAD_BALANCER_SERVICE_TYPE = "LoadBalancer"
# The keys of a Services read, of a 2.10 hit beyond `emit`'s, and of
# FIREWALL_READS's entry for this check.
SERVICES_KEY = "services"
SERVICES_COMMAND_KEY = "command"
SERVICES_ERROR_KEY = "error"
SERVICES_DIGEST_KEY = "digest_text"
SERVICES_SECONDS_KEY = "seconds"
HIT_CLUSTER_PROJECT_KEY = "cluster_project"
HIT_SERVICES_COMMAND_KEY = "services_command"
SERVICE_RULE_READS_KEY = "service_rule_reads"
# Between the ports of one protocol in `_rule_traffic`'s phrase (`tcp:80,tcp:443`).
PORT_SEPARATOR = ","
# What every 2.10 excerpt says about where the rule came from and what the
# check cannot see.
SVC_ORPHAN_HEAD = "written by GKE for Service {service} on cluster {cluster}, which has no such Service"
SVC_ORPHAN_CAUSE = (
    "GKE deletes a Service's firewall rules with the Service unless the delete is refused, as on a Shared VPC "
    "host where it holds no firewall rights"
)
SVC_ORPHAN_HOST_CLAUSE = "the rule is in network project {project}, not in the cluster's project {cluster_project}"
SVC_ORPHAN_BLIND_SPOT = (
    "a Service re-created under the same name hides its predecessor's rule, and a rule a person named and "
    "described like GKE's reads as GKE's; confirm the Service is gone before deleting the rule"
)
SVC_CREATED_CLAUSE = "created {created}"
SVC_UNKNOWN_CREATION = "at an unknown time"
SVC_DISABLED_CLAUSE = "the rule is disabled"
SVC_UNREADABLE_NETWORK = "an unreadable network"
# The pieces of `_rule_traffic`'s phrase.
SVC_VERB_ALLOWS = "allows"
SVC_VERB_DENIES = "denies"
SVC_ALL_PROTOCOLS = "all"
SVC_NO_SOURCE_RANGE = "no source range"
SVC_NO_TRAFFIC = "nothing"
SVC_TO_NODES = "its nodes"
SVC_TO_NODE_DESTINATIONS = "{destinations} on its nodes"
# 2.10's impact, keyed by (the rule denies, the rule is disabled): a leftover
# DENY admits nothing, and a disabled rule does nothing until re-enabled. Each
# hit carries its own arm's sentence, marked `impact_authoritative` so that
# `finish` keeps it over a rewrite (audit_report.adopt_arm_impact).
SVC_ORPHAN_IMPACTS = {
    (False, False): (
        "A firewall rule left by a deleted Service still admits that Service's ports and sources to the "
        "cluster's nodes, for whatever listens there next."
    ),
    (True, False): (
        "A deny rule left by a deleted Service still blocks the traffic it names to the cluster's nodes, so a "
        "later Service on the same address or ports can be refused traffic by a rule nothing in the cluster "
        "accounts for."
    ),
    (False, True): (
        "A disabled firewall rule left by a deleted Service admits nothing now, but re-enabling it would admit "
        "that Service's ports and sources to the cluster's nodes, for whatever listens there next."
    ),
    (True, True): (
        "A disabled deny rule left by a deleted Service blocks nothing now, but re-enabling it would block the "
        "traffic it names to the cluster's nodes, refusing a later Service on the same address or ports."
    ),
}
IMPACT_AUTHORITATIVE_KEY = "impact_authoritative"
# Appended for a DENY with `destinationRanges`, which counts at an instance only
# through the instance's own IPv4 addresses (`_destination_match`). An external
# passthrough Network Load Balancer's probes keep the load balancer's IP as their
# destination, the address GKE's `k8s-fw-<hash>-deny` rules name, so they are
# not matched; nor is an IPv6 destination range.
HC_SHADOW_DESTINATION_BLIND_SPOT = (
    "destination ranges are matched against each instance's internal IPv4 address and alias IP ranges, "
    "not against a load balancer's IP, so a passthrough Network Load Balancer's probes, "
    "which keep the load balancer's IP as their destination, are not measured, nor are IPv6 destination ranges"
)
# `_destination_match` results: an address of the instance inside a range, or
# only part of an alias IP range overlapping one.
DESTINATION_MATCH_FULL = "full"
DESTINATION_MATCH_PARTIAL_ALIAS = "partial-alias"
# Appended to the excerpt for the instances a DENY reaches only through part of
# an alias IP range: which Pod IPs hold a backend is not read.
HC_SHADOW_PARTIAL_ALIAS_NOTE = (
    "{names} match only because a destination range overlaps part of an alias IP range, which may hold no backend"
)
DNS_CACHE_CHECK_SLUG = "missing-nodelocal-dnscache"
# What the DNS cache check calls its read in a limitation.
DNS_CACHE_READ = "Cluster add-ons"
DNS_CACHE_EXCERPT = "addonsConfig.dnsCacheConfig.enabled is not true on a Standard cluster"
# `networkConfig.dnsConfig.clusterDns` on a cluster that uses Cloud DNS for GKE: once
# its nodes are re-created, its Pods resolve at the metadata address, so no lookup
# crosses kube-dns or conntrack.
CLOUD_DNS_PROVIDER = "CLOUD_DNS"
# A project with the Kubernetes Engine API off holds no cluster to read.
DNS_CACHE_NO_GKE_REASON = "the Kubernetes Engine API is not enabled in this project, so it holds no cluster"
# A declared Shared VPC host outside the sweep: the install holds
# roles/compute.viewer there and no cluster read, so the cluster check does not
# apply. Its clusters, if any, are audited when the host is also in `projects`.
DNS_CACHE_NETWORK_HOST_REASON = (
    "a declared Shared VPC host read for its Compute objects only: the install holds no cluster read there; "
    "name it in spec.scope.projects to audit its own clusters"
)
# The limitation on a project target whose clusters sit on a Shared VPC host
# the scope does not declare: that host's firewall rules were not read, and
# reading outside the declared scope is what the scope boundary forbids.
UNDECLARED_NETWORK_HOST_LIMITATION = (
    "{count} cluster(s) here use a Shared VPC network in {host}, which this run did not read, so its firewall "
    "rules were not measured; unless spec.scope excludes it or the install cannot read it, declare it in "
    "spec.scope.sharedVpcHosts: {clusters}"
)
# The reason a declared Shared VPC host's subnet goes unmeasured on its primary
# range: a run narrowed to one project reads no host (`collect_fleet`).
NETWORK_HOST_SUBNETS_UNSWEPT = (
    "{owner} is a declared Shared VPC host, and a run narrowed to one project does not sweep its subnets"
)
# A declared host's attached service projects, read with the call the Cluster
# Agent reconcile resolves `sharedVpcHosts` with (Compute `projects.getXpnResources`,
# which `roles/compute.viewer` on the host allows). `--project` names the host
# so a disabled-API refusal is attributed to it.
ATTACHED_RESOURCES_FORMAT = "--format=json(id,type)"
XPN_RESOURCE_TYPE_PROJECT = "PROJECT"
# The subnet sweep's clusters read, by role. A declared host does not get it:
# the install holds roles/compute.viewer there and no cluster read.
CLUSTERS_ROLE = "clusters"
# A declared host subnet's primary count covers the host's own reads and the
# service projects in the sweep. Any other attached project's use is missing,
# so the count is a floor, and the entry says whose use it lacks.
NETWORK_HOST_FLOOR_LIMITATION = (
    "subnet-ip-exhaustion counted this declared Shared VPC host subnet's primary range as a floor, without {who}"
)
NETWORK_HOST_OUTSIDE = "the use of {count} attached service project(s) outside this run's sweep: {names}"
NETWORK_HOST_UNREAD = (
    "the full use of {count} attached service project(s) whose VM, address or forwarding-rule reads failed or "
    "were partial: {names}"
)
NETWORK_HOST_UNLISTED = "any attached service project's use outside the sweep, because the attachment read failed: {error}"
NETWORK_HOST_FLOOR_EXCERPT = "a floor, without {who}"
# Between the parts of that "without" clause.
FLOOR_PART_JOINER = ", and "
# A declared host subnet's secondary range that no swept cluster reports on or
# names as its Services range, when every attached project in the sweep had
# its clusters read: no project in scope can be using it, and it may be a Pod
# range of the host's own clusters, which the install cannot read. A target
# note, not a limitation: the check's verdict on the ranges it measures
# stands, and a limitation would keep every such run partial.
NETWORK_HOST_RANGES_UNREAD = (
    "secondary range(s) {names} carry no Pod-range report from a cluster in this run's sweep; one that is a Pod "
    "range of {host}'s own clusters was not measured, since no cluster read is granted there (name it in "
    "spec.scope.projects to read them)"
)
# The same ranges when an attached project in the sweep (any swept project,
# when the attachment read failed) had its clusters read fail or come back
# partial: its clusters can take a Pod range here that was not measured, so
# this is a limitation naming that project.
NETWORK_HOST_RANGES_CLUSTERS_UNREAD = (
    "secondary range(s) {names} carry no Pod-range report, and the clusters read of {count} service project(s) "
    "attached to this host failed or was partial, so a Pod range their clusters take here was not measured: "
    "{projects}"
)
# The row error when an attachment listing holds a row with no readable id or type.
ATTACHED_ROW_UNREADABLE = "`{cmd}` returned a row this run cannot read: {row}"
# A target's non-gating note in the manifest (fleet-audit-collector-manifest.md
# §2: shown by `finish`, never counted as a coverage gap).
NOTES_KEY = "notes"
# The excerpt clause naming the addresses other projects' reads hold in a subnet.
SERVICE_PROJECT_USE = "{count} of them held by service project {project}"
# A listing with no `addonsConfig` says nothing about the add-on: unread, not off.
DNS_CACHE_UNDECIDED_LIMITATION = "{check} was not decided for {clusters}: the clusters listing does not report their add-ons"
# Between cluster names in that limitation; limitations themselves join with `; `.
CLUSTER_NAME_SEPARATOR = ", "
# The project target's limitation when the fleet pass measured its rules
# without the instances of other projects whose `instances list` failed.
FLEET_INSTANCES_UNREAD_LIMITATION = (
    "firewall-world-open-ingress and firewall-health-check-shadowed measured these rules without the instances of "
    "{count} other project(s), whose firewall or instance reads failed: {names}"
)
# The project target's limitation when its own `forwarding-rules list` failed
# and the firewall and instance reads passed: the check ran without the
# load-balancer path.
FORWARDING_UNREAD_LIMITATION = (
    "firewall-world-open-ingress did not measure the load-balancer path on this "
    "project, because the `forwarding-rules list` read failed"
)
# The project target's limitation when the fleet pass measured its rules
# without the forwarding rules of other projects.
FLEET_FORWARDING_UNREAD_LIMITATION = (
    "firewall-world-open-ingress measured these rules without the forwarding rules "
    "of {count} other project(s), whose `forwarding-rules list` read failed: {names}"
)
# The project target's limitation when `firewall-default-deny-missing-gke-rules`
# ran without `routers list`, `forwarding-rules list`, or `backend-services list`.
DEFAULT_DENY_ROUTERS_UNREAD_LIMITATION = (
    "firewall-default-deny-missing-gke-rules did not measure Google API VIP egress "
    "on this project, because the `routers list` read failed"
)
DEFAULT_DENY_LB_UNREAD_LIMITATION = (
    "firewall-default-deny-missing-gke-rules did not measure the load-balancer "
    "health-check path in full on this project, because {reads} failed"
)
FLEET_DEFAULT_DENY_UNREAD_LIMITATION = (
    "firewall-default-deny-missing-gke-rules measured these clusters without the "
    "firewall, router, or load-balancer reads of {count} other project(s) whose reads failed: {names}"
)
# The project target's limitation when `firewall-default-deny-missing-gke-rules`
# sees forwarding rules or backend services in scope without `network` or
# `subnetwork` (such as external load balancers) while evaluating a cluster on
# a non-`default` VPC network.
DEFAULT_DENY_UNATTRIBUTED_LB_LIMITATION = (
    "firewall-default-deny-missing-gke-rules could not attribute {count} forwarding rule(s) "
    "or backend service(s) without `network` or `subnetwork` to non-`default` VPC cluster(s) "
    "({clusters}), so confirm external load-balancer health-check coverage by hand: {names}"
)
ROUTERS_LIST_LABEL = "`routers list`"
FORWARDING_RULES_LIST_LABEL = "`forwarding-rules list`"
BACKEND_SERVICES_LIST_LABEL = "`backend-services list`"
# The project target's limitation for a rule that opens a management port to
# the internet and reaches no instance the audit can see, where an instance
# the audit cannot see can get the rule: a target-scoped rule whose target no
# visible instance carries, or a rule without a target on a network that holds
# a GKE Autopilot cluster.
UNDECIDED_FIREWALL_LIMITATION = (
    "firewall-world-open-ingress could not decide {count} rule(s) that open a "
    "management port to the internet and reach no instance visible to the audit "
    "identity, which does not see GKE Autopilot nodes; confirm by hand that no "
    "instance gets the rule: {names}"
)
# The project target's limitation for a DENY that shadows a health-check allow
# whose target no instance visible to the audit identity carries, or that has
# no target on a network holding a GKE Autopilot cluster or whose clusters
# could not be read.
UNDECIDED_HC_SHADOW_LIMITATION = (
    "firewall-health-check-shadowed could not decide {count} DENY rule(s) that shadow a "
    "health-check allow reaching no instance visible to the audit identity, which does not "
    "see GKE Autopilot nodes, on a network whose clusters may hold such nodes; confirm by "
    "hand that no load balancer backend gets the rules: {names}"
)
# The load-balancing scheme of an external passthrough Network Load Balancer.
# It keeps the load balancer IP as the destination of each packet, so the VPC
# firewall applies to the backends with that IP as the destination.
EXTERNAL_PASSTHROUGH_SCHEME = "EXTERNAL"
# The forwarding rule protocols that carry TCP to the backends.
PASSTHROUGH_TCP_PROTOCOLS = ("TCP", "L3_DEFAULT")
# The `target` of a passthrough forwarding rule names one of these. A proxy
# target (`targetTcpProxies`, `targetSslProxies`, an HTTP proxy) ends the
# connection at Google, so the backends never get the load balancer IP.
PASSTHROUGH_TARGET_MARKERS = ("/targetPools/", "/targetInstances/")
# The excerpt clause for an instance named through a load balancer.
LOAD_BALANCER_PATH_NOTE = (
    "an instance named through a load balancer is in the rule's target; the "
    "collector does not read the load balancer's backends"
)
# The instance fields that the firewall check reads. The projection keeps each
# stored instance small for the fleet pass.
FIREWALL_INSTANCES_FORMAT = "--format=json(name,selfLink,zone,status,networkInterfaces,tags,serviceAccounts)"
# The status an instance has when the read gives none.
INSTANCE_RUNNING = "RUNNING"
# The instance states that can accept a connection now or soon. An instance in
# any other state, such as TERMINATED, accepts no connection.
LIVE_INSTANCE_STATUSES = (INSTANCE_RUNNING, "STAGING", "PROVISIONING", "REPAIRING")
# The key that records the project of each stored instance. Only this module
# reads it.
ORIGIN_PROJECT_KEY = "_origin_project"
# The excerpt clause that names what the firewall check does not read.
FIREWALL_POLICY_BLIND_SPOT = "network firewall rules only; firewall policies were not read"
# The project target's limitation for one check whose read failed.
UNREAD_CHECK_LIMITATION = "{check} could not be evaluated on this project: {error}"
# The `--check` value that runs the project-level checks. `psc-routing-deadlock`
# was this flag's value when PSC was the only project-level check here, and the
# value is kept so a caller that passes it still runs PSC, now beside the rest.
PROJECT_CHECKS_CHOICE = PSC_CHECK_SLUG

# Cloud NAT's documented per-VM dynamic port ceiling, applied when `routers
# list` omits the field, which it does for any NAT that never overrode it.
DEFAULT_MAX_PORTS_PER_VM = 65536
# SOP 2.2: a VM drawing this share of its gateway's port ceiling is flagged.
NAT_PORT_RATIO_FLOOR = 0.8
NAT_AUTO_ONLY = "AUTO_ONLY"
# A VPC's MTU when nobody set one; `networks list` omits `mtu` for every
# network still on it, and absence is a value to compare, not a gap.
DEFAULT_NETWORK_MTU = 1460
PEERING_ACTIVE = "ACTIVE"
# Where a network reference starts carrying meaning: everything before it in a
# selfLink is API-version boilerplate two equal networks can disagree about.
NETWORK_URL_PROJECT_MARKER = "projects/"
# GCP's implicit default Cloud Armor rule, which every policy carries.
CLOUD_ARMOR_DEFAULT_RULE_PRIORITY = 2147483647
# A backend service whose name carries one of these is not production, and
# SOP 2.5's Do-NOT-flag limb excludes it.
NON_PRODUCTION_TOKENS = ("test", "staging", "stage", "dev", "sandbox", "qa")
# The separators that split a backend name into tokens.
NAME_TOKEN_SEPARATORS = re.compile(r"[^a-z0-9]+")
DIGITS = "0123456789"
# The two source ranges that mean "every host on the internet", one per
# address family: a rule or a deny covers a family only through its own range.
WORLD_IPV4_RANGE = "0.0.0.0/0"
WORLD_IPV4_NETWORK = ipaddress.IPv4Network(WORLD_IPV4_RANGE)
WORLD_IPV6_RANGE = "::/0"
WORLD_SOURCE_RANGES = (WORLD_IPV4_RANGE, WORLD_IPV6_RANGE)
# The `version` that `ipaddress` gives an IPv4 address.
IPV4_VERSION = 4
# The address families `_destination_match` matches a DENY's destination
# ranges in. A DENY with destination ranges blocks only the probes of these
# families that it also has a destination range in (`_blocked_probes`).
MATCHED_DESTINATION_VERSIONS = frozenset({IPV4_VERSION})
# `IPProtocol` values that carry TCP: `all` is every protocol, and the API
# accepts the IANA number in place of the name.
TCP_PROTOCOL_TOKENS = ("tcp", "6", "all")
INGRESS = "INGRESS"
EGRESS = "EGRESS"
DEFAULT_NETWORK_NAME = "default"
DEFAULT_DENY_GKE_CHECK_SLUG = "firewall-default-deny-missing-gke-rules"
# SOP 2.9: control-plane-to-node TCP ports required on a default-deny VPC
# (admission webhooks on 443, 8443, 9443 and kubelet / metrics-server on 10250).
GKE_CONTROL_PLANE_REQUIRED_PORTS = (443, 8443, 9443, 10250)
# SOP 2.9: GCP load-balancer health-check probe ranges GKE nodes must allow on
# TCP when the network has an active load-balancer forwarding rule or backend
# service.
GKE_HEALTH_CHECK_PROBE_RANGES = ("35.191.0.0/16", "130.211.0.0/22")
GKE_HEALTH_CHECK_PROBE_NETWORKS = tuple(ipaddress.ip_network(r) for r in GKE_HEALTH_CHECK_PROBE_RANGES)
# Ports that qualify a broad source-range rule (e.g. 0.0.0.0/0) as covering
# load-balancer health checks, so a rule denying or allowing only tcp:22 (SSH)
# or tcp:10255 (exkubelet) is not read as a health-check rule.
GKE_DEFAULT_HEALTH_CHECK_PORTS = (80, 443, 8080, 10256)
GKE_NODEPORT_RANGE = (30000, 32767)
# SOP 2.9: Private Google Access (private.googleapis.com) and Restricted Google
# Access (restricted.googleapis.com) VIP ranges on tcp:443 required for private
# image pulls when a private-node cluster has no regional Cloud NAT gateway.
GOOGLE_API_PGA_VIP_RANGE = "199.36.153.8/30"
GOOGLE_API_RESTRICTED_VIP_RANGE = "199.36.153.4/30"
GOOGLE_API_VIP_RANGES = (GOOGLE_API_PGA_VIP_RANGE, GOOGLE_API_RESTRICTED_VIP_RANGE)
GOOGLE_API_VIP_NETWORKS = tuple(ipaddress.ip_network(r) for r in GOOGLE_API_VIP_RANGES)
GOOGLE_API_HTTPS_PORT = 443
GKE_NODE_TAG_PREFIX = "gke-"
# GKE auto-generated node tag suffix after `gke-<cluster-name>-`: an 8-hex-char
# cluster/pool hash followed by `-node` (e.g. `gke-prod-1a2b3c4d-node`), or a
# trailing `-node` / `-nodes` token without a second hyphenated cluster segment.
GKE_AUTO_NODE_TAG_SUFFIX_RE = re.compile(r"^(?:[0-9a-f]{4,16}-)?nodes?$")
GKE_GENERIC_NODE_TAGS = ("gke-node", "gke-nodes")
DEFAULT_SERVICE_ACCOUNT = "default"
# GCP's `priority` when a firewall rule does not set one.
DEFAULT_FIREWALL_PRIORITY = 1000
# Ports whose service admits a caller on a credential, so opening one to the
# internet makes that credential the whole perimeter. Deliberately not 80 or
# 443: GKE opens those for every LoadBalancer Service on purpose.
MANAGEMENT_PORTS = {
    22: "SSH",
    1433: "MSSQL",
    2379: "etcd",
    2380: "etcd-peer",
    3306: "MySQL",
    3389: "RDP",
    5432: "PostgreSQL",
    6379: "Redis",
    9200: "Elasticsearch",
    10250: "kubelet",
    27017: "MongoDB",
}
# How many reachable instances an excerpt names before it summarises the rest.
MAX_NAMED_EXPOSED_INSTANCES = 3
PERCENT = 100

SEVERITY = {
    NAT_CHECK_SLUG: "critical",
    PSC_CHECK_SLUG: "major",
    MTU_CHECK_SLUG: "major",
    ARMOR_CHECK_SLUG: "minor",
    FIREWALL_CHECK_SLUG: "critical",
    HC_SHADOW_CHECK_SLUG: "major",
    DNS_CACHE_CHECK_SLUG: "minor",
    ORPHAN_CHECK_SLUG: "minor",
    SERVICE_RULE_CHECK_SLUG: "minor",
    DEFAULT_DENY_GKE_CHECK_SLUG: "major",
}
IMPACT = {
    NAT_CHECK_SLUG: (
        "VMs that exhaust their NAT port allocation see new outbound connections silently fail, "
        "which for a GKE node means pods lose egress with no error at the workload layer."
    ),
    PSC_CHECK_SLUG: (
        "Traffic aimed at this Private Service Connect endpoint cannot reach its target service; "
        "consumers see connection failures with no signal at the VPC layer."
    ),
    MTU_CHECK_SLUG: (
        "Packets crossing this peering at the larger MTU get fragmented or dropped, which shows up "
        "as intermittent, hard-to-diagnose latency and retransmits rather than a clean failure."
    ),
    ARMOR_CHECK_SLUG: (
        "A preview-mode rule on a production backend logs matches without enforcing them, so the "
        "WAF looks like it is protecting traffic it is only observing; conflicting priorities make "
        "the effective policy unpredictable."
    ),
    FIREWALL_CHECK_SLUG: (
        "Any host on the internet can open a TCP connection to these ports on the instances named, "
        "so whatever authenticates on the far side of the port is the entire perimeter."
    ),
    HC_SHADOW_CHECK_SLUG: (
        "Health-check probes to the instances named are dropped on these ports, so a load balancer "
        "whose backends they are marks them unhealthy and stops sending them traffic, with no error "
        "at the workload layer."
    ),
    DNS_CACHE_CHECK_SLUG: (
        "Every Pod DNS lookup goes to the kube-dns ClusterIP and takes a conntrack entry on its node, "
        "so lookups slow down under load and are dropped when the table fills."
    ),
    ORPHAN_CHECK_SLUG: (
        "The rule outlived the cluster whose nodes it targets: no VM or node pool the audit read carries "
        "its tag, but it still applies to any VM that later carries the tag, and nothing will remove it."
    ),
    # The fallback, true of an allow and a deny rule alike: each hit carries
    # its own arm's sentence (SVC_ORPHAN_IMPACTS).
    SERVICE_RULE_CHECK_SLUG: (
        "A firewall rule left by a deleted Service still targets the cluster's nodes, and no Service accounts "
        "for the traffic it admits or blocks."
    ),
    DEFAULT_DENY_GKE_CHECK_SLUG: (
        "Default-deny firewall rules on this cluster's VPC block required GKE control-plane, "
        "health-check, or Google API VIP traffic, so admission webhooks, metrics-server, "
        "load-balancer probes, or private image pulls fail."
    ),
}


def run_cmd(cmd: list[str], timeout: int = GCLOUD_TIMEOUT_SECONDS) -> tuple[int, str, str]:
    """Runs a shell command with a timeout and returns (rc, stdout, stderr)."""
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout)
        return res.returncode, res.stdout, res.stderr
    except subprocess.TimeoutExpired:
        return -1, "", f"Command timed out after {timeout} seconds"
    except Exception as e:
        return -1, "", str(e)


def project_flag_value(cmd: list[str]) -> str | None:
    """The project a gcloud argv names with `--project <id>` or `--project=<id>`."""
    for i, arg in enumerate(cmd):
        if arg == PROJECT_FLAG and i + 1 < len(cmd):
            return cmd[i + 1]
        if arg.startswith(f"{PROJECT_FLAG}="):
            return arg.split("=", 1)[1]
    return None


def refusal_names_project(project: str, stderr: str) -> tuple[bool, str]:
    """Whether an API-disabled refusal is `project`'s own, with why when it is not.

    Only the project's own refusal means it holds nothing to audit. One naming
    another project -- the credential's quota project -- says nothing about this
    one, and read as empty it would drop the project from both `scope.clusters`
    and `scope.skipped`. A refusal naming no project, or one whose number cannot
    be compared with this project's, is a failed read.
    """
    numbers = set(REFUSED_PROJECT_NUMBER_RE.findall(stderr))
    if not numbers:
        if re.search(rf"\b(?i:projects?)[ /]['\"\[]?{re.escape(project)}(?![\w-])", stderr):
            return True, ""
        return False, f"the refusal does not name {project!r}"
    if project not in PROJECT_NUMBERS:
        PROJECT_NUMBERS[project] = run_cmd([*PROJECT_DESCRIBE_CMD, project, PROJECT_NUMBER_FORMAT])
    rc, stdout, err = PROJECT_NUMBERS[project]
    if rc != 0:
        return False, (
            f"`gcloud projects describe {project}` failed (rc={rc}), so the refusal's project number "
            f"could not be compared: {(err or '').strip()[:ERROR_EXCERPT_CHARS] or 'no stderr'}"
        )
    if numbers == {stdout.strip()}:
        return True, ""
    return False, f"the API is off in a project other than {project!r}, such as a quota project"


def run_gcloud_json(
    cmd: list[str], warnings: list[str] | None = None
) -> tuple[list[dict] | dict | str | None, str | None]:
    """Runs a gcloud command and parses JSON output safely.

    Returns (API_DISABLED, None) only for a refusal naming the `--project` the
    command reads; any other failure returns (None, error_message). A caller
    passing `warnings` gets a successful read's stderr appended to it, which is
    where gcloud says a listing is incomplete.
    """
    parsed, error, _stdout, _seconds = read_gcloud_json(cmd, warnings)
    return parsed, error


def read_gcloud_json(
    cmd: list[str], warnings: list[str] | None = None
) -> tuple[list[dict] | dict | str | None, str | None, str, float]:
    """`run_gcloud_json`'s answer plus the raw stdout and the seconds the read
    took, which the manifest's `commands` record digests and sums."""
    started = time.monotonic()
    rc, stdout, stderr = run_cmd(cmd)
    seconds = time.monotonic() - started
    if rc != 0:
        project = project_flag_value(cmd)
        if project and any(marker in (stderr or "") for marker in API_DISABLED_MARKERS):
            ours, why_not = refusal_names_project(project, stderr)
            if ours:
                return API_DISABLED, None, "", seconds
            stderr = f"{stderr.strip()} ({why_not})"
        sys.stderr.write(f"gcloud command failed ({rc}): {' '.join(cmd)}\n{stderr}\n")
        return None, f"{' '.join(cmd)} failed ({rc}): {stderr.strip()}", "", seconds
    if warnings is not None and (stderr or "").strip():
        warnings.append(stderr.strip())
    if not stdout.strip():
        return [], None, stdout, seconds
    try:
        return json.loads(stdout), None, stdout, seconds
    except Exception as e:
        sys.stderr.write(f"Error parsing gcloud output from {' '.join(cmd)}: {e}\n")
        return None, f"{' '.join(cmd)} returned unparsable JSON: {e}", "", seconds


def _normalise_project_id(project: str, listing_errors: list[str] | None = None) -> str | None:
    """Resolves a numeric project number (e.g. from spec.harness.projectId) to its projectId."""
    if not project.isdigit():
        return project
    rc, stdout, stderr = run_cmd([*PROJECT_DESCRIBE_CMD, project, PROJECT_ID_FORMAT])
    if rc == 0 and stdout.strip():
        return stdout.strip()
    if listing_errors is not None:
        listing_errors.append(
            f"`gcloud projects describe {project}` rc={rc}: "
            f"{(stderr or '').strip()[:ERROR_EXCERPT_CHARS] or 'no stderr'}; "
            "numeric project could not be resolved to a projectId"
        )
    return None


def get_target_projects(cli_project: str | None = None, listing_errors: list[str] | None = None) -> list[str]:
    """Resolves all target GCP projects to audit.

    Everything that narrows or loses part of the fleet is appended to
    `listing_errors` when the caller passes one, and `main` turns each entry
    into a `project/UNENUMERATED_PROJECTS` skipped target so the run reads as
    partial rather than as the whole fleet:

    - `--project-id` narrows the scope on purpose and skips discovery;
    - `--scope-projects`, passed by the SOP from the fleet_scope tool, is the
      install's declared scope: swept as given, nothing listed, and a declared
      project the install could not read (`--scope-unread`) is the one note;
    - without either, a non-empty `MONITORED_PROJECT_IDS` narrows the scope on
      purpose and skips discovery;
    - a failed `gcloud projects list` leaves only the env/config project;
    - a listing that succeeds without naming the configured project is
      filtered rather than complete, as fleet_drift.py treats it.

    When discovery runs, the host project from `gcloud config get-value project`
    is always part of the scope, alongside any `GCP_PROJECT_ID`-style variable.
    """
    if cli_project and cli_project.strip():
        raw = cli_project.strip()
        # Refused before anything is read: a scoped sandbox without the flags
        # must not describe a project the worker named.
        if declared_scope.bare_override_refused():
            if listing_errors is not None:
                listing_errors.append(declared_scope.empty_error())
            return []
        resolved = _normalise_project_id(raw, listing_errors)
        project = resolved or raw
        # On the resolved id: a project number given here names the same
        # project the tool lists by id. A number the describe could not resolve
        # reaches the holder as digits, which it refuses under a declared scope
        # with the remedy, and lets through without one, as it always did, with
        # the describe failure already recorded.
        override_error = declared_scope.override_error(project)
        if override_error:
            if listing_errors is not None:
                listing_errors.append(override_error)
            return []
        if listing_errors is not None:
            listing_errors.append(SCOPED_RUN_NOTE.format(projects=project, source="`--project-id`"))
        return [project]
    if declared_scope.declared:
        # The declared scope the agent carried from the fleet_scope tool: the
        # sweep as given, nothing listed, the unread rows as the one note. A
        # declared scope with nothing readable sweeps nothing and says so,
        # rather than widening to the listing.
        if not declared_scope.projects:
            if listing_errors is not None:
                listing_errors.append(declared_scope.empty_error())
            return []
        if listing_errors is not None and declared_scope.note():
            listing_errors.append(declared_scope.note())
        return sorted(declared_scope.projects)

    env_projects = {os.environ.get(var, "").strip() for var in PROJECT_ENV_VARS} - {""}
    # Parsed before it is tested, so a blank or separator-only value reads as
    # unset rather than as an override that names nothing and skips discovery.
    monitored = set(os.environ.get(MONITORED_PROJECTS_ENV, "").replace(",", " ").split())
    if monitored:
        projects = {_normalise_project_id(p) or p for p in monitored | env_projects}
        if listing_errors is not None:
            listing_errors.append(
                SCOPED_RUN_NOTE.format(projects=", ".join(sorted(projects)), source=f"`{MONITORED_PROJECTS_ENV}`")
            )
        return sorted(projects)

    raw_projects = set(env_projects)
    rc, stdout, _ = run_cmd(list(CONFIG_PROJECT_CMD))
    if rc == 0 and stdout.strip():
        raw_projects.add(stdout.strip())
    projects = {
        resolved
        for p in sorted(raw_projects)
        if (resolved := _normalise_project_id(p, listing_errors)) is not None
    }

    rc, stdout, stderr = run_cmd(list(PROJECTS_LIST_CMD))
    if rc != 0 and listing_errors is not None:
        listing_errors.append(
            f"`gcloud projects list` rc={rc}: {(stderr or '').strip()[:ERROR_EXCERPT_CHARS] or 'no stderr'}; "
            "the scope fell back to the configured project"
        )
    if rc == 0:
        listed = {line.strip() for line in stdout.splitlines() if line.strip()}
        omitted = sorted(projects - listed)
        if omitted and listing_errors is not None:
            listing_errors.append(
                f"`gcloud projects list` rc=0 did not name {', '.join(omitted)}, so the listing is filtered"
            )
        projects |= listed

    return sorted(projects or raw_projects)


def subnet_commands(project_id: str) -> dict[str, list[str]]:
    """The reads the subnet-capacity sweep issues against one project, by role."""
    project = f"{PROJECT_FLAG}={project_id}"
    return {
        "subnets": [GCLOUD, "compute", "networks", "subnets", "list", project, SUBNETS_FORMAT],
        "clusters": [GCLOUD, "container", "clusters", "list", project, CLUSTERS_FORMAT],
        # The same read as the project target's firewall check, so one run
        # lists each project's instances once (`collect_fleet` shares it).
        "instances": [GCLOUD, "compute", "instances", "list", project, FIREWALL_INSTANCES_FORMAT],
        "addresses": [GCLOUD, "compute", "addresses", "list", project, ADDRESSES_FILTER, ADDRESSES_FORMAT],
        "forwarding_rules": [GCLOUD, "compute", "forwarding-rules", "list", project, FORWARDING_RULES_FORMAT],
    }


def host_subnet_commands(host: str) -> dict[str, list[str]]:
    """The subnet sweep's reads against a declared Shared VPC host: no cluster
    read, and the read naming its attached service projects."""
    cmds = {role: cmd for role, cmd in subnet_commands(host).items() if role != CLUSTERS_ROLE}
    cmds["attached"] = [GCLOUD, "compute", "shared-vpc", "list-associated-resources", host,
                        f"{PROJECT_FLAG}={host}", ATTACHED_RESOURCES_FORMAT]
    return cmds


def command_text(*cmds: list[str]) -> str:
    """The literal shell form of one or more argvs, joined the way a shell chains them."""
    return COMMAND_JOINER.join(shlex.join(cmd) for cmd in cmds)


def subnet_key(link: str, default_project: str) -> tuple[str, str, str] | None:
    """(project, region, subnet) from a subnet URL or partial path, or None when it names none.

    Keyed with the project so a VM in a Shared VPC service project, whose NIC
    names the host project's subnet, is never counted against a same-named
    subnet of its own project.
    """
    match = SUBNET_LINK_RE.search(link or "")
    if not match:
        return None
    project, region, subnet = match.groups()
    return project or default_project, region, subnet


def region_of_location(location: str) -> str:
    """The region a cluster `location` lies in: a zone loses its suffix, a region is itself."""
    match = ZONE_RE.fullmatch(location or "")
    return match.group(1) if match else location or ""


def _fraction(value: object) -> float | None:
    """A GKE utilization value as a float, or None when it is absent, unreadable or not in 0-1.

    `json.loads` accepts NaN and Infinity, and a range is flagged on
    `1 - utilization`, so anything but a finite fraction would read as clean.
    """
    try:
        fraction = float(value) if value is not None else None
    except (TypeError, ValueError):
        return None
    return fraction if fraction is not None and math.isfinite(fraction) and 0 <= fraction <= 1 else None


def _prefix(value: object) -> int | None:
    """A per-node Pod block prefix length, or None when it is absent, unreadable or not 0-32."""
    try:
        prefix = int(value) if value is not None else None
    except (TypeError, ValueError):
        return None
    return prefix if prefix is not None and 0 <= prefix <= IPV4_BITS else None


def pod_range_utilization(
    clusters: list, project_id: str, ranges: dict | None = None, services: set | None = None
) -> dict[tuple[str, str, str, str], dict]:
    """GKE's own Pod-range utilization, keyed by (project, region, subnet, range name).

    The key's project is the subnet's owner, which for a Shared VPC cluster is
    the host project rather than `project_id`, the project whose clusters list
    reported it. Pass `ranges` to merge into the reports of other projects.
    Every report naming a range counts -- the cluster default range, each node
    pool's range and each additional Pod range -- and the highest utilization
    wins. The per-node block prefix kept is the largest block (smallest prefix)
    any pool on the range takes, so "how many more nodes fit" errs low. A
    report whose utilization is not a finite fraction in 0-1 is kept in the
    range's `unreadable` list, and `utilization` stays None until a readable
    report arrives. A caller passing `services` gets each cluster's Services
    range added to it as (project, region, subnet, range name): GKE reports
    no utilization for one.
    """
    ranges = {} if ranges is None else ranges

    def record(key, raw, prefix, cluster, pool):
        if raw is None or key is None:
            return
        utilization = _fraction(raw)
        entry = ranges.get(key)
        if entry is None:
            entry = ranges[key] = {"utilization": None, "prefix": prefix, "cluster": cluster, "pool": pool,
                                   "project": project_id, "unreadable": []}
        if prefix is not None and (entry["prefix"] is None or prefix < entry["prefix"]):
            entry["prefix"] = prefix
        if utilization is None:
            # The utilization is the measurement: an unreadable one is named on
            # the subnet's entry rather than dropped.
            where = f"cluster {cluster}" + (f", node pool {pool}" if pool else "")
            entry["unreadable"].append(f"{raw!r} ({where})")
            return
        # A pool's report on a tie names more than the cluster default's does.
        if entry["utilization"] is None or (
            (utilization, pool is not None) > (entry["utilization"], entry["pool"] is not None)
        ):
            entry.update(utilization=utilization, cluster=cluster, pool=pool, project=project_id)

    for cluster in clusters:
        if not isinstance(cluster, dict):
            continue
        name = cluster.get("name", "")
        policy = cluster.get("ipAllocationPolicy") or {}
        pools = [p for p in cluster.get("nodePools") or [] if isinstance(p, dict)]
        bare_subnet = cluster.get("subnetwork", "")
        default_subnet = subnet_key((cluster.get("networkConfig") or {}).get("subnetwork", ""), project_id)
        if default_subnet is None:
            for pool in pools:
                pool_subnet = subnet_key((pool.get("networkConfig") or {}).get("subnetwork", ""), project_id)
                if pool_subnet and pool_subnet[2] == bare_subnet:
                    default_subnet = pool_subnet
                    break
        if default_subnet is None and bare_subnet:
            default_subnet = (project_id, region_of_location(cluster.get("location", "")), bare_subnet)

        def keyed(subnet, range_name):
            return (*subnet, range_name) if subnet and range_name else None

        services_key = keyed(default_subnet, policy.get("servicesSecondaryRangeName", ""))
        if services is not None and services_key:
            services.add(services_key)

        default_range = policy.get("clusterSecondaryRangeName", "")
        default_prefixes = [
            prefix for pool in pools
            if (pool.get("networkConfig") or {}).get("podRange", default_range) == default_range
            and (prefix := _prefix(pool.get("podIpv4CidrSize"))) is not None
        ]
        record(
            keyed(default_subnet, default_range),
            policy.get("defaultPodIpv4RangeUtilization"),
            min(default_prefixes, default=None),
            name,
            None,
        )
        for info in (policy.get("additionalPodRangesConfig") or {}).get("podRangeInfo") or []:
            if isinstance(info, dict):
                record(keyed(default_subnet, info.get("rangeName", "")), info.get("utilization"),
                       None, name, None)
        for pool in pools:
            net = pool.get("networkConfig") or {}
            pool_subnet = subnet_key(net.get("subnetwork", ""), project_id) or default_subnet
            record(keyed(pool_subnet, net.get("podRange", "")), net.get("podIpv4RangeUtilization"),
                   _prefix(pool.get("podIpv4CidrSize")), name, pool.get("name", ""))
    return ranges


def primary_ips_by_subnet(
    project_id: str, instances: list, addresses: list, forwarding_rules: list
) -> dict[tuple[str, str, str], set[str]]:
    """Unique internal IPv4 addresses per (project, region, subnet) from the three primary reads.

    A reserved address also bound to a VM or a forwarding rule is one address,
    so the sets dedupe by value.
    """
    used: dict[tuple[str, str, str], set[str]] = {}

    def add(link, ip):
        key = subnet_key(link, project_id)
        if key and ip:
            used.setdefault(key, set()).add(ip)

    for instance in instances:
        for nic in (instance.get("networkInterfaces") or []) if isinstance(instance, dict) else []:
            if isinstance(nic, dict):
                add(nic.get("subnetwork", ""), nic.get("networkIP", ""))
    for address in addresses:
        if isinstance(address, dict):
            add(address.get("subnetwork", ""), address.get("address", ""))
    for rule in forwarding_rules:
        if isinstance(rule, dict):
            add(rule.get("subnetwork", ""), rule.get("IPAddress", ""))
    return used


def addresses_in_range(ips: set[str], network: ipaddress.IPv4Network) -> int:
    """How many of `ips` are IPv4 addresses inside `network`."""
    count = 0
    for ip in ips:
        try:
            if ipaddress.ip_address(ip) in network:
                count += 1
        except ValueError:
            continue
    return count


def percent_available(fraction: float) -> int:
    """A free share as a whole percentage, rounded down so a flagged range never reads as 15%.

    Rounded to PERCENT_ROUNDING_DIGITS first, so 1 - 0.9 reads as 10%, not 9%.
    """
    return max(math.floor(round(fraction * 100, PERCENT_ROUNDING_DIGITS)), 0)


def incomplete_listing(warnings: list[str]) -> str | None:
    """The first warning in which gcloud says that a listing may be
    incomplete, or None."""
    return next((w for w in warnings if any(m in w for m in INCOMPLETE_LISTING_MARKERS)), None)


def _partial_limitation(read: str, cmd: list[str], warning: str) -> str:
    return f"{read} partially read: `{shlex.join(cmd)}` warned: {warning[:ERROR_EXCERPT_CHARS]}"


def _limitation(read: str, cmd: list[str], error: str | None) -> str:
    excerpt = (error or "no output").strip()[:ERROR_EXCERPT_CHARS]
    return f"{read} not read: `{shlex.join(cmd)}` failed: {excerpt}"


def read_project_clusters(project_id: str, cmd: list[str], own: list[str], pod_ranges: dict, services: set,
                          autopilot_networks: dict, clusters_unread: set, cluster_cache: dict | None) -> None:
    """`read_subnet_usage`'s clusters read of one swept project: its Pod-range
    reports merged into `pod_ranges`, its Services ranges into `services`, its Autopilot networks into
    `autopilot_networks`, and a failed or partial read in `own` and
    `clusters_unread`."""
    warnings: list[str] = []
    clusters, error = run_gcloud_json(cmd, warnings=warnings)
    if cluster_cache is not None:
        cluster_cache[project_id] = (clusters, error, incomplete_listing(warnings))
    if clusters == API_DISABLED:
        clusters = []
    elif error is not None or not isinstance(clusters, list):
        own.append(_limitation("Pod ranges", cmd, error) + "; Pod ranges of its clusters were not measured")
        clusters = []
        clusters_unread.add(project_id)
    partial = incomplete_listing(warnings)
    if partial:
        clusters_unread.add(project_id)
        own.append(_partial_limitation("Pod ranges", cmd, partial))
    pod_range_utilization(clusters, project_id, pod_ranges, services)
    for cluster in clusters:
        if isinstance(cluster, dict) and (cluster.get("autopilot") or {}).get("enabled"):
            network = (cluster.get("networkConfig") or {}).get("network") or cluster.get("network", "")
            autopilot_networks.setdefault(_network_key(network, project_id), set()).add(
                f"{project_id}/{cluster.get('location', '')}/{cluster.get('name', '')}"
            )


def read_attached_projects(cmd: list[str]) -> tuple[list[str], str | None]:
    """The service projects attached to a Shared VPC host, or `([], error)`
    when the read failed, was partial, or returned a shape it cannot read. A
    host whose Compute Engine API is off has none."""
    warnings: list[str] = []
    items, error = run_gcloud_json(cmd, warnings=warnings)
    if items == API_DISABLED:
        return [], None
    if error is not None or not isinstance(items, list):
        return [], (error or f"`{shlex.join(cmd)}` did not return a list")[:ERROR_EXCERPT_CHARS]
    partial = incomplete_listing(warnings)
    if partial:
        return [], partial[:ERROR_EXCERPT_CHARS]
    attached_ids: set[str] = set()
    for item in items:
        # A row with no readable id or type is a shape this run does not know.
        # Read as "no project", it would report the host's count as complete;
        # the Cluster Agent reconcile's `_xpn_members` refuses the same row.
        if not (isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]
                and isinstance(item.get("type"), str)):
            return [], ATTACHED_ROW_UNREADABLE.format(cmd=shlex.join(cmd), row=item)[:ERROR_EXCERPT_CHARS]
        if item["type"] == XPN_RESOURCE_TYPE_PROJECT:
            attached_ids.add(item["id"])
    return sorted(attached_ids), None


def _record_subnet_cidrs(
    project_id: str,
    subnets: list,
    subnet_cidrs: dict[tuple[str, str, str], ipaddress.IPv4Network],
) -> None:
    """Record each countable subnet's primary IPv4 CIDR into `subnet_cidrs`."""
    for subnet in subnets:
        if not isinstance(subnet, dict):
            continue
        name = subnet.get("name", "")
        purpose = subnet.get("purpose") or ""
        key = subnet_key(subnet.get("selfLink", ""), project_id) or (
            project_id, str(subnet.get("region", "")).rsplit("/", 1)[-1], name
        )
        cidr = subnet.get("ipCidrRange", "")
        if purpose not in COUNTABLE_SUBNET_PURPOSES or not cidr:
            continue
        try:
            network = ipaddress.ip_network(cidr, strict=False)
        except ValueError:
            continue
        if isinstance(network, ipaddress.IPv4Network):
            subnet_cidrs[key] = network


def read_subnet_usage(
    projects: list[str], instance_cache: dict | None = None, cluster_cache: dict | None = None,
    network_hosts: list[str] | tuple = (),
) -> dict:
    """First subnet-ip-exhaustion pass: what every project in scope draws from any subnet.

    Clusters, VMs, internal addresses and forwarding rules are read in every
    project and keyed by the subnet's owning project, so a Shared VPC host
    subnet counts the nodes, Pods and load balancers of its service projects.
    Returns the merged Pod-range reports, the unique primary-range addresses
    per subnet, the projects whose reads named an address in each subnet with
    the addresses each named, and
    the limitations of each project's failed or partial reads, keyed by project,
    and the projects whose clusters read failed or was partial. A caller that
    passes `instance_cache` gets each project's `instances list` result in it,
    and one that passes `cluster_cache` its `clusters list` result, so the
    project checks do not list either again.

    Each of `network_hosts`, the declared Shared VPC hosts outside the sweep,
    gets the three primary reads and no clusters read, which the install holds
    no grant for, and its attached service projects are read into `attached`
    as `(project ids, error)`.
    """
    pod_ranges: dict[tuple[str, str, str, str], dict] = {}
    used_ips: dict[tuple[str, str, str], set[str]] = {}
    reader_ips: dict[tuple[str, str, str], dict[str, set[str]]] = {}
    limitations: dict[str, list[str]] = {}
    autopilot_networks: dict[str, set[str]] = {}
    clusters_unread: set[str] = set()
    primary_unread: set[str] = set()
    attached: dict[str, tuple[list[str], str | None]] = {}
    services_ranges: set[tuple[str, str, str, str]] = set()
    subnets_by_project: dict[str, tuple[object, str | None, list[str]]] = {}
    subnet_cidrs: dict[tuple[str, str, str], ipaddress.IPv4Network] = {}
    hosts = [host for host in network_hosts if host not in projects]
    for project_id in [*projects, *hosts]:
        own = limitations.setdefault(project_id, [])
        if project_id in hosts:
            cmds = host_subnet_commands(project_id)
            attached[project_id] = read_attached_projects(cmds["attached"])
        else:
            cmds = subnet_commands(project_id)
            read_project_clusters(project_id, cmds[CLUSTERS_ROLE], own, pod_ranges, services_ranges,
                                  autopilot_networks, clusters_unread, cluster_cache)
        subnet_warnings: list[str] = []
        subnets, subnets_error = run_gcloud_json(cmds["subnets"], warnings=subnet_warnings)
        subnets_by_project[project_id] = (subnets, subnets_error, subnet_warnings)
        SUBNET_LISTED_PROJECTS.add(project_id)
        if subnets_error is None and isinstance(subnets, list):
            _record_subnet_cidrs(project_id, subnets, subnet_cidrs)
            SUBNET_CIDRS.update(subnet_cidrs)

        primary_reads = {}
        for role, read in (("instances", "VM NICs"), ("addresses", "internal addresses"),
                           ("forwarding_rules", "forwarding rules")):
            warnings = []
            items, error = run_gcloud_json(cmds[role], warnings=warnings)
            if role == "instances" and instance_cache is not None:
                # The partial flag too: §2.9 holds a project whose VMs were
                # not all listed, since one of them can carry a dead tag.
                instance_cache[project_id] = (items, error, incomplete_listing(warnings))
            if items == API_DISABLED:
                items = []
            elif error is not None or not isinstance(items, list):
                own.append(
                    _limitation(read, cmds[role], error) + "; primary-range use is counted without them"
                )
                primary_unread.add(project_id)
                items = []
            partial = incomplete_listing(warnings)
            if partial:
                # The part that was not read can hold addresses in a
                # measured subnet.
                own.append(
                    _partial_limitation(read, cmds[role], partial) + "; primary-range use can be undercounted"
                )
                primary_unread.add(project_id)
            primary_reads[role] = items
        for key, ips in primary_ips_by_subnet(project_id, primary_reads["instances"], primary_reads["addresses"],
                                              primary_reads["forwarding_rules"]).items():
            used_ips.setdefault(key, set()).update(ips)
            reader_ips.setdefault(key, {}).setdefault(project_id, set()).update(ips)
    return {
        "pod_ranges": pod_ranges,
        "used_ips": used_ips,
        # Per subnet, each project whose reads named an address in it, with
        # the addresses its own reads named.
        "reader_ips": reader_ips,
        "limitations": limitations,
        # Network key to the Autopilot clusters on it, from the clusters reads
        # that passed. The firewall check marks an untargeted rule on such a
        # network undecided, because the audit cannot see Autopilot nodes.
        "autopilot_networks": autopilot_networks,
        # The projects whose clusters read failed or was partial. Their
        # Autopilot clusters are not known.
        "clusters_unread": sorted(clusters_unread),
        # The projects whose VM, address or forwarding-rule read failed or was
        # partial: their primary-range use is undercounted.
        "primary_unread": sorted(primary_unread),
        # Each declared host's attached service projects, or the read's error.
        "attached": attached,
        # (owner, region, subnet, range) of each swept cluster's Services range.
        "services_ranges": services_ranges,
        # Cached `subnets list` reads per project, reused by `audit_subnet_capacity`.
        "subnets": subnets_by_project,
        # Countable primary IPv4 CIDRs keyed by `(project, region, subnet)`.
        "subnet_cidrs": subnet_cidrs,
    }


def subnet_entry(target: str, region: str, project_id: str, command: str, limitations: list[str],
                 notes: list[str] | None = None) -> dict:
    """A `<project>/<region>/<subnet>` scope entry.

    It declares nothing inapplicable: `AuditSpec.scopes` already says a subnet
    target owes `subnet-ip-exhaustion` alone, so a row per subnet per
    project-level check would restate the target shape on every run.
    `notes` is what the entry did not measure that is no coverage gap
    (the manifest's `notes`, which `finish` shows and never counts).
    """
    entry = {
        "name": target,
        "location": region,
        "project": project_id,
        "checks_run": [{"check": SUBNET_CHECK_SLUG, "command": command}],
    }
    if limitations:
        entry["limitations"] = LIMITATION_JOINER.join(limitations)
    if notes:
        entry[NOTES_KEY] = LIMITATION_JOINER.join(notes)
    return entry


def network_host_floor(host: str, projects: list[str], usage: dict) -> str:
    """Whose use a declared host subnet's primary count lacks, or "" when it
    lacks none: the host's attached service projects outside the sweep, those
    in it whose usage reads failed or were partial, or, when the attachment
    read failed, anyone's."""
    attached, error = usage.get("attached", {}).get(host, ([], None))
    if error is not None:
        return NETWORK_HOST_UNLISTED.format(error=error)
    outside = [p for p in attached if p not in projects and p != host]
    unread = [p for p in attached if p in projects and p in usage.get("primary_unread", ())]
    parts = [
        *([NETWORK_HOST_OUTSIDE.format(count=len(outside), names=", ".join(outside))] if outside else []),
        *([NETWORK_HOST_UNREAD.format(count=len(unread), names=", ".join(unread))] if unread else []),
    ]
    return FLOOR_PART_JOINER.join(parts)


def network_host_clusters_unread(host: str, projects: list[str], usage: dict) -> list[str]:
    """The swept projects attached to `host` whose clusters read failed or was
    partial, so a Pod range their clusters take on its subnets went
    unmeasured: every swept such project when the attachment read failed."""
    attached, error = usage.get("attached", {}).get(host, ([], None))
    candidates = projects if error is not None else attached
    return sorted(p for p in candidates if p in projects and p in usage.get("clusters_unread", ()))


def audit_subnet_capacity(projects: list[str], usage: dict, skipped_targets: list,
                          active_targets: list, network_hosts: list[str] | tuple = ()) -> list[dict]:
    """Second subnet-ip-exhaustion pass: each listed subnet against `read_subnet_usage`'s maps.

    One `<project>/<region>/<subnet>` scope entry per countable subnet. Pod
    ranges are measured from GKE's own utilization fields; the primary range
    as a lower bound from VM NICs, internal addresses and forwarding rules,
    plus the four addresses GCP reserves. A failed subnet listing skips that
    project, and so does a listing that warns it may be incomplete and
    returned no countable subnet; the subnets that such a listing did return
    name the warning in their `limitations`. A Pod range on a subnet no
    listing named -- a Shared VPC host project outside the scope, or one whose
    listing failed -- still gets an entry under its owner's name, measured on
    the Pod range alone.

    A failed or partial read of the first pass is named in the `limitations`
    of the reading project's own subnet entries. A project whose reads failed
    but which owns no evaluated subnet -- a Shared VPC service project -- gets
    a `<project>/UNREAD_SUBNET_USAGE` skipped row instead, so the run still
    reads as partial: what it draws from a host subnet cannot be known
    without the read, but one unreadable project does not mark every subnet
    in the fleet.

    Each of `network_hosts`, the declared Shared VPC hosts outside the sweep,
    has its subnets listed and counted the same way, against its own primary
    reads and every swept project's. Its entries name whose use the count
    lacks (`network_host_floor`) in `limitations`, any secondary range no
    swept cluster reports on in `notes`, and a range over the threshold on
    the floor is still flagged.
    """
    limitations = usage["limitations"]
    hosts = [host for host in network_hosts if host not in projects]
    pods_by_subnet: dict[tuple[str, str, str], dict[str, dict]] = {}
    for (owner, region, subnet_name, range_name), pod in usage["pod_ranges"].items():
        pods_by_subnet.setdefault((owner, region, subnet_name), {})[range_name] = pod

    def clusters_command(pod):
        return command_text(subnet_commands(pod["project"])["clusters"])

    def pod_findings(target, subnet_name, region, key, cidrs):
        return [
            pod_range_finding(target, subnet_name, region, range_name, cidrs.get(range_name, ""), pod,
                              clusters_command(pod))
            for range_name, pod in sorted(pods_by_subnet.get(key, {}).items())
            if pod["utilization"] is not None and 1 - pod["utilization"] < AVAILABLE_FRACTION_FLOOR
        ]

    def unreadable_notes(key):
        return [
            f"Pod range {range_name}: GKE reported utilization {', '.join(pod['unreadable'])}, not a "
            "fraction in 0-1, so that report was not measured"
            for range_name, pod in sorted(pods_by_subnet.get(key, {}).items()) if pod["unreadable"]
        ]

    findings = []
    # Only this sweep's own entries say whether a project's failed reads have a
    # subnet entry to be named on.
    first_entry = len(active_targets)
    evaluated: set[tuple[str, str, str]] = set()
    # Why a project in scope named none of its subnets, for the entries of Pod
    # ranges on them.
    unlisted: dict[str, str] = {}
    for project_id in [*projects, *hosts]:
        is_host = project_id in hosts
        cmds = host_subnet_commands(project_id) if is_host else subnet_commands(project_id)
        floor = network_host_floor(project_id, projects, usage) if is_host else ""
        pods_unread = network_host_clusters_unread(project_id, projects, usage) if is_host else []
        cached_subnets = (usage.get("subnets") or {}).get(project_id)
        if cached_subnets is not None:
            subnets, error, cached_warnings = cached_subnets
            warnings = list(cached_warnings)
        else:
            warnings = []
            subnets, error = run_gcloud_json(cmds["subnets"], warnings=warnings)
        if subnets == API_DISABLED:
            unlisted[project_id] = f"the Compute Engine API is disabled in {project_id}"
            continue
        if error is not None or not isinstance(subnets, list):
            target = f"{project_id}/{UNENUMERATED_SUBNETS}"
            skipped_targets.append({
                "cluster": target,
                "name": target,
                "location": GLOBAL_LOCATION,
                "project": project_id,
                "reason": error or f"`{shlex.join(cmds['subnets'])}` did not return a list",
            })
            unlisted[project_id] = f"the subnet listing of {project_id} failed (see {target})"
            continue
        # A subnet the listing did not return can be in a region that did not
        # respond. The subnets it returned name the warning, and a listing
        # that returned none is skipped as a failed one is.
        partial = incomplete_listing(warnings)
        listing_notes = [_partial_limitation("subnets", cmds["subnets"], partial)] if partial else []

        # The same reads run in every project in scope; the entry names its
        # own project's, which keeps it under audit_report's MAX_COMMAND_CHARS
        # however many service projects draw on the subnet.
        scope_command = command_text(*cmds.values())
        uncounted = []
        counted = 0
        for subnet in subnets:
            if not isinstance(subnet, dict):
                continue
            name = subnet.get("name", "")
            purpose = subnet.get("purpose") or ""
            key = subnet_key(subnet.get("selfLink", ""), project_id) or (
                project_id, str(subnet.get("region", "")).rsplit("/", 1)[-1], name)
            cidr = subnet.get("ipCidrRange", "")
            if purpose not in COUNTABLE_SUBNET_PURPOSES or not cidr:
                uncounted.append(f"{name} ({purpose or 'no IPv4 range'})")
                continue
            try:
                network = ipaddress.ip_network(cidr, strict=False)
            except ValueError:
                uncounted.append(f"{name} (unparsable range {cidr!r})")
                continue
            _, region, name = key
            target = f"{project_id}/{region}/{name}"
            if isinstance(network, ipaddress.IPv4Network):
                SUBNET_CIDRS[key] = network
            evaluated.add(key)
            counted += 1
            cidrs = {
                secondary.get("rangeName", ""): secondary.get("ipCidrRange", "")
                for secondary in subnet.get("secondaryIpRanges") or [] if isinstance(secondary, dict)
            }
            unreported = sorted(
                range_name for range_name in set(cidrs) - set(pods_by_subnet.get(key, {}))
                if (*key, range_name) not in usage.get("services_ranges", set())
            ) if is_host else []
            ranges_gap = [NETWORK_HOST_RANGES_CLUSTERS_UNREAD.format(
                names=", ".join(unreported), count=len(pods_unread), projects=", ".join(pods_unread),
            )] if unreported and pods_unread else []
            ranges_note = [NETWORK_HOST_RANGES_UNREAD.format(names=", ".join(unreported), host=project_id)
                           ] if unreported and not pods_unread else []
            active_targets.append(subnet_entry(target, region, project_id, scope_command, [
                *listing_notes, *limitations.get(project_id, []), *unreadable_notes(key),
                *([NETWORK_HOST_FLOOR_LIMITATION.format(who=floor)] if floor else []), *ranges_gap,
            ], ranges_note))

            capacity = network.num_addresses
            used = (addresses_in_range(usage["used_ips"].get(key, set()), network)
                    + GCP_RESERVED_PRIMARY_ADDRESSES)
            available = max(capacity - used, 0) / capacity
            if available < AVAILABLE_FRACTION_FLOOR:
                # The subnet's own listing, then the primary reads of
                # every project that named an address in it.
                by_reader = usage["reader_ips"].get(key, {})
                sources = [project_id, *sorted(set(by_reader) - {project_id})]
                primary_command = command_text(cmds["subnets"], *(
                    subnet_commands(p)[role] for p in sources
                    for role in ("instances", "addresses", "forwarding_rules")))
                service_use = [
                    SERVICE_PROJECT_USE.format(count=count, project=p)
                    for p in sources[1:] if (count := addresses_in_range(by_reader[p], network))
                ]
                findings.append(primary_finding(target, name, region, cidr, used, capacity, available,
                                                primary_command, service_use, floor))

            findings.extend(pod_findings(target, name, region, key, cidrs))
        if partial and not counted:
            target = f"{project_id}/{UNENUMERATED_SUBNETS}"
            skipped_targets.append({
                "cluster": target,
                "name": target,
                "location": GLOBAL_LOCATION,
                "project": project_id,
                "reason": listing_notes[0],
            })
            unlisted[project_id] = f"the subnet listing of {project_id} was partial (see {target})"
        if uncounted:
            sys.stderr.write(
                f"{project_id}: subnet-ip-exhaustion skipped subnets no read can count: {', '.join(uncounted)}\n"
            )

    for key in sorted(set(pods_by_subnet) - evaluated):
        owner, region, name = key
        why = unlisted.get(owner) or (
            f"the subnet listing of {owner} did not name it among the subnets this sweep counts"
            if owner in projects or owner in hosts
            else NETWORK_HOST_SUBNETS_UNSWEPT.format(owner=owner) if owner in declared_scope.network_hosts
            else f"{owner} is outside this run's scope"
        )
        target = f"{owner}/{region}/{name}"
        # One command keeps the entry under MAX_COMMAND_CHARS: the read behind
        # its fullest range. Each finding's evidence names its own read.
        fullest = max(pods_by_subnet[key].values(),
                      key=lambda pod: -1 if pod["utilization"] is None else pod["utilization"])
        note = (
            f"subnet {name} was not listed because {why}, so only the Pod ranges GKE reports on it were "
            "measured, not its primary range"
        )
        active_targets.append(subnet_entry(target, region, owner, clusters_command(fullest),
                                           [note, *limitations.get(owner, []), *unreadable_notes(key)]))
        findings.extend(pod_findings(target, name, region, key, {}))

    entry_projects = {entry["project"] for entry in active_targets[first_entry:]}
    unlisted_rows = {row["project"]: row for row in skipped_targets
                     if row["cluster"].endswith(f"/{UNENUMERATED_SUBNETS}")}
    for project_id in [*projects, *hosts]:
        if not limitations.get(project_id) or project_id in entry_projects:
            continue
        if project_id in unlisted_rows:
            # Already skipped for its subnet listing; its other failed reads join that row.
            row = unlisted_rows[project_id]
            row["reason"] = LIMITATION_JOINER.join([row["reason"], *limitations[project_id]])
        else:
            target = f"{project_id}/{UNREAD_SUBNET_USAGE}"
            skipped_targets.append({
                "cluster": target,
                "name": target,
                "location": GLOBAL_LOCATION,
                "project": project_id,
                "reason": LIMITATION_JOINER.join(limitations[project_id]),
            })
    return findings


def primary_finding(target: str, subnet: str, region: str, cidr: str, used: int, capacity: int,
                    available: float, command: str, service_use: list[str] | None = None,
                    floor: str = "") -> dict:
    """A subnet-ip-exhaustion finding on a subnet's primary range.

    `service_use` names the addresses other projects' reads hold in it, and
    `floor` whose use a declared host subnet's count lacks."""
    pct = percent_available(available)
    clauses = [f"primary range {cidr}: at least {used} of {capacity} addresses in use ({pct}% available)",
               *(service_use or []), *([NETWORK_HOST_FLOOR_EXCERPT.format(who=floor)] if floor else [])]
    return {
        "check": SUBNET_CHECK_SLUG,
        "severity": SUBNET_SEVERITY,
        "title": f"Subnet {subnet} in {region} has {pct}% of its primary range available",
        "cluster": target,
        "namespace": "",
        "object": f"Subnet/{subnet}",
        "impact": (
            f"New VMs, GKE nodes and internal load balancers in subnet {subnet} cannot get an "
            "address once its primary range is full."
        ),
        "evidence": {
            "command": command,
            "excerpt": (
                f"{LIMITATION_JOINER.join(clauses)}; "
                "counted from VM NICs, internal addresses and forwarding rules, so serverless connectors "
                "and Google-managed endpoints are not included"
            ),
        },
        "recommendation": {
            "action": f"Expand the primary CIDR of subnet {subnet} in its Terraform VPC definition.",
            "rationale": (
                f"Less than {percent_available(AVAILABLE_FRACTION_FLOOR)}% of the primary range is free, "
                "and the count is a lower bound."
            ),
            "risk": (
                "A primary range can only grow, never shrink, and the larger range must not overlap "
                "another subnet or a peered network."
            ),
        },
        "remediation": {"kind": "manual"},
    }


def pod_range_finding(target: str, subnet: str, region: str, range_name: str, cidr: str,
                      pod: dict, command: str) -> dict:
    """A subnet-ip-exhaustion finding on a GKE Pod secondary range."""
    utilization = pod["utilization"]
    pct = percent_available(1 - utilization)
    owner = f"cluster {pod['cluster']}" + (f", node pool {pod['pool']}" if pod["pool"] else "")
    # No CIDR when the subnet listing that carries it was not read.
    excerpt = (f"Pod range {range_name}" + (f" ({cidr})" if cidr else "")
               + f": GKE reports {utilization * 100:.1f}% allocated ({owner})")
    blocks = node_blocks_that_fit(cidr, utilization, pod["prefix"])
    if blocks is not None:
        excerpt += f"; about {blocks} more /{pod['prefix']} node blocks fit"
    return {
        "check": SUBNET_CHECK_SLUG,
        "severity": SUBNET_SEVERITY,
        "title": f"Pod range {range_name} of subnet {subnet} in {region} has {pct}% available",
        "cluster": target,
        "namespace": "",
        "object": f"SecondaryRange/{range_name}",
        "impact": (
            f"GKE cannot add nodes that take their Pod block from {range_name} once it is fully allocated, "
            "so autoscaling and surge upgrades on those node pools fail."
        ),
        "evidence": {"command": command, "excerpt": excerpt},
        "recommendation": {
            "action": (
                f"Add an additional Pod range to cluster {pod['cluster']} (additionalPodRangesConfig), "
                "or lower maxPodsPerNode on new node pools so each node takes a smaller block."
            ),
            "rationale": "GKE allocates one fixed block of the Pod range per node, whatever the node runs.",
            "risk": (
                "An additional range needs unused VPC space that overlaps no other range; maxPodsPerNode "
                "applies only to new node pools, so existing pools must be recreated to benefit."
            ),
        },
        "remediation": {"kind": "manual"},
    }


def node_blocks_that_fit(cidr: str, utilization: float, prefix: int | None) -> int | None:
    """How many more per-node /prefix blocks the unallocated part of a Pod range holds, or None."""
    if prefix is None:
        return None
    try:
        capacity = ipaddress.ip_network(cidr, strict=False).num_addresses
    except ValueError:
        return None
    available = round(capacity * (1 - utilization))
    return max(available // (1 << (IPV4_BITS - prefix)), 0)


# --------------------------------------------------------------------------- #
# The project-level checks: pure functions over already-read `gcloud` JSON.
# --------------------------------------------------------------------------- #


def _last_segment(url: str) -> str:
    return (url or "").rstrip("/").split("/")[-1]


def _nat_status_entry(status: dict | None, nat_name: str) -> dict | None:
    for entry in ((status or {}).get("result") or {}).get("natStatus") or []:
        if isinstance(entry, dict) and entry.get("name") == nat_name:
            return entry
    return None


def check_router_nat(router: dict, status: dict | None, mappings: dict | None) -> dict | None:
    """SOP 2.2 against one router: `status` is its `get-status` response,
    `mappings` maps each dynamic gateway's name to its own
    `get-nat-mapping-info --nat-name` response. One hit per router, naming
    every gateway on it that is AUTO_ONLY with VMs behind it and no
    auto-allocated IP, or has a VM at `NAT_PORT_RATIO_FLOOR` of its port ceiling.

    Cloud NAT allocates automatic IPs when a VM needs ports and releases them
    when none does, so a gateway with no VM behind it holds no IP and is
    healthy. `numVmEndpointsWithNatMappings` in the gateway's status counts the
    VM interfaces that use it: 0 on an idle gateway and for a VM with its own
    external IP, which does not use NAT. A count above 0 with no IP is the
    fault: VMs that need egress and a gateway with no address to give them.

    Keyed by gateway because an unfiltered mapping read returns every VM behind
    any gateway on the router, and measuring those against each gateway's own
    ceiling in turn attributes one gateway's VMs to another's limit. Only a
    dynamic-allocation gateway's ports are measured: with dynamic allocation
    off, each VM holds exactly `minPortsPerVm`, so the ratio is the constant 1.0
    and every VM behind every stock gateway would read as exhausted.

    The object names the region too: a router name is unique per region, so the
    bare name collides across regions inside one project.
    """
    router_name = router.get("name", "")
    region = _last_segment(router.get("region", ""))
    problems = []
    for nat in router.get("nats") or []:
        nat_name = nat.get("name", "")
        if nat.get("natIpAllocateOption") == NAT_AUTO_ONLY:
            entry = _nat_status_entry(status, nat_name)
            endpoints = (entry or {}).get("numVmEndpointsWithNatMappings")
            if isinstance(endpoints, int) and endpoints > 0 and not entry.get("autoAllocatedNatIps"):
                problems.append(
                    f"{nat_name}: {NAT_AUTO_ONLY} with no auto-allocated external IP for the {endpoints} VM interface(s) behind it"
                )
                continue
        if not nat.get("enableDynamicPortAllocation"):
            continue
        ceiling = nat.get("maxPortsPerVm") or DEFAULT_MAX_PORTS_PER_VM
        mapping = (mappings or {}).get(nat_name) or []
        for vm in mapping if isinstance(mapping, list) else []:
            for iface in vm.get("interfaceNatMappings") or []:
                total = iface.get("numTotalNatPorts")
                if isinstance(total, (int, float)) and total / ceiling >= NAT_PORT_RATIO_FLOOR:
                    problems.append(
                        f"{nat_name}: {vm.get('instanceName', '?')} using {total}/{ceiling} "
                        f"ports ({total / ceiling * PERCENT:.0f}%)"
                    )
    if not problems:
        return None
    return {"object": f"Router/{region or GLOBAL_LOCATION}/{router_name}", "excerpt": NOTE_SEPARATOR.join(problems)}


def check_psc_routing(forwarding_rules: list) -> list[dict]:
    """SOP 2.3: one hit per forwarding rule whose target is a service attachment
    and whose `pscConnectionStatus` is REJECTED or CLOSED. Selected here rather
    than by `--filter`, so a change in gcloud's filter semantics cannot turn the
    check silent. Scoped by region in the object, because a forwarding rule's
    name is unique per region and the bare name collides across regions."""
    hits = []
    for rule in forwarding_rules or []:
        if not isinstance(rule, dict):
            continue
        name = rule.get("name", "")
        scope = _last_segment(rule.get("region", "")) or GLOBAL_LOCATION
        target = rule.get("target", "")
        status = rule.get("pscConnectionStatus", "")
        if target and SERVICE_ATTACHMENT_SUBSTR in target and status in PSC_REJECTED_STATUSES:
            hits.append({"object": f"ForwardingRule/{scope}/{name}", "excerpt": f"pscConnectionStatus: {status}"})
    return hits


def _network_key(url_or_name: str, project: str) -> str:
    """A network reference as `projects/<project>/global/networks/<name>`.

    The project stays in the key because a peering can name another project's
    `default`, and matching on the last segment would compare the wrong two
    MTUs. A reference with no `projects/` segment is relative to `project`.
    """
    text = (url_or_name or "").rstrip("/")
    index = text.find(NETWORK_URL_PROJECT_MARKER)
    if index != -1:
        return text[index:].lower()
    return f"{NETWORK_URL_PROJECT_MARKER}{project}/global/networks/{_last_segment(text)}".lower()


def _network_mtu(network: dict | None) -> int | None:
    """A listed network's MTU, an absent key read as GCP's default; None only
    for a network the listing does not hold."""
    if network is None:
        return None
    mtu = network.get("mtu")
    return DEFAULT_NETWORK_MTU if mtu is None else mtu


def check_mtu_mismatch(networks: list, project: str) -> list[dict]:
    """SOP 2.4: one hit per unordered pair of ACTIVE-peered networks whose MTUs
    differ. A peer outside this project's listing is unread, not defaulted."""
    by_key = {
        _network_key(n.get("selfLink") or n.get("name", ""), project): n
        for n in networks or []
        if isinstance(n, dict)
    }
    seen_pairs = set()
    hits = []
    for net in networks or []:
        if not isinstance(net, dict):
            continue
        name, mtu = net.get("name"), _network_mtu(net)
        for peering in net.get("peerings") or []:
            if peering.get("state") != PEERING_ACTIVE:
                continue
            peer = by_key.get(_network_key(peering.get("network", ""), project))
            peer_mtu = _network_mtu(peer)
            if peer_mtu is None or mtu == peer_mtu:
                continue
            peer_name = peer.get("name", "")
            pair = tuple(sorted((name, peer_name)))
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            mtus = {name: mtu, peer_name: peer_mtu}
            hits.append({
                "object": f"NetworkPeering/{pair[0]}--{pair[1]}",
                "excerpt": f"{pair[0]} mtu={mtus[pair[0]]} peered with {pair[1]} mtu={mtus[pair[1]]}",
            })
    return hits


def check_nodelocal_dnscache(clusters: list) -> tuple[list[dict], list[str]]:
    """SOP 2.7: one hit per Standard cluster whose NodeLocal DNSCache add-on is
    not on, and the clusters whose listing carries no add-ons to decide from.
    Autopilot always runs the cache, and a cluster on Cloud DNS for GKE sends
    no lookup to kube-dns once its nodes are re-created, so neither is read."""
    hits: list[dict] = []
    undecided: list[str] = []
    for cluster in clusters or []:
        if not isinstance(cluster, dict) or (cluster.get("autopilot") or {}).get("enabled"):
            continue
        dns = (cluster.get("networkConfig") or {}).get("dnsConfig") or {}
        if dns.get("clusterDns") == CLOUD_DNS_PROVIDER:
            continue
        ref = f"{cluster.get('location', '')}/{cluster.get('name', '')}"
        addons = cluster.get("addonsConfig")
        if not isinstance(addons, dict):
            undecided.append(ref)
        elif (addons.get("dnsCacheConfig") or {}).get("enabled") is not True:
            hits.append({"object": f"Cluster/{ref}", "excerpt": DNS_CACHE_EXCERPT})
    return hits, undecided


def _looks_non_production(name: str) -> bool:
    """Whether a name token, with its trailing digits removed, is a
    non-production token. A token match, not a substring match: `device` and
    `latest` are not `dev` and `test`."""
    tokens = NAME_TOKEN_SEPARATORS.split((name or "").lower())
    return any(token.rstrip(DIGITS) in NON_PRODUCTION_TOKENS for token in tokens if token)


def check_cloud_armor(policies: list, backend_services: list) -> list[dict]:
    """SOP 2.5: a policy attached to a production-looking backend that carries a
    `preview` rule (the implicit default rule aside) or two rules sharing one
    `priority`. The production gate governs both limbs: a policy on a `dev`
    backend, or on none, governs no production traffic."""
    attached_by_policy: dict[str, list[str]] = {}
    for svc in backend_services or []:
        if not isinstance(svc, dict):
            continue
        policy_ref = svc.get("securityPolicy") or ""
        if policy_ref:
            attached_by_policy.setdefault(_last_segment(policy_ref), []).append(svc.get("name", ""))

    hits = []
    for policy in policies or []:
        if not isinstance(policy, dict):
            continue
        name = policy.get("name", "")
        rules = policy.get("rules") or []
        production = [svc for svc in attached_by_policy.get(name, []) if not _looks_non_production(svc)]
        if not production:
            continue
        problems = []
        preview = [
            r.get("priority") for r in rules
            if r.get("preview") and r.get("priority") != CLOUD_ARMOR_DEFAULT_RULE_PRIORITY
        ]
        if preview:
            problems.append(
                f"attached to production backend(s) {', '.join(production)} with rule(s) in "
                f"preview: {', '.join(str(p) for p in preview)}"
            )
        priorities = [r.get("priority") for r in rules if r.get("priority") is not None]
        dupes = sorted({p for p in priorities if priorities.count(p) > 1})
        if dupes:
            problems.append(f"conflicting rule priorities: {dupes}")
        if problems:
            hits.append({"object": f"SecurityPolicy/{name}", "excerpt": NOTE_SEPARATOR.join(problems)})
    return hits


def _tcp_management_ports(block: list) -> set[int]:
    """Which `MANAGEMENT_PORTS` an `allowed[]` or `denied[]` block covers over
    TCP. An entry with no `ports` key covers every port for its protocol: that
    is how `default-allow-internal` and every `gke-<hash>-all` rule are written."""
    covered: set[int] = set()
    for entry in block or []:
        if str(entry.get("IPProtocol", "")).lower() not in TCP_PROTOCOL_TOKENS:
            continue
        specs = entry.get("ports")
        if not specs:
            covered.update(MANAGEMENT_PORTS)
            continue
        for spec in specs:
            low_text, _, high_text = str(spec).partition("-")
            try:
                low, high = int(low_text), int(high_text or low_text)
            except ValueError:
                continue
            covered.update(port for port in MANAGEMENT_PORTS if low <= port <= high)
    return covered


def _world_families(rule: dict) -> set[str]:
    """The world source ranges a rule names, one per address family."""
    return {r for r in rule.get("sourceRanges") or [] if r in WORLD_SOURCE_RANGES}


def _shadowed_ports(rule: dict, firewalls: list, project: str) -> set[int]:
    """Ports an unconditional DENY of higher or equal priority already blocks on
    this rule: same network, no target restriction, no destination ranges, and
    a world source range for every address family the rule opens to the world.
    GCP lets a deny win at equal priority. A DENY with a target or with
    destination ranges applies only to some instances, so
    `_denied_at` subtracts it for each address of each instance."""
    network = _network_key(rule.get("network", ""), project)
    priority = rule.get("priority", DEFAULT_FIREWALL_PRIORITY)
    families = _world_families(rule)
    blocked: set[int] = set()
    for other in firewalls or []:
        if not isinstance(other, dict):
            continue
        if other.get("disabled") or (other.get("direction") or INGRESS).upper() != INGRESS:
            continue
        if other.get("targetTags") or other.get("targetServiceAccounts") or other.get("destinationRanges"):
            continue
        if _network_key(other.get("network", ""), project) != network:
            continue
        if other.get("priority", DEFAULT_FIREWALL_PRIORITY) > priority:
            continue
        if not families or not families <= _world_families(other):
            continue
        blocked |= _tcp_management_ports(other.get("denied") or [])
    return blocked


def _external_addresses(inst: dict, network: str, project: str) -> list[tuple[str, object]]:
    """`(family, address)` for each external address of `inst` on the interface
    that is on `network`. `family` is the world source range of the address
    family. Internet traffic arrives only at an external address, so internal
    addresses and the addresses on other networks are not in this list."""
    found = []
    for nic in inst.get("networkInterfaces") or []:
        if _network_key(nic.get("network", ""), project) != network:
            continue
        values = [(WORLD_IPV4_RANGE, a.get("natIP")) for a in nic.get("accessConfigs") or []]
        values += [(WORLD_IPV6_RANGE, a.get("externalIpv6")) for a in nic.get("ipv6AccessConfigs") or []]
        for family, value in values:
            try:
                found.append((family, ipaddress.ip_address(str(value))))
            except ValueError:
                continue
    return found


def _in_ranges(address: object, rule: dict) -> bool:
    """Whether the `destinationRanges` of `rule`, if it has any, contain
    `address`. A rule without destination ranges applies to every address."""
    ranges = rule.get("destinationRanges") or []
    if not ranges:
        return True
    for value in ranges:
        try:
            net = ipaddress.ip_network(str(value), strict=False)
        except ValueError:
            continue
        if address.version == net.version and address in net:
            return True
    return False


def _denied_at(rule: dict, inst: dict, family: str, address: object, firewalls: list, project: str) -> set[int]:
    """Ports a DENY of higher or equal priority blocks for internet traffic to
    `address` of `inst` through the allow `rule`. The DENY must be on the same
    network, have a world source range of `family`, have a target that includes
    `inst`, and have destination ranges, if any, that contain `address`. GCP
    lets a deny win at equal priority."""
    network = _network_key(rule.get("network", ""), project)
    priority = rule.get("priority", DEFAULT_FIREWALL_PRIORITY)
    blocked: set[int] = set()
    for other in firewalls or []:
        if not isinstance(other, dict) or not other.get("denied"):
            continue
        if other.get("disabled") or (other.get("direction") or INGRESS).upper() != INGRESS:
            continue
        if _network_key(other.get("network", ""), project) != network:
            continue
        if other.get("priority", DEFAULT_FIREWALL_PRIORITY) > priority:
            continue
        if family not in _world_families(other):
            continue
        if not _in_target(other, inst, project) or not _in_ranges(address, other):
            continue
        blocked |= _tcp_management_ports(other.get("denied") or [])
    return blocked


def _in_target(rule: dict, inst: dict, project: str) -> bool:
    """Whether `inst` is on the rule's network and inside the rule's target
    scope. The status and the external address are not part of this test."""
    wanted = _network_key(rule.get("network", ""), project)
    if not any(_network_key(nic.get("network", ""), project) == wanted for nic in inst.get("networkInterfaces") or []):
        return False
    tags = {t.lower() for t in rule.get("targetTags") or []}
    if tags and not tags & {t.lower() for t in (inst.get("tags") or {}).get("items") or []}:
        return False
    accounts = {a.lower() for a in rule.get("targetServiceAccounts") or []}
    if accounts and not accounts & {(sa.get("email") or "").lower() for sa in inst.get("serviceAccounts") or []}:
        return False
    return True


def _forwarding_rule_ports(forwarding_rule: dict) -> set[int]:
    """The `MANAGEMENT_PORTS` a forwarding rule sends to its backends."""
    if forwarding_rule.get("allPorts"):
        return set(MANAGEMENT_PORTS)
    specs = list(forwarding_rule.get("ports") or [])
    if forwarding_rule.get("portRange"):
        specs.append(forwarding_rule["portRange"])
    covered: set[int] = set()
    for spec in specs:
        low_text, _, high_text = str(spec).partition("-")
        try:
            low, high = int(low_text), int(high_text or low_text)
        except ValueError:
            continue
        covered.update(port for port in MANAGEMENT_PORTS if low <= port <= high)
    return covered


def _single_addresses(rule: dict) -> set:
    """The addresses that the rule's `destinationRanges` name one by one (a
    /32 or a /128 range)."""
    found = set()
    for value in rule.get("destinationRanges") or []:
        try:
            net = ipaddress.ip_network(str(value), strict=False)
        except ValueError:
            continue
        if net.num_addresses == 1:
            found.add(net.network_address)
    return found


def _load_balancer_paths(rule: dict, forwarding_rules: list) -> list[tuple[str, str, object, set[int], str]]:
    """`(name, family, address, ports, origin project)` for each external
    passthrough load balancer that this allow names in its `destinationRanges`.

    A GKE LoadBalancer Service writes this shape: an allow from the internet on
    the node tag, with the load balancer IP as its only destination range. The
    backends can have no external IP, because the packets keep the load
    balancer IP as their destination. The allow must name the load balancer IP
    as a single address: a wider range names no particular load balancer. The
    forwarding rule must send to a backend service, a target pool or a target
    instance, not to a proxy."""
    singles = _single_addresses(rule)
    if not singles:
        return []
    families = _world_families(rule)
    paths = []
    for forwarding_rule in forwarding_rules or []:
        if not isinstance(forwarding_rule, dict):
            continue
        if str(forwarding_rule.get("loadBalancingScheme", "")).upper() != EXTERNAL_PASSTHROUGH_SCHEME:
            continue
        if str(forwarding_rule.get("IPProtocol", "")).upper() not in PASSTHROUGH_TCP_PROTOCOLS:
            continue
        target = str(forwarding_rule.get("target", ""))
        if not forwarding_rule.get("backendService") and not any(m in target for m in PASSTHROUGH_TARGET_MARKERS):
            continue
        try:
            address = ipaddress.ip_address(str(forwarding_rule.get("IPAddress", "")))
        except ValueError:
            continue
        family = WORLD_IPV4_RANGE if address.version == IPV4_VERSION else WORLD_IPV6_RANGE
        if family not in families or address not in singles:
            continue
        ports = _forwarding_rule_ports(forwarding_rule)
        if ports:
            origin = str(forwarding_rule.get(ORIGIN_PROJECT_KEY, ""))
            paths.append((str(forwarding_rule.get("name", "")), family, address, ports, origin))
    return paths


def _reachable_instances(
    rule: dict,
    instances: list,
    project: str,
    ports: list[int],
    firewalls: list | None = None,
    forwarding_rules: list | None = None,
) -> list[tuple[str, str, set[int], set[str]]]:
    """`(label, origin project, ports, load balancer projects)` for each
    instance that this rule admits internet traffic to on at least one of
    `ports`. The last item names the projects of the forwarding rules that
    made the instance reachable.

    The test is done for each external address of the instance on the rule's
    network. The address must be in a family that the rule opens to the world
    and inside the rule's destination ranges, if any. A DENY removes the ports
    it blocks for that address. The instance must be live and inside the rule's
    target. An external passthrough load balancer that the allow names in its
    destination ranges is a second path (`_load_balancer_paths`): through it,
    a target instance is reachable with or without an external IP. This is a
    floor, not a total: GKE Autopilot node VMs are not returned to
    `roles/compute.viewer` (see `gce_compute_fleet_sop.md` §1)."""
    network = _network_key(rule.get("network", ""), project)
    families = _world_families(rule)
    paths = _load_balancer_paths(rule, forwarding_rules or [])
    exposed = []
    for inst in instances or []:
        if not isinstance(inst, dict):
            continue
        if inst.get("status", INSTANCE_RUNNING) not in LIVE_INSTANCE_STATUSES:
            continue
        if not _in_target(rule, inst, project):
            continue
        open_ports: set[int] = set()
        first = None
        lb_origins: set[str] = set()
        for family, address in _external_addresses(inst, network, project):
            if family not in families or not _in_ranges(address, rule):
                continue
            reach = set(ports) - _denied_at(rule, inst, family, address, firewalls or [], project)
            if reach:
                open_ports |= reach
                first = first or address
        for lb_name, family, address, lb_ports, lb_origin in paths:
            reach = (set(ports) & lb_ports) - _denied_at(rule, inst, family, address, firewalls or [], project)
            if reach:
                open_ports |= reach
                first = first or f"through load balancer {lb_name} {address}"
                if lb_origin:
                    lb_origins.add(lb_origin)
        if open_ports:
            label = f"{inst.get('name', '')} ({first})"
            exposed.append((label, inst.get(ORIGIN_PROJECT_KEY, project), open_ports, lb_origins))
    return sorted(exposed, key=lambda item: (item[0], item[1]))


def _target_scope_phrase(rule: dict) -> str:
    if rule.get("targetTags"):
        return f"targetTags {sorted(rule['targetTags'])}"
    if rule.get("targetServiceAccounts"):
        return f"targetServiceAccounts {sorted(rule['targetServiceAccounts'])}"
    return "no target restriction, so every instance on the network"


def check_world_open_ingress(
    firewalls: list,
    instances: list,
    project: str,
    forwarding_rules: list | None = None,
    autopilot_networks: dict | None = None,
) -> list[dict]:
    """SOP 2.6: one hit per enabled INGRESS rule opening a management port to a
    world source range on at least one live instance, through its external IP
    or through an external passthrough load balancer. One per rule, not per
    port: the rule is what a reader goes and changes."""
    return world_open_ingress(firewalls, instances, project, forwarding_rules, autopilot_networks)[0]


def world_open_ingress(
    firewalls: list,
    instances: list,
    project: str,
    forwarding_rules: list | None = None,
    autopilot_networks: dict | None = None,
    clusters_unread: list | set | None = None,
) -> tuple[list[dict], list[str]]:
    """`(hits, undecided)`: the §2.6 hits, and the rules that open a management
    port to the world, reach no instance the audit can see, and can reach an
    instance it cannot see. The audit identity does not see GKE Autopilot
    nodes. Thus a target-scoped rule whose target no visible instance carries
    is undecided, and so is a rule without a target on a network that holds an
    Autopilot cluster (`autopilot_networks`: network key to cluster names).
    When the clusters read failed in the rule's project or in the network's
    project (`clusters_unread`), the Autopilot clusters on the network are not
    known, so a rule without a target there is undecided too."""
    hits = []
    undecided = []
    for rule in firewalls or []:
        if not isinstance(rule, dict):
            continue
        if rule.get("disabled") or (rule.get("direction") or INGRESS).upper() != INGRESS:
            continue
        world = [r for r in rule.get("sourceRanges") or [] if r in WORLD_SOURCE_RANGES]
        if not world:
            continue
        ports = sorted(_tcp_management_ports(rule.get("allowed") or []) - _shadowed_ports(rule, firewalls, project))
        if not ports:
            continue
        reachable = _reachable_instances(rule, instances, project, ports, firewalls, forwarding_rules)
        exposed = [item[0] for item in reachable]
        if not exposed:
            # Undecided only when no visible instance carries the target. A
            # target whose instances have no external IP, are stopped, or are
            # behind a DENY is clear: nothing on the internet can dial them.
            target_scoped = rule.get("targetTags") or rule.get("targetServiceAccounts")
            if target_scoped and not any(
                isinstance(inst, dict) and _in_target(rule, inst, project) for inst in instances or []
            ):
                undecided.append(str(rule.get("name", "")))
            elif not target_scoped:
                network = _network_key(rule.get("network", ""), project)
                clusters = (autopilot_networks or {}).get(network)
                unknown = sorted(
                    {project, network.split("/")[1]} & set(clusters_unread or ())
                )
                if clusters:
                    undecided.append(f"{rule.get('name', '')} (Autopilot cluster(s) {', '.join(sorted(clusters))})")
                elif unknown:
                    undecided.append(f"{rule.get('name', '')} (clusters read failed in {', '.join(unknown)})")
            continue
        remainder = len(exposed) - MAX_NAMED_EXPOSED_INSTANCES
        # The ports that some reported instance can be reached on, not every
        # port the rule names: a DENY can block some of them.
        open_ports = sorted(set().union(*(item[2] for item in reachable)))
        through_lb = any("(through load balancer " in label for label in exposed)
        hits.append({
            "object": f"FirewallRule/{rule.get('name', '')}",
            "excerpt": (
                f"sourceRanges {', '.join(world)} allows tcp:"
                f"{', '.join(f'{p} ({MANAGEMENT_PORTS[p]})' for p in open_ports)}; "
                f"{_target_scope_phrase(rule)}; {len(exposed)} instance(s) visible to the audit "
                f"identity are reachable today: "
                f"{', '.join(exposed[:MAX_NAMED_EXPOSED_INSTANCES])}"
                + (f", +{remainder} more" if remainder > 0 else "")
                + (f"; {LOAD_BALANCER_PATH_NOTE}" if through_lb else "")
                + service_clause(SERVICE_SUBJECT_RULE, [rule])
                + f"; {FIREWALL_POLICY_BLIND_SPOT}"
            ),
            "projects": sorted({item[1] for item in reachable}),
            "lb_projects": sorted(set().union(*(item[3] for item in reachable))),
        })
    return hits, sorted(undecided)


def undecided_limitation(undecided: list[str]) -> str:
    """The project target's limitations sentence for undecided rules, or ""."""
    if not undecided:
        return ""
    return UNDECIDED_FIREWALL_LIMITATION.format(count=len(undecided), names=", ".join(undecided))


def _tcp_port_ranges(block: list) -> list[tuple[int, int]]:
    """The TCP port ranges an `allowed[]` or `denied[]` block covers, as
    `(low, high)` pairs. An entry with no `ports` covers the whole TCP port
    space, the way `gke-<hash>-all` rules are written; `all` and the IANA
    number count as TCP. A range is clamped to that space, so `0-65535` and
    no `ports` key read alike, and an inverted or half-written one is
    dropped."""
    covered: list[tuple[int, int]] = []
    for entry in block or []:
        if str(entry.get("IPProtocol", "")).lower() not in TCP_PROTOCOL_TOKENS:
            continue
        specs = entry.get("ports")
        if not specs:
            covered.append((TCP_PORT_MIN, TCP_PORT_MAX))
            continue
        for spec in specs:
            low_text, separator, high_text = str(spec).partition("-")
            try:
                low, high = int(low_text), int(high_text if separator else low_text)
            except ValueError:
                continue
            low, high = max(low, TCP_PORT_MIN), min(high, TCP_PORT_MAX)
            if low <= high:
                covered.append((low, high))
    return covered


def _ranges_cover(outer: list[tuple[int, int]], inner: list[tuple[int, int]]) -> bool:
    """Whether the port ranges `outer` together cover every port of `inner`.
    Overlap is not enough: a DENY of tcp:22 does not shadow an allow of
    tcp:1-65535, because the probe's port is not read."""
    if not inner:
        return False
    merged: list[list[int]] = []
    for low, high in sorted(outer):
        if merged and low <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], high)
        else:
            merged.append([low, high])
    return all(any(m_low <= low and high <= m_high for m_low, m_high in merged) for low, high in inner)


def _health_check_networks(rule: dict) -> list:
    """The source ranges of `rule` that lie inside a health-check probe range,
    parsed. An allow names the probes through these."""
    found = []
    for value in rule.get("sourceRanges") or []:
        try:
            net = ipaddress.ip_network(str(value), strict=False)
        except ValueError:
            continue
        if any(net.version == probe.version and net.subnet_of(probe) for probe in HEALTH_CHECK_NETWORKS):
            found.append(net)
    return found


def _source_networks(rule: dict) -> list:
    """The source ranges a rule matches by address, parsed. Sources are the
    union of `sourceRanges` and the source tags or service accounts, so a tag
    beside a range does not narrow the range. A rule with no source at all
    matches every IPv4 address; one with only source tags or service accounts
    matches no probe."""
    ranges = rule.get("sourceRanges") or []
    if not ranges and not rule.get("sourceTags") and not rule.get("sourceServiceAccounts"):
        ranges = [WORLD_IPV4_RANGE]
    found = []
    for value in ranges:
        try:
            found.append(ipaddress.ip_network(str(value), strict=False))
        except ValueError:
            continue
    return found


def _blocked_probes(deny: dict, allow: dict) -> list:
    """The health-check ranges `allow` names that lie inside the sources of
    `deny`, by subnet containment within each address family: the probes the
    DENY blocks, which may be some of the allow's ranges and not all.

    A DENY with destination ranges blocks a probe only if the probe's address
    family has a destination range that `_destination_match` matches: an
    IPv4-only destination does not meet IPv6 probes."""
    sources = _source_networks(deny)
    families = None
    if deny.get("destinationRanges"):
        families = set()
        for value in deny["destinationRanges"]:
            try:
                families.add(ipaddress.ip_network(str(value), strict=False).version)
            except ValueError:
                continue
        families &= MATCHED_DESTINATION_VERSIONS
    return [
        probe for probe in _health_check_networks(allow)
        if (families is None or probe.version in families)
        and any(probe.version == source.version and probe.subnet_of(source) for source in sources)
    ]


def _covers_targets(deny: dict, allow: dict) -> bool:
    """Whether `deny` applies to every instance `allow` applies to: no target
    restriction, or target tags (or target service accounts) that include all
    of the allow's. Tags against service accounts cannot be compared without
    the instances, so that pair is not covered."""
    deny_tags = {t.lower() for t in deny.get("targetTags") or []}
    deny_accounts = {a.lower() for a in deny.get("targetServiceAccounts") or []}
    if not deny_tags and not deny_accounts:
        return True
    allow_tags = {t.lower() for t in allow.get("targetTags") or []}
    allow_accounts = {a.lower() for a in allow.get("targetServiceAccounts") or []}
    if deny_tags:
        return bool(allow_tags) and allow_tags <= deny_tags
    return bool(allow_accounts) and allow_accounts <= deny_accounts


def _shadows_health_check(deny: dict, allow: dict, project: str) -> bool:
    """Whether the DENY `deny` can override the allow `allow`: an enabled
    INGRESS DENY on the same network, at the allow's priority or above (a DENY
    wins a tie), covering every TCP port the allow opens. These are the cheap
    tests. Which probe ranges it blocks (`_blocked_probes`) and which instances
    it reaches are decided after, in `health_check_shadowed`: a DENY with a
    narrower target still blocks the instances that carry both, and a DENY with
    destination ranges blocks those whose addresses the ranges hold
    (`_destination_match`)."""
    if not deny.get("denied") or deny.get("disabled"):
        return False
    if (deny.get("direction") or INGRESS).upper() != INGRESS:
        return False
    if _network_key(deny.get("network", ""), project) != _network_key(allow.get("network", ""), project):
        return False
    if deny.get("priority", DEFAULT_FIREWALL_PRIORITY) > allow.get("priority", DEFAULT_FIREWALL_PRIORITY):
        return False
    return _ranges_cover(_tcp_port_ranges(deny.get("denied") or []), _tcp_port_ranges(allow.get("allowed") or []))


def _destination_match(deny: dict, inst: dict, project: str) -> str:
    """How the DENY's `destinationRanges` hold an address health-check probes
    reach `inst` at, on the interface on the DENY's network:
    `DESTINATION_MATCH_FULL` for its internal IPv4 address (`networkIP`), where
    proxy load balancers probe, or an alias IP range wholly inside a range;
    `DESTINATION_MATCH_PARTIAL_ALIAS` when a range only overlaps part of an
    alias IP range, where `GCE_VM_IP_PORT` NEGs probe a Pod: which of its
    addresses hold a backend is not read, so the overlap counts, and the
    excerpt says so; "" for no match.

    A load balancer's IP is not an address of the instance, so GKE's
    `k8s-fw-<hash>-deny` rules (all protocols from 0.0.0.0/0, aimed at one
    load balancer's IP) do not reach it, nor do a passthrough Network Load
    Balancer's probes, which keep that IP as their destination. IPv6 ranges are
    not matched (`HC_SHADOW_DESTINATION_BLIND_SPOT`). A rule without
    destination ranges applies to every address."""
    if not deny.get("destinationRanges"):
        return DESTINATION_MATCH_FULL
    ranges = []
    for value in deny["destinationRanges"]:
        try:
            net = ipaddress.ip_network(str(value), strict=False)
        except ValueError:
            continue
        if net.version in MATCHED_DESTINATION_VERSIONS:
            ranges.append(net)
    network = _network_key(deny.get("network", ""), project)
    found = ""
    for nic in inst.get("networkInterfaces") or []:
        if not isinstance(nic, dict) or _network_key(nic.get("network", ""), project) != network:
            continue
        try:
            address = ipaddress.ip_address(str(nic.get("networkIP", "")))
        except ValueError:
            address = None
        if address is not None and any(address in net for net in ranges):
            return DESTINATION_MATCH_FULL
        for alias in nic.get("aliasIpRanges") or []:
            if not isinstance(alias, dict):
                continue
            try:
                alias_net = ipaddress.ip_network(str(alias.get("ipCidrRange", "")), strict=False)
            except ValueError:
                continue
            if any(alias_net.version == net.version and alias_net.subnet_of(net) for net in ranges):
                return DESTINATION_MATCH_FULL
            if any(alias_net.overlaps(net) for net in ranges):
                found = DESTINATION_MATCH_PARTIAL_ALIAS
    return found


def _only_single_destinations(rule: dict) -> bool:
    """Whether the rule has destination ranges and every one names a single
    address (a bare IP, a /32 or a /128), the shape of GKE's per-load-balancer
    DENYs. `_single_addresses` drops what it cannot parse, so a count of the
    parsed singles against the entries tells a wider or unreadable one apart."""
    ranges = rule.get("destinationRanges") or []
    return bool(ranges) and len(_single_addresses(rule)) == len({str(value) for value in ranges})


def _admitted_first(
    deny: dict, allow: dict, firewalls: list, project: str, inst: dict | None, probes: list
) -> bool:
    """Whether the other enabled INGRESS allows on the same network, at a
    higher priority than `deny` (a lower number: the DENY wins a tie), with no
    destination ranges, already admit every probe `allow` admits: for each
    health-check range the allow names, the allows whose sources contain it
    open, between them, every TCP port the allow opens. That is the
    remediation §2.8 names, so the DENY then blocks no probe.

    With `inst`, the question is asked for that instance: the earlier allows
    are those whose target holds it, the way GCP picks the highest-priority
    rule that matches each instance. Without it, they are those whose targets
    cover the whole of the allow's, or the whole of the DENY's: either answers
    for every instance the DENY blocks there, seen or not. Only `probes` need
    admitting: the ranges the DENY blocks."""
    deny_priority = deny.get("priority", DEFAULT_FIREWALL_PRIORITY)
    network = _network_key(allow.get("network", ""), project)
    earlier = [
        rule for rule in firewalls
        if isinstance(rule, dict)
        and rule is not allow
        and rule.get("allowed")
        and not rule.get("disabled")
        and (rule.get("direction") or INGRESS).upper() == INGRESS
        and not rule.get("destinationRanges")
        and _network_key(rule.get("network", ""), project) == network
        and rule.get("priority", DEFAULT_FIREWALL_PRIORITY) < deny_priority
        and (
            _in_target(rule, inst, project) if inst is not None
            else _covers_targets(rule, allow) or _covers_targets(rule, deny)
        )
    ]
    if not earlier:
        return False
    wanted = _tcp_port_ranges(allow.get("allowed") or [])
    for probe in probes:
        opened = [
            port_range
            for rule in earlier
            if any(probe.version == source.version and probe.subnet_of(source) for source in _source_networks(rule))
            for port_range in _tcp_port_ranges(rule.get("allowed") or [])
        ]
        if not _ranges_cover(opened, wanted):
            return False
    return True


def _port_phrase(ranges: list[tuple[int, int]]) -> str:
    return ", ".join(str(low) if low == high else f"{low}-{high}" for low, high in sorted(set(ranges)))


def health_check_shadowed(
    firewalls: list,
    instances: list,
    project: str,
    autopilot_networks: dict | None = None,
    clusters_unread: list | set | None = None,
) -> tuple[list[dict], list[str]]:
    """`(hits, undecided)` for SOP 2.8. A hit is one DENY that shadows at least
    one health-check allow (`_shadows_health_check`) at a live instance visible
    to the audit identity that both rules' targets hold, and whose address the
    DENY's destination ranges hold if it has any: one hit per DENY,
    naming the allows it shadows and the probe ranges it blocks, because the
    DENY is what a reader goes and changes. A DENY that
    shadows only allows reaching no visible instance is undecided when an
    instance the audit cannot see can get the allow, as in §2.6: a
    target-scoped allow whose target no visible instance carries, or an allow
    with no target on a network that holds an Autopilot cluster. A DENY whose
    destination ranges are all single addresses is never undecided: those are
    GKE's per-load-balancer DENYs, aimed at an IP no instance holds."""
    allows = [
        rule for rule in firewalls or []
        if isinstance(rule, dict)
        and rule.get("allowed")
        and not rule.get("disabled")
        and (rule.get("direction") or INGRESS).upper() == INGRESS
        and _health_check_networks(rule)
    ]
    hits = []
    undecided = []
    for deny in firewalls or []:
        # Only an enabled DENY can shadow; the probe ranges are worked out for
        # those alone, since a project can hold thousands of allows.
        if not isinstance(deny, dict) or not deny.get("denied") or deny.get("disabled"):
            continue
        blocked_by: dict[int, list] = {}
        shadowed = []
        for allow in allows:
            if allow is deny or not _shadows_health_check(deny, allow, project):
                continue
            blocked = _blocked_probes(deny, allow)
            if not blocked or _admitted_first(deny, allow, firewalls, project, None, blocked):
                continue
            blocked_by[id(allow)] = blocked
            shadowed.append(allow)
        if not shadowed:
            continue
        # Keyed by the instance, not its name: two projects in a Shared VPC
        # can each hold a backend of the same name. Value: (label, project, zone).
        affected: dict[str, tuple[str, str, str]] = {}
        reaching: list[dict] = []
        # The ranges each reaching allow still loses at some instance: a range
        # an earlier allow admits at every instance named is not named.
        still_blocked: set[str] = set()
        # The instances reached only through part of an alias IP range.
        partial_alias: set[str] = set()
        unsure: list[str] = []
        for allow in shadowed:
            in_target = [
                inst for inst in instances or []
                if isinstance(inst, dict)
                and inst.get("status", INSTANCE_RUNNING) in LIVE_INSTANCE_STATUSES
                and _in_target(allow, inst, project)
                and _in_target(deny, inst, project)
                and _destination_match(deny, inst, project)
            ]
            live = [
                inst for inst in in_target
                if not _admitted_first(deny, allow, firewalls, project, inst, blocked_by[id(allow)])
            ]
            if in_target and not live:
                # Every live instance both rules reach is admitted first by
                # another allow that matches it: the DENY blocks none of them.
                continue
            if not live and _only_single_destinations(deny):
                # GKE's per-load-balancer DENYs name one load balancer IP,
                # which no instance holds: undecided here would be one line
                # per LoadBalancer Service on each Autopilot network. A wider
                # range can hold an unseen node, so it goes on below.
                continue
            for inst in live:
                origin = inst.get(ORIGIN_PROJECT_KEY, project)
                name = str(inst.get("name", ""))
                key = inst.get("selfLink") or f"{origin}/{inst.get('zone', '')}/{name}"
                label = name if origin == project else f"{name} ({origin})"
                affected.setdefault(key, (label, origin, _last_segment(str(inst.get("zone", "")))))
                if _destination_match(deny, inst, project) == DESTINATION_MATCH_PARTIAL_ALIAS:
                    partial_alias.add(key)
            if live:
                still_blocked.update(
                    str(probe) for probe in blocked_by[id(allow)]
                    if any(not _admitted_first(deny, allow, firewalls, project, inst, [probe]) for inst in live)
                )
                reaching.append(allow)
                continue
            target_scoped = allow.get("targetTags") or allow.get("targetServiceAccounts")
            network = _network_key(allow.get("network", ""), project)
            if target_scoped and not any(
                isinstance(inst, dict) and _in_target(allow, inst, project) for inst in instances or []
            ):
                unsure.append(str(allow.get("name", "")))
            elif not target_scoped and (
                (autopilot_networks or {}).get(network)
                or {project, network.split("/")[1]} & set(clusters_unread or ())
            ):
                unsure.append(str(allow.get("name", "")))
        if not affected:
            if unsure:
                undecided.append(f"{deny.get('name', '')} (shadowing {', '.join(sorted(unsure))})")
            continue
        names = sorted(str(allow.get("name", "")) for allow in reaching)
        extra_allows = len(names) - MAX_NAMED_SHADOWED_ALLOWS
        # Two instances of one name in one project are told apart by zone.
        label_count: dict[str, int] = {}
        for label, _, _ in affected.values():
            label_count[label] = label_count.get(label, 0) + 1
        display = {
            key: label if label_count[label] == 1 else f"{label} in {zone}"
            for key, (label, _, zone) in affected.items()
        }
        instance_names = sorted(display.values())
        partial_names = sorted(display[key] for key in partial_alias)
        extra_partial = len(partial_names) - MAX_NAMED_EXPOSED_INSTANCES
        extra_instances = len(instance_names) - MAX_NAMED_EXPOSED_INSTANCES
        allow_ports = [r for allow in reaching for r in _tcp_port_ranges(allow.get("allowed") or [])]
        blocked_ranges = sorted(still_blocked)
        destinations = [str(value) for value in deny.get("destinationRanges") or []]
        hits.append({
            "object": f"FirewallRule/{deny.get('name', '')}",
            "excerpt": (
                f"DENY at priority {deny.get('priority', DEFAULT_FIREWALL_PRIORITY)} from "
                f"{', '.join(deny.get('sourceRanges') or [WORLD_IPV4_RANGE])} blocks the health-check "
                f"probes from {', '.join(blocked_ranges)} that allow rule(s) {', '.join(names[:MAX_NAMED_SHADOWED_ALLOWS])}"
                + (f", +{extra_allows} more" if extra_allows > 0 else "")
                + f" admit on tcp:{_port_phrase(allow_ports)}; {_target_scope_phrase(deny)}"
                + (f", destinationRanges {', '.join(destinations)}" if destinations else "")
                + f"; {len(instance_names)} instance(s) visible to the audit identity are in both rules' targets"
                + (" and hold an address in the DENY's destination ranges" if destinations else "")
                + f": {', '.join(instance_names[:MAX_NAMED_EXPOSED_INSTANCES])}"
                + (f", +{extra_instances} more" if extra_instances > 0 else "")
                + service_clause(SERVICE_SUBJECT_SHADOWED, reaching)
                + (
                    "; " + HC_SHADOW_PARTIAL_ALIAS_NOTE.format(
                        names=", ".join(partial_names[:MAX_NAMED_EXPOSED_INSTANCES])
                        + (f", +{extra_partial} more" if extra_partial > 0 else "")
                    )
                    if partial_names else ""
                )
                + f"; {HC_SHADOW_BLIND_SPOT}"
                + (f"; {HC_SHADOW_DESTINATION_BLIND_SPOT}" if destinations else "")
            ),
            "projects": sorted({origin for _, origin, _ in affected.values()}),
        })
    return hits, sorted(undecided)


def hc_shadow_limitation(undecided: list[str]) -> str:
    """The project target's limitations sentence for undecided DENY rules, or ""."""
    if not undecided:
        return ""
    return UNDECIDED_HC_SHADOW_LIMITATION.format(count=len(undecided), names=", ".join(undecided))


def owning_service(rule: dict) -> str:
    """The `<namespace>/<name>` of the Service GKE wrote a per-Service rule for,
    read from the rule's own JSON description, or "". Best effort: a rule
    without a `k8s-`/`k8s2-` prefix, with no description, with one that is not
    a JSON object (a person can write any description), or whose value is not
    a Service reference names no Service."""
    if not isinstance(rule, dict) or not str(rule.get("name", "")).startswith(SERVICE_RULE_PREFIXES):
        return ""
    description = rule.get("description")
    if not isinstance(description, str):
        return ""
    try:
        parsed = json.loads(description)
    except ValueError:
        return ""
    if not isinstance(parsed, dict):
        return ""
    for key in SERVICE_NAME_KEYS:
        value = parsed.get(key)
        if isinstance(value, str) and SERVICE_REF_RE.fullmatch(value):
            return value
    return ""


def owning_services(rules: list[dict]) -> list[str]:
    """The Services `rules` were written for, each once, sorted."""
    return sorted({service for service in (owning_service(rule) for rule in rules) if service})


def service_clause(subject: str, rules: list[dict]) -> str:
    """The SERVICE_CLAUSE naming the Services GKE wrote `rules` for, or ""."""
    services = owning_services(rules)
    return SERVICE_CLAUSE.format(subject=subject, services=", ".join(services)) if services else ""


def xpn_status(project: str) -> tuple[str | None, str, str, float]:
    """`(status, command, stdout, seconds)`: the project's `xpnProjectStatus`
    ("" when the read gives none), or None as the status when the read failed,
    with the failure in place of the stdout. A failed read leaves the
    project's dead-tag rules undecided and is not recorded as a read that
    passed."""
    cmd = project_commands(project)["xpn_status"]
    info, error, stdout, seconds = read_gcloud_json(cmd)
    # A project that is neither host nor service has no `xpnProjectStatus`,
    # and the projection then prints `null` (seen on a live project): a read
    # that passed, with no status.
    if error is None and info is None:
        info = {}
    if error is None and not isinstance(info, dict):
        error = f"`{shlex.join(cmd)}` returned {type(info).__name__}"
    if error is not None:
        return None, shlex.join(cmd), error[:ERROR_EXCERPT_CHARS], seconds
    return str(info.get(XPN_STATUS_FIELD) or ""), shlex.join(cmd), stdout, seconds


def cluster_id_prefixes(clusters: list) -> tuple[set[str], bool]:
    """The id prefixes of the listed clusters, as their node tags carry them,
    and whether every listed cluster had an id to take one from."""
    prefixes: set[str] = set()
    complete = True
    for cluster in clusters or []:
        if not isinstance(cluster, dict):
            continue
        cluster_id = cluster.get(CLUSTER_ID_FIELD)
        if isinstance(cluster_id, str) and len(cluster_id) >= CLUSTER_ID_PREFIX_CHARS:
            prefixes.add(cluster_id[:CLUSTER_ID_PREFIX_CHARS].lower())
        else:
            complete = False
    return prefixes, complete


def _dead_cluster_tags(rule: dict, live: set[str]) -> list[re.Match] | None:
    """The node tags of a GKE rule whose every target is the node tag of a
    cluster not in `live`, or None: a rule a person named, one that targets
    anything else (another tag, a service account, every instance), or one
    that targets a live cluster's nodes is not orphaned."""
    if not str(rule.get("name", "")).startswith(GKE_MANAGED_RULE_PREFIXES):
        return None
    tags = rule.get("targetTags") or []
    if not tags or rule.get("targetServiceAccounts"):
        return None
    matches = [GKE_NODE_TAG_RE.fullmatch(str(tag)) for tag in tags]
    if not all(matches) or any(match.group("id") in live for match in matches):
        return None
    return matches


def tag_carriers(instances: list, clusters_by_project: dict) -> dict[str, list[str]]:
    """Network tag to what still carries it: every listed instance, whatever
    its state (a stopped VM gets its rules back when it starts), each node
    pool's `config.tags`, and an Autopilot cluster's
    `nodePoolAutoConfig.networkTags.tags`."""
    carriers: dict[str, list[str]] = {}
    for inst in instances or []:
        if not isinstance(inst, dict):
            continue
        origin = inst.get(ORIGIN_PROJECT_KEY, "")
        label = CARRIER_INSTANCE.format(name=inst.get("name", "")) + (
            CARRIER_INSTANCE_PROJECT.format(project=origin) if origin else ""
        )
        for tag in (inst.get(INSTANCE_TAGS_FIELD) or {}).get(TAG_ITEMS_FIELD) or []:
            carriers.setdefault(str(tag), []).append(label)
    for project, clusters in clusters_by_project.items():
        for cluster in clusters or []:
            if not isinstance(cluster, dict):
                continue
            ref = f"{project}/{cluster.get('location', '')}/{cluster.get('name', '')}"
            auto = (
                ((cluster.get(AUTO_CONFIG_FIELD) or {}).get(AUTO_NETWORK_TAGS_FIELD) or {}).get(AUTO_TAGS_FIELD) or []
            )
            for tag in auto:
                carriers.setdefault(str(tag), []).append(CARRIER_CLUSTER.format(ref=ref))
            for pool in cluster.get(NODE_POOLS_FIELD) or []:
                if not isinstance(pool, dict):
                    continue
                for tag in (pool.get(NODE_POOL_CONFIG_FIELD) or {}).get(NODE_POOL_TAGS_FIELD) or []:
                    carriers.setdefault(str(tag), []).append(
                        CARRIER_NODE_POOL.format(ref=ref, pool=pool.get("name", ""))
                    )
    return carriers


def _parse_timestamp(text: str) -> datetime.datetime | None:
    """An RFC 3339 timestamp, offset included, or None."""
    try:
        parsed = datetime.datetime.fromisoformat(text.replace(TIMESTAMP_ZULU, UTC_OFFSET))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def _created_during_run(rule: dict, started: str | None) -> str:
    """Why a rule is too new to judge, or "": created after the run began, or
    with a creationTimestamp the collector cannot read. A rule without the
    field (a fixture, not gcloud) is judged."""
    created = rule.get("creationTimestamp")
    if not started or created is None:
        return ""
    when = _parse_timestamp(str(created))
    if when is None:
        return ORPHAN_CREATED_UNREAD.format(created=str(created))
    began = _parse_timestamp(started)
    if began is not None and when > began:
        return ORPHAN_CREATED_DURING_RUN.format(created=created, started=started)
    return ""


def orphaned_cluster_rules(
    firewalls: list,
    project: str,
    live: set[str],
    shared: dict | None = None,
    unknown: str = "",
    carriers: dict | None = None,
    started: str | None = None,
) -> tuple[list[dict], list[str]]:
    """`(hits, undecided)` for SOP 2.9: the GKE rules whose target node tags
    name only clusters whose id prefix is not in `live`. Such a rule is
    undecided, not orphaned, when `unknown` says why the clusters that could
    own it were not all read; when its network is shared with other projects
    (`shared`: network key to those projects), since a Shared VPC host serves
    service projects the scope may not hold; when a live VM or node pool still
    carries one of its tags (`carriers`: tag to carrier names); or when it was
    created after the run began at `started`."""
    hits = []
    undecided = []
    for rule in firewalls or []:
        if not isinstance(rule, dict):
            continue
        matches = _dead_cluster_tags(rule, live)
        if not matches:
            continue
        name = str(rule.get("name", ""))
        sharers = sorted((shared or {}).get(_network_key(rule.get("network", ""), project), ()))
        carried = sorted({c for m in matches for c in (carriers or {}).get(m.group(0), [])})
        extra = len(carried) - MAX_NAMED_TAG_CARRIERS
        reason = (
            unknown
            or (ORPHAN_SHARED_NETWORK.format(projects=", ".join(sharers)) if sharers else "")
            or (ORPHAN_TAG_CARRIED.format(
                carriers=", ".join(carried[:MAX_NAMED_TAG_CARRIERS]) + (MORE_SUFFIX.format(count=extra) if extra > 0 else "")
            ) if carried else "")
            or _created_during_run(rule, started)
        )
        if reason:
            undecided.append(f"{name} ({reason})")
            continue
        clusters = sorted({f"{m.group('cluster')} (id starting {m.group('id')})" for m in matches})
        head = (
            f"targets node tag(s) {', '.join(sorted(m.group(0) for m in matches))} of GKE cluster(s) "
            f"{', '.join(clusters)}, which no clusters list the audit read returns"
            + service_clause(SERVICE_SUBJECT_RULE, [rule])
            + f"; {ORPHAN_DENY_CLAUSE if rule.get('denied') else ORPHAN_ALLOW_CLAUSE}"
            + ("; the rule is disabled" if rule.get("disabled") else "")
            + "; "
        )
        budget = EXCERPT_CHARS_CAP - len(head) - len(ORPHAN_BLIND_SPOT.format(templates=""))
        hits.append({
            "object": f"FirewallRule/{name}",
            "excerpt": head + ORPHAN_BLIND_SPOT.format(templates=templates_clause(project, matches, budget)),
        })
    return hits, sorted(undecided)


def templates_clause(project: str, matches: list[re.Match], budget: int = EXCERPT_CHARS_CAP) -> str:
    """ORPHAN_TEMPLATES_CLAUSE naming the instance-templates read for a flagged
    rule's project and its first MAX_TEMPLATE_TAGS dead node tags (counting the
    rest), as many as fit in `budget` characters; "" when none fits or the
    project id cannot be printed in the command. The tags fullmatched
    GKE_NODE_TAG_RE, so none needs quoting."""
    if not PROJECT_ID_RE.fullmatch(project):
        return ""
    tags = sorted({m.group(0) for m in matches})
    for count in range(min(len(tags), MAX_TEMPLATE_TAGS), 0, -1):
        named = tags[:count]
        value = named[0] if count == 1 else TEMPLATE_TAGS_ANY_OF.format(tags=TEMPLATE_TAGS_SEPARATOR.join(named))
        command = shlex.join(
            [*TEMPLATES_LIST_ARGV, f"{PROJECT_FLAG}={project}", TEMPLATE_TAGS_FILTER.format(tags=value)]
        )
        rest = TEMPLATE_TAGS_REST.format(named=count, total=len(tags), rest=len(tags) - count) if len(tags) > count else ""
        clause = ORPHAN_TEMPLATES_CLAUSE.format(command=command, rest=rest)
        if len(clause) <= budget:
            return clause
    return ""


def orphan_limitation(undecided: list[str]) -> str:
    """The project target's limitations sentence for undecided orphan rules, or ""."""
    if not undecided:
        return ""
    return UNDECIDED_ORPHAN_LIMITATION.format(count=len(undecided), names=", ".join(undecided))


def _cluster_network(cluster: dict, project: str) -> str:
    """A listed cluster's network key."""
    network = (cluster.get("networkConfig") or {}).get("network") or cluster.get("network", "")
    return _network_key(network, project)


def shared_networks(clusters_by_project: dict, instances: list) -> dict[str, set[str]]:
    """Network key to the projects other than its own whose clusters or
    instances sit on it: the Shared VPC networks the run can see."""
    shared: dict[str, set[str]] = {}

    def note(network: str, user: str) -> None:
        # `_network_key` always gives `projects/<owner>/global/networks/<name>`.
        if network.split("/")[1] != user:
            shared.setdefault(network, set()).add(user)

    for project, clusters in clusters_by_project.items():
        for cluster in clusters:
            if isinstance(cluster, dict):
                note(_cluster_network(cluster, project), project)
    for inst in instances or []:
        if not isinstance(inst, dict):
            continue
        origin = inst.get(ORIGIN_PROJECT_KEY, "")
        for nic in inst.get("networkInterfaces") or []:
            if isinstance(nic, dict) and origin:
                note(_network_key(nic.get("network", ""), origin), origin)
    return shared


def fleet_cluster_view(
    projects: list[str], api_off: list[str], cluster_cache: dict, network_hosts: list | set = ()
) -> dict:
    """What the clusters reads of the whole run say about which clusters exist:
    the id prefixes of every listed cluster (`live`), the clusters by project
    that were read whole (`clusters`), the projects whose read failed, was
    partial or was never made (`unread`), those whose listing gave a cluster no
    id (`idless`), and those whose Kubernetes Engine API is off (`gke_off`)."""
    view: dict = {"live": set(), "clusters": {}, "unread": [], "idless": [], "gke_off": []}
    for project in projects:
        # A declared host outside the sweep makes no clusters read: its
        # clusters are its service projects', which the sweep reads.
        if project in api_off or project in network_hosts:
            continue
        cached = cluster_cache.get(project)
        if cached is None:
            view["unread"].append(project)
            continue
        clusters, error, partial = cached
        if clusters == API_DISABLED:
            view["gke_off"].append(project)
            continue
        if error is not None or not isinstance(clusters, list) or partial:
            view["unread"].append(project)
            if isinstance(clusters, list):
                view["live"].update(cluster_id_prefixes(clusters)[0])
            continue
        prefixes, complete = cluster_id_prefixes(clusters)
        view["live"].update(prefixes)
        view["clusters"][project] = clusters
        if not complete:
            view["idless"].append(project)
    return view


def orphan_unknown(
    project: str,
    view: dict,
    fleet_complete: bool,
    xpn: str | None = "",
    declared_host: bool = False,
    xpn_error: str = "",
) -> str:
    """Why the orphan verdicts of `project`'s rules cannot be decided, or "".

    A Shared VPC host's GKE rules can serve service projects the scope does
    not hold, so a host (`declared_host`, or `xpn` HOST) is always held, and
    the fleet-wide gaps are named after it. `xpn` None means the host-status
    read failed (`xpn_error`): the project may be a host, so it is held too.
    A project that is not a host serves only its own clusters, so only its
    own clusters read decides: another project's failed read, or a run that
    read one project, does not hold it. With the Kubernetes Engine API off it
    holds no cluster, so its GKE rules are decided against none."""
    if declared_host or xpn == XPN_HOST:
        gaps = []
        if not fleet_complete:
            gaps.append(ORPHAN_FLEET_INCOMPLETE)
        if view["unread"]:
            gaps.append(ORPHAN_CLUSTERS_UNREAD.format(projects=", ".join(sorted(view["unread"]))))
        if view.get("instances_unread"):
            gaps.append(ORPHAN_INSTANCES_UNREAD.format(projects=", ".join(view["instances_unread"])))
        head = ORPHAN_DECLARED_HOST if declared_host else ORPHAN_XPN_HOST
        return LIMITATION_JOINER.join([head, *gaps])
    if xpn is None:
        return ORPHAN_XPN_UNREAD.format(error=xpn_error)
    if project in view["unread"]:
        return ORPHAN_CLUSTERS_UNREAD.format(projects=project)
    if project in view["idless"]:
        return ORPHAN_IDS_UNREAD.format(projects=project)
    if project in view.get("instances_unread", ()):
        return ORPHAN_INSTANCES_UNREAD.format(projects=project)
    return ""


def _cluster_network_key(cluster: dict, project: str) -> str:
    """The VPC network key (`projects/<owner>/global/networks/<name>`) for `cluster`."""
    network = (cluster.get("networkConfig") or {}).get("network") or cluster.get("network") or ""
    if network:
        return _network_key(str(network), project)
    subnetwork = (cluster.get("networkConfig") or {}).get("subnetwork") or cluster.get("subnetwork") or ""
    sub_key = subnet_key(str(subnetwork), project)
    owner = sub_key[0] if sub_key else project
    inferred_net = (sub_key[2] if sub_key else str(subnetwork).strip()) or DEFAULT_NETWORK_NAME
    return _network_key(inferred_net, owner)


def _cluster_subnet_keys(cluster: dict, project: str) -> set[tuple[str, str, str]]:
    """Every `(project, region, subnet)` key configured on `cluster` or its `nodePools`."""
    keys: set[tuple[str, str, str]] = set()
    region = region_of_location(str(cluster.get("location", "")))
    for raw in ((cluster.get("networkConfig") or {}).get("subnetwork"), cluster.get("subnetwork")):
        if not isinstance(raw, str) or not raw.strip():
            continue
        parsed = subnet_key(raw, project)
        if parsed:
            keys.add(parsed)
            break
        elif region:
            keys.add((project, region, raw.strip()))
            break
    for pool in cluster.get("nodePools") or []:
        if not isinstance(pool, dict):
            continue
        raw = (pool.get("networkConfig") or {}).get("subnetwork")
        if not isinstance(raw, str) or not raw.strip():
            continue
        parsed = subnet_key(raw, project)
        if parsed:
            keys.add(parsed)
        elif region:
            keys.add((project, region, raw.strip()))
    return keys


def _rule_network_key(rule: dict, default_project: str) -> str:
    """The VPC network key for a firewall rule, router, forwarding rule, or
    backend service, resolved against its `_origin_project` when relative."""
    origin = str(rule.get(ORIGIN_PROJECT_KEY, default_project))
    network = rule.get("network") or DEFAULT_NETWORK_NAME
    return _network_key(str(network), origin)


def _extract_string_items(raw: object) -> set[str]:
    """Lowercase string items from a list or a `{"items": [...]}` dict."""
    if isinstance(raw, dict):
        raw = raw.get("items")
    if not isinstance(raw, (list, tuple, set)):
        return set()
    return {str(item).lower() for item in raw if isinstance(item, str) and item.strip()}


def _cluster_node_tags_and_accounts(cluster: dict) -> tuple[set[str], set[str]]:
    """`(tags, service_accounts)` unioned across `cluster` and its `nodePools`."""
    all_tags: set[str] = set()
    all_accounts: set[str] = set()
    for pool_tags, pool_sas in _cluster_node_pool_targets(cluster):
        all_tags |= pool_tags
        all_accounts |= pool_sas
    return all_tags, all_accounts


def _cluster_node_pool_targets(cluster: dict) -> list[tuple[set[str], set[str]]]:
    """One `(tags, service_accounts)` target set per node pool on `cluster` (or
    one cluster-level target set when `nodePools` is omitted or empty)."""
    auto_tags = (
        ((cluster.get(AUTO_CONFIG_FIELD) or {}).get(AUTO_NETWORK_TAGS_FIELD) or {}).get(AUTO_TAGS_FIELD)
    )
    base_tags = (
        _extract_string_items(cluster.get("tags"))
        | _extract_string_items(cluster.get("targetTags"))
        | _extract_string_items(auto_tags)
    )
    base_accounts: set[str] = set()
    cluster_sa = cluster.get("serviceAccount")
    if isinstance(cluster_sa, str) and cluster_sa.strip() and cluster_sa.strip().lower() != DEFAULT_SERVICE_ACCOUNT:
        base_accounts.add(cluster_sa.strip().lower())
    targets: list[tuple[set[str], set[str]]] = []
    for pool in cluster.get("nodePools") or []:
        if not isinstance(pool, dict):
            continue
        config = pool.get("config") or {}
        pool_tags = set(base_tags) | _extract_string_items(pool.get("tags"))
        pool_accounts = set()
        if isinstance(config, dict):
            pool_tags |= _extract_string_items(config.get("tags"))
            pool_sa = config.get("serviceAccount")
            if isinstance(pool_sa, str) and pool_sa.strip() and pool_sa.strip().lower() != DEFAULT_SERVICE_ACCOUNT:
                pool_accounts.add(pool_sa.strip().lower())
        direct_sa = pool.get("serviceAccount")
        if isinstance(direct_sa, str) and direct_sa.strip() and direct_sa.strip().lower() != DEFAULT_SERVICE_ACCOUNT:
            pool_accounts.add(direct_sa.strip().lower())
        if not pool_accounts:
            pool_accounts = set(base_accounts)
        targets.append((pool_tags, pool_accounts))
    if not targets:
        targets.append((base_tags, base_accounts))
    return targets


def _tag_matches_cluster(
    tag: str,
    cluster_name: str,
    cluster_tags: set[str],
    cluster_id: str = "",
) -> bool:
    """Whether a firewall target tag covers `cluster`'s nodes: an explicit tag on
    the node pool, GKE's auto-generated `gke-<cluster>-<id8>-node` tag matched
    by `cluster_id` when present (or `gke-<cluster>[-<hash>]-node` by name when
    `cluster_id` is absent), or a generic `gke-node` tag when the pool listing
    carries no explicit custom tags."""
    if tag in cluster_tags:
        return True
    lowered_name = cluster_name.lower()
    id_prefix = cluster_id.strip().lower()[:CLUSTER_ID_PREFIX_CHARS]
    if len(id_prefix) == CLUSTER_ID_PREFIX_CHARS:
        match = GKE_NODE_TAG_RE.fullmatch(tag)
        if match:
            return match.group("id") == id_prefix and (
                not lowered_name or lowered_name.startswith(match.group("cluster"))
            )
    elif lowered_name:
        prefix = f"{GKE_NODE_TAG_PREFIX}{lowered_name}"
        if tag == prefix:
            return True
        if tag.startswith(f"{prefix}-") and GKE_AUTO_NODE_TAG_SUFFIX_RE.match(tag[len(prefix) + 1 :]):
            return True
    if cluster_tags:
        return False
    return tag in GKE_GENERIC_NODE_TAGS


def _cluster_subnet_cidrs(
    cluster: dict,
    project: str,
    subnet_cidrs: dict[tuple[str, str, str], ipaddress.IPv4Network] | None = None,
) -> list[ipaddress.IPv4Network]:
    """Known IPv4 node subnet CIDRs for `cluster` from `subnet_cidrs` (or
    `SUBNET_CIDRS` populated by the subnet sweep) and from explicit CIDR fields
    on `cluster` (`ipAllocationPolicy.nodeIpv4CidrBlock`, `nodeIpv4Cidr`)."""
    cidr_map = SUBNET_CIDRS if subnet_cidrs is None else subnet_cidrs
    found: list[ipaddress.IPv4Network] = []
    for key in sorted(_cluster_subnet_keys(cluster, project)):
        net = cidr_map.get(key)
        if isinstance(net, ipaddress.IPv4Network):
            found.append(net)
    policy = cluster.get("ipAllocationPolicy") if isinstance(cluster.get("ipAllocationPolicy"), dict) else {}
    for raw in (
        policy.get("nodeIpv4CidrBlock"),
        policy.get("nodeIpv4Cidr"),
        cluster.get("nodeIpv4Cidr"),
    ):
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            net = ipaddress.ip_network(raw.strip(), strict=False)
        except ValueError:
            continue
        if isinstance(net, ipaddress.IPv4Network):
            found.append(net)
    return list(ipaddress.collapse_addresses(found)) if found else []


def _ingress_destination_networks(rule: dict) -> list[ipaddress.IPv4Network]:
    """Multi-address IPv4 destination ranges on an INGRESS rule, or `[0.0.0.0/0]`
    when `destinationRanges` is omitted. Single-address `/32` or `/128` ranges
    (such as GKE 1.35.1+'s `k8s-fw-<hash>-deny` rules aimed at one external
    LoadBalancer VIP) are ignored."""
    ranges = rule.get("destinationRanges") or []
    if not ranges:
        return [WORLD_IPV4_NETWORK]
    nets: list[ipaddress.IPv4Network] = []
    for value in ranges:
        try:
            net = ipaddress.ip_network(str(value), strict=False)
        except ValueError:
            continue
        if isinstance(net, ipaddress.IPv4Network) and net.num_addresses > 1:
            nets.append(net)
    return list(ipaddress.collapse_addresses(nets)) if nets else []


def _ingress_denied_destination_slices(
    rule: dict,
    cluster_subnet_cidrs: list[ipaddress.IPv4Network] | None = None,
) -> list[ipaddress.IPv4Network]:
    """Collapsed IPv4 destination slices of `rule` that reach the cluster's
    nodes. When `cluster_subnet_cidrs` is non-empty, returns the intersection
    of `_ingress_destination_networks(rule)` with `cluster_subnet_cidrs`; when
    empty, returns `_ingress_destination_networks(rule)`."""
    dest_nets = _ingress_destination_networks(rule)
    if not dest_nets:
        return []
    subnet_cidrs = cluster_subnet_cidrs or []
    if not subnet_cidrs:
        return dest_nets
    slices: list[ipaddress.IPv4Network] = []
    for sub in subnet_cidrs:
        slices.extend(_networks_intersect_cidr(dest_nets, sub))
    return list(ipaddress.collapse_addresses(slices)) if slices else []


def _ingress_destinations_cover_nodes(
    rule: dict,
    cluster_subnet_cidrs: list[ipaddress.IPv4Network] | None = None,
) -> bool:
    """Whether an INGRESS rule's `destinationRanges` overlap the cluster's
    nodes (omitted = `0.0.0.0/0`, or at least one multi-address IPv4 range
    overlapping `cluster_subnet_cidrs` when known)."""
    return bool(_ingress_denied_destination_slices(rule, cluster_subnet_cidrs))


def _rule_covers_cluster_nodes(
    rule: dict,
    cluster: dict,
    cluster_tags: set[str],
    cluster_sas: set[str],
    cluster_subnet_cidrs: list[ipaddress.IPv4Network] | None = None,
) -> bool:
    """Whether `rule` applies to a node pool with `(cluster_tags, cluster_sas)`
    by target tags, target service accounts, and (for INGRESS) destination ranges."""
    direction = (rule.get("direction") or INGRESS).upper()
    if direction == INGRESS and not _ingress_destinations_cover_nodes(rule, cluster_subnet_cidrs):
        return False
    rule_tags = _extract_string_items(rule.get("targetTags"))
    rule_sas = _extract_string_items(rule.get("targetServiceAccounts"))
    if not rule_tags and not rule_sas:
        return True
    cluster_name = str(cluster.get("name", ""))
    cluster_id = str(cluster.get(CLUSTER_ID_FIELD, "") or "")
    if rule_tags and any(_tag_matches_cluster(t, cluster_name, cluster_tags, cluster_id) for t in rule_tags):
        return True
    if rule_sas and bool(rule_sas & cluster_sas):
        return True
    return False


def _rule_covered_pool_indices(
    rule: dict,
    cluster: dict,
    pool_targets: list[tuple[set[str], set[str]]],
    cluster_subnet_cidrs: list[ipaddress.IPv4Network] | None = None,
) -> set[int]:
    """Indices of `pool_targets` on `cluster` that `rule` covers."""
    return {
        idx
        for idx, (pool_tags, pool_sas) in enumerate(pool_targets)
        if _rule_covers_cluster_nodes(rule, cluster, pool_tags, pool_sas, cluster_subnet_cidrs)
    }


def _networks_overlap_cidr(
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network],
    cidr: ipaddress.IPv4Network,
) -> bool:
    """Whether any network in `networks` overlaps `cidr`."""
    return any(net.version == cidr.version and cidr.overlaps(net) for net in networks)


def _networks_intersect_cidr(
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network],
    cidr: ipaddress.IPv4Network,
) -> list[ipaddress.IPv4Network]:
    """The collapsed intersection of `networks` with `cidr`."""
    pieces = [
        cidr if cidr.prefixlen >= net.prefixlen else net
        for net in networks
        if isinstance(net, ipaddress.IPv4Network) and cidr.overlaps(net)
    ]
    if not pieces:
        return []
    return list(ipaddress.collapse_addresses(pieces))


def _networks_cover_targets(
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network],
    targets: list[ipaddress.IPv4Network],
) -> bool:
    """Whether the union of `networks` covers every address in every network in
    `targets`."""
    if not targets:
        return True
    collapsed_targets = list(ipaddress.collapse_addresses(targets))
    pieces: list[ipaddress.IPv4Network] = []
    for target in collapsed_targets:
        for net in networks:
            if isinstance(net, ipaddress.IPv4Network) and target.overlaps(net):
                pieces.append(target if target.prefixlen >= net.prefixlen else net)
    if not pieces:
        return False
    return list(ipaddress.collapse_addresses(pieces)) == collapsed_targets


def _networks_cover_cidr(
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network],
    cidr: ipaddress.IPv4Network,
) -> bool:
    """Whether the union of `networks` covers every address in `cidr`."""
    return _networks_cover_targets(networks, [cidr])


def _rule_overlaps_source_cidr(rule: dict, cidr: ipaddress.IPv4Network) -> bool:
    """Whether an INGRESS rule's source ranges overlap `cidr`."""
    return _networks_overlap_cidr(_source_networks(rule), cidr)


def _rule_source_cidr_slices(rule: dict, cidr: ipaddress.IPv4Network) -> list[ipaddress.IPv4Network]:
    """The collapsed intersection of an INGRESS rule's source ranges with `cidr`."""
    return _networks_intersect_cidr(_source_networks(rule), cidr)


def _rules_cover_source_targets(rules: list[dict], targets: list[ipaddress.IPv4Network]) -> bool:
    """Whether the union of INGRESS `rules`'s source ranges covers every
    network in `targets`."""
    return _networks_cover_targets(
        [source for rule in rules for source in _source_networks(rule)],
        targets,
    )


def _rules_cover_source_cidr(rules: list[dict], cidr: ipaddress.IPv4Network) -> bool:
    """Whether the union of INGRESS `rules`'s source ranges covers `cidr`."""
    return _rules_cover_source_targets(rules, [cidr])


def _rules_cover_source_targets_and_ports(
    rules: list[dict],
    targets: list[ipaddress.IPv4Network],
    port_ranges: list[tuple[int, int]],
) -> bool:
    """Whether `rules` together open every TCP port in `port_ranges` across
    every network in `targets`."""
    if not targets or not port_ranges:
        return False
    if not rules:
        return False
    rule_port_ranges = [
        (rule, ranges)
        for rule in rules
        if (ranges := _tcp_port_ranges(rule.get("allowed") or []))
    ]
    if not rule_port_ranges:
        return False
    for p_low, p_high in port_ranges:
        cuts = {p_low, p_high + 1}
        for _, ranges in rule_port_ranges:
            for r_low, r_high in ranges:
                if p_low < r_low <= p_high:
                    cuts.add(r_low)
                if p_low <= r_high < p_high:
                    cuts.add(r_high + 1)
        ordered = sorted(cuts)
        for idx in range(len(ordered) - 1):
            seg = (ordered[idx], ordered[idx + 1] - 1)
            covering_rules = [
                rule for rule, ranges in rule_port_ranges if _ranges_cover(ranges, [seg])
            ]
            if not _rules_cover_source_targets(covering_rules, targets):
                return False
    return True


def _rules_cover_source_cidr_and_ports(
    rules: list[dict],
    cidr: ipaddress.IPv4Network,
    port_ranges: list[tuple[int, int]],
) -> bool:
    """Whether `rules` together open every TCP port in `port_ranges` across the
    whole of `cidr`."""
    return _rules_cover_source_targets_and_ports(rules, [cidr], port_ranges)


def _partition_dest_targets(
    rules: list[dict],
    dest_targets: list[ipaddress.IPv4Network],
) -> list[list[dict]] | None:
    """Partition `dest_targets` at every INGRESS rule's destination-range
    boundaries and return the covering rule subset per elementary slice, or
    `None` if any slice of `dest_targets` is uncovered."""
    if not dest_targets:
        return []
    rule_dests = [
        (rule, nets)
        for rule in rules
        if (nets := _ingress_destination_networks(rule))
    ]
    if not rule_dests:
        return None
    slices_rules: list[list[dict]] = []
    for target in ipaddress.collapse_addresses(dest_targets):
        t_low = int(target.network_address)
        t_high = int(target.broadcast_address)
        cuts = {t_low, t_high + 1}
        for _, nets in rule_dests:
            for net in nets:
                n_low = int(net.network_address)
                n_high = int(net.broadcast_address)
                if t_low < n_low <= t_high:
                    cuts.add(n_low)
                if t_low <= n_high < t_high:
                    cuts.add(n_high + 1)
        ordered = sorted(cuts)
        for idx in range(len(ordered) - 1):
            seg_low = ordered[idx]
            seg_high = ordered[idx + 1] - 1
            covering = [
                rule
                for rule, nets in rule_dests
                if any(
                    int(net.network_address) <= seg_low and seg_high <= int(net.broadcast_address)
                    for net in nets
                )
            ]
            if not covering:
                return None
            slices_rules.append(covering)
    return slices_rules


def _rules_cover_source_and_dest_targets(
    rules: list[dict],
    source_targets: list[ipaddress.IPv4Network],
    dest_targets: list[ipaddress.IPv4Network],
) -> bool:
    """Whether `rules` together cover every `(source, destination)` pair in
    `source_targets x dest_targets`."""
    if not source_targets or not dest_targets or not rules:
        return False
    dest_slices = _partition_dest_targets(rules, dest_targets)
    if dest_slices is None:
        return False
    return all(_rules_cover_source_targets(covering, source_targets) for covering in dest_slices)


def _rules_cover_source_dest_and_ports(
    rules: list[dict],
    source_targets: list[ipaddress.IPv4Network],
    dest_targets: list[ipaddress.IPv4Network],
    port_ranges: list[tuple[int, int]],
) -> bool:
    """Whether `rules` together open every TCP port in `port_ranges` across
    every `(source, destination)` pair in `source_targets x dest_targets`."""
    if not source_targets or not dest_targets or not port_ranges or not rules:
        return False
    dest_slices = _partition_dest_targets(rules, dest_targets)
    if dest_slices is None:
        return False
    return all(
        _rules_cover_source_targets_and_ports(covering, source_targets, port_ranges)
        for covering in dest_slices
    )


def _rules_open_any_health_check_port_across_source_and_dest(
    rules: list[dict],
    source_targets: list[ipaddress.IPv4Network],
    dest_targets: list[ipaddress.IPv4Network],
    port_ranges: list[tuple[int, int]],
) -> bool:
    """Whether `rules` together open at least one TCP port in `port_ranges`
    across every `(source, destination)` pair in `source_targets x dest_targets`."""
    if not source_targets or not dest_targets or not port_ranges or not rules:
        return False
    rule_port_ranges = [
        (rule, ranges)
        for rule in rules
        if (ranges := _tcp_port_ranges(rule.get("allowed") or []))
    ]
    if not rule_port_ranges:
        return False
    for p_low, p_high in port_ranges:
        cuts = {p_low, p_high + 1}
        for _, ranges in rule_port_ranges:
            for r_low, r_high in ranges:
                if p_low < r_low <= p_high:
                    cuts.add(r_low)
                if p_low <= r_high < p_high:
                    cuts.add(r_high + 1)
        ordered = sorted(cuts)
        for idx in range(len(ordered) - 1):
            seg = (ordered[idx], ordered[idx + 1] - 1)
            covering_rules = [
                rule for rule, ranges in rule_port_ranges if _ranges_cover(ranges, [seg])
            ]
            if _rules_cover_source_and_dest_targets(covering_rules, source_targets, dest_targets):
                return True
    return False


def _egress_destination_networks(rule: dict) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """The destination networks an EGRESS rule matches; omitted
    `destinationRanges` in GCP defaults to `0.0.0.0/0`."""
    ranges = rule.get("destinationRanges") or [WORLD_IPV4_RANGE]
    found = []
    for value in ranges:
        try:
            found.append(ipaddress.ip_network(str(value), strict=False))
        except ValueError:
            continue
    return found


def _rule_overlaps_egress_cidr(rule: dict, cidr: ipaddress.IPv4Network) -> bool:
    """Whether an EGRESS rule's destination ranges overlap `cidr`."""
    return _networks_overlap_cidr(_egress_destination_networks(rule), cidr)


def _rule_egress_cidr_slices(rule: dict, cidr: ipaddress.IPv4Network) -> list[ipaddress.IPv4Network]:
    """The collapsed intersection of an EGRESS rule's destination ranges with `cidr`."""
    return _networks_intersect_cidr(_egress_destination_networks(rule), cidr)


def _rules_cover_egress_targets(rules: list[dict], targets: list[ipaddress.IPv4Network]) -> bool:
    """Whether the union of EGRESS `rules`'s destination ranges covers every
    network in `targets`."""
    return _networks_cover_targets(
        [dest for rule in rules for dest in _egress_destination_networks(rule)],
        targets,
    )


def _rules_cover_egress_cidr(rules: list[dict], cidr: ipaddress.IPv4Network) -> bool:
    """Whether the union of EGRESS `rules`'s destination ranges covers `cidr`."""
    return _rules_cover_egress_targets(rules, [cidr])


def _block_covers_tcp_port(block: list, port: int) -> bool:
    """Whether an `allowed[]` or `denied[]` block covers TCP `port`."""
    return _ranges_cover(_tcp_port_ranges(block), [(port, port)])


def _health_check_tcp_ranges(block: list) -> list[tuple[int, int]]:
    """The intersection of `_tcp_port_ranges(block)` with GKE's standard
    health-check and NodePort TCP ranges (`80`, `443`, `8080`, `10256`,
    `30000-32767`)."""
    ranges = _tcp_port_ranges(block)
    if not ranges:
        return []
    targets = [
        *((p, p) for p in GKE_DEFAULT_HEALTH_CHECK_PORTS),
        GKE_NODEPORT_RANGE,
    ]
    covered: list[tuple[int, int]] = []
    for t_low, t_high in targets:
        for r_low, r_high in ranges:
            low = max(t_low, r_low)
            high = min(t_high, r_high)
            if low <= high:
                covered.append((low, high))
    return covered


def _covers_health_check_tcp_ports(block: list) -> bool:
    """Whether an `allowed[]` or `denied[]` block covers all TCP ports or any
    standard GKE load-balancer / health-check port (`80`, `443`, `8080`, `10256`,
    `30000-32767`), so a narrow SSH (`tcp:22`) or `exkubelet` (`tcp:10255`) rule
    from `0.0.0.0/0` is not misread as a health-check rule."""
    return bool(_health_check_tcp_ranges(block))


def _unattributed_load_balancers_in_scope(
    cluster_net: str,
    cluster_project: str,
    network_project: str,
    forwarding_rules: list | None,
    backend_services: list | None,
) -> list[str]:
    """Forwarding rules (excluding PSC service-attachment endpoints) and backend
    services in `cluster_project` or `network_project` that carry neither
    `network` nor `subnetwork`, when `cluster_net` is not the `default` VPC of
    that origin project."""
    relevant_projects = {cluster_project, network_project}
    names: set[str] = set()
    for rule in forwarding_rules or []:
        if not isinstance(rule, dict):
            continue
        if SERVICE_ATTACHMENT_SUBSTR in str(rule.get("target", "")):
            continue
        if rule.get("network") or rule.get("subnetwork"):
            continue
        origin = str(rule.get(ORIGIN_PROJECT_KEY, cluster_project))
        if origin in relevant_projects and _network_key(DEFAULT_NETWORK_NAME, origin) != cluster_net:
            name = str(rule.get("name", ""))
            if name:
                names.add(name)
    for svc in backend_services or []:
        if not isinstance(svc, dict):
            continue
        if svc.get("network"):
            continue
        origin = str(svc.get(ORIGIN_PROJECT_KEY, cluster_project))
        if origin in relevant_projects and _network_key(DEFAULT_NETWORK_NAME, origin) != cluster_net:
            name = str(svc.get("name", ""))
            if name:
                names.add(name)
    return sorted(names)


def default_deny_unattributed_lb_limitation(unattributed: dict[str, set[str]] | None) -> str:
    """The project target's limitations sentence for forwarding rules or backend
    services without `network` or `subnetwork` alongside non-`default` VPC
    clusters with INGRESS deny rules, or ""."""
    if not unattributed:
        return ""
    clusters = sorted(unattributed.get("clusters") or ())
    lb_names = sorted(unattributed.get("lbs") or ())
    if not clusters or not lb_names:
        return ""
    return DEFAULT_DENY_UNATTRIBUTED_LB_LIMITATION.format(
        count=len(lb_names),
        clusters=", ".join(clusters),
        names=", ".join(lb_names),
    )


def _active_load_balancers_on_network(
    cluster_net: str,
    cluster_project: str,
    forwarding_rules: list | None,
    backend_services: list | None,
    cluster_subnets: set[tuple[str, str, str]] | None = None,
) -> tuple[list[str], set[str], set[str]]:
    """`(lb_names, forwarding_projects, backend_projects)` for active
    load-balancer forwarding rules (excluding PSC service-attachment endpoints)
    and backend services on `cluster_net`."""
    subnets = cluster_subnets or set()
    names: set[str] = set()
    fwd_projects: set[str] = set()
    bs_projects: set[str] = set()
    for rule in forwarding_rules or []:
        if not isinstance(rule, dict):
            continue
        if SERVICE_ATTACHMENT_SUBSTR in str(rule.get("target", "")):
            continue
        origin = str(rule.get(ORIGIN_PROJECT_KEY, cluster_project))
        if rule.get("network"):
            matched = _network_key(str(rule["network"]), origin) == cluster_net
        elif rule.get("subnetwork"):
            sub = subnet_key(str(rule["subnetwork"]), origin)
            matched = (sub is not None and sub in subnets) or (
                _network_key(_last_segment(str(rule["subnetwork"])), sub[0] if sub else origin) == cluster_net
            )
        else:
            matched = _network_key(DEFAULT_NETWORK_NAME, origin) == cluster_net
        if matched:
            names.add(str(rule.get("name", "")))
            fwd_projects.add(origin)
    for svc in backend_services or []:
        if not isinstance(svc, dict):
            continue
        origin = str(svc.get(ORIGIN_PROJECT_KEY, cluster_project))
        if svc.get("network"):
            matched = _network_key(str(svc["network"]), origin) == cluster_net
        else:
            matched = _network_key(DEFAULT_NETWORK_NAME, origin) == cluster_net
        if matched:
            names.add(str(svc.get("name", "")))
            bs_projects.add(origin)
    return sorted(n for n in names if n), fwd_projects, bs_projects


def _network_has_regional_cloud_nat(
    cluster_net: str,
    cluster_region: str,
    cluster_project: str,
    routers: list | None,
) -> bool:
    """Whether `routers` holds a Cloud Router with at least one `nats` entry in
    `cluster_region` on `cluster_net`."""
    if not cluster_region:
        return False
    for router in routers or []:
        if not isinstance(router, dict):
            continue
        nats = [n for n in (router.get("nats") or []) if isinstance(n, dict)]
        if not nats:
            continue
        if _last_segment(str(router.get("region", ""))) != cluster_region:
            continue
        origin = str(router.get(ORIGIN_PROJECT_KEY, cluster_project))
        if router.get("network"):
            if _network_key(str(router["network"]), origin) == cluster_net:
                return True
        elif _network_key(DEFAULT_NETWORK_NAME, origin) == cluster_net:
            return True
    return False


def _format_deny_rules(denies: set[tuple[int, str]]) -> str:
    return ", ".join(f"{name} (priority {prio})" for prio, name in sorted(denies))


def check_default_deny_gke_rules(
    clusters: list,
    firewalls: list,
    project: str,
    routers: list | None = None,
    forwarding_rules: list | None = None,
    backend_services: list | None = None,
    routers_unread_projects: set[str] | None = None,
    unattributed_lbs_out: dict[str, set[str]] | None = None,
    subnet_cidrs: dict[tuple[str, str, str], ipaddress.IPv4Network] | None = None,
) -> list[dict]:
    """SOP 2.11: one `Cluster/<location>/<name>` hit per cluster on a closed or
    default-deny VPC that is missing required GKE firewall rules across three
    prerequisite families:

    1. Control-plane-to-node ingress from `privateClusterConfig.masterIpv4CidrBlock`
       on `tcp:443`, `tcp:8443`, `tcp:9443`, and `tcp:10250` when an enabled
       `INGRESS` deny rule covers `0.0.0.0/0` or `masterIpv4CidrBlock`.
    2. GCP load-balancer health-check ingress from `35.191.0.0/16` and
       `130.211.0.0/22` on TCP when the network has an active load-balancer
       forwarding rule or backend service and an enabled `INGRESS` deny rule
       covers `0.0.0.0/0` or the health-check probe ranges.
    3. Google API VIP egress to Private Google Access (`199.36.153.8/30`) or
       Restricted VIP (`199.36.153.4/30`) on `tcp:443` when a private-node
       cluster (`privateClusterConfig.enablePrivateNodes`) has no regional Cloud
       NAT gateway on that network and an enabled `EGRESS` deny rule covers
       `0.0.0.0/0` or the VIP ranges.
    """
    unread_routers = routers_unread_projects or set()
    hits: list[dict] = []
    for cluster in clusters or []:
        if not isinstance(cluster, dict):
            continue
        cluster_name = str(cluster.get("name", ""))
        location = str(cluster.get("location", ""))
        cluster_region = region_of_location(location)
        cluster_net = _cluster_network_key(cluster, project)
        network_project = cluster_net.split("/")[1]
        cluster_subnets = _cluster_subnet_keys(cluster, project)
        cluster_subnet_cidrs = _cluster_subnet_cidrs(cluster, project, subnet_cidrs)
        pool_targets = _cluster_node_pool_targets(cluster)

        network_rules = [
            rule for rule in (firewalls or [])
            if isinstance(rule, dict)
            and not rule.get("disabled")
            and _rule_network_key(rule, project) == cluster_net
        ]
        rule_pools: list[tuple[dict, set[int]]] = [
            (rule, pools)
            for rule in network_rules
            if (pools := _rule_covered_pool_indices(rule, cluster, pool_targets, cluster_subnet_cidrs))
        ]
        if not rule_pools:
            continue

        ingress_denies = [
            (r, pools) for r, pools in rule_pools
            if (r.get("direction") or INGRESS).upper() == INGRESS and r.get("denied")
        ]
        ingress_allows = [
            (r, pools) for r, pools in rule_pools
            if (r.get("direction") or INGRESS).upper() == INGRESS and r.get("allowed")
        ]
        egress_denies = [
            (r, pools) for r, pools in rule_pools
            if (r.get("direction") or INGRESS).upper() == EGRESS and r.get("denied")
        ]
        egress_allows = [
            (r, pools) for r, pools in rule_pools
            if (r.get("direction") or INGRESS).upper() == EGRESS and r.get("allowed")
        ]

        problems: list[str] = []
        firewall_projects: set[str] = set()
        router_projects: set[str] = set()
        forwarding_projects: set[str] = set()
        backend_projects: set[str] = set()

        private_cfg = cluster.get("privateClusterConfig") if isinstance(cluster.get("privateClusterConfig"), dict) else {}
        master_cidr_raw = str(
            private_cfg.get("masterIpv4CidrBlock") or cluster.get("masterIpv4CidrBlock") or ""
        ).strip()
        if master_cidr_raw and ingress_denies:
            try:
                master_net = ipaddress.ip_network(master_cidr_raw, strict=False)
            except ValueError:
                master_net = None
            if isinstance(master_net, ipaddress.IPv4Network):
                missing_cp_ports: list[int] = []
                cp_denies: set[tuple[int, str]] = set()
                for port in GKE_CONTROL_PLANE_REQUIRED_PORTS:
                    port_blocked = False
                    for pool_idx in range(len(pool_targets)):
                        matching_denies = [
                            d for d, pools in ingress_denies
                            if pool_idx in pools
                            and _rule_overlaps_source_cidr(d, master_net)
                            and _block_covers_tcp_port(d.get("denied") or [], port)
                        ]
                        if not matching_denies:
                            continue
                        for deny in sorted(
                            matching_denies,
                            key=lambda d: (d.get("priority", DEFAULT_FIREWALL_PRIORITY), str(d.get("name", ""))),
                        ):
                            deny_prio = deny.get("priority", DEFAULT_FIREWALL_PRIORITY)
                            denied_slices = _rule_source_cidr_slices(deny, master_net)
                            denied_dest_slices = _ingress_denied_destination_slices(deny, cluster_subnet_cidrs)
                            higher_allows = [
                                a for a, allow_pools in ingress_allows
                                if pool_idx in allow_pools
                                and a.get("priority", DEFAULT_FIREWALL_PRIORITY) < deny_prio
                                and _block_covers_tcp_port(a.get("allowed") or [], port)
                            ]
                            if not _rules_cover_source_and_dest_targets(
                                higher_allows, denied_slices, denied_dest_slices
                            ):
                                port_blocked = True
                                cp_denies.add((deny_prio, str(deny.get("name", ""))))
                                firewall_projects.add(str(deny.get(ORIGIN_PROJECT_KEY, project)))
                    if port_blocked:
                        missing_cp_ports.append(port)
                if missing_cp_ports:
                    ports_text = ", ".join(f"tcp:{p}" for p in missing_cp_ports)
                    problems.append(
                        f"control-plane ingress from masterIpv4CidrBlock {master_cidr_raw} on {ports_text} "
                        f"is blocked by INGRESS deny {_format_deny_rules(cp_denies)} without a higher-priority allow"
                    )

        if ingress_denies:
            missing_probes: list[str] = []
            hc_denies: set[tuple[int, str]] = set()
            hc_firewall_projects: set[str] = set()
            for probe_str, probe_net in zip(GKE_HEALTH_CHECK_PROBE_RANGES, GKE_HEALTH_CHECK_PROBE_NETWORKS):
                probe_blocked = False
                for pool_idx in range(len(pool_targets)):
                    matching_denies = [
                        d for d, pools in ingress_denies
                        if pool_idx in pools
                        and _rule_overlaps_source_cidr(d, probe_net)
                        and _covers_health_check_tcp_ports(d.get("denied") or [])
                    ]
                    if not matching_denies:
                        continue
                    for deny in sorted(
                        matching_denies,
                        key=lambda d: (d.get("priority", DEFAULT_FIREWALL_PRIORITY), str(d.get("name", ""))),
                    ):
                        deny_prio = deny.get("priority", DEFAULT_FIREWALL_PRIORITY)
                        denied_slices = _rule_source_cidr_slices(deny, probe_net)
                        denied_dest_slices = _ingress_denied_destination_slices(deny, cluster_subnet_cidrs)
                        denied_hc_ranges = _health_check_tcp_ranges(deny.get("denied") or [])
                        higher_allows = [
                            a for a, allow_pools in ingress_allows
                            if pool_idx in allow_pools
                            and a.get("priority", DEFAULT_FIREWALL_PRIORITY) < deny_prio
                            and _rule_overlaps_source_cidr(a, probe_net)
                        ]
                        explicit_hc_allows = [
                            a for a in higher_allows
                            if any(
                                net.version == probe_net.version and net.subnet_of(probe_net)
                                for net in _source_networks(a)
                            )
                            and _covers_health_check_tcp_ports(a.get("allowed") or [])
                        ]
                        deny_names_probe_net = any(
                            net.version == probe_net.version and net.subnet_of(probe_net)
                            for net in _source_networks(deny)
                        )
                        explicit_hc_allow = (
                            not deny_names_probe_net
                            and _rules_open_any_health_check_port_across_source_and_dest(
                                explicit_hc_allows, denied_slices, denied_dest_slices, denied_hc_ranges
                            )
                        )
                        covers_deny = _rules_cover_source_dest_and_ports(
                            higher_allows, denied_slices, denied_dest_slices, denied_hc_ranges
                        )
                        if not (explicit_hc_allow or covers_deny):
                            probe_blocked = True
                            hc_denies.add((deny_prio, str(deny.get("name", ""))))
                            hc_firewall_projects.add(str(deny.get(ORIGIN_PROJECT_KEY, project)))
                if probe_blocked:
                    missing_probes.append(probe_str)
            if missing_probes:
                lb_names, fwd_projs, bs_projs = _active_load_balancers_on_network(
                    cluster_net, project, forwarding_rules, backend_services, cluster_subnets
                )
                if lb_names:
                    firewall_projects |= hc_firewall_projects
                    forwarding_projects |= fwd_projs
                    backend_projects |= bs_projs
                    extra_lbs = len(lb_names) - MAX_NAMED_EXPOSED_INSTANCES
                    lb_phrase = ", ".join(lb_names[:MAX_NAMED_EXPOSED_INSTANCES]) + (
                        f", +{extra_lbs} more" if extra_lbs > 0 else ""
                    )
                    problems.append(
                        f"health-check ingress from {', '.join(missing_probes)} on TCP is blocked by INGRESS deny "
                        f"{_format_deny_rules(hc_denies)} without a higher-priority allow "
                        f"(active load balancer(s): {lb_phrase})"
                    )
                elif unattributed_lbs_out is not None:
                    unattributed = _unattributed_load_balancers_in_scope(
                        cluster_net, project, network_project, forwarding_rules, backend_services
                    )
                    if unattributed:
                        cluster_ref = f"{location}/{cluster_name}" if location else cluster_name
                        unattributed_lbs_out.setdefault("clusters", set()).add(cluster_ref)
                        unattributed_lbs_out.setdefault("lbs", set()).update(unattributed)

        routers_readable = not ({project, network_project} & unread_routers)
        if bool(private_cfg.get("enablePrivateNodes")) and egress_denies and routers_readable:
            if not _network_has_regional_cloud_nat(cluster_net, cluster_region, project, routers):
                eg_denies: set[tuple[int, str]] = set()
                any_pool_blocked = False
                for pool_idx in range(len(pool_targets)):
                    vip_denies: dict[str, list[dict]] = {}
                    for vip_str, vip_net in zip(GOOGLE_API_VIP_RANGES, GOOGLE_API_VIP_NETWORKS):
                        matching = [
                            d for d, pools in egress_denies
                            if pool_idx in pools
                            and _rule_overlaps_egress_cidr(d, vip_net)
                            and _block_covers_tcp_port(d.get("denied") or [], GOOGLE_API_HTTPS_PORT)
                        ]
                        if matching:
                            vip_denies[vip_str] = matching
                    if not vip_denies:
                        continue
                    pool_vip_allowed = False
                    pool_unallowed_denies: list[dict] = []
                    for vip_str, vip_net in zip(GOOGLE_API_VIP_RANGES, GOOGLE_API_VIP_NETWORKS):
                        blocking = vip_denies.get(vip_str) or []
                        if not blocking:
                            pool_vip_allowed = True
                            break
                        vip_unallowed: list[dict] = []
                        for deny in sorted(
                            blocking,
                            key=lambda d: (d.get("priority", DEFAULT_FIREWALL_PRIORITY), str(d.get("name", ""))),
                        ):
                            deny_prio = deny.get("priority", DEFAULT_FIREWALL_PRIORITY)
                            denied_slices = _rule_egress_cidr_slices(deny, vip_net)
                            higher_allows = [
                                a for a, allow_pools in egress_allows
                                if pool_idx in allow_pools
                                and a.get("priority", DEFAULT_FIREWALL_PRIORITY) < deny_prio
                                and _block_covers_tcp_port(a.get("allowed") or [], GOOGLE_API_HTTPS_PORT)
                            ]
                            if not _rules_cover_egress_targets(higher_allows, denied_slices):
                                vip_unallowed.append(deny)
                        if not vip_unallowed:
                            pool_vip_allowed = True
                            break
                        pool_unallowed_denies.extend(vip_unallowed)
                    if not pool_vip_allowed:
                        any_pool_blocked = True
                        for deny in pool_unallowed_denies:
                            eg_denies.add(
                                (deny.get("priority", DEFAULT_FIREWALL_PRIORITY), str(deny.get("name", "")))
                            )
                            firewall_projects.add(str(deny.get(ORIGIN_PROJECT_KEY, project)))
                if any_pool_blocked:
                    router_projects.update({project, network_project})
                    problems.append(
                        f"Google API VIP egress to {GOOGLE_API_PGA_VIP_RANGE} or {GOOGLE_API_RESTRICTED_VIP_RANGE} "
                        f"on tcp:{GOOGLE_API_HTTPS_PORT} is blocked by EGRESS deny {_format_deny_rules(eg_denies)} "
                        f"without a higher-priority allow or regional Cloud NAT in {cluster_region}"
                    )

        if not problems:
            continue
        net_name = _last_segment(cluster_net)
        hits.append({
            "object": f"Cluster/{location}/{cluster_name}",
            "excerpt": f"network {net_name}: {NOTE_SEPARATOR.join(problems)}; {FIREWALL_POLICY_BLIND_SPOT}",
            "firewall_projects": sorted(firewall_projects),
            "router_projects": sorted(router_projects),
            "forwarding_projects": sorted(forwarding_projects),
            "backend_projects": sorted(backend_projects),
        })
    return hits


def default_deny_command(project: str, hit: dict) -> str:
    """The evidence command for one §2.9 hit: the firewall read(s) of the
    cluster's VPC network, the project's `clusters list` read, and the router,
    forwarding-rule, or backend-service reads that contributed to the verdict."""
    reads = DEFAULT_DENY_READS.get(project) or {}
    parts: list[str] = []
    for origin in [project, *(hit.get("firewall_projects") or [])]:
        cmd = (DEFAULT_DENY_READS.get(origin) or {}).get("firewalls_command")
        if cmd and cmd not in parts:
            parts.append(cmd)
    clusters_cmd = reads.get("clusters_command")
    if clusters_cmd and clusters_cmd not in parts:
        parts.append(clusters_cmd)
    for key, cmd_key in (
        ("router_projects", "routers_command"),
        ("forwarding_projects", "forwarding_command"),
        ("backend_projects", "backends_command"),
    ):
        for origin in hit.get(key) or []:
            cmd = (DEFAULT_DENY_READS.get(origin) or {}).get(cmd_key)
            if cmd and cmd not in parts:
                parts.append(cmd)
    return joined_command(parts)


def instance_union(groups: list[list]) -> list[dict]:
    """Every instance in `groups`, each once, keyed by its selfLink, or by name
    and zone where a test fixture carries no link."""
    seen: dict[str, dict] = {}
    for group in groups:
        for inst in group or []:
            if isinstance(inst, dict):
                key = inst.get("selfLink") or f"{inst.get('zone', '')}/{inst.get('name', '')}"
                seen.setdefault(key, inst)
    return list(seen.values())


def firewall_command(project: str, hit: dict) -> str:
    """The evidence command for one §2.6 hit: the project's firewall read, the
    `instances list` read of each project that holds a reachable instance, and
    the `forwarding-rules list` read of each project whose load balancer made an
    instance reachable."""
    reads = FIREWALL_READS[project]
    parts = [reads["firewalls_command"], reads["instances_command"]]
    for origin in hit.get("projects") or []:
        if origin != project and origin in FIREWALL_READS:
            parts.append(FIREWALL_READS[origin]["instances_command"])
    for origin in hit.get("lb_projects") or []:
        command = (FIREWALL_READS.get(origin) or {}).get("forwarding_command")
        if command and command not in parts:
            parts.append(command)
    return joined_command(parts)


def apply_fleet_firewall_reads(
    entries: list[dict],
    projects: list[str] = (),
    api_off: list[str] = (),
    autopilot_networks: dict | None = None,
    clusters_unread: list | None = None,
    cluster_cache: dict | None = None,
    fleet_complete: bool = True,
    network_hosts: list | set = (),
    started: str | None = None,
    subnet_cidrs: dict[tuple[str, str, str], ipaddress.IPv4Network] | None = None,
) -> None:
    """Measure again the §2.6 and §2.8 rules of each collected project target
    against the instances of every project, not its own only. A Shared VPC host holds the
    firewall rules, and its service projects hold the VMs. With `cluster_cache`
    (every project's clusters read), the §2.9 rules are measured again against
    the clusters of every project the same way; `fleet_complete` is False when
    the run did not read the whole scope, which holds a host's §2.9 rules.
    The §2.9 verdicts are made here alone: `collect_project_target` only reads.
    `started` is when the run began; a rule created after it is held.

    A project in scope with no firewall reads had a read that failed, and its
    instances are not in the fleet list. Each target names those projects in
    its `limitations`, so its verdict does not rest on a blind read. A project
    whose Compute Engine API is off holds no instance, so it is not named.

    The forwarding rules of every project are a second fleet list: a service
    project can hold the load balancer that a host's rule names. The Autopilot
    networks come from the subnet sweep's clusters read, when the run made it.
    A project whose `forwarding-rules list` failed adds no forwarding rule, so
    each other target names it in its `limitations`."""
    fleet_instances = instance_union([reads["instances"] for reads in FIREWALL_READS.values()])
    fleet_forwarding_rules = [
        rule for reads in FIREWALL_READS.values() for rule in reads.get("forwarding_rules") or []
    ]
    fleet_firewalls = [
        rule for reads in DEFAULT_DENY_READS.values() for rule in reads.get("firewalls") or []
    ]
    fleet_routers = [
        router for reads in DEFAULT_DENY_READS.values() for router in reads.get("routers") or []
    ]
    fleet_dd_forwarding_rules = [
        rule for reads in DEFAULT_DENY_READS.values() for rule in reads.get("forwarding_rules") or []
    ]
    fleet_backend_services = [
        svc for reads in DEFAULT_DENY_READS.values() for svc in reads.get("backend_services") or []
    ]
    dd_routers_unread = {
        p for p in set(projects) - set(api_off)
        if p not in DEFAULT_DENY_READS or DEFAULT_DENY_READS[p].get("routers_unread")
    }
    dd_incomplete_projects = sorted(
        p for p in set(projects) - set(api_off)
        if p not in DEFAULT_DENY_READS
        or DEFAULT_DENY_READS[p].get("firewalls_unread")
        or DEFAULT_DENY_READS[p].get("routers_unread")
        or DEFAULT_DENY_READS[p].get("forwarding_unread")
        or DEFAULT_DENY_READS[p].get("backends_unread")
    )
    unread_projects = sorted(set(projects) - set(FIREWALL_READS) - set(api_off))
    forwarding_unread = sorted(p for p, reads in FIREWALL_READS.items() if reads.get("forwarding_unread"))
    # Every project in scope, and any whose firewall rules were read without
    # being named in it: a project with no clusters read is unread, never empty.
    swept = list(dict.fromkeys([*projects, *FIREWALL_READS]))
    # The clusters reads the subnet sweep made, and those the project targets
    # made themselves (a run without the sweep).
    cluster_reads = {
        **{p: reads["clusters_read"] for p, reads in FIREWALL_READS.items() if "clusters_read" in reads},
        **(cluster_cache or {}),
    }
    view = fleet_cluster_view(swept, list(api_off), cluster_reads, set(network_hosts))
    # The projects whose VMs were not all listed: a partial listing, or a
    # failed read that left the project out of FIREWALL_READS.
    view["instances_unread"] = sorted(
        {p for p, reads in FIREWALL_READS.items() if reads.get("instances_partial")} | set(unread_projects)
    )
    shared = shared_networks(view["clusters"], fleet_instances)
    # Every list a clusters read returned, partial ones too: a node pool there
    # still carries its tags.
    listed = {p: read[0] for p, read in cluster_reads.items() if isinstance(read[0], list)}
    carriers = tag_carriers(fleet_instances, listed)
    for entry in entries:
        project = entry.get("project", "")
        if entry.get("outcome") != OUTCOME_COLLECTED:
            continue
        dd_reads = DEFAULT_DENY_READS.get(project)
        dd_unattributed: dict[str, set[str]] = {}
        if dd_reads and dd_reads.get("evaluated"):
            dd_hits = check_default_deny_gke_rules(
                dd_reads.get("clusters") or [],
                fleet_firewalls,
                project,
                fleet_routers,
                fleet_dd_forwarding_rules,
                fleet_backend_services,
                routers_unread_projects=dd_routers_unread,
                unattributed_lbs_out=dd_unattributed,
                subnet_cidrs=subnet_cidrs,
            )
            entry["candidates"] = [
                c for c in entry["candidates"] if c["check"] != DEFAULT_DENY_GKE_CHECK_SLUG
            ] + [emit(DEFAULT_DENY_GKE_CHECK_SLUG, hit, default_deny_command(project, hit)) for hit in dd_hits]
        dd_unattributed_lim = default_deny_unattributed_lb_limitation(dd_unattributed)
        others_dd = (
            [other for other in dd_incomplete_projects if other != project]
            if dd_reads and dd_reads.get("evaluated")
            else []
        )
        fleet_dd_gap = (
            FLEET_DEFAULT_DENY_UNREAD_LIMITATION.format(count=len(others_dd), names=", ".join(others_dd))
            if others_dd else ""
        )
        if project not in FIREWALL_READS:
            if dd_reads and dd_reads.get("evaluated"):
                base_lims = list(dd_reads.get("limitations") or [])
                merged = [text for text in [*base_lims, dd_unattributed_lim, fleet_dd_gap] if text]
                if merged:
                    entry["limitations"] = LIMITATION_JOINER.join(merged)
                else:
                    entry.pop("limitations", None)
            continue
        reads = FIREWALL_READS[project]
        orphan_hits: list[dict] = []
        orphan_undecided: list[str] = []
        orphan_evaluated = ORPHAN_CHECK_SLUG in {c["check"] for c in entry.get("commands", [])}
        if orphan_evaluated:
            orphan_hits, orphan_undecided = orphaned_cluster_rules(
                reads["firewalls"], project, view["live"], shared,
                orphan_unknown(
                    project, view, fleet_complete, reads.get("xpn_status"), project in network_hosts,
                    reads.get("xpn_error", ""),
                ),
                carriers, started,
            )
            # The project's own reads first, so a clip on a large fleet cuts
            # other projects' reads rather than its own instances read.
            own_clusters = [shlex.join(subnet_commands(project)["clusters"])] if project in view["clusters"] else []
            other_clusters = [shlex.join(subnet_commands(other)["clusters"])
                              for other in sorted(view["clusters"]) if other != project]
            other_instances = [
                FIREWALL_READS[other]["instances_command"] for other in sorted(FIREWALL_READS) if other != project
            ]
            orphan_command = joined_command(
                [part for part in (reads["firewalls_command"], reads.get("xpn_command")) if part]
                + own_clusters + [reads["instances_command"]] + other_clusters + other_instances
            )
            orphan_hits = [dict(hit, command=orphan_command) for hit in orphan_hits]
        hits, undecided = world_open_ingress(
            reads["firewalls"], fleet_instances, project, fleet_forwarding_rules, autopilot_networks, clusters_unread
        )
        hc_hits, hc_undecided = health_check_shadowed(
            reads["firewalls"], fleet_instances, project, autopilot_networks, clusters_unread
        )
        entry["candidates"] = [
            c for c in entry["candidates"]
            if c["check"] not in (FIREWALL_CHECK_SLUG, HC_SHADOW_CHECK_SLUG, ORPHAN_CHECK_SLUG)
        ] + [emit(FIREWALL_CHECK_SLUG, hit, firewall_command(project, hit)) for hit in hits] + [
            emit(HC_SHADOW_CHECK_SLUG, hit, firewall_command(project, hit)) for hit in hc_hits
        ] + [emit(ORPHAN_CHECK_SLUG, hit, hit["command"]) for hit in orphan_hits]
        others = [other for other in unread_projects if other != project]
        fleet_gap = (
            FLEET_INSTANCES_UNREAD_LIMITATION.format(count=len(others), names=", ".join(others)) if others else ""
        )
        others_fwd = [other for other in forwarding_unread if other != project]
        fleet_fwd_gap = (
            FLEET_FORWARDING_UNREAD_LIMITATION.format(count=len(others_fwd), names=", ".join(others_fwd))
            if others_fwd else ""
        )
        limitations = [
            *reads["limitations"], undecided_limitation(undecided), hc_shadow_limitation(hc_undecided),
            orphan_limitation(orphan_undecided), dd_unattributed_lim, fleet_gap, fleet_fwd_gap, fleet_dd_gap,
        ]
        limitations = [text for text in limitations if text]
        if limitations:
            entry["limitations"] = LIMITATION_JOINER.join(limitations)
        else:
            entry.pop("limitations", None)
    gaps = {
        project: clusters_view_gap(
            view, project, fleet_complete, reads.get("xpn_status"), project in network_hosts
        )
        for project, reads in FIREWALL_READS.items()
    }
    apply_service_rule_verdicts(entries, cluster_reads, started, gaps)


def service_rule_owner(rule: dict) -> tuple[str, str] | None:
    """`(namespace/name, "")` for a per-Service rule GKE wrote, read from its
    own JSON description; `("", why)` for one named like such a rule whose
    description cannot be attributed; None for every other rule, which SOP
    2.10 does not judge: a rule a person named, a cluster-wide rule whose
    description names a cluster (`{"kubernetes.io/cluster-id": ...}`), the L7
    rule, and ingress-gce's shared health-check rule, whose description names
    no Service. `owning_service` is the best-effort reading 2.6, 2.8 and 2.9
    quote; this one also says which rules it could not read."""
    name = str(rule.get("name") or "")
    if not name.startswith(SERVICE_RULE_PREFIXES) or name.startswith(L7_RULE_PREFIX):
        return None
    try:
        parsed = json.loads(str(rule.get("description") or ""))
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        return ("", SVC_UNDECIDED_NO_DESCRIPTION) if name.startswith(DESCRIBED_SERVICE_RULE_PREFIXES) else None
    key = next((k for k in SERVICE_NAME_KEYS if k in parsed), None)
    if key is None or parsed[key] == "":
        return None
    value = parsed[key]
    if isinstance(value, str) and SERVICE_REF_RE.fullmatch(value):
        return value, ""
    return "", SVC_UNDECIDED_BAD_REF


def _known_network(key: str) -> str:
    """A `_network_key` that names a network, or "" for one built from no
    reference at all (`projects/<p>/global/networks/`)."""
    return "" if key.endswith(NETWORK_KEY_EMPTY_TAIL) else key


def service_rule_clusters(cluster_reads: dict) -> dict[str, list[dict]]:
    """Every cluster a clusters read listed, partial reads too, by the id
    prefix its node tag carries. Each view is `{project, name, location, ref,
    network}`. A cluster listed with no id cannot be tied to a rule."""
    by_id: dict[str, list[dict]] = {}
    for project, read in cluster_reads.items():
        clusters = read[0] if isinstance(read, tuple) and read else None
        if not isinstance(clusters, list):
            continue
        for cluster in clusters:
            if not isinstance(cluster, dict):
                continue
            cluster_id = cluster.get(CLUSTER_ID_FIELD)
            if not isinstance(cluster_id, str) or len(cluster_id) < CLUSTER_ID_PREFIX_CHARS:
                continue
            name = str(cluster.get("name") or "")
            location = str(cluster.get("location") or "")
            by_id.setdefault(cluster_id[:CLUSTER_ID_PREFIX_CHARS].lower(), []).append({
                "project": project,
                "name": name,
                "location": location,
                "ref": f"{project}/{location}/{name}",
                "network": _known_network(_cluster_network(cluster, project)),
            })
    return by_id


def _service_rule_cluster(rule: dict, project: str, clusters_by_id: dict) -> tuple[dict | None, str]:
    """`(cluster view, "")` for the one listed cluster whose nodes the rule
    targets, `(None, why)` when it cannot be told, or `(None, "")` when no node
    tag carries a listed cluster's id: that rule is 2.9's. The node tag is
    `gke-<name>-<id8>-node`, and the name part can be cut short, so the cluster
    is found by id and the name part has to start its name; the rule must also
    be on the cluster's network."""
    tags = rule.get("targetTags") or []
    if not tags or rule.get("targetServiceAccounts"):
        return None, SVC_UNDECIDED_NO_NODE_TAG
    matches = [GKE_NODE_TAG_RE.fullmatch(str(tag)) for tag in tags]
    if not all(matches):
        return None, SVC_UNDECIDED_NO_NODE_TAG
    if not any(match.group("id") in clusters_by_id for match in matches):
        return None, ""
    owners: dict[str, dict] = {}
    for match in matches:
        same_id = clusters_by_id.get(match.group("id"), [])
        found = [view for view in same_id if view["name"].startswith(match.group("cluster"))]
        if not same_id:
            return None, SVC_UNDECIDED_PARTLY_LISTED.format(tag=match.group(0))
        if not found:
            return None, SVC_UNDECIDED_OTHER_NAME.format(
                tag=match.group(0), clusters=CLUSTER_NAME_SEPARATOR.join(sorted(v["ref"] for v in same_id))
            )
        if len(found) > 1:
            return None, SVC_UNDECIDED_AMBIGUOUS.format(
                tag=match.group(0), clusters=CLUSTER_NAME_SEPARATOR.join(sorted(v["ref"] for v in found))
            )
        owners[found[0]["ref"]] = found[0]
    if len(owners) > 1:
        return None, SVC_UNDECIDED_SEVERAL_CLUSTERS.format(clusters=CLUSTER_NAME_SEPARATOR.join(sorted(owners)))
    cluster = next(iter(owners.values()))
    if not cluster["network"]:
        return None, SVC_UNDECIDED_NETWORK_UNKNOWN.format(cluster=cluster["ref"])
    rule_network = _known_network(_network_key(rule.get("network", ""), project))
    if rule_network != cluster["network"]:
        return None, SVC_UNDECIDED_OTHER_NETWORK.format(
            rule_network=rule_network or SVC_UNREADABLE_NETWORK, cluster=cluster["ref"],
            cluster_network=cluster["network"],
        )
    return cluster, ""


def read_cluster_services(cluster: dict) -> dict:
    """The `namespace/name` of every LoadBalancer Service of one listed cluster, paged
    through `collector_run.paged_list` and addressed by its GKE context:
    `{services, command, error, digest_text, seconds}`, `services` None with
    the failure in `error` when any page failed. `command` is the first page's
    read, which a reader follows by its `continue` token."""
    flag = f"{KUBECTL_CONTEXT_FLAG}=" + GKE_CONTEXT_FORMAT.format(
        project=cluster["project"], location=cluster["location"], name=cluster["name"]
    )

    def run(argv: list[str], **_kwargs) -> Run:
        full = [*argv, flag]
        began = time.monotonic()
        rc, stdout, stderr = run_cmd(full, timeout=SERVICES_PAGE_TIMEOUT_SECONDS)
        return Run(full, rc, stdout, stderr, time.monotonic() - began)

    command = shlex.join([*list_argv(SERVICES_RESOURCE), flag])
    items, result, _pages = paged_list(SERVICES_RESOURCE, run=run)
    if items is None:
        error = f"`{command}` failed (rc={result.rc}): {(result.stderr or '').strip()}"
        return {SERVICES_KEY: None, SERVICES_COMMAND_KEY: command, SERVICES_ERROR_KEY: error[:ERROR_EXCERPT_CHARS],
                SERVICES_DIGEST_KEY: "", SERVICES_SECONDS_KEY: result.duration_s}
    # Only a LoadBalancer Service keeps its rules: GKE deletes them when the
    # Service changes type as when it is deleted, and that delete is refused
    # the same way on a Shared VPC host.
    names = sorted({
        f"{(item.get('metadata') or {}).get('namespace', '')}/{(item.get('metadata') or {}).get('name', '')}"
        for item in items
        if isinstance(item, dict) and (item.get("spec") or {}).get("type") == LOAD_BALANCER_SERVICE_TYPE
    })
    return {SERVICES_KEY: set(names), SERVICES_COMMAND_KEY: command, SERVICES_ERROR_KEY: "",
            SERVICES_DIGEST_KEY: json.dumps(names), SERVICES_SECONDS_KEY: result.duration_s}


def _rule_denies(rule: dict) -> bool:
    """Whether the rule is a DENY rule, which is how gcloud lists one: `denied`
    entries in place of `allowed` ones."""
    return bool(rule.get("denied"))


def _rule_traffic(rule: dict) -> str:
    """What the rule lets through or blocks, from where and to where, for an excerpt."""
    verb, entries = (SVC_VERB_DENIES, rule.get("denied")) if _rule_denies(rule) else (SVC_VERB_ALLOWS, rule.get("allowed"))
    specs = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        protocol = str(entry.get("IPProtocol") or SVC_ALL_PROTOCOLS)
        ports = entry.get("ports") or []
        specs.append(PORT_SEPARATOR.join(f"{protocol}:{port}" for port in ports) if ports else protocol)
    sources = CLUSTER_NAME_SEPARATOR.join(str(r) for r in rule.get("sourceRanges") or []) or SVC_NO_SOURCE_RANGE
    destinations = CLUSTER_NAME_SEPARATOR.join(str(r) for r in rule.get("destinationRanges") or [])
    target = SVC_TO_NODE_DESTINATIONS.format(destinations=destinations) if destinations else SVC_TO_NODES
    return f"{verb} {CLUSTER_NAME_SEPARATOR.join(specs) or SVC_NO_TRAFFIC} from {sources} to {target}"


def orphaned_service_rules(
    firewalls: list, project: str, clusters_by_id: dict, services_of, started: str | None = None,
    clusters_gap: str = "",
) -> tuple[list[dict], list[tuple[str, str, bool]], list[dict]]:
    """`(hits, undecided, reads)` for SOP 2.10. A hit is a per-Service rule
    whose node tag ties it to one listed cluster on the rule's network, whose
    LoadBalancer Services that cluster's read holds in full, and whose named
    Service is not among them. `undecided` is `(rule name, why, transient)`
    for each rule that is per-Service but cannot be judged, `transient` when a
    later run can decide it (a failed Services read, a rule created during the
    run, or a rule whose tags name no listed cluster while `clusters_gap` says
    the clusters view is incomplete). A rule whose tags name no listed cluster
    is otherwise 2.9's and in neither list. `services_of(cluster view)` is
    `read_cluster_services`, cached by the caller, and asked only for a rule
    that needs it; `reads` are the passed reads the verdicts rested on, each
    once."""
    hits: list[dict] = []
    undecided: list[tuple[str, str, bool]] = []
    reads: dict[str, dict] = {}
    for rule in firewalls or []:
        if not isinstance(rule, dict):
            continue
        owner = service_rule_owner(rule)
        if owner is None:
            continue
        name = str(rule.get("name") or "")
        service, why = owner
        transient = False
        cluster = None
        if not why:
            cluster, why = _service_rule_cluster(rule, project, clusters_by_id)
            if cluster is None and not why:
                if not clusters_gap:
                    continue
                why, transient = SVC_UNDECIDED_UNLISTED_INCOMPLETE.format(gap=clusters_gap), True
        if not why:
            why = _created_during_run(rule, started)
            # Created during the run passes; an unreadable timestamp lasts.
            transient = bool(why) and why != ORPHAN_CREATED_UNREAD.format(created=str(rule.get("creationTimestamp")))
        if not why and (cluster["project"], cluster["location"], cluster["name"]) in declared_scope.excluded_clusters:
            why = SVC_UNDECIDED_EXCLUDED.format(cluster=cluster["ref"])
        read = services_of(cluster) if not why else None
        if read is not None and read[SERVICES_KEY] is None:
            why = SVC_UNDECIDED_SERVICES_UNREAD.format(cluster=cluster["ref"], error=read[SERVICES_ERROR_KEY])
            transient = True
        if why:
            undecided.append((name, why, transient))
            continue
        reads.setdefault(read[SERVICES_COMMAND_KEY], read)
        if service in read[SERVICES_KEY]:
            continue
        created = str(rule.get("creationTimestamp") or "") or SVC_UNKNOWN_CREATION
        parts = [
            SVC_ORPHAN_HEAD.format(service=service, cluster=cluster["ref"]),
            _rule_traffic(rule),
            *([SVC_DISABLED_CLAUSE] if rule.get("disabled") else []),
            SVC_CREATED_CLAUSE.format(created=created),
            *([SVC_ORPHAN_HOST_CLAUSE.format(project=project, cluster_project=cluster["project"])]
              if cluster["project"] != project else []),
            SVC_ORPHAN_CAUSE,
            SVC_ORPHAN_BLIND_SPOT,
        ]
        hits.append({
            "object": f"FirewallRule/{name}",
            "excerpt": NOTE_SEPARATOR.join(parts),
            # The arm's own sentence: IMPACT's one constant cannot say both
            # "admits" and "blocks" truly.
            "impact": SVC_ORPHAN_IMPACTS[(_rule_denies(rule), bool(rule.get("disabled")))],
            HIT_CLUSTER_PROJECT_KEY: cluster["project"],
            HIT_SERVICES_COMMAND_KEY: read[SERVICES_COMMAND_KEY],
        })
    return hits, sorted(undecided), list(reads.values())


def service_rule_note(undecided: list[tuple[str, str]], sentence: str = SVC_UNDECIDED_NOTE) -> str:
    """The target's sentence for undecided 2.10 rules (`(name, why)`), or "":
    SVC_UNDECIDED_NOTE for its `notes`, SVC_UNDECIDED_LIMITATION for its
    `limitations`."""
    if not undecided:
        return ""
    named = NOTE_SEPARATOR.join(f"{name} ({why})" for name, why in undecided[:MAX_NAMED_UNDECIDED_SERVICE_RULES])
    extra = len(undecided) - MAX_NAMED_UNDECIDED_SERVICE_RULES
    named += MORE_UNDECIDED_SUFFIX.format(count=extra) if extra > 0 else ""
    return sentence.format(count=len(undecided), named=named)


def clusters_view_gap(
    view: dict, project: str, fleet_complete: bool = True, xpn: str | None = "", declared_host: bool = False,
) -> str:
    """Why the clusters that can own `project`'s rules may not all be listed,
    or "", by 2.9's own rule (`orphan_unknown`), so a rule 2.9 decides is never
    also held here. A Shared VPC host (`declared_host`, `xpn` HOST, or `xpn`
    None when that read failed) serves every project's clusters: any clusters
    read that failed, was partial or was never made, or a run that did not
    read every project in scope. Any other project serves only its own
    clusters: its own read that failed, was partial or gave a cluster no id."""
    if declared_host or xpn is None or xpn == XPN_HOST:
        if view.get("unread"):
            return SVC_CLUSTERS_UNREAD_GAP.format(projects=CLUSTER_NAME_SEPARATOR.join(sorted(view["unread"])))
        return "" if fleet_complete else SVC_FLEET_INCOMPLETE_GAP
    if project in view.get("unread", ()):
        return SVC_CLUSTERS_UNREAD_GAP.format(projects=project)
    if project in view.get("idless", ()):
        return SVC_IDS_UNREAD_GAP.format(projects=project)
    return ""


def apply_service_rule_verdicts(
    entries: list[dict], cluster_reads: dict, started: str | None = None, clusters_gaps: dict | None = None,
) -> None:
    """Judge SOP 2.10 on every collected project target whose firewall read
    passed, against the clusters every project's clusters read listed: on a
    Shared VPC the rule is in the host and the cluster in a service project. A
    cluster's Services are read only when a rule needs them, once per run.
    The Services reads a target's verdicts rested on join its `commands`
    record. An undecided rule that lasts goes under `notes`, one a later run
    can decide under `limitations`, and every one under `noted_objects`."""
    clusters_by_id = service_rule_clusters(cluster_reads)
    cache: dict[str, dict] = {}

    def services_of(cluster: dict) -> dict:
        if cluster["ref"] not in cache:
            cache[cluster["ref"]] = read_cluster_services(cluster)
        return cache[cluster["ref"]]

    for entry in entries:
        project = entry.get("project", "")
        if entry.get("outcome") != OUTCOME_COLLECTED or project not in FIREWALL_READS:
            continue
        if SERVICE_RULE_CHECK_SLUG not in {c["check"] for c in entry.get("commands", [])}:
            continue
        reads = FIREWALL_READS[project]
        hits, undecided, used = orphaned_service_rules(
            reads["firewalls"], project, clusters_by_id, services_of, started, (clusters_gaps or {}).get(project, "")
        )
        slug_reads = reads[SERVICE_RULE_READS_KEY]
        for read in used:
            slug_reads.add(read[SERVICES_COMMAND_KEY], read[SERVICES_DIGEST_KEY], read[SERVICES_SECONDS_KEY])
        entry["commands"] = [
            {"check": SERVICE_RULE_CHECK_SLUG, **joined_record(slug_reads)} if c["check"] == SERVICE_RULE_CHECK_SLUG
            else c
            for c in entry["commands"]
        ]
        entry["candidates"] = [c for c in entry["candidates"] if c["check"] != SERVICE_RULE_CHECK_SLUG] + [
            emit(SERVICE_RULE_CHECK_SLUG, hit, joined_command([
                reads["firewalls_command"],
                shlex.join(subnet_commands(hit[HIT_CLUSTER_PROJECT_KEY])["clusters"]),
                hit[HIT_SERVICES_COMMAND_KEY],
            ]))
            for hit in hits
        ]
        note = service_rule_note([(name, why) for name, why, transient in undecided if not transient])
        if note:
            entry[NOTES_KEY] = NOTE_SEPARATOR.join([text for text in (entry.get(NOTES_KEY, ""), note) if text])
        limitation = service_rule_note(
            [(name, why) for name, why, transient in undecided if transient], SVC_UNDECIDED_LIMITATION
        )
        if limitation:
            entry["limitations"] = LIMITATION_JOINER.join(
                [text for text in (entry.get("limitations", ""), limitation) if text]
            )
        entry.setdefault(NOTED_OBJECTS_KEY, []).extend(
            {"check": SERVICE_RULE_CHECK_SLUG, "object": f"FirewallRule/{name}", "command": reads["firewalls_command"]}
            for name, _, _ in undecided
        )
        if not entry[NOTED_OBJECTS_KEY]:
            del entry[NOTED_OBJECTS_KEY]


# --------------------------------------------------------------------------- #
# The manifest.
# --------------------------------------------------------------------------- #


class SlugReads:
    """The reads that backed one check: their commands, their summed time, and
    a running digest of their output. Each body is hashed as it arrives and not
    kept, so a project's reads do not pile up in memory; hashing in order equals
    hashing the concatenation."""

    def __init__(self) -> None:
        self.commands: list[str] = []
        self.duration_s = 0.0
        self._digest = hashlib.sha256()

    def add(self, command: str, stdout: str, seconds: float) -> None:
        self.commands.append(command)
        self.duration_s += seconds
        self._digest.update((stdout or "").encode("utf-8"))

    def hexdigest(self) -> str:
        return self._digest.hexdigest()


def joined_command(parts: list[str]) -> str:
    """`parts` joined as one pasteable line, clipped at a join boundary with
    the cut reads counted rather than dropped."""
    joined = COMMAND_JOINER.join(parts)
    if len(joined) <= MAX_COMMAND_CHARS:
        return joined
    kept = parts[:1]
    for part in parts[1:]:
        if len(COMMAND_JOINER.join([*kept, part])) > MAX_COMMAND_CHARS - JOIN_TAIL_BUDGET_CHARS:
            break
        kept.append(part)
    return (COMMAND_JOINER.join(kept) + f"  # and {len(parts) - len(kept)} more read(s) of the same shape")[
        :MAX_COMMAND_CHARS
    ]


def joined_record(reads: SlugReads) -> dict:
    """One `commands` entry covering every read that backed one check. `rc` is
    0 because only reads that passed their gate are recorded."""
    return {
        "command": joined_command(reads.commands),
        "rc": 0,
        "duration_s": round(reads.duration_s, 2),
        "output_sha256": reads.hexdigest(),
    }


class GateFailure(Exception):
    """A read failed. The project target records the checks that use this read
    as unevaluated, and the other checks keep their verdicts."""


class ComputeApiDisabled(Exception):
    """The project's own Compute Engine API is off: nothing here to audit."""


def emit(slug: str, hit: dict, command: str) -> dict:
    """A manifest candidate. `command` is the read that produced this hit, so
    `adopt_collector_evidence` publishes a command that reproduces it. A hit
    that carries its own `impact` (SOP 2.10: which arm fired) has it kept by
    `finish` over the worker's rewrite."""
    candidate = {
        "check": slug,
        "namespace": "",
        "object": hit["object"],
        "severity": SEVERITY[slug],
        "excerpt": hit["excerpt"],
        "impact": hit.get("impact") or IMPACT[slug],
        "command": command,
    }
    if hit.get("impact"):
        candidate[IMPACT_AUTHORITATIVE_KEY] = True
    return candidate


def project_commands(project: str) -> dict[str, list[str]]:
    """The project target's list reads, by role."""
    flag, fmt = f"{PROJECT_FLAG}={project}", JSON_FORMAT
    return {
        "routers": [GCLOUD, "compute", "routers", "list", flag, ROUTERS_FORMAT],
        "forwarding_rules": [GCLOUD, "compute", "forwarding-rules", "list", flag, fmt],
        "networks": [GCLOUD, "compute", "networks", "list", flag, NETWORKS_FORMAT],
        "security_policies": [GCLOUD, "compute", "security-policies", "list", flag, SECURITY_POLICIES_FORMAT],
        "backend_services": [GCLOUD, "compute", "backend-services", "list", flag, BACKEND_SERVICES_FORMAT],
        "firewall_rules": [GCLOUD, "compute", "firewall-rules", "list", flag, fmt],
        "instances": [GCLOUD, "compute", "instances", "list", flag, FIREWALL_INSTANCES_FORMAT],
        "xpn_status": [GCLOUD, "compute", "project-info", "describe", flag, XPN_STATUS_FORMAT],
    }


def router_commands(project: str, router: str, region: str, nat: str | None = None) -> list[str]:
    """A router's `get-status`, or one gateway's `get-nat-mapping-info`."""
    tail = [f"--region={region}", f"{PROJECT_FLAG}={project}", JSON_FORMAT]
    if nat is None:
        return [GCLOUD, "compute", "routers", "get-status", router, *tail]
    return [GCLOUD, "compute", "routers", "get-nat-mapping-info", router, f"--nat-name={nat}", *tail]


def collect_project_target(
    project: str, instance_cache: dict | None = None, cluster_cache: dict | None = None, network_host: bool = False
) -> dict | None:
    """The `project/<project>` entry for the nine project-level checks, or None
    for a project whose own Compute Engine API is off.

    A failed read costs only the checks that use it. Each such check goes in
    `checks_unevaluated` with a `limitations` sentence, and the other checks
    keep their verdicts. The target is `gate-failed` only when no check has a
    read that passed. `instance_cache` holds the `instances list` result that
    the subnet sweep already read for this project, so the run reads it once;
    `cluster_cache` holds its `clusters list` result the same way.
    `network_host` marks a declared Shared VPC host outside the sweep: its
    Compute checks run, and the cluster check is not applicable.
    """
    name = f"{PROJECT_TARGET_PREFIX}{project}"
    reads: dict[str, SlugReads] = {}
    candidates: list[dict] = []
    unevaluated: list[dict] = []
    not_applicable: list[dict] = []
    limitations: list[str] = []
    errors: list[str] = []
    cmds = project_commands(project)

    def gated(cmd: list[str], slug: str, shape: type = list):
        parsed, error, stdout, seconds = read_gcloud_json(cmd)
        if parsed == API_DISABLED:
            raise ComputeApiDisabled()
        if error is not None or not isinstance(parsed, shape):
            raise GateFailure(error or f"`{shlex.join(cmd)}` returned {type(parsed).__name__}")
        reads.setdefault(slug, SlugReads()).add(shlex.join(cmd), stdout, seconds)
        return parsed

    def unread(slug: str, exc: GateFailure) -> None:
        reads.pop(slug, None)
        candidates[:] = [c for c in candidates if c["check"] != slug]
        errors.append(f"{slug}: {exc}")
        reason = str(exc)[:ERROR_EXCERPT_CHARS]
        unevaluated.append({"check": slug, "reason": reason})
        limitations.append(UNREAD_CHECK_LIMITATION.format(check=slug, error=reason))

    project_routers: list = []
    routers_read: dict = {}

    def nat() -> None:
        routers = gated(cmds["routers"], NAT_CHECK_SLUG)
        project_routers.extend(
            {**router, ORIGIN_PROJECT_KEY: project} for router in routers if isinstance(router, dict)
        )
        routers_read["stdout"] = json.dumps(routers)
        for router in routers:
            if not isinstance(router, dict) or not router.get("nats"):
                continue
            router_name = router.get("name", "")
            region = _last_segment(router.get("region", ""))
            router_reads = [cmds["routers"], router_commands(project, router_name, region)]
            status = gated(router_reads[-1], NAT_CHECK_SLUG, dict)
            mappings = {}
            for gateway in router["nats"]:
                if not gateway.get("enableDynamicPortAllocation"):
                    continue
                nat_name = gateway.get("name", "")
                router_reads.append(router_commands(project, router_name, region, nat_name))
                mappings[nat_name] = gated(router_reads[-1], NAT_CHECK_SLUG)
            hit = check_router_nat(router, status, mappings)
            if hit:
                candidates.append(emit(NAT_CHECK_SLUG, hit, joined_command([shlex.join(c) for c in router_reads])))

    project_forwarding_rules: list = []
    forwarding_read: dict = {}

    def psc() -> None:
        forwarding_rules = gated(cmds["forwarding_rules"], PSC_CHECK_SLUG)
        project_forwarding_rules.extend(
            {**rule, ORIGIN_PROJECT_KEY: project} for rule in forwarding_rules if isinstance(rule, dict)
        )
        forwarding_read["stdout"] = json.dumps(forwarding_rules)
        candidates.extend(
            emit(PSC_CHECK_SLUG, hit, shlex.join(cmds["forwarding_rules"]))
            for hit in check_psc_routing(forwarding_rules)
        )

    def mtu() -> None:
        networks = gated(cmds["networks"], MTU_CHECK_SLUG)
        candidates.extend(
            emit(MTU_CHECK_SLUG, hit, shlex.join(cmds["networks"])) for hit in check_mtu_mismatch(networks, project)
        )

    project_backend_services: list = []
    backends_read: dict = {}

    def _read_backends_for(slug: str) -> list:
        backends = gated(cmds["backend_services"], slug)
        project_backend_services.extend(
            {**svc, ORIGIN_PROJECT_KEY: project} for svc in backends if isinstance(svc, dict)
        )
        backends_read["stdout"] = json.dumps(backends)
        return backends

    def armor() -> None:
        policies = gated(cmds["security_policies"], ARMOR_CHECK_SLUG)
        backends = _read_backends_for(ARMOR_CHECK_SLUG)
        armor_command = command_text(cmds["security_policies"], cmds["backend_services"])
        candidates.extend(emit(ARMOR_CHECK_SLUG, hit, armor_command) for hit in check_cloud_armor(policies, backends))

    undecided: list[str] = []

    # Whether this project's instances listing warned that it may be
    # incomplete; §2.9 holds the project's dead-tag rules when it did.
    instances_partial: dict = {}

    def cached_instances() -> list:
        cached = (instance_cache or {}).get(project)
        if cached is None:
            warnings: list[str] = []
            parsed, error, stdout, seconds = read_gcloud_json(cmds["instances"], warnings=warnings)
            if parsed == API_DISABLED:
                raise ComputeApiDisabled()
            if error is not None or not isinstance(parsed, list):
                raise GateFailure(error or f"`{shlex.join(cmds['instances'])}` returned {type(parsed).__name__}")
            reads.setdefault(FIREWALL_CHECK_SLUG, SlugReads()).add(shlex.join(cmds["instances"]), stdout, seconds)
            instances_partial["text"] = incomplete_listing(warnings) or ""
            return parsed
        items, error, partial = cached
        instances_partial["text"] = partial or ""
        if items == API_DISABLED:
            raise ComputeApiDisabled()
        if error is not None or not isinstance(items, list):
            raise GateFailure(error or f"`{shlex.join(cmds['instances'])}` returned {type(items).__name__}")
        reads.setdefault(FIREWALL_CHECK_SLUG, SlugReads()).add(shlex.join(cmds["instances"]), json.dumps(items), 0.0)
        return items

    # What firewall() read, kept for hc_shadow(), which uses the same two
    # listings. A read that failed there is kept as its failure, so
    # hc_shadow() fails the same way rather than reading again: a project
    # whose reads failed is left out of the fleet pass, and a verdict from a
    # second read would stand on its own instances alone.
    firewall_data: dict = {}

    def firewall() -> None:
        try:
            firewalls = gated(cmds["firewall_rules"], FIREWALL_CHECK_SLUG)
        except GateFailure as exc:
            firewall_data["firewalls_failure"] = exc
            firewall_data["failure"] = exc
            raise
        firewall_data["firewalls"] = firewalls
        try:
            instances = [
                {**inst, ORIGIN_PROJECT_KEY: project}
                for inst in cached_instances()
                if isinstance(inst, dict)
            ]
        except GateFailure as exc:
            firewall_data["failure"] = exc
            raise
        firewall_data["instances"] = instances
        forwarding_unread = "stdout" not in forwarding_read
        if forwarding_unread:
            limitations.append(FORWARDING_UNREAD_LIMITATION)
        else:
            reads[FIREWALL_CHECK_SLUG].add(shlex.join(cmds["forwarding_rules"]), forwarding_read["stdout"], 0.0)
        FIREWALL_READS[project] = {
            "firewalls": firewalls,
            "instances": instances,
            "firewalls_command": shlex.join(cmds["firewall_rules"]),
            "instances_command": shlex.join(cmds["instances"]),
            "limitations": limitations,
            "forwarding_rules": project_forwarding_rules,
            "forwarding_command": None if forwarding_unread else shlex.join(cmds["forwarding_rules"]),
            "forwarding_unread": forwarding_unread,
            "instances_partial": instances_partial.get("text", ""),
        }
        hits, rules = world_open_ingress(firewalls, instances, project, project_forwarding_rules)
        candidates.extend(emit(FIREWALL_CHECK_SLUG, hit, firewall_command(project, hit)) for hit in hits)
        undecided.extend(rules)

    hc_undecided: list[str] = []

    def hc_shadow() -> None:
        firewalls_command = shlex.join(cmds["firewall_rules"])
        instances_command = shlex.join(cmds["instances"])
        # firewall() runs first and either read both listings or kept its
        # failure; a ComputeApiDisabled from it ends the whole target.
        if "failure" in firewall_data:
            raise firewall_data["failure"]
        firewalls = firewall_data["firewalls"]
        instances = firewall_data["instances"]
        slug_reads = reads.setdefault(HC_SHADOW_CHECK_SLUG, SlugReads())
        slug_reads.add(firewalls_command, json.dumps(firewalls), 0.0)
        slug_reads.add(instances_command, json.dumps(instances), 0.0)
        hits, rules = health_check_shadowed(firewalls, instances, project)
        command = joined_command([firewalls_command, instances_command])
        candidates.extend(emit(HC_SHADOW_CHECK_SLUG, hit, command) for hit in hits)
        hc_undecided.extend(rules)

    # What dns_cache() read, kept for orphan() and default_deny_gke(), which use the same listing.
    cluster_data: dict = {}
    clusters_data: dict = {}

    def dns_cache() -> None:
        if network_host:
            not_applicable.append({"check": DNS_CACHE_CHECK_SLUG, "reason": DNS_CACHE_NETWORK_HOST_REASON})
            return
        cmd = subnet_commands(project)["clusters"]
        cached = (cluster_cache or {}).get(project)
        if cached is None:
            warnings: list[str] = []
            clusters, error = run_gcloud_json(cmd, warnings=warnings)
            cached = (clusters, error, incomplete_listing(warnings))
            if cluster_cache is not None:
                # The fleet pass judges §2.9 against every project's clusters.
                cluster_cache[project] = cached
        cluster_data["read"] = cached
        clusters, error, partial = cached
        clusters_data["clusters"] = clusters
        clusters_data["error"] = error
        clusters_data["partial"] = partial
        clusters_data["cmd"] = cmd
        if clusters == API_DISABLED:
            not_applicable.append({"check": DNS_CACHE_CHECK_SLUG, "reason": DNS_CACHE_NO_GKE_REASON})
            return
        if error is not None or not isinstance(clusters, list):
            raise GateFailure(error or f"`{shlex.join(cmd)}` returned {type(clusters).__name__}")
        clusters_stdout = json.dumps(clusters)
        reads.setdefault(DNS_CACHE_CHECK_SLUG, SlugReads()).add(shlex.join(cmd), clusters_stdout, 0.0)
        if partial:
            limitations.append(_partial_limitation(DNS_CACHE_READ, cmd, partial))
        # The subnet sweep counts an excluded cluster's addresses; this check judges the
        # cluster itself, which the operator left out on purpose.
        kept = declared_scope.drop_excluded(project, clusters)
        clusters_data["kept"] = kept
        clusters_data["stdout"] = clusters_stdout
        hits, undecided_clusters = check_nodelocal_dnscache(kept)
        candidates.extend(emit(DNS_CACHE_CHECK_SLUG, hit, shlex.join(cmd)) for hit in hits)
        if undecided_clusters:
            limitations.append(
                DNS_CACHE_UNDECIDED_LIMITATION.format(
                    check=DNS_CACHE_CHECK_SLUG, clusters=CLUSTER_NAME_SEPARATOR.join(undecided_clusters)
                )
            )

    def orphan() -> None:
        # Reads only: the verdicts need every project's clusters, so
        # `apply_fleet_firewall_reads` makes them, in one place. firewall()
        # and dns_cache() run first; this check reuses both reads.
        if "failure" in firewall_data:
            raise firewall_data["failure"]
        firewalls_command = shlex.join(cmds["firewall_rules"])
        slug_reads = reads.setdefault(ORPHAN_CHECK_SLUG, SlugReads())
        slug_reads.add(firewalls_command, json.dumps(firewall_data["firewalls"]), 0.0)
        # The instances read: a VM that carries a dead tag holds the rule.
        slug_reads.add(shlex.join(cmds["instances"]), json.dumps(firewall_data["instances"]), 0.0)
        if network_host:
            # No clusters read and no host-status read: the declaration says
            # it is a host, and its clusters are its service projects'.
            return
        cmd = subnet_commands(project)["clusters"]
        if "read" not in cluster_data:
            raise GateFailure(f"`{shlex.join(cmd)}` was not read")
        clusters, error, _ = cluster_data["read"]
        if clusters != API_DISABLED and (error is not None or not isinstance(clusters, list)):
            raise GateFailure(error or f"`{shlex.join(cmd)}` returned {type(clusters).__name__}")
        slug_reads.add(shlex.join(cmd), json.dumps(clusters), 0.0)
        FIREWALL_READS[project]["clusters_read"] = cluster_data["read"]
        xpn, xpn_command, xpn_out, seconds = xpn_status(project)
        FIREWALL_READS[project]["xpn_status"] = xpn
        if xpn is None:
            # A failed read is not recorded as one that passed: its error
            # goes into the hold reason instead.
            FIREWALL_READS[project]["xpn_error"] = xpn_out
        else:
            slug_reads.add(xpn_command, xpn_out, seconds)
            FIREWALL_READS[project]["xpn_command"] = xpn_command

    def service_rule() -> None:
        # Reads only: the verdicts need every project's clusters and the
        # Services of the clusters the rules target, so
        # `apply_service_rule_verdicts` makes them and adds those reads to
        # this record. firewall() runs first; this check reuses its read.
        if "failure" in firewall_data:
            raise firewall_data["failure"]
        slug_reads = reads.setdefault(SERVICE_RULE_CHECK_SLUG, SlugReads())
        slug_reads.add(shlex.join(cmds["firewall_rules"]), json.dumps(firewall_data["firewalls"]), 0.0)
        FIREWALL_READS[project][SERVICE_RULE_READS_KEY] = slug_reads

    dd_unattributed: dict[str, set[str]] = {}

    def default_deny_gke() -> None:
        if "stdout" not in backends_read:
            try:
                _read_backends_for(DEFAULT_DENY_GKE_CHECK_SLUG)
            except GateFailure:
                pass
        firewalls_unread = "firewalls_failure" in firewall_data
        raw_firewalls = [] if firewalls_unread else firewall_data["firewalls"]
        stamped_firewalls = [
            {**rule, ORIGIN_PROJECT_KEY: project} for rule in raw_firewalls if isinstance(rule, dict)
        ]
        firewalls_command = None if firewalls_unread else shlex.join(cmds["firewall_rules"])
        routers_unread = "stdout" not in routers_read
        routers_command = None if routers_unread else shlex.join(cmds["routers"])
        forwarding_unread = "stdout" not in forwarding_read
        forwarding_command = None if forwarding_unread else shlex.join(cmds["forwarding_rules"])
        backends_unread = "stdout" not in backends_read
        backends_command = None if backends_unread else shlex.join(cmds["backend_services"])
        gke_api_disabled = clusters_data.get("clusters") == API_DISABLED
        kept_clusters = clusters_data.get("kept") or []
        clusters_command = shlex.join(clusters_data["cmd"]) if "kept" in clusters_data else None
        DEFAULT_DENY_READS[project] = {
            "firewalls": stamped_firewalls,
            "firewalls_command": firewalls_command,
            "firewalls_unread": firewalls_unread,
            "clusters": kept_clusters,
            "clusters_command": clusters_command,
            "routers": project_routers,
            "routers_command": routers_command,
            "routers_unread": routers_unread,
            "forwarding_rules": project_forwarding_rules,
            "forwarding_command": forwarding_command,
            "forwarding_unread": forwarding_unread,
            "backend_services": project_backend_services,
            "backends_command": backends_command,
            "backends_unread": backends_unread,
            "evaluated": False,
            "limitations": limitations,
        }
        if project not in SUBNET_LISTED_PROJECTS:
            subnet_cmds = host_subnet_commands(project) if network_host else subnet_commands(project)
            listed_subnets, listed_subnets_err = run_gcloud_json(subnet_cmds["subnets"])
            if listed_subnets_err is None and isinstance(listed_subnets, list):
                _record_subnet_cidrs(project, listed_subnets, SUBNET_CIDRS)
        if network_host:
            reads.pop(DEFAULT_DENY_GKE_CHECK_SLUG, None)
            not_applicable.append({"check": DEFAULT_DENY_GKE_CHECK_SLUG, "reason": DNS_CACHE_NETWORK_HOST_REASON})
            return
        if gke_api_disabled:
            reads.pop(DEFAULT_DENY_GKE_CHECK_SLUG, None)
            not_applicable.append({"check": DEFAULT_DENY_GKE_CHECK_SLUG, "reason": DNS_CACHE_NO_GKE_REASON})
            return
        if firewalls_unread:
            raise firewall_data["firewalls_failure"]
        if "kept" not in clusters_data:
            clusters_cmd = clusters_data.get("cmd") or subnet_commands(project)["clusters"]
            raise GateFailure(
                clusters_data.get("error")
                or f"`{shlex.join(clusters_cmd)}` returned {type(clusters_data.get('clusters')).__name__}"
            )
        prior_reads = reads.get(DEFAULT_DENY_GKE_CHECK_SLUG)
        slug_reads = reads[DEFAULT_DENY_GKE_CHECK_SLUG] = SlugReads()
        if prior_reads is not None:
            slug_reads.duration_s = prior_reads.duration_s
        slug_reads.add(firewalls_command, json.dumps(raw_firewalls), 0.0)
        slug_reads.add(clusters_command, clusters_data["stdout"], 0.0)
        if routers_command:
            slug_reads.add(routers_command, routers_read["stdout"], 0.0)
        else:
            limitations.append(DEFAULT_DENY_ROUTERS_UNREAD_LIMITATION)
        if forwarding_command:
            slug_reads.add(forwarding_command, forwarding_read["stdout"], 0.0)
        if backends_command:
            slug_reads.add(backends_command, backends_read["stdout"], 0.0)
        unread_lb_reads: list[str] = []
        if forwarding_unread:
            unread_lb_reads.append(FORWARDING_RULES_LIST_LABEL)
        if backends_unread:
            unread_lb_reads.append(BACKEND_SERVICES_LIST_LABEL)
        if unread_lb_reads:
            limitations.append(DEFAULT_DENY_LB_UNREAD_LIMITATION.format(reads=" and ".join(unread_lb_reads)))
        DEFAULT_DENY_READS[project]["evaluated"] = True
        hits = check_default_deny_gke_rules(
            kept_clusters,
            stamped_firewalls,
            project,
            project_routers,
            project_forwarding_rules,
            project_backend_services,
            routers_unread_projects={project} if routers_unread else set(),
            unattributed_lbs_out=dd_unattributed,
            subnet_cidrs=SUBNET_CIDRS,
        )
        candidates.extend(
            emit(DEFAULT_DENY_GKE_CHECK_SLUG, hit, default_deny_command(project, hit)) for hit in hits
        )

    try:
        for slug, check in (
            (NAT_CHECK_SLUG, nat),
            (PSC_CHECK_SLUG, psc),
            (MTU_CHECK_SLUG, mtu),
            (ARMOR_CHECK_SLUG, armor),
            (FIREWALL_CHECK_SLUG, firewall),
            (DNS_CACHE_CHECK_SLUG, dns_cache),
            # After firewall(), whose reads it reuses, in SOP order (2.8).
            (HC_SHADOW_CHECK_SLUG, hc_shadow),
            # After firewall() and dns_cache(), whose reads it reuses (2.9).
            (ORPHAN_CHECK_SLUG, orphan),
            # After firewall(), whose read it reuses (2.10).
            (SERVICE_RULE_CHECK_SLUG, service_rule),
            # After firewall() and dns_cache(), whose reads it reuses (2.11).
            (DEFAULT_DENY_GKE_CHECK_SLUG, default_deny_gke),
        ):
            try:
                check()
            except GateFailure as exc:
                unread(slug, exc)
    except ComputeApiDisabled:
        FIREWALL_READS.pop(project, None)
        DEFAULT_DENY_READS.pop(project, None)
        sys.stderr.write(f"{project}: Compute Engine API is not enabled; nothing here to audit\n")
        return None
    if not reads:
        return {
            "name": name,
            "project": project,
            "location": GLOBAL_LOCATION,
            "outcome": OUTCOME_GATE_FAILED,
            # The first failure in full: it names the read that every later
            # read then also failed.
            "error": errors[0],
        }
    entry = {
        "name": name,
        "project": project,
        "location": GLOBAL_LOCATION,
        "outcome": OUTCOME_COLLECTED,
        "commands": [{"check": slug, **joined_record(slug_reads)} for slug, slug_reads in reads.items()],
        "candidates": candidates,
        "checks_not_applicable": not_applicable,
    }
    if unevaluated:
        entry["checks_unevaluated"] = unevaluated
    all_limitations = [
        *limitations,
        undecided_limitation(undecided),
        hc_shadow_limitation(hc_undecided),
        default_deny_unattributed_lb_limitation(dd_unattributed),
    ]
    all_limitations = [text for text in all_limitations if text]
    if all_limitations:
        entry["limitations"] = LIMITATION_JOINER.join(all_limitations)
    return entry


def candidate_from_finding(finding: dict) -> dict:
    """A subnet sweep finding as a manifest candidate: the identity, the
    computed evidence and the impact. The title and recommendation are the
    worker's to write."""
    evidence = finding.get("evidence") or {}
    return {
        "check": finding["check"],
        "namespace": finding.get("namespace", ""),
        "object": finding["object"],
        "severity": finding["severity"],
        "excerpt": evidence.get("excerpt", ""),
        "impact": finding.get("impact", ""),
        "command": evidence.get("command", ""),
    }


def subnet_targets(projects: list[str], usage: dict | None = None,
                   network_hosts: list[str] | tuple = ()) -> list[dict]:
    """The subnet sweep's entries, skipped rows and findings as manifest
    targets: each evaluated subnet `collected` with its findings as candidates,
    each skipped row `gate-failed` with its reason as the error."""
    skipped: list[dict] = []
    active: list[dict] = []
    usage = usage if usage is not None else read_subnet_usage(projects, network_hosts=network_hosts)
    findings = audit_subnet_capacity(projects, usage, skipped, active, network_hosts)
    by_target: dict[str, list[dict]] = {}
    for finding in findings:
        by_target.setdefault(finding["cluster"], []).append(candidate_from_finding(finding))
    entries = []
    for entry in active:
        target = {
            "name": entry["name"],
            "project": entry["project"],
            "location": entry["location"],
            "outcome": OUTCOME_COLLECTED,
            "commands": [{"check": run["check"], "command": run["command"], "rc": 0} for run in entry["checks_run"]],
            "candidates": by_target.get(entry["name"], []),
            "checks_not_applicable": [],
        }
        if entry.get("limitations"):
            target["limitations"] = entry["limitations"]
        if entry.get(NOTES_KEY):
            target[NOTES_KEY] = entry[NOTES_KEY]
        entries.append(target)
    for row in skipped:
        entries.append({
            "name": row["name"],
            "project": row["project"],
            "location": row["location"],
            "outcome": OUTCOME_GATE_FAILED,
            "error": row["reason"],
        })
    return entries


def unenumerated_entry(notes: list[str], declared_sweep: bool = False) -> dict:
    """One `project/UNENUMERATED_PROJECTS` row for everything that narrowed or
    lost part of the fleet; its notes are clipped, not its tail."""
    # Under a declared scope the fleet's size is known exactly, so the tail says
    # so rather than calling it unknown.
    tail = fleet_scope_args.DECLARED_SCOPE_TAIL if declared_sweep else UNENUMERATED_TAIL
    budget = ERROR_EXCERPT_CHARS - len(tail) - len(SENTENCE_END)
    name = f"{PROJECT_TARGET_PREFIX}{UNENUMERATED_PROJECTS}"
    return {
        "name": name,
        "project": UNENUMERATED_PROJECTS,
        "location": GLOBAL_LOCATION,
        "outcome": OUTCOME_GATE_FAILED,
        "error": f"{NOTE_SEPARATOR.join(notes)[:budget]}{SENTENCE_END}{tail}",
    }


def undeclared_network_hosts(project: str, clusters: list, known: set[str]) -> dict[str, list[str]]:
    """The Shared VPC hosts `project`'s clusters sit on that are not in
    `known`, each with its clusters' names: read from each cluster's
    `networkConfig.network` (`projects/<host>/global/networks/<name>`), so it
    costs no read."""
    found: dict[str, list[str]] = {}
    for cluster in clusters:
        if not isinstance(cluster, dict):
            continue
        network = (cluster.get("networkConfig") or {}).get("network") or cluster.get("network", "")
        host = _network_key(network, project).split("/")[1]
        if host and host != project.lower() and host not in {k.lower() for k in known}:
            found.setdefault(host, []).append(str(cluster.get("name", "")))
    return found


def note_undeclared_network_hosts(entries: list[dict], cluster_cache: dict, known: set[str]) -> None:
    """Adds to each collected project target a limitation per Shared VPC host
    its clusters use that the scope does not declare."""
    for entry in entries:
        project = entry.get("project", "")
        if entry.get("outcome") != OUTCOME_COLLECTED or project not in cluster_cache:
            continue
        clusters, error, _ = cluster_cache[project]
        if error is not None or not isinstance(clusters, list):
            continue
        # A cluster the operator excluded is not named in this line.
        clusters = [
            cluster for cluster in clusters
            if not isinstance(cluster, dict) or (
                project, cluster.get("location") or cluster.get("zone") or "", cluster.get("name") or ""
            ) not in declared_scope.excluded_clusters
        ]
        notes = [
            UNDECLARED_NETWORK_HOST_LIMITATION.format(count=len(names), host=host, clusters=", ".join(sorted(names)))
            for host, names in sorted(undeclared_network_hosts(project, clusters, known).items())
        ]
        if notes:
            # `limitations` is one string, joined as the target writes it.
            entry["limitations"] = LIMITATION_JOINER.join([text for text in [entry.get("limitations", ""), *notes] if text])


def collect_fleet(project_id: str | None = None, check: str = CHECK_ALL) -> dict:
    """The run manifest for every project in scope."""
    started_at = time.strftime(TIMESTAMP_FORMAT, time.gmtime())
    notes: list[str] = []
    projects = get_target_projects(project_id, notes)
    for note in notes:
        sys.stderr.write(f"{note}; auditing {projects or 'no project'}\n")
    entries: list[dict] = []
    api_off: list[str] = []
    FIREWALL_READS.clear()
    DEFAULT_DENY_READS.clear()
    SUBNET_CIDRS.clear()
    SUBNET_LISTED_PROJECTS.clear()
    # The subnet sweep's reads come first: the firewall check uses its clusters
    # read to find the networks that hold an Autopilot cluster.
    instance_cache: dict = {}
    cluster_cache: dict = {}
    # The declared Shared VPC hosts outside the sweep: read for their Compute
    # objects, so a host's firewall rules are measured against its service
    # projects' instances and its subnets against their addresses. Not on a
    # run scoped to one project, and not when no declared project is readable:
    # that run reports and publishes nothing.
    narrowed = bool((project_id or "").strip())
    hosts = [] if narrowed or not projects else [h for h in declared_scope.network_hosts if h not in projects]
    usage = (
        read_subnet_usage(projects, instance_cache, cluster_cache, hosts)
        if check in (CHECK_ALL, SUBNET_CHECK_SLUG)
        else None
    )
    if check in (CHECK_ALL, PROJECT_CHECKS_CHOICE):
        for project in [*projects, *hosts]:
            host_kw = {"network_host": True} if project in hosts else {}
            entry = collect_project_target(project, instance_cache, cluster_cache, **host_kw)
            if entry is None:
                api_off.append(project)
            else:
                entries.append(entry)
        apply_fleet_firewall_reads(
            entries, [*projects, *hosts], api_off, (usage or {}).get("autopilot_networks"),
            (usage or {}).get("clusters_unread"), cluster_cache, not notes, hosts, started_at,
            subnet_cidrs=SUBNET_CIDRS,
        )
        if declared_scope.declared and not narrowed:
            note_undeclared_network_hosts(entries, cluster_cache, {*projects, *hosts})
    if check in (CHECK_ALL, SUBNET_CHECK_SLUG):
        entries.extend(subnet_targets(projects, usage, hosts))
    if notes:
        entries.append(unenumerated_entry(notes, declared_scope.sweep_is_declared((project_id or "").strip())))
    # Under a declared scope the reason is in `notes` (nothing readable, the
    # flags missing, an override outside the scope); the generic row would
    # name remedies the scope forbids and the top-level error would take it.
    if not projects and not declared_scope.declared:
        sys.stderr.write("No target projects resolved from CLI, environment, or gcloud.\n")
        entries.append({
            "name": f"{PROJECT_TARGET_PREFIX}{UNKNOWN_PROJECT}",
            "project": UNKNOWN_PROJECT,
            "location": GLOBAL_LOCATION,
            "outcome": OUTCOME_GATE_FAILED,
            "error": "No GCP project ID configured or resolved",
        })
    manifest = {
        "version": MANIFEST_VERSION,
        "checks_revision": CHECKS_REVISION,
        "audit": AUDIT_SLUG,
        "started_at": started_at,
        "finished_at": time.strftime(TIMESTAMP_FORMAT, time.gmtime()),
        "clusters": entries,
    }
    # No target was read. The design's top-level `error` says so, and the SOP
    # answers it by not calling `finish`: the run has nothing to publish.
    if not any(entry.get("outcome") == OUTCOME_COLLECTED for entry in entries):
        reasons = [str(entry["error"]) for entry in entries if entry.get("error")]
        if api_off:
            reasons.insert(0, f"the Compute Engine API is off in {', '.join(sorted(api_off))}")
        manifest["error"] = (
            f"no target could be read: {len(entries)} target(s), none collected"
            + (f"{NOTE_SEPARATOR}{reasons[0]}" if reasons else "")
        )[:ERROR_EXCERPT_CHARS]
    return manifest


def write_atomically(path: str, text: str) -> None:
    """`text` to `path` through a sibling temporary file, so a run killed while
    writing leaves no half a manifest behind."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    partial = f"{path}.partial"
    with open(partial, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(partial, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Collect the GCP networking fabric audit's run manifest")
    parser.add_argument("--project-id", help="audit one project (on an install with a declared scope, one the fleet_scope tool lists, passed with its collector_args); omit to sweep --scope-projects when given, else resolve the scope (SOP §1)")
    fleet_scope_args.add_scope_arguments(parser)
    parser.add_argument("--output", help="write the manifest here and print a summary instead of it")
    parser.add_argument("--check", choices=CHECK_CHOICES, default=CHECK_ALL,
                        help=f"run the subnet sweep, the project-level checks ({PROJECT_CHECKS_CHOICE}), or both")
    args = parser.parse_args(argv)
    declared_scope.set(args.scope_projects, args.scope_unread, args.scope_exclude_clusters, args.scope_network_hosts)
    # A run killed before it writes must not leave the last run's manifest to
    # be read as this one's.
    if args.output:
        pathlib.Path(args.output).unlink(missing_ok=True)
    manifest = collect_fleet(args.project_id, args.check)
    text = json.dumps(manifest, indent=JSON_INDENT)
    if args.output:
        try:
            write_atomically(args.output, text)
        except OSError as exc:
            sys.stderr.write(f"Failed to write output to {args.output}: {exc}\n")
            return 1
        collected = sum(1 for e in manifest["clusters"] if e.get("outcome") == OUTCOME_COLLECTED)
        found = sum(len(e.get("candidates") or []) for e in manifest["clusters"])
        print(f"Collected {collected} of {len(manifest['clusters'])} target(s), {found} candidate(s); "
              f"wrote {args.output}" + (f"; error: {manifest['error']}" if manifest.get("error") else ""))
    else:
        print(text)
    return 1 if manifest.get("error") else 0


if __name__ == "__main__":
    sys.exit(main())
