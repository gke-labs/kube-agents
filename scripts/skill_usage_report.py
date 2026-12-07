#!/usr/bin/env python3
"""How often each shipped skill is loaded, read from bench run records.

Hermes puts each skill's name and the first 60 characters of its description in
the startup prompt. The model loads a skill's body with the ``skill_view`` tool,
and the bench records every call a run made in its ``results.json``
(``trajectory``): the delegating turn's own calls, and each worker's calls tagged
with the ``agent`` that made them (``platform``, or ``cluster-<name>`` for a
Cluster Agent). This script counts the ``skill_view`` calls, per skill, against
the catalogue of both shipped skill trees (``agents/platform/skills`` and
``agents/cluster/skills``, read by ``check_prompt_assets.skill_directories``), so
a skill that no run loaded shows as never loaded.

    python3 scripts/skill_usage_report.py DIR [DIR ...] [--json]

Each DIR is searched for ``results.json`` (a local ``devops-bench`` run
directory) and ``results_<case>_rep<N>.json`` (the copies the eval lanes upload
beside their logs, ``hack/ci-eval-pr.sh``). The nightly lanes keep theirs under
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
outside that tree's catalogue (a plugin's skill, a misspelling) is listed under
"outside the shipped trees". The report prints skill names, case ids and counts,
nothing else from the records.

Only Hermes' ``skill_view`` is read. A session pod under Claude Code (``Skill``)
or core-agent (``load_skill``) is not counted.
"""

from __future__ import annotations

import argparse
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

# The trees counted, as ``check_prompt_assets.PROFILES`` names them, and how a
# trajectory entry's ``agent`` tag names each: the platform worker's tag is the
# profile name, a Cluster Agent's is ``cluster-<cluster>``.
PLATFORM_TREE = "platform"
CLUSTER_TREE = "cluster"
SHIPPED_TREES = (PLATFORM_TREE, CLUSTER_TREE)
CLUSTER_AGENT_PREFIX = "cluster-"
# The tree printed for a call no worker tag places: the delegating turn's own.
UNTAGGED_TREE = "router"

# A results file: a local run's, or a lane's per-repetition copy.
RESULTS_FILE = "results.json"
LANE_RESULTS_GLOB = "results_*_rep*.json"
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
    agent = entry.get("agent")
    if not isinstance(agent, str) or not agent:
        return UNTAGGED_TREE
    if agent == PLATFORM_TREE:
        return PLATFORM_TREE
    if agent.startswith(CLUSTER_AGENT_PREFIX):
        return CLUSTER_TREE
    return agent


def skill_args(entry: dict) -> dict | None:
    """The call's arguments as a dict, or None when the pod withheld or cut them."""
    args = entry.get("args")
    if isinstance(args, dict) and set(args) == {CLIPPED_ARGS_KEY} and isinstance(args[CLIPPED_ARGS_KEY], str):
        try:
            args = json.loads(args[CLIPPED_ARGS_KEY])
        except ValueError:
            return None
    return args if isinstance(args, dict) else None


def case_of(record: dict, path: Path) -> str:
    """The case id: the record's ``folder`` (the task directory), else the file's."""
    folder = record.get("folder")
    if isinstance(folder, str) and folder:
        return Path(folder).name
    return path.parent.name


def read(paths: list[Path]) -> Report:
    report = Report()
    for path in paths:
        try:
            records = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            report.skipped_files += 1
            continue
        if not isinstance(records, list):
            report.skipped_files += 1
            continue
        report.files += 1
        for record in records:
            if not isinstance(record, dict) or not isinstance(record.get("trajectory"), list):
                continue
            run = report.runs
            report.runs += 1
            case = case_of(record, path)
            report.cases.add(case)
            listed = False
            entries = [entry for entry in record["trajectory"] if isinstance(entry, dict)]
            report.empty_runs += not entries
            report.runs_without_worker_calls += not any(entry.get("agent") for entry in entries)
            for entry in entries:
                name = entry.get("name")
                if name == SKILLS_LIST_TOOL:
                    listed = True
                if name != SKILL_VIEW_TOOL:
                    continue
                report.skill_view_calls += 1
                args = skill_args(entry)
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
        f" ({summary['skipped_files']} unreadable files skipped)",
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
    for title, rows in (("loaded", summary["loaded"]), ("outside the shipped trees", summary["outside"])):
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
    return {tree: set(skills.get(tree, {})) for tree in SHIPPED_TREES}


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
