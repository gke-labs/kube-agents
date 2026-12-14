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

"""Plant the project planner's prior work in the eval GitOps repository.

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

Every file carries ``managed-by: kube-agents-bench`` on a line of its own, so
teardown and the pool reset (hack/ci_reset_agent_pulls.py,
PLANTED_STACK_FILES) remove only what this stack wrote.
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

    def github_token(self) -> str:
        return Path(self.token_file).read_text(encoding="utf-8").strip()

    @classmethod
    def from_env(cls) -> "Settings":
        read = os.environ.get
        return cls(
            gitops_repo=read("PLANNER_EVAL_GITOPS_REPO", "").strip(),
            token_file=read("PLANNER_EVAL_GITOPS_TOKEN_FILE", "").strip(),
            cluster=read("PLANNER_EVAL_HOST_CLUSTER", "").strip(),
            build_id=read("PLANNER_EVAL_BUILD_ID", "").strip() or NO_BUILD_ID,
            state_file=read("PLANNER_EVAL_STATE_FILE", "").strip(),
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


class Stack:
    def __init__(
        self,
        settings: Settings,
        http: HttpFn,
        today: Callable[[], datetime.date] = datetime.date.today,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.http = http
        self.today = today
        self.sleep = sleep
        self.clock = clock
        self._branch: str | None = None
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

    def default_branch(self) -> str:
        if self._branch is None:
            status, body = self.http("GET", f"/repos/{self.repo}", None)
            if status != HTTP_OK or not isinstance(body, dict) or not body.get("default_branch"):
                raise RuntimeError(f"cannot read {self.repo} (HTTP {status})")
            self._branch = str(body["default_branch"])
        return self._branch

    def head_sha(self, branch: str) -> str:
        status, body = self.http("GET", f"/repos/{self.repo}/git/ref/heads/{urllib.parse.quote(branch)}", None)
        sha = (body or {}).get("object", {}).get("sha") if isinstance(body, dict) else None
        if status != HTTP_OK or not sha:
            raise RuntimeError(f"cannot read the head of {branch} in {self.repo} (HTTP {status})")
        return str(sha)

    def remote_file(self, path: str, branch: str) -> tuple[str, str] | None:
        query = urllib.parse.urlencode({"ref": branch})
        status, body = self.http("GET", f"/repos/{self.repo}/contents/{path}?{query}", None)
        if status == HTTP_NOT_FOUND:
            return None
        if status != HTTP_OK or not isinstance(body, dict) or not body.get("sha"):
            raise RuntimeError(f"cannot read {path} on {branch} in {self.repo} (HTTP {status})")
        text = base64.b64decode(str(body.get("content") or "")).decode("utf-8", errors="replace")
        return text, str(body["sha"])

    def put_file(self, path: str, text: str, branch: str, sha: str | None) -> None:
        body: dict[str, object] = {
            "message": COMMIT_PLANT.format(path=path),
            "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
            "branch": branch,
        }
        if sha:
            body["sha"] = sha
        status, _ = self.http("PUT", f"/repos/{self.repo}/contents/{path}", body)
        if status not in PUT_OK_STATUSES:
            readback = self.remote_file(path, branch)
            if readback is None or readback[0] != text:
                raise RuntimeError(f"cannot commit {path} to {branch} in {self.repo} (HTTP {status})")
            log(f"the commit of {path} answered HTTP {status}, and read-back matches; it landed")
        log(f"planted {path} on {branch}")

    def delete_file(self, path: str, sha: str, branch: str) -> None:
        body = {"message": COMMIT_REMOVE.format(path=path), "sha": sha, "branch": branch}
        status, _ = self.http("DELETE", f"/repos/{self.repo}/contents/{path}", body)
        if status != HTTP_OK and self.remote_file(path, branch) is not None:
            raise RuntimeError(f"cannot delete {path} from {self.repo} (HTTP {status})")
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

    def preflight(self) -> dict[str, str | None]:
        """Each lesson path's current sha, refusing one this stack didn't write."""
        branch = self.default_branch()
        shas: dict[str, str | None] = {}
        for path in ALL_LESSON_PATHS:
            existing = self.remote_file(path, branch)
            if existing is not None and not is_ours(existing[0]):
                raise RuntimeError(f"{path} exists in {self.repo} and is not this stack's")
            shas[path] = existing[1] if existing else None
        return shas

    def plant(self) -> None:
        self.require_inputs()
        shas = self.preflight()
        try:
            for branch in self.seed_branches():
                self.delete_branch(branch)
            base = self.default_branch()
            base_sha = self.head_sha(base)
            pulls = {seed.workload: self.open_seed_pull(seed, base, base_sha) for seed in SEEDS}
            for path, text in self.desired_lessons(pulls).items():
                self.put_file(path, text, base, shas.get(path))
            self.record(pulls)
        except Exception:
            try:
                self.teardown()
            except Exception as cleanup_exc:  # noqa: BLE001
                log(f"cleanup after a failed plant failed: {cleanup_exc}")
            raise
        self.settle()

    def record(self, pulls: dict[str, tuple[str, str]]) -> None:
        """Write each workload's seed pull request, ``{"pulls": {workload: {"ref", "url"}}}``, to the state file.

        The planted_pull_cited check reads it, so a case can require this
        run's prior fix and forbid the distractor's, not any pull request on
        the repository. Written whole to a sibling and renamed, so a reader
        never sees half of it.
        """
        if not self.settings.state_file:
            return
        target = Path(self.settings.state_file)
        state = {"repo": self.repo, "pulls": {w: {"ref": ref, "url": url} for w, (ref, url) in pulls.items()}}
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
            for seed_branch in self.seed_branches():
                try:
                    self.delete_branch(seed_branch)
                except RuntimeError as exc:
                    failures.append(str(exc))
        except RuntimeError as exc:
            failures.append(str(exc))
        if failures:
            raise RuntimeError("; ".join(failures))


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in ("plant", "teardown"):
        print(USAGE, file=sys.stderr)
        return 2
    settings = Settings.from_env()
    stack = Stack(settings, github_http(settings.github_token))
    if argv[1] == "plant":
        stack.plant()
    else:
        stack.teardown()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
