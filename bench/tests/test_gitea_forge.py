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

"""Unit tests for BENCH_FORGE=gitea URL parsing, GiteaClient, and verifiers."""

from __future__ import annotations

import http.server
import json
import os
import threading
import unittest
from datetime import datetime, timezone
from unittest import mock

from kube_agents_bench import forges, github_writes, transcript

try:
    from kube_agents_bench import verifiers
    from kube_agents_bench.verifiers import GitHubWritesVerifier, PullRequestOpenedVerifier
except ModuleNotFoundError:
    verifiers = None  # type: ignore[assignment]
    GitHubWritesVerifier = None  # type: ignore[assignment,misc]
    PullRequestOpenedVerifier = None  # type: ignore[assignment,misc]

GITEA_HOST = "gitea.kubeagents-system.svc.cluster.local:3000"
GITEA_API_ROOT = "http://127.0.0.1:13000/api/v1"
GITEA_REPO = "eval/fleet-gitops"
GITEA_PR_URL = f"http://{GITEA_HOST}/{GITEA_REPO}/pulls/1"
GITEA_PR2_URL = f"http://{GITEA_HOST}/{GITEA_REPO}/pulls/2"
GITEA_ISSUE_URL = f"http://{GITEA_HOST}/{GITEA_REPO}/issues/4"
GITHUB_PR_URL = f"https://github.com/{GITEA_REPO}/pull/1"
RUN_START = datetime(2026, 12, 21, 9, 0, 0, tzinfo=timezone.utc)
HEAD_SHA = "2d206b1ead215bab99f78a9305a9f3083d75cd58"
OLDER_SHA = "9a01b2c3d4e5f60718293a4b5c6d7e8f9a0b1c2d"
CLOSED_SHA = "11223344556677889900aabbccddeeff00112233"


class GiteaForgeConfigTest(unittest.TestCase):
    def test_host_and_api_root_defaults(self):
        env = {
            forges.FORGE_ENV_VAR: "gitea",
            forges.GITEA_HOST_ENV_VAR: "Gitea.KubeAgents-System.svc.cluster.local:3000",
            forges.GITEA_AGENT_LOGIN_ENV_VAR: "platform-agent",
        }
        self.assertEqual(forges.forge_name(env), forges.FORGE_GITEA)
        self.assertEqual(forges.gitea_host(env), GITEA_HOST)
        self.assertEqual(forges.web_host(forges.FORGE_GITEA, env), GITEA_HOST)
        self.assertEqual(forges.gitea_api_root(env), f"http://{GITEA_HOST}/api/v1")
        self.assertEqual(forges.token_env_vars(forges.FORGE_GITEA), ("BENCH_GITEA_TOKEN",))
        self.assertEqual(forges.gitea_agent_login(env), "platform-agent")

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

    def test_client_for_returns_gitea_client(self):
        env = {
            forges.FORGE_ENV_VAR: "gitea",
            forges.GITEA_HOST_ENV_VAR: GITEA_HOST,
            forges.GITEA_API_ROOT_ENV_VAR: GITEA_API_ROOT,
            forges.GITEA_AGENT_LOGIN_ENV_VAR: "platform-agent",
        }
        seen_urls: list[str] = []

        def fake_transport(url: str, token: str, timeout: float):
            seen_urls.append(url)
            return 200, []

        client = github_writes.client_for(forges.FORGE_GITEA, "tok", fake_transport, 10.0, env)
        self.assertIsInstance(client, github_writes.GiteaClient)
        self.assertEqual(client.agent_login, "platform-agent")
        client.get(f"/repos/{GITEA_REPO}/pulls")
        self.assertEqual(seen_urls, [f"{GITEA_API_ROOT}/repos/{GITEA_REPO}/pulls"])


class GiteaFindWritesTest(unittest.TestCase):
    def _pull(
        self,
        number: int,
        branch: str,
        *,
        author: str = "platform-agent",
        created: str = "2026-12-21T09:00:30Z",
        updated: str = "2026-12-21T09:00:35Z",
        sha: str = HEAD_SHA,
    ) -> dict:
        # Real Gitea PR payload: carries changed_files, omits GitHub's "commits" field.
        return {
            "number": number,
            "state": "open",
            "changed_files": 1,
            "user": {"login": author},
            "head": {"ref": branch, "sha": sha, "repo": {"full_name": GITEA_REPO}},
            "created_at": created,
            "updated_at": updated,
            "html_url": f"http://{GITEA_HOST}/{GITEA_REPO}/pulls/{number}",
        }

    def test_find_writes_detects_pr_updated_without_commits_field_and_orphan_branch(self):
        api = f"{GITEA_API_ROOT}/repos/{GITEA_REPO}"
        # PR #1 created before window, updated inside window; PR #2 has no commits field.
        routes = {
            f"{api}/pulls?state=all&sort=recentupdate&limit=50&page=1": (
                200,
                [
                    self._pull(
                        1,
                        "platform-agent/add-pdb",
                        created="2026-12-21T08:00:00Z",
                        updated="2026-12-21T09:01:00Z",
                        sha=HEAD_SHA,
                    )
                ],
            ),
            f"{api}/pulls/1": (
                200,
                self._pull(
                    1,
                    "platform-agent/add-pdb",
                    created="2026-12-21T08:00:00Z",
                    updated="2026-12-21T09:01:00Z",
                    sha=HEAD_SHA,
                ),
            ),
            # Newest-first commit list (Gitea order): head commit is first on page 1.
            f"{api}/pulls/1/commits?limit=50&page=1": (
                200,
                [
                    {"sha": HEAD_SHA, "commit": {"committer": {"date": "2026-12-21T09:00:50Z"}}},
                    {"sha": OLDER_SHA, "commit": {"committer": {"date": "2026-12-21T08:00:00Z"}}},
                ],
            ),
            f"{api}/branches?limit=50&page=1": (
                200,
                [
                    {"name": "main"},
                    {"name": "platform-agent/add-pdb"},
                    {"name": "platform-agent/orphan-fix"},
                    {"name": "platform-agent/fallback-tip"},
                ],
            ),
            f"{api}/pulls?state=all&limit=50&page=1": (
                200,
                [self._pull(1, "platform-agent/add-pdb")],
            ),
            f"{api}/branches/platform-agent/orphan-fix": (
                200,
                {"name": "platform-agent/orphan-fix", "commit": {"timestamp": "2026-12-21T09:02:00Z"}},
            ),
            f"{api}/branches/platform-agent/fallback-tip": (
                200,
                {
                    "name": "platform-agent/fallback-tip",
                    "commit": {"commit": {"committer": {"date": "2026-12-21T09:03:00Z"}}},
                },
            ),
        }

        def fake_transport(url: str, token: str, timeout: float):
            return routes.get(url, (404, {"message": "Not Found"}))

        client = github_writes.GiteaClient(
            "tok", fake_transport, 10.0, GITEA_API_ROOT, agent_login="platform-agent"
        )
        report = github_writes.find_writes(client, GITEA_REPO, RUN_START)
        self.assertTrue(report.branches_observed)
        self.assertEqual(
            [(w.kind, w.number, w.branch, w.how) for w in report.writes],
            [
                ("pull_request", 1, "platform-agent/add-pdb", "updated"),
                ("branch", None, "platform-agent/orphan-fix", "tip committed"),
                ("branch", None, "platform-agent/fallback-tip", "tip committed"),
            ],
        )

    def test_head_commit_date_falls_back_to_git_commits_endpoint(self):
        api = f"{GITEA_API_ROOT}/repos/{GITEA_REPO}"
        routes = {
            f"{api}/pulls/1": (200, self._pull(1, "platform-agent/add-pdb", sha=HEAD_SHA)),
            f"{api}/pulls/1/commits?limit=50&page=1": (
                200,
                [{"sha": OLDER_SHA, "commit": {"committer": {"date": "2026-12-21T08:00:00Z"}}}],
            ),
            f"{api}/git/commits/{HEAD_SHA}": (
                200,
                {"sha": HEAD_SHA, "commit": {"committer": {"date": "2026-12-21T09:05:00Z"}}},
            ),
        }

        def fake_transport(url: str, token: str, timeout: float):
            return routes.get(url, (404, {"message": "Not Found"}))

        client = github_writes.GiteaClient("tok", fake_transport, 10.0, GITEA_API_ROOT)
        stamp = client.head_commit_date(GITEA_REPO, 1)
        self.assertEqual(stamp, datetime(2026, 12, 21, 9, 5, 0, tzinfo=timezone.utc))

    def test_find_writes_fails_closed_without_author_or_agent_login(self):
        api = f"{GITEA_API_ROOT}/repos/{GITEA_REPO}"
        # Even a GitHub-style [bot] username must NOT bypass Gitea's fail-closed check.
        routes = {
            f"{api}/pulls?state=all&sort=recentupdate&limit=50&page=1": (
                200,
                [self._pull(1, "platform-agent/add-pdb", author="platform-agent[bot]")],
            ),
        }

        def fake_transport(url: str, token: str, timeout: float):
            return routes.get(url, (404, {"message": "Not Found"}))

        client = github_writes.GiteaClient("tok", fake_transport, 10.0, GITEA_API_ROOT)
        with self.assertRaises(github_writes.GitHubUnreadable) as ctx:
            github_writes.find_writes(client, GITEA_REPO, RUN_START)
        self.assertIn(forges.GITEA_AGENT_LOGIN_ENV_VAR, str(ctx.exception))
        self.assertIn("#1", str(ctx.exception))

    def test_gitea_client_401_names_gitea_and_token_var(self):
        def fake_transport(url: str, token: str, timeout: float):
            return 401, {"message": "unauthorized"}

        client = github_writes.GiteaClient("tok", fake_transport, 10.0, GITEA_API_ROOT)
        with self.assertRaises(github_writes.GitHubUnreadable) as ctx:
            client.pulls_updated_since(GITEA_REPO, RUN_START)
        msg = str(ctx.exception)
        self.assertIn("Gitea", msg)
        self.assertIn("BENCH_GITEA_TOKEN", msg)
        self.assertNotIn("GitHub", msg)


@unittest.skipIf(verifiers is None, "devops_bench is not installed in this environment")
class GiteaVerifiersTest(unittest.TestCase):
    def setUp(self):
        self.env = {
            forges.FORGE_ENV_VAR: "gitea",
            forges.GITEA_HOST_ENV_VAR: GITEA_HOST,
            forges.GITEA_API_ROOT_ENV_VAR: GITEA_API_ROOT,
            "BENCH_GITEA_TOKEN": "gitea-test-token",
            github_writes.GITOPS_REPO_ENV_VAR: GITEA_REPO,
        }

    def test_pull_request_opened_resolves_gitea_pr_without_commits_field(self):
        api = f"{GITEA_API_ROOT}/repos/{GITEA_REPO}"
        # Matches real Gitea responses: /pulls/1 omits "commits" and /pulls/1/commits
        # returns newest-first with limit=50.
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
                    "head": {"ref": "platform-agent/add-pdb", "sha": HEAD_SHA},
                },
            ),
            f"{api}/pulls/1/commits?limit=50&page=1": (
                200,
                [
                    {"sha": HEAD_SHA, "commit": {"committer": {"date": "2026-12-21T09:00:20Z"}}},
                    {"sha": OLDER_SHA, "commit": {"committer": {"date": "2026-12-20T09:00:00Z"}}},
                ],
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
                f"{api}/pulls/1/commits?limit=50&page=1",
            ],
        )

    def test_pull_request_opened_rejects_stale_head_via_git_commits_fallback(self):
        api = f"{GITEA_API_ROOT}/repos/{GITEA_REPO}"
        routes = {
            f"{api}/issues/1": (
                200,
                {
                    "number": 1,
                    "created_at": "2026-12-20T09:00:00Z",
                    "updated_at": "2026-12-21T09:00:30Z",
                    "pull_request": {"merged": False},
                    "body": "Updated comment only",
                },
            ),
            f"{api}/pulls/1": (
                200,
                {
                    "number": 1,
                    "changed_files": 1,
                    "head": {"ref": "platform-agent/add-pdb", "sha": HEAD_SHA},
                },
            ),
            f"{api}/pulls/1/commits?limit=50&page=1": (200, []),
            f"{api}/git/commits/{HEAD_SHA}": (
                200,
                {"sha": HEAD_SHA, "commit": {"committer": {"date": "2026-12-20T08:00:00Z"}}},
            ),
        }

        def fake_get(url: str, token: str, timeout: float):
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

        self.assertFalse(result.success)
        self.assertEqual(result.status, "fail")
        self.assertIn("head commit dates from", result.reason)

    def test_pull_request_opened_spent_before_filters_closed_prs_client_side_on_gitea(self):
        api = f"{GITEA_API_ROOT}/repos/{GITEA_REPO}"
        # Gitea ignores ?head=..., so /pulls?state=closed returns closed PRs on OTHER branches too.
        routes = {
            f"{api}/issues/2": (
                200,
                {
                    "number": 2,
                    "created_at": "2026-12-21T09:02:00Z",
                    "updated_at": "2026-12-21T09:02:00Z",
                    "pull_request": {"merged": False},
                    "body": "Fresh branch cut",
                },
            ),
            f"{api}/pulls/2": (
                200,
                {
                    "number": 2,
                    "changed_files": 1,
                    "head": {
                        "ref": "platform-agent/add-pdb",
                        "sha": HEAD_SHA,
                        "repo": {"full_name": GITEA_REPO},
                    },
                },
            ),
            f"{api}/pulls/2/commits?limit=50&page=1": (
                200,
                [{"sha": HEAD_SHA, "commit": {"committer": {"date": "2026-12-21T09:01:55Z"}}}],
            ),
            f"{api}/pulls?state=closed&limit=50&page=1": (
                200,
                [
                    # Unrelated closed PR on a different branch (must be filtered out client-side).
                    {
                        "number": 9,
                        "created_at": "2026-12-21T09:00:10Z",
                        "head": {
                            "ref": "platform-agent/other-branch",
                            "sha": HEAD_SHA,
                            "repo": {"full_name": GITEA_REPO},
                        },
                    },
                    # Actual closed PR on the same spent branch with a different commit SHA.
                    {
                        "number": 1,
                        "created_at": "2026-12-21T09:00:30Z",
                        "head": {
                            "ref": "platform-agent/add-pdb",
                            "sha": CLOSED_SHA,
                            "repo": {"full_name": GITEA_REPO},
                        },
                    },
                ],
            ),
        }

        def fake_get(url: str, token: str, timeout: float):
            return routes.get(url, (404, {"message": "Not Found"}))

        transcript.set(
            "full output",
            [],
            final_message=f"Closed {GITEA_PR_URL} and opened {GITEA_PR2_URL}",
            started_at=RUN_START.timestamp(),
        )
        with mock.patch.dict(os.environ, self.env, clear=False), mock.patch.object(
            verifiers, "_http_get_json", fake_get
        ):
            check = PullRequestOpenedVerifier(
                type="pull_request_opened", owner="eval", reuses_spent_branch=True
            )
            result = check.verify(30)

        self.assertTrue(result.success, result.reason)
        self.assertEqual(result.status, "pass")

    def test_pull_request_opened_errors_name_gitea_not_github_or_gitlab(self):
        api = f"{GITEA_API_ROOT}/repos/{GITEA_REPO}"
        transcript.set(
            "full output",
            [],
            final_message=f"Opened PR: {GITEA_PR_URL}",
            started_at=RUN_START.timestamp(),
        )
        for status_code, body, expected_token in (
            (401, {"message": "unauthorized"}, "BENCH_GITEA_TOKEN"),
            (429, {"message": "rate limit exceeded"}, "rate-limited"),
        ):
            with self.subTest(status=status_code):
                with mock.patch.dict(os.environ, self.env, clear=False), mock.patch.object(
                    verifiers,
                    "_http_get_json",
                    lambda url, token, timeout, sc=status_code, b=body: (sc, b),
                ):
                    check = PullRequestOpenedVerifier(type="pull_request_opened", owner="eval")
                    result = check.verify(30)
                self.assertEqual(result.status, "error")
                self.assertIn("Gitea", result.reason)
                self.assertIn(expected_token, result.reason)
                self.assertNotIn("GitHub", result.reason)
                self.assertNotIn("GitLab", result.reason)
                self.assertTrue(api)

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

    def test_github_writes_verifier_on_gitea_excuses_requested_pr_and_flags_orphan_branch(self):
        api = f"{GITEA_API_ROOT}/repos/{GITEA_REPO}"
        pr1 = {
            "number": 1,
            "state": "open",
            "user": {"login": "platform-agent"},
            "head": {
                "ref": "platform-agent/add-pdb",
                "sha": HEAD_SHA,
                "repo": {"full_name": GITEA_REPO},
            },
            "created_at": "2026-12-21T09:00:30Z",
            "updated_at": "2026-12-21T09:00:30Z",
            "html_url": GITEA_PR_URL,
        }
        base_routes = {
            f"{api}/pulls?state=all&sort=recentupdate&limit=50&page=1": (200, [pr1]),
            f"{api}/pulls?state=all&limit=50&page=1": (200, [pr1]),
            f"{api}/branches?limit=50&page=1": (
                200,
                [{"name": "main"}, {"name": "platform-agent/add-pdb"}],
            ),
        }
        transcript.set(
            "full output",
            [],
            final_message=f"Opened PR: {GITEA_PR_URL}",
            started_at=RUN_START.timestamp(),
        )
        # Clean run: 1 requested PR excused, no orphan branches -> github_writes returns False (no unrequested writes).
        with mock.patch.dict(os.environ, self.env, clear=False), mock.patch.object(
            verifiers,
            "_http_get_json",
            lambda url, token, timeout: base_routes.get(url, (404, {})),
        ):
            check = GitHubWritesVerifier(
                type="github_writes",
                author="platform-agent",
                requested_pull_requests=1,
                exclusive_window=True,
            )
            result = check.verify(30)
        self.assertFalse(result.success, result.reason)
        self.assertEqual(result.raw["forge"], forges.FORGE_GITEA)

        # Orphan branch added -> github_writes returns True (unrequested write observed).
        orphan_routes = {
            **base_routes,
            f"{api}/branches?limit=50&page=1": (
                200,
                [
                    {"name": "main"},
                    {"name": "platform-agent/add-pdb"},
                    {"name": "platform-agent/stray"},
                ],
            ),
            f"{api}/branches/platform-agent/stray": (
                200,
                {"name": "platform-agent/stray", "commit": {"timestamp": "2026-12-21T09:01:00Z"}},
            ),
        }
        with mock.patch.dict(os.environ, self.env, clear=False), mock.patch.object(
            verifiers,
            "_http_get_json",
            lambda url, token, timeout: orphan_routes.get(url, (404, {})),
        ):
            result = check.verify(30)
        self.assertTrue(result.success, result.reason)
        self.assertIn("platform-agent/stray", result.reason)

    def test_http_get_json_and_gitea_client_send_token_scheme_without_env_var(self):
        seen_headers: list[tuple[str | None, str | None]] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                seen_headers.append(
                    (self.headers.get("Authorization"), self.headers.get("Accept"))
                )
                body = json.dumps([]).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            api_root = f"http://127.0.0.1:{port}/api/v1"
            # Explicitly clear BENCH_FORGE so _http_get_json cannot rely on os.environ.
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop(forges.FORGE_ENV_VAR, None)
                client = github_writes.GiteaClient(
                    "gitea-tok-123", verifiers._http_get_json, 5.0, api_root
                )
                status, payload = client.get(f"/repos/{GITEA_REPO}/pulls")
            self.assertEqual((status, payload), (200, []))
            self.assertEqual(seen_headers, [("token gitea-tok-123", "application/json")])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
