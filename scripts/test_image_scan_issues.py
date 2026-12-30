"""Unit tests for scripts/image_scan_issues.py and its workflow wiring."""

from __future__ import annotations

import contextlib
import datetime
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

import yaml

REPO = Path(__file__).resolve().parent.parent
WORKFLOW = REPO / ".github" / "workflows" / "image-scan.yml"
SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import image_scan_issues as mod  # noqa: E402

TODAY = datetime.datetime(2026, 12, 20, 12, 0, 0, tzinfo=datetime.timezone.utc)
REPO_NAME = "gke-labs/kube-agents"


def make_vuln(
    vuln_id: str,
    pkg: str,
    severity: str = "HIGH",
    installed: str = "1.0.0",
    fixed: str = "1.0.1",
    published: str | None = "2026-12-10T00:00:00Z",
    url: str | None = None,
) -> dict:
    item: dict[str, object] = {
        "VulnerabilityID": vuln_id,
        "PkgName": pkg,
        "Severity": severity,
        "InstalledVersion": installed,
        "FixedVersion": fixed,
    }
    if published is not None:
        item["PublishedDate"] = published
    if url is not None:
        item["PrimaryURL"] = url
    return item


def make_scan(*vulns: dict, target: str = "OS Packages") -> dict:
    return {"Results": [{"Target": target, "Vulnerabilities": list(vulns)}]}


def make_issue(
    number: int,
    title: str,
    body: str,
    *,
    state: str = "open",
    creator: str = mod.BOT_LOGIN,
    labels: list[str] | None = None,
    assignees: list[str] | None = None,
    is_pr: bool = False,
) -> dict:
    issue: dict[str, object] = {
        "number": number,
        "state": state,
        "title": title,
        "body": body,
        "user": {"login": creator},
        "labels": [{"name": name} for name in (labels or [])],
        "assignees": [{"login": login} for login in (assignees or [])],
    }
    if is_pr:
        issue["pull_request"] = {"url": f"https://api.github.com/repos/{REPO_NAME}/pulls/{number}"}
    return issue


class FakeGitHub:
    """Minimal in-memory HTTP opener for GuardedGitHubAPI tests."""

    def __init__(
        self,
        issues_by_label: dict[str, list[dict]] | None = None,
        search_items: dict[str, list[dict]] | None = None,
        refuse_assignee: bool = False,
        fail_search: bool = False,
        bad_list_page: bool = False,
        fail_create_after: int | None = None,
    ):
        self.issues_by_label = issues_by_label or {}
        self.search_items = search_items or {}
        self.refuse_assignee = refuse_assignee
        self.fail_search = fail_search
        self.bad_list_page = bad_list_page
        self.fail_create_after = fail_create_after
        self.calls: list[tuple[str, str, dict | None]] = []
        self.next_number = 100
        self.create_attempts = 0
        self.created_count = 0

    def __call__(self, request):
        parsed = urllib.parse.urlparse(request.full_url)
        method = request.get_method()
        payload = json.loads(request.data.decode("utf-8")) if request.data else None
        self.calls.append((method, f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path, payload))
        params = urllib.parse.parse_qs(parsed.query)

        if method == "GET" and parsed.path == f"/repos/{REPO_NAME}/issues":
            if self.bad_list_page:
                return self._ok({"not": "a list"})
            label = params.get("labels", [""])[0]
            page = int(params.get("page", ["1"])[0])
            items = self.issues_by_label.get(label, [])
            start = (page - 1) * mod.PER_PAGE
            return self._ok(items[start : start + mod.PER_PAGE])

        if method == "GET" and parsed.path == "/search/issues":
            if self.fail_search:
                raise urllib.error.HTTPError(request.full_url, 500, "boom", {}, io.BytesIO(b"{}"))
            q = params.get("q", [""])[0]
            for term, items in self.search_items.items():
                if f'"{term}"' in q:
                    return self._ok({"items": items})
            return self._ok({"items": []})

        if method == "POST" and parsed.path == f"/repos/{REPO_NAME}/labels":
            return self._ok(payload or {})

        if method == "POST" and parsed.path == f"/repos/{REPO_NAME}/issues":
            self.create_attempts += 1
            if self.fail_create_after is not None and self.created_count >= self.fail_create_after:
                raise urllib.error.HTTPError(request.full_url, 502, "bad gateway", {}, io.BytesIO(b"{}"))
            if self.refuse_assignee and payload and payload.get("assignees"):
                raise urllib.error.HTTPError(request.full_url, 422, "unprocessable", {}, io.BytesIO(b"{}"))
            number = self.next_number
            self.next_number += 1
            self.created_count += 1
            return self._ok({"number": number, "state": "open", **(payload or {})})

        if method == "PATCH" and parsed.path.startswith(f"/repos/{REPO_NAME}/issues/"):
            number = int(parsed.path.rsplit("/", 1)[1])
            return self._ok({"number": number, "state": "open", **(payload or {})})

        raise AssertionError(f"unexpected request: {method} {request.full_url}")

    @staticmethod
    def _ok(data):
        return contextlib.nullcontext(io.BytesIO(json.dumps(data).encode("utf-8")))

    def created(self) -> list[dict]:
        return [
            payload
            for method, path, payload in self.calls
            if method == "POST" and path == f"/repos/{REPO_NAME}/issues" and payload is not None
        ]

    def updated(self) -> list[tuple[int, dict]]:
        result = []
        for method, path, payload in self.calls:
            if method == "PATCH" and path.startswith(f"/repos/{REPO_NAME}/issues/") and payload is not None:
                result.append((int(path.rsplit("/", 1)[1]), payload))
        return result


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.work_dir = self.root / "work"
        self.scan_dir = self.work_dir / "scan"
        self.reduced_dir = self.work_dir / "reduced"
        self.scan_dir.mkdir(parents=True)
        self.reduced_dir.mkdir(parents=True)
        self.openvex = self.root / "openvex_statements.json"
        self.openvex.write_text(json.dumps({"statements": []}), encoding="utf-8")
        self.summary = self.root / "summary.md"

    def tearDown(self):
        self.tmp.cleanup()

    def write_scan(self, image: str, data: object) -> None:
        text = data if isinstance(data, str) else json.dumps(data)
        (self.scan_dir / f"{image}.json").write_text(text, encoding="utf-8")

    def run_cli(self, *extra: str, github: FakeGitHub | None = None, env: dict[str, str] | None = None, now=TODAY):
        gh = github or FakeGitHub()
        merged_env = {
            "GITHUB_TOKEN": "test-token",
            "GITHUB_REPOSITORY": REPO_NAME,
            "GITHUB_REF": mod.MAIN_REF,
            "GITHUB_EVENT_NAME": "schedule",
        }
        if env:
            merged_env.update(env)
        argv = [
            "--work",
            str(self.work_dir),
            "--openvex",
            str(self.openvex),
            "--summary",
            str(self.summary),
            *extra,
        ]
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, merged_env, clear=True), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = mod.main(argv, opener=gh, now=now, sleep=lambda _: None)
        return code, out.getvalue(), err.getvalue(), gh


class GroupingAndFilteringTest(WorkspaceTest):
    def test_fixable_grouped_by_pkg_and_fixed_with_exact_severity_breakdown(self):
        self.write_scan(
            "platform-agent",
            make_scan(
                make_vuln("CVE-2026-0001", "urllib3", "HIGH", "2.5.0", "2.6.0, 2.6.1", "2026-12-08T10:00:00Z"),
                make_vuln("CVE-2026-0002", "urllib3", "CRITICAL", "2.5.0", "2.6.0,2.6.1", "2026-12-05T10:00:00Z"),
                make_vuln("CVE-2026-0003", "urllib3", "MEDIUM", "2.5.0", "2.6.0", "2026-12-01T00:00:00Z"),
            ),
        )
        self.write_scan(
            "agent-sandbox",
            make_scan(make_vuln("CVE-2026-0001", "urllib3", "HIGH", "2.4.0", "2.6.0, 2.6.1", "2026-12-09T00:00:00Z")),
        )
        code, _, _, gh = self.run_cli("--assignee", "kube-agents-robot", "--release", "0.62.0")
        self.assertEqual(code, 0)
        created = gh.created()
        self.assertEqual(len(created), 1)
        issue = created[0]
        self.assertEqual(issue["labels"], [mod.LABEL_REMEDIATION])
        self.assertEqual(issue["assignees"], ["kube-agents-robot"])
        self.assertIn("<!-- image-scan-key: fix:urllib3:2.6.0,2.6.1 -->", issue["body"])
        self.assertIn("1 Critical and 1 High finding(s)", issue["body"])
        self.assertIn("2026-12-12", issue["body"])  # 2026-12-05 + 7 days
        self.assertIn("`platform-agent`", issue["body"])
        self.assertIn("`agent-sandbox`", issue["body"])
        self.assertIn("`2.4.0`, `2.5.0`", issue["body"])
        self.assertIn("CVE-2026-0001", issue["body"])
        self.assertIn("CVE-2026-0002", issue["body"])
        self.assertNotIn("CVE-2026-0003", issue["body"])

    def test_unfixed_filtered_by_openvex_and_inventory_and_never_assigned(self):
        self.openvex.write_text(
            json.dumps(
                {
                    "statements": [
                        {"vulnerability": "CVE-2026-60002", "images": ["agent-sandbox"], "applies_from": "0.55.0"},
                        {"vulnerability": "CVE-2026-60002", "images": ["upcoming-img"], "applies_from": "0.63.0"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        inventory = self.root / "images.json"
        inventory.write_text(
            json.dumps(
                {
                    "images": [
                        {"name": "agent-sandbox", "origin": "first-party"},
                        {"name": "platform-agent", "origin": "first-party"},
                        {"name": "upcoming-img", "origin": "first-party"},
                        {"name": "litellm", "origin": "third-party"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        self.write_scan("agent-sandbox", make_scan(make_vuln("CVE-2026-60002", "openssh-client", "CRITICAL", "1:10.0", "")))
        self.write_scan("upcoming-img", make_scan(make_vuln("CVE-2026-60002", "openssh-client", "CRITICAL", "1:10.0", "")))
        self.write_scan("platform-agent", make_scan(make_vuln("CVE-2026-60002", "openssh-client", "CRITICAL", "1:10.0", "")))
        self.write_scan(
            "litellm",
            make_scan(
                make_vuln("CVE-2026-60002", "openssh-client", "CRITICAL", "1:10.0", ""),
                make_vuln("CVE-2026-60003", "urllib3", "HIGH", "2.0", "2.1"),
            ),
        )
        code, _, _, gh = self.run_cli("--assignee", "kube-agents-robot", "--inventory", str(inventory), "--release", "0.62.0")
        self.assertEqual(code, 0)
        created = gh.created()
        self.assertEqual(len(created), 2)
        vex = next(item for item in created if item["labels"] == [mod.LABEL_VEX])
        fix = next(item for item in created if item["labels"] == [mod.LABEL_REMEDIATION])
        self.assertNotIn("assignees", vex)
        self.assertIn("<!-- image-scan-key: vex:CVE-2026-60002 -->", vex["body"])
        self.assertIn("`platform-agent`", vex["body"])
        self.assertNotIn("`agent-sandbox`", vex["body"])
        self.assertNotIn("`upcoming-img`", vex["body"])
        self.assertNotIn("`litellm`", vex["body"])
        # Third-party image still gets fixable remediation issue.
        self.assertIn("`litellm`", fix["body"])

    def test_missing_published_date_falls_back_to_today_plus_7(self):
        self.write_scan("api", make_scan(make_vuln("CVE-2026-9999", "openssl", "HIGH", "3.0", "3.1", published=None)))
        code, _, _, gh = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn("2026-12-27 (today UTC; no PublishedDate in scan)", gh.created()[0]["body"])

    def test_malformed_and_empty_trivy_json_skipped_gracefully(self):
        self.write_scan("empty", "")
        self.write_scan("broken", "{not-json")
        self.write_scan("list", "[]")
        self.write_scan("bad-results", json.dumps({"Results": "nope"}))
        self.write_scan("good", make_scan(make_vuln("CVE-2026-1111", "curl", "HIGH", "8.0", "8.1")))
        code, _, err, gh = self.run_cli()
        self.assertEqual(code, 0)
        self.assertEqual(len(gh.created()), 1)
        for name in ("empty.json", "broken.json", "list.json", "bad-results.json"):
            self.assertIn(name, err)


class DeduplicationAndSafetyTest(WorkspaceTest):
    def test_marker_idempotent_keep_update_title_and_skip_human_or_closed(self):
        self.write_scan("api", make_scan(make_vuln("CVE-2026-1111", "urllib3", "HIGH", "2.0", "2.1", "2026-12-01T00:00:00Z")))
        code, _, _, gh1 = self.run_cli("--assignee", "kube-agents-robot")
        self.assertEqual(code, 0)
        body = gh1.created()[0]["body"]
        title = gh1.created()[0]["title"]

        # Closed issue with same marker prevents re-filing on subsequent daily scan.
        closed = make_issue(11, title, body, state="closed", labels=[mod.LABEL_REMEDIATION])
        gh_closed = FakeGitHub(issues_by_label={mod.LABEL_REMEDIATION: [closed]})
        code, out, _, _ = self.run_cli("--assignee", "kube-agents-robot", github=gh_closed)
        self.assertEqual(code, 0)
        self.assertIn("closed issue #11", out)
        self.assertEqual(gh_closed.created(), [])

        # Identical open bot issue is kept without PATCH or POST.
        existing = make_issue(12, title, body, labels=[mod.LABEL_REMEDIATION], assignees=["kube-agents-robot"])
        gh2 = FakeGitHub(issues_by_label={mod.LABEL_REMEDIATION: [existing]})
        code, out, _, _ = self.run_cli("--assignee", "kube-agents-robot", github=gh2)
        self.assertEqual(code, 0)
        self.assertIn("keep     #12", out)
        self.assertEqual(gh2.updated(), [])

        # Escalating to CRITICAL updates both title and body.
        self.write_scan(
            "api",
            make_scan(
                make_vuln("CVE-2026-1111", "urllib3", "HIGH", "2.0", "2.1", "2026-12-01T00:00:00Z"),
                make_vuln("CVE-2026-1112", "urllib3", "CRITICAL", "2.0", "2.1", "2026-12-01T00:00:00Z"),
            ),
        )
        gh3 = FakeGitHub(issues_by_label={mod.LABEL_REMEDIATION: [existing]})
        code, out, _, _ = self.run_cli("--assignee", "kube-agents-robot", github=gh3)
        self.assertEqual(code, 0)
        self.assertIn("update   #12", out)
        self.assertEqual(len(gh3.updated()), 1)
        self.assertIn("CRITICAL, 2 CVEs", gh3.updated()[0][1]["title"])

        # Closed issue for same release and same image set prevents daily re-filing.
        code, _, _, gh_rel = self.run_cli("--assignee", "kube-agents-robot", "--release", "0.62.0")
        self.assertEqual(code, 0)
        rel_body = gh_rel.created()[0]["body"]
        rel_title = gh_rel.created()[0]["title"]
        self.assertIn("<!-- image-scan-release: 0.62.0 -->", rel_body)
        self.assertIn("<!-- image-scan-images: api -->", rel_body)
        closed_rel = make_issue(16, rel_title, rel_body, state="closed", labels=[mod.LABEL_REMEDIATION])
        gh_same_rel = FakeGitHub(issues_by_label={mod.LABEL_REMEDIATION: [closed_rel]})
        code, out, _, _ = self.run_cli("--assignee", "kube-agents-robot", "--release", "0.62.0", github=gh_same_rel)
        self.assertEqual(code, 0)
        self.assertIn("closed issue #16", out)
        self.assertEqual(gh_same_rel.created(), [])

        # Closed issue for an older release does NOT suppress re-filing on the new release.
        gh_new_rel = FakeGitHub(issues_by_label={mod.LABEL_REMEDIATION: [closed_rel]})
        code, out, _, _ = self.run_cli("--assignee", "kube-agents-robot", "--release", "0.63.0", github=gh_new_rel)
        self.assertEqual(code, 0)
        self.assertIn("open     fix:urllib3:2.1", out)
        self.assertEqual(len(gh_new_rel.created()), 1)
        self.assertIn("<!-- image-scan-release: 0.63.0 -->", gh_new_rel.created()[0]["body"])

        # Open issue still deduplicates across release and image-list changes (updated in place).
        open_rel = make_issue(17, rel_title, rel_body, labels=[mod.LABEL_REMEDIATION], assignees=["kube-agents-robot"])
        self.write_scan("worker", make_scan(make_vuln("CVE-2026-1111", "urllib3", "HIGH", "2.0", "2.1", "2026-12-01T00:00:00Z")))
        gh_open_rel = FakeGitHub(issues_by_label={mod.LABEL_REMEDIATION: [open_rel]})
        code, out, _, _ = self.run_cli("--assignee", "kube-agents-robot", "--release", "0.63.0", github=gh_open_rel)
        self.assertEqual(code, 0)
        self.assertIn("update   #17", out)
        self.assertEqual(gh_open_rel.created(), [])
        self.assertEqual(len(gh_open_rel.updated()), 1)
        self.assertIn("<!-- image-scan-release: 0.63.0 -->", gh_open_rel.updated()[0][1]["body"])
        self.assertIn("<!-- image-scan-images: api worker -->", gh_open_rel.updated()[0][1]["body"])

        # Closed issue for the same release missing a newly affected image re-files.
        gh_new_img = FakeGitHub(issues_by_label={mod.LABEL_REMEDIATION: [closed_rel]})
        code, out, _, _ = self.run_cli("--assignee", "kube-agents-robot", "--release", "0.62.0", github=gh_new_img)
        self.assertEqual(code, 0)
        self.assertIn("open     fix:urllib3:2.1", out)
        self.assertEqual(len(gh_new_img.created()), 1)
        self.assertIn("<!-- image-scan-images: api worker -->", gh_new_img.created()[0]["body"])

        # Closed legacy issue with missing/truncated image list fails open and re-files.
        legacy_unparseable = make_issue(
            18,
            rel_title,
            "<!-- image-scan-key: fix:urllib3:2.1 -->\n- **Release scanned:** `0.62.0`\n",
            state="closed",
            labels=[mod.LABEL_REMEDIATION],
        )
        legacy_truncated = make_issue(
            19,
            rel_title,
            "<!-- image-scan-key: fix:urllib3:2.1 -->\n- **Release scanned:** `0.62.0`\n\n## Affected images\n\n- `api`\n- and 2 more\n",
            state="closed",
            labels=[mod.LABEL_REMEDIATION],
        )
        for legacy in (legacy_unparseable, legacy_truncated):
            gh_legacy = FakeGitHub(issues_by_label={mod.LABEL_REMEDIATION: [legacy]})
            code, _, _, _ = self.run_cli("--assignee", "kube-agents-robot", "--release", "0.62.0", github=gh_legacy)
            self.assertEqual(code, 0)
            self.assertEqual(len(gh_legacy.created()), 1)

        # Human-owned, human-assigned, and needs-human issues are skipped.
        human = make_issue(13, title, body, creator="alice", labels=[mod.LABEL_REMEDIATION])
        claimed = make_issue(14, title, body, labels=[mod.LABEL_REMEDIATION], assignees=["alice"])
        needs_human = make_issue(15, title, body, labels=[mod.LABEL_REMEDIATION, mod.NEEDS_HUMAN_LABEL])
        for issue in (human, claimed, needs_human):
            gh_skip = FakeGitHub(issues_by_label={mod.LABEL_REMEDIATION: [issue]})
            code, out, _, _ = self.run_cli("--assignee", "kube-agents-robot", github=gh_skip)
            self.assertEqual(code, 0)
            self.assertIn(f"skip     #{issue['number']}", out)
            self.assertEqual(gh_skip.updated(), [])

    def test_closed_vex_issue_suppresses_same_release_and_re_files_new_image(self):
        self.write_scan("agent-sandbox", make_scan(make_vuln("CVE-2026-60002", "openssh-client", "CRITICAL", "1:10.0", "")))
        code, _, _, gh1 = self.run_cli("--release", "0.62.0")
        self.assertEqual(code, 0)
        created = gh1.created()[0]
        closed_vex = make_issue(25, created["title"], created["body"], state="closed", labels=[mod.LABEL_VEX])

        # Same release + same image -> skipped.
        gh_same = FakeGitHub(issues_by_label={mod.LABEL_VEX: [closed_vex]})
        code, out, _, _ = self.run_cli("--release", "0.62.0", github=gh_same)
        self.assertEqual(code, 0)
        self.assertIn("closed issue #25", out)
        self.assertEqual(gh_same.created(), [])

        # Legacy closed VEX issue without hidden metadata markers still parses release and bullets.
        legacy_vex = make_issue(
            26,
            created["title"],
            (
                "<!-- image-scan-key: vex:CVE-2026-60002 -->\n"
                "- **Release scanned:** `0.62.0`\n\n"
                "## Images missing OpenVEX coverage\n\n"
                "- `agent-sandbox`\n"
            ),
            state="closed",
            labels=[mod.LABEL_VEX],
        )
        gh_legacy = FakeGitHub(issues_by_label={mod.LABEL_VEX: [legacy_vex]})
        code, out, _, _ = self.run_cli("--release", "0.62.0", github=gh_legacy)
        self.assertEqual(code, 0)
        self.assertIn("closed issue #26", out)
        self.assertEqual(gh_legacy.created(), [])

        # Same release with newly affected image -> re-filed.
        self.write_scan("platform-agent", make_scan(make_vuln("CVE-2026-60002", "openssh-client", "CRITICAL", "1:10.0", "")))
        gh_spread = FakeGitHub(issues_by_label={mod.LABEL_VEX: [closed_vex]})
        code, out, _, _ = self.run_cli("--release", "0.62.0", github=gh_spread)
        self.assertEqual(code, 0)
        self.assertIn("open     vex:CVE-2026-60002", out)
        self.assertEqual(len(gh_spread.created()), 1)

    def test_preserves_fallback_due_date_with_crlf_and_skips_update_on_unscanned_image(self):
        self.write_scan("api", make_scan(make_vuln("CVE-2026-2222", "openssl", "HIGH", "3.0", "3.1", published=None)))
        self.write_scan("worker", make_scan(make_vuln("CVE-2026-2222", "openssl", "HIGH", "3.0", "3.1", published=None)))
        _, _, _, gh1 = self.run_cli(now=TODAY)
        body_day1 = gh1.created()[0]["body"]
        title_day1 = gh1.created()[0]["title"]
        crlf_body = body_day1.replace("\n", "\r\n")

        existing = make_issue(20, title_day1, crlf_body, labels=[mod.LABEL_REMEDIATION])
        tomorrow = TODAY + datetime.timedelta(days=1)
        gh2 = FakeGitHub(issues_by_label={mod.LABEL_REMEDIATION: [existing]})
        code, out, _, _ = self.run_cli(github=gh2, now=tomorrow)
        self.assertEqual(code, 0)
        self.assertIn("keep     #20", out)
        self.assertEqual(gh2.updated(), [])

        # Partial scan failure: worker failed to scan -> do not overwrite #20.
        (self.scan_dir / "worker.json").unlink()
        (self.reduced_dir / "worker.error").write_text("timeout\n", encoding="utf-8")
        gh3 = FakeGitHub(issues_by_label={mod.LABEL_REMEDIATION: [existing]})
        code, out, _, _ = self.run_cli(github=gh3, now=tomorrow)
        self.assertEqual(code, 0)
        self.assertIn("unscanned image(s) worker", out)
        self.assertEqual(gh3.updated(), [])

    def test_search_requires_remediation_signal_and_handles_search_failure(self):
        self.write_scan(
            "api",
            make_scan(
                make_vuln("CVE-2026-3001", "urllib3", "HIGH", "2.0", "2.1"),
                make_vuln("CVE-2026-3002", "helm", "HIGH", "3.15", "3.16"),
                make_vuln("CVE-2026-3003", "requests", "HIGH", "2.0", "2.1"),
            ),
        )
        gh = FakeGitHub(
            search_items={
                "urllib3": [make_issue(50, "build(images): bump urllib3 to 2.1", "pr", creator="alice", is_pr=True)],
                "helm": [make_issue(51, "feat(chart): add helm value for timeout", "unrelated", creator="bob", is_pr=True)],
                "requests": [make_issue(52, "security: address CVE-2026-3003 in requests", "issue", creator="bob")],
            }
        )
        code, out, _, _ = self.run_cli(github=gh)
        self.assertEqual(code, 0)
        self.assertIn("covered by open PR #50", out)
        self.assertIn("covered by human-owned issue #52", out)
        # Unrelated helm PR must NOT suppress the CVE issue.
        self.assertEqual(len(gh.created()), 1)
        self.assertIn("fix:helm:3.16", gh.created()[0]["body"])

        gh_fail = FakeGitHub(fail_search=True)
        code, _, err, _ = self.run_cli(github=gh_fail)
        self.assertEqual(code, 0)
        self.assertIn("open issue/PR search failed", err)
        self.assertEqual(len(gh_fail.created()), 3)

    def test_dry_run_sends_only_get_requests(self):
        self.write_scan("api", make_scan(make_vuln("CVE-2026-4001", "curl", "CRITICAL", "8.0", "8.1")))
        code, out, _, gh = self.run_cli("--dry-run", env={"GITHUB_REF": "refs/heads/feature"})
        self.assertEqual(code, 0)
        self.assertIn("DRY-RUN title:", out)
        self.assertIn(mod.DRY_RUN_NOTE, out)
        self.assertTrue(all(method == "GET" for method, _, _ in gh.calls))

    def test_max_issues_caps_new_creations_and_prioritizes_critical(self):
        self.write_scan(
            "api",
            make_scan(
                make_vuln("CVE-2026-5001", "pkg-high-a", "HIGH", "1.0", "1.1"),
                make_vuln("CVE-2026-5002", "pkg-crit-fix", "CRITICAL", "1.0", "1.1"),
                make_vuln("CVE-2026-5003", "pkg-crit-vex", "CRITICAL", "1.0", ""),
                make_vuln("CVE-2026-5004", "pkg-high-b", "HIGH", "1.0", "1.1"),
            ),
        )
        code, out, _, gh = self.run_cli("--max-issues", "2")
        self.assertEqual(code, 0)
        created = gh.created()
        self.assertEqual(len(created), 2)
        self.assertIn("fix:pkg-crit-fix:1.1", created[0]["body"])
        self.assertIn("vex:CVE-2026-5003", created[1]["body"])
        self.assertIn("cap      fix:pkg-high-a:1.1", out)
        self.assertIn("deferred by cap: 2", self.summary.read_text(encoding="utf-8"))

    def test_ref_guard_tool_pin_summary_and_422_assignee_fallback(self):
        self.write_scan("agent-sandbox", make_scan(make_vuln("CVE-2026-7001", "stdlib", "HIGH", "1.22", "1.23"), target="usr/local/bin/gh"))
        code, _, err, _ = self.run_cli(env={"GITHUB_REF": "refs/heads/feature", "GITHUB_EVENT_NAME": "workflow_dispatch"})
        self.assertEqual(code, 1)
        self.assertIn("writes require", err)

        code, _, _, _ = self.run_cli(env={"GITHUB_REF": mod.MAIN_REF, "GITHUB_EVENT_NAME": "pull_request"})
        self.assertEqual(code, 1)

        gh = FakeGitHub(refuse_assignee=True)
        code, _, err, _ = self.run_cli(
            "--assignee", "kube-agents-robot",
            github=gh,
            env={"GITHUB_REF": "refs/tags/0.62.0", "GITHUB_EVENT_NAME": "release"},
        )
        self.assertEqual(code, 0)
        self.assertIn("refused assignee", err)
        self.assertEqual(gh.created_count, 1)
        self.assertNotIn("assignees", gh.created()[-1])
        summary_text = self.summary.read_text(encoding="utf-8")
        self.assertIn("gh workflow run image-pin-report.yml", summary_text)
        self.assertIn("tool-pin-patch", summary_text)

    def test_single_send_on_5xx_and_partial_summary_written_on_failure(self):
        self.write_scan(
            "api",
            make_scan(
                make_vuln("CVE-2026-8101", "pkg-alpha", "CRITICAL", "1.0", "1.1"),
                make_vuln("CVE-2026-8102", "pkg-beta", "CRITICAL", "1.0", "1.1"),
            ),
        )
        gh = FakeGitHub(fail_create_after=1)
        code, out, err, _ = self.run_cli(github=gh)
        self.assertEqual(code, 1)
        self.assertIn("the run stopped:", err)
        # Single-send: 1st succeeded, 2nd failed once and was NOT retried.
        self.assertEqual(gh.create_attempts, 2)
        self.assertIn("open     fix:pkg-alpha:1.1", out)
        self.assertIn("Opened: 1", self.summary.read_text(encoding="utf-8"))

    def test_pagination_bad_list_page_and_dual_label_dedup(self):
        self.write_scan("api", make_scan(make_vuln("CVE-2026-8001", "curl", "HIGH", "8.0", "8.1")))
        gh_bad = FakeGitHub(bad_list_page=True)
        code, _, err, _ = self.run_cli(github=gh_bad)
        self.assertEqual(code, 1)
        self.assertIn("not a list of issues", err)
        self.assertEqual(gh_bad.created(), [])

        # Single-label list finds issue only on page 2 (fails if pagination stops at page 1).
        padding = [make_issue(i, f"other {i}", "body", labels=[mod.LABEL_REMEDIATION]) for i in range(1, mod.PER_PAGE + 1)]
        page2_only = make_issue(
            mod.PER_PAGE + 5,
            "human",
            "<!-- image-scan-key: fix:curl:8.1 -->",
            creator="alice",
            labels=[mod.LABEL_REMEDIATION],
        )
        gh_page2 = FakeGitHub(issues_by_label={mod.LABEL_REMEDIATION: [*padding, page2_only]})
        code, out, _, _ = self.run_cli(github=gh_page2)
        self.assertEqual(code, 0)
        self.assertTrue(
            any(
                method == "GET"
                and urllib.parse.urlparse(path).path == f"/repos/{REPO_NAME}/issues"
                and urllib.parse.parse_qs(urllib.parse.urlparse(path).query).get("page") == ["2"]
                for method, path, _ in gh_page2.calls
            )
        )
        self.assertIn(f"skip     #{mod.PER_PAGE + 5}", out)
        self.assertEqual(gh_page2.created(), [])

        # Multi-page list also deduplicates a dual-label issue by number.
        target = make_issue(
            mod.PER_PAGE + 5,
            "human",
            "<!-- image-scan-key: fix:curl:8.1 -->",
            creator="alice",
            labels=[mod.LABEL_REMEDIATION, mod.LABEL_VEX],
        )
        gh_paged = FakeGitHub(
            issues_by_label={
                mod.LABEL_REMEDIATION: [*padding, target],
                mod.LABEL_VEX: [target],
            }
        )
        code, out, _, _ = self.run_cli(github=gh_paged)
        self.assertEqual(code, 0)
        self.assertTrue(
            any(
                method == "GET"
                and urllib.parse.urlparse(path).path == f"/repos/{REPO_NAME}/issues"
                and urllib.parse.parse_qs(urllib.parse.urlparse(path).query).get("page") == ["2"]
                for method, path, _ in gh_paged.calls
            )
        )
        self.assertIn(f"skip     #{mod.PER_PAGE + 5}", out)
        self.assertNotIn("multiple open issues", out)

    def test_sanitization_colon_collision_and_body_cap(self):
        self.assertNotEqual(
            f"fix:{mod.safe_token('foo:bar')}:{mod.safe_token('2.0')}",
            f"fix:{mod.safe_token('foo')}:{mod.safe_token('bar:2.0')}",
        )
        self.assertFalse(mod.safe_token("foo:bar").startswith(f"{mod.safe_token('foo')}:"))
        tok1 = mod.safe_token("foo-->bar")
        tok2 = mod.safe_token("foo_bar")
        self.assertNotIn("-->", tok1)
        self.assertNotIn("--", tok1)
        self.assertNotEqual(tok1, tok2)
        self.assertEqual(mod.advisory_url("CVE-2026-1234", "javascript:alert(1)"), "https://nvd.nist.gov/vuln/detail/CVE-2026-1234")
        self.assertEqual(mod.advisory_url("GHSA-aaaa-bbbb-cccc", "https://bad.example/a)b"), "https://github.com/advisories/GHSA-aaaa-bbbb-cccc")
        huge_body = "<!-- image-scan-key: fix:pkg:1.0 -->\n" + ("x" * (mod.MAX_BODY_CHARS + 500))
        capped = mod._cap_body(huge_body)
        self.assertLessEqual(len(capped), mod.MAX_BODY_CHARS)
        self.assertTrue(capped.startswith("<!-- image-scan-key: fix:pkg:1.0 -->\n"))


class WorkflowWiringTest(unittest.TestCase):
    def test_image_scan_workflow_gates_and_permissions(self):
        raw = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("#checkov:skip=CKV_GHA_7:", raw)
        doc = yaml.safe_load(raw)
        on_block = doc[True]
        choice = on_block["workflow_dispatch"]["inputs"]["remediation_issues"]
        self.assertEqual(choice["type"], "choice")
        self.assertEqual(choice["options"], ["off", "dry-run", "write"])
        self.assertEqual(choice["default"], "off")

        steps = {step["name"]: step for step in doc["jobs"]["scan"]["steps"]}
        step = steps["File CVE remediation and OpenVEX issues"]
        self.assertIs(step["continue-on-error"], True)
        cond = step["if"]
        self.assertIn("steps.images.outputs.ok == 'true'", cond)
        self.assertIn("github.event_name != 'pull_request'", cond)
        self.assertIn("steps.images.outputs.record == 'true'", cond)
        self.assertIn("vars.IMAGE_SCAN_REMEDIATION_ISSUES == 'on'", cond)
        self.assertIn('--inventory "${RUNNER_TEMP}/image-scan/images.json"', step["run"])
        self.assertNotIn("check", step["run"])
        self.assertNotIn("${{", step["run"])


if __name__ == "__main__":
    unittest.main()
