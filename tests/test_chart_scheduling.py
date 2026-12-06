"""Tests for chart pod scheduling controls (nodeSelector, tolerations, affinity).

Covers all eight chart-rendered pod templates (operator, litellm,
inference-replay-shadow, hindsight-api, hindsight-postgresql,
github-token-minter, cr-cleanup pre-delete Job, web-console) and the
PlatformAgent CR's spec.deployment.availability block:
- values.yaml defaults ({} / []) and values.schema.json shared definitions
- default renders omit nodeSelector, tolerations, and affinity on every workload
  and omit spec.deployment.availability on the PlatformAgent CR
- non-empty values render onto each target PodSpec and into
  spec.deployment.availability alongside replicas and runtimeClassName
- every rendered Deployment, StatefulSet, and Job in the chart is covered
- null overrides omit the keys cleanly
- mistyped scheduling values fail Helm schema validation before rendering

Run: python3 -m unittest discover -s tests -p 'test_chart_scheduling.py' -v
"""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import tempfile
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CHART_DIR = _REPO_ROOT / "charts" / "kube-agents"
_VALUES_PATH = _CHART_DIR / "values.yaml"
_SCHEMA_PATH = _CHART_DIR / "values.schema.json"
_RELEASE_NAME = "test-release"
_HELM_TIMEOUT_SECONDS = 120
_TOLERATION_SECONDS_SAMPLE = 300

_REQUIRED_FLAGS = (
    "--set",
    "platformAgent.harness.clusterName=ci-cluster",
    "--set",
    "platformAgent.harness.location=us-central1",
    "--set",
    "platformAgent.harness.projectId=ci-project",
)
_ENABLE_ALL_WORKLOADS_FLAGS = (
    "--set",
    "hindsight.enabled=true",
    "--set",
    "githubMinter.enabled=true",
    "--set",
    "githubMinter.org=acme",
    "--set",
    "githubMinter.repo=acme/infra",
    "--set",
    "webConsole.enabled=true",
    "--set",
    "litellm.replayShadow.enabled=true",
    "--set",
    "litellm.replayShadow.image.repository=us-central1-docker.pkg.dev/pool/kube-agents/replay-proxy-shadow",
    "--set",
    "litellm.replayShadow.image.tag=v1",
    "--set",
    "litellm.replayShadow.job.kind=presubmit",
)

_SCHEDULING_KEYS = ("nodeSelector", "tolerations", "affinity")
_WORKLOAD_KINDS = frozenset({"Deployment", "StatefulSet", "Job"})
_EXEMPT_WORKLOAD_TARGETS: frozenset[tuple[str, str]] = frozenset()
_EXPECTED_REFS = {
    "nodeSelector": "#/definitions/nodeSelector",
    "tolerations": "#/definitions/tolerations",
    "affinity": "#/definitions/affinity",
}
_COMPONENT_VALUE_PATHS = (
    ("operator",),
    ("litellm",),
    ("litellm", "replayShadow"),
    ("hindsight", "api"),
    ("hindsight", "postgresql"),
    ("githubMinter",),
    ("platformAgent", "cleanupHook"),
    ("webConsole",),
    ("platformAgent", "deployment", "availability"),
)
_WORKLOAD_TARGETS = (
    (("operator",), "Deployment", f"{_RELEASE_NAME}-controller-manager"),
    (("litellm",), "Deployment", "litellm"),
    (("litellm", "replayShadow"), "Deployment", "inference-replay-shadow"),
    (("hindsight", "api"), "Deployment", "hindsight-api"),
    (("hindsight", "postgresql"), "StatefulSet", "hindsight-postgresql"),
    (("githubMinter",), "Deployment", "github-token-minter"),
    (("platformAgent", "cleanupHook"), "Job", f"{_RELEASE_NAME}-cr-cleanup"),
    (("webConsole",), "Deployment", f"{_RELEASE_NAME}-web-console"),
)


def _walk_dict(root: dict, path: tuple[str, ...]) -> dict:
    node = root
    for segment in path:
        node = node[segment]
    return node


def _schema_props_at(schema: dict, path: tuple[str, ...]) -> dict:
    node = schema
    for segment in path:
        node = node["properties"][segment]
    return node["properties"]


def _set_nested(root: dict, path: tuple[str, ...], payload: dict) -> None:
    node = root
    for segment in path[:-1]:
        node = node.setdefault(segment, {})
    target = node.setdefault(path[-1], {})
    target.update(payload)


def _sample_scheduling(tag: str) -> dict:
    return {
        "nodeSelector": {
            "cloud.google.com/gke-nodepool": f"pool-{tag}",
        },
        "tolerations": [
            {
                "key": f"dedicated-{tag}",
                "operator": "Equal",
                "value": "true",
                "effect": "NoSchedule",
            }
        ],
        "affinity": {
            "nodeAffinity": {
                "requiredDuringSchedulingIgnoredDuringExecution": {
                    "nodeSelectorTerms": [
                        {
                            "matchExpressions": [
                                {
                                    "key": "topology.kubernetes.io/zone",
                                    "operator": "In",
                                    "values": [f"us-central1-{tag}"],
                                }
                            ]
                        }
                    ]
                }
            }
        },
    }


def _helm_template(*extra_args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "helm",
            "template",
            _RELEASE_NAME,
            str(_CHART_DIR),
            *_REQUIRED_FLAGS,
            *_ENABLE_ALL_WORKLOADS_FLAGS,
            *extra_args,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=_HELM_TIMEOUT_SECONDS,
    )


def _find_doc(rendered_yaml: str, kind: str, name: str) -> dict:
    for doc in yaml.safe_load_all(rendered_yaml):
        if not isinstance(doc, dict):
            continue
        if doc.get("kind") == kind and doc.get("metadata", {}).get("name") == name:
            return doc
    raise AssertionError(f"{kind}/{name} not found in rendered chart output")


class ChartSchedulingValuesAndSchemaTest(unittest.TestCase):
    def test_values_yaml_declares_empty_defaults_for_all_nine_blocks(self) -> None:
        values = yaml.safe_load(_VALUES_PATH.read_text())
        for path in _COMPONENT_VALUE_PATHS:
            with self.subTest(path=".".join(path)):
                block = _walk_dict(values, path)
                self.assertEqual(block.get("nodeSelector"), {})
                self.assertEqual(block.get("tolerations"), [])
                self.assertEqual(block.get("affinity"), {})

    def test_values_schema_references_shared_definitions_for_all_nine_blocks(self) -> None:
        schema = json.loads(_SCHEMA_PATH.read_text())
        definitions = schema.get("definitions", {})
        for key in _SCHEDULING_KEYS:
            self.assertIn(key, definitions)
        for path in _COMPONENT_VALUE_PATHS:
            with self.subTest(path=".".join(path)):
                props = _schema_props_at(schema, path)
                for key, expected_ref in _EXPECTED_REFS.items():
                    self.assertEqual(props.get(key), {"$ref": expected_ref})


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class ChartSchedulingRenderTest(unittest.TestCase):
    def test_every_rendered_workload_pod_template_is_covered_or_excluded(self) -> None:
        proc = _helm_template()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rendered_workloads = {
            (doc["kind"], doc["metadata"]["name"])
            for doc in yaml.safe_load_all(proc.stdout)
            if isinstance(doc, dict) and doc.get("kind") in _WORKLOAD_KINDS
        }
        covered_workloads = {(kind, name) for _, kind, name in _WORKLOAD_TARGETS}
        self.assertEqual(rendered_workloads - covered_workloads - _EXEMPT_WORKLOAD_TARGETS, set())
        self.assertEqual(covered_workloads - rendered_workloads, set())

    def test_default_render_omits_scheduling_keys_on_all_workloads_and_cr(self) -> None:
        proc = _helm_template()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for _, kind, name in _WORKLOAD_TARGETS:
            with self.subTest(workload=f"{kind}/{name}"):
                doc = _find_doc(proc.stdout, kind, name)
                pod_spec = doc["spec"]["template"]["spec"]
                for key in _SCHEDULING_KEYS:
                    self.assertNotIn(key, pod_spec)
        cr = _find_doc(proc.stdout, "PlatformAgent", "platform-agent")
        self.assertNotIn("availability", cr["spec"]["deployment"])

    def test_each_workload_and_cr_renders_non_empty_scheduling_fields(self) -> None:
        values_override: dict = {}
        expected_by_path: dict[tuple[str, ...], dict] = {}
        for idx, path in enumerate(_COMPONENT_VALUE_PATHS):
            sample = _sample_scheduling(str(idx))
            expected_by_path[path] = sample
            _set_nested(values_override, path, sample)

        with tempfile.NamedTemporaryFile("w", suffix=".yaml") as tmp:
            yaml.safe_dump(values_override, tmp)
            tmp.flush()
            proc = _helm_template("-f", tmp.name)
            lint_proc = subprocess.run(
                [
                    "helm",
                    "lint",
                    str(_CHART_DIR),
                    *_REQUIRED_FLAGS,
                    *_ENABLE_ALL_WORKLOADS_FLAGS,
                    "-f",
                    tmp.name,
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=_HELM_TIMEOUT_SECONDS,
            )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(lint_proc.returncode, 0, lint_proc.stderr + lint_proc.stdout)

        for path, kind, name in _WORKLOAD_TARGETS:
            with self.subTest(workload=f"{kind}/{name}"):
                doc = _find_doc(proc.stdout, kind, name)
                pod_spec = doc["spec"]["template"]["spec"]
                expected = expected_by_path[path]
                for key in _SCHEDULING_KEYS:
                    self.assertEqual(pod_spec.get(key), expected[key])

        cr = _find_doc(proc.stdout, "PlatformAgent", "platform-agent")
        availability = cr["spec"]["deployment"]["availability"]
        expected_cr = expected_by_path[("platformAgent", "deployment", "availability")]
        for key in _SCHEDULING_KEYS:
            self.assertEqual(availability.get(key), expected_cr[key])
        self.assertNotIn("replicas", availability)
        self.assertNotIn("runtimeClassName", availability)

    def test_platform_agent_availability_combines_replicas_runtime_class_and_scheduling(self) -> None:
        proc = _helm_template(
            "--set",
            "platformAgent.deployment.availability.replicas=1",
            "--set",
            "platformAgent.deployment.availability.runtimeClassName=gvisor",
            "--set",
            "platformAgent.deployment.availability.nodeSelector.pool=agents",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        cr = _find_doc(proc.stdout, "PlatformAgent", "platform-agent")
        self.assertEqual(
            cr["spec"]["deployment"]["availability"],
            {
                "replicas": 1,
                "runtimeClassName": "gvisor",
                "nodeSelector": {"pool": "agents"},
            },
        )

    def test_null_scheduling_overrides_render_without_keys(self) -> None:
        proc = _helm_template(
            "--set",
            "operator.nodeSelector=null",
            "--set",
            "operator.tolerations=null",
            "--set",
            "operator.affinity=null",
            "--set",
            "platformAgent.deployment.availability.nodeSelector=null",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        operator_doc = _find_doc(proc.stdout, "Deployment", f"{_RELEASE_NAME}-controller-manager")
        for key in _SCHEDULING_KEYS:
            self.assertNotIn(key, operator_doc["spec"]["template"]["spec"])
        cr = _find_doc(proc.stdout, "PlatformAgent", "platform-agent")
        self.assertNotIn("availability", cr["spec"]["deployment"])

    def test_tolerations_render_exists_no_execute_and_integer_toleration_seconds(self) -> None:
        values_override = {
            "operator": {
                "tolerations": [
                    {
                        "key": "node.kubernetes.io/not-ready",
                        "operator": "Exists",
                        "effect": "NoExecute",
                        "tolerationSeconds": _TOLERATION_SECONDS_SAMPLE,
                    }
                ]
            }
        }
        with tempfile.NamedTemporaryFile("w", suffix=".yaml") as tmp:
            yaml.safe_dump(values_override, tmp)
            tmp.flush()
            proc = _helm_template("-f", tmp.name)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        operator_doc = _find_doc(proc.stdout, "Deployment", f"{_RELEASE_NAME}-controller-manager")
        self.assertEqual(
            operator_doc["spec"]["template"]["spec"]["tolerations"],
            values_override["operator"]["tolerations"],
        )

    def test_schema_rejects_mistyped_scheduling_values(self) -> None:
        cases = (
            ("non-string nodeSelector value", ("--set", "operator.nodeSelector.tier=1"), "/operator/nodeSelector"),
            ("non-array tolerations", ("--set", "litellm.tolerations.key=x"), "/litellm/tolerations"),
            (
                "unknown toleration field",
                ("--set", "hindsight.api.tolerations[0].efect=NoSchedule"),
                "/hindsight/api/tolerations/0",
            ),
            (
                "invalid toleration effect",
                ("--set", "githubMinter.tolerations[0].effect=NeverSchedule"),
                "/githubMinter/tolerations/0/effect",
            ),
            (
                "non-integer tolerationSeconds",
                ("--set-string", "operator.tolerations[0].tolerationSeconds=300"),
                "/operator/tolerations/0/tolerationSeconds",
            ),
            (
                "unknown affinity top-level field",
                ("--set", "platformAgent.deployment.availability.affinity.nodeAfinity.x=y"),
                "/platformAgent/deployment/availability/affinity",
            ),
        )
        for label, flags, expected_path in cases:
            with self.subTest(case=label):
                proc = _helm_template(*flags)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(expected_path, proc.stderr)


if __name__ == "__main__":
    unittest.main()
