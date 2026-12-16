# Presubmits (`kube-agents-presubmits.yaml`)

Notes extracted verbatim from `prow/prowjobs/gke-labs/kube-agents/kube-agents-presubmits.yaml`
in `GoogleCloudPlatform/oss-test-infra` at commit `dfbce025`.
Repeated blocks live once in [README.md](README.md#shared-notes).

## Jobs

- [`pull-kube-agents-smoke-test`](#pull-kube-agents-smoke-test)
- [`pull-kube-agents-smoke-test-gitlab`](#pull-kube-agents-smoke-test-gitlab)
- [`pull-kube-agents-smoke-test-ghes`](#pull-kube-agents-smoke-test-ghes)
- [`pull-kube-agents-smoke-test-gitlab-ce`](#pull-kube-agents-smoke-test-gitlab-ce)
- [`pull-kube-agents-smoke-test-alt`](#pull-kube-agents-smoke-test-alt)
- [`pull-kube-agents-smoke-test-flash`](#pull-kube-agents-smoke-test-flash)
- [`pull-kube-agents-install-smoke`](#pull-kube-agents-install-smoke)

## pull-kube-agents-smoke-test

Shared notes: [s50](README.md#s50), [s51](README.md#s51), [s03](README.md#s03), [s41](README.md#s41), [s04](README.md#s04), [s05](README.md#s05), [s01](README.md#s01), [s06](README.md#s06), [s42](README.md#s42), [s12](README.md#s12), [s07](README.md#s07), [s02](README.md#s02), [s43](README.md#s43), [s08](README.md#s08), [s09](README.md#s09), [s10](README.md#s10), [s19](README.md#s19), [s44](README.md#s44), [s11](README.md#s11)

### `max_concurrency: 40`

```text
Boskos dynamically leases an evaluation project per run from the
kube-agents-evals-project pool, which holds fifty fully provisioned
projects (kube-agents-evals through -50; the pool had grown to 40 by
2026-10-13 and the last ten were registered 2026-11-16).
max_concurrency stays ten under the pool size. The ten above the cap
are what the eight nightly shards lease at 00:00Z while this job sits
at cap: at 35 on a pool of 40 that margin was five, and a shard starved
for a project on 2026-11-11 (gke-labs/kube-agents#5496). The later
leasers (the 08:30Z reconcile's four workers, the two hourly sweeps,
the five on-demand sibling presubmits) share the same margin and fit
only while this job is below cap or the shards have finished; that
was already so at 35, with half the margin. Matching the cap to the
pool would put the shards back behind the presubmit on a busy evening.
```

### `skip_if_only_changed:`

```text
Only paths the eval never reads belong here: a diff confined to them
leaves the eval nothing to measure, and running it anyway spends two
hours and a leased eval project to grade behaviour the diff cannot reach.
It is a deny-list on purpose, so a new folder or file runs the eval until
someone adds it. .md is root-anchored (plus the top of hack/ and
scripts/) because agents/**/*.md is prompt content shipped in the image.
Go tests (_test.go) are skipped anywhere: go build never compiles them.
Repository tooling under scripts/ and hack/ is named file by file,
because scripts/ and hack/ also hold what the eval runs
(scripts/verify_ci_pool_project.py, scripts/installer/gke_dns_endpoint.sh,
the hack/ci-* steps). scripts/eval_dashboard/ is read only by the
nightly's publish step, scripts/release/ only by the release lane.

Never add agents/, a2a/, deploy/, charts/, k8s-operator/, k8s-api-proxy/,
agentplugins/ or bench/ beyond bench/cuj, bench/dashboard and bench/tests:
they reach the running agent or are the eval harness. The filter skips
only when every changed file matches, so one runtime file anywhere in a
diff runs the full eval: this decides what triggers the job, never what
the job checks.

Keep this list identical to SMOKE_SKIP_RE in gke-labs/kube-agents
scripts/merge_gate.py: when Prow skips a path the gate does not, the merge
gate waits for a status this job never posts. That repository's
scripts/test_smoke_skip_paths.py fails if the list covers a path the
eval reads, and compares it with this one.
```

### `optional: false`

```text
Merge-blocking since 2026-09: what blocks is not this flag alone but
admission on the kube-agents side -- a case's record in the evidence
store once it holds a full window at the current version key, and the
BOOTSTRAP_ADMITTED roster in hack/ci-eval-pr.sh until then. Only an
admitted case can red a PR on a graded failure, and demoting a flaky
case is a same-day edit there, not a change here. Repetition collapse
(a case fails only when all 3 repetitions fail) and the harness's infra
classification absorb single-rep flake and endpoint saturation.
```

### `decorate: true`

```text
Grades spec.mode next, the mode a new kube-agents install gets
(gke-labs/kube-agents#2007, "The cutover itself"), through the gateway's
inject door: the EVAL_MODE_NEXT=1 export in the script below. Today
mode is retired (gke-labs/kube-agents#5752 and its stack): the operator
defaults spec.mode to next and migrates a stored today, so there is no
rollback lane and no today job any more. The job keeps its name, so the
required context, Tide's history, step 0's verdict reuse and the
kube-agents dashboard and health readers that key on it are unchanged
(they key on the bucket too; see gcs_configuration below).
```

### `gcs_configuration:`

```text
Logs and artifacts go to a bucket kube-agents owns, not the cluster
default gs://kube-agents-prow: Deck (oss-prow-public-deck@oss-prow)
reads that bucket, and its Spyglass views, which need no login,
render any object in it by name, so a public repository's
model-calling eval left its per-case verdicts, reasons and agent
transcripts readable (gke-labs/kube-agents, 2026-11-01). The new
bucket grants the pod's identity (prowjob-default-sa@kube-agents-prow)
and crier (oss-prow@oss-prow) objectAdmin, the dashboard collector
(github-actions@kube-agents-prow) objectViewer, and Deck nothing;
granted by hand, this comment is the record. Once the pod is reaped
the run page has nothing to show; while it runs, Deck streams the
pod's log, which hack/ci-eval-pr.sh keeps free of grading detail. A
contributor reads a red in the kube-agents health bot's comment on
the pull request and the eval dashboard, not here; the GitHub status
is the public record. The kube-agents readers (the dashboard
collector, step 0's verdict reuse, pool-pressure) name this bucket,
so their change lands first. The smoke presubmits and the RC
postsubmit move here; ci-kube-agents-eval-nightly-gitlab-next and
the two weekly forge lanes move to the nightlies' bucket; the
nightlies' bucket grant to Deck is a separate decision. Only the
bucket is overridden, as the nightlies do.
```

### `export EVAL_REVALIDATION_NOT_BEFORE="2026-10-21T18:49:00Z"`

```text
─── Step 0, before the lease: reuse this head's earlier green verdict ──
Trade, not equivalence: a reused verdict does not test this head on the
current main (or a batch's pulls together). The nightly eval on main does.
hack/ci-revalidate.sh (gke-labs/kube-agents) exits 0 when every pull
request this job tests -- the one in PULL_NUMBER, or each of a Tide
batch's in PULL_REFS -- already holds a green build of this job at
its head, attested by the Prow-posted success status on that head,
or one at an earlier head with only inert changes since. Tide
credits a presubmit only against the base it ran on, so every merge
to main retests or batches every other green pull request whose
head has not changed: over the three weeks to 2026-10-05 that was
150 Tide-started runs of this job against 831 merges, and batches
held the pool for 53 hours with nothing merging while one was in
flight (gke-labs/kube-agents#1202). Run here, ahead of the Boskos
lease, the tool installs, the image build and the deploy, a reused
verdict costs the pod and the clone; ci-eval-pr.sh runs the same
script first as well, which is what carried this before the hoist
and still covers it for a run that reaches that far. The script
fails closed -- any doubt is exit 1 and the full run below -- and
the guard keeps a branch that predates it on the full run too; it
is run through bash rather than by mode so a lost executable bit
cannot send every run full in silence. Only the App key's path is
handed over early: the attestation is a GitHub API read, and the
script mints its own one-hour token from that key, the way
ci-eval-pr.sh does for grading, narrowed to metadata: read, which
lists a public repository's statuses on the App's own rate limit
rather than the build cluster's anonymous one. The PAT under
/etc/bench-github-token is not read here; a mint that fails is a
full run, not an anonymous read.
EVAL_SKIP_REVALIDATION=1 in this env forces a full run.
─── Greens from before the swap to spec.mode next ──────────────────
Every green this job posted before it graded spec.mode next graded
today. Step 0 refuses a green whose first success status on GitHub
is older than this time, however long its pull request sat. It is
the SMOKE_PIN_NOT_BEFORE repository variable's value, as
gke-labs/kube-agents's docs/pull-request-workflow.md ("How a change
merges") asks for the follow-up that drops EVAL_SKIP_REVALIDATION.
```

### `export EVAL_MODE_NEXT="1"`

```text
─── spec.mode next ─────────────────────────────────────────────────
hack/ci-deploy.sh reads EVAL_MODE_NEXT=1 after the today-mode install
has passed its own gates: it builds the A2A and bridge images in the
same Cloud Build step, flips the install to spec.mode: next through
the chart, gates the NATS StatefulSet, the callout, the provisioning
Job and the agent Deployment, and hack/ci-eval-pr.sh then runs the
matrix over the inject transport, with the inject lane's exclusions
and safeguards (hack/eval/inject-lane-*). A Tide batch has no
PULL_NUMBER; the deploy admits the flag there by this job's name
(EVAL_MODE_NEXT_JOB_NAMES in hack/ci-deploy.sh).
```

### `export EVAL_REPLAY_PRESUBMIT="false"`

```text
─── Inference replay: serve recorded answers for listed cases ──────
hack/ci-env.sh replays, for the cases in
hack/eval/replay-presubmit-cases.txt read at PULL_BASE_SHA, model
answers a trusted nightly recorded on the pull request's base, from
gs://kube-agents-replay-cache; every other request goes to the model.
EVAL_REPLAY_PRESUBMIT needs EVAL_REPLAY_PROXY_FROM_BASE: the proxy
that serves saved answers is built from PULL_BASE_SHA, never the
pull request (examples/inference-replay/eval-design.md in
gke-labs/kube-agents). A Tide batch belongs to no pull request and
runs live. prowjob-default-sa needs read access on that bucket;
without it the fetch warns and the run goes live.
Off for now: the cache fetch before the first case takes 17-39 min
a run. Turn it back on once the fetch no longer adds wall clock.
```

### `MODEL_PROVIDER="$(tr -d '[:space:]' < /etc/eval-model/gate.provider)"`

```text
─── The agent model: from the build cluster's eval-model Secret ─────
The `gate` keys of the Secret mounted at /etc/eval-model
(kube-agents-eval-model, namespace test-pods on build-kube-agents):
the gate's pair, which the today and forge lanes and the RC
postsubmit read too. The nightlies read the `nightly` pair, and
the record this gate compares against (rung 6, admission by
record) is keyed by their model, so the two pairs are kept equal
by hand; nothing in these files checks it.
This block sets no model; a switch is one write to that Secret,
which GKE's audit log records. Assigned before the export so an
unreadable key stops the run (`export VAR="$(...)"` returns 0
whatever the substitution did), refused when empty (every consumer
below defaults an empty value to a model nobody chose), stray
whitespace dropped. hack/ci-deploy.sh reads the first two,
hack/ci-eval-pr.sh stamps records with the third, derived from the
second.
Under provider gemini, hack/ci-deploy.sh reads the leased project's
own key from Secret Manager (gke-labs/kube-agents#4856); the judge
stays on the shared key.
```

## pull-kube-agents-smoke-test-gitlab

Shared notes: [s50](README.md#s50), [s62](README.md#s62), [s51](README.md#s51), [s47](README.md#s47), [s63](README.md#s63), [s03](README.md#s03), [s41](README.md#s41), [s04](README.md#s04), [s05](README.md#s05), [s01](README.md#s01), [s06](README.md#s06), [s64](README.md#s64), [s65](README.md#s65), [s42](README.md#s42), [s12](README.md#s12), [s07](README.md#s07), [s02](README.md#s02), [s43](README.md#s43), [s08](README.md#s08), [s09](README.md#s09), [s10](README.md#s10), [s19](README.md#s19), [s44](README.md#s44), [s11](README.md#s11)

### `max_concurrency: 1`

```text
The GitLab lane (gke-labs/kube-agents#2394, the pool half of #1154):
pull-kube-agents-smoke-test's matrix, lease, deploy and teardown, run
against the leased project's GitLab repository by the EVAL_FORGE=gitlab
export in the script below. The deploy registers the pool project's
gitlab.com project as the gitops repository, the resets close GitLab
issues and merge requests, and grading reads the ledger with the pool's
GitLab ledger token (kube-agents docs/ci-pool-projects.md 5.6). Its
record is its own: builds land under this job's name, and
hack/ci-revalidate.sh keys its reused verdicts on JOB_NAME.

Optional until it has a green history, and on demand only until then:
  /test pull-kube-agents-smoke-test-gitlab
No run_if_changed and no always_run yet, because the deploy refuses
EVAL_FORGE=gitlab in seconds until the kube-agents operator recognises
GitLab as a forge (the operator half of #1154); a job that red every
pull request for that reason would be noise. When the provider lands and
this job has gone green on a few pull requests, give it run_if_changed on
the GitLab paths (hack/ci_gitlab_forge.py, the two resets, the sweep,
hack/ci-deploy.sh, hack/ci-eval-pr.sh) and then decide on blocking.

Pool cost: one kube-agents-evals-project lease per run, from the same
pool the sibling draws on at max_concurrency 40. At max_concurrency 1 a
second trigger queues behind the first; raise it on evidence from
ci-kube-agents-pool-pressure, not ahead of it.
```

### `MODEL_PROVIDER="$(tr -d '[:space:]' < /etc/eval-model/gate.provider)"`

```text
─── The agent model: the `gate` pair of the eval-model Secret ─────────
The same provider and model as the blocking job, which this lane
mirrors on GitLab (before 2026-11-06 it set no model and ran on
hack/ci-deploy.sh's default).
Mounted at /etc/eval-model from kube-agents-eval-model (namespace
test-pods on build-kube-agents). The mechanism and its reasons are on
pull-kube-agents-smoke-test's block in kube-agents-presubmits.yaml;
this block sets no model, and a switch is one write to the Secret.
```

## pull-kube-agents-smoke-test-ghes

Shared notes: [s50](README.md#s50), [s62](README.md#s62), [s51](README.md#s51), [s47](README.md#s47), [s63](README.md#s63), [s03](README.md#s03), [s41](README.md#s41), [s04](README.md#s04), [s05](README.md#s05), [s01](README.md#s01), [s06](README.md#s06), [s64](README.md#s64), [s65](README.md#s65), [s42](README.md#s42), [s12](README.md#s12), [s07](README.md#s07), [s02](README.md#s02), [s43](README.md#s43), [s08](README.md#s08), [s09](README.md#s09), [s10](README.md#s10), [s19](README.md#s19), [s44](README.md#s44), [s11](README.md#s11), [s80](README.md#s80)

### `max_concurrency: 1`

```text
The GHES lane (gke-labs/kube-agents#3684, part of #3682):
pull-kube-agents-smoke-test's matrix, lease, deploy and teardown, run
against a GitHub Enterprise Server at a private host with a private CA:
the forwarding proxy in hack/ghes-proxy, on a VM hack/ci-forge.sh stands
up in the leased project before the deploy and takes down after the eval
(kube-agents docs/ci-pool-projects.md 5.8), in front of the pool
project's github.com repository. EVAL_FORGE=ghes below selects the row
of hack/ci-deploy.sh's forge table; the matrix is hack/eval/ghes-cases.txt
(the GitLab lane's three cases, the roster intersected with the list);
grading reads api.github.com with BENCH_GITHUB_HOST set to the host, so
a github.com link is a miss. Its record is its own: builds land under
this job's name, and hack/ci-revalidate.sh keys its reused verdicts on
JOB_NAME.

Optional and on demand, as the GitLab lane:
  /test pull-kube-agents-smoke-test-ghes
No run_if_changed and no always_run: the agent goes through the same
forge abstraction on every forge, so the GitHub presubmit grades what a
pull request can break in the agent; what GHES can break on its own is
the provider and the forge, which the nightly catches within a day.

Pool cost: one kube-agents-evals-project lease per run, plus one small
VM in the leased project for the run's length. At max_concurrency 1 a
second trigger queues behind the first.
```

### `MODEL_PROVIDER="$(tr -d '[:space:]' < /etc/eval-model/gate.provider)"`

```text
─── The agent model: the `gate` pair of the eval-model Secret ─────────
The same provider and model as the blocking job, which this lane
mirrors on GHES (before 2026-11-06 it set no model and ran on
hack/ci-deploy.sh's default).
Mounted at /etc/eval-model from kube-agents-eval-model (namespace
test-pods on build-kube-agents). The mechanism and its reasons are on
pull-kube-agents-smoke-test's block in kube-agents-presubmits.yaml;
this block sets no model, and a switch is one write to the Secret.
```

## pull-kube-agents-smoke-test-gitlab-ce

Shared notes: [s50](README.md#s50), [s62](README.md#s62), [s51](README.md#s51), [s47](README.md#s47), [s63](README.md#s63), [s03](README.md#s03), [s41](README.md#s41), [s04](README.md#s04), [s05](README.md#s05), [s01](README.md#s01), [s06](README.md#s06), [s64](README.md#s64), [s65](README.md#s65), [s42](README.md#s42), [s12](README.md#s12), [s07](README.md#s07), [s02](README.md#s02), [s43](README.md#s43), [s08](README.md#s08), [s09](README.md#s09), [s10](README.md#s10), [s19](README.md#s19), [s44](README.md#s44), [s11](README.md#s11), [s81](README.md#s81)

### `max_concurrency: 1`

```text
The GitLab CE lane (gke-labs/kube-agents#3683, part of #3682):
pull-kube-agents-smoke-test's matrix, lease, deploy and teardown, run
against a self-managed GitLab at a private host with a private CA:
GitLab CE on a VM hack/ci-forge.sh stands up in the leased project before
the deploy and takes down after the eval (kube-agents
docs/ci-pool-projects.md 5.8), with the bot, its two tokens, the group and
the project made per run, and a tunnel from this pod to the host for the
probe, the resets and the grader. EVAL_FORGE=gitlab-ce below selects the
row of hack/ci-deploy.sh's forge table; the matrix is
hack/eval/gitlab-cases.txt (the GitLab lane's three cases, the roster
intersected with the list); grading reads the private host through the
tunnel with BENCH_GITLAB_HOST set to it. Its record is its own: builds land under
this job's name, and hack/ci-revalidate.sh keys its reused verdicts on
JOB_NAME.

Optional and on demand, as the GitLab lane:
  /test pull-kube-agents-smoke-test-gitlab-ce
No run_if_changed and no always_run: the agent goes through the same
forge abstraction on every forge, so the GitHub presubmit grades what a
pull request can break in the agent; what a self-managed GitLab can break on its own is
the provider and the forge, which the nightly catches within a day.

Pool cost: one kube-agents-evals-project lease per run, plus one
e2-standard-4 VM in the leased project for the run's length. At max_concurrency 1 a
second trigger queues behind the first.
```

### `MODEL_PROVIDER="$(tr -d '[:space:]' < /etc/eval-model/gate.provider)"`

```text
─── The agent model: the `gate` pair of the eval-model Secret ─────────
The same provider and model as the blocking job, which this lane
mirrors on GitLab CE (before 2026-11-06 it set no model and ran on
hack/ci-deploy.sh's default).
Mounted at /etc/eval-model from kube-agents-eval-model (namespace
test-pods on build-kube-agents). The mechanism and its reasons are on
pull-kube-agents-smoke-test's block in kube-agents-presubmits.yaml;
this block sets no model, and a switch is one write to the Secret.
```

## pull-kube-agents-smoke-test-alt

Shared notes: [s47](README.md#s47), [s82](README.md#s82), [s03](README.md#s03), [s41](README.md#s41), [s04](README.md#s04), [s05](README.md#s05), [s01](README.md#s01), [s06](README.md#s06), [s83](README.md#s83), [s42](README.md#s42), [s12](README.md#s12), [s07](README.md#s07), [s02](README.md#s02), [s43](README.md#s43), [s08](README.md#s08), [s09](README.md#s09), [s10](README.md#s10), [s19](README.md#s19), [s44](README.md#s44), [s11](README.md#s11)

### `max_concurrency: 1`

```text
pull-kube-agents-smoke-test's matrix, lease, deploy, spec.mode next and
teardown, with the agent on the `alt` pair of the eval-model Secret: a
second model family on its own provider, instead of the gate's. It
exists to measure that family's prompt caching and cost on the real
eval flow rather than a synthetic test (on the nightlies of 2026-10-22
to 10-27, on the family oss-test-infra#2737 set, a session wrote its
prompt to the cache about three times instead of once). Run it on a
pull request that carries the cache probe
(gke-labs/kube-agents#4316), whose `cache probe:` lines land in the
run's artifacts/litellm.log.

On demand only, and expensive (a full suite on the alternate model).
  /test pull-kube-agents-smoke-test-alt
No always_run, no run_if_changed and no skip_if_only_changed, so nothing
starts it but that comment: `/test all` matches only jobs that would run
on their own, and `/retest` re-runs only a job that failed.

Optional, so it never blocks a merge, and it is never the gate's
verdict. Its record is its own: builds land under this job's name in
GCS, and the readers that key on the blocking job (merge-gate.yml, the
sticky pin, the dashboard and pool-pressure globs) match that name
whole, so they never see these runs. hack/ci-eval-pr.sh appends to the
evidence store only on a postsubmit or periodic with no PULL_NUMBER, and
prowjob-default-sa can only read it. EVAL_SKIP_REVALIDATION=1 below
keeps step 0 from reusing an earlier green in place of a measurement.

Pool cost: one kube-agents-evals-project lease for about three hours per
run, from the pool the blocking job draws on at max_concurrency 40. At
max_concurrency 1 a second trigger queues behind the first.
```

### `timeout: 360m`

```text
The blocking job's budget, which it ran under on the family
oss-test-infra#2737 set, from #2737 to #2758.
```

### `MODEL_PROVIDER="$(tr -d '[:space:]' < /etc/eval-model/alt.provider)"`

```text
─── The agent model: the `alt` pair of the eval-model Secret ─────────
This lane's own pair: a second model family on its own provider,
which the blocking job does not run.
Mounted at /etc/eval-model from kube-agents-eval-model (namespace
test-pods on build-kube-agents). The mechanism and its reasons are on
pull-kube-agents-smoke-test's block in kube-agents-presubmits.yaml;
this block sets no model, and a switch is one write to the Secret.
```

## pull-kube-agents-smoke-test-flash

Shared notes: [s47](README.md#s47), [s82](README.md#s82), [s03](README.md#s03), [s41](README.md#s41), [s04](README.md#s04), [s05](README.md#s05), [s01](README.md#s01), [s06](README.md#s06), [s83](README.md#s83), [s42](README.md#s42), [s12](README.md#s12), [s07](README.md#s07), [s02](README.md#s02), [s43](README.md#s43), [s08](README.md#s08), [s09](README.md#s09), [s10](README.md#s10), [s19](README.md#s19), [s44](README.md#s44), [s11](README.md#s11)

### `max_concurrency: 1`

```text
pull-kube-agents-smoke-test's matrix, lease, deploy, spec.mode next and
teardown, with the agent on the `flash` pair of the eval-model Secret:
the Flash family, the one most installs we know of run, instead of the
gate's. It exists to measure that family on the real eval flow. Copied
from the lane now named pull-kube-agents-smoke-test-alt
(oss-test-infra#2761); the agent model is the only difference.

On demand only, for a cost and quality measurement; a run costs a
fraction of a gate run (the family's price at the time is in #2773's
history).
  /test pull-kube-agents-smoke-test-flash
No always_run, no run_if_changed and no skip_if_only_changed, so nothing
starts it but that comment: `/test all` matches only jobs that would run
on their own, and `/retest` re-runs only a job that failed.

Optional, so it never blocks a merge, and it is never the gate's
verdict. Its record is its own: builds land under this job's name in
GCS, and the readers that key on the blocking job (merge-gate.yml, the
sticky pin, the dashboard and pool-pressure globs) match that name
whole, so they never see these runs. hack/ci-eval-pr.sh appends to the
evidence store only on a postsubmit or periodic with no PULL_NUMBER, and
prowjob-default-sa can only read it. EVAL_SKIP_REVALIDATION=1 below
keeps step 0 from reusing an earlier green in place of a measurement.

Pool cost: one kube-agents-evals-project lease for about three hours per
run, from the pool the blocking job draws on at max_concurrency 40. At
max_concurrency 1 a second trigger queues behind the first.
```

### `timeout: 360m`

```text
The blocking job's budget.
```

### `MODEL_PROVIDER="$(tr -d '[:space:]' < /etc/eval-model/flash.provider)"`

```text
─── The agent model: the `flash` pair of the eval-model Secret ─────────
This lane's own pair: the Flash family, which it exists to grade.
The chart's Gemini handling keys on the gemini- prefix, so a Flash
model needs no kube-agents change.
Mounted at /etc/eval-model from kube-agents-eval-model (namespace
test-pods on build-kube-agents). The mechanism and its reasons are on
pull-kube-agents-smoke-test's block in kube-agents-presubmits.yaml;
this block sets no model, and a switch is one write to the Secret.
```

## pull-kube-agents-install-smoke

Shared notes: [s03](README.md#s03), [s02](README.md#s02)

### `max_concurrency: 1`

```text
Zero-token install smoke check backed by the in-cluster scripted
OpenAI-compatible model (gke-labs/kube-agents#7691). Exercises image
build, Helm deploy, operator reconciliation, NetworkPolicy egress,
`/inject` dispatch, and kanban worker admission/completion without
mounting any LLM API key, GitHub PAT, or ledger App key.

On demand only:
  /test pull-kube-agents-install-smoke
No always_run, no run_if_changed and no skip_if_only_changed, so nothing
starts it except an explicit `/test` comment (`/test all` skips it and
`/retest` re-runs only failed jobs). Optional, so it never blocks a merge
and never writes to the eval evidence store or affects
`pull-kube-agents-smoke-test` readers.

Pool cost: one kube-agents-evals-project lease for ~15-20 minutes per
run (image build + deploy + scripted card dispatch + teardown), capped at
max_concurrency 1 to match the other optional sibling presubmits.
```

### `timeout: 60m`

```text
A clean image build + deploy + teardown takes ~17-20m on this pool; 60m
fits normal runs with margin for slow rollouts while capping wedged runs.
```

### `BOSKOSCTL_VERSION="v0.0.0-20260730151943-11fb0c84248b"`

```text
─── Ensure boskosctl is available (pinned version) ─────────────────────────
```

### `( "${BOSKOSCTL[@]}" heartbeat --resource "${RESOURCE}" --period=30s -...`

```text
--timeout outlives the 60m job timeout by 20m, matching the sibling
presubmits, and any premature exit aborts the run before the reaper
hands the project to another job.
```

### `run_step ./hack/ci-teardown.sh || true`

```text
Clean up any leftover state if a previous job was hard-killed.
```
