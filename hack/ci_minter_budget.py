#!/usr/bin/env python3
"""Publish the minter App installation's remaining hourly GitHub budget.

Every pool project mints the eval agent's tokens through its own Minty broker,
from the same GitHub App, and every such token spends that App installation's
one hourly REST budget. Concurrent eval runs exhaust it, and the agent's
credential refresh then fails mid-repetition (gke-labs/kube-agents#8457). The
eval job pauses a unit before its start when the budget is low
(minter_budget_pause in hack/ci-eval-pr.sh), and this is what it reads.

Runs from a Prow periodic that executes only `main`, as the pull sweep does
(docs/ci-pool-projects.md 5.5), and as the same service account: the only
identity granted signing on the minter key. The presubmit's runner is not
granted it, because it runs the pull request's code; it only reads the
document this writes. So the budget check adds no authority to a presubmit.

The credential: an App JWT signed through a pool project's KMS key (the first
in the pool mapping whose key signs), traded for an installation token asking
for `metadata: read` alone on that project's one repository. It is held in
this process for the run, sent nowhere but api.github.com, never printed, and
revoked before exit. GET /rate_limit, which GitHub does not charge against the
budget, is the only call made with it.

What is published: numbers only (the limit, the used and remaining counts, the
reset, when it was read), written to --publish (a gs:// object, through
gcloud) after every read, and to $ARTIFACTS for the job's record. With
--duration it reads every --interval seconds until the duration has passed, so
a periodic every five minutes with --duration 270 keeps the document about
a minute fresh.

Exit 0 when at least one read was published, 1 otherwise.
"""

import argparse
import http.client
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import urllib.error

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import ci_sweep_agent_pulls as sweep  # noqa: E402

# The document's shape. hack/ci-eval-pr.sh reads these keys
# (minter_budget_pause); tests/test_ci_minter_budget.py holds the two equal.
SCHEMA_VERSION = 1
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


def metadata_token(app_id, mapping, runner=subprocess.run):
    """(token, installation id) from the first pool project whose key signs.

    Narrowed at mint to one repository and TOKEN_PERMISSIONS, so what this
    process holds cannot write anywhere."""
    faults = []
    for project in sorted(mapping)[:MAX_SIGNING_ATTEMPTS]:
        repo = mapping[project]
        try:
            bearer = "Bearer " + sweep.app_jwt(app_id, project, runner)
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
    raise BudgetError("no pool project's key minted a metadata token (%s)" % "; ".join(faults))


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


def publish(document, target, runner=subprocess.run):
    """Writes the document to the gs:// target. Raises BudgetError on failure."""
    with tempfile.TemporaryDirectory() as scratch:
        path = os.path.join(scratch, ARTIFACT_FILE)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(document, handle, sort_keys=True)
        try:
            copied = runner(
                ["gcloud", "storage", "cp", "--cache-control=%s" % CACHE_CONTROL, path, target],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=GCLOUD_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            raise BudgetError("gcloud did not finish writing %s in %ds" % (target, GCLOUD_TIMEOUT_SECONDS))
    if copied.returncode != 0:
        raise BudgetError("gcloud could not write %s: %s" % (target, copied.stderr.decode()[: sweep.GCLOUD_ERROR_CHARS]))


def describe(document):
    """The log line: numbers only."""
    return "minter budget: %d of %d left on installation %s (%d used), resets %s" % (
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


def run(args, runner=subprocess.run, sleep=time.sleep, now=time.time, mapping=None):
    mapping = mapping if mapping is not None else sweep.pool_repos()
    token, installation = metadata_token(args.app_id, mapping, runner)
    published = 0
    last = None
    deadline = now() + max(args.duration, 0)
    try:
        while True:
            try:
                document = read_budget(token, args.app_id, installation, now)
                print(describe(document))
                if args.publish:
                    publish(document, args.publish, runner)
                last = document
                published += 1
            except CALL_FAULTS as exc:
                reason = "HTTP %d (%s)" % (exc.code, exc.reason) if isinstance(exc, urllib.error.HTTPError) else str(exc)
                print("minter budget: reading not published: %s" % reason, file=sys.stderr)
            if now() + args.interval > deadline:
                break
            sleep(args.interval)
    finally:
        revoke(token)
        del token
    artifacts = os.environ.get(sweep.ARTIFACTS_ENV)
    if artifacts and last is not None:
        pathlib.Path(artifacts, ARTIFACT_FILE).write_text(json.dumps(last, sort_keys=True) + "\n", encoding="utf-8")
    return published


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--app-id", default=os.environ.get("EVAL_GITHUB_APP_ID") or sweep.DEFAULT_APP_ID)
    parser.add_argument("--publish", default="", help="gs:// object to write each reading to")
    parser.add_argument("--duration", type=int, default=0, help="seconds to keep reading; 0 reads once")
    parser.add_argument("--interval", type=int, default=DEFAULT_INTERVAL_SECONDS)
    args = parser.parse_args(argv)
    if args.interval <= 0:
        parser.error("--interval must be positive")
    try:
        published = run(args)
    except (BudgetError, sweep.SweepError) as exc:
        print("minter budget: %s" % exc, file=sys.stderr)
        return 1
    return 0 if published else 1


if __name__ == "__main__":
    sys.exit(main())
