---
name: review-adversarial
description: Reviews a change adversarially — establishes what it claims to do, hunts candidates from a set of angles, then re-derives every candidate from source as a hostile second reader and reports only what survives.
---

# Task

Given a diff range, find the defects in it and report only the ones you can defend. This skill is
the review method itself and holds no plumbing: it is run by an author against their own branch
before opening a pull request (the `AGENTS.md` requirement, wrapped by `review-preflight`), and by a
reviewer against a pull request already open (`.claude/commands/pr-review-batch.md`, which wraps it
in the GitHub-side work), and by `kube-agents-bot` as the method for its candidate passes when a
repository nominates it (step 1 says what that reader keeps and what it cannot do).

`review-docs-drift` is the companion pass, not part of this one. Angle H stops at the rules the
diff visibly breaks and at prose the diff makes false — the one hop from a hunk to the sentence it
falsified — and leaves the rest of the documentation question to that skill.

# Procedure

## 1. Run this in a context that did not write the change

If you are the agent that just produced the diff, **do not run the pass in the conversation that
produced it**. [`review-preflight`](../review-preflight/SKILL.md) is how you get a context that did
not: it owns the plumbing, down to what to hand the fresh context, what to withhold from it, and
what to do when your harness will not spawn one for the asking. A model reviewing work it has just justified is the weakest
configuration there is: it is poorly calibrated about its own output, rates it higher than an
outsider would, and the bias is worst on exactly the lines it got wrong. It is also more likely to
"fix" something correct than to catch something broken, which is why step 5 exists and why step 6
will not let you edit on a hunch.

That is why both wrappers spend a subagent on it —
[`.claude/commands/pr-review-batch.md`](../../../.claude/commands/pr-review-batch.md) for a pull
request already open,
[`.claude/commands/pr-preflight.md`](../../../.claude/commands/pr-preflight.md) for the author's own
branch.

Without a wrapper, the minimum is: hand the fresh context the repository, the diff range, and this
file, and withhold your plan, your reasoning, and the intent sentence step 3 asks it to derive for
itself. The gap between what you meant and what the diff says is the finding you cannot get any
other way.

Withholding is not enough on its own. Your commit messages are inside the range by construction and
your plan files are in the checkout you just handed over, so add the instruction that keeps the pass
out of them: _derive the change's intent from the diff; do not read the branch's commit message
bodies, plan files, or scratch notes_.

You will be tempted to skip this on a small diff. The cost of a fresh context is one subagent; the
cost of skipping it is that the pass reports what you already believed.

**When a review bot runs this file.** `kube-agents-bot` can be handed this file as the method for
its candidate passes — `playbook:` in a repository's `.github/kube-agents-bot.yml`; whether this
repository has set it is a question for that file, and the bot's own README and design document
(`kube-agents-bot`, `playbook:`) are canonical for the key and for everything this paragraph says
about the bot — so that the author's pre-PR pass and the automated review look for the same
things. The bot reads this file from the **base** commit, so a pull request editing it is reviewed
under the version it did not write. For that reader this step is met by construction: it did not
write the change and cannot spawn anything, so it starts at step 2. It has no shell, no `gh`, and no
way to write, and it hands what it finds to a scoring stage of its own. In that setting, every
instruction below to run, build, revert, or query is a step to reason about and to name as not run:
raise the candidate on what the tree shows, say which run would settle it, and do not drop a
candidate for want of the run. Angle J is the exception the host already makes for its own
equivalent — a reviewer whose only input is a `gh` query is skipped, not guessed at. This file's
step 6, the disposition, belongs to the author. And the bot's own output contract replaces three
things here: the shape under **Output**, the verdict labels of step 5, and the words under
**Severity** — the pass still writes a severity, in the host's vocabulary, and the host's scoring
stage adds the confidence and decides what is kept. The angles, and the discipline of re-deriving
every candidate from source before it counts, are the same document in both hands, which is the
point.

## 2. Fix the diff range

Everything below is measured against one range, so name it before you start:

```bash
git diff --stat "$BASE"...HEAD     # three-dot: against the merge base, not the base tip
```

`$BASE` is `main` for a branch you are about to propose, or the branch the pull request targets.
The three-dot form keeps unrelated base-branch drift out of scope.

Out of the diff is not out of the review. When the tree is the pull request already merged onto its
base — what a review bot reads, and what actually lands — the base's drift since the branch point
is in it, and an assumption the branch made about the base that the base has since moved (a pinned
image, a schema, a helper's signature) is in scope even though no hunk shows it: it is the thing
that breaks on merge. A reviewer's worktree under `pr-review-batch` is the same tree, its base
merged in first. On an author's own branch the same question is the drift check in
[`docs/pull-request-workflow.md`](../../../docs/pull-request-workflow.md#measure-how-far-a-branch-has-drifted-from-main).
In every case, ask what the base changed under the files the diff touches.

Read the changed files at their state **with this change applied**, not just the hunks. A hunk shows
you what moved; the enclosing function tells you whether it still works.

## 3. Establish intent

Write down, in one sentence, **what this change claims to do**. Take it from the issue it closes,
the pull request body, or — for a branch with neither — the change itself. Keep that sentence: it
is the yardstick for Angles F and I, and it is what tells you whether a given hunk belongs here at
all.

Two failure modes. Do not let the stated intent talk you out of a defect — "known limitation,
follow-up" does not make a dropped guard correct, though it does change how you phrase the
finding. And do not treat the stated intent as a description of the diff: where the two disagree,
the diff is what merges. A description promising a behaviour the diff does not implement, or
silent about one it does, is itself a finding.

## 4. Find candidates

Work every angle below yourself, in sequence. Do not skip an angle because an earlier one found
nothing there, and do not let one angle's conclusion suppress another's — if two angles flag the
same line for different reasons, record both.

Each angle surfaces up to six candidates, each with a `file`, a `line`, a one-line `summary`, and a
concrete `failure_scenario`. Pass every candidate with a nameable failure scenario through to step
5 — silently dropping half-believed candidates is the dominant cause of misses. A candidate you
cannot express as a failure scenario is not yet a candidate.

**Angle A — line-by-line diff scan.** Read every hunk, line by line. Then read the enclosing
function for each hunk — bugs in unchanged lines of a touched function are in scope, since the
change re-exposes or fails to fix them. For every line ask: what input, state, timing, or platform
makes this line wrong? Inverted or wrong conditions, off-by-one, nil/undefined deref, missing
`await`, unchecked `err`, falsy-zero checks, wrong-variable copy-paste, an error swallowed in a
catch, unescaped regex metacharacters.

**Audit error handlers and fallback values**: for every `catch`, `except`, `if err != nil`,
`if ! cmd` (or `$? != 0`), or fallback assignment on a failed resolution, trace the fallback value.
Does it preserve the invariant downstream code assumes — a normalized 40-character SHA, a validated
SemVer, an absolute path, a non-nil struct — or does it pass a raw, unvalidated input forward? Check
if error suppression (`|| true`, `_ = err`, `except: pass`) transforms a failed lookup on a
malformed input into a benign empty result (`nil`, `""`, `[]`), silently disabling downstream
collision, uniqueness, or security guards.

**Angle B — removed-behavior auditor.** For every line the diff deletes or replaces, name the
invariant it enforced, then find where the new code re-establishes it. If you cannot find it,
that's a candidate: a removed guard, a dropped error path, a narrowed validation, a deleted test
that was covering a real case, a loosened RBAC or NetworkPolicy rule.

**A weakened check is a removed invariant**, and it is the one an agent reaches for when a gate
will not go green, so audit CI separately and by name: a test removed, renamed, or marked skip or
xfail; a coverage threshold lowered; `|| true`, `continue-on-error`, or a silenced exit status
appended to a step; a workflow that no longer triggers on pull requests or on forks; a step newly
gated behind a condition it did not have. Any of these is a candidate on its own — the failure
scenario is the class of defect that gate was catching, now shipping unobserved. **A diff whose
only changes are to test files, on a branch whose CI was failing, is a candidate until you can
show the test was wrong.** That is the shape of a change that makes the build green without making
the code right.

**Angle C — cross-file tracer.** For each function, template, chart value, or CRD field the diff
changes, grep for its consumers and check whether the change breaks any of them: a new
precondition, a changed return shape, a renamed key a manifest still reads, a timing dependency.
Trace runtime wiring through to the source — which container an env var lands in, which process
reads a port, which service account a binding actually grants — rather than inferring it from
names.

**Audit sibling contract symmetry**: when reviewing code in a family of components (reconcilers,
CLI tools, admission webhooks, API handlers), compare how identical domain inputs (a commit, a
cluster name, a tag, credentials) are validated and handled across siblings. An unmotivated
asymmetry — where one component hard-fails on an unresolvable entity while a sibling falls back
silently — is an immediate candidate.

Then trace the other direction, because a change written by an agent can call things that do not
exist: for every symbol, method, flag, chart value, CRD field, environment variable, or file path
the diff **introduces a reference to**, open its definition. A plausible name is not evidence. The
repo already applies this to prose — identifiers verified against source, not against other
docs — and code gets it for the same reason. Watch for the neighbours: an import added for a symbol
nothing uses, a dependency added without a pin or a provenance, a value hard-coded where the
surrounding code reads configuration, and files changed that the stated intent never mentioned.
The same goes for what the diff **calls without changing**: a script a workflow step now runs, a
template a chart now includes, a helper a new container should have gone through — open it and
check that what the diff hands it (a token's scope, a variable's shape, a security context) is what
it needs. #1237's blocker was a token minted `contents: write` and handed to a script the diff never
touched, which needed `packages: write`; nothing in the hunks said so.

**Angle D — operations and security.** This repo provisions clusters and holds credentials, so
weigh blast radius: IAM and RBAC scope, credential handling and redaction, NetworkPolicy reach,
what an agent is newly permitted to do, and whether a failure mode degrades or destroys. Check
that third-party GitHub Actions are pinned to a full commit SHA with the version in a trailing
comment. **A version the diff introduces is held to `.agents/rules/dependency_pins.md`.** Read that
file's "What is a new pin" and "Who checks it" before raising: the first says which added lines are
not new pins, the second lists the conditions to raise. Never state a latest version from memory;
with a shell, run `make new-pins LATEST=1` on the range. Each condition is MEDIUM (🟠 Medium in the
bot's words).

**Angle E — reuse.** The angles above hunt for bugs; this one and the next two hunt for cleanup in
the changed code. Flag new code that re-implements something the codebase already has — grep
shared and adjacent modules, and name the existing helper to call instead.

**Angle F — simplification and efficiency.** Flag unnecessary complexity the diff adds: redundant
or derivable state, copy-paste with slight variation, deep nesting, dead code left behind. And
wasted work: repeated I/O, independent operations run sequentially, blocking work added to startup
or a hot path. Name the simpler or cheaper form that does the same job. A new abstraction, flag,
config key or option that serves the intent sentence from step 3, but that a smaller change would
meet without it, is a finding too, and the candidate names that change; Angle I owns what does not
serve the intent.

**Angle G — altitude.** Check that each change sits at the right depth rather than being a fragile
bandaid. Special cases layered onto shared infrastructure are a sign the fix isn't deep enough —
prefer generalizing the underlying mechanism.

**Angle H — conventions and docs.** Read the `AGENTS.md` / `CLAUDE.md` files that govern the
changed code: the repo root, plus any in a directory that is an ancestor of a changed file (a
directory's file only applies at or below it). Read `.agents/rules/` alongside them — the root
`AGENTS.md` states each rule in a line and that file holds the form it takes and the cases exempt
from it, so the one-liner alone will have you flagging exempt code. Flag a violation only when you
can quote the exact rule and the exact line that breaks it — no style preferences, no "spirit of
the doc" inferences. Name the file and quote the rule so the report can cite it. This is also
where docs drift belongs: one canonical home per fact, generated `<!-- BEGIN GENERATED -->` regions
regenerated rather than hand-edited, identifiers verified against source rather than against other
docs. A hunk under `docs/site/` that arrives with a `ci`, `build`, or `feat(ci)` change — a diff that
also touches `.github/workflows/`, `hack/`, or the pool scripts — is a prompt to ask whether the
page is a runbook: the site is for people running kube-agents on their own clusters, and
`.agents/rules/documentation.md` names the homes a maintainer page goes to instead.
`review-docs-drift` is the exhaustive form of that check and the author is required to have
run it before opening — which is a reason to read what they reported, not a reason to skip this
angle. **Prose this change makes false is a finding on the same footing as a bug**, not a style
note: a comment, a document, an in-tree statement that described the old behaviour and now
describes something that no longer ships. Name the passage and the mechanism in the change that
falsified it. It is one hop from the diff — the file the hunk sits in, the page that documents the
flag it changed — and it is a class a second reader finds after a first reader said nothing.

**Angle I — scope and test coverage.** Hold the diff against the intent sentence from step 3. Flag
changes that do not serve it: an unrelated refactor riding along, a dependency bump nobody asked
for, a behaviour change buried in a change described as a rename, reformatting that inflates the
diff and hides the real hunks. Repo convention is scoped changes and no unrelated formatting, so
cite the rule when it applies. Judge by whether a change serves the stated intent, not by how large
it is — a big diff that does one thing is in scope, and a three-line change that does a second
thing is not.

Read the pull request's **Self-Review** and **Testing** sections when there is a body, and on a
`fix`-type pull request its **Bug Fix: Preventing Recurrence** section. `AGENTS.md` is canonical
for what the first two owe a reviewer — "What any reviewer reads first" for the Self-Review, and
the live-validation bullet under Pull Request Hygiene with `.agents/rules/pre_pr_review.md` for
Testing — and `pre_pr_review.md` for the third. What this angle adds is that they are claims
the tree can check: every path, script, or command the Testing section credits must exist and do
what it is credited with, and a guard or test the description says covers a case must reach that
case. A claim the diff does not support is the finding "What any reviewer reads first" describes;
a recurrence section left empty or answered "Not a bug fix" on a `fix` is the one
`pre_pr_review.md` describes. One exception: on a preflight re-run of your own branch the
Self-Review is the previous round's dispositions, and `review-preflight` §7 says a fresh pass is
not handed those — read it on a reviewer's or a bot's pass, withhold it on a re-run of your own.

A section that hands a required artifact to another pull request has not answered, and no rule
opens the route for either artifact it is usually tried on, save one: the eval case of Hermes
removal work that ships only behind a canary row not yet replacing its Hermes job, with nothing
it changes live on merge, may go to a named follow-up issue, which the pull request flipping that
row closes
(`.agents/rules/eval_driven_development.md`, the Hermes-removal deferral). "The PR that installs it carries the
eval case" — `.agents/rules/eval_driven_development.md`, "What does not count", says the answer to
a stack is merge order, so the sibling lands first and this pull request runs the loop against the
`main` that includes it; where neither change is observable without the other, they are one change
and belong in one pull request. "Live-tested in the next one" —
`.agents/rules/pre_pr_review.md` gives exercising the change, or "Not live-tested" with the
reason, and nothing else. The deferral is
visible in the body alone, so raise it whether or not you can reach the sibling, and say which of
those two is owed. Angle J follows the hand-off where `gh` is available.

Then check that the intent is actually tested: for each behaviour the change claims, name the test
that would fail if that behaviour regressed. Where there is none, the candidate is the untested
behaviour, not the absent test — say which regression would ship silently. Bug fixes without a
regression test, and new error paths nothing exercises, are the usual cases.

**Read a new or changed test for the ways it fails at random**, against
`.agents/rules/test_flakes.md`. For every wait in it, name the event the test waits for and check
that it is the effect the assertion reads: a sleep, a deadline of under a few seconds that the
result depends on, one read straight after an asynchronous step, or one event taken as proof of
another is a candidate. So is state left behind for the next test, a pipe into `grep -q` under
`pipefail`, and an upper bound on elapsed time or a port freed and bound again in a test that is
not serial with its `// Serial:` comment. The failure
scenario is the loaded CI runner on which the window the test assumes is missed. A line "N of N
passed under load" in **Testing** does not answer it: that many runs do not see a test that fails
once in several hundred.

**Do not treat green test suites as proof of correctness**: a passing suite proves only that the
paths it exercises work on the fixtures it supplies. For every validation check, gate, and error
path, check whether **negative inputs** (unresolvable identifiers, malformed strings, absent fields)
are tested against the gate, or if the tests only pass valid fixtures through the happy path.

**A pull request reviewed before.** On a pull request a review has already read, a line an earlier
fix changed is read for two things — whether the thread's defect is gone, and whether anything the
fix touched now misbehaves — and a new defect in new code counts wherever it sits. A further
admitted input of a grammar an earlier round already named (a regex, a parser, a format check) is
the same finding: one candidate per grammar per round, the inputs as its evidence, the structural
alternative as a follow-up unless it is High — except a grammar that refuses (an allowlist, a
sanitiser, a path or identity check), where each admitted input is its own finding. A test the pull
request adds is read for whether it fails on the defect it claims, not hardened case by case.

For a change that fixes something, naming the test is not enough — **run it against the pre-change
behaviour and watch it fail.** A test that passes with the fix reverted is testing something else,
and a fix with no test that can be made to fail usually means the defect was not understood. Say
which it was. A red-then-green test is the one answer in this whole pass that does not come from
your own reading, which is what makes it worth more than any amount of staring at the diff.

**Angle J — sibling pull requests.** Every angle so far has looked only at this change. Widen
once, to the pull requests touching adjacent paths — the open ones, and any the body names:

```bash
gh pr list --repo gke-labs/kube-agents --state open --limit 100 --json number,title,author,files
# A sibling the body names may already have merged. Fetch it by number: `gh pr list --state merged`
# orders by creation, so its limit reaches back days and can miss an old branch merged last week.
gh pr view <number> --repo gke-labs/kube-agents --json number,title,state,files,body
```

Four things come out of this that nothing else can see. A finding already accepted on a sibling
usually applies here unchanged — apply it rather than rediscovering it. A near-identical change
that has diverged is itself a finding: name which copy carries the fix and which does not, because
merge order then decides whether the fix survives. Where one change is a superset of another,
say so — reviewing the subset in isolation spends effort on a diff that may never merge. And where
this body hands a required artifact to a sibling, open that sibling and see what it actually
carries rather than reading the hand-off as a disposition. Neither artifact has a route, as Angle I
says, the Hermes-removal deferral aside: for the eval case quote `.agents/rules/eval_driven_development.md`, "What does not count" —
and where the sibling has already merged, its case is on `main`, so this pull request owed a red
against it; for live validation quote `.agents/rules/pre_pr_review.md`, whose only alternative to
exercising the change is "Not live-tested" and the reason, which no sibling's body supplies. Two
bodies that each point at the other is the sharper form, because both merge and the artifact
reaches `main` in neither. A hand-off points backwards as often as forwards, so fetch a named
sibling that has already merged rather than concluding from the listing that there is none, and
check that what it carries exercises this diff rather than only the sibling's own.

**Angle K — maintainability and brittleness.** Back on this change alone, ask what it costs to keep
right. Flag what the team must now keep in sync by hand, a list or value copied from a project this
repository does not own unless a sync script, generator or pin file owns the copy, a private name of
another project its owner may rename, a change a future upstream edit must repeat in several places,
and temporary code beyond the minimum. Flag the brittle forms: a check on a tool's display line
instead of the value it stands for, a constant copied across files instead of imported, a test that
passes only in one order, and a test that pins incidental wording. Name the sturdier form or the
smaller design that drops no behaviour; a candidate with no named alternative is a remark, not a
finding.

**Angle L — hostile author (backdoors).** Look for backdoors: hidden access, secret exfiltration,
gates that quietly stop firing, and code that triggers only on one host, user, date or encoded
string. The usual shapes: a token, key or kubeconfig sent off-host or written to a log; a hard-coded
user, key or bypass flag; a `curl | sh`, an unpinned download, or a package from a new registry; a
base64 or hex blob that is decoded and run; an `if` on a hostname, user, date or environment
variable that switches a check off; a test skipped, an assertion loosened, or an exit status forced
to 0; and an `OWNERS`, workflow or hook edit that widens who can merge or what runs with
credentials. Every angle so far assumes the author meant well; read the diff once more as if the
author, or an account that took over theirs, wants something in it to slip past review, and judge
each hunk by what it would let a hostile author do, not by whether it is defensible on its own.
Flag: a dependency, download, install step, network call or credential read the intent sentence from
step 3 does not need; a check, refusal, allowlist, test or guard the change weakens, skips or makes
optional; behaviour that depends on a hostname, user, date, environment variable, or an encoded or
obfuscated string the intent does not need; a change to a file review and CI trust — `OWNERS`,
hooks, `.agents/rules/`, skills, `.github/workflows/`, release scripts — that the intent does not
name; and a hunk the description explains only if the author is malicious. Angles B, C, D and I may
flag the same line; record it here too, because the failure scenario differs: name what the hostile
author gains (a secret read out, a gate that no longer fires, code that runs only on one host) and
the input or setting that triggers it. A hunk the intent sentence needs is not a candidate here
because it is powerful; a hunk nothing in the intent asks for is a candidate because of what it can
do. Write the finding as what the hunk lets happen, not as a charge against the author: most such
hunks are mistakes, and a review comment is public.

For the cleanup, altitude, maintainability, conventions, scope, and sibling candidates the
`failure_scenario` states the concrete cost — what is duplicated, wasted, harder to maintain, out
of scope, or which rule or untested behaviour is at risk — instead of a crash. Correctness bugs
always outrank them when something has to be cut.

Prefer running things over reasoning about them: execute the test suites the change touches and
reproduce the failures you claim.

## 5. Verify every claim (this step is not optional)

Dedup first: candidates pointing at the same line and the same mechanism collapse into the one with
the most concrete failure scenario.

Then take each surviving candidate and re-derive it from the source as if you were a hostile second
reviewer trying to get it thrown out. Open the actual file and read the actual code path — do not
re-read your own notes, and do not accept a claim because it sounded right when you wrote it.
Confirm the mechanism, not just the conclusion: a real defect reached by an imaginary code path is
still a wrong finding. Assign each one a verdict:

- **CONFIRMED** — you can name the inputs or state that trigger it and the resulting wrong output,
  crash, or misconfiguration. Quote the line. For an Angle K candidate, quote both sides of the
  dependency it names: the two copies, the display text and the value behind it, or the test and
  the order or wording it relies on.
- **PLAUSIBLE** — the mechanism is real but the trigger is uncertain (timing, environment, cluster
  state). State what would confirm it. Realistic-but-unproven is PLAUSIBLE, not REFUTED:
  concurrency races, nil on a rare-but-reachable path (error handler, cold cache, absent optional
  field), falsy-zero treated as missing, off-by-one on a boundary the code does not exclude, a
  regex or allowlist that lost an anchor.
- **REFUTED** — factually wrong (the code doesn't say that), provably impossible (show the type,
  constant, or invariant), already handled in this diff (cite the guard), or pure style with no
  observable effect. Quote the line that proves it.

Keep CONFIRMED and PLAUSIBLE. Then rewrite the finding list so it reflects only what survived:

- **Claim holds** → keep it as written.
- **Claim holds but the mechanism, severity, line number, or blast radius is wrong** → rewrite the
  finding to the corrected version. The finding now reads as though the corrected version is what
  you found in the first place.
- **REFUTED, or you cannot verify it** → delete it entirely. Do not demote it to a footnote, a
  "worth checking" aside, or a parenthetical. If the underlying uncertainty is genuinely worth
  someone's time, restate it as an open question in its own right, with the uncertainty stated
  plainly — never as a correction to something you previously asserted.

Then clean up after the edit, because these are what give away a second pass:

1. Re-sort findings by severity (`BLOCKER` / `HIGH` / `MEDIUM` / `LOW`) and **renumber from 1 with
   no gaps**.
2. Update every cross-reference between findings to the new numbers.
3. Update any count in the prose ("three blockers") to match the surviving set.
4. Re-read the whole document once for tense and voice consistency.

**The finished review must read as a single confident first pass.** No "Correction", no
"Verification pass", no "on second look", no "an earlier draft said", no "downgraded from", no
diff-of-claims, no changelog of your own reasoning. The reader should have no way to tell that step
5 happened.

## 6. Act on what survived, and record the disposition

Every surviving finding gets a disposition, and there are only two:

- **Fixed** — name the commit or the hunk that fixes it.
- **Deliberately not fixed** — give the reason. A reason is an argument about this change: the
  path is unreachable for a stated invariant, the cost lands on a code path being deleted next
  week, the fix belongs to a separate issue that is now filed. "Out of scope", "pre-existing", and
  "will fix later" are not reasons on their own.

**Edit on CONFIRMED, report on PLAUSIBLE.** A CONFIRMED finding on your own change is a defect you
now know about, so fix it. A PLAUSIBLE one is a mechanism you could not pin down, and rewriting
working code to chase it is how a self-review makes a change worse than it started: the temptation
to "fix" something that was already right is the characteristic failure of reviewing your own work,
and it is strongest on the lines you were least sure about. Write it into the section as an open
question, say what would settle it, and leave the code alone unless the answer arrives. Recording a
PLAUSIBLE finding you did not act on is a complete disposition — it hands the reviewer the doubt
instead of a silent edit.

When the review is your own, before opening a pull request, that disposition list **is** the PR
body's **Self-Review** section. See `AGENTS.md`, "Pull Request Hygiene".

# Severity

Severity is the consequence if the finding ships; the verdict from step 5 is your confidence in it.
Keep the two apart — a CONFIRMED LOW and a PLAUSIBLE BLOCKER are both ordinary — and use these four,
which `review-preflight`'s merged list and `pr-review-batch`'s report line both order by.
A review bot running this file writes its severity in the host's own words, and step 1 says so:

- **BLOCKER** — merging it breaks something for everyone: a release or CI path, a running install,
  a credential's scope or reach. Must not merge as it stands.
- **HIGH** — a defect a user or operator reaches in ordinary use, introduced or unmasked by this
  change; or a claim in the description, the Self-Review, or the docs that the diff contradicts.
  Fix before merge, or argue the reason in the disposition.
- **MEDIUM** — a real defect on a narrow or unusual path, a degraded but not broken behaviour, or a
  behaviour the change claims that nothing tests. Fix, or file it and say so.
- **LOW** — a cleanup with a concrete, stated cost: duplication, a missed reuse, a hard-coded value,
  an unneeded step. Reported like the rest — what step 5 keeps is reported and the reader decides
  what to hold back — and never promoted to pad a list.

# Output

Severity-ordered findings, each with:

- an anchor (`file:line`),
- its severity (the four words above),
- what is wrong, in one sentence,
- the concrete failure scenario,
- the verdict from step 5,
- the disposition from step 6.

Then two short sections:

- **Not findings, for the record** — things that look wrong but are fine, so the next reader does
  not re-litigate them.
- **What this pass did not cover** — angles you could not run, suites you could not execute,
  infrastructure you did not have. An honest gap is worth more than an implied one.

"No findings" is an ordinary outcome on a good change. Report it as one, alongside what you looked
for — never pad the list with something step 5 should have deleted.
