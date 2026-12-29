#!/usr/bin/env python3
"""Generates or checks charts/kube-agents/files/footprint.yaml from the operator goldens (#749).

The chart's quota preflight cannot render the operator's pods, so it needs their resource
totals as data. This sums them from the operator's settled golden manifest for the default
example CR (platformagent-settled.yaml: the CR reconciled until the bus is provisioned,
which is when the hermes-bridge container, the provisioning Job and the A2A gateway render;
the first-pass golden, platformagent.yaml, has none of the three) and writes them to a file
the chart reads with `.Files.Get` as `operatorRendered`: the agent pod (with the
hermes-bridge container), the shell sandbox, the credential proxy, the kube proxy, the A2A
stack (NATS, the auth callouts, the verifiers, the A2A gateway and the
provisioning Job) and every claim, the NATS JetStream claims among them. The A2A stack is
required: a golden without it is refused rather than summed to a smaller footprint.

The source is a golden, not a live render and not k8s-operator/config/, so changing the
operator's resources takes two steps in order: re-bless the goldens
(cd k8s-operator && go test ./internal/testing/... -update), then `make chart-sync`.
Syncing first regenerates the old numbers from the stale golden. The golden is written by
k8s-operator/internal/testing/golden_test.go, so ./internal/testing/... is the package to
run: ./internal/controller/... defines an unrelated -update flag of its own, which makes
the wrong command pass while leaving this golden stale.

Verified in CI by `make chart-check`, which runs this with --check.

Exit codes: 0 in sync, _EXIT_DRIFT on a difference, _EXIT_CANNOT_RUN when the generator
could not run (no PyYAML, an unreadable golden, a golden it cannot account for).
"""

import argparse
import difflib
import math
import pathlib
import re
import sys

# `make chart-check` distinguishes these: 1 means the committed file has drifted and the
# fix is to re-sync, anything else means the check could not run and the fix is different.
# Declared above the PyYAML import because a missing dependency has to exit with the
# second of them: an unhandled ImportError exits 1 and is read as drift.
_EXIT_DRIFT = 1
_EXIT_CANNOT_RUN = 2
_UTF8 = "utf-8"

_MISSING_PYYAML = (
    "generate_chart_footprint needs PyYAML: python3 -m pip install pyyaml"
    " (or make test-python-deps)"
)

try:
    import yaml
except ImportError:
    print(_MISSING_PYYAML, file=sys.stderr)
    sys.exit(_EXIT_CANNOT_RUN)

# libyaml's C loader/dumper where PyYAML was built with it; pure-Python fallback otherwise.
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_YAML_DUMPER = getattr(yaml, "CSafeDumper", yaml.SafeDumper)

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_GOLDEN_MANIFEST = (
    _ROOT
    / "k8s-operator"
    / "internal"
    / "testing"
    / "testdata"
    / "platform"
    / "expected"
    / "platformagent-settled.yaml"
)
# The exec tier renders only at a positive spec.deployment.credentialProxy.exec.replicas,
# so the default golden has none; its one-replica golden gives one replica's worth,
# which the quota preflight multiplies by the chart's replica count.
_EXEC_TIER_GOLDEN_MANIFEST = _GOLDEN_MANIFEST.with_name("platformagent-exec-1.yaml")
_FOOTPRINT_FILE = _ROOT / "charts" / "kube-agents" / "files" / "footprint.yaml"
# The session pod (a2a-worker) is created by the A2A gateway at run time, so no golden
# renders one. Its requests and limits reach the gateway as env the operator always
# renders (spec.harness.tuning.sessionResources, resolved), and the cap as
# A2A_MAX_SESSIONS: the settled golden's gateway carries both, so the entry is read
# from there, the source the gateway itself uses. Ephemeral storage is fixed, a
# constant beside the request defaults.
_SESSION_ENV = {
    ("requests", "cpu"): "A2A_SESSION_CPU_REQUEST",
    ("requests", "memory"): "A2A_SESSION_MEMORY_REQUEST",
    ("limits", "cpu"): "A2A_SESSION_CPU_LIMIT",
    ("limits", "memory"): "A2A_SESSION_MEMORY_LIMIT",
}
_MAX_SESSIONS_ENV = "A2A_MAX_SESSIONS"
_SESSION_EPHEMERAL_CONSTANT = "DefaultSessionEphemeralStorage"
# The session pod's memory limit default on a fleet-tier install (#6988:
# KUBEAGENTS_KUBECTL_COST_TIER=fleet), which the default golden doesn't render;
# read from its Go constant, as the ephemeral figure is, for the chart's quota
# preflight to count on such an install.
_SESSION_FLEET_MEMORY_LIMIT_CONSTANT = "DefaultSessionMemoryLimitFleet"
_API_TYPES_DIR = _ROOT / "k8s-operator" / "api" / "v1alpha1"
# The Teams inbound receiver renders only while spec.integration.teams.inbound is
# enabled, so the default golden has none. Its requests and limits are fixed
# constants in the operator, read from the source as the session pod's ephemeral
# storage is; it declares no ephemeral storage. One pod, Recreate, no surge.
_TEAMS_INBOUND_SOURCE = _ROOT / "k8s-operator" / "internal" / "controller" / "platformagent_teams_inbound.go"
_TEAMS_INBOUND_CONSTANTS = {
    ("requests", "cpu"): "teamsInboundCPURequest",
    ("requests", "memory"): "teamsInboundMemoryRequest",
    ("limits", "cpu"): "teamsInboundCPULimit",
    ("limits", "memory"): "teamsInboundMemoryLimit",
}

_HEADER = (
    "# GENERATED by `make chart-sync` — do not edit.\n"
    "# Summed from the operator's settled golden manifest for the default example CR\n"
    "# (k8s-operator/internal/testing/testdata/platform/expected/platformagent-settled.yaml),\n"
    "# not from a live render. Re-bless the goldens before syncing, or this\n"
    "# regenerates the old numbers. See hack/sync-chart-manifests.sh.\n"
)

# Workload and container names in the golden. The generator finds these by name, so a
# rename in the operator surfaces here as a "not found in the golden" error rather than
# as a silently-zero footprint.
_SHELL_WORKLOAD = "platformagent-shell"
_SHELL_CONTAINER = "shell"
_CRED_PROXY_WORKLOAD = "platformagent-credential-proxy"
_CRED_PROXY_CONTAINER = "envoy-credential-proxy"
_EXEC_TIER_WORKLOAD = "platformagent-credential-proxy-exec-tier"
_KUBE_PROXY_WORKLOAD = "platformagent-kube-proxy"
_KUBE_PROXY_CONTAINER = "kube-proxy"
_GATEWAY_WORKLOAD = "platformagent-gateway"
_AGENT_CONTAINER = "platform-agent"
_DASHBOARD_CONTAINER = "platform-agent-dashboard"
_FLUENT_BIT_CONTAINER = "fluent-bit"
_AGENT_API_AUTH_CONTAINER = "agent-api-auth"
_SANDBOX_CLEANUP_CONTAINER = "sandbox-credential-cleanup"
_SANDBOX_SSH_KEY_CONTAINER = "sandbox-ssh-key"
_PREPARE_IMAGE_TREES_CONTAINER = "prepare-image-trees"
# The two claims spec.storage.size sizes: the agent's own data claim, a standalone claim
# named after the golden CR (platformagent), and the shell StatefulSet's data template.
# The chart's preflight moves each of them from the default to the value it is given.
_AGENT_DATA_CLAIM = "platformagent-data"
_SHELL_DATA_CLAIM_TEMPLATE = "data"

# The A2A stack, by footprint key: its workloads (kind, name, the containers each runs),
# the hermes-bridge container in the agent pod, the provisioning Job, and the NATS
# StatefulSet's JetStream claims.
_A2A_NATS = "a2aNats"
_A2A_CALLOUT = "a2aCallout"
_A2A_VERIFIER = "a2aVerifier"
_A2A_GATEWAY = "a2aGateway"
_A2A_DISPATCHER = "a2aDispatcher"
_A2A_MCP = "a2aMcp"
_A2A_PROVISION = "a2aProvision"
_A2A_KV_COMPACT = "a2aKvCompact"
_HERMES_BRIDGE = "hermesBridge"
# The agent container's resources. The preflight counts the bridge at no less than this
# whenever operator.extraEnv sets A2A_BRIDGE_RESOURCES, in any form: it does not
# re-implement the operator's reader (a2aRenderedBridgeResources), so an override it cannot
# read, such as one given by valueFrom, is counted at this stand-in rather than at the
# default it may exceed.
_HERMES_BRIDGE_OVERRIDE_FLOOR = "hermesBridgeOverrideFloor"
_A2A_NATS_WORKLOAD = "platformagent-a2a-nats"
_BRIDGE_CONTAINER = "hermes-bridge"
# The provisioning Job's name carries a hash of the bus config it provisions, so it is
# found by this prefix. It is counted although it runs to completion: the operator runs it
# again whenever its rendered spec changes and about daily once its TTL removes it, with
# the whole stack standing, and quota admission has to have room for it then.
_A2A_PROVISION_JOB_PREFIX = "platformagent-a2a-provision-"
_A2A_PROVISION_CONTAINER = "provision"
# The hourly session-state compact Job, named for the hour (redacted in the golden), so
# found by this prefix. Counted for the provisioning Job's reason: it starts with the whole
# stack standing, its memory limit (768Mi, room for a full bucket's markers) is its own, and
# a quota with no room for it refuses every run, which leaves the bucket to fill.
_A2A_KV_COMPACT_JOB_PREFIX = "platformagent-a2a-kv-compact-"
_A2A_KV_COMPACT_CONTAINER = "kv-compact"
# On an A2A entry: its Deployment rolls with a surge Pod (RollingUpdate), so the
# preflight's remediation patch has to leave room for one of its pods.
_SURGES = "surges"
_STRATEGY_FIELD = "strategy"
_TYPE_FIELD = "type"
_RECREATE = "Recreate"
_ROLLING_UPDATE_FIELD = "rollingUpdate"
_MAX_SURGE_FIELD = "maxSurge"


def _rolls_with_a_surge_pod(doc: dict) -> bool:
    """Whether a Deployment's rollout creates a pod before removing one.

    Recreate never does. RollingUpdate does unless maxSurge is zero; an absent maxSurge is
    the API server's default, 25%, which rounds up to at least one pod.
    """
    strategy = (doc.get(_SPEC_FIELD) or {}).get(_STRATEGY_FIELD) or {}
    if strategy.get(_TYPE_FIELD) == _RECREATE:
        return False
    surge = (strategy.get(_ROLLING_UPDATE_FIELD) or {}).get(_MAX_SURGE_FIELD)
    return str(surge).strip() not in ("0", "0%")

_KIND_STATEFULSET = "StatefulSet"
_KIND_DEPLOYMENT = "Deployment"
_KIND_PVC = "PersistentVolumeClaim"
_KIND_DAEMONSET = "DaemonSet"
_KIND_REPLICASET = "ReplicaSet"
_KIND_REPLICATION_CONTROLLER = "ReplicationController"
_KIND_JOB = "Job"
_KIND_CRON_JOB = "CronJob"
_KIND_POD = "Pod"

# The A2A workloads: footprint key -> (kind, name, the containers its pod runs, summed
# into one entry). The bus pod runs nats-server, its config reloader and its metrics
# exporter.
_A2A_WORKLOADS = {
    _A2A_NATS: (_KIND_STATEFULSET, _A2A_NATS_WORKLOAD, ("nats", "reloader", "nats-exporter")),
    _A2A_CALLOUT: (_KIND_DEPLOYMENT, "platformagent-a2a-callout", ("callout",)),
    _A2A_VERIFIER: (_KIND_DEPLOYMENT, "platformagent-a2a-verifier", ("verifier",)),
    _A2A_GATEWAY: (_KIND_DEPLOYMENT, "platformagent-a2a-gateway", ("gateway",)),
    # On by default; operator.profileDispatcher.enabled=false and
    # operator.mcpServer.enabled=false switch each off, and the preflight then
    # over-counts its one pod.
    _A2A_DISPATCHER: (_KIND_DEPLOYMENT, "platformagent-a2a-dispatcher", ("dispatcher",)),
    _A2A_MCP: (_KIND_DEPLOYMENT, "platformagent-a2a-mcp", ("mcp",)),
}

# Kinds that put pods on a cluster. Every golden document of one of these has to reach the
# footprint or be ignored on purpose; _check_completeness is what enforces that.
_POD_BEARING_KINDS = frozenset(
    {
        _KIND_DEPLOYMENT,
        _KIND_STATEFULSET,
        _KIND_DAEMONSET,
        _KIND_REPLICASET,
        _KIND_REPLICATION_CONTROLLER,
        _KIND_JOB,
        _KIND_CRON_JOB,
        _KIND_POD,
    }
)

_KIND_FIELD = "kind"
_METADATA_FIELD = "metadata"
_SPEC_FIELD = "spec"
_TEMPLATE_FIELD = "template"
_JOB_TEMPLATE_FIELD = "jobTemplate"
_CONTAINERS_FIELD = "containers"
_INIT_CONTAINERS_FIELD = "initContainers"
_NAME_FIELD = "name"
_RESOURCES_FIELD = "resources"
_RESTART_POLICY_FIELD = "restartPolicy"
_VOLUME_CLAIM_TEMPLATES_FIELD = "volumeClaimTemplates"

# On an init container this makes it a native sidecar: it runs for the life of the pod and
# is added to the pod's request rather than only being the floor under it.
_RESTART_POLICY_ALWAYS = "Always"

_DIFF_COMMITTED_LABEL = "committed footprint.yaml"
_DIFF_GENERATED_LABEL = "regenerated from the operator goldens"

_REQUESTS = "requests"
_LIMITS = "limits"
_CPU = "cpu"
_MEMORY = "memory"
_EPHEMERAL_STORAGE = "ephemeral-storage"
_STORAGE = "storage"

_MIB = 1024**2
_GIB = 1024**3
_MILLICORES_PER_CORE = 1000
_MILLI_DIVISOR = 1000
_ZERO_QUANTITY = "0"

_REPLICAS_FIELD = "replicas"

_OPERATOR_RENDERED = "operatorRendered"
_AGENT_POD = "agentPod"
_BASE = "base"
_DASHBOARD = "dashboard"
_SHELL_SANDBOX = "shellSandbox"
_CREDENTIAL_PROXY = "credentialProxy"
_OPERATOR_RENDERED_PER_REPLICA = "operatorRenderedPerReplica"
_CREDENTIAL_PROXY_EXEC_TIER = "credentialProxyExecTier"
_SESSION_POD = "sessionPod"
_TEAMS_INBOUND_RECEIVER = "teamsInboundReceiver"
_MAX_SESSIONS_DEFAULT = "maxSessionsDefault"
_MEMORY_LIMIT_FLEET = "memoryBytesLimitFleet"
_KUBE_PROXY = "kubeProxy"
_STORAGE_SECTION = "storage"
_PERSISTENT_VOLUME_CLAIMS = "persistentVolumeClaims"
_STORAGE_REQUEST = "storageRequest"
_STORAGE_BYTES_REQUEST = "storageBytesRequest"
_DATA_CLAIMS = "dataClaims"
_DATA_CLAIM_REQUEST = "dataClaimRequest"
_DATA_CLAIM_BYTES_REQUEST = "dataClaimBytesRequest"
# The NATS JetStream claims inside the storage totals: how many and how much, so the
# preflight can count one of them under platformAgent.harness.tuning.busReplicas: 1.
_BUS_CLAIMS = "busClaims"
_BUS_CLAIM_REQUEST = "busClaimRequest"
_BUS_CLAIM_BYTES_REQUEST = "busClaimBytesRequest"
_CPU_MILLIS_REQUEST = "cpuMillisRequest"
_CPU_MILLIS_LIMIT = "cpuMillisLimit"
_MEMORY_BYTES_REQUEST = "memoryBytesRequest"
_MEMORY_BYTES_LIMIT = "memoryBytesLimit"
_EPHEMERAL_STORAGE_BYTES_REQUEST = "ephemeralStorageBytesRequest"
_EPHEMERAL_STORAGE_BYTES_LIMIT = "ephemeralStorageBytesLimit"
_PODS = "pods"

_KEY_SEPARATOR = "/"


def _workload_key(kind: str, name: str) -> str:
    """Identify a workload the way the guard's messages and ignore lists name it."""
    return f"{kind}{_KEY_SEPARATOR}{name}"


def _container_key(workload_key: str, container: str) -> str:
    return f"{workload_key}{_KEY_SEPARATOR}{container}"


_SHELL_WORKLOAD_KEY = _workload_key(_KIND_STATEFULSET, _SHELL_WORKLOAD)
_CRED_PROXY_WORKLOAD_KEY = _workload_key(_KIND_DEPLOYMENT, _CRED_PROXY_WORKLOAD)
_KUBE_PROXY_WORKLOAD_KEY = _workload_key(_KIND_DEPLOYMENT, _KUBE_PROXY_WORKLOAD)
_GATEWAY_WORKLOAD_KEY = _workload_key(_KIND_DEPLOYMENT, _GATEWAY_WORKLOAD)

# Pod-bearing workloads the footprint deliberately leaves out, and why. Empty: every
# pod-bearing workload the golden renders is summed. An entry here excludes the workload
# and everything in it, so it needs a reason the release does not pay for those pods.
_IGNORED_WORKLOADS: dict[str, str] = {}

# Containers inside the summed workloads that deliberately do not change the totals, and
# why. A pod's effective request is max(largest init container, sum of the regular and
# sidecar containers), so an ordinary init container only counts when it is larger than
# that sum -- which is the thing to recheck before adding an entry here. _check_completeness
# rechecks only that the container is still an ordinary init container; that it is still
# the smaller of the two is on whoever changes its resources.
_IGNORED_CONTAINERS: dict[str, str] = {
    _container_key(_GATEWAY_WORKLOAD_KEY, _SANDBOX_CLEANUP_CONTAINER): (
        "ordinary init container, requests less than the gateway pod's container sum"
    ),
    _container_key(_GATEWAY_WORKLOAD_KEY, _SANDBOX_SSH_KEY_CONTAINER): (
        "ordinary init container, requests less than the gateway pod's container sum"
    ),
    _container_key(_SHELL_WORKLOAD_KEY, _PREPARE_IMAGE_TREES_CONTAINER): (
        "ordinary init container, requests less than the shell container"
    ),
}

_COMPLETENESS_ADVICE = (
    "Each one is either part of what an install costs or it is not. Sum it into the "
    "footprint as a key under operatorRendered (an A2A workload goes in _A2A_WORKLOADS); "
    "the chart's kube-agents.quotaRequirements template iterates those keys generically. "
    "Or add it to _IGNORED_WORKLOADS or _IGNORED_CONTAINERS in this file with the reason it "
    "does not change the totals. Then run `make chart-sync`."
)

_YAML_STR_TAG = "tag:yaml.org,2002:str"
_DOUBLE_QUOTE = '"'


class _PrettierCompatibleDumper(_YAML_DUMPER):
    """Writes the quote style Prettier normalises to.

    The generated file is a `.yaml` under `charts/`, so the Prettier Check workflow
    formats it like any other. PyYAML single-quotes a string that would otherwise parse
    as something else -- a CPU limit of `1`, an `ephemeral-storage` of `0` -- and Prettier
    rewrites those to double quotes. Emitting single quotes therefore produces a file that
    fails `prettier --check` on the first push, and reformatting the file by hand makes
    `--check` here report drift instead. Emitting what Prettier wants keeps both green.
    """


def _represent_str(dumper, data):
    """Double-quote only what has to be quoted, matching Prettier rather than quoting all."""
    resolved = dumper.resolve(yaml.ScalarNode, data, (True, False))
    style = None if resolved == _YAML_STR_TAG else _DOUBLE_QUOTE
    return dumper.represent_scalar(_YAML_STR_TAG, data, style=style)


_PrettierCompatibleDumper.add_representer(str, _represent_str)

_BINARY_SI_UNITS = {
    "Ki": 1024,
    "Mi": _MIB,
    "Gi": _GIB,
    "Ti": 1024**4,
    "Pi": 1024**5,
    "Ei": 1024**6,
}

_DECIMAL_SI_UNITS = {
    "k": 1000,
    "M": 1000**2,
    "G": 1000**3,
    "T": 1000**4,
    "P": 1000**5,
    "E": 1000**6,
}


def parse_bytes(val: str | int | float) -> int:
    """Parse a Kubernetes memory/storage quantity to integer bytes.

    Reads every form kube-agents.parseBytes reads, including the fractional and exponent
    spellings its regex allows (`1.5Gi`, `1e3`). The two run over the same quantities --
    this generator over the operator golden, the template over the values and the quota it
    writes -- so a form one accepts and the other rejects means `make chart-check` crashes
    on a manifest the chart itself would have rendered.
    """
    if isinstance(val, (int, float)):
        return int(val)
    val = str(val).strip()
    if not val:
        return 0
    if val.endswith("m"):
        return math.ceil(float(val[:-1]) / _MILLI_DIVISOR)
    for unit, mult in _BINARY_SI_UNITS.items():
        if val.endswith(unit):
            return int(float(val[: -len(unit)]) * mult)
    for unit, mult in _DECIMAL_SI_UNITS.items():
        if val.endswith(unit):
            return int(float(val[: -len(unit)]) * mult)
    return int(float(val))


def parse_cpu_millis(val: str | int | float) -> int:
    """Parse a Kubernetes CPU quantity to integer millicores.

    Same contract as parse_bytes: every form kube-agents.parseCpuMillis reads, fractional
    millicores (`500.5m`) among them.
    """
    if isinstance(val, (int, float)):
        return int(float(val) * _MILLICORES_PER_CORE)
    val = str(val).strip()
    if not val:
        return 0
    if val.endswith("m"):
        return int(float(val[:-1]))
    for unit, mult in _DECIMAL_SI_UNITS.items():
        if val.endswith(unit):
            return int(float(val[: -len(unit)]) * mult * _MILLICORES_PER_CORE)
    return int(float(val) * _MILLICORES_PER_CORE)


def format_cpu(millis: int) -> str:
    """Render millicores the way kube-agents.formatCpu does, so the two agree."""
    if millis and millis % _MILLICORES_PER_CORE == 0:
        return str(millis // _MILLICORES_PER_CORE)
    return f"{millis}m"


def format_bytes(num_bytes: int) -> str:
    """Render bytes the way kube-agents.formatBytes does, so the two agree."""
    if num_bytes and num_bytes % _GIB == 0:
        return f"{num_bytes // _GIB}Gi"
    if num_bytes and num_bytes % _MIB == 0:
        return f"{num_bytes // _MIB}Mi"
    return str(num_bytes)


def _declared(val) -> bool:
    """Whether a container declared this quantity at all.

    `if not val` would call a declared `0` absent and fall through to the limit, the same
    trap kube-agents.declaredQuantity avoids on the chart side. A golden written by
    resource.Quantity spells zero as the string `"0"`, which is truthy, so this only bites
    on a hand-edited manifest -- but the two sides have to agree on what "omitted" means.
    """
    return val is not None and str(val).strip() != ""


def _quantity(container: dict, section: str, key: str, parse) -> int:
    resources = container.get(_RESOURCES_FIELD) or {}
    val = (resources.get(section) or {}).get(key)
    if not _declared(val):
        val = _ZERO_QUANTITY
        if section == _REQUESTS:
            # When requests are omitted, Kubernetes defaults the request to match the limit.
            limit = (resources.get(_LIMITS) or {}).get(key)
            if _declared(limit):
                val = limit
    return parse(val)


def _sum_quantity(containers: list, section: str, key: str, parse) -> int:
    return sum(_quantity(c, section, key, parse) for c in containers)


def _workload_entry(containers: list, pods: int = 1, replicas: int = 1) -> dict:
    """Sum a set of co-scheduled containers into one footprint entry.

    Callers pass the regular and native sidecar init containers that contribute to the pod's
    resources; ordinary init containers that run to completion and request less than the
    container sum are excluded before calling.

    When `replicas` is greater than 1 (as read from `spec.replicas`), total pods and resource
    quantities are scaled by `replicas`.
    """
    total_pods = pods * replicas
    req_cpu = _sum_quantity(containers, _REQUESTS, _CPU, parse_cpu_millis) * replicas
    lim_cpu = _sum_quantity(containers, _LIMITS, _CPU, parse_cpu_millis) * replicas
    req_mem = _sum_quantity(containers, _REQUESTS, _MEMORY, parse_bytes) * replicas
    lim_mem = _sum_quantity(containers, _LIMITS, _MEMORY, parse_bytes) * replicas
    req_eph = _sum_quantity(containers, _REQUESTS, _EPHEMERAL_STORAGE, parse_bytes) * replicas
    lim_eph = _sum_quantity(containers, _LIMITS, _EPHEMERAL_STORAGE, parse_bytes) * replicas

    return {
        _REQUESTS: {
            _CPU: format_cpu(req_cpu),
            _MEMORY: format_bytes(req_mem),
            _EPHEMERAL_STORAGE: format_bytes(req_eph),
        },
        _LIMITS: {
            _CPU: format_cpu(lim_cpu),
            _MEMORY: format_bytes(lim_mem),
            _EPHEMERAL_STORAGE: format_bytes(lim_eph),
        },
        _CPU_MILLIS_REQUEST: req_cpu,
        _CPU_MILLIS_LIMIT: lim_cpu,
        _MEMORY_BYTES_REQUEST: req_mem,
        _MEMORY_BYTES_LIMIT: lim_mem,
        _EPHEMERAL_STORAGE_BYTES_REQUEST: req_eph,
        _EPHEMERAL_STORAGE_BYTES_LIMIT: lim_eph,
        _PODS: total_pods,
    }


def _replicas(doc: dict) -> int:
    """Read spec.replicas from a workload document, defaulting to 1."""
    replicas = (doc.get(_SPEC_FIELD) or {}).get(_REPLICAS_FIELD)
    return 1 if replicas is None else int(replicas)


def _pod_spec(doc: dict) -> dict:
    kind = doc.get(_KIND_FIELD)
    spec = doc.get(_SPEC_FIELD) or {}
    if kind == _KIND_POD:
        return spec
    if kind == _KIND_CRON_JOB:
        job_template = spec.get(_JOB_TEMPLATE_FIELD) or {}
        job_spec = job_template.get(_SPEC_FIELD) or {}
        pod_template = job_spec.get(_TEMPLATE_FIELD) or {}
        return pod_template.get(_SPEC_FIELD) or {}
    return (spec.get(_TEMPLATE_FIELD) or {}).get(_SPEC_FIELD) or {}


def _claim_storage(claim: dict) -> int:
    resources = (claim.get(_SPEC_FIELD) or {}).get(_RESOURCES_FIELD) or {}
    return parse_bytes((resources.get(_REQUESTS) or {}).get(_STORAGE, _ZERO_QUANTITY))


def _pod_containers(spec: dict) -> list:
    """Every container in a pod spec, regular and init alike, in declaration order."""
    return list(spec.get(_CONTAINERS_FIELD) or []) + list(
        spec.get(_INIT_CONTAINERS_FIELD) or []
    )


def _describe_container(container: dict) -> str:
    """Name a container and what it asks for, so a guard failure shows its size."""
    name = container.get(_NAME_FIELD)
    cpu = _quantity(container, _REQUESTS, _CPU, parse_cpu_millis)
    memory = _quantity(container, _REQUESTS, _MEMORY, parse_bytes)
    return f"{name!r} (requests {format_cpu(cpu)} cpu, {format_bytes(memory)} memory)"


def _check_completeness(pod_workloads: dict, summed_containers: set) -> None:
    """Fail on anything in the golden that the footprint neither sums nor ignores.

    The generator finds what it sums by name, which makes a rename loud and an addition
    silent: a workload or container the operator started rendering would be missing from
    footprint.yaml, and `make chart-check` would report no drift because nothing looked
    for it. An undercounted footprint is worse than none, because the quota preflight
    passes the install it exists to stop. This is what looks.
    """
    unaccounted = []
    for workload_key, spec in sorted(pod_workloads.items()):
        if workload_key in _IGNORED_WORKLOADS:
            continue
        containers = _pod_containers(spec)
        summed_here = [
            container
            for container in containers
            if _container_key(workload_key, container.get(_NAME_FIELD))
            in summed_containers
        ]
        if not summed_here:
            unaccounted.append(
                f"workload {workload_key} contributes nothing to the footprint"
            )
            continue
        for container in containers:
            key = _container_key(workload_key, container.get(_NAME_FIELD))
            if key in summed_containers:
                continue
            if key in _IGNORED_CONTAINERS:
                # Every reason in _IGNORED_CONTAINERS rests on the container being an
                # ordinary init container, which a pod's request only pays for while it
                # runs. restartPolicy: Always makes it a native sidecar that is added to
                # the sum instead, so the reason no longer holds and the ignore lapses.
                if container.get(_RESTART_POLICY_FIELD) == _RESTART_POLICY_ALWAYS:
                    unaccounted.append(
                        f"container {_describe_container(container)} in {workload_key}"
                        " is ignored as an init container but now restarts Always,"
                        " which counts it toward the pod's request"
                    )
                continue
            unaccounted.append(
                f"container {_describe_container(container)} in {workload_key}"
                " is neither summed nor ignored"
            )
    if unaccounted:
        found = "\n".join(f"  - {item}" for item in unaccounted)
        raise ValueError(
            f"the golden renders pods the footprint does not account for:\n{found}\n"
            f"{_COMPLETENESS_ADVICE}"
        )


def _check_limits(pod_workloads: dict, summed_containers: set) -> None:
    """Fail on a summed container that declares no CPU or memory limit.

    A namespace ResourceQuota on limits.cpu or limits.memory refuses a pod with any
    container that declares no such limit, unless a LimitRange supplies a default. The
    preflight sums an undeclared limit as zero, so it can't see the refusal coming: the
    install passes the render and the pod is then never admitted (#3847).
    Every container the footprint counts has to declare both.
    """
    missing = []
    for workload_key, spec in sorted(pod_workloads.items()):
        for container in _pod_containers(spec):
            if _container_key(workload_key, container.get(_NAME_FIELD)) not in summed_containers:
                continue
            limits = (container.get(_RESOURCES_FIELD) or {}).get(_LIMITS) or {}
            for key in (_CPU, _MEMORY):
                if not _declared(limits.get(key)):
                    missing.append(f"container {container.get(_NAME_FIELD)!r} in {workload_key} declares no {key} limit")
    if missing:
        found = "\n".join(f"  - {item}" for item in missing)
        raise ValueError(
            "the golden renders containers a limits quota would refuse:\n"
            f"{found}\n"
            "Give each a limit in the operator: a namespace ResourceQuota on limits.cpu or"
            " limits.memory refuses a pod with a container that declares none."
        )


def _exec_tier_entry() -> dict:
    """One exec-tier replica's footprint, from the exec tier's one-replica golden."""
    for doc in yaml.load_all(_EXEC_TIER_GOLDEN_MANIFEST.read_text(), Loader=_YAML_LOADER):  # noqa: S506 - CSafeLoader with SafeLoader fallback
        if not doc or doc.get(_KIND_FIELD) != _KIND_DEPLOYMENT:
            continue
        if (doc.get(_METADATA_FIELD) or {}).get(_NAME_FIELD) != _EXEC_TIER_WORKLOAD:
            continue
        containers = _pod_containers(_pod_spec(doc))
        # The entry sums the broker container alone, so anything else the pod runs
        # (a container, or an init container of either kind) would go uncounted.
        # The tier's pod is a copy of the broker's, so a container added there lands
        # here too; fail on it rather than undercount, as _check_completeness does
        # for the default golden.
        others = [c.get(_NAME_FIELD) for c in containers if c.get(_NAME_FIELD) != _CRED_PROXY_CONTAINER]
        if others:
            raise ValueError(
                f"{_EXEC_TIER_WORKLOAD} in {_EXEC_TIER_GOLDEN_MANIFEST.name} runs containers"
                f" the exec tier's footprint does not sum: {others}. {_COMPLETENESS_ADVICE}"
            )
        for container in containers:
            if container.get(_NAME_FIELD) == _CRED_PROXY_CONTAINER:
                return _workload_entry([container], pods=1)
        raise ValueError(
            f"container {_CRED_PROXY_CONTAINER!r} not found in {_EXEC_TIER_WORKLOAD}"
            f" in {_EXEC_TIER_GOLDEN_MANIFEST.name}"
        )
    raise ValueError(f"{_EXEC_TIER_WORKLOAD} not found in {_EXEC_TIER_GOLDEN_MANIFEST.name}")


def _api_constant(name: str, what: str, api_dir: pathlib.Path) -> str:
    """A string constant from the operator's API package, or a ValueError naming what it sizes."""
    pattern = re.compile(name + r'\s*=\s*"([^"]+)"')
    for path in sorted(api_dir.glob("*.go")):
        match = pattern.search(path.read_text())
        if match:
            return match.group(1)
    raise ValueError(f"{name} not found under {api_dir}: {what} cannot be counted")


def _session_ephemeral_storage(api_dir: pathlib.Path = _API_TYPES_DIR) -> str:
    """The session pod's fixed ephemeral-storage figure, from its Go constant."""
    return _api_constant(_SESSION_EPHEMERAL_CONSTANT, "the session pod's ephemeral storage", api_dir)


def _session_fleet_memory_limit(api_dir: pathlib.Path = _API_TYPES_DIR) -> str:
    """The session pod's memory limit default on a fleet-tier install, from its Go constant."""
    return _api_constant(
        _SESSION_FLEET_MEMORY_LIMIT_CONSTANT, "the session pod's memory limit on a fleet-tier install", api_dir
    )


def _teams_inbound_entry(source: pathlib.Path = _TEAMS_INBOUND_SOURCE) -> dict:
    """One Teams inbound receiver pod's footprint, from the operator's fixed constants."""
    text = source.read_text()
    resources: dict = {_REQUESTS: {}, _LIMITS: {}}
    for (section, key), name in _TEAMS_INBOUND_CONSTANTS.items():
        match = re.search(name + r'\s*=\s*"([^"]+)"', text)
        if not match:
            raise ValueError(
                f"{name} not found in {source.name}: the Teams inbound receiver cannot be"
                " counted"
            )
        resources[section][key] = match.group(1)
    return _workload_entry([{_NAME_FIELD: "teams-inbound", "resources": resources}], pods=1)


def _session_pod_entry(docs: list, ephemeral: str) -> dict:
    """One session pod's footprint and the default cap, from the gateway's env."""
    for doc in docs:
        if not doc or doc.get(_KIND_FIELD) != _KIND_DEPLOYMENT:
            continue
        if (doc.get(_METADATA_FIELD) or {}).get(_NAME_FIELD) != _A2A_WORKLOADS[_A2A_GATEWAY][1]:
            continue
        gateway = next(
            (c for c in _pod_containers(_pod_spec(doc)) if c.get(_NAME_FIELD) == _A2A_WORKLOADS[_A2A_GATEWAY][2][0]),
            None,
        )
        if gateway is None:
            break
        env = {}
        for var in gateway.get("env") or []:
            if "value" in var:
                env[var.get(_NAME_FIELD)] = var["value"]
        missing = [name for name in [*_SESSION_ENV.values(), _MAX_SESSIONS_ENV] if name not in env]
        if missing:
            raise ValueError(
                f"the A2A gateway in {_GOLDEN_MANIFEST.name} carries no {', '.join(missing)}:"
                " the session pod cannot be sized. Re-bless the goldens after the operator"
                " renders the session env."
            )
        resources = {_REQUESTS: {_EPHEMERAL_STORAGE: ephemeral}, _LIMITS: {_EPHEMERAL_STORAGE: ephemeral}}
        for (section, key), name in _SESSION_ENV.items():
            resources[section][key] = env[name]
        entry = _workload_entry([{_NAME_FIELD: "worker", "resources": resources}], pods=1)
        entry[_MAX_SESSIONS_DEFAULT] = int(env[_MAX_SESSIONS_ENV])
        # The limit a fleet-tier install's session pod defaults to in place of
        # memoryBytesLimit; the chart's quota preflight picks it by the tier
        # platformAgent.deployment.env names.
        entry[_MEMORY_LIMIT_FLEET] = parse_bytes(_session_fleet_memory_limit())
        return entry
    raise ValueError(f"the A2A gateway's container not found in {_GOLDEN_MANIFEST.name}")


def extract_footprint() -> dict:
    """Extract operator-rendered resource requirements from the golden."""
    return _extract(_GOLDEN_MANIFEST)


def _extract(golden: pathlib.Path) -> dict:
    """Sum one golden: the agent pod and its sidecars, the operator's other workloads, the
    A2A stack, and every claim."""
    if not golden.is_file():
        raise FileNotFoundError(f"Golden manifest missing: {golden}")

    docs = list(yaml.load_all(golden.read_text(), Loader=_YAML_LOADER))  # noqa: S506 - CSafeLoader with SafeLoader fallback

    shell_containers = {}
    cred_proxy_containers = {}
    kube_proxy_containers = {}
    gateway_containers = {}
    gateway_init_containers = {}
    shell_replicas = 1
    cred_proxy_replicas = 1
    kube_proxy_replicas = 1
    gateway_replicas = 1
    # Every pod-bearing document, summed or not, for _check_completeness below.
    pod_workloads = {}
    pvc_count = 0
    storage_bytes = 0
    # The size of each claim spec.storage.size sizes, one entry per claim, so the check
    # below can refuse a golden where the two claims differ or one of them is gone.
    data_claim_bytes = []
    # The A2A workloads by footprint key, as (containers by name, replicas, workload key,
    # whether its rollout surges).
    a2a_found = {}
    a2a_keys = {
        _workload_key(kind, name): key for key, (kind, name, _) in _A2A_WORKLOADS.items()
    }
    provision_jobs = []
    kv_compact_jobs = []
    nats_claims = 0
    nats_storage_bytes = 0

    for doc in docs:
        if not doc or not isinstance(doc, dict):
            continue
        kind = doc.get(_KIND_FIELD)
        name = (doc.get(_METADATA_FIELD) or {}).get(_NAME_FIELD)
        workload_key = _workload_key(kind, name)
        if workload_key in _IGNORED_WORKLOADS:
            continue
        spec = _pod_spec(doc)

        if kind == _KIND_PVC:
            # Standalone claims: one object each, and they do not scale with replicas.
            pvc_count += 1
            storage_bytes += _claim_storage(doc)
            if name == _AGENT_DATA_CLAIM:
                data_claim_bytes.append(_claim_storage(doc))
            continue

        if kind in _POD_BEARING_KINDS:
            pod_workloads[workload_key] = spec

        if workload_key in a2a_keys:
            a2a_found[a2a_keys[workload_key]] = (
                {c.get(_NAME_FIELD): c for c in spec.get(_CONTAINERS_FIELD, [])},
                _replicas(doc),
                workload_key,
                # A StatefulSet deletes before it creates.
                kind == _KIND_DEPLOYMENT and _rolls_with_a_surge_pod(doc),
            )
        if kind == _KIND_JOB and str(name).startswith(_A2A_PROVISION_JOB_PREFIX):
            provision_jobs.append(
                ({c.get(_NAME_FIELD): c for c in spec.get(_CONTAINERS_FIELD, [])}, workload_key)
            )
        if kind == _KIND_JOB and str(name).startswith(_A2A_KV_COMPACT_JOB_PREFIX):
            kv_compact_jobs.append(
                ({c.get(_NAME_FIELD): c for c in spec.get(_CONTAINERS_FIELD, [])}, workload_key)
            )

        if kind == _KIND_STATEFULSET and name == _SHELL_WORKLOAD:
            shell_containers = {
                c.get(_NAME_FIELD): c for c in spec.get(_CONTAINERS_FIELD, [])
            }
            shell_replicas = _replicas(doc)
        elif kind == _KIND_DEPLOYMENT and name == _CRED_PROXY_WORKLOAD:
            cred_proxy_containers = {
                c.get(_NAME_FIELD): c for c in spec.get(_CONTAINERS_FIELD, [])
            }
            cred_proxy_replicas = _replicas(doc)
        elif kind == _KIND_DEPLOYMENT and name == _KUBE_PROXY_WORKLOAD:
            kube_proxy_containers = {
                c.get(_NAME_FIELD): c for c in spec.get(_CONTAINERS_FIELD, [])
            }
            kube_proxy_replicas = _replicas(doc)
        elif kind == _KIND_DEPLOYMENT and name == _GATEWAY_WORKLOAD:
            gateway_containers = {
                c.get(_NAME_FIELD): c for c in spec.get(_CONTAINERS_FIELD, [])
            }
            gateway_init_containers = {
                c.get(_NAME_FIELD): c for c in spec.get(_INIT_CONTAINERS_FIELD, [])
            }
            gateway_replicas = _replicas(doc)

        if kind == _KIND_STATEFULSET:
            # A StatefulSet's volumeClaimTemplates become one claim per replica.
            replicas = _replicas(doc)
            for claim in (doc.get(_SPEC_FIELD) or {}).get(_VOLUME_CLAIM_TEMPLATES_FIELD) or []:
                pvc_count += replicas
                storage_bytes += _claim_storage(claim) * replicas
                if name == _A2A_NATS_WORKLOAD:
                    # The JetStream claims are in the totals, and counted apart as well
                    # so the preflight can count one of them under busReplicas: 1.
                    nats_claims += replicas
                    nats_storage_bytes += _claim_storage(claim) * replicas
                claim_name = (claim.get(_METADATA_FIELD) or {}).get(_NAME_FIELD)
                if name == _SHELL_WORKLOAD and claim_name == _SHELL_DATA_CLAIM_TEMPLATE:
                    data_claim_bytes.extend([_claim_storage(claim)] * replicas)

    required = [
        (shell_containers, _SHELL_CONTAINER, _SHELL_WORKLOAD),
        (cred_proxy_containers, _CRED_PROXY_CONTAINER, _CRED_PROXY_WORKLOAD),
        (kube_proxy_containers, _KUBE_PROXY_CONTAINER, _KUBE_PROXY_WORKLOAD),
        (gateway_containers, _AGENT_CONTAINER, _GATEWAY_WORKLOAD),
        (gateway_containers, _DASHBOARD_CONTAINER, _GATEWAY_WORKLOAD),
        (gateway_containers, _FLUENT_BIT_CONTAINER, _GATEWAY_WORKLOAD),
        (gateway_init_containers, _AGENT_API_AUTH_CONTAINER, _GATEWAY_WORKLOAD),
    ]
    for containers, container_name, workload in required:
        if container_name not in containers:
            raise ValueError(
                f"container {container_name!r} not found in {workload} in the golden"
            )

    # Found by name, like the containers: a renamed claim must fail here rather than leave
    # the preflight moving one claim, or none, when platformAgent.storage.size is set.
    agent_data_claims = 1
    if len(data_claim_bytes) != agent_data_claims + shell_replicas:
        raise ValueError(
            f"expected the {_AGENT_DATA_CLAIM} claim and {shell_replicas} {_SHELL_WORKLOAD}"
            f" {_SHELL_DATA_CLAIM_TEMPLATE!r} claim(s) in the golden, found"
            f" {len(data_claim_bytes)}"
        )
    if len(set(data_claim_bytes)) != 1:
        raise ValueError(
            f"the data claims in the golden request different sizes"
            f" ({', '.join(format_bytes(b) for b in data_claim_bytes)}); the operator sizes"
            " them from one value, so the preflight's data-claim delta assumes they agree"
        )

    if gateway_replicas != 1:
        raise ValueError(
            f"{_GATEWAY_WORKLOAD} spec.replicas is {gateway_replicas}, expected 1. "
            "The footprint records one gateway replica's base for the chart to scale "
            "via availability.replicas."
        )

    # The containers the entries below sum, named the way the guard names them. Dropping
    # one from an entry without dropping it here leaves it unaccounted and the guard says
    # so; the reverse -- listed here but summed nowhere -- is the hole the guard cannot
    # see, so the two move together.
    summed_containers = {
        _container_key(_SHELL_WORKLOAD_KEY, _SHELL_CONTAINER),
        _container_key(_CRED_PROXY_WORKLOAD_KEY, _CRED_PROXY_CONTAINER),
        _container_key(_KUBE_PROXY_WORKLOAD_KEY, _KUBE_PROXY_CONTAINER),
        _container_key(_GATEWAY_WORKLOAD_KEY, _AGENT_CONTAINER),
        _container_key(_GATEWAY_WORKLOAD_KEY, _DASHBOARD_CONTAINER),
        _container_key(_GATEWAY_WORKLOAD_KEY, _FLUENT_BIT_CONTAINER),
        _container_key(_GATEWAY_WORKLOAD_KEY, _AGENT_API_AUTH_CONTAINER),
    }
    if _BRIDGE_CONTAINER not in gateway_containers:
        raise ValueError(
            f"container {_BRIDGE_CONTAINER!r} not found in {_GATEWAY_WORKLOAD} in the"
            " golden; it is rendered once the bus is provisioned, so a golden blessed"
            " without RunSettledGoldenTest leaves it out"
        )
    summed_containers.add(_container_key(_GATEWAY_WORKLOAD_KEY, _BRIDGE_CONTAINER))
    for key, (kind, name, names) in _A2A_WORKLOADS.items():
        for container in names:
            if key not in a2a_found or container not in a2a_found[key][0]:
                raise ValueError(
                    f"container {container!r} of {kind}/{name} not found in the golden"
                )
            summed_containers.add(_container_key(a2a_found[key][2], container))
    if len(provision_jobs) != 1 or _A2A_PROVISION_CONTAINER not in provision_jobs[0][0]:
        raise ValueError(
            f"expected one {_A2A_PROVISION_JOB_PREFIX}* Job running"
            f" {_A2A_PROVISION_CONTAINER!r} in the golden, found {len(provision_jobs)}"
        )
    summed_containers.add(_container_key(provision_jobs[0][1], _A2A_PROVISION_CONTAINER))
    if len(kv_compact_jobs) != 1 or _A2A_KV_COMPACT_CONTAINER not in kv_compact_jobs[0][0]:
        raise ValueError(
            f"expected one {_A2A_KV_COMPACT_JOB_PREFIX}* Job running"
            f" {_A2A_KV_COMPACT_CONTAINER!r} in the golden, found {len(kv_compact_jobs)}"
        )
    summed_containers.add(_container_key(kv_compact_jobs[0][1], _A2A_KV_COMPACT_CONTAINER))
    if nats_claims == 0:
        raise ValueError(f"no volumeClaimTemplate on {_A2A_NATS_WORKLOAD} in the golden")
    _check_completeness(pod_workloads, summed_containers)
    _check_limits(pod_workloads, summed_containers)

    # The agent pod's base is everything always present: the agent, its log shipper, and the
    # agent-api-auth native sidecar (declared as an init container with restartPolicy:
    # Always, so it counts toward the pod's request like a regular container).
    agent_pod_base = [
        gateway_containers[_AGENT_CONTAINER],
        gateway_containers[_FLUENT_BIT_CONTAINER],
        gateway_init_containers[_AGENT_API_AUTH_CONTAINER],
    ]

    operator_rendered = {
        _AGENT_POD: {
            # One pod for the base. The dashboard and the bridge are containers in that
            # same pod, so each adds resources but no pod, and scales with the agent's
            # replicas.
            _BASE: _workload_entry(agent_pod_base, pods=1),
            _DASHBOARD: _workload_entry([gateway_containers[_DASHBOARD_CONTAINER]], pods=0),
            _HERMES_BRIDGE: _workload_entry([gateway_containers[_BRIDGE_CONTAINER]], pods=0),
            _HERMES_BRIDGE_OVERRIDE_FLOOR: _workload_entry([gateway_containers[_AGENT_CONTAINER]], pods=0),
        },
        _SHELL_SANDBOX: _workload_entry(
            [shell_containers[_SHELL_CONTAINER]], pods=1, replicas=shell_replicas
        ),
        _CREDENTIAL_PROXY: _workload_entry(
            [cred_proxy_containers[_CRED_PROXY_CONTAINER]],
            pods=1,
            replicas=cred_proxy_replicas,
        ),
        _KUBE_PROXY: _workload_entry(
            [kube_proxy_containers[_KUBE_PROXY_CONTAINER]],
            pods=1,
            replicas=kube_proxy_replicas,
        ),
    }
    for key, (_, _, names) in _A2A_WORKLOADS.items():
        containers, replicas, _, surges = a2a_found[key]
        operator_rendered[key] = _workload_entry(
            [containers[container] for container in names], pods=1, replicas=replicas
        )
        operator_rendered[key][_SURGES] = surges
    operator_rendered[_A2A_PROVISION] = _workload_entry(
        [provision_jobs[0][0][_A2A_PROVISION_CONTAINER]], pods=1
    )
    operator_rendered[_A2A_KV_COMPACT] = _workload_entry(
        [kv_compact_jobs[0][0][_A2A_KV_COMPACT_CONTAINER]], pods=1
    )
    # Claims are release-scoped rather than per-agent-replica: scaling the agent does
    # not create more of them, so the preflight must not multiply these.
    operator_rendered[_STORAGE_SECTION] = {
        _PERSISTENT_VOLUME_CLAIMS: pvc_count,
        _STORAGE_REQUEST: format_bytes(storage_bytes),
        _STORAGE_BYTES_REQUEST: storage_bytes,
        # The claims spec.storage.size sizes, and the default size each of them
        # has in the totals above. The preflight adds dataClaims x (size -
        # dataClaimBytesRequest) when platformAgent.storage.size is set.
        _DATA_CLAIMS: len(data_claim_bytes),
        _DATA_CLAIM_REQUEST: format_bytes(data_claim_bytes[0]),
        _DATA_CLAIM_BYTES_REQUEST: data_claim_bytes[0],
        # The NATS JetStream claims inside the totals above, one per server. The
        # preflight counts one of them under busReplicas: 1.
        _BUS_CLAIMS: nats_claims,
        _BUS_CLAIM_REQUEST: format_bytes(nats_storage_bytes),
        _BUS_CLAIM_BYTES_REQUEST: nats_storage_bytes,
    }
    return {
        _OPERATOR_RENDERED: operator_rendered,
        # Outside operatorRendered, which the preflight sums once per entry: these are
        # one replica's worth, multiplied by a replica count the chart holds.
        _OPERATOR_RENDERED_PER_REPLICA: {
            _CREDENTIAL_PROXY_EXEC_TIER: _exec_tier_entry(),
            # One session pod's worth, multiplied by the chart's maxSessions.
            _SESSION_POD: _session_pod_entry(docs, _session_ephemeral_storage()),
            # One receiver pod, counted while the chart turns Teams inbound on.
            _TEAMS_INBOUND_RECEIVER: _teams_inbound_entry(),
        },
    }


def _drift_diff(committed: str, generated: str) -> str:
    """A unified diff of the two, so --check shows what moved rather than only that it did."""
    return "\n".join(
        difflib.unified_diff(
            committed.splitlines(),
            generated.splitlines(),
            _DIFF_COMMITTED_LABEL,
            _DIFF_GENERATED_LABEL,
            lineterm="",
        )
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Check for drift without writing")
    args = parser.parse_args()

    try:
        data = extract_footprint()
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as err:
        # Not drift: the check could not be performed at all, and the fix is a different
        # one. OSError covers the golden being absent and being unreadable alike; both
        # leave the generator with nothing to compare, and neither is fixed by re-syncing.
        print(f"ERROR: cannot build the chart footprint: {err}", file=sys.stderr)
        sys.exit(_EXIT_CANNOT_RUN)

    content = _HEADER + yaml.dump(data, Dumper=_PrettierCompatibleDumper, sort_keys=False)

    if args.check:
        if not _FOOTPRINT_FILE.is_file():
            print(
                f"ERROR: {_FOOTPRINT_FILE} does not exist (run 'make chart-sync')",
                file=sys.stderr,
            )
            sys.exit(_EXIT_DRIFT)
        try:
            committed = _FOOTPRINT_FILE.read_text(encoding=_UTF8)
        except OSError as err:
            print(f"ERROR: cannot read {_FOOTPRINT_FILE}: {err}", file=sys.stderr)
            sys.exit(_EXIT_CANNOT_RUN)
        if committed != content:
            print(_drift_diff(committed, content), file=sys.stderr)
            print(
                f"ERROR: {_FOOTPRINT_FILE} is out of date vs {_GOLDEN_MANIFEST}",
                file=sys.stderr,
            )
            sys.exit(_EXIT_DRIFT)
        print("Chart footprint is in sync with the operator golden.")
    else:
        try:
            _FOOTPRINT_FILE.write_text(content, encoding=_UTF8)
        except OSError as err:
            print(f"ERROR: cannot write {_FOOTPRINT_FILE}: {err}", file=sys.stderr)
            sys.exit(_EXIT_CANNOT_RUN)
        print(f"Generated {_FOOTPRINT_FILE} from {_GOLDEN_MANIFEST}")


if __name__ == "__main__":
    main()
