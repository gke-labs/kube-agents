#!/usr/bin/env python3
"""Compare each recent canary run of a fleet audit with the live run beside it.

A built-in canary row (for example `compliance-audit-canary`) runs a fleet
audit in shadow beside the live job it may replace. This reads the canary's
AgentSchedule `status.recentRuns`, and for each run asks the install's own
report reader (`report_query.py compare`, in the gateway's agent container) to
compare the ring entry that run's task wrote with the live stream's run nearest
it in time. A run whose task wrote no entry died before `finish`, or never
ran, and is reported as that, never as a match.

Read-only: `kubectl get` and `kubectl exec` of the reader, nothing else.

    scripts/dev/audit_canary_compare.py --context <kube context> \\
        [--schedule compliance-audit-canary] [--against compliance-audit] [--json]

Each slot gets one verdict:

- `match`: no finding is `missed` either way, the canary audited every cluster
  the live run did and covered every check the live run covered on each, and
  both runs state one id scheme. Findings withheld for want of a
  declared-intent search, or declared intended, don't count against it, and
  neither does silence: a canary holding only withheld postures reads clean
  beside a live run that published them. A cluster both runs skipped doesn't
  count as one the canary audited less. The canary's `partial` flag and coverage gaps aren't read: until
  its declared-intent search ships, every canary run is partial.
- `partial-coverage`: nothing `missed`, but the canary audited fewer clusters or
  covered fewer checks than the live run, with or without a finding to show it.
- `differs`: a finding is `missed` one way or the other, one run called a check
  inapplicable on a cluster where the other found something with it, or the
  id schemes differ.
- `no-data`: the live run audited clusters but covered no check on any of
  them (each cluster's `checks_run` and `checks_not_applicable` empty), or the
  reader is too old to say what it covered. Nothing is missed or short then,
  so it would otherwise read as `match`, yet there is nothing to agree with:
  it never counts toward parity (#10249). The reader is the agent image's, so
  until the cluster runs an image whose reader reports the count, every slot
  reads `no-data`: update the image before comparing.
- `died`: the task wrote no entry. `unread`: the comparison couldn't be made
  (no live run in the window, an unreadable store or entry, kubectl failed,
  a live run that audited no cluster, which leaves nothing to compare, or an
  unreadable live entry that may have been the pair).

A posture only the canary withheld (its declared-intent search didn't run, and
the live run has no such finding) is in no group: only the canary's
`postures_withheld` count shows it. Until the canary runs that search, it
withholds every finding of its declarable checks, so this comparison can't see
a canary-only finding on those checks.
- `no-task`, `running`: the run has no task yet, or hasn't ended.

Exit 0 when every ended run was compared, 1 when any was `died`, `unread`,
`no-data` or `no-task`, 2 when the schedule itself could not be read.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Callable

DEFAULT_NAMESPACE = "kubeagents-system"
DEFAULT_SCHEDULE = "compliance-audit-canary"
DEFAULT_AGAINST = "compliance-audit"
SCHEDULE_RESOURCE = "agentschedules.kubeagents.x-k8s.io"
# The agent Service and container the bench reads the report store through
# (bench/kube_agents_bench/onboarding.py DEFAULT_AGENT_SERVICE and
# DEFAULT_AGENT_CONTAINER).
AGENT_TARGET = "svc/platform-agent"
AGENT_CONTAINER = "platform-agent"
# The root-owned image copy of the reader, so a model-edited profile copy
# can't answer (bench/kube_agents_bench/shadow_run.py READER_PATH).
READER_PATH = "/opt/platform-template/skills/fleet-audit-reports/scripts/report_query.py"
# report_status.REPORTS_DIR: the store on the agent PVC.
REPORTS_ROOT = "/opt/data/fleet-audit/reports"
INCLUDE_SHADOW_FLAG = "--include-shadow"
DEFAULT_LIMIT = 20
KUBECTL_TIMEOUT_S = 120

EXIT_ALL_READ = 0
EXIT_SOME_UNREAD = 1
EXIT_NO_SCHEDULE = 2

# report_query.py COMPARE_* reasons. Only `missed` says the other run looked.
MISSED = "missed"
WITHHELD = "withheld"
DECLARED = "declared"
NOT_AUDITED = "cluster_not_audited"
NOT_RUN = "check_not_run"
NOT_APPLICABLE = "check_not_applicable"

MATCH = "match"
PARTIAL_COVERAGE = "partial-coverage"
DIFFERS = "differs"
DIED = "died"
UNREAD = "unread"
NO_TASK = "no-task"
RUNNING = "running"
NO_DATA = "no-data"
NOT_COMPARED = (DIED, UNREAD, NO_TASK, NO_DATA)

Runner = Callable[[list[str]], subprocess.CompletedProcess]


def run_kubectl(argv: list[str]) -> subprocess.CompletedProcess:
    """kubectl, with a timeout and no kubectl at all both answered as a failed run."""
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=KUBECTL_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 1, "", f"kubectl timed out after {KUBECTL_TIMEOUT_S}s")
    except OSError as exc:
        return subprocess.CompletedProcess(argv, 1, "", f"kubectl could not run: {exc}")


def kubectl_base(args: argparse.Namespace) -> list[str]:
    return ["kubectl", "--context", args.context, "-n", args.namespace]


def recent_runs(args: argparse.Namespace, run: Runner) -> list[dict]:
    """The schedule's `status.recentRuns`, oldest slot first. Raises RuntimeError."""
    done = run([*kubectl_base(args), "get", SCHEDULE_RESOURCE, args.schedule, "-o", "json"])
    if done.returncode != 0:
        raise RuntimeError(f"kubectl get {args.schedule} failed: {done.stderr.strip()}")
    schedule = json.loads(done.stdout)
    status = schedule.get("status") if isinstance(schedule, dict) else None
    if status is not None and not isinstance(status, dict):
        raise RuntimeError(f"{args.schedule}'s status is not an object")
    runs = (status or {}).get("recentRuns") or []
    if not isinstance(runs, list):
        raise RuntimeError(f"{args.schedule}'s status.recentRuns is not a list")
    return sorted((r for r in runs if isinstance(r, dict)), key=lambda r: str(r.get("slotTime", "")))


def compare_run(args: argparse.Namespace, task: str, run: Runner) -> dict:
    """The reader's `compare` answer for one canary task, or `{"error": ...}`."""
    reader = ["python3", READER_PATH, "compare", "--root", REPORTS_ROOT, INCLUDE_SHADOW_FLAG,
              "--task", task, "--against", args.against, "--limit", str(args.limit)]
    if args.repo:
        reader += ["--repo", args.repo]
    done = run([*kubectl_base(args), "exec", AGENT_TARGET, "-c", AGENT_CONTAINER, "--", *reader, "--", args.schedule])
    lines = done.stdout.strip().splitlines()
    try:
        payload = json.loads(lines[-1])
    except (IndexError, ValueError):
        tail = (done.stderr.strip().splitlines() or ["no output"])[-1]
        return {"error": f"the reader exited {done.returncode}: {tail}"}
    return payload if isinstance(payload, dict) else {"error": "the reader printed no JSON object"}


def verdict(run: dict, payload: dict | None) -> str:
    """One word per slot; the module docstring says what each means."""
    if not run.get("completionTime"):
        return RUNNING
    if not run.get("taskID"):
        return NO_TASK
    if payload is None:
        return UNREAD
    if payload.get("died"):
        return DIED
    if payload.get("error"):
        return UNREAD
    if not payload["live"]["clusters_audited"]["total"]:
        return UNREAD
    if payload.get("unreadable_live_runs"):
        # The live entry that may have been the pair couldn't be read, so the
        # one compared may not be it.
        return UNREAD
    if not payload["live"].get("checks_covered"):
        # Clusters audited, no check covered (or a reader that predates the
        # count, which can't say): nothing is missed or short, and nothing
        # was compared either.
        return NO_DATA
    missed = payload["live_only"][MISSED]["total"] + payload["canary_only"][MISSED]["total"]
    # A finding on a check the other run called inapplicable there is a
    # disagreement about the cluster, in either direction.
    inapplicable = payload["live_only"][NOT_APPLICABLE]["total"] + payload["canary_only"][NOT_APPLICABLE]["total"]
    if missed or inapplicable or not payload.get("id_scheme_match"):
        return DIFFERS
    short = (
        payload["canary"]["clusters_short"]["total"]
        or payload["canary"]["checks_short"]["total"]
        or payload["live_only"][NOT_AUDITED]["total"]
        or payload["live_only"][NOT_RUN]["total"]
    )
    return PARTIAL_COVERAGE if short else MATCH


def row(run: dict, payload: dict | None) -> dict:
    """A slot's line in the table: the run's own record, and the comparison's counts."""
    line = {
        "slot": run.get("slotTime"),
        "task": run.get("taskID"),
        "outcome": run.get("outcome"),
        "delivery": run.get("delivery"),
        "verdict": verdict(run, payload),
    }
    if payload and not payload.get("error"):
        live_only, canary_only = payload["live_only"], payload["canary_only"]
        line.update(
            live_run=payload["live"]["run"],
            in_both=payload["in_both"],
            canary_missed=live_only[MISSED]["total"],
            canary_extra=canary_only[MISSED]["total"],
            withheld_by_canary=live_only[WITHHELD]["total"],
            declared_by_canary=live_only[DECLARED]["total"],
            not_audited_by_canary=live_only[NOT_AUDITED]["total"],
            canary_clusters_short=payload["canary"]["clusters_short"]["items"],
            canary_checks_short=payload["canary"]["checks_short"]["items"],
            unreadable_live_runs=payload.get("unreadable_live_runs") or [],
            clean=payload["clean"],
        )
    elif payload:
        line["error"] = payload["error"]
    return line


def markdown(rows: list[dict]) -> str:
    head = "| Slot | Task | Outcome | Verdict | In both | Canary missed | Canary extra | Withheld | Not audited | Note |"
    lines = [head, "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for r in rows:
        notes = []
        if r.get("canary_clusters_short"):
            notes.append("canary didn't audit " + ", ".join(r["canary_clusters_short"]))
        if r.get("canary_checks_short"):
            notes.append("canary didn't cover " + ", ".join(r["canary_checks_short"]))
        if r.get("unreadable_live_runs"):
            notes.append("unreadable live runs " + ", ".join(r["unreadable_live_runs"]))
        if r.get("verdict") == NO_DATA:
            notes.append("the live run covered no check, or the reader can't say")
        note = r.get("error") or "; ".join(notes)
        cells = [r["slot"], r["task"], r["outcome"], r["verdict"], r.get("in_both", ""),
                 r.get("canary_missed", ""), r.get("canary_extra", ""), r.get("withheld_by_canary", ""),
                 r.get("not_audited_by_canary", ""), note]
        lines.append("| " + " | ".join("" if c is None else str(c) for c in cells) + " |")
    return "\n".join(lines)


def main(argv: list[str] | None = None, run: Runner = run_kubectl) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--context", required=True, help="the kube context; always pinned")
    parser.add_argument("--namespace", default=DEFAULT_NAMESPACE)
    parser.add_argument("--schedule", default=DEFAULT_SCHEDULE, help="the canary's AgentSchedule and stream")
    parser.add_argument("--against", default=DEFAULT_AGAINST, help="the live audit's stream")
    parser.add_argument("--repo", help="the store key, when a stream has several")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="findings listed per reason")
    parser.add_argument("--json", action="store_true", help="print every comparison whole")
    args = parser.parse_args(argv)
    try:
        runs = recent_runs(args, run)
    except (RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_NO_SCHEDULE
    results = []
    for r in runs:
        payload = compare_run(args, r["taskID"], run) if r.get("completionTime") and r.get("taskID") else None
        results.append((r, payload))
    rows = [row(r, p) for r, p in results]
    if args.json:
        print(json.dumps([{"run": r, "comparison": p} for r, p in results], indent=2, sort_keys=True))
    else:
        print(markdown(rows))
    unread = any(r["verdict"] in NOT_COMPARED for r in rows)
    return EXIT_SOME_UNREAD if unread else EXIT_ALL_READ


if __name__ == "__main__":
    sys.exit(main())
