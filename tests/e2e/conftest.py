"""Shared fixtures and helpers for live GKE E2E promotion tests."""

import base64
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import warnings
from typing import Any, Dict, Optional

import pytest

# tests/e2e/.env, not the repository root: the root name belongs to install.env,
# and the two files spell GITHUB_ORG, GITHUB_REPO, GITHUB_APP_ID and
# CHAT_TOPIC_NAME the same while meaning different things by them. Reading both
# would let install values reach the suite under those names — and because
# load_dotenv does not override an already-set variable, which one won would
# depend on load order.
try:
    from dotenv import load_dotenv
    _suite_env = pathlib.Path(__file__).resolve().parent / ".env"
    if _suite_env.is_file():
        load_dotenv(_suite_env)
    # A root .env is a leftover from before the move. Saying so beats leaving
    # the suite to run with none of the configuration its owner thinks it has.
    _legacy_env = pathlib.Path(__file__).resolve().parents[2] / ".env"
    if _legacy_env.is_file():
        print(
            f"warning: {_legacy_env} is no longer read; the E2E environment file "
            f"moved to {_suite_env}. Move it there.",
            file=sys.stderr,
        )
except ImportError:
    pass

try:
    import yaml
except ImportError:
    yaml = None

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
_DEFAULT_CONFIG_PATH = _REPO_ROOT / "tests" / "e2e" / "e2e_config.yaml"


def pytest_configure(config: pytest.Config) -> None:
    """Configures session environment variables and ensures gke auth plugin settings."""
    if "CLOUDSDK_PYTHON" in os.environ:
        del os.environ["CLOUDSDK_PYTHON"]
    os.environ["CLOUDSDK_PYTHON_SITEPACKAGES"] = "0"
    os.environ["PYTHONNOUSERSITE"] = "1"
    if "USE_GKE_GCLOUD_AUTH_PLUGIN" not in os.environ:
        os.environ["USE_GKE_GCLOUD_AUTH_PLUGIN"] = "True"
    os.environ["CLOUDSDK_CONTAINER_USE_APPLICATION_DEFAULT_CREDENTIALS"] = "false"


def _parse_yaml_fallback(content: str) -> Dict[str, Any]:
    """Fallback parser for a simple suites list and env_vars in e2e_config.yaml.

    Keys off `- name:` blocks rather than the top-level key, so `suites:` and the
    legacy `environments:` spelling both parse.
    """
    result: Dict[str, Any] = {"defaults": {}, "suites": []}
    current_env: Optional[Dict[str, Any]] = None
    in_env_vars = False
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- name:"):
            in_env_vars = False
            if current_env:
                result["suites"].append(current_env)
            name = stripped.split(":", 1)[1].strip().strip('"\'')
            current_env = {"name": name, "tests": [], "env_vars": {}}
        elif current_env and stripped.startswith("- ") and "tests/" in stripped:
            in_env_vars = False
            current_env["tests"].append(stripped.lstrip("- ").strip().strip('"\''))
        elif current_env and stripped.startswith("env_vars:"):
            in_env_vars = True
        elif current_env and in_env_vars and ":" in stripped:
            indent = len(line) - len(line.lstrip())
            if indent >= 4 or line.startswith("    ") or line.startswith("\t"):
                parts = stripped.split(":", 1)
                current_env["env_vars"][parts[0].strip().lstrip("- ")] = parts[1].strip().strip('"\'')
            else:
                in_env_vars = False
                parts = stripped.split(":", 1)
                current_env[parts[0].strip().lstrip("- ")] = parts[1].strip().strip('"\'')
        elif current_env and ":" in stripped:
            in_env_vars = False
            parts = stripped.split(":", 1)
            key = parts[0].strip().lstrip("- ")
            val = parts[1].strip().strip('"\'')
            if key in ("project_id", "cluster_name", "region", "namespace", "description"):
                current_env[key] = val
    if current_env:
        result["suites"].append(current_env)
    return result


def _get_default_config_env() -> Dict[str, Any]:
    """Retrieves and merges defaults and default environment settings defined in e2e_config.yaml."""
    if not _DEFAULT_CONFIG_PATH.is_file():
        return {}
    content = _DEFAULT_CONFIG_PATH.read_text(encoding="utf-8")
    try:
        cfg = yaml.safe_load(content) if yaml else _parse_yaml_fallback(content)
    except Exception:
        cfg = _parse_yaml_fallback(content)

    defaults = (cfg or {}).get("defaults", {})
    # `suites:`/`E2E_SUITE`/`default_suite` are the names; the `environment`
    # spellings beside each are the pre-rename ones, read for one release so a
    # checkout mid-migration still resolves fixtures. execute_e2e_tests.py exports
    # both variables, so this fallback only matters when pytest is driven directly.
    envs = (cfg or {}).get("suites") or (cfg or {}).get("environments", [])
    default_env_name = (
        os.environ.get("E2E_SUITE")
        or os.environ.get("E2E_ENV")
        or defaults.get("default_suite")
        or defaults.get("default_environment", "investigations")
    )
    default_env = next((e for e in envs if e.get("name") == default_env_name), {})
    return {
        "env_vars": default_env.get("env_vars", {}),
        **defaults,
        **{k: v for k, v in default_env.items() if k != "env_vars"},
    }


@pytest.fixture(scope="session")
def gcp_project_id() -> Optional[str]:
    """Resolves GCP Project ID from environment or e2e_config.yaml."""
    val = os.environ.get("GCP_PROJECT_ID") or os.environ.get("PROJECT_ID")
    if val:
        return val

    cfg = _get_default_config_env()
    return cfg.get("project_id")


@pytest.fixture(scope="session")
def gke_cluster_name() -> Optional[str]:
    """Resolves GKE Cluster Name from environment or e2e_config.yaml."""
    val = os.environ.get("GKE_CLUSTER_NAME") or os.environ.get("CLUSTER_NAME")
    if val:
        return val

    cfg = _get_default_config_env()
    return cfg.get("cluster_name")


@pytest.fixture(scope="session")
def gcp_region() -> str:
    """Resolves GCP Region from environment or e2e_config.yaml."""
    val = os.environ.get("GCP_REGION") or os.environ.get("REGION")
    if val:
        return val

    cfg = _get_default_config_env()
    return cfg.get("region") or "us-central1"


@pytest.fixture(scope="session")
def agent_namespace() -> str:
    """Resolves Kubernetes namespace where platform-agent is deployed."""
    val = os.environ.get("AGENT_NAMESPACE")
    if val:
        return val
    cfg = _get_default_config_env()
    return cfg.get("namespace") or "kubeagents-system"



def _clean(value: Optional[str]) -> Optional[str]:
    """Trims surrounding whitespace, returning None when no name is left."""
    text = str(value).strip() if value else ""
    return text or None


def _clean_owner(value: Optional[str]) -> Optional[str]:
    """_clean for an owner, which carries no slash of its own.

    Kept separate from _clean because stripping slashes off a *repository* would turn a
    half-written 'owner/' into the bare name 'owner' and hide the missing half.
    """
    owner = _clean(value)
    return _clean(owner.strip("/")) if owner else None


def _resolve_github_org() -> Optional[str]:
    """Resolves the GitHub owner from the environment or e2e_config.yaml.

    Deliberately does not consult GITHUB_REPO, unlike the github_org fixture:
    _qualify_repo calls this while it is still deciding what github_repo resolves to.
    """
    return _clean_owner(os.environ.get("GITHUB_ORG")) or _clean_owner(
        _get_default_config_env().get("env_vars", {}).get("GITHUB_ORG")
    )


def _qualify_repo(repo: Optional[str]) -> Optional[str]:
    """Prefixes a bare repository name with the owner.

    GH_REPO is bare by repository convention -- the install configuration passes
    the org and the repo to the GitHub Token Minter as separate values -- while every
    consumer of this fixture wants 'owner/repo': test_github_target_repository_configuration
    asserts the shape, and github_token_refresh.py rejects anything else.

    The owner comes from GITHUB_ORG or, failing that, e2e_config.yaml. Most environments
    hard-code it there, and a bare name is composed against that default whenever nothing
    more specific is set. `rc` and `nightly` are the exceptions: they set neither,
    because the same pair scopes the token minter at install time and a value written in
    two places drifts, so e2e-run.yml passes the bound environment's GITOPS_ORG and
    GITOPS_REPO instead. With those unset there is no owner to compose against and a bare
    name is returned unqualified, which github_repo's caller then reports as a structure
    failure rather than resolving to the wrong repository.

    Only a value with no slash in it is composed. Anything else is returned as the
    caller gave it, trimmed of surrounding whitespace: 'owner/' and '/repo' stay as they
    are and fail the caller's structure check naming the value, rather than being
    reshaped into a repository that parses and does not exist. Whitespace alone
    resolves to None for the same reason -- 'org/  ' passes both halves of that check.
    """
    repo = _clean(repo)
    if not repo or "/" in repo:
        return repo
    org = _resolve_github_org()
    return f"{org}/{repo}" if org else repo


@pytest.fixture(scope="session")
def github_repo(agent_namespace: str) -> Optional[str]:
    """Resolves the registered GitOps/Audit repository (owner/repo)."""
    val = os.environ.get("GITHUB_REPO") or os.environ.get("GITOPS_REPO")
    if val:
        return _qualify_repo(val)

    # Try reading from platform-agent-gitops-state in the cluster
    try:
        cmd = [
            "kubectl", "get", "cm", "platform-agent-gitops-state",
            "-n", agent_namespace,
            "-o", "jsonpath={.data.managed_repos}",
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        if result.returncode == 0 and result.stdout.strip():
            try:
                entries = json.loads(result.stdout)
                if isinstance(entries, list):
                    for item in entries:
                        if isinstance(item, dict) and item.get("url"):
                            return _qualify_repo(item["url"])
            except Exception:
                pass
    except Exception:
        pass

    cfg = _get_default_config_env()
    env_vars = cfg.get("env_vars", {})
    return _qualify_repo(env_vars.get("GITHUB_REPO") or env_vars.get("GITOPS_REPO"))


@pytest.fixture(scope="session")
def github_org(github_repo: Optional[str]) -> Optional[str]:
    """Resolves the GitHub Organization name.

    Every branch is normalised the same way github_repo's owner is, so that
    GITHUB_ORG=' myorg' and GITHUB_REPO='myorg/repo' agree. Left un-normalised, the
    two disagree on the whitespace and test_github_target_repository_configuration
    fails on an owner mismatch instead of on the value that caused it.
    """
    val = _clean_owner(os.environ.get("GITHUB_ORG"))
    if val:
        return val
    if github_repo and "/" in github_repo:
        return _clean_owner(github_repo.split("/", 1)[0])
    cfg = _get_default_config_env()
    env_vars = cfg.get("env_vars", {})
    return _clean_owner(env_vars.get("GITHUB_ORG"))


@pytest.fixture(scope="session")
def github_app_id() -> Optional[str]:
    """Resolves the GitHub App ID."""
    val = os.environ.get("GITHUB_APP_ID")
    if val:
        return val
    cfg = _get_default_config_env()
    env_vars = cfg.get("env_vars", {})
    return env_vars.get("GITHUB_APP_ID")


@pytest.fixture(scope="session")
def github_installation_id() -> Optional[str]:
    """Resolves the GitHub App Installation ID."""
    val = os.environ.get("GITHUB_INSTALLATION_ID")
    if val:
        return val
    cfg = _get_default_config_env()
    env_vars = cfg.get("env_vars", {})
    return env_vars.get("GITHUB_INSTALLATION_ID")


@pytest.fixture(scope="session", autouse=True)
def ensure_cluster_credentials(
    gcp_project_id: Optional[str],
    gke_cluster_name: Optional[str],
    gcp_region: str,
) -> None:
    """Configures kubectl context for the target GKE cluster."""
    if gcp_project_id and gke_cluster_name and gcp_region:
        expected_ctx = f"gke_{gcp_project_id}_{gcp_region}_{gke_cluster_name}"
        ctx_res = subprocess.run(["kubectl", "config", "current-context"], capture_output=True, text=True)
        current_ctx = ctx_res.stdout.strip() if ctx_res.returncode == 0 else ""

        check_res = subprocess.run(["kubectl", "cluster-info"], capture_output=True, text=True)
        if check_res.returncode == 0 and (current_ctx == expected_ctx or (gke_cluster_name in current_ctx and gcp_project_id in current_ctx)):
            return

        subprocess.run(
            ["gcloud", "config", "set", "container/use_application_default_credentials", "false", "--quiet"],
            capture_output=True,
        )
        res = subprocess.run(
            [
                "gcloud", "container", "clusters", "get-credentials",
                gke_cluster_name,
                f"--region={gcp_region}",
                f"--project={gcp_project_id}",
            ],
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            pytest.fail(f"Failed to get-credentials for cluster '{gke_cluster_name}': {res.stderr}")


# ---------------------------------------------------------------------------
# Reaching the agent from the test runner: the MCP server
#
# The agent is checked through the install's MCP server (<agent>-a2a-mcp), the
# production door an external coding agent or IDE uses, on by default
# (mcpServer.enabled), and connected to the way its reference page says a
# client does (docs/site/src/content/docs/reference/a2a-mcp.md): read the
# bearer token from the Secret <agent>-a2a-mcp-token, port-forward the
# Service's 8089, and POST JSON-RPC to /mcp. It replaced the agent API door
# (#10236), which #9209 retires. The MCP server's pod runs on the host kernel,
# so a plain port-forward reaches it; GET /healthz answers without a token.
#
# The token is held in memory and never printed: a failure names the Secret
# and the step, never the value.
# ---------------------------------------------------------------------------

# The PlatformAgent CR name, the prefix of the MCP server's Service and token
# Secret. Same env var bench/kube_agents_bench/harness.py reads for the value.
_AGENT_NAME = os.environ.get("AGENT_SERVICE_NAME", "platform-agent")
_MCP_PORT = 8089
_MCP_TOKEN_KEY = "token"
# How long the port-forward and the server's /healthz have to come up.
_MCP_TUNNEL_TIMEOUT_SECONDS = 60

# The local end of the MCP server port-forward, and the name this suite reads it under. bench
# (bench/kube_agents_bench/harness.py) read AGENT_LOCAL_PORT for the same idea
# until its api transport was removed (#10236), with the opposite default: a
# fixed 8642, because it dialed a URL it built from the number, where this
# suite yields the bound URL to its tests and wants an ephemeral port. Sharing
# one name for two defaults was #971's finding 7 -- the
# mitigation was a warning in .env.example telling the reader not to set it to
# 0; two names need no warning. The legacy name is not read, only reported.
#
# The report is for one release, so a .env or a shell mid-flight is told rather
# than ignored. Deleted together after that: _LEGACY_LOCAL_PORT_ENV, the branch
# in _local_port, and the paragraph naming it in .env.example.
_LOCAL_PORT_ENV = "E2E_AGENT_LOCAL_PORT"
_LEGACY_LOCAL_PORT_ENV = "AGENT_LOCAL_PORT"


def _numeric_env(name: str, default: str, cast: Any) -> Any:
    """Read a numeric env var, naming it in the error rather than the value.

    Matches the helper in bench/kube_agents_bench/harness.py, including the case
    its regression test names: a variable that is present but empty, which a
    bare `float(os.environ.get(...))` turns into an unattributed ValueError.
    """
    raw = os.environ.get(name) or default
    try:
        return cast(raw)
    except ValueError:
        raise ValueError(f"{name} must be numeric, got {raw!r}") from None


def _local_port() -> int:
    """The local end of the port-forward, plus a word about the name that no longer feeds it.

    0 takes an ephemeral port. A fixed one turns a leftover listener from an
    earlier run into "address already in use", which reads like a broken agent.

    A still-set AGENT_LOCAL_PORT is reported rather than honoured: honouring it
    is the collision this suite was renamed out of, and ignoring it in silence
    would move a configuration that used to work into doing nothing visible.

    The report is a warning rather than a print because a print would be the
    silence it is meant to prevent: pytest captures a fixture's stderr and shows
    it only for a failing test, and this run passes. A warning reaches the
    summary of a green run, and stderr when the helper is called outside pytest.
    """
    if os.environ.get(_LEGACY_LOCAL_PORT_ENV) and not os.environ.get(_LOCAL_PORT_ENV):
        warnings.warn(
            f"{_LEGACY_LOCAL_PORT_ENV} is set but this suite no longer reads it -- "
            f"the name was bench's, for a fixed port (gone with its api transport). Taking an "
            f"ephemeral one; set {_LOCAL_PORT_ENV} to pin the local end instead.",
            stacklevel=2,
        )
    return _numeric_env(_LOCAL_PORT_ENV, "0", int)


class _Secret:
    """A credential that never shows in a repr, so pytest's failure output
    and --showlocals print a placeholder rather than the value."""

    __slots__ = ("value",)

    def __init__(self, value: str) -> None:
        self.value = value

    def __repr__(self) -> str:
        return "<redacted>"

    __str__ = __repr__


# A direct opener for the tunnel: the token never goes through a proxy from
# the environment, and neither does the /healthz probe.
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _mcp_token(namespace: str) -> "_Secret":
    """The MCP server's bearer token, read the way the reference page says a
    client reads it. Fails naming the Secret, never printing a value."""
    secret_name = f"{_AGENT_NAME}-a2a-mcp-token"
    res = subprocess.run(
        ["kubectl", "get", "secret", secret_name, "-n", namespace, "-o", f"jsonpath={{.data.{_MCP_TOKEN_KEY}}}"],
        capture_output=True, text=True, check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        pytest.fail(f"could not read secret/{secret_name} key {_MCP_TOKEN_KEY} in {namespace} "
                    f"(rc={res.returncode}): {res.stderr.strip()[:300]}")
    token = base64.b64decode(res.stdout.strip()).decode("utf-8").strip()
    if not token:
        pytest.fail(f"secret/{secret_name} key {_MCP_TOKEN_KEY} in {namespace} is empty")
    return _Secret(token)


@pytest.fixture(scope="session")
def mcp_server(agent_namespace: str):
    """(url, token) for the install's MCP server over a port-forward of its
    Service, once its /healthz answers. The token is a _Secret: its value is
    `.value`, and it never prints."""
    token = _mcp_token(agent_namespace)
    local_port = _local_port()
    service = f"svc/{_AGENT_NAME}-a2a-mcp"
    # kubectl writes the log through its own handle; it's read through
    # another, so a read never moves the offset kubectl writes at.
    log = tempfile.NamedTemporaryFile(mode="w", prefix="mcp-port-forward-", suffix=".log", delete=False)
    proc = subprocess.Popen(
        ["kubectl", "port-forward", service, f"{local_port}:{_MCP_PORT}", "-n", agent_namespace, "--address", "127.0.0.1"],
        stdout=log, stderr=subprocess.STDOUT, text=True,
    )
    try:
        url = ""
        deadline = time.monotonic() + _MCP_TUNNEL_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            with open(log.name, encoding="utf-8", errors="replace") as tail:
                m = re.search(r"Forwarding from 127\.0\.0\.1:(\d+)", tail.read())
            if m:
                candidate = f"http://127.0.0.1:{m.group(1)}"
                try:
                    with _DIRECT.open(candidate + "/healthz", timeout=5) as resp:
                        if resp.status == 200:
                            url = candidate
                            break
                except (urllib.error.URLError, OSError):
                    pass
            time.sleep(1)
        if not url:
            with open(log.name, encoding="utf-8", errors="replace") as tail:
                said = tail.read()[-800:]
            pytest.fail(f"the port-forward of {service} in {agent_namespace} did not reach the MCP server's /healthz "
                        f"within {_MCP_TUNNEL_TIMEOUT_SECONDS}s; port-forward said: {said}")
        yield url, token
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()
        os.unlink(log.name)
