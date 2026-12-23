# Fleet Audit — Issue Ledger and Remediation Pull Requests

> **STATUS — design of record; implemented.** The behaviour described here is the behaviour the
> harness ships: a GitHub **issue** per audit stream plus narrow, per-finding remediation PRs linked
> back to it. It replaces the model in which each audit stream owned one continuously-rewritten Pull
> Request.

**Scope:** How the six autonomous audit watchdogs publish findings and propose fixes.
**Supersedes:** the PR-as-report model introduced in `424a345`.

---

## 1. Why the Pull Request is the wrong container

The superseded `fleet-audit` path gives every audit stream exactly one open PR, force-pushed and
rewritten on each run. The idempotency and delta machinery around that is sound; the _object_ is
not.

- **The code manufactures a diff to get a comment thread.**
  `audit_pr.py` commits with `--allow-empty` unconditionally, and logs "No manifest remediations;
  committing an empty report commit." Two of the five streams — RBAC posture and upgrade readiness —
  produce mostly `gcloud` and `manual` remediations, so their PRs are routinely prose wearing a
  commit. Needing a fake commit to obtain a durable, labelled, commentable object is the signal that
  the object should have been an issue.

- **The diff is all-or-nothing.** Every manifest for a run lands on one branch. A reviewer who
  agrees with five findings and rejects two has no move except "request changes" on a branch that is
  force-pushed out from under them on the next run.

- **Force-push orphans review.** Line comments on the previous diff detach every run.

- **Closing on a clean run reads as rejection.** A closed PR means _declined_; a closed issue means
  _done_. Same API call, opposite meaning to a human scanning notifications.

- **The model cannot express "fix merged, problem persists."** Once a PR merges, the story ends. An
  audit that keeps reproducing a finding after its fix shipped is exactly the signal a platform admin
  most needs, and today it is invisible.

## 2. The target model

Two tiers. The issue is the only always-on object.

### Tier 1 — the ledger issue

One open GitHub issue per audit stream per install, rewritten in place on every run.

- Title, body, labels, and every timestamp are generated. The agent never hand-writes them.
- The ledger is scoped to the install that writes it. `ledger_scope()` derives the scope from the
  host cluster the operator declares on the pods (`GKE_PROJECT_ID`, `GKE_LOCATION`,
  `GKE_CLUSTER_NAME`, which `spec.harness` sets), or from `FLEET_AUDIT_LEDGER_SCOPE` when that is
  in the shell pod's own environment (no operator setting reaches the pod with it today; it is for
  a test or a hand-driven run there, where it stands in for a second install); an install with
  neither has no scope and keeps the unscoped ledger. A scope is a label,
  `audit-scope:<name slug>-<8 hex of the identity's SHA-256>`, under GitHub's 50-character label
  limit, and a name, the cluster's (or the variable's whole value), which the title carries in
  parentheses after the stream's name. Two installs that audit different fleets into one repository
  therefore keep one ledger per stream each, where before they rewrote one ledger in turn and a
  clean run over one fleet closed a ledger that carried the other fleet's findings. A relative age in
  a finding's free text ("completed 166 days ago") is dated to the run that published it ("as of
  2026-11-06"), once, by `finish` and by `remediate` alike, since a finding's wording is carried
  between runs and the body is rewritten only by a run with findings. Text inside a code span or a
  fence, read as CommonMark pairs backtick runs, and the evidence are left as written: a command is
  reproduced, not read, and the carry of unchanged wording compares the evidence byte for byte
  between runs.
- The harness finds the ledger with one list of the open issues that carry the `audit:<audit-id>`
  label and, on a scoped install, the scope label. When that list is empty on a scoped install, a
  second list on the stream label alone finds the ledger from before scopes: an open issue with no
  `audit-scope:` label at all, which the install adopts by adding its scope label, so an upgrade
  does not open a second ledger. An open issue carrying another install's scope label is that
  install's and is never read, rewritten or closed. When the list has more than one issue, the
  highest number is the ledger. An empty list is
  not always "no ledger": GitHub's label-filtered list can omit an open, labelled issue for a short
  time, usually just after a label write. `start`, `finish` and `remediate` look up the ledger, and
  each one ensures the labels just before the lookup. The forge writes a label only when its colour
  or description changed, or, on GitHub, when the case of its name changed. If the list is empty,
  the harness reads directly each issue that the stream's report store
  ([`fleet-audit-report-store.md`](fleet-audit-report-store.md)) names for this repository, highest
  number first, as the full list does. The first issue that is open and still carries the
  `audit:<audit-id>` label is the ledger, and the run logs a warning that the list omitted it. A
  closed issue stays closed. A failed read stops the search and gives "no ledger", because a lower
  number is not the ledger while a higher one can still be. The store names an issue in each
  envelope of `latest.json` and the ring: the `issue_number`, and the `open_issue_number` that a
  clean run writes when it holds the ledger open with no trusted memory (that run stores no
  `issue_number`, so the next run's memory stays lost). An envelope that a diverted run marked never
  names the ledger. The store names no open ledger when it is absent or unreadable, when it was
  written for another repository, or when every run that it keeps closed the ledger, ran with no
  forge, or diverted. An open, labelled issue that no envelope names, for example one opened by
  hand, stays unseen until the list shows it again. Read as "no ledger", an omitted ledger makes
  `finish` open a second ledger with no memory and lose the state of the first one (held rows,
  carried findings).
- The run-over-run delta mechanism is carried over unchanged: the hidden
  `<!-- audit-findings: [...] -->` marker moves from the PR body to the issue body and
  `parse_delta_block` / `compute_delta` are reused verbatim. What the marker _lists_ is the set of
  findings the body actually rendered, which under the size budget of §7.1 may be a strict subset of
  the run's findings — plus, on a run that passed `--manifest-file`, the ids of previous findings
  the collector still flags and the document did not carry
  ([collector design §3.3](fleet-audit-collector-manifest.md)).
- Findings render as rows in a findings table with per-finding anchors, each row naming its
  remediation state and, where one exists, its remediation PR.
- A clean run closes the issue **as completed** and closes any remediation PRs still open for that
  stream. Its closing comment carries the run's `checks_run` evidence table, since the body is not
  rewritten on a clean run, and the close is refused — `status: "HELD"`, ledger left open with a
  comment — when the previous body carried a finding whose check this run's own `checks_run` says
  ran again on that cluster and the document neither reports it nor explains it under
  `resolved_because` (#1683) — or, on a run that passed `--manifest-file`, whose candidate the
  collector still emits and the document has not moved under `declared`
  ([collector design §3.3](fleet-audit-collector-manifest.md)). `start` hands the worker the
  carried findings so it can. A previous finding on a cluster the run lists in neither
  `scope.clusters` nor `scope.skipped` holds nothing: the run's fleet listing has no such cluster,
  which is a cluster deleted since the finding was filed, and a ledger held open for it would never
  close (`bench/tasks/fleet-audit-clean-close-reads-clean`). The close retires it, but the
  all-clear names it under "Not confirmed fixed" by cluster and id, `resolved` leaves it out (on
  the JSON line, in the stored envelope, on the since-last-scheduled line and in the whole-run
  count), the JSON line lists it under `retired_unlisted`, and the run is never silent over one.
  The lead of that all-clear and the banner `close_ledger_reads_clean` puts at the top of the
  closed ledger say the same: with a retired finding, neither claims that every finding is gone
  or that all of them are resolved; both count the retired ones as not confirmed fixed, and the
  banner names their ids, or counts them alone when the names would push the body past the
  forge's limit.
  The store ledger applies the same rule; the no-forge record keeps ids with no places, so a run
  with no repository cannot tell such a finding apart and counts it resolved as before. After the
  close, the run changes the title to `0 findings` and puts a
  banner above the old body, so the closed issue does not show its findings as open. After and not
  before: if the close fails, an open ledger must not show an all-clear. The old
  body stays below the banner as the record. A later run with findings opens a new ledger, because
  the open-ledger search lists open issues only.
- `[SILENT]` has one rule and `finish` computes it, returning the answer as `silent_ok` (§7.5). It
  is true only when the run moved nothing an operator needs to hear about: `new == 0`,
  `resolved == 0`, no new or changed coverage gap, no held close, no remediation PR opened or closed, on a
  scheduled run the same published ids and the same set of noted objects as the last scheduled
  run (§7.5), and no
  collector candidate the document dropped ([collector design §3.5](fleet-audit-collector-manifest.md)). If any of those fails
  the agent reports the ledger issue URL and a one-line summary — a run that resolved five findings
  and found nothing new is _news_, the audit reporting that the fleet got better. And a run that
  finds a new or changed coverage gap is never silent even when both counters are zero, because "I
  found nothing" and "I could not look" are different statements and only one of them is
  reassuring (§7.4). A gap that is the same as on the stored previous run does not make the run
  speak again (§7.4 says why); for a scheduled run, the previous run is the last stored scheduled
  run. `silent_ok` is the _scheduled_ verdict: only a run that passes
  `--scheduled` can get `true`, so an operator-dispatched run always reports (§7.5).

### Tier 2 — remediation pull requests

Narrow PRs, each proposing the fix for one finding (or one group of findings whose manifest paths
collide), based on `main`, linked to the ledger issue with `Part of #<issue>`.

- Branch: `platform-agent/fix-<audit-id>-<slug>-<digest>`, where the digest is the first ten hex
  characters of a SHA-256 over the group's **sorted set of remediation paths** and the slug is a
  readable fragment of the first path's stem. **The branch name is the source of truth for the
  finding↔PR link.** It survives anyone editing the issue body, and a single
  `gh pr list --label audit:<audit-id> --label audit:remediation --state all
--json number,headRefName,state,mergedAt,closedAt,url,body,labels` reconstructs the whole mapping in
  one API call. Three of those fields are load-bearing rather than incidental. `body` carries the
  pull request's own delta block and its `audit-id-scheme` stamp, which say which findings a merged
  or closed pull request claims (see the bullet on settled pull requests below). `labels` carries
  §3.3's harness-close-versus-human-close discriminator, `audit:stale-closed`, so dropping it from
  the projection would silently make every close look final. `closedAt` is what §3.1's superseded
  rule compares a `/remediate` timestamp against; without it every stale command wins by default,
  which is the failure that rule exists to prevent.
- **The branch is keyed on the files, not on the finding ids.** An earlier draft of this section
  named the branch after the lowest-sorted member id, which does not survive contact with the way
  the model actually works: ids are regenerated from scratch every run, so the day an SOP heading is
  reworded — or the day one finding in a two-finding group is fixed and the survivor becomes the new
  lowest id — the branch name changes, the `headRefName` lookup misses, and the harness opens a
  second pull request proposing a fix that is already sitting in review. The set of paths a fix
  touches is the stable thing, so that is what the name is derived from.
- **A settled pull request claims only the findings it names.** The file-set key has one
  consequence: a finding that the delta block of a merged or closed pull request does not name — a
  different check that later writes the same file, for example — lands on that pull request's
  branch. An open pull request claims its whole group: runs do not
  rewrite it, but while it is open its branch is busy and the sweep cannot open a second pull request
  there, so the link shows the reader what blocks a new finding. A merged or closed one claims only
  the ids in its own delta block, so the merged-but-persists comment does not name the new finding.
  A merged pull request, or one a person closed, still blocks automatic promotion for every finding
  on its branch: a promotion opens the whole group, so it would propose the settled fix again on that
  branch. The ledger shows the new finding with no pull request and names the blocking pull request
  on its state line. An explicit `/remediate` follows the rules of §3.1. A pull request the harness
  closed as stale blocks nothing, and the sweep opens the group again. When the body has no delta
  block under the current id scheme, the pull request claims the whole group; so after a change to
  `ID_SCHEME`, every settled pull request claims its whole group again, and the ledger links new
  findings on those branches to the old pull request.
- **The finding id is still constrained**, to `^[a-z0-9]([a-z0-9._-]{0,98}[a-z0-9])?$` with no `..`
  segment and no `.lock` suffix — even though the path digest took it out of the branch name. The
  original justification was that it was a git ref component; that is no longer true, and a rule
  whose stated reason has evaporated is a rule someone deletes. Two live reasons replace it. The id
  is the **join key** of the ledger's hidden delta block and of the `audit-persists:<id>` marker,
  both matched by line-anchored regexes that whitespace or a stray newline would silently break —
  and a silent break here means the delta reports every finding as new. And it is **typed by a
  human** in `/remediate <id>`, which rules out case variation and shell metacharacters. The git
  constraints are kept as a superset rather than relaxed: they cost nothing, the SOP-generated
  shapes already satisfy them, and a future change that puts an id back in a ref then finds the
  gate already in place. The
  SOPs already build ids deterministically from lowercased slugs; the rule makes that a hard gate
  rather than a convention, and `hack/check-docs-terminology.sh` now extracts the pattern from
  `FINDING_ID_RE` and fails the build if any document quotes a different one.
- Body carries only that finding (or one section per member for a group): evidence, impact, the
  recommendation, `## Files`, and the trailing `<!-- audit-findings -->` delta block plus
  `<!-- audit-id-scheme -->` stamp.
- Labels: `agent:audit`, `audit:<audit-id>`, `audit:remediation`, `severity:<highest>`, and on a
  scoped install `audit-scope:<slug>` (§8); the listing drops another install's pull requests, and
  the open-proposal lookup on a branch adopts none of theirs. Two installs that stage the same
  path would share a branch name, so when another install's open pull request holds the primary
  name (`foreign_proposal_on`), a scoped install lands its fix on the primary name plus its scope
  digest (`scoped_group_branch_for`), and the mapping from a group to its pull request reads the
  primary name first and the scoped name second. The primary name stays for every install with no
  such neighbour and for every pull request open today, so nothing is renamed on upgrade. A pull
  request with no scope label is from before scopes, and the listing keeps it, since the install
  that opened it cannot be read off it. The stale close on a scoped install therefore leaves an
  unlabelled open pull request alone when none of the ids it covers was on this install's ledger
  (the last body's hidden block, the stored document behind it, and the complete block of a body
  that cut findings for space, handed to the stale close as its `previous_ids`), is current, or
  is shielded by a namespace this install declared: in the mixed-version window of an upgrade,
  every install that shares the repository reads such a pull request as its own, and closing it as
  stale or as "no longer reproduces" would retire another install's fix over a fleet this run never
  read. The run logs the pull request it leaves. This install's own pre-scope fix whose ids the
  shared ledger happened not to carry is left open the same way, for a person to close. A forge
  with no labels skips nothing: no pull request there carries a scope label, and the listing already
  proved each one this install's.

## 3. Decisions

Recorded with rationale so a later reader does not re-litigate them.

### 3.1 Gating — hybrid: auto above a severity floor, pull-based for everything else

A remediation PR opens automatically **iff** the finding satisfies all of:

1. `severity` ranks at or above `UNVOUCHED_PROMOTION_FLOOR` (`critical`), or at or above
   `AUTO_PROMOTION_FLOOR` (`major`) on a check in `MAJOR_SWEEP_CHECKS` whose collector candidate is
   graded that high too, and
2. `remediation.kind == "manifest"`, and
3. there is no **live** pull request on its branch, and
4. on a run that passed `--manifest-file`, the collector neither declined to flag it nor marked its
   fix `needs_triage` ([collector design §3.4](fleet-audit-collector-manifest.md)), and
5. the install's `KUBEAGENTS_AUDIT_AUTO_PROMOTE` switch is not `false` (step 7 below).

Every other finding stays prose in the ledger until a human asks for it. Rationale: the highest-risk
findings that have a mergeable diff should arrive ready to merge; the long tail must not turn six
streams into a notification firehose. At most five auto-promotions per run (§13 Q4); the surplus is
named in the ledger, in the same section that names what a collector manifest withholds from the
sweep ([collector design §3.4](fleet-audit-collector-manifest.md)). A finding the floor
passes over is named there too, as below the floor, up to twenty a block and a count of the rest
(`MAX_WITHHELD_ROWS`); `/remediate` reaches it, because an explicit request is not held to the
floor.

**Condition 1 is a rank comparison, not an equality**, and the distinction only shows up once the
floor moves off the top severity: an `==` test would file every `critical` under "below the floor"
the moment the floor became `major`, silently switching off the promotions that matter most. A
severity the harness does not recognise ranks below every real one.

The floor was `critical`, which selected almost nothing on a real fleet — the `critical` findings
were exposure problems closed with `gcloud`, and the ones attracting a declarative fix were graded
`major` and `minor`, so the two conditions were nearly disjoint and the sweep opened nothing while
the ledger showed twenty-six manifest remediations waiting. Lowering it to `major` across the
board was tried and does not hold: a SOP grades how bad a finding is, not whether its fix is safe to
open unasked, and the `major` manifests include a memory limit, a rollout strategy, a CronJob
concurrency policy, Binary Authorization enforcement and release-channel enrolment — each a change
its owner has to choose. Marking those one at a time with `needs_triage` is a denylist that every
new check has to remember to join.

So `major` is an allowlist. `MAJOR_SWEEP_CHECKS` names the checks whose fix is additive and reads
whole in one screen — a PodDisruptionBudget, turning off a token for a ServiceAccount nothing has
granted, an On-Demand fallback at the bottom of a ComputeClass — and only those open at `major`.
The collector has to stand behind the grade: its candidate must exist, so a `needs_triage` marker
could have been set on it, and must itself be at least `major`, so the model's re-grade of a `minor`
candidate does not decide that a pull request opens. Everything else is held to `critical`. `minor`
stays below both floors — defence-in-depth work a reader may reasonably never ask for.

"Live" rather than "in any state" is condition 3's whole point, and the distinction is between two
kinds of closed PR. One the harness closed itself as stale carries the `audit:stale-closed` label,
and if the finding comes back, re-proposing the fix is exactly right. One a **human** closed is a
considered rejection, and re-opening it every morning would be the harness overruling a person on a
schedule. A merged PR is likewise not re-promoted — a finding it claims is `pr-merged-persists`
(§4), which is a different problem and gets a different treatment, and a finding it does not claim
is `open` and blocked (§2).

**The human trigger is an issue comment command:** `/remediate <finding-id>`, or `/remediate all` to
promote every eligible finding in the stream. On its next run the audit parses the ledger issue's
comments, promotes the named findings, and replies once with the PR links. The command is honoured
only from a commenter with write access to the repo (`canWrite: true` from the forge's `identity`
operation, mapped internally by `read_comments` to `"COLLABORATOR"` versus `"NONE"`; §13 Q5).

Only `manifest` remediations are promotable. `/remediate` naming a `gcloud` or `manual` finding is
refused with a comment explaining that its remediation is a command to run, not a file to merge — a
PR with no diff is precisely what this redesign exists to eliminate.

_Rejected alternative:_ checkboxes in the issue task list. A checked box conventionally means "done",
not "please open a PR", and the semantics fight the body being rewritten every run. The comment
command is explicit, auditable, repeatable, and needs no state that the body rewrite could clobber.

_Idempotency:_ commands are never marked as processed — the comment is never edited, reacted to, or
otherwise mutated, and that is deliberate: a repo writer who closes a remediation PR must be able to
re-issue `/remediate` and have it take effect. For a **promoted** finding this needs no state at all;
the finding already has a branch and a PR discoverable by name, so re-reading the same command on a
later run is a no-op by construction.

_But a command that is never marked processed is a command that is read again every morning_, and
that turns the escape hatch of §4 into a way around the close button. A `/remediate` posted in March
would re-open, in April, the pull request a human closed in April — and again in May, and every
morning after, which is the exact loop the harness/human close split exists to prevent, re-entered
through the door left open for changing one's mind. So an explicit request overrules a human close
only when the request was written **strictly after** it. An older one is not honoured and not
silently dropped: it is reported as `superseded`, naming the close that answered it and the fact
that a fresh `/remediate` would be honoured. Unknown timestamps on either side lose the comparison,
because the two failures are not symmetric — an unrequestable finding costs one more comment, an
uncloseable pull request costs the reader's belief that the close button does anything.

The actions that must happen _exactly once_ have no such natural key, so each gets a **hidden
marker**, the same technique the delta block already uses. Every one of them is written into the
comment the harness posts to do the thing, never into a body:

- `<!-- audit-persists:<finding-id> -->` in the persistence comment on the merged remediation PR.
  Present means that comment has already been posted for that finding; absent means post it.
- `<!-- audit-refused:<comment-node-id> -->` in the refusal reply on the ledger. Present means that
  specific `/remediate` comment has already been refused; absent means reply and record it.
- `<!-- audit-acked:<comment-node-id> -->`, likewise, in the acknowledgement of a `/remediate` that
  was **accepted**. A request that is honoured needs answering exactly as much as one that is
  refused — the requester is owed the PR links — and a standing comment on a long-lived ledger would
  otherwise be re-answered every morning for as long as the issue is open.
- `<!-- audit-stale-closed:<pr-number> -->` in the stale-close comment. It records that the comment
  was posted, and nothing more; the harness-versus-human discriminator of §3.3 is the
  `audit:stale-closed` **label**, which is the thing the state derivation actually reads.

**The marker goes in a comment, not in the body it is about, and that is the load-bearing half.**
The ledger body is regenerated from scratch on every run, so a marker written there is erased by the
next morning's edit and the "exactly once" guarantee lasts one day. A comment is append-only: the
harness can add to the thread but never rewrites what is already in it, including its own earlier
replies. So the readers scan the comment thread before concluding an action is still owed.

**And they count only the comments this harness wrote.** Every one of these markers suppresses
something, and the value each is keyed on — a finding id, a pull-request number — is printed on the
public ledger, so there is nothing to guess. A reader that believed any comment let anyone post
`<!-- audit-persists:<id> -->` on a merged remediation PR and permanently mute "this fix merged and
the finding still reproduces", leaving no trace but the comment itself. Each read is therefore
gated on `viewerDidAuthor`, GitHub's answer to "did the caller write this", with the `[bot]` login
suffix as the fallback for a comment struct that arrived without it. The pull-request _body_ is not
read for these once-only comment markers (though it does carry the creation-time
`<!-- audit-findings -->` delta block and `<!-- audit-id-scheme -->` stamp that `_pr_covers` reads in
§2): the harness never writes a persistence or stale-close marker into a body, so a body match for
those could only have come from whoever can edit the body, which on a remediation branch includes its
author.

Keying the `/remediate` markers on the **comment node id**, not the finding id, is what lets a later
`/remediate` for the same finding be answered again: the second comment is a different comment, and
a person asking twice is asking twice.

Idempotency lives in comments the harness itself wrote, never in the command comment a human wrote.

### 3.2 A first-class `recommendation` field

`remediation.note` is a one-liner and cannot carry the argument a reviewer needs. Findings gain a
required `recommendation` object:

```json
"recommendation": {
  "action": "Apply a default-deny NetworkPolicy to the payments namespace.",
  "rationale": "Namespace-scoped default-deny is the smallest change that closes east-west exposure without touching the mesh config; a mesh AuthorizationPolicy would also work but takes effect only for injected pods.",
  "risk": "Any unlabelled cross-namespace traffic into payments breaks on apply. Verify with the traffic query in the SOP first."
}
```

- All three sub-fields are required, non-empty strings, for **every** finding — not only promotable
  ones. Making it conditional would let the agent defer the hard thinking to promotion time, when the
  evidence is no longer in front of it.
- Rendered in the ledger under each finding, and as the PR body's "Why this fix" section.
- Cost: a validator change plus a prose section in all five governance SOPs.
- **Size cost, measured.** An SOP-shaped finding renders at roughly 968 characters today; the
  required `recommendation` (`action` + `rationale` + `risk`) takes that to roughly 1,439. Against
  GitHub's 65,536-character body limit, overflow therefore moves from N≈67 findings to **N≈45**.
  This is the reason §7.1 specifies a size budget. It is not an argument against the field: the
  reviewer's argument is worth more than the forty-fifth minor finding, so the field stays required
  and the renderer learns to truncate.

### 3.3 Stale remediation PRs are auto-closed — over complete coverage, with one exception

When a **complete** run no longer reproduces a finding that has an open remediation PR, the PR is
closed with a generated comment naming the date and each finding it was opened for. Over a partial
run nothing is closed (§7.4): retiring a fix asserts that its finding is gone, and an audit that
could not read the cluster has no standing to assert it. The one exception is the compliance
stream's shield close: a pull request whose remaining findings share a namespace with a declared
2.7 workload proposes a fix the declaration forbids, so it is closed on the declaration, over a
partial run too, with a comment that says the findings stay on the ledger.

The comment does **not** print the command that no longer reproduces, or its output, and an earlier
draft of this section promising both was wrong about what is knowable at that moment. A resolved
finding is by definition absent from the current document, so its evidence is not in hand; the only
place it survives is the previous run's stored report, whose document `finish` reads only for
titles; carrying the evidence through to the comment is not built. The renderer emits the command only on the rare path where a caller
supplies the finding — and says nothing rather than print an empty code fence.

Accepted risk: this can close a PR a human was mid-review on. Mitigations, all three required:

- The closing comment states plainly that the PR may be reopened, and says **exactly** what happens
  if the finding returns: a manifest finding graded at or above the auto-promotion floor is normally
  re-proposed automatically on this same branch, at most five per run, and anything else is listed on the ledger as awaiting
  `/remediate <finding-id>`; on an install whose `KUBEAGENTS_AUDIT_AUTO_PROMOTE` switch is off, that nothing is
  re-proposed without a `/remediate`. The comment is not allowed to promise a fresh pull request to every
  reader, because auto-promotion does not open one for every reader — and the findings it silently
  would not re-propose are precisely the low-severity ones nobody is watching for.
- **The branch is not deleted on close.** Branches are cheap and any human fixup pushed to the branch
  survives. A branch is reset only when the same finding is promoted again.
- **The close is labelled `audit:stale-closed`.** Without a marker, next month's run cannot tell its
  own close from a maintainer's rejection, and it must treat those oppositely (§3.1). The label is
  the harness signing its own work; removing it makes the close permanent.

Two orderings inside that sequence are load-bearing, and both are the kind of thing that only shows
up when a `gh` call fails:

- **Label first, and refuse to close without the label.** An _unlabelled_ close is worse than no
  close at all — it is indistinguishable from a human rejection, so the finding is retired
  permanently and never re-proposed. A labelled pull request that is still open costs one line of
  log noise and is finished on the next run. So a failed label edit skips the close entirely.
- **Announce at most once; close as many times as it takes.** The `audit-stale-closed` marker
  records that the comment was posted, not that the close succeeded. Every pull request reaching
  this step is open, so a marker already on the record means an earlier run commented and _then_
  failed to close; treating it as proof of the close leaves the PR open forever while the ledger and
  the run summary both report it closed. The retry re-issues the close without repeating the
  comment. For the same reason a close whose `gh` call fails is never added to `prs_closed` — a run
  summary that describes work that did not happen is worse than one that admits it.

### 3.4 Replace the PR-report path outright

No flag, no deprecation window, no dual mode. `audit_pr.py` becomes `audit_report.py`, the
PR-as-report rendering is deleted, and all five SOPs plus the site docs are rewritten in the same
change.

**No legacy reconciliation, and none is needed.** `finish` does not hunt for an open report PR on
the legacy `platform-agent/audit-<audit-id>` head branch, because no such PR can exist: the
PR-report path lives only on an unmerged feature branch, `main` carries no fleet-audit crons, and no
released image has ever opened a report PR. A guard keyed on the legacy branch name would be dead
code from birth — untriggerable in every environment that can run this skill, and therefore
untestable except against a fixture invented to justify it. The replacement is a replacement; there
is no fleet state left over from the model it replaces.

## 4. Finding lifecycle

The ledger renders each finding in exactly one state. Transitions are computed per run, never stored.

| State                | Condition                                             | Rendered as                           | Action taken                                            |
| -------------------- | ----------------------------------------------------- | ------------------------------------- | ------------------------------------------------------- |
| `open`               | reproduces; no PR on its branch                       | `open`                                | none, unless it qualifies for auto-promotion            |
| `pr-open`            | reproduces; branch has an open PR                     | `fix proposed` + link                 | **labels re-asserted** — the PR itself is untouched     |
| `pr-merged-persists` | reproduces; branch PR is merged                       | `⚠ fix merged, still reproduces`      | comment once on the merged PR; never reopen it          |
| `refused`            | reproduces; branch PR closed unmerged by a **person** | `fix refused` + link                  | none — the close stands until someone says `/remediate` |
| `withdrawn`          | reproduces; branch PR closed unmerged by the harness  | `fix withdrawn, awaiting re-proposal` | eligible for promotion again, exactly as if it had none |
| `resolved`           | no longer reproduces; PR open or absent               | not rendered — see below              | close any open PR (§3.3), keep the branch               |
| `resolved-merged`    | no longer reproduces; branch PR is merged             | not rendered — see below              | none; a merged fix that worked is the expected ending   |

Every row that names a PR state applies only when that PR claims the finding; a merged or closed PR
claims only the ids in its delta block (§2). An `open` finding can also sit on a branch whose merged
pull request, or one a person closed, does not name it. The ledger shows no PR state for it, and its
state line links that pull request as the reason the sweep opens no fix; a `/remediate` proposes a
fix for every finding in the group that still reproduces.

**The last two rows have no rendering, and the "Rendered as" column cannot be made to give them
one.** A finding that no longer reproduces is absent from the run's document, so there is no row in
the findings table to carry a state — `derive_finding_state` is only ever called with
`reproduces=True` in production, and the two resolved labels never reach a reader. What the reader
sees instead is the delta comment, which names the resolution by id and by the title recovered from
the previous run's stored report. The distinction between the two states survives only in the code, where it
decides whether a pull request is closed as stale or left alone because it already merged.

Three of the rendered rows are easy to misread, and two of them were wrong in an earlier draft:

- **`pr-open` is not refreshed.** The draft said "refresh the PR body if the evidence changed",
  which would have the harness force-push over a reviewer's own commits every morning. An open
  remediation PR is left alone; the ledger links it, and the diff is whatever a human last made it.
  Its **labels** are the single exception, re-asserted on every run: they are the harness's own
  index of what it still owns rather than anything a reviewer authored, and a stripped `agent:audit`
  or a `severity:` frozen at what the group used to be loses the pull request from the views triage
  works from. Labels only — no push, no rewritten body — so the promise above still holds.
- **`refused` is a human decision, not a rejected command.** It is what a finding looks like when
  someone closed its fix without merging — a considered "no" the harness must not overrule by
  re-proposing the same fix tomorrow. In the proposed Decision Memory ingestion pipeline ([`memory.md`](memory.md)), only a collaborator close (`can_write`) carrying a non-situational technical reason records an advisory `status:rejected` lesson (superseded when a later PR merges on that path), whereas uncommented, situational, or non-writer closes retire the pending lesson candidate (`status:retired`). (A refused `/remediate` is a _reply_, not a finding state;
  there is no finding to put in a state, which is why the draft's condition for this row did not
  correspond to anything the renderer could compute.)
- **`withdrawn` is the other half of that row**, and splitting the two is not cosmetic. A closed
  unmerged pull request is two different events: one the harness closed itself under §3.3 because
  the finding had stopped reproducing, and one a person closed because they did not want the fix.
  The discriminator is the `audit:stale-closed` label the harness applies as it closes. Rendering
  the first as `fix refused` states that a person declined a fix when no person was involved, and
  the reader who believes it leaves alone the one case the harness is waiting to re-propose — a
  flapping finding would be fixable exactly once, and never again after its first quiet day. So a
  `withdrawn` finding is treated as having no pull request at all: auto-promotion picks it up on the
  usual terms (at or above the floor, `manifest`, under the cap), and `/remediate` reaches it
  without the after-the-close age test a `refused` finding imposes.
  A `refused` one is reachable only by `/remediate <id>` from someone with write access, and only by
  a command written _after_ the close — an older one is reported as `superseded` rather than
  honoured, because a comment nobody can edit away would otherwise re-open a human's close every
  morning forever.

`pr-merged-persists` is the state the current design cannot express and is a primary reason for the
change. It must be visually distinct in the ledger. Its row and its comment give the cause when the
collector saw it: Config Connector not applying the declaration (§6, `finish`).

The two "once" obligations in the last column — the comment on a merged PR and the reply to a
refused command — are enforced by the hidden `audit-persists` / `audit-refused` markers of §3.1,
carried in the harness's own comments, not by mutating anything a human wrote.

## 5. Grouping

The promotion unit is a **non-overlapping remediation group**, not a finding. Findings whose
`remediation.path` values intersect must share one PR, or their branches conflict on merge. In
practice groups are almost always singletons.

- Group key: the sorted tuple of manifest paths, unioned transitively across findings that share any
  path.
- Branch name for a group: `platform-agent/fix-<audit-id>-<slug>-<digest>` over that same sorted
  path tuple (§2), with every member finding named in the PR body and, while that PR is open, each
  linking back to it from the ledger (see the last bullet for a settled PR). Deriving the name from the group key rather than from a member id is what
  makes it stable across runs: the key is the set of files, and the group survives its members being
  renumbered or partially fixed.
- Promoting any member of a group promotes the whole group. The reply comment says so.
- A merged pull request, or one a person closed, claims only the members its delta block names. A
  member it does not name shows on the ledger with no pull request, and the settled pull request
  still blocks its automatic promotion (§2).

## 6. Script surface

`agents/platform/skills/fleet-audit/scripts/audit_report.py` — the subcommands below, plus
`draft`, the content-mode reads and `precheck`; `precheck` and the `precheck` key it adds to the
`finish` line are in [`fleet-audit-collector-manifest.md`](fleet-audit-collector-manifest.md) §3.7.

### `start --audit <id>`

Resolves the repo, refreshes credentials, establishes the GitOps clone, ensures labels, locates the
stream's open ledger issue, and returns the scratch path for `findings.json`. Emits:

```json
{
  "issue": 128,
  "repo": "acme/fleet",
  "workspace": "/opt/data/gitops/compliance-audit/acme__fleet",
  "findings_path": "/opt/data/scratch/findings_compliance-audit.json",
  "pending_remediation_requests": ["netpol-missing-payments"],
  "context_repos": ["acme/terraform-live"],
  "declared_intent_repos": ["acme/fleet", "acme/terraform-live"]
}
```

`pending_remediation_requests` is the parsed set of `/remediate` targets from the issue's comments,
surfaced early so the agent knows which findings need a manifest written during inspection.

`context_repos` is the `context_repos` key of the same ConfigMap: repositories an SOP's
declared-intent step reads before it reports a posture as a finding (#1341). It is a separate key
from `managed_repos` because the managed list feeds the broker's push gate, the repository resolver
and the minter policy, and a `role: context` marker inside it would have been flattened into a
writable entry by the shared parser; a key no write path reads is read-only by construction (the
minter policy does read it, for a `contents: read` grant the broker's own clone presents).
The document may carry a `declared` list beside `findings` — a finding's four identity fields plus
the `repo`, `path` and `excerpt` of the declaration — validated for scope, a non-overlapping
identity, a `check` in the stream's `declarable` set (its posture checks, held in `AUDITS`
beside the roster; a fault check or a stream with no declared-intent step is rejected), and an
`object` of a kind the check files where the check fixes one (`DECLARABLE_OBJECT_KINDS`: the cost
checks' kinds, `NodePool/` for the stockout pool check, `Snapshot/` for the compute snapshot check and `NetworkPeering/` for the networking peering check), and never
given an id, so it enters no delta and no pull request. The obtainability SOP (§4a) is the pilot;
the schema and the ledger section it renders to are stated in the skill file, and `finish` reports
the list's length as `declared`.

`declared_intent_repos` is the set that step must account for — the GitOps repository plus every
`context_repos` slug, folded to one entry each — and `start` writes the same set to a run record
beside the findings document (`run_<audit-id>.json`). `start` clears the previous record as its
first act and writes the new one last, after every step that can fail and before it prints, so the
record is never newer than the list the worker was handed and a `start` that failed leaves none.
The document may carry a top-level `declared_intent_searched` list of `owner/name@sha` strings, one
per repository the step searched, validated for shape (the slug rule `declared[].declaration.repo`
uses, a sha of 7 to 40 lowercase hex characters) and rejected on a stream with no `declarable`
set. `finish` measures it against the run record, not the ConfigMap at finish time, and holds the
record to the repository it is finishing, so a multi-repository cron cannot measure one
repository's document against another's record: whenever any cluster's `checks_run` names a
declarable check and the list does not cover every slug in the record — or there is no usable
record — every finding whose check is declarable is withheld and the run goes partial (§7.4).
`remediate` applies the same withhold and refuses a withheld id by name. The sha comes from the
reads: `list`, `grep` and `fetch` print the broker's tree sha, and in content mode
`inspect_repository.py clone` prints it for a context copy (#1477).

`start` also performs the search itself: it reads each repository in that set for `declares:`
frontmatter within the paths its `.kube-agents/intent.yaml` names — in content mode copying the
intent directory first and then only those paths, so the copy's caps count notes rather than
manifests — files the result in `declarations_<audit-id>.json`, records each repository it read
completely (every note under the searched paths arrived and was read) under `searched` in the run
record, and `finish` unions that list into the document and moves each covered finding to
`declared` before the withhold (#1576, #1577). The join moves `hpa-cannot-scale` only at the
severity the SOP fixes for its `min == max` shape; the dangling-target fault shares the slug and
stays a finding. It moves `netpol-missing` only on a `Namespace/` object, and `single-zone-nodepool`
only when the collector's excerpt opens with `single-zone (` and carries no `at its autoscaling
ceiling:` clause — the one rule read off the excerpt rather than the identity or the severity,
because the two arms of that check share both; the prefixes are the collector's own constants,
pinned by a test. An item may carry `expires`, an ISO 8601 date (`YYYY-MM-DD`, UTC) that is the
last day it stands: `start` files the date and `finish` holds it to the day the run started, from
`start`'s record, whatever day the join or a later `remediate` happens to run on, so a lapsed item
moves nothing, declares no collector candidate and shields no sibling, and the finding
it covered publishes with a _Declared intent expired_ line naming the note and the date — the
renewal is an edit to the note, never one the harness makes. A standing item for the same posture
wins over a lapsed one. The Declared intent row of an item with a date says what day it stands
until, and a hand-written `declared[].declaration.expires` is held to the format always and to the
same run-start day by `finish`, so one run gives a date one answer whichever route filed it.

`workspace` is the clone, and it is not decoration. The audit cron starts in the agent's profile
directory, which is not a working tree — so there is nothing to `git add` into and nothing for
`git config --get remote.origin.url` to answer. The harness therefore clones lazily on the way in,
and **every `remediation.path` is resolved against this directory**. A manifest written anywhere
else is a file the harness will never find. The clone is keyed by audit id so the six streams do
not share a working tree; [`gitops-workspace-leases.md`](gitops-workspace-leases.md) owns that
layout.

That also fixes an ordering problem worth recording: the GitHub App token is repo-scoped, so it
cannot be minted before the repo is known, and the repo used to be derived from the clone the token
was needed to create. The repo now comes from the managed repositories ConfigMap (`$GITOPS_STATE_CONFIGMAP`),
with workspace lease markers and the git remote kept as fallbacks. This resolves §13 Q1 in passing:
`github-issue-resolver` and `fleet-audit` read from the same ConfigMap, so the two skills now agree
by construction rather than by coincidence.

The order is `--repo`, the lease record, the repository with `role: gitops`, and then the one managed
repository. The lease record lasts on the shared volume across runs, so it counts only for the run
that wrote it: while the stream's in-flight note exists and the lease is not older than that note.
A `--repo` run, or a role that moved since, therefore does not hold later runs on the old repository. The operator writes the repository with `role: gitops` to the
`gitops_repo` key of the same ConfigMap, as one `managed_repos` entry, and removes the key when no
repository has that role. The key is read only when more than one repository is managed, and a key
that names a repository not in `managed_repos` is ignored. So an install that manages a second
repository (Terraform, applications) still sends the ledger issue and every fix to its GitOps
repository, and a context repository is never the target. With several managed repositories and no
`role: gitops`, the run takes the no-forge path with the reason and the fix (give one repository
that role, or pass `--repo` for one run; the upgrade retrospective gets only the first, because
its SOP passes no `--repo`): the findings go to chat and the report store, and the
harness never chooses among the repositories, nor may the agent.

Before it publishes, `start` lists one open issue in the resolved repository through the broker and
records the result in the run record. `finish` follows that record, and lists one only when there is
no record of this run. When the forge answers that the repository is missing or that the credential
cannot see it (`FORGE_NOT_FOUND`, `FORGE_FORBIDDEN`, `FORGE_UNAUTHENTICATED`), or the broker does not
manage it (`REPOSITORY_NOT_MANAGED`), the run takes the no-forge path of a run with no repository:
the findings go to the report store and to chat, and the note names the repository and the reason.
It does not try another repository. Such a run is never silent, on every run, and it is not compared
with the no-forge history of the store, so its new and resolved counts are unknown. Its envelope is
stored under that repository's own store directory, marked unreachable, so the store keeps one
directory for the stream; a run with no repository never uses a marked envelope as its baseline, and
the forge path reads its memory from the newest envelope that is not marked. A broker that does not answer is `BrokerUnavailable`, as on every
other forge call, and any other refusal leaves the run on its forge path.

Before that listing, `start` asks the forge's `capabilities` where the ledger goes
([`version-control-support.md`](version-control-support.md#the-ledger-without-issues) §8). A forge
with no issue verbs, or with issues and no labels, keeps the ledger in the report store, and its
remediation pull requests still open on the forge. `start` then clones the repository, looks up no
ledger issue, prints `"ledger": "store"` and a note with the reason, reads `carried` from the ledger
body the previous such run stored, and lists one open pull request instead of one open issue. On a
forge with no labels it creates no label; on a forge with labels and no issues it ensures the labels
as the forge path does, because the remediation pull requests carry them. An answer that cannot be
read keeps the forge path, so a transient fault never moves a ledger. The run record carries the
decision as `ledger`, `remediation` and `reason`; a record without them reads as the forge path for
a repository, and as the no-forge path for `no_forge/local` or an `unreachable` pair. For an
`unreachable` pair the record also keeps `probe`, the listing that found the repository unreachable,
and the note follows it with no broker call: only a refused issue listing tells the operator to
enable issues. A record without `probe` reads as the issue listing.

`finish` on such a run applies every guard the forge path applies before it publishes (the
declaration, missing-file, Config Connector and Kustomize passes, and the unwritten-fix refusal),
then opens, syncs and stale-closes the remediation pull requests as steps 2, 7 and 8 below do,
with the same cap and switch, through the label-free paths on a forge with no labels. It writes no
ledger and reads no `/remediate` comment: a person asks in chat, and `remediate` opens the fix with
no ledger link. A clean run closes a stale pull request only over complete coverage and with every
finding of the stored ledger accounted for, as step 5 requires: a finding that the collector still
flags is not accounted for, whatever `resolved_because` says. A refused listing of the remediation
pull requests (the scan cap of a forge with no labels, or an unknown login) does not stop the run:
the store is its only record, so it stores the findings, opens, syncs and closes no pull request,
and names the refusal under `remediation_refused` in its JSON line, its envelope and its summary. The previous ledger is read as the
forge path reads the stored body of the issue, with no issue to check it against
([`fleet-audit-report-store.md`](fleet-audit-report-store.md) §2): the held set and the carried held
rows come from its body, a body from an earlier identity scheme is re-spelled and withholds
`resolved` on a findings run, and the held findings render on the stored body. A store whose last
write failed or whose record cannot be read has lost the previous ledger. A store that does not
exist, or that holds only records of runs that could not reach the repository in a ring that is not
full, has no previous ledger when no remediation pull request of the stream is open, and the run is
first; with one open, it has lost the previous ledger, because the store is its only copy. A clean run over a store that lost
the previous ledger closes nothing, holds the ledger open, and stores an envelope with
`ledger_held_open` true and `delta_known` false; the next run reads that envelope as a lost memory
again, as the forge path's next run does when the envelope names no issue, until a run that reports
findings stores the ledger again. Its status is
`STORE_LEDGER`; the report store holds the ledger
([`fleet-audit-report-store.md`](fleet-audit-report-store.md) §2), and the chat summary names the
findings, the pull request links and the reason. `silent_ok` follows §7.5: nothing is wrong with
the repository, so a scheduled run with nothing new is silent.

`start` is also the **only** subcommand that scrubs the working tree — see the note under
`remediate`. Note the removed behaviour: it no longer resets a report branch. There is no report
branch.

### `finish --audit <id> --findings-file <path> [--dry-run] [--scheduled] [--manifest-file <path> | --no-collector-manifest <why>]`

The two collector flags are the subject of
[`fleet-audit-collector-manifest.md`](fleet-audit-collector-manifest.md), which says why a stream
whose SOP runs a collector must pass one; on any other stream the steps below are the whole of
`finish`.

1. Validate the document (existing validator plus `recommendation`, the finding-id charset rule of
   §2, and the scope rules of §7.2). Then keep the previous run's words for each finding whose
   evidence and severity did not change
   ([`fleet-audit-collector-manifest.md`](fleet-audit-collector-manifest.md) §3.2).
2. Reconcile: one `gh pr list` call builds the finding→PR state map from head branch names.
3. Compute the delta against the `<!-- audit-findings -->` marker of the ledger body the previous
   run stored ([`fleet-audit-report-store.md`](fleet-audit-report-store.md) §4), unless its
   `<!-- audit-id-scheme -->` stamp names a scheme this run cannot join against — then `resolved`
   is withheld for the one run it takes to rewrite the block.
4. Compute coverage gaps (§7.4). A gap does not stop the run; it narrows what the run may conclude.
5. Clean run → answer every unanswered `/remediate` on the ledger, then close the ledger issue as
   completed, close every open remediation PR for the stream, print `CLEAN`. **Unless the run is
   partial**, in which case the status is still `CLEAN` but the issue stays open with a comment
   naming the gaps and no PR is retired (the shield's close of §3.3 aside). **And unless the previous body carried a finding whose
   check this run's `checks_run` says ran again on that cluster** and the document neither reports
   nor lists under `resolved_because` — then the status is `HELD`, the issue stays open with a
   comment naming each such finding and the check that ran, no PR is retired (the shield's close of
   §3.3 aside), and `resolved` is `0` (#1683).

   The answers come **before** the close, and that ordering is the whole of the rule. "Every
   `/remediate` gets exactly one answer" cannot have the clean run as its exception: this is the one
   morning the issue disappears, taking with it the thread the requester would have re-asked on, so
   it is the one morning silence costs the most. The answer says the finding no longer reproduces,
   and whether the ledger is closing or staying open on partial coverage — except on a held close,
   where it says the run did not account for the findings the ledger carries, and, with a manifest,
   over a lost store record, where it says the run cannot tell whether the target was among them. Authorization is not
   consulted — nothing is being acted on for anybody, and the answer is equally true and equally
   useful to a commenter without write access.

6. Otherwise → render and create-or-edit the ledger issue, apply the severity label, post the delta
   comment when the delta is non-empty. Over a gap, the body keeps each previous finding on a target
   that this run did not check, under _Not re-checked this run_ (§7.4).
7. Auto-promote every eligible manifest finding at or above the severity floor (§3.1) — at most
   five per run, the surplus named in the ledger as awaiting `/remediate` (§13 Q4) — and every
   authorised `/remediate` target, which is uncapped, by invoking the same code path as `remediate`.
   An install turns the automatic half off with `KUBEAGENTS_AUDIT_AUTO_PROMOTE=false` in
   `spec.deployment.env` (the operator forwards it to the shell sandbox, whose entrypoint writes
   it to a root-owned file the script reads first): the ledger then lists what the sweep would have
   opened as awaiting `/remediate`, and a pull request opens there only on a `/remediate` comment or a direct ask ([`remediation.md`](../../agents/platform/skills/fleet-audit/references/remediation.md)). The eval's inject lane runs that way.
8. Close stale PRs (§3.3), unless partial, when only the shield's close is made; comment once on `pr-merged-persists` PRs; answer every
   `/remediate` exactly once, with an acknowledgement or a refusal. Each "once" guard reads the
   hidden markers of §3.1.

The acknowledgement names a per-target outcome rather than a count, because "3 requests processed"
is indistinguishable from "3 requests silently dropped": opened with its URL, refreshed, already
open and deliberately not force-pushed over, `superseded` by a human close written after the request
(§3.1), or not published this run and queued for a retry. A **refusal** is likewise never silence.
Naming a `gcloud` or `manual` finding, naming an id that is not in the document, lacking write
access, writing `/remediate` mid-sentence where the line-anchored parser will not honour it,
writing it inside a block quote or CommonMark lazy continuation line, or writing it with no target at all each get exactly one reply.

Five of those six replies carry the ids that would have worked — capped at ten, then "and N more",
since a refusal is help and not a second copy of the report. **The write-access refusal deliberately
carries neither the id list nor the syntax.** Every other refusal is a correction to someone who may
retry and succeed; that one is a "no" to someone who cannot, and handing them a menu of fixes they
are not permitted to request reads as an invitation rather than an answer. It says what the rule is
and stops. The one deliberate silence is a mid-sentence or quoted mention from someone without write access:
their correctly-typed command would have been refused anyway, and two replies to one comment that
was probably never a command is a bot picking an argument. A `/remediate` the harness itself renders
into a comment is always inside a code span, and inline code is stripped before the mention search
runs — otherwise the ledger reads its own replies back on the next run and answers itself forever.

Exit contract — the keys below on every line:

- `{"status":"OPENED","issue_url":"…","new":7,"resolved":0,"prs_opened":["…"],"prs_still_open":[],"prs_closed":[],"partial":false,"coverage_gaps":[],"silent_ok":false,"declared":0,"postures_withheld":[],"unaccounted":[],"publish_s":41.2}`
- `{"status":"UPDATED","issue_url":"…","new":2,"resolved":3,"prs_opened":[],"prs_still_open":["…"],"prs_closed":["…"],"partial":false,"coverage_gaps":[],"silent_ok":false,"declared":0,"postures_withheld":[],"unaccounted":[],"publish_s":41.2}`
- `{"status":"CLEAN","issue_url":"…","new":0,"resolved":5,"prs_opened":[],"prs_still_open":[],"prs_closed":["…"],"partial":false,"coverage_gaps":[],"silent_ok":false,"declared":0,"postures_withheld":[],"unaccounted":[],"publish_s":41.2}`
- `{"status":"CLEAN","issue_url":"…","new":0,"resolved":0,"prs_opened":[],"prs_still_open":[],"prs_closed":[],"partial":true,"coverage_gaps":["prod-eu-1: API server unreachable"],"silent_ok":false,"declared":0,"postures_withheld":[],"unaccounted":[],"publish_s":41.2}`
- `{"status":"HELD","issue_url":"…","new":0,"resolved":0,"prs_opened":[],"prs_still_open":[],"prs_closed":[],"partial":false,"coverage_gaps":[],"silent_ok":false,"declared":0,"postures_withheld":[],"unaccounted":["cluster-admin-binding.prod-us-east._.clusterrolebinding-debug-binding"],"publish_s":41.2}`
- `{"status":"CLEAN","issue_url":"…","new":0,"resolved":1,"prs_opened":[],"prs_still_open":[],"prs_closed":[],"partial":false,"coverage_gaps":[],"silent_ok":false,"declared":0,"postures_withheld":[],"unaccounted":[],"retired_unlisted":["model-image-floating-tag.retired-east.models.deployment-server"],"publish_s":41.2}`
  — `retired_unlisted` (only when not empty): the previous findings the close retired unread, on a
  cluster this run listed nowhere (§2).
- `{"status":"UPDATED","issue_url":"…","new":0,"resolved":0,"prs_opened":[],"prs_still_open":[],"prs_closed":[],"partial":false,"coverage_gaps":[],"silent_ok":true,"declared":0,"postures_withheld":[],"unaccounted":[],"publish_s":41.2}`

`postures_withheld` is the ids of the posture findings `finish` took out of the document because it
recorded no complete declared-intent search (§7.4); empty on every other run. `notes` is on the line,
on every status, only when a target carries a note: a list of `{target, note}` (§7.2), with
`report_notes` beside it — the same entries as ready-made lines, one per noted target, which the
worker ends its report with, copied verbatim.

When `--manifest-file` was given, `unpublished_candidates`, `wholly_unpublished_checks` and
`uncorroborated_findings` join the line; they are absent on every other run
([`fleet-audit-collector-manifest.md`](fleet-audit-collector-manifest.md) §3.6).

The last example, `silent_ok: true`, is possible only on a run that passed `--scheduled` (§7.5).
Without the flag, `silent_ok` is false on every line.

`publish_s`, `inspect_s` and `collect_s` are timing data in seconds, and nothing decides on them.
`publish_s` is the time `finish` used to publish. `inspect_s` is the time from `start` to `finish`,
read from the in-flight note that `start` wrote, and is absent when that note gives no start time.
Because the note carries no run identity, a run that outlives the lease (or an operator release) and
finishes after a later `start` replaced the note reads that later `start` time.
`collect_s` is the collector's own time, from the manifest's `started_at` and `finished_at`, and is
absent without a manifest or without both stamps. A dry run carries none of the three.

`--dry-run` renders the issue body and every PR body it _would_ open to stdout with zero git or gh
**side effects**: nothing is cloned, staged, committed, pushed, created, edited, commented, or
closed. It is not "zero subprocesses" and must not be described as such — resolving the repository
can fall back to reading `git config --get remote.origin.url`, and locating the clone to resolve
`remediation.path` against is a filesystem read. Those are the same read-only lookups a real run
performs before it does anything, which is the point: it applies the **same** grouping, promotion,
budget, and coverage-gap degradation as a real run, against the **same** workspace clone, so a dry
run that looks right is evidence the real one will be. A dry run that took a shorter path through
the code — or resolved paths against the current directory instead of the clone — would be worth
very little, because "the manifest is missing" is exactly the answer it exists to give early.

One asymmetry with the real run is deliberate: a dry run **warns** about a `remediation.path` that
is missing or fails containment, and does not rewrite the finding to `manual` the way `finish` does.
Degrading a document it is only previewing would show the reader a body the real run never produces.

Manifest files must already exist under the workspace, but **a missing one is no longer a hard
error**. That finding degrades to `kind: manual`, keeps its evidence and recommendation, says in the
ledger that a fix was named but not written, and the report publishes. Killing a nine-critical
security report because one of the nine manifests was not written is the wrong shape of failure: it
throws away eight findings to punish one.

The refusal below does not contradict that: it publishes nothing _yet_, and the worker that wrote
the document is still there to answer it by writing the file or declining it with a reason, so no
finding is thrown away. Outside a run `start` opened, nothing answers it, and the degrade stands.

On a run `start` opened, `finish` refuses before that degrade can publish when a finding the sweep
would open has no fix written: a promised file that is missing, or a `manual` remediation on a
finding the collector clears for the `major` sweep whose candidate carries a `declaration`. It exits
2 naming each, and keeps refusing until each is written or declined by name with a reason
(`--decline-fix <id> <why>`); a declined fix publishes as `manual` with the reason on its row.
Refusing once was not enough: a worker re-ran `finish` unchanged and the fix reached the ledger as
`manual`, and refused for good it declined the fix with boilerplate. So a fix `finish` can derive
it writes instead: a declared `no-pdb` finding gets the SOP's PodDisruptionBudget from the
collector's `pod_selector`, in a new file beside the declaration; a decline of that budget stands
only when its reason carries the URL of the pull request already carrying it. The SKILL's "Write every `manifest` remediation file" rule is the worker-facing statement.

After these passes, `finish` adds to each `manual` remediation a note that tells the reader where
the fix belongs. The note comes from the collector's candidate for the same finding id. On a
profile run, whose parent builds the document from its children's findings records and runs no
collector, `audit_report.py workspace` clones the GitOps repository and `assemble --workspace`
indexes that checkout with the collector's own functions. It writes `declaration` and
`namespace_directory` on each finding it resolves, before the document's digest, so
`finish --assembled` takes them as a second source; a child's record cannot supply them. It reads
only a checkout under the vcs client's scratch root, where `workspace` clones, and removes that
checkout once the document is written. A route that never calls `assemble` (a collector's merge,
then `precheck` and `finish` on its manifest) has this run's checkout removed when the run ends:
by a `finish` that stored, or by a `precheck` that closed the run as unchanged. It writes no
`release_declaration` or `reconciler`: both
need what the cluster shows, which a record does not carry. Where a collector candidate names the
same finding, the candidate wins. A store-only finish writes no route notes from either source, so
a shadow run shows none; they appear on a run that finishes on a forge. There is one location note
at most: the `declaration` file, or else the `release_declaration` file with
the fact that the next sync or upgrade of the release can revert a patch to the live object, or else
the `namespace_directory` where a new object belongs, with the `resources:` entry that an `overlay`
source needs or the `metadata.namespace` that a `cluster` source needs. A `reconciler` adds a second
note: its next sync or upgrade can revert a change made by hand. A plain `helm install` release
reverts a field that the chart sets only at the next `helm upgrade`, so the notes say "can revert",
not "is reverted".
The paths come from file names in the repository and the reconciler from annotations on the live
object, so a note shows only letters, digits and `_./-` from them. A path with another character
gets no location note. A reconciler that is not exactly one of the phrases the collector writes is
shown as "a controller whose name the audit does not show". A value that the redaction of the
stored document changes, such as a `sk-` inside `task-` with 32 characters after it, is not shown
either, because the stored note would show a value that is not in the repository. So a value cannot
add a link or a mention to the ledger, and the next pass can find and remove each whole note. The
pass also removes a note whose value an older run let the redaction change. A path or a
reconciler longer than 512 characters is not shown either (`ROUTE_PATH_MAX_CHARS`,
`ROUTE_RECONCILER_MAX_CHARS`), so the route notes always leave room for the start of the worker's
note and its ` …(truncated)` mark.
The notes go in a paragraph of their own after the worker's note, and a code fence that the
worker's note leaves open is closed first. A note whose path the worker's note already names as a
whole path is not written, unless the cut below removes that mention. A candidate without these
fields gets no note, because a missing `declaration` is not a claim that no file declares the
object. A route note copied from an earlier ledger is removed before the notes are written again,
also from a fix that gets no route note, from a remediation of every kind (a fix that `finish`
wrote and a worker's `manifest` fix too), and on a run without a manifest. A fix that `finish` wrote, that the worker
declined, or that an open pull request carries gets no route note, because the row already gives
the answer. A pull request carries the fix when its delta block names the finding, or, for a
degraded fix, when it is on the branch that the promised path names. Only an open pull request
counts: when a merged fix still reproduces (`pr-merged-persists`) or a person closed the pull
request (`refused`), the reader must make the change by hand, so the row gets the route notes.
The ledger that a forge with no issue tracker keeps in the report store gets the same notes, with
the same rules. When that run cannot list the pull requests, no fix counts as carried, and each
`manual` fix gets its notes.
The notes give the location; a worker clause that contradicts them stays, and the note beside it is the correction. The worker's note is
cut first when the total is longer than the note cap, measured after redaction and the escape of a
comment opener as the renderer measures it, so the route notes stay in the rendered row, and the cut
is never inside a code block: a note with a fence loses its first code block and all text after
it, and the text before the block is cut. When the route notes still do not fit with the truncation
mark, the location note is left out; the reconciler note always fits, because of the caps above, so
a reconciled object is never published without it. The cut is in the worker's part of the note:
the text that the degrade of an unwritten file adds at the end stays whole, unless the reconciler
note leaves no room for it. The text that the Kustomize degrade writes at the start, with its copy
of the worker's file, is never cut, because that copy is the only published copy of the fix. When
the route notes do not fit with it, the location note is left out first, and then the copy is made
shorter by whole lines, with its fences closed, to make room for the reconciler note. The stored document keeps the note from before the cut in the
remediation's `uncut_note`, and the carry of an unchanged finding puts that note back, so the cut
does not stay on a later run that has room. The dry run can leave out notes the real run adds, because it reads no
pull request and no `--decline-fix`, and so skips every fix the refusal would list.

In the same place, `finish` adds a note to each fix whose finding's own object Config Connector
does not apply, whatever the fix's kind. A merged fix of that kind changes nothing on the cloud resource: on
2026-09-05 one `PubSubTopic` failed with `UpdateFailed` on an IAM role and put fifteen
`ContainerCluster`s into `DependencyNotReady`, and every manifest fix against them would have merged
into a controller that applied nothing.

`finish` reads no cluster. The collectors record, on each cluster entry, the Config Connector objects
whose `Ready` condition is `False`
([`fleet-audit-collector-manifest.md`](fleet-audit-collector-manifest.md) §2, `kcc_unready`). They
leave out the transient reasons `Updating` and `Deleting`, which Config Connector sets while it
still applies the object. `finish` parses the fix's file as the Config Connector index parses a
clone, and matches each object it declares on kind, `metadata.name`, `metadata.namespace` when the
file sets one, and `clusterRef` when the file object and the recorded object both set one. A known
`location` on the recorded object (its `spec.location`) must equal the file's `spec.location` or,
for a cluster or a node pool, the location of the finding's cluster.

Only the finding's own object in the file counts, also when the file declares one Config Connector
object: for `NodePool/<n>`, the `ContainerNodePool` `<n>` on the finding's cluster; for
`Cluster/<n>`, the `ContainerCluster` `<n>`; for `<Kind>/<n>` of a Config Connector kind, the object
of that kind and that name. This last rule applies only to a `kcc-object-wedged` or
`kcc-kubelet-cfs-quota-drift` finding, which is
about a Config Connector object, and only to an object on the finding's cluster, in the fix's file
and outside it. A finding of another kind (a `Deployment`, a `HorizontalPodAutoscaler`)
has no Config Connector object of its own, even when the file declares one of the same name: a
`Deployment` fix in a file that also declares an `IAMServiceAccount` did not change that account, so
a stall of the account gives it no note. A file with no object of the finding gives no in-file
match; the own-object rule below still applies, as for a fix of any other kind, and then the fix gets
the paragraph that names the object's declaration.

A match that is not certain gives no note. Two cases are by name: the same object is not ready on
more than one host cluster and nothing tells them apart (Config Controller puts the objects of each
instance in `config-control`), or the file sets no namespace and more than one object fits. The
other cases are by project. The collector records the project each object manages as `project`: the
object's `cnrm.cloud.google.com/project-id` annotation. Without it, a kind with `spec.projectRef`
takes `projectRef.external` (with no `projects/` prefix), or the `spec.resourceID` (else the name) of
the `Project` object that `projectRef.name` names when the read listed it; otherwise the project is
unknown, and `project_ref` names that object. Any other kind takes the annotation on its namespace,
else the namespace's name. A
known `project` must equal the project the file gives (the object's annotation, else the annotation
of its Namespace when the file declares that Namespace), also with one host, because one management
cluster can hold an object of the same name for each project. When the file gives none, a `Cluster/`
or `NodePool/` finding uses its own project, because it is about the managed cluster; a finding of
another Config Connector kind is on the cluster that runs Config Connector, so its project stays
unknown.

A ready object is not in the list, so with more than one possible host the same name can be ready
on one host and not ready on another. Then the `project` must also be known, for a `Cluster/` or
`NodePool/` finding. A `kcc-object-wedged` or `kcc-kubelet-cfs-quota-drift` finding's object is on
the finding's own cluster, so the number of hosts does not apply to it. In the fix's file, a known `project` that differs from the
file's still blocks the match. Outside it, the files that declare the object in the stall's
namespace, the fix's file included, are the evidence: when each of them gives a known project or
location that differs from the stall's, the match is not certain. A possible host is an
entry that carries `kcc_unready` (also empty) or `kcc_unread`, or, when any entry carries either key,
a cluster entry the collector never read (`unreachable` or `gate-failed`), or a project whose
cluster list failed (a `gate-failed` `project/<id>` entry). An entry
whose `cluster_status` says the cluster is not running is not a host: it cannot run the
controllers. A `Cluster/` or `NodePool/` finding's own object with no recorded project does not
match when the manifest holds a cluster of the same name in another project. The own object must
also be in a namespace the file sets, when it sets one, and in the finding's cluster location when
its location is known, so a `default-pool` of another cluster of the same name does not match.

The note is the last paragraph of the remediation note, starts "**Config Connector is not applying
this file.**", and names each matched object and the controller's reason in code spans. When the
reason is `DependencyNotReady` and the referenced object is not ready on the same host cluster, it
follows the chain and names only the deepest unready object, the root cause, with a count of the
ones between. When the host's read did not list the referenced object's kind (the drift, patch
readiness and stockout collectors read only `ContainerCluster` and `ContainerNodePool`), the note
names that object and says that its state was not read. It names at most two objects in the file and
counts the rest.

A `manifest` fix whose file declares the object gets the paragraph above. Any other fix (`manual`,
`gcloud`, a fix degraded to `manual` because the worker did not write its file, or a `manifest` fix
to another file) gets a paragraph that names the object's declaration. `finish` looks it up in the
Config Connector declaration index the `gcloud` check reads: the clone, or in content mode
`kcc_declarations_via_broker` over the probe's snapshot of the repository, with its own read of the
files that name any Config Connector group (`every_kind`), so every kind is indexed. Both read
`.yaml`, `.yml` and `.json` files. `finish` and `remediate` build this index the same way
(`kcc_paragraph_index`), and only when a finding needs it (`kcc_index_needed`): a
`Cluster/` or `NodePool/` finding whose own object matches a stall, or a `kcc-object-wedged` or
`kcc-kubelet-cfs-quota-drift` finding with a stall of its kind and name on its cluster. When the `gcloud` check also runs, it takes this
index, so the snapshot and each clone are read once. The fix's file is not the declaration, so the
paragraph does not say "this file": when exactly one file declares the object, its first sentence
names that file ("**Config Connector is not applying `<path>`.**", `KCC_STALLED_DECLARED_MARK`, or
"`<path>` in the repository `<repo>`" for a declaration in a context repository).
Otherwise it starts "**Config Connector is not applying the declaration of this object.**" and
says that more than one file declares the object, or only that the audit names no declaration file
for it. It never says that no file declares the object: the index skips a file it cannot parse (a
template, for example), so no search proves an absence. A snapshot that cannot be taken is a
warning in the log. The index keys each declaration by its namespace and its
project (the annotation, else that of a Namespace the same file declares) as well, so two objects of one name in two namespaces, or for two projects, are
two declarations. It keeps each other file that declares the same object, whole, in
`KccDeclaration.also`, and matches each file on its own fields, so two files of one object read as
ambiguous. A `gcloud` fix's note is its command, so
its paragraph goes in `kcc_stalled_paragraph` and renders after the command block. The
strip-and-rewrite pattern covers every form: an exact first sentence (`KCC_STALLED_NOTE_PATTERN`)
followed by " When the audit ran, Config Connector reported " (`KCC_STALLED_CONTINUATION`), which
every paragraph `finish` writes goes on with. A worker sentence that only starts the same way stays.
An earlier release wrote "this file.**" and then "The declaration is `<path>`." for a fix of another
file. A previous ledger can hold that form, and the carry copies it, so the pattern also accepts
that sentence (`KCC_STALLED_OLD_DECLARATION_SENTENCE`) before the continuation.

The fix keeps `kind: manifest`: the change belongs in that file, the stall usually clears before
anyone reads the ledger, and degrading the fix would drop the pull request. The note does not say
that the change is correct, because the reason can reject the change itself (a node pool change
that sets both `spec.autoscaling.maxNodeCount` and `spec.autoscaling.totalMaxNodeCount` fails with
`UpdateFailed`). It says to
correct the declaration if the reason rejects the change, and that otherwise the change takes effect
when Config Connector applies the object again.

The note fits the note cap through `_fit_route_notes`, the route-note pass's fit: only the worker's
own text is cut, never inside a code block, and the text `finish` wrote stays whole (the Kustomize
note's own text, the closing text of `degrade_missing_remediations`, the note of
`degrade_reverted_gcloud_remediations`, `GENERATED_FIX_NOTE`, and the route notes). The paragraph
goes after the route notes, and a step that would push out any route note already on the note (a
location note or the reconciler note) does not fit. The
Kustomize note's copied file can only become shorter by whole lines, as below. When the
whole paragraph does not fit, it names one object, then no object it waits on, then drops its tail;
when even that core does not fit beside the text `finish` wrote and the note carries a Kustomize
copied file, that block is made shorter by whole lines, with its fences closed, to make room for
the core and every route note, as `_fit_route_notes` does for the reconciler note. Only when that does not fit either does the core go
past the cap, and the log warns that the renderer cuts its end. A cut keeps the whole worker note in
`uncut_note`, as the route-note pass does, so the carry puts it back once the stall is gone. The
route-note pass removes a copy of either paragraph from the worker's note before it keeps that note
as `uncut_note`, so no later pass brings back a paragraph from an earlier ledger. The paragraph pass
also removes an earlier copy from every remediation, and the carry removes it too, so a note never
shows a stall that this run's manifest does not. A cluster whose read failed
(`kcc_unread`) records no objects, so no note names an object there, and the log has a warning. The
absence of the note never says that Config Connector applies a file. `remediate` runs the same pass
before its dry-run preview and before it opens a pull request, because `finish` does not revisit a
finding whose pull request is open. With no `--manifest-file`, the pass only removes a paragraph
that the worker copied, and claims no stall.

The same match makes the `pr-merged-persists` row and the comment on the merged pull request state
the stall in place of "the remediation was incomplete, or something outside this repository
reverted it", with the same advice as the note; the comment is posted once and never updated. So
does any finding whose own object is not ready (a `Cluster/` or `NodePool/` finding, or a
`kcc-object-wedged` or `kcc-kubelet-cfs-quota-drift` finding of a Config Connector kind, `<Kind>/<n>`), whatever the fix's kind.

### `remediate --audit <id> --findings-file <path> --finding <id>... [--manifest-file <path>]`

The promotion primitive, callable directly and reused internally by `finish`. For each group: reset
the branch onto `main`, stage only the group's manifest paths (the existing wildcard-pathspec refusal
is retained), commit with a generated Conventional Commit subject, push, and create or edit the PR.

**It promotes what was named and nothing else.** The auto-promotion sweep of §3.1 belongs to
`finish`, where the whole fleet is being reported on anyway, and does not ride along on this
subcommand. Sharing one code path between the two is right; sharing the sweep is not — it would
make `remediate --finding one-id` open up to six pull requests, five of them for findings the
operator never mentioned and cannot tell apart from the one they did, on the command whose entire
purpose is to act on a specific request.

A named `no-pdb` finding the worker left `manual` because the collector found its declaration is
the one non-`manifest` target `remediate` accepts. `finish` writes that PodDisruptionBudget itself,
and given `--manifest-file`, `remediate` writes it the same way, with the same planner and the same
refusals, and opens it. A pull request on the budget's own branch is left to the promotion gate, so
a human close is reported as superseded and `--override-human-close` applies, as for any fix.
Without this, a direct ask could not open the budget on an install whose automatic sweep is off, or
past the sweep's cap.

`remediate` degrades the same way, for the same reason at a smaller scale. A named target whose fix
is not a readable file inside the clone is refused **by name** — logged, and returned in the
`refused` key of its exit JSON so the acknowledgement comment can say so — while the rest of the
batch opens. "Not a readable file inside the clone" covers two different failures and the message
must not collapse them into "not on disk": either nothing was written at that path, or the path does
not resolve inside the repository at all (§9), and only the second is a security event. A
`SECURITY:` line in the log distinguishes them; telling an operator to write a file they already
wrote sends them looking in the wrong place. This matters because
`/remediate all` expands to every manifest-remediation id in the document: refusing the batch would answer a request for
thirty fixes with zero, and leave the operator to work out which one was to blame. Only the case
where _every_ named target is refused is an error, since there is then no partial success to report
and an exit 0 with an empty list would read as "done".

A second degrade pass follows the missing-file pass in `finish`, in `remediate`, and as a warning in
the `finish` dry run. Kustomize renders only the files its kustomization lists, and a remediation
carries one file. Thus a pull request that adds a file to a Kustomize root, but not its entry,
merges, the GitOps controller reports it in sync, and the finding comes back. The pass makes a
`manifest` fix `manual` when all three of these are true. The file is new: it is not at the audited
commit (`HEAD` of the clone, or the broker's base in content mode). A kustomization is in the file's
directory or a parent directory, the top of the repository included, so a kustomization there makes
the whole repository one Kustomize root, as the planner reads it. The nearest such kustomization
does not name the file's path relative to its own directory as a whole token, bare or after `./`.
Any mention counts, so the pass degrades only a file the kustomization cannot render. The note names
the kustomization and the `resources:` line to add, and holds the worker's file as a fenced YAML
block, because in content mode that file exists only in the scratch tree. The block comes before the
worker's own note, and it gets only the room that the note's own text leaves under the renderer's
note clip: it keeps at most a fixed number of lines, ends in a truncation line when it keeps less,
and is left out when no room is left. So the clip cuts the worker's text and never the closing
fence. When git cannot answer, the broker refuses a question (a 4xx status, at the open included),
or the kustomization cannot be read, the fix degrades too, and the note says what could not be
checked: the audit does not publish a pull request it cannot show will render. When the probe saw no
kustomization, the note names none. A broker outage is not a refusal: no answer at all, or a server
error or too-many-requests status, at the open or at a later call. Then the pass raises
`BrokerUnavailable` (the log line says `BROKER UNAVAILABLE`), nothing is published, and the worker
runs the command again, as for an outage at publish. `finish` does not refuse these fixes as
unwritten, because the worker cannot correct them in one file, and `remediate` refuses them by name.
The dry run does not ask git about the audited commit, so it cannot tell a new file from an existing
one, and it reads the kustomization in the working tree. It takes each file as new, ignores a
kustomization that a finding names as its fix, as the real run ignores every kustomization the
worker wrote, warns, and does not change the body.

Neither `finish` nor `remediate` scrubs the working tree, and that is load-bearing rather than
incidental. The agent writes its remediation manifests into the clone _between_ `start` and
`finish`, and they are untracked until a remediation branch stages them — so a `git clean -fd` on
the way into `finish` would delete every fix the audit just produced and then report each one as a
file the model forgot to write. Only `start` may reset, because at `start` there is nothing yet to
lose and anything present is debris from a run that did not finish.

## 7. Rendering

| Artifact              | Contents                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| --------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Ledger issue title    | `[audit] <human name> — <n> findings (<c> critical)`, singular `1 finding`; on a scoped install `<human name> (<scope name>)` (§2). Names from `AUDITS`, still asserted against the cron roster by test.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| Ledger issue body     | Scope, findings table with state column and a link from each id to its detail, then per-finding detail: evidence, impact, its own id, recommendation, remediation (`manifest` links fill the `fileUrl` template from the forge's `capabilities` response at the repository commit when the forge supplies one and the file exists at that commit, and keep the bare path for a newly written file or when `fileUrl` is absent), PR link. Hidden `<!-- audit-findings -->` marker at the end, listing the ids the body rendered, the collector-held ids ([collector design §3.3](fleet-audit-collector-manifest.md)) and the ids under _Not re-checked this run_ (§7.4), then the `<!-- audit-id-scheme -->` stamp, and on a truncated body an `audit-findings-all` block (§7.1). |
| Scope                 | Targets covered (counted by kind: clusters, subnets, projects via `scope_phrase`) with their `n/applicable` checks-run count (suffixed `(m n/a)` where checks were declared inapplicable) and optional per-target `limitations` and `notes` (a Notes column, §7.2), `skipped` with reasons, partial-coverage banner. Both tables cap at 60 rows. See §7.2. A `### Coverage` list follows for the holds the document cannot express — the collector-manifest waiver (a lost memory shows in the clean run's comment) ([collector design §3.3, §4](fleet-audit-collector-manifest.md)).                                                                                                                                                                                            |
| Held by the collector | On a run that passed `--manifest-file`: previous findings the collector still flags and the document did not carry, each with the identity lines a finding has and, for the first `MAX_HELD_DETAIL_ROWS`, its check and the collector's command. A previous finding on a noted object (collector design §3.3) is held here too, with its own sentence and detail line: the collector could not see the result. The held comment marks it _not visible to the collector_. On a findings run over a gap, with or without a manifest: rows under _Not re-checked this run_ (§7.4). Measured after the findings; degrades before it displaces one. See collector design §3.3.                                                                                                        |
| Size budget           | 60,000 characters, against GitHub's hard limit of 65,536. See §7.1.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| Delta comment         | Two lists — new (severity-first) and resolved (by id) — plus a truncation note when the body could not carry everything, and a coverage paragraph for the collector-manifest waiver, the one caller-appended hold a delta comment can carry ([collector design §4](fleet-audit-collector-manifest.md)). Reuses `render_delta_comment`.                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| Clean-close comment   | Date and the targets covered (counted by kind: clusters, subnets, projects), then either "closing as completed" or the coverage gaps that keep the ledger open. Reuses `render_clean_comment`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| Remediation PR title  | `fix(<audit-id>): <finding title>`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| Remediation PR body   | `Part of #<issue>`, the single finding's evidence, impact, **Why this fix** (the recommendation), the risk note, `## Files`, for a `no-pdb` fix a `## Safety checks` section while `KUBEAGENTS_AUTOMERGE` is not `off` (`fix_preflight.py`), and the trailing `<!-- audit-findings -->` delta block plus `<!-- audit-id-scheme -->` stamp. For a group, one section per member.                                                                                                                                                                                                                                                                                                                                                                                                  |
| Stale-close comment   | Date, each finding the pull request was opened for, the `audit:stale-closed` label, and an accurate reopen note. Not the evidence — see §3.3.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |

### 7.1 Size budget

GitHub caps an issue body at **65,536 characters**; issue bodies and PR bodies carry the identical
limit, so nothing about moving from PR to issue relaxes it. The renderer targets **60,000**, leaving
headroom for the trailing marker and for anything a later section appends.

- **Per-finding trims.** Excerpts already trim to 40 lines / 2,000 characters. **Commands now trim
  to 2,000 characters too.** The SOPs mandate pasting the confirm command verbatim into
  `evidence.command`, which makes it the dominant per-finding term, and it was previously unbounded.
  So do the remaining free-text fields — title 300, impact and each `recommendation` sub-field
  1,500, `remediation.note` 2,000, `evidence.corroboration` (at most 5 entries per finding, 300
  characters per text field) — and `cluster`, `namespace` and `object` at 320, which clears
  `Kind/name` at its longest (a namespace is a 63-character DNS label, a resource name a
  253-character DNS subdomain, a GKE cluster name 40) while still capping a hostile value. Every one
  of these matters for the same reason: the selection loop renders the **first** finding whatever it
  costs, so a single oversized field on a single finding overflows the body and publishes nothing at
  all, every morning, for as long as that finding reproduces.
- **Table caps.** The scope and skipped tables cap at 60 rows each, with a trailing "…and N more"
  row. Without the cap a body with _zero findings_ overflows: 1,200 clusters plus 1,200 skipped
  entries renders 148,627 characters of pure scope.
- **Order of measurement.** Header, scope, footer (the complete-list block excepted, see below), and the dropped check-evidence notice (when the run has check evidence) are rendered and measured first; whatever
  remains of the 60,000 is the findings budget. The collector-held section, when there is one, is
  measured after the findings and before the evidence appendix, degrading to identity lines and then
  to a note rather than displacing a finding or the dropped check-evidence notice (collector design §3.3). It also carries the
  _Not re-checked this run_ rows (§7.4). Findings are selected **severity-first**, so
  omission only ever eats the least-severe end: full blocks past the first finding yield to one-line
  rows across every band (critical included) before any finding is omitted, and a fleet with five
  criticals and three hundred minors names every critical — in full while all names fit, or on one
  line when they do not — before any minor is cut. In a
  severity band, selection takes one finding for each target in turn while the band has space: no
  target gets a second row before every target in the band has one. When the band has fewer slots
  than targets, the targets late in the alphabet lose their full rows first (see the next bullet
  for the one-line tier). The body still shows the
  selected findings in display order.
- **A name outranks a full block.** When the full blocks do not all fit, the
  findings left over are each listed on one line — severity, title, location, id, then any fix
  state and its pull request — under
  `### Listed without detail (N)`; a new listed finding carries `<!-- finding-new -->` indented on
  the line beneath its bullet, and a 2.7 finding the shared-account shield made manual keeps the
  shield's note on an indented line under its row. Bands are taken most severe first, with the state
  index charged against the full-row prefix actually shown rather than fifty rows up front. Once all
  full blocks do not fit, every band — critical included — shows only as many full blocks from the
  top down as still leave room to name every remaining finding below on one line. When naming
  everything cannot fit even beside a single full block, the body keeps the first finding in full
  and spends the rest of the budget listing remaining findings down the severity bands, then gives
  the omitted count and per-severity breakdown for the tail. A listed line is a
  bullet, never a `####` heading, so `FINDING_MARKER_RE` (which recovers a finding's detail from its
  heading) does not take it for one. Its id rides the delta marker like a
  full row's, and both `parse_finding_locations` and the chat card (`slack_audit_report.py`) read
  its row with the full blocks, only between
  the renderer's `audit-listed:begin`/`end` comments, which model text cannot spell: the ledger names it,
  so the delta, the collector hold, the clean close, the chat card and the `carried` list `start`
  prints all treat it as on the ledger. A listed finding that gains a full block when others resolve
  is not new, and one that stops reproducing is resolved.
- **Truncation is stated, counts are not.** When findings are omitted the body says so explicitly,
  and the title's counts remain the **true totals**. The reader is never told there are fewer
  findings than there are.
- **The delta marker describes what was rendered.** The hidden marker lists exactly the findings the
  body names, in full or on one line (see the bullet on the one-line tier above), not the full finding set — and, after them, the collector-held ids the body carries
  under their own heading (collector design §3.3) and the ids under _Not re-checked this run_ (§7.4). Otherwise the next run would see a truncated finding
  absent from the previous marker, or present in it and absent from the body, and report a finding
  that is very much still reproducing as _resolved_. The marker is itself a size term and was
  unbounded: 1,250 finding ids render 80,526 characters of marker alone, over the limit before a
  single word of prose. That figure came from an earlier reading of the obtainability SOP's
  roll-up rule; that SOP now caps a check at 25 findings per cluster
  ([obtainability_audit_sop.md:78](../../agents/platform/governance/obtainability_audit_sop.md)),
  so no single documented rule licenses a run that large today. Bounding the marker is still right:
  the cap is per check per cluster, six streams run against a fleet of unknown size, and a size
  term that grows with the fleet and is invisible in the rendered body is the worst kind to leave
  unbounded.
- **The two halves of the delta are measured against different sets**, because "appeared" and "was
  fixed" are different claims and truncation breaks them apart. `new` is _named minus previous_:
  the previous marker records what the last body named, so comparing it to anything wider
  announces every budget-dropped finding as new, every morning, forever; and a finding the last run
  filed (its stored document) is left out of `new` too, whatever the last body showed. `resolved` is _previous
  minus **every** current finding, rendered or not_: a finding cut for space still reproduces, and
  calling it resolved puts a fix that never happened in writing, on the one finding nobody can see
  to contradict it. One yardstick for both halves is wrong in one direction or the other whichever
  one is chosen.
- **A truncated body also lists every finding id.** The delta marker's rendered-only list leaves no
  machine-readable record that a cut finding was filed at all, so a grader or a script reading the
  ledger for a finding that sorted last cannot tell "cut for space" from "never found". A body that
  omitted findings therefore carries a second hidden block, `<!-- audit-findings-all: [...] -->`,
  with every current id, the collector-held ids and the ids under _Not re-checked this run_ (§7.4).
  Nothing joins against it: the delta keeps
  reading the marker, for the reason the bullets above give, and, when the report store holds the last run's
  document, `new` also leaves out any finding the last
  run filed (its stored document), so an omitted finding that gains room is not announced as new. Findings are selected once without the
  block and, only if that cut something, again with it charged, so it never truncates a body that
  would have fit; on a body already truncated it costs the findings its length, which grows with the id count up to the cap and is paid in full blocks turned into one-line names, and names turned into the omitted count. That is the price of the record. Above `ALL_FINDINGS_BLOCK_CAP` (12,000
  characters) it is left out rather than truncated, since a partial complete list would be the same
  ambiguity with a different name.
- **A finding new since the last run is marked where the run knows it.** A `<!-- finding-new -->`
  line under a finding's heading — or indented beneath its one-line row in `### Listed without detail`
  — says the last run did not file it although it ran the finding's
  check on its cluster, so the Slack card can tag it. It is worked out before rendering, against
  everything the last run filed in its stored report rather than the hidden block alone: a finding
  the last body cut for space, or a posture it withheld, is not new, and nor is one whose check that
  run did not run on its cluster (skipped, timed out, or inapplicable). A finding whose check no
  `checks_run` entry names is therefore never marked. That makes it narrower than the delta's `new`. A run that cannot say what the last one filed writes none: a first run, a lost
  or seeded report store, and a previous marker under another identity scheme, where every id would
  look new. An absent marker never means "not new".
- **The delta comment is capped and ordered by severity.** Both of its lists cap at 50 rows, and the
  `new` list is sorted severity-first before the cap applies — an alphabetical cut decides what a
  reader sees by the first letter of a finding id, which is how a critical ends up under "…and 40
  more". The overflow line says the remainder is lower severity, so the reader knows the cut was not
  arbitrary. The same 50-row cap governs the **findings state index** at the top of the body — the
  one-row-per-finding table of id, severity, cluster, and state. There is no delta table in the
  body; the index needs no separate ordering rule because the body is already severity-first.
- The clean-close comment is measured against the same budget, for the same reason: a clean run on a
  fleet with 900 skipped clusters must still be postable.
- **The _Declared intent_ table** (the `declared` list, #1341) is measured with the fixed sections,
  before the findings claim what is left, and capped at 50 rows with a trailing "…and N more" row:
  a declaration that silently fell off the body would leave the posture unexplained, and a
  row-capped table bounds what the findings can lose to it. Its `repo:path` pointer is clipped at
  the 320-character identifier ceiling rather than the 120-character cell one, because it is
  followed rather than read.
- **The _Open GKE recommendations not covered by this audit_ table** (`uncovered_recommendations`,
  #5190) is likewise measured with the fixed sections before findings claim the remaining budget,
  capped at 25 rows with a trailing overflow note. Rows carry no finding identity and are excluded
  from delta tracking and `/remediate`.

### 7.2 Scope, skipped, and limitations

`scope.clusters[]` gains an optional `limitations` string. It exists because "I read this cluster
successfully, but some checks did not run or do not apply" had nowhere to live and collided with
`scope.skipped` — and that collision produced **false all-clears**. One SOP line tells the agent to
put an Autopilot cluster in `scope.skipped` because a node-level check cannot apply there; another
tells it not to flag anything on a skipped cluster. Together they suppress every real finding on a
cluster the agent was explicitly told to audit.

The SOPs now state one question, and the schema has one answer for each branch of it:

> A cluster appears in exactly one scope list. Could you read it? Yes → `scope.clusters`; if some
> checks did not run there, name them in that cluster's `limitations`. No → `scope.skipped`. Nothing
> goes in both, and nothing in `scope.skipped` may appear in a finding.

The validator enforces both halves: the two lists must be disjoint, and a finding whose `cluster`
names a skipped entry is rejected. The rendered scope table carries a `limitations` column only when
at least one cluster has one, so the common case stays two columns wide.

`scope.clusters[]` also takes an optional `notes` string: what a check read on that target but could
not see, such as a GCE serial console that rotated past the last startup-script run. It is not a
coverage gap. The scope table carries a Notes column only when at least one target has a note, and
clips each cell as it clips `limitations`. The clean comment and the held comment list each note in
full, and the body carries its own capped "Read but not visible" list of the full notes, because
the clipped cell ends before a rotated-serial note reaches its instance names. The JSON line of
`finish` carries them under `notes`, and as ready-made report lines under `report_notes`
([collector design](fleet-audit-collector-manifest.md)).

`limitations` closed the false all-clear that came from mis-filing a cluster. It did not close the
one that comes from not checking it, because it is optional and an audit that ran nothing has no
particular reason to volunteer that it ran nothing. A document naming three clusters, carrying no
`limitations`, and reporting `findings: []` validated, published as `CLEAN`, and closed the ledger —
and it was byte-for-byte indistinguishable from a complete run over a healthy fleet. It happened:
four of five streams finished in about fourteen seconds each having issued no inspection command at
all, because the SOP's checks sit past the point a partial read of the file stops.

So `scope.clusters[]` also gains a **mandatory** `checks_run`: one entry per check that actually ran
against that cluster, as `{check, command}` — the backticked slug from the SOP heading that defines
the check, and the literal invocation that ran it. `AUDITS` carries the roster per stream as an
`AuditSpec`, which makes four things enforceable that were not: an unknown or duplicated slug is
rejected; an absent field is rejected outright; an entry whose `command` is missing, is a call back
into this harness, or names none of `kubectl`/`gcloud`/`bq`/`helm`/`curl` (or the upgrade audit's
readiness reporter, `fleet_upgrade_report.py`) is rejected; and
an empty list is rejected unless that cluster's `limitations` says why nothing ran, or, on a stream
in `COLLECTOR_AUDITS` whose manifest names the target as collected, every check the target answers
for is declared inapplicable with a reason, which accounts for all of them and adds no gap. The `limitations` case
is a concession, not an oversight — a drift cohort below the comparability floor legitimately
compares nothing on a cluster it read perfectly well, and a hard non-empty rule would force the agent
to invent a slug to get published. An explained zero is still a coverage gap, so it stays partial and
the ledger stays open; only the false all-clear is foreclosed.

The same command may back several checks. The consistency audit reads nine facets out of one
`describe`, and rejecting the repeat would force it to invent nine distinct invocations — precisely
the fabrication the field exists to discourage.

The roster lives in code and the checks live in prose, so the two will drift. A test re-derives each
roster from its SOP's `####` headings and fails on any difference: a check added to an SOP but not to
`AUDITS` is a check no run is ever obliged to perform, which is the same silent hole one level up.

Unlike `limitations`, the `Checks` column renders on **every** run as `n/total`, suffixed `⚠` where
it falls short. A column that appears only when something went wrong is a column nobody learns to
read on the days it matters.

#### "Did not run" and "cannot run" are different claims

`checks_run` collapsed them, and the collapse had a cost that only shows on a real fleet. Four of
this stream's ten upgrade checks read a node pool, and an Autopilot cluster was taken to have none
to read. The
SOP's answer was a `limitations` note — which is a coverage gap, so those clusters rendered `6/10 ⚠`
on every run, forever. `partial` was therefore `true` on every run, forever, and everything keyed to
`partial` followed: `resolved` pinned at `0`, the ledger unable to close, no stale remediation PR
ever retired. On the fleet this was found on, two of three clusters are Autopilot. The audit was
permanently unable to report good news about the majority of the fleet it audits, and the flag that
was supposed to mean "I could not look here" had come to mean "there is nothing here to look at" —
which is the opposite claim, published in the same column. (The Autopilot premise was later found
false — `clusters list` returns Autopilot node pools with every field those checks read, and the
stream now runs all ten there — but the failure holds for any shape that genuinely rules a check
out, such as the workload shapes Autopilot admission rejects in the compliance stream.)

So `scope.clusters[]` gains an optional `checks_not_applicable`: a list of `{check, reason}` using
the same slugs as `checks_run`. Those checks leave the denominator rather than counting as missing,
so `6/10 ⚠` became `6/6 (4 n/a)`. `coverage_gaps` computes `applicable = roster - not_applicable`
and reports a shortfall against that, which is what lets a fully-covered fleet close its ledger when
its shape rules checks out.

The `reason` is required and must be at least sixteen characters. That is a deliberately crude
proxy: it cannot tell a real reason from a padded one, but it does stop `"N/A"`, `"n/a"`, and
`"autopilot"`, which is the whole distance between a field that documents a decision and a field
that launders one. The validator also rejects a slug that appears in both lists, since a check
either ran or could not, and an unknown or duplicated slug — the same rules `checks_run` gets, and
with the same discipline about not naming the roster in the message.

The new field is a second way to inflate coverage, and the design treats it the way it treats the
first: not by verifying it, which is impossible from a subprocess, but by publishing it. Every
exclusion and its reason render in the ledger under _Not applicable_, alongside the commands table,
where a reviewer who knows the cluster can contest one. Padding `checks_not_applicable` is the same
lie as padding `checks_run`, told by shrinking the denominator instead of inflating the numerator,
and it is exposed the same way.

#### The guard's first failure, and what it cost

`checks_run` shipped as a bare list of slugs, and the validator was helpful about rejecting one:
`Known checks: {the roster}`. That message inverted the guard. A run that inspected nothing could
submit guesses, read the real slugs off the `exit 2`, and resubmit the same empty document with the
right words in it — and on 2026-08-03 four of the five streams did exactly that. One of them never
re-read its SOP between the two attempts, which is how we know where the slugs came from. The
harness had turned itself into an answer key for the one claim it could not verify.

Four changes close it, and none of them pretend to verify anything:

- **No rejection names a slug.** Every `checks_run` message now points at the SOP that defines the
  roster, by its full path built from `AuditSpec.sop` (the same string a test pins against an
  independent map), instead of listing it. A test asserts that no rejection on any path contains any roster slug.
- **`start` hands the roster over.** The roster is in the SOP and the SOP is required reading, but
  "it will read far enough" is not a mechanism: Hermes's `read_file` defaults to 500 lines and every
  audit SOP fits inside that, and the run still asked for 100 lines of each, on files whose checks
  start past line 60. Printing `checks` and `sop` at `start` is free and removes the failure mode.
  Safe there in a way it is never safe in a rejection: `start` is the instruction, issued before any
  work; a rejection is a hint, issued after a failed attempt.
- **Each claim carries its command.** Typing ten slugs is free — the roster is a fixed, guessable
  list. Ten distinct plausible per-cluster invocations are not, and they have to be redone per
  cluster.
- **The commands are published.** The ledger's last section, _How this run checked the fleet_, is a
  collapsed table of every entry, one row per check and command with every cluster that ran it
  named in the row, rendered against whatever body budget the findings left and
  dropped whole rather than half if it does not fit — with a notice pointing at the run's stored
  report, which keeps every entry (the notice's length is reserved before finding selection so a
  dropped table always carries it).

One residual risk is worth naming because the design cannot remove it: the harness runs as a
subprocess of the agent, so it never observes the commands the agent issued — only the document
handed to it. An inflated `checks_run` still converts a partial audit into a false all-clear. What
changed is the cost and the aftermath: fabrication is no longer a ten-word line, and every
fabrication is published verbatim where the next run, or a reader, can re-run it. The mitigation is
the record, not the validator. Every SOP says so at the point of writing the field.

#### A clean run with nothing to publish

There was one more silence. With zero findings and no open ledger, `finish` logged "nothing to do"
and exited: no issue, no comment, no artefact. A stream could report a clean fleet every morning for
weeks while never having looked at it, and leave nothing behind to notice. That is why the incident
surfaced through issue #27 alone — it was the one stream with a ledger open from the day before.

So zero findings **plus a coverage gap** now opens a ledger of its own, titled
`coverage incomplete (n gaps, 0 findings)` rather than the all-clear phrasing, carrying the gap list
and the evidence table. Zero findings with complete coverage and no ledger still does nothing, which
is correct: there is genuinely nothing to say.

### 7.3 Untrusted text in a rendered body

Every string the renderer interpolates arrives from a model-authored document describing a cluster
nobody controls, so all of it is untrusted input to a Markdown renderer that will happily obey it.

- **Fences are computed, never literal.** A block's delimiter is a run of backticks one longer than
  the longest run inside its own content, so an excerpt containing ` ``` ` cannot break out of the
  block that is quoting it. The helper returns the **whole** block — opener, body, closer — because
  the earlier version returned a bare delimiter and two callers emitted a stray ` ``` ` into a
  comment while dropping the command they meant to show.
- **Fence detection follows CommonMark, including the indentation bound.** `strip_fenced_blocks`
  exists so a `/remediate` quoted inside evidence never fires, and quoting the command to discuss it
  is the single most likely thing anyone writes in one of these issues. A non-greedy ` ```…``` `
  regex pairs the first fence with the second and leaves the third dangling, so text every renderer
  puts _inside_ a block survives stripping. The rule is: open on a run of three or more backticks or
  tildes indented at most three spaces, close on a run of the same character at least as long,
  likewise indented at most three, nothing else on the line, unterminated fences run to the end.
  Dropping the indentation bound — stripping each line before comparing — makes four-space
  ` ``` `, which CommonMark and GitHub both render as literal text, read as a closer.
- **Block quotes and lazy continuations are stripped.** `strip_block_quotes` drops blockquote
  lines starting with `>` (indented 0-3 spaces) and consumes subsequent lazy continuation lines
  that CommonMark (§5.1) includes in the block quote until a paragraph break (such as an empty quote line,
  blank line, code fence, heading, or thematic break) is encountered, preserving lazy continuations
  for both quoted paragraphs and list items inside the quote to prevent quoted `/remediate` suggestions from firing.
- **Table cells escape `|` and flatten newlines**; identifiers additionally replace a backtick,
  because one backtick closes the inline code span they sit in and the rest of the value renders as
  live Markdown.
- **Redaction runs before every clip**, not after, so a secret cannot survive by being past the
  truncation point (§9).

### 7.4 Partial coverage

`coverage_gaps(data)` folds the four representations of "did not look" — every `scope.skipped`
entry, every cluster `limitations` note, every cluster whose `checks_run` falls short of the
checks that _apply_ to it, and, on a stream with a declared-intent step, posture checks that ran
with no complete search record — into one list of human-readable strings, and a run with a
non-empty list is **partial**. A cluster contributes at most one line however many of the first
three apply to it, so a partly-checked cluster that also carries a limitation reads as one sentence
with two reasons rather than as two separate gaps. The denominator is the stream's roster minus that
cluster's `checks_not_applicable`, which is what keeps a check the cluster's shape forbids from
reading as a check nobody ran. `finish` appends the gaps no document field expresses: a waived
collector manifest, and on a clean run whose report store holds no trusted record of the open ledger, one
of two lost-memory gaps — the collector still flags something the document does not carry, or
nothing shows whether the findings the ledger carries were fixed
([collector design §3.3, §4](fleet-audit-collector-manifest.md),
[report store design §4](fleet-audit-report-store.md)). They count toward `partial` like the rest.
The waiver renders in the Scope section's own list. A lost-memory gap arises only on a clean run,
which comments rather than rewriting the body, so it appears in that comment, the JSON line and the
stored report.

The fourth is fleet-wide and comes from `withhold_unsearched_postures`, which `finish` runs once,
after the document loads and `start`'s search record and declarations have been folded into it
(the `start` section above), and before the dry-run split. When any cluster's `checks_run` names a
declarable check and the document's `declared_intent_searched` — the worker's list with the run
record's `searched` unioned in — does not cover every repository in `start`'s run record, or
`start` left none, it takes every finding whose check is declarable out
of `findings`, the dangling-target `hpa-cannot-scale` fault included (the validator cannot tell it
from the `min == max` posture), and files them on the document under `postures_withheld`. Every
caller of `coverage_gaps` then derives the same sentence — each withheld entry, the repositories not
searched, and the `hpa-cannot-scale` caveat — and the withheld ids enter no delta block and no
remediation pull request; the faults and the `declared[]` entries publish unchanged. A `/remediate`
standing on the ledger that names a withheld posture is neither refused nor acted on: it is
answered once with a reply carrying an `audit-deferred` marker, which nothing reads as "answered",
so the same comment is honoured by the first run that records the search — on the findings branch
and on the clean branch alike, where the "no longer reproduces" answer would be false. Routing it
through `coverage_gaps` rather than through a fifth gate is the same economy as the roster
shortfall below: everything keyed on `partial` follows. The ledger renders the withheld postures
under _Declared intent not searched_ below the Scope table, and the clean comment lists them, so a
clean run that is clean only because the harness took the postures out says so (#1477).

Routing the roster shortfall through `coverage_gaps` rather than gating it separately is the whole
economy of the change. Everything below already keys off `partial`, so an incomplete run inherits
the full set of withheld conclusions — no resolved claims, no stale-closes but the shield's, no ledger closure, not
`[SILENT]` — without a second mechanism to keep in step with the first.

The reason this needs a name is that the whole ledger rests on one inference: _a finding that was in
yesterday's document and is not in today's has been fixed._ That inference is sound only over a
fleet the audit actually read. Absence of evidence from a cluster nobody could reach is not evidence
of absence, and acting on it does real damage — it announces fixes that did not happen, and it
closes the pull request that was going to make them happen.

So over a partial run the harness withholds exactly the conclusions that depend on complete
coverage, and nothing else:

- `resolved` is reported as `0` and no resolved-delta is posted. Findings that genuinely were fixed
  are simply reported the next time the fleet is fully readable.
- No remediation PR is stale-closed, the shield's close of §3.3 aside. Every other open fix survives to the next complete run.
- Zero findings does not close the ledger. `status` is still `CLEAN` — the audit found nothing, and
  saying otherwise would be its own lie — but the issue stays open and gains a comment naming the
  gaps, so the stream self-heals the day the unreadable clusters come back. When the stored previous
  run was also clean and had the same gaps, the comment is not posted again. It is still posted when
  the run closed a remediation PR, or when the stored run was not `CLEAN`. On a ledger that a gap
  opened (its title is the `coverage incomplete` title and its id block is empty), the run also
  rewrites the title and body from this run's document, so the gap count and the Scope table are
  current. A ledger that a findings run wrote keeps its body: a rewrite from zero findings would
  remove findings the run cannot vouch for. The store records the body that the edit really wrote,
  and the previous body when the edit failed.
- A run with a new or changed gap is never `[SILENT]`: `finish` returns `silent_ok: false` (§7.5).
  "I found nothing" and "I could not look" must not arrive in chat as the same silence. A gap is new
  or changed when no trusted stored record exists, when the record does not list its gaps, or when
  the set of gaps differs from the record's gaps (for a scheduled run, the gaps of the last
  scheduled run, as below). A gap that did not change does not make
  the run speak again, unless a finding id that the stored run listed is not in this run's published
  set (its findings, the postures it withheld, the collector-held ids, and the ids under
  _Not re-checked this run_). A gap holds `resolved` at 0, so
  that finding would leave the ledger with nothing said. The run then speaks, and the JSON line lists
  those ids under `unreported_under_gap`. Each id is reported once: the stored record keeps, under
  `reported_under_gap`, the ids that a run already reported and that are still not published, and
  the next run does not report them again. A run with full coverage clears the list: it did not find
  those ids, so it resolved them. A record without that key subtracts nothing, so a run
  that held the ledger open without reporting an id (an unreadable conversation, an unaccounted
  finding) does not hide one. Over a scheme bump the list is withheld, as `resolved` is. A
  scheduled run (`--scheduled`, §7.5) compares its gaps with the last stored _scheduled_ run, not
  with the last stored run: a gap first seen on an on-demand run reached the person who asked, but
  not the channel, so the next scheduled run with the same gaps still reports it. For this, each
  stored record says whether its run was scheduled (`scheduled`) and carries the gaps of the last
  scheduled run (`scheduled_coverage_gaps`): a scheduled run writes its own gaps there, and an
  on-demand run copies the value from the record before it. A record written before `finish` knew
  the run kind has neither key, and its `coverage_gaps` are read as a scheduled run's, which was
  the rule when it was written. The partial all-clear comment goes on the issue, which every run
  writes to, so for the comment every run compares with the last stored run of either kind: the
  scheduled run after an on-demand run with the same gaps speaks, but it does not comment again.
  The first-install audits count as scheduled runs: the `oobe` job marks each one due, the run
  takes the cron prompt, and it stores its record like any other. The comparison uses each gap's sentence as written. The sentence comes from the run's
  findings document: the reason the worker writes for a cluster it could not read
  (`scope.skipped`) or read only in part (`limitations`), plus the checks that did not run, which
  `finish` adds. Some reasons carry an error message, for example the first line of a failed
  `get-credentials`, so a message that varies from run to run reads as a changed gap and is
  reported again. No stream guarantees a stable gap sentence.

The rule first said that a partial run is never silent, with no exception. That rule made a gap
that does not go away speak on every scheduled run. Measured over one installation's streams, the
drift stream spoke on 14 runs of 14 with 0 new and 0 resolved findings, because one cluster had no
`environment` label, and `gcp-networking-fabric-audit` spoke on 6 runs of 6 for the same kind of
reason. A channel that hears the same gap every morning learns to ignore the stream. Replayed over
the same runs, the rule above made the drift stream speak once and the networking stream once. The
gap is still said on the run that gets it and on every run that changes it, and it stays in the
ledger, in `coverage_gaps` on the JSON line and the stored record, and in the run log. A scheduled
run's report also has a destination (the cron report relay, §7.5), so a verdict that is loud
every day has a cost.

What a gap does **not** do is suppress the report. Findings from the clusters that _were_ read are
published normally, and new fixes are still proposed for them. A partial audit is a partial audit,
not a failed one.

A findings run over a gap writes the body again from its own document, so a previous finding on a
target that this run did not check would go off the ledger and out of the hidden marker. The next
complete run would then call it new if it is still there, and would never call it resolved if
somebody fixed it during the gap. So `finish` keeps each such finding as a held row under _Not
re-checked this run_, in the held span below the collector-held rows, with the reason on the row
(`unread_held_entries`). It does this only when a ledger is open and the report store holds a
trusted record of it, because the candidates and their places come from that record; with no
trusted record the delta is withheld anyway ([report store design §4](fleet-audit-report-store.md#4-finishs-own-memory)). A target was not checked when it is in `scope.skipped`; when the finding's
check is on its roster and in neither `checks_run` nor `checks_not_applicable` on it, which includes
a check the collector lists in `checks_unevaluated`; when the check is a derived one and a roster
check that applies there did not run; when no entry names it and its project target is in
`scope.skipped`; or when the run listed no target of its kind. The candidates are the ids in the
previous marker and the findings of the stored document that the previous body renders, which adds
the findings the body budget cut. A finding that the document lists under `resolved_because` is not a
candidate, because the run says it is gone. The place of each finding comes from its row on the previous
body (a full block, or a one-line row under _Listed without detail_), from that stored document, or
from `not_rechecked` on the stored record: the title and place
of each finding the previous run kept this way. The note and id-only tiers of the held span ([collector design §3.3](fleet-audit-collector-manifest.md#33-resolution--still_flagged_ids-collector_held_entries))
write no row, so without that key the next gap run could not place the id and the finding would
come back as new on the next complete run. The one-line rows of a body that overflows (§7.1) fill
most of the room that the findings leave, so the held span often falls to one of these two tiers.
Every tier writes the ids of these findings in a second renderer-owned list inside the held span,
`<!-- audit-not-rechecked-ids: [...] -->`. No run reads that list back. It lets a reader of the
body tell these ids from findings that the body cut for space. An id with no known place is not kept, and the run log
names it, because a row held by id alone would never get a place back and would stay for as long as
any gap stands. On the findings run the rows share `MAX_HELD_IDS` with the collector-held rows, and the body says how
many it did not show, in every tier except the id-only one. An id past the cap leaves the body and the marker, but
the run still did not check its target: its pull request stays open in the stale-close pass, a `/remediate` on it is
deferred, and the run log names it. A kept id stays in the marker, so the next complete run
joins against it, and it is not in `resolved` and not stale for the stale-close pass. It is not in
the held-id list that a run without a manifest carries (collector design §3.3), so the row goes away
on the first run that checks its target. A finding on a target that the run read and checked is not
kept: the document reports it, or it is gone. A target with a `limitations` note that ran the check
counts as checked, because the note does not say which findings it could not see. The rule that any
gap keeps `resolved` at `0` does not change. A finding kept this way counts as published, so it is
not listed under `unreported_under_gap`.

On the run that rewrites the body, a `/remediate` on an id under _Not re-checked this run_ is
deferred until a run checks its target, as on the clean run below; this covers the ids inside the
cap, and an id past the cap is answered as not in the current report, because the ledger stops
tracking it.

The clean run over a gap renders no rows, because it comments and leaves the body as it was, and it
keeps the stored `not_rechecked` places. It still uses the ids, all of them with no cap, because the
body it keeps carries each one: a `/remediate` on one is deferred,
not answered as "no longer reproduces", and the shield's close counts them as current, so it does not
retire a pull request whose other finding was not re-checked. A run on an install with no forge
keeps the same findings in the `current_ids` of its stored record, with their places, when the store
holds a trusted record of the previous such run.
A run that keeps its ledger in the report store (`STORE_LEDGER`, [version-control design §8](version-control-support.md#the-ledger-without-issues))
does all of this on the body it stores, when the store holds a trusted stored ledger. There is no
ledger thread on that path, so no `/remediate` comment is read or deferred.

`partial` is `true` if and only if `coverage_gaps` is non-empty, on both `finish` branches. The
tempting generalisation — also raising it when the body budget (§7.1) dropped findings from the
description — was implemented and then removed, because the two are not the same kind of incomplete
and the flag has one job. A coverage gap means the audit did not look, which is precisely why it
suppresses the resolved count. Truncation means it looked, found everything, counted it all in the
title, and could not print the tail; resolution accounting is untouched, because the delta block
already carries only the ids the body rendered (§2). Folding them together produced
`partial: true` with an empty `coverage_gaps` — a flag six SOPs instruct the agent to explain to a
human, with nothing to explain it with. Truncation is surfaced where it belongs: a line in the body
naming the count it dropped, and a `WARNING` in the run log.

### 7.5 `silent_ok`, and who is listening

The silence rule was correct and the agent still got it wrong, which is the interesting part. Stated
in full it is a four-clause conjunction over four fields on two `finish` branches, and the SOPs
stated it four different ways because each one had a different set of cases worth spelling out. On
2026-08-03 a dispatched `security-patch-orchestrator` run rewrote its ledger over a fleet where two
of three clusters were `6/10 ⚠`, concluded `[SILENT]`, and suppressed its own delivery. The operator
who had asked for it got a card that said "successfully updated the existing ledger issue" and no
URL. An earlier run of the same job, the same morning, had got the same rule right. A rule an agent
applies correctly most of the time is a rule the harness should be applying.

So `finish` computes it and returns `silent_ok` on both branches. It is `true` only when the run
moved nothing an operator needs to hear about — nothing new, nothing resolved, nothing retired
unread (§2), no new or changed coverage gap, no change in the set of noted objects and set-aside keys (a scheduled
run whose set differs from the last scheduled run's carries `noted_changed: true` and speaks; an
unchanged noted object does not wake the channel), no
held close, no remediation PR opened or closed, and, on a run that passed `--manifest-file`, no
collector candidate the document dropped ([collector design §3.5](fleet-audit-collector-manifest.md))
— and it is computed from the numbers `finish` is
about to _report_,
not the ones it privately knows. A partial run reports `resolved: 0`; a report store with no record of
the open ledger makes the delta unknowable and reports `new: 0`. On a scheduled run, one more
term applies: the published ids are the ids the last scheduled run published (below).
`silent_ok` follows what was published, so the flag
and the report can never disagree. The PR counters are in the conjunction because opening a fix is
news even on a run that found nothing new: the ids were already in the ledger, so `new` is zero,
while a pull request now exists that did not before.

`silent_ok` is the **scheduled** verdict. It answers "would a channel want this?", and only a run
that passes `--scheduled` can get `true`. **An on-demand run is never silent:** a run a person asked
for — a kanban card naming the stream, or a request straight from chat — does not pass the flag, so
its `silent_ok` is always false, and it reports its outcome and its ledger URL. Every SOP's close
section says so. The one limit: an on-demand run that goes through `hermes cron run` (below) uses
the cron prompt, so it counts as a scheduled run and can be silent.

The flag comes from the cron prompt and from nowhere else. Every fleet-audit job in
`agents/platform/cron/jobs.json` tells the worker to pass `--scheduled` to `finish`, and, on a
stream whose SOP runs `precheck` after its collector, to `precheck` too; a run `precheck` closes
from the stored document is decided by this rule unchanged, since the close is `finish --scheduled`
([`fleet-audit-collector-manifest.md`](fleet-audit-collector-manifest.md) §3.7). The SOPs do
not, because a scheduled run and an on-demand run read the same SOP, and an SOP that passed the
flag would make every on-demand run of its stream able to go silent. A scheduled worker that
forgets the flag reports a run that could have been silent. That is noise in the channel, and it
costs less than an answer that a person never gets.

Why the harness and not the SOP: the SOP rule alone does not hold. A worker that reads
`silent_ok: true` on an on-demand rerun that moved nothing can follow the flag over the SOP and
answer `[SILENT]`, and then the person who asked gets no answer and no ledger URL. A rule that the
agent applies correctly most of the time is a rule the harness should apply. The harness cannot
know that a person is waiting, but the cron prompt knows that no person is. So the default is
vocal, and the scheduled run is the one that says what it is: an on-demand path that forgets a
flag then reports, and does not go silent.

The channel hears only scheduled runs, so a scheduled run measures "did anything move" against
the last _scheduled_ run, not against the last run. Each stored record carries the ids that the
last scheduled run published (`scheduled_published_ids`: with a ledger, its findings, the postures
it withheld, the held ids and the ids under _Not re-checked this run_, or for a clean run that left
the body untouched, the ids that body still lists; with the ledger in the report store, the same ids
as with a ledger, and no value when it held a ledger it could not read; with no forge, its findings,
the held ids and the not-re-checked ids, which are the ids it stores as `current_ids`), its gaps (`scheduled_coverage_gaps`, §7.4), and the ids of its
noted objects and its set-aside keys (`scheduled_noted_ids`). A scheduled run writes its own
values there, and an on-demand run copies them from the record before it. A scheduled run whose
published ids differ from `scheduled_published_ids` is not silent, also when its delta against
the last run is zero: a finding that an on-demand run saw first, new or resolved, still reaches
the channel. An id that a scheduled run already reported under a gap (`scheduled_reported_under_gap`)
is not a difference. Its `new` and `resolved` then can be 0, so the JSON line also carries
`since_last_scheduled`, the ids new and resolved since the last scheduled run, and the text chat
report says them on a line of its own ("Changed since the last scheduled run: 1 resolved (…)."), with
no count of zero. A card built from the ledger issue (`KAGE_SLACK_UX` on; Slack, and Google Chat) replaces the text and
does not show this line. The card of a run with no ledger issue is built from its summary, which puts
the line under the finding rows, so that card shows it. When no record shows
the ids, or the record was written under another finding id scheme, the value is `null` and the
line says that the change is not known. The key is absent when the last stored run was a scheduled
run on the open ledger, because `new` and `resolved` then say the change. An id that left under a
gap, on this run or an earlier one (`reported_under_gap`), is not counted as resolved, and when
every id that moved left under a gap the key is absent: "0 new, 0 resolved" is not why the run
speaks. An id that an on-demand run resolved with full coverage is counted as resolved, also on a
scheduled run with a gap. A run with full coverage clears `reported_under_gap`, with a ledger, with
the ledger in the report store, and with no forge, so an id that it resolved is not counted as one that left under a gap.
`new` and `resolved` keep their meaning: they count against the last stored run. In the same way, a scheduled run subtracts from `unreported_under_gap` only the ids
that a scheduled run reported (`scheduled_reported_under_gap`). An id that the last scheduled run
published and that an on-demand run dropped since then is in `unreported_under_gap` only when it
left under a gap (the on-demand run then put it in `reported_under_gap`). An id that an on-demand
run resolved with full coverage is not.

When no record shows the ids of the last scheduled run, the scheduled run speaks. This is the case
for a record written before `finish` stored the key, for a record that an on-demand run wrote
with no value to copy, and for the record that `finish` seeds from the ledger's hidden block when
the store holds none ([report store](fleet-audit-report-store.md) §4). The delta against the last run cannot replace the baseline, because the last
run can be the on-demand run that saw the change first. So every stream speaks once after the
upgrade that adds the key, or after the report store is rebuilt from the ledger. A store that holds no run of the stream is not "unknown": no scheduled
run published anything, so the baseline is empty.

The stored memory belongs to the open ledger. With no open ledger, a scheduled run reads the
baseline from the newest record that the stream stored for the repository, which is the record of
the ledger that a run closed. A marked envelope from a run that could not reach the repository is
not read, because that run published nothing there ([report store](fleet-audit-report-store.md)
§2). When the store holds only marked envelopes, no baseline is known and the run speaks. So a
scheduled run after an on-demand run that closed the ledger
speaks once, and the channel hears that the stream is clean. When a person closed the ledger, the
newest record is the record of its last run, and it still lists that run's ids. A scheduled run
with a gap does not call those ids resolved, because no run checked them. It lists them under
`unreported_under_gap`.

The Platform Agent's `AGENTS.md` adds one more case: "run the `<x>` cron job now" is answered with
`hermes cron run <job-id>`, which marks the job due for the next `profile-cron-tick` instead of
re-enacting the audit in the session that fielded the request. That run takes the same execute →
save → deliver → mark path and the same cron prompt as a scheduled one, so it passes `--scheduled`
and `silent_ok` judges it like any other scheduled run; the session that triggered it says only
that the job is queued and leaves the report to the run.

On a scheduled run the Platform Agent has no channel of its own: a scheduled audit is a cron run on the Platform Agent's own roster
(`agents/platform/cron/jobs.json`, ticked by `profile-cron-tick`), executed in a process of its own
with no kanban card behind it and so no completion for a chat subscription to follow. The Platform
Agent profile holds no chat destination either — it ships no `platforms:` section, and a privileged
fleet-management profile should not acquire one — so the Platform Agent's own delivery leg has no
destination. The channel is the Chat Agent's, which owns ingress: the cron report relay
([`cron-report-relay.md`](cron-report-relay.md)) posts the run's one line of counts ending with the
ledger URL. In Slack with `KAGE_SLACK_UX` on, and in Google Chat, that line becomes a card built from the ledger issue:
a headline carrying the count of the most severe findings present, up to ten critical findings or
the top two of a lower severity when there are none (tagged new where the body marks it so), a
count of the rest, any clusters the run did not scan, and a link to the issue; the
issue stays the report, and the card only summarises what it already says. `silent_ok` decides
whether the relay posts anything for a scheduled run: a `[SILENT]` answer skips delivery, so nothing
reaches the channel. The ledger stays the record in both cases.

## 8. Labels

`ensure_labels` creates every label below; the scope label only on a scoped install (§2).

| Label                | Applies to  | Purpose                                                                                                                                 |
| -------------------- | ----------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| `agent:audit`        | issue + PRs | Everything this skill owns                                                                                                              |
| `audit:<audit-id>`   | issue + PRs | Stream identity; how the ledger is found                                                                                                |
| `audit-scope:<slug>` | issue + PRs | Install identity (§2); only on a scoped install. The ledger lookup and the remediation listing keep what carries this install's or none |
| `audit:remediation`  | PRs only    | Distinguishes a fix PR from the ledger issue                                                                                            |
| `audit:stale-closed` | PRs only    | The harness closed this, not a human (§3.3)                                                                                             |
| `severity:*`         | issue + PRs | Highest live severity, mutually exclusive                                                                                               |

A forge with no labels (Bitbucket; `capabilities` answers `labels: false`) gets none of these.
There, a remediation PR is found by its branch prefix `platform-agent/fix-<audit-id>-`, the marker
`<!-- audit-remediation: <audit-id> -->` in its description, its author (this install) and its
source repository (this one, not a fork). A harness close adds `<!-- audit:stale-closed -->` to the
description before the close, under the same rule as the label: no close without it.

A forge with no issue verbs, or no labels, cannot hold the ledger issue. The design for it is in
[`version-control-support.md`](version-control-support.md) §8, "The ledger without issues": the
ledger goes to the report store and to chat, and remediation PRs still open on the forge. The
harness does not make that decision yet. Until it does, a run against such a repository refuses at
`start`, because the ledger lookup refuses rather than answer "none".

## 9. Red lines (carried forward, plus new)

Unchanged: read-only against clusters; never `git add .` or `-A`; never force-push a protected
branch; never hand-write a body, title, commit message, or timestamp.

Amended: a `manifest` path **should** exist under the workspace before publishing, and the agent is
still told to write it — but a missing one degrades that finding to `manual` rather than killing the
run (§6, `remediate`).

New:

- **Never open a second ledger issue for a stream.** The agent never calls `gh issue create`;
  `finish` owns it.
- **Never open a remediation PR for a non-`manifest` finding.**
- **Never reopen a merged remediation PR.** A persisting finding gets a comment and a ledger state,
  not a resurrection.
- **Never delete a remediation branch on close.**
- **Never touch a file outside the checkout.** `remediation.path` is validated as a string during
  `finish` — repo-relative, no `..`, no glob metacharacter, no leading `:` — but a string check is
  all that can run at validation time, because the harness does not yet know where the clone is. On
  a real filesystem an unimpeachable relative path escapes the moment a directory component is a
  symlink: `manifests/vendor/x.yaml` is beyond reproach until `manifests/vendor` points at `/etc`,
  and then the existence check passes, the snapshot reads `/etc/x.yaml`, and its contents are
  committed to a public pull request. So every path is re-resolved against the checkout root before
  it is read or staged, under two independent tests — **no component may be a symlink**, and the
  fully resolved path must sit under the fully resolved root. Either alone has a hole: the walk
  misses a root reached through a link, and the resolve-and-compare accepts a link whose target is
  inside the repo today and moves tomorrow. Nothing is read from a path that fails either test: the
  finding degrades to `manual` under §6's missing-manifest rule, the run logs a `SECURITY:` line
  naming the path, and no pull request can open for it while the path stays uncontained.
- **Never report a cluster the audit could not read as clean.** An unreadable cluster goes in
  `scope.skipped`, a cluster read with a check missing gets a `limitations` note, and either way the
  run is partial (§7.4). Reporting an all-clear for a cluster nobody looked at is the one failure
  mode that makes the whole ledger untrustworthy.
- **Never report a cluster the audit did not check as clean.** `checks_run` records what actually
  ran, per cluster, and anything short of the checks that apply to it is a gap (§7.2). Naming a check
  that did not run, or parking one in `checks_not_applicable` that the cluster's shape does not
  actually forbid, are the two ways left to defeat every protection above, which is why each SOP says
  so where the fields are written.
- **Never put a credential in `evidence.excerpt`.** No Secret `data:` or `stringData:` block, no
  token, no password, no private key. The SOPs say this to the model; `audit_report.py` also
  enforces it on the way out, replacing a `data:` block, an environment variable whose name ends in
  a credential word, a secret-named field, a self-identifying token prefix, a PEM header, or an
  `Authorization:` value with `[redacted by audit_report.py]`. The backstop exists because the
  ledger is a public artefact and one leaked excerpt cannot be recalled; it is a backstop and not a
  licence, since it cannot recognise bare base64.

## 10. Work breakdown

Sequenced so each phase is independently reviewable. One PR per phase.

**Phase 1 — schema and pure helpers.** Add `recommendation`, the finding-id charset rule (§2), and
scope disjointness with `limitations` (§7.2) to the validator. Add group computation, branch naming,
state derivation, size budgeting, and `/remediate` command parsing as pure functions. Extend the
existing test module. No I/O, no behaviour change yet. The one exception to "no behaviour change" is
the `github-issue-resolver` exclusion (§13 Q3): it lands here so that it is never absent while a
ledger issue exists.

**Phase 2 — the ledger issue.** Port `find_existing_pr` → `find_existing_issue`, `render_body` →
`render_issue_body`, and the create/edit/comment/close paths from `gh pr` to `gh issue`. Delete the
report branch, the `--allow-empty` commit, and the force-push from `finish`. At the end of this phase
the skill publishes issues and opens no PRs at all.

**Phase 3 — remediation PRs.** The `remediate` subcommand, auto-promotion, the reconciliation query,
stale-close, and the `pr-merged-persists` comment.

**Phase 4 — migration and docs.** Rename `audit_pr.py` → `audit_report.py` and the test module to
match. Rewrite `SKILL.md`, the five governance SOPs, and the site pages — including the four stale
GitHub App permission lines of §13 Q2. There is no legacy reconciliation step (§3.4).

## 11. Files touched

Twenty-two existing files reference the audit PR path today:

```
agents/platform/CAPABILITIES.md
agents/platform/AGENTS.md                                   (cron dispatch and handover)
agents/platform/SOUL.md                                     (§3.2 — GitOps write paths; §0 — card summaries)
agents/chat/defaults/cron/jobs.json
agents/platform/governance/compliance_audit_sop.md
agents/platform/governance/fleet_consistency_drift_sop.md
agents/platform/governance/fleet_wide_cost_analysis_sop.md
agents/platform/governance/obtainability_audit_sop.md
agents/platform/governance/security_patch_orchestrator_sop.md
agents/platform/skills/fleet-audit/SKILL.md
agents/platform/skills/fleet-audit/scripts/audit_pr.py      → audit_report.py
agents/platform/skills/fleet-audit/scripts/test_audit_pr.py → test_audit_report.py
docs/README.md
docs/site/src/content/docs/concepts/autonomous-watchdogs.md
docs/site/src/content/docs/concepts/declarative-workflow.md   (stale App permissions)
docs/site/src/content/docs/concepts/governance-sops.md
docs/site/src/content/docs/overview/architecture.mdx
docs/site/src/content/docs/overview/proactive-autonomy.md
docs/site/src/content/docs/reference/cron-jobs.md
docs/site/src/content/docs/reference/security-and-iam.md
docs/site/src/content/docs/skills/index.mdx
scripts/generate_docs.py
```

Four more are prerequisites of the ledger rather than references to the PR path:

```
agents/platform/skills/github-issue-resolver/SKILL.md            (§13 Q3 — red line gains `agent:audit`)
agents/platform/skills/github-issue-resolver/scripts/resolver.py (§13 Q3 — poll query gains `-label:agent:audit`)
docs/site/src/content/docs/deploy/token-minter.md                (§13 Q2 — stale App permissions, two places)
docs/site/src/content/docs/install/prerequisites.md              (§13 Q2 — stale App permissions)
```

## 12. Testing

The module this design started from was 60 tests over 980 lines; most pure-helper coverage ported
unchanged. As shipped it is **346**. New cases:

- `recommendation` validation: each sub-field missing, empty, wrong type.
- Finding-id charset: an id containing `:`, a space, `..`, or `*`, one ending `.lock`, one starting
  or ending in `.`, `_`, or `-`, and one over 100 characters are each rejected; the SOP-generated
  shape is accepted.
- Scope: `clusters` and `skipped` must be disjoint; a finding naming a skipped cluster is rejected; a
  cluster with `limitations` is accepted and renders the extra column, and the column is absent when
  no cluster carries one.
- `checks_run`: absent is rejected; a non-list is rejected; a bare slug in place of an entry object
  is rejected; an unknown slug and a duplicate are each rejected; empty is rejected without a
  `limitations` string and accepted with one; the full roster validates and is complete coverage, a
  subset validates and is not; the rejection fires for every stream against its own roster; and the
  roster in `AUDITS` matches the slugs its SOP's `####` headings declare.
- **No rejection names a roster slug**, on any of the five paths that reject the field. This is the
  test that would have caught the 2026-08-03 answer-key inversion, and it is written as the negative
  of the test it replaces. The `checks_not_applicable` rejections are held to the same rule.
- `checks_not_applicable`: absent is accepted; a non-list, a bare slug in place of an entry object,
  an unknown slug, a duplicate, and a slug that also appears in that cluster's `checks_run` are each
  rejected; a `reason` that is absent, empty, or under sixteen characters is rejected, with `"N/A"`
  and `"not applicable"` named as the cases the length bound exists to stop. A declared check leaves
  the coverage denominator: a cluster running every applicable check is not a gap and does not set
  `partial`, the scope table renders `n/applicable (m n/a)`, and the exclusions render with their
  reasons in the evidence section.
- `command`: absent, empty, shorter than eight characters, over `MAX_COMMAND_CHARS`, a call back into
  `audit_report.py`, an `echo`/`cat`/`printf`/`python3 -c`/`true`, and prose naming no inspection
  binary are each rejected; a real invocation is accepted; one command backing three checks is
  accepted; and the accepted commands appear in the rendered body.
- `start` prints `checks` and `sop` for every stream, and `AuditSpec.sop` agrees with an independently
  spelled-out filename map and with a file that exists.
- Zero findings with a coverage gap and no ledger opens one, titled `coverage incomplete` and
  labelled `agent:audit` + `audit:<id>` (+ the scope label on a scoped install); zero findings
  with complete coverage and no ledger opens nothing.
- Grouping: disjoint paths, two findings one path, transitive union across three findings.
- Promotion eligibility: critical+manifest auto, and major+manifest auto only on a
  `MAJOR_SWEEP_CHECKS` check an at-least-`major` candidate backs; critical+gcloud not;
  minor+manifest only on request and named in the ledger as below the floor; the floor is compared
  by rank, so lowering it never stops a `critical` promoting; already-has-PR is a no-op in every
  state; the sixth eligible finding in a run is withheld and named in the ledger, while six explicit
  `/remediate` targets all open.
- Command parsing: `/remediate <id>`, `/remediate all`, unknown id, non-manifest id, the command
  appearing inside a fenced code block (must not match), and a command from an `authorAssociation`
  of `NONE` or `CONTRIBUTOR` (refused, replied to once).
- State derivation across all **seven** rows of the §4 table, including `pr-merged-persists` and
  `withdrawn`; that every state has a distinct label, asserted as a set equality against
  `STATE_LABELS` so a new state cannot be added without one; and that `withdrawn` and `refused` do
  not share a label, since rendering them alike is the specific mistake §4 exists to prevent.
- Idempotency markers: a merged PR already carrying `audit-persists` gets no second comment; a ledger
  already carrying `audit-refused` for a comment node id does not re-refuse it; a different node id
  for the same finding does.
- Clean run closes the issue and every open remediation PR of this install's; on a scoped install an
  unlabelled one whose ids this ledger never carried stays open.
- `--dry-run` issues no command through the harness runner at all (assert the recorder is empty),
  prints every pull request body it would open, separated from the ledger body by a machine-findable
  line so a size check can measure each one against the limit rather than the concatenation, and
  resolves `remediation.path` against the workspace clone rather than the process's working
  directory — the one where a dry run run from the wrong place would have reported every manifest as
  written when none were, or as missing when all were.

**Publication cases.** The suite's one structural blind spot: every other assertion checked either
the _arguments_ handed to `gh` or the _return value_ of a renderer, and nothing checked the wire
between them. Replacing the temp-file writer's payload with an empty string — blanking the ledger,
every comment and every pull request — left the whole suite green. The recorder now reads each
call's `--body-file` (or `-F`) at call time, before the harness unlinks it, and:

- the created ledger carries the findings section and the hidden `audit-findings` block;
- a refreshed ledger carries this run's findings and not the last run's;
- the delta comment names both the new and the resolved id;
- the clean comment is published, not merely rendered;
- a promoted pull request carries its file list, its `Part of #N` link, and its own hidden block;
- and, as a blanket rule, no body published by any run is empty.

**Command-syntax cases.** Both ways of getting `/remediate` wrong used to produce exactly the
observable behaviour of an audit that had not run yet, so the requester waited and asked again the
same wrong way. A mid-sentence mention and a bare `/remediate` are each answered once, with the
syntax and the promotable ids; a mistyped id and a non-`manifest` target likewise name the ids that
would have worked; a mention inside a code span is not an attempt; a mention from an author without
write access is left alone; and no comment the harness itself writes reads as a request — which is
what keeps it from answering its own replies on every run.

**Answered-anyway cases.** The two ways a request can be dropped without anybody noticing, because
in both the harness is doing something else at the time:

- A **clean run** answers every unanswered `/remediate` before it closes the ledger — asserted on
  the published comment bodies, not on the render, since the bug being guarded against is a comment
  that is composed and then never posted. Covered: a request answered on a closing run, one answered
  on a partial run that keeps the ledger open, one already carrying an `audit-acked` or
  `audit-refused` marker that is not answered twice, and a `/remediate` inside a code fence that is
  not answered at all.
- The `remediate` subcommand opens pull requests for **only** the ids it was given, asserted on the
  paths staged rather than on branch names — branch names are derived from the group's path set, so
  an assertion keyed on a finding id would fail for the wrong reason and be "fixed" by weakening it.

**Size-cap cases** (§7.1), asserting on rendered length rather than on shape. Every one of them
measures against the literal 65,536 GitHub enforces, never against `MAX_BODY_CHARS`: a test that
asserts a body fits under the harness's own belief about the limit passes just as happily when the
belief is wrong, so raising the constant to 200,000 would keep them all green while every publish
422s. One test — and only one — asserts the constant equals the literal.

- A run of 250 findings renders a body at or under the limit.
- The hidden delta block contains exactly the ids the body names, in full or on one line — no more,
  no fewer.
- A body that omitted findings carries an `audit-findings-all` block listing every
  finding id; an untruncated body carries
  none, and a list over `ALL_FINDINGS_BLOCK_CAP` is left out.
- 5 critical plus 300 minor findings keeps all 5 criticals.
- 10 findings render untruncated, with no "omitted" notice and no trimmed command.
- The clean-run comment stays under the limit with 900 skipped clusters.
- A truncated body reports `partial: false` with empty `coverage_gaps`, and warns in the log —
  truncation is not a coverage gap (§7.4).
- `partial == bool(coverage_gaps)` over both `finish` branches and every way a gap arises: clean and
  complete, clean over a `skipped` entry, findings over a `skipped` entry, findings over a cluster
  carrying only a `limitations` note, and a cluster whose `checks_run` is short of its applicable
  checks with no limitation at all. A cluster that is both short and limited yields one gap line, not two.
- The clean-run comment announces a close only when coverage is complete. Over a gap it says the
  ledger stays open, and it treats a `limitations` note as a gap — the earlier version rendered
  `scope.skipped` alone and posted "closed as completed" onto an issue that stayed open.

**Failure-path cases.** The suite this one grew from had **zero** of these: its mock command recorder
returned exit 0 unconditionally, so not one test exercised a failing `gh` or `git` call. That was not
a gap in coverage of unlikely code, it hid a live defect — `find_existing_issue` and
`find_existing_pr` returned `(None, None)` on transport failure, which makes a GitHub outage
indistinguishable from "no issue exists". The run then opens a **duplicate ledger**, or, on a clean
run, prints `CLEAN` having closed nothing. So:

- The recorder gains fault injection: a per-command exit code, stderr, and payload.
- A failing `gh issue list` must not be read as "no ledger exists".
- A failing `gh pr list` must not be read as "no PR on this branch" and must not re-promote.
- A clean run that cannot reach GitHub does not print `CLEAN`.

**Coverage-gap cases** (§7.4): a `scope.skipped` entry, a cluster `limitations` note, and a
`checks_run` short of the applicable checks each set `partial`, while a shortfall fully accounted
for by `checks_not_applicable` does not; a partial clean run leaves the ledger open, posts the gap
comment, closes no PR, and reports `resolved: 0`; a complete clean run does all four of the opposite
things. A clean run whose gaps are the same as the stored clean run's posts no second gap comment; a
clean run with a gap rewrites a coverage ledger's title and body and stores that body, and leaves a
findings ledger's body alone; a clean close changes the title and adds the banner after the close,
makes no edit when the close fails, adds no second banner, and keeps the old body when the edit
fails.

**Silence cases** (§7.5): on a run that passed `--scheduled`, `silent_ok` is `true` on a quiet clean run and a quiet `UPDATED` run, and
`false` whenever the run reported a new finding, a resolved finding, a new or changed coverage gap, a
changed set of noted objects (§7.5), or a
remediation PR opened or closed, and `true` again over a gap that did not change — asserted on both `finish` branches, since each prints its own
JSON. The same quiet runs without `--scheduled` give `false`, on both branches and with no
forge, and a scheduled run after an on-demand run that first saw a gap still reports the gap.
Every fleet-audit cron prompt tells the worker to pass `--scheduled`, and no SOP does. Four prose tests pin the handover the flag cannot cover on its own: the `AGENTS.md`
governance-job bullet names the Platform Agent's own roster
(`/opt/data/profiles/platform/cron/jobs.json`) and `profile-cron-tick`, the on-demand bullet names
`hermes cron run` and `cronjob(action='run')` so that "run it now" stays a trigger rather than a
re-enactment, `SOUL.md` requires the artifact URL in the card summary before its first numbered
section, and every SOP in `audit_report.AUDITS` contains both `silent_ok` and "on-demand".

**Workspace cases.** Exactly **one** of these runs real git against a real bare origin rather than
the recorded runner, and it is the one whose defect is invisible to a mock: `ensure_workspace`
executes `git clean -fd`, and a mock happily records the command without deleting anything, so the
untracked manifest the fixture wrote is still on disk and the assertion passes on code that would
wipe the tree in production. That test asserts an untracked manifest written between `start` and
`finish` survives the reattach. Its two companions — that `reset=True` does remove it, and that
`finish` issues neither `git clean` nor `git reset --hard` — are assertions about which commands
were issued, which the recorder answers correctly and more cheaply.
This is worth the cost of a real repository in the suite: the bug it guards against silently emptied
Tier 2 — every manifest the audit wrote would have been deleted moments before the harness looked
for it, and every finding would have been published as "the fix was named but never written".

**Repo-resolution cases** (§13 Q1): repo resolution from the managed repositories ConfigMap,
workspace lease markers, and the git remote fallback, with an error that names all sources when
none work. Plus ordering: the repo is resolved before the token is minted, the token is minted
for the resolved repo, and both happen before the clone.

**One hazard the suite has to defend against itself.** Two test classes were both named
`TestStaleClose`. Python rebinds the name at import, long before `unittest` collects anything, so the
first class simply ceased to exist and its four tests never ran — while the suite reported them as
passing, because a test that does not exist cannot fail. Nothing in `unittest`, and nothing in the
count printed at the end of a run, distinguishes "four tests passed" from "four tests were shadowed
away". The classes are now `TestStaleCloseEligibility` and `TestStaleCloseLabelling`, and the
docstring on each says why: any new stale-close class needs its own name. A duplicate class name is
the one test defect that hides itself.

Plus the existing gates: `make docs-generate`, `make docs-check`, `make validate`, `prettier`,
`astro build`, and a Docker build to prove in-image script paths.

## 13. Questions, resolved

**Q1. Does the ledger issue live in the GitOps repo?** `resolve_repo()` derives it from the working
directory's `origin`, which is the GitOps repo — correct for the PRs, but a platform admin may expect
audit issues in an ops/tracking repo instead. If they must differ, `start` needs an explicit
issue-repo argument and the App token needs scope on both.

_Resolved: the GitOps repo._ No new argument, no second token scope, no second place to look. On an
install with several managed repositories, the GitOps repo is the one with `role: gitops` (§6,
`start`).

The divergence this question surfaced — `audit_report.py` deriving the repo from the working
directory's `origin` remote while `github-issue-resolver/scripts/resolver.py` derives it from
the managed repositories ConfigMap — was first recorded as cosmetic and deferred. It was
not cosmetic. Reading the remote requires a working tree, the audit cron does not start in one, and
the clone that would create one needs a repo-scoped token that cannot be minted until the repo is
known. The old resolution was circular and would have failed on the first real run. `resolve_repo()`
now reads the managed repositories ConfigMap first and falls back to the remote, so the two skills
agree by construction and the repo is knowable before anything has been cloned (§6, `start`).

**Q2. Does the App token already carry `issues: write`?** `github-issue-resolver/scripts/resolver.py`
creates labels, comments, and closes issues with the same token, so issue write is established — but
issue _creation_ has not been exercised. Confirm before Phase 2.

_Resolved: already granted._ The design guessed; source settles it.
`k8s-operator/config/integrations/github/configmap.yaml.template:19` puts `issues: 'write'` in the
`platform-agent-scope` rule, and that directory's `README.md:24` names `Issues: Read & write` among
the App's permissions. Nothing to add.

The published documentation, however, was **stale in four places**, each listing only `contents` and
`pull_requests`: two in `docs/site/src/content/docs/deploy/token-minter.md` (the App-creation step
and the scope description), one in `docs/site/src/content/docs/install/prerequisites.md`, and one in
`docs/site/src/content/docs/concepts/declarative-workflow.md`. An operator who followed them
created a GitHub App without issue permission, which makes Minty's scope request unsatisfiable and
fails the ledger at runtime with a 403 — a class of failure the operator cannot debug from the
documentation that caused it. Corrected as part of this change.

**Q3. Interaction with `github-issue-resolver`.** That skill autonomously polls, claims, and resolves
open issues. It must be taught to skip `agent:audit` issues, or it will try to "resolve" every ledger
the audits publish. This is a hard prerequisite, not a follow-up.

_Resolved: yes, and it is a one-token fix._ The `resolver.py` poll query filtered only `status:in-progress`,
`status:escalation-needed`, `agent:ignore`, and `status:resolved`. A ledger issue matched that poll
query on sight: it would be claimed, investigated, and closed as `status:resolved`, so the resolver
would silently eat every ledger the audits publish. `-label:agent:audit` is added to the poll query,
and `agent:audit` is added to that skill's inviolable red line so the exclusion survives a later
rewrite of the query. It lands in Phase 1 (§10), so the exclusion is never absent while ledger issues
exist.

**Q4. Volume ceiling.** Hybrid gating bounds auto-opened PRs to manifest findings at or above the
severity floor, but a genuinely bad fleet day could still open many at once. Consider a per-run cap with the withheld set
named in the ledger.

_Resolved: auto-promotion is capped at five PRs per run._ Withheld findings are named in the
ledger as awaiting `/remediate` (a section a collector manifest can add two blocks to —
[collector design §3.4](fleet-audit-collector-manifest.md)), so nothing is lost, only deferred to a human's judgement about which
five matter first. An explicit `/remediate` is **uncapped** — a human asked for it, and a cap there
would just make them ask again.

**Q5. Who may issue `/remediate`?** §3.1 says what may be promoted but not who may ask. An
unqualified comment trigger is an unauthenticated write path: on a public or widely-collaborated
repo, a comment from a stranger would open branches and PRs in the GitOps repo.

_Resolved: honour the command only from an author with write access to the repository._ `read_comments`
queries the forge's `identity` operation (`canWrite`) once per distinct commenter login and maps the
answer to `"COLLABORATOR"` or `"NONE"` for `parse_remediate_commands`. Anyone without write access
gets a single reply saying that they do not have write access to the repository and that the command
was not acted on, recorded by the `audit-refused` marker of §3.1 so they are not told twice.

## 14. Accepted risks

Two findings from the adversarial review of this feature were deliberately not fixed. They are
recorded here rather than dropped, because an unrecorded decision not to act is indistinguishable
from not having noticed.

**Mutation coverage is not measured, and the suite is not known to be strong.** A 71-mutation corpus
run against the suite as it stood at 167 tests left 40 mutants alive — a 56% survival rate. Notable
survivors: inverting the severity label on a finding, closing the pull requests whose findings still
reproduce rather than the resolved ones, and dropping the withheld-findings notice from the ledger.
The single largest cause was the missing publication seam — no test opened a `--body-file` and read
it — which is fixed (`Recorder.bodies_for`, `TestPublishedBodies`), and re-running the blanking
mutation now fails eight tests where it previously failed none. The rest of the corpus has not been
re-run, and no mutation gate is wired into CI.

_Why it is accepted:_ a mutation harness is a testing-infrastructure project of its own, it needs a
tool the container does not have and cannot fetch (there is no network in the build), and its output
is a backlog of individually cheap test cases rather than a defect. The three named survivors are
each now covered by a direct test. _What it costs:_ the suite's true strength remains an estimate.
_What would change it:_ if a defect ships that a mutation would plainly have caught, wire the gate
in before fixing the defect.

**A dead cron is indistinguishable from a healthy fleet.** A clean stream with no pre-existing
ledger publishes no artifact at all and reports `[SILENT]`. That is byte-for-byte the same
observable state as a cron that never fired, a pod that crash-looped, or a CronJob somebody
suspended. Silence means "nothing to say" and "nothing said anything" at once, and only the first is
good news.

_Why it is accepted:_ every fix crosses a boundary this design deliberately holds. A heartbeat issue
per stream reintroduces exactly the always-open, always-noisy artifact §1 exists to remove; a
liveness check needs state outside GitHub, and §2's whole premise is that the forge holds the only
record: the branch finds each pull request, and a settled one's delta block limits what it claims;
a metrics export needs a monitoring stack this repository does not own. _What it
costs:_ a stream that stops running is invisible until somebody notices the absence, and nobody
notices absence. _What would change it:_ the right home for this is CronJob-level alerting in the
operator — `PlatformAgent` already reconciles the schedule and knows the expected cadence, so it can
see a missed run without the audit publishing anything. Track it there, not here.
