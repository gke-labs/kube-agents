"""The web console is not handed a long repository list in its environment.

The chart used to render the declared repositories into one environment
variable, GITOPS_REPOS, on every console. Linux refuses to start a process
with one environment string over 131072 bytes, so a console with about a
thousand repositories did not start. A console with a Kubernetes client
(webConsole.environment.enabled, the default) reads the list from the
PlatformAgent, so the chart now renders the variable only for a console
without one, and refuses a list that does not fit it.

These are render tests and run only where helm is installed, as the render
tests in test_chart_web_console.py do.

Run:
  python3 -m unittest discover -s tests -p 'test_chart_web_console_repositories.py' -v
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
CHART_DIR = REPO_ROOT / "charts" / "kube-agents"

LIST_VARIABLE = "GITOPS_REPOS"
# The most bytes of list the template puts in the variable.
LIST_VARIABLE_MAX_BYTES = 131000
# What Linux allows one environment string, name and terminator included.
LINUX_MAX_ENV_STRING_BYTES = 131072
# A console's whole environment without the list is a few kilobytes.
SMALL_ENVIRONMENT_BYTES = 8192
LONG_LIST = 2000
SHORT_LIST = 60
NO_CLIENT = {"environment": {"enabled": False}}


def _repositories(count: int) -> list[dict]:
    return [
        {"forge": "github", "repository": f"acme/service-{i:04d}", "role": "gitops" if i == 0 else "managed"}
        for i in range(count)
    ]


def _list_json(repositories: list[dict]) -> str:
    """The variable's value as the template writes it: Go's JSON, keys sorted."""
    entries = [
        {"baseBranch": "", "forge": r["forge"], "host": "", "provider": "github", "repository": r["repository"], "role": r["role"]}
        for r in repositories
    ]
    return json.dumps(entries, sort_keys=True, separators=(",", ":"))


def _repositories_of_bytes(size: int) -> list[dict]:
    """A list whose variable value is exactly `size` bytes."""
    repositories = _repositories(SHORT_LIST)
    repositories[-1]["repository"] += "x" * (size - len(_list_json(repositories)))
    assert len(_list_json(repositories)) == size
    return repositories


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class WebConsoleRepositoryListTest(unittest.TestCase):
    def _render(self, repositories: list[dict], console: dict | None = None) -> subprocess.CompletedProcess:
        values = {
            "platformAgent": {
                "harness": {"clusterName": "c1", "location": "us-central1", "projectId": "p"},
                "integration": {"forges": [{"name": "github", "provider": "github"}], "repositories": repositories},
            },
            "webConsole": {"enabled": True, **(console or {})},
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "values.yaml"
            path.write_text(yaml.safe_dump(values), encoding="utf-8")
            return subprocess.run(
                ["helm", "template", "t", str(CHART_DIR), "-n", "ns", "-f", str(path)],
                capture_output=True, text=True,
            )

    def _console_env(self, out: subprocess.CompletedProcess) -> list[dict]:
        self.assertEqual(out.returncode, 0, out.stderr)
        docs = [d for d in yaml.safe_load_all(out.stdout) if d]
        deployment = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "t-web-console")
        return deployment["spec"]["template"]["spec"]["containers"][0]["env"]

    def test_a_console_with_a_client_is_given_no_list_and_a_small_environment(self) -> None:
        env = self._console_env(self._render(_repositories(LONG_LIST)))
        self.assertNotIn(LIST_VARIABLE, [e["name"] for e in env])
        size = sum(len(e["name"]) + len(e.get("value") or "") for e in env)
        self.assertLess(size, SMALL_ENVIRONMENT_BYTES, "the console's environment grew with the list")

    def test_a_console_without_a_client_keeps_a_short_list_and_is_refused_a_long_one(self) -> None:
        env = {e["name"]: e.get("value") for e in self._console_env(self._render(_repositories(SHORT_LIST), NO_CLIENT))}
        listed = json.loads(env[LIST_VARIABLE])
        self.assertEqual([r["repository"] for r in listed], [r["repository"] for r in _repositories(SHORT_LIST)])
        self.assertEqual(listed[0]["role"], "gitops")

        out = self._render(_repositories(LONG_LIST), NO_CLIENT)
        self.assertNotEqual(out.returncode, 0, "a list too long for one environment variable rendered")
        self.assertIn("webConsole.environment.enabled", out.stderr)
        self.assertIn("platformAgent.integration.repositories is too long", out.stderr)
        self.assertNotIn("acme/service-", out.stderr, "the refusal prints the list")

    def test_the_refusal_starts_where_the_variable_would_not_fit(self) -> None:
        fits = self._console_env(self._render(_repositories_of_bytes(LIST_VARIABLE_MAX_BYTES), NO_CLIENT))
        value = next(e["value"] for e in fits if e["name"] == LIST_VARIABLE)
        self.assertEqual(len(value), LIST_VARIABLE_MAX_BYTES)
        # The largest value rendered still starts a process.
        self.assertLess(len(LIST_VARIABLE) + len("=") + len(value), LINUX_MAX_ENV_STRING_BYTES)

        out = self._render(_repositories_of_bytes(LIST_VARIABLE_MAX_BYTES + 1), NO_CLIENT)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn(f"which holds {LIST_VARIABLE_MAX_BYTES} bytes, and this list takes {LIST_VARIABLE_MAX_BYTES + 1}", out.stderr)


if __name__ == "__main__":
    unittest.main()
