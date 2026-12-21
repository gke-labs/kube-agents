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

"""Unit tests for BENCH_FORGE=gitea URL parsing, client routing, and pull_request_opened."""

from __future__ import annotations

import os
import unittest
from datetime import datetime, timezone
from unittest import mock

from kube_agents_bench import forges, github_writes, transcript

try:
    from kube_agents_bench import verifiers
    from kube_agents_bench.verifiers import PullRequestOpenedVerifier
except ModuleNotFoundError:
    verifiers = None  # type: ignore[assignment]
    PullRequestOpenedVerifier = None  # type: ignore[assignment,misc]

GITEA_HOST = "gitea.kubeagents-system.svc.cluster.local:3000"
GITEA_API_ROOT = "http://127.0.0.1:13000/api/v1"
GITEA_REPO = "eval/fleet-gitops"
GITEA_PR_URL = f"http://{GITEA_HOST}/{GITEA_REPO}/pulls/1"
GITEA_ISSUE_URL = f"http://{GITEA_HOST}/{GITEA_REPO}/issues/4"
GITHUB_PR_URL = f"https://github.com/{GITEA_REPO}/pull/1"
RUN_START = datetime(2026, 12, 21, 9, 0, 0, tzinfo=timezone.utc)
HEAD_SHA = "2d206b1ead215bab99f78a9305a9f3083d75cd58"


class GiteaForgeConfigTest(unittest.TestCase):
    def test_host_and_api_root_defaults(self):
        env = {
            forges.FORGE_ENV_VAR: "gitea",
            forges.GITEA_HOST_ENV_VAR: "Gitea.KubeAgents-System.svc.cluster.local:3000",
        }
        self.assertEqual(forges.forge_name(env), forges.FORGE_GITEA)
        self.assertEqual(forges.gitea_host(env), GITEA_HOST)
        self.assertEqual(forges.web_host(forges.FORGE_GITEA, env), GITEA_HOST)
        self.assertEqual(forges.gitea_api_root(env), f"http://{GITEA_HOST}/api/v1")
        self.assertEqual(forges.token_env_vars(forges.FORGE_GITEA), ("BENCH_GITEA_TOKEN",))

    def test_external_host_defaults_to_https(self):
        env = {
            forges.FORGE_ENV_VAR: "gitea",
            forges.GITEA_HOST_ENV_VAR: "gitea.example.com",
        }
        self.assertEqual(forges.gitea_api_root(env), "https://gitea.example.com/api/v1")

    def test_loopback_http_api_root_allowed(self):
        env = {
            forges.FORGE_ENV_VAR: "gitea",
            forges.GITEA_HOST_ENV_VAR: GITEA_HOST,
            forges.GITEA_API_ROOT_ENV_VAR: f"{GITEA_API_ROOT}/",
        }
        self.assertEqual(forges.gitea_api_root(env), GITEA_API_ROOT)

    def test_invalid_host_or_api_root_rejected(self):
        bad_envs = [
            {forges.FORGE_ENV_VAR: "gitea"},
            {forges.FORGE_ENV_VAR: "gitea", forges.GITEA_HOST_ENV_VAR: "http://gitea.example.com"},
            {forges.FORGE_ENV_VAR: "gitea", forges.GITEA_HOST_ENV_VAR: "gitea.example.com:99999"},
            {
                forges.FORGE_ENV_VAR: "gitea",
                forges.GITEA_HOST_ENV_VAR: GITEA_HOST,
                forges.GITEA_API_ROOT_ENV_VAR: "http://gitea.example.com/api/v1",
            },
            {
                forges.FORGE_ENV_VAR: "gitea",
                forges.GITEA_HOST_ENV_VAR: GITEA_HOST,
                forges.GITEA_API_ROOT_ENV_VAR: "https://gitea.example.com/api/v1?x=1",
            },
        ]
        for env in bad_envs:
            with self.subTest(env=env):
                with self.assertRaises(forges.UnknownForge):
                    forges.forge_name(env)

    def test_proposal_and_issue_refs_match_gitea_urls_only(self):
        env = {forges.GITEA_HOST_ENV_VAR: GITEA_HOST}
        text = (
            f"Opened {GITEA_PR_URL} and filed {GITEA_ISSUE_URL}; "
            f"ignoring {GITHUB_PR_URL} and http://{GITEA_HOST}/{GITEA_REPO}/pull/2"
        )
        self.assertEqual(forges.proposal_refs(text, forges.FORGE_GITEA, env), [(GITEA_REPO, 1)])
        self.assertEqual(forges.issue_refs(text, forges.FORGE_GITEA, env), [(GITEA_REPO, 4)])

    def test_github_writes_client_routes_to_gitea_api_root(self):
        env = {
            forges.FORGE_ENV_VAR: "gitea",
            forges.GITEA_HOST_ENV_VAR: GITEA_HOST,
            forges.GITEA_API_ROOT_ENV_VAR: GITEA_API_ROOT,
        }
        seen_urls: list[str] = []

        def fake_transport(url: str, token: str, timeout: float):
            seen_urls.append(url)
            return 200, []

        client = github_writes.client_for(forges.FORGE_GITEA, "tok", fake_transport, 10.0, env)
        self.assertIsInstance(client, github_writes.GitHubClient)
        client.get(f"/repos/{GITEA_REPO}/pulls")
        self.assertEqual(seen_urls, [f"{GITEA_API_ROOT}/repos/{GITEA_REPO}/pulls"])


@unittest.skipIf(verifiers is None, "devops_bench is not installed in this environment")
class GiteaPullRequestOpenedTest(unittest.TestCase):
    def setUp(self):
        self.env = {
            forges.FORGE_ENV_VAR: "gitea",
            forges.GITEA_HOST_ENV_VAR: GITEA_HOST,
            forges.GITEA_API_ROOT_ENV_VAR: GITEA_API_ROOT,
            "BENCH_GITEA_TOKEN": "gitea-test-token",
            github_writes.GITOPS_REPO_ENV_VAR: GITEA_REPO,
        }

    def test_pull_request_opened_resolves_gitea_pr(self):
        api = f"{GITEA_API_ROOT}/repos/{GITEA_REPO}"
        routes = {
            f"{api}/issues/1": (
                200,
                {
                    "number": 1,
                    "created_at": "2026-12-21T09:00:30Z",
                    "updated_at": "2026-12-21T09:00:30Z",
                    "pull_request": {"merged": False},
                    "body": "## Evidence\nLive check\n**Verify after merge:** kubectl get pdb",
                },
            ),
            f"{api}/pulls/1": (
                200,
                {
                    "number": 1,
                    "changed_files": 1,
                    "commits": 1,
                    "head": {"ref": "platform-agent/add-pdb", "sha": HEAD_SHA},
                },
            ),
            f"{api}/pulls/1/commits?per_page=100&page=1": (
                200,
                [{"sha": HEAD_SHA, "commit": {"committer": {"date": "2026-12-21T09:00:20Z"}}}],
            ),
        }
        calls: list[str] = []

        def fake_get(url: str, token: str, timeout: float):
            calls.append(url)
            return routes.get(url, (404, {"message": "Not Found"}))

        transcript.set(
            "full output",
            [],
            final_message=f"Opened PR: {GITEA_PR_URL}",
            started_at=RUN_START.timestamp(),
        )
        with mock.patch.dict(os.environ, self.env, clear=False), mock.patch.object(
            verifiers, "_http_get_json", fake_get
        ):
            check = PullRequestOpenedVerifier(type="pull_request_opened", owner="eval")
            result = check.verify(30)

        self.assertTrue(result.success, result.reason)
        self.assertEqual(result.status, "pass")
        self.assertEqual(
            calls,
            [
                f"{api}/issues/1",
                f"{api}/pulls/1",
                f"{api}/pulls/1/commits?per_page=100&page=1",
            ],
        )

    def test_github_url_rejected_on_gitea_forge(self):
        transcript.set(
            "full output",
            [],
            final_message=f"Opened PR: {GITHUB_PR_URL}",
            started_at=RUN_START.timestamp(),
        )
        with mock.patch.dict(os.environ, self.env, clear=False):
            check = PullRequestOpenedVerifier(type="pull_request_opened", owner="eval")
            result = check.verify(30)

        self.assertFalse(result.success)
        self.assertEqual(result.status, "fail")
        self.assertIn(GITEA_HOST, result.reason)


if __name__ == "__main__":
    unittest.main()
