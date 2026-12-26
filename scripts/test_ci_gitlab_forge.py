"""The GitLab half of the eval's repository hygiene (hack/ci_gitlab_forge.py,
kube-agents#2394), and the `--forge gitlab` paths of the three callers.

What has to hold, checked against the code that ships (the modules imported,
the shell lifted out of hack/ci-eval-pr.sh):

  - never any project but the leased one's: `gke-agentic/<PROJECT_ID>-infra`
    or a refusal before any call;
  - a ledger is the GitHub rule with the bot's login for the `[bot]` suffix,
    closed with a note that opens with the shared RESET_MARKER, then
    `state_event: close`; nothing else closes;
  - a merge request goes when the bot authored it from a branch in the project
    itself; an audit's is labelled before it is closed; every branch but the
    default goes unless an open merge request that stays needs it; the
    read-back decides `clean`, in the GitHub reset's record shape;
  - the sweep's GitLab pass reads the pool's pair through gcloud, never argv,
    walks the GitLab mapping, writes its own report, and fails the run when a
    token is inside the warning window, naming it;
  - every call is paced under gitlab.com's Free-plan burst limit, a 429 is
    waited out and the project carries on, and a project with nothing to
    close or delete is not read back (kube-agents#5215);
  - the eval script under EVAL_FORGE=gitlab reads the pair once, exports what
    the bench reads with the GitHub token unset, hands the agent token and
    `--forge gitlab` to the resets, and refuses a forge it does not know; its
    secret names equal the deploy's;
  - the lease-time ledger-path probe publishes as the agent, reads back as the
    grader, retires through the reset, names the half that failed, and stops
    the run on a fault.
"""

import datetime
import importlib.util
import base64
import io
import json
import os
import pathlib
import re
import ssl
import subprocess
import sys
import tempfile
import textwrap
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
HACK = REPO_ROOT / "hack"
SCRIPT = HACK / "ci-eval-pr.sh"
CI_DEPLOY = HACK / "ci-deploy.sh"
if str(HACK) not in sys.path:
    sys.path.insert(0, str(HACK))
import ci_gitlab_forge as gitlab  # noqa: E402
import ci_reset_agent_pulls as pulls  # noqa: E402
import ci_reset_audit_ledgers as ledgers  # noqa: E402
import ci_sweep_agent_pulls as sweeper  # noqa: E402

# The repository root, for `tests.testing`: a direct run has only this directory on the path.
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from tests.testing import termination_handlers  # noqa: E402

PATH = "gke-agentic/kube-agents-evals-2-infra"
PROJECT = "kube-agents-evals-2"
BOT = "kube-agents-eval-bot"

# The module's pacer sleeps between calls for real; a spacing of 0 never
# does. PacingTest installs a pacer of its own with a fake clock.
_NO_PACING = mock.patch.object(gitlab, "pacer", gitlab.Pacer(0))


def setUpModule():
    global _TERMINATION_HANDLERS
    _TERMINATION_HANDLERS = termination_handlers.install()
    _NO_PACING.start()


def tearDownModule():
    try:
        _NO_PACING.stop()
    finally:
        _TERMINATION_HANDLERS.uninstall()
PROJECT_ID = 144080700
ENC = "gke-agentic%2Fkube-agents-evals-2-infra"


def issue(iid, audit_id="compliance-audit", title=None, author=BOT, labels=None):
    names = ["agent:audit", f"audit:{audit_id}", "severity:major"] if labels is None else labels
    return {
        "iid": iid,
        "title": title if title is not None else f"[audit] Security & RBAC Posture Audit — {iid} findings",
        "author": {"username": author},
        "labels": names,
    }


def mr(iid, author=BOT, source="platform-agent/fix", source_project=PROJECT_ID, target="main", labels=()):
    return {
        "iid": iid,
        "author": {"username": author},
        "source_branch": source,
        "source_project_id": source_project,
        "target_branch": target,
        "labels": list(labels),
    }


class FakeGitLab:
    """Serves listings by path and records every call, in order."""

    def __init__(self, issues=(), mrs=(), branches=("main",), default="main", fail=(), login=BOT):
        self.login = login
        self.issues = list(issues)
        self.mrs = list(mrs)
        self.branches = list(branches)
        # What the branch LISTING answers, when it lags the truth (gitlab.com
        # keeps a deleted branch listed for ~24 s); None means it is current.
        self.listed = None
        self.default = default
        self.calls = []
        self.tokens = []  # the token each call carried, parallel to calls
        self.fail = set(fail)  # (method, path-suffix) pairs that raise 403
        # Issues created through POST, by iid, with their state and notes; what
        # GET /issues/<iid> and GET /issues/<iid>/notes answer.
        self.detail = {}
        self.notes = {}
        self.mangle_description = False
        self.author_on_create = None  # the author GitLab records for a created issue; the login when None
        self.state_on_create = "opened"  # what GET answers for a created issue's state before any close
        self.stale_stamp = False  # the description comes back with a stamp from 2000, as a replayed body would
        self.unmarked_notes = False  # notes come back without the reset marker, as a human's close would read
        self.naive_stamp = False  # the description comes back with a stamp that carries no UTC offset
        self.empty_issue_read = False  # GET /issues/<iid> answers an empty body (None) instead of the issue
        self.files = {}  # repository files by path, what GET /repository/files/<path> and the tree listing answer

    def __call__(self, method, path, token, body=None, host=gitlab.DEFAULT_HOST):
        self.calls.append((method, path, body))
        self.tokens.append(token)
        for m, suffix in self.fail:
            if method == m and path.split("?")[0].endswith(suffix):
                raise urllib.error.HTTPError(path, 403, "Forbidden", {}, io.BytesIO(b""))
        bare = path.split("?")[0]
        page = int(re.search(r"[?&]page=(\d+)", path).group(1)) if "page=" in path else 1
        if method == "GET":
            if bare == f"/projects/{ENC}":
                return {"id": PROJECT_ID, "default_branch": self.default}
            if bare == f"/projects/{ENC}/issues":
                return self.issues if page == 1 else []
            if re.fullmatch(rf"/projects/{ENC}/issues/\d+/notes", bare):
                notes = list(self.notes.get(int(bare.split("/")[-2]), []))
                return [{"body": "closed by hand"} for _ in notes] if self.unmarked_notes else notes
            if re.fullmatch(rf"/projects/{ENC}/issues/\d+", bare):
                found = self.detail.get(int(bare.rsplit("/", 1)[1]))
                if found is None:
                    raise urllib.error.HTTPError(path, 404, "Not Found", {}, io.BytesIO(b""))
                return None if self.empty_issue_read else dict(found)
            if bare == f"/projects/{ENC}/merge_requests":
                return [m for m in self.mrs if m.get("state", "opened") == "opened"] if page == 1 else []
            if bare == f"/projects/{ENC}/repository/branches":
                names = self.branches if self.listed is None else self.listed
                return [{"name": n} for n in names] if page == 1 else []
            if bare.startswith(f"/projects/{ENC}/repository/branches/"):
                name = urllib.parse.unquote(bare.rsplit("/", 1)[1])
                if name not in self.branches:
                    raise urllib.error.HTTPError(path, 404, "Not Found", {}, io.BytesIO(b""))
                return {"name": name}
            if bare.startswith(f"/projects/{ENC}/repository/files/"):
                name = urllib.parse.unquote(bare.rsplit("/", 1)[1])
                if name not in self.files:
                    raise urllib.error.HTTPError(path, 404, "Not Found", {}, io.BytesIO(b""))
                return {"file_path": name, "encoding": "base64", "content": base64.b64encode(self.files[name].encode()).decode()}
            if bare == f"/projects/{ENC}/repository/tree":
                prefix = urllib.parse.parse_qs(path.split("?", 1)[1]).get("path", [""])[0]
                blobs = [{"path": p, "type": "blob"} for p in sorted(self.files) if p.startswith(prefix.rstrip("/") + "/")]
                return blobs if page == 1 else []
            if bare == "/user":
                return {"username": self.login}
            if bare == gitlab.TOKEN_SELF_PATH:
                return {"name": "kube-agents-evals-agent", "scopes": ["api", "write_repository"], "expires_at": "2027-10-05", "active": True, "revoked": False}
            raise AssertionError(f"unexpected GET {path}")
        if method == "PUT" and "/merge_requests/" in bare:
            iid = int(bare.rsplit("/", 1)[1])
            for m in self.mrs:
                if m["iid"] == iid:
                    if body.get("state_event") == "close":
                        m["state"] = "closed"
                    if body.get("add_labels"):
                        m["labels"] = list(m.get("labels", [])) + [body["add_labels"]]
            return {}
        if method == "PUT" and "/issues/" in bare:
            iid = int(bare.rsplit("/", 1)[1])
            self.issues = [i for i in self.issues if i["iid"] != iid]
            if iid in self.detail and body.get("state_event") == "close":
                self.detail[iid]["state"] = "closed"
            return {}
        if method == "POST" and bare == f"/projects/{ENC}/issues":
            iid = max([i["iid"] for i in self.issues] + list(self.detail) + [0]) + 1
            description = str(body.get("description") or "")
            if self.stale_stamp:
                description = re.sub(r"watchdog at \S+?\. ", "watchdog at 2000-01-01T00:00:00+00:00. ", description)
            if self.naive_stamp:
                description = re.sub(r"\+00:00\. ", ". ", description, count=1)
            created = {
                "iid": iid, "title": body.get("title", ""), "author": {"username": self.author_on_create or self.login},
                "labels": str(body.get("labels") or "").split(","), "state": self.state_on_create,
                "description": description[::-1] if self.mangle_description else description,
            }
            self.detail[iid] = created
            self.issues.append(dict(created))
            return dict(created)
        if method == "POST" and bare.startswith(f"/projects/{ENC}/repository/files/"):
            name = urllib.parse.unquote(bare.rsplit("/", 1)[1])
            if name in self.files:
                raise urllib.error.HTTPError(path, 400, "A file with this name already exists", {}, io.BytesIO(b""))
            self.files[name] = body["content"]
            return {"file_path": name, "branch": body["branch"]}
        if method == "POST" and bare.endswith("/notes") and "/issues/" in bare:
            self.notes.setdefault(int(bare.split("/")[-2]), []).append({"body": body.get("body", "")})
            return {}
        if method == "DELETE" and "/repository/branches/" in bare:
            name = urllib.parse.unquote(bare.rsplit("/", 1)[1])
            if name not in self.branches:
                raise urllib.error.HTTPError(path, 404, "Not Found", {}, io.BytesIO(b""))
            self.branches.remove(name)
            return None
        return {}


import urllib.parse  # noqa: E402  (used by FakeGitLab)


class SeedFileTest(unittest.TestCase):
    """`seed-file` writes a pool project's fixture file once, on the default branch (#3145)."""

    FILE = "clusters/seeded-a/seeded-reliability/checkout-gateway.yaml"

    def test_an_absent_file_is_created_on_the_default_branch_and_a_present_one_is_left(self):
        fake = FakeGitLab(default="trunk")
        with mock.patch.object(gitlab, "api", fake), mock.patch.object(gitlab, "pause"):
            self.assertEqual(gitlab.seed_repository_file(PATH, self.FILE, "Declare it", "kind: Deployment\n", "tok"), "created")
            self.assertEqual(gitlab.seed_repository_file(PATH, self.FILE, "Declare it", "other\n", "tok"), gitlab.FILE_PRESENT)
        posts = [(p, b) for m, p, b in fake.calls if m == "POST"]
        self.assertEqual(1, len(posts), fake.calls)
        self.assertEqual({"branch": "trunk", "content": "kind: Deployment\n", "commit_message": "Declare it"}, posts[0][1])
        self.assertEqual(fake.files[self.FILE], "kind: Deployment\n", "the second call wrote nothing over the first")
        self.assertIn("ref=trunk", [p for m, p, b in fake.calls if "/repository/files/" in p and m == "GET"][0])

    def test_reads_decode_the_file_and_list_the_blobs_under_a_prefix(self):
        fake = FakeGitLab()
        fake.files = {self.FILE: "a: 1\n", "clusters/seeded-a/apps/x.yaml": "b: 2\n", "README.md": "hi\n"}
        with mock.patch.object(gitlab, "api", fake):
            self.assertEqual(gitlab.repository_file(PATH, self.FILE, "tok"), (gitlab.FILE_PRESENT, "a: 1\n"))
            self.assertEqual(gitlab.repository_file(PATH, "clusters/none.yaml", "tok"), (gitlab.FILE_ABSENT, ""))
            self.assertEqual(gitlab.repository_blobs(PATH, "clusters/seeded-a", "tok"), ["clusters/seeded-a/apps/x.yaml", self.FILE])

    def test_a_listing_the_pager_cut_is_an_error_not_a_shorter_answer(self):
        page = [{"path": f"clusters/seeded-a/apps/{i}.yaml", "type": "blob"} for i in range(gitlab.PER_PAGE)]
        def full_pages(method, path, token, body=None, host=gitlab.DEFAULT_HOST):
            if path == f"/projects/{ENC}":
                return {"id": PROJECT_ID, "default_branch": "main"}
            return list(page)
        with mock.patch.object(gitlab, "api", full_pages), self.assertRaises(gitlab.ResetError) as raised:
            gitlab.repository_blobs(PATH, "clusters/seeded-a", "tok")
        self.assertIn("cut", str(raised.exception))

    def test_the_command_takes_the_token_from_the_environment_and_the_content_from_stdin(self):
        fake = FakeGitLab()
        err, out = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {gitlab.SEED_TOKEN_ENV: ""}), redirect_stderr(err):
            self.assertEqual(gitlab.seed_file_main(["--project-id", "kube-agents-evals-2", "--path", self.FILE, "--message", "m", "--content-file", "-"]), 2)
        self.assertIn(gitlab.SEED_TOKEN_ENV, err.getvalue())
        with mock.patch.dict(os.environ, {gitlab.SEED_TOKEN_ENV: "owner-tok"}), mock.patch.object(gitlab, "api", fake), mock.patch.object(gitlab, "pause"), \
                mock.patch.object(sys, "stdin", io.StringIO("kind: Deployment\n")), redirect_stdout(out):
            self.assertEqual(gitlab.seed_file_main(["--project-id", "kube-agents-evals-2", "--path", self.FILE, "--message", "m", "--content-file", "-"]), 0)
        self.assertEqual(f"{PATH} {self.FILE}: created\n", out.getvalue(), "the project path is derived from the id, the pool's layout")
        self.assertEqual({"owner-tok"}, set(fake.tokens))
        with mock.patch.dict(os.environ, {gitlab.SEED_TOKEN_ENV: "owner-tok"}), mock.patch.object(sys, "stdin", io.StringIO("  \n")), redirect_stderr(err):
            self.assertEqual(gitlab.seed_file_main(["--project-id", "kube-agents-evals-2", "--path", self.FILE, "--message", "m", "--content-file", "-"]), 2, "empty content is refused")
        with mock.patch.dict(os.environ, {gitlab.SEED_TOKEN_ENV: "owner-tok"}), mock.patch.object(gitlab, "api", fake), redirect_stderr(err):
            self.assertEqual(gitlab.seed_file_main(["--project-id", "", "--path", self.FILE, "--message", "m", "--content-file", "-"]), 2, "the guard refuses an unnamed project before any call")
        self.assertIn("unnamed lease", err.getvalue())
        err = io.StringIO()
        with mock.patch.dict(os.environ, {gitlab.SEED_TOKEN_ENV: "tok1\ntok2"}), mock.patch.object(gitlab, "api", fake), \
                mock.patch.object(sys, "stdin", io.StringIO("x: 1\n")), redirect_stderr(err):
            self.assertEqual(gitlab.seed_file_main(["--project-id", "kube-agents-evals-2", "--path", self.FILE, "--message", "m", "--content-file", "-"]), 2, "a two-line token is refused before any call")
        self.assertIn("one token on one line", err.getvalue())
        self.assertNotIn("tok1", err.getvalue(), "and never printed")
        err = io.StringIO()
        with mock.patch.dict(os.environ, {gitlab.SEED_TOKEN_ENV: "owner-tok"}), mock.patch.object(gitlab, "api", fake), redirect_stderr(err):
            self.assertEqual(gitlab.seed_file_main(["--project-id", "kube-agents-evals-2", "--path", self.FILE, "--message", "m", "--content-file", "/nonexistent/seed.yaml"]), 2, "an unreadable content file is a usage error, not a traceback")
        self.assertIn("cannot read --content-file", err.getvalue())

    def test_a_project_the_token_cannot_see_is_named_with_the_status(self):
        def gone(method, path, token, body=None, host=gitlab.DEFAULT_HOST):
            raise urllib.error.HTTPError(path, 404, "Not Found", {}, io.BytesIO(b""))
        err = io.StringIO()
        with mock.patch.dict(os.environ, {gitlab.SEED_TOKEN_ENV: "tok"}), mock.patch.object(gitlab, "api", gone), mock.patch.object(gitlab, "pause"), \
                mock.patch.object(sys, "stdin", io.StringIO("x: 1\n")), redirect_stderr(err):
            self.assertEqual(gitlab.seed_file_main(["--project-id", "kube-agents-evals-2", "--path", self.FILE, "--message", "m", "--content-file", "-"]), 1)
        self.assertIn("HTTP 404", err.getvalue())


class ProjectGuardTest(unittest.TestCase):
    def test_the_leased_projects_own_path_passes(self):
        gitlab.expected_project(PATH, PROJECT)

    def test_anything_else_is_refused_before_any_call(self):
        for path, project in (
            (PATH, ""),
            ("gke-agentic/kube-agents-evals-3-infra", PROJECT),
            ("other-group/kube-agents-evals-2-infra", PROJECT),
            ("gke-agentic/sub/kube-agents-evals-2-infra", PROJECT),
            ("kube-agents-evals-2-infra", PROJECT),
        ):
            with self.subTest(path=path, project=project):
                with self.assertRaises(gitlab.ResetError):
                    gitlab.expected_project(path, project)

    def test_the_path_is_encoded_whole_as_gitlabs_id(self):
        self.assertEqual(gitlab.encoded(PATH), ENC)


class LedgerSelectionTest(unittest.TestCase):
    def test_a_ledger_is_the_github_rule_with_the_bot_login(self):
        self.assertIsNone(gitlab.not_a_ledger_because(issue(1), None))
        self.assertIsNone(gitlab.not_a_ledger_because(issue(1), "compliance-audit"))

    def test_each_missing_condition_is_named(self):
        cases = {
            "no agent:audit label": issue(1, labels=["audit:compliance-audit"]),
            "no audit:obtainability-audit label": issue(1),
            "title does not start with '[audit] '": issue(1, title="Security posture"),
            "author someone is not kube-agents-eval-bot": issue(1, author="someone"),
        }
        for reason, item in cases.items():
            with self.subTest(reason=reason):
                audit = "obtainability-audit" if "obtainability" in reason else None
                self.assertEqual(gitlab.not_a_ledger_because(item, audit), reason)

    def test_labels_as_dicts_are_read_too(self):
        item = issue(1)
        item["labels"] = [{"name": n} for n in item["labels"]]
        self.assertIsNone(gitlab.not_a_ledger_because(item, None))


class LedgerResetTest(unittest.TestCase):
    def _reset(self, fake, audit_id=None, dry_run=False):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(gitlab, "api", fake), redirect_stdout(out), redirect_stderr(err):
            unclosed = gitlab.reset_ledgers(PATH, PROJECT, "2102186223282950144", "tok", audit_id, dry_run)
        return unclosed, out.getvalue(), err.getvalue()

    def test_ledgers_close_with_the_marked_note_first(self):
        fake = FakeGitLab(issues=[issue(3), issue(1), issue(2, author="human")])
        unclosed, out, _ = self._reset(fake)
        self.assertEqual(unclosed, 0)
        writes = [(m, p, b) for m, p, b in fake.calls if m != "GET"]
        self.assertEqual(
            [(m, p.rsplit("/", 2)[-2:], sorted(b)) for m, p, b in writes],
            [
                ("POST", ["1", "notes"], ["body"]),
                ("PUT", ["issues", "1"], ["state_event"]),
                ("POST", ["3", "notes"], ["body"]),
                ("PUT", ["issues", "3"], ["state_event"]),
            ],
        )
        self.assertTrue(writes[0][2]["body"].startswith(ledgers.RESET_MARKER))
        self.assertEqual(writes[1][2], {"state_event": "close"})
        self.assertIn("#2 left open, not a ledger: author human is not kube-agents-eval-bot", out)
        self.assertIn("closed 2 open ledger(s) in gke-agentic/kube-agents-evals-2-infra at lease time", out)

    def test_the_listing_asks_for_the_streams_labels(self):
        fake = FakeGitLab(issues=[issue(1)])
        self._reset(fake, audit_id="compliance-audit")
        listing = [p for m, p, _ in fake.calls if m == "GET" and "/issues" in p][0]
        self.assertIn("state=opened", listing)
        self.assertIn("labels=agent%3Aaudit%2Caudit%3Acompliance-audit", listing)

    def test_dry_run_writes_nothing(self):
        fake = FakeGitLab(issues=[issue(1)])
        unclosed, out, _ = self._reset(fake, dry_run=True)
        self.assertEqual(unclosed, 0)
        # The login read and the listing, nothing written.
        self.assertEqual([m for m, _, _ in fake.calls], ["GET", "GET"])
        self.assertIn("would close 1", out)

    def test_a_close_that_fails_is_counted_and_the_rest_still_close(self):
        fake = FakeGitLab(issues=[issue(1), issue(2)], fail={("PUT", "/issues/1")})
        unclosed, out, err = self._reset(fake)
        self.assertEqual(unclosed, 1)
        self.assertIn("#1 did not close", err)
        self.assertIn("closed 1 open ledger(s)", out)

    def test_the_wrong_project_is_refused_before_any_call(self):
        fake = FakeGitLab()
        with self.assertRaises(gitlab.ResetError):
            self._reset_other(fake)
        self.assertEqual(fake.calls, [])

    def _reset_other(self, fake):
        with mock.patch.object(gitlab, "api", fake), redirect_stdout(io.StringIO()):
            gitlab.reset_ledgers("gke-agentic/kube-agents-evals-9-infra", PROJECT, "b", "tok", None, False)


class LedgerProbeTest(unittest.TestCase):
    """The lease-time ledger-path probe (kube-agents#2920): publish as the
    agent, read back as the grader, retire through the reset, read the close
    back; each half named when it fails; never another project."""

    def _probe(self, fake, path=PATH, now=None):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(gitlab, "api", fake), mock.patch.object(gitlab, "pause", lambda _s: None), redirect_stdout(out), redirect_stderr(err):
            iid, faults = gitlab.probe_ledger_path(path, PROJECT, "2110018781794275328", "agent-tok", "ledger-tok", now=now)
        return iid, faults, out.getvalue()

    def test_the_probe_publishes_reads_back_and_retires_one_issue(self):
        fake = FakeGitLab()
        iid, faults, out = self._probe(fake)
        self.assertEqual(faults, [])
        self.assertEqual(iid, 1)
        steps = list(zip([m for m, _, _ in fake.calls], [p.split("?")[0].replace(f"/projects/{ENC}", "") for _, p, _ in fake.calls], fake.tokens))
        # The agent writes; the grader's token reads the issue and its notes, nothing else.
        self.assertEqual(steps[0], ("GET", "/user", "agent-tok"))
        self.assertEqual(steps[1], ("POST", "/issues", "agent-tok"))
        self.assertEqual(steps[2], ("GET", "/issues/1", "ledger-tok"))
        self.assertIn(("POST", "/issues/1/notes", "agent-tok"), steps)
        self.assertIn(("PUT", "/issues/1", "agent-tok"), steps)
        self.assertEqual(steps[-2:], [("GET", "/issues/1", "ledger-tok"), ("GET", "/issues/1/notes", "ledger-tok")])
        self.assertEqual({t for (m, _, t) in steps if m in ("POST", "PUT")}, {"agent-tok"})
        self.assertEqual([s for s in steps if s[1] == "/user"], [("GET", "/user", "agent-tok")], "the login is read once and handed to the reset")
        created = fake.calls[1][2]
        self.assertEqual(created["title"], "[audit] eval ledger-path probe")
        self.assertEqual(created["labels"], "agent:audit,audit:eval-ledger-probe")
        # The body is the footer the bench's ledger check parses, under the probe's own stream.
        self.assertRegex(created["description"], r"Generated by the Platform Agent `eval-ledger-probe` watchdog at \S+\. ")
        self.assertEqual(fake.detail[1]["state"], "closed")
        self.assertTrue(fake.notes[1][0]["body"].startswith(ledgers.RESET_MARKER))
        # The note on the forge says what closed it: the probe, not a repetition that never ran.
        self.assertIn("by the ledger-path probe, which opened it a moment earlier", fake.notes[1][0]["body"])
        self.assertNotIn("before repetition", fake.notes[1][0]["body"])
        self.assertIn("closed 1 open ledger(s) of the eval-ledger-probe stream", out)

    def test_a_write_the_agent_token_cannot_make_is_the_publish_fault(self):
        fake = FakeGitLab(fail={("POST", "/issues")})
        iid, faults, _ = self._probe(fake)
        self.assertIsNone(iid)
        self.assertEqual(len(faults), 1)
        self.assertTrue(faults[0].startswith("publish: the agent token could not open an issue in gke-agentic/kube-agents-evals-2-infra"), faults)
        self.assertEqual([m for m, _, _ in fake.calls], ["GET", "POST"])

    def test_a_login_the_agent_token_cannot_read_creates_nothing(self):
        # The lookup comes before the create, so a fault there leaves no issue to retire.
        fake = FakeGitLab(fail={("GET", "/user")})
        iid, faults, _ = self._probe(fake)
        self.assertIsNone(iid)
        self.assertEqual(len(faults), 1)
        self.assertTrue(faults[0].startswith("publish: the agent token could not read its own login at gitlab.com"), faults)
        self.assertEqual([m for m, _, _ in fake.calls], ["GET"])
        self.assertEqual(fake.detail, {})

    def test_a_naive_footer_stamp_reads_as_utc_rather_than_crashing(self):
        # The bench's parser reads a stamp without an offset as UTC; so does the probe, and the
        # round-trip check then runs instead of a TypeError leaving the issue open.
        fake = FakeGitLab()
        fake.naive_stamp = True
        iid, faults, _ = self._probe(fake)
        self.assertEqual(iid, 1)
        self.assertEqual(faults, [])
        self.assertEqual(fake.detail[1]["state"], "closed")

    def test_an_empty_read_back_is_the_read_back_fault(self):
        fake = FakeGitLab()
        fake.empty_issue_read = True
        iid, faults, _ = self._probe(fake)
        self.assertEqual(iid, 1)
        self.assertIn("read-back: GitLab answered the read of issue #1 with an empty body", faults)
        # The issue is still retired; the post-close read comes back empty too and says that, not "not closed".
        self.assertEqual(fake.detail[1]["state"], "closed")
        self.assertIn("reset read-back: GitLab answered the read of issue #1 after the close with an empty body", faults)
        self.assertNotIn("reset read-back: issue #1 is not closed after the reset", faults)

    def test_a_body_that_does_not_come_back_as_written_is_the_read_back_fault(self):
        fake = FakeGitLab()
        fake.mangle_description = True
        iid, faults, _ = self._probe(fake)
        self.assertEqual(iid, 1)
        self.assertTrue(any(f.startswith("read-back: issue #1 carries no parseable footer") for f in faults), faults)
        # It is still retired: a probe never leaves its issue open.
        self.assertEqual(fake.detail[1]["state"], "closed")

    def test_an_issue_the_grader_would_not_take_as_a_ledger_is_the_read_back_fault(self):
        # The ledger rule is the GitHub one with the bot's login: an issue GitLab records under
        # another author (a token that is not the bot's) reads back as not a ledger.
        fake = FakeGitLab()
        fake.author_on_create = "someone-else"
        iid, faults, _ = self._probe(fake)
        self.assertEqual(iid, 1)
        self.assertIn("read-back: issue #1 does not read as a ledger: author someone-else is not kube-agents-eval-bot", faults)
        # The reset's rule would skip it too, so the probe closes it by number and says so; nothing is left open.
        self.assertIn("reset: issue #1 closed by number, since the reset's ledger rule would not have found it", faults)
        self.assertEqual(fake.detail[1]["state"], "closed")
        self.assertTrue(fake.notes[1][0]["body"].startswith(ledgers.RESET_MARKER))
        self.assertEqual([f for f in faults if f.startswith("reset read-back")], [])

    def test_a_stamp_that_does_not_come_back_as_written_is_the_read_back_fault(self):
        fake = FakeGitLab()
        fake.stale_stamp = True
        _, faults, _ = self._probe(fake)
        self.assertTrue(any(f.startswith("read-back: issue #1's footer stamp did not come back as written") for f in faults), faults)

    def test_an_issue_that_is_not_open_on_read_back_is_the_read_back_fault(self):
        fake = FakeGitLab()
        fake.state_on_create = "closed"
        _, faults, _ = self._probe(fake)
        self.assertIn("read-back: issue #1 is 'closed', not opened", faults)

    def test_a_close_the_grader_cannot_read_back_is_the_reset_read_back_fault(self):
        # The ledger token's reads fail: the first read-back and the one after the close both say so,
        # and the probe still retires its issue in between.
        fake = FakeGitLab(fail={("GET", "/issues/1")})
        iid, faults, _ = self._probe(fake)
        self.assertEqual(iid, 1)
        self.assertTrue(any(f.startswith("read-back: the ledger token could not read issue #1") for f in faults), faults)
        self.assertTrue(any(f.startswith("reset read-back: the ledger token could not read issue #1 after the close") for f in faults), faults)
        self.assertEqual(fake.detail[1]["state"], "closed")

    def test_a_close_without_the_reset_marker_is_the_reset_read_back_fault(self):
        fake = FakeGitLab()
        fake.unmarked_notes = True
        _, faults, _ = self._probe(fake)
        self.assertEqual(faults, ["reset read-back: issue #1 carries no note opening with the reset marker"])

    def test_a_listing_the_reset_cannot_make_is_the_reset_fault(self):
        # The reset's own listing fails after the create: named as the reset step, the issue
        # said to stay open until the next lease, no traceback out of the probe.
        fake = FakeGitLab(fail={("GET", "/issues")})
        iid, faults, _ = self._probe(fake)
        self.assertEqual(iid, 1)
        self.assertEqual(len([f for f in faults if f.startswith("reset: issue #1 could not be listed or closed in gke-agentic/kube-agents-evals-2-infra")]), 1, faults)
        self.assertIn("stays open until the next lease", faults[-1])

    def test_a_reset_that_cannot_close_is_the_reset_fault(self):
        fake = FakeGitLab(fail={("PUT", "/issues/1")})
        iid, faults, _ = self._probe(fake)
        self.assertEqual(iid, 1)
        self.assertIn("reset: 1 probe ledger(s) did not close in gke-agentic/kube-agents-evals-2-infra", faults)
        self.assertIn("reset read-back: issue #1 is not closed after the reset", faults)

    def test_the_wrong_project_is_refused_before_any_call(self):
        fake = FakeGitLab()
        with self.assertRaises(gitlab.ResetError):
            self._probe(fake, path="gke-agentic/kube-agents-evals-9-infra")
        self.assertEqual(fake.calls, [])

    def test_the_cli_takes_both_tokens_from_the_environment(self):
        fake = FakeGitLab()
        argv = ["--path", PATH, "--project", PROJECT, "--build", "7"]
        err = io.StringIO()
        with mock.patch.dict(os.environ, {gitlab.PROBE_TOKEN_ENV: "", gitlab.PROBE_LEDGER_TOKEN_ENV: ""}), redirect_stderr(err):
            self.assertEqual(gitlab.probe_ledger_main(argv), 2)
        self.assertIn("GITLAB_PROBE_LEDGER_TOKEN", err.getvalue())
        out = io.StringIO()
        with mock.patch.dict(os.environ, {gitlab.PROBE_TOKEN_ENV: "agent-tok", gitlab.PROBE_LEDGER_TOKEN_ENV: "ledger-tok"}), mock.patch.object(gitlab, "api", fake), mock.patch.object(gitlab, "pause", lambda _s: None), redirect_stdout(out):
            self.assertEqual(gitlab.probe_ledger_main(argv), 0)
        self.assertIn("issue #1 opened as the agent, read back with the grader's token, closed by the reset in gke-agentic/kube-agents-evals-2-infra", out.getvalue())
        self.assertEqual(fake.tokens[0], "agent-tok")

    def test_the_cli_names_every_fault_and_exits_1(self):
        fake = FakeGitLab(fail={("PUT", "/issues/1")})
        err = io.StringIO()
        with mock.patch.dict(os.environ, {gitlab.PROBE_TOKEN_ENV: "agent-tok", gitlab.PROBE_LEDGER_TOKEN_ENV: "ledger-tok"}), mock.patch.object(gitlab, "api", fake), mock.patch.object(gitlab, "pause", lambda _s: None), redirect_stdout(io.StringIO()), redirect_stderr(err):
            self.assertEqual(gitlab.probe_ledger_main(["--path", PATH, "--project", PROJECT, "--build", "7"]), 1)
        self.assertIn("reset: 1 probe ledger(s) did not close", err.getvalue())


def _listings(fake):
    """How many times each of the two listings was read."""
    counts = {"merge_requests": 0, "branches": 0}
    for method, path, _ in fake.calls:
        bare = path.split("?")[0]
        if method == "GET" and bare.endswith("/merge_requests"):
            counts["merge_requests"] += 1
        if method == "GET" and bare.endswith("/repository/branches"):
            counts["branches"] += 1
    return counts


class MergeRequestResetTest(unittest.TestCase):
    def _reset(self, fake, dry_run=False):
        record = gitlab.empty_record()
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(gitlab, "api", fake), mock.patch.object(gitlab, "pause", lambda s: None), redirect_stdout(out), redirect_stderr(err):
            gitlab.reset_merge_requests(PATH, PROJECT, "b", "lease", "tok", dry_run, record)
        return record, out.getvalue(), err.getvalue(), fake

    def test_the_record_shape_is_the_github_resets(self):
        github = pulls.new_record(PATH, PROJECT, "b", "lease", False)
        self.assertEqual(set(gitlab.empty_record()), set(github) - {"schema_version", "forge", "repo", "project", "build", "scope", "dry_run", "started_at", "error"})

    def test_the_bots_merge_requests_close_and_every_branch_but_the_default_goes(self):
        fake = FakeGitLab(
            mrs=[mr(1), mr(2, labels=["audit:remediation"]), mr(3, author="human", source="human/work")],
            branches=["main", "platform-agent/fix", "human/work", "stray"],
        )
        record, out, _, fake = self._reset(fake)
        self.assertEqual(record["forge"], "gitlab")
        self.assertEqual(record["open_before"], 2)
        self.assertEqual(record["kept_open"], [3])
        self.assertEqual(record["labelled"], [2])
        self.assertEqual(record["closed"], [1, 2])
        self.assertEqual(record["kept_branches"], ["human/work"])
        self.assertEqual(sorted(record["deleted"]), ["platform-agent/fix", "stray"])
        self.assertTrue(record["clean"])
        self.assertEqual(record["open_after"], 0)
        self.assertEqual(record["branches_after"], 0)
        self.assertRegex(record["finished_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        writes = [(m, p.rsplit("/", 1)[1], b) for m, p, b in fake.calls if m != "GET"]
        # The audit's label goes on before its close, never after.
        self.assertEqual(writes[1], ("PUT", "2", {"add_labels": "audit:stale-closed"}))
        self.assertEqual(writes[2], ("PUT", "2", {"state_event": "close"}))
        self.assertIn("!3 left open, not the agent's (human/work)", out)
        # A write happened, so the read-back ran: both listings twice.
        self.assertEqual(_listings(fake), {"merge_requests": 2, "branches": 2})

    def test_a_project_with_nothing_to_close_or_delete_is_not_read_back(self):
        # The sweep's common case across the pool: nothing of the bot's, so
        # the second pair of listings would repeat the first for the same
        # answer, and across 30+ free projects those repeats are what tripped
        # gitlab.com's burst limit (kube-agents#5215).
        fake = FakeGitLab(mrs=[mr(3, author="human", source="human/work")], branches=["main", "human/work"])
        record, out, _, fake = self._reset(fake)
        self.assertEqual([m for m, _, _ in fake.calls if m != "GET"], [])
        self.assertEqual(_listings(fake), {"merge_requests": 1, "branches": 1})
        self.assertEqual((record["open_after"], record["branches_after"], record["clean"]), (0, 0, True))
        self.assertEqual((record["kept_open"], record["kept_branches"]), ([3], ["human/work"]))
        self.assertRegex(record["finished_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertIn("0 agent merge request(s) and 0 branch(es) remain", out)

    def test_a_write_that_failed_is_still_read_back(self):
        # Attempted is what counts, not succeeded: a refused close leaves the
        # project in a state only a read-back can report.
        fake = FakeGitLab(mrs=[mr(1)], branches=["main"], fail=(("PUT", "/merge_requests/1"),))
        record, _, _, fake = self._reset(fake)
        self.assertEqual((record["closed"], record["unclosed"]), ([], [1]))
        self.assertEqual(_listings(fake), {"merge_requests": 2, "branches": 2})
        self.assertEqual((record["open_after"], record["clean"]), (1, False))

    def test_the_bot_is_whoever_the_token_belongs_to(self):
        # A renamed or replaced bot account is followed, as the GitHub sweep
        # follows the App's slug, rather than matched against a literal.
        fake = FakeGitLab(mrs=[mr(1, author="eval-bot-2"), mr(2, author=BOT)], branches=["main"], login="eval-bot-2")
        record, _, _, fake = self._reset(fake)
        self.assertEqual(record["closed"], [1])
        self.assertEqual(record["kept_open"], [2])
        self.assertIn(("GET", "/user", None), fake.calls)

    def test_a_refusal_still_records_the_forge(self):
        record = gitlab.empty_record()
        with self.assertRaises(gitlab.ResetError):
            gitlab.reset_merge_requests("gke-agentic/other-infra", PROJECT, "b", "s", "tok", False, record)
        self.assertEqual(record["forge"], "gitlab")

    def test_a_fork_source_is_not_the_agents_and_keeps_no_branch_here(self):
        fake = FakeGitLab(mrs=[mr(1, source_project=999, source="main")], branches=["main"])
        record, _, _, _ = self._reset(fake)
        self.assertEqual(record["kept_open"], [1])
        self.assertEqual(record["closed"], [])
        self.assertTrue(record["clean"])

    def test_a_refused_close_keeps_its_branch_and_is_not_clean(self):
        fake = FakeGitLab(mrs=[mr(1, source="keep-me")], branches=["main", "keep-me"], fail={("PUT", "/merge_requests/1")})
        record, _, err, _ = self._reset(fake)
        self.assertEqual(record["unclosed"], [1])
        self.assertEqual(record["kept_branches"], ["keep-me"])
        self.assertFalse(record["clean"])
        self.assertIn("!1 did not close", err)

    def test_a_branch_already_gone_is_not_a_fault(self):
        fake = FakeGitLab(branches=["main", "ghost"])
        # The listing names it; the delete finds it gone (404) and moves on.
        original = fake.__call__

        def racing(method, path, token, body=None, host=gitlab.DEFAULT_HOST):
            if method == "DELETE":
                fake.branches = ["main"]
            return original(method, path, token, body, host)

        record, _, _, _ = self._reset(racing)
        self.assertEqual(record["deleted"], ["ghost"])
        self.assertTrue(record["clean"])

    def test_a_listing_that_lags_a_delete_does_not_read_as_a_branch_left_behind(self):
        """gitlab.com keeps a deleted branch in the branch listing for ~24 s
        (measured 2026-10-09 on kube-agents-evals-13-infra) while the
        single-branch read says 404 at once. The first live GitLab run
        (build 2108585203671764992) refused two repetitions on exactly that:
        the reset deleted the branch, listed it again, and read "1 remain"."""
        fake = FakeGitLab(mrs=[mr(1, source="platform-agent/fix")], branches=["main", "platform-agent/fix"])
        original = fake.__call__

        def lagging(method, path, token, body=None, host=gitlab.DEFAULT_HOST):
            result = original(method, path, token, body, host)
            if method == "DELETE":
                fake.listed = ["main", "platform-agent/fix"]  # the listing keeps it; existence does not
            return result

        record, out, _, _ = self._reset(lagging)
        self.assertEqual(record["deleted"], ["platform-agent/fix"])
        self.assertEqual(record["branches_after"], 0)
        self.assertTrue(record["clean"])
        # The next reset, seconds later, still sees the stale name in the
        # listing: it is reported as gone, not deleted again, and not counted.
        fake.listed = ["main", "platform-agent/fix"]
        record, out, _, _ = self._reset(fake)
        self.assertIn("branch platform-agent/fix is listed but already gone", out)
        self.assertEqual(record["deleted"], [])
        self.assertEqual((record["branches_before"], record["branches_after"], record["clean"]), (0, 0, True))

    def test_dry_run_lists_and_writes_nothing(self):
        fake = FakeGitLab(mrs=[mr(1)], branches=["main", "platform-agent/fix"])
        record, out, _, fake = self._reset(fake, dry_run=True)
        self.assertEqual([m for m, _, _ in fake.calls if m != "GET"], [])
        self.assertFalse(record["clean"])
        self.assertIn("would close 1 merge request(s) and delete 1 branch(es)", out)


class RetryTest(unittest.TestCase):
    """Transient answers are tried again as the GitHub pulls reset does; a
    request's own fault is not."""

    def _call(self, answers):
        pauses = []
        api = mock.Mock(side_effect=answers)
        with mock.patch.object(gitlab, "api", api), mock.patch.object(gitlab, "pause", pauses.append), redirect_stderr(io.StringIO()):
            try:
                result = gitlab.call("GET", "/x", "tok")
            except Exception as exc:  # noqa: BLE001 - the test reads what escaped
                result = exc
        return result, api.call_count, pauses

    def _http(self, code, headers=None):
        return urllib.error.HTTPError("/x", code, "x", headers or {}, io.BytesIO(b""))

    def test_a_503_then_an_answer_costs_one_pause(self):
        result, calls, pauses = self._call([self._http(503), {"ok": True}])
        self.assertEqual((result, calls, pauses), ({"ok": True}, 2, [2]))

    def test_a_429_waits_what_retry_after_asks_capped(self):
        _, _, pauses = self._call([self._http(429, {"Retry-After": "5"}), {}])
        self.assertEqual(pauses, [5.0])
        _, _, pauses = self._call([self._http(429, {"Retry-After": "9999"}), {}])
        self.assertEqual(pauses, [float(gitlab.RETRY_AFTER_MAX_SECONDS)])

    def test_a_429_is_waited_out_three_times_and_the_fourth_is_rate_limited(self):
        # The sweep's failure in kube-agents#5215: a second 429 on one request
        # ended the run. Now each is waited out and the call goes on.
        self.assertEqual(gitlab.RATE_LIMIT_WAITS, 3)
        result, calls, pauses = self._call([self._http(429, {"Retry-After": "3"})] * 3 + [{"ok": True}])
        self.assertEqual((result, calls, pauses), ({"ok": True}, 4, [3.0, 3.0, 3.0]))
        result, calls, pauses = self._call([self._http(429, {"Retry-After": "3"})] * 4)
        self.assertIsInstance(result, gitlab.RateLimited)
        self.assertEqual((calls, pauses), (4, [3.0, 3.0, 3.0]))
        self.assertIn("HTTP 429 on /x 4 times over", str(result))

    def test_a_429_costs_none_of_the_transient_attempts(self):
        # The two counts are separate: a 429 between two 5xx neither ends the
        # call nor spends a 5xx attempt, and a 429 after the last 5xx attempt
        # is still waited out.
        result, calls, pauses = self._call([self._http(503), self._http(429, {"Retry-After": "1"}), self._http(503), self._http(429, {"Retry-After": "1"}), {"ok": True}])
        self.assertEqual((result, calls, pauses), ({"ok": True}, 5, [2, 1.0, 8, 1.0]))
        result, calls, pauses = self._call([self._http(503), self._http(503), self._http(429, {"Retry-After": "1"}), {"ok": True}])
        self.assertEqual((result, calls, pauses), ({"ok": True}, 4, [2, 8, 1.0]))
        # And a 5xx after the waits does not inherit them: the third 5xx raises as before.
        result, calls, _ = self._call([self._http(429, {"Retry-After": "1"}), self._http(503), self._http(503), self._http(503)])
        self.assertIsInstance(result, urllib.error.HTTPError)
        self.assertEqual((result.code, calls), (503, 4))

    def test_a_write_loop_lets_rate_limited_through(self):
        fake = FakeGitLab(mrs=[mr(1), mr(2)], branches=["main"])
        original = fake.__call__

        def limited(method, path, token, body=None, host=gitlab.DEFAULT_HOST):
            if method == "PUT":
                raise urllib.error.HTTPError(path, 429, "x", {"Retry-After": "1"}, io.BytesIO(b""))
            return original(method, path, token, body, host)

        with mock.patch.object(gitlab, "api", limited), mock.patch.object(gitlab, "pause", lambda s: None), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaises(gitlab.RateLimited):
                gitlab.reset_merge_requests(PATH, PROJECT, "b", "s", "tok", False, gitlab.empty_record())

    def test_a_dropped_connection_is_retried_twice_then_raised(self):
        result, calls, pauses = self._call([OSError("reset"), OSError("reset"), OSError("reset")])
        self.assertIsInstance(result, OSError)
        self.assertEqual((calls, pauses), (3, [2, 8]))

    def test_a_404_is_the_requests_fault_and_not_retried(self):
        result, calls, pauses = self._call([self._http(404)])
        self.assertIsInstance(result, urllib.error.HTTPError)
        self.assertEqual((calls, pauses), (1, []))

    def test_the_record_timestamp_format_is_the_github_resets(self):
        self.assertEqual(gitlab.ISO_UTC_FORMAT, pulls.ISO_UTC_FORMAT)


class _FakeClock:
    """A monotonic clock that only moves when something sleeps on it, or the test says."""

    def __init__(self):
        self.now = 1000.0
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(round(seconds, 6))
        self.now += seconds


class PacingTest(unittest.TestCase):
    """Every call starts REQUEST_SPACING_SECONDS after the previous one, which
    holds one process under gitlab.com's 100-a-minute Free-plan burst limit
    (kube-agents#5215)."""

    def test_the_spacing_stays_under_the_burst_limit(self):
        # 60 s / 100 requests = 0.6 s is the floor; the margin is for the
        # agent and the eval lane, which share the bot's allowance.
        self.assertGreaterEqual(gitlab.REQUEST_SPACING_SECONDS, 0.6)
        self.assertLess(60 / gitlab.REQUEST_SPACING_SECONDS, 100)

    def test_back_to_back_calls_are_spaced_and_a_late_one_is_not_held(self):
        clock = _FakeClock()
        api = mock.Mock(return_value={})
        with mock.patch.object(gitlab, "pacer", gitlab.Pacer(0.7, clock=clock, sleep=clock.sleep)), mock.patch.object(gitlab, "api", api):
            gitlab.call("GET", "/a", "tok")  # the first call waits for nothing
            gitlab.call("GET", "/b", "tok")
            clock.now += 0.2
            gitlab.call("GET", "/c", "tok")  # 0.2 s after /b started: held the other 0.5
            clock.now += 5
            gitlab.call("GET", "/d", "tok")  # well after /c: not held
        self.assertEqual(clock.slept, [0.7, 0.5])
        self.assertEqual(api.call_count, 4)

    def test_a_retry_is_paced_too(self):
        clock = _FakeClock()
        api = mock.Mock(side_effect=[urllib.error.HTTPError("/x", 503, "x", {}, io.BytesIO(b"")), {}])
        pauses = []
        with mock.patch.object(gitlab, "pacer", gitlab.Pacer(0.7, clock=clock, sleep=clock.sleep)), mock.patch.object(gitlab, "api", api), \
                mock.patch.object(gitlab, "pause", pauses.append), redirect_stderr(io.StringIO()):
            gitlab.call("GET", "/x", "tok")
        # The retry wait is the pause seam's (and does not move this clock), so
        # the second attempt is held the full spacing by the pacer.
        self.assertEqual((pauses, clock.slept), ([2], [0.7]))

    def test_the_pacer_is_one_per_process_and_every_call_goes_through_it(self):
        # One user's allowance, so one pacer: the listings, the token lookup
        # and the user lookup all start through the same instance.
        self.assertIsInstance(gitlab.pacer, gitlab.Pacer)
        clock = _FakeClock()
        fake = FakeGitLab(mrs=[], branches=["main"])
        with mock.patch.object(gitlab, "pacer", gitlab.Pacer(0.7, clock=clock, sleep=clock.sleep)), mock.patch.object(gitlab, "api", fake), redirect_stdout(io.StringIO()):
            gitlab.reset_merge_requests(PATH, PROJECT, "b", "s", "tok", False, gitlab.empty_record())
            gitlab.token_expiry("tok", today=datetime.date(2026, 10, 6))
        self.assertEqual(len(clock.slept), len(fake.calls) - 1)
        self.assertTrue(all(s == 0.7 for s in clock.slept))


class TokenExpiryTest(unittest.TestCase):
    def _entry(self, expires, today=datetime.date(2026, 10, 6), active=True, revoked=False):
        fake = mock.Mock(return_value={"name": "pool-agent", "scopes": ["write_repository", "api"], "expires_at": expires, "active": active, "revoked": revoked})
        with mock.patch.object(gitlab, "api", fake):
            return gitlab.token_expiry("tok", today=today)

    def test_a_year_out_is_quiet(self):
        entry = self._entry("2027-10-05")
        self.assertEqual(entry["days_left"], 364)
        self.assertFalse(entry["warn"])
        self.assertEqual(entry["scopes"], ["api", "write_repository"])
        self.assertIsNone(gitlab.expiry_message(entry, "kube-agents-prow/gitlab-agent-token"))

    def test_thirty_days_out_warns_and_seven_is_urgent(self):
        warn = self._entry("2026-11-05")
        self.assertTrue(warn["warn"])
        self.assertFalse(warn["urgent"])
        self.assertIn("in 30 day(s): rotate it soon, with overlap", gitlab.expiry_message(warn, "s"))
        urgent = self._entry("2026-10-10")
        self.assertTrue(urgent["urgent"])
        self.assertIn("rotate it urgently", gitlab.expiry_message(urgent, "s"))

    def test_a_revoked_token_is_named(self):
        entry = self._entry("2027-10-05", revoked=True)
        self.assertIn("is not active", gitlab.expiry_message(entry, "s"))

    def test_a_token_without_an_expiry_is_a_fault(self):
        with mock.patch.object(gitlab, "api", mock.Mock(return_value={"name": "x"})):
            with self.assertRaises(gitlab.ResetError):
                gitlab.token_expiry("tok")


class ResetDispatchTest(unittest.TestCase):
    """`--forge gitlab` on the two reset helpers reaches the GitLab module and
    nothing of the GitHub path; the default is GitHub, unchanged."""

    def _main(self, module, argv, env):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False), redirect_stdout(out), redirect_stderr(err):
            code = module.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_the_ledger_reset_dispatches_to_gitlab(self):
        fake = FakeGitLab(issues=[issue(1)])
        with mock.patch.object(gitlab, "api", fake), mock.patch.object(ledgers, "api", mock.Mock(side_effect=AssertionError("GitHub was called"))):
            code, out, _ = self._main(ledgers, ["--repo", PATH, "--project", PROJECT, "--build", "b", "--forge", "gitlab"], {"LEDGER_RESET_TOKEN": "tok"})
        self.assertEqual(code, 0)
        self.assertIn("closed 1 open ledger(s)", out)

    def test_the_pull_reset_dispatches_to_gitlab_and_records_the_forge(self):
        fake = FakeGitLab(mrs=[mr(1)], branches=["main", "platform-agent/fix"])
        with tempfile.TemporaryDirectory() as tmp:
            record = pathlib.Path(tmp) / "r.json"
            with mock.patch.object(gitlab, "api", fake), mock.patch.object(gitlab, "pause", lambda s: None), mock.patch.object(ledgers, "api", mock.Mock(side_effect=AssertionError("GitHub was called"))):
                code, out, _ = self._main(pulls, ["--repo", PATH, "--project", PROJECT, "--build", "b", "--forge", "gitlab", "--record", str(record)], {"AGENT_PULLS_RESET_TOKEN": "tok"})
            document = json.loads(record.read_text())
        self.assertEqual(code, 0)
        self.assertEqual(document["forge"], "gitlab")
        self.assertTrue(document["clean"])
        self.assertEqual(document["closed"], [1])

    def test_the_github_default_records_github(self):
        self.assertEqual(pulls.new_record(PATH, PROJECT, "b", "s", False)["forge"], "github")

    def test_a_refusal_is_an_error_line_when_the_ledger_reset_runs_as_a_script(self):
        # As a script the module is __main__, and the GitLab module's import of
        # it by name is a second copy with a ResetError of its own; the guard's
        # refusal has to come out as ERROR and exit 2 all the same. No network:
        # the project guard refuses before any call.
        proc = subprocess.run(
            [sys.executable, str(HACK / "ci_reset_audit_ledgers.py"), "--forge", "gitlab", "--repo", "gke-agentic/other-infra", "--project", PROJECT, "--build", "b"],
            capture_output=True, text=True, env={**os.environ, "LEDGER_RESET_TOKEN": "tok"}, check=False,
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("ERROR: gke-agentic/other-infra is not the GitLab project of the leased project", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_a_rate_limit_is_an_error_line_in_both_resets(self):
        limited = mock.Mock(side_effect=urllib.error.HTTPError("/x", 429, "x", {"Retry-After": "1"}, io.BytesIO(b"")))
        with mock.patch.object(gitlab, "api", limited), mock.patch.object(gitlab, "pause", lambda s: None):
            code, _, err = self._main(ledgers, ["--repo", PATH, "--project", PROJECT, "--build", "b", "--forge", "gitlab"], {"LEDGER_RESET_TOKEN": "tok"})
        self.assertEqual(code, 1)
        self.assertIn("ERROR: GitLab answered HTTP 429 on", err)
        with tempfile.TemporaryDirectory() as tmp:
            record = pathlib.Path(tmp) / "r.json"
            with mock.patch.object(gitlab, "api", limited), mock.patch.object(gitlab, "pause", lambda s: None):
                code, _, err = self._main(pulls, ["--repo", PATH, "--project", PROJECT, "--build", "b", "--forge", "gitlab", "--record", str(record)], {"AGENT_PULLS_RESET_TOKEN": "tok"})
            document = json.loads(record.read_text())
        self.assertEqual(code, 1)
        self.assertIn("HTTP 429 on", document["error"])
        self.assertFalse(document["clean"])

    def test_a_read_cut_short_three_times_is_an_error_line_in_the_ledger_reset(self):
        import http.client

        cut = mock.Mock(side_effect=http.client.IncompleteRead(b""))
        with mock.patch.object(gitlab, "api", cut), mock.patch.object(gitlab, "pause", lambda s: None):
            code, _, err = self._main(ledgers, ["--repo", PATH, "--project", PROJECT, "--build", "b", "--forge", "gitlab"], {"LEDGER_RESET_TOKEN": "tok"})
        self.assertEqual(code, 1)
        self.assertIn("ERROR: could not reach gitlab.com (IncompleteRead", err)

    def test_an_unreachable_gitlab_names_gitlab(self):
        boom = mock.Mock(side_effect=OSError("connection refused"))
        with mock.patch.object(gitlab, "api", boom), mock.patch.object(gitlab, "pause", lambda s: None):
            code, _, err = self._main(ledgers, ["--repo", PATH, "--project", PROJECT, "--build", "b", "--forge", "gitlab"], {"LEDGER_RESET_TOKEN": "tok"})
        self.assertEqual(code, 1)
        self.assertIn("could not reach gitlab.com", err)


def _fake_expiry(token, items):
    """A gitlab_token_expiry stand-in that fills the caller's entries list as the real one does."""

    def expiry(runner, today=None, entries=None):
        if entries is not None:
            entries.extend(items)
        return token, list(items)

    return expiry


def _runner(stdout=b"glpat-fake", code=0, stderr=b""):
    """A subprocess.run stand-in that records argv and answers gcloud."""
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, code, stdout=stdout, stderr=stderr)

    run.calls = calls
    return run


class PrivateCaTest(unittest.TestCase):
    """A self-managed instance's CA (kube-agents#3682): api() verifies with it
    when configured or named in the environment, the system store otherwise,
    and a CA that does not load is a refusal naming the file."""

    def setUp(self):
        gitlab.configure_ca(None)
        self.addCleanup(gitlab.configure_ca, None)

    def test_no_ca_means_the_system_store(self):
        with mock.patch.dict(os.environ, {gitlab.CA_FILE_ENV: ""}):
            self.assertIsNone(gitlab.ssl_context())

    def test_a_configured_or_named_ca_builds_a_verifying_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            ca = pathlib.Path(tmp) / "ca.crt"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", str(pathlib.Path(tmp) / "ca.key"), "-out", str(ca), "-days", "1", "-subj", "/CN=test-ca"], check=True, capture_output=True)
            gitlab.configure_ca(str(ca))
            context = gitlab.ssl_context()
            self.assertIsNotNone(context)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            gitlab.configure_ca(None)
            with mock.patch.dict(os.environ, {gitlab.CA_FILE_ENV: str(ca)}):
                self.assertIsNotNone(gitlab.ssl_context())

    def test_a_ca_that_does_not_load_is_a_refusal_naming_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = pathlib.Path(tmp) / "ca.crt"
            bad.write_text("not a certificate\n")
            gitlab.configure_ca(str(bad))
            with self.assertRaises(gitlab.ResetError) as caught:
                gitlab.ssl_context()
            self.assertIn(str(bad), str(caught.exception))
            gitlab.configure_ca(str(pathlib.Path(tmp) / "missing.crt"))
            with self.assertRaises(gitlab.ResetError):
                gitlab.ssl_context()

    def test_api_hands_the_context_to_urlopen(self):
        seen = {}

        class _Resp:
            status = 200
            def read(self): return b"{}"
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def fake_urlopen(request, timeout=None, context=None):
            seen["context"] = context
            seen["url"] = request.full_url
            return _Resp()

        sentinel = ssl.create_default_context()
        with mock.patch.object(gitlab, "ssl_context", lambda: sentinel), mock.patch.object(gitlab.urllib.request, "urlopen", fake_urlopen):
            gitlab.api("GET", "/version", "tok", host="gitlab.eval.internal")
        self.assertIs(seen["context"], sentinel)
        self.assertEqual(seen["url"], "https://gitlab.eval.internal/api/v4/version")


class SelfManagedDispatchTest(unittest.TestCase):
    """`--host` and `--ca-file` on the two reset helpers reach the GitLab
    module: the host is where the calls go, the CA is configured before them,
    and neither flag means anything under --forge github."""

    def test_the_ledger_reset_passes_the_host_and_configures_the_ca(self):
        seen = {}
        def fake_reset(path, project, build, token, audit, dry_run, host=gitlab.DEFAULT_HOST, **kw):
            seen.update(path=path, host=host, ca=gitlab._ca_file); return 0
        with mock.patch.object(gitlab, "reset_ledgers", fake_reset), mock.patch.dict(os.environ, {"LEDGER_RESET_TOKEN": "tok"}), redirect_stdout(io.StringIO()):
            code = ledgers.main(["--repo", PATH, "--project", PROJECT, "--build", "b", "--forge", "gitlab", "--host", "gitlab.eval.internal", "--ca-file", "/tmp/eval-forge/ca.crt"])
        gitlab.configure_ca(None)
        self.assertEqual(code, 0)
        self.assertEqual((seen["path"], seen["host"], seen["ca"]), (PATH, "gitlab.eval.internal", "/tmp/eval-forge/ca.crt"))

    def test_the_pulls_reset_passes_the_host_and_configures_the_ca(self):
        seen = {}
        def fake_reset(path, project, build, scope, token, dry_run, record, host=gitlab.DEFAULT_HOST, **kw):
            seen.update(path=path, host=host, ca=gitlab._ca_file); record["clean"] = True; return record
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(gitlab, "reset_merge_requests", fake_reset), mock.patch.dict(os.environ, {"AGENT_PULLS_RESET_TOKEN": "tok"}), redirect_stdout(io.StringIO()):
            code = pulls.main(["--repo", PATH, "--project", PROJECT, "--build", "b", "--forge", "gitlab", "--host", "gitlab.eval.internal", "--ca-file", "/tmp/eval-forge/ca.crt", "--record", f"{tmp}/r.json"])
        gitlab.configure_ca(None)
        self.assertEqual(code, 0)
        self.assertEqual((seen["path"], seen["host"], seen["ca"]), (PATH, "gitlab.eval.internal", "/tmp/eval-forge/ca.crt"))

    def test_the_default_host_stays_gitlab_com_without_the_flag(self):
        seen = {}
        def fake_reset(path, project, build, token, audit, dry_run, host=gitlab.DEFAULT_HOST, **kw):
            seen["host"] = host; return 0
        with mock.patch.object(gitlab, "reset_ledgers", fake_reset), mock.patch.dict(os.environ, {"LEDGER_RESET_TOKEN": "tok"}), redirect_stdout(io.StringIO()):
            ledgers.main(["--repo", PATH, "--project", PROJECT, "--build", "b", "--forge", "gitlab"])
        self.assertEqual(seen["host"], "gitlab.com")

    def test_the_flags_are_refused_under_github(self):
        for module, env in ((ledgers, "LEDGER_RESET_TOKEN"), (pulls, "AGENT_PULLS_RESET_TOKEN")):
            with self.subTest(module=module.__name__), mock.patch.dict(os.environ, {env: "tok"}), redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as exited:
                    module.main(["--repo", "o/r", "--project", PROJECT, "--build", "b", "--host", "ghes.eval.internal"])
                self.assertEqual(exited.exception.code, 2)
                self.assertIn("--forge gitlab only", err.getvalue())


class SweepGitLabPassTest(unittest.TestCase):
    def test_the_gitlab_mapping_is_read_from_the_deploy_script(self):
        mapping = sweeper.pool_repos(CI_DEPLOY, sweeper.GITLAB_MAPPING_FUNCTION)
        self.assertEqual(mapping[PROJECT], PATH)
        self.assertEqual(len(mapping), len(sweeper.pool_repos(CI_DEPLOY)))

    def test_the_token_is_read_through_gcloud_and_never_an_argument(self):
        run = _runner(stdout=b"glpat-fake\n")
        token = sweeper.gitlab_secret(sweeper.GITLAB_AGENT_SECRET, run)
        self.assertEqual(token, "glpat-fake")
        self.assertEqual(run.calls[0][:5], ["gcloud", "secrets", "versions", "access", "latest"])
        self.assertIn("--project=kube-agents-prow", run.calls[0])
        self.assertNotIn("glpat-fake", " ".join(run.calls[0]))

    def test_a_secret_that_is_not_one_line_is_refused_without_echoing_it(self):
        for value in (b"glpat-abc\nglpat-def\n", b"glpat-abc def", b"glpat-abc\x01", b"\xff\xfeg\x00l\x00"):
            with self.subTest(value=value):
                with self.assertRaises(sweeper.SweepError) as caught:
                    sweeper.gitlab_secret(sweeper.GITLAB_AGENT_SECRET, _runner(stdout=value))
                self.assertIn("not one token on one line", str(caught.exception))
                self.assertNotIn("glpat", str(caught.exception))

    def test_a_dry_run_counts_what_it_would_close(self):
        fake = FakeGitLab(mrs=[mr(1), mr(2)], branches=["main", "platform-agent/fix"])
        with mock.patch.object(gitlab, "api", fake), redirect_stdout(io.StringIO()):
            self.assertEqual(sweeper.sweep_gitlab_project(PROJECT, PATH, "tok", dry_run=True), 2)
        self.assertEqual([m for m, _, _ in fake.calls if m != "GET"], [])

    def test_a_ledger_token_read_that_drops_is_a_due_entry_too(self):
        calls = iter([
            {"name": "pool-agent", "scopes": ["api"], "expires_at": "2027-10-05", "active": True, "revoked": False},
            OSError("connection reset"), OSError("connection reset"), OSError("connection reset"),
        ])
        def api(method, path, token, body=None, host=gitlab.DEFAULT_HOST):
            answer = next(calls)
            if isinstance(answer, Exception):
                raise answer
            return answer
        entries = []
        with mock.patch.object(gitlab, "api", api), mock.patch.object(gitlab, "pause", lambda s: None), redirect_stderr(io.StringIO()):
            sweeper.gitlab_token_expiry(_runner(stdout=b"glpat-x"), today=datetime.date(2026, 10, 6), entries=entries)
        self.assertEqual([e["name"] for e in entries], ["pool-agent", "gitlab-ledger-token"])
        self.assertIn("could not be checked", entries[1]["error"])

    def test_every_failing_exit_names_a_due_token(self):
        due = {"name": "pool-agent", "secret": "kube-agents-prow/gitlab-agent-token", "expires_at": "2026-11-01", "days_left": 26, "active": True, "warn": True, "urgent": False, "scopes": ["api"]}
        for fault in (urllib.error.HTTPError("/x", 404, "Not Found", {}, io.BytesIO(b"")), OSError("gone")):
            with self.subTest(fault=type(fault).__name__), tempfile.TemporaryDirectory() as tmp, mock.patch.object(
                sweeper, "sweep_gitlab_project", mock.Mock(side_effect=fault)
            ), mock.patch.object(sweeper, "gitlab_token_expiry", _fake_expiry("glpat-fake", [due])), mock.patch.object(
                sweeper.signal, "signal"
            ), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                report = pathlib.Path(tmp) / "r.json"
                code = sweeper.main(["--forge", "gitlab", "--project", PROJECT, "--ci-deploy-script", str(CI_DEPLOY), "--report", str(report)])
                document = json.loads(report.read_text())
                self.assertEqual(code, 1)
                self.assertIn("pool-agent", document["error"])

    def test_a_read_gcloud_refuses_names_the_grant(self):
        with self.assertRaises(sweeper.SweepError) as caught:
            sweeper.gitlab_secret(sweeper.GITLAB_AGENT_SECRET, _runner(code=1, stderr=b"PERMISSION_DENIED"))
        self.assertIn("secretAccessor", str(caught.exception))

    def test_a_due_token_is_reported_not_failed_and_a_dead_one_fails_the_run(self):
        # A month of red sweeps would read as failed projects to CI health;
        # the due token is a warning line and a report entry (kube-agents#2571
        # carries it), and only a token that is dead or unchecked fails the run.
        entry = {"name": "pool-agent", "secret": "kube-agents-prow/gitlab-agent-token", "expires_at": "2026-11-01", "days_left": 26, "active": True, "warn": True, "urgent": False, "scopes": ["api"]}
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(sweeper._expiry_verdict({"gitlab_tokens": [entry]}), (0, None))
            self.assertEqual(sweeper._expiry_verdict({"gitlab_tokens": [dict(entry, days_left=3, urgent=True)]}), (0, None))
            code, error = sweeper._expiry_verdict({"gitlab_tokens": [entry, dict(entry, name="pool-ledger", active=False)]})
        self.assertEqual(code, 1)
        self.assertIn("pool-ledger", error)
        self.assertNotIn("pool-agent", error, "the due one is not in the failure")
        self.assertIn("is not active", err.getvalue())
        with redirect_stderr(io.StringIO()):
            code, error = sweeper._expiry_verdict({"gitlab_tokens": [dict(entry, active=False, error="the token in kube-agents-prow/gitlab-ledger-token no longer authenticates (HTTP 401)")]})
        self.assertEqual((code, "no longer authenticates" in error), (1, True))

    def test_the_pool_walk_under_gitlab_runs_through_main_with_the_shared_token(self):
        """`--forge gitlab --pool` as the periodic runs it: main reads the token
        pair, and _run hands the forge and the token to the pool walk."""
        seen = []

        def fake_walk(server, owner, hold_state, pool_size, visit, heartbeat=False, release_failures=None):
            visit(PROJECT)
            return [PROJECT], {}

        def fake_sweep(project, path, token, dry_run=False):
            seen.append((project, path, token))
            return 2

        report = pathlib.Path(tempfile.mkdtemp()) / "pull-sweep-gitlab.json"
        with mock.patch.object(sweeper, "gitlab_token_expiry", lambda runner, entries=None: ("glpat-pool", entries)), mock.patch.object(sweeper.boskos_pool, "walk", fake_walk), mock.patch.object(
            sweeper.boskos_pool, "reset_stranded", lambda *a: None
        ), mock.patch.object(sweeper, "sweep_gitlab_project", fake_sweep), mock.patch.object(sweeper, "sweep_repo", mock.Mock(side_effect=AssertionError("GitHub sweep was called"))), mock.patch.object(
            sweeper.signal, "signal"
        ), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc = sweeper.main(["--forge", "gitlab", "--pool", "--boskos-server", "http://boskos", "--boskos-owner", "owner", "--report", str(report)])
        self.assertEqual(rc, 0)
        self.assertEqual(seen, [(PROJECT, PATH, "glpat-pool")])
        document = json.loads(report.read_text())
        self.assertEqual((document["forge"], document["projects"], document["closed"]), ("gitlab", 1, 2))

    def test_a_hand_run_on_one_project_uses_the_shared_token_and_the_gitlab_closer(self):
        seen = {}

        def fake_sweep(project, path, token, dry_run=False):
            seen.update(project=project, path=path, token=token)
            return 2

        quiet = {"name": "a", "secret": "s", "expires_at": "2027-10-05", "days_left": 364, "active": True, "warn": False, "urgent": False, "scopes": []}
        # signal.signal is mocked as the sweep's own suite does: a real
        # handler installed here would outlive the test and change what the
        # Boskos hold does in suites that run after this one.
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(sweeper, "sweep_gitlab_project", fake_sweep), mock.patch.object(
            sweeper, "gitlab_token_expiry", _fake_expiry("glpat-fake", [quiet, quiet])
        ), mock.patch.object(sweeper, "sweep_repo", mock.Mock(side_effect=AssertionError("GitHub sweep was called"))), mock.patch.object(
            sweeper.signal, "signal"
        ), redirect_stdout(io.StringIO()):
            report = pathlib.Path(tmp) / "r.json"
            code = sweeper.main(["--forge", "gitlab", "--project", PROJECT, "--ci-deploy-script", str(CI_DEPLOY), "--report", str(report)])
            document = json.loads(report.read_text())
        self.assertEqual(code, 0)
        self.assertEqual(seen, {"project": PROJECT, "path": PATH, "token": "glpat-fake"})
        self.assertEqual(document["forge"], "gitlab")
        self.assertEqual(document["closed"], 2)
        self.assertEqual(len(document["gitlab_tokens"]), 2)

    def test_the_gitlab_report_has_its_own_file(self):
        with mock.patch.dict(os.environ, {"ARTIFACTS": "/a"}):
            self.assertEqual(sweeper.default_report_path("gitlab"), "/a/pull-sweep-gitlab.json")
            self.assertEqual(sweeper.default_report_path(), "/a/pull-sweep.json")

    def test_a_429_is_waited_out_and_the_project_is_swept(self):
        # kube-agents#5215: the burst limit's 429 is a wait, not the end of
        # the GitLab run; the project's sweep finishes and the walk goes on.
        # Two in a row on one listing: what the old rule turned into
        # RateLimited and the sweep into a skipped rest of the pool.
        fake = FakeGitLab(mrs=[mr(1)], branches=["main", "platform-agent/fix"])
        original = fake.__call__
        refused = []

        def limited_twice(method, path, token, body=None, host=gitlab.DEFAULT_HOST):
            if path.split("?")[0].endswith("/merge_requests") and len(refused) < 2:
                refused.append(path)
                raise urllib.error.HTTPError(path, 429, "x", {"Retry-After": "7"}, io.BytesIO(b""))
            return original(method, path, token, body, host)

        pauses = []
        with mock.patch.object(gitlab, "api", limited_twice), mock.patch.object(gitlab, "pause", pauses.append), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(sweeper.sweep_gitlab_project(PROJECT, PATH, "tok"), 1)
        self.assertEqual(pauses[:2], [7.0, 7.0])
        self.assertEqual(fake.mrs[0]["state"], "closed")

    def test_a_429_that_outlasts_the_waits_ends_the_run_like_the_github_pass(self):
        limited = mock.Mock(side_effect=urllib.error.HTTPError("/x", 429, "x", {"Retry-After": "1"}, io.BytesIO(b"")))
        with mock.patch.object(gitlab, "api", limited), mock.patch.object(gitlab, "pause", lambda s: None), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaises(sweeper.RateLimited):
                sweeper.sweep_gitlab_project(PROJECT, PATH, "tok")
        self.assertEqual(limited.call_count, gitlab.RATE_LIMIT_WAITS + 1)

    def test_a_termination_names_a_due_token_too(self):
        due = {"name": "pool-agent", "secret": "kube-agents-prow/gitlab-agent-token", "expires_at": "2026-11-01", "days_left": 26, "active": True, "warn": True, "urgent": False, "scopes": ["api"]}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            sweeper, "sweep_gitlab_project", mock.Mock(side_effect=sweeper.Terminated("SIGTERM"))
        ), mock.patch.object(sweeper, "gitlab_token_expiry", _fake_expiry("glpat-fake", [due])), mock.patch.object(
            sweeper.signal, "signal"
        ), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            report = pathlib.Path(tmp) / "r.json"
            code = sweeper.main(["--forge", "gitlab", "--project", PROJECT, "--ci-deploy-script", str(CI_DEPLOY), "--report", str(report)])
            document = json.loads(report.read_text())
        self.assertEqual(code, sweeper.TERMINATED_EXIT_CODE)
        self.assertIn("terminated", document["error"])
        self.assertIn("pool-agent", document["error"])

    def test_a_termination_mid_project_keeps_the_close_count(self):
        def closes_one_then_dies(path, project, build, scope, token, dry_run, record):
            record["closed"].append(7)
            raise sweeper.Terminated("SIGTERM")

        with mock.patch.object(gitlab, "reset_merge_requests", closes_one_then_dies):
            with self.assertRaises(sweeper.Terminated) as caught:
                sweeper.sweep_gitlab_project(PROJECT, PATH, "tok")
        self.assertEqual(caught.exception.closed, 1)

    def test_a_rate_limited_token_lookup_ends_the_run_naming_the_secret(self):
        limited = mock.Mock(side_effect=urllib.error.HTTPError("/self", 429, "x", {"Retry-After": "1"}, io.BytesIO(b"")))
        with mock.patch.object(gitlab, "api", limited), mock.patch.object(gitlab, "pause", lambda s: None):
            with self.assertRaises(sweeper.RateLimited) as caught:
                sweeper.gitlab_token_expiry(_runner(stdout=b"glpat-x"))
        self.assertIn("kube-agents-prow/gitlab-agent-token", str(caught.exception))
        # Through main: an ERROR line and exit "failed", not a traceback.
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            sweeper, "gitlab_token_expiry", mock.Mock(side_effect=sweeper.RateLimited("looking up the token in s: limited"))
        ), mock.patch.object(sweeper.signal, "signal"), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            report = pathlib.Path(tmp) / "r.json"
            code = sweeper.main(["--forge", "gitlab", "--project", PROJECT, "--ci-deploy-script", str(CI_DEPLOY), "--report", str(report)])
            document = json.loads(report.read_text())
        self.assertEqual(code, 1)
        self.assertIn("ERROR: looking up the token in s: limited", err.getvalue())
        self.assertEqual((document["exit"], document["ended_early"]), ("failed", "looking up the token in s: limited"))

    def test_a_token_that_is_due_is_named_even_when_a_project_failed(self):
        due = {"name": "pool-agent", "secret": "kube-agents-prow/gitlab-agent-token", "expires_at": "2026-11-01", "days_left": 26, "active": True, "warn": True, "urgent": False, "scopes": ["api"]}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            sweeper, "sweep_gitlab_project", mock.Mock(side_effect=sweeper.SweepError("left 1 branch(es): stray"))
        ), mock.patch.object(sweeper, "gitlab_token_expiry", _fake_expiry("glpat-fake", [due])), mock.patch.object(
            sweeper.signal, "signal"
        ), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            report = pathlib.Path(tmp) / "r.json"
            code = sweeper.main(["--forge", "gitlab", "--project", PROJECT, "--ci-deploy-script", str(CI_DEPLOY), "--report", str(report)])
            document = json.loads(report.read_text())
        self.assertEqual(code, 1)
        self.assertIn("left 1 branch(es): stray", document["error"])
        self.assertIn("pool-agent", document["error"])
        self.assertIn("rotate it soon", document["error"])

    def test_a_dead_agent_token_is_named_with_its_secret(self):
        dead = mock.Mock(side_effect=urllib.error.HTTPError("/self", 401, "Unauthorized", {}, io.BytesIO(b"")))
        with mock.patch.object(gitlab, "api", dead):
            with self.assertRaises(sweeper.SweepError) as caught:
                sweeper.gitlab_token_expiry(_runner(stdout=b"glpat-x"))
        self.assertIn("kube-agents-prow/gitlab-agent-token no longer authenticates (HTTP 401)", str(caught.exception))
        odd = mock.Mock(return_value={"name": "x"})
        with mock.patch.object(gitlab, "api", odd):
            with self.assertRaises(sweeper.SweepError) as caught:
                sweeper.gitlab_token_expiry(_runner(stdout=b"glpat-x"))
        self.assertIn("could not be checked", str(caught.exception))

    def test_a_dead_ledger_token_is_a_due_entry_and_the_sweep_still_runs(self):
        # The sweep needs the agent token only; a ledger token that no longer
        # authenticates is recorded as a dead entry and fails the run at the
        # end, after the walk (_expiry_verdict).
        answers = iter([
            {"name": "pool-agent", "scopes": ["api", "write_repository"], "expires_at": "2027-10-05", "active": True, "revoked": False},
            urllib.error.HTTPError("/self", 401, "Unauthorized", {}, io.BytesIO(b"")),
        ])
        def api(method, path, token, body=None, host=gitlab.DEFAULT_HOST):
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return answer
        entries = []
        with mock.patch.object(gitlab, "api", api):
            token, _ = sweeper.gitlab_token_expiry(_runner(stdout=b"glpat-x"), today=datetime.date(2026, 10, 6), entries=entries)
        self.assertEqual(token, "glpat-x")
        self.assertEqual([e["name"] for e in entries], ["pool-agent", "gitlab-ledger-token"])
        self.assertFalse(entries[1]["active"])
        self.assertIn("gitlab-ledger-token no longer authenticates", entries[1]["error"])
        # Through main, with a clean project: the walk ran, and the run fails naming the ledger token.
        swept = mock.Mock(return_value=0)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(sweeper, "sweep_gitlab_project", swept), mock.patch.object(
            sweeper, "gitlab_token_expiry", _fake_expiry("glpat-x", list(entries))
        ), mock.patch.object(sweeper.signal, "signal"), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            report = pathlib.Path(tmp) / "r.json"
            code = sweeper.main(["--forge", "gitlab", "--project", PROJECT, "--ci-deploy-script", str(CI_DEPLOY), "--report", str(report)])
            document = json.loads(report.read_text())
        self.assertEqual(code, 1)
        self.assertTrue(swept.called)
        self.assertIn("gitlab-ledger-token no longer authenticates", document["error"])
        self.assertEqual(len(document["gitlab_tokens"]), 2)

    def test_a_hand_run_listing_fault_is_recorded_as_the_projects_failure(self):
        fault = urllib.error.HTTPError("/projects/x", 404, "Not Found", {}, io.BytesIO(b""))
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            sweeper, "sweep_gitlab_project", mock.Mock(side_effect=fault)
        ), mock.patch.object(sweeper, "gitlab_token_expiry", _fake_expiry("glpat-fake", [])), mock.patch.object(
            sweeper.signal, "signal"
        ), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            report = pathlib.Path(tmp) / "r.json"
            code = sweeper.main(["--forge", "gitlab", "--project", PROJECT, "--ci-deploy-script", str(CI_DEPLOY), "--report", str(report)])
            document = json.loads(report.read_text())
        self.assertEqual(code, 1)
        self.assertEqual((document["projects"], document["failed"]), (1, 1))
        self.assertIn("404", document["outcomes"][PROJECT]["error"])

    def test_the_pool_walk_under_gitlab_sweeps_with_the_shared_token(self):
        # The mode the periodic runs: Boskos hands out projects, each is swept
        # by the GitLab closer with the pool's token, never by the GitHub one.
        seen = []

        def fake_walk(server, owner, hold_state, pool_size, visit, heartbeat=False, release_failures=None):
            for name in (PROJECT, "kube-agents-evals-3"):
                visit(name)
            return [PROJECT, "kube-agents-evals-3"], {}

        def fake_sweep(project, path, token, dry_run=False):
            seen.append((project, path, token))
            return 1

        run = {}
        with mock.patch.object(sweeper.boskos_pool, "walk", fake_walk), mock.patch.object(sweeper.boskos_pool, "reset_stranded", lambda *a: None), mock.patch.object(
            sweeper, "sweep_gitlab_project", fake_sweep
        ), mock.patch.object(sweeper, "sweep_repo", mock.Mock(side_effect=AssertionError("GitHub sweep was called"))), redirect_stdout(io.StringIO()):
            closed, failures, unmapped = sweeper.sweep_pool("http://boskos", "owner", "app", sweeper.pool_repos(CI_DEPLOY, sweeper.GITLAB_MAPPING_FUNCTION), report=run, forge="gitlab", gitlab_token="glpat-pool")
        self.assertEqual(seen, [(PROJECT, PATH, "glpat-pool"), ("kube-agents-evals-3", "gke-agentic/kube-agents-evals-3-infra", "glpat-pool")])
        self.assertEqual((closed, failures, unmapped), ({PROJECT: 1, "kube-agents-evals-3": 1}, {}, []))

    def test_a_project_the_module_refuses_is_the_projects_failure_not_the_runs(self):
        # A lookup without a default branch (an empty project) is a ResetError
        # inside the module; the sweep reports it like any other project fault
        # and the walk goes on, rather than a traceback that abandons the pool.
        empty = mock.Mock(return_value={"id": 1, "default_branch": None, "username": BOT})
        with mock.patch.object(gitlab, "api", empty), redirect_stdout(io.StringIO()):
            with self.assertRaises(sweeper.SweepError) as caught:
                sweeper.sweep_gitlab_project(PROJECT, PATH, "tok")
        self.assertIn("without an id and a default branch", str(caught.exception))

    def test_a_clean_project_sweep_returns_the_count_and_a_dirty_one_raises(self):
        fake = FakeGitLab(mrs=[mr(1)], branches=["main", "platform-agent/fix"])
        with mock.patch.object(gitlab, "api", fake), mock.patch.object(gitlab, "pause", lambda s: None), redirect_stdout(io.StringIO()):
            self.assertEqual(sweeper.sweep_gitlab_project(PROJECT, PATH, "tok"), 1)
        dirty = FakeGitLab(mrs=[mr(1)], branches=["main", "platform-agent/fix"], fail={("PUT", "/merge_requests/1")})
        with mock.patch.object(gitlab, "api", dirty), mock.patch.object(gitlab, "pause", lambda s: None), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaises(sweeper.SweepError) as caught:
                sweeper.sweep_gitlab_project(PROJECT, PATH, "tok")
        self.assertIn("left 1 merge request(s) open: !1", str(caught.exception))


# --- the eval script ------------------------------------------------------------


def lifted(name):
    src = SCRIPT.read_text(encoding="utf-8")
    match = re.search(rf"^{name}\(\) \{{.*?^\}}$", src, re.DOTALL | re.MULTILINE)
    assert match, f"{name}() not found in {SCRIPT}"
    return match.group(0)


def lifted_line(pattern):
    match = re.search(pattern, SCRIPT.read_text(encoding="utf-8"), re.MULTILINE)
    assert match, pattern
    return match.group(0)


def lifted_forge_setup():
    """The eval script's forge block as it ships: the lifted table, the kind,
    host and self-managed flag, the CA rule, the GitLab constants and the
    helper arguments. From `eval_forge_profile() {` through the `fi` that
    closes the helper-argument block; SCRIPT_DIR must point at a directory
    holding ci-deploy.sh when it runs."""
    src = SCRIPT.read_text(encoding="utf-8")
    start = src.index("eval_forge_profile() {")
    marker = src.index('EVAL_FORGE_HELPER_ARGS+=(--ca-file "${EVAL_FORGE_CA_FILE}")', start)
    end = src.index("\nfi\n", marker) + len("\nfi\n")
    return src[start:end]


def literal(path, name):
    match = re.search(rf'^{name}="([^"]*)"$', path.read_text(encoding="utf-8"), re.MULTILINE)
    assert match, f"{name} not found in {path}"
    return match.group(1)


def run_bash(body, env=None, bin_dir=None):
    environment = {**os.environ, **(env or {})}
    if bin_dir:
        environment["PATH"] = f"{bin_dir}:{environment.get('PATH', '')}"
    return subprocess.run(["bash", "-c", "set -uo pipefail\n" + body], capture_output=True, text=True, check=False, env=environment)


STUB_WHOAMI = textwrap.dedent(
    """\
    import json, os, sys
    token = os.environ.get("GITLAB_PROBE_TOKEN", "")
    with open(os.environ["WHOAMI_LOG"], "a") as log:
        log.write("WHOAMI argv=" + json.dumps(sys.argv[2:]) + " token=" + token + "\\n")
    if sys.argv[1:2] == ["probe-ledger"]:
        with open(os.environ["WHOAMI_LOG"], "a") as log:
            log.write("PROBE argv=" + json.dumps(sys.argv[2:]) + " ledger=" + os.environ.get("GITLAB_PROBE_LEDGER_TOKEN", "") + "\\n")
        if os.environ.get("PROBE_FAIL"):
            print("read-back: issue #7 carries no parseable footer for eval-ledger-probe (got None)", file=sys.stderr)
            sys.exit(1)
        print("issue #7 opened as the agent, read back with the grader's token, closed by the reset in " + sys.argv[sys.argv.index("--path") + 1])
        sys.exit(0)
    if sys.argv[1:2] != ["whoami"]:
        sys.exit(2)
    if token in os.environ.get("WHOAMI_DEAD", "").split(","):
        print("the token no longer authenticates at gitlab.com (HTTP 401)", file=sys.stderr)
        sys.exit(1)
    print(os.environ.get("WHOAMI_LOGIN", "kube-agents-eval-bot"))
    """
)

OPENSSL_STUB = """#!/usr/bin/env bash
# openssl stand-in for the tests: `x509 -noout -text -in FILE` prints a Basic
# Constraints block, CA:TRUE for a PEM certificate, CA:FALSE when the file
# carries the marker NOT-A-CA; anything that is not PEM fails to parse.
f="${@: -1}"
grep -q "BEGIN CERTIFICATE" "$f" 2>/dev/null || { echo "unable to load certificate" >&2; exit 1; }
if grep -q "NOT-A-CA" "$f"; then printf "X509v3 Basic Constraints: critical\n    CA:FALSE\n"; else printf "X509v3 Basic Constraints: critical\n    CA:TRUE\n"; fi
"""

STUB_HELPER = textwrap.dedent(
    """\
    import json, os, sys
    print("HELPER argv=" + json.dumps(sys.argv[1:]))
    print("HELPER token=" + os.environ.get("LEDGER_RESET_TOKEN", os.environ.get("AGENT_PULLS_RESET_TOKEN", "")))
    sys.exit(0)
    """
)


class EvalScriptGitLabTest(unittest.TestCase):
    forge = "gitlab"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        (self.dir / "ci_reset_audit_ledgers.py").write_text(STUB_HELPER)
        (self.dir / "ci_reset_agent_pulls.py").write_text(STUB_HELPER)
        (self.dir / "ci_gitlab_forge.py").write_text(STUB_WHOAMI)
        (self.dir / "ci-deploy.sh").write_text(CI_DEPLOY.read_text(encoding="utf-8"))
        (self.bin / "openssl").write_text(OPENSSL_STUB)
        (self.bin / "openssl").chmod(0o755)

    def _run(self, body, dead=""):
        """run_bash with the whoami stub's knobs: its log, and the token values it refuses."""
        return run_bash(body, env={"WHOAMI_LOG": f"{self.dir}/whoami.log", "WHOAMI_DEAD": dead}, bin_dir=self.bin)

    def _gcloud(self, agent="glpat-agent", ledger="glpat-ledger", fail=""):
        stub = self.bin / "gcloud"
        stub.write_text(
            "#!/usr/bin/env bash\n"
            f'printf "%s\\n" "$*" >> "{self.dir}/gcloud.argv"\n'
            f'case "$*" in *"{fail}"*) [ -n "{fail}" ] && {{ echo "ERROR: (gcloud.secrets.versions.access) PERMISSION_DENIED: stub" >&2; exit 1; }} ;; esac\n'
            f'case "$*" in *gitlab-agent-token*) printf "%s\\n" "{agent}" ;; *gitlab-ledger-token*) printf "%s\\n" "{ledger}" ;; esac\n'
        )
        stub.chmod(0o755)

    def _preamble(self):
        return "\n".join(
            [
                f'EVAL_FORGE="{self.forge}"; SCRIPT_DIR="{self.dir}"; EVAL_FORGE_STATE_DIR="{self.dir}/forge-state"',
                # The forge block is lifted, not restated: the table, the kind
                # and host it yields, the CA rule and the helper arguments are
                # what the argv assertions below pin.
                lifted_forge_setup(),
                f'PROJECT_ID="{PROJECT}"; BUILD_ID=1; EVAL_LEDGER_APP_KEY_FILE=""; EVAL_LEDGER_APP_ID=1',
                f'ARTIFACT_DIR="{self.dir}/artifacts"; AGENT_PULLS_RESET_PERMISSIONS=\'{{}}\'',
                # The ledger reset's helper lines quote ledger titles, so they go
                # to the grading artifact, never to the job log.
                f'EVAL_GRADING_LOG="{self.dir}/eval-grading.log"',
                'EVAL_GITLAB_AGENT_TOKEN=""',
                lifted("gitlab_token_source"),
                lifted("read_gitlab_token"),
                lifted("read_gitlab_tokens"),
                lifted("eval_gitlab_project"),
                lifted("forge_write_token"),
                lifted("reset_audit_ledgers"),
                lifted("reset_agent_pulls"),
                lifted("probe_gitlab_ledger_path"),
            ]
        )

    def _probe_body(self, extra=""):
        return self._preamble() + f'\nread_gitlab_tokens >/dev/null || exit 9\nEVAL_LEDGER_REPO="$(eval_gitlab_project "$PROJECT_ID")"\n{extra}\nprobe_gitlab_ledger_path lease; echo "RC=$?"\n'

    def test_the_lease_probe_hands_both_tokens_to_the_helper_in_its_environment(self):
        self._gcloud()
        proc = self._run(self._probe_body())
        self.assertIn("RC=0", proc.stdout)
        self.assertIn("Ledger probe (lease): issue #7 opened as the agent, read back with the grader's token, closed by the reset in gke-agentic/kube-agents-evals-2-infra", proc.stdout)
        log = (self.dir / "whoami.log").read_text().splitlines()
        probe_argv = '["--path", "gke-agentic/kube-agents-evals-2-infra", "--project", "kube-agents-evals-2", "--build", "1", "--host", "gitlab.com"]'
        # Both tokens ride in the helper's environment: the stub logs the agent token on its WHOAMI line
        # for every invocation and the ledger token on the PROBE line.
        self.assertIn(f"WHOAMI argv={probe_argv} token=glpat-agent", log)
        self.assertEqual([line for line in log if line.startswith("PROBE ")], [f"PROBE argv={probe_argv} ledger=glpat-ledger"])
        self.assertNotIn("WARNING", proc.stderr)

    def test_a_broken_ledger_path_stops_the_run_naming_the_step(self):
        self._gcloud()
        proc = self._run(self._probe_body("export PROBE_FAIL=1"))
        self.assertIn("RC=1", proc.stdout)
        self.assertIn("Ledger probe (lease): read-back: issue #7 carries no parseable footer", proc.stdout)
        self.assertIn("ERROR: Ledger probe (lease): the GitLab ledger path is broken in gke-agentic/kube-agents-evals-2-infra", proc.stderr)
        self.assertIn("kube-agents#2920", proc.stderr)

    def test_the_lease_time_probe_follows_both_resets_and_stops_the_run(self):
        # The one line that makes "a fault stops the run" true: after the two lease resets, `|| exit 1`,
        # not the warning shape of the line above it. Lifted tests exercise the function; this pins the call.
        src = SCRIPT.read_text(encoding="utf-8")
        self.assertIsNotNone(re.search(r'^reset_agent_pulls "lease" \|\| echo "WARNING[^\n]*\nprobe_gitlab_ledger_path "lease" \|\| exit 1$', src, re.M))
        self.assertEqual(src.count("probe_gitlab_ledger_path "), 1, "called once, at lease time")

    def test_the_probe_is_skipped_on_github_and_on_an_unmapped_project(self):
        self._gcloud()
        proc = self._run(self._probe_body('EVAL_FORGE="github"; EVAL_FORGE_KIND="github"'))
        self.assertIn("RC=0", proc.stdout)
        self.assertNotIn("PROBE ", (self.dir / "whoami.log").read_text())
        proc = self._run(self._probe_body('EVAL_LEDGER_REPO=""'))
        self.assertIn("RC=0", proc.stdout)
        self.assertIn("Ledger probe (lease): skipped, PROJECT_ID=kube-agents-evals-2 maps to no GitLab project", proc.stdout)
        self.assertNotIn("PROBE ", (self.dir / "whoami.log").read_text())

    def test_the_per_run_project_layout_equals_the_guards(self):
        # The deploy derives a per-run GitLab's project from the lease with these two
        # constants; the helper's project guard accepts exactly that shape.
        self.assertEqual(literal(CI_DEPLOY, "GITLAB_FORGE_GROUP"), gitlab.GROUP)
        self.assertEqual(literal(CI_DEPLOY, "GITLAB_FORGE_PROJECT_SUFFIX"), gitlab.PROJECT_SUFFIX)
        proc = run_bash(lifted("eval_gitlab_project") + '\nEVAL_FORGE_SELF_MANAGED="yes"; eval_gitlab_project some-leased-project\n', env={"SCRIPT_DIR": str(HACK)})
        self.assertEqual(proc.stdout.strip(), "gke-agentic/some-leased-project-infra")

    def test_the_secret_names_equal_the_deploys(self):
        for name in ("GITLAB_SECRETS_PROJECT", "GITLAB_AGENT_SM_SECRET"):
            with self.subTest(name=name):
                self.assertEqual(literal(SCRIPT, name), literal(CI_DEPLOY, name))
        # The host is no literal any more: both scripts read ci-deploy.sh's forge table.
        proc = run_bash(lifted_forge_setup() + '\necho "PROFILE=${EVAL_FORGE_KIND} ${EVAL_FORGE_HOST} ${EVAL_FORGE_SELF_MANAGED} ${GITLAB_FORGE_HOST}"\n', env={"EVAL_FORGE": "gitlab", "SCRIPT_DIR": str(HACK)})
        self.assertIn("PROFILE=gitlab gitlab.com no gitlab.com", proc.stdout)
        # Pinned as literals too: a test that only compares the two files would
        # pass with both pointing somewhere wrong.
        self.assertEqual(literal(SCRIPT, "GITLAB_SECRETS_PROJECT"), "kube-agents-prow")
        self.assertEqual(literal(SCRIPT, "GITLAB_LEDGER_SM_SECRET"), "gitlab-ledger-token")
        self.assertEqual(literal(SCRIPT, "GITLAB_BOT_LOGIN"), BOT)

    def test_the_pair_is_read_once_and_exported_as_the_bench_reads_it(self):
        self._gcloud()
        body = self._preamble() + '\nexport BENCH_GITHUB_TOKEN=ghs_mounted GITHUB_TOKEN=ghp_ambient\nread_gitlab_tokens; echo "RC=$?"\necho "FORGE=${BENCH_FORGE} LEDGER=${BENCH_GITLAB_TOKEN} HOST=${BENCH_GITLAB_HOST} LOGIN=${BENCH_GITLAB_AGENT_LOGIN} AGENT=${EVAL_GITLAB_AGENT_TOKEN} GH=${BENCH_GITHUB_TOKEN:-unset}/${GITHUB_TOKEN:-unset}"\n'
        proc = self._run(body)
        self.assertIn("RC=0", proc.stdout)
        # A bench without the GitLab checks must find no GitHub token to fall back on.
        self.assertIn("GH=unset/unset", proc.stdout)
        self.assertIn("FORGE=gitlab LEDGER=glpat-ledger HOST=gitlab.com LOGIN=kube-agents-eval-bot AGENT=glpat-agent", proc.stdout)
        argv = (self.dir / "gcloud.argv").read_text()
        self.assertEqual(argv.count("secrets versions access latest"), 2)
        self.assertIn("--project=kube-agents-prow", argv)
        self.assertNotIn("glpat", argv)
        # Both tokens are proven at the forge before anything runs, each in the probe's environment, never on its argv.
        probes = (self.dir / "whoami.log").read_text().splitlines()
        self.assertEqual(probes, ['WHOAMI argv=["--host", "gitlab.com"] token=glpat-agent', 'WHOAMI argv=["--host", "gitlab.com"] token=glpat-ledger'])
        self.assertIn("the agent token in kube-agents-prow/gitlab-agent-token authenticates as kube-agents-eval-bot", proc.stdout)
        self.assertNotIn("WARNING", proc.stderr)

    def test_a_token_that_no_longer_authenticates_stops_the_run_at_preflight(self):
        self._gcloud()
        proc = self._run(self._preamble() + '\nread_gitlab_tokens; echo "RC=$?"\n', dead="glpat-ledger")
        self.assertIn("RC=1", proc.stdout)
        self.assertIn("the ledger token in kube-agents-prow/gitlab-ledger-token does not authenticate at gitlab.com", proc.stderr)
        self.assertIn("create a new one", proc.stderr)
        # An agent token owned by some other account is said, not refused: the resets follow the token, the bench the configured login.
        proc = self._run(self._preamble() + '\nread_gitlab_tokens; echo "RC=$?"\n' , dead="")
        self.assertIn("RC=0", proc.stdout)
        proc = run_bash(self._preamble() + '\nread_gitlab_tokens; echo "RC=$?"\n', env={"WHOAMI_LOG": f"{self.dir}/whoami.log", "WHOAMI_DEAD": "", "WHOAMI_LOGIN": "someone-else"}, bin_dir=self.bin)
        self.assertIn("RC=0", proc.stdout)
        self.assertIn("the agent token belongs to someone-else, not kube-agents-eval-bot", proc.stderr)

    def test_the_preflight_read_stops_the_run_and_precedes_the_lease_reset(self):
        """The function's return code is one half; the other is the line that
        turns it into a stopped run, under the gitlab branch of the preflight."""
        src = SCRIPT.read_text(encoding="utf-8")
        branch = src.index('if [ "${EVAL_FORGE_KIND}" = "gitlab" ]; then\n  read_gitlab_tokens || exit 1')
        self.assertLess(branch, src.index('mint_ledger_token "preflight" || exit 1'), "the GitHub mint is the other branch of the same if")
        self.assertLess(branch, src.index('reset_audit_ledgers "lease"'))

    def test_a_pair_that_cannot_be_read_stops_the_run(self):
        self._gcloud(fail="gitlab-ledger-token")
        proc = self._run(self._preamble() + '\nread_gitlab_tokens; echo "RC=$?"\n')
        self.assertIn("RC=1", proc.stdout)
        self.assertIn("could not read kube-agents-prow/gitlab-ledger-token as this runner", proc.stderr)
        self.assertNotIn("gitlab-agent-token", proc.stderr.split("could not read", 1)[1].split(" as this runner")[0])
        # gcloud's own reason stays above the script's line: the redirect that
        # quiets the per-run file read must not cover the Secret Manager read.
        self.assertIn("PERMISSION_DENIED", proc.stderr)
        self.assertLess(proc.stderr.index("PERMISSION_DENIED"), proc.stderr.index("could not read"))

    def test_the_resets_get_the_agent_token_and_the_forge_flag(self):
        self._gcloud()
        body = self._preamble() + "\n".join(
            [
                "",
                "read_gitlab_tokens >/dev/null",
                'EVAL_LEDGER_REPO="$(eval_gitlab_project "${PROJECT_ID}")"',
                'reset_audit_ledgers "lease"',
                'reset_audit_ledgers "unit rep 1" "compliance-audit"',
                'reset_agent_pulls "lease"; echo "PULLS_RC=$?"',
            ]
        )
        proc = self._run(body)
        out = proc.stdout
        ledger = (self.dir / "eval-grading.log").read_text()
        self.assertIn(f'HELPER argv=["--repo", "{PATH}", "--project", "{PROJECT}", "--build", "1", "--forge", "gitlab", "--host", "gitlab.com"]', ledger)
        self.assertIn(f'HELPER argv=["--repo", "{PATH}", "--project", "{PROJECT}", "--build", "1", "--forge", "gitlab", "--host", "gitlab.com", "--audit", "compliance-audit"]', ledger)
        self.assertNotIn("Ledger reset", out, "the ledger helper's lines stay out of the job log")
        record = f"{self.dir}/artifacts/agent-pulls-reset/lease.json"
        self.assertIn(
            f'HELPER argv=["--repo", "{PATH}", "--project", "{PROJECT}", "--build", "1", "--scope", "lease", "--record", "{record}", "--forge", "gitlab", "--host", "gitlab.com"]',
            out,
        )
        self.assertIn("HELPER token=glpat-agent", out)
        self.assertIn("HELPER token=glpat-agent", ledger)
        self.assertNotIn("glpat-ledger", (out + ledger).replace("LEDGER=glpat-ledger", ""))
        self.assertIn("PULLS_RC=0", out)

    def test_the_resets_run_on_a_per_run_gitlab_without_the_app_key(self):
        # The skip gate reads the kind, not the name: on gitlab-ce the agent token
        # drives both resets with no GitHub App key mounted (found live, kube-agents#3682).
        state = self.dir / "forge-state"
        state.mkdir()
        (state / "ca.crt").write_text("-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n")
        (state / "agent-token").write_text("glpat-perrun-agent\n")
        (state / "ledger-token").write_text("glpat-perrun-ledger\n")
        body = self._preamble().replace(f'EVAL_FORGE="{self.forge}"', 'EVAL_FORGE="gitlab-ce"', 1) + "\n".join(
            [
                "",
                "read_gitlab_tokens >/dev/null || exit 9",
                'EVAL_LEDGER_REPO="$(eval_gitlab_project "${PROJECT_ID}")"',
                'reset_audit_ledgers "lease"',
                'reset_agent_pulls "lease"; echo "PULLS_RC=$?"',
            ]
        )
        proc = self._run(body)
        out = proc.stdout
        ledger = (self.dir / "eval-grading.log").read_text()
        self.assertNotIn("EVAL_LEDGER_APP_KEY_FILE is unset", out)
        per_run = f"gke-agentic/{PROJECT}-infra"
        self.assertIn(f'HELPER argv=["--repo", "{per_run}", "--project", "{PROJECT}", "--build", "1", "--forge", "gitlab", "--host", "gitlab.eval.internal", "--ca-file", "{state}/ca.crt"]', ledger)
        self.assertIn("HELPER token=glpat-perrun-agent", out)
        self.assertEqual(out.count("HELPER argv="), 1, "the agent-pulls reset's line")
        self.assertEqual(ledger.count("HELPER argv="), 1, "the ledger reset's line")
        self.assertIn("PULLS_RC=0", out)

    def test_the_forge_switch_refuses_an_unknown_forge(self):
        src = SCRIPT.read_text(encoding="utf-8")
        start = src.index('EVAL_FORGE="${EVAL_FORGE:-github}"')
        block = src[start:start + len('EVAL_FORGE="${EVAL_FORGE:-github}"')] + "\n" + lifted_forge_setup() + '\necho "ARGS=${EVAL_FORGE_HELPER_ARGS[*]-} CA=${EVAL_FORGE_CA_FILE}"\n'
        env = {"SCRIPT_DIR": str(HACK), "EVAL_FORGE_STATE_DIR": f"{self.dir}/no-such-state"}
        proc = run_bash(block, env={**env, "EVAL_FORGE": "bitbucket"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("EVAL_FORGE='bitbucket' is not a forge", proc.stderr)
        self.assertEqual(run_bash(block, env={**env, "EVAL_FORGE": ""}).returncode, 0)
        # A developer's GitHub-era override is refused under gitlab, where the deploy ignores it.
        overridden = run_bash(block, env={**env, "EVAL_FORGE": "gitlab", "EVAL_GITOPS_REPO": "me/throwaway"})
        self.assertNotEqual(overridden.returncode, 0)
        self.assertIn("does not take EVAL_GITOPS_REPO", overridden.stderr)
        public = run_bash(block, env={**env, "EVAL_FORGE": "gitlab", "EVAL_GITOPS_REPO": ""})
        self.assertEqual(public.returncode, 0)
        self.assertIn("ARGS=--forge gitlab --host gitlab.com CA=", public.stdout)

    def test_a_self_managed_forge_needs_its_ca_and_hands_it_on(self):
        """ghes and gitlab-ce (kube-agents#3682): refused without the CA the lane
        step leaves in the state directory; with it, the kind, the private host
        and the CA reach the helpers and the grader's variables."""
        src = SCRIPT.read_text(encoding="utf-8")
        start = src.index('EVAL_FORGE="${EVAL_FORGE:-github}"')
        block = src[start:start + len('EVAL_FORGE="${EVAL_FORGE:-github}"')] + "\n" + lifted_forge_setup() + '\necho "KIND=${EVAL_FORGE_KIND} HOST=${EVAL_FORGE_HOST} ARGS=${EVAL_FORGE_HELPER_ARGS[*]-} CA=${EVAL_FORGE_CA_FILE}"\n'
        state = self.dir / "forge-state"
        for forge, kind, host in (("ghes", "github", "ghes.eval.internal"), ("gitlab-ce", "gitlab", "gitlab.eval.internal")):
            with self.subTest(forge=forge):
                (state / "ca.crt").unlink(missing_ok=True)
                missing = run_bash(block, env={"SCRIPT_DIR": str(HACK), "EVAL_FORGE": forge, "EVAL_FORGE_STATE_DIR": str(state)}, bin_dir=self.bin)
                self.assertNotEqual(missing.returncode, 0)
                self.assertIn(f"{state}/ca.crt (its private CA) is missing or empty", missing.stderr)
                state.mkdir(exist_ok=True)
                (state / "ca.crt").write_text("-----BEGIN CERTIFICATE-----\nNOT-A-CA\n-----END CERTIFICATE-----\n")
                leaf = run_bash(block, env={"SCRIPT_DIR": str(HACK), "EVAL_FORGE": forge, "EVAL_FORGE_STATE_DIR": str(state)}, bin_dir=self.bin)
                self.assertNotEqual(leaf.returncode, 0)
                self.assertIn(f"{state}/ca.crt is not a CA certificate", leaf.stderr)
                # The helper makes a CA on macOS too; the text names no platform.
                self.assertNotIn("on Linux", leaf.stderr)
                (state / "ca.crt").write_text("-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n")
                proc = run_bash(block, env={"SCRIPT_DIR": str(HACK), "EVAL_FORGE": forge, "EVAL_FORGE_STATE_DIR": str(state)}, bin_dir=self.bin)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                args = f"--forge gitlab --host {host} --ca-file {state}/ca.crt" if kind == "gitlab" else ""
                self.assertIn(f"KIND={kind} HOST={host} ARGS={args} CA={state}/ca.crt", proc.stdout)
        # A developer's own instance: the host follows the override, the kind does not.
        own = run_bash(block, env={"SCRIPT_DIR": str(HACK), "EVAL_FORGE": "gitlab-ce", "EVAL_FORGE_STATE_DIR": str(state), "EVAL_GITLAB_CE_HOST": "gitlab.dev.example"}, bin_dir=self.bin)
        self.assertIn("KIND=gitlab HOST=gitlab.dev.example", own.stdout)
        # A relative state directory is refused where it is read: the grader would resolve it under bench/.
        relative = run_bash(block, env={"SCRIPT_DIR": str(HACK), "EVAL_FORGE": "gitlab-ce", "EVAL_FORGE_STATE_DIR": "forge-state"}, bin_dir=self.bin)
        self.assertNotEqual(relative.returncode, 0)
        self.assertIn("EVAL_FORGE_STATE_DIR='forge-state' must be an absolute path", relative.stderr)
        # A host that is not a bare hostname stops the eval at the table, naming the variable, not as an unknown forge.
        for bad, why in (("gitlab.dev.example:8443", "is not a dotted bare hostname"), ("gitlab.dev example", "is not a dotted bare hostname"), ("gitlab", "is not a dotted bare hostname"), ("gitlab.com", "is a public forge"), ("www.gitlab.com", "is a public forge")):
            with self.subTest(host=bad):
                refused = run_bash(block, env={"SCRIPT_DIR": str(HACK), "EVAL_FORGE": "gitlab-ce", "EVAL_FORGE_STATE_DIR": str(state), "EVAL_GITLAB_CE_HOST": bad}, bin_dir=self.bin)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn(f"EVAL_GITLAB_CE_HOST='{bad}' {why}", refused.stderr)
                self.assertNotIn("is not a forge this eval knows", refused.stderr)
                self.assertNotIn("KIND=", refused.stdout)

    def test_the_mint_is_a_no_op_under_gitlab(self):
        body = "\n".join(
            [
                'EVAL_FORGE="gitlab"; EVAL_FORGE_KIND="gitlab"; EVAL_LEDGER_APP_KEY_FILE="/k.pem"; EVAL_LEDGER_APP_ID=1; EVAL_LEDGER_INSTALLATION_ID=1',
                "LEDGER_MINT_RETRYABLE=75; LEDGER_MINT_ATTEMPTS=1; LEDGER_GRADING_MINT_BODY='{}'",
                '_ledger_token_mint() { echo "MINTED" >&2; return 1; }',
                lifted("mint_ledger_token"),
                'mint_ledger_token "unit"; echo "RC=$?"',
            ]
        )
        proc = run_bash(body)
        self.assertIn("RC=0", proc.stdout)
        self.assertNotIn("MINTED", proc.stderr)


if __name__ == "__main__":
    unittest.main()
