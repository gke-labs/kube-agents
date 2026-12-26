## Summary

<!--
One paragraph, in plain prose, explaining what this PR does — what a reviewer would
want to know before reading the diff. Write it for a human, not as a bullet list or a
restatement of the commit message.
-->

## Why This Change

<!--
The problem, motivation, or user need this PR addresses, and what stays broken without
it. Impact belongs here too — say it once, in the place that already explains why the
problem is worth fixing.
-->

## What Changed

<!--
The important behaviour, interface, or workflow changes. GitHub's "Files changed" tab
already lists every file, so name one only where the reviewer needs to know why that
file matters.
-->

-

## Context

<!-- Include related issues, PRs, follow-up work, or other background. -->

## Bug Fix: Preventing Recurrence

<!--
Required when this PR fixes a bug, which includes every `fix` type, scoped or not.
Otherwise write "Not a bug fix."

- Why it shipped: the test, check, or review step that should have caught the bug, and
  why it did not.
- What catches it now: the test, eval case, or check that fails if the bug comes back,
  and that fails without the fix: seen by you, or on record for an `expected_fail` case
  this change flips. An existing case counts; name it.
- Where else it lives: other places the same mistake could be, and whether you checked
  them or the guard covers them.

If nothing automated can catch it, say why and what stands in for it.

Full contract: AGENTS.md, "Pull Request Hygiene", plus .agents/rules/pre_pr_review.md
for the mechanics.
-->

-

## Testing

<!-- Automated checks: unit tests, builds, `make docs-check`, `prettier --check`.
A new or changed test: the line `scripts/dev/repeat_under_load.sh` printed, one per test command.
A version this PR introduces (dependency, tool, image, GitHub Action): what `make new-pins LATEST=1`
printed, with the reason beside a `behind`, `ahead` or `not checked` line; `current`, `cooldown` and
`floor` need none (.agents/rules/dependency_pins.md). -->

-

### Live validation

<!--
Required: an empty section is not an answer. Three forms, by what the change touches:

- It changes what an agent does (prompt, SOP, skill, tool, runtime path, a fix for agent
  behaviour, or a chart/operator/config change that alters it): the eval loop is the live
  validation. Name the case (new or existing); the red run against `main` (install and commit,
  the failing check's name, the run's build id or path); the three green runs against this
  branch; where the case is registered. Mechanics: .agents/rules/eval_driven_development.md.
  The section names the outcome and where the record is, nothing from inside it:
  .agents/rules/public_surfaces.md. A case you file for a gap someone else owns lands
  red and marked `expected_fail: true`; the fix that flips it cites that record (same file,
  "When the fix is not yours"). "No cluster" is not an answer: every contributor has a dev
  project. Or, for a deterministic guard or a failure that didn't turn red on demand, the
  exemption and its record (same file, "When it applies"). Or, for Hermes removal work that
  ships only behind a canary row not yet replacing its Hermes job, with nothing it changes live
  on merge, the follow-up issue that will carry the case (same file, the Hermes-removal
  deferral, which says what the flipping pull request carries).
- It changes runtime behaviour but not what an agent does (operator, chart, installer, image):
  describe how it was exercised against a real, running kube-agents installation — which
  install (cluster, image tag, operator version), what you did, and what you observed at each
  layer the change claims to touch: the CR `.status`, the Deployment env, the file or process
  inside the pod.
- It cannot reach a running installation (docs, CI, pool/fleet/Prow infrastructure, the bench
  harness under `bench/kube_agents_bench/`): write "Not live-tested" and say why.

Prove the mechanism, not a coincidence: if the new behaviour happens to match the old
default, set something distinctly different, then revert and confirm it goes back.

Say plainly what you could NOT cover and why, and confirm any test artifacts were
cleaned up.

Command output stays as fenced text transcripts, not screenshots, for runtime changes; an
eval run's output stays in its run directory (.agents/rules/public_surfaces.md). Screenshots
of a changed surface go under UX change below.

If the install is shared with other agents, take the lease first: see
docs/designs/live-test-lease.md.

Re-testing after new commits folds into this section rather than stacking a round
beneath it: keep what still holds, and re-run or flag what the new commits invalidated.

Full contract: AGENTS.md, "Pull Request Hygiene", plus .agents/rules/pre_pr_review.md
for the mechanics.
-->

-

### UX change

<!--
Required when this PR changes what a user sees: a chat reply or card in Slack or Google Chat,
the docs site's rendering, the web console, or an installer prompt. Paste at least one
screenshot of the new UX, and a before shot beside it when the PR changes output that exists
today; `scripts/pr_evidence_screenshot.sh` publishes one and prints the Markdown, or drag the
image into the editor. Otherwise write "[x]" in the box below.

The `UX change has a screenshot` check fails a PR that changes a user-facing path when the body
has neither an image nor the ticked box, and editing the body re-runs it. A tick on a change a
user can see is a finding.

Full contract: AGENTS.md, "Pull Request Hygiene", plus .agents/rules/pre_pr_review.md, "UX
change", for the mechanics.
-->

- [ ] No user-visible change

## Self-Review

<!--
Required: an empty section is not an answer. You are this change's first hostile
reader, and this is where you say so. Which passes you ran — adversarial and
docs-drift, both on every change — what you looked for, what they found, and what
you did with each finding: fixed, or deliberately not, with the reason. One merged
list, not a section per pass.

"No findings" is a normal outcome and a complete answer only when you also say
what you looked for. A reason for not fixing something is an answer when it is an
argument about this change; "out of scope" and "will fix later" on their own are
not.

Run the pass in a context that did not write the change — a subagent, or a fresh
session, handed the diff range and nothing else. `/pr-preflight` spawns one per
pass. If your harness will not start one without a human's approval, ask for it.
A session that still holds the reasoning behind the diff re-derives that
reasoning instead of testing it, so it clears the errors the reasoning caused.
Name the kind of context each pass ran in.

Fix what the pass confirms and report what it only suspects, and claim no more
than you did: a Self-Review the diff contradicts is worse than none.

Re-running the pass folds into this section rather than stacking a round beneath
it: keep what still holds, re-state what the new commits changed, and drop the
superseded round rather than a finding's disposition.

Full contract: AGENTS.md, "Pull Request Hygiene", plus .agents/rules/pre_pr_review.md
for the mechanics.
-->

-

## Roster Admission

<!--
Required when this PR adds a case to hack/eval/blocking-roster.txt.
Otherwise write "Not a roster admission."
The rules are in docs/eval-gate-roster.md, "The five rules a seat meets". Rules (c), (d) and (e)
are checked by scripts/test_eval_rosters.py; these two are yours to show.

- (a) The red run: the case failing for the right reason against `main` without the fix it
  guards. Link the build or artifact and name the check that failed
  (.agents/rules/public_surfaces.md).
- (b) The misses: the runs in the case's last 20 at the current version key that failed,
  each by build id, each classified as an agent regression (with its issue) or an infra
  class the harness excludes (`rep_kind` in scripts/eval_dashboard/classify.py). No
  repetition counts or ratios (.agents/rules/public_surfaces.md). "None" is a complete
  answer when there were none.
-->

- Red run:
- Classified misses:

## Risk & Rollout

<!--
Blast radius, any new failure mode, how to revert, and anything that has to happen at
merge time. A short paragraph. "Low risk, no runtime code paths touched" is a complete
answer when it is true.
-->
