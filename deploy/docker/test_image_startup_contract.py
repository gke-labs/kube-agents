"""Contract tests for what the agent image guarantees about its own startup.

Run: python3 -m unittest discover -s deploy/docker -p 'test_*.py'

Four guarantees are pinned here, all invisible from any single source file:

  * the process the entrypoint execs starts inside the shared workspace, so the
    credential-proxy shims are not refused before they run;
  * the vendored Python tree carries a bytecode cache, since the runtime cannot
    build one;
  * the event watcher's emergency stop reads the variable the operator writes,
    and reads it the way the CRD promises; and
  * the drift detector's start gate does the same, with the opposite default —
    and silently, which is why it needs a test more than the watcher does.

The entrypoint assertions run the real script rather than reading it. Every
step it takes is gated on an absolute image path (/opt/hermes, /opt/defaults)
that does not exist on a test machine, so it walks its guards and reaches the
exec with no image present — which makes the honest test available, and a
regex over the file the weaker substitute.
"""

import fnmatch
import importlib.util
import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
ENTRYPOINT = REPO_ROOT / "deploy" / "shared" / "docker-entrypoint.sh"
CLUSTER_AGENT_PROFILE = (
    REPO_ROOT / "agents" / "platform" / "scripts" / "cluster_agent_profile.py"
)
START_SERVICES = REPO_ROOT / "deploy" / "shared" / "start-services.sh"
ENVOY_CONFIG = REPO_ROOT / "deploy" / "shared" / "envoy-credential-proxy.yaml"
DOCKERFILE = REPO_ROOT / "deploy" / "docker" / "Dockerfile"
SANDBOX_DOCKERFILE = REPO_ROOT / "deploy" / "sandbox" / "Dockerfile"
WORKER_DOCKERFILE = REPO_ROOT / "a2a" / "Dockerfile.worker"
MANIFESTS_GO = (
    REPO_ROOT
    / "k8s-operator"
    / "internal"
    / "controller"
    / "platformagent_manifests.go"
)

# The default both sides have to agree on. The proxy refuses a cwd outside
# CREDENTIAL_PROXY_WORKSPACE_ROOT, so if the entrypoint's default home and the
# operator's diverge, the agent starts in a directory its own shims reject.
DEFAULT_AGENT_HOME = "/opt/data"

# Flags to python -m compileall that request optimized bytecode (.opt-1.pyc or
# .opt-2.pyc). Neither runtime image sets PYTHONOPTIMIZE or -O, so producing
# optimized bytecode leaves the interpreter with no valid cache and forces it
# back to compiling from source on every import. Matches both separated (-o 1,
# --optimize 1, --optimize=1) and attached (-o1, -qo1) flag forms.
OPTIMIZE_FLAG_RE = r"\s-[a-z]*o\d*|\s--optimize\b"

# Stages that build the shipped platform-agent image, and Dockerfile
# instructions that can pull files from the repository build context.
PLATFORM_CHAIN_STAGES = ("agent-base", "platform")
PLATFORM_STAGE_NAME = "platform"
BUILD_CONTEXT_COPY_KEYWORDS = frozenset({"COPY", "ADD"})
COPY_HEREDOC_MARKER = "<<"
COPY_OPTION_PREFIX = "--"
COPY_FROM_PREFIX = "--from="
COPY_CHMOD_PREFIX = "--chmod="
COPY_JSON_OPEN = "["
COPY_LEADING_OPTION_RE = re.compile(r"^(--\S+)(?:\s+(.*))?$", re.DOTALL)
MIN_COPY_OPERANDS = 2
PATH_SEP = "/"
CURRENT_DIR = "."
GLOBSTAR_SEGMENT = "**"
GLOB_CLASS_OPEN = "["
GLOB_CLASS_CLOSE = "]"
GLOB_GO_NEGATE = "^"
GLOB_FNMATCH_NEGATE = "!"
GLOB_CLASS_NEGATORS = (GLOB_GO_NEGATE, GLOB_FNMATCH_NEGATE)

# Specialist templates baked into platform-agent: (profile, source tree,
# in-image template dir, sibling AgentProfile persona tree left out of the
# platform-agent image because it ships in its own persona-* image).
EXCLUDED_PERSONA_SUBDIR = "persona"
SKILLS_SUBDIR = "skills"
IGNORED_DISK_ENTRIES = frozenset({"__pycache__"})
OVERLAY_ITEMS_RE = re.compile(r"OVERLAY_ITEMS\s*=\s*\(([^)]*)\)")
QUOTED_ITEM_RE = re.compile(r'"([^"]+)"')
OPTIONAL_SYNC_ITEMS_RE = re.compile(r'OPTIONAL_SYNC_ITEMS="([^"]+)"')
SPECIALIST_TEMPLATE_SPECS = (
    (
        "cluster",
        "agents/cluster",
        "/opt/cluster-template",
        "agents/cluster/persona",
    ),
    (
        "tse",
        "agents/tse",
        "/opt/tse-template",
        "agents/tse/persona",
    ),
)


def stage_body(dockerfile_text: str, target: str) -> str:
    """The Dockerfile text belonging to one `FROM … AS <target>` stage."""
    stages = re.split(r"^FROM .*? AS (\S+)\s*$", dockerfile_text, flags=re.M)
    # re.split with one group yields [pre, name, body, name, body, ...].
    for name, body in zip(stages[1::2], stages[2::2]):
        if name == target:
            return body
    raise AssertionError(f"no `FROM … AS {target}` stage in the Dockerfile")


def platform_stage(dockerfile_text: str) -> str:
    """The Dockerfile text belonging to the `platform` target."""
    return stage_body(dockerfile_text, "platform")


def joined_instructions(dockerfile_text: str) -> list:
    """Every instruction in the text, line continuations joined into one line.

    A shell command in a Dockerfile is wrapped across physical lines with
    trailing backslashes, and the parts that matter to a caller here — an
    interpreter and its `||` fallback, a `cp` and the `chmod` that repairs it —
    sit on different ones. Comment lines are dropped, including inside a
    continuation, which is how BuildKit reads them: the instruction continues
    around the comment rather than ending at it.
    """
    instructions = []
    current = []
    for line in dockerfile_text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        current.append(line.rstrip().removesuffix("\\"))
        if not line.rstrip().endswith("\\"):
            instructions.append(" ".join(current))
            current = []
    if current:
        instructions.append(" ".join(current))
    return instructions


# Dockerfile keywords are case-insensitive. Upper-casing them on the way out
# means a lower-case `copy` cannot slip past a caller that matches on "COPY".
DOCKERFILE_KEYWORDS = frozenset(
    """ADD ARG CMD COPY ENTRYPOINT ENV EXPOSE FROM HEALTHCHECK LABEL MAINTAINER
    ONBUILD RUN SHELL STOPSIGNAL USER VOLUME WORKDIR""".split()
)


def keyed_instructions(dockerfile_text: str) -> list:
    """(keyword, argument) per instruction, keyword upper-cased."""
    out = []
    for instruction in joined_instructions(dockerfile_text):
        parts = instruction.split(None, 1)
        if len(parts) == 2 and parts[0].upper() in DOCKERFILE_KEYWORDS:
            out.append((parts[0].upper(), parts[1]))
    return out


class EntrypointStartsInsideTheWorkspaceTest(unittest.TestCase):
    """The exec'd process must not inherit a cwd the credential proxy rejects.

    The image inherits WORKDIR /opt/hermes from the upstream base. Every
    credentialed CLI (kubectl, gcloud, gh, git) is a PATH shim that posts
    os.getcwd() with each request, and the proxy refuses any cwd outside the
    workspace root — so launched from /opt/hermes, even `kubectl version
    --client` fails before it runs. The cwd is the only lever that reaches every
    caller: Hermes resolves the terminal and execute_code directories from a
    ladder ending at os.getcwd(), the local backend overwrites any configured
    terminal.cwd with it, and kanban workers inherit it as child processes.
    """

    def run_entrypoint(self, home: Path, start_in: Path):
        """Run the entrypoint from `start_in` and return the exec'd cwd."""
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PLATFORM_AGENT_HOME": str(home),
        }
        result = subprocess.run(
            ["sh", str(ENTRYPOINT), "sh", "-c", "pwd"],
            cwd=str(start_in),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(
            result.returncode, 0, f"entrypoint failed:\n{result.stderr}"
        )
        return result.stdout.strip().splitlines()[-1]

    def test_the_exec_d_process_starts_in_the_agent_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            elsewhere = Path(tmp) / "elsewhere"
            home.mkdir()
            elsewhere.mkdir()
            # `elsewhere` stands in for /opt/hermes: a real directory outside
            # the workspace, which is exactly where the container would start.
            self.assertEqual(
                Path(self.run_entrypoint(home, elsewhere)).resolve(),
                home.resolve(),
            )

    def test_it_does_not_simply_inherit_the_starting_directory(self):
        # The pre-fix behaviour, stated as its own assertion so that a change
        # which quietly drops the `cd` fails here with an obvious message
        # rather than only in the test above.
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            elsewhere = Path(tmp) / "elsewhere"
            home.mkdir()
            elsewhere.mkdir()
            self.assertNotEqual(
                Path(self.run_entrypoint(home, elsewhere)).resolve(),
                elsewhere.resolve(),
            )

    def test_the_change_of_directory_cannot_kill_the_container(self):
        # The script runs under `set -e`, so an unguarded `cd` to a missing
        # directory would abort the container outright. A pod that cannot reach
        # its workspace should still come up and say so.
        text = ENTRYPOINT.read_text()
        opener = 'if ! cd "$TARGET_DIR"; then'
        self.assertIn(
            opener,
            text,
            # Named rather than dumped: the script is 300 lines, and an
            # assertion that prints all of them buries what it is asking for.
            f"docker-entrypoint.sh does not guard its cd with `{opener}`",
        )
        self.assertIn(
            "WARN",
            text.split(opener, 1)[1].split("fi", 1)[0],
            "the guarded cd fails silently; a broken mount should say so",
        )

    def test_the_default_home_is_the_one_the_operator_uses(self):
        # The two are set independently — the entrypoint from its own default,
        # CREDENTIAL_PROXY_WORKSPACE_ROOT by the operator — and the fix is only
        # correct while they agree.
        self.assertIn(
            f'TARGET_DIR="${{PLATFORM_AGENT_HOME:-{DEFAULT_AGENT_HOME}}}"',
            ENTRYPOINT.read_text(),
        )
        go = MANIFESTS_GO.read_text()
        self.assertIn(f'homeDir := "{DEFAULT_AGENT_HOME}"', go)
        self.assertRegex(
            go,
            r'Name:\s*"CREDENTIAL_PROXY_WORKSPACE_ROOT",\s*Value:\s*homeDir',
        )


class EventWatcherEmergencyStopTest(unittest.TestCase):
    """The red button that stops cluster event ingestion mid-storm.

    `spec.harness.eventWatcher.enabled: false` reaches the sidecar as one
    environment variable and is acted on by one `case` statement in
    start-services.sh. Neither end can be checked from the other: the operator's
    tests never read the script, the script is never run outside the image, and
    a container with no watcher in it stays Ready and looks healthy. So the
    failure mode is silent in both directions — a rename leaves the button
    pressing nothing, and a parsing slip stops event ingestion on installs that
    never asked for it.

    The gate is extracted from the real script and run, rather than pattern
    matched: what matters is the answer bash gives for a given value, and the
    `case` patterns are shell globs whose behaviour is easy to misread.
    """

    def setUp(self):
        self.script = START_SERVICES.read_text()
        # The variable name as the script itself spells it, so a rename on
        # either side of the contract fails rather than half-applying.
        match = re.search(
            r'case "\$\{([A-Za-z_][A-Za-z0-9_]*):-true\}" in', self.script
        )
        self.assertIsNotNone(
            match,
            "start-services.sh no longer switches on a defaulted "
            "EVENT_WATCHER_ENABLED-style variable; the emergency stop in the "
            "PlatformAgent CRD now reaches nothing",
        )
        self.env_var = match.group(1)

        body = re.search(
            r"^event_watcher_disabled\(\) \{.*?^\}$",
            self.script,
            flags=re.M | re.S,
        )
        self.assertIsNotNone(
            body, "start-services.sh has no event_watcher_disabled function"
        )
        self.gate = body.group(0)

    def ask_gate(self, value):
        """Run the real gate for `value` (None = unset) and return its verdict."""
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        if value is not None:
            env[self.env_var] = value
        result = subprocess.run(
            [
                "bash",
                "-c",
                f"set -euo pipefail\n{self.gate}\n"
                "if event_watcher_disabled; then echo DISABLED; "
                "else echo ENABLED; fi",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_an_unset_variable_keeps_the_watcher_running(self):
        # Every install that predates the field, and every one that never sets
        # it. Going quiet on upgrade would be the worst possible default: no
        # incident is reported and nothing says why.
        self.assertEqual(self.ask_gate(None), "ENABLED")

    def test_false_stops_the_watcher(self):
        for value in ("false", "False", "FALSE"):
            with self.subTest(value=value):
                self.assertEqual(self.ask_gate(value), "DISABLED")

    def test_true_is_what_the_operator_writes_on_a_normal_install(self):
        # strconv.FormatBool emits exactly this, so it is the value present on
        # the overwhelming majority of pods.
        self.assertEqual(self.ask_gate("true"), "ENABLED")

    def test_an_unrecognised_value_fails_towards_watching(self):
        # Deliberate asymmetry. A typo that silently stops event ingestion is
        # invisible; one that leaves the watcher running shows up with the next
        # event. So the ambiguous case keeps watching — and says so.
        self.assertEqual(self.ask_gate("flase"), "ENABLED")
        self.assertEqual(self.ask_gate(""), "ENABLED")

    def test_the_gate_runs_before_the_watcher_is_launched(self):
        # A gate placed after the binary starts would disable nothing.
        start = self.script.index("start_event_watcher() {")
        launched = self.script.index("/usr/local/bin/k8s-event-watcher", start)
        gated = self.script.index("if event_watcher_disabled; then", start)
        self.assertLess(
            gated,
            launched,
            "start_event_watcher launches the watcher before consulting the "
            f"{self.env_var} gate",
        )

    def test_the_disabled_path_says_so_loudly(self):
        # The only signal there is. The readiness probe covers the credential
        # proxy alone, so a pod with no watcher is externally identical to a
        # healthy one; the log line has to name the consequence and the way
        # back, not just the flag.
        disabled_branch = self.script[
            self.script.index("if event_watcher_disabled; then") :
        ].split("\n  fi\n", 1)[0]
        self.assertIn("DISABLED", disabled_branch)
        self.assertIn("spec.harness.eventWatcher.enabled", disabled_branch)

    def test_the_operator_writes_the_variable_the_script_reads(self):
        # The other half of the contract, and the half `go test` cannot see.
        self.assertRegex(
            MANIFESTS_GO.read_text(),
            rf'Name:\s*"{self.env_var}"',
            f"the operator never sets {self.env_var}, so the CRD's "
            "eventWatcher.enabled field controls nothing",
        )


class EventWatcherMetricsPortContractTest(unittest.TestCase):
    """The watcher's metrics listener, switched on by the operator through one variable.

    The operator declares the container port, admits the collector in the
    gateway NetworkPolicy and sets EVENT_WATCHER_METRICS_PORT, all from one
    constant; start-services.sh turns the variable into --metrics-addr. Neither
    end can see the other, and the failure is silent in both directions: an
    unset or renamed variable leaves --metrics-addr empty, which is the flag's
    documented disabled state, so the port stays declared, the policy stays
    open and the PodMonitoring's target is simply down, with nothing in any
    log. The derivation is extracted from the real script and run, as the
    emergency-stop gate above is. Two writers can put a value here without the
    operator: a hand-edited Deployment and an image paired with an operator
    that spells the value differently. So the script checks the value is a
    port, refuses and says so when it is not, and says which address it opens,
    since a port other than the declared one would bind fine while the
    container port and the policy still point at the declared one.
    """

    def setUp(self):
        self.script = START_SERVICES.read_text()
        launcher = re.search(
            r"^start_event_watcher\(\) \{.*?^\}$", self.script, flags=re.M | re.S
        )
        self.assertIsNotNone(
            launcher, "start-services.sh has no start_event_watcher function"
        )
        self.launcher = launcher.group(0)
        derivation = re.search(
            r'^  metrics_addr=""\n'
            r'  case "\$\{([A-Za-z_][A-Za-z0-9_]*):-\}" in\n'
            r".*?\n  esac$",
            self.launcher,
            flags=re.M | re.S,
        )
        self.assertIsNotNone(
            derivation,
            "start_event_watcher no longer derives metrics_addr from an "
            "EVENT_WATCHER_METRICS_PORT-style variable; the operator's port "
            "reaches no listener",
        )
        self.env_var = derivation.group(1)
        self.derivation = derivation.group(0)

    def derive(self, value):
        """Run the real derivation for `value` (None = unset); return (metrics_addr, stderr)."""
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        if value is not None:
            env[self.env_var] = value
        result = subprocess.run(
            [
                "bash",
                "-c",
                f"set -euo pipefail\n{self.derivation}\n"
                'printf "%s" "${metrics_addr}"',
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout, result.stderr

    def test_the_operators_port_becomes_the_listener_address_and_is_said(self):
        address, log = self.derive("9095")
        self.assertEqual(address, ":9095")
        self.assertIn("listener on :9095", log)

    def test_unset_means_no_listener(self):
        # An older operator that declares no port gets the watcher it had. An
        # empty --metrics-addr is the flag's disabled state, which the watcher's
        # own TestStartMetrics_EmptyAddressOpensNothing pins.
        self.assertEqual(self.derive(None)[0], "")
        self.assertEqual(self.derive("")[0], "")

    def test_a_value_that_is_not_a_port_opens_nothing_and_says_so(self):
        for value in ("abc", "9095x", "-1", "0", "65536", "70000"):
            with self.subTest(value=value):
                address, log = self.derive(value)
                self.assertEqual(address, "", log)
                self.assertIn(value, log, "the refusal must name the value it refused")
                self.assertIn("no /metrics listener", log)

    def test_another_valid_port_is_forwarded_but_named(self):
        # Nothing here knows the operator's constant, so a different port binds;
        # the line naming it is what a reader of a down scrape target has.
        address, log = self.derive("9096")
        self.assertEqual(address, ":9096")
        self.assertIn("listener on :9096", log)

    def test_the_launcher_passes_the_derived_address(self):
        launched = self.launcher.index("/usr/local/bin/k8s-event-watcher")
        argv = self.launcher[launched:].split("|| true", 1)[0]
        self.assertIn('--metrics-addr="${metrics_addr}"', argv)
        self.assertLess(
            self.launcher.index('metrics_addr=""'),
            launched,
            "metrics_addr is derived after the watcher is launched, so the "
            "first start never sees it",
        )

    def test_the_operator_writes_the_variable_the_script_reads(self):
        # The other half of the contract, and the half `go test` cannot see:
        # the operator names the variable through a constant, sets it on the
        # sidecar, and reserves it so spec.deployment.env cannot move the
        # listener off the declared port.
        go = MANIFESTS_GO.read_text()
        named = re.search(r'(\w+)\s*=\s*"' + re.escape(self.env_var) + '"', go)
        self.assertIsNotNone(
            named,
            f"the operator never names {self.env_var}, so the listener is "
            "never switched on",
        )
        const = named.group(1)
        self.assertRegex(
            go, rf"Name:\s*{const}\b", f"{const} is declared but never set on the sidecar"
        )
        merge = re.search(
            r"^func mergeCredentialProxyEnv\(.*?^\}$", go, flags=re.M | re.S
        )
        self.assertIsNotNone(merge, "mergeCredentialProxyEnv is gone")
        self.assertIn(
            const,
            merge.group(0),
            f"{const} is not reserved in mergeCredentialProxyEnv, so a CR can "
            "move the listener off the declared port",
        )


PEER_HEADER_VALUE = "%DOWNSTREAM_DIRECT_REMOTE_ADDRESS_WITHOUT_PORT%"


def envoy_peer_header_gaps(config, header):
    """Every place an Envoy config can reach a Unix-socket cluster without stamping ``header``.

    A cluster is a socket cluster if any endpoint is a pipe. A listener reaches
    one through a tcp_proxy (never allowed: no header can be set) or through an
    HTTP connection manager whose inline route table has a route to it. Such a
    route table must set ``header`` to the downstream direct address with
    OVERWRITE_IF_EXISTS_OR_ADD at the route-table level, and no virtual host or
    route beneath it may add or remove the same header. Returns the gaps found,
    empty when there are none.
    """
    header = header.lower()
    resources = config.get("static_resources") or {}
    socket_clusters = set()
    for cluster in resources.get("clusters") or []:
        for locality in (cluster.get("load_assignment") or {}).get("endpoints") or []:
            for endpoint in locality.get("lb_endpoints") or []:
                if "pipe" in ((endpoint.get("endpoint") or {}).get("address") or {}):
                    socket_clusters.add(cluster["name"])
    gaps = []
    if not socket_clusters:
        gaps.append("no cluster reaches a Unix socket; the check would prove nothing")

    def names_header(options):
        return [o for o in options or [] if str((o.get("header") or {}).get("key", "")).lower() == header]

    def removes_header(level):
        return header in [str(h).lower() for h in level.get("request_headers_to_remove") or []]

    for listener in resources.get("listeners") or []:
        lname = listener.get("name", "?")
        for chain in listener.get("filter_chains") or []:
            for flt in chain.get("filters") or []:
                cfg = flt.get("typed_config") or {}
                kind = cfg.get("@type", "")
                if kind.endswith("TcpProxy"):
                    if cfg.get("cluster") in socket_clusters or "weighted_clusters" in cfg:
                        gaps.append(f"{lname}: a tcp_proxy reaches the socket, where no header can be set")
                    continue
                if not kind.endswith("HttpConnectionManager"):
                    continue
                if "rds" in cfg or "scoped_routes" in cfg:
                    gaps.append(f"{lname}: routes not inline, so the header cannot be checked")
                    continue
                table = cfg.get("route_config") or {}
                forwards = False
                for vhost in table.get("virtual_hosts") or []:
                    if names_header(vhost.get("request_headers_to_add")) or removes_header(vhost):
                        gaps.append(f"{lname}/{vhost.get('name')}: a virtual host changes {header}")
                    for route in vhost.get("routes") or []:
                        action = route.get("route") or {}
                        target = action.get("cluster")
                        if target in socket_clusters or "weighted_clusters" in action or "cluster_header" in action:
                            forwards = True
                        if names_header(route.get("request_headers_to_add")) or removes_header(route):
                            gaps.append(f"{lname}/{vhost.get('name')}: a route changes {header}")
                if not forwards:
                    continue
                stamped = names_header(table.get("request_headers_to_add"))
                good = [
                    o for o in stamped
                    if o["header"].get("value") == PEER_HEADER_VALUE
                    and o.get("append_action") == "OVERWRITE_IF_EXISTS_OR_ADD"
                ]
                if len(stamped) != 1 or len(good) != 1:
                    gaps.append(f"{lname}: forwards to the socket without overwriting {header} with the direct peer")
                if removes_header(table):
                    gaps.append(f"{lname}: the route table removes {header}")
    return gaps


class EnvoyListenerRewriteContractTest(unittest.TestCase):
    """Every Envoy listener moves off loopback, or Envoy does not start.

    The baked config binds loopback; in a Pod of its own the broker's listeners
    have to accept the Pod IP (the operator passes 0.0.0.0), so start-services.sh
    rewrites every loopback listener address before launching Envoy. There are two listeners now, the
    credentialed one and the readiness probe's, and a render that moved one
    and not the other starts an Envoy whose callers, or whose probe, reach a
    port bound to loopback: a hang, or a pod that is never Ready, with nothing
    in any log. So the render counts: as many listener addresses name the Pod
    IP afterwards as named loopback before, and at least one did. The real
    functions are extracted from the script and run, as the gates above are.
    """

    ADDRESS = "10.8.0.21"

    def setUp(self):
        script = START_SERVICES.read_text()
        parts = []
        for pattern, what in (
            (r"^readonly ENVOY_LOOPBACK_ADDRESS=[^\n]*$", "the loopback constant"),
            (r"^count_listener_addresses\(\) \{.*?^\}$", "count_listener_addresses"),
            (r"^render_envoy_config\(\) \{.*?^\}$", "render_envoy_config"),
        ):
            found = re.search(pattern, script, flags=re.M | re.S)
            self.assertIsNotNone(found, f"start-services.sh no longer defines {what}")
            parts.append(found.group(0))
        self.functions = "\n".join(parts)
        self.assertIn(
            "render_envoy_config",
            re.search(r"^start_envoy\(\) \{.*?^\}$", script, flags=re.M | re.S).group(0),
            "start_envoy no longer renders through render_envoy_config",
        )
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.rendered = Path(self.directory.name) / "rendered.yaml"

    def render(self, source, address):
        """Run the real render for `source`; return (returncode, stderr)."""
        result = subprocess.run(
            [
                "bash",
                "-c",
                f'set -euo pipefail\n{self.functions}\nrender_envoy_config "$1" "$2" "$3"',
                "_",
                str(source),
                str(self.rendered),
                address,
            ],
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            capture_output=True,
            text=True,
        )
        return result.returncode, result.stderr

    def test_the_shipped_config_moves_every_listener(self):
        code, log = self.render(ENVOY_CONFIG, self.ADDRESS)
        self.assertEqual(code, 0, log)
        rendered = self.rendered.read_text()
        self.assertNotIn("127.0.0.1", rendered)
        listeners = yaml.safe_load(rendered)["static_resources"]["listeners"]
        self.assertGreaterEqual(len(listeners), 2, "the shipped config no longer carries both listeners")
        for listener in listeners:
            with self.subTest(listener=listener["name"]):
                self.assertEqual(listener["address"]["socket_address"]["address"], self.ADDRESS)

    def test_the_rendered_config_stamps_the_peer_on_every_path_to_the_socket(self):
        # The config Envoy actually runs in the broker Pod is the render, so
        # the peer header the broker binds callers by is checked on it, per
        # listener and per route (envoy_peer_header_gaps).
        code, log = self.render(ENVOY_CONFIG, self.ADDRESS)
        self.assertEqual(code, 0, log)
        rendered = yaml.safe_load(self.rendered.read_text())
        self.assertEqual([], envoy_peer_header_gaps(rendered, "X-Kube-Agents-Peer-Address"))

    def test_loopback_as_the_address_is_a_render_that_changes_nothing(self):
        code, log = self.render(ENVOY_CONFIG, "127.0.0.1")
        self.assertEqual(code, 0, log)
        self.assertEqual(self.rendered.read_text(), ENVOY_CONFIG.read_text())

    def test_a_render_that_leaves_a_listener_on_loopback_is_refused(self):
        # The one shape the substitution leaves behind: two listeners on one
        # line, of which it rewrites the first. The guard, not the substitution,
        # is what refuses it.
        source = Path(self.directory.name) / "flow.yaml"
        source.write_text(
            "static_resources:\n"
            "  listeners: ["
            "{name: a, address: {socket_address: {address: 127.0.0.1, port_value: 8765}}}, "
            "{name: b, address: {socket_address: {address: 127.0.0.1, port_value: 8768}}}]\n"
        )
        code, log = self.render(source, self.ADDRESS)
        self.assertNotEqual(code, 0, "a partial rewrite started Envoy")
        self.assertIn("rewrote 1 of 2", log)
        self.assertIn("still bound to loopback", log)

    def test_a_config_with_no_loopback_listener_is_refused(self):
        source = Path(self.directory.name) / "none.yaml"
        source.write_text("admin:\n  address:\n    pipe:\n      path: /var/run/x.sock\n")
        code, log = self.render(source, self.ADDRESS)
        self.assertNotEqual(code, 0, "a config the substitution never touched started Envoy")
        self.assertIn("rewrote 0 of 0", log)


class DriftDetectorStartGateTest(unittest.TestCase):
    """The switch that starts drift detection, and its opposite default.

    The same two-ended contract as the watcher's emergency stop above, and it
    matters more here rather than less. The watcher announces itself when it is
    switched off; `start_drift_detector` returns silently, because off is the
    ordinary state for almost every install. So a rename on either side of the
    contract leaves the detector permanently off with no log line, no failing
    Go test — the operator's tests assert the variable is *written*, never that
    the script reads the same one — and a golden file that still looks right.

    The default is inverted from the watcher's, which is the other thing worth
    pinning: absent means not started, because the Pub/Sub subscription the
    detector reads exists only where the drift-pubsub Terraform module was
    applied.
    """

    def setUp(self):
        self.script = START_SERVICES.read_text()
        # Spelled as the script spells it, and anchored on the `:-false`
        # default so this cannot silently start tracking the watcher's
        # `:-true` gate if either function is renamed.
        match = re.search(
            r'case "\$\{([A-Za-z_][A-Za-z0-9_]*):-false\}" in', self.script
        )
        self.assertIsNotNone(
            match,
            "start-services.sh no longer switches on a variable defaulted to "
            "false; spec.harness.driftDetector.enabled now reaches nothing, or "
            "has stopped defaulting to off",
        )
        self.env_var = match.group(1)

        body = re.search(
            r"^drift_detector_enabled\(\) \{.*?^\}$",
            self.script,
            flags=re.M | re.S,
        )
        self.assertIsNotNone(
            body, "start-services.sh has no drift_detector_enabled function"
        )
        self.gate = body.group(0)

    def ask_gate(self, value):
        """Run the real gate for `value` (None = unset) and return its verdict."""
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        if value is not None:
            env[self.env_var] = value
        result = subprocess.run(
            [
                "bash",
                "-c",
                f"set -euo pipefail\n{self.gate}\n"
                "if drift_detector_enabled; then echo ENABLED; "
                "else echo DISABLED; fi",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_an_unset_variable_leaves_the_detector_stopped(self):
        # The inversion, and the whole reason this gate is not the watcher's.
        # Every install that has not applied the Terraform module reaches here,
        # and starting there would give a process retrying a pull that cannot
        # succeed for the life of the pod.
        self.assertEqual(self.ask_gate(None), "DISABLED")

    def test_true_starts_it(self):
        # strconv.FormatBool emits exactly this.
        self.assertEqual(self.ask_gate("true"), "ENABLED")

    def test_false_leaves_it_stopped(self):
        for value in ("false", "False", "FALSE"):
            with self.subTest(value=value):
                self.assertEqual(self.ask_gate(value), "DISABLED")

    def test_an_unrecognised_value_fails_towards_not_detecting(self):
        # The opposite asymmetry to the watcher's, for the same reason in
        # reverse: the detector needs infrastructure the install may not have,
        # so an ambiguous value must not start it. The empty string is covered
        # here because `${VAR:-false}` substitutes the default for it, so it can
        # never reach the `case` patterns at all.
        self.assertEqual(self.ask_gate("ture"), "DISABLED")
        self.assertEqual(self.ask_gate(""), "DISABLED")

    def test_the_gate_runs_before_the_detector_is_launched(self):
        start = self.script.index("start_drift_detector() {")
        launched = self.script.index("/usr/local/bin/drift-detector", start)
        gated = self.script.index("drift_detector_enabled || return 0", start)
        self.assertLess(
            gated,
            launched,
            "start_drift_detector launches the detector before consulting the "
            f"{self.env_var} gate",
        )

    def test_the_operator_writes_the_variable_the_script_reads(self):
        # The half `go test` cannot see. Without this, changing the value of
        # driftDetectorEnabledEnv in platformagent_manifests.go passes every Go
        # test and every golden file — they asserted whatever the constant now
        # says — while switching drift detection off across the fleet.
        #
        # Matched as a bare string literal rather than on `Name:`, because this
        # one is written through a named constant instead of inline the way the
        # watcher's is.
        self.assertIn(
            f'"{self.env_var}"',
            MANIFESTS_GO.read_text(),
            f"the operator never names {self.env_var}, so the CRD's "
            "driftDetector.enabled field controls nothing",
        )


class BytecodeIsBakedAtBuildTimeTest(unittest.TestCase):
    """The image must ship the cache the runtime is unable to produce.

    The base image sets PYTHONDONTWRITEBYTECODE=1 and /opt/hermes is read-only
    to the pod's uid, so nothing can write a __pycache__ at runtime: a live pod
    shows 9366 .py files under /opt/hermes and 0 .pyc. Every Python process the
    container starts therefore re-parses the whole tree from source.
    """

    def setUp(self):
        self.stage = platform_stage(DOCKERFILE.read_text())

    def compileall_command(self):
        """The whole RUN instruction that precompiles, continuations joined."""
        for instruction in joined_instructions(self.stage):
            if "compileall" in instruction:
                return instruction
        self.fail("the platform stage does not precompile /opt/hermes")

    def test_the_platform_stage_precompiles_the_vendored_tree(self):
        self.assertIn("/opt/hermes", self.compileall_command())

    def test_it_compiles_with_the_interpreter_that_will_import(self):
        # A .pyc is only loaded by an interpreter whose magic tag matches the
        # one that wrote it, so a bare `python3` here would bake a cache the
        # venv silently ignores.
        self.assertIn("/opt/hermes/.venv/bin/python3", self.compileall_command())

    def test_it_does_not_ask_for_optimized_bytecode(self):
        # The runtime sets neither PYTHONOPTIMIZE nor -O, so it looks for the
        # plain .cpython-NNN.pyc. An `-o` here would write .opt-N files that
        # nothing loads.
        self.assertNotRegex(self.compileall_command(), OPTIMIZE_FLAG_RE)

    def test_a_module_that_will_not_compile_does_not_break_the_build(self):
        # Large vendored trees carry the odd file that cannot be compiled. The
        # cache is an optimisation; losing part of it is today's behaviour, and
        # not a reason to fail the image.
        self.assertIn("||", self.compileall_command())


class SandboxBytecodeIsBakedAtBuildTimeTest(unittest.TestCase):
    """The sandbox image must precompile Python stdlib and purelib bytecode (#4027).

    The sandbox image sets PYTHONDONTWRITEBYTECODE=1 (so root-run scripts do not
    leave caches in /opt/defaults) and the non-root agent shell cannot write to
    the root-owned standard library under /usr/lib/python3.14 or installed
    packages under /usr/local/lib/python3.14/dist-packages. Without a build-time
    compileall pass, every python3 and credential-proxy-exec invocation
    recompiles modules from source, wasting ~0.85s of shell CPU per command.
    """

    def setUp(self):
        self.text = SANDBOX_DOCKERFILE.read_text()

    def compileall_command(self):
        """The whole RUN instruction that precompiles the stdlib."""
        for instruction in joined_instructions(self.text):
            if "compileall" in instruction:
                return instruction
        self.fail("deploy/sandbox/Dockerfile does not precompile the standard library")

    def test_the_sandbox_image_precompiles_the_standard_library(self):
        cmd = self.compileall_command()
        self.assertIn("stdlib", cmd)

    def test_a_module_that_will_not_compile_does_not_break_the_build(self):
        self.assertIn("||", self.compileall_command())

    def test_it_compiles_with_python3(self):
        # In the sandbox image python3 is the container's interpreter on PATH
        self.assertIn("python3 -m compileall", self.compileall_command())

    def test_it_does_not_ask_for_optimized_bytecode(self):
        self.assertNotRegex(self.compileall_command(), OPTIMIZE_FLAG_RE)

    def test_optimize_flag_regex_rejects_attached_and_separated_forms(self):
        for flag in ("-o 1", "-o1", "-o2", "-qo1", "--optimize=1", "--optimize 1", "--optimize"):
            with self.subTest(flag=flag):
                self.assertRegex(f"python3 -m compileall {flag} /path", OPTIMIZE_FLAG_RE)
        for valid in ("-q -j 0", "-j0", "--invalidation-mode=timestamp"):
            with self.subTest(valid=valid):
                self.assertNotRegex(f"python3 -m compileall {valid} /path", OPTIMIZE_FLAG_RE)

    def test_it_verifies_minimum_pyc_count(self):
        cmd = self.compileall_command()
        self.assertRegex(cmd, r"find\s+.*\.pyc.*-ge\s+\d+")
        # The count must not be satisfiable by .opt-N files, which the runtime
        # never loads. This exclusion is the one guard that covers every route
        # to them (-o, -oN, -O, PYTHONOPTIMIZE), not only the flag the regex sees.
        self.assertIn("! -name '*.opt-*.pyc'", cmd)


class TheShimStartsFromBytecodeTest(unittest.TestCase):
    """The sandbox and worker images start the credential proxy client from
    bytecode compiled in the build.

    Every brokered `gcloud` and `kubectl` call starts the client as a new
    process. A script is compiled at every start, so the images install a
    launcher (deploy/shared/credential-proxy-exec.py) that imports the client
    as a module, with the module's bytecode beside it. No run-time user can
    write that bytecode: the folder is root's.
    """

    LIBEXEC = "/opt/credential-proxy/libexec"
    MODULE = f"{LIBEXEC}/credential_proxy_client.py"
    LAUNCHER = f"{LIBEXEC}/credential-proxy-exec"

    def instructions(self, dockerfile):
        return joined_instructions(dockerfile.read_text())

    def compile_step(self, dockerfile):
        steps = [i for i in self.instructions(dockerfile) if "compileall" in i and self.MODULE in i]
        self.assertEqual(1, len(steps), f"{dockerfile.name} compiles the client module once")
        return steps[0]

    def test_both_images_install_the_launcher_beside_the_module(self):
        for dockerfile in (SANDBOX_DOCKERFILE, WORKER_DOCKERFILE):
            with self.subTest(dockerfile.name):
                copies = [i.split() for i in self.instructions(dockerfile) if i.startswith("COPY ")]
                self.assertIn(["deploy/shared/credential-proxy-exec.py", self.LAUNCHER], [c[-2:] for c in copies])
                self.assertIn(["agents/platform/scripts/credential_proxy_client.py", self.MODULE], [c[-2:] for c in copies])
                self.assertNotIn(
                    "agents/platform/scripts/credential_proxy_client.py",
                    [c[-2] for c in copies if c[-1].endswith("/credential-proxy-exec")],
                    "the client's source is not installed as the command: it would be compiled at every start",
                )

    def test_the_module_is_compiled_so_that_the_bytecode_loads_unchecked(self):
        for dockerfile in (SANDBOX_DOCKERFILE, WORKER_DOCKERFILE):
            with self.subTest(dockerfile.name):
                step = self.compile_step(dockerfile)
                self.assertIn("python3 -m compileall", step)
                self.assertIn("--invalidation-mode unchecked-hash", step)
                self.assertNotRegex(step, OPTIMIZE_FLAG_RE)

    def test_the_build_fails_when_the_launcher_does_not_load_the_bytecode(self):
        for dockerfile in (SANDBOX_DOCKERFILE, WORKER_DOCKERFILE):
            with self.subTest(dockerfile.name):
                step = self.compile_step(dockerfile)
                compiled, _, guard = step.partition("python3 -v ")
                self.assertIn("compileall", compiled, "the guard runs after the compile")
                self.assertIn("credential-proxy-exec --help", guard)
                self.assertRegex(guard, r"\|\s+grep \"code object from '" + self.LIBEXEC + r"/__pycache__/credential_proxy_client")
                self.assertNotIn("||", step, "nothing swallows a failed guard")

    def test_the_sandbox_keeps_the_command_on_its_old_path(self):
        step = self.compile_step(SANDBOX_DOCKERFILE)
        self.assertIn(f"ln -s {self.LAUNCHER} /usr/local/bin/credential-proxy-exec", step)

    def test_the_sandbox_step_comes_after_the_standard_library_step(self):
        """`SandboxBytecodeIsBakedAtBuildTimeTest` reads the first compileall
        step as the standard library's."""
        steps = [i for i in self.instructions(SANDBOX_DOCKERFILE) if "compileall" in i]
        self.assertIn("stdlib", steps[0])
        self.assertIn(self.MODULE, steps[-1])


class BytecodePremiseTest(unittest.TestCase):
    """The interpreter behaviour the build step depends on.

    Baking the cache only helps if PYTHONDONTWRITEBYTECODE blocks *writing* and
    not *reading*, and only works if compileall ignores the flag. Both are
    documented CPython behaviour rather than anything this repo controls, which
    is exactly why they are worth pinning: if a future base image changes
    either, the Dockerfile step becomes a silent no-op.
    """

    def setUp(self):
        # Some distributions patch cache_from_source to redirect __pycache__
        # out of the source tree — macOS's system Python writes to
        # ~/Library/Caches instead. Such an interpreter cannot answer a
        # question about in-tree bytecode, and quietly passing would be worse
        # than not running.
        probe = importlib.util.cache_from_source("/tmp/probe.py")
        if not probe.startswith("/tmp/"):
            self.skipTest(
                f"{sys.executable} redirects the bytecode cache to {probe}; "
                "the container's interpreter does not"
            )
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.pkg = Path(self.tmp) / "pkg"
        self.pkg.mkdir()
        (self.pkg / "__init__.py").write_text("")
        (self.pkg / "mod.py").write_text("X = 1\n")

    def compileall(self):
        return subprocess.run(
            [sys.executable, "-m", "compileall", "-q", self.tmp],
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True,
            text=True,
            timeout=120,
        )

    def test_compileall_writes_a_cache_even_when_writes_are_suppressed(self):
        result = self.compileall()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(
            list(self.pkg.glob("__pycache__/mod.*.pyc")),
            "compileall honoured PYTHONDONTWRITEBYTECODE and wrote nothing; "
            "the Dockerfile step would bake no cache at all",
        )

    def test_an_existing_cache_is_read_even_when_writes_are_suppressed(self):
        self.assertEqual(self.compileall().returncode, 0)

        # Rewrite the source to a different value, keeping its length and mtime
        # so the cache still validates. If the import returns the OLD value,
        # the .pyc was used; if the new one, the cache was ignored.
        source = self.pkg / "mod.py"
        stat = source.stat()
        source.write_text("X = 2\n")
        os.utime(source, (stat.st_atime, stat.st_mtime))

        result = subprocess.run(
            [sys.executable, "-c", "from pkg import mod; print(mod.X)"],
            cwd=self.tmp,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.strip(),
            "1",
            "the baked cache was ignored and the source recompiled",
        )

    def test_a_stale_cache_is_rejected_rather_than_trusted(self):
        # The other half of the safety argument: the baked .pyc is validated
        # against its source, so it cannot serve stale code if the tree is
        # ever rebuilt on top of it.
        self.assertEqual(self.compileall().returncode, 0)
        source = self.pkg / "mod.py"
        source.write_text("X = 99\n")  # mtime moves this time.

        result = subprocess.run(
            [sys.executable, "-c", "from pkg import mod; print(mod.X)"],
            cwd=self.tmp,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.stdout.strip(), "99")


class SkillProvenanceContractTest(unittest.TestCase):
    """What the build writes and what the entrypoint checks have to stay one thing.

    The manifest is produced by `sha256sum` in the Dockerfile and read by
    verify_skills_provenance.py at boot, and neither file imports the other.
    Every assertion below is a way the two can drift apart while both still
    look correct on their own — and each drift fails somewhere far from here:
    a tree the build stopped covering verifies clean forever, a tree the build
    still covers but the entrypoint stopped checking does the same, and an
    exclusion the two disagree about crash-loops every pod of a perfectly good
    image.
    """

    TREES = (
        "/opt/hermes/skills",
        "/opt/platform-template/skills",
        "/opt/cluster-template/skills",
        "/opt/tse-template/skills",
    )

    def setUp(self):
        self.stage = platform_stage(DOCKERFILE.read_text())
        self.entrypoint = ENTRYPOINT.read_text()
        spec = importlib.util.spec_from_file_location(
            "verify_skills_provenance",
            REPO_ROOT / "agents" / "platform" / "scripts" / "verify_skills_provenance.py",
        )
        self.vsp = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.vsp)

    def generation_block(self):
        """The Dockerfile RUN that writes the manifests, continuations joined."""
        for instruction in joined_instructions(self.stage):
            if "sha256sum" in instruction:
                return instruction
        self.fail("the platform stage does not generate a skill manifest")

    def test_the_build_and_the_verifier_agree_on_the_manifest_name(self):
        # The manifest sits inside the tree it describes, so both sides have to
        # leave the same filename out of its own checksums. Disagree, and the
        # verifier reports the manifest as an untracked file on every boot.
        self.assertIn(self.vsp.MANIFEST_NAME, self.generation_block())

    def test_every_tree_the_build_covers_is_checked_at_boot(self):
        block = self.generation_block()
        for tree in self.TREES:
            with self.subTest(tree=tree):
                self.assertIn(tree, block)
                self.assertIn(tree, self.entrypoint)

    def test_bytecode_is_compiled_before_it_is_hashed(self):
        # `compileall /opt/hermes` writes __pycache__ under /opt/hermes/skills,
        # so its position relative to `sha256sum` decides whether bytecode is
        # inside the manifest or an ordering accident. It runs in this same RUN
        # and ahead of the manifest loop, which is what makes covering it
        # deterministic. Move it back out to a RUN of its own, or after the
        # loop, and every boot of a correct image fails closed on files the
        # manifest never saw.
        block = self.generation_block()
        self.assertIn("compileall", block)
        self.assertLess(block.index("compileall"), block.index("sha256sum"))

    def test_bytecode_is_not_carved_out_of_the_manifest(self):
        # CPython's default invalidation is source mtime plus size, not a
        # content hash, and nothing here passes --invalidation-mode
        # checked-hash. A .pyc is therefore an independent artifact: rewrite one
        # under a preserved mtime and the interpreter runs it. An exclusion is
        # also a name a symlink can be given, which is why neither side has one.
        block = self.generation_block()
        self.assertNotIn("__pycache__", block)
        self.assertNotIn(".pyc", block)
        for gone in ("EXCLUDED_DIRS", "EXCLUDED_SUFFIXES", "is_excluded"):
            with self.subTest(name=gone):
                self.assertFalse(hasattr(self.vsp, gone))

    def test_the_generated_manifest_is_checked_for_completeness(self):
        # `find … | sort > manifest` exits with sort's status, and no POSIX sh
        # has pipefail, so a find that died half-way ships a short manifest from
        # a build that exited 0 — and that manifest then verifies clean.
        self.assertRegex(self.generation_block(), r"wc -l")

    def test_a_symlinked_tree_breaks_the_build_and_not_the_pod(self):
        # `find -type f` tests the link rather than its target, so a symlink is
        # never in the manifest, and the verifier refuses every one it finds.
        # The two only stay consistent if a base image that starts shipping
        # links is caught in a red build instead of in a pod that will not start.
        self.assertIn("-type l", self.generation_block())

    def test_the_trees_are_taken_away_from_the_runtime_user(self):
        # The barrier the boot check cannot be: the agent runs as uid 10000, so
        # a tree it still owns can be rewritten between the check and the next
        # one. Losing this line leaves detection with nothing behind it.
        self.assertIn("chown -R root:root", self.generation_block())

    def test_the_barrier_covers_the_personas_and_not_just_the_skills(self):
        # SOUL.md, AGENTS.md, CAPABILITIES.md, governance/, cron/ and config.yaml
        # sit beside skills/ in the same templates and are force-synced into every
        # profile by entrypoint step 2.6. Narrowing the chown back to the skills
        # subdirectories would leave the more load-bearing half of the image's
        # prompt material writable by the uid it is meant to be protected from.
        #
        # /opt/hermes/plugins, /opt/defaults/scripts and /opt/chat-template are in
        # the same list for the same reason and are covered by no manifest, so this
        # assertion is the only thing holding them: the first is Python imported
        # into the agent's own process; the second holds the checker for the
        # manifests generated just above, and a checker the checked party can
        # rewrite reports whatever it is told to; the third is the config template
        # entrypoint step 2d back-fills absent keys into the live default profile
        # from, on every boot, so a key added to the image copy installs itself.
        #
        # The barrier is allowed to be applied in more than one RUN of the stage:
        # the base plugin tree is chowned in the stage's FIRST RUN so its ~130MB
        # copy-up layer caches across template edits, with the repo's staged
        # plugins arriving root-owned through the final RUN's cp -a. What this
        # test holds is that every root is behind SOME root chown in the stage,
        # not where that chown sits.
        code = "\n".join(
            line for line in self.stage.splitlines() if not line.lstrip().startswith("#")
        )
        chowns = re.findall(r"chown -R root:root ([^;\n]*)", code)
        self.assertTrue(chowns, "the platform stage no longer chowns anything to root")
        covered = " ".join(chowns)
        for root in (
            "/opt/hermes/skills",
            "/opt/hermes/plugins",
            "/opt/platform-template",
            "/opt/cluster-template",
            "/opt/tse-template",
            "/opt/chat-template",
            "/opt/defaults/scripts",
        ):
            with self.subTest(root=root):
                self.assertRegex(covered, rf"{re.escape(root)}(\s|$)")

    def test_the_barrier_reaches_the_sidecars_copy_of_the_shared_scripts(self):
        # /opt/defaults/scripts exists twice. The platform stage's copy is
        # root-owned by the chown above; the credential-proxy stage builds FROM
        # the Ubuntu base and fills its own, so nothing above reaches it. Leaving that
        # one hermes-owned would put the weaker copy in the container holding the
        # credentials — credential_proxy.py, github_token_refresh.py and
        # gke_endpoint.py all run out of it as uid 10000 — and would quietly
        # falsify the stage comment claiming the two directories are identical.
        sidecar = stage_body(DOCKERFILE.read_text(), "credential-proxy")
        copies = re.findall(
            r"^COPY((?:\s+--\S+)*)((?:[^\n]*\\\n)*[^\n]*)$", sidecar, flags=re.M
        )
        into_scripts = [
            flags for flags, body in copies if "/opt/defaults/scripts" in body
        ]
        self.assertTrue(
            into_scripts, "no COPY into /opt/defaults/scripts in credential-proxy"
        )
        for flags in into_scripts:
            self.assertIn("--chown=root:root", flags)

    def test_a_tree_missing_at_build_time_fails_the_build(self):
        # The asymmetry that would otherwise point the wrong way: the boot check
        # refuses to start a pod whose tree has no manifest beside it, so a build
        # that quietly skipped a missing tree would ship a green image that
        # crash-loops the fleet. Both halves have to be fail-closed.
        block = self.generation_block()
        self.assertNotIn('[ -d "$d" ] || continue', block)
        existence_check = block[block.index('[ -d "$d" ]') : block.index("-type l")]
        self.assertIn("exit 1", existence_check)

    def test_verification_precedes_the_copy_onto_the_pvc(self):
        # A tree that fails must not have reached a profile first. Step 2's bulk
        # copy is the first thing that spreads any of it.
        check = self.entrypoint.index("verify_skills_provenance.py")
        copy = self.entrypoint.index("cp -ru /opt/defaults/.")
        self.assertLess(check, copy)

    def test_the_boot_check_refuses_to_start_rather_than_warning(self):
        # Every other step in the entrypoint degrades with a WARN. This one must
        # not: continuing means loading prompt material nobody can account for.
        step = self.entrypoint[self.entrypoint.index("SKILL_PROVENANCE_SCRIPT="):]
        step = step[: step.index("\n# 1.6 ")]
        self.assertIn("exit 1", step)
        self.assertNotIn("WARN", step)

    def test_the_boot_check_runs_under_the_venv_interpreter(self):
        # A bare `python3` is not guaranteed to exist in the image, and the one
        # the runtime actually uses is the venv's.
        step = self.entrypoint[self.entrypoint.index("SKILL_PROVENANCE_SCRIPT="):]
        step = step[: step.index("\n# 1.6 ")]
        self.assertIn('"$INSTALL_DIR/.venv/bin/python3"', step)

    def test_the_manifest_mode_lets_a_profile_be_overlaid_twice(self):
        # The manifest sits inside the tree it describes, so every copy of that
        # tree carries it onto the PVC — and both copies preserve mode while
        # neither can preserve ownership. A read-only manifest therefore lands
        # owned by the runtime uid with no write bit, and the next overlay of
        # that profile raises out of profile_scaffold.overlay_template, dropping
        # every item after `skills`. The mode is taken from the Dockerfile rather
        # than assumed, so re-introducing `chmod 444` fails here.
        mode = re.search(
            rf"chmod (\d+) \"\$d/{re.escape(self.vsp.MANIFEST_NAME)}\"", self.generation_block()
        )
        self.assertIsNotNone(mode, "the build no longer sets an explicit manifest mode")
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "skills"
            (source / "one").mkdir(parents=True)
            (source / "one" / "SKILL.md").write_text("---\nname: one\n---\n")
            manifest = source / self.vsp.MANIFEST_NAME
            manifest.write_text("0  ./one/SKILL.md\n")
            manifest.chmod(int(mode.group(1), 8))

            profile = Path(tmp) / "profile" / "skills"
            shutil.copytree(source, profile, dirs_exist_ok=True)
            shutil.copytree(source, profile, dirs_exist_ok=True)

    def test_a_missing_verifier_stops_the_pod_rather_than_the_check(self):
        # What decides whether the check is mandatory has to be the manifest, not
        # the script. Both are root-owned now — the manifest inside the tree it
        # describes, the script in /opt/defaults/scripts — so this is no longer
        # about an `rm` the runtime uid can issue; it is about the alternative to
        # reporting a missing checker being to skip the tree it would have
        # checked. Gate on the script and a truncated image verifies clean
        # forever, silently, in the one step whose point is failing closed.
        step = self.entrypoint[self.entrypoint.index("SKILL_PROVENANCE_SCRIPT="):]
        step = step[: step.index("\n# 1.6 ")]
        self.assertIn(f'[ -f "$_tree/{self.vsp.MANIFEST_NAME}" ] || continue', step)
        gate = step[: step.index("--manifest")]
        self.assertIn('[ ! -f "$SKILL_PROVENANCE_SCRIPT" ]', gate)
        self.assertIn("exit 1", gate)

    def test_the_verifier_is_shipped_where_the_entrypoint_looks_for_it(self):
        # It is COPYed into /opt/defaults/scripts with the rest of the platform
        # scripts; the entrypoint hard-codes that path rather than the PVC copy,
        # which `cp -ru` can leave older than the image.
        self.assertIn("/opt/defaults/scripts/verify_skills_provenance.py", self.entrypoint)
        self.assertRegex(self.stage, r"COPY [^\n]*agents/platform/scripts/ [^\n]*/opt/defaults/scripts/\n")


# The tree no normalization loop walks, so every write into it has to carry its
# own mode. Held as a prefix rather than a set of filenames: the point is that a
# fourth module dropped in beside the three is caught too.
UNNORMALIZED_TREE = "/opt/hermes/hermes_cli"

# The trees the `platform` stage's loop does normalize, which is what lets the
# unmoded COPYs into them stand.
NORMALIZED_TREES = ("/opt/hermes/plugins", "/opt/hermes/gateway", "/opt/hermes/tools")

FILE_WRITING_COMMANDS = ("cp", "mv", "install")

# `do`, `then` and friends lead a segment when a write sits inside a loop or a
# conditional; stripping them reads the write as the write it is.
SHELL_KEYWORDS = ("do", "done", "then", "else", "elif", "fi", "!")


def grants_world_read(mode: str) -> bool:
    """True when a `chmod` or `--chmod` mode argument grants read to `other`.

    Both notations, because a false red here reads as "your correct Dockerfile
    is wrong" and invites someone to change working code to satisfy a parser.
    """
    if re.fullmatch(r"[0-7]{3,4}", mode):
        return bool(int(mode, 8) & 0o004)
    # Symbolic. Only a clause naming `o` or `a` reaches `other`, and only `+`
    # or `=` grants: `a+r`, `ugo+r` and `o=rX` do, `u+r` and `go-r` do not.
    return any(
        re.fullmatch(r"[ugoa]*[ao][ugoa]*[+=][rwxXst]*r[rwxXst]*", clause)
        for clause in mode.split(",")
    )


def _parse_copy(argument: str):
    """(sources, destination, --chmod value or None, --from value or None), or None.

    Supports both shell-form arguments and Docker JSON exec-form lists
    (``COPY --chown=... ["src", "/dst"]``). Raises ValueError on malformed
    JSON lists so a broken JSON-form COPY/ADD cannot silently bypass a guard.
    Heredoc COPY/ADD instructions are skipped — the repository has none, and
    guessing at one would be a false failure rather than a caught bug.
    """
    rest = argument.strip()
    mode = None
    from_stage = None
    while rest.startswith(COPY_OPTION_PREFIX):
        match = COPY_LEADING_OPTION_RE.match(rest)
        if match is None:
            break
        flag = match.group(1)
        rest = (match.group(2) or "").lstrip()
        if flag.startswith(COPY_CHMOD_PREFIX):
            mode = flag[len(COPY_CHMOD_PREFIX) :]
        elif flag.startswith(COPY_FROM_PREFIX):
            from_stage = flag[len(COPY_FROM_PREFIX) :]
    if rest.startswith(COPY_JSON_OPEN):
        try:
            items = json.loads(rest)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"malformed JSON-form COPY/ADD arguments: {rest!r}"
            ) from exc
        if (
            not isinstance(items, list)
            or len(items) < MIN_COPY_OPERANDS
            or not all(isinstance(item, str) for item in items)
        ):
            raise ValueError(
                f"JSON-form COPY/ADD must be a list of at least "
                f"{MIN_COPY_OPERANDS} strings: {rest!r}"
            )
        return items[:-1], items[-1], mode, from_stage
    if COPY_HEREDOC_MARKER in rest:
        return None
    try:
        tokens = shlex.split(rest)
    except ValueError:
        return None
    if len(tokens) < MIN_COPY_OPERANDS:
        return None
    return tokens[:-1], tokens[-1], mode, from_stage


def copy_destination_and_mode(argument: str):
    """(destination, --chmod value or None) for a COPY, or (None, None)."""
    parsed = _parse_copy(argument)
    if parsed is None:
        return None, None
    _, destination, mode, _ = parsed
    return destination, mode


def copy_sources_and_destination(argument: str):
    """(sources, destination) for a build-context COPY/ADD, or ([], None)."""
    parsed = _parse_copy(argument)
    if parsed is None:
        return [], None
    sources, destination, _, from_stage = parsed
    if from_stage is not None:
        return [], None
    return sources, destination


def install_mode(tokens):
    """The mode an `install` command was given, in either notation, or None."""
    for index, token in enumerate(tokens):
        if token.startswith("--mode="):
            return token.split("=", 1)[1]
        if token.startswith("-m") and len(token) > 2:
            return token[2:]
        if token == "-m" and index + 1 < len(tokens):
            return tokens[index + 1]
    return None


def run_commands(argument: str):
    """The tokenized commands a shell would run for one RUN body."""
    for segment in re.split(r"&&|\|\||[;|]", argument):
        tokens = segment.split()
        while tokens and tokens[0] in SHELL_KEYWORDS:
            tokens.pop(0)
        if tokens:
            yield tokens


def normalization_loops(stage_text: str):
    """The tree lists of the stage's `for d in … ; do find … chmod` loops.

    The lists themselves, not the enclosing RUN's text: a tree that a later
    `cp -a` in the same RUN merely mentions is not a tree the loop normalizes,
    and matching on the RUN as a whole cannot tell the two apart.
    """
    for keyword, argument in keyed_instructions(stage_text):
        if keyword != "RUN" or "-type f -exec chmod" not in argument:
            continue
        for trees in re.findall(r"\bfor\s+\w+\s+in\s+(.*?);?\s*\bdo\b", argument):
            yield trees.split()


class HermesCliPatchesShipWorldReadableTest(unittest.TestCase):
    """The patched modules have to be readable by the uid that imports them.

    `agentplugins/lib/plugin_image.sh:798` states the mechanism and stages the
    plugin image against it; the same thing reaches the agent image by a
    different route. Git tracks one permission bit, so a tree checked out under
    `umask 077` carries mode 0600 throughout, an unmoded `COPY` brings that into
    the image, and `cp` — which masks the source's mode by the umask in force
    rather than repairing it — carries it the rest of the way. The agent runs as
    uid 10000, so the same Dockerfile yields a working image on one builder and,
    on another, one that dies on its first import:

        PermissionError: [Errno 13] Permission denied:
          '/opt/hermes/hermes_cli/kanban_scheduling.py'

    Precompiled bytecode does not paper over it. CPython derives a `.pyc`'s
    mode from its source's, so an unreadable source has an unreadable cache.

    Nothing else catches a regression here. CI builds under `umask 022`, where
    an unmoded COPY lands at 0644 by luck and every gate stays green; the
    failure reaches only whoever builds in a hardened environment, at agent
    startup, as a stack trace with no visible connection to their umask.

    Scope. These are pinned for `/opt/hermes/hermes_cli` because it is the one
    patch destination no normalization loop walks, so a write into it is the one
    that has to carry its own mode. The other destinations are swept by the
    `platform` stage's loop, which is checked below — but only in the `platform`
    image. `credential-proxy` does not build from `agent-base` and holds none of
    /opt/hermes, so those COPYs do not reach it.

    These read the Dockerfile, so they pin what the build is told to do and not
    what a layer ends up holding, and they see only `COPY` and the `cp`/`mv`/
    `install` family. A module arriving by `ADD`, a redirect, `tar -x`, or a
    Python applier using `shutil.copy` — which also preserves the source mode —
    is outside them, as are the base image's own modes and the `/tmp/*` staging
    directories the patch layers copy through.
    """

    def setUp(self):
        self.text = DOCKERFILE.read_text()
        self.instructions = keyed_instructions(self.text)
        self.assertTrue(self.instructions, "the Dockerfile parsed to nothing")

    def test_every_copy_into_hermes_cli_sets_a_world_readable_mode(self):
        offenders = []
        for keyword, argument in self.instructions:
            if keyword != "COPY":
                continue
            destination, mode = copy_destination_and_mode(argument)
            if destination is None or not destination.startswith(UNNORMALIZED_TREE):
                continue
            if mode is None:
                offenders.append(f"{destination} (no --chmod)")
            elif not grants_world_read(mode):
                offenders.append(f"{destination} (--chmod={mode})")
        self.assertEqual(
            [],
            offenders,
            f"these COPY instructions write into {UNNORMALIZED_TREE}, which no "
            "normalization loop walks, without a world-readable --chmod. On a builder "
            "whose umask is stricter than 022 the file lands unreadable and the agent "
            "dies at import as uid 10000. Add --chmod=0644.",
        )

    def test_every_run_that_writes_into_hermes_cli_sets_a_world_readable_mode(self):
        offenders = []
        for keyword, argument in self.instructions:
            if keyword != "RUN":
                continue
            commands = list(run_commands(argument))
            # A world-readable chmod anywhere in the same RUN is an equally good
            # fix, so collect those before judging the writes. A chmod to some
            # other mode is not a fix and does not count.
            chmodded = set()
            for tokens in commands:
                if tokens[0] != "chmod":
                    continue
                # Flags first, so `chmod -R a+r <tree>` reads as the fix it is.
                operands = [token for token in tokens[1:] if not token.startswith("-")]
                if len(operands) > 1 and grants_world_read(operands[0]):
                    chmodded.update(operands[1:])
            for tokens in commands:
                if tokens[0] not in FILE_WRITING_COMMANDS:
                    continue
                destination = tokens[-1]
                if not destination.startswith(UNNORMALIZED_TREE):
                    continue
                if destination in chmodded:
                    continue
                mode = install_mode(tokens) if tokens[0] == "install" else None
                if mode is not None and grants_world_read(mode):
                    continue
                offenders.append(" ".join(tokens))
        self.assertEqual(
            [],
            offenders,
            f"these commands write into {UNNORMALIZED_TREE} without setting a "
            "world-readable mode. `cp` gives the destination the source's mode masked "
            "by the umask, so a 0600 source stays 0600 and the uid 10000 the agent runs "
            "as cannot read it. Use `install -m 0644` instead.",
        )

    def test_the_platform_stage_still_normalizes_the_other_patch_destinations(self):
        # The two tests above are scoped to hermes_cli because everywhere else a
        # patch lands is swept by the platform stage's loop. Dropping a tree from
        # that loop would silently widen the bug rather than fail anything, so
        # pin its membership here.
        loops = list(normalization_loops(platform_stage(self.text)))
        self.assertTrue(
            loops,
            "the platform stage no longer normalizes any tree with a `for d in … ; do "
            "find … -type f -exec chmod` loop; the unmoded COPYs into /opt/hermes/tools "
            "and /opt/hermes/gateway now depend on the builder's umask",
        )
        swept = {tree for trees in loops for tree in trees}
        for tree in NORMALIZED_TREES:
            self.assertIn(
                tree,
                swept,
                f"{tree} is written by COPY instructions that set no mode, so it has to "
                "stay in the platform stage's normalization loop",
            )


def _top_level_template_entries(source_dir: str) -> set[str]:
    """Top-level entries under `source_dir` excluding the AgentProfile persona subdir."""
    prefix = f"{source_dir}{PATH_SEP}"
    try:
        listed = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "ls-files", "--", source_dir],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
    except (OSError, subprocess.CalledProcessError):
        listed = []
    if listed:
        entries = {
            path[len(prefix) :].split(PATH_SEP, 1)[0]
            for path in listed
            if path.startswith(prefix)
        }
    else:
        entries = {
            child.name
            for child in (REPO_ROOT / source_dir).iterdir()
            if not child.name.startswith(CURRENT_DIR)
            and child.name not in IGNORED_DISK_ENTRIES
        }
    return entries - {EXCLUDED_PERSONA_SUBDIR}


def _translate_go_glob_segment(segment: str) -> str:
    """Translate BuildKit/Go `[^...]` character classes to fnmatch `[!...]`."""
    out: list[str] = []
    index = 0
    length = len(segment)
    while index < length:
        if segment[index] != GLOB_CLASS_OPEN:
            out.append(segment[index])
            index += 1
            continue
        cursor = index + 1
        negated_caret = False
        if cursor < length and segment[cursor] in GLOB_CLASS_NEGATORS:
            negated_caret = segment[cursor] == GLOB_GO_NEGATE
            cursor += 1
        if cursor < length and segment[cursor] == GLOB_CLASS_CLOSE:
            cursor += 1
        while cursor < length and segment[cursor] != GLOB_CLASS_CLOSE:
            cursor += 1
        if cursor >= length:
            out.append(segment[index])
            index += 1
            continue
        if negated_caret:
            out.append(
                GLOB_CLASS_OPEN
                + GLOB_FNMATCH_NEGATE
                + segment[index + 2 : cursor + 1]
            )
        else:
            out.append(segment[index : cursor + 1])
        index = cursor + 1
    return "".join(out)


def _source_reaches_path(src: str, target: str) -> bool:
    """Whether build-context source `src` can copy any file at or under `target`."""
    norm_src = posixpath.normpath(src).lstrip(PATH_SEP)
    norm_target = posixpath.normpath(target).lstrip(PATH_SEP)
    if not norm_src or norm_src == CURRENT_DIR:
        return True
    src_parts = norm_src.split(PATH_SEP)
    tgt_parts = norm_target.split(PATH_SEP)
    for tgt_part, src_part in zip(tgt_parts, src_parts):
        if src_part == GLOBSTAR_SEGMENT:
            return True
        if not fnmatch.fnmatchcase(tgt_part, _translate_go_glob_segment(src_part)):
            return False
    return True


def _runtime_template_items(profile_name: str) -> set[str]:
    """Derive the Hermes template item names the runtime actually scaffolds."""
    if profile_name == "cluster":
        text = CLUSTER_AGENT_PROFILE.read_text(encoding="utf-8")
        match = OVERLAY_ITEMS_RE.search(text)
        if match is None:
            raise AssertionError("OVERLAY_ITEMS not found in cluster_agent_profile.py")
        return set(QUOTED_ITEM_RE.findall(match.group(1)))
    if profile_name == "tse":
        text = ENTRYPOINT.read_text(encoding="utf-8")
        match = OPTIONAL_SYNC_ITEMS_RE.search(text)
        if match is None:
            raise AssertionError("OPTIONAL_SYNC_ITEMS not found in docker-entrypoint.sh")
        return set(match.group(1).split()) | {SKILLS_SUBDIR}
    raise AssertionError(f"unsupported specialist profile: {profile_name!r}")


class SpecialistTemplateCopyScopeTest(unittest.TestCase):
    """The platform-agent image copies only Hermes template items, not persona/.

    agents/cluster/persona/ and agents/tse/persona/ ship in their own
    persona-cluster and persona-tse images. Copying agents/cluster/ or
    agents/tse/ whole into /opt/{cluster,tse}-template bakes ~344 KB of unused
    files into platform-agent, lets persona-only edits bust the platform-agent
    layer cache and cluster boot stamp, and dumps persona/ onto a freshly
    scaffolded tse profile home.
    """

    def setUp(self):
        text = DOCKERFILE.read_text(encoding="utf-8")
        self.stage_copies: dict[str, list[tuple[list[str], str]]] = {}
        for stage in PLATFORM_CHAIN_STAGES:
            entries = [
                copy_sources_and_destination(argument)
                for keyword, argument in keyed_instructions(stage_body(text, stage))
                if keyword in BUILD_CONTEXT_COPY_KEYWORDS
            ]
            self.stage_copies[stage] = [
                (srcs, dst) for srcs, dst in entries if dst is not None
            ]
        self.assertTrue(
            self.stage_copies[PLATFORM_STAGE_NAME],
            "the platform stage has no build-context COPY/ADD",
        )

    def test_hermes_template_entries_match_disk_and_runtime_item_lists(self):
        platform_copies = self.stage_copies[PLATFORM_STAGE_NAME]
        for profile_name, source_dir, template_dir, _ in SPECIALIST_TEMPLATE_SPECS:
            copied_entries: set[str] = set()
            source_prefix = f"{source_dir}{PATH_SEP}"
            template_prefix = f"{template_dir}{PATH_SEP}"
            for sources, destination in platform_copies:
                norm_dest = posixpath.normpath(destination)
                for src in sources:
                    norm_src = posixpath.normpath(src)
                    if norm_dest == template_dir and norm_src.startswith(source_prefix):
                        rel = norm_src[len(source_prefix) :]
                        if PATH_SEP not in rel:
                            copied_entries.add(rel)
                    elif norm_dest.startswith(template_prefix):
                        dest_entry = norm_dest[len(template_prefix) :]
                        if (
                            PATH_SEP not in dest_entry
                            and norm_src == f"{source_prefix}{dest_entry}"
                        ):
                            copied_entries.add(dest_entry)
            with self.subTest(template=template_dir):
                expected_disk = _top_level_template_entries(source_dir)
                self.assertTrue(expected_disk, f"no entries found under {source_dir}")
                self.assertEqual(
                    copied_entries,
                    expected_disk,
                    f"{template_dir} COPY list drifted from non-{EXCLUDED_PERSONA_SUBDIR} "
                    f"entries in {source_dir}/",
                )
                self.assertEqual(
                    copied_entries,
                    _runtime_template_items(profile_name),
                    f"{template_dir} COPY list drifted from runtime scaffold items for "
                    f"{profile_name}",
                )

    def test_unused_persona_trees_are_not_copied_into_platform_image(self):
        for _, _, _, persona_dir in SPECIALIST_TEMPLATE_SPECS:
            with self.subTest(persona=persona_dir):
                for stage, copies in self.stage_copies.items():
                    for sources, destination in copies:
                        for src in sources:
                            self.assertFalse(
                                _source_reaches_path(src, persona_dir),
                                f"{stage} stage COPY/ADD of {src} into {destination} "
                                f"reaches unused {persona_dir}/",
                            )

    def test_source_reaches_path_catches_ancestors_prefixes_and_globs(self):
        target = "agents/cluster/persona"
        for reaching in (
            ".",
            "./",
            "agents",
            "agents/",
            "agents/cluster",
            "agents/cluster/",
            "agents/cluster/./",
            "agents/cluster/persona",
            "agents/cluster/persona/",
            "agents/cluster/persona/skills/",
            "agents/cluster/*",
            "agents/*/persona",
            "agents/cluster/per*/*",
            "agents/**/persona",
            "agents/cluster/[^x]ersona",
            "agents/cluster/[^]x]ersona",
            "agents/cluster/[^^]ersona",
            "agents/cluster/[!x]ersona",
        ):
            with self.subTest(reaching=reaching):
                self.assertTrue(_source_reaches_path(reaching, target))
        for disjoint in (
            "agents/cluster/SOUL.md",
            "agents/cluster/skills/",
            "agents/cluster/persona-other",
            "agents/cluster/[^p]ersona",
            "agents/cluster/[a^b]ersona",
            "agents/cluster/[^x",
            "agents/tse/persona",
            "agents/platform/skills/",
            "https://example.com/agents/cluster/persona.tar.gz",
        ):
            with self.subTest(disjoint=disjoint):
                self.assertFalse(_source_reaches_path(disjoint, target))

    def test_parse_copy_handles_json_form_and_rejects_malformed_json(self):
        cases = (
            (
                '["agents/cluster/persona", "/opt/cluster-template/persona"]',
                (["agents/cluster/persona"], "/opt/cluster-template/persona"),
            ),
            (
                '["agents/cluster/","/opt/cluster-template/"]',
                (["agents/cluster/"], "/opt/cluster-template/"),
            ),
            (
                '--chown=hermes:hermes ["agents/cluster/persona", "/opt/cluster-template/persona"]',
                (["agents/cluster/persona"], "/opt/cluster-template/persona"),
            ),
            (
                '--chmod=0644 --chown=hermes:hermes ["agents/cluster/SOUL.md","agents/cluster/config.yaml","/opt/cluster-template/"]',
                (
                    ["agents/cluster/SOUL.md", "agents/cluster/config.yaml"],
                    "/opt/cluster-template/",
                ),
            ),
        )
        for argument, expected in cases:
            with self.subTest(argument=argument):
                self.assertEqual(copy_sources_and_destination(argument), expected)

        self.assertEqual(
            copy_destination_and_mode(
                '--chmod=0644 ["agents/cluster/SOUL.md","/opt/hermes/hermes_cli/x.py"]'
            ),
            ("/opt/hermes/hermes_cli/x.py", "0644"),
        )
        self.assertEqual(
            copy_sources_and_destination('--from=builder ["/out/a", "/dst/a"]'),
            ([], None),
        )

        for malformed in (
            '["agents/cluster/persona", "/opt/cluster-template/persona"',
            '--chown=hermes:hermes ["only-one"]',
            "[]",
            '[123, "/opt/cluster-template/"]',
            '["agents/cluster/persona", "/opt/cluster-template/"] trailing',
        ):
            with self.subTest(malformed=malformed):
                with self.assertRaises(ValueError):
                    copy_sources_and_destination(malformed)
                with self.assertRaises(ValueError):
                    copy_destination_and_mode(malformed)


if __name__ == "__main__":
    unittest.main()
