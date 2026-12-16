# OSS Prow job notes

Reference notes extracted verbatim from the kube-agents Prow job configs in
`GoogleCloudPlatform/oss-test-infra` under `prow/prowjobs/gke-labs/kube-agents/`
(snapshot at commit `dfbce025`).

OSS Prow loads every file under `prow/prowjobs/` into a single `job-config`
Kubernetes ConfigMap capped at 1 MiB. Keeping long explanatory comments out of
the job YAML keeps those files small while preserving operational context,
contracts, and sizing history here.

Each job YAML in the companion change (`GoogleCloudPlatform/oss-test-infra#2843`,
not yet present at `dfbce025`) carries a one-line `# Notes:` pointer to its
matching `#<job-name>` section in [periodics.md](periodics.md),
[presubmits.md](presubmits.md), or [postsubmits.md](postsubmits.md).
Three `# shellcheck source=/dev/null` directives stay in place in
`kube-agents-periodics.yaml` and are omitted here.

These notes are a verbatim snapshot of `dfbce025` and may reflect historical
state (such as pre-merge wiring notes or retired references); `main` and
[docs/ci-pool-projects.md](../ci-pool-projects.md) remain authoritative.
When changing a job's behavior, budget, trigger, or credential contract, update
the matching section here in the follow-up doc PR.

## Job files

| File                           | Doc                              | Jobs |
| ------------------------------ | -------------------------------- | ---- |
| `kube-agents-periodics.yaml`   | [periodics.md](periodics.md)     | 36   |
| `kube-agents-presubmits.yaml`  | [presubmits.md](presubmits.md)   | 7    |
| `kube-agents-postsubmits.yaml` | [postsubmits.md](postsubmits.md) | 2    |

## Shared notes

Comment blocks that appeared identically two or more times across the job files
are stored once below and linked from each job that used them.

### s01

**procps for pkill: cleanup() uses it to reap the heartbeat's** (near `apt-get update && apt-get install -y --no-install-recommends gettext-...`, 31 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e), [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c), [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c), [`ci-kube-agents-eval-nightly-gitlab-next`](periodics.md#ci-kube-agents-eval-nightly-gitlab-next), [`ci-kube-agents-eval-weekly-ghes-next`](periodics.md#ci-kube-agents-eval-weekly-ghes-next), [`ci-kube-agents-eval-weekly-gitlab-ce-next`](periodics.md#ci-kube-agents-eval-weekly-gitlab-ce-next), [`ci-kube-agents-eval-replay-lane`](periodics.md#ci-kube-agents-eval-replay-lane), [`ci-kube-agents-eval-model-rotation-lane1-main-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-a), [`pull-kube-agents-smoke-test`](presubmits.md#pull-kube-agents-smoke-test), [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce), [`pull-kube-agents-smoke-test-alt`](presubmits.md#pull-kube-agents-smoke-test-alt), [`pull-kube-agents-smoke-test-flash`](presubmits.md#pull-kube-agents-smoke-test-flash), [`pull-kube-agents-install-smoke`](presubmits.md#pull-kube-agents-install-smoke), [`post-kube-agents-eval-rc`](postsubmits.md#post-kube-agents-eval-rc)

```text
procps for pkill: cleanup() uses it to reap the heartbeat's
boskosctl child, and its `|| true` would swallow a missing binary.
```

### s02

**One key per ledger-reader App, in the row order of** (near `export EVAL_LEDGER_APP_KEY_FILES="/etc/ledger-app-key/key.pem /etc/le...`, 31 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e), [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-slack`](periodics.md#ci-kube-agents-eval-nightly-slack), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c), [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c), [`ci-kube-agents-eval-nightly-gitlab-next`](periodics.md#ci-kube-agents-eval-nightly-gitlab-next), [`ci-kube-agents-eval-weekly-ghes-next`](periodics.md#ci-kube-agents-eval-weekly-ghes-next), [`ci-kube-agents-eval-weekly-gitlab-ce-next`](periodics.md#ci-kube-agents-eval-weekly-gitlab-ce-next), [`ci-kube-agents-eval-replay-lane`](periodics.md#ci-kube-agents-eval-replay-lane), [`ci-kube-agents-eval-model-rotation-lane1-main-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-a), [`pull-kube-agents-smoke-test`](presubmits.md#pull-kube-agents-smoke-test), [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce), [`pull-kube-agents-smoke-test-alt`](presubmits.md#pull-kube-agents-smoke-test-alt), [`pull-kube-agents-smoke-test-flash`](presubmits.md#pull-kube-agents-smoke-test-flash), [`post-kube-agents-eval-rc`](postsubmits.md#post-kube-agents-eval-rc)

```text
One key per ledger-reader App, in the row order of
hack/eval/ledger-reader-apps.txt (gke-labs/kube-agents#6240): the eval
mints from the leased project's App, ten projects per App, and reads a
project whose key is not here through the first App with a warning. The
first entry is the file above, which step 0 keeps using.
```

### s03

**Boskos Lease, Heartbeat & Cleanup Handler** (near `BOSKOS_SERVER="http://boskos.boskos.svc.cluster.local"`, 31 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e), [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c), [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c), [`ci-kube-agents-eval-nightly-gitlab-next`](periodics.md#ci-kube-agents-eval-nightly-gitlab-next), [`ci-kube-agents-eval-weekly-ghes-next`](periodics.md#ci-kube-agents-eval-weekly-ghes-next), [`ci-kube-agents-eval-weekly-gitlab-ce-next`](periodics.md#ci-kube-agents-eval-weekly-gitlab-ce-next), [`ci-kube-agents-eval-replay-lane`](periodics.md#ci-kube-agents-eval-replay-lane), [`ci-kube-agents-eval-model-rotation-lane1-main-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-a), [`pull-kube-agents-smoke-test`](presubmits.md#pull-kube-agents-smoke-test), [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce), [`pull-kube-agents-smoke-test-alt`](presubmits.md#pull-kube-agents-smoke-test-alt), [`pull-kube-agents-smoke-test-flash`](presubmits.md#pull-kube-agents-smoke-test-flash), [`pull-kube-agents-install-smoke`](presubmits.md#pull-kube-agents-install-smoke), [`post-kube-agents-eval-rc`](postsubmits.md#post-kube-agents-eval-rc)

```text
─── Boskos Lease, Heartbeat & Cleanup Handler ──────────────────────────────
```

### s04

**The bench verifier reads back the GitHub ledger issue the run** (near `export BENCH_GITHUB_TOKEN="$(cat /etc/bench-github-token/BENCH_GITHUB...`, 30 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e), [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c), [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c), [`ci-kube-agents-eval-nightly-gitlab-next`](periodics.md#ci-kube-agents-eval-nightly-gitlab-next), [`ci-kube-agents-eval-weekly-ghes-next`](periodics.md#ci-kube-agents-eval-weekly-ghes-next), [`ci-kube-agents-eval-weekly-gitlab-ce-next`](periodics.md#ci-kube-agents-eval-weekly-gitlab-ce-next), [`ci-kube-agents-eval-replay-lane`](periodics.md#ci-kube-agents-eval-replay-lane), [`ci-kube-agents-eval-model-rotation-lane1-main-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-a), [`pull-kube-agents-smoke-test`](presubmits.md#pull-kube-agents-smoke-test), [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce), [`pull-kube-agents-smoke-test-alt`](presubmits.md#pull-kube-agents-smoke-test-alt), [`pull-kube-agents-smoke-test-flash`](presubmits.md#pull-kube-agents-smoke-test-flash), [`post-kube-agents-eval-rc`](postsubmits.md#post-kube-agents-eval-rc)

```text
The bench verifier reads back the GitHub ledger issue the run
published and grades its contents; ledger_issue_contains has no
other credential source, and the *-infra repos are private.
```

### s05

**hack/ci-eval-pr.sh mints a 1-hour installation token per** (near `export EVAL_LEDGER_APP_KEY_FILE="/etc/ledger-app-key/key.pem"`, 30 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e), [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c), [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c), [`ci-kube-agents-eval-nightly-gitlab-next`](periodics.md#ci-kube-agents-eval-nightly-gitlab-next), [`ci-kube-agents-eval-weekly-ghes-next`](periodics.md#ci-kube-agents-eval-weekly-ghes-next), [`ci-kube-agents-eval-weekly-gitlab-ce-next`](periodics.md#ci-kube-agents-eval-weekly-gitlab-ce-next), [`ci-kube-agents-eval-replay-lane`](periodics.md#ci-kube-agents-eval-replay-lane), [`ci-kube-agents-eval-model-rotation-lane1-main-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-a), [`pull-kube-agents-smoke-test`](presubmits.md#pull-kube-agents-smoke-test), [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce), [`pull-kube-agents-smoke-test-alt`](presubmits.md#pull-kube-agents-smoke-test-alt), [`pull-kube-agents-smoke-test-flash`](presubmits.md#pull-kube-agents-smoke-test-flash), [`post-kube-agents-eval-rc`](postsubmits.md#post-kube-agents-eval-rc)

```text
hack/ci-eval-pr.sh mints a 1-hour installation token per
devops-bench invocation and overwrites BENCH_GITHUB_TOKEN with it.
The reader Apps are scoped to the *-infra repos, ten projects each; the
first is App 4739812, and the mint is narrowed to reads.
gke-labs/kube-agents#994, #6240.
```

### s06

**Turns on the in-cluster token minter, which is what lets the agent** (near `export EVAL_GITHUB_APP_ID="4675512"`, 30 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e), [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c), [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c), [`ci-kube-agents-eval-nightly-gitlab-next`](periodics.md#ci-kube-agents-eval-nightly-gitlab-next), [`ci-kube-agents-eval-weekly-ghes-next`](periodics.md#ci-kube-agents-eval-weekly-ghes-next), [`ci-kube-agents-eval-weekly-gitlab-ce-next`](periodics.md#ci-kube-agents-eval-weekly-gitlab-ce-next), [`ci-kube-agents-eval-replay-lane`](periodics.md#ci-kube-agents-eval-replay-lane), [`ci-kube-agents-eval-model-rotation-lane1-main-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-a), [`pull-kube-agents-smoke-test`](presubmits.md#pull-kube-agents-smoke-test), [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce), [`pull-kube-agents-smoke-test-alt`](presubmits.md#pull-kube-agents-smoke-test-alt), [`pull-kube-agents-smoke-test-flash`](presubmits.md#pull-kube-agents-smoke-test-flash), [`post-kube-agents-eval-rc`](postsubmits.md#post-kube-agents-eval-rc)

```text
Turns on the in-cluster token minter, which is what lets the agent
write that issue. An App ID is an identifier, not a credential:
minting requires signing a JWT with the App's private key, which
is non-exportable inside each pool project's Cloud KMS. What bounds
where a run can write is the App's installation list -- the
*-infra repos, repository_selection: selected -- not this value,
which gke-labs/kube-agents already publishes.
```

### s07

**Ensure boskosctl is available (pinned version)** (near `BOSKOSCTL_VERSION="v0.0.0-20260730151943-11fb0c84248b"`, 30 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e), [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c), [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c), [`ci-kube-agents-eval-nightly-gitlab-next`](periodics.md#ci-kube-agents-eval-nightly-gitlab-next), [`ci-kube-agents-eval-weekly-ghes-next`](periodics.md#ci-kube-agents-eval-weekly-ghes-next), [`ci-kube-agents-eval-weekly-gitlab-ce-next`](periodics.md#ci-kube-agents-eval-weekly-gitlab-ce-next), [`ci-kube-agents-eval-replay-lane`](periodics.md#ci-kube-agents-eval-replay-lane), [`ci-kube-agents-eval-model-rotation-lane1-main-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-a), [`pull-kube-agents-smoke-test`](presubmits.md#pull-kube-agents-smoke-test), [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce), [`pull-kube-agents-smoke-test-alt`](presubmits.md#pull-kube-agents-smoke-test-alt), [`pull-kube-agents-smoke-test-flash`](presubmits.md#pull-kube-agents-smoke-test-flash), [`post-kube-agents-eval-rc`](postsubmits.md#post-kube-agents-eval-rc)

```text
─── Ensure boskosctl is available (pinned version) ─────────────────────────
Named once, used by both the GCS fast path and the fallback below.
```

### s08

**Prefer a binary staged in a bucket we own. gke-labs/kube-agents#943** (near `if gsutil -q cp "gs://kube-agents-prow/tools/boskosctl-${BOSKOSCTL_VE...`, 30 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e), [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c), [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c), [`ci-kube-agents-eval-nightly-gitlab-next`](periodics.md#ci-kube-agents-eval-nightly-gitlab-next), [`ci-kube-agents-eval-weekly-ghes-next`](periodics.md#ci-kube-agents-eval-weekly-ghes-next), [`ci-kube-agents-eval-weekly-gitlab-ce-next`](periodics.md#ci-kube-agents-eval-weekly-gitlab-ce-next), [`ci-kube-agents-eval-replay-lane`](periodics.md#ci-kube-agents-eval-replay-lane), [`ci-kube-agents-eval-model-rotation-lane1-main-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-a), [`pull-kube-agents-smoke-test`](presubmits.md#pull-kube-agents-smoke-test), [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce), [`pull-kube-agents-smoke-test-alt`](presubmits.md#pull-kube-agents-smoke-test-alt), [`pull-kube-agents-smoke-test-flash`](presubmits.md#pull-kube-agents-smoke-test-flash), [`post-kube-agents-eval-rc`](postsubmits.md#post-kube-agents-eval-rc)

```text
Prefer a binary staged in a bucket we own. gke-labs/kube-agents#943
died here: proxy.golang.org answered INTERNAL_ERROR and the job
exited before it had leased a project, so no task ran at all and
there was nothing for a rerun to repeat. A pinned binary does not
need the public module proxy on the critical path of every run.

NOTE: gs://kube-agents-prow/tools/boskosctl-* does not exist yet.
Until somebody stages it, this copy always misses and the fallback
is the real path -- which is why the fallback is retried.
```

### s09

**Marks "teardown has begun" for the heartbeat's abort fallback. Its** (near `TEARDOWN_DIR="$(mktemp -d)"`, 30 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e), [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c), [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c), [`ci-kube-agents-eval-nightly-gitlab-next`](periodics.md#ci-kube-agents-eval-nightly-gitlab-next), [`ci-kube-agents-eval-weekly-ghes-next`](periodics.md#ci-kube-agents-eval-weekly-ghes-next), [`ci-kube-agents-eval-weekly-gitlab-ce-next`](periodics.md#ci-kube-agents-eval-weekly-gitlab-ce-next), [`ci-kube-agents-eval-replay-lane`](periodics.md#ci-kube-agents-eval-replay-lane), [`ci-kube-agents-eval-model-rotation-lane1-main-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-a), [`pull-kube-agents-smoke-test`](presubmits.md#pull-kube-agents-smoke-test), [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce), [`pull-kube-agents-smoke-test-alt`](presubmits.md#pull-kube-agents-smoke-test-alt), [`pull-kube-agents-smoke-test-flash`](presubmits.md#pull-kube-agents-smoke-test-flash), [`post-kube-agents-eval-rc`](postsubmits.md#post-kube-agents-eval-rc)

```text
Marks "teardown has begun" for the heartbeat's abort fallback. Its
directory is created fresh by mktemp -d, so the sentinel provably
does not exist until cleanup() creates it -- a fixed path could be
left behind by an earlier run and would silence the abort for the
whole job.
```

### s10

**Before the kills, and this ordering is the point. If the** (near `touch "${TEARDOWN_SENTINEL}"`, 30 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e), [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c), [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c), [`ci-kube-agents-eval-nightly-gitlab-next`](periodics.md#ci-kube-agents-eval-nightly-gitlab-next), [`ci-kube-agents-eval-weekly-ghes-next`](periodics.md#ci-kube-agents-eval-weekly-ghes-next), [`ci-kube-agents-eval-weekly-gitlab-ce-next`](periodics.md#ci-kube-agents-eval-weekly-gitlab-ce-next), [`ci-kube-agents-eval-replay-lane`](periodics.md#ci-kube-agents-eval-replay-lane), [`ci-kube-agents-eval-model-rotation-lane1-main-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-a), [`pull-kube-agents-smoke-test`](presubmits.md#pull-kube-agents-smoke-test), [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce), [`pull-kube-agents-smoke-test-alt`](presubmits.md#pull-kube-agents-smoke-test-alt), [`pull-kube-agents-smoke-test-flash`](presubmits.md#pull-kube-agents-smoke-test-flash), [`post-kube-agents-eval-rc`](postsubmits.md#post-kube-agents-eval-rc)

```text
Before the kills, and this ordering is the point. If the
heartbeat exhausts its retries in the window between `trap -`
above and the subshell actually dying, its `kill -TERM $$`
fallback lands with no handler installed and terminates this
script mid-teardown -- before ci-teardown.sh finishes and before
the Boskos release, leaking GKE resources into a project the next
lease hands straight to somebody else. The sentinel silences the
fallback for an expiry during intentional teardown only; a
heartbeat that dies mid-eval still aborts the run.
```

### s11

**boskosctl is a child of the subshell, not the subshell itself:** (near `pkill -P "${HEARTBEAT_PID:-0}" 2>/dev/null || true`, 30 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e), [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c), [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c), [`ci-kube-agents-eval-nightly-gitlab-next`](periodics.md#ci-kube-agents-eval-nightly-gitlab-next), [`ci-kube-agents-eval-weekly-ghes-next`](periodics.md#ci-kube-agents-eval-weekly-ghes-next), [`ci-kube-agents-eval-weekly-gitlab-ce-next`](periodics.md#ci-kube-agents-eval-weekly-gitlab-ce-next), [`ci-kube-agents-eval-replay-lane`](periodics.md#ci-kube-agents-eval-replay-lane), [`ci-kube-agents-eval-model-rotation-lane1-main-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-a), [`pull-kube-agents-smoke-test`](presubmits.md#pull-kube-agents-smoke-test), [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce), [`pull-kube-agents-smoke-test-alt`](presubmits.md#pull-kube-agents-smoke-test-alt), [`pull-kube-agents-smoke-test-flash`](presubmits.md#pull-kube-agents-smoke-test-flash), [`post-kube-agents-eval-rc`](postsubmits.md#post-kube-agents-eval-rc)

```text
boskosctl is a child of the subshell, not the subshell itself:
the subshell body is a compound command, so bash does not
exec-optimise it away. Killing only ${HEARTBEAT_PID} orphans a
heartbeat that keeps beating a resource this cleanup is about to
release, and Boskos answers 401 Unauthorized on the owner
mismatch -- nine of them, matching --retries=8. That reads like a
credential problem next to a Boskos release and is not one.
```

### s12

**Clean up any leftover state if a previous job was hard-killed** (near `run_step ./hack/ci-teardown.sh || true`, 30 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e), [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c), [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c), [`ci-kube-agents-eval-nightly-gitlab-next`](periodics.md#ci-kube-agents-eval-nightly-gitlab-next), [`ci-kube-agents-eval-weekly-ghes-next`](periodics.md#ci-kube-agents-eval-weekly-ghes-next), [`ci-kube-agents-eval-weekly-gitlab-ce-next`](periodics.md#ci-kube-agents-eval-weekly-gitlab-ce-next), [`ci-kube-agents-eval-replay-lane`](periodics.md#ci-kube-agents-eval-replay-lane), [`ci-kube-agents-eval-model-rotation-lane1-main-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-a), [`pull-kube-agents-smoke-test`](presubmits.md#pull-kube-agents-smoke-test), [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce), [`pull-kube-agents-smoke-test-alt`](presubmits.md#pull-kube-agents-smoke-test-alt), [`pull-kube-agents-smoke-test-flash`](presubmits.md#pull-kube-agents-smoke-test-flash), [`post-kube-agents-eval-rc`](postsubmits.md#post-kube-agents-eval-rc)

```text
Clean up any leftover state if a previous job was hard-killed
```

### s13

**kube-agents' own installer: one pinned version, checked against a pinned** (near `bash ./hack/install-opentofu.sh`, 26 occurrences)

Used by: [`ci-kube-agents-fleet-reconcile-daily`](periodics.md#ci-kube-agents-fleet-reconcile-daily), [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e), [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-slack`](periodics.md#ci-kube-agents-eval-nightly-slack), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c), [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c), [`ci-kube-agents-eval-nightly-gitlab-next`](periodics.md#ci-kube-agents-eval-nightly-gitlab-next), [`ci-kube-agents-eval-weekly-ghes-next`](periodics.md#ci-kube-agents-eval-weekly-ghes-next), [`ci-kube-agents-eval-weekly-gitlab-ce-next`](periodics.md#ci-kube-agents-eval-weekly-gitlab-ce-next), [`ci-kube-agents-eval-replay-lane`](periodics.md#ci-kube-agents-eval-replay-lane), [`ci-kube-agents-eval-model-rotation-lane1-main-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-a), [`post-kube-agents-fleet-reconcile`](postsubmits.md#post-kube-agents-fleet-reconcile)

```text
kube-agents' own installer: one pinned version, checked against a pinned
sha256, no third-party script (gke-labs/kube-agents#8667).
```

### s14

**Every step runs in the background and is waited on, because bash** (near `run_step() { "$@" & STEP_PID=$!; wait "${STEP_PID}"; }`, 24 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e), [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c), [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c), [`ci-kube-agents-eval-nightly-gitlab-next`](periodics.md#ci-kube-agents-eval-nightly-gitlab-next), [`ci-kube-agents-eval-weekly-ghes-next`](periodics.md#ci-kube-agents-eval-weekly-ghes-next), [`ci-kube-agents-eval-weekly-gitlab-ce-next`](periodics.md#ci-kube-agents-eval-weekly-gitlab-ce-next), [`ci-kube-agents-eval-replay-lane`](periodics.md#ci-kube-agents-eval-replay-lane), [`ci-kube-agents-eval-model-rotation-lane1-main-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-a), [`post-kube-agents-eval-rc`](postsubmits.md#post-kube-agents-eval-rc)

```text
Every step runs in the background and is waited on, because bash
defers a trapped signal until the *foreground* command completes.
Run in the foreground, a heartbeat failure mid-eval would sit
pending for the rest of the multi-hour step -- long past the 5m
Boskos reaper window, so a concurrent run could lease the same
project -- and if the step then exited 0, cleanup would capture
rc=0 and the job would go green having never run the eval. `wait`
is interruptible, so the trap fires immediately and cleanup sees
143.

Signalling the process group (kill -TERM 0) also interrupts
promptly, but prow's entrypoint starts the job without Setpgid
(sigs.k8s.io/prow pkg/entrypoint/run.go), so the group includes the
entrypoint itself: it would mark the job aborted and SIGKILL this
script once grace_period expires, cutting teardown and the Boskos
release short. This form does not depend on that topology.
```

### s15

**Logs and artifacts go to a bucket kube-agents owns, NOT the cluster** (near `gcs_configuration:`, 19 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e), [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c), [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c), [`ci-kube-agents-eval-replay-lane`](periodics.md#ci-kube-agents-eval-replay-lane)

```text
Logs and artifacts go to a bucket kube-agents owns, NOT the cluster
default gs://kube-agents-prow (prow/oss/config.yaml, build-kube-agents).
This job runs as eval-baseline-recorder (see serviceAccountName below),
and that identity has no write on kube-agents-prow, which the oss-prow
team owns: night one died in initupload with a 403 on
storage.objects.create before the test container ever started (build
2099649477534027776). Rather than ask for a grant on a bucket that is
not ours, the nightly uploads to one that is. Granted on it: this job's
identity and crier (oss-prow@oss-prow) as objectAdmin; Deck
(oss-prow-public-deck@oss-prow) and the ci-health collector
(github-actions@kube-agents-prow) as objectViewer. Only the bucket is
overridden: path_strategy and Workload Identity credentials come from
the cluster default, which Prow merges under a job-level override field
by field.
```

### s16

**NOT prowjob-default-sa, which the presubmit runs as. The read/write** (near `serviceAccountName: eval-baseline-recorder`, 18 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e), [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c), [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c)

```text
NOT prowjob-default-sa, which the presubmit runs as. The read/write
split on the evidence bucket -- this job appends, a pull request only
reads -- is expressible only across two identities, because one account
cannot both hold and be denied objectCreator (docs/designs/eval-scorer.md,
"Two conditions that guard depends on", in gke-labs/kube-agents). The KSA
test-pods/eval-baseline-recorder and its Workload Identity binding to
eval-baseline-recorder@kube-agents-prow.iam.gserviceaccount.com are
prerequisites of this file: without them this pod does not schedule.
```

### s17

**00:00 UTC (8 PM EDT / 7 PM EST; 5 PM / 4 PM Pacific): after the working** (near `cron: "0 0 * * *"`, 16 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e), [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c), [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c)

```text
00:00 UTC (8 PM EDT / 7 PM EST; 5 PM / 4 PM Pacific): after the working
day's presubmit herd in the team's Eastern time zone, so the nightly's
model-quota draw rarely contends with pull requests, and the night is
over before the next morning's 11 AM ET digest reports it. The herd can
still hold the pool at this hour (34 smoke runs did on 2026-11-11,
gke-labs/kube-agents#5472), so the acquire below waits up to 90m of this
part's own timeout for a project.
ci-kube-agents-pool-pressure above fires at :23 and leases nothing from
Boskos, so the two never contend.
```

### s18

**A slow nightly must skip the next tick, not stack a second lease and a** (near `max_concurrency: 1`, 16 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e), [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c), [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c)

```text
A slow nightly must skip the next tick, not stack a second lease and a
second full provisioning behind it.
```

### s19

**The abort fallback fires only while the eval is still running. Once** (near `( "${BOSKOSCTL[@]}" heartbeat --resource "${RESOURCE}" --period=30s -...`, 14 occurrences)

Used by: [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c), [`ci-kube-agents-eval-model-rotation-lane1-main-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-a), [`pull-kube-agents-smoke-test`](presubmits.md#pull-kube-agents-smoke-test), [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce), [`pull-kube-agents-smoke-test-alt`](presubmits.md#pull-kube-agents-smoke-test-alt), [`pull-kube-agents-smoke-test-flash`](presubmits.md#pull-kube-agents-smoke-test-flash), [`post-kube-agents-eval-rc`](postsubmits.md#post-kube-agents-eval-rc)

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
timeout is 360m, so a heartbeat that stops before then means the
project is about to be taken away, whatever its exit status says.
```

### s20

**The agent model: the 'nightly' pair of the eval-model Secret** (near `MODEL_PROVIDER="$(tr -d '[:space:]' < /etc/eval-model/nightly.provider)"`, 13 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e), [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c), [`ci-kube-agents-eval-nightly-gitlab-next`](periodics.md#ci-kube-agents-eval-nightly-gitlab-next), [`ci-kube-agents-eval-weekly-ghes-next`](periodics.md#ci-kube-agents-eval-weekly-ghes-next), [`ci-kube-agents-eval-weekly-gitlab-ce-next`](periodics.md#ci-kube-agents-eval-weekly-gitlab-ce-next)

```text
─── The agent model: the `nightly` pair of the eval-model Secret ─────────
The nightlies' pair, which every nightly and weekly periodic reads;
the gate's record is built from these runs, so `gate.name` must name
the same model or rung 6 compares nothing.
Mounted at /etc/eval-model from kube-agents-eval-model (namespace
test-pods on build-kube-agents). The mechanism and its reasons are on
pull-kube-agents-smoke-test's block in kube-agents-presubmits.yaml;
this block sets no model, and a switch is one write to the Secret.
```

### s21

**The abort fallback fires only while the eval is still running. Once** (near `( "${BOSKOSCTL[@]}" heartbeat --resource "${RESOURCE}" --period=30s -...`, 10 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e), [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e)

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
timeout is 840m, so a heartbeat that stops before then means the
project is about to be taken away, whatever its exit status says.
```

### s22

**No TestGrid tab on purpose: the team reads this run through the eval** (near `testgrid-create-test-group: "false"`, 8 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e), [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c)

```text
No TestGrid tab on purpose: the team reads this run through the eval
dashboard (gke-labs/kube-agents#1335) rather than a second UI, so the
googleoss-kube-agents dashboard keeps only the pool-pressure tab.
```

### s23

**The tier switch: hack/ci-eval-pr.sh appends its NIGHTLY_TASKS array** (near `export EVAL_TIER="nightly"`, 8 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e), [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c)

```text
The tier switch: hack/ci-eval-pr.sh appends its NIGHTLY_TASKS array
to the presubmit matrix on this value and refuses anything it does
not recognise. This export is the whole difference between this job
and the presubmit's eval step.
```

### s24

**90m, not the presubmit's 10m: the eight nightly parts lease together at** (near `RESOURCE="$("${BOSKOSCTL[@]}" acquire --type="${BOSKOS_RESOURCE_TYPE}" \`, 8 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e), [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c)

```text
90m, not the presubmit's 10m: the eight nightly parts lease together at
00:00 UTC against a pool the presubmit herd may have filled, and the
wait comes out of this part's own timeout (gke-labs/kube-agents#5472).
```

### s25

**No TestGrid tab on purpose: this run's record is front-door-ab/report.md** (near `testgrid-create-test-group: "false"`, 8 occurrences)

Used by: [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c)

```text
No TestGrid tab on purpose: this run's record is front-door-ab/report.md
in its artifacts, and the googleoss-kube-agents dashboard keeps only the
pool-pressure tab.
```

### s26

**The tier switch: hack/ci-eval-pr.sh appends its NIGHTLY_TASKS array** (near `export EVAL_TIER="nightly"`, 8 occurrences)

Used by: [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c)

```text
The tier switch: hack/ci-eval-pr.sh appends its NIGHTLY_TASKS array
to the presubmit matrix on this value and refuses anything it does
not recognise.
```

### s27

**spec.mode next** (near `export EVAL_MODE_NEXT="1"`, 8 occurrences)

Used by: [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c)

```text
─── spec.mode next ─────────────────────────────────────────────────
hack/ci-deploy.sh flips the install to spec.mode next after the
today-mode install has passed its own gates, and hack/ci-eval-pr.sh
runs the matrix through the gateway's inject door, less
hack/eval/inject-lane-exclusions.txt. With the session front door
the lines this job appends file under next-session, so they reach
neither today's window nor the platform nightlies' next window.
```

### s28

**The agent model: the 'nightly' pair of the eval-model Secret** (near `MODEL_PROVIDER="$(tr -d '[:space:]' < /etc/eval-model/nightly.provider)"`, 8 occurrences)

Used by: [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c)

```text
─── The agent model: the `nightly` pair of the eval-model Secret ─────────
The nightlies' pair, which every nightly and weekly periodic reads,
so this run and the platform run it is compared with use one model.
Mounted at /etc/eval-model from kube-agents-eval-model (namespace
test-pods on build-kube-agents). The mechanism and its reasons are on
pull-kube-agents-smoke-test's block in kube-agents-presubmits.yaml;
this block sets no model, and a switch is one write to the Secret.
```

### s29

**The front door this run deploys and grades: the default session, at** (near `export EVAL_FRONT_DOOR="session"`, 8 occurrences)

Used by: [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c)

```text
The front door this run deploys and grades: the default session, at
the session cap an install ships with (hack/ci-deploy.sh). With
shipped the deploy sets no maxSessions, so what the parallelism
comment below says of that sizing does not hold on this job.
```

### s30

**Baseline evidence store: ARMED** (near `export EVAL_BASELINE_STORE="gs://kube-agents-evals-bench/evidence"`, 8 occurrences)

Used by: [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c)

```text
─── Baseline evidence store: ARMED ──────────────────────────────────
The bucket, the eval-baseline-recorder identity this job runs as,
and the grants on both are prerequisites -- docs/designs/
eval-scorer.md, "Provisioning it", in gke-labs/kube-agents. The
contract from hack/ci-eval-pr.sh's EVAL_BASELINE_STORE comment:
turning the store on is TWO Prow exports, not one. This nightly
holds objectViewer AND objectCreator on the bucket (it appends one
immutable object per case per night); the presubmit exports the
SAME variable with objectViewer only (it reads). Forgetting the
presubmit half is silent -- it keeps reading the empty checked-in
directory and reports a legitimate green with the rate-based rungs
inert. baseline-append.jsonl still rides as an artifact.

EVAL_REPETITIONS stays at the script's default 3, the count of the
platform job this run is compared with.
```

### s31

**90m, not the presubmit's 10m: the nightly parts lease together at** (near `RESOURCE="$("${BOSKOSCTL[@]}" acquire --type="${BOSKOS_RESOURCE_TYPE}" \`, 8 occurrences)

Used by: [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c)

```text
90m, not the presubmit's 10m: the nightly parts lease together at
00:00 UTC against a pool the presubmit herd may have filled, and the
wait comes out of this part's own timeout (gke-labs/kube-agents#5472).
```

### s32

**A Rerun pressed while the night's run is still going must queue, not** (near `max_concurrency: 1`, 8 occurrences)

Used by: [`ci-kube-agents-eval-model-rotation-lane1-main-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-a), [`ci-kube-agents-eval-model-rotation-lane1-main-b`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-b), [`ci-kube-agents-eval-model-rotation-lane1-main-c`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-c), [`ci-kube-agents-eval-model-rotation-lane1-main-d`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-d), [`ci-kube-agents-eval-model-rotation-lane1-main-e`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-e), [`ci-kube-agents-eval-model-rotation-lane1-writers-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-writers-a), [`ci-kube-agents-eval-model-rotation-lane1-writers-b`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-writers-b), [`ci-kube-agents-eval-model-rotation-lane1-writers-c`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-writers-c)

```text
A Rerun pressed while the night's run is still going must queue, not
stack a second lease and a second full provisioning behind the first.
```

### s33

**The main nightly's parts took 3 h 09 min to 5 h 08 min at three runs a** (near `timeout: 360m`, 8 occurrences)

Used by: [`ci-kube-agents-eval-model-rotation-lane1-main-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-a), [`ci-kube-agents-eval-model-rotation-lane1-main-b`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-b), [`ci-kube-agents-eval-model-rotation-lane1-main-c`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-c), [`ci-kube-agents-eval-model-rotation-lane1-main-d`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-d), [`ci-kube-agents-eval-model-rotation-lane1-main-e`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-e), [`ci-kube-agents-eval-model-rotation-lane1-writers-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-writers-a), [`ci-kube-agents-eval-model-rotation-lane1-writers-b`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-writers-b), [`ci-kube-agents-eval-model-rotation-lane1-writers-c`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-writers-c)

```text
The main nightly's parts took 3 h 09 min to 5 h 08 min at three runs a
case (11-27 to 11-30). Each part here also builds, deploys and tears
down (45 to 60 min with the lease tries); the cases at one run take
about a third of theirs, and about 2.1 times that at high effort
(measured once, one model): about 3 h 50 min to 4 h 10 min for the
longest part, inside this limit. All of these times come from hosted
models. No part has been timed on the inference servers: a night
there runs its own count of cases at once (rotation.endpoints), and
a part may reach this limit with some of its cases not run.
```

### s34

**Logs and artifacts go to the bucket kube-agents owns for the runs of** (near `gcs_configuration:`, 8 occurrences)

Used by: [`ci-kube-agents-eval-model-rotation-lane1-main-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-a), [`ci-kube-agents-eval-model-rotation-lane1-main-b`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-b), [`ci-kube-agents-eval-model-rotation-lane1-main-c`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-c), [`ci-kube-agents-eval-model-rotation-lane1-main-d`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-d), [`ci-kube-agents-eval-model-rotation-lane1-main-e`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-e), [`ci-kube-agents-eval-model-rotation-lane1-writers-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-writers-a), [`ci-kube-agents-eval-model-rotation-lane1-writers-b`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-writers-b), [`ci-kube-agents-eval-model-rotation-lane1-writers-c`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-writers-c)

```text
Logs and artifacts go to the bucket kube-agents owns for the runs of
prowjob-default-sa, as post-kube-agents-eval-rc's do; the reasons and
the grants are on pull-kube-agents-smoke-test in
kube-agents-presubmits.yaml.
```

### s35

**No TestGrid tab: this job's record is its result files, stored in** (near `testgrid-create-test-group: "false"`, 8 occurrences)

Used by: [`ci-kube-agents-eval-model-rotation-lane1-main-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-a), [`ci-kube-agents-eval-model-rotation-lane1-main-b`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-b), [`ci-kube-agents-eval-model-rotation-lane1-main-c`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-c), [`ci-kube-agents-eval-model-rotation-lane1-main-d`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-d), [`ci-kube-agents-eval-model-rotation-lane1-main-e`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-e), [`ci-kube-agents-eval-model-rotation-lane1-writers-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-writers-a), [`ci-kube-agents-eval-model-rotation-lane1-writers-b`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-writers-b), [`ci-kube-agents-eval-model-rotation-lane1-writers-c`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-writers-c)

```text
No TestGrid tab: this job's record is its result files, stored in
the log bucket under this job's name.
```

### s36

**prowjob-default-sa, which the pre-merge jobs and** (near `serviceAccountName: prowjob-default-sa`, 8 occurrences)

Used by: [`ci-kube-agents-eval-model-rotation-lane1-main-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-a), [`ci-kube-agents-eval-model-rotation-lane1-main-b`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-b), [`ci-kube-agents-eval-model-rotation-lane1-main-c`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-c), [`ci-kube-agents-eval-model-rotation-lane1-main-d`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-d), [`ci-kube-agents-eval-model-rotation-lane1-main-e`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-e), [`ci-kube-agents-eval-model-rotation-lane1-writers-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-writers-a), [`ci-kube-agents-eval-model-rotation-lane1-writers-b`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-writers-b), [`ci-kube-agents-eval-model-rotation-lane1-writers-c`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-writers-c)

```text
prowjob-default-sa, which the pre-merge jobs and
post-kube-agents-eval-rc run as: it holds objectViewer only on the
evidence bucket, so this job cannot append to the store even if the
script's two opt-outs were edited away.
```

### s37

**The presubmit's 360m budget, for a bigger matrix. Priced from the** (near `timeout: 840m`, 7 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e)

```text
The presubmit's 360m budget, for a bigger matrix. Priced from the
NIGHTLY_TASKS comment in hack/ci-eval-pr.sh as of 2026-09-10: the
eighteen presubmit tasks are ~211min SERIAL (the twenty-task ~317min
of build 2094442155576659968 less the ~106min #1218 moved out), and
the eight nightly-only entries add ~321-341min (five recast cases
~190min, the two tofu incumbents ~106min, knowledge-grounding
~25-45min): twenty-six tasks, ~532-552min serial at three repetitions.
The presubmit's parallel runs on 2026-09-10 realised ~1.15x at
EVAL_TASK_PARALLELISM=4 (177-217min whole-job for the ~211min-serial
matrix) under the daytime herd's model-quota contention; at that rate
the nightly projects to ~470-490min, which 360m would truncate most
nights. 480m fits with margin, and this job is non-gating, so a long
night costs a lease and nothing else (gke-labs/kube-agents#1491). The
nightly also runs at EVAL_TASK_PARALLELISM=8 (exported below): it is
alone on the quota at this hour. Measured over the first six nights
(2026-09-16..21, gke-labs/kube-agents#1491): the matrix grew to 41
cases / 123 units and spent 1734-2693 serial minutes a night; at
parallelism 6 the fan-out realised 5.4-5.8x, so three of six nights ran
to this deadline and recorded nothing. At 8 the worst night so far fits
in ~6h; the budget stays 480m. Back to 6 under spec.mode next (see the
export below).
720m -> 840m for the gemini-4-argon window (oss-test-infra#2758): the first
Argon night (2026-10-29) cut main-a at 720m with 252 of 255 units done,
~750m needed, and main-b took 550m. A run cut at 840m ends by 14:06 UTC;
the ci-health digest moves to 11 AM Toronto to stay after that, and the
dashboard's running window to 14h30m (gke-labs/kube-agents#4238).
Before that, 480m -> 720m with the model change gke-labs/kube-agents#3384 sized for: the
whole main part on that model at parallelism 8 replays to a median
of 426min and a maximum of 528min over the nine nights
10-08..16. Split into two halves on two leased projects (option C
there), the same replay puts each half at a ~219min median and a
~305min maximum. Each half keeps 720m all the same: that replay is
today-mode at parallelism 8, and the first spec.mode next night (build
2113782591592075264, the whole main part at parallelism 6, 23min of it
the next-mode deploy) ran to 720m with about 20 cases finished. A run
cut at 720m still ends by 12:00 UTC, before the 15:00 UTC digest (11 AM Toronto; gke-labs/kube-agents#4238).
```

### s38

**Wider fan-out than the presubmit's 4: the nightly runs alone on the** (near `export EVAL_TASK_PARALLELISM="6"`, 6 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e)

```text
Wider fan-out than the presubmit's 4: the nightly runs alone on the
model quota at this hour. 6 -> 8 on 2026-09-22 after six measured
nights (see the timeout comment above); 8 -> 6 with the move to
spec.mode next. hack/ci-deploy.sh sizes the provision's maxSessions
from this value: at 6 it is 2, and at 8 the bridge's reserve alone
exceeds the bus's task floor, so the stream is created wider than
the floor, a shape no run has measured. 6 is what the next-mode
nightly ran at: the whole catalog, this part plus the one-at-a-time
pull-request units (about 100m), took 403-717m a night from
2026-10-08 to 10-21. The first night this job ran the whole main
part under next it reached the 720m deadline, which is why the part
is now sharded (the timeout comment above); a night cut at the
deadline keeps the cases it already recorded.
```

### s39

**One unit at a time, about 1.5-2h a night for the five such cases at** (near `timeout: 360m`, 6 occurrences)

Used by: [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c)

```text
One unit at a time, about 1.5-2h a night for the five such cases at
three repetitions as of 2026-10-06; 240m left room for that set to
grow. 240m -> 360m for the gemini-4-argon window (oss-test-infra#2758):
nine cases then, ~9.4 min a unit on Argon against ~5.5 on Claude, and the
first Argon night was cut at 240m with 22 of 27 units launched (~295m
needed); the third night, at ~18 min a unit, was cut at 360m with 18 of
27 done, and by 11-06 the part had fourteen cases (42 units) and ran
304-365m even at ~7 min a unit. Since the part runs as three thirds this
job carries four or five cases (as of 2026-11-06; a new writer lands in
writers-a until a list moves it), twelve to fifteen serial units: about
1.5-2 h at a fast night's pace and about 4 h at the slow night's, so
360m holds with margin and is kept rather than raised. A run cut at 360m
still ends by 06:00 UTC, before the digest.
```

### s40

**6 under spec.mode next, as the main part (its comment says** (near `export EVAL_TASK_PARALLELISM="6"`, 6 occurrences)

Used by: [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c)

```text
6 under spec.mode next, as the main part (its comment says
why). These cases run one unit at a time anyway, so it does not
move this job's wall clock.
```

### s41

**kube-agents' own installer: one pinned version, checked against a pinned** (near `if [ -f ./hack/install-opentofu.sh ]; then`, 6 occurrences)

Used by: [`pull-kube-agents-smoke-test`](presubmits.md#pull-kube-agents-smoke-test), [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce), [`pull-kube-agents-smoke-test-alt`](presubmits.md#pull-kube-agents-smoke-test-alt), [`pull-kube-agents-smoke-test-flash`](presubmits.md#pull-kube-agents-smoke-test-flash)

```text
kube-agents' own installer: one pinned version, checked against a pinned
sha256, no third-party script (gke-labs/kube-agents#8667).
A pull request against a branch that predates the script keeps the
pinned, retried installer (gke-labs/kube-agents#7791).
```

### s42

**Baseline evidence store: read-only** (near `export EVAL_BASELINE_STORE="gs://kube-agents-evals-bench/evidence"`, 6 occurrences)

Used by: [`pull-kube-agents-smoke-test`](presubmits.md#pull-kube-agents-smoke-test), [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce), [`pull-kube-agents-smoke-test-alt`](presubmits.md#pull-kube-agents-smoke-test-alt), [`pull-kube-agents-smoke-test-flash`](presubmits.md#pull-kube-agents-smoke-test-flash)

```text
─── Baseline evidence store: read-only ─────────────────────────────
The same variable ci-kube-agents-eval-nightly
(kube-agents-periodics.yaml) exports to APPEND; here it is READ.
prowjob-default-sa holds objectViewer only on this bucket, so a
pull request cannot write the baseline it is judged against even
if hack/ci-eval-pr.sh's JOB_TYPE guard were edited away. The
grant is a prerequisite (docs/designs/eval-scorer.md,
"Provisioning it", in gke-labs/kube-agents); without it the read
403s and the gate degrades to advisory with a banner on every
run. Unset, the presubmit reads the empty checked-in directory
and the rate-based rungs stay inert with no signal that they are.
```

### s43

**ci-kube-agents-pool-pressure parses these banners out of build-log.txt** (near `echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Leasing GCP Project from...`, 6 occurrences)

Used by: [`pull-kube-agents-smoke-test`](presubmits.md#pull-kube-agents-smoke-test), [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce), [`pull-kube-agents-smoke-test-alt`](presubmits.md#pull-kube-agents-smoke-test-alt), [`pull-kube-agents-smoke-test-flash`](presubmits.md#pull-kube-agents-smoke-test-flash)

```text
ci-kube-agents-pool-pressure parses these banners out of build-log.txt
to time the Boskos acquire: it matches "=== [<timestamp>] <text> ==="
and picks the first whose text contains "boskos", then measures to the
next timestamped banner. Reword freely, but keep the timestamp and the
word "boskos" or that segment stops being measured.
```

### s44

**Every step runs in the background and is waited on, because bash** (near `run_step() { "$@" & STEP_PID=$!; wait "${STEP_PID}"; }`, 6 occurrences)

Used by: [`pull-kube-agents-smoke-test`](presubmits.md#pull-kube-agents-smoke-test), [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce), [`pull-kube-agents-smoke-test-alt`](presubmits.md#pull-kube-agents-smoke-test-alt), [`pull-kube-agents-smoke-test-flash`](presubmits.md#pull-kube-agents-smoke-test-flash)

```text
Every step runs in the background and is waited on, because bash
defers a trapped signal until the *foreground* command completes.
Run in the foreground, a heartbeat failure mid-eval would sit
pending for the rest of the ~40m step -- long past the 5m Boskos
reaper window, so a concurrent run could lease the same project --
and if the step then exited 0, cleanup would capture rc=0 and the
job would go green having never run the eval. `wait` is
interruptible, so the trap fires immediately and cleanup sees 143.

Signalling the process group (kill -TERM 0) also interrupts
promptly, but prow's entrypoint starts the job without Setpgid
(sigs.k8s.io/prow pkg/entrypoint/run.go), so the group includes the
entrypoint itself: it would mark the job aborted and SIGKILL this
script once grace_period expires, cutting teardown and the Boskos
release short. This form does not depend on that topology.
```

### s45

**Baseline evidence store: ARMED** (near `export EVAL_BASELINE_STORE="gs://kube-agents-evals-bench/evidence"`, 5 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e)

```text
─── Baseline evidence store: ARMED ──────────────────────────────────
The bucket, the eval-baseline-recorder identity this job runs as,
and the grants on both are prerequisites -- docs/designs/
eval-scorer.md, "Provisioning it", in gke-labs/kube-agents. The
contract from hack/ci-eval-pr.sh's EVAL_BASELINE_STORE comment:
turning the store on is TWO Prow exports, not one. This nightly
holds objectViewer AND objectCreator on the bucket (it appends one
immutable object per case per night); the presubmit exports the
SAME variable with objectViewer only (it reads). Forgetting the
presubmit half is silent -- it keeps reading the empty checked-in
directory and reports a legitimate green with the rate-based rungs
inert. baseline-append.jsonl still rides as an artifact.

EVAL_REPETITIONS stays at the script's default 3: at that count a
case reaches the 20-run admission bar after seven nights, and the
matrix already projects past this job's 360m at three (see the
timeout comment above). Raise it here on measured wall clock from
the first nights, not on arithmetic.
```

### s46

**The front-door A/B, after the release so that the wait for the** (near `python3 ./scripts/eval_front_door_nightly.py \`, 5 occurrences)

Used by: [`ci-kube-agents-eval-nightly-session-front-door`](periodics.md#ci-kube-agents-eval-nightly-session-front-door), [`ci-kube-agents-eval-nightly-session-front-door-main-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-b), [`ci-kube-agents-eval-nightly-session-front-door-main-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-c), [`ci-kube-agents-eval-nightly-session-front-door-main-d`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-d), [`ci-kube-agents-eval-nightly-session-front-door-main-e`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-main-e)

```text
The front-door A/B, after the release so that the wait for the
platform run holds no project. It records only. Its wait counts
against this job's timeout, so it gets what is left of the
840m less 15m, three hours at most (the script's cap); with
nothing left it reads once and returns.
```

### s47

**Logs and artifacts go to the bucket kube-agents owns; the reasons and** (near `gcs_configuration:`, 5 occurrences)

Used by: [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce), [`pull-kube-agents-smoke-test-alt`](presubmits.md#pull-kube-agents-smoke-test-alt), [`pull-kube-agents-smoke-test-flash`](presubmits.md#pull-kube-agents-smoke-test-flash)

```text
Logs and artifacts go to the bucket kube-agents owns; the reasons and
the grants are on pull-kube-agents-smoke-test above.
```

### s48

**Logs go to a bucket kube-agents owns: this job runs under its own** (near `gcs_configuration:`, 4 occurrences)

Used by: [`ci-kube-agents-pull-sweep`](periodics.md#ci-kube-agents-pull-sweep), [`ci-kube-agents-minter-budget`](periodics.md#ci-kube-agents-minter-budget), [`ci-kube-agents-compute-sweep`](periodics.md#ci-kube-agents-compute-sweep), [`ci-kube-agents-fleet-reconcile-daily`](periodics.md#ci-kube-agents-fleet-reconcile-daily)

```text
Logs go to a bucket kube-agents owns: this job runs under its own
identity, which cannot write the cluster default gs://kube-agents-prow.
```

### s49

**6 under spec.mode next, as ci-kube-agents-eval-nightly (its** (near `export EVAL_TASK_PARALLELISM="6"`, 4 occurrences)

Used by: [`ci-kube-agents-eval-nightly-main-b`](periodics.md#ci-kube-agents-eval-nightly-main-b), [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e)

```text
6 under spec.mode next, as ci-kube-agents-eval-nightly (its
comment says why).
```

### s50

**Boskos server, pool config and reaper for build-kube-agents:** (near `cluster: build-kube-agents`, 4 occurrences)

Used by: [`pull-kube-agents-smoke-test`](presubmits.md#pull-kube-agents-smoke-test), [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce)

```text
Boskos server, pool config and reaper for build-kube-agents:
gke-internal/test-infra deployments/gke-agentic-tooling-team/boskos
That pool is the ceiling and this is the tap: raising this past the
number of projects registered there does not add throughput, it makes
the surplus runs block on a lease. Register first, raise second.
```

### s51

**85m was ~2x the ~43min this job averaged when it made two devops-bench** (near `timeout: 360m`, 4 occurrences)

Used by: [`pull-kube-agents-smoke-test`](presubmits.md#pull-kube-agents-smoke-test), [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce)

```text
85m was ~2x the ~43min this job averaged when it made two devops-bench
invocations (gke-labs/kube-agents#635). It now makes THIRTY, and the
policy of sizing above the expected run is unchanged -- only the
expected run moved.

  two active tasks  x one run each  ->  ~43min   (85m,  2.0x)
  ten active tasks  x one run each  ->  ~69min   (150m, 2.2x)
  ten active tasks  x three reps    -> ~172min   (240m, 1.4x)

Two independent changes get it there. gke-labs/kube-agents#956 took the
active task matrix from three cases to ten -- six domain probes, one
full-audit canary, and the incumbents. And #925 runs each case
EVAL_REPETITIONS times, default 3, because the gate it lands grades a
pass RATE per case rather than a single pass: one flaky run no longer
reds the job, but three runs are what a rate is computed from.

172min is MEASURED at one repetition and scaled, not estimated. Build
2092820036916875264 -- the run #956 merged on -- executed all ten tasks
once in 68.9min wall (started.json -> finished.json):

  fixed: Boskos lease, image build (710s), deploy, teardown   17.3min
  consistency-authorized-networks-probe                       1039s
  compliance-rbac-overgrant (the full-audit canary)            827s
  gpu-stress-test-diagnosis                                    244s
  cost-idle-pool-probe                                         175s
  security-overgrant-probe                                     164s
  cluster-agent-crashloop-debug                                149s
  reliability-pdb-probe                                        148s
  capacity-pinned-pool-probe                                   139s
  agent-kanban-smoke                                           106s
  upgrades-lagging-master-probe                                104s

Only the 51.6min of invocations scales, so three repetitions is
17.3 + 3 x 51.6 = ~172min.

150m against that is 0.87x -- not a tight budget but a guaranteed
timeout, which is why #925 cannot merge on the number #2667 set. 240m
is 1.4x, thinner than this job's historical 2x, and it is not thinner
still only because seeded-cluster reuse cut gpu-stress-test-diagnosis
from 21.1min to 244s.

The caveat, and it is a specific one rather than general unease:
consistency-authorized-networks-probe cost 1039s against the 150-350s
#956 budgets for each of its six probes, on the single run that exists.
If that is its normal cost rather than one bad sample, the probe set is
roughly a third more expensive than designed and 1.4x gets thin.
Revisit in either direction once several runs at three repetitions
exist.
```

### s52

**Step 0, before the lease: reuse this head's earlier green verdict** (near `export EVAL_REVALIDATION_NOT_BEFORE="2026-10-21T18:49:00Z"`, 4 occurrences)

Used by: [`pull-kube-agents-smoke-test`](presubmits.md#pull-kube-agents-smoke-test), [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce)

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
```

### s53

**By URL: clonerefs builds the checkout with 'git init' and a fetch by** (near `git fetch --quiet --tags https://github.com/gke-labs/kube-agents.git`, 3 occurrences)

Used by: [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2), [`ci-kube-agents-eval-model-rotation-lane1-main-a`](periodics.md#ci-kube-agents-eval-model-rotation-lane1-main-a)

```text
By URL: clonerefs builds the checkout with `git init` and a fetch by
URL, so it has no remote named origin.
```

### s54

**The GitLab lane's nightly (gke-labs/kube-agents#2832): the GitHub nightly's** (near `- name: ci-kube-agents-eval-nightly-main-c`, 3 occurrences)

Used by: [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e)

_Note: In `oss-test-infra` commit `6d773be2`, `ci-kube-agents-eval-nightly-main-c` replaced `ci-kube-agents-eval-nightly-gitlab` directly below the pre-existing `a07508d3` GitLab comment, and `main-d`/`main-e` duplicated that block. Kept verbatim here to match the `dfbce025` snapshot._

```text
The GitLab lane's nightly (gke-labs/kube-agents#2832): the GitHub nightly's
shape with EVAL_FORGE=gitlab, two hours after it so the two do not compete
for pool projects at midnight, one at a time. The script runs the lane's
list (hack/eval/gitlab-cases.txt), not the catalogue, with no part split,
and records nothing in the evidence store; EVAL_BASELINE_STORE stays set
for the read, as on a presubmit, and the recorder's own guard refuses the
write under this forge.
```

### s55

**The presubmit's 360m budget, for a bigger matrix. Priced from the** (near `timeout: 840m`, 3 occurrences)

Used by: [`ci-kube-agents-eval-nightly-main-c`](periodics.md#ci-kube-agents-eval-nightly-main-c), [`ci-kube-agents-eval-nightly-main-d`](periodics.md#ci-kube-agents-eval-nightly-main-d), [`ci-kube-agents-eval-nightly-main-e`](periodics.md#ci-kube-agents-eval-nightly-main-e)

```text
The presubmit's 360m budget, for a bigger matrix. Priced from the
NIGHTLY_TASKS comment in hack/ci-eval-pr.sh as of 2026-09-10: the
eighteen presubmit tasks are ~211min SERIAL (the twenty-task ~317min
of build 2094442155576659968 less the ~106min #1218 moved out), and
the eight nightly-only entries add ~321-341min (five recast cases
~190min, the two tofu incumbents ~106min, knowledge-grounding
~25-45min): twenty-six tasks, ~532-552min serial at three repetitions.
The presubmit's parallel runs on 2026-09-10 realised ~1.15x at
EVAL_TASK_PARALLELISM=4 (177-217min whole-job for the ~211min-serial
matrix) under the daytime herd's model-quota contention; at that rate
the nightly projects to ~470-490min, which 360m would truncate most
nights. 480m fits with margin, and this job is non-gating, so a long
night costs a lease and nothing else (gke-labs/kube-agents#1491). The
nightly also runs at EVAL_TASK_PARALLELISM=8 (exported below): it is
alone on the quota at this hour. Measured over the first six nights
(2026-09-16..21, gke-labs/kube-agents#1491): the matrix grew to 41
cases / 123 units and spent 1734-2693 serial minutes a night; at
parallelism 6 the fan-out realised 5.4-5.8x, so three of six nights ran
to this deadline and recorded nothing. At 8 the worst night so far fits
in ~6h; the budget stays 480m. Back to 6 under spec.mode next (see the
export below).
720m -> 840m for the gemini-4-argon window (oss-test-infra#2758): the first
Argon night (2026-10-29) cut main-a at 720m with 252 of 255 units done,
~750m needed, and main-b took 550m. A run cut at 840m ends by 14:06 UTC;
the ci-health digest moves to 11 AM Toronto to stay after that, and the
dashboard's running window to 14h30m (gke-labs/kube-agents#4238).
Before that, 480m -> 720m with the move to Claude (gke-labs/kube-agents#3384): the
whole main part on claude-opus-5 at parallelism 8 replays to a median
of 426min and a maximum of 528min over the nine Claude nights
10-08..16. Split into two halves on two leased projects (option C
there), the same replay puts each half at a ~219min median and a
~305min maximum. Each half keeps 720m all the same: that replay is
today-mode at parallelism 8, and the first spec.mode next night (build
2113782591592075264, the whole main part at parallelism 6, 23min of it
the next-mode deploy) ran to 720m with about 20 cases finished. A run
cut at 720m still ends by 12:00 UTC, before the 15:00 UTC digest (11 AM Toronto; gke-labs/kube-agents#4238).
```

### s56

**Baseline evidence store: ARMED** (near `export EVAL_BASELINE_STORE="gs://kube-agents-evals-bench/evidence"`, 3 occurrences)

Used by: [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c)

```text
─── Baseline evidence store: ARMED ──────────────────────────────────
The bucket, the eval-baseline-recorder identity this job runs as,
and the grants on both are prerequisites -- docs/designs/
eval-scorer.md, "Provisioning it", in gke-labs/kube-agents. The
contract from hack/ci-eval-pr.sh's EVAL_BASELINE_STORE comment:
turning the store on is TWO Prow exports, not one. This nightly
holds objectViewer AND objectCreator on the bucket (it appends one
immutable object per case per night); the presubmit exports the
SAME variable with objectViewer only (it reads). Forgetting the
presubmit half is silent -- it keeps reading the empty checked-in
directory and reports a legitimate green with the rate-based rungs
inert. baseline-append.jsonl still rides as an artifact.

EVAL_REPETITIONS stays at the script's default 3: at that count a
case reaches the 20-run admission bar after seven nights, and a
third of the writers part fits this job's 360m at three with margin
(see the timeout comment above). Raise it here on measured wall
clock from the first nights, not on arithmetic.
```

### s57

**The front-door A/B, after the release so that the wait for the** (near `python3 ./scripts/eval_front_door_nightly.py \`, 3 occurrences)

Used by: [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers), [`ci-kube-agents-eval-nightly-session-front-door-writers-b`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-b), [`ci-kube-agents-eval-nightly-session-front-door-writers-c`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers-c)

```text
The front-door A/B, after the release so that the wait for the
platform run holds no project. It records only. Its wait counts
against this job's timeout, so it gets what is left of the
360m less 15m, three hours at most (the script's cap); with
nothing left it reads once and returns.
```

### s58

**The lane's record is not public: it goes to the eval nightlies' bucket,** (near `gcs_configuration:`, 3 occurrences)

Used by: [`ci-kube-agents-eval-nightly-gitlab-next`](periodics.md#ci-kube-agents-eval-nightly-gitlab-next), [`ci-kube-agents-eval-weekly-ghes-next`](periodics.md#ci-kube-agents-eval-weekly-ghes-next), [`ci-kube-agents-eval-weekly-gitlab-ce-next`](periodics.md#ci-kube-agents-eval-weekly-gitlab-ce-next)

```text
The lane's record is not public: it goes to the eval nightlies' bucket,
as the main nightlies' does (gke-labs/kube-agents#5244). Only the bucket
is overridden; path_strategy and credentials come from the cluster default.
```

### s59

**No TestGrid tab, as the other next-lane jobs.** (near `testgrid-create-test-group: "false"`, 3 occurrences)

Used by: [`ci-kube-agents-eval-nightly-gitlab-next`](periodics.md#ci-kube-agents-eval-nightly-gitlab-next), [`ci-kube-agents-eval-weekly-ghes-next`](periodics.md#ci-kube-agents-eval-weekly-ghes-next), [`ci-kube-agents-eval-weekly-gitlab-ce-next`](periodics.md#ci-kube-agents-eval-weekly-gitlab-ce-next)

```text
No TestGrid tab, as the other next-lane jobs.
```

### s60

**As the nightlies' identity this lane would otherwise file its shadow** (near `export EVAL_REPLAY_SHADOW="false"`, 3 occurrences)

Used by: [`ci-kube-agents-eval-nightly-gitlab-next`](periodics.md#ci-kube-agents-eval-nightly-gitlab-next), [`ci-kube-agents-eval-weekly-ghes-next`](periodics.md#ci-kube-agents-eval-weekly-ghes-next), [`ci-kube-agents-eval-weekly-gitlab-ce-next`](periodics.md#ci-kube-agents-eval-weekly-gitlab-ce-next)

```text
As the nightlies' identity this lane would otherwise file its shadow
replay as a trusted night and record answers into the shared replay
cache; a forge lane is neither, so both stay off (hack/ci-env.sh).
```

### s61

**Baseline evidence store: read-only** (near `export EVAL_BASELINE_STORE="gs://kube-agents-evals-bench/evidence"`, 3 occurrences)

Used by: [`ci-kube-agents-eval-nightly-gitlab-next`](periodics.md#ci-kube-agents-eval-nightly-gitlab-next), [`ci-kube-agents-eval-weekly-ghes-next`](periodics.md#ci-kube-agents-eval-weekly-ghes-next), [`ci-kube-agents-eval-weekly-gitlab-ce-next`](periodics.md#ci-kube-agents-eval-weekly-gitlab-ce-next)

```text
─── Baseline evidence store: read-only ─────────────────────────────
Read for the advisory comparison; a forge lane never appends
(hack/ci-eval-pr.sh keeps EVAL_IS_MAIN_RUN false off the GitHub forge).
```

### s62

**The abort fallback fires only while the eval is still running. Once** (near `( "${BOSKOSCTL[@]}" heartbeat --resource "${RESOURCE}" --period=30s -...`, 3 occurrences)

Used by: [`ci-kube-agents-eval-nightly-gitlab-next`](periodics.md#ci-kube-agents-eval-nightly-gitlab-next), [`ci-kube-agents-eval-weekly-ghes-next`](periodics.md#ci-kube-agents-eval-weekly-ghes-next), [`ci-kube-agents-eval-weekly-gitlab-ce-next`](periodics.md#ci-kube-agents-eval-weekly-gitlab-ce-next)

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
timeout is 480m, so a heartbeat that stops before then means the
project is about to be taken away, whatever its exit status says.
```

### s63

**Only paths that cannot change what the agent does at eval time belong** (near `optional: true`, 3 occurrences)

Used by: [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce)

```text
Only paths that cannot change what the agent does at eval time belong
here: a diff confined to them leaves the eval nothing to measure, and
running it anyway spends two hours and a leased eval project to grade
behaviour the diff cannot reach. .md is root-anchored because
agents/**/*.md is prompt content shipped in the image
(deploy/docker/Dockerfile). tests/ is not shipped at all, and neither are
the unit tests beside the repository tooling, scripts/test_*.py: the
Dockerfile copies agents/*/scripts/, not scripts/, which stays off the list
as a whole; scripts/eval_dashboard/ is read only by publish_eval_dashboard,
which returns early when PULL_NUMBER is set, so no presubmit runs it.
scripts/release/ runs at release time, and this job never invokes the root
installer entrypoints.

bench/ must never appear here -- it is the eval harness itself, so a
change to it is exactly when the gate has to run -- and neither may
agents/, deploy/, charts/ or k8s-operator/, which all reach the running
agent. The filter skips only when every changed file matches, so one
runtime file anywhere in a diff runs the full eval regardless: this
decides what triggers the job, never what the job checks.
Merge-blocking since 2026-09: what blocks is not this flag alone but
admission on the kube-agents side -- a case's record in the evidence
store once it holds a full window at the current version key, and the
BOOTSTRAP_ADMITTED roster in hack/ci-eval-pr.sh until then. Only an
admitted case can red a PR on a graded failure, and demoting a flaky
case is a same-day edit there, not a change here. Repetition collapse
(a case fails only when all 3 repetitions fail) and the harness's infra
classification absorb single-rep flake and endpoint saturation.
```

### s64

**The forge this lane drives; hack/ci-deploy.sh and hack/ci-eval-pr.sh read it.** (near `export EVAL_FORGE="gitlab"`, 3 occurrences)

Used by: [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce)

```text
The forge this lane drives; hack/ci-deploy.sh and hack/ci-eval-pr.sh read it.
```

### s65

**spec.mode: next, as every other eval lane but the today one: the** (near `export EVAL_MODE_NEXT="1"`, 3 occurrences)

Used by: [`pull-kube-agents-smoke-test-gitlab`](presubmits.md#pull-kube-agents-smoke-test-gitlab), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce)

```text
spec.mode: next, as every other eval lane but the today one: the
install grades through the A2A gateway's inject door (see
pull-kube-agents-smoke-test above).
```

### s66

**A pinned version, not :alpine. From 589.0.0 (2026-10-13) the alpine** (near `- image: gcr.io/google.com/cloudsdktool/google-cloud-cli:588.0.0-alpine`, 2 occurrences)

Used by: [`ci-kube-agents-minter-budget`](periodics.md#ci-kube-agents-minter-budget), [`ci-kube-agents-compute-sweep`](periodics.md#ci-kube-agents-compute-sweep)

```text
A pinned version, not :alpine. From 589.0.0 (2026-10-13) the alpine
image has no python3 on PATH; 588.0.0 has /usr/local/bin/python3.
```

### s67

**spec.mode next** (near `export EVAL_MODE_NEXT="1"`, 2 occurrences)

Used by: [`ci-kube-agents-eval-nightly`](periodics.md#ci-kube-agents-eval-nightly), [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers)

```text
─── spec.mode next ─────────────────────────────────────────────────
hack/ci-deploy.sh flips the install to spec.mode next after the
today-mode install has passed its own gates, and hack/ci-eval-pr.sh
runs the matrix through the gateway's inject door, less
hack/eval/inject-lane-exclusions.txt. The deploy admits the flag on
this job, which has no PULL_NUMBER, only by name
(EVAL_MODE_NEXT_JOB_NAMES in hack/ci-deploy.sh, which
gke-labs/kube-agents#3783 extends: merge that first, or this job
reds at the deploy's refusal). bench-gate reads the inject transport
as the version key's next mode, so the lines this job appends file
under next and never reach today's window.
```

### s68

**A Rerun pressed while the weekly run is still going must queue, not** (near `max_concurrency: 1`, 2 occurrences)

Used by: [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2)

```text
A Rerun pressed while the weekly run is still going must queue, not
stack a second lease and a second full provisioning behind the first.
```

### s69

**No TestGrid tab on purpose: the team reads this run through the** (near `testgrid-create-test-group: "false"`, 2 occurrences)

Used by: [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2)

```text
No TestGrid tab on purpose: the team reads this run through the
Validated Capabilities page and the eval dashboard
(gke-labs/kube-agents#1335) rather than a second UI, so the
googleoss-kube-agents dashboard keeps only the pool-pressure tab.
```

### s70

**spec.mode next** (near `export EVAL_MODE_NEXT="1"`, 2 occurrences)

Used by: [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2)

```text
─── spec.mode next ─────────────────────────────────────────────────
As ci-kube-agents-eval-nightly above: hack/ci-deploy.sh flips the
install to spec.mode next after the today-mode install has passed
its own gates, and hack/ci-eval-pr.sh runs the slice through the
gateway's inject door, less hack/eval/inject-lane-exclusions.txt.
The deploy admits the flag on this job, which has no PULL_NUMBER,
only by name (EVAL_MODE_NEXT_JOB_NAMES in hack/ci-deploy.sh, which
the kube-agents pull request that adds the tier extends: merge that
first, or this job reds at the deploy's refusal). bench-gate reads
the inject transport as the version key's next mode.
```

### s71

**Where the release's commit images are** (near `export REGISTRY_PREFIX="us-docker.pkg.dev/kube-agents-prow/kube-agent...`, 2 occurrences)

Used by: [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2)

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

### s72

**1, not the nightly's 6: every certification case carries a stack** (near `export EVAL_TASK_PARALLELISM="1"`, 2 occurrences)

Used by: [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2)

```text
1, not the nightly's 6: every certification case carries a stack
and the harness runs stack-bearing units one at a time under its
infrastructure lock, so a wider fan-out buys nothing here. 3
repetitions per build while the suite is built out (the job comment
above); the count rises on measured unit times.
```

### s73

**Baseline evidence store: read only** (near `export EVAL_BASELINE_STORE="gs://kube-agents-evals-bench/evidence"`, 2 occurrences)

Used by: [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2)

```text
─── Baseline evidence store: read only ─────────────────────────────
Exported for the read, like a presubmit. hack/ci-eval-pr.sh sets
EVAL_IS_MAIN_RUN=false under EVAL_TIER=certification, so this lane
appends nothing to the store; its record is the logs bucket above,
which the certified-capabilities page reads. The identity still
holds objectCreator because the spec is the nightly's, copied; the
script's opt-out is what keeps the write from happening.
```

### s74

**The release under test: the newest GA version tag, resolved to the** (near `source scripts/release/common.sh`, 2 occurrences)

Used by: [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2)

```text
The release under test: the newest GA version tag, resolved to the
commit whose published images the release promoted. Resolved before
the lease, so a release with nothing to grade holds no project. The
checkout follows hack/ci-eval-rc.sh's order (resolve, detach, then
the RELEASE's scripts run), and RC_COMMIT_SHA makes the release's
hack/ci-deploy.sh install the published images at that commit.
```

### s75

**A release carries the suite when its roster file lists a case or, once** (near `if git grep -q '^suite: validated-capabilities$' "${RELEASE_COMMIT}" ...`, 2 occurrences)

Used by: [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2)

```text
A release carries the suite when its roster file lists a case or, once
the roster is generated from the task files, when any task.yaml carries
the suite line; either form admits the release. A release that names
the suite `validated-capabilities` reads the tier and the part under
that name, so the job hands its own scripts the names its tree uses.
```

### s76

**The abort fallback fires only while the eval is still running. Once** (near `( "${BOSKOSCTL[@]}" heartbeat --resource "${RESOURCE}" --period=30s -...`, 2 occurrences)

Used by: [`ci-kube-agents-validated-capabilities-1`](periodics.md#ci-kube-agents-validated-capabilities-1), [`ci-kube-agents-validated-capabilities-2`](periodics.md#ci-kube-agents-validated-capabilities-2)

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
timeout is 900m, so a heartbeat that stops before then means the
project is about to be taken away, whatever its exit status says.
```

### s77

**This job's part: the first third of the cases that request a pull** (near `export EVAL_NIGHTLY_PART="writers-a"`, 2 occurrences)

Used by: [`ci-kube-agents-eval-nightly-writers`](periodics.md#ci-kube-agents-eval-nightly-writers), [`ci-kube-agents-eval-nightly-session-front-door-writers`](periodics.md#ci-kube-agents-eval-nightly-session-front-door-writers)

```text
This job's part: the first third of the cases that request a pull
request, the stopped asks and the writes_alone cases; the two jobs
below run the thirds the lists name.
```

### s78

**spec.mode next** (near `export EVAL_MODE_NEXT="1"`, 2 occurrences)

Used by: [`ci-kube-agents-eval-nightly-writers-b`](periodics.md#ci-kube-agents-eval-nightly-writers-b), [`ci-kube-agents-eval-nightly-writers-c`](periodics.md#ci-kube-agents-eval-nightly-writers-c)

```text
─── spec.mode next ─────────────────────────────────────────────────
hack/ci-deploy.sh flips the install to spec.mode next after the
today-mode install has passed its own gates, and hack/ci-eval-pr.sh
runs the matrix through the gateway's inject door, less
hack/eval/inject-lane-exclusions.txt. The deploy admits the flag on
this job, which has no PULL_NUMBER, only by name
(EVAL_MODE_NEXT_JOB_NAMES in hack/ci-deploy.sh, which the
gke-labs/kube-agents change that teaches hack/ci-eval-pr.sh the
writers thirds also extends; until it merges this job reds at the
deploy's refusal, as the header says). bench-gate reads the inject transport
as the version key's next mode, so the lines this job appends file
under next and never reach today's window.
```

### s79

**A slow run must skip the next tick, not stack a second lease behind it.** (near `max_concurrency: 1`, 2 occurrences)

Used by: [`ci-kube-agents-eval-weekly-ghes-next`](periodics.md#ci-kube-agents-eval-weekly-ghes-next), [`ci-kube-agents-eval-weekly-gitlab-ce-next`](periodics.md#ci-kube-agents-eval-weekly-gitlab-ce-next)

```text
A slow run must skip the next tick, not stack a second lease behind it.
```

### s80

**The forge VM first: hack/ci-forge.sh up writes the CA the deploy and the...** (near `run_step ./hack/ci-forge.sh up`, 2 occurrences)

Used by: [`ci-kube-agents-eval-weekly-ghes-next`](periodics.md#ci-kube-agents-eval-weekly-ghes-next), [`pull-kube-agents-smoke-test-ghes`](presubmits.md#pull-kube-agents-smoke-test-ghes)

```text
The forge VM first: hack/ci-forge.sh up writes the CA the deploy and the eval refuse to run without; `down` in cleanup above deletes it.
```

### s81

**The forge VM first: hack/ci-forge.sh up stands GitLab CE up, mints the two...** (near `run_step ./hack/ci-forge.sh up`, 2 occurrences)

Used by: [`ci-kube-agents-eval-weekly-gitlab-ce-next`](periodics.md#ci-kube-agents-eval-weekly-gitlab-ce-next), [`pull-kube-agents-smoke-test-gitlab-ce`](presubmits.md#pull-kube-agents-smoke-test-gitlab-ce)

```text
The forge VM first: hack/ci-forge.sh up stands GitLab CE up, mints the two tokens, opens the tunnel the job pod needs and seeds the project; it writes the CA and the tokens the deploy and the eval refuse to run without. `down` in cleanup above closes the tunnel and deletes the VM.
```

### s82

**No step 0** (near `export EVAL_SKIP_REVALIDATION="1"`, 2 occurrences)

Used by: [`pull-kube-agents-smoke-test-alt`](presubmits.md#pull-kube-agents-smoke-test-alt), [`pull-kube-agents-smoke-test-flash`](presubmits.md#pull-kube-agents-smoke-test-flash)

```text
─── No step 0 ──────────────────────────────────────────────────────
The blocking job reuses an earlier green verdict here
(hack/ci-revalidate.sh). A reused verdict runs no eval, so it
measures nothing; this job is run to measure. hack/ci-eval-pr.sh
runs the same script first, and EVAL_SKIP_REVALIDATION=1 makes that
call a full run too.
```

### s83

**spec.mode next** (near `export EVAL_MODE_NEXT="1"`, 2 occurrences)

Used by: [`pull-kube-agents-smoke-test-alt`](presubmits.md#pull-kube-agents-smoke-test-alt), [`pull-kube-agents-smoke-test-flash`](presubmits.md#pull-kube-agents-smoke-test-flash)

```text
─── spec.mode next ─────────────────────────────────────────────────
hack/ci-deploy.sh reads EVAL_MODE_NEXT=1 after the today-mode install
has passed its own gates: it builds the A2A and bridge images in the
same Cloud Build step, flips the install to spec.mode: next through
the chart, gates the NATS StatefulSet, the callout, the provisioning
Job and the agent Deployment, and hack/ci-eval-pr.sh then runs the
matrix over the inject transport, with the inject lane's exclusions
and safeguards (hack/eval/inject-lane-*). The deploy admits the
flag on any run with a PULL_NUMBER, which every run of this job
has: it is optional, so Tide never batches it, and it needs no
entry in EVAL_MODE_NEXT_JOB_NAMES (hack/ci-deploy.sh).
```
