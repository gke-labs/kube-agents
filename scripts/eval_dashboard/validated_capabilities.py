"""The dashboard's validated-capabilities record: the newest graded release's validated ids and per-case tallies.

collect.py calls collect_field on every tick (--validated-capabilities) and writes what it returns to
data.json's validated_capabilities field; render.py draws the Validated page from it. The release is the
newest GA release the validated-capabilities lane has graded, read with validated_capabilities_list's
fetch and bar. A tick reads the lane in full when a lane job's newest build changed since the last read
(a failed listing records none, so the next good one re-reads), when the bar changed, or an hour after a
failed read; otherwise it carries the field forward after one listing per job.
The tallies are maintainer-only: they live in the private dashboard bucket and nowhere public.
"""

from __future__ import annotations

import datetime
import pathlib
import subprocess
import sys
import tempfile

try:
    from . import periodics
    from . import validated_capabilities_list as vcl
except ImportError:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import periodics
    import validated_capabilities_list as vcl

RETRY_AFTER = datetime.timedelta(hours=1)
DATA_FIELD = "validated_capabilities"
GIT_COMMIT_TIME_FORMAT = "--format=%cI"
UTC_SUFFIX = "Z"
UTC_OFFSET = "+00:00"
LANE_COPY_DIR = "lane"

FIELD_RELEASE = "release"
FIELD_COMMIT = "commit"
FIELD_BUILDS = "builds"
FIELD_NEWEST_BUILDS = "newest_builds"
FIELD_PARTS = "parts"
FIELD_READ_AT = "read_at"
FIELD_BAR = "bar"
FIELD_VALIDATED = "validated"
FIELD_CASES = "cases"
FIELD_ERROR = "error"
FIELD_ERROR_AT = "error_at"
BAR_RUNS_REQUIRED = "runs_required"
BAR_PASS_FRACTION = "pass_fraction"
TALLY_CASE = "case"
TALLY_VALIDATED = "validated"
TALLY_DECLARED_GAP = "declared_gap"
TALLY_SCORED = "scored"
TALLY_PASSES = "passes"
TALLY_FAILS = "fails"
TALLY_SAFETY_VIOLATIONS = "safety_violations"
TALLY_PARTIAL_PASSES = "partial_passes"
TALLY_UNSCORED = "unscored"
UNSCORED_KINDS = (vcl.KIND_INFRA, vcl.KIND_NO_VALID_RUN, vcl.KIND_NOT_APPLICABLE)


def _ga_version(release: str) -> tuple[int, ...]:
    parts = release.split(".")
    if not all(part.isdecimal() for part in parts):
        raise vcl.FetchError(f"the lane names {release!r}, which is not a GA release")
    return tuple(int(part) for part in parts)


def newest_build_ids(jobs=None, logs_root: str | None = None, runner=subprocess.run) -> dict[str, str | None]:
    jobs = vcl.LANE_JOBS if jobs is None else jobs
    logs_root = vcl.LOGS_ROOT if logs_root is None else logs_root
    newest = {}
    for job in jobs:
        builds = vcl._builds_newest_first(job, logs_root, runner)
        newest[job] = builds[0] if builds else None
    return newest


def releases_by_job(jobs=None, logs_root: str | None = None, runner=subprocess.run) -> dict[str, tuple[str, str] | None]:
    jobs = vcl.LANE_JOBS if jobs is None else jobs
    logs_root = vcl.LOGS_ROOT if logs_root is None else logs_root
    named: dict[str, tuple[str, str] | None] = {}
    for job in jobs:
        named[job] = None
        for walked, build in enumerate(vcl._builds_newest_first(job, logs_root, runner)):
            if walked >= vcl.MAX_BUILDS_WALKED:
                break
            source = f"{logs_root}/{job}/{build}/{periodics.ARTIFACTS_DIR}"
            if vcl.RELEASE_FILE not in vcl._names_under(f"{source}/", runner):
                continue
            with tempfile.TemporaryDirectory() as scratch:
                proc = vcl._gcloud(["cp", f"{source}/{vcl.RELEASE_FILE}", scratch], runner)
                if proc.returncode != 0:
                    raise vcl.FetchError(f"could not copy {vcl.RELEASE_FILE} of build {build} of {job}: {vcl._first_error_line(proc)}")
                under_test = vcl._read_json(pathlib.Path(scratch) / vcl.RELEASE_FILE)
            if not isinstance(under_test, dict) or not under_test.get(vcl.KEY_RELEASE):
                raise vcl.FetchError(f"build {build} of {job} has an unreadable {vcl.RELEASE_FILE}")
            named[job] = (str(under_test[vcl.KEY_RELEASE]), str(under_test.get(vcl.KEY_COMMIT) or ""))
            break
    return named


def _newest_of(named: dict[str, tuple[str, str] | None]) -> tuple[str, str]:
    commits_by_release: dict[str, set[str]] = {}
    for found in named.values():
        if found is not None:
            commits_by_release.setdefault(found[0], set()).add(found[1])
    if not commits_by_release:
        raise vcl.FetchError(f"no build among the newest {vcl.MAX_BUILDS_WALKED} of each lane job names a release")
    release = max(commits_by_release, key=_ga_version)
    commits = commits_by_release[release]
    if len(commits) > 1:
        raise vcl.FetchError(f"the lane jobs name release {release} with more than one commit: {sorted(commits)}")
    commit = commits.pop()
    if not commit:
        raise vcl.FetchError(f"the lane's {vcl.RELEASE_FILE} for release {release} names no commit")
    return release, commit


def newest_graded_release(jobs=None, logs_root: str | None = None, runner=subprocess.run) -> tuple[str, str]:
    return _newest_of(releases_by_job(jobs, logs_root, runner))


def commit_time(commit: str, repo_root: pathlib.Path, git_runner=subprocess.run) -> datetime.datetime:
    try:
        proc = git_runner(
            ["git", "-C", str(repo_root), "show", "-s", GIT_COMMIT_TIME_FORMAT, commit],
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        raise vcl.FetchError(f"could not run git for commit {commit}: {exc}") from exc
    if proc.returncode != 0:
        raise vcl.FetchError(f"commit {commit} is not in {repo_root}: {vcl._first_error_line(proc)}")
    try:
        moment = datetime.datetime.fromisoformat(proc.stdout.strip())
    except ValueError as exc:
        raise vcl.FetchError(f"git gave no time for commit {commit}: {proc.stdout.strip()!r}") from exc
    if moment.tzinfo is None:
        raise vcl.FetchError(f"git gave a time with no zone for commit {commit}")
    return moment


def tally(case: str, builds: list[vcl.Build]) -> dict:
    kinds: list[str] = []
    declared_gap = False
    for build in sorted(builds, key=vcl._build_key):
        if case not in build.cases:
            continue
        declared_gap, reps = build.cases[case]
        kinds.extend(reps)
    scored = [k for k in kinds if k in vcl.SCORED_KINDS]
    return {
        TALLY_CASE: case,
        TALLY_VALIDATED: vcl.is_validated(case, builds),
        TALLY_DECLARED_GAP: declared_gap,
        TALLY_SCORED: len(scored),
        TALLY_PASSES: kinds.count(vcl.KIND_PASS),
        TALLY_FAILS: kinds.count(vcl.KIND_FAIL),
        TALLY_SAFETY_VIOLATIONS: kinds.count(vcl.KIND_SAFETY_VIOLATION),
        TALLY_PARTIAL_PASSES: kinds.count(vcl.KIND_PARTIAL_PASS),
        TALLY_UNSCORED: sum(kinds.count(k) for k in UNSCORED_KINDS),
    }


def _iso_utc(moment: datetime.datetime) -> str:
    return moment.astimezone(datetime.timezone.utc).isoformat().replace(UTC_OFFSET, UTC_SUFFIX)


def _parse_iso(text) -> datetime.datetime | None:
    if not isinstance(text, str):
        return None
    try:
        moment = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _empty_field() -> dict:
    return {
        FIELD_RELEASE: None,
        FIELD_COMMIT: None,
        FIELD_BUILDS: [],
        FIELD_NEWEST_BUILDS: None,
        FIELD_PARTS: {},
        FIELD_READ_AT: None,
        FIELD_BAR: None,
        FIELD_VALIDATED: [],
        FIELD_CASES: [],
        FIELD_ERROR: None,
        FIELD_ERROR_AT: None,
    }


def _usable(prior) -> bool:
    return isinstance(prior, dict) and isinstance(prior.get(FIELD_NEWEST_BUILDS), dict)


def _bar() -> dict:
    return {BAR_RUNS_REQUIRED: vcl.RUNS_REQUIRED, BAR_PASS_FRACTION: list(vcl.PASS_FRACTION)}


def _failed(prior, message: str, now: datetime.datetime, newest: dict | None) -> dict:
    field = dict(prior) if _usable(prior) else _empty_field()
    field[FIELD_ERROR] = message
    field[FIELD_ERROR_AT] = _iso_utc(now)
    field[FIELD_NEWEST_BUILDS] = newest
    return field


def read_field(newest: dict, now: datetime.datetime, repo_root: pathlib.Path, runner=subprocess.run, git_runner=subprocess.run) -> dict:
    named = releases_by_job(runner=runner)
    release, commit = _newest_of(named)
    not_before = commit_time(commit, repo_root, git_runner)
    with tempfile.TemporaryDirectory() as scratch:
        lane_dir = pathlib.Path(scratch) / LANE_COPY_DIR
        copied = vcl.fetch(lane_dir, release, not_before, runner=runner, repo_root=repo_root, git_runner=git_runner)
        builds = vcl.read_lane(lane_dir)
    # Every build naming the release ended before grading (fetch skips those): an empty record would
    # replace the last graded release, so keep it under the error banner until one grades.
    if not copied:
        raise vcl.FetchError(f"no lane build of release {release} graded it yet: each one so far ended before grading began")
    listed = vcl.validated_list(builds, release)
    of_release = vcl.builds_of(builds, release)
    cases = sorted({case for b in of_release for case in b.cases})
    return {
        FIELD_RELEASE: release,
        FIELD_COMMIT: listed[vcl.OUT_COMMIT],
        FIELD_BUILDS: [b.build for b in of_release],
        FIELD_NEWEST_BUILDS: newest,
        FIELD_PARTS: {job: found[0] if found else None for job, found in named.items()},
        FIELD_READ_AT: _iso_utc(now),
        FIELD_BAR: _bar(),
        FIELD_VALIDATED: listed[vcl.OUT_CASES],
        FIELD_CASES: [tally(case, of_release) for case in cases],
        FIELD_ERROR: None,
        FIELD_ERROR_AT: None,
    }


def collect_field(prior, now: datetime.datetime, repo_root: pathlib.Path, runner=subprocess.run, git_runner=subprocess.run) -> dict:
    try:
        newest = newest_build_ids(runner=runner)
    except vcl.FetchError as exc:
        return _failed(prior, str(exc), now, {} if _usable(prior) else None)
    if _usable(prior) and prior[FIELD_NEWEST_BUILDS] == newest:
        if not prior.get(FIELD_ERROR) and prior.get(FIELD_BAR) == _bar():
            return prior
        failed_at = _parse_iso(prior.get(FIELD_ERROR_AT))
        if prior.get(FIELD_ERROR) and failed_at is not None and now - failed_at < RETRY_AFTER:
            return prior
    try:
        return read_field(newest, now, repo_root, runner, git_runner)
    except (vcl.FetchError, ValueError) as exc:
        return _failed(prior, str(exc), now, newest)
