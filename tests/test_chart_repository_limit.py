"""The chart at the repository limit: 2,000 entries in `platformAgent.integration.repositories`.

The PlatformAgent CRD accepts 2,000 repositories. This renders the chart with
that many on a stored-token forge, with the web console on, and checks that
what it renders can be applied and started: the PlatformAgent carries the whole
list, no object is past what the API server stores, and no environment variable
is past what Linux starts a process with.

One variable was past it, the web console's `GITOPS_REPOS`. The web console
step of the repository-scale work (docs/designs/repository-scale.md, sections
4 and 8) stopped rendering it for a console that has a Kubernetes client, so
its assertion here, once an expected failure, is a plain one.

Every repository is synthetic. The render tests run only where helm is
installed.

Run:
  python3 -m unittest discover -s tests -p 'test_chart_repository_limit.py' -v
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

# MaxItems on spec.integration.repositories.
REPOSITORY_LIMIT = 2000
# The longest single environment variable Linux starts a process with
# (MAX_ARG_STRLEN, 32 pages of 4 KiB).
ENV_VALUE_LIMIT = 131072
# The largest request the API server stores by default (etcd's 1.5 MiB).
OBJECT_SIZE_LIMIT = 3 * 1024 * 1024 // 2
# The web console's copy of the declared list, which another step removes.
CONSOLE_LIST_ENV = "GITOPS_REPOS"
HELM_TIMEOUT_SECONDS = 120
HELM_REQUIRED = (
    "--set", "platformAgent.harness.clusterName=c1",
    "--set", "platformAgent.harness.location=us-central1",
    "--set", "platformAgent.harness.projectId=p",
)


def _values() -> dict:
    repositories = [
        {"forge": "gitlab", "repository": f"limit-group/repo-{i:05d}", "role": "gitops" if i == 0 else "managed"}
        for i in range(REPOSITORY_LIMIT)
    ]
    return {
        "platformAgent": {"integration": {
            "forges": [{"name": "gitlab", "provider": "gitlab", "namespace": "limit-group",
                        "credentialsRef": {"name": "gitlab-token"}}],
            "repositories": repositories,
        }},
        "webConsole": {"enabled": True},
    }


def _env_values(documents: list[dict]) -> list[tuple[str, str, str, int]]:
    """(object, container, variable, bytes) for every literal env value rendered."""
    found = []
    for doc in documents:
        template = ((doc.get("spec") or {}).get("template") or {}).get("spec") or {}
        for container in (template.get("initContainers") or []) + (template.get("containers") or []):
            for env in container.get("env") or []:
                value = env.get("value")
                if isinstance(value, str):
                    found.append((f"{doc.get('kind')}/{doc['metadata']['name']}", container.get("name", ""),
                                  env["name"], len(value.encode())))
    return found


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class ChartRepositoryLimitTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            values = Path(tmp) / "values.json"
            values.write_text(json.dumps(_values()), encoding="utf-8")
            result = subprocess.run(
                ["helm", "template", "kube-agents", str(CHART_DIR), "--namespace", "kubeagents-system",
                 *HELM_REQUIRED, "-f", str(values)],
                capture_output=True, text=True, timeout=HELM_TIMEOUT_SECONDS, check=False)
        if result.returncode != 0:
            raise AssertionError(f"the chart does not render {REPOSITORY_LIMIT} repositories:\n{result.stderr}")
        cls.documents = [doc for doc in yaml.safe_load_all(result.stdout) if isinstance(doc, dict)]
        cls.env_values = _env_values(cls.documents)

    def test_the_platform_agent_carries_the_whole_list(self) -> None:
        agents = [doc for doc in self.documents if doc.get("kind") == "PlatformAgent"]
        self.assertEqual(len(agents), 1)
        self.assertEqual(len(agents[0]["spec"]["integration"]["repositories"]), REPOSITORY_LIMIT)

    def test_no_rendered_object_is_past_what_the_api_server_stores(self) -> None:
        for doc in self.documents:
            size = len(json.dumps(doc).encode())
            self.assertLessEqual(size, OBJECT_SIZE_LIMIT,
                                 f"{doc.get('kind')}/{doc['metadata']['name']} is {size} bytes")

    def test_no_environment_variable_is_past_what_linux_starts_a_process_with(self) -> None:
        self.assertTrue(self.env_values, "the render has no environment variables to check")
        for obj, container, name, size in self.env_values:
            if name == CONSOLE_LIST_ENV:
                continue  # the test below
            self.assertLessEqual(size, ENV_VALUE_LIMIT, f"{obj} container {container}: {name} is {size} bytes")

    def test_the_web_consoles_list_variable_fits_owned_by_the_web_console_step(self) -> None:
        # The web console step of the repository-scale work stopped rendering
        # GITOPS_REPOS for a console that has a Kubernetes client, so no
        # variable of that name may be past the limit here.
        sizes = [size for _, _, name, size in self.env_values if name == CONSOLE_LIST_ENV]
        for size in sizes:
            self.assertLessEqual(size, ENV_VALUE_LIMIT,
                                 f"{CONSOLE_LIST_ENV} is {size} bytes at {REPOSITORY_LIMIT} repositories")


if __name__ == "__main__":
    unittest.main()
