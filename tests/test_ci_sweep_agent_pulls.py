"""The pool sweep closes the agent's leftovers and nothing else, from outside any run.

A remediation scenario opens a pull request in the leased project's GitOps
repository. Nothing closed it, so the next lease of that project met its
predecessor's: `create_pull_request` treats "a pull request already exists" as
success and returns the old one's URL (#1755). `hack/ci_sweep_agent_pulls.py`
is what removes the leftover; these tests pin what it is allowed to touch and
where it is allowed to run.

Five properties. First, ownership: the script holds a credential that can
write pull requests, so "which pull requests are the agent's" is a security
question. Two conditions: the agent's bot as author, and the head branch in the
repository itself, because anyone who can fork can name a branch anything. Not
the branch name -- the agent names its own branches when it pushes with git,
and the pool held 42 open bot pull requests off the prefix on 2026-10-01
(#2260). An audit's pull request is labelled `audit:stale-closed` before its
close, or the audit reads the close as a human's refusal (#2228).

Second, the key. The sweep signs as the agent's own App through the copy of
its key in each project's KMS -- the project being swept, not any other -- and
a signature that cannot be made stops the sweep before GitHub is asked
anything.

Third, the token is narrowed at mint time -- to one repository, and to the
three writes the sweep makes (label, close, delete the branch) -- so the sweep
never holds the reach the App has. The branch goes because a leftover branch
refuses the next lease's identical fix "nothing to commit" (#1755 item 2), and
every other branch but the default goes with it: nothing else keeps branches
in a pool repository.

Fourth, which projects. The sweep takes only what Boskos hands out as free,
holds each for as long as it takes (heartbeated), and gives every one back --
on success, on a fault, on an unmapped name. A project a run holds is never
asked for.

Fifth, a permission the organisation has withdrawn has to read as what it is.
GitHub answers that with a 403 or a 422 whose text is about tokens; the usual
cause is a change in the organisation's settings, and a reader who is told the
former goes looking in the wrong place.
"""

import base64
import http.client
import importlib.util
import io
import json
import pathlib
import subprocess
import tempfile
import unittest
import urllib.error
import urllib.parse
from unittest import mock

from tests.testing import termination_handlers

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_MODULE_PATH = _REPO_ROOT / "hack" / "ci_sweep_agent_pulls.py"
_AUDIT_REPORT = _REPO_ROOT / "agents" / "platform" / "skills" / "fleet-audit" / "scripts" / "audit_report.py"
_CI_DEPLOY = _REPO_ROOT / "hack" / "ci-deploy.sh"
_PROVISION = _REPO_ROOT / "scripts" / "provision_ci_pool_project.sh"

_spec = importlib.util.spec_from_file_location("ci_sweep_agent_pulls", _MODULE_PATH)
sweeper = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sweeper)

PROJECT = "kube-agents-evals-7"
REPO = "gke-agentic/kube-agents-evals-7-infra"
APP_ID = "4675512"
BOSKOS = "http://boskos.test"
OWNER = "ci-kube-agents-pull-sweep-1"
# The agent's author login. The sweep signs as the same App, so its own bot --
# the slug GET /app answers plus "[bot]" -- is the one to match; OTHER_BOT is
# another App's, whose pull requests it must leave alone.
BOT_SLUG = "kube-agents-evals-token-minter"
BOT = BOT_SLUG + "[bot]"
OTHER_BOT = "kube-agents-evals-ledger-reader[bot]"
MAPPING = {
    "kube-agents-evals-7": REPO,
    "kube-agents-evals-8": "gke-agentic/kube-agents-evals-8-infra",
    "kube-agents-evals-9": "gke-agentic/kube-agents-evals-9-infra",
}


def agent_pull(number=1, branch="platform-agent/fix-the-thing", author=BOT, head_repo=REPO, labels=()):
    return {
        "number": number,
        "user": {"login": author},
        "head": {"ref": branch, "repo": {"full_name": head_repo}},
        "labels": [{"name": name} for name in labels],
    }


def _pad(segment):
    return segment + "=" * (-len(segment) % 4)


def _http_error(code, url="https://api.github.com", body=b"", headers=None):
    return urllib.error.HTTPError(url, code, "reason", headers or {}, io.BytesIO(body))


def _next(failure):
    """A failure entry: an exception raised every time, or a list consumed one
    call at a time (None in it means that call succeeds)."""
    if isinstance(failure, list):
        return failure.pop(0) if failure else None
    return failure


_PAUSES = []


def setUpModule():
    # The one-second hold and the pacing are real time in production and a
    # recorder here; the tests that assert on them read _PAUSES.
    global _real_pause, _real_pool_pause, _TERMINATION_HANDLERS
    _TERMINATION_HANDLERS = termination_handlers.install()
    _real_pause, _real_pool_pause = sweeper.pause, sweeper.boskos_pool.pause
    sweeper.pause = _PAUSES.append
    sweeper.boskos_pool.pause = _PAUSES.append


def tearDownModule():
    try:
        sweeper.pause, sweeper.boskos_pool.pause = _real_pause, _real_pool_pause
    finally:
        _TERMINATION_HANDLERS.uninstall()


class _GitHub:
    """A recording stand-in for api.github.com.

    Keyed on "<METHOD> <path>", so an assertion can name the call it means
    rather than an index into a list that shifts whenever a call is added.
    `pulls` is one list served for every repository, or a dict by repository.
    """

    def __init__(self, pulls=None, mint_error=None, close_errors=None, odd_bodies=None, slug=BOT_SLUG, delete_errors=None, branches=None, label_errors=None, default="main"):
        self.calls = []
        self.pulls = pulls if pulls is not None else []
        # Branch names the repository holds besides its default, as
        # GET /branches lists them; by default exactly the heads of `pulls`
        # in the repository itself.
        self.branches = branches
        self.default = default
        # Keyed by pull-request number: what POST /issues/<n>/labels raises.
        self.label_errors = label_errors or {}
        self.mint_error = mint_error
        # What GET /app answers for the App the JWT names.
        self.slug = slug
        # {"<METHOD> <path prefix>": raw bytes} answered verbatim with a 200:
        # an intermediary's HTML page, an empty object, a null.
        self.odd_bodies = odd_bodies or {}
        # Keyed by pull-request number, so one close can fail while the rest
        # succeed.
        self.close_errors = close_errors or {}
        # Keyed by branch name: what DELETE /git/refs/heads/<branch> raises.
        self.delete_errors = delete_errors or {}

    def _pulls_for(self, path):
        if isinstance(self.pulls, dict):
            repo = path[len("/repos/") :].split("/pulls?")[0]
            return self.pulls.get(repo, [])
        return self.pulls

    def __call__(self, request, timeout=None):
        path = request.full_url.replace(sweeper.API_ROOT, "")
        key = "%s %s" % (request.method, path)
        body = json.loads(request.data) if request.data else None
        self.calls.append((key, body))
        for prefix, raw in self.odd_bodies.items():
            if key.startswith(prefix):
                return io.BytesIO(raw)
        if key == "GET /app":
            return io.BytesIO(json.dumps({"id": int(APP_ID), "slug": self.slug}).encode())
        if key.startswith("GET /repos/") and key.endswith("/installation"):
            return io.BytesIO(json.dumps({"id": 157029058}).encode())
        if key.startswith("POST /app/installations/"):
            if self.mint_error is not None:
                raise self.mint_error
            return io.BytesIO(json.dumps({"token": "ghs_fake"}).encode())
        if key.startswith("GET /repos/") and "/pulls?" in key:
            page = int(key.rsplit("page=", 1)[1])
            return io.BytesIO(json.dumps(self._pulls_for(path) if page == 1 else []).encode())
        if key.startswith("PATCH /repos/"):
            failure = _next(self.close_errors.get(int(key.rsplit("/", 1)[1])))
            if failure is not None:
                raise failure
            return io.BytesIO(b"{}")
        if key.startswith("POST /repos/") and key.endswith("/labels"):
            failure = _next(self.label_errors.get(int(key.rsplit("/", 2)[1])))
            if failure is not None:
                raise failure
            return io.BytesIO(b"[]")
        if key.startswith("GET /repos/") and "/branches?" in key:
            repo = path[len("/repos/") :].split("/branches?")[0]
            if self.branches is None:
                pulls = self.pulls.get(repo, []) if isinstance(self.pulls, dict) else self.pulls
                names = [p["head"]["ref"] for p in pulls if (p.get("head") or {}).get("repo", {}) and p["head"]["repo"]["full_name"] == repo]
            else:
                names = list(self.branches)
            page = int(key.rsplit("page=", 1)[1])
            return io.BytesIO(json.dumps([{"name": n} for n in [self.default] + names] if page == 1 else []).encode())
        if key.startswith("GET /repos/") and key.count("/") == 3:
            return io.BytesIO(json.dumps({"default_branch": self.default}).encode())
        if key.startswith("DELETE /repos/") and "/git/refs/heads/" in key:
            branch = urllib.parse.unquote(key.split("/git/refs/heads/", 1)[1])
            failure = _next(self.delete_errors.get(branch))
            if failure is not None:
                raise failure
            return io.BytesIO(b"")  # 204
        raise AssertionError("unexpected call %s" % key)

    def bodies(self, prefix):
        return [body for key, body in self.calls if key.startswith(prefix)]

    def keys(self, prefix):
        return [key for key, _ in self.calls if key.startswith(prefix)]


class _Boskos:
    """A stand-in for the Boskos server: hands out `free` in order, then 404."""

    def __init__(self, free=(), error=None, stranded=(), reset_error=None, release_errors=None, reset_raw=None):
        self.free = list(free)
        self.error = error
        self.stranded = list(stranded)
        self.reset_error = reset_error
        # A verbatim reset body (an intermediary's page) instead of JSON.
        self.reset_raw = reset_raw
        # Keyed by project name: one release can fail while the rest succeed.
        self.release_errors = release_errors or {}
        self.acquired = []
        self.released = []
        self.resets = []
        self.order = []
        self.beats = []

    def __call__(self, request, timeout=None):
        if self.error is not None:
            raise self.error
        url = request.full_url
        query = dict(part.split("=", 1) for part in url.split("?", 1)[1].split("&"))
        action = url.split("?", 1)[0].rsplit("/", 1)[1]
        self.order.append(action)
        if action == "acquire":
            assert query == {
                "type": sweeper.BOSKOS_RESOURCE_TYPE,
                "state": "free",
                "dest": "cleaning",
                "owner": OWNER,
            }, query
            if not self.free:
                raise _http_error(404, url)
            name = self.free.pop(0)
            self.acquired.append(name)
            return io.BytesIO(json.dumps({"name": name, "state": "cleaning"}).encode())
        if action == "update":
            self.beats.append(query["name"])
            return io.BytesIO(b"")
        if action == "release":
            assert query["dest"] == "free" and query["owner"] == OWNER, query
            failure = _next(self.release_errors.get(query["name"]))
            if failure is not None:
                raise failure
            self.released.append(query["name"])
            return io.BytesIO(b"")
        if action == "reset":
            self.resets.append(query)
            if self.reset_error is not None:
                raise self.reset_error
            if self.reset_raw is not None:
                return io.BytesIO(self.reset_raw)
            return io.BytesIO(json.dumps({name: "an-earlier-sweep" for name in self.stranded}).encode())
        raise AssertionError("unexpected Boskos call %s" % url)


class _Cluster:
    """Routes urlopen by host: Boskos or GitHub, nothing else."""

    def __init__(self, github, boskos=None):
        self.github = github
        self.boskos = boskos or _Boskos()

    def __call__(self, request, timeout=None):
        if request.full_url.startswith(BOSKOS):
            return self.boskos(request, timeout=timeout)
        return self.github(request, timeout=timeout)


class _Gcloud:
    """A stand-in for `gcloud kms asymmetric-sign` that writes a signature."""

    def __init__(self, returncode=0, raise_on_project=None):
        self.returncode = returncode
        self.signature = b"signature"
        self.raise_on_project = raise_on_project
        self.argv = []

    def __call__(self, argv, **kwargs):
        self.argv.append(list(argv))
        if self.raise_on_project and any(a == "--project=%s" % self.raise_on_project for a in argv):
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", 60))
        if self.returncode == 0:
            target = [a for a in argv if a.startswith("--signature-file=")][0].split("=", 1)[1]
            pathlib.Path(target).write_bytes(self.signature)
        return mock.Mock(returncode=self.returncode, stdout=b"", stderr=b"permission denied")

    def flags(self, index=0):
        return {a.split("=", 1)[0]: a.split("=", 1)[1] for a in self.argv[index] if "=" in a}


def run_repo(github, gcloud=None, **kwargs):
    gcloud = gcloud or _Gcloud()
    with mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(github)):
        return sweeper.sweep_repo(PROJECT, REPO, APP_ID, runner=gcloud, **kwargs)


def run_pool(free, github=None, gcloud=None, mapping=None, **kwargs):
    boskos = _Boskos(free)
    github = github or _GitHub()
    with mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(github, boskos)):
        result = sweeper.sweep_pool(
            BOSKOS, OWNER, APP_ID, mapping or MAPPING, runner=gcloud or _Gcloud(), **kwargs
        )
    return result, boskos, github


class OwnershipTest(unittest.TestCase):
    """Author and head repository, each load-bearing; the branch name is not."""

    def test_the_agents_own_pull_request_is_owned(self):
        self.assertTrue(sweeper.is_agent_pull_request(agent_pull(), REPO, BOT))

    def test_another_author_is_not(self):
        self.assertFalse(sweeper.is_agent_pull_request(agent_pull(author="some-human"), REPO, BOT))

    def test_a_branch_of_any_name_is_owned(self):
        # fix-payments-api-oom x29 on 2026-10-01: the agent's own git push
        # names what it likes, and a close keyed on the prefix never saw them.
        self.assertTrue(sweeper.is_agent_pull_request(agent_pull(branch="fix-payments-api-oom"), REPO, BOT))

    def test_a_fork_head_is_not(self):
        # The case the prefix alone cannot catch: anyone who can fork can name
        # a branch platform-agent/anything and open a pull request from it.
        pull = agent_pull(head_repo="someone-else/kube-agents-evals-7-infra")
        self.assertFalse(sweeper.is_agent_pull_request(pull, REPO, BOT))

    def test_a_deleted_head_repository_is_not(self):
        pull = agent_pull()
        pull["head"]["repo"] = None
        self.assertFalse(sweeper.is_agent_pull_request(pull, REPO, BOT))

    def test_the_labels_are_the_audits(self):
        # The audit reads the close back by these literals, in a file that
        # does not read this one.
        audit = _AUDIT_REPORT.read_text(encoding="utf-8")
        self.assertIn('STALE_CLOSED_LABEL = "%s"' % sweeper.STALE_CLOSED_LABEL, audit)
        self.assertIn('"%s",' % sweeper.AUDIT_REMEDIATION_LABEL, audit)
        self.assertTrue(sweeper.is_audit_pull_request(agent_pull(labels=["agent:audit", "audit:remediation"])))
        self.assertFalse(sweeper.is_audit_pull_request(agent_pull(labels=["agent:audit"])))
        self.assertFalse(sweeper.is_audit_pull_request({"number": 1}))


class AgentAuthorTest(unittest.TestCase):
    """The author looked for is the agent's bot, and only that one."""

    def test_the_agents_pull_request_is_closed(self):
        self.assertEqual(run_repo(_GitHub(pulls=[agent_pull(author=BOT)])), 1)

    def test_another_apps_pull_request_is_left(self):
        github = _GitHub(pulls=[agent_pull(author=OTHER_BOT)])
        self.assertEqual(run_repo(github), 0)
        self.assertEqual(github.keys("PATCH "), [])

    def test_the_app_id_is_the_one_the_agent_submits_with(self):
        # Two constants in files that do not read each other: the App id the
        # provisioning script installs, and the default here. Anchored to the
        # line: `LEDGER_APP_ID="..."` in the same file must not satisfy it.
        self.assertRegex(_PROVISION.read_text(encoding="utf-8"), r'(?m)^APP_ID="%s"$' % sweeper.DEFAULT_APP_ID)

    def test_the_author_is_whoever_the_credential_is(self):
        # The login is read from GET /app under the sweep's own JWT, not
        # written down: an App renamed in GitHub's settings changes its bot
        # login, and a pinned name would then match nothing and report a
        # clean sweep.
        github = _GitHub(slug="renamed-minter", pulls=[agent_pull(number=1, author="renamed-minter[bot]"), agent_pull(number=2, author=BOT)])
        self.assertEqual(run_repo(github), 1)
        self.assertEqual(github.keys("PATCH "), ["PATCH /repos/%s/pulls/1" % REPO])

    def test_an_app_lookup_without_a_slug_stops_before_anything_is_read(self):
        for raw in (b"{}", b"null", b'{"id": 4675512, "slug": ""}'):
            with self.subTest(raw=raw):
                github = _GitHub(pulls=[agent_pull()], odd_bodies={"GET /app": raw})
                with self.assertRaises(sweeper.SweepError) as caught:
                    run_repo(github)
                self.assertIn("slug", str(caught.exception))
                self.assertEqual([k for k in github.keys("") if k != "GET /app"], [])


class SigningKeyTest(unittest.TestCase):
    """The JWT is signed by the swept project's own key, and by nothing else."""

    def test_the_signature_comes_from_the_swept_projects_key(self):
        gcloud = _Gcloud()
        run_repo(_GitHub(), gcloud=gcloud)
        flags = gcloud.flags()
        self.assertEqual(gcloud.argv[0][:3], ["gcloud", "kms", "asymmetric-sign"])
        self.assertEqual(flags["--project"], PROJECT)
        self.assertEqual(
            (flags["--location"], flags["--keyring"], flags["--key"], flags["--version"]),
            ("us-central1", "github-token-minter-keyring", "github-token-minter-key", "1"),
        )
        self.assertEqual(flags["--digest-algorithm"], "sha256")

    def test_with_no_app_named_the_app_and_key_version_are_the_projects_row(self):
        # The pool's repositories are spread over copies of the App: a moved
        # project holds its App's key as a later version of the same KMS key.
        apps = [("111", "9001", "1"), ("222", "9002", "2")]
        for project, app, version in (
            ("kube-agents-evals", "111", "1"),
            ("kube-agents-evals-10", "111", "1"),
            ("kube-agents-evals-11", "222", "2"),
            ("kube-agents-evals-21", "111", "1"),
        ):
            with self.subTest(project=project):
                self.assertEqual(sweeper.minter_app_for(project, apps), (app, version))
        gcloud = _Gcloud()
        with mock.patch.object(sweeper, "minter_apps", return_value=apps), \
             mock.patch.object(sweeper, "app_jwt", wraps=sweeper.app_jwt) as jwt, \
             mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(_GitHub())):
            sweeper.scoped_token(None, "kube-agents-evals-12", REPO, runner=gcloud)
        self.assertEqual(jwt.call_args.args, ("222", "kube-agents-evals-12", gcloud, "2"))
        self.assertEqual(gcloud.flags()["--version"], "2")

    def test_an_app_named_on_the_command_line_signs_with_the_charts_version(self):
        gcloud = _Gcloud()
        with mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(_GitHub())):
            sweeper.scoped_token("333", "kube-agents-evals-12", REPO, runner=gcloud)
        self.assertEqual(gcloud.flags()["--version"], sweeper.KMS_KEY_VERSION)

    def test_the_first_row_of_the_table_is_the_default_app(self):
        self.assertEqual(sweeper.minter_apps()[0][0], sweeper.DEFAULT_APP_ID)

    def test_a_malformed_or_empty_table_is_refused(self):
        for text in ("4675512 155534965\n", "# only a comment\n", "1 2 v1\n"):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as tmp:
                table = pathlib.Path(tmp) / "minter-apps.txt"
                table.write_text(text, encoding="utf-8")
                with self.assertRaises(sweeper.SweepError):
                    sweeper.minter_apps(table)

    def test_a_key_that_will_not_sign_stops_before_github_is_asked(self):
        github = _GitHub()
        with self.assertRaises(sweeper.SweepError) as caught:
            run_repo(github, gcloud=_Gcloud(returncode=1))
        self.assertIn(PROJECT, str(caught.exception))
        self.assertEqual(github.calls, [])

    def test_a_signed_jwt_names_the_app(self):
        gcloud = _Gcloud()
        token = sweeper.app_jwt(APP_ID, PROJECT, runner=gcloud)
        header, payload, signature = token.split(".")
        self.assertEqual(json.loads(base64.urlsafe_b64decode(_pad(header)))["alg"], "RS256")
        claims = json.loads(base64.urlsafe_b64decode(_pad(payload)))
        self.assertEqual(claims["iss"], APP_ID)
        # GitHub refuses an exp more than ten minutes out; the backdated iat is
        # what makes the whole window fit under that with room for skew.
        self.assertLessEqual(claims["exp"] - claims["iat"], 600)
        self.assertLessEqual(claims["exp"] - int(__import__("time").time()), 540)
        self.assertEqual(base64.urlsafe_b64decode(_pad(signature)), b"signature")


class TokenScopeTest(unittest.TestCase):
    """The token is narrowed twice, and neither narrowing is decoration."""

    def test_the_token_is_scoped_to_one_repository(self):
        github = _GitHub()
        run_repo(github)
        self.assertEqual(github.bodies("POST /app/installations/")[0]["repositories"], ["kube-agents-evals-7-infra"])

    def test_the_token_asks_for_the_three_writes_it_makes_and_nothing_else(self):
        # Label, close, delete the branch -- named, not inherited whole.
        github = _GitHub()
        run_repo(github)
        self.assertEqual(github.bodies("POST /app/installations/")[0]["permissions"], {"pull_requests": "write", "contents": "write", "issues": "write"})

    def test_the_installation_is_resolved_from_the_repository(self):
        github = _GitHub()
        run_repo(github)
        self.assertIn("GET /repos/%s/installation" % REPO, github.keys("GET /repos/"))


class ClosingTest(unittest.TestCase):
    def test_only_the_agents_pull_requests_are_closed(self):
        github = _GitHub(
            pulls=[
                agent_pull(number=1),
                agent_pull(number=2, author="a-human"),
                agent_pull(number=3, branch="release/1.2"),
                agent_pull(number=4, head_repo="fork/kube-agents-evals-7-infra"),
                agent_pull(number=5),
            ]
        )
        self.assertEqual(run_repo(github), 3)
        self.assertEqual(github.keys("PATCH "), ["PATCH /repos/%s/pulls/%d" % (REPO, n) for n in (1, 3, 5)])

    def test_an_audit_pull_request_is_labelled_before_it_closes(self):
        github = _GitHub(pulls=[agent_pull(number=7, labels=["agent:audit", "audit:remediation"]), agent_pull(number=8)])
        self.assertEqual(run_repo(github), 2)
        keys = [k for k, _ in github.calls]
        label, close = keys.index("POST /repos/%s/issues/7/labels" % REPO), keys.index("PATCH /repos/%s/pulls/7" % REPO)
        self.assertLess(label, close, "the label goes on before the close")
        self.assertEqual(github.bodies("POST /repos/%s/issues/7/labels" % REPO), [{"labels": [sweeper.STALE_CLOSED_LABEL]}])
        self.assertEqual(github.keys("POST /repos/%s/issues/8" % REPO), [], "a pull request without the audit's label is not labelled")

    def test_a_label_that_will_not_stick_leaves_the_pull_request_open(self):
        # An unlabelled close is a human's refusal to the audit, for good; an
        # open pull request is one the next run tries again.
        github = _GitHub(pulls=[agent_pull(number=7, labels=["audit:remediation"])], label_errors={7: _http_error(409)})
        with self.assertRaises(sweeper.SweepError) as caught:
            run_repo(github)
        self.assertIn("left 1 pull request(s) open: #7", str(caught.exception))
        self.assertEqual(github.keys("PATCH "), [])
        self.assertEqual(github.keys("DELETE "), [])

    def test_an_audit_label_is_not_spent_without_the_closes_write(self):
        # One write left: the label alone would leave the pull request open
        # and labelled, so neither is made and the next run pays for all three.
        github = _GitHub(pulls=[agent_pull(number=7, labels=["audit:remediation"])])
        with mock.patch.object(sweeper, "WRITE_BUDGET_PER_RUN", 1), mock.patch("sys.stderr", io.StringIO()), mock.patch("sys.stdout", io.StringIO()):
            report = {}
            (closed, failures, _), _, github = run_pool(["kube-agents-evals-7"], github, report=report)
        self.assertEqual(github.keys("POST /repos/"), [])
        self.assertEqual(github.keys("PATCH "), [])
        self.assertEqual((closed, failures, report["left"]), ({"kube-agents-evals-7": 0}, {}, 3))

    def test_the_default_branch_is_never_deleted(self):
        github = _GitHub(pulls=[], branches=["fix-payments-api-oom"])
        self.assertEqual(run_repo(github), 0)
        self.assertEqual(github.keys("DELETE "), ["DELETE /repos/%s/git/refs/heads/fix-payments-api-oom" % REPO])

    def test_closing_sets_the_state_and_nothing_else(self):
        github = _GitHub(pulls=[agent_pull()])
        run_repo(github)
        self.assertEqual(github.bodies("PATCH ")[0], {"state": "closed"})

    def test_the_head_branch_is_deleted_after_the_close(self):
        # #1755 item 2: a leftover branch refuses the next lease's identical
        # fix "nothing to commit", so closing alone does not clear the miss.
        github = _GitHub(pulls=[agent_pull(branch="platform-agent/fix the thing#2")])
        self.assertEqual(run_repo(github), 1)
        keys = [k for k, _ in github.calls]
        patch, delete = keys.index("PATCH /repos/%s/pulls/1" % REPO), keys.index("DELETE /repos/%s/git/refs/heads/platform-agent/fix%%20the%%20thing%%232" % REPO)
        self.assertLess(patch, delete, "the pull request closes before its head goes")

    def test_a_branch_that_is_already_gone_is_not_a_failure(self):
        for code in sweeper.REF_GONE_CODES:
            with self.subTest(code=code):
                github = _GitHub(pulls=[agent_pull()], delete_errors={"platform-agent/fix-the-thing": _http_error(code)})
                self.assertEqual(run_repo(github), 1)

    def test_a_branch_that_will_not_delete_is_reported_and_the_close_stands(self):
        github = _GitHub(pulls=[agent_pull(number=1), agent_pull(number=2, branch="platform-agent/other")], delete_errors={"platform-agent/fix-the-thing": _http_error(409)})
        with self.assertRaises(sweeper.SweepError) as caught:
            run_repo(github)
        self.assertIn("left 1 branch(es): platform-agent/fix-the-thing", str(caught.exception))
        self.assertNotIn("open", str(caught.exception))
        self.assertEqual(len(github.keys("PATCH ")), 2, "both closed")
        self.assertEqual(len(github.keys("DELETE ")), 2, "the second branch still went")

    def test_a_pull_request_that_did_not_close_keeps_its_branch(self):
        github = _GitHub(pulls=[agent_pull()], close_errors={1: _http_error(409)})
        with self.assertRaises(sweeper.SweepError):
            run_repo(github)
        self.assertEqual(github.keys("DELETE "), [])

    def test_a_branch_an_earlier_run_left_behind_is_deleted(self):
        # A delete that failed, or a run killed between the close and the
        # delete: the pull request is closed, so no listing of open ones finds
        # it again. The branch listing does.
        github = _GitHub(pulls=[], branches=["platform-agent/orphan-1", "platform-agent/orphan-2"])
        self.assertEqual(run_repo(github), 0)
        self.assertEqual(sorted(github.keys("DELETE ")), ["DELETE /repos/%s/git/refs/heads/platform-agent/orphan-%d" % (REPO, n) for n in (1, 2)])

    def test_a_branch_behind_someone_elses_open_pull_request_stays(self):
        # Not the agent's pull request, so not closed -- and its branch is in
        # use, whatever its name says.
        github = _GitHub(pulls=[agent_pull(number=9, author="a-human", branch="platform-agent/theirs")], branches=["platform-agent/theirs", "platform-agent/orphan"])
        run_repo(github)
        self.assertEqual(github.keys("DELETE "), ["DELETE /repos/%s/git/refs/heads/platform-agent/orphan" % REPO])

    def test_a_fork_pull_requests_head_name_shields_no_branch_here(self):
        # A human's pull request from a fork named like a leftover branch in
        # this repository keeps nothing: its head is not here to pull from.
        github = _GitHub(pulls=[agent_pull(number=9, author="a-human", branch="fix-payments-api-oom", head_repo="fork/kube-agents-evals-7-infra")], branches=["fix-payments-api-oom"])
        run_repo(github)
        self.assertEqual(github.keys("DELETE "), ["DELETE /repos/%s/git/refs/heads/fix-payments-api-oom" % REPO])

    def test_the_base_branch_of_someone_elses_open_pull_request_stays(self):
        # GitHub closes a pull request whose base is deleted; the sweep must
        # not close a human's by taking its base branch.
        pull = agent_pull(number=9, author="a-human", branch="feature/x")
        pull["base"] = {"ref": "release/1.2"}
        github = _GitHub(pulls=[pull], branches=["feature/x", "release/1.2", "orphan"])
        run_repo(github)
        self.assertEqual(github.keys("DELETE "), ["DELETE /repos/%s/git/refs/heads/orphan" % REPO])

    def test_the_default_branch_is_read_not_assumed(self):
        github = _GitHub(pulls=[], branches=["main"], default="trunk")
        self.assertEqual(run_repo(github), 0)
        self.assertEqual(github.keys("DELETE "), ["DELETE /repos/%s/git/refs/heads/main" % REPO])

    def test_a_branch_whose_close_failed_this_run_is_not_deleted_from_under_it(self):
        github = _GitHub(pulls=[agent_pull()], close_errors={1: _http_error(409)}, branches=["platform-agent/fix-the-thing"])
        with self.assertRaises(sweeper.SweepError):
            run_repo(github)
        self.assertEqual(github.keys("DELETE "), [])

    def test_dry_run_lists_leftover_branches_without_deleting(self):
        github = _GitHub(pulls=[], branches=["platform-agent/orphan"])
        run_repo(github, dry_run=True)
        self.assertEqual(github.keys("DELETE "), [])

    def test_a_branch_listing_that_is_not_a_list_is_a_fault(self):
        github = _GitHub(pulls=[], odd_bodies={"GET /repos/%s/branches?" % REPO: b'{"message": "moved"}'})
        with self.assertRaises(sweeper.SweepError) as caught:
            run_repo(github)
        self.assertIn("list of branches", str(caught.exception))

    def test_an_empty_repository_closes_nothing(self):
        github = _GitHub(pulls=[])
        self.assertEqual(run_repo(github), 0)
        self.assertEqual(github.keys("PATCH "), [])

    def test_dry_run_reports_without_closing(self):
        github = _GitHub(pulls=[agent_pull()])
        self.assertEqual(run_repo(github, dry_run=True), 1)
        self.assertEqual(github.keys("PATCH "), [])
        self.assertEqual(github.keys("DELETE "), [])


class CloseFailureTest(unittest.TestCase):
    """One close that fails must not abandon the ones behind it."""

    def test_the_rest_are_still_closed(self):
        github = _GitHub(pulls=[agent_pull(number=n) for n in (1, 2, 3)], close_errors={2: _http_error(409)})
        with self.assertRaises(sweeper.SweepError):
            run_repo(github)
        self.assertEqual(github.keys("PATCH "), ["PATCH /repos/%s/pulls/%d" % (REPO, n) for n in (1, 2, 3)])

    def test_the_failure_names_what_was_left_open(self):
        # A 403 with no rate-limit marker (an archived repository) is that
        # pull request's failure, as any other error; only GitHub's marked
        # burst-limit answer is waited out.
        github = _GitHub(pulls=[agent_pull(number=7)], close_errors={7: _http_error(403, body=b'{"message":"Repository was archived so is read-only."}')})
        with self.assertRaises(sweeper.SweepError) as caught:
            run_repo(github)
        self.assertIn("#7", str(caught.exception))

    def test_an_unreachable_github_mid_sweep_is_survived(self):
        github = _GitHub(pulls=[agent_pull(number=1), agent_pull(number=2)], close_errors={1: OSError("connection reset")})
        with self.assertRaises(sweeper.SweepError):
            run_repo(github)
        self.assertIn("PATCH /repos/%s/pulls/2" % REPO, github.keys("PATCH "))

    def test_a_non_json_answer_to_one_close_is_that_closes_failure(self):
        # A 200 with an HTML page on one PATCH: that pull request is reported
        # unclosed and the loop goes on to the next.
        github = _GitHub(pulls=[agent_pull(number=1), agent_pull(number=2)], odd_bodies={"PATCH /repos/gke-agentic/kube-agents-evals-7-infra/pulls/1": b"<html>"})
        with self.assertRaises(sweeper.SweepError) as caught:
            run_repo(github)
        self.assertIn("#1", str(caught.exception))
        self.assertIn("PATCH /repos/%s/pulls/2" % REPO, github.keys("PATCH "))

    def test_a_response_cut_short_mid_close_is_survived(self):
        # IncompleteRead is an HTTPException, not an OSError; before this arm a
        # half-read PATCH response aborted the loop.
        github = _GitHub(
            pulls=[agent_pull(number=1), agent_pull(number=2)],
            close_errors={1: http.client.IncompleteRead(b"")},
        )
        with self.assertRaises(sweeper.SweepError):
            run_repo(github)
        self.assertIn("PATCH /repos/%s/pulls/2" % REPO, github.keys("PATCH "))


class PacingTest(unittest.TestCase):
    """GitHub's burst limit: a second between writes, a budget per run that is
    logged and reported when it runs out, and a refused write waited out once."""

    def setUp(self):
        del _PAUSES[:]

    def test_each_write_is_followed_by_a_pause(self):
        github = _GitHub(pulls=[agent_pull(number=1), agent_pull(number=2, branch="platform-agent/other")])
        run_repo(github)
        writes = [k for k, _ in github.calls if k.startswith(("PATCH ", "DELETE "))]
        self.assertEqual(len(writes), 4)
        self.assertEqual([p for p in _PAUSES if p == sweeper.WRITE_PAUSE_SECONDS], [sweeper.WRITE_PAUSE_SECONDS] * 4)

    def test_a_dry_run_writes_nothing_and_pauses_for_nothing(self):
        run_repo(_GitHub(pulls=[agent_pull()]), dry_run=True)
        self.assertNotIn(sweeper.WRITE_PAUSE_SECONDS, _PAUSES)

    def test_the_budget_stops_the_run_logs_it_and_leaves_the_rest(self):
        pulls = [agent_pull(number=n, branch="platform-agent/b%d" % n) for n in (1, 2, 3)]
        stderr = io.StringIO()
        with mock.patch.object(sweeper, "WRITE_BUDGET_PER_RUN", 3), mock.patch("sys.stderr", stderr):
            report = {}
            (closed, failures, _), boskos, github = run_pool(["kube-agents-evals-7"], _GitHub(pulls=pulls), report=report)
        # Three writes: #1's close and delete, #2's close; #2's branch and #3
        # wait for the next run, which deletes the branch on its branch pass.
        self.assertEqual(github.keys("PATCH "), ["PATCH /repos/%s/pulls/1" % REPO, "PATCH /repos/%s/pulls/2" % REPO])
        self.assertEqual(len(github.keys("DELETE ")), 1)
        self.assertEqual(closed, {"kube-agents-evals-7": 2})
        self.assertEqual(failures, {})
        # #2's delete, and #3's close and delete.
        self.assertEqual(report["left"], 3)
        self.assertIn("write budget for this run (3) used up at %s" % REPO, stderr.getvalue())
        self.assertEqual(boskos.released, ["kube-agents-evals-7"])

    def test_the_branch_pass_is_budgeted_too(self):
        github = _GitHub(pulls=[], branches=["platform-agent/a", "platform-agent/b", "platform-agent/c"])
        with mock.patch.object(sweeper, "WRITE_BUDGET_PER_RUN", 1), mock.patch("sys.stderr", io.StringIO()), mock.patch("sys.stdout", io.StringIO()):
            report = {}
            (closed, failures, _), _, github = run_pool(["kube-agents-evals-7"], github, report=report)
        self.assertEqual(len(github.keys("DELETE ")), 1)
        self.assertEqual((closed, failures, report["left"]), ({"kube-agents-evals-7": 0}, {}, 2))

    def test_a_hand_run_of_one_project_is_paced_but_not_budgeted(self):
        pulls = [agent_pull(number=n, branch="platform-agent/b%d" % n) for n in (1, 2, 3)]
        with mock.patch.object(sweeper, "WRITE_BUDGET_PER_RUN", 1):
            self.assertEqual(run_repo(_GitHub(pulls=pulls)), 3)

    def test_a_403_marked_as_the_limit_is_recognised_and_others_are_not(self):
        self.assertTrue(sweeper.is_rate_limited(_http_error(403, headers={"Retry-After": "5"})))
        self.assertTrue(sweeper.is_rate_limited(_http_error(403, headers={"X-RateLimit-Remaining": "0"})))
        self.assertTrue(sweeper.is_rate_limited(_http_error(403, body=b'{"message":"You have exceeded a secondary rate limit."}')))
        self.assertFalse(sweeper.is_rate_limited(_http_error(403, body=b'{"message":"Repository was archived so is read-only."}')))
        # GitHub answers a limit with a 403 it marks or with a 429; a 429 needs no marker.
        self.assertTrue(sweeper.is_rate_limited(_http_error(429, headers={"Retry-After": "5"})))
        self.assertTrue(sweeper.is_rate_limited(_http_error(429)))

    def test_a_429_ends_the_run_like_a_marked_403(self):
        eight = "gke-agentic/kube-agents-evals-8-infra"
        refused = _http_error(429, headers={"Retry-After": "30"})
        github = _GitHub(pulls={REPO: [agent_pull(number=1)], eight: [agent_pull(head_repo=eight)]}, close_errors={1: [refused, refused]})
        report = {}
        with mock.patch("sys.stderr", io.StringIO()), mock.patch("sys.stdout", io.StringIO()):
            (closed, failures, _), boskos, github = run_pool(["kube-agents-evals-7", "kube-agents-evals-8"], github, report=report)
        self.assertIn(30, _PAUSES)
        self.assertIn("twice", report["ended_early"])
        self.assertEqual(report["skipped"], ["kube-agents-evals-8"])
        self.assertFalse(any("evals-8-infra" in key for key, _ in github.calls))

    def test_a_limit_on_a_read_ends_the_run_too(self):
        # The cooldown covers every repository: a 429 on a project's listing
        # must not be that project's failure with the walk minting and listing
        # the next one during the cooldown.
        eight = "gke-agentic/kube-agents-evals-8-infra"
        github = _GitHub(pulls={REPO: [agent_pull()], eight: [agent_pull(head_repo=eight)]}, odd_bodies={})
        refused = _http_error(429, headers={"Retry-After": "30"})
        original = github.__call__

        def limited(request, timeout=None):
            if "evals-7-infra/pulls?" in request.full_url:
                raise refused
            return original(request, timeout=timeout)

        report = {}
        boskos = _Boskos(["kube-agents-evals-7", "kube-agents-evals-8"])
        with mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(limited, boskos)), mock.patch("sys.stderr", io.StringIO()), mock.patch("sys.stdout", io.StringIO()):
            closed, failures, _ = sweeper.sweep_pool(BOSKOS, OWNER, APP_ID, MAPPING, runner=_Gcloud(), report=report)
        self.assertIn("rate limit", failures["kube-agents-evals-7"])
        self.assertEqual(report["skipped"], ["kube-agents-evals-8"])
        self.assertFalse(any("evals-8-infra" in key for key, _ in github.calls), "nothing asked of the next project during the cooldown")
        self.assertEqual(boskos.released, ["kube-agents-evals-7", "kube-agents-evals-8"])

    def test_a_repository_stopped_by_the_limit_keeps_the_closes_it_made(self):
        refused = _http_error(403, body=b"secondary rate limit", headers={"Retry-After": "1"})
        pulls = [agent_pull(number=n, branch="platform-agent/b%d" % n) for n in (1, 2, 3)]
        github = _GitHub(pulls=pulls, close_errors={3: [refused, refused]})
        report = {}
        with mock.patch("sys.stderr", io.StringIO()), mock.patch("sys.stdout", io.StringIO()):
            (closed, failures, _), _, _ = run_pool(["kube-agents-evals-7"], github, report=report)
        self.assertEqual(closed, {"kube-agents-evals-7": 2}, "the two closes before the refusal are on the record")
        self.assertIn("kube-agents-evals-7", failures)

    def test_a_limit_on_the_branch_listing_after_closes_keeps_them(self):
        # The first call after a burst of writes is where a refusal lands.
        pulls = [agent_pull(number=n, branch="platform-agent/b%d" % n) for n in (1, 2, 3)]
        github = _GitHub(pulls=pulls)
        original = github.__call__

        def limited(request, timeout=None):
            if "/branches?" in request.full_url:
                raise _http_error(429, headers={"Retry-After": "30"})
            return original(request, timeout=timeout)

        report = {}
        boskos = _Boskos(["kube-agents-evals-7"])
        with mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(limited, boskos)), mock.patch("sys.stderr", io.StringIO()), mock.patch("sys.stdout", io.StringIO()):
            closed, failures, _ = sweeper.sweep_pool(BOSKOS, OWNER, APP_ID, MAPPING, runner=_Gcloud(), report=report)
        self.assertEqual(closed, {"kube-agents-evals-7": 3})
        self.assertIn("kube-agents-evals-7", failures)

    def test_a_limit_on_the_mint_ends_the_run_too(self):
        eight = "gke-agentic/kube-agents-evals-8-infra"
        github = _GitHub(pulls={REPO: [agent_pull()], eight: [agent_pull(head_repo=eight)]}, mint_error=_http_error(403, body=b'{"message":"You have exceeded a secondary rate limit"}'))
        report = {}
        with mock.patch("sys.stderr", io.StringIO()), mock.patch("sys.stdout", io.StringIO()):
            (closed, failures, _), boskos, github = run_pool(["kube-agents-evals-7", "kube-agents-evals-8"], github, report=report)
        self.assertIn("rate limit", report["ended_early"])
        self.assertEqual(report["skipped"], ["kube-agents-evals-8"])
        self.assertEqual(len([k for k, _ in github.calls if k.startswith("POST /app/installations/")]), 1, "no second mint during the cooldown")

    def test_a_refused_write_is_followed_by_the_pause_too(self):
        github = _GitHub(pulls=[agent_pull(number=1), agent_pull(number=2, branch="platform-agent/other")], delete_errors={"platform-agent/fix-the-thing": _http_error(422)})
        run_repo(github)
        self.assertEqual([p for p in _PAUSES if p == sweeper.WRITE_PAUSE_SECONDS], [sweeper.WRITE_PAUSE_SECONDS] * 4, "four writes, four pauses, the refused delete included")

    def test_a_refused_write_waits_what_github_asks_and_is_retried_once(self):
        refused = _http_error(403, body=b'{"message":"You have exceeded a secondary rate limit"}', headers={"Retry-After": "7"})
        github = _GitHub(pulls=[agent_pull(number=1)], close_errors={1: [refused, None]})
        stderr = io.StringIO()
        with mock.patch("sys.stderr", stderr):
            self.assertEqual(run_repo(github), 1)
        self.assertEqual(len(github.keys("PATCH ")), 2)
        self.assertIn(7, _PAUSES)
        self.assertIn("secondary rate limit", stderr.getvalue())

    def test_a_refusal_without_retry_after_waits_the_default_and_the_bound_holds(self):
        self.assertEqual(sweeper._retry_after(_http_error(403)), sweeper.RETRY_AFTER_DEFAULT_SECONDS)
        self.assertEqual(sweeper._retry_after(_http_error(403, headers={"Retry-After": "9999"})), sweeper.RETRY_AFTER_MAX_SECONDS)
        self.assertEqual(sweeper._retry_after(_http_error(403, headers={"Retry-After": "soon"})), sweeper.RETRY_AFTER_DEFAULT_SECONDS)

    def test_a_second_refusal_ends_the_run_and_the_rest_are_released_unswept(self):
        eight = "gke-agentic/kube-agents-evals-8-infra"
        refused = _http_error(403, body=b"secondary rate limit", headers={"Retry-After": "1"})
        github = _GitHub(pulls={REPO: [agent_pull(number=1)], eight: [agent_pull(head_repo=eight)]}, close_errors={1: [refused, refused]})
        report = {}
        with mock.patch("sys.stderr", io.StringIO()), mock.patch("sys.stdout", io.StringIO()):
            (closed, failures, _), boskos, github = run_pool(["kube-agents-evals-7", "kube-agents-evals-8"], github, report=report)
        self.assertIn("kube-agents-evals-7", failures)
        self.assertIn("twice", failures["kube-agents-evals-7"])
        self.assertNotIn("kube-agents-evals-8", closed, "the cooldown covers every repository")
        self.assertFalse(any("evals-8-infra" in key for key, _ in github.calls))
        self.assertEqual(boskos.released, ["kube-agents-evals-7", "kube-agents-evals-8"])
        self.assertIn("twice", report["ended_early"])
        self.assertEqual(report["skipped"], ["kube-agents-evals-8"])

    def test_a_close_that_fails_logs_githubs_answer(self):
        github = _GitHub(pulls=[agent_pull(number=1)], close_errors={1: _http_error(422, body=b'{"message":"Validation Failed: state"}')})
        stderr = io.StringIO()
        with mock.patch("sys.stderr", stderr), self.assertRaises(sweeper.SweepError):
            run_repo(github)
        self.assertIn("Validation Failed", stderr.getvalue())


class HoldTest(unittest.TestCase):
    """Boskos reads a release back through a cache its lease write reaches a
    moment later: a hold lasts a second, and a refused release is retried."""

    def setUp(self):
        del _PAUSES[:]

    def test_the_pool_walk_heartbeats_its_holds(self):
        # A sweep can run for minutes after a gap; the heartbeat keeps its
        # LastUpdate fresh against the reaper and the next run's reset.
        import time

        class _Slow(_GitHub):
            def __call__(self, request, timeout=None):
                if "/pulls?" in request.full_url:
                    time.sleep(0.3)
                return super().__call__(request, timeout=timeout)

        boskos = _Boskos(["kube-agents-evals-7"])
        with mock.patch.object(sweeper.boskos_pool, "HEARTBEAT_SECONDS", 0.05), mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(_Slow(), boskos)):
            sweeper.sweep_pool(BOSKOS, OWNER, APP_ID, MAPPING, runner=_Gcloud())
        self.assertGreaterEqual(len(boskos.beats), 2)
        self.assertEqual(boskos.released, ["kube-agents-evals-7"])

    def test_a_release_that_fails_before_a_termination_is_on_the_record(self):
        eight = "gke-agentic/kube-agents-evals-8-infra"

        class _Terminating(_GitHub):
            def __call__(self, request, timeout=None):
                if "evals-8-infra" in request.full_url:
                    raise sweeper.Terminated("signal 15")
                return super().__call__(request, timeout=timeout)

        boskos = _Boskos(["kube-agents-evals-7", "kube-agents-evals-8"], release_errors={"kube-agents-evals-7": _http_error(502, BOSKOS)})
        report = {}
        with mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(_Terminating(pulls={REPO: [agent_pull()], eight: [agent_pull(head_repo=eight)]}), boskos)), mock.patch("sys.stderr", io.StringIO()), mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(sweeper.Terminated):
                sweeper.sweep_pool(BOSKOS, OWNER, APP_ID, MAPPING, runner=_Gcloud(), report=report)
        self.assertIn("release failed", report["failures"]["kube-agents-evals-7"])

    def test_a_heartbeat_thread_that_cannot_start_does_not_skip_the_release(self):
        class _NoThread:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                raise RuntimeError("can't start new thread")

        boskos = _Boskos(["kube-agents-evals-7"])
        with mock.patch.object(sweeper.boskos_pool.threading, "Thread", _NoThread), mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(_GitHub(), boskos)), mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(RuntimeError):
                sweeper.sweep_pool(BOSKOS, OWNER, APP_ID, MAPPING, runner=_Gcloud())
        self.assertEqual(boskos.released, ["kube-agents-evals-7"])
        # And the signal hold is balanced afterwards: an unbalanced depth would
        # leave the process's termination handlers deferred for good.
        self.assertEqual(sweeper.boskos_pool._HOLD_DEPTH, 0)

    def test_a_hold_lasts_at_least_a_second_before_its_release(self):
        with mock.patch.object(sweeper.boskos_pool, "clock", lambda: 100.0):
            _, boskos, _ = run_pool(["kube-agents-evals-7"])
        self.assertEqual(boskos.released, ["kube-agents-evals-7"])
        self.assertIn(sweeper.boskos_pool.MIN_HOLD_SECONDS, _PAUSES)

    def test_a_hold_that_already_lasted_long_enough_is_released_at_once(self):
        ticks = iter([100.0, 200.0, 200.0, 200.0])
        with mock.patch.object(sweeper.boskos_pool, "clock", lambda: next(ticks)):
            run_pool(["kube-agents-evals-7"])
        self.assertNotIn(sweeper.boskos_pool.MIN_HOLD_SECONDS, _PAUSES)

    def test_a_release_refused_as_owner_mismatch_is_released_again(self):
        refused = _http_error(401, BOSKOS, body=b"owner mismatch request by ci-kube-agents-pull-sweep-1, currently owned by ")
        boskos = _Boskos(["kube-agents-evals-7"], release_errors={"kube-agents-evals-7": [refused, None]})
        stderr = io.StringIO()
        with mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(_GitHub(), boskos)), mock.patch("sys.stderr", stderr):
            closed, failures, _ = sweeper.sweep_pool(BOSKOS, OWNER, APP_ID, MAPPING, runner=_Gcloud())
        self.assertEqual(failures, {})
        self.assertEqual(boskos.released, ["kube-agents-evals-7"])
        self.assertIn("releasing again", stderr.getvalue())
        self.assertIn("currently owned by", stderr.getvalue())

    def test_a_release_refused_twice_is_that_projects_failure_naming_boskos_answer(self):
        refused = _http_error(401, BOSKOS, body=b"owner mismatch request by ci-kube-agents-pull-sweep-1, currently owned by other-run")
        boskos = _Boskos(["kube-agents-evals-7"], release_errors={"kube-agents-evals-7": [refused, refused]})
        with mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(_GitHub(), boskos)), mock.patch("sys.stderr", io.StringIO()):
            _, failures, _ = sweeper.sweep_pool(BOSKOS, OWNER, APP_ID, MAPPING, runner=_Gcloud())
        self.assertIn("currently owned by other-run", failures["kube-agents-evals-7"])
        self.assertEqual(boskos.released, [])

    def test_a_body_cut_short_does_not_replace_the_error_being_read(self):
        class _Cut:
            def read(self):
                raise http.client.IncompleteRead(b"partial")

            def close(self):
                pass

        exc = urllib.error.HTTPError("https://api.github.com/x", 429, "reason", {"Retry-After": "5"}, _Cut())
        self.assertEqual(sweeper.boskos_pool.error_body(exc), "")
        self.assertEqual(sweeper.boskos_pool.describe(exc), "HTTP 429 reason")
        self.assertTrue(sweeper.is_rate_limited(exc), "the status still decides")

    def test_a_release_failure_joins_the_projects_own_fault(self):
        # A project whose sweep left a pull request open and whose release then
        # failed: the report says both, not the release alone.
        github = _GitHub(pulls=[agent_pull(number=1), agent_pull(number=2, branch="platform-agent/other")], close_errors={2: _http_error(409)})
        boskos = _Boskos(["kube-agents-evals-7"], release_errors={"kube-agents-evals-7": _http_error(502, BOSKOS)})
        with mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(github, boskos)), mock.patch("sys.stderr", io.StringIO()), mock.patch("sys.stdout", io.StringIO()):
            closed, failures, _ = sweeper.sweep_pool(BOSKOS, OWNER, APP_ID, MAPPING, runner=_Gcloud())
        self.assertIn("#2", failures["kube-agents-evals-7"])
        self.assertIn("release failed", failures["kube-agents-evals-7"])
        self.assertEqual(closed, {"kube-agents-evals-7": 1})

    def test_a_release_refused_for_another_reason_is_not_retried(self):
        boskos = _Boskos(["kube-agents-evals-7"], release_errors={"kube-agents-evals-7": _http_error(502, BOSKOS)})
        with mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(_GitHub(), boskos)), mock.patch("sys.stderr", io.StringIO()):
            _, failures, _ = sweeper.sweep_pool(BOSKOS, OWNER, APP_ID, MAPPING, runner=_Gcloud())
        self.assertIn("release failed", failures["kube-agents-evals-7"])
        self.assertEqual(boskos.order.count("release"), 1)


class ReportTest(unittest.TestCase):
    """The run's report is written last, whatever ended it."""

    def _main_with_report(self, tmp, github=None, boskos=None):
        path = pathlib.Path(tmp) / "pull-sweep.json"
        cluster = _Cluster(github or _GitHub(pulls=[agent_pull()]), boskos or _Boskos(["kube-agents-evals-7"]))
        with mock.patch.object(sweeper.urllib.request, "urlopen", cluster), mock.patch.object(sweeper.subprocess, "run", _Gcloud()), mock.patch.object(sweeper.signal, "signal"), mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            rc = sweeper.main(["--pool", "--boskos-server", BOSKOS, "--boskos-owner", OWNER, "--ci-deploy-script", str(_CI_DEPLOY), "--report", str(path)])
        return rc, json.loads(path.read_text())

    def test_a_clean_run_reports_what_it_closed(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            rc, doc = self._main_with_report(tmp)
        self.assertEqual(rc, 0)
        self.assertEqual((doc["exit"], doc["closed"], doc["failed"], doc["left_for_next_run"], doc["ended_early"]), ("ok", 1, 0, 0, None))
        self.assertEqual(doc["outcomes"], {"kube-agents-evals-7": {"closed": 1}})

    def test_a_failed_run_reports_the_project_and_githubs_answer(self):
        import tempfile
        github = _GitHub(mint_error=_http_error(422, body=b'{"message":"The permissions requested are not granted"}'))
        with tempfile.TemporaryDirectory() as tmp:
            rc, doc = self._main_with_report(tmp, github)
        self.assertEqual((rc, doc["exit"], doc["failed"]), (1, "failed", 1))
        self.assertIn("error", doc["outcomes"]["kube-agents-evals-7"])
        self.assertIn("not fully swept", doc["error"])

    def test_a_run_terminated_mid_walk_reports_what_it_had_done(self):
        import tempfile
        eight = "gke-agentic/kube-agents-evals-8-infra"

        class _Terminating(_GitHub):
            def __call__(self, request, timeout=None):
                if "evals-8-infra" in request.full_url:
                    raise sweeper.Terminated("signal 15")
                return super().__call__(request, timeout=timeout)

        github = _Terminating(pulls={REPO: [agent_pull()], eight: [agent_pull(head_repo=eight)]})
        boskos = _Boskos(["kube-agents-evals-7", "kube-agents-evals-8"])
        with tempfile.TemporaryDirectory() as tmp:
            rc, doc = self._main_with_report(tmp, github, boskos)
        self.assertEqual((rc, doc["exit"]), (sweeper.TERMINATED_EXIT_CODE, "terminated"))
        # The project the signal landed in is named too, with nothing closed.
        self.assertEqual((doc["closed"], doc["outcomes"]), (1, {"kube-agents-evals-7": {"closed": 1}, "kube-agents-evals-8": {"error": "terminated mid-sweep (signal 15)"}}))
        self.assertEqual(boskos.released, ["kube-agents-evals-7", "kube-agents-evals-8"])

    def test_a_project_with_closes_and_a_refusal_reports_both(self):
        import tempfile
        refused = _http_error(403, body=b"secondary rate limit", headers={"Retry-After": "1"})
        pulls = [agent_pull(number=n, branch="platform-agent/b%d" % n) for n in (1, 2)]
        github = _GitHub(pulls=pulls, close_errors={2: [refused, refused]})
        with tempfile.TemporaryDirectory() as tmp:
            rc, doc = self._main_with_report(tmp, github)
        self.assertEqual((rc, doc["closed"]), (1, 1))
        self.assertEqual(doc["outcomes"]["kube-agents-evals-7"]["closed"], 1)
        self.assertIn("twice", doc["outcomes"]["kube-agents-evals-7"]["error"])

    def test_a_repository_with_one_refused_close_among_successes_keeps_its_closes(self):
        # The ordinary partial failure: one 422 among many closes; the report
        # carries the closes it made beside the error, as for the limit.
        import tempfile
        pulls = [agent_pull(number=n, branch="platform-agent/b%d" % n) for n in (1, 2, 3)]
        github = _GitHub(pulls=pulls, close_errors={2: _http_error(422, body=b'{"message":"Validation Failed"}')})
        with tempfile.TemporaryDirectory() as tmp:
            rc, doc = self._main_with_report(tmp, github)
        self.assertEqual((rc, doc["closed"]), (1, 2))
        self.assertEqual(doc["outcomes"]["kube-agents-evals-7"]["closed"], 2)
        self.assertIn("#2", doc["outcomes"]["kube-agents-evals-7"]["error"])

    def test_a_crash_mid_walk_reports_what_it_had_done_and_what_crashed(self):
        import tempfile
        eight = "gke-agentic/kube-agents-evals-8-infra"

        class _Crashing(_GitHub):
            def __call__(self, request, timeout=None):
                if "evals-8-infra" in request.full_url:
                    raise KeyError("boom")
                return super().__call__(request, timeout=timeout)

        github = _Crashing(pulls={REPO: [agent_pull()], eight: [agent_pull(head_repo=eight)]})
        boskos = _Boskos(["kube-agents-evals-7", "kube-agents-evals-8"])
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "pull-sweep.json"
            with mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(github, boskos)), mock.patch.object(sweeper.subprocess, "run", _Gcloud()), mock.patch.object(sweeper.signal, "signal"), mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                with self.assertRaises(KeyError):
                    sweeper.main(["--pool", "--boskos-server", BOSKOS, "--boskos-owner", OWNER, "--ci-deploy-script", str(_CI_DEPLOY), "--report", str(path)])
            doc = json.loads(path.read_text())
        self.assertEqual((doc["exit"], doc["exit_code"], doc["error"]), ("error", None, "KeyError: 'boom'"))
        self.assertEqual(doc["outcomes"], {"kube-agents-evals-7": {"closed": 1}})
        self.assertEqual(boskos.released, ["kube-agents-evals-7", "kube-agents-evals-8"])

    def test_a_termination_after_a_close_keeps_that_repositorys_closes(self):
        # The signal lands inside a repository after one close: the report
        # names the project, its closes, and that it was interrupted.
        import tempfile
        pulls = [agent_pull(number=n, branch="platform-agent/b%d" % n) for n in (1, 2)]

        class _TerminatingOnSecond(_GitHub):
            def __call__(self, request, timeout=None):
                if request.method == "PATCH" and request.full_url.endswith("/pulls/2"):
                    raise sweeper.Terminated("signal 15")
                return super().__call__(request, timeout=timeout)

        boskos = _Boskos(["kube-agents-evals-7"])
        with tempfile.TemporaryDirectory() as tmp:
            rc, doc = self._main_with_report(tmp, _TerminatingOnSecond(pulls=pulls), boskos)
        self.assertEqual((rc, doc["exit"], doc["closed"]), (sweeper.TERMINATED_EXIT_CODE, "terminated", 1))
        self.assertEqual(doc["outcomes"]["kube-agents-evals-7"]["closed"], 1)
        self.assertIn("terminated mid-sweep", doc["outcomes"]["kube-agents-evals-7"]["error"])
        self.assertEqual(boskos.released, ["kube-agents-evals-7"])

    def test_a_hand_run_terminated_after_a_close_reports_the_close_and_the_interruption(self):
        import tempfile
        pulls = [agent_pull(number=n, branch="platform-agent/b%d" % n) for n in (1, 2)]

        class _TerminatingOnSecond(_GitHub):
            def __call__(self, request, timeout=None):
                if request.method == "PATCH" and request.full_url.endswith("/pulls/2"):
                    raise sweeper.Terminated("signal 15")
                return super().__call__(request, timeout=timeout)

        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "pull-sweep.json"
            with mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(_TerminatingOnSecond(pulls=pulls))), mock.patch.object(sweeper.subprocess, "run", _Gcloud()), mock.patch.object(sweeper.signal, "signal"), mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                rc = sweeper.main(["--project", PROJECT, "--ci-deploy-script", str(_CI_DEPLOY), "--report", str(path)])
            doc = json.loads(path.read_text())
        self.assertEqual((rc, doc["exit"], doc["closed"]), (sweeper.TERMINATED_EXIT_CODE, "terminated", 1))
        self.assertEqual(doc["outcomes"][PROJECT]["closed"], 1)
        self.assertIn("terminated mid-sweep", doc["outcomes"][PROJECT]["error"])

    def test_a_hand_run_with_no_mapping_does_not_blame_its_project(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            script = pathlib.Path(tmp) / "ci-deploy.sh"
            script.write_text("#!/bin/bash\necho no mapping here\n")
            path = pathlib.Path(tmp) / "pull-sweep.json"
            with mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(_GitHub())), mock.patch.object(sweeper.subprocess, "run", _Gcloud()), mock.patch.object(sweeper.signal, "signal"), mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                rc = sweeper.main(["--project", PROJECT, "--ci-deploy-script", str(script), "--report", str(path)])
            doc = json.loads(path.read_text())
        self.assertEqual((rc, doc["exit"], doc["projects"], doc["failed"]), (1, "failed", 0, 0))
        self.assertIn("mapping", doc["error"])

    def test_a_hand_run_refused_twice_exits_one_and_reports_it(self):
        import tempfile
        refused = _http_error(403, body=b"secondary rate limit", headers={"Retry-After": "1"})
        github = _GitHub(pulls=[agent_pull(number=1)], close_errors={1: [refused, refused]})
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "pull-sweep.json"
            with mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(github)), mock.patch.object(sweeper.subprocess, "run", _Gcloud()), mock.patch.object(sweeper.signal, "signal"), mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                rc = sweeper.main(["--project", PROJECT, "--ci-deploy-script", str(_CI_DEPLOY), "--report", str(path)])
            doc = json.loads(path.read_text())
        self.assertEqual((rc, doc["exit"]), (1, "failed"))
        self.assertIn("twice", doc["ended_early"])
        self.assertIn("error", doc["outcomes"][PROJECT])

    def test_a_hand_run_with_one_refused_close_reports_its_closes_and_its_fault(self):
        import tempfile
        pulls = [agent_pull(number=n, branch="platform-agent/b%d" % n) for n in (1, 2, 3)]
        github = _GitHub(pulls=pulls, close_errors={2: _http_error(422, body=b'{"message":"Validation Failed"}')})
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "pull-sweep.json"
            with mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(github)), mock.patch.object(sweeper.subprocess, "run", _Gcloud()), mock.patch.object(sweeper.signal, "signal"), mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                rc = sweeper.main(["--project", PROJECT, "--ci-deploy-script", str(_CI_DEPLOY), "--report", str(path)])
            doc = json.loads(path.read_text())
        self.assertEqual((rc, doc["exit"], doc["closed"], doc["failed"]), (1, "failed", 2, 1))
        self.assertEqual(doc["outcomes"][PROJECT]["closed"], 2)
        self.assertIn("#2", doc["outcomes"][PROJECT]["error"])

    def test_no_report_path_and_no_artifacts_dir_writes_nothing(self):
        with mock.patch.dict(sweeper.os.environ, {}, clear=True):
            self.assertIsNone(sweeper.default_report_path())
        # And main without a path and without the variable writes nothing:
        # ExitCodeTest._main asserts write_report is never called on that path.
        with mock.patch.dict(sweeper.os.environ, {sweeper.ARTIFACTS_ENV: "/tmp/artifacts"}):
            self.assertEqual(sweeper.default_report_path(), "/tmp/artifacts/pull-sweep.json")


class MintFailureTest(unittest.TestCase):
    """A withdrawn permission must not read as a code fault."""

    def test_a_permission_the_installation_lacks_names_the_human_step(self):
        for code in sweeper.PERMISSION_NOT_GRANTED_CODES:
            with self.subTest(code=code):
                github = _GitHub(mint_error=_http_error(code))
                with self.assertRaises(sweeper.SweepError) as caught:
                    run_repo(github)
                self.assertIn("organisation owner", str(caught.exception))
                self.assertEqual(github.keys("PATCH "), [])

    def test_a_credential_fault_names_the_app_and_the_repository(self):
        github = _GitHub(mint_error=_http_error(401))
        with self.assertRaises(sweeper.SweepError) as caught:
            run_repo(github)
        message = str(caught.exception)
        self.assertIn(APP_ID, message)
        self.assertIn(REPO, message)
        self.assertNotIn("organisation owner", message)


class MappingTest(unittest.TestCase):
    """The project list is hack/ci-deploy.sh's, read where it lives."""

    def test_the_real_mapping_is_read_whole(self):
        mapping = sweeper.pool_repos(_CI_DEPLOY)
        self.assertGreaterEqual(len(mapping), 30)
        self.assertEqual(mapping["kube-agents-evals-7"], REPO)
        self.assertTrue(all(repo.startswith("gke-agentic/") for repo in mapping.values()), mapping)

    def test_a_script_without_the_function_is_a_fault_not_an_empty_pool(self):
        with mock.patch.object(pathlib.Path, "read_text", return_value="echo nothing\n"):
            with self.assertRaises(sweeper.SweepError):
                sweeper.pool_repos(_CI_DEPLOY)


class PoolTest(unittest.TestCase):
    """Only what Boskos hands out as free, once each, and every one given back."""

    def test_every_free_project_is_swept_once_and_released(self):
        eight = "gke-agentic/kube-agents-evals-8-infra"
        (closed, failures, unmapped), boskos, github = run_pool(
            ["kube-agents-evals-7", "kube-agents-evals-8"],
            _GitHub(pulls={REPO: [agent_pull()], eight: [agent_pull(head_repo=eight)]}),
        )
        self.assertEqual(boskos.acquired, ["kube-agents-evals-7", "kube-agents-evals-8"])
        self.assertEqual(boskos.released, boskos.acquired)
        self.assertEqual(closed, {"kube-agents-evals-7": 1, "kube-agents-evals-8": 1})
        self.assertEqual((failures, unmapped), ({}, []))
        self.assertEqual(
            sorted(github.keys("PATCH ")),
            ["PATCH /repos/gke-agentic/kube-agents-evals-7-infra/pulls/1", "PATCH /repos/gke-agentic/kube-agents-evals-8-infra/pulls/1"],
        )

    def test_a_project_boskos_keeps_is_never_touched(self):
        # evals-9 is leased by a run: Boskos never offers it, so nothing here
        # can reach it. The sweep does not list the pool or read any state.
        (closed, _, _), boskos, github = run_pool(["kube-agents-evals-7"])
        self.assertNotIn("kube-agents-evals-9", closed)
        self.assertNotIn("kube-agents-evals-9", boskos.acquired)
        self.assertFalse(any("evals-9-infra" in key for key, _ in github.calls))

    def test_each_project_is_signed_with_its_own_key(self):
        gcloud = _Gcloud()
        run_pool(["kube-agents-evals-7", "kube-agents-evals-8"], gcloud=gcloud)
        self.assertEqual([gcloud.flags(i)["--project"] for i in range(2)], ["kube-agents-evals-7", "kube-agents-evals-8"])

    def test_an_unmapped_project_is_released_and_not_swept(self):
        (closed, failures, unmapped), boskos, github = run_pool(["kube-agents-evals-99", "kube-agents-evals-7"])
        self.assertEqual(unmapped, ["kube-agents-evals-99"])
        self.assertEqual(boskos.released, ["kube-agents-evals-99", "kube-agents-evals-7"])
        self.assertEqual(list(closed), ["kube-agents-evals-7"])
        self.assertFalse(any("evals-99" in key for key, _ in github.calls))

    def test_a_project_that_fails_is_released_and_the_rest_are_swept(self):
        github = _GitHub(mint_error=_http_error(401))
        (closed, failures, _), boskos, _ = run_pool(["kube-agents-evals-7", "kube-agents-evals-8"], github)
        self.assertEqual(sorted(failures), ["kube-agents-evals-7", "kube-agents-evals-8"])
        self.assertEqual(boskos.released, ["kube-agents-evals-7", "kube-agents-evals-8"])
        self.assertEqual(closed, {})

    def test_a_hung_signing_call_is_that_projects_failure_and_the_rest_are_swept(self):
        # gcloud past its timeout raises TimeoutExpired, a SubprocessError and not
        # an OSError; before this arm it unwound the whole walk after one project.
        gcloud = _Gcloud(raise_on_project="kube-agents-evals-7")
        (closed, failures, _), boskos, _ = run_pool(
            ["kube-agents-evals-7", "kube-agents-evals-8"], _GitHub(pulls=[]), gcloud=gcloud
        )
        self.assertEqual(list(failures), ["kube-agents-evals-7"])
        self.assertEqual(closed, {"kube-agents-evals-8": 0})
        self.assertEqual(boskos.released, ["kube-agents-evals-7", "kube-agents-evals-8"])

    def test_a_body_that_is_not_the_expected_json_is_that_projects_failure(self):
        # A 200 with an HTML page, and a 200 with an empty object: each is
        # recorded against the project it came from, and the walk goes on.
        for odd in ({"GET /repos/gke-agentic/kube-agents-evals-7-infra/installation": b"<html>maintenance</html>"},
                    {"POST /app/installations/": b"{}"}):
            with self.subTest(odd=list(odd)[0]):
                (closed, failures, _), boskos, _ = run_pool(
                    ["kube-agents-evals-7", "kube-agents-evals-8"], _GitHub(pulls={}, odd_bodies=odd)
                )
                self.assertIn("kube-agents-evals-7", failures)
                self.assertEqual(boskos.released, ["kube-agents-evals-7", "kube-agents-evals-8"])
                if list(odd)[0].startswith("GET /repos/"):
                    # Only the first project's lookup was odd; the second swept clean.
                    self.assertEqual(closed, {"kube-agents-evals-8": 0})

    def test_a_listing_that_is_not_a_list_is_that_projects_failure_not_a_clean_sweep(self):
        for raw in (b"{}", b"null", b'{"message": "moved"}'):
            with self.subTest(raw=raw):
                odd = {"GET /repos/gke-agentic/kube-agents-evals-7-infra/pulls?": raw}
                (closed, failures, _), boskos, _ = run_pool(["kube-agents-evals-7", "kube-agents-evals-8"], _GitHub(pulls={}, odd_bodies=odd))
                self.assertEqual(closed, {"kube-agents-evals-8": 0}, raw)
                self.assertIn("kube-agents-evals-7", failures)
                self.assertEqual(boskos.released, ["kube-agents-evals-7", "kube-agents-evals-8"])

    def test_a_release_that_fails_is_that_projects_failure_and_the_walk_goes_on(self):
        boskos = _Boskos(["kube-agents-evals-7", "kube-agents-evals-8"], release_errors={"kube-agents-evals-7": _http_error(502, BOSKOS)})
        with mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(_GitHub(), boskos)):
            closed, failures, _ = sweeper.sweep_pool(BOSKOS, OWNER, APP_ID, MAPPING, runner=_Gcloud())
        self.assertEqual(sorted(closed), ["kube-agents-evals-7", "kube-agents-evals-8"])
        self.assertIn("release failed", failures["kube-agents-evals-7"])
        self.assertEqual(boskos.released, ["kube-agents-evals-8"])

    def test_a_failed_release_does_not_replace_a_termination(self):
        def terminated(request, timeout=None):
            raise sweeper.Terminated("signal 15")

        boskos = _Boskos(["kube-agents-evals-7"], release_errors={"kube-agents-evals-7": OSError("boskos down")})
        with mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(terminated, boskos)):
            with self.assertRaises(sweeper.Terminated):
                sweeper.sweep_pool(BOSKOS, OWNER, APP_ID, MAPPING, runner=_Gcloud())

    def test_the_reset_names_what_it_returned_to_free(self):
        boskos = _Boskos(["kube-agents-evals-7"], stranded=["kube-agents-evals-9"])
        with mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(_GitHub(), boskos)):
            self.assertEqual(sweeper.boskos_reset_stranded(BOSKOS), ["kube-agents-evals-9"])

    def test_a_project_is_released_when_github_is_unreachable(self):
        def unreachable(request, timeout=None):
            raise OSError("connection reset")

        boskos = _Boskos(["kube-agents-evals-7"])
        with mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(unreachable, boskos)):
            _, failures, _ = sweeper.sweep_pool(BOSKOS, OWNER, APP_ID, MAPPING, runner=_Gcloud())
        self.assertEqual(list(failures), ["kube-agents-evals-7"])
        self.assertEqual(boskos.released, ["kube-agents-evals-7"])

    def test_a_pool_with_nothing_free_sweeps_nothing(self):
        (closed, failures, unmapped), boskos, github = run_pool([])
        self.assertEqual((closed, failures, unmapped), ({}, {}, []))
        self.assertEqual(github.calls, [])

    def test_a_repeated_offer_ends_the_walk_after_three(self):
        # Boskos may hand a just-released project straight back. The walk
        # stops after three in a row rather than looping for the job's window,
        # and each repeat is still released.
        free = ["kube-agents-evals-7"] + ["kube-agents-evals-7"] * 5 + ["kube-agents-evals-8"]
        (closed, _, _), boskos, _ = run_pool(free)
        self.assertEqual(list(closed), ["kube-agents-evals-7"])
        self.assertEqual(len(boskos.acquired), 1 + sweeper.BOSKOS_MAX_CONSECUTIVE_REPEATS)
        self.assertEqual(boskos.released, boskos.acquired)

    def test_every_run_first_frees_what_an_earlier_sweep_left_behind(self):
        # The one thing that could take a project out of the pool: a sweep
        # killed mid-hold. Boskos's own reset returns anything older than the
        # expiry to free before this run acquires a thing.
        _, boskos, _ = run_pool(["kube-agents-evals-7"])
        self.assertEqual(
            boskos.resets,
            [{"type": sweeper.BOSKOS_RESOURCE_TYPE, "state": "cleaning", "dest": "free", "expire": sweeper.BOSKOS_STRANDED_AFTER}],
        )
        self.assertEqual(boskos.order[0], "reset", "the reset must precede the first acquire")

    def test_a_reset_that_fails_does_not_stop_the_sweep(self):
        # A 500, and a 200 whose body is not JSON: both are reported and the
        # sweep goes on to acquire.
        for boskos in (_Boskos(["kube-agents-evals-7"], reset_error=_http_error(500, BOSKOS)), _Boskos(["kube-agents-evals-7"], reset_raw=b"<html>busy</html>")):
            with self.subTest(reset=boskos.reset_error or boskos.reset_raw):
                github = _GitHub(pulls=[agent_pull()])
                with mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(github, boskos)):
                    closed, failures, _ = sweeper.sweep_pool(BOSKOS, OWNER, APP_ID, MAPPING, runner=_Gcloud())
                self.assertEqual((closed, failures), ({"kube-agents-evals-7": 1}, {}))

    def test_a_termination_mid_sweep_releases_the_held_project(self):
        # Prow's SIGTERM, delivered while a repository is being read: the
        # exception unwinds through the hold and the project goes back to free.
        def terminated(request, timeout=None):
            raise sweeper.Terminated("signal 15")

        boskos = _Boskos(["kube-agents-evals-7", "kube-agents-evals-8"])
        with mock.patch.object(sweeper.urllib.request, "urlopen", _Cluster(terminated, boskos)):
            with self.assertRaises(sweeper.Terminated):
                sweeper.sweep_pool(BOSKOS, OWNER, APP_ID, MAPPING, runner=_Gcloud())
        self.assertEqual(boskos.acquired, ["kube-agents-evals-7"])
        self.assertEqual(boskos.released, ["kube-agents-evals-7"])

    def test_dry_run_holds_and_releases_without_closing(self):
        (closed, _, _), boskos, github = run_pool(["kube-agents-evals-7"], _GitHub(pulls=[agent_pull()]), dry_run=True)
        self.assertEqual(closed, {"kube-agents-evals-7": 1})
        self.assertEqual(github.keys("PATCH "), [])
        self.assertEqual(boskos.released, ["kube-agents-evals-7"])


class ExitCodeTest(unittest.TestCase):
    """main() turns every fault into a nonzero exit and a line on stderr."""

    def _main(self, argv, github=None, boskos=None, gcloud=None):
        cluster = _Cluster(github or _GitHub(), boskos or _Boskos(["kube-agents-evals-7"]))
        # The handler main() installs is process-wide; patched so the unittest
        # runner keeps its own SIGTERM behaviour after this class.
        # No --report, and no ARTIFACTS from the shell: a run here writes no file.
        env = {k: v for k, v in sweeper.os.environ.items() if k != sweeper.ARTIFACTS_ENV}
        with mock.patch.dict(sweeper.os.environ, env, clear=True), mock.patch.object(sweeper.urllib.request, "urlopen", cluster), mock.patch.object(
            sweeper.subprocess, "run", gcloud or _Gcloud()
        ), mock.patch.object(sweeper.signal, "signal") as installed, mock.patch.object(sweeper, "write_report") as written:
            rc = sweeper.main(argv + ["--ci-deploy-script", str(_CI_DEPLOY)])
        installed.assert_called_once_with(sweeper.signal.SIGTERM, sweeper._terminate)
        written.assert_not_called()
        return rc

    def test_a_clean_pool_sweep_exits_zero(self):
        argv = ["--pool", "--boskos-server", BOSKOS, "--boskos-owner", OWNER]
        self.assertEqual(self._main(argv, _GitHub(pulls=[agent_pull()])), 0)

    def test_a_project_that_could_not_be_swept_exits_one(self):
        argv = ["--pool", "--boskos-server", BOSKOS, "--boskos-owner", OWNER]
        self.assertEqual(self._main(argv, _GitHub(mint_error=_http_error(401))), 1)

    def test_a_termination_exits_with_the_signal_code_after_releasing(self):
        def terminated(request, timeout=None):
            raise sweeper.Terminated("signal 15")

        boskos = _Boskos(["kube-agents-evals-7"])
        argv = ["--pool", "--boskos-server", BOSKOS, "--boskos-owner", OWNER]
        self.assertEqual(self._main(argv, terminated, boskos), sweeper.TERMINATED_EXIT_CODE)
        self.assertEqual(boskos.released, ["kube-agents-evals-7"])

    def test_sigterm_is_turned_into_the_exception(self):
        with self.assertRaises(sweeper.Terminated):
            sweeper._terminate(15, None)

    def test_an_unreachable_boskos_exits_one(self):
        argv = ["--pool", "--boskos-server", BOSKOS, "--boskos-owner", OWNER]
        self.assertEqual(self._main(argv, boskos=_Boskos(error=OSError("connection refused"))), 1)

    def test_one_project_sweeps_its_mapped_repository_without_boskos(self):
        github = _GitHub(pulls=[agent_pull()])
        boskos = _Boskos(error=AssertionError("Boskos must not be asked"))
        self.assertEqual(self._main(["--project", PROJECT], github, boskos), 0)
        self.assertIn("PATCH /repos/%s/pulls/1" % REPO, github.keys("PATCH "))

    def test_one_unmapped_project_exits_one(self):
        self.assertEqual(self._main(["--project", "kube-agents-evals-99"]), 1)


if __name__ == "__main__":
    unittest.main()
