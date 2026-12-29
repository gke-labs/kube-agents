"""Secret-free Helm values and GitOps/Terraform bootstrap rendering for self-update.

Pure functions with no ``kubectl``, network, or VCS I/O. Every rendered manifest
is screened with :func:`credential_shapes.find_credential_shape` before return.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

import yaml

import credential_shapes
import release_broker
import repo_ref

RECONCILER_ARGOCD = "argocd"
RECONCILER_FLUX = "flux"
RECONCILER_CONFIGSYNC = "configsync"
RECONCILER_TERRAFORM = "terraform"

DEFAULT_NAMESPACE = "kubeagents-system"
DEFAULT_AGENT_NAME = "platform-agent"
DEFAULT_CHART_REPO = release_broker.OFFICIAL_CHART_REPOS[0]
DEFAULT_OCI_CHART_URL = release_broker.OFFICIAL_OCI_CHART_URLS[0]
DEFAULT_CREDENTIALS_NAME = "platform-agent-secrets"
SHELL_KEYS_NAME_SUFFIX = "-shell-authorized-keys"
DEFAULT_SHELL_KEYS_NAME = f"{DEFAULT_AGENT_NAME}{SHELL_KEYS_NAME_SUFFIX}"
DEFAULT_MINTER_APP_CRED_NAME = "github-app-credentials"
DEFAULT_TF_CA_BUNDLE_KEY = "ca.crt"
MIN_TCP_PORT = 1
MAX_TCP_PORT = 65535
# Maps (path, ...) inside `build_bootstrap_values()` output to the matching
# `terraform/examples/full-install` input variable name.
TF_LITELLM_VALUE_MAPPINGS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("litellm", "modelDefaultName"), "model_default_name"),
    (("litellm", "maxTokens"), "model_max_tokens"),
    (("litellm", "envFromSecret"), "litellm_env_secret_name"),
    (("litellm", "openaiCompatible", "apiBase"), "openai_compatible_api_base"),
    (("litellm", "openaiCompatible", "targetPort"), "openai_compatible_target_port"),
    (("litellm", "openaiCompatible", "egressCIDRs"), "openai_compatible_egress_cidrs"),
    (("litellm", "vertex", "projectId"), "vertex_project_id"),
    (("litellm", "vertex", "location"), "vertex_location"),
)
# `values["litellm"]` top-level keys handled specially or lacking a direct
# `terraform/examples/full-install` variable counterpart.
TF_UNMAPPED_LITELLM_KEYS = frozenset(
    {
        "enabled",
        "masterKey",
        "podMonitoring",
        "modelProvider",
        "reasoningEffort",
        "dropParams",
        "otel",
        "replicaCount",
        "fallback",
    }
)
DEFAULT_TERRAFORM_MODULE_SUBDIR = "terraform/examples/full-install"
TIER_API_VERSION = "kubeagents.x-k8s.io/v1alpha1/Tier"
ARGOCD_IN_CLUSTER_SERVER = "https://kubernetes.default.svc"
ARGOCD_NAMESPACE = "argocd"
ARGOCD_COMPARE_OPTIONS_KEY = "argocd.argoproj.io/compare-options"
ARGOCD_COMPARE_OPTIONS_VAL = "ServerSideDiff=true"
ARGOCD_API_VERSION = "argoproj.io/v1alpha1"
ARGOCD_PROJECT_DEFAULT = "default"
FLUX_NAMESPACE = "flux-system"
FLUX_OCI_API_VERSION = "source.toolkit.fluxcd.io/v1"
FLUX_HELM_API_VERSION = "helm.toolkit.fluxcd.io/v2"
FLUX_SYNC_INTERVAL = "15m"
FLUX_CRD_POLICY = "CreateReplace"
CONFIGSYNC_NAMESPACE = "config-management-system"
CONFIGSYNC_API_VERSION = "configsync.gke.io/v1beta1"
CONFIGSYNC_SOURCE_TYPE_HELM = "helm"
CONFIGSYNC_AUTH_NONE = "none"
WI_ANNOTATION_KEY = "iam.gke.io/gcp-service-account"
DEFAULT_MODEL_PROVIDER = "vertex_ai"
VERTEX_PROVIDER = "vertex_ai"
OPENAI_COMPAT_PROVIDER = "openai_compatible"
HOSTED_VLLM_PROVIDER = "hosted_vllm"
DEFAULT_LITELLM_REPLICAS = 2
CLUSTER_MODE_STANDARD = "standard"
DEFAULT_HOST_LABEL = "host"
YAML_DUMP_WIDTH = 120

_HERMES_PASSTHROUGH_KEYS = ("agentHome", "dashboardEnabled", "pluginsDebug")
_HARNESS_PASSTHROUGH_KEYS = ("tuning", "universeDomain")
_GITHUB_PASSTHROUGH_KEYS = ("org", "gitRepo")
_CHAT_INTEGRATION_KEYS = ("googleChat", "slack", "teams")
_INTEGRATION_LIST_KEYS = ("forges", "repositories", "mcpServers")
_INTEGRATION_MAP_KEYS = ("billingExport",)
_PLATFORM_AGENT_PASSTHROUGH_KEYS = ("proxy", "networkPolicy", "schedules", "storage", "annotations", "healthRules")
_DEPLOYMENT_PASSTHROUGH_KEYS = ("availability", "sizingProfile", "credentialProxy", "agentAPIAuth", "autonomyPilot")
_SECURITY_PASSTHROUGH_KEYS = (
    "scopedServiceAccountPool",
    "workloadIdentityFederation",
    "disallowSecretsRead",
    "tierIdentity",
    "builtinTierExtraReadRules",
)
# Keys whose values are Kubernetes object references rather than inline credentials.
_ALLOWED_REF_KEY_SUFFIXES = ("Ref", "Refs", "Name", "Names", "Key", "Path", "Env")
_K8S_SCHEDULING_SUBTREE_KEYS = frozenset(
    {"affinity", "tolerations", "topologySpreadConstraints", "matchExpressions", "matchFields"}
)
_K8S_SAFE_FIELD_NAMES = frozenset(
    {
        "topologyKey",
        "matchLabelKeys",
        "mismatchLabelKeys",
        "disallowSecretsRead",
        "apiServerSecretRef",
        "appTokenSecretRef",
        "botTokenSecretRef",
        "agentAPIAuth",
    }
)
_GITHUB_FORGE_PROVIDERS = frozenset({"github", "ghes", "github_enterprise", "github-enterprise"})
_NON_GITHUB_FORGE_NAMES = frozenset({"gitlab", "bitbucket", "bitbucket_datacenter", "gitea"})
_SENSITIVE_FIELD_RE = re.compile(
    r"(?:TOKEN|PASSWORD|PASSWD|PASSPHRASE|PRIVATE|KEY|SALT|CREDENTIAL|SECRET|AUTH|COOKIE|BEARER|SIGNING|WEBHOOK|DSN|HMAC|CERT)",
    re.IGNORECASE,
)
_ZONAL_LOCATION_RE = re.compile(r"-[a-z]$")
_COMMENT_UNSAFE_RE = re.compile(r"[\r\n\x00-\x08\x0b\x0c\x0e-\x1f\x7f\x85\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]")


class BootstrapCredentialError(RuntimeError):
    """Raised when a rendered bootstrap manifest matches a credential pattern."""


class _SemverQuotingDumper(yaml.SafeDumper):
    """PyYAML SafeDumper that quotes SemVer strings so consumers never coerce them."""


def _represent_str(dumper: yaml.SafeDumper, data: str) -> yaml.ScalarNode:
    if release_broker.parse_semver(data) is not None or data == "":
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style='"')
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


_SemverQuotingDumper.add_representer(str, _represent_str)


def dump_yaml(doc: Any) -> str:
    """Serialize ``doc`` using PyYAML with quoted SemVer/empty strings."""
    return yaml.dump(
        doc,
        Dumper=_SemverQuotingDumper,
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=False,
        width=YAML_DUMP_WIDTH,
    ).rstrip("\n")


def strip_empty(value: Any) -> Any:
    """Recursively drop ``None``, empty strings, and empty containers (preserving ``False`` and ``0``)."""
    if isinstance(value, Mapping):
        cleaned = {k: strip_empty(v) for k, v in value.items()}
        return {k: v for k, v in cleaned.items() if v is not None and v != "" and v != {} and v != []}
    if isinstance(value, list):
        cleaned_list = [strip_empty(v) for v in value]
        return [v for v in cleaned_list if v is not None and v != "" and v != {} and v != []]
    return value


def _is_sensitive_field_name(name: str, value: Any, *, in_ref: bool = False, in_scheduling: bool = False) -> bool:
    if not name:
        return False
    # Kubernetes scheduling subtrees (`affinity`, `tolerations`, `topologySpreadConstraints`,
    # `matchExpressions`, `matchFields`) contain selector keys, not credentials; string
    # values inside them are still scanned for credential shapes.
    if in_scheduling:
        return False
    # Reference objects (`*SecretRef`, `*KeyRef`) carry object key names, not values.
    if in_ref and name == "key" and isinstance(value, str):
        return False
    if isinstance(value, Mapping) and name.endswith(_ALLOWED_REF_KEY_SUFFIXES):
        return False
    if isinstance(value, str) and name.endswith(("SecretRef", "SecretName", "KeyName", "SecretKey")):
        return False
    if name in _K8S_SAFE_FIELD_NAMES:
        return False
    return _SENSITIVE_FIELD_RE.search(name) is not None


def sanitize_non_credential_tree(value: Any, *, in_ref: bool = False, in_scheduling: bool = False) -> Any:
    """Recursively drop map entries whose names or string values look like inline credentials."""
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for raw_key, raw_val in value.items():
            key = str(raw_key)
            if _is_sensitive_field_name(key, raw_val, in_ref=in_ref, in_scheduling=in_scheduling):
                continue
            child_in_ref = in_ref or (isinstance(raw_val, Mapping) and key.endswith(("Ref", "Refs")))
            child_in_scheduling = in_scheduling or key in _K8S_SCHEDULING_SUBTREE_KEYS
            cleaned = sanitize_non_credential_tree(raw_val, in_ref=child_in_ref, in_scheduling=child_in_scheduling)
            if cleaned is not None:
                out[key] = cleaned
        return out
    if isinstance(value, list):
        out_list = []
        for item in value:
            cleaned = sanitize_non_credential_tree(item, in_ref=in_ref, in_scheduling=in_scheduling)
            if cleaned is not None:
                out_list.append(cleaned)
        return out_list
    if isinstance(value, str) and credential_shapes.find_credential_shape(value) is not None:
        return None
    return value


def safe_deployment_env(raw_env: Any) -> list[dict[str, Any]]:
    """Keep non-sensitive literal env entries and ``valueFrom`` reference entries."""
    out: list[dict[str, Any]] = []
    if not isinstance(raw_env, list):
        return out
    for entry in raw_env:
        if not isinstance(entry, Mapping):
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            continue
        value_from = entry.get("valueFrom")
        if isinstance(value_from, Mapping):
            cleaned_vf = sanitize_non_credential_tree(value_from)
            if cleaned_vf:
                out.append({"name": name, "valueFrom": cleaned_vf})
            continue
        value = entry.get("value")
        if not isinstance(value, str):
            continue
        if _SENSITIVE_FIELD_RE.search(name):
            continue
        if credential_shapes.find_credential_shape(value) is not None:
            continue
        out.append({"name": name, "value": value})
    return out


def sanitize_comment_line(value: str) -> str:
    """Collapse a value so it cannot break out of a single-line YAML/HCL comment."""
    return _COMMENT_UNSAFE_RE.sub(" ", str(value or "")).strip()


def hcl_quote(value: str) -> str:
    """Return a safely double-quoted HCL2 string literal with template escapes."""
    text = str(value or "")
    text = text.replace("\\", "\\\\")
    text = text.replace('"', '\\"')
    text = text.replace("\n", "\\n")
    text = text.replace("\r", "\\r")
    text = text.replace("\t", "\\t")
    text = text.replace("${", "$${")
    text = text.replace("%{", "%%{")
    return f'"{text}"'


def _expected_gsa_domain(project_id: str) -> str:
    if ":" in project_id:
        domain, proj = project_id.split(":", 1)
        return f"{proj}.{domain}.iam.gserviceaccount.com"
    return f"{project_id}.iam.gserviceaccount.com"


def minter_gsa_is_cross_project(snap: Any) -> bool:
    """Return True when the live minter GSA belongs to a different GCP project."""
    email = str(getattr(snap, "minter_gsa_email", "") or "").strip()
    project_id = str(getattr(snap, "project_id", "") or "").strip()
    if not email or "@" not in email or not project_id:
        return False
    _, domain = email.split("@", 1)
    return domain.casefold() != _expected_gsa_domain(project_id).casefold()


def _infer_minter_org_repo(integration: Mapping[str, Any]) -> tuple[str, str]:
    gh_cfg = integration.get("github")
    if isinstance(gh_cfg, Mapping):
        gh_org = str(gh_cfg.get("org") or "").strip()
        gh_repo_full = str(gh_cfg.get("gitRepo") or "").strip()
        gh_repo = ""
        if gh_repo_full:
            parsed_gh = repo_ref.try_parse(gh_repo_full)
            if parsed_gh is not None and parsed_gh.segments:
                segs = parsed_gh.segments
                if len(segs) > repo_ref.GITHUB_PATH_DEPTH and "." in segs[0]:
                    segs = segs[1:]
                gh_repo = segs[-1]
                if not gh_org and len(segs) >= repo_ref.GITHUB_PATH_DEPTH:
                    gh_org = segs[-2]
            elif "/" not in gh_repo_full:
                gh_repo = gh_repo_full
        if gh_org and gh_repo:
            return gh_org, gh_repo
    forge_providers: dict[str, str] = {}
    forge_namespaces: dict[str, str] = {}
    for forge_entry in integration.get("forges") or []:
        if not isinstance(forge_entry, Mapping):
            continue
        fname = str(forge_entry.get("name") or "").strip()
        fprov = str(forge_entry.get("provider") or "").strip().lower()
        fns = str(forge_entry.get("namespace") or "").strip()
        if fname:
            forge_providers[fname] = fprov
            if fns:
                forge_namespaces[fname] = fns
    raw_entries = [e for e in (integration.get("repositories") or []) if isinstance(e, Mapping)]
    # Prefer gitops/managed repositories ahead of context/project repositories.
    ordered_entries = sorted(
        raw_entries,
        key=lambda e: 0 if e.get("role") == "gitops" else (1 if e.get("role") == "managed" else 2),
    )
    for entry in ordered_entries:
        forge_name = str(entry.get("forge") or "").strip()
        known_github_forge = False
        if forge_name in forge_providers:
            prov = forge_providers[forge_name]
            if prov and prov not in _GITHUB_FORGE_PROVIDERS:
                continue
            known_github_forge = prov in _GITHUB_FORGE_PROVIDERS or (
                not prov and forge_name.lower() in _GITHUB_FORGE_PROVIDERS
            )
        elif forge_name.lower() in _NON_GITHUB_FORGE_NAMES:
            continue
        elif forge_name.lower() in _GITHUB_FORGE_PROVIDERS:
            known_github_forge = True
        raw_repo = str(entry.get("repository") or "").strip()
        namespace = str(entry.get("namespace") or forge_namespaces.get(forge_name) or "").strip()
        if not raw_repo:
            continue
        if "/" not in raw_repo and namespace:
            raw_repo = f"{namespace}/{raw_repo}"
        parsed = repo_ref.try_parse(raw_repo)
        if parsed is None or len(parsed.segments) < repo_ref.GITHUB_PATH_DEPTH:
            continue
        if len(parsed.segments) > repo_ref.GITHUB_PATH_DEPTH and "." in parsed.segments[0]:
            host = parsed.segments[0].lower()
            if not known_github_forge and host not in repo_ref.GITHUB_HOSTS:
                continue
            if len(parsed.segments) == repo_ref.GITHUB_PATH_DEPTH + 1:
                return parsed.segments[1], parsed.segments[2]
            continue
        if parsed.host and not known_github_forge and not parsed.is_github:
            continue
        if len(parsed.segments) == repo_ref.GITHUB_PATH_DEPTH:
            return parsed.segments[0], parsed.segments[1]
    return "", ""


def _resolve_credentials_name(snap: Any, harness: Mapping[str, Any]) -> str:
    explicit = str(getattr(snap, "credentials_ref_name", "") or "").strip()
    if explicit:
        return explicit
    hermes = harness.get("hermes") if isinstance(harness.get("hermes"), Mapping) else {}
    api_ref = hermes.get("apiServerSecretRef") if isinstance(hermes.get("apiServerSecretRef"), Mapping) else {}
    from_spec = str(api_ref.get("name") or "").strip()
    return from_spec or DEFAULT_CREDENTIALS_NAME


def build_bootstrap_values(snap: Any) -> dict[str, Any]:
    """Build a secret-free Helm values dict matching ``charts/kube-agents/values.yaml``."""
    spec = snap.platform_agent_spec if isinstance(snap.platform_agent_spec, Mapping) else {}
    harness = spec.get("harness") if isinstance(spec.get("harness"), Mapping) else {}
    integration = spec.get("integration") if isinstance(spec.get("integration"), Mapping) else {}
    scope = spec.get("scope") if isinstance(spec.get("scope"), Mapping) else {}
    security = spec.get("security") if isinstance(spec.get("security"), Mapping) else {}
    deployment = spec.get("deployment") if isinstance(spec.get("deployment"), Mapping) else {}

    harness_out: dict[str, Any] = {
        "clusterName": snap.cluster_name or harness.get("clusterName"),
        "location": snap.location or harness.get("location"),
        "projectId": snap.project_id or harness.get("projectId"),
    }
    drift = harness.get("driftDetector")
    if isinstance(drift, Mapping) and drift.get("enabled") is True:
        harness_out["driftDetector"] = sanitize_non_credential_tree(dict(drift))
    for key in _HARNESS_PASSTHROUGH_KEYS:
        if key in harness and harness[key] is not None:
            harness_out[key] = sanitize_non_credential_tree(harness[key])

    exp = harness.get("experimental")
    if isinstance(exp, Mapping):
        exp_out: dict[str, Any] = {}
        shell = exp.get("shellSandbox")
        if isinstance(shell, Mapping):
            sb_out: dict[str, Any] = {}
            if shell.get("runtimeClassName"):
                sb_out["runtimeClassName"] = shell["runtimeClassName"]
            if isinstance(shell.get("resources"), Mapping) and shell["resources"]:
                sb_out["resources"] = sanitize_non_credential_tree(shell["resources"])
            if sb_out:
                exp_out["shellSandbox"] = sb_out
        if exp_out:
            harness_out["experimental"] = exp_out

    hermes = harness.get("hermes")
    if isinstance(hermes, Mapping):
        hermes_out = {
            k: hermes[k]
            for k in _HERMES_PASSTHROUGH_KEYS
            if k in hermes and hermes[k] is not None
        }
        if hermes_out:
            harness_out["hermes"] = hermes_out

    memory = harness.get("memory")
    if isinstance(memory, Mapping):
        mem_out: dict[str, Any] = {}
        if "memoryEnabled" in memory and memory["memoryEnabled"] is not None:
            mem_out["enabled"] = bool(memory["memoryEnabled"])
        elif "enabled" in memory and memory["enabled"] is not None:
            mem_out["enabled"] = bool(memory["enabled"])
        if memory.get("provider") is not None:
            mem_out["provider"] = memory["provider"]
        if "userProfileEnabled" in memory and memory["userProfileEnabled"] is not None:
            mem_out["userProfileEnabled"] = memory["userProfileEnabled"]
        if mem_out:
            harness_out["memory"] = mem_out

    integration_out: dict[str, Any] = {}
    if isinstance(integration.get("github"), Mapping) and integration["github"]:
        integration_out["github"] = {
            k: integration["github"][k]
            for k in _GITHUB_PASSTHROUGH_KEYS
            if integration["github"].get(k)
        }
    for key in _INTEGRATION_LIST_KEYS:
        if isinstance(integration.get(key), list) and integration[key]:
            integration_out[key] = sanitize_non_credential_tree(integration[key])
    for key in _INTEGRATION_MAP_KEYS:
        if isinstance(integration.get(key), Mapping) and integration[key]:
            integration_out[key] = sanitize_non_credential_tree(integration[key])
    for chat_key in _CHAT_INTEGRATION_KEYS:
        chat_cfg = integration.get(chat_key)
        if isinstance(chat_cfg, Mapping) and chat_cfg.get("enabled") is True:
            integration_out[chat_key] = sanitize_non_credential_tree(dict(chat_cfg))

    harness_cleaned = strip_empty(harness_out)
    if not isinstance(harness_cleaned, dict):
        harness_cleaned = {}
    if snap.shell_sandbox_runtime_detected:
        # Preserve an explicit "" runtimeClassName after `strip_empty` so the
        # chart's default `"gvisor"` does not strand shell pods on Standard
        # clusters without a gVisor node pool.
        exp_node = harness_cleaned.setdefault("experimental", {})
        if isinstance(exp_node, dict):
            sb_node = exp_node.setdefault("shellSandbox", {})
            if isinstance(sb_node, dict):
                sb_node["runtimeClassName"] = snap.shell_sandbox_runtime_class

    platform_agent_out: dict[str, Any] = {
        "name": snap.agent_name or DEFAULT_AGENT_NAME,
        "credentials": {
            "create": False,
            "secretName": _resolve_credentials_name(snap, harness),
        },
        "harness": harness_cleaned,
        "podMonitoring": snap.has_pod_monitoring,
        "serviceMonitor": False,
        "vmPodScrape": False,
    }
    if integration_out:
        cleaned_int = strip_empty(integration_out)
        if cleaned_int:
            platform_agent_out["integration"] = cleaned_int
    cleaned_scope = strip_empty(sanitize_non_credential_tree(scope))
    if cleaned_scope:
        platform_agent_out["scope"] = cleaned_scope
    for key in _PLATFORM_AGENT_PASSTHROUGH_KEYS:
        if key in spec and spec[key] is not None:
            cleaned_field = strip_empty(sanitize_non_credential_tree(spec[key]))
            if cleaned_field:
                platform_agent_out[key] = cleaned_field

    sec_out: dict[str, Any] = {}
    if security.get("serviceAccountName"):
        sec_out["serviceAccountName"] = security["serviceAccountName"]
    if isinstance(security.get("serviceAccountAnnotations"), Mapping) and security["serviceAccountAnnotations"]:
        sec_out["serviceAccountAnnotations"] = sanitize_non_credential_tree(dict(security["serviceAccountAnnotations"]))
    for key in _SECURITY_PASSTHROUGH_KEYS:
        if key in security and security[key] is not None:
            sec_out[key] = sanitize_non_credential_tree(security[key])
    if sec_out:
        platform_agent_out["security"] = sec_out

    dep_out: dict[str, Any] = {}
    env_list = safe_deployment_env(deployment.get("env"))
    if env_list:
        dep_out["env"] = env_list
    for key in _DEPLOYMENT_PASSTHROUGH_KEYS:
        if key in deployment and deployment[key] is not None:
            dep_out[key] = sanitize_non_credential_tree(deployment[key])
    if dep_out:
        platform_agent_out["deployment"] = dep_out

    operator_out: dict[str, Any] = {
        "webhooks": {"enabled": bool(snap.operator_webhooks)},
        "metrics": {"podMonitoring": snap.has_pod_monitoring},
    }
    if snap.operator_mcp_server is not None:
        operator_out["mcpServer"] = {"enabled": bool(snap.operator_mcp_server)}
    if snap.operator_extra_env:
        operator_out["extraEnv"] = list(snap.operator_extra_env)

    values: dict[str, Any] = {
        "operator": operator_out,
        "platformAgent": platform_agent_out,
    }

    if snap.litellm_present:
        provider = OPENAI_COMPAT_PROVIDER if snap.litellm_provider == HOSTED_VLLM_PROVIDER else snap.litellm_provider
        litellm_out: dict[str, Any] = {
            "enabled": True,
            "masterKey": {"generate": False},
            "podMonitoring": snap.has_pod_monitoring,
        }
        if provider:
            litellm_out["modelProvider"] = provider
        if snap.litellm_model:
            litellm_out["modelDefaultName"] = snap.litellm_model
        if getattr(snap, "litellm_reasoning_effort", ""):
            litellm_out["reasoningEffort"] = snap.litellm_reasoning_effort
        if int(getattr(snap, "litellm_max_tokens", 0) or 0) > 0:
            litellm_out["maxTokens"] = int(snap.litellm_max_tokens)
        if getattr(snap, "litellm_drop_params", False):
            litellm_out["dropParams"] = True
        if getattr(snap, "litellm_env_from_ref", ""):
            litellm_out["envFromSecret"] = snap.litellm_env_from_ref
        if snap.litellm_otel:
            litellm_out["otel"] = True
        replicas = getattr(snap, "litellm_replicas", None)
        if isinstance(replicas, int) and replicas != DEFAULT_LITELLM_REPLICAS:
            litellm_out["replicaCount"] = replicas
        if provider == OPENAI_COMPAT_PROVIDER and getattr(snap, "litellm_api_base", ""):
            compat_out: dict[str, Any] = {"apiBase": snap.litellm_api_base}
            target_port = getattr(snap, "litellm_target_port", 0)
            egress_cidrs = [
                str(c).strip() for c in (getattr(snap, "litellm_egress_cidrs", ()) or ()) if isinstance(c, str) and c.strip()
            ]
            if type(target_port) is int and MIN_TCP_PORT <= target_port <= MAX_TCP_PORT:
                compat_out["targetPort"] = target_port
            elif egress_cidrs:
                compat_out["egressCIDRs"] = egress_cidrs
            ca_name = str(getattr(snap, "litellm_ca_bundle_name", "") or "").strip()
            ca_key = str(getattr(snap, "litellm_ca_bundle_key", "") or "").strip()
            if ca_name and ca_key:
                compat_out["caBundleSecretRef"] = {"name": ca_name, "key": ca_key}
            litellm_out["openaiCompatible"] = compat_out
        if getattr(snap, "litellm_fallback_effort", ""):
            fb_out: dict[str, Any] = {"reasoningEffort": snap.litellm_fallback_effort}
            if getattr(snap, "litellm_fallback_model", ""):
                fb_out["modelName"] = snap.litellm_fallback_model
            litellm_out["fallback"] = fb_out
        if provider == VERTEX_PROVIDER:
            vertex_out: dict[str, Any] = {}
            if snap.litellm_sa_name:
                vertex_out["serviceAccountName"] = snap.litellm_sa_name
            if snap.litellm_vertex_project:
                vertex_out["projectId"] = snap.litellm_vertex_project
            if snap.litellm_vertex_location:
                vertex_out["location"] = snap.litellm_vertex_location
            if snap.litellm_gsa_email:
                vertex_out["serviceAccountAnnotations"] = {WI_ANNOTATION_KEY: snap.litellm_gsa_email}
            if vertex_out:
                litellm_out["vertex"] = vertex_out
        values["litellm"] = litellm_out
    else:
        values["litellm"] = {"enabled": False, "masterKey": {"generate": False}}

    if snap.minter_present:
        gh_org, gh_repo = _infer_minter_org_repo(integration)
        minter_out: dict[str, Any] = {"enabled": True}
        if gh_org:
            minter_out["org"] = gh_org
        if gh_repo:
            minter_out["repo"] = gh_repo
        if snap.minter_sa_name:
            minter_out["ksaName"] = snap.minter_sa_name
        if snap.minter_gsa_email and "@" in snap.minter_gsa_email and not minter_gsa_is_cross_project(snap):
            minter_out["gsaName"] = snap.minter_gsa_email.split("@", 1)[0]
        platform_gsa = (sec_out.get("serviceAccountAnnotations") or {}).get(WI_ANNOTATION_KEY)
        if platform_gsa:
            minter_out["allowedServiceAccount"] = platform_gsa
        kms_out = strip_empty(
            {
                "location": snap.minter_kms_location,
                "keyring": snap.minter_kms_keyring,
                "key": snap.minter_kms_key,
                "keyVersion": snap.minter_kms_version,
            }
        )
        if kms_out:
            minter_out["kms"] = kms_out
        values["githubMinter"] = minter_out

    if snap.web_console_present:
        values["webConsole"] = {"enabled": True}
    values["hindsight"] = {"podMonitoring": snap.has_pod_monitoring if snap.hindsight_present else False}
    return values


def render_bootstrap_manifest(
    reconciler: str,
    snap: Any,
    target_version: str,
    *,
    synced_automatically: bool,
    resource_name: str = "",
) -> str:
    """Render a secret-free declarative manifest for ``reconciler`` pinned to ``target_version``."""
    values = build_bootstrap_values(snap)
    ns = snap.namespace or DEFAULT_NAMESPACE
    obj_name = resource_name or release_broker.CHART_NAME
    cluster_comment = sanitize_comment_line(snap.cluster_name or DEFAULT_HOST_LABEL) or DEFAULT_HOST_LABEL
    creds_name = sanitize_comment_line(
        str(((values.get("platformAgent") or {}).get("credentials") or {}).get("secretName") or DEFAULT_CREDENTIALS_NAME)
    )
    shell_keys_name = sanitize_comment_line(f"{snap.agent_name or DEFAULT_AGENT_NAME}{SHELL_KEYS_NAME_SUFFIX}")
    header_lines = [
        f"# Declarative kube-agents deployment bootstrapped from cluster {cluster_comment}.",
        f"# Credentials stay out of Git (create: false); keep {creds_name},",
        f"# {shell_keys_name}, and (if using Minty) {DEFAULT_MINTER_APP_CRED_NAME}",
        "# provisioned in the release namespace.",
    ]
    if not synced_automatically and reconciler != RECONCILER_TERRAFORM:
        header_lines.append("# Note: no existing app-of-apps matched this path; register or apply once out of band.")
    if snap.minter_present and minter_gsa_is_cross_project(snap):
        header_lines.append(
            f"# Note: githubMinter GSA ({sanitize_comment_line(snap.minter_gsa_email)}) is in a different project "
            "from platformAgent.harness.projectId; review githubMinter annotation before merging."
        )

    if reconciler == RECONCILER_ARGOCD:
        header_lines.append("# prune stays false on initial Helm adoption so pre-existing Secrets carrying")
        header_lines.append("# app.kubernetes.io/instance=kube-agents are never pruned (for example on Argo CD 2.x).")
        doc = {
            "apiVersion": ARGOCD_API_VERSION,
            "kind": "Application",
            "metadata": {
                "name": obj_name,
                "namespace": ARGOCD_NAMESPACE,
                "annotations": {ARGOCD_COMPARE_OPTIONS_KEY: ARGOCD_COMPARE_OPTIONS_VAL},
            },
            "spec": {
                "project": ARGOCD_PROJECT_DEFAULT,
                "source": {
                    "repoURL": DEFAULT_CHART_REPO,
                    "chart": release_broker.CHART_NAME,
                    "targetRevision": target_version,
                    "helm": {
                        "releaseName": snap.release_name or release_broker.CHART_NAME,
                        "apiVersions": [TIER_API_VERSION],
                        "valuesObject": values,
                    },
                },
                "destination": {
                    "server": ARGOCD_IN_CLUSTER_SERVER,
                    "namespace": ns,
                },
                "syncPolicy": {
                    "automated": {"prune": False, "selfHeal": True},
                    "syncOptions": ["CreateNamespace=true", "ServerSideApply=true"],
                },
            },
        }
        rendered = "\n".join(header_lines) + "\n" + dump_yaml(doc) + "\n"
    elif reconciler == RECONCILER_FLUX:
        oci_doc = {
            "apiVersion": FLUX_OCI_API_VERSION,
            "kind": "OCIRepository",
            "metadata": {"name": obj_name, "namespace": FLUX_NAMESPACE},
            "spec": {
                "interval": FLUX_SYNC_INTERVAL,
                "url": DEFAULT_OCI_CHART_URL,
                "ref": {"tag": target_version},
            },
        }
        hr_doc = {
            "apiVersion": FLUX_HELM_API_VERSION,
            "kind": "HelmRelease",
            "metadata": {"name": obj_name, "namespace": ns},
            "spec": {
                "interval": FLUX_SYNC_INTERVAL,
                "timeout": FLUX_SYNC_INTERVAL,
                "chartRef": {"kind": "OCIRepository", "name": obj_name, "namespace": FLUX_NAMESPACE},
                "install": {"createNamespace": True, "crds": FLUX_CRD_POLICY},
                "upgrade": {"crds": FLUX_CRD_POLICY},
                "values": values,
            },
        }
        rendered = "\n".join(header_lines) + "\n" + dump_yaml(oci_doc) + "\n---\n" + dump_yaml(hr_doc) + "\n"
    elif reconciler == RECONCILER_CONFIGSYNC:
        cs_doc = {
            "apiVersion": CONFIGSYNC_API_VERSION,
            "kind": "RootSync",
            "metadata": {"name": obj_name, "namespace": CONFIGSYNC_NAMESPACE},
            "spec": {
                "sourceType": CONFIGSYNC_SOURCE_TYPE_HELM,
                "helm": {
                    "repo": f"oci://{DEFAULT_CHART_REPO}",
                    "chart": release_broker.CHART_NAME,
                    "version": target_version,
                    "releaseName": snap.release_name or release_broker.CHART_NAME,
                    "namespace": ns,
                    "auth": CONFIGSYNC_AUTH_NONE,
                    "values": values,
                },
            },
        }
        rendered = "\n".join(header_lines) + "\n" + dump_yaml(cs_doc) + "\n"
    else:
        source_url = (
            f"git::{release_broker.UPSTREAM_WEB_URL}.git"
            f"//{DEFAULT_TERRAFORM_MODULE_SUBDIR}?ref={target_version}"
        )
        provider = OPENAI_COMPAT_PROVIDER if snap.litellm_provider == HOSTED_VLLM_PROVIDER else (snap.litellm_provider or DEFAULT_MODEL_PROVIDER)
        tf_lines = [
            f"# Declarative Terraform root for kube-agents on {cluster_comment}.",
            "# Supply api_server_key via TF_VAR_api_server_key or your CI store; never commit it here.",
            "",
            'variable "api_server_key" {',
            "  type      = string",
            "  sensitive = true",
            "}",
            "",
            'module "kube_agents" {',
            f"  source                = {hcl_quote(source_url)}",
            f"  project_id            = {hcl_quote(snap.project_id)}",
            f"  cluster_name          = {hcl_quote(snap.cluster_name)}",
            f"  location              = {hcl_quote(snap.location)}",
        ]
        if _ZONAL_LOCATION_RE.search(str(snap.location or "")):
            tf_lines.append(f"  cluster_mode          = {hcl_quote(CLUSTER_MODE_STANDARD)}")
        webhooks_enabled = bool(snap.operator_webhooks)
        install_cert_manager = webhooks_enabled and not bool(snap.has_cert_manager)
        tf_lines.extend(
            [
                "  create_cluster        = false",
                f"  enable_cert_manager   = {'true' if install_cert_manager else 'false'}",
                f"  enable_webhooks       = {'true' if webhooks_enabled else 'false'}",
                "  install_helm_releases = true",
                "  helm_upgrade_install  = true",
                f"  image_tag             = {hcl_quote(target_version)}",
                f"  model_provider        = {hcl_quote(provider)}",
            ]
        )
        if isinstance(values.get("litellm"), Mapping):
            for path, var_name in TF_LITELLM_VALUE_MAPPINGS:
                cur: Any = values
                for part in path:
                    cur = cur.get(part) if isinstance(cur, Mapping) else None
                if cur is None or cur == "" or cur == []:
                    continue
                if type(cur) is int:
                    tf_lines.append(f"  {var_name} = {cur}")
                elif isinstance(cur, str):
                    tf_lines.append(f"  {var_name} = {hcl_quote(cur)}")
                elif isinstance(cur, list):
                    quoted_items = ", ".join(hcl_quote(str(item)) for item in cur)
                    tf_lines.append(f"  {var_name} = [{quoted_items}]")
            compat_cfg = values["litellm"].get("openaiCompatible")
            ca_ref = compat_cfg.get("caBundleSecretRef") if isinstance(compat_cfg, Mapping) else None
            if isinstance(ca_ref, Mapping) and ca_ref.get("name") and ca_ref.get("key") == DEFAULT_TF_CA_BUNDLE_KEY:
                tf_lines.append(f"  openai_compatible_ca_secret_name = {hcl_quote(str(ca_ref['name']))}")
        if snap.shell_sandbox_runtime_detected:
            tf_lines.append(f"  agent_runtime_class   = {hcl_quote(snap.shell_sandbox_runtime_class)}")
        tf_lines.extend(
            [
                "  api_server_key        = var.api_server_key",
                "}",
                "",
            ]
        )
        rendered = "\n".join(tf_lines)

    finding = credential_shapes.find_credential_shape(rendered)
    if finding is not None:
        raise BootstrapCredentialError(f"refused to render bootstrap manifest: matched credential pattern ({finding})")
    return rendered
