---
# Claude Code loads this rule only beside files matching `paths`; Antigravity uses `trigger` and `description`.
paths:
  - ".github/workflows/**"
  - ".github/buildkitd.toml"
trigger: model_decision
description: "GitHub Actions workflow rules: pinning third-party actions to full commit SHAs, guarding credentialed workflows against forks, hardening pull_request_target workflows, collapsing superseded pull-request runs with a concurrency group, detecting changed files with git rather than the API, pulling Docker Hub images through mirror.gcr.io, capping the Actions cache segment download wait, and what may run on the self-hosted runner pool."
---

# GitHub Actions rules

[`AGENTS.md`](../../AGENTS.md) states the first two rules below under Pull Request Hygiene. This
file holds the format each one takes and the cases exempt from it, and the rules after them,
which `AGENTS.md` does not state.

## Pin GitHub Actions to a full commit SHA

Every third-party `uses:` in `.github/workflows/` must reference a 40-character commit SHA with the
human-readable version in a trailing comment (`uses: actions/checkout@3d3c42e… # v7.0.1`). Mutable
tags (`@v4`, `@main`) are not permitted — a retagged release would silently change what CI runs.
Local reusable workflows (`uses: ./.github/workflows/…`) are exempt. Dependabot updates the SHA and
the comment together.

## Guard automatically-triggered credentialed workflows against forks

A workflow that needs this repository's secrets and starts on its own — `push`, a tag, `schedule`,
`status`, or `workflow_run` — carries `if: github.repository == 'gke-labs/kube-agents'` on every job. A fork
inherits those triggers but none of the secrets, so an unguarded job fails there on every sync and
mails the fork owner. Put the guard on each job rather than trusting the skip to cascade through
`needs`; an `always()` added later removes the implicit `success()` and the job runs anyway.

Two classes need no guard: a workflow reachable only through `workflow_call` is gated by its caller
(`reconcile-environment.yml`, `teardown-environment.yml`), and a `workflow_dispatch`-only one runs only when someone deliberately
starts it (`rc-create-tag.yml`, `deploy-environment.yml`, `rc-tag-validated.yml`,
`e2e-gchat-test.yml`). `docs-deploy.yml` is push-triggered and deliberately unguarded, so a fork
can publish its own Pages site. `merge-gate.yml`'s `gate` job is unguarded too: it runs only on
`merge_group`, which a fork never gets, and a skipped job reports success to a required check, so
a guard that evaluated false on a queue commit would pass every group.

## Collapse superseded pull-request runs with a concurrency group

Every workflow that starts on `pull_request` carries this block at the top level:

```yaml
concurrency:
  group: ${{ github.workflow }}-${{ github.event.pull_request.number || github.run_id }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}
```

A second push to a pull request then cancels the first push's queued and running runs instead of
queueing behind them. The group falls back to the run id, so `push`, `merge_group` and
`workflow_dispatch` runs each sit in a group of their own and are never cancelled or displaced:
GitHub holds one pending run per group and cancels the older one, which on a burst of merges to
`main` would lose the runs in the middle before they started. The cancel flag is an expression
rather than `true` so that the intent reads from the block; the fallback is what makes it safe.
`tests/test_pull_request_concurrency.py` holds the group key, the fallback, the head key below
and the pull-request cancel; it accepts a bare `true` for the cancel flag, since the fallback keeps
that safe too.

A workflow whose `pull_request` trigger also lists `edited` adds the head SHA to the group,
`-${{ github.event.pull_request.head.sha }}`, as `validate-pr-title.yml` and the
`pull_request_target` workflow `risk_classify.yml` do. `edited` does not advance the head and
nothing orders run creation by event, so an `edited` run still carrying the old head can arrive
after the `synchronize` run for the new one; in a group keyed on the number alone it cancels or
displaces that run, and the new head carries no check run under the workflow's name until the
next push or edit. Keyed by head, a run can only supersede runs for its own head.

One workflow drops the middle of a burst of `main` runs on purpose: `docker-publish-gcp.yml`
queues `main` pushes in one group with `cancel-in-progress: false`, so its publishes run one at a
time and the newest waiting run wins. Its runs died together on Cloud Build timeouts when they
overlapped, and nothing pulls the skipped commits' images by SHA. A workflow whose skipped runs
matter keeps the run-id fallback.

## Detect changed files with git, not the API

A `dorny/paths-filter` step on a workflow that starts on `pull_request` sets `token: ""`. With a
token the action lists a pull request's files through the GitHub API, a page at a time, with no
retry around any page, and one failed page reds the check: on 2026-10-14 between 01:33 and 01:42
UTC that call failed in four runs across `a2a-test.yml` and `k8s-operator-test.yml`, two of them
re-run by hand, and in the five thousand pull-request runs of those workflows around them it failed
in none; the flaky-check tracker opened #2984 and #2983 for the two checks. With no token the action
diffs the checked-out merge commit against the base SHA with git, the path it already takes on push
and merge-queue runs, after one depth-one fetch of the base SHA from the server the checkout just
used. `tests/test_paths_filter_uses_git_diff.py` holds the input on every such step.

The checkout before the step stays at its default depth of one. A depth of two would make the base
tip local and spare that fetch, but it changes what a `workflow_dispatch` run on `main` tests: at
depth one the shallow root makes the action see every file as changed and the whole suite runs, at
depth two it sees the tip commit's files alone and a dispatch after a commit outside the filter's
paths tests nothing.

A `pull_request_target` workflow is the exemption: there the action runs in the base branch's
context and refuses an empty token, so it keeps the API path. None uses the action today.

## Pull Docker Hub images through mirror.gcr.io

Docker Hub limits anonymous pulls per source IP, and GitHub-hosted runners share egress IPs, so a
burst of pull requests fails every job that pulls from Docker Hub at once: on 2026-10-09 every
failed image build and every failed GHCR publish that day died on it, most within seconds of
starting. A workflow on a GitHub-hosted runner therefore pulls Docker Hub images through
`mirror.gcr.io`, which serves public Docker Hub images without that limit and takes no credential,
so a fork keeps the same path.

- Every `docker/setup-buildx-action` step takes `buildkitd-config: .github/buildkitd.toml`, which
  mirrors `docker.io` for the builder (a reference the mirror does not hold falls through to
  Docker Hub), and `driver-opts: image=mirror.gcr.io/moby/buildkit:buildx-stable-1`, because the
  action pulls the builder image on the runner's own daemon before the builder exists, so the
  config cannot cover it. Both on every step, whether or not the job builds today: a job's build
  can be a `run:` line, which no check can tell from one that does not. The retry of a
  setup-buildx step, gated on that step's failure, may name the same image on Docker Hub
  (`image=moby/buildkit:buildx-stable-1`), because the mirror's throttle outlasts the pause;
  `docker-build.yml` does.
- A job `container:`, a `services:` image, a `docker://` action, or a `docker run` or
  `docker pull` of a Docker Hub image, names it as `mirror.gcr.io/<repository>` with the same tag
  and digest.
- A tool that pulls a Docker Hub image on the runner's own daemon, under a name the workflow
  doesn't set (for example, kind's default node image; no workflow currently uses one), runs after
  a step that adds `https://mirror.gcr.io` to the daemon's `registry-mirrors` and restarts it. A
  mirror setup that fails restores the daemon's config and warns rather than failing the job. The
  daemon falls through to Docker Hub only when the mirror can't serve the manifest, not when it
  fails a layer, so the tool's step is retried once with the mirror removed.

`tests/test_workflow_pins_and_fork_guards.py` checks the buildx steps, job containers, service
images and `docker://` actions of every workflow against this rule, and that the config file holds
the mirror.

A floating tag resolves to the manifest the mirror last refreshed, which can trail Docker Hub by
days; pin a digest where that matters. `scripts/mirror_images.sh` in
`mirror-third-party-images.yml` is an exception to naming the image on the mirror: it reads each
Docker Hub image from the mirror by digest, and from Docker Hub when the mirror does not serve that
digest. Cloud Build has no
buildkitd mirror config: the smoke's `deploy/docker/cloudbuild-ci.yaml` passes each Dockerfile's
Docker Hub base-image ARGs as `$_DOCKER_HUB_MIRROR/...` (#7033), checked by
`tests/test_cloudbuild_ci_docker_hub_mirror.py`. The publish-side Cloud Build files and literal
`FROM debian:trixie-slim` lines still pull from Docker Hub.

## Cap the Actions cache segment download wait

A workflow with a step that restores an Actions cache sets `SEGMENT_DOWNLOAD_TIMEOUT_MINS: "1"` in
its top-level `env`. `@actions/cache` downloads a cache in segments of 128 MiB and waits up to ten
minutes on each. When GitHub throttles the account's cache egress (`Failed to restore: Egress is
over the account limit`, a 503 from the blob store) the download is refused within seconds, but the
segment timer is cleared only on success, so the refused restore keeps the step alive until the
timer fires. On 2026-10-30 that cost each setup step of `python-tests.yml`'s agent-image job ten
minutes (`Set up the agent image's Python` 13:29:17 to 13:39:18, `Set up Go` 13:39:18 to 13:49:26
in the first attempt of run 41063628607); the tests started twenty minutes into a 35-minute budget
and the job was cancelled in its test step. A miss is not a failure for any of these steps: each
falls through to a cold install. The throttle is account-wide, so every workflow that restores a
cache carries the exposure, not only the one it hit.

The value is a trade-off against a slow but healthy restore: one minute per 128 MiB segment aborts
a download under about 2 MiB/s and turns it into a miss (`Aborting cache download as the download
time exceeded the timeout`). Restores on GitHub-hosted runners run at 20 to 150 MB/s, so a segment
takes seconds. Re-check the value if the toolkit changes its segment size. The variable affects
restores only; saves read `CACHE_UPLOAD_CONCURRENCY` and `CACHE_UPLOAD_CHUNK_SIZE`. It reaches the
`setup-python`, `setup-go` and `setup-node` actions and `actions/cache` alike, because all of them
restore through the same package and read it from the process environment, and `setup-go` caches
unless told `cache: false`. A composite action that runs `actions/cache` as a nested step,
`aquasecurity/trivy-action` and `github/codeql-action/init` here, restores the same way.
`tests/test_cache_segment_timeout.py` finds every workflow with a step on that list and holds the
variable and its ceiling on each; its synthetic cases hold the classification and each wrong value.

## What may run on the self-hosted runner pool

A job with `runs-on: kube-agents-ubuntu-latest` runs on the project's self-hosted pool, not on a
GitHub-hosted runner. [`docs/ownership.md`](../../docs/ownership.md) names who to ask about the
pool. Each job gets a new sandboxed pod. The pod runs as a user that is not root, so `sudo` fails.
It has no Docker daemon, so `container:`, `services:`, `docker` and buildx do not work there. It
reaches DNS and public TCP port 443 and nothing else.

A pull request from a fork runs its jobs on the pool like any other, once a maintainer approves
the run, which the repository requires for every outside contributor. The pod is built for code
that is not trusted: each job gets a sandbox of its own, and the pod is gone when the job ends.
Do not add a step to a pool job that needs a credential stored on the runner.

A job behind a required check runs on the pool only from a roster: the merge queue waits for every
required check, so a pool that is down holds every merge behind such a job.
`tests/test_merge_group_triggers.py` holds the roster and the exact `runs-on` of each job on it, the
pool label in this repository and a GitHub-hosted label in a fork, which has no pool; every other
job in a required-check workflow stays on a GitHub-hosted runner. The roster holds the Python
shards (`test-shard` in `python-tests.yml`), the k8s-api-proxy tests (`test` in
`k8sapiproxy-test.yml`), the A2A module tests (`test` in `a2a-test.yml`) and the operator tests
(`test` in `k8s-operator-test.yml`).

There is no switch: when the pool is down and does not come back soon, open a pull request that
changes the `runs-on` line of each job on the roster to `ubuntu-24.04`. Its own run and its
merge-queue run read the changed workflow, so both use the hosted runner, and a change to
`.github/` alone does not wait for the smoke gate. The roster test accepts the hosted label, so nothing else changes. Three
things do not follow by themselves: an entry already in the merge queue was built on the old
workflow and waits for the pool, so remove it from the queue; an open pull request needs a new
push to get a hosted run, because a re-run reads the old workflow; and a release line that
requires the check needs the same edit. Change the lines back when the pool is back. To take the
shards off the pool for good, also remove the job from the roster and set `PYTHON_TEST_CI_JOBS` in
the `Makefile`, `RUNNER_CORES` in `tests/test_python_test_durations_refresh.py` and
`SHARD_JOB_WORKERS` in `python-test-durations-refresh.yml` to the hosted runner's four cores.

A job goes onto the roster only after a copy of it ran on the pool for pull requests as a check
that is not required: the same steps, no required context, and a watch entry in the flaky-check
sweep, so that the pool's size is set from measured load and the tests that fail or skip only on
the pool are found first. The operator, A2A and k8s-api-proxy test jobs each had such a copy
before they moved.
Three workflows hold copies of one hosted workflow each, with a test of their own in `tests/` and a
header that names the differences from the hosted job: `bench-tests-pool.yml` (`bench-tests` of
`python-tests.yml`), `bus-nats-server-versions-pool.yml` (both jobs of
`bus-nats-server-versions.yml`, with no `sudo` and no cache save) and `codeql-pool.yml` (the Go and
Python legs of `codeql.yml`, with `upload: never` and no write scope, so code scanning keeps one
analysis for each commit and language). A change to a copied job goes into its copy in the same
pull request. A copy writes no cache that a required check restores: it turns the `setup-go` cache
off where it has one, and it restores without a save. `tests/_pool_copy.py` holds helpers for a
copy's test; the bus copy's test uses them. To remove one of
these, delete the workflow, its test and its name in `WATCHED_WORKFLOWS`
(`scripts/notify_flaky_check.py`).
To take any other job on the roster off the pool for good, remove its entry from the roster and
set its `runs-on` to a GitHub-hosted label. For a job that is not on the roster, set its `runs-on`
back to `ubuntu-latest`; nothing else names the pool.

A job on the roster can run on the pool or, in a fork or after a change back, on a hosted runner,
and both write the same Actions cache keys: the pool's image and `ubuntu-24.04` are the same OS
release, which the `setup-go` key carries. That is accepted for the roster's jobs. Pip wheels and
Go modules do not depend on the runner image. The Go build cache does, for the objects that
`-race` builds with the C compiler, and Go keys each of those on the compiler's identity, so
an entry from another compiler is a miss and not a wrong object. The A2A job's own Go cache key
carries no OS release and relies on that. The envtest entry, which the A2A and operator jobs
share, holds downloaded binaries that do not depend on the image. Two jobs on the pool that
give `setup-go` the same Go version and the same `cache-dependency-path` get one key, and the
action saves nothing on a hit, so the job that runs second never caches its own build: the
operator job's path names `hack/gosec/go.sum` as well, which keeps its key apart from the shards'. The one entry that needs more, the
shards' Python toolcache (#10568), is written only from the pool, and its key carries the image's
OS release and the month, so a hosted run never writes it and a new image or Python patch release
gets an entry of its own. A pull request's entry is scoped
to that pull request. A push run on `main` writes its entries in the `main` scope from the pool, and
every pull request restores them; those runs build merged code only.

The two runners also check the repository out under different directories, and a job on a hosted
runner can read what a pool job uploaded. The shards' coverage data holds absolute paths, so
`.coveragerc` maps both directories under `[paths]`; an artifact from a new pool job that holds an
absolute path needs the same care.

A job on the pool that restores an Actions cache keeps the segment cap above, but the restore
speeds that rule quotes were measured on GitHub-hosted runners. The flaky-check sweep still
watches a check that runs on the pool, so a job that a lost runner fails and a re-run passes is
reported against the check; read such a report as a question about the pool first.

## Harden `pull_request_target` workflows

`pull_request_target` runs in the base repository's context with repository secrets and writable
`GITHUB_TOKEN` scopes, and GitHub's repository Actions event rules allow it only on explicitly
allowlisted workflow paths (`auto-enqueue.yml`, `hold-unresolved-threads.yml`, `merge-gate.yml`,
`risk_classify.yml`). Prefer `pull_request` (or `pull_request` + `workflow_run` when only an
artifact hand-off needs write access); adding a new `pull_request_target` workflow requires adding
both a per-workflow repository Actions event rule on GitHub and an allowlist entry in
`tests/test_pull_request_target_workflows.py`.

Every `pull_request_target` workflow must:

- Set `permissions: {}` at the top level and grant minimal scopes per job (`contents: write` and
  `id-token: write` are forbidden).
- Carry `if: github.repository == 'gke-labs/kube-agents'` on every job (even `GITHUB_TOKEN`-only
  jobs), except `merge-gate.yml`'s `merge_group`-only `gate` job.
- Set an explicit `timeout-minutes` (`<= 60`) on every job.
- Check out an explicit `ref: ${{ github.event.repository.default_branch }}` with
  `persist-credentials: false` and never check out or execute pull-request head code; pass event
  payload fields into `run:` steps through `env:`.

`tests/conformance/test_B_write_path.py` (`test_B4_no_pull_request_target_workflow_checks_out_the_pull_request`)
holds the `contents`/`id-token` write ceiling and non-PR checkout `ref:`, and
`tests/test_pull_request_target_workflows.py` holds the workflow allowlist, `permissions: {}`, the
repository guard, `timeout-minutes`, `ref: ${{ github.event.repository.default_branch }}` with
`persist-credentials: false`, and the absence of event/input `${{ ... }}` interpolation in `run:`
steps.
