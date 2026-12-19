"""The deploy job's connectivity check must survive a dropped port-forward.

`hack/ci-deploy.sh` verifies the Platform Agent with one real agent turn through
the A2A gateway's inject door (hack/ci-connectivity-ping.py, #10236), over a
port-forward tunnel (hack/gateway-port-forward.sh). On cold autoscaling pools that tunnel
drops mid-request ("error: lost connection to pod") while the gateway pod is
healthy, and a dead port-forward never comes back on its own — so the check
retries with a FRESH tunnel per attempt, bounds the turn with a deadline, and
only hard-fails after every attempt has spoken.

Like scripts/test_ci_eval_trap.py, this lifts the real section out of the real
file and runs it under bash with stubbed kubectl, the port-forward helper and
the ping, so it fails if the retry loop is removed, if the tunnel stops being
respawned per attempt, or if the ping loses its deadline. The helper stub
opens a real listening socket on the test's own port, so the section's TCP
probe is the production one; an `nc` on PATH that always fails proves the
probe doesn't lean on a tool the CI image lacks.
"""

import os
import pathlib
import re
import socket
import stat
import subprocess
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DEPLOY_SCRIPT = REPO_ROOT / "hack" / "ci-deploy.sh"
ENV_SCRIPT = REPO_ROOT / "hack" / "ci-env.sh"

SECTION_START = "# ─── 7. Agent API Connectivity Verification"
# The next section's header: 7b gates on the Pub/Sub platform adapter and has
# its own test (tests/test_ci_deploy_pubsub_relay_gate.py) and constants.
SECTION_END = "# ─── 7b. "
# The agent's default retry count on an API error (Hermes _api_max_retries),
# each retry preceded by a wait the backoff-floor patch can hold at up to 60s.
AGENT_RATE_LIMIT_RETRIES = 3

KUBECTL_STUB = """#!/usr/bin/env bash
echo "$@" >> "${STUB_LOG}/kubectl.args"
case "$1" in
  port-forward)
    echo "Forwarding from 127.0.0.1:8642 -> 8642"
    touch "${STUB_LOG}/pf-up"
    exec sleep 60
    ;;
  get)
    if [ "$2" = "pods" ]; then
      # The gateway's Running pod: "uid-1", or "uid-2" once the ping stub has
      # failed GATEWAY_REPLACED_AFTER times (unset: never replaced).
      n=$(cat "${STUB_LOG}/ping.count" 2>/dev/null || echo 0)
      if [ -n "${GATEWAY_REPLACED_AFTER:-}" ] && [ "$n" -ge "${GATEWAY_REPLACED_AFTER}" ]; then
        # The old pod can still be listed, Running with a deletionTimestamp,
        # through its grace period; it is not the gateway any more.
        [ -n "${OLD_POD_TERMINATING:-}" ] && echo "uid-1 2026-11-16T00:00:00Z"
        echo "uid-2"
      else
        echo "uid-1"
      fi
    else
      # `get secret ... -o jsonpath=...` -> base64("test-key"), the inject token
      echo "dGVzdC1rZXk="
    fi
    ;;
  rollout)
    exit "${ROLLOUT_EXIT:-0}"
    ;;
esac
exit "${KUBECTL_EXIT:-0}"
"""

# The port-forward helper: logs its call and holds like the real one until the
# section kills it. Brought up, it becomes a real listener on 127.0.0.1 at the
# local port it was given ($2) and only then prints kubectl's line, so the
# section's own TCP probe sees this attempt's tunnel and nothing earlier.
GPF_STUB = """#!/usr/bin/env bash
echo "$@" >> "${STUB_LOG}/gpf.args"
echo "namespace=${NAMESPACE:-} cr=${CR_NAME:-}" >> "${STUB_LOG}/gpf.env"
if [ -n "${GPF_IPV6_ONLY:-}" ]; then
  echo "Forwarding from [::1]:$2 -> $1"
  exec sleep 60
fi
if [ -n "${GPF_DIES:-}" ]; then
  echo "error: unable to listen on port $2: address already in use"
  exit 1
fi
if [ -n "${GPF_SILENT:-}" ]; then
  exec sleep 60
fi
exec python3 "${STUB_LOG}/listener.py" "$2" "$1"
"""
# A tunnel stand-in: binds 127.0.0.1:PORT, says so the way kubectl does, then
# accepts and drops connections until killed (or a minute passes, so a test
# that dies early leaves no listener behind).
LISTENER = """import socket, sys, time
port, remote = int(sys.argv[1]), sys.argv[2]
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", port))
s.listen(16)
s.settimeout(0.5)
print(f"Forwarding from 127.0.0.1:{port} -> {remote}", flush=True)
end = time.monotonic() + 60
while time.monotonic() < end:
    try:
        conn, _ = s.accept()
        conn.close()
    except socket.timeout:
        pass
"""
# The ping: logs its arguments and whether the token came by environment,
# then succeeds from attempt PING_SUCCEED_ON on, failing the way a dropped
# tunnel does before that.
PING_STUB = """import os, pathlib, sys
log = pathlib.Path(os.environ["STUB_LOG"])
with open(log / "ping.args", "a") as f:
    f.write(" ".join(sys.argv[1:]) + " token-env=" + ("yes" if os.environ.get("INJECT_TOKEN") == "test-key" else "no") + chr(10))
count = log / "ping.count"
n = int(count.read_text()) + 1 if count.exists() else 1
count.write_text(str(n))
if n >= int(os.environ.get("PING_SUCCEED_ON", "1")):
    print("output: task task-1 completed with a reply")
    sys.exit(0)
print("inject failed: connection refused", file=sys.stderr)
sys.exit(1)
"""

# The CI image has no `nc` (#10263): the job's apt step adds jq, procps and
# gettext-base only. An `nc` that logs its call and reports every port closed
# fails any section whose probe still runs it.
NC_STUB = """#!/usr/bin/env bash
echo "$@" >> "${STUB_LOG}/nc.args"
exit 1
"""
LOCAL_PORT_LINE = "readonly CONNECTIVITY_LOCAL_PORT=28099"


def no_nc_path(stubs: pathlib.Path) -> str:
    """A PATH with the stubs and every tool on this one except nc and its kin,
    linked into one directory, for a run on a host without netcat."""
    farm = stubs.parent / "path-without-nc"
    farm.mkdir()
    for directory in os.environ["PATH"].split(os.pathsep):
        if not directory or not os.path.isdir(directory):
            continue
        for entry in os.scandir(directory):
            name = entry.name
            if name in ("nc", "ncat", "netcat") or name.startswith(("nc.", "netcat.")):
                continue
            link = farm / name
            if not link.exists() and os.access(entry.path, os.X_OK):
                link.symlink_to(entry.path)
    return f"{stubs}{os.pathsep}{farm}"


def free_port() -> int:
    """A port nothing on 127.0.0.1 is listening on, for this run's tunnel."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def connectivity_section() -> str:
    """The connectivity-check section as written, lifted from the script."""
    src = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    match = re.search(
        rf"^{re.escape(SECTION_START)}.*?(?=^{re.escape(SECTION_END)})",
        src,
        re.S | re.M,
    )
    if match is None:  # pragma: no cover - a rename should say so loudly
        raise AssertionError(f"connectivity section not found in {DEPLOY_SCRIPT}")
    return match.group(0)


def dump_function() -> str:
    """dump_prow_artifacts_on_failure() as written, lifted from ci-env.sh."""
    src = ENV_SCRIPT.read_text(encoding="utf-8")
    match = re.search(
        r"^dump_prow_artifacts_on_failure\(\) \{\n.*?^\}$", src, re.S | re.M
    )
    if match is None:  # pragma: no cover
        raise AssertionError(f"dump_prow_artifacts_on_failure() not found in {ENV_SCRIPT}")
    return match.group(0)


def gateway_collector() -> str:
    """last_bytes(), collect_gateway_log(), collect_litellm_log(),
    collect_credential_proxy_evidence(), the keep_credential_proxy_event_lines()
    it calls, and their constants, lifted from ci-env.sh.

    The dumper calls all three collectors, and each bounds its log through
    last_bytes(), so the dump under test carries the real collectors and
    helper rather than stubs: their `|| true` guards are among the ones
    the survival test below is about. Every `*_LOG_*` and `CREDENTIAL_PROXY_*`
    readonly comes along, since `set -u` would end the script at the first
    unbound one.
    """
    src = ENV_SCRIPT.read_text(encoding="utf-8")
    constants = re.findall(r"^readonly (?:[A-Z_]*_LOG_[A-Z_]+|CREDENTIAL_PROXY_[A-Z_]+)=.*$", src, re.MULTILINE)
    functions = []
    for name in (
        "last_bytes",
        "collect_gateway_log",
        "collect_litellm_log",
        "keep_credential_proxy_event_lines",
        "collect_credential_proxy_evidence",
    ):
        match = re.search(rf"^{name}\(\) \{{\n.*?^\}}$", src, re.DOTALL | re.MULTILINE)
        if match is None or not constants:  # pragma: no cover
            raise AssertionError(f"{name}() not found in {ENV_SCRIPT}")
        functions.append(match.group(0))
    return "\n".join([*constants, *functions])


def gateway_replacement_helpers() -> str:
    """AGENT_DEPLOYMENT_NAME, GATEWAY_REPLACEMENT_WAIT_TIMEOUT, gateway_pod_uids()
    and await_gateway_replacement() as written, lifted from the script (#6040)."""
    src = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    parts = []
    for pattern in (
        r"^readonly AGENT_DEPLOYMENT_NAME=[^\n]*$",
        r"^readonly GATEWAY_REPLACEMENT_WAIT_TIMEOUT=[^\n]*$",
        r"^gateway_pod_uids\(\) \{\n.*?^\}$",
        r"^await_gateway_replacement\(\) \{\n.*?^\}$",
    ):
        match = re.search(pattern, src, re.S | re.M)
        if match is None:  # pragma: no cover
            raise AssertionError(f"{pattern} not found in {DEPLOY_SCRIPT}")
        parts.append(match.group(0))
    return "\n".join(parts)


def inject_door_names() -> str:
    """A2A_INJECT_NAME and A2A_INJECT_TOKEN_KEY as written, lifted from the script."""
    src = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    names = re.findall(r"^readonly A2A_INJECT_(?:NAME|TOKEN_KEY)=.*$", src, re.MULTILINE)
    if len(names) != 2:  # pragma: no cover
        raise AssertionError(f"expected A2A_INJECT_NAME and A2A_INJECT_TOKEN_KEY in {DEPLOY_SCRIPT}, found {names}")
    return "\n".join(names)


def tunnels(tmp: pathlib.Path) -> int:
    """How many port-forward tunnels the section opened."""
    path = tmp / "gpf.args"
    return len(path.read_text(encoding="utf-8").splitlines()) if path.exists() else 0


def write_stub(directory: pathlib.Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def gateway_retry_knobs() -> str:
    """The two `readonly EVAL_LITELLM_*` retry declarations the section's deadline reads, lifted from the script.

    Named exactly, not by prefix: the script declares other EVAL_LITELLM_* settings the section does not read."""
    src = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    knobs = re.findall(r"^readonly EVAL_LITELLM_(?:NUM_RETRIES|RETRY_AFTER_SECONDS)=.*$", src, re.MULTILINE)
    if len(knobs) != 2:  # pragma: no cover - a rename should say so loudly
        raise AssertionError(f"expected the two EVAL_LITELLM_* retry knobs in {DEPLOY_SCRIPT}, found {knobs}")
    return "\n".join(knobs)


def run_check(
    succeed_on: int,
    env_overrides: dict[str, str] | None = None,
    port: int | None = None,
    with_nc: bool = True,
) -> tuple[subprocess.CompletedProcess, pathlib.Path]:
    """Run the lifted section with the ping succeeding on attempt N.

    The section's fixed local port is swapped for `port` (a free one by
    default) so parallel runs don't share a listener."""
    port = free_port() if port is None else port
    section = connectivity_section()
    if section.count(LOCAL_PORT_LINE) != 1:  # pragma: no cover
        raise AssertionError(f"{LOCAL_PORT_LINE!r} not found once in the section")
    section = section.replace(LOCAL_PORT_LINE, f"readonly CONNECTIVITY_LOCAL_PORT={port}")
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="conncheck-"))
    stubs = tmp / "bin"
    stubs.mkdir()
    hack = tmp / "hack"
    hack.mkdir()
    write_stub(stubs, "kubectl", KUBECTL_STUB)
    if with_nc:
        write_stub(stubs, "nc", NC_STUB)
    (tmp / "listener.py").write_text(LISTENER, encoding="utf-8")
    write_stub(hack, "gateway-port-forward.sh", GPF_STUB)
    write_stub(hack, "ci-connectivity-ping.py", PING_STUB)
    script = "\n".join(
        [
            "set -euo pipefail",
            "NAMESPACE=test-ns",
            "PLATFORM_AGENT_CR_NAME=platform-agent",
            f"SCRIPT_DIR={hack}",
            inject_door_names(),
            "STEP_START=0",
            "dump_prow_artifacts_on_failure() { :; }",
            # The section's EXIT traps chain to the deploy's exit function and
            # stop its lease heartbeat (#3129); both are defined in section 2.
            "stop_deploy_heartbeat() { :; }",
            "deploy_exit() { dump_prow_artifacts_on_failure; }",
            gateway_retry_knobs(),
            gateway_replacement_helpers(),
            section,
            'echo "SECTION COMPLETED"',
        ]
    )
    env = dict(
        os.environ,
        PATH=f"{stubs}:{os.environ['PATH']}" if with_nc else no_nc_path(stubs),
        STUB_LOG=str(tmp),
        PING_SUCCEED_ON=str(succeed_on),
        **(env_overrides or {}),
    )
    result = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, check=False, env=env, timeout=300
    )
    return result, tmp


class ConnectivityRetryTest(unittest.TestCase):
    def test_a_dropped_first_attempt_is_retried_on_a_fresh_tunnel(self):
        """One empty response (the 08-31 signature) must not fail the deploy."""
        result, tmp = run_check(succeed_on=2)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("SECTION COMPLETED", result.stdout)
        self.assertIn("✓ The agent answered a turn through the inject door", result.stdout)
        # Exactly one failed attempt, logged as such, then a respawn.
        self.assertEqual(result.stdout.count("respawning tunnel"), 1)
        self.assertIn(
            "connectivity attempt 1/5 failed: unexpected response: inject failed: connection refused;"
            " respawning tunnel",
            result.stdout,
        )
        # The respawn is real: one port-forward per attempt, so two total.
        self.assertEqual(tunnels(tmp), 2)

    def test_one_gateway_replacement_is_waited_for_without_spending_an_attempt(self):
        """#6040: a ScaleDown replaced the single gateway mid-check. The check
        waits for the replacement's rollout once and keeps all its attempts."""
        result, tmp = run_check(succeed_on=999, env_overrides={"GATEWAY_REPLACED_AFTER": "1"})
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.count("the agent gateway pod was replaced during the API connectivity check"), 1)
        self.assertIn("connectivity attempt 1/5 failed: unexpected response: inject failed: connection refused; the replacement is up", result.stdout)
        kubectl_args = (tmp / "kubectl.args").read_text(encoding="utf-8")
        self.assertEqual(len([l for l in kubectl_args.splitlines() if l.startswith("rollout status deployment/platform-agent-gateway")]), 1)
        # The read is the gateway's Running pods, by the label the operator gives them.
        self.assertIn("get pods -n test-ns -l app=platform-agent-gateway --field-selector=status.phase=Running", kubectl_args)
        # The waited-for attempt is not spent: six tunnels for five attempts.
        self.assertEqual(tunnels(tmp), 6)
        self.assertIn("connectivity attempt 5/5 failed", result.stdout)

    def test_a_terminating_old_pod_beside_its_replacement_still_counts_as_replaced(self):
        result, tmp = run_check(succeed_on=2, env_overrides={"GATEWAY_REPLACED_AFTER": "1", "OLD_POD_TERMINATING": "1"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("the agent gateway pod was replaced during the API connectivity check", result.stdout)

    def test_a_replacement_that_never_rolls_out_spends_the_attempt(self):
        result, tmp = run_check(succeed_on=999, env_overrides={"GATEWAY_REPLACED_AFTER": "1", "ROLLOUT_EXIT": "1"})
        self.assertEqual(result.returncode, 1)
        self.assertEqual(tunnels(tmp), 5)

    def test_a_replacement_then_a_success_passes(self):
        result, _ = run_check(succeed_on=2, env_overrides={"GATEWAY_REPLACED_AFTER": "1"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("✓ The agent answered a turn through the inject door", result.stdout)

    def test_exhausted_attempts_hard_fail_with_the_tunnel_log_echoed(self):
        result, tmp = run_check(succeed_on=999)
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("SECTION COMPLETED", result.stdout)
        for attempt in range(1, 6):
            self.assertIn(f"connectivity attempt {attempt}/5 failed", result.stdout)
        self.assertIn(
            "ERROR: Platform Agent connectivity check (one turn through the inject door) failed after 5 attempts!",
            result.stdout,
        )
        # The port-forward log tail is echoed for diagnosis, one entry per attempt.
        self.assertIn("=== Debug: Port Forward Log (tail) ===", result.stdout)
        self.assertIn("--- port-forward attempt 5/5 ---", result.stdout)
        # Five fresh tunnels were attempted.
        self.assertEqual(tunnels(tmp), 5)

    def test_the_tunnel_targets_the_deploys_own_platform_agent(self):
        """The helper gets the deploy's namespace and PlatformAgent name, not its own default."""
        result, tmp = run_check(succeed_on=1)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((tmp / "gpf.env").read_text().splitlines(), ["namespace=test-ns cr=platform-agent"])

    def test_the_ping_carries_a_deadline_and_the_token_by_environment(self):
        """Without a deadline a half-dead tunnel hangs the job, not fails it;
        the inject token goes by environment, never on the command line."""
        port = free_port()
        _, tmp = run_check(succeed_on=1, port=port)
        ping_args = (tmp / "ping.args").read_text(encoding="utf-8")
        self.assertIn("--deadline", ping_args)
        self.assertIn("token-env=yes", ping_args)
        self.assertNotIn("test-key", ping_args.replace("token-env=yes", ""))
        self.assertIn(f"--base http://127.0.0.1:{port} ", ping_args)

    def test_the_deadline_outlasts_the_agents_and_the_gateways_rate_limit_waits(self):
        """The ping is one real agent turn. On a 429 that names no reset window
        the gateway holds each of the agent's calls for its own retries
        (EVAL_LITELLM_NUM_RETRIES + 1 pauses of EVAL_LITELLM_RETRY_AFTER_SECONDS,
        set in the same script: LiteLLM sleeps before each retry and once more
        after the last failed one) and the image holds each of the agent's
        three retries 30-60s (deploy/docker/patches/rate_limit_backoff_floor.py);
        a deadline inside that sum cut the turn off mid-retry and started
        another against the same closed quota."""
        _, tmp = run_check(succeed_on=1)
        ping_args = (tmp / "ping.args").read_text(encoding="utf-8")
        match = re.search(r"--deadline\s+(\d+)", ping_args)
        self.assertIsNotNone(match, ping_args)
        floor = {}
        exec(  # noqa: S102 - the module is this repository's own constants file
            (REPO_ROOT / "deploy" / "docker" / "patches" / "rate_limit_backoff_floor.py").read_text(encoding="utf-8"),
            floor,
        )
        script = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        gateway = {
            name: int(re.search(rf'readonly EVAL_LITELLM_{name}="\$\{{EVAL_LITELLM_{name}:-(\d+)\}}"', script).group(1))
            for name in ("NUM_RETRIES", "RETRY_AFTER_SECONDS")
        }
        self.assertGreater(int(match.group(1)), self._waits(gateway, floor), "the waits fit inside one turn at the defaults")

        # The knobs are env overrides; the deadline has to move with them.
        # A pair the deploy's stale-bound guard accepts: (1 + 1) x 25s = 50s of hold.
        overridden = {"NUM_RETRIES": 1, "RETRY_AFTER_SECONDS": 25}
        _, tmp = run_check(
            succeed_on=1,
            env_overrides={f"EVAL_LITELLM_{name}": str(value) for name, value in overridden.items()},
        )
        match = re.search(r"--deadline\s+(\d+)", (tmp / "ping.args").read_text(encoding="utf-8"))
        self.assertIsNotNone(match)
        self.assertGreater(int(match.group(1)), self._waits(overridden, floor), "the waits fit inside one turn under an override")

    @staticmethod
    def _waits(gateway: dict, floor: dict) -> float:
        agent_calls = AGENT_RATE_LIMIT_RETRIES + 1
        gateway_pauses_per_call = gateway["NUM_RETRIES"] + 1
        return (
            agent_calls * gateway_pauses_per_call * gateway["RETRY_AFTER_SECONDS"]
            + AGENT_RATE_LIMIT_RETRIES * floor["FLOOR_MAX_SECONDS"]
        )


    def test_every_tunnel_turn_gets_its_own_conversation(self):
        """A retry on the same conversation would be answered from the earlier
        submission and start no turn, the waited-out replacement's included."""
        _, tmp = run_check(succeed_on=3, env_overrides={"GATEWAY_REPLACED_AFTER": "1"})
        convs = re.findall(r"--conversation\s+(\S+)", (tmp / "ping.args").read_text(encoding="utf-8"))
        self.assertEqual(len(convs), 3, convs)
        self.assertEqual(len(set(convs)), 3, convs)

    def test_a_port_forward_that_dies_sends_no_turn(self):
        """A helper that exits (a busy port) leaves no tunnel: the check
        doesn't ping whatever else answers there, which would get the token."""
        result, tmp = run_check(succeed_on=1, env_overrides={"GPF_DIES": "1"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("connectivity attempt 1/5 failed: the inject door's port-forward did not come up", result.stdout)
        self.assertFalse((tmp / "ping.args").exists(), "the ping ran without a tunnel")


    def test_the_probe_needs_no_nc(self):
        """#10263: the CI image has no `nc`, so a probe through it never saw
        the tunnel and every attempt timed out with kubectl forwarding. With
        the tunnel up the check passes whether nc is missing or always fails,
        and never runs it."""
        result, tmp = run_check(succeed_on=1, with_nc=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("✓ The agent answered a turn through the inject door", result.stdout)
        self.assertEqual(tunnels(tmp), 1)

        result, tmp = run_check(succeed_on=1)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((tmp / "nc.args").exists(), "the section ran nc")

    def test_a_port_that_answers_before_the_tunnel_is_up_does_not_count(self):
        """Another listener on the local port answers the probe, but this
        attempt's helper hasn't said it is forwarding (or has died): that
        listener would get the token, so no turn goes."""
        with socket.socket() as foreign:
            foreign.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            foreign.bind(("127.0.0.1", 0))
            foreign.listen(16)
            port = foreign.getsockname()[1]
            for knob in ("GPF_SILENT", "GPF_DIES"):
                with self.subTest(knob):
                    result, tmp = run_check(
                        succeed_on=1,
                        port=port,
                        env_overrides={knob: "1", "CONNECTIVITY_PF_READY_SECONDS": "2"},
                    )
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("connectivity attempt 1/5 failed: the inject door's port-forward did not come up", result.stdout)
                    self.assertFalse((tmp / "ping.args").exists(), "the ping went to a listener that isn't the tunnel")
                    self.assertEqual(tunnels(tmp), 5)

    def test_a_helper_that_dies_ends_the_wait(self):
        """A dead helper won't come up: the attempt ends at once rather than
        sitting out the whole wait."""
        result, _ = run_check(succeed_on=1, env_overrides={"GPF_DIES": "1", "CONNECTIVITY_PF_READY_SECONDS": "60"})
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.count("the inject door's port-forward did not come up"), 5)

    def test_a_tunnel_not_on_127_0_0_1_sends_no_turn(self):
        """The token goes only to this attempt's forward on 127.0.0.1: a helper
        that forwards elsewhere ([::1] only, say) is not up."""
        result, tmp = run_check(succeed_on=1, env_overrides={"GPF_IPV6_ONLY": "1", "CONNECTIVITY_PF_READY_SECONDS": "1"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("the inject door's port-forward did not come up", result.stdout)
        self.assertFalse((tmp / "ping.args").exists(), "the ping ran without a 127.0.0.1 tunnel")

class FailureDumpArtifactsTest(unittest.TestCase):
    """The evidence the 08-31 investigation lacked must be in the failure dump."""

    def run_dump(self, kubectl_exit: int) -> tuple[subprocess.CompletedProcess, pathlib.Path]:
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="conndump-"))
        stubs = tmp / "bin"
        stubs.mkdir()
        write_stub(stubs, "kubectl", KUBECTL_STUB)
        write_stub(stubs, "gcloud", "#!/usr/bin/env bash\nexit ${KUBECTL_EXIT:-0}\n")
        script = "\n".join(
            [
                "set -euo pipefail",
                "collect_bench_results() { :; }",
                "collect_agent_pod_diagnostics() { :; }",
                gateway_collector(),
                dump_function(),
                "false || dump_prow_artifacts_on_failure",
                'echo "SURVIVED"',
            ]
        )
        env = dict(
            os.environ,
            PATH=f"{stubs}:{os.environ['PATH']}",
            STUB_LOG=str(tmp),
            KUBECTL_EXIT=str(kubectl_exit),
            ARTIFACTS=str(tmp / "artifacts"),
            PROJECT_ID="test-project",
            TARGET_NAMESPACE="test-ns",
        )
        result = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, check=False, env=env
        )
        return result, tmp

    def test_the_envoy_sidecar_and_kube_system_events_are_captured(self):
        result, tmp = self.run_dump(kubectl_exit=0)
        self.assertIn("SURVIVED", result.stdout)
        self.assertNotIn("command not found", result.stderr)
        for name in (
            "platform-agent-gateway.log",
            "litellm.log",
            "envoy-credential-proxy.log",
        ):
            self.assertTrue((tmp / "artifacts" / name).is_file(), name)
        kubectl_args = (tmp / "kubectl.args").read_text(encoding="utf-8")
        self.assertIn("-c envoy-credential-proxy", kubectl_args)
        self.assertRegex(
            kubectl_args, r"get events -n kube-system --sort-by=\.lastTimestamp"
        )

    def test_the_new_captures_cannot_fail_the_dump(self):
        """Every command in the dumper is || true guarded; so are the new two."""
        result, _ = self.run_dump(kubectl_exit=1)
        self.assertIn("SURVIVED", result.stdout)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
