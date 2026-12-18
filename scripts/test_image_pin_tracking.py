#!/usr/bin/env python3
"""Unit tests for the tracking issue of the image pin report.

No test reaches GitHub or a registry: the API is a table in memory, and the data of the
report job is made by `image_pin_report.tracking_data` from rows of the test.

Run: cd scripts && python3 -m unittest test_image_pin_tracking
"""

from __future__ import annotations

import contextlib
import datetime
import http.client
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

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import image_pin_report as report  # noqa: E402
import image_pin_tracking as tracking  # noqa: E402

REPO_ROOT = _HERE.parent
WORKFLOW_FILE = REPO_ROOT / ".github" / "workflows" / "image-pin-report.yml"
REFRESH_DOC = REPO_ROOT / "docs" / "pull-request-workflow.md"
REPO = "example-org/widget"
NOW = datetime.datetime(2026, 12, 7, 6, 40, tzinfo=datetime.timezone.utc)
CADENCE = 30
DIGEST = "sha256:" + "a" * 64
OWNERSHIP = (
    "| Area | Paths | Primary | Backup |\n| --- | --- | --- | --- |\n"
    "| Container images and runtime assets | `deploy/`, `images.json` | octo-owner | other |\n"
)


def image(name, tag, origin="third-party"):
    return {"name": name, "origin": origin, "repository": f"reg.example/{name}", "tag": tag}


def row(name, pin, age=100, patch=None, line=None, moved=None, failed=False, origin="third-party", digest_pinned=False):
    """One row of the report, as `image_pin_report.assess` gives it."""
    return {
        "name": name,
        "origin": origin,
        "pin": pin,
        "digest_pinned": digest_pinned,
        "age_days": age,
        "over_cadence": age is not None and age > CADENCE,
        "newer_patch": patch,
        "newer_line": line,
        "digest_moved": moved,
        "not_checked": ["tags: RuntimeError: <b>busy</b>"] if failed else [],
    }


def http_error(code):
    return urllib.error.HTTPError("https://api.example", code, "error", {}, io.BytesIO(b"{}"))


class Answer:
    def __init__(self, value, read_error=None):
        self.raw = json.dumps(value).encode()
        self.read_error = read_error

    def read(self):
        if self.read_error is not None:
            raise self.read_error
        return self.raw

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class FakeGitHub:
    """The issues of one repository in memory. `calls` holds each request; `fail` holds the
    errors that a request gets before it is done, by (method, path); `fail_read` holds the
    errors that `response.read()` raises after the request is done."""

    def __init__(self):
        self.issues, self.calls, self.fail, self.fail_read = [], [], {}, {}
        self.comments, self.labels = {}, []

    def add(self, number, state="open", body="<!-- image-pin-tracking due=a -->\n", labels=(tracking.LABEL,), pull=False):
        issue = {"number": number, "state": state, "body": body, "labels": [{"name": name} for name in labels]}
        if pull:
            issue["pull_request"] = {}
        self.issues.append(issue)
        return issue

    def opener(self, request):
        method = request.get_method()
        url = urllib.parse.urlsplit(request.full_url)
        payload = json.loads(request.data) if request.data else None
        self.calls.append((method, url.path, payload))
        errors = self.fail.get((method, url.path))
        if errors:
            raise errors.pop(0)
        prefix = f"/repos/{REPO}"
        if method == "GET" and url.path == f"{prefix}/issues":
            query = urllib.parse.parse_qs(url.query)
            assert query["state"] == ["all"] and query["labels"] == [tracking.LABEL], query
            found = [i for i in self.issues if tracking.LABEL in [label["name"] for label in i["labels"]]]
            return Answer(found if query["page"] == ["1"] else [])
        if method == "POST" and url.path == f"{prefix}/labels":
            self.labels.append(payload["name"])
            return Answer({})
        if method == "POST" and url.path == f"{prefix}/issues":
            issue = self.add(len(self.issues) + 100, body=payload["body"], labels=payload["labels"])
            issue.update(title=payload["title"], assignees=payload.get("assignees", []))
            read_errors = self.fail_read.get((method, url.path))
            return Answer(issue, read_error=read_errors.pop(0) if read_errors else None)
        number = int(url.path.removeprefix(f"{prefix}/issues/").split("/")[0])
        issue = next(i for i in self.issues if i["number"] == number)
        if method == "POST" and url.path.endswith("/comments"):
            self.comments.setdefault(number, []).append(payload["body"])
            return Answer({})
        assert method == "PATCH" and url.path == f"{prefix}/issues/{number}", (method, url.path)
        issue.update(payload)
        return Answer(issue)

    def writes(self):
        return [(method, path.removeprefix(f"/repos/{REPO}")) for method, path, _ in self.calls if method != "GET"]


class TrackingCase(unittest.TestCase):
    """A checkout with three pins and an ownership table, and the API in memory."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        images = [
            image("alpha", "1.0.0"),
            image("beta", "2.0.0"),
            image("gamma", "stable"),
            image("base", f"3.0.0@{DIGEST}", origin="build-time"),
            image("slim", f"3.14-slim@{DIGEST}", origin="build-time"),
        ]
        (self.root / "images.json").write_text(json.dumps({"images": images}, indent=2), encoding="utf-8")
        (self.root / "docs").mkdir()
        (self.root / "docs" / "ownership.md").write_text(OWNERSHIP, encoding="utf-8")
        self.github = FakeGitHub()
        self.waits = []
        self.alpha = row("alpha", "1.0.0", patch="1.0.4", line="1.1.0")
        self.beta = row("beta", "2.0.0", age=45, moved=True)
        self.gamma_failed = row("gamma", "stable", failed=True)

    def data(self, *rows, cadence=CADENCE):
        return json.dumps(report.tracking_data(report.load_pins(self.root), list(rows), cadence, NOW))

    def run_tracking(self, data, *argv, ref="refs/heads/main", token="t"):
        env = {"GITHUB_REF": ref, "GITHUB_REPOSITORY": REPO, tracking.DATA_ENV: data}
        if token:
            env["GITHUB_TOKEN"] = token
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            # The shared client waits between two attempts; a test gets the wait time and does not wait.
            code = tracking.main(
                ["--root", str(self.root), *argv], opener=self.github.opener, now=NOW, sleep=self.waits.append
            )
        return code, out.getvalue(), err.getvalue()


class ActionTest(TrackingCase):
    def test_a_due_pin_and_no_issue_opens_the_issue_with_the_owner_and_the_labels(self):
        code, out, _ = self.run_tracking(self.data(self.alpha, self.beta, self.gamma_failed))
        self.assertEqual(code, 0)
        self.assertEqual(self.github.writes(), [("POST", "/labels"), ("POST", "/issues")])
        (issue,) = self.github.issues
        self.assertEqual(issue["title"], tracking.TITLE)
        self.assertEqual(issue["assignees"], ["octo-owner"])
        self.assertEqual([label["name"] for label in issue["labels"]], [tracking.LABEL, "needs-human", "priority:p3"])
        self.assertIn("open     the tracking issue (2 due, 1 not checked, assignee octo-owner)", out)

    def test_the_text_of_the_issue(self):
        self.run_tracking(self.data(self.alpha, self.beta, self.gamma_failed))
        body = self.github.issues[0]["body"]
        self.assertIn(
            "older than 30 days, with a newer version or digest upstream, "
            "or at any age a `build-time` pin whose tag has a new digest.",
            body,
        )
        self.assertIn("| `alpha` | `1.0.0` | 100 | `1.0.4` | `1.1.0` | — |", body)
        self.assertIn("| `beta` | `2.0.0` | 45 | — | — | **new digest** |", body)
        self.assertIn("Not checked in this run: `gamma`. For each, the pin is older than 30 days and a registry read failed or the pin is a "
            "platform digest, the report could not compare the digest of a `build-time` pin, or git gave no age.", body)
        self.assertIn(f"[`docs/pull-request-workflow.md`](https://github.com/{REPO}/blob/main/docs/pull-request-workflow.md)", body)
        self.assertIn(f"(https://github.com/{REPO}/actions/workflows/image-pin-report.yml)", body)
        self.assertIn("This text is the state of 2026-12-07.", body)
        # The error text of a failed read is not in the data, so it cannot reach the issue.
        self.assertNotIn("busy", body)
        # The marker is the last line, and the next run reads the names from it.
        self.assertEqual(body.splitlines()[-1], "<!-- image-pin-tracking due=alpha,beta -->")
        self.assertEqual(tracking.marker_names(body), ["alpha", "beta"])
        self.assertEqual(tracking.marker_names(body.replace("\n", "\r\n")), ["alpha", "beta"])

    def test_an_open_issue_gets_the_new_text_and_a_comment_only_for_a_pin_that_is_new(self):
        self.run_tracking(self.data(self.alpha))
        number = self.github.issues[0]["number"]
        self.github.calls.clear()
        # The same list one week later: the text has a new date, and nobody gets a comment.
        later = NOW + datetime.timedelta(days=7)
        with mock.patch.object(sys.modules[__name__], "NOW", later):
            code, out, _ = self.run_tracking(self.data(self.alpha))
        self.assertEqual((code, self.github.writes()), (0, [("PATCH", f"/issues/{number}")]))
        self.assertIn(f"update   #{number} (1 due, 0 not checked)", out)
        self.assertIn("the state of 2026-12-14", self.github.issues[0]["body"])
        self.assertEqual(self.github.comments, {})
        # A second pin is due: one comment names it, then the text changes.
        self.github.calls.clear()
        self.run_tracking(self.data(self.alpha, self.beta))
        self.assertEqual(self.github.writes(), [("POST", f"/issues/{number}/comments"), ("PATCH", f"/issues/{number}")])
        self.assertEqual(self.github.comments[number], ["The report of 2026-12-07 adds to the pins that are due: `beta`."])
        self.assertEqual(tracking.marker_names(self.github.issues[0]["body"]), ["alpha", "beta"])

    def test_a_run_on_the_same_day_with_the_same_list_writes_nothing(self):
        self.run_tracking(self.data(self.alpha))
        self.github.calls.clear()
        code, _, _ = self.run_tracking(self.data(self.alpha))
        self.assertEqual((code, self.github.writes()), (0, []))

    def test_no_due_pin_closes_the_open_issue_with_a_comment_first(self):
        issue = self.github.add(7)
        code, out, _ = self.run_tracking(self.data())
        self.assertEqual(code, 0)
        self.assertEqual(self.github.writes(), [("POST", "/issues/7/comments"), ("PATCH", "/issues/7")])
        self.assertEqual((issue["state"], issue["state_reason"]), ("closed", "completed"))
        self.assertIn("finds no pin that is due", self.github.comments[7][0])
        self.assertIn("close    #7 (no pin is due)", out)

    def test_a_pin_that_is_not_checked_keeps_an_open_issue_open_and_opens_none(self):
        # The report cannot say that the pin is current, so the issue does not close.
        issue = self.github.add(7)
        self.run_tracking(self.data(self.gamma_failed))
        self.assertEqual(issue["state"], "open")
        self.assertIn("No pin is due in this run.", issue["body"])
        self.assertIn("Not checked in this run: `gamma`", issue["body"])
        # The text says why the issue is open with no due pin, and when it closes.
        self.assertIn("so the issue stays open while one is in this line", issue["body"])
        self.assertIn("closes it when the report finds no pin that is due and none that is not checked", issue["body"])
        self.assertEqual(self.github.comments, {})
        # With no issue, a pin that is only not checked opens none.
        self.github.issues.clear()
        self.github.calls.clear()
        code, out, _ = self.run_tracking(self.data(self.gamma_failed))
        self.assertEqual((code, self.github.writes()), (0, []))
        self.assertIn("nothing  (no pin is due, and no tracking issue is open; 0 due, 1 not checked)", out)

    def test_a_pin_that_goes_from_not_checked_to_due_gets_its_comment(self):
        # Week 1: alpha is due, and the read of gamma failed. Week 2: the read works, and gamma is due.
        self.run_tracking(self.data(self.alpha, self.gamma_failed))
        number = self.github.issues[0]["number"]
        self.assertEqual(tracking.marker_names(self.github.issues[0]["body"]), ["alpha"])
        self.github.calls.clear()
        gamma_due = row("gamma", "stable", moved=True)
        self.run_tracking(self.data(self.alpha, gamma_due))
        self.assertEqual(self.github.writes(), [("POST", f"/issues/{number}/comments"), ("PATCH", f"/issues/{number}")])
        self.assertEqual(self.github.comments[number], ["The report of 2026-12-07 adds to the pins that are due: `gamma`."])

    def test_a_pin_with_no_age_and_something_newer_keeps_the_issue_open(self):
        # git gave no age, so the report cannot say that the pin is not due: no close.
        issue = self.github.add(7)
        no_age = row("alpha", "1.0.0", age=None, patch="1.0.4")
        data = json.loads(self.data(no_age))
        self.assertEqual([(pin["name"], pin["age_days"], pin["not_checked"]) for pin in data["pins"]], [("alpha", None, True)])
        code, out, _ = self.run_tracking(json.dumps(data))
        self.assertEqual((code, issue["state"]), (0, "open"))
        self.assertIn("update   #7 (0 due, 1 not checked)", out)
        self.assertIn("Not checked in this run: `alpha`.", issue["body"])
        # A pin with no age and nothing newer upstream is current: it is not in the data.
        self.assertEqual(json.loads(self.data(row("alpha", "1.0.0", age=None)))["pins"], [])

    def base(self, **fields):
        """The build-time pin of the checkout, by digest and inside the cadence."""
        return row("base", "3.0.0", **{"age": 10, "origin": "build-time", "digest_pinned": True, **fields})

    def test_a_build_time_pin_with_a_new_digest_inside_the_cadence_opens_the_issue(self):
        code, out, _ = self.run_tracking(self.data(self.base(moved=True)))
        self.assertEqual(code, 0)
        self.assertIn("open     the tracking issue (1 due, 0 not checked, assignee octo-owner)", out)
        body = self.github.issues[0]["body"]
        self.assertIn("| `base` | `3.0.0` | 10 | — | — | **new digest** |", body)
        self.assertEqual(tracking.marker_names(body), ["base"])

    def test_the_issue_names_a_release_tag_with_a_new_digest(self):
        # `beta` (2.0.0) and `base` (3.0.0) are release tags with a new digest; `alpha` has a newer version only.
        self.run_tracking(self.data(self.alpha, self.beta, self.base(moved=True)))
        body = self.github.issues[0]["body"]
        line = report.RELEASE_TAG_MOVED.format(names="`base`, `beta`")
        # A blank line on each side: with none above, the line is one more row of the table.
        self.assertIn(f"| `beta` | `2.0.0` | 45 | — | — | **new digest** |\n\n{line}\n\n## Steps", body)

    def test_the_release_tag_line_is_above_the_pins_that_are_not_checked(self):
        self.run_tracking(self.data(self.beta, self.gamma_failed))
        body = self.github.issues[0]["body"]
        line = report.RELEASE_TAG_MOVED.format(names="`beta`")
        self.assertIn(f"|\n\n{line}\n\nNot checked in this run: `gamma`.", body)
        self.assertIn("in this line.\n\n## Steps", body)

    def test_the_issue_has_no_release_tag_line_with_no_new_digest_and_for_a_tag_that_names_no_release(self):
        # `slim` (3.14-slim) is a tag that upstream builds again: its new digest is a usual refresh.
        slim = row("slim", "3.14-slim", age=10, origin="build-time", digest_pinned=True, moved=True)
        self.run_tracking(self.data(self.alpha, slim))
        body = self.github.issues[0]["body"]
        self.assertIn("| `slim` | `3.14-slim` | 10 | — | — | **new digest** |", body)
        self.assertNotIn("A release tag has a new digest", body)

    def test_a_build_time_pin_with_a_new_digest_on_the_day_of_its_pin_is_due(self):
        code, out, _ = self.run_tracking(self.data(self.base(moved=True, age=0)))
        self.assertEqual(code, 0)
        self.assertIn("open     the tracking issue (1 due, 0 not checked", out)
        self.assertIn("| `base` | `3.0.0` | 0 | — | — | **new digest** |", self.github.issues[0]["body"])

    def test_a_build_time_pin_with_a_new_digest_and_no_age_is_due(self):
        self.run_tracking(self.data(self.base(moved=True, age=None)))
        self.assertIn("| `base` | `3.0.0` | not known | — | — | **new digest** |", self.github.issues[0]["body"])

    def test_a_build_time_pin_whose_digest_read_failed_inside_the_cadence_is_not_checked(self):
        issue = self.github.add(7)
        code, out, _ = self.run_tracking(self.data(self.base(failed=True)))
        self.assertEqual((code, issue["state"]), (0, "open"))
        self.assertIn("update   #7 (0 due, 1 not checked)", out)
        self.assertIn("Not checked in this run: `base`.", issue["body"])

    def test_a_pin_inside_the_cadence_is_in_the_data_only_for_the_digest_of_a_build_time_pin(self):
        # The report leaves these out; data that holds one is of another form.
        self.assertEqual(json.loads(self.data(row("beta", "2.0.0", age=10, moved=True)))["pins"], [])
        self.assertEqual(json.loads(self.data(self.base(patch="3.0.1", moved=False)))["pins"], [])
        self.assertEqual(json.loads(self.data(self.base(moved=False)))["pins"], [])
        good = json.loads(self.data(self.base(moved=True)))
        (pin,) = good["pins"]
        cases = {
            "a third-party pin with a new digest": {"name": "beta", "pin": "2.0.0"},
            "a build-time pin with a newer version only": {"digest_moved": False, "newer_patch": "3.0.1"},
            "a build-time pin with the same digest": {"digest_moved": False},
            "a not-checked build-time pin with the same digest": {"digest_moved": False, "not_checked": True},
            "a not-checked build-time pin with a new digest": {"not_checked": True},
        }
        for name, fields in cases.items():
            code, _, err = self.run_tracking(json.dumps({**good, "pins": [{**pin, **fields}]}))
            self.assertEqual(code, 1, name)
            self.assertIn("the run stopped, nothing written", err, name)
        self.assertEqual(self.github.calls, [])

    def test_the_last_marker_of_a_text_is_the_one_that_counts(self):
        body = "a person pasted this:\n<!-- image-pin-tracking due=old -->\ntext\n<!-- image-pin-tracking due=alpha,beta -->\n"
        self.assertEqual(tracking.marker_names(body), ["alpha", "beta"])
        self.assertEqual(tracking.marker_names("<!-- image-pin-tracking due= -->"), [])
        self.assertIsNone(tracking.marker_names("no marker"))
        self.assertIsNone(tracking.marker_names(None))

    def test_a_closed_issue_opens_again_when_a_pin_is_due_and_stays_closed_when_none_is(self):
        self.github.add(5, state="closed")
        newest = self.github.add(9, state="closed")
        code, _, _ = self.run_tracking(self.data())
        self.assertEqual((code, self.github.writes()), (0, []))
        code, out, _ = self.run_tracking(self.data(self.alpha))
        self.assertEqual(code, 0)
        # The newest closed issue: the comment, the state, then the text.
        self.assertEqual(self.github.writes(), [("POST", "/issues/9/comments"), ("PATCH", "/issues/9"), ("PATCH", "/issues/9")])
        self.assertEqual(newest["state"], "open")
        self.assertEqual(tracking.marker_names(newest["body"]), ["alpha"])
        self.assertIn("finds pins that are due: `alpha`. The workflow opens this issue again.", self.github.comments[9][0])
        self.assertIn("reopen   #9", out)

    def test_two_open_issues_fail_the_run_and_nothing_is_written(self):
        self.github.add(5)
        self.github.add(9)
        code, _, err = self.run_tracking(self.data(self.alpha))
        self.assertEqual((code, self.github.writes()), (1, []))
        self.assertIn("#5 and #9 are open with the marker; close all but one by hand", err)

    def test_an_issue_with_the_label_and_no_marker_and_a_pull_request_are_not_the_tracking_issue(self):
        self.github.add(3, body="a text of a person")
        self.github.add(4, pull=True)
        code, out, _ = self.run_tracking(self.data(self.alpha))
        self.assertEqual(code, 0)
        self.assertIn("note     #3 has the label images:pin-refresh and no marker; not read", out)
        self.assertEqual(self.github.writes(), [("POST", "/labels"), ("POST", "/issues")])

    def test_the_owner_comes_from_the_ownership_table(self):
        self.assertEqual(tracking.area_owner(self.root), "octo-owner")
        table = self.root / "docs" / "ownership.md"
        table.write_text(OWNERSHIP.replace("octo-owner", "two people"), encoding="utf-8")
        self.assertIsNone(tracking.area_owner(self.root))
        table.unlink()
        self.assertIsNone(tracking.area_owner(self.root))
        self.run_tracking(self.data(self.alpha))
        self.assertEqual(self.github.issues[0]["assignees"], [])
        # The area of the script is a row of the real table, with one login.
        self.assertRegex(tracking.area_owner(REPO_ROOT) or "", tracking.LOGIN_RE)

    def test_an_area_with_no_owner_yet_gives_no_assignee(self):
        # docs/ownership.md writes `unowned` in the Primary cell of such an area, and the word has the form of a login.
        table = self.root / "docs" / "ownership.md"
        table.write_text(OWNERSHIP.replace("octo-owner", "unowned"), encoding="utf-8")
        self.assertIsNone(tracking.area_owner(self.root))
        code, out, _ = self.run_tracking(self.data(self.alpha))
        self.assertEqual(code, 0)
        self.assertIn("open     the tracking issue (1 due, 0 not checked, assignee none)", out)
        self.assertEqual(self.github.issues[0]["assignees"], [])


class GuardTest(TrackingCase):
    def test_a_dry_run_prints_the_action_and_the_text_and_sends_only_reads(self):
        code, out, _ = self.run_tracking(self.data(self.alpha), "--dry-run", ref="refs/heads/a-branch")
        self.assertEqual(code, 0)
        self.assertEqual({method for method, _, _ in self.github.calls}, {"GET"})
        self.assertIn("open     the tracking issue (1 due, 0 not checked, assignee octo-owner)", out)
        self.assertIn(f"The title: {tracking.TITLE}", out)
        self.assertIn("| `alpha` | `1.0.0` | 100 | `1.0.4` | `1.1.0` | — |", out)
        self.assertIn("Dry run: nothing written.", out)

    def test_the_client_of_a_dry_run_refuses_each_request_that_is_not_a_get(self):
        api = tracking.GitHubAPI(REPO, "t", dry_run=True, opener=self.github.opener)
        for call in (api.ensure_label, lambda: api.create_issue("t", "b", None), lambda: api.comment(1, "b"),
                     lambda: api.set_body(1, "b"), lambda: api.set_state(1, "closed")):
            with self.assertRaises(tracking.DryRunWrite):
                call()
        self.assertEqual(self.github.calls, [])

    def test_each_request_names_the_user_agent_of_this_script(self):
        agents = []

        def opener(request):
            agents.append(request.get_header("User-agent"))
            return self.github.opener(request)

        tracking.GitHubAPI(REPO, "t", opener=opener).labelled_issues()
        self.assertEqual(agents, ["kube-agents-image-pin-tracking"])

    def test_a_run_that_writes_needs_the_ref_main(self):
        for ref in ("refs/heads/a-branch", "refs/pull/5/merge", ""):
            code, _, err = self.run_tracking(self.data(self.alpha), ref=ref)
            self.assertEqual(code, 1, ref)
            self.assertIn("a run that writes needs the ref refs/heads/main", err)
        self.assertEqual(self.github.calls, [])

    def test_no_token_or_no_data_fails_before_a_request(self):
        code, _, err = self.run_tracking(self.data(self.alpha), token=None)
        self.assertEqual(code, 1)
        self.assertIn("GITHUB_TOKEN or GH_TOKEN is not set", err)
        code, _, err = self.run_tracking("")
        self.assertEqual(code, 1)
        self.assertIn("IMAGE_PIN_TRACKING_DATA is not set", err)
        self.assertEqual(self.github.calls, [])

    def test_a_report_of_another_tree_writes_nothing(self):
        # The report job read this tree; then a pin moved (or the job that writes has the
        # tip of main and the report had an old commit).
        data = self.data(self.alpha)
        images = [image("alpha", "1.0.4"), image("beta", "2.0.0"), image("gamma", "stable")]
        (self.root / "images.json").write_text(json.dumps({"images": images}, indent=2), encoding="utf-8")
        code, _, err = self.run_tracking(data)
        self.assertEqual(code, 1)
        self.assertIn("the pins of this checkout are not the pins that the report read", err)
        self.assertEqual(self.github.calls, [])

    def test_data_of_an_earlier_report_writes_nothing(self):
        # A second attempt of only the job that writes gets the output of the report job of the first
        # attempt. With no pin moved, the sum agrees; the time of the report is what tells.
        def made(delta):
            data = json.loads(self.data(self.alpha))
            data["made_at"] = (NOW + delta).strftime(report.TRACKING_TIME_FORMAT)
            return json.dumps(data)

        hours, minutes = datetime.timedelta(hours=1), datetime.timedelta(minutes=1)
        for delta in (-(tracking.DATA_MAX_AGE_HOURS * hours + minutes), -3 * 24 * hours,
                      (tracking.DATA_CLOCK_SKEW_MINUTES + 1) * minutes):
            code, _, err = self.run_tracking(made(delta))
            self.assertEqual(code, 1, delta)
            self.assertIn("with the data of an earlier report. Start a new run", err)
        self.assertEqual(self.github.calls, [])
        # The report of a run that is in time, also with a clock that is a little ahead: accepted.
        for delta in (-(tracking.DATA_MAX_AGE_HOURS * hours - minutes), -minutes, 2 * minutes):
            self.github = FakeGitHub()
            code, _, _ = self.run_tracking(made(delta))
            self.assertEqual((code, len(self.github.issues)), (0, 1), delta)

    def test_the_wait_between_two_attempts_of_a_request_does_not_run_in_a_test(self):
        # A comment that fails with a server error two times and then goes: two waits, given to the test.
        self.github.add(7)
        self.github.fail[("POST", f"/repos/{REPO}/issues/7/comments")] = [http_error(502), http_error(503)]
        code, _, _ = self.run_tracking(self.data(self.alpha, self.beta))
        self.assertEqual(code, 0)
        self.assertEqual(len(self.waits), 2)
        self.assertEqual(len(self.github.comments[7]), 1)

    def test_data_of_another_form_writes_nothing(self):
        good = json.loads(self.data(self.alpha))
        pin = good["pins"][0]

        def changed(**fields):
            return json.dumps({**good, "pins": [{**pin, **fields}]})

        cases = {
            "not JSON": "{",
            "a list": "[]",
            "a key more": json.dumps({**good, "extra": 1}),
            "a key less": json.dumps({k: v for k, v in good.items() if k != "pins_sha256"}),
            "a cadence that is no number": json.dumps({**good, "max_age_days": "30"}),
            "a cadence that is a flag": json.dumps({**good, "max_age_days": True}),
            "pins that are no list": json.dumps({**good, "pins": {}}),
            "a pin that is no object": json.dumps({**good, "pins": ["alpha"]}),
            "a pin with a key more": changed(extra=1),
            "a name of no image": changed(name="delta"),
            "a name of no image with no pin": changed(name="delta", pin=None),
            "a name with a line end and no pin": changed(name="x\n::error::forged", pin=None),
            "a name of very many characters with no pin": changed(name="x" * 70000, pin=None),
            "a name with markup": changed(name="alpha](https://example.com)"),
            "a pin of another value": changed(pin="9.9.9"),
            "the same pin two times": json.dumps({**good, "pins": [pin, pin]}),
            "a newer tag with markup": changed(newer_patch="1.0.4 [x](https://example.com)"),
            "a newer tag that is a number": changed(newer_line=2),
            "a digest flag that is a text": changed(digest_moved="yes"),
            "a not-checked value that is a text": changed(not_checked="tags: <b>busy</b>"),
            "an age that is a text": changed(age_days="100"),
            "an age at the cadence": changed(age_days=CADENCE),
            "an age of very many days": changed(age_days=tracking.AGE_MAX_DAYS + 1),
            "a due pin with no age": changed(age_days=None),
            "a cadence of 0 days": json.dumps({**good, "max_age_days": 0}),
            "a newer tag with a line end": changed(newer_patch="1.0.4\n"),
            "a newer tag of very many characters": changed(newer_patch="1." + "0" * tracking.TAG_MAX_CHARS),
            "a digest flag that is a number": changed(digest_moved=1),
            "a time of another form": json.dumps({**good, "made_at": "yesterday"}),
            "a time that is a number": json.dumps({**good, "made_at": 1796000000}),
            "no time": json.dumps({k: v for k, v in good.items() if k != "made_at"}),
            "a pin that is not due and not unchecked": changed(newer_patch=None, newer_line=None),
        }
        for name, data in cases.items():
            code, _, err = self.run_tracking(data)
            self.assertEqual(code, 1, name)
            self.assertIn("the run stopped, nothing written", err, name)
            # The error text of the run holds no value of the data: one line, with no workflow command in it.
            self.assertEqual((len(err.splitlines()), "::error::" in err), (1, False), name)
        self.assertEqual(self.github.calls, [])

    def test_the_request_that_opens_the_issue_is_sent_one_time_only(self):
        # After a server error or a lost answer GitHub possibly made the issue: no second request.
        path = f"/repos/{REPO}/issues"
        for error in (
            http_error(502),
            urllib.error.URLError("the answer is lost"),
            http.client.RemoteDisconnected("Remote end closed connection without response"),
            http.client.IncompleteRead(b"partial"),
        ):
            self.github.calls.clear()
            self.github.fail[("POST", path)] = [error]
            code, _, err = self.run_tracking(self.data(self.alpha))
            self.assertEqual(code, 1)
            self.assertIn("the run stopped", err)
            self.assertEqual([call[:2] for call in self.github.calls if call[0] == "POST"],
                             [("POST", f"/repos/{REPO}/labels"), ("POST", path)])
        self.assertEqual(self.github.issues, [])

        for read_error in (
            http.client.IncompleteRead(b"partial"),
            http.client.RemoteDisconnected("Remote end closed connection without response"),
            ConnectionResetError("Connection reset by peer"),
        ):
            self.github = FakeGitHub()
            self.github.fail_read[("POST", path)] = [read_error]
            code, _, err = self.run_tracking(self.data(self.alpha))
            self.assertEqual(code, 1)
            self.assertIn("the run stopped", err)
            self.assertEqual(len(self.github.issues), 1)
            self.assertEqual([call[:2] for call in self.github.calls if call[0] == "POST"],
                             [("POST", f"/repos/{REPO}/labels"), ("POST", path)])

    def test_an_assignee_that_github_refuses_gives_an_issue_with_no_assignee(self):
        self.github.fail[("POST", f"/repos/{REPO}/issues")] = [http_error(422)]
        code, _, err = self.run_tracking(self.data(self.alpha))
        self.assertEqual(code, 0)
        self.assertIn("GitHub refused the issue with the assignee octo-owner", err)
        self.assertEqual(self.github.issues[0]["assignees"], [])

    def test_a_comment_that_fails_leaves_the_issue_as_it_was(self):
        # The comment goes first: when it fails, the next run finds the old marker and sends it again.
        issue = self.github.add(7)
        before = dict(issue)
        self.github.fail[("POST", f"/repos/{REPO}/issues/7/comments")] = [http_error(403)]
        code, _, err = self.run_tracking(self.data(self.alpha, self.beta))
        self.assertEqual(code, 1)
        self.assertIn("the run stopped", err)
        self.assertEqual(issue, before)


class DecideTest(unittest.TestCase):
    def test_each_row_of_the_table_of_the_script(self):
        opened, closed, older = {"number": 9, "state": "open"}, {"number": 8, "state": "closed"}, {"number": 3, "state": "closed"}
        due, unchecked = [{"name": "a"}], [{"name": "b"}]
        self.assertEqual(tracking.decide(due, [], []), (tracking.OPEN, None))
        self.assertEqual(tracking.decide(due, [], [older, closed, opened]), (tracking.UPDATE, opened))
        self.assertEqual(tracking.decide([], unchecked, [opened]), (tracking.UPDATE, opened))
        self.assertEqual(tracking.decide(due, [], [older, closed]), (tracking.REOPEN, closed))
        self.assertEqual(tracking.decide([], [], [closed, opened]), (tracking.CLOSE, opened))
        self.assertEqual(tracking.decide([], [], [closed]), (tracking.NONE, None))
        self.assertEqual(tracking.decide([], unchecked, [closed]), (tracking.NONE, None))
        self.assertEqual(tracking.decide([], unchecked, []), (tracking.NONE, None))
        second = {"number": 12, "state": "open"}
        self.assertEqual(tracking.decide(due, [], [opened, second]), (tracking.DOUBLE, [opened, second]))
        self.assertEqual(tracking.decide([], [], [opened, second]), (tracking.DOUBLE, [opened, second]))


class InventoryTest(unittest.TestCase):
    def test_each_reported_name_of_the_real_inventory_fits_the_marker(self):
        pins = report.load_pins(REPO_ROOT)
        self.assertTrue(pins)
        names = [pin["name"] for pin in pins]
        self.assertEqual(len(names), len(set(names)))
        for name in names:
            self.assertRegex(name, f"^{tracking.NAME_RE.pattern}$")
        marker = tracking.MARKER.format(names=tracking.NAME_SEPARATOR.join(names))
        self.assertEqual(tracking.marker_names(marker), names)

    def test_the_text_links_files_that_exist(self):
        self.assertTrue((REPO_ROOT / tracking.WORKFLOW_PATH).samefile(WORKFLOW_FILE))
        self.assertTrue((REPO_ROOT / tracking.REFRESH_DOC).samefile(REFRESH_DOC))
        self.assertIn(WORKFLOW_FILE.name, tracking.RUNS_URL)


class WorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.document = yaml.safe_load(WORKFLOW_FILE.read_text(encoding="utf-8"))
        # A bare `on:` key reads as the boolean True (YAML 1.1).
        cls.on = cls.document.get("on") or cls.document.get(True)
        cls.jobs = cls.document["jobs"]

    def commands(self, job):
        return [step["run"] for step in self.jobs[job]["steps"] if "run" in step]

    def test_a_run_by_hand_is_a_dry_run_unless_the_maintainer_says_no(self):
        dry_run = self.on["workflow_dispatch"]["inputs"]["dry_run"]
        self.assertEqual((dry_run["type"], dry_run["default"]), ("boolean", True))

    def test_each_job_has_the_repository_guard(self):
        for name, job in self.jobs.items():
            self.assertIn("github.repository == 'gke-labs/kube-agents'", job["if"], name)

    def test_the_gate_holds_the_weekly_run(self):
        condition = " ".join(self.jobs["track"]["if"].split())
        self.assertIn(
            "((github.event_name == 'workflow_dispatch' && !inputs.dry_run) || "
            "(github.event_name != 'workflow_dispatch' && vars.IMAGE_PIN_TRACKING == 'on'))",
            condition,
        )
        dry = " ".join(self.jobs["dry-run"]["if"].split())
        self.assertTrue(dry.endswith("github.event_name == 'workflow_dispatch' && inputs.dry_run"), dry)

    def test_the_permissions_are_the_least_that_each_job_needs(self):
        self.assertEqual(self.document["permissions"], {})
        self.assertEqual(self.jobs["report"]["permissions"], {"contents": "read"})
        self.assertEqual(self.jobs["dry-run"]["permissions"], {"contents": "read", "issues": "read"})
        self.assertEqual(self.jobs["track"]["permissions"], {"contents": "read", "issues": "write"})

    def test_the_report_job_holds_no_token_and_the_two_tracking_jobs_run_the_tracking_script_only(self):
        # The job that installs `crane` and reads the registries has no token; the jobs with
        # the token run one line each, and it is not the report.
        self.assertNotIn("secrets.", json.dumps(self.jobs["report"]))
        self.assertEqual(self.commands("dry-run"), ["python3 scripts/image_pin_tracking.py --dry-run"])
        self.assertEqual(self.commands("track"), ["python3 scripts/image_pin_tracking.py"])
        for name in ("dry-run", "track"):
            (step,) = [step for step in self.jobs[name]["steps"] if "run" in step]
            self.assertEqual(
                step["env"],
                {"GITHUB_TOKEN": "${{ secrets.GITHUB_TOKEN }}", tracking.DATA_ENV: "${{ needs.report.outputs.tracking }}"},
            )
            self.assertEqual(self.jobs[name]["needs"], "report")

    def test_the_data_goes_from_the_report_step_to_the_two_jobs(self):
        report_job = self.jobs["report"]
        self.assertEqual(report_job["outputs"], {report.TRACKING_OUTPUT: "${{ steps.report.outputs.tracking }}"})
        (step,) = [step for step in report_job["steps"] if step.get("id") == "report"]
        self.assertEqual(step["run"], 'python3 scripts/image_pin_report.py --tracking-output "$GITHUB_OUTPUT"')

    def test_no_expression_goes_into_a_shell_line(self):
        for name, job in self.jobs.items():
            for step in job["steps"]:
                self.assertNotIn("${{", step.get("run", ""), name)

    def test_the_checkout_keeps_no_credential(self):
        for name, job in self.jobs.items():
            (checkout,) = [step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@")]
            self.assertIs(checkout["with"]["persist-credentials"], False, name)

    def test_the_job_that_writes_checks_out_main_and_the_dry_run_its_own_ref(self):
        def checkout(job):
            (step,) = [step for step in self.jobs[job]["steps"] if step.get("uses", "").startswith("actions/checkout@")]
            return step["with"]

        self.assertEqual(checkout("track").get("ref"), "main")
        self.assertNotIn("ref", checkout("dry-run"))
        self.assertNotIn("ref", checkout("report"))

    def test_the_runs_that_write_share_one_group_and_a_dry_run_has_its_own(self):
        # A dispatch that writes for the tool pin issues is in the group of the runs that
        # write, also with `dry_run` on: test_tool_pin_issues.py holds that part.
        concurrency = self.document["concurrency"]
        self.assertEqual(
            concurrency["group"],
            "${{ github.workflow }}-${{ github.event_name == 'workflow_dispatch' && inputs.dry_run "
            "&& inputs.tool_pin_issues != 'write' && github.run_id || 'write' }}",
        )
        self.assertIs(concurrency["cancel-in-progress"], False)

    def test_each_job_has_a_time_limit(self):
        for name, job in self.jobs.items():
            self.assertLessEqual(job["timeout-minutes"], 60, name)


if __name__ == "__main__":
    unittest.main()
