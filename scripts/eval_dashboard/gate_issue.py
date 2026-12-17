"""File the tracking issue a new OUTAGE lacks -- or the one a build-cluster
event owes its cluster owner -- and tell it when the gate recovers.

Every shared break in the week of 2026-09-01 got an issue eventually -- #1171,
#1189, #1269, #1278 -- but hours after the first red, and the Chat message
meanwhile said "no issue yet, file one". This is the bot filing it:

    the state becomes OUTAGE
    and health.json names no tracking issue (case-notes.yaml has none)
    and no open issue carries the marker or names the same cases
    -> create one, labelled `presubmit-gate`, and say "Tracking #NNN" (its URL when filed elsewhere)

The second shape (#1478): on 2026-09-11 five nodes of the Prow build cluster
went NotReady and twelve runs died mid-run; nobody owning the cluster was
told. So:

    the condition becomes `lost_pods`
    and no OPEN issue already names every lost node
    -> create one addressed to the cluster owner, and say "Tracking #NNN" (its URL when filed elsewhere)

The third shape (#1550): the hourly seeded-fleet scan finds a fixture role out
of its designed state on the same project two scans running, and every case
depending on it reds on the runs that lease those projects. So:

    the condition becomes `fixture_drift`
    and no OPEN issue already names every drifted role
    -> create one addressed to the fleet owner, and say "Tracking #NNN" (its URL when filed elsewhere)

The fourth shape (#1894): runs Prow killed at the job deadline with no
verdict, 3+ on 2+ pull requests in 2 hours, so nothing is graded and nobody
can pass. So:

    the condition becomes `deadline_kill`
    and no OPEN `presubmit-gate` issue has "deadline" and "kill" in its TITLE
    -> create one for whoever owns the gate, and say "Tracking #NNN" (its URL when filed elsewhere)

The fifth shape (#1967): the hourly pool-state scan finds the same finding on
the same pool project two scans running, or on three projects at once. So:

    the condition becomes `pool_drift`
    and no OPEN issue has every finding id in its TITLE
    -> create one for the pool owner, with the repair per project

The dedupe is against people: a human who filed first, with the case names
(or the node names, or the role names) in the title or body -- or, for the
deadline kills and the pool findings, in the title -- wins and the bot adopts
their issue and labels it `presubmit-gate` (#3664: the open issue for a
drifted fixture carried `bug`/`Infra` and was never found); the bot's own
outage issue is re-found by its `gate-outage` marker, whose case list is the
only place its body names the cases. One rule for a
title: any open issue. One rule for a body: a `presubmit-gate` issue, or an
unlabelled one whose body also carries a word the condition's own evidence
uses ("drift", "pending" for a fixture; "NotReady", "lost" for a node), so a
passing mention of a role or node elsewhere is not the tracker; case names
never match an unlabelled body (a roster tracker lists them all), and the
deadline pair, having no identifier, needs the label. The bot's own
`nightly-red` issues are never adopted: a case's bug is not the gate's
tracker; nor are its coverage-gap issues (coverage_gaps.py), a domain's. The four infrastructure shapes -- lost pods, fixture drift,
pool drift, deadline kills -- are assigned to `infra_owner` in
docs/designs/domains.yaml and end with a line mentioning `infra_backup`; an
OUTAGE's issue (a shared break, which may be any case's code) is not.

An issue the bot filed is closed, with a comment: one of the four
infrastructure shapes when its condition stops firing (health.json
`open_conditions`) while the gate reports another, and any of them at the
recovery; an OUTAGE's waits for the recovery, because a storm's reds can mask
rule 1 while the break is live. An adopted issue gets the comment only. An
issue found closed is dropped rather than cited (#2877 was cited for a week
after a human closed it).

All GitHub traffic goes through ghcli.Gh (`gh api`, the workflow's token),
best-effort: a failure leaves the message at "no issue yet" and the next
change asks again. post_health.py owns when this is called; this module
owns what the issue says.
"""

from __future__ import annotations

import pathlib
import re
import sys

try:
    from . import ghcli
    from .health import EVIDENCE_CASE_COLLAPSE, EVIDENCE_CASES_EXPLAIN, EVIDENCE_LOST_PODS, EVIDENCE_PR_CAUSED, FIXTURE_SCAN, parse_iso, pool_drift_split, public_cause
except ImportError:  # imported with scripts/eval_dashboard/ itself on sys.path
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import ghcli
    from health import EVIDENCE_CASE_COLLAPSE, EVIDENCE_CASES_EXPLAIN, EVIDENCE_LOST_PODS, EVIDENCE_PR_CAUSED, FIXTURE_SCAN, parse_iso, pool_drift_split, public_cause

LABEL = "presubmit-gate"
# Who an infrastructure issue goes to: top-level keys of domains.yaml,
# line-scanned (this module stays stdlib-only, as post_health.py must).
REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
DOMAINS_FILE = REPO_ROOT / "docs" / "designs" / "domains.yaml"
INFRA_OWNER_KEY = "infra_owner"
INFRA_BACKUP_KEY = "infra_backup"
# The login bare or in one pair of quotes, as YAML admits it.
TOP_LEVEL_KEY_RE = r"""^{key}:\s*(["']?)([A-Za-z0-9-]+)\1\s*(?:#.*)?$"""
INFRA_ADDRESSEE = "Infra owner: @{owner}{backup} (`infra_owner` in docs/designs/domains.yaml)."
# The unassigned retry's line: the refused login as code, not a mention --
# GitHub just said it is outside the project, and a mention still notifies it.
INFRA_ADDRESSEE_REFUSED = "Unassigned: GitHub refused `{owner}`, the `infra_owner` in docs/designs/domains.yaml, as assignee{backup}."
INFRA_BACKUP_NOTE = ", backup @{backup}"
# Bare words YAML reads as null or a boolean, never as a login: a key set
# to one of them names no owner.
YAML_NON_LOGINS = frozenset({"null", "none", "true", "false", "yes", "no", "on", "off"})
# The issue field GitHub names when it will not assign a login.
ASSIGNEES_FIELD = "assignees"
JOB_NAME = "pull-kube-agents-smoke-test"
# Where the bot looks for a human's issue first: every open issue, whatever
# its labels, read once per tick.
OPEN_ISSUES_PATH = "issues?state=open&per_page=100"
ISSUES_PATH = "issues"
ISSUE_PATH = "issues/{number}"
COMMENTS_PATH = "issues/{number}/comments"
LABELS_PATH = "issues/{number}/labels"
# The bot's other issue family (nightly_bugs.py): a case's bug, never the
# gate's tracker.
NEVER_ADOPT_LABELS = frozenset({"nightly-red"})
# The coverage-gap filer's issues share the `presubmit-gate` label and name
# nightly cases in their bodies; one is a domain's, never an outage's
# (coverage_gaps.py).
NEVER_ADOPT_MARKER = "<!-- kube-agents-bot:coverage-gap "
# Who the bot's own issues are filed as (the workflow's GITHUB_TOKEN). Only
# these are closed; anyone else's is adopted and left open.
# Whose issue a carried one is, for the close at recovery: the bot's when
# its body carries a bot marker or the "Filed automatically" line every bot
# body ends with (token-independent: filed with the issues repository's App
# token the author is `<app>[bot]`), or when the author is the workflow's.
BOT_LOGINS = frozenset({"github-actions[bot]"})
BOT_BODY_MARKS = ("<!-- kube-agents-bot:", "Filed automatically by the smoke health bot")
ISSUE_STATE_OPEN = "open"
CLOSE_PAYLOAD = {"state": "closed", "state_reason": "completed"}
# health.json's conditions this module files for besides an OUTAGE
# (health.py owns the vocabulary).
CONDITION_LOST_PODS = "lost_pods"
CONDITION_FIXTURE_DRIFT = "fixture_drift"
CONDITION_POOL_DRIFT = "pool_drift"
CONDITION_DEADLINE_KILL = "deadline_kill"
# The presubmit job's timeout in minutes (health.py PROW_JOB_TIMEOUT owns it).
DEADLINE_MINUTES = 360
# health.py RECOVERY_GREEN_RUNS, the bar the body quotes.
RECOVERY_RUNS = 3
# What an open issue's TITLE must carry to be adopted as the deadline-kill
# tracker. Title only: every bot-filed body names the job and quotes the
# evidence block, which mentions deadline kills whenever one sits in the
# window, so a body match would adopt a shared-break issue. "kill", not
# "smoke": a feature request about the smoke gate's deadline (#2873) was
# adopted as the tracker of the kills.
DEADLINE_KILL_NAMES = ("deadline", "kill")
# What an unlabelled body must say beside the name for a body match to count:
# the words the condition's own evidence uses (#3607's body: "drift",
# "pending"), so an issue that mentions a role or a node in passing is not
# adopted. None (the cases, the deadline pair) means the body counts only on a
# labelled issue.
FIXTURE_DRIFT_BODY_WORDS = ("drift", "pending", "out of designed state")
LOST_PODS_BODY_WORDS = ("notready", "not ready", "lost")
# How a name is found in a title or body: not preceded by a letter, digit or
# underscore ("kill" is not in "skill" nor in "deadline_kill").
NAME_START_RE = r"(?<![a-z0-9_]){name}"
# The other direction: each body quotes only its own condition's evidence
# lines, by their fixed start (public_evidence). health.py's evidence also
# carries per-case collapse lines whenever a case clears the shared-break
# floors (a body naming those cases would be adopted as the tracker of a
# break that fires later) and the watched periodics' lines, which quote a
# build log's last error line; the repository is public, and the incident
# brief carries the rest. The fixture scan's lines start with the role
# (health's scan loop: "<role> drifted on N pool project(s) …").
DEADLINE_EVIDENCE_PREFIX = "deadline kills:"
LOST_PODS_EVIDENCE_PREFIX = EVIDENCE_LOST_PODS
FIXTURE_DRIFT_EVIDENCE_PREFIX = "{role} " + FIXTURE_SCAN.verb + " "
# A second layer under the prefixes: the lines that grade a case
# (health.shared_break's per-case collapse line, its coverage line and the
# PR-caused lines, which health.assess concatenates into health["evidence"]
# whether or not the break fires) are dropped from every body.
PUBLIC_EVIDENCE_DROP_RE = re.compile("|".join((re.escape(EVIDENCE_CASE_COLLAPSE), "^" + re.escape(EVIDENCE_CASES_EXPLAIN), "^" + re.escape(EVIDENCE_PR_CAUSED))))
# GitHub rejects a longer title; the node list is compacted, then dropped
# for a count, to stay under it.
TITLE_MAX_CHARS = 256
# GitHub's issue body limit; a pool-wide drift with a repair block per
# (project, finding) can pass it, and a body that is refused files nothing.
ISSUE_BODY_MAX_CHARS = 65536
# What the pool-drift body leaves under that limit for the infra-owner line
# Tracker.addressed appends (INFRA_ADDRESSEE with two logins).
ADDRESSEE_RESERVE_CHARS = 256
POOL_DRIFT_PROJECTS_OMITTED = "- … and {count} more project(s) omitted to fit the issue; pool-state.json carries every project's repair command (docs/ci-health.md, The pool-state scan)"

# The outage issue names no failing case and quotes no evidence line: the
# repository is public, and both are on the incident brief it links. Its
# marker carries the case ids (sorted, comma-joined; an HTML comment does not
# render), which is how the bot re-finds its own issue when the title or the
# state file no longer leads to it, as the pool-drift marker does.
OUTAGE_MARKER = "<!-- kube-agents-bot:gate-outage cases={cases} -->"
OUTAGE_MARKER_RE = re.compile(r"<!-- kube-agents-bot:gate-outage cases=([^ >]*) -->")
TITLE = "Smoke gate outage since {since}"
BODY = """\
{marker}
The smoke gate (`{job}`) is in OUTAGE: a shared break turns every pull request's run red, so a red on an open PR is not that PR's code.

**Window:** since {since} ({since_iso}), {prs} PRs red so far.
**Class:** {cause} (`{condition}`).

The failing cases and the evidence are on the incident brief: {brief}

Filed automatically by the smoke health bot; edit freely. Fix PRs: reference this issue.
"""
LOST_PODS_TITLE = "Build cluster lost node(s) {nodes} at {when}: {runs} smoke runs on {prs} PRs died mid-run"
# When even the compacted names would push the title past GitHub's limit.
LOST_PODS_TITLE_MANY = "Build cluster lost {count} nodes at {when}: {runs} smoke runs on {prs} PRs died mid-run"
LOST_PODS_BODY = """\
The Prow build cluster (`kube-agents-prow`) lost the node(s) below at {when}; {runs} `{job}` runs on {prs} pull requests died mid-run. Each pod's last event is `NodeNotReady`, or the pod never uploaded a build log. Nothing about those pull requests is implied.

**Nodes**

{nodes}

**Window:** {window} ({window_iso}).
**Affected PRs:** {pr_list}.
**Evidence:**

{evidence}

**Advice for authors:** nothing about your change; `/retest` once new jobs are progressing.

Incident brief: {brief}

Filed automatically by the smoke health bot; the cluster owner should check the node events and autorepair; the bot closes it when the condition clears.
"""
DEADLINE_KILL_TITLE = "Smoke gate outage: {runs} runs on {prs} PRs killed at the {minutes}-minute deadline with no verdict since {since}"
DEADLINE_KILL_BODY = """\
The smoke gate (`{job}`) is in OUTAGE: since {since} ({since_iso}), {runs} runs on {prs} pull requests ran to Prow's {minutes}-minute deadline and were killed with no eval verdict. Nothing is being graded, so no pull request can pass, and a red on an open PR from this window is not that PR's code.

**Window:** {window} ({window_iso}).
**Affected PRs:** {pr_list}.
**Evidence:**

{evidence}

**Advice for authors:** don't retest until the Chat space reports the gate healthy; a run started now ends the same way.

The rest of the evidence (any case collapsing underneath the kills) is in the brief.

**For whoever picks this up:** each killed run's `build-log.txt` shows how far its units got (on 2026-09-22 every unit reached the delegation ceiling, https://github.com/gke-labs/kube-agents/issues/1880); the gateway and dispatcher lines in the eval project's Cloud Logging say what the workers were doing. Recovery is reported after {recovery} runs with a verdict, green or red, on distinct PRs.

Incident brief: {brief}

Filed automatically by the smoke health bot; edit freely. Fix PRs: reference this issue.
"""
FIXTURE_DRIFT_TITLE = "Seeded fleet drift: {roles} out of designed state on {projects} pool {noun} since {since}"
PROJECT_NOUN = ("project", "projects")
FIXTURE_DRIFT_BODY = """\
The seeded fleet's fixture role(s) below are present but not in the state the cases depend on, on the pool projects named, and have been so on two consecutive hourly scans. The presubmit and the nightly run the same check on their own lease and record each case whose grade depends on a drifted role as infrastructure (`fixture-drift:<role>`) instead of running it, so while the drift lasts those cases red no pull request and guard nothing either. A red on such a case comes only from a run whose own scan could not read the role; that red is the fixture's, not the pull request's. The repair below puts the cases back in the gate.

**Drifted roles**

{roles}

**Per project** (the assertion from `bench/tf/fleet/fixtures.json`, and what the scan observed)

{projects}

**Window:** since {since} ({since_iso}); latest scan {scanned_at}.
**Evidence:**

{evidence}

**Reconcile:** the daily `ci-kube-agents-fleet-reconcile-daily` run re-applies `bench/tf/fleet` in each project named (08:30 UTC; `docs/ci-pool-projects.md` 6.2), and the scan after it confirms. To repair sooner, run `python3 hack/fleet_reconcile.py --project <project>` from a `main` checkout under a Boskos lease (`bench/tf/fleet/README.md`, "State and reconcile"); never apply a branch. (For `stalled-controller` drift where the workload started during an in-cluster heal, re-apply plans no changes: delete the pod in `seeded-stall` and if the condition reason remains `NewReplicaSetAvailable`, replace the Deployment rather than `rollout restart`. `default-pool-headroom` is another exception: it reads capacity, not an unapplied stack; while seeded-a's default pool is below the 100m headroom margin the scan keeps for the next fixtures, a re-apply changes nothing and the pool's size in `bench/tf/fleet/main.tf`, `seeded_a_default`, is the fix: if a size change has just merged, the postsubmit reconcile is rolling it project by project and the scans clear as it lands. Three drift lines no re-apply clears, by their assertion rather than their role, and a hand run of `hack/fleet_reconcile.py --drifted` skips a project whose only drift is these: a line reading `age_hours_ge` is a cluster under its age gate, seeded-c's `createTime` under 24 hours old, which clears itself at `createTime` plus 24 hours, so retest after then; a `version-laggard` or `version-offered-off-channel` line reading `not_ahead_of_channel` and "newer than every" is seeded-b running a patch newer than any its channel offers for that minor, which `seeded_b_pin.py` holds until REGULAR ships a newer patch of that minor; sooner, re-create seeded-b under a lease (`bench/tf/fleet/README.md`, the recovery); a `declared-*` line reading `as_seeded` is the pool repository's declared-intent note not the one provisioning seeds, and the drift line names the command that prints its replacement.)

Incident brief: {brief}

Filed automatically by the smoke health bot; the daily reconcile re-applies the stack in the projects named, and the bot comments here when a scan reads them healthy; the bot closes it when the condition clears.
"""
POOL_DRIFT_TITLE = "Pool drift: {findings} on {projects} pool {noun} since {since}"
# Four finding ids pass GitHub's title limit; the count stands in.
POOL_DRIFT_TITLE_MANY = "Pool drift: {count} findings on {projects} pool {noun} since {since}"
# The bot's own pool-drift issue carries this, with the ids that fired, so it
# can re-find it when the title has fallen back to a count. The ids live in
# the marker rather than being matched over the body, because the body also
# quotes the evidence, which names findings that did not fire.
# A `<check>/failed` finding (the verifier's fallback for a check that failed
# without naming one) carries no command; the issue says so beside the lines.
POOL_NO_REPAIR_LINE = "repair: none recorded; the check failed without naming one, and the lines above are what it saw"
POOL_DRIFT_MARKER = "<!-- kube-agents-bot:pool-drift {findings} -->"
POOL_DRIFT_MARKER_RE = re.compile(r"<!-- kube-agents-bot:pool-drift ([^ >]*) -->")
POOL_DRIFT_BODY = """\
{marker}
The hourly pool-state scan (`scripts/eval_dashboard/pool_state.py`, which runs `scripts/verify_ci_pool_project.py`'s read-only checks against every pool project) found the pool projects below no longer shaped the way the verifier requires, on two consecutive hourly scans or on three projects at once. Nothing in the presubmit runs this check and nothing acts on a pool drift, {consequence}

**Findings**

{findings}

**Per project** (what the scan observed, and the command that repairs it; a line starting `# confirm first:` removes something and is yours to confirm)

{projects}

**Window:** since {since} ({since_iso}); latest scan {scanned_at}.
**Evidence:**

{evidence}

**Repair:** run each project's command above, then wait for the next hourly scan or run `python3 scripts/verify_ci_pool_project.py --project-id <project>` (docs/ci-health.md, "The pool-state scan"; docs/ci-pool-projects.md section 3 for the IAM bundles).

Incident brief: {brief}

Filed automatically by the smoke health bot; whoever holds the pool should run the repairs in the projects named; the bot closes it when the condition clears.
"""
# POOL_DRIFT_BODY's consequence for a pull request, by whether a leased run
# reds on the findings; health.py's incident carries the split (pool_drift_split:
# `reds_runs`, `passes_leases` from the verifier's LEASE_SILENT_FINDINGS, and
# `reds_runs_projects`). When both kinds fire, the 403 sentence counts only
# the projects a finding a run reds on is on; the per-project blocks below it
# say which those are.
POOL_DRIFT_REDS_RUNS = (
    "so a run that leases one of these projects fails on the missing grant, API, key or cluster -- a 403 or a missing"
    " resource in the agent's transcript -- and that red is the pool's, not the pull request's. A retest is worth it only after the repair below."
)
POOL_DRIFT_REDS_RUNS_BESIDE = (
    "so a run that leases a project below with {findings} ({count} of the {total}) fails on the missing grant, API, key or cluster -- a 403 or a missing"
    " resource in the agent's transcript -- and that red is the pool's, not the pull request's; {silent} on its own reds no run, so a red on one of the"
    " others is the pull request's to read. A retest is worth it only after the repair below."
)
POOL_DRIFT_PASSES_LEASES = (
    "and a run that leases one of these projects passes with the gap: {findings} reds no run (the install serves and grades;"
    " only what the finding names is missing), so a 403 or a missing-resource red there is the pull request's to read, not the"
    " pool's, and nothing on a pull request waits for the repair below."
)
RECOVERY_COMMENT = "Healthy again after {lasted}; bot will not close it."
RECOVERY_CLOSE_COMMENT = "Healthy again after {lasted}; closing (filed by the bot; reopen if the cause is still live)."
CLEARED_COMMENT = "{what} cleared at {when} (health.json no longer shows the condition); bot will not close it."
CLEARED_CLOSE_COMMENT = "{what} cleared at {when} (health.json no longer shows the condition); closing (filed by the bot; reopen if the cause is still live)."
# The subject of the cleared comment, by the condition the issue was filed for.
CONDITION_WORDS = {
    CONDITION_LOST_PODS: "The lost nodes",
    CONDITION_FIXTURE_DRIFT: "The fixture drift",
    CONDITION_POOL_DRIFT: "The pool drift",
    CONDITION_DEADLINE_KILL: "The deadline kills",
}
CONDITION_WORDS_DEFAULT = "The break"
NO_EVIDENCE = "- (none recorded)"
UNKNOWN_NODE = "(node name not recorded)"


def log(message: str) -> None:
    print(message, file=sys.stderr)


def infra_addressees(path: pathlib.Path = DOMAINS_FILE) -> tuple[str | None, str | None]:
    """``(infra_owner, infra_backup)`` from domains.yaml; ``None`` for one
    the file does not carry, or when it cannot be read."""
    try:
        text = path.read_text()
    except OSError:
        return None, None
    found = [re.search(TOP_LEVEL_KEY_RE.format(key=key), text, re.MULTILINE) for key in (INFRA_OWNER_KEY, INFRA_BACKUP_KEY)]
    return tuple(m.group(2) if m and m.group(2).lower() not in YAML_NON_LOGINS else None for m in found)


def names_all(text: str, names: list[str]) -> bool:
    """Every name appears in the text, each starting on its own: not inside
    a longer word ("kill" in "skill") while still matching a longer form
    ("killed", or a case name as the stem of a sibling's)."""
    lowered = (text or "").lower()
    return bool(names) and all(re.search(NAME_START_RE.format(name=re.escape(name.lower())), lowered) for name in names)


def label_names(payload: dict) -> set[str]:
    """An issue payload's label names (GitHub sends objects; a test may send strings)."""
    return {label.get("name") if isinstance(label, dict) else label for label in payload.get("labels") or []}


def as_issue(payload: dict | None, condition: str | None = None) -> dict | None:
    """{number, url, condition} for a GitHub issue payload; the condition
    records which incident kind the issue belongs to (health.issue_for)."""
    if not isinstance(payload, dict) or not payload.get("number"):
        return None
    issue = {"number": int(payload["number"]), "url": payload.get("html_url") or ""}
    if condition:
        issue["condition"] = condition
    return issue


def render_title(health: dict, since_text: str) -> str:
    return TITLE.format(since=since_text)


def render_body(health: dict, since_text: str, brief_link: str) -> str:
    incident = health.get("incident") or {}
    return BODY.format(
        marker=OUTAGE_MARKER.format(cases=",".join(sorted(health.get("failing_cases") or []))),
        job=JOB_NAME,
        since=since_text,
        since_iso=health.get("since") or "?",
        prs=len(incident.get("prs") or []),
        cause=public_cause(health),
        condition=health.get("condition") or "?",
        brief=brief_link,
    )


def compact_nodes(names: list[str]) -> str:
    """The node names for a title: one in full, several as their shared
    prefix plus the suffixes
    ("gke-kube-agents-prow-default-pool-eb220b2a-{er33,pe72,sgnk}")."""
    if not names:
        return UNKNOWN_NODE
    if len(names) == 1:
        return names[0]
    prefix = names[0]
    for name in names[1:]:
        while not name.startswith(prefix):
            prefix = prefix[:-1]
    cut = prefix.rfind("-") + 1
    if cut == 0:
        return ", ".join(names)
    return prefix[:cut] + "{" + ",".join(name[cut:] for name in names) + "}"


def render_lost_pods_title(health: dict, when_text: str) -> str:
    incident = health.get("incident") or {}
    nodes = sorted(incident.get("nodes") or {})
    fields = {"when": when_text, "runs": incident.get("runs", 0), "prs": len(incident.get("prs") or [])}
    title = LOST_PODS_TITLE.format(nodes=compact_nodes(nodes), **fields)
    if len(title) > TITLE_MAX_CHARS:
        title = LOST_PODS_TITLE_MANY.format(count=len(nodes), **fields)
    return title


# A pull request as health.py's evidence lines write it (`_pr_list`): "#N",
# which resolves against whichever repository the issue is filed in.
PR_REF_RE = re.compile(r"(?<![\w/#])#(\d+)(?!\w)")


def public_evidence(health: dict, prefixes: tuple[str, ...] | None = None) -> list[str]:
    """``health["evidence"]`` as a public body may quote it: given
    ``prefixes``, only the lines that start with one of them (the condition's
    own), never a line that grades a case (PUBLIC_EVIDENCE_DROP_RE), and,
    once the bots file in another repository, every "#N" pull request as
    its full URL in SOURCE_REPO, where the pull requests stay (a "#N" in an
    issue filed elsewhere would resolve there)."""
    lines = [str(line) for line in health.get("evidence") or []]
    if prefixes is not None:
        lines = [line for line in lines if line.startswith(prefixes)]
    lines = [line for line in lines if not PUBLIC_EVIDENCE_DROP_RE.search(line)]
    if ghcli.DEFAULT_REPO == ghcli.SOURCE_REPO:
        return lines
    return [PR_REF_RE.sub(lambda m: ghcli.pr_url(ghcli.SOURCE_REPO, m.group(1)), line) for line in lines]


def render_lost_pods_body(health: dict, when_text: str, window_text: str, brief_link: str) -> str:
    incident = health.get("incident") or {}
    nodes = incident.get("nodes") or {}
    prs = incident.get("prs") or []
    evidence = [f"- {line}" for line in public_evidence(health, (LOST_PODS_EVIDENCE_PREFIX,))]
    return LOST_PODS_BODY.format(
        job=JOB_NAME,
        when=when_text,
        runs=incident.get("runs", 0),
        prs=len(prs),
        nodes="\n".join(f"- `{name}` ({count} {'run' if count == 1 else 'runs'})" for name, count in sorted(nodes.items())) or f"- {UNKNOWN_NODE}",
        window=window_text,
        window_iso=f"{incident.get('window_start') or '?'} – {incident.get('window_end') or '?'}",
        pr_list=", ".join(ghcli.pr_url(ghcli.SOURCE_REPO, pr) for pr in prs) or "none recorded",
        evidence="\n".join(evidence) or NO_EVIDENCE,
        brief=brief_link,
    )


def render_deadline_kill_title(health: dict, since_text: str) -> str:
    incident = health.get("incident") or {}
    return DEADLINE_KILL_TITLE.format(runs=incident.get("runs", 0), prs=len(incident.get("prs") or []), minutes=DEADLINE_MINUTES, since=since_text)


def render_deadline_kill_body(health: dict, since_text: str, window_text: str, brief_link: str) -> str:
    incident = health.get("incident") or {}
    prs = incident.get("prs") or []
    evidence = [f"- {line}" for line in public_evidence(health, (DEADLINE_EVIDENCE_PREFIX,))]
    return DEADLINE_KILL_BODY.format(
        job=JOB_NAME,
        since=since_text,
        # The same instant as `since_text`: the outage's first kill, not the
        # tick that declared the state after the third.
        since_iso=incident.get("first_kill") or incident.get("window_start") or health.get("since") or "?",
        runs=incident.get("runs", 0),
        prs=len(prs),
        minutes=DEADLINE_MINUTES,
        window=window_text,
        window_iso=f"{incident.get('window_start') or '?'} – {incident.get('window_end') or '?'}",
        pr_list=", ".join(ghcli.pr_url(ghcli.SOURCE_REPO, pr) for pr in prs) or "none recorded",
        evidence="\n".join(evidence) or NO_EVIDENCE,
        recovery=RECOVERY_RUNS,
        brief=brief_link,
    )


def render_fixture_drift_title(health: dict, since_text: str) -> str:
    incident = health.get("incident") or {}
    roles = list(incident.get("roles") or [])
    projects = list(incident.get("projects") or [])
    return FIXTURE_DRIFT_TITLE.format(
        roles=", ".join(roles) or "fixture role(s)",
        projects=len(projects),
        noun=PROJECT_NOUN[len(projects) != 1],
        since=since_text,
    )


def render_fixture_drift_body(health: dict, since_text: str, brief_link: str) -> str:
    incident = health.get("incident") or {}
    roles = list(incident.get("roles") or [])
    drift = incident.get("drift") or {}
    evidence = [f"- {line}" for line in public_evidence(health, tuple(FIXTURE_DRIFT_EVIDENCE_PREFIX.format(role=role) for role in roles))]
    per_project = []
    for project in sorted(drift):
        per_project.append(f"- `{project}`")
        for role, lines in sorted((drift.get(project) or {}).items()):
            per_project.append(f"  - `{role}`")
            per_project.extend(f"    - {line}" for line in lines or ["(no detail recorded)"])
    return FIXTURE_DRIFT_BODY.format(
        roles="\n".join(f"- `{role}`" for role in roles) or "- (none recorded)",
        projects="\n".join(per_project) or "- (none recorded)",
        since=since_text,
        since_iso=health.get("since") or "?",
        scanned_at=incident.get("window_start") or "?",
        evidence="\n".join(evidence) or NO_EVIDENCE,
        brief=brief_link,
    )


def render_pool_drift_title(health: dict, since_text: str) -> str:
    incident = health.get("incident") or {}
    findings = list(incident.get("roles") or [])
    projects = list(incident.get("projects") or [])
    noun = PROJECT_NOUN[len(projects) != 1]
    title = POOL_DRIFT_TITLE.format(findings=", ".join(findings) or "finding(s)", projects=len(projects), noun=noun, since=since_text)
    if len(title) > TITLE_MAX_CHARS:
        title = POOL_DRIFT_TITLE_MANY.format(count=len(findings), projects=len(projects), noun=noun, since=since_text)
    return title


# The pool scan's evidence lines: the finding ids, or the pool scan's own
# wording ("<id> found on N pool project(s)", "pool-state scan …"). The
# fixture scan's lines say "drifted on" and name fixture roles, and the
# fixture tracker adopts an open issue whose body names its roles, so
# quoting them here would hand it the pool's ticket.
POOL_EVIDENCE_MARKERS = (" found on ", "pool-state", "pool drift")


def _pool_evidence(lines, findings):
    kept = []
    for line in lines:
        text = str(line)
        if any(finding in text for finding in findings) or any(marker in text.lower() for marker in POOL_EVIDENCE_MARKERS):
            kept.append(text)
    return kept


def render_pool_drift_body(health: dict, since_text: str, brief_link: str) -> str:
    incident = health.get("incident") or {}
    findings = list(incident.get("roles") or [])
    loud, silent, loud_projects = pool_drift_split(incident)
    if silent and not loud:
        consequence = POOL_DRIFT_PASSES_LEASES.format(findings=", ".join(silent))
    elif silent:
        consequence = POOL_DRIFT_REDS_RUNS_BESIDE.format(
            findings=", ".join(loud), count=len(loud_projects), total=len(incident.get("projects") or []), silent=", ".join(silent)
        )
    else:
        consequence = POOL_DRIFT_REDS_RUNS
    drift = incident.get("drift") or {}
    repairs = incident.get("repairs") or {}
    evidence = [f"- {line}" for line in _pool_evidence(public_evidence(health), findings)]
    blocks = []
    for project in sorted(drift):
        block = [f"- `{project}`"]
        for finding, lines in sorted((drift.get(project) or {}).items()):
            block.append(f"  - `{finding}`")
            block.extend(f"    - {line}" for line in lines or ["(no detail recorded)"])
            repair = (repairs.get(project) or {}).get(finding)
            if repair:
                block.append("    - repair:")
                block.append("      ```")
                block.extend(f"      {line}" for line in str(repair).splitlines())
                block.append("      ```")
            else:
                block.append(f"    - {POOL_NO_REPAIR_LINE}")
        blocks.append("\n".join(block))

    def render(kept):
        omitted = len(blocks) - len(kept)
        projects = list(kept) + ([POOL_DRIFT_PROJECTS_OMITTED.format(count=omitted)] if omitted else [])
        return POOL_DRIFT_BODY.format(
            marker=POOL_DRIFT_MARKER.format(findings=",".join(findings)),
            consequence=consequence,
            findings="\n".join(f"- `{finding}`" for finding in findings) or "- (none recorded)",
            projects="\n".join(projects) or "- (none recorded)",
            since=since_text,
            since_iso=health.get("since") or "?",
            scanned_at=incident.get("window_start") or "?",
            evidence="\n".join(evidence) or NO_EVIDENCE,
            brief=brief_link,
        )

    # Whole projects are dropped from the end until the body fits GitHub's
    # limit; the findings list, the evidence and the marker always stay.
    kept = list(blocks)
    body = render(kept)
    while len(body) > ISSUE_BODY_MAX_CHARS - ADDRESSEE_RESERVE_CHARS and kept:
        kept.pop()
        body = render(kept)
    return body


class Tracker:
    def __init__(self, gh, infra: tuple[str | None, str | None] | None = None):
        # `gh` is the issues repository: the listing, the adoption and the
        # filing. A carried issue is addressed where its `url` says it lives
        # (gh_for): an episode that began before the issues repository was
        # set still carries this repository's issue.
        self.gh = gh
        self._repo_gh = {gh.repo: gh} if gh is not None else {}
        self.infra_owner, self.infra_backup = infra if infra is not None else infra_addressees()
        # One tick's reads: the open-issue list and each carried issue, once.
        self._open_issues: list | None = None
        self._lookups: dict[tuple[str, int], dict | None] = {}
        # Issue numbers the episode already carries: never adopted a second
        # time for another condition (ensure's `skip`).
        self._skip: set[int] = set()

    def open_issues(self) -> list:
        if self._open_issues is None:
            issues = self.gh.call("GET", self.gh.path(OPEN_ISSUES_PATH), paginate=True)
            self._open_issues = [issue for issue in issues or [] if isinstance(issue, dict) and not issue.get("pull_request")]
        return self._open_issues

    def gh_for(self, issue: dict | None):
        """The Gh for the repository a carried issue lives in (ghcli.issue_repo);
        None when the tracker has no Gh at all."""
        if self.gh is None:
            return None
        repo = ghcli.issue_repo(issue)
        if repo not in self._repo_gh:
            self._repo_gh[repo] = ghcli.Gh(repo, self.gh.runner, dry_run=self.gh.dry_run, binary=self.gh.binary)
        return self._repo_gh[repo]

    def lookup(self, issue: dict | None) -> dict | None:
        """The issue's current GitHub payload (state, author, body,
        closed_at); None when it cannot be read this tick."""
        number = (issue or {}).get("number")
        if not number:
            return None
        gh = self.gh_for(issue)
        if gh is None:
            return None
        key = (gh.repo, number)
        if key not in self._lookups:
            payload = gh.call("GET", gh.path(ISSUE_PATH.format(number=number)))
            self._lookups[key] = payload if isinstance(payload, dict) and payload.get("number") else None
        return self._lookups[key]

    def is_open(self, issue: dict | None) -> bool | None:
        """True / False by the issue's state; None when it could not be read,
        which keeps it (a failed read is not a close)."""
        payload = self.lookup(issue)
        return None if payload is None else payload.get("state") == ISSUE_STATE_OPEN

    def closed_at(self, issue: dict | None):
        return parse_iso((self.lookup(issue) or {}).get("closed_at"))

    def bot_filed(self, issue: dict | None) -> bool:
        payload = self.lookup(issue) or {}
        body = payload.get("body") if isinstance(payload.get("body"), str) else ""
        return (payload.get("user") or {}).get("login") in BOT_LOGINS or any(mark in body for mark in BOT_BODY_MARKS)

    def addressed(self, payload: dict, refused: bool = False) -> dict:
        """An infrastructure issue's payload, assigned to the infra owner and
        mentioning the backup; unchanged when domains.yaml names no owner.
        ``refused``: the unassigned retry, which names the owner as refused
        without pinging them."""
        if not self.infra_owner:
            return payload
        backup = INFRA_BACKUP_NOTE.format(backup=self.infra_backup) if self.infra_backup else ""
        line = (INFRA_ADDRESSEE_REFUSED if refused else INFRA_ADDRESSEE).format(owner=self.infra_owner, backup=backup)
        body = f"{payload['body'].rstrip()}\n\n{line}\n"
        return dict(payload, body=body) if refused else dict(payload, body=body, assignees=[self.infra_owner])

    def file_addressed(self, payload: dict):
        """POST an infrastructure issue addressed to the infra owner. When
        GitHub refuses the assignee, POST it once more without one, so a
        login GitHub will not assign costs the assignment and never the
        issue. Any other failure files nothing this tick, as before."""
        addressed = self.addressed(payload)
        created = self.gh.call("POST", self.gh.path(ISSUES_PATH), addressed)
        if created is None and "assignees" in addressed and not self.gh.dry_run and self.gh.refused(ASSIGNEES_FIELD):
            log(f"warning: filing the issue assigned to {self.infra_owner} failed; retrying unassigned")
            created = self.gh.call("POST", self.gh.path(ISSUES_PATH), self.addressed(payload, refused=True))
        return created

    def existing(
        self, names: list[str], title_only: bool = False, marker: re.Pattern | None = None, body_words: tuple[str, ...] | None = None, labelled_only: bool = False
    ) -> dict | None:
        """An open issue whose title or body names every one of `names` (the
        failing cases, or the lost nodes) -- a human got there first; it is
        labelled `presubmit-gate` on adoption. A title match counts on any
        issue (`labelled_only`: on a `presubmit-gate` one, for names that are
        plain words); a body match on a `presubmit-gate` issue, or on an
        unlabelled one whose body also carries one of `body_words`, the
        condition's own vocabulary (None: never). `title_only` for names too
        common in bot-filed bodies; `marker` for the bot's own issue of one
        kind, matched on the ids its marker carries and nothing else."""
        for issue in self.open_issues():
            labelled = LABEL in label_names(issue)
            title, body = issue.get("title", ""), issue.get("body") or ""
            if issue.get("number") in self._skip or NEVER_ADOPT_LABELS & label_names(issue) or NEVER_ADOPT_MARKER in body or (labelled_only and not labelled):
                continue
            if marker is not None:
                found = marker.search(body)
                if found and set(names) <= set(found.group(1).split(",")):
                    return self.adopt(issue)
                continue
            if names_all(title, names):
                return self.adopt(issue)
            if title_only:
                continue
            if not labelled and not (body_words and any(word in body.lower() for word in body_words)):
                continue
            if names_all(f"{title}\n{body}", names):
                return self.adopt(issue)
        return None

    def adopt(self, payload: dict) -> dict | None:
        """The found issue as the tracker, labelled so a reader filtering on
        `presubmit-gate` sees it; a failed label write adopts it anyway."""
        if LABEL not in label_names(payload):
            self.gh.call("POST", self.gh.path(LABELS_PATH.format(number=payload["number"])), {"labels": [LABEL]})
        return as_issue(payload)

    def ensure(self, health: dict, now, since_text: str, brief_link: str, window_text: str | None = None, skip=()) -> dict | None:
        """The issue to cite: a human's if one names these cases (or, for
        lost pods, these nodes; for deadline kills, the two title words),
        else a new one. `since_text` is the incident's start on the reader's
        clock; `window_text` the span of the losses or kills, for those two
        bodies. `skip` is the numbers the episode already carries: the bot's
        own fixture or node issue quotes its own evidence lines only
        (public_evidence) and must not become the break's tracker as well, or
        its close under the live break takes the break's citation with it."""
        self._skip = {int(number) for number in skip}
        condition = health.get("condition")
        if condition == CONDITION_LOST_PODS:
            return self._ensure_lost_pods(health, since_text, window_text or since_text, brief_link)
        if condition == CONDITION_FIXTURE_DRIFT:
            return self._ensure_fixture_drift(health, since_text, brief_link)
        if condition == CONDITION_POOL_DRIFT:
            return self._ensure_pool_drift(health, since_text, brief_link)
        if condition == CONDITION_DEADLINE_KILL:
            return self._ensure_deadline_kill(health, since_text, window_text or since_text, brief_link)
        cases = list(health.get("failing_cases") or [])
        if not cases:
            return None
        # The bot's own by its marker (the body names no case otherwise),
        # else a human's that names every case.
        found = self.existing(cases, marker=OUTAGE_MARKER_RE) or self.existing(cases)
        if found:
            log(f"tracking issue: adopting open #{found['number']} (names every failing case)")
            return dict(found, condition=condition) if condition else found
        payload = {"title": render_title(health, since_text), "body": render_body(health, since_text, brief_link), "labels": [LABEL]}
        created = as_issue(self.gh.call("POST", self.gh.path(ISSUES_PATH), payload), condition)
        if created:
            log(f"tracking issue: filed #{created['number']}")
        return created

    def _ensure_lost_pods(self, health: dict, when_text: str, window_text: str, brief_link: str) -> dict | None:
        nodes = sorted((health.get("incident") or {}).get("nodes") or {})
        found = self.existing(nodes, body_words=LOST_PODS_BODY_WORDS) if nodes else None
        if found:
            log(f"tracking issue: adopting open #{found['number']} (names every lost node)")
            return dict(found, condition=CONDITION_LOST_PODS)
        payload = {
            "title": render_lost_pods_title(health, when_text),
            "body": render_lost_pods_body(health, when_text, window_text, brief_link),
            "labels": [LABEL],
        }
        created = as_issue(self.file_addressed(payload), CONDITION_LOST_PODS)
        if created:
            log(f"tracking issue: filed #{created['number']} for the cluster owner")
        return created

    def _ensure_deadline_kill(self, health: dict, since_text: str, window_text: str, brief_link: str) -> dict | None:
        found = self.existing(list(DEADLINE_KILL_NAMES), title_only=True, labelled_only=True)
        if found:
            log(f"tracking issue: adopting open #{found['number']} (its title names the deadline kills)")
            return dict(found, condition=CONDITION_DEADLINE_KILL)
        payload = {
            "title": render_deadline_kill_title(health, since_text),
            "body": render_deadline_kill_body(health, since_text, window_text, brief_link),
            "labels": [LABEL],
        }
        created = as_issue(self.file_addressed(payload), CONDITION_DEADLINE_KILL)
        if created:
            log(f"tracking issue: filed #{created['number']} for the gate's deadline kills")
        return created

    def _ensure_fixture_drift(self, health: dict, since_text: str, brief_link: str) -> dict | None:
        roles = sorted((health.get("incident") or {}).get("roles") or [])
        found = self.existing(roles, body_words=FIXTURE_DRIFT_BODY_WORDS) if roles else None
        if found:
            log(f"tracking issue: adopting open #{found['number']} (names every drifted role)")
            return dict(found, condition=CONDITION_FIXTURE_DRIFT)
        payload = {
            "title": render_fixture_drift_title(health, since_text),
            "body": render_fixture_drift_body(health, since_text, brief_link),
            "labels": [LABEL],
        }
        created = as_issue(self.file_addressed(payload), CONDITION_FIXTURE_DRIFT)
        if created:
            log(f"tracking issue: filed #{created['number']} for the fleet owner")
        return created

    def _ensure_pool_drift(self, health: dict, since_text: str, brief_link: str) -> dict | None:
        # Title only: bot-filed bodies quote the evidence, which carries
        # every finding line whether or not it fires.
        findings = sorted((health.get("incident") or {}).get("roles") or [])
        found = self.existing(findings, title_only=True) if findings else None
        if not found and findings:
            # The bot's own, when its title fell back to a count.
            found = self.existing(findings, marker=POOL_DRIFT_MARKER_RE)
        if found:
            log(f"tracking issue: adopting open #{found['number']} (it names every finding)")
            return dict(found, condition=CONDITION_POOL_DRIFT)
        payload = {
            "title": render_pool_drift_title(health, since_text),
            "body": render_pool_drift_body(health, since_text, brief_link),
            "labels": [LABEL],
        }
        created = as_issue(self.file_addressed(payload), CONDITION_POOL_DRIFT)
        if created:
            log(f"tracking issue: filed #{created['number']} for the pool owner")
        return created

    def recovered(self, issue: dict, lasted: str) -> bool:
        """The recovery's comment on every issue of the episode; the bot's
        own are closed with it. False, with nothing written, when the issue
        could not be read this tick: whose it is decides the close."""
        if self.lookup(issue) is None:
            return False
        close = self.bot_filed(issue)
        return self._settle(issue, (RECOVERY_CLOSE_COMMENT if close else RECOVERY_COMMENT).format(lasted=lasted), close)

    def cleared(self, issue: dict, when_text: str) -> bool:
        """The comment when the issue's own condition stopped firing while the
        gate reports another; the bot's own are closed with it. False, with
        nothing written, when the issue could not be read this tick."""
        if self.lookup(issue) is None:
            return False
        close = self.bot_filed(issue)
        what = CONDITION_WORDS.get((issue or {}).get("condition"), CONDITION_WORDS_DEFAULT)
        return self._settle(issue, (CLEARED_CLOSE_COMMENT if close else CLEARED_COMMENT).format(what=what, when=when_text), close)

    def _settle(self, issue: dict, comment: str, close: bool) -> bool:
        """True when every write landed. A close that failed after its
        comment is retried next tick, comment included: a second comment on
        a rare failure costs less than a bot issue left open saying
        "closing"."""
        number = (issue or {}).get("number")
        if not number:
            return False
        gh = self.gh_for(issue)
        if gh is None:
            return False
        response = gh.call("POST", gh.path(COMMENTS_PATH.format(number=number)), {"body": comment})
        if not close:
            return response is not None
        # A dry run prints both writes; a real one closes only after the comment landed.
        if response is None and not gh.dry_run:
            return False
        closed = gh.call("PATCH", gh.path(ISSUE_PATH.format(number=number)), dict(CLOSE_PAYLOAD))
        return response is not None and closed is not None
