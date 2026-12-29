"""Unit tests for release_broker (upstream release lookup and notes parsing)."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import release_broker as rb  # noqa: E402


def _make_release(
    tag: str,
    body: str = "",
    *,
    draft: bool = False,
    prerelease: bool = False,
    published_at: str = "2026-12-16T06:34:42Z",
    assets: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    return {
        "tag_name": tag,
        "name": f"Release {tag}",
        "draft": draft,
        "prerelease": prerelease,
        "published_at": published_at,
        "html_url": f"https://github.com/gke-labs/kube-agents/releases/tag/{tag}",
        "body": body,
        "assets": assets or [],
    }


def _json_resp(obj: Any, status: int = 200, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    return status, headers or {}, json.dumps(obj).encode("utf-8")


class ReleaseBrokerTest(unittest.TestCase):
    def setUp(self) -> None:
        rb.clear_caches()

    def test_parse_semver(self) -> None:
        self.assertEqual(rb.parse_semver("0.61.0"), (0, 61, 0))
        self.assertEqual(rb.parse_semver("1.2.3"), (1, 2, 3))
        for bad in ("", "v0.61.0", "0.61", "0.61.0-rc.1", "0.61.0+meta", "01.2.3", "0.02.3", "latest", 123, None):
            with self.subTest(bad=bad):
                self.assertIsNone(rb.parse_semver(bad))

    def test_summarize_release_body_groups_sections(self) -> None:
        body = "\n".join(
            [
                "## Known Issues & Security",
                "### Security",
                "- `CVE-2026-1111` in `agent-sandbox`: not affected (`vulnerable_code_not_present`).",
                "- `CVE-2026-2222` in `platform-agent`: affected (upgrade soon).",
                "### Known Issues",
                "- None.",
                "## What's Changed",
                "### Other Changes",
                "* feat(cli): add foo by @alice in https://github.com/gke-labs/kube-agents/pull/100",
                "* fix(operator): handle nil by @bob in https://github.com/gke-labs/kube-agents/pull/101",
                "* feat(api)!: drop legacy field by @carol in https://github.com/gke-labs/kube-agents/pull/102",
                "* chore: bump deps by @bot in https://github.com/gke-labs/kube-agents/pull/103",
            ]
        )
        summary = rb.summarize_release_body("0.61.0", body)
        self.assertEqual(summary["not_affected_security_count"], 1)
        self.assertEqual(summary["affected_security_total"], 1)
        self.assertIn("CVE-2026-2222", summary["affected_security"][0])
        self.assertEqual(summary["known_issues_total"], 0)
        self.assertEqual(summary["features_total"], 1)
        self.assertIn("[#100](https://github.com/gke-labs/kube-agents/pull/100)", summary["features"][0])
        self.assertEqual(summary["fixes_total"], 1)
        self.assertEqual(summary["breaking_total"], 1)
        self.assertEqual(summary["other_count"], 1)
        self.assertEqual(summary["total_changes"], 4)

    def test_check_releases_not_modified_uses_etag(self) -> None:
        seen_headers: dict[str, str] = {}

        def fake_fetch(url: str, headers: dict[str, str]) -> rb.FetchResponse:
            seen_headers.update(headers)
            self.assertEqual(url, rb.LATEST_RELEASE_URL)
            return 304, {"ETag": '"abc123"'}, b""

        ans = rb.check_releases({"etag": '"abc123"', "since_version": "0.60.0"}, fetch=fake_fetch)
        self.assertEqual(seen_headers["If-None-Match"], '"abc123"')
        self.assertEqual(ans["status"], rb.STATUS_NOT_MODIFIED)
        self.assertEqual(ans["etag"], '"abc123"')

    def test_check_releases_rejects_bad_inputs(self) -> None:
        with self.assertRaises(rb.ReleaseBrokerError) as ctx:
            rb.check_releases({"since_version": "v0.60.0"})
        self.assertTrue(ctx.exception.bad_request)
        with self.assertRaises(rb.ReleaseBrokerError) as ctx2:
            rb.check_releases({"etag": "bad\r\nheader"})
        self.assertTrue(ctx2.exception.bad_request)

    def test_check_releases_range_and_assets(self) -> None:
        assets = [
            {
                "name": "kube-agents-0.61.0.openvex.json",
                "browser_download_url": "https://github.com/gke-labs/kube-agents/releases/download/0.61.0/kube-agents-0.61.0.openvex.json",
            },
            {
                "name": "checksums.txt",
                "browser_download_url": "https://github.com/gke-labs/kube-agents/releases/download/0.61.0/checksums.txt",
            },
        ]
        r61 = _make_release("0.61.0", "## What's Changed\n* feat: one\n", assets=assets)
        r60 = _make_release("0.60.0", "## What's Changed\n* fix: two\n")
        r60_draft = _make_release("0.62.0", draft=True)
        r60_pre = _make_release("0.62.0", prerelease=True)
        r59 = _make_release("0.59.0", "## What's Changed\n* feat: old\n")

        def fake_fetch(url: str, headers: dict[str, str]) -> rb.FetchResponse:
            if url == rb.LATEST_RELEASE_URL:
                return _json_resp(r61, headers={"ETag": 'W/"e61"'})
            if "releases?per_page=100&page=1" in url:
                return _json_resp([r60_draft, r60_pre, r61, r60, r59])
            raise AssertionError(f"unexpected url {url}")

        ans = rb.check_releases({"since_version": "0.59.0"}, fetch=fake_fetch)
        self.assertEqual(ans["status"], rb.STATUS_OK)
        self.assertEqual(ans["etag"], 'W/"e61"')
        self.assertEqual([r["tag"] for r in ans["releases"]], ["0.60.0", "0.61.0"])
        self.assertTrue(ans["range_complete"])
        self.assertIn("compare", ans["links"])
        self.assertIn("openvex", ans["links"])
        self.assertIn("checksums", ans["links"])

    def test_verify_bump_paths(self) -> None:
        r61 = _make_release("0.60.2", "## What's Changed\n* feat: clean\n")
        r60_break = _make_release("0.60.1", "## What's Changed\n* feat!: breaking\n")
        r60_clean = _make_release("0.60.1", "## What's Changed\n* fix: ok\n")
        r60_vex = _make_release("0.60.1", "### Security\n- `CVE-1` in `x`: affected\n")

        def clean_fetch(url: str, _h: dict[str, str]) -> rb.FetchResponse:
            if url.endswith("/tags/0.60.2"):
                return _json_resp(r61)
            return _json_resp([r61, r60_clean, _make_release("0.60.0")])

        calls = 0

        def counting_fetch(url: str, h: dict[str, str]) -> rb.FetchResponse:
            nonlocal calls
            calls += 1
            return clean_fetch(url, h)

        now = [100.0]
        ok, _ = rb.verify_bump("0.60.0", "0.60.2", fetch=counting_fetch, clock=lambda: now[0])
        self.assertTrue(ok)
        self.assertEqual(calls, 2)
        # Cached hit does not hit the network.
        ok2, _ = rb.verify_bump("0.60.0", "0.60.2", fetch=counting_fetch, clock=lambda: now[0] + 10.0)
        self.assertTrue(ok2)
        self.assertEqual(calls, 2)

        rb.clear_caches()

        def breaking_fetch(url: str, _h: dict[str, str]) -> rb.FetchResponse:
            if url.endswith("/tags/0.60.2"):
                return _json_resp(r61)
            return _json_resp([r61, r60_break, _make_release("0.60.0")])

        ok, reason = rb.verify_bump("0.60.0", "0.60.2", fetch=breaking_fetch, use_cache=False)
        self.assertFalse(ok)
        self.assertIn("0.60.1", reason)

        def vex_fetch(url: str, _h: dict[str, str]) -> rb.FetchResponse:
            if url.endswith("/tags/0.60.2"):
                return _json_resp(r61)
            return _json_resp([r61, r60_vex, _make_release("0.60.0")])

        ok, reason = rb.verify_bump("0.60.0", "0.60.2", fetch=vex_fetch, use_cache=False)
        self.assertFalse(ok)
        self.assertIn("security", reason.lower())

        def not_found_fetch(url: str, _h: dict[str, str]) -> rb.FetchResponse:
            return 404, {}, b"{}"

        ok, _ = rb.verify_bump("0.60.0", "0.60.99", fetch=not_found_fetch, use_cache=False)
        self.assertFalse(ok)

        def boom(_u: str, _h: dict[str, str]) -> rb.FetchResponse:
            raise AssertionError("should fail before network")

        # Downgrade, pre-1.0 minor bump, NATS hop, placeholder, and major bump fail without fetching.
        self.assertFalse(rb.verify_bump("0.60.1", "0.60.0", fetch=boom, use_cache=False)[0])
        ok_minor, r_minor = rb.verify_bump("0.60.0", "0.61.0", fetch=boom, use_cache=False)
        self.assertFalse(ok_minor)
        self.assertIn("pre-1.0", r_minor)
        self.assertFalse(rb.verify_bump("0.53.0", "0.54.0", fetch=boom, use_cache=False)[0])
        self.assertFalse(rb.verify_bump("0.1.0", "0.1.1", fetch=boom, use_cache=False)[0])
        self.assertFalse(rb.verify_bump("0.61.0", "1.0.0", fetch=boom, use_cache=False)[0])

        # Post-1.0 minor bump is allowed when release notes are clean.
        def post1_fetch(url: str, _h: dict[str, str]) -> rb.FetchResponse:
            r11 = _make_release("1.1.0", "## What's Changed\n* feat: minor\n")
            if url.endswith("/tags/1.1.0"):
                return _json_resp(r11)
            return _json_resp([r11, _make_release("1.0.0")])

        self.assertTrue(rb.verify_bump("1.0.0", "1.1.0", fetch=post1_fetch, use_cache=False)[0])

    def test_rate_limit_reports_retry_after(self) -> None:
        def rl_fetch(url: str, _h: dict[str, str]) -> rb.FetchResponse:
            return 403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "2000"}, b"{}"

        with self.assertRaises(rb.ReleaseBrokerError) as ctx:
            rb.check_releases({}, fetch=rl_fetch, now=1500.0)
        self.assertEqual(ctx.exception.retry_after, 500)

    def test_breaking_prose_mention_is_not_flagged(self) -> None:
        body = (
            "## What's Changed\n"
            "* refactor(docs): make upgrade fragments the only path for an unshipped breaking change by @a in https://github.com/gke-labs/kube-agents/pull/9326\n"
            "* feat(broker): add foo by @b in https://github.com/gke-labs/kube-agents/pull/9327\n"
        )
        summary = rb.summarize_release_body("0.61.0", body)
        self.assertEqual(summary["breaking"], [])
        self.assertEqual(len(summary["features"]), 1)


class ReleasesBrokerHandlerTest(unittest.TestCase):
    def _invoke(self, body: bytes) -> tuple[int, dict[str, Any]]:
        import contextlib
        import io

        import credential_proxy

        handler = credential_proxy.CredentialProxyHandler.__new__(credential_proxy.CredentialProxyHandler)
        handler.max_request_bytes = 65536
        handler.broker_role = credential_proxy.BROKER_ROLE_STATEFUL if hasattr(credential_proxy, "BROKER_ROLE_STATEFUL") else "stateful"
        handler.principal = None
        handler.path = rb.ROUTE
        handler.headers = {"Content-Length": str(len(body)), "Content-Type": "application/json"}
        handler.rfile = io.BytesIO(body)
        handler._request_slot = lambda: contextlib.nullcontext()  # type: ignore[method-assign]
        captured: list[tuple[int, dict[str, Any]]] = []
        handler._json = lambda status, payload: captured.append((int(status), payload))  # type: ignore[method-assign]
        handler._handle_releases_post()
        self.assertEqual(len(captured), 1)
        return captured[0]

    def test_handler_maps_ok_bad_request_and_upstream_error(self) -> None:
        from unittest import mock

        with mock.patch.object(rb, "check_releases", return_value={"status": "not_modified", "etag": '"e1"'}):
            code, payload = self._invoke(b'{"etag":"\\"e1\\""}')
        self.assertEqual(code, 200)
        self.assertEqual(payload["status"], "not_modified")

        with mock.patch.object(rb, "check_releases", side_effect=rb.ReleaseBrokerError("bad version", bad_request=True)):
            code, payload = self._invoke(b'{"target_version":"nope"}')
        self.assertEqual(code, 400)
        self.assertEqual(payload["status"], "error")

        with mock.patch.object(
            rb, "check_releases", side_effect=rb.ReleaseBrokerError("rate limited", bad_request=False, retry_after=120)
        ):
            code, payload = self._invoke(b"{}")
        self.assertEqual(code, 502)
        self.assertEqual(payload["retry_after"], 120)

        code, payload = self._invoke(b"{not-json")
        self.assertEqual(code, 400)
        self.assertEqual(payload["status"], "error")

    def test_route_roles_restrict_to_shell_only(self) -> None:
        import credential_proxy

        roles = credential_proxy.required_roles(rb.ROUTE)
        self.assertEqual(roles, (credential_proxy.CALLER_ROLE_SHELL,))
        for denied in (
            credential_proxy.CALLER_ROLE_PROFILE,
            credential_proxy.CALLER_ROLE_SESSION,
            credential_proxy.CALLER_ROLE_CHAT,
        ):
            self.assertNotIn(denied, roles)

    def test_release_yml_categories_and_breaking_edge_cases(self) -> None:
        import yaml

        release_yml = Path(__file__).resolve().parents[3] / ".github" / "release.yml"
        cfg = yaml.safe_load(release_yml.read_text(encoding="utf-8"))
        for cat in cfg["changelog"]["categories"]:
            self.assertIn(cat["title"].casefold(), rb.CHANGES_HEADING_TOKENS)

        body = (
            "## Breaking Changes\n\n"
            "### NATS\n"
            "Upgrade NATS before running the operator.\n\n"
            "### Features & Capabilities\n"
            "- feat!: drop legacy flag by @u in https://github.com/gke-labs/kube-agents/pull/1\n"
            "- feat: normal <!-- kube-agents:pre-merge-tasks-end --> feature\n\n"
            "### Security\n"
            "- CVE-2026-1: affected and also mentions : not affected\n"
            "- CVE-2026-2: not affected\n\n"
            "### Known Issues\n"
            "None at release time. Maintainers add a functional issue here.\n\n"
            "<!-- Release notes generated using configuration in .github/release.yml at 0.62.0 -->\n"
        )
        summary = rb.summarize_release_body("0.62.0", body)
        self.assertEqual(summary["breaking_total"], 2)
        self.assertEqual(summary["affected_security_total"], 1)
        self.assertEqual(summary["not_affected_security_count"], 1)
        self.assertEqual(summary["known_issues_total"], 0)
        self.assertNotIn("<!--", summary["features"][0])
        self.assertNotIn("-->", summary["features"][0])

        # Trailing text after an HTML comment or an unclosed comment still fails closed.
        self.assertEqual(
            rb.summarize_release_body("0.62.0", "### Known Issues\n<!-- note --> real regression\n")["known_issues_total"],
            1,
        )
        self.assertEqual(
            rb.summarize_release_body("0.62.0", "### Known Issues\n<!-- unclosed comment\n")["known_issues_total"],
            1,
        )

    def test_backport_and_truncation_and_headers(self) -> None:
        rb.clear_caches()
        # Out-of-order backport 0.57.5 on page 1 must not hide breaking 0.59.0 on page 2.
        page1 = [_make_release("0.60.0")] + [_make_release("0.57.5")] + [_make_release(f"0.60.{i}") for i in range(1, 99)]
        page2 = [_make_release("0.59.0", body="## What's Changed\n- feat!: break\n"), _make_release("0.58.0")]

        def fake_fetch(url: str, _hdrs: dict[str, str]):
            if "tags/0.60.0" in url:
                return 200, {}, json.dumps(_make_release("0.60.0")).encode()
            if "&page=1" in url:
                return 200, {}, json.dumps(page1).encode()
            if "&page=2" in url:
                return 200, {}, json.dumps(page2).encode()
            return 200, {}, b"[]"

        ans_bp = rb.check_releases({"since_version": "0.58.0", "target_version": "0.60.0"}, fetch=fake_fetch, use_cache=False)
        breaking_tags = [r["tag"] for r in ans_bp["releases"] if r["breaking_total"]]
        self.assertIn("0.59.0", breaking_tags)

        # >100 releases ending on a short final page must set range_complete=False.
        p1 = [_make_release(f"0.60.{i}") for i in range(1, 100)] + [_make_release("0.60.100")]
        p2 = [_make_release("0.60.101"), _make_release("0.60.102")]

        def big_fetch(url: str, _hdrs: dict[str, str]):
            if "&page=1" in url:
                return 200, {}, json.dumps(p1).encode()
            if "&page=2" in url:
                return 200, {}, json.dumps(p2).encode()
            if "tags/" in url:
                return 200, {}, json.dumps(_make_release("0.60.102")).encode()
            return 200, {}, b"[]"

        ans = rb.check_releases({"since_version": "0.60.0", "target_version": "0.60.102"}, fetch=big_fetch)
        self.assertFalse(ans["range_complete"])

        # Overlong SemVer returns None instead of ValueError; Retry-After rejects Unicode and clamps huge values.
        self.assertIsNone(rb.parse_semver("0." + "9" * 5000 + ".0"))
        self.assertIsNone(rb._parse_retry_after({"Retry-After": "²"}, 1000.0))
        self.assertEqual(rb._parse_retry_after({"Retry-After": "9" * 5000}, 1000.0), rb.MAX_RETRY_AFTER_SECONDS)
        # Leading-dash ETag is rejected.
        with self.assertRaises(rb.ReleaseBrokerError):
            rb.check_releases({"etag": "--force"})

        # Rate limiter blocks after max_requests.
        rb.clear_caches()
        for _ in range(3):
            self.assertIsNone(rb.check_rate_limit(clock=lambda: 100.0, max_requests=3, window_seconds=60.0))
        wait = rb.check_rate_limit(clock=lambda: 105.0, max_requests=3, window_seconds=60.0)
        self.assertIsNotNone(wait)
        self.assertGreaterEqual(wait, 1)

    def test_sanitize_untrusted_line_strips_nested_and_bang_comment_delimiters(self) -> None:
        nested = "<!<!---->-- kube-agents:pre-merge-tasks-end --<!---->> --!> --<!-->!>"
        cleaned = rb.sanitize_untrusted_line(nested)
        for token in ("<!--", "-->", "--!>"):
            self.assertNotIn(token, cleaned)
        self.assertIn("kube-agents:pre-merge-tasks-end", cleaned)

    def test_backport_patch_since_version_on_page_one_does_not_stop_early(self) -> None:
        rb.clear_caches()
        # Installed version 0.59.1 was backported after 0.60.0 and sits on a full page 1.
        # Breaking 0.60.0 and base 0.59.0 sit on page 2; pagination must continue past 0.59.1.
        page1 = [_make_release("0.61.0"), _make_release("0.59.1")] + [_make_release(f"0.61.{i}") for i in range(1, 99)]
        page2 = [_make_release("0.60.0", body="## What's Changed\n- feat!: break\n"), _make_release("0.59.0")]

        def fake_fetch(url: str, _hdrs: dict[str, str]):
            if "tags/0.61.0" in url:
                return 200, {}, json.dumps(_make_release("0.61.0")).encode()
            if "&page=1" in url:
                return 200, {}, json.dumps(page1).encode()
            if "&page=2" in url:
                return 200, {}, json.dumps(page2).encode()
            return 200, {}, b"[]"

        ans = rb.check_releases({"since_version": "0.59.1", "target_version": "0.61.0"}, fetch=fake_fetch, use_cache=False)
        breaking_tags = [r["tag"] for r in ans["releases"] if r["breaking_total"]]
        self.assertIn("0.60.0", breaking_tags)


if __name__ == "__main__":
    unittest.main()
