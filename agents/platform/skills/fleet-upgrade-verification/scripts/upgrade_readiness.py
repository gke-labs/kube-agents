#!/usr/bin/env python3
"""
upgrade_readiness.py — the rules behind `fleet_upgrade_report.py --readiness`.

Pure functions over data the report script has already read: the PodDisruptionBudgets,
workloads, webhook configurations, Services, EndpointSlices and Namespaces of one cluster, its
`maintenancePolicy`, and its node-pool versions. Nothing
here runs a command or touches a clock; the caller passes the instant to evaluate at. The
first three rules are the ones the governance SOPs define in prose; the fourth has no SOP
check yet and is stated here:

- a drain-blocking PDB, `obtainability_audit_sop.md` §3.4: `maxUnavailable` 0 or `0%`, or
  `minAvailable` at or above the matched workloads' replica total (an integer, or a
  percentage that rounds up to it the way the disruption controller rounds);
- a maintenance exclusion in effect whose scope covers the upgrade the target needs,
  `security_patch_orchestrator_sop.md` §3.8, and the maintenance window's state at the
  instant, §3.7;
- node-pool version skew against the target control plane, §3.2: more than two minors, or
  a different major, blocks the control-plane upgrade until the pool moves;
- a fail-closed admission webhook whose backend the API server cannot reach (no Service,
  no Service port for the webhook's port, or no ready endpoint behind that port), graded
  on its rules: one that can match a write a node drain or a node join makes
  (`UPGRADE_PATH_TARGETS` below is the list, with the package behind each write) breaks
  the upgrade; so does one whose rules match a bootstrap RBAC write the API server's own
  start-up reconciles (`CONTROL_PLANE_CLUSTER_WRITES` and, when its `namespaceSelector`
  admits `kube-system` or `kube-public`, `CONTROL_PLANE_KUBE_SYSTEM_WRITES` below); one that
  matches none of those is a current
  outage for what it does match and is reported, not graded. The lists are the rule's
  reading of the path, not a proof of the upgrade's safety.

After those four, `evaluate_extra_rules` runs every module registered in `EXTRA_RULES`, one
per entry of docs/designs/upgrade-failure-catalogue.md under `readiness_rules/`, then the
plan-level rules, which have no entry (`ENTRY` is None) and grade the upgrade plan rather
than a catalogue scenario; the package docstring is the contract a module meets. The fold stamps each finding with its
rule; a rule's `blocking` joins the `blocked` verdict, an `unknown` from a rule that can block
joins `unknown`, its `risks` the member's risks list, which the table and the report print
under "risks", and its `notes` the note column. A rule that raises, `SystemExit` included, is
one `unknown` finding, never a crash.
"""

import copy
import json
import re
from datetime import datetime, time, timedelta, timezone

import readiness_rules
from readiness_rules import (
    audit_log,
    capacity,
    cgroup_v2_runtime,
    changed_defaults,
    check_compute_class_pool_taint,
    client_addon_skew,
    cluster_status_age,
    compute_class_pool_taint,
    container_runtime,
    control_plane_upgrade_history,
    dataplane,
    deprecated_api_callers,
    gpu_driver_mismatch,
    group_oom_kill,
    intree_volumes,
    known_issues_matrix,
    lb_connection_draining,
    node_image_coupled_agent,
    node_local_state,
    orphan_node_objects,
    removed_api_callers,
    removed_node_label,
    retired_registry,
    rollout_sequence_precheck,
    target_patch_valid,
    zonal_control_plane,
)
from readiness_rules import finding as finding_tiers  # the tier vocabulary; `finding` itself names a loop variable below

# Per-member verdicts. `blocked` when any rule blocks; `unknown` when a rule could not be
# evaluated (the cluster read failed, or there is no target to grade against) and nothing
# blocked outright; `ready` otherwise.
READINESS_READY = "ready"
READINESS_BLOCKED = "blocked"
READINESS_UNKNOWN = "unknown"
READINESS_ORDER = (READINESS_BLOCKED, READINESS_READY, READINESS_UNKNOWN)

# The workload kinds a PDB is matched against. A DaemonSet is never here: a drain deletes
# its pods rather than evicting them, so a PDB on one blocks nothing (SOP §3.3).
WORKLOAD_KINDS = ("Deployment", "StatefulSet")
PDB_KIND = "PodDisruptionBudget"
# `spec.replicas` absent means one replica, the API default.
DEFAULT_REPLICAS = 1
# matchExpressions operators, as the LabelSelectorRequirement API names them.
OP_IN = "In"
OP_NOT_IN = "NotIn"
OP_EXISTS = "Exists"
OP_DOES_NOT_EXIST = "DoesNotExist"
PERCENT_SUFFIX = "%"
PERCENT_BASE = 100
# How a finding names its PDB and its workloads.
PDB_NAME_FORMAT = "{namespace}/{name}"
WORKLOAD_FORMAT = "{kind} {namespace}/{name} ({replicas} replicas)"
FIELD_MAX_UNAVAILABLE = "maxUnavailable: {value}"
FIELD_MIN_AVAILABLE_INT = "minAvailable: {value} (>= {total} expected pods)"
FIELD_MIN_AVAILABLE_PERCENT = "minAvailable: {value} (rounds up to {healthy} of {total} expected pods)"

# Exclusion scopes, as `maintenanceExclusionOptions.scope` spells them. An exclusion with
# no options block is NO_UPGRADES, the API default.
SCOPE_NO_UPGRADES = "NO_UPGRADES"
SCOPE_NO_MINOR_UPGRADES = "NO_MINOR_UPGRADES"
SCOPE_NO_MINOR_OR_NODE_UPGRADES = "NO_MINOR_OR_NODE_UPGRADES"
DEFAULT_EXCLUSION_SCOPE = SCOPE_NO_UPGRADES
KNOWN_SCOPES = (SCOPE_NO_UPGRADES, SCOPE_NO_MINOR_UPGRADES, SCOPE_NO_MINOR_OR_NODE_UPGRADES)
# What an exclusion verdict says. An exclusion holds back GKE's automatic upgrades only;
# an operator running `gcloud container clusters upgrade` by hand is not subject to it,
# which is why the text names auto-upgrade rather than the upgrade.
EXCLUSION_BLOCKS = "blocks auto-upgrade to {target} until {end}: {why}"
EXCLUSION_NOT_APPLICABLE = "in effect until {end} but its scope does not cover this upgrade ({why})"
EXCLUSION_TARGET_UNKNOWN = "in effect until {end}; whether its scope covers the upgrade needs a target"
EXCLUSION_UNKNOWN_SCOPE = "in effect until {end} with an unrecognised scope; not evaluated"
EXCLUSION_UNPARSABLE = "start or end time unparsable; not evaluated"
WHY_ANY_UPGRADE = "the scope covers every upgrade"
WHY_MINOR_UPGRADE = "the upgrade is a minor upgrade for {components}"
WHY_NODE_UPGRADE = "pool(s) {pools} need a node upgrade"
WHY_PATCH_ONLY = "patch-only upgrade"
WHY_NOTHING_TO_UPGRADE = "no component is below the target"
CONTROL_PLANE_LABEL = "the control plane"
POOL_LABEL = "pool {name}"
COMPONENT_SEPARATOR = " and "
LIST_SEPARATOR = ", "

# Maintenance window kinds and states. `not evaluated` is a recurrence outside the two
# forms handled here; it is never a verdict either way.
WINDOW_NONE = "none"
WINDOW_DAILY = "daily"
WINDOW_RECURRING = "recurring"
WINDOW_OPEN = "open"
WINDOW_CLOSED = "closed"
WINDOW_NOT_EVALUATED = "not evaluated"
# A daily window is always four hours; the record says so in `duration` as an ISO 8601
# duration, and a record without it gets the same value.
DAILY_WINDOW_HOURS = 4
DAILY_START_FORMAT = "%H:%M"
ISO_DURATION_RE = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?$")
# RRULE support: `FREQ=DAILY`, and `FREQ=WEEKLY` with an optional plain `BYDAY` list; an
# `INTERVAL` other than 1, an ordinal BYDAY (`1SA`), or any other key or frequency is not
# evaluated. The two supported forms are the ones GKE's console and the SOP's remediation
# write.
RRULE_SEPARATOR = ";"
RRULE_KEY_VALUE_SEPARATOR = "="
RRULE_FREQ = "FREQ"
RRULE_BYDAY = "BYDAY"
RRULE_INTERVAL = "INTERVAL"
RRULE_DAILY = "DAILY"
RRULE_WEEKLY = "WEEKLY"
RRULE_DEFAULT_INTERVAL = "1"
BYDAY_SEPARATOR = ","
WEEKDAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
DAYS_PER_WEEK = 7
SECONDS_PER_HOUR = 3600
# How far either side of the instant occurrences are generated: one week covers every
# weekly rule, plus the window's own length for a window that started before the range.
OCCURRENCE_HORIZON = timedelta(days=DAYS_PER_WEEK)
WINDOW_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%MZ"
# RFC 3339 proper: date, `T`, time, and an offset or `Z`. `datetime.fromisoformat` alone
# also takes a bare date, the basic form and a naive time, and a bare `--at 2026-09-14`
# read as midnight would move an exclusion or window verdict by up to a day unnoticed.
RFC3339_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})$")

# Version skew, SOP §3.2: GKE keeps nodes within two minors of the control plane, so a
# pool more than two behind the target (or on another major) blocks the control-plane
# upgrade until the pool moves; exactly two is at the ceiling and worth a note.
SKEW_CEILING_MINORS = 2
SKEW_BLOCKS = "blocks"
SKEW_AT_CEILING = "at ceiling"
SKEW_OK = "ok"
SKEW_UNKNOWN = "unknown"
SKEW_NOT_APPLICABLE = "n/a"
SKEW_AUTOPILOT_REASON = "Autopilot: Google owns the node pools"
SKEW_NO_TARGET_REASON = "no target to measure against"
SKEW_MAJOR_DIFFERS = "major version differs from the target"
# Fail-closed webhooks. admissionregistration.k8s.io/v1 defaults `failurePolicy` to Fail,
# so an absent field grades as Fail. Only a webhook whose backend is a Service in the
# cluster is graded: a URL backend is outside what the read can see, so it is counted in
# the JSON (GKE installs two of its own on every cluster, so a note would say nothing).
WEBHOOK_CONFIG_KINDS = ("ValidatingWebhookConfiguration", "MutatingWebhookConfiguration")
SERVICE_KIND = "Service"
ENDPOINTSLICE_KIND = "EndpointSlice"
NAMESPACE_KIND = "Namespace"
SERVICE_NAME_LABEL = "kubernetes.io/service-name"
FAILURE_POLICY_FAIL = "Fail"
# The API server resolves a webhook's Service the same way for either routing mode: the
# Service must exist and carry a port equal to `clientConfig.service.port` (443 when
# unset); endpoint routing then picks a ready endpoint from the EndpointSlices whose port
# carries that Service port's name. An endpoint with no `ready` condition counts as ready,
# as the EndpointSlice API says a consumer must assume.
DEFAULT_WEBHOOK_PORT = 443
BACKEND_NO_SERVICE = "Service {service} does not exist"
BACKEND_NO_PORT = "Service {service} has no port {port}"
BACKEND_NO_ENDPOINTS = "Service {service} has no ready endpoints on port {port}"
# What a node upgrade needs admitted, as (API group, version, resource, operation, scope): the
# writes a node drain and a node join make through the API server, each one refused by a
# fail-closed webhook whose backend is down, and none of which the drain or the join
# proceeds without. This tuple is the list's one home: the docstrings, `SKILL.md`, the
# design notes and the eval case state the rule and point here. Grouped by phase, with the
# kubernetes package that makes each write; admission reads a PATCH as UPDATE, so UPDATE
# covers both. A rule that can match any entry puts the webhook in the upgrade's path; a
# rule that matches none is reported, not graded, because the list is what the rule knows
# of the path rather than a proof the upgrade is unaffected. Weighed and left off, because
# the upgrade completes without them: events (`client-go/tools/record` drops a record it
# cannot write and the caller goes on); Endpoints and EndpointSlices
# (`pkg/controller/endpointslice` repairs Service routing as pods move, and nothing the
# drain, the node delete or the join waits on); the CSINode's deletion
# (`pkg/controller/garbagecollector` removes it after its Node is gone, and an orphan stalls
# nothing); PersistentVolumeClaims (a replacement pod reuses its bound claim).
# `objectSelector` and `matchConditions` are not evaluated, and `namespaceSelector` only for
# the `kube-system` reach (`CONTROL_PLANE_KUBE_SYSTEM_WRITES` below): a webhook they narrow
# is otherwise reported as able to match, which errs toward naming it. `apiVersions` is
# evaluated, against the served version on each row (`VERSION_V1` below).
SCOPE_NAMESPACED = "Namespaced"
SCOPE_CLUSTER = "Cluster"
SCOPE_ANY = "*"
WILDCARD = "*"
# The version the API server serves each write at, carried on its row: the matcher reads a
# rule's `apiVersions` as the API server does (`*` or the request's version), so a rule pinned
# to a version the server no longer serves (`policy/v1beta1`, `certificates.k8s.io/v1beta1`,
# `storage.k8s.io/v1beta1`) matches nothing. Each rule of a dead off-path webhook is then classed
# by what the server serves it (`_rule_served_class`), on the resources it names and not on its
# operations or scope, since the served version is the resource's: live when its `apiVersions`
# carry `*` or `v1`, so every request the server sends it fails now; pinned when every resource it names is graded and
# the version is one the server does not serve, so the server sends it nothing (a pair it spells
# that the server serves at no version, `policy/pods`, is said so, not served at `v1`); unknown when the
# version is unserved on a resource, group or wildcard off the graded lists, whose served
# versions this reader does not know. The outage cell says each of the three for the rules it
# has (`WEBHOOK_PINNED_MATCHES` when every rule is pinned, `WEBHOOK_OFF_PATH_MATCHES` with one
# clause per class otherwise) and asserts a failure now for the live rules alone. Every write on
# the list is served at `v1` alone on any GKE version in support; under the default
# `matchPolicy: Equivalent` a rule naming another served version of the same resource would also
# match, and no resource here has one.
VERSION_V1 = "v1"
GROUP_CORE = ""
GROUP_POLICY = "policy"
GROUP_COORDINATION = "coordination.k8s.io"
GROUP_CERTIFICATES = "certificates.k8s.io"
GROUP_STORAGE = "storage.k8s.io"
GROUP_RBAC = "rbac.authorization.k8s.io"
OP_CREATE = "CREATE"
OP_UPDATE = "UPDATE"
OP_DELETE = "DELETE"
# The drain. The eviction (`pkg/registry/core/pod/storage/eviction.go`), whose handler
# decrements the budget's status before the pod goes and fails the eviction when it
# cannot (`pkg/controller/disruption` recomputes it afterwards); the old pod's terminal
# status and then its deletion, both by the kubelet's status manager (`pkg/kubelet/status`).
UPGRADE_PATH_DRAIN = (
    (GROUP_CORE, VERSION_V1, "pods/eviction", OP_CREATE, SCOPE_NAMESPACED),
    (GROUP_POLICY, VERSION_V1, "poddisruptionbudgets/status", OP_UPDATE, SCOPE_NAMESPACED),
    (GROUP_CORE, VERSION_V1, "pods/status", OP_UPDATE, SCOPE_NAMESPACED),
    (GROUP_CORE, VERSION_V1, "pods", OP_DELETE, SCOPE_NAMESPACED),
)
# The replacement pods. Created by their controllers (`pkg/controller/replicaset`, and
# `pkg/controller/daemon` for the new node's system pods), placed by the scheduler's
# binding (`pkg/scheduler`), and started only once the kubelet has a token for each
# projected service-account volume (`pkg/kubelet/token`).
UPGRADE_PATH_REPLACEMENT_PODS = (
    (GROUP_CORE, VERSION_V1, "pods", OP_CREATE, SCOPE_NAMESPACED),
    (GROUP_CORE, VERSION_V1, "pods/binding", OP_CREATE, SCOPE_NAMESPACED),
    (GROUP_CORE, VERSION_V1, "serviceaccounts/token", OP_CREATE, SCOPE_NAMESPACED),
)
# The nodes. The new one registers and reports status (`pkg/kubelet/kubelet_node_status.go`;
# the attach-detach controller writes `volumesAttached` into the same status,
# `pkg/controller/volume/attachdetach/statusupdater`); its spec is updated by the cordon
# (`k8s.io/kubectl/pkg/drain`), by the cloud node controller that clears the
# `uninitialized` taint (`k8s.io/cloud-provider/controllers/node`) and by the lifecycle
# controller's taints (`pkg/controller/nodelifecycle`); the old one is deleted once its
# VM is gone (`k8s.io/cloud-provider/controllers/nodelifecycle`). The kubelet's heartbeat
# lease in kube-node-lease (`pkg/kubelet/nodelease`, through
# `k8s.io/component-helpers/apimachinery/lease`) is what keeps the node Ready between
# status reports.
UPGRADE_PATH_NODES = (
    (GROUP_CORE, VERSION_V1, "nodes", OP_CREATE, SCOPE_CLUSTER),
    (GROUP_CORE, VERSION_V1, "nodes", OP_UPDATE, SCOPE_CLUSTER),
    (GROUP_CORE, VERSION_V1, "nodes/status", OP_UPDATE, SCOPE_CLUSTER),
    (GROUP_CORE, VERSION_V1, "nodes", OP_DELETE, SCOPE_CLUSTER),
    (GROUP_COORDINATION, VERSION_V1, "leases", OP_CREATE, SCOPE_NAMESPACED),
    (GROUP_COORDINATION, VERSION_V1, "leases", OP_UPDATE, SCOPE_NAMESPACED),
)
# The new kubelet's identity. It files a certificate signing request to bootstrap its
# client certificate (`pkg/kubelet/certificate/bootstrap`); the approver writes the
# `approval` subresource (`pkg/controller/certificates/approver`) and the signer the
# `status` subresource (`pkg/controller/certificates/signer`). An unsigned request leaves
# the node without a client certificate.
UPGRADE_PATH_KUBELET_IDENTITY = (
    (GROUP_CERTIFICATES, VERSION_V1, "certificatesigningrequests", OP_CREATE, SCOPE_CLUSTER),
    (GROUP_CERTIFICATES, VERSION_V1, "certificatesigningrequests/approval", OP_UPDATE, SCOPE_CLUSTER),
    (GROUP_CERTIFICATES, VERSION_V1, "certificatesigningrequests/status", OP_UPDATE, SCOPE_CLUSTER),
)
# A replacement pod's persistent disk. The kubelet creates its CSINode when it starts and
# holds its Ready condition on the write, then updates it as each CSI driver registers
# (`pkg/volume/csi/nodeinfomanager`); the external-attacher reads the driver's node id
# from it. The attach-detach controller creates a VolumeAttachment for the new node and
# deletes the drained node's (`pkg/controller/volume/attachdetach`, through
# `pkg/volume/csi/csi_attacher.go`); a ReadWriteOnce disk attaches nowhere else until
# that delete completes. The external-attacher (`kubernetes-csi/external-attacher`,
# `pkg/controller/csi_handler.go`) writes its finalizer on the attachment and on the
# PersistentVolume before it attaches, then `attached: true` into the attachment's status.
UPGRADE_PATH_STORAGE = (
    (GROUP_STORAGE, VERSION_V1, "csinodes", OP_CREATE, SCOPE_CLUSTER),
    (GROUP_STORAGE, VERSION_V1, "csinodes", OP_UPDATE, SCOPE_CLUSTER),
    (GROUP_STORAGE, VERSION_V1, "volumeattachments", OP_CREATE, SCOPE_CLUSTER),
    (GROUP_STORAGE, VERSION_V1, "volumeattachments", OP_UPDATE, SCOPE_CLUSTER),
    (GROUP_STORAGE, VERSION_V1, "volumeattachments/status", OP_UPDATE, SCOPE_CLUSTER),
    (GROUP_STORAGE, VERSION_V1, "volumeattachments", OP_DELETE, SCOPE_CLUSTER),
    (GROUP_CORE, VERSION_V1, "persistentvolumes", OP_UPDATE, SCOPE_CLUSTER),
)
UPGRADE_PATH_TARGETS = UPGRADE_PATH_DRAIN + UPGRADE_PATH_REPLACEMENT_PODS + UPGRADE_PATH_NODES + UPGRADE_PATH_KUBELET_IDENTITY + UPGRADE_PATH_STORAGE
UPGRADE_PATH_LABEL = "{operation} {resource}"
# The control plane's own writes that a new master cannot start without, which a
# control-plane upgrade makes on each new master: kube-apiserver's `rbac/bootstrap-roles`
# post-start hook reconciles the bootstrap ClusterRoles and ClusterRoleBindings, then the
# Roles and RoleBindings in `kube-system` and `kube-public`
# (`pkg/registry/rbac/rest/storage_rbac.go`, `EnsureRBACPolicy`: a 30-second poll, then
# `unable to initialize roles`, which `runPostStartHook` turns into a fatal; the namespaced
# objects are `bootstrappolicy.NamespaceRoles()` and `NamespaceRoleBindings()` in
# `plugin/pkg/auth/authorizer/rbac/bootstrappolicy/namespace_policy.go`, six and six in
# `kube-system` and the `bootstrap-signer` pair in `kube-public`). A fail-closed webhook with
# a dead backend whose rules match one of these writes refuses that reconcile, so the master
# crash-loops the way Jetstack's 2019 GKE outage did (`docs/designs/upgrade-readiness-checks.md`),
# and it is graded `blocked` like a webhook on the node path, with the cell naming the write.
# The cluster-scoped rows (CONTROL_PLANE_CLUSTER_WRITES) are graded whatever the
# `namespaceSelector` says: admission matches a cluster-scoped object before it reads the
# selector. The namespaced rows need the selector to admit `kube-system` or `kube-public`,
# and the cell names the namespaces admitted.
# ConfigMaps are not on the list: the `ca-registration` hook that outage deadlocked on left the
# start-up path in Kubernetes 1.17, and its successor
# (`pkg/controlplane/controller/clusterauthenticationtrust`) writes from a retrying background
# queue, so a refused ConfigMap write is an outage, not a stuck master. The leader-election
# Leases the controller manager and scheduler take in `kube-system` are already on
# UPGRADE_PATH_NODES (the Lease rows), so a Lease gate blocks on that list. Rows as in
# UPGRADE_PATH_TARGETS, all served at v1: CONTROL_PLANE_KUBE_SYSTEM_WRITES holds the Namespaced
# rows and CONTROL_PLANE_CLUSTER_WRITES the Cluster ones. The namespaces are judged on the
# labels the read returns for them (`bootstrap_namespace_labels`, `namespace_selector_reaches`).
NAMESPACE_NAME_LABEL = "kubernetes.io/metadata.name"
KUBE_SYSTEM_NAMESPACE = "kube-system"
KUBE_PUBLIC_NAMESPACE = "kube-public"
BOOTSTRAP_POLICY_NAMESPACES = (KUBE_SYSTEM_NAMESPACE, KUBE_PUBLIC_NAMESPACE)
CONTROL_PLANE_KUBE_SYSTEM_WRITES = (
    (GROUP_RBAC, VERSION_V1, "roles", OP_CREATE, SCOPE_NAMESPACED),
    (GROUP_RBAC, VERSION_V1, "roles", OP_UPDATE, SCOPE_NAMESPACED),
    (GROUP_RBAC, VERSION_V1, "rolebindings", OP_CREATE, SCOPE_NAMESPACED),
    (GROUP_RBAC, VERSION_V1, "rolebindings", OP_UPDATE, SCOPE_NAMESPACED),
)
CONTROL_PLANE_CLUSTER_WRITES = (
    (GROUP_RBAC, VERSION_V1, "clusterroles", OP_CREATE, SCOPE_CLUSTER),
    (GROUP_RBAC, VERSION_V1, "clusterroles", OP_UPDATE, SCOPE_CLUSTER),
    (GROUP_RBAC, VERSION_V1, "clusterrolebindings", OP_CREATE, SCOPE_CLUSTER),
    (GROUP_RBAC, VERSION_V1, "clusterrolebindings", OP_UPDATE, SCOPE_CLUSTER),
)
# Every row a dead webhook can be graded on, for the served-version question alone: whether a
# rule's `apiVersions` pins a graded write to a version the server does not serve is the
# server's fact, not the selector's; the selector decides which rows the webhook is graded
# blocked on and whether a pinned namespaced write is labelled with the namespaces admitted.
GRADED_TARGETS = UPGRADE_PATH_TARGETS + CONTROL_PLANE_CLUSTER_WRITES + CONTROL_PLANE_KUBE_SYSTEM_WRITES
# GKE 1.35+ installs and watches `capacitybuffers.autoscaling.x-k8s.io` (served at v1beta1,
# forward-compatible with v1) and reconciles system CRDs through `apiextensions.k8s.io/v1`
# `customresourcedefinitions`. A fail-closed admission webhook intercepting either without
# exempting `kube-system` (or on cluster-scoped CRDs, which `namespaceSelector` cannot
# exempt) can stall Cluster Autoscaler informer initialization and upgrades across GKE 1.35+.
GKE_SYSTEM_CRD_MIN_MINOR = (1, 35)
GKE_CAPACITY_BUFFER_MIN_PATCH = (1, 35, 2)
GROUP_APIEXTENSIONS = "apiextensions.k8s.io"
GROUP_AUTOSCALING_XK8S = "autoscaling.x-k8s.io"
VERSION_V1BETA1 = "v1beta1"
RESOURCE_CRDS = "customresourcedefinitions"
RESOURCE_CAPACITYBUFFERS = "capacitybuffers"
SYSTEM_CRD_CAPACITYBUFFER_VERSIONS = (VERSION_V1BETA1, VERSION_V1)
SYSTEM_CRD_WRITE_OPERATIONS = (OP_CREATE, OP_UPDATE)
SYSTEM_CRD_CLUSTER_WRITES = (
    (GROUP_APIEXTENSIONS, VERSION_V1, RESOURCE_CRDS, OP_CREATE, SCOPE_CLUSTER),
    (GROUP_APIEXTENSIONS, VERSION_V1, RESOURCE_CRDS, OP_UPDATE, SCOPE_CLUSTER),
)
GROUP_SUFFIX_GKE_IO = ".gke.io"
GROUP_SUFFIX_XK8S_IO = ".x-k8s.io"
SYSTEM_CRD_ADDON_LABEL = "addonmanager.kubernetes.io/mode"
SYSTEM_CRD_GKE_COMPONENT_ANNOTATION = "components.gke.io/component-name"
CAPACITY_BUFFER_CRD_NAME = "capacitybuffers.autoscaling.x-k8s.io"
CRD_KIND = "CustomResourceDefinition"
CRD_CONDITION_ESTABLISHED = "Established"
CRD_CONDITION_TRUE = "True"
SYSTEM_CRD_MATCH_LABEL = "{operation} {resource} in {group}"
SYSTEM_CRD_RULE_LABEL = "{operations} {resources} in {group}"
SYSTEM_CRD_SEVERITY_CRITICAL = "critical"
SYSTEM_CRD_SEVERITY_MAJOR = "major"
SYSTEM_CRD_OBJECT_FORMAT = "{kind}/{name}"
SYSTEM_CRD_HOOK_UNREACHABLE_FORMAT = "{name}: failurePolicy Fail and {problem}; intercepts {matches}"
SYSTEM_CRD_HOOK_REACHABLE_FORMAT = "{name}: failurePolicy Fail (Service {service} reachable); intercepts {matches}"
SYSTEM_CRD_HOOK_JOIN = " | "
SYSTEM_CRD_UNESTABLISHED_SUFFIX = f"; {CAPACITY_BUFFER_CRD_NAME} CRD is not Established"
SYSTEM_CRD_ABSENT_SUFFIX = f"; {CAPACITY_BUFFER_CRD_NAME} CRD is absent"
SYSTEM_CRD_UNESTABLISHED_EXCERPT = f"{CAPACITY_BUFFER_CRD_NAME} CRD condition {CRD_CONDITION_ESTABLISHED} is not {CRD_CONDITION_TRUE}"
KUBE_SYSTEM_WRITE_LABEL = "{operation} {resource} in {namespaces}"
BOOTSTRAP_WRITE_LABEL = "{operation} {resource}"
# A pinned rule whose operations (or scope) reach no graded row is labelled at the resource: the
# served version is the resource's, not the row's. A group-resource pair such a rule spells that
# the server does not serve at all (`policy/pods`, a typo the API accepts) is labelled apart, with
# its group always named, so the cell can say the server serves no such pair rather than that it
# serves the pair at `v1` alone.
PINNED_RESOURCE_LABEL = "{resource} in {group}"
PINNED_CORE_RESOURCE_LABEL = "{resource}"
UNSERVED_PAIR_LABEL = "{resource} in {group}"
NAMESPACE_JOIN = ","
WEBHOOK_NAME_FORMAT = "{config}/{webhook}"
WEBHOOK_SERVICE_FORMAT = "{namespace}/{name}"
WEBHOOK_FINDING_FORMAT = "{webhook} ({config_kind}): failurePolicy Fail and {reason}; matches {matches}"
# The off-path cell: one clause per class of rule the webhook carries (`_rule_served_class`),
# what fails now (the live rules: every request the server sends them, which claims nothing
# about whether the server serves an off-list resource at all), what the server sends nothing
# (the pinned rules) and what the reader cannot place (the unknown rules, at an unserved
# version on a resource off its lists), so a failure now is asserted for the live rules alone.
WEBHOOK_OFF_PATH_MATCHES = "none of the operations this rule reads as the upgrade's path (its rules: {rules}); {verdicts}; reported, not graded"
RULES_LIVE_ALL = "it fails now every request the server sends it"
RULES_LIVE_SOME = "it fails now every request the server sends it that matches {live}"
RULES_PINNED_SOME = "{reasons}, so it sends the rule {pinned_rules} nothing"
# The reasons a pinned rule is sent nothing, one per kind of pair it names, joined when a rule or
# a webhook carries both: a served pair pinned to an unserved version, and a pair the server does
# not serve at any version.
PINNED_SERVED_REASON = "the server serves {pinned} at {served} alone"
PINNED_UNSERVED_REASON = "the server serves no {unserved}"
REASON_JOIN = " and "
RULES_UNKNOWN_ALL = "its requests fail now if the server still serves those versions, which this reader does not know for a resource off its lists"
RULES_UNKNOWN_SOME = "the requests matched by {unknown} fail now if the server still serves those versions, which this reader does not know for a resource off its lists"
VERDICT_JOIN = "; "
# The off-path cell for a webhook whose every rule names graded resources only at a version the
# server does not serve: the server sends the webhook none of those requests, so nothing fails
# now, and the cell says so rather than reporting a live outage.
WEBHOOK_PINNED_MATCHES = "no request the server sends at a served version (its rules: {rules}; {reasons}, so it sends this webhook none of them); it is reported, not graded"
# The classes `_rule_served_class` returns.
RULE_LIVE = "live"
RULE_PINNED = "pinned"
RULE_UNKNOWN = "unknown"
# A webhook's rules, rendered for the cell so the operator can judge an outage: operations
# joined by `/`, resources by `,`, with the API groups named when any is not the core group,
# and the core group then named `core` beside the others rather than dropped (a rule on
# `["", "apps"]` gates core resources too, and a cell that says only `in apps` misreads it).
RULE_FORMAT = "{operations} {resources}"
RULE_GROUP_FORMAT = "{rule} in {groups}"
RULE_CORE_GROUP_NAME = "core"
# A rule's `apiVersions` is rendered only when it pins one (anything but `*` alone): a cell
# that names a path write at a version the server does not serve then says why it is an outage.
RULE_VERSIONS_FORMAT = "{rule} at {versions}"
RULE_OPERATION_JOIN = "/"
RULE_RESOURCE_JOIN = ","
RULE_NONE = "no rules"


# The per-entry rules (readiness_rules/, one module per entry of the upgrade-failure
# catalogue; the package docstring is the contract), run after the PDB, maintenance, skew and
# webhook rules above, in
# this order, which is the order the table and the JSON list their findings in. One list,
# grouped by entry number, the entry in the comment.
EXTRA_RULES = [
    capacity,  # entry 2
    node_local_state,  # entry 4
    removed_api_callers,  # entry 6
    changed_defaults,  # entry 8
    deprecated_api_callers,  # entry 9
    client_addon_skew,  # entry 10
    zonal_control_plane,  # entry 11
    removed_node_label,  # entry 12
    compute_class_pool_taint,  # entry 12: untainted pool carrying cloud.google.com/compute-class on GKE 1.35
    container_runtime,  # entry 13
    cgroup_v2_runtime,  # entry 14
    group_oom_kill,  # entry 15
    dataplane,  # entry 16
    node_image_coupled_agent,  # entry 17
    gpu_driver_mismatch,  # entry 18
    intree_volumes,  # entry 19
    retired_registry,  # entry 20
    lb_connection_draining,  # entry 21: a backend service whose connection drain outlasts the node's deregistration wait
    orphan_node_objects,  # entry 22: a Node whose instance is gone
    control_plane_upgrade_history,  # entry 23: an upgrade or repair that failed on compute capacity, against the maintenance window
    cluster_status_age,  # entry 24: a cluster held by an operation that has not ended
    target_patch_valid,  # entry 25: the target and the running patch against the channel's valid versions
    known_issues_matrix,  # entry 26: the add-on inventory against the published known issues per patch
    rollout_sequence_precheck,  # plan-level: no catalogue entry, registered last
]
RULE_RESULT_KEYS = readiness_rules.RESULT_KEYS
# What the fold stamps on a finding: the rule's id and entry on every one, the rule's own
# rendering (`text`) on a blocker or risk and on an `unknown` entry (the note line), the
# `reason` an `unknown` entry carries, whether the rule could have blocked, which is
# what decides whether its `unknown` moves the verdict, and on a blocker and on an `unknown`
# entry the moves the rule's mechanism holds (`holds`, from the module's `HOLDS`; absent when
# the module declares none, which the Monday audit's join reads as both), so the join can tell
# a rule that could not read on the move due from one that could not read on a move that is not.
RULE_KEY = "rule"
ENTRY_KEY = "entry"
TEXT_KEY = "text"
HOLDS_KEY = "holds"
REASON_KEY = "reason"
DETAIL_KEY = "detail"
CAN_BLOCK_KEY = "can_block"
# The two words the shared helpers write a finding's own grade under (`new_finding` and
# `finding.py`'s tiers); a blocker the fold demotes to a risk is re-graded under whichever
# it carries, so the JSON never carries a risk that says it blocks.
GRADE_KEY = "grade"
TIER_KEY = "tier"
RULE_ID_ATTRIBUTE = "RULE_ID"
ENTRY_ATTRIBUTE = "ENTRY"
CAN_BLOCK_ATTRIBUTE = "CAN_BLOCK"
HOLDS_ATTRIBUTE = "HOLDS"
# What names a rule that has no RULE_ID (it is keyed and evaluated under this name) or one
# whose attributes fail the check below (its unknown entry carries this name).
MODULE_NAME_ATTRIBUTE = "__name__"
RULE_PREFIX_FORMAT = "{rule}: {text}"
RULE_FAILED_REASON = "rule raised {error}; not evaluated"
# The module's own attributes are read and checked inside the fold's guard, before anything
# is derived from them: a `RULE_ID` that is not a string cannot key `rules` (a list is
# unhashable, and the fold would have died on it after every member was read); an `ENTRY`
# JSON cannot carry would fail the writer from the per-rule record and the unknown entries,
# which a probe of the result alone does not see; `bool("False")` is True, so `CAN_BLOCK`
# must be a bool. A module that fails one is not evaluated: one `unknown` under its module
# name, with no entry and the conservative `can_block`. A read that itself raises (a
# module-level `__getattr__` on the lazy-import idiom that raises, an `ENTRY` nested past
# the recursion limit) is the same defect, under the name the fold can still read.
RULE_ATTRIBUTE_REASON = "{attribute} is {type}, not {expected}; not evaluated"
RULE_ATTRIBUTES_RAISED_REASON = "reading the module's attributes raised {error}; not evaluated"
EXPECTED_STRING = "a string"
EXPECTED_BOOL = "a bool"
EXPECTED_JSON = "a JSON value"
EXPECTED_HOLDS = "a non-empty tuple of " + " or ".join(readiness_rules.HOLDS_VALUES)
# A rule that declares it cannot block and files a blocker anyway: the finding is kept as
# a risk, and the note says so, so the invariant holds and the defect is visible.
DEMOTED_BLOCKER_NOTE = "filed a blocker but declares CAN_BLOCK False; reported as a risk"
# The shapes a rule's result must have for the fold to read it. A result that breaks one is
# the rule's defect and costs one `unknown`, like a rule that raises: a string under a list
# key would otherwise be read letter by letter, and a finding that is not a dict or whose
# `text` is not a string would fail the stamping or the table after every member was read.
RESULT_NOT_A_DICT = "evaluate returned {type}, not a dict"
# A key the contract does not name: a misnamed list (`risk`, `findings`) would otherwise
# read as a clean rule. A key left out is an empty list.
RESULT_UNKNOWN_KEY = "the result carries {keys}, not among {expected}"
# An `unknown` entry is a string or a dict whose `reason` or `detail` is a non-empty string;
# anything else is a shape defect, named rather than rendered as a repr.
UNKNOWN_WITHOUT_REASON = "an unknown entry carries no reason or detail (keys {keys})"
UNKNOWN_EMPTY_TEXT = "an unknown entry is an empty string"
UNKNOWN_ENTRY_NOT_TEXT = "an unknown entry is {type}, not a string or a dict with a reason"
RESULT_KEY_NOT_A_LIST = "{key} is {type}, not a list"
FINDING_NOT_A_DICT = "a {kind} finding is {type}, not a dict"
FINDING_TEXT_NOT_TEXT = "a {kind} finding's text is {type}, not a string"
NOTE_NOT_TEXT = "a note is {type}, not a string"
# A blank string passes an "is a string" check and prints as nothing: an unnamed rule in the
# table and the JSON, a finding with no content in its column, an empty note. Each is named
# as what it is, like a blank unknown entry.
FINDING_TEXT_BLANK = "a {kind} finding's text is blank"
NOTE_BLANK = "a note is blank"
RULE_ID_BLANK_REASON = "RULE_ID is blank; not evaluated"
# The findings go to `--output` as they are, so a value JSON cannot carry (a set, a
# datetime, a tuple-keyed dict, a NaN or infinite float, which `json.dumps` would write as
# a bare token no JSON parser reads) would fail the writer after every member was read; the
# fold probes each result, with `allow_nan=False` as the writer does, and makes it the
# rule's defect instead.
RESULT_NOT_JSON = "the result is not JSON-serialisable: {error}"
# The audit-log cache is the one thing the report reads that a rule wrote; a rule that
# leaves it in a shape `audit_log.summaries` cannot read, or drops or changes a read stored
# before it, is held to it here, inside the guard, whether it returned or raised, and the
# cache is put back as it stood before the rule, so neither the report nor a later rule
# meets the damage and each offender is charged on its own.
CACHE_DEFECT_REASON = "the rule left the audit-log cache unreadable: {defect}"
# A second module with a registered rule's id is not run: its findings would be stamped
# with the other module's id and the per-rule counts would describe one of the two. The
# registered module keeps the id; the duplicate is one `unknown` counted under it, with the
# registered module's `can_block`, so `rules[id]` and its entries agree: a duplicate of a
# rule that cannot block is reported in the note and moves nothing, and the contract test
# over EXTRA_RULES is what keeps a duplicate registration from merging.
DUPLICATE_RULE_REASON = "a second module registers RULE_ID {rule}; the duplicate was not evaluated"

# Cloud Recommender `google.container.DiagnosisInsight` corroboration. Insights are read-only
# evidence attached alongside the cluster's readiness verdict; they never change `readiness_status`
# or create new finding types. Only active webhook, deprecated-API, and node-pool insights are
# attached; cost or unrelated operational insights are ignored here.
DIAGNOSIS_INSIGHT_TYPE = "google.container.DiagnosisInsight"
DIAGNOSIS_INSIGHT_ACTIVE_STATE = "ACTIVE"
DIAGNOSIS_INSIGHT_CATEGORY_WEBHOOK = "webhook"
DIAGNOSIS_INSIGHT_CATEGORY_DEPRECATED_API = "deprecated-api"
DIAGNOSIS_INSIGHT_CATEGORY_NODE_POOL = "node-pool"
DIAGNOSIS_WEBHOOK_SUBTYPE_MARKERS = ("WEBHOOK",)
DIAGNOSIS_DEPRECATED_API_SUBTYPE_MARKERS = ("DEPRECATION", "DEPRECATED", "API_REMOVAL", "REMOVED_API")
DIAGNOSIS_NODE_POOL_SUBTYPE_MARKERS = ("NODE_POOL", "NODEPOOL", "NODE_IMAGE", "NODE_UPGRADE", "NODE_SA")
DIAGNOSIS_WEBHOOK_CONTENT_KEY = "admissionWebhookInsight"
DIAGNOSIS_DEPRECATED_API_CONTENT_KEY = "deprecationInsight"
DIAGNOSIS_CLUSTER_URI_RE = re.compile(r"/(?:locations|zones)/([^/]+)/clusters/([^/]+)(?:/|$)")
DIAGNOSIS_NODE_POOL_URI_RE = re.compile(r"/(?:locations|zones)/([^/]+)/clusters/([^/]+)/nodePools/([^/]+)(?:/|$)")
DIAGNOSIS_INSIGHT_SUMMARY_MAX_CHARS = 200
DIAGNOSIS_INSIGHT_NOTE_PREFIX = "diagnosis-insights: "
DIAGNOSIS_INSIGHT_LIMITATION_PREFIX = "diagnosis-insights not read: "
DIAGNOSIS_INSIGHT_NOTE_ITEM_FORMAT = "{subtype} ({category}; {name})"
DIAGNOSIS_INSIGHT_NOTE_SEPARATOR = ", "

# Per-node-pool readiness breakdown (`members[].readiness.node_pools`).
POOL_FINDING_KEY = "pool"
POOL_NAME_FIELD = "name"
POOL_VERSION_FIELD = "version"
POOL_LIST_KEYS = ("pools", "pools_crossing", "pools_below_target", "node_pools")
POOL_NAME_KEYS = ("pool", "name")
POOL_TEXT_KEYS = (TEXT_KEY, DETAIL_KEY, REASON_KEY)
POOL_PREFIX = "pool "
POOL_HYPHEN = "-"
POOL_TOKEN_BOUNDARY_FORMAT = r"(?<![A-Za-z0-9_-]){name}(?![A-Za-z0-9_-])"
POOL_EXPLICIT_REF_FORMAT = r"(?:\bpool(?:\(s\))?\s+(?:[A-Za-z0-9_-]+(?:\s*\([^)]*\))?,\s+)*|^(?:[a-z0-9-]+:\s+)?){name}(?![A-Za-z0-9_-])"
POOL_NOTE_SEPARATOR = "; "


# ---------------------------------------------------------------------------- PDBs


def split_items(items: list) -> tuple[list[dict], list[dict]]:
    """(pdbs, workloads) from the mixed `items` of `kubectl get pdb,deploy,statefulset -A`."""
    pdbs, workloads = [], []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        if kind == PDB_KIND:
            pdbs.append(item)
        elif kind in WORKLOAD_KINDS:
            workloads.append(item)
    return pdbs, workloads


def _requirements_hold(selector: dict, labels: dict, *, unevaluable: bool) -> bool:
    """Whether `labels` satisfy a label selector's `matchLabels` and `matchExpressions`;
    `unevaluable` is the answer for a requirement this reader cannot evaluate (not a mapping,
    an operator it does not know). The nil-versus-empty decision is each caller's, because
    policy/v1 and admission read it differently."""
    labels = labels if isinstance(labels, dict) else {}
    for key, value in (selector.get("matchLabels") or {}).items():
        if labels.get(key) != value:
            return False
    for req in selector.get("matchExpressions") or []:
        if not isinstance(req, dict):
            return unevaluable
        key, op, values = req.get("key"), req.get("operator"), req.get("values") or []
        if op == OP_IN:
            if key not in labels or labels[key] not in values:
                return False
        elif op == OP_NOT_IN:
            if key in labels and labels[key] in values:
                return False
        elif op == OP_EXISTS:
            if key not in labels:
                return False
        elif op == OP_DOES_NOT_EXIST:
            if key in labels:
                return False
        else:
            return unevaluable
    return True


def selector_matches(selector, labels: dict) -> bool:
    """policy/v1 semantics: a null selector matches no pod, an empty one every pod."""
    if not isinstance(selector, dict):
        return False
    return _requirements_hold(selector, labels, unevaluable=False)


def _percent(value) -> int | None:
    """`"75%"` -> 75; None for anything that is not a percentage string."""
    if isinstance(value, str) and value.endswith(PERCENT_SUFFIX):
        try:
            return int(value[: -len(PERCENT_SUFFIX)].strip())
        except ValueError:
            return None
    return None


def _integer(value) -> int | None:
    """An int, or a string holding one; None otherwise (booleans excluded)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _round_up(percent: int, total: int) -> int:
    """`ceil(percent * total / 100)`, the disruption controller's rounding for both fields."""
    return -(-percent * total // PERCENT_BASE)


def blocking_field(spec: dict, total_replicas: int) -> str | None:
    """The spec field that blocks every drain of `total_replicas` pods, or None.

    `maxUnavailable` 0 or `0%` allows no disruption at any scale; a positive percentage
    rounds up to at least one pod, so it never blocks. `minAvailable` blocks when it demands
    every expected pod: an integer at or above the total, or a percentage that rounds up to
    the total (`100%` always, `90%` on nine replicas too).
    """
    if "maxUnavailable" in spec:
        value = spec.get("maxUnavailable")
        if _integer(value) == 0 or _percent(value) == 0:
            return FIELD_MAX_UNAVAILABLE.format(value=value)
        return None
    if "minAvailable" in spec:
        value = spec.get("minAvailable")
        as_int = _integer(value)
        if as_int is not None:
            return FIELD_MIN_AVAILABLE_INT.format(value=value, total=total_replicas) if as_int >= total_replicas else None
        as_percent = _percent(value)
        if as_percent is not None:
            healthy = _round_up(as_percent, total_replicas)
            if healthy >= total_replicas:
                return FIELD_MIN_AVAILABLE_PERCENT.format(value=value, healthy=healthy, total=total_replicas)
    return None


def _workload_summary(workload: dict) -> dict:
    meta = workload.get("metadata") or {}
    replicas = _integer((workload.get("spec") or {}).get("replicas"))
    return {
        "kind": workload.get("kind"),
        "namespace": meta.get("namespace", ""),
        "name": meta.get("name", ""),
        "replicas": DEFAULT_REPLICAS if replicas is None else replicas,
    }


def grade_pdbs(pdbs: list[dict], workloads: list[dict]) -> dict:
    """Which PDBs block a node drain, and how many were skipped and why.

    A PDB is matched to the Deployments and StatefulSets in its namespace whose pod-template
    labels satisfy its selector; the replica total of those workloads is what the controller
    expects, and the spec is graded against it (SOP §3.4 decides on the spec, with
    `status.disruptionsAllowed` as corroboration). Skipped and counted rather than graded:
    a PDB whose `status.expectedPods` is 0 or whose matched workloads are all scaled to
    zero (`scaled_to_zero`), one that matches no workload and covers no pod (`orphan`), and
    one that covers pods but matches neither kind read here (`unmatched`), which the caller
    notes rather than grades so a PDB on another controller is never silently ready.
    """
    by_namespace: dict[str, list[dict]] = {}
    for workload in workloads:
        namespace = (workload.get("metadata") or {}).get("namespace", "")
        by_namespace.setdefault(namespace, []).append(workload)

    result = {"blocking": [], "scaled_to_zero": 0, "orphan": 0, "unmatched": 0, "evaluated": 0}
    for pdb in pdbs:
        meta = pdb.get("metadata") or {}
        spec = pdb.get("spec") or {}
        status = pdb.get("status") or {}
        namespace = meta.get("namespace", "")
        matched = [
            _workload_summary(w)
            for w in by_namespace.get(namespace, [])
            if selector_matches(spec.get("selector"), (((w.get("spec") or {}).get("template") or {}).get("metadata") or {}).get("labels"))
        ]
        expected_pods = _integer(status.get("expectedPods"))
        total = sum(w["replicas"] for w in matched)
        if not matched:
            if expected_pods:
                result["unmatched"] += 1
            else:
                result["orphan"] += 1
            continue
        if expected_pods == 0 or total == 0:
            result["scaled_to_zero"] += 1
            continue
        result["evaluated"] += 1
        # The controller counts every pod the selector covers, including pods of a kind
        # not read here (a bare ReplicaSet beside the Deployment); when its count is the
        # larger, that is the total minAvailable is measured against.
        field = blocking_field(spec, max(total, expected_pods or 0))
        if field is None:
            continue
        result["blocking"].append(
            {
                "pdb": PDB_NAME_FORMAT.format(namespace=namespace, name=meta.get("name", "")),
                "namespace": namespace,
                "name": meta.get("name", ""),
                "field": field,
                "workloads": matched,
                "expected_pods": expected_pods,
                "disruptions_allowed": _integer(status.get("disruptionsAllowed")),
            }
        )
    return result


def describe_finding(finding: dict) -> str:
    """`ns/name (maxUnavailable: 0; Deployment ns/web (3 replicas))` for a table cell."""
    workloads = LIST_SEPARATOR.join(WORKLOAD_FORMAT.format(**w) for w in finding["workloads"])
    return f"{finding['pdb']} ({finding['field']}; {workloads})"


# --------------------------------------------------------------------- maintenance


def parse_rfc3339(text) -> datetime | None:
    """An RFC 3339 timestamp as an aware UTC datetime; None when it does not parse."""
    if not isinstance(text, str) or not RFC3339_RE.match(text.strip()):
        return None
    try:
        parsed = datetime.fromisoformat(text.strip().upper())
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc)


def format_instant(when: datetime | None) -> str | None:
    return when.astimezone(timezone.utc).strftime(WINDOW_TIMESTAMP_FORMAT) if when else None


def parse_iso_duration(text) -> timedelta | None:
    """`PT4H0M0S` -> 4 hours; None when it does not parse."""
    if not isinstance(text, str):
        return None
    m = ISO_DURATION_RE.match(text.strip())
    if not m or not any(m.groups()):
        return None
    days, hours, minutes, seconds = m.groups()
    return timedelta(days=int(days or 0), hours=int(hours or 0), minutes=int(minutes or 0), seconds=float(seconds or 0))


def _minor(version: tuple) -> tuple[int, int]:
    return version[0], version[1]


def _components_needing_minor(target, master, pools: list[dict]) -> list[str]:
    """The components for which the upgrade to `target` is a minor upgrade."""
    components = []
    if master is not None and _minor(target) > _minor(master):
        components.append(CONTROL_PLANE_LABEL)
    for pool in pools:
        version = pool.get("parsed")
        if version is not None and _minor(target) > _minor(version):
            components.append(POOL_LABEL.format(name=pool.get("name", "")))
    return components


def _pools_needing_node_upgrade(target, pools: list[dict]) -> list[str]:
    return [pool.get("name", "") for pool in pools if pool.get("parsed") is not None and pool["parsed"] < target]


def evaluate_exclusion(name: str, exclusion: dict, at: datetime, target_text: str | None, target, master, pools: list[dict]) -> dict:
    """One exclusion at `at`: whether it is in effect and whether its scope covers the upgrade.

    `blocks` is True, False, or None when it could not be decided (no target, an unknown
    scope, unparsable times). `pools` carry `name` and `parsed` (a version tuple or None).
    """
    start = parse_rfc3339(exclusion.get("startTime"))
    end = parse_rfc3339(exclusion.get("endTime"))
    scope = (exclusion.get("maintenanceExclusionOptions") or {}).get("scope") or DEFAULT_EXCLUSION_SCOPE
    entry = {
        "name": name,
        "scope": scope,
        "start_time": exclusion.get("startTime"),
        "end_time": exclusion.get("endTime"),
        "in_effect": False,
        "blocks": False,
        "detail": "",
    }
    if start is None or end is None:
        entry["blocks"] = None
        entry["detail"] = EXCLUSION_UNPARSABLE
        return entry
    entry["in_effect"] = start <= at <= end
    if not entry["in_effect"]:
        return entry
    end_text = format_instant(end)
    if scope not in KNOWN_SCOPES:
        entry["blocks"] = None
        entry["detail"] = EXCLUSION_UNKNOWN_SCOPE.format(end=end_text)
        return entry
    if scope == SCOPE_NO_UPGRADES:
        entry["blocks"] = True
        entry["detail"] = EXCLUSION_BLOCKS.format(target=target_text or "?", end=end_text, why=WHY_ANY_UPGRADE)
        return entry
    if target is None:
        entry["blocks"] = None
        entry["detail"] = EXCLUSION_TARGET_UNKNOWN.format(end=end_text)
        return entry
    minor_components = _components_needing_minor(target, master, pools)
    if minor_components:
        entry["blocks"] = True
        why = WHY_MINOR_UPGRADE.format(components=COMPONENT_SEPARATOR.join(minor_components))
        entry["detail"] = EXCLUSION_BLOCKS.format(target=target_text, end=end_text, why=why)
        return entry
    if scope == SCOPE_NO_MINOR_OR_NODE_UPGRADES:
        node_pools = _pools_needing_node_upgrade(target, pools)
        if node_pools:
            entry["blocks"] = True
            why = WHY_NODE_UPGRADE.format(pools=LIST_SEPARATOR.join(node_pools))
            entry["detail"] = EXCLUSION_BLOCKS.format(target=target_text, end=end_text, why=why)
            return entry
    below = (master is not None and master < target) or _pools_needing_node_upgrade(target, pools)
    entry["detail"] = EXCLUSION_NOT_APPLICABLE.format(end=end_text, why=WHY_PATCH_ONLY if below else WHY_NOTHING_TO_UPGRADE)
    return entry


def parse_rrule(text) -> dict | None:
    """{"freq": ..., "bydays": [...]} for a supported recurrence; None otherwise."""
    if not isinstance(text, str) or not text.strip():
        return None
    fields = {}
    for part in text.strip().split(RRULE_SEPARATOR):
        if RRULE_KEY_VALUE_SEPARATOR not in part:
            return None
        key, value = part.split(RRULE_KEY_VALUE_SEPARATOR, 1)
        fields[key.strip().upper()] = value.strip().upper()
    if fields.get(RRULE_INTERVAL, RRULE_DEFAULT_INTERVAL) != RRULE_DEFAULT_INTERVAL:
        return None
    freq = fields.get(RRULE_FREQ)
    extra_keys = set(fields) - {RRULE_FREQ, RRULE_BYDAY, RRULE_INTERVAL}
    if extra_keys:
        return None
    if freq == RRULE_DAILY:
        return {"freq": RRULE_DAILY, "bydays": []} if RRULE_BYDAY not in fields else None
    if freq == RRULE_WEEKLY:
        bydays = [d for d in fields.get(RRULE_BYDAY, "").split(BYDAY_SEPARATOR) if d]
        if any(d not in WEEKDAYS for d in bydays):
            return None
        return {"freq": RRULE_WEEKLY, "bydays": bydays}
    return None


def _occurrences(first_start: datetime, bydays: list[str], at: datetime, duration: timedelta) -> list[datetime]:
    """Window starts around `at`: every day, or every listed weekday, at `first_start`'s time."""
    weekday_indexes = {WEEKDAYS.index(d) for d in bydays} if bydays else set(range(DAYS_PER_WEEK))
    lower = at - OCCURRENCE_HORIZON - duration
    upper = at + OCCURRENCE_HORIZON
    starts = []
    day = lower.date()
    while day <= upper.date():
        if day.weekday() in weekday_indexes:
            start = datetime.combine(day, first_start.timetz())
            if start >= first_start:
                starts.append(start)
        day += timedelta(days=1)
    return starts


def _window_state(starts: list[datetime], duration: timedelta, at: datetime, first_start: datetime) -> dict:
    """Open or closed at `at`, when it closes, and the next start after `at`.

    The starts cover one week either side of `at`; a window whose first occurrence is
    further out than that has that occurrence as its next opening.
    """
    open_until = None
    for start in starts:
        if start <= at < start + duration:
            open_until = start + duration
            break
    next_opening = min((s for s in starts if s > at), default=None)
    if next_opening is None and first_start > at:
        next_opening = first_start
    return {
        "state": WINDOW_OPEN if open_until else WINDOW_CLOSED,
        "closes_at": format_instant(open_until),
        "next_opening": format_instant(next_opening),
    }


def evaluate_window(window: dict, at: datetime) -> dict:
    """The maintenance window's kind and its state at `at`.

    Handles `dailyMaintenanceWindow` (a four-hour window at a UTC time of day) and
    `recurringWindow` with `FREQ=DAILY` or `FREQ=WEEKLY[;BYDAY=...]`, whose first
    occurrence and length come from its `window`. Anything else is `not evaluated`.
    """
    daily = (window or {}).get("dailyMaintenanceWindow")
    recurring = (window or {}).get("recurringWindow")
    result = {"kind": WINDOW_NONE, "recurrence": None, "state": WINDOW_NONE, "closes_at": None, "next_opening": None, "detail": ""}
    if isinstance(daily, dict):
        result["kind"] = WINDOW_DAILY
        try:
            start_time = datetime.strptime(str(daily.get("startTime", "")), DAILY_START_FORMAT).time()
        except ValueError:
            result["state"] = WINDOW_NOT_EVALUATED
            result["detail"] = f"daily window start {daily.get('startTime')!r} unparsable"
            return result
        duration = parse_iso_duration(daily.get("duration")) or timedelta(hours=DAILY_WINDOW_HOURS)
        first = datetime.combine(at.date() - OCCURRENCE_HORIZON, time(start_time.hour, start_time.minute, tzinfo=timezone.utc))
        result.update(_window_state(_occurrences(first, [], at, duration), duration, at, first))
        result["detail"] = f"daily at {start_time.strftime(DAILY_START_FORMAT)}Z for {int(duration.total_seconds() // SECONDS_PER_HOUR)}h"
        return result
    if isinstance(recurring, dict):
        result["kind"] = WINDOW_RECURRING
        result["recurrence"] = recurring.get("recurrence")
        rule = parse_rrule(recurring.get("recurrence"))
        span = recurring.get("window") or {}
        start = parse_rfc3339(span.get("startTime"))
        end = parse_rfc3339(span.get("endTime"))
        if rule is None or start is None or end is None or end <= start:
            result["state"] = WINDOW_NOT_EVALUATED
            result["detail"] = f"recurrence {recurring.get('recurrence')!r} not evaluated; only FREQ=DAILY and FREQ=WEEKLY[;BYDAY=...] are"
            return result
        duration = end - start
        # RFC 5545: a WEEKLY rule with no BYDAY recurs on DTSTART's weekday, not every day.
        bydays = rule["bydays"] or ([WEEKDAYS[start.weekday()]] if rule["freq"] == RRULE_WEEKLY else [])
        result.update(_window_state(_occurrences(start, bydays, at, duration), duration, at, start))
        days = LIST_SEPARATOR.join(bydays) if bydays else RRULE_DAILY.lower()
        result["detail"] = f"{days} from {start.strftime(DAILY_START_FORMAT)}Z for {int(duration.total_seconds() // SECONDS_PER_HOUR)}h"
        return result
    result["detail"] = "no maintenance window; automatic upgrades may start at any hour"
    return result


def evaluate_maintenance(policy: dict | None, at: datetime, target_text: str | None, target, master, pools: list[dict]) -> dict:
    """Every exclusion and the window of one cluster's `maintenancePolicy`, at `at`."""
    window = (policy or {}).get("window") or {}
    exclusions = window.get("maintenanceExclusions") or {}
    entries = [
        evaluate_exclusion(name, exclusion if isinstance(exclusion, dict) else {}, at, target_text, target, master, pools)
        for name, exclusion in sorted(exclusions.items())
    ]
    return {
        "exclusions": entries,
        "blocking_exclusions": [e["name"] for e in entries if e["blocks"] is True],
        "undecided_exclusions": [e["name"] for e in entries if e["blocks"] is None],
        "window": evaluate_window(window, at),
    }


# ---------------------------------------------------------------------------- skew


def evaluate_skew(target, pools: list[dict], autopilot: bool) -> dict:
    """Per pool, how many minors it trails the target control plane, and whether that blocks.

    `pools` carry `name`, `version` and `parsed`. Not applicable on Autopilot, where Google
    owns the pools; not evaluated without a target.
    """
    if autopilot:
        return {"applicable": False, "reason": SKEW_AUTOPILOT_REASON, "pools": [], "blocking": [], "at_ceiling": [], "unknown": []}
    if target is None:
        return {"applicable": True, "reason": SKEW_NO_TARGET_REASON, "pools": [], "blocking": [], "at_ceiling": [], "unknown": [p.get("name", "") for p in pools]}
    graded = []
    for pool in pools:
        version = pool.get("parsed")
        entry = {"name": pool.get("name", ""), "version": pool.get("version"), "minors_behind_target": None, "verdict": SKEW_UNKNOWN, "detail": ""}
        if version is None:
            entry["detail"] = f"version {pool.get('version')!r} unparsable"
        elif version[0] != target[0]:
            entry["verdict"] = SKEW_BLOCKS
            entry["detail"] = SKEW_MAJOR_DIFFERS
        else:
            behind = target[1] - version[1]
            entry["minors_behind_target"] = behind
            if behind > SKEW_CEILING_MINORS:
                entry["verdict"] = SKEW_BLOCKS
                entry["detail"] = f"{behind} minors behind the target control plane; more than {SKEW_CEILING_MINORS} blocks the control-plane upgrade until the pool moves"
            elif behind == SKEW_CEILING_MINORS:
                entry["verdict"] = SKEW_AT_CEILING
                entry["detail"] = f"{behind} minors behind the target control plane, at the skew ceiling; the next minor is blocked until the pool moves"
            else:
                entry["verdict"] = SKEW_OK
        graded.append(entry)
    return {
        "applicable": True,
        "reason": None,
        "pools": graded,
        "blocking": [p["name"] for p in graded if p["verdict"] == SKEW_BLOCKS],
        "at_ceiling": [p["name"] for p in graded if p["verdict"] == SKEW_AT_CEILING],
        "unknown": [p["name"] for p in graded if p["verdict"] == SKEW_UNKNOWN],
    }


# ---------------------------------------------------------------------- webhooks


def split_webhook_items(items: list) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    """(webhook configurations, Services, EndpointSlices, Namespaces) from a mixed `items` list."""
    configs, services, slices, namespaces = [], [], [], []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        if kind in WEBHOOK_CONFIG_KINDS:
            configs.append(item)
        elif kind == SERVICE_KIND:
            services.append(item)
        elif kind == ENDPOINTSLICE_KIND:
            slices.append(item)
        elif kind == NAMESPACE_KIND:
            namespaces.append(item)
    return configs, services, slices, namespaces


def _named(items: list[dict], namespace: str, name: str) -> dict | None:
    for item in items:
        meta = item.get("metadata") or {}
        if meta.get("namespace") == namespace and meta.get("name") == name:
            return item
    return None


def backend_problem(service_ref: dict, services: list[dict], slices: list[dict]) -> str | None:
    """Why the API server cannot reach this webhook's Service, or None when it can.

    The Service must exist and carry a port equal to the webhook's port; the ready count is
    over the endpoints of the Service's EndpointSlices whose port has that Service port's
    name (an unnamed single port matches an unnamed slice port)."""
    namespace, name = service_ref.get("namespace", ""), service_ref.get("name", "")
    label = WEBHOOK_SERVICE_FORMAT.format(namespace=namespace, name=name)
    port = service_ref.get("port") or DEFAULT_WEBHOOK_PORT
    service = _named(services, namespace, name)
    if service is None:
        return BACKEND_NO_SERVICE.format(service=label)
    service_ports = [p for p in (service.get("spec") or {}).get("ports") or [] if isinstance(p, dict) and p.get("port") == port]
    if not service_ports:
        return BACKEND_NO_PORT.format(service=label, port=port)
    port_name = service_ports[0].get("name") or ""
    ready = 0
    for slice_ in slices:
        meta = slice_.get("metadata") or {}
        if meta.get("namespace") != namespace or (meta.get("labels") or {}).get(SERVICE_NAME_LABEL) != name:
            continue
        if not any(isinstance(p, dict) and (p.get("name") or "") == port_name for p in slice_.get("ports") or []):
            continue
        for endpoint in slice_.get("endpoints") or []:
            if isinstance(endpoint, dict) and (endpoint.get("conditions") or {}).get("ready") is not False:
                ready += 1
    if not ready:
        return BACKEND_NO_ENDPOINTS.format(service=label, port=port)
    return None


def _resource_matches(spec: str, target: str) -> bool:
    """RuleWithOperations `resources` semantics, written as the API server's matcher is
    (`splitResource`, then two comparisons): the spec's resource is `*` or the target's, and
    its subresource is `*` or the target's, where no `/` means an empty subresource. So `*`
    is every resource but no subresource, `*/*` every resource and subresource, `pods/*` pods
    together with every subresource of pods (a `*` subresource also matches a request that
    has none, so `leases/*` reaches the lease writes a kubelet heartbeat makes), and `pods/`
    is `pods`, as the API admits and reads it. Two comparisons leave no spelling to diverge
    on."""
    resource, _, sub = target.partition("/")
    spec_resource, _, spec_sub = spec.partition("/")
    return spec_resource in (resource, WILDCARD) and spec_sub in (sub, WILDCARD)


def _rule_reaches(rule: dict, group: str, version: str | None, resource: str, operation: str, scope: str) -> bool:
    """Whether one rule matches one write, as the API server's matcher reads it; with
    `version` None the rule's `apiVersions` is not read."""
    rule_scope = rule.get("scope") or SCOPE_ANY
    if rule_scope not in (SCOPE_ANY, scope):
        return False
    if not ({WILDCARD, group} & set(rule.get("apiGroups") or [])):
        return False
    if version is not None and not ({WILDCARD, version} & set(rule.get("apiVersions") or [])):
        return False
    if not ({WILDCARD, operation} & set(rule.get("operations") or [])):
        return False
    return any(isinstance(spec, str) and _resource_matches(spec, resource) for spec in rule.get("resources") or [])


def _rules(hook: dict) -> list[dict]:
    return [rule for rule in hook.get("rules") or [] if isinstance(rule, dict)]


def _upgrade_path_labels(rules: list[dict], *, read_version: bool) -> list[str]:
    matched = []
    for group, version, resource, operation, scope in UPGRADE_PATH_TARGETS:
        if any(_rule_reaches(rule, group, version if read_version else None, resource, operation, scope) for rule in rules):
            matched.append(UPGRADE_PATH_LABEL.format(operation=operation, resource=resource))
    return matched


def upgrade_path_matches(hook: dict) -> list[str]:
    """The operations a node upgrade needs that this webhook's rules can match, as labels."""
    return _upgrade_path_labels(_rules(hook), read_version=True)


def namespace_selector_reaches(hook: dict, labels: dict) -> bool:
    """Whether the webhook's `namespaceSelector` admits a namespace carrying `labels`, as
    admission reads it: absent or empty admits every namespace, and a requirement this reader
    cannot evaluate counts as admitting, which errs toward naming the webhook. The caller
    passes the namespace's labels as the read returned them (`bootstrap_namespace_labels`), so
    an exemption an operator added to the namespace (`DoesNotExist` on a label it carries) reads
    as not admitting and a label it carries reads as admitting, as admission reads both."""
    selector = hook.get("namespaceSelector")
    if not isinstance(selector, dict) or not selector:
        return True
    return _requirements_hold(selector, labels, unevaluable=True)


def bootstrap_namespace_labels(namespaces: list[dict] | None) -> dict[str, dict]:
    """Each bootstrap-policy namespace's labels, from the Namespace objects the read returned,
    keyed by name: what the `namespaceSelector` is judged on. A namespace the read did not
    return is judged on its default `kubernetes.io/metadata.name` label alone, the one label
    every namespace carries, which is also set here on a read namespace that lacks it."""
    read: dict[str, dict] = {}
    for item in namespaces or []:
        metadata = item.get("metadata") if isinstance(item, dict) else None
        metadata = metadata if isinstance(metadata, dict) else {}
        name = metadata.get("name")
        if name in BOOTSTRAP_POLICY_NAMESPACES:
            labels = metadata.get("labels")
            read[name] = {**(labels if isinstance(labels, dict) else {}), NAMESPACE_NAME_LABEL: name}
    return {name: read.get(name, {NAMESPACE_NAME_LABEL: name}) for name in BOOTSTRAP_POLICY_NAMESPACES}


def bootstrap_namespaces_admitted(hook: dict, namespace_labels: dict[str, dict] | None = None) -> list[str]:
    """The bootstrap-policy namespaces this webhook's `namespaceSelector` admits, judged on
    `namespace_labels` (`bootstrap_namespace_labels`; the default labels when None), in
    `BOOTSTRAP_POLICY_NAMESPACES` order; empty when it admits neither."""
    labels = namespace_labels or bootstrap_namespace_labels(None)
    return [name for name in BOOTSTRAP_POLICY_NAMESPACES if namespace_selector_reaches(hook, labels[name])]


def _kube_system_labels(rules: list[dict], namespaces: list[str], *, read_version: bool) -> list[str]:
    """The namespaced bootstrap writes `rules` reach, labelled with `namespaces` when the selector
    admits any, and without a namespace clause when it admits none (a pinned write's label)."""
    matched = []
    for group, version, resource, operation, scope in CONTROL_PLANE_KUBE_SYSTEM_WRITES:
        if any(_rule_reaches(rule, group, version if read_version else None, resource, operation, scope) for rule in rules):
            matched.append(KUBE_SYSTEM_WRITE_LABEL.format(operation=operation, resource=resource, namespaces=NAMESPACE_JOIN.join(namespaces))
                           if namespaces else BOOTSTRAP_WRITE_LABEL.format(operation=operation, resource=resource))
    return matched


def _cluster_write_labels(rules: list[dict], *, read_version: bool) -> list[str]:
    matched = []
    for group, version, resource, operation, scope in CONTROL_PLANE_CLUSTER_WRITES:
        if any(_rule_reaches(rule, group, version if read_version else None, resource, operation, scope) for rule in rules):
            matched.append(UPGRADE_PATH_LABEL.format(operation=operation, resource=resource))
    return matched


def kube_system_write_matches(hook: dict, namespace_labels: dict[str, dict] | None = None) -> list[str]:
    """The control plane's own bootstrap-policy writes this webhook can match, as labels: the
    cluster-scoped rows (`CONTROL_PLANE_CLUSTER_WRITES`) whatever its `namespaceSelector` says,
    and the `kube-system`/`kube-public` rows (`CONTROL_PLANE_KUBE_SYSTEM_WRITES`) when the
    selector admits either namespace on the labels read for it (`namespace_labels`), each at
    the served version."""
    rules = _rules(hook)
    labels = _cluster_write_labels(rules, read_version=True)
    admitted = bootstrap_namespaces_admitted(hook, namespace_labels)
    if admitted:
        labels += _kube_system_labels(rules, admitted, read_version=True)
    return labels


def _resource_parent(spec: str) -> str:
    """The resource a spelling names, without its subresource: `pods/exec` and `pods/*` are
    served under `pods`' group-version, so the served version of the parent is theirs."""
    return spec.partition("/")[0]


def _graded_resources(targets: tuple) -> set[tuple[str, str]]:
    """(group, resource) for every graded row, the subresource dropped."""
    return {(group, _resource_parent(resource)) for group, _, resource, _, _ in targets}


def _graded_groups(targets: tuple) -> set[str]:
    return {group for group, _, _, _, _ in targets}


def _graded_resource_names(targets: tuple) -> set[str]:
    return {_resource_parent(resource) for _, _, resource, _, _ in targets}


def _pinned_resource_labels(rules: list[dict], targets: tuple) -> tuple[list[str], list[str]]:
    """What a pinned rule names when no graded row carries its operations or scope, labelled at
    the resource, since the served version is the resource's and not the row's: (the pairs the
    server serves, pinned to a version it does not; the pairs it serves at no version). A
    subresource is labelled by its parent, whose group-version it is served under. A pair the
    rule spells that is not a graded pair (`policy/pods`, a group and a resource each graded but
    not together) is one the server does not serve at all, labelled with its group always named,
    so every pinned rule has a label and the cell says, truly, why the server sends it nothing."""
    served: list[str] = []
    unserved: list[str] = []
    graded_pairs = _graded_resources(targets)
    for rule in rules:
        if any(_rule_reaches(rule, group, None, resource, operation, scope) for group, _, resource, operation, scope in targets):
            continue
        for group in rule.get("apiGroups") or []:
            for spec in rule.get("resources") or []:
                if not isinstance(spec, str):
                    continue
                parent = _resource_parent(spec)
                if (group, parent) in graded_pairs:
                    template = PINNED_CORE_RESOURCE_LABEL if group == GROUP_CORE else PINNED_RESOURCE_LABEL
                    label, labels = template.format(resource=parent, group=group), served
                else:
                    label, labels = UNSERVED_PAIR_LABEL.format(resource=parent, group=group or RULE_CORE_GROUP_NAME), unserved
                if label not in labels:
                    labels.append(label)
    return served, unserved


def _pinned_labels(rules: list[dict], hook: dict, namespace_labels: dict[str, dict] | None = None) -> tuple[list[str], list[str]]:
    """(the graded writes `rules` name only at a version the server does not serve, labelled; the
    pairs they spell that the server serves at no version). A namespaced bootstrap write carries
    the namespaces the selector admits, or no namespace clause when it admits neither, since what
    the server serves does not depend on the selector; a rule whose operations reach no graded row
    is labelled at the resource, or as an unserved pair."""
    served, unserved = _pinned_resource_labels(rules, GRADED_TARGETS)
    return (_upgrade_path_labels(rules, read_version=False) + _cluster_write_labels(rules, read_version=False)
            + _kube_system_labels(rules, bootstrap_namespaces_admitted(hook, namespace_labels), read_version=False)
            + served), unserved


def _rule_version_pinned(rule: dict, targets: tuple) -> bool:
    """Whether the server sends this rule nothing because of its `apiVersions`: every resource
    it names is a graded one, which the server serves at `VERSION_V1` alone, and the rule names
    neither `*` nor that version. A spelling is read by the resource it names (`pods/`, `pods/*`
    and `pods/exec` are `pods`, served under its group-version), and the rule's operations and
    scope are not read, since what the server serves does not depend on them. The groups and the
    resources are judged separately rather than as pairs: a rule naming two groups and a resource
    from each also names the pairs that do not exist (`policy/pods`), which the server sends
    nothing for either, and every graded resource lives in one graded group (pinned by a test),
    so a named pair that exists is graded. A wildcard group, a spelling naming every resource
    (`*`, `*/*`, `*/status`) or a group or resource off the lists, whose served versions this
    rule does not know, is not pinned. Decided per rule, so a webhook that pairs a pinned rule
    with a live one is described as failing the live rule's requests, not as sent nothing."""
    if {WILDCARD, VERSION_V1} & set(rule.get("apiVersions") or []):
        return False
    groups = rule.get("apiGroups") or []
    specs = [spec for spec in rule.get("resources") or [] if isinstance(spec, str)]
    if not groups or not specs or WILDCARD in groups or any(_resource_parent(spec) == WILDCARD for spec in specs):
        return False
    return (all(group in _graded_groups(targets) for group in groups)
            and all(_resource_parent(spec) in _graded_resource_names(targets) for spec in specs))


def _rule_served_class(rule: dict, targets: tuple) -> str:
    """What the server serves this rule, read from its `apiVersions` against the graded lists.
    `RULE_LIVE`: it carries `*` or `VERSION_V1`, so a dead backend fails now every request the
    server sends it; whether the server serves an off-list resource at all (a CRD removed with
    its controller, `policy/v1 podsecuritypolicies`) is not this reader's to say, and the cell
    claims no more than that. `RULE_PINNED`: every resource it names is graded and the version is
    one the server does not serve (`_rule_version_pinned`), so the server sends it nothing.
    `RULE_UNKNOWN`: an unserved version on a resource, group or wildcard off the lists, whose
    served versions this reader does not know, so the cell asserts no failure for it. A rule
    with no `apiVersions` at all, which the API refuses, reads as the first two read it."""
    versions = set(rule.get("apiVersions") or [])
    if {WILDCARD, VERSION_V1} & versions:
        return RULE_LIVE
    if _rule_version_pinned(rule, targets):
        return RULE_PINNED
    return RULE_UNKNOWN if versions else RULE_LIVE


def gke_system_crd_applies(master: tuple | None, target: tuple | None) -> bool:
    """Whether the cluster runs or upgrades to GKE >= 1.35 (where GKE installs
    and watches `capacitybuffers.autoscaling.x-k8s.io`)."""
    return (master is not None and _minor(master) >= GKE_SYSTEM_CRD_MIN_MINOR) or (
        target is not None and _minor(target) >= GKE_SYSTEM_CRD_MIN_MINOR
    )


def crd_is_established(crd: dict | None) -> bool:
    """Whether a CustomResourceDefinition object reports condition Established=True."""
    if not isinstance(crd, dict):
        return False
    conditions = (crd.get("status") or {}).get("conditions") or []
    return any(
        isinstance(cond, dict)
        and cond.get("type") == CRD_CONDITION_ESTABLISHED
        and cond.get("status") == CRD_CONDITION_TRUE
        for cond in conditions
    )


def is_gke_managed_webhook(config: dict) -> bool:
    """Whether a webhook configuration carries GKE's own add-on label or component annotation."""
    meta = config.get("metadata") if isinstance(config, dict) else None
    meta = meta if isinstance(meta, dict) else {}
    labels = meta.get("labels") if isinstance(meta.get("labels"), dict) else {}
    annotations = meta.get("annotations") if isinstance(meta.get("annotations"), dict) else {}
    return SYSTEM_CRD_ADDON_LABEL in labels or bool(annotations.get(SYSTEM_CRD_GKE_COMPONENT_ANNOTATION))


def _rule_write_ops(rule: dict) -> list[str]:
    ops = set(rule.get("operations") or [])
    if WILDCARD in ops:
        return list(SYSTEM_CRD_WRITE_OPERATIONS)
    return [op for op in SYSTEM_CRD_WRITE_OPERATIONS if op in ops]


def system_crd_write_matches(hook: dict, namespace_labels: dict[str, dict] | None = None) -> list[str]:
    """The GKE 1.35+ system CRD writes this webhook's rules can intercept, as labels.

    Checks:
    1. Cluster-scoped `apiextensions.k8s.io/v1` `customresourcedefinitions` CREATE/UPDATE
       writes, regardless of `namespaceSelector` (admission matches cluster-scoped objects
       before evaluating `namespaceSelector`).
    2. Namespaced `autoscaling.x-k8s.io` `capacitybuffers` CREATE/UPDATE writes (at
       `v1beta1`, `v1`, or `*`) when `namespaceSelector` admits `kube-system`.
    3. Write rules targeting `*.gke.io` groups, or wildcard-resource write rules targeting
       other `*.x-k8s.io` groups, when cluster-scoped or when `namespaceSelector` admits
       `kube-system`.

    `objectSelector` and `matchConditions` are not evaluated, matching `upgrade_readiness.py`'s
    webhook rule convention.
    """
    rules = _rules(hook)
    labels = namespace_labels or bootstrap_namespace_labels(None)
    reaches_kube_system = namespace_selector_reaches(hook, labels[KUBE_SYSTEM_NAMESPACE])
    matched: list[str] = []

    def _add(label: str) -> None:
        if label not in matched:
            matched.append(label)

    for group, version, resource, operation, scope in SYSTEM_CRD_CLUSTER_WRITES:
        if any(_rule_reaches(rule, group, version, resource, operation, scope) for rule in rules):
            _add(SYSTEM_CRD_MATCH_LABEL.format(operation=operation, resource=resource, group=group))

    if reaches_kube_system:
        for operation in SYSTEM_CRD_WRITE_OPERATIONS:
            if any(
                _rule_reaches(rule, GROUP_AUTOSCALING_XK8S, version, RESOURCE_CAPACITYBUFFERS, operation, SCOPE_NAMESPACED)
                for rule in rules
                for version in SYSTEM_CRD_CAPACITYBUFFER_VERSIONS
            ):
                _add(
                    SYSTEM_CRD_MATCH_LABEL.format(
                        operation=operation, resource=RESOURCE_CAPACITYBUFFERS, group=GROUP_AUTOSCALING_XK8S
                    )
                )

    for rule in rules:
        ops = _rule_write_ops(rule)
        if not ops:
            continue
        rule_scope = rule.get("scope") or SCOPE_ANY
        if rule_scope != SCOPE_CLUSTER and not reaches_kube_system:
            continue
        specs = [spec for spec in rule.get("resources") or [] if isinstance(spec, str) and spec]
        if not specs:
            continue
        has_wildcard_resource = any(_resource_parent(spec) == WILDCARD for spec in specs)
        ops_text = RULE_OPERATION_JOIN.join(ops)
        resources_text = RULE_RESOURCE_JOIN.join(specs)
        for group in rule.get("apiGroups") or []:
            if not isinstance(group, str) or group in (WILDCARD, GROUP_APIEXTENSIONS, GROUP_AUTOSCALING_XK8S):
                continue
            if group.endswith(GROUP_SUFFIX_GKE_IO):
                _add(SYSTEM_CRD_RULE_LABEL.format(operations=ops_text, resources=resources_text, group=group))
            elif group.endswith(GROUP_SUFFIX_XK8S_IO) and has_wildcard_resource:
                _add(SYSTEM_CRD_RULE_LABEL.format(operations=ops_text, resources=resources_text, group=group))

    return matched


def grade_system_crd_webhooks(
    configs: list[dict],
    services: list[dict],
    slices: list[dict],
    namespaces: list[dict] | None = None,
    *,
    crd_established: bool | None = None,
    crd_present: bool | None = None,
) -> list[dict]:
    """Fail-closed Service-backed webhooks that can block GKE 1.35+ system CRDs, plus an
    unestablished `capacitybuffers.autoscaling.x-k8s.io` CRD when present.

    Returns one finding per offending webhook configuration (`ValidatingWebhookConfiguration/<name>`
    or `MutatingWebhookConfiguration/<name>`), graded `critical` when any matching webhook's
    backend Service is unreachable or `crd_established` is False, and `major` when its backend
    is reachable and the CRD is established (or not yet expected pre-1.35.2). Skips fail-open
    webhooks, URL-backed webhooks, webhooks with no rules, and GKE-managed add-on configurations.
    """
    namespace_labels = bootstrap_namespace_labels(namespaces)
    findings: list[dict] = []
    for config in configs:
        if not isinstance(config, dict) or is_gke_managed_webhook(config):
            continue
        config_kind = config.get("kind") or ""
        config_name = (config.get("metadata") or {}).get("name", "")
        if not config_kind or not config_name:
            continue
        hook_entries: list[dict] = []
        lines: list[str] = []
        any_unreachable = False
        for hook in config.get("webhooks") or []:
            if not isinstance(hook, dict):
                continue
            if hook.get("failurePolicy", FAILURE_POLICY_FAIL) != FAILURE_POLICY_FAIL:
                continue
            service_ref = (hook.get("clientConfig") or {}).get("service")
            if not isinstance(service_ref, dict):
                continue
            if not _rules(hook):
                continue
            matches = system_crd_write_matches(hook, namespace_labels)
            if not matches:
                continue
            service_label = WEBHOOK_SERVICE_FORMAT.format(
                namespace=service_ref.get("namespace", ""), name=service_ref.get("name", "")
            )
            problem = backend_problem(service_ref, services, slices)
            if problem is not None:
                any_unreachable = True
                lines.append(
                    SYSTEM_CRD_HOOK_UNREACHABLE_FORMAT.format(
                        name=hook.get("name", ""), problem=problem, matches=LIST_SEPARATOR.join(matches)
                    )
                )
            else:
                lines.append(
                    SYSTEM_CRD_HOOK_REACHABLE_FORMAT.format(
                        name=hook.get("name", ""), service=service_label, matches=LIST_SEPARATOR.join(matches)
                    )
                )
            hook_entries.append(
                {
                    "name": hook.get("name", ""),
                    "service": service_label,
                    "backend_problem": problem,
                    "matches": matches,
                }
            )
        if not hook_entries:
            continue
        severity = (
            SYSTEM_CRD_SEVERITY_CRITICAL
            if any_unreachable or crd_established is False
            else SYSTEM_CRD_SEVERITY_MAJOR
        )
        excerpt = SYSTEM_CRD_HOOK_JOIN.join(lines)
        if crd_established is False:
            excerpt += SYSTEM_CRD_ABSENT_SUFFIX if crd_present is False else SYSTEM_CRD_UNESTABLISHED_SUFFIX
        findings.append(
            {
                "object": SYSTEM_CRD_OBJECT_FORMAT.format(kind=config_kind, name=config_name),
                "config_kind": config_kind,
                "config": config_name,
                "severity": severity,
                "backend_unreachable": any_unreachable,
                "crd_established": crd_established,
                "hooks": hook_entries,
                "excerpt": excerpt,
            }
        )
    if not findings and crd_present is True and crd_established is False:
        findings.append(
            {
                "object": SYSTEM_CRD_OBJECT_FORMAT.format(kind=CRD_KIND, name=CAPACITY_BUFFER_CRD_NAME),
                "config_kind": CRD_KIND,
                "config": CAPACITY_BUFFER_CRD_NAME,
                "severity": SYSTEM_CRD_SEVERITY_CRITICAL,
                "backend_unreachable": False,
                "crd_established": False,
                "hooks": [],
                "excerpt": SYSTEM_CRD_UNESTABLISHED_EXCERPT,
            }
        )
    return sorted(findings, key=lambda item: item["object"])


def grade_webhooks(
    configs: list[dict],
    services: list[dict],
    slices: list[dict],
    namespaces: list[dict] | None = None,
    *,
    system_crd_applies: bool = False,
) -> dict:
    """Fail-closed webhooks whose backend is unreachable, split by whether they break an upgrade.

    `blocking`: the webhook's rules can match a write in `UPGRADE_PATH_TARGETS`, one the
    drain or the node join makes and does not proceed without, so the upgrade cannot
    complete while its backend is down; or its rules match a bootstrap write a new master's
    start-up reconciles and fatals without: a ClusterRole or ClusterRoleBinding write whatever
    the `namespaceSelector` says (`CONTROL_PLANE_CLUSTER_WRITES`), or a Role or RoleBinding
    write in `kube-system` or `kube-public` when the selector admits that namespace
    (`CONTROL_PLANE_KUBE_SYSTEM_WRITES`), so the control-plane upgrade cannot complete either;
    or, when `system_crd_applies` is True (cluster running or upgrading to GKE >= 1.35) and
    the configuration is not a GKE-managed add-on, its rules match a GKE 1.35+ system CRD
    write (`system_crd_write_matches`).
    `outage`: the backend is unreachable but the rules match none of those; the member is not graded on it, with
    what it does match named so the operator can judge it, because the list is what this
    rule knows of the path, not a proof of safety. Each rule of a finding, blocking or outage, is
    classed by what the server serves it (`_rule_served_class`): `live_rules` fail their requests now,
    `pinned_rules` (their writes in `version_pinned`, and in `unserved_pairs` any pair they
    spell that the server serves at no version) name graded resources only at a version the
    server does not serve, so it sends them nothing, and `unknown_rules` are at an unserved
    version on a resource off the graded lists, which this reader cannot place; the cell says
    each for the rules it has and asserts a failure now for the live rules alone. `namespaces`
    are the Namespace objects read, whose labels the `namespaceSelector` is judged on for
    `kube-system` and `kube-public` (`bootstrap_namespace_labels`).
    `answered`: the fail-closed webhooks whose backend this read found reachable, by the
    identity keys of a finding and nothing else, so a reader can name every webhook whose
    backend was checked; `evaluated` counts the three lists together.
    Fail-open webhooks are counted
    (`fail_open`), and so are fail-closed webhooks with a URL backend (`url_backends`),
    which nothing read here can check, and fail-closed webhooks with no `rules` (`no_rules`),
    which match no request: the server never calls such a webhook, so a dead backend behind
    it fails nothing now and blocks nothing (a policy engine's configuration before any policy
    selects a resource is the usual shape).
    """
    result = {"blocking": [], "outage": [], "answered": [], "evaluated": 0, "fail_open": 0, "url_backends": 0, "no_rules": 0}
    namespace_labels = bootstrap_namespace_labels(namespaces)
    for config in configs:
        config_kind = config.get("kind")
        config_name = (config.get("metadata") or {}).get("name", "")
        managed_addon = is_gke_managed_webhook(config)
        for hook in config.get("webhooks") or []:
            if not isinstance(hook, dict):
                continue
            if hook.get("failurePolicy", FAILURE_POLICY_FAIL) != FAILURE_POLICY_FAIL:
                result["fail_open"] += 1
                continue
            service_ref = (hook.get("clientConfig") or {}).get("service")
            if not isinstance(service_ref, dict):
                result["url_backends"] += 1
                continue
            if not _rules(hook):
                result["no_rules"] += 1
                continue
            result["evaluated"] += 1
            identity = {
                "webhook": WEBHOOK_NAME_FORMAT.format(config=config_name, webhook=hook.get("name", "")),
                "config_kind": config_kind,
                "config": config_name,
                "name": hook.get("name", ""),
                "service": WEBHOOK_SERVICE_FORMAT.format(namespace=service_ref.get("namespace", ""), name=service_ref.get("name", "")),
            }
            reason = backend_problem(service_ref, services, slices)
            if reason is None:
                result["answered"].append(identity)
                continue
            crd_matches = system_crd_write_matches(hook, namespace_labels) if (system_crd_applies and not managed_addon) else []
            matches = upgrade_path_matches(hook) + kube_system_write_matches(hook, namespace_labels) + crd_matches
            # Every rule is classed by what the server serves it, whichever bucket the finding
            # lands in: the cell describes a blocking webhook by the path writes it matches and an
            # outage one by its classes, and the record says of each rule what is true of it.
            live, pinned, unknown = [], [], []
            for rule in _rules(hook):
                served = _rule_served_class(rule, GRADED_TARGETS)
                (live if served == RULE_LIVE else pinned if served == RULE_PINNED else unknown).append(rule)
            version_pinned, unserved_pairs = _pinned_labels(pinned, hook, namespace_labels)
            finding = {
                **identity,
                "reason": reason,
                "upgrade_path": matches,
                "system_crd_matches": crd_matches,
                "version_pinned": version_pinned,
                "unserved_pairs": unserved_pairs,
                "rules": describe_rules(hook),
                "pinned_rules": [describe_rule(rule) for rule in pinned],
                "unknown_rules": [describe_rule(rule) for rule in unknown],
                "live_rules": [describe_rule(rule) for rule in live],
            }
            result["blocking" if matches else "outage"].append(finding)
    return result


def describe_rule(rule: dict) -> str:
    """One rule as `OP/OP resource,resource[ in group,group][ at version,version]`, so a cell
    that says the webhook is outside the upgrade's path also says what it does match, and at
    which versions when the rule pins them."""
    operations = RULE_OPERATION_JOIN.join(str(o) for o in rule.get("operations") or [])
    resources = RULE_RESOURCE_JOIN.join(str(r) for r in rule.get("resources") or [])
    text = RULE_FORMAT.format(operations=operations, resources=resources).strip()
    groups = [str(g) for g in rule.get("apiGroups") or []]
    if any(groups):
        text = RULE_GROUP_FORMAT.format(rule=text, groups=RULE_RESOURCE_JOIN.join(g or RULE_CORE_GROUP_NAME for g in groups))
    versions = [str(v) for v in rule.get("apiVersions") or []]
    if versions and versions != [WILDCARD]:
        text = RULE_VERSIONS_FORMAT.format(rule=text, versions=RULE_RESOURCE_JOIN.join(versions))
    return text


def describe_rules(hook: dict) -> list[str]:
    """Each of the webhook's rules, as `describe_rule` renders it."""
    return [describe_rule(rule) for rule in _rules(hook)]


def _pinned_reasons(finding: dict) -> str:
    """Why the server sends the finding's pinned rules nothing, one clause per kind of pair they
    name: the served pairs pinned to an unserved version (`version_pinned`) and the pairs served
    at no version (`unserved_pairs`); every pinned rule has a label in one list or the other."""
    served = finding.get("version_pinned") or []
    unserved = finding.get("unserved_pairs") or []
    reasons = []
    if served:
        reasons.append(PINNED_SERVED_REASON.format(pinned=LIST_SEPARATOR.join(served), served=VERSION_V1))
    if unserved:
        reasons.append(PINNED_UNSERVED_REASON.format(unserved=LIST_SEPARATOR.join(unserved)))
    return REASON_JOIN.join(reasons)


def describe_webhook_finding(finding: dict) -> str:
    """The cell for one finding: a blocking webhook names the path writes it matches; an outage
    webhook whose every rule is pinned is told the server sends it nothing; any other outage
    webhook gets one clause per class of rule it carries, a failure now asserted for the live
    rules alone."""
    rules = LIST_SEPARATOR.join(finding.get("rules") or []) or RULE_NONE
    live = finding.get("live_rules") or []
    pinned = finding.get("pinned_rules") or []
    unknown = finding.get("unknown_rules") or []
    reasons = _pinned_reasons(finding)
    if finding["upgrade_path"]:
        matches = LIST_SEPARATOR.join(finding["upgrade_path"])
    elif pinned and not live and not unknown:
        matches = WEBHOOK_PINNED_MATCHES.format(rules=rules, reasons=reasons)
    else:
        verdicts = []
        if live:
            verdicts.append(RULES_LIVE_ALL if not (pinned or unknown) else RULES_LIVE_SOME.format(live=LIST_SEPARATOR.join(live)))
        if pinned:
            verdicts.append(RULES_PINNED_SOME.format(reasons=reasons, pinned_rules=LIST_SEPARATOR.join(pinned)))
        if unknown:
            verdicts.append(RULES_UNKNOWN_ALL if not (live or pinned) else RULES_UNKNOWN_SOME.format(unknown=LIST_SEPARATOR.join(unknown)))
        matches = WEBHOOK_OFF_PATH_MATCHES.format(rules=rules, verdicts=VERDICT_JOIN.join(verdicts))
    return WEBHOOK_FINDING_FORMAT.format(webhook=finding["webhook"], config_kind=finding["config_kind"], reason=finding["reason"], matches=matches)


# --------------------------------------------------------------------- extra rules


class RuleDefect(TypeError):
    """A rule's result, or the audit-log cache as the rule left it, does not meet the contract:
    raised by the fold's own probes (`_rule_result`, `_unknown_entry`) with the defect as its
    text, and recorded by the fold as that text, not as the rule raising, which it did not."""


def _unknown_entry(item, rule_id: str, entry, can_block: bool, holds=None) -> dict:
    """One `unknown` entry as the JSON carries it: a dict with `reason` (whole), the rule's
    id and entry, whether the rule could have blocked, the moves its mechanism holds when the
    module declares them (`holds`), and the `text` the note column prints,
    the reason on one line of at most NOTE_EXCERPT_CHARS. `item` is a non-empty string or a
    dict whose `reason` or `detail` is one; anything else raises `RuleDefect`, the shape
    defect the fold records as the rule's `unknown`."""
    if isinstance(item, dict):
        out = dict(item)
        reason = next((out[key] for key in (REASON_KEY, DETAIL_KEY) if isinstance(out.get(key), str) and out[key].strip()), None)
        if reason is None:
            raise RuleDefect(UNKNOWN_WITHOUT_REASON.format(keys=sorted(str(key) for key in out)))
    elif isinstance(item, str):
        if not item.strip():  # named as what it is, not as "str, not a string"
            raise RuleDefect(UNKNOWN_EMPTY_TEXT)
        out, reason = {}, item
    else:
        raise RuleDefect(UNKNOWN_ENTRY_NOT_TEXT.format(type=type(item).__name__))
    out[REASON_KEY] = reason
    out[RULE_KEY] = rule_id
    out[ENTRY_KEY] = entry
    out[CAN_BLOCK_KEY] = can_block
    if holds is not None:
        out[HOLDS_KEY] = list(holds)
    out[TEXT_KEY] = RULE_PREFIX_FORMAT.format(rule=rule_id, text=readiness_rules.one_line(reason, readiness_rules.NOTE_EXCERPT_CHARS))
    return out


def _rule_result(rule, rule_id: str, entry, can_block: bool, holds, cluster: dict, member: dict, read, target, context: dict) -> dict:
    """One rule's result checked against the contract and in the form the fold emits: every
    key a list, every blocker and risk a dict copied before it is stamped (so a rule's own
    objects are never changed or re-attributed) carrying a one-line string `text` (the
    rule's `describe`, unless the rule set it), its `rule` and `entry` (and, on a blocker,
    `holds` when the module declares `HOLDS`), every note a string
    prefixed with the rule's id, a blocker from a rule that cannot block kept as a risk with
    a note, every `unknown` entry in the dict form `_unknown_entry` gives, and the whole, as
    it will be written, a JSON value; and the audit-log cache, the one thing the report reads
    that a rule may write, as `audit_log.read` leaves it. Raises `RuleDefect` naming a shape
    the contract forbids or the cache damage, and lets through whatever the rule raises; the
    caller records the first as that defect and the second as the rule raising, either as the
    rule's `unknown`."""
    snapshot = audit_log.cache_snapshot(context)
    try:
        result = rule.evaluate(*_rule_arguments(cluster, member, read, target, context))
    finally:  # on the raising path too: the raising rule is the one charged, and the next rule reads a sound cache; neither call raises
        damage = audit_log.cache_damage(context, snapshot)
        if damage is not None:
            audit_log.cache_restore(context, snapshot)
    if damage is not None:
        raise RuleDefect(CACHE_DEFECT_REASON.format(defect=damage))
    if result is None:
        result = {}
    if not isinstance(result, dict):
        raise RuleDefect(RESULT_NOT_A_DICT.format(type=type(result).__name__))
    foreign = sorted(str(key) for key in result if key not in RULE_RESULT_KEYS)
    if foreign:
        raise RuleDefect(RESULT_UNKNOWN_KEY.format(keys=foreign, expected=list(RULE_RESULT_KEYS)))
    out = {}
    for key in RULE_RESULT_KEYS:
        value = result.get(key)
        if value is None:
            value = []
        if not isinstance(value, list):
            raise RuleDefect(RESULT_KEY_NOT_A_LIST.format(key=key, type=type(value).__name__))
        out[key] = list(value)
    for kind in ("blocking", "risks"):
        stamped = []
        for finding in out[kind]:
            if not isinstance(finding, dict):
                raise RuleDefect(FINDING_NOT_A_DICT.format(kind=kind, type=type(finding).__name__))
            finding = dict(finding)
            if TEXT_KEY not in finding:
                finding[TEXT_KEY] = rule.describe(finding)
            if not isinstance(finding[TEXT_KEY], str):
                raise RuleDefect(FINDING_TEXT_NOT_TEXT.format(kind=kind, type=type(finding[TEXT_KEY]).__name__))
            if not finding[TEXT_KEY].strip():
                raise RuleDefect(FINDING_TEXT_BLANK.format(kind=kind))
            finding[TEXT_KEY] = readiness_rules.one_line(finding[TEXT_KEY])
            finding[RULE_KEY] = rule_id
            finding[ENTRY_KEY] = entry
            if kind == "blocking" and holds is not None:
                finding[HOLDS_KEY] = list(holds)
            stamped.append(finding)
        out[kind] = stamped
    for note in out["notes"]:
        if not isinstance(note, str):
            raise RuleDefect(NOTE_NOT_TEXT.format(type=type(note).__name__))
        if not note.strip():
            raise RuleDefect(NOTE_BLANK)
    if not can_block and out["blocking"]:
        for demoted in out["blocking"]:  # re-graded under whichever word it carries, so the JSON never carries a risk that says it blocks
            if GRADE_KEY in demoted:
                demoted[GRADE_KEY] = readiness_rules.GRADE_RISK
            if TIER_KEY in demoted:
                demoted[TIER_KEY] = finding_tiers.TIER_RISK
        out["risks"] = out["blocking"] + out["risks"]
        out["blocking"] = []
        out["notes"].append(DEMOTED_BLOCKER_NOTE)
    out["unknown"] = [_unknown_entry(item, rule_id, entry, can_block, holds) for item in out["unknown"]]
    out["notes"] = [RULE_PREFIX_FORMAT.format(rule=rule_id, text=readiness_rules.one_line(note)) for note in out["notes"]]
    try:
        json.dumps(out, allow_nan=False)
    except (TypeError, ValueError) as e:
        raise RuleDefect(RESULT_NOT_JSON.format(error=e)) from e
    except readiness_rules.NOT_A_RULE_DEFECT:
        raise
    except BaseException as e:  # noqa: BLE001 - a value nested past the recursion limit, or one whose encoding raises otherwise, is not JSON either: named as the value's defect, not as the rule raising
        raise RuleDefect(RESULT_NOT_JSON.format(error=readiness_rules.exception_text(e))) from e
    return out


def _rule_arguments(cluster: dict, member: dict, read, target, context: dict) -> tuple:
    """What a rule is handed: `cluster`, `member` and `read` as deep copies, `target` as it
    is (a tuple), and a context whose fleet records (`clusters`, `pools`) are deep copies
    while the runner, the instant and the cache are shared, the cache through
    `audit_log.read`, which hands out copies. A rule's writes to its arguments reach no
    other rule and not the report; the shared cache is the one thing it can damage, and
    the fold holds it to that."""
    own = dict(context)
    for key in (readiness_rules.CONTEXT_CLUSTERS, readiness_rules.CONTEXT_POOLS):
        if key in own:
            own[key] = copy.deepcopy(own[key])
    return copy.deepcopy(cluster), copy.deepcopy(member), copy.deepcopy(read), target, own


def _failed_result(reason: str, rule_id: str, entry, can_block: bool, holds=None) -> dict:
    """The result of a rule that was not evaluated: one `unknown` entry carrying `reason`,
    built from the checked attributes (the module's `HOLDS` among them, when it declared one
    and the reads returned) and a string, so it needs no probe."""
    result = {key: [] for key in RULE_RESULT_KEYS}
    result["unknown"] = [_unknown_entry(reason, rule_id, entry, can_block, holds)]
    return result


def _holds_declared(holds) -> bool:
    """Whether a module's `HOLDS` is a non-empty tuple or list of the moves the contract names."""
    return isinstance(holds, (tuple, list)) and bool(holds) and all(isinstance(move, str) and move in readiness_rules.HOLDS_VALUES for move in holds)


def _rule_attributes(rule) -> tuple[str, object, bool, tuple | None, str | None]:
    """The module's `RULE_ID`, `ENTRY`, `CAN_BLOCK` and `HOLDS`, read and checked before anything
    is derived from them: the id a string (returned as a plain `str`), the entry a JSON value,
    `CAN_BLOCK` a bool, `HOLDS` absent (None) or a non-empty tuple of the moves the contract
    names. The fifth value is None, or the reason the module is not evaluated; then the id is
    the module's name, the entry None, `can_block` True and `holds` None, the conservative
    reading."""
    name = str(getattr(rule, MODULE_NAME_ATTRIBUTE, rule))
    rule_id = getattr(rule, RULE_ID_ATTRIBUTE, name)
    entry = getattr(rule, ENTRY_ATTRIBUTE, None)
    can_block = getattr(rule, CAN_BLOCK_ATTRIBUTE, True)
    holds = getattr(rule, HOLDS_ATTRIBUTE, None)
    checks = (
        (RULE_ID_ATTRIBUTE, rule_id, EXPECTED_STRING, isinstance(rule_id, str)),
        (CAN_BLOCK_ATTRIBUTE, can_block, EXPECTED_BOOL, isinstance(can_block, bool)),
        (ENTRY_ATTRIBUTE, entry, EXPECTED_JSON, _is_json(entry)),
        (HOLDS_ATTRIBUTE, holds, EXPECTED_HOLDS, holds is None or _holds_declared(holds)),
    )
    for attribute, value, expected, passes in checks:
        if not passes:
            return name, None, True, None, RULE_ATTRIBUTE_REASON.format(attribute=attribute, type=type(value).__name__, expected=expected)
    if not rule_id.strip():  # a blank id would key `rules` and print as nothing in every cell and note
        return name, None, True, None, RULE_ID_BLANK_REASON
    # A plain `str`, whatever subclass the module declared: the id keys `rules` and formats the
    # notes after the fold's guard closes, so a subclass whose `__hash__` raises would leave
    # the fold there. `str()` runs the subclass's `__str__`, inside the guard; one that raises
    # is the module's defect like any other attribute read.
    return str(rule_id), entry, can_block, None if holds is None else tuple(holds), None


def _is_json(value) -> bool:
    try:
        json.dumps(value, allow_nan=False)
    except readiness_rules.NOT_A_RULE_DEFECT:
        raise
    except BaseException:  # noqa: BLE001 - whatever the value refuses with (a RecursionError past the limit, an `items()` that raises), it is not a JSON value
        return False
    return True


def _rule_name(rule) -> str:
    """What names a module whose attribute reads raised: its `__name__`, else `str(rule)`,
    else its type's name when that raises too. Never raises, so the unknown can be keyed."""
    try:
        return str(getattr(rule, MODULE_NAME_ATTRIBUTE, rule))
    except readiness_rules.NOT_A_RULE_DEFECT:
        raise
    except BaseException:  # noqa: BLE001
        return type(rule).__name__


def evaluate_extra_rules(cluster: dict, member: dict, read, target, context: dict, rules: list | None = None) -> dict:
    """Every registered rule (or `rules`) over one member, folded.

    Returns the four result lists joined across rules in registration order, each blocker
    and risk stamped with its `rule`, `entry` and `text`, each `unknown` entry a dict with
    `reason`, `can_block` and the `text` the note column prints, each note prefixed with
    its rule's id; and `rules`, per rule id, the rule's `entry`, `can_block` and a count per
    list, so the findings are serialised once and `rules[id]` counts what the lists carry
    under that id. Each rule is handed its own copies of `cluster`, `member`, `read` and the
    context's fleet records (`_rule_arguments`), so what it writes to them reaches no other
    rule and not the report. A rule that raises (`SystemExit` included; `KeyboardInterrupt` and
    `GeneratorExit` alone pass through), returns a shape the contract forbids, returns a
    value JSON cannot carry, or damages the audit-log cache is one `unknown` entry naming
    what it raised, or the shape, value or damage at fault, never a crash: one rule's defect
    must not hide the others' findings. So is a module whose `RULE_ID` is not
    a string, whose `ENTRY` is not a JSON value or whose `CAN_BLOCK` is not a bool, under
    its module name: the four (`HOLDS` when the module declares it) are checked before anything is derived from them, so the
    fold emits nothing it has not probed or built from checked values. A blocker from a
    rule whose `CAN_BLOCK` is False is kept as a risk, with a note. A second module
    carrying a registered id is not evaluated; it is one `unknown` counted under that id
    with the registered module's `can_block`.
    """
    # One plain dict under the cache key for the whole fold: `read`, the snapshot, the probe and
    # the summary all see it, every rule's shallow copy of the context shares it, and a context
    # built by hand with no cache key, `None` or a mapping of another class there starts from
    # an empty one here rather than being tolerated at each access (a reading rule's result
    # would otherwise land in a dict the fold never sees, read again by the next rule and
    # missing from the member's summary).
    if isinstance(context, dict) and type(context.get(readiness_rules.CONTEXT_CACHE)) is not dict:
        context[readiness_rules.CONTEXT_CACHE] = {}
    folded = {key: [] for key in RULE_RESULT_KEYS}
    folded["rules"] = {}
    for rule in EXTRA_RULES if rules is None else rules:
        # One guard from the attribute reads to the result: nothing between "next module" and
        # "record written" leaves the fold. `rule_id` and `holds` are None inside the guard while
        # the attribute reads have not returned.
        rule_id, holds = None, None
        try:
            rule_id, entry, can_block, holds, defect = _rule_attributes(rule)
            if defect is None and rule_id not in folded["rules"]:
                result = _rule_result(rule, rule_id, entry, can_block, holds, cluster, member, read, target, context)
        except readiness_rules.NOT_A_RULE_DEFECT:
            raise
        except RuleDefect as e:  # the fold's own probe refused the result, or the cache the rule left: named as that defect, the rule having returned
            defect = readiness_rules.one_line(str(e), readiness_rules.ERROR_EXCERPT_CHARS)
        except BaseException as e:  # noqa: BLE001 - a module's defect, in its attributes or its result, SystemExit included, is a reason the verdict is unknown, not a crash
            error = readiness_rules.exception_text(e)  # never raises, and is capped
            if rule_id is None:  # the attribute reads raised: named by what can still be read, with no entry and the conservative `can_block`
                rule_id, entry, can_block, defect = _rule_name(rule), None, True, RULE_ATTRIBUTES_RAISED_REASON.format(error=error)
            else:
                defect = RULE_FAILED_REASON.format(error=error)
        if rule_id in folded["rules"]:  # a second module under a registered id, or a failed one under a name already recorded: not evaluated, one unknown counted under that id
            registered = folded["rules"][rule_id]
            duplicate = _unknown_entry(DUPLICATE_RULE_REASON.format(rule=rule_id), rule_id, registered[ENTRY_KEY], registered[CAN_BLOCK_KEY])
            folded["unknown"].append(duplicate)
            folded["rules"][rule_id]["unknown"] += 1
            continue
        if defect is not None:
            result = _failed_result(defect, rule_id, entry, can_block, holds)  # the module's HOLDS was read before it ran; its unknown says which move it could not grade
        # The record is the checked attributes and counts; the lists are what `_rule_result`
        # probed or `_failed_result` built from checked values: nothing the fold emits
        # reaches the writer unprobed.
        folded["rules"][rule_id] = {ENTRY_KEY: entry, CAN_BLOCK_KEY: can_block, **{key: len(result[key]) for key in RULE_RESULT_KEYS}}
        for key in RULE_RESULT_KEYS:
            folded[key].extend(result[key])
    return folded


def _unknown_moves_verdict(item) -> bool:
    """An `unknown` entry moves the verdict unless its rule declared it cannot block; an
    entry of another shape counts, the conservative reading."""
    return bool(item.get(CAN_BLOCK_KEY, True)) if isinstance(item, dict) else True


# ------------------------------------------------------------------------- verdict


def readiness_status(pdbs: dict | None, webhooks: dict | None, maintenance: dict, skew: dict, target_known: bool, rules: dict | None = None) -> str:
    """`blocked` beats `unknown` beats `ready`: a definite blocker is reported whatever else
    could not be evaluated, and a member is `ready` only when every rule was evaluated.
    `rules` is `evaluate_extra_rules`' result: its `blocking` blocks, an `unknown` entry from
    a rule that can block is unknown, an `unknown` from one that cannot is reported and moves
    nothing, and its `risks` and `notes` never move the verdict."""
    if (pdbs and pdbs["blocking"]) or (webhooks and webhooks["blocking"]) or maintenance["blocking_exclusions"] or skew["blocking"] or (rules and rules["blocking"]):
        return READINESS_BLOCKED
    if pdbs is None or webhooks is None or not target_known or maintenance["undecided_exclusions"] or skew["unknown"]:
        return READINESS_UNKNOWN
    if rules and any(_unknown_moves_verdict(item) for item in rules["unknown"]):
        return READINESS_UNKNOWN
    return READINESS_READY


# ------------------------------------------------------------------ DiagnosisInsight


def classify_diagnosis_insight_category(insight: dict) -> str | None:
    """Category of an active `google.container.DiagnosisInsight`, or None if unrelated.

    Only active webhook, deprecated-API, and node-pool insights are attached as
    upgrade-readiness corroboration; dismissed/accepted insights and unrelated
    subtypes (such as cost or PDB insights) return None.
    """
    if not isinstance(insight, dict):
        return None
    state_info = insight.get("stateInfo")
    state = str(state_info.get("state") or "").upper() if isinstance(state_info, dict) else ""
    if state != DIAGNOSIS_INSIGHT_ACTIVE_STATE:
        return None
    subtype = str(insight.get("insightSubtype") or "").upper()
    content = insight.get("content") if isinstance(insight.get("content"), dict) else {}
    if DIAGNOSIS_WEBHOOK_CONTENT_KEY in content or any(marker in subtype for marker in DIAGNOSIS_WEBHOOK_SUBTYPE_MARKERS):
        return DIAGNOSIS_INSIGHT_CATEGORY_WEBHOOK
    if DIAGNOSIS_DEPRECATED_API_CONTENT_KEY in content:
        return DIAGNOSIS_INSIGHT_CATEGORY_DEPRECATED_API
    if any(marker in subtype for marker in DIAGNOSIS_NODE_POOL_SUBTYPE_MARKERS):
        return DIAGNOSIS_INSIGHT_CATEGORY_NODE_POOL
    if any(marker in subtype for marker in DIAGNOSIS_DEPRECATED_API_SUBTYPE_MARKERS):
        return DIAGNOSIS_INSIGHT_CATEGORY_DEPRECATED_API
    return None


def _diagnosis_insight_clusters(insight: dict) -> set[tuple[str, str]]:
    """Every `(location, cluster_name)` pair named in an insight's targets or content."""
    pairs: set[tuple[str, str]] = set()
    target_resources = insight.get("targetResources")
    if isinstance(target_resources, list):
        for resource in target_resources:
            if isinstance(resource, str):
                match = DIAGNOSIS_CLUSTER_URI_RE.search(resource)
                if match:
                    pairs.add((match.group(1), match.group(2)))
    content = insight.get("content") if isinstance(insight.get("content"), dict) else {}
    target_clusters = content.get("targetClusters")
    if isinstance(target_clusters, list):
        for target in target_clusters:
            if not isinstance(target, dict):
                continue
            uri = target.get("clusterUri")
            if isinstance(uri, str):
                match = DIAGNOSIS_CLUSTER_URI_RE.search(uri)
                if match:
                    pairs.add((match.group(1), match.group(2)))
            loc = str(target.get("location") or "")
            cname = str(target.get("clusterName") or "")
            if cname:
                pairs.add((loc, cname))
    cluster_uri = content.get("clusterUri")
    if isinstance(cluster_uri, str):
        match = DIAGNOSIS_CLUSTER_URI_RE.search(cluster_uri)
        if match:
            pairs.add((match.group(1), match.group(2)))
    return pairs


def _diagnosis_insight_node_pools(insight: dict, location: str, cluster_name: str) -> list[str]:
    """Every node-pool name explicitly targeted on `(location, cluster_name)`, or `[]`."""
    pools: set[str] = set()
    target_resources = insight.get("targetResources")
    if isinstance(target_resources, list):
        for resource in target_resources:
            if not isinstance(resource, str):
                continue
            match = DIAGNOSIS_NODE_POOL_URI_RE.search(resource)
            if match and match.group(2) == cluster_name and (not location or match.group(1) == location):
                pools.add(match.group(3))
    content = insight.get("content") if isinstance(insight.get("content"), dict) else {}
    cluster_uri = content.get("clusterUri")
    if isinstance(cluster_uri, str):
        match = DIAGNOSIS_NODE_POOL_URI_RE.search(cluster_uri)
        if match and match.group(2) == cluster_name and (not location or match.group(1) == location):
            pools.add(match.group(3))
    single_pool = str(content.get("nodePool") or content.get("nodePoolName") or "").strip()
    if single_pool:
        pools.add(single_pool)
    target_pools = content.get("targetNodePools")
    if isinstance(target_pools, list):
        for item in target_pools:
            if isinstance(item, dict):
                name = str(item.get("nodePoolName") or item.get("name") or "").strip()
                if name:
                    pools.add(name)
            elif isinstance(item, str) and item.strip():
                pools.add(item.strip())
    return sorted(pools)


def diagnosis_insight_matches_cluster(insight: dict, location: str, cluster_name: str) -> bool:
    """Whether `insight` targets `(location, cluster_name)`."""
    if not cluster_name:
        return False
    pairs = _diagnosis_insight_clusters(insight)
    return (location, cluster_name) in pairs or ("", cluster_name) in pairs


def extract_cluster_diagnosis_insights(insights: list | None, location: str, cluster_name: str) -> list[dict]:
    """Active webhook, deprecated-API, and node-pool DiagnosisInsights for one cluster.

    Returns a deterministic list sorted by `(category, subtype, insight)` and
    deduplicated by insight resource name.
    """
    if not isinstance(insights, list) or not cluster_name:
        return []
    seen: set[str] = set()
    matched: list[dict] = []
    for raw in insights:
        category = classify_diagnosis_insight_category(raw)
        if category is None or not diagnosis_insight_matches_cluster(raw, location, cluster_name):
            continue
        name = str(raw.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        subtype = str(raw.get("insightSubtype") or "").strip()
        severity = str(raw.get("severity") or "").strip()
        description = readiness_rules.one_line(str(raw.get("description") or ""), DIAGNOSIS_INSIGHT_SUMMARY_MAX_CHARS)
        raw_assoc = raw.get("associatedRecommendations")
        associated = [
            str(entry["recommendation"]).strip()
            for entry in (raw_assoc if isinstance(raw_assoc, list) else [])
            if isinstance(entry, dict) and str(entry.get("recommendation") or "").strip()
        ]
        item: dict[str, object] = {
            "insight": name,
            "subtype": subtype,
            "category": category,
        }
        if severity:
            item["severity"] = severity
        if description:
            item["description"] = description
        if associated:
            item["associated_recommendations"] = associated
        node_pools = _diagnosis_insight_node_pools(raw, location, cluster_name)
        if node_pools:
            item["node_pools"] = node_pools
        matched.append(item)
    matched.sort(key=lambda item: (str(item.get("category") or ""), str(item.get("subtype") or ""), str(item.get("insight") or "")))
    return matched


def format_diagnosis_insight_note(insights: list[dict]) -> str | None:
    """One-line summary of corroborating DiagnosisInsights for `readiness.note`."""
    if not insights:
        return None
    parts = [
        DIAGNOSIS_INSIGHT_NOTE_ITEM_FORMAT.format(
            subtype=item.get("subtype") or item.get("category") or "",
            category=item.get("category") or "",
            name=item.get("insight") or "",
        )
        for item in insights
    ]
    return DIAGNOSIS_INSIGHT_NOTE_PREFIX + DIAGNOSIS_INSIGHT_NOTE_SEPARATOR.join(parts)


# --------------------------------------------------------------- per-pool readiness


def _normalize_pool_name(raw, known_set: set[str]) -> str | None:
    """Resolve `raw` (a pool name or `'pool <name>'`) against `known_set`."""
    if not isinstance(raw, str):
        return None
    candidate = raw.strip()
    if not candidate:
        return None
    if candidate in known_set:
        return candidate
    if candidate.startswith(POOL_PREFIX):
        stripped = candidate[len(POOL_PREFIX) :].strip()
        if stripped in known_set:
            return stripped
    return None


def _finding_pools(entry, known_pools: list[str]) -> list[str]:
    """The cluster node pools `entry` (a finding dict, an unknown dict, or a note string)
    applies to: structured pool fields first (`pool`, `pools`, `pools_crossing`,
    `pools_below_target`, `node_pools`), then token-bounded pool-name mentions in
    `text`, `detail`, `reason` or a note string."""
    if not known_pools:
        return []
    known_set = set(known_pools)
    matched: list[str] = []
    if isinstance(entry, dict):
        single = _normalize_pool_name(entry.get(POOL_FINDING_KEY), known_set)
        if single is not None:
            matched.append(single)
        for key in POOL_LIST_KEYS:
            items = entry.get(key)
            if not isinstance(items, (list, tuple)):
                continue
            for item in items:
                if isinstance(item, dict):
                    for subkey in POOL_NAME_KEYS:
                        norm = _normalize_pool_name(item.get(subkey), known_set)
                        if norm is not None:
                            if norm not in matched:
                                matched.append(norm)
                            break
                else:
                    norm = _normalize_pool_name(item, known_set)
                    if norm is not None and norm not in matched:
                        matched.append(norm)
        if matched:
            return matched
        if POOL_FINDING_KEY in entry and entry.get(POOL_FINDING_KEY) is None:
            return []
        if any(isinstance(entry.get(key), (list, tuple)) and not entry.get(key) for key in POOL_LIST_KEYS):
            return []
        texts = [str(entry[key]) for key in POOL_TEXT_KEYS if isinstance(entry.get(key), str) and entry.get(key)]
    elif isinstance(entry, str):
        texts = [entry]
    else:
        texts = []
    if not texts:
        return []
    for pool_name in known_pools:
        fmt = POOL_TOKEN_BOUNDARY_FORMAT if POOL_HYPHEN in pool_name else POOL_EXPLICIT_REF_FORMAT
        pattern = re.compile(fmt.format(name=re.escape(pool_name)))
        if any(pattern.search(text) for text in texts) and pool_name not in matched:
            matched.append(pool_name)
    return matched


def evaluate_node_pool_readiness(pools: list[dict], skew: dict, rules: dict | None = None) -> list[dict]:
    """Per-node-pool readiness rows (`members[].readiness.node_pools`): one row per pool in
    `pools`, attributing its version skew and any `EXTRA_RULES` blocking, risk, unknown or
    note entries that target that pool."""
    known_pools: list[str] = []
    for pool in pools or []:
        if isinstance(pool, dict):
            name = str(pool.get(POOL_NAME_FIELD) or "")
            if name and name not in known_pools:
                known_pools.append(name)
    skew_dict = skew if isinstance(skew, dict) else {}
    skew_applicable = bool(skew_dict.get("applicable", True))
    skew_reason = skew_dict.get("reason")
    skew_by_pool = {
        str(p.get(POOL_NAME_FIELD) or ""): p
        for p in (skew_dict.get("pools") or [])
        if isinstance(p, dict) and str(p.get(POOL_NAME_FIELD) or "")
    }
    skew_unknown = {str(name) for name in (skew_dict.get("unknown") or []) if name}

    rules_dict = rules if isinstance(rules, dict) else {}
    blocking_by_pool: dict[str, list[dict]] = {name: [] for name in known_pools}
    risks_by_pool: dict[str, list[dict]] = {name: [] for name in known_pools}
    unknown_by_pool: dict[str, list[dict]] = {name: [] for name in known_pools}
    notes_by_pool: dict[str, list[str]] = {name: [] for name in known_pools}

    for item in rules_dict.get("blocking") or []:
        for pool_name in _finding_pools(item, known_pools):
            blocking_by_pool[pool_name].append(item)
    for item in rules_dict.get("risks") or []:
        for pool_name in _finding_pools(item, known_pools):
            risks_by_pool[pool_name].append(item)
    for item in rules_dict.get("unknown") or []:
        for pool_name in _finding_pools(item, known_pools):
            unknown_by_pool[pool_name].append(item)
    for item in rules_dict.get("notes") or []:
        for pool_name in _finding_pools(item, known_pools):
            notes_by_pool[pool_name].append(item)

    rows: list[dict] = []
    for pool in pools or []:
        if not isinstance(pool, dict):
            continue
        name = str(pool.get(POOL_NAME_FIELD) or "")
        version = pool.get(POOL_VERSION_FIELD)
        if not skew_applicable:
            pool_skew = {
                "verdict": SKEW_NOT_APPLICABLE,
                "minors_behind_target": None,
                "detail": str(skew_reason or SKEW_AUTOPILOT_REASON),
            }
        elif name in skew_by_pool:
            raw_skew = skew_by_pool[name]
            pool_skew = {
                "verdict": raw_skew.get("verdict", SKEW_UNKNOWN),
                "minors_behind_target": raw_skew.get("minors_behind_target"),
                "detail": str(raw_skew.get("detail") or ""),
            }
        elif name in skew_unknown or skew_reason:
            pool_skew = {
                "verdict": SKEW_UNKNOWN,
                "minors_behind_target": None,
                "detail": str(skew_reason or ""),
            }
        else:
            pool_skew = {
                "verdict": SKEW_OK,
                "minors_behind_target": 0,
                "detail": "",
            }
        pool_blocking = list(blocking_by_pool.get(name, []))
        pool_risks = list(risks_by_pool.get(name, []))
        pool_unknown = list(unknown_by_pool.get(name, []))
        pool_rule_notes = list(notes_by_pool.get(name, []))
        if pool_skew["verdict"] == SKEW_BLOCKS or pool_blocking:
            pool_status = READINESS_BLOCKED
        elif pool_skew["verdict"] == SKEW_UNKNOWN or any(_unknown_moves_verdict(item) for item in pool_unknown):
            pool_status = READINESS_UNKNOWN
        else:
            pool_status = READINESS_READY
        note_parts = [
            item[TEXT_KEY]
            for item in pool_unknown
            if isinstance(item, dict) and isinstance(item.get(TEXT_KEY), str) and item[TEXT_KEY]
        ] + pool_rule_notes
        rows.append(
            {
                "name": name,
                "version": version,
                "status": pool_status,
                "skew": pool_skew,
                "blocking": pool_blocking,
                "risks": pool_risks,
                "unknown": pool_unknown,
                "notes": pool_rule_notes,
                "note": POOL_NOTE_SEPARATOR.join(n for n in note_parts if n),
            }
        )
    return rows
