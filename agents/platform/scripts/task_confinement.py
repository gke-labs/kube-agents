#!/usr/bin/env python3
"""Confine a profile worker's kubectl and gcloud to its task's target (#3889).

A profile worker's tools are the credential-proxy shim, so every credentialed
call it makes arrives at the shared broker as an argv. The dispatcher's
``proxyToken`` (a credential-proxy task credential, task_credential.py) names
the one cluster the task was admitted against, and this module holds each argv
to it before the broker runs anything:

  * **kubectl**: every ``--context``, every ``--kubeconfig`` (a context name by
    the time it arrives; the shim resolves the path in its own pod) and the
    request's ``kubeconfigContext`` must name the target. A call naming none of
    them is given the target's context; it never falls through to the host
    cluster the broker's own kubeconfig names. ``--cluster``, ``--server``,
    ``--user``, ``--insecure-skip-tls-verify`` and the other flags that
    redirect a credential or supply one are refused by name here, as well as by
    the session flag allowlist that runs first.
  * **gcloud**: ``--project`` must be the target project, and a call without
    one gets ``--project=<target>`` (never the broker's default project).
    ``--cluster``, ``--location``, ``--region`` and ``--zone``, where present,
    must be the target's. ``container clusters get-credentials`` must name the
    target cluster, location and project exactly, with no "run as given"
    fallback when the target can't be read. ``--impersonate-service-account``,
    ``--account`` and the other identity flags are refused, as are reads with
    no project scope (the PROJECTLESS lists below). A ``projects/<id>/...``
    resource name in any argument must name the target project.
  * **gcloud is an allowlist of its own.** command_policy's read list says
    what is read-only; GCLOUD_CONFINED_COMMANDS says, for each read this
    module understands, how the command names a project: by ``--project``
    alone, by a positional project id, by a metrics scope, by an Artifact
    Registry or Container Registry image path, by a required
    ``--scope=projects/<id>``, or by a required quota consumer
    ``--consumer=projects/<id>``. A read-list entry missing
    here is refused for a profile caller, so a command added to the read list
    later fails closed until someone says how it names a project.
  * **Local-only commands** (ruling (d), as narrowed to what command_policy
    admits): ``gcloud version``, ``--help`` on a command, ``kubectl version
    --client``, and the ``kubectl config`` reads ``get-contexts`` and
    ``current-context`` (``config view`` is refused: ``--flatten`` prints
    credentials). The policy is asked, not mirrored: a local-only-shaped
    command it refuses (``--help`` on a write such as ``kubectl apply``, or
    on a surface its help escape doesn't cover such as ``gcloud init``) is
    refused with its own rule and message. They run
    isolated, against no kubeconfig and with no get-credentials handling,
    with or without a target (``get-credentials <cluster> --help`` is an
    isolated help read). ``gcloud config``
    and ``gcloud auth`` are refused whole, with or without one: ``config
    list``, ``config get-value`` and ``auth list`` print the broker's own
    account and default project, and ``config set``/``unset``/
    ``configurations`` and every ``kubectl config`` write (``use-context``,
    ``set-context``, ...) change what a later bare command targets.
  * **One parse, one canonical argv.** Each argv is read once, with the
    CLI's flag arity, into the Confined structure the broker's executor
    runs from: command words, flags with their values, the target. A flag
    whose detached value starts with ``-``, or whose value starts with
    ``--``, is refused rather than guessed at, as is an unknown flag. The
    argv the broker runs is rebuilt from that parse: the command words
    first, then every flag as one ``--name=value`` token, then positionals.
    So a check downstream that matches contiguous words (get-credentials)
    or scans for a flag sees what this module saw, and the executor does
    not parse again.
  * **Injection is unconditional.** Every credentialed kubectl call carries
    ``--context=<target>`` and runs on the target's kubeconfig; every
    credentialed gcloud call carries ``--project=<target>``, and a GKE call
    ``--location`` (and a node-pool call ``--cluster``) for the target. So a
    stored default changed by some path this module missed (a gcloud property,
    a kubeconfig's ``current-context``) still can't redirect a call: an
    explicit flag beats both. The caller's own ``--context`` and
    ``--kubeconfig`` (each checked to name the target) are dropped from the
    argv; the one ``--context`` the broker runs is the injected one.
  * **A project target** (#6667, docs/designs/profile-reads-with-no-cluster.md
    rows 5 and 6): the credential names a project and no cluster. gcloud is
    held to the project in every form above, with no location or cluster
    pinned or injected; a describe, node-pool or server-config read must carry
    its own location flag (and a node-pool read its own ``--cluster``), since
    there is no target value to inject and a stored default is not used. No
    credentialed kubectl runs, ``get-credentials`` and a kubeconfig context
    are refused, and so are the two member lookups (the Shared VPC and Metrics
    Scope reads, which name other projects).
  * **No target** (no ``proxyToken``): local-only commands and nothing
    else, run against no kubeconfig at all. A report credential, which has
    no target either, is refused before this module runs (#5619).

This is a confinement layer over IAM, not a sandbox. What it cannot parse it
lists as a known limit rather than pretending to cover:

  * a resource named by project *number* (``projects/123456789``) is refused,
    not resolved, since the target is a project id;
  * a project, cluster or location named inside a free-text value (a
    ``--filter`` or ``--format`` expression such as
    ``resource.labels.project_id=other``) is not parsed;
  * resource forms that aren't ``projects/...`` paths, in commands this
    module admits as naming the project by flag alone (a ``logging read``
    filter, say); the forms it does parse are the allowlist's: a positional
    project id, a metrics scope, and ``LOCATION-docker.pkg.dev/PROJECT/...``
    and ``[REGION.]gcr.io/PROJECT/...`` image paths;
  * image references are held to the task's project, not a location;
  * a location flag must equal the target's location, with two exceptions
    by containment and one for ``global``: capacity advice may name a zonal cluster's region, and
    recommender results may name a zone of a regional cluster's region
    (``GCLOUD_REGION_OF_ZONE_COMMANDS``, ``GCLOUD_ZONE_OF_REGION_COMMANDS``).
    Containment applies only where both are of the public region or zone
    form. So every other read of a zone under a regional target (``--zone
    us-central1-a`` for a ``us-central1`` cluster) is refused, and so is
    every other read of a region under a zonal target, ``global`` included
    outside the fleet rollout reads below.
    A region positional (``compute regions describe``) must be the
    target's region, a ``zones/`` or ``regions/`` segment of a resource path
    is held as a location flag is, a ``locations/`` segment names the
    target's location, its region or ``global``, the fleet rollout reads
    (``GCLOUD_GLOBAL_LOCATION_COMMANDS``, whose resources are only global)
    may name ``--location=global`` (that flag alone), a capacity ``--location-policy`` names
    only zones of the target's region, ``--zones`` names one zone that
    ``--zone`` would be admitted for (#11024), and ``--regions`` is
    refused. A read with no location (an aggregated list) is not held to
    the target's location; the project and the broker identity's IAM bound
    it;
  * what a permitted read returns is bounded by the broker identity's IAM, as
    it always was; this narrows which project and cluster a profile names, and
    the IAM grant is still the outer bound;
  * one read is narrowed below the cluster: ``kubectl logs`` in the profile
    namespace or the platform namespace is refused (check_log_namespaces), as
    a ``logging read`` leaves those container logs out
    (cluster_metadata_scope.without_namespace_logs).

``storage`` is refused outright for the same reason ``projects list`` is: a
bucket name is global, so a ``gs://`` path names no project to hold it to.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import command_policy
from credential_proxy_client import (
    _GKE_CONTEXT_COMPONENT,
    CONTEXT_FLAG,
    END_OF_FLAGS,
    KUBECONFIG_FLAG,
    ClusterTarget,
    parse_gke_context,
)

# The refusal rule id the broker reports for a confinement refusal. A
# local-only-shaped command the read-only policy refuses (_is_local_only)
# carries the policy's rule instead, and the broker answers it with the
# credential denylist's rule when one matches.
RULE_TASK_TARGET = "caller.task-target"
# A profile task's log read leaves out the container logs of the profile
# namespace and of the platform namespace (check_log_namespaces here, and
# cluster_metadata_scope.without_namespace_logs for a `logging read`).
RULE_PROFILE_LOG_READ = "caller.profile-log-read"
KUBECTL_LOGS_VERB = "logs"
KUBECTL_NAMESPACE_FLAG = "--namespace"
KUBECTL_ALL_NAMESPACES_FLAG = "--all-namespaces"
# The namespace kubectl reads when a call names none. A confined call runs on
# the managed kubeconfig of its target, which `gcloud` writes with no default
# namespace. The broker's base kubeconfig has one (the platform namespace); a
# confined call never runs on it.
KUBECTL_DEFAULT_NAMESPACE = "default"
LOG_NAMESPACES_UNKNOWN = (
    "a profile task's kubectl logs leaves out the profile namespace and the platform namespace, "
    "and the broker can't name those namespaces on this install"
)
LOG_ALL_NAMESPACES_REFUSED = (
    f"{KUBECTL_ALL_NAMESPACES_FLAG} is refused on kubectl logs for a profile task: name one namespace"
)
LOG_NAMESPACE_REFUSED = (
    "kubectl logs in the profile namespace or the platform namespace is refused for a profile task"
)

# kubectl flags that redirect the credential (to another server or cluster
# entry) or supply one. All are already outside the session flag allowlist,
# which runs first; they are refused here by name as well so the confinement
# does not rest on an allowlist edit someone makes for another reason.
KUBECTL_REDIRECT_FLAGS = frozenset({
    "--cluster", "--server", "-s", "--user", "--insecure-skip-tls-verify",
    "--token", "--username", "--password", "--client-certificate", "--client-key",
    "--certificate-authority", "--tls-server-name", "--proxy-url", "--kuberc",
    "--as", "--as-group", "--as-uid", "--as-user-extra",
})

# kubectl reads that touch no cluster: --help on a command and the client's
# own version (`kubectl version` without --client asks the API server). No
# local verbs: `kubectl help` and `kubectl options` are outside
# command_policy's read list, so the broker would refuse them anyway.
KUBECTL_HELP_FLAGS = frozenset({"--help", "-h"})
# The `kubectl config` verbs that only read the kubeconfig and that
# command_policy.KUBECTL_READ_VERBS admits. `config view` is not one
# (`--flatten` prints the credentials), nor are get-clusters and get-users.
# Every other verb (use-context, set-context, set-cluster, set-credentials,
# set, unset, delete-*, rename-context, and whatever a later kubectl adds)
# writes the kubeconfig, and so changes what a later command naming no
# context reaches: refused.
KUBECTL_CONFIG_READ_VERBS = frozenset({"get-contexts", "current-context"})

# gcloud flags that choose the identity a call runs as. command_policy refuses
# them too (_IMPERSONATION_FLAGS, _GCLOUD_IDENTITY_FLAGS); here a profile
# caller has no expected value for any of them, so any presence is refused.
GCLOUD_IDENTITY_FLAGS = frozenset({
    "--impersonate-service-account", "--account", "--configuration",
    "--access-token-file", "--credential-file-override",
    "--authorization-token-file", "--authority-selector",
    # Reads its flags from a file on the broker, where --project or an
    # identity flag would be out of sight.
    "--flags-file",
})

# Scopes above a project. A read naming one has no project to hold to the
# target, so it is refused rather than given --project.
GCLOUD_ORG_SCOPE_FLAGS = frozenset({"--organization", "--folder", "--billing-account"})
# A quota consumer selector: projects/<id>, folders/<id> or organizations/<id>.
GCLOUD_QUOTA_CONSUMER_FLAG = "--consumer"
# A consumer that names one project: `projects/` and a segment with no further
# path. This module's own pattern, not the read-only policy's, so widening the
# policy's consumer pattern for the shell does not widen a profile task.
_PROJECT_CONSUMER = re.compile(r"\Aprojects/[^/]+\Z")
# The API whose quotas a quota read returns.
GCLOUD_QUOTA_SERVICE_FLAG = "--service"
# The services a profile task's quota read may name. command_policy holds every
# caller to QUOTA_LIST_ALLOWED_SERVICES as well; this list is the profile's own,
# so a service added there for the shell reaches no profile task until it is
# added here too, and the hold stands with the read-only policy stage off.
GCLOUD_PROFILE_QUOTA_SERVICES = frozenset({"compute.googleapis.com"})

# The location and cluster flags a gcloud read may carry. Each value must be
# the target's.
GCLOUD_LOCATION_FLAGS = frozenset({"--location", "--region", "--zone", "-z"})
# Flags naming several locations at once. A cluster task names one location,
# so these are refused for it, except a --zones naming one zone that --zone
# would be admitted for (_single_zone_admitted): some reads, such as
# `machine-types list`, take no --zone.
GCLOUD_PLURAL_LOCATION_FLAGS = frozenset({"--zones", "--regions"})
GCLOUD_SINGLE_ZONE_FLAG = "--zones"
# Reads whose positional is a region: for a cluster task it must be the
# region of the target's location.
GCLOUD_REGION_POSITIONAL_COMMANDS = frozenset({("compute", "regions", "describe")})
# Reads a cluster task may make one level out from its location, by
# containment. Capacity advice is per region, so a zonal cluster's task may
# name its zone's region. Recommender results are per zone, so a regional
# cluster's task may name a zone of its region. Every other read holds each
# location flag to the target's location exactly, except the fleet rollout
# reads' `--location=global` (GCLOUD_GLOBAL_LOCATION_COMMANDS).
GCLOUD_REGION_OF_ZONE_COMMANDS = frozenset({
    ("beta", "compute", "advice", "calendar-mode"),
    ("beta", "compute", "advice", "capacity"),
    ("beta", "compute", "advice", "capacity-history"),
})
GCLOUD_ZONE_OF_REGION_COMMANDS = frozenset({("recommender", "recommendations", "list")})
# A Compute Engine region (`us-central1`) and zone (`us-central1-a`). A
# location of any other form is held to exact equality, never contained.
# A zone or region segment of a resource path: a self-link
# (`.../zones/us-east1-b/instances/vm`) or a relative name.
_EMBEDDED_LOCATION = re.compile(r"(?:^|/)(?:zones|regions)/([^/\s,;'\"()\]]+)")
# A `locations/` segment of a resource path. It names the target's location,
# the target's region, or `global` (a metrics scope's name is
# `locations/global/...`); any other value, the all-locations wildcard
# included, is refused.
_EMBEDDED_LOCATIONS_SEGMENT = re.compile(r"(?:^|[^A-Za-z0-9_-])locations/([^/\s,;'\"()\]]+)")
_GLOBAL_LOCATION = "global"
GCLOUD_GLOBAL_LOCATION_FLAG = "--location"
# The confined reads whose resources are only global: a cluster task may name
# `--location=global` for these and for no other read (#10941). The project
# is still held to the task's own.
GCLOUD_GLOBAL_LOCATION_COMMANDS = frozenset({
    ("container", "fleet", "rollouts", "list"),
    ("container", "fleet", "rolloutsequences", "describe"),
    ("container", "fleet", "rolloutsequences", "list"),
})
# Capacity advice's zone policy, `ZONE=ALLOW|DENY,...`.
GCLOUD_LOCATION_POLICY_FLAG = "--location-policy"
_REGION_FORM = re.compile(r"\A[a-z]+-[a-z]+[0-9]+\Z")
_ZONE_FORM = re.compile(r"\A([a-z]+-[a-z]+[0-9]+)-[a-z]\Z")
GCLOUD_CLUSTER_FLAG = "--cluster"
GCLOUD_PROJECT_FLAG = "--project"
GCLOUD_BILLING_PROJECT_FLAG = "--billing-project"
GCLOUD_SCOPE_FLAG = "--scope"
# The flags a refusal for naming another project, location, cluster or scope
# carries as ConfinementRefusal.flag: the broker's confinement counter's flag
# label takes only these (#11217), so it stays a closed set with no value in it.
CONFINEMENT_FLAGS = frozenset({
    GCLOUD_PROJECT_FLAG, GCLOUD_BILLING_PROJECT_FLAG, GCLOUD_CLUSTER_FLAG, GCLOUD_SCOPE_FLAG,
    *GCLOUD_LOCATION_FLAGS, *GCLOUD_PLURAL_LOCATION_FLAGS,
})

# Ruling (c): reads with no project scope. A surface here is refused whole,
# for the explicit message; GCLOUD_CONFINED_COMMANDS refuses them anyway.
# `auth` and `config` are refused earlier still (GCLOUD_BROKER_STATE_SURFACES),
# with or without a target.
GCLOUD_PROJECTLESS_SURFACES = frozenset({
    "organizations",           # the org itself
    "resource-manager",        # folders, org policies, tags above a project
    "billing",                 # billing accounts are not project resources
    "access-context-manager",  # org-level access policies
    "scc",                     # Security Command Center is org- or folder-scoped
    "identity",                # Cloud Identity groups: the customer's directory
    "domains",
    "storage",                 # bucket names are global; gs:// names no project
    "auth",                    # print-access-token and friends: the broker's credential
    "config",                  # the broker's own configuration
    "info",                    # the broker's account, config and paths
    "components",
    "init",
    "meta",
})
# Ruling (c), command by command, within surfaces that are otherwise
# project-scoped.
GCLOUD_PROJECTLESS_COMMANDS = frozenset({
    ("projects", "list"),
    ("projects", "search"),
})

# gcloud commands that touch nothing remote (ruling (d)), as far as
# command_policy admits them: `gcloud help` and `gcloud topic` are outside its
# read list.
GCLOUD_LOCAL_WORDS = frozenset({"version"})
# `gcloud config` and `gcloud auth` are refused whole for a profile caller:
# the reads print the broker's own account and default project, and the
# writes change what a later bare command targets.
GCLOUD_BROKER_STATE_SURFACES = frozenset({"config", "auth"})
# The `gcloud config` verbs that only read. Every other one (set, unset,
# configurations activate/create/delete, ...) writes the configuration a later
# bare command reads its project, account, region, zone or cluster from:
# refused, with or without a target.
GCLOUD_CONFIG_READ_VERBS = frozenset({"get", "get-value", "list"})
# The GKE groups whose commands take --location, and the one that takes
# --cluster; injected for the target when absent (see _confine_gcloud).
GCLOUD_CONTAINER_LOCATED_GROUPS = frozenset({"clusters", "node-pools", "operations"})
GCLOUD_CONTAINER_CLUSTER_GROUPS = frozenset({"node-pools"})
# A project target (#6667) pins no location, so the broker has no value to put
# where a GKE call leaves one to a stored gcloud default: each of these must
# carry its own location flag, and a node-pool call its own --cluster
# (docs/designs/profile-reads-with-no-cluster.md row 5). `clusters list` and
# `operations list` run with none and return every location.
GCLOUD_PROJECT_TASK_NEEDS_LOCATION = frozenset({
    ("container", "clusters", "describe"),
    ("container", "node-pools", "describe"),
    ("container", "node-pools", "list"),
    ("container", "get-server-config"),
})
# The two member lookups name other projects in their answer, and the scope
# role makes them outside each task, so a project target doesn't get them
# (row 6). A cluster target keeps them for its own project.
GCLOUD_PROJECT_TASK_REFUSED_COMMANDS = frozenset({
    ("compute", "shared-vpc", "list-associated-resources"),
    ("beta", "monitoring", "metrics-scopes", "describe"),
})
# --help short-circuits to a synopsis before the command acts (measured;
# command_policy relies on the same). --version is not here: command_policy
# refuses a bare `gcloud --version`, and beside a command nothing measured
# says gcloud stops before acting, so there it is confined like any flag.
GCLOUD_LOCAL_FLAGS = frozenset({"--help", "-h"})
# Single-dash gcloud flags, spelt long in the canonical argv.
GCLOUD_LONG_NAMES = {"-h": "--help", "-z": "--zone", "-q": "--quiet"}
# The values a boolean flag written `--flag=value` counts as set by. Another
# value (`--help=false`) does not set the flag. A gcloud command is local when
# a help flag has one of these values. For kubectl the last value of the help
# flag decides (_kubectl_asks_for_help), because kubectl takes the last value
# of a flag that is given more than once.
TRUE_VALUES = (None, "true")

# How a confined gcloud read names a project, for GCLOUD_CONFINED_COMMANDS.
NAMES_BY_FLAG = "flag"            # --project only (checked or injected); positionals are in-project names
NAMES_BY_POSITIONAL = "positional"  # every positional is the project id (or projects/<id>)
NAMES_BY_METRICS_SCOPE = "metrics-scope"  # <id> or locations/<loc>/metricsScopes/<id>
NAMES_BY_IMAGE = "image"          # <loc>-docker.pkg.dev/<project>/... or [<region>.]gcr.io/<project>/...
NAMES_BY_SCOPE = "scope"          # --scope=projects/<id>, required
# --consumer=projects/<id>, exactly one: the read's parent is
# <consumer>/services/<service>, so the consumer, not the --project injected
# below, names the project whose quotas come back. Its --service is held to
# GCLOUD_PROFILE_QUOTA_SERVICES.
NAMES_BY_CONSUMER = "consumer"
NAMES_A_CLUSTER = "cluster"       # container clusters: the positional is the cluster (see below)

# The gcloud reads a profile caller may run, each with how it names a project.
# Keyed like command_policy.GCLOUD_READ_COMMANDS (release track included), and
# a subset of it: a read the list admits and this table doesn't is refused,
# so adding a read to command_policy never widens a profile until it is
# classified here. Left out on purpose: `projects list`, `billing budgets
# list`, `info`, and `config`/`auth` (project-less, or the broker's own
# state).
GCLOUD_CONFINED_COMMANDS: dict[tuple[str, ...], str] = {
    ("alpha", "monitoring", "policies", "describe"): NAMES_BY_FLAG,
    ("alpha", "monitoring", "policies", "list"): NAMES_BY_FLAG,
    # The per-family CPU quota limits `compute regions describe` lists no
    # metric for (N4, C4 and the other newer families), which the stockout
    # investigation reads. Limits for every region of the consumer project:
    # the command has no location flag to hold to the target's.
    ("alpha", "services", "quota", "list"): NAMES_BY_CONSUMER,
    ("artifacts", "docker", "images", "describe"): NAMES_BY_IMAGE,
    ("artifacts", "repositories", "describe"): NAMES_BY_FLAG,
    ("artifacts", "repositories", "list"): NAMES_BY_FLAG,
    ("asset", "search-all-resources"): NAMES_BY_SCOPE,
    ("beta", "compute", "advice", "calendar-mode"): NAMES_BY_FLAG,
    ("beta", "compute", "advice", "capacity"): NAMES_BY_FLAG,
    ("beta", "compute", "advice", "capacity-history"): NAMES_BY_FLAG,
    ("beta", "monitoring", "metrics-scopes", "describe"): NAMES_BY_METRICS_SCOPE,
    ("beta", "monitoring", "policies", "describe"): NAMES_BY_FLAG,
    ("beta", "monitoring", "policies", "list"): NAMES_BY_FLAG,
    **{("compute", *verb): NAMES_BY_FLAG for verb in (
        ("addresses", "describe"), ("addresses", "list"), ("backend-services", "list"),
        ("disks", "describe"), ("disks", "list"), ("firewall-rules", "describe"), ("firewall-rules", "list"),
        ("forwarding-rules", "describe"), ("forwarding-rules", "list"),
        ("instance-groups", "managed", "describe"), ("instance-groups", "managed", "list"),
        ("instances", "describe"), ("instances", "get-serial-port-output"), ("instances", "list"),
        ("machine-types", "list"), ("networks", "describe"), ("networks", "list"),
        ("networks", "subnets", "describe"), ("networks", "subnets", "list"), ("networks", "subnets", "list-usable"),
        ("project-info", "describe"), ("regions", "describe"), ("regions", "list"), ("reservations", "list"),
        ("routers", "describe"), ("routers", "get-nat-mapping-info"), ("routers", "get-status"), ("routers", "list"),
        ("security-policies", "list"), ("snapshots", "describe"), ("snapshots", "list"),
        ("sole-tenancy", "node-groups", "list"), ("sole-tenancy", "node-groups", "list-nodes"),
        ("target-pools", "list"),
    )},
    # The host project is the positional: `list-associated-resources HOST`.
    ("compute", "shared-vpc", "list-associated-resources"): NAMES_BY_POSITIONAL,
    ("container", "ai", "profiles", "list"): NAMES_BY_FLAG,
    ("container", "ai", "profiles", "manifests", "create"): NAMES_BY_FLAG,
    ("container", "ai", "profiles", "models", "list"): NAMES_BY_FLAG,
    ("container", "clusters", "describe"): NAMES_A_CLUSTER,
    ("container", "clusters", "get-credentials"): NAMES_A_CLUSTER,
    ("container", "clusters", "list"): NAMES_A_CLUSTER,
    ("container", "fleet", "rollouts", "list"): NAMES_BY_FLAG,
    ("container", "fleet", "rolloutsequences", "describe"): NAMES_BY_FLAG,
    ("container", "fleet", "rolloutsequences", "list"): NAMES_BY_FLAG,
    ("container", "get-server-config"): NAMES_BY_FLAG,
    ("container", "node-pools", "describe"): NAMES_BY_FLAG,
    ("container", "node-pools", "list"): NAMES_BY_FLAG,
    ("container", "operations", "list"): NAMES_BY_FLAG,
    ("logging", "read"): NAMES_BY_FLAG,
    ("monitoring", "policies", "describe"): NAMES_BY_FLAG,
    ("monitoring", "policies", "list"): NAMES_BY_FLAG,
    ("projects", "describe"): NAMES_BY_POSITIONAL,
    ("projects", "get-iam-policy"): NAMES_BY_POSITIONAL,
    ("recommender", "insights", "list"): NAMES_BY_FLAG,
    ("recommender", "recommendations", "list"): NAMES_BY_FLAG,
}
_LONGEST_CONFINED_COMMAND = max(len(key) for key in GCLOUD_CONFINED_COMMANDS)

# A metrics scope's full name, and the two registry hosts' image paths: the
# project is the first path segment after the host.
_METRICS_SCOPE_NAME = re.compile(r"\Alocations/[^/]+/metricsScopes/([^/]+)\Z")
_IMAGE_PATH = re.compile(
    r"\A(?:https?://)?(?:[a-z0-9-]+-docker\.pkg\.dev|docker\.pkg\.dev|(?:[a-z]+\.)?gcr\.io)/([^/@:]+)/"
)
# Release tracks precede the surface (command_policy._GCLOUD_RELEASE_TRACKS,
# plus preview, which gcloud also ships).
GCLOUD_RELEASE_TRACKS = frozenset({"alpha", "beta", "preview"})

# A `projects/<id>` path segment, and a GKE cluster's full resource name, in
# any argument: a positional, a flag value, a URL. The id stops at the next
# separator a resource name or an argument list can carry.
_EMBEDDED_PROJECT = re.compile(r"(?:^|[^A-Za-z0-9_-])projects/([^/\s,;'\"()\]]+)")
_EMBEDDED_CLUSTER = re.compile(
    r"(?:^|[^A-Za-z0-9_-])projects/[^/\s]+/(?:locations|zones)/([^/\s]+)/clusters/([^/\s,;'\"()\]]+)"
)


class ConfinementRefusal(Exception):
    """The argv names something outside the task's target, or can't be read.

    The message is for the caller and the log: it names the flag or the rule,
    and the target where saying it helps the model correct the call. It never
    quotes the task credential. ``rule`` is RULE_TASK_TARGET, or
    RULE_PROFILE_LOG_READ for the log read rule (check_log_namespaces,
    credential_proxy.withhold_own_logs), except for a
    local-only-shaped command the read-only policy refuses (_is_local_only):
    then it is the policy's rule, the message is the policy's, and
    ``policy_argv`` is the canonical argv the policy judged, so the broker can
    answer as its gates would: the credential denylist's rule where one
    matches, the read-only policy gate's own refusal otherwise.
    ``flag`` is the gcloud flag a refusal for naming another project,
    location, cluster or scope names, one of CONFINEMENT_FLAGS, so the
    broker's confinement counter can say which flag without the value; None
    for every other refusal.
    """

    def __init__(
        self,
        message: str,
        rule: str = RULE_TASK_TARGET,
        policy_argv: list[str] | None = None,
        flag: str | None = None,
    ):
        super().__init__(message)
        self.rule = rule
        self.policy_argv = policy_argv
        self.flag = flag


@dataclass(frozen=True)
class ProjectTarget:
    """A project with no cluster (#6667, docs/designs/profile-reads-with-no-cluster.md):
    the task reads its own project and reaches no cluster's Kubernetes API.

    Its own type, never a ClusterTarget with empty parts, so no check written
    for a cluster reads it as one.
    """

    project: str


Target = ClusterTarget | ProjectTarget


@dataclass(frozen=True)
class Confined:
    """What the broker runs for a confined call: the one parse of its argv.

    ``argv`` is canonical (the command words, then each flag as one
    ``--name=value`` token, then positionals) and carries the injected
    ``--context`` or ``--project``. ``kubeconfig_context`` is the context
    kubectl runs against, always the target's for a credentialed kubectl
    call, and None for gcloud and for an isolated call. ``isolated`` means a
    local-only command, or no target: run against no kubeconfig, with no
    get-credentials handling. ``get_credentials`` says the command is a
    credentialed ``container clusters get-credentials`` (never set on an
    isolated call: ``get-credentials --help`` is a help read). The executor reads these fields
    for a profile call rather than parsing ``argv`` again.
    """

    argv: list[str]
    kubeconfig_context: str | None
    isolated: bool
    executable: str
    words: tuple[str, ...]
    flags: tuple[tuple[str, str | None], ...]
    target: Target | None
    get_credentials: bool


def target_from_claims(project: str, location: str, cluster: str) -> ClusterTarget | None:
    """The claims' target as a GKE context triple, or None if it isn't one.

    The token's target fields are bounded printable ASCII; a GKE context name
    is narrower (parse_gke_context). A target that doesn't round-trip through
    that grammar can't be named to kubectl, so the caller treats it as no
    target at all.
    """
    target = ClusterTarget(project=project, location=location, cluster=cluster)
    return target if parse_gke_context(target.context_name) == target else None


def project_target_from_claims(project: str) -> ProjectTarget | None:
    """The claims' project target, or None if the project isn't a name a GKE
    context could carry (the grammar target_from_claims holds a cluster
    target's project to)."""
    return ProjectTarget(project) if _GKE_CONTEXT_COMPONENT.fullmatch(project) else None


# ---------------------------------------------------------------------------
# kubectl
# ---------------------------------------------------------------------------


def _kubectl_tables():
    # The session flag allowlist's tables, which every profile kubectl argv
    # has already passed (session_kubectl_flag_refusal). Imported here, not at
    # module scope, because credential_proxy imports this module.
    import credential_proxy

    return (
        credential_proxy.SESSION_KUBECTL_VALUE_FLAGS,
        credential_proxy.SESSION_KUBECTL_BOOLEAN_FLAGS,
        credential_proxy.SESSION_KUBECTL_SHORTHANDS,
    )


def _detached_value(argv: list[str], index: int, name: str) -> str:
    """The value a flag takes from the next element, or a refusal.

    A missing value, or one that starts with `-`, is ambiguous: the CLI may
    read it as the value and a second reader as a flag (`-n --kubeconfig=x`),
    or the other way round. Refused, so nothing downstream has to agree with
    a guess; `--name=value` says it unambiguously.
    """
    if index >= len(argv):
        raise ConfinementRefusal(f"{name} needs a value")
    value = argv[index]
    if value.startswith("-"):
        raise ConfinementRefusal(
            f"the value after {name} starts with '-', so it can't be told from a flag; "
            f"write {name}=<value> for a profile task"
        )
    return value


def _attached_value(name: str, value: str) -> str:
    """An `=value` (or attached shorthand) value, refused if it reads as a long flag."""
    if value.startswith("--"):
        raise ConfinementRefusal(f"the value of {name} looks like a flag, which a profile task may not pass")
    return value


def _flag_token(name: str, value: str | None) -> str:
    return name if value is None else f"{name}={value}"


def _kubectl_walk(argv: list[str]) -> tuple[list[tuple[str, str | None]], list[str], list[str] | None]:
    """kubectl's flags (name, value), bare words, and what follows `--`.

    pflag's grammar: a value flag takes `=value` or the next token; a
    single-dash token is a cluster of shorthands, each boolean consuming
    nothing and the first value-taking one swallowing the rest of the token or
    the next element. Shorthands are reported by their long name. A redirect
    flag is reported by name wherever it sits. An unknown flag is reported
    with no value: its arity is unknown, and the caller refuses it. A value
    that could be a flag is refused here (_detached_value, _attached_value).
    The third element is the words after `--` (None when there is none).
    """
    value_flags, _, shorthands = _kubectl_tables()
    flags: list[tuple[str, str | None]] = []
    words: list[str] = []
    rest: list[str] | None = None
    index = 1
    while index < len(argv):
        token = argv[index]
        index += 1
        if token == END_OF_FLAGS:
            rest = list(argv[index:])
            break
        if token.startswith("--"):
            name, separator, value = token.partition("=")
            if separator:
                flags.append((name, _attached_value(name, value)))
            elif name in value_flags:
                flags.append((name, _detached_value(argv, index, name)))
                index += 1
            else:
                flags.append((name, None))
            continue
        if token.startswith("-") and len(token) > 1:
            cluster = token[1:]
            position = 0
            while position < len(cluster):
                letter = cluster[position]
                long_name = shorthands.get(letter)
                if long_name is None:
                    flags.append(("-" + letter, None))
                    break
                if long_name not in value_flags:
                    flags.append((long_name, None))
                    position += 1
                    continue
                attached = cluster[position + 1:]
                if attached.startswith("="):
                    attached = attached[1:]
                if attached:
                    flags.append((long_name, _attached_value(long_name, attached)))
                else:
                    flags.append((long_name, _detached_value(argv, index, long_name)))
                    index += 1
                break
            continue
        words.append(token)
    return flags, words, rest


def _is_local_only(
    executable: str, flags: list[tuple[str, str | None]], words: list[str], canonical: list[str],
) -> bool:
    """The one local-only decision, for kubectl and gcloud alike (#4298).

    A command is local-only when its shape says so (``--help``, ``version``,
    the ``kubectl config`` reads) *and* command_policy admits its canonical
    argv. A local-only-shaped command the policy refuses (``kubectl apply
    --help``, ``gcloud init --help``) is refused here with the policy's own
    rule and message, with or without a target, rather than run isolated into
    a refusal under another rule, or promised by a confinement message.
    """
    shaped = _kubectl_is_local(flags, words) if executable == "kubectl" else _gcloud_is_local(flags, words)
    if not shaped:
        return False
    decision = command_policy.evaluate(canonical)
    if not decision.allowed:
        raise ConfinementRefusal(decision.message, rule=decision.rule_id, policy_argv=list(canonical))
    return True


def _kubectl_asks_for_help(flags: list[tuple[str, str | None]]) -> bool:
    """Whether kubectl reads the call as a help query.

    kubectl takes the last value of a flag that is given more than once
    (measured: ``--help --help=false`` runs the command, and the other order
    prints help), so the last help flag decides here too. ``-h`` is the same
    flag, reported by its long name. A value that kubectl alone reads as true
    (``--help=1``) is not help here (TRUE_VALUES): the call is then held as
    the command it names, which is the strict side.
    """
    values = [value for name, value in flags if name in KUBECTL_HELP_FLAGS]
    return bool(values) and values[-1] in TRUE_VALUES


def _kubectl_is_local(flags: list[tuple[str, str | None]], words: list[str]) -> bool:
    if words and _kubectl_asks_for_help(flags):
        return True
    if words[:1] == ["config"]:
        return len(words) > 1 and words[1] in KUBECTL_CONFIG_READ_VERBS
    if words[:1] == ["version"]:
        return any(name == "--client" and value in (None, "true") for name, value in flags)
    return False


def _confine_kubectl(argv: list[str], kubeconfig_context: str | None, target: Target | None) -> Confined:
    flags, words, rest = _kubectl_walk(argv)
    value_flags, boolean_flags, _ = _kubectl_tables()
    for name, value in flags:
        if name in KUBECTL_REDIRECT_FLAGS:
            raise ConfinementRefusal(
                f"{name} is refused for a profile task: the cluster and the credential are the task's, not the caller's"
            )
        # The session allowlist has refused anything else already; refused
        # here too, so the walk above never steps over a flag whose arity it
        # guessed.
        if name not in value_flags and name not in boolean_flags:
            raise ConfinementRefusal(f"{name} is not a flag the broker can read for a profile task")
        # The raw-path rule's exact endpoints (`/metrics`) are the shell
        # role's; the rule takes no role, and the session allowlist refused
        # this already, so it is refused here as well, decoded as the rule
        # decodes it, rather than resting on that walker alone.
        if name == command_policy.KUBECTL_RAW_FLAG and value is not None:
            endpoint = command_policy.kubectl_raw_endpoint(value)
            if endpoint is not None:
                raise ConfinementRefusal(
                    f"{name} may not read {endpoint} for a profile task: the API server's own endpoints "
                    "are the shell role's"
                )
    # Before the target check, so it holds with or without one, and before
    # the help check: a write is refused however it is spelled.
    if words[:1] == ["config"] and len(words) > 1 and words[1] not in KUBECTL_CONFIG_READ_VERBS:
        raise ConfinementRefusal(
            f"kubectl config {words[1][:32]} changes the kubeconfig a later command reads, or prints its "
            "credentials, so it is refused for a profile task; kubectl config get-contexts and "
            "current-context still run"
        )
    contexts = [value for name, value in flags if name == CONTEXT_FLAG]
    kubeconfigs = [value for name, value in flags if name == KUBECONFIG_FLAG]
    # The canonical argv: the words, then the caller's flags as single
    # tokens, then whatever followed `--`. The caller's --context and
    # --kubeconfig are checked below and dropped; the target's --context is
    # the one the broker runs.
    kept = [_flag_token(name, value) for name, value in flags if name not in (CONTEXT_FLAG, KUBECONFIG_FLAG)]
    tail = [END_OF_FLAGS, *rest] if rest is not None else []
    isolated_argv = [argv[0], *words, *kept, *tail]
    local = _is_local_only("kubectl", flags, words, isolated_argv)

    def isolated() -> Confined:
        return Confined(
            argv=isolated_argv, kubeconfig_context=None, isolated=True, executable="kubectl",
            words=tuple(words), flags=tuple(flags), target=target, get_credentials=False,
        )

    if target is None:
        if not local:
            raise ConfinementRefusal(
                "this profile task has no target cluster (no valid task credential), so only local-only "
                "commands run, the ones the read-only policy admits: kubectl version --client, kubectl "
                "config get-contexts and current-context, and --help on a command it admits"
            )
        if contexts or kubeconfigs or kubeconfig_context:
            raise ConfinementRefusal("this profile task has no target cluster, so a command may not name one")
        return isolated()
    if isinstance(target, ProjectTarget):
        # A project task reaches no cluster (row 5): no kubeconfig, no
        # context, and only the local-only commands, before any context is
        # injected below.
        if contexts or kubeconfigs or kubeconfig_context:
            raise ConfinementRefusal(
                f"this profile task's target is project {target.project}, which names no cluster, so a "
                "command may not name one"
            )
        if not local:
            raise ConfinementRefusal(
                f"this profile task's target is project {target.project} and no cluster, so kubectl reaches "
                "no cluster for it; only local-only commands run: kubectl version --client, kubectl config "
                "get-contexts and current-context, and --help on a command the read-only policy admits"
            )
        return isolated()
    for value in contexts:
        if value != target.context_name:
            raise ConfinementRefusal(
                f"--context must name this task's cluster, {target.context_name}"
            )
    for value in kubeconfigs:
        if value is None or parse_gke_context(value.strip()) != target:
            raise ConfinementRefusal(
                f"--kubeconfig must name this task's cluster, {target.context_name}"
            )
    if kubeconfig_context is not None and parse_gke_context(kubeconfig_context.strip()) != target:
        raise ConfinementRefusal(
            f"the kubeconfig's context must be this task's cluster, {target.context_name}"
        )
    # A local-only command runs isolated with a target too: it needs no
    # cluster, so it is given none.
    if local:
        return isolated()
    # The target's context, every time, whatever the call named (each name
    # was checked equal to it above): without this the broker resolves the
    # host cluster the operator named for its own kubeconfig. And it is
    # named in argv as well: the kubeconfig the broker hands kubectl is the
    # target's, and --context makes kubectl select the target's entry in it
    # whatever its current-context says, so a default changed by a write
    # this module failed to refuse can't move the call.
    confined = [argv[0], *words, f"{CONTEXT_FLAG}={target.context_name}", *kept, *tail]
    return Confined(
        argv=confined, kubeconfig_context=target.context_name, isolated=False, executable="kubectl",
        words=tuple(words), flags=tuple(flags), target=target, get_credentials=False,
    )


# ---------------------------------------------------------------------------
# gcloud
# ---------------------------------------------------------------------------


def _gcloud_walk(argv: list[str]) -> tuple[list[tuple[str, str | None]], list[str]]:
    """gcloud's flags (name, value) and positionals, with command_policy's arity.

    The same arity command_policy._gcloud_words_and_flag uses, except that a
    detached value that looks like a flag (`--format --help`) is refused
    rather than read as the value (_detached_value), as is an `=value` that
    starts with `--`. An unknown flag is refused rather than stepped over:
    its arity is unknown, so nothing after it can be placed. Everything after
    `--` is positional.
    """
    flags: list[tuple[str, str | None]] = []
    words: list[str] = []
    index = 1
    while index < len(argv):
        token = argv[index]
        index += 1
        if token == END_OF_FLAGS:
            words.extend(argv[index:])
            break
        if token.startswith("-") and len(token) > 1:
            name, separator, value = token.partition("=")
            if name in GCLOUD_IDENTITY_FLAGS or name in GCLOUD_ORG_SCOPE_FLAGS:
                # Each takes a value, so `--billing-account help billing ...`
                # is the flag and its value, and `help` is not a word. (The
                # value isn't checked for a leading `-`: the flag is refused
                # whatever it holds, and its own message says why.)
                if not separator:
                    value = argv[index] if index < len(argv) else ""
                    index += 1
                flags.append((name, value))
                continue
            if name in command_policy._GCLOUD_BOOLEAN_FLAGS:
                flags.append((name, _attached_value(name, value) if separator else None))
                continue
            if name in command_policy._GCLOUD_FLAGS_WITH_VALUE:
                if separator:
                    value = _attached_value(name, value)
                else:
                    value = _detached_value(argv, index, name)
                    index += 1
                flags.append((name, value))
                continue
            raise ConfinementRefusal(
                f"{name} is not a flag the broker can read for a profile task, so the command can't be confined"
            )
        words.append(token)
    return flags, words


def _gcloud_surface_words(words: list[str]) -> list[str]:
    start = 0
    while start < len(words) and words[start] in GCLOUD_RELEASE_TRACKS:
        start += 1
    return words[start:]


def _gcloud_is_local(flags: list[tuple[str, str | None]], words: list[str]) -> bool:
    if any(name in GCLOUD_LOCAL_FLAGS and value in TRUE_VALUES for name, value in flags):
        return True
    surface = _gcloud_surface_words(words)
    return bool(surface) and surface[0] in GCLOUD_LOCAL_WORDS


def _is_get_credentials_command(words: list[str]) -> bool:
    return _gcloud_surface_words(words)[:3] == ["container", "clusters", "get-credentials"]


def _gcloud_flag_token(name: str, value: str | None) -> str:
    return _flag_token(GCLOUD_LONG_NAMES.get(name, name), value)


def _contained_hint(command: tuple[str, ...], target: "ClusterTarget") -> str:
    """What else a location flag of command may name for target, for the refusal's message."""
    if command in GCLOUD_REGION_OF_ZONE_COMMANDS and _ZONE_FORM.match(target.location):
        return f" or its region, {_region_of(target.location)}"
    if command in GCLOUD_ZONE_OF_REGION_COMMANDS and _REGION_FORM.match(target.location):
        return f" or a zone of it ({target.location}-<letter>)"
    return ""


def _check_embedded_location(value: str, command: tuple[str, ...], target: "ClusterTarget", where: str) -> None:
    """A zone or region in a resource path (a self-link, a relative name) is held as a location flag is,
    by containment but never as ``global``; a ``locations/`` segment names the target's location,
    its region or ``global``."""
    for location in _EMBEDDED_LOCATION.findall(value):
        if location != target.location and not _location_contained(command, location, target):
            raise ConfinementRefusal(
                f"{where} names a location in a resource path; a profile task for cluster {target.cluster} "
                f"reaches only its location, {target.location}{_contained_hint(command, target)}"
            )
    for location in _EMBEDDED_LOCATIONS_SEGMENT.findall(value):
        if location not in {target.location, _region_of(target.location), _GLOBAL_LOCATION}:
            raise ConfinementRefusal(
                f"{where} names a location in a resource path; a profile task for cluster {target.cluster} "
                f"reaches only its location, {target.location}{_region_hint(target)}, or global"
            )


def _region_hint(target: "ClusterTarget") -> str:
    """A zonal target's region, for a refusal's message; nothing for a regional one."""
    region = _region_of(target.location)
    return f", its region, {region}" if region and region != target.location else ""


def _check_location_policy(value: str, target: "ClusterTarget") -> None:
    """Each zone a --location-policy names must be in the target's region."""
    region = _region_of(target.location)
    for entry in value.split(","):
        zone = entry.split("=", 1)[0]
        match = _ZONE_FORM.match(zone)
        if region is None or match is None or match.group(1) != region:
            raise ConfinementRefusal(
                f"--location-policy names zone {zone[:64]}; a profile task for cluster {target.cluster} "
                "names only zones of its own region" + (f", {region}" if region else "")
            )


def _single_zone_admitted(command: tuple[str, ...], name: str, value: str | None, target: "ClusterTarget") -> bool:
    """Whether a ``--zones`` names exactly one zone, of the public form, that ``--zone`` would be
    admitted for: the target's location or a zone containment admits. It reaches nothing a
    ``--zone`` with that value doesn't (#11024)."""
    return (
        name == GCLOUD_SINGLE_ZONE_FLAG
        and value is not None
        and _ZONE_FORM.match(value) is not None
        and (value == target.location or _location_contained(command, value, target))
    )


def _region_of(location: str) -> str | None:
    """The region a region or zone of the public form is in, else None."""
    if _REGION_FORM.match(location):
        return location
    zone = _ZONE_FORM.match(location)
    return zone.group(1) if zone else None


def _global_admitted(command: tuple[str, ...], name: str, value: str | None) -> bool:
    """Whether a fleet rollout read names ``--location=global``: that flag only, that value only."""
    return command in GCLOUD_GLOBAL_LOCATION_COMMANDS and name == GCLOUD_GLOBAL_LOCATION_FLAG and value == _GLOBAL_LOCATION


def _global_hint(command: tuple[str, ...], name: str) -> str:
    """" or global" for the refusal of a fleet rollout read's ``--location`` (#11180), where
    ``_global_admitted`` takes ``global``; nothing for any other read or flag, which may not name it.
    Kept out of ``_contained_hint``, which the resource-path refusals and ``--zone``/``--region`` share."""
    return f" or {_GLOBAL_LOCATION}" if command in GCLOUD_GLOBAL_LOCATION_COMMANDS and name == GCLOUD_GLOBAL_LOCATION_FLAG else ""


def _location_contained(command: tuple[str, ...], value: str, target: "ClusterTarget") -> bool:
    """Whether a location flag's value other than the target's is admitted by containment."""
    if command in GCLOUD_REGION_OF_ZONE_COMMANDS:
        return bool(_ZONE_FORM.match(target.location)) and bool(_REGION_FORM.match(value)) and value == _region_of(target.location)
    if command in GCLOUD_ZONE_OF_REGION_COMMANDS:
        zone = _ZONE_FORM.match(value)
        return bool(_REGION_FORM.match(target.location)) and zone is not None and zone.group(1) == target.location
    return False


def _gcloud_confined_command(words: list[str]) -> tuple[tuple[str, ...], str] | None:
    """The longest GCLOUD_CONFINED_COMMANDS key the words start with, and its mode."""
    for length in range(min(len(words), _LONGEST_CONFINED_COMMAND), 0, -1):
        mode = GCLOUD_CONFINED_COMMANDS.get(tuple(words[:length]))
        if mode is not None:
            return tuple(words[:length]), mode
    return None


def _is_target_project(value: str, target: Target) -> bool:
    return value in (target.project, f"projects/{target.project}")


def _check_embedded(value: str, target: Target, where: str) -> None:
    for project in _EMBEDDED_PROJECT.findall(value):
        if project != target.project:
            raise ConfinementRefusal(
                f"{where} names projects/{project[:64]}; a profile task reaches only projects/{target.project}"
            )
    if isinstance(target, ProjectTarget):
        # A project task names any cluster of its project (row 5); the project
        # was checked above, and an excluded cluster is the exclusions' to
        # refuse (cluster_metadata_scope).
        return
    for location, cluster in _EMBEDDED_CLUSTER.findall(value):
        if location != target.location or cluster != target.cluster:
            raise ConfinementRefusal(
                f"{where} names another cluster; a profile task reaches only {target.context_name}"
            )


def _confine_gcloud(argv: list[str], kubeconfig_context: str | None, target: Target | None) -> Confined:
    flags, words = _gcloud_walk(argv)
    names = [name for name, _ in flags]
    surface = _gcloud_surface_words(words)
    # Before the local-only check and the target check, so each holds with or
    # without a target and `--help` beside one changes nothing.
    for name in names:
        if name in GCLOUD_IDENTITY_FLAGS:
            raise ConfinementRefusal(
                f"{name} is refused for a profile task: the identity a call runs as is the broker's, not the caller's"
            )
        if name in GCLOUD_ORG_SCOPE_FLAGS:
            raise ConfinementRefusal(
                f"{name} names a scope above a project; a profile task reaches only its own project"
            )
    # A quota consumer is a project, a folder or an organization. Only a project
    # consumer can be the task's, and that one is held to the task's project
    # below; the other two are scopes above a project, as is a longer path
    # behind a project.
    for name, value in flags:
        if name == GCLOUD_QUOTA_CONSUMER_FLAG and not _PROJECT_CONSUMER.match(value or ""):
            raise ConfinementRefusal(
                f"{name} must name a project (projects/<id>); a folder or organization consumer is a scope "
                "above a project, and a profile task reaches only its own project"
            )
    if surface[:1] == ["config"] and len(surface) > 1 and surface[1] not in GCLOUD_CONFIG_READ_VERBS:
        raise ConfinementRefusal(
            f"gcloud config {surface[1][:32]} changes the configuration a later command reads its project, "
            "account or location from, so it is refused for a profile task"
        )
    if surface[:1] and surface[0] in GCLOUD_BROKER_STATE_SURFACES:
        raise ConfinementRefusal(
            f"gcloud {surface[0]} shows the broker's own account and configuration, so it is refused for a "
            "profile task; the task's project is the one its calls carry"
        )
    # A local-only command is run canonical like the rest, and a `--` would
    # put a word where the reordering can't keep it, so it is refused. Before
    # the policy is asked: the policy would judge that reordered argv, in
    # which a word after `--` has become a flag.
    if END_OF_FLAGS in argv and _gcloud_is_local(flags, words):
        raise ConfinementRefusal("a local-only gcloud command for a profile task takes no --")
    isolated_argv = [argv[0], *words, *(_gcloud_flag_token(name, value) for name, value in flags)]
    local = _is_local_only("gcloud", flags, words, isolated_argv)
    get_credentials = _is_get_credentials_command(words)
    if target is None:
        if not local:
            raise ConfinementRefusal(
                "this profile task has no target project (no valid task credential), so only local-only "
                "commands run, the ones the read-only policy admits: gcloud version, and --help on a "
                "command it admits"
            )
        if kubeconfig_context:
            raise ConfinementRefusal("this profile task has no target cluster, so a command may not name one")
    elif isinstance(target, ProjectTarget):
        if kubeconfig_context is not None:
            raise ConfinementRefusal(
                f"this profile task's target is project {target.project}, which names no cluster, so a "
                "request may not carry a kubeconfig context"
            )
    elif kubeconfig_context is not None and parse_gke_context(kubeconfig_context.strip()) != target:
        raise ConfinementRefusal(
            f"the kubeconfig's context must be this task's cluster, {target.context_name}"
        )
    if local:
        # Isolated, with a target too: a local-only command reaches nothing,
        # so it is given no credential path at all -- no kubeconfig, and no
        # get-credentials handling, which would describe whatever cluster
        # the argv names. So `get-credentials <cluster> --help` is an
        # isolated help read, get_credentials cleared: the executor refuses
        # a structure that is isolated and get-credentials both. A `--` was
        # refused above.
        return Confined(
            argv=isolated_argv, kubeconfig_context=None, isolated=True, executable="gcloud", words=tuple(words),
            flags=tuple(flags), target=target, get_credentials=False,
        )

    if surface and surface[0] in GCLOUD_PROJECTLESS_SURFACES:
        raise ConfinementRefusal(
            f"gcloud {surface[0]} reads outside any one project, and a profile task reaches only project {target.project}"
        )
    if tuple(surface[:2]) in GCLOUD_PROJECTLESS_COMMANDS:
        raise ConfinementRefusal(
            f"gcloud {' '.join(surface[:2])} reads outside any one project, and a profile task reaches only "
            f"project {target.project}"
        )
    confined_command = _gcloud_confined_command(words)
    if confined_command is None:
        raise ConfinementRefusal(
            "this gcloud command is not one the broker can confine to a profile task's project "
            f"(GCLOUD_CONFINED_COMMANDS); a profile task reaches only project {target.project}"
        )
    command, mode = confined_command
    positionals = words[len(command):]
    project_task = isinstance(target, ProjectTarget)
    if project_task:
        if command in GCLOUD_PROJECT_TASK_REFUSED_COMMANDS:
            raise ConfinementRefusal(
                f"gcloud {' '.join(command)} names the projects of a Shared VPC or a Metrics Scope, which a "
                "project task doesn't read; the install's resolved scope holds them"
            )
        if get_credentials:
            raise ConfinementRefusal(
                f"this profile task's target is project {target.project} and no cluster, so it gets no "
                "cluster credential: container clusters get-credentials is refused"
            )

    projects = [value for name, value in flags if name == GCLOUD_PROJECT_FLAG]
    for value in projects:
        if value != target.project:
            raise ConfinementRefusal(f"--project must be this task's project, {target.project}", flag=GCLOUD_PROJECT_FLAG)
    for value in (value for name, value in flags if name == GCLOUD_BILLING_PROJECT_FLAG):
        if value != target.project:
            raise ConfinementRefusal(
                f"--billing-project must be this task's project, {target.project}", flag=GCLOUD_BILLING_PROJECT_FLAG
            )
    for name, value in flags:
        if project_task:
            # No location and no cluster are pinned: a project task names each
            # location and each cluster of its project (row 5). It names a
            # real one: gcloud reads an empty --location (or --cluster) as
            # absent and falls back to a stored default, which row 5 rules out.
            if name in GCLOUD_LOCATION_FLAGS | {GCLOUD_CLUSTER_FLAG} and not value.strip():
                raise ConfinementRefusal(
                    f"{name} for a project task names a location or cluster; an empty value lets gcloud "
                    "fall back to a stored default"
                )
            continue
        if name in GCLOUD_PLURAL_LOCATION_FLAGS and not _single_zone_admitted(command, name, value, target):
            raise ConfinementRefusal(
                f"{name} names several locations, or one this task doesn't reach; a profile task for cluster "
                f"{target.cluster} names one, its location {target.location}, with --location, --region or "
                "--zone, or a --zones naming one zone that --zone would take",
                flag=name,
            )
        if (
            name in GCLOUD_LOCATION_FLAGS
            and value != target.location
            and not _global_admitted(command, name, value)
            and not _location_contained(command, value or "", target)
        ):
            raise ConfinementRefusal(
                f"{name} must be this task's location, {target.location}"
                f"{_contained_hint(command, target)}{_global_hint(command, name)}",
                flag=name,
            )
        if name == GCLOUD_CLUSTER_FLAG and value != target.cluster:
            raise ConfinementRefusal(f"--cluster must be this task's cluster, {target.cluster}", flag=GCLOUD_CLUSTER_FLAG)
    scopes = [value for name, value in flags if name == GCLOUD_SCOPE_FLAG]
    for value in scopes:
        if value != f"projects/{target.project}":
            raise ConfinementRefusal(f"--scope must be this task's project, projects/{target.project}", flag=GCLOUD_SCOPE_FLAG)
    if mode == NAMES_BY_SCOPE and not scopes:
        raise ConfinementRefusal(
            f"gcloud {' '.join(command)} needs --scope=projects/{target.project} for a profile task"
        )
    # The quota read's project is its consumer: exactly one, and the task's.
    # Its service is exactly one of the profile's own list. --consumer selects
    # a quota consumer on no other command. Each is held here, not left to the
    # read-only policy stage that runs after.
    consumers = [value for name, value in flags if name == GCLOUD_QUOTA_CONSUMER_FLAG]
    if mode == NAMES_BY_CONSUMER:
        if len(consumers) != 1:
            raise ConfinementRefusal(
                f"gcloud {' '.join(command)} needs exactly one "
                f"{GCLOUD_QUOTA_CONSUMER_FLAG}=projects/{target.project} for a profile task"
            )
        services = [value for name, value in flags if name == GCLOUD_QUOTA_SERVICE_FLAG]
        if len(services) != 1 or services[0] not in GCLOUD_PROFILE_QUOTA_SERVICES:
            allowed = ", ".join(sorted(GCLOUD_PROFILE_QUOTA_SERVICES))
            raise ConfinementRefusal(
                f"gcloud {' '.join(command)} for a profile task needs exactly one "
                f"{GCLOUD_QUOTA_SERVICE_FLAG} from {{{allowed}}}"
            )
    elif consumers:
        raise ConfinementRefusal(
            f"{GCLOUD_QUOTA_CONSUMER_FLAG} selects a quota consumer, which gcloud {' '.join(command)} "
            "does not take for a profile task"
        )
    for value in consumers:
        if value != f"projects/{target.project}":
            raise ConfinementRefusal(
                f"{GCLOUD_QUOTA_CONSUMER_FLAG} must be this task's project, projects/{target.project}"
            )
    if not project_task and command in GCLOUD_REGION_POSITIONAL_COMMANDS:
        region = _region_of(target.location)
        for value in positionals:
            if region is None or value != region:
                raise ConfinementRefusal(
                    f"gcloud {' '.join(command)} names a region; a profile task for cluster {target.cluster} "
                    f"reaches only its own region" + (f", {region}" if region else "")
                )
    if mode == NAMES_BY_POSITIONAL:
        for value in positionals:
            if not _is_target_project(value, target):
                raise ConfinementRefusal(
                    f"gcloud {' '.join(command)} names another project; a profile task reaches only {target.project}"
                )
    if mode == NAMES_BY_METRICS_SCOPE:
        for value in positionals:
            scope = _METRICS_SCOPE_NAME.match(value)
            if (scope.group(1) if scope else value) != target.project:
                raise ConfinementRefusal(
                    f"the metrics scope must be this task's project, {target.project}"
                )
    if mode == NAMES_BY_IMAGE:
        for value in positionals:
            image = _IMAGE_PATH.match(value)
            if image is None or image.group(1) != target.project:
                raise ConfinementRefusal(
                    "the image must be a <location>-docker.pkg.dev or gcr.io path in this task's project, "
                    f"{target.project}"
                )
    if project_task and command in GCLOUD_PROJECT_TASK_NEEDS_LOCATION:
        if not any(name in GCLOUD_LOCATION_FLAGS for name in names):
            raise ConfinementRefusal(
                f"gcloud {' '.join(command)} for a project task must carry its own --location (or --region, "
                "--zone): the task's target names no location to put there, and a stored default is not used"
            )
        if command[:2] == ("container", "node-pools") and GCLOUD_CLUSTER_FLAG not in names:
            raise ConfinementRefusal(
                f"gcloud {' '.join(command)} for a project task must carry its own --cluster: the task's "
                "target names no cluster to put there, and a stored default is not used"
            )
    if project_task and command == ("container", "clusters", "describe") and len(positionals) != 1:
        raise ConfinementRefusal("container clusters describe for a project task names one cluster")
    if surface[:2] == ["container", "clusters"] and len(surface) > 2 and not project_task:
        verb, rest = surface[2], surface[3:]
        if verb == "get-credentials" and len(rest) != 1:
            # The parsed target must be the token's, and there is no "run as
            # given" fallback: a cluster gcloud would default is one this side
            # can't see. (A missing location is the target's, injected below.)
            raise ConfinementRefusal(
                "get-credentials for a profile task must name the cluster: "
                f"gcloud container clusters get-credentials {target.cluster}"
            )
        if verb != "list" and rest and rest[0] != target.cluster:
            _check_embedded(rest[0], target, "the cluster argument")
            if not _EMBEDDED_CLUSTER.search(rest[0]):
                raise ConfinementRefusal(f"the cluster must be this task's cluster, {target.cluster}")
    for word in words:
        _check_embedded(word, target, "an argument")
        if not project_task:
            _check_embedded_location(word, command, target, "an argument")
    for name, value in flags:
        if value:
            _check_embedded(value, target, name)
            if not project_task:
                _check_embedded_location(value, command, target, name)
    if not project_task:
        for value in (value for name, value in flags if name == GCLOUD_LOCATION_POLICY_FLAG):
            _check_location_policy(value or "", target)

    # Unconditional: every credentialed call names the target's project,
    # never the broker's default project (the bootstrap set gcloud's to the
    # host cluster's) or whatever a stored property says. The caller's own
    # --project, checked equal above, is dropped for the one written here.
    project_flags = [f"{GCLOUD_PROJECT_FLAG}={target.project}"]
    # The same for a GKE call's location and a node-pool call's cluster,
    # which gcloud otherwise takes from compute/region, compute/zone and
    # container/cluster.
    command_flags: list[str] = []
    if not project_task and surface[:1] == ["container"] and surface[1:2] and surface[1] in GCLOUD_CONTAINER_LOCATED_GROUPS:
        if not any(name in GCLOUD_LOCATION_FLAGS for name in names):
            command_flags.append(f"--location={target.location}")
        if surface[1] in GCLOUD_CONTAINER_CLUSTER_GROUPS and GCLOUD_CLUSTER_FLAG not in names:
            command_flags.append(f"{GCLOUD_CLUSTER_FLAG}={target.cluster}")
    # The canonical argv: the command words, contiguous, then every flag as
    # one token, then the positionals (after a `--` if the caller wrote
    # one). A flag between the command words (`container clusters
    # --location=x get-credentials`) is legal gcloud, but a matcher that
    # wants the words contiguous (the executor's get-credentials check, the
    # shim's) would miss it; written this way, every reader sees the command
    # this module confined.
    kept = [_gcloud_flag_token(name, value) for name, value in flags if name != GCLOUD_PROJECT_FLAG]
    separator = [END_OF_FLAGS] if END_OF_FLAGS in argv else []
    confined = [argv[0], *command, *project_flags, *kept, *command_flags, *separator, *positionals]
    return Confined(
        argv=confined, kubeconfig_context=None, isolated=False, executable="gcloud", words=tuple(words),
        flags=tuple(flags), target=target, get_credentials=get_credentials,
    )


def check_log_namespaces(argv: list[str], namespaces: frozenset[str] | None) -> None:
    """Refuse a profile caller's ``kubectl logs`` in one of ``namespaces``.

    ``namespaces`` are the profile namespace and the platform namespace; None
    or empty means the broker can't name them, and then each ``kubectl logs``
    is refused. The namespace of a call is each value of ``--namespace`` (``-n``
    is reported by that name), or kubectl's default when the call names none.
    ``--all-namespaces`` is refused in each form. A ``--help`` query reads
    nothing and passes (_kubectl_asks_for_help, as the local-only decision
    reads it); so does each other verb: ``describe`` and ``get`` return
    no container log, and the raw-path rule admits no ``/log`` subresource.
    A call with a flag the walk can't read is not taken as a help query: the
    walk's read of such a call is not kubectl's, so it is held as a log read
    here, and confinement refuses the flag after this check.
    """
    if not argv or argv[0] != "kubectl":
        return
    flags, words, _ = _kubectl_walk(argv)
    if words[:1] != [KUBECTL_LOGS_VERB]:
        return
    value_flags, boolean_flags, _ = _kubectl_tables()
    readable = all(name in value_flags or name in boolean_flags for name, _ in flags)
    if readable and _kubectl_asks_for_help(flags):
        return
    if not namespaces:
        raise ConfinementRefusal(LOG_NAMESPACES_UNKNOWN, rule=RULE_PROFILE_LOG_READ)
    if any(name == KUBECTL_ALL_NAMESPACES_FLAG for name, _ in flags):
        raise ConfinementRefusal(LOG_ALL_NAMESPACES_REFUSED, rule=RULE_PROFILE_LOG_READ)
    named = [value for name, value in flags if name == KUBECTL_NAMESPACE_FLAG and value]
    for namespace in named or [KUBECTL_DEFAULT_NAMESPACE]:
        if namespace in namespaces:
            raise ConfinementRefusal(LOG_NAMESPACE_REFUSED, rule=RULE_PROFILE_LOG_READ)


def confine(argv: list[str], kubeconfig_context: str | None, target: Target | None) -> Confined:
    """Hold a profile caller's argv to ``target``, or raise ConfinementRefusal.

    ``target`` is None when the caller presented no valid task credential;
    then only local-only commands pass. A ProjectTarget (#6667) holds every
    gcloud call to its project with no location or cluster pinned, and runs
    no credentialed kubectl. ``argv[0]`` is kubectl or gcloud: the
    profile role's executables (ROLE_EXECUTABLES) are checked before this.
    """
    if not argv:
        raise ConfinementRefusal("an empty command")
    if argv[0] == "kubectl":
        return _confine_kubectl(argv, kubeconfig_context, target)
    if argv[0] == "gcloud":
        return _confine_gcloud(argv, kubeconfig_context, target)
    raise ConfinementRefusal(f"{argv[0][:32]} is not an executable a profile task may run")
