#!/usr/bin/env python3
"""Undo an auto-merged fix that is still broken, and stop auto-merging its kind.

When the post-merge check finds a fix still broken, and that fix merged without
a human review (it carries `automation_rules.AUTOMERGE_LABEL`), this opens two
ordinary pull requests and says so once on the fix:

1. a revert that undoes the fix's diff, and
2. an edit of `.kube-agents/automation.yaml` adding a deny rule for that kind
   of fix in that environment (`automation_rules.with_deny`).

Both go through normal review. kube-agents never merges either, and closes,
reopens or edits nothing it did not open here.

The fix's label decides the revert, whatever `KUBEAGENTS_AUTOMERGE` says now:
an operator who turns the switch off after a bad auto-merge still gets the
revert. The deny rule needs the switch `on`; under `off` or `practice` nothing
else merges unattended, so the comment says no rule was added. A rules file
that already denies the kind in that environment gets no second deny pull
request, and the comment says so. It runs in the shell sandbox, where `vcs_client` has its git, for the
post-merge driver to run with the record's repository, number, kind,
environment and outcome. The forge, not the caller, says whether the fix merged
and whether it carries the label.

Safe to run again: the branches are named after the fix's number, an existing
pull request on either is reused, and the comment is written once, found again
by `MARKER`.

`post_merge_followups.run_followups` calls this from the `post-merge-check` cron job, until
`FOLLOWUP_ATTEMPTS` runs have failed on something other than a rate-limit refusal. The reference page
(`docs/site/src/content/docs/reference/automation-rules.md`) describes it to users.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.append(str(Path(__file__).resolve().parent))

import automation_rules

STILL_BROKEN = "still_broken"
MARKER = "<!-- kube-agents:post-merge-step-down -->"
# Under the agent's branch namespace (`vcs_broker.AGENT_BRANCH_PREFIX`), so the
# broker will delete them once their pull requests close, as it does the agent's own.
REVERT_BRANCH = "platform-agent/revert-{number}"
STEP_DOWN_BRANCH = "platform-agent/automerge-step-down-{number}"
COMMENTS_LIMIT = 100
# The broker's draft-mode refusals of a `proposal-create` (`vcs_broker.DRAFT_NOT_MADE_CODE`,
# `DRAFT_UNSUPPORTED_CODE`). Each repeats on every run, so it is said in the comment, not retried.
DRAFT_MODE_REFUSAL_CODES = frozenset({"DRAFT_NOT_MADE", "DRAFT_UNSUPPORTED"})
# The one of the two that leaves a pull request open on the forge, ready for review.
DRAFT_NOT_MADE_CODE = "DRAFT_NOT_MADE"
# The two pull requests a run opens, as `step_down`'s answer names them. The answer's
# `draftRefused` lists those whose create the broker refused after the forge had opened the
# pull request ready for review; the driver hands the list to the next attempt (`--draft-refused`),
# so a retry does not take that pull request for one this opened as asked.
DRAFT_REFUSED_NAMES = ("revert", "stepDown")
OPENED_NOT_A_DRAFT = (
    "KUBEAGENTS_PROPOSAL_DRAFT is on and the forge opened the pull request ready for review, not as a "
    "draft. It is open at {url}"
)
# The code of a rate-limit refusal, the forge's own or the broker's hold
# (`forge_budget.RATE_LIMITED_CODE`). An attempt that failed on nothing else answers with it under
# `CODE_KEY`, and under `RETRY_AT_KEY` with the latest time to try again the refusals named (epoch
# seconds, `vcs_client.VcsError.retry_at`), so the driver waits and does not count the attempt.
RATE_LIMITED_CODE = "FORGE_RATE_LIMITED"
CODE_KEY = "code"
RETRY_AT_KEY = "retryAt"
_TRUNCATED = "\0truncated"

Forge = Callable[[str, dict], dict]


class StepDownError(RuntimeError):
    pass


class DraftRefused(StepDownError):
    """The broker's draft-mode refusal of a create; `opened` when the forge opened the pull request all the same."""

    def __init__(self, message: str, *, opened: bool = False) -> None:
        super().__init__(message)
        self.opened = opened


def rate_limit_fields(failures: list[BaseException]) -> dict:
    """What a `retry` answer adds when every one of `failures` is a rate-limit refusal, else nothing."""
    if not failures or any(getattr(exc, "code", None) != RATE_LIMITED_CODE for exc in failures):
        return {}
    named = [exc.retry_at for exc in failures
             if isinstance(getattr(exc, "retry_at", None), int) and not isinstance(exc.retry_at, bool)]
    return {CODE_KEY: RATE_LIMITED_CODE, **({RETRY_AT_KEY: max(named)} if named else {})}


def _forge(repo: str) -> Forge:
    import vcs_client

    return lambda verb, payload: vcs_client.forge(verb, dict(payload), repository=repo)


def _existing_proposal(forge: Forge, branch: str) -> dict | None:
    answer = forge("proposal-list", {"source": branch, "state": "all", "limit": 1})
    proposals = answer.get("proposals") or []
    return proposals[0] if proposals else None


def open_not_a_draft(proposal: dict) -> bool:
    """Whether `proposal` is open and ready for review: not one to take where a draft was required."""
    return proposal.get("state") == "open" and proposal.get("draft") is not True


def _login(login: object) -> str:
    # The App suffix comes off a comment's author (`translate.actor`); take it off both sides.
    return str(login or "").strip().removesuffix("[bot]").casefold()


def _marker_comment(forge: Forge, number: int, viewer: str, marker: str = MARKER) -> str | None:
    answer = forge("proposal-view", {"number": number, "comments": True, "limit": COMMENTS_LIMIT})
    if answer.get("commentsTruncated"):
        return _TRUNCATED
    for comment in answer.get("comments") or []:
        author = comment.get("author")
        login = author.get("login") if isinstance(author, dict) else author
        if marker in str(comment.get("body") or "") and _login(login) == _login(viewer):
            return str(comment.get("url") or "")
    return None


def _create(forge: Forge, payload: dict) -> str:
    """Open the pull request and return its url; a draft-mode refusal is a `DraftRefused`."""
    try:
        answer = forge("proposal-create", payload)
    except Exception as exc:  # noqa: BLE001 -- only the two codes are caught; the rest is raised as it came
        code = getattr(exc, "code", None)
        if code in DRAFT_MODE_REFUSAL_CODES:
            raise DraftRefused(str(exc), opened=code == DRAFT_NOT_MADE_CODE) from exc
        raise
    return str(answer["proposal"]["url"])


def _open(forge: Forge, repo: str, branch: str, base: str, title: str, body: str,
          write: Callable[[Path, Any, str, str], None], *, draft: bool = False) -> str:
    """Cut `branch` from `base`, let `write` change the copy, publish, and open the pull request."""
    import vcs_client

    held = forge("branch-view", {"branch": branch}).get("branch") or {}
    if held.get("exists"):
        # An earlier run published the branch and stopped before the pull
        # request; open it from what is there rather than refuse forever.
        return _create(forge, {"title": title, "body": body, "source": branch, "target": base, "draft": draft or None})
    try:
        # Of `base`, the branch the fix merged into, which need not be the default.
        cloned = vcs_client.clone(repo, branch=base, force=True, key=branch)
        tree = Path(cloned["path"])
        switched = vcs_client.branch(repo, branch, key=branch)
        if switched["exitCode"] != 0:
            raise StepDownError(f"{branch}: could not take the branch: {switched['stderr']}")
        write(tree, vcs_client, repo, branch)
        vcs_client.publish(repo, target=base, key=branch)
    finally:
        try:
            vcs_client.discard(repo, key=branch)
        except vcs_client.VcsError:
            pass
    return _create(forge, {"title": title, "body": body, "source": branch, "target": base, "draft": draft or None})


def _merge_commit(fix: dict) -> str:
    """` (merge commit <sha>)`, or nothing: a GitLab fast-forward merge has none."""
    sha = fix.get("mergeCommit")
    return f" (merge commit {sha})" if sha else ""


def _revert_writer(fix: dict, number: int, diff: str) -> Callable[[Path, Any, str, str], None]:
    """Undo the pull request's own diff, rather than `git revert` its merge commit.

    After a rebase merge of several commits the merge commit holds only the
    last of them, and a squash and a rebase both leave one parent, so the
    merge commit alone cannot say how much to undo. The pull request's diff is
    the whole change whichever way it merged.
    """

    def write(tree: Path, vcs_client: Any, repo: str, branch: str) -> None:
        if not diff.strip():
            raise StepDownError(f"#{number} has no diff to undo")
        # Split on `\n` alone, as git does: splitlines() also breaks on a bare
        # `\r` or U+2028 inside a changed line.
        if any(line.startswith("#") for line in diff.split("\n")):
            # A forge adapter's note in place of changes it withheld or cut
            # short. No line of a real diff starts with `#`, so applying this
            # would undo part of the fix or fail as a false conflict. Not a
            # refusal: the forge may return the whole diff on the next run.
            raise RuntimeError(f"the forge returned only part of #{number}'s diff")
        with tempfile.NamedTemporaryFile("w", suffix=".diff", delete=False, encoding="utf-8") as handle:
            handle.write(diff if diff.endswith("\n") else diff + "\n")
        try:
            done = vcs_client.local_git(tree, "apply", "--reverse", "--index", handle.name, check=False)
        finally:
            os.unlink(handle.name)
        if done.returncode != 0:
            raise StepDownError(
                f"its changes no longer undo cleanly on the base branch; it may already be "
                f"reverted or changed since ({done.stderr.strip()[:300]})"
            )
        staged = vcs_client.local_git(tree, "diff", "--cached", "--quiet", check=False)
        if staged.returncode == 0:
            raise StepDownError("its changes are already gone from the base branch")
        vcs_client.commit(
            f'Revert "{fix.get("title") or f"#{number}"}"\n\n'
            f"This undoes the changes of {fix.get('url') or f'#{number}'}{_merge_commit(fix)}.",
            spec=repo,
            key=branch,
        )

    return write


def _step_down_writer(kind: str, environment: str, fix_url: str) -> Callable[[Path, Any, str, str], None]:
    reason_code = automation_rules.risk_reason_code(kind)

    def write(tree: Path, vcs_client: Any, repo: str, branch: str) -> None:
        path = tree / automation_rules.RULES_FILE
        rules = automation_rules.load(tree)
        if rules.status != automation_rules.LOADED:
            raise StepDownError(f"{automation_rules.RULES_FILE} is absent or refused on the base branch")
        if reason_code:
            if any(rule.matches_risk_deny("", environment, (reason_code,)) for rule in rules.deny):
                raise StepDownError(f"it already denies `{reason_code}` changes in {environment}")
        elif any(rule.matches(kind, environment) for rule in rules.deny):
            # Nothing is published: a second failed fix of the kind opens no duplicate rule.
            raise StepDownError(f"it already denies {kind} fixes in {environment}")
        # `newline=""` both ways: a CRLF file comes back CRLF, not rewritten whole.
        with path.open(encoding="utf-8", newline="") as handle:
            text = handle.read()
        note = f"Added by kube-agents: {fix_url} was still broken after merge."
        try:
            if reason_code:
                edited = automation_rules.with_deny_reason(text, reason_code, environment, note)
            else:
                edited = automation_rules.with_deny(text, kind, environment, note)
        except automation_rules.RulesError as exc:
            raise StepDownError(str(exc)) from exc
        with path.open("w", encoding="utf-8", newline="") as handle:
            handle.write(edited)
        subject = (
            f"chore(kube-agents): stop auto-merging {reason_code} changes in {environment}"
            if reason_code
            else f"chore(kube-agents): stop auto-merging {kind} fixes in {environment}"
        )
        vcs_client.commit(
            subject,
            paths=[automation_rules.RULES_FILE],
            spec=repo,
            key=branch,
        )

    return write


def step_down(
    repo: str,
    number: int,
    kind: str,
    environment: str,
    outcome: str,
    *,
    automerge: str | None = None,
    forge: Forge | None = None,
    open_proposal: Callable[..., str] | None = None,
    draft_refused: tuple[str, ...] = (),
) -> dict:
    """Act on one post-merge outcome. Returns what was done, as the CLI prints it.

    `draft_refused` names the pull requests (`DRAFT_REFUSED_NAMES`) an earlier
    attempt's answer listed under `draftRefused`.
    """
    if automerge is None:
        import kubeagents_switches

        automerge = kubeagents_switches.switch("AUTOMERGE")
    if outcome != STILL_BROKEN:
        return {"action": "none", "reason": f"outcome is {outcome}"}
    forge = forge or _forge(repo)
    open_proposal = open_proposal or _open
    fix = forge("proposal-view", {"number": number}).get("proposal") or {}
    if fix.get("state") != "merged":
        return {"action": "none", "reason": f"#{number} is {fix.get('state') or 'unknown'}, not merged"}
    if automation_rules.AUTOMERGE_LABEL not in (fix.get("labels") or []):
        return {"action": "none", "reason": f"#{number} has no {automation_rules.AUTOMERGE_LABEL} label; a person merged it"}
    viewer = str((forge("identity", {}).get("identity") or {}).get("login") or "")
    if not viewer:
        # Without it the marker cannot be told from a copy someone else wrote,
        # and every run would comment again.
        return {"action": "retry", "reason": "the forge did not say who this install is"}
    already = _marker_comment(forge, number, viewer)
    if already == _TRUNCATED:
        return {"action": "none", "reason": f"#{number} has more comments than one read returns; not acting twice"}
    if already is not None:
        return {"action": "none", "reason": "already stepped down", "comment": already}

    fix_url = str(fix.get("url") or f"#{number}")
    base = str(fix.get("target") or "")
    result: dict[str, Any] = {"action": "stepped-down", "fix": fix_url}
    # A `StepDownError` is a refusal that will repeat (changes that no longer undo, a rules
    # file this cannot edit) and is said in the comment. Anything else -- the
    # broker or the forge not answering -- is retried on the next run, so the
    # comment, whose marker ends the retries, waits for it.
    refused: dict[str, str] = {}
    errors: list[str] = []
    failures: list[BaseException] = []
    # Kept from an earlier attempt and added to by this one; see DRAFT_REFUSED_NAMES.
    opened_ready = {name for name in draft_refused if name in DRAFT_REFUSED_NAMES}

    def reuse(name: str, existing: dict) -> str | None:
        """The url of the pull request already on the branch, unless it is the one a draft-mode refusal left."""
        if name in opened_ready and open_not_a_draft(existing):
            raise DraftRefused(OPENED_NOT_A_DRAFT.format(url=existing.get("url")), opened=True)
        return existing.get("url")

    revert_branch = REVERT_BRANCH.format(number=number)
    try:
        existing = _existing_proposal(forge, revert_branch)
        if existing:
            result["revert"] = reuse("revert", existing)
        else:
            diff = str(forge("proposal-view", {"number": number, "diff": True}).get("diff") or "")
            result["revert"] = open_proposal(
                forge, repo, revert_branch, base,
                f'Revert "{fix.get("title") or f"#{number}"}"',
                f"{fix_url} merged without a human review, and the post-merge check found the "
                f"problem still there. This undoes its changes{_merge_commit(fix)}.\n\n"
                "Review it like any other change. kube-agents does not merge it.",
                _revert_writer(fix, number, diff),
            )
    except StepDownError as exc:
        refused["revert"] = str(exc)
        if getattr(exc, "opened", False):
            opened_ready.add("revert")
    except Exception as exc:  # noqa: BLE001 -- one failure must not stop the other pull request
        errors.append(f"revert: {exc}")
        failures.append(exc)

    reason_code = automation_rules.risk_reason_code(kind)
    step_down_branch = STEP_DOWN_BRANCH.format(number=number)
    try:
        if automerge != "on":
            raise StepDownError(f"KUBEAGENTS_AUTOMERGE is {automerge}, so nothing else merges on its own")
        existing = _existing_proposal(forge, step_down_branch)
        if existing:
            result["stepDown"] = reuse("stepDown", existing)
        else:
            if reason_code:
                pr_title = f"Stop auto-merging {reason_code} changes in {environment}"
                pr_body = (
                    f"{fix_url} merged without a human review and was still broken after merge, so "
                    f"this adds a deny rule for reason `{reason_code}` in `{environment}` to "
                    f"`{automation_rules.RULES_FILE}`. Until it merges, changes with this reason code "
                    "can still merge on their own. Remove the rule later to allow them again."
                )
            else:
                pr_title = f"Stop auto-merging {kind} fixes in {environment}"
                pr_body = (
                    f"{fix_url} merged without a human review and was still broken after merge, so "
                    f"this adds a deny rule for `{kind}` in `{environment}` to "
                    f"`{automation_rules.RULES_FILE}`. Until it merges, fixes of this kind can still "
                    "merge on their own. Remove the rule later to allow them again."
                )
            result["stepDown"] = open_proposal(
                forge, repo, step_down_branch, base,
                pr_title,
                pr_body,
                _step_down_writer(kind, environment, fix_url),
            )
    except StepDownError as exc:
        refused["stepDown"] = str(exc)
        if getattr(exc, "opened", False):
            opened_ready.add("stepDown")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"step-down: {exc}")
        failures.append(exc)

    if refused:
        result["refused"] = refused
    if opened_ready:
        result["draftRefused"] = [name for name in DRAFT_REFUSED_NAMES if name in opened_ready]
    if errors:
        result["errors"] = errors
        result["action"] = "retry"
        result.update(rate_limit_fields(failures))
        return result
    opened = []
    if result.get("revert"):
        opened.append(f"a revert ({result['revert']})")
    if result.get("stepDown"):
        target_desc = f"{reason_code} changes" if reason_code else f"{kind} fixes"
        opened.append(f"a pull request to stop auto-merging {target_desc} in {environment} ({result['stepDown']})")
    line = f"Still broken after merge, so I opened {' and '.join(opened)}." if opened else "Still broken after merge."
    if "revert" in refused:
        line += f" I did not open a revert: {refused['revert']}."
    if "stepDown" in refused:
        line += f" I did not change {automation_rules.RULES_FILE}: {refused['stepDown']}."
    try:
        answer = forge("proposal-comment", {"number": number, "body": f"{line}\n\n{MARKER}"})
    except Exception as exc:  # noqa: BLE001 -- retried; the pull requests opened are kept in the answer
        result["errors"] = [f"comment: {exc}"]
        result["action"] = "retry"
        result.update(rate_limit_fields([exc]))
        return result
    result["comment"] = (answer.get("comment") or {}).get("url")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True)
    parser.add_argument("--number", required=True, type=int)
    parser.add_argument("--kind", required=True, help="the fix type, e.g. no-pdb")
    parser.add_argument("--environment", required=True)
    parser.add_argument("--outcome", required=True)
    parser.add_argument("--draft-refused", default="",
                        help="comma-separated `draftRefused` of an earlier attempt's answer, from the driver")
    args = parser.parse_args(argv)
    try:
        result = step_down(args.repo, args.number, args.kind, args.environment, args.outcome,
                           draft_refused=tuple(name.strip() for name in args.draft_refused.split(",")))
    except Exception as exc:  # noqa: BLE001 -- a forge call outside the per-PR blocks: the driver retries
        result = {"action": "retry", "reason": f"{type(exc).__name__}: {exc}", **rate_limit_fields([exc])}
    print(json.dumps(result, indent=2))
    return 1 if result["action"] == "retry" else 0


if __name__ == "__main__":
    sys.exit(main())
