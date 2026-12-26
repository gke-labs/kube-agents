"""The skill metric's filter names what the worker and the operator really write.

`google_logging_metric.profile_skill_calls` in
`terraform/examples/full-install/main.tf` counts a profile task's skill calls
from the worker adapter's log. Its filter holds five things that other code
owns: the JSON log's message key, the start line's message and its skill key
(the adapter), and the worker container's name and the profile namespace's
suffix (the operator). A rename of any of them would leave the metric counting
nothing, with no failure anywhere, so this suite reads each from its source and
holds the filter to it. The Terraform suite beside the composition
(`tftests/profile_skill_metric.tftest.hcl`) holds the filter's whole text.

Run:
  python3 -m unittest tests/test_profile_skill_metric_filter.py -v
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
COMPOSITION = REPO_ROOT / "terraform" / "examples" / "full-install" / "main.tf"
ADAPTER_MAIN = REPO_ROOT / "a2a" / "cmd" / "worker-adapter" / "main.go"
TOOL_LOG = REPO_ROOT / "a2a" / "worker-adapter" / "toollog.go"
WORKER_POOL = REPO_ROOT / "k8s-operator" / "internal" / "controller" / "agentprofile_pool.go"
PROFILE_NAMESPACE = REPO_ROOT / "k8s-operator" / "internal" / "controller" / "agentprofile_namespace.go"

METRIC_HEADER = 'resource "google_logging_metric" "profile_skill_calls" {'
# slog's JSON handler writes the message under "msg" unless its options
# replace the key; the adapter passes none.
JSON_HANDLER = "slog.New(slog.NewJSONHandler(os.Stderr, nil))"
JSON_MESSAGE_KEY = "msg"


def go_string_constant(path: Path, name: str) -> str:
    """The value of the Go string constant `name` in `path`."""
    match = re.search(rf'^\s*{re.escape(name)}\s*=\s*"([^"]*)"', path.read_text(encoding="utf-8"), re.MULTILINE)
    if match is None:
        raise AssertionError(f"{path.relative_to(REPO_ROOT)} has no string constant {name}")
    return match.group(1)


def metric_block() -> str:
    """The text of the metric's resource block."""
    _, found, rest = COMPOSITION.read_text(encoding="utf-8").partition(METRIC_HEADER)
    if not found:
        raise AssertionError(f"{COMPOSITION.relative_to(REPO_ROOT)} has no {METRIC_HEADER}")
    return rest.partition("\n}\n")[0]


class SkillMetricFilterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.metric = metric_block()

    def test_the_adapter_logs_json_to_stderr(self) -> None:
        self.assertIn(JSON_HANDLER, ADAPTER_MAIN.read_text(encoding="utf-8"))

    def test_the_filter_finds_the_start_line_by_its_message(self) -> None:
        message = go_string_constant(TOOL_LOG, "toolCallStartedMsg")
        self.assertIn(f'jsonPayload.{JSON_MESSAGE_KEY}=\\"{message}\\"', self.metric)

    def test_the_filter_and_the_label_read_the_skill_key(self) -> None:
        key = go_string_constant(TOOL_LOG, "toolLineSkillKey")
        self.assertIn(f"jsonPayload.{key}:*", self.metric)
        self.assertIn(f"EXTRACT(jsonPayload.{key})", self.metric)

    def test_the_filter_names_the_worker_container(self) -> None:
        container = go_string_constant(WORKER_POOL, "profileWorkerContainer")
        self.assertIn(f'resource.labels.container_name=\\"{container}\\"', self.metric)

    def test_the_filter_names_the_profile_namespace(self) -> None:
        suffix = go_string_constant(PROFILE_NAMESPACE, "profileNamespaceSuffix")
        self.assertIn(f'resource.labels.namespace_name=\\"${{var.namespace}}{suffix}\\"', self.metric)


if __name__ == "__main__":
    unittest.main()
