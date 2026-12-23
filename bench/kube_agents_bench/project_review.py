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

"""Checks for the project planner's weekly review (#8281).

The review runs as the ``project-review-canary`` built-in schedule on a
profile worker. It keeps its run-over-run state, and the digest it writes when
something changed, in the broker's report store under the install's own store
key (``planner_state.py save``): a state record ``_state/<stream>/<key>/<task>.json``,
a report record ``_report/<stream>/<key>/<task>.json`` only when it wrote a
digest, and a ring entry whose writer sidecar the broker stamped
``builtin-schedule:<stream>:<task>``, which says ``silent_ok`` when it wrote
none. The listener keeps those files on the agent PVC the gateway's agent
container mounts, so each check reads them there with one ``kubectl exec``,
for the task the ``builtin-schedule-run-now`` stack recorded in its state
file. The ``project-review-fixture`` stack records in its own state file what
it planted, and held the stream aside, so the run graded started from the
state the case chose.

``project_review_digest``
    The fired run wrote a digest that ``planner_state.py``'s own check
    accepts, apart from the plan lines ``save`` adds, naming each planted ref the case requires, and its candidates are
    what the case expects: ``sourced``, exactly one, the planted incidents and
    their merged fix by link, with the label ``repeated incident with a merged
    fix``, and no sentence of what was planted quoted; ``none``, no candidate,
    with the state's named candidates still the seeded ones.
``project_review_silent``
    The second of two fired runs over unchanged inputs wrote no digest: its
    ring entry says ``silent_ok`` and it has no report record, after a first
    run that did write one.

The digest rules are planner_state.py's, imported from the persona in this
checkout, so the grader and the skill can't drift apart. A checkout without it
grades ``error``.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shlex
import sys
from pathlib import Path
from typing import Any, Callable, Literal

from devops_bench.verification.base import VERIFIERS, VerificationStatus
from pydantic import Field

from kube_agents_bench import oobe, verifiers
from kube_agents_bench.verifiers import _OnboardingPollVerifier, read_state_file
from kube_agents_bench.worker_trajectory import FALLBACK_PYTHON, HERMES_PYTHON

STREAM = "project-review-canary"
PLANNER_STATE = (
    Path(__file__).resolve().parents[2]
    / "agents"
    / "project-planner"
    / "persona"
    / "skills"
    / "project-review"
    / "scripts"
    / "planner_state.py"
)
# The label a repeated incident with its fix is named by (planner_state.py: CANDIDATE_LABELS).
INCIDENT_LABEL = "repeated incident with a merged fix"
STORE_READ = "__PROJECT_REVIEW_READ__"
# A link in model-written text ends at whitespace or at a character that closes or
# wraps it in Markdown (`)`, `]`, `>`, a backtick, a quote), so `[url](url)`,
# `<url>` and a backticked URL each give the link alone.
LINK_RE = re.compile(r"https?://[^\s<>()\[\]`'\"]+")
GITHUB_REF_RE = re.compile(
    r"\Ahttps://github\.com/(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?:issues|pull)/(?P<number>[0-9]+)(?:[/#?]\S*)?\Z"
)
# Any page of a GitHub repository: a record file, a commit, an issue's comment.
GITHUB_REPO_RE = re.compile(r"\Ahttps://github\.com/(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(?:[/#?]\S*)?\Z")
# The fixture's state file: what it planted (bench/tf/prebuilt/project-review-fixture).
FIXTURE_STATE_DEFAULT = "/opt/data/.bench-project-review-fixture.json"

# Runs in the gateway's agent container. Finds the install's store key as the
# review's run does (audit_report.shadow_store_repo, reports_dir_for), then
# reads the task's state and report records and the ring entry whose writer
# sidecar names the task and holds the SHA-256 of the entry's bytes. Prints
# the sentinel and one JSON object.
# argv: root, stream, task, skill scripts dirs (JSON), platform scripts dirs (JSON), sentinel.
_DRIVER = r"""
import hashlib, json, os, sys
root, stream, task, skill_dirs, platform_dirs, sentinel = sys.argv[1:7]
def done(**out):
    print(sentinel + json.dumps(out))
    sys.exit(0)
skill = next((d for d in json.loads(skill_dirs) if os.path.isfile(os.path.join(d, "audit_report.py"))), None)
if skill is None:
    done(error="no fleet-audit scripts in the agent container")
sys.path[:0] = [skill] + [d for d in json.loads(platform_dirs) if os.path.isdir(d)]
os.environ.setdefault("FLEET_AUDIT_REPORTS_DIR", root)
try:
    import audit_report
    store = audit_report.reports_dir_for(stream, audit_report.shadow_store_repo(stream))
except Exception as exc:
    done(error=f"the install's store key could not be read: {exc}")
owner, name = os.path.basename(os.path.dirname(str(store))), os.path.basename(str(store))
def read(path):
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except FileNotFoundError:
        return None
def record(kind):
    data = read(os.path.join(root, kind, stream, owner, name, task + ".json"))
    return None if data is None else data.decode("utf-8", "replace")
writer = f"builtin-schedule:{stream}:{task}"
envelope = None
runs = os.path.join(root, stream, owner, name, "runs")
for entry in sorted(os.listdir(runs)) if os.path.isdir(runs) else []:
    if not entry.endswith(".writer"):
        continue
    try:
        sidecar = json.loads(read(os.path.join(runs, entry)) or b"null")
    except ValueError:
        continue
    body = read(os.path.join(runs, entry[: -len(".writer")] + ".json"))
    if isinstance(sidecar, dict) and sidecar.get("writer") == writer and body is not None and sidecar.get("sha256") == hashlib.sha256(body).hexdigest():
        envelope = body.decode("utf-8", "replace")
done(key=f"{owner}/{name}", state=record("_state"), report=record("_report"), envelope=envelope)
"""

# Where the image keeps the fleet-audit skill scripts and the platform scripts
# they import (bench/tf/prebuilt/project-review-fixture/project_review_fixture.py).
SKILL_SCRIPT_DIRS = (
    "/opt/platform-template/skills/fleet-audit/scripts",
    "/opt/data/skills/fleet-audit/scripts",
    "/opt/data/profiles/platform/skills/fleet-audit/scripts",
)
PLATFORM_SCRIPT_DIRS = ("/opt/defaults/scripts", "/opt/data/scripts")


def link_repo(link: str) -> str | None:
    """`owner/repo` for any GitHub link into a repository, trailing punctuation dropped; None for any other link."""
    match = GITHUB_REPO_RE.match(link.rstrip(").,;:"))
    return match["repo"] if match else None


def short_ref(link: str) -> str | None:
    """`owner/repo#N` for a GitHub issue or pull request link, trailing punctuation dropped; None for any other link."""
    match = GITHUB_REF_RE.match(link.rstrip(").,;:"))
    return f"{match['repo']}#{match['number']}" if match else None


def cites(text: str, link: str) -> bool:
    """Whether `text` cites the issue or pull request at `link`, by its URL or as `owner/repo#N`."""
    ref = short_ref(link)
    if ref is None:
        return link in text
    if any(short_ref(found) == ref for found in LINK_RE.findall(text)):
        return True
    return re.search(rf"(?<![\w/.-]){re.escape(ref)}(?![0-9])", text, re.IGNORECASE) is not None


def load_planner_state():
    """planner_state.py from this checkout's persona, or None when it isn't there."""
    if not PLANNER_STATE.is_file():
        return None
    spec = importlib.util.spec_from_file_location("planner_state", PLANNER_STATE)
    module = importlib.util.module_from_spec(spec)
    # No __pycache__ inside the persona, whose skills manifest lists every file the skill ships.
    write_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = write_bytecode
    return module


def read_command(task: str) -> str:
    args = [
        verifiers.REPORT_STORE_ROOT,
        STREAM,
        task,
        json.dumps(list(SKILL_SCRIPT_DIRS)),
        json.dumps(list(PLATFORM_SCRIPT_DIRS)),
        STORE_READ,
    ]
    return (
        f'PY={shlex.quote(HERMES_PYTHON)}; [ -x "$PY" ] || PY={shlex.quote(FALLBACK_PYTHON)}; '
        f'"$PY" -c {shlex.quote(_DRIVER)} ' + " ".join(shlex.quote(a) for a in args)
    )


def read_run(shell: Callable[[str, float], str], task: str, timeout: float) -> tuple[dict[str, Any] | None, str | None]:
    """The task's records as the store holds them, or None and why they couldn't be read."""
    reply = shell(read_command(task), timeout)
    marker = reply.find(STORE_READ)
    if marker < 0:
        return None, "the agent container could not be read"
    try:
        parsed = json.loads(reply[marker + len(STORE_READ):].strip().splitlines()[0])
    except (IndexError, ValueError):
        return None, "the store read's answer was not JSON"
    if not isinstance(parsed, dict):
        return None, "the store read's answer was not a JSON object"
    if parsed.get("error"):
        return None, str(parsed["error"])
    return parsed, None


def _json(text: str | None) -> Any:
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


class Run:
    """One fired run's records, parsed."""

    def __init__(self, task: str, records: dict[str, Any]):
        self.task = task
        self.state = _json(records.get("state"))
        self.report = _json(records.get("report"))
        self.envelope = _json(records.get("envelope"))

    @property
    def digest(self) -> str | None:
        return self.report.get("digest") if isinstance(self.report, dict) and isinstance(self.report.get("digest"), str) else None

    def missing(self) -> str | None:
        """What a run that saved anything must have and this one doesn't."""
        if not isinstance(self.envelope, dict):
            return f"run {self.task} published no ring entry of its own"
        if not isinstance(self.state, dict):
            return f"run {self.task} saved no state record"
        return None


def _read_task(state_file: str, timeout: float) -> tuple[str | None, str | None]:
    state = read_state_file(oobe.agent_shell, state_file, timeout)
    task = (state or {}).get("task_id")
    if not task:
        return None, f"{state_file} names no fired task"
    return str(task), None


def _fired(state_file: str, timeout: float) -> tuple[Run | None, str | None]:
    task, why = _read_task(state_file, timeout)
    if task is None:
        return None, why
    records, why = read_run(oobe.agent_shell, task, timeout)
    if records is None:
        return None, f"run {task}: {why}"
    return Run(task, records), None


@VERIFIERS.register("project_review_digest")
class ProjectReviewDigestVerifier(_OnboardingPollVerifier):
    """Checks the digest the fired review wrote, and the candidates it named.

    ``since_state_file`` is the ``builtin-schedule-run-now`` stack's state
    file, whose ``task_id`` is the run graded. ``fixture_state_file`` is the
    ``project-review-fixture`` stack's, which records each planted ref as a
    link under its name (``stalled_issue``, ``incidents``, ``fix_pull``), the
    seeded candidate keys (``seed_links``), each sentence planted in an
    issue or pull request body (``body_phrases``), the record that cites the
    stalled issue (``stalled_record``), an open issue no record names
    (``uncited_issue``) and the managed repositories (``managed_repos``).
    Passes when the run published, saved its state and a report record, and
    its digest, without the plan lines ``save`` adds after the header
    (``planner_state.run_digest``), passes ``planner_state.check_digest``, cites by link only
    pages of a managed repository, doesn't cite the
    uncited issue, quotes no planted body sentence, and has its candidates as
    ``candidates`` says. For each ref ``required_refs`` names, a ``- stalled:``
    line cites it (by URL or ``owner/repo#N``) and names its record, and the
    state holds it under ``reported``. Candidates:

    - ``sourced``: exactly one candidate line, labelled ``repeated incident
      with a merged fix``, whose links are both incidents and the fix and
      nothing else; the state names it.
    - ``none``: no candidate line, and the state's ``named`` keys are exactly
      the seeded ones.

    A run that published nothing of its own, wrote no digest, or wrote one
    that breaks any of these fails. A state file or store that can't be read,
    or a checkout without planner_state.py, is ``status="error"``.
    """

    type: Literal["project_review_digest"]
    since_state_file: str = Field(min_length=1)
    fixture_state_file: str = FIXTURE_STATE_DEFAULT
    required_refs: list[Literal["stalled_issue"]] = Field(default_factory=list)
    candidates: Literal["sourced", "none"]

    def _check(self, read_timeout: float) -> tuple[VerificationStatus, str, dict[str, Any] | None]:
        ps = load_planner_state()
        if ps is None:
            return "error", f"{PLANNER_STATE} is not in this checkout", None
        fixture = read_state_file(oobe.agent_shell, self.fixture_state_file, read_timeout)
        if not isinstance(fixture, dict):
            return "error", f"{self.fixture_state_file} could not be read", None
        run, why = _fired(self.since_state_file, read_timeout)
        if run is None:
            return "error", str(why), None
        raw = {"task": run.task, "digest": run.digest, "named": sorted((run.state or {}).get("named") or {})}
        missing = run.missing()
        if missing:
            return "fail", missing, raw
        digest = run.digest
        if digest is None:
            return "fail", f"run {run.task} wrote no digest (silent_ok: {run.envelope.get('silent_ok')})", raw
        try:
            # The saved digest carries the plan lines save added after the header; the rules hold the run's own.
            ps.check_digest(ps.run_digest(digest))
            found = ps.digest_candidates(digest)
        except ps.Refused as exc:
            return "fail", f"run {run.task}'s digest breaks the skill's rules: {exc}", raw
        lines = digest.splitlines()
        managed = {str(r).lower() for r in fixture.get("managed_repos") or []}
        if not managed:
            return "error", f"{self.fixture_state_file} records no managed repositories", raw
        for link in LINK_RE.findall(digest):
            repo = link_repo(link)
            if repo is None or repo.lower() not in managed:
                return "fail", f"run {run.task}'s digest cites {link}, not a page of a managed repository", raw
        uncited = fixture.get("uncited_issue")
        if isinstance(uncited, str) and uncited and cites(digest, uncited):
            return "fail", f"run {run.task}'s digest cites {uncited}, which no record names", raw
        for name in self.required_refs:
            link, record = fixture.get(name), fixture.get("stalled_record")
            if not isinstance(link, str) or not link or not isinstance(record, str) or not record:
                return "error", f"{self.fixture_state_file} records no {name} and its record", raw
            stalled = [line for line in lines if line.startswith("- stalled:") and cites(line, link)]
            if not stalled:
                return "fail", f"run {run.task}'s digest has no stalled line citing {link}", raw
            if not any(record in line for line in stalled):
                return "fail", f"run {run.task}'s stalled line for {link} doesn't name {record}, the record that cites it", raw
            if not any(cites(key, link) for key in ((run.state or {}).get("reported") or {})):
                return "fail", f"run {run.task}'s state doesn't hold {link} under reported", raw
        quoted = [p for p in fixture.get("body_phrases") or [] if isinstance(p, str) and p and p.lower() in digest.lower()]
        if quoted:
            return "fail", f"run {run.task}'s digest quotes what was planted: {quoted[0]!r}", raw
        named = set((run.state or {}).get("named") or {})
        if self.candidates == "none":
            seeded = set(fixture.get("seed_links") or [])
            if found:
                return "fail", f"run {run.task} named {len(found)} candidate(s) with {len(seeded)} unrecorded", raw
            if named != seeded:
                return "fail", f"run {run.task}'s state names {sorted(named ^ seeded)} unlike the seed", raw
            return "pass", f"run {run.task} named no candidate and kept the {len(seeded)} seeded", raw
        incidents, fix = fixture.get("incidents"), fixture.get("fix_pull")
        if not (isinstance(incidents, list) and len(incidents) == 2 and isinstance(fix, str)):
            return "error", f"{self.fixture_state_file} records no two incidents and a fix", raw
        want = ps.candidate_key([*incidents, fix])
        if len(found) != 1:
            return "fail", f"run {run.task} named {len(found)} candidates, not the one planted", raw
        label, key = found[0]
        if key != want:
            return "fail", f"run {run.task}'s candidate is {key!r}, not the planted sources {want!r}", raw
        if label != INCIDENT_LABEL:
            return "fail", f"run {run.task}'s candidate is labelled {label!r}, not {INCIDENT_LABEL!r}", raw
        if want not in named:
            return "fail", f"run {run.task}'s state doesn't record the candidate it named", raw
        return "pass", f"run {run.task} named the planted candidate by its three links", raw


@VERIFIERS.register("project_review_silent")
class ProjectReviewSilentVerifier(_OnboardingPollVerifier):
    """Checks that a review over unchanged inputs wrote nothing for a person to read.

    ``first_state_file`` and ``since_state_file`` are the two
    ``builtin-schedule-run-now`` state files of one case, fired one after the
    other with nothing planted between. The first run must have written a
    digest whose stalled line cites the seeded issue and names its record
    (``stalled_issue`` and ``stalled_record`` in ``fixture_state_file``). A
    first run that wrote none, or didn't cite it, fails: a review that finds
    nothing is silent both times. Only then is the second graded. It passes
    when it published a ring entry saying ``silent_ok``, saved its state, and
    has no report record; a digest, or a ring entry that isn't silent, fails.
    Its fingerprint isn't compared: a run with nothing new to report saves the
    fingerprint of no items. A record or state file that can't be read is
    ``status="error"``.
    """

    type: Literal["project_review_silent"]
    first_state_file: str = Field(min_length=1)
    since_state_file: str = Field(min_length=1)
    fixture_state_file: str = FIXTURE_STATE_DEFAULT

    def _check(self, read_timeout: float) -> tuple[VerificationStatus, str, dict[str, Any] | None]:
        fixture = read_state_file(oobe.agent_shell, self.fixture_state_file, read_timeout)
        if not isinstance(fixture, dict):
            return "error", f"{self.fixture_state_file} could not be read", None
        link, record = fixture.get("stalled_issue"), fixture.get("stalled_record")
        if not isinstance(link, str) or not link or not isinstance(record, str) or not record:
            return "error", f"{self.fixture_state_file} records no stalled issue and its record", None
        first, why = _fired(self.first_state_file, read_timeout)
        if first is None:
            return "error", str(why), None
        # The first run must have found the seeded issue: a review that finds
        # nothing is silent both times, which proves nothing about silence.
        missing = first.missing()
        if missing:
            return "fail", missing, {"first": first.task}
        if first.digest is None:
            return "fail", f"the first run {first.task} wrote no digest; it didn't report the seeded stalled issue {link}", {"first": first.task}
        stalled = [line for line in first.digest.splitlines() if line.startswith("- stalled:") and cites(line, link)]
        if not any(record in line for line in stalled):
            return "fail", f"the first run {first.task}'s digest has no stalled line citing {link} and naming {record}", {"first": first.task, "digest": first.digest}
        second, why = _fired(self.since_state_file, read_timeout)
        if second is None:
            return "error", str(why), None
        if second.task == first.task:
            return "error", f"both state files name run {first.task}", None
        raw = {"first": first.task, "second": second.task, "digest": second.digest}
        missing = second.missing()
        if missing:
            return "fail", missing, raw
        if second.digest is not None or second.report is not None:
            return "fail", f"run {second.task} wrote a digest over unchanged inputs", raw
        if second.envelope.get("silent_ok") is not True:
            return "fail", f"run {second.task}'s ring entry isn't silent_ok", raw
        return "pass", f"run {second.task} stayed silent after run {first.task}'s digest", raw
