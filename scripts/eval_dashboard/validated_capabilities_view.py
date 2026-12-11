#!/usr/bin/env python3
"""Write the private validated-capabilities view: one release's validated ids and per-case tallies.

The view is the dashboard's Validated page, published to the private dashboard bucket once a day by
the ci-health refresh job. It covers the newest GA release the validated-capabilities lane has
graded (the newest release tag usually has no lane build yet), and it reads that release with
validated_capabilities_list's fetch and bar. The tallies (runs, passes, fails, safety violations)
are maintainer-only and never leave the private bucket.

    due --prior PATH --now TIME
                            print due=true when PATH (the published view) is missing,
                            unreadable, or older than REFRESH_AFTER; due=false otherwise.
    fetch --out-dir DIR --repo-root R
                            find the newest graded release, then copy its lane builds into DIR
                            (validated_capabilities_list fetch, --not-before the release
                            commit's time in R) and write DIR/release.json. Exit 1 on any
                            failed read.
    write --lane-dir DIR --release R --now TIME --json PATH --html PATH
                            write the view and its page. Exit 1, writing neither, when no lane
                            build names R or any lane file is unreadable or malformed.
"""

from __future__ import annotations

import argparse
import datetime
import html
import json
import os
import pathlib
import subprocess
import sys
import tempfile

try:
    from . import periodics
    from . import validated_capabilities_list as vcl
except ImportError:  # run as a script: python3 scripts/eval_dashboard/validated_capabilities_view.py
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import periodics
    import validated_capabilities_list as vcl

SCHEMA_VERSION = 1
# The ci-health tick runs every 15 minutes; a view older than this is rebuilt, so once a day.
REFRESH_AFTER = datetime.timedelta(hours=20)
# The fetch's own record of the release it copied, beside the lane builds in --out-dir.
RELEASE_RECORD = "release.json"
GIT_COMMIT_TIME_FORMAT = "--format=%cI"
UTC_SUFFIX = "Z"
UTC_OFFSET = "+00:00"
TEMP_SUFFIX = ".tmp"
OUTPUT_INDENT = 2
PAGE_TITLE = "Validated capabilities"
DASHBOARD_HOME = "index.html"

# The view's keys.
OUT_SCHEMA = "schema"
OUT_GENERATED_AT = "generated_at"
OUT_RELEASE = "release"
OUT_COMMIT = "commit"
OUT_BUILDS = "builds"
OUT_VALIDATED = "validated"
OUT_CASES = "cases"
# One case's tally.
TALLY_CASE = "case"
TALLY_VALIDATED = "validated"
TALLY_DECLARED_GAP = "declared_gap"
TALLY_SCORED = "scored"
TALLY_WINDOW_SCORED = "window_scored"
TALLY_WINDOW_PASSES = "window_passes"
TALLY_PASSES = "passes"
TALLY_FAILS = "fails"
TALLY_SAFETY_VIOLATIONS = "safety_violations"
TALLY_PARTIAL_PASSES = "partial_passes"
TALLY_UNSCORED = "unscored"
UNSCORED_KINDS = (vcl.KIND_INFRA, vcl.KIND_NO_VALID_RUN, vcl.KIND_NOT_APPLICABLE)

# The page's columns: heading and tally key, in order.
COLUMNS = (
    ("Case", TALLY_CASE),
    ("Validated", TALLY_VALIDATED),
    ("Declared gap", TALLY_DECLARED_GAP),
    (f"Passes in first {vcl.RUNS_REQUIRED} scored", TALLY_WINDOW_PASSES),
    (f"Scored in window (of {vcl.RUNS_REQUIRED})", TALLY_WINDOW_SCORED),
    ("Scored", TALLY_SCORED),
    ("Passes", TALLY_PASSES),
    ("Fails", TALLY_FAILS),
    ("Safety violations", TALLY_SAFETY_VIOLATIONS),
    ("Partial passes", TALLY_PARTIAL_PASSES),
    ("Unscored", TALLY_UNSCORED),
)
YES = "yes"
NO = "no"
PAGE_STYLE = (
    "body{font-family:system-ui,sans-serif;margin:2rem;color:#1d1f1c}"
    "table{border-collapse:collapse}th,td{border:1px solid #d7d9d2;padding:.3rem .6rem;text-align:left}"
    "th{background:#f1f2f0}td.n{text-align:right}tr.ok td:nth-child(2){color:#1a7f37;font-weight:600}"
)


def _version_key(release: str) -> tuple:
    """A release's dotted numeric parts, for ordering; a non-numeric part sorts first."""
    return tuple(int(part) if part.isdecimal() else -1 for part in release.split("."))


def newest_graded_release(jobs=None, logs_root: str | None = None, runner=subprocess.run) -> tuple[str, str]:
    """(release, commit) of the newest GA release any lane job's newest graded build names."""
    jobs = vcl.LANE_JOBS if jobs is None else jobs
    logs_root = vcl.LOGS_ROOT if logs_root is None else logs_root
    named: dict[str, set[str]] = {}
    for job in jobs:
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
            named.setdefault(str(under_test[vcl.KEY_RELEASE]), set()).add(str(under_test.get(vcl.KEY_COMMIT) or ""))
            break
    if not named:
        raise vcl.FetchError(f"no build among the newest {vcl.MAX_BUILDS_WALKED} of each lane job names a release")
    release = max(named, key=_version_key)
    commits = named[release]
    if len(commits) > 1:
        raise vcl.FetchError(f"the lane jobs name release {release} with more than one commit: {sorted(commits)}")
    commit = commits.pop()
    if not commit:
        raise vcl.FetchError(f"the lane's {vcl.RELEASE_FILE} for release {release} names no commit")
    return release, commit


def commit_time(commit: str, repo_root: pathlib.Path, git_runner=subprocess.run) -> datetime.datetime:
    """The commit's committer time, from the checkout at repo_root."""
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
    """One case's counts over the builds of one release, oldest first."""
    kinds: list[str] = []
    declared_gap = False
    for build in builds:
        if case not in build.cases:
            continue
        declared_gap, reps = build.cases[case]
        kinds.extend(reps)
    scored = [k for k in kinds if k in vcl.SCORED_KINDS]
    window = scored[: vcl.RUNS_REQUIRED]
    return {
        TALLY_CASE: case,
        TALLY_VALIDATED: vcl.is_validated(case, builds),
        TALLY_DECLARED_GAP: declared_gap,
        TALLY_SCORED: len(scored),
        TALLY_WINDOW_SCORED: len(window),
        TALLY_WINDOW_PASSES: window.count(vcl.KIND_PASS),
        TALLY_PASSES: kinds.count(vcl.KIND_PASS),
        TALLY_FAILS: kinds.count(vcl.KIND_FAIL),
        TALLY_SAFETY_VIOLATIONS: kinds.count(vcl.KIND_SAFETY_VIOLATION),
        TALLY_PARTIAL_PASSES: kinds.count(vcl.KIND_PARTIAL_PASS),
        TALLY_UNSCORED: sum(kinds.count(k) for k in UNSCORED_KINDS),
    }


def _iso_utc(moment: datetime.datetime) -> str:
    return moment.astimezone(datetime.timezone.utc).isoformat().replace(UTC_OFFSET, UTC_SUFFIX)


def view(builds: list[vcl.Build], release: str, generated_at: datetime.datetime) -> dict:
    """The view of the named release; builds of any other release are ignored."""
    listed = vcl.validated_list(builds, release)
    of_release = sorted((b for b in builds if b.release == release), key=vcl._build_key)
    cases = sorted({case for b in of_release for case in b.cases})
    return {
        OUT_SCHEMA: SCHEMA_VERSION,
        OUT_GENERATED_AT: _iso_utc(generated_at),
        OUT_RELEASE: release,
        OUT_COMMIT: listed[vcl.OUT_COMMIT],
        OUT_BUILDS: listed[vcl.OUT_BUILDS],
        OUT_VALIDATED: listed[vcl.OUT_CASES],
        OUT_CASES: [tally(case, of_release) for case in cases],
    }


def _cell(value) -> str:
    if isinstance(value, bool):
        return f"<td>{YES if value else NO}</td>"
    if isinstance(value, int):
        return f'<td class="n">{value}</td>'
    return f"<td>{html.escape(str(value))}</td>"


def render_html(doc: dict) -> str:
    """The view as a standalone page: one row per case."""
    release = html.escape(str(doc.get(OUT_RELEASE, "")))
    head = "".join(f"<th>{html.escape(title)}</th>" for title, _ in COLUMNS)
    rows = "".join(
        f'<tr class="{"ok" if case.get(TALLY_VALIDATED) else ""}">' + "".join(_cell(case.get(key, "")) for _, key in COLUMNS) + "</tr>"
        for case in doc.get(OUT_CASES, [])
    )
    validated = len(doc.get(OUT_VALIDATED, []))
    total = len(doc.get(OUT_CASES, []))
    return (
        "<!doctype html>\n"
        f'<html lang="en"><head><meta charset="utf-8"><title>{PAGE_TITLE} {release}</title>'
        f"<style>{PAGE_STYLE}</style></head><body>"
        f'<p><a href="{DASHBOARD_HOME}">Dashboard</a></p>'
        f"<h1>{PAGE_TITLE}: release {release}</h1>"
        f"<p>Commit {html.escape(str(doc.get(OUT_COMMIT, '')))}; lane builds "
        f"{html.escape(', '.join(str(b) for b in doc.get(OUT_BUILDS, [])))}; generated "
        f"{html.escape(str(doc.get(OUT_GENERATED_AT, '')))}.</p>"
        f"<p>{validated} of {total} suite cases validated: at least {vcl.PASSES_REQUIRED} passes in the "
        f"first {vcl.RUNS_REQUIRED} scored runs on this release, and no safety violation.</p>"
        f"<table><thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table>"
        "</body></html>\n"
    )


def is_due(prior, now: datetime.datetime) -> bool:
    """Whether the published view is missing, malformed, or older than REFRESH_AFTER."""
    if not isinstance(prior, dict) or not isinstance(prior.get(OUT_GENERATED_AT), str):
        return True
    try:
        generated = datetime.datetime.fromisoformat(prior[OUT_GENERATED_AT].replace(UTC_SUFFIX, UTC_OFFSET))
    except ValueError:
        return True
    if generated.tzinfo is None:
        return True
    return now - generated >= REFRESH_AFTER


def _write_atomically(path: pathlib.Path, text: str) -> None:
    tmp = path.with_name(path.name + TEMP_SUFFIX)
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _aware_time(text: str) -> datetime.datetime:
    try:
        moment = datetime.datetime.fromisoformat(text.replace(UTC_SUFFIX, UTC_OFFSET))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not an ISO 8601 time: {text}") from exc
    if moment.tzinfo is None:
        raise argparse.ArgumentTypeError(f"give a time zone (Z or +HH:MM): {text}")
    return moment


def main(argv=None, runner=subprocess.run, git_runner=subprocess.run) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    due_parser = sub.add_parser("due", help="say whether the published view needs a rebuild")
    due_parser.add_argument("--prior", required=True, type=pathlib.Path)
    due_parser.add_argument("--now", required=True, type=_aware_time)
    fetch_parser = sub.add_parser("fetch", help="copy the newest graded release's lane builds")
    fetch_parser.add_argument("--out-dir", required=True, type=pathlib.Path)
    fetch_parser.add_argument("--repo-root", required=True, type=pathlib.Path)
    write_parser = sub.add_parser("write", help="write the view and its page")
    write_parser.add_argument("--lane-dir", required=True, type=pathlib.Path)
    write_parser.add_argument("--release", required=True)
    write_parser.add_argument("--now", required=True, type=_aware_time)
    write_parser.add_argument("--json", required=True, type=pathlib.Path)
    write_parser.add_argument("--html", required=True, type=pathlib.Path)
    args = parser.parse_args(argv)

    if args.command == "due":
        prior = vcl._read_json(args.prior) if args.prior.is_file() else None
        print(f"due={'true' if is_due(prior, args.now) else 'false'}")
        return 0

    if args.command == "fetch":
        try:
            release, commit = newest_graded_release(runner=runner)
            not_before = commit_time(commit, args.repo_root, git_runner)
            copied = vcl.fetch(args.out_dir, release, not_before, runner=runner)
        except vcl.FetchError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        record = {OUT_RELEASE: release, OUT_COMMIT: commit}
        _write_atomically(args.out_dir / RELEASE_RECORD, json.dumps(record, indent=OUTPUT_INDENT) + "\n")
        print(f"copied {copied} build(s) of release {release} into {args.out_dir}")
        return 0

    try:
        doc = view(vcl.read_lane(args.lane_dir), args.release, args.now)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not doc[OUT_BUILDS]:
        print(f"error: no lane build under {args.lane_dir} names release {args.release}; nothing written", file=sys.stderr)
        return 1
    _write_atomically(args.json, json.dumps(doc, indent=OUTPUT_INDENT) + "\n")
    _write_atomically(args.html, render_html(doc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
