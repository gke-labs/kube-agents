#!/usr/bin/env python3
"""Unit tests for the issues of the base image pins whose tag has a new digest.

No test reaches GitHub or a registry: the API is a table in memory, and the data of the
report job is made by `image_pin_report.moves_data` from rows of the test. The checkout is
a small git repository in a temporary folder. The script searches the checkout with git,
and that git runs with no configuration of the host. `RealTreeTest` reads the inventory of
the real tree and starts no git.

No digest of this file is a pin of the tree: the script lists each file that holds the
text of a real pin as a file to change, and `RealTreeTest` holds that this file has no
such digest.

Run: cd scripts && python3 -m unittest test_image_pin_issues
"""

from __future__ import annotations

import contextlib
import datetime
import http.client
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import image_pin_issues as issues  # noqa: E402
import image_pin_report as report  # noqa: E402

REPO_ROOT = _HERE.parent
REPO = "example-org/widget"
NOW = datetime.datetime(2026, 12, 21, 6, 40, tzinfo=datetime.timezone.utc)
DAY = "2026-12-21"
TAG = "1.27.5-alpine"
DIGEST_OLD = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
DIGEST_NEW = "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
DIGEST_THIRD = "sha256:" + "c" * 64
OLD = f"{TAG}@{DIGEST_OLD}"
NEW = f"{TAG}@{DIGEST_NEW}"
THIRD = f"{TAG}@{DIGEST_THIRD}"
STATIC_DIGEST_NEW = "sha256:" + "2" * 64
STATIC_OLD = "nonroot@sha256:" + "1" * 64
STATIC_NEW = f"nonroot@{STATIC_DIGEST_NEW}"
DIGEST_OTHER = "sha256:" + "e" * 64
GATEWAY = "a2a/Dockerfile.gateway"
DOCKER = "deploy/docker/Dockerfile"
DOCS = "docs/images.md"
# golang and distroless-static can move. envoy has a release tag, nats-hop states a hold and
# litellm is no base image: `image_pin_report.can_move` says no for each of the three.
INVENTORY_TEXT = (
    json.dumps(
        {
            "images": [
                {"name": "golang", "origin": "build-time", "repository": "docker.io/library/golang", "tag": OLD},
                {"name": "distroless-static", "origin": "build-time", "repository": "gcr.io/distroless/static", "tag": STATIC_OLD},
                {"name": "envoy", "origin": "build-time", "repository": "docker.io/envoyproxy/envoy", "tag": f"v1.39.6@{DIGEST_OTHER}"},
                {
                    "name": "nats-hop",
                    "origin": "build-time",
                    "repository": "docker.io/library/nats",
                    "tag": f"2.12-alpine@{DIGEST_OTHER}",
                    "lineHeld": "a bus upgrade steps through this version",
                },
                {"name": "litellm", "origin": "third-party", "repository": "ghcr.io/berriai/litellm", "tag": f"v1.80.1@{DIGEST_OTHER}"},
            ]
        },
        indent=2,
    )
    + "\n"
)
FILES = {
    "images.json": INVENTORY_TEXT,
    GATEWAY: f"ARG GOLANG_VERSION={OLD}\nFROM golang:${{GOLANG_VERSION}} AS build\nFROM gcr.io/distroless/static:{STATIC_OLD}\n",
    DOCKER: f"ARG GOLANG_VERSION={OLD}\nFROM golang:${{GOLANG_VERSION}} AS build\n",
    DOCS: f"| golang | `{OLD}` |\n| distroless-static | `{STATIC_OLD}` |\n",
    "README.md": "A file with no pin.\n",
}
# The whole text of the issue of golang, written out here and not made from the texts of the
# script. `{commit}` is the commit of the checkout of the test.
GOLANG_BODY = """<!-- image-pin-issue name=golang pin=1.27.5-alpine@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb -->
Move the `golang` pin of `images.json` to the new digest of its tag `1.27.5-alpine`. The tag stays.

## The change

Each file of the list holds the old pin as one whole text. Replace it with the new pin.

- The old pin: `1.27.5-alpine@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa`
- The new pin: `1.27.5-alpine@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb`

The 4 files that hold the old pin on `main` at `{commit}`:

- `a2a/Dockerfile.gateway`
- `deploy/docker/Dockerfile`
- `docs/images.md`
- `images.json`

Then run these two commands:

```
make docs-generate
make images-check
```

Where the values come from: `crane digest docker.io/library/golang:1.27.5-alpine` gave the new digest on 2026-12-21. The build mirror gave the manifest of that digest in the same run.

## Done when

- [ ] A pull request puts the new pin into each listed file. No file of the tree holds the old pin, and no other line changes.
- [ ] `make images-check` and `make docs-check` pass.
"""
GOLANG_TITLE = "build(images): move the pin of golang to the new digest of 1.27.5-alpine"
# git with an identity for the commit of the test and with no configuration of the host.
GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def git_environ():
    """The environment of each git on the temporary repository: the PATH, and no GIT_DIR
    of the host (a hook, a rebase step), which would send the command to the host's
    repository."""
    return {"PATH": os.environ.get("PATH", os.defpath), **GIT_ENV}


def http_error(code):
    return urllib.error.HTTPError("https://api.example", code, "error", {}, io.BytesIO(b"{}"))


def git_answer(code, stdout="", stderr="", when=lambda argv: True):
    """A runner whose git gives this answer for each command that `when` picks, and is the
    real git for each other command. `stdout` is a text, or a function that makes the text
    from the command."""

    def run(argv, **kwargs):
        if when(argv):
            text = stdout(argv) if callable(stdout) else stdout
            return subprocess.CompletedProcess(argv, code, stdout=text, stderr=stderr)
        return subprocess.run(argv, **kwargs)

    return run


def is_search(argv):
    return "grep" in argv


def found(commit, *paths, match=None):
    """The answer of a search that finds its text one time in each file of `paths`, in the
    form of `git grep -o -z` on `commit`. With `match`, each line holds that text in place
    of the text of the search."""

    def stdout(argv):
        text = match if match is not None else argv[argv.index("-e") + 1]
        return "".join(f"{commit}:{path}\0{text}\n" for path in paths)

    return stdout


class Mirror:
    """Stands in for the registry reads of the report: the one read of the build mirror."""

    def __init__(self, served):
        self.served = served

    def read_manifest(self, _reference):
        if not self.served:
            raise RuntimeError("MANIFEST_UNKNOWN")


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
    """The issues of one repository in memory. `calls` holds each request and `pages` each
    page of the issue list that a run read; `fail` holds the errors that a request gets
    before it is done, by (method, path); `fail_read` holds the errors that
    `response.read()` raises after the request is done; `on_read` holds the fields that an
    issue gets right before a read by its number."""

    def __init__(self):
        self.issues, self.calls, self.pages, self.fail, self.fail_read = [], [], [], {}, {}
        self.comments, self.labels, self.on_read = {}, [], {}
        # With a value, the answer of each page of the issue list in place of the issues.
        self.list_answer = None

    def add(self, number, name="golang", pin=NEW, old=OLD, state="open", body=None, labels=(issues.LABEL,), assignees=(), pull=False):
        if body is None:
            body = issues.MARKER.format(name=name, pin=pin) + "\n" + issues.OLD_PIN_LINE.format(pin=old) + "\n"
        issue = {
            "number": number,
            "state": state,
            "body": body,
            "labels": [{"name": label} for label in labels],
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
            size, page = int(query["per_page"][0]), int(query["page"][0])
            self.pages.append(page)
            if self.list_answer is not None:
                return Answer(self.list_answer)
            found = [i for i in self.issues if issues.LABEL in [label["name"] for label in i["labels"]]]
            # The pages of the API: `per_page` issues each, the newest first.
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
    """A checkout with an inventory and three files that hold its pins, and the API in memory."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.git("init", "-q", "-b", "main")
        self.write(FILES)
        self.github = FakeGitHub()
        self.waits = []

    def git(self, *args):
        result = subprocess.run(["git", *args], cwd=self.root, env=git_environ(), check=True, capture_output=True, text=True)
        return result.stdout

    def save(self):
        """One commit with each change of the checkout: the script searches the commit."""
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "a change")
        self.commit = self.git("rev-parse", "HEAD").strip()

    def write(self, files):
        """Files of the checkout by their path, in one commit."""
        for path, text in files.items():
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_text(text, encoding="utf-8")
        self.save()

    def move_pin(self, old, new, keep=()):
        """Put `new` in place of `old` in each file of the checkout but the files of `keep`,
        as a merge on main does."""
        for path in self.git("grep", "-l", "-F", "-e", old).splitlines():
            if path not in keep:
                file = self.root / path
                file.write_text(file.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
        self.save()

    def data(self, moved=None, failed=(), served=True, now=NOW):
        """The data as the report makes it. `moved` gives the new digest of the tag of a
        pin by its name; the report did not compare the digest of a pin of `failed`; with
        `served` false the build mirror gives no manifest."""
        moved, pins, rows = moved or {}, report.load_pins(self.root), []
        for pin in pins:
            digest = None if pin["name"] in failed else moved.get(pin["name"], pin["digest"])
            rows.append({"digest_moved": None if digest is None else digest != pin["digest"], "tag_digest": digest})
        return json.dumps(report.moves_data(pins, rows, Mirror(served), now))

    def golang(self, **kwargs):
        """The data with the move of golang from OLD to NEW."""
        return self.data({"golang": DIGEST_NEW}, **kwargs)

    def run_issues(self, data, *argv, ref="refs/heads/main", token="t", env=None, run=None):
        environ = {**git_environ(), "GITHUB_REF": ref, "GITHUB_REPOSITORY": REPO, issues.DATA_ENV: data, **(env or {})}
        if token:
            environ["GITHUB_TOKEN"] = token
        seam = {} if run is None else {"run": run}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, environ, clear=True), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            # The shared client waits between two attempts; a test gets the wait time and does not wait.
            code = issues.main(
                ["--root", str(self.root), *argv], opener=self.github.opener, now=NOW, sleep=self.waits.append, **seam
            )
        return code, out.getvalue(), err.getvalue()


class RowTest(IssuesCase):
    """Each row of the table of the script."""

    def test_row_7_a_move_and_no_issue_opens_one_issue_with_the_label_and_no_assignee(self):
        code, out, _ = self.run_issues(self.golang())
        self.assertEqual(code, 0)
        self.assertEqual(self.github.writes(), [("POST", "/labels"), ("POST", "/issues")])
        # The whole request: a title, a text and the one label. No assignee and no other label.
        body = GOLANG_BODY.format(commit=self.commit[:9])
        self.assertEqual(self.github.calls[-1][2], {"title": GOLANG_TITLE, "body": body, "labels": ["ci:image-pin"]})
        self.assertEqual(self.github.labels, ["ci:image-pin"])
        self.assertIn("open     an issue for golang", out)
        self.assertIn("Done.", out)

    def test_the_text_names_no_issue_and_no_line_number_and_ends_with_the_two_boxes(self):
        self.run_issues(self.data({"golang": DIGEST_NEW, "distroless-static": STATIC_DIGEST_NEW}))
        self.assertEqual(len(self.github.issues), 2)
        for issue in self.github.issues:
            body = issue["body"]
            self.assertNotRegex(body, r"#\d")
            self.assertNotRegex(body, r"\blines? \d")
            self.assertEqual(body.count("- [ ] "), 2)
            self.assertEqual(body.splitlines()[-1], "- [ ] `make images-check` and `make docs-check` pass.")

    def test_the_text_of_a_pin_of_a_repository_with_no_mirror_says_nothing_of_the_mirror(self):
        # The report makes no read of the mirror for this repository, so a mirror that serves nothing does not hold the issue.
        code, _, _ = self.run_issues(self.data({"distroless-static": STATIC_DIGEST_NEW}, served=False))
        self.assertEqual(code, 0)
        (issue,) = self.github.issues
        self.assertEqual(issue["title"], "build(images): move the pin of distroless-static to the new digest of nonroot")
        self.assertEqual(issues.marker_change(issue["body"]), ("distroless-static", STATIC_NEW))
        self.assertIn(f"\nThe 3 files that hold the old pin on `main` at `{self.commit[:9]}`:\n\n- `{GATEWAY}`\n- `{DOCS}`\n- `images.json`\n\n", issue["body"])
        self.assertIn(f"\nWhere the values come from: `crane digest gcr.io/distroless/static:nonroot` gave the new digest on {DAY}.\n\n", issue["body"])
        self.assertNotIn("mirror", issue["body"])

    def test_the_text_for_one_file_names_one_file(self):
        move = json.loads(self.golang())["moves"][0]
        _, body = issues.issue_text(move, ["images.json"], self.commit, DAY)
        self.assertIn(f"\nThe one file that holds the old pin on `main` at `{self.commit[:9]}`:\n\n- `images.json`\n\nThen run", body)

    def test_each_move_gets_one_issue_of_its_own(self):
        code, _, _ = self.run_issues(self.data({"golang": DIGEST_NEW, "distroless-static": STATIC_DIGEST_NEW}))
        self.assertEqual(code, 0)
        # The label is made one time, and the issues come in the order of the inventory.
        self.assertEqual(self.github.writes(), [("POST", "/labels"), ("POST", "/issues"), ("POST", "/issues")])
        self.assertEqual(
            [issues.marker_change(issue["body"]) for issue in self.github.issues],
            [("golang", NEW), ("distroless-static", STATIC_NEW)],
        )
        # The same data again: each issue holds the move of the run, and nothing is written.
        self.github.calls.clear()
        code, _, _ = self.run_issues(self.data({"golang": DIGEST_NEW, "distroless-static": STATIC_DIGEST_NEW}))
        self.assertEqual((code, self.github.writes()), (0, []))

    def test_row_7_a_new_digest_that_the_build_mirror_does_not_serve_gets_no_issue_in_that_run(self):
        code, out, _ = self.run_issues(self.golang(served=False))
        self.assertEqual((code, self.github.writes()), (0, []))
        self.assertIn(
            "nothing  golang: the build mirror gave no manifest of the new digest in the run of the report; "
            "this run opens no issue for it",
            out,
        )
        # A later run, in which the mirror serves the digest, opens the issue.
        code, _, _ = self.run_issues(self.golang())
        self.assertEqual((code, self.github.writes()), (0, [("POST", "/labels"), ("POST", "/issues")]))

    def test_row_7_a_move_with_a_workflow_file_in_its_list_gets_no_issue(self):
        self.write({".github/workflows/build.yml": f"image: golang:{OLD}\n"})
        code, out, _ = self.run_issues(self.golang())
        self.assertEqual((code, self.github.writes()), (0, []))
        self.assertIn(
            "nothing  golang: a file with the old pin is below `.github/workflows/` (.github/workflows/build.yml); "
            "the move is for a person",
            out,
        )
        # A path that only starts with the same letters is not below the workflow folder.
        self.git("mv", ".github/workflows/build.yml", ".github/workflows-notes.yml")
        self.save()
        code, _, _ = self.run_issues(self.golang())
        self.assertEqual((code, self.github.writes()), (0, [("POST", "/labels"), ("POST", "/issues")]))
        self.assertIn("\n- `.github/workflows-notes.yml`\n", self.github.issues[0]["body"])

    def test_row_7_a_move_with_a_copy_of_the_old_digest_in_another_form_gets_no_issue(self):
        # The replace of the whole pin text does not reach a copy by digest alone: in a file of its
        # own, or in a file that also holds the whole pin.
        for path, text in (
            ("deploy/other/Dockerfile", f"FROM golang@{DIGEST_OLD}\n"),
            (DOCKER, f"{FILES[DOCKER]}FROM golang@{DIGEST_OLD} AS second\n"),
            (DOCS, f"{FILES[DOCS]}| golang, by digest | `{DIGEST_OLD}` |\n"),
        ):
            self.write({**FILES, path: text})
            code, out, _ = self.run_issues(self.golang())
            self.assertEqual((code, self.github.writes()), (0, []), path)
            self.assertIn(f"nothing  golang: a file holds the old digest outside the whole old pin ({path}); the move is for a person", out)
            (self.root / path).unlink()
        # A file that holds the whole pin two times has no copy in another form.
        self.write({**FILES, DOCKER: FILES[DOCKER] * 2})
        code, _, _ = self.run_issues(self.golang())
        self.assertEqual((code, self.github.writes()), (0, [("POST", "/labels"), ("POST", "/issues")]))

    def test_row_1_an_open_issue_whose_pin_is_in_each_file_closes_as_completed_with_a_comment_first(self):
        self.run_issues(self.golang())
        (issue,) = self.github.issues
        number = issue["number"]
        self.github.calls.clear()
        # A merge put the new pin into each file of the issue. The report finds no move.
        self.move_pin(OLD, NEW)
        code, out, _ = self.run_issues(self.data())
        self.assertEqual(code, 0)
        self.assertEqual(self.github.writes(), [("POST", f"/issues/{number}/comments"), ("PATCH", f"/issues/{number}")])
        self.assertEqual((issue["state"], issue["state_reason"]), ("closed", "completed"))
        self.assertEqual(
            self.github.comments[number],
            [f"The `golang` pin of `images.json` on `main` is `{NEW}`, and no file of the tree holds the old pin of "
             "this issue. The workflow closes this issue as completed."],
        )
        self.assertIn(f"close    #{number} as completed (golang: no file holds its old digest on main)", out)
        # No tag has a new digest, so row 1 alone closes, and the run opens nothing.
        self.assertEqual(len(self.github.issues), 1)
        self.assertNotIn("open     an issue", out)

    def test_row_2_an_issue_whose_pin_is_in_the_inventory_stays_while_a_file_holds_its_old_pin(self):
        # `make images-check` does not compare each copy: a merge can leave one behind.
        self.move_pin(OLD, NEW, keep=(DOCKER,))
        kept = f"keep     #7 (golang: images.json holds its pin, and these files still hold its old digest: {DOCKER}; nothing for golang)"
        # Also with an assignee, and also when the tag has another new digest in this run.
        for fields, data in (({}, self.data()), ({"assignees": ("octo-robot",)}, self.data()), ({}, self.data({"golang": DIGEST_THIRD}))):
            self.github = FakeGitHub()
            issue = self.github.add(7, **fields)
            code, out, _ = self.run_issues(data)
            self.assertEqual((code, self.github.writes()), (0, []), fields)
            self.assertIn(kept, out)
            self.assertEqual(issue["state"], "open")
            self.assertNotIn("open     an issue", out)
        # The last file moves: the next run closes the issue.
        self.move_pin(OLD, NEW)
        code, _, _ = self.run_issues(self.data())
        self.assertEqual((code, self.github.writes()), (0, [("POST", "/issues/7/comments"), ("PATCH", "/issues/7")]))

    def test_row_2_an_issue_whose_text_names_no_old_pin_stays(self):
        # A person changed the text. The run cannot say that the bump is complete.
        self.github.add(7, body=issues.MARKER.format(name="golang", pin=NEW) + "\na text\n")
        self.move_pin(OLD, NEW)
        code, out, _ = self.run_issues(self.data())
        self.assertEqual((code, self.github.writes()), (0, []))
        self.assertIn("keep     #7 (golang: images.json holds its pin, and its text names no old pin that the run can search; nothing for golang)", out)

    def test_row_2_a_copy_of_the_old_digest_in_another_form_keeps_the_issue_open(self):
        # The search of rows 1 and 2 is for the digest, so it also finds a copy that is not the whole pin.
        self.github.add(7)
        self.write({"deploy/other/Dockerfile": f"FROM golang@{DIGEST_OLD}\n"})
        self.move_pin(OLD, NEW)
        code, out, _ = self.run_issues(self.data())
        self.assertEqual((code, self.github.writes()), (0, []))
        self.assertIn("and these files still hold its old digest: deploy/other/Dockerfile; nothing for golang)", out)

    def test_row_1_then_row_7_another_new_digest_gets_its_issue_in_the_same_run(self):
        old = self.github.add(7)
        self.move_pin(OLD, NEW)
        code, out, _ = self.run_issues(self.data({"golang": DIGEST_THIRD}))
        self.assertEqual(code, 0)
        self.assertEqual(
            self.github.writes(),
            [("POST", "/issues/7/comments"), ("PATCH", "/issues/7"), ("POST", "/labels"), ("POST", "/issues")],
        )
        self.assertEqual((old["state"], old["state_reason"]), ("closed", "completed"))
        self.assertEqual(issues.marker_change(self.github.issues[-1]["body"]), ("golang", THIRD))
        self.assertIn(f"\n- The old pin: `{NEW}`\n", self.github.issues[-1]["body"])
        self.assertEqual(issues.old_digest(self.github.issues[-1]["body"]), DIGEST_NEW)
        self.assertIn("close    #7 as completed (golang: no file holds its old digest on main)", out)
        self.assertIn("open     an issue for golang", out)
        # The same data again: the new issue holds the move of the run, and nothing is written.
        self.github.calls.clear()
        code, _, _ = self.run_issues(self.data({"golang": DIGEST_THIRD}))
        self.assertEqual((code, self.github.writes()), (0, []))

    def test_row_1_then_row_6_a_closed_issue_with_the_move_of_this_run_opens_none(self):
        self.github.add(5, pin=THIRD, old=NEW, state="closed")
        self.github.add(7)
        self.move_pin(OLD, NEW)
        code, out, _ = self.run_issues(self.data({"golang": DIGEST_THIRD}))
        self.assertEqual((code, self.github.writes()), (0, [("POST", "/issues/7/comments"), ("PATCH", "/issues/7")]))
        self.assertIn("nothing  golang: #5 is closed and holds this move", out)

    def test_row_1_closes_the_issue_of_a_pin_that_the_report_did_not_compare_and_opens_none(self):
        self.github.add(7)
        self.move_pin(OLD, NEW)
        code, _, _ = self.run_issues(self.data(failed=("golang",)))
        self.assertEqual((code, self.github.writes()), (0, [("POST", "/issues/7/comments"), ("PATCH", "/issues/7")]))

    def test_row_1_is_first_an_issue_that_is_done_closes_also_with_an_assignee_or_the_label_needs_human(self):
        # Row 1 goes before row 3 on purpose: no file holds the old pin, so the issue is done.
        self.move_pin(OLD, NEW)
        for fields in ({"assignees": ("octo-robot",)}, {"labels": (issues.LABEL, "needs-human")}):
            self.github = FakeGitHub()
            issue = self.github.add(7, **fields)
            code, _, _ = self.run_issues(self.data())
            self.assertEqual(code, 0, fields)
            self.assertEqual(self.github.writes(), [("POST", "/issues/7/comments"), ("PATCH", "/issues/7")], fields)
            self.assertEqual((issue["state"], issue["state_reason"]), ("closed", "completed"), fields)
            # The close changes the state only: the assignee and the labels stay.
            self.assertEqual(issue["assignees"], [{"login": login} for login in fields.get("assignees", ())])
            self.assertEqual([label["name"] for label in issue["labels"]], list(fields.get("labels", (issues.LABEL,))))

    def test_row_3_an_open_issue_with_an_assignee_or_the_label_needs_human_gets_nothing(self):
        # The issue holds another change than the run finds in the first two cases: with no claim,
        # row 5 closes it there. In the third case the report did not compare the digest of the pin.
        for fields in ({"assignees": ("octo-robot",)}, {"labels": (issues.LABEL, "needs-human")}):
            for data in (self.data({"golang": DIGEST_THIRD}), self.data(), self.data(failed=("golang",))):
                self.github = FakeGitHub()
                issue = self.github.add(7, **fields)
                code, out, _ = self.run_issues(data)
                self.assertEqual((code, self.github.writes()), (0, []), fields)
                self.assertEqual(issue["state"], "open")
                self.assertIn("keep     #7 (golang: it has an assignee or the label needs-human; nothing for golang)", out)

    def test_row_3_the_summary_lists_the_issue(self):
        self.github.add(7, assignees=("octo-robot",))
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            self.run_issues(self.data({"golang": DIGEST_THIRD}), env={issues.SUMMARY_ENV: str(summary)})
            text = summary.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("## Image pin issues\n\n- keep     #7 (golang: it has an assignee"), text)
        self.assertIn("\n- nothing  distroless-static: its tag has no new digest, and no issue is open\n", text)
        self.assertNotIn("Dry run", text)

    def test_a_pin_that_the_report_did_not_compare_keeps_its_issue_and_opens_none(self):
        # Rows 1 to 3 only: the report cannot say what the change of the pin is.
        issue = self.github.add(7)
        code, out, _ = self.run_issues(self.data(failed=("golang",)))
        self.assertEqual((code, self.github.writes()), (0, []))
        self.assertEqual(issue["state"], "open")
        self.assertIn("nothing  golang: the report did not compare its digest in this run", out)
        self.github = FakeGitHub()
        code, _, _ = self.run_issues(self.data(failed=("golang",)))
        self.assertEqual((code, self.github.writes()), (0, []))

    def test_row_4_an_open_issue_with_the_move_of_this_run_gets_nothing(self):
        self.github.add(7)
        code, out, _ = self.run_issues(self.golang())
        self.assertEqual((code, self.github.writes()), (0, []))
        self.assertIn("keep     #7 (golang: it holds the move of this run)", out)

    def test_row_5_another_new_digest_closes_the_open_issue_as_not_planned_and_opens_the_new_one(self):
        old = self.github.add(7)
        code, out, _ = self.run_issues(self.data({"golang": DIGEST_THIRD}))
        self.assertEqual(code, 0)
        self.assertEqual(
            self.github.writes(),
            [("POST", "/issues/7/comments"), ("PATCH", "/issues/7"), ("POST", "/labels"), ("POST", "/issues")],
        )
        self.assertEqual((old["state"], old["state_reason"]), ("closed", "not_planned"))
        self.assertEqual(
            self.github.comments[7],
            [f"This issue holds the move of `golang` to `{NEW}`. The report of {DAY} finds a move to `{THIRD}`, and "
             f"the `golang` pin of `images.json` on `main` is `{OLD}`. The workflow closes this issue as not planned."],
        )
        self.assertIn(f"close    #7 as not planned (golang: the report finds a move to `{THIRD}`)", out)
        self.assertEqual(issues.marker_change(self.github.issues[-1]["body"]), ("golang", THIRD))

    def test_row_5_no_new_digest_closes_the_open_issue_and_opens_none(self):
        old = self.github.add(7)
        code, out, _ = self.run_issues(self.data())
        self.assertEqual((code, self.github.writes()), (0, [("POST", "/issues/7/comments"), ("PATCH", "/issues/7")]))
        self.assertEqual((old["state"], old["state_reason"]), ("closed", "not_planned"))
        self.assertIn(f"The report of {DAY} finds no new digest of the tag, and", self.github.comments[7][0])
        self.assertIn("close    #7 as not planned (golang: the report finds no new digest of the tag)", out)

    def test_row_5_then_row_7_a_new_digest_that_the_mirror_does_not_serve_closes_the_issue_and_opens_none(self):
        self.github.add(7)
        code, out, _ = self.run_issues(self.data({"golang": DIGEST_THIRD}, served=False))
        self.assertEqual((code, self.github.writes()), (0, [("POST", "/issues/7/comments"), ("PATCH", "/issues/7")]))
        self.assertIn("nothing  golang: the build mirror gave no manifest of the new digest", out)

    def test_row_5_an_issue_that_got_a_claim_after_the_list_gets_nothing(self):
        for fields in ({"assignees": [{"login": "octo-robot"}]}, {"labels": [{"name": issues.LABEL}, {"name": "needs-human"}]}):
            self.github = FakeGitHub()
            issue = self.github.add(7)
            self.github.on_read[7] = fields
            code, out, _ = self.run_issues(self.data({"golang": DIGEST_THIRD}))
            self.assertEqual((code, self.github.writes()), (0, []), fields)
            self.assertEqual(issue["state"], "open")
            self.assertIn("keep     #7 (golang: it has an assignee or the label needs-human now; nothing for golang)", out)

    def test_row_5_an_issue_that_a_person_closed_after_the_list_keeps_its_state(self):
        issue = self.github.add(7)
        self.github.on_read[7] = {"state": "closed", "state_reason": "completed"}
        code, _, _ = self.run_issues(self.data({"golang": DIGEST_THIRD}))
        self.assertEqual((code, self.github.writes()), (0, [("POST", "/labels"), ("POST", "/issues")]))
        self.assertEqual((issue["state"], issue["state_reason"]), ("closed", "completed"))
        self.assertEqual(self.github.comments, {})
        # With no move, the pin still has its line in the summary.
        self.github = FakeGitHub()
        self.github.add(7)
        self.github.on_read[7] = {"state": "closed", "state_reason": "completed"}
        code, out, _ = self.run_issues(self.data())
        self.assertEqual((code, self.github.writes()), (0, []))
        self.assertIn("nothing  #7 (golang: it was closed after the run read the list)", out)

    def test_row_6_a_closed_issue_with_the_move_of_this_run_gets_nothing_and_opens_none(self):
        issue = self.github.add(5, state="closed")
        code, out, _ = self.run_issues(self.golang())
        self.assertEqual((code, self.github.writes()), (0, []))
        self.assertEqual(issue["state"], "closed")
        self.assertIn("nothing  golang: #5 is closed and holds this move", out)

    def test_a_closed_issue_with_another_change_does_not_hold_the_new_issue(self):
        self.github.add(5, pin=THIRD, state="closed")
        code, _, _ = self.run_issues(self.golang())
        self.assertEqual((code, self.github.writes()), (0, [("POST", "/labels"), ("POST", "/issues")]))

    def test_two_open_issues_of_one_pin_with_other_changes_both_close_and_one_issue_opens(self):
        # A person can make this state, and so can two runs with an issue list that is behind a
        # write. Each issue gets its own read, comment and close.
        first, second = self.github.add(7, pin=f"{TAG}@sha256:{'7' * 64}"), self.github.add(9, pin=f"{TAG}@sha256:{'9' * 64}")
        code, _, _ = self.run_issues(self.golang())
        self.assertEqual(code, 0)
        self.assertEqual(
            self.github.writes(),
            [("POST", "/issues/7/comments"), ("PATCH", "/issues/7"), ("POST", "/issues/9/comments"),
             ("PATCH", "/issues/9"), ("POST", "/labels"), ("POST", "/issues")],
        )
        self.assertEqual([each["state_reason"] for each in (first, second)], ["not_planned", "not_planned"])
        self.assertEqual([issues.marker_change(issue["body"]) for issue in self.github.issues[2:]], [("golang", NEW)])

    def test_two_open_issues_of_one_pin_one_with_the_move_of_this_run_get_nothing(self):
        # Row 4 fits the pin: the issue of the move stays, and the run opens no second one.
        self.github.add(7, pin=THIRD)
        self.github.add(9)
        code, out, _ = self.run_issues(self.golang())
        self.assertEqual((code, self.github.writes()), (0, []))
        self.assertIn("keep     #9 (golang: it holds the move of this run)", out)

    def test_two_open_issues_of_one_pin_one_with_an_assignee_get_nothing(self):
        # Row 3 ends the pin: the issue with no claim stays too, and the run opens none.
        other = self.github.add(7, pin=f"{TAG}@sha256:{'7' * 64}")
        self.github.add(9, pin=THIRD, assignees=("octo-robot",))
        code, out, _ = self.run_issues(self.golang())
        self.assertEqual((code, self.github.calls[1:]), (0, []))
        self.assertEqual(other["state"], "open")
        self.assertIn("keep     #9 (golang: it has an assignee or the label needs-human; nothing for golang)", out)

    def test_an_issue_with_no_marker_of_a_pin_that_can_move_and_a_pull_request_are_not_touched(self):
        by_hand = self.github.add(3, body="A text by hand.")
        # envoy has a release tag: its pin cannot move, so the script reads no issue for it.
        other = self.github.add(4, name="envoy", pin=f"v1.39.6@{DIGEST_THIRD}")
        # The marker is not on the first line.
        late = self.github.add(5, body="A line.\n" + issues.MARKER.format(name="golang", pin=NEW) + "\n")
        pull = self.github.add(6, pull=True)
        closed = self.github.add(8, name="envoy", pin=f"v1.39.6@{DIGEST_THIRD}", state="closed")
        before = [dict(issue) for issue in (by_hand, other, late, pull, closed)]
        code, out, _ = self.run_issues(self.golang())
        self.assertEqual((code, self.github.writes()), (0, [("POST", "/labels"), ("POST", "/issues")]))
        self.assertEqual([by_hand, other, late, pull, closed], before)
        for number in (3, 5):
            self.assertIn(f"note     #{number} has the label ci:image-pin and no marker of this script; not read", out)
        # An open issue of an entry that left the scope stays claimable: the summary gives it to a person.
        self.assertIn(
            "note     #4 is open with the marker of envoy, which is no entry whose pin can move now; not read: a person closes it",
            out,
        )
        self.assertNotIn("#6", out)
        self.assertNotIn("#8", out)

    def test_the_marker_of_an_issue_that_a_client_saved_with_other_line_ends_is_read(self):
        self.github.add(7, body=issues.MARKER.format(name="golang", pin=NEW) + "\r\n" + issues.OLD_PIN_LINE.format(pin=OLD) + "\r\n")
        self.move_pin(OLD, NEW)
        code, _, _ = self.run_issues(self.data())
        self.assertEqual((code, self.github.writes()), (0, [("POST", "/issues/7/comments"), ("PATCH", "/issues/7")]))

    def test_the_script_reads_each_page_of_the_issue_list(self):
        # The issue of the move is the oldest one, so it is on the second page of the list.
        self.github.add(1)
        for number in range(2, 102):
            self.github.add(number, body="A text by hand.")
        code, _, _ = self.run_issues(self.golang())
        self.assertEqual((code, self.github.writes()), (0, []))
        self.assertEqual(self.github.pages, [1, 2])

    def test_no_request_sets_an_assignee_or_changes_a_text_or_a_label_of_an_issue(self):
        self.github.add(7)
        self.github.add(8, name="distroless-static", pin=STATIC_NEW, old=STATIC_OLD)
        self.move_pin(STATIC_OLD, STATIC_NEW)
        code, _, _ = self.run_issues(self.data({"golang": DIGEST_THIRD}))
        self.assertEqual(code, 0)
        self.assertEqual(len(self.github.writes()), 6)
        for method, path, payload in self.github.calls:
            if method == "PATCH":
                self.assertLessEqual(set(payload), {"state", "state_reason"}, path)
            elif method == "POST" and path.endswith("/issues"):
                self.assertEqual((set(payload), payload["labels"]), ({"title", "body", "labels"}, [issues.LABEL]))
            elif method == "POST" and path.endswith("/comments"):
                self.assertEqual(set(payload), {"body"})


class GuardTest(IssuesCase):
    """Each guard writes nothing."""

    def assert_nothing_written(self, data, reason, name=None, **kwargs):
        """`reason` is a part of the refusal text that only the guard of the case prints.
        So the case fails when that guard is gone, also if a later check refuses the data."""
        self.assertTrue(reason, name)
        code, _, err = self.run_issues(data, **kwargs)
        self.assertEqual(code, 1, name)
        self.assertIn("the run stopped, nothing written: ", err, name)
        self.assertIn(reason, err, name)
        # One line, with no workflow command in it.
        self.assertEqual((len(err.splitlines()), "::error::" in err), (1, False), name)
        self.assertEqual(self.github.calls, [], name)
        return err

    def test_a_dry_run_prints_each_action_and_each_text_and_sends_only_reads(self):
        self.github.add(7)
        self.github.add(8, name="distroless-static", pin=STATIC_NEW, old=STATIC_OLD)
        self.move_pin(STATIC_OLD, STATIC_NEW)
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            code, out, _ = self.run_issues(
                self.data({"golang": DIGEST_THIRD}), "--dry-run", ref="refs/heads/a-branch", env={issues.SUMMARY_ENV: str(summary)}
            )
            self.assertTrue(summary.read_text(encoding="utf-8").endswith("\n\nDry run: nothing written.\n"))
        self.assertEqual(code, 0)
        self.assertEqual({method for method, _, _ in self.github.calls}, {"GET"})
        self.assertIn("close    #8 as completed (distroless-static: no file holds its old digest on main)", out)
        self.assertIn(f"The comment on #8:\nThe `distroless-static` pin of `images.json` on `main` is `{STATIC_NEW}`", out)
        self.assertIn(f"close    #7 as not planned (golang: the report finds a move to `{THIRD}`)", out)
        self.assertIn(f"The comment on #7:\nThis issue holds the move of `golang` to `{NEW}`.", out)
        self.assertIn("open     an issue for golang", out)
        self.assertIn(f"The title: {GOLANG_TITLE}\nThe text:\n<!-- image-pin-issue name=golang pin={THIRD} -->\n", out)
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
            code, _, err = self.run_issues(self.golang(), ref=ref)
            self.assertEqual(code, 1, ref)
            self.assertIn("a run that writes needs the ref refs/heads/main", err)
        self.assertEqual(self.github.calls, [])

    def test_no_token_or_no_data_fails_before_a_request(self):
        code, _, err = self.run_issues(self.golang(), token=None)
        self.assertEqual(code, 1)
        self.assertIn("GITHUB_TOKEN or GH_TOKEN is not set", err)
        code, _, err = self.run_issues("")
        self.assertEqual(code, 1)
        self.assertIn("IMAGE_PIN_ISSUES_DATA is not set", err)
        self.assertEqual(self.github.calls, [])

    def test_a_report_of_another_tree_writes_nothing(self):
        # The report job read this tree; then a pin moved (or the job that writes has the
        # tip of main and the report had an old commit). The pin is one that cannot move.
        data = self.golang()
        self.move_pin(f"v1.80.1@{DIGEST_OTHER}", f"v1.80.2@{DIGEST_OTHER}")
        self.assert_nothing_written(data, "the pins of this checkout are not the pins that the report read")

    def test_data_of_an_earlier_report_writes_nothing(self):
        # A second attempt of only the job that writes gets the output of the report job of the first
        # attempt. With no pin moved, the sum agrees; the time of the report is what tells.
        hours, minutes = datetime.timedelta(hours=1), datetime.timedelta(minutes=1)
        for delta in (-(issues.DATA_MAX_AGE_HOURS * hours + minutes), -3 * 24 * hours,
                      (issues.DATA_CLOCK_SKEW_MINUTES + 1) * minutes):
            self.assert_nothing_written(self.golang(now=NOW + delta), "with the data of an earlier report. Start a new run", delta)
        # The report of a run that is in time, also with a clock that is a little ahead: accepted.
        for delta in (-(issues.DATA_MAX_AGE_HOURS * hours - minutes), -minutes, 2 * minutes):
            self.github = FakeGitHub()
            code, _, _ = self.run_issues(self.golang(now=NOW + delta))
            self.assertEqual((code, len(self.github.issues)), (0, 1), delta)

    def test_data_of_another_form_writes_nothing(self):
        # Each case changes one thing, and each other field of the data agrees with it. So the
        # guard that the case names is the only check that refuses the data.
        good = json.loads(self.golang())
        (record,) = good["moves"]
        static = json.loads(self.data({"distroless-static": STATIC_DIGEST_NEW}))

        def top(**fields):
            return json.dumps({**good, **fields})

        def changed(**fields):
            return json.dumps({**good, "moves": [{**record, **fields}]})

        keys = "the data does not have the keys made_at, pins_sha256, not_checked, moves"
        move_keys = "a move of the data does not have the keys name, repository, tag, old, new, mirror"
        no_time = "made_at is not the time of a report"
        no_names = "not_checked is not a list of entries whose pin can move"
        no_entry = "a move of the data is no entry whose pin can move"
        no_new = "golang: the new pin of the data is not the tag of the pin with another digest"
        no_word = "golang: the word of the data on the build mirror is none of the three words"
        twice = "golang: the entry is in the data two times, or it is also not checked"
        cases = {
            "no JSON": ("{", "the data is not JSON"),
            "a list": ("[]", keys),
            "a key less": (json.dumps({key: value for key, value in good.items() if key != "not_checked"}), keys),
            "a key more": (top(skip_cooldown=False), keys),
            "a time that is no text": (top(made_at=None), no_time),
            "a time that is a number": (top(made_at=1), no_time),
            "a time of another form": (top(made_at="2026-12-21"), no_time),
            "another sum": (top(pins_sha256="0" * 64), "the pins of this checkout are not the pins that the report read"),
            "a sum that is no text": (top(pins_sha256=None), "the pins of this checkout are not the pins that the report read"),
            "not_checked is a name": (top(not_checked="golang"), no_names),
            "not_checked is nothing": (top(not_checked=None), no_names),
            "not_checked holds a number": (top(not_checked=[5]), no_names),
            "not_checked holds a pin that cannot move": (top(not_checked=["envoy"]), no_names),
            "moves is a table": (top(moves={}), "moves is not a list"),
            "moves is nothing": (top(moves=None), "moves is not a list"),
            "a move that is a name": (top(moves=["golang"]), move_keys),
            "a move with a key less": (top(moves=[{key: value for key, value in record.items() if key != "mirror"}]), move_keys),
            "a move with a key more": (changed(files=["images.json"]), move_keys),
            "a name that is a number": (changed(name=5), no_entry),
            "a name that is a list": (changed(name=["golang"]), no_entry),
            "a pin with a release tag": (changed(name="envoy"), no_entry),
            "a pin with a hold": (changed(name="nats-hop"), no_entry),
            "a pin that is no base": (changed(name="litellm"), no_entry),
            "a name that the inventory does not have": (changed(name="<b>golang</b>"), no_entry),
            "another repository": (changed(repository="docker.io/library/other"), "golang: the repository or the tag of the data is not the one of this checkout"),
            "another tag": (changed(tag="1.27.6-alpine"), "golang: the repository or the tag of the data is not the one of this checkout"),
            "another old pin": (changed(old=THIRD), "golang: the old pin of the data is not the pin of this checkout"),
            "a new pin that is the old pin": (changed(new=OLD), no_new),
            "a new pin with another tag": (changed(new=f"1.27.6-alpine@{DIGEST_NEW}"), no_new),
            "a new pin with no tag": (changed(new=DIGEST_NEW), no_new),
            "a new pin with no digest": (changed(new=TAG), no_new),
            "a new pin with a short digest": (changed(new=NEW[:-1]), no_new),
            "a new pin with capital letters in the digest": (changed(new=f"{TAG}@sha256:{'A' * 64}"), no_new),
            "a new pin with a line end": (changed(new=NEW + "\n"), no_new),
            "a new pin with a second line": (changed(new=NEW + "\n- `x`"), no_new),
            "a new pin that is a number": (changed(new=5), no_new),
            "a new pin that is nothing": (changed(new=None), no_new),
            "another word on the mirror": (changed(mirror="yes"), no_word),
            "a word on the mirror that is a flag": (changed(mirror=True), no_word),
            "a word on the mirror that is a list": (changed(mirror=["served"]), no_word),
            "no read of the mirror for a repository that the builds take from it": (
                changed(mirror="none"), "golang: the word of the data on the build mirror does not fit the repository"),
            "a read of the mirror for a repository that no build takes from it": (
                json.dumps({**static, "moves": [{**static["moves"][0], "mirror": "served"}]}),
                "distroless-static: the word of the data on the build mirror does not fit the repository"),
            "a pin two times": (top(moves=[record, record]), twice),
            "a pin that moves and is not checked": (top(not_checked=["golang"]), twice),
        }
        for name, (data, reason) in cases.items():
            err = self.assert_nothing_written(data, reason, name)
            # No text of the data is in the refusal text before it is a name of this checkout.
            self.assertNotIn("<b>", err, name)
        # The same data with nothing changed is good.
        code, _, _ = self.run_issues(json.dumps(good))
        self.assertEqual((code, len(self.github.issues)), (0, 1))

    def test_a_value_of_the_inventory_that_the_text_of_an_issue_cannot_hold_writes_nothing(self):
        reason = "images.json: the name, the repository or the pin of an entry that can move does not fit the text of an issue"
        for old, new, name in (
            ('"name": "golang"', '"name": "Go lang"', "Go lang"),
            ('"repository": "docker.io/library/golang"', '"repository": "docker.io/library/go`lang"', "golang"),
        ):
            self.write({"images.json": INVENTORY_TEXT.replace(old, new)})
            self.assert_nothing_written(self.data({name: DIGEST_NEW}), reason, new)

    def test_a_checkout_without_the_inventory_writes_nothing(self):
        data = self.golang()
        (self.root / "images.json").unlink()
        self.assert_nothing_written(data, "[Errno 2] No such file or directory")

    def test_git_that_cannot_answer_writes_nothing(self):
        data, c = self.golang(), self.commit
        no_commit = "git gave no commit for the checkout"
        no_search = "git could not search the checkout for a pin"
        no_name = "the answer of git to a search is of another form, or it has a file name that the text of an issue cannot hold"
        # The old pin of a move is the pin of the inventory: a search that does not find that file is wrong.
        no_inventory = "golang: git does not find the pin in images.json of the checkout"

        def no_search_command(argv):
            return not is_search(argv)

        cases = {
            "no repository": (git_answer(128, stderr="fatal: not a git repository"), f"{no_commit} (exit code 128)"),
            "a commit with an exit code that is not 0": (git_answer(1, stdout="a" * 40 + "\n", when=no_search_command), f"{no_commit} (exit code 1)"),
            "an answer that is no commit": (git_answer(0, stdout="HEAD\n", when=no_search_command), f"{no_commit} (exit code 0)"),
            "a search that fails": (git_answer(128, stderr="fatal: bad object", when=is_search), f"{no_search} (exit code 128)"),
            "a search that fails with no error text": (git_answer(128, when=is_search), f"{no_search} (exit code 128)"),
            "a search that fails with the exit code of no file": (git_answer(1, stderr="error: cannot read", when=is_search), f"{no_search} (exit code 1)"),
            "a search with files and an error text": (
                git_answer(0, stdout=found(c, "images.json"), stderr="error: failed to stat", when=is_search), f"{no_search} (exit code 0)"),
            "a search with an exit code of 0 and no file": (git_answer(0, when=is_search), f"{no_search} (exit code 0)"),
            "a search with the exit code of no file and a file": (git_answer(1, stdout=found(c, "images.json"), when=is_search), f"{no_search} (exit code 1)"),
            "a search that finds no file": (git_answer(1, when=is_search), no_inventory),
            "a search that does not find the inventory": (git_answer(0, stdout=found(c, DOCKER), when=is_search), no_inventory),
            "a file name with no commit before it": (git_answer(0, stdout=lambda argv: found(c, "images.json")(argv)[len(c) + 1 :], when=is_search), no_name),
            "a file name of another commit": (git_answer(0, stdout=found("0" * 40, "images.json"), when=is_search), no_name),
            "a file name with a backtick": (git_answer(0, stdout=found(c, "a`b", "images.json"), when=is_search), no_name),
            "a file name with a line end": (git_answer(0, stdout=found(c, "a\n- `b", "images.json"), when=is_search), no_name),
            "a line that holds another text than the search": (git_answer(0, stdout=found(c, "images.json", match="another text"), when=is_search), no_name),
            "a line of the form of a search for the names only": (git_answer(0, stdout=f"{c}:images.json\0", when=is_search), no_name),
        }
        for name, (run, reason) in cases.items():
            self.assert_nothing_written(data, reason, name, run=run)

    def test_a_file_name_that_the_text_cannot_hold_writes_nothing_with_the_real_git(self):
        self.write({"docs/a file.md": f"`{OLD}`\n"})
        self.assert_nothing_written(self.golang(), "it has a file name that the text of an issue cannot hold")

    def test_the_search_gives_each_file_of_the_commit_with_the_text_and_no_other_file(self):
        with mock.patch.dict(os.environ, git_environ(), clear=True):
            self.assertEqual(issues.files_with(self.root, OLD, self.commit), [GATEWAY, DOCKER, DOCS, "images.json"])
            self.assertEqual(issues.files_with(self.root, DIGEST_THIRD, self.commit), [])
            # The count is of each time that a file holds the text, also two times on one line.
            self.write({"notes/twice.txt": f"{OLD} {OLD}\n{OLD}\n"})
            self.assertEqual(issues.matches(self.root, OLD, self.commit)["notes/twice.txt"], 3)
            # A binary file that holds the text is a file of the list.
            (self.root / "notes" / "blob.bin").write_bytes(b"\x00\x01" + OLD.encode() + b"\x00\xff\n")
            self.save()
            self.assertEqual(issues.matches(self.root, OLD, self.commit)["notes/blob.bin"], 1)
            self.git("rm", "-q", "-r", "notes")
            self.save()
            # A text that starts as an option of git is a text.
            self.write({"notes/option.txt": "--untracked\n"})
            self.assertEqual(issues.files_with(self.root, "--untracked", self.commit), ["notes/option.txt"])
            self.assertEqual(issues.head_commit(self.root), self.commit)
            # The search reads the commit and not the work tree. A file of the commit that the work tree
            # does not hold is in the list; a new file and a change that are in no commit are not.
            (self.root / DOCKER).unlink()
            (self.root / "notes" / "left.txt").write_text(f"{OLD}\n", encoding="utf-8")
            (self.root / "README.md").write_text(f"{OLD}\n", encoding="utf-8")
            self.assertEqual(issues.files_with(self.root, OLD, self.commit), [GATEWAY, DOCKER, DOCS, "images.json"])

    def test_a_search_that_fails_in_row_1_stops_the_run_before_a_write(self):
        # The data has no move, so the first search is the one of row 1. It must not read as "no file".
        issue = self.github.add(7)
        self.move_pin(OLD, NEW)
        code, _, err = self.run_issues(self.data(), run=git_answer(128, stderr="fatal: bad object", when=is_search))
        self.assertEqual((code, self.github.writes()), (1, []))
        self.assertIn("the run stopped: git could not search the checkout for a pin (exit code 128)", err)
        self.assertEqual(issue["state"], "open")

    def test_an_answer_of_the_issue_list_that_is_no_list_of_issues_stops_the_run_and_writes_nothing(self):
        # Issue 7 holds the move of the run. An answer with no issue in it must not read as "no issue".
        self.github.add(7)
        for answer in ({}, {"message": "Server Error"}, "issues", 0, [7], [None], [{"number": "7", "state": "open"}], [{"number": 7}]):
            self.github.calls.clear()
            self.github.list_answer = answer
            for argv in ((), ("--dry-run",)):
                code, out, err = self.run_issues(self.golang(), *argv)
                self.assertEqual((code, self.github.writes()), (1, []), answer)
                self.assertIn("the run stopped: page 1 of the issue list of GitHub is no list of issues", err, answer)
                self.assertNotIn("open     an issue", out, answer)
        # A list with no issue is a good answer: the run opens the issue.
        self.github = FakeGitHub()
        code, _, _ = self.run_issues(self.golang())
        self.assertEqual((code, self.github.writes()), (0, [("POST", "/labels"), ("POST", "/issues")]))

    def test_an_answer_for_one_issue_that_is_no_issue_stops_the_run_before_the_close(self):
        issue = self.github.add(7)
        self.github.on_read[7] = {"state": None}
        code, _, err = self.run_issues(self.data({"golang": DIGEST_THIRD}))
        self.assertEqual((code, self.github.writes()), (1, []))
        self.assertIn("the run stopped: the answer of GitHub for #7 is no issue", err)
        self.assertEqual(self.github.comments, {})
        self.assertIsNone(issue["state"])

    def test_a_text_that_does_not_stay_below_the_limit_of_the_reader_writes_nothing(self):
        self.assertEqual(issues.MAX_BODY_CHARS, 8192)
        # The limit itself: a text of one character less than the limit goes, a text of the limit does not.
        move = json.loads(self.golang())["moves"][0]
        room = issues.MAX_BODY_CHARS - len(issues.issue_text(move, ["images.json", "x"], self.commit, DAY)[1])
        self.assertGreater(room, 6000)
        self.assertEqual(len(issues.issue_text(move, ["images.json", "x" * room], self.commit, DAY)[1]), 8191)
        with self.assertRaises(issues.BadData):
            issues.issue_text(move, ["images.json", "x" * (room + 1)], self.commit, DAY)
        # Very many files hold the pin. A second move with a good text gets no issue either: the run checks each text first.
        self.write({f"build/a-folder-with-a-long-name/Dockerfile.image-{number:03}": f"FROM golang:{OLD}\n" for number in range(150)})
        data = self.data({"golang": DIGEST_NEW, "distroless-static": STATIC_DIGEST_NEW})
        self.assert_nothing_written(data, "golang: the text of the issue does not stay below 8192 characters")

    def test_the_request_that_opens_an_issue_is_sent_one_time_only(self):
        # After a server error or a lost answer GitHub possibly made the issue: no second request.
        path = f"/repos/{REPO}/issues"
        both = self.data({"golang": DIGEST_NEW, "distroless-static": STATIC_DIGEST_NEW})
        for error in (
            http_error(502),
            urllib.error.URLError("the answer is lost"),
            http.client.RemoteDisconnected("Remote end closed connection without response"),
            http.client.IncompleteRead(b"partial"),
        ):
            self.github.calls.clear()
            self.github.fail[("POST", path)] = [error]
            code, _, err = self.run_issues(both)
            self.assertEqual(code, 1)
            self.assertIn("the run stopped", err)
            # The run stops at the first pin: no request for the second one.
            self.assertEqual([call[:2] for call in self.github.calls if call[0] == "POST"],
                             [("POST", f"/repos/{REPO}/labels"), ("POST", path)])
        self.assertEqual(self.github.issues, [])

        self.github = FakeGitHub()
        self.github.fail_read[("POST", path)] = [ConnectionResetError("Connection reset by peer")]
        code, _, err = self.run_issues(self.golang())
        self.assertEqual(code, 1)
        self.assertEqual(len(self.github.issues), 1)
        # The next run reads the issue that GitHub made, and opens no second one.
        self.github.calls.clear()
        code, _, _ = self.run_issues(self.golang())
        self.assertEqual((code, self.github.writes()), (0, []))

    def test_a_comment_that_fails_leaves_the_issue_as_it_was(self):
        # The comment goes first: when it fails, the next run finds the open issue and sends it again.
        issue = self.github.add(7)
        before = dict(issue)
        self.github.fail[("POST", f"/repos/{REPO}/issues/7/comments")] = [http_error(403)]
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            code, _, err = self.run_issues(self.data({"golang": DIGEST_THIRD}), env={issues.SUMMARY_ENV: str(summary)})
            # The summary holds what the run did before the request that failed.
            self.assertIn("- close    #7 as not planned", summary.read_text(encoding="utf-8"))
        self.assertEqual(code, 1)
        self.assertIn("the run stopped", err)
        self.assertEqual(issue, before)
        self.assertEqual(self.github.writes(), [("POST", "/issues/7/comments")])

    def test_a_close_that_fails_after_its_comment_leaves_the_issue_open_and_the_next_run_sends_both_again(self):
        # The other side of the order: the issue can have the comment two times, and never a close with no comment.
        issue = self.github.add(7)
        self.github.fail[("PATCH", f"/repos/{REPO}/issues/7")] = [http_error(403)]
        code, _, err = self.run_issues(self.data())
        self.assertEqual(code, 1)
        self.assertIn("the run stopped", err)
        self.assertEqual((issue["state"], len(self.github.comments[7])), ("open", 1))
        code, _, _ = self.run_issues(self.data())
        self.assertEqual(code, 0)
        self.assertEqual((issue["state"], issue["state_reason"], len(self.github.comments[7])), ("closed", "not_planned", 2))

    def test_the_wait_between_two_attempts_of_a_request_does_not_run_in_a_test(self):
        self.github.add(7)
        self.github.fail[("POST", f"/repos/{REPO}/issues/7/comments")] = [http_error(502), http_error(503)]
        code, _, _ = self.run_issues(self.data())
        self.assertEqual(code, 0)
        self.assertEqual(len(self.waits), 2)
        self.assertEqual(len(self.github.comments[7]), 1)


class RealTreeTest(unittest.TestCase):
    """This file against the inventory of the tree. The tests start no git and read the
    inventory and this file only."""

    def test_this_file_holds_no_digest_of_an_entry_of_the_tree_that_can_move(self):
        # The script lists each file with the text of a real pin as a file to change, and a file
        # with the digest of an old pin keeps its issue open. So no value of this file is one of the tree.
        text = Path(__file__).read_text(encoding="utf-8")
        for pin in report.load_pins(REPO_ROOT):
            if report.can_move(pin):
                self.assertNotIn(pin["digest"], text, pin["name"])

    def test_the_data_check_knows_each_word_of_the_report_on_the_mirror(self):
        self.assertEqual(sorted(issues.MIRROR_WORDS), sorted(report.MIRROR_TEXT))


if __name__ == "__main__":
    unittest.main()
