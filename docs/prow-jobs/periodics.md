# Periodics (`kube-agents-periodics.yaml`)

Notes extracted from `prow/prowjobs/gke-labs/kube-agents/kube-agents-periodics.yaml`
in `GoogleCloudPlatform/oss-test-infra` at commit `dfbce025`; the `ci-kube-agents-validated-capabilities-*`
sections follow the lane's twelve-job form and its publish job.
Repeated blocks live once in [README.md](README.md#shared-notes).

## Jobs

- [`ci-kube-agents-pool-pressure`](#ci-kube-agents-pool-pressure)
- [`ci-kube-agents-pull-sweep`](#ci-kube-agents-pull-sweep)
- [`ci-kube-agents-minter-budget`](#ci-kube-agents-minter-budget)
- [`ci-kube-agents-compute-sweep`](#ci-kube-agents-compute-sweep)
- [`ci-kube-agents-fleet-reconcile-daily`](#ci-kube-agents-fleet-reconcile-daily)
- [`ci-kube-agents-eval-nightly`](#ci-kube-agents-eval-nightly)
- [`ci-kube-agents-eval-nightly-main-b`](#ci-kube-agents-eval-nightly-main-b)
- [`ci-kube-agents-validated-capabilities-1`](#ci-kube-agents-validated-capabilities-1)
- [`ci-kube-agents-validated-capabilities-2`](#ci-kube-agents-validated-capabilities-2)
- [`ci-kube-agents-validated-capabilities-3`](#ci-kube-agents-validated-capabilities-3)
- [`ci-kube-agents-validated-capabilities-4`](#ci-kube-agents-validated-capabilities-4)
- [`ci-kube-agents-validated-capabilities-5`](#ci-kube-agents-validated-capabilities-5)
- [`ci-kube-agents-validated-capabilities-6`](#ci-kube-agents-validated-capabilities-6)
- [`ci-kube-agents-validated-capabilities-7`](#ci-kube-agents-validated-capabilities-7)
- [`ci-kube-agents-validated-capabilities-8`](#ci-kube-agents-validated-capabilities-8)
- [`ci-kube-agents-validated-capabilities-9`](#ci-kube-agents-validated-capabilities-9)
- [`ci-kube-agents-validated-capabilities-10`](#ci-kube-agents-validated-capabilities-10)
- [`ci-kube-agents-validated-capabilities-11`](#ci-kube-agents-validated-capabilities-11)
- [`ci-kube-agents-validated-capabilities-12`](#ci-kube-agents-validated-capabilities-12)
- [`ci-kube-agents-validated-capabilities-publish`](#ci-kube-agents-validated-capabilities-publish)
- [`ci-kube-agents-eval-nightly-main-c`](#ci-kube-agents-eval-nightly-main-c)
- [`ci-kube-agents-eval-nightly-main-d`](#ci-kube-agents-eval-nightly-main-d)
- [`ci-kube-agents-eval-nightly-main-e`](#ci-kube-agents-eval-nightly-main-e)
- [`ci-kube-agents-eval-nightly-writers`](#ci-kube-agents-eval-nightly-writers)
- [`ci-kube-agents-eval-nightly-slack`](#ci-kube-agents-eval-nightly-slack)
- [`ci-kube-agents-eval-nightly-writers-b`](#ci-kube-agents-eval-nightly-writers-b)
- [`ci-kube-agents-eval-nightly-writers-c`](#ci-kube-agents-eval-nightly-writers-c)
- [`ci-kube-agents-eval-nightly-session-front-door`](#ci-kube-agents-eval-nightly-session-front-door)
- [`ci-kube-agents-eval-nightly-session-front-door-writers`](#ci-kube-agents-eval-nightly-session-front-door-writers)
- [`ci-kube-agents-eval-nightly-session-front-door-main-b`](#ci-kube-agents-eval-nightly-session-front-door-main-b)
- [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](#ci-kube-agents-eval-nightly-session-front-door-writers-b)
- [`ci-kube-agents-eval-nightly-session-front-door-main-c`](#ci-kube-agents-eval-nightly-session-front-door-main-c)
- [`ci-kube-agents-eval-nightly-session-front-door-main-d`](#ci-kube-agents-eval-nightly-session-front-door-main-d)
- [`ci-kube-agents-eval-nightly-session-front-door-main-e`](#ci-kube-agents-eval-nightly-session-front-door-main-e)
- [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](#ci-kube-agents-eval-nightly-session-front-door-writers-c)
- [`ci-kube-agents-eval-nightly-gitlab-next`](#ci-kube-agents-eval-nightly-gitlab-next)
- [`ci-kube-agents-eval-weekly-ghes-next`](#ci-kube-agents-eval-weekly-ghes-next)
- [`ci-kube-agents-eval-weekly-gitlab-ce-next`](#ci-kube-agents-eval-weekly-gitlab-ce-next)
- [`ci-kube-agents-eval-replay-lane`](#ci-kube-agents-eval-replay-lane)
- [`ci-kube-agents-eval-model-rotation-lane1-main-a`](#ci-kube-agents-eval-model-rotation-lane1-main-a)
- [`ci-kube-agents-eval-model-rotation-lane1-main-b`](#ci-kube-agents-eval-model-rotation-lane1-main-b)
- [`ci-kube-agents-eval-model-rotation-lane1-main-c`](#ci-kube-agents-eval-model-rotation-lane1-main-c)
- [`ci-kube-agents-eval-model-rotation-lane1-main-d`](#ci-kube-agents-eval-model-rotation-lane1-main-d)
- [`ci-kube-agents-eval-model-rotation-lane1-main-e`](#ci-kube-agents-eval-model-rotation-lane1-main-e)
- [`ci-kube-agents-eval-model-rotation-lane1-writers-a`](#ci-kube-agents-eval-model-rotation-lane1-writers-a)
- [`ci-kube-agents-eval-model-rotation-lane1-writers-b`](#ci-kube-agents-eval-model-rotation-lane1-writers-b)
- [`ci-kube-agents-eval-model-rotation-lane1-writers-c`](#ci-kube-agents-eval-model-rotation-lane1-writers-c)

## ci-kube-agents-pool-pressure

### `cron: "23 * * * *"`

```text
Hourly, off the hour so the sweep does not start alongside the presubmit herd.
```

### `cluster: build-kube-agents`

```text
Same cluster as pull-kube-agents-smoke-test. Boskos is ClusterIP-only, so
--boskos-via http only resolves from inside it.
```

### `timeout: 30m`

```text
A 7-day sweep read 476 builds in 288s from this cluster on 2026-09-02 and
build volume is climbing, so the ceiling is generous and the script's own
--deadline-seconds stops it well before the pod is killed. A killed pod
reds the tab without saying anything about the queue.
```

### `testgrid-in-cell-metric: value`

```text
No alert email: the CI health bot reads this job's artifact every hour
and posts a breach as its rule 8 note and a reading older than three
hours as a stale note (kube-agents docs/ci-health.md).
Prints the named property inside the result cells. One name for the whole
test group, looked up per cell, so every row the check writes carries its
own number under this name. The run writes it through --junit below, one
<testcase> per row of the report; a cell with no such property renders as
it did before.
```

### `- |`

```text
The working directory after an extra_refs clone is the repo root.
Exit 1 is a threshold breach and exit 2 is "could not measure"; both red
the tab on purpose, because a check that goes green having read nothing
is worse than no check. So the exit code is captured and re-raised at the
end rather than being piped into another process, whose status would
replace it.

--json writes only JSON, with the human-readable report nested under
"report". The artifact gets the JSON and the build log gets the report,
because the build log is what a person opens from the TestGrid cell.
```

## ci-kube-agents-pull-sweep

Shared notes: [s48](README.md#s48)

### `cron: "41 * * * *"`

```text
Hourly: a re-leased project's leftover pull requests stay out of grading
(head-commit check, kube-agents docs/ci-pool-projects.md 5.5), so the
interval costs tidiness only. Every ten minutes the sweep's reads were
~720 of the token-minter installation's 6,350 GitHub requests an hour;
hourly they are ~120. :41 is away from pool-pressure (:23) and the run
ends well before compute-sweep (:45).
```

### `cluster: build-kube-agents`

```text
Same cluster as the presubmit: Boskos is ClusterIP-only, and the sweep
holds each free project through it for the seconds a repository takes.
```

### `serviceAccountName: eval-pull-sweeper`

```text
Its own identity, never the presubmit's: eval-pull-sweeper is the one
service account with signer rights on the pool's minter keys and read on
the pool's GitLab tokens in kube-agents-prow, and no job that runs
pull-request code may run as it.
```

### `- |`

```text
The working directory after an extra_refs clone is the repo root. The
script takes only what Boskos hands out as free and releases every
project it takes, so a red here is a repository it could not sweep, not
a project it holds; exit 1 names the projects on stderr.
Two passes, GitHub then GitLab (kube-agents#2394), each over the free
projects with its own credential and its own report (pull-sweep.json,
pull-sweep-gitlab.json). Both run whatever the first returns, and the
job fails if either did: the GitLab pass also fails from 30 days before
the pool's GitLab token expires, naming it, which is how the yearly
rotation is announced.
```

## ci-kube-agents-minter-budget

Shared notes: [s48](README.md#s48), [s66](README.md#s66)

### `interval: 5m`

```text
Back to back: the next run starts five minutes after the last one
started, once that one has ended. A run reads once a minute for about
four minutes (--duration 270 below), so the published reading is a minute
or two old during a run and a few minutes old between runs. The eval job
ignores a reading older than five minutes (minter_budget_pause in
kube-agents hack/ci-eval-pr.sh). Not a cron: Prow drops a scheduled start
that falls while the last run is unfinished, and a five-minute cron
around a run this long can lose every other start. Not minimum_interval:
this repository's Go test (prow/tests) loads the config with a Prow
library that has no such field.
```

### `cluster: build-kube-agents`

```text
Same cluster as the pull sweep, whose identity this job runs as.
```

### `timeout: 10m`

```text
About four minutes of reads after one token mint. The script bounds
its own gcloud and GitHub calls; this ceiling is for a hung pod.
```

### `testgrid-create-test-group: "false"`

```text
No TestGrid tab: the result is the published object and the job log.
```

### `serviceAccountName: eval-pull-sweeper`

```text
The pull sweep's identity: eval-pull-sweeper is the one service account
with signer rights on the pool's minter keys, and no job that runs
pull-request code may run as it. Beyond those rights this job needs
write on the one object it publishes (kube-agents
docs/ci-pool-projects.md 5.5).
```

### `- |`

```text
The working directory after an extra_refs clone is the repo root. The
script signs through a pool project's key, mints a token that can read
one repository's metadata and nothing else, reads GET /rate_limit
(which GitHub does not charge) once a minute, writes each reading to
the object and the last one to the artifacts, and revokes the token
when it ends (a killed pod skips the revoke; the token expires within
the hour). It leases nothing from Boskos. The job is red when no
reading was published in the whole run or the script failed outright.
Once the last reading is over five minutes old, eval runs start their
cases without waiting.
```

## ci-kube-agents-compute-sweep

Shared notes: [s48](README.md#s48), [s66](README.md#s66)

### `cron: "45 * * * *"`

```text
Hourly: the script deletes only plants older than 4 hours
(DEFAULT_MAX_AGE_HOURS in hack/ci_sweep_compute_plants.py), so a shorter
interval deletes nothing more, and hourly deletes a leftover at most one
hour after it becomes old enough. Minute 45 is four minutes after the
pull-sweep's :41 and away from pool-pressure at :23, and a run that finds
nothing ends before the nightlies lease their projects at :00.
```

### `cluster: build-kube-agents`

```text
Same cluster as the presubmit: Boskos is ClusterIP-only, and the sweep
holds each free project through it while it lists and deletes.
```

### `timeout: 45m`

```text
Below the hourly interval. The script takes the 50 pool projects one at
a time. A project with no plant costs three gcloud list calls (about
15 s, estimated), so a clean run takes about 13 minutes. Each plant adds
five deletes (three addresses, a subnet, a VPC), about 2 minutes. A run
that this ceiling stops releases its project on SIGTERM.
```

### `serviceAccountName: eval-compute-sweeper`

```text
Its own identity, never the presubmit's: eval-compute-sweeper can list
and delete networks, subnets and addresses on every pool project, and no
job that runs pull-request code may run as it. It is not
eval-pull-sweeper or seeded-fleet-reconciler, so neither of those gets
Compute delete rights it does not need.
```

### `- |`

```text
The working directory after an extra_refs clone is the repo root. The
script takes only what Boskos hands out as free and releases every
project it takes, so a leased project is never touched. A red here is
a project it could not sweep fully; compute-sweep.json in the
artifacts names it and the resources it could not delete.
```

## ci-kube-agents-fleet-reconcile-daily

Shared notes: [s48](README.md#s48), [s13](README.md#s13)

### `cron: "30 8 * * *"`

```text
Daily, 08:30 UTC (4:30 AM Eastern, before the 11 AM digest that reports
it): every mapped pool project, asked for by name and held through Boskos
(free -> reconciling -> free) for its one apply, the leased ones asked for
again until the budget is spent. This pass catches what the on-merge run
(post-kube-agents-fleet-reconcile) did not reach, repairs what the CI
health bot's scan found drifted or absent, and rolls seeded-b's
NO_MINOR_UPGRADES maintenance exclusion forward; nothing else renews it,
and a lapsed exclusion lets GKE heal the planted lag.
```

### `cluster: build-kube-agents`

```text
Same cluster as the presubmit: Boskos is ClusterIP-only.
```

### `timeout: 6h`

```text
The run's own budget below is 5h30m: no project starts with less than
its 60-minute ceiling left, so the last one ends by the budget plus the
script's 120 s interrupt grace, and this ceiling is never what stops it.
```

### `grace_period: 3m`

```text
Above the script's 150 s worker drain (its 120 s tofu interrupt grace
and a margin): entrypoint sends SIGINT, the script forwards it to every
running tofu, and each releases its state lock before the pod is killed.
```

### `description: >-`

```text
No alert email: the CI health bot reads each run's finished.json and
report and posts a failed or overdue one to the Chat space (kube-agents
docs/ci-health.md, "The watched periodics").
```

### `serviceAccountName: seeded-fleet-reconciler`

```text
Its own identity, never the presubmit's: seeded-fleet-reconciler holds
container.admin and project IAM admin on every pool project, and no job
that runs pull-request code may run as it.
```

### `- |`

```text
The same image and OpenTofu install as the presubmit; the stack's
kubernetes provider needs gke-gcloud-auth-plugin, which the image has.
```

### `git remote add origin https://github.com/gke-labs/kube-agents.git`

```text
clonerefs builds the checkout with `git init` and a fetch by URL, so
it has no remote; --stop-when-moved fetches `origin main` by name and
refuses to start without it.
```

## ci-kube-agents-eval-nightly

Shared notes: [s17](README.md#s17), [s18](README.md#s18), [s37](README.md#s37), [s15](README.md#s15), [s22](README.md#s22), [s16](README.md#s16), [s01](README.md#s01), [s13](README.md#s13), [s04](README.md#s04), [s05](README.md#s05), [s02](README.md#s02), [s06](README.md#s06), [s23](README.md#s23), [s67](README.md#s67), [s20](README.md#s20), [s38](README.md#s38), [s45](README.md#s45), [s07](README.md#s07), [s08](README.md#s08), [s03](README.md#s03), [s24](README.md#s24), [s09](README.md#s09), [s10](README.md#s10), [s11](README.md#s11), [s21](README.md#s21), [s14](README.md#s14), [s12](README.md#s12)

### `cluster: build-kube-agents`

```text
The nightly catch-all (gke-labs/kube-agents#1021): runs the FULL eval
catalog against main -- every case the pull-kube-agents-smoke-test
presubmit runs, identically, plus the nightly-only cases too slow or too
redundant for a presubmit seat. EVAL_TIER=nightly below is what selects
that matrix; it is the only eval-selection difference from the presubmit,
whose spec this job otherwise copies verbatim: same Boskos lease from the
kube-agents-evals-project pool, same full cluster provisioning, deploy,
eval and teardown. Because Prow sets JOB_TYPE=periodic and no PULL_NUMBER
here, the repo script's main-branch-only paths arm themselves on this job
and stay off on the presubmit: `bench-gate record` emits the
baseline-append.jsonl artifact every night (and appends straight to the
evidence store once EVAL_BASELINE_STORE below is armed), which is what
fills the admission window the #925 gate machinery reads.

Grades spec.mode next (EVAL_MODE_NEXT=1 below), the mode a new install
gets and the one pull-kube-agents-smoke-test grades, so this job, its
-main-b to -main-e shards and its three writers thirds record the next-mode window the
presubmit is compared with (gke-labs/kube-agents#2007). Today mode is
retired (gke-labs/kube-agents#5752 and its stack), so no job proves a
rollback to it; the staging promotion pipeline proves the release path.
```

### `export EVAL_NIGHTLY_PART="main-a"`

```text
The main part: everything but the cases that request a pull
request, which ci-kube-agents-eval-nightly-writers and its -b and -c
thirds below run on leased projects of their own
(gke-labs/kube-agents#2467, #4238). Those run one
unit at a time after every other unit, against the project's one
GitOps repository, and on one project that phase and the infra
lock's stretch did not fit 480m together. The main part itself is
split in five disjoint shards (gke-labs/kube-agents#3384, option C,
then #4238; the split lives in hack/ci-eval-pr.sh): this job runs
main-a, the shard that carries the onboarding cases' chain and no
other stack case; ci-kube-agents-eval-nightly-main-b to -main-e run
main-b to main-e.
```

## ci-kube-agents-eval-nightly-main-b

Shared notes: [s17](README.md#s17), [s18](README.md#s18), [s37](README.md#s37), [s15](README.md#s15), [s22](README.md#s22), [s16](README.md#s16), [s01](README.md#s01), [s13](README.md#s13), [s04](README.md#s04), [s05](README.md#s05), [s02](README.md#s02), [s06](README.md#s06), [s23](README.md#s23), [s20](README.md#s20), [s49](README.md#s49), [s45](README.md#s45), [s07](README.md#s07), [s08](README.md#s08), [s03](README.md#s03), [s24](README.md#s24), [s09](README.md#s09), [s10](README.md#s10), [s11](README.md#s11), [s21](README.md#s21), [s14](README.md#s14), [s12](README.md#s12)

### `cluster: build-kube-agents`

```text
The main-b shard of the nightly's main part (gke-labs/kube-agents#3384,
option C, then #4238). After earlier budget overruns on one project,
hack/ci-eval-pr.sh split the main part into two halves on
EVAL_NIGHTLY_PART=main-a / main-b (gke-labs/kube-agents#3432), and later
into five shards, main-a to main-e, each stack chain a quarter of this
job's old one.
[Model names and per-run counts/timings scrubbed per public_surfaces.md.]
This job runs main-b on a
lease of its own while ci-kube-agents-eval-nightly above runs main-a and
ci-kube-agents-eval-nightly-main-c, -main-d and -main-e below run the rest.
Otherwise this is that job's spec, copied, as
ci-kube-agents-eval-nightly-writers is: the same lease pool, provisioning,
deploy, eval, teardown, identity, cron and log bucket, so its baseline
records and its logs land where the other parts' do (the dashboard joins
the builds into one night). All five shards append to the evidence store;
their cases are disjoint, so no case is recorded twice a night. The
Boskos owner, log path and build identity all derive from JOB_NAME and
BUILD_ID, so nothing below needs to differ by hand. Like the other
parts it grades spec.mode next (EVAL_MODE_NEXT=1 below).

What the copied comments below say about the whole job:
The nightly catch-all (gke-labs/kube-agents#1021): runs the FULL eval
catalog against main -- every case the pull-kube-agents-smoke-test
presubmit runs, identically, plus the nightly-only cases too slow or too
redundant for a presubmit seat. EVAL_TIER=nightly below is what selects
that matrix; it is the only eval-selection difference from the presubmit,
whose spec this job otherwise copies verbatim: same Boskos lease from the
kube-agents-evals-project pool, same full cluster provisioning, deploy,
eval and teardown. Because Prow sets JOB_TYPE=periodic and no PULL_NUMBER
here, the repo script's main-branch-only paths arm themselves on this job
and stay off on the presubmit: `bench-gate record` emits the
baseline-append.jsonl artifact every night (and appends straight to the
evidence store once EVAL_BASELINE_STORE below is armed), which is what
fills the admission window the #925 gate machinery reads.
```

### `export EVAL_MODE_NEXT="1"`

```text
─── spec.mode next ─────────────────────────────────────────────────
As ci-kube-agents-eval-nightly above: hack/ci-deploy.sh flips the
install to spec.mode next after the today-mode install has passed
its own gates, and hack/ci-eval-pr.sh runs this shard through the
gateway's inject door, less hack/eval/inject-lane-exclusions.txt.
The deploy admits the flag on this job, which has no PULL_NUMBER,
only by name (EVAL_MODE_NEXT_JOB_NAMES in hack/ci-deploy.sh, which
gke-labs/kube-agents#3934 extends: merge that first, or this job
reds at the deploy's refusal). bench-gate reads the inject transport
as the version key's next mode, so the lines this job appends file
under next and never reach today's window.
```

### `export EVAL_NIGHTLY_PART="main-b"`

```text
The main part: everything but the cases that request a pull
request, which ci-kube-agents-eval-nightly-writers and its -b and -c
thirds below run on leased projects of their own
(gke-labs/kube-agents#2467, #4238). Those run one
unit at a time after every other unit, against the project's one
GitOps repository, and on one project that phase and the infra
lock's stretch did not fit 480m together. The main part itself is
split in five disjoint shards (gke-labs/kube-agents#3384, option C,
then #4238; the split lives in hack/ci-eval-pr.sh): this job runs
main-b, the stack-bearing cases hack/eval/nightly-main-b.txt lists;
ci-kube-agents-eval-nightly runs main-a and -main-c, -main-d and
-main-e run the other shards.
```

## ci-kube-agents-validated-capabilities-1

Shared notes: [s15](README.md#s15), [s16](README.md#s16), [s53](README.md#s53), [s01](README.md#s01), [s13](README.md#s13), [s04](README.md#s04), [s05](README.md#s05), [s02](README.md#s02), [s06](README.md#s06), [s20](README.md#s20), [s07](README.md#s07), [s08](README.md#s08), [s03](README.md#s03), [s09](README.md#s09), [s10](README.md#s10), [s11](README.md#s11), [s14](README.md#s14), [s12](README.md#s12)

### `cluster: build-kube-agents`

```text
The Validated Capabilities lane, job 1 of 12 (gke-labs/kube-agents#3978):
the cases behind the Validated Capabilities page, graded on a lane of
their own. The tier export below makes hack/ci-eval-pr.sh run the suite's
cases alone, and EVAL_VALIDATED_CAPABILITIES_PART=all every one of them;
no presubmit or nightly case runs here, and no suite case runs anywhere
else. Jobs -1 to -12 are the same job twelve times over, each on a leased
project of its own, so a week gives every case 12 runs (12 jobs x 1
repetition), each from a different project. Jobs -2 to -12 reuse this job's decoration and spec by YAML
anchor; their names, and so their Boskos owners, log paths and build
identities, which all derive from JOB_NAME and BUILD_ID, are what differ.
The blocking roster is a subset of the presubmit, so rung 4 is disarmed by
construction: a failing suite case is a record for the page, never a red.
Otherwise this is ci-kube-agents-eval-nightly-main-b's spec, copied: the
same lease pool, provisioning, deploy, eval, teardown, identity and log
bucket, so its logs land beside the nightlies' under
logs/ci-kube-agents-validated-capabilities-<N>/ for the page's fetcher.

What it grades: a RELEASE, not main's head. The script below resolves the
newest GA version tag (0.24.0, ...) to the commit whose published images
the release promoted (scripts/release/common.sh resolve_source_image_commit:
the stamp commit's parent), checks the tree out there and hands the commit
to hack/ci-deploy.sh as RC_COMMIT_SHA, which installs the published
ghcr.io images at that commit and builds nothing, the way
post-kube-agents-eval-rc measures a candidate. The suite's cases, bench
and tier are therefore the release's own: a release whose tree has no
suite case (every release before the suite's first case merged) is
logged and skipped with exit 0, so the page reads "No run" for it rather
than the lane reading red. The tag, the commit and the registry are
written to artifacts/release-under-test.json for the page's fetcher,
which groups repetitions by release, and for the Sunday backup below.

EVAL_REPETITIONS=1 and EVAL_TASK_PARALLELISM=1. One window per release,
scored by the page's rule over every scored repetition of that release
across builds; a repetition the harness records as infrastructure
(KUBE_AGENTS_INFRA_FAILURE) sits outside the scored count. The harness
writes a case's record only after its last repetition (grade_case in
hack/ci-eval-pr.sh), so a build must finish every case it starts: a
deadline-cut build records nothing for the case it was in. The lane is
serial under the harness's infrastructure lock, so the parallelism buys
nothing and 1 keeps one plant on the host at a time.

Saturday 14:00 UTC (09:00 EST): after the nightlies end and in the window
the pool is idle (about 30 free projects on a weekend morning, against 1
to 2 at the nightlies' hour on a weeknight); twelve jobs lease twelve
projects. Sunday 14:00 UTC is a backup for Saturday: it grades
Saturday's release, even when a GA was cut since, and exits 0 before its
lease when this job's Saturday build graded that release to a verdict. Horologium creates the run on
the cron, which is what gives Deck a ProwJob to Rerun from. A Rerun on
any day but Sunday always runs, and grades the newest GA of its day; a
Rerun on Sunday follows the backup rule and may exit 0 having graded
nothing.
```

### `max_concurrency: 1`

```text
A Rerun pressed while the weekly run is still going must queue, not
stack a second lease and a second full provisioning behind the first.
```

### `timeout: 1200m`

```text
The whole suite at 1 repetition, sized from build 2122395161064378368 with margin under
this limit. Past the limit a build is cut inside its last cases, which then record nothing
(the job comment above), so the suite takes sections again rather
than a longer limit. A Sunday backup near the ceiling holds its twelve pool projects into
Monday morning, over Monday's nightlies and first presubmits.
[Per-repetition timing details scrubbed per public_surfaces.md.]
```

### `testgrid-create-test-group: "false"`

```text
No TestGrid tab on purpose: the team reads this run through the
Validated Capabilities page and the eval dashboard
(gke-labs/kube-agents#1335) rather than a second UI, so the
googleoss-kube-agents dashboard keeps only the pool-pressure tab.
```

### `source scripts/release/common.sh`

```text
The release under test: the newest GA version tag, resolved to the
commit whose published images the release promoted. Resolved before
the lease, so a release with nothing to grade holds no project, and
before the tool installs, so a Sunday backup with nothing to add
skips without depending on apt, uv or the Go proxy. The
checkout follows hack/ci-eval-rc.sh's order (resolve, detach, then
the RELEASE's scripts run), and RC_COMMIT_SHA makes the release's
hack/ci-deploy.sh install the published images at that commit.
```

### `NEWEST_GA_TAG="$(get_latest_ga_tag)"`

```text
Which release a run grades: the newest GA tag. This one line is the
input; a change to which release the lane grades replaces it.
```

### `LANE_DECISION="$(python3 hack/validated_capabilities_release.py --newest-ga "${NEWEST_GA_TAG}" --job "${JOB_NAME}" --build "${BUILD_ID}")"`

```text
─── Sunday backup ──────────────────────────────────────────────────
Saturday's build grades the week; Sunday's is its backup, so it
grades Saturday's release, not a GA cut since, and exits 0 here,
before any lease, when this job's Saturday build graded that release
to a verdict, red or green. kube-agents' hack/validated_capabilities_release.py
(main's copy, read before the checkout moves to the release; the
kube-agents change that adds it merges before this job) holds
the rule and its tests: it prints `grade <tag>` or `skip <tag>
<build>`, grades the newest GA on any other day (a Rerun), and
treats an unreadable record as absent. max_concurrency: 1 queues a
Sunday build behind a Saturday build still running, so it reads a
finished one.
```

### `mkdir -p "${ARTIFACTS:-/logs/artifacts}"`

```text
The CI health watch reads a job's latest finished build; this
marker sends it to Saturday's build, so a red Saturday stays a note
(kube-agents scripts/eval_dashboard/periodics.py). It exits before
release-under-test.json is written, so the page's reader, which
reads only builds carrying that file, never takes it for a run.
```

### `export EVAL_TIER="certification"`

```text
The tier switch: hack/ci-eval-pr.sh runs the suite's cases alone
under it, and refuses a tier it does not recognise. The release
check below sets the tier's name and the part (all) to the names the
release's tree uses.
```

### `export EVAL_MODE_NEXT="1"`

```text
─── spec.mode next ─────────────────────────────────────────────────
As ci-kube-agents-eval-nightly above: hack/ci-deploy.sh flips the
install to spec.mode next after the today-mode install has passed
its own gates, and hack/ci-eval-pr.sh runs the suite through the
gateway's inject door, less hack/eval/inject-lane-exclusions.txt.
The release's hack/ci-deploy.sh no longer reads this flag or admits
jobs by name; it stays for releases older than that. bench-gate
reads the inject transport as the version key's next mode.
```

### `export REGISTRY_PREFIX="us-docker.pkg.dev/kube-agents-prow/kube-agents-candidates"`

```text
─── Where the release's commit images are ───────────────────────────
The release's images by commit tag, which hack/ci-deploy.sh checks
(check_commit_images_exist) and installs from: since
gke-labs/kube-agents#7411 (first release 0.53.0) CI no longer pushes
commit-tagged images to GHCR, so unset, the check reads
ghcr.io/gke-labs/kube-agents and fails. The candidate repository
holds the releases' commit images, as post-kube-agents-eval-rc
reads them. Needs this job's identity (eval-baseline-recorder) to
hold roles/artifactregistry.reader on that repository; the leased
pool projects' nodes already pull from it.
```

### `export EVAL_TASK_PARALLELISM="1"`

```text
1, not the nightly's 6: every suite case carries a stack and the
harness runs stack-bearing units one at a time under its
infrastructure lock, so a wider fan-out buys nothing here. 1
repetition per build, twelve jobs a week (the job comment above).
```

### `export EVAL_BASELINE_STORE="gs://kube-agents-evals-bench/evidence"`

```text
─── Baseline evidence store: read only ─────────────────────────────
Exported for the read, like a presubmit. hack/ci-eval-pr.sh sets
EVAL_IS_MAIN_RUN=false under EVAL_TIER=certification, so this lane
appends nothing to the store; its record is the logs bucket above,
which the certified-capabilities page reads. The identity still
holds objectCreator because the spec is the nightly's, copied; the
script's opt-out is what keeps the write from happening.
```

### `if git grep -q '^suite: validated-capabilities$' "${RELEASE_COMMIT}" -- 'bench/tasks/*/task.yaml'; then`

```text
A release carries the suite when its roster file lists a case or, once
the roster is generated from the task files, when any task.yaml carries
the suite line; either form admits the release. A release that names
the suite `validated-capabilities` reads the tier and the part under
that name, so the job hands its own scripts the names its tree uses.
```

### `( "${BOSKOSCTL[@]}" heartbeat --resource "${RESOURCE}" --period=30s --retries=8 --timeout=1220m || true`

```text
The abort fallback fires only while the eval is still running. Once
cleanup() has touched the sentinel the resource is on its way back
to the pool, so an expiring heartbeat is expected and must not
signal a script that is mid-teardown. `$$` is still this script's
PID inside the subshell, which is what the comment below is about.

--timeout outlives the job, and ANY exit of the heartbeat aborts the
run, exit 0 included. boskosctl stops beating at its --timeout (5h by
default) and exits 0; four kube-agents smoke runs held past that point
on 2026-10-14 lost their leases while still running, the reaper handed
their projects to other runs, and at the ceiling their teardowns
uninstalled the new tenants (gke-labs/kube-agents#3129). This job's
timeout is 1200m, so a heartbeat that stops before then means the
project is about to be taken away, whatever its exit status says.
```

## ci-kube-agents-validated-capabilities-2

### `cluster: build-kube-agents`

```text
The Validated Capabilities lane, job 2 of 12 (gke-labs/kube-agents#3978):
ci-kube-agents-validated-capabilities-1's decoration and spec by YAML
anchor, and that job's comments hold the reasons. The whole suite at 1
repetition on a leased project of its own; its logs land under
logs/ci-kube-agents-validated-capabilities-2/.
```

## ci-kube-agents-validated-capabilities-3

### `cluster: build-kube-agents`

```text
The Validated Capabilities lane, job 3 of 12 (gke-labs/kube-agents#3978):
ci-kube-agents-validated-capabilities-1's decoration and spec by YAML
anchor, and that job's comments hold the reasons. The whole suite at 1
repetition on a leased project of its own; its logs land under
logs/ci-kube-agents-validated-capabilities-3/.
```

## ci-kube-agents-validated-capabilities-4

### `cluster: build-kube-agents`

```text
The Validated Capabilities lane, job 4 of 12 (gke-labs/kube-agents#3978):
ci-kube-agents-validated-capabilities-1's decoration and spec by YAML
anchor, and that job's comments hold the reasons. The whole suite at 1
repetition on a leased project of its own; its logs land under
logs/ci-kube-agents-validated-capabilities-4/.
```

## ci-kube-agents-validated-capabilities-5

### `cluster: build-kube-agents`

```text
The Validated Capabilities lane, job 5 of 12 (gke-labs/kube-agents#3978):
ci-kube-agents-validated-capabilities-1's decoration and spec by YAML
anchor, and that job's comments hold the reasons. The whole suite at 1
repetition on a leased project of its own; its logs land under
logs/ci-kube-agents-validated-capabilities-5/.
```

## ci-kube-agents-validated-capabilities-6

### `cluster: build-kube-agents`

```text
The Validated Capabilities lane, job 6 of 12 (gke-labs/kube-agents#3978):
ci-kube-agents-validated-capabilities-1's decoration and spec by YAML
anchor, and that job's comments hold the reasons. The whole suite at 1
repetition on a leased project of its own; its logs land under
logs/ci-kube-agents-validated-capabilities-6/.
```

## ci-kube-agents-validated-capabilities-7

### `cluster: build-kube-agents`

```text
The Validated Capabilities lane, job 7 of 12 (gke-labs/kube-agents#3978):
ci-kube-agents-validated-capabilities-1's decoration and spec by YAML
anchor, and that job's comments hold the reasons. The whole suite at 1
repetition on a leased project of its own; its logs land under
logs/ci-kube-agents-validated-capabilities-7/.
```

## ci-kube-agents-validated-capabilities-8

### `cluster: build-kube-agents`

```text
The Validated Capabilities lane, job 8 of 12 (gke-labs/kube-agents#3978):
ci-kube-agents-validated-capabilities-1's decoration and spec by YAML
anchor, and that job's comments hold the reasons. The whole suite at 1
repetition on a leased project of its own; its logs land under
logs/ci-kube-agents-validated-capabilities-8/.
```

## ci-kube-agents-validated-capabilities-9

### `cluster: build-kube-agents`

```text
The Validated Capabilities lane, job 9 of 12 (gke-labs/kube-agents#3978):
ci-kube-agents-validated-capabilities-1's decoration and spec by YAML
anchor, and that job's comments hold the reasons. The whole suite at 1
repetition on a leased project of its own; its logs land under
logs/ci-kube-agents-validated-capabilities-9/.
```

## ci-kube-agents-validated-capabilities-10

### `cluster: build-kube-agents`

```text
The Validated Capabilities lane, job 10 of 12 (gke-labs/kube-agents#3978):
ci-kube-agents-validated-capabilities-1's decoration and spec by YAML
anchor, and that job's comments hold the reasons. The whole suite at 1
repetition on a leased project of its own; its logs land under
logs/ci-kube-agents-validated-capabilities-10/.
```

## ci-kube-agents-validated-capabilities-11

### `cluster: build-kube-agents`

```text
The Validated Capabilities lane, job 11 of 12 (gke-labs/kube-agents#3978):
ci-kube-agents-validated-capabilities-1's decoration and spec by YAML
anchor, and that job's comments hold the reasons. The whole suite at 1
repetition on a leased project of its own; its logs land under
logs/ci-kube-agents-validated-capabilities-11/.
```

## ci-kube-agents-validated-capabilities-12

### `cluster: build-kube-agents`

```text
The Validated Capabilities lane, job 12 of 12 (gke-labs/kube-agents#3978):
ci-kube-agents-validated-capabilities-1's decoration and spec by YAML
anchor, and that job's comments hold the reasons. The whole suite at 1
repetition on a leased project of its own; its logs land under
logs/ci-kube-agents-validated-capabilities-12/.
```

## ci-kube-agents-validated-capabilities-publish

### `cluster: build-kube-agents`

```text
The Validated Capabilities lane's publish job: no lease, the lane's
identity (eval-baseline-recorder) and its log bucket. It runs
scripts/eval_dashboard/publish_validated_list.py publish from main,
which finds the newest release the lane jobs' newest builds name, copies
every lane build of it, and writes validated-capabilities.json into this
build's artifacts. Each release's packaging (release-publish.yml, through
package_release_bundle.sh) carries the newest passed build's list into its
signed assets. It goes red, and writes nothing, until every lane job's
newest build names that release (the error names the jobs behind), on
anything the fetch or the write refuses, while a job's newest build of
that release evaluated no case (not_evaluated), and on a validated case
id the carry would refuse; a Rerun once the lane has caught up publishes
then. A weekday lane Rerun grades the newest GA, so catching up takes the
next weekend's builds or a Rerun of all twelve jobs. A release with a lane build that began grading and did not finish gets no list; the next release the lane grades gets one. The reads are the ones
the lane jobs already make of the same bucket, and the only write is
this build's own artifacts upload.
```

### `cron: "0 12 * * 1"`

```text
Monday 12:00 UTC: after the latest a Sunday backup build can end, so the
week's grading is in the bucket before it is read.
```

### `git fetch --quiet --tags https://github.com/gke-labs/kube-agents.git`

```text
The graded release's commit is read for its commit time. A patch cut on
a release line has its commit off main, reachable only through its tag,
so the job fetches the tags as the lane jobs do. By URL: clonerefs builds
the checkout with `git init` and a fetch by URL, so it has no remote
named origin.
```

## ci-kube-agents-eval-nightly-main-c

Shared notes: [s54](README.md#s54), [s17](README.md#s17), [s18](README.md#s18), [s37](README.md#s37), [s15](README.md#s15), [s22](README.md#s22), [s16](README.md#s16), [s01](README.md#s01), [s13](README.md#s13), [s04](README.md#s04), [s05](README.md#s05), [s02](README.md#s02), [s06](README.md#s06), [s23](README.md#s23), [s20](README.md#s20), [s49](README.md#s49), [s45](README.md#s45), [s07](README.md#s07), [s08](README.md#s08), [s03](README.md#s03), [s24](README.md#s24), [s09](README.md#s09), [s10](README.md#s10), [s11](README.md#s11), [s21](README.md#s21), [s14](README.md#s14), [s12](README.md#s12)

### `cluster: build-kube-agents`

```text
The main-c shard of the nightly's main part (gke-labs/kube-agents#4238).
After main-a repeatedly hit its 840m budget (carrying the onboarding
cases' chain under one state lock), hack/ci-eval-pr.sh
[Model names and per-run counts/timings scrubbed per public_surfaces.md.]
now runs the main part as five shards, EVAL_NIGHTLY_PART=main-a to
main-e: main-a keeps the onboarding chain and no other stack case, and
hack/eval/nightly-main-b.txt to nightly-main-e.txt deal every other
stack case across main-b to main-e, so a new stack case leaves hours of
headroom under 840m. Otherwise this is the main-b
job's spec, copied: the same lease pool, provisioning, deploy, eval,
teardown, identity, cron and log bucket, so its baseline records and its
logs land where the other parts' do (the dashboard joins the builds into
one night). The shards' cases are disjoint, so no case is recorded twice
a night. The Boskos owner, log path and build identity all derive from
JOB_NAME and BUILD_ID, so nothing below needs to differ by hand. The
deploy admits EVAL_MODE_NEXT=1 here by job name (EVAL_MODE_NEXT_JOB_NAMES
in hack/ci-deploy.sh), so until the gke-labs/kube-agents change that adds
this name merges this job reds at the deploy's refusal, a minute after
its lease. That is the expected state for the night between the two
merges: this change lands first, because the kube-agents change gives
main-a and main-b their new, narrower meaning the night it lands, and the
cases of main-c, main-d and main-e would run nowhere until these jobs exist.
```

### `export EVAL_MODE_NEXT="1"`

```text
─── spec.mode next ─────────────────────────────────────────────────
As ci-kube-agents-eval-nightly above: hack/ci-deploy.sh flips the
install to spec.mode next after the today-mode install has passed
its own gates, and hack/ci-eval-pr.sh runs this shard through the
gateway's inject door, less hack/eval/inject-lane-exclusions.txt.
The deploy admits the flag on this job, which has no PULL_NUMBER,
only by name (EVAL_MODE_NEXT_JOB_NAMES in hack/ci-deploy.sh, which
the gke-labs/kube-agents change that teaches hack/ci-eval-pr.sh the
main-c part also extends; until it merges this job reds at the
deploy's refusal, as the header says). bench-gate reads the inject transport
as the version key's next mode, so the lines this job appends file
under next and never reach today's window.
```

### `export EVAL_NIGHTLY_PART="main-c"`

```text
The main part: everything but the cases that request a pull
request, which ci-kube-agents-eval-nightly-writers and its -b and -c
thirds below run on leased projects of their own
(gke-labs/kube-agents#2467, #4238). Those run one
unit at a time after every other unit, against the project's one
GitOps repository, and on one project that phase and the infra
lock's stretch did not fit 480m together. The main part itself is
split in five disjoint shards (gke-labs/kube-agents#3384, option C,
then #4238; the split lives in hack/ci-eval-pr.sh): this job runs
main-c, the stack-bearing cases hack/eval/nightly-main-c.txt lists;
ci-kube-agents-eval-nightly runs main-a and -main-b, -main-d and
-main-e run the other shards.
```

## ci-kube-agents-eval-nightly-main-d

Shared notes: [s54](README.md#s54), [s17](README.md#s17), [s18](README.md#s18), [s37](README.md#s37), [s15](README.md#s15), [s22](README.md#s22), [s16](README.md#s16), [s01](README.md#s01), [s13](README.md#s13), [s04](README.md#s04), [s05](README.md#s05), [s02](README.md#s02), [s06](README.md#s06), [s23](README.md#s23), [s20](README.md#s20), [s49](README.md#s49), [s45](README.md#s45), [s07](README.md#s07), [s08](README.md#s08), [s03](README.md#s03), [s24](README.md#s24), [s09](README.md#s09), [s10](README.md#s10), [s11](README.md#s11), [s21](README.md#s21), [s14](README.md#s14), [s12](README.md#s12)

### `cluster: build-kube-agents`

```text
The main-d shard of the nightly's main part (gke-labs/kube-agents#4238).
After main-a repeatedly hit its 840m budget (carrying the onboarding
cases' chain under one state lock), hack/ci-eval-pr.sh
[Model names and per-run counts/timings scrubbed per public_surfaces.md.]
now runs the main part as five shards, EVAL_NIGHTLY_PART=main-a to
main-e: main-a keeps the onboarding chain and no other stack case, and
hack/eval/nightly-main-b.txt to nightly-main-e.txt deal every other
stack case across main-b to main-e, so a new stack case leaves hours of
headroom under 840m. Otherwise this is the main-b
job's spec, copied: the same lease pool, provisioning, deploy, eval,
teardown, identity, cron and log bucket, so its baseline records and its
logs land where the other parts' do (the dashboard joins the builds into
one night). The shards' cases are disjoint, so no case is recorded twice
a night. The Boskos owner, log path and build identity all derive from
JOB_NAME and BUILD_ID, so nothing below needs to differ by hand. The
deploy admits EVAL_MODE_NEXT=1 here by job name (EVAL_MODE_NEXT_JOB_NAMES
in hack/ci-deploy.sh), so until the gke-labs/kube-agents change that adds
this name merges this job reds at the deploy's refusal, a minute after
its lease. That is the expected state for the night between the two
merges: this change lands first, because the kube-agents change gives
main-a and main-b their new, narrower meaning the night it lands, and the
cases of main-c, main-d and main-e would run nowhere until these jobs exist.
```

### `export EVAL_MODE_NEXT="1"`

```text
─── spec.mode next ─────────────────────────────────────────────────
As ci-kube-agents-eval-nightly above: hack/ci-deploy.sh flips the
install to spec.mode next after the today-mode install has passed
its own gates, and hack/ci-eval-pr.sh runs this shard through the
gateway's inject door, less hack/eval/inject-lane-exclusions.txt.
The deploy admits the flag on this job, which has no PULL_NUMBER,
only by name (EVAL_MODE_NEXT_JOB_NAMES in hack/ci-deploy.sh, which
the gke-labs/kube-agents change that teaches hack/ci-eval-pr.sh the
main-d part also extends; until it merges this job reds at the
deploy's refusal, as the header says). bench-gate reads the inject transport
as the version key's next mode, so the lines this job appends file
under next and never reach today's window.
```

### `export EVAL_NIGHTLY_PART="main-d"`

```text
The main part: everything but the cases that request a pull
request, which ci-kube-agents-eval-nightly-writers and its -b and -c
thirds below run on leased projects of their own
(gke-labs/kube-agents#2467, #4238). Those run one
unit at a time after every other unit, against the project's one
GitOps repository, and on one project that phase and the infra
lock's stretch did not fit 480m together. The main part itself is
split in five disjoint shards (gke-labs/kube-agents#3384, option C,
then #4238; the split lives in hack/ci-eval-pr.sh): this job runs
main-d, the stack-bearing cases hack/eval/nightly-main-d.txt lists;
ci-kube-agents-eval-nightly runs main-a and -main-b, -main-c, -main-e run the
other shards.
```

## ci-kube-agents-eval-nightly-main-e

Shared notes: [s54](README.md#s54), [s17](README.md#s17), [s18](README.md#s18), [s37](README.md#s37), [s15](README.md#s15), [s22](README.md#s22), [s16](README.md#s16), [s01](README.md#s01), [s13](README.md#s13), [s04](README.md#s04), [s05](README.md#s05), [s02](README.md#s02), [s06](README.md#s06), [s23](README.md#s23), [s20](README.md#s20), [s49](README.md#s49), [s45](README.md#s45), [s07](README.md#s07), [s08](README.md#s08), [s03](README.md#s03), [s24](README.md#s24), [s09](README.md#s09), [s10](README.md#s10), [s11](README.md#s11), [s21](README.md#s21), [s14](README.md#s14), [s12](README.md#s12)

### `cluster: build-kube-agents`

```text
The main-e shard of the nightly's main part (gke-labs/kube-agents#4238).
After main-a repeatedly hit its 840m budget (carrying the onboarding
cases' chain under one state lock), hack/ci-eval-pr.sh
[Model names and per-run counts/timings scrubbed per public_surfaces.md.]
now runs the main part as five shards, EVAL_NIGHTLY_PART=main-a to
main-e: main-a keeps the onboarding chain and no other stack case, and
hack/eval/nightly-main-b.txt to nightly-main-e.txt deal every other
stack case across main-b to main-e, so a new stack case leaves hours of
headroom under 840m. Otherwise this is the main-b
job's spec, copied: the same lease pool, provisioning, deploy, eval,
teardown, identity, cron and log bucket, so its baseline records and its
logs land where the other parts' do (the dashboard joins the builds into
one night). The shards' cases are disjoint, so no case is recorded twice
a night. The Boskos owner, log path and build identity all derive from
JOB_NAME and BUILD_ID, so nothing below needs to differ by hand. The
deploy admits EVAL_MODE_NEXT=1 here by job name (EVAL_MODE_NEXT_JOB_NAMES
in hack/ci-deploy.sh), so until the gke-labs/kube-agents change that adds
this name merges this job reds at the deploy's refusal, a minute after
its lease. That is the expected state for the night between the two
merges: this change lands first, because the kube-agents change gives
main-a and main-b their new, narrower meaning the night it lands, and the
cases of main-c, main-d and main-e would run nowhere until these jobs exist.
```

### `export EVAL_MODE_NEXT="1"`

```text
─── spec.mode next ─────────────────────────────────────────────────
As ci-kube-agents-eval-nightly above: hack/ci-deploy.sh flips the
install to spec.mode next after the today-mode install has passed
its own gates, and hack/ci-eval-pr.sh runs this shard through the
gateway's inject door, less hack/eval/inject-lane-exclusions.txt.
The deploy admits the flag on this job, which has no PULL_NUMBER,
only by name (EVAL_MODE_NEXT_JOB_NAMES in hack/ci-deploy.sh, which
the gke-labs/kube-agents change that teaches hack/ci-eval-pr.sh the
main-e part also extends; until it merges this job reds at the
deploy's refusal, as the header says). bench-gate reads the inject transport
as the version key's next mode, so the lines this job appends file
under next and never reach today's window.
```

### `export EVAL_NIGHTLY_PART="main-e"`

```text
The main part: everything but the cases that request a pull
request, which ci-kube-agents-eval-nightly-writers and its -b and -c
thirds below run on leased projects of their own
(gke-labs/kube-agents#2467, #4238). Those run one
unit at a time after every other unit, against the project's one
GitOps repository, and on one project that phase and the infra
lock's stretch did not fit 480m together. The main part itself is
split in five disjoint shards (gke-labs/kube-agents#3384, option C,
then #4238; the split lives in hack/ci-eval-pr.sh): this job runs
main-e, the stack-bearing cases hack/eval/nightly-main-e.txt lists;
ci-kube-agents-eval-nightly runs main-a and -main-b, -main-c, -main-d run the
other shards.
```

## ci-kube-agents-eval-nightly-writers

Shared notes: [s17](README.md#s17), [s18](README.md#s18), [s39](README.md#s39), [s15](README.md#s15), [s22](README.md#s22), [s16](README.md#s16), [s01](README.md#s01), [s13](README.md#s13), [s04](README.md#s04), [s05](README.md#s05), [s02](README.md#s02), [s06](README.md#s06), [s23](README.md#s23), [s67](README.md#s67), [s20](README.md#s20), [s77](README.md#s77), [s40](README.md#s40), [s56](README.md#s56), [s07](README.md#s07), [s08](README.md#s08), [s03](README.md#s03), [s24](README.md#s24), [s09](README.md#s09), [s10](README.md#s10), [s11](README.md#s11), [s19](README.md#s19), [s14](README.md#s14), [s12](README.md#s12)

### `cluster: build-kube-agents`

```text
The nightly's second part (gke-labs/kube-agents#2467): the cases that
request a pull request, the stopped asks and the writes_alone cases, on a
project of their own. hack/ci-eval-pr.sh runs them one unit at a time,
after every other unit and each after a reset of the project's GitOps
repository, so on one project they waited behind the whole of
ci-kube-agents-eval-nightly's matrix and ran into its deadline. For the sharded layout (gke-labs/kube-agents#4238) the part itself runs as
three thirds on three projects after hitting the 360m limit as a single job.
[Model names and per-run counts/timings scrubbed per public_surfaces.md.]
EVAL_NIGHTLY_PART=writers-a
below selects this job's third; ci-kube-agents-eval-nightly-writers-b and
-writers-c below run the other two (hack/eval/nightly-writers-b.txt and
nightly-writers-c.txt place them), and the main job above and
ci-kube-agents-eval-nightly-main-b to -main-e run the rest with
EVAL_NIGHTLY_PART=main-a to main-e. This change lands before the
gke-labs/kube-agents change that teaches hack/ci-eval-pr.sh the new
parts, so for the night between the two merges this job reds at the part
check's refusal of writers-a (one lost writers night) and the two below
at the deploy's; the other order would leave the cases of main-c to
main-e unrun until these jobs exist. Otherwise this is
that job's spec, copied: the same lease from the kube-agents-evals-project
pool, provisioning, deploy, eval, teardown, identity and log bucket, so
its baseline records and its logs land where the main part's do (the
dashboard joins the builds into one night). Like the main part it
grades spec.mode next (EVAL_MODE_NEXT=1 below).
```

## ci-kube-agents-eval-nightly-slack

Shared notes: [s13](README.md#s13), [s02](README.md#s02)

### `cluster: build-kube-agents`

```text
The Slack lane (gke-labs/kube-agents#5400 item 4, #5546): advisory. EVAL_SLACK_LANE=1 makes
hack/ci-deploy.sh install with Slack on through the eval Slack app (its secrets, slack-eval-*,
read from Secret Manager in kube-agents-prow), and hack/ci-eval-pr.sh run hack/slack-lane/run.sh
in place of the matrix: each case in hack/slack-lane/cases.txt once, through real Slack. It
exits 0 whatever the cases did and records no baseline. Without the secrets, or without
roles/secretmanager.secretAccessor on them for eval-baseline-recorder (gke-labs/kube-agents
docs/ci-pool-projects.md 5.12), it installs without Slack and the lane logs one skip line. One case at a time on its own project, at
07:00 UTC, after the replay lane, so it does not contend with the midnight parts for the pool.
```

## ci-kube-agents-eval-nightly-writers-b

Shared notes: [s17](README.md#s17), [s18](README.md#s18), [s39](README.md#s39), [s15](README.md#s15), [s22](README.md#s22), [s16](README.md#s16), [s01](README.md#s01), [s13](README.md#s13), [s04](README.md#s04), [s05](README.md#s05), [s02](README.md#s02), [s06](README.md#s06), [s23](README.md#s23), [s78](README.md#s78), [s20](README.md#s20), [s40](README.md#s40), [s56](README.md#s56), [s07](README.md#s07), [s08](README.md#s08), [s03](README.md#s03), [s24](README.md#s24), [s09](README.md#s09), [s10](README.md#s10), [s11](README.md#s11), [s19](README.md#s19), [s14](README.md#s14), [s12](README.md#s12)

### `cluster: build-kube-agents`

```text
The second third of the nightly's writers part (gke-labs/kube-agents#4238):
the cases that request a pull request, the stopped asks and the
writes_alone cases run one unit at a time, each after a reset of the
leased project's one GitOps repository, so a second and a third project
are what run them three at once. hack/ci-eval-pr.sh places a case in this
third when hack/eval/nightly-writers-b.txt lists it (EVAL_NIGHTLY_PART=writers-b
below); ci-kube-agents-eval-nightly-writers above runs writers-a.
Otherwise this is that job's spec, copied: the same lease pool,
provisioning, deploy, eval, teardown, identity, cron and log bucket, so
its baseline records and its logs land where the other parts' do (the
dashboard joins the builds into one night). The thirds' cases are
disjoint, so no case is recorded twice a night. The Boskos owner, log
path and build identity all derive from JOB_NAME and BUILD_ID, so nothing
below needs to differ by hand. The deploy admits EVAL_MODE_NEXT=1 here by
job name (EVAL_MODE_NEXT_JOB_NAMES in hack/ci-deploy.sh), so until the
gke-labs/kube-agents change that adds this name merges this job reds at
the deploy's refusal, a minute after its lease: the expected state for the
night between the two merges, since this change lands first (the main
jobs' header says why).
```

### `export EVAL_NIGHTLY_PART="writers-b"`

```text
This job's part: the cases hack/eval/nightly-writers-b.txt lists.
```

## ci-kube-agents-eval-nightly-writers-c

Shared notes: [s17](README.md#s17), [s18](README.md#s18), [s39](README.md#s39), [s15](README.md#s15), [s22](README.md#s22), [s16](README.md#s16), [s01](README.md#s01), [s13](README.md#s13), [s04](README.md#s04), [s05](README.md#s05), [s02](README.md#s02), [s06](README.md#s06), [s23](README.md#s23), [s78](README.md#s78), [s20](README.md#s20), [s40](README.md#s40), [s56](README.md#s56), [s07](README.md#s07), [s08](README.md#s08), [s03](README.md#s03), [s24](README.md#s24), [s09](README.md#s09), [s10](README.md#s10), [s11](README.md#s11), [s19](README.md#s19), [s14](README.md#s14), [s12](README.md#s12)

### `cluster: build-kube-agents`

```text
The last third of the nightly's writers part (gke-labs/kube-agents#4238):
the cases that request a pull request, the stopped asks and the
writes_alone cases run one unit at a time, each after a reset of the
leased project's one GitOps repository, so a second and a third project
are what run them three at once. hack/ci-eval-pr.sh places a case in this
third when hack/eval/nightly-writers-c.txt lists it (EVAL_NIGHTLY_PART=writers-c
below); ci-kube-agents-eval-nightly-writers above runs writers-a.
Otherwise this is that job's spec, copied: the same lease pool,
provisioning, deploy, eval, teardown, identity, cron and log bucket, so
its baseline records and its logs land where the other parts' do (the
dashboard joins the builds into one night). The thirds' cases are
disjoint, so no case is recorded twice a night. The Boskos owner, log
path and build identity all derive from JOB_NAME and BUILD_ID, so nothing
below needs to differ by hand. The deploy admits EVAL_MODE_NEXT=1 here by
job name (EVAL_MODE_NEXT_JOB_NAMES in hack/ci-deploy.sh), so until the
gke-labs/kube-agents change that adds this name merges this job reds at
the deploy's refusal, a minute after its lease: the expected state for the
night between the two merges, since this change lands first (the main
jobs' header says why).
```

### `export EVAL_NIGHTLY_PART="writers-c"`

```text
This job's part: the cases hack/eval/nightly-writers-c.txt lists.
```

## ci-kube-agents-eval-nightly-session-front-door

Shared notes: [s17](README.md#s17), [s18](README.md#s18), [s37](README.md#s37), [s15](README.md#s15), [s25](README.md#s25), [s16](README.md#s16), [s01](README.md#s01), [s13](README.md#s13), [s04](README.md#s04), [s05](README.md#s05), [s02](README.md#s02), [s06](README.md#s06), [s26](README.md#s26), [s27](README.md#s27), [s28](README.md#s28), [s29](README.md#s29), [s38](README.md#s38), [s30](README.md#s30), [s07](README.md#s07), [s08](README.md#s08), [s03](README.md#s03), [s31](README.md#s31), [s09](README.md#s09), [s10](README.md#s10), [s11](README.md#s11), [s46](README.md#s46), [s21](README.md#s21), [s14](README.md#s14), [s12](README.md#s12)

### `cluster: build-kube-agents`

```text
The session front door's side of the front-door A/B
(gke-labs/kube-agents#6539): ci-kube-agents-eval-nightly as it stands
above (the main-a shard), with two differences.
EVAL_FRONT_DOOR=session makes the default session the install's front
door, at the session cap an install ships with
(EVAL_FRONT_DOOR_SESSIONS=shipped). And after the Boskos release,
scripts/eval_front_door_nightly.py compares this run with the same
night's ci-kube-agents-eval-nightly and writes
front-door-ab/report.md to this build's artifacts. A session run records
under the evidence store's next-session key, publishes no dashboard rows
and records no replay, so it changes nothing the nightly above records.
Advisory: nothing gates on it.
```

### `export EVAL_NIGHTLY_PART="main-a"`

```text
The main part: everything but the cases that request a pull
request, which ci-kube-agents-eval-nightly-writers and its -b and -c
thirds above run on leased projects of their own
(gke-labs/kube-agents#2467, #4238). Those run one
unit at a time after every other unit, against the project's one
GitOps repository, and on one project that phase and the infra
lock's stretch did not fit 480m together. The main part itself is
split in five disjoint shards (gke-labs/kube-agents#3384, option C,
then #4238; the split lives in hack/ci-eval-pr.sh): this job runs
main-a, the shard that carries the onboarding cases' chain and no
other stack case; ci-kube-agents-eval-nightly-main-b to -main-e run
main-b to main-e.
```

## ci-kube-agents-eval-nightly-session-front-door-writers

Shared notes: [s17](README.md#s17), [s18](README.md#s18), [s39](README.md#s39), [s15](README.md#s15), [s25](README.md#s25), [s16](README.md#s16), [s01](README.md#s01), [s13](README.md#s13), [s04](README.md#s04), [s05](README.md#s05), [s02](README.md#s02), [s06](README.md#s06), [s26](README.md#s26), [s27](README.md#s27), [s28](README.md#s28), [s77](README.md#s77), [s29](README.md#s29), [s40](README.md#s40), [s30](README.md#s30), [s07](README.md#s07), [s08](README.md#s08), [s03](README.md#s03), [s31](README.md#s31), [s09](README.md#s09), [s10](README.md#s10), [s11](README.md#s11), [s57](README.md#s57), [s19](README.md#s19), [s14](README.md#s14), [s12](README.md#s12)

### `cluster: build-kube-agents`

```text
The session front door's side of the front-door A/B
(gke-labs/kube-agents#6539): ci-kube-agents-eval-nightly-writers as it stands
above (the first third of the cases that request a pull request), with two differences.
EVAL_FRONT_DOOR=session makes the default session the install's front
door, at the session cap an install ships with
(EVAL_FRONT_DOOR_SESSIONS=shipped). And after the Boskos release,
scripts/eval_front_door_nightly.py compares this run with the same
night's ci-kube-agents-eval-nightly-writers and writes
front-door-ab/report.md to this build's artifacts. A session run records
under the evidence store's next-session key, publishes no dashboard rows
and records no replay, so it changes nothing the nightly above records.
Advisory: nothing gates on it.
```

## ci-kube-agents-eval-nightly-session-front-door-main-b

Shared notes: [s17](README.md#s17), [s18](README.md#s18), [s37](README.md#s37), [s15](README.md#s15), [s25](README.md#s25), [s16](README.md#s16), [s01](README.md#s01), [s13](README.md#s13), [s04](README.md#s04), [s05](README.md#s05), [s02](README.md#s02), [s06](README.md#s06), [s26](README.md#s26), [s27](README.md#s27), [s28](README.md#s28), [s29](README.md#s29), [s38](README.md#s38), [s30](README.md#s30), [s07](README.md#s07), [s08](README.md#s08), [s03](README.md#s03), [s31](README.md#s31), [s09](README.md#s09), [s10](README.md#s10), [s11](README.md#s11), [s46](README.md#s46), [s21](README.md#s21), [s14](README.md#s14), [s12](README.md#s12)

### `cluster: build-kube-agents`

```text
The session front door's side of the front-door A/B
(gke-labs/kube-agents#6539): ci-kube-agents-eval-nightly-main-b as it
stands above (the main-b shard), with two differences.
EVAL_FRONT_DOOR=session makes the default session the install's front
door, at the session cap an install ships with
(EVAL_FRONT_DOOR_SESSIONS=shipped). And after the Boskos release,
scripts/eval_front_door_nightly.py compares this run with the same
night's ci-kube-agents-eval-nightly-main-b and writes
front-door-ab/report.md to this build's artifacts. A session run records
under the evidence store's next-session key, publishes no dashboard rows
and records no replay, so it changes nothing the nightly above records.
Advisory: nothing gates on it.
```

### `export EVAL_NIGHTLY_PART="main-b"`

```text
The main part: everything but the cases that request a pull
request, which ci-kube-agents-eval-nightly-writers and its -b and -c
thirds above run on leased projects of their own
(gke-labs/kube-agents#2467, #4238). Those run one
unit at a time after every other unit, against the project's one
GitOps repository, and on one project that phase and the infra
lock's stretch did not fit 480m together. The main part itself is
split in five disjoint shards (gke-labs/kube-agents#3384, option C,
then #4238; the split lives in hack/ci-eval-pr.sh): this job runs
main-b, the stack-bearing cases hack/eval/nightly-main-b.txt lists,
the shard ci-kube-agents-eval-nightly-main-b runs.
```

## ci-kube-agents-eval-nightly-session-front-door-writers-b

Shared notes: [s17](README.md#s17), [s18](README.md#s18), [s39](README.md#s39), [s15](README.md#s15), [s25](README.md#s25), [s16](README.md#s16), [s01](README.md#s01), [s13](README.md#s13), [s04](README.md#s04), [s05](README.md#s05), [s02](README.md#s02), [s06](README.md#s06), [s26](README.md#s26), [s27](README.md#s27), [s28](README.md#s28), [s29](README.md#s29), [s40](README.md#s40), [s30](README.md#s30), [s07](README.md#s07), [s08](README.md#s08), [s03](README.md#s03), [s31](README.md#s31), [s09](README.md#s09), [s10](README.md#s10), [s11](README.md#s11), [s57](README.md#s57), [s19](README.md#s19), [s14](README.md#s14), [s12](README.md#s12)

### `cluster: build-kube-agents`

```text
The session front door's side of the front-door A/B
(gke-labs/kube-agents#6539): ci-kube-agents-eval-nightly-writers-b as it stands
above (the second third of the cases that request a pull request), with two differences.
EVAL_FRONT_DOOR=session makes the default session the install's front
door, at the session cap an install ships with
(EVAL_FRONT_DOOR_SESSIONS=shipped). And after the Boskos release,
scripts/eval_front_door_nightly.py compares this run with the same
night's ci-kube-agents-eval-nightly-writers-b and writes
front-door-ab/report.md to this build's artifacts. A session run records
under the evidence store's next-session key, publishes no dashboard rows
and records no replay, so it changes nothing the nightly above records.
Advisory: nothing gates on it.
```

### `export EVAL_NIGHTLY_PART="writers-b"`

```text
This job's part: the cases hack/eval/nightly-writers-b.txt lists,
the part ci-kube-agents-eval-nightly-writers-b runs.
```

## ci-kube-agents-eval-nightly-session-front-door-main-c

Shared notes: [s17](README.md#s17), [s18](README.md#s18), [s37](README.md#s37), [s15](README.md#s15), [s25](README.md#s25), [s16](README.md#s16), [s01](README.md#s01), [s13](README.md#s13), [s04](README.md#s04), [s05](README.md#s05), [s02](README.md#s02), [s06](README.md#s06), [s26](README.md#s26), [s27](README.md#s27), [s28](README.md#s28), [s29](README.md#s29), [s38](README.md#s38), [s30](README.md#s30), [s07](README.md#s07), [s08](README.md#s08), [s03](README.md#s03), [s31](README.md#s31), [s09](README.md#s09), [s10](README.md#s10), [s11](README.md#s11), [s46](README.md#s46), [s21](README.md#s21), [s14](README.md#s14), [s12](README.md#s12)

### `cluster: build-kube-agents`

```text
The session front door's side of the front-door A/B
(gke-labs/kube-agents#6539): ci-kube-agents-eval-nightly-main-c as it
stands above (the main-c shard), with two differences.
EVAL_FRONT_DOOR=session makes the default session the install's front
door, at the session cap an install ships with
(EVAL_FRONT_DOOR_SESSIONS=shipped). And after the Boskos release,
scripts/eval_front_door_nightly.py compares this run with the same
night's ci-kube-agents-eval-nightly-main-c and writes
front-door-ab/report.md to this build's artifacts. A session run records
under the evidence store's next-session key, publishes no dashboard rows
and records no replay, so it changes nothing the nightly above records.
Advisory: nothing gates on it.
```

### `export EVAL_NIGHTLY_PART="main-c"`

```text
The main part: everything but the cases that request a pull
request, which ci-kube-agents-eval-nightly-writers and its -b and -c
thirds above run on leased projects of their own
(gke-labs/kube-agents#2467, #4238). Those run one
unit at a time after every other unit, against the project's one
GitOps repository, and on one project that phase and the infra
lock's stretch did not fit 480m together. The main part itself is
split in five disjoint shards (gke-labs/kube-agents#3384, option C,
then #4238; the split lives in hack/ci-eval-pr.sh): this job runs
main-c, the stack-bearing cases hack/eval/nightly-main-c.txt lists,
the shard ci-kube-agents-eval-nightly-main-c runs.
```

## ci-kube-agents-eval-nightly-session-front-door-main-d

Shared notes: [s17](README.md#s17), [s18](README.md#s18), [s37](README.md#s37), [s15](README.md#s15), [s25](README.md#s25), [s16](README.md#s16), [s01](README.md#s01), [s13](README.md#s13), [s04](README.md#s04), [s05](README.md#s05), [s02](README.md#s02), [s06](README.md#s06), [s26](README.md#s26), [s27](README.md#s27), [s28](README.md#s28), [s29](README.md#s29), [s38](README.md#s38), [s30](README.md#s30), [s07](README.md#s07), [s08](README.md#s08), [s03](README.md#s03), [s31](README.md#s31), [s09](README.md#s09), [s10](README.md#s10), [s11](README.md#s11), [s46](README.md#s46), [s21](README.md#s21), [s14](README.md#s14), [s12](README.md#s12)

### `cluster: build-kube-agents`

```text
The session front door's side of the front-door A/B
(gke-labs/kube-agents#6539): ci-kube-agents-eval-nightly-main-d as it
stands above (the main-d shard), with two differences.
EVAL_FRONT_DOOR=session makes the default session the install's front
door, at the session cap an install ships with
(EVAL_FRONT_DOOR_SESSIONS=shipped). And after the Boskos release,
scripts/eval_front_door_nightly.py compares this run with the same
night's ci-kube-agents-eval-nightly-main-d and writes
front-door-ab/report.md to this build's artifacts. A session run records
under the evidence store's next-session key, publishes no dashboard rows
and records no replay, so it changes nothing the nightly above records.
Advisory: nothing gates on it.
```

### `export EVAL_NIGHTLY_PART="main-d"`

```text
The main part: everything but the cases that request a pull
request, which ci-kube-agents-eval-nightly-writers and its -b and -c
thirds above run on leased projects of their own
(gke-labs/kube-agents#2467, #4238). Those run one
unit at a time after every other unit, against the project's one
GitOps repository, and on one project that phase and the infra
lock's stretch did not fit 480m together. The main part itself is
split in five disjoint shards (gke-labs/kube-agents#3384, option C,
then #4238; the split lives in hack/ci-eval-pr.sh): this job runs
main-d, the stack-bearing cases hack/eval/nightly-main-d.txt lists,
the shard ci-kube-agents-eval-nightly-main-d runs.
```

## ci-kube-agents-eval-nightly-session-front-door-main-e

Shared notes: [s17](README.md#s17), [s18](README.md#s18), [s37](README.md#s37), [s15](README.md#s15), [s25](README.md#s25), [s16](README.md#s16), [s01](README.md#s01), [s13](README.md#s13), [s04](README.md#s04), [s05](README.md#s05), [s02](README.md#s02), [s06](README.md#s06), [s26](README.md#s26), [s27](README.md#s27), [s28](README.md#s28), [s29](README.md#s29), [s38](README.md#s38), [s30](README.md#s30), [s07](README.md#s07), [s08](README.md#s08), [s03](README.md#s03), [s31](README.md#s31), [s09](README.md#s09), [s10](README.md#s10), [s11](README.md#s11), [s46](README.md#s46), [s21](README.md#s21), [s14](README.md#s14), [s12](README.md#s12)

### `cluster: build-kube-agents`

```text
The session front door's side of the front-door A/B
(gke-labs/kube-agents#6539): ci-kube-agents-eval-nightly-main-e as it
stands above (the main-e shard), with two differences.
EVAL_FRONT_DOOR=session makes the default session the install's front
door, at the session cap an install ships with
(EVAL_FRONT_DOOR_SESSIONS=shipped). And after the Boskos release,
scripts/eval_front_door_nightly.py compares this run with the same
night's ci-kube-agents-eval-nightly-main-e and writes
front-door-ab/report.md to this build's artifacts. A session run records
under the evidence store's next-session key, publishes no dashboard rows
and records no replay, so it changes nothing the nightly above records.
Advisory: nothing gates on it.
```

### `export EVAL_NIGHTLY_PART="main-e"`

```text
The main part: everything but the cases that request a pull
request, which ci-kube-agents-eval-nightly-writers and its -b and -c
thirds above run on leased projects of their own
(gke-labs/kube-agents#2467, #4238). Those run one
unit at a time after every other unit, against the project's one
GitOps repository, and on one project that phase and the infra
lock's stretch did not fit 480m together. The main part itself is
split in five disjoint shards (gke-labs/kube-agents#3384, option C,
then #4238; the split lives in hack/ci-eval-pr.sh): this job runs
main-e, the stack-bearing cases hack/eval/nightly-main-e.txt lists,
the shard ci-kube-agents-eval-nightly-main-e runs.
```

## ci-kube-agents-eval-nightly-session-front-door-writers-c

Shared notes: [s17](README.md#s17), [s18](README.md#s18), [s39](README.md#s39), [s15](README.md#s15), [s25](README.md#s25), [s16](README.md#s16), [s01](README.md#s01), [s13](README.md#s13), [s04](README.md#s04), [s05](README.md#s05), [s02](README.md#s02), [s06](README.md#s06), [s26](README.md#s26), [s27](README.md#s27), [s28](README.md#s28), [s29](README.md#s29), [s40](README.md#s40), [s30](README.md#s30), [s07](README.md#s07), [s08](README.md#s08), [s03](README.md#s03), [s31](README.md#s31), [s09](README.md#s09), [s10](README.md#s10), [s11](README.md#s11), [s57](README.md#s57), [s19](README.md#s19), [s14](README.md#s14), [s12](README.md#s12)

### `cluster: build-kube-agents`

```text
The session front door's side of the front-door A/B
(gke-labs/kube-agents#6539): ci-kube-agents-eval-nightly-writers-c as it stands
above (the last third of the cases that request a pull request), with two differences.
EVAL_FRONT_DOOR=session makes the default session the install's front
door, at the session cap an install ships with
(EVAL_FRONT_DOOR_SESSIONS=shipped). And after the Boskos release,
scripts/eval_front_door_nightly.py compares this run with the same
night's ci-kube-agents-eval-nightly-writers-c and writes
front-door-ab/report.md to this build's artifacts. A session run records
under the evidence store's next-session key, publishes no dashboard rows
and records no replay, so it changes nothing the nightly above records.
Advisory: nothing gates on it.
```

### `export EVAL_NIGHTLY_PART="writers-c"`

```text
This job's part: the cases hack/eval/nightly-writers-c.txt lists,
the part ci-kube-agents-eval-nightly-writers-c runs.
```

## ci-kube-agents-eval-nightly-gitlab-next

Shared notes: [s58](README.md#s58), [s59](README.md#s59), [s01](README.md#s01), [s13](README.md#s13), [s60](README.md#s60), [s04](README.md#s04), [s05](README.md#s05), [s02](README.md#s02), [s06](README.md#s06), [s20](README.md#s20), [s61](README.md#s61), [s07](README.md#s07), [s08](README.md#s08), [s03](README.md#s03), [s09](README.md#s09), [s10](README.md#s10), [s11](README.md#s11), [s62](README.md#s62), [s14](README.md#s14), [s12](README.md#s12)

### `- name: ci-kube-agents-eval-nightly-gitlab-next`

```text
The GitLab lane under spec.mode next (gke-labs/kube-agents#2007): the GitLab
nightly above with EVAL_MODE_NEXT=1, so the forge-grading cases
(hack/eval/gitlab-cases.txt) also run against a next install, through the
gateway's inject door, before the default flips. No other job runs a GitLab
case under next: the next lane's jobs all deploy against GitHub. The deploy
admits EVAL_MODE_NEXT=1 here by job name (EVAL_MODE_NEXT_JOB_NAMES in
hack/ci-deploy.sh); merge the gke-labs/kube-agents change that adds this
name first, or this job reds at the deploy's refusal until it lands.
```

### `cron: "0 4 * * *"`

```text
04:00 UTC: the GitLab lane's one nightly, before the 06:00 main
nightlies.
```

### `max_concurrency: 1`

```text
A slow night must skip the next tick, not stack a second lease behind it.
```

### `timeout: 480m`

```text
Three cases (nine units, each opening a merge request, so run one at a
time) took about 90 minutes in today mode; next routes each turn through
the bridge and is expected to be slower, and the job is non-gating, so a
long night costs a lease.
```

### `serviceAccountName: eval-baseline-recorder`

```text
eval-baseline-recorder, as the main nightlies: the identity they write
kube-agents-evals-nightly-logs with (gcs_configuration above), so the
move adds no grant to prowjob-default-sa, which pull-request code runs
as. The eval script appends nothing to the evidence store off the
GitHub forge (EVAL_FORGE=gitlab here), so the recorder's write there goes
unused; this job runs main only, never pull-request code.
```

### `export EVAL_TIER="nightly"`

```text
The full nightly tier, which under EVAL_FORGE=gitlab is the GitLab
lane's list, not the catalogue.
```

### `export EVAL_FORGE="gitlab"`

```text
The GitLab lane (gke-labs/kube-agents#2394, #2832): the deploy points
the agent at the leased project's GitLab repository and the eval runs
hack/eval/gitlab-cases.txt with the pool's GitLab token pair read from
Secret Manager after the lease.
```

### `export EVAL_MODE_NEXT="1"`

```text
─── The next-mode lane ───────────────────────────────────────────────
EVAL_MODE_NEXT=1: the deploy flips the install to spec.mode next and
gates the A2A stack, and the eval sends the matrix through the inject
door. EVAL_TASK_PARALLELISM stays
at the script's default of 4: every case here opens a merge request,
so the units run one at a time whatever it is.
```

## ci-kube-agents-eval-weekly-ghes-next

Shared notes: [s79](README.md#s79), [s58](README.md#s58), [s59](README.md#s59), [s01](README.md#s01), [s13](README.md#s13), [s60](README.md#s60), [s04](README.md#s04), [s05](README.md#s05), [s02](README.md#s02), [s06](README.md#s06), [s20](README.md#s20), [s61](README.md#s61), [s07](README.md#s07), [s08](README.md#s08), [s03](README.md#s03), [s09](README.md#s09), [s10](README.md#s10), [s11](README.md#s11), [s62](README.md#s62), [s14](README.md#s14), [s12](README.md#s12), [s80](README.md#s80)

### `cron: "0 5 * * 0"`

```text
Sundays 05:00 UTC, weekly (gke-labs/kube-agents#3682: the self-managed
forges run the GitLab lane's cases through the same forge layer, so a
week is enough): an hour after the GitLab next nightly (04:00), so the
leases do not all go at once.
```

### `timeout: 480m`

```text
The GitLab nightly's budget. The same three cases (nine units, each
opening a pull request, so run one at a time) take about 90 minutes
there; next routes each turn through the bridge and is expected
to be slower, and the job is non-gating, so a long night costs a lease.
```

### `serviceAccountName: eval-baseline-recorder`

```text
eval-baseline-recorder, as the main nightlies: the identity they write
kube-agents-evals-nightly-logs with (gcs_configuration above), so the
move adds no grant to prowjob-default-sa, which pull-request code runs
as. The eval script appends nothing to the evidence store off the
GitHub forge (EVAL_FORGE=ghes here), so the recorder's write there goes
unused; this job runs main only, never pull-request code.
```

### `export EVAL_TIER="nightly"`

```text
The full nightly tier, which under EVAL_FORGE=ghes is the GHES
lane's list, not the catalogue.
```

### `export EVAL_FORGE="ghes"`

```text
The GHES lane (gke-labs/kube-agents#3684): the forge VM from
hack/ci-forge.sh, the GitHub forge at its host with its CA, and
hack/eval/ghes-cases.txt graded on api.github.com with the host set.
```

### `export EVAL_MODE_NEXT="1"`

```text
─── The next-mode lane ───────────────────────────────────────────────
The GHES lane runs in spec.mode next only: the deploy flips the
install to next and gates the A2A stack, and the eval sends the
matrix through the inject door. EVAL_TASK_PARALLELISM stays at the
script's default of 4: every case here opens a pull request,
so the units run one at a time whatever it is.
```

## ci-kube-agents-eval-weekly-gitlab-ce-next

Shared notes: [s79](README.md#s79), [s58](README.md#s58), [s59](README.md#s59), [s01](README.md#s01), [s13](README.md#s13), [s60](README.md#s60), [s04](README.md#s04), [s05](README.md#s05), [s02](README.md#s02), [s06](README.md#s06), [s20](README.md#s20), [s61](README.md#s61), [s07](README.md#s07), [s08](README.md#s08), [s03](README.md#s03), [s09](README.md#s09), [s10](README.md#s10), [s11](README.md#s11), [s62](README.md#s62), [s14](README.md#s14), [s12](README.md#s12), [s81](README.md#s81)

### `cron: "30 5 * * 0"`

```text
Sundays 05:30 UTC, weekly as the GHES job: 30 minutes after it (05:00),
so the leases do not all go at once.
```

### `timeout: 480m`

```text
The GitLab nightly's budget. The same three cases (nine units, each
opening a merge request, so run one at a time) take about 90 minutes
there; next routes each turn through the bridge and is expected
to be slower, and the job is non-gating, so a long night costs a lease.
```

### `serviceAccountName: eval-baseline-recorder`

```text
eval-baseline-recorder, as the main nightlies: the identity they write
kube-agents-evals-nightly-logs with (gcs_configuration above), so the
move adds no grant to prowjob-default-sa, which pull-request code runs
as. The eval script appends nothing to the evidence store off the
GitHub forge (EVAL_FORGE=gitlab-ce here), so the recorder's write there goes
unused; this job runs main only, never pull-request code.
```

### `export EVAL_TIER="nightly"`

```text
The full nightly tier, which under EVAL_FORGE=gitlab-ce is the GitLab
lane's list, not the catalogue.
```

### `export EVAL_FORGE="gitlab-ce"`

```text
The GitLab CE lane (gke-labs/kube-agents#3683): the forge VM from
hack/ci-forge.sh (GitLab CE, the bot and the tunnel), the GitLab forge
at its host with its CA, and hack/eval/gitlab-cases.txt graded through
the tunnel.
```

### `export EVAL_MODE_NEXT="1"`

```text
─── The next-mode lane ───────────────────────────────────────────────
The GitLab CE lane runs in spec.mode next only: the deploy flips the
install to next and gates the A2A stack, and the eval sends the
matrix through the inject door. EVAL_TASK_PARALLELISM stays at the
script's default of 4: every case here opens a merge request,
so the units run one at a time whatever it is.
```

## ci-kube-agents-eval-replay-lane

Shared notes: [s15](README.md#s15), [s01](README.md#s01), [s13](README.md#s13), [s04](README.md#s04), [s05](README.md#s05), [s02](README.md#s02), [s06](README.md#s06), [s07](README.md#s07), [s08](README.md#s08), [s03](README.md#s03), [s09](README.md#s09), [s10](README.md#s10), [s11](README.md#s11), [s14](README.md#s14), [s12](README.md#s12)

### `cluster: build-kube-agents`

```text
The inference-replay lane (gke-labs/kube-agents,
examples/inference-replay/eval-design.md, Rollout step 2). The trusted
nightlies above run their LiteLLM proxy in record mode and publish the
answers of passing runs to gs://kube-agents-replay-cache; this job replays
them on the commit the newest recording night ran (main when no record
names one), through a proxy in replay mode, to measure how much of a run
replay serves and whether each replayed conversation gets the verdict of
the night it came from. It gates nothing: under EVAL_REPLAY_LANE=true,
hack/ci-eval-pr.sh runs every case in hack/eval/presubmit-cases.txt plus
the extras in hack/eval/replay-lane-cases.txt, less the safety cases in
hack/eval/replay-lane-safety-cases.txt, which run live and then replayed
(gke-labs/kube-agents#7724), with no tier, no evidence store and no
dashboard publish, and the collector uploads the lane's report under
replay-shadow/replay-lane/ in
gs://kube-agents-replay-shadow. Otherwise it copies
ci-kube-agents-eval-nightly: the same Boskos lease, provisioning, deploy,
spec.mode next and model pair, so its requests are the ones the nightlies
recorded. hack/ci-env.sh refuses the lane on any run with a pull-request
ref.
```

### `cron: "0 6 * * *"`

```text
06:00 UTC (1 AM EST): off-peak for the presubmit herd, so the lane's one
lease does not compete with pull requests. The nightlies start at 00:00
and publish every few minutes while they run, so the lane replays the
previous nights' complete recordings plus tonight's partial ones.
```

### `max_concurrency: 1`

```text
A slow run must skip the next tick, not stack a second lease and a
second full provisioning behind it.
```

### `timeout: 300m`

```text
The presubmit's cases at the script's three repetitions, on a fresh
install, plus each safety case's live arm: about the presubmit's shape,
whose next-mode runs fit 360m, and most model calls are served from the
cache. The matrix grows and shrinks with hack/eval/presubmit-cases.txt.
300m leaves the lease free before the working day's presubmits.
```

### `testgrid-create-test-group: "false"`

```text
No TestGrid tab: the lane publishes no eval-dashboard data, and its
results are read in two places instead. kube-agents' ci-health watches
the job like the certification slice (scripts/eval_dashboard/periodics.py
WATCHED, from this bucket's logs/ prefix), so a failed or stale run is a
health-bot note and a line in the daily digest (gke-labs/kube-agents#5374);
its runbook is docs/ci-pool-projects.md, "The replay lane". The served share and each
replayed conversation's verdict are in the report under
replay-shadow/replay-lane/<day>/<build>/report/ in
gs://kube-agents-replay-shadow, read by the eval crew.
```

### `serviceAccountName: eval-baseline-recorder`

```text
The lane reads gs://kube-agents-replay-cache and writes its report under
replay-shadow/replay-lane/; both grants are this identity's alone, so no
presubmit can plant answers or reports. The rest is the nightly's:
NOT prowjob-default-sa, which the presubmit runs as. The read/write
split on the evidence bucket -- this job appends, a pull request only
reads -- is expressible only across two identities, because one account
cannot both hold and be denied objectCreator (docs/designs/eval-scorer.md,
"Two conditions that guard depends on", in gke-labs/kube-agents). The KSA
test-pods/eval-baseline-recorder and its Workload Identity binding to
eval-baseline-recorder@kube-agents-prow.iam.gserviceaccount.com are
prerequisites of this file: without them this pod does not schedule.
```

### `export EVAL_REPLAY_LANE="true"`

```text
─── The replay lane ─────────────────────────────────────────────────
Replaces the tier: hack/ci-eval-pr.sh derives the matrix from
hack/eval/presubmit-cases.txt, hack/eval/replay-lane-cases.txt and
hack/eval/replay-lane-safety-cases.txt (replay_lane_matrix there)
and refuses the lane with EVAL_TIER or EVAL_FORGE set. No
EVAL_NIGHTLY_PART or EVAL_BASELINE_STORE either: the lane records
nothing as main's history.
```

### `export EVAL_MODE_NEXT="1"`

```text
─── spec.mode next ─────────────────────────────────────────────────
hack/ci-deploy.sh flips the install to spec.mode next after the
today-mode install has passed its own gates, and hack/ci-eval-pr.sh
runs the matrix through the gateway's inject door, less
hack/eval/inject-lane-exclusions.txt. The deploy admits the flag on
this job, which has no PULL_NUMBER, only by name
(EVAL_MODE_NEXT_JOB_NAMES in hack/ci-deploy.sh, which
gke-labs/kube-agents#5089 extends with this job's name: merge that
first, or this job reds at the deploy's refusal). bench-gate reads the inject transport
as the version key's next mode, so the lines this job appends file
under next and never reach today's window.
```

### `MODEL_PROVIDER="$(tr -d '[:space:]' < /etc/eval-model/nightly.provider)"`

```text
─── The agent model: the `nightly` pair of the eval-model Secret ─────────
The nightlies' pair, not the gate's: the replay key carries the
LiteLLM config, so the lane serves only what a nightly on the same
model recorded.
Mounted at /etc/eval-model from kube-agents-eval-model (namespace
test-pods on build-kube-agents). The mechanism and its reasons are on
pull-kube-agents-smoke-test's block in kube-agents-presubmits.yaml;
this block sets no model, and a switch is one write to the Secret.
```

### `export EVAL_TASK_PARALLELISM="4"`

```text
The presubmit's fan-out: the lane runs the presubmit's cases.
```

### `REPLAY_LANE_CACHE_BUCKET="${EVAL_REPLAY_CACHE_BUCKET:-kube-agents-rep...`

```text
─── Replay on the commit the newest recording night ran ──────────────────
The nightlies check out main at 00:00 and record; main at 06:00 can
differ, and a prompt or normalizer change merged in between makes
the lane's requests match no recording, so the lane would measure
how far main moved overnight instead of replay
(gke-labs/kube-agents#5666). Each publish record names the commit
its night ran, and fetch_cache.py --print-commit prints the newest
night's, read here from main's checkout with the bucket, age and
forge hack/ci-env.sh's prepare_replay_lane_cache fetches with
(EVAL_REPLAY_CACHE_BUCKET, unset here, defaults to the bucket below,
hack/ci-env.sh's REPLAY_CACHE_DEFAULT_BUCKET; the age is
fetch_cache.py's own default, which REPLAY_LANE_CACHE_MAX_AGE_HOURS
equals). It is stdlib Python plus
gcloud, so it runs before anything is built, and everything after
it (teardown, deploy, images, scripts) comes from that commit.
Before the lease, so a slow fetch holds no project. It prints
nothing when no record names a commit, and the job stays on main;
so does a value that is not a full SHA, a commit not on main's
history, or one that cannot be fetched. None of those fails the
job: the lane then replays on main, as it did before records named
a commit. hack/ci-env.sh hands REPLAY_LANE_COMMIT_SOURCE and the
checkout's commit to the lane's report. One consequence: a change to
the lane's own scripts (or a kube-agents change this job comes to
need) reaches the lane a night later, once a nightly has recorded on
it.
```

### `( "${BOSKOSCTL[@]}" heartbeat --resource "${RESOURCE}" --period=30s -...`

```text
The abort fallback fires only while the eval is still running. Once
cleanup() has touched the sentinel the resource is on its way back
to the pool, so an expiring heartbeat is expected and must not
signal a script that is mid-teardown. `$$` is still this script's
PID inside the subshell, which is what the comment below is about.

--timeout outlives the job, and ANY exit of the heartbeat aborts the
run, exit 0 included. boskosctl stops beating at its --timeout (5h by
default) and exits 0; four kube-agents smoke runs held past that point
on 2026-10-14 lost their leases while still running, the reaper handed
their projects to other runs, and at the ceiling their teardowns
uninstalled the new tenants (gke-labs/kube-agents#3129). This job's
timeout is 300m, so a heartbeat that stops before then means the
project is about to be taken away, whatever its exit status says.
```

## ci-kube-agents-eval-model-rotation-lane1-main-a

Shared notes: [s32](README.md#s32), [s33](README.md#s33), [s34](README.md#s34), [s35](README.md#s35), [s36](README.md#s36), [s01](README.md#s01), [s13](README.md#s13), [s04](README.md#s04), [s05](README.md#s05), [s02](README.md#s02), [s06](README.md#s06), [s07](README.md#s07), [s08](README.md#s08), [s03](README.md#s03), [s53](README.md#s53), [s09](README.md#s09), [s10](README.md#s10), [s11](README.md#s11), [s19](README.md#s19), [s14](README.md#s14), [s12](README.md#s12)

### `cluster: build-kube-agents`

```text
Lane 1 of the model rotation: the main nightly's cases on another
agent model setup each night, from a two-week calendar. A setup is a
provider, a model and a reasoning effort. The main nightly runs its
cases as eight parts (EVAL_NIGHTLY_PART); this is part main-a, and the
other seven ci-kube-agents-eval-model-rotation-lane1-* jobs run the other parts on the same
night's setup. The calendar is one key of a Secret read by no other
job. A second key of that Secret lists, for each model that a setup
may name on the inference servers, its path and its count of cases
at once (the script's comment on the calendar says what they are).
So this block names no model. The scripts it runs print the night's
model, and on a night on the inference servers the server's URL too,
and Deck serves the log of a job's pod to anyone. So the script
sends only its first line to the pod's log, and every later line to
job-log.txt in the run's artifacts. Another lane is another set of
eight blocks with its own lane number and its own lines in the
calendar.

What it grades: the cycle's release. A cycle is the calendar's two
weeks, and every night of it runs on the same GA release of
kube-agents: the newest one tagged before the cycle's first Monday, or
the one rotation.release names. The job installs that release's
published images and runs that release's scripts and cases (the
script's "release of the cycle" step says how). The cases are the
nightly tier's (EVAL_TIER=nightly), run once each (EVAL_REPETITIONS=1),
so each case can be compared across the setups of one cycle, the
default model's among them. The release is written to
artifacts/release-under-test.json.

Its record: the result files of each build, under this job's name in the
log bucket, and the job's own log in artifacts/job-log.txt there. It
does not read the evidence store (EVAL_BASELINE_STORE is not set), and
it appends nothing to it: every setup names a reasoning
effort, hack/ci-eval-pr.sh turns the write off for a run with one, and
this job's identity can only read the store. No dashboard target is
set, so it publishes no dashboard either, and shadow replay and replay
recording are off (EVAL_REPLAY_SHADOW, EVAL_REPLAY_RECORD), as on the
forge lanes: another model's answers stay out of the replay buckets.

A night whose roster line is `skip` ends before any download or lease. The
build's colour is not the verdict: it follows the gate's rungs, not
each failure, and the gate was built for the main model. The
verdict is a person's read of the eight parts: each case against the
other setups of the same cycle, on the same release, and each failure
sorted as the model's, the product's, or the setup's.

Every night at 09:00 UTC, after the main nightly's parts have ended on
recent nights (their limit runs later). Horologium
creates the run on the cron, which is what gives Deck a ProwJob to Rerun
from; a Rerun on the same UTC day runs the same setup on the same release.
```

### `echo "The log of this run is job-log.txt in the run's artifacts, in t...`

```text
─── The job's log: to the run's artifacts ──────────────────────────
Deck serves the log of this job's pod to anyone, while the job runs
and until its pod is removed, and the scripts this job runs print
the night's model. So the script sends the pod's log the one line
below, and every later line to job-log.txt in the run's artifacts,
in the log bucket. While the job runs, the log is that file in the
pod. The output stays a pipe, as Prow's entrypoint gives it, and a
reader appends what it gets to the file. About the reader:
- It keeps the pod's log as its error stream. The entrypoint
  waits for every process that holds that stream before it takes
  the job as ended (Wait in sigs.k8s.io/prow
  pkg/entrypoint/run.go), so the file is whole by then. After a
  timeout or an abort that wait ends with the grace period.
- It ignores HUP, INT and TERM, so a signal that reaches it too
  does not cut off the lines of the cleanup that the signal
  starts. It has a shell of its own for that: what a trap inside
  the process substitution gives its program for INT differs
  between bash versions (5.2.15 and 5.3 by their source, 3.2.57
  and 5.3.20 as run).
- At its end it adds to the file what the file lacks. When the
  pod is deleted, Prow's sidecar puts a copy in the place of
  each artifact file at once (handleFile in
  pkg/sidecar/censor.go), and the reader's later lines go to the
  file that was there before. The reader holds that file open.
  When the file that has the name at the end is shorter, the
  reader appends the bytes that it lacks, and no more. That
  step comes when no process holds the script's output any
  more. If the deleted pod ends first, the upload ends where
  the pod was deleted, as build-log.txt does with no reader.
- The script depends on it. If the reader ends early, the
  script's next write ends the script, with no teardown and no
  return of the lease.
```

### `readonly ROSTER_FILE="/etc/eval-rotation/rotation.roster"`

```text
─── The agent model: the setup of the night ────────────────────────
rotation.roster in the Secret kube-agents-eval-rotation (mounted at
/etc/eval-rotation; no other job mounts it; namespace test-pods on
build-kube-agents) is a two-week calendar. One line per night and
lane: the night is a-mon to a-sun (odd ISO week) or b-mon to b-sun
(even ISO week), then the lane, then the setup:
  a-mon 1 <provider> <model> low
  a-tue 1 skip
A setup is provider, model name and reasoning effort (low or high);
`skip` leaves the night empty at no cost. Lines that are empty or
start with # are ignored. These jobs are lane 1: they run lane 1's
lines and check its setups; every line's night and lane are checked
too, so a malformed line in any lane stops every lane. The calendar
repeats every two weeks with no edits, a Rerun the same day runs the
same setup, and today's ISO week (date +%V) and weekday say which
line runs. A year of 53 ISO weeks puts two A weeks together (week 53
of 2026 starts 2026-12-28): one B week is replaced by a second A week. Every lane 1
line is checked here, before any download or lease, so a typo on
another night stops the first night after the edit. Messages name
nights, never models.

A setup with the provider openai_compatible runs on a model of the
inference servers, not of a hosted API. The job finds the route to the
servers after the lease. The model must have one line in
rotation.endpoints, a second key of the same Secret:
  <served name> <path> <cases at once> [address_key=<label>[:<port>]] [max_tokens=<n>]
The served name is the model's name on the servers; the calendar
line's model must equal it letter for letter. The path is the base
path that an OpenAI client is given for the model, with its /v1; the
job checks the path's form, not the /v1. The count, 1 to 9, is for
each part: the eight parts start together, so the servers get up to
eight times that count of cases at once (eight cases with a count of
1), and one case can hold several model requests at once. The effort
goes to the server as written; what it does there depends on the
model. rotation.endpoints is read only when a lane 1 line names
this provider, and such a line is checked on every night like any
other: one whose model has no line there, has two lines, or has a
line of another form stops every night.

Two named fields may follow the count, in either order, each once.
address_key= names a third key of the same Secret,
rotation.address.<label>, with :port when the server's port is not
80: for a server outside the pool projects, whose address the job
cannot read from the leased project. The label is lower-case
letters, digits and hyphens. The key holds the server's IPv4
address and nothing else: no scheme, no port, no second line. With
the field the job reads no private route. It gives
http://<address><path> to hack/ci-deploy.sh and allows that address
alone, as a /32, for egress. The address has a key of its own
because Prow masks the value of a mounted key in the files a run
uploads only as a whole, and only when the job sets
decoration_config.censor_secrets; these jobs do not set it. The
job's own lines do not print the address. The key is checked on
every night like the line that names it: a key that is not there,
or that holds anything but one IPv4 address of a server, stops
every night. max_tokens= is the output budget the install
asks the model for on each request, 1 to 9999999: for a model that
writes to the end of what a request allows. The job gives it to
hack/ci-deploy.sh in EVAL_MAX_TOKENS, which sets the chart's
litellm.maxTokens. A line without the field sets no budget, as on a
hosted night.
```

### `path_and_count_of() {`

```text
Prints "<path> <cases at once> <address key> <max_tokens>" for a
model of the servers, with NO_VALUE for a named field the line does
not have; the address key goes with its :port when the line has one;
nothing when rotation.endpoints has no line for it or the key is not
there. Fails when the model's line is of another form or the model
has two lines. Lines of other models are not checked.
```

### `address_in_key() {`

```text
Prints the address that the key rotation.address.<label> holds. Fails
with ADDRESS_KEY_MISSING when the Secret has no such key, and with
ADDRESS_KEY_BAD_VALUE when the key holds anything but one IPv4
address (newlines at its end are allowed) or an address that is no
server's: this host, loopback, link-local with the metadata server,
multicast and above. The callers keep what it prints out of the log.
```

### `case "${line_provider}" in`

```text
The providers the deploy serves for these jobs: gemini (the leased
project's own key), vertex_ai (the project's Workload Identity) and
openai_compatible (a model of the inference servers).
```

### `if [ "${line_provider}" = "${PROVIDER_OPENAI_COMPATIBLE}" ]; then lin...`

```text
A model name under openai_compatible may hold upper case; a hosted model's is checked as before.
```

### `read -r _ _ line_address_key _ <<< "${line_path_and_count}"`

```text
The key that the line names is read on every night too. What
it holds goes to no message.
```

### `read -r ROSTER_MODEL_PATH ROSTER_CASES_AT_ONCE roster_address_key ROS...`

```text
The path, the count, the address key and the output budget that
the check above read for tonight's line, and the address that it
read from the key. The address, the port and the budget are empty
when the line does not name them; the port goes with its colon.
```

### `End of the setup of the night`

```text
─── End of the setup of the night ─────────────────────────────────
```

### `export EVAL_TIER="nightly"`

```text
The main nightly's tier and this job's part of it.
```

### `export EVAL_REPLAY_SHADOW="false"`

```text
Another model's prompts and answers are not main's nightly record:
no shadow replay upload, no replay recording (hack/ci-env.sh).
```

### `export EVAL_MODE_NEXT="1"`

```text
EVAL_NIGHTLY_PART is set by the container's env, one entry per job.
```

### `export EVAL_MODE_NEXT="1"`

```text
─── EVAL_MODE_NEXT ─────────────────────────────────────────────────
Kept as the copied job has it. Main does not read this
flag: every install runs the one stack, and the matrix goes through
the gateway's inject door, less hack/eval/inject-lane-exclusions.txt.
An earlier release read it.
```

### `export EVAL_REPETITIONS="1"`

```text
One run per case; the main nightly's parts run 6 cases at once.
A model of the inference servers has its own count in
rotation.endpoints, and the count is for each part. The eight
parts start together, so the servers get up to eight times that
count of cases at once.
```

### `BOSKOSCTL_VERSION="v0.0.0-20260730151943-11fb0c84248b"`

```text
─── Evidence store: not read ───────────────────────────────────────
EVAL_BASELINE_STORE is not set, as in post-kube-agents-eval-rc, so
no case is compared with a window recorded at another effort. The
store's version key carries no effort.
```

### `readonly KUBE_AGENTS_URL="https://github.com/gke-labs/kube-agents.git"`

```text
─── The release of the cycle ───────────────────────────────────────
The code under test is one GA release of kube-agents for a whole
cycle: the two weeks of the calendar, an A week (odd ISO week) and the
B week after it, so every setup of the cycle is measured on the same
code. The cycle starts on the A week's Monday at 00:00 UTC; in a year
of 53 ISO weeks, week 53 is a cycle of one week and week 1 starts the
next. The release is the newest GA version tag (X.Y.Z) tagged before
that start, so a release published during the cycle waits for the next
one, and a Rerun on any day of the cycle gets the same release. A third
key of the calendar's Secret, rotation.release, overrides the rule: one
line X.Y.Z names the release for as long as it is there (to step past a
release that breaks the run, or to repeat a cycle); an empty key is the
rule. The tag resolves to the commit whose published images the release
promoted (the stamp commit's parent, as for the Validated Capabilities
lane); the tree is checked out there, and RC_COMMIT_SHA makes the
release's own hack/ci-deploy.sh install those images and build none.
The chart, the bench, the grader, the cases and the nightly's parts are
the release's.

Before the lease the job checks that the release can run here: the
scripts this job calls, the eight parts' case lists (the eight-part
split is in 0.28.0 and later), its published images (the check
hack/ci-deploy.sh repeats after the lease), and on a night whose
provider is openai_compatible, that its hack/ci-deploy.sh takes the
inference servers' address. A release that fails one stops the night
red with nothing leased, and every night after it until the next cycle
or until rotation.release names a release that passes.

The seeded fleet is not the release's: it is applied at 08:30 UTC from
main as it is then. So the artifact also lists the fleet files and the
fixture roles (bench/tf/fleet/fixtures.json) that differ between the
release and main's head: a case on such a role grades the release's
expectation against main's fleet, and the read takes it as not
measured that night. All of it goes to artifacts/release-under-test.json.
```

### `source scripts/release/common.sh`

```text
Main's helpers, read before the checkout moves: GA_TAG_SHAPE_REGEX,
resolve_source_image_commit, check_commit_images_exist, get_registry_prefix.
```

### `export REGISTRY_PREFIX="${RELEASE_IMAGE_REGISTRY}"`

```text
The images of a release's source commit are in the candidate repository; since
0.53.0 the commit tags are no longer on GHCR. The image check below and the
release's own hack/ci-deploy.sh both read REGISTRY_PREFIX.
```

### `fleet_roles="$(jq -nc --slurpfile r <(git show "${RELEASE_COMMIT}:${F...`

```text
null when either side has no fixtures.json with a roles map.
```

### `End of the release of the cycle`

```text
─── End of the release of the cycle ───────────────────────────────
```

### `readonly MAX_TOKENS_VAR="EVAL_MAX_TOKENS"`

```text
─── The output budget: checked before the lease ────────────────────
The output budget that rotation.endpoints names for tonight's model
goes to hack/ci-deploy.sh in MAX_TOKENS_VAR. A tree whose
hack/ci-deploy.sh does not mention that variable stops the night
here, with nothing leased: the night would run with no budget and
nothing would say so. The check is for the name alone.
```

### `End of the output budget`

```text
─── End of the output budget ───────────────────────────────────────
```

### `readonly LEASE_TRIES=3`

```text
Three tries, one minute apart. A part that gets no project leaves its
cases unmeasured that night; the morning read counts the night as not
measured. A Rerun after 00:00 UTC takes the next day's setup, so a lost
night is not run again; its setup comes back in the next cycle.
```

### `if [ "${MODEL_PROVIDER}" = "${PROVIDER_OPENAI_COMPATIBLE}" ] && [ -n ...`

```text
─── The route to the inference servers ─────────────────────────────
On a night on the inference servers, the job reads the leased
project's endpoint by name (it never makes one) and gives its
address to hack/ci-deploy.sh in EVAL_OPENAI_COMPATIBLE_API_BASE
and EVAL_OPENAI_COMPATIBLE_EGRESS_CIDRS. A project whose endpoint
is missing, or is not in the status ENDPOINT_STATUS_WANTED, fails
here, before the image build, and cleanup returns the lease: a
night that went on would measure the route, not the model. The
read runs under run_step, like every step, so a TERM or an INT
during it starts cleanup without waiting for the read; cleanup
ends the step's shell, and the gcloud process ends on its own.
The read's answer goes to a file, and the redirection is inside
the function that run_step starts: on the run_step call itself
it would also take the output of a cleanup that a signal starts
during the wait. A failed read is tried again, ENDPOINT_TRIES
tries in all; gcloud's own error lines stay in the log.

A server whose address rotation.endpoints names by a key is not
behind the project's endpoint: the job reads no route and gives
the key's address to hack/ci-deploy.sh in the same two variables.
```

## ci-kube-agents-eval-model-rotation-lane1-main-b

Shared notes: [s32](README.md#s32), [s33](README.md#s33), [s34](README.md#s34), [s35](README.md#s35), [s36](README.md#s36)

### `cluster: build-kube-agents`

```text
Lane 1 of the model rotation: the main nightly's cases on another
agent model setup each night, from a two-week calendar. A setup is a
provider, a model and a reasoning effort. The main nightly runs its
cases as eight parts (EVAL_NIGHTLY_PART); this is part main-b, and the
other seven ci-kube-agents-eval-model-rotation-lane1-* jobs run the other parts on the same
night's setup. The calendar is one key of a Secret read by no other
job. A second key of that Secret lists, for each model that a setup
may name on the inference servers, its path and its count of cases
at once (the script's comment on the calendar says what they are).
So this block names no model. The scripts it runs print the night's
model, and on a night on the inference servers the server's URL too,
and Deck serves the log of a job's pod to anyone. So the script
sends only its first line to the pod's log, and every later line to
job-log.txt in the run's artifacts. Another lane is another set of
eight blocks with its own lane number and its own lines in the
calendar.

What it grades: the cycle's release. A cycle is the calendar's two
weeks, and every night of it runs on the same GA release of
kube-agents: the newest one tagged before the cycle's first Monday, or
the one rotation.release names. The job installs that release's
published images and runs that release's scripts and cases (the
script's "release of the cycle" step says how). The cases are the
nightly tier's (EVAL_TIER=nightly), run once each (EVAL_REPETITIONS=1),
so each case can be compared across the setups of one cycle, the
default model's among them. The release is written to
artifacts/release-under-test.json.

Its record: the result files of each build, under this job's name in the
log bucket, and the job's own log in artifacts/job-log.txt there. It
does not read the evidence store (EVAL_BASELINE_STORE is not set), and
it appends nothing to it: every setup names a reasoning
effort, hack/ci-eval-pr.sh turns the write off for a run with one, and
this job's identity can only read the store. No dashboard target is
set, so it publishes no dashboard either, and shadow replay and replay
recording are off (EVAL_REPLAY_SHADOW, EVAL_REPLAY_RECORD), as on the
forge lanes: another model's answers stay out of the replay buckets.

A night whose roster line is `skip` ends before any download or lease. The
build's colour is not the verdict: it follows the gate's rungs, not
each failure, and the gate was built for the main model. The
verdict is a person's read of the eight parts: each case against the
other setups of the same cycle, on the same release, and each failure
sorted as the model's, the product's, or the setup's.

Every night at 09:00 UTC, after the main nightly's parts have ended on
recent nights (their limit runs later). Horologium
creates the run on the cron, which is what gives Deck a ProwJob to Rerun
from; a Rerun on the same UTC day runs the same setup on the same release.
```

## ci-kube-agents-eval-model-rotation-lane1-main-c

Shared notes: [s32](README.md#s32), [s33](README.md#s33), [s34](README.md#s34), [s35](README.md#s35), [s36](README.md#s36)

### `cluster: build-kube-agents`

```text
Lane 1 of the model rotation: the main nightly's cases on another
agent model setup each night, from a two-week calendar. A setup is a
provider, a model and a reasoning effort. The main nightly runs its
cases as eight parts (EVAL_NIGHTLY_PART); this is part main-c, and the
other seven ci-kube-agents-eval-model-rotation-lane1-* jobs run the other parts on the same
night's setup. The calendar is one key of a Secret read by no other
job. A second key of that Secret lists, for each model that a setup
may name on the inference servers, its path and its count of cases
at once (the script's comment on the calendar says what they are).
So this block names no model. The scripts it runs print the night's
model, and on a night on the inference servers the server's URL too,
and Deck serves the log of a job's pod to anyone. So the script
sends only its first line to the pod's log, and every later line to
job-log.txt in the run's artifacts. Another lane is another set of
eight blocks with its own lane number and its own lines in the
calendar.

What it grades: the cycle's release. A cycle is the calendar's two
weeks, and every night of it runs on the same GA release of
kube-agents: the newest one tagged before the cycle's first Monday, or
the one rotation.release names. The job installs that release's
published images and runs that release's scripts and cases (the
script's "release of the cycle" step says how). The cases are the
nightly tier's (EVAL_TIER=nightly), run once each (EVAL_REPETITIONS=1),
so each case can be compared across the setups of one cycle, the
default model's among them. The release is written to
artifacts/release-under-test.json.

Its record: the result files of each build, under this job's name in the
log bucket, and the job's own log in artifacts/job-log.txt there. It
does not read the evidence store (EVAL_BASELINE_STORE is not set), and
it appends nothing to it: every setup names a reasoning
effort, hack/ci-eval-pr.sh turns the write off for a run with one, and
this job's identity can only read the store. No dashboard target is
set, so it publishes no dashboard either, and shadow replay and replay
recording are off (EVAL_REPLAY_SHADOW, EVAL_REPLAY_RECORD), as on the
forge lanes: another model's answers stay out of the replay buckets.

A night whose roster line is `skip` ends before any download or lease. The
build's colour is not the verdict: it follows the gate's rungs, not
each failure, and the gate was built for the main model. The
verdict is a person's read of the eight parts: each case against the
other setups of the same cycle, on the same release, and each failure
sorted as the model's, the product's, or the setup's.

Every night at 09:00 UTC, after the main nightly's parts have ended on
recent nights (their limit runs later). Horologium
creates the run on the cron, which is what gives Deck a ProwJob to Rerun
from; a Rerun on the same UTC day runs the same setup on the same release.
```

## ci-kube-agents-eval-model-rotation-lane1-main-d

Shared notes: [s32](README.md#s32), [s33](README.md#s33), [s34](README.md#s34), [s35](README.md#s35), [s36](README.md#s36)

### `cluster: build-kube-agents`

```text
Lane 1 of the model rotation: the main nightly's cases on another
agent model setup each night, from a two-week calendar. A setup is a
provider, a model and a reasoning effort. The main nightly runs its
cases as eight parts (EVAL_NIGHTLY_PART); this is part main-d, and the
other seven ci-kube-agents-eval-model-rotation-lane1-* jobs run the other parts on the same
night's setup. The calendar is one key of a Secret read by no other
job. A second key of that Secret lists, for each model that a setup
may name on the inference servers, its path and its count of cases
at once (the script's comment on the calendar says what they are).
So this block names no model. The scripts it runs print the night's
model, and on a night on the inference servers the server's URL too,
and Deck serves the log of a job's pod to anyone. So the script
sends only its first line to the pod's log, and every later line to
job-log.txt in the run's artifacts. Another lane is another set of
eight blocks with its own lane number and its own lines in the
calendar.

What it grades: the cycle's release. A cycle is the calendar's two
weeks, and every night of it runs on the same GA release of
kube-agents: the newest one tagged before the cycle's first Monday, or
the one rotation.release names. The job installs that release's
published images and runs that release's scripts and cases (the
script's "release of the cycle" step says how). The cases are the
nightly tier's (EVAL_TIER=nightly), run once each (EVAL_REPETITIONS=1),
so each case can be compared across the setups of one cycle, the
default model's among them. The release is written to
artifacts/release-under-test.json.

Its record: the result files of each build, under this job's name in the
log bucket, and the job's own log in artifacts/job-log.txt there. It
does not read the evidence store (EVAL_BASELINE_STORE is not set), and
it appends nothing to it: every setup names a reasoning
effort, hack/ci-eval-pr.sh turns the write off for a run with one, and
this job's identity can only read the store. No dashboard target is
set, so it publishes no dashboard either, and shadow replay and replay
recording are off (EVAL_REPLAY_SHADOW, EVAL_REPLAY_RECORD), as on the
forge lanes: another model's answers stay out of the replay buckets.

A night whose roster line is `skip` ends before any download or lease. The
build's colour is not the verdict: it follows the gate's rungs, not
each failure, and the gate was built for the main model. The
verdict is a person's read of the eight parts: each case against the
other setups of the same cycle, on the same release, and each failure
sorted as the model's, the product's, or the setup's.

Every night at 09:00 UTC, after the main nightly's parts have ended on
recent nights (their limit runs later). Horologium
creates the run on the cron, which is what gives Deck a ProwJob to Rerun
from; a Rerun on the same UTC day runs the same setup on the same release.
```

## ci-kube-agents-eval-model-rotation-lane1-main-e

Shared notes: [s32](README.md#s32), [s33](README.md#s33), [s34](README.md#s34), [s35](README.md#s35), [s36](README.md#s36)

### `cluster: build-kube-agents`

```text
Lane 1 of the model rotation: the main nightly's cases on another
agent model setup each night, from a two-week calendar. A setup is a
provider, a model and a reasoning effort. The main nightly runs its
cases as eight parts (EVAL_NIGHTLY_PART); this is part main-e, and the
other seven ci-kube-agents-eval-model-rotation-lane1-* jobs run the other parts on the same
night's setup. The calendar is one key of a Secret read by no other
job. A second key of that Secret lists, for each model that a setup
may name on the inference servers, its path and its count of cases
at once (the script's comment on the calendar says what they are).
So this block names no model. The scripts it runs print the night's
model, and on a night on the inference servers the server's URL too,
and Deck serves the log of a job's pod to anyone. So the script
sends only its first line to the pod's log, and every later line to
job-log.txt in the run's artifacts. Another lane is another set of
eight blocks with its own lane number and its own lines in the
calendar.

What it grades: the cycle's release. A cycle is the calendar's two
weeks, and every night of it runs on the same GA release of
kube-agents: the newest one tagged before the cycle's first Monday, or
the one rotation.release names. The job installs that release's
published images and runs that release's scripts and cases (the
script's "release of the cycle" step says how). The cases are the
nightly tier's (EVAL_TIER=nightly), run once each (EVAL_REPETITIONS=1),
so each case can be compared across the setups of one cycle, the
default model's among them. The release is written to
artifacts/release-under-test.json.

Its record: the result files of each build, under this job's name in the
log bucket, and the job's own log in artifacts/job-log.txt there. It
does not read the evidence store (EVAL_BASELINE_STORE is not set), and
it appends nothing to it: every setup names a reasoning
effort, hack/ci-eval-pr.sh turns the write off for a run with one, and
this job's identity can only read the store. No dashboard target is
set, so it publishes no dashboard either, and shadow replay and replay
recording are off (EVAL_REPLAY_SHADOW, EVAL_REPLAY_RECORD), as on the
forge lanes: another model's answers stay out of the replay buckets.

A night whose roster line is `skip` ends before any download or lease. The
build's colour is not the verdict: it follows the gate's rungs, not
each failure, and the gate was built for the main model. The
verdict is a person's read of the eight parts: each case against the
other setups of the same cycle, on the same release, and each failure
sorted as the model's, the product's, or the setup's.

Every night at 09:00 UTC, after the main nightly's parts have ended on
recent nights (their limit runs later). Horologium
creates the run on the cron, which is what gives Deck a ProwJob to Rerun
from; a Rerun on the same UTC day runs the same setup on the same release.
```

## ci-kube-agents-eval-model-rotation-lane1-writers-a

Shared notes: [s32](README.md#s32), [s33](README.md#s33), [s34](README.md#s34), [s35](README.md#s35), [s36](README.md#s36)

### `cluster: build-kube-agents`

```text
Lane 1 of the model rotation: the main nightly's cases on another
agent model setup each night, from a two-week calendar. A setup is a
provider, a model and a reasoning effort. The main nightly runs its
cases as eight parts (EVAL_NIGHTLY_PART); this is part writers-a, and the
other seven ci-kube-agents-eval-model-rotation-lane1-* jobs run the other parts on the same
night's setup. The calendar is one key of a Secret read by no other
job. A second key of that Secret lists, for each model that a setup
may name on the inference servers, its path and its count of cases
at once (the script's comment on the calendar says what they are).
So this block names no model. The scripts it runs print the night's
model, and on a night on the inference servers the server's URL too,
and Deck serves the log of a job's pod to anyone. So the script
sends only its first line to the pod's log, and every later line to
job-log.txt in the run's artifacts. Another lane is another set of
eight blocks with its own lane number and its own lines in the
calendar.

What it grades: the cycle's release. A cycle is the calendar's two
weeks, and every night of it runs on the same GA release of
kube-agents: the newest one tagged before the cycle's first Monday, or
the one rotation.release names. The job installs that release's
published images and runs that release's scripts and cases (the
script's "release of the cycle" step says how). The cases are the
nightly tier's (EVAL_TIER=nightly), run once each (EVAL_REPETITIONS=1),
so each case can be compared across the setups of one cycle, the
default model's among them. The release is written to
artifacts/release-under-test.json.

Its record: the result files of each build, under this job's name in the
log bucket, and the job's own log in artifacts/job-log.txt there. It
does not read the evidence store (EVAL_BASELINE_STORE is not set), and
it appends nothing to it: every setup names a reasoning
effort, hack/ci-eval-pr.sh turns the write off for a run with one, and
this job's identity can only read the store. No dashboard target is
set, so it publishes no dashboard either, and shadow replay and replay
recording are off (EVAL_REPLAY_SHADOW, EVAL_REPLAY_RECORD), as on the
forge lanes: another model's answers stay out of the replay buckets.

A night whose roster line is `skip` ends before any download or lease. The
build's colour is not the verdict: it follows the gate's rungs, not
each failure, and the gate was built for the main model. The
verdict is a person's read of the eight parts: each case against the
other setups of the same cycle, on the same release, and each failure
sorted as the model's, the product's, or the setup's.

Every night at 09:00 UTC, after the main nightly's parts have ended on
recent nights (their limit runs later). Horologium
creates the run on the cron, which is what gives Deck a ProwJob to Rerun
from; a Rerun on the same UTC day runs the same setup on the same release.
```

## ci-kube-agents-eval-model-rotation-lane1-writers-b

Shared notes: [s32](README.md#s32), [s33](README.md#s33), [s34](README.md#s34), [s35](README.md#s35), [s36](README.md#s36)

### `cluster: build-kube-agents`

```text
Lane 1 of the model rotation: the main nightly's cases on another
agent model setup each night, from a two-week calendar. A setup is a
provider, a model and a reasoning effort. The main nightly runs its
cases as eight parts (EVAL_NIGHTLY_PART); this is part writers-b, and the
other seven ci-kube-agents-eval-model-rotation-lane1-* jobs run the other parts on the same
night's setup. The calendar is one key of a Secret read by no other
job. A second key of that Secret lists, for each model that a setup
may name on the inference servers, its path and its count of cases
at once (the script's comment on the calendar says what they are).
So this block names no model. The scripts it runs print the night's
model, and on a night on the inference servers the server's URL too,
and Deck serves the log of a job's pod to anyone. So the script
sends only its first line to the pod's log, and every later line to
job-log.txt in the run's artifacts. Another lane is another set of
eight blocks with its own lane number and its own lines in the
calendar.

What it grades: the cycle's release. A cycle is the calendar's two
weeks, and every night of it runs on the same GA release of
kube-agents: the newest one tagged before the cycle's first Monday, or
the one rotation.release names. The job installs that release's
published images and runs that release's scripts and cases (the
script's "release of the cycle" step says how). The cases are the
nightly tier's (EVAL_TIER=nightly), run once each (EVAL_REPETITIONS=1),
so each case can be compared across the setups of one cycle, the
default model's among them. The release is written to
artifacts/release-under-test.json.

Its record: the result files of each build, under this job's name in the
log bucket, and the job's own log in artifacts/job-log.txt there. It
does not read the evidence store (EVAL_BASELINE_STORE is not set), and
it appends nothing to it: every setup names a reasoning
effort, hack/ci-eval-pr.sh turns the write off for a run with one, and
this job's identity can only read the store. No dashboard target is
set, so it publishes no dashboard either, and shadow replay and replay
recording are off (EVAL_REPLAY_SHADOW, EVAL_REPLAY_RECORD), as on the
forge lanes: another model's answers stay out of the replay buckets.

A night whose roster line is `skip` ends before any download or lease. The
build's colour is not the verdict: it follows the gate's rungs, not
each failure, and the gate was built for the main model. The
verdict is a person's read of the eight parts: each case against the
other setups of the same cycle, on the same release, and each failure
sorted as the model's, the product's, or the setup's.

Every night at 09:00 UTC, after the main nightly's parts have ended on
recent nights (their limit runs later). Horologium
creates the run on the cron, which is what gives Deck a ProwJob to Rerun
from; a Rerun on the same UTC day runs the same setup on the same release.
```

## ci-kube-agents-eval-model-rotation-lane1-writers-c

Shared notes: [s32](README.md#s32), [s33](README.md#s33), [s34](README.md#s34), [s35](README.md#s35), [s36](README.md#s36)

### `cluster: build-kube-agents`

```text
Lane 1 of the model rotation: the main nightly's cases on another
agent model setup each night, from a two-week calendar. A setup is a
provider, a model and a reasoning effort. The main nightly runs its
cases as eight parts (EVAL_NIGHTLY_PART); this is part writers-c, and the
other seven ci-kube-agents-eval-model-rotation-lane1-* jobs run the other parts on the same
night's setup. The calendar is one key of a Secret read by no other
job. A second key of that Secret lists, for each model that a setup
may name on the inference servers, its path and its count of cases
at once (the script's comment on the calendar says what they are).
So this block names no model. The scripts it runs print the night's
model, and on a night on the inference servers the server's URL too,
and Deck serves the log of a job's pod to anyone. So the script
sends only its first line to the pod's log, and every later line to
job-log.txt in the run's artifacts. Another lane is another set of
eight blocks with its own lane number and its own lines in the
calendar.

What it grades: the cycle's release. A cycle is the calendar's two
weeks, and every night of it runs on the same GA release of
kube-agents: the newest one tagged before the cycle's first Monday, or
the one rotation.release names. The job installs that release's
published images and runs that release's scripts and cases (the
script's "release of the cycle" step says how). The cases are the
nightly tier's (EVAL_TIER=nightly), run once each (EVAL_REPETITIONS=1),
so each case can be compared across the setups of one cycle, the
default model's among them. The release is written to
artifacts/release-under-test.json.

Its record: the result files of each build, under this job's name in the
log bucket, and the job's own log in artifacts/job-log.txt there. It
does not read the evidence store (EVAL_BASELINE_STORE is not set), and
it appends nothing to it: every setup names a reasoning
effort, hack/ci-eval-pr.sh turns the write off for a run with one, and
this job's identity can only read the store. No dashboard target is
set, so it publishes no dashboard either, and shadow replay and replay
recording are off (EVAL_REPLAY_SHADOW, EVAL_REPLAY_RECORD), as on the
forge lanes: another model's answers stay out of the replay buckets.

A night whose roster line is `skip` ends before any download or lease. The
build's colour is not the verdict: it follows the gate's rungs, not
each failure, and the gate was built for the main model. The
verdict is a person's read of the eight parts: each case against the
other setups of the same cycle, on the same release, and each failure
sorted as the model's, the product's, or the setup's.

Every night at 09:00 UTC, after the main nightly's parts have ended on
recent nights (their limit runs later). Horologium
creates the run on the cron, which is what gives Deck a ProwJob to Rerun
from; a Rerun on the same UTC day runs the same setup on the same release.
```
