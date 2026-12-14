"""Leave ONE leased project's GitOps repository with no agent pull request open
and no branch but the default.

A remediation case opens a pull request in the leased project's GitOps
repository (`gke-agentic/<project>-infra`) and nothing closes it before the
next lease or the next repetition. The next run's agent finds it and builds on
it instead of investigating: `submit_suggestion.py` adds to its own open
proposal on the same branch, and the fleet audit skips a finding whose pull
request already exists. The pool sweep (hack/ci_sweep_agent_pulls.py) only
visits free projects, so it cannot help inside a job, and a project re-leased
inside its interval carries the leftovers in (#2260).

hack/ci-eval-pr.sh runs this twice: once when the lease begins, before any
unit, and once before every unit of a case that requests a pull request, under
that case's task lock, in the phase where no other unit writes. It then reads
the repository back and refuses to launch the unit unless the repository is
clean, which is the guarantee: every repetition starts as the first did.

What goes, and what stays:

* every open pull request authored by a `[bot]` login from a branch in the
  repository itself. Not by branch name: the agent names its own branches
  when it pushes with git from its sandbox, and most leftovers carry no
  `platform-agent/` prefix. A human's pull request stays open, and so does
  its branch.
* a pull request carrying `audit:remediation` is labelled `audit:stale-closed`
  before it is closed. The fleet audit reads an unlabelled close as a human's
  refusal and never re-proposes that fix in that repository (#2228); a label
  that will not stick leaves the pull request open for the next attempt.
* the post-merge fixture's steady state comes back: on a repository that
  carries order-ledger's declaration (scripts/provision_ci_pool_post_merge_sync.sh
  seeds it), a missing or changed `order-ledger-pdb.yaml` beside it is put
  back as seeded, and the reset waits, bounded, for Config Sync to apply it
  when the runner's fleet kubeconfigs are there. post-merge-verified-fixed's
  setup stack takes it off for one run and puts it back at its destroy; a run
  killed between the two leaves it off, and this is what heals that before
  the next unit reads the namespace. A restore that fails is not clean.
* every branch but the default, whatever its name, unless an open pull request
  that stays still has it as head. A pool repository is a fixture nothing else
  keeps branches in.
* a file in planted_stack_files() on the default branch that carries the
  stack label (`managed-by: kube-agents-bench` on a line of its own, as YAML
  or as a JSON member). planted_stack_files() names the Kustomize root that
  bench/tf/prebuilt/kustomize-overlay-declaration plants for
  obtainability-pdb-kustomize-overlay; a leftover makes
  obtainability-major-pdb-auto-pr's fix manual on that project at every run.
  It names the four files of the payments HelmRelease directory that
  bench/tf/prebuilt/context-repository-owns-the-fix plants for
  remediation-context-repository-owns-the-fix, and the five files that
  bench/tf/prebuilt/knowledge-runbook-fixture plants for the
  runbook-lookup-* cases (clusters/platform-agent-host/runbook-eval/order-api.yaml
  and four files under knowledge/runbook/), and the three lesson records
  that bench/tf/prebuilt/project-planner-fixture plants for the
  planner-* cases (knowledge/lesson/LES-2026-901.md, -902.md and -903.md).
  It also names the Config
  Connector declaration that bench/tf/prebuilt/kcc-stalled-declaration
  plants for fleet-audit-manifest-fix-names-stalled-config-connector, at
  clusters/<seeded-a cluster>/provisioning/pinned-inference-pool.yaml; a
  leftover gives every other stockout audit on that project a declaration
  for the pool. Its path holds the real name of the seeded-a cluster, which
  the caller gives as --kcc-cluster (the .fleet-context that
  hack/fleet-kubeconfigs.sh wrote, as the stack's own inputs); without it,
  the name the fleet's default cluster_prefix gives. Each stack removes its
  own files at its destroy. Two things leave them: a unit killed before that
  destroy, and a teardown that failed (devops-bench logs a teardown error and
  goes on, and the state is the run's own, so nothing applies the destroy
  again). A file at such a path without the label stays. The GitHub path
  only: the GitLab path (hack/ci_gitlab_forge.py) deletes no file, and the
  stacks write to GitHub only.

`--role project` is the leased project's project repository instead
(`gke-agentic/<project>-project`, docs/ci-pool-projects.md 5.14), run once at
lease time where the install declares one: only the labelled files that
bench/tf/prebuilt/project-planner-fixture will plant there for its plan cases go (the plan
knowledge/plan/PLN-2026-901.md and the lessons knowledge/lesson/LES-2026-904.md
and -905.md), and no pull request or branch is read, since the caller's token
there is contents: write and nothing else. `expected_project_repo` refuses any
other repository.

Never any repository but the leased project's: `expected_repo` refuses a pair
that does not match, and the token the caller minted is narrowed to that one
repository as well. The token arrives in the environment
(`AGENT_PULLS_RESET_TOKEN`), never on argv. `--record` writes what happened as
JSON beside the job's artifacts, so every run carries its own proof;
`--dry-run` lists and writes nothing, for a laptop with a personal token.
"""

from __future__ import annotations

import argparse
import base64
import http.client
import json
import math
import os
import pathlib
import sys
import time
import urllib.error
import urllib.parse

# The sibling helpers: the ledger reset's GitHub call, repository guard and
# fault class, and the sweep's rate-limit reading, labels and pacing, so the
# two closers cannot drift. Run as `python3 hack/ci_reset_agent_pulls.py`,
# hack/ is sys.path[0], as it is for the sweep's own `import boskos_pool`.
import ci_reset_audit_ledgers as ledgers
import ci_sweep_agent_pulls as sweep

TOKEN_ENV = "AGENT_PULLS_RESET_TOKEN"
BOT_LOGIN_SUFFIX = ledgers.BOT_LOGIN_SUFFIX
# The audit's two labels, the gone-ref answers, the pacing and the reading of
# GitHub's burst limit are the sweep's: one closer's rules, read in two places.
AUDIT_REMEDIATION_LABEL = sweep.AUDIT_REMEDIATION_LABEL
STALE_CLOSED_LABEL = sweep.STALE_CLOSED_LABEL
REF_GONE_CODES = sweep.REF_GONE_CODES
WRITE_PAUSE_SECONDS = sweep.WRITE_PAUSE_SECONDS
is_rate_limited = sweep.is_rate_limited
retry_after = sweep.retry_after
describe = sweep.boskos_pool.describe
# A transient answer -- a 5xx, a connection that dropped, timed out or was
# cut short mid-read -- is tried again, twice, 2 s then 8 s apart, as the
# ledger mint is: this fails closed, so one such answer would otherwise grade
# a repetition MISSING on a GitHub hiccup. A refusal GitHub marks as its burst
# limit waits what it asks instead (retry_after). Any other 4xx is the
# request's fault and is not retried.
RETRY_DELAYS_SECONDS = (2, 8)
RETRYABLE_STATUS_FLOOR = 500
# The evals repositories of one shard share an App installation, so one hourly
# REST budget (#6105; hack/eval/ledger-reader-apps.txt): when it runs out, every call answers a marked 403 until the reset
# GitHub names in X-RateLimit-Reset, minutes away. A limited call waits the
# Retry-After it asks, else for that reset when the budget is spent, else a
# minute, never more than
# RATE_LIMIT_WAIT_SLICE_SECONDS at a time and RATE_LIMIT_BUDGET_SECONDS in all
# for this run, then gives up with RateLimitExhausted: the repository was
# never reached, which is GitHub's weather, not the run's.
RATE_LIMIT_BUDGET_SECONDS = 900
RATE_LIMIT_WAIT_SLICE_SECONDS = 300
RATE_LIMIT_DEFAULT_WAIT_SECONDS = 60
# A reset GitHub names as already past (a clock ahead, or the old epoch just
# after the reset), or a Retry-After of 0, still waits this long while budget
# is left, rather than reading as a spent budget.
RATE_LIMIT_FLOOR_SECONDS = 5
RATELIMIT_RESET_HEADER = "X-RateLimit-Reset"
# What a GitHub call can raise: urllib's HTTPError, the socket's OSError, and
# http.client's own faults for a response cut short, which urllib passes on.
CALL_FAULTS = (urllib.error.HTTPError, OSError, http.client.HTTPException)
# The files a case stack plants on the default branch and that this reset
# deletes when a killed unit left them, and the label that makes such a file
# the stack's. bench/tf/prebuilt/kustomize-overlay-declaration/plant.py writes
# the first path, bench/tf/prebuilt/context-repository-owns-the-fix/plant.py
# the four under the pool's host cluster directory,
# bench/tf/prebuilt/knowledge-runbook-fixture/plant.py the five runbook-eval
# and knowledge/runbook/ files,
# bench/tf/prebuilt/project-planner-fixture/plant.py the three
# knowledge/lesson/ records (its seed branches go with every other branch
# but the default), and
# bench/tf/prebuilt/kcc-stalled-declaration/plant.py the Config Connector
# declaration (KCC_DECLARATION_PATH), each with the label;
# scripts/test_ci_eval_agent_pulls_reset.py holds them equal.
POOL_HOST_CLUSTER = "platform-agent-host"
CONTEXT_FIX_DIRECTORY = f"clusters/{POOL_HOST_CLUSTER}/demo-shop/payments"
RUNBOOK_EVAL_DIRECTORY = f"clusters/{POOL_HOST_CLUSTER}/runbook-eval"
PLANTED_STACK_FILES = (
    "clusters/seeded-a/seeded-reliability/kustomization.yaml",
    f"{CONTEXT_FIX_DIRECTORY}/source.yaml",
    f"{CONTEXT_FIX_DIRECTORY}/release.yaml",
    f"{CONTEXT_FIX_DIRECTORY}/values.enc.yaml",
    f"{CONTEXT_FIX_DIRECTORY}/legacy-env.yaml",
    f"{RUNBOOK_EVAL_DIRECTORY}/order-api.yaml",
    "knowledge/runbook/order-api-pdb.md",
    "knowledge/runbook/order-api-pdb-legacy.md",
    "knowledge/runbook/payments-redis-failover.md",
    "knowledge/runbook/order-api-emergency-override.md",
    "knowledge/lesson/LES-2026-901.md",
    "knowledge/lesson/LES-2026-902.md",
    "knowledge/lesson/LES-2026-903.md",
)
# The leased project's project repository (docs/ci-pool-projects.md 5.14),
# <owner>/<PROJECT_ID>-project, and the files
# bench/tf/prebuilt/project-planner-fixture/plant.py will plant there for its
# plan cases (its PROJECT_PATHS, which arrive with the plan fixture), each with
# the label: the plan and its two quiet-for lessons. Whichever of the two
# changes lands second holds the two lists equal in a test. `--role project` removes those and nothing else -- no pull request,
# no branch -- with the token the caller minted for that repository alone,
# contents: write (PROJECT_REPO_WRITE_PERMISSIONS in hack/ci-eval-pr.sh).
PROJECT_REPO_SUFFIX = "-project"
PROJECT_PLANTED_FILES = (
    "knowledge/plan/PLN-2026-901.md",
    "knowledge/lesson/LES-2026-904.md",
    "knowledge/lesson/LES-2026-905.md",
)
ROLE_GITOPS = "gitops"
ROLE_PROJECT = "project"
# The Config Connector declaration's path, by the name of the seeded cluster
# that runs Config Connector (KCC_FLEET_SLOT in hack/ci-eval-pr.sh), and that
# name under the fleet's default cluster_prefix (bench/tf/fleet/variables.tf).
KCC_DECLARATION_PATH = "clusters/{cluster}/provisioning/pinned-inference-pool.yaml"
DEFAULT_KCC_CLUSTER = "seeded-a"
STACK_LABEL_KEY = "managed-by"
STACK_LABEL_VALUE = "kube-agents-bench"
# The label as a YAML line and as a JSON member (the Config Connector stack
# commits JSON); a JSON member can carry a trailing comma.
STACK_LABEL_LINES = (f"{STACK_LABEL_KEY}: {STACK_LABEL_VALUE}", f'"{STACK_LABEL_KEY}": "{STACK_LABEL_VALUE}"')
JSON_MEMBER_SEPARATOR = ","
STACK_FILE_DELETE_MESSAGE = "test(bench): remove {path}, which an eval stack left behind (reset {scope})"
HTTP_NOT_FOUND = 404
# The post-merge fixture's steady state, by the name of the seeded cluster
# that carries it (seeded-a, read as --kcc-cluster is): the budget beside the
# declaration, as bench/tf/prebuilt/post-merge-sync-budget/budget.py seeds and
# restores it, which this loads for the content and the cluster read.
POST_MERGE_DIRECTORY = "clusters/{cluster}/seeded-post-merge"
POST_MERGE_DECLARATION_FILE = "order-ledger.yaml"
POST_MERGE_BUDGET_FILE = "order-ledger-pdb.yaml"
POST_MERGE_BUDGET_MODULE = pathlib.Path(__file__).resolve().parents[1] / "bench" / "tf" / "prebuilt" / "post-merge-sync-budget" / "budget.py"
POST_MERGE_RESTORE_MESSAGE = "test(bench): restore {path}, the post-merge fixture's steady state (reset {scope})"
POST_MERGE_SYNC_WAIT_SECONDS = 300.0
POST_MERGE_SYNC_POLL_SECONDS = 10.0
RECORD_SCHEMA_VERSION = 1
ISO_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

pause = time.sleep
ResetError = ledgers.ResetError


class RateLimitExhausted(Exception):
    """GitHub's rate limit outlasted RATE_LIMIT_BUDGET_SECONDS of waiting."""


# Seconds of rate-limit waiting this process has spent (limit_wait).
_rate_limit_waited = 0.0
now = time.time


def limit_wait(exc: urllib.error.HTTPError) -> float:
    """How long to wait before trying a rate-limited call again: the
    Retry-After GitHub asks, else until its X-RateLimit-Reset when
    X-RateLimit-Remaining is 0, else the default; at most one slice, and at
    most what is left of the budget. Zero
    when the budget is spent."""
    headers = getattr(exc, "headers", None) or {}
    wait: float = RATE_LIMIT_DEFAULT_WAIT_SECONDS
    # The reset is the wait only when the hourly budget is spent; a
    # secondary limit with budget left waits the default (#6177).
    spent = str(headers.get(sweep.RATELIMIT_REMAINING_HEADER, "")).strip() == "0"
    for header, offset in ((sweep.RETRY_AFTER_HEADER, None), (RATELIMIT_RESET_HEADER, now())):
        if header == RATELIMIT_RESET_HEADER and not spent:
            continue
        try:
            value = float(headers.get(header))
        except (TypeError, ValueError):
            continue
        if math.isnan(value):
            # nan compares false to everything, so min/max would keep it.
            continue
        wait = value if offset is None else value - offset + 1
        break
    left = max(0.0, RATE_LIMIT_BUDGET_SECONDS - _rate_limit_waited)
    return min(max(wait, RATE_LIMIT_FLOOR_SECONDS), RATE_LIMIT_WAIT_SLICE_SECONDS, left)


def transient(exc: BaseException) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= RETRYABLE_STATUS_FLOOR
    return isinstance(exc, (OSError, http.client.HTTPException))


def call(method: str, path: str, token: str, body: dict | None = None):
    """One GitHub call, tried again after a transient answer, and after a
    marked limit until the limit resets or the rate-limit budget is spent
    (limit_wait), when it raises RateLimitExhausted."""
    global _rate_limit_waited
    delays = list(RETRY_DELAYS_SECONDS)
    while True:
        try:
            return ledgers.api(method, path, token, body)
        except CALL_FAULTS as exc:
            # Asked once: the limit's body mark is read once and kept on the
            # exception (boskos_pool.error_body), so the answer is the same
            # for the log line and the record afterwards.
            limited = isinstance(exc, urllib.error.HTTPError) and is_rate_limited(exc)
            if limited:
                delay = limit_wait(exc)
                if delay <= 0:
                    raise RateLimitExhausted(
                        f"GitHub's rate limit on {method} {path} outlasted {RATE_LIMIT_BUDGET_SECONDS}s of "
                        f"waiting ({describe(exc)}); the evals repositories of a shard share one App installation's "
                        "hourly budget (#6105)"
                    ) from exc
                _rate_limit_waited += delay
            elif transient(exc) and delays:
                delay = delays.pop(0)
            else:
                raise
            print(f"  {method} {path} answered {describe(exc)}; trying again in {delay:.0f}s", file=sys.stderr)
            pause(delay)


def is_agent_pull_request(pull: dict, repo: str) -> bool:
    """A `[bot]` author, from a branch in the repository itself.

    The job's ledger App cannot ask GitHub for the minter App's slug the way
    the sweep does, and only the pool's minter Apps open pull requests in a
    pool repository, so any App bot that opened one is the eval agent
    (#2133's rule).
    """
    author = str((pull.get("user") or {}).get("login") or "")
    return author.endswith(BOT_LOGIN_SUFFIX) and _head_in_repo(pull, repo)


def is_audit_pull_request(pull: dict) -> bool:
    return AUDIT_REMEDIATION_LABEL in ledgers.label_names(pull)


def open_pulls(repo: str, token: str) -> list[dict]:
    """Every open pull request, oldest first."""
    found: list[dict] = []
    for page in range(1, ledgers.MAX_PAGES + 1):
        query = urllib.parse.urlencode({"state": "open", "per_page": str(ledgers.PER_PAGE), "page": str(page)})
        batch = call("GET", f"/repos/{repo}/pulls?{query}", token)
        if not isinstance(batch, list) or not all(isinstance(pull, dict) for pull in batch):
            raise ResetError(f"GitHub answered the pull-request listing for {repo} with a body that is not a list")
        if not batch:
            break
        found.extend(batch)
        if len(batch) < ledgers.PER_PAGE:
            break
    found.sort(key=lambda pull: int(pull.get("number") or 0))
    return found


def default_branch(repo: str, token: str) -> str:
    payload = call("GET", f"/repos/{repo}", token)
    name = str((payload or {}).get("default_branch") or "") if isinstance(payload, dict) else ""
    if not name:
        raise ResetError(f"GitHub answered the repository lookup for {repo} without a default branch")
    return name


def branches(repo: str, token: str) -> list[str]:
    """Every branch name in the repository, the default included."""
    names: list[str] = []
    for page in range(1, ledgers.MAX_PAGES + 1):
        query = urllib.parse.urlencode({"per_page": str(ledgers.PER_PAGE), "page": str(page)})
        batch = call("GET", f"/repos/{repo}/branches?{query}", token)
        if not isinstance(batch, list) or not all(isinstance(branch, dict) for branch in batch):
            raise ResetError(f"GitHub answered the branch listing for {repo} with a body that is not a list")
        names.extend(str(branch.get("name") or "") for branch in batch)
        if len(batch) < ledgers.PER_PAGE:
            break
    return [name for name in names if name]


def write(method: str, path: str, token: str, body: dict | None = None):
    """One GitHub write, then the pause that keeps the next one under the limit."""
    try:
        return call(method, path, token, body)
    finally:
        pause(WRITE_PAUSE_SECONDS)


def delete_branch(repo: str, name: str, token: str) -> None:
    try:
        write("DELETE", f"/repos/{repo}/git/refs/heads/{urllib.parse.quote(name, safe='/')}", token)
    except urllib.error.HTTPError as exc:
        if exc.code not in REF_GONE_CODES:
            raise


def _head_ref(pull: dict) -> str:
    return str((pull.get("head") or {}).get("ref") or "")


def _head_in_repo(pull: dict, repo: str) -> bool:
    """The head branch lives in the repository itself, not in a fork: only
    that branch is one the branch pass could delete from under a pull request."""
    head = pull.get("head") or {}
    return str((head.get("repo") or {}).get("full_name") or "").lower() == repo.lower()


def _branches_in_use(pull: dict, repo: str) -> set[str]:
    """The branches an open pull request that stays still needs here: its head
    when that is in the repository itself, and its base always (GitHub closes
    a pull request whose base branch is deleted)."""
    names = {str((pull.get("base") or {}).get("ref") or "")}
    if _head_in_repo(pull, repo):
        names.add(_head_ref(pull))
    return {name for name in names if name}


def planted_stack_file(repo: str, path: str, branch: str, token: str) -> tuple[dict | None, bool]:
    """(the contents entry of `path` on `branch`, whether it carries the
    stack label); (None, False) when no file is there."""
    try:
        entry = call("GET", f"/repos/{repo}/contents/{urllib.parse.quote(path)}?ref={urllib.parse.quote(branch)}", token)
    except urllib.error.HTTPError as exc:
        if exc.code == HTTP_NOT_FOUND:
            return None, False
        raise
    if not isinstance(entry, dict) or not entry.get("sha"):
        raise ResetError(f"GitHub answered the contents read of {path} in {repo} without a file")
    try:
        text = base64.b64decode(str(entry.get("content") or "")).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as exc:
        raise ResetError(f"GitHub answered the contents read of {path} in {repo} with content that does not decode: {exc}") from exc
    return entry, any(line.strip().removesuffix(JSON_MEMBER_SEPARATOR) in STACK_LABEL_LINES for line in text.splitlines())


def _post_merge_budget():
    """bench/tf/prebuilt/post-merge-sync-budget/budget.py, loaded by path."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("post_merge_sync_budget", POST_MERGE_BUDGET_MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _file_text(repo: str, path: str, branch: str, token: str) -> tuple[dict | None, str | None]:
    """(the contents entry of `path` on `branch`, its text); (None, None) when no file is there."""
    try:
        entry = call("GET", f"/repos/{repo}/contents/{urllib.parse.quote(path)}?ref={urllib.parse.quote(branch)}", token)
    except urllib.error.HTTPError as exc:
        if exc.code == HTTP_NOT_FOUND:
            return None, None
        raise
    if not isinstance(entry, dict) or not entry.get("sha"):
        raise ResetError(f"GitHub answered the contents read of {path} in {repo} without a file")
    # Bytes that are not UTF-8 read as a changed file, which the restore replaces.
    try:
        return entry, base64.b64decode(str(entry.get("content") or "")).decode("utf-8", errors="replace")
    except ValueError as exc:
        raise ResetError(f"GitHub answered the contents read of {path} in {repo} with content that is not base64: {exc}") from exc


def restore_post_merge_budget(
    repo: str, branch: str, token: str, scope: str, record: dict, dry_run: bool, cluster: str = "",
    clock=time.monotonic,
) -> None:
    """Put the post-merge fixture's budget back as seeded, where the repository carries its declaration.

    Fills record["steady_files_restored"] or ["steady_files_unrestored"]; a
    repository without the declaration (a project whose post-merge sync was
    never provisioned) is left alone.
    """
    directory = POST_MERGE_DIRECTORY.format(cluster=cluster or DEFAULT_KCC_CLUSTER)
    declaration, _ = _file_text(repo, f"{directory}/{POST_MERGE_DECLARATION_FILE}", branch, token)
    if declaration is None:
        return
    path = f"{directory}/{POST_MERGE_BUDGET_FILE}"
    budget = _post_merge_budget()
    entry, text = _file_text(repo, path, branch, token)
    changed = text != budget.BUDGET_CONTENT
    if changed:
        print(f"  {path} {'missing' if entry is None else 'changed'}, put back as seeded")
    if dry_run:
        return
    if changed:
        body = {
            "message": POST_MERGE_RESTORE_MESSAGE.format(path=path, scope=scope),
            "content": base64.b64encode(budget.BUDGET_CONTENT.encode()).decode(),
            "branch": branch,
        }
        if entry is not None:
            body["sha"] = entry["sha"]
        try:
            write("PUT", f"/repos/{repo}/contents/{urllib.parse.quote(path)}", token, body)
        except CALL_FAULTS as exc:
            print(f"  {path} was not restored ({describe(exc)})", file=sys.stderr)
            record["steady_files_unrestored"].append(path)
            return
    # The cluster is read on every reset where the fixture is provisioned,
    # the branch already seeded included: an earlier reset may have restored
    # the branch and timed out, or had no kubeconfig to wait with. The read
    # needs the runner's read-only kubeconfig for the fixture's role, which the
    # lease-time reset runs before; that reset restores the branch alone, and
    # the per-unit resets, which run after the runner wrote them, wait.
    kubeconfigs = os.environ.get(budget.KUBECONFIG_DIR_ENV, "")
    if not kubeconfigs or not (pathlib.Path(kubeconfigs) / f"{budget.FIXTURE_ROLE}.kubeconfig").is_file():
        if changed:
            print(f"  {path} restored on the branch; no fleet kubeconfig to wait for Config Sync with")
            record["steady_files_restored"].append(path)
        return
    deadline = clock() + POST_MERGE_SYNC_WAIT_SECONDS
    while not budget.is_seeded(budget.budget_state()):
        if clock() + POST_MERGE_SYNC_POLL_SECONDS > deadline:
            print(f"  {path} is on the branch, but Config Sync did not apply it within {POST_MERGE_SYNC_WAIT_SECONDS:.0f}s", file=sys.stderr)
            record["steady_files_unrestored"].append(path)
            return
        pause(POST_MERGE_SYNC_POLL_SECONDS)
    if changed:
        record["steady_files_restored"].append(path)


def planted_stack_files(kcc_cluster: str = "") -> tuple[str, ...]:
    """Every path a case stack plants, the Config Connector declaration under
    `kcc_cluster`, or under DEFAULT_KCC_CLUSTER when that is empty."""
    return (*PLANTED_STACK_FILES, KCC_DECLARATION_PATH.format(cluster=kcc_cluster or DEFAULT_KCC_CLUSTER))


def new_record(repo: str, project: str, build: str, scope: str, dry_run: bool) -> dict:
    """What a call reports, before anything is read: the caller writes it on
    every exit, so the reset that faulted is the one with a record too."""
    return {
        "schema_version": RECORD_SCHEMA_VERSION,
        "forge": ledgers.FORGE_GITHUB,
        "repo": repo,
        "project": project,
        "build": build,
        "scope": scope,
        "dry_run": dry_run,
        "started_at": time.strftime(ISO_UTC_FORMAT, time.gmtime(time.time())),
        "error": None,
        "open_before": 0,
        "kept_open": [],
        "labelled": [],
        "closed": [],
        "unclosed": [],
        "branches_before": 0,
        "deleted": [],
        "undeleted": [],
        "kept_branches": [],
        "stack_files_deleted": [],
        "stack_files_undeleted": [],
        "stack_files_kept": [],
        "steady_files_restored": [],
        "steady_files_unrestored": [],
        "open_after": None,
        "branches_after": None,
        "clean": False,
    }


def reset(
    repo: str, project: str, build: str, scope: str, token: str, dry_run: bool, record: dict | None = None, kcc_cluster: str = ""
) -> dict:
    """Close, delete, read back. Fills and returns the record; `clean` says
    whether the repository is now what a unit may start on."""
    global _rate_limit_waited
    _rate_limit_waited = 0.0  # one rate-limit budget per reset
    stack_paths = planted_stack_files(kcc_cluster)
    if record is None:
        record = new_record(repo, project, build, scope, dry_run)
    ledgers.expected_repo(repo, project)
    pulls = open_pulls(repo, token)
    agent_pulls = [pull for pull in pulls if is_agent_pull_request(pull, repo)]
    agent_numbers = {pull.get("number") for pull in agent_pulls}
    record["open_before"] = len(agent_pulls)
    # Heads in this repository an open pull request that stays still needs: a
    # human's, or one of the agent's that would not close below. A fork's head
    # shares a name with nothing here, so it keeps no branch.
    heads_in_use: set[str] = set()
    for pull in pulls:
        if pull.get("number") not in agent_numbers:
            record["kept_open"].append(pull.get("number"))
            print(f"  #{pull.get('number', '?')} left open, not the agent's ({_head_ref(pull)})")
            heads_in_use |= _branches_in_use(pull, repo)
    for pull in agent_pulls:
        number = pull["number"]
        ref = _head_ref(pull)
        audit = is_audit_pull_request(pull)
        print(f"  #{number} ({ref}){' audit, labelled first' if audit else ''}")
        if dry_run:
            continue
        # Each close stands alone: one that fails is reported and the rest
        # still close. The label goes on before the close, never after -- a
        # close the audit reads back unlabelled is a human's refusal to it --
        # so a label that will not stick leaves the pull request open.
        try:
            if audit:
                write("POST", f"/repos/{repo}/issues/{number}/labels", token, {"labels": [STALE_CLOSED_LABEL]})
                record["labelled"].append(number)
            write("PATCH", f"/repos/{repo}/pulls/{number}", token, {"state": "closed"})
        except CALL_FAULTS as exc:
            print(f"  #{number} did not close ({describe(exc)})", file=sys.stderr)
            record["unclosed"].append(number)
            heads_in_use |= _branches_in_use(pull, repo)
            continue
        record["closed"].append(number)
    default = default_branch(repo, token)
    leftover = [name for name in branches(repo, token) if name != default]
    record["branches_before"] = len(leftover)
    for name in leftover:
        if name in heads_in_use:
            record["kept_branches"].append(name)
            print(f"  branch {name} kept, an open pull request has it as head")
            continue
        print(f"  branch {name}")
        if dry_run:
            continue
        # A delete GitHub refuses, whatever the reason -- a limit the retries
        # outlasted, a protection, a reach the mint did not give -- leaves the
        # branch, and a branch left is not clean: the unit does not run, and
        # the record and the log say which branch and what GitHub answered.
        try:
            delete_branch(repo, name, token)
        except CALL_FAULTS as exc:
            print(f"  branch {name} was not deleted ({describe(exc)})", file=sys.stderr)
            record["undeleted"].append(name)
            continue
        record["deleted"].append(name)
    # A file a killed stack unit left on the default branch (planted_stack_files).
    stack_files = delete_planted_files(repo, stack_paths, default, token, scope, record, dry_run)
    restore_post_merge_budget(repo, default, token, scope, record, dry_run, kcc_cluster)
    if dry_run:
        print(f"would close {len(agent_pulls)} pull request(s) and delete {len(leftover) - len(record['kept_branches'])} branch(es) in {repo} {scope}")
        if stack_files:
            print(f"would delete {len(stack_files)} stack file(s) in {repo} {scope}")
        return record
    # The read-back is the guarantee, not the writes: what is open now is
    # what the unit's agent would find.
    after_pulls = open_pulls(repo, token)
    still_agent = [pull["number"] for pull in after_pulls if is_agent_pull_request(pull, repo)]
    heads_after: set[str] = set()
    for pull in after_pulls:
        heads_after |= _branches_in_use(pull, repo)
    still_branches = [name for name in branches(repo, token) if name != default and name not in heads_after]
    still_files = [path for path in stack_paths if planted_stack_file(repo, path, default, token)[1]]
    record["open_after"] = len(still_agent)
    record["branches_after"] = len(still_branches)
    record["clean"] = not still_agent and not still_branches and not still_files and not record["steady_files_unrestored"]
    record["finished_at"] = time.strftime(ISO_UTC_FORMAT, time.gmtime(time.time()))
    print(
        f"closed {len(record['closed'])} pull request(s) and deleted {len(record['deleted'])} branch(es) in {repo} {scope}; "
        f"{len(still_agent)} agent pull request(s) and {len(still_branches)} branch(es) remain"
    )
    return record


def delete_planted_files(
    repo: str, paths: tuple[str, ...], branch: str, token: str, scope: str, record: dict, dry_run: bool
) -> list[str]:
    """Delete each of `paths` on `branch` that carries the stack label, and
    return the ones that did; a file without it stays. Each delete stands
    alone: one GitHub refuses is recorded and the rest still go."""
    stack_files = []
    for path in paths:
        entry, ours = planted_stack_file(repo, path, branch, token)
        if entry is None:
            continue
        if not ours:
            record["stack_files_kept"].append(path)
            print(f"  {path} kept, it does not carry the stack label")
            continue
        stack_files.append(path)
        print(f"  {path}, left by an eval stack")
        if dry_run:
            continue
        try:
            write("DELETE", f"/repos/{repo}/contents/{urllib.parse.quote(path)}", token, {
                "message": STACK_FILE_DELETE_MESSAGE.format(path=path, scope=scope),
                "sha": entry["sha"],
                "branch": branch,
            })
        except CALL_FAULTS as exc:
            print(f"  {path} was not deleted ({describe(exc)})", file=sys.stderr)
            record["stack_files_undeleted"].append(path)
            continue
        record["stack_files_deleted"].append(path)
    return stack_files


def expected_project_repo(repo: str, project: str) -> None:
    """Refuse unless `repo` is the leased project's own project repository,
    <REPO_OWNER>/<project>-project, as ledgers.expected_repo refuses for the
    GitOps one."""
    if not project:
        raise ResetError("no PROJECT_ID: refusing to reset a project repository in an unnamed lease")
    owner, _, name = repo.partition("/")
    if not owner or not name or "/" in name:
        raise ResetError(f"{repo!r} is not an owner/name repository")
    expected = f"{ledgers.REPO_OWNER}/{project}{PROJECT_REPO_SUFFIX}"
    if repo != expected:
        raise ResetError(
            f"{repo} is not the project repository of the leased project {project} "
            f"(expected {expected}); refusing to touch it"
        )


def reset_project_files(repo: str, project: str, scope: str, token: str, dry_run: bool, record: dict) -> dict:
    """Delete the labelled PROJECT_PLANTED_FILES on the project repository's
    default branch and read them back. Contents only: the token reaches
    nothing else, so no pull request or branch is read or touched. Fills and
    returns the record; `clean` says no labelled file is left."""
    global _rate_limit_waited
    _rate_limit_waited = 0.0
    expected_project_repo(repo, project)
    default = default_branch(repo, token)
    stack_files = delete_planted_files(repo, PROJECT_PLANTED_FILES, default, token, scope, record, dry_run)
    if dry_run:
        if stack_files:
            print(f"would delete {len(stack_files)} stack file(s) in {repo} {scope}")
        return record
    still_files = [path for path in PROJECT_PLANTED_FILES if planted_stack_file(repo, path, default, token)[1]]
    record["clean"] = not still_files
    record["finished_at"] = time.strftime(ISO_UTC_FORMAT, time.gmtime(time.time()))
    print(f"deleted {len(record['stack_files_deleted'])} stack file(s) in {repo} {scope}; {len(still_files)} remain")
    return record


def write_record(path: str, record: dict) -> None:
    try:
        target = pathlib.Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"WARNING: could not write the record to {path} ({exc})", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", required=True, help="owner/name of the leased project's GitOps repository (its project repository with --role project)")
    parser.add_argument("--project", required=True, help="the leased PROJECT_ID the repository must belong to")
    parser.add_argument("--build", required=True, help="the eval build id, for the record")
    parser.add_argument("--scope", default="at lease time", help="what this reset is for, in the record and the log")
    parser.add_argument("--record", default="", help="write the JSON record of what happened here")
    parser.add_argument("--dry-run", action="store_true", help="list what would go; write nothing")
    parser.add_argument(
        "--forge", choices=(ledgers.FORGE_GITHUB, ledgers.FORGE_GITLAB), default=ledgers.FORGE_GITHUB,
        help="github: --repo is owner/name on github.com; gitlab: --repo is the project path under the pool's group, and merge requests are what close (hack/ci_gitlab_forge.py)",
    )
    parser.add_argument("--host", default=None, help="gitlab only: the instance's hostname (default gitlab.com); a self-managed GitLab (kube-agents#3682)")
    parser.add_argument("--ca-file", default=None, help="gitlab only: a PEM CA to trust for --host, the instance's private CA")
    parser.add_argument(
        "--kcc-cluster", default="",
        help=f"github only: the seeded cluster that runs Config Connector, whose planted declaration this deletes (default {DEFAULT_KCC_CLUSTER})",
    )
    parser.add_argument(
        "--role", choices=(ROLE_GITOPS, ROLE_PROJECT), default=ROLE_GITOPS,
        help="gitops: --repo is the leased project's GitOps repository, reset whole; project: --repo is its project repository, "
        "and only the files the planner fixture plants there go (github only)",
    )
    args = parser.parse_args(argv)
    if args.forge != ledgers.FORGE_GITLAB and (args.host or args.ca_file):
        parser.error("--host and --ca-file apply to --forge gitlab only")
    if args.role == ROLE_PROJECT and (args.forge != ledgers.FORGE_GITHUB or args.kcc_cluster):
        parser.error("--role project is github only, and takes no --kcc-cluster")
    token = os.environ.get(TOKEN_ENV, "")
    if not token:
        print(f"ERROR: {TOKEN_ENV} is not set; nothing to authenticate with", file=sys.stderr)
        return 2
    record = new_record(args.repo, args.project, args.build, args.scope, args.dry_run)
    record["role"] = args.role
    forge = "GitLab" if args.forge == ledgers.FORGE_GITLAB else "GitHub"
    host = args.host or ledgers.FORGE_HOSTS[args.forge]
    limited: tuple = ()
    try:
        if args.forge == ledgers.FORGE_GITLAB:
            import ci_gitlab_forge as gitlab

            limited = (gitlab.RateLimited,)
            gitlab.configure_ca(args.ca_file)
            gitlab.reset_merge_requests(args.repo, args.project, args.build, args.scope, token, args.dry_run, record, host=host)
        elif args.role == ROLE_PROJECT:
            reset_project_files(args.repo, args.project, args.scope, token, args.dry_run, record)
        else:
            reset(args.repo, args.project, args.build, args.scope, token, args.dry_run, record, kcc_cluster=args.kcc_cluster)
    except ResetError as exc:
        record["error"] = str(exc)
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except RateLimitExhausted as exc:
        # GitHub's shared limit outlasted the wait: named as the limit, not
        # as the token's reach, and the repository is not clean (#6105).
        record["error"] = str(exc)
        record["rate_limited"] = True
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except limited as exc:
        # GitLab's limit, reported as the GitHub path reports its HTTPError:
        # in the record and on stderr, and the repository is not clean.
        record["error"] = str(exc)
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except urllib.error.HTTPError as exc:
        record["error"] = f"{forge} answered {describe(exc)} reading {args.repo}"
        print(
            f"ERROR: {record['error']}; a 403 or 404 here is the token's reach, not an empty repository",
            file=sys.stderr,
        )
        return 1
    except (OSError, http.client.HTTPException) as exc:
        record["error"] = f"could not reach {host} ({type(exc).__name__}: {exc})"
        print(f"ERROR: {record['error']}", file=sys.stderr)
        return 1
    finally:
        # On every exit, the faulted ones included: the record is the
        # artifact the shell step names as evidence.
        if args.record:
            write_record(args.record, record)
    if args.dry_run:
        return 0
    return 0 if record["clean"] else 1


if __name__ == "__main__":
    sys.exit(main())
