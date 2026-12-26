#!/usr/bin/env python3
"""How often each shipped skill is loaded, read from bench run records.

Hermes puts each skill's name and its description, cut to 60 characters (57 and
an ellipsis), in the startup prompt. The model loads a skill's body with the ``skill_view`` tool,
and the bench records every call a run made in its ``results.json``
(``trajectory``): the delegating turn's own calls, and each worker's calls tagged
with the ``agent`` that made them (``platform``, or ``cluster-<name>`` for a
Cluster Agent). This script counts the ``skill_view`` calls, per skill, against
the catalogue of the shipped skill trees (``agents/platform/skills``,
``agents/cluster/skills`` and ``agents/tse/skills``, read by
``check_prompt_assets.skill_directories``, plus ``a2a/persona/platform/skills``,
which the image overlays onto the platform profile), so a skill that no run loaded shows
as never loaded. A call made through Hermes' ``tool_call`` wrapper counts as the
``skill_view`` it wraps.

    python3 scripts/skill_usage_report.py DIR [DIR ...] [--json]

Each DIR is searched for ``results.json`` (a local ``devops-bench`` run
directory) and ``results_<case>_rep<N>.json`` (the copies the eval lanes upload
beside their logs, ``hack/ci-eval-pr.sh``). A ``results.json`` with the same
content as a lane copy is skipped, so a lane's whole ``artifacts/``, which holds
each record under both names, counts each run once. Two lane copies are never
merged: the stand-in records for repetitions that did not run can be identical. The nightly lanes keep theirs under
``gs://kube-agents-evals-nightly-logs/logs/<job>/<build>/artifacts/``; copy a
window of builds first::

    gcloud storage cp "gs://kube-agents-evals-nightly-logs/logs/<job>/<build>/artifacts/results_*.json" DIR/<build>/

A run is one record in a results file. For each skill the report prints the runs
that loaded it, its ``skill_view`` calls (a call with ``file_path`` reads one file
inside the skill and is counted apart as a file view), and the cases that loaded
it; then each tree's skills that no run loaded. The header counts the runs that
recorded no call at all and the runs that recorded no worker's call: a worker's
load cannot show in either, so read "never loaded" against them. A call is counted under the tree
its ``agent`` tag names; a call with no tag (the delegating turn's) or a name
outside that tree's catalogue (an ``agentplugins/`` skill, a misspelling) is
listed under "outside the skill trees". The report prints skill names, case ids and counts,
nothing else from the records.

Only Hermes' ``skill_view`` is read. A session pod under Claude Code (``Skill``)
or core-agent (``load_skill``) is not counted.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_prompt_assets  # noqa: E402

# Hermes' tool names: the one that returns a skill's SKILL.md (or, with
# ``file_path``, one file inside the skill), and the one that lists every
# skill's full description.
SKILL_VIEW_TOOL = "skill_view"
SKILLS_LIST_TOOL = "skills_list"
SKILL_NAME_ARG = "name"
SKILL_FILE_ARG = "file_path"
# A worker call's arguments the pod clipped past parsing arrive as one string.
CLIPPED_ARGS_KEY = "raw"
# Hermes' wrapper for a tool reached by tool search, and its arguments: the
# wrapped tool's name and arguments, or a ``calls`` list of such pairs
# (``bench/kube_agents_bench/verifiers.py``, ``ToolCalledVerifier``).
WRAPPER_TOOL = "tool_call"
WRAPPED_NAME_ARG = "name"
WRAPPED_ARGS_ARG = "arguments"
WRAPPED_CALLS_ARG = "calls"
# The tool names the pod read from a wrapper before it clipped the arguments
# (``bench/kube_agents_bench/worker_trajectory.py``, ``WRAPPED_NAMES_KEY``).
WRAPPED_NAMES_KEY = "wrapped"
# The trajectory entry's and the record's fields this reads.
ENTRY_NAME = "name"
ENTRY_ARGS = "args"
ENTRY_AGENT = "agent"
RECORD_TRAJECTORY = "trajectory"
RECORD_FOLDER = "folder"

# The trees counted, as ``check_prompt_assets.PROFILES`` names them, and how a
# trajectory entry's ``agent`` tag names each: a profile worker's tag is the
# profile name, a Cluster Agent's is ``cluster-<cluster>``. The chat profile
# ships no skills.
PLATFORM_TREE = "platform"
CLUSTER_TREE = "cluster"
TSE_TREE = "tse"
SHIPPED_TREES = (PLATFORM_TREE, CLUSTER_TREE, TSE_TREE)
CLUSTER_AGENT_PREFIX = "cluster-"
# The tree printed for a call no worker tag places: the delegating turn's own.
UNTAGGED_TREE = "router"
# The bus persona's skills, which the image overlays onto the platform profile
# (``/opt/a2a-template/skills`` in ``deploy/docker/Dockerfile``).
A2A_PLATFORM_SKILLS = check_prompt_assets.REPO / "a2a" / "persona" / PLATFORM_TREE / "skills"

# A results file: a local run's, or a lane's per-repetition copy.
RESULTS_FILE = "results.json"
LANE_RESULTS_GLOB = "results_*_rep*.json"
# The case id in a lane copy's name; a stand-in record for a repetition that
# did not run carries no ``folder``, so the name is where its case is.
LANE_RESULTS_RE = re.compile(r"results_(?P<case>.+)_rep\d+\.json")
# What a skill name may look like to be printed: skill directory names, and a
# plugin's ``<plugin>:<skill>``. Anything else the model passed is counted as
# unreadable rather than printed, so the report stays to names.
SKILL_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_:.-]{0,127}")


@dataclass
class SkillCount:
    runs: set[int] = field(default_factory=set)
    calls: int = 0
    file_views: int = 0
    cases: set[str] = field(default_factory=set)


@dataclass
class Report:
    files: int = 0
    skipped_files: int = 0
    duplicate_files: int = 0
    runs: int = 0
    # Runs whose trajectory holds no call, and runs with no worker-tagged call:
    # neither can show a worker's skill load, so a skill missing from them is
    # unobserved rather than unused.
    empty_runs: int = 0
    runs_without_worker_calls: int = 0
    cases: set[str] = field(default_factory=set)
    skill_view_calls: int = 0
    unreadable_calls: int = 0
    skills_list_runs: int = 0
    counts: dict[tuple[str, str], SkillCount] = field(default_factory=lambda: defaultdict(SkillCount))


def record_files(roots: list[Path]) -> list[Path]:
    """Every results file under ``roots``, each once, in path order."""
    found: set[Path] = set()
    for root in roots:
        if root.is_file():
            found.add(root.resolve())
            continue
        for pattern in (RESULTS_FILE, LANE_RESULTS_GLOB):
            found.update(path.resolve() for path in root.rglob(pattern))
    return sorted(found)


def tree_of(entry: dict) -> str:
    agent = entry.get(ENTRY_AGENT)
    if not isinstance(agent, str) or not agent:
        return UNTAGGED_TREE
    if agent == PLATFORM_TREE:
        return PLATFORM_TREE
    if agent.startswith(CLUSTER_AGENT_PREFIX):
        return CLUSTER_TREE
    return agent


def call_args(entry: dict) -> dict | None:
    """The call's arguments as a dict, or None when the pod withheld or cut them."""
    args = entry.get(ENTRY_ARGS)
    if isinstance(args, dict) and set(args) == {CLIPPED_ARGS_KEY} and isinstance(args[CLIPPED_ARGS_KEY], str):
        try:
            args = json.loads(args[CLIPPED_ARGS_KEY])
        except ValueError:
            return None
    return args if isinstance(args, dict) else None


def invoked(entry: dict) -> list[tuple[str, dict | None]]:
    """Each call the entry made, as (tool name, arguments or None when unreadable).

    A direct call is itself. A ``tool_call`` wrapper is the calls it wraps:
    its ``calls`` batch (a list, or one object) or else its own ``name`` and
    ``arguments``, as Hermes runs them. A wrapper whose arguments the pod
    clipped past parsing is the names it recorded under ``wrapped``, each with
    unreadable arguments; that list holds each name once, so a clipped batch
    with two calls to one tool counts as one.
    """
    name = entry.get(ENTRY_NAME)
    if name != WRAPPER_TOOL:
        return [(name, call_args(entry))] if isinstance(name, str) else []
    args = call_args(entry)
    if args is None:
        recorded = entry.get(WRAPPED_NAMES_KEY)
        return [(str(tool), None) for tool in recorded if tool] if isinstance(recorded, list) else []
    calls = args.get(WRAPPED_CALLS_ARG)
    if calls is None:
        batch = [args]
    else:
        batch = [calls] if isinstance(calls, dict) else calls if isinstance(calls, list) else []
    return [
        (call.get(WRAPPED_NAME_ARG), call.get(WRAPPED_ARGS_ARG) if isinstance(call.get(WRAPPED_ARGS_ARG), dict) else None)
        for call in batch
        if isinstance(call, dict) and isinstance(call.get(WRAPPED_NAME_ARG), str)
    ]


def case_of(record: dict, path: Path) -> str:
    """The case id: the record's ``folder`` (the task directory), else the lane
    copy's name, else the run directory's."""
    folder = record.get(RECORD_FOLDER)
    if isinstance(folder, str) and folder:
        return Path(folder).name
    lane = LANE_RESULTS_RE.fullmatch(path.name)
    return lane.group("case") if lane else path.parent.name


def read(paths: list[Path]) -> Report:
    report = Report()
    lane_copies: set[str] = set()
    for path in sorted(paths, key=lambda path: path.name == RESULTS_FILE):
        try:
            text = path.read_bytes()
            records = json.loads(text)
        except (OSError, ValueError):
            report.skipped_files += 1
            continue
        # A lane's artifacts hold each repetition's record twice: the run
        # directory's results.json and its results_<case>_rep<N>.json copy
        # (hack/ci-eval-pr.sh, hack/ci-env.sh collect_bench_results). Lane
        # copies sort first, and a results.json matching one is skipped.
        digest = hashlib.sha256(text).hexdigest()
        if path.name != RESULTS_FILE:
            lane_copies.add(digest)
        elif digest in lane_copies:
            report.duplicate_files += 1
            continue
        if not isinstance(records, list):
            report.skipped_files += 1
            continue
        report.files += 1
        for record in records:
            if not isinstance(record, dict) or not isinstance(record.get(RECORD_TRAJECTORY), list):
                continue
            run = report.runs
            report.runs += 1
            case = case_of(record, path)
            report.cases.add(case)
            listed = False
            entries = [entry for entry in record[RECORD_TRAJECTORY] if isinstance(entry, dict)]
            report.empty_runs += not entries
            report.runs_without_worker_calls += not any(entry.get(ENTRY_AGENT) for entry in entries)
            for entry in entries:
                calls = invoked(entry)
                listed = listed or any(tool == SKILLS_LIST_TOOL for tool, _ in calls)
                for args in (args for tool, args in calls if tool == SKILL_VIEW_TOOL):
                    report.skill_view_calls += 1
                    skill = args.get(SKILL_NAME_ARG) if args else None
                    if not isinstance(skill, str) or SKILL_NAME_RE.fullmatch(skill) is None:
                        report.unreadable_calls += 1
                        continue
                    count = report.counts[(tree_of(entry), skill)]
                    count.runs.add(run)
                    count.calls += 1
                    count.cases.add(case)
                    if args.get(SKILL_FILE_ARG):
                        count.file_views += 1
            report.skills_list_runs += listed
    return report


def summarize(report: Report, catalogue: dict[str, set[str]]) -> dict:
    """The report as plain data: loaded skills, never-loaded skills, the rest."""

    def row(tree: str, skill: str, count: SkillCount) -> dict:
        return {
            "tree": tree,
            "skill": skill,
            "runs": len(count.runs),
            "calls": count.calls,
            "file_views": count.file_views,
            "cases": sorted(count.cases),
        }

    def order(item: tuple[tuple[str, str], SkillCount]) -> tuple:
        (tree, skill), count = item
        return (-len(count.runs), -count.calls, tree, skill)

    loaded, outside = [], []
    for (tree, skill), count in sorted(report.counts.items(), key=order):
        (loaded if skill in catalogue.get(tree, set()) else outside).append(row(tree, skill, count))
    never = {
        tree: sorted(skill for skill in catalogue[tree] if (tree, skill) not in report.counts)
        for tree in SHIPPED_TREES
    }
    return {
        "files": report.files,
        "skipped_files": report.skipped_files,
        "duplicate_files": report.duplicate_files,
        "runs": report.runs,
        "cases": len(report.cases),
        "empty_runs": report.empty_runs,
        "runs_without_worker_calls": report.runs_without_worker_calls,
        "skill_view_calls": report.skill_view_calls,
        "unreadable_calls": report.unreadable_calls,
        "skills_list_runs": report.skills_list_runs,
        "catalogue": {tree: len(catalogue[tree]) for tree in SHIPPED_TREES},
        "loaded": loaded,
        "never_loaded": never,
        "outside": outside,
    }


def render(summary: dict) -> str:
    lines = [
        f"{summary['runs']} runs of {summary['cases']} cases in {summary['files']} files"
        f" ({summary['skipped_files']} unreadable and {summary['duplicate_files']} duplicate files skipped)",
        f"runs with no recorded call: {summary['empty_runs']};"
        f" runs with no worker call: {summary['runs_without_worker_calls']}",
        f"skill_view calls: {summary['skill_view_calls']}"
        f" ({summary['unreadable_calls']} with no readable skill name)",
        f"runs that called {SKILLS_LIST_TOOL}: {summary['skills_list_runs']}",
        "",
    ]
    for tree in SHIPPED_TREES:
        rows = [row for row in summary["loaded"] if row["tree"] == tree]
        lines.append(
            f"{tree}: {len(rows)} of {summary['catalogue'][tree]} skills loaded,"
            f" {len(summary['never_loaded'][tree])} never loaded"
        )
    for title, rows in (("loaded", summary["loaded"]), ("outside the skill trees", summary["outside"])):
        if not rows:
            continue
        lines += ["", f"## {title}", "tree\tskill\truns\tcalls\tfile_views\tcases"]
        lines += [
            f"{row['tree']}\t{row['skill']}\t{row['runs']}\t{row['calls']}\t{row['file_views']}\t{','.join(row['cases'])}"
            for row in rows
        ]
    for tree in SHIPPED_TREES:
        lines += ["", f"## never loaded: {tree}"] + summary["never_loaded"][tree]
    return "\n".join(lines)


def catalogue_of(skills: dict[str, dict[str, Path]]) -> dict[str, set[str]]:
    catalogue = {tree: set(skills.get(tree, {})) for tree in SHIPPED_TREES}
    if A2A_PLATFORM_SKILLS.is_dir():
        catalogue[PLATFORM_TREE] |= {child.name for child in A2A_PLATFORM_SKILLS.iterdir() if child.is_dir()}
    return catalogue


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("roots", nargs="+", type=Path, help="run directories or results files")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    paths = record_files(args.roots)
    if not paths:
        parser.error("no results files under the given paths")
    summary = summarize(read(paths), catalogue_of(check_prompt_assets.skill_directories()))
    print(json.dumps(summary, indent=2) if args.json else render(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
