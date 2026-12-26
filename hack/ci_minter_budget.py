#!/usr/bin/env python3
"""Publish each minter App installation's remaining hourly GitHub budget.

Every pool project mints the eval agent's tokens through its own Minty broker,
from its row's token-minter App (hack/eval/minter-apps.txt, ten projects per
App), and every such token spends that App installation's hourly REST budget.
Concurrent eval runs on one row exhaust it, and the agent's credential refresh
then fails mid-repetition (gke-labs/kube-agents#8457). The eval job pauses a
unit before its start when its own App's budget is low (minter_budget_pause in
hack/ci-eval-pr.sh), and this is what it reads.

Runs from a Prow periodic that executes only `main`, as the pull sweep does
(docs/ci-pool-projects.md 5.5), and as the same service account: the only
identity granted signing on the minter key. The presubmit's runner is not
granted it, because it runs the pull request's code; it only reads the
document this writes. So the budget check adds no authority to a presubmit.

The credential, one per App: an App JWT signed through the KMS key of a
project on that App's row, at the key version the row names (the first of the
row's projects whose key signs), traded for an installation token asking for
`metadata: read` alone on that project's one repository. Each is held in this
process for the run, sent nowhere but api.github.com, never printed, and
revoked before exit. GET /rate_limit, which GitHub does not charge against the
budget, is the only call made with them.

What is published: one document, keyed by App id, of numbers only (each App's
limit, used and remaining counts, reset and when it was read), written to
--publish (a gs:// object, in one upload call with gcloud's access token) after
every round of reads, and to $ARTIFACTS for the job's record. An App that could
not be read has no entry, and the units on its row do not pause. With
--duration it reads every --interval seconds until the duration has passed, so
a periodic every five minutes with --duration 270 keeps the document about
a minute fresh.

Exit 0 when every App was read and published at least once in the run, 2
when some were but at least one App never was (its units do not pause), 1
when nothing was published.
"""

import argparse
import http.client
import json
import os
import pathlib
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import ci_sweep_agent_pulls as sweep  # noqa: E402

# The document's shape. hack/ci-eval-pr.sh reads these keys
# (minter_budget_pause); tests/test_ci_minter_budget.py holds the two equal.
# Schema 2 is keyed by App id (KEY_APPS). Schema 1, one App's reading at the
# top level, is what the first publisher wrote; the shell still reads it, for
# the App it names only.
SCHEMA_VERSION = 2
KEY_APPS = "apps"
KEY_SCHEMA = "schema"
KEY_LIMIT = "limit"
KEY_USED = "used"
KEY_REMAINING = "remaining"
KEY_RESET = "reset"
KEY_READ_AT = "read_at"
KEY_INSTALLATION = "installation_id"
KEY_APP = "app_id"
ARTIFACT_FILE = "minter-budget.json"
# What the token asks for: nothing beyond seeing that its one repository
# exists. GitHub requires some permission on an installation token; this is
# the least there is.
TOKEN_PERMISSIONS = {"metadata": "read"}
RATE_LIMIT_PATH = "/rate_limit"
REVOKE_PATH = "/installation/token"
DEFAULT_INTERVAL_SECONDS = 60
# How many projects' keys are tried before the run gives up: a key that will
# not sign is one project's onboarding gap (the verifier names it), not a
# reason to lose the reading.
MAX_SIGNING_ATTEMPTS = 3
GCLOUD_TIMEOUT_SECONDS = 60
# The object is read before every eval unit, so it must never be served from
# a cache older than the reading.
CACHE_CONTROL = "no-cache"
# The write is one objects.insert call, not `gcloud storage cp`: cp looks the
# destination up first, and the publisher's grant is conditioned on this one
# object's name, so the lookup of an object that does not exist yet is refused
# for want of storage.objects.list and nothing was ever written. The insert
# needs storage.objects.create (and storage.objects.delete to replace) on the
# object alone.
GS_URL_PREFIX = "gs://"
UPLOAD_URL = "https://storage.googleapis.com/upload/storage/v1/b/%s/o?uploadType=multipart"
UPLOAD_METHOD = "POST"
UPLOAD_BOUNDARY = "kube-agents-minter-budget"
UPLOAD_CONTENT_TYPE = "multipart/related; boundary=%s" % UPLOAD_BOUNDARY
# One part of the multipart body (the object's metadata, then the document)
# and the line that closes it. The document part's Content-Type must equal the
# metadata's contentType, or Cloud Storage refuses the upload with a 400.
UPLOAD_PART = "--" + UPLOAD_BOUNDARY + "\r\nContent-Type: %s\r\n\r\n%s\r\n"
UPLOAD_END = "--" + UPLOAD_BOUNDARY + "--\r\n"
DOCUMENT_CONTENT_TYPE = "application/json"
# The object's metadata fields, as objects.insert names them.
OBJECT_NAME = "name"
OBJECT_CACHE_CONTROL = "cacheControl"
OBJECT_CONTENT_TYPE = "contentType"
HEADER_AUTHORIZATION = "Authorization"
HEADER_CONTENT_TYPE = "Content-Type"
HEADER_USER_AGENT = "User-Agent"
ACCESS_TOKEN_ARGV = ("gcloud", "auth", "print-access-token")
# main's exit when the rows that were read are published but some App never was.
EXIT_SOME_APPS_UNREAD = 2


class BudgetError(Exception):
    """No reading could be taken or published."""


# What one call can fail with and the run survive: the sweep's own faults, a
# GitHub refusal, an unreachable or broken connection (OSError, a response cut
# short), and a gcloud call that timed out.
CALL_FAULTS = (
    BudgetError,
    sweep.SweepError,
    sweep.RateLimited,
    urllib.error.HTTPError,
    OSError,
    http.client.HTTPException,
    subprocess.SubprocessError,
)


def metadata_token(app_id, mapping, runner=subprocess.run, key_version=sweep.KMS_KEY_VERSION):
    """(token, installation id) from the first of `mapping`'s projects whose key signs.

    `mapping` holds the projects on this App's row, and `key_version` is the
    version of their github-token-minter-key that holds the App's private key.
    Narrowed at mint to one repository and TOKEN_PERMISSIONS, so what this
    process holds cannot write anywhere."""
    faults = []
    for project in sorted(mapping)[:MAX_SIGNING_ATTEMPTS]:
        repo = mapping[project]
        try:
            bearer = "Bearer " + sweep.app_jwt(app_id, project, runner, key_version)
            installation = sweep._field(
                sweep.api("GET", "/repos/%s/installation" % repo, bearer), "id", "the installation lookup", repo
            )
            minted = sweep.api(
                "POST",
                "/app/installations/%s/access_tokens" % installation,
                bearer,
                {"repositories": [repo.split("/")[-1]], "permissions": dict(TOKEN_PERMISSIONS)},
            )
            return sweep._field(minted, "token", "the token mint", repo), installation
        except CALL_FAULTS as exc:
            # The message names the project and GitHub's or gcloud's answer,
            # never a credential: the JWT and the token stay in locals.
            reason = "HTTP %d (%s)" % (exc.code, exc.reason) if isinstance(exc, urllib.error.HTTPError) else str(exc)
            faults.append("%s: %s" % (project, reason))
            print("minter budget: could not mint through %s: %s" % (project, reason), file=sys.stderr)
    raise BudgetError("no project on App %s's row minted a metadata token (%s)" % (app_id, "; ".join(faults) or "the row has no project"))


def read_budget(token, app_id, installation, now=time.time):
    """The installation's core budget as a document of numbers."""
    body = sweep.api("GET", RATE_LIMIT_PATH, "Bearer " + token)
    try:
        core = body["resources"]["core"]
        limit, used, remaining, reset = (int(core[k]) for k in ("limit", "used", "remaining", "reset"))
    except (KeyError, TypeError, ValueError):
        raise BudgetError("GitHub answered %s without resources.core's four numbers" % RATE_LIMIT_PATH)
    return {
        KEY_SCHEMA: SCHEMA_VERSION,
        KEY_APP: str(app_id),
        KEY_INSTALLATION: int(installation),
        KEY_LIMIT: limit,
        KEY_USED: used,
        KEY_REMAINING: remaining,
        KEY_RESET: reset,
        KEY_READ_AT: int(now()),
    }


def bucket_and_object(target):
    """(bucket, object name) of a gs://bucket/object target."""
    bucket, _, name = target[len(GS_URL_PREFIX) :].partition("/") if target.startswith(GS_URL_PREFIX) else ("", "", "")
    if not bucket or not name:
        raise BudgetError("%s is not a gs://bucket/object target" % target)
    return bucket, name


def upload(url, headers, body):
    """One POST to Cloud Storage. Raises urllib.error.HTTPError on a refusal."""
    request = urllib.request.Request(url, data=body, headers=headers, method=UPLOAD_METHOD)
    with urllib.request.urlopen(request, timeout=sweep.REQUEST_TIMEOUT_SECONDS) as response:
        response.read()


def publish(document, target, runner=subprocess.run):
    """Writes the document to the gs:// target. Raises BudgetError on failure.

    The access token is gcloud's, for the identity the job runs as. It goes
    to storage.googleapis.com in the request's header and into no message."""
    bucket, name = bucket_and_object(target)
    try:
        minted = runner(list(ACCESS_TOKEN_ARGV), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=GCLOUD_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        raise BudgetError("gcloud did not give an access token to write %s in %ds" % (target, GCLOUD_TIMEOUT_SECONDS))
    if minted.returncode != 0:
        raise BudgetError("gcloud could not write %s: no access token: %s" % (target, minted.stderr.decode()[: sweep.GCLOUD_ERROR_CHARS]))
    access = minted.stdout.decode("ascii", "replace").strip()
    # Anything but one ASCII word would be refused as a header value by
    # http.client, in an error that quotes it or that nothing here catches.
    if len(access.split()) != 1 or not access.isascii():
        raise BudgetError("gcloud could not write %s: its access token output is not one token" % target)
    metadata = {OBJECT_NAME: name, OBJECT_CACHE_CONTROL: CACHE_CONTROL, OBJECT_CONTENT_TYPE: DOCUMENT_CONTENT_TYPE}
    parts = [UPLOAD_PART % (DOCUMENT_CONTENT_TYPE, part) for part in (json.dumps(metadata), json.dumps(document, sort_keys=True))]
    body = ("".join(parts) + UPLOAD_END).encode("utf-8")
    headers = {
        HEADER_AUTHORIZATION: "Bearer " + access,
        HEADER_CONTENT_TYPE: UPLOAD_CONTENT_TYPE,
        HEADER_USER_AGENT: sweep.USER_AGENT,
    }
    try:
        upload(UPLOAD_URL % urllib.parse.quote(bucket, safe=""), headers, body)
    except urllib.error.HTTPError as exc:
        # Cloud Storage's own words for the refusal, which name the missing
        # permission; the request's headers are not part of them.
        raise BudgetError("Cloud Storage refused the write of %s: HTTP %d %s" % (target, exc.code, sweep.boskos_pool.error_body(exc)))
    except (OSError, http.client.HTTPException) as exc:
        raise BudgetError("Cloud Storage was not reached to write %s: %s" % (target, exc))


def describe(document):
    """The log line: numbers only."""
    return "minter budget: App %s: %d of %d left on installation %s (%d used), resets %s" % (
        document[KEY_APP],
        document[KEY_REMAINING],
        document[KEY_LIMIT],
        document[KEY_INSTALLATION],
        document[KEY_USED],
        time.strftime(sweep.ISO_UTC_FORMAT, time.gmtime(document[KEY_RESET])),
    )


def revoke(token):
    """Best effort: the token dies within the hour regardless."""
    try:
        sweep.api("DELETE", REVOKE_PATH, "Bearer " + token)
    except Exception as exc:  # noqa: BLE001 -- a failed revoke is logged, never fatal
        print("minter budget: could not revoke the metadata token (%s); it expires within the hour" % type(exc).__name__, file=sys.stderr)


def app_rows(mapping, app_filter=None, apps=None):
    """[(App id, key version, {project: repo})] for each row of the minter App
    table, its projects being those minter_app_for puts on it. `app_filter`
    keeps one App (a hand run's --app-id)."""
    apps = sweep.minter_apps() if apps is None else apps
    rows = []
    for app_id, _, key_version in apps:
        if app_filter and app_id != str(app_filter):
            continue
        projects = {p: repo for p, repo in mapping.items() if sweep.minter_app_for(p, apps)[0] == app_id}
        rows.append((app_id, key_version, projects))
    return rows


def keyed_document(readings):
    """The published document: one entry per App read, keyed by App id."""
    return {
        KEY_SCHEMA: SCHEMA_VERSION,
        KEY_APPS: {reading[KEY_APP]: {k: v for k, v in reading.items() if k not in (KEY_SCHEMA, KEY_APP)} for reading in readings},
    }


def run(args, runner=subprocess.run, sleep=time.sleep, now=time.time, mapping=None, apps=None):
    """Reads every row's App until the duration has passed. Returns (rounds
    published, App ids never read in the run)."""
    mapping = mapping if mapping is not None else sweep.pool_repos()
    rows = app_rows(mapping, args.app_id, apps)
    # The duration counts from the start, mints included, so a run whose mints
    # were slow does not overlap the next periodic.
    deadline = now() + max(args.duration, 0)
    tokens = []
    published = 0
    last = None
    read = set()
    # Every token minted so far is revoked whatever ends the run, the mints
    # themselves included.
    try:
        # One metadata token per App: a row whose key will not sign is logged
        # and left out of the document, so the units on it do not pause, and
        # the other rows are still read.
        for app_id, key_version, projects in rows:
            try:
                token, installation = metadata_token(app_id, projects, runner, key_version)
                tokens.append((app_id, installation, token))
            except BudgetError as exc:
                print("minter budget: %s" % exc, file=sys.stderr)
        if not tokens:
            raise BudgetError("no App's budget can be read")
        while True:
            readings = []
            for app_id, installation, token in tokens:
                try:
                    reading = read_budget(token, app_id, installation, now)
                    print(describe(reading))
                    readings.append(reading)
                except CALL_FAULTS as exc:
                    reason = "HTTP %d (%s)" % (exc.code, exc.reason) if isinstance(exc, urllib.error.HTTPError) else str(exc)
                    print("minter budget: App %s not read: %s" % (app_id, reason), file=sys.stderr)
            if readings:
                document = keyed_document(readings)
                try:
                    if args.publish:
                        publish(document, args.publish, runner)
                    last = document
                    published += 1
                    read.update(reading[KEY_APP] for reading in readings)
                except CALL_FAULTS as exc:
                    print("minter budget: reading not published: %s" % exc, file=sys.stderr)
            if now() + args.interval > deadline:
                break
            sleep(args.interval)
    finally:
        for _, _, token in tokens:
            revoke(token)
        del tokens
    artifacts = os.environ.get(sweep.ARTIFACTS_ENV)
    if artifacts and last is not None:
        pathlib.Path(artifacts, ARTIFACT_FILE).write_text(json.dumps(last, sort_keys=True) + "\n", encoding="utf-8")
    return published, [app_id for app_id, _, _ in rows if app_id not in read]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--app-id", default=None, help="read this App only (default: every row of %s)" % sweep.MINTER_APPS_FILE.name)
    parser.add_argument("--publish", default="", help="gs:// object to write each reading to")
    parser.add_argument("--duration", type=int, default=0, help="seconds to keep reading; 0 reads once")
    parser.add_argument("--interval", type=int, default=DEFAULT_INTERVAL_SECONDS)
    args = parser.parse_args(argv)
    if args.interval <= 0:
        parser.error("--interval must be positive")
    try:
        published, unread = run(args)
    except (BudgetError, sweep.SweepError) as exc:
        print("minter budget: %s" % exc, file=sys.stderr)
        return 1
    if not published:
        return 1
    if unread:
        # The rows that were read are published; the job still goes red, so a
        # row whose units can never pause is a failed periodic, not a log line.
        print("minter budget: App(s) %s never read in this run; their units do not pause" % ", ".join(unread), file=sys.stderr)
        return EXIT_SOME_APPS_UNREAD
    return 0


if __name__ == "__main__":
    sys.exit(main())
