"""What the per-kind auto-merge switch proposes: its branch, its texts and its edit of the rules file.

One home for the pull request the switch opens, so that every caller builds the
same one. `automerge_switch.py` is the caller today.

- the branch: :data:`BRANCH`, built by :func:`branch_name` and matched by
  :func:`is_switch_branch`;
- the texts: :func:`wording`, the title, the commit message and the body;
- the edit: :func:`edited`, from a read of `.kube-agents/automation.yaml`, with
  "no pull request is due" among its answers;
- where turning on is permitted: :data:`ON_ENVIRONMENTS`. The caller applies it;
  :func:`edited` does not.

Stdlib + `automation_rules` only: staged into the shell sandbox alongside
`automerge_switch.py`. It reads no file and calls no forge.
"""

from __future__ import annotations

import json
import re
import time

import automation_rules

# Under the agent's branch namespace, so the broker treats them as the agent's
# own. A new branch per flip: a name is never reused, so a merged or closed
# pull request's branch never stands in the way of the next one.
BRANCH_PREFIX = "platform-agent/automerge-switch-"
BRANCH = BRANCH_PREFIX + "{state}-{kind}-{environment}-{stamp}"
# The stamp of a branch name, and what it prints: 14 digits.
STAMP_FORMAT = "%Y%m%d%H%M%S"
STAMP_PATTERN = r"\d{14}"

# The comment above every deny rule this switch adds, which is how Request auto-merge finds
# the rules it may take out again: a deny rule without it is a person's.
DENY_NOTE = "Added by kube-agents: auto-merge turned off on the dial."

# Where turning on may propose an allow rule: the environments the auto-merge
# offer covers. Turning off is never limited.
ON_ENVIRONMENTS = frozenset({"dev"})

ON = "on"
OFF = "off"
PROPOSED = "proposed"
BLOCKED = "blocked"


def branch_name(state: str, kind: str, environment: str, now: float) -> str:
    return BRANCH.format(state=state, kind=kind, environment=environment, stamp=time.strftime(STAMP_FORMAT, time.gmtime(now)))


def is_switch_branch(source: str, state: str, kind: str, environment: str) -> bool:
    """Whether `source` is this switch's branch for exactly `state`, `kind` and `environment`.

    The whole name, stamp included: an environment may contain `-`, so a prefix
    for `dev` would also match a branch for `dev-eu`.
    """
    return re.fullmatch(re.escape(f"{BRANCH_PREFIX}{state}-{kind}-{environment}-") + STAMP_PATTERN, source) is not None


def wording(kind: str, environment: str, on: bool) -> tuple[str, str, str]:
    """The pull request's title, its commit message and its body."""
    name = automation_rules.FIX_TYPE_NAMES.get(kind, f"{kind} fixes")
    if on:
        return (
            f"Auto-merge {name} in {environment}",
            f"chore(kube-agents): auto-merge {kind} fixes in {environment}",
            (
                f"Opened by kube-agents' per-kind auto-merge switch. Merging this pull request changes "
                f"`{automation_rules.RULES_FILE}` so that it allows kube-agents' `{kind}` fixes on clusters "
                f"labelled `{environment}`: your pipeline may then merge them without a review, while "
                "`KUBEAGENTS_AUTOMERGE` is `on`. kube-agents never merges anything itself. Check with your "
                "install's admins that they meant to turn this on.\n\nClose this pull request to leave it off."
            ),
        )
    return (
        f"Stop auto-merging {name} in {environment}",
        f"chore(kube-agents): stop auto-merging {kind} fixes in {environment}",
        (
            f"Opened by kube-agents' per-kind auto-merge switch. Merging this pull request adds one deny rule "
            f"to `{automation_rules.RULES_FILE}`, which outranks any allow rule, so your pipeline stops "
            f"merging kube-agents' `{kind}` fixes on clusters labelled `{environment}` without a review."
        ),
    )


def edited(
    rules: automation_rules.Rules, text: str | None, kind: str, environment: str, on: bool
) -> tuple[str | None, str | None, str]:
    """`(new text, None, why)` for the file to write, or `(None, state, why)` when no pull request is due.

    `rules` is the caller's read of the rules file: its parse, or the absent or
    invalid status of a file that is not there or that the caller refused.
    `text` is the file's text with its line ends as they are. A loaded `rules`
    needs it; for an absent or invalid one it is not read.
    """
    if rules.status == automation_rules.INVALID:
        return None, BLOCKED, f"{automation_rules.RULES_FILE} is refused ({rules.error})"
    allowed = rules.status == automation_rules.LOADED and automation_rules.decide(rules, kind, environment).allowed
    if allowed == on:
        return None, ON if on else OFF, f"{automation_rules.RULES_FILE} already {'allows' if on else 'does not allow'} it"
    if rules.status == automation_rules.ABSENT:
        # Only reached when turning on: an absent file allows nothing.
        return automation_rules.new_file(kind, environment), None, "new rules file"
    why = "allow rule added"
    if on and any(rule.matches(kind, environment) for rule in rules.deny):
        text, removed = without_switch_denies(text, kind, environment)
        after = automation_rules.parse(text)
        if not removed or after.status != automation_rules.LOADED or after.allow != rules.allow:
            return None, BLOCKED, f"{automation_rules.RULES_FILE} denies {kind} in {environment}; a person must remove that rule"
        if any(rule.matches(kind, environment) for rule in after.deny):
            return None, BLOCKED, f"{automation_rules.RULES_FILE} denies {kind} in {environment}; a person must remove that rule"
        if automation_rules.decide(after, kind, environment).allowed:
            return text, None, "switch's deny rule taken out"
        why = "switch's deny rule taken out, allow rule added"
    try:
        if on:
            return automation_rules.with_allow(text, kind, environment), None, why
        return (
            automation_rules.with_deny(text, kind, environment, DENY_NOTE),
            None,
            "deny rule added",
        )
    except automation_rules.RulesError as exc:
        return None, BLOCKED, str(exc)


def without_switch_denies(text: str, kind: str, environment: str) -> tuple[str, int]:
    """`text` without the block-style deny rules `with_deny` wrote for this switch, and how many there were."""
    pattern = re.compile(
        rf"^([ \t]*)# {re.escape(DENY_NOTE)}\r?\n"
        rf"\1- fix: {re.escape(json.dumps(kind))}\r?\n"
        rf"\1  environments: \[{re.escape(json.dumps(environment))}\]\r?\n",
        re.MULTILINE,
    )
    return pattern.subn("", text)
