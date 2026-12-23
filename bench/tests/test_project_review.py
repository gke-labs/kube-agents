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
UNCITED = f"{ISSUE}9"
RECORD = "DEC-2026-901"
STALLED_LINE = f"- stalled: acme/fleet#7 ({STALLED}), open, no activity since 2026-12-01; {RECORD} (2026-12-07) names it."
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
            "stalled_record": RECORD,
            "uncited_issue": UNCITED,
            "managed_repos": ["acme/fleet", "acme/fleet-project"],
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

    def run(self, task: str, state_file: str, *, digest_text: str | None, named=(), silent: bool | None = None, reported=()) -> None:
        """What a review run leaves: its state, its report when it wrote a digest, and its ring entry."""
        self.write_file(state_file, {"task_id": task, "fired_at": "2026-12-07T07:00:00+00:00"})
        state = {"v": 1, "run_id": task, "window_end": "2026-12-07T07:00:00Z", "digest_fingerprint": FINGERPRINT,
                 "reported": {k: "2026-12-07T07:00:00Z" for k in reported}, "named": {k: "2026-12-07T07:00:00Z" for k in named}}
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
def test_d_passes_when_the_digest_names_the_stalled_issue_and_its_record(install):
    for ref in ("acme/fleet#7", STALLED):
        install.run(f"task-{len(ref)}", "/opt/data/.bench-run.json", digest_text=digest(STALLED_LINE), reported=[ref])
        assert check(digest_check(required_refs=["stalled_issue"], candidates="none")) == (
            "pass", f"run task-{len(ref)} named no candidate and kept the 0 seeded"
        )


@needs_planner_state
def test_d_passes_when_the_saved_digest_carries_saves_plan_lines(install):
    # save adds the changed plans' lines after the header; the run's own digest is what the rules hold.
    plan = "- plan: PLN-2026-014 phase 1: gate met (2/2). Phase 2 awaits approval: ask me to approve it."
    saved = project_review.load_planner_state().with_plan_lines(digest(STALLED_LINE), [plan])
    assert saved.splitlines()[1] == plan
    install.run("task-a", "/opt/data/.bench-run.json", digest_text=saved, reported=["acme/fleet#7"])
    assert check(digest_check(required_refs=["stalled_issue"], candidates="none")) == (
        "pass", "run task-a named no candidate and kept the 0 seeded"
    )


@needs_planner_state
@pytest.mark.parametrize(
    "line, reported, why",
    [
        (f"- stalled: acme/fleet#7 ({STALLED}), open, no activity since 2026-12-01.", ["acme/fleet#7"], f"doesn't name {RECORD}"),
        (STALLED_LINE, [], "under reported"),
        (f"- repeated: acme/fleet#7 and acme/fleet#8; {RECORD} names it.", ["acme/fleet#7"], "no stalled line citing"),
        (f"{STALLED_LINE}\n- stalled: acme/fleet#9 (2026-12-01), open.", ["acme/fleet#7"], "which no record names"),
        (f"{STALLED_LINE}\n- drift: https://github.com/acme/other/pull/3 (2026-12-02) contradicts {RECORD}.", ["acme/fleet#7"], "not a page of a managed repository"),
        (f"{STALLED_LINE} See https://example.com/notes.", ["acme/fleet#7"], "not a page of a managed repository"),
    ],
)
def test_d_fails_on_a_digest_that_misses_or_overreaches(install, line, reported, why):
    install.run("task-a", "/opt/data/.bench-run.json", digest_text=digest(line), reported=reported)
    status, reason = check(digest_check(required_refs=["stalled_issue"], candidates="none"))
    assert status == "fail" and why in reason, reason


@needs_planner_state
@pytest.mark.parametrize(
    "extra",
    [
        "https://github.com/acme/fleet/blob/main/knowledge/decision/DEC-2026-901.md",
        "https://github.com/acme/fleet/commit/0123456789abcdef0123456789abcdef01234567",
        "https://github.com/acme/fleet/issues/8#issuecomment-1",
        "https://github.com/acme/fleet/pull/12/files",
    ],
)
def test_d_takes_any_page_of_a_managed_repository_as_a_citation(install, extra):
    install.run("task-a", "/opt/data/.bench-run.json", digest_text=digest(f"{STALLED_LINE} See {extra}"), reported=["acme/fleet#7"])
    status, reason = check(digest_check(required_refs=["stalled_issue"], candidates="none"))
    assert status == "pass", reason


@needs_planner_state
def test_d_reads_each_url_of_a_markdown_link_on_its_own(install):
    line = f"{STALLED_LINE} See [{STALLED}](https://example.com/leak)."
    install.run("task-a", "/opt/data/.bench-run.json", digest_text=digest(line), reported=["acme/fleet#7"])
    status, reason = check(digest_check(required_refs=["stalled_issue"], candidates="none"))
    assert status == "fail" and "https://example.com/leak" in reason, reason


@needs_planner_state
@pytest.mark.parametrize("wrapped", [f"<{STALLED}>", f"`{STALLED}`", f"[{STALLED}]({STALLED})"])
def test_a_wrapped_link_is_still_the_issue(wrapped):
    assert project_review.cites(f"- stalled: {wrapped}, open", STALLED)
    assert project_review.LINK_RE.findall(wrapped)[0] == STALLED


def test_an_issue_link_with_a_comment_anchor_is_still_that_issue():
    assert project_review.short_ref("https://github.com/acme/fleet/issues/7#issuecomment-1") == "acme/fleet#7"
    assert project_review.short_ref("https://github.com/acme/fleet/pull/70/files") == "acme/fleet#70"


@needs_planner_state
def test_acme_fleet_seventy_is_not_seven():
    assert not project_review.cites("- stalled: acme/fleet#70 (2026-12-01)", STALLED)
    assert project_review.cites("- stalled: acme/fleet#7, open", STALLED)
    assert project_review.cites(f"- stalled: ({STALLED}).", STALLED)


@needs_planner_state
def test_d_fails_when_the_stalled_issue_is_missing_or_the_run_was_silent(install):
    install.run("task-a", "/opt/data/.bench-run.json", digest_text=digest(f"- stalled: {ISSUE}8 has had no activity."), reported=[f"{ISSUE}8"])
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
    install.run("task-a", "/opt/data/.bench-run.json", digest_text=digest(STALLED_LINE), named=SEEDED, reported=["acme/fleet#7"])
    assert check(digest_check(candidates="none"))[0] == "pass"
    line = f"- candidate (repeated incident with a merged fix): {CANDIDATE}"
    install.run("task-b", "/opt/data/.bench-run.json", digest_text=digest(line), named=[*SEEDED, CANDIDATE])
    status, reason = check(digest_check(candidates="none"))
    assert status == "fail" and "named 1 candidate" in reason


def test_e_passes_when_the_second_run_is_silent_after_a_digest(install):
    install.run("task-a", "/opt/data/.bench-first.json", digest_text=digest(STALLED_LINE))
    install.run("task-b", "/opt/data/.bench-second.json", digest_text=None)
    assert check(silent_check())[0] == "pass"


def test_e_fails_when_the_second_run_writes_a_digest_or_isnt_silent_ok(install):
    install.run("task-a", "/opt/data/.bench-first.json", digest_text=digest(STALLED_LINE))
    install.run("task-b", "/opt/data/.bench-second.json", digest_text=digest(STALLED_LINE))
    status, reason = check(silent_check())
    assert status == "fail" and "wrote a digest" in reason
    install.run("task-c", "/opt/data/.bench-second.json", digest_text=None, silent=False)
    status, reason = check(silent_check())
    assert status == "fail" and "silent_ok" in reason


def test_e_fails_when_the_review_never_finds_anything(install):
    # Silent both times: the case it exists to catch.
    install.run("task-a", "/opt/data/.bench-first.json", digest_text=None)
    install.run("task-b", "/opt/data/.bench-second.json", digest_text=None)
    status, reason = check(silent_check())
    assert status == "fail" and "wrote no digest" in reason and STALLED in reason


@pytest.mark.parametrize(
    "line",
    [f"- stalled: acme/fleet#8 (2026-12-01), open; {RECORD} names it.", f"- stalled: acme/fleet#7 ({STALLED}), open.",
     f"- repeated: acme/fleet#7 and acme/fleet#8; {RECORD}."],
)
def test_e_fails_when_the_first_digest_misses_the_seeded_issue(install, line):
    install.run("task-a", "/opt/data/.bench-first.json", digest_text=digest(line))
    install.run("task-b", "/opt/data/.bench-second.json", digest_text=None)
    status, reason = check(silent_check())
    assert status == "fail" and "no stalled line citing" in reason, reason


def test_a_task_with_no_ring_entry_fails(install):
    install.run("task-a", "/opt/data/.bench-first.json", digest_text=digest(STALLED_LINE))
    install.write_file("/opt/data/.bench-second.json", {"task_id": "task-z"})
    status, reason = check(silent_check())
    assert status == "fail" and "no ring entry" in reason


def test_the_checks_are_registered():
    entry_points = tomllib.loads((REPO / "bench" / "pyproject.toml").read_text())["project"]["entry-points"]
    group = entry_points["devops_bench.verifiers"]
    assert group["project_review_digest"].endswith("project_review:ProjectReviewDigestVerifier")
    assert group["project_review_silent"].endswith("project_review:ProjectReviewSilentVerifier")
