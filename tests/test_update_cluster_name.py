"""Unit tests for scripts/dev/update_cluster_name.sh."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

from tests.testing.common import create_minimal_tools_bin, get_isolated_test_env
from tests.testing.release import link_python3

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / "scripts" / "dev" / "update_cluster_name.sh"

_FAKE_KUBECTL_TEMPLATE = """#!{python}
import json
import os
import sys

log_path = os.environ["FAKE_KUBECTL_LOG"]
args = sys.argv[1:]
with open(log_path, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

if args[:1] == ["get"]:
    if os.environ.get("FAKE_GET_FAIL"):
        print(os.environ.get("FAKE_GET_STDERR", "Error from server (NotFound)"), file=sys.stderr)
        sys.exit(1)
    sys.exit(0)

if args[:1] == ["patch"]:
    if os.environ.get("FAKE_PATCH_FAIL"):
        print(os.environ.get("FAKE_PATCH_STDERR", "Error from server (Forbidden)"), file=sys.stderr)
        sys.exit(1)
    print("platformagent.agents.gke.io/platform-agent patched")
    sys.exit(0)

print(f"unexpected kubectl args: {{args}}", file=sys.stderr)
sys.exit(1)
"""


def _extract_patch_payload(patch_args: list[str]) -> dict:
    idx = patch_args.index("-p")
    return json.loads(patch_args[idx + 1])


class UpdateClusterNameTest(unittest.TestCase):
    def _run(
        self,
        args: list[str],
        *,
        stdin_text: str | None = None,
        env_overrides: dict[str, str] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            bin_dir = create_minimal_tools_bin(tmp_path)
            link_python3(bin_dir)
            log_file = tmp_path / "kubectl_calls.jsonl"
            log_file.write_text("", encoding="utf-8")

            fake_kubectl = bin_dir / "kubectl"
            fake_kubectl.write_text(_FAKE_KUBECTL_TEMPLATE.format(python=sys.executable), encoding="utf-8")
            fake_kubectl.chmod(0o755)

            overrides = {
                "PATH": str(bin_dir),
                "FAKE_KUBECTL_LOG": str(log_file),
            }
            if env_overrides:
                overrides.update(env_overrides)

            proc = subprocess.run(
                ["bash", str(_SCRIPT), *args],
                input=stdin_text,
                capture_output=True,
                text=True,
                env=get_isolated_test_env(overrides=overrides),
                cwd=str(_REPO_ROOT),
            )
            calls = [
                json.loads(line)
                for line in log_file.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            return proc, calls

    def test_patches_cluster_name_from_arg_with_valid_json(self) -> None:
        proc, calls = self._run(["my-gke-cluster"])
        self.assertEqual(proc.returncode, 0, msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertEqual(len(calls), 2, calls)
        self.assertEqual(calls[0], ["get", "platformagent", "platform-agent", "-n", "kubeagents-system"])
        self.assertEqual(calls[1][:6], ["patch", "platformagent", "platform-agent", "-n", "kubeagents-system", "--type=merge"])
        self.assertEqual(_extract_patch_payload(calls[1]), {"spec": {"harness": {"clusterName": "my-gke-cluster"}}})

    def test_escapes_special_json_characters_safely(self) -> None:
        adversarial_name = 'foo"}}},"evil":"bar\\baz'
        proc, calls = self._run([adversarial_name])
        self.assertEqual(proc.returncode, 0, msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertEqual(len(calls), 2, calls)
        self.assertEqual(
            _extract_patch_payload(calls[1]),
            {"spec": {"harness": {"clusterName": adversarial_name}}},
        )

    def test_prompts_without_arg_under_strict_mode_and_preserves_backslashes(self) -> None:
        raw_input = r"cluster\name"
        proc, calls = self._run([], stdin_text=raw_input + "\n")
        self.assertEqual(proc.returncode, 0, msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertEqual(len(calls), 2, calls)
        self.assertEqual(
            _extract_patch_payload(calls[1]),
            {"spec": {"harness": {"clusterName": raw_input}}},
        )

    def test_empty_input_exits_nonzero_without_calling_kubectl(self) -> None:
        proc, calls = self._run([], stdin_text="")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Cluster name cannot be empty.", proc.stderr)
        self.assertEqual(calls, [])

    def test_honors_namespace_and_agent_name_env_overrides(self) -> None:
        proc, calls = self._run(
            ["prod-cluster"],
            env_overrides={"NAMESPACE": "custom-ns", "AGENT_NAME": "custom-agent"},
        )
        self.assertEqual(proc.returncode, 0, msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertEqual(calls[0], ["get", "platformagent", "custom-agent", "-n", "custom-ns"])
        self.assertEqual(calls[1][:5], ["patch", "platformagent", "custom-agent", "-n", "custom-ns"])

    def test_surfaces_kubectl_patch_stderr_on_failure(self) -> None:
        detail = "Error from server (Forbidden): platformagents.agents.gke.io cannot be patched"
        proc, calls = self._run(
            ["my-cluster"],
            env_overrides={"FAKE_PATCH_FAIL": "1", "FAKE_PATCH_STDERR": detail},
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(len(calls), 2, calls)
        self.assertIn("Failed to patch PlatformAgent resource.", proc.stderr)
        self.assertIn(detail, proc.stderr)

    def test_surfaces_kubectl_get_stderr_on_failure(self) -> None:
        detail = "The connection to the server 127.0.0.1:6443 was refused"
        proc, calls = self._run(
            ["my-cluster"],
            env_overrides={"FAKE_GET_FAIL": "1", "FAKE_GET_STDERR": detail},
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(len(calls), 1, calls)
        self.assertIn(detail, proc.stderr)


if __name__ == "__main__":
    unittest.main()
