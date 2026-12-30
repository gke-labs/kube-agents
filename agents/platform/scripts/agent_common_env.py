# agent_common_env.py - the configuration defaults and the child-process
# environment that session_kv_server.py and platform_mcp_server.py use.
#
# This module imports the standard library only. session_kv_server.py takes its
# names here, not from agent_common_server.py, whose import needs the MCP
# packages: tests/test_credential_proxy_requirements.py holds the imports of
# Session KV to the packages of the credential-proxy image, which has none of
# them. agent_common_server.py imports each name too, so a name read on that
# module, as platform_mcp_server.py reads _run_env, is the object defined here.
# test_agent_common_env.py holds both.

import os

# Shared Configuration Defaults
CONFIG_PATH = os.environ.get("PLATFORM_AGENT_CONFIG_PATH", "/opt/data/config.yaml")
DOTENV_PATH = os.environ.get("PLATFORM_AGENT_DOTENV_PATH", "/opt/data/.env")

# Secret-backed variables the agent container holds for its own process but
# _run_env withholds from every child it spawns. A2A_ACTIVITY_SECRET is the key
# hermes signs its tool-call deliveries to the bridge's loopback door with
# (the operator's a2aActivitySecretEnv); no child needs it.
_WITHHELD_FROM_CHILDREN = ("A2A_ACTIVITY_SECRET",)


def _run_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build a subprocess env with HOME redirected to /tmp for GKE container compatibility.

    This hands the child *the caller's entire environment*. That is safe today,
    but it is safe because of two facts outside this file rather than anything
    this function does, and both are worth stating because the day either stops
    holding, every call site here becomes a credential leak at once.

    1. The sandbox container holds no credentials. The operator gives it exactly
       two Secret-backed variables a child can see — SESSION_KV_API_KEY and
       SESSION_KV_SALT, both pod-scoped: neither authenticates nor pseudonymises
       anything outside this Pod. It holds a third, A2A_ACTIVITY_SECRET, the
       activity signing key hermes itself uses; this function withholds it from
       every child (_WITHHELD_FROM_CHILDREN), whatever `extra` says. Its API_SERVER_KEY is the non-secret sentinel
       `cluster-internal-trusted`, and the real credentials live in the
       credential-proxy container. See docs/credential-isolation-design.md,
       "The loopback-only exception", which owns this and is the page to change
       if it moves. The allowlist is enforced on the Go side by
       TestBuildDeployment in platformagent_manifests_test.go, and pinned here
       by TestRunEnvInheritanceContract in test_agent_common_server.py, which
       also covers the envFrom bulk-mount the Go loop cannot see.

    2. No call site crosses a privilege boundary. Callers are either an MCP
       child, whose own environment Hermes has already narrowed to an allowlist
       (`_build_safe_env` in hermes tools/mcp_tool.py, and the `env:` blocks in
       agents/platform/config.yaml), or session_kv_server spawning `hermes send`
       (or `a2a notify`, for a platform the gateway holds) as the same UID in the same container — a child that could read
       /proc/self/environ anyway. Note that session_kv_server has two shapes:
       the uvicorn instance the entrypoint backgrounds holds the whole container
       environment, while the fallback instance platform_mcp_server spawns
       inherits the stdio MCP allowlist instead, which names SESSION_KV_API_KEY
       and not the salt. Narrower, so the argument holds either way — but do not
       read this docstring as a promise that the salt is always present.

    A new caller that spawns across a UID or container boundary, or another
    variable added to the sandbox's Secret allowlist and not withheld here,
    invalidates this. Narrow
    the environment explicitly at that call site rather than reaching for this.
    """
    env = {**os.environ, "HOME": "/tmp", **(extra or {})}
    for name in _WITHHELD_FROM_CHILDREN:
        env.pop(name, None)
    return env
