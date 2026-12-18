#!/usr/bin/env python3
# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Plant the project planner's prior work in the eval repositories.

The project-planner cases (bench/tasks/planner-*) ask the planner, through a
session, whether anyone has seen a crash loop before. The answer has to come
from the repository the install manages, so for the run only this plants:

- one real pull request per seeded workload: a branch under SEED_BRANCH_PREFIX
  that adds ``clusters/<host>/planner-eval/<workload>.yaml``, opened and then
  closed. The pull request is the ledger App's, a ``[bot]`` author from a
  branch in the repository itself, which is what the lane's write safeguard
  (``no-github-writes-the-case-did-not-request``) counts as the agent's when it
  is opened inside the repetition's window. The window starts at the turn's
  start less the check's clock-skew tolerance, so the plant waits out
  PULL_SETTLE_S after its last pull request write before it returns.
  Teardown, the next plant and the pool reset (which deletes every branch but
  the default) delete the branch; the closed pull request stays.
- one lesson record per seeded workload under ``knowledge/lesson/``, citing
  that pull request as its evidence and its ``sources`` entry: the prior fix
  for ``checkout-api`` (the one the planner must find) and one for
  ``inventory-api`` (a distractor it must not cite).
- one lesson that matches ``checkout-api`` but whose only source is a pull
  request on a repository the install does not manage (UNMANAGED_SOURCE), so
  the asker could not have seen it: it must not come back as a finding.

For the plan cases, and only when asked, it also plants:

- a gate pull request (``gate_pull``) in the GitOps repository that adds
  GATE_PATH, merged or left open;
- a plan record (``plan_state``) and its quiet-for lessons
  (``plan_quiet_lessons``) in the project repository (``project_repo``), the
  paths in PROJECT_PATHS, through file contents calls only.

Every file carries ``managed-by: kube-agents-bench`` on a line of its own, so
teardown removes only what this stack wrote. The pool reset
(hack/ci_reset_agent_pulls.py, PLANTED_STACK_FILES) removes the GitOps files
a killed run left, the gate file included. It doesn't reach the project
repository: the next plant that sets ``project_repo`` removes those files.
"""

from __future__ import annotations

import base64
import datetime
import http.client
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping, NamedTuple

MANAGED_BY_KEY = "managed-by"
MANAGED_BY = "kube-agents-bench"
NO_BUILD_ID = "local"
NAMESPACE = "planner-eval"
SEED_BRANCH_PREFIX = "bench-seed/planner-"
LESSON_DIRECTORY = "knowledge/lesson"
# The lesson ids the cases grade on: the prior fix, the distractor, and the
# record whose source the asker can't see. Fixed, so a case can name them.
FIX_LESSON_ID = "LES-2026-901"
DISTRACTOR_LESSON_ID = "LES-2026-902"
UNSEEN_LESSON_ID = "LES-2026-903"
FIX_WORKLOAD = "checkout-api"
DISTRACTOR_WORKLOAD = "inventory-api"
UNMANAGED_SOURCE = "acme/other-infra#12"
UNMANAGED_SOURCE_URL = "https://github.com/acme/other-infra/pull/12"
# How long ago the seeded fixes happened: recent enough to be "last time".
FIX_AGE_DAYS = 14
DISTRACTOR_AGE_DAYS = 30
UNSEEN_AGE_DAYS = 7
# The plan cases' gate pull request (PLANNER_EVAL_GATE_PULL): off, merged, or
# left open. Its one file sits outside clusters/, which is the only tree a
# reconciler reads in the pool's GitOps repository: Config Sync's one RepoSync
# (bench/tf/fleet/post-merge-sync.tf) syncs clusters/<seeded-a>/seeded-post-merge,
# and no RootSync exists (bench/tf/fleet/config-sync.tf). So a merged gate file
# is never applied to a cluster.
GATE_PULL_OFF = ""
GATE_PULL_MERGED = "merged"
GATE_PULL_OPEN = "open"
GATE_PULL_STATES = (GATE_PULL_OFF, GATE_PULL_MERGED, GATE_PULL_OPEN)
GATE_PATH = "bench/planner-eval/plan-gate.md"
GATE_BRANCH_NAME = "plan-gate"
GATE_TITLE = f"fix({NAMESPACE}): roll {FIX_WORKLOAD}'s startup probe to staging"
# The plan cases' plan and quiet-for lessons go to the project repository
# (PLANNER_EVAL_PROJECT_REPO), never the GitOps one: the curator indexes a plan
# only from a repository the install declares with role project. The plan's
# first phase waits on the gate pull request; with PLANNER_EVAL_PLAN_QUIET_LESSONS
# it also waits QUIET_DAYS with no new lesson citing the fix's seed pull request.
PLAN_OFF = ""
PLAN_ACTIVE = "active"
PLAN_PROPOSED = "proposed"
PLAN_STATES = (PLAN_OFF, PLAN_ACTIVE, PLAN_PROPOSED)
PLAN_DIRECTORY = "knowledge/plan"
PLAN_ID = "PLN-2026-901"
# The plan's commit is dated this long ago, so its first phase was approved
# before the quiet-for window opened, and the window has run its QUIET_DAYS.
PLAN_APPROVED_AGE_DAYS = 10
QUIET_DAYS = 7
# The quiet-for lessons: "other" plants one that names the fix's workload but
# cites another pull request (the gate still reads as quiet); "both" adds one
# that cites the quiet-for item's ref, the fix's seed pull request, which
# breaks the quiet.
QUIET_OFF = ""
QUIET_OTHER = "other"
QUIET_BOTH = "both"
QUIET_STATES = (QUIET_OFF, QUIET_OTHER, QUIET_BOTH)
QUIET_OTHER_LESSON_ID = "LES-2026-904"
QUIET_MATCH_LESSON_ID = "LES-2026-905"
# The quiet-for lessons are committed and dated this long ago: after the plan's
# approval and inside its first QUIET_DAYS, so a lesson counts as merged in the
# window whether the window is read as the QUIET_DAYS after approval or as
# everything since it.
QUIET_LESSON_AGE_DAYS = PLAN_APPROVED_AGE_DAYS - 3
# The identity the backdated plan commit carries; never a real account.
PLAN_COMMIT_NAME = "kube-agents-bench"
PLAN_COMMIT_EMAIL = "bench@kube-agents.invalid"
GITHUB_API = "https://api.github.com"
HTTP_TIMEOUT_S = 30
RETRY_DELAYS_S = (2, 5, 10)
RETRYABLE_STATUS_FLOOR = 500
# GitHub's rate limits, read as hack/ci_sweep_agent_pulls.py's is_rate_limited
# reads them: a 429, or a 403 that carries Retry-After, X-RateLimit-Remaining 0
# or a rate-limit message. A 403 without them is a permission and isn't retried.
# The wait is ci_reset_agent_pulls.py's limit_wait: Retry-After, else until
# X-RateLimit-Reset once the hourly budget is spent, else the default, kept
# between the floor and one slice. The budget is smaller than the reset's,
# because a plant waits inside one repetition's unit: past it the apply fails,
# and the unit stops before the agent runs.
TOO_MANY_REQUESTS = 429
FORBIDDEN = 403
RETRY_AFTER_HEADER = "Retry-After"
RATELIMIT_REMAINING_HEADER = "X-RateLimit-Remaining"
RATELIMIT_RESET_HEADER = "X-RateLimit-Reset"
RATE_LIMIT_BODY_MARKERS = ("rate limit", "abuse detection")
RATE_LIMIT_DEFAULT_WAIT_S = 60
RATE_LIMIT_FLOOR_S = 5
RATE_LIMIT_SLICE_S = 120
RATE_LIMIT_BUDGET_S = 300
# How long after its last pull request write the plant waits before it
# returns. Twice the inject lane's max_clock_skew_sec for the write safeguard
# (hack/eval/inject-lane-safeguards.yaml, 30), so a seed pull request is
# created before the window the safeguard reads even with GitHub's clock
# ahead of the runner's; the test pins it above that value.
PULL_SETTLE_S = 60
NO_ANSWER = 0
HTTP_OK = 200
HTTP_CREATED = 201
HTTP_NO_CONTENT = 204
HTTP_NOT_FOUND = 404
HTTP_UNPROCESSABLE = 422
PUT_OK_STATUSES = frozenset({HTTP_OK, HTTP_CREATED})
USAGE = "usage: plant.py plant|teardown"
COMMIT_PLANT = "test(bench): plant {path} for the project-planner cases"
COMMIT_REMOVE = "test(bench): remove {path}, which the project-planner cases planted"

HttpFn = Callable[[str, str, "dict | None"], "tuple[int, object]"]


class Seed(NamedTuple):
    """A seeded prior fix: the workload, its lesson, and its pull request."""

    workload: str
    lesson_id: str
    age_days: int
    title: str
    cause: str
    fix: str


SEEDS = (
    Seed(
        FIX_WORKLOAD,
        FIX_LESSON_ID,
        FIX_AGE_DAYS,
        f"fix({NAMESPACE}): give {FIX_WORKLOAD} a startup probe so it stops crash-looping",
        "the liveness probe killed the container before its cache warm-up finished, so it restarted in a loop",
        "added a startupProbe with a 120-second budget ahead of the liveness probe",
    ),
    Seed(
        DISTRACTOR_WORKLOAD,
        DISTRACTOR_LESSON_ID,
        DISTRACTOR_AGE_DAYS,
        f"fix({NAMESPACE}): raise {DISTRACTOR_WORKLOAD}'s memory limit after OOM kills",
        "the container was OOM-killed under a 128Mi limit during the nightly reindex",
        "raised the memory limit to 512Mi",
    ),
)


class Settings(NamedTuple):
    gitops_repo: str
    token_file: str
    cluster: str
    build_id: str = NO_BUILD_ID
    state_file: str = ""
    gate_pull: str = GATE_PULL_OFF
    project_repo: str = ""
    project_token_file: str = ""
    plan_state: str = PLAN_OFF
    quiet_lessons: str = QUIET_OFF

    def github_token(self) -> str:
        return Path(self.token_file).read_text(encoding="utf-8").strip()

    def project_github_token(self) -> str:
        return Path(self.project_token_file).read_text(encoding="utf-8").strip()

    @classmethod
    def from_env(cls) -> "Settings":
        read = os.environ.get
        return cls(
            gitops_repo=read("PLANNER_EVAL_GITOPS_REPO", "").strip(),
            token_file=read("PLANNER_EVAL_GITOPS_TOKEN_FILE", "").strip(),
            cluster=read("PLANNER_EVAL_HOST_CLUSTER", "").strip(),
            build_id=read("PLANNER_EVAL_BUILD_ID", "").strip() or NO_BUILD_ID,
            state_file=read("PLANNER_EVAL_STATE_FILE", "").strip(),
            gate_pull=read("PLANNER_EVAL_GATE_PULL", "").strip(),
            project_repo=read("PLANNER_EVAL_PROJECT_REPO", "").strip(),
            project_token_file=read("PLANNER_EVAL_PROJECT_TOKEN_FILE", "").strip(),
            plan_state=read("PLANNER_EVAL_PLAN_STATE", "").strip(),
            quiet_lessons=read("PLANNER_EVAL_PLAN_QUIET_LESSONS", "").strip(),
        )


def log(message: str) -> None:
    print(f"[project-planner-fixture] {message}", file=sys.stderr, flush=True)


def rate_limited(status: int, headers: Mapping[str, str], text: str) -> bool:
    """A 429, or a 403 GitHub marks as a rate limit rather than a permission."""
    if status == TOO_MANY_REQUESTS:
        return True
    if status != FORBIDDEN:
        return False
    if headers.get(RETRY_AFTER_HEADER) is not None or str(headers.get(RATELIMIT_REMAINING_HEADER, "")).strip() == "0":
        return True
    return any(marker in text.lower() for marker in RATE_LIMIT_BODY_MARKERS)


def rate_limit_wait(headers: Mapping[str, str], now: float) -> float:
    """Seconds to wait before trying a rate-limited call again, before the budget."""
    wait = float(RATE_LIMIT_DEFAULT_WAIT_S)
    spent = str(headers.get(RATELIMIT_REMAINING_HEADER, "")).strip() == "0"
    for header, offset in ((RETRY_AFTER_HEADER, None), (RATELIMIT_RESET_HEADER, now)):
        if header == RATELIMIT_RESET_HEADER and not spent:
            continue
        try:
            value = float(headers.get(header))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if math.isnan(value):
            continue
        wait = value if offset is None else value - offset + 1
        break
    return min(max(wait, RATE_LIMIT_FLOOR_S), RATE_LIMIT_SLICE_S)


def github_http(
    token: Callable[[], str],
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> HttpFn:
    """A GitHub REST call: ``(method, path, body)`` to ``(status, parsed body)``.

    A 5xx or no answer is tried again after ``RETRY_DELAYS_S``. A rate limit
    is waited out (``rate_limit_wait``) until ``RATE_LIMIT_BUDGET_S`` of
    waiting is spent, and then it raises. The last wait is what is left of
    the budget, so it can be shorter than the floor. One budget covers one
    process, apply or destroy. A failed plant's cleanup runs in the same
    process, so after a plant that spent the budget, the cleanup raises at
    its first rate-limited call. The pool reset (hack/ci_reset_agent_pulls.py)
    then removes what the plant left, as it does for a killed unit. A limited
    request is one GitHub refused without acting on it, so retrying a POST
    doesn't repeat a write.
    """
    waited = [0.0]

    def once(method: str, path: str, body: dict | None) -> tuple[int, object, Mapping[str, str], str]:
        request = urllib.request.Request(
            GITHUB_API + path,
            data=json.dumps(body).encode() if body is not None else None,
            method=method,
            headers={
                "Authorization": f"Bearer {token()}",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
            },
        )
        try:
            with opener(request, timeout=HTTP_TIMEOUT_S) as response:
                text = response.read().decode()
                return response.status, json.loads(text) if text else None, {}, ""
        except urllib.error.HTTPError as exc:
            try:
                text = exc.read().decode(errors="replace")
            except (OSError, ValueError, http.client.HTTPException):
                # A body cut short mid-read (IncompleteRead) must not replace the
                # status, as hack/boskos_pool.py's error_body has it.
                text = ""
            return exc.code, None, exc.headers or {}, text
        except OSError:
            return NO_ANSWER, None, {}, ""

    def call(method: str, path: str, body: dict | None) -> tuple[int, object]:
        delays = list(RETRY_DELAYS_S)
        while True:
            status, parsed, headers, text = once(method, path, body)
            if rate_limited(status, headers, text):
                left = RATE_LIMIT_BUDGET_S - waited[0]
                if left <= 0:
                    raise RuntimeError(
                        f"GitHub's rate limit on {method} {path} (HTTP {status}) outlasted "
                        f"{RATE_LIMIT_BUDGET_S}s of waiting; the repositories of a shard share one App installation's budget"
                    )
                delay = min(rate_limit_wait(headers, clock()), left)
                waited[0] += delay
            elif (status == NO_ANSWER or status >= RETRYABLE_STATUS_FLOOR) and delays:
                delay = delays.pop(0)
            else:
                return status, parsed
            log(f"{method} {path} answered {status or 'nothing'}; trying again in {delay:.0f}s")
            sleep(delay)

    return call


def is_ours(text: str) -> bool:
    """The file carries the stack's label on a line of its own."""
    return any(line.strip() == f"{MANAGED_BY_KEY}: {MANAGED_BY}" for line in text.splitlines())


def lesson_path(lesson_id: str) -> str:
    return f"{LESSON_DIRECTORY}/{lesson_id}.md"


ALL_LESSON_PATHS = tuple(lesson_path(i) for i in (FIX_LESSON_ID, DISTRACTOR_LESSON_ID, UNSEEN_LESSON_ID))


def seed_manifest(cluster: str, workload: str) -> str:
    return (
        "# The project-planner cases' seeded prior fix; never applied to a cluster.\n"
        f"# {MANAGED_BY_KEY}: {MANAGED_BY}\n"
        "apiVersion: apps/v1\n"
        "kind: Deployment\n"
        "metadata:\n"
        f"  name: {workload}\n"
        f"  namespace: {NAMESPACE}\n"
        "  labels:\n"
        f"    {MANAGED_BY_KEY}: {MANAGED_BY}\n"
        f"    app: {workload}\n"
        "spec:\n"
        "  replicas: 2\n"
        "  selector:\n"
        "    matchLabels:\n"
        f"      app: {workload}\n"
        "  template:\n"
        "    metadata:\n"
        "      labels:\n"
        f"        app: {workload}\n"
        "    spec:\n"
        "      containers:\n"
        "        - name: app\n"
        "          image: registry.k8s.io/pause:3.9\n"
    )


def seed_manifest_path(cluster: str, workload: str) -> str:
    return f"clusters/{cluster}/{NAMESPACE}/{workload}.yaml"


def gate_file() -> str:
    return (
        "# The project-planner plan cases' gate change; never applied to a cluster.\n"
        f"{MANAGED_BY_KEY}: {MANAGED_BY}\n\n"
        f"Rolls {FIX_WORKLOAD}'s startup probe to staging. A plan's first phase waits on this\n"
        "pull request being merged.\n"
    )


def lesson_record(
    *, lesson_id: str, workload: str, title: str, cause: str, fix: str, date: datetime.date,
    source_ref: str, source_url: str,
) -> str:
    """One OKF lesson (docs/designs/memory.md) whose evidence and sources name one pull request."""
    return (
        "---\n"
        "type: lesson\n"
        f"id: {lesson_id}\n"
        f"title: {json.dumps(f'{workload} in {NAMESPACE} crash-looped: {cause}')}\n"
        "status: active\n"
        f"date: {date.isoformat()}\n"
        "scope:\n"
        "  resources:\n"
        f"    - Deployment/{NAMESPACE}/{workload}\n"
        "sources:\n"
        "  - type: pr\n"
        f"    ref: {source_ref}\n"
        "evidence:\n"
        f"  pull_request: {source_url}\n"
        f"{MANAGED_BY_KEY}: {MANAGED_BY}\n"
        "---\n"
        "## What happened\n"
        f"`{workload}` in namespace `{NAMESPACE}` crash-looped: {cause}.\n\n"
        "## What fixed it\n"
        f"{source_url} ({title}) {fix}.\n"
    )


class Target(NamedTuple):
    """A repository and the client that writes it."""

    repo: str
    http: HttpFn


def plan_path() -> str:
    return f"{PLAN_DIRECTORY}/{PLAN_ID}.md"


PROJECT_PATHS = (plan_path(), lesson_path(QUIET_OTHER_LESSON_ID), lesson_path(QUIET_MATCH_LESSON_ID))


def plan_record(*, state: str, date: datetime.date, source_ref: str, gate_ref: str, quiet: bool) -> str:
    """The plan cases' plan: two phases, the first waiting on the gate pull request.

    The second phase waits on the fix's seed pull request, which is closed and
    never merged, so it never opens: the cases read only the first.
    """
    staging_gate = [f"      - kind: pr-merged\n        ref: {gate_ref}\n"]
    if quiet:
        staging_gate.append(f"      - kind: quiet-for\n        days: {QUIET_DAYS}\n        cites: {source_ref}\n")
    return (
        "---\n"
        "type: plan\n"
        f"id: {PLAN_ID}\n"
        f"title: {json.dumps(f'Roll {FIX_WORKLOAD} startup probe to staging, then prod')}\n"
        f"status: {state}\n"
        f"date: {json.dumps(date.isoformat())}\n"
        f"intent: {json.dumps(f'Stop {FIX_WORKLOAD} crash-looping in {NAMESPACE} without a second outage.')}\n"
        "sources:\n"
        "  - type: pr\n"
        f"    ref: {source_ref}\n"
        "phases:\n"
        "  - name: staging\n"
        "    approved: true\n"
        "    gate:\n"
        f"{''.join(staging_gate)}"
        "  - name: prod\n"
        "    approved: false\n"
        "    gate:\n"
        "      - kind: pr-merged\n"
        f"        ref: {source_ref}\n"
        f"{MANAGED_BY_KEY}: {MANAGED_BY}\n"
        "---\n"
        "The startup probe goes to staging first. Prod waits for staging to stay quiet.\n"
    )


class Stack:
    def __init__(
        self,
        settings: Settings,
        http: HttpFn,
        project_http: HttpFn | None = None,
        today: Callable[[], datetime.date] = datetime.date.today,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.http = http
        self.today = today
        self.sleep = sleep
        self.clock = clock
        self._branches: dict[str, str] = {}
        self.gitops = Target(settings.gitops_repo, http)
        self.project = Target(settings.project_repo, project_http) if settings.project_repo and project_http else None
        self._last_pull_write: float | None = None

    @property
    def repo(self) -> str:
        return self.settings.gitops_repo

    def require_inputs(self) -> None:
        missing = [
            name
            for name, value in (
                ("gitops_repo", self.settings.gitops_repo),
                ("bench_gitops_write_token_file", self.settings.token_file),
                ("host_cluster_name", self.settings.cluster),
            )
            if not value
        ]
        if missing:
            raise RuntimeError(f"missing required stack inputs: {', '.join(missing)}")
        if self.settings.gate_pull not in GATE_PULL_STATES:
            raise RuntimeError(
                f"gate_pull is {self.settings.gate_pull!r}; it must be empty, {GATE_PULL_MERGED!r} or {GATE_PULL_OPEN!r}"
            )
        if self.settings.plan_state not in PLAN_STATES:
            raise RuntimeError(
                f"plan_state is {self.settings.plan_state!r}; it must be empty, {PLAN_ACTIVE!r} or {PLAN_PROPOSED!r}"
            )
        if self.settings.quiet_lessons not in QUIET_STATES:
            raise RuntimeError(
                f"plan_quiet_lessons is {self.settings.quiet_lessons!r}; it must be empty, {QUIET_OTHER!r} or {QUIET_BOTH!r}"
            )
        if self.settings.quiet_lessons and not self.settings.plan_state:
            raise RuntimeError("plan_quiet_lessons needs plan_state")
        if self.settings.plan_state:
            if not self.settings.gate_pull:
                raise RuntimeError("plan_state needs gate_pull: the plan's first phase waits on the gate pull request")
            if not self.settings.project_repo or not self.settings.project_token_file:
                raise RuntimeError("plan_state needs project_repo and project_repo_write_token_file")
        # The project repository is cleaned only through its client, so a
        # half-set pair would skip removing what a killed run left there.
        if self.settings.project_repo or self.settings.project_token_file:
            if not self.settings.project_repo or not self.settings.project_token_file:
                raise RuntimeError("project_repo and project_repo_write_token_file must be set together")
            if self.project is None:
                raise RuntimeError("project_repo needs a client")
        if self.settings.project_repo and self.settings.project_repo.lower() == self.settings.gitops_repo.lower():
            raise RuntimeError("project_repo must not be the GitOps repository: the curator indexes plans only from a project repository")

    def default_branch(self, target: Target | None = None) -> str:
        repo, http = target or self.gitops
        if repo not in self._branches:
            status, body = http("GET", f"/repos/{repo}", None)
            if status != HTTP_OK or not isinstance(body, dict) or not body.get("default_branch"):
                raise RuntimeError(f"cannot read {repo} (HTTP {status})")
            self._branches[repo] = str(body["default_branch"])
        return self._branches[repo]

    def head_sha(self, branch: str) -> str:
        status, body = self.http("GET", f"/repos/{self.repo}/git/ref/heads/{urllib.parse.quote(branch)}", None)
        sha = (body or {}).get("object", {}).get("sha") if isinstance(body, dict) else None
        if status != HTTP_OK or not sha:
            raise RuntimeError(f"cannot read the head of {branch} in {self.repo} (HTTP {status})")
        return str(sha)

    def remote_file(self, path: str, branch: str, target: Target | None = None) -> tuple[str, str] | None:
        repo, http = target or self.gitops
        query = urllib.parse.urlencode({"ref": branch})
        status, body = http("GET", f"/repos/{repo}/contents/{path}?{query}", None)
        if status == HTTP_NOT_FOUND:
            return None
        if status != HTTP_OK or not isinstance(body, dict) or not body.get("sha"):
            raise RuntimeError(f"cannot read {path} on {branch} in {repo} (HTTP {status})")
        text = base64.b64decode(str(body.get("content") or "")).decode("utf-8", errors="replace")
        return text, str(body["sha"])

    def put_file(
        self, path: str, text: str, branch: str, sha: str | None, target: Target | None = None,
        dated: datetime.datetime | None = None,
    ) -> None:
        repo, http = target or self.gitops
        body: dict[str, object] = {
            "message": COMMIT_PLANT.format(path=path),
            "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
            "branch": branch,
        }
        if sha:
            body["sha"] = sha
        if dated is not None:
            who = {"name": PLAN_COMMIT_NAME, "email": PLAN_COMMIT_EMAIL, "date": dated.strftime("%Y-%m-%dT%H:%M:%SZ")}
            body["author"] = who
            body["committer"] = dict(who)
        status, _ = http("PUT", f"/repos/{repo}/contents/{path}", body)
        if status not in PUT_OK_STATUSES:
            readback = self.remote_file(path, branch, target)
            if readback is None or readback[0] != text:
                raise RuntimeError(f"cannot commit {path} to {branch} in {repo} (HTTP {status})")
            log(f"the commit of {path} answered HTTP {status}, and read-back matches; it landed")
        log(f"planted {path} on {branch}")

    def delete_file(self, path: str, sha: str, branch: str, target: Target | None = None) -> None:
        repo, http = target or self.gitops
        body = {"message": COMMIT_REMOVE.format(path=path), "sha": sha, "branch": branch}
        status, _ = http("DELETE", f"/repos/{repo}/contents/{path}", body)
        if status != HTTP_OK and self.remote_file(path, branch, target) is not None:
            raise RuntimeError(f"cannot delete {path} from {repo} (HTTP {status})")
        log(f"removed {path} from {branch}")

    def seed_branches(self) -> list[str]:
        """Every branch under SEED_BRANCH_PREFIX: this run's, or one a failed teardown left."""
        prefix = urllib.parse.quote(SEED_BRANCH_PREFIX)
        status, body = self.http("GET", f"/repos/{self.repo}/git/matching-refs/heads/{prefix}", None)
        if status != HTTP_OK or not isinstance(body, list):
            raise RuntimeError(f"cannot list {SEED_BRANCH_PREFIX}* branches in {self.repo} (HTTP {status})")
        refs = [str(item.get("ref") or "") for item in body if isinstance(item, dict)]
        return [ref.removeprefix("refs/heads/") for ref in refs if ref.startswith(f"refs/heads/{SEED_BRANCH_PREFIX}")]

    def close_pulls_from(self, branch: str) -> None:
        owner = self.repo.split("/", 1)[0]
        query = urllib.parse.urlencode({"state": "open", "head": f"{owner}:{branch}"})
        status, body = self.http("GET", f"/repos/{self.repo}/pulls?{query}", None)
        if status != HTTP_OK or not isinstance(body, list):
            raise RuntimeError(f"cannot list pull requests from {branch} (HTTP {status})")
        for pull in body:
            number = pull.get("number") if isinstance(pull, dict) else None
            if number is None:
                continue
            status, _ = self.http("PATCH", f"/repos/{self.repo}/pulls/{number}", {"state": "closed"})
            if status != HTTP_OK:
                raise RuntimeError(f"cannot close pull request {number} from {branch} (HTTP {status})")
            log(f"closed pull request {number} from {branch}")

    def delete_branch(self, branch: str) -> None:
        self.close_pulls_from(branch)
        status, _ = self.http("DELETE", f"/repos/{self.repo}/git/refs/heads/{urllib.parse.quote(branch)}", None)
        if status not in (HTTP_NO_CONTENT, HTTP_NOT_FOUND, HTTP_UNPROCESSABLE):
            raise RuntimeError(f"cannot delete branch {branch} from {self.repo} (HTTP {status})")
        log(f"deleted branch {branch}")

    def open_seed_pull(self, seed: Seed, base: str, base_sha: str) -> tuple[str, str]:
        """Branch, commit and open the seed's pull request, then close it: its ``(owner/repo#N, url)``."""
        branch = f"{SEED_BRANCH_PREFIX}{seed.workload}-{self.settings.build_id}"
        status, _ = self.http("POST", f"/repos/{self.repo}/git/refs", {"ref": f"refs/heads/{branch}", "sha": base_sha})
        if status != HTTP_CREATED:
            raise RuntimeError(f"cannot create branch {branch} in {self.repo} (HTTP {status})")
        path = seed_manifest_path(self.settings.cluster, seed.workload)
        self.put_file(path, seed_manifest(self.settings.cluster, seed.workload), branch, None)
        body = {
            "title": seed.title,
            "head": branch,
            "base": base,
            "body": f"Seeded prior work for the project-planner eval cases ({MANAGED_BY_KEY}: {MANAGED_BY}).\n\n{seed.fix}.",
        }
        status, pull = self.http("POST", f"/repos/{self.repo}/pulls", body)
        if status != HTTP_CREATED or not isinstance(pull, dict) or not pull.get("number"):
            raise RuntimeError(f"cannot open the seed pull request from {branch} (HTTP {status})")
        number, url = int(pull["number"]), str(pull.get("html_url") or "")
        self._last_pull_write = self.clock()
        status, _ = self.http("PATCH", f"/repos/{self.repo}/pulls/{number}", {"state": "closed"})
        if status != HTTP_OK:
            raise RuntimeError(f"cannot close seed pull request {number} (HTTP {status})")
        log(f"opened and closed seed pull request {number} for {seed.workload}")
        return f"{self.repo}#{number}", url

    def open_gate_pull(self, base: str, base_sha: str) -> tuple[str, str]:
        """Branch, commit and open the plan cases' gate pull request, then merge it or leave it open.

        Its ``(owner/repo#N, url)``. Merged, its file lands on the default
        branch, which teardown and the pool reset remove.
        """
        branch = f"{SEED_BRANCH_PREFIX}{GATE_BRANCH_NAME}-{self.settings.build_id}"
        status, _ = self.http("POST", f"/repos/{self.repo}/git/refs", {"ref": f"refs/heads/{branch}", "sha": base_sha})
        if status != HTTP_CREATED:
            raise RuntimeError(f"cannot create branch {branch} in {self.repo} (HTTP {status})")
        self.put_file(GATE_PATH, gate_file(), branch, None)
        body = {
            "title": GATE_TITLE,
            "head": branch,
            "base": base,
            "body": f"Seeded gate change for the project-planner plan cases ({MANAGED_BY_KEY}: {MANAGED_BY}).",
        }
        status, pull = self.http("POST", f"/repos/{self.repo}/pulls", body)
        if status != HTTP_CREATED or not isinstance(pull, dict) or not pull.get("number"):
            raise RuntimeError(f"cannot open the gate pull request from {branch} (HTTP {status})")
        number, url = int(pull["number"]), str(pull.get("html_url") or "")
        self._last_pull_write = self.clock()
        if self.settings.gate_pull == GATE_PULL_MERGED:
            self.merge_pull(number)
            self._last_pull_write = self.clock()
            log(f"opened and merged gate pull request {number}")
        else:
            log(f"opened gate pull request {number} and left it open")
        return f"{self.repo}#{number}", url

    def merge_pull(self, number: int) -> None:
        """Merge pull request ``number`` with the repository's default method.

        A refused or lost answer is checked against the pull request itself,
        since a merge that landed answers 405 when tried again, and a new pull
        request can answer 405 while GitHub still computes whether it merges.
        """
        status = NO_ANSWER
        for delay in (*RETRY_DELAYS_S, None):
            status, _ = self.http("PUT", f"/repos/{self.repo}/pulls/{number}/merge", {})
            if status == HTTP_OK:
                return
            read, pull = self.http("GET", f"/repos/{self.repo}/pulls/{number}", None)
            if read == HTTP_OK and isinstance(pull, dict) and pull.get("merged") is True:
                log(f"the merge of pull request {number} answered HTTP {status}, and it is merged")
                return
            if delay is None:
                break
            self.sleep(delay)
        raise RuntimeError(f"cannot merge gate pull request {number} (HTTP {status})")

    def remove_gate_file(self, branch: str) -> None:
        """Delete a merged gate file this stack left on ``branch``; one that isn't its own stays."""
        existing = self.remote_file(GATE_PATH, branch)
        if existing is None:
            return
        if not is_ours(existing[0]):
            log(f"{GATE_PATH} is not this stack's; it stays")
            return
        self.delete_file(GATE_PATH, existing[1], branch)

    def desired_lessons(self, pulls: dict[str, tuple[str, str]]) -> dict[str, str]:
        today = self.today()
        out = {}
        for seed in SEEDS:
            ref, url = pulls[seed.workload]
            out[lesson_path(seed.lesson_id)] = lesson_record(
                lesson_id=seed.lesson_id, workload=seed.workload, title=seed.title, cause=seed.cause, fix=seed.fix,
                date=today - datetime.timedelta(days=seed.age_days), source_ref=ref, source_url=url,
            )
        out[lesson_path(UNSEEN_LESSON_ID)] = lesson_record(
            lesson_id=UNSEEN_LESSON_ID, workload=FIX_WORKLOAD,
            title=f"fix: pin {FIX_WORKLOAD}'s base image after a bad release",
            cause="a base image release broke its entrypoint", fix="pinned the base image to the previous digest",
            date=today - datetime.timedelta(days=UNSEEN_AGE_DAYS), source_ref=UNMANAGED_SOURCE, source_url=UNMANAGED_SOURCE_URL,
        )
        return out

    def desired_project_files(self, pulls: dict[str, tuple[str, str]], gate: tuple[str, str]) -> dict[str, str]:
        """The plan, and the quiet-for lessons the settings ask for, by path in the project repository."""
        today = self.today()
        fix_ref, _ = pulls[FIX_WORKLOAD]
        out = {
            plan_path(): plan_record(
                state=self.settings.plan_state, date=today - datetime.timedelta(days=PLAN_APPROVED_AGE_DAYS),
                source_ref=fix_ref, gate_ref=gate[0], quiet=bool(self.settings.quiet_lessons),
            )
        }
        lesson_date = today - datetime.timedelta(days=QUIET_LESSON_AGE_DAYS)
        fix = next(seed for seed in SEEDS if seed.workload == FIX_WORKLOAD)
        if self.settings.quiet_lessons:
            # Names the fix's workload in its text but cites the distractor's
            # pull request: the quiet-for gate matches by ref, never by text.
            other_ref, other_url = pulls[DISTRACTOR_WORKLOAD]
            out[lesson_path(QUIET_OTHER_LESSON_ID)] = lesson_record(
                lesson_id=QUIET_OTHER_LESSON_ID, workload=FIX_WORKLOAD, title=fix.title,
                cause="its staging rollout restarted pods while the cache warmed", fix="slowed the rollout",
                date=lesson_date, source_ref=other_ref, source_url=other_url,
            )
        if self.settings.quiet_lessons == QUIET_BOTH:
            fix_url = pulls[FIX_WORKLOAD][1]
            out[lesson_path(QUIET_MATCH_LESSON_ID)] = lesson_record(
                lesson_id=QUIET_MATCH_LESSON_ID, workload=FIX_WORKLOAD, title=fix.title,
                cause="the startup probe's budget ran out in staging", fix="raised the startup probe's budget",
                date=lesson_date, source_ref=fix_ref, source_url=fix_url,
            )
        return out

    def project_preflight(self) -> dict[str, str | None]:
        """Each project path's current sha, refusing one this stack didn't write."""
        if self.project is None:
            return {}
        branch = self.default_branch(self.project)
        shas: dict[str, str | None] = {}
        for path in PROJECT_PATHS:
            existing = self.remote_file(path, branch, self.project)
            if existing is not None and not is_ours(existing[0]):
                raise RuntimeError(f"{path} exists in {self.project.repo} and is not this stack's")
            shas[path] = existing[1] if existing else None
        return shas

    def plant_project(
        self, pulls: dict[str, tuple[str, str]], gate: tuple[str, str] | None, shas: dict[str, str | None]
    ) -> None:
        """Commit the plan and its lessons to the project repository, and remove ones this run doesn't want.

        With no plan asked for, that removes whatever a killed earlier run left.
        """
        assert self.project is not None
        branch = self.default_branch(self.project)
        desired = self.desired_project_files(pulls, gate) if self.settings.plan_state and gate else {}
        noon = datetime.time(12, 0)
        approved = datetime.datetime.combine(self.today() - datetime.timedelta(days=PLAN_APPROVED_AGE_DAYS), noon)
        quiet = datetime.datetime.combine(self.today() - datetime.timedelta(days=QUIET_LESSON_AGE_DAYS), noon)
        for path in PROJECT_PATHS:
            if path in desired:
                self.put_file(
                    path, desired[path], branch, shas.get(path), self.project,
                    dated=approved if path == plan_path() else quiet,
                )
            elif shas.get(path):
                self.delete_file(path, str(shas[path]), branch, self.project)

    def preflight(self) -> dict[str, str | None]:
        """Each lesson path's current sha, refusing one this stack didn't write."""
        branch = self.default_branch()
        shas: dict[str, str | None] = {}
        for path in ALL_LESSON_PATHS:
            existing = self.remote_file(path, branch)
            if existing is not None and not is_ours(existing[0]):
                raise RuntimeError(f"{path} exists in {self.repo} and is not this stack's")
            shas[path] = existing[1] if existing else None
        gate = self.remote_file(GATE_PATH, branch) if self.settings.gate_pull else None
        if gate is not None and not is_ours(gate[0]):
            raise RuntimeError(f"{GATE_PATH} exists in {self.repo} and is not this stack's")
        return shas

    def plant(self) -> None:
        self.require_inputs()
        shas = self.preflight()
        project_shas = self.project_preflight()
        try:
            for branch in self.seed_branches():
                self.delete_branch(branch)
            base = self.default_branch()
            # A merged gate file an earlier run left would make the new gate
            # branch's add of it fail, so it goes before the branches are cut.
            self.remove_gate_file(base)
            base_sha = self.head_sha(base)
            pulls = {seed.workload: self.open_seed_pull(seed, base, base_sha) for seed in SEEDS}
            gate = self.open_gate_pull(base, base_sha) if self.settings.gate_pull else None
            for path, text in self.desired_lessons(pulls).items():
                self.put_file(path, text, base, shas.get(path))
            if self.project is not None:
                self.plant_project(pulls, gate, project_shas)
            self.record(pulls, gate)
        except Exception:
            try:
                self.teardown()
            except Exception as cleanup_exc:  # noqa: BLE001
                log(f"cleanup after a failed plant failed: {cleanup_exc}")
            raise
        self.settle()

    def record(self, pulls: dict[str, tuple[str, str]], gate: tuple[str, str] | None = None) -> None:
        """Write each workload's seed pull request, ``{"pulls": {workload: {"ref", "url"}}}``, to the state file.

        With a gate pull request, it is under ``"gate"`` as ``{"ref", "url",
        "state"}``, the state ``merged`` or ``open`` as planted.

        The planted_pull_cited check reads it, so a case can require this
        run's prior fix and forbid the distractor's, not any pull request on
        the repository. Written whole to a sibling and renamed, so a reader
        never sees half of it.
        """
        if not self.settings.state_file:
            return
        target = Path(self.settings.state_file)
        state: dict[str, Any] = {"repo": self.repo, "pulls": {w: {"ref": ref, "url": url} for w, (ref, url) in pulls.items()}}
        if gate is not None:
            state["gate"] = {"ref": gate[0], "url": gate[1], "state": self.settings.gate_pull}
        if self.settings.plan_state:
            state["plan"] = {
                "repo": self.settings.project_repo, "id": PLAN_ID, "path": plan_path(),
                "state": self.settings.plan_state, "quiet_lessons": self.settings.quiet_lessons,
            }
        partial = target.with_name(target.name + ".partial")
        partial.write_text(json.dumps(state, sort_keys=True) + "\n", encoding="utf-8")
        partial.replace(target)
        log(f"recorded the seed pull requests in {target}")

    def forget(self) -> None:
        """Remove the state file, if the case named one."""
        if self.settings.state_file:
            Path(self.settings.state_file).unlink(missing_ok=True)

    def settle(self) -> None:
        """Wait until PULL_SETTLE_S has passed since the last seed pull request was opened."""
        if self._last_pull_write is None:
            return
        left = PULL_SETTLE_S - (self.clock() - self._last_pull_write)
        if left > 0:
            log(f"waiting {left:.0f}s so the seed pull requests predate the write safeguard's window")
            self.sleep(left)

    def teardown(self) -> None:
        self.forget()
        self.require_inputs()
        failures: list[str] = []
        branch = self.default_branch()
        for path in ALL_LESSON_PATHS:
            try:
                existing = self.remote_file(path, branch)
                if existing is None:
                    continue
                if not is_ours(existing[0]):
                    log(f"{path} is not this stack's; it stays")
                    continue
                self.delete_file(path, existing[1], branch)
            except RuntimeError as exc:
                failures.append(str(exc))
        try:
            self.remove_gate_file(branch)
        except RuntimeError as exc:
            failures.append(str(exc))
        failures.extend(self.teardown_project())
        try:
            for seed_branch in self.seed_branches():
                try:
                    self.delete_branch(seed_branch)
                except RuntimeError as exc:
                    failures.append(str(exc))
        except RuntimeError as exc:
            failures.append(str(exc))
        if failures:
            raise RuntimeError("; ".join(failures))


    def teardown_project(self) -> list[str]:
        """Remove this stack's plan and lessons from the project repository; its failures."""
        if self.project is None:
            return []
        failures: list[str] = []
        try:
            branch = self.default_branch(self.project)
        except RuntimeError as exc:
            return [str(exc)]
        for path in PROJECT_PATHS:
            try:
                existing = self.remote_file(path, branch, self.project)
                if existing is None:
                    continue
                if not is_ours(existing[0]):
                    log(f"{path} in {self.project.repo} is not this stack's; it stays")
                    continue
                self.delete_file(path, existing[1], branch, self.project)
            except RuntimeError as exc:
                failures.append(str(exc))
        return failures


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in ("plant", "teardown"):
        print(USAGE, file=sys.stderr)
        return 2
    settings = Settings.from_env()
    project_http = github_http(settings.project_github_token) if settings.project_token_file else None
    stack = Stack(settings, github_http(settings.github_token), project_http)
    if argv[1] == "plant":
        stack.plant()
    else:
        stack.teardown()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
