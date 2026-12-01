#!/usr/bin/env python3
"""
networking_audit.py — collector for the GCP networking fabric and VPC IPAM audit.

Sweeps every project in scope for all nine checks of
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
  `audit_subnet_capacity`). No Network Analyzer insight and no
  `subnets list-usable`: both need grants the agent does not hold.
- `project/<project>` owes the other eight: `cloud-nat-exhaustion`
  (`routers list`, then `get-status` and a per-gateway `get-nat-mapping-info`
  for each dynamic-allocation gateway), `psc-routing-deadlock`
  (`forwarding-rules list`, unfiltered), `mtu-packet-fragmentation`
  (`networks list`, comparing ACTIVE peerings), `cloud-armor-false-positive`
  (`security-policies list` against `backend-services list`),
  `firewall-world-open-ingress` and `firewall-health-check-shadowed` (both
  `firewall-rules list` against `instances list`, read once),
  `missing-nodelocal-dnscache` (the sweep's `container clusters list`) and
  `firewall-default-deny-missing-gke-rules` (`firewall-rules list` against
  `container clusters list`, `routers list`, `forwarding-rules list` and
  `backend-services list`). A failed read costs only the checks that use it. Each such check
  goes in the target's `checks_unevaluated`, and the other checks keep their
  verdicts. The target is `gate-failed` only when no read passes.

`--check` narrows a run to the subnet sweep or to the project-level checks;
the default runs both. With `--output` the manifest is written there and a
one-line summary printed; without it the manifest goes to stdout.
"""

import argparse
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
CLUSTERS_FORMAT = (
    "--format=json(name,location,network,subnetwork,networkConfig,privateClusterConfig,ipAllocationPolicy,nodePools,autopilot,addonsConfig)"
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
WORLD_IPV6_RANGE = "::/0"
WORLD_SOURCE_RANGES = (WORLD_IPV4_RANGE, WORLD_IPV6_RANGE)
# The `version` that `ipaddress` gives an IPv4 address.
IPV4_VERSION = 4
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
        if declared_scope.args_missing:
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
    clusters: list, project_id: str, ranges: dict | None = None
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
    report arrives.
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


def read_subnet_usage(
    projects: list[str], instance_cache: dict | None = None, cluster_cache: dict | None = None
) -> dict:
    """First subnet-ip-exhaustion pass: what every project in scope draws from any subnet.

    Clusters, VMs, internal addresses and forwarding rules are read in every
    project and keyed by the subnet's owning project, so a Shared VPC host
    subnet counts the nodes, Pods and load balancers of its service projects.
    Returns the merged Pod-range reports, the unique primary-range addresses
    per subnet, the projects whose reads named an address in each subnet, and
    the limitations of each project's failed or partial reads, keyed by project,
    and the projects whose clusters read failed or was partial. A caller that
    passes `instance_cache` gets each project's `instances list` result in it,
    and one that passes `cluster_cache` its `clusters list` result, so the
    project checks do not list either again.
    """
    pod_ranges: dict[tuple[str, str, str, str], dict] = {}
    used_ips: dict[tuple[str, str, str], set[str]] = {}
    readers: dict[tuple[str, str, str], set[str]] = {}
    limitations: dict[str, list[str]] = {}
    autopilot_networks: dict[str, set[str]] = {}
    clusters_unread: set[str] = set()
    for project_id in projects:
        cmds = subnet_commands(project_id)
        own = limitations.setdefault(project_id, [])
        warnings: list[str] = []
        clusters, error = run_gcloud_json(cmds["clusters"], warnings=warnings)
        if cluster_cache is not None:
            cluster_cache[project_id] = (clusters, error, incomplete_listing(warnings))
        if clusters == API_DISABLED:
            clusters = []
        elif error is not None or not isinstance(clusters, list):
            own.append(
                _limitation("Pod ranges", cmds["clusters"], error) + "; Pod ranges of its clusters were not measured"
            )
            clusters = []
            clusters_unread.add(project_id)
        partial = incomplete_listing(warnings)
        if partial:
            clusters_unread.add(project_id)
            own.append(_partial_limitation("Pod ranges", cmds["clusters"], partial))
        pod_range_utilization(clusters, project_id, pod_ranges)
        for cluster in clusters:
            if isinstance(cluster, dict) and (cluster.get("autopilot") or {}).get("enabled"):
                network = (cluster.get("networkConfig") or {}).get("network") or cluster.get("network", "")
                autopilot_networks.setdefault(_network_key(network, project_id), set()).add(
                    f"{project_id}/{cluster.get('location', '')}/{cluster.get('name', '')}"
                )

        primary_reads = {}
        for role, read in (("instances", "VM NICs"), ("addresses", "internal addresses"),
                           ("forwarding_rules", "forwarding rules")):
            warnings = []
            items, error = run_gcloud_json(cmds[role], warnings=warnings)
            if role == "instances" and instance_cache is not None:
                instance_cache[project_id] = (items, error)
            if items == API_DISABLED:
                items = []
            elif error is not None or not isinstance(items, list):
                own.append(
                    _limitation(read, cmds[role], error) + "; primary-range use is counted without them"
                )
                items = []
            partial = incomplete_listing(warnings)
            if partial:
                # The part that was not read can hold addresses in a
                # measured subnet.
                own.append(
                    _partial_limitation(read, cmds[role], partial) + "; primary-range use can be undercounted"
                )
            primary_reads[role] = items
        for key, ips in primary_ips_by_subnet(project_id, primary_reads["instances"], primary_reads["addresses"],
                                              primary_reads["forwarding_rules"]).items():
            used_ips.setdefault(key, set()).update(ips)
            readers.setdefault(key, set()).add(project_id)
    return {
        "pod_ranges": pod_ranges,
        "used_ips": used_ips,
        "readers": readers,
        "limitations": limitations,
        # Network key to the Autopilot clusters on it, from the clusters reads
        # that passed. The firewall check marks an untargeted rule on such a
        # network undecided, because the audit cannot see Autopilot nodes.
        "autopilot_networks": autopilot_networks,
        # The projects whose clusters read failed or was partial. Their
        # Autopilot clusters are not known.
        "clusters_unread": sorted(clusters_unread),
    }


def subnet_entry(target: str, region: str, project_id: str, command: str, limitations: list[str]) -> dict:
    """A `<project>/<region>/<subnet>` scope entry.

    It declares nothing inapplicable: `AuditSpec.scopes` already says a subnet
    target owes `subnet-ip-exhaustion` alone, so a row per subnet per
    project-level check would restate the target shape on every run.
    """
    entry = {
        "name": target,
        "location": region,
        "project": project_id,
        "checks_run": [{"check": SUBNET_CHECK_SLUG, "command": command}],
    }
    if limitations:
        entry["limitations"] = LIMITATION_JOINER.join(limitations)
    return entry


def audit_subnet_capacity(projects: list[str], usage: dict, skipped_targets: list,
                          active_targets: list) -> list[dict]:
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
    """
    limitations = usage["limitations"]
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
    for project_id in projects:
        cmds = subnet_commands(project_id)
        warnings: list[str] = []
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
            evaluated.add(key)
            counted += 1
            active_targets.append(subnet_entry(target, region, project_id, scope_command,
                                               [*listing_notes, *limitations.get(project_id, []),
                                                *unreadable_notes(key)]))

            capacity = network.num_addresses
            used = (addresses_in_range(usage["used_ips"].get(key, set()), network)
                    + GCP_RESERVED_PRIMARY_ADDRESSES)
            available = max(capacity - used, 0) / capacity
            if available < AVAILABLE_FRACTION_FLOOR:
                # The subnet's own listing, then the primary reads of
                # every project that named an address in it.
                sources = [project_id, *sorted(usage["readers"].get(key, set()) - {project_id})]
                primary_command = command_text(cmds["subnets"], *(
                    subnet_commands(p)[role] for p in sources
                    for role in ("instances", "addresses", "forwarding_rules")))
                findings.append(primary_finding(target, name, region, cidr, used, capacity, available,
                                                primary_command))

            cidrs = {
                secondary.get("rangeName", ""): secondary.get("ipCidrRange", "")
                for secondary in subnet.get("secondaryIpRanges") or [] if isinstance(secondary, dict)
            }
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
            f"{owner} is outside this run's scope" if owner not in projects
            else f"the subnet listing of {owner} did not name it among the subnets this sweep counts"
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
    for project_id in projects:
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
                    available: float, command: str) -> dict:
    """A subnet-ip-exhaustion finding on a subnet's primary range."""
    pct = percent_available(available)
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
                f"primary range {cidr}: at least {used} of {capacity} addresses in use ({pct}% available); "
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
    every gateway on it that is AUTO_ONLY with no auto-allocated IP or has a VM
    at `NAT_PORT_RATIO_FLOOR` of its port ceiling.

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
            if entry is not None and not entry.get("autoAllocatedNatIps"):
                problems.append(f"{nat_name}: {NAT_AUTO_ONLY} with no auto-allocated external IP")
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
    DENY blocks, which may be some of the allow's ranges and not all."""
    sources = _source_networks(deny)
    return [
        probe for probe in _health_check_networks(allow)
        if any(probe.version == source.version and probe.subnet_of(source) for source in sources)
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
    wins a tie), with no destination ranges, covering every TCP port the allow
    opens. These are the cheap tests. Which probe ranges it blocks
    (`_blocked_probes`) and which instances it reaches are decided after, in
    `health_check_shadowed`: a DENY with a narrower target still blocks the
    instances that carry both.

    A DENY with destination ranges is skipped: GKE 1.35.1+ writes
    `k8s-fw-<hash>-deny` rules from 0.0.0.0/0 aimed at one load balancer's IP,
    which block no probe to another backend."""
    if not deny.get("denied") or deny.get("disabled"):
        return False
    if (deny.get("direction") or INGRESS).upper() != INGRESS or deny.get("destinationRanges"):
        return False
    if _network_key(deny.get("network", ""), project) != _network_key(allow.get("network", ""), project):
        return False
    if deny.get("priority", DEFAULT_FIREWALL_PRIORITY) > allow.get("priority", DEFAULT_FIREWALL_PRIORITY):
        return False
    return _ranges_cover(_tcp_port_ranges(deny.get("denied") or []), _tcp_port_ranges(allow.get("allowed") or []))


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
    to the audit identity that both rules' targets hold: one hit per DENY,
    naming the allows it shadows and the probe ranges it blocks, because the
    DENY is what a reader goes and changes. A DENY that
    shadows only allows reaching no visible instance is undecided when an
    instance the audit cannot see can get the allow, as in §2.6: a
    target-scoped allow whose target no visible instance carries, or an allow
    with no target on a network that holds an Autopilot cluster."""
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
        unsure: list[str] = []
        for allow in shadowed:
            in_target = [
                inst for inst in instances or []
                if isinstance(inst, dict)
                and inst.get("status", INSTANCE_RUNNING) in LIVE_INSTANCE_STATUSES
                and _in_target(allow, inst, project)
                and _in_target(deny, inst, project)
            ]
            live = [
                inst for inst in in_target
                if not _admitted_first(deny, allow, firewalls, project, inst, blocked_by[id(allow)])
            ]
            if in_target and not live:
                # Every live instance both rules reach is admitted first by
                # another allow that matches it: the DENY blocks none of them.
                continue
            for inst in live:
                origin = inst.get(ORIGIN_PROJECT_KEY, project)
                name = str(inst.get("name", ""))
                key = inst.get("selfLink") or f"{origin}/{inst.get('zone', '')}/{name}"
                label = name if origin == project else f"{name} ({origin})"
                affected.setdefault(key, (label, origin, _last_segment(str(inst.get("zone", "")))))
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
        instance_names = sorted(
            label if label_count[label] == 1 else f"{label} in {zone}" for label, _, zone in affected.values()
        )
        extra_instances = len(instance_names) - MAX_NAMED_EXPOSED_INSTANCES
        allow_ports = [r for allow in reaching for r in _tcp_port_ranges(allow.get("allowed") or [])]
        blocked_ranges = sorted(still_blocked)
        hits.append({
            "object": f"FirewallRule/{deny.get('name', '')}",
            "excerpt": (
                f"DENY at priority {deny.get('priority', DEFAULT_FIREWALL_PRIORITY)} from "
                f"{', '.join(deny.get('sourceRanges') or [WORLD_IPV4_RANGE])} blocks the health-check "
                f"probes from {', '.join(blocked_ranges)} that allow rule(s) {', '.join(names[:MAX_NAMED_SHADOWED_ALLOWS])}"
                + (f", +{extra_allows} more" if extra_allows > 0 else "")
                + f" admit on tcp:{_port_phrase(allow_ports)}; {_target_scope_phrase(deny)}; "
                f"{len(instance_names)} instance(s) visible to the audit identity are in both rules' targets: "
                f"{', '.join(instance_names[:MAX_NAMED_EXPOSED_INSTANCES])}"
                + (f", +{extra_instances} more" if extra_instances > 0 else "")
                + f"; {HC_SHADOW_BLIND_SPOT}"
            ),
            "projects": sorted({origin for _, origin, _ in affected.values()}),
        })
    return hits, sorted(undecided)


def hc_shadow_limitation(undecided: list[str]) -> str:
    """The project target's limitations sentence for undecided DENY rules, or ""."""
    if not undecided:
        return ""
    return UNDECIDED_HC_SHADOW_LIMITATION.format(count=len(undecided), names=", ".join(undecided))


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
        elif region:
            keys.add((project, region, raw.strip()))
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
    base_tags = _extract_string_items(cluster.get("tags")) | _extract_string_items(cluster.get("targetTags"))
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


def _tag_matches_cluster(tag: str, cluster_name: str, cluster_tags: set[str]) -> bool:
    """Whether a firewall target tag covers `cluster`'s nodes: an explicit tag on
    the node pool, GKE's auto-generated `gke-<cluster>-<hash>-node` /
    `gke-<cluster>-node` node tag shape (which GKE applies to every node VM
    even when the pool also lists custom network tags), or a generic `gke-node`
    tag when the pool listing carries no explicit custom tags."""
    if tag in cluster_tags:
        return True
    lowered_name = cluster_name.lower()
    if lowered_name:
        prefix = f"{GKE_NODE_TAG_PREFIX}{lowered_name}"
        if tag == prefix:
            return True
        if tag.startswith(f"{prefix}-") and GKE_AUTO_NODE_TAG_SUFFIX_RE.match(tag[len(prefix) + 1 :]):
            return True
    if cluster_tags:
        return False
    return tag in GKE_GENERIC_NODE_TAGS


def _ingress_destinations_cover_nodes(rule: dict) -> bool:
    """Whether an INGRESS rule's `destinationRanges` can apply to cluster nodes.
    An omitted `destinationRanges` applies to every destination on the VPC; a
    `/32` or `/128` range (such as GKE 1.35.1+'s `k8s-fw-<hash>-deny` rules aimed
    at a single external LoadBalancer IP) targets one VIP rather than the node
    fleet."""
    ranges = rule.get("destinationRanges") or []
    if not ranges:
        return True
    for value in ranges:
        try:
            net = ipaddress.ip_network(str(value), strict=False)
        except ValueError:
            continue
        if net.version == IPV4_VERSION and net.num_addresses > 1:
            return True
    return False


def _rule_covers_cluster_nodes(rule: dict, cluster: dict, cluster_tags: set[str], cluster_sas: set[str]) -> bool:
    """Whether `rule` applies to a node pool with `(cluster_tags, cluster_sas)`
    by target tags, target service accounts, and (for INGRESS) destination ranges."""
    direction = (rule.get("direction") or INGRESS).upper()
    if direction == INGRESS and not _ingress_destinations_cover_nodes(rule):
        return False
    rule_tags = _extract_string_items(rule.get("targetTags"))
    rule_sas = _extract_string_items(rule.get("targetServiceAccounts"))
    if not rule_tags and not rule_sas:
        return True
    cluster_name = str(cluster.get("name", ""))
    if rule_tags and any(_tag_matches_cluster(t, cluster_name, cluster_tags) for t in rule_tags):
        return True
    if rule_sas and bool(rule_sas & cluster_sas):
        return True
    return False


def _rule_covered_pool_indices(
    rule: dict,
    cluster: dict,
    pool_targets: list[tuple[set[str], set[str]]],
) -> set[int]:
    """Indices of `pool_targets` on `cluster` that `rule` covers."""
    return {
        idx
        for idx, (pool_tags, pool_sas) in enumerate(pool_targets)
        if _rule_covers_cluster_nodes(rule, cluster, pool_tags, pool_sas)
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


def _rules_open_any_health_check_port_across_targets(
    rules: list[dict],
    targets: list[ipaddress.IPv4Network],
    port_ranges: list[tuple[int, int]],
) -> bool:
    """Whether `rules` together open at least one TCP port in `port_ranges`
    across every address in `targets`."""
    if not targets or not port_ranges or not rules:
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
            if _rules_cover_source_targets(covering_rules, targets):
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
) -> list[dict]:
    """SOP 2.9: one `Cluster/<location>/<name>` hit per cluster on a closed or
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
            if (pools := _rule_covered_pool_indices(rule, cluster, pool_targets))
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
                            higher_allows = [
                                a for a, allow_pools in ingress_allows
                                if pool_idx in allow_pools
                                and a.get("priority", DEFAULT_FIREWALL_PRIORITY) < deny_prio
                                and _block_covers_tcp_port(a.get("allowed") or [], port)
                            ]
                            if not _rules_cover_source_targets(higher_allows, denied_slices):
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
                            and _rules_open_any_health_check_port_across_targets(
                                explicit_hc_allows, denied_slices, denied_hc_ranges
                            )
                        )
                        covers_deny = _rules_cover_source_targets_and_ports(
                            higher_allows, denied_slices, denied_hc_ranges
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
) -> None:
    """Measure again the §2.6 and §2.8 rules of each collected project target
    against the instances of every project, not its own only. A Shared VPC host holds the
    firewall rules, and its service projects hold the VMs.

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
            if fleet_dd_gap or dd_unattributed_lim:
                base_lims = list((dd_reads or {}).get("limitations") or [])
                if not base_lims and entry.get("limitations"):
                    base_lims = [entry["limitations"]]
                merged = [text for text in [*base_lims, dd_unattributed_lim, fleet_dd_gap] if text]
                if merged:
                    entry["limitations"] = LIMITATION_JOINER.join(merged)
            continue
        reads = FIREWALL_READS[project]
        hits, undecided = world_open_ingress(
            reads["firewalls"], fleet_instances, project, fleet_forwarding_rules, autopilot_networks, clusters_unread
        )
        hc_hits, hc_undecided = health_check_shadowed(
            reads["firewalls"], fleet_instances, project, autopilot_networks, clusters_unread
        )
        entry["candidates"] = [
            c for c in entry["candidates"] if c["check"] not in (FIREWALL_CHECK_SLUG, HC_SHADOW_CHECK_SLUG)
        ] + [emit(FIREWALL_CHECK_SLUG, hit, firewall_command(project, hit)) for hit in hits] + [
            emit(HC_SHADOW_CHECK_SLUG, hit, firewall_command(project, hit)) for hit in hc_hits
        ]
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
            dd_unattributed_lim, fleet_gap, fleet_fwd_gap, fleet_dd_gap,
        ]
        limitations = [text for text in limitations if text]
        if limitations:
            entry["limitations"] = LIMITATION_JOINER.join(limitations)
        else:
            entry.pop("limitations", None)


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
    `adopt_collector_evidence` publishes a command that reproduces it."""
    return {
        "check": slug,
        "namespace": "",
        "object": hit["object"],
        "severity": SEVERITY[slug],
        "excerpt": hit["excerpt"],
        "impact": IMPACT[slug],
        "command": command,
    }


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
    }


def router_commands(project: str, router: str, region: str, nat: str | None = None) -> list[str]:
    """A router's `get-status`, or one gateway's `get-nat-mapping-info`."""
    tail = [f"--region={region}", f"{PROJECT_FLAG}={project}", JSON_FORMAT]
    if nat is None:
        return [GCLOUD, "compute", "routers", "get-status", router, *tail]
    return [GCLOUD, "compute", "routers", "get-nat-mapping-info", router, f"--nat-name={nat}", *tail]


def collect_project_target(
    project: str, instance_cache: dict | None = None, cluster_cache: dict | None = None
) -> dict | None:
    """The `project/<project>` entry for the seven project-level checks, or None
    for a project whose own Compute Engine API is off.

    A failed read costs only the checks that use it. Each such check goes in
    `checks_unevaluated` with a `limitations` sentence, and the other checks
    keep their verdicts. The target is `gate-failed` only when no check has a
    read that passed. `instance_cache` holds the `instances list` result that
    the subnet sweep already read for this project, so the run reads it once;
    `cluster_cache` holds its `clusters list` result the same way.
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

    def cached_instances() -> list:
        cached = (instance_cache or {}).get(project)
        if cached is None:
            return gated(cmds["instances"], FIREWALL_CHECK_SLUG)
        items, error = cached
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

    clusters_data: dict = {}

    def dns_cache() -> None:
        cmd = subnet_commands(project)["clusters"]
        cached = (cluster_cache or {}).get(project)
        if cached is None:
            warnings: list[str] = []
            clusters, error = run_gcloud_json(cmd, warnings=warnings)
            cached = (clusters, error, incomplete_listing(warnings))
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
            # After firewall() and dns_cache(), whose reads they reuse, in SOP order (2.8, 2.9).
            (HC_SHADOW_CHECK_SLUG, hc_shadow),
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


def subnet_targets(projects: list[str], usage: dict | None = None) -> list[dict]:
    """The subnet sweep's entries, skipped rows and findings as manifest
    targets: each evaluated subnet `collected` with its findings as candidates,
    each skipped row `gate-failed` with its reason as the error."""
    skipped: list[dict] = []
    active: list[dict] = []
    usage = usage if usage is not None else read_subnet_usage(projects)
    findings = audit_subnet_capacity(projects, usage, skipped, active)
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
    # The subnet sweep's reads come first: the firewall check uses its clusters
    # read to find the networks that hold an Autopilot cluster.
    instance_cache: dict = {}
    cluster_cache: dict = {}
    usage = (
        read_subnet_usage(projects, instance_cache, cluster_cache)
        if check in (CHECK_ALL, SUBNET_CHECK_SLUG)
        else None
    )
    if check in (CHECK_ALL, PROJECT_CHECKS_CHOICE):
        for project in projects:
            entry = collect_project_target(project, instance_cache, cluster_cache)
            if entry is None:
                api_off.append(project)
            else:
                entries.append(entry)
        apply_fleet_firewall_reads(
            entries, projects, api_off, (usage or {}).get("autopilot_networks"), (usage or {}).get("clusters_unread")
        )
    if check in (CHECK_ALL, SUBNET_CHECK_SLUG):
        entries.extend(subnet_targets(projects, usage))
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
    declared_scope.set(args.scope_projects, args.scope_unread, args.scope_exclude_clusters)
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
