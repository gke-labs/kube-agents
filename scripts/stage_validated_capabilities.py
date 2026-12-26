#!/usr/bin/env python3
"""Stage the Validated Capabilities list for the docs site's page.

The site's Validated Capabilities page shows the list the newest GA release carries
(validated-capabilities.json in its assets), with each case's name from its task file. A release
whose list is missing (the lane's publish job was red that week) or malformed is passed over for the
newest one that has a list, and the page names that release; a list that fails to download fails the
run. This script finds that release through the GitHub API (`gh`), reads its list, and writes the
page's data file. With no release carrying a list yet, it
writes a file that says so, and the page says so too.

    stage_validated_capabilities.py --repo OWNER/NAME --out PATH [--tasks-dir DIR]
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import subprocess
import sys

import yaml

# The asset a release carries and the list's keys (scripts/eval_dashboard/validated_capabilities_list.py).
LIST_ASSET = "validated-capabilities.json"
SCHEMA_VERSION = 1
KEY_SCHEMA = "schema"
KEY_RELEASE = "release"
KEY_GRADED_RELEASE = "graded_release"
KEY_CASES = "cases"
# A GA release tag; release candidates are not GitHub releases here.
GA_TAG_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
CASE_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
# The page's data file.
OUT_FOUND = "found"
OUT_CARRIED_BY = "carried_by"
OUT_GRADED_RELEASE = "graded_release"
OUT_CASES = "cases"
OUT_ID = "id"
OUT_NAME = "name"
OUTPUT_INDENT = 2
REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
TASKS_DIR = REPO_ROOT / "bench" / "tasks"
TASK_FILE = "task.yaml"
TASK_KEY_NAME = "name"
# A listing or download of one release's assets takes seconds.
GH_TIMEOUT_SECONDS = 60


def _gh(args: list[str], runner) -> str:
    try:
        proc = runner(["gh", *args], capture_output=True, text=True, timeout=GH_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"gh {' '.join(args)} failed: {exc}") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed: {(proc.stderr or '').strip() or f'exit {proc.returncode}'}")
    return proc.stdout


def _ga_releases_newest_first(repo: str, runner) -> list[dict]:
    """Published, non-draft, non-prerelease GA releases, newest version first, with their asset names."""
    out = _gh(["api", "--paginate", f"repos/{repo}/releases?per_page=100", "--jq",
               ".[] | select((.draft | not) and (.prerelease | not)) | {tag: .tag_name, assets: [.assets[].name]}"], runner)
    releases = [json.loads(line) for line in out.splitlines() if line.strip()]
    ga = [r for r in releases if GA_TAG_RE.fullmatch(r.get("tag", ""))]
    return sorted(ga, key=lambda r: tuple(int(part) for part in r["tag"].split(".")), reverse=True)


def _carried_list(repo: str, tag: str, runner):
    return json.loads(_gh(["release", "download", tag, "--repo", repo, "--pattern", LIST_ASSET, "--output", "-"], runner))


def _cases(listed, tag: str) -> tuple[str, list[str]]:
    """The graded release and case ids of a carried list; ValueError when it is not one."""
    # bool is an int, and JSON true would equal schema 1.
    schema = listed.get(KEY_SCHEMA) if isinstance(listed, dict) else None
    if isinstance(schema, bool) or schema != SCHEMA_VERSION or listed.get(KEY_RELEASE) != tag:
        raise ValueError(f"the list release {tag} carries is not a schema {SCHEMA_VERSION} list for {tag}")
    graded = listed.get(KEY_GRADED_RELEASE)
    cases = listed.get(KEY_CASES)
    if not isinstance(graded, str) or not graded:
        raise ValueError(f"the list release {tag} carries names no graded release")
    if not isinstance(cases, list) or not all(isinstance(case, str) and CASE_ID_RE.fullmatch(case) for case in cases):
        raise ValueError(f"the list release {tag} carries has no list of case ids")
    if len(set(cases)) != len(cases):
        raise ValueError(f"the list release {tag} carries names a case twice")
    return graded, cases


def _case_name(case: str, tasks_dir: pathlib.Path) -> str:
    """The case's name from its task file, or its id when the task file is gone or names none."""
    try:
        task = yaml.safe_load((tasks_dir / case / TASK_FILE).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return case
    name = task.get(TASK_KEY_NAME) if isinstance(task, dict) else None
    return name.strip() if isinstance(name, str) and name.strip() else case


def stage(repo: str, out: pathlib.Path, tasks_dir: pathlib.Path = TASKS_DIR, runner=subprocess.run) -> dict:
    """Write the page's data file and return it."""
    data = {OUT_FOUND: False}
    for release in _ga_releases_newest_first(repo, runner):
        if LIST_ASSET not in release["assets"]:
            continue
        # A download that fails raises: passing over it would stage an older release's list as current.
        try:
            graded, cases = _cases(_carried_list(repo, release["tag"], runner), release["tag"])
        except ValueError as exc:
            print(f"warning: {exc}; trying an older release", file=sys.stderr)
            continue
        data = {
            OUT_FOUND: True,
            OUT_CARRIED_BY: release["tag"],
            OUT_GRADED_RELEASE: graded,
            OUT_CASES: [{OUT_ID: case, OUT_NAME: _case_name(case, tasks_dir)} for case in sorted(cases)],
        }
        break
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=OUTPUT_INDENT) + "\n", encoding="utf-8")
    return data


def main(argv=None, runner=subprocess.run) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--repo", required=True, help="OWNER/NAME of the repository whose releases to read")
    parser.add_argument("--out", required=True, type=pathlib.Path, help="the page's data file")
    parser.add_argument("--tasks-dir", type=pathlib.Path, default=TASKS_DIR, help="where the cases' task files are")
    args = parser.parse_args(argv)
    try:
        data = stage(args.repo, args.out, args.tasks_dir, runner)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if data[OUT_FOUND]:
        print(f"staged the list {data[OUT_CARRIED_BY]} carries (graded on {data[OUT_GRADED_RELEASE]}): {len(data[OUT_CASES])} cases")
    else:
        print("no published release carries a Validated Capabilities list yet")
    return 0


if __name__ == "__main__":
    sys.exit(main())
