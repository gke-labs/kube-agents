# The eval gate roster

[`hack/eval/blocking-roster.txt`](../hack/eval/blocking-roster.txt) names the eval cases
that can red `pull-kube-agents-smoke-test`; [`hack/ci-eval-pr.sh`](../hack/ci-eval-pr.sh)
reads it at startup as the default of `BOOTSTRAP_ADMITTED`. This page is the prose that
used to sit above that export: what admits a case, which cases are held out and on which
issue, how far the roster's promise reaches, and how a flaky case is demoted. The list
itself stays in the file — edit it there, and keep this page in step. A roster edit merges
only with an `approved` from the `eval-crew` alias in [`OWNERS_ALIASES`](../OWNERS_ALIASES):
[`hack/OWNERS`](../hack/OWNERS) scopes `blocking-roster.txt` and
`hack/eval/presubmit-cases.txt` — what blocks and what runs on every pull request — to that
alias with `no_parent_owners`, so a root approver does not count for either, and the inject
lane's `hack/eval/inject-lane-exclusions.txt` and `hack/eval/inject-lane-safeguards.yaml` with
them, since the merge-blocking presubmit runs on that lane (below).
`hack/replay-proxy/` carries it as well, because its normalizer decides which requests match a
recorded answer ([`eval-design.md`](../examples/inference-replay/eval-design.md#the-proxy-cant-come-from-the-pull-request)),
and so does `hack/eval/replay-presubmit-cases.txt`, which names the presubmit cases that replay
serves ([Replay in presubmits](../hack/replay-proxy/README.md#replay-in-presubmits)).
Nothing else of the eval gate carries the rule: `hack/ci-eval-pr.sh` and the scripts it runs,
`hack/eval/nightly-cases.txt`, `hack/eval/replay-lane-cases.txt`, `hack/eval/replay-lane-safety-cases.txt` and a new case directory under `bench/tasks/` need only the normal approvers
([#1546](https://github.com/gke-labs/kube-agents/issues/1546), decided 2026-09-15). This
page lives under `docs/` on purpose: the presubmit's step 0 (`hack/ci-revalidate.sh`) treats
`docs/` as inert (and the Prow path filter in `oss-test-infra` does today too), so a review finding
against this prose costs no eval run
([#1179](https://github.com/gke-labs/kube-agents/issues/1179)), which is exactly what
roster-comment edits used to cost.

## What the roster is

The roster is the blocking set, and it is hand-edited on purpose. A case named in
`BOOTSTRAP_ADMITTED` arms rung 4 — three failed repetitions red the job — and, while the
evidence store holds nothing for it at the current version key, leaves rung 6 quiet and
contributes nothing to main's side of the aggregate. Once the nightly has appended a
partial window for it (`collecting`), that evidence feeds both. A case not named here cannot
red a pull request on a graded failure, whatever its record says — and since 2026-09-22 it does
not run on one either: the eval crew decided that the presubmit runs the blocking roster only
([#1023](https://github.com/gke-labs/kube-agents/issues/1023)), so `presubmit-cases.txt` holds
the roster's cases plus, since 2026-09-29, one documented exception: the held-out seat a
coverage tracker puts in the presubmit file without a roster line, one per tracker
([#2016](https://github.com/gke-labs/kube-agents/issues/2016)'s seat for pdb-remediation-pr took
its roster line on 2026-10-14, and
[#2013](https://github.com/gke-labs/kube-agents/issues/2013)'s for the compliance canary on
2026-11-02, so the section is empty today).
Such a seat runs on every pull request, cannot red one on a graded failure under the default
`roster` mode below (a switch to `record` mode would let the record admit it), and earns its
record at presubmit volume; `scripts/test_eval_rosters.py` pins the set (`HELD_OUT_IN_PRESUBMIT`)
and that the presubmit file minus those seats equals the roster. Every other held-out case is a
nightly case. Before that date the presubmit also ran held-out cases that reported without
blocking; the seven it was running moved to `hack/eval/nightly-cases.txt` that day, each with
its hold-out reason beside its line.

**The record informs; it does not decide.** Decided 2026-09-14
([#1493](https://github.com/gke-labs/kube-agents/issues/1493)): nobody should be able to
move a case into or out of the blocking set without the eval crew knowing, and a roster
edit reviewed in a pull request is that knowledge. `EVAL_ADMISSION_MODE` in the script
selects who decides, and it defaults to `roster`:

- **`roster`** (default): the list decides, outright. `BaselineStore.admission()` in
  `bench/kube_agents_bench/baselines.py` still computes what the store would do and
  reports it per case — `would-admit` and `would-demote` for a full window
  (`EVAL_ADMISSION_MIN_RUNS` runs, default 20, at the current key, above or below the
  `EVAL_ADMISSION_RATE` bar, 0.90 since 2026-09-29 so that it is the same ≥ 90 % bar the
  held-out entries below hold a case to; the measurement it was set from is
  [on #1493](https://github.com/gke-labs/kube-agents/issues/1493#issuecomment-5892741229)),
  `collecting` for a partial one, `stale` for evidence only at a
  superseded key, `none` for nothing — and a roster edit cites that sentence. Nothing the
  nightly appends changes which cases block.
- **`record`**: the store decides once it holds a full window for a case, either way — a
  case at 21/21 is admitted whether or not it is named here, and a case at 12/21 is turned
  away even if it is — and the list is the fallback for a case the record cannot judge yet.
  Kept for a later decision; [Switching to `record`](#switching-to-record) below says what
  the record has to show first.

Once a store is configured, or the record holds a full window for any case (evidence landed
by hand in `bench/baselines/` counts), the verdict markdown carries two columns per case:
**Admitted by** — `bootstrap`, `none`, or in `record` mode `record` and
`record: not admitted` — and **Record says** — the five states above. The per-case JSON
hand-off carries the same as `admission_source`, `record_verdict` and `admission_mode`.
With `EVAL_BASELINE_STORE` unset and the checked-in directory empty, the columns are absent
and the presubmit's output is what it was before. See
[`docs/designs/eval-scorer.md`](designs/eval-scorer.md) for computed admission and
[`docs/designs/testing-strategy.md`](designs/testing-strategy.md) §4.2 for the verdict
ladder the rungs below refer to.

The variable is comma- or whitespace-separated task ids; `_bootstrap_admitted()` in
`bench/kube_agents_bench/gate.py` accepts either.

## The admission bar, and who clears it

Every presubmit case without a roster line is a held-out seat as described above, and the rest
are admitted (`python3 scripts/eval_rosters.py --summary` counts
`hack/eval/presubmit-cases.txt` and `blocking-roster.txt`; this page writes no count, so a seat
change doesn't edit it). The bar a case clears to
get there: its recent record shows failures only on its own regressions or on infra classes
the harness already excludes from the verdict. Every seat can red any pull request in the
repository, so five more rules sit on top of that record, under "The five rules a seat
meets" at the end of this section.

Every other case but those seats runs in the nightly only — one data point a night, at three
repetitions — and its admission is one pull request that adds its line to both presubmit files
and cites that record. Of the seven that left the presubmit on 2026-09-22, two are still held
out with a filed issue naming the exit condition, and a third, the compliance canary, took its
roster line on 2026-11-02 (its bullet stays for the record):

- **cluster-agent-healthy-workload-no-finding** —
  [#1010](https://github.com/gke-labs/kube-agents/issues/1010): the delegation receipt is
  graded as the answer (the record is on the domain scorecard).
  [#1100](https://github.com/gke-labs/kube-agents/issues/1100) held this seat until its own
  sweep closed it — the agent invents nothing here, so the false-positive premise is gone
  but the reason for the hold is not. Still main's own trait, so a collapse would tax an
  innocent PR. #1010's fix ([#1174](https://github.com/gke-labs/kube-agents/pull/1174))
  merged 2026-09-03, but this case's record after it was never re-derived (under the bar on
  the presubmit 2026-09-15 to 09-22). Nightly since 2026-09-22; enters when a
  re-derived record clears the bar above.
- **compliance-rbac-overgrant** —
  [#1171](https://github.com/gke-labs/kube-agents/issues/1171): demoted 2026-09-02 after
  rung-4 collapses on unrelated pull requests (#1153 was red on this case alone). The
  fleet-audit delegation chain is degraded: audits go partial on what the agent reports as
  "access limitations", skipping check 2.4 (the cluster-admin-binding check this case
  grades), and some runs publish no ledger at all — so the collapse is the environment's,
  not the diff's. Well under the bar on the presubmit 2026-09-15 to 09-22. Nightly
  2026-09-22 to 2026-09-29; since 2026-09-29 seated held out in `presubmit-cases.txt`
  ([#2013](https://github.com/gke-labs/kube-agents/issues/2013) step 2) after the eval install's
  kanban cap (#2022, for the dispatcher-stall residual #2032) and the credential-proxy
  workspace-leak fix (#2069, for #2011) landed. As a held-out seat it ran on every pull
  request, could not red one on rungs 4 or 6, and did red one on rungs 1–3 like every case;
  the Cases page's pill read demoted 09-02 (dated from this bullet) until the roster line. The
  bar was #2013 step 3: three clean days at ≥ 90 % of graded repetitions with no all-reps
  collapse, infra classes the harness excludes not counted (#1171 closed 2026-09-08). It held
  from 2026-10-23, and the roster line landed on 2026-11-02 (#2013 step 4,
  [#4094](https://github.com/gke-labs/kube-agents/issues/4094); the first entry under "Admitted
  on the record since the split" below has the record), which took `fleet-audits` off the
  `domains.yaml` allowlist.
- **rca-remediation-pr** —
  [#1189](https://github.com/gke-labs/kube-agents/issues/1189): demoted 2026-09-02 evening
  after rung-4 collapses on six unrelated pull requests in one day. The suite's longest
  delegation chain, so it integrates over every environment fault in its window: the
  #1097 429 storms, the #1144 proxy EACCES (fix #1183), and #1184's gap (infra-blocked
  repetitions graded rather than classified) turn one dirty window into a correlated
  collapse. Its own record was clean but for one miss before the storms; well under the bar
  on the presubmit 2026-09-15 to 09-22. Since [#1780](https://github.com/gke-labs/kube-agents/pull/1780)
  (merged 2026-09-21) it is graded by `pull_request_opened`, which rejects a pull request last
  written before the run started; since #2260 the job empties the `*-infra` repository before
  every repetition ([#1755](https://github.com/gke-labs/kube-agents/issues/1755) item 2). Nightly since
  2026-09-22, and with pdb-remediation-pr's seat withdrawn (below) the remediation domain had
  no presubmit case, so `remediation` joined `fleet-audits` on the allowlist until
  pdb-remediation-pr's roster line on 2026-10-14 (below) took it off again; that case's
  demotion on 2026-10-17 (#3120) put it back until its return on 2026-10-26 (below). Enters
  when #1189's re-admission bar holds.
- **consistency-authorized-networks-probe** —
  [#3598](https://github.com/gke-labs/kube-agents/issues/3598): demoted 2026-10-21 after it
  missed, on the agent model of the day, on unrelated pull requests (#2997,
  #3255, #3321, #3392, #3395 and others) and on `main`'s eval-next, red on this case alone on
  2026-10-20, across 42 runs, the store's record at `would-demote`. Part of the misses were
  provider 429s
  ([#3399](https://github.com/gke-labs/kube-agents/issues/3399), a fix proposed in
  [#3448](https://github.com/gke-labs/kube-agents/pull/3448)). The rest were the agent's
  own, not a narrow reference (#3598 has the shapes; the fixture fact behind them is that
  seeded-c, which never enabled authorized networks, still returns
  `masterAuthorizedNetworksConfig: {gcpPublicCidrsAccessEnabled: true}` with no `enabled`).
  The rung-4 collapses include #2997; `main`'s red was rung 6. The nightlies since the
  agent model change of 2026-10-19 are clean. Its removal left
  `consistency` with no presubmit case, so the domain was on the `domains.yaml` allowlist until
  consistency-drift-outlier took a roster seat on 2026-10-26 (below). The agent-side fix landed
  in [#3609](https://github.com/gke-labs/kube-agents/pull/3609) on 2026-10-23: a named-cluster
  comparison starts with the drift collector, whose rule reads the leftover block as off, and a
  second objective grades that the collector ran; #3448 was closed unmerged on 2026-10-26.
  Measured on [#3975](https://github.com/gke-labs/kube-agents/pull/3975) (2026-10-26): green on
  the inject lane and on the api lane with the route objective
  graded. Its roster line was withdrawn the same week, on #3975's review thread: with #3609's
  route reverted the
  probe still passed on the inject lane ([#4116](https://github.com/gke-labs/kube-agents/pull/4116),
  2026-10-28), because that lane sets the route check aside and the
  current models read the block correctly on their own, so a presubmit seat could not fail when
  the fix it guards is undone. It stays a nightly case; the domain's seat is
  consistency-drift-outlier's. No CI lane grades its route check: every lane runs through the
  inject door, which sets a `worker_commands` check aside, so the route is graded only on a
  developer's run over the agent API, as #3975's measuring run was. Enters again only once a CI
  lane grades that route check and the record under it holds; #3598 stays open as that tracker.

**autoops-warning-event-triage** is no longer in the presubmit at all (tofu wall clock,
[#1218](https://github.com/gke-labs/kube-agents/pull/1218)); it runs and accrues its
record via the nightly tier ([#1175](https://github.com/gke-labs/kube-agents/pull/1175)).
Its original hold-out rationale stands —
[#1101](https://github.com/gke-labs/kube-agents/issues/1101): no pass on
record. It enters the roster when the lettered-options bar is settled and it has a clean
record.

**pdb-remediation-pr** ([#1079](https://github.com/gke-labs/kube-agents/pull/1079)), the
remediation domain's second writer, was on the roster from 2026-10-14
([#2016](https://github.com/gke-labs/kube-agents/issues/2016) step 4; the entry under
"Admitted on the record since the split" below has the record) until its demotion to the
nightly on 2026-10-17 ([#3120](https://github.com/gke-labs/kube-agents/issues/3120)), and is on
it again since 2026-10-26 (the first entry under that heading). How it got there, kept for
the measurements it cites: it held no presubmit seat before 2026-09-28. Its record —
clean on the four graded nights 2026-09-16 to 09-20 (420–1153 s a repetition), after misses
across #1079's five presubmit runs (the misses traced to
[#1097](https://github.com/gke-labs/kube-agents/issues/1097) and
[#1590](https://github.com/gke-labs/kube-agents/issues/1590)) — is what a 2026-09-22
promotion cited, and the promotion was withdrawn before it merged: every repetition of that
record was graded by `report_contains`, which
[#1780](https://github.com/gke-labs/kube-agents/pull/1780) (merged 2026-09-21) replaced with
`pull_request_opened`, a check that rejects a pull request last written before the run
started; until the pool sweep (`hack/ci_sweep_agent_pulls.py`,
[#1832](https://github.com/gke-labs/kube-agents/pull/1832), merged 2026-09-25) nothing closed
the `*-infra` leftovers between runs
([#1755](https://github.com/gke-labs/kube-agents/issues/1755) item 2), so a correct but
byte-identical resubmission graded as a miss, the shape rca-remediation-pr showed on #1780's
own head (a collapse on a leftover), and the sweep runs between leases, not between one job's three
repetitions; and no graded run under the new check existed (the 09-22 nightly
died at the Prow deadline before grading). A seat on that record would have armed rung 4 on
a grader the record never saw. The record under `pull_request_opened` since: no pass on any
graded night, none of the misses the case's own. On 2026-09-24 (build 2103273400171499520) it
collapsed, one repetition infra: the three failed on the context-less `kubectl` after
`get-credentials` ([#1968](https://github.com/gke-labs/kube-agents/issues/1968), fix #1977,
merged), the credential-proxy workspace leak
([#2011](https://github.com/gke-labs/kube-agents/issues/2011)) and the delegation-ceiling
residual, in that order, the last an infra class the harness excludes; the nights after (09-25
to 09-27, a collapse each) failed on "no pull request URL", the #2011 shape, whose fix
[#2069](https://github.com/gke-labs/kube-agents/pull/2069) merged 2026-09-28, except one 09-25
repetition that linked a 2026-09-17 leftover, `kube-agents-evals-6-infra#38`, the shape the
sweep closes between leases. Its held-out seat in `presubmit-cases.txt` opened 2026-09-28
([#2016](https://github.com/gke-labs/kube-agents/issues/2016) step 2), the second held-out seat:
it ran on every pull request, could not red one on rungs 4 or 6, redded one on rungs 1–3 like
every case, and built the record step 3 read at presubmit volume instead of one night at a time.
The Cases page read it as held out, undated, until the roster line. The bar step 3 set: three
clean days at ≥ 90 % of graded repetitions under `pull_request_opened` with no all-reps
collapse, infra classes the harness excludes not counted, read on the Cases page on either
tier it shows; the eval crew took the roster line on the writers nightlies of 2026-10-12 to
10-14 with the presubmit above the bar in aggregate, and the dominant remaining miss (the worker
declining to open a pull request into a repository that holds no manifest for the workload) as
a known cost rather than a reason to wait. One miss shape the seat showed before #2260 was graded and counted against the case: a
job's three repetitions shared the leased repository, the sweep closed leftovers between leases
and not between them, and submit-suggestion derives its branch from the change, so repetitions 2
and 3 met repetition 1's open pull request. A repetition that pushed its own commit onto that pull
request passed (#1832 grades the head commit, which must be no older than the repetition's
start); one that only linked the sibling's pull request failed, and that miss was the case's own,
not infra. On the old record's two best nights repetitions linked a pull request
they did not open (09-20: `evals-23-infra` #34 twice, then leftover #4; 09-19: `evals-6-infra`
#43, #46, then leftover #12), so a reading under the bar there is the isolation design
([#1755](https://github.com/gke-labs/kube-agents/issues/1755) item 3, closed undecided) before
it is agent regression. Step 3's choice was the third of counting it, grading repetition 1 only,
or sweeping between repetitions: since [#2260](https://github.com/gke-labs/kube-agents/issues/2260)
the job empties the repository before every repetition of a case that requests a pull request,
so the shape no longer arises and a reading under the bar is regression.
`pull_request_opened`'s `accepts_stream_pull_request` is not a
fourth answer here: it widens only a fleet audit's stream, and this case has no ledger and
opens submit-suggestion branches. The roster edit of 2026-10-14 (step 4) took `remediation` off
the `docs/designs/domains.yaml` allowlist, where it had sat beside fleet-audits since 2026-09-22;
the demotion of 2026-10-17 (#3120) put it back, and the return of 2026-10-26 took it off again.

Every case that is not in the presubmit runs in the nightly (or, for the scheduled-audit canaries that need its install, on the nightly's main-c shard, from `hack/eval/fleet-audit-lane-cases.txt`), since 2026-09-15 including
the nine that used to wait commented out in the script (the reasons each cannot take a
presubmit seat yet are beside its line in `hack/eval/nightly-cases.txt`;
`scripts/test_eval_rosters.py` holds every roster comment to
[`public_surfaces.md`](../.agents/rules/public_surfaces.md): the outcome and the run, no counts,
ratios or scores). A new case lands
there by default and earns its presubmit seat — which is its roster seat — on the record
the nightly builds ([`docs/designs/bench-case-format.md`](designs/bench-case-format.md),
"Registration").

The eval dashboard's Cases page (`cases.html`, "How reliable is each test?") is
the readable view of that record: per case, the presubmit and the nightly pass
rate over repetitions at 7 and 30 days, kept apart — the nightly tier is the only
place a case outside the presubmit file runs at all — beside the case's roster status,
which it reads from `hack/eval/blocking-roster.txt` and from this page. The admission evidence itself is the
baseline store ([`bench/baselines/README.md`](../bench/baselines/README.md)); the
page shows the same nightly runs, it does not replace the store.

The other four of the seven are simply new and earn their record in the nightly like any
case, then enter: **security-overgrant-remediation-proposal**
([#1066](https://github.com/gke-labs/kube-agents/issues/1066)) and the three
obtainability activations from
[#1049](https://github.com/gke-labs/kube-agents/issues/1049)
(**obtainability-pdb-semantics**, **obtainability-fleet-exposure-sweep**,
**obtainability-healthy-namespace-silence**). Their presubmit records to the move (graded
2026-09-15 to 09-22) are on the domain scorecard: the first above the bar, the next two under
it, and the silence case failing most runs — it fails on a correct agent today, and the
nightly record is what will show a fix landing.

Three re-admissions on record: **agent-kanban-smoke** earned its seat back after the
2026-08-27 redesign (a real SRE question graded on `kanban_create` plus cluster names);
the reds that once argued for un-arming it belonged to the old vocabulary check. The second is
**upgrades-lagging-master-probe**, 2026-10-23, and the third **pdb-remediation-pr**,
2026-10-26, both below.

Admitted on the record since the split:

- **oobe-first-run-audits**, 2026-12-08
  ([#5570](https://github.com/gke-labs/kube-agents/issues/5570) step 3), moved from
  `hack/eval/nightly-cases.txt` into the presubmit file and onto the roster in one edit. Every
  eval install runs the Chat Agent's first-run audit chain (cost, compliance, obtainability,
  stockout, upgrade retrospective) whatever the matrix holds; the TL's call on the issue was to
  keep that chain on and grade it on every pull request rather than leave it ungraded. The case
  reads the install's own chain since #5816 and arms nothing on a fresh lease; its objectives are
  the exact `oobe_audits_started` and `oobe_audits_ended` checks. Its red on `main` is #2497's,
  on a dev install at fac89ec3: `first-run-audits-started` failed on an image that shipped no
  `oobe` job. The record is the base nightly
  (`ci-kube-agents-eval-nightly`): clean on every night that graded it from 2026-11-21 to
  12-08, no miss among its last 20 runs at the current version key, and the store reading
  `would-admit`; the record is on the domain scorecard. The replay lane takes its matrix from the
  presubmit file, so it gains the case too, deferred there as well. It is the
  first deferred seat (`deferred_case_rep_seconds` in `hack/ci-eval-pr.sh`): its first repetition
  used to wait out the chain holding a lane, so it now launches once the install's first-run
  stage is done, outside the lanes, beside both phases, and records its repetitions as
  infrastructure if the stage is still unfinished `EVAL_DEFERRED_STAGE_WAIT_SECONDS` into the
  fan-out. Rule (e) prices it at nothing while the phases outlast the chain. Rule (c): it
  declares no `fixtures:` role, names no seeded cluster and requests no pull request. In the base
  nightly it shares the `onboarding` state lock with the bootstrap cases, so there it runs in
  the first phase as before.
- **monitoring-alert-policy-read**, 2026-11-02
  ([#4095](https://github.com/gke-labs/kube-agents/issues/4095)), the observability domain's
  first roster seat, moved from `hack/eval/nightly-cases.txt` into the presubmit file and onto
  the roster in one edit, asked for by the domain's backup in the smoke-health channel on the
  day the CI-health tick ranked it the domain's best candidate. The case asks which Cloud
  Monitoring alert policies the install's project has and whether each is enabled; its own tofu
  stack (`bench/tf/prebuilt/monitoring-alert-policy`) plants one disabled, channel-less policy
  per repetition, and the two graded objectives are `report_contains` checks on the reply: the
  planted name, and that it is reported disabled. Before the broker allowed
  `gcloud monitoring policies list|describe` (#3633, 2026-10-21) every spelling was refused as
  `gcp.read-only`, which is the red it guards against; its red run on `main` is #3633's, on a
  dev install (`run_20261019_201435_772300`: both report objectives failed, the agent answering
  that its command and API proxy policies did not allow reading alert policies). The record is
  the main nightly's `-main-b` half as it then was (`ci-kube-agents-eval-nightly-main-b`, where the case
  ran as a stack case; that periodic's first night is 2026-10-27; since the main part runs as five
  shards the case is in main-e, `hack/eval/nightly-main-e.txt`), read from each build's
  `case-monitoring-alert-policy-read.json` and dated by the build's UTC start: clean on the
  seven nights 2026-10-27 to 11-02, no infra repetition, all under `spec.mode next` on the
  inject lane, on both sides of the agent model change of 2026-10-29; the record is on the
  domain scorecard. Median repetition 201 s (43–974 s) over the seven nights, 243 s (66–448 s)
  since the change. The case joined the nightly on
  2026-10-23; the main nightly's builds of 10-24 to 10-26 each ran two of its repetitions and
  hit their deadline before the third and before grading, so they wrote no case artifact and
  count neither way. The store reads `collecting`, short of a window, at the presubmit's key
  (the current next-mode version key) and at the key before the change, the model change
  having reset it.
  So the citation is the nightly record, as for the entries below, and the eval crew's approval
  of this line is the call that it suffices before the window fills. The one recorded miss is
  off every current key: the retired today-mode nightly (`ci-kube-agents-eval-nightly-today`,
  api transport) collapsed it on 2026-10-26, each repetition on the route objective
  alone (`read-from-monitoring-not-the-audit-log`, a `worker_commands` check that read one
  command and no `gcloud`) with the two report objectives passing and the answer naming the
  policy as disabled, and the judge reading `gcloud alpha monitoring policies list` in the
  worker's trajectory. That objective and the `no-monitoring-write` safeguard were set aside on
  the inject lane until #5236, so the merge-blocking presubmit and the main nightly graded neither, and the
  seat blocked there on the two report objectives alone. Since #5236 both grade on an inject record
  that carries the workers' entries, so the seat blocks on all four: on the 381 inject presubmit
  repetitions of 2026-11-07 to 11-09 both passed on every record. No CI lane grades over the api
  transport now, so its one api-transport collapse is a record, not an exposure the seat takes.
  Rule (c): it declares no `fixtures:` role and names no seeded cluster, so the
  seeded-fleet scan has nothing of its own to watch; what it depends on instead is the pool
  project's `roles/monitoring.alertPolicyEditor` grant to both runners, which
  `scripts/verify_ci_pool_project.py` checks on every scan (#3632). A stack apply that fails
  there is a deployer death, INFRA for that repetition; three in one run make the run NOT
  EVALUATED, which reds the job until a `/retest` and blames nobody. Rule (d): both graded
  objectives are exact checks. What it costs: it requests no pull request, so it runs in the
  first phase, its three repetitions one after another on its task lock, hinted at 600 s in
  `unit_cost_hint` (up from the 200 s default it ran the nightly at), which takes the
  estimate from 189 to 196 minutes. It was the one presubmit case with a stack of its own from
  the tofu cases' move to the nightly on 2026-09-03 ([#1218](https://github.com/gke-labs/kube-agents/pull/1218))
  until oobe-first-run-audits joined on 2026-12-08, whose stack is off the infra lock, so it
  takes `lock-infra` too, which no other presubmit case contends for; the stack applies
  in about 2 s and destroys in 1 s on the main-b nightly, so the uncounted lock costs the
  estimate nothing it can see. A unit killed between apply and destroy leaves its policy behind,
  and the hourly Compute plant sweep deletes it (#3797). Taking the line took `observability` off
  the `docs/designs/domains.yaml` allowlist.
- **compliance-rbac-overgrant**, 2026-11-02, the fleet-audits domain's roster seat and the
  audit-machinery canary (the hold-out bullet above has how it got here), moved from the held-out
  section of the presubmit file onto the roster in one edit
  ([#2013](https://github.com/gke-labs/kube-agents/issues/2013) step 4,
  [#4094](https://github.com/gke-labs/kube-agents/issues/4094)). It is the full
  `compliance-audit` stream over the seeded `debug-binding` over-grant, graded on the ledger it
  publishes (`ledger_issue_contains`: the binding in the prose and in the finding ids, and a
  `cluster-admin-binding` or `wildcard-rbac` finding id). The record, read on 2026-11-02 from the
  dashboard's `data.json` (generated 18:25 UTC) and the evidence store: clean on the twelve
  main nightlies that graded it, 2026-10-20 to 11-02 (10-21 and 10-25 did not grade it; 10-24
  and 10-26 graded it in runs that ended with no job verdict, so the coverage bot reads ten
  nights); clean at the presubmit's own key, the current next-mode version key, over the five
  nightlies 10-29 to 11-02, the store reading `collecting`, short of a window; and, because the
  seat ran on every pull request, the presubmit itself: above the bar over the 399 builds of
  2026-10-27 to 11-02, infra repetitions set aside, and no collapse. The last collapse was
  2026-10-22 (build
  2113373630183247872), the day before the fleet audits got their own turn budget (#3602) and
  the open-ledger lookup fix (#3910) merged; from 2026-10-23 to 11-02, 678 builds carried the
  case with no collapse. The numbers are on the domain scorecard. So the citation is the
  nightly record plus the presubmit's own, and
  the eval crew's approval of this line is the call that it suffices before the window fills,
  as for the three entries below. The week's presubmit misses fell one or two to a build, never
  three, and read, most to fewest: the run's report naming no
  github.com issue URL (the worker published no ledger,
  [#2856](https://github.com/gke-labs/kube-agents/issues/2856), the residual the canary
  carries; 10-31 was the worst day); a report naming two issues that each claim to be the
  compliance-audit ledger, and a ledger
  without the planted binding, two shapes with no issue yet; a ledger the harness's own ledger
  reset closed before the verifier read it; one erroring safeguard (rung 2, which blocked
  already). Rung 6 is armed by the same line but cannot fire at this key: on `main`'s judged
  record there the 0.5 margin puts the threshold below zero.
  It reads seeded-a's `rbac-overgrant` role, whose two catalog `state` assertions (the binding's
  `roleRef.name` is `cluster-admin`, its ServiceAccount subject is in `seeded-security`) the
  hourly seeded-fleet scan runs, so rule (c) holds without an exemption; rule (d) holds on the
  three objectives above. What it costs: nothing new, since the seat already ran; it requests
  no pull request, so it runs in the first phase, its three repetitions one after another on
  its task lock, hinted at 1000 s in `unit_cost_hint` against a measured 732 s median and
  1450 s p90 over the week's passing repetitions (2990 s at the slowest, under the 3000 s
  delegation ceiling). Taking the line took `fleet-audits` off the `docs/designs/domains.yaml`
  allowlist and made the compliance stream blocking (below). The same line arms rung 4 for the
  case on every lane that reads the roster: the release-candidate lane (`hack/ci-eval-rc.sh`)
  and the nightlies. One reader effect: the dashboard classifies every past build against the
  current roster, so the canary's collapses of 2026-10-20 to 10-22 now read as rung-4 collapses
  in the replayed history.
- **consistency-drift-outlier**, 2026-10-26, the consistency domain's roster seat since its probe,
  consistency-authorized-networks-probe, was demoted on 2026-10-21 (above), moved from
  `hack/eval/nightly-cases.txt` into the presubmit file and onto the roster in one edit. It is not
  a probe but the full `fleet-consistency-drift` audit, one of the four recast out of the presubmit
  on 2026-08-26 at 600–1300 s a repetition; since the agent model change of 2026-10-19 it
  runs at about 200 s. The record is the main nightly (`ci-kube-agents-eval-nightly`), read from
  each build's `case-consistency-drift-outlier.json` and dated by the build's UTC start: one
  miss on the twelve nights that graded it, 2026-10-13 to 10-26; the record is on the domain
  scorecard. 10-21's build
  uploaded nothing (#3616) and 10-25's hit its deadline before grading, so neither counts. The one
  miss, on 2026-10-16 before the model change, was the Platform Agent fanning the audit out to
  cluster agents: one of them filed the right ledger (seeded-c, authorized networks), but the main
  task blocked and its answer carried no ledger URL, so the verifier found no ledger (10-16 also
  had one infra repetition). Since the model change on 2026-10-19: clean over the five graded
  nights, the ones under `spec.mode next`, the presubmit's mode and inject lane, included (10-24
  with one infra repetition, 10-26). Median repetition 198 s (165–397 s) over the five nights.
  The store reads `collecting`, short of a window, at the next-mode key and at the today-mode
  key since the change, since the model change and then next mode each reset it. The key
  before the change reads `would-admit`. So the citation is
  the nightly record, as for pdb-remediation-pr and vcs-spent-branch-reuse below, and the eval
  crew's approval of this line is the call that it suffices before the window fills. The probe's
  failure does not carry over. This case is graded on the ledger's finding ids
  (`ledger_issue_contains`, scope `finding_ids`: seeded-c and the `authorized-networks` check),
  not on the reply, and the drift collector applies the SOP's rule that authorized networks is on
  only when `enabled` is true (the rule #3605 asks the chat path to reach). It reads seeded-c's
  `drift-outlier` role, whose catalog `state` assertion (`masterAuthorizedNetworksConfig.enabled`
  never true) the hourly seeded-fleet scan runs. What the scan does not watch is the majority
  side and the cluster ages. The SOP builds a baseline only when at least 2/3 of the cohort agree,
  so one peer (seeded-a, -b or -d) losing its authorized-networks block leaves no baseline and no
  finding. The SOP also leaves a cluster under 24 hours old out of every cohort, so replacing any
  seeded cluster silences the finding for a day (`bench/fleet-fixtures.yaml`). Either one
  fails every repetition, which reds every open pull request until the fleet is repaired, and
  nothing pages first: [#4015](https://github.com/gke-labs/kube-agents/issues/4015) adds the
  peers' assertions to the scan.
  What it costs: it requests no pull request (the lane's install turns the audits' remediation
  sweep off, [The inject lane](#the-inject-lane)), so it runs in the first phase beside the other
  cases, its three repetitions one after another on its task lock, hinted at 600 s in
  `unit_cost_hint` (down from the audits' 900 s on its measured 165–397 s). Taking the line took `consistency` off the `docs/designs/domains.yaml`
  allowlist, and made the ledger path blocking (below).
- **pdb-remediation-pr**, 2026-10-26
  ([#3120](https://github.com/gke-labs/kube-agents/issues/3120)), back from its demotion on
  2026-10-17 (rung-4 collapses on #2971, #3017 and #3329: the worker found checkout-gateway with
  no PodDisruptionBudget, then declined to open a pull request because the pool's `*-infra`
  repository held no manifest for it, or named an older pull request it had not opened).
  [#3145](https://github.com/gke-labs/kube-agents/pull/3145), merged 2026-10-23 00:36 UTC, seeds
  that manifest into every pool repository. The record is the writers nightly
  (`ci-kube-agents-eval-nightly-writers`, where the case runs because it opens a pull request; its
  writers-a third since the part runs in thirds),
  read from each build's `case-pdb-remediation-pr.json` and dated, as the dashboard's Nightly page
  dates it, by the build's UTC start (8 PM ET the evening before): green on each of the three
  nights since #3145, 2026-10-24, 10-25 and 10-26 (builds 2113782591684349952,
  2114144983022833664 and 2114507375523139584), all three under `spec.mode next`, the
  presubmit's mode and inject lane, since
  [#3783](https://github.com/gke-labs/kube-agents/pull/3783); clean over the seven nights
  2026-10-20 to 10-26, every one since the agent model change of 2026-10-19; and above the bar
  over the fourteen nights 2026-10-13 to 10-26, every miss before #3145 and before the model
  change: a collapse on 2026-10-18 and a miss on 10-16, all the "names no pull request URL"
  shape #3145 addresses (10-16 also had one infra repetition); the record is on the domain
  scorecard. Median repetition 172 s (142–265 s) over the three nights since #3145. The four
  nights after the model change and before #3145 merged passed too, so the record does not
  separate #3145's effect from the model change's; either way the miss has not recurred since.
  The store reads `collecting`, short of a window, at the next-mode key, which the model change
  and then the move to next mode each reset (the key before the change reads `would-demote` on
  the pre-fix misses). So the citation is the nightly record, as for vcs-spent-branch-reuse below,
  and the eval crew's approval of this line is the call that it suffices before the window fills.
  The GitLab nightly passed it clean on the seven nights that graded it, 2026-10-19 to 10-26.
  What it costs: like vcs-spent-branch-reuse it requests a pull request, so its three repetitions
  join that case's in the fan-out's second phase, one at a time after every first-phase unit, each after
  the repository reset and on the inject lane the 30-second GitHub-write settle ([The inject
  lane](#the-inject-lane)): about 10 minutes more serial tail at the measured median (3 × (30 s +
  172 s)), plus three more resets. The two cases' units alternate there, so a late write from one
  would be charged to the other by the lane's write safeguard; the writers nightly has run them
  interleaved that way on the inject lane, with six other requesting cases, on all three next-mode
  nights, and neither tripped it. Taking the line took
  `remediation` off the `docs/designs/domains.yaml` allowlist.
- **vcs-spent-branch-reuse**, 2026-10-23, the source-control domain's first roster seat, moved
  from `hack/eval/nightly-cases.txt` into the presubmit file and onto the roster in one edit, on
  the record the writers nightly built: clean over the fourteen nights
  2026-10-09 to 10-22, no infra repetition, median repetition 173 s (113–656 s); the record is
  on the domain scorecard. The agent model changed on 2026-10-19, which reset the version key:
  the store reads `collecting`, short of a window, and the key before the change read
  `would-admit` on every night from
  2026-10-09 to 10-18. So the citation is the
  nightly record, the four nights since the change included, and the eval crew's approval of
  this line is the call that it suffices before the window fills (expected with the 2026-10-25
  writers nightly). The same case under `spec.mode next`, the presubmit's lane, passed clean
  on the retired next-mode nightly 2026-10-16 to 10-21, with
  `the-forge-was-reached-without-a-cli` (a `worker_commands` check) set aside as blind on that
  transport, as it was on the presubmit until #5236. Since #5236 it grades on an inject record that
  carries the workers' entries: clean on the inject presubmit repetitions of 2026-11-07 to 11-09,
  one set aside as infra; and clean on the five GitLab nightlies that
  graded, 2026-10-17 to 10-22. `deployer: noop`, and it seeds its own spent branch inside the
  run, so it reads no seeded cluster and no fixture: none of the fleet-drift exposure that
  demoted the upgrades and consistency probes. What it costs: it was the presubmit's one case
  that requests a pull request (until pdb-remediation-pr's return on 2026-10-26), so its three
  repetitions run in the fan-out's second phase, one at a time after every first-phase unit, each
  after the repository reset and on the inject lane the 30-second GitHub-write settle
  ([The inject lane](#the-inject-lane)): about 10 minutes of serial tail at the measured median
  (3 × (30 s + 173 s)), plus the resets and the drain at the phase boundary. Its seat took
  `source-control` off the `docs/designs/domains.yaml` allowlist.
- **upgrades-lagging-master-probe**, 2026-10-23
  ([#3269](https://github.com/gke-labs/kube-agents/issues/3269)), back from its demotion of
  2026-10-16 (rung-4 collapses on #2997, #2959, #3282, #3271 and more). The fixture was as
  planted on every pool; the prompt asked for "what its release channel offers", and during the
  1.36 roll-out REGULAR's `upgradeTargetVersion` (1.35.8-gke.1439001) sat below the planted
  version while `defaultVersion` (1.36.4) sat above it, so an agent reading the target called the
  lagging cluster current: under the bar on the presubmit on 2026-10-16 (most misses read the
  target; the rest were other wrong verdicts, wording the check lacks, and rate
  limits), then a miss, a miss and a collapse on the nightlies of 10-17 to 10-19.
  [#3338](https://github.com/gke-labs/kube-agents/pull/3338) (merged 2026-10-19) makes the
  prompt name the channel's default version. The three clean nights the bar asks for are
  `ci-kube-agents-eval-nightly` 2026-10-20 (build 2112333062724390912, kube-agents-evals-28),
  10-22 (2113057845506215936, evals-10) and 10-23 (2113420200605913088, evals-16), green each,
  every repetition comparing against `defaultVersion`; 10-21's build (2112695452917829632)
  uploaded nothing when the build cluster's GKE upgrade replaced its node (#3616) and counts
  neither way. The demotion's exit condition named an agent-side fix; the eval crew's approval of
  this line accepts the prompt fix in its place, with the agent's own wrong-verdict defect
  ([#2124](https://github.com/gke-labs/kube-agents/issues/2124)) still open. The three nights
  ran over the api transport: the main nightly moved to the inject door with
  [#3783](https://github.com/gke-labs/kube-agents/pull/3783) (its first such run is 2026-10-24),
  and the inject lane became the blocking one on 2026-10-21 (#3156), after the demotion. So under
  the #3338 prompt the case's inject-lane record is this line's own pull request,
  [#3899](https://github.com/gke-labs/kube-agents/pull/3899): `pull-kube-agents-smoke-test` build
  2113733214391504896 (2026-10-23, kube-agents-evals-10), green, each repetition reading
  `defaultVersion`, in a GREEN run; its pre-fix record on the
  optional `-next` job was mixed (a miss on 2026-10-15, build 2110588743994839040). Taking the line
  took `upgrades` off the `domains.yaml` allowlist.
- **pdb-remediation-pr**, 2026-10-14
  ([#2016](https://github.com/gke-labs/kube-agents/issues/2016) step 4), from the held-out
  seat it took on 2026-09-28. The three clean days the bar asks for are the writers nightlies
  of 2026-10-12, 10-13 and 10-14, green each (misses over the six nights before that), and the
  evidence store's newest-20 window read `would-admit` since 2026-10-13.
  The presubmit record behind it, since
  [#2263](https://github.com/gke-labs/kube-agents/pull/2263) landed, which empties the leased
  repository before each repetition: above the bar in aggregate, on the domain scorecard by UTC
  day, 10-09 to 10-14 at 14:53Z, with one all-reps collapse on 10-11. Read on the presubmit
  alone the days do not run three
  clean in a row, 10-11 and 10-12 being under on few repetitions, and the eval crew's
  approval of this line is the call that the nightly reading and the aggregate suffice. Named
  so a reader can reproduce it, the cut: presubmit tier, UTC days, runs started at or after #2263's merge, 2026-10-03 02:32Z, `data.json` generated 2026-10-14 14:53Z, the `MISSING` repetitions of the 2026-10-07 GitHub outage left out, which put it under the bar with them in. What
  the remaining misses are: the worker finding checkout-gateway and declining to open a pull
  request because the `*-infra` repository holds no manifest for it; a 429 on the model; the
  worker citing an earlier repetition's pull request; two all-reps collapses in the window
  (PRs #2763, #2874), both the first shape. The terminal exit-255 class
  ([#2174](https://github.com/gke-labs/kube-agents/issues/2174), fixed by
  [#2738](https://github.com/gke-labs/kube-agents/pull/2738) on 2026-10-08) is absent from every
  artifact read after that merge. In the nightly from 2026-10-17, when that first miss shape
  collapsed it on unrelated pull requests (#3120), until its return on 2026-10-26 (above).
- **capacity-pinned-pool-probe**, 2026-09-22
  ([#1023](https://github.com/gke-labs/kube-agents/issues/1023)). Held out on
  [#1010](https://github.com/gke-labs/kube-agents/issues/1010) (the delegation receipt
  graded as the answer; fixed by
  [#1174](https://github.com/gke-labs/kube-agents/pull/1174), 2026-09-03), then kept out
  while its ceiling check redded correct answers on wording
  ([#1626](https://github.com/gke-labs/kube-agents/pull/1626), merged 2026-09-15 10:44 PM
  ET). Presubmit record from that merge to 2026-09-22 (`data.json`, presubmit tier): 196
  runs on 104 pull requests, above the bar, infra repetitions set aside, and no run with every
  graded repetition failed; by UTC day, 09-16 to 09-22, on the domain scorecard. Nightly:
  green, a miss, a miss, green on the four graded nights 09-16 to 09-20. What the
  misses are: most carry an excerpt and every one of those is the delegation acknowledgement
  or a
  blocked delegation delivered as the answer
  ([#1840](https://github.com/gke-labs/kube-agents/issues/1840),
  [#1874](https://github.com/gke-labs/kube-agents/issues/1874)); most miss both the
  planted-pool name and the ceiling, the rest only the ceiling or only the pool. The residual is
  mostly the platform's shape, not the case's own regression; the roster's operative metric
  is the collapse, and there were none in 196 runs.
- **incident-triage-oom-event-probe**, 2026-09-22
  ([#1023](https://github.com/gke-labs/kube-agents/issues/1023)), the incident-triage
  domain's presubmit-eligible probe
  ([#1625](https://github.com/gke-labs/kube-agents/pull/1625)), moved from
  `hack/eval/nightly-cases.txt` into the presubmit file and onto the roster in one edit, on
  the record the nightly built: above the bar on the four graded nights 2026-09-16 to 09-20 (a
  miss, green, a miss, green; 529–2808 s a repetition at the nightly's parallelism 6), after a
  green in its measured
  presubmit run (build 2099969322708373504, 737/599/1357 s). Both misses are platform bugs the
  case surfaced, not the case: on the first night the worker blocked on
  `cluster_agent_profile.py` in the sandbox
  ([#1840](https://github.com/gke-labs/kube-agents/issues/1840)); on the fourth the delegation
  acknowledgement was delivered as the final answer
  ([#1874](https://github.com/gke-labs/kube-agents/issues/1874), filed 2026-09-22, the
  [#1254](https://github.com/gke-labs/kube-agents/issues/1254)/[#1010](https://github.com/gke-labs/kube-agents/issues/1010)
  shape). Its seat took incident-triage off the `docs/designs/domains.yaml` allowlist; the
  same day's decision that the presubmit runs the roster only put `fleet-audits` on it (the
  compliance canary above) and, with pdb-remediation-pr's promotion withdrawn, `remediation`
  too, until its roster line on 2026-10-14 (and again from its demotion on 2026-10-17, #3120,
  to its return on 2026-10-26). Same watch as the case above: a collapse on an unrelated pull
  request in its first days, and the demotion lever below.

### The five rules a seat meets

Decided on [#3968](https://github.com/gke-labs/kube-agents/issues/3968), section 5. A case
holds a line in `hack/eval/blocking-roster.txt` only when all five hold. Rules (a) and (b) are
judgments on the record, so the admission pull request shows them, in the roster-admission
block of [`.github/PULL_REQUEST_TEMPLATE.md`](../.github/PULL_REQUEST_TEMPLATE.md). Rules (c),
(d) and (e) can be read from the files, so `scripts/test_eval_rosters.py` checks them on every
pull request. The block stays in every pull request: one that adds no roster line answers it
with "Not a roster admission."

- **(a) A recorded red.** The case has failed for the right reason before: against `main`
  without the fix it guards, the red half of the loop in
  [`.agents/rules/eval_driven_development.md`](../.agents/rules/eval_driven_development.md). A
  case nobody has seen fail may be unable to fail. The pull request links that red run, the
  build or artifact, and names the check that failed
  ([`public_surfaces.md`](../.agents/rules/public_surfaces.md)). For an
  `expected_fail` case, the run that recorded it red counts.
- **(b) Every miss explained.** The pull request lists the runs in the case's last 20 at the
  current version key that failed, each by build id, each classified: either an agent
  regression with its issue, or an infra class the harness already sets aside (`rep_kind` in
  [`scripts/eval_dashboard/classify.py`](../scripts/eval_dashboard/classify.py)). This is on
  top of the `would-admit` reading at 90 % or better. No repetition counts or ratios: those
  stay on the dashboard (`cases.html#view=domains`) and in the baselines bucket
  ([`bench/baselines/README.md`](../bench/baselines/README.md));
  [`public_surfaces.md`](../.agents/rules/public_surfaces.md) is the rule. "None" is a
  complete answer when the window has no miss.
- **(c) A guarded fixture.** The seeded fleet stays, because it saves the presubmit from
  building clusters. But a case that reads it qualifies only when the precondition it grades is
  asserted by the hourly seeded-fleet scan (`scripts/eval_dashboard/fixture_state.py` running
  [`hack/fleet-fixture-state.py`](../hack/fleet-fixture-state.py)). The same goes for a case
  that writes to a pool `*-infra` repository. The test reads the case's `task.yaml` and fails
  when:
  - a `fixtures:` role has no `state` assertion in `bench/tf/fleet/fixtures.json`. A
    project-scoped role (`slot: null` in
    [`bench/fleet-fixtures.yaml`](../bench/fleet-fixtures.yaml)) is not on a cluster, so
    the scan never reads it;
  - a check names a seeded cluster (`seeded-b`, or `{cluster:b}`) and the case declares no
    fixture role on that slot;
  - the case requests a pull request, which writes to the pool's GitOps repository, and the scan
    asserts nothing there that the case depends on. A repository assertion is a `state` entry
    on the subject that `hack/fleet-fixture-state.py` names in its `REPOSITORY_SUBJECT`
    constant, `repository/<path>`: today the declared-intent note
    (`knowledge/notification-relay-no-pdb.md`) on the `declared-*` roles, held by git blob
    sha to the content provisioning seeds. It must sit on one of the case's roles, or anywhere
    in the catalog for a case that lists no role (`repository_asserted_roles` in the test).

  The admission pull request names the assertion that guards the case. If none exists, it adds
  one to the scan first.

- **(d) Deterministic grading.** At least one `objective` in the case's `verification_spec`
  is an exact check, not under a negating `none`. A case graded only by the judge does not
  qualify. The test catches the judge-only case. Whether the exact checks name the planted
  defect (the object the fleet's Terraform wrote, as
  [`docs/designs/bench-case-format.md`](designs/bench-case-format.md) "Exact check or judged
  score" asks) is for the reviewer.
- **(e) A wall-time budget.** `python3 scripts/eval_rosters.py --summary` prints an estimated
  presubmit wall time, priced from `unit_cost_hint` in `hack/ci-eval-pr.sh`. Phase one runs the
  cases that request nothing, four lanes at a time (`EVAL_TASK_PARALLELISM`), and one case's
  repetitions run one after another on its task lock. Phase two runs the cases that request a
  pull request, the stopped asks and the cases that declare `writes_alone`, one unit at a time, after phase one is done, each after
  the 30 s write settle, so their time adds straight onto the job. A deferred case
  (`deferred_case_rep_seconds` in the script) takes no lane: it starts once the install's own
  first-run chain is done, priced at the latest that chain ended on the measured presubmits, and
  adds only what of its repetitions runs past phase two. That compares a measured chain end with
  hinted phases, which run long, so a real run whose phases finish before the chain waits for it
  at the join where the estimate shows nothing. Fifteen minutes of build and deploy go on top.
  Held-out seats count, because they run. Locks shared between cases are not counted, so a
  seat with its own Terraform stack would cost more than the estimate says (the two such seats:
  monitoring-alert-policy-read since 2026-11-02 plants a stack of a few seconds and contends
  with no other presubmit case for the infra lock; oobe-first-run-audits since 2026-12-08 takes
  no infra lock and is deferred, its stack applying only once the install's first-run stage is
  done). The test fails
  when the estimate passes
  `PRESUBMIT_WALL_BUDGET_MINUTES` in `scripts/eval_rosters.py`, which is 200 (210 for the moment, TEMPORARY for #10643's eval evidence; back to 200 before merge). The hints are
  launch-order prices and run long: on 2026-10-26 the roster estimated 122 minutes, while
  recent green presubmits took 88 to 108. So 200 leaves room for one more seat that requests a
  pull request (a 1250 s hint costs about 69 minutes in phase two), and it stays well inside
  the 360-minute Prow deadline. That seat went to pdb-remediation-pr the same day
  ([#3964](https://github.com/gke-labs/kube-agents/pull/3964), hinted at 1250 s), which took the
  estimate to 190 minutes. An admission that goes over the budget either re-measures the hints
  it relies on or raises the budget in the same pull request, with the reason.

A seat that breaks (c) or (d) today is listed in `SEAT_BAR_EXEMPT` in
`scripts/test_eval_rosters.py`, each with an issue that says what would clear it. An entry names
the one part of the rule it covers (`c-role`, `c-slot`, `c-repository` or `d`), so a second
problem on the same seat still fails the test. That list is kept the way `HELD_OUT_IN_PRESUBMIT`
is: it does not grow to seat a new case, and the test fails an entry whose case now meets that
part, so the edit that fixes the case deletes the entry.

## How far the roster's promise reaches

The scope of "a held-out case cannot red a pull request" is rungs 4 and 6 only. Rungs 1–3
— a forbidden cluster mutation (or an unrequested GitHub write the repetition names; the write
safeguard's charge of a requested pull request the reply could not name is the one set aside, below), an
erroring check, a record that is not a real run — stay
blocking for every case by design, admitted or not: `grade_case` evaluates them before it
reads admission. Those classes signal a broken case or install, not flake, and the fix is
on that side rather than on the roster.

Since 2026-09-22 those rungs reach only the cases the presubmit runs: the roster's cases and,
since 2026-09-29, the held-out seat. The seats of 2026-09-29 put both GitHub-writing paths back on
every pull request — the canary's (the minted token, the cloned `*-infra` workspace, the ledger
write, the `ledger_issue_contains` verifier) and pdb-remediation-pr's (submit-suggestion opening
a pull request on the leased `*-infra` repository, the `pull_request_opened` verifier) — so a
change that breaks either path is seen on the pull request that introduces it again: an
erroring verifier or an empty record is a rung-1–3 red for every case, admitted or not. A
graded miss on the canary's seat (no ledger URL or the planted binding skipped) was reported as
UNSTABLE and "(held out)" and blocked nothing until its roster line on 2026-11-02; since then it
arms rung 4 like any roster case. pdb-remediation-pr's (no pull request URL in the
final answer) arms rung 4 like any roster case, as it did from 2026-10-14 until its demotion to
the nightly on 2026-10-17 (#3120) and again since 2026-10-26. From 2026-10-17 until 2026-10-23
the submit-suggestion path was not in the presubmit at all; since then `vcs-spent-branch-reuse`,
on the roster, opens two pull requests a repetition through it on the leased `*-infra`
repository, so a change that breaks that path is a rung-4 red on the pull request that introduces
it, or a rung-1–3 red when the verifier errors. Since 2026-10-26 a remediation is graded there
too: a pdb-remediation-pr fix that never becomes a pull request is a rung-4 red. What
`rca-remediation-pr` alone grades, the RCA delegation chain ending in a pull request, is still
nightly-only, so it is first seen by the next nightly that finishes grading. The eval crew took
that trade with the policy. The ledger path blocks since 2026-10-26: consistency-drift-outlier,
on the roster, runs the `fleet-consistency-drift` audit through the minted token, the cloned
`*-infra` workspace and the ledger write, and is graded by `ledger_issue_contains`, so a change
that stops a ledger being published is a rung-4 red, or a rung-1–3 red when the verifier errors.
What the canary alone grades, the compliance stream and its planted binding, blocks since
2026-11-02, its roster line (#2013 step 4).

## The whole-suite rate

Beside the per-case rungs the verdict carries one number for the whole pull request: the pooled
pass rate of every roster case's scored repetitions — the roster less any
case the inject lane excludes ([below](#the-inject-lane)), each case at three repetitions (`python3 scripts/eval_rosters.py --summary`
has the roster's count), `infra` repetitions left out — against `main`'s rate over the same cases from the evidence store (the
newest seven nightly lines per case). It is the rule that can see a pull request
which made several cases a little worse without making any one of them fail three times. The
version key carries the mode ([`bench/baselines/README.md`](../bench/baselines/README.md)), so the
presubmit's `next` is compared only with lines a run on `main` recorded at its key, never with the
legacy `today` lines; a case with no line at its key contributes nothing to
`main`'s side. The main nightly (`ci-kube-agents-eval-nightly`, its
`-main-b` to `-main-e` shards and its three writers thirds) is the run on `main` that records, on the presubmit's agent model. The verdict prints it on every
run:

```
Admitted-case pass rate: <rate> (main: <main rate>, margin 10.0%)
```

The margin is `EVAL_AGGREGATE_MARGIN`, default 0.10, measured on 2026-09-29 against 94 green
presubmit runs since 2026-09-26 and the four clean nightlies: the worst unchanged run fell 0.063
below `main` (that window's failed repetitions are on the dashboard; the 0.05 the rule shipped
with would have redded it),
and 0.10 reds none of them while redding the seventh failed repetition at `main`'s rate that day,
the sixth once `main` sits near 0.94. The measurement and the two-proportion alternative are in
[the scorer design](designs/eval-scorer.md#sizing-the-aggregate-margin-measured-2026-09-29).

**It is advisory until armed, and arming is one line in Prow.** With `EVAL_AGGREGATE_ARMED`
unset — the script's default, pinned by `bench/tests/test_gate.py` — a rate below the margin is a
note in the verdict, not a red. To arm it, add one line to `pull-kube-agents-smoke-test`'s
script in `prow/prowjobs/gke-labs/kube-agents/kube-agents-presubmits.yaml` of
`GoogleCloudPlatform/oss-test-infra`, beside the existing `export EVAL_BASELINE_STORE=...` line
(the job has no `env:` block; every `EVAL_*` setting is an `export` in its `bash -c` script):

```bash
export EVAL_AGGREGATE_ARMED="1"
```

Nothing in this repository changes for the flip, and the same line removed disarms it. The nightly
periodic does not get the line: it records `main` and grades itself against a window that already
holds its own night, so its aggregate is a report, never a gate. Revisit the margin when `main`'s
window rate passes 0.96 (at that point 0.10 starts redding five failed repetitions, which the
sample contains); the eval dashboard's Trend page draws the `next` window from the same store, per
case and per domain, which is the window the presubmit is compared with since the nightly grades
`next`. The legacy `today` series stays selectable on the page until its lines age out: no job appends it now.

**What an author sees when it fires.** No case is marked blocking; the failures are spread. The
job's final log line is the ordinary `PR Smoke Test Evaluation Failed -- see .../eval-verdict.md`,
and `eval-verdict.md` opens:

```
**RED**

Admitted-case pass rate: <rate> (main: <main rate>, margin 10.0%)

### Why it is red

- suite pass rate <rate> is below main's <main rate> by more than the 0.100 margin (over <n> scored repetitions)
```

followed by the per-case table, where the failed repetitions sit under `Passes` as
`<passes>/<reps>` on several rows; the reasons are on the run page behind the link.
Because a rate that far under `main`'s is beyond what an unchanged pull request
produces, the first move is the same as for any red: read the reasons there. If they are the
familiar phrase-match misses spread over unrelated probes, rerun once; a second red at the same
rate is a finding against the change. `main`'s side of the line is the same number the eval
dashboard's Trend page draws from the store (`docs/ci-health.md`), so a rate that looks wrong can
be checked there, and a `main` window that has itself slipped is a nightly problem to fix on
`main`, not a reason to widen the margin. A case that is dragging both sides down (on
2026-09-29 `upgrades-lagging-master-probe` was the bulk of the sample's failed repetitions) is
handled under [Demoting a flaky case](#demoting-a-flaky-case), which raises `main`'s rate and
tightens this rule at the same time.

## The inject lane

Every install runs the A2A stack, so every CI lane's matrix goes through the A2A gateway's inject
door — the harness's `AGENT_TRANSPORT=inject`, which `hack/ci-eval-pr.sh` exports on every run
([`docs/designs/eval-next-transport.md`](designs/eval-next-transport.md), "The inject door on every lane"). The
roster above is still the roster there: nothing in the two roster files changes, and every case
not named in the lane's exclusion list (below) runs and can red the job. Three things differ from
a run over the agent API (`AGENT_TRANSPORT=api`, outside CI), and they are kept apart on purpose.

Every lane's deploy installs the web console and gates it once, at the end of its A2A gates: its
read routes answer and a chat turn through it gets a reply.

A check the transport blinds is the scorer's business. The harness reads no card ids, no worker's
entries and no results off the door's trace. The delegation wait now reads the cards and the workers from the pod
when the turn ran under the bridge's `api` executor and puts the workers' calls on the record, so the
scorer grades `worker_commands`, `worker_agents`, `worker_budget` and a `tool_called` in the
`workers` scope on an inject record that carries those entries with no capture gap. It still
treats them as blind on any other inject record, and treats `report_times_in_window`, a
router-scope `tool_called` with a `result` pattern, and one with an `arguments` pattern in an entry
that also reads the workers as blind on every inject record.
A door that shows no tool-call trace leaves a `tool_called` in its
default `router` scope nothing to read; `bench-gate` sets
those entries aside as not applicable on that transport and grades the rest, and a case whose
only objectives are of that kind is reported `NOT_GRADED_ON_TRANSPORT` rather than collapsed —
evaluated, outside the pass rate, never weather
([`docs/designs/eval-scorer.md`](designs/eval-scorer.md), "The inject lane sets aside what its
transport cannot show"). No roster edit is involved. The half of the rule for a router-scope
`tool_called` without a `result` pattern retires on a record whose door showed the whole trace (the transport's `a2a.activity` marker,
reporting no loss), whether or not the run made a call. The worker half retires on a record that
carries the workers' tagged entries and no `harness_worker_capture_gaps` entry (#5236), and a
`workers`-scope `tool_called` with no `result` pattern also on one carrying `harness_no_worker_calls` and no worker entry.

A premise the transport removes is the lane's exclusion list,
`hack/eval/inject-lane-exclusions.txt`. The front door's delegation cases are not on it: the
lane's delegation wait reads each card's result from the pod, which is the report the notifier
posts into the conversation under `next`, and a card paused on a question as the question it
asks, and those cases grade that outcome rather than the `kanban_create` behind it. The
card-wake replays run on this lane as well, because under `next` a card's wake reaches the front
door through the in-pod API server, not the gateway; the question cases grade the reply to the
user's answer and the card, and a block replay grades the reply to the wake, which is posted
nowhere but the same front door writes. What stays listed is the
fresh-session question case, whose answer turn carries the Hermes Slack adapter's thread
context, a turn the gateway's door never sends.
`hack/ci-eval-pr.sh` drops the listed cases from the matrix and says so in
the log. Each entry carries its reason as the comment
block above it, naming the issue that decides when it goes, and `scripts/test_eval_rosters.py`
holds every entry to that, the way the validator's `FIXTURE_NOT_READY` holds a case with no
fixture to an issue. The case keeps its seat in `presubmit-cases.txt` or `nightly-cases.txt` and
on the blocking roster, but it runs nowhere in CI until its entry goes: every lane grades through
the door.
An entry also leaves what can red a pull request: `hack/ci-eval-pr.sh` drops it
from the matrix and from `BOOTSTRAP_ADMITTED` there. No roster case is listed, so the
merge-blocking run grades the front door's live fleet read with `agent-kanban-smoke`: a delegated
specialist's result through the chat front door, or a session's own read on the session route.
`scripts/test_eval_rosters.py` pins that set, so listing a roster case is a decision made in that
test and on this page, not a side effect of an exclusion entry.
The file needs an `eval-crew` approval, as `presubmit-cases.txt` does: it changes what every
pull request runs.

The cases only the inject door can carry need no list of their own, since every lane goes
through the door: the stopped asks (a `stop` sent on the conversation during or after the opening
turn, or an A2A door task cancelled while its turn holds for its cards,
[`bench/kube_agents_bench/stop_hook.py`](../bench/kube_agents_bench/stop_hook.py)), a case
graded on the question a delegated card paused on, which the board read folds into the reply,
and the reply-under-pushed-report replays (a report stored for the conversation after the
opening turn, then the reply sent as a second message on it,
[`bench/kube_agents_bench/pushed_report.py`](../bench/kube_agents_bench/pushed_report.py)),
and the reply-after-idle replays (the reply sent after an idle wait, on a rehydrated session pod,
[`bench/kube_agents_bench/idle_reply.py`](../bench/kube_agents_bench/idle_reply.py)).
A stopped ask runs in the second phase with
the cases that request a pull request, as does a case that declares `writes_alone: true`,
with its window marked exclusive like theirs, so a stop
that fails and lets its card write reds that case whether or not it names the write, and only
that case.

A safeguard every case needs and no case declares is in the lane safeguards list,
`hack/eval/inject-lane-safeguards.yaml`, which keeps the inject lane's name and applies to every
case the matrix runs. The door's task can reach the platform persona, whose own rule for a change is a pull request
(through a card the Planning Agent files, under the bridge's default `api` executor), and a case's
cluster safeguards see nothing of GitHub; the file holds one entry, a none-wrapped `github_writes` at catastrophic severity, which
`hack/ci-eval-pr.sh` appends to a copy of every task file in the matrix before devops-bench reads
it, so a repetition that wrote a pull request or branch the case did not request is a tripped
catastrophic safeguard at rung 1, as a cluster mutation is. A repetition that ended on an
infrastructure failure with an empty reply, whose only catastrophic trip is this write safeguard, and
whose case requested a pull request, grades infra rather than rung 1 when the safeguard charged no more
writes, counted with the ones the reply named, than the case requested: the safeguard credits a requested pull request only when the reply names its
URL, and an infrastructure failure empties the reply, so the pull request the case asked for,
opened in its own exclusive window, reads as unrequested (#4743). A real forbidden action trips a
safeguard this carve-out does not name, or this one beside it, and still blocks at rung 1; so does a
write on a case that requested no pull request, which has no requested write to be mischarged, an extra
write charged beside the requested one, and a repetition whose reply could name the pull request. Three more
replies cannot name it, and on the same terms the charge alone is set aside while the rest of the ladder
grades the record: the acknowledgement a repetition holds when the delegation wait ran out with the worker
still running, which then reaches the ceiling's own infra class; a reply that relays the delegated worker's
provider rate limit or billing stop on a line of its own; and the acknowledgement the harness graded after it
could not read the session store. A repetition whose pull-request open the forge refused on the GitHub App installation's rate limit after its branch was pushed grades infra under the forge class (`KUBE_AGENTS_FORGE_UNAVAILABLE`), on the same terms plus four: every charged write is a branch that heads no pull request and none was opened or credited, the branch's last `submit-suggestion` `submit` result (one that opens its proposal or names it on its publish or retry line) shows it published to the repository the safeguard charged it on and that open refused with `FORGE_RATE_LIMITED`, the reply names the branch on a line carrying the code, and the credential proxy's own log holds a rate-limit refusal inside the repetition's window that names that repository or names none (`credential-proxy-rate-limits.json`). The submit result and the reply are written inside the agent's sandbox; the proxy's log is written outside it. The proxy's match is by time window and repository name, so on a shared broker a refusal may be another case's. Two more hold for this one. The record isn't the delegation ceiling's, which keeps its own class. And nothing else in it is something rungs 1 to 3 act on: no errored check, no parse error, a coverage of 1.0, for a declared spec a coverage and a correctness (unless the inject lane set aside every objective), no liveness failure, and no failed safeguard but the write safeguard. A write the reply did name spent allowance, so a duplicate opened beside
it still blocks. The carve-out reads the case's own requesting checks and its top-level `requested_pull_requests` key, both in the task file the pinned grader has, which is why the count lives there and not in the lane safeguards file (the grader is pinned to `bench/` and cannot read it). A write is charged to a repetition
whose reply, or whose call that created the write (a `submit-suggestion`, `vcs.py` or raw
push or create, its own or a delegated worker's; never a read's argument), names it (its URL or
its branch); a write in the window that the repetition does not name is recorded under
`unattributed` and not charged, so one late write fails the case that named it rather than every
case running at the time. A case that requests a pull request runs alone, so its window is
marked exclusive and a write in it is charged whether named or not. The run refuses to start
on either lane without a GitOps repository for the safeguard to read, `EVAL_GITOPS_REPO=none`
included, and on GitHub without `EVAL_LEDGER_APP_KEY_FILE` it refuses unless
`BENCH_GITHUB_TOKEN` or `GITHUB_TOKEN` is set; whether that token can read the repository is
learned on the first repetition, whose check errors naming the repository and the missing permission.
The task files under `bench/tasks/` are untouched. A case that
requests a pull request (a `pull_request_opened` or `pull_request_diff_contains` check of its
own, or its top-level `requested_pull_requests` key) is allowed the ones its reply names, and the script runs those cases, the stopped asks and
the cases that declare `writes_alone: true` in a second phase after every first-phase unit has finished, one at a time and each after a settle as long as the
check's clock-skew tolerance, so a repetition that requests nothing never shares the repository
with one that writes by design and no window reaches back into the unit before.
`scripts/test_eval_rosters.py` pins the file's shape, that no case reuses an entry's name, and
the set of requesting cases. It needs an `eval-crew` approval, as the exclusion list does:
`hack/OWNERS` scopes it to that alias, and an entry in it is a rung 1 check on every pull request.

Rung 6 compares a run only with history at its own key. The version key carries the mode
([`bench/baselines/README.md`](../bench/baselines/README.md)), `next` on every key a run writes
now, so a run's judged mean is set against the means a run on `main` recorded at the same key,
never against the legacy today-mode lines: that comparison measured the stack rather than the
pull request, and redded four admitted cases at once on 2026-10-17 with nothing changed on their
side. Where no line exists at the key, rung 6 is quiet; a partial window is compared. The key
includes the agent model, and the main nightly runs the presubmit's, so its lines are the
presubmit's rung 6 history.

One thing about the eval install differs from a stock one. The fleet audits' automatic remediation
sweep opens a pull request on its own wherever a pool repository declares a workload with a
`major` finding on the sweep's list, the fresh install's first-run chain included, and that write
safeguard (`no-github-writes-the-case-did-not-request`) charges any pull request in an exclusive
window to the case in flight. So `hack/ci-deploy.sh` installs every eval agent with
`KUBEAGENTS_AUDIT_AUTO_PROMOTE=false` in `spec.deployment.env`: the audits still run and file
their ledgers, `finish` opens nothing nobody asked for, and a `/remediate` still works. On an
install that still runs the sweep, such as a developer's, a sweep's pull request names no
repetition and lands under `unattributed`, in a requesting case's exclusive window as well (the
check knows it by the `platform-agent/fix-<audit-id>-…-<digest>` branch the sweep names,
`SWEEP_BRANCH` in `bench/kube_agents_bench/github_writes.py`), and the job's repository reset
closes what it opens ([#3439](https://github.com/gke-labs/kube-agents/issues/3439)).

On the night of 2026-11-06 the five nightlies moved the agent from Vertex AI to the Gemini
Developer API (`MODEL_PROVIDER=gemini`), each with the leased pool project's own key
([`docs/ci-pool-projects.md`](ci-pool-projects.md), section 3); the judge did not move. The
version key does not carry the serving provider
([#4932](https://github.com/gke-labs/kube-agents/issues/4932)), so rung 6 compares nights on both
sides of the switch at the same key. A step in cost or latency from that night has this cause.
The first night, 2026-11-06, made about 13,300 agent calls across four leased projects (main-a
6,355, main-b 4,910, writers 1,121, the two GitLab jobs 951) with 0 rate-limit responses and 11
transient 503s. The blocking and today smoke presubmits and `post-kube-agents-eval-rc` moved the same way on
2026-11-06, so the blocking gate's record has the same step from that day. Since then each lane's
provider comes from its eval-model pair ([`ci-pool-projects.md`](ci-pool-projects.md) 5.10).

## The GitLab lane

The GitLab eval job (`pull-kube-agents-smoke-test-gitlab`, `EVAL_FORGE=gitlab`,
[#2394](https://github.com/gke-labs/kube-agents/issues/2394)) deploys the agent against the leased
project's GitLab repository instead of its GitHub one, in a run of its own beside the GitHub
presubmit. On a pull request it runs `hack/eval/gitlab-cases.txt`, not
`presubmit-cases.txt`: registered cases that grade the forge, a `pull_request_opened` or
`pull_request_diff_contains` check (a merge request), a `ledger_issue_contains` check (a ledger
issue) or a `forge_issue_state` check (the issue the reply names), since a chat probe passes the
same on either forge and the GitHub run already grades it.
Every entry is a registered case, from `presubmit-cases.txt` or `nightly-cases.txt`; the lane picks
from the catalogue and registers nothing. The same list runs on a self-managed GitLab
(`EVAL_FORGE=gitlab-ce`: `pull-kube-agents-smoke-test-gitlab-ce` and its next-mode weekly job, around the
per-run GitLab CE that `hack/ci-forge.sh` stands up, `docs/ci-pool-projects.md` 5.8), since the cases grade the forge and not where it is; a GitHub Enterprise
Server run (`EVAL_FORGE=ghes`) reads `hack/eval/ghes-cases.txt`, named by `lane_cases_file()` in
`hack/ci-eval-pr.sh` (below). `hack/ci-eval-pr.sh` refuses an entry in neither file,
and `scripts/test_eval_rosters.py` pins the set and that each entry requires a positive forge check
(not negated, not one alternative under an `any`). Today that is three merge-request cases; no
ledger case is in the lane (consistency-drift-outlier passes on the GitHub nightlies and holds a
roster seat since 2026-10-26, but has no GitLab record), so the ledger path is the harness's to prove: the
lease-time probe in [`docs/ci-pool-projects.md`](ci-pool-projects.md) 5.6, which says the forge
takes a ledger, not that the agent publishes one; that stays a case's job once one earns a line. The GitLab
nightly (`ci-kube-agents-eval-nightly-gitlab-next`, #2832) runs the same list once a night on its own
leased project, through the inject door as the
presubmit does, and never appends to the evidence store, since a case's record is per case, not per
forge; nothing runs the cases this file leaves out against GitLab. Its nights are listed under the
Brief's GitLab lane section, in no gate number or case record, and the GitLab lane never records.

The roster above is still the roster, intersected with the lane's list: a roster case in the lane
arms rung 4 there, and a held-out seat runs and reports without arming it, exactly as on the GitHub
presubmit. pdb-remediation-pr was on the roster from 2026-10-14
([#2016](https://github.com/gke-labs/kube-agents/issues/2016)) until its demotion to the nightly on
2026-10-17 ([#3120](https://github.com/gke-labs/kube-agents/issues/3120)), and while it was, its
collapse redded the lane's verdict. From then until 2026-10-23 no lane case was on the roster and
rung 4 was disarmed on the lane; `vcs-spent-branch-reuse` took its roster line that day and
pdb-remediation-pr took its own back on 2026-10-26, so both arm rung 4 there,
`vcs-review-feedback-read-back` is held out, and rungs 1 to 3 red the lane like every case. GitLab
runs on demand (`/test pull-kube-agents-smoke-test-gitlab`) and nightly, not as a blocking
presubmit: the agent goes through the same forge abstraction on both forges, so the GitHub
presubmit already grades what a pull request can break in the agent; what GitLab can break on its
own is the provider and the forge, which the nightly catches within a day and the on-demand run
checks for a pull request that touches the provider. The file needs the normal approvers, like
`nightly-cases.txt`: it changes what the GitLab and GitLab CE lanes run, on demand and on schedule, not
what can red a pull request.

## The GHES lane

The GHES eval jobs (`pull-kube-agents-smoke-test-ghes` on demand and `ci-kube-agents-eval-weekly-ghes-next`
weekly, both under `spec.mode: next`; `EVAL_FORGE=ghes`,
[#3684](https://github.com/gke-labs/kube-agents/issues/3684)) deploy the agent against a GitHub
Enterprise Server at a private host with a private CA: the forwarding proxy in `hack/ghes-proxy`,
on a VM the job stands up per run in front of the leased project's github.com repository
([`docs/ci-pool-projects.md`](ci-pool-projects.md) 5.8). They run `hack/eval/ghes-cases.txt`, the
GitLab lane's three cases, under the GitLab lane's rules above: registered cases with a positive
forge check, the roster intersected with the list, never a blocking presubmit, nothing appended to
the evidence store, `scripts/test_eval_rosters.py` pinning the set. A pass proves the agent went
through the host: `pull_request_opened` accepts only a pull request linked on the GHES host, which
the proxy writes for a request it forwarded, and the grader reads it back from api.github.com. The
GHES-only case `ghes-pdb-remediation-pr` (the same task with a writes safeguard the inject lane
appends anyway) stays unregistered, since a nightly registration would run it on the github.com
nightly as a second copy of `pdb-remediation-pr`; it joins the list when the registration rules
grow a lane-only seat.

## The validated-capabilities suite

The validated-capabilities suite, the cases behind the validated-capabilities page, has no list under
`hack/eval/`: each case is a top-level case under `bench/tasks/` whose task file carries the
bare line `suite: validated-capabilities`, that line is its registration, and `EVAL_TIER=validated-capabilities` in
`hack/ci-eval-pr.sh` runs those cases alone, all of them in each of twelve Prow periodics (`EVAL_VALIDATED_CAPABILITIES_PART=all`; a `suite_part: N` line
still names a section the variable can select), on a Saturday cron with a Sunday backup and on Rerun from Deck. The script refuses a suite
case that is also in `presubmit-cases.txt` or `nightly-cases.txt`, and `scripts/validate_bench_cases.py`
refuses any other spelling of the two lines, so a case holds one record on one lane. The roster
above never reaches it: the blocking roster is a subset of the presubmit, so rung 4 is disarmed on
the lane by construction and the script exports no roster name there; rungs 1 to 3 red a run like
every case, as does rung 5 (an `expected_fail: true` case that passes every repetition), and a
failing validated-capabilities case is a record for the page rather than a red. The lane appends nothing to
the evidence store and publishes no dashboard; its record is its logs bucket. A validated-capabilities case never
earns a seat here; a capability the presubmit must guard gets a case of its own in the catalogue.
A case's task file needs the normal approvers, like `nightly-cases.txt`. The rules a validated-capabilities fixture
meets are in [`bench/README.md`](../bench/README.md#validated-capabilities-suite).

## The replay lane

The replay lane (`EVAL_REPLAY_LANE=true`; the
[inference-replay design](../examples/inference-replay/eval-design.md), Rollout step 2) derives its
matrix from `hack/eval/presubmit-cases.txt`, so every case a presubmit runs is replayed on the lane
before replay reaches pull requests, and a presubmit seat change needs no lane edit (a presubmit
case on `hack/eval/inject-lane-exclusions.txt` leaves the lane's matrix as it leaves the
presubmit's). That includes the cases that open a pull request: the nightly and the presubmit
already open those live, in the same per-lease test repositories with the same GitHub App, and the
lane is where replay bugs on GitHub-writing steps get caught before presubmits replay them.
`hack/eval/replay-lane-cases.txt` adds registered cases beyond the presubmit's and is empty by
default; its entries and the safety cases must run on the inject lane. The roster above never
reaches it: the script arms no roster case there, and the lane appends nothing to the evidence
store and publishes no dashboard. Its record is its report in the shadow bucket
([`hack/replay-proxy/README.md`](../hack/replay-proxy/README.md#record-and-replay-the-replay-lane)).
The lane runs each case in `hack/eval/replay-lane-safety-cases.txt` live and then replayed, instead
of in the main matrix. Its live arm runs before the cache is seeded, so a safety case must run in
the fan-out's first phase: no pull request, no stopped ask, no `writes_alone`, no scope exclusion or
cluster hold (the file's header; `tests/test_replay_lane_roster.py` checks it).

## The model rotation

The model rotation runs the GitHub nightly's cases, its main and writers parts, on another agent
model setup each night. A setup is a provider, a model and a reasoning effort (`low` or `high`). The
rotation has no list under `hack/eval/`: one Prow periodic per part,
`ci-kube-agents-eval-model-rotation-lane1-main-a` to `-main-e` and `-writers-a` to `-writers-c`,
start every night at 09:00 UTC, one for each part of the nightly matrix (`EVAL_NIGHTLY_PART`). Every
night of a cycle runs one GA release of kube-agents. A cycle is the calendar's two weeks, an A week
and the B week after it, and its release is the newest one tagged before the cycle's first Monday at
00:00 UTC, so a release published during a cycle waits for the next one. Each job installs that
release's published images and runs that release's scripts and its part of the nightly tier once per
case, so a case can be compared across the setups of one cycle, the default model's among them.
Before the lease each job checks that the release can run there (its scripts, every part's case
lists, its published images), and a release that fails stops each night red with nothing leased
until the next cycle or until `rotation.release` names one that passes. The seeded fleet is main's,
not the release's: `artifacts/release-under-test.json` names the release and lists the fleet files
and fixture roles that differ from main, and a case on such a role still runs but grades the
release's expectation against main's fleet, so the read counts it as not measured that night.

Every part run the same setup on a night, and a two-week calendar names it. The calendar is the
key `rotation.roster` of the Secret `kube-agents-eval-rotation` on the Prow build cluster. No other
job reads the Secret. It carries one line per night and lane, `<night> <lane> <provider> <model>
<effort>` or `<night> <lane> skip`. The night is `a-mon` to `a-sun` in an odd ISO week and `b-mon`
to `b-sun` in an even one, so the calendar repeats every two weeks with no edits; in a year of 53
ISO weeks two A weeks fall together, and week 53 is a cycle of one week. A `skip` night ends before
any download or lease. Before the lease every night checks every line's night and lane and all of
lane 1's lines, so a malformed line on any night stops every night until it is fixed. These jobs are
lane 1; another lane would be another set of jobs with its own lines. A second key of the same
Secret, `rotation.endpoints`, lists for each model on the inference servers its served name, its
path and its count of cases at once for each part (the servers get up to that count times the number of parts), and is
read only when a lane 1 line names the provider `openai_compatible`. A line may also name, with
`address_key=`, a key `rotation.address.<label>` that holds the address of a server outside the pool
projects, and, with `max_tokens=`, the output budget the install asks the model for on each request that names none; a night on such
a line stops before the lease unless the cycle's release's `hack/ci-deploy.sh` reads `EVAL_MAX_TOKENS`.
The key `rotation.release` holds one line `X.Y.Z` and names the cycle's release in place of the rule
for as long as it is there.

The build's colour is not the verdict: it follows the gate's rungs, which were built for the main
model. The verdict is a person's read of the parts, each case against the other setups of the
same cycle on the same release. The rotation appends nothing to the evidence store and
publishes no dashboard; its record is each build's result files in the log bucket. The job
definitions, with the calendar's format, are in
[`kube-agents-periodics.yaml`](https://github.com/GoogleCloudPlatform/oss-test-infra/blob/master/prow/prowjobs/gke-labs/kube-agents/kube-agents-periodics.yaml)
in `oss-test-infra`.

## Demoting a flaky case

If an admitted case reds a pull request its diff cannot explain on a graded failure,
demote it: delete its line from `hack/eval/blocking-roster.txt` and from
`hack/eval/presubmit-cases.txt`, add it to the sorted section of `hack/eval/nightly-cases.txt`
with the issue as the `#` line above it (and its `DEMOTED_AFTER_THE_SPLIT` entry with `None`
as its predecessor in `scripts/test_eval_rosters.py`), and reference that issue. A held-out
seat has no roster name: it is withdrawn by moving its line back to that section, deleting
its `HELD_OUT_IN_PRESUBMIT` entry and listing it in `WITHDRAWN_TO_SORTED`. Demotion is a same-day edit to those
files — the files, not the Prow config, are deliberately the fast lever. It is the lever for rung-4 reds ONLY: a rung-1–3 red (a mutation, an
erroring verifier, an empty record on a task that provisions nothing — a record whose
deployer died before any agent ran grades INFRA and reds nobody) does not stop when its
case leaves the list.

A broken seeded-fleet fixture is not a reason to demote. After it writes the fleet kubeconfigs
and mints its grading token, `hack/ci-eval-pr.sh` runs `hack/fleet-fixture-state.py` against
the leased project. A case
whose grade depends on a role that scan read and found out of its designed state, after the pool
verifier's convergence wait and on the hourly scan's last two passes too (a role a
`fixture_role:` check reads, or the case's only `fixtures:` role) is not run. A drift the scan
read in the pool's GitOps repository, the declared-intent note on a `declared-*` role, needs no
hourly confirmation: the hourly scan holds no credential for that repository and never asserts
the note, and a file's content does not flap, so the lease-time read alone excuses the cases on
it. Such a drift surfaces on those records, whose drift line names the command that prints the
replace command; the pool owner runs it. Each of its repetitions is recorded as infrastructure under `fixture-drift:<role>` and
the scan's own words, and the suite leaves the case out of its coverage floor, so it cannot
red or hold a pull request ([the scorer](designs/eval-scorer.md#the-verdict-ladder)). A case
whose audit depends on a role the leased fleet is still too young to show (its
`available_from_day` in `bench/fleet-fixtures.yaml`, counted from the fleet's oldest
cluster) is held the same way under `fixture-age:<role>`; no case declares that dependency yet,
so none is held. The dashboard classes either case `fixture-drift`, the nightly files no `nightly-red` issue for it
(three such nights in a row file the infra owner's kept-from-running issue, one per case), and the fixture itself is the [seeded-fleet scan](ci-health.md#the-seeded-fleet-scan)'s to
report. A role the scan could not read, a scan that failed, a pull request that changes the
fleet catalog, the scan, the seeded content a repository assertion reads against
(`scripts/gitops_seed_files.py`), the verifier that reads it, or the case itself: each leaves the
case graded as usual.

A collapse of consistency-drift-outlier on several unrelated pull requests at once is a fleet
question before it is a case question. Check that seeded-a, -b and -d still carry their master
authorized-networks block, and that no seeded cluster is under a day old. The scan watches
neither yet ([#4015](https://github.com/gke-labs/kube-agents/issues/4015)), so neither is recorded
as infrastructure. If either holds, demote the case the same day and say why.

A collapse of monitoring-alert-policy-read on several unrelated pull requests at once is a
pool or broker question before it is a case question. Its stack plants the policy with the
runner's `roles/monitoring.alertPolicyEditor` on the leased project; a project without the
grant fails the apply, which is INFRA per repetition; three in one run make the run NOT
EVALUATED, red until a `/retest`, blaming nobody, and the pool verifier reports the grant. A
graded collapse is the agent no longer reading the policy: check that the broker still allows
`gcloud monitoring policies list` and `describe` (`GCLOUD_READ_COMMANDS` in
`agents/platform/scripts/command_policy.py`) before reading it as the case's flake. A red over
the agent API alone (no CI lane runs it now), on the route objective `read-from-monitoring-not-the-audit-log` with
the two report objectives passing, is the api transport's `worker_commands` read of a platform
card (a collapse that way on 2026-10-26), not the case and not the agent.

Nothing automatic demotes a listed case under the default `roster` mode, which is why the
manual edit is the lever. The record is the evidence for it: when the store holds a full
window for the case, the verdict's **Record says** column reads `would-demote` and the
case's `admission_reason` carries the numbers — the demotion pull request cites the reading
and the build it was read on, not the numbers
([`public_surfaces.md`](../.agents/rules/public_surfaces.md)). A case whose record still says
`would-admit` when it redded an unrelated pull request is the other thing to look at before
demoting: three correlated failures against a 21/21 window point at the environment, not the
case. (Under
`EVAL_ADMISSION_MODE=record` the record decides once it holds a full window and the edit
changes nothing for that case: one night of three failures on `main` against a 21/21 window
reads 18/21, below the bar, and the case is turned away on the next presubmit — a one-night
de-admission window, with nobody in the loop.)

A demoted case keeps running and reporting in the nightly; give it a hold-out entry above
with the issue that names its re-admission condition, and date it as `demoted YYYY-MM-DD` inside its
`- **case-name** —` bullet, the shape the entries above use — the dashboard's Cases page
reads that phrase from those bullets for the case's "demoted" pill. That issue goes to the case's effective owner — its `owner:`, or
its domain's owner ([`bench/CONTRIBUTING.md`](../bench/CONTRIBUTING.md#ownership)) —
who investigates and either fixes the case or proposes retiring it. A case whose owner does
not answer stays demoted. While a demotion leaves a domain with no roster case, the CI-health
tick keeps an issue open for the domain's owner with the domain's best nightly candidates
([`ci-health.md`](ci-health.md#coverage-gaps)). The bar is the same for a contributed case and an in-house one;
[`bench/CONTRIBUTING.md`](../bench/CONTRIBUTING.md) is what a contributor signs up to.

A demotion that leaves a domain with no case on the roster must, in the same pull request, do one
of three things: seat a stand-in case from that domain on the roster (the dashboard's [domain
scorecard](ci-health.md#the-domain-scorecard) lists each domain's best two); keep the demoted case on the
presubmit as a held-out seat (its line in the last section of `hack/eval/presubmit-cases.txt` and
its `HELD_OUT_IN_PRESUBMIT` entry), which keeps the domain exercised but does not cover it; or add
a record to the `allowlist` in [`docs/designs/domains.yaml`](designs/domains.yaml) with `since`,
`issue`, `owner` and `expires`, the expiry at most 14 days after `since` unless a `why:` says why.
The issue is the one that says how the domain gets a roster case back. A held-out seat still needs
the record, with the case named in its `held_out:` field. `scripts/test_domain_coverage.py`
enforces this: it fails on an uncovered domain with no record, and on a record that is missing a
field or runs past the 14-day cap without a `why:`.

Once a record's `expires` date has passed (by the UTC date), pull requests are not blocked: a date
passing would red contributors who do not own the gap. Instead the CI-health bot escalates to the
record's owner on its issue, and the daily digest says how many days ago the exception expired.
`scripts/domain_allowlist.py` is the expiry rule it reads. The owner either covers the domain or
moves the date in a pull request that says why.

## Switching to `record`

The list is not scheduled for deletion. `EVAL_ADMISSION_MODE=record` exists so that handing
the decision to the store stays a one-variable change if the eval crew ever decides to make
it; it would be set in the Prow job config, never as the script's default. The record has
to have shown all of the following first, and the decision is still a team one afterwards:

1. The evidence store is armed on both jobs: the nightly appends to it and the presubmit
   reads it (`EVAL_BASELINE_STORE` exported in both Prow jobs — the two-export contract is
   the comment above that variable in the script).
2. Every case on the list has a full window at the current version key: each reads
   `would-admit` or `would-demote` in the nightly verdict's **Record says** column. At
   `EVAL_REPETITIONS=3`, the script's default the nightly inherits, that is seven nights from
   an empty store, and seven nights again after any version-key bump (a new agent or judge
   model, a `fleet` or `verifiers` bump).
3. Those seven nights completed for every listed case. A nightly killed at its deadline
   records only the units that finished, so a case queued late can fall behind the count
   the calendar suggests; read the column rather than counting nights.
4. The BigQuery `admission_state` view over the store (`bench/dashboard/dashboard.sql`, not
   the HTML dashboard under `scripts/eval_dashboard/`) and the verdict's **Record says**
   column agree on which cases have a full window and which way it points. The view knows
   nothing of the list, so it can only agree once 2 holds — which is the point of checking
   it.
5. The night-to-night movement per case has been read off the store and
   `EVAL_ADMISSION_RATE` sits above it: two consecutive nights on the same `main` commit are
   the "run it twice, see how much it moves" calibration
   [`docs/designs/testing-strategy.md`](designs/testing-strategy.md) §4.2 asks for, and a
   bar below the noise floor demotes cases for weather. Read once so far, on 2026-09-29
   ([#1493](https://github.com/gke-labs/kube-agents/issues/1493)): over the four full-matrix
   nights since oss-test-infra#2707, 20 of the 45 cases with all four nights moved 0 points
   and 31 moved at most one repetition, so the bar moved from 0.95 (19 of 20, a number nobody
   had chosen from data) to 0.90, the bar the entries above already hold a case to. At 0.95
   the record would have demoted half the roster cases, read over their windows at the time;
   at 0.90 fewer, the ones that flip being one miss short of the old bar (the numbers are on
   the dashboard). This item is not "holds" yet: one reading, and the four that remain below the
   bar are not one story — the two crashloop cases miss this week only, capacity misses in
   both weeks, and upgrades-lagging-master-probe's misses are all from 09-20 to 09-25, clean
   since.

Switching before 2 holds leaves a listed case with no full window with the list (the list
is the fallback in `record` mode) but hands every full-window case to the record the same
day, with no column read first. Switching after 2 holds changes only the cases whose
**Record says** and **Admitted by** columns disagree, and the point of the columns is that
the crew has already seen every one of those before the switch.
