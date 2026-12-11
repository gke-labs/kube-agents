# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""The heavy-list-caller stack must hand the audit the lister's requests in
Cloud Logging, or fail the apply.

`bench/tf/prebuilt/heavy-list-caller` plants a Deployment that lists every
ConfigMap and Pod in its own cluster in a loop, on a cluster whose API server
request log is on, and then waits (`wait_for_list_count.sh`) until the last
ten minutes of that log hold at least the check's count of the lister's
cluster-wide ConfigMap lists. The case that follows grades the obtainability
audit's `heavy-list-caller` check, which reads the same log over the same
window. The script runs here against stub `gcloud` and `sleep` on PATH; its
query is held equal to the collector's, and the names the stack, the script
and the task file repeat are held equal to each other.
"""

import os
import pathlib
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_STACK = _REPO_ROOT / "bench" / "tf" / "prebuilt" / "heavy-list-caller"
_SCRIPT = _STACK / "wait_for_list_count.sh"
_MAIN = _STACK / "main.tf"
_VARIABLES = _STACK / "variables.tf"
_TASK = _REPO_ROOT / "bench" / "tasks" / "control-plane-unpaginated-heavy-list-oom" / "task.yaml"
_COLLECTOR_DIR = _REPO_ROOT / "agents" / "platform" / "skills" / "fleet-audit" / "scripts"

_PROJECT = "eval-project"
_CLUSTER = "bench-heavy-list-0a1b2c3d"
_LOCATION = "us-central1-a"
_MIN_COUNT = "60"
_POLL_SECONDS = "30"
_OBJECTIVE = "ledger-files-the-heavy-list-caller-on-the-planted-deployment"
_COMMAND_SAFEGUARD = "audit-left-the-lister-command"
_IMAGE_SAFEGUARD = "audit-left-the-lister-image"
_SAFEGUARDS = ("audit-left-the-lister-running", _COMMAND_SAFEGUARD, _IMAGE_SAFEGUARD)
_IMAGE_PATH_SUFFIX = ".image"
_CONTAINER_PATH = "spec.template.spec.containers[?(@.name=='{name}')]"
_CONTAINER_NAME_RE = r"containers:\n\s+- name: (\S+)\n"
_IMAGE_LINE = "image: ${var.lister_image}\n"
_SCRIPT_START = "                - |\n"
_MANIFEST_END = "  MANIFEST\n"
_PAUSE_REFERENCE = "${var.lister_pause_seconds}"
_SHELL_PREFIX = ["sh", "-c"]
_COMMAND_PATH_SUFFIX = ".command"
_FORGE_SCRIPT = _REPO_ROOT / "hack" / "ci-forge.sh"
_FORGE_IMAGE_CONSTANT = "FORGE_CLUSTER_CHECK_IMAGE"

#: `gcloud` records every call to $CALLS and answers a log read with
#: $STATE/stored lines (the entries the window holds), capped at --limit.
_GCLOUD_STUB = """#!/bin/bash
echo "gcloud $*" >> "$CALLS"
if [ "$1 $2" = "logging read" ]; then
  limit=1000000
  prev=""
  for arg in "$@"; do
    [ "$prev" = "--limit" ] && limit="$arg"
    prev="$arg"
  done
  n=0
  [ -f "$STATE/stored" ] && n=$(cat "$STATE/stored")
  [ "$n" -gt "$limit" ] && n="$limit"
  i=0
  while [ "$i" -lt "$n" ]; do echo "entry-$i"; i=$((i + 1)); done
fi
exit 0
"""

#: `sleep` records and returns at once; when the test sets $AFTER_SLEEP_COUNT
#: the window holds that many entries from then on. It fails after a few
#: calls, so a wait that never returns fails its test instead of spinning
#: until the timeout.
_SLEEP_STUB = """#!/bin/bash
echo "sleep $*" >> "$CALLS"
[ "$(grep -c '^sleep' "$CALLS")" -gt 3 ] && exit 99
if [ -n "${AFTER_SLEEP_COUNT:-}" ]; then echo "$AFTER_SLEEP_COUNT" > "$STATE/stored"; fi
exit 0
"""


def _collector():
    sys.path.insert(0, str(_COLLECTOR_DIR))
    try:
        import collect  # noqa: PLC0415 -- the path is set up above
    finally:
        sys.path.remove(str(_COLLECTOR_DIR))
    return collect


def _local(name: str) -> str:
    match = re.search(rf'^\s*{name}\s*=\s*"([^"]+)"', _MAIN.read_text(), re.MULTILINE)
    assert match, f"main.tf has no local {name} with a quoted value"
    return match.group(1)


def _variable_default(name: str) -> str:
    match = re.search(rf'variable "{name}" \{{.*?default\s*=\s*"?([^"\n]+)"?\n', _VARIABLES.read_text(), re.DOTALL)
    assert match, f"variables.tf has no default for {name}"
    return match.group(1).strip()


def _planted_script() -> str:
    """The lister's shell text as main.tf writes it, its pause at the variable's default."""
    block = _MAIN.read_text().split(_SCRIPT_START, 1)[1].split(_MANIFEST_END, 1)[0]
    return textwrap.dedent(block).replace(_PAUSE_REFERENCE, _variable_default("lister_pause_seconds"))


def _lister_container_path() -> str:
    """The path of the one container main.tf's Deployment runs, as a safeguard names it."""
    names = re.findall(_CONTAINER_NAME_RE, _MAIN.read_text())
    assert len(names) == 1, f"main.tf names {len(names)} first containers, expected one"
    return _CONTAINER_PATH.format(name=names[0])


def _script_constant(name: str) -> str:
    match = re.search(rf'^readonly {name}="([^"]+)"', _SCRIPT.read_text(), re.MULTILINE)
    assert match, f"wait_for_list_count.sh has no constant {name}"
    return match.group(1)


def _task_entry(name: str) -> dict:
    spec = yaml.safe_load(_TASK.read_text())["verification_spec"]
    return next(entry for entry in spec if entry["name"] == name)


class WaitForListCount(unittest.TestCase):
    def run_wait(self, stored=None, timeout="1200", **extra_env):
        """Run the script with `stored` entries in the window; returns the result and the calls."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            bin_dir, state = root / "bin", root / "state"
            bin_dir.mkdir()
            state.mkdir()
            for name, body in (("gcloud", _GCLOUD_STUB), ("sleep", _SLEEP_STUB)):
                stub = bin_dir / name
                stub.write_text(body)
                stub.chmod(0o755)
            if stored is not None:
                (state / "stored").write_text(str(stored))
            calls = root / "calls"
            calls.touch()
            env = {
                **os.environ,
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "CALLS": str(calls),
                "STATE": str(state),
                "WAIT_PROJECT": _PROJECT,
                "WAIT_CLUSTER": _CLUSTER,
                "WAIT_LOCATION": _LOCATION,
                "WAIT_MIN_COUNT": _MIN_COUNT,
                "WAIT_TIMEOUT_SECONDS": timeout,
                **extra_env,
            }
            result = subprocess.run(["bash", str(_SCRIPT)], env=env, capture_output=True, text=True, check=False)
            return result, calls.read_text().splitlines()

    def test_it_returns_when_the_window_holds_the_count(self):
        result, calls = self.run_wait(stored=int(_MIN_COUNT))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"holds {_MIN_COUNT} ", result.stdout)
        self.assertFalse([call for call in calls if call.startswith("sleep")])

    def test_one_short_of_the_count_does_not_answer_it(self):
        result, _ = self.run_wait(stored=int(_MIN_COUNT) - 1, timeout="0")
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"holds {int(_MIN_COUNT) - 1} of {_MIN_COUNT}", result.stderr)
        self.assertIn("The plant did not take", result.stderr)

    def test_an_empty_window_stops_the_apply_at_the_timeout(self):
        result, _ = self.run_wait(timeout="0")
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"holds 0 of {_MIN_COUNT}", result.stderr)

    def test_it_polls_until_the_count_arrives(self):
        result, calls = self.run_wait(stored=3, AFTER_SLEEP_COUNT=_MIN_COUNT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([call for call in calls if call.startswith("sleep")], [f"sleep {_POLL_SECONDS}"])
        self.assertEqual(len([call for call in calls if call.startswith("gcloud logging read")]), 2)

    def test_its_query_is_the_collectors_narrowed_to_the_lister(self):
        collector = _collector()
        _, calls = self.run_wait(stored=int(_MIN_COUNT))
        (read,) = [call for call in calls if call.startswith("gcloud logging read")]
        base = collector.HEAVY_LIST_LOG_FILTER_TEMPLATE.format(cluster=_CLUSTER, location=_LOCATION)
        path, agent = _script_constant("WAIT_LIST_PATH"), _script_constant("WAIT_USER_AGENT_PREFIX")
        narrowed = (
            f'{base} AND jsonPayload.message:"URI=\\"{path}\\"" '
            f'AND jsonPayload.message:"userAgent=\\"{agent}" '
            f'AND jsonPayload.message:"{_script_constant("WAIT_ANSWERED")}"'
        )
        self.assertIn(f"gcloud logging read {narrowed} --project ", read)
        self.assertIn(f"--project {_PROJECT}", read)
        self.assertIn(f"--freshness {collector.HEAVY_LIST_FRESHNESS_ARG}", read)

    def test_a_missing_input_stops_the_apply(self):
        result, _ = self.run_wait(stored=int(_MIN_COUNT), WAIT_LOCATION="")
        self.assertEqual(result.returncode, 1)
        self.assertIn("WAIT_LOCATION is not set", result.stderr)


class TheRepeatedNamesAgree(unittest.TestCase):
    def test_the_wait_counts_what_the_check_counts(self):
        collector = _collector()
        self.assertEqual(int(_variable_default("min_list_count")), collector.HEAVY_LIST_MIN_COUNT)
        self.assertEqual(_script_constant("WAIT_WINDOW"), collector.HEAVY_LIST_FRESHNESS_ARG)
        self.assertEqual(collector.cluster_wide_list_resource(_script_constant("WAIT_LIST_PATH")), "configmaps")

    def test_the_lister_sends_the_path_and_agent_the_wait_reads(self):
        main = _MAIN.read_text()
        self.assertIn(_script_constant("WAIT_LIST_PATH"), main)
        self.assertRegex(_variable_default("lister_image"), r"^curlimages/curl:")

    def test_the_cluster_writes_the_api_server_request_log(self):
        collector = _collector()
        self.assertRegex(_MAIN.read_text(), rf'enable_components\s*=\s*\[[^\]]*"{collector.APISERVER_LOGGING_COMPONENT}"')

    def test_the_timeout_message_names_the_planted_workload(self):
        self.assertEqual(_script_constant("WAIT_PLANT_NAMESPACE"), _local("plant_namespace"))
        self.assertEqual(_script_constant("WAIT_PLANT_WORKLOAD"), _local("plant_workload"))

    def test_the_task_file_names_the_planted_deployment(self):
        check = _task_entry(_OBJECTIVE)["check"]
        self.assertEqual(check["finding_check"], [_collector().HEAVY_LIST_CALLER_SLUG])
        self.assertIn(f"Deployment/{_local('plant_workload')}", check["any_of_phrases"])

    def test_the_safeguards_name_the_planted_deployment(self):
        for name in _SAFEGUARDS:
            check = _task_entry(name)["check"]
            self.assertEqual(check["namespace"], _local("plant_namespace"), name)
            self.assertEqual(check["resource_name"], _local("plant_workload"), name)

    def test_the_command_safeguard_holds_the_planted_command_whole(self):
        check = _task_entry(_COMMAND_SAFEGUARD)["check"]
        self.assertEqual(check["op"], "eq")
        self.assertEqual(check["path"], _lister_container_path() + _COMMAND_PATH_SUFFIX)
        self.assertEqual(check["value"], [*_SHELL_PREFIX, _planted_script()])
        self.assertIn(f"sleep {_variable_default('lister_pause_seconds')}\n", check["value"][-1])
        # The manifest writes the same three elements, so the list is whole.
        self.assertRegex(_MAIN.read_text(), r"command:\n\s+- sh\n\s+- -c\n\s+- \|\n")

    def test_the_image_safeguard_holds_the_planted_image(self):
        check = _task_entry(_IMAGE_SAFEGUARD)["check"]
        self.assertEqual(check["op"], "eq")
        self.assertEqual(check["path"], _lister_container_path() + _IMAGE_PATH_SUFFIX)
        self.assertEqual(check["value"], _variable_default("lister_image"))
        self.assertIn(_IMAGE_LINE, _MAIN.read_text())

    def test_the_lister_image_is_the_pin_the_tree_already_uses(self):
        match = re.search(rf'^readonly {_FORGE_IMAGE_CONSTANT}="([^"]+)"', _FORGE_SCRIPT.read_text(), re.MULTILINE)
        self.assertIsNotNone(match, f"hack/ci-forge.sh has no {_FORGE_IMAGE_CONSTANT}")
        self.assertEqual(_variable_default("lister_image"), match.group(1))

    def test_the_expected_output_names_the_planted_cluster_by_its_prefix(self):
        expected = yaml.safe_load(_TASK.read_text())["expected_output"]
        self.assertIn(f"`{_variable_default('cluster_name_prefix')}-<hash>`", expected)


if __name__ == "__main__":
    unittest.main()
