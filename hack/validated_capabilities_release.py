#!/usr/bin/env python3
"""Which release a Validated Capabilities lane build grades, and whether it runs.

The lane's jobs (ci-kube-agents-validated-capabilities-<N> in oss-test-infra)
grade the whole suite on Saturday; Sunday's build is the backup for the same
job's Saturday build. It grades Saturday's release, not the newest GA (a GA
cut between the two would otherwise start a window nobody asked for), and it
does not run at all when Saturday's build already graded that release to a
verdict, red or green (a verdict that graded nothing, every repetition lost to
infrastructure, does not count). It skips only when that Saturday build is the
job's latest build before this one and ran to its end: a later build (a Rerun),
whatever its result, is what the CI health watch reads, and a skip naming the
older build would hide it. Any other day, a build (a Rerun) grades the newest GA.

    validated_capabilities_release.py --newest-ga TAG --job JOB --build BUILD

prints one line, `grade <tag>` or `skip <tag> <saturday-build>`, and exits 0.
A read that fails counts as absent, so an unreadable bucket grades rather
than skips.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

# The bucket the lane's builds log to, beside the nightlies.
LOGS_ROOT = "gs://kube-agents-evals-nightly-logs/logs"
STARTED = "started.json"
STARTED_KEY_TIMESTAMP = "timestamp"
# Written by the job before its lease; `release` is the GA tag it grades.
RELEASE_ARTIFACT = "artifacts/release-under-test.json"
RELEASE_KEY = "release"
# Written by hack/ci-eval-pr.sh at its suite step, red or green; a run the
# deadline cut writes a partial one instead (bench-gate suite --partial).
VERDICT_ARTIFACT = "artifacts/eval-verdict.json"
# Prow's finished.json: a build that ran to its end, red or green; an aborted
# build's artifacts may be partial.
FINISHED = "finished.json"
FINISHED_KEY_RESULT = "result"
FINISHED_COMPLETED = frozenset({"SUCCESS", "FAILURE"})
VERDICT_KEY_PARTIAL = "partial"
# bench-gate's suite outcome when every repetition was lost to infrastructure
# (scoring.SUITE_OUTCOME_NOT_EVALUATED): a full verdict that graded nothing.
VERDICT_KEY_OUTCOME = "outcome"
VERDICT_NOT_EVALUATED = "not_evaluated"
# datetime.weekday(): Monday is 0.
SUNDAY = 6
ACTION_GRADE = "grade"
ACTION_SKIP = "skip"
_BUILD_DIR = re.compile(r"/(\d+)/$")
# A gsutil call that hangs counts as a failed read, not a wait to the job's
# deadline.
GSUTIL_TIMEOUT_SECONDS = 60


def _gsutil_ls(prefix: str) -> list[str]:
    try:
        result = subprocess.run(["gsutil", "ls", prefix], capture_output=True, check=False, timeout=GSUTIL_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as err:
        print(f"WARNING: gsutil ls {prefix} failed ({err}); counted as absent", file=sys.stderr)
        return []
    return result.stdout.decode(errors="replace").splitlines() if result.returncode == 0 else []


def _gsutil_cat(url: str) -> str | None:
    try:
        result = subprocess.run(["gsutil", "cat", url], capture_output=True, check=False, timeout=GSUTIL_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as err:
        print(f"WARNING: gsutil cat {url} failed ({err}); counted as absent", file=sys.stderr)
        return None
    return result.stdout.decode(errors="replace") if result.returncode == 0 else None


def _json_object(text: str | None) -> dict | None:
    if text is None:
        return None
    try:
        doc = json.loads(text)
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def _started_at(doc: dict | None) -> datetime | None:
    stamp = (doc or {}).get(STARTED_KEY_TIMESTAMP)
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(stamp, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def decide(newest_ga, job, build, now, *, logs_root=LOGS_ROOT, ls=None, cat=None) -> tuple:
    """("grade", tag) or ("skip", tag, saturday_build); see the module docstring."""
    if now.astimezone(timezone.utc).weekday() != SUNDAY:
        return (ACTION_GRADE, newest_ga)
    ls = ls or _gsutil_ls
    cat = cat or _gsutil_cat
    saturday = (now.astimezone(timezone.utc) - timedelta(days=1)).date()
    job_root = f"{logs_root}/{job}"
    # Prow build ids grow with time: walk them newest first and stop at the
    # first build that started before Saturday, so the history is not read.
    names = {m.group(1) for m in map(_BUILD_DIR.search, ls(f"{job_root}/")) if m}
    saturday_builds = []
    newest_other = None
    for name in sorted(names - {str(build)}, key=int, reverse=True):
        # Every listed build counts toward "the newest", readable or not: a newer
        # build whose started.json cannot be read makes Sunday grade, the safe side.
        newest_other = newest_other or name
        started = _started_at(_json_object(cat(f"{job_root}/{name}/{STARTED}")))
        if started is None:
            continue
        if started.date() < saturday:
            break
        if started.date() == saturday:
            saturday_builds.append((started, name))
    releases = {}
    for _, name in saturday_builds:
        release = (_json_object(cat(f"{job_root}/{name}/{RELEASE_ARTIFACT}")) or {}).get(RELEASE_KEY)
        if isinstance(release, str) and release:
            releases[name] = release
    latest = [name for _, name in sorted(saturday_builds, reverse=True) if name in releases]
    if not latest:
        return (ACTION_GRADE, newest_ga)
    release = releases[latest[0]]
    # Only the job's latest build before this one may be skipped over: the CI
    # health watch follows the skip marker to the build it names, so naming an
    # older one would hide whatever ran after it.
    name = latest[0]
    if name != newest_other:
        return (ACTION_GRADE, release)
    finished = _json_object(cat(f"{job_root}/{name}/{FINISHED}"))
    verdict = _json_object(cat(f"{job_root}/{name}/{VERDICT_ARTIFACT}"))
    if (
        finished is not None
        and finished.get(FINISHED_KEY_RESULT) in FINISHED_COMPLETED
        and verdict is not None
        and verdict.get(VERDICT_KEY_PARTIAL) is not True
        and verdict.get(VERDICT_KEY_OUTCOME) != VERDICT_NOT_EVALUATED
    ):
        return (ACTION_SKIP, release, name)
    return (ACTION_GRADE, release)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--newest-ga", required=True)
    parser.add_argument("--job", required=True)
    parser.add_argument("--build", required=True)
    parser.add_argument("--logs-root", default=LOGS_ROOT)
    parser.add_argument("--now", type=float, help="epoch seconds; default the current time")
    args = parser.parse_args(argv)
    now = datetime.fromtimestamp(args.now, tz=timezone.utc) if args.now is not None else datetime.now(timezone.utc)
    print(" ".join(decide(args.newest_ga, args.job, args.build, now, logs_root=args.logs_root)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
