"""Run a command from a helper script task on a profile worker, through the credential broker.

A script-run task on a profile worker has no shell sandbox. The worker's own
variables in its environment are its script hand-off (a2a/worker-adapter/
script.go scriptHandoffEnv): PATH with the credential-proxy shims first, HOME
and the CREDENTIAL_PROXY_* variables. It also gets its KA_PARAM_* values and
its delegate and settings files, none of which a command needs. So `kubectl` and `gcloud` here are the
shims, sent to the broker's /v1/exec under the task's own credential, and a
cluster task's credential holds every kubectl read to its target cluster
(task_confinement injects the target's --context). No KUBECONFIG is passed:
the broker ignores one and the shim says so on stderr.

`run` has sandbox_exec.run's shape, so a helper that reads through the sandbox
on the agent pod can read here with the same calls. The command gets the
hand-off variables and nothing else from this process's environment, plus
the `extra_env` the caller names. Standard library only.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping, Sequence

#: The variables a script task's command keeps: the worker's script hand-off
#: (scriptHandoffEnv), the worker's own variables a script is given.
HANDOFF_ENV = (
    "PATH",
    "HOME",
    "CREDENTIAL_PROXY_URL",
    "CREDENTIAL_PROXY_TOKEN_FILE",
    "CREDENTIAL_PROXY_TASK_TOKEN_FILE",
)
#: A variable the command is never given: the broker ignores it.
DROPPED_ENV = "KUBECONFIG"


def command_env(extra_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """The command's environment: the hand-off variables this process holds,
    then `extra_env`, never KUBECONFIG."""
    env = {name: os.environ[name] for name in HANDOFF_ENV if os.environ.get(name)}
    for name, value in (extra_env or {}).items():
        if name != DROPPED_ENV:
            env[name] = value
    return env


def run(
    argv: Sequence[str],
    *,
    timeout: float,
    extra_env: Mapping[str, str] | None = None,
    stdin: str | None = None,
    check: bool = False,
) -> subprocess.CompletedProcess:
    """Run argv on this worker with the hand-off environment. Text in and out;
    raises subprocess.TimeoutExpired past `timeout`, CalledProcessError on a
    non-zero exit only when `check`."""
    return subprocess.run(
        list(argv),
        input=stdin,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
        env=command_env(extra_env),
    )
