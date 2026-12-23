# CI health: the presubmit gate adjudicator

Every 15 minutes `.github/workflows/ci-health.yml` refreshes the eval dashboard
(the incremental collect → render → publish that `hack/ci-dashboard-refresh.sh`
runs, split across two identities: `github-actions@kube-agents-prow` reads the
Prow archive and the log buckets kube-agents owns,
`eval-dashboard-publisher@kube-agents-prow` writes the bucket),
then `scripts/eval_dashboard/health.py` reads the `data.json` just collected,
decides whether `pull-kube-agents-smoke-test` is **GREEN**, **DEGRADED** or
**OUTAGE** and why, and writes `health.json` next to it — before the render, so
the dashboard's Brief bakes that verdict and its history (`render.py --health`,
`--health-history`; the checkout is fetched with full history for the Brief's
"what changed right before" block).
The Brief's "What the agent saw" also quotes the agent's own words:
`bench-gate case` prints the first 300 characters of each failing
repetition's final report under its grading line (`rep N report:`), the
collector keeps it as `reps[].excerpt`, and the Brief and the run page show
it beside the grader's reason (builds graded before 2026-09-15 carry none).
In the same way, a `rep N timing:` line under each grading line carries the
repetition's `agent_s` and `turn1_s`, which the Cases, Nightly and Trend pages show
(an `llm_s` the line can also carry, the seconds the model calls of the run's opening
turn and workers took per `bench/kube_agents_bench/model_time.py`, is not collected),
and a `rep N shape:` line the shape of the reply it delivered, from which the Nightly
page shows how many repetitions opened on the answer, the apologies and the answer's
median length ([SCHEMA.md](../scripts/eval_dashboard/SCHEMA.md) defines them).
`scripts/eval_dashboard/post_health.py` tells `#kube-agents-ci-health` on Google
Chat — only when the state changes, plus one digest a day at 11 AM Toronto time,
which also carries the slow-gate and close-to-the-deadline notes
([below](#a-slow-gate)), plus one line, once per episode, when a
close-to-the-deadline note's window holds a run killed at the deadline
([below](#close-to-the-deadline)), plus one when runs start waiting to be scheduled or
are refused a project and one when they stop ([below](#a-backed-up-pool)),
plus, for the watched Prow
periodics, one when a run fails or a job stops and one when it passes again
([below](#the-watched-periodics)). Once a week, from 11 AM Toronto time on
Monday, `scripts/eval_dashboard/weekly_chat.py` posts the weekly health
summary to `WEEKLY_HEALTH_CHAT_SPACE` when set or to the same space otherwise
([below](#the-weekly-health-email)).
The digest also carries a section on last night's run of the nightly tier
(`--data`, the `data.json` the tick collected), built by
`scripts/eval_dashboard/nightly_digest.py`; [The nightly section](#the-nightly-section)
describes it. When the section cannot be built, the digest carries one line on
the night instead (the cases recorded, how many passed all reps, partial and
failed, what is newly failing against the night before, the opening chat
turn's p50 and p95 as advice beside the p95 < 10 s target
([SCHEMA.md](../scripts/eval_dashboard/SCHEMA.md); on the inject door the nightly
grades through, the opening task from the door accepting it to its terminal),
and the wall clock, or that the night was cut short, still running or missing),
the latency line of [The nightly section](#the-nightly-section) when the night carried timing,
a link to the dashboard's Nightly report (`nightly.html`), and a line saying why
the section was skipped. A night can be the builds of up to eight periodics
(the main job, the main-b to main-e jobs when the main part runs as five
shards, the writers job, and the writers-b and writers-c jobs when the
writers part runs as three thirds), reported as one night: the line names a part that is missing,
still running or cut short, the night counts as cut short when its main or
main-b to main-e part is, and a night without one of those gives no verdict on
what is newly failing. `scripts/eval_dashboard/nightly.py` derives that line
and the report from the same nightly runs. After it, the digest carries one
line while nightly bug filing has been held for about two hours ([Nightly bugs](#nightly-bugs)),
then one line per domain with no blocking presubmit seat ([Coverage gaps](#coverage-gaps)).
The same tick reads the eval evidence store (`gs://kube-agents-evals-bench/evidence`,
the records the nightly appends; `scripts/eval_dashboard/store.py`, best-effort
and incremental) and renders the dashboard's Trend page (`trend.html`,
`scripts/eval_dashboard/trend.py`): per case and per domain, the pass rate by
night with the admission window beside it, the judged quality by night with the
spread the store can support, and a marker on every night the version key
changed; under each, the opening chat turn and the agent time by night from
the nightly runs in `data.json` (advisory). The Cases page links each case to its trend and the Brief's last
incident links to the record around the night it started. What "score" means
there — the deterministic pass rate is the gate's number, judged quality is
advisory and never a single point — is defined once, in
[`docs/designs/eval-scorer.md`, "What a score is"](designs/eval-scorer.md#what-a-score-is).
A store read that would not fit its time budget stops early, keeps what it
fetched with a note on the page, and finishes over the next ticks. A store read
that fails, times out or finds no wall clock left after the collect
leaves the Trend page on its last good read, marked stale with the reason, and
every other page unaffected; a tick that cannot download that last read at all
(anything but a NotFound, retried three times) reads nothing, the page says the
store was not read for that tick, and the next tick recovers. The read reaches two weeks past the page's 90-day
window so the first drawn night's admission window is as whole as the gate's.
The same tick comments on each pull request whose run went red, whose
build node went away, whose run Prow killed at the deadline, or whose run
the suite could not evaluate (`gate_comment.py`), files the tracking issue a new
OUTAGE lacks or the one a build-cluster node loss, a seeded-fixture drift or a
pool-project drift owes its owner (`gate_issue.py`), files a bug for a case
the nightly fails on every run three nights in a row, and an infra bug when
the nightly or a case is kept from running, dry run until armed
([Nightly bugs](#nightly-bugs)), keeps an issue open for the owner of each
domain with no blocking presubmit seat ([Coverage gaps](#coverage-gaps)), reads the validated-capabilities lane for the Validated page ([The Validated page](#the-validated-page)), renders the weekly health email beside
`data.json` ([The weekly health email](#the-weekly-health-email)), renders the weekly presubmit full-run report
beside `data.json` ([The weekly presubmit full-run report](#the-weekly-presubmit-full-run-report)), once a week
cross-checks the Slack lane's overhead against `autopush` and `staging`
([The Slack cross-check](#the-slack-cross-check)), and appends
`health.json` to a history feed. A second job in the same workflow, on its own hourly cron,
scans every CI pool project's seeded fleet for fixtures out of their designed
state and then every project's shape against the onboarding verifier,
publishing `fixture-state.json` and `pool-state.json` beside `health.json`
([The seeded-fleet scan](#the-seeded-fleet-scan), [The pool-state
scan](#the-pool-state-scan)); the tick reads them for the `fixture_drift` and
`pool_drift` conditions and the digest carries one line on each. A
`workflow_dispatch` of the same workflow is the on-demand refresh button
(its `fixture_state_scan` input also runs both scans).

The smoke lanes log to `gs://kube-agents-evals-presubmit-logs`, a bucket kube-agents owns, not
the Prow cluster's default: Deck's service account has no read on it, so the Prow run page shows
no files to anyone (this Prow has no login, and the lanes grade a public repository with a
model in the loop). The collector reads it with its own identity, and each lane's old
archive alongside until that leaves the window; the pool-pressure check and step 0's verdict reuse
read the new bucket only, so a green from before the move is not reused and the pool gauge's window
fills over its first week. A run in that bucket records where it lives (`runs[].gcs_base`), and
the dashboard's and the health bot's build links open that directory in the Cloud Console for a
project reader; a run in the old bucket keeps its Prow link, which still renders it. The
release-candidate lane moves to the same bucket under `logs/`; the collector reads its old archive in
`gs://kube-agents-prow` alongside until the newest `--rc-limit` builds are all in the new one, and a
release read from the new one records `releases[].gcs_base` and links the Console the same way. The nightly's
bucket (`gs://kube-agents-evals-nightly-logs`) is private the same way, so the Nightly report's
and the nightly issues' run and transcript links open the Console too; for a record whose Prow
link points into it, the Nightly report, the nightly issues and the lane rows link the Console
instead (`nightly.console_base` via `links.private_gcs_base`), the data unchanged.

Most messages end with a deep link into the dashboard:
`index.html#since=<ISO 8601 UTC>[&until=<ISO 8601 UTC>][&cases=<comma-separated case ids>]&view=gate`
for an incident (`until` on the recovery message), `view=agent` for the
digest, and the bare `index.html#view=agent` for the pool notes,
which report no incident and so have no window to scope a link to. The two
that say the pool check itself is not reporting — `wait unknown` and `pool
check stopped` — link to the periodic's job history instead, the one place
that shows whether it has started running again. `queue clear` and the two
data-freshness messages carry no link: what they report is the absence of
something to show. The watched-periodic messages link to the job's Deck
history; the passed-again one carries no link. The scope rides in the URL
fragment because the host's login redirect drops a query string and a browser
carries the fragment through the redirect.
The contract, and the older `?cases=…#gate` form the pages still read (it
opens the same page wherever its query survives), are in
[`scripts/eval_dashboard/SCHEMA.md`](../scripts/eval_dashboard/SCHEMA.md).

## Times

Every time a person reads — in a Chat message, the gate comment, the issue
title — is America/Toronto, written `7:30 AM ET` (`Sun 7:30 AM ET` where the
day matters), DST included. URL parameters, `health.json`, the state files and
the history feed stay ISO 8601 UTC. The digest hour is a Toronto hour
(`post_health.DEFAULT_DIGEST_HOUR`, 11; `--digest-hour` moves only the digest, the weekly post follows the constant; `--digest-tz` defaults to America/Toronto) and "once a day"
is a Toronto day: the state file's `last_digest_date` is the local date.
`--digest-tz` moves only the digest's clock; the times written into messages
and the `ET` label are fixed to Toronto.

The rules are the procedure the eval crew ran by hand through the week of
2026-09-01, written down as constants in `health.py`; each one cites the
incident it was tuned on. This page is what a reader of the Chat message needs;
the constants and their reasoning are in the script.

## States and what to do

**OUTAGE** — the same admitted case (or cases) failed every graded repetition on
3+ runs from 3+ pull requests inside 6 hours, those cases explain at least half
of the reds in that window, and the reds are at least half of the window's
concluded runs (#1278, #1171). Don't retest: the reds share a cause. The message
names the cases, the pull requests, and the tracking issue when
`case-notes.yaml` has one.

**OUTAGE** also when runs are being killed at the job deadline (#1894): 3+
runs on 2+ pull requests among those finishing in the last 2 hours concluded
`FAILURE` with no eval verdict after running to within 15 minutes of the
presubmit's 360-minute Prow timeout (the job's `timeout` in `oss-test-infra`'s
`kube-agents-presubmits.yaml`; `health.py` owns the copy, `post_health.py`
imports it, and the copies in `classify.py` and `gate_issue.py` are pinned to
it by tests), and were neither
lost pods nor conflicted merges. Nothing was graded, so nothing can pass; a
killed run that recorded some cases before Prow stopped it still counts, and
its run page and comment read as the kill's, with the finished cases listed.
The message says how many runs on how many pull requests, an issue is filed
for whoever owns the gate (below, "The tracking issue"), and recovery is 3
runs with a verdict — green or red — on distinct pull requests after the last
kill, because a red that graded proves the gate grades again (a NOT EVALUATED
red, which records `eval_verdict: RED` with no graded repetition, is not a
verdict here). It ranks below a
shared break (which names cases) and above every DEGRADED condition.

**DEGRADED** — lost pods (the build cluster lost the node under the job:
3+ runs that concluded `FAILURE` with no tasks and either a `NodeNotReady` pod
event or no build log at all, finishing within 30 minutes of each other, among
the runs of the last 2 hours, #1478; 8+ is announced as a build-cluster event,
and the cluster owner's issue below is filed on any new `lost_pods`
condition), a quota storm (15+
repetitions lost to 429s or empty records across 3+ pull requests among the
runs that finished in the last 2 hours, #1225 / #1214), a delegation-ceiling
wave (15+ repetitions across 3+ pull requests, among the runs that finished in
the last 2 hours, ended at the harness's delegation wait with the worker still
running, #1874; the dispatcher stall of #1879 is its usual cause, and it ranks
below a storm because a 429-starved worker hits the same wait; the storm
also needs the pool's peak hourly Vertex 429 share to clear 10 % over the hours
those runs spent on their calls, when the 429 reading below covers them; a
reading that does not, and no reading, leaves the runs to decide and the
evidence says the storm is unconfirmed; the evidence line and the Chat
sentence also quote the repetitions' own words for how they died, as the
harness wrote them and after the same scrub as the periodics' quoted log line,
commonest first, so a batch that said `hermes-rate-limited` reads as that and
not as the bot's guess), a forge outage (6+ forge repetitions,
below, across 2+ pull requests among the runs that finished in the last 2
hours: the evals repositories share one GitHub App installation per shard of ten projects (`hack/eval/ledger-reader-apps.txt`) and its
hourly REST budget, so a second pull request already shows a shard's
budget rather than one branch; it ranks below the storm and the ceiling,
which lose the agent's run rather than its grading), or setup
deaths (3+ runs that concluded `FAILURE` under 5 minutes with no tasks, on 2+
pull requests, in 2 hours, #1172; an aborted zero-task run is a superseded
push), or seeded
fixture drift (the hourly scan found the same fixture role out of its designed
state on the same pool project on two consecutive scans; #1550, below), or pool
drift (the same over the pool-state scan's findings, or a finding on 3+
projects in one scan; #1967, below). A zero-task run
is at most one of a lost pod, a conflicted merge (below), a deadline kill
(above) and a setup death, in that order: a lost pod is never a setup death,
whatever its duration. When more
than one condition fires, the order
above decides which one the message carries; the others stay in the evidence.
For a storm, retest after the time the message gives; for lost pods, once new
jobs are progressing; for a delegation-ceiling wave, once workers are
finishing again (the gateway log in a run's artifacts says whether the
dispatcher stalled); for a forge outage, once the GitHub App's hourly rate
limit has reset; for fixture drift, once the daily reconcile has re-applied
the stack (for `default-pool-headroom`, once seeded-a's default pool has CPU to
spare again; for drift no re-apply clears, at the time or event the message
names) — a case whose grade depends on the drifted fixture is recorded as
infrastructure on a run whose own lease-time scan saw the drift, and a red on such a
case from a run whose scan could not read the role is the fixture's, not the change's; for pool
drift, once the pool owner has run the repair the issue carries, or, for a missing required
API or platform GSA role, once the fleet reconcile's requirements backfill has held each project
([`ci-pool-projects.md`](ci-pool-projects.md) section 6.2). Who the
fleet owner, the pool owner and the person who owns the gate are is recorded
in [`docs/ownership.md`](ownership.md).

A pull request that will not merge into `main` dies in the same seconds with
no tasks and is not a setup death either (`merge_conflict` in SCHEMA.md,
#1608): the fix is the author's rebase, so it is neither an outage nor a
reason to retest. It is counted nowhere — not green, not red, not infra — and
the run page says to rebase.

A run collected before the collector recorded how a build ended (SCHEMA.md,
`has_build_log`, `pod_*`) is unknown and is never a lost pod. An unknown
`merge_conflict` defaults the other way and reads as a setup death, which is
what keeps the replay fixtures cut before the field valid. A run without the
`eval_verdict` key is unknown too, and is never a deadline kill: only a
recorded `null` is "no verdict".

**GREEN** — none of the above. No message of its own beyond the recovery that
announces it; the daily digest carries the last 24 hours' runs, greens,
PR-caused reds (by rule 4's test, below, less its storm silence: a two-hour
storm cannot blank a 24-hour count) and infra reds (setup deaths, lost
pods and deadline kills that graded nothing are folded into the infra count),
the typical run length and the typical wait before a run starts,
and the delegation-ceiling repetitions on a day that had any. `health.json`'s
`metrics` keeps the rest — green rate, wall clock p50/p90, `queue_wait_p50_s`
and whether it was read at all, the infra-rep rate, `setup_deaths`,
`lost_pods`, `deadline_kills`, `ceiling_reps`.

A case failing on exactly one pull request is that pull request's problem and
moves no state; the message lists it as "PR-caused" when the evidence rules out
a flake and a moving main: the case passed on another pull request's run built
on the same main commit, or it failed on two or more of that pull request's
runs (a retest counts) while passing on another pull request. One red run with
no same-base pass gets no line. "Failing" means a record with at least two
graded repetitions, all failed: one graded repetition beside two infra ones is
a throttled run, not a collapse the pull request owns. While a storm's
repetitions are firing, confirmed or not, no collapse the storm's reach covers
(from three hours before its first hit run finished) is PR-caused: a thin
record on one pull request is the storm's own symptom. A collapse that
finished before the storm is named as usual.

Only presubmit runs reach these rules and the digest's numbers. `data.json`
also carries the nightly periodics' runs (`runs[].tier`, see
`scripts/eval_dashboard/SCHEMA.md`); a nightly has no pull request to count
towards a distinct-PR floor, and a nightly collapsing is a case's record on
`main`, not a gate incident. It carries the forge lanes' runs too, one tier
each (`tiers.FORGE_TIERS`): the GitLab lane (`pull-kube-agents-smoke-test-gitlab`, `tier: gitlab`), on a pull request the
forge-grading cases of `hack/eval/gitlab-cases.txt` (registered cases, not only presubmit ones) against a pool project's
GitLab repository, with its nightly `ci-kube-agents-eval-nightly-gitlab-next` running the same list; and the self-managed GHES and GitLab CE lanes (`pull-kube-agents-smoke-test-ghes`, `tier: ghes`;
`pull-kube-agents-smoke-test-gitlab-ce`, `tier: gitlab-ce`; `docs/ci-pool-projects.md` 5.8), each with a
weekly job (`ci-kube-agents-eval-weekly-ghes-next`, `ci-kube-agents-eval-weekly-gitlab-ce-next`). The GitLab lane has a
section of the Brief, its pull-request runs and then each nightly's nights; the GHES and GitLab CE lanes share one
"Self-managed lanes" section, a table of their pull-request runs and one of their weekly runs, each row naming its forge.
All carry their own counts and links, and none is in a gate number or case history. The daily digest carries one line on
them (`forge_lane.digest_line`): the last night's or week's result per scheduled job, by the lane's cadence, green, red
or none in that time; a lane with a reason (`forge_lane.LANES`' `off`) as off, with the reason, whatever its runs; and a
job with no run on record.
Nothing alerts on a forge run. Each job is read from
its own log prefix above its own watermark. The GHES and GitLab CE sources are wired for the jobs those lanes run
(`GoogleCloudPlatform/oss-test-infra` adds them); a source lists nothing, as a note, until its job has run.

## Hysteresis

A single bad tick does not change the state, and a single lucky green does not
end an incident. A scan condition (fixture drift, pool drift) that its own
scan cannot yet read clean is not replaced by a scan condition that ranks at
or below it, the lower-ranked scan's or its own on other units, unless the new
drift covers the held one (it spread, so every held project stays in the exit's
reads): the state would otherwise leave through a scan exit that never read
the held incident's projects. Fixture drift, which ranks above pool drift, and
any run-based condition displace it as before, and a held-back newcomer takes
over once the hold lifts. Entering a shared-break OUTAGE or a storm, delegation-ceiling or forge-outage DEGRADED needs the condition to be
current: one of the three newest completed runs carries it. Setup deaths,
lost pods, deadline kills, fixture drift and pool drift have no such signature
on a completed run; their count is the currency. Returning to GREEN needs 3
consecutive green runs on distinct pull requests, all finished after the
incident began and none carrying its signature — the runs that made the
incident cannot end it. The one exception is a deadline-kill OUTAGE, left
after 3 runs with a verdict, green or red, on distinct pull requests after
the last kill. Until then `health.json` reports `recovering`, its
advice says a retest is reasonable, and nothing is posted. The adjudicator's
only state between ticks is the previous `health.json`; the poster keeps what
it last told the space in `health-state.json` beside it.

Inside an OUTAGE the message is repeated when a new case joins the set, at most
every 2 hours. A case dropping off is not news until the state changes. A
change of condition inside DEGRADED (a storm giving way to setup deaths) is
posted, because the advice differs.

If `data.json` itself stops refreshing — the bucket copy sat unrefreshed for
four days in the week of 2026-09-04 — `health.json` keeps the last state,
flags it `stale` once the data is older than its own `stale_after_s` (2 hours
by default), and the poster says so once, and once more when the data is fresh
again. The digest carries the same note while it lasts.

## A slow gate

A day when every run is green but takes twice as long matches none of the
conditions above — nothing is lost, nothing is shared — and on 2026-09-14 the
bot stayed GREEN while every open pull request waited three hours on Vertex
latency (#1586). The wall clock is therefore a note beside the state, never a
state, and only beside a GREEN one: inside a storm or an outage the long runs
are the incident's symptom, and the incident's advice stands alone.
`health.json`'s `slow` is set, while the state is GREEN, when the median wall
clock of the last 5 full runs — a concluded run of at least one case fewer than the presubmit runs (`hack/eval/presubmit-cases.txt` less the inject lane's exclusions), all five
finished in the last 6 hours — is at least 1.2× the median of the trailing 7
days' full runs (at least 20 of them), and stays set until that median is back
under 1.1×. Wall clock is a run's finish minus its start, the digest's
measure. The note is not a break and /retest does not help, so the poster
sends no message of its own for it; the digest carries one line while it
lasts:

```text
🐢 Slow since 2:00 PM ET: the last 5 full runs took 152–213 min (median 183)
against a 7-day typical of 151 min (p90 198); 2 reps lost to 429s or empty
records.
```

The Brief's healthy headline carries the same sentence, and the state, the
advice and the gate comment do not move. The
note reads finished runs, so it trails the slowdown by about one run's
length: on 2026-09-14 the pod count rose from 11:30 AM ET and the note
would have appeared at 2:00 PM ET. The ages of the running pods would show
it sooner and are not read: the adjudicate step runs as the dashboard
publisher, which holds nothing on the Prow build cluster, and the tick
carries no `kubectl`. The rule the issue proposed — three consecutive full
runs above the trailing seven-day p90 — is not the one used: replayed over
the published `data.json` (`health.py --replay` prints the note's edges
beside the state changes) it never fired that day (the p90 stood at 198
minutes because 09-08 to 09-11 had been slow too), while the median rule
fired from 2:00 PM ET and stayed quiet over 09-06 to 09-09 and the 09-12/13
weekend. Model latency is not sampled: the per-repetition eval logs carry
it, and reading them is not something a tick does.

## Close to the deadline

Prow kills `pull-kube-agents-smoke-test` at 360 minutes (`PROW_JOB_TIMEOUT`).
Neither the slow note (which misses gradual creep because its 7-day baseline
creeps with it) nor the `deadline_kill` OUTAGE (which waits for 3+ killed runs
across 2+ PRs in 2 hours) warns when concluded runs approach that limit.

`health.json`'s `near_deadline` is set, while the state is GREEN, when the
slowest qualifying run finished in the trailing 24 hours took at least 300
minutes (timeout − 60 min), and clears once the slowest qualifying run drops
below 280 minutes (timeout − 80 min). A run qualifies if it finished in the
window, has non-null wall clock, had no repetitions lost to infrastructure
(`storm_reps == 0`), and either completed at least `SLOW_MIN_TASKS` tasks
(SUCCESS or FAILURE) or was killed at the deadline with at least one task
recorded (`run.deadline_kill and run.full`); a kill finished at or before the
current GREEN episode began does not count. If the window has no qualifying runs
(such as over a quiet weekend), the note holds its previous value across ticks.

The daily digest carries one line for as long as it lasts:

```text
⏱ Close to the deadline since 12:00 PM ET: slowest run 327 min, 33 min of headroom.
```

Without a kill in the window it has no message of its own, like the slow note.
A run killed at the deadline counts here too, and it reached no verdict, so the
first tick a note's window holds one, the poster sends one line, and not again
until the note has cleared and come back:

```text
⏱ *Smoke gate: close to the deadline* — slowest run 365 min in the last 24h, 5 min past the 360-minute Prow timeout. Check the run cost before adding a case to `hack/eval/presubmit-cases.txt`.
```

That covers kills below the `deadline_kill` OUTAGE's threshold (3 kills on 2
pull requests within 2 hours); the OUTAGE is the message for a wave of them.
Headroom is reported from the slowest qualifying run as `timeout − slowest run`,
floored at 0 (or overrun minutes past the timeout).

The timeout itself lives in `GoogleCloudPlatform/oss-test-infra` (`timeout: 360m`
on `pull-kube-agents-smoke-test`). `data.json` does not carry the timeout; the
warning reads `PROW_JOB_TIMEOUT` (`health.py`), which is kept in sync with the
copies in `classify.py`, `gate_issue.py`, and `hack/ci-eval-pr.sh`.

## A backed-up pool

Every number above is measured from a run's start, so nothing here sees a run
that sat in the queue first. The `ci-kube-agents-pool-pressure` periodic
measures that hourly and grades it against the runbook's thresholds; this job
reads its `pool-pressure.json` and never re-derives the verdict, so the two
cannot disagree. A missing artifact is not an alert — that is "not wired up",
not "the pool is fine".

Like the slow note it rides beside the state and never becomes one: the runs
still pass, they just start late, and DEGRADED would tell people to retest,
which lengthens the queue being reported. Unlike the slow note it is **not**
held back outside GREEN — a different job reading different data cannot be
this incident's own symptom.

The same artifact carries `held`, which project each Boskos lease holder has
at the read (`{project: {owner, state, since}}`), read from Boskos's own
resource objects through the API server as the job's pod. The seeded-fleet
rule reads it to tell a project the fleet reconcile is applying from one that
drifted (below). The pod's service account needs the Boskos namespace's
`boskos-crd-reader` role bound to it, once, by someone with cluster access:

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: boskos-crd-reader-prowjob
  namespace: boskos
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: boskos-crd-reader
subjects:
  - kind: ServiceAccount
    name: prowjob-default-sa
    namespace: test-pods
```

Until it is, `held` is `null` and `held_error` says why, and the fleet rule
reads every project as it did before.

The poster sends one line when the note appears, and again if its verdict
changes inside the episode. The header names the cause, because the four
causes call for different things and one of them spends money:

```text
⏳ Smoke gate: pool full — all 30 projects are leased and runs are queuing.
Consider onboarding a project.
Last 3h: median wait 24 min against a 15 min limit; p95 157 min against 45.
2 of 4 waiting runs are past the 45 min p95 limit.
Runs still pass; /retest makes the queue longer.
```

Those are the numbers the verdict was reached on. The periodic breaches on a
day's row, on runs queued past p95 right now, or on a run refused a project by
Boskos in the last three hours; never on the seven-day window, which one bad
day leaves inside its own limit. A breach on only one of the three carries only
that line.

The stretch quoted is the last three hours, not the worst day, which a
week-long verdict leaves up to six days older than the incident. The three
hours have to be over a limit themselves to be quoted, and hold five runs, as a
day's row needs; otherwise the worst day is what is left to show, and the label
says which it was.

A ⏳ also needs a run that has been waiting past the p50 limit at the moment of
the reading, or a refused acquire in the last three hours, which is a backlog
that has already cost a run and leaves nothing queued to see. Not the p95
limit, because a pool full all afternoon with every run waiting half an hour is
the case this message is for; and not any queued run at all, because one
triggered seconds ago is not a backlog. The remedy is
recomputed hourly from a live count of leased projects while the verdict stands
for a week, so a pool that filled on Monday and drained by Tuesday would
otherwise post Tuesday's remedy under Monday's numbers with nothing wrong. The
two ⚪ messages below are exempt; neither advises anything.

Once nothing has waited past the p50 limit the dashboard and the digest keep
reporting the episode, in the past tense, and say there is no backlog — not
that the queue is empty, which they do not measure. `runs not starting` needs the
queue read too: it means the pool looked fine so Prow must be at fault, which
holds only while something is queued. Unread, the message gives the free count
and apportions no blame. `pool full` keeps its remedy either way and drops "and
runs are queuing" whenever Deck did not see a backlog — the leased count is this
hour's, the queue is Deck's. A refusal keeps the cause for three hours, so once
the pool has drained the header reads `pool was full` with the free count
instead of calling the projects leased — unless a run is waiting past the p50
limit with projects free, when the live diagnosis wins and the refusal is a
line under it.

A drained queue also ends what the jam said. The verdict holds for a week, so a
pool that fills every afternoon would otherwise be announced on Monday and
silent for the rest of it; the causes already named are forgotten on a reading
that shows nothing waiting and no refusal in the last three hours, and the next
jam is news again — a next jam that has
to be measured, since an hour Deck could not be read has seen no queue at all.
The dashboard dates
a jam from its own oldest queued run rather than from the episode, for the same
reason: the episode can have opened days before the backlog being described.

`queue` at the presubmit's cap (runs waited while the presubmit sat at its
`max_concurrency`; while Deck sees a backlog the message says how many wait
and the longest wait, otherwise how long runs waited on which days and
whether the queue was read, and the cap either way; it gives no remedy,
because the pool is shared and the gap below the cap is the other jobs'
share), `runs not starting` (projects were free, so the delay is Prow's; the
message names the build cluster) and `queue backed up` (the job could not
read how many projects were in use) carry the same lines under a different
first one.

Unlike the slow note, this one also says when it is over. The window is a
rolling seven days, so an episode outlives the bad day by up to a week:

```text
✅ Smoke gate: queue clear — runs are starting on time again, typical wait 24s.
```

It fires only on a reading that says so. The note also disappears when the
artifact does, and that is the bot going blind, not the queue clearing. It is
owed to an episode that breached, not to a ⚪ one, which never claimed the
queue was bad -- and a breach that goes ⚪ before it drains still gets it.

Two ⚪ messages are about the monitoring, not the pool. `wait unknown` is the
check running and failing to read how long recent runs waited -- its sweep
over the window, not the live pool. `pool check stopped` is
`window_end` more than 3 hours old, or a build that published no artifact at
all. Both link to the periodic's job history, which tells the two apart. The
stopped message carries **no numbers**: `latest-build.txt` keeps resolving
after the periodic dies, so a stopped job reads as an unchanging healthy
artifact.

This note files no `presubmit-gate` issue, unlike an OUTAGE, lost pods, fixture
drift and pool drift. A full pool is a capacity fact, not a defect a code change
closes; its remedy is onboarding, which is planned work, or a cap the operator
weighs. Chat, the Brief and the digest carry it, and nothing opens.

The digest carries the median wait every morning whether or not anything is
wrong (`typical wait`, beside `typical run`), and repeats a one-line version
of the note while it lasts. The Brief's lede carries the same numbers. There
is no tile for it: the tiles recompute for the reader's date range, and the
wait is a fixed 24-hour figure that is not in the run data.

## The watched periodics

Three Prow jobs keep the pool in shape from outside any run, and until this
rule existed they reported nowhere but TestGrid: `ci-kube-agents-pull-sweep`
(the GitOps stale-pull-request sweep, hourly) and the seeded-fleet
reconcile, as a postsubmit on every merge that changes the stack and as a
daily pass over every project. Twelve more, `ci-kube-agents-validated-capabilities-1` to `-12`, are
not pool jobs but the validated-capabilities lane's weekly jobs, each grading the whole suite, watched here because
their record is their logs bucket and nothing else reads a failed build of them. The lane's publish job,
`ci-kube-agents-validated-capabilities-publish`, writes the lane's list; its only reader is the next
release's packaging, which warns and ships without it. It is red, and writes nothing, until all twelve jobs'
newest builds name the release it would publish; its error names each job behind. The next weekend's builds clear it; a weekday Rerun grades
the newest GA release, so Rerun all twelve rather than only the jobs behind. It is also red on the other refusals
[`ci-pool-projects.md`](ci-pool-projects.md#59-the-validated-capabilities-lane) lists, including a cut lane build, which no Rerun clears. Another,
`ci-kube-agents-eval-replay-lane`, is the inference-replay lane, watched because it gates nothing
and publishes no dashboard data, so nothing else reads a failed build of it either, and so is
`ci-kube-agents-replay-rerecord`, the replay re-record, whose red tick is a gate that could not read
or claim, or a recording that failed. The Slack lane's nightly,
`ci-kube-agents-eval-nightly-slack`, is not watched here: its own Prow job is advisory (its cases never red it), and `staging-promotion-pipeline.yml` (`step-3c-check-slack-canary`) gates staging promotion on its last 3 distinct UTC nights being green. `scripts/eval_dashboard/periodics.py` lists them in `WATCHED`, one entry
per job with its label, its stale window, the report it writes, and the words
its messages are built from, so adding the next periodic is one entry. The 15-minute tick's `Fetch the watched periodics'
latest builds` step reads each job's `latest-build.txt` from
`gs://kube-agents-periodic-logs`, the bucket the pool jobs log to (their own
identities cannot write the Prow archive), or from the nightlies' bucket
`gs://kube-agents-evals-nightly-logs` for the validated-capabilities jobs, the lane's publish job, the replay lane and the re-record, which are
decorated like the nightlies (each `WATCHED` entry names its root),
walks back to a build with a `finished.json` (the newest is often still
running; a validated-capabilities job's Sunday build that skipped carries
`artifacts/lane-skip.json` and is read as the Saturday build it names, result
and finish time included, so a skip neither clears a red Saturday nor resets
the stale clock, and a marker that cannot be read leaves the job unread that
tick), keeps the job's report when the build wrote one (the reconcile's
`fleet-reconcile.json`, the sweep's `pull-sweep.json`, and beside it the
sweep's GitLab pass's `pull-sweep-gitlab.json` when the build wrote one: its
failed projects, its run error and every GitLab token that is due, dead or
unreadable join the note's detail, marked `gitlab`, and its counts join the
summary as a `GitLab:` clause), and hands the readings to
`health.py --periodics-dir`. A sweep build that passed while that report names
a token due, dead or unreadable is a `TOKEN` note of its own (the sweep stays
green on a due token, so this is where it is said): posted once per episode
with the token lines, tracked apart from the sweep's own failed-and-recovered
episode, and cleared by the first passed build whose report was read and
names none.

Like the pool note it rides beside the state and never becomes one. A job whose
latest finished build failed is a `FAILED` note, once it is news: the sweep runs
hourly and this tick reads its latest finished build every fifteen minutes, so
every build is read and counted once, and one failed build followed by a clean
one is a flap. The sweep's note waits until two consecutive checks have failed.
A reconcile's first failed build is the news only when it owes a hand step (a
refused plan, a locked state, an unmapped project or a runner fault, a run that
failed before reaching a project or whose check of `main` failed, or a report it
wrote none of or could not read); a failure the next run retries (a stockout, a
409, an expired plan token)
is noted once the same project has failed in two consecutive runs, and a silent
one still advances the counts. Any project's failure fails a
sweep run, so a per-project threshold could never fire before the run's; the
per-project counts name, in the message, the projects that failed in this check
and the ones before it.
The counts are `periodics_streaks` in `health.json`, advanced once per newly
read build and carried across ticks; a failed build that did not reach a
project (busy) keeps its count, and a clean build clears every count. A tick
that could not fetch the previous `health.json` has no counts to carry, so it
notes any failed build rather than hide one already told. A
recovery needs a build that passed, or for the postsubmit reconcile a later
daily run that reached its projects (below): a failed check under the
threshold writes no note and is not one. One whose latest finished
build is older than its stale window (two hours for the sweep, 36 hours for the
daily reconcile and the daily replay lane, eight days for the weekly validated-capabilities jobs and the lane's publish job; the postsubmit runs on merges, so no age makes it stale) is `STALE`, whatever that build's
verdict, measured on the wall clock rather than data.json's horizon, as the
pool note is. The note carries the build, when it finished, `since` (kept for
the job across ticks through the previous `health.json`, ticks with no reading
for that job included), the job's history link, the runbook link, the words the
message is built from (where the job acts, what stops happening when it fails
and resumes when it recovers, what it does and how often, what a failure costs),
a one-line summary of what the run did from its report, and the report's detail
lines, up to five: for the reconcile the projects it refused, failed or was
interrupted in, each with its reason and its one next step (a project that
failed in consecutive runs leads, with its count), then how many it
did not reach and why, and the allowlist entries no plan needed; for the sweep the projects whose sweep
failed with GitHub's answer, what the run left for the next one under its write
budget, the projects it did not reach after stopping, and why it stopped if it
did. For a failed build the note also carries how it died, read from what
Prow wrote beside it: the node its pod ran on and a Warning pod event when
the pod recorded one (`podinfo.json`; a run that outlives the event window
has none), and the line of its log that says so (from the tail of
`build-log.txt`: the script's last line that starts or ends like an error,
else the message of Prow's own entrypoint line when the build hit its
timeout, else the last line of all when the build wrote no report, which is a
script that died before its summary), each left out when it cannot be read.
The quoted line has credential shapes scrubbed and control characters and
Chat markup dropped first, because it leaves the job's bucket: the same words
ride the evidence into the tracking issues that quote it, and `health.json`
is public. `periodics_runs`
carries every read job's latest build and its summary, which is what the
recovery message says. A
job with no reading writes no note and ends none: that is the bot losing sight
of the job, not the job recovering.

The poster sends one message per episode and verdict: a job's first failing
build (in orange; a newer build that fails the same way is not news, and the
digest carries it daily), a job that has stopped (in grey, whether or not its
last build failed; the same grey when its latest build carries no readable
finish time, since the window cannot be measured), and one when a job the space
was told about passes again, on a reading only, or, for the postsubmit
reconcile, when a later daily run at the same fleet tree reached the projects it failed on (a pass that held and planned them, or a run that failed elsewhere and applied them; a failed build's git id, the tree reports carried before the input hash, is not compared with the daily's hash). The failed and stopped
messages are four lines, the failed one with the report's detail lines and a
"how it died" line (the log line that says so, the node, a Warning pod event)
under its second: a headline naming where and what stopped happening ("Eval GitOps repos:
leftover pull requests from eval runs are not being cleaned up"); the job, what
it does and how often, which run and how it failed; the effect and the scope
("CI eval infrastructure only"); the runbook link and the build link. Failed
jobs whose builds died on the same log line, when both are news in the same
tick, are one message: the places and the shared last line (the same line,
which is one place to look first, not proof of one cause), then each job as
its own block would say it (its node and pod event included), the effects, a
footer per job. The
recovery is one line naming the run and what it did ("closed 241 pull request(s)
across 12 project(s)"). The digest carries one line per open note (with how a failed build died,
when that was read), and one per reconcile job's latest run: when, which
build, passed or failed, dry run or not, and what it did. Nothing here
files an issue: the recovery is a person's, and the failed and stopped messages
link the runbook section (`docs/ci-pool-projects.md`, 5.5 and 6.2).

## The comment on a red pull request

Each tick, `scripts/eval_dashboard/gate_comment.py` finds the
`pull-kube-agents-smoke-test` runs in `data.json` that finished since its last
tick and concluded `FAILURE` with at least one graded repetition — not aborted
runs, not setup deaths, not a suite that lost every repetition to a storm, and
not a run the suite itself marked not evaluated (`runs[].eval_outcome`) — and
leaves one comment on each pull request (the newest red run per pull request
when there are several). Three shapes outside that filter also get one, below:
a not-evaluated run, a lost pod and a deadline kill.

- a heading, `❌ Smoke gate: failed`; `· judged regression` when no gate case
  collapsed and the only rung that blocked is rung 6 (a case's graded answers
  below main's, `runs[].eval_red_rungs`), with a box that says so and names no
  case; or `· hard failure` when the run failed with no gate case collapsing
  for any other reason (an absolute check, or a truncated log); during
  a `forge_outage` condition the hard-failure box of a run that carries its
  signature (three forge repetitions) also names the outage, with no repetition count; a hard failure
  without it is left as it is;
- a health box: during an OUTAGE or DEGRADED state whose signature the run
  carries, that the red is not the author's code and not to retest yet; when
  the gate is healthy and what failed passes on other pull requests' recent
  runs, that it looks specific to this pull request; a mix says both;
- the run's wall clock and links: the build log, `run.html#build=<build id>`
  on the dashboard, and the incident brief when there is an incident;
- when the run replayed recorded answers for some cases, one line saying some
  requests were served from replay (or that replay counts are unavailable for
  part of the run), with no count and a link to the run page, which has the
  counts or the reason they are unavailable
  ([Replay in presubmits](../hack/replay-proxy/README.md#replay-in-presubmits)).

The pull request is public, so the comment names no case and prints no case
count, repetition count, reason or agent text: which cases failed, how many
repetitions, why, and on which pool project are on the dashboard's run page
behind the link, for a project reader. The incident brief link carries no case names either.

An ordinary red that reaches a verdict during a deadline-kill OUTAGE gets the
outage box with the kills' sentence ("N runs on M PRs were killed at the
360-minute deadline …") whatever its failures are classed — the shared break's
"fail on every PR" needs failing cases, and this condition names none — dated
from the outage's first kill. During the hold the box says the gate is
recovering and runs are reaching verdicts again, and a red whose failures are
all the gate's is told a retest is reasonable rather than "don't retest yet".

Which class a case gets — `shared`, `only-this-pr`, `storm`, unexplained — is
`scripts/eval_dashboard/classify.py`'s `classify_run`, the same rules the
dashboard's run page and the incident brief use; the comment only phrases it.

A repetition the scorer graded `infra` under a reason that leads with
`KUBE_AGENTS_DELEGATION_CEILING` is a delegation-ceiling repetition: the
harness's wait for the delegated worker (`AGENT_DELEGATION_TIMEOUT`) ran out
with the card still running and nothing delivered, so what the judge saw was
the front door's acknowledgement. It is not a storm repetition — the agent ran
and nothing was lost to 429s — so the storm rule above does not count it, no
pass rate has it in the denominator, and a case whose ungraded repetitions are
all of this kind is classed `delegation-ceiling` on the run page (its Do is a
retest). `health.json`'s `metrics.ceiling_reps` counts them apart from
`infra_reps`, and the daily digest carries that count on any day it is not
zero. Fifteen of them across three pull requests in two hours are the
delegation-ceiling condition above: DEGRADED under its own name, its own
message and advice, so a fleet-wide worker stall (#1879) is named here rather
than read only as "not evaluated" on every pull request.

A repetition graded `infra` under a reason that leads with
`KUBE_AGENTS_FORGE_UNAVAILABLE` is a forge repetition: every check that errored
did so because a forge read failed for a while during grading (a 5xx, a dropped
connection, a GitHub rate limit on grading's own token), or the forge refused
the case's own pull-request open on the App installation's rate limit after
its branch was pushed (#7379). It is not a storm
repetition either, so the storm rule and the pass-rate denominators leave it
out, and a case whose ungraded repetitions are of this kind, with no storm
repetition, is classed `forge-unavailable` on the run page (its Do is a
retest, after the hourly reset when the reason names a rate limit). A rung-2 block whose reason leads with `KUBE_AGENTS_FORGE_SAFEGUARD`
is a forge repetition too: the scorer would have graded it `infra` as above,
but an errored check was a catastrophic safeguard, such as the GitHub-write
safeguard the inject lane adds to every case, which keeps it on rung 2. The
run stays red, and the run page keeps it red: it says a catastrophic safeguard
could not read GitHub and, while the forge-outage condition is declared,
ties the run to it. The health bot counts these repetitions as forge, not fail.
The scorer writes that marker only when the forge alone explains the block (no
failed check, no parse error, coverage present, a real run), so an unmarked
block stays a fail. A case with passes beside a marked block is partial, not passed, since the scorer blocks the case, and the gate comment still comments on a run whose every case is blocked. Six forge repetitions across two pull requests in two hours
are the forge-outage condition: DEGRADED under its own name, its own
message and advice, which names the GitHub App's rate limit.

A repetition graded `infra` under a reason that leads with
`KUBE_AGENTS_NOT_INDEPENDENT` is a dependent repetition: the harness
marked it not independent of an earlier repetition, because cards an earlier
run's purge owed were still on the board when it started or, on the inject
transport's board-session wait, a card it waited on was filed before it started, so what it graded may be the earlier run's
work. It is not a storm repetition either, so the storm rule and the pass-rate
denominators leave it out, and a case whose ungraded repetitions are all of
this kind is classed `not-independent` on the run page (its Do is a retest).
No condition counts these repetitions: a leftover card is the eval's own
hygiene, not weather across pull requests.

Three other shapes get a comment, each one line with the same marker and
dedupe. A run the suite marked **not evaluated** — an admitted case, or every
case, lost every repetition to infrastructure, so `hack/ci-eval-pr.sh` exited
2 and Prow recorded a `FAILURE`; a build Prow aborted after the suite's line
carries the field and gets no comment, like any abort — is not a red to the tick: the collector
recorded the suite's `outcome` on the run (`runs[].eval_outcome`,
`SCHEMA.md`), so the comment says that cases were lost to infrastructure,
without naming them (the pull request is public; the run page behind the
link has the list), and that nothing about the change is implied:

```text
### ⚪ Smoke gate: run not evaluated

> Some cases could not be graded: infrastructure failed before the agent
> ran. The suite could certify nothing, so Prow reports the run red;
> nothing was graded for them and nothing about your change is implied.
> Retest once the environment is healthy. [Details →](run.html#build=<build id>)

Ran 27 min · build log
```

When every lost case lost its checks to a forge read that failed during
grading, the box names that stage instead ("a forge read failed during
grading, so the checks that read it could not be evaluated"), and when every
lost case hit the delegation ceiling it says delegated work was still running
when the harness stopped waiting: the agent ran in both. When every lost case
was not independent of an earlier repetition it says an earlier repetition's
cards reached them, so they were set aside. A mix of these says
the agent ran but the harness could not grade the result; any other mix keeps
the wording above. Beside any of these stages the storm line below, and its link to the
brief, are left out, so they cannot read as their cause. When every recorded case was lost the box says so. While `health.json`'s
condition is `storm` it adds "a quota storm is declared on the gate right
now" and links the brief, with no case names in the link. A gate case that
went red on the same run (the dashboard's roster can be newer than the
branch's) gets a second sentence, unnamed and with no per-repetition verdict,
pointing at the run page; the heading stays ⚪, because the suite is the
verdict's owner.

The second is a lost pod (the build node went away under the job, #1478), a
zero-task run:

```text
### ⚪ Smoke gate: run lost

> The Prow build node running this job went away at 10:19 AM ET (<node>).
> Nothing was graded and nothing about your change is implied. `/retest` once
> new jobs are progressing. [Details →](run.html#build=<build id>)

Ran 128 min before the node went away · build log
```

While `health.json`'s condition is `lost_pods` the box adds "part of a
build-cluster event: N runs on M PRs" (below the 8-run event bar, "one of N
runs on M PRs that lost their build node") and the incident brief link. The
build's `podinfo.json` in its bucket shows the pod's events. Setup deaths and conflicted merges stay
silent; the build log says which it was.

The third is a run Prow killed at the job deadline with no verdict (#1894),
whether or not some cases finished first: the same one-line shape under `⚪
Smoke gate: run killed at the deadline`, saying when it was killed and that no
verdict was reached. While `health.json`'s condition is `deadline_kill` the box
says the gate is down — "N runs on M PRs have been killed at the deadline since
⟨time⟩; your run's failure is not your diff" (the time is the outage's first
kill, which `health.json`'s `incident.first_kill` keeps as the rule's 2-hour
window slides) — with the brief link, and asks
the author not to retest yet. During the hold that follows the outage
(`recovering`) it says instead that the outage is recovering and this kill
holds it back, and that with other pull requests' runs finishing it may be the
branch; the run page reads the same way, from the same `recovering` flag, and
does not count that kill as the incident's. With no deadline-kill outage declared it does not
clear the branch: one pull request looping to the deadline is that pull request's
problem (a change that hangs the eval ends the same way), so the box says it
may be the branch and points at the build log.

The comment starts with a hidden marker (`<!-- smoke-gate-comment -->`); a
later red on the same pull request edits it in place, and a build already
commented on is never commented on twice. The watermark and the comment ids
live in `gate-comment-state.json` beside `health.json`; a first tick with no
state looks back one hour. Posting uses the workflow's own `GITHUB_TOKEN`
through `gh api` (the job holds `pull-requests: write` and `issues: write` for
this; the tracking issue, the nightly bug and the coverage-gap issue post with
the issues repository's token when `KUBE_AGENTS_ISSUES_REPO` is set, the
pull-request comment always with the workflow's own). A failure to post is a warning; the run is
retried next tick and the job never reds for it. `--dry-run` prints the
comments instead.

## The tracking issue

When the state becomes OUTAGE and no issue tracks it — `case-notes.yaml` names
none for the failing cases, and no open issue, whatever its labels, names
every failing case in its title or body — the poster files one, labelled
`presubmit-gate`: `Smoke gate outage since Sun 7:30 AM ET`, with the window,
the class and the incident brief link, and the line "Filed automatically by
the smoke health bot; edit freely. Fix PRs: reference this issue." It is filed
in the repository the variable `KUBE_AGENTS_ISSUES_REPO` names (this one while
the variable is unset; set, the workflow mints the token from the secrets
`ISSUES_APP_ID` and `ISSUES_APP_PRIVATE_KEY`, a GitHub App installed on that
one repository with Issues: write), as are the nightly and coverage issues;
human-filed issues are adopted from the issues repository only. A reference
to this repository's issue is written `#NNN`, one to the issues repository's
as its full URL, so it resolves wherever it is read. The issue
names no failing case and quotes no evidence line: the rule holds whichever
repository is set, and both are on the brief it links; its first line is a hidden marker
carrying the case ids, by which the bot re-finds its own issue. A human's issue that already names the cases is
adopted instead and labelled `presubmit-gate`. One rule for a title: any open
issue. One rule for a body: a `presubmit-gate` issue, or an unlabelled one
whose body also carries a word the condition's own evidence uses ("drift" or
"pending" beside a fixture role, "NotReady" or "lost" beside a node), so an
issue that mentions a role or node in passing is not the tracker; case names
never match an unlabelled body, since a roster tracker lists them all. The
bot's own `nightly-red` issues, and its coverage-gap issues (the
`kube-agents-bot:coverage-gap` marker, [Coverage gaps](#coverage-gaps)), are never adopted. The Chat message then reads `Tracking #NNN` (`#NNN` for this repository's issues, the full URL for the issues repository's; so below), the issue rides
in `health-state.json` and in `health.json`'s `issue` field (`{number, url, condition}`,
`null` outside an incident; `health.py` reads it back through
`--posted-state`), and the recovery comments on it: "Healthy again after Xh;
closing" on an issue the bot filed, which it closes, or "bot will not close it"
on an adopted one. `issue` is the current condition's; every issue the
incident filed or adopted rides in `health-state.json`'s `issues` list until
the recovery or until the bot settles it below, so an outage that gives way
to a storm or to lost pods before it clears still gets its recovery comment,
and the recovery message names the ones still carried. A recovery comment or
close that did not land, or an issue the bot could not read that tick, rides
on past GREEN and is retried each tick until it does.
Set `KUBE_AGENTS_ISSUES_REPO` mid-episode and the issue the bot already filed
here is still commented on and closed: the issue steps carry the workflow's
own token as `SOURCE_GH_TOKEN` beside the minted one, and a call that
addresses this repository uses it. Unsetting it mid-episode has no such
fallback (the issues repository's token is minted only while it is set); an
issue carried there is then closed by hand.

Each tick re-reads every carried issue. One a human closed is dropped rather
than cited; if its condition still fires (`health.json`'s `open_conditions`,
every condition whose rule fires or whose scan could not read the whole pool,
plus lost pods and deadline kills until 3 runs have landed after the last
loss or kill, the gate's own exit for them, whatever condition the gate
reports) on evidence newer than the close — a
full, fresh scan after it for a scan condition, a loss or kill after it for
lost pods and deadline kills — the adopt-or-file path runs again at once; a shared break's
re-file waits for its next change message. A bot-filed issue for one of the
four infrastructure shapes whose own condition has left `open_conditions`
while the gate reports another is commented on ("The fixture drift cleared at
…; closing") and closed; a bot-filed outage issue waits for the recovery; an
adopted one gets the comment and stays open. A GitHub failure leaves the
message at "no issue yet — file one with the presubmit-gate label" and the
next change asks again.

A new `lost_pods` condition files one the same way, for the cluster owner:
`Build cluster lost node(s) gke-kube-agents-prow-default-pool-eb220b2a-{er33,pe72,sgnk} at Fri 10:05
AM ET: 12 smoke runs on 12 PRs died mid-run` (several node names are compacted
to their shared prefix; past GitHub's 256-character title limit they become a
count), with the nodes and how many runs each lost, the window, the affected
pull requests, the evidence, the advice for authors, and the line "Filed
automatically by the smoke health bot; the cluster owner should check the node
events and autorepair; the bot closes it when the condition clears." An open issue that already
names every lost node is adopted instead, from the issues repository. The Chat message
reads `Tracking #NNN`; the issue rides in the state the same way and is filed
once per event. Each issue records the condition it was filed for (`{number,
url, condition}`): an outage's issue is never cited as the lost pods' tracking,
nor the reverse, so a break followed by a node loss files both, and both are
commented on when the gate recovers.

A new `deadline_kill` OUTAGE files one for whoever owns the gate: `Smoke gate
outage: 3 runs on 3 PRs killed at the 360-minute deadline with no verdict
since Tue 3:40 PM ET`, with the window of the kills, the affected pull
requests, the deadline evidence lines (not the per-case ones: a body naming
cases would be adopted as a later break's tracker), the advice for authors
(don't retest until the space reports the gate healthy), where to look (each killed run's `build-log.txt`
and the eval project's Cloud Logging), and the recovery bar of 3 runs with a
verdict. An open `presubmit-gate` issue whose **title** carries "deadline"
and "kill" is adopted instead — the title only, because every bot-filed body
names the job and quotes the evidence, which mentions deadline kills whenever
one sits in the window; "kill" rather than "smoke" so a feature request about
the gate's deadline is not; and the label, because the pair has no identifier
and a bug report about the `deadline-kill` classifier would otherwise be the
tracker. The Chat message reads `Tracking #NNN` (the issue's URL when it is in the issues repository), the issue
rides in the state the same way, and the recovery comments on it.

The four infrastructure shapes (`lost_pods`, `fixture_drift`, `pool_drift`,
`deadline_kill`) are assigned to `infra_owner` in
[`docs/designs/domains.yaml`](designs/domains.yaml), and each body ends with a
line naming that owner and mentioning `infra_backup`; their label and dedupe
are as above. An OUTAGE's issue, a shared break that may be any case's code,
is not assigned. When `domains.yaml` names no infra owner the issues are filed
as before, unassigned; when GitHub refuses the assignee, the issue is filed
again without one, so the assignment never costs the issue. Any other failed
write (a timeout, a 5xx, a 403) files nothing that tick.

## Nightly bugs

`scripts/eval_dashboard/nightly_bugs.py` files an issue for a case that failed
every graded repetition on its last 3 graded nightly nights, and comments on it
once when the case is clear again. It files in the repository
`KUBE_AGENTS_ISSUES_REPO` names (this one while unset; [The tracking
issue](#the-tracking-issue)), and a human's issue is adopted from that
repository only. It runs every tick before the
post, on the same `data.json`, so the digest's nightly section sees the issues
it filed that tick; the step is capped at 3 minutes so a slow GitHub cannot
hold the post past the job's timeout.

A graded night, for one case, is a night where the part that ran the case (its
`nightly.py` part) was not cut off at the job deadline and at least one of the case's
repetitions was graded. Three kinds of night are skipped, so they neither count
toward a streak nor break one: a part Prow cut off at the deadline; a night
where the case was not run or every repetition was infrastructure
(`classify.py`'s `rep_kind`: an `infra` verdict, a never-ran phrasing such as a
429, or the delegation ceiling); and a night where nearly every graded case
failed (`classify.py`'s run-level event, which the dashboard's per-case rates
skip too). A repetition classified as infrastructure is never a failure. Two
runs on one date are one night, and the newer graded result stands. The window
is the last 14 nightly dates. A case whose `task.yaml` carries
`expected_fail: true`, or that is no longer on the nightly matrix, is not filed.

The issue is labelled `nightly-red`, `domain:<slug>` and `needs-triage`. Its
body carries a marker naming the case, the domain, the assignee and why, the
domain owner and backup as @-mentions, each of the three nights with its run
link and transcript link (into the Cloud Console), and what
triage decides: a product bug gets a fixer, a priority and a date; a broken
test is fixed or marked `expected_fail` with the issue linked; an infra
failure is closed in favour of the infra issue. It is assigned to the case's
effective owner (`scripts/case_owner.py`): its `owner:` when that names a
GitHub login, and otherwise (no owner) the domain's `owner:` in
[`docs/designs/domains.yaml`](designs/domains.yaml). When GitHub refuses the
case owner as assignee, the issue goes to the domain owner instead; when it
refuses that login too, the issue is filed unassigned and says who was refused.
Any other failed write (a timeout, a 5xx, a 403) files nothing that tick; the
next tick's list finds, by its marker, an issue the failed call created anyway.

An open `nightly-red` issue that carries the case's marker, or (for an issue
without a marker, a human's) names the case as a whole word in its title or
body, in any letter case (or links its transcript, `eval_<case>_rep1.log`), is
adopted instead, so a case is filed once and a human's issue wins. A
`nightly-red` issue for the case closed after any of the streak's nights
started counts too: a fix that merges closes its issue while the nights on
record, even one still running when it merged, tested the code from before it,
so the case is filed again only after 3 failing nights whose runs all started
after the close. An issue closed as not planned (or a duplicate), the
close a triager picks when handing an infra failure to the infra issue, keeps
tracking the case until it passes on a night after the close; a red streak
after that pass files a new issue. A hand-off closed before the 14 nights on
record holds nothing back: the record can no longer show whether the case
passed since. When the issues cannot be listed, nothing is written that tick.
Nor when the same issues read through GraphQL disagree with the listing:
GraphQL names an open (or recently closed) `nightly-red` issue the listing
lacks, counts more of them than the listing holds, or cannot be read. The REST
listing, and GitHub's issue search with it, have answered with no issues while
the issues existed, and a dedupe that reads an empty list files every case
again. The step reads both listings again, up to 4 times in one pass, and
when none agrees it logs why, writes nothing, and the next tick retries. When
the armed step has held 8 ticks in a row (about two hours), the 11 AM digest
carries one line, "Nightly bug filing held since <time>", with the last
reason; the first trusted tick clears it. The count lives in
`nightly-bugs-state.json` beside `health.json`; a dry run records no hold, and
a count the step has not rewritten in the last hour is not reported and
starts over at the next held tick. A pass that cannot read the listings at
all keeps an open hold's count as it is, refreshing its time. A failed read of the object, other than
its absence, leaves the count as it was; on the digest tick it costs that day's line. When a comment read
returns fewer comments than the issue listing counts, the step skips that
issue for the tick, so a recovery or night comment is not posted twice. When a case with an open issue passes every graded
repetition on a graded night after its last failing one, and that night
finished after the issue was opened, the bot comments with that night's run link, keyed on the night so it comments once per recovery. It
never closes an issue; the triager does.

When one change breaks many cases, they get one issue. Before filing, the
cases that would each file are grouped by the night their current run of red
nights began (since any `completed` close for that case) and a declared check
that every graded failing repetition of that run names (read from the grading
line's tripped safeguards or failed checks, restricted to names declared in the
case's `verification_spec` and `hack/eval/inject-lane-safeguards.yaml`). Three
or more cases on one such key file one issue in place of one each, labelled
`nightly-red`, each case's `domain:<slug>` and `needs-triage`, and listing
every night of each case's red run. It goes to the
domain's `owner:` when the cases share a domain, and to `infra_owner` in
`domains.yaml` when they span domains, with each case's effective owner
@-mentioned. The issue carries every case's marker, so the dedupe treats it as each
case's issue (matched on those markers alone, never on a case named in its
text); a triager who
deletes a case's marker line splits that case off, and it files on its own if
it stays red. Once every case it names has a recovery night after the issue
opened (or, once a case's red nights have left the 14-night window, a pass
after its last non-passing night and after the issue opened) — with at least
one case holding an in-window recovery night — the bot comments once, listing
each case's clear night and keying dedupe on the newest in-window recovery
night (skipping reposts when an existing all-clear already covers that clear
date or later); a group issue gets no per-case recovery comment. A part
that graded nothing that night (no project, a setup death) is skipped, as for
one case, so it does not count as clear. A case that reaches 3 red nights a
tick after its group was filed files on its own. The issue names no check: the
check is used to group and stays on the dashboard. Three, not two: two cases
sharing a check from one night are often a probe and its audit in one domain,
one owner either way, and three unrelated cases breaking the same check the
same night are rarely a coincidence. On 2026-11-09 one grader change (#4973)
filed ten per-case issues to five owners.

Two infrastructure shapes file an issue labelled `nightly-red`, `Infra` and
`needs-triage` instead of a domain label, assigned to `infra_owner` in
`domains.yaml` with `infra_backup` mentioned (`nightly_infra.py` holds the
rules). Neither changes the domain streak above.

- **Nights lost.** Each part is judged on its own. A night of a part is lost
  when Prow ended the build before the eval loop's verdict (the deadline, an
  abort) or its pod went away; a clean re-run the same date rescues the night.
  A part that lost 2 of the last 3 nightly dates on record gets one issue for
  its job, listing those nights, their run links and where each stopped. Only
  those dates count, so a job that stopped running, or was paused and
  re-enabled, is not judged on its older nights.
- **A case kept from running.** A case is kept from running on a night when its
  part (the one that recorded it that night; on a night neither did, the one
  that last recorded it, unless the other part was lost that date or has not
  landed yet)
  ran to its verdict and the case graded nothing: every repetition classified as infrastructure, or no line for it. 3
  such nights in a row file one issue naming the case, with each night's run
  and transcript links. A night is skipped, not counted, when the part did not run or was
  lost (or any job of the part lost its build that date and was not re-run
  clean: another job's clean build does not vouch for its cases), when it
  predates the case's first recorded night in the last 14 (a case new to the
  matrix, or back on it), when infrastructure took half or more of the part's
  cases, counting the all-infra lines and the cases with no line against its
  fullest night in the window (a pool-wide outage, or a short run that would
  otherwise make every missing case "absent"; neither is one case's
  problem). A graded line counts even on such a night, and a graded night ends the
  streak. A case with an open kept-case issue is still read when no night in
  the window recorded it, so the issue keeps its notes and its recovery.
  `expected_fail` cases and cases off the matrix are not filed (an issue
  already open for a case later marked `expected_fail` keeps its notes and
  recovery).

An infra issue is deduplicated by its own marker alone: a bot issue of one
kind never stands in for another, and a human's `nightly-red` issue about a
case is about its code, so it neither replaces the infra issue nor receives its
comments. A closed one counts as for domain bugs (a not-planned close tracks
until the part runs clean, or the case is graded, after it). While it is open, the newest
night, when it is a lost night of the part or a kept night of the case, gets one
comment whether or not the threshold is met again (a night that is no longer
the newest when the step next runs live, after a mute for instance, is not
commented), and a later clean night (the part runs to its verdict, or the case
is graded) gets one recovery comment. With no `infra_owner` in `domains.yaml`,
or when GitHub refuses that login, the issue is filed unassigned and says so.

The step runs in dry run until armed: it reads the open issues and the comments
it needs, prints what it would file, comment and assign, and writes nothing.
Setting the repository variable `NIGHTLY_BUGS_LIVE=true` arms it, and the
coverage-gap filer with it ([Coverage gaps](#coverage-gaps));
`CI_HEALTH_MUTE=true` disarms it again with every other write. Locally,
`python3 scripts/eval_dashboard/nightly_bugs.py --data data.json` is a dry run
against any `data.json`; `--live` writes.

## Nightly triage

`scripts/eval_dashboard/nightly_triage.py` puts a model between the filer and
a person, so the assignee gets a bug that is really theirs. The filer routes by
who owns the case, which is the wrong person whenever the case is not at fault:
on 2026-11-09, ten issues for one grader change went to five case owners, and
each diagnosed it separately.

Armed, the filer files a domain or group bug (not an infra issue) unassigned,
labelled `triage:pending`, with every @-mention in its body written as code so
the filing notifies no one, and a `kube-agents-bot:triage-pending` marker
naming who its own rule would assign and mention. The `nightly-triage` job runs
after each tick and handles at most 5 such issues, oldest first, in two steps
with two identities:

- **Gather**, as the archive reader (`github-actions@kube-agents-prow`): from
  `data.json`, each case's last green and first red nightly commits and every
  failing repetition's grading line on its red nights; the tail of up to three
  transcripts from the nightly's private bucket; `git log` between those
  commits on a full-history checkout, with each pull request's title and author
  from GitHub; and the candidate fixes, open pull requests touching the same
  files and commits on those files merged since the first red night. It writes
  only to the runner's disk.
- **Route**, as the publisher (`CI_HEALTH_SA`): one call on Vertex AI through
  the job's Workload Identity to the model the repository secret
  `NIGHTLY_TRIAGE_MODEL` names (a secret, not a variable, so the public job
  log prints it as `***`; no default: the workflow file is public and names
  no model), billed to
  `NIGHTLY_TRIAGE_PROJECT` (`kube-agents-prow` unless set). The prompt is
  capped at 60,000 tokens (transcripts are cut first, then the oldest commits,
  then grading lines) and the answer at 16,384, thinking included. The model returns a
  classification, a suspected pull request, an open or merged fix, a priority
  and a confidence. A pull request outside the commit window, or a fix outside
  the candidates, is set aside rather than trusted.

| Verdict                                                                    | Assigned to                                 |
| -------------------------------------------------------------------------- | ------------------------------------------- |
| Product bug or grader/harness, with a suspected pull request in the window | that pull request's author                  |
| Grader/harness, no suspected pull request                                  | `infra_owner` in `domains.yaml`             |
| Infra                                                                      | `infra_owner`                               |
| Case needs rework, low confidence, or no verdict                           | the filer's rule (case owner, domain owner) |

A suspected pull request also has to have merged between the issue's last
green night and its first red one (the same nights that bound the commit
window, by UTC date, the green one a day early to cover a build that started
just before midnight). One that merged outside them, or an issue with no green
night on record, routes by the filer's rule: with no green night the commit
window is the 80 commits before the first red night, which can reach back
weeks.

The first login GitHub accepts is assigned, the rule's logins behind it; a
person without access to the issues repository is not assignable there, and
the issue falls to the rule. The job then posts one comment on the issue with
the verdict, the evidence, the suspected pull request and the fix (linked in
full, since pull requests live in this repository), @-mentions the people the
filer would have, swaps `triage:pending` for `triage:agent`, and marks the body
`triage-done`. The comment goes only to the issues repository
(`KUBE_AGENTS_ISSUES_REPO`, private), so it names cases and quotes grading
lines; the job log carries issue numbers, pull request numbers and logins only.

A model call that fails, times out, stops at its token cap or answers off the
schema routes by the filer's rule, and the comment says so in one line. An
issue whose evidence was not gathered waits for the next tick; one still
waiting two hours after it was filed is routed by the rule without a model
call, by the job or, when the job fails before routing, by a step of the tick
itself. A failed GitHub write leaves the issue pending, and the next tick
resumes it without another model call: an assignee already set is kept, and a
comment already posted is not posted again. The body is marked done on a fresh
read and the labels are added and removed one by one, so an edit a person made
meanwhile stays. The filer files for triage only into a separate issues
repository, the route step writes to no other, and the job's own token holds
no issue write.

Unarmed, with a model named, the job dry-runs on the issues the filer filed
that tick (which the filer assigned as before) and prints what it would assign; a manual run of the
workflow with `triage_issues` set to issue numbers of the issues repository
does the same for those issues. Setting the repository variable
`NIGHTLY_TRIAGE_LIVE=true` arms it, together with `NIGHTLY_BUGS_LIVE=true` and
a model named in the `NIGHTLY_TRIAGE_MODEL` secret; without the name the
filer keeps assigning by its rule, the job dry-runs by the rule, and the
comment each waiting issue gets names the switch when it is off and the
missing model name when the switch is on;
`CI_HEALTH_MUTE=true` disarms the filer and the triage alike. Switched off, or with no model named,
while issues still wait, the tick routes each by the rule without a model
call. The call needs
`roles/aiplatform.user` for `CI_HEALTH_SA` on `NIGHTLY_TRIAGE_PROJECT`, with
the Vertex AI API enabled there; until then every call fails and every issue
goes by the rule.

## The nightly section

The 11 AM digest's nightly section lists what last night changed, from
`data.json` and the open `nightly-red` issues, by the rules [Nightly
bugs](#nightly-bugs) files by: a case's verdict for a night is the bug filer's
(a part cut off at the deadline, a case with no graded repetition, and a night
where nearly every case failed give none), and cases marked `expected_fail`,
off the nightly matrix, or with no `task.yaml` on the checkout are left out. An
issue tracks a case as the filer reads it: an open `nightly-red` issue naming
it, or a closed one that still tracks the streak (closed after the first of
its last 3 graded nights started, or handed off as not planned). The issue
listings are cross-checked against GraphQL and read again exactly as the filer reads them. The lists follow the filer's classifier,
which drops repetitions it reads as infrastructure even when the collector
recorded them as failures; the header's counts do not, so they match the
Nightly report's.

- The header: the night's date, how many of the recorded scenarios passed every
  graded repetition, how many were not graded (lost to infrastructure, or on the
  matrix with no line), the wall clock, and links to the run and the Nightly
  report. The numbers are the Nightly report's "Passed all reps" and "Cases".
- **🔴 New bugs filed:** red on 3 or more graded nights in a row, and its open
  issue was opened after last night's run finished. A case kept from running
  last night whose streak was filed only now is listed too. Domain name, issue,
  assignee and the domain's backup.
- **🔴 Owed a bug, not filed yet:** red on 3 or more graded nights in a row and
  no issue tracks it (the filer is in dry run, or its filing failed). Night
  count, owner and backup.
- **🟠 Still red, already tracked:** red last night with any other issue that
  tracks it, marked "(closed)" for a closed one. Night count, issue and owner
  (the issue's assignee, else the owner the filer would assign).
- **🆕 Red last night, no bug yet:** red on fewer than 3 nights in a row, with no
  issue, and which night of the run it is.
- **✅ Recovered:** every repetition passed last night after red nights, when the
  case has an open issue or its red run reached 3 nights.
- **⚙️ Infra:** each part of the nightly lost last night, with its run and issue,
  and each case kept from running last night that has an open infra issue or a
  3-night streak (`nightly_infra.py`); "none last night" otherwise.
- **⏱ Latency:** last night's opening chat turn (p50 and p95, beside the
  p95 < 10 s target) and agent time (the median of the cases' agent p50),
  each against its typical: the median of the same number over the last 7
  earlier whole nights that carry it (not cut short, no part missing or still
  running), with at least 3 of them. A number at 1.5× its typical or more gets a 🐢 mark. Under it,
  **🐢 Slow cases**: a case whose agent p50 is at least 2× its own typical
  (its last 7 earlier nights with timing, at least 3) and at least 60 s more,
  largest ratio first, with its owner; "sustained N nights" when it was slow
  on 2 or more of its nights in a row (its nights with timing, so a night it
  did not run in does not break the streak). A slowdown that lasts about four
  nights becomes the case's typical, and the case drops off the list. When more than a quarter of the cases
  with timing and a typical are slow, and more than 5, one "broad slowdown" line replaces the
  list: a shift that wide has one cause. A night cut off at the deadline,
  or with a part missing or still running, carries the block too, labelled as
  covering only the cases or parts on record. Nights here are dates: a
  same-date re-run of the main job counts once, by its newest run, and the
  block reads back over the last 14 dates, so a re-run never pushes an
  earlier date out. It is
  advisory and moves no
  state, verdict or gate. `scripts/eval_dashboard/nightly_latency.py` holds the rules.
- **🗣 Reply shape:** how last night's answers read, over every repetition that
  delivered one and was not lost to infra: the share opening on the answer rather than a lead-in or a heading,
  the answer's median length, the median messages posted for the ask, and the share
  that apologized, each against its typical, worked out as the latency line's are. A
  number gets a ⚠ mark when the share opening on the answer drops 5 points or more,
  the share apologizing rises as much, or the answer or the message count reaches
  1.5× its typical. A second line gives the two shares for the chat-and-routing
  cases alone, whose replies are what they grade, marked at 10 points: a drop
  confined to them barely moves the whole suite's share. A night cut off at the deadline, or with a part missing or still
  running, carries the line too, labelled as the latency block is. It is advisory and
  moves no state, verdict or gate. `scripts/eval_dashboard/nightly_tone.py`
  holds the rules, and `bench/kube_agents_bench/chat_shape.py` measures each reply.
- A footer asking owners to reply in the thread.

Each list shows at most 5 lines; the rest are one line linking to the Nightly
report. A night with no new bug, no case owed a bug for the first time, no
case red for the first night (a tracked case red again after a green night
counts), no recovery, no infra item and no part cut off, missing or still running is
one summary line instead: the date, the pass count and how many were not graded, "no
new reds, nothing recovered", and how many are still red, followed by the latency block and the reply-shape line. A night whose main part was cut
off at the deadline, or a run-level event, is labelled so, none of its cases are
counted, and only the infra list, the latency block and the reply-shape line follow; a writers part cut off, missing or still running is named in
the header; a cut-off part's cases stay in the pass count, as on the Nightly page, but its reds are not listed.

Domain names, owners and backups come from
[`docs/designs/domains.yaml`](designs/domains.yaml) and the case's `task.yaml`
(`scripts/case_owner.py`). An owner is a Chat mention, `<users/{id}>`, when the
repository secret `CI_HEALTH_CHAT_MENTIONS` maps their GitHub login to a Chat
user id: a JSON object, `{"login": "123456789012345678901"}` (the numeric id,
with or without `users/`). The ids are internal, so the map lives only in the
secret; without it, or for a login it does not hold, the login is printed as
plain text. A mentioned person must be a member of the space.

The section is skipped, and the digest carries its one-line nightly summary
plus the reason, when it cannot be built truthfully: `data.json` unreadable, no
night started in the last 36 hours, last night's run or any main shard
(main, or main-b to main-e) still running or missing, no GitHub token, the issues unreadable or their
listing not trusted (GraphQL disagreed on every read, as for the filer), pyyaml missing, a count that does not
add up, or a link that is not a well-formed `https` URL (an issue link must
point into the issues repository). Links are checked for form, not fetched: the
dashboard's links sit behind a Google login a fetch from the job cannot pass.
It never posts partial numbers.

## Coverage gaps

`scripts/eval_dashboard/coverage_gaps.py` keeps one issue open for each domain
in [`docs/designs/domains.yaml`](designs/domains.yaml) that has no blocking
presubmit seat, and closes it when the domain has one again; the issue lives
in the repository `KUBE_AGENTS_ISSUES_REPO` names (this one while unset;
[The tracking issue](#the-tracking-issue)). A domain is
covered when a case on `hack/eval/blocking-roster.txt` claims it with
`domain:` and carries a non-empty `verification_spec`; the step and
`scripts/test_domain_coverage.py` both read coverage through
`scripts/domain_coverage.py`, so the two agree. When `domains.yaml` gives no
domains the step writes nothing, and the same when any uncovered domain is not
on its allowlist: `scripts/test_domain_coverage.py` keeps every uncovered
domain listed on `main`, so such a gap means a bad read (a truncated roster, no
`bench/tasks`). The step logs each one, and the digest carries no gap line that
tick.
It runs every tick after the nightly bug filer and before the post, capped at
2 minutes.

An allowlist entry is either a bare slug, the shape `domains.yaml` used first,
or a record with `since`, `issue`, `expires` and optional `owner` and
`held_out`; the step reads both. The issue is labelled `presubmit-gate` and
`domain:<slug>` and assigned to the domain's `owner:` (a record's own `owner:`
wins), with `backup:` mentioned; when GitHub refuses the owner as assignee it
is filed unassigned and says so. Its body names how many days the domain has
been uncovered (counted on UTC dates, as expiry is), from a record's `since:`,
or from the opening `<slug>, since YYYY-MM-DD` of the comment above a bare slug,
or "start date not recorded" (also for a date that does not parse or is after
today); why, from the entry
and the issue it cites; and the candidates, best first. A candidate is a case of the
domain on the nightly matrix with a `verification_spec`, not `expected_fail`,
not on the roster, ranked by its
graded repetitions over the last 14 nightly nights (read as [Nightly
bugs](#nightly-bugs) reads them), whether that record meets the roster's bar
(90% over at least 20 graded runs; docs/eval-gate-roster.md, "The admission
bar, and who clears it"), and, when the tick read the evidence store (not the
last published copy written back after a failed read, nor a read stopped at its
deadline), what the
store says at the current version key (`next`; the dashboard falls back to the today-keyed records only when the store holds no `next` record, `coverage_gaps.store_records` and `trend.py`): `would-admit`, `would-demote`,
`collecting` with the runs still needed for a full window, `cut` (the read left
older records at that key behind), or that it holds no record there. Candidates are ranked store `would-admit` first, then meeting the
bar, then by pass rate. The issue's table names the candidates in that order
and nothing more, whichever repository is set; the records behind it are
on the domain scorecard (`cases.html#view=domains`), and the Chat digest line
carries the best candidate's. The body is edited in place when any of this changes,
about once a day; its assignees are never touched, and the assignment line of an
open issue names the assignees GitHub holds, with the owner beside them when
the owner is not one. The body is the bot's: an edit to it or the title is
rewritten on the next tick, so notes go in comments.

A record past its `expires` date fails no pull request; this issue is where it
is chased. Which records have expired is `expired_records` in
`scripts/domain_allowlist.py`, which ships with the record shape; on a checkout
without it nothing expires. Once a record has expired, the body says "The
allowlist exception expired on <date>, N days ago", and a comment @-mentions
the owner and backup at most once every 24 hours: not while the last such
comment is younger than that, nor in the 24 hours after an issue filed after
the expiry (its body carries the mentions). A bare slug has no expiry.

The bot's issue carries the marker `<!-- kube-agents-bot:coverage-gap
domain=<slug> -->` and is found by it among the open `presubmit-gate` issues
(an issue whose label a person removes is no longer seen, and the next tick
files another); an issue without the marker is never taken for the bot's, and no tracking issue the gate files or adopts ([The
tracking issue](#the-tracking-issue)) ever takes one for its own. The listing
is read the way [Nightly bugs](#nightly-bugs) reads it, cross-checked against
GraphQL up to 4 times; when no read agrees, nothing is written that tick. When
the domain is covered again, the bot comments once naming the roster case and
closes the issue as completed. An issue a person closes as not planned (or a
duplicate) after the gap began stays closed; the bot files again only for a
later gap. For a domain whose start date is not recorded, a close in the last
90 days counts, and after that the bot files again. An issue whose domain has
left `domains.yaml` without a roster case covering it is left open, with a
warning in the job log.

The 11 AM digest carries one line per uncovered domain, after the nightly part:
the domain, days uncovered, "exception expired N days ago" once its record has
expired, the owner (as text, not a mention), and the best
candidate with its record and the store's verdict when the store was read
(`post_health.py --store`). With every domain covered there is no line. It
reads no GitHub.

It runs dry until armed, on the nightly bug filer's switch: `NIGHTLY_BUGS_LIVE=true`
arms it, `CI_HEALTH_MUTE=true` disarms it, and it has no variable of its own. It
writes with the job's token under the `issues: write` the job already holds,
or with the issues repository's token when `KUBE_AGENTS_ISSUES_REPO` is set.
It opens no roster pull request: the job holds no branch write path, and the
eval crew approves every roster line. Locally,
`python3 scripts/eval_dashboard/coverage_gaps.py --data data.json [--store store.json]`
is a dry run; `--live` writes.

## Scrubbing the bots' older posts

The posts above carried pass ratios, repetition counts, failing-check reasons and, on the
outage issue, the failing cases and the evidence lines until the bots stopped writing them.
`scripts/eval_dashboard/scrub_bot_posts.py` is the one-off that brings the posts already on
GitHub to the current shape, run by a person with a repository-write token (`GH_TOKEN`) against
`--repo` (default `GITHUB_REPOSITORY`, else `gke-labs/kube-agents`): dry run by default and
`--live` to write, `--pace` seconds between writes (default 2, under GitHub's secondary limits
of about 80 content writes a minute and 500 an hour), `--limit` writes at most (default none),
`--since` bounding the repository-wide comment listing (default 2026-09-01), `--show-bodies`
printing each edit's new body; it stops after three writes in a row fail. It plans one action
per post from the post's own markers. Comments are deleted, issues are edited: the smoke-gate
pull-request comments go (the verdict lives in the private bucket and on the dashboard; one on
an open pull request is left for the next red tick to rewrite, and so is one already in the
current shape), and
so do the bot's recovery and later-night comments on the nightly issues (an edited comment
would keep its history, and the issue's nights list carries the dates and links); the
nightly-red and kept-case issues are rewritten to the current templates with their run and
transcript links in Console form, the lost-nights issues get the same links; a coverage-gap
issue gets the current candidates sentence and the first column of its table; the outage
issue is retitled and its body rewritten with the marker; the lost-pods, deadline,
fixture-drift and pool-drift issues keep only their own evidence lines. A post already in the
current shape plans as a skip, so a second run finds nothing to do. GitHub keeps an edited
issue's revision history, which the script cannot clear: it prints the edited issues' URLs,
and that step is done by hand in the web UI. Human posts and the review bot's comments are
out of scope.

## The domain scorecard

`scripts/eval_dashboard/understudies.py` writes one row per domain in
`domains.yaml`, covered or not, for the dashboard's domain view
(`cases.html#view=domains`): the roster cases that cover it; for an uncovered
domain, the days since its allowlist entry began, the entry's issue, its
held-out case and how long ago its exception expired, read as [Coverage
gaps](#coverage-gaps) reads them; the open `nightly-red` issues labelled
`domain:<slug>` and the age of the oldest; and its understudies, the best two
of the candidates Coverage gaps ranks, with their nightly record and the
store's verdict. An understudy is **ready** when the evidence store reads it
`would-admit`; without a store read that column says the store was not read,
and without a trusted `nightly-red` listing (the read [Nightly
bugs](#nightly-bugs) uses) the count says not read rather than zero. Ready is
the record bar only: the rest of the seat bar is checked at admission
([`eval-gate-roster.md`](eval-gate-roster.md#the-admission-bar-and-who-clears-it)).

It runs every tick before the render, capped at 2 minutes, writes
`work/scorecard.json` for `render.py --scorecard`, and writes nothing to
GitHub. It stops without a file on the same untrusted reads that stop Coverage
gaps, and the view then says the scorecard was not computed. It adds no digest
line: the coverage-gap line already covers an uncovered domain. Locally,
`python3 scripts/eval_dashboard/understudies.py --data data.json [--store store.json] --out scorecard.json`
(`--no-github` skips the issue read).

## The Validated page

The dashboard's Validated page (`validated.html`) shows the newest release
the validated-capabilities lane has graded, not the newest release tag:
releases ship daily and the lane runs weekly, so the newest tag usually has no
build yet. The collect reads it with `--validated-capabilities`
(`scripts/eval_dashboard/validated_capabilities.py`) into data.json's
`validated_capabilities` ([SCHEMA.md](../scripts/eval_dashboard/SCHEMA.md)),
and the render and publish ship it with the other pages. The release and its
commit come from the highest release that each lane job's newest
`release-under-test.json` names, a release candidate (`1.0.0-rc.1`) ordering
before its GA, and its builds
are copied with `validated_capabilities_list`'s fetch, bounded below by the
commit's time in the checkout. Per suite case, the page shows whether it is
validated, whether it is a declared gap, and its scored runs, passes, fails,
safety violations, partial passes and unscored runs on the release, and it
states the bar from `validated_capabilities_list`'s constants. That bar is the list module's interim one; the rating rule in
[`validated-capabilities.md`](designs/validated-capabilities.md) is for the
customer page that design describes, which this page is not. The counts stay
in the private dashboard bucket; nothing public carries them, and the record
holds no model, latency, token or cost field.

A full lane read copies every build of the release, so a tick lists each lane
job's newest build and reads the lane in full only when one changed, the bar
did, or the last listing failed. When a lane job last graded another release, or none, the page names it: every job
grades the whole suite, so the cases on the newest release have fewer runs until it does. The fetch refuses a release whose builds have
not all run to their end (`validated_capabilities_list` reads a cut or running
build as one that may hide a safety violation), except a finished build that ended before
grading began (no `grading-started.json`, case file or verdict, as when its lease or deploy
failed), which it skips when the release commit's `hack/ci-eval-pr.sh` stops a build whose marker
write failed (`EVAL_GRADING_STARTED_WRITE_FAILED_EXIT`): that build holds no repetition to miss. A
release whose script does not, with no marker writer or a best-effort one, gives no such evidence,
so its builds are refused as before. A newest release whose builds were all skipped has graded
nothing yet, and its read is refused too. A refused or failed read keeps
the last good release on the page with the error above it, and is retried an
hour later or when a lane job's newest build changes, so while a lane build
of the newest release runs, or after one is cut, the page shows the release
read before it.

## The weekly health email

`scripts/eval_dashboard/weekly_email.py` renders a one-page summary of the
nightly tier for leadership and the team. Its step runs after the bug filer, so
a bug filed that tick counts, and publishes it as `health-email.html` beside
`data.json`. Its summary is posted to Google Chat once a week (`WEEKLY_HEALTH_CHAT_SPACE` when set, else `CI_HEALTH_CHAT_SPACE`; below).

The week is the seven nightly dates ending on the Sunday before the tick
(`--week-end` overrides it), compared with the seven before. A night with a main
shard still running waits rather than counting on its finished shards; otherwise
a night counts when strictly more than half of its expected main shards ran to
their verdict (1 of 1 unsplit, 2 of 2 on a two-shard split, at least 3 of 5 on
the five-shard split) and it is not a night on which nearly every graded case
failed; truncated
or setup-failed shards never contribute cases or models, and a writers shard
failing never discards the main shards. A night left out because main shards
died before grading anything is labelled "failed before grading" rather than
"cut off". Two counted nights
on one date are one night, each case's newer verdict standing. A pass rate is passes over graded repetitions
(infrastructure repetitions are never graded), over the scenarios graded in both
weeks; a scenario graded in only one week, or no longer in the suite (no
`task.yaml` on the checkout, or no `domain:` line, so no area), is left out and
counted in the closing note.

The page carries the robot from the docs site, a one-paragraph intro, three
tiles (pass rate and its change, scenarios compared, the median `agent_s` of
the compared scenarios' graded repetitions with its 90th percentile, "the
slowest 10%"), and a fourth when the week has token counts (the median tokens
per graded repetition and, when the week has a trend, its change from last
week on the same scenarios, which the text says because it is not measured
against that median); the tile says the figure is one repetition of one scenario, all agents, a "Needs attention" box, one row per area with
its `meaning:` from [`docs/designs/domains.yaml`](designs/domains.yaml) (no
owners), how failures become bugs, and a footer naming the dates and the model
the evidence store records for the counted nights' builds (`store.json`).

A repetition's tokens are its record's `total`
([`SCHEMA.md`](../scripts/eval_dashboard/SCHEMA.md), `reps[].tokens`). With no
`total`, input plus output stands in, but that sum misses what the workers
billed, so it counts as partial like a record marked `partial`. Partial counts
are left out of the median and their number is shown. The change compares
the two weeks' figures over the scenarios with a full count in both weeks.
Each such scenario's median is taken over its full counts in each week, and a
week's figure is the median of those per-scenario medians, so every scenario
weighs the same and its partial counts do not move it. The
tokens tile and the Chat line are left out when no repetition the week compared carries a
count.

The page is written only when every check passes; otherwise the script prints
each reason and exits 1, the step logs a warning, and the last published copy
stays. The checks:

- **Same cases.** Both weeks' numbers are over one set of scenarios, and the
  tile and the area rows' scenario counts add up to it.
- **Truncated builds.** No truncated build is counted and no excluded night is
  included.
- **Not enough data.** With fewer than 4 counted nights in either week, the
  intro says so and nothing is called up, down or steady. This guard is per
  night, not per scenario or per shard: a shard that fails setup on several
  nights leaves its scenarios graded on fewer nights while the week still
  meets the 4-night bar.
- **Few scenarios.** An area with fewer than 3 scenarios is marked "few
  scenarios" and gets no trend.
- **Claims.** Every sentence comes from a template with a rule: "in great
  shape" needs 85% or more and not down; "less than half the time" needs below
  50%; "down N pts" needs a drop of 3 points or more over 3 or more scenarios.
  A change under 3 points is "steady".
- **Needs attention.** Exactly the areas below 65% or down 5 points or more.
  Each links to its open `nightly-red` + `domain:<slug>` issues with the count.
- **Bugs exist.** The `nightly-red` issues are read from GitHub (GraphQL,
  checked against its total count). A case the bug filer files for right now
  (failing every graded repetition on its last 3 graded nights, on the nightly
  matrix, not `expected_fail`) with no issue tracking it blocks the render: no
  open issue names it, and no closed one still tracks it by the filer's rule
  ([Nightly bugs](#nightly-bugs)). While the filer runs in dry run, every such
  case blocks.
- **Links.** Every `href` and `src` is a well-formed https URL. They are not
  fetched: the dashboard link answers a login redirect, not a 200.
- **Domains.** Every domain in the data is a row in `domains.yaml`, and every
  row has nightly data that week unless it carries `new: true`.
- **Footer.** Every counted night has a model in the evidence store, and the
  footer names those models and the two weeks' dates; a week that changed model
  says so in the intro.

The weekly Chat post is the same week as a Chat card: the pass rate with its
change from last week (or why no change is called: how many nights counted and
why the rest were left out), the "Needs attention" areas with their open-bug
counts and a button to each area's open bugs (the section is left out when no
area needs attention), every area's pass rate as a ten-step bar, best first
(collapsed to the first three), the task time (the median, the 90th percentile
and the area with the slowest median) and the tile's tokens line, buttons to the page, the dashboard and
all open nightly bugs, and the models the week ran. The message carries the
same week in a few lines of text, without Chat's markup, as the card's
fallback for notifications; that text also names the three strongest areas and
the median's change when the week has a trend. If Chat refuses the card (HTTP
400, so nothing was posted), the step posts that text, with its links, instead.
The
render step writes both (`--chat-out`) only when the page passes, from the
numbers the page printed, so the two cannot disagree and a refused week posts
nothing. The next step, `scripts/eval_dashboard/weekly_chat.py`, posts it on
the first tick at or after 11 AM Toronto time on the Monday after the week ends,
to `WEEKLY_HEALTH_CHAT_SPACE` when set (falling back to `CI_HEALTH_CHAT_SPACE`),
through the poster's app identity and token (the Smoke Health Chat app must be
added to the target space), and records the week in
`weekly-chat-state.json` beside `data.json`, so later ticks and re-runs post
nothing more for that week. The week is recorded before the post, so it goes
out at most once: a Monday missed (a refused render, a state object it cannot
read or write) is retried each tick until the week rolls over at 00:00 UTC
Monday (Sunday evening in Toronto), but a post that fails after the record is
written is not: the step logs an error and that week's summary is missed
(deleting `weekly-chat-state.json` posts it on the next tick). `CI_HEALTH_MUTE=true`
skips it and records nothing; a state object it cannot read posts nothing that
tick.

Locally,
`python3 scripts/eval_dashboard/weekly_email.py --data data.json --store store.json --out health-email.html --chat-out weekly-chat.json`
renders against any downloaded pair (it reads the issues with `gh`), and
`python3 scripts/eval_dashboard/weekly_chat.py --message weekly-chat.json --state weekly-chat-state.json --dry-run`
prints the message body it would post.

## The weekly presubmit full-run report

`scripts/eval_dashboard/weekly_presubmit.py` renders a Sun–Sun UTC weekly
summary of presubmit full-run health from `data.json` (and the checkout's
`hack/eval/blocking-roster.txt`, with no GitHub API calls and no extra
credentials), and its step in `.github/workflows/ci-health.yml` publishes
`weekly-presubmit.json` and `weekly-presubmit.md` beside `data.json`. The step
runs best-effort on every tick whose collect succeeded, after the weekly health
summary steps, so a failed collect leaves the last published report intact and
a failure here never reds the tick.

The report partitions every presubmit run in the week (`concluded_full`,
`revalidated`, `pre_eval_failure`, `aborted`, `merge_conflicts`,
`pre_verdict_infra`, and `not_evaluated`), computes week-over-week deltas
against the prior seven-day UTC window, breaks red runs into
`pr_caused_candidates`, `confirmed_flakes`, `shared_main`, `infra` (by class),
and `unclassified` (keeping `unclassified` out of developer `false_reds`), and
includes a per-case table over concluded full runs. Passing `--json-out` and
`--md-out` writes only to disk and prints nothing to workflow logs.

Locally,
`python3 scripts/eval_dashboard/weekly_presubmit.py --data data.json --json-out weekly-presubmit.json --md-out weekly-presubmit.md`
renders against any downloaded `data.json` (`--week-end YYYY-MM-DD` overrides
the default latest Sunday 00:00 UTC boundary).

## The Slack cross-check

The Slack lane's overhead is measured on a quiet CI channel, so the nightly
pages' estimated Slack times are a floor. Once a week the tick checks that
floor against real traffic: `scripts/eval_dashboard/slack_crosscheck.py`
reads the A2A gateway's Slack histograms (delivery lag, a post's time, time
to first ack) on `autopush` and `staging`'s host clusters over the last seven
days, from each environment's Managed Service for Prometheus, and sets them
beside the lane's nightly values for the same days in `data.json`. It is
published as `slack-crosscheck.json` beside `data.json`: `lane` (`nights` and
the four values), `environments.<name>` (`project`, the four values,
`deliveries` and each value's `ratio` to the lane's, or `error`), `complete`,
`window_days` and `generated_at`. The lane's quantiles are the mean of its
nightly quantiles, not pooled ones. A metric an environment does not serve
yet reads as `null`. A complete run within the last seven days skips with one
log line.

It reads as the publisher, which needs `roles/monitoring.viewer` on the two
environments' projects, `kube-agents-autopush` (autopush) and
`kube-agents-gkedemos` (staging):

```bash
for p in kube-agents-autopush kube-agents-gkedemos; do
  gcloud projects add-iam-policy-binding "$p" --role=roles/monitoring.viewer \
    --member=serviceAccount:eval-dashboard-publisher@kube-agents-prow.iam.gserviceaccount.com
done
```

An environment whose project refuses the read is skipped with one log line
naming the role, and any other failure is logged and recorded as its `error`.
A run that reads no environment publishes nothing; one that reads only some
publishes with `complete: false`, which does not count as the week's run, so
each tick reads again and a grant takes effect on the next one.

## The seeded-fleet scan

Presence probes passed on 2026-09-07 while every slot-a fixture sat Pending on
all 30 pool projects (#1278). `hack/fleet-fixture-state.py` is the check that
would have failed (#1544: each role's `state` assertions in
`bench/tf/fleet/fixtures.json`), and the `fixture-state-scan` job in
`.github/workflows/ci-health.yml` runs it on a clock rather than per lease: at
the top of every hour (`0 * * * *`, a second cron in the same workflow; the
`github.event.schedule` guards send each run to one job) it runs
`scripts/eval_dashboard/fixture_state.py`, which, per pool project and in a
temporary directory of its own, runs `hack/fleet-kubeconfigs.sh` and then
`hack/fleet-fixture-state.py --wait 0 --report`, ten projects at a time, and
publishes `gs://kube-agents-dashboards/evals/fixture-state.json`. It is its
own job rather than a step on the top-of-hour tick because it needs `kubectl`
and `gke-gcloud-auth-plugin`, runs every mapped project for a few minutes (a
healthy project takes four to five minutes, ten at a time), and must never hold the 15-minute verdict:
the tick reads whatever scan is published. The project list is
`gitops_repo_for_project()` in `hack/ci-deploy.sh`, the one list of pool
projects this repository holds; the leasable roster is Boskos's, and every
leasable project is mapped there first. A mapped project that is not
provisioned or not visible scans as "not checked".

**The document.** `fixture-state.json` is `{schema_version, scanned_at,
duration_s, projects{}, summary, previous}`. `projects` has one entry per
pool project, `{roles{}, summary, duration_s, steps_s{}, reader, error?}`
(`steps_s` is the seconds each step that ran took: `mint`, `kubeconfigs`, `state`), and `roles`
one entry per catalog role: `{"state": "healthy" | "drifted" | "absent" | "not_ready" | "not_checked",
"detail": [...]}` — for a drifted role, the assertion and what the scan
observed, as `hack/fleet-fixture-state.py` writes it (`deployment/checkout-gateway
status.readyReplicas eq 2: observed 0`); for an absent one, the runner's
warning that the fixture is not there (never planted, or no cluster for its
slot), a rollout the next reconcile finishes; for one not ready (the orphaned-snapshot
roles, which the GCE compute audit ignores for 91 days, and the finished-Job family, which the
waste audit ignores for 7), the `ready_after_hours` line
with the time the clock passes (`… 240.0 hours old; ready at 2027-02-15T…`), read and
in shape, or, for `version-offered-off-channel` on a `seeded-b` master REGULAR still lists, the
`offered_off_channel` line with no time (`… on REGULAR's roster, so the route check is not
exercised; ready once REGULAR drops it from its roster`), a state only the provider's roster changes, which no re-apply clears and the drift condition never counts; for one not checked, why (the reader
could not be impersonated, the runner could not list or reach the cluster, its
read failed). One assertion this job never makes: the `declared-*` roles
assert the pool repository's declared-intent note, and the job holds no
credential for the pool repositories by design, so the state script leaves
that assertion out, judges those roles on their cluster assertions (healthy,
as before) and names the subject in its own `--report`'s `unasserted` list,
which this document does not carry; the note is judged at lease time by the
presubmit and the nightly, never here, and a stale note surfaces as
`fixture-drift:<role>` on their runs, with the replace command's printer in
the drift line. The digest's fixture line and `health.json`'s `fixture_state` block carry
drifted, absent and unread roles only, so a project whose two snapshots or three finished Jobs are young reads
there as every fixture in its designed state; the document's `summary` and each project's
carry `not_ready` beside the other counts. `summary` counts projects, projects checked (at least one role
read, or seen absent), projects with drift, projects with an absent role, and roles by state. `previous` is the prior
document's `scanned_at` and its `{project: [drifted roles]}` map, carried so
the adjudicator can ask "drifted last scan too?" from one file.

**The identity and the one grant.** Every read runs as that project's
read-only account, `seeded-fleet-reader@<project>.iam.gserviceaccount.com`
(`bench/tf/fleet`): `CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT` makes gcloud
impersonate it for the cluster listing, the credentials, the control-plane
describes and the `gcloud compute instances list`, `gcloud compute
firewall-rules list`, `gcloud compute networks list`, `gcloud compute snapshots list`,
`gcloud compute forwarding-rules list`, `gcloud compute disks list` and `gcloud compute instances get-serial-port-output`
reads of the project-scoped roles (`startup-fail-vm`, `rotated-console-vm`, `world-open-ingress`, `health-check-shadowed`, `health-check-shadowed-partial`,
`health-check-shadowed-destination`, `orphaned-cluster-rule`, `service-owned-firewall-rules`,
`declared-mtu-peering`, `psc-rejected-endpoint`, `declared-orphan-snapshot` and `orphan-snapshot`, which have no cluster slot; the account holds
`roles/compute.viewer` for them, which includes
`compute.instances.getSerialPortOutput`), the BigQuery `tables.get` reads of `billing-export-table`
(a token gcloud mints as the same account; it holds `roles/bigquery.metadataViewer` on the fixture's two datasets and no read of their rows), and the `gcloud compute reservations list` read of the
cluster roles `missing-reservation-pool` and `missing-reservation-autoscaled` (`compute.reservations.list`, in the same role), and `FLEET_READONLY_SA` makes the runner
rewrite each kubeconfig so `kubectl`'s token is minted as it too. The bot,
`eval-dashboard-publisher@kube-agents-prow`, therefore needs exactly one grant
per pool project — `roles/iam.serviceAccountTokenCreator` on that account, the
grant #1238 gave the presubmit's identity — and, for this scan, nothing on the project itself.
The grant lives on the service account resource, so it is per project by
nature (the pool projects sit directly under the organisation, with no folder
to grant on). `bench/tf/fleet`'s `fleet_reader_token_creators` defaults to the bot
beside both runners, so an apply of the fleet stack in a project grants it; for projects
applied before that default, the repair is one command per project:

```bash
BOT=eval-dashboard-publisher@kube-agents-prow.iam.gserviceaccount.com
for p in $(sed -n '/^gitops_repo_for_project() {/,/^}/p' hack/ci-deploy.sh \
          | sed -n 's/^[[:space:]]*\(kube-agents-evals[-0-9]*\)).*/\1/p'); do
  gcloud iam service-accounts add-iam-policy-binding \
    "seeded-fleet-reader@${p}.iam.gserviceaccount.com" --project "$p" \
    --member "serviceAccount:${BOT}" --role roles/iam.serviceAccountTokenCreator --quiet
done
```

Until the grant is in place the scan pre-flights one token mint per project,
fails it, and records every role as "not checked" with gcloud's own words.

**The condition.** `health.py`'s `fixture_drift` fires when the same role is
drifted on the same project in two consecutive scans. A project the fleet
reconcile holds in Boskos within 65 minutes of the scan (the pool-pressure
artifact's `held`, above) is being applied, not drifted: its reading is left
out of that scan and cannot make the next scan's a repeat, and the evidence
says so. One scan is not enough,
however many projects it covers: in #1278's retest sweep the crashloop fixture
lagged the node repair by about 40 minutes on one project (it needs its first
restart before OOMKilled evidence exists), and one hourly scan can land inside
that window; and a reconcile rolling a patch in batches of four holds each
batch half-applied for about an hour, which one scan reads as drift on four
projects at once. The fleet-wide shape (#1278 was all 30) waits for the
second scan like any other; the daily reconcile could not have repaired it
sooner. It is DEGRADED, ranked below every
run-based condition (the presubmit runs the same check on its own lease and
records the cases that need a drifted role as infrastructure under
`fixture-drift:<role>` rather than running them, so a fixture the lease's own
scan saw drifted reds no pull request; this condition names the cause and its
owner), and it ends the hour a scan that could
read the incident's roles on the incident's projects no longer shows it — three
green runs could all have leased healthy projects and say nothing about the
fixture, and a scan that is missing, stale, blind, or that could not read one of
those projects holds the condition with a note in the evidence rather than
posting a recovery nothing observed. A scan older than 3 hours is ignored with a
note in the evidence; a scan that could check no project at all (the grant missing,
`kubectl` missing) is `fixture_state.unknown` in `health.json`: the poster says
so once, and once more when the scan sees the fleet again, and it is never a
drift. `health.json`'s `fixture_state` block carries the latest scan's time,
how many projects it could read, every project's drifted roles, and the
`unknown` and `stale` flags with the commonest reason.

**What it posts.** A new `fixture_drift` condition is a state change like any
other: one Chat message naming the roles and how many projects, that a red on
a case depending on them from a run in those projects is the fixture and not
the code, that a retest waits for the re-apply, and `Tracking
#NNN` (the issue's URL when it is in the issues repository); the gate comment's health box carries the same sentence on a red run
while the condition lasts; the 11 AM digest always carries one line on the
latest scan (`🧭 Seeded fleet: 30 of 30 pool projects checked at 8:00 AM ET,
every fixture in its designed state`, or how many fixtures are absent on how
many projects and how many roles it could not read, or the drifted projects and roles, or
that the scan is stale or could see nothing). The tracking issue is filed for
the fleet owner, labelled `presubmit-gate`: `Seeded fleet drift:
crashloop-workload out of designed state on 3 pool projects since Mon 9:00 AM
ET`, with the roles, per project the assertion and what was observed, the
window, the evidence, and the reconcile — the daily run re-applies
`bench/tf/fleet` in each project named, or a hand run of
`hack/fleet_reconcile.py --project` from `main` does it sooner
(`bench/tf/fleet/README.md`, "State and reconcile"; for `stalled-controller`
drift where an in-cluster heal started the container, hand-delete the pod in `seeded-stall`
and replace the Deployment if the condition persists; for `default-pool-headroom`, the role
that asserts seeded-a's default pool keeps 100m unrequested for the next fixtures, the Chat
message and the health box's advice say that the pool is below that margin and its size in
`bench/tf/fleet/main.tf` is the fix, rolling project by project if a size change has just
merged, beside the re-apply line when a planted role drifts too, and the issue carries the
same exception beside the re-apply paragraph, since a re-apply of a stack that is already
applied changes nothing; a `startup-fail-vm` line reading `serial_contains`, the VM's
failure line gone from its serial buffer, is cleared by the re-apply too, because the
reconcile resets the VM after each project; a `rotated-console-vm` line reading
`serial_contains`, the flood filler gone from the serial-flood VM's buffer, is the one
`serial_contains` drift a re-apply does not clear — the reconcile plans nothing for a VM
that is already there and never resets this one — and the remedy is a one-off hand reset
(`gcloud compute instances reset serial-flood-<prefix>`), which re-runs the startup script
and whose flood pass restores the designed state within about five minutes; a
`version-offered-off-channel` line reading `offered_off_channel` with "offered by no route" keeps
the re-apply advice, and the health box (not the Chat message) adds a note that the re-apply
clears it only when `validMasterVersions` lists a newer patch of the same minor that REGULAR does
not and that is not newer than REGULAR's newest patch of it (no upper limit when REGULAR lists no
patch of that minor), and that nothing clears it until the provider ships one (a master on
REGULAR's roster is never a drift line: the scan reads that role not ready); and when every drift line on the incident is one no re-apply clears,
keyed on its assertion rather than its role, the Chat message and the health box's advice say
so and name the remedy instead: an `age_hours_ge` line, seeded-c's `createTime` under the
24-hour age gate, clears itself at `createTime` plus 24 hours and the advice gives that time
to retest after, and a `version-laggard` or `version-offered-off-channel` line reading
`not_ahead_of_channel` with "newer than every", a master ahead of its channel, clears when REGULAR ships a newer patch of the minor `seeded_b_pin.py` holds, or sooner when seeded-b is
re-created under a lease (a re-created seeded-b lands on a lag-minor patch `validMasterVersions`
lists and REGULAR does not when there is one, and otherwise reads
`version-offered-off-channel` not ready until REGULAR drops its patch), and a `declared-*` line reading `as_seeded`, the pool repository's
declared-intent note not the one provisioning seeds (reachable from a hand-published document
only, since this job reads no repository), clears when the pool owner runs the command the drift
line names, which prints the replace command; one ordinary drift line beside them keeps the re-apply advice, the
issue lists the `age_hours_ge`, `not_ahead_of_channel` and `as_seeded` lines as exceptions, and a hand run of `hack/fleet_reconcile.py --drifted` skips a
project whose only drift is these) — and the
line "Filed automatically by the smoke health bot; the daily reconcile re-applies
the stack in the projects named, and the bot comments here when a scan reads
them healthy; the bot closes it when the condition clears." An open issue that already names
every drifted role is adopted instead, from the issues repository. The recovery comments on it as on any
other.
The daily `ci-kube-agents-fleet-reconcile-daily` run re-applies the stack in
the projects the scan names (`docs/ci-pool-projects.md` §6.2) at 08:30 UTC, and the
recovery comment follows the first scan after that apply. No recovery by then
is a drift the re-apply did not fix, a plan it refused, an apply that failed,
or a project leased for the whole run; the run's report says which.

**What never fails the bot.** A missing `kubectl` or `gcloud`, a project the
publisher cannot read, a missing grant, a runner or a state check that hangs
past its ceiling (420 s per project, 2520 s for the scan): each is "not
checked" with its reason, the scan exits 0 and publishes, and the tick reads
it as such. Only a repository bug — no mapping in `hack/ci-deploy.sh`, no
catalog — reds the scan job. `fixture_state.py --projects <id> --no-impersonate`
runs the same scan from a laptop with direct access to one project.

## The pool-state scan

A pool project is verified once, at onboarding (`scripts/verify_ci_pool_project.py`,
the pool runbook's section 7), and never again, so a bundle change or a drift
first shows up as a 403 in an agent transcript on whichever pull request leased
the project (#1927: a role missing on all 30 projects for two weeks). The
`fixture-state-scan` job runs the verifier on a clock instead. After the fleet
scan, every hour, `scripts/eval_dashboard/pool_state.py` runs
`verify_ci_pool_project.py --checks project_and_apis,iam,artifact_registry,gke_and_state,forge_pieces,gitops_default_branch,gemini_api_key,token_minter_kms,drift_audit_ingress,pool_install_reconcile,rollout_sequence --report`
against every pool project, ten at a time, and publishes
`gs://kube-agents-dashboards/evals/pool-state.json` beside `fixture-state.json`.
The verifier is the one implementation; the scan runs it and reads its report.
`pool_install_reconcile` reads the pool install reconciler's roles (`docs/ci-pool-projects.md` 6.4). It never fails a project, so it sets no condition: a missing or extra role is a warning on the project's entry. The marker check, `pool_install_marker`, is not in the scan: its identity cannot read an object in the state bucket.
`rollout_sequence` reads the rollout-sequence precheck case's fixture: the project's fleet resource and the RolloutSequence `seeded-train` with the stages `bench/tf/fleet/rollout-sequence.tf` declares (`gkehub.viewer`). It never fails a project either: a missing fleet (`rollout-sequence/fleet/missing`), or a `seeded-train` missing or with other stages (`rollout-sequence/seeded-train/wrong`), is a warning on the project's entry, since no case on the blocking roster reads the fixture and a project has neither between a merge and the fleet reconcile's pass.
`drift_audit_ingress` reads the drift detector's input (the topic, the subscription, the Log Router sink, and the runners', the detector's and the sink writer's grants on them; `docs/ci-pool-projects.md` section 3). Its findings pass every leased run, so the advice does not blame them, but like any finding they still count toward rule 3e: the same finding on three or more projects in one scan, or on one project in two scans in a row, sets DEGRADED / POOL_DRIFT and files the tracking issue. A missing topic, subscription, runner publish grant or detector grant still reds a nightly drift case on that project, and the advice says so; the sink's findings red no case. `forge_pieces` reads the once-per-project pieces a self-managed forge VM needs (the private zone, the two reserved addresses and their records, the 443 allow rule and the deny rule on the tag, each held to its shape, the VM identity; `docs/ci-pool-projects.md` 5.8); its findings pass every leased run on the public lanes, so the bot's pool-drift advice does not blame them. `gemini_api_key` reads the eval nightlies' Gemini Developer API key, its secret and the runners' grants on it (`docs/ci-pool-projects.md` section 3); its findings red the runs that lease the project with provider `gemini` in their eval-model pair (`docs/ci-pool-projects.md` 5.10); a lane whose pair names `vertex_ai` does not read the key. `gitops_default_branch` is the one GitHub read: the project's private `*-infra` repository must default to `main` (a default left on an agent branch makes every rca write a no-op; the finding is `gitops/default-branch`, the repair the `gh api -X PATCH` that moves it back, run by an owner of gke-agentic because the field needs repository admin), read with the credential the job's `GITOPS_METADATA_READ_TOKEN` secret puts in `GH_TOKEN` and "not checked" with that reason while the secret is unset.

The secret is a fine-grained personal access token: resource owner `gke-agentic`, repository access the pool's `*-infra` repositories picked one by one (a fine-grained token has no wildcard, so a new pool project's repository is added to the token's list before the project is registered, as `docs/ci-pool-projects.md` 5.4 does for the ledger App's installation), permission Repository -> Metadata: read-only and nothing else, expiry one year at most. Whoever creates it records their name and the expiry date here: held by _(unset)_, expires _(unset)_. Its expiry is silent by design: the check goes "not checked" on every project and the hourly digest reads "35 checks not read in full", with no alert and no issue, so the owner puts the renewal on a calendar. The durable form is the one 5.4 chose for the ledger read, a third App holding Metadata: read-only on the selected repositories, its PEM as the repository secret and `actions/create-github-app-token` in the step exporting `GH_TOKEN`; the verifier reads only `GH_TOKEN`, so that swap is a workflow-step and docs change.
Left out: the fleet fixtures (the fleet scan reads those), the warm-cache and candidate-image reader grants in the Prow project (`warm_cache`), the other GitHub-reading checks
(`github_repo_and_app`, `gitops_declaration`, `gitops_workload_manifest`, `ledger_read_credential`; each needs a credential the bot must not hold), the GitLab read of the same fixture (`gitlab_workload_manifest`, the pool's GitLab token), the minter check's signing half (`token_minter`; the scan runs `token_minter_kms`), the mapping (about the checkout).

**The document.** `pool-state.json` has the fleet scan's shape. Per project,
`checks` holds one `{state, detail}` per verifier check (`healthy`, `drifted`,
`not_checked`; a healthy or drifted check also carries `unread`, the reads the
verifier could not make), and `findings` one entry per thing found wrong, keyed
by the
verifier's stable id (`iam/platform-gsa/missing/roles/serviceusage.serviceUsageConsumer`,
`gke/cluster/seeded-b`, `token-minter/signer/pull-sweeper`): `{check, detail,
repair}`, where `repair` is the command or runbook section that closes it (empty
for a `<check>/failed` finding, the verifier's fallback for a check that failed
without naming one: `detail` is then what it saw), and a repair that removes
something starts with `# confirm first:`. `previous` is the
prior scan's `scanned_at` and its `{project: [finding ids]}` map.

**The 429 reading.** Rule 2's evidence is read by the same identity, each tick,
from Cloud Monitoring: per pool project, Vertex AI calls by response code in
ten-minute buckets over the last six hours (`serviceruntime.googleapis.com/api/request_count`
on the `consumed_api` resource; the rule's two-hour window, the three hours
of calls a run makes before it finishes, and an hour for the tick's own clock
gap), read on `data.json`'s clock so the window ends where the runs' does,
summed pool-wide into `work/vertex-429.json` and published beside
`health.json` as `vertex-429.json`. A read that reaches no project keeps the
previous tick's reading when that one reached a project, so a storm the last
reading denied is not re-declared on a blind tick; a kept reading may trail
the runs' window by up to an hour at either edge. `health.json`'s `vertex_429` reports it every tick
(`read`, `projects_read`, `projects_failed`, `read_at`, and the peak hourly
share with its `requests` and `hour_end`), so a broken grant shows before a
storm needs it; the share judges only when the repetitions would fire. It
needs `roles/monitoring.viewer` on each pool project, the same loop as below
with that one role. A project that refuses the read is recorded in the
reading's `errors` and the rest are summed. The reading confirms nothing, and
the runs decide, when it covered no project, is older than three hours, does
not reach the hours the hit runs spent on their calls, or has no hour of 200
or more calls; `reason` says which.

**The identity and the grant.** Every read runs as the bot itself,
`eval-dashboard-publisher@kube-agents-prow`, which needs `roles/iam.securityReviewer`,
`roles/container.clusterViewer`, `roles/artifactregistry.reader`, `roles/cloudkms.viewer`,
`roles/storage.bucketViewer`, `roles/compute.networkViewer`, `roles/dns.reader` and `roles/gkehub.viewer` on each
project (`POOL_STATE_READER_ROLES` in the
verifier; together they cover every read the scan's checks make, and none writes;
the reads outside the project, the warm-cache and candidate-image repositories' policies in the
Prow project, are the verifier's `warm_cache` check, which the scan does not run). `bench/tf/fleet`
grants them (`pool_state_readers`), so a project gets them from its fleet apply and
the verifier fails one that lacks them (`--report` carries the binding). Grant them
on the project: the check reads the project's own policy, so a grant on a folder or
the organisation, or through a group, is not seen and reads as missing on every
project. The bot's own project, `kube-agents-prow`, also needs the API Keys API
(`apikeys.googleapis.com`) enabled: gcloud bills the `gemini_api_key` check's key listing to the
caller's project, and with the API off there the refusal names the bot's project, so the check
reads every pool project as unverified rather than as missing its key (seen on the first scan of
2026-11-06). Projects applied before that default, or before a role joined the list, are one
loop, run once by a project owner:

```bash
BOT=eval-dashboard-publisher@kube-agents-prow.iam.gserviceaccount.com
for p in $(sed -n '/^gitops_repo_for_project() {/,/^}/p' hack/ci-deploy.sh \
          | sed -n 's/^[[:space:]]*\(kube-agents-evals[-0-9]*\)).*/\1/p'); do
  for role in roles/iam.securityReviewer roles/container.clusterViewer \
              roles/artifactregistry.reader roles/cloudkms.viewer roles/storage.bucketViewer \
              roles/compute.networkViewer roles/dns.reader roles/gkehub.viewer; do
    gcloud projects add-iam-policy-binding "$p" --member "serviceAccount:${BOT}" --role "$role" --quiet >/dev/null
  done
done
```

Until then the checks whose reads the missing roles cover record `not_checked` with
gcloud's words (every check, on a project with none of the roles).

**The condition.** `health.py`'s `pool_drift` is the fleet scan's rule over this
document: the same finding on the same project in two consecutive scans, or on
3 or more projects in one. DEGRADED, ranked below fixture drift; it ends the hour
a scan that could read the incident's checks on its projects no longer shows the
findings, and a scan that is missing, stale, blind or could not read one of them
holds it with a note. A scan older than 3 hours is ignored; one that could check
no project is `pool_state.unknown`, said once by the poster and never a drift. A
project counts as checked when one of its GCP reads happened; the default-branch
read alone does not count, since it runs with the job's own GitHub credential
whatever gcloud answered, so a pool whose publisher roles are gone still scans as
`pool_state.unknown` once the secret exists. An
extra role is drift like a missing one.

**What it posts.** One Chat message naming the findings and how many projects,
that a 403 from a run that leased one of them is the pool's and not the change's,
and `Tracking #NNN` (the issue's URL when it is in the issues repository); one digest line on the latest scan; a `presubmit-gate` issue
for whoever holds the pool with, per project, what was observed and the exact
command that repairs it. An open issue whose title names every finding is adopted
instead (title only: every bot-filed body quotes the evidence, which carries the
scan's finding lines), as is the bot's own issue when its title fell back to a
count, matched on the finding ids its hidden marker carries. A finding a leased
run passes with is said the other way round: the verifier lists those in
`LEASE_SILENT_FINDINGS` (today `gke/host-otel-scope`, a host cluster that serves
the lease and exports no traces; the one case that reads those traces,
`observability-trace-latency-brokered`, runs in the nightly and fails its report
check on such a cluster, while a presubmit run still passes the lease;
`gke/host-autopilot`, a Standard host cluster, which serves and grades the lease
on other capacity than the rest of the pool;
`iam/compute-sweeper/missing`, which fails only the Compute plant sweep;
`iam/prow-runner/missing/network-planter-role` and
`iam/nightly-runner/missing/network-planter-role`, which fail only a case whose
stack plants a network, a subnetwork or a Cloud Router;
`iam/platform-gsa/missing/calendar-mode-advice-role`, a project whose agent
lacks the one permission only a nightly-only case exercises; and
`iam/fleet-reconciler/missing/roles/iam.roleAdmin` and
`…/roles/serviceusage.serviceUsageAdmin`, which only the reconcile uses; and
`apis/cloudquotas.googleapis.com`, which only the surge-quota fixture's apply
uses),
`health.py` splits the firing findings once,
into the incident's `passes_leases` and `reds_runs` with the projects one of
the latter is on under `reds_runs_projects` (the `pool_state` block carries the
same three over every drifted project), and the advice, the Chat sentence, the
digest line and the issue body read that split rather than making their own:
they say that no run reds from such a finding and a 403 on one of those
projects is the change's to read; when it fires beside a finding that does red
a run, the 403 sentence names the latter, the advice names and the three others
count only the projects it is on, and the exception follows it. An incident
held from before the split was carried has no classification, and reads as
every finding redding a run. When only such findings fire, the message's header reads
`pool drifted, runs unaffected` in place of `flaky`: the other DEGRADED headers
mean "retest" by that word, and this one has nothing to retest for.

**What never fails the bot.** A missing `gcloud`, a project the bot cannot read, a
verifier past the per-project ceiling (300 s; the verifier's own deadline is 270 s in,
past which it starts no check and cuts every command short, so a stall costs the reads it
hit and not the report): "not checked" with the reason, exit 0, published. Only a repository bug (no mapping, no verifier) reds the step. The
scan's own ceiling (1620 s: five waves of ten projects at the per-project ceiling, with a margin, pinned by test against the pool mapping)
is a backstop: past it the step is killed and publishes nothing, and the tick
reports the last document as stale. `pool_state.py --projects <id>` runs the same scan from a
laptop as whoever is logged in.

## The history feed

After `health.json` is uploaded, the same object is appended as one line to
`gs://kube-agents-dashboards/evals/health-history.jsonl` (JSON Lines, one
record per tick, oldest first, nothing trimmed). Each record is the
`health.json` document verbatim — `schema_version`, `state`, `condition`,
`since`, `cause`, `failing_cases`, `tracking_issues`, `issue`, `incident`,
`evidence`, `advice`, `recovering`, `open_conditions`, `vertex_429`, `stale`, `slow`, `pool`, `fixture_state`, `fixture_holds`,
`pool_state`, `periodics`, `periodics_read`, `periodics_runs`, `periodics_streaks`,
`periodics_since`, `metrics`, `dashboard_url`,
`generated_at` — plus `tick`, the ISO 8601 UTC time the line
was appended.
`generated_at` is the data's horizon and `tick` the wall clock, so a stalled
refresh shows as many ticks sharing one `generated_at`. GCS has no append: the
workflow downloads the object (a missing one is the first tick), appends with
`scripts/eval_dashboard/health_history.py`, and uploads; a failure there is a
warning, not a failed tick. The incident brief reads this feed.

## Replaying history

```bash
python3 scripts/eval_dashboard/health.py --replay --data data.json --step 30m \
  --roster-history scripts/eval_dashboard/testdata_health/roster-history.json
```

walks a `data.json` as if the job had run every 30 minutes and prints the state
timeline. `scripts/test_eval_dashboard_health.py` asserts that timeline for
2026-09-01 → 2026-09-08 against the incidents filed that week (#1171, #1189,
#1214, #1269, #1278). The roster history matters: the two cases the fixture
calls `case-09` and `case-23` were admitted when they collapsed and were
demoted afterwards, so a replay with today's roster would not see the 09-02
outage. The fixtures are synthetic cuts of the real weeks (case ids, pull
request and build numbers and reasons invented; timeline kept: `SCHEMA.md`,
"Fixtures"), so a replay of a real `data.json` pairs with the real roster, not
this file. A second fixture, `testdata_health/lost-pods-2026-09-11.json.gz`,
is the day the build cluster lost five nodes (#1478); the same test file
asserts it reads
as `lost_pods` with 12 runs on 12 pull requests, and that the setup-death rule
no longer claims them. A third, `testdata_health/slow-gate-2026-09-14.json.gz`,
is the week ending 2026-09-14 18:20Z (#1586), the seven days the slow-gate
baseline needs; the test asserts the `slow` note appears at 18:00Z that day
with the day's numbers and never over the 09-12/13 weekend. A fourth,
`testdata_health/deadline-kills-2026-09-22.json.gz`, is 2026-09-22 12:00Z →
09-23 20:00Z, the day the Hermes bump wedged the workers and 33 runs were
killed at the deadline (#1880, #1894); the test asserts GREEN until 20:00Z on
the 22nd, OUTAGE `deadline_kill` from the third kill, and that a lull in kills
reads as recovering rather than green.

## The Chat space

Incoming webhooks are disabled org-wide, so the poster calls the Chat API as a
Chat app: `POST https://chat.googleapis.com/v1/{space}/messages` with a token
bearing the `chat.bot` scope, minted in the workflow with
`gcloud auth print-access-token --scopes=…` for the service account bound to
the app. The app ("Smoke Health", project `kube-agents-prow`) is bound to the
dashboard publisher, `eval-dashboard-publisher@kube-agents-prow`, the identity
the publish, adjudicate and post steps run as; the space is
`#kube-agents-ci-health` (`spaces/AAQAlcuDUJI`). Both are defaults in the
workflow's `env`; the repository variables `CI_HEALTH_CHAT_SPACE` and
`CI_HEALTH_SA` override them. The optional repository variable
`WEEKLY_HEALTH_CHAT_SPACE` routes only the Monday weekly health summary
(`weekly_chat.py`) to a dedicated space using the same Smoke Health Chat app
token (the app must be added to that space), falling back to
`CI_HEALTH_CHAT_SPACE` when unset. The off switch is the repository variable
`CI_HEALTH_MUTE=true`: no token is minted, the poster logs "webhook not
configured" and exits 0 before it would file a tracking issue, the comment
step on pull requests and the weekly summary are skipped, the nightly bug
filer and the coverage-gap filer run dry, and the refresh, the verdict and the
`health.json` upload carry on. It exits before writing `health-state.json`
too, so what the poster remembers stands still while muted: an alert already
sent stays sent. The dashboard is unaffected — the pool episode's start rides
in `health.json`, which is written every tick, not in the state file.
An incoming-webhook URL in Secret Manager
(`ci-health-chat-webhook`, `kube-agents-prow`) is the optional alternative.
The repository variable `KUBE_AGENTS_ISSUES_REPO` (optional) names the
repository the issue filers write to, and the repository secrets
`ISSUES_APP_ID` and `ISSUES_APP_PRIVATE_KEY` the GitHub App that writes there
([The tracking issue](#the-tracking-issue)).

The repository secret `CI_HEALTH_CHAT_MENTIONS` (optional) maps GitHub logins
to Chat user ids for the digest's mentions ([The nightly
section](#the-nightly-section)).

`post_health.py --dry-run` prints the messages instead of posting them.

The release-stage notifier (`.github/workflows/release-stage-broken-notify.yml`,
`scripts/release/notify_release_stage_broken.py`) posts to the same space with
the same app identity and variables when it opens or closes a
`ci:release-stage-broken` issue for a failed run of a release pipeline, or
opens or closes a `ci:release-stalled` issue for a stalled release chain
([`scripts/release/README.md`](../scripts/release/README.md), "Pipeline Cadence &
Execution Flow", the "When a stage fails" bullet). The workflow mints the app
token and reads no webhook URL. `CI_HEALTH_MUTE=true` silences it too, and its
issues still file.
