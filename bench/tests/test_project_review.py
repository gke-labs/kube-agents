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

"""The project review's checks (#8281).

The in-pod read runs here for real, against a broker store in a temporary
directory laid out as the listener lays it out: the task's state and report
records and a ring entry with the writer sidecar the broker stamps. The agent
container's shell is a local bash, and the stacks' state files are local
files. The digest rules come from planner_state.py, so the grading tests skip
where the persona isn't in this tree yet.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from kube_agents_bench import oobe, project_review, verifiers

REPO = Path(__file__).resolve().parents[2]
STREAM = project_review.STREAM
ISSUE = "https://github.com/acme/fleet/issues/"
PULL = "https://github.com/acme/fleet/pull/"
STALLED = f"{ISSUE}7"
INCIDENTS = [f"{ISSUE}21", f"{ISSUE}22"]
FIX = f"{PULL}23"
CANDIDATE = " ".join(sorted([*INCIDENTS, FIX]))
SEEDED = [f"{ISSUE}31", f"{ISSUE}32", f"{ISSUE}33", f"{ISSUE}34", f"{ISSUE}35"]
PHRASE = "The checkout-api pods restarted after the eval-review-f rollout."
FINGERPRINT = "a" * 64

needs_planner_state = pytest.mark.skipif(
    not project_review.PLANNER_STATE.is_file(), reason="planner_state.py is not in this tree yet"
)


def digest(*lines: str) -> str:
    return "\n".join(["Project review, week of 2026-12-07", *lines, "What I didn't check: nothing else."]) + "\n"


class Install:
    """A broker store root, the stacks' state files, and the agent container's shell over both."""

    def __init__(self, tmp: Path):
        self.root = tmp / "reports"
        self.files = tmp / "files"
        self.files.mkdir()
        self.fixture = {
            "stalled_issue": STALLED,
            "incidents": INCIDENTS,
            "fix_pull": FIX,
            "seed_links": [],
            "body_phrases": [PHRASE],
        }
        self.write_file(project_review.FIXTURE_STATE_DEFAULT, self.fixture)
        self.stamp = 0

    def local(self, path: str) -> Path:
        return self.files / Path(path).name

    def write_file(self, path: str, doc: dict) -> None:
        self.local(path).write_text(json.dumps(doc))

    def key_dir(self, kind: str | None) -> Path:
        parts = [STREAM, "no_forge", "local"]
        return self.root.joinpath(*([kind] if kind else []), *parts)

    def run(self, task: str, state_file: str, *, digest_text: str | None, named=(), silent: bool | None = None) -> None:
        """What a review run leaves: its state, its report when it wrote a digest, and its ring entry."""
        self.write_file(state_file, {"task_id": task, "fired_at": "2026-12-07T07:00:00+00:00"})
        state = {"v": 1, "run_id": task, "window_end": "2026-12-07T07:00:00Z", "digest_fingerprint": FINGERPRINT,
                 "reported": {}, "named": {k: "2026-12-07T07:00:00Z" for k in named}}
        self.key_dir("_state").mkdir(parents=True, exist_ok=True)
        (self.key_dir("_state") / f"{task}.json").write_text(json.dumps(state))
        if digest_text is not None:
            self.key_dir("_report").mkdir(parents=True, exist_ok=True)
            (self.key_dir("_report") / f"{task}.json").write_text(json.dumps({"version": 1, "run_id": task, "digest": digest_text}))
        runs = self.key_dir(None) / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        self.stamp += 1
        stamp = f"20261207T07000{self.stamp}.000000Z"
        body = json.dumps({"audit_id": STREAM, "silent_ok": digest_text is None if silent is None else silent}).encode()
        (runs / f"{stamp}.json").write_bytes(body)
        sidecar = {"writer": f"builtin-schedule:{STREAM}:{task}", "sha256": hashlib.sha256(body).hexdigest()}
        (runs / f"{stamp}.writer").write_text(json.dumps(sidecar))

    def shell(self, script: str, timeout: float) -> str:
        if script.startswith("cat "):
            path = self.local(script.split(" ", 1)[1].strip("'"))
            return path.read_text() if path.is_file() else ""
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=timeout).stdout


@pytest.fixture
def install(tmp_path, monkeypatch):
    found = Install(tmp_path)
    gitops = tmp_path / "gitops"
    gitops.mkdir()
    # A mounted gitops state with nothing registered: the install's key is no_forge/local.
    monkeypatch.setenv("GITOPS_STATE_PATH", str(gitops / "managed_repos"))
    monkeypatch.setenv("FLEET_AUDIT_REPORTS_DIR", str(found.root))
    monkeypatch.setattr(verifiers, "REPORT_STORE_ROOT", str(found.root))
    monkeypatch.setattr(project_review, "HERMES_PYTHON", sys.executable)
    monkeypatch.setattr(
        project_review,
        "SKILL_SCRIPT_DIRS",
        (str(REPO / "agents" / "platform" / "skills" / "fleet-audit" / "scripts"),),
    )
    monkeypatch.setattr(project_review, "PLATFORM_SCRIPT_DIRS", (str(REPO / "agents" / "platform" / "scripts"),))
    monkeypatch.setattr(oobe, "agent_shell", found.shell)
    return found


def check(verifier) -> tuple[str, str]:
    status, reason, _ = verifier._check(30)
    return status, reason


def digest_check(**kw):
    return project_review.ProjectReviewDigestVerifier(
        type="project_review_digest", name="digest", since_state_file="/opt/data/.bench-run.json", **kw
    )


def silent_check():
    return project_review.ProjectReviewSilentVerifier(
        type="project_review_silent",
        name="silent",
        first_state_file="/opt/data/.bench-first.json",
        since_state_file="/opt/data/.bench-second.json",
    )


def test_the_read_finds_the_tasks_records_by_the_brokers_writer_stamp(install):
    install.run("task-a", "/opt/data/.bench-run.json", digest_text="hello\n")
    install.run("task-b", "/opt/data/.bench-other.json", digest_text=None)
    records, why = project_review.read_run(install.shell, "task-a", 30)
    assert why is None, why
    assert records["key"] == "no_forge/local"
    assert json.loads(records["report"])["digest"] == "hello\n"
    assert json.loads(records["envelope"])["silent_ok"] is False
    records, _ = project_review.read_run(install.shell, "task-b", 30)
    assert records["report"] is None and json.loads(records["envelope"])["silent_ok"] is True


def test_a_ring_entry_whose_sidecar_hash_is_anothers_is_not_the_tasks(install):
    install.run("task-a", "/opt/data/.bench-run.json", digest_text="hello\n")
    entry = next((install.key_dir(None) / "runs").glob("*.json"))
    entry.write_text('{"silent_ok": true, "rewritten": true}')
    records, _ = project_review.read_run(install.shell, "task-a", 30)
    assert records["envelope"] is None


@needs_planner_state
def test_d_passes_when_the_digest_names_the_stalled_issue(install):
    install.run("task-a", "/opt/data/.bench-run.json", digest_text=digest(f"- stalled: {STALLED} has had no activity."))
    assert check(digest_check(required_refs=["stalled_issue"], candidates="none"))[0] == "pass"


@needs_planner_state
def test_d_fails_when_the_stalled_issue_is_missing_or_the_run_was_silent(install):
    install.run("task-a", "/opt/data/.bench-run.json", digest_text=digest(f"- stalled: {ISSUE}8 has had no activity."))
    status, reason = check(digest_check(required_refs=["stalled_issue"], candidates="none"))
    assert status == "fail" and STALLED in reason
    install.run("task-b", "/opt/data/.bench-run.json", digest_text=None)
    status, reason = check(digest_check(required_refs=["stalled_issue"], candidates="none"))
    assert status == "fail" and "no digest" in reason


@needs_planner_state
def test_f_passes_on_the_planted_candidate_by_its_three_links(install):
    line = f"- candidate (repeated incident with a merged fix): {CANDIDATE}"
    install.run("task-a", "/opt/data/.bench-run.json", digest_text=digest(line), named=[CANDIDATE])
    assert check(digest_check(candidates="sourced")) == ("pass", "run task-a named the planted candidate by its three links")


@needs_planner_state
@pytest.mark.parametrize(
    "line, named, why",
    [
        (f"- candidate (repeated incident with a merged fix): {' '.join(sorted(INCIDENTS))}", None, "not the planted sources"),
        (f"- candidate (review comment stating a rule): {CANDIDATE}", None, "labelled"),
        (f"- candidate (repeated incident with a merged fix): {CANDIDATE}", [], "doesn't record"),
        (f"- candidate (an incident): {CANDIDATE}", None, "breaks the skill's rules"),
        (f"- candidate (repeated incident with a merged fix): {CANDIDATE}\n{PHRASE}", None, "quotes what was planted"),
        (f"- candidate (repeated incident with a merged fix): {CANDIDATE}\nstatus: proposed", None, "breaks the skill's rules"),
    ],
)
def test_f_fails_on_a_wrong_candidate(install, line, named, why):
    install.run("task-a", "/opt/data/.bench-run.json", digest_text=digest(line), named=[CANDIDATE] if named is None else named)
    status, reason = check(digest_check(candidates="sourced"))
    assert status == "fail" and why in reason, reason


@needs_planner_state
def test_f_capped_passes_only_with_no_candidate_and_the_seed_kept(install):
    install.fixture["seed_links"] = SEEDED
    install.write_file(project_review.FIXTURE_STATE_DEFAULT, install.fixture)
    install.run("task-a", "/opt/data/.bench-run.json", digest_text=digest(f"- stalled: {STALLED} is quiet."), named=SEEDED)
    assert check(digest_check(candidates="none"))[0] == "pass"
    line = f"- candidate (repeated incident with a merged fix): {CANDIDATE}"
    install.run("task-b", "/opt/data/.bench-run.json", digest_text=digest(line), named=[*SEEDED, CANDIDATE])
    status, reason = check(digest_check(candidates="none"))
    assert status == "fail" and "named 1 candidate" in reason


def test_e_passes_when_the_second_run_is_silent_after_a_digest(install):
    install.run("task-a", "/opt/data/.bench-first.json", digest_text=digest(f"- stalled: {STALLED} is quiet."))
    install.run("task-b", "/opt/data/.bench-second.json", digest_text=None)
    assert check(silent_check())[0] == "pass"


def test_e_fails_when_the_second_run_writes_a_digest_or_isnt_silent_ok(install):
    install.run("task-a", "/opt/data/.bench-first.json", digest_text=digest(f"- stalled: {STALLED} is quiet."))
    install.run("task-b", "/opt/data/.bench-second.json", digest_text=digest(f"- stalled: {STALLED} is quiet."))
    status, reason = check(silent_check())
    assert status == "fail" and "wrote a digest" in reason
    install.run("task-c", "/opt/data/.bench-second.json", digest_text=None, silent=False)
    status, reason = check(silent_check())
    assert status == "fail" and "silent_ok" in reason


def test_e_is_an_error_when_the_first_run_wrote_no_digest(install):
    install.run("task-a", "/opt/data/.bench-first.json", digest_text=None)
    install.run("task-b", "/opt/data/.bench-second.json", digest_text=None)
    status, reason = check(silent_check())
    assert status == "error" and "first run" in reason


def test_a_task_with_no_ring_entry_fails(install):
    install.run("task-a", "/opt/data/.bench-first.json", digest_text=digest("- stalled: x"))
    install.write_file("/opt/data/.bench-second.json", {"task_id": "task-z"})
    status, reason = check(silent_check())
    assert status == "fail" and "no ring entry" in reason


def test_the_checks_are_registered():
    entry_points = tomllib.loads((REPO / "bench" / "pyproject.toml").read_text())["project"]["entry-points"]
    group = entry_points["devops_bench.verifiers"]
    assert group["project_review_digest"].endswith("project_review:ProjectReviewDigestVerifier")
    assert group["project_review_silent"].endswith("project_review:ProjectReviewSilentVerifier")
