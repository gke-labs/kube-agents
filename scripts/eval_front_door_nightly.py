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
"""Compare a session front-door nightly with the same night's platform run (#6539).

A session nightly job (``EVAL_FRONT_DOOR=session``) calls this after its eval,
once its pool project is released. It finds the newest build of the platform
job that runs the same cases and started inside the window, waits for that
build to finish, copies its case hand-offs, front-door record, grading log and
``started.json`` from the lanes' log bucket, and runs the front-door compare
(``scripts/eval_front_door_ab.py``) with that build as run A and this job's
artifact directory as run B.

It writes two files to the output directory, which is inside the job's
artifacts and so lands in the log bucket with them:

- ``report.md``: the two runs and their commits, then the compare's table, or
  the reason there is none (a session or platform run that graded no case,
  no platform build that night, a build that did not finish inside the wait,
  a bucket read or copy that failed, a run the compare refused);
- ``exit-code.txt``: the compare's exit code (0, 1 on a regression, 2 when the
  runs can't be compared), or ``not-run``.

It records only. It exits 0 whenever it wrote the two files, whatever the
compare found; it exits 2 on a command line it can't use. The wait for the
platform build runs inside the calling job's own timeout, so the job passes
``--wait-minutes`` what is left of its budget, and the wait is never longer
than that or than DEFAULT_WAIT_MINUTES.

Usage: scripts/eval_front_door_nightly.py --platform-job <job> --session-artifacts <dir> --out-dir <dir>
"""

from __future__ import annotations

import argparse
import io
import json
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import eval_front_door_ab as ab

# Where the eval periodics upload (docs/ci-pool-projects.md): one folder per
# job, one per build under it.
DEFAULT_LOGS_PREFIX = "gs://kube-agents-evals-nightly-logs/logs"
# A platform build counts as the same night's when it started this recently.
# The two jobs share a cron, and this step runs inside the session job's
# timeout (840m at most), so the same night's build is under 15 hours old and
# the night before's is over 24.
DEFAULT_WINDOW_HOURS = 20.0
# The longest wait for the platform build's finished.json, and the wait when
# the caller names none. The caller passes what is left of its own timeout
# when that is less: the wait counts against the job's budget.
DEFAULT_WAIT_MINUTES = 180.0
POLL_SECONDS = 300.0
SECONDS_PER_HOUR = 3600.0
SECONDS_PER_MINUTE = 60.0
# How many of the newest builds to read started.json for: the newest is the
# same night's on every night the platform job started.
BUILDS_TO_READ = 3
STARTED_TIMESTAMP_KEY = "timestamp"
FINISHED_FILE = "finished.json"
FINISHED_RESULT_KEY = "result"
UNKNOWN_RESULT = "unknown"
# Prow uploads finished.json in the same seconds as the build's artifacts
# (measured on twelve nightly builds: the case hand-offs land over 2 to 18
# seconds, finished.json with the last of them), so the hand-offs are listed
# until two listings this far apart agree, this many times at most.
SETTLE_SECONDS = 30.0
SETTLE_LISTINGS = 5
ARTIFACTS_DIR = "artifacts"
REPORT_FILE = "report.md"
EXIT_CODE_FILE = "exit-code.txt"
NOT_RUN = "not-run"
GCLOUD_TIMEOUT_SECONDS = 300
USAGE_EXIT = 2
REPORT_TITLE = "# Front-door A/B, nightly"
# What gcloud storage prints when a listing or an object matches nothing: the
# one failure that means "absent" and not "could not be read"
# (scripts/eval_dashboard/collect.py reads the same line).
NO_OBJECTS = re.compile(r"matched no objects")
NO_ERROR_TEXT = "no error text"
ABSENT = "absent"
COPY_FAILED = "the copy failed"

# Runs one gcloud command; returns (exit code, stdout, stderr).
Gcloud = Callable[[Sequence[str]], tuple[int, str, str]]


class BucketError(Exception):
    """A bucket read or copy that failed for a reason other than absence."""


def run_gcloud(args: Sequence[str]) -> tuple[int, str, str]:
    """``gcloud <args>``: its exit code, stdout and stderr. A missing binary
    or a timeout reads as a failed command with the reason as its stderr."""
    try:
        done = subprocess.run(
            ["gcloud", *args], check=False, capture_output=True, text=True, timeout=GCLOUD_TIMEOUT_SECONDS
        )
    except (OSError, subprocess.TimeoutExpired) as err:
        return 1, "", str(err)
    return done.returncode, done.stdout, done.stderr


def _failure(what: str, stderr: str) -> BucketError:
    lines = stderr.strip().splitlines()
    return BucketError(f"{what}: {lines[-1] if lines else NO_ERROR_TEXT}")


def list_objects(gcloud: Gcloud, pattern: str) -> list[str]:
    """The urls ``pattern`` matches, none when it matches nothing. Raises
    BucketError when the listing failed for another reason."""
    code, out, err = gcloud(["storage", "ls", pattern])
    if code != 0:
        if NO_OBJECTS.search(err):
            return []
        raise _failure(f"could not list {pattern}", err)
    return [line.strip() for line in out.splitlines() if line.strip()]


def list_builds(gcloud: Gcloud, job_prefix: str) -> list[str]:
    """The job's build ids, newest first. Prow's ids grow with time."""
    names = (url.rstrip("/").rsplit("/", 1)[-1] for url in list_objects(gcloud, f"{job_prefix}/") if url.endswith("/"))
    return sorted((name for name in names if name.isdigit()), key=int, reverse=True)


def read_json(gcloud: Gcloud, url: str) -> dict[str, Any] | None:
    """The JSON object at ``url``; None when the object is absent or is not a
    JSON object. Raises BucketError when the read failed for another reason."""
    code, out, err = gcloud(["storage", "cat", url])
    if code != 0:
        if NO_OBJECTS.search(err):
            return None
        raise _failure(f"could not read {url}", err)
    try:
        data: Any = json.loads(out)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def same_night_build(gcloud: Gcloud, job_prefix: str, now: float, window_seconds: float) -> str | None:
    """The newest build of the platform job that started inside the window."""
    for build in list_builds(gcloud, job_prefix)[:BUILDS_TO_READ]:
        started = read_json(gcloud, f"{job_prefix}/{build}/{ab.STARTED_FILE}")
        stamp = started.get(STARTED_TIMESTAMP_KEY) if started else None
        if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and now - stamp <= window_seconds:
            return build
    return None


def wait_finished(
    gcloud: Gcloud,
    build_prefix: str,
    wait_seconds: float,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any] | None:
    """The build's finished.json once it exists, or None after the wait. It
    reads once even when there is no time to wait."""
    deadline = clock() + wait_seconds
    while True:
        finished = read_json(gcloud, f"{build_prefix}/{FINISHED_FILE}")
        remaining = deadline - clock()
        if finished is not None or remaining <= 0:
            return finished
        sleep(min(POLL_SECONDS, remaining))


def settled_listing(gcloud: Gcloud, pattern: str, sleep: Callable[[float], None]) -> list[str]:
    """The urls ``pattern`` matches once two listings SETTLE_SECONDS apart
    agree. Raises BucketError when they still differ after SETTLE_LISTINGS."""
    listed = list_objects(gcloud, pattern)
    for _ in range(SETTLE_LISTINGS - 1):
        sleep(SETTLE_SECONDS)
        again = list_objects(gcloud, pattern)
        if again == listed:
            return listed
        listed = again
    raise BucketError(f"the listing of {pattern} was still changing after {SETTLE_LISTINGS} reads")


def fetch_run(
    gcloud: Gcloud, build_prefix: str, into: Path, sleep: Callable[[float], None] = time.sleep
) -> tuple[Path, list[str]]:
    """Copy what the compare reads of one build under ``into``; return the
    artifact directory and the optional files that did not come, each with
    why. started.json goes beside the directory, where the compare looks for
    a run's commit. Raises BucketError unless every case hand-off the build
    lists was copied: a case missing from run A reads as ``b-only``, never as
    a regression, so a partial copy would hide one. It raises too when the
    front-door record is there and its copy failed: without the record the
    compare takes the run for a platform run and skips its checks on it."""
    artifacts = into / ARTIFACTS_DIR
    artifacts.mkdir(parents=True)
    pattern = f"{build_prefix}/{ARTIFACTS_DIR}/{ab.CASE_GLOB}"
    listed = settled_listing(gcloud, pattern, sleep)
    if listed:
        code, _, err = gcloud(["storage", "cp", pattern, str(artifacts)])
        copied = len(list(artifacts.glob(ab.CASE_GLOB)))
        if code != 0 or copied != len(listed):
            raise _failure(f"copied {copied} of the {len(listed)} case hand-offs of {build_prefix}", err)
    missing = []
    for url, target, name in (
        (f"{build_prefix}/{ARTIFACTS_DIR}/{ab.FRONT_DOOR_FILE}", artifacts, ab.FRONT_DOOR_FILE),
        (f"{build_prefix}/{ARTIFACTS_DIR}/{ab.GRADING_LOG}", artifacts, ab.GRADING_LOG),
        (f"{build_prefix}/{ab.STARTED_FILE}", into, ab.STARTED_FILE),
    ):
        code, _, err = gcloud(["storage", "cp", url, str(target)])
        if code != 0:
            absent = bool(NO_OBJECTS.search(err))
            if name == ab.FRONT_DOOR_FILE and not absent:
                raise _failure(f"could not copy {url}", err)
            missing.append(f"{name} ({ABSENT if absent else COPY_FAILED})")
    return artifacts, missing


def write_report(out_dir: Path, lines: Sequence[str], exit_code: str) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / REPORT_FILE).write_text("\n".join([REPORT_TITLE, "", *lines]) + "\n", encoding="utf-8")
    (out_dir / EXIT_CODE_FILE).write_text(f"{exit_code}\n", encoding="utf-8")


def compare_night(
    *,
    logs_prefix: str,
    platform_job: str,
    session_artifacts: Path,
    out_dir: Path,
    window_seconds: float,
    wait_seconds: float,
    gcloud: Gcloud = run_gcloud,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """Write the night's report and exit-code file; return the exit-code text."""
    job_prefix = f"{logs_prefix.rstrip('/')}/{platform_job}"
    lines = [f"- Run B (session): this job's artifacts, commit {ab.short_commit(ab.run_commit(session_artifacts))}"]
    if not any(session_artifacts.glob(ab.CASE_GLOB)):
        # The session run ended before it graded a case (a failed lease or
        # deploy): say so now, without the wait for the platform build.
        lines.append(f"- This run has no {ab.CASE_GLOB} hand-off, so there is nothing to compare.")
        write_report(out_dir, lines, NOT_RUN)
        return NOT_RUN
    try:
        return _compare_with_platform(
            lines, job_prefix, platform_job, session_artifacts, out_dir, window_seconds, wait_seconds, gcloud, clock, sleep
        )
    except BucketError as err:
        lines.append(f"- Not compared: {str(err).rstrip('.')}. The platform run may exist; run the compare by hand.")
        write_report(out_dir, lines, NOT_RUN)
        return NOT_RUN
    except Exception as err:  # the night keeps a record of why, whatever broke
        lines.append(f"- Not compared: the step failed ({type(err).__name__}: {err}). Run the compare by hand.")
        write_report(out_dir, lines, NOT_RUN)
        return NOT_RUN


def _compare_with_platform(
    lines: list[str],
    job_prefix: str,
    platform_job: str,
    session_artifacts: Path,
    out_dir: Path,
    window_seconds: float,
    wait_seconds: float,
    gcloud: Gcloud,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> str:
    """The rest of compare_night, once the session run has a case to compare."""
    build = same_night_build(gcloud, job_prefix, clock(), window_seconds)
    if build is None:
        lines.append(
            f"- Run A (platform): no build of `{platform_job}` started in the last "
            f"{window_seconds / SECONDS_PER_HOUR:g} hours, so there is nothing to compare with."
        )
        write_report(out_dir, lines, NOT_RUN)
        return NOT_RUN
    build_prefix = f"{job_prefix}/{build}"
    finished = wait_finished(gcloud, build_prefix, wait_seconds, clock, sleep)
    if finished is None:
        lines.append(
            f"- Run A (platform): `{platform_job}` build {build} had not finished after "
            f"{wait_seconds / SECONDS_PER_MINUTE:g} minutes; run the compare by hand once it has."
        )
        write_report(out_dir, lines, NOT_RUN)
        return NOT_RUN
    with tempfile.TemporaryDirectory() as tmp:
        run_a, missing = fetch_run(gcloud, build_prefix, Path(tmp, build), sleep)
        commit_a, commit_b = ab.run_commit(run_a), ab.run_commit(session_artifacts)
        lines.append(
            f"- Run A (platform): `{platform_job}` build {build}, result {finished.get(FINISHED_RESULT_KEY, UNKNOWN_RESULT)}, "
            f"commit {ab.short_commit(commit_a)}"
        )
        if not any(run_a.glob(ab.CASE_GLOB)):
            lines.append(f"- Run A has no {ab.CASE_GLOB} hand-off: the platform run graded no case, so there is nothing to compare with.")
            write_report(out_dir, lines, NOT_RUN)
            return NOT_RUN
        if ab.NOT_RECORDED not in (commit_a, commit_b) and commit_a != commit_b:
            lines.append("- Note: the two runs graded different commits.")
        if missing:
            lines.append(f"- Note: run A is without {', '.join(missing)}.")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = ab.main([str(run_a), str(session_artifacts)])
    lines += ["", out.getvalue().rstrip()]
    if err.getvalue().strip():
        lines += ["", err.getvalue().rstrip()]
    write_report(out_dir, lines, str(code))
    return str(code)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--platform-job", required=True, help="the Prow job that ran the same cases on the platform front door")
    parser.add_argument("--session-artifacts", required=True, type=Path, help="this session run's artifact directory")
    parser.add_argument("--out-dir", required=True, type=Path, help="where report.md and exit-code.txt go")
    parser.add_argument("--logs-prefix", default=DEFAULT_LOGS_PREFIX, help="the log bucket folder that holds one folder per job")
    parser.add_argument("--window-hours", type=float, default=DEFAULT_WINDOW_HOURS)
    parser.add_argument(
        "--wait-minutes",
        type=float,
        default=DEFAULT_WAIT_MINUTES,
        help="what the caller has left for the wait; capped at the default, and zero or less reads once and does not wait",
    )
    try:
        args = parser.parse_args(argv)
    except SystemExit as err:
        return USAGE_EXIT if err.code else 0
    result = compare_night(
        logs_prefix=args.logs_prefix,
        platform_job=args.platform_job,
        session_artifacts=args.session_artifacts,
        out_dir=args.out_dir,
        window_seconds=args.window_hours * SECONDS_PER_HOUR,
        wait_seconds=max(0.0, min(args.wait_minutes, DEFAULT_WAIT_MINUTES)) * SECONDS_PER_MINUTE,
        gcloud=run_gcloud,
        clock=time.time,
        sleep=time.sleep,
    )
    print(f"front-door A/B: compare exit code {result}; report in {args.out_dir / REPORT_FILE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
