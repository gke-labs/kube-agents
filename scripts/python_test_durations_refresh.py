#!/usr/bin/env python3
"""Re-record the durations file the Python test sweep is split by, from CI's logs.

    python3 scripts/python_test_durations_refresh.py record <durations-file> <runs> <shards>
    python3 scripts/python_test_durations_refresh.py compare <git-ref> <durations-file> <shards> <workers>   (files on stdin)

`make python-test-durations-refresh` and `make python-test-durations-compare`
run the two. scripts/python_test_shards.py holds the rules both apply; this
script does what that one does not: it calls `gh` and `git`.

`record` downloads the log of every shard job of the last `<runs>` green
`push` runs of `.github/workflows/python-tests.yml` on `main` and writes
`<durations-file>` from them with that script's `record`. It needs a `gh`
token that can read the repository's Actions runs.

Only `push` runs on `main`: a pull request's run and a merge-queue run test a
tree that `main` may never hold, and a file one of them changed takes a time
`main` does not have.

A run counts when it has one green job for each of the `<shards>` shards,
named as the workflow names them. A run from before the workflow had that many
shards does not count. The script reads at most RUN_SCAN_LIMIT green runs,
newest first, to find `<runs>` that count, and fails when none does. It stops
at the first run that does not count after one that did: the runs older than
that one are from before the workflow had that many shards.

A job's log comes from `gh run view --job <id> --log`, the same command that
lists the run's jobs. An empty log, or one with no file's block in it, fails
the script and leaves the durations file as it was.

`compare` prints what that script's `compare` prints, for the durations file
`<git-ref>` holds against `<durations-file>`: each shard's predicted wall
seconds on `<workers>` workers under both, then `refresh=true` or
`refresh=false`. That is the sweep alone: a shard job's step also joins and
reports the coverage. A file with no entry on either side is an error, and
so is a `<workers>` past the other script's MAX_WORKERS. The ref reaches git
after `--end-of-options`: git refuses a ref that starts with `-`, and it
never acts as an option.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import python_test_shards as rules  # noqa: E402  (beside this file, not an installed module)

#: The repository whose runs are read; GH_REPO overrides it, as it does for gh.
DEFAULT_REPOSITORY = "gke-labs/kube-agents"
REPOSITORY_ENV = "GH_REPO"
WORKFLOW = "python-tests.yml"
BRANCH = "main"
EVENT = "push"
GREEN = "success"
#: How many green runs the script reads to find the ones that count. A run
#: that does not count costs one request, so this bounds the requests.
RUN_SCAN_LIMIT = 30
#: A shard job's name: `name:` of the `test-shard` job in python-tests.yml.
SHARD_JOB_RE = re.compile(r"Run Python Unit Tests \(shard ([1-9][0-9]*)/([1-9][0-9]*)\)")
#: `<runs>` and `<shards>`: a count without a leading zero.
COUNT_RE = rules.COUNT_RE
GH = "gh"
GIT = "git"
#: One gh or git call; a shard's log is a few megabytes.
CALL_TIMEOUT_SECONDS = 300
#: The durations file's path in the repository, for `git show <ref>:<path>`.
DURATIONS_REPO_PATH = "scripts/python_test_durations.tsv"
#: What follows this is a revision to git, never an option (git 2.24 and later).
END_OF_OPTIONS = "--end-of-options"
USAGE = (
    "usage: python_test_durations_refresh.py record <durations-file> <runs> <shards>\n"
    "       python_test_durations_refresh.py compare <git-ref> <durations-file> <shards> <workers>"
    "   (files on stdin)"
)
RECORD = "record"
COMPARE = "compare"
EXIT_USAGE = 2
EXIT_FAILED = 1


class RefreshError(Exception):
    """A gh or git call failed, or no run counts; the message says which."""


def call(*argv: str) -> str:
    """The stdout of one gh or git call."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=CALL_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RefreshError(f"{' '.join(argv)}: {error}") from error
    if done.returncode != 0:
        raise RefreshError(f"{' '.join(argv)} exited {done.returncode}: {done.stderr.strip()}")
    return done.stdout


def gh(*args: str) -> str:
    return call(GH, *args)


def green_runs(repository: str) -> list[int]:
    """The ids of the green push runs on main, newest first."""
    listed = gh(
        "run", "list", "--repo", repository,
        "--workflow", WORKFLOW,
        "--branch", BRANCH,
        "--event", EVENT,
        "--status", GREEN,
        "--limit", str(RUN_SCAN_LIMIT),
        "--json", "databaseId",
    )  # fmt: skip
    return [run["databaseId"] for run in json.loads(listed)]


def shard_jobs(jobs: list[dict], shards: int) -> dict[int, int] | None:
    """The job id of each shard, or None when the run does not count."""
    found: dict[int, int] = {}
    for job in jobs:
        match = SHARD_JOB_RE.fullmatch(job.get("name", ""))
        if not match or int(match[2]) != shards or job.get("conclusion") != GREEN:
            continue
        found[int(match[1])] = job["databaseId"]
    return found if sorted(found) == list(range(1, shards + 1)) else None


def download(runs: int, shards: int, repository: str) -> list[str]:
    """The text of each shard log of the last `runs` runs that count."""
    if runs > RUN_SCAN_LIMIT:
        raise RefreshError(f"{runs} runs asked for; the script reads at most {RUN_SCAN_LIMIT} green runs")
    # The runs are chosen before a log is downloaded: a log is a few
    # megabytes, and with too few runs that count none of them is used.
    chosen: list[tuple[int, dict[int, int]]] = []
    for run in green_runs(repository):
        if len(chosen) == runs:
            break
        jobs = json.loads(gh("run", "view", str(run), "--repo", repository, "--json", "jobs"))["jobs"]
        found = shard_jobs(jobs, shards)
        if found is None:
            print(f"run {run}: not one green job for each of {shards} shards; left out", file=sys.stderr)
            if chosen:
                break
            continue
        chosen.append((run, found))
    if not chosen:
        raise RefreshError(
            f"no green {EVENT} run of {WORKFLOW} on {BRANCH} with {shards} shards in the last {RUN_SCAN_LIMIT}"
        )
    if len(chosen) < runs:
        # A file from fewer runs than asked for carries more of one run's
        # noise than the margin allows for, so it is not written.
        raise RefreshError(
            f"{len(chosen)} of the {runs} runs asked for have one green job for each of {shards} shards; "
            f"ask for {len(chosen)} to record from what there is"
        )
    logs: list[str] = []
    for run, found in chosen:
        for shard, job in sorted(found.items()):
            text = gh("run", "view", str(run), "--repo", repository, "--job", str(job), "--log")
            if not rules.read_log(text):
                raise RefreshError(f"run {run}: the log of shard {shard} (job {job}) has no file's block")
            logs.append(text)
        print(f"run {run}: read {shards} shard logs", file=sys.stderr)
    return logs


def record(durations: Path, runs: int, shards: int, repository: str) -> None:
    """Write `durations` from the downloaded logs, by the other script's `record`."""
    rules.write_durations(durations, download(runs, shards, repository))


def compare(ref: str, durations: Path, shards: int, workers: int, files: list[str]) -> str:
    """The other script's `compare` report, for the file `ref` holds against `durations`."""
    if not files:
        # No file gives every shard no seconds, and that reads as no refresh.
        raise RefreshError("no test file on stdin")
    if not durations.is_file():
        # `read_durations` takes a missing file as an empty record, which
        # here would be an answer about nothing.
        raise RefreshError(f"no durations file at {durations}")
    shown = call(GIT, "-C", str(rules.REPO_ROOT), "show", END_OF_OPTIONS, f"{ref}:{DURATIONS_REPO_PATH}")
    current, refreshed = rules.parse_durations(shown), rules.read_durations(durations)
    # A file with no entry weighs every test file alike, and the answer is `refresh=false`.
    if not current:
        raise RefreshError(f"no entry in {DURATIONS_REPO_PATH} at {ref}")
    if not refreshed:
        raise RefreshError(f"no entry in the durations file at {durations}")
    return rules.compare_report(*rules.compare(files, current, refreshed, shards, workers), workers)


def main(argv: list[str]) -> int:
    recording = len(argv) == 4 and argv[0] == RECORD and all(COUNT_RE.fullmatch(word) for word in argv[2:4])
    comparing = (
        len(argv) == 5
        and argv[0] == COMPARE
        and all(COUNT_RE.fullmatch(word) for word in argv[3:5])
        and int(argv[4]) <= rules.MAX_WORKERS
    )
    if not recording and not comparing:
        print(USAGE, file=sys.stderr)
        return EXIT_USAGE
    try:
        if recording:
            repository = os.environ.get(REPOSITORY_ENV) or DEFAULT_REPOSITORY
            record(Path(argv[1]), int(argv[2]), int(argv[3]), repository)
        else:
            print(compare(argv[1], Path(argv[2]), int(argv[3]), int(argv[4]), sys.stdin.read().split()))
    except (RefreshError, ValueError, KeyError) as error:
        print(f"python_test_durations_refresh.py: {error}", file=sys.stderr)
        return EXIT_FAILED
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
