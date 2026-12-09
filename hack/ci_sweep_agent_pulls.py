#!/usr/bin/env python3
"""Close the platform agent's leftover pull requests in the pool's free projects.

A remediation scenario opens a pull request in the leased project's GitOps repo,
and nothing closed it. The next lease of that project meets its predecessor's:
`create_pull_request` in agents/platform/skills/submit-suggestion/scripts/
submit_suggestion.py treats "a pull request already exists" as success and
returns the old one's URL (#1755). The `pull_request_opened` check grades the
head commit, so an inherited pull request no longer passes as this run's work;
what it still costs is a repository that fills up, and a repetition reproducing
the same fix refused "nothing to commit" by the leftover branch.

Runs from a Prow periodic that executes only `main`, never a pull request's
code, as the backstop behind the in-job reset (hack/ci_reset_agent_pulls.py,
which the eval job runs at lease time and before every unit that may write):
a run killed hard leaves its last unit's pull request, and this closes it once
the project is free again. The credential is the agent's own GitHub App,
signed through each project's KMS key (the same key minty signs with
in-cluster), by a service account only this job runs as. The token is narrowed
at mint to one repository and the three writes made here (label, close, delete
the branch); the key never leaves KMS.

Which projects: the ones Boskos hands out as `free`. Each is acquired into a
`cleaning` state for as long as its sweep takes -- seconds, or minutes after a
gap, the hold heartbeated -- and released back to `free`, so a project a run
holds is never touched, and a run arriving mid-sweep waits at its own acquire.
No listing endpoint is needed and no run's state is read.

The writes are paced to GitHub's published burst limits for an App -- a second
between writes, 500 writes an hour -- with a budget of writes per run past which
the rest waits for the next run, logged and reported; a write GitHub refuses
under its limit is retried once after the Retry-After it asks for, and refused
again the run ends rather than visiting every project during the cooldown; a
read it refuses under its limit ends the run at once, since the cooldown covers
the next project's mint and listing too. Every run writes a
report beside the job's artifacts (write_report), which the CI health bot reads.

Two conditions, both required: authored by the agent's bot, and the head
branch in the repository itself rather than a fork. Not the branch name: the
agent names its own branches when it pushes with git from its sandbox, and
42 of the 60 pull requests open across the pool on 2026-10-01 carried no
`platform-agent/` prefix (#2260). A pull request carrying `audit:remediation`
is labelled `audit:stale-closed` before it is closed, which is how the fleet
audit tells a harness close from a human's refusal (#2228). The head branch
goes with the pull request: submit_suggestion.py starts from the remote
branch when it exists and refuses "nothing to commit" when the new tree
matches it (#1755 item 2). Every other branch but the default goes too: a
pool repository is a fixture nothing else keeps branches in, so a branch with
no open pull request is a leftover whatever its name.

`--forge gitlab` is the same pass over the pool's GitLab projects
(kube-agents#2394): the closer is hack/ci_gitlab_forge.py, the credential the
pool's one agent token read from Secret Manager, and the report
pull-sweep-gitlab.json. That pass has a second job, the only rotation-related
one anything automated does: it reads both tokens' expiry into the report
(gitlab_tokens) and warns from 30 days out, naming the token, so the yearly
human rotation is flagged while it can still be done with overlap
(docs/ci-pool-projects.md 5.6). A token that is merely due does not fail the
run -- a month of red sweeps would read as failed projects -- but one that is
dead or could not be checked does. CI health's read of the report is
kube-agents#2571.
"""

import argparse
import base64
import http.client
import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import boskos_pool  # noqa: E402

API_ROOT = "https://api.github.com"
GITHUB_API_VERSION = "2022-11-28"
USER_AGENT = "kube-agents-pull-sweep"
REQUEST_TIMEOUT_SECONDS = 30
# GitHub's secondary limits for one App: at least a second between writes, and
# no more than 500 content-generating requests an hour, answered otherwise with
# a 429 or a marked 403 for every call for some minutes. The App is the eval
# agent's own (EVAL_GITHUB_APP_ID): the eval runs open their remediation pull
# requests and write their ledger issues through the same installation, so the
# sweep takes a share of that hour, not the whole of it. A close and its branch
# delete are two writes; one run an hour at this budget is 40 of the 500, and
# a backlog drains across runs instead of in one burst. What a run leaves is
# logged and reported.
WRITE_PAUSE_SECONDS = 1.0
WRITE_BUDGET_PER_RUN = 40
# A pull request left unclosed will cost its close and its branch delete, and
# one more for the label when it is the audit's.
WRITES_PER_PULL_REQUEST = 2
# GitHub answers a limit with a 429, or with a 403 it marks: a Retry-After, a
# spent rate-limit budget in the headers, or a body naming a limit. Any other
# 403 (an archived repository, a protected branch) is that repository's fault,
# as before.
RATE_LIMITED_CODE = 403
TOO_MANY_REQUESTS_CODE = 429
RETRY_AFTER_HEADER = "Retry-After"
RATELIMIT_REMAINING_HEADER = "X-RateLimit-Remaining"
RATE_LIMIT_BODY_MARKERS = ("rate limit", "abuse detection")
# Without the header, or with one past this, a refused write waits this long
# once; refused again, the run ends rather than visiting every project during
# the cooldown.
RETRY_AFTER_DEFAULT_SECONDS = 60
RETRY_AFTER_MAX_SECONDS = 120
# The run's report, written last like the reconcile's (hack/fleet_reconcile.py),
# under Prow's artifacts when it sets ARTIFACTS: what the CI health bot names.
REPORT_FILE = "pull-sweep.json"
REPORT_SCHEMA_VERSION = 1
ARTIFACTS_ENV = "ARTIFACTS"
ISO_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
EXIT_NAME_OK = "ok"
EXIT_NAME_FAILED = "failed"
EXIT_NAME_TERMINATED = "terminated"
EXIT_NAME_ERROR = "error"
MODE_POOL = "pool"
MODE_PROJECT = "project"
# The pause between writes, a module attribute so a test can stand in for it.
pause = time.sleep

# The label the fleet audit puts on a remediation pull request it opened, and
# the one it reads back on a closed one to tell a harness close from a human's
# refusal (pr_closed_by_harness in agents/platform/skills/fleet-audit/scripts/
# audit_report.py). An unlabelled close retires that fix path in that
# repository for good (#2228 item 3). A test pins both literals to the audit's.
AUDIT_REMEDIATION_LABEL = "audit:remediation"
STALE_CLOSED_LABEL = "audit:stale-closed"

# GitHub rejects an App JWT whose exp is more than ten minutes out; nine leaves
# room for clock skew, and the backdated iat covers a slow runner.
JWT_LIFETIME_SECONDS = 540
JWT_BACKDATE_SECONDS = 60

# The App this signs as is the one the agent submits with (the project's row
# of MINTER_APPS_FILE, which hack/ci-deploy.sh deploys; a test pins
# DEFAULT_APP_ID to the provisioning script), so the author to close for is its own bot: the slug GET /app
# returns under the same JWT, plus this suffix. Read rather than written out,
# so a renamed App is followed instead of silently matching nothing.
BOT_LOGIN_SUFFIX = "[bot]"
DEFAULT_APP_ID = "4675512"
# Which App a project's repository is on: the pool's repositories can be
# spread over copies of the App, one per row of MINTER_APPS_FILE (App id, installation
# id, the version of the project's KMS key that holds the App's private key),
# MINTER_APP_SHARD_SIZE projects per row in number order, the rule
# hack/ci-deploy.sh deploys by (minter_app_for_project; a test holds the two
# sizes equal). One row serves the whole pool; with more, a project past the
# last row is swept as the first row's App, DEFAULT_APP_ID. An App id given on the command line stands for every project,
# with KMS_KEY_VERSION.
MINTER_APPS_FILE = pathlib.Path(__file__).resolve().parent / "eval" / "minter-apps.txt"
MINTER_APP_SHARD_SIZE = 10
MINTER_APP_ROW_FIELDS = 3
POOL_PROJECT_NUMBER_RE = re.compile(r"-([0-9]+)$")

# What this asks for: pull_requests to close, contents to delete the head
# branch (a ref delete is a contents write), issues to label an audit pull
# request before its close (labels ride the issues endpoint).
TOKEN_PERMISSIONS = {"pull_requests": "write", "contents": "write", "issues": "write"}
# GitHub's answers for a ref that is already gone: 422 "Reference does not
# exist", or 404. Neither is a failure -- the branch is what was wanted absent.
REF_GONE_CODES = (404, 422)

PER_PAGE = 100
# A bound rather than a budget: orders of magnitude above any pool repository,
# so a paging bug cannot spin here for the job's whole window.
MAX_PAGES = 20

# What GitHub answers when the installation lacks a permission the mint asked
# for. Its message is about the token, which reads as a code fault; the usual
# cause is an installation whose permissions were narrowed. Not the only one --
# 403 also covers a suspended installation (a 403 GitHub marks as its rate limit
# never reaches here: api() ends the run on it) -- so the error names both
# rather than asserting the first.
PERMISSION_NOT_GRANTED_CODES = (403, 422)

# Where every pool project keeps the App's private key: the import-only signing
# key terraform/examples/ci-pool-minter creates and provision_ci_pool_project.sh
# imports the PEM into. Version 1 is what the chart pins for minty
# (charts/kube-agents/values.yaml, githubMinter.kms.keyVersion); the ring is
# regional and the pool is provisioned in one region (REGION in hack/ci-env.sh).
KMS_LOCATION = "us-central1"
KMS_KEYRING = "github-token-minter-keyring"
KMS_KEY = "github-token-minter-key"
KMS_KEY_VERSION = "1"
# RS256 is PKCS#1 v1.5 over SHA-256, which is the key's algorithm
# (RSA_SIGN_PKCS1_2048_SHA256); gcloud hashes the input with this and signs.
KMS_DIGEST_ALGORITHM = "sha256"
GCLOUD_TIMEOUT_SECONDS = 60
GCLOUD_ERROR_CHARS = 300

# The Boskos walk itself is hack/boskos_pool.py, shared with the fleet
# reconcile. A project is held in BOSKOS_SWEEP_STATE only while its repository
# is being swept.
BOSKOS_DEFAULT_SERVER = boskos_pool.DEFAULT_SERVER
BOSKOS_RESOURCE_TYPE = boskos_pool.RESOURCE_TYPE
BOSKOS_SWEEP_STATE = "cleaning"
BOSKOS_MAX_CONSECUTIVE_REPEATS = boskos_pool.MAX_CONSECUTIVE_REPEATS
DEFAULT_BOSKOS_OWNER = "ci-kube-agents-pull-sweep"
# A sweep killed mid-hold (deadline, node loss) would leave its project in
# BOSKOS_SWEEP_STATE: not free, not busy, unusable. Each run starts by asking
# Boskos to return anything that has sat there longer than this to free -- its
# own /reset, a Go duration. Under the periodic's interval, so the very next
# run returns a strand. A live hold's LastUpdate is refreshed by the heartbeat,
# so a sweep that runs for minutes stays outside the window; only a dead run's
# is inside.
BOSKOS_STRANDED_AFTER = "5m"
TERMINATED_EXIT_CODE = boskos_pool.TERMINATED_EXIT_CODE
Terminated = boskos_pool.Terminated
_terminate = boskos_pool.terminate

# The project-to-repository mapping keeps its one home in hack/ci-deploy.sh; a
# dozen documents and scripts read it out of that file. The lines are
# `    <project>) echo "<owner>/<repo>" ;;` inside gitops_repo_for_project().
CI_DEPLOY_SCRIPT = pathlib.Path(__file__).resolve().parent / "ci-deploy.sh"
MAPPING_FUNCTION = "gitops_repo_for_project"
# The GitLab pass (--forge gitlab, kube-agents#2394): the same closes against
# each project's GitLab project, with the pool's one token pair read from
# Secret Manager in the project the runner identities live in -- nothing is
# minted and nothing is rotated (hack/ci_gitlab_forge.py says why). Its report
# is a file of its own so the GitHub pass's is never overwritten in a job that
# runs both.
FORGE_GITHUB = "github"
FORGE_GITLAB = "gitlab"
GITLAB_MAPPING_FUNCTION = "gitlab_project_for_project"
GITLAB_SECRETS_PROJECT = "kube-agents-prow"
GITLAB_AGENT_SECRET = "gitlab-agent-token"
GITLAB_LEDGER_SECRET = "gitlab-ledger-token"
GITLAB_REPORT_FILE = "pull-sweep-gitlab.json"
MAPPING_LINE_RE = re.compile(r'^\s+([A-Za-z0-9-]+)\)\s+echo "([^"/]+/[^"]+)"\s+;;\s*$')


class RateLimited(Exception):
    """GitHub refused the App under its burst limit -- a read once, or a write
    twice -- so the run ends here. `closed` is what the repository's sweep had
    closed before the refusal, for the report."""

    def __init__(self, message, closed=0):
        super().__init__(message)
        self.closed = closed


class WriteBudget:
    """The run's remaining writes. A close or a delete takes one, an audit's
    label and close take two together or not at all; when a take cannot be
    paid for, what it was for waits for the next run, counted in `left` as the
    writes it will need (a pull request left unclosed is its close and its
    delete, and its label when it is the audit's)."""

    def __init__(self, writes=None):
        self.budget = WRITE_BUDGET_PER_RUN if writes is None else writes
        self.remaining = self.budget
        self.left = 0
        self.exhausted_at = None

    def take(self, repo, writes_left_if_not=1, count=1):
        """Take `count` writes together, or none: a label whose close the
        budget could not then pay for would leave a pull request open and
        labelled, so the two are one take."""
        if self.remaining < count:
            if self.remaining <= 0 and self.exhausted_at is None:
                self.exhausted_at = repo
                print("  write budget for this run (%d) used up at %s; the rest waits for the next run" % (self.budget, repo), file=sys.stderr)
            elif self.remaining > 0:
                # One write left and a pair asked for: the pair waits, the
                # write stays for a single close or delete behind it.
                print("  %d write(s) left in this run's budget, %d asked for at %s; that one waits for the next run" % (self.remaining, count, repo), file=sys.stderr)
            self.left += writes_left_if_not
            return False
        self.remaining -= count
        return True


class SweepError(Exception):
    """A fault that stops one repository's sweep. The caller reports it;
    `closed` is what the sweep had closed before the fault, for the report."""

    def __init__(self, message, closed=0):
        super().__init__(message)
        self.closed = closed


def _b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=")


def minter_apps(path=MINTER_APPS_FILE):
    """The rows of MINTER_APPS_FILE as (App id, installation id, key version) strings."""
    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        fields = line.split("#", 1)[0].split()
        if not fields:
            continue
        if len(fields) != MINTER_APP_ROW_FIELDS or not all(field.isdigit() for field in fields):
            raise SweepError("%s line %d is not '<App id> <installation id> <KMS key version>'" % (path, number))
        rows.append(tuple(fields))
    if not rows:
        raise SweepError("%s names no token-minter App" % path)
    return rows


def minter_app_for(project, apps=None):
    """(App id, KMS key version) of the minter App whose installation holds `project`'s repository.

    One row serves the whole pool; with more, a project past the last row gets the first row's with a warning."""
    apps = minter_apps() if apps is None else apps
    numbered = POOL_PROJECT_NUMBER_RE.search(project)
    shard = (max(1, int(numbered.group(1))) - 1 if numbered else 0) // MINTER_APP_SHARD_SIZE
    if len(apps) == 1:
        shard = 0
    elif shard >= len(apps):
        print(
            "WARNING: %s is on minter App %d and %s has %d row(s); sweeping as minter App 1"
            % (project, shard + 1, MINTER_APPS_FILE.name, len(apps)),
            file=sys.stderr,
        )
        shard = 0
    app_id, _, key_version = apps[shard]
    return app_id, key_version


def kms_sign(project, signing_input, runner=subprocess.run, key_version=KMS_KEY_VERSION):
    """PKCS#1 v1.5 SHA-256 signature over `signing_input`, by the project's key.

    gcloud rather than the KMS REST API: the periodic's image is the Cloud SDK,
    Workload Identity is already wired for it, and the CLI hashes and signs in
    one call. `runner` is a seam for the tests.
    """
    with tempfile.TemporaryDirectory() as scratch:
        input_path = os.path.join(scratch, "signing-input")
        signature_path = os.path.join(scratch, "signature")
        with open(input_path, "wb") as handle:
            handle.write(signing_input)
        signed = runner(
            [
                "gcloud",
                "kms",
                "asymmetric-sign",
                "--project=%s" % project,
                "--location=%s" % KMS_LOCATION,
                "--keyring=%s" % KMS_KEYRING,
                "--key=%s" % KMS_KEY,
                "--version=%s" % key_version,
                "--digest-algorithm=%s" % KMS_DIGEST_ALGORITHM,
                "--input-file=%s" % input_path,
                "--signature-file=%s" % signature_path,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=GCLOUD_TIMEOUT_SECONDS,
        )
        if signed.returncode != 0:
            raise SweepError(
                "gcloud could not sign with %s's %s: %s"
                % (project, KMS_KEY, signed.stderr.decode()[:GCLOUD_ERROR_CHARS])
            )
        try:
            with open(signature_path, "rb") as handle:
                signature = handle.read()
        except OSError as exc:
            raise SweepError("gcloud wrote no signature for %s: %s" % (project, exc))
    if not signature:
        raise SweepError("gcloud wrote an empty signature for %s" % project)
    return signature


def app_jwt(app_id, project, runner=subprocess.run, key_version=KMS_KEY_VERSION):
    """An App JWT signed by the copy of the key in `project`'s KMS."""
    now = int(time.time())
    header = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64(
        json.dumps(
            {
                "iat": now - JWT_BACKDATE_SECONDS,
                "exp": now + JWT_LIFETIME_SECONDS,
                "iss": str(app_id),
            },
            separators=(",", ":"),
        ).encode()
    )
    signing_input = header + b"." + payload
    return (signing_input + b"." + _b64(kms_sign(project, signing_input, runner, key_version))).decode("ascii")


def api(method, path, authorization, body=None, limit_as_error=False):
    """One GitHub call. Returns the decoded body, or None when it is empty.

    A refusal GitHub marks as its burst limit ends the run (RateLimited): the
    cooldown covers every repository, so the next project's mint or listing
    would meet it too. `write()` asks for the HTTPError instead, to wait what
    GitHub asks and try once more."""
    data = None
    headers = {
        "Authorization": authorization,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
        "User-Agent": USER_AGENT,
    }
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(API_ROOT + path, method=method, headers=headers, data=data)
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        boskos_pool.error_body(exc)
        if not limit_as_error and is_rate_limited(exc):
            raise RateLimited("GitHub refused %s %s under its rate limit (%s)" % (method, path, boskos_pool.describe(exc)))
        raise
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError as exc:
        # A 200 whose body is not JSON (an intermediary's page mid-incident):
        # one repository's fault, reported as such rather than as a traceback.
        raise SweepError("GitHub answered %s %s with a body that is not JSON: %s" % (method, path, exc))


def open_pulls(repo, authorization):
    """Every open pull request in the repository, by page."""
    found = []
    for page in range(1, MAX_PAGES + 1):
        batch = api(
            "GET",
            "/repos/%s/pulls?state=open&per_page=%d&page=%d" % (repo, PER_PAGE, page),
            authorization,
        )
        if not isinstance(batch, list) or not all(isinstance(pull, dict) for pull in batch):
            # A 200 that is not a list of pull requests (an object, a null, an
            # empty body): a fault to report, never "closed 0" over a
            # repository that was not read. GitHub's last page is `[]`.
            raise SweepError("GitHub answered the pull-request listing for %s with a body that is not a list of pull requests" % repo)
        if not batch:
            break
        found.extend(batch)
        if len(batch) < PER_PAGE:
            break
    return found


def is_agent_pull_request(pull, repo, bot_login):
    """Authored by the agent's bot, from a branch in the repository itself.

    Not the branch name: forge.py's prefix is a convention two skills follow
    and the agent's own `git push` does not, so it is a read filter there and
    no test of ownership here. A fork's branch is never the agent's.
    """
    head = pull.get("head") or {}
    head_repo = (head.get("repo") or {}).get("full_name") or ""
    author = (pull.get("user") or {}).get("login") or ""
    return author.lower() == bot_login.lower() and head_repo.lower() == repo.lower()


def is_audit_pull_request(pull):
    """Carries the fleet audit's remediation label, so a close must be labelled."""
    return any((label or {}).get("name") == AUDIT_REMEDIATION_LABEL for label in pull.get("labels") or [] if isinstance(label, dict))


def scoped_token(app_id, project, repo, runner=subprocess.run):
    """(token, bot login): a token for this repository alone, and who the App is.

    The installation is resolved from the repository rather than passed in: one
    App serves the whole pool, and a hardcoded id is a silent 404 on every
    repository but one. The token is narrowed twice -- to this one repository,
    and to TOKEN_PERMISSIONS -- so the sweep never holds the reach the App has.
    The author to close for comes from the same credential: GET /app under the
    JWT names the App's slug, and its pull requests are authored by that plus
    BOT_LOGIN_SUFFIX.
    """
    key_version = KMS_KEY_VERSION
    if app_id is None:
        app_id, key_version = minter_app_for(project)
    bearer = "Bearer " + app_jwt(app_id, project, runner, key_version)
    try:
        slug = _field(api("GET", "/app", bearer), "slug", "the App lookup", repo)
        installation = _field(api("GET", "/repos/%s/installation" % repo, bearer), "id", "the installation lookup", repo)
    except urllib.error.HTTPError as exc:
        # 401: the key in this project's KMS is not App app_id's. 404: the App
        # is not installed on this repository, an onboarding gap rather than a
        # fault here.
        raise SweepError(
            "GitHub answered HTTP %d (%s) locating App %s and its installation on %s"
            % (exc.code, exc.reason, app_id, repo)
        )
    try:
        minted = api(
            "POST",
            "/app/installations/%s/access_tokens" % installation,
            bearer,
            {"repositories": [repo.split("/")[-1]], "permissions": dict(TOKEN_PERMISSIONS)},
        )
    except urllib.error.HTTPError as exc:
        if exc.code in PERMISSION_NOT_GRANTED_CODES:
            raise SweepError(
                "App %s cannot mint %s on %s (HTTP %d). Usually the installation no longer "
                "holds the permission, and an organisation owner restores it in settings; the "
                "same code also answers a suspended installation."
                % (app_id, sorted(TOKEN_PERMISSIONS), repo, exc.code)
            )
        raise SweepError(
            "GitHub answered HTTP %d (%s) minting for App %s on %s"
            % (exc.code, exc.reason, app_id, repo)
        )
    return _field(minted, "token", "the token mint", repo), slug + BOT_LOGIN_SUFFIX


def _field(payload, key, what, repo):
    """`payload[key]` from a JSON object, or a SweepError naming the shapeless answer."""
    if not isinstance(payload, dict) or key not in payload or payload[key] in (None, ""):
        raise SweepError("GitHub answered %s for %s without a %r field" % (what, repo, key))
    return payload[key]


CALL_FAULTS = (urllib.error.HTTPError, OSError, http.client.HTTPException, SweepError)


def retry_after(exc):
    """Seconds GitHub asked for, bounded; the default when it named none."""
    raw = (getattr(exc, "headers", None) or {}).get(RETRY_AFTER_HEADER)
    try:
        seconds = int(raw)
    except (TypeError, ValueError):
        return RETRY_AFTER_DEFAULT_SECONDS
    return max(0, min(seconds, RETRY_AFTER_MAX_SECONDS))


_retry_after = retry_after


def is_rate_limited(exc):
    """A 429, or a 403 GitHub marks as its burst limit rather than a permission."""
    if exc.code == TOO_MANY_REQUESTS_CODE:
        return True
    if exc.code != RATE_LIMITED_CODE:
        return False
    headers = getattr(exc, "headers", None) or {}
    if headers.get(RETRY_AFTER_HEADER) is not None or str(headers.get(RATELIMIT_REMAINING_HEADER, "")).strip() == "0":
        return True
    body = boskos_pool.error_body(exc).lower()
    return any(marker in body for marker in RATE_LIMIT_BODY_MARKERS)


def write(method, path, authorization, body=None):
    """One GitHub write, paced. A refusal GitHub marks as its burst limit (a
    429, or a 403 with its markers) is waited out once, for what it asks, and
    tried again; refused again, the run ends here rather than visiting every
    project during the cooldown. Any other error is the caller's, as before."""
    try:
        try:
            return api(method, path, authorization, body, limit_as_error=True)
        except urllib.error.HTTPError as exc:
            if not is_rate_limited(exc):
                raise
            wait = retry_after(exc)
            print("  %s %s refused (%s); waiting %ds before one retry" % (method, path, boskos_pool.describe(exc), wait), file=sys.stderr)
            pause(wait)
            try:
                return api(method, path, authorization, body, limit_as_error=True)
            except urllib.error.HTTPError as again:
                if not is_rate_limited(again):
                    raise
                raise RateLimited("GitHub refused %s %s twice (%s)" % (method, path, boskos_pool.describe(again)))
    finally:
        # After every attempt, refused ones included: the second between writes
        # is what keeps the next one under the limit.
        pause(WRITE_PAUSE_SECONDS)


def delete_branch(repo, ref, authorization):
    """Delete `ref` (a branch name) from the repository. Already gone is fine."""
    try:
        write("DELETE", "/repos/%s/git/refs/heads/%s" % (repo, urllib.parse.quote(ref, safe="/")), authorization)
    except urllib.error.HTTPError as exc:
        if exc.code not in REF_GONE_CODES:
            raise


def leftover_branches(repo, authorization):
    """Every branch in the repository but its default one."""
    default = _field(api("GET", "/repos/%s" % repo, authorization), "default_branch", "the repository lookup", repo)
    names = []
    for page in range(1, MAX_PAGES + 1):
        batch = api("GET", "/repos/%s/branches?per_page=%d&page=%d" % (repo, PER_PAGE, page), authorization)
        if not isinstance(batch, list) or not all(isinstance(branch, dict) for branch in batch):
            raise SweepError("GitHub answered the branch listing for %s with a body that is not a list of branches" % repo)
        names.extend(str(branch.get("name") or "") for branch in batch)
        if len(batch) < PER_PAGE:
            break
    return [name for name in names if name and name != default]


def close_agent_pulls(repo, authorization, bot_login, dry_run=False, budget=None):
    """Close every open pull request `bot_login` owns, and delete its branch --
    and every other branch but the default, whatever an earlier run named it.

    Returns (closed, deleted, unclosed, undeleted): the counts, the numbers
    that would not close, and the branches that would not delete. With a
    `budget` (the pool walk's), each write takes one from it and a write it
    cannot pay for is left for the next run; without one (a hand run of one
    project) every write is made, paced. A RateLimited from a write ends the
    sweep of this repository and is the caller's to end the run on.
    """
    closed = 0
    deleted = 0
    unclosed = []
    undeleted = []
    try:
        pulls = open_pulls(repo, authorization)
        still_open = set()
        gone = set()
        deferred = set()
        for pull in pulls:
            if not is_agent_pull_request(pull, repo, bot_login):
                # Only a head in this repository keeps a branch here (a fork's
                # head shares a name with nothing the branch pass could reach),
                # and the base always: GitHub closes a pull request whose base
                # branch is deleted.
                head = pull.get("head") or {}
                if str((head.get("repo") or {}).get("full_name") or "").lower() == repo.lower():
                    still_open.add(str(head.get("ref") or ""))
                still_open.add(str((pull.get("base") or {}).get("ref") or ""))
                continue
            number = pull["number"]
            ref = pull["head"]["ref"]
            audit = is_audit_pull_request(pull)
            print("  #%s (%s)%s" % (number, ref, " audit, labelled first" if audit else ""))
            if dry_run:
                closed += 1
                gone.add(ref)
                continue
            # The label's write and the close's are one take from the budget,
            # before either is made: a label spent on a pull request the close
            # cannot then pay for would leave it open and labelled, and
            # "labelled" and "closed" go together or not at all.
            needed = WRITES_PER_PULL_REQUEST + int(audit)
            if budget is not None and not budget.take(repo, writes_left_if_not=needed, count=1 + int(audit)):
                still_open.add(ref)
                continue
            # Each close stands alone. One that fails is reported and the sweep
            # carries on: giving up here would leave every later pull request open,
            # which is the thing being fixed. HTTPException covers a response cut
            # short mid-read, which urllib does not raise as OSError.
            # The audit's label goes on before the close, never after: a close
            # the audit reads back unlabelled is a human's refusal to it, so a
            # label that will not stick leaves the pull request open instead.
            try:
                if audit:
                    write("POST", "/repos/%s/issues/%s/labels" % (repo, number), authorization, {"labels": [STALE_CLOSED_LABEL]})
                write(
                    "PATCH",
                    "/repos/%s/pulls/%s" % (repo, number),
                    authorization,
                    {"state": "closed"},
                )
            except RateLimited as exc:
                exc.closed = closed
                raise
            except CALL_FAULTS as exc:
                print("  #%s did not close (%s)" % (number, boskos_pool.describe(exc)), file=sys.stderr)
                unclosed.append(number)
                still_open.add(ref)
                continue
            closed += 1
            # The branch only after the close: a branch deleted first would leave
            # the pull request open on a head that no longer exists. A branch the
            # budget cannot pay for is a closed pull request's, which the next
            # run's branch pass below deletes.
            if budget is not None and not budget.take(repo):
                deferred.add(ref)
                continue
            try:
                delete_branch(repo, ref, authorization)
                deleted += 1
                gone.add(ref)
            except RateLimited as exc:
                exc.closed = closed
                raise
            except CALL_FAULTS as exc:
                print("  #%s closed but %s was not deleted (%s)" % (number, ref, boskos_pool.describe(exc)), file=sys.stderr)
                undeleted.append(ref)
        # Branches an earlier run left behind -- a delete that failed, a job killed
        # between a close and its delete, a push whose pull request never opened
        # -- belong to no open pull request, which no listing of those finds. So
        # the branches are listed too: every one but the default goes, whatever
        # its name, unless an open pull request (anyone's) still has it as head.
        try:
            leftover_refs = leftover_branches(repo, authorization)
        except RateLimited as exc:
            # The first call after a burst of writes is where a refusal lands.
            exc.closed = closed
            raise
        for ref in leftover_refs:
            if ref in gone or ref in still_open or ref in undeleted or ref in deferred:
                continue
            print("  branch %s (no open pull request)" % ref)
            if dry_run:
                deleted += 1
                continue
            if budget is not None and not budget.take(repo):
                continue
            try:
                delete_branch(repo, ref, authorization)
                deleted += 1
            except RateLimited as exc:
                exc.closed = closed
                raise
            except CALL_FAULTS as exc:
                print("  %s was not deleted (%s)" % (ref, boskos_pool.describe(exc)), file=sys.stderr)
                undeleted.append(ref)
    except Terminated as exc:
        # Prow's signal mid-repository: what was closed before it goes with it.
        exc.closed = closed
        raise
    return closed, deleted, unclosed, undeleted


def sweep_repo(project, repo, app_id, dry_run=False, runner=subprocess.run, budget=None):
    """Close the agent's leftovers in one project's repository; returns the count."""
    token, bot_login = scoped_token(app_id, project, repo, runner)
    closed, deleted, unclosed, undeleted = close_agent_pulls(repo, "token " + token, bot_login, dry_run=dry_run, budget=budget)
    verb = "would close" if dry_run else "closed"
    print(
        "%s %d pull request(s) by %s and %s %d branch(es) in %s"
        % (verb, closed, bot_login, "would delete" if dry_run else "deleted", deleted, repo)
    )
    faults = []
    if unclosed:
        faults.append("left %d pull request(s) open: %s" % (len(unclosed), ", ".join("#%s" % n for n in unclosed)))
    if undeleted:
        faults.append("left %d branch(es): %s" % (len(undeleted), ", ".join(undeleted)))
    if faults:
        raise SweepError("%s: %s" % (repo, "; ".join(faults)), closed=closed)
    return closed


def pool_repos(ci_deploy_script=CI_DEPLOY_SCRIPT, function=MAPPING_FUNCTION):
    """{project: owner/repo} from gitops_repo_for_project() in hack/ci-deploy.sh,
    or from gitlab_project_for_project() when `function` names it."""
    mapping = {}
    inside = False
    for line in pathlib.Path(ci_deploy_script).read_text(encoding="utf-8").splitlines():
        if line.startswith(function + "()"):
            inside = True
            continue
        if inside and line.startswith("}"):
            break
        if inside:
            match = MAPPING_LINE_RE.match(line)
            if match:
                mapping[match.group(1)] = match.group(2)
    if not mapping:
        raise SweepError("no %s() mapping found in %s" % (function, ci_deploy_script))
    return mapping


def gitlab_secret(name, runner=subprocess.run):
    """One of the pool's GitLab tokens, read from Secret Manager through gcloud
    (the periodic's image is the Cloud SDK and its identity holds the read).
    Captured, never an argument: it is in no `ps` and no log."""
    read = runner(
        ["gcloud", "secrets", "versions", "access", "latest", "--secret=%s" % name, "--project=%s" % GITLAB_SECRETS_PROJECT],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=GCLOUD_TIMEOUT_SECONDS,
    )
    if read.returncode != 0:
        raise SweepError(
            "gcloud could not read %s/%s: %s (docs/ci-pool-projects.md 5.6: the sweeper holds secretAccessor there)"
            % (GITLAB_SECRETS_PROJECT, name, read.stderr.decode()[:GCLOUD_ERROR_CHARS])
        )
    # One printable line or nothing: a value with a line break inside would
    # be refused by http.client with the value in the error text, and that
    # text ends up in the report, a Prow artifact. A value that is not even
    # text is the same refusal, not a decode traceback.
    try:
        token = read.stdout.decode().strip()
    except UnicodeDecodeError:
        token = ""
    if not token or any(ch.isspace() or not ch.isprintable() for ch in token):
        raise SweepError("%s/%s is empty or is not one token on one line; store the bare token (docs/ci-pool-projects.md 5.6)" % (GITLAB_SECRETS_PROJECT, name))
    return token


def _token_fault(name, exc):
    """One line naming the secret, for a token that answered badly."""
    if isinstance(exc, urllib.error.HTTPError) and exc.code == 401:
        return "the token in %s no longer authenticates (HTTP 401): it has expired or been revoked; create a new one (docs/ci-pool-projects.md 5.6)" % name
    if isinstance(exc, urllib.error.HTTPError):
        return "GitLab answered HTTP %d (%s) looking up the token in %s" % (exc.code, exc.reason, name)
    return "the token in %s could not be checked: %s" % (name, exc)


def gitlab_token_expiry(runner=subprocess.run, today=None, entries=None):
    """What each of the pool's two tokens says about its own expiry; the agent
    token's value is returned too, for the sweep. Entries land in `entries`
    (the run's list, when the caller passes it) as each is computed, so a
    report written after a fault still carries the ones that were read.

    The lookup authenticates with the token it asks about, so a token that
    has expired or been revoked answers 401 here: the case this pass exists
    to name. The agent token's fault ends the run, since nothing can be swept
    without it; the ledger token is read for its expiry only, so its fault is
    recorded as a due entry and the walk goes on."""
    import ci_gitlab_forge as gitlab

    entries = entries if entries is not None else []
    agent = gitlab_secret(GITLAB_AGENT_SECRET, runner)
    for secret, needed in ((GITLAB_AGENT_SECRET, True), (GITLAB_LEDGER_SECRET, False)):
        name = "%s/%s" % (GITLAB_SECRETS_PROJECT, secret)
        try:
            token = agent if needed else gitlab_secret(GITLAB_LEDGER_SECRET, runner)
            entry = gitlab.token_expiry(token, today=today)
        except gitlab.RateLimited as exc:
            raise RateLimited("looking up the token in %s: %s" % (name, exc))
        except (urllib.error.HTTPError, OSError, http.client.HTTPException, subprocess.SubprocessError, gitlab.ResetError, ValueError, SweepError) as exc:
            if needed:
                raise SweepError(_token_fault(name, exc))
            entries.append({"name": secret, "secret": name, "scopes": [], "expires_at": None, "days_left": None, "active": False, "warn": True, "urgent": True, "error": _token_fault(name, exc)})
            continue
        entry["secret"] = name
        entries.append(entry)
    return agent, entries


def sweep_gitlab_project(project, path, token, dry_run=False):
    """Close the agent's leftovers in one project's GitLab project; returns the count."""
    import ci_gitlab_forge as gitlab

    record = gitlab.empty_record()
    try:
        gitlab.reset_merge_requests(path, project, "sweep", "sweep", token, dry_run, record)
    except Terminated as exc:
        # As the GitHub closer does: the report written on the way out counts
        # what this project's sweep had closed before the signal.
        exc.closed = len(record["closed"])
        raise
    except gitlab.RateLimited as exc:
        # Raised only once a request stayed refused through the module's
        # Retry-After waits (a single 429 is waited out there and the project
        # carries on, kube-agents#5215). Then the GitHub pass's rule: the run
        # ends, and the projects Boskos still hands out are held and released
        # untouched.
        raise RateLimited(str(exc), closed=len(record["closed"]))
    except gitlab.ResetError as exc:
        # The module's refusals (a path outside the pool, a lookup without a
        # default branch, a listing that is not a list) are this project's
        # fault, reported like any other and the walk goes on.
        raise SweepError("%s: %s" % (path, exc), closed=len(record["closed"]))
    # A dry run counts what it would close, as the GitHub pass's does.
    closed = record["open_before"] if dry_run else len(record["closed"])
    faults = []
    if record["unclosed"]:
        faults.append("left %d merge request(s) open: %s" % (len(record["unclosed"]), ", ".join("!%s" % n for n in record["unclosed"])))
    if record["undeleted"]:
        faults.append("left %d branch(es): %s" % (len(record["undeleted"]), ", ".join(record["undeleted"])))
    if faults:
        raise SweepError("%s: %s" % (path, "; ".join(faults)), closed=closed)
    return closed


def boskos_reset_stranded(server):
    """Projects an earlier sweep left in the sweep state, returned to free."""
    return boskos_pool.reset_stranded(server, BOSKOS_SWEEP_STATE, BOSKOS_STRANDED_AFTER, "sweep")


def sweep_pool(server, owner, app_id, mapping, dry_run=False, runner=subprocess.run, report=None, forge=FORGE_GITHUB, gitlab_token=None):
    """Sweep every project Boskos will hand out as free, once each.

    Returns (closed_by_project, failures_by_project, unmapped). A project is
    released in every path, including a fault mid-sweep; holding one would take
    it out of the pool until a human noticed. `report`, a dict, receives what
    the run left for the next one (`left`) and why it ended early, if it did
    (`ended_early`).
    """
    boskos_reset_stranded(server)
    # The run's record is filled as it goes, in the caller's dict when given,
    # so a report written after a termination or a crash names what was done.
    report = report if report is not None else {}
    closed = report.setdefault("closed", {})
    failures = report.setdefault("failures", {})
    unmapped = report.setdefault("unmapped", [])
    skipped = report.setdefault("skipped", [])
    report.setdefault("left", 0)
    report.setdefault("ended_early", None)
    budget = WriteBudget()

    def visit(name):
        repo = mapping.get(name)
        if not repo:
            print("skipping %s: maps to no GitOps repository" % name)
            unmapped.append(name)
            return
        if report["ended_early"]:
            # GitHub's cooldown covers every repository; the project is held
            # and released so the walk still ends, and nothing is asked of it.
            print("skipping %s: %s" % (name, report["ended_early"]))
            skipped.append(name)
            return
        print("sweeping %s (%s)" % (name, repo))
        try:
            if forge == FORGE_GITLAB:
                closed[name] = sweep_gitlab_project(name, repo, gitlab_token, dry_run=dry_run)
            else:
                closed[name] = sweep_repo(name, repo, app_id, dry_run=dry_run, runner=runner, budget=budget)
        except RateLimited as exc:
            print("  %s: %s" % (name, exc), file=sys.stderr)
            if exc.closed:
                closed[name] = exc.closed
            failures[name] = str(exc)
            report["ended_early"] = str(exc)
        except Terminated as exc:
            # Recorded, then re-raised: the report written on the way out
            # names this project and its closes, as the reconcile's does.
            if getattr(exc, "closed", 0):
                closed[name] = exc.closed
            failures[name] = "terminated mid-sweep (%s)" % exc
            raise
        except (
            SweepError,
            urllib.error.HTTPError,
            OSError,
            http.client.HTTPException,
            subprocess.SubprocessError,
        ) as exc:
            print("  %s: %s" % (name, boskos_pool.describe(exc)), file=sys.stderr)
            if getattr(exc, "closed", 0):
                closed[name] = exc.closed
            failures[name] = boskos_pool.describe(exc)
        finally:
            report["left"] = budget.left

    # The hold is heartbeated: one repository's sweep can now run for minutes
    # (paced writes, a Retry-After wait), and the pool's reaper frees a hold
    # not updated for about five minutes.
    boskos_pool.walk(server, owner, BOSKOS_SWEEP_STATE, len(mapping), visit, heartbeat=True, release_failures=failures)
    print(
        "swept %d project(s): closed %d pull request(s), %d failed, %d unmapped, %d skipped, %d write(s) left for the next run"
        % (len(set(closed) | set(failures)), sum(closed.values()), len(failures), len(unmapped), len(skipped), budget.left)
    )
    return closed, failures, unmapped


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--app-id", default=None, help="the agent's GitHub App id (default: each project's row in %s)" % MINTER_APPS_FILE.name
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="report what would close, change nothing"
    )
    parser.add_argument(
        "--ci-deploy-script",
        default=str(CI_DEPLOY_SCRIPT),
        help="where gitops_repo_for_project() lives (default: beside this script)",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--pool", action="store_true", help="sweep every project Boskos reports free"
    )
    mode.add_argument("--project", help="sweep one project, without asking Boskos")
    parser.add_argument(
        "--repo", help="with --project: owner/name to sweep instead of the mapped repository"
    )
    parser.add_argument(
        "--boskos-server",
        default=os.environ.get("BOSKOS_SERVER", BOSKOS_DEFAULT_SERVER),
        help="Boskos endpoint (default: $BOSKOS_SERVER, else the in-cluster service)",
    )
    parser.add_argument(
        "--boskos-owner",
        default=os.environ.get("BOSKOS_OWNER") or DEFAULT_BOSKOS_OWNER,
        help="owner name the acquisitions are recorded under",
    )
    parser.add_argument(
        "--report",
        default=None,
        help="where to write the run's report (default: $%s/%s, or $%s/%s under --forge gitlab, when Prow sets it, else nowhere)"
        % (ARTIFACTS_ENV, REPORT_FILE, ARTIFACTS_ENV, GITLAB_REPORT_FILE),
    )
    parser.add_argument(
        "--forge", choices=(FORGE_GITHUB, FORGE_GITLAB), default=FORGE_GITHUB,
        help="github (default): the App-signed sweep of the GitHub repositories; gitlab: the pool's GitLab projects with the shared token, plus its expiry warning",
    )
    args = parser.parse_args(argv)
    if args.report is None:
        args.report = default_report_path(args.forge)
    signal.signal(signal.SIGTERM, _terminate)
    started = time.time()
    run = {"closed": {}, "failures": {}, "unmapped": [], "skipped": [], "left": 0, "ended_early": None, "gitlab_tokens": []}
    code = None
    error = None
    try:
        code, error = _run(args, run)
        return code
    except Terminated as exc:
        error = "terminated (%s); held projects were released unless named above" % exc
        due = _due_lines(run)
        if due:
            error = "%s; %s" % (error, "; ".join(due))
        print("ERROR: %s" % error, file=sys.stderr)
        code = TERMINATED_EXIT_CODE
        return code
    except BaseException as exc:
        error = "%s: %s" % (type(exc).__name__, exc)
        raise
    finally:
        if args.report:
            write_report(args.report, args, run, code, error, started)


def _run(args, run):
    """The sweep itself; (exit code, error line or None)."""
    try:
        gitlab = args.forge == FORGE_GITLAB
        mapping = pool_repos(args.ci_deploy_script, GITLAB_MAPPING_FUNCTION if gitlab else MAPPING_FUNCTION)
        gitlab_token = None
        if gitlab:
            # Read once for the run, and both tokens' expiry with it: the
            # warning is this pass's second job, and it rides on every exit
            # below (_with_expiry), so a run that is red for a project still
            # names a token that is due.
            gitlab_token, _ = gitlab_token_expiry(subprocess.run, entries=run["gitlab_tokens"])
            for entry in run["gitlab_tokens"]:
                line = _expiry_line(entry)
                if line:
                    print("WARNING: %s" % line, file=sys.stderr)
        if args.project:
            repo = args.repo or mapping.get(args.project)
            if not repo:
                raise SweepError("%s maps to no GitOps repository" % args.project)
            # A hand run: paced, but every write is made; there is no next run.
            try:
                if gitlab:
                    run["closed"][args.project] = sweep_gitlab_project(args.project, repo, gitlab_token, dry_run=args.dry_run)
                else:
                    run["closed"][args.project] = sweep_repo(args.project, repo, args.app_id, dry_run=args.dry_run, runner=subprocess.run)
            except SweepError as exc:
                # The project's own fault (a refused close, a mint the App
                # cannot make); a mapping fault is raised before this branch
                # and is the run's, not the project's.
                if getattr(exc, "closed", 0):
                    run["closed"][args.project] = exc.closed
                run["failures"][args.project] = str(exc)
                return _with_expiry(run, str(exc))
            except RateLimited as exc:
                if exc.closed:
                    run["closed"][args.project] = exc.closed
                run["failures"][args.project] = str(exc)
                run["ended_early"] = str(exc)
                return _with_expiry(run, str(exc))
            except Terminated as exc:
                if getattr(exc, "closed", 0):
                    run["closed"][args.project] = exc.closed
                run["failures"][args.project] = "terminated mid-sweep (%s)" % exc
                raise
            except (urllib.error.HTTPError, OSError, http.client.HTTPException) as exc:
                # A listing the forge refused or a connection that outlasted
                # the retries: the project's failure, recorded as the pool
                # walk records it, so the report's counts match the exit.
                run["failures"][args.project] = boskos_pool.describe(exc)
                return _with_expiry(run, "%s: %s" % (args.project, boskos_pool.describe(exc)))
            return _expiry_verdict(run)
        _, failures, _ = sweep_pool(
            args.boskos_server,
            args.boskos_owner,
            args.app_id,
            mapping,
            dry_run=args.dry_run,
            runner=subprocess.run,
            report=run,
            forge=args.forge,
            gitlab_token=gitlab_token,
        )
        if failures:
            return _with_expiry(run, "%d project(s) not fully swept: %s" % (len(failures), ", ".join(sorted(failures))))
        return _expiry_verdict(run)
    except RateLimited as exc:
        # The token lookup's own limit (the per-project ones are caught
        # above): the run ends here as any other limit ends it.
        run["ended_early"] = str(exc)
        return _with_expiry(run, str(exc))
    except (SweepError, boskos_pool.BoskosError) as exc:
        return _with_expiry(run, str(exc))
    except urllib.error.HTTPError as exc:
        return _with_expiry(run, "HTTP %d (%s) from %s: %s" % (exc.code, exc.reason, exc.url, boskos_pool.error_body(exc)))
    except (OSError, http.client.HTTPException, subprocess.SubprocessError) as exc:
        return _with_expiry(run, "could not reach a service (%s: %s)" % (type(exc).__name__, exc))


def _expiry_line(entry):
    import ci_gitlab_forge as gitlab

    if entry.get("error"):
        return entry["error"]
    return gitlab.expiry_message(entry, entry.get("secret", ""))


def _due_lines(run):
    return [line for line in (_expiry_line(e) for e in run.get("gitlab_tokens") or []) if line]


def _expiry_verdict(run):
    """A clean sweep stays clean while a token is merely due: the report and
    the WARNING line at the start of the run name it, and CI health carries
    the report's entry, so a yearly step does not read as thirty days of
    failed sweeps. A token that is dead or could not be checked still fails
    the run: nothing can grade or sweep with it."""
    faults = [_expiry_line(e) for e in run.get("gitlab_tokens") or [] if e.get("error") or not e.get("active", True)]
    faults = [line for line in faults if line]
    if not faults:
        return 0, None
    error = "; ".join(faults)
    print("ERROR: %s" % error, file=sys.stderr)
    return 1, error


def _with_expiry(run, error):
    """A failed run's error line, with a token that is due appended: a run that
    is red for a project must not hide the rotation it is also announcing."""
    due = _due_lines(run)
    if due:
        error = "%s; %s" % (error, "; ".join(due))
    print("ERROR: %s" % error, file=sys.stderr)
    return 1, error


def default_report_path(forge=FORGE_GITHUB):
    artifacts = os.environ.get(ARTIFACTS_ENV)
    name = GITLAB_REPORT_FILE if forge == FORGE_GITLAB else REPORT_FILE
    return str(pathlib.Path(artifacts) / name) if artifacts else None


def write_report(path, args, run, code, error, started):
    """The run as one JSON document, written last: what the CI health bot names."""
    names = {0: EXIT_NAME_OK, 1: EXIT_NAME_FAILED, TERMINATED_EXIT_CODE: EXIT_NAME_TERMINATED}
    outcomes = {}
    for project, count in sorted(run["closed"].items()):
        outcomes[project] = {"closed": count}
    for project, text in sorted(run["failures"].items()):
        outcomes.setdefault(project, {})["error"] = text
    document = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "forge": getattr(args, "forge", FORGE_GITHUB),
        "mode": MODE_PROJECT if args.project else MODE_POOL,
        "dry_run": bool(args.dry_run),
        "started_at": time.strftime(ISO_UTC_FORMAT, time.gmtime(started)),
        "finished_at": time.strftime(ISO_UTC_FORMAT, time.gmtime(time.time())),
        "exit": names.get(code, EXIT_NAME_ERROR),
        "exit_code": code,
        "error": error,
        "ended_early": run.get("ended_early"),
        "projects": len(outcomes),
        "closed": sum(run["closed"].values()),
        "failed": len(run["failures"]),
        "unmapped": list(run["unmapped"]),
        "skipped": list(run.get("skipped") or []),
        "left_for_next_run": run.get("left", 0),
        "outcomes": outcomes,
        "gitlab_tokens": list(run.get("gitlab_tokens") or []),
    }
    try:
        pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(path).write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        print("WARNING: could not write the report to %s (%s)" % (path, exc), file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
