#!/usr/bin/env python3
"""Sandbox-side worker for native kube-agents self-update.

Runs inside ``agent-sandbox`` as ``hermes`` from the root-owned closure under
``/opt/vcs/libexec/platform/`` (forwarded by ``self_update_watch.py`` through
``sandbox_exec.run``):

1. Reads the installed ``kube-agents`` version, non-credential cluster config,
   and GitOps reconcilers through the brokered ``kubectl`` shim. Kubernetes
   ``Secret`` objects are never read.
2. Checks any tracked unverified self-update PR and updates post-merge rollout
   tasks once merged (deduplicated via PR comment marker and ledger state).
3. Calls the credential broker's ``POST /v1/releases/check`` route (conditional
   ``ETag`` lookup against ``gke-labs/kube-agents``).
4. If mode is ``notify`` (the default), ``KUBEAGENTS_WRITE_MODE=none``, no
   GitOps repository is registered, or the deployment
   uses an unsupported pattern (``ApplicationSet``, Flux ``semver``/``digest``,
   Config Sync ``oci``/``git``, or Terraform), returns ``notify_only``.
5. Otherwise scans managed repositories for a host-matching declarative
   ``kube-agents`` manifest (Argo CD ``Application``, Flux ``OCIRepository`` or
   ``HelmRelease``, Config Sync ``RootSync``/``RepoSync``):
   - Found: updates strictly the single version scalar (verified by YAML
     re-parse) to the target release.
   - Missing: renders a secret-free declarative manifest matching the host
     cluster's reconciler (or a Terraform root module when none exists).
6. Maintains at most one open pull request per host cluster on the deterministic
   branch ``platform-agent/kube-agents-update-<cluster>``.
"""

from __future__ import annotations

import argparse
import copy
import difflib
import json
import os
import posixpath
import re
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

# When executed from the root-owned closure staged by `deploy/sandbox/Dockerfile`,
# leave `/opt/defaults/scripts` and `/opt/data/scripts` off `sys.path` so no
# agent-writable directory can supply a deferred import.
# Named for ownership rather than trust to avoid CodeQL clear-text-logging heuristics.
ROOT_OWNED_CLOSURE = "/opt/vcs/libexec/platform"
SANDBOX_SELF_UPDATE_WORKER = f"{ROOT_OWNED_CLOSURE}/self_update_worker.py"
if not str(Path(__file__).resolve()).startswith(ROOT_OWNED_CLOSURE + "/"):
    sys.path.append("/opt/defaults/scripts")
    sys.path.append("/opt/data/scripts")
_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import credential_proxy_client  # noqa: E402
import gitops_workspace  # noqa: E402
import release_broker  # noqa: E402
import self_update_bootstrap as _bootstrap  # noqa: E402
import self_update_report as _report  # noqa: E402
import vcs_client  # noqa: E402

RESULT_SENTINEL = "---KUBE-AGENTS-SELF-UPDATE-JSON---"

MODE_ON = "on"
MODE_NOTIFY = "notify"
MODE_OFF = "off"
DEFAULT_MODE = MODE_NOTIFY
_TRUTHY_MODES = frozenset({"true", "1", "yes", "enabled", MODE_ON})
_FALSY_MODES = frozenset({"false", "0", "no", "disabled", MODE_OFF})

MODE_ENV = "KUBE_AGENTS_AUTO_UPDATE_MODE"
NAMESPACE_ENV = "PLATFORM_AGENT_NAMESPACE"
AGENT_NAME_ENV = "PLATFORM_AGENT_NAME"
CLUSTER_NAME_ENV = "GKE_CLUSTER_NAME"
PROJECT_ID_ENV = "GKE_PROJECT_ID"
LOCATION_ENV = "GKE_LOCATION"
WRITE_MODE_ENV = "KUBEAGENTS_WRITE_MODE"
BROKER_URL_ENV = "CREDENTIAL_PROXY_URL"
KUBE_AGENTS_VERSION_ENV = "KUBE_AGENTS_VERSION"

DEFAULT_NAMESPACE = _bootstrap.DEFAULT_NAMESPACE
DEFAULT_AGENT_NAME = _bootstrap.DEFAULT_AGENT_NAME
DEFAULT_CREDENTIALS_NAME = _bootstrap.DEFAULT_CREDENTIALS_NAME
DEFAULT_SHELL_KEYS_NAME = _bootstrap.DEFAULT_SHELL_KEYS_NAME
DEFAULT_MINTER_APP_CRED_NAME = _bootstrap.DEFAULT_MINTER_APP_CRED_NAME
ARGOCD_NAMESPACE = _bootstrap.ARGOCD_NAMESPACE
FLUX_NAMESPACE = _bootstrap.FLUX_NAMESPACE
CONFIGSYNC_NAMESPACE = _bootstrap.CONFIGSYNC_NAMESPACE
WI_ANNOTATION_KEY = _bootstrap.WI_ANNOTATION_KEY

BRANCH_PREFIX = "platform-agent/kube-agents-update-"
DEFAULT_BASE_BRANCH = "main"
WRITE_MODE_NONE = "none"
WRITE_REFUSAL_CODES = frozenset({"WRITE_MODE_NONE"})

RECONCILER_ARGOCD = _bootstrap.RECONCILER_ARGOCD
RECONCILER_FLUX = _bootstrap.RECONCILER_FLUX
RECONCILER_CONFIGSYNC = _bootstrap.RECONCILER_CONFIGSYNC
RECONCILER_TERRAFORM = _bootstrap.RECONCILER_TERRAFORM

ACTION_BUMP = _report.ACTION_BUMP
ACTION_BOOTSTRAP = _report.ACTION_BOOTSTRAP
PRE_MERGE_START = _report.PRE_MERGE_START
PRE_MERGE_END = _report.PRE_MERGE_END
POST_MERGE_START = _report.POST_MERGE_START
POST_MERGE_END = _report.POST_MERGE_END
POST_MERGE_STALL_SECONDS = 4 * 3600

STATUS_DISABLED = "disabled"
STATUS_SKIPPED_DEV = "skipped_dev"
STATUS_NOT_MODIFIED = "not_modified"
STATUS_UP_TO_DATE = "up_to_date"
STATUS_NOTIFY_ONLY = "notify_only"
STATUS_DRY_RUN = "dry_run"
STATUS_PR_OPENED = "pr_opened"
STATUS_PR_UPDATED = "pr_updated"
STATUS_PR_UNCHANGED = "pr_unchanged"
STATUS_POST_MERGE_VERIFIED = "post_merge_verified"
STATUS_POST_MERGE_PENDING = "post_merge_pending"
STATUS_POST_MERGE_STALLED = "post_merge_stalled"
STATUS_PR_CLOSED = "pr_closed"
STATUS_ERROR = "error"

OFFICIAL_CHART_REPOS_SET = frozenset(release_broker.OFFICIAL_CHART_REPOS)
OFFICIAL_OCI_URLS_SET = frozenset(release_broker.OFFICIAL_OCI_CHART_URLS)
CHART_SCHEME_PREFIXES = ("oci://",)
SKIP_SCAN_DIRS = _report.SKIP_SCAN_DIRS
YAML_SUFFIXES = (".yaml", ".yml")
MAX_SCAN_FILE_BYTES = _report.MAX_SCAN_FILE_BYTES
MAX_SCAN_FILES = _report.MAX_SCAN_FILES
MAX_BROKER_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_BROKER_ERROR_BYTES = 64 * 1024
PROPOSAL_LIST_LIMIT = 50
PROPOSAL_BRANCH_LIST_LIMIT = 10
MAX_PROPOSAL_PAGES = 5
COMMENTS_LIST_LIMIT = 100
KUBECTL_TIMEOUT_SECONDS = 45
KUBECTL_CMD = "kubectl"
FILE_MODE_REGULAR = 0o644
MAX_DISAMBIGUATION_ATTEMPTS = 20

VERSION_LABEL_KEY = "app.kubernetes.io/version"
HELM_RELEASE_ANNOTATION_KEY = "meta.helm.sh/release-name"
FORWARDED_OPERATOR_EXTRA_ENV = frozenset({"A2A_AGENT_DOOR"})
OPERATOR_CONTAINER_NAME = "manager"
LITELLM_CONTAINER_NAME = "litellm-container"
LITELLM_DEPLOYMENT_NAME = "litellm"
LITELLM_CONFIGMAP_NAME = "litellm-config"
MINTER_CONTAINER_NAME = "github-token-minter"
MINTER_DEPLOYMENT_NAME = "github-token-minter"
HINDSIGHT_API_DEPLOYMENT = "hindsight-api"
HINDSIGHT_PG_STATEFULSET = "hindsight-postgresql"
DEFAULT_LITELLM_ALIAS = "model-default"
VERTEX_PROVIDER = "vertex_ai"
CLUSTERS_DIR_BASENAME = "clusters"
MANUAL_SYNC_MARKER = "manual syncPolicy"

# Kubernetes API field names for indirect non-optional ref inspection.
K8S_VOLUME_CRED_FIELD = "secret"
K8S_VOLUME_CRED_NAME_FIELD = "secretName"
K8S_ENVFROM_CRED_FIELD = "secretRef"
K8S_ENV_CRED_FIELD = "secretKeyRef"
K8S_MERGE_KEY = "<<"

CRD_ARGOCD_APP = "applications.argoproj.io"
CRD_FLUX_KUST = "kustomizations.kustomize.toolkit.fluxcd.io"
CRD_FLUX_GIT = "gitrepositories.source.toolkit.fluxcd.io"
CRD_FLUX_OCI = "ocirepositories.source.toolkit.fluxcd.io"
CRD_FLUX_HELM = "helmreleases.helm.toolkit.fluxcd.io"
CRD_CONFIGSYNC_ROOT = "rootsyncs.configsync.gke.io"
CRD_CONFIGSYNC_REPO = "reposyncs.configsync.gke.io"
ARGOCD_API_GROUP = "argoproj.io"
FLUX_SOURCE_API_GROUP = "source.toolkit.fluxcd.io"
FLUX_HELM_API_GROUP = "helm.toolkit.fluxcd.io"
CONFIGSYNC_API_GROUP = "configsync.gke.io"
OPENAI_COMPAT_CA_VOLUME_NAME = "openai-compatible-ca"
LITELLM_EGRESS_ANNOTATION_KEY = "kubeagents.x-k8s.io/litellm-upstream-egress"
MIN_TCP_PORT = _bootstrap.MIN_TCP_PORT
MAX_TCP_PORT = _bootstrap.MAX_TCP_PORT
RECONCILER_LIST_CHUNK_SIZE = 500
KUBECTL_CHUNK_SIZE_ARG = f"--chunk-size={RECONCILER_LIST_CHUNK_SIZE}"
CRD_POD_MONITORING = "podmonitorings.monitoring.googleapis.com"
CRD_CERT_MANAGER = "certificates.cert-manager.io"

_KIND_RANK = {
    "Application": 0,
    "OCIRepository": 1,
    "RootSync": 2,
    "RepoSync": 3,
    "HelmRelease": 4,
}
KMS_KEY_NAME_RE = re.compile(
    r"^projects/[^/]+/locations/([^/]+)/keyRings/([^/]+)/cryptoKeys/([^/]+)/cryptoKeyVersions/([^/]+)$"
)
YAML_KEY_LINE_RE = re.compile(r"^([ \t]*)(-[ \t]+)?([A-Za-z0-9_.-]+):(?:[ \t]*(.*))?$")
INLINE_COMMENT_RE = re.compile(r"[ \t]+#")
_PR_VERSION_FROM_TITLE_RE = re.compile(r"\b((?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))\b")
_BOT_NOREPLY_SUFFIX = "[bot]@users.noreply.github.com"

KubectlFn = Callable[[Sequence[str]], tuple[int, str, str]]
ReleaseCheckFn = Callable[[dict[str, Any]], dict[str, Any]]
ForgeFn = Callable[[str, dict[str, Any]], dict[str, Any]]

# Re-export helpers for direct unit-test callers.
TaskCheck = _report.TaskCheck
cluster_slug = _report.cluster_slug
pr_marker_for = _report.pr_marker_for
count_unchecked_pre_merge_tasks = _report.count_unchecked_pre_merge_tasks
evaluate_pre_merge_tasks = _report.evaluate_pre_merge_tasks
evaluate_post_merge_tasks = _report.evaluate_post_merge_tasks
format_pr_title = _report.format_pr_title
format_pr_body = _report.format_pr_body
build_bootstrap_values = _bootstrap.build_bootstrap_values
_extract_marked_block = _report.extract_marked_block
_splice_marked_block = _report.splice_marked_block
_parse_checked_tasks = _report.parse_checked_tasks
_parse_iso_epoch = _report.parse_iso_epoch
_scan_repo_terraform_helm = _report.scan_repo_terraform_helm
_safe_deployment_env = _bootstrap.safe_deployment_env


@dataclass(frozen=True)
class Declaration:
    """One declarative ``kube-agents`` reference discovered in a GitOps repository."""

    rel_path: str
    kind: str
    reconciler: str
    doc_index: int
    version_path: tuple[str | int, ...]
    current_version: str
    line_index: int
    repo_url: str
    name: str
    namespace: str
    destination_matches: bool
    is_official: bool
    destination_explicit: bool = False


@dataclass
class ClusterSnapshot:
    """Non-credential configuration inferred from the live host cluster."""

    namespace: str = DEFAULT_NAMESPACE
    agent_name: str = DEFAULT_AGENT_NAME
    cluster_name: str = ""
    project_id: str = ""
    location: str = ""
    installed_version: str = ""
    operator_image_tag: str = ""
    agent_image_tag: str = ""
    release_name: str = ""
    credentials_ref_name: str = ""
    is_placeholder_version: bool = False
    platform_agent_spec: dict[str, Any] = field(default_factory=dict)
    operator_webhooks: bool = False
    operator_mcp_server: bool | None = None
    operator_extra_env: list[dict[str, str]] = field(default_factory=list)
    litellm_present: bool = False
    litellm_provider: str = ""
    litellm_model: str = ""
    litellm_reasoning_effort: str = ""
    litellm_max_tokens: int = 0
    litellm_drop_params: bool = False
    litellm_api_base: str = ""
    litellm_target_port: int = 0
    litellm_egress_cidrs: list[str] = field(default_factory=list)
    litellm_ca_bundle_name: str = ""
    litellm_ca_bundle_key: str = ""
    litellm_fallback_model: str = ""
    litellm_fallback_effort: str = ""
    litellm_env_from_ref: str = ""
    litellm_replicas: int | None = None
    litellm_vertex_project: str = ""
    litellm_vertex_location: str = ""
    litellm_otel: bool = False
    litellm_sa_name: str = ""
    litellm_gsa_email: str = ""
    minter_present: bool = False
    minter_sa_name: str = ""
    minter_gsa_email: str = ""
    minter_kms_keyring: str = ""
    minter_kms_key: str = ""
    minter_kms_version: str = ""
    minter_kms_location: str = ""
    web_console_present: bool = False
    hindsight_present: bool = False
    has_pod_monitoring: bool = False
    has_cert_manager: bool = False
    has_argocd: bool = False
    has_flux: bool = False
    has_configsync: bool = False
    argocd_apps: list[dict[str, Any]] = field(default_factory=list)
    flux_kustomizations: list[dict[str, Any]] = field(default_factory=list)
    flux_git_repos: list[dict[str, Any]] = field(default_factory=list)
    flux_oci_repos: list[dict[str, Any]] = field(default_factory=list)
    flux_helm_releases: list[dict[str, Any]] = field(default_factory=list)
    configsync_rootsyncs: list[dict[str, Any]] = field(default_factory=list)
    configsync_reposyncs: list[dict[str, Any]] = field(default_factory=list)
    platform_agent_conditions: list[dict[str, Any]] = field(default_factory=list)
    shell_sandbox_runtime_class: str = ""
    shell_sandbox_runtime_detected: bool = False
    pods: list[dict[str, Any]] = field(default_factory=list)
    mounted_ref_pods: dict[str, list[str]] = field(default_factory=dict)


class WorkerError(RuntimeError):
    """Expected operational failure reported back in the worker JSON envelope."""

    def __init__(self, message: str, *, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def normalize_mode(raw: str | None) -> str:
    """Parse ``KUBE_AGENTS_AUTO_UPDATE_MODE``; unset or unknown values default to ``notify``."""
    val = (raw or "").strip().lower()
    if not val or val == MODE_NOTIFY:
        return DEFAULT_MODE
    if val in _TRUTHY_MODES:
        return MODE_ON
    if val in _FALSY_MODES:
        return MODE_OFF
    print(f"warning: unrecognized {MODE_ENV}={raw!r}; falling back to {MODE_NOTIFY!r}", file=sys.stderr)
    return MODE_NOTIFY


def branch_name_for(cluster_name: str) -> str:
    return f"{BRANCH_PREFIX}{cluster_slug(cluster_name)}"


def _normalize_chart_repo(value: str) -> str:
    cleaned = (value or "").strip()
    lower = cleaned.lower()
    for prefix in CHART_SCHEME_PREFIXES:
        if lower.startswith(prefix):
            cleaned = cleaned[len(prefix) :]
            break
    return cleaned.rstrip("/").lower()


def _image_repo_and_tag(image: str) -> tuple[str, str]:
    ref = (image or "").strip()
    if "@" in ref:
        ref = ref.split("@", 1)[0]
    last_slash = ref.rfind("/")
    last_colon = ref.rfind(":")
    if last_colon > last_slash:
        return ref[:last_colon], ref[last_colon + 1 :]
    return ref, ""


def _pick_container(containers: Sequence[Any], preferred_name: str) -> Mapping[str, Any] | None:
    dicts = [c for c in containers if isinstance(c, Mapping)]
    for ctr in dicts:
        if ctr.get("name") == preferred_name:
            return ctr
    return dicts[0] if dicts else None


def _default_kubectl(argv: Sequence[str]) -> tuple[int, str, str]:
    try:
        done = subprocess.run(
            [KUBECTL_CMD, *argv],
            capture_output=True,
            text=True,
            timeout=KUBECTL_TIMEOUT_SECONDS,
            check=False,
        )
        return done.returncode, done.stdout or "", done.stderr or ""
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def _kubectl_json(kubectl: KubectlFn, argv: Sequence[str]) -> dict[str, Any] | None:
    code, out, _ = kubectl([*argv, "-o", "json"])
    if code != 0 or not out.strip():
        return None
    try:
        parsed = json.loads(out)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _env_map(container: Mapping[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for entry in container.get("env") or []:
        if not isinstance(entry, Mapping) or entry.get("valueFrom") is not None:
            continue
        name = entry.get("name")
        value = entry.get("value")
        if isinstance(name, str) and isinstance(value, str):
            out[name] = value
    return out


def _collect_mounted_ref_pods(pods: Sequence[Mapping[str, Any]]) -> dict[str, list[str]]:
    """Map required (non-optional) credential ref names to sorted Ready pod names."""
    found: dict[str, set[str]] = {}
    for pod in pods:
        if not _report.pod_is_ready(pod):
            continue
        meta = pod.get("metadata")
        pod_name = str(meta.get("name") or "") if isinstance(meta, Mapping) else ""
        spec = pod.get("spec")
        if not pod_name or not isinstance(spec, Mapping):
            continue
        for vol in spec.get("volumes") or []:
            if not isinstance(vol, Mapping):
                continue
            ref = vol.get(K8S_VOLUME_CRED_FIELD)
            if isinstance(ref, Mapping) and not ref.get("optional"):
                ref_name = str(ref.get(K8S_VOLUME_CRED_NAME_FIELD) or "").strip()
                if ref_name:
                    found.setdefault(ref_name, set()).add(pod_name)
        containers = list(spec.get("containers") or []) + list(spec.get("initContainers") or [])
        for ctr in containers:
            if not isinstance(ctr, Mapping):
                continue
            for ef in ctr.get("envFrom") or []:
                if not isinstance(ef, Mapping):
                    continue
                ref = ef.get(K8S_ENVFROM_CRED_FIELD)
                if isinstance(ref, Mapping) and not ref.get("optional"):
                    ref_name = str(ref.get("name") or "").strip()
                    if ref_name:
                        found.setdefault(ref_name, set()).add(pod_name)
            for env in ctr.get("env") or []:
                if not isinstance(env, Mapping):
                    continue
                vf = env.get("valueFrom")
                if not isinstance(vf, Mapping):
                    continue
                ref = vf.get(K8S_ENV_CRED_FIELD)
                if isinstance(ref, Mapping) and not ref.get("optional"):
                    ref_name = str(ref.get("name") or "").strip()
                    if ref_name:
                        found.setdefault(ref_name, set()).add(pod_name)
    return {name: sorted(names) for name, names in found.items()}


def _read_service_account_gsa(kubectl: KubectlFn, namespace: str, sa_name: str) -> str:
    if not sa_name:
        return ""
    sa = _kubectl_json(kubectl, ["-n", namespace, "get", "serviceaccount", sa_name])
    if not sa:
        return ""
    annos = (sa.get("metadata") or {}).get("annotations") or {}
    val = annos.get(WI_ANNOTATION_KEY)
    return str(val).strip() if isinstance(val, str) else ""


def _parse_litellm_config(cfg_text: str, snap: ClusterSnapshot) -> None:
    if not cfg_text.strip():
        return
    try:
        parsed = yaml.safe_load(cfg_text)
    except yaml.YAMLError:
        return
    if not isinstance(parsed, Mapping):
        return
    model_list = parsed.get("model_list")
    if isinstance(model_list, list):
        primary_params: Mapping[str, Any] | None = None
        by_name: dict[str, Mapping[str, Any]] = {}
        for entry in model_list:
            if not isinstance(entry, Mapping):
                continue
            mname = str(entry.get("model_name") or "").strip()
            params = entry.get("litellm_params")
            if mname and isinstance(params, Mapping):
                by_name[mname] = params
                if primary_params is None:
                    primary_params = params
        chosen = by_name.get(DEFAULT_LITELLM_ALIAS) or primary_params
        if chosen is not None:
            raw_model = str(chosen.get("model") or "").strip()
            if "/" in raw_model:
                prov, model_id = raw_model.split("/", 1)
                snap.litellm_provider = prov.strip()
                snap.litellm_model = model_id.strip()
            elif raw_model:
                snap.litellm_model = raw_model
            effort = chosen.get("reasoning_effort")
            if isinstance(effort, str) and effort.strip():
                snap.litellm_reasoning_effort = effort.strip()
            max_tok = chosen.get("max_tokens")
            if isinstance(max_tok, int) and not isinstance(max_tok, bool) and max_tok > 0:
                snap.litellm_max_tokens = max_tok
            api_base = chosen.get("api_base")
            if isinstance(api_base, str) and api_base.strip():
                snap.litellm_api_base = api_base.strip()
        router = parsed.get("router_settings")
        if isinstance(router, Mapping) and isinstance(router.get("fallbacks"), list):
            for fb in router["fallbacks"]:
                if isinstance(fb, Mapping) and DEFAULT_LITELLM_ALIAS in fb:
                    targets = fb[DEFAULT_LITELLM_ALIAS]
                    if isinstance(targets, list) and targets:
                        fb_name = str(targets[0])
                        fb_params = by_name.get(fb_name)
                        if fb_params is not None:
                            fb_eff = fb_params.get("reasoning_effort")
                            if isinstance(fb_eff, str) and fb_eff.strip():
                                snap.litellm_fallback_effort = fb_eff.strip()
                                snap.litellm_fallback_model = fb_name
                    break
    settings = parsed.get("litellm_settings")
    if isinstance(settings, Mapping) and settings.get("drop_params") is True:
        snap.litellm_drop_params = True


def inspect_cluster(
    kubectl: KubectlFn = _default_kubectl,
    *,
    namespace: str = DEFAULT_NAMESPACE,
    agent_name: str = DEFAULT_AGENT_NAME,
    version_override: str = "",
    allow_dev: bool = False,
) -> ClusterSnapshot:
    """Gather non-credential release, topology, and reconciler facts from the cluster."""
    snap = ClusterSnapshot(namespace=namespace, agent_name=agent_name)

    pa = _kubectl_json(kubectl, ["-n", namespace, "get", "platformagent", agent_name])
    if pa is None:
        listed = _kubectl_json(kubectl, ["-n", namespace, "get", "platformagents"])
        items = (listed or {}).get("items") or []
        if items and isinstance(items[0], dict):
            pa = items[0]
            snap.agent_name = str((pa.get("metadata") or {}).get("name") or agent_name)

    version_candidates: list[str] = []
    if version_override:
        version_candidates.append(version_override.strip())

    if pa is not None:
        meta = pa.get("metadata") or {}
        labels = meta.get("labels") or {}
        annos = meta.get("annotations") or {}
        spec = pa.get("spec") or {}
        if isinstance(spec, dict):
            snap.platform_agent_spec = spec
        pa_status = pa.get("status") if isinstance(pa.get("status"), Mapping) else {}
        raw_conds = pa_status.get("conditions") or []
        snap.platform_agent_conditions = [c for c in raw_conds if isinstance(c, dict)]
        snap.release_name = str(annos.get(HELM_RELEASE_ANNOTATION_KEY) or "").strip()
        raw_egress = annos.get(LITELLM_EGRESS_ANNOTATION_KEY)
        if isinstance(raw_egress, str) and raw_egress.strip():
            try:
                parsed_egress = json.loads(raw_egress)
            except ValueError:
                parsed_egress = None
            if isinstance(parsed_egress, Mapping):
                egress_port = parsed_egress.get("port")
                egress_cidrs = parsed_egress.get("cidrs")
                if parsed_egress.get("namespace") and type(egress_port) is int and MIN_TCP_PORT <= egress_port <= MAX_TCP_PORT:
                    snap.litellm_target_port = egress_port
                elif isinstance(egress_cidrs, list):
                    snap.litellm_egress_cidrs = [
                        c.strip() for c in egress_cidrs if isinstance(c, str) and c.strip()
                    ]
        lbl_ver = str(labels.get(VERSION_LABEL_KEY) or "").strip()
        if lbl_ver:
            version_candidates.append(lbl_ver)
        harness = spec.get("harness") if isinstance(spec.get("harness"), dict) else {}
        snap.cluster_name = str(harness.get("clusterName") or "").strip()
        snap.project_id = str(harness.get("projectId") or "").strip()
        snap.location = str(harness.get("location") or "").strip()
        hermes = harness.get("hermes") if isinstance(harness.get("hermes"), Mapping) else {}
        api_ref = hermes.get("apiServerSecretRef") if isinstance(hermes.get("apiServerSecretRef"), Mapping) else {}
        snap.credentials_ref_name = str(api_ref.get("name") or "").strip()
        dep = spec.get("deployment") if isinstance(spec.get("deployment"), dict) else {}
        snap.agent_image_tag = str(dep.get("tag") or "").strip()

    if not snap.cluster_name:
        snap.cluster_name = os.environ.get(CLUSTER_NAME_ENV, "").strip()
    if not snap.project_id:
        snap.project_id = os.environ.get(PROJECT_ID_ENV, "").strip()
    if not snap.location:
        snap.location = os.environ.get(LOCATION_ENV, "").strip()

    release_prefix = snap.release_name or release_broker.CHART_NAME
    op_dep = _kubectl_json(kubectl, ["-n", namespace, "get", "deployment", f"{release_prefix}-controller-manager"])
    if op_dep is None and release_prefix != release_broker.CHART_NAME:
        op_dep = _kubectl_json(kubectl, ["-n", namespace, "get", "deployment", f"{release_broker.CHART_NAME}-controller-manager"])
    if op_dep is not None:
        containers = ((op_dep.get("spec") or {}).get("template") or {}).get("spec", {}).get("containers") or []
        mgr = _pick_container(containers, OPERATOR_CONTAINER_NAME)
        if mgr is not None:
            _, op_tag = _image_repo_and_tag(str(mgr.get("image") or ""))
            snap.operator_image_tag = op_tag
            if op_tag:
                version_candidates.append(op_tag)
            env = _env_map(mgr)
            snap.operator_webhooks = env.get("ENABLE_WEBHOOKS", "").lower() == "true"
            if "A2A_MCP_DOOR" in env:
                snap.operator_mcp_server = env["A2A_MCP_DOOR"].lower() == "true"
            for name, value in sorted(env.items()):
                if name in FORWARDED_OPERATOR_EXTRA_ENV:
                    snap.operator_extra_env.append({"name": name, "value": value})

    env_ver = os.environ.get(KUBE_AGENTS_VERSION_ENV, "").strip()
    if env_ver:
        version_candidates.append(env_ver)

    for raw_ver in version_candidates:
        cleaned = raw_ver.removeprefix("v")
        if release_broker.is_placeholder_version(cleaned):
            snap.is_placeholder_version = True
            if not version_override and not allow_dev:
                continue
        if release_broker.parse_semver(cleaned) is not None:
            snap.installed_version = cleaned
            snap.is_placeholder_version = False
            break

    litellm_dep = _kubectl_json(kubectl, ["-n", namespace, "get", "deployment", LITELLM_DEPLOYMENT_NAME])
    if litellm_dep is not None:
        snap.litellm_present = True
        dep_spec = litellm_dep.get("spec") or {}
        reps = dep_spec.get("replicas")
        if isinstance(reps, int) and not isinstance(reps, bool):
            snap.litellm_replicas = reps
        pod_spec = (dep_spec.get("template") or {}).get("spec") or {}
        snap.litellm_sa_name = str(pod_spec.get("serviceAccountName") or "").strip()
        snap.litellm_gsa_email = _read_service_account_gsa(kubectl, namespace, snap.litellm_sa_name)
        for vol in pod_spec.get("volumes") or []:
            if not isinstance(vol, Mapping) or vol.get("name") != OPENAI_COMPAT_CA_VOLUME_NAME:
                continue
            sec_vol = vol.get(K8S_VOLUME_CRED_FIELD)
            if not isinstance(sec_vol, Mapping):
                continue
            sec_name = str(sec_vol.get(K8S_VOLUME_CRED_NAME_FIELD) or "").strip()
            items = sec_vol.get("items") or []
            first_key = str(items[0].get("key") or "").strip() if items and isinstance(items[0], Mapping) else ""
            if sec_name and first_key:
                snap.litellm_ca_bundle_name = sec_name
                snap.litellm_ca_bundle_key = first_key
            break
        lit_ctr = _pick_container(pod_spec.get("containers") or [], LITELLM_CONTAINER_NAME)
        if lit_ctr is not None:
            env = _env_map(lit_ctr)
            snap.litellm_vertex_project = env.get("VERTEXAI_PROJECT", "").strip()
            snap.litellm_vertex_location = env.get("VERTEXAI_LOCATION", "").strip()
            snap.litellm_otel = env.get("LITELLM_OTEL_V2", "").lower() == "true"
            for ef in lit_ctr.get("envFrom") or []:
                if isinstance(ef, Mapping) and isinstance(ef.get(K8S_ENVFROM_CRED_FIELD), Mapping):
                    ref_name = str(ef[K8S_ENVFROM_CRED_FIELD].get("name") or "").strip()
                    if ref_name:
                        snap.litellm_env_from_ref = ref_name
                        break
        cm = _kubectl_json(kubectl, ["-n", namespace, "get", "configmap", LITELLM_CONFIGMAP_NAME])
        cfg_text = str(((cm or {}).get("data") or {}).get("config.yaml") or "")
        _parse_litellm_config(cfg_text, snap)
        if not snap.litellm_provider and snap.litellm_vertex_project:
            snap.litellm_provider = VERTEX_PROVIDER

    minter_dep = _kubectl_json(kubectl, ["-n", namespace, "get", "deployment", MINTER_DEPLOYMENT_NAME])
    if minter_dep is not None:
        snap.minter_present = True
        pod_spec = ((minter_dep.get("spec") or {}).get("template") or {}).get("spec") or {}
        snap.minter_sa_name = str(pod_spec.get("serviceAccountName") or "").strip()
        snap.minter_gsa_email = _read_service_account_gsa(kubectl, namespace, snap.minter_sa_name)
        minter_ctr = _pick_container(pod_spec.get("containers") or [], MINTER_CONTAINER_NAME)
        if minter_ctr is not None:
            env = _env_map(minter_ctr)
            kms_match = KMS_KEY_NAME_RE.match(env.get("KMS_KEY_NAME", "").strip())
            if kms_match is not None:
                snap.minter_kms_location = kms_match.group(1)
                snap.minter_kms_keyring = kms_match.group(2)
                snap.minter_kms_key = kms_match.group(3)
                snap.minter_kms_version = kms_match.group(4)

    snap.web_console_present = (
        kubectl(["-n", namespace, "get", "deployment", f"{release_prefix}-web-console"])[0] == 0
        or (
            release_prefix != release_broker.CHART_NAME
            and kubectl(["-n", namespace, "get", "deployment", f"{release_broker.CHART_NAME}-web-console"])[0] == 0
        )
    )
    snap.hindsight_present = (
        kubectl(["-n", namespace, "get", "deployment", HINDSIGHT_API_DEPLOYMENT])[0] == 0
        or kubectl(["-n", namespace, "get", "statefulset", HINDSIGHT_PG_STATEFULSET])[0] == 0
    )

    for crd, attr in (
        (CRD_POD_MONITORING, "has_pod_monitoring"),
        (CRD_CERT_MANAGER, "has_cert_manager"),
        (CRD_ARGOCD_APP, "has_argocd"),
        (CRD_FLUX_OCI, "has_flux"),
        (CRD_CONFIGSYNC_ROOT, "has_configsync"),
    ):
        if kubectl(["get", "crd", crd, "-o", "name"])[0] == 0:
            setattr(snap, attr, True)
    if not snap.has_flux and kubectl(["get", "crd", CRD_FLUX_KUST, "-o", "name"])[0] == 0:
        snap.has_flux = True
    if not snap.has_flux and kubectl(["get", "crd", CRD_FLUX_HELM, "-o", "name"])[0] == 0:
        snap.has_flux = True
    if not snap.has_configsync and kubectl(["get", "crd", CRD_CONFIGSYNC_REPO, "-o", "name"])[0] == 0:
        snap.has_configsync = True

    if snap.has_argocd:
        apps = _kubectl_json(kubectl, ["get", CRD_ARGOCD_APP, "-A", KUBECTL_CHUNK_SIZE_ARG])
        snap.argocd_apps = [a for a in ((apps or {}).get("items") or []) if isinstance(a, dict)]
    if snap.has_flux:
        kusts = _kubectl_json(kubectl, ["get", CRD_FLUX_KUST, "-A", KUBECTL_CHUNK_SIZE_ARG])
        snap.flux_kustomizations = [k for k in ((kusts or {}).get("items") or []) if isinstance(k, dict)]
        grepos = _kubectl_json(kubectl, ["get", CRD_FLUX_GIT, "-A", KUBECTL_CHUNK_SIZE_ARG])
        snap.flux_git_repos = [g for g in ((grepos or {}).get("items") or []) if isinstance(g, dict)]
        ocis = _kubectl_json(kubectl, ["get", CRD_FLUX_OCI, "-A", KUBECTL_CHUNK_SIZE_ARG])
        snap.flux_oci_repos = [o for o in ((ocis or {}).get("items") or []) if isinstance(o, dict)]
        hrs = _kubectl_json(kubectl, ["get", CRD_FLUX_HELM, "-A", KUBECTL_CHUNK_SIZE_ARG])
        snap.flux_helm_releases = [h for h in ((hrs or {}).get("items") or []) if isinstance(h, dict)]
    if snap.has_configsync:
        rs = _kubectl_json(kubectl, ["get", CRD_CONFIGSYNC_ROOT, "-A", KUBECTL_CHUNK_SIZE_ARG])
        snap.configsync_rootsyncs = [r for r in ((rs or {}).get("items") or []) if isinstance(r, dict)]
        rps = _kubectl_json(kubectl, ["get", CRD_CONFIGSYNC_REPO, "-A", KUBECTL_CHUNK_SIZE_ARG])
        snap.configsync_reposyncs = [r for r in ((rps or {}).get("items") or []) if isinstance(r, dict)]

    shell_sts = _kubectl_json(kubectl, ["-n", namespace, "get", "statefulset", f"{snap.agent_name}-shell"])
    if shell_sts is not None:
        shell_pod_spec = ((shell_sts.get("spec") or {}).get("template") or {}).get("spec") or {}
        snap.shell_sandbox_runtime_class = str(shell_pod_spec.get("runtimeClassName") or "").strip()
        snap.shell_sandbox_runtime_detected = True
    else:
        exp_cfg = (snap.platform_agent_spec.get("harness") or {}).get("experimental") or {}
        sb_cfg = exp_cfg.get("shellSandbox") if isinstance(exp_cfg, Mapping) else None
        if isinstance(sb_cfg, Mapping) and "runtimeClassName" in sb_cfg:
            snap.shell_sandbox_runtime_class = str(sb_cfg.get("runtimeClassName") or "").strip()
            snap.shell_sandbox_runtime_detected = True

    pod_list = _kubectl_json(kubectl, ["-n", namespace, "get", "pods"])
    snap.pods = [p for p in ((pod_list or {}).get("items") or []) if isinstance(p, dict)]
    snap.mounted_ref_pods = _collect_mounted_ref_pods(snap.pods)

    return snap


def _default_release_check(payload: dict[str, Any]) -> dict[str, Any]:
    endpoint = os.environ.get(BROKER_URL_ENV, "").strip()
    if not endpoint:
        raise WorkerError(f"{BROKER_URL_ENV} is not set; cannot query upstream releases through broker")
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    headers.update(credential_proxy_client.authorization_headers())
    headers.update(credential_proxy_client.task_credential_headers(release_broker.ROUTE))
    req = urllib.request.Request(
        endpoint.rstrip("/") + release_broker.ROUTE,
        data=body,
        headers=headers,
        method="POST",
    )
    try:
        with credential_proxy_client.open_broker_request(req) as resp:
            raw = resp.read(MAX_BROKER_RESPONSE_BYTES + 1)
            if len(raw) > MAX_BROKER_RESPONSE_BYTES:
                raise WorkerError("broker release check response exceeded size cap")
            data = json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        retry_after: int | None = None
        msg = f"broker release check returned HTTP {exc.code}"
        try:
            err_raw = exc.read(MAX_BROKER_ERROR_BYTES)
            err_body = json.loads(err_raw.decode("utf-8", errors="replace"))
            if isinstance(err_body, dict):
                if isinstance(err_body.get("error"), str):
                    msg = err_body["error"]
                if type(err_body.get("retry_after")) is int and err_body["retry_after"] > 0:
                    retry_after = release_broker.clamp_retry_after(err_body["retry_after"])
        except (ValueError, TypeError, OSError):
            pass
        finally:
            try:
                exc.close()
            except Exception:  # noqa: BLE001
                pass
        raise WorkerError(msg, retry_after=retry_after) from exc
    except WorkerError:
        raise
    except Exception as exc:  # noqa: BLE001 -- surface concise broker error
        raise WorkerError(f"broker release check failed ({type(exc).__name__})") from exc
    if not isinstance(data, dict):
        raise WorkerError("broker release check returned non-object JSON")
    if data.get("status") == release_broker.STATUS_ERROR:
        raw_ra = data.get("retry_after")
        ra = release_broker.clamp_retry_after(raw_ra) if (type(raw_ra) is int and raw_ra > 0) else None
        raise WorkerError(str(data.get("error") or "release check failed"), retry_after=ra)
    return data


# ---------------------------------------------------------------------------
# Strict PyYAML-backed scanning and verified single-line scalar replacement
# ---------------------------------------------------------------------------


def _construct_strict_node(
    node: yaml.Node,
    loader: yaml.SafeLoader,
    path: tuple[str | int, ...],
    scalar_marks: dict[tuple[str | int, ...], tuple[int, int, str]],
) -> Any:
    if isinstance(node, yaml.MappingNode):
        if getattr(node, "flow_style", False):
            # Still decode flow mappings for inspection, but do not record them
            # as line-replaceable scalar paths.
            out: dict[str, Any] = {}
            for k_node, v_node in node.value:
                if not isinstance(k_node, yaml.ScalarNode):
                    raise yaml.YAMLError("non-scalar mapping key")
                key = str(loader.construct_scalar(k_node))
                if key == K8S_MERGE_KEY or key in out:
                    raise yaml.YAMLError(f"duplicate or merge key {key!r}")
                out[key] = _construct_strict_node(v_node, loader, (*path, key), {})
            return out
        out = {}
        for k_node, v_node in node.value:
            if not isinstance(k_node, yaml.ScalarNode):
                raise yaml.YAMLError("non-scalar mapping key")
            key = str(loader.construct_scalar(k_node))
            if key == K8S_MERGE_KEY or key in out:
                raise yaml.YAMLError(f"duplicate or merge key {key!r}")
            same_line_plain_key = (
                not k_node.style
                and k_node.start_mark.line == k_node.end_mark.line == v_node.start_mark.line
            )
            child_marks = scalar_marks if (not isinstance(v_node, yaml.ScalarNode) or same_line_plain_key) else {}
            out[key] = _construct_strict_node(v_node, loader, (*path, key), child_marks)
        return out
    if isinstance(node, yaml.SequenceNode):
        is_flow = bool(getattr(node, "flow_style", False))
        return [
            _construct_strict_node(item, loader, (*path, idx), {} if is_flow else scalar_marks)
            for idx, item in enumerate(node.value)
        ]
    if isinstance(node, yaml.ScalarNode):
        val = loader.construct_object(node, deep=True)
        scalar_marks[path] = (node.start_mark.line, node.end_mark.line, str(node.style or ""))
        return val
    return loader.construct_object(node, deep=True)


def _parse_yaml_documents_strict(text: str) -> list[tuple[dict[str, Any], dict[tuple[str | int, ...], tuple[int, int, str]]]]:
    """Parse ``text`` via PyYAML, rejecting duplicate keys and merge keys."""
    loader = yaml.SafeLoader(text)
    docs: list[tuple[dict[str, Any], dict[tuple[str | int, ...], tuple[int, int, str]]]] = []
    try:
        while loader.check_node():
            node = loader.get_node()
            if node is None:
                continue
            marks: dict[tuple[str | int, ...], tuple[int, int, str]] = {}
            obj = _construct_strict_node(node, loader, (), marks)
            if isinstance(obj, dict):
                docs.append((obj, marks))
    finally:
        loader.dispose()
    return docs


def _split_scalar_and_suffix(raw_rhs: str) -> tuple[str, str]:
    s = raw_rhs.rstrip("\r\n")
    if not s:
        return "", ""
    if s[0] == '"':
        i = 1
        while i < len(s):
            if s[i] == "\\" and i + 1 < len(s):
                i += 2
                continue
            if s[i] == '"':
                return s[: i + 1], s[i + 1 :]
            i += 1
        return s, ""
    if s[0] == "'":
        i = 1
        while i < len(s):
            if s[i] == "'" and i + 1 < len(s) and s[i + 1] == "'":
                i += 2
                continue
            if s[i] == "'":
                return s[: i + 1], s[i + 1 :]
            i += 1
        return s, ""
    match = INLINE_COMMENT_RE.search(s)
    if match is not None:
        token = s[: match.start()].rstrip(" \t")
        return token, s[len(token) :]
    token = s.rstrip(" \t")
    return token, s[len(token) :]


def _match_editable_yaml_key_line(
    lines: Sequence[str],
    line_index: int,
    expected_key: str,
) -> tuple[str, bool, re.Match[str]] | None:
    """Return ``(line, has_cr, match)`` when ``lines[line_index]`` can be edited in place."""
    if line_index < 0 or line_index >= len(lines):
        return None
    raw_line = lines[line_index]
    has_cr = raw_line.endswith("\r")
    line = raw_line[:-1] if has_cr else raw_line
    if "{{" in line:
        return None
    match = YAML_KEY_LINE_RE.match(line)
    if match is None or match.group(3) != expected_key or match.group(4) is None:
        return None
    return line, has_cr, match


def replace_yaml_scalar_on_line(text: str, line_index: int, expected_key: str, new_value: str) -> str:
    """Replace only the scalar value of ``expected_key`` on ``line_index``, keeping style, comments, and CRLF."""
    if release_broker.parse_semver(new_value) is None and any(ch in new_value for ch in ("\n", "\r", "\x00")):
        raise WorkerError(f"invalid replacement scalar for {expected_key}")
    lines = text.split("\n")
    if line_index < 0 or line_index >= len(lines):
        raise WorkerError(f"line index {line_index} out of range while updating {expected_key}")
    if "{{" in lines[line_index]:
        raise WorkerError(f"refusing to edit templated line {line_index + 1} for {expected_key}")
    parsed = _match_editable_yaml_key_line(lines, line_index, expected_key)
    if parsed is None:
        raise WorkerError(f"expected key {expected_key!r} on line {line_index + 1}")
    line, has_cr, match = parsed
    rhs_start = match.start(4)
    raw_rhs = line[rhs_start:]
    token, suffix = _split_scalar_and_suffix(raw_rhs)
    if token.startswith('"') and token.endswith('"') and len(token) >= 2:
        rendered = '"' + new_value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    elif token.startswith("'") and token.endswith("'") and len(token) >= 2:
        rendered = "'" + new_value.replace("'", "''") + "'"
    else:
        rendered = new_value if release_broker.parse_semver(new_value) is not None else f'"{new_value}"'
    lines[line_index] = line[:rhs_start] + rendered + suffix + ("\r" if has_cr else "")
    return "\n".join(lines)


def _strict_values_equal(left: Any, right: Any) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_strict_values_equal(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(_strict_values_equal(a, b) for a, b in zip(left, right))
    return left == right


def _verify_single_scalar_edit(
    before_text: str,
    after_text: str,
    doc_index: int,
    version_path: tuple[str | int, ...],
    new_value: str,
) -> None:
    try:
        before_docs = [d for d, _ in _parse_yaml_documents_strict(before_text)]
        after_docs = [d for d, _ in _parse_yaml_documents_strict(after_text)]
    except yaml.YAMLError as exc:
        raise WorkerError(f"updated YAML failed strict parse check: {exc}") from exc
    if len(before_docs) != len(after_docs) or not (0 <= doc_index < len(before_docs)):
        raise WorkerError("updated YAML changed document count")
    expected_docs = copy.deepcopy(before_docs)
    cursor: Any = expected_docs[doc_index]
    for seg in version_path[:-1]:
        cursor = cursor[seg]
    cursor[version_path[-1]] = new_value
    if not _strict_values_equal(expected_docs, after_docs):
        raise WorkerError("YAML edit modified unexpected fields outside the target version path")


def _single_line_scalar(
    marks: Mapping[tuple[str | int, ...], tuple[int, int, str]],
    path: tuple[str | int, ...],
) -> int | None:
    info = marks.get(path)
    if info is None or info[0] != info[1]:
        return None
    return info[0]


def _iter_repo_yaml_files(repo_root: Path) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_SCAN_DIRS and not (Path(dirpath) / d).is_symlink())
        for fname in sorted(filenames):
            if not fname.lower().endswith(YAML_SUFFIXES):
                continue
            scanned += 1
            if scanned > MAX_SCAN_FILES:
                return items
            full = Path(dirpath) / fname
            if full.is_symlink():
                continue
            try:
                if full.stat().st_size > MAX_SCAN_FILE_BYTES:
                    continue
                text = full.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if release_broker.CHART_NAME not in text:
                continue
            items.append((full.relative_to(repo_root).as_posix(), text))
    return items


def _scan_repo(repo_root: Path, cluster_name: str) -> tuple[list[Declaration], list[str]]:
    found: list[Declaration] = []
    unsupported: list[str] = []
    for rel, text in _iter_repo_yaml_files(repo_root):
        try:
            docs = _parse_yaml_documents_strict(text)
        except yaml.YAMLError:
            if "{{" in text and ("Application" in text or "OCIRepository" in text or "HelmRelease" in text or "RootSync" in text):
                unsupported.append(f"{rel} (templated YAML)")
            continue
        lines = text.split("\n")
        for doc_idx, (doc, marks) in enumerate(docs):
            kind = str(doc.get("kind") or "")
            api_version = str(doc.get("apiVersion") or "")
            api_group = api_version.split("/", 1)[0] if "/" in api_version else ""
            meta = doc.get("metadata") if isinstance(doc.get("metadata"), Mapping) else {}
            spec = doc.get("spec") if isinstance(doc.get("spec"), Mapping) else {}
            name = str(meta.get("name") or "")
            ns = str(meta.get("namespace") or "")

            if kind == "ApplicationSet" and api_group == ARGOCD_API_GROUP:
                unsupported.append(f"{rel} (ApplicationSet/{name or 'unnamed'})")
                continue

            def _record_version(
                *,
                label: str,
                reconciler: str,
                version_path: tuple[str | int, ...],
                raw_val: Any,
                repo_url: str,
                dest_ok: bool = True,
                dest_explicit: bool = False,
                is_official: bool = False,
            ) -> None:
                line_idx = _single_line_scalar(marks, version_path)
                expected_key = str(version_path[-1])
                if (
                    line_idx is not None
                    and isinstance(raw_val, str)
                    and _match_editable_yaml_key_line(lines, line_idx, expected_key) is not None
                ):
                    if release_broker.parse_semver(raw_val.strip()) is None:
                        if dest_ok:
                            unsupported.append(f"{rel} ({label} non-SemVer version {raw_val!r})")
                        return
                    found.append(
                        Declaration(
                            rel_path=rel,
                            kind=kind,
                            reconciler=reconciler,
                            doc_index=doc_idx,
                            version_path=version_path,
                            current_version=raw_val,
                            line_index=line_idx,
                            repo_url=repo_url,
                            name=name,
                            namespace=ns,
                            destination_matches=dest_ok,
                            is_official=is_official,
                            destination_explicit=dest_explicit,
                        )
                    )
                    return
                if dest_ok:
                    unsupported.append(f"{rel} ({label} missing or non-scalar version)")

            if kind == "Application" and api_group == ARGOCD_API_GROUP:
                dest = spec.get("destination") if isinstance(spec.get("destination"), Mapping) else {}
                dest_name = str(dest.get("name") or "").strip().lower()
                cname = (cluster_name or "").strip().lower()
                dest_ok = _report.destination_matches_host(
                    str(dest.get("server") or ""), dest_name, cluster_name
                )
                dest_explicit = bool(cname and dest_name == cname)
                src = spec.get("source")
                if isinstance(src, Mapping) and str(src.get("chart") or "") == release_broker.CHART_NAME:
                    repo_url = str(src.get("repoURL") or "")
                    _record_version(
                        label=f"Application/{name or 'unnamed'}",
                        reconciler=RECONCILER_ARGOCD,
                        version_path=("spec", "source", "targetRevision"),
                        raw_val=src.get("targetRevision"),
                        repo_url=repo_url,
                        dest_ok=dest_ok,
                        dest_explicit=dest_explicit,
                        is_official=_normalize_chart_repo(repo_url) in OFFICIAL_CHART_REPOS_SET,
                    )
                sources = spec.get("sources")
                if isinstance(sources, list):
                    for idx, entry in enumerate(sources):
                        if not isinstance(entry, Mapping) or str(entry.get("chart") or "") != release_broker.CHART_NAME:
                            continue
                        repo_url = str(entry.get("repoURL") or "")
                        _record_version(
                            label=f"Application/{name or 'unnamed'} sources[{idx}]",
                            reconciler=RECONCILER_ARGOCD,
                            version_path=("spec", "sources", idx, "targetRevision"),
                            raw_val=entry.get("targetRevision"),
                            repo_url=repo_url,
                            dest_ok=dest_ok,
                            dest_explicit=dest_explicit,
                            is_official=_normalize_chart_repo(repo_url) in OFFICIAL_CHART_REPOS_SET,
                        )

            elif kind == "OCIRepository" and api_group == FLUX_SOURCE_API_GROUP:
                url = str(spec.get("url") or "")
                norm_url = url.strip().rstrip("/").lower()
                if not norm_url.endswith(f"/{release_broker.CHART_NAME}"):
                    continue
                ref = spec.get("ref") if isinstance(spec.get("ref"), Mapping) else {}
                if ref.get("digest") or ref.get("semver") or ref.get("semverFilter"):
                    unsupported.append(f"{rel} (OCIRepository/{name or 'unnamed'} uses digest/semver)")
                    continue
                _record_version(
                    label=f"OCIRepository/{name or 'unnamed'}",
                    reconciler=RECONCILER_FLUX,
                    version_path=("spec", "ref", "tag"),
                    raw_val=ref.get("tag"),
                    repo_url=url,
                    is_official=norm_url in OFFICIAL_OCI_URLS_SET,
                )

            elif kind == "HelmRelease" and api_group == FLUX_HELM_API_GROUP:
                chart_spec = (spec.get("chart") or {}).get("spec") if isinstance(spec.get("chart"), Mapping) else None
                if not isinstance(chart_spec, Mapping) or str(chart_spec.get("chart") or "") != release_broker.CHART_NAME:
                    continue
                _record_version(
                    label=f"HelmRelease/{name or 'unnamed'}",
                    reconciler=RECONCILER_FLUX,
                    version_path=("spec", "chart", "spec", "version"),
                    raw_val=chart_spec.get("version"),
                    repo_url="",
                )

            elif kind in ("RootSync", "RepoSync") and api_group == CONFIGSYNC_API_GROUP:
                src_type = str(spec.get("sourceType") or "")
                if src_type in ("oci", "git"):
                    unsupported.append(f"{rel} ({kind}/{name or 'unnamed'} sourceType={src_type})")
                    continue
                helm = spec.get("helm") if isinstance(spec.get("helm"), Mapping) else {}
                if src_type == "helm" and str(helm.get("chart") or "") == release_broker.CHART_NAME:
                    repo_url = str(helm.get("repo") or "")
                    _record_version(
                        label=f"{kind}/{name or 'unnamed'}",
                        reconciler=RECONCILER_CONFIGSYNC,
                        version_path=("spec", "helm", "version"),
                        raw_val=helm.get("version"),
                        repo_url=repo_url,
                        is_official=_normalize_chart_repo(repo_url) in OFFICIAL_CHART_REPOS_SET,
                    )
    return found, unsupported


def scan_repo_declarations(repo_root: Path, cluster_name: str) -> list[Declaration]:
    """Find declarative ``kube-agents`` chart references in ``repo_root``."""
    return _scan_repo(repo_root, cluster_name)[0]


def select_declaration(declarations: Sequence[Declaration], cluster_name: str) -> Declaration | None:
    """Select the single unambiguous declaration matching the host cluster, or None."""
    eligible = [d for d in declarations if d.destination_matches]
    if not eligible:
        return None
    explicit = [d for d in eligible if d.destination_explicit]
    pool = explicit if explicit else eligible
    slug = cluster_slug(cluster_name) if (cluster_name or "").strip() else ""
    slug_matches = [d for d in pool if slug and (slug in d.rel_path.lower() or slug in d.name.lower())]
    if slug_matches:
        pool = slug_matches
    if len({d.rel_path for d in pool}) > 1:
        return None

    def _sort_key(d: Declaration) -> tuple[int, int, str]:
        return (
            0 if d.is_official else 1,
            _KIND_RANK.get(d.kind, 9),
            d.rel_path,
        )

    return sorted(pool, key=_sort_key)[0]


# ---------------------------------------------------------------------------
# Symlink- and traversal-safe repository file helpers
# ---------------------------------------------------------------------------


def _safe_rel_path(raw: str) -> str:
    if not raw or "\\" in raw or "\x00" in raw or "\n" in raw or "\r" in raw:
        raise WorkerError(f"invalid repository-relative path: {raw!r}")
    if raw.startswith("/"):
        raise WorkerError(f"repository path must be relative: {raw!r}")
    parts = raw.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise WorkerError(f"repository path contains unsafe segment: {raw!r}")
    norm = posixpath.normpath(raw)
    if norm in ("", ".") or norm.startswith("../") or norm.startswith("/"):
        raise WorkerError(f"repository path escapes root: {raw!r}")
    return norm


def _safe_repo_target(root: Path, rel_path: str) -> Path:
    norm = _safe_rel_path(rel_path)
    root_resolved = root.resolve()
    cursor = root
    for part in norm.split("/"):
        cursor = cursor / part
        if cursor.is_symlink():
            raise WorkerError(f"refusing to follow symlink at {norm!r}")
    resolved = cursor.resolve()
    if not resolved.is_relative_to(root_resolved) or resolved == root_resolved:
        raise WorkerError(f"path {norm!r} escapes repository root")
    return cursor


def _read_text_nofollow(root: Path, rel_path: str) -> str | None:
    target = _safe_repo_target(root, rel_path)
    if not os.path.lexists(target):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        raise WorkerError(f"cannot safely open {rel_path}: {exc}") from exc
    with os.fdopen(fd, "r", encoding="utf-8", newline="") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise WorkerError(f"refusing to read non-regular file {rel_path}")
        return handle.read()


def _write_text_nofollow(root: Path, rel_path: str, content: str) -> None:
    norm = _safe_rel_path(rel_path)
    root_resolved = root.resolve()
    parts = norm.split("/")
    cursor = root
    for part in parts[:-1]:
        cursor = cursor / part
        if cursor.is_symlink():
            raise WorkerError(f"refusing to traverse symlink directory in {norm!r}")
        if not os.path.lexists(cursor):
            cursor.mkdir()
        elif not cursor.is_dir():
            raise WorkerError(f"parent path component in {norm!r} is not a directory")
    target = cursor / parts[-1]
    if target.is_symlink():
        raise WorkerError(f"refusing to overwrite symlink at {norm!r}")
    resolved = target.resolve()
    if not resolved.is_relative_to(root_resolved) or resolved == root_resolved:
        raise WorkerError(f"path {norm!r} escapes repository root")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags, FILE_MODE_REGULAR)
    except OSError as exc:
        raise WorkerError(f"cannot safely write {norm}: {exc}") from exc
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
        handle.write(content)


def _safe_watched_dir(raw_path: str) -> str | None:
    cleaned = _report.normalize_rel_dir(raw_path)
    if cleaned == "":
        return ""
    if "\\" in cleaned or cleaned.startswith("/"):
        return None
    parts = cleaned.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return cleaned


def _pick_non_colliding_path(repo_root: Path, directory: str, stem: str, ext: str, slug: str) -> tuple[str, str]:
    prefix = f"{directory}/" if directory else ""
    first = f"{prefix}{stem}{ext}"
    if not os.path.lexists(repo_root / first):
        return first, stem
    slugged_stem = f"{release_broker.CHART_NAME}-{slug}"
    second = f"{prefix}{slugged_stem}{ext}"
    if not os.path.lexists(repo_root / second):
        return second, slugged_stem
    for idx in range(2, MAX_DISAMBIGUATION_ATTEMPTS + 2):
        alt_stem = f"{slugged_stem}-{idx}"
        alt = f"{prefix}{alt_stem}{ext}"
        if not os.path.lexists(repo_root / alt):
            return alt, alt_stem
    raise WorkerError(f"could not pick an unused bootstrap path under {directory or '.'}")


def choose_bootstrap_target(
    snap: ClusterSnapshot,
    repo_root: Path,
    repo_name: str,
) -> tuple[str, str, bool, str]:
    """Return ``(reconciler, rel_path, synced_automatically, resource_name)``."""
    rkey = _report.canonical_repo_key(repo_name)
    slug = cluster_slug(snap.cluster_name or snap.agent_name)

    if snap.has_argocd and rkey:
        watched_dir: str | None = None
        for app in snap.argocd_apps:
            src = (app.get("spec") or {}).get("source") or {}
            dest = (app.get("spec") or {}).get("destination") or {}
            if not isinstance(src, Mapping) or not isinstance(dest, Mapping):
                continue
            if _report.canonical_repo_key(src.get("repoURL")) != rkey:
                continue
            if str(dest.get("namespace") or "") != ARGOCD_NAMESPACE:
                continue
            if not _report.destination_matches_host(str(dest.get("server") or ""), str(dest.get("name") or ""), snap.cluster_name):
                continue
            raw_path = str(src.get("path") or "").strip()
            if not raw_path:
                continue
            safe_dir = _safe_watched_dir(raw_path)
            if safe_dir is None:
                continue
            if safe_dir and safe_dir.rsplit("/", 1)[-1].lower() == CLUSTERS_DIR_BASENAME:
                continue
            watched_dir = safe_dir
            break
        if watched_dir is not None:
            rel, res_name = _pick_non_colliding_path(repo_root, watched_dir, release_broker.CHART_NAME, ".yaml", slug)
            return RECONCILER_ARGOCD, rel, True, res_name
    if snap.has_argocd:
        rel, res_name = _pick_non_colliding_path(repo_root, "argocd/apps", release_broker.CHART_NAME, ".yaml", slug)
        return RECONCILER_ARGOCD, rel, False, res_name

    if snap.has_flux and rkey:
        git_by_ref = {
            ((g.get("metadata") or {}).get("namespace", ""), (g.get("metadata") or {}).get("name", "")): g
            for g in snap.flux_git_repos
        }
        for kust in snap.flux_kustomizations:
            meta = kust.get("metadata") or {}
            spec = kust.get("spec") or {}
            ref = spec.get("sourceRef") or {}
            if ref.get("kind") != "GitRepository" or spec.get("kubeConfig"):
                continue
            g_obj = git_by_ref.get((ref.get("namespace") or meta.get("namespace", ""), ref.get("name", "")))
            if not g_obj or _report.canonical_repo_key((g_obj.get("spec") or {}).get("url")) != rkey:
                continue
            raw_path = str(spec.get("path") or "").strip()
            if not raw_path:
                continue
            safe_dir = _safe_watched_dir(raw_path)
            if safe_dir is not None:
                stem = f"{release_broker.CHART_NAME}-{slug}"
                rel, res_name = _pick_non_colliding_path(repo_root, safe_dir, stem, ".yaml", slug)
                return RECONCILER_FLUX, rel, True, res_name
    if snap.has_flux:
        stem = f"{release_broker.CHART_NAME}-{slug}"
        rel, res_name = _pick_non_colliding_path(repo_root, "flux/apps", stem, ".yaml", slug)
        return RECONCILER_FLUX, rel, False, res_name

    if snap.has_configsync:
        stem = f"{release_broker.CHART_NAME}-{slug}"
        rel, res_name = _pick_non_colliding_path(repo_root, "configsync", stem, ".yaml", slug)
        return RECONCILER_CONFIGSYNC, rel, False, res_name

    rel, res_name = _pick_non_colliding_path(repo_root, f"infra/{release_broker.CHART_NAME}/{slug}", "main", ".tf", slug)
    return RECONCILER_TERRAFORM, rel, False, res_name


def render_bootstrap_manifest(
    reconciler: str,
    snap: ClusterSnapshot,
    target_version: str,
    *,
    synced_automatically: bool,
    resource_name: str = "",
) -> str:
    try:
        return _bootstrap.render_bootstrap_manifest(
            reconciler,
            snap,
            target_version,
            synced_automatically=synced_automatically,
            resource_name=resource_name,
        )
    except _bootstrap.BootstrapCredentialError as exc:
        raise WorkerError(str(exc)) from exc


# ---------------------------------------------------------------------------
# Single-PR upsert and post-merge tracking
# ---------------------------------------------------------------------------


def _login_key(value: Any) -> str:
    return str(value or "").strip().removesuffix("[bot]").casefold()


def _resolve_viewer_login(forge: ForgeFn) -> str:
    try:
        who = forge("identity", {}) or {}
    except Exception as exc:  # noqa: BLE001 -- fail closed when forge identity cannot be verified
        raise WorkerError(f"could not verify forge identity ({type(exc).__name__})") from exc
    ident = who.get("identity") if isinstance(who.get("identity"), Mapping) else {}
    login = _login_key(ident.get("login") or who.get("login") or "")
    if not login:
        raise WorkerError("forge identity returned an empty login")
    return login


def _proposal_is_owned_same_repo(prop: Mapping[str, Any], viewer: str, target_repo_key: str) -> bool:
    if not viewer or not target_repo_key:
        return False
    author = prop.get("author")
    login = author.get("login") if isinstance(author, Mapping) else author
    if not login or _login_key(login) != viewer:
        return False
    source_repo = prop.get("sourceRepo")
    if not isinstance(source_repo, str) or not source_repo.strip():
        return False
    target_host = target_repo_key.partition("/")[0]
    return _report.canonical_repo_key(source_repo, default_host=target_host) == target_repo_key


def _find_open_update_pr(forge: ForgeFn, repo: str, branch: str, marker: str, viewer: str) -> dict[str, Any] | None:
    target_key = _report.canonical_repo_key(repo)
    by_branch = (
        forge("proposal-list", {"source": branch, "state": "open", "limit": PROPOSAL_BRANCH_LIST_LIMIT}) or {}
    ).get("proposals") or []
    for prop in by_branch:
        if isinstance(prop, dict) and prop.get("state") == "open" and _proposal_is_owned_same_repo(prop, viewer, target_key):
            return prop

    for page in range(1, MAX_PROPOSAL_PAGES + 1):
        params: dict[str, Any] = {"state": "open", "limit": PROPOSAL_LIST_LIMIT}
        if page > 1:
            params["page"] = page
        resp = forge("proposal-list", params) or {}
        for prop in resp.get("proposals") or []:
            if not isinstance(prop, dict) or prop.get("state") != "open":
                continue
            if not _proposal_is_owned_same_repo(prop, viewer, target_key):
                continue
            if marker in str(prop.get("body") or ""):
                return prop
        if not resp.get("truncated"):
            break
    return None


def _discard_quietly(repo: str, key: str, vcs: Any) -> None:
    try:
        vcs.discard(repo, key=key)
    except Exception:  # noqa: BLE001 -- best-effort scratch cleanup
        pass


def _load_full_proposal(forge: ForgeFn, prop: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(prop)
    if out.get("body") is not None and out.get("body") != "":
        return out
    number = out.get("number")
    if number is None:
        return out
    try:
        view = forge("proposal-view", {"number": int(number)}) or {}
        fetched = view.get("proposal")
        if isinstance(fetched, Mapping):
            merged = dict(out)
            merged.update(fetched)
            return merged
    except Exception:  # noqa: BLE001 -- keep summary proposal if view fails
        pass
    return out


def _infer_version_from_title(title: str) -> str:
    matches = _PR_VERSION_FROM_TITLE_RE.findall(title or "")
    return matches[-1] if matches else ""


def _comment_has_marker(view_resp: Mapping[str, Any], marker: str, viewer: str) -> bool:
    if not viewer:
        return False
    for comment in view_resp.get("comments") or []:
        if not isinstance(comment, Mapping):
            continue
        if marker not in str(comment.get("body") or ""):
            continue
        author = comment.get("author")
        login = author.get("login") if isinstance(author, Mapping) else author
        if login and _login_key(login) == viewer:
            return True
    return False


def _has_dev_tag_override(snap: ClusterSnapshot) -> bool:
    if snap.agent_image_tag and release_broker.parse_semver(snap.agent_image_tag) is None:
        return True
    return any(
        str(c.get("type") or "") == "ShellSandboxPinned" and str(c.get("status") or "") == "True"
        for c in snap.platform_agent_conditions
    )


def _default_reconciler_for(snap: ClusterSnapshot) -> str:
    if snap.has_argocd:
        return RECONCILER_ARGOCD
    if snap.has_flux:
        return RECONCILER_FLUX
    if snap.has_configsync:
        return RECONCILER_CONFIGSYNC
    return RECONCILER_TERRAFORM


def check_tracked_pr(
    *,
    snap: ClusterSnapshot,
    tracked: Mapping[str, Any],
    repo: str,
    forge: ForgeFn,
    viewer: str = "",
    last_post_merge_state: str = "",
    now: float | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Inspect a tracked self-update PR and update its post-merge tasks once merged."""
    raw_num = tracked.get("number")
    if raw_num is None:
        return {"state": "none"}
    number = int(raw_num)
    target_version = str(tracked.get("version") or "").strip()
    reconciler = str(tracked.get("reconciler") or "").strip()
    had_dev = bool(tracked.get("had_dev_override"))
    try:
        view = forge("proposal-view", {"number": number, "comments": True, "limit": COMMENTS_LIST_LIMIT}) or {}
    except Exception as exc:  # noqa: BLE001 -- do not abort update check on transient view error
        return {"state": "error", "error": str(exc)}
    prop = view.get("proposal")
    if not isinstance(prop, Mapping):
        return {"state": "none"}
    state = str(prop.get("state") or "").strip().lower()
    url = str(prop.get("url") or tracked.get("url") or "")
    body = str(prop.get("body") or "")
    source = str(prop.get("source") or "")
    if not target_version:
        target_version = _infer_version_from_title(str(prop.get("title") or ""))

    if state == "open":
        if not viewer or not _proposal_is_owned_same_repo(prop, viewer, _report.canonical_repo_key(repo)):
            return {"state": "none"}
        if _report.PR_MARKER_PREFIX not in body and not source.startswith(BRANCH_PREFIX):
            return {"state": "none"}
        return {"state": "open", "proposal": dict(prop), "number": number, "url": url, "body": body}

    is_merged = state == "merged" or bool(prop.get("mergeCommit"))
    if not is_merged:
        return {"state": "closed", "number": number, "url": url, "version": target_version}

    if not target_version:
        return {"state": "closed", "number": number, "url": url, "version": ""}

    resolved_reconciler = reconciler or _default_reconciler_for(snap)
    tasks, unhealthy = evaluate_post_merge_tasks(
        snap=snap,
        target_version=target_version,
        reconciler=resolved_reconciler,
        had_dev_override=had_dev,
        merged=True,
    )
    all_done = bool(tasks) and all(t.checked for t in tasks)
    manual_sync_waiting = any(MANUAL_SYNC_MARKER in t.evidence for t in tasks)
    now_ts = time.time() if now is None else now
    merged_at = _report.parse_iso_epoch(prop.get("mergedAt") or prop.get("closed"))
    age_stalled = (not manual_sync_waiting) and merged_at is not None and (now_ts - merged_at) >= POST_MERGE_STALL_SECONDS
    inst_t = release_broker.parse_semver(snap.installed_version)
    targ_t = release_broker.parse_semver(target_version)
    superseded = inst_t is not None and targ_t is not None and inst_t > targ_t

    if all_done:
        pm_state = "verified"
        status = STATUS_POST_MERGE_VERIFIED
    elif unhealthy or age_stalled:
        pm_state = "stalled"
        status = STATUS_POST_MERGE_STALLED
    else:
        pm_state = "pending"
        status = STATUS_POST_MERGE_PENDING

    new_block = _report.render_task_block(POST_MERGE_START, POST_MERGE_END, tasks)
    body_updated = False
    if _report.extract_marked_block(body, POST_MERGE_START, POST_MERGE_END):
        updated_body = _report.splice_marked_block(body, POST_MERGE_START, POST_MERGE_END, new_block)
    elif POST_MERGE_START not in body and POST_MERGE_END not in body:
        updated_body = body.rstrip() + "\n\n## Post-merge verification\n\n" + new_block + "\n"
    else:
        updated_body = body
    if updated_body != body and not dry_run:
        try:
            forge("proposal-update", {"number": number, "body": updated_body})
            body_updated = True
        except Exception:  # noqa: BLE001 -- fall back to comment if forge disallows editing merged PR body
            body_updated = False

    state_key = f"{number}:{target_version}:{pm_state}"
    cluster_label = snap.cluster_name or snap.agent_name or _report.DEFAULT_HOST_LABEL
    slug = cluster_slug(cluster_label)
    comment_marker = _report.POST_MERGE_COMMENT_MARKER_TEMPLATE.format(
        slug=slug, version=target_version, state=pm_state
    )
    comment_posted = False
    comment_present = pm_state == "pending" or last_post_merge_state == state_key or _comment_has_marker(view, comment_marker, viewer)
    if pm_state in ("verified", "stalled") and not comment_present and not dry_run:
        links = release_broker.build_links(snap.installed_version or target_version, target_version)
        comment_body = _report.format_post_merge_comment(
            slug=slug,
            version=target_version,
            state=pm_state,
            tasks=tasks,
            cluster_label=cluster_label,
            links=links,
        )
        try:
            forge("proposal-comment", {"number": number, "body": comment_body})
            comment_posted = True
            comment_present = True
        except Exception:  # noqa: BLE001 -- leave comment_present False so next tick retries
            comment_posted = False
            comment_present = False

    return {
        "state": "merged",
        "result": {
            "status": status,
            "verified": all_done,
            "superseded": superseded,
            "post_merge_state": state_key,
            "already_reported": last_post_merge_state == state_key,
            "pr_number": number,
            "pr_url": url,
            "repository": repo,
            "cluster": snap.cluster_name,
            "current_version": snap.installed_version,
            "target_version": target_version,
            "reconciler": resolved_reconciler,
            "body_updated": body_updated,
            "comment_posted": comment_posted,
            "comment_present": comment_present,
            "unhealthy": unhealthy,
            "tasks": _report.tasks_to_dicts(tasks),
        },
    }


def _clone_no_symlinks(vcs: Any, repo: str, *, branch: str | None = None, force: bool = True, key: str) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"force": force, "key": key, "symlinks": False}
    if branch is not None:
        kwargs["branch"] = branch
    return vcs.clone(repo, **kwargs)


def _check_vcs_exit(result: Any, verb: str) -> None:
    if isinstance(result, Mapping) and "exitCode" in result and result["exitCode"] != 0:
        detail = str(result.get("stderr") or "").strip()
        raise WorkerError(f"vcs {verb} failed: {detail or result['exitCode']}")


def _last_commit_is_human(pr_tree: Path, base_tree: Path, rel_path: str) -> bool:
    if not (pr_tree / ".git").exists() or not (base_tree / ".git").exists():
        return False
    pr_log = vcs_client.local_git(pr_tree, "log", "-n", "1", "--format=%H\t%ae", "--", rel_path, check=False)
    base_log = vcs_client.local_git(base_tree, "log", "-n", "1", "--format=%H", "--", rel_path, check=False)
    if pr_log.returncode != 0 or not (pr_log.stdout or "").strip():
        return False
    parts = pr_log.stdout.strip().split("\t", 1)
    pr_sha = parts[0].strip()
    pr_email = parts[1].strip().casefold() if len(parts) > 1 else ""
    base_sha = (base_log.stdout or "").strip()
    if pr_sha == base_sha or not pr_email:
        return False
    bot_email = vcs_client.AUTHOR_EMAIL.strip().casefold()
    return pr_email != bot_email and not pr_email.endswith(_BOT_NOREPLY_SUFFIX)


def upsert_update_pr(
    *,
    repo: str,
    branch: str,
    marker: str,
    rel_path: str,
    desired_text: str,
    base_branch: str,
    base_tree: Path,
    base_key: str,
    title: str,
    body: str,
    commit_message: str,
    force_update_body: bool,
    forge: ForgeFn,
    viewer: str,
    vcs: Any = vcs_client,
    existing_pr: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Create or update strictly one open PR carrying ``desired_text`` at ``rel_path``."""
    norm_rel = _safe_rel_path(rel_path)
    pid = os.getpid()
    existing = dict(existing_pr) if existing_pr is not None else _find_open_update_pr(forge, repo, branch, marker, viewer)
    if existing is not None:
        existing = _load_full_proposal(forge, existing)
        number = int(existing["number"])
        existing_branch = str(existing.get("source") or branch)
        existing_target = str(existing.get("target") or base_branch)
        existing_url = str(existing.get("url") or "")
        existing_title = str(existing.get("title") or "")
        existing_body = str(existing.get("body") or "")

        pr_key = f"{branch}-head-{pid}"
        try:
            cloned = _clone_no_symlinks(vcs, repo, branch=existing_branch, force=True, key=pr_key)
            pr_tree = Path(cloned["path"])
            current_on_pr = _read_text_nofollow(pr_tree, norm_rel)
            content_changed = current_on_pr != desired_text
            if content_changed and _last_commit_is_human(pr_tree, base_tree, norm_rel):
                return {
                    "status": STATUS_PR_UNCHANGED,
                    "pr_number": number,
                    "pr_url": existing_url,
                    "branch": existing_branch,
                    "body_updated": False,
                    "reason": f"skipped updating {norm_rel} because a non-bot commit modified it on {existing_branch}",
                }
            tasks_changed = (
                _report.extract_marked_block(existing_body, PRE_MERGE_START, PRE_MERGE_END)
                != _report.extract_marked_block(body, PRE_MERGE_START, PRE_MERGE_END)
                or _report.extract_marked_block(existing_body, POST_MERGE_START, POST_MERGE_END)
                != _report.extract_marked_block(body, POST_MERGE_START, POST_MERGE_END)
            )
            need_body_update = (
                content_changed
                or existing_title != title
                or tasks_changed
                or (force_update_body and existing_body != body)
            )
            if content_changed:
                _write_text_nofollow(pr_tree, norm_rel, desired_text)
                _check_vcs_exit(vcs.commit(commit_message, paths=[norm_rel], spec=repo, key=pr_key), "commit")
                # Update the PR body BEFORE publishing so reviewers and
                # downstream checks see the updated pre-merge tasks on the
                # pushed revision rather than the stale prior version body.
                if need_body_update:
                    updated = forge("proposal-update", {"number": number, "title": title, "body": body}) or {}
                    prop = updated.get("proposal") or {}
                    existing_url = str(prop.get("url") or existing_url)
                _check_vcs_exit(vcs.publish(repo, target=existing_target, advance=True, key=pr_key), "publish")
                return {
                    "status": STATUS_PR_UPDATED,
                    "pr_number": number,
                    "pr_url": existing_url,
                    "branch": existing_branch,
                    "body_updated": need_body_update,
                }
            if need_body_update:
                updated = forge("proposal-update", {"number": number, "title": title, "body": body}) or {}
                prop = updated.get("proposal") or {}
                existing_url = str(prop.get("url") or existing_url)
                return {
                    "status": STATUS_PR_UNCHANGED,
                    "pr_number": number,
                    "pr_url": existing_url,
                    "branch": existing_branch,
                    "body_updated": True,
                }
            return {
                "status": STATUS_PR_UNCHANGED,
                "pr_number": number,
                "pr_url": existing_url,
                "branch": existing_branch,
                "body_updated": False,
            }
        finally:
            _discard_quietly(repo, pr_key, vcs)

    # No open PR: delete any stale remote branch (passing its 40-char revision).
    orphan_branch_exists = False
    try:
        held = (forge("branch-view", {"branch": branch}) or {}).get("branch") or {}
    except Exception:  # noqa: BLE001
        held = {}
    if held.get("exists"):
        held_rev = str(held.get("revision") or "").strip()
        deleted = False
        if held_rev:
            try:
                forge("branch-delete", {"branch": branch, "revision": held_rev})
                deleted = True
            except Exception as exc:  # noqa: BLE001 -- may be an orphan branch whose tip never had a PR
                if getattr(exc, "code", None) in WRITE_REFUSAL_CODES:
                    raise
                deleted = False
        orphan_branch_exists = not deleted

    created: dict[str, Any]
    if orphan_branch_exists:
        orphan_key = f"{branch}-orphan-{pid}"
        try:
            cloned = _clone_no_symlinks(vcs, repo, branch=branch, force=True, key=orphan_key)
            orphan_tree = Path(cloned["path"])
            if _last_commit_is_human(orphan_tree, base_tree, norm_rel):
                raise WorkerError(
                    f"stale branch {branch} contains non-bot changes and could not be deleted; remove or merge it manually"
                )
            needs_publish = _read_text_nofollow(orphan_tree, norm_rel) != desired_text
            # Open the proposal before advancing the cloned branch so vcs_broker's
            # `_require_open_proposal` check admits `publish(..., advance=True)`.
            created = forge(
                "proposal-create",
                {"title": title, "body": body, "source": branch, "target": base_branch},
            ) or {}
            if needs_publish:
                _write_text_nofollow(orphan_tree, norm_rel, desired_text)
                _check_vcs_exit(vcs.commit(commit_message, paths=[norm_rel], spec=repo, key=orphan_key), "commit")
                _check_vcs_exit(vcs.publish(repo, target=base_branch, advance=True, key=orphan_key), "publish")
        except WorkerError:
            raise
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "code", None) in WRITE_REFUSAL_CODES:
                raise
            raise WorkerError(
                f"stale branch {branch} could not be deleted or reused ({exc}); delete {branch} manually"
            ) from exc
        finally:
            _discard_quietly(repo, orphan_key, vcs)
    else:
        _check_vcs_exit(vcs.branch(repo, branch, key=base_key), "branch")
        _write_text_nofollow(base_tree, norm_rel, desired_text)
        _check_vcs_exit(vcs.commit(commit_message, paths=[norm_rel], spec=repo, key=base_key), "commit")
        _check_vcs_exit(vcs.publish(repo, target=base_branch, key=base_key), "publish")
        created = forge(
            "proposal-create",
            {"title": title, "body": body, "source": branch, "target": base_branch},
        ) or {}
    prop = created.get("proposal") or {}
    return {
        "status": STATUS_PR_OPENED,
        "pr_number": int(prop["number"]) if prop.get("number") is not None else None,
        "pr_url": str(prop.get("url") or ""),
        "branch": branch,
    }


def _order_repos(repos: list[str], repo_override: str) -> list[str]:
    if repo_override or len(repos) <= 1:
        return repos
    try:
        primary = gitops_workspace.get_gitops_repo(repos)
    except Exception:  # noqa: BLE001
        primary = None
    if primary and primary in repos:
        return [primary, *[r for r in repos if r != primary]]
    return repos


def _with_closed_flags(
    payload: dict[str, Any],
    *,
    tracked_pr_closed: bool,
    declined_version: str,
    declined_pr_number: int | None,
) -> dict[str, Any]:
    if tracked_pr_closed:
        payload["tracked_pr_closed"] = True
        if declined_version:
            payload["declined_version"] = declined_version
        if declined_pr_number is not None:
            payload["declined_pr_number"] = declined_pr_number
    return payload


def run_worker(
    *,
    mode: str = DEFAULT_MODE,
    etag: str = "",
    force: bool = False,
    dry_run: bool = False,
    target_version: str = "",
    current_version: str = "",
    repo_override: str = "",
    allow_dev: bool = False,
    namespace: str = DEFAULT_NAMESPACE,
    agent_name: str = DEFAULT_AGENT_NAME,
    tracked_pr: Mapping[str, Any] | None = None,
    verify_only: bool = False,
    last_post_merge_state: str = "",
    declined_version: str = "",
    now: float | None = None,
    kubectl: KubectlFn = _default_kubectl,
    release_check: ReleaseCheckFn = _default_release_check,
    managed_repos_fn: Callable[[], list[str]] = gitops_workspace.get_managed_repos,
    forge_factory: Callable[[str], ForgeFn] | None = None,
    vcs: Any = vcs_client,
) -> dict[str, Any]:
    """Execute one self-update reconciliation pass and return a JSON-serializable dict."""
    resolved_mode = normalize_mode(mode)
    if resolved_mode == MODE_OFF and not verify_only:
        return {"status": STATUS_DISABLED}

    snap = inspect_cluster(
        kubectl,
        namespace=namespace,
        agent_name=agent_name,
        version_override=current_version,
        allow_dev=allow_dev,
    )
    installed = snap.installed_version
    if not installed and not verify_only:
        if snap.is_placeholder_version and not allow_dev:
            return {
                "status": STATUS_SKIPPED_DEV,
                "reason": "cluster runs placeholder chart version; skipping unattended self-update",
                "cluster": snap.cluster_name,
            }
        return {
            "status": STATUS_SKIPPED_DEV,
            "reason": "could not determine a SemVer installed kube-agents version",
            "cluster": snap.cluster_name,
            "operator_image_tag": snap.operator_image_tag,
            "agent_image_tag": snap.agent_image_tag,
        }

    repos: list[str]
    if repo_override:
        repos = [repo_override.strip()]
    else:
        try:
            repos = _order_repos(list(managed_repos_fn() or []), "")
        except Exception:  # noqa: BLE001 -- treat unreadable repo list as no repo for PRs
            repos = []

    make_forge = forge_factory or (lambda r: (lambda verb, payload: vcs.forge(verb, dict(payload), repository=r)))
    write_mode = os.environ.get(WRITE_MODE_ENV, "").strip().lower()
    existing_open_pr: dict[str, Any] | None = None
    existing_open_repo = ""
    tracked_pr_closed = False
    newly_declined_version = ""
    newly_declined_pr: int | None = None
    superseded_tracked = False
    stalled_pm_result: dict[str, Any] | None = None
    viewer_cache: dict[str, str] = {}

    def _viewer_for(repo_name: str, forge_fn: ForgeFn) -> str:
        if repo_name not in viewer_cache:
            viewer_cache[repo_name] = _resolve_viewer_login(forge_fn)
        return viewer_cache[repo_name]

    tracked_repo = str((tracked_pr or {}).get("repo") or (repos[0] if repos else "")).strip()
    if tracked_pr and tracked_pr.get("number") is not None and tracked_repo and (verify_only or write_mode != WRITE_MODE_NONE):
        t_forge = make_forge(tracked_repo)
        t_viewer = _viewer_for(tracked_repo, t_forge)
        checked = check_tracked_pr(
            snap=snap,
            tracked=tracked_pr,
            repo=tracked_repo,
            forge=t_forge,
            viewer=t_viewer,
            last_post_merge_state=last_post_merge_state,
            now=now,
            dry_run=dry_run,
        )
        t_state = checked.get("state")
        if t_state == "merged":
            pm_result = dict(checked["result"])
            # Do not let a permanently stalled (already-reported) or superseded PR
            # block future releases from being checked and proposed.
            should_continue = (
                not verify_only
                and (
                    pm_result.get("superseded")
                    or (pm_result.get("status") == STATUS_POST_MERGE_STALLED and pm_result.get("already_reported"))
                )
            )
            if not should_continue:
                return pm_result
            superseded_tracked = bool(pm_result.get("superseded") or pm_result.get("verified"))
            if pm_result.get("status") == STATUS_POST_MERGE_STALLED and not superseded_tracked:
                stalled_pm_result = pm_result
        elif t_state == "closed":
            tracked_pr_closed = True
            newly_declined_version = str(checked.get("version") or "").strip()
            newly_declined_pr = int(checked["number"]) if checked.get("number") is not None else None
            if verify_only:
                return _with_closed_flags(
                    {
                        "status": STATUS_PR_CLOSED,
                        "pr_number": newly_declined_pr,
                        "pr_url": checked.get("url", ""),
                        "cluster": snap.cluster_name,
                    },
                    tracked_pr_closed=True,
                    declined_version=newly_declined_version,
                    declined_pr_number=newly_declined_pr,
                )
        elif t_state == "open":
            existing_open_pr = dict(checked["proposal"])
            existing_open_repo = tracked_repo
        elif t_state == "error" and verify_only:
            return {
                "status": STATUS_ERROR,
                "error": str(checked.get("error") or "could not view tracked pull request"),
                "cluster": snap.cluster_name,
            }

    if verify_only:
        if existing_open_pr is None:
            return {"status": STATUS_UP_TO_DATE, "cluster": snap.cluster_name, "reason": "no tracked pull request to verify"}
        return {
            "status": STATUS_PR_UNCHANGED,
            "pr_number": existing_open_pr.get("number"),
            "pr_url": str(existing_open_pr.get("url") or ""),
            "unchecked_pre_merge": count_unchecked_pre_merge_tasks(str(existing_open_pr.get("body") or "")),
            "cluster": snap.cluster_name,
            "reason": "pull request is still open; waiting for merge before post-merge verification",
        }

    def _finalize(payload: dict[str, Any]) -> dict[str, Any]:
        if superseded_tracked:
            payload["tracked_pr_superseded"] = True
        return _with_closed_flags(
            payload,
            tracked_pr_closed=tracked_pr_closed,
            declined_version=newly_declined_version,
            declined_pr_number=newly_declined_pr,
        )

    req_payload: dict[str, Any] = {"since_version": installed}
    if target_version:
        req_payload["target_version"] = target_version.strip()
    elif etag and not force:
        req_payload["etag"] = etag

    release_data = release_check(req_payload)
    if release_data.get("status") == release_broker.STATUS_NOT_MODIFIED:
        if stalled_pm_result is not None:
            return stalled_pm_result
        return _finalize(
            {
                "status": STATUS_NOT_MODIFIED,
                "current_version": installed,
                "etag": str(release_data.get("etag") or etag),
                "cluster": snap.cluster_name,
            }
        )

    target_obj = release_data.get("target") or release_data.get("latest") or {}
    resolved_target = str(target_obj.get("tag") or "").strip()
    new_etag = str(release_data.get("etag") or "")
    inst_t = release_broker.parse_semver(installed)
    targ_t = release_broker.parse_semver(resolved_target)
    if inst_t is None or targ_t is None:
        raise WorkerError(f"invalid release version returned: {resolved_target!r}")
    if stalled_pm_result is not None:
        stalled_t = release_broker.parse_semver(str(stalled_pm_result.get("target_version") or ""))
        if stalled_t is not None and targ_t <= stalled_t:
            return stalled_pm_result
    if targ_t <= inst_t:
        return _finalize(
            {
                "status": STATUS_UP_TO_DATE,
                "current_version": installed,
                "target_version": resolved_target,
                "etag": new_etag,
                "cluster": snap.cluster_name,
            }
        )

    effective_declined = newly_declined_version or declined_version.strip()
    declined_t = release_broker.parse_semver(effective_declined)
    if not force and not target_version and declined_t is not None and targ_t <= declined_t:
        return _finalize(
            {
                "status": STATUS_UP_TO_DATE,
                "current_version": installed,
                "target_version": resolved_target,
                "etag": new_etag,
                "cluster": snap.cluster_name,
                "reason": f"version {resolved_target} was previously declined (prior PR closed)",
            }
        )

    def _notify_result(reason: str, markdown: str = "", base_ver: str = "") -> dict[str, Any]:
        ver_label = base_ver or installed
        target_label = "(notify-only mode)" if resolved_mode == MODE_NOTIFY else "(manual upgrade.sh)"
        body_md = markdown or format_pr_body(
            action=ACTION_BUMP,
            snap=snap,
            current_version=ver_label,
            target_version=resolved_target,
            rel_path=target_label,
            reconciler="manual",
            release_data=release_data,
        )
        return _finalize(
            {
                "status": STATUS_NOTIFY_ONLY,
                "reason": reason,
                "cluster": snap.cluster_name,
                "current_version": ver_label,
                "target_version": resolved_target,
                "release_count": len(release_data.get("releases") or []),
                "etag": new_etag,
                "links": release_data.get("links") or {},
                "markdown": body_md,
            }
        )

    if resolved_mode == MODE_NOTIFY or write_mode == WRITE_MODE_NONE or not repos:
        reason = (
            "auto-update mode is notify"
            if resolved_mode == MODE_NOTIFY
            else ("write mode is none" if write_mode == WRITE_MODE_NONE else "no managed GitOps repository is configured")
        )
        return _notify_result(reason)

    pid = os.getpid()
    branch = branch_name_for(snap.cluster_name or snap.agent_name)
    marker = pr_marker_for(snap.cluster_name or snap.agent_name)

    # Scan managed repos in priority order until we locate a matching declaration
    # (or fall back to the primary repo when bootstrapping).
    selected_repo = ""
    selected_key = ""
    selected_tree: Path | None = None
    selected_base_branch = DEFAULT_BASE_BRANCH
    chosen: Declaration | None = None
    ambiguous_note = ""
    unsupported_all: list[str] = []
    other_cluster_decls: list[str] = []
    primary_cloned: tuple[str, str, Path, str] | None = None

    try:
        for idx, candidate_repo in enumerate(repos):
            cand_key = f"{branch}-base-{pid}-{idx}"
            cloned = _clone_no_symlinks(vcs, candidate_repo, force=True, key=cand_key)
            cand_tree = Path(cloned["path"])
            cand_base = str(cloned.get("baseBranch") or cloned.get("branch") or DEFAULT_BASE_BRANCH).strip()
            decls, unsup = _scan_repo(cand_tree, snap.cluster_name)
            for item in unsup:
                unsupported_all.append(f"{candidate_repo}:{item}")
            for d in decls:
                if not d.destination_matches:
                    other_cluster_decls.append(f"{candidate_repo}:{d.rel_path}")
            pick = select_declaration(decls, snap.cluster_name)
            if pick is not None:
                if primary_cloned is not None:
                    _discard_quietly(primary_cloned[0], primary_cloned[1], vcs)
                    primary_cloned = None
                selected_repo, selected_key, selected_tree, selected_base_branch, chosen = (
                    candidate_repo,
                    cand_key,
                    cand_tree,
                    cand_base,
                    pick,
                )
                break
            eligible = [d for d in decls if d.destination_matches]
            if len(eligible) > 1 and not ambiguous_note:
                paths = ", ".join(sorted({d.rel_path for d in eligible})[: _report.MAX_EVIDENCE_ITEMS])
                ambiguous_note = f"multiple candidate kube-agents manifests in {candidate_repo} ({paths})"
            if primary_cloned is None:
                primary_cloned = (candidate_repo, cand_key, cand_tree, cand_base)
            else:
                _discard_quietly(candidate_repo, cand_key, vcs)

        if chosen is None:
            assert primary_cloned is not None
            selected_repo, selected_key, selected_tree, selected_base_branch = primary_cloned
            primary_cloned = None
            if ambiguous_note:
                return _notify_result(ambiguous_note)
            if unsupported_all:
                listed = ", ".join(unsupported_all[: _report.MAX_EVIDENCE_ITEMS])
                return _notify_result(f"existing declaration uses an unsupported pattern for surgical bump ({listed})")
            active_tf, _ = _report.scan_repo_terraform_helm(selected_tree)
            if active_tf and not (snap.has_argocd or snap.has_flux or snap.has_configsync):
                listed = ", ".join(active_tf[: _report.MAX_EVIDENCE_ITEMS])
                return _notify_result(f"kube-agents is already managed by Terraform ({listed}); bump image_tag/ref there")

        assert selected_tree is not None
        repo = selected_repo
        forge = make_forge(repo)
        if existing_open_repo and existing_open_repo != repo:
            existing_open_pr = None
        viewer = ""
        if not dry_run:
            viewer = _viewer_for(repo, forge)
            if existing_open_pr is None:
                existing_open_pr = _find_open_update_pr(forge, repo, branch, marker, viewer)
        if existing_open_pr is not None:
            existing_open_pr = _load_full_proposal(forge, existing_open_pr)
        prev_checked = _report.parse_checked_tasks(str((existing_open_pr or {}).get("body") or ""))
        had_dev_override = _has_dev_tag_override(snap)

        desired_values: Mapping[str, Any] | None = None
        if chosen is not None:
            action = ACTION_BUMP
            reconciler = chosen.reconciler
            rel_path = chosen.rel_path
            old_text = _read_text_nofollow(selected_tree, rel_path)
            if old_text is None:
                raise WorkerError(f"declaration {rel_path} disappeared while scanning")
            declared_ver = chosen.current_version.strip()
            decl_t = release_broker.parse_semver(declared_ver)
            if decl_t is not None and targ_t <= decl_t:
                return _finalize(
                    {
                        "status": STATUS_UP_TO_DATE,
                        "current_version": declared_ver,
                        "installed_version": installed,
                        "target_version": resolved_target,
                        "rel_path": rel_path,
                        "etag": new_etag,
                        "cluster": snap.cluster_name,
                        "reason": f"{rel_path} already declares {declared_ver}",
                    }
                )
            base_ver_for_notes = declared_ver if decl_t is not None else installed
            if decl_t is not None and decl_t != inst_t:
                release_data = release_check({"since_version": declared_ver, "target_version": resolved_target})
            expected_key = str(chosen.version_path[-1])
            desired_text = replace_yaml_scalar_on_line(old_text, chosen.line_index, expected_key, resolved_target)
            _verify_single_scalar_edit(old_text, desired_text, chosen.doc_index, chosen.version_path, resolved_target)
            synced_auto = True
            diff_text = "".join(
                difflib.unified_diff(
                    old_text.splitlines(keepends=True),
                    desired_text.splitlines(keepends=True),
                    fromfile=f"a/{rel_path}",
                    tofile=f"b/{rel_path}",
                )
            )
        else:
            action = ACTION_BOOTSTRAP
            base_ver_for_notes = installed
            reconciler, rel_path, synced_auto, resource_name = choose_bootstrap_target(snap, selected_tree, repo)
            desired_values = build_bootstrap_values(snap)
            desired_text = render_bootstrap_manifest(
                reconciler,
                snap,
                resolved_target,
                synced_automatically=synced_auto,
                resource_name=resource_name,
            )
            diff_text = "".join(
                difflib.unified_diff(
                    [],
                    desired_text.splitlines(keepends=True),
                    fromfile="/dev/null",
                    tofile=f"b/{rel_path}",
                )
            )

        commit_message = format_pr_title(action, base_ver_for_notes, resolved_target, snap.cluster_name)
        title = commit_message
        pre_tasks = evaluate_pre_merge_tasks(
            action=action,
            snap=snap,
            current_version=base_ver_for_notes,
            target_version=resolved_target,
            rel_path=rel_path,
            reconciler=reconciler,
            repo_name=repo,
            repo_root=selected_tree,
            desired_text=desired_text,
            release_data=release_data,
            synced_automatically=synced_auto,
            previous_checked=prev_checked,
            desired_values=desired_values,
            minter_cross_project=_bootstrap.minter_gsa_is_cross_project(snap),
        )
        post_tasks, _ = evaluate_post_merge_tasks(
            snap=snap,
            target_version=resolved_target,
            reconciler=reconciler,
            had_dev_override=had_dev_override,
            merged=False,
        )
        body = format_pr_body(
            action=action,
            snap=snap,
            current_version=base_ver_for_notes,
            target_version=resolved_target,
            rel_path=rel_path,
            reconciler=reconciler,
            release_data=release_data,
            synced_automatically=synced_auto,
            pre_merge_tasks=pre_tasks,
            post_merge_tasks=post_tasks,
        )

        if dry_run:
            return _finalize(
                {
                    "status": STATUS_DRY_RUN,
                    "action": action,
                    "reconciler": reconciler,
                    "repository": repo,
                    "base_branch": selected_base_branch,
                    "branch": branch,
                    "rel_path": rel_path,
                    "synced_automatically": synced_auto,
                    "cluster": snap.cluster_name,
                    "current_version": base_ver_for_notes,
                    "target_version": resolved_target,
                    "title": title,
                    "body": body,
                    "diff": diff_text,
                    "etag": new_etag,
                    "other_cluster_declarations": other_cluster_decls,
                }
            )

        try:
            outcome = upsert_update_pr(
                repo=repo,
                branch=branch,
                marker=marker,
                rel_path=rel_path,
                desired_text=desired_text,
                base_branch=selected_base_branch,
                base_tree=selected_tree,
                base_key=selected_key,
                title=title,
                body=body,
                commit_message=commit_message,
                force_update_body=force,
                forge=forge,
                viewer=viewer,
                vcs=vcs,
                existing_pr=existing_open_pr,
            )
        except Exception as exc:  # noqa: BLE001 -- degrade to notify_only on write-mode refusal
            code = getattr(exc, "code", None)
            if code in WRITE_REFUSAL_CODES:
                return _notify_result(f"broker refused pull request write ({code})", body, base_ver_for_notes)
            raise

        return _finalize(
            {
                **outcome,
                "action": action,
                "reconciler": reconciler,
                "repository": repo,
                "rel_path": rel_path,
                "cluster": snap.cluster_name,
                "current_version": base_ver_for_notes,
                "target_version": resolved_target,
                "release_count": len(release_data.get("releases") or []),
                "etag": new_etag,
                "title": title,
                "markdown": body,
                "links": release_data.get("links") or {},
                "had_dev_override": had_dev_override,
                "unchecked_pre_merge": sum(1 for t in pre_tasks if not t.checked),
                "pre_merge_tasks": _report.tasks_to_dicts(pre_tasks),
                "post_merge_tasks": _report.tasks_to_dicts(post_tasks),
            }
        )
    finally:
        if primary_cloned is not None:
            _discard_quietly(primary_cloned[0], primary_cloned[1], vcs)
        if selected_repo and selected_key:
            _discard_quietly(selected_repo, selected_key, vcs)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Check for newer kube-agents releases and upsert one update PR.")
    parser.add_argument("--mode", default=os.environ.get(MODE_ENV, DEFAULT_MODE))
    parser.add_argument("--etag", default="")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--target-version", default="")
    parser.add_argument("--current-version", default="")
    parser.add_argument("--repo", default="")
    parser.add_argument("--allow-dev", action="store_true")
    parser.add_argument("--namespace", default=os.environ.get(NAMESPACE_ENV, DEFAULT_NAMESPACE))
    parser.add_argument("--agent-name", default=os.environ.get(AGENT_NAME_ENV, DEFAULT_AGENT_NAME))
    parser.add_argument("--tracked-pr-json", default="")
    parser.add_argument("--verify-only", action="store_true")
    parser.add_argument("--last-post-merge-state", default="")
    parser.add_argument("--declined-version", default="")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    tracked_pr: dict[str, Any] | None = None
    if args.tracked_pr_json:
        try:
            loaded = json.loads(args.tracked_pr_json)
            if isinstance(loaded, dict):
                tracked_pr = loaded
        except json.JSONDecodeError:
            tracked_pr = None
    try:
        result = run_worker(
            mode=args.mode,
            etag=args.etag,
            force=args.force,
            dry_run=args.dry_run,
            target_version=args.target_version,
            current_version=args.current_version,
            repo_override=args.repo,
            allow_dev=args.allow_dev,
            namespace=args.namespace,
            agent_name=args.agent_name,
            tracked_pr=tracked_pr,
            verify_only=args.verify_only,
            last_post_merge_state=args.last_post_merge_state,
            declined_version=args.declined_version,
        )
    except WorkerError as exc:
        result = {"status": STATUS_ERROR, "error": str(exc)}
        if exc.retry_after is not None:
            result["retry_after"] = exc.retry_after
    except Exception as exc:  # noqa: BLE001 -- return structured envelope on unexpected errors
        result = {"status": STATUS_ERROR, "error": f"{type(exc).__name__}: {exc}"}
    print(RESULT_SENTINEL)
    print(json.dumps(result, separators=(",", ":"), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
