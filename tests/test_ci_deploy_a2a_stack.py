"""The smoke pipeline deploys the A2A stack on every run.

`hack/ci-deploy.sh` has one path: section 4 names the seven A2A images (the
pull request's own builds, or the candidate's published ones on the
release-candidate path) and fills the operator.extraEnv values the release
expands (the five image overrides, the inject door's flag, and two settings of
the bridge the operator renders: its image and its concurrency; its executor is
left to the bridge's default, api, which the start-line wait requires; and the
card stop), the Cloud Build's `a2a` and `a2a-bridge` steps run with `docker`
stubbed build and push those seven in order with the bridge FROM this build's
platform image, and the concurrency guard runs against the values it refuses
and admits. EVAL_MODE_NEXT, the flag that once chose this path, is read
nowhere: the build section runs the same with it unset and in every spelling,
so a Prow job that still exports it is ignored.

The names the script hands the operator, or reads back from what it renders,
are copied from the operator's Go source, the bridge's, and the eval script,
and pinned against them here: a rename there would otherwise make the
override a silent no-op and the run fail 600 s later on an ImagePullBackOff, a
bridge at the wrong concurrency or executor, or a token read from a Secret that
no longer exists, attributed to the wrong thing.

The gate order in step 6b is pinned as text. The order is the dependency
order the block's comment states (NATS, callout, provisioning Job, agent, the
inject door, the bridge's log line), and two workloads are deliberately absent
from it: the A2A gateway, reported and not gated, and the shell StatefulSet,
which step 6 gated.

The TASKS budget (gke-labs/kube-agents#2077, #2592). The operator sizes the
TASKS stream's consumer budget from the CR's maxSessions and from the bridge
workers the pod runs, creates the stream at the larger of that budget and a
floor of 64, never edits a stream that exists, and refuses a later render
whose budget the live stream cannot hold. The operator budgets the bridge from
the first render, with the concurrency step 5 sets on it, and puts it in
the agent pod from the first render (#5962), so the one provision Job already counts the
bridge's workers. Step 5's install carries a maxSessions sized so that
budget fits the floor, computed from four constants copied from the
operator's and pinned against them (the Go side's
TestCiDeploySizesMaxSessionsToTheTasksFloor pins the same four against the
functions that derive them). The provision wait's re-render form and the
Degraded gate that read the CR after the old sidecar patch's re-run are no
longer called by step 6b; their function-level tests stay, against the code
that ships.
"""

import json
import pathlib
import tempfile
import re
import shlex
import subprocess
import textwrap
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CI_DEPLOY = _REPO_ROOT / "hack" / "ci-deploy.sh"
_CI_EVAL = _REPO_ROOT / "hack" / "ci-eval-pr.sh"
_CLOUDBUILD = _REPO_ROOT / "deploy" / "docker" / "cloudbuild-ci.yaml"
_BRIDGE_DOCKERFILE = _REPO_ROOT / "a2a" / "Dockerfile.hermes-bridge"
_INVENTORY_CHECK = _REPO_ROOT / "hack" / "check-image-inventory.sh"
_CONTROLLER = _REPO_ROOT / "k8s-operator" / "internal" / "controller"
_A2A_MANIFESTS = _CONTROLLER / "platformagent_a2a_manifests.go"
_A2A_CALLOUT = _CONTROLLER / "platformagent_a2a_callout.go"
_A2A_VERIFIER = _CONTROLLER / "platformagent_a2a_verifier.go"
_A2A_MCP = _CONTROLLER / "platformagent_a2a_mcp.go"
_A2A_BRIDGE = _CONTROLLER / "platformagent_a2a_bridge.go"
_A2A_GATEWAY_LEASE = _CONTROLLER / "platformagent_a2a_gateway_lease.go"
_A2A_DISPATCHER = _CONTROLLER / "platformagent_a2a_dispatcher.go"
_A2A_TEAMS_INBOUND = _CONTROLLER / "platformagent_teams_inbound.go"
_AGENT_MANIFESTS = _CONTROLLER / "platformagent_manifests.go"
_API_TYPES = _REPO_ROOT / "k8s-operator" / "api" / "v1alpha1" / "common_types.go"
_API_SECRET_NAMES = _REPO_ROOT / "k8s-operator" / "api" / "v1alpha1" / "operator_secret_names.go"
_BRIDGE_MAIN = _REPO_ROOT / "a2a" / "cmd" / "hermes-bridge" / "main.go"
_BRIDGE_GO = _REPO_ROOT / "a2a" / "hermes-bridge" / "bridge.go"
_BRIDGE_API_GO = _REPO_ROOT / "a2a" / "hermes-bridge" / "api.go"
_OPERATOR_TEMPLATE = _REPO_ROOT / "charts" / "kube-agents" / "templates" / "operator-deployment.yaml"

_AR_REPO = "us-central1-docker.pkg.dev/kube-agents-evals/kube-agents"
_TAG = "pr-1686-abc1234"
_A2A_SUBSTITUTIONS = (
    "_A2A_GATEWAY_URI",
    "_A2A_CALLOUT_URI",
    "_A2A_WORKER_URI",
    "_A2A_VERIFIER_URI",
    "_A2A_TOOLS_URI",
    "_A2A_BRIDGE_URI",
    "_A2A_DISPATCHER_URI",
    "_A2A_TEAMS_INBOUND_URI",
    "_PERSONA_CLUSTER_URI",
    "_PERSONA_TSE_URI",
    "_PERSONA_FLEET_AUDIT_URI",
    "_PERSONA_FLEET_AUDIT_PROJECT_URI",
    "_PERSONA_HELPERS_URI",
    "_PERSONA_HELPERS_CLUSTER_URI",
    "_PERSONA_PROJECT_PLANNER_URI",
)
_A2A_IMAGES = ("a2a-gateway", "a2a-authcallout", "a2a-worker", "a2a-verifier", "a2a-tools", "hermes-bridge", "a2a-dispatcher", "a2a-teams-inbound", "persona-cluster", "persona-tse", "persona-fleet-audit", "persona-fleet-audit-project", "persona-helpers", "persona-helpers-cluster", "persona-project-planner")
_A2A_DOCKERFILE_SUFFIXES = ("gateway", "authcallout", "worker", "verifier", "tools", "dispatcher", "teams-inbound")
_PLATFORM_URI = f"{_AR_REPO}/platform-agent:{_TAG}"
# The retired flag, in the spellings a job environment could still carry.
_FLAG_SPELLINGS = (None, "", "0", "1", "true", "yes")
_RC_REGISTRY_PREFIX = "ghcr.io/gke-labs/kube-agents"
_RC_COMMIT_SHA = "b4ee5f3eb9c2aceb7f03460d2e573278ab9483fe"

_BUILD_SECTION = (r"^# ─── 4\. Build Container Images.*?", r"^# ─── 5\. Chart Deployment")
_MODE_SECTION = (r"^# ─── 6b\. Gate the A2A stack.*?", r"^# ─── 7\. Agent API Connectivity")
def text(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8")


def lifted(start: str, stop: str) -> str:
    match = re.search(rf"{start}(?={stop})", text(_CI_DEPLOY), re.DOTALL | re.MULTILINE)
    if match is None:  # pragma: no cover - a re-banner should say so loudly
        raise AssertionError(f"no section matching {start!r} in {_CI_DEPLOY}")
    return match.group(0)


def constants() -> dict[str, str]:
    """The script's readonly block, name to literal value (unexpanded)."""
    found = {}
    for line in text(_CI_DEPLOY).splitlines():
        match = re.match(r"readonly ([A-Z0-9_]+)=(.*)$", line)
        if match:
            value = match.group(2)
            # One matching pair of outer quotes, not every quote character: two
            # of the constants are JSON fragments whose quotes are the value.
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            found[match.group(1)] = value
    return found


def constants_block() -> str:
    return "\n".join(line for line in text(_CI_DEPLOY).splitlines() if line.startswith("readonly "))


def go_constant(path: pathlib.Path, name: str) -> str:
    match = re.search(rf"^\s*{name}\s*=\s*\"([^\"]+)\"", text(path), re.MULTILINE)
    if match is None:
        raise AssertionError(f"{name} not found in {path}")
    return match.group(1)


def go_int_constant(path: pathlib.Path, name: str) -> int:
    match = re.search(rf"^\s*{name}\s*=\s*(\d+)\b", text(path), re.MULTILINE)
    if match is None:
        raise AssertionError(f"{name} not found in {path}")
    return int(match.group(1))


# The variables a lifted section reads from the job environment, the retired
# flags included. Unset first, so "not exported by the test" means unset rather
# than whatever the shell running the tests happens to export.
_AMBIENT_ENV = ("EVAL_MODE_NEXT", "EVAL_ROLLBACK_LANE", "EVAL_TASK_PARALLELISM", "EVAL_FRONT_DOOR", "EVAL_FRONT_DOOR_SESSIONS", "RC_COMMIT_SHA", "PULL_NUMBER", "JOB_NAME")


def run_bash(script: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", f"set -euo pipefail\nunset {' '.join(_AMBIENT_ENV)}\n{script}"],
        capture_output=True,
        text=True,
        check=False,
    )


def lifted_block(start: str, stop: str, what: str) -> str:
    """The text from the first line containing `start` through the first line
    containing `stop` after it, both included."""
    lines = text(_CI_DEPLOY).splitlines()
    for index, line in enumerate(lines):
        if start in line:
            for end in range(index, len(lines)):
                if stop in lines[end]:
                    return "\n".join(lines[index : end + 1])
            break
    raise AssertionError(f"{what} not found in {_CI_DEPLOY}")


def shell_function(name: str) -> str:
    """A function of the script, from its `name() {` line to the `}` that
    closes it in column 0."""
    lines = text(_CI_DEPLOY).splitlines()
    for index, line in enumerate(lines):
        if line == f"{name}() {{":
            for end in range(index, len(lines)):
                if lines[end] == "}":
                    return "\n".join(lines[index : end + 1])
            break
    raise AssertionError(f"{name}() not found in {_CI_DEPLOY} in the shape this test lifts")


def lifted_to_line(start: str, stop: str, what: str) -> str:
    """The text from the first line containing `start` through the first line
    equal to `stop` after it, both included."""
    lines = text(_CI_DEPLOY).splitlines()
    for index, line in enumerate(lines):
        if start in line:
            for end in range(index, len(lines)):
                if lines[end] == stop:
                    return "\n".join(lines[index : end + 1])
            break
    raise AssertionError(f"{what} not found in {_CI_DEPLOY}")


def max_sessions_derivation() -> str:
    """Section 2b's sizing of MODE_NEXT_MAX_SESSIONS: the arithmetic and the
    clamp under it."""
    return lifted_to_line("MODE_NEXT_MAX_SESSIONS=$((", "fi", "the maxSessions derivation")


def flag_line(mode_next: str | None) -> str:
    return "" if mode_next is None else f'export EVAL_MODE_NEXT="{mode_next}"'


# The concurrency section 2b admitted, which section 4 hands the operator.
_BRIDGE_CONCURRENCY = "6"


def run_build_section(mode_next: str | None, *extra: str) -> subprocess.CompletedProcess:
    """Run section 4 with `gcloud` stubbed to print its argv on stderr, then
    print the operator.extraEnv values it left for the release.
    MODE_NEXT_BRIDGE_CONCURRENCY is set as section 2b leaves it under the
    flag. The stub answers `builds submit` with an id and a log URL on stdout,
    as --format=value(id,logUrl) does, and `builds describe` with SUCCESS, so
    the section's poll (#3129) ends on its first turn; the real `timeout`
    cannot exec a shell function, so it is shimmed to run its command."""
    return run_bash(
        "\n".join(
            [
                f'export AR_REPO="{_AR_REPO}"',
                f'MODE_NEXT_BRIDGE_CONCURRENCY="{_BRIDGE_CONCURRENCY}"',
                f'export TAG="{_TAG}"',
                'export PROJECT_ID="kube-agents-evals"',
                'export HERMES_AGENT_TAG="v0"',
                "BUILD_WORKER_ARGS=(--machine-type=e2-highcpu-8)",
                "A2A_OPERATOR_ENV_ARGS=()",
                'gcloud() { printf "%s\\n" "$@" >&2; case "$1 $2" in "builds submit") printf "b-1\\tu\\n" ;; "builds describe") echo SUCCESS ;; esac; }',
                'timeout() { shift 2; "$@"; }',
                flag_line(mode_next),
                *extra,
                constants_block(),
                lifted(*_BUILD_SECTION),
                'for arg in ${A2A_OPERATOR_ENV_ARGS[@]+"${A2A_OPERATOR_ENV_ARGS[@]}"}; do echo "HELM=${arg}"; done',
            ]
        )
    )


def substitutions(result: subprocess.CompletedProcess) -> str:
    for line in result.stderr.splitlines():
        if line.startswith("--substitutions="):
            return line.partition("=")[2]
    raise AssertionError(f"no --substitutions in:\n{result.stdout}\n{result.stderr}")


def helm_args(result: subprocess.CompletedProcess) -> list[str]:
    return [line.partition("=")[2] for line in result.stdout.splitlines() if line.startswith("HELM=")]


_CLOUDBUILD_SUBS = yaml.safe_load(text(_CLOUDBUILD))["substitutions"]
_DOCKER_HUB_MIRROR = _CLOUDBUILD_SUBS["_DOCKER_HUB_MIRROR"]
_KUBE_AGENTS_VERSION = _CLOUDBUILD_SUBS["_KUBE_AGENTS_VERSION"]


def build_step(step_id: str) -> dict:
    steps = yaml.safe_load(text(_CLOUDBUILD))["steps"]
    for step in steps:
        if step.get("id") == step_id:
            return step
    raise AssertionError(f"cloudbuild-ci.yaml has no step with id {step_id}")


def run_build_step(step_id: str, subs: dict[str, str], docker_stub: str) -> subprocess.CompletedProcess:
    """Run a step's script as Cloud Build would: `$$` collapsed to `$` and
    each `$_NAME` replaced by its substitution, with `docker` stubbed."""
    script = build_step(step_id)["args"][1].replace("$$", "$")
    # Declared defaults fill unset substitutions as Cloud Build does (#7033).
    subs = {
        "_DOCKER_HUB_MIRROR": _DOCKER_HUB_MIRROR,
        "_KUBE_AGENTS_VERSION": _KUBE_AGENTS_VERSION,
        **subs,
    }
    for name, value in subs.items():
        script = script.replace(f"${name}", value)
    return run_bash(f"{docker_stub}\n{script}")


def next_stack_substitutions() -> dict[str, str]:
    subs = {name: f"{_AR_REPO}/{image}:{_TAG}" for name, image in zip(_A2A_SUBSTITUTIONS, _A2A_IMAGES, strict=True)}
    subs["_PLATFORM_URI"] = _PLATFORM_URI
    return subs


class TheRetiredFlagIsInertTest(unittest.TestCase):
    def test_the_build_names_the_a2a_images_whatever_the_flag_says(self) -> None:
        unset = run_build_section(None)
        self.assertEqual(unset.returncode, 0, unset.stderr)
        for value in _FLAG_SPELLINGS:
            with self.subTest(EVAL_MODE_NEXT=value):
                result = run_build_section(value)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(substitutions(result), substitutions(unset))
                self.assertEqual(helm_args(result), helm_args(unset))
                for name, image in zip(_A2A_SUBSTITUTIONS, _A2A_IMAGES, strict=True):
                    self.assertIn(f"{name}={_AR_REPO}/{image}:{_TAG}", substitutions(result))

    def test_the_retired_flags_are_read_nowhere(self) -> None:
        """EVAL_MODE_NEXT once chose the A2A stack and EVAL_ROLLBACK_LANE the
        lane that rolled it back; neither is read on a line that is not a
        comment, and nothing names the allow-list of jobs the flag was admitted on."""
        script = text(_CI_DEPLOY)
        self.assertEqual(re.findall(r"^[^#\n]*\$\{?(EVAL_MODE_NEXT|EVAL_ROLLBACK_LANE)\b", script, re.MULTILINE), [])
        self.assertNotIn("EVAL_ROLLBACK_LANE", script)
        self.assertNotIn("EVAL_MODE_NEXT_JOB_NAMES", script)
        self.assertNotIn("platformAgent.mode", script)
        self.assertNotIn("spec.mode", "".join(line for line in script.splitlines() if not line.lstrip().startswith("#")))

    def test_the_cloud_build_images_list_is_still_the_four(self) -> None:
        """The a2a step pushes from inside itself because `images:` cannot be
        conditional; the list must not have grown to include them."""
        config = yaml.safe_load(text(_CLOUDBUILD))
        self.assertEqual(config["images"], ["$_PLATFORM_URI", "$_PROXY_URI", "$_SANDBOX_URI", "$_OPERATOR_URI", "$_KUBE_PROXY_URI"])
        for name in _A2A_SUBSTITUTIONS:
            self.assertEqual(config["substitutions"][name], "")

    def test_the_next_stack_steps_are_no_ops_with_their_substitutions_empty(self) -> None:
        for step_id in ("a2a", "a2a-bridge"):
            with self.subTest(step=step_id):
                result = run_build_step(
                    step_id,
                    {name: "" for name in (*_A2A_SUBSTITUTIONS, "_PLATFORM_URI")},
                    'docker() { echo "docker must not run with the substitutions empty: $*" >&2; exit 99; }',
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(result.stdout.splitlines()), 1, result.stdout)

class A2AStackTest(unittest.TestCase):
    def test_the_build_names_the_five_next_stack_images(self) -> None:
        result = run_build_section(None)
        self.assertEqual(result.returncode, 0, result.stderr)
        subs = substitutions(result)
        for name, image in zip(_A2A_SUBSTITUTIONS, _A2A_IMAGES, strict=True):
            self.assertIn(f"{name}={_AR_REPO}/{image}:{_TAG}", subs)

    def test_the_release_gets_the_overrides_the_inject_flag_and_the_bridge_settings_as_operator_extra_env(self) -> None:
        result = run_build_section(None)
        self.assertEqual(result.returncode, 0, result.stderr)
        args = helm_args(result)
        env_vars = (
            go_constant(_A2A_MANIFESTS, "a2aGatewayImageEnvVar"),
            go_constant(_A2A_CALLOUT, "a2aCalloutImageEnvVar"),
            go_constant(_A2A_MANIFESTS, "a2aWorkerImageEnvVar"),
            # The verifier sits on the request path: an eval install that does
            # not override it leaves the Deployment on a private dev registry
            # it cannot pull, and every executor refuses every task.
            go_constant(_A2A_VERIFIER, "a2aVerifierImageEnvVar"),
            # The tools image the MCP server and the curator run from.
            go_constant(_A2A_MCP, "a2aToolsImageEnvVar"),
        )
        expected = []
        for index, (env_var, image) in enumerate(zip(env_vars, _A2A_IMAGES[:5], strict=True)):
            expected += [
                "--set-string",
                f"operator.extraEnv[{index}].name={env_var}",
                "--set-string",
                f"operator.extraEnv[{index}].value={_AR_REPO}/{image}:{_TAG}",
            ]
        # The inject door is armed the same way; that the operator opens it only
        # on the exact word "true" is the conformance suite's pin (test_A_authority).
        inject_env_var = go_constant(_A2A_MANIFESTS, "a2aInjectBackendEnvVar")
        expected += [
            "--set-string",
            f"operator.extraEnv[5].name={inject_env_var}",
            "--set-string",
            "operator.extraEnv[5].value=true",
        ]
        # The bridge the operator renders under next (#2592): its image (this
        # build's) and the concurrency section 2b admitted, each under the name
        # the operator reads it by. No executor setting: the lane runs the
        # bridge's shipped default, api, as a customer install does.
        expected += [
            "--set-string",
            f"operator.extraEnv[6].name={go_constant(_A2A_BRIDGE, 'a2aBridgeImageEnvVar')}",
            "--set-string",
            f"operator.extraEnv[6].value={_AR_REPO}/hermes-bridge:{_TAG}",
            "--set-string",
            f"operator.extraEnv[7].name={go_constant(_A2A_BRIDGE, 'a2aBridgeConcurrencyOperatorEnvVar')}",
            "--set-string",
            f"operator.extraEnv[7].value={_BRIDGE_CONCURRENCY}",
        ]
        # The card stop, armed on the lane so chat-stop-halts-delegated-remediation
        # grades it, under the name the operator reads it by.
        expected += [
            "--set-string",
            f"operator.extraEnv[8].name={go_constant(_A2A_MANIFESTS, 'a2aCardStopEnvVar')}",
            "--set-string",
            "operator.extraEnv[8].value=true",
        ]
        # The gateway's election, off for installs and on for the lane, under
        # the name the operator reads it by, which opens it only on "true".
        expected += [
            "--set-string",
            f"operator.extraEnv[9].name={go_constant(_A2A_GATEWAY_LEASE, 'a2aGatewayElectionEnvVar')}",
            "--set-string",
            "operator.extraEnv[9].value=true",
        ]
        # The AgentProfile dispatcher runs by default, so the lane runs it,
        # at this build's image, under the name the operator reads.
        expected += [
            "--set-string",
            f"operator.extraEnv[10].name={go_constant(_A2A_DISPATCHER, 'a2aDispatcherImageEnvVar')}",
            "--set-string",
            f"operator.extraEnv[10].value={_AR_REPO}/a2a-dispatcher:{_TAG}",
        ]
        # The cluster and tse profiles' images, at this build: their personas
        # and worker. Unset, the chart would take ghcr at the CI tag.
        for key, image in (
            ("profiles.cluster.persona", "persona-cluster"),
            ("profiles.cluster.harness", "a2a-worker"),
            ("profiles.tse.persona", "persona-tse"),
            ("profiles.tse.harness", "a2a-worker"),
            ("profiles.fleetAudit.persona", "persona-fleet-audit"),
            ("profiles.fleetAudit.harness", "a2a-worker"),
            ("profiles.fleetAuditProject.persona", "persona-fleet-audit-project"),
            ("profiles.fleetAuditProject.harness", "a2a-worker"),
            ("profiles.helpers.persona", "persona-helpers"),
            ("profiles.helpers.harness", "a2a-worker"),
            ("profiles.helpersCluster.persona", "persona-helpers-cluster"),
            ("profiles.helpersCluster.harness", "a2a-worker"),
            ("profiles.projectPlanner.persona", "persona-project-planner"),
            ("profiles.projectPlanner.harness", "a2a-worker"),
        ):
            expected += [
                "--set-string",
                f"{key}.image.repository={_AR_REPO}/{image}",
                "--set-string",
                f"{key}.image.tag={_TAG}",
            ]
        # The A2A door, for the card-wait stopped ask (#5407), under the name
        # the operator reads it by.
        expected += [
            "--set-string",
            f"operator.extraEnv[11].name={go_constant(_A2A_MANIFESTS, 'a2aAgentDoorEnvVar')}",
            "--set-string",
            "operator.extraEnv[11].value=true",
        ]
        # The bus's debug logging (#5708), under the name the operator reads,
        # which turns it on only for "true".
        expected += [
            "--set-string",
            f"operator.extraEnv[12].name={go_constant(_A2A_MANIFESTS, 'a2aNATSDebugEnvVar')}",
            "--set-string",
            "operator.extraEnv[12].value=true",
        ]
        # The Teams inbound receiver's image, at this build, under the name
        # the operator reads it by; the receiver runs only when a CR enables
        # it, so the override costs nothing on a lane that does not (#1034).
        expected += [
            "--set-string",
            f"operator.extraEnv[13].name={go_constant(_A2A_TEAMS_INBOUND, 'a2aTeamsInboundImageEnvVar')}",
            "--set-string",
            f"operator.extraEnv[13].value={_AR_REPO}/a2a-teams-inbound:{_TAG}",
        ]
        self.assertEqual(args, expected)
        # Nothing names the executor setting, under any index: set to anything,
        # the operator renders BRIDGE_EXECUTOR and the lane stops measuring the
        # default a customer runs.
        executor_setting = go_constant(_A2A_BRIDGE, "a2aBridgeExecutorOperatorEnvVar")
        self.assertFalse([a for a in args if executor_setting in a], args)
        # The chart renders the value the array names, last in the container's env.
        self.assertIn(".Values.operator.extraEnv", text(_OPERATOR_TEMPLATE))
        # And the release expands the array.
        release = re.search(r"helm upgrade --install.*?--wait --timeout", text(_CI_DEPLOY), re.DOTALL)
        self.assertIsNotNone(release)
        self.assertIn('${A2A_OPERATOR_ENV_ARGS[@]+"${A2A_OPERATOR_ENV_ARGS[@]}"}', release.group(0))

    def test_the_names_the_script_relies_on_match_the_operator_source(self) -> None:
        consts = constants()
        component_label = go_constant(_A2A_MANIFESTS, "a2aComponentLabel")
        provision = go_constant(_A2A_MANIFESTS, "a2aProvisionComponent")
        self.assertEqual(consts["A2A_PROVISION_JOB_SELECTOR"], f"{component_label}={provision}")
        self.assertEqual(
            consts["A2A_PART_OF_SELECTOR"],
            f"app.kubernetes.io/part-of={go_constant(_A2A_MANIFESTS, 'a2aPartOf')}",
        )
        nats_suffix = go_constant(_API_TYPES, "a2aNATSNameSuffix")
        callout_suffix = go_constant(_API_TYPES, "a2aCalloutNameSuffix")
        self.assertEqual(consts["A2A_NATS_POD_SELECTOR"], "app=${PLATFORM_AGENT_CR_NAME}" + nats_suffix)
        manifests = text(_A2A_MANIFESTS)
        self.assertRegex(manifests, r'func a2aGatewayName\(.*\) string\s*{\s*return agent\.Name \+ "-a2a-gateway"')
        # The operator builds the name of the inject door's objects from the one
        # list of its Secret name forms in the API package.
        self.assertRegex(
            manifests,
            r"func a2aInjectName\(.*\) string\s*{\s*return agentv1alpha1\.A2AInjectName\(agent\.Name\)",
        )
        self.assertRegex(
            text(_API_SECRET_NAMES),
            r"func A2AInjectName\(agentName string\) string\s*{\s*return agentName \+ a2aInjectNameSuffix",
        )
        self.assertEqual(go_constant(_API_SECRET_NAMES, "a2aInjectNameSuffix"), "-a2a-inject")
        self.assertEqual(consts["A2A_INJECT_NAME"], "${PLATFORM_AGENT_CR_NAME}-a2a-inject")
        self.assertEqual(consts["A2A_INJECT_TOKEN_KEY"], go_constant(_A2A_MANIFESTS, "a2aInjectTokenKey"))
        # The rendered bridge: the container the log gate reads, the image name
        # step 4 pushes under, the two operator settings step 5 sets and the one
        # the failure diagnosis names, each the operator's own spelling and each
        # read from the operator's own environment rather than the CR's.
        self.assertEqual(consts["BRIDGE_SIDECAR_NAME"], go_constant(_A2A_BRIDGE, "a2aBridgeContainerName"))
        self.assertEqual(consts["A2A_BRIDGE_IMAGE_NAME"], go_constant(_A2A_BRIDGE, "a2aBridgeImageName"))
        bridge_go = text(_A2A_BRIDGE)
        for const, go_name in (
            ("A2A_BRIDGE_IMAGE_ENV_VAR", "a2aBridgeImageEnvVar"),
            ("A2A_BRIDGE_CONCURRENCY_ENV_VAR", "a2aBridgeConcurrencyOperatorEnvVar"),
            ("A2A_BRIDGE_EXECUTOR_OPERATOR_ENV_VAR", "a2aBridgeExecutorOperatorEnvVar"),
        ):
            with self.subTest(const=const):
                self.assertEqual(consts[const], go_constant(_A2A_BRIDGE, go_name))
                self.assertIn(f"os.Getenv({go_name})", bridge_go)
        block = lifted(*_MODE_SECTION)
        self.assertIn('-a2a-callout"', block)
        self.assertEqual(callout_suffix, "-a2a-callout")
        self.assertIn('-a2a-gateway"', block)
        # In the NATS StatefulSet's builder, not just somewhere in the file.
        nats_builder = manifests[manifests.index("func buildA2ANATSStatefulSet(") :]
        nats_builder = nats_builder[: nats_builder.index("\n}\n")]
        self.assertRegex(nats_builder, r'podLabels := map\[string\]string{"app": name}')
        self.assertIn("name := a2aNATSName(agent)", nats_builder)
        managed_env_key = go_constant(_AGENT_MANIFESTS, "managedEnvKey")
        self.assertIn(f"jsonpath='{{.data.{managed_env_key.replace('.', chr(92) + '.')}}}'", block)

    def test_the_bridge_env_and_log_line_match_the_bridge_source(self) -> None:
        consts = constants()
        main_go = text(_BRIDGE_MAIN)
        self.assertEqual(int(consts["BRIDGE_QUEUE_CAPACITY"]), go_int_constant(_BRIDGE_GO, "taskQueueCapacity"))
        self.assertIn('Info("hermes bridge consuming", "profile", b.cfg.Profile, ', text(_BRIDGE_GO))
        # The shape the deploy greps is the JSON handler's: `"msg":"..."` and
        # `"profile":"..."`. A text handler would print the same words in a
        # shape neither grep matches.
        self.assertIn("slog.New(slog.NewJSONHandler(os.Stderr, nil))", main_go)
        self.assertEqual(consts["BRIDGE_CONSUMING_LOG_MSG"], '"msg":"hermes bridge consuming"')
        self.assertEqual(consts["BRIDGE_CONSUMING_LOG_PROFILE"], f'"profile":"{go_constant(_BRIDGE_MAIN, "defaultProfile")}"')
        # The lane runs the bridge's default executor, and the start line is
        # where the deploy proves the default resolved to api: the variable the
        # operator would render a setting into is the one the bridge reads, the
        # expected value is the bridge's own name for the api executor, and the
        # field it logs the choice under is the one the wait greps.
        self.assertEqual(go_constant(_A2A_MANIFESTS, "a2aBridgeExecutorEnvVar"), go_constant(_BRIDGE_MAIN, "executorEnv"))
        # The operator spells the rest of the bridge's env itself too, since it
        # cannot import the bridge's module, so each is pinned to the name the
        # bridge actually reads.
        bridge_go = _A2A_BRIDGE
        for op_const, bridge_name in (
            ("a2aBridgeNATSURLEnvVar", "NATS_URL"),
            ("a2aBridgeNATSUserEnvVar", "NATS_USER"),
            ("a2aBridgeNATSPasswordEnvVar", "NATS_PASSWORD"),
        ):
            with self.subTest(env=bridge_name):
                self.assertEqual(go_constant(bridge_go, op_const), bridge_name)
                self.assertIn(f'"{bridge_name}"', main_go, f"the bridge no longer reads {bridge_name}")
        self.assertEqual(go_constant(_A2A_MANIFESTS, "a2aBridgeConcurrencyEnvVar"), "BRIDGE_CONCURRENCY")
        self.assertIn('"BRIDGE_CONCURRENCY"', main_go, "the bridge no longer reads BRIDGE_CONCURRENCY")
        self.assertEqual(consts["BRIDGE_EXECUTOR_EXPECTED"], go_constant(_BRIDGE_API_GO, "ExecutorAPI"))
        # The operator admits only this spelling into BRIDGE_EXECUTOR and drops
        # anything else as unset, so it must be the bridge's own. The retired
        # cli executor is refused by both by name, so that name must agree too.
        self.assertEqual(go_constant(_A2A_MANIFESTS, "a2aBridgeExecutorAPI"), go_constant(_BRIDGE_API_GO, "ExecutorAPI"))
        self.assertEqual(
            go_constant(_A2A_BRIDGE, "a2aBridgeExecutorRetiredCLI"), go_constant(_BRIDGE_MAIN, "executorRetiredCLI")
        )
        self.assertIn('"executor", b.cfg.Executor)', text(_BRIDGE_GO))
        self.assertEqual(consts["BRIDGE_CONSUMING_LOG_EXECUTOR"], f'"executor":"{consts["BRIDGE_EXECUTOR_EXPECTED"]}"')
        # Why the default is api on this lane: unset, the bridge picks api when
        # it carries the pod's API server key, and the operator sets that key on
        # the rendered bridge itself (the loopback bearer), rather than copying
        # the agent's, so no plugin env can blank it (#2753; without the key the
        # bridge refuses to start, where it once fell back to cli). The Go
        # tests hold the behaviour (TestBridgeExecutorDefault in
        # a2a/cmd/hermes-bridge, and TestAPluginsAPIServerKeyDoesNotReachTheBridge
        # in the operator); these pin the names they rely on.
        self.assertEqual(go_constant(_BRIDGE_MAIN, "apiServerKeyEnv"), go_constant(_A2A_MANIFESTS, "a2aBridgeAPIServerKeyEnvVar"))
        own = text(_A2A_BRIDGE)
        own = own[own.index("func a2aBridgeOwnEnv") :]
        own = own[: own.index("\n}\n")]
        self.assertIn(
            "{Name: a2aBridgeAPIServerKeyEnvVar, Value: loopbackAgentAPIKey}",
            own,
            "the rendered bridge must carry the API server key, or it refuses to start",
        )
        self.assertIn(
            '| grep -F "${BRIDGE_CONSUMING_LOG_MSG}" | grep -F "${BRIDGE_CONSUMING_LOG_PROFILE}" | grep -F "${BRIDGE_CONSUMING_LOG_EXECUTOR}" |',
            text(_CI_DEPLOY),
            "the start-line wait requires all three fields, or a bridge on the wrong executor passes it",
        )

    def test_the_concurrency_default_is_the_eval_scripts_and_fits_the_queue(self) -> None:
        consts = constants()
        eval_default = re.search(r'^EVAL_TASK_PARALLELISM="\$\{EVAL_TASK_PARALLELISM:-(\d+)\}"$', text(_CI_EVAL), re.MULTILINE)
        self.assertIsNotNone(eval_default, "hack/ci-eval-pr.sh no longer defaults EVAL_TASK_PARALLELISM where this test reads it")
        self.assertEqual(int(consts["EVAL_TASK_PARALLELISM_DEFAULT"]), int(eval_default.group(1)))
        self.assertLessEqual(int(consts["EVAL_TASK_PARALLELISM_DEFAULT"]), int(consts["BRIDGE_QUEUE_CAPACITY"]))
        script = text(_CI_DEPLOY)
        self.assertIn('MODE_NEXT_BRIDGE_CONCURRENCY="${EVAL_TASK_PARALLELISM:-${EVAL_TASK_PARALLELISM_DEFAULT}}"', script)
        # And the value the guard admitted is what the operator renders into
        # the bridge (and budgets TASKS by).
        self.assertIn('--set-string "operator.extraEnv[7].value=${MODE_NEXT_BRIDGE_CONCURRENCY}"', lifted(*_BUILD_SECTION))
        self.assertEqual(go_constant(_A2A_MANIFESTS, "a2aBridgeConcurrencyEnvVar"), "BRIDGE_CONCURRENCY")
        self.assertIn("{Name: a2aBridgeConcurrencyEnvVar, Value: a2aRenderedBridgeConcurrency()}", text(_A2A_BRIDGE))

    def test_the_release_candidate_path_names_the_candidates_published_images(self) -> None:
        """The release-candidate eval (#2007): section 4 with RC_COMMIT_SHA set
        submits no build and hands the operator the
        same nine values, with the five A2A references and the bridge's under
        the published registry at the candidate's commit, the image names
        REQUIRED_RELEASE_IMAGES publishes."""
        result = run_build_section(
            None,
            f'export RC_COMMIT_SHA="{_RC_COMMIT_SHA}"',
            f'RC_REGISTRY_PREFIX="{_RC_REGISTRY_PREFIX}"',
            f'export TAG="{_RC_COMMIT_SHA}"',
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("builds", result.stderr, "the release-candidate path must not submit a build")
        values = [arg for arg in helm_args(result) if ".value=" in arg]
        published = [f"operator.extraEnv[{i}].value={_RC_REGISTRY_PREFIX}/{image}:{_RC_COMMIT_SHA}" for i, image in enumerate(_A2A_IMAGES[:5])]
        self.assertEqual(values[:5], published)
        self.assertEqual(values[5], "operator.extraEnv[5].value=true")
        self.assertEqual(values[6], f"operator.extraEnv[6].value={_RC_REGISTRY_PREFIX}/hermes-bridge:{_RC_COMMIT_SHA}")
        self.assertEqual(values[7], f"operator.extraEnv[7].value={_BRIDGE_CONCURRENCY}")
        self.assertEqual(values[8], "operator.extraEnv[8].value=true")
        # The gateway's election, on for the lane on this path too.
        self.assertEqual(values[9], "operator.extraEnv[9].value=true")
        # The dispatcher, at the candidate's published image.
        self.assertEqual(values[10], f"operator.extraEnv[10].value={_RC_REGISTRY_PREFIX}/a2a-dispatcher:{_RC_COMMIT_SHA}")
        self.assertEqual(values[11], "operator.extraEnv[11].value=true")
        self.assertEqual(values[12], "operator.extraEnv[12].value=true")
        # The Teams inbound receiver, at the candidate's published image (#1034).
        self.assertEqual(values[13], f"operator.extraEnv[13].value={_RC_REGISTRY_PREFIX}/a2a-teams-inbound:{_RC_COMMIT_SHA}")
        self.assertEqual(len(values), 14, values)
        self.assertNotIn(_AR_REPO, result.stdout)
        # The names are the ones the release publishes.
        common = text(_REPO_ROOT / "scripts" / "release" / "common.sh")
        for image in _A2A_IMAGES:
            self.assertIn(f'  "{image}"\n', common, f"{image} is not in REQUIRED_RELEASE_IMAGES")
        # And the release-candidate branch of section 2a no longer refuses the flag.
        self.assertNotIn("together with RC_COMMIT_SHA", text(_CI_DEPLOY))

    def test_the_concurrency_guard_speaks_the_bridges_grammar(self) -> None:
        """What passes here is written into BRIDGE_CONCURRENCY verbatim and
        parsed by strconv.Atoi, which takes digits and nothing else; the guard
        has to refuse whatever Atoi would, or the bridge falls back to 2. It
        sits in section 2b, before anything is built."""
        script = text(_CI_DEPLOY)
        guard_at = script.index('MODE_NEXT_BRIDGE_CONCURRENCY="${EVAL_TASK_PARALLELISM:-${EVAL_TASK_PARALLELISM_DEFAULT}}"')
        self.assertLess(guard_at, script.index("# ─── 4. Build Container Images"), "the guard belongs before the build")
        guard = lifted_to_line(
            'MODE_NEXT_BRIDGE_CONCURRENCY="${EVAL_TASK_PARALLELISM:-${EVAL_TASK_PARALLELISM_DEFAULT}}"',
            "fi",
            "the concurrency guard",
        )
        # Unset and empty both mean the default, as `${VAR:-default}` reads them
        # in hack/ci-eval-pr.sh too; everything else is the string, verbatim.
        admitted = {"1": "1", "4": "4", "6": "6", "1024": "1024", None: "4", "": "4"}
        # The last two are the width boundary: `test` cannot parse a digit
        # string past int64 and would let it through as neither -lt nor -gt.
        refused = (" 4", "4 ", "0", "-1", "1025", "four", "4.0", "+4", "10240", "99999999999999999999")
        for value, expected in admitted.items():
            with self.subTest(EVAL_TASK_PARALLELISM=value):
                env = "" if value is None else f'export EVAL_TASK_PARALLELISM="{value}"\n'
                result = run_bash(f'{env}{constants_block()}\n{guard}\necho "OUT=${{MODE_NEXT_BRIDGE_CONCURRENCY}}"')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"OUT={expected}", result.stdout)
        for value in refused:
            with self.subTest(EVAL_TASK_PARALLELISM=value):
                result = run_bash(f'export EVAL_TASK_PARALLELISM="{value}"\n{constants_block()}\n{guard}')
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("is not a concurrency the bridge can be given", result.stderr)

    def test_the_gates_run_in_dependency_order_and_skip_the_two_that_cannot(self) -> None:
        block = lifted(*_MODE_SECTION)
        # The bus first, through its own gate (quorum, then every server).
        self.assertEqual(re.findall(r'gate_mode_next_bus "(\S+)"', block), ["statefulset/${PLATFORM_AGENT_CR_NAME}-a2a-nats"])
        self.assertLess(block.index('gate_mode_next_bus "'), block.index('gate_mode_next_rollout "'))
        gated = re.findall(r'gate_mode_next_rollout "(\S+)"', block)
        self.assertEqual(
            gated,
            [
                "deployment/${PLATFORM_AGENT_CR_NAME}-a2a-callout",
                # Once: the operator renders the bridge in the agent pod from
                # the first render (#5962), so the agent doesn't roll a second
                # time after the Job (#5973).
                "deployment/${AGENT_DEPLOYMENT_NAME}",
                # Last, not after the Job its bucket comes from: see the
                # step header. A verifier still in its crash-loop backoff
                # when the eval starts submitting refuses every case
                # terminally, so this one is a gate and not a report, but
                # the backoff is spent alongside the rollouts above.
                "deployment/${PLATFORM_AGENT_CR_NAME}-a2a-verifier",
            ],
        )
        markers = [
            'gate_mode_next_rollout "deployment/${PLATFORM_AGENT_CR_NAME}-a2a-callout"',
            'wait_provision_job "the install"',
            'gate_mode_next_rollout "deployment/${AGENT_DEPLOYMENT_NAME}"',
            'has no ${BRIDGE_SIDECAR_NAME} container after its rollout',
            'kubectl get "service/${A2A_INJECT_NAME}" "secret/${A2A_INJECT_NAME}"',
            'grep -F "${BRIDGE_CONSUMING_LOG_MSG}" | grep -F "${BRIDGE_CONSUMING_LOG_PROFILE}"',
            'gate_mode_next_rollout "deployment/${PLATFORM_AGENT_CR_NAME}-a2a-verifier"',
        ]
        position = 0
        for marker in markers:
            with self.subTest(marker=marker):
                found = block.find(marker, position)
                self.assertGreater(found, -1, f"{marker!r} is missing after offset {position}")
                position = found + len(marker)
        # One install, one provision run: the bridge is the operator's from the
        # first render (#2592), so nothing declares it and nothing waits for a
        # re-run, so there is no refusal for the Degraded gate to read; and
        # nothing here changes the release step 5 installed.
        self.assertNotIn("helm upgrade", block)
        self.assertNotIn("kubectl patch platformagent", block)
        self.assertEqual(block.count("wait_provision_job \""), 1)
        self.assertNotIn('gate_cr_not_degraded "', block)
        self.assertNotIn("render_mode_next_sidecar_patch", text(_CI_DEPLOY))
        self.assertNotIn("SIDECAR_PATCH", text(_CI_DEPLOY))
        for never_gated in ("a2a-gateway", "platform-agent-shell"):
            with self.subTest(never_gated=never_gated):
                for line in block.splitlines():
                    if "rollout status" in line or "gate_mode_next_rollout" in line:
                        self.assertNotIn(never_gated, line)

    def test_the_bus_gate_passes_at_a_quorum_and_waits_longer_for_the_rest(self) -> None:
        """A three-server bus serves on two, and on Autopilot each further
        server waits on a node scale-up: the gate passes the bus at a quorum
        within the rollout budget, gives the rest the longer budget, and stops
        the deploy if either runs out. The function is lifted whole and run
        against a kubectl stub that answers readyReplicas from a sequence, on
        budgets of a few seconds."""
        consts = constants()
        self.assertGreater(int(consts["MODE_NEXT_BUS_FULL_TIMEOUT"].rstrip("s")), int(consts["MODE_NEXT_ROLLOUT_TIMEOUT"].rstrip("s")))

        def run(replicas: int, ready: list[int]) -> subprocess.CompletedProcess:
            seq = " ".join(str(r) for r in ready)
            script = f"""
MODE_NEXT_GENERATION_ATTEMPTS=1 MODE_NEXT_POLL_SECONDS=0.2 MODE_NEXT_ROLLOUT_TIMEOUT=2s MODE_NEXT_BUS_FULL_TIMEOUT=3s
NAMESPACE=ns MODE_NEXT_START=$SECONDS
READY=({seq}); COUNTER="$(mktemp)"; echo 0 > "$COUNTER"
# kubectl runs in $(...), a subshell, so the read count lives in a file.
kubectl() {{
  case "$*" in
    *"{{.spec.replicas}}"*) echo {replicas} ;;
    *readyReplicas*)
      local n; n="$(cat "$COUNTER")"; echo $((n + 1)) > "$COUNTER"
      local i=$(( n < ${{#READY[@]}} ? n : ${{#READY[@]}} - 1 ))
      echo "${{READY[$i]}}" ;;
    *) return 0 ;;
  esac
}}
dump_mode_next_state() {{ echo DUMPED; }}
{shell_function("gate_mode_next_bus")}
gate_mode_next_bus "statefulset/x-a2a-nats"
echo PASSED
"""
            return run_bash(script)

        # Quorum at once, the third a little later: passes, after both lines.
        ok = run(3, [2, 2, 2, 3])
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertIn("serving on 2 of 3 servers (quorum 2)", ok.stdout)
        self.assertIn("rolled out: 3 of 3", ok.stdout)
        self.assertIn("PASSED", ok.stdout)
        # Quorum but the third never schedules: stops after the longer budget.
        stalled = run(3, [2])
        self.assertEqual(stalled.returncode, 1, stalled.stdout)
        self.assertIn("still has 2 of 3 servers Ready", stalled.stdout)
        self.assertIn("DUMPED", stalled.stdout)
        self.assertNotIn("PASSED", stalled.stdout)
        # No quorum within the rollout budget: stops there.
        short = run(3, [1])
        self.assertEqual(short.returncode, 1, short.stdout)
        self.assertIn("short of its quorum of 2", short.stdout)
        self.assertNotIn("serving on", short.stdout)
        # A single server's quorum is the one server.
        one = run(1, [0, 1])
        self.assertEqual(one.returncode, 0, one.stdout + one.stderr)
        self.assertIn("rolled out: 1 of 1", one.stdout)

    def test_the_provisioning_job_gate_stops_on_either_terminal_condition(self) -> None:
        """The gate polls the Jobs' True conditions and stops on Complete or
        Failed; a Failed Job must not sit out the budget, and no condition at
        all must. The function is lifted whole and run against a kubectl
        stub, on a budget of a few seconds."""
        cases = {
            # what the jobs jsonpath prints -> (exit status, message fragment)
            "j1:SuccessCriteriaMet,Complete, ": (0, None),
            "j1:Failed, ": (1, "conditions: Failed"),
            "": (1, "conditions: none"),
            "j1:Suspended, ": (1, "conditions: Suspended"),
        }
        for stub, (status, fragment) in cases.items():
            with self.subTest(conditions=stub):
                result = run_provision_wait(jobs=stub, call='wait_provision_job "the mode patch"')
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                if fragment is None:
                    self.assertIn("PASSED NAME=j1 CONDITIONS=Complete", result.stdout)
                else:
                    self.assertIn(fragment, result.stdout)
                    self.assertIn("DUMPED", result.stdout)
                    self.assertNotIn("PASSED", result.stdout)
        # How long each takes is the next test's.

    def test_a_failed_job_is_reported_within_one_poll_and_an_absent_one_at_the_deadline(self) -> None:
        # The stub answers the Ready condition read at once, so the Failed
        # branch's wait for the operator's status costs nothing here; the
        # dump runs last before the exit and carries the clock.
        for stub, bound in (("j1:Failed, ", 2), ("", None)):
            with self.subTest(conditions=stub):
                result = run_provision_wait(jobs=stub, call='wait_provision_job "the mode patch"', ready="A2AProvisionFailed: refused")
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                elapsed = int(re.search(r"DUMPED ELAPSED=(\d+)", result.stdout).group(1))
                if bound is None:
                    self.assertGreaterEqual(elapsed, 3, "an absent Job runs the budget out")
                else:
                    self.assertLess(elapsed, bound, "a Failed Job is reported within one poll")

class TasksBudgetSizingTest(unittest.TestCase):
    """Step 5's install carries a maxSessions sized so the one provision's
    budget, which counts the rendered bridge's workers, fits the floor."""

    def test_the_budget_terms_are_the_operators(self) -> None:
        """The four numbers are copied from the operator, which keeps them as
        Go constants and a function over them; each is read back from the
        source it came from. The Go side pins the same four against the
        functions (TestCiDeploySizesMaxSessionsToTheTasksFloor)."""
        consts = constants()
        manifests = text(_A2A_MANIFESTS)
        self.assertEqual(int(consts["A2A_TASKS_FLOOR"]), go_int_constant(_A2A_MANIFESTS, "a2aTasksMaxConsumersFloor"))
        per_session = go_int_constant(_A2A_MANIFESTS, "a2aSessionConsumersPerSession")
        self.assertEqual(int(consts["A2A_SESSION_CONSUMERS"]), per_session)
        # The reserve table at zero workers, and its slope. The overlap row
        # is an alias of the per-session count, not a literal.
        self.assertRegex(manifests, re.compile(r"^\s*a2aTasksIncarnationOverlap\s*=\s*a2aSessionConsumersPerSession$", re.MULTILINE))
        tail = go_int_constant(_A2A_MANIFESTS, "a2aTasksReplayTailFactor")
        fixed = (
            go_int_constant(_A2A_MANIFESTS, "a2aTasksStandingDurables")
            + go_int_constant(_A2A_MANIFESTS, "a2aTasksAuditDurableHeadroom")
            + per_session
            + go_int_constant(_A2A_MANIFESTS, "a2aTasksWebReaders")
            + tail * (go_int_constant(_A2A_MANIFESTS, "a2aTasksReplayBridgeDispatch") + go_int_constant(_A2A_MANIFESTS, "a2aTasksReplayGatewaySweep"))
        )
        per_worker = tail * (go_int_constant(_A2A_MANIFESTS, "a2aTasksReplayAsk") + go_int_constant(_A2A_MANIFESTS, "a2aTasksReplayLookAhead"))
        self.assertEqual(int(consts["A2A_RESERVE_FIXED"]), fixed)
        self.assertEqual(int(consts["A2A_RESERVE_PER_WORKER"]), per_worker)
        # And the function the operator evaluates is that table, in the
        # order the script's comment states it.
        self.assertRegex(
            manifests,
            r"func a2aTasksReservedConsumersFor\(bridgeConcurrency int\) int \{\s*"
            r"return a2aTasksStandingDurables \+ a2aTasksAuditDurableHeadroom \+ a2aTasksIncarnationOverlap \+\s*"
            r"a2aTasksWebReaders \+ a2aTasksReplayConsumersFor\(bridgeConcurrency\)",
        )

    def test_max_sessions_is_the_largest_that_fits_the_floor_and_at_least_one(self) -> None:
        """Section 2b's arithmetic, run for the lane's worker counts. The
        tech lead's numbers: 6 at the presubmit's 4 workers, 2 at 6; at 8 the
        floor cannot hold the reserve and the clamp gives 1, and the one
        provision creates TASKS at the budget instead (#2592: no later render
        re-measures it)."""
        consts = constants()
        floor, per_session = int(consts["A2A_TASKS_FLOOR"]), int(consts["A2A_SESSION_CONSUMERS"])
        fixed, per_worker = int(consts["A2A_RESERVE_FIXED"]), int(consts["A2A_RESERVE_PER_WORKER"])
        expected = {1: 12, 2: 10, 4: 6, 6: 2, 7: 1, 8: 1, int(consts["BRIDGE_QUEUE_CAPACITY"]): 1}
        for workers, want in expected.items():
            with self.subTest(workers=workers):
                result = run_bash(
                    "\n".join(
                        [
                            constants_block(),
                            f"MODE_NEXT_BRIDGE_CONCURRENCY={workers}",
                            max_sessions_derivation(),
                            'echo "N=${MODE_NEXT_MAX_SESSIONS}"',
                        ]
                    )
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                got = int(re.search(r"N=(\d+)", result.stdout).group(1))
                self.assertEqual(got, want)
                budget = got * per_session + fixed + per_worker * workers
                if budget <= floor:
                    self.assertGreater(budget + per_session, floor, "not the largest maxSessions that fits")
                else:
                    self.assertEqual(got, 1, "past the floor only the clamp is left")
        # The default lane fits; the reason the sizing exists.
        default = int(consts["EVAL_TASK_PARALLELISM_DEFAULT"])
        self.assertLessEqual(expected[default] * per_session + fixed + per_worker * default, floor)
    def test_the_install_turns_the_audits_automatic_sweep_off_and_enables_tse(self) -> None:
        """#3439: the write safeguard charges any pull request in a repetition's
        window to the case in flight, and the fleet audits' sweep opens one on every
        fresh install once the pool repositories declare checkout-gateway. The switch
        rides the install's own helm args on every run; the operator forwards the
        name to the shell sandbox and audit_report.py reads it (pinned across the
        three files). The same install enables the `cluster` and `tse` profiles, which the
        profile dispatcher serves (#5194; tse on its own persona image since #3842)."""
        release = re.search(r"helm upgrade --install.*?--wait --timeout", text(_CI_DEPLOY), re.DOTALL)
        self.assertIsNotNone(release)
        assert release is not None
        self.assertIn('--set-string "platformAgent.deployment.env[4].name=KUBEAGENTS_AUDIT_AUTO_PROMOTE"', release.group(0))
        self.assertIn('--set-string "platformAgent.deployment.env[4].value=false"', release.group(0))
        self.assertIn('--set "profiles.cluster.enabled=true"', release.group(0))
        self.assertIn('--set "profiles.tse.enabled=true"', release.group(0))
        self.assertNotIn("MODE_NEXT_ENV_ARGS", text(_CI_DEPLOY))
        root = _CI_DEPLOY.parent.parent
        self.assertIn('envAuditAutoPromote = "KUBEAGENTS_AUDIT_AUTO_PROMOTE"', (root / "k8s-operator/internal/controller/shell_sandbox_manifests.go").read_text())
        self.assertIn("KUBEAGENTS_AUDIT_AUTO_PROMOTE", (root / "deploy/sandbox/entrypoint.sh").read_text())
        self.assertIn('AUTO_PROMOTE_ENV = "KUBEAGENTS_AUDIT_AUTO_PROMOTE"', (root / "agents/platform/skills/fleet-audit/scripts/audit_report.py").read_text())

    def test_the_install_turns_the_brokers_readings_sweep_off(self) -> None:
        """#4611: the eval projects share one GitHub App installation, and the
        readings sweep's hourly budget is sized for one install per installation,
        so concurrent lanes drained its quota. The install sets the broker's
        switch, at the env index just before the audit switch, and the broker
        reads that exact name and value."""
        script = _CI_DEPLOY.read_text()
        self.assertIn('--set-string "platformAgent.deployment.env[3].name=CREDENTIAL_PROXY_VCS_READINGS"', script)
        self.assertIn('--set-string "platformAgent.deployment.env[3].value=off"', script)
        broker = (_CI_DEPLOY.parent.parent / "agents/platform/scripts/credential_proxy.py").read_text()
        self.assertIn('VCS_READINGS_ENV = "CREDENTIAL_PROXY_VCS_READINGS"', broker)
        self.assertIn('VCS_READINGS_OFF = "off"', broker)

    def test_every_lane_excludes_the_stalled_config_connector_namespace_from_the_event_watcher(self) -> None:
        """The kcc-stalled-declaration stack holds a ContainerNodePool at
        DependencyNotFound for the whole run, and that reason is on the
        watcher's list. Every lane's install excludes the stack's namespace,
        by the name the stack and the case use."""
        script = _CI_DEPLOY.read_text()
        self.assertIn('readonly EVAL_EVENT_WATCHER_EXCLUDED_NAMESPACE="eval-kcc-stalled"', script)
        release = re.search(r"helm upgrade --install.*?--wait --timeout", script, re.DOTALL)
        assert release is not None
        self.assertIn(
            '--set-string "platformAgent.harness.eventWatcher.alertExclude[0].namespace=${EVAL_EVENT_WATCHER_EXCLUDED_NAMESPACE}"',
            release.group(0),
        )
        root = _CI_DEPLOY.parent.parent
        self.assertIn('kcc_namespace: "eval-kcc-stalled"', (root / "bench/tasks/fleet-audit-manifest-fix-names-stalled-config-connector/task.yaml").read_text())
        self.assertIn('"DependencyNotFound"', (root / "k8s-operator/cmd/k8s-event-watcher/filter.go").read_text())
        self.assertIn("DependencyNotFound", (root / "deploy/shared/start-services.sh").read_text())

    def test_every_lane_excludes_the_fleets_pending_pod_namespace_from_the_event_watcher(self) -> None:
        """The seeded fleet holds one pod Pending for ever in seeded-reservation
        (role missing-reservation-autoscaled), and FailedScheduling is on the
        watcher's list. Every lane's install excludes that namespace, by the
        name the catalogue and the stack use."""
        script = _CI_DEPLOY.read_text()
        self.assertIn('readonly EVAL_EVENT_WATCHER_EXCLUDED_FLEET_NAMESPACE="seeded-reservation"', script)
        release = re.search(r"helm upgrade --install.*?--wait --timeout", script, re.DOTALL)
        assert release is not None
        self.assertIn(
            '--set-string "platformAgent.harness.eventWatcher.alertExclude[1].namespace=${EVAL_EVENT_WATCHER_EXCLUDED_FLEET_NAMESPACE}"',
            release.group(0),
        )
        root = _CI_DEPLOY.parent.parent
        catalog = json.loads((root / "bench/tf/fleet/fixtures.json").read_text())
        self.assertEqual(catalog["roles"]["missing-reservation-autoscaled"]["namespace"], "seeded-reservation")
        self.assertIn('name   = "seeded-reservation"', (root / "bench/tf/fleet/defects-a.tf").read_text())
        reasons = re.search(r"^readonly EVENT_WATCHER_REASONS=.*$", (root / "deploy/shared/start-services.sh").read_text(), re.MULTILINE)
        assert reasons is not None
        self.assertIn("FailedScheduling", reasons.group(0).split("=", 1)[1].split(","))

    def test_the_install_carries_the_sized_max_sessions_and_step_6b_changes_nothing(self) -> None:
        consts = constants()
        self.assertEqual(consts["MAX_SESSIONS_HELM_VALUE"], "platformAgent.harness.tuning.maxSessions")
        # The path is the CRD's: PlatformAgentSpec.Harness -> HarnessSpec.Tuning
        # -> TuningSpec.MaxSessions, as the API package tags them, and the
        # chart renders the values under platformAgent at those paths
        # (tests/test_chart_platform_agent_no_mode.py, NoModeRenderTest).
        api = text(_API_TYPES)
        self.assertIn('Tuning *TuningSpec `json:"tuning,omitempty"`', api)
        self.assertIn('MaxSessions *int `json:"maxSessions,omitempty"`', api)
        self.assertIn('Harness *HarnessSpec `json:"harness,omitempty"`', text(_API_TYPES.parent / "platformagent_types.go"))
        # Sized in section 2b, from the concurrency the guard there admitted,
        # before anything is built.
        script = text(_CI_DEPLOY)
        guard = script.index('MODE_NEXT_BRIDGE_CONCURRENCY="${EVAL_TASK_PARALLELISM:-${EVAL_TASK_PARALLELISM_DEFAULT}}"')
        derivation = script.index("MODE_NEXT_MAX_SESSIONS=$((")
        self.assertLess(guard, derivation)
        self.assertLess(derivation, script.index("# ─── 4. Build Container Images"))
        self.assertIn("A2A_RESERVE_PER_WORKER * MODE_NEXT_BRIDGE_CONCURRENCY", script[derivation : derivation + 200])
        # Set on step 5's one release, beside maxInProgress.
        release = re.search(r"helm upgrade --install.*?--wait --timeout", script, re.DOTALL)
        self.assertIsNotNone(release)
        assert release is not None
        self.assertIn('${MAX_SESSIONS_HELM_SETS[@]+"${MAX_SESSIONS_HELM_SETS[@]}"}', release.group(0))
        self.assertIn('MAX_SESSIONS_HELM_SETS=(--set "${MAX_SESSIONS_HELM_VALUE}=${MODE_NEXT_MAX_SESSIONS}")', script)
        # Step 6b reports the cap and touches the CR nowhere: the first render
        # saw it, the bridge being the operator's.
        block = lifted(*_MODE_SECTION)
        self.assertIn('echo "spec.harness.tuning.maxSessions=${MODE_NEXT_MAX_SESSIONS} was set at the install so the ${A2A_TASKS_FLOOR}-wide TASKS holds the ${MODE_NEXT_BRIDGE_CONCURRENCY}-worker bridge\'s budget', block)
        self.assertLess(block.index("maxSessions="), block.index('wait_provision_job "the install"'))
        self.assertNotIn("kubectl patch platformagent", block)
        self.assertNotIn("helm upgrade", block)


def front_door_sizing(workers: int, front_door: str | None = None, sessions: str | None = None) -> subprocess.CompletedProcess:
    """Section 2b's front-door switch and session sizing, run for one lane:
    the validation, the platform derivation, then the session override and
    the cap's helm arguments."""
    env = []
    if front_door is not None:
        env.append(f'EVAL_FRONT_DOOR="{front_door}"')
    if sessions is not None:
        env.append(f'EVAL_FRONT_DOOR_SESSIONS="{sessions}"')
    return run_bash(
        "\n".join(
            [
                constants_block(),
                *env,
                lifted_block('EVAL_FRONT_DOOR="${EVAL_FRONT_DOOR:-platform}"', "# The maxSessions the install is given", "the front-door switch"),
                f"MODE_NEXT_BRIDGE_CONCURRENCY={workers}",
                max_sessions_derivation(),
                lifted_to_line("MODE_NEXT_SESSION_CONSUMERS=", "fi", "the session sizing"),
                lifted_to_line("MAX_SESSIONS_HELM_SETS=()", "fi", "the cap's helm arguments"),
                'echo "N=${MODE_NEXT_MAX_SESSIONS} PER=${MODE_NEXT_SESSION_CONSUMERS}"',
                'echo "SETS=${MAX_SESSIONS_HELM_SETS[*]-} ROUTE=${FRONT_DOOR_HELM_SETS[*]-}"',
            ]
        )
    )


class FrontDoorSwitchTest(unittest.TestCase):
    """EVAL_FRONT_DOOR (#6539): a session run deploys the session route with a
    session cap the eval's parallel conversations fit, so a platform run and a
    session run of the same cases compare the two front doors."""

    def test_the_replay_asks_are_the_operators(self) -> None:
        """A session on the session route also counts its conversation's
        replays: the operator's a2aTasksReplaySessionAsks, the tail factor
        times one ask, and a2aTasksConsumersPerSession adds it to the
        per-session count only there."""
        consts = constants()
        tail = go_int_constant(_A2A_MANIFESTS, "a2aTasksReplayTailFactor")
        ask = go_int_constant(_A2A_MANIFESTS, "a2aTasksReplayAsk")
        manifests = text(_A2A_MANIFESTS)
        self.assertRegex(manifests, re.compile(r"^\s*a2aTasksReplaySessionAsks\s*=\s*a2aTasksReplayTailFactor \* a2aTasksReplayAsk$", re.MULTILINE))
        # The session route's per-session count is the named consumers plus
        # the replay asks, and the per-route count returns it only there.
        self.assertRegex(
            manifests,
            re.compile(
                r"^\s*a2aTasksConsumersPerSessionOnSessionRoute\s*=\s*a2aSessionConsumersPerSession \+ a2aTasksReplaySessionAsks$",
                re.MULTILINE,
            ),
        )
        self.assertRegex(
            manifests,
            r"func a2aTasksConsumersPerSessionOn\(route string\) int \{\s*"
            r"if route == agentv1alpha1\.DefaultRouteSession \{\s*"
            r"return a2aTasksConsumersPerSessionOnSessionRoute\s*\}\s*"
            r"return a2aSessionConsumersPerSession\s*\}",
        )
        self.assertRegex(
            manifests,
            r"func a2aTasksConsumersPerSession\(agent \*agentv1alpha1\.PlatformAgent\) int \{\s*"
            r"return a2aTasksConsumersPerSessionOn\(resolveA2ADefaultRoute\(agent\)\)",
        )
        self.assertEqual(int(consts["A2A_SESSION_REPLAY_ASKS"]), tail * ask)

    def test_the_platform_front_door_is_the_default_and_unchanged(self) -> None:
        for front_door in (None, "platform"):
            with self.subTest(front_door=front_door):
                result = front_door_sizing(4, front_door)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("N=6 PER=3", result.stdout)
                self.assertIn("SETS=--set platformAgent.harness.tuning.maxSessions=6 ROUTE=\n", result.stdout)

    def test_a_fair_session_run_gets_a_session_per_parallel_conversation_and_headroom(self) -> None:
        """At the presubmit's 4 workers the floor fits only 2 sessions at 7
        consumers each, under the eval's 4 parallel conversations, so a fair
        run sets the cap to the parallelism plus the headroom (the cap evicts
        the longest-idle pod; nothing queues) and TASKS is created at the
        budget."""
        headroom = int(constants()["FRONT_DOOR_SESSION_HEADROOM"])
        self.assertGreaterEqual(headroom, 1)
        for workers in (1, 4, 6):
            with self.subTest(workers=workers):
                result = front_door_sizing(workers, "session")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"N={workers + headroom} PER=7", result.stdout)
                self.assertIn(f"SETS=--set platformAgent.harness.tuning.maxSessions={workers + headroom}", result.stdout)
                self.assertIn("ROUTE=--set-string platformAgent.harness.tuning.defaultRoute=session", result.stdout)

    def test_a_shipped_session_run_leaves_the_cap_at_the_install_default(self) -> None:
        result = front_door_sizing(4, "session", "shipped")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("N= PER=7", result.stdout)
        self.assertIn("SETS= ROUTE=--set-string platformAgent.harness.tuning.defaultRoute=session", result.stdout)

    def test_an_unknown_front_door_or_sizing_stops_the_deploy(self) -> None:
        for front_door, sessions, needle in (("hermes", None, "EVAL_FRONT_DOOR='hermes'"), ("session", "big", "EVAL_FRONT_DOOR_SESSIONS='big'")):
            with self.subTest(front_door=front_door, sessions=sessions):
                result = front_door_sizing(4, front_door, sessions)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(needle, result.stderr)

    def test_the_release_carries_the_route_and_the_run_records_it(self) -> None:
        script = text(_CI_DEPLOY)
        release = re.search(r"helm upgrade --install.*?--wait --timeout", script, re.DOTALL)
        self.assertIsNotNone(release)
        assert release is not None
        self.assertIn('${FRONT_DOOR_HELM_SETS[@]+"${FRONT_DOOR_HELM_SETS[@]}"}', release.group(0))
        block = lifted(*_MODE_SECTION)
        self.assertIn('echo "${EVAL_FRONT_DOOR}" >"${DEPLOY_ARTIFACT_DIR}/front-door.txt"', block)


# A `phase` entry for run_provision_wait that stands for a dropped read.
DROPPED_READ = "<dropped>"


def run_provision_wait(
    *,
    jobs: str,
    call: str,
    observed: str = "",
    ready: str | list[str] = "",
    phase: str | list[str] = "",
    status_attempts: int = 1,
    unschedulable_attempts: int = 2,
    pods: str | list[str] = "",
) -> subprocess.CompletedProcess:
    """Run wait_provision_job or gate_cr_not_degraded as step 6b calls them,
    against a kubectl stub that answers each jsonpath read with what the test
    set: the Jobs listing (name, colon, True condition types each followed by
    a comma, then a space, per Job), the CR's observedGeneration, its Ready
    condition as `reason: message`, and its phase. On a budget of three
    seconds and a one-second poll; the Degraded gate's re-reads poll at zero
    seconds, on a window of `unschedulable_attempts`.

    `phase` and `ready` may each be a list, one entry per version of the
    CR's status: every read of the CR's status (phase, Ready condition, or
    both in one jsonpath) is answered from the next version, as if the
    operator wrote a new status between any two reads, and reads past the
    end repeat the last entry. So a read of both answers the Nth phase and
    the Nth condition together, and two separate reads straddle versions,
    the way a status update landing between two GETs would. A version whose
    phase is DROPPED_READ answers every read of it with nothing and a failed
    kubectl, as a GET the API drops does. The output counts the status reads
    (READS=) on both the pass and the fail line, so a test can tell one read
    from a wait.

    `pods` is the agent's pods as the gate's one pod read lists them (a line
    per pod: name, a tab, the node it is bound to), and may be a list too,
    one entry per pod read, the last repeating. An entry of DROPPED_READ is
    a pod read the API drops. The stub answers only a read by the agent
    Deployment's own label; any other selector reads back as dropped. The
    pod reads are counted too, on a line of their own after the pass or fail
    line (POD_READS=)."""
    consts = constants()
    phases = phase if isinstance(phase, list) else [phase]
    readies = ready if isinstance(ready, list) else [ready]
    pod_lists = pods if isinstance(pods, list) else [pods]
    stub = (
        'kubectl() { local v; case "$*" in '
        '*"get pods"*) v="$(pod_version)"; [[ "$*" == *"-l app=platform-agent-gateway "* ]] || return 1; '
        f'[ "$(stub_nth "${{v}}" "${{POD_STUB[@]}}")" = {shlex.quote(DROPPED_READ)} ] && return 1; '
        'stub_nth "${v}" "${POD_STUB[@]}" ;; '
        '*"get jobs"*) printf "%s" "${JOBS_STUB}" ;; '
        '*observedGeneration*) printf "%s" "${OBSERVED_STUB}" ;; '
        "*status.phase*'type==\"Ready\"'*) v=\"$(stub_version)\"; stub_dropped \"${v}\" && return 1; "
        'printf "%s\t%s" "$(stub_nth "${v}" "${PHASE_STUB[@]}")" "$(stub_nth "${v}" "${READY_STUB[@]}")" ;; '
        "*'type==\"Ready\"'*) v=\"$(stub_version)\"; stub_dropped \"${v}\" && return 1; stub_nth \"${v}\" \"${READY_STUB[@]}\" ;; "
        '*status.phase*) v="$(stub_version)"; stub_dropped "${v}" && return 1; stub_nth "${v}" "${PHASE_STUB[@]}" ;; '
        '*) echo "kubectl $*" ;; esac; }'
    )
    # The status version this read sees (from zero), counting the read.
    stub_version = 'stub_version() { local n; n="$(<"${READS_FILE}")"; echo $((n + 1)) >"${READS_FILE}"; echo "${n}"; }'
    # The same for the pod reads, on a count of their own.
    pod_version = 'pod_version() { local n; n="$(<"${POD_READS_FILE}")"; echo $((n + 1)) >"${POD_READS_FILE}"; echo "${n}"; }'
    # The Nth (from zero) of the entries after N, or the last past the end.
    stub_nth = (
        'stub_nth() { local n="$1"; shift; '
        'if [ "${n}" -ge "$#" ]; then n=$(($# - 1)); fi; '
        'shift "${n}"; printf "%s" "$1"; }'
    )
    # A version whose phase is DROPPED_READ is a read the API drops: kubectl
    # prints nothing and fails, as a GET that errors does.
    stub_dropped = f'stub_dropped() {{ [ "$(stub_nth "$1" "${{PHASE_STUB[@]}}")" = {shlex.quote(DROPPED_READ)} ]; }}'
    return run_bash(
        "\n".join(
            [
                f'export JOBS_STUB="{jobs}" OBSERVED_STUB="{observed}"',
                f"PHASE_STUB=({' '.join(shlex.quote(p) for p in phases)})",
                f"READY_STUB=({' '.join(shlex.quote(r) for r in readies)})",
                f"POD_STUB=({' '.join(shlex.quote(p) for p in pod_lists)})",
                'READS_FILE="$(mktemp)"',
                'POD_READS_FILE="$(mktemp)"',
                'trap \'rm -f "${READS_FILE}" "${POD_READS_FILE}"\' EXIT',
                'echo 0 >"${READS_FILE}"',
                'echo 0 >"${POD_READS_FILE}"',
                'NAMESPACE="kubeagents-system"',
                'PLATFORM_AGENT_CR_NAME="platform-agent"',
                f'AGENT_DEPLOYMENT_NAME="{consts["AGENT_DEPLOYMENT_NAME"]}"',
                f'A2A_PROVISION_JOB_SELECTOR="{consts["A2A_PROVISION_JOB_SELECTOR"]}"',
                'A2A_NATS_POD_SELECTOR="app=platform-agent-a2a-nats"',
                "MODE_NEXT_DIAG_LOG_LINES=5",
                "MODE_NEXT_POLL_SECONDS=1",
                "MODE_NEXT_PROVISION_JOB_TIMEOUT_SECONDS=3",
                f"MODE_NEXT_STATUS_ATTEMPTS={status_attempts}",
                f"MODE_NEXT_UNSCHEDULABLE_ATTEMPTS={unschedulable_attempts}",
                f'JOB_CONDITION_COMPLETE="{consts["JOB_CONDITION_COMPLETE"]}"',
                f'JOB_CONDITION_FAILED="{consts["JOB_CONDITION_FAILED"]}"',
                f'CR_PHASE_DEGRADED="{consts["CR_PHASE_DEGRADED"]}"',
                f'CR_READY_REASON_PROVISION_FAILED="{consts["CR_READY_REASON_PROVISION_FAILED"]}"',
                f'CR_READY_REASON_POD_UNSCHEDULABLE="{consts["CR_READY_REASON_POD_UNSCHEDULABLE"]}"',
                f"SCHEDULER_CAPACITY_SHORTFALL_RE={shlex.quote(consts['SCHEDULER_CAPACITY_SHORTFALL_RE'])}",
                "MODE_NEXT_START=0",
                stub_version,
                pod_version,
                stub_nth,
                stub_dropped,
                stub,
                # The gate's re-reads sleep MODE_NEXT_POLL_SECONDS; zero here,
                # so a five-read wait costs nothing. The Job wait polls by the
                # clock and keeps its one-second poll.
                'gate_cr_not_degraded_fast() { MODE_NEXT_POLL_SECONDS=0 gate_cr_not_degraded "$@"; }',
                'dump_mode_next_state() { echo "DUMPED ELAPSED=${SECONDS} READS=$(<"${READS_FILE}")"; echo "POD_READS=$(<"${POD_READS_FILE}")"; }',
                shell_function("cr_phase_and_ready_condition"),
                shell_function("cr_ready_condition"),
                shell_function("wait_provision_job"),
                shell_function("gate_cr_not_degraded"),
                "SECONDS=0",
                call,
                'echo "PASSED NAME=${PROVISION_JOB_NAME:-} CONDITIONS=${PROVISION_JOB_CONDITIONS:-} RERENDERED=${PROVISION_JOB_RERENDERED:-} ELAPSED=${SECONDS} READS=$(<"${READS_FILE}")"',
                'echo "POD_READS=$(<"${POD_READS_FILE}")"',
            ]
        )
    )


class ProvisionRerunGateTest(unittest.TestCase):
    """(c), as a function: the provision wait's re-render form counts only a
    Job that is not the superseded run's, and reds on a refusal instead of
    proceeding over it. Step 6b called it after the sidecar patch until the
    operator rendered the bridge (#2592) and calls neither it nor the
    Degraded gate now; the tests hold the functions that still ship."""

    _RERUN = 'wait_provision_job "a re-render" j1 3'

    def test_the_rerun_wait_counts_only_the_new_job(self) -> None:
        # The first run, j1, stays listed until the operator's pass sweeps it,
        # and that pass rolls the agent Deployment before it touches the Job,
        # so the read after the generation wait can still show j1 alone.
        with self.subTest("the new Job completes beside the old one"):
            result = run_provision_wait(jobs="j1:Complete, j2:SuccessCriteriaMet,Complete, ", call=self._RERUN)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("PASSED NAME=j2 CONDITIONS=Complete RERENDERED=true", result.stdout)
            self.assertIn("✓ A2A provisioning Job j2 complete", result.stdout)
        with self.subTest("the old Job's Complete does not count for the new one"):
            result = run_provision_wait(jobs="j1:Complete, j2: ", call=self._RERUN, observed="3")
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("(Job: j2; conditions: none)", result.stdout)
            self.assertGreaterEqual(int(re.search(r"DUMPED ELAPSED=(\d+)", result.stdout).group(1)), 3, "a running re-run is waited for")
        with self.subTest("the old Job swept and the new one not yet listed is waited for"):
            result = run_provision_wait(jobs="", call=self._RERUN, observed="3")
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("(Job: none; conditions: none)", result.stdout)
            self.assertGreaterEqual(int(re.search(r"DUMPED ELAPSED=(\d+)", result.stdout).group(1)), 3)

    def test_an_unchanged_render_is_told_from_a_job_not_yet_created_by_the_observed_generation(self) -> None:
        with self.subTest("the operator kept the old Job after observing the patch"):
            result = run_provision_wait(jobs="j1:Complete, ", call=self._RERUN, observed="3")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("PASSED NAME=j1 CONDITIONS=Complete RERENDERED=false", result.stdout)
            self.assertIn("left the A2A provisioning Job's render unchanged (j1 is still the current run)", result.stdout)
        with self.subTest("the operator has not observed the patch yet"):
            result = run_provision_wait(jobs="j1:Complete, ", call=self._RERUN, observed="2")
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertNotIn("PASSED", result.stdout)
            self.assertGreaterEqual(int(re.search(r"DUMPED ELAPSED=(\d+)", result.stdout).group(1)), 3)
        with self.subTest("no observedGeneration on the CR is not observed"):
            result = run_provision_wait(jobs="j1:Complete, ", call=self._RERUN, observed="")
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)

    def test_a_failed_rerun_reds_the_step_with_the_operators_refusal(self) -> None:
        refusal = "A2AProvisionFailed: TASKS holds 64 consumers and this configuration needs 71"
        result = run_provision_wait(jobs="j2:Failed, ", call=self._RERUN, observed="3", ready=refusal, status_attempts=3)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("(Job: j2; conditions: Failed)", result.stdout)
        self.assertIn(f"platform-agent Ready condition: {refusal}", result.stdout)
        self.assertIn("--- provisioning Job pod logs ---", result.stdout)
        self.assertIn("DUMPED", result.stdout)
        self.assertNotIn("PASSED", result.stdout)
        # The status can lag the Job by one operator requeue; the wait for it
        # is bounded and the failure is reported without it.
        result = run_provision_wait(jobs="j2:Failed, ", call=self._RERUN, observed="3", ready="Ready: fine", status_attempts=2)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("platform-agent Ready condition: Ready: fine", result.stdout)
        self.assertLess(int(re.search(r"DUMPED ELAPSED=(\d+)", result.stdout).group(1)), 4)

    def test_a_dropped_status_read_after_a_failed_rerun_is_one_more_poll(self) -> None:
        """The status wait after a Failed re-run shares the gate's read. A read
        the API drops there matches no refusal, so it is one more poll, and
        the step fails on the Job either way; it never passes."""
        refusal = "A2AProvisionFailed: TASKS holds 64 consumers and this configuration needs 71"
        result = run_provision_wait(
            jobs="j2:Failed, ", call=self._RERUN, observed="3", phase=[DROPPED_READ, "Degraded"], ready=["", refusal], status_attempts=3
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"platform-agent Ready condition: {refusal}", result.stdout)
        self.assertRegex(result.stdout, r"DUMPED ELAPSED=\d+ READS=2\n")
        self.assertNotIn("PASSED", result.stdout)

    def test_the_degraded_gate_reds_on_a_refusal_the_job_did_not_show(self) -> None:
        gate = 'gate_cr_not_degraded "a re-render"'
        cases = {
            # (phase, Ready condition) -> exit status
            ("Ready", "Ready: all workloads ready"): 0,
            ("Degraded", "A2AProvisionFailed: TASKS holds 64 consumers"): 1,
            ("Ready", "A2AProvisionFailed: TASKS holds 64 consumers"): 1,
            ("Degraded", "InvalidGitRepoURL: not this PR's"): 1,
        }
        for (phase, ready), status in cases.items():
            with self.subTest(phase=phase, ready=ready):
                result = run_provision_wait(jobs="", call=gate, phase=phase, ready=ready)
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                if status == 0:
                    self.assertIn("PASSED", result.stdout)
                    self.assertIn(f"✓ platform-agent is {phase} after a re-render", result.stdout)
                else:
                    self.assertIn(f"ERROR: platform-agent is {phase} after a re-render; Ready condition: {ready}", result.stdout)
                    self.assertIn("DUMPED", result.stdout)
                    self.assertNotIn("PASSED", result.stdout)
        # A status read back empty is no answer: the CR carries a status once
        # its provisioning Job has run. Re-read to the end of the window,
        # then red as unread, never a pass as an unphased CR.
        result = run_provision_wait(jobs="", call=gate, phase="", ready="")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("ERROR: could not read platform-agent after a re-render: all 3 reads in ", result.stdout)
        self.assertNotIn("unphased", result.stdout)
        self.assertNotIn("PASSED", result.stdout)

    def test_the_status_words_are_the_operators(self) -> None:
        consts = constants()
        controller = text(_CONTROLLER / "platformagent_controller.go")
        # The phase is a constant the usage gauges' vocabulary shares (usage_gauges.go).
        self.assertIn("agent.Status.Phase = degradedPhase", controller)
        self.assertRegex(controller, rf'degradedPhase\s+= "{consts["CR_PHASE_DEGRADED"]}"')
        self.assertIn(f'r.updateStatusDegraded(ctx, instance, "{consts["CR_READY_REASON_PROVISION_FAILED"]}", a2aState.message', controller)
        self.assertRegex(controller, r'Type:\s*"Ready",\s*Status:\s*metav1\.ConditionFalse,\s*Reason:\s*reason,')
        self.assertIn('ObservedGeneration int64 `json:"observedGeneration,omitempty"`', text(_API_TYPES))
        # The ordering the wait relies on: the pass rolls the agent
        # Deployment before it creates or sweeps the provision Job, and
        # nothing watches Jobs, so the Failed status arrives on a requeue.
        self.assertLess(controller.index("r.reconcileWorkload(ctx, renderAgent,"), controller.index("r.reconcileA2A(ctx, renderAgent,"))
        self.assertNotIn("Owns(&batchv1.Job{})", controller)


# The Ready conditions gate_cr_not_degraded reads, in the shape the
# operator writes them ("<reason>: <message>", the message wrapping the
# scheduler's in getDeploymentStatusDetails). The first is #2414's, the
# scheduler's elided middle filled in with its usual wording.
_WAITING_FOR_CAPACITY = (
    "PodUnschedulable: Pod platform-agent-gateway-57ddfbc5bf-25f5x cannot be scheduled onto any available node: "
    "0/2 nodes are available: 2 Insufficient cpu, 2 Insufficient memory. preemption: 0/2 nodes are available: "
    "2 No preemption victims found for incoming pod."
)
_CAPACITY_BESIDE_AFFINITY = (
    "PodUnschedulable: Pod platform-agent-gateway-6798bd77c7-wqdjd cannot be scheduled onto any available node: "
    "0/3 nodes are available: 1 node(s) didn't match PersistentVolume's node affinity, 2 Insufficient cpu, "
    "2 Insufficient memory. preemption: 0/3 nodes are available: 1 Preemption is not helpful for scheduling, "
    "2 No preemption victims found for incoming pod."
)
_MEMORY_ONLY = (
    "PodUnschedulable: Pod platform-agent-gateway-6d55f76f5f-qvdwq cannot be scheduled onto any available node: "
    "0/1 nodes are available: 1 Insufficient memory."
)
_ALL_READY = "Ready: all workloads ready"


class TransientUnschedulableGateTest(unittest.TestCase):
    """gate_cr_not_degraded after a re-render (#2414; step 6b called it
    after the sidecar patch until #2592). The re-render rolls the agent pod,
    and on Autopilot that pod can be Unschedulable for want of
    CPU or memory while a node is added; the operator calls that Degraded.
    The gate re-reads that one Degraded for a bounded window and nothing
    else: a refused provision and every other Degraded fail on the first
    read that answers, as they did before."""

    _GATE = 'gate_cr_not_degraded_fast "a re-render"'

    def _reads(self, result: subprocess.CompletedProcess) -> int:
        return int(re.search(r"READS=(\d+)", result.stdout).group(1))

    def test_a_wait_for_capacity_that_clears_passes(self) -> None:
        for ready in (_WAITING_FOR_CAPACITY, _CAPACITY_BESIDE_AFFINITY, _MEMORY_ONLY):
            with self.subTest(ready=ready):
                result = run_provision_wait(
                    jobs="",
                    call=self._GATE,
                    phase=["Degraded", "Degraded", "Ready"],
                    ready=[ready, ready, _ALL_READY],
                    unschedulable_attempts=5,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("PASSED", result.stdout)
                self.assertEqual(self._reads(result), 3)
                # The artifact shows the transient and how long it took. The
                # seconds are $SECONDS deltas, which step on a wall-clock
                # second boundary however little time passed, so any count
                # is taken; the poll interval is the stub's zero.
                self.assertRegex(
                    result.stdout,
                    re.escape("platform-agent is Degraded after a re-render on a pod waiting for CPU or memory, ")
                    + r"\d+s"
                    + re.escape(f" in; re-read 1/5 in 0s (Ready condition: {ready})"),
                )
                self.assertIn("re-read 2/5", result.stdout)
                self.assertNotIn("re-read 3/5", result.stdout)
                self.assertRegex(result.stdout, re.escape("✓ the wait for capacity cleared after 2 re-reads, ") + r"\d+s\n")
                self.assertIn(f"✓ platform-agent is Ready after a re-render (Ready condition: {_ALL_READY})", result.stdout)
                self.assertNotIn("ERROR", result.stdout)

    def test_the_phase_and_condition_come_from_one_read(self) -> None:
        """The operator writes the phase and the Ready condition in one status
        update, and the wait polls across exactly that update. The stub
        answers each status read from the next version: here the first is
        Degraded waiting for capacity, the second healthy. One read per poll
        sees each version whole, waits once and passes. Two reads per poll
        would pair the first version's Degraded with the second's
        `Ready: all workloads ready` and fail on a contradiction."""
        result = run_provision_wait(
            jobs="",
            call=self._GATE,
            phase=["Degraded", "Ready"],
            ready=[_WAITING_FOR_CAPACITY, _ALL_READY],
            unschedulable_attempts=5,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self._reads(result), 2)
        self.assertIn(f"re-read 1/5 in 0s (Ready condition: {_WAITING_FOR_CAPACITY})", result.stdout)
        self.assertNotIn("re-read 2/5", result.stdout)
        self.assertIn(f"✓ platform-agent is Ready after a re-render (Ready condition: {_ALL_READY})", result.stdout)
        self.assertNotIn("ERROR", result.stdout)

    def test_a_wait_for_capacity_that_outlasts_the_window_fails_as_before(self) -> None:
        result = run_provision_wait(jobs="", call=self._GATE, phase="Degraded", ready=_WAITING_FOR_CAPACITY, unschedulable_attempts=3)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        # One read and the window's three re-reads, then the failure today's
        # gate prints, diagnostics and all.
        self.assertEqual(self._reads(result), 4)
        self.assertIn("re-read 3/3", result.stdout)
        self.assertNotIn("re-read 4/3", result.stdout)
        self.assertIn("the wait for capacity ended after 3 re-reads", result.stdout)
        self.assertIn(f"ERROR: platform-agent is Degraded after a re-render; Ready condition: {_WAITING_FOR_CAPACITY}", result.stdout)
        self.assertIn("--- provisioning Job pod logs ---", result.stdout)
        self.assertIn("kubectl logs -n kubeagents-system -l kubeagents.x-k8s.io/a2a-component=provision", result.stdout)
        self.assertIn("DUMPED", result.stdout)
        self.assertNotIn("PASSED", result.stdout)

    def test_a_wait_that_turns_into_another_degraded_fails_on_that_read(self) -> None:
        turned = {
            "a different Degraded": ("Degraded", "ImagePullBackOff: Container 'hermes-bridge' in pod platform-agent-gateway-x is waiting"),
            "a refused provision": ("Ready", "A2AProvisionFailed: TASKS holds 64 consumers and this configuration needs 71"),
            "unschedulable for want of something else": ("Degraded", "PodUnschedulable: Pod p cannot be scheduled onto any available node: 0/3 nodes are available: 3 node(s) didn't match Pod's node affinity/selector."),
        }
        for name, (phase, ready) in turned.items():
            with self.subTest(name):
                result = run_provision_wait(
                    jobs="", call=self._GATE, phase=["Degraded", phase], ready=[_WAITING_FOR_CAPACITY, ready], unschedulable_attempts=5
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(self._reads(result), 2)
                # The first read was forgiven, and the second ended the wait:
                # a gate that failed on the first read, or took the phase and
                # the condition from two reads that straddle the update, can
                # land on READS=2 and this ERROR line without having waited.
                self.assertIn(f"re-read 1/5 in 0s (Ready condition: {_WAITING_FOR_CAPACITY})", result.stdout)
                self.assertNotIn("re-read 2/5", result.stdout)
                self.assertRegex(result.stdout, re.escape("the wait for capacity ended after 1 re-reads, ") + r"\d+s\n")
                self.assertIn(f"ERROR: platform-agent is {phase} after a re-render; Ready condition: {ready}", result.stdout)
                self.assertIn("DUMPED", result.stdout)
                self.assertNotIn("PASSED", result.stdout)

    def test_a_read_dropped_mid_wait_is_one_more_poll(self) -> None:
        """The read the wait sits on swallows a failed kubectl (the gate's
        first read always has, as main's did), so a GET the API drops reads
        back as no phase and no condition. Mid-wait that is one more poll,
        counted against the window, never the CR turning healthy: the read
        before it said Degraded. So is a status read back empty."""
        cases = {
            "dropped, then another Degraded": (
                ["Degraded", DROPPED_READ, "Degraded"],
                [_WAITING_FOR_CAPACITY, "", "ImagePullBackOff: Container 'hermes-bridge' is waiting"],
                1,
            ),
            "dropped, then a refused provision": (
                ["Degraded", DROPPED_READ, "Ready"],
                [_WAITING_FOR_CAPACITY, "", "A2AProvisionFailed: TASKS holds 64 consumers and this configuration needs 71"],
                1,
            ),
            "dropped, then Ready": (["Degraded", DROPPED_READ, "Ready"], [_WAITING_FOR_CAPACITY, "", _ALL_READY], 0),
            "an empty status, then another Degraded": (
                ["Degraded", "", "Degraded"],
                [_WAITING_FOR_CAPACITY, "", "ImagePullBackOff: Container 'hermes-bridge' is waiting"],
                1,
            ),
        }
        for name, (phases, readies, status) in cases.items():
            with self.subTest(name):
                result = run_provision_wait(jobs="", call=self._GATE, phase=phases, ready=readies, unschedulable_attempts=5)
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                self.assertEqual(self._reads(result), 3)
                self.assertIn(f"re-read 1/5 in 0s (Ready condition: {_WAITING_FOR_CAPACITY})", result.stdout)
                self.assertRegex(
                    result.stdout,
                    re.escape("the read of platform-agent after a re-render returned nothing, ")
                    + r"\d+s"
                    + re.escape(f" in; re-read 2/5 in 0s (last Ready condition: {_WAITING_FOR_CAPACITY})"),
                )
                self.assertNotIn("re-read 3/5", result.stdout)
                self.assertNotIn("is unphased", result.stdout)
                if status == 0:
                    self.assertRegex(result.stdout, re.escape("✓ the wait for capacity cleared after 2 re-reads, ") + r"\d+s\n")
                    self.assertIn(f"✓ platform-agent is Ready after a re-render (Ready condition: {_ALL_READY})", result.stdout)
                    self.assertNotIn("ERROR", result.stdout)
                else:
                    self.assertRegex(result.stdout, re.escape("the wait for capacity ended after 2 re-reads, ") + r"\d+s\n")
                    self.assertIn(f"ERROR: platform-agent is {phases[2]} after a re-render; Ready condition: {readies[2]}", result.stdout)
                    self.assertIn("DUMPED", result.stdout)
                    self.assertNotIn("PASSED", result.stdout)

    def test_reads_dropped_to_the_end_of_the_window_fail_on_the_last_one_that_answered(self) -> None:
        result = run_provision_wait(
            jobs="", call=self._GATE, phase=["Degraded", DROPPED_READ], ready=[_WAITING_FOR_CAPACITY, ""], unschedulable_attempts=3
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self._reads(result), 4)
        self.assertIn("re-read 3/3", result.stdout)
        self.assertNotIn("re-read 4/3", result.stdout)
        self.assertRegex(
            result.stdout,
            re.escape("the wait for capacity ended after 3 re-reads, ")
            + r"\d+s"
            + re.escape("; the last read returned nothing, so this is the last one that answered\n"),
        )
        self.assertIn(f"ERROR: platform-agent is Degraded after a re-render; Ready condition: {_WAITING_FOR_CAPACITY}", result.stdout)
        self.assertIn("DUMPED", result.stdout)
        self.assertNotIn("PASSED", result.stdout)

    def test_a_dropped_first_read_is_one_more_poll(self) -> None:
        """One GET reads both the phase and the condition and swallows its
        failure, so a first read the API drops reads back as nothing. That
        is one more poll against the window, as it is mid-wait, never a pass
        as an unphased CR: main's gate made two reads, and a refusal passed
        only if both were dropped. The second read here is the answer."""
        refusal = "A2AProvisionFailed: TASKS holds 64 consumers and this configuration needs 71"
        cases = {
            "dropped, then Degraded with a refused provision": ("Degraded", refusal, 1),
            "dropped, then a refused provision under Ready": ("Ready", refusal, 1),
            "dropped, then another Degraded": ("Degraded", "InvalidGitRepoURL: not this PR's", 1),
            "dropped, then Ready": ("Ready", _ALL_READY, 0),
        }
        for name, (phase, ready, status) in cases.items():
            with self.subTest(name):
                result = run_provision_wait(
                    jobs="", call=self._GATE, phase=[DROPPED_READ, phase], ready=["", ready], unschedulable_attempts=5
                )
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                self.assertEqual(self._reads(result), 2)
                self.assertIn(
                    "the first read of platform-agent after a re-render returned nothing; re-read 1/5 in 0s (no read has answered yet)\n",
                    result.stdout,
                )
                self.assertNotIn("re-read 2/5", result.stdout)
                self.assertNotIn("unphased", result.stdout)
                self.assertNotIn("wait for capacity", result.stdout)
                self.assertRegex(
                    result.stdout, re.escape(f"{'✓ ' if status == 0 else ''}platform-agent answered after 1 reads that returned nothing, ") + r"\d+s\n"
                )
                if status == 0:
                    self.assertIn(f"✓ platform-agent is Ready after a re-render (Ready condition: {_ALL_READY})", result.stdout)
                    self.assertNotIn("ERROR", result.stdout)
                else:
                    self.assertIn(f"ERROR: platform-agent is {phase} after a re-render; Ready condition: {ready}", result.stdout)
                    self.assertIn("DUMPED", result.stdout)
                    self.assertNotIn("PASSED", result.stdout)

    def test_a_window_of_reads_that_all_return_nothing_fails_as_unread(self) -> None:
        """No read answered, so there is no phase or condition to report and
        no last answer to fall back on: the gate fails closed and says the CR
        could not be read, not that it was unphased or Degraded."""
        result = run_provision_wait(jobs="", call=self._GATE, phase=DROPPED_READ, unschedulable_attempts=3)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self._reads(result), 4)
        self.assertIn("the first read of platform-agent after a re-render returned nothing; re-read 1/3 in 0s (no read has answered yet)", result.stdout)
        self.assertRegex(
            result.stdout,
            re.escape("the read of platform-agent after a re-render returned nothing again, ")
            + r"\d+s"
            + re.escape(" in; re-read 3/3 in 0s (no read has answered yet)"),
        )
        self.assertNotIn("re-read 4/3", result.stdout)
        self.assertRegex(
            result.stdout,
            re.escape("ERROR: could not read platform-agent after a re-render: all 4 reads in ")
            + r"\d+s"
            + re.escape(" returned nothing, so there is no phase or Ready condition to judge\n"),
        )
        self.assertNotIn("unphased", result.stdout)
        self.assertNotIn("last Ready condition", result.stdout)
        self.assertNotIn("wait for capacity", result.stdout)
        self.assertIn("--- provisioning Job pod logs ---", result.stdout)
        self.assertIn("DUMPED", result.stdout)
        self.assertNotIn("PASSED", result.stdout)

    def test_a_refused_provision_fails_on_the_first_read(self) -> None:
        refusals = {
            ("Degraded", "A2AProvisionFailed: TASKS holds 64 consumers and this configuration needs 71"),
            ("Ready", "A2AProvisionFailed: TASKS holds 64 consumers and this configuration needs 71"),
            # The reason decides, not words that happen to be in the message.
            ("Degraded", "A2AProvisionFailed: provision pod: 0/2 nodes are available: 2 Insufficient cpu, 2 Insufficient memory."),
        }
        for phase, ready in refusals:
            with self.subTest(phase=phase, ready=ready):
                # A window far longer than the stub's one answer would need,
                # so a wait shows as extra reads, not a pass.
                result = run_provision_wait(jobs="", call=self._GATE, phase=phase, ready=ready, unschedulable_attempts=60)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(self._reads(result), 1)
                self.assertNotIn("re-read", result.stdout)
                self.assertIn(f"ERROR: platform-agent is {phase} after a re-render; Ready condition: {ready}", result.stdout)
                self.assertIn("--- provisioning Job pod logs ---", result.stdout)
                self.assertIn("DUMPED", result.stdout)

    def test_unschedulable_for_what_a_scale_up_cannot_fix_fails_on_the_first_read(self) -> None:
        prefix = "PodUnschedulable: Pod platform-agent-gateway-x cannot be scheduled onto any available node: "
        cannot_fix = {
            "node affinity or selector only": prefix
            + "0/3 nodes are available: 3 node(s) didn't match Pod's node affinity/selector. preemption: 0/3 nodes are available: 3 Preemption is not helpful for scheduling.",
            "an untolerated taint only": prefix
            + "0/3 nodes are available: 3 node(s) had untolerated taint {node.kubernetes.io/not-ready: }. preemption: 0/3 nodes are available: 3 Preemption is not helpful for scheduling.",
            "affinity and taint, no capacity": prefix
            + "0/3 nodes are available: 1 node(s) had untolerated taint {dedicated: infra}, 2 node(s) didn't match Pod's node affinity/selector.",
            "a resource no scale-up of these nodes adds": prefix + "0/2 nodes are available: 2 Insufficient nvidia.com/gpu.",
            "the RuntimeClass sentence": "PodUnschedulable: Pod platform-agent-gateway-x is waiting to be scheduled because no nodes in the cluster match the requested RuntimeClass 'gvisor'. For GKE Standard, enable GKE Sandbox by provisioning a gVisor node pool.",
        }
        for name, ready in cannot_fix.items():
            with self.subTest(name):
                result = run_provision_wait(jobs="", call=self._GATE, phase="Degraded", ready=ready, unschedulable_attempts=60)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(self._reads(result), 1)
                self.assertNotIn("re-read", result.stdout)
                self.assertIn(f"ERROR: platform-agent is Degraded after a re-render; Ready condition: {ready}", result.stdout)
                self.assertIn("DUMPED", result.stdout)

    def test_the_window_is_bounded_and_inside_the_next_gates_rollout_budget(self) -> None:
        consts = constants()
        window = int(consts["MODE_NEXT_UNSCHEDULABLE_ATTEMPTS"]) * int(consts["MODE_NEXT_POLL_SECONDS"])
        self.assertGreater(window, 0)
        self.assertLess(window, int(consts["MODE_NEXT_ROLLOUT_TIMEOUT"].rstrip("s")))

    def test_the_reason_and_message_are_the_operators(self) -> None:
        """The gate matches the reason the operator gives an Unschedulable pod
        and the scheduler message it wraps; a rename there would make the
        wait a silent no-op and #2414 come back."""
        consts = constants()
        controller = text(_CONTROLLER / "platformagent_controller.go")
        self.assertIn(f'reason = "{consts["CR_READY_REASON_POD_UNSCHEDULABLE"]}"', controller)
        self.assertIn('message = fmt.Sprintf("Pod %s cannot be scheduled onto any available node: %s.", pod.Name, cleanMsg)', controller)


# The agent pod _WAITING_FOR_CAPACITY names, as the gate's pod read lists it
# (name, node, phase, deletionTimestamp, tab-separated): unscheduled (no node
# yet), and bound to a node.
_AGENT_POD = "platform-agent-gateway-57ddfbc5bf-25f5x"
_OTHER_POD = "platform-agent-gateway-57ddfbc5bf-9q8rw"
_NODE = "gk3-autopilot-pool-2-1a2b3c4d-x7k9"
_DELETED_AT = "2026-10-06T12:00:00Z"


def _pod(name: str, node: str = "", phase: str = "Pending", deleted: str = "") -> str:
    return f"{name}\t{node}\t{phase}\t{deleted}\n"


_POD_UNSCHEDULED = _pod(_AGENT_POD)
_POD_SCHEDULED = _pod(_AGENT_POD, _NODE)


class CapacityWaitReadsThePodTest(unittest.TestCase):
    """While the gate forgives a capacity PodUnschedulable it also reads the
    agent's pods, once per poll, and hands off to the rollout gate once one
    is bound to a node. The CR cannot be waited on for that: the operator
    watches no Pods, so the scheduler binding the pod moves nothing that
    wakes it, and its status keeps the scheduler's old message until its
    next pass -- the Deployment's status changing when the pod is Ready, or
    a requeue that is fifteen minutes once the provision Job is done. Image
    pulls and the agent's start on a fresh node all ran inside the window on
    that stale text."""

    _GATE = 'gate_cr_not_degraded_fast "a re-render"'

    def _count(self, name: str, result: subprocess.CompletedProcess) -> int:
        return int(re.search(rf"(?:^| ){name}=(\d+)", result.stdout, re.MULTILINE).group(1))

    def _handed_off(self, result: subprocess.CompletedProcess, rereads: int, pod: str = _AGENT_POD) -> None:
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASSED", result.stdout)
        self.assertRegex(
            result.stdout,
            re.escape(f"✓ the wait for capacity handed off after {rereads} re-reads, ")
            + r"\d+s"
            + re.escape(
                f": the agent pod was scheduled on {_NODE}"
                f" ({pod}); the rollout gate decides from here"
                f" (platform-agent still reads Degraded; Ready condition: {_WAITING_FOR_CAPACITY})\n"
            ),
        )
        # A hand-off, not the CR read as healthy.
        self.assertNotIn("✓ platform-agent is", result.stdout)
        self.assertNotIn("cleared", result.stdout)
        self.assertNotIn("ERROR", result.stdout)

    def test_a_scheduled_pod_under_a_stale_condition_hands_off_on_that_poll(self) -> None:
        result = run_provision_wait(
            jobs="", call=self._GATE, phase="Degraded", ready=_WAITING_FOR_CAPACITY, pods=_POD_SCHEDULED, unschedulable_attempts=5
        )
        self._handed_off(result, 0)
        self.assertEqual(self._count("READS", result), 1)
        self.assertEqual(self._count("POD_READS", result), 1)
        self.assertNotIn("re-read 1/", result.stdout)

    def test_a_pod_scheduled_on_the_third_poll_hands_off_then(self) -> None:
        result = run_provision_wait(
            jobs="",
            call=self._GATE,
            phase="Degraded",
            ready=_WAITING_FOR_CAPACITY,
            pods=[_POD_UNSCHEDULED, _POD_UNSCHEDULED, _POD_SCHEDULED],
            unschedulable_attempts=5,
        )
        self._handed_off(result, 2)
        self.assertEqual(self._count("READS", result), 3)
        self.assertEqual(self._count("POD_READS", result), 3)
        self.assertIn("re-read 2/5", result.stdout)
        self.assertNotIn("re-read 3/5", result.stdout)

    def test_an_unbound_pod_listed_first_does_not_hide_a_bound_one(self) -> None:
        """The scan skips a line with no node rather than stopping on it."""
        unbound = _pod(_OTHER_POD)
        result = run_provision_wait(
            jobs="", call=self._GATE, phase="Degraded", ready=_WAITING_FOR_CAPACITY, pods=unbound + _POD_SCHEDULED, unschedulable_attempts=5
        )
        self._handed_off(result, 0)
        self.assertEqual(self._count("POD_READS", result), 1)

    def _no_hand_off(self, pods: str | list[str]) -> None:
        result = run_provision_wait(jobs="", call=self._GATE, phase="Degraded", ready=_WAITING_FOR_CAPACITY, pods=pods, unschedulable_attempts=3)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self._count("POD_READS", result), 4)
        self.assertIn("the wait for capacity ended after 3 re-reads", result.stdout)
        self.assertIn(f"ERROR: platform-agent is Degraded after a re-render; Ready condition: {_WAITING_FOR_CAPACITY}", result.stdout)
        self.assertNotIn("handed off", result.stdout)
        self.assertNotIn("PASSED", result.stdout)

    def test_a_terminal_bound_pod_beside_the_pending_one_does_not_hand_off(self) -> None:
        """An evicted or admission-rejected agent pod keeps its node and sits
        under the label until pod GC; Recreate does not wait for it. It is
        not the pod the wait is about, so the gate keeps polling."""
        for phase in ("Failed", "Succeeded"):
            with self.subTest(f"an old {phase} pod listed first"):
                self._no_hand_off(_pod(_OTHER_POD, _NODE, phase) + _POD_UNSCHEDULED)
            with self.subTest(f"the named pod {phase} on its node, its replacement pending"):
                # The condition still names the pod the kubelet rejected
                # until the operator's next pass.
                self._no_hand_off(_pod(_AGENT_POD, _NODE, phase) + _pod(_OTHER_POD))

    def test_a_terminating_bound_pod_does_not_hand_off(self) -> None:
        for name, pods in {
            "the named pod, alone": _pod(_AGENT_POD, _NODE, "Running", _DELETED_AT),
            "the named pod, its replacement pending": _pod(_AGENT_POD, _NODE, "Running", _DELETED_AT) + _pod(_OTHER_POD),
            "another pod, the named one pending": _pod(_OTHER_POD, _NODE, "Running", _DELETED_AT) + _POD_UNSCHEDULED,
        }.items():
            with self.subTest(name):
                self._no_hand_off(pods)

    def test_the_named_pod_becoming_bound_hands_off_and_the_line_names_it(self) -> None:
        """The condition names a pod; while it is listed and live, the gate
        decides on it alone, not on another bound pod listed before it."""
        other_bound = _pod(_OTHER_POD, _NODE, "Running")
        result = run_provision_wait(
            jobs="",
            call=self._GATE,
            phase="Degraded",
            ready=_WAITING_FOR_CAPACITY,
            pods=[other_bound + _POD_UNSCHEDULED, other_bound + _POD_SCHEDULED],
            unschedulable_attempts=5,
        )
        self._handed_off(result, 1)
        self.assertEqual(self._count("POD_READS", result), 2)
        self.assertNotIn(f"({_OTHER_POD})", result.stdout)

    def test_a_named_pod_no_longer_listed_falls_back_to_a_live_bound_pod(self) -> None:
        result = run_provision_wait(
            jobs="",
            call=self._GATE,
            phase="Degraded",
            ready=_WAITING_FOR_CAPACITY,
            pods=_pod(_AGENT_POD, _NODE, "Failed") + _pod(_OTHER_POD, _NODE, "Running"),
            unschedulable_attempts=5,
        )
        self._handed_off(result, 0, pod=_OTHER_POD)

    def test_the_pod_read_is_one_call_with_phase_and_deletion(self) -> None:
        gate = shell_function("gate_cr_not_degraded")
        self.assertEqual(gate.count("kubectl get pods"), 1)
        self.assertIn(
            """jsonpath='{range .items[*]}{.metadata.name}{"\\t"}{.spec.nodeName}{"\\t"}{.status.phase}{"\\t"}{.metadata.deletionTimestamp}{"\\n"}{end}'""",
            gate,
        )

    def test_a_pod_never_scheduled_fails_at_the_end_of_the_window_as_before(self) -> None:
        for name, pods in {"unscheduled throughout": _POD_UNSCHEDULED, "no agent pod listed": ""}.items():
            with self.subTest(name):
                result = run_provision_wait(
                    jobs="", call=self._GATE, phase="Degraded", ready=_WAITING_FOR_CAPACITY, pods=pods, unschedulable_attempts=3
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(self._count("READS", result), 4)
                # Every poll read the pod, the window's last included.
                self.assertEqual(self._count("POD_READS", result), 4)
                self.assertIn("re-read 3/3", result.stdout)
                self.assertIn("the wait for capacity ended after 3 re-reads", result.stdout)
                self.assertIn(f"ERROR: platform-agent is Degraded after a re-render; Ready condition: {_WAITING_FOR_CAPACITY}", result.stdout)
                self.assertIn("DUMPED", result.stdout)
                self.assertNotIn("handed off", result.stdout)
                self.assertNotIn("PASSED", result.stdout)

    def test_a_dropped_pod_read_is_one_more_poll(self) -> None:
        result = run_provision_wait(
            jobs="",
            call=self._GATE,
            phase="Degraded",
            ready=_WAITING_FOR_CAPACITY,
            pods=[DROPPED_READ, _POD_SCHEDULED],
            unschedulable_attempts=5,
        )
        self._handed_off(result, 1)
        self.assertEqual(self._count("READS", result), 2)
        self.assertEqual(self._count("POD_READS", result), 2)
        self.assertIn("re-read 1/5", result.stdout)
        # And dropped to the end of the window, the gate fails closed.
        result = run_provision_wait(
            jobs="", call=self._GATE, phase="Degraded", ready=_WAITING_FOR_CAPACITY, pods=DROPPED_READ, unschedulable_attempts=3
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self._count("POD_READS", result), 4)
        self.assertIn(f"ERROR: platform-agent is Degraded after a re-render; Ready condition: {_WAITING_FOR_CAPACITY}", result.stdout)
        self.assertNotIn("handed off", result.stdout)

    def test_a_condition_about_another_workloads_pod_is_not_handed_off_by_the_agents(self) -> None:
        """The rollout gate the hand-off leads to is the agent Deployment's,
        so only a condition about an agent pod is handed off on one. The
        operator scans the A2A gateway, the sandbox and the proxy pods too."""
        other = _WAITING_FOR_CAPACITY.replace(_AGENT_POD, "platform-agent-a2a-gateway-6c9f7d8b5-q2wzn")
        result = run_provision_wait(jobs="", call=self._GATE, phase="Degraded", ready=other, pods=_POD_SCHEDULED, unschedulable_attempts=3)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self._count("READS", result), 4)
        self.assertEqual(self._count("POD_READS", result), 0)
        self.assertIn(f"ERROR: platform-agent is Degraded after a re-render; Ready condition: {other}", result.stdout)
        self.assertNotIn("handed off", result.stdout)

    def test_the_pod_read_is_the_operators_selector_for_the_agent_pod(self) -> None:
        """The stub answers only `-l app=platform-agent-gateway`; this pins
        that to what the operator lists the agent's pods by when it writes
        PodUnschedulable, and to the Deployment the rollout gate waits on."""
        consts = constants()
        self.assertEqual(consts["AGENT_DEPLOYMENT_NAME"], "${PLATFORM_AGENT_CR_NAME}-gateway")
        controller = text(_CONTROLLER / "platformagent_controller.go")
        scan = controller[controller.index("func (r *PlatformAgentReconciler) getDeploymentStatusDetails(") :]
        self.assertIn('{"app": agent.Name + "-gateway"},', scan[: scan.index("pods := make(")])
        self.assertIn('-l "app=${AGENT_DEPLOYMENT_NAME}"', shell_function("gate_cr_not_degraded"))


class RenderedBridgeTest(unittest.TestCase):
    """The bridge is the operator's (#2592): the deploy declares no sidecar
    and hands the operator the three settings instead. What the rendered
    container carries -- the agent's env, mounts, securityContext and
    resources, minus the bus token and the agent's bus identity, plus the
    bridge's own env -- is the operator's to pin, and
    k8s-operator/internal/controller/platformagent_a2a_bridge_test.go does
    (TestANextInstallWithNoDeclaredBridgeGetsOne, and the env copy entry by
    entry in TestTheRenderedBridgeCarriesTheAgentsEnvExceptTheDroppedNames).
    What is pinned here is the
    hand-off: nothing in the deploy writes spec.deployment.sidecars, and the
    operator renders a container under the name the log gate reads."""

    def test_the_deploy_declares_no_sidecar(self) -> None:
        code = [line for line in text(_CI_DEPLOY).splitlines() if not line.lstrip().startswith("#")]
        for line in code:
            with self.subTest(line=line):
                self.assertNotIn("sidecars", line)

    def test_the_operator_renders_the_container_the_log_gate_reads(self) -> None:
        consts = constants()
        bridge_go = text(_A2A_BRIDGE)
        self.assertEqual(consts["BRIDGE_SIDECAR_NAME"], go_constant(_A2A_BRIDGE, "a2aBridgeContainerName"))
        self.assertIn("Name:            a2aBridgeContainerName,", bridge_go)
        self.assertIn("Image:           a2aBridgeImage(agentContainer.Image),", bridge_go)
        self.assertIn('-c "${BRIDGE_SIDECAR_NAME}"', lifted(*_MODE_SECTION))


class BridgeImageBuildTest(unittest.TestCase):
    def test_the_dockerfile_is_the_bridge_binary_on_the_distroless_base(self) -> None:
        dockerfile = text(_BRIDGE_DOCKERFILE)
        # Not built from the agent image any more: no argument for it, and two
        # FROM lines only, the builder and the distroless runtime.
        self.assertNotIn("ARG PLATFORM_AGENT_IMAGE", dockerfile)
        self.assertEqual(
            re.findall(r"(?m)^FROM .*$", dockerfile),
            ["FROM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS build", "FROM ${DISTROLESS_IMAGE}:${DISTROLESS_VERSION}"],
        )
        self.assertRegex(dockerfile, r"(?m)^ARG DISTROLESS_IMAGE=gcr\.io/distroless/static$")
        self.assertIn('go build -trimpath -ldflags="-s -w" -o /out/hermes-bridge ./cmd/hermes-bridge', dockerfile)
        # At the path the image always had it, for a declared sidecar's `command`.
        self.assertIn("COPY --from=build /out/hermes-bridge /usr/local/bin/hermes-bridge", dockerfile)
        # The binary is the ENTRYPOINT: there is no shell for an entrypoint
        # script, and the operator renders the container with no command.
        self.assertRegex(dockerfile, r'(?m)^ENTRYPOINT \["/usr/local/bin/hermes-bridge"\]$')
        self.assertNotRegex(dockerfile, r"(?m)^CMD")
        # The pod runs the container as the agent's uid, which cannot enter the
        # base image's home directory, and the operator sets no workingDir.
        self.assertRegex(dockerfile, r"(?m)^WORKDIR /$")
        render = text(_A2A_BRIDGE)
        render = render[render.index("func buildA2ABridgeContainer") :]
        render = render[: render.index("\n}\n")]
        self.assertNotIn("Command:", render, "the image's ENTRYPOINT starts the bridge; the operator sets no command")
        self.assertNotIn("WorkingDir:", render)

    def test_the_inventory_check_pins_its_builder_and_the_inventory_carries_it(self) -> None:
        script = text(_INVENTORY_CHECK)
        # The go-directive call site is pinned by test_check_image_inventory_go_directive.
        self.assertIn("check_base_image golang a2a/Dockerfile.hermes-bridge GOLANG_IMAGE GOLANG_VERSION", script)
        # The bridge is release surface: a first-party entry the release
        # workflow publishes, whose override is the one the operator reads
        # when it renders the bridge (#2592), and whose compiled name the
        # inventory check holds.
        self.assertIn(
            "check_compiled_image_name hermes-bridge k8s-operator/internal/controller/platformagent_a2a_bridge.go a2aBridgeImageName",
            script,
        )
        inventory = json.loads(text(_REPO_ROOT / "images.json"))
        by_name = {image["name"]: image for image in inventory["images"]}
        self.assertIn("hermes-bridge", by_name)
        bridge = by_name["hermes-bridge"]
        self.assertEqual(bridge["origin"], "first-party")
        self.assertEqual(bridge["tagPolicy"], "release")
        self.assertEqual(bridge["override"], go_constant(_A2A_BRIDGE, "a2aBridgeImageEnvVar"))
        for name, override in (
            ("a2a-gateway", "A2A_GATEWAY_IMAGE"),
            ("a2a-worker", "A2A_WORKER_IMAGE"),
            ("a2a-authcallout", "A2A_CALLOUT_IMAGE"),
            ("a2a-verifier", "A2A_VERIFIER_IMAGE"),
            ("a2a-tools", "A2A_TOOLS_IMAGE"),
            ("a2a-dispatcher", "A2A_DISPATCHER_IMAGE"),
            ("hermes-bridge", "A2A_BRIDGE_IMAGE"),
        ):
            self.assertEqual(by_name[name]["override"], override)
            self.assertEqual(by_name[name]["tagPolicy"], "release")

    def test_the_a2a_step_starts_at_once_and_builds_the_seven_in_order(self) -> None:
        """The seven A2A images do not depend on the platform image, so their
        step must not queue behind it."""
        self.assertEqual(build_step("a2a")["waitFor"], ["-"])
        result = run_build_step("a2a", next_stack_substitutions(), 'docker() { echo "docker $*"; }')
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = []
        for suffix, image in zip(_A2A_DOCKERFILE_SUFFIXES, (*_A2A_IMAGES[:5], "a2a-dispatcher", "a2a-teams-inbound"), strict=True):
            uri = f"{_AR_REPO}/{image}:{_TAG}"
            # The worker's Dockerfile copies the credential broker's shim client
            # from agents/platform/scripts, so it builds from the repository
            # root and takes KUBE_AGENTS_VERSION for mcp-relay User-Agent; the
            # gateway and the callout stay on the a2a/ module root.
            context = "." if suffix == "worker" else "a2a"
            extra = f" --build-arg KUBE_AGENTS_VERSION={_KUBE_AGENTS_VERSION}" if suffix == "worker" else ""
            expected.append(f"docker build --platform linux/amd64 -t {uri} -f a2a/Dockerfile.{suffix} --build-arg GOLANG_IMAGE={_DOCKER_HUB_MIRROR}/library/golang --build-arg UBUNTU_IMAGE={_DOCKER_HUB_MIRROR}/library/ubuntu{extra} {context}")
            expected.append(f"docker push {uri}")
        # The cluster persona, from its own directory, as the ghcr workflow builds it.
        uri = f"{_AR_REPO}/persona-cluster:{_TAG}"
        expected.append(f"docker build --platform linux/amd64 -t {uri} -f a2a/Dockerfile.persona-cluster --build-arg GOLANG_IMAGE={_DOCKER_HUB_MIRROR}/library/golang --build-arg UBUNTU_IMAGE={_DOCKER_HUB_MIRROR}/library/ubuntu agents/cluster/persona")
        expected.append(f"docker push {uri}")
        # The tse persona, the same way (#3842).
        uri = f"{_AR_REPO}/persona-tse:{_TAG}"
        expected.append(f"docker build --platform linux/amd64 -t {uri} -f a2a/Dockerfile.persona-tse --build-arg GOLANG_IMAGE={_DOCKER_HUB_MIRROR}/library/golang --build-arg UBUNTU_IMAGE={_DOCKER_HUB_MIRROR}/library/ubuntu agents/tse/persona")
        expected.append(f"docker push {uri}")
        # The fleet-audit persona, the same way (#5623).
        uri = f"{_AR_REPO}/persona-fleet-audit:{_TAG}"
        expected.append(f"docker build --platform linux/amd64 -t {uri} -f a2a/Dockerfile.persona-fleet-audit --build-arg GOLANG_IMAGE={_DOCKER_HUB_MIRROR}/library/golang --build-arg UBUNTU_IMAGE={_DOCKER_HUB_MIRROR}/library/ubuntu agents/fleet-audit/persona")
        expected.append(f"docker push {uri}")
        # The fleet-audit-project persona, the same way (#6667).
        uri = f"{_AR_REPO}/persona-fleet-audit-project:{_TAG}"
        expected.append(f"docker build --platform linux/amd64 -t {uri} -f a2a/Dockerfile.persona-fleet-audit-project --build-arg GOLANG_IMAGE={_DOCKER_HUB_MIRROR}/library/golang --build-arg UBUNTU_IMAGE={_DOCKER_HUB_MIRROR}/library/ubuntu agents/fleet-audit-project/persona")
        expected.append(f"docker push {uri}")
        # The helpers persona, the same way (#5622).
        uri = f"{_AR_REPO}/persona-helpers:{_TAG}"
        expected.append(f"docker build --platform linux/amd64 -t {uri} -f a2a/Dockerfile.persona-helpers --build-arg GOLANG_IMAGE={_DOCKER_HUB_MIRROR}/library/golang --build-arg UBUNTU_IMAGE={_DOCKER_HUB_MIRROR}/library/ubuntu agents/helpers/persona")
        expected.append(f"docker push {uri}")
        # The helpers-cluster persona, the same way (#5622).
        uri = f"{_AR_REPO}/persona-helpers-cluster:{_TAG}"
        expected.append(f"docker build --platform linux/amd64 -t {uri} -f a2a/Dockerfile.persona-helpers-cluster --build-arg GOLANG_IMAGE={_DOCKER_HUB_MIRROR}/library/golang --build-arg UBUNTU_IMAGE={_DOCKER_HUB_MIRROR}/library/ubuntu agents/helpers-cluster/persona")
        expected.append(f"docker push {uri}")
        # The project planner persona, the same way (#8279).
        uri = f"{_AR_REPO}/persona-project-planner:{_TAG}"
        expected.append(f"docker build --platform linux/amd64 -t {uri} -f a2a/Dockerfile.persona-project-planner --build-arg GOLANG_IMAGE={_DOCKER_HUB_MIRROR}/library/golang --build-arg UBUNTU_IMAGE={_DOCKER_HUB_MIRROR}/library/ubuntu agents/project-planner/persona")
        expected.append(f"docker push {uri}")
        self.assertEqual(result.stdout.splitlines(), expected)

    def test_the_bridge_step_builds_the_bridge_without_the_platform_image(self) -> None:
        """The bridge is the bridge binary on a distroless base, so its step no
        longer waits for the platform image or takes it as its base."""
        self.assertEqual(build_step("a2a-bridge")["waitFor"], ["a2a"])
        result = run_build_step("a2a-bridge", next_stack_substitutions(), 'docker() { echo "docker $*"; }')
        self.assertEqual(result.returncode, 0, result.stderr)
        uri = f"{_AR_REPO}/hermes-bridge:{_TAG}"
        self.assertEqual(
            result.stdout.splitlines(),
            [
                f"docker build --platform linux/amd64 -t {uri}"
                f" --build-arg GOLANG_IMAGE={_DOCKER_HUB_MIRROR}/library/golang -f a2a/Dockerfile.hermes-bridge a2a",
                f"docker push {uri}",
            ],
        )



class CrStatusReportTest(unittest.TestCase):
    """report_cr_status: the agent's full status, which names the model the
    install serves, goes to the job's artifacts; the job log, which Prow
    streams to anyone while a run is in progress, gets the phase and the
    Ready condition only."""

    def test_the_log_line_names_no_model_and_the_artifact_holds_the_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = run_bash(
                "\n".join(
                    [
                        f'export ARTIFACTS="{tmp}/artifacts"',
                        'export NAMESPACE="kubeagents-system"',
                        'PLATFORM_AGENT_CR_NAME="platform-agent"',
                        "kubectl() {",
                        '  case "$*" in',
                        '    *"-o yaml"*) printf "status:\\n  phase: Running\\n  inference:\\n    model: secret-model-name\\n    provider: vertex_ai\\n" ;;',
                        '    *jsonpath*) printf "Running\\tAgentReady: the agent is up" ;;',
                        "  esac",
                        "}",
                        lifted_block("readonly DEPLOY_ARTIFACT_DIR=", "readonly CR_PHASE_READY_JSONPATH", "the artifact dir and status constants"),
                        shell_function("report_cr_status"),
                        'report_cr_status "probe"',
                    ]
                )
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("secret-model-name", result.stdout + result.stderr)
            self.assertIn("Running", result.stdout)
            self.assertIn("AgentReady", result.stdout)
            artifact = pathlib.Path(tmp) / "artifacts" / "platformagent-status-probe.yaml"
            self.assertTrue(artifact.exists(), result.stdout)
            self.assertIn("secret-model-name", artifact.read_text())


def _front_door_record(tmp: str) -> str:
    return pathlib.Path(tmp, "front-door.txt").read_text(encoding="utf-8")


def verify_front_door_run(
    asked: str, rendered: str | None, tmp: str, fail_first: int = 0, empty_first: int = 0, warn: bool = False
) -> subprocess.CompletedProcess:
    """ci-deploy's verify_front_door over a stub kubectl. The stub answers
    only the read the function should make (the gateway Deployment, in the
    namespace, filtered to A2A_DEFAULT_ADDRESSEE), failing its first
    `fail_first` calls, and renders `rendered` (None: every read fails)."""
    answer = "return 1" if rendered is None else f'printf "\\n{rendered}\\n"'
    stub = "\n".join(
        [
            # kubectl runs in a command substitution (a subshell), so the
            # call count lives in a file.
            f'_calls_file="{tmp}/kubectl-calls"; : >"${{_calls_file}}"',
            "kubectl() {",
            '  case "$*" in',
            '    *"get deployment/platform-agent-a2a-gateway -n kubeagents-system"*\'@.name=="A2A_DEFAULT_ADDRESSEE"\'*) ;;',
            '    *) echo "unexpected kubectl call: $*" >&2; return 2 ;;',
            "  esac",
            '  echo x >>"${_calls_file}"',
            f'  if [ "$(wc -l <"${{_calls_file}}")" -le {fail_first} ]; then echo "connection refused" >&2; return 1; fi',
            f'  if [ "$(wc -l <"${{_calls_file}}")" -le {fail_first + empty_first} ]; then return 0; fi',
            # A warning on stderr, as a version skew or an auth plugin prints
            # on a read that still succeeds.
            '  echo "W1123 20:10:09 memcache.go:265] couldn\'t get current server API group list" >&2' if warn else "  :",
            f"  {answer}",
            "}",
            "sleep() { :; }",
        ]
    )
    return run_bash(
        "\n".join(
            [
                stub,
                f'EVAL_FRONT_DOOR="{asked}"',
                'PLATFORM_AGENT_CR_NAME="platform-agent"',
                'NAMESPACE="kubeagents-system"',
                "BRIDGE_TEMPLATE_READ_ATTEMPTS=3",
                "MODE_NEXT_POLL_SECONDS=0",
                f'DEPLOY_ARTIFACT_DIR="{tmp}"',
                lifted_to_line("verify_front_door() {", "}", "verify_front_door"),
                "verify_front_door",
            ]
        )
    )


class FrontDoorVerifiedTest(unittest.TestCase):
    """#6942: the deploy checks the route the install resolved against
    EVAL_FRONT_DOOR, records both, and fails on a mismatch, so a run that asked
    for session but routes plain turns to platform never grades as the
    session run."""

    def test_a_matching_route_passes_and_records_both(self) -> None:
        for route in ("platform", "session"):
            with self.subTest(route=route), tempfile.TemporaryDirectory() as tmp:
                result = verify_front_door_run(route, route, tmp)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(_front_door_record(tmp), f"requested={route}\nresolved={route}\n")

    def test_a_route_the_install_resolved_differently_fails_the_deploy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = verify_front_door_run("session", "platform", tmp)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("asked for session, but the install resolved platform", result.stderr)
            self.assertEqual(_front_door_record(tmp), "requested=session\nresolved=platform\n")

    def test_a_read_that_fails_once_is_retried(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = verify_front_door_run("session", "session", tmp, fail_first=1)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("attempt 1 of 3", result.stderr)
            self.assertIn("connection refused", result.stderr)
            self.assertEqual(_front_door_record(tmp), "requested=session\nresolved=session\n")

    def test_a_warning_on_a_good_read_is_not_the_route(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = verify_front_door_run("session", "session", tmp, warn=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(_front_door_record(tmp), "requested=session\nresolved=session\n")

    def test_an_empty_read_is_retried(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = verify_front_door_run("platform", "platform", tmp, empty_first=2)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("has no A2A_DEFAULT_ADDRESSEE yet (attempt 2 of 3)", result.stderr)
            self.assertEqual(_front_door_record(tmp), "requested=platform\nresolved=platform\n")

    def test_an_unreadable_route_fails_the_deploy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = verify_front_door_run("session", None, tmp)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("could not read A2A_DEFAULT_ADDRESSEE", result.stderr)
            self.assertIn("attempt 3 of 3", result.stderr)
            self.assertIn("resolved=unknown", _front_door_record(tmp))

    def test_the_deploy_fails_on_it_after_the_gates(self) -> None:
        deploy = text(_CI_DEPLOY)
        call = deploy.index("if ! verify_front_door; then")
        self.assertLess(deploy.index("\ngate_web_console\n"), call)
        self.assertIn("exit 1", deploy[call : deploy.index("\nfi\n", call)])


if __name__ == "__main__":
    unittest.main()

