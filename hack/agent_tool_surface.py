"""Print the tools a Hermes profile in the gateway pod offers the model, by name only (#9065).

Run inside the platform-agent container with the image's Hermes interpreter, from
/opt/hermes, with HERMES_HOME set to the profile's home:

    cd /opt/hermes && HERMES_HOME=/opt/data \
        /opt/hermes/.venv/bin/python3 - < hack/agent_tool_surface.py

The gateway's own home, /opt/data (the default profile on a stock install), is
the one the bridge's API turn runs under, so the inject door's turn reads it
(a2a/hermes-bridge/api.go). A named profile's home (/opt/data/profiles/<name>)
is what that profile's kanban workers read. The report names the home it read.

It asks Hermes's own functions, the ones its api_server uses to build a request
(gateway/platforms/api_server.py: _get_platform_tools(..., "api_server"), then
model_tools.get_tool_definitions), for the tool list of the api_server route and
of the cli route. It also reports whether the
terminal tool's requirement check passes, and which TERMINAL_* keys are set.

What it prints is a diagnostic for the deploy's artifacts, so it carries names
only: tool names, toolset names, TERMINAL_* key names with set/unset, and the
terminal backend's type (local, ssh, ...). No tool schema, no environment
value, no file content. Hermes's own startup output (plugins, telemetry) is
kept off stdout, and the report is the one line that starts with
REPORT_MARKER, a JSON object after it.

MCP tools are not in the lists: Hermes discovers them only when its gateway starts
(gateway/run.py start_gateway), not when model_tools is imported. The core tools,
terminal among them, are.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys

ROUTES = ("api_server", "cli")
TERMINAL_KEY_PREFIX = "TERMINAL_"
# The terminal backend types Hermes knows (tools/terminal_tool_backends.py);
# anything else is reported as "other", so no free-form value leaves the pod.
BACKEND_TYPES = frozenset({"local", "docker", "singularity", "ssh", "modal", "managed_modal", "vercel_sandbox", "daytona"})
# The report line starts with this, so the deploy step picks it out of anything
# else the process writes to stdout.
REPORT_MARKER = "AGENT_TOOL_SURFACE "


def tool_names(definitions: list) -> list[str]:
    """Sorted function names of an OpenAI-shaped tool definition list."""
    names = set()
    for item in definitions or []:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else item
        name = fn.get("name")
        if isinstance(name, str) and name:
            names.add(name)
    return sorted(names)


def env_file_keys(path: str) -> list[str]:
    """The keys an env file assigns, without their values.

    Read with errors="replace": only key names are kept, and a byte that isn't
    UTF-8 (which deploy/shared/terminal_env_pin.py also allows for) must not
    stop the report."""
    keys = []
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key = line.split("=", 1)[0].strip()
                if key.startswith("export "):
                    key = key[len("export "):].strip()
                keys.append(key)
    except (OSError, ValueError):
        return []
    return keys


def backend_type(value: object) -> str:
    return value if isinstance(value, str) and value in BACKEND_TYPES else "other"


def main() -> int:
    report: dict = {"routes": {}}
    home = os.environ.get("HERMES_HOME", "")
    report["home"] = os.path.basename(home.rstrip("/")) or "-"
    report["terminal_keys"] = {
        "process": sorted(k for k in os.environ if k.startswith(TERMINAL_KEY_PREFIX)),
        "home_env": sorted(k for k in env_file_keys(os.path.join(home, ".env")) if k.startswith(TERMINAL_KEY_PREFIX)) if home else [],
    }
    noise = io.StringIO()
    try:
        with contextlib.redirect_stdout(noise):
            from gateway.run import _load_gateway_config
            from hermes_cli.tools_config import _get_platform_tools
            from model_tools import get_tool_definitions
            from tools.terminal_tool import _get_env_config, check_terminal_requirements

            config = _load_gateway_config()
            # Hermes returns {} when the config fails to load, and the routes then
            # fall back to its defaults: say so rather than report them as configured.
            report["config_loaded"] = bool(config)
            for route in ROUTES:
                toolsets = sorted(_get_platform_tools(config, route))
                names = tool_names(get_tool_definitions(enabled_toolsets=toolsets, quiet_mode=True))
                report["routes"][route] = {"toolsets": toolsets, "tools": names, "terminal": "terminal" in names}
            env_config = _get_env_config()
            report["terminal_backend"] = backend_type(env_config.get("env_type"))
            report["terminal_ssh_host_set"] = bool(env_config.get("ssh_host"))
            report["terminal_ssh_user_set"] = bool(env_config.get("ssh_user"))
            report["terminal_requirements"] = bool(check_terminal_requirements())
    except Exception as exc:  # a diagnostic: report the failure's type, never its text
        report["error"] = type(exc).__name__
    print(REPORT_MARKER + json.dumps(report, sort_keys=True), flush=True)
    # Exit at once: a thread or exit handler Hermes's import started must not
    # hold the process (and the deploy step's timeout) after the report.
    os._exit(0)


if __name__ == "__main__":
    sys.exit(main())
