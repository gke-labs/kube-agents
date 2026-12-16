# Postsubmits (`kube-agents-postsubmits.yaml`)

Notes extracted verbatim from `prow/prowjobs/gke-labs/kube-agents/kube-agents-postsubmits.yaml`
in `GoogleCloudPlatform/oss-test-infra` at commit `dfbce025`.
Repeated blocks live once in [README.md](README.md#shared-notes).

## Jobs

- [`post-kube-agents-eval-rc`](#post-kube-agents-eval-rc)
- [`post-kube-agents-fleet-reconcile`](#post-kube-agents-fleet-reconcile)

## post-kube-agents-eval-rc

Shared notes: [s03](README.md#s03), [s04](README.md#s04), [s05](README.md#s05), [s01](README.md#s01), [s06](README.md#s06), [s07](README.md#s07), [s02](README.md#s02), [s08](README.md#s08), [s09](README.md#s09), [s10](README.md#s10), [s19](README.md#s19), [s14](README.md#s14), [s11](README.md#s11)

### `cluster: build-kube-agents`

```text
The release-candidate eval (gke-labs/kube-agents#1024): checks the repo out
at the commit nightly-pipeline.yml has nominated for promotion, installs the
images that were already PUBLISHED for it -- no rebuild -- and runs the eval
catalog against them.

GATING, and that is recent. What this job returns is what decides whether
the candidate reaches staging: nightly-pipeline.yml pushes the evalcand_ tag
below, waits for this build in GCS, and pushes the staging_ tag that
staging-deploy.yml acts on only on a green verdict. Precisely, it reads the
WORD the driver writes into artifacts/rc-eval-summary.md -- GREEN, RED or
NOT RUN -- and not this job's status, because the status has two values and
the run has three outcomes: a red catalog and a lane that broke before
measuring anything both exit non-zero, and only the first should hold a
candidate back for good. The status is still worth having right, since it is
what a human reads in Deck; the `|| true` that used to sit on the eval step
-- the one line #1024's "nothing this lane ships may block a release this
week" lived in -- is gone, so it now tracks the driver. See that step for
what its removal changes.

NOT WIRED UNTIL THE OTHER HALF MERGES. Nothing on gke-labs/kube-agents main
pushes an evalcand_ tag yet; the pipeline rewrite that does is a separate
pull request there. Between the two merges this job simply never fires,
which is the safe order -- the reverse would push nominations no job
matches, and every one of them would be withdrawn unmeasured. It is not a
loud state, though: ci-health.yml filters RC-glob warnings out of the
publish gate, so a lane that has stopped looks like a quiet week. Land the
two close together.

This is the second of the "one job, two invocations" #1024 describes. The
first is ci-kube-agents-eval-nightly, which measures main; this one measures
the candidate. Almost everything below is copied from that job and from the
pull-kube-agents-smoke-test presubmit -- same build cluster, same Boskos
lease from the kube-agents-evals-project pool, same secrets, same heartbeat
and cleanup handler. The differences are all in the step list and the three
exports above it, and each one is commented where it appears.

A POSTSUBMIT ON THE CANDIDATE TAG, AND NOT A CRON. Prow fires postsubmits
on tag pushes -- PushEvent.Branch strips refs/tags/ as well as refs/heads/
-- and `branches` below is matched against that value.

An earlier draft of this job was a cron, on the grounds that a tag trigger
races the images: rc-release-pipeline.yml writes rc_<ts>_<sha> as its FIRST
step, while the candidate's images come from docker-publish-ghcr.yml, a
separate push-to-main workflow with a serialising concurrency group. At the
instant an rc_ tag appears its images may still be queued behind earlier
commits', and hack/resolve-rc-target.sh hard-fails on exactly that state by
design. An rc_ tag fires the event at the moment the race is most likely to
be lost.

evalcand_ tags carry no such race, which is why the trigger is on them and
not on rc_. nightly-pipeline.yml pushes one only from its promotion job,
which needs step-3 -- the full E2E matrix -- to have passed, and step-1 ran
scripts/release/verify_candidate_images.sh before any of that. By the time
an evalcand_ tag exists, the candidate's images have been verified present
in the registry that pipeline reads and then installed and exercised by
the matrix, hours after the publish. This job reads them from the
candidate repository (REGISTRY_PREFIX below). While that is not the
registry the pipeline verified, resolve-rc-target.sh's image gate can
still fire, for a commit whose images never reached the candidate
repository; the race with the publish is the one that is gone.

THE TAG IS evalcand_ AND NOT staging_, and that split is what makes this
gate possible at all. Both name the same commit and share a core, but
staging_ is the ref staging-deploy.yml itself triggers on, so a job hung off
it could only ever report on a deploy that had already happened -- the two
would race the same push event and the deploy, minutes long against this
job's hours, would always win. evalcand_ puts this job BETWEEN the two:
nightly pushes evalcand_, this runs, staging_ appears only if it passed.

What the cron bought and this does not is a second attempt: a tick asks
again tomorrow, an event fires once. Now that the verdict gates, a run lost
to infrastructure would hold staging back rather than merely go unmeasured,
so the second attempt is rebuilt on the other side: a build that returns no
verdict leaves nightly-pipeline.yml deleting the evalcand_ tag it pushed,
which makes that commit eligible for nomination again. Whether a later
nightly renominates THAT commit rather than a newer one is a separate
question -- the nightly takes the newest validated rc_ candidate and
rc-scheduler.yml cuts one every three hours -- so what the withdrawal
guarantees is that a broken lane costs a measurement, not that the same
commit is measured again.

RE-RUNNING FROM DECK DOES NOT RECOVER A NIGHT, though it is the obvious
thing to reach for. The waiting poller returns on the first FINISHED build
at the commit, and every unsettled outcome -- a lease that never came, a
failed deploy, a killed pod -- finishes the build. By the time a human sees
the failure the pipeline has already withdrawn the nomination and exited, so
a Deck rerun grades a candidate nobody is waiting on. Recovery is the
re-nomination above, which is what
scripts/release/poll_rc_eval_verdict.py's own summaries tell operators.

And what it changes about coverage: the cron measured the newest candidate
nightly whether or not anything had been promoted, so most candidates were
never measured and some were measured twice. This measures every promotion
ATTEMPT and nothing else -- so it runs exactly as often as
nightly-pipeline.yml tries to promote, which nightly-scheduler.yml ticks at
most once a day and skips entirely on a night with no new candidate.
```

### `branches:`

```text
The eval-candidate tag's exact shape, mirroring EVALCAND_TAG_SHAPE_REGEX in
scripts/release/common.sh, and not a bare `evalcand_` prefix. A prefix is a
trigger anyone can push by hand; an `evalcand_hotfix` typed at a terminal
would otherwise take a project out of a pool shared with the merge-blocking
presubmit for hours. Only the tag nightly-pipeline.yml composes matches this.
```

### `always_run: true`

```text
No run_if_changed: the promotion is the event, not a file change. A
candidate that touched only documentation still gets measured, because what
is being graded is the installed release, not the diff.
```

### `max_concurrency: 1`

```text
Two promotions in quick succession -- a hand-dispatched nightly on top of a
scheduled one -- must not stack a second lease and a second full
provisioning behind the first.

One consequence now that a nomination is waited on: a job held here is
triggered with no pod, so it uploads no started.json, and the poller's
45-minute "has a build appeared" clock cannot tell it apart from a tag that
fired nothing. A queued nomination therefore reads as NEVER_RAN, gets
withdrawn, and then runs anyway for hours producing a verdict nobody reads.
nightly-pipeline.yml's own `concurrency` group keeps two scheduled runs from
overlapping, so reaching this needs a hand-pushed evalcand_ tag on top of a
run in flight -- rare, but the NEVER_RAN summary will blame the tag shape,
which would be the wrong diagnosis.
```

### `timeout: 360m`

```text
ci-kube-agents-eval-nightly's budget, which is the presubmit's. This job
runs the same catalog but skips the ~710s image build (hack/ci-deploy.sh
takes the published-image path when RC_COMMIT_SHA is set), and spends a
minute or two resolving and checking out the candidate instead. Near
enough the same shape that copying the number is better than inventing
one; the first real promotions are what should move it.

A deadline kill here loses the summary artifact: the driver writes it
after the eval returns, so a killed run leaves the build log and nothing
else. That is an argument for raising this on evidence, not for lowering
it.

RAISING IT PAST 330m BUYS NOTHING ON ITS OWN. This is now the larger of
two coupled ceilings: scripts/release/poll_rc_eval_verdict.py waits 330
minutes and then gives up, because a GitHub Actions job may not live
longer than 360 and the surrounding job needs the remainder to write its
summary. A build that legitimately uses more than 330 minutes finishes
green into an empty room -- the nomination is already withdrawn and
staging did not move, with no red anywhere to explain it. Any raise here
has to be negotiated against that number, and the poller's own comment
explains why the number cannot simply follow.
```

### `gcs_configuration:`

```text
Logs and artifacts go to the bucket kube-agents owns, as the smoke
lanes' do; the reasons and the grants are on pull-kube-agents-smoke-test
in kube-agents-presubmits.yaml. The release readers
(scripts/release/poll_rc_eval_verdict.py, ci-health.yml's RC glob)
list both buckets once gke-labs/kube-agents#5430 lands, so this move
lands after it and loses no verdict.
```

### `testgrid-create-test-group: "false"`

```text
No gke-labs dashboard exists in testgrid/config.yaml yet; skip TestGrid
(same pattern as louhi-echo-test-periodic).
```

### `spec:`

```text
NO extra_refs, and that is load-bearing rather than an omission. A
postsubmit already has a primary ref -- gke-labs/kube-agents at the tag
that triggered it -- which decoration clones and makes the working
directory (DetermineWorkDir falls through to refs[0] when nothing claims
workdir). Naming the same repo again in extra_refs does not add a second
checkout: both refs resolve to the same path, neither sets a path_alias,
and clonerefs' own Validate() returns an error rather than a warning when
the colliding refs share an org and repo. That failure lands in the
clonerefs init container, which checkconfig does not exercise, so the
config would validate green and every promotion would die before the test
container started.

The earlier draft of this job was a periodic, which has no primary ref and
so had to name one; it chose main over the candidate because the newest
rc_ tag it picked up could be arbitrarily old, and main's copy of
hack/ci-eval-rc.sh is the one that can say "this candidate is too old to
measure" instead of "no such file". An evalcand_ tag is minutes old by
construction, so the tree that fires this job already carries a driver as
new as main's, and the argument does not survive the move.

The tag has to be fetchable for hack/resolve-rc-target.sh to peel it. That
script calls release_fetch_tags itself, which is gated on CI being truthy
-- satisfied here because Prow's decoration sets CI=true on every job
(sigs.k8s.io/prow pkg/pod-utils/downwardapi).
```

### `if [ -f ./hack/install-opentofu.sh ]; then`

```text
kube-agents' own installer: one pinned version, checked against a pinned
sha256, no third-party script (gke-labs/kube-agents#8667).
An evalcand_ tag cut before the script keeps the pinned, retried
installer (gke-labs/kube-agents#7791).
```

### `export RC_EVAL_ENABLED="1"`

```text
─── The exports that make this the RC job ───────────────────────────
Arms hack/ci-eval-rc.sh. Unset, it prints one skip line and exits 0,
which is what it does everywhere else in the repository today. It
also gates on JOB_TYPE and accepts `postsubmit` alongside `periodic`.
```

### `if [ -z "${PULL_BASE_REF:-}" ]; then`

```text
RC_TAG pins the eval to the commit the evalcand_ tag names, and it is
required here rather than optional. Left unset, hack/resolve-rc-
target.sh resolves "the newest rc_* candidate" -- right for a cron,
wrong for an event: rc-scheduler.yml cuts a candidate every three
hours, so between this tag being pushed and the job reaching that
script a newer rc_ tag can appear, and the run would grade a commit
nobody nominated while the artifact named the nomination.

That mismatch is now a promotion decision, not just a mislabelled
report: nightly-pipeline.yml reads this build's verdict back out of
GCS keyed by the commit, so a run that graded the wrong commit would
either promote an unmeasured candidate on a borrowed green or hold
back a good one on a borrowed red.

PULL_BASE_REF and not PULL_BASE_SHA. The candidate tags are annotated
(ensure_git_tag in scripts/release/common.sh runs `git tag -a`), so
the push event's SHA is the tag OBJECT's rather than the commit's --
staging-deploy.yml reaches scripts/release/peel_tag_commit.sh through
resolve_deploy.sh for exactly this. Passing the tag
NAME lets resolve-rc-target.sh peel it: it resolves
`refs/tags/${RC_TAG}^{commit}`, anchored at refs/tags/ so the branch
clonerefs creates under the same name cannot answer first.

The guard runs before the Boskos lease, so a bad resolution costs no
project. Failing loudly is the point: the silent alternative is a
green run whose summary is about the wrong commit.
```

### `export EVAL_MODE_NEXT="1"`

```text
Grade the candidate under spec.mode: next, the mode a new install
gets since the default flipped (gke-labs/kube-agents#2007, "The
cutover itself"). The candidate's hack/ci-deploy.sh installs its
published images today, proves that install, then flips it to next
and hands the operator the published A2A images, the inject door
and the bridge's concurrency; its hack/ci-eval-pr.sh runs the
matrix through the inject door. The deploy admits the flag on this
job, which has no PULL_NUMBER, by name (EVAL_MODE_NEXT_JOB_NAMES in
hack/ci-deploy.sh). A candidate cut before that name was on its
allow-list refuses the flag at second zero, which the driver
reports as NOT RUN: land this once the newest rc_*_validated
candidate carries it, or the nightly nominations in between are
withdrawn unmeasured. Like every RC run, a flagged one writes
nothing to main's baseline store.
```

### `export REGISTRY_PREFIX="us-docker.pkg.dev/kube-agents-prow/kube-agent...`

```text
Where the candidate's published images are: the repository
kube-agents' copy-candidate-images.yml names as
CANDIDATE_REGISTRY_PREFIX. The candidate's
hack/resolve-rc-target.sh looks for the commit's images there and
its hack/ci-deploy.sh installs from there; unset, both use
ghcr.io/gke-labs/kube-agents. This job's service account reads the
repository for the check, and the leased pool project's nodes pull
from it. The candidate's scripts need both halves: before
gke-labs/kube-agents#7150 they cannot ask an Artifact Registry
repository, read the images as missing and fail the resolve step
ahead of the summary; before #7265 they find the images here and
still install the chart's images from GHCR.
```

### `MODEL_PROVIDER="$(tr -d '[:space:]' < /etc/eval-model/gate.provider)"`

```text
─── The agent model: the `gate` pair of the eval-model Secret ─────────
The gate's pair, so the candidate is graded on the model the gate
runs, against the record the nightlies build at that model's key.
Mounted at /etc/eval-model from kube-agents-eval-model (namespace
test-pods on build-kube-agents). The mechanism and its reasons are on
pull-kube-agents-smoke-test's block in kube-agents-presubmits.yaml;
this block sets no model, and a switch is one write to the Secret.
```

### `BOSKOSCTL_VERSION="v0.0.0-20260730151943-11fb0c84248b"`

```text
EVAL_TIER is deliberately NOT set, though this run does measure the
full nightly catalog. hack/ci-eval-rc.sh exports it itself, and
exporting it here as well would put the value in two places that a
future change could move apart -- with the job's copy silently
winning. The nightly sets it because it invokes hack/ci-eval-pr.sh
directly and there is no driver to own it.

REQUIRE_CACHE is absent for a different reason: it has no effect on
this path. hack/ci-deploy.sh reads it only in the branch that submits
a Cloud Build, and RC_COMMIT_SHA skips that branch whole. Carrying it
here would look like configuration and be dead.
─── Ensure boskosctl is available (pinned version) ─────────────────────────
Named once, used by both the GCS fast path and the fallback below.
```

### `echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Leasing GCP Project from...`

```text
An unscheduled job cannot sequence itself around the other two, so
the 02:00-vs-08:00 spacing an earlier cron draft relied on to stay
out of ci-kube-agents-eval-nightly's way is gone. What is left is
this lease: all three jobs draw on the same 30-project pool, and a
nomination landing on top of the nightly waits here for a project
rather than colliding with it. It only fails if the pool is still
empty ten minutes later.
```

### `echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Running CI Teardown ==="`

```text
Runs unconditionally, whatever hack/ci-eval-rc.sh exited with --
its header is explicit that teardown is the job config's job and
not the driver's, because this lane borrows the presubmit's lease
pool and a project handed back holding a live install costs the
next run that gets it (gke-labs/kube-agents#1006).

Note this is the CANDIDATE's ci-teardown.sh: the driver leaves the
tree detached at the release candidate and does not restore it, by
design. That is the right script to run, since it is the
candidate's ci-deploy.sh that created what is being torn down.
```

### `run_step ./hack/ci-eval-rc.sh`

```text
THREE steps and not the presubmit's four. hack/ci-eval-rc.sh is a
driver: it resolves the candidate, checks the tree out at it, and
then runs the candidate's own ci-deploy.sh and ci-eval-pr.sh itself.
Invoking either of those here as well would deploy and grade the
checkout before the candidate was ever resolved -- and because
RC_COMMIT_SHA is only set by the driver, ci-deploy.sh would take
its build path and spend ~710s rebuilding images that the
candidate's own RC build already published.

NO `|| true`, and its absence is the gate. It used to sit here and is
where "non-gating" lived: hack/ci-eval-rc.sh preserves the real exit
status rather than swallowing it (`exit "${eval_status}"`, and
`exit "${deploy_status}"` on the deploy path), so suppressing it was
always one visible line in a config rather than something buried in
the script. Dropping that line is the whole behavioural change --
`set -e` at the top now carries the driver's exit status into this
job's status and so into finished.json's `passed`, which is what a
human sees in Deck and on the commit. nightly-pipeline.yml decides
from the summary artifact rather than from either, and consults
`passed` only to contradict a summary that disagrees with it.

A FAILED DEPLOY REDS THIS JOB TOO, which is a widening and is meant:
ci-eval-rc.sh exits with deploy_status when the candidate's images
will not install, and a build that cannot be installed into a clean
leased project is not one to put on staging.

That widening does not conflate a broken lane with a bad release,
because this job's STATUS is not what the promotion reads. The
deploy-failure path writes NOT RUN into rc-eval-summary.md, and NOT
RUN is not a rejection: nightly-pipeline.yml withholds the staging_
tag and then deletes the evalcand_ tag, putting the commit back in
the pool a later nightly draws its candidate from. A red verdict is
what holds a candidate back for good, and only the eval catalog
produces one.

Note that the per-repetition infrastructure classification inside
hack/ci-eval-pr.sh does NOT cover this path -- ci-eval-rc.sh returns
on the deploy failure without ever invoking it. The retry above is
the whole of what keeps a bad lease from costing a candidate.
```

### `if [ ! -f "${ARTIFACTS}/rc-eval-summary.md" ]; then`

```text
Reached only on a green verdict, because `set -e` exits above on a red
one. What it still catches is the opposite failure: a run that exits 0
having measured nothing.

The driver writes rc-eval-summary.md once it has a candidate deployed,
or a deploy failure to report about one -- and NOT before. Its
machinery failures (a resolve failure, a dirty tree, a failed
checkout, the marker refusal on a candidate too old to measure) exit
non-zero ahead of the summary, and now that the step above is
unsuppressed they red this job on their own. What they no longer need
is this check.

What DOES still need it is the driver's other early exit: its three
dormancy and trust gates -- RC_EVAL_ENABLED unset, PULL_NUMBER set,
JOB_TYPE not periodic-or-postsubmit -- which print one skip line and
exit 0. All three are unreachable from this job as configured, which
is exactly why the check stays: unreachable-as-configured is a
property of the config, and the failure it produces is silent. A run
that exits 0 having measured nothing is indistinguishable from a green
candidate, and here that does not merely go unreported -- it promotes
an unmeasured build to staging under a verdict nobody produced.

`set -e` at the top of this script turns the exit below into a red
job, and the EXIT trap still runs cleanup, so the Boskos lease goes
back either way.
```

## post-kube-agents-fleet-reconcile

Shared notes: [s13](README.md#s13)

### `branches:`

```text
On every merge to main that changes the seeded fleet stack: merging
puts nothing on any cluster by itself, and this run is what plants the
change in every pool project (kube-agents docs/ci-pool-projects.md 6.2).
The daily (ci-kube-agents-fleet-reconcile-daily in the periodics file)
catches what this run did not reach; the health bot retires this job's
failure once a later daily at the same fleet tree has.
```

### `max_concurrency: 1`

```text
Two fleet merges close together queue: the second run would otherwise
find every project busy under the first, and the first would be stopped
by main moving under it.
```

### `timeout: 6h`

```text
The same window and budget as the daily (its comment says why).
```

### `spec:`

```text
No extra_refs: a postsubmit's primary ref is gke-labs/kube-agents at the
merged commit, which decoration clones and makes the working directory.
```

### `git remote add origin https://github.com/gke-labs/kube-agents.git`

```text
clonerefs builds the checkout with `git init` and a fetch by URL,
so it has no remote; --stop-when-moved fetches `origin main` by
name and refuses to start without it.
```
