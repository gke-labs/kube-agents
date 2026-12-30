#!/usr/bin/env python3
"""Turn auto-merge on or off for one kind of fix, as a pull request to the rules file.

What the autonomy dial's per-kind switch runs, in the shell sandbox, once an
install admin requests or stops auto-merge for one repository (the dial's board
action in the agent pod runs it through `sandbox_exec`; nothing calls it yet).
For each repository named, it proposes the `.kube-agents/automation.yaml` change that makes the file say what the switch
now says, and changes nothing else:

- on: an allow rule for the kind in the environment (`automation_rules.with_allow`,
  or `new_file` when the repository has none);
- off: a deny rule for it (`automation_rules.with_deny`), since deny beats allow
  and the customer's own allow rule stays theirs to remove.

Nothing merges here: the pull request is how the customer's own review says yes.
That holds only once the broker refuses the agent merging its own rules-file pull
request (#5934); the dial must not offer Request auto-merge until it does.
Turning on is limited to :data:`ON_ENVIRONMENTS`, the environments the offer
covers; turning off works in any environment.
A file that already says what the switch says gets no pull request. A switch
flipped back before its pull request merged closes that pull request (only one
this switch opened, on its own branch prefix) and, when the file already says
what the switch now says, opens nothing. Turning on takes out the deny rules an
earlier Stop auto-merge added (found by :data:`DENY_NOTE`, block-style files only); a
deny rule without that note is a person's decision, and blocks it.

With `--check`, it opens nothing: for each `<repository>#<number>` it reports
whether that pull request is still open, merged or closed, which is how the
dial learns that a pending switch has taken effect.

Only with `KUBEAGENTS_DIAL` on. The reference page is
`docs/site/src/content/docs/reference/automation-rules.md`.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.append(str(Path(__file__).resolve().parent))

import automation_rules
import automerge_blockers
import post_merge_stepdown

# What the switch proposes lives in automerge_switch_proposal; the names stay
# names of this script too, for its tests.
from automerge_switch_proposal import (
    BLOCKED,
    BRANCH_PREFIX,
    DENY_NOTE,
    OFF,
    ON,
    ON_ENVIRONMENTS,
    PROPOSED,
    STAMP_FORMAT,
    edited,
)
from automerge_switch_proposal import branch_name as _branch
from automerge_switch_proposal import is_switch_branch as _is_switch_branch
from automerge_switch_proposal import wording as _wording

CHECK_BLOCKERS_KEY_PREFIX = "automerge-blockers-"
CLONE_KEY_NONCE_LEN = 8

Forge = post_merge_stepdown.Forge


def _edited(tree: Path, kind: str, environment: str, on: bool) -> tuple[str | None, str | None, str]:
    """`automerge_switch_proposal.edited` for the rules file of the checkout `tree`."""
    rules = automation_rules.load(tree)
    text = None
    if rules.status == automation_rules.LOADED:
        with (tree / automation_rules.RULES_FILE).open(encoding="utf-8", newline="") as handle:
            text = handle.read()
    return edited(rules, text, kind, environment, on)


def toggle(
    repo: str,
    kind: str,
    environment: str,
    on: bool,
    pending: int | None = None,
    *,
    forge: Forge | None = None,
    vcs: Any = None,
    now: Callable[[], float] = time.time,
) -> dict:
    """Make `repo`'s rules file say `on` for the kind there. Returns what was done, as the CLI prints it."""
    if vcs is None:
        import vcs_client as vcs
    forge = forge or post_merge_stepdown._forge(repo)
    state = ON if on else OFF
    out: dict[str, Any] = {"repo": repo}
    if pending:
        proposal = forge("proposal-view", {"number": pending}).get("proposal") or {}
        source = str(proposal.get("source") or "")
        if proposal.get("state") == "open" and source.startswith(BRANCH_PREFIX):
            if _is_switch_branch(source, state, kind, environment):
                return out | {"state": PROPOSED, "pr": str(proposal.get("url") or ""), "number": pending, "reason": "already proposed"}
            if _is_switch_branch(source, OFF if on else ON, kind, environment):
                forge("proposal-close", {"number": pending})
                out["closed"] = str(proposal.get("url") or f"#{pending}")
                # The branch is spent now; take it off the forge rather than
                # leave one behind per flip. Best effort: the broker refuses a
                # branch that moved past what the pull request carried.
                try:
                    forge("branch-delete", {"branch": source, "revision": str(proposal.get("sourceRevision") or "")})
                except Exception as exc:  # noqa: BLE001 — a kept branch is reported, not fatal
                    out["branchKept"] = f"{source}: {exc}"
    branch = _branch(state, kind, environment, now())
    try:
        return out | _propose(repo, branch, kind, environment, on, forge, vcs)
    except Exception as exc:  # noqa: BLE001 — reported with what this run already did (a closed PR)
        return out | {"state": BLOCKED, "reason": f"{type(exc).__name__}: {exc}"}


def _propose(repo: str, branch: str, kind: str, environment: str, on: bool, forge: Forge, vcs: Any) -> dict:
    """Clone, edit the rules file, publish `branch` and open its pull request; the outcome's fields."""
    report: automerge_blockers.BlockerReport | None = None
    try:
        cloned = vcs.clone(repo, force=True, key=branch)
        base = str(cloned["branch"])
        tree = Path(cloned["path"])
        if on:
            report = automerge_blockers.check(tree, base, forge)
        blocker_fields = (
            {"mergeBlocker": report.summary, "mergeBlockerStatus": report.status}
            if report is not None and report.summary
            else {}
        )
        text, settled, why = _edited(tree, kind, environment, on)
        if text is None:
            return {"state": settled, "reason": why, **blocker_fields}
        switched = vcs.branch(repo, branch, key=branch)
        if switched["exitCode"] != 0:
            return {"state": BLOCKED, "reason": f"could not take {branch}: {switched['stderr']}"}
        path = tree / automation_rules.RULES_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        title, message, body = _wording(kind, environment, on)
        if on and report is not None and report.pr_note:
            body = f"{body}\n\n{report.pr_note}"
        vcs.commit(message, paths=[automation_rules.RULES_FILE], spec=repo, key=branch)
        vcs.publish(repo, target=base, key=branch)
    finally:
        try:
            vcs.discard(repo, key=branch)
        except Exception as exc:  # noqa: BLE001 — a copy that could not be tidied is no reason to fail
            sys.stderr.write(f"automerge_switch: could not discard the copy of {repo}: {exc}\n")
    try:
        answer = forge("proposal-create", {"title": title, "body": body, "source": branch, "target": base})
    except Exception as exc:  # noqa: BLE001 — the branch is published and the broker cannot delete it without a PR
        return {"state": BLOCKED, "reason": f"published {branch} but could not open its pull request: {exc}", "branchKept": branch}
    return {
        "state": PROPOSED,
        "pr": str(answer["proposal"]["url"]),
        "number": answer["proposal"].get("number"),
        "reason": why,
        **blocker_fields,
    }


def check_blockers(
    repo: str,
    *,
    forge: Forge | None = None,
    vcs: Any = None,
    now: Callable[[], float] = time.time,
) -> dict:
    """Check unattended merge blockers for `repo`'s default branch without opening a PR."""
    if vcs is None:
        import vcs_client as vcs
    forge = forge or post_merge_stepdown._forge(repo)
    clone_key = f"{CHECK_BLOCKERS_KEY_PREFIX}{time.strftime(STAMP_FORMAT, time.gmtime(now()))}-{uuid.uuid4().hex[:CLONE_KEY_NONCE_LEN]}"
    try:
        cloned = vcs.clone(repo, force=True, key=clone_key)
        base = str(cloned["branch"])
        tree = Path(cloned["path"])
        report = automerge_blockers.check(tree, base, forge)
    finally:
        try:
            vcs.discard(repo, key=clone_key)
        except Exception as exc:  # noqa: BLE001 — a copy that could not be tidied is no reason to fail
            sys.stderr.write(f"automerge_switch: could not discard the copy of {repo}: {exc}\n")
    return {
        "repo": repo,
        "branch": base,
        "mergeBlocker": report.summary,
        "mergeBlockerStatus": report.status,
        "blockers": list(report.blockers),
        "warnings": list(report.warnings),
    }


def check(repo: str, number: int, *, forge: Forge | None = None) -> dict:
    """Whether the switch's pull request `number` in `repo` is open, merged or closed."""
    forge = forge or post_merge_stepdown._forge(repo)
    proposal = forge("proposal-view", {"number": number}).get("proposal") or {}
    return {"repo": repo, "number": number, "state": str(proposal.get("state") or ""), "pr": str(proposal.get("url") or "")}


def _repo_arg(value: str) -> tuple[str, int | None]:
    repo, _, number = value.partition("#")
    if not repo or (number and not number.isdigit()):
        raise argparse.ArgumentTypeError("expected <repository> or <repository>#<pull request number>")
    return repo, int(number) if number else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--kind", choices=sorted(automation_rules.KNOWN_FIX_TYPES))
    parser.add_argument("--environment")
    parser.add_argument("--state", choices=(ON, OFF))
    parser.add_argument("--check", action="store_true", help="report each #N pull request's state; open nothing")
    parser.add_argument(
        "--check-blockers",
        action="store_true",
        help="check unattended merge blockers for each repository; open nothing",
    )
    parser.add_argument(
        "--repo", required=True, action="append", type=_repo_arg,
        help="a managed repository, with #N for the switch's pull request still pending there",
    )
    args = parser.parse_args(argv)
    if args.check and args.check_blockers:
        parser.error("--check and --check-blockers cannot be combined")
    if not args.check_blockers and (args.kind is None or args.environment is None):
        parser.error("--kind and --environment are required unless --check-blockers")
    if args.check and any(pending is None for _repo, pending in args.repo):
        parser.error("--check needs <repository>#<pull request number>")
    if not args.check and not args.check_blockers and args.state is None:
        parser.error("--state is required unless --check or --check-blockers")
    import kubeagents_switches

    if kubeagents_switches.switch("DIAL") != "on":
        print(json.dumps([{"state": BLOCKED, "reason": "KUBEAGENTS_DIAL is off"}]))
        return 1
    if args.state == ON and args.environment not in ON_ENVIRONMENTS:
        reason = f"auto-merge turns on in {', '.join(sorted(ON_ENVIRONMENTS))} only"
        print(json.dumps([{"state": BLOCKED, "reason": reason}]))
        return 1
    results = []
    for repo, pending in args.repo:
        if args.check_blockers:
            try:
                results.append(check_blockers(repo))
            except Exception as exc:  # noqa: BLE001 — one repository's failure is reported, the rest still run
                results.append({"repo": repo, "mergeBlocker": "", "reason": f"{type(exc).__name__}: {exc}"})
            continue
        if args.check:
            try:
                results.append(check(repo, pending))
            except Exception as exc:  # noqa: BLE001 — unknown is reported, the rest still run
                results.append({"repo": repo, "number": pending, "state": "", "reason": f"{type(exc).__name__}: {exc}"})
            continue
        try:
            results.append(toggle(repo, args.kind, args.environment, args.state == ON, pending))
        except Exception as exc:  # noqa: BLE001 — one repository's failure is reported, the rest still run
            results.append({"repo": repo, "state": BLOCKED, "reason": f"{type(exc).__name__}: {exc}"})
    print(json.dumps(results))
    return 0


if __name__ == "__main__":
    sys.exit(main())
