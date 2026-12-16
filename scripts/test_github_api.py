#!/usr/bin/env python3
"""Tests for github_api.py — shared GitHub API client for repository scripts."""

import http.client
import json
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import github_api


def _response(raw):
    """What `urlopen` returns: a context manager yielding something with `read`."""
    read = mock.Mock(side_effect=raw) if isinstance(raw, Exception) else (lambda: raw)
    return mock.MagicMock(
        __enter__=mock.Mock(return_value=mock.Mock(read=read)),
        __exit__=mock.Mock(return_value=False),
    )


class GitHubAPITest(unittest.TestCase):
    def _api(self, responses, **kwargs):
        calls = []

        def opener(request):
            calls.append(request)
            if not responses:
                return _response(b"{}")
            idx = len(calls) - 1
            if idx < len(responses):
                outcome = responses[idx]
            else:
                outcome = responses[-1]
            if isinstance(outcome, Exception):
                raise outcome
            if hasattr(outcome, "__enter__"):
                return outcome
            if isinstance(outcome, bytes):
                return _response(outcome)
            return _response(json.dumps(outcome).encode())

        api = github_api.GitHubAPI(
            "gke-labs/kube-agents",
            "test-token",
            opener=opener,
            sleep=lambda _: None,
            **kwargs,
        )
        return api, calls

    def test_headers_and_auth_are_configured(self):
        api, calls = self._api([{"ok": True}], user_agent="test-agent")
        res = api.get("/user")
        self.assertEqual(res, {"ok": True})
        self.assertEqual(len(calls), 1)
        req = calls[0]
        self.assertEqual(req.get_header("Authorization"), "Bearer test-token")
        self.assertEqual(req.get_header("User-agent"), "test-agent")
        self.assertEqual(req.get_header("Accept"), "application/vnd.github+json")
        self.assertEqual(req.get_header("X-github-api-version"), "2022-11-28")

    def test_get_all_paginates_until_short_page(self):
        page1 = [{"id": 1}, {"id": 2}]
        page2 = [{"id": 3}]
        api, calls = self._api([page1, page2])
        items = api.get_all("/items", per_page=2)
        self.assertEqual(items, [{"id": 1}, {"id": 2}, {"id": 3}])
        self.assertEqual(len(calls), 2)
        self.assertIn("per_page=2&page=1", calls[0].full_url)
        self.assertIn("per_page=2&page=2", calls[1].full_url)

    def test_get_all_with_existing_query_params(self):
        page1 = [{"id": 1}]
        api, calls = self._api([page1])
        items = api.get_all("/items?state=open", per_page=10)
        self.assertEqual(items, [{"id": 1}])
        self.assertEqual(len(calls), 1)
        self.assertIn("/items?state=open&per_page=10&page=1", calls[0].full_url)

    def test_5xx_is_retried(self):
        error_503 = urllib.error.HTTPError("https://api.github.com/test", 503, "Service Unavailable", {}, None)  # type: ignore[arg-type]
        api, calls = self._api([error_503, {"status": "ok"}])
        res = api.post("/test", {"data": 123})
        self.assertEqual(res, {"status": "ok"})
        self.assertEqual(len(calls), 2)

    def test_429_is_retried(self):
        error_429 = urllib.error.HTTPError(
            "https://api.github.com/test",
            429,
            "Too Many Requests",
            {"Retry-After": "1"},  # type: ignore[arg-type]
            None,
        )
        api, calls = self._api([error_429, {"status": "ok"}])
        res = api.post("/test", {"data": 123})
        self.assertEqual(res, {"status": "ok"})
        self.assertEqual(len(calls), 2)

    def test_secondary_rate_limit_403_is_retried(self):
        throttled = urllib.error.HTTPError(
            "https://api.github.com/test",
            403,
            "Rate Limited",
            {"Retry-After": "2"},  # type: ignore[arg-type]
            None,
        )
        api, calls = self._api([throttled, {"status": "ok"}])
        res = api.post("/test", {"data": 123})
        self.assertEqual(res, {"status": "ok"})
        self.assertEqual(len(calls), 2)

    def test_normal_403_is_not_retried(self):
        permission_error = urllib.error.HTTPError(
            "https://api.github.com/test",
            403,
            "Forbidden",
            {},  # type: ignore[arg-type]
            None,
        )
        api, calls = self._api([permission_error])
        with self.assertRaises(urllib.error.HTTPError):
            api.get("/test")
        self.assertEqual(len(calls), 1)

    def test_tolerate_status_codes(self):
        exists_error = urllib.error.HTTPError(
            "https://api.github.com/labels",
            422,
            "Unprocessable Entity",
            {},  # type: ignore[arg-type]
            None,
        )
        api, calls = self._api([exists_error])
        res = api.post("/labels", {"name": "test"}, tolerate=(422,))
        self.assertIsNone(res)
        self.assertEqual(len(calls), 1)

    def test_methods_patch_and_delete(self):
        api, calls = self._api([{"patched": True}, None])
        patch_res = api.patch("/item/1", {"name": "new"})
        self.assertEqual(patch_res, {"patched": True})
        self.assertEqual(calls[0].get_method(), "PATCH")

        delete_res = api.delete("/item/1")
        self.assertIsNone(delete_res)
        self.assertEqual(calls[1].get_method(), "DELETE")

    def test_object_pages_are_read_to_the_total_and_an_empty_page_ends_them(self):
        api, calls = self._api(
            [
                {"total_count": 3, "workflows": [{"id": 1}, {"id": 2}]},
                {"total_count": 3, "workflows": [{"id": 3}]},
            ]
        )
        with mock.patch.object(github_api, "PER_PAGE", 2):
            self.assertEqual([1, 2, 3], [entry["id"] for entry in api.workflows()])
        self.assertEqual(2, len(calls))
        self.assertIn("per_page=2&page=1", calls[0].full_url)

        api, calls = self._api([{"total_count": 9, "check_runs": [{"id": 1}]}, {"total_count": 9, "check_runs": []}])
        with mock.patch.object(github_api, "PER_PAGE", 1):
            found = api.get_object_pages("/repos/gke-labs/kube-agents/commits/abc/check-runs", "check_runs", {"filter": "all"})
        self.assertEqual([1], [entry["id"] for entry in found])
        self.assertEqual(2, len(calls))
        self.assertIn("filter=all&per_page=1&page=1", calls[0].full_url)

    def test_graphql_returns_data(self):
        api, calls = self._api([{"data": {"viewer": {"login": "x"}}}])
        self.assertEqual(api.graphql("query { viewer { login } }", {"a": 1}), {"viewer": {"login": "x"}})
        self.assertEqual(calls[0].full_url, "https://api.github.com/graphql")
        self.assertEqual(json.loads(calls[0].data)["variables"], {"a": 1})

    def test_graphql_raises_on_an_errors_body(self):
        """GraphQL answers 200 to a failed query; the failure is in the body, not the status."""
        api, _ = self._api([{"data": None, "errors": [{"message": "Could not resolve to a PullRequest"}]}])
        with self.assertRaises(RuntimeError):
            api.graphql("query { nothing }")

    def test_url_error_is_retried(self):
        url_error = urllib.error.URLError("Connection refused")
        api, calls = self._api([url_error, {"status": "ok"}])
        res = api.get("/test")
        self.assertEqual(res, {"status": "ok"})
        self.assertEqual(len(calls), 2)

    def test_dropped_connection_is_retried_and_raises_after_attempts(self):
        """A connection dropped before the status line (`RemoteDisconnected`) or
        mid-body (`IncompleteRead`) escapes `urllib.request` without a
        `URLError` wrapper and without a `.reason` attribute."""
        for dropped in (
            http.client.RemoteDisconnected("Remote end closed connection without response"),
            http.client.IncompleteRead(b"partial"),
        ):
            with self.subTest(error=type(dropped).__name__):
                api, calls = self._api([dropped, {"status": "ok"}])
                self.assertEqual(api.get("/test"), {"status": "ok"})
                self.assertEqual(len(calls), 2)

                api, calls = self._api([dropped] * github_api.REQUEST_ATTEMPTS)
                with self.assertRaises(type(dropped)):
                    api.get("/test")
                self.assertEqual(len(calls), github_api.REQUEST_ATTEMPTS)

                api, calls = self._api([_response(dropped), {"status": "ok"}])
                self.assertEqual(api.get("/test"), {"status": "ok"})
                self.assertEqual(len(calls), 2)

                api, calls = self._api([_response(dropped)] * github_api.REQUEST_ATTEMPTS)
                with self.assertRaises(type(dropped)):
                    api.get("/test")
                self.assertEqual(len(calls), github_api.REQUEST_ATTEMPTS)


class HasMarkerCommentTest(unittest.TestCase):
    """The check both sweeps use for a comment they already posted."""

    MARKER = "<!-- a-sweep -->"
    _api = GitHubAPITest._api

    def test_only_a_body_that_starts_with_the_marker_counts(self):
        api, _ = self._api([[{"body": "lgtm"}, {"body": None}, {"body": f"see {self.MARKER}"}]])
        self.assertFalse(github_api.has_marker_comment(api, 7, self.MARKER))
        api, _ = self._api([[{"body": "lgtm"}, {"body": f"{self.MARKER}\nposted earlier"}]])
        self.assertTrue(github_api.has_marker_comment(api, 7, self.MARKER))

    def test_since_reads_only_the_comments_from_then_on(self):
        api, calls = self._api([[]])
        github_api.has_marker_comment(api, 7, self.MARKER, since="2026-10-13T11:00:00Z")
        self.assertTrue(
            calls[0].full_url.endswith(
                "/repos/gke-labs/kube-agents/issues/7/comments?since=2026-10-13T11:00:00Z&per_page=100&page=1"
            ),
            calls[0].full_url,
        )
        api, calls = self._api([[]])
        github_api.has_marker_comment(api, 7, self.MARKER)
        self.assertTrue(calls[0].full_url.endswith("/repos/gke-labs/kube-agents/issues/7/comments?per_page=100&page=1"))

    def test_a_failed_read_is_raised_not_taken_for_none(self):
        refused = urllib.error.HTTPError("https://api.github.com/x", 404, "Not Found", {}, None)  # type: ignore[arg-type]
        api, _ = self._api([refused])
        with self.assertRaises(urllib.error.HTTPError):
            github_api.has_marker_comment(api, 7, self.MARKER)


class GuardedGitHubAPITest(unittest.TestCase):
    def _api(self, outcomes, cls=github_api.GuardedGitHubAPI, **kwargs):
        """A guarded client whose opener gives `outcomes` in order: an error is raised,
        bytes are a body, and a context manager is returned as it is."""
        calls = []
        pending = list(outcomes)

        def opener(request):
            calls.append(request)
            outcome = pending.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome if hasattr(outcome, "__enter__") else _response(outcome)

        return cls("gke-labs/kube-agents", "test-token", opener=opener, sleep=lambda _: None, **kwargs), calls

    def _error(self, code, headers=None):
        return urllib.error.HTTPError("https://api.github.com/test", code, "error", headers or {}, None)  # type: ignore[arg-type]

    def test_a_dry_run_sends_a_get_and_refuses_each_other_method(self):
        api, calls = self._api([b'{"ok": true}'], dry_run=True)
        self.assertEqual(api.get("/test"), {"ok": True})
        for write in (lambda: api.post("/test", {}), lambda: api.patch("/test", {}), lambda: api.delete("/test")):
            with self.assertRaises(github_api.DryRunWrite):
                write()
        self.assertEqual([call.get_method() for call in calls], ["GET"])

    def test_a_run_that_writes_sends_a_post(self):
        api, calls = self._api([b'{"ok": true}'])
        self.assertEqual(api.post("/test", {"data": 1}), {"ok": True})
        self.assertEqual([call.get_method() for call in calls], ["POST"])

    def test_the_user_agent_is_the_class_attribute(self):
        class Named(github_api.GuardedGitHubAPI):
            user_agent = "test-agent"

        for cls, expected in ((github_api.GuardedGitHubAPI, github_api.DEFAULT_USER_AGENT), (Named, "test-agent")):
            api, calls = self._api([b"{}"], cls=cls)
            api.get("/test")
            self.assertEqual(calls[0].get_header("User-agent"), expected)

    def test_under_the_guard_a_server_error_is_sent_one_time(self):
        error = self._error(503)
        api, calls = self._api([error, b"{}"])
        api._no_resend = True
        with self.assertRaises(github_api.Unanswered) as caught:
            api.post("/test", {})
        self.assertIs(caught.exception.cause, error)
        self.assertEqual(len(calls), 1)

    def test_under_the_guard_a_lost_answer_is_sent_one_time(self):
        for lost in (urllib.error.URLError("reset"), _response(http.client.IncompleteRead(b""))):
            api, calls = self._api([lost, b"{}"])
            api._no_resend = True
            with self.assertRaises(github_api.Unanswered) as caught:
                api.post("/test", {})
            self.assertIsInstance(caught.exception.cause, github_api.CONNECTION_ERRORS)
            self.assertEqual(len(calls), 1)

    def test_under_the_guard_a_rate_limit_is_sent_again(self):
        api, calls = self._api([self._error(429, {"Retry-After": "1"}), b'{"ok": true}'])
        api._no_resend = True
        self.assertEqual(api.post("/test", {}), {"ok": True})
        self.assertEqual(len(calls), 2)

    def test_without_the_guard_a_server_error_and_a_lost_answer_are_sent_again(self):
        api, calls = self._api([self._error(503), _response(http.client.IncompleteRead(b"")), b'{"ok": true}'])
        self.assertEqual(api.post("/test", {}), {"ok": True})
        self.assertEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main()
