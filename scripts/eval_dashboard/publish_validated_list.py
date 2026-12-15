#!/usr/bin/env python3
"""Publish validated-capabilities.json for the release the validated-capabilities lane graded last.

The lane's publish periodic runs this after the weekend window. It finds the newest release the lane
jobs' newest builds name, copies every lane build of that release (validated_capabilities_list fetch,
from the release's commit time), and writes the list for it (validated_capabilities_list write) to
--out, normally the job's artifacts directory. The release-publish workflow attaches the newest such
file to the next release it cuts.

It writes nothing, and exits 1, on everything fetch or write refuses: a lane build of the release that
began grading and did not finish, a failed read, a malformed release or commit. A rerun after the build
ends publishes then.

    publish_validated_list.py --out PATH [--repo-root DIR]
"""

from __future__ import annotations

import argparse
import pathlib
import subprocess
import sys
import tempfile

try:
    from . import validated_capabilities as vc
    from . import validated_capabilities_list as vcl
except ImportError:  # run as a script: python3 scripts/eval_dashboard/publish_validated_list.py
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import validated_capabilities as vc
    import validated_capabilities_list as vcl

# The lane copy's directory inside the scratch directory; fetch wants one that does not exist yet.
LANE_COPY_DIR = "lane"
REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


def publish(out: pathlib.Path, repo_root: pathlib.Path = REPO_ROOT, runner=subprocess.run, git_runner=subprocess.run) -> int:
    """Write the list for the newest graded release to `out`; returns the exit code."""
    try:
        release, commit = vc.newest_graded_release(runner=runner)
        not_before = vc.commit_time(commit, repo_root, git_runner)
    except vcl.FetchError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    with tempfile.TemporaryDirectory() as scratch:
        lane_dir = pathlib.Path(scratch) / LANE_COPY_DIR
        try:
            vcl.fetch(lane_dir, release, not_before, runner=runner)
        except vcl.FetchError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        return vcl.main(["write", "--lane-dir", str(lane_dir), "--release", release, "--out", str(out)], runner=runner)


def main(argv=None, runner=subprocess.run, git_runner=subprocess.run) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--out", required=True, type=pathlib.Path, help="the file to write")
    parser.add_argument("--repo-root", type=pathlib.Path, default=REPO_ROOT, help="the checkout that holds the release's commit")
    args = parser.parse_args(argv)
    return publish(args.out, args.repo_root, runner=runner, git_runner=git_runner)


if __name__ == "__main__":
    sys.exit(main())
