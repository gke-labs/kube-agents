"""dev_rebuild_agent.sh reports a refused image update, takes the default agent on a closed stdin,
builds the four images that go under one dev tag, pins the shell sandbox on the PlatformAgent, and
clears that pin with --clear-sandbox-pin."""

import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

import yaml

REPO = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = pathlib.Path("scripts/dev/dev_rebuild_agent.sh")
# The script sources ../installer/common.sh, keeps its state beside it and reads tags.env and
# install.defaults.env from the repository root, so the pieces travel together into a scratch root.
COPIED_TREES = ("scripts/installer", "scripts/dev")
COPIED_FILES = ("install.defaults.env", "tags.env")
VARS_FILE = pathlib.Path("scripts/installer/vars.sh")
RUN_TIMEOUT_SECONDS = 60
SUCCESS_LINE = "Redeployment triggered successfully"
STEP_FAILED_LINE = "Failed to execute step: 4. Trigger Redeployment in GKE"
REGISTRY = "us-east4-docker.pkg.dev/dev-project/kube-agents"
BRIDGE_DOCKERFILE = "a2a/Dockerfile.hermes-bridge"
BRIDGE_BUILD_CONFIG = "scripts/dev/cloudbuild-hermes-bridge.yaml"
SANDBOX_DOCKERFILE = "deploy/sandbox/Dockerfile"
SANDBOX_BUILD_CONFIG = "deploy/sandbox/cloudbuild.yaml"
SANDBOX_PIN_FIELD = "spec.harness.experimental.shellSandbox.image"
CR_RESOURCE = "platformagents.kubeagents.x-k8s.io"
# An image lookup whose reference holds $STUB_GCLOUD_MISSING answers as Artifact Registry does for
# a missing image; every other lookup prints nothing, which the image check reads as "not checked".
STUB_GCLOUD = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$GCLOUD_CALLS"
printf 'gcloud %s\\n' "$*" >> "$ALL_CALLS"
case "$*" in
  "config get-value project"*) echo "dev-project" ;;
  "artifacts docker images describe "*)
    if [ -n "${STUB_GCLOUD_MISSING:-}" ]; then
      case "$5" in *"$STUB_GCLOUD_MISSING"*) echo "ERROR: NOT_FOUND: $5" >&2; exit 1 ;; esac
    fi ;;
esac
exit 0
"""
# No CRD unless STUB_WITH_CRD=1, so by default the Deployment path is the only one that moves the
# image; `set image` answers with the exit code the test chooses. With the CRD, the PlatformAgent
# list is $STUB_CRS (one `ns:name[:pin]` per line); the sandbox StatefulSet's template answers
# with the next line of $STUB_STS_IMAGES on each read (the last one repeats) or, when that is
# unset, with the sandbox image of the last merge patch, as an operator that has reconciled it;
# its pod answers with $STUB_POD_IMAGE, or the template's answer when unset.
STUB_KUBECTL = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$KUBECTL_CALLS"
printf 'kubectl %s\\n' "$*" >> "$ALL_CALLS"
case "$*" in
  "config current-context"*) echo "${STUB_CONTEXT:-gke_dev-project_us-east4_dev-cluster}" ;;
  "get crd"*) [ "${STUB_WITH_CRD:-0}" -eq 1 ] || exit 1 ;;
  "patch "*"--type=json"*)
    if [ "${STUB_JSON_PATCH_EXIT:-0}" -ne 0 ]; then
      echo 'Error from server (Forbidden): platformagents is forbidden' >&2
      exit "$STUB_JSON_PATCH_EXIT"
    fi ;;
  "get platformagents.kubeagents.x-k8s.io -A"*) printf '%b\\n' "${STUB_CRS:-}" ;;
  "get statefulset "*)
    if [ -n "${STUB_STS_IMAGES:-}" ]; then
      reads=$(grep -c '^get statefulset ' "$KUBECTL_CALLS")
      printf '%b\\n' "$STUB_STS_IMAGES" | sed -n "${reads}p;\\$p" | head -n 1
    else
      grep -o '"shellSandbox":{"image":"[^"]*"' "$KUBECTL_CALLS" | tail -n 1 | sed 's/.*"image":"//; s/"$//'
    fi ;;
  "get pod "*)
    if [ -n "${STUB_POD_IMAGE:-}" ]; then
      printf '%s\\n' "$STUB_POD_IMAGE"
    elif [ -n "${STUB_STS_IMAGES:-}" ]; then
      printf '%b\\n' "$STUB_STS_IMAGES" | tail -n 1
    else
      grep -o '"shellSandbox":{"image":"[^"]*"' "$KUBECTL_CALLS" | tail -n 1 | sed 's/.*"image":"//; s/"$//'
    fi ;;
  "get deployments -A"*)
    echo "kubeagents-system:platform-agent-gateway"
    [ "${STUB_WITH_CALLOUT:-0}" -eq 1 ] && echo "kubeagents-system:platform-agent-a2a-callout" ;;
  "get deployment "*)
    if [ "${STUB_GET_DEPLOYMENT_EXIT:-0}" -ne 0 ]; then
      echo 'Error from server (Forbidden): deployments.apps "platform-agent-gateway" is forbidden' >&2
      exit "$STUB_GET_DEPLOYMENT_EXIT"
    fi
    case "$3" in
      platform-agent-gateway) printf 'agent-api-auth\\nplatform-agent\\n' ;;
      platform-agent-a2a-callout) printf 'callout\\n' ;;
    esac ;;
  "set image"*)
    if [ "${STUB_SET_IMAGE_EXIT:-0}" -ne 0 ]; then
      echo 'Error from server (Forbidden): deployments.apps "platform-agent-gateway" is forbidden' >&2
      exit "$STUB_SET_IMAGE_EXIT"
    fi
    # Refuse a container the Deployment does not have, as kubectl does.
    case "$3" in
      deployment/platform-agent-gateway) have=" agent-api-auth platform-agent " ;;
      deployment/platform-agent-a2a-callout) have=" callout " ;;
      *) have=" " ;;
    esac
    for update in "${@:6}"; do
      case "$have" in
        *" ${update%%=*} "*) ;;
        *) echo "error: unable to find container named \"${update%%=*}\"" >&2; exit 1 ;;
      esac
    done ;;
esac
exit 0
"""
# Records each call. A call that holds $STUB_DOCKER_FAIL_ON fails; every other one succeeds.
STUB_DOCKER = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$DOCKER_CALLS"
if [ -n "${STUB_DOCKER_FAIL_ON:-}" ]; then
  case "$*" in *"$STUB_DOCKER_FAIL_ON"*) exit 1 ;; esac
fi
exit 0
"""
# `sleep` records its call and returns at once, so a wait that never ends runs out in no time.
STUB_SLEEP = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$SLEEP_CALLS"
exit 0
"""
WORKER_POOL = "projects/dev-project/locations/us-east4/workerPools/dev-pool"
STEP_BUILD_FAILED_LINE = "Failed to execute step: 2. Build & Push Agent Image"


def substitutions(call: str) -> dict[str, str]:
    """The `--substitutions` of one recorded `gcloud builds submit` call."""
    [word] = [word for word in call.split() if word.startswith("--substitutions=")]
    return dict(pair.split("=", 1) for pair in word.split("=", 1)[1].split(","))


class DevRebuildAgentReportsTest(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="dev-rebuild-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        for tree in COPIED_TREES:
            shutil.copytree(REPO / tree, self.root / tree)
        for name in COPIED_FILES:
            shutil.copy(REPO / name, self.root / name)
        (self.root / VARS_FILE).unlink(missing_ok=True)
        stub_bin = self.root / "bin"
        stub_bin.mkdir()
        for name, text in (("gcloud", STUB_GCLOUD), ("kubectl", STUB_KUBECTL), ("docker", STUB_DOCKER), ("sleep", STUB_SLEEP)):
            stub = stub_bin / name
            stub.write_text(text)
            stub.chmod(0o755)
        self.calls = self.root / "kubectl-calls.log"
        self.gcloud_calls = self.root / "gcloud-calls.log"
        self.docker_calls = self.root / "docker-calls.log"
        self.sleep_calls = self.root / "sleep-calls.log"
        self.all_calls = self.root / "all-calls.log"
        self.env = {
            **{k: v for k, v in os.environ.items() if k in ("TMPDIR", "LANG", "LC_ALL")},
            "PATH": f"{stub_bin}:/usr/bin:/bin",
            "HOME": str(self.root),
            "PROJECT_ID": "dev-project",
            "REGION": "us-east4",
            "CLUSTER_NAME": "dev-cluster",
            "KUBECTL_CALLS": str(self.calls),
            "GCLOUD_CALLS": str(self.gcloud_calls),
            "DOCKER_CALLS": str(self.docker_calls),
            "SLEEP_CALLS": str(self.sleep_calls),
            "ALL_CALLS": str(self.all_calls),
        }

    def run_script(self, *args, set_image_exit=0, with_callout=False, get_deployment_exit=0, extra_env=None):
        env = {
            **self.env,
            **(extra_env or {}),
            "STUB_SET_IMAGE_EXIT": str(set_image_exit),
            "STUB_WITH_CALLOUT": str(int(with_callout)),
            "STUB_GET_DEPLOYMENT_EXIT": str(get_deployment_exit),
        }
        return subprocess.run(
            ["bash", str(self.root / SCRIPT), *args],
            cwd=self.root, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=RUN_TIMEOUT_SECONDS,
        )

    def test_a_refused_image_update_fails_the_step_instead_of_reporting_success(self):
        proc = self.run_script("platform", set_image_exit=1)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("is forbidden", proc.stderr)
        self.assertIn(STEP_FAILED_LINE, proc.stdout + proc.stderr)
        self.assertNotIn(SUCCESS_LINE, proc.stdout)

    def test_an_accepted_image_update_still_reports_success(self):
        proc = self.run_script("platform")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(SUCCESS_LINE, proc.stdout)
        [call] = [call for call in self.calls.read_text().splitlines() if call.startswith("set image")]
        words = call.split()
        self.assertEqual(words[:4], ["set", "image", "deployment/platform-agent-gateway", "-n"])
        self.assertEqual([word.split("=")[0] for word in words[5:]], ["platform-agent", "agent-api-auth"], call)

    def test_a_deployment_with_none_of_our_containers_is_skipped_not_failed(self):
        proc = self.run_script("platform", with_callout=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("skipping", proc.stdout)
        self.assertIn(SUCCESS_LINE, proc.stdout)
        set_image_calls = [call for call in self.calls.read_text().splitlines() if call.startswith("set image")]
        self.assertEqual([call.split()[2] for call in set_image_calls], ["deployment/platform-agent-gateway"])

    def test_a_failed_read_of_a_deployments_containers_fails_the_step_instead_of_skipping(self):
        proc = self.run_script("platform", get_deployment_exit=1)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("is forbidden", proc.stderr)
        self.assertIn(STEP_FAILED_LINE, proc.stdout + proc.stderr)
        self.assertNotIn("skipping", proc.stdout)
        self.assertNotIn(SUCCESS_LINE, proc.stdout)

    def test_a_closed_stdin_takes_the_default_agent_instead_of_dying_at_the_prompt(self):
        proc = self.run_script()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(SUCCESS_LINE, proc.stdout)

    def deployed_agent_image(self) -> str:
        """The agent image that the script put on the Deployment: what the bridge must match."""
        [call] = [call for call in self.calls.read_text().splitlines() if call.startswith("set image")]
        [image] = [word.split("=", 1)[1] for word in call.split() if word.startswith("platform-agent=")]
        return image

    def test_the_cloud_build_path_builds_the_bridge_from_the_agent_image_it_just_built(self):
        proc = self.run_script("platform")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        builds = [call for call in self.gcloud_calls.read_text().splitlines() if call.startswith("builds submit")]
        self.assertEqual(len(builds), 4, builds)
        agent, proxy, bridge, sandbox = (substitutions(call) for call in builds)
        self.assertEqual(agent["_TARGET"], "platform")
        self.assertEqual(proxy["_TARGET"], "credential-proxy")
        self.assertIn(f"--config={BRIDGE_BUILD_CONFIG}", builds[2].split())
        agent_uri = self.deployed_agent_image()
        tag = agent_uri.rsplit(":", 1)[1]
        self.assertEqual(agent_uri, f"{REGISTRY}/platform-agent:{tag}")
        self.assertEqual(agent["_IMAGE_URI"], agent_uri)
        # The operator takes the bridge from the deployed agent image: same path, same tag.
        self.assertEqual(bridge, {"_BRIDGE_URI": f"{REGISTRY}/hermes-bridge:{tag}"})
        self.assertIn(f"{REGISTRY}/hermes-bridge:{tag}", proc.stdout)
        # The sandbox goes under the same dev tag, from its own build config.
        self.assertIn(f"--config={SANDBOX_BUILD_CONFIG}", builds[3].split())
        self.assertEqual(sandbox["_IMAGE_URI"], f"{REGISTRY}/agent-sandbox:{tag}")

    def test_the_sandbox_build_config_takes_what_the_script_sends(self):
        self.run_script("platform")
        [call] = [call for call in self.gcloud_calls.read_text().splitlines() if SANDBOX_BUILD_CONFIG in call]
        config = yaml.safe_load((REPO / SANDBOX_BUILD_CONFIG).read_text())
        self.assertEqual(set(config["substitutions"]), set(substitutions(call)))
        self.assertIn("$_IMAGE_URI", config["images"])

    def test_the_bridge_build_config_takes_what_the_script_sends_and_pushes_the_image(self):
        self.run_script("platform")
        [bridge] = [call for call in self.gcloud_calls.read_text().splitlines() if BRIDGE_BUILD_CONFIG in call]
        config = yaml.safe_load((REPO / BRIDGE_BUILD_CONFIG).read_text())
        self.assertEqual(set(config["substitutions"]), set(substitutions(bridge)))
        self.assertEqual(config["images"], ["$_BRIDGE_URI"])
        [step] = config["steps"]
        args = step["args"]
        self.assertEqual(args[0], "build")
        self.assertEqual(args[args.index("-t") + 1], "$_BRIDGE_URI")
        # The bridge is not built from the agent image: its Dockerfile takes no such argument.
        self.assertNotIn("--build-arg", args)
        self.assertEqual(args[args.index("-f") + 1], BRIDGE_DOCKERFILE)
        self.assertEqual(args[args.index("--platform") + 1], "linux/amd64")
        # The context is the a2a module, where the Dockerfile's `COPY . .` reads from.
        self.assertEqual(args[-1], "a2a")
        self.assertTrue((REPO / BRIDGE_DOCKERFILE).is_file())

    def test_the_worker_pool_reaches_all_four_builds(self):
        proc = self.run_script("platform", extra_env={"CLOUD_BUILD_WORKER_POOL": WORKER_POOL})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        builds = [call for call in self.gcloud_calls.read_text().splitlines() if call.startswith("builds submit")]
        self.assertEqual(len(builds), 4, builds)
        for call in builds:
            self.assertIn(f"--worker-pool={WORKER_POOL}", call.split(), call)

    def test_the_local_path_builds_and_pushes_the_bridge_after_the_agent_image_is_pushed(self):
        proc = self.run_script("platform", "--local")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        calls = self.docker_calls.read_text().splitlines()
        agent_uri = self.deployed_agent_image()
        tag = agent_uri.rsplit(":", 1)[1]
        bridge_uri = f"{REGISTRY}/hermes-bridge:{tag}"
        [bridge_build] = [index for index, call in enumerate(calls) if call.startswith("build ") and BRIDGE_DOCKERFILE in call]
        words = calls[bridge_build].split()
        # One tag only, and it is the tag of the deployed agent image, not `latest`.
        self.assertEqual([words[index + 1] for index, word in enumerate(words) if word == "-t"], [bridge_uri])
        self.assertFalse([word for word in words if "PLATFORM_AGENT_IMAGE" in word], words)
        self.assertEqual(words[words.index("--platform") + 1], "linux/amd64")
        self.assertEqual(words[-1], str(self.root / "a2a"))
        self.assertLess(calls.index(f"push {agent_uri}"), bridge_build)
        self.assertGreater(calls.index(f"push {bridge_uri}"), bridge_build)

    def test_a_failed_bridge_build_stops_the_run_before_the_redeploy(self):
        proc = self.run_script("platform", "--local", extra_env={"STUB_DOCKER_FAIL_ON": BRIDGE_DOCKERFILE})
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(STEP_BUILD_FAILED_LINE, proc.stdout + proc.stderr)
        self.assertNotIn(SUCCESS_LINE, proc.stdout)
        self.assertFalse([call for call in self.docker_calls.read_text().splitlines() if call.startswith("push ") and "hermes-bridge" in call])
        kubectl_calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        self.assertFalse([call for call in kubectl_calls if call.startswith(("set image", "patch "))])

    def test_the_local_path_builds_and_pushes_the_sandbox_under_the_dev_tag_and_latest(self):
        proc = self.run_script("platform", "--local")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        calls = self.docker_calls.read_text().splitlines()
        tag = self.deployed_agent_image().rsplit(":", 1)[1]
        sandbox_uri, sandbox_latest = f"{REGISTRY}/agent-sandbox:{tag}", f"{REGISTRY}/agent-sandbox:latest"
        [build] = [call for call in calls if call.startswith("build ") and SANDBOX_DOCKERFILE in call]
        words = build.split()
        self.assertEqual([words[index + 1] for index, word in enumerate(words) if word == "-t"], [sandbox_uri, sandbox_latest])
        self.assertEqual(words[words.index("-f") + 1], str(self.root / SANDBOX_DOCKERFILE))
        self.assertEqual(words[words.index("--platform") + 1], "linux/amd64")
        self.assertIn(f"push {sandbox_uri}", calls)
        self.assertIn(f"push {sandbox_latest}", calls)

    def crd_env(self, crs: str, **extra) -> dict:
        return {"STUB_WITH_CRD": "1", "STUB_CRS": crs, **extra}

    def patches(self) -> list[list[str]]:
        return [call.split() for call in self.calls.read_text().splitlines() if call.startswith("patch ")]

    def test_the_redeploy_pins_the_sandbox_on_the_platformagent_beside_the_deployment(self):
        proc = self.run_script("platform", extra_env=self.crd_env("kubeagents-system:platform-agent"))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        [patch] = self.patches()
        self.assertEqual(patch[1:5], [CR_RESOURCE, "platform-agent", "-n", "kubeagents-system"])
        body = json.loads(patch[patch.index("-p") + 1])
        agent_uri = self.deployed_agent_image()
        image, tag = agent_uri.rsplit(":", 1)
        self.assertEqual(body["spec"]["deployment"], {"image": image, "tag": tag})
        self.assertEqual(body["spec"]["harness"], {"experimental": {"shellSandbox": {"image": f"{REGISTRY}/agent-sandbox:{tag}"}}})

    def test_the_redeploy_checks_the_sandbox_image_it_pins(self):
        self.run_script("platform", extra_env=self.crd_env("kubeagents-system:platform-agent"))
        tag = self.deployed_agent_image().rsplit(":", 1)[1]
        lookups = [call.split()[4] for call in self.gcloud_calls.read_text().splitlines() if call.startswith("artifacts docker images describe ")]
        self.assertIn(f"{REGISTRY}/agent-sandbox:{tag}", lookups)

    def test_a_rebuild_that_patches_no_platformagent_does_not_report_a_pin(self):
        """No CRD: the Deployment path moves the images and pins nothing, so the summary must not
        say a sandbox is pinned or tell the user to clear one."""
        proc = self.run_script("platform")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("image pinned", proc.stdout)
        self.assertNotIn("--clear-sandbox-pin", proc.stdout)
        self.assertIn("not pinned", proc.stdout)

    def test_a_dry_run_does_not_report_a_pin(self):
        proc = self.run_script("platform", extra_env=self.crd_env("kubeagents-system:platform-agent", DRY_RUN="1"))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.patches() if self.calls.exists() else [], [])
        self.assertNotIn("image pinned", proc.stdout)

    def test_a_rebuild_that_pins_the_sandbox_reports_the_pin_and_how_to_clear_it(self):
        proc = self.run_script("platform", extra_env=self.crd_env("kubeagents-system:platform-agent"))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("New shell sandbox image pinned:", proc.stdout)
        self.assertIn("--clear-sandbox-pin", proc.stdout)

    def sandbox_waits(self) -> list[list[str]]:
        return [call.split()[:3] for call in self.calls.read_text().splitlines() if call.startswith(("patch ", "get statefulset", "rollout status", "get pod"))]

    def test_the_redeploy_waits_for_the_sandbox_to_run_the_pinned_image(self):
        proc = self.run_script("platform", extra_env=self.crd_env("kubeagents-system:platform-agent"))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        waits = self.sandbox_waits()
        self.assertEqual(waits[0], ["patch", CR_RESOURCE, "platform-agent"])
        self.assertEqual(waits[-2:], [["rollout", "status", "statefulset/platform-agent-shell"], ["get", "pod", "platform-agent-shell-0"]])
        self.assertTrue(waits[1:-2] and all(w == ["get", "statefulset", "platform-agent-shell"] for w in waits[1:-2]), waits)

    def test_the_redeploy_fails_when_the_sandbox_never_takes_the_pinned_image(self):
        proc = self.run_script("platform", extra_env=self.crd_env("kubeagents-system:platform-agent", STUB_STS_IMAGES=self.RELEASED))
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("platform-agent-shell", proc.stdout + proc.stderr)
        self.assertFalse([c for c in self.calls.read_text().splitlines() if c.startswith("rollout status")])
        self.assertNotIn("image pinned", proc.stdout)

    def test_the_redeploy_fails_when_the_sandbox_pod_runs_another_image(self):
        proc = self.run_script("platform", extra_env=self.crd_env("kubeagents-system:platform-agent", STUB_POD_IMAGE=self.RELEASED))
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_a_missing_sandbox_image_stops_the_redeploy_before_any_patch(self):
        proc = self.run_script(
            "platform", extra_env=self.crd_env("kubeagents-system:platform-agent", STUB_GCLOUD_MISSING="agent-sandbox")
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(SANDBOX_PIN_FIELD, proc.stdout + proc.stderr)
        self.assertIn(STEP_FAILED_LINE, proc.stdout + proc.stderr)
        kubectl_calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        self.assertFalse([call for call in kubectl_calls if call.startswith(("set image", "patch "))])

    PINNED = f"{REGISTRY}/agent-sandbox:dev-20261211-000000"
    RELEASED = "ghcr.io/gke-labs/kube-agents/agent-sandbox:0.54.0"

    def clear(self, crs: str, sts_images: str, **extra):
        return self.run_script("platform", "--clear-sandbox-pin", extra_env=self.crd_env(crs, STUB_STS_IMAGES=sts_images, **extra))

    def test_clearing_removes_only_the_set_pin_and_waits_for_the_sandbox_to_roll_back(self):
        crs = f"kubeagents-system:platform-agent:{self.PINNED}\\nother-ns:unpinned-agent:"
        # The operator takes two reads to move the template off the pin.
        proc = self.clear(crs, f"{self.PINNED}\\n{self.PINNED}\\n{self.RELEASED}")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        [patch] = self.patches()
        self.assertEqual(patch[1:5], [CR_RESOURCE, "platform-agent", "-n", "kubeagents-system"])
        self.assertEqual(json.loads(patch[patch.index("-p") + 1]), [{"op": "remove", "path": "/spec/harness/experimental/shellSandbox/image"}])
        waits = [call.split()[:3] for call in self.calls.read_text().splitlines() if call.startswith(("get statefulset", "rollout status", "get pod"))]
        self.assertEqual(
            waits,
            [["get", "statefulset", "platform-agent-shell"]] * 3
            + [["rollout", "status", "statefulset/platform-agent-shell"], ["get", "pod", "platform-agent-shell-0"]],
        )
        self.assertIn(self.RELEASED, proc.stdout)
        # An unpinned CR is not a pin left in place.
        self.assertIn("Cleared 1 shell sandbox pin(s) for platform.", proc.stdout)
        self.assertNotIn("left", proc.stdout)
        self.assertFalse([call for call in self.gcloud_calls.read_text().splitlines() if call.startswith("builds submit")])
        self.assertFalse([call for call in self.calls.read_text().splitlines() if call.startswith("set image")])

    def test_clearing_fails_when_the_operator_never_moves_the_sandbox_off_the_pin(self):
        proc = self.clear(f"kubeagents-system:platform-agent:{self.PINNED}", self.PINNED)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("platform-agent-shell", proc.stdout + proc.stderr)
        self.assertTrue(self.sleep_calls.exists(), "the wait never slept between reads")
        self.assertFalse([call for call in self.calls.read_text().splitlines() if call.startswith("rollout status")])

    def test_clearing_fails_when_the_pod_runs_another_image_than_the_template(self):
        proc = self.clear(f"kubeagents-system:platform-agent:{self.PINNED}", self.RELEASED, STUB_POD_IMAGE=self.PINNED)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_clearing_leaves_a_pin_the_rebuild_did_not_write(self):
        # A dev tag on another image is not a sandbox pin this script wrote either.
        for pin in (f"{REGISTRY}/agent-sandbox:0.56.0", "mirror.example/agent-sandbox:v1", f"{REGISTRY}/other-image:dev-20261211-000000"):
            with self.subTest(pin=pin):
                self.calls.unlink(missing_ok=True)
                proc = self.clear(f"kubeagents-system:platform-agent:{pin}", self.RELEASED)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(self.patches(), [])
                self.assertIn(pin, proc.stdout)
                waits = [c for c in self.calls.read_text().splitlines() if c.startswith(("get statefulset", "rollout status", "get pod"))]
                self.assertEqual(waits, [])
                # The summary must not claim a clear that did not happen.
                self.assertIn("Cleared 0", proc.stdout)
                self.assertIn("left 1", proc.stdout)
                self.assertNotIn("Cleared 0 shell sandbox pin(s) for", proc.stdout)

    def test_clearing_patches_only_the_cr_with_a_dev_pin(self):
        crs = f"kubeagents-system:platform-agent:{self.PINNED}\\nmirror-ns:mirrored-agent:mirror.example/agent-sandbox:v1"
        proc = self.clear(crs, f"{self.PINNED}\\n{self.RELEASED}")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        [patch] = self.patches()
        self.assertEqual(patch[1:5], [CR_RESOURCE, "platform-agent", "-n", "kubeagents-system"])
        self.assertIn("Cleared 1", proc.stdout)
        self.assertIn("left 1", proc.stdout)

    def test_clearing_connects_to_the_cluster_before_it_patches(self):
        # The current context is another cluster, so the connect step must fetch credentials.
        self.clear(f"kubeagents-system:platform-agent:{self.PINNED}", self.RELEASED, STUB_CONTEXT="gke_other-project_us-east4_other")
        calls = self.all_calls.read_text().splitlines()
        connect = [i for i, c in enumerate(calls) if c.startswith("gcloud container clusters get-credentials")]
        patch = [i for i, c in enumerate(calls) if c.startswith("kubectl patch ")]
        self.assertTrue(connect and patch, calls)
        self.assertLess(connect[0], patch[0])

    def test_a_refused_pin_removal_fails_before_any_wait(self):
        proc = self.clear(f"kubeagents-system:platform-agent:{self.PINNED}", self.RELEASED, STUB_JSON_PATCH_EXIT="1")
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse([c for c in self.calls.read_text().splitlines() if c.startswith(("get statefulset", "rollout status", "get pod"))])

    def test_a_dry_run_clear_changes_nothing_and_says_so(self):
        proc = self.clear(f"kubeagents-system:platform-agent:{self.PINNED}", self.RELEASED, DRY_RUN="1")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.patches() if self.calls.exists() else [], [])
        self.assertIn("not read", proc.stdout)
        self.assertNotIn("Cleared", proc.stdout)

    def test_clearing_with_no_crd_warns_and_patches_nothing(self):
        proc = self.run_script("platform", "--clear-sandbox-pin")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(self.patches() if self.calls.exists() else [])
        self.assertIn("nothing to clear", proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
