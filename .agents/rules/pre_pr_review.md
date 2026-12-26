---
# Claude Code loads this rule only beside files matching `paths`; Antigravity uses `trigger` and `description`.
paths:
  - ".github/PULL_REQUEST_TEMPLATE.md"
  - "docs/pull-request-workflow.md"
trigger: model_decision
description: "Pre-PR review and validation mechanics: running adversarial, docs-drift and chat UX reviews in a clean context, live validation, repeating a new or changed test under load, UX-change screenshots, bug-fix recurrence, and keeping PR sections current."
---

# Pre-PR review mechanics

[`AGENTS.md`](../../AGENTS.md) owns the rules below — that adversarial self-review, docs-drift
review, live validation, the chat UX pass when chat output changes, and a screenshot of a changed
user-facing surface are required before opening a pull request, that each is recorded in the pull
request body and kept current across rounds, that a new or changed test is run several times under
load, and that a bug fix must name what stops it recurring. This file holds the mechanics of
carrying them out, and what the automated review shares with the self-review. The comments in
[`.github/PULL_REQUEST_TEMPLATE.md`](../../.github/PULL_REQUEST_TEMPLATE.md) summarise the pair —
change `AGENTS.md` or this file, whichever owns what you are changing, then reconcile the template
summary to it. A template section stays in every pull request: the review bot holds a description to
every heading and has no optional section, and the contributor robot's one exception is the "delete
this section" phrase. So a section that applies to some pull requests only opens its comment with
the condition and names the one-line answer the rest write (`Required when ... Otherwise write "Not
a bug fix."`), never "delete this section"; `make docs-check-pr-template` is the tripwire for the
shapes seen so far, and a reviewer reads the rest.

## Adversarial self-review

The rule, and the requirement to fill in the template's **Self-Review** section, are in
`AGENTS.md` under Pull Request Hygiene.

- **Run the pass in a context that did not write the change** — a subagent, or a new session,
  handed the diff range and nothing else. Not your plan, not your reasoning, not the summary you
  were about to write. Reviewing a diff in the conversation that produced it is the one
  configuration that reliably does not work: the same context that talked you into the code
  talks you into approving it, and the blind spot sits exactly where you were already wrong.
- **`/pr-preflight` is how you get one**, and it covers the docs-drift pass — the second required
  pre-PR pass, stated in `AGENTS.md` beside this one — at the same time. It wraps
  [`.agents/skills/review-preflight/SKILL.md`](../skills/review-preflight/SKILL.md), which
  holds the plumbing and the rules for what to do with what comes back. Read the skill directly if
  your harness has no slash commands. Invoking the command is also the request to delegate that an
  agent is otherwise told to wait for — coding agents are instructed not to spawn subagents on
  their own initiative, which is why `AGENTS.md` names the command in the rule itself rather than
  leaving the only route to it on this page, which an agent reaches only after deciding to look.
- **A change to chat output also runs `review-chat-ux`**, in its own clean context, against
  [`chat_ux.md`](chat_ux.md). Chat output is what that skill's Scope says: a non-test file under
  the rule file's `paths:`, a string a user reads in chat anywhere else, or who may confirm, stop
  or press a button. `/pr-preflight` decides from the range and runs it; its violations join the
  one disposition list. The `Chat output follows the chat UX rules` check in
  [`ux-evidence.yml`](../../.github/workflows/ux-evidence.yml) runs `a2a/lib/chatmsg`'s lint and
  the chat conformance and golden tests on the same paths, and on a change to the shared cases in
  `tests/conformance/chat/` and `tests/conformance/chat-ux/`, which needs no screenshot. The lint
  reads those cases, so a new kind of message is checked by code only once a case carries it; the
  pass reads the rest.
- **If your harness will not spawn one without a human's approval, go and get the approval.** A
  setting that requires sign-off before starting a subagent blocks this step; it does not waive
  it. Ask when you hit it, not after the review, and say what you are blocked on. Quietly running
  the pass in the session that wrote the code instead buys a review from the context that already
  believes the change is correct, and reporting that as a self-review without the caveat tells
  the reviewer something untrue about how the change was checked.
- **Every finding gets a disposition: fixed, or deliberately not with a reason that argues about
  this change.** "Out of scope", "pre-existing", and "will fix later" are not reasons on their
  own; the separate issue you filed is. On a later round of the automated review, a
  `declined: <reason about this change>` reply in the thread is that disposition
  ([`docs/pull-request-workflow.md`, "Green is settled"](../../docs/pull-request-workflow.md#green-is-settled));
  on a first review a finding that correctly applies a rule with no exemption is still a fix. Fix
  what a pass confirms and report what it only suspects — a finding it could not pin down is an
  open question for the section, not a licence to rewrite working code. And "no findings" is an
  answer only alongside what you looked for: a pass that names none of its angles is
  indistinguishable from no pass.
  [`.agents/skills/review-preflight/SKILL.md`](../skills/review-preflight/SKILL.md) §6
  elaborates, including how to merge two passes that grade differently.
- **Do not claim more than you did.** A self-review the diff contradicts is worse than none: it
  spends the reviewer's trust before they reach the code. Name the kind of context each pass ran
  in — subagent, fresh session, or the one that wrote the change — so the claim above it is
  something a reviewer can weigh rather than take on trust.
- **The automated review runs the same skill.** `.github/kube-agents-bot.yml`, read from this
  repository's default branch, nominates
  [`review-adversarial`](../skills/review-adversarial/SKILL.md) as `kube-agents-bot`'s playbook,
  and the bot reads the skill from the pull request's base commit — for a pull request into
  `main`, a version this pull request did not write. Its candidate passes work the skill's angles
  less angle J; a step the skill says to run is reasoned about and named as not run, never
  dropped. The bar is the bot's own — a confidence score and a floor that differs between the
  automatic review and `/review` — not step 5's keep-what-survives rule, though the re-derivation
  step 5 asks for is the same. So a finding in one pass and not the other can be the floor, the
  missing shell, or the model, and is worth reading as any of the three rather than dismissed as
  variance. With the playbook in force, prose the change makes false and a guard or test the
  change claims that does not cover what it says are candidates the bot raises rather than
  classes its false-positive list suppresses — bounded as the bot's own prompt bounds them, so
  "this should be documented" and "this needs more tests" stay excluded — and the wave still
  scores them. Changing the skill changes what the bot looks for on every pull request after the
  change merges. The bot's own README and design document are canonical for the key and the
  mechanism.

## Live validation

The rule, and the requirement to fill in the template's **Testing → Live validation** section, are
in `AGENTS.md` under Pull Request Hygiene.

- **For a change to what an agent does, the live validation is the eval loop**: a case seen
  red against `main` and green three times against the branch, per
  [`eval_driven_development.md`](eval_driven_development.md), or the record of one of the two
  agent-behaviour exemptions in that file, or, under that file's Hermes-removal deferral, the
  follow-up issue the pull request names. The bullets below are the form for runtime changes that
  do not alter agent behaviour, and for the live or replay check those exemptions also take.
- **Name the install and what you observed.** Cluster, image tag, operator version; what you
  did; and the result at each layer the change claims to touch — the CR `.status`, the
  Deployment env, the file or process inside the pod.
- **Prove the mechanism, not a coincidence.** If the new value happens to equal the old
  default, the observation proves nothing. Set something distinctly different, then revert and
  confirm it goes back.
- **Say what you could not cover, and why**, rather than implying full coverage. Clean up test
  artifacts, restore prior state, and note anything left behind.
- **Command output stays as fenced text transcripts** — a screenshot of a terminal is evidence
  degraded, not evidence. The one exception is an installer prompt, whose terminal is the UX
  (next section).
- **If the install is shared with other agents, take the lease.**
  `scripts/live_test_lease.py` holds it as a ConfigMap in the install's own namespace. Copy
  `.claude/settings.json.example` to `.claude/settings.json` once per checkout and its
  `PreToolUse` hook claims the lease for you on the first mutating command and denies the
  command while somebody else holds it — so two agents cannot overwrite each other's live
  validation. Without the copy nothing is enforced, and you run `acquire` and `release` by hand.
  [`docs/designs/live-test-lease.md`](../../docs/designs/live-test-lease.md) covers what counts as
  a mutation, how an install is discovered, and why the wiring is not committed.
- **If the change cannot reach a running installation** — docs-only, a CI workflow, a code path
  that needs infrastructure you do not have — write "Not live-tested" and say why. An empty
  section is not an answer.
- **The section names the outcome and where the record is**, nothing from inside it:
  [`public_surfaces.md`](public_surfaces.md).

## Repeat a new or changed test

A test that fails at random turns other people's pull requests red, and in the merge queue it
ejects them. Before committing a new or changed test, and in any case before the first push, run
it through `scripts/dev/repeat_under_load.sh`. It runs the test command several times while busy
loops load the same cores, and prints one line:

```bash
scripts/dev/repeat_under_load.sh -- go test -C a2a ./mcp/ -run TestAFollowedTaskTooLargeToReadIsReadOnce -race
scripts/dev/repeat_under_load.sh -- python3 -m pytest agents/platform/scripts/test_scope_publisher.py -q
```

- **Every test runs under load.** A timing, thread, subprocess or shared-file test gets no special
  case: the load is what makes it fail on a busy CI runner, so every test gets the load.
- **A failure in any run blocks the push** until its cause is fixed. A rerun that passes is not a
  fix; the test fails at the same rate for whoever runs it next.
- **The template's Testing section carries the line the script prints**, one per test command.
  Reviewers and the review bot read it there; no check enforces it.
- **The runs find a test that fails often, not one that fails once in several hundred runs.** CI
  runs each test that many times in a day or two, so write the test, and read it in review, against
  [`test_flakes.md`](test_flakes.md): it lists the shapes the script does not see.

A new test in `a2a/dispatch`, `a2a/mcp`, `a2a/lib` or `a2a/authcallout` calls `t.Parallel()` on its
first line: most of those packages' test time is waiting, and a serial test adds its whole wait to
the check. A test stays serial when it sets an environment variable, swaps a package-level or
process-wide variable, frees a port and binds it again with no `holdPort` between, or asserts an
upper bound on elapsed wall clock time. A test or helper that swaps a variable calls
`t.Setenv(swapsPackageStateEnv, "1")` first, so `t.Parallel()` on that test panics at once. A test
that is serial for a port or a time bound says so in a `// Serial:` comment.

## UX change

A pull request that changes what a user sees shows it. That covers chat replies and cards in Slack
and Google Chat, the docs site's rendering, the browser UI an install ships (the web
console), and the installer's prompts. The admin console is not in scope:
it is a developer tool that runs on your own machine.

- **At least one screenshot of the new UX goes under Testing → UX change**, and a before shot
  beside it when the change alters output that exists today. Show the moment the change touches —
  the reply, the card, the page, the prompt — not a surface it happens to sit near.
- **Publish it with `scripts/pr_evidence_screenshot.sh`**, which hosts the image where a pull
  request body renders it and prints Markdown stamped with the commit and capture time, or drag
  it into the GitHub editor. A chat screenshot is of the real client, Slack or Google Chat, talking
  to your dev install.
- **When nothing a user sees moved** — a refactor of a renderer, a console handler's backend
  logic — tick **No user-visible change** instead. The reviewer holds the tick to the diff.
- **[`ux-evidence.yml`](../../.github/workflows/ux-evidence.yml) checks the body.** It fails when
  the diff changes a user-facing path and the body, outside comments, code fences (an unclosed
  one at the margin runs to the end) and code spans, has neither an image nor the ticked box;
  editing the body re-runs it, and a re-run reads the body as it is then. GitHub starts no
  `pull_request` run on a branch that conflicts with `main`, so an edit made while it conflicts is
  judged at the push that clears the conflict, or by a re-run. The paths are the `paths:` of
  [`chat_ux.md`](chat_ux.md) plus `SURFACES` in
  [`scripts/ux_evidence.py`](../../scripts/ux_evidence.py); test files never count, and the docs
  site counts for its rendering (config, components, styles, assets, `public/`), not its prose,
  which the diff already shows.
  The check cannot tell a before shot from an after shot; the reviewer can.

## Keeping the sections current

**Self-Review** and **Live validation** tell a reviewer at a glance what has been reviewed and
exercised against the branch as it stands. A second pass — after review findings, after a rebase —
folds into what is there rather than being appended beneath it: work that still holds stays and is
not re-run just to have been run against the new head, a check the new commits invalidated is
re-run or kept with a line saying it no longer reaches the head, and new findings join the rest.
What a re-run drops is the superseded round, not the contents these sections owe a reviewer — the
angles you ran, the layers you observed, what you could not cover. Round-by-round history of a
_reviewer's_ findings is the exception: it belongs in the threads, where a reply naming the fix and
its commit stays attached to the finding it answers.

## Preventing recurrence on a bug fix

The rule is in `AGENTS.md` under Pull Request Hygiene. Which pull requests it covers, and what
the template's section owes, are here.

A pull request that fixes a bug — every `fix` type, scoped or not, and any other that repairs a
defect — fills in the template's **Bug Fix: Preventing Recurrence** section. Any other pull
request writes "Not a bug fix." there. The section answers three questions:

- **Why it shipped.** The test, check, or review step that should have caught the bug, and why it
  did not.
- **What catches it now.** The test, eval case, or check that fails if the bug comes back, and
  that fails without the fix — seen by you, or on record for an `expected_fail` case this change
  flips ([`eval_driven_development.md`](eval_driven_development.md), "When the fix is not
  yours"). It need not be new: an existing eval case run red against `main` counts. A case already
  named under **Live validation** is cited by name, not repeated. "Added a test" without naming it
  is not an answer.
- **Where else it lives.** Other places the same mistake could be, and whether you checked them or
  the guard covers them.

When nothing automated can catch the bug, say why and what stands in for it.

A reviewer holds the section to the tree: the guard it names exists at the head, reaches the path
the bug took, and fails with the fix reverted. A reviewer without a shell, the automated one
included, reasons about the last of these and says it did not run it. A `fix` whose section is
empty or answered "Not a bug fix" is a finding.
