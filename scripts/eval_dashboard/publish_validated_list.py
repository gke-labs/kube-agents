#!/usr/bin/env python3
"""Publish validated-capabilities.json: the lane writes it, the next release carries it.

    publish --out PATH [--repo-root DIR]
        The lane's publish periodic runs this after the weekend window. It finds the newest release
        the lane jobs' newest builds name, copies every lane build of that release
        (validated_capabilities_list fetch, from the release's commit time), and writes the list for
        it (validated_capabilities_list write) to PATH, the job's artifacts directory. It writes
        nothing, and exits 1, until every lane job's newest build that names a release names that
        one, since a job yet to grade it would drop its cases from the list; on everything fetch or
        write refuses: a lane build of the release still running or that began grading and did not
        finish, a failed read, a malformed release or commit; while a job's newest build of the release
        evaluated no case (its suite verdict is not_evaluated) until a newer build of it grades; and on
        a validated case id the carry would refuse. A release with a lane build that began grading and
        did not finish gets no list: grade a new release string instead (tag the same commit, point the
        lane jobs' release input at it, and Rerun all six on a weekday).

    carry --release R --commit C --out PATH
        The release-publish workflow runs this before it signs a release's assets. A release's signed
        checksums.txt is fixed when it is published, so a list added later to the release it grades
        would not be covered by it; each release instead
        carries the newest list the publish periodic wrote, re-stamped with its own release and
        commit and keeping the graded release. It reads the newest successful publish build, checks
        the list's shape, and writes the carried list to PATH. It writes nothing, and exits 1, when no
        successful publish build within MAX_BUILDS_WALKED has a list, or the list, R or C is
        malformed.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import subprocess
import sys
import tempfile

try:
    from . import periodics
    from . import validated_capabilities as vc
    from . import validated_capabilities_list as vcl
except ImportError:  # run as a script: python3 scripts/eval_dashboard/publish_validated_list.py
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import periodics
    import validated_capabilities as vc
    import validated_capabilities_list as vcl

# The lane copy's directory inside the scratch directory; fetch wants one that does not exist yet.
LANE_COPY_DIR = "lane"
REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
# The publish periodic (oss-test-infra) and the file it leaves in its artifacts.
PUBLISH_JOB = periodics.VALIDATED_CAPABILITIES_PUBLISH_JOB
LIST_FILE = "validated-capabilities.json"
# A case id: its bench/tasks directory name. The site's staging (scripts/stage_validated_capabilities.py)
# holds a list to the same rule, so a list carried into a release is one the site can show.
CASE_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
# The publish build a carry reads: one Prow recorded as passed.
PUBLISHED_RESULT = "SUCCESS"
# The suite verdict's outcome when the run graded no case, as hack/validated_capabilities_release.py names it
# (hack/ is not importable from here; scripts/test_eval_dashboard_publish_validated_list.py pins the copy).
VERDICT_KEY_OUTCOME = "outcome"
VERDICT_NOT_EVALUATED = "not_evaluated"
# A release tag's parts, for ordering: X.Y.Z, then a release candidate before its GA.
RELEASE_PARTS_RE = re.compile(r"([0-9]+)\.([0-9]+)\.([0-9]+)(?:-rc\.([0-9]+))?")


def publish(out: pathlib.Path, repo_root: pathlib.Path = REPO_ROOT, runner=subprocess.run, git_runner=subprocess.run) -> int:
    """Write the list for the newest graded release to `out`; returns the exit code."""
    try:
        release, commit = vc.newest_graded_release(runner=runner)
        _require_every_job_graded(release, vc.releases_by_job(runner=runner))
        # The commit comes from the lane's bucket; checked before git reads it as an argument.
        if not vcl.FULL_COMMIT_RE.fullmatch(commit):
            raise vcl.FetchError(f"the lane's release {release} names no full commit id: {commit!r}")
        not_before = vc.commit_time(commit, repo_root, git_runner)
    except vcl.FetchError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    with tempfile.TemporaryDirectory() as scratch:
        lane_dir = pathlib.Path(scratch) / LANE_COPY_DIR
        staged = pathlib.Path(scratch) / LIST_FILE
        try:
            vcl.fetch(lane_dir, release, not_before, runner=runner)
            _require_newest_builds_evaluated(lane_dir, release)
        except vcl.FetchError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        code = vcl.main(["write", "--lane-dir", str(lane_dir), "--release", release, "--out", str(staged)], runner=runner)
        if code != 0:
            return code
        # The list a carry would refuse goes red here, where CI health sees it, not at the next release's packaging.
        # It is checked in the scratch directory, so a refusal leaves whatever is at `out` as it was.
        try:
            text = staged.read_text(encoding="utf-8")
            _graded(json.loads(text))
        except (OSError, ValueError) as exc:
            print(f"error: {exc}; nothing written", file=sys.stderr)
            return 1
        vcl._write_atomically(out, text)
    return 0


def _require_every_job_graded(release: str, named: dict[str, tuple[str, str] | None]) -> None:
    """FetchError unless every lane job's newest release-bearing build names `release`.

    A job yet to grade it holds none of its runs, so no case it runs could reach the bar: the list
    would be short, or empty, while it looks complete.
    """
    behind = [f"{job} (names {found[0] if found else 'none'})" for job, found in named.items() if not found or found[0] != release]
    if behind:
        raise vcl.FetchError(f"release {release} is not graded by every lane job yet; wait for or Rerun: {', '.join(behind)}")


def _require_newest_builds_evaluated(lane_dir: pathlib.Path, release: str) -> None:
    """FetchError when a lane job's newest build of the release graded no case.

    Its cases would count only that job's older runs, so the list would be short while it looks
    complete. A newer build of the release that grades them clears it.
    """
    for job_dir in sorted(p for p in lane_dir.iterdir() if p.is_dir()):
        newest = max((p for p in job_dir.iterdir() if p.is_dir()), key=lambda p: int(p.name), default=None)
        if newest is None:
            continue
        verdict = vcl._read_json(newest / vcl.VERDICT_FILE)
        if isinstance(verdict, dict) and verdict.get(VERDICT_KEY_OUTCOME) == VERDICT_NOT_EVALUATED:
            raise vcl.FetchError(f"build {newest.name} of {job_dir.name}, its newest of release {release}, evaluated no case; a newer build of {release} that grades its cases clears it")


def _release_order(release: str) -> tuple[int, int, int, int, int]:
    """A key that orders release tags: by version, and X.Y.Z-rc.N before X.Y.Z."""
    major, minor, patch, rc = RELEASE_PARTS_RE.fullmatch(release).groups()
    return (int(major), int(minor), int(patch), 0 if rc is not None else 1, int(rc or 0))


def _published_list(scratch: pathlib.Path, logs_root: str, runner) -> dict:
    """The list in the newest publish build that passed; FetchError when none within the walk has one."""
    for walked, build in enumerate(vcl._builds_newest_first(PUBLISH_JOB, logs_root, runner)):
        if walked >= vcl.MAX_BUILDS_WALKED:
            break
        build_names = vcl._names_under(f"{logs_root}/{PUBLISH_JOB}/{build}/", runner)
        if periodics.FINISHED not in build_names:
            continue
        dest = scratch / build
        dest.mkdir()
        proc = vcl._gcloud(["cp", f"{logs_root}/{PUBLISH_JOB}/{build}/{periodics.FINISHED}", str(dest)], runner)
        if proc.returncode != 0:
            raise vcl.FetchError(f"could not copy {periodics.FINISHED} of build {build} of {PUBLISH_JOB}: {vcl._first_error_line(proc)}")
        if vcl._read_object(dest / periodics.FINISHED).get(periodics.KEY_RESULT) != PUBLISHED_RESULT:
            continue
        source = f"{logs_root}/{PUBLISH_JOB}/{build}/{periodics.ARTIFACTS_DIR}"
        if LIST_FILE not in vcl._names_under(f"{source}/", runner):
            continue
        proc = vcl._gcloud(["cp", f"{source}/{LIST_FILE}", str(dest)], runner)
        if proc.returncode != 0:
            raise vcl.FetchError(f"could not copy {LIST_FILE} of build {build} of {PUBLISH_JOB}: {vcl._first_error_line(proc)}")
        return vcl._read_json(dest / LIST_FILE)
    raise vcl.FetchError(f"no passed build among the newest {vcl.MAX_BUILDS_WALKED} of {PUBLISH_JOB} has {LIST_FILE}")


def _graded(listed) -> tuple[str, list[str]]:
    """The graded release and cases of a list the publish periodic wrote; ValueError when it is not one."""
    # bool is an int, and JSON true would equal schema 1.
    schema = listed.get(vcl.OUT_SCHEMA) if isinstance(listed, dict) else None
    if isinstance(schema, bool) or schema != vcl.SCHEMA_VERSION:
        raise ValueError(f"the published list is not a schema {vcl.SCHEMA_VERSION} list")
    release = listed.get(vcl.OUT_RELEASE)
    if not isinstance(release, str) or not vcl.RELEASE_RE.fullmatch(release) or listed.get(vcl.OUT_GRADED_RELEASE) != release:
        raise ValueError(f"the published list names no release graded on itself: {release!r}")
    cases = listed.get(vcl.OUT_CASES)
    if not isinstance(cases, list):
        raise ValueError(f"the published list for {release} has no list of case ids")
    bad = [case for case in cases if not (isinstance(case, str) and CASE_ID_RE.fullmatch(case))]
    if bad:
        raise ValueError(f"the list for {release} names case ids a release's carry does not accept ({CASE_ID_RE.pattern}): {bad}")
    if len(set(cases)) != len(cases):
        raise ValueError(f"the published list for {release} names a case twice")
    return release, cases


def carry(release: str, commit: str, out: pathlib.Path, logs_root: str | None = None, runner=subprocess.run) -> int:
    """Write the newest published list, re-stamped for `release` at `commit`, to `out`; returns the exit code."""
    if not vcl.RELEASE_RE.fullmatch(release):
        print(f"error: release {release!r} is not a release tag (X.Y.Z or X.Y.Z-rc.N); nothing written", file=sys.stderr)
        return 1
    if not vcl.FULL_COMMIT_RE.fullmatch(commit):
        print(f"error: commit {commit!r} is not a full 40-character lowercase commit id; nothing written", file=sys.stderr)
        return 1
    logs_root = vcl.LOGS_ROOT if logs_root is None else logs_root
    with tempfile.TemporaryDirectory() as scratch:
        try:
            graded, cases = _graded(_published_list(pathlib.Path(scratch), logs_root, runner))
        except (vcl.FetchError, ValueError) as exc:
            print(f"error: {exc}; nothing written", file=sys.stderr)
            return 1
    # A patch on an older line must not carry a list graded on code it does not contain.
    if _release_order(graded) >= _release_order(release):
        print(f"error: the newest published list was graded on {graded}, not a release before {release}; nothing written", file=sys.stderr)
        return 1
    doc = {
        vcl.OUT_SCHEMA: vcl.SCHEMA_VERSION,
        vcl.OUT_RELEASE: release,
        vcl.OUT_COMMIT: commit,
        vcl.OUT_GRADED_RELEASE: graded,
        vcl.OUT_CASES: sorted(cases),
    }
    vcl._write_atomically(out, json.dumps(doc, indent=vcl.OUTPUT_INDENT) + "\n")
    print(f"carried the list graded on {graded} into {out} for release {release}")
    return 0


def main(argv=None, runner=subprocess.run, git_runner=subprocess.run) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    publish_parser = sub.add_parser("publish", help="write the list for the release the lane graded last")
    publish_parser.add_argument("--out", required=True, type=pathlib.Path, help="the file to write")
    publish_parser.add_argument("--repo-root", type=pathlib.Path, default=REPO_ROOT, help="the checkout that holds the release's commit")
    carry_parser = sub.add_parser("carry", help="re-stamp the newest published list for the release being cut")
    carry_parser.add_argument("--release", required=True, help="the release being cut")
    carry_parser.add_argument("--commit", required=True, help="its commit")
    carry_parser.add_argument("--out", required=True, type=pathlib.Path, help="the file to write")
    args = parser.parse_args(argv)
    if args.command == "publish":
        return publish(args.out, args.repo_root, runner=runner, git_runner=git_runner)
    return carry(args.release, args.commit, args.out, runner=runner)


if __name__ == "__main__":
    sys.exit(main())
