#!/usr/bin/env python3
"""Unit tests for the issues of the tool pins that can move.

No test reaches GitHub or a release host: the API is a table in memory, the checkout is
two small Dockerfiles in a temporary folder, and the data of the report job is made by
`tool_pin_report.issue_data` from rows of the test.

Run: cd scripts && python3 -m unittest test_tool_pin_issues
"""

from __future__ import annotations

import contextlib
import datetime
import http.client
import io
import json
import os
import re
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

import tool_pin_issues as issues  # noqa: E402
import tool_pin_report as report  # noqa: E402

REPO_ROOT = _HERE.parent
WORKFLOW_FILE = REPO_ROOT / ".github" / "workflows" / "image-pin-report.yml"
TOOL_PIN_DOC = REPO_ROOT / "docs" / "pull-request-workflow.md"
REPO = "example-org/widget"
NOW = datetime.datetime(2026, 12, 7, 6, 40, tzinfo=datetime.timezone.utc)
PUBLISHED = "2026-11-20"
SANDBOX = "deploy/sandbox/Dockerfile"
DOCKER = "deploy/docker/Dockerfile"
OLD_MODULE_SUM = "h1:" + "A" * 43 + "="
NEW_MODULE_SUM = "h1:" + "B" * 43 + "="
OLD_LICENSE = "4" * 64
NEW_SHA256 = {"amd64": "a" * 64, "arm64": "b" * 64}
SANDBOX_TEXT = f"""FROM base
ARG KUBECTL_VERSION=1.36.7
ARG YQ_VERSION=4.54.3
ARG YQ_MODULE_SUM={OLD_MODULE_SUM}
ARG HELM_VERSION=3.22.1
ARG HELM_MODULE_SUM={OLD_MODULE_SUM}
RUN install the tools
ARG OPENTOFU_VERSION=1.13.11
ARG OPENTOFU_MODULE_SUM={OLD_MODULE_SUM}
"""
DOCKER_TEXT = f"""FROM base
ARG GH_VERSION=2.106.0
ARG GH_MODULE_SUM={OLD_MODULE_SUM}
ARG GH_SHA256_AMD64={"1" * 64}
ARG GH_SHA256_ARM64={"2" * 64}
RUN gh version
ARG GH_LICENSE_SHA256={OLD_LICENSE}
ARG NODE_VERSION=26.15.0
ARG NPM_VERSION=11.21.3
ARG UV_VERSION=0.13.13
ARG GCLOUD_VERSION=595.0.0
"""
# The whole text of the issue of gh, written out here and not made from the texts of the script.
GH_BODY = f"""<!-- tool-pin-issue tool=gh version=2.106.1 -->
Bump the `gh` pin of `deploy/docker/Dockerfile` from `2.106.0` to `2.106.1`.

## The change

Exactly these lines of `deploy/docker/Dockerfile`:

```diff
-ARG GH_VERSION=2.106.0
-ARG GH_MODULE_SUM={OLD_MODULE_SUM}
-ARG GH_SHA256_AMD64={"1" * 64}
-ARG GH_SHA256_ARM64={"2" * 64}
+ARG GH_VERSION=2.106.1
+ARG GH_MODULE_SUM={NEW_MODULE_SUM}
+ARG GH_SHA256_AMD64={"a" * 64}
+ARG GH_SHA256_ARM64={"b" * 64}
```

Where the values come from: the release `v2.106.1` of `cli/cli`, published on 2026-11-20. The sum of each arch is the sha256 of `gh_2.106.1_linux_<arch>.deb` in `gh_2.106.1_checksums.txt` of that release. `GH_MODULE_SUM` is the sum of the Go module `github.com/cli/cli/v2` at `v2.106.1`: the `h1:` hash of its `go.sum` line, computed from the zip file of the Go module proxy and present in the answer of the Go checksum database. `2.106.1` is a patch release on the line of the pin.

## Done when

- [ ] A pull request changes those lines, and no other line of the tree.
- [ ] The image build passes. It checks each download against its sum.
"""
HELM_BODY = f"""<!-- tool-pin-issue tool=helm version=3.22.2 -->
Bump the `helm` pin of `deploy/sandbox/Dockerfile` from `3.22.1` to `3.22.2`.

## The change

Exactly these lines of `deploy/sandbox/Dockerfile`:

```diff
-ARG HELM_VERSION=3.22.1
-ARG HELM_MODULE_SUM={OLD_MODULE_SUM}
+ARG HELM_VERSION=3.22.2
+ARG HELM_MODULE_SUM={NEW_MODULE_SUM}
```

Where the values come from: the release `v3.22.2` of `helm/helm`, published on 2026-11-20. `HELM_MODULE_SUM` is the sum of the Go module `helm.sh/helm/v3` at `v3.22.2`: the `h1:` hash of its `go.sum` line, computed from the zip file of the Go module proxy and present in the answer of the Go checksum database. `3.22.2` is a patch release on the line of the pin.

## Done when

- [ ] A pull request changes those lines, and no other line of the tree.
- [ ] The image build passes. It checks each download against its sum.
"""


def tool(name):
    return next(t for t in report.TOOLS if t["name"] == name)


def row(name, version=None, failed=False, license_sha256=OLD_LICENSE, published=PUBLISHED):
    """One row of the report, with the keys that `tool_pin_report.issue_data` reads. With
    `version`, the pin of the tool moves to it."""
    move = None
    if version:
        t = tool(name)
        sums = {}
        if report.MODULE_KEY in t:
            sums[report.MODULE_KEY] = NEW_MODULE_SUM
        if report.FILE_KEY in t:
            sums.update(NEW_SHA256)
        values = report.pin_values(t, version, sums, license_sha256 if report.license_arg(t) else None)
        move = {"version": version, "values": values, "published": published}
    return {"tool": name, "move": move, "not_checked": ["releases: OSError: <b>busy</b>"] if failed else []}


def other_sum(value):
    """Another sum of the same form and length: the last character of the hash changes."""
    at = len(value) - (2 if value.endswith("=") else 1)
    return value[:at] + ("0" if value[at] != "0" else "1") + value[at + 1 :]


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
    errors that `response.read()` raises after the request is done; `on_read` holds the
    fields that an issue gets right before a read by its number."""

    def __init__(self):
        self.issues, self.calls, self.fail, self.fail_read = [], [], {}, {}
        self.comments, self.labels, self.on_read = {}, [], {}
        # With a value, the answer of each page of the issue list in place of the issues.
        self.list_answer = None

    def add(self, number, tool="gh", version="2.106.1", state="open", body=None, labels=(issues.LABEL,), assignees=(), pull=False):
        if body is None:
            body = issues.MARKER.format(tool=tool, version=version) + "\na text\n"
        issue = {
            "number": number,
            "state": state,
            "body": body,
            "labels": [{"name": name} for name in labels],
            "assignees": [{"login": login} for login in assignees],
        }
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
            assert query["state"] == ["all"] and query["labels"] == [issues.LABEL], query
            if self.list_answer is not None:
                return Answer(self.list_answer)
            found = [i for i in self.issues if issues.LABEL in [label["name"] for label in i["labels"]]]
            # The pages of the API: `per_page` issues each, the newest first.
            size, page = int(query["per_page"][0]), int(query["page"][0])
            return Answer(found[::-1][(page - 1) * size : page * size])
        if method == "POST" and url.path == f"{prefix}/labels":
            self.labels.append(payload["name"])
            return Answer({})
        if method == "POST" and url.path == f"{prefix}/issues":
            issue = self.add(len(self.issues) + 100, body=payload["body"], labels=payload["labels"])
            issue["title"] = payload["title"]
            read_errors = self.fail_read.get((method, url.path))
            return Answer(issue, read_error=read_errors.pop(0) if read_errors else None)
        number = int(url.path.removeprefix(f"{prefix}/issues/").split("/")[0])
        issue = next(i for i in self.issues if i["number"] == number)
        if method == "GET" and url.path == f"{prefix}/issues/{number}":
            issue.update(self.on_read.pop(number, {}))
            return Answer(issue)
        if method == "POST" and url.path.endswith("/comments"):
            self.comments.setdefault(number, []).append(payload["body"])
            return Answer({})
        assert method == "PATCH" and url.path == f"{prefix}/issues/{number}", (method, url.path)
        issue.update(payload)
        return Answer(issue)

    def writes(self):
        return [(method, path.removeprefix(f"/repos/{REPO}")) for method, path, _ in self.calls if method != "GET"]


class IssuesCase(unittest.TestCase):
    """A checkout with the two Dockerfiles, and the API in memory."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for path, text in ((SANDBOX, SANDBOX_TEXT), (DOCKER, DOCKER_TEXT)):
            (self.root / path).parent.mkdir(parents=True)
            (self.root / path).write_text(text, encoding="utf-8")
        self.github = FakeGitHub()
        self.waits = []
        self.gh = row("gh", "2.106.1")
        self.helm = row("helm", "3.22.2")

    def data(self, *rows, skip_cooldown=False):
        return json.dumps(report.issue_data(list(rows), issues.load_pins(self.root), skip_cooldown, NOW))

    def set_pins(self, path, **values):
        """Move ARG lines of one Dockerfile of the checkout to other values, as a merge on main does."""
        text = (self.root / path).read_text(encoding="utf-8")
        for name, value in values.items():
            text, count = re.subn(rf"(?m)^ARG {name}=.*$", f"ARG {name}={value}", text)
            self.assertEqual(count, 1, name)
        (self.root / path).write_text(text, encoding="utf-8")

    def run_issues(self, data, *argv, ref="refs/heads/main", token="t", env=None):
        environ = {"GITHUB_REF": ref, "GITHUB_REPOSITORY": REPO, issues.DATA_ENV: data, **(env or {})}
        if token:
            environ["GITHUB_TOKEN"] = token
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, environ, clear=True), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            # The shared client waits between two attempts; a test gets the wait time and does not wait.
            code = issues.main(["--root", str(self.root), *argv], opener=self.github.opener, now=NOW, sleep=self.waits.append)
        return code, out.getvalue(), err.getvalue()


class RowTest(IssuesCase):
    """Each row of the table of the script."""

    def test_row_6_a_pin_that_can_move_and_no_issue_opens_one_issue_with_the_label_and_no_assignee(self):
        code, out, _ = self.run_issues(self.data(self.gh))
        self.assertEqual(code, 0)
        self.assertEqual(self.github.writes(), [("POST", "/labels"), ("POST", "/issues")])
        # The whole request: a title, a text and the one label. No assignee and no other label.
        self.assertEqual(
            self.github.calls[-1][2],
            {"title": "build(images): bump gh to 2.106.1 in deploy/docker/Dockerfile", "body": GH_BODY, "labels": ["ci:tool-pin"]},
        )
        self.assertIn("open     an issue for gh 2.106.1", out)
        self.assertIn("Done.", out)

    def test_the_text_of_the_issue_of_a_tool_with_a_go_module(self):
        self.run_issues(self.data(self.helm))
        (issue,) = self.github.issues
        self.assertEqual(issue["title"], "build(images): bump helm to 3.22.2 in deploy/sandbox/Dockerfile")
        self.assertEqual(issue["body"], HELM_BODY)

    def test_the_text_has_the_line_of_a_license_text_only_when_its_sum_changes(self):
        self.assertNotIn("GH_LICENSE_SHA256", GH_BODY)
        self.run_issues(self.data(row("gh", "2.106.1", license_sha256="c" * 64)))
        body = self.github.issues[0]["body"]
        self.assertIn(f"-ARG GH_SHA256_ARM64={'2' * 64}\n-ARG GH_LICENSE_SHA256={OLD_LICENSE}\n+ARG GH_VERSION=2.106.1\n", body)
        self.assertIn(f"+ARG GH_SHA256_ARM64={'b' * 64}\n+ARG GH_LICENSE_SHA256={'c' * 64}\n```\n", body)
        self.assertIn(" `GH_LICENSE_SHA256` is the sha256 of the license text of that repository at the tag `v2.106.1`. ", body)

    def test_the_text_names_no_issue_and_no_line_number_and_ends_with_the_two_boxes(self):
        for body in (GH_BODY, HELM_BODY):
            self.assertNotRegex(body, r"#\d")
            self.assertNotRegex(body, r"\blines? \d")
            self.assertEqual(body.count("- [ ] "), 2)
            self.assertTrue(body.splitlines()[-1].startswith("- [ ] The image build passes."))
            self.assertEqual(issues.marker_change(body), tuple(re.search(r"tool=(\S+) version=(\S+)", body).groups()))
            self.assertEqual(issues.marker_change(body.replace("\n", "\r\n")), issues.marker_change(body))

    def test_each_tool_that_can_move_gets_one_issue_of_its_own(self):
        code, _, _ = self.run_issues(self.data(self.helm, row("yq", "4.54.4"), self.gh))
        self.assertEqual(code, 0)
        # The label is made one time; then one issue for each tool, in the order of the report.
        self.assertEqual(self.github.writes(), [("POST", "/labels")] + [("POST", "/issues")] * 3)
        self.assertEqual(
            [issues.marker_change(issue["body"]) for issue in self.github.issues],
            [("helm", "3.22.2"), ("yq", "4.54.4"), ("gh", "2.106.1")],
        )
        # The same data again: each tool has its issue, and nothing is written.
        self.github.calls.clear()
        code, out, _ = self.run_issues(self.data(self.helm, row("yq", "4.54.4"), self.gh))
        self.assertEqual((code, self.github.writes()), (0, []))
        self.assertEqual(out.count("it holds the change of this run"), 3)

    def test_tofu_gets_no_issue_and_the_summary_names_it_with_the_reason(self):
        # The pin of tofu has a second copy in another file, so the text of an issue is not true for it.
        self.assertEqual(list(issues.NO_ISSUE_TOOLS), ["tofu"])
        tofu = row("tofu", "1.13.12")
        self.assertEqual([record["tool"] for record in json.loads(self.data(tofu))["tools"]], ["tofu"])
        line = (
            "nothing  tofu: this script files no issue for it (`hack/install-opentofu.sh` holds a second copy of its "
            "version, with two sums of the release archives that the report does not compute)"
        )
        code, out, _ = self.run_issues(self.data(tofu))
        self.assertEqual((code, self.github.writes(), self.github.issues), (0, [], []))
        self.assertIn(line, out)
        # Beside a tool that moves: the other tool gets its issue, and tofu gets none.
        code, _, _ = self.run_issues(self.data(tofu, self.gh))
        self.assertEqual((code, self.github.writes()), (0, [("POST", "/labels"), ("POST", "/issues")]))
        self.assertEqual([issues.marker_change(issue["body"]) for issue in self.github.issues], [("gh", "2.106.1")])
        # The line is there in each run, also with no move of tofu and with a failed read of it.
        for data in (self.data(), self.data(row("tofu", failed=True))):
            self.assertIn(line, self.run_issues(data)[1])

    def test_an_issue_with_the_marker_of_tofu_is_not_touched(self):
        # A person can open one by hand. The script closes nothing of a tool with no issue:
        # not as completed (the pin is at its version), and not as not planned.
        self.set_pins(SANDBOX, OPENTOFU_VERSION="1.13.12")
        self.github.add(7, tool="tofu", version="1.13.12")
        self.github.add(8, tool="tofu", version="1.13.5")
        before = json.dumps(self.github.issues)
        for data in (self.data(), self.data(row("tofu", "1.13.13")), self.data(row("tofu", failed=True))):
            code, out, _ = self.run_issues(data)
            self.assertEqual((code, self.github.writes()), (0, []))
            for number in (7, 8):
                self.assertIn(f"note     #{number} has the label ci:tool-pin and no marker of a tool of this script; not read", out)
        self.assertEqual(json.dumps(self.github.issues), before)
        self.assertEqual({path for _, path, _ in self.github.calls}, {f"/repos/{REPO}/issues"})

    def test_the_data_of_tofu_is_checked_as_the_data_of_each_tool(self):
        data = json.loads(self.data(row("tofu", "1.13.12")))
        data["tools"][0]["args"][1]["new"] = "a" * 64
        code, _, err = self.run_issues(json.dumps(data))
        self.assertEqual((code, self.github.calls), (1, []))
        self.assertIn("nothing written: tofu: the new value of OPENTOFU_MODULE_SUM does not have its form", err)

    def test_row_1_an_open_issue_whose_pins_are_on_main_closes_as_completed_with_a_comment_first(self):
        self.run_issues(self.data(self.gh))
        (issue,) = self.github.issues
        number = issue["number"]
        self.github.calls.clear()
        # A merge moved the four lines of the issue. The report finds nothing that can move.
        self.set_pins(
            DOCKER,
            GH_VERSION="2.106.1",
            GH_MODULE_SUM=NEW_MODULE_SUM,
            GH_SHA256_AMD64="a" * 64,
            GH_SHA256_ARM64="b" * 64,
        )
        code, out, _ = self.run_issues(self.data())
        self.assertEqual(code, 0)
        self.assertEqual(self.github.writes(), [("POST", f"/issues/{number}/comments"), ("PATCH", f"/issues/{number}")])
        self.assertEqual((issue["state"], issue["state_reason"]), ("closed", "completed"))
        self.assertEqual(
            self.github.comments[number],
            ["The `gh` pin of `deploy/docker/Dockerfile` on `main` is `2.106.1`, and each line of this issue has its "
             "new value. The workflow closes this issue as completed."],
        )
        self.assertIn(f"close    #{number} as completed (gh 2.106.1: each pin of it has its new value on main)", out)
        # No pin can move, so row 1 alone closes, and the run opens nothing.
        self.assertEqual(len(self.github.issues), 1)
        self.assertNotIn("open     an issue", out)

    def test_row_1_then_row_6_a_newer_release_gets_its_issue_in_the_same_run(self):
        # The pin is at the version of the issue, and a newer release can move: the run
        # closes the issue as completed, and the tool has no open issue then.
        old = self.github.add(7)
        self.set_pins(DOCKER, GH_VERSION="2.106.1")
        code, out, _ = self.run_issues(self.data(row("gh", "2.106.2")))
        self.assertEqual(code, 0)
        self.assertEqual(
            self.github.writes(),
            [("POST", "/issues/7/comments"), ("PATCH", "/issues/7"), ("POST", "/labels"), ("POST", "/issues")],
        )
        self.assertEqual((old["state"], old["state_reason"]), ("closed", "completed"))
        self.assertEqual(issues.marker_change(self.github.issues[-1]["body"]), ("gh", "2.106.2"))
        self.assertIn("-ARG GH_VERSION=2.106.1\n", self.github.issues[-1]["body"])
        self.assertIn("close    #7 as completed (gh 2.106.1: each pin of it has its new value on main)", out)
        self.assertIn("open     an issue for gh 2.106.2", out)
        # The same data again: the new issue holds the change of the run, and nothing is written.
        self.github.calls.clear()
        code, _, _ = self.run_issues(self.data(row("gh", "2.106.2")))
        self.assertEqual((code, self.github.writes()), (0, []))

    def test_row_1_then_row_5_a_closed_issue_with_the_change_of_this_run_opens_none(self):
        self.github.add(5, version="2.106.2", state="closed")
        self.github.add(7)
        self.set_pins(DOCKER, GH_VERSION="2.106.1")
        code, out, _ = self.run_issues(self.data(row("gh", "2.106.2")))
        self.assertEqual((code, self.github.writes()), (0, [("POST", "/issues/7/comments"), ("PATCH", "/issues/7")]))
        self.assertIn("nothing  gh 2.106.2: #5 is closed and holds this change", out)

    def test_row_1_closes_the_issue_of_a_tool_that_the_report_did_not_check_and_opens_none(self):
        self.github.add(7)
        self.set_pins(DOCKER, GH_VERSION="2.106.1")
        code, _, _ = self.run_issues(self.data(row("gh", failed=True)))
        self.assertEqual((code, self.github.writes()), (0, [("POST", "/issues/7/comments"), ("PATCH", "/issues/7")]))

    def test_row_1_is_first_an_issue_that_is_done_closes_also_with_an_assignee_or_the_label_needs_human(self):
        # Row 1 goes before row 2 on purpose: the values of the issue are on main, so the issue is done.
        self.set_pins(DOCKER, GH_VERSION="2.106.1")
        for fields in ({"assignees": ("octo-robot",)}, {"labels": (issues.LABEL, "needs-human")}):
            self.github = FakeGitHub()
            issue = self.github.add(7, **fields)
            code, out, _ = self.run_issues(self.data())
            self.assertEqual(code, 0, fields)
            self.assertEqual(self.github.writes(), [("POST", "/issues/7/comments"), ("PATCH", "/issues/7")], fields)
            self.assertEqual((issue["state"], issue["state_reason"]), ("closed", "completed"), fields)
            self.assertIn("The workflow closes this issue as completed.", self.github.comments[7][0])
            self.assertIn("close    #7 as completed (gh 2.106.1: each pin of it has its new value on main)", out)
            # The close changes the state only: the assignee and the labels stay.
            self.assertEqual(issue["assignees"], [{"login": login} for login in fields.get("assignees", ())])
            self.assertEqual([label["name"] for label in issue["labels"]], list(fields.get("labels", (issues.LABEL,))))

    def test_two_open_issues_of_one_tool_with_other_changes_both_close_and_one_issue_opens(self):
        # Only a person can make this state. Each issue gets its own read, comment and close.
        first, second = self.github.add(7, version="2.106.1"), self.github.add(9, version="2.106.2")
        code, _, _ = self.run_issues(self.data(row("gh", "2.106.3")))
        self.assertEqual(code, 0)
        self.assertEqual(
            self.github.writes(),
            [("POST", "/issues/7/comments"), ("PATCH", "/issues/7"), ("POST", "/issues/9/comments"),
             ("PATCH", "/issues/9"), ("POST", "/labels"), ("POST", "/issues")],
        )
        self.assertEqual([each["state_reason"] for each in (first, second)], ["not_planned", "not_planned"])
        self.assertEqual([issues.marker_change(issue["body"]) for issue in self.github.issues[2:]], [("gh", "2.106.3")])

    def test_two_open_issues_of_one_tool_one_with_the_change_of_this_run_get_nothing(self):
        # Row 3 fits the tool: the issue of the change stays, and the run opens no second one.
        # Two issues with the same change (a list that was behind a write) also stay.
        for other in ("2.105.9", "2.106.1"):
            self.github = FakeGitHub()
            self.github.add(7, version=other)
            self.github.add(9, version="2.106.1")
            code, out, _ = self.run_issues(self.data(self.gh))
            self.assertEqual((code, self.github.writes()), (0, []), other)
            self.assertIn("(gh 2.106.1: it holds the change of this run)", out)

    def test_two_open_issues_of_one_tool_one_with_an_assignee_get_nothing(self):
        self.github.add(7, version="2.105.9")
        self.github.add(9, version="2.106.1", assignees=("octo-robot",))
        code, out, _ = self.run_issues(self.data(row("gh", "2.106.2")))
        self.assertEqual((code, self.github.writes()), (0, []))
        self.assertIn("keep     #9 (gh: it has an assignee or the label needs-human; nothing for gh)", out)

    def test_two_open_issues_of_one_tool_one_done_closes_and_the_other_follows_its_row(self):
        # The pin is at the version of the first issue. The second issue holds the change of the run.
        self.set_pins(DOCKER, GH_VERSION="2.106.1")
        done, same = self.github.add(7, version="2.106.1"), self.github.add(9, version="2.106.2")
        code, _, _ = self.run_issues(self.data(row("gh", "2.106.2")))
        self.assertEqual((code, self.github.writes()), (0, [("POST", "/issues/7/comments"), ("PATCH", "/issues/7")]))
        self.assertEqual((done["state"], done["state_reason"], same["state"]), ("closed", "completed", "open"))

    def test_the_script_reads_each_page_of_the_issue_list(self):
        # 120 old closed issues, and the open issue of the change is the oldest: it is on page 2.
        self.github.add(1)
        for number in range(2, 122):
            self.github.add(number, tool="helm", version=f"3.21.{number}", state="closed")
        code, out, _ = self.run_issues(self.data(self.gh))
        self.assertEqual((code, self.github.writes()), (0, []))
        self.assertIn("keep     #1 (gh 2.106.1: it holds the change of this run)", out)
        self.assertEqual(len(self.github.calls), 2)
        # A closed issue of page 2 with the change of the run also counts (row 5).
        self.github = FakeGitHub()
        self.github.add(1, state="closed")
        for number in range(2, 102):
            self.github.add(number, tool="helm", version=f"3.21.{number}", state="closed")
        code, out, _ = self.run_issues(self.data(self.gh))
        self.assertEqual((code, self.github.writes()), (0, []))
        self.assertIn("nothing  gh 2.106.1: #1 is closed and holds this change", out)

    def test_an_issue_with_a_sum_that_is_not_on_main_is_not_completed(self):
        # The version of the issue is on main, and one sum of its text is not: row 1 does not fit.
        self.run_issues(self.data(self.gh))
        (issue,) = self.github.issues
        self.github.calls.clear()
        self.set_pins(DOCKER, GH_VERSION="2.106.1", GH_SHA256_AMD64="a" * 64, GH_SHA256_ARM64="9" * 64)
        code, _, _ = self.run_issues(self.data())
        self.assertEqual(code, 0)
        self.assertEqual((issue["state"], issue["state_reason"]), ("closed", "not_planned"))

    def test_row_2_an_open_issue_with_an_assignee_or_the_label_needs_human_gets_nothing(self):
        for fields in ({"assignees": ("octo-robot",)}, {"labels": (issues.LABEL, "needs-human")}):
            self.github = FakeGitHub()
            issue = self.github.add(7, **fields)
            before = json.dumps(issue)
            # A newer release can move, and the pin moved on: neither changes an issue that a contributor holds.
            for data in (self.data(self.gh), self.data(row("gh", "2.106.2")), self.data()):
                code, out, _ = self.run_issues(data)
                self.assertEqual((code, self.github.writes()), (0, []), fields)
                self.assertIn("keep     #7 (gh: it has an assignee or the label needs-human; nothing for gh)", out)
            self.assertEqual(json.dumps(issue), before)
            # The run reads the list only: no read of the issue by its number.
            self.assertEqual({path for _, path, _ in self.github.calls}, {f"/repos/{REPO}/issues"})

    def test_row_2_the_summary_lists_the_issue(self):
        self.github.add(7, assignees=("octo-robot",))
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            self.run_issues(self.data(self.gh, self.helm), env={issues.SUMMARY_ENV: str(summary)})
            self.assertEqual(
                summary.read_text(encoding="utf-8"),
                "## Tool pin issues\n\n"
                "- open     an issue for helm 3.22.2\n"
                "- nothing  yq: no pin can move, and no issue is open\n"
                "- nothing  tofu: this script files no issue for it (`hack/install-opentofu.sh` holds a second copy of "
                "its version, with two sums of the release archives that the report does not compute)\n"
                "- keep     #7 (gh: it has an assignee or the label needs-human; nothing for gh)\n",
            )

    def test_row_3_an_open_issue_with_the_change_of_this_run_gets_nothing(self):
        self.github.add(7)
        code, out, _ = self.run_issues(self.data(self.gh))
        self.assertEqual((code, self.github.writes()), (0, []))
        self.assertIn("keep     #7 (gh 2.106.1: it holds the change of this run)", out)

    def test_row_4_a_newer_release_closes_the_open_issue_as_not_planned_and_opens_the_new_one(self):
        old = self.github.add(7)
        code, out, _ = self.run_issues(self.data(row("gh", "2.106.2")))
        self.assertEqual(code, 0)
        # The read by number, the comment, the state, then the new issue.
        self.assertEqual(
            [(method, path.removeprefix(f"/repos/{REPO}")) for method, path, _ in self.github.calls][1:],
            [("GET", "/issues/7"), ("POST", "/issues/7/comments"), ("PATCH", "/issues/7"), ("POST", "/labels"), ("POST", "/issues")],
        )
        self.assertEqual((old["state"], old["state_reason"]), ("closed", "not_planned"))
        self.assertEqual(
            self.github.comments[7],
            ["This issue holds the bump of `gh` to `2.106.1`. The report of 2026-12-07 finds a bump to `2.106.2`, and "
             "the `gh` pin on `main` is `2.106.0`. The workflow closes this issue as not planned."],
        )
        self.assertEqual(issues.marker_change(self.github.issues[-1]["body"]), ("gh", "2.106.2"))
        self.assertIn("close    #7 as not planned (gh 2.106.1: the report finds a bump to `2.106.2`)", out)

    def test_row_4_no_pin_that_can_move_closes_the_open_issue_and_opens_none(self):
        # The pin moved past the version of the issue, or the release is gone.
        old = self.github.add(7)
        self.set_pins(DOCKER, GH_VERSION="2.106.3")
        code, _, _ = self.run_issues(self.data())
        self.assertEqual((code, self.github.writes()), (0, [("POST", "/issues/7/comments"), ("PATCH", "/issues/7")]))
        self.assertEqual((old["state"], old["state_reason"]), ("closed", "not_planned"))
        self.assertEqual(
            self.github.comments[7],
            ["This issue holds the bump of `gh` to `2.106.1`. The report of 2026-12-07 finds no release that the pin "
             "can move to, and the `gh` pin on `main` is `2.106.3`. The workflow closes this issue as not planned."],
        )

    def test_row_4_an_issue_that_got_an_assignee_after_the_list_gets_nothing(self):
        issue = self.github.add(7)
        self.github.on_read[7] = {"assignees": [{"login": "octo-robot"}]}
        code, out, _ = self.run_issues(self.data(row("gh", "2.106.2")))
        self.assertEqual((code, self.github.writes()), (0, []))
        self.assertEqual(issue["state"], "open")
        self.assertIn("keep     #7 (gh: it has an assignee or the label needs-human now; nothing for gh)", out)

    def test_row_4_an_issue_that_got_the_label_needs_human_after_the_list_gets_nothing(self):
        issue = self.github.add(7)
        self.github.on_read[7] = {"labels": [{"name": issues.LABEL}, {"name": "needs-human"}]}
        code, out, _ = self.run_issues(self.data(row("gh", "2.106.2")))
        self.assertEqual((code, self.github.writes()), (0, []))
        self.assertEqual(issue["state"], "open")
        self.assertIn("keep     #7 (gh: it has an assignee or the label needs-human now; nothing for gh)", out)

    def test_row_4_an_issue_that_a_person_closed_after_the_list_keeps_its_state(self):
        issue = self.github.add(7)
        self.github.on_read[7] = {"state": "closed", "state_reason": "completed"}
        code, _, _ = self.run_issues(self.data(row("gh", "2.106.2")))
        self.assertEqual((code, self.github.writes()), (0, [("POST", "/labels"), ("POST", "/issues")]))
        self.assertEqual((issue["state"], issue["state_reason"]), ("closed", "completed"))

    def test_row_4_then_row_5_a_closed_issue_with_the_change_of_this_run_opens_none(self):
        self.github.add(5, version="2.106.2", state="closed")
        self.github.add(7)
        code, _, _ = self.run_issues(self.data(row("gh", "2.106.2")))
        self.assertEqual((code, self.github.writes()), (0, [("POST", "/issues/7/comments"), ("PATCH", "/issues/7")]))

    def test_row_5_a_closed_issue_with_the_change_of_this_run_gets_nothing_and_opens_none(self):
        closed = self.github.add(7, state="closed")
        code, out, _ = self.run_issues(self.data(self.gh))
        self.assertEqual((code, self.github.writes()), (0, []))
        self.assertEqual(closed["state"], "closed")
        self.assertIn("nothing  gh 2.106.1: #7 is closed and holds this change", out)

    def test_a_closed_issue_with_another_change_does_not_hold_the_new_issue(self):
        self.github.add(7, version="2.106.0", state="closed")
        self.github.add(8, tool="helm", version="2.106.1", state="closed")
        code, _, _ = self.run_issues(self.data(self.gh))
        self.assertEqual((code, self.github.writes()), (0, [("POST", "/labels"), ("POST", "/issues")]))

    def test_a_tool_that_the_report_did_not_check_keeps_its_issue_and_opens_none(self):
        # A failed read says nothing about the pin: the open issue is not closed as not planned.
        issue = self.github.add(7)
        code, out, _ = self.run_issues(self.data(row("gh", failed=True), self.helm))
        self.assertEqual((code, self.github.writes()), (0, [("POST", "/labels"), ("POST", "/issues")]))
        self.assertEqual(issue["state"], "open")
        self.assertIn("nothing  gh: the report did not check it in this run", out)
        self.assertEqual(issues.marker_change(self.github.issues[-1]["body"]), ("helm", "3.22.2"))
        # The error text of the failed read is not in the data.
        self.assertNotIn("busy", self.data(row("gh", failed=True)))

    def test_an_issue_with_no_marker_of_a_tool_and_a_pull_request_are_not_touched(self):
        self.github.add(3, body="a text of a person")
        self.github.add(4, pull=True)
        self.github.add(5, tool="node", version="26.16.0")
        # The marker counts on the first line only: a text that quotes one is the text of a person.
        self.github.add(6, body="a person pasted this:\n" + issues.MARKER.format(tool="gh", version="2.106.0") + "\n")
        self.github.add(7, tool="npm", version="11.22.0")
        self.github.add(8, tool="uv", version="0.13.16")
        before = json.dumps(self.github.issues)
        code, out, _ = self.run_issues(self.data(self.gh))
        self.assertEqual(code, 0)
        for number in (3, 5, 6, 7, 8):
            self.assertIn(f"note     #{number} has the label ci:tool-pin and no marker of a tool of this script; not read", out)
        self.assertNotIn("#4", out)
        self.assertEqual(self.github.writes(), [("POST", "/labels"), ("POST", "/issues")])
        self.assertEqual(json.dumps(self.github.issues[:6]), before)

    def test_no_request_sets_an_assignee_or_changes_a_text_or_a_label_of_an_issue(self):
        # One run with an open, a close as completed and a close as not planned.
        self.github.add(7)
        self.github.add(8, tool="helm", version="3.22.1")
        self.run_issues(self.data(row("gh", "2.106.2"), row("yq", "4.54.4")))
        self.assertEqual(len(self.github.writes()), 7)
        for method, path, payload in self.github.calls:
            if method == "PATCH":
                self.assertIn(sorted(payload), (["state", "state_reason"],), path)
            elif method == "POST" and path.endswith("/issues"):
                self.assertEqual(sorted(payload), ["body", "labels", "title"])
                self.assertEqual(payload["labels"], [issues.LABEL])
            elif method == "POST" and path.endswith("/comments"):
                self.assertEqual(sorted(payload), ["body"])
            self.assertNotIn("assignee", json.dumps(payload))


class GuardTest(IssuesCase):
    """Each guard writes nothing."""

    def assert_nothing_written(self, data, reason, name=None, **kwargs):
        """`reason` is a part of the refusal text that only the guard of the case prints.
        So the case fails when that guard is gone, also if a later check refuses the data."""
        self.assertTrue(reason, name)
        code, out, err = self.run_issues(data, **kwargs)
        self.assertEqual(code, 1, name)
        self.assertIn("the run stopped, nothing written: ", err, name)
        self.assertIn(reason, err, name)
        # One line, with no workflow command in it.
        self.assertEqual((len(err.splitlines()), "::error::" in err), (1, False), name)
        self.assertEqual(self.github.calls, [], name)
        return err

    def test_a_dry_run_prints_each_action_and_each_text_and_sends_only_reads(self):
        self.github.add(7)
        self.github.add(8, tool="helm", version="3.22.2")
        self.set_pins(SANDBOX, HELM_VERSION="3.22.2")
        code, out, _ = self.run_issues(self.data(row("gh", "2.106.2")), "--dry-run", ref="refs/heads/a-branch")
        self.assertEqual(code, 0)
        self.assertEqual({method for method, _, _ in self.github.calls}, {"GET"})
        self.assertIn("close    #8 as completed (helm 3.22.2: each pin of it has its new value on main)", out)
        self.assertIn("The comment on #8:\nThe `helm` pin of `deploy/sandbox/Dockerfile` on `main` is `3.22.2`", out)
        self.assertIn("close    #7 as not planned (gh 2.106.1: the report finds a bump to `2.106.2`)", out)
        self.assertIn("The comment on #7:\nThis issue holds the bump of `gh` to `2.106.1`.", out)
        self.assertIn("open     an issue for gh 2.106.2", out)
        self.assertIn("The title: build(images): bump gh to 2.106.2 in deploy/docker/Dockerfile\nThe text:\n", out)
        self.assertIn("+ARG GH_VERSION=2.106.2\n", out)
        self.assertIn("Dry run: nothing written.", out)
        self.assertEqual([issue["state"] for issue in self.github.issues], ["open", "open"])

    def test_the_client_of_a_dry_run_refuses_each_request_that_is_not_a_get(self):
        api = issues.GitHubAPI(REPO, "t", dry_run=True, opener=self.github.opener)
        for call in (api.ensure_label, lambda: api.create_issue("t", "b"), lambda: api.comment(1, "b"),
                     lambda: api.set_state(1, "closed")):
            with self.assertRaises(issues.tracking.DryRunWrite):
                call()
        self.assertEqual(self.github.calls, [])

    def test_a_run_that_writes_needs_the_ref_main(self):
        for ref in ("refs/heads/a-branch", "refs/pull/5/merge", ""):
            code, _, err = self.run_issues(self.data(self.gh), ref=ref)
            self.assertEqual(code, 1, ref)
            self.assertIn("a run that writes needs the ref refs/heads/main", err)
        self.assertEqual(self.github.calls, [])

    def test_no_token_or_no_data_fails_before_a_request(self):
        code, _, err = self.run_issues(self.data(self.gh), token=None)
        self.assertEqual(code, 1)
        self.assertIn("GITHUB_TOKEN or GH_TOKEN is not set", err)
        code, _, err = self.run_issues("")
        self.assertEqual(code, 1)
        self.assertIn("TOOL_PIN_ISSUES_DATA is not set", err)
        self.assertEqual(self.github.calls, [])

    def test_data_of_a_run_with_the_cooldown_off_writes_nothing(self):
        self.github.add(7, version="2.106.0")
        for argv in ((), ("--dry-run",)):
            code, _, err = self.run_issues(self.data(self.gh, skip_cooldown=True), *argv)
            self.assertEqual(code, 1)
            self.assertIn("the run stopped, nothing written: the report ran with the cooldown off", err)
        self.assertEqual(self.github.calls, [])

    def test_a_report_of_another_tree_writes_nothing(self):
        # The report job read this tree; then a pin moved (or the job that writes has the
        # tip of main and the report had an old commit).
        data = self.data(self.gh)
        self.set_pins(SANDBOX, KUBECTL_VERSION="1.36.8")
        self.assert_nothing_written(data, "the pins of this checkout are not the pins that the report read")

    def test_an_old_value_that_is_not_the_pin_of_the_checkout_writes_nothing(self):
        # The sum of the data agrees, and one old value of a tool does not.
        data = json.loads(self.data(self.gh))
        data["tools"][0]["args"][2]["old"] = "3" * 64
        self.assert_nothing_written(json.dumps(data), "gh: the old value of GH_SHA256_AMD64 is not the pin of this checkout")

    def test_a_checkout_without_a_pin_line_writes_nothing(self):
        data = self.data(self.gh)
        (self.root / DOCKER).write_text(DOCKER_TEXT.replace(f"ARG GH_LICENSE_SHA256={OLD_LICENSE}\n", ""), encoding="utf-8")
        self.assert_nothing_written(data, "deploy/docker/Dockerfile has 0 lines `ARG GH_LICENSE_SHA256=<value>`")
        # The line of a tool by hand: the report script reads it for the sum over the pins.
        (self.root / DOCKER).write_text(DOCKER_TEXT.replace("ARG GCLOUD_VERSION=595.0.0\n", ""), encoding="utf-8")
        self.assert_nothing_written(data, "deploy/docker/Dockerfile has 0 lines `ARG GCLOUD_VERSION=<value>`")
        (self.root / DOCKER).unlink()
        self.assert_nothing_written(data, "[Errno 2] No such file or directory")

    def test_a_pin_of_the_checkout_that_is_no_version_writes_nothing(self):
        # The report shows such a tool as not checked; data that moves its pin is of another form.
        self.set_pins(DOCKER, GH_VERSION="v2.106.0")
        self.assert_nothing_written(self.data(self.gh), "gh: the pin of this checkout is no version")

    def test_an_answer_of_the_issue_list_that_is_no_list_of_issues_stops_the_run_and_writes_nothing(self):
        # Issue 7 holds the change of the run. An answer with no issue in it must not read as "no issue".
        self.github.add(7)
        for answer in ({}, {"message": "Server Error"}, "issues", 0, [7], [None], [{"number": "7", "state": "open"}], [{"number": 7}]):
            self.github.calls.clear()
            self.github.list_answer = answer
            for argv in ((), ("--dry-run",)):
                code, out, err = self.run_issues(self.data(self.gh), *argv)
                self.assertEqual((code, self.github.writes()), (1, []), answer)
                self.assertIn("the run stopped: page 1 of the issue list of GitHub is no list of issues", err, answer)
                self.assertNotIn("open     an issue", out, answer)
        # A list with no issue is a good answer: the run opens the issue.
        self.github = FakeGitHub()
        code, _, _ = self.run_issues(self.data(self.gh))
        self.assertEqual((code, self.github.writes()), (0, [("POST", "/labels"), ("POST", "/issues")]))

    def test_an_answer_for_one_issue_that_is_no_issue_stops_the_run_before_the_close(self):
        issue = self.github.add(7)
        self.github.on_read[7] = {"state": None}
        code, _, err = self.run_issues(self.data(row("gh", "2.106.2")))
        self.assertEqual((code, self.github.writes()), (1, []))
        self.assertIn("the run stopped: the answer of GitHub for #7 is no issue", err)
        self.assertEqual(self.github.comments, {})
        self.assertIsNone(issue["state"])

    def test_data_of_an_earlier_report_writes_nothing(self):
        # A second attempt of only the job that writes gets the output of the report job of the first
        # attempt. With no pin moved, the sum agrees; the time of the report is what tells.
        def made(delta):
            data = json.loads(self.data(self.gh))
            data["made_at"] = (NOW + delta).strftime(report.ISSUES_TIME_FORMAT)
            return json.dumps(data)

        hours, minutes = datetime.timedelta(hours=1), datetime.timedelta(minutes=1)
        for delta in (-(issues.DATA_MAX_AGE_HOURS * hours + minutes), -3 * 24 * hours,
                      (issues.DATA_CLOCK_SKEW_MINUTES + 1) * minutes):
            self.assert_nothing_written(made(delta), "with the data of an earlier report. Start a new run", delta)
        # The report of a run that is in time, also with a clock that is a little ahead: accepted.
        for delta in (-(issues.DATA_MAX_AGE_HOURS * hours - minutes), -minutes, 2 * minutes):
            self.github = FakeGitHub()
            code, _, _ = self.run_issues(made(delta))
            self.assertEqual((code, len(self.github.issues)), (0, 1), delta)

    def test_data_of_another_form_writes_nothing(self):
        # Each case changes one thing, and each other field of the data agrees with it. So the
        # guard that the case names is the only check that refuses the data.
        good = json.loads(self.data(self.gh))
        (record,) = good["tools"]
        gh = tool("gh")

        def top(**fields):
            return json.dumps({**good, **fields})

        def changed(**fields):
            return json.dumps({**good, "tools": [{**record, **fields}]})

        def arg(index, **fields):
            args = [dict(each) for each in record["args"]]
            args[index].update(fields)
            return args

        def to_version(version):
            """The data of a bump to `version`: the version line, the version, the tag and the words."""
            words = report.source_words(gh, version, PUBLISHED, False)
            return changed(version=version, tag=f"v{version}", source=words, args=arg(0, new=version))

        def with_license(new):
            """The data with another new sum of the license text, and the words that name that line."""
            return changed(args=arg(4, new=new), source=report.source_words(gh, "2.106.1", PUBLISHED, True))

        def on_day(published):
            """The data with another publish day, and the words that this checkout makes from that day."""
            return changed(published=published, source=report.source_words(gh, "2.106.1", published, False))

        data_keys = "the data does not have the keys made_at, skip_cooldown, pins_sha256, not_checked, tools"
        tool_keys = "a tool of the data does not have the keys tool, dockerfile, version, tag, published, args, source"
        arg_keys = "gh: an ARG line of the data does not have the keys name, old, new"
        arg_names = "gh: the ARG names of the data are not the ARG lines of this checkout, in the order of the file"
        no_tool = "a tool of the data is no tool whose pin an issue can move"
        no_tools = "not_checked is not a list of tools whose pin an issue can move"
        cooldown = "the report ran with the cooldown off, or its flag is no flag"
        other_tree = "the pins of this checkout are not the pins that the report read"
        two_times = "gh: the tool is in the data two times, or it is also not checked"
        version_form = "gh: the new value of GH_VERSION does not have its form"
        no_line = "gh: the new version is no newer release on the line of the pin"
        no_day = "gh: the publish day is no day"
        words = "gh: the words on the source of the values are not the words of this checkout"
        cases = {
            "not JSON": ("{", "the data is not JSON"),
            "a list": ("[]", data_keys),
            "a key more": (top(extra=1), data_keys),
            "a key less": (json.dumps({k: v for k, v in good.items() if k != "pins_sha256"}), data_keys),
            "a time of another form": (top(made_at="yesterday"), "made_at is not the time of a report"),
            "a time that is a number": (top(made_at=1796000000), "made_at is not the time of a report"),
            "a cooldown flag that is a text": (top(skip_cooldown="false"), cooldown),
            "a cooldown flag that is a number": (top(skip_cooldown=0), cooldown),
            "no cooldown flag": (top(skip_cooldown=None), cooldown),
            "a sum that is a number": (top(pins_sha256=1), other_tree),
            "the sum of another tree": (top(pins_sha256="0" * 64), other_tree),
            "tools that are no list": (top(tools={}), "tools is not a list"),
            "not_checked that is no list": (top(not_checked="gh"), no_tools),
            "a not-checked tool that is no tool": (top(not_checked=["x\n::error::forged"]), no_tools),
            "a not-checked tool by hand": (top(not_checked=["kubectl"]), no_tools),
            "a not-checked npm": (top(not_checked=["npm"]), no_tools),
            "a not-checked uv": (top(not_checked=["uv"]), no_tools),
            "a not-checked tool by hand with no repository": (top(not_checked=["gcloud"]), no_tools),
            "a not-checked value that is a list": (top(not_checked=[["gh"]]), no_tools),
            "a tool that moves and is not checked": (top(not_checked=["gh"]), two_times),
            "the same tool two times": (top(tools=[record, record]), two_times),
            "a tool that is no object": (top(tools=["gh"]), tool_keys),
            "a tool with a key more": (changed(extra=1), tool_keys),
            "a tool with a key less": (top(tools=[{k: v for k, v in record.items() if k != "tag"}]), tool_keys),
            "a name of no tool": (changed(tool="x\n::error::forged"), no_tool),
            "a name that is a list": (changed(tool=["gh"]), no_tool),
            "a tool by hand": (changed(tool="node"), no_tool),
            "npm, a tool by hand": (changed(tool="npm"), no_tool),
            "uv, a tool by hand": (changed(tool="uv"), no_tool),
            "a tool by hand with no repository": (changed(tool="gcloud"), no_tool),
            "the name of another tool": (changed(tool="helm"), "helm: the Dockerfile of the data is not the Dockerfile of the tool"),
            "another Dockerfile": (changed(dockerfile=SANDBOX), "gh: the Dockerfile of the data is not the Dockerfile of the tool"),
            "ARG lines that are no list": (changed(args="GH_VERSION"), arg_keys),
            "an ARG line that is no object": (changed(args=["GH_VERSION"]), arg_keys),
            "an ARG line with a key more": (changed(args=arg(0, extra=1)), arg_keys),
            "an ARG line less": (changed(args=record["args"][:3]), arg_names),
            "ARG lines in another order": (changed(args=record["args"][::-1]), arg_names),
            "an ARG name of no line": (changed(args=arg(1, name="GH_SHA256_S390X")), arg_names),
            "an old version of another value": (changed(args=arg(0, old="2.105.0")), "gh: the old value of GH_VERSION is not the pin of this checkout"),
            "an old sum of another value": (changed(args=arg(3, old="3" * 64)), "gh: the old value of GH_SHA256_ARM64 is not the pin of this checkout"),
            "a new version with markup": (to_version("2.106.1 [x](https://example.com)"), version_form),
            "a new version with a line end": (to_version("2.106.1\n"), version_form),
            "a new version with a leading zero": (to_version("2.106.01"), version_form),
            "a new version with a letter": (to_version("2.106.1a"), version_form),
            "a new version that is a number": (changed(args=arg(0, new=2)), version_form),
            "a new sum with an upper-case letter": (changed(args=arg(2, new="A" * 64)), "gh: the new value of GH_SHA256_AMD64 does not have its form"),
            "a new sum that is short": (changed(args=arg(3, new="a" * 63)), "gh: the new value of GH_SHA256_ARM64 does not have its form"),
            "a new sum of the form of a module sum": (changed(args=arg(2, new=NEW_MODULE_SUM)), "gh: the new value of GH_SHA256_AMD64 does not have its form"),
            "a new license sum with a line end": (with_license("c" * 64 + "\n"), "gh: the new value of GH_LICENSE_SHA256 does not have its form"),
            "a new license sum that is no text": (with_license(None), "gh: the new value of GH_LICENSE_SHA256 does not have its form"),
            # The version, the tag and the words say 2.106.2, and the version line says 2.106.1.
            "a version that is not the new value of its line": (
                changed(version="2.106.2", tag="v2.106.2", source=report.source_words(gh, "2.106.2", PUBLISHED, False)),
                "gh: the version of the data is not the new value of GH_VERSION",
            ),
            "a new version that is the pin": (to_version("2.106.0"), no_line),
            "a new version that is older": (to_version("2.105.9"), no_line),
            "a new version on a newer line": (to_version("2.107.0"), no_line),
            "a new version on a newer first number": (to_version("3.0.0"), no_line),
            "a new version with one number more": (to_version("2.106.0.1"), no_line),
            "a new version with one number less": (to_version("2.106"), no_line),
            "another tag": (changed(tag="2.106.1"), "gh: the tag is not the tag of the version"),
            "a tag with markup": (changed(tag="v2.106.1](https://example.com)"), "gh: the tag is not the tag of the version"),
            "a publish day of another form": (on_day("2026-11-20T00:00:00Z"), no_day),
            "a publish day with no leading zero": (on_day("2026-11-2"), no_day),
            "a publish day that is no day": (on_day("2026-02-30"), no_day),
            "a publish day that is a number": (on_day(20261120), no_day),
            "a publish day with markup": (on_day("2026-11-20. @octo-org/owners see [the notes](https://example.com)"), no_day),
            "a publish day with a line end": (on_day("2026-11-20\n"), no_day),
            "other words on the source": (changed(source=record["source"] + " See https://example.com."), words),
            "words on the source that are no text": (changed(source=None), words),
        }
        for name, (data, reason) in cases.items():
            self.assert_nothing_written(data, reason, name)
        # The checks of the test itself: the good data, and the good data of a license sum that moves, go.
        for data in (json.dumps(good), with_license("c" * 64), on_day("2026-11-19"), to_version("2.106.2")):
            self.github = FakeGitHub()
            code, _, _ = self.run_issues(data)
            self.assertEqual((code, len(self.github.issues)), (0, 1))

    def test_the_form_of_each_new_value_of_a_module_tool_is_checked(self):
        good = json.loads(self.data(self.helm))
        (record,) = good["tools"]
        for name, new in (("a sha256 as the module sum", "a" * 64), ("a module sum with no prefix", "B" * 43 + "="),
                          ("a module sum with markup", NEW_MODULE_SUM + "`")):
            args = [dict(each) for each in record["args"]]
            args[1]["new"] = new
            data = json.dumps({**good, "tools": [{**record, "args": args}]})
            self.assert_nothing_written(data, "helm: the new value of HELM_MODULE_SUM does not have its form", name)

    def test_a_text_that_does_not_stay_below_the_limit_of_the_reader_writes_nothing(self):
        self.assertEqual(issues.MAX_BODY_CHARS, 8192)
        # Each value has its form, and the version has very many digits.
        version = "2.106." + "9" * 2000
        long = row("gh", version)
        self.assert_nothing_written(self.data(long), "gh: the text of the issue does not stay below 8192 characters")
        # A second tool with a good text does not get its issue either: the run checks each text first.
        self.assert_nothing_written(self.data(self.helm, long), "gh: the text of the issue does not stay below 8192 characters")
        # The limit itself: a text of one character less than the limit goes, a text of the limit does not.
        change = json.loads(self.data(self.gh))["tools"][0]
        room = issues.MAX_BODY_CHARS - len(issues.issue_text(tool("gh"), change)[1])
        self.assertGreater(room, 6000)
        self.assertEqual(len(issues.issue_text(tool("gh"), {**change, "source": change["source"] + "x" * (room - 1)})[1]), 8191)
        with self.assertRaises(issues.BadData):
            issues.issue_text(tool("gh"), {**change, "source": change["source"] + "x" * room})

    def test_the_request_that_opens_an_issue_is_sent_one_time_only(self):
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
            code, _, err = self.run_issues(self.data(self.helm, self.gh))
            self.assertEqual(code, 1)
            self.assertIn("the run stopped", err)
            # The run stops at the first tool: no request for the second one.
            self.assertEqual([call[:2] for call in self.github.calls if call[0] == "POST"],
                             [("POST", f"/repos/{REPO}/labels"), ("POST", path)])
        self.assertEqual(self.github.issues, [])

        self.github = FakeGitHub()
        self.github.fail_read[("POST", path)] = [ConnectionResetError("Connection reset by peer")]
        code, _, err = self.run_issues(self.data(self.gh))
        self.assertEqual(code, 1)
        self.assertEqual(len(self.github.issues), 1)
        # The next run reads the issue that GitHub made, and opens no second one.
        self.github.calls.clear()
        code, _, _ = self.run_issues(self.data(self.gh))
        self.assertEqual((code, self.github.writes()), (0, []))

    def test_a_comment_that_fails_leaves_the_issue_as_it_was(self):
        # The comment goes first: when it fails, the next run finds the open issue and sends it again.
        issue = self.github.add(7)
        before = dict(issue)
        self.github.fail[("POST", f"/repos/{REPO}/issues/7/comments")] = [http_error(403)]
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            code, _, err = self.run_issues(self.data(row("gh", "2.106.2")), env={issues.SUMMARY_ENV: str(summary)})
            # The summary holds what the run did before the request that failed.
            self.assertIn("- close    #7 as not planned", summary.read_text(encoding="utf-8"))
        self.assertEqual(code, 1)
        self.assertIn("the run stopped", err)
        self.assertEqual(issue, before)
        self.assertEqual(self.github.writes(), [("POST", "/issues/7/comments")])

    def test_the_wait_between_two_attempts_of_a_request_does_not_run_in_a_test(self):
        self.github.add(7)
        self.github.fail[("POST", f"/repos/{REPO}/issues/7/comments")] = [http_error(502), http_error(503)]
        code, _, _ = self.run_issues(self.data())
        self.assertEqual(code, 0)
        self.assertEqual(len(self.waits), 2)
        self.assertEqual(len(self.github.comments[7]), 1)


class RealTreeTest(unittest.TestCase):
    """The script against the files of the tree."""

    def test_a_tool_with_no_issue_has_a_second_copy_of_its_version_in_the_file_of_its_reason(self):
        # The reason of each tool with no issue names a file. While that file holds the version of
        # the Dockerfile a second time, the text "no other line of the tree" is not true for the tool.
        pins = issues.load_pins(REPO_ROOT)
        self.assertEqual(list(issues.NO_ISSUE_TOOLS), ["tofu"])
        for name, reason in issues.NO_ISSUE_TOOLS.items():
            t = issues.patch_tools()[name]
            (path,) = re.findall(r"`([^`]+)`", reason)
            version_arg = report.arg_names(t)[0]
            copy = (REPO_ROOT / path).read_text(encoding="utf-8")
            self.assertIn(f'{version_arg}="{pins[name][version_arg]}"', copy, name)

    def test_each_tool_with_an_issue_fits_the_marker_and_the_text_of_its_issue_stays_below_the_limit(self):
        pins = issues.load_pins(REPO_ROOT)
        self.assertEqual(list(issues.patch_tools()), ["helm", "yq", "tofu", "gh"])
        self.assertEqual(list(issues.issue_tools()), ["helm", "yq", "gh"])
        for name, t in issues.issue_tools().items():
            version_arg, sum_args = report.arg_names(t)
            # The pins of the tree, in the order of the file: the version, then the sums.
            self.assertEqual(list(pins[name])[: 1 + len(sum_args)], [version_arg, *sum_args], name)
            for arg, value in pins[name].items():
                self.assertRegex(value, f"^{issues.value_pattern(t, arg).pattern}$", arg)
            numbers = pins[name][version_arg].split(".")
            version = ".".join([*numbers[:-1], str(int(numbers[-1]) + 1)])
            self.assertEqual(issues.marker_change(issues.MARKER.format(tool=name, version=version)), (name, version))
            # The longest text of the tool: each line of it changes.
            new = {arg: version if arg == version_arg else other_sum(value) for arg, value in pins[name].items()}
            change = {
                "tool": name,
                "dockerfile": t["dockerfile"],
                "version": version,
                "args": [{"name": arg, "old": pins[name][arg], "new": new[arg]} for arg in pins[name]],
                "source": report.source_words(t, version, PUBLISHED, bool(report.license_arg(t))),
            }
            title, body = issues.issue_text(t, change)
            self.assertLess(len(body), issues.MAX_BODY_CHARS // 4, name)
            self.assertEqual(title, f"build(images): bump {name} to {version} in {t['dockerfile']}")
            self.assertEqual(body.count("\n+ARG "), len(pins[name]), name)

    def test_the_docs_name_the_label_the_variable_and_the_input(self):
        text = " ".join(TOOL_PIN_DOC.read_text(encoding="utf-8").split())
        for word in (f"`{issues.LABEL}`", "`TOOL_PIN_ISSUES`", "`tool_pin_issues`", "scripts/tool_pin_issues.py"):
            self.assertIn(word, text)
        # The tools with an issue, and each tool with none with the reason of the script.
        self.assertIn(f"one issue for each of {', '.join(list(issues.issue_tools())[:-1])} and {list(issues.issue_tools())[-1]}", text)
        for name, reason in issues.NO_ISSUE_TOOLS.items():
            self.assertIn(f"{name} gets no issue: {reason}", text)


class WorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.document = yaml.safe_load(WORKFLOW_FILE.read_text(encoding="utf-8"))
        # A bare `on:` key reads as the boolean True (YAML 1.1).
        cls.on = cls.document.get("on") or cls.document.get(True)
        cls.jobs = cls.document["jobs"]

    def checkout(self, job):
        (step,) = [step for step in self.jobs[job]["steps"] if step.get("uses", "").startswith("actions/checkout@")]
        return step

    def test_the_input_of_a_dispatch_is_off_unless_the_maintainer_says_more(self):
        choice = self.on["workflow_dispatch"]["inputs"]["tool_pin_issues"]
        self.assertEqual((choice["type"], choice["options"], choice["default"]), ("choice", ["off", "dry-run", "write"], "off"))
        # The input of the tracking issue stays as it is.
        dry_run = self.on["workflow_dispatch"]["inputs"]["dry_run"]
        self.assertEqual((dry_run["type"], dry_run["default"]), ("boolean", True))
        self.assertEqual(sorted(self.on["workflow_dispatch"]["inputs"]), ["dry_run", "skip_cooldown", "tool_pin_issues"])

    def test_the_gate_holds_the_weekly_run_and_neither_job_runs_with_the_cooldown_off(self):
        self.assertEqual(
            " ".join(self.jobs["tool-issues-dry-run"]["if"].split()),
            "github.repository == 'gke-labs/kube-agents' && github.event_name == 'workflow_dispatch' && "
            "inputs.tool_pin_issues == 'dry-run' && !inputs.skip_cooldown",
        )
        self.assertEqual(
            " ".join(self.jobs["tool-issues"]["if"].split()),
            "github.repository == 'gke-labs/kube-agents' && "
            "((github.event_name == 'workflow_dispatch' && inputs.tool_pin_issues == 'write' && !inputs.skip_cooldown) || "
            "(github.event_name != 'workflow_dispatch' && vars.TOOL_PIN_ISSUES == 'on'))",
        )
        # The weekly run has no input, so it always keeps the cooldown: the script of the
        # report gets the flag only from the input of a dispatch.
        (step,) = [step for step in self.jobs["tools"]["steps"] if step.get("id") == "tool-report"]
        self.assertEqual(step["env"], {"SKIP_COOLDOWN": "${{ github.event_name == 'workflow_dispatch' && inputs.skip_cooldown }}"})

    def test_only_the_job_that_writes_has_the_right_to_write_issues(self):
        self.assertEqual(self.document["permissions"], {})
        self.assertEqual(self.jobs["tools"]["permissions"], {"contents": "read"})
        self.assertEqual(self.jobs["tool-issues-dry-run"]["permissions"], {"contents": "read", "issues": "read"})
        self.assertEqual(self.jobs["tool-issues"]["permissions"], {"contents": "read", "issues": "write"})
        # No job of the workflow has another right: no pull request, no content write.
        for name, job in self.jobs.items():
            self.assertLessEqual(set(job["permissions"]), {"contents", "issues"}, name)
            self.assertEqual(job["permissions"]["contents"], "read", name)
        self.assertEqual(
            sorted(name for name, job in self.jobs.items() if job["permissions"].get("issues") == "write"),
            ["tool-issues", "track"],
        )

    def test_the_two_jobs_hold_the_token_and_run_the_issue_script_only(self):
        self.assertEqual(
            [step["run"] for step in self.jobs["tool-issues-dry-run"]["steps"] if "run" in step],
            ["python3 scripts/tool_pin_issues.py --dry-run"],
        )
        self.assertEqual(
            [step["run"] for step in self.jobs["tool-issues"]["steps"] if "run" in step], ["python3 scripts/tool_pin_issues.py"]
        )
        for name in ("tool-issues-dry-run", "tool-issues"):
            job = self.jobs[name]
            (step,) = [step for step in job["steps"] if "run" in step]
            self.assertEqual(
                step["env"],
                {"GITHUB_TOKEN": "${{ secrets.GITHUB_TOKEN }}", issues.DATA_ENV: "${{ needs.tools.outputs.issues }}"},
            )
            self.assertEqual(job["needs"], "tools")
            self.assertEqual(len(job["steps"]), 2, name)
            # No secret of the repository, no App key: the token of the job only.
            self.assertEqual(re.findall(r"secrets\.\w+", json.dumps(job)), ["secrets.GITHUB_TOKEN"], name)
            self.assertNotIn("env", job)
            self.assertLessEqual(job["timeout-minutes"], 60, name)
            self.assertIn("github.repository == 'gke-labs/kube-agents'", job["if"], name)

    def test_the_data_goes_from_the_report_step_to_the_two_jobs(self):
        tools = self.jobs["tools"]
        self.assertEqual(tools["outputs"], {report.ISSUES_OUTPUT: "${{ steps.tool-report.outputs.issues }}"})
        (step,) = [step for step in tools["steps"] if step.get("id") == "tool-report"]
        self.assertIn('--issues-output "$GITHUB_OUTPUT"', step["run"])
        # The job of the report gets no new right and no secret for it.
        self.assertNotIn("secrets.", json.dumps(tools))
        self.assertNotIn("needs", tools)

    def test_the_job_that_writes_checks_out_main_and_the_dry_run_its_own_ref(self):
        # The dry run takes the ref of the dispatch, as the job `tools` of the same run does:
        # that is the way to try the script and the pins of a branch.
        self.assertEqual(self.checkout("tool-issues")["with"], {"ref": "main", "persist-credentials": False})
        self.assertEqual(self.checkout("tool-issues-dry-run")["with"], {"persist-credentials": False})
        self.assertEqual(self.checkout("tools")["with"], {"persist-credentials": False})
        for name in ("tool-issues-dry-run", "tool-issues"):
            self.assertEqual(self.checkout(name)["uses"], self.checkout("tools")["uses"], name)

    def test_exactly_the_jobs_that_need_the_token_get_it_in_one_step_each(self):
        # `report` reads the registries with no token. `tools` gives the token of its job,
        # which can only read contents, to the step that reads the release lists. Each of
        # the four jobs of the issues gives it to its one script step.
        def holders(job):
            return sorted(set(re.findall(r"secrets\.\w+|github\.token", json.dumps(job))))

        self.assertEqual(
            {name: holders(job) for name, job in self.jobs.items()},
            {
                "report": [],
                "tools": ["github.token"],
                "dry-run": ["secrets.GITHUB_TOKEN"],
                "track": ["secrets.GITHUB_TOKEN"],
                "tool-issues-dry-run": ["secrets.GITHUB_TOKEN"],
                "tool-issues": ["secrets.GITHUB_TOKEN"],
            },
        )
        for name, job in self.jobs.items():
            with_token = [step for step in job["steps"] if holders(step)]
            self.assertEqual(len(with_token), 0 if name == "report" else 1, name)
            for step in job["steps"]:
                # The token comes in by the two names above only, and only where a step has it.
                self.assertEqual(bool({"GH_TOKEN", "GITHUB_TOKEN"} & set(step.get("env", {}))), bool(holders(step)), name)
            self.assertNotIn("env", job, name)
        self.assertNotIn("env", self.document)

    def test_a_dispatch_has_a_group_of_its_own_only_with_dry_run_on_and_tool_pin_issues_not_write(self):
        concurrency = self.document["concurrency"]
        self.assertEqual(
            concurrency["group"],
            "${{ github.workflow }}-${{ github.event_name == 'workflow_dispatch' && inputs.dry_run "
            "&& inputs.tool_pin_issues != 'write' && github.run_id || 'write' }}",
        )
        self.assertIs(concurrency["cancel-in-progress"], False)

    def test_no_expression_goes_into_a_shell_line(self):
        for name, job in self.jobs.items():
            for step in job["steps"]:
                self.assertNotIn("${{", step.get("run", ""), name)


if __name__ == "__main__":
    unittest.main()
