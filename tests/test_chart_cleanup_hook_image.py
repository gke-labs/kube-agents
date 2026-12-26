"""The pre-delete cleanup hook runs on the release's own a2a-worker image.

The hook's default image is first-party: the a2a-worker the operator resolves
for session pods (a2aReleaseImage in k8s-operator: A2A_WORKER_IMAGE, else the
operator image with the trailing name swapped, else the same swap on the agent
image), so its kubectl moves with the release and the hook pulls an image the
install already runs. A repository and tag that are set keep the earlier
behaviour for an image the project does not build. The hook is
a pre-delete Job, so a reference that names no image fails the uninstall; each
case below is one way the reference could go wrong.

The image has two kubectl: a wrapper for agent sessions on PATH and the stock
binary beside it. The hook's command puts the stock one first, and the worker
Dockerfile is read for the path the command names.

Run:
  python3 -m unittest discover -s tests -p 'test_chart_cleanup_hook_image.py' -v
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from _rendered_manifests import CHART, CHART_RELEASE, CHART_SETS, HELM, REPO_ROOT, rendered_chart  # noqa: E402

# Set on every GitHub Actions runner; with it a missing helm is a failure, not a skip.
CI_ENV = "CI"
NO_HELM_ON_CI = "helm is not on PATH but CI is set: the hook would pass unread on a runner. Install helm rather than skipping."
NO_HELM = "helm is not installed; the rendered hook cannot be read"

JOB_KIND = "Job"
JOB_NAME = f"{CHART_RELEASE}-cr-cleanup"
CHART_YAML = "Chart.yaml"
APP_VERSION_KEY = "appVersion:"
WORKER_DOCKERFILE = "a2a/Dockerfile.worker"

OWN_REPOSITORY = "ghcr.io/gke-labs/kube-agents/a2a-worker"
OWN_NAME = "a2a-worker"
OWN_MIRROR = "registry.example.invalid/own"
THIRD_PARTY_MIRROR = "registry.example.invalid/third"
OPERATOR_TAG = "9.8.7"
OPERATOR_DIGEST = "sha256:" + "a" * 64
VALUES_FILE = "values.json"
# An install from another registry that names each image, as hack/ci-deploy.sh does on a pull request.
OTHER_REGISTRY = "registry.example.invalid/build"
OTHER_OPERATOR_REPOSITORY = f"{OTHER_REGISTRY}/kube-agents-operator"
# The default of the releases before this one, which `helm upgrade --reuse-values` carries forward.
EARLIER_REPOSITORY = "docker.io/alpine/k8s"
EARLIER_NAME = "k8s"
EARLIER_TAG = "1.36.7"
EARLIER_SETS = (
    f"platformAgent.cleanupHook.image.repository={EARLIER_REPOSITORY}",
    f"platformAgent.cleanupHook.image.tag={EARLIER_TAG}",
)
SET_BOTH = "platformAgent.cleanupHook.image: set repository and tag together"

# The operator reads these from its environment ahead of the chart's own entries (a2aReleaseImage).
WORKER_ENV = "A2A_WORKER_IMAGE"
OPERATOR_ENV = "OPERATOR_IMAGE"
AGENT_ENV = "PLATFORM_AGENT_IMAGE"
WORKER_OVERRIDE = "registry.example.invalid/w/a2a-worker:abc"
EARLIER_WORKER_OVERRIDE = "registry.example.invalid/first/a2a-worker:1"
AGENT_TAG = "9.8.5"
# deriveImageFromOperator's cases (k8s-operator/internal/controller/manifest_helpers.go): the reference
# an operator image yields for a2a-worker. A host port keeps its colon, a digest is dropped, and the
# trailing name is swapped whatever it was.
SIBLING_CASES = (
    ("mirror.corp.internal:5000/kube-agents/k8s-operator:0.3.0", "mirror.corp.internal:5000/kube-agents/a2a-worker:0.3.0"),
    ("example.com/k8s-operator:v2", "example.com/a2a-worker:v2"),
    ("example.com/a/b/kube-agents-operator:v2@sha256:" + "b" * 64, "example.com/a/b/a2a-worker:v2"),
    ("k8s-operator:v2", "a2a-worker:v2"),
)
# An operator reference by digest alone names no tag, so the agent image answers; with no agent
# image either, the swap on the operator reference gives :latest.
DIGEST_ONLY_OPERATOR = "example.com/k8s-operator@sha256:" + "c" * 64
DIGEST_ONLY_OPERATOR_WORKER = "example.com/a2a-worker:latest"
VALUE_FROM_REF = {"configMapKeyRef": {"name": "images", "key": "worker"}}

# The directory of the worker image's stock kubectl, and the line of the hook's command that puts it first.
STOCK_KUBECTL = "/usr/local/libexec/kubectl"
STOCK_KUBECTL_DOWNLOAD = f"-o {STOCK_KUBECTL} "
PATH_LINE = "PATH=/usr/local/libexec:$PATH; kubectl delete agentprofile --all "
SHELL_COMMAND = ["/bin/sh", "-c"]


def _app_version() -> str:
    for line in (REPO_ROOT / CHART / CHART_YAML).read_text(encoding="utf-8").splitlines():
        if line.startswith(APP_VERSION_KEY):
            return line.split(":", 1)[1].strip().strip('"')
    raise AssertionError(f"{CHART}/{CHART_YAML} has no {APP_VERSION_KEY} line")


def _extra_env(*entries: tuple[str, str]) -> tuple[str, ...]:
    """--set values for operator.extraEnv entries of (name, literal value), in order."""
    sets: list[str] = []
    for i, (name, value) in enumerate(entries):
        sets += [f"operator.extraEnv[{i}].name={name}", f"operator.extraEnv[{i}].value={value}"]
    return tuple(sets)


def _render(sets: tuple[str, ...], values: Path | None = None) -> subprocess.CompletedProcess:
    """One `helm template` of the chart, not checked, with an optional values file."""
    args = [HELM, "template", CHART_RELEASE, str(REPO_ROOT / CHART)]
    if values:
        args += ["--values", str(values)]
    for value in (*CHART_SETS, *sets):
        args += ["--set", value]
    return subprocess.run(args, capture_output=True, text=True, check=False)


def _hook_jobs(*sets: str) -> list:
    return [d for d in rendered_chart(sets) if d.get("kind") == JOB_KIND and d["metadata"]["name"] == JOB_NAME]


def _hook_container(*sets: str) -> dict:
    jobs = _hook_jobs(*sets)
    if len(jobs) != 1:
        raise AssertionError(f"expected one rendered {JOB_KIND} named {JOB_NAME}, found {len(jobs)}")
    return jobs[0]["spec"]["template"]["spec"]["containers"][0]


def _hook_image(*sets: str) -> str:
    return _hook_container(*sets)["image"]


class CleanupHookImageTest(unittest.TestCase):
    def setUp(self) -> None:
        if not HELM:
            if os.environ.get(CI_ENV):
                self.fail(NO_HELM_ON_CI)
            self.skipTest(NO_HELM)

    def test_default_is_the_release_worker_image_at_the_app_version(self) -> None:
        self.assertEqual(_hook_image(), f"{OWN_REPOSITORY}:{_app_version()}")

    def test_default_follows_the_operator_image_tag(self) -> None:
        self.assertEqual(
            _hook_image(f"operator.image.tag={OPERATOR_TAG}"),
            f"{OWN_REPOSITORY}:{OPERATOR_TAG}",
        )

    def test_default_drops_the_operator_image_digest(self) -> None:
        self.assertEqual(
            _hook_image(f"operator.image.tag={OPERATOR_TAG}@{OPERATOR_DIGEST}"),
            f"{OWN_REPOSITORY}:{OPERATOR_TAG}",
        )

    def test_default_sits_beside_an_operator_image_in_another_registry(self) -> None:
        self.assertEqual(
            _hook_image(
                f"operator.image.repository={OTHER_OPERATOR_REPOSITORY}",
                f"operator.image.tag={OPERATOR_TAG}",
            ),
            f"{OTHER_REGISTRY}/{OWN_NAME}:{OPERATOR_TAG}",
        )

    def test_worker_image_from_operator_env_is_used_as_written(self) -> None:
        for sets in ((), (f"global.imageRegistry={OWN_MIRROR}",), (f"operator.image.tag={OPERATOR_TAG}",)):
            with self.subTest(sets=sets):
                self.assertEqual(_hook_image(*_extra_env((WORKER_ENV, WORKER_OVERRIDE)), *sets), WORKER_OVERRIDE)

    def test_worker_image_from_operator_env_wins_over_operator_image_from_operator_env(self) -> None:
        self.assertEqual(
            _hook_image(*_extra_env((OPERATOR_ENV, SIBLING_CASES[0][0]), (WORKER_ENV, WORKER_OVERRIDE))),
            WORKER_OVERRIDE,
        )

    def test_the_last_operator_env_entry_of_a_name_wins(self) -> None:
        self.assertEqual(
            _hook_image(*_extra_env((WORKER_ENV, EARLIER_WORKER_OVERRIDE), (WORKER_ENV, WORKER_OVERRIDE))),
            WORKER_OVERRIDE,
        )

    def test_operator_image_from_operator_env_yields_its_sibling(self) -> None:
        for operator_image, worker_image in SIBLING_CASES:
            with self.subTest(operator_image=operator_image):
                self.assertEqual(
                    _hook_image(*_extra_env((OPERATOR_ENV, operator_image)), f"operator.image.tag={OPERATOR_TAG}"),
                    worker_image,
                )

    def test_operator_image_by_digest_alone_falls_to_the_agent_image(self) -> None:
        self.assertEqual(
            _hook_image(
                *_extra_env((OPERATOR_ENV, DIGEST_ONLY_OPERATOR)),
                f"platformAgent.deployment.image.tag={AGENT_TAG}",
            ),
            f"{OWN_REPOSITORY}:{AGENT_TAG}",
        )
        self.assertEqual(
            _hook_image(*_extra_env((OPERATOR_ENV, DIGEST_ONLY_OPERATOR), (AGENT_ENV, SIBLING_CASES[1][0]))),
            SIBLING_CASES[1][1],
        )

    def test_an_empty_operator_image_in_operator_env_replaces_the_charts_entry(self) -> None:
        # In the pod the extraEnv entry comes last, so the operator reads an empty OPERATOR_IMAGE
        # and the agent image answers, not the operator image the chart rendered above it.
        self.assertEqual(
            _hook_image(
                *_extra_env((OPERATOR_ENV, "")),
                f"operator.image.tag={OPERATOR_TAG}",
                f"platformAgent.deployment.image.tag={AGENT_TAG}",
            ),
            f"{OWN_REPOSITORY}:{AGENT_TAG}",
        )

    def test_an_empty_agent_image_in_operator_env_replaces_the_charts_entry(self) -> None:
        self.assertEqual(
            _hook_image(
                *_extra_env((OPERATOR_ENV, DIGEST_ONLY_OPERATOR), (AGENT_ENV, "")),
                f"platformAgent.deployment.image.tag={AGENT_TAG}",
            ),
            DIGEST_ONLY_OPERATOR_WORKER,
        )

    def test_both_images_empty_in_operator_env_take_the_operator_image_the_pod_runs(self) -> None:
        # The operator then reads its own image from its pod spec (cmd/main.go).
        self.assertEqual(
            _hook_image(
                *_extra_env((OPERATOR_ENV, ""), (AGENT_ENV, "")),
                f"operator.image.tag={OPERATOR_TAG}",
                f"platformAgent.deployment.image.tag={AGENT_TAG}",
            ),
            f"{OWN_REPOSITORY}:{OPERATOR_TAG}",
        )

    def test_an_empty_worker_image_in_operator_env_reads_as_unset(self) -> None:
        self.assertEqual(
            _hook_image(*_extra_env((WORKER_ENV, "")), f"operator.image.tag={OPERATOR_TAG}"),
            f"{OWN_REPOSITORY}:{OPERATOR_TAG}",
        )

    def test_a_value_from_worker_image_in_operator_env_reads_as_unset(self) -> None:
        document = {"operator": {"extraEnv": [{"name": WORKER_ENV, "valueFrom": VALUE_FROM_REF}]}}
        with tempfile.TemporaryDirectory() as tmp:
            values = Path(tmp) / VALUES_FILE
            values.write_text(json.dumps(document), encoding="utf-8")
            proc = _render((f"operator.image.tag={OPERATOR_TAG}",), values)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        jobs = [
            d
            for d in yaml.safe_load_all(proc.stdout)
            if isinstance(d, dict) and d.get("kind") == JOB_KIND and d["metadata"]["name"] == JOB_NAME
        ]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(
            jobs[0]["spec"]["template"]["spec"]["containers"][0]["image"],
            f"{OWN_REPOSITORY}:{OPERATOR_TAG}",
        )

    def test_a_set_repository_and_tag_win_over_the_operator_env(self) -> None:
        self.assertEqual(
            _hook_image(*EARLIER_SETS, *_extra_env((WORKER_ENV, WORKER_OVERRIDE))),
            f"{EARLIER_REPOSITORY}:{EARLIER_TAG}",
        )

    def test_default_follows_the_first_party_registry(self) -> None:
        for sets in (
            (f"global.imageRegistry={OWN_MIRROR}",),
            (f"global.imageRegistry={OWN_MIRROR}", f"global.thirdPartyImageRegistry={THIRD_PARTY_MIRROR}"),
        ):
            with self.subTest(sets=sets):
                self.assertEqual(_hook_image(*sets), f"{OWN_MIRROR}/{OWN_NAME}:{_app_version()}")

    def test_default_ignores_the_third_party_registry(self) -> None:
        self.assertEqual(
            _hook_image(f"global.thirdPartyImageRegistry={THIRD_PARTY_MIRROR}"),
            f"{OWN_REPOSITORY}:{_app_version()}",
        )

    def test_a_set_repository_renders_as_given(self) -> None:
        self.assertEqual(_hook_image(*EARLIER_SETS), f"{EARLIER_REPOSITORY}:{EARLIER_TAG}")

    def test_a_set_repository_follows_the_third_party_registry_only(self) -> None:
        self.assertEqual(
            _hook_image(*EARLIER_SETS, f"global.imageRegistry={OWN_MIRROR}"),
            f"{EARLIER_REPOSITORY}:{EARLIER_TAG}",
        )
        self.assertEqual(
            _hook_image(
                *EARLIER_SETS,
                f"global.imageRegistry={OWN_MIRROR}",
                f"global.thirdPartyImageRegistry={THIRD_PARTY_MIRROR}",
            ),
            f"{THIRD_PARTY_MIRROR}/{EARLIER_NAME}:{EARLIER_TAG}",
        )

    def test_one_key_without_the_other_fails_the_render(self) -> None:
        for one in (
            f"platformAgent.cleanupHook.image.repository={EARLIER_REPOSITORY}",
            f"platformAgent.cleanupHook.image.tag={EARLIER_TAG}",
        ):
            with self.subTest(one=one):
                proc = _render((one,))
                self.assertNotEqual(proc.returncode, 0, "half a hook image must not render: its pull would fail at uninstall")
                self.assertIn(SET_BOTH, proc.stderr)

    def test_disabled_hook_renders_no_job(self) -> None:
        self.assertEqual(_hook_jobs("platformAgent.cleanupHook.enabled=false"), [])

    def test_command_runs_the_stock_kubectl_under_a_shell(self) -> None:
        container = _hook_container()
        self.assertEqual(container["command"], SHELL_COMMAND)
        self.assertTrue(
            container["args"][0].startswith(PATH_LINE),
            f"the hook must put the worker image's stock kubectl ahead of its session wrapper; got {container['args'][0]!r}",
        )


class WorkerImageStockKubectlTest(unittest.TestCase):
    def test_worker_dockerfile_installs_kubectl_where_the_hook_looks(self) -> None:
        text = (REPO_ROOT / WORKER_DOCKERFILE).read_text(encoding="utf-8")
        self.assertIn(
            STOCK_KUBECTL_DOWNLOAD,
            text,
            f"{WORKER_DOCKERFILE} no longer downloads kubectl to {STOCK_KUBECTL}; the cleanup hook's PATH line "
            "(charts/kube-agents/templates/platform-agent-cr-cleanup.yaml) names that directory",
        )


if __name__ == "__main__":
    unittest.main()
