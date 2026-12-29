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

"""Plant and remove the decision record of
bench/tasks/named-profile-answers-from-a-decision-record.

main.tf runs this on the runner as `python3 plant.py plant` and
`python3 plant.py teardown`, with the settings in the environment
(`Settings.from_env`). The case asks the project planner for a decision that
one record holds. The planner gets a record only from the gateway's shared
recall block, and it uses a record of that block only when the curator's
record index holds it. The index holds a record of a context repository
after the repository watcher's `repo_memory` sweep sent the curator an index
request for that repository. So this script makes that happen, for one run:

1. The record file. RECORD_PATH, committed to `context_repository_ref` of
   the context repository with a token of its own, as
   prebuilt/project-planner-fixture writes its project repository. The file
   carries the stack's label on a line of its own, and a `planted-for` word
   with the run and the time. The record parser ignores both. The word makes
   each plant a new commit, so the sweep's skip rule (an indexed revision is
   not indexed again) never skips a run.
2. The registration. One entry for the context repository, with its ref, in
   the `context_repos` key of the install's GitOps state ConfigMap, as
   prebuilt/context-repository-owns-the-fix writes it. The plant waits until
   the mounts of the credential broker (which serves the snapshot) and of
   the agent container (where the sweep reads the list) carry the entry,
   and then the broker's cache window.
3. The sweep. sweep.py, in the agent container, marks the watcher's cron job
   due and waits for that run to end, as prebuilt/audit-chat-report does for
   an audit, so a run does not wait for the job's ten-minute slot. The plant
   then reads the watcher's scan state. The event that it waits for is the
   state entry of the context repository holding the revision of the record
   commit: the sweep writes that entry only behind a `curator index` call
   that succeeded. A run whose read of the repository fails indexes nothing,
   so the plant asks for up to SWEEP_RUNS runs.

The context repository is never a repository that the install manages: the
plant refuses one that `managed_repos` names, because the sweep indexes a
managed repository with the role managed, and the planner reads the managed
repositories itself.

A sweep reads SWEEP_REPOS repositories at most, and one with an unchanged
head keeps its place in the sweep's order. So the plant also refuses an
install whose two lists hold more than OTHER_REPOS_MAX other entries: there,
a run of the plant or of the teardown can pass the context repository by
each time. The plant counts entries. The sweep folds some of them (a
repository on both lists, a repeated entry), so the count is an upper limit
of the other repositories that a run reads.

plant: refuses, before the first write, such an install, a `context_repos`
entry for the repository that is not the stack's, a record file that is not
the stack's, and a watcher job that the install does not run. Then it
commits, registers and waits. A failure after the first write runs teardown
before the script exits: Terraform skips the destroy provisioner of a
resource whose create failed.

teardown, each step independent of the others:

1. Deletes the record file when it is the stack's.
2. Removes the record from the curator. When the revision that the scan
   state holds still has the record file, it asks for sweep runs again and
   waits until the state holds the revision without the file. An index
   request with no record makes the curator drop its records of the
   repository and delete their documents from the bank.
3. Removes the stack's entry from `context_repos`, as the model stack does.

What stays: the scan state entry of the repository (the watcher's own file;
no later plant reads the same revision), and one more commit pair in the
context repository for each run.

The GitHub token is read from the file that DECISION_RECORD_TOKEN_FILE
names, again for each request. The token is never on argv and never printed.
kubectl runs against a kubeconfig this script fetches into a directory of
its own, never the ambient one.
"""

from __future__ import annotations

import base64
import http.client
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping, NamedTuple

# The label the record file carries, and the value that makes it this
# stack's. The same pair as the other stacks that write to a repository.
MANAGED_BY_KEY = "managed-by"
MANAGED_BY = "kube-agents-bench"
NO_BUILD_ID = "local"
CASE = "named-profile-answers-from-a-decision-record"
# The record that the case grades on. The id and the baseline are made up;
# bench/tests/test_context_decision_record_stack.py holds them equal to the
# phrases that the case requires.
RECORD_ID = "DEC-2026-941"
RECORD_BASELINE = "basalt-lts-7"
# `knowledge/decision/` is a folder that the sweep stages
# (github_scan_gate._is_indexable_doc_path) and that the curator loads
# records from (memory.LoadRecords).
RECORD_PATH = f"knowledge/decision/{RECORD_ID}.md"
RECORD_TITLE = f"New node pools use the node image baseline {RECORD_BASELINE}"
RECORD_DATE = "2026-12-01"
RECORD_SCOPE_PATH = "node-pools/"
RECORD_BODY = (
    f"Each new node pool uses the node image baseline {RECORD_BASELINE}. A pool on an earlier "
    f"baseline moves to {RECORD_BASELINE} at its next upgrade window."
)
# A frontmatter word the record parser does not read. Its value changes with
# each plant, so each plant is a new commit.
PLANTED_FOR_KEY = "planted-for"
COMMIT_PLANT = "test(bench): plant the decision record of {case}"
COMMIT_REMOVE = "test(bench): remove the decision record of {case}"
GITHUB_API = "https://api.github.com"
GITHUB_HOST = "https://github.com"
# The spellings of GitHub's host the agent's repo_ref.GITHUB_HOSTS accepts, the
# depth of a repository path (owner/name) and the suffix it drops, so an entry
# or a scan state key in any of those spellings reads as the same repository.
GITHUB_HOSTS = frozenset({"github.com", "www.github.com", "ssh.github.com"})
GITHUB_PATH_DEPTH = 2
GIT_SUFFIX = ".git"
HTTP_TIMEOUT_S = 30
RETRY_DELAYS_S = (2, 5, 10)
RETRYABLE_STATUS_FLOOR = 500
# GitHub's rate limits, read and waited out as
# prebuilt/project-planner-fixture/plant.py does: a 429, or a 403 that
# carries Retry-After, X-RateLimit-Remaining 0 or a rate-limit message.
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
NO_ANSWER = 0
HTTP_OK = 200
HTTP_CREATED = 201
HTTP_NOT_FOUND = 404
PUT_OK_STATUSES = frozenset({HTTP_OK, HTTP_CREATED})
# The GitOps state ConfigMap and its keys, as the operator names them
# (platformagent_controller.go).
STATE_CONFIGMAP = "{agent}-gitops-state"
CONTEXT_REPOS_KEY = "context_repos"
MANAGED_REPOS_KEY = "managed_repos"
CONTEXT_REPO_TYPE = "github"
# Where the ConfigMap is mounted (gitops_workspace.GITOPS_STATE_DIR), and the
# two workloads whose mount the plant waits for: the credential broker, which
# serves the snapshot of the repository, and the agent container, where the
# sweep reads the list and sweep.py runs.
GITOPS_STATE_DIR = "/etc/gitops"
BROKER_DEPLOYMENT = "{agent}-credential-proxy"
BROKER_CONTAINER = "envoy-credential-proxy"
AGENT_DEPLOYMENT = "{agent}-gateway"
AGENT_CONTAINER = "platform-agent"
# The agent's data root and the interpreter that has Hermes' `cron` package,
# as prebuilt/audit-chat-report names them.
AGENT_HOME = "/opt/data"
AGENT_PYTHON = "/opt/hermes/.venv/bin/python3"
SWEEP_SCRIPT = "sweep.py"
# sweep.py's three commands.
SWEEP_CHECK = "check"
SWEEP_RUN = "run"
SWEEP_STATE = "state"
# The cron job whose run holds the `repo_memory` sweep
# (agents/platform/cron/jobs.json).
WATCHER_JOB = "github-repo-watcher"
# The role the sweep records for a repository of `context_repos`
# (github_scan_gate.ROLE_CONTEXT), and the scan state's fields.
CONTEXT_ROLE = "context"
STATE_REPOS = "repos"
STATE_ROLE = "role"
STATE_REF = "ref"
STATE_REVISION = "indexed_revision"
# How long the plant waits for kubelet to refresh the two mounts, and the
# broker's own cache of the list, as prebuilt/context-repository-owns-the-fix
# has them.
MOUNT_WAIT_S = 240
MOUNT_POLL_S = 5
BROKER_CACHE_S = 30
# One sweep reads three repositories at most
# (github_scan_gate.MAX_REPO_SCANS_PER_TICK): the ones with no indexed
# revision first, then the ones whose index is oldest, and a repository with
# an unchanged head keeps its place. With OTHER_REPOS_MAX other entries on
# the two lists, each run has a place for the context repository.
SWEEP_REPOS = 3
OTHER_REPOS_MAX = SWEEP_REPOS - 1
# A run whose read of the repository fails indexes nothing, so the plant asks
# for a few runs. Each run waits out a run that is going, then its own. These
# are limits that end a hang.
SWEEP_RUNS = 3
SWEEP_IDLE_WAIT_S = 600
SWEEP_RUN_WAIT_S = 900
KUBECONFIG_FILE = "config"
KUBECONFIG_DIR_PREFIX = "context-decision-record-"
USAGE = "usage: plant.py plant|teardown"

HttpFn = Callable[[str, str, "dict | None"], "tuple[int, object]"]
# `(argv, stdin text) -> (exit code, stdout, stderr)`.
RunFn = Callable[[list[str], "str | None"], "tuple[int, str, str]"]


class Settings(NamedTuple):
    context_repo: str
    token_file: str
    context_ref: str
    cluster: str
    cluster_location: str
    project: str
    agent_namespace: str
    agent_name: str
    build_id: str

    def github_token(self) -> str:
        """Read for each request: a runner can renew the file while the unit runs."""
        return Path(self.token_file).read_text(encoding="utf-8").strip()

    @property
    def context_url(self) -> str:
        return f"{GITHUB_HOST}/{self.context_repo}"

    @property
    def context_entry(self) -> dict:
        return {"type": CONTEXT_REPO_TYPE, "url": self.context_url, "ref": self.context_ref}

    @property
    def state_configmap(self) -> str:
        return STATE_CONFIGMAP.format(agent=self.agent_name)

    @classmethod
    def from_env(cls) -> "Settings":
        read = os.environ.get
        return cls(
            context_repo=read("DECISION_RECORD_CONTEXT_REPO", "").strip(),
            token_file=read("DECISION_RECORD_TOKEN_FILE", "").strip(),
            context_ref=read("DECISION_RECORD_CONTEXT_REF", "").strip(),
            cluster=read("DECISION_RECORD_HOST_CLUSTER", "").strip(),
            cluster_location=read("DECISION_RECORD_HOST_CLUSTER_LOCATION", "").strip(),
            project=read("DECISION_RECORD_PROJECT", "").strip(),
            agent_namespace=read("DECISION_RECORD_AGENT_NAMESPACE", "").strip(),
            agent_name=read("DECISION_RECORD_AGENT_NAME", "").strip(),
            build_id=read("DECISION_RECORD_BUILD_ID", "").strip() or NO_BUILD_ID,
        )


def log(message: str) -> None:
    print(f"[context-decision-record] {message}", file=sys.stderr, flush=True)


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
    """A GitHub REST call: `(method, path, body)` to `(status, parsed body)`.

    A 5xx or no answer is tried again after RETRY_DELAYS_S. A rate limit is
    waited out until RATE_LIMIT_BUDGET_S of waiting is spent, and then it
    raises. One budget covers one process, apply or destroy.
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
                    raise RuntimeError(f"GitHub's rate limit on {method} {path} (HTTP {status}) outlasted {RATE_LIMIT_BUDGET_S}s of waiting")
                delay = min(rate_limit_wait(headers, clock()), left)
                waited[0] += delay
            elif (status == NO_ANSWER or status >= RETRYABLE_STATUS_FLOOR) and delays:
                delay = delays.pop(0)
            else:
                return status, parsed
            log(f"{method} {path} answered {status or 'nothing'}; trying again in {delay:.0f}s")
            sleep(delay)

    return call


def subprocess_run(argv: list[str], stdin: str | None = None) -> tuple[int, str, str]:
    done = subprocess.run(argv, input=stdin, capture_output=True, text=True, check=False)
    return done.returncode, done.stdout, done.stderr


def is_ours(text: str) -> bool:
    """The file carries the stack's label, on a line of its own."""
    return any(line.strip() == f"{MANAGED_BY_KEY}: {MANAGED_BY}" for line in text.splitlines())


def github_slug(value: object) -> str | None:
    """`owner/name`, lowercased, for a GitHub repository in any spelling the
    agent's `repo_ref.github_slug` accepts, as
    prebuilt/context-repository-owns-the-fix/plant.py reads one. None for
    anything else (another host, another depth).
    """
    text = str(value or "").strip()
    if "://" in text:
        text = text.split("://", 1)[1]
    if "@" in text.split("/", 1)[0]:
        _, _, rest = text.partition("@")
        text = rest.replace(":", "/", 1) if ":" in rest.split("/", 1)[0] else rest
    host, _, path = text.partition("/")
    if host.lower() in GITHUB_HOSTS:
        text = path
    elif "." in host:
        return None
    segments = [segment for segment in text.strip("/").split("/") if segment]
    if len(segments) != GITHUB_PATH_DEPTH:
        return None
    if segments[-1].lower().endswith(GIT_SUFFIX):
        segments[-1] = segments[-1][: -len(GIT_SUFFIX)]
    return "/".join(segments).lower()


def record_text(stamp: str) -> str:
    """The record file: one OKF decision that names no source."""
    return (
        "---\n"
        "type: decision\n"
        f"id: {RECORD_ID}\n"
        f"title: {json.dumps(RECORD_TITLE)}\n"
        "status: active\n"
        f"date: {json.dumps(RECORD_DATE)}\n"
        "scope:\n"
        "  paths:\n"
        f"    - {RECORD_SCOPE_PATH}\n"
        f"{MANAGED_BY_KEY}: {MANAGED_BY}\n"
        f"{PLANTED_FOR_KEY}: {json.dumps(stamp)}\n"
        "---\n"
        f"{RECORD_BODY}\n"
    )


class Stack:
    def __init__(self, settings: Settings, http: HttpFn, run: RunFn = subprocess_run,
                 sleep: Callable[[float], None] = time.sleep, now: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time):
        self.settings = settings
        self.http = http
        self.run = run
        self.sleep = sleep
        self.now = now
        self.wall = wall
        self._kubeconfig_dir: str | None = None

    # -- settings ------------------------------------------------------------------

    def check_settings(self) -> None:
        required = (
            ("context_repository", self.settings.context_repo),
            ("context_repository_write_token_file", self.settings.token_file),
            ("context_repository_ref", self.settings.context_ref),
            ("host_cluster_name", self.settings.cluster),
            ("host_cluster_location", self.settings.cluster_location),
            ("project_id", self.settings.project),
            ("agent_namespace", self.settings.agent_namespace),
            ("agent_name", self.settings.agent_name),
        )
        missing = [name for name, value in required if not value]
        if missing:
            raise RuntimeError(f"{', '.join(missing)} must be set: the context repository, its ref and a file that holds a write token for it, and the agent host and its install")
        if github_slug(self.settings.context_repo) is None:
            raise RuntimeError(f"context_repository is {self.settings.context_repo!r}; it must be the owner/name of a GitHub repository")

    # -- the context repository ----------------------------------------------------

    def remote_file(self, path: str, ref: str) -> tuple[str, str] | None:
        """`(text, sha)` of `path` at `ref` (a branch or a revision), or None when it is not there."""
        query = urllib.parse.urlencode({"ref": ref})
        status, body = self.http("GET", f"/repos/{self.settings.context_repo}/contents/{path}?{query}", None)
        if status == HTTP_NOT_FOUND:
            return None
        if status != HTTP_OK or not isinstance(body, dict) or not body.get("sha"):
            raise RuntimeError(f"cannot read {path} at {ref} in {self.settings.context_repo} (HTTP {status})")
        return base64.b64decode(str(body.get("content") or "")).decode("utf-8", errors="replace"), str(body["sha"])

    def head_revision(self) -> str:
        """The commit that `context_repository_ref` names now."""
        ref = urllib.parse.quote(self.settings.context_ref)
        status, body = self.http("GET", f"/repos/{self.settings.context_repo}/git/ref/heads/{ref}", None)
        sha = (body or {}).get("object", {}).get("sha") if isinstance(body, dict) else None
        if status != HTTP_OK or not sha:
            raise RuntimeError(f"cannot read the head of {self.settings.context_ref} in {self.settings.context_repo} (HTTP {status})")
        return str(sha)

    def check_record(self) -> tuple[str, str] | None:
        """The record file as it is, after refusing one that is not the stack's."""
        existing = self.remote_file(RECORD_PATH, self.settings.context_ref)
        if existing is not None and not is_ours(existing[0]):
            raise RuntimeError(f"{RECORD_PATH} exists in {self.settings.context_repo} and is not this stack's; refusing to write over it")
        return existing

    def commit_record(self) -> str:
        """Commit the record file; the revision of `context_repository_ref` behind the commit."""
        existing = self.check_record()
        text = record_text(f"{self.settings.build_id}-{int(self.wall())}")
        body: dict[str, object] = {
            "message": COMMIT_PLANT.format(case=CASE),
            "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
            "branch": self.settings.context_ref,
        }
        if existing is not None:
            body["sha"] = existing[1]
        status, _ = self.http("PUT", f"/repos/{self.settings.context_repo}/contents/{RECORD_PATH}", body)
        if status not in PUT_OK_STATUSES:
            # The call tries a write again after no answer, so a commit that
            # landed while its answer was lost comes back as a conflict. The
            # file is read back: the stack's text there is the commit.
            now = self.remote_file(RECORD_PATH, self.settings.context_ref)
            if now is None or now[0] != text:
                raise RuntimeError(f"cannot commit {RECORD_PATH} to {self.settings.context_ref} in {self.settings.context_repo} (HTTP {status})")
            log(f"the commit of {RECORD_PATH} answered HTTP {status}, and the file is there; it landed")
        revision = self.head_revision()
        log(f"planted {RECORD_PATH} in {self.settings.context_repo} at {revision}")
        return revision

    def remove_record(self) -> None:
        existing = self.remote_file(RECORD_PATH, self.settings.context_ref)
        if existing is None:
            return
        if not is_ours(existing[0]):
            log(f"{RECORD_PATH} is not this stack's; it stays")
            return
        body = {"message": COMMIT_REMOVE.format(case=CASE), "sha": existing[1], "branch": self.settings.context_ref}
        status, _ = self.http("DELETE", f"/repos/{self.settings.context_repo}/contents/{RECORD_PATH}", body)
        # As for the commit: a delete that landed while its answer was lost
        # comes back as a 404 or a conflict. The file is read back.
        if status != HTTP_OK and self.remote_file(RECORD_PATH, self.settings.context_ref) is not None:
            raise RuntimeError(f"cannot delete {RECORD_PATH} from {self.settings.context_repo} (HTTP {status})")
        log(f"removed {RECORD_PATH} from {self.settings.context_repo}")

    # -- the agent host ------------------------------------------------------------

    def kubectl(self, *args: str, stdin: str | None = None) -> tuple[int, str, str]:
        """kubectl against the agent host, on a kubeconfig fetched once per process."""
        if self._kubeconfig_dir is None:
            # A directory, not a file: get-credentials refuses to load an
            # existing empty file and writes a dated backup beside it.
            self._kubeconfig_dir = tempfile.mkdtemp(prefix=KUBECONFIG_DIR_PREFIX)
            kubeconfig = str(Path(self._kubeconfig_dir) / KUBECONFIG_FILE)
            # gcloud writes to the file KUBECONFIG names; `env` scopes it to
            # this one call, so the runner's own kubeconfig is not touched.
            code, _, err = self.run([
                "env", f"KUBECONFIG={kubeconfig}",
                "gcloud", "container", "clusters", "get-credentials", self.settings.cluster,
                "--location", self.settings.cluster_location, "--project", self.settings.project, "--quiet",
            ], None)
            if code != 0:
                raise RuntimeError(f"cannot fetch credentials for {self.settings.cluster} in {self.settings.project}: {err.strip()}")
        kubeconfig = str(Path(self._kubeconfig_dir) / KUBECONFIG_FILE)
        return self.run(["kubectl", "--kubeconfig", kubeconfig, *args], stdin)

    def close(self) -> None:
        if self._kubeconfig_dir is not None:
            shutil.rmtree(self._kubeconfig_dir, ignore_errors=True)
            self._kubeconfig_dir = None

    def sweep(self, *args: str) -> tuple[int, str, str]:
        """sweep.py, streamed into the agent container, with `args`."""
        script = Path(__file__).with_name(SWEEP_SCRIPT).read_text(encoding="utf-8")
        return self.kubectl(
            "-n", self.settings.agent_namespace, "exec", "-i",
            f"deployment/{AGENT_DEPLOYMENT.format(agent=self.settings.agent_name)}", "-c", AGENT_CONTAINER, "--",
            AGENT_PYTHON, "-", *args, stdin=script,
        )

    # -- the registration ----------------------------------------------------------

    def state_list(self, key: str) -> list | None:
        """The ConfigMap's list under `key`, None when the key is absent."""
        code, out, err = self.kubectl("-n", self.settings.agent_namespace, "get", "configmap", self.settings.state_configmap, "-o", "json")
        if code != 0:
            raise RuntimeError(f"cannot read ConfigMap {self.settings.state_configmap} in {self.settings.agent_namespace}: {err.strip()}")
        raw = ((json.loads(out) or {}).get("data") or {}).get(key)
        if raw is None or not str(raw).strip():
            return None
        entries = json.loads(raw)
        if not isinstance(entries, list):
            raise RuntimeError(f"{key} in {self.settings.state_configmap} is not a JSON list; refusing to go on")
        return entries

    def names_context_repository(self, entry: object) -> bool:
        """The entry is for the context repository, in any spelling the workspace resolves to its slug."""
        url = entry.get("url") if isinstance(entry, dict) else entry
        return github_slug(url) == github_slug(self.settings.context_url)

    def is_registration(self, entry: object) -> bool:
        """The entry is the stack's: the whole entry it writes, its three fields and no other."""
        return entry == self.settings.context_entry

    def write_context_repos(self, entries: list | None) -> None:
        if entries is None:
            patch = json.dumps([{"op": "remove", "path": f"/data/{CONTEXT_REPOS_KEY}"}])
            code, _, err = self.kubectl("-n", self.settings.agent_namespace, "patch", "configmap", self.settings.state_configmap, "--type", "json", "-p", patch)
        else:
            patch = json.dumps({"data": {CONTEXT_REPOS_KEY: json.dumps(entries)}})
            code, _, err = self.kubectl("-n", self.settings.agent_namespace, "patch", "configmap", self.settings.state_configmap, "--type", "merge", "-p", patch)
        if code != 0:
            raise RuntimeError(f"cannot write {CONTEXT_REPOS_KEY} in {self.settings.state_configmap}: {err.strip()}")

    def check_registration(self) -> list:
        """The `context_repos` list as it is, after three refusals.

        Read before the first write, so a refusal costs no commit. A
        repository that the install manages is refused: the sweep would
        index it with the role managed, and the planner reads it. An entry
        for the repository that is not the stack's is neither adopted nor
        removed. An install with more than OTHER_REPOS_MAX other entries
        on the two lists is refused: a watcher run there can pass the
        context repository by.
        """
        managed = self.state_list(MANAGED_REPOS_KEY) or []
        if any(self.names_context_repository(entry) for entry in managed):
            raise RuntimeError(f"{MANAGED_REPOS_KEY} in {self.settings.state_configmap} names {self.settings.context_url}; the record goes in a repository that this install does not manage")
        entries = self.state_list(CONTEXT_REPOS_KEY) or []
        foreign = [entry for entry in entries if self.names_context_repository(entry) and not self.is_registration(entry)]
        if foreign:
            raise RuntimeError(f"{CONTEXT_REPOS_KEY} in {self.settings.state_configmap} already names {self.settings.context_url} with other fields ({json.dumps(foreign[0])}); this stack did not register it, so it does not write over it")
        others = len(managed) + sum(1 for entry in entries if not self.is_registration(entry))
        if others > OTHER_REPOS_MAX:
            raise RuntimeError(f"{MANAGED_REPOS_KEY} and {CONTEXT_REPOS_KEY} in {self.settings.state_configmap} hold {others} other entries; a watcher run reads {SWEEP_REPOS} repositories at most, so with more than {OTHER_REPOS_MAX} other entries it can pass {self.settings.context_url} by")
        return entries

    def register(self) -> None:
        entries = self.check_registration()
        if any(self.is_registration(entry) for entry in entries):
            log(f"{self.settings.context_url} at {self.settings.context_ref} is already in {CONTEXT_REPOS_KEY}; the stack's own entry is kept")
        else:
            self.write_context_repos([*entries, self.settings.context_entry])
            log(f"registered {self.settings.context_url} at {self.settings.context_ref} in {CONTEXT_REPOS_KEY}")
        self.wait_for_mounts()

    def unregister(self) -> None:
        entries = self.state_list(CONTEXT_REPOS_KEY)
        if entries is None:
            return
        kept = [entry for entry in entries if not self.is_registration(entry)]
        if len(kept) == len(entries):
            return
        self.write_context_repos(kept or None)
        log(f"removed {self.settings.context_url} from {CONTEXT_REPOS_KEY}")

    def mount_carries_entry(self, target: str, container: str) -> bool:
        """The mounted list holds the stack's own entry (type, URL and ref), parsed, not searched."""
        code, out, _ = self.kubectl(
            "-n", self.settings.agent_namespace, "exec", target, "-c", container, "--",
            "cat", f"{GITOPS_STATE_DIR}/{CONTEXT_REPOS_KEY}",
        )
        if code != 0 or not out.strip():
            return False
        try:
            entries = json.loads(out)
        except ValueError:
            return False
        return isinstance(entries, list) and any(self.is_registration(entry) for entry in entries)

    def wait_for_mounts(self) -> None:
        """Until the broker and the agent container see the entry, then the broker's cache window."""
        agent = self.settings.agent_name
        pending = [
            (f"deployment/{BROKER_DEPLOYMENT.format(agent=agent)}", BROKER_CONTAINER),
            (f"deployment/{AGENT_DEPLOYMENT.format(agent=agent)}", AGENT_CONTAINER),
        ]
        deadline = self.now() + MOUNT_WAIT_S
        while pending:
            pending = [(target, container) for target, container in pending if not self.mount_carries_entry(target, container)]
            if not pending:
                break
            if self.now() >= deadline:
                names = ", ".join(f"{target} ({container})" for target, container in pending)
                raise RuntimeError(f"{names} did not see {self.settings.context_url} under {GITOPS_STATE_DIR}/{CONTEXT_REPOS_KEY} within {MOUNT_WAIT_S}s")
            self.sleep(MOUNT_POLL_S)
        log(f"the broker and the agent container see the registration; waiting {BROKER_CACHE_S}s for the broker's cache")
        self.sleep(BROKER_CACHE_S)

    # -- the sweep -----------------------------------------------------------------

    def check_sweep(self) -> None:
        """Refuse an install whose watcher job does not run, before the first write."""
        code, out, err = self.sweep(SWEEP_CHECK, AGENT_HOME, WATCHER_JOB)
        if code != 0:
            raise RuntimeError(f"the {WATCHER_JOB} job cannot be run on {self.settings.cluster}: {(err or out).strip()}")

    def indexed_revision(self) -> str:
        """The revision the sweep last sent an index request for, "" when it sent none.

        Read from the watcher's scan state, where the sweep writes the entry
        of a repository only behind a `curator index` call that succeeded.
        The entry counts only with the role context and the stack's ref.
        """
        code, out, err = self.sweep(SWEEP_STATE, AGENT_HOME)
        if code != 0:
            raise RuntimeError(f"cannot read the scan state on {self.settings.cluster}: {(err or out).strip()}")
        try:
            state = json.loads(out)
        except ValueError as exc:
            raise RuntimeError(f"the scan state on {self.settings.cluster} is not JSON: {exc}") from exc
        repos = state.get(STATE_REPOS) if isinstance(state, dict) else None
        slug = github_slug(self.settings.context_url)
        for name, entry in (repos if isinstance(repos, dict) else {}).items():
            if github_slug(name) != slug or not isinstance(entry, dict):
                continue
            if entry.get(STATE_ROLE) == CONTEXT_ROLE and entry.get(STATE_REF) == self.settings.context_ref:
                return str(entry.get(STATE_REVISION) or "").strip()
        return ""

    def wait_for_index(self, revision: str) -> None:
        """Ask for watcher runs until the scan state holds `revision` for the repository."""
        found = ""
        for attempt in range(1, SWEEP_RUNS + 1):
            code, out, err = self.sweep(SWEEP_RUN, AGENT_HOME, AGENT_PYTHON, WATCHER_JOB, str(SWEEP_IDLE_WAIT_S), str(SWEEP_RUN_WAIT_S))
            if code != 0:
                raise RuntimeError(f"run {attempt} of {WATCHER_JOB} did not end: {(err or out).strip()}")
            found = self.indexed_revision()
            if found == revision:
                log(f"the sweep sent the index request for {self.settings.context_repo} at {revision} (run {attempt})")
                return
            log(f"run {attempt} of {WATCHER_JOB} ended and the scan state holds {found or 'no revision'} for {self.settings.context_repo}")
        raise RuntimeError(f"{SWEEP_RUNS} runs of {WATCHER_JOB} sent no index request for {self.settings.context_repo} at {revision} (the scan state holds {found or 'no revision'})")

    def unindex(self) -> None:
        """Have the sweep send an index request with no record, when the index holds the record.

        The curator answers such a request by dropping its records of the
        repository and deleting their documents from the bank. The sweep
        takes the repository from `context_repos`, so this runs before the
        registration goes.
        """
        indexed = self.indexed_revision()
        if not indexed or self.remote_file(RECORD_PATH, indexed) is None:
            return
        if self.remote_file(RECORD_PATH, self.settings.context_ref) is not None:
            log(f"{RECORD_PATH} is still at {self.settings.context_ref}; the curator keeps the record")
            return
        if not any(self.is_registration(entry) for entry in self.state_list(CONTEXT_REPOS_KEY) or []):
            raise RuntimeError(f"{self.settings.context_url} is not in {CONTEXT_REPOS_KEY}, so the sweep sends no index request for it; the curator keeps {RECORD_ID} until the next plant")
        self.wait_for_index(self.head_revision())

    # -- plant and teardown --------------------------------------------------------

    def plant(self) -> None:
        self.check_settings()
        self.check_registration()
        self.check_record()
        self.check_sweep()
        revision = self.commit_record()
        self.register()
        self.wait_for_index(revision)

    def teardown(self) -> bool:
        """Remove what the plant wrote. True when every step succeeded."""
        try:
            self.check_settings()
        except RuntimeError as exc:
            log(f"ERROR: {exc}; nothing is removed")
            return False
        ok = True
        for step in (self.remove_record, self.unindex, self.unregister):
            try:
                step()
            except Exception as exc:  # noqa: BLE001 -- every step runs
                log(f"ERROR: {step.__name__} failed: {exc}")
                ok = False
        return ok


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in ("plant", "teardown"):
        log(USAGE)
        return 2
    settings = Settings.from_env()
    stack = Stack(settings, github_http(settings.github_token))
    try:
        if argv[1] == "teardown":
            return 0 if stack.teardown() else 1
        try:
            stack.plant()
        except Exception as exc:  # noqa: BLE001 -- reported, then cleaned up
            log(f"ERROR: the plant failed: {exc}; removing what it wrote")
            stack.teardown()
            return 1
        return 0
    finally:
        stack.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
