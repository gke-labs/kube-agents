# Applying an install change to the registered pool projects

> **STATUS — partly built.** In the tree: the script, the two files, the tests, the verifier checks
> and the runbook; the service account (created 2026-12-16, no grants). Not yet: its grants, its
> Kubernetes service account on the Prow build cluster, the oss-test-infra jobs, the rollout.
> Approach agreed 2026-12-16 (#2424). First user: the stockout ingress (#7720).

## Intent

Each of the 50 eval pool projects has a host cluster, `platform-agent-host`, and an install made
from `terraform/examples/full-install` by `scripts/provision_ci_pool_project.sh`. The provisioner
runs once; `docs/ci-pool-projects.md` section 8 forbids a second run. So an install change does not
reach registered projects (#2424).

This design adds a job beside the fleet reconcile (`hack/fleet_reconcile.py`, which applies
`bench/tf/fleet`). It applies the install resources that merged changes list, and nothing else.

## Why a targeted apply, and why the agent's key is not needed

A whole-stack apply would replace the agent's `api_server_key`, whose only copy is in Terraform
state, and on a project onboarded with an older stack it could apply unasked changes.

The tool does not need the key. Each CI run installs the agent with its own key
(`hack/ci-deploy.sh`), reads it from the `platform-agent-secrets` Secret, and uninstalls the release
(`hack/ci-teardown.sh`). The tool holds the project in Boskos, and the Helm release is never in its
plan, so its placeholder key is never applied.

## The design

Nothing from the state, the plan file or the plan's JSON reaches the job log or the artifacts, only
resource addresses and actions: the state holds secrets. `seeded-fleet-reconciler` is not widened.

### 1. The targets file

`terraform/examples/full-install/pool-reconcile-targets.json` lists the addresses the tool may
apply:

```json
[
  {
    "address": "module.drift_pubsub[0]",
    "why": "drift audit ingress, added to the registered projects by hand in October",
    "change": "#2616"
  }
]
```

- `address` is passed as `-target` and uses the address grammar of the fleet reconcile's allow file.
- A change adds its entries in the PR that adds the resources. Entries stay: a plan of existing
  resources is a no-op.
- The plan includes what the targets depend on: for the stockout entries, the project's API list
  (`google_project_service.required`), the agent's service account and the host cluster's module.
- A unit test and the script at start refuse the types `helm_release`, `kubernetes_*`,
  `google_container_cluster`, `google_container_node_pool`, and modules that contain one.

### 2. The inputs per project

The provisioner's tfvars block moves into one function that it and the tool both use: `project_id`,
`cluster_name`, `location`, `model_provider`, and the feature flags (`enable_drift_pubsub`, its
publishers, `enable_calendar_mode_advice`, later additions). A cluster input that differs from the
provisioner's shows as a cluster update, and the project is refused. `api_server_key` is a fresh
random value per plan, never logged.

### 3. The script

`hack/pool_install_reconcile.py` imports the Boskos and reporting code from
`hack/fleet_reconcile.py`; a common module would break that script's tests, which patch its globals.
It runs `terraform` (`--binary`), installed in the job by `hack/install-terraform.sh`: the
provisioner's binary, which wrote the states. Per project:

1. Read the marker (section 7). Current targets hash: `unchanged`, no lease, no plan.
   `docs/ci-pool-projects.md` 6.4 has the start-up refusals and the dirty-tree dry run.
2. Take the project from `free` into Boskos state `install-reconciling`, owner
   `pool-install-reconcile`. Not free: `busy`, retried within the run's budget.
3. Check the host cluster is Autopilot. If not: `refused`, with the reason.
4. Init against the install state; plan with one `-target` per entry, `-out` to a plan file in a
   private temp directory, state lock on.
5. Inspect the plan's JSON (section 5). Refused: `refused`, nothing applied.
6. Apply the saved plan file, so what is applied is what was inspected.
7. Write the marker. Delete the plan file and the temp directory.
8. Release the project to `free`.

**The one-time state rename** runs after init and `state list`, before the plan. Since 2026-11-18 the stack names the
release `helm_release.kube_agents[0]`. An older state has `helm_release.kube_agents`, and Terraform
refuses a targeted plan on it unless the release is a target. So the script runs
`state mv helm_release.kube_agents 'helm_release.kube_agents[0]'` when only the old name is
present. Both names present is `refused`; the new name alone, or neither, proceeds without a
rename. A dry run does it on a private
local copy of the state, plans against the copy and deletes it. This changes no resource, needs no
new access, and is the tool's only action outside the targets file. The report names each renamed
project. The code is removed once all are renamed.

Flags, as in the reconcile: `--all`, `--project`, `--workers`, `--dry-run` (plan and inspect only),
`--no-lease` (the dev project, not in Boskos), `--budget-seconds`, `--report`. With `--no-lease`,
`--state-bucket`, `--state-prefix` and `--inputs-file` replace the pool's for a dev install.

Interruption, the per-project ceiling and stranded leases follow the reconcile; unreached projects
report `not_reached`.

### 4. Identity

A new service account, `pool-install-reconciler@kube-agents-prow`, impersonated by the job. This
part needs security review. On each pool project it holds:

- object read and write on the state bucket, conditioned to the `full-install/` prefix;
- read roles to refresh the targets and their dependencies (the agent's service accounts, the host
  cluster's data source);
- write roles for the targets: for the first two entries, Pub/Sub, logging sinks and IAM policy on
  those resources.

It holds no role on any cluster's Kubernetes API, no Secret Manager access, and no access to the
`seeded-fleet/` or `ci-pool-minter/` state. If misused it can read the install state's secrets (no
CI run uses them) and change the resource kinds its roles cover on 50 projects.

The role list lives in `scripts/verify_ci_pool_project.py` beside `FLEET_RECONCILER_ROLES`, with a
verifier check for exactly those. A change adds a role it needs in its PR; the pool owner grants it
on the 50 projects before the merge, and the provisioner on new projects.

### 5. The plan guard

Option A, agreed 2026-12-16. Dependencies are judged like targets.

- Create: allowed. No-op and read: ignored.
- Update in place: refused, unless the address is in
  `terraform/examples/full-install/pool-reconcile-allow.json` (`address`, `why`, `standing`; the
  fleet reconcile's shape and rules), added by the change's PR. Two standing entries:
  `module.gke_cluster.terraform_data.create_after`, the cluster's ordering gate, updated whenever
  a listed ingress resource is created, and
  `module.drift_pubsub[0].google_logging_project_sink.drift_audit`, the drift audit sink: an
  in-place update brings it to what `main` defines, which is how a filter change on `main` reaches
  the pool.
- Delete, replace: refused. The allow file cannot permit them.
- Any action on a refused type (section 1): refused, whatever the allow file says.

### 6. Jobs

In oss-test-infra, beside the reconcile's jobs:

- `post-kube-agents-pool-install-reconcile`: postsubmit, `run_if_changed` on the targets file, allow
  file, script and inputs function. `--all --workers 4`. A `.tf` change inside a listed target
  moves the marker hash (section 7) but triggers no postsubmit; the daily job carries it.
- `ci-kube-agents-pool-install-reconcile-daily`: daily periodic at a quiet hour clear of the fleet
  reconcile's 08:30 UTC pass. It finishes projects that were busy after a merge.

The job fails when any project is `refused` or `failed`, or when every project was busy or not
reached (`docs/ci-pool-projects.md` 6.4). Its report, in the artifacts, lists per
project the outcome, the reason, and the addresses with their actions.

### 7. The marker

`gs://<project>-tf-state/full-install/applied.json`: schema version, commit, a hash of the targets
file, allow file, inputs and the committed install files (the `.tf`, `.tf.json`, `.hcl` and `.py` files
under the stack and `terraform/modules` except `*.tftest.hcl`, the two JSON files, the script and
the inputs module), the time, the job and build id. Written after a successful apply or a
plan with no changes, never by `--dry-run`.

### 8. The verifier

In `scripts/verify_ci_pool_project.py`. The role check (section 4) is in the hourly pool-state
scan; the marker check is hand-run:

- Per change: a check that the change's resources exist, like `drift_audit_ingress` (#8859), added
  by the change's PR. A warning until the pass has reached all projects, then blocking.
- Marker: a warning, never lease-blocking, when a marker is missing or its targets hash is behind
  `main`'s for more than two daily passes. The scan's identity cannot read the object.

### 9. Documentation and tests

- `docs/ci-pool-projects.md`: a subsection beside 6.2 (the job, how a change uses it, reading a
  refusal, the refused types); section 8 points to it.
- `terraform/examples/full-install/README.md`: the targets file, the entry rule, the refused types.
- Unit tests: validators (grammar, refused types), the guard per action kind with and without an
  allow entry, the marker skip, the inputs function against the provisioner's tfvars, the outcome
  table, the no-secret rule (a sentinel secret in a plan JSON never reaches the report or captured
  output).
- OWNERS filters for the script and the two files, as for `fleet_reconcile.py`.

### 10. Rollout order

1. The three Standard projects are rebuilt to Autopilot (section 11).
2. The script, files, tests, verifier checks and docs merge. No job yet.
3. On a dev project: `--project <dev project> --no-lease --dry-run`, a real apply of a target the
   dev install lacks, then a run that must be `unchanged`. The measured plan time sets the
   per-project ceiling and the worker count.
4. The pool owner adds the service account's grants on the 50 projects (the account exists since
   2026-12-16); the verifier's role check reads healthy.
5. The jobs merge in oss-test-infra with `--dry-run`. One pass over all 50; every refusal is
   settled.
6. `--dry-run` is removed for all projects at once. The first real pass applies the drift entry
   and writes the markers. A hand dry run on 2026-12-17 reached 37 of the 50 projects: on 26 the
   sink carries the filter from before the 2026-11-02 change of the lease-exclusion clause, so the
   pass updates the sink in place there (`applied`), and no other change was refused. 13 were busy
   and not reached.
7. #7720 merges with its entries; its hold is lifted. The postsubmit applies it.

No subset stage: a subset would itself be drift between projects.

### 11. The three Standard projects

`kube-agents-evals`, `-2` and `-3` have a Standard host cluster, which the tool refuses. They are
rebuilt to Autopilot by hand, one at a time, before step 5, outside the tool.

## Decisions made in this design

- Separate job and identity: the reconcile's identity stays off the install state.
- Targeted with a placeholder key, never whole-stack.
- A Prow job, not a hand-run script: the need recurs (#7720).
- Guard option A; option B (updates allowed by default) only once the tool has a record.
- No subset stage, no per-project overrides.
- Marker skip. Cost: the tool misses a listed resource deleted by hand later; the per-change
  verifier check catches it.
- Entries stay in the targets file, the record of what the tool put on the pool.
- Four refused types (Helm release, Kubernetes resources, host cluster, node pools): a documented
  limitation.
- The tool does the state rename, not a hand run per project.
- One inputs function shared with the provisioner, covered by a test.

## Settled by the build

- The role list: `POOL_INSTALL_RECONCILER_ROLES` plus the two bucket grants.
  Proposed; not yet confirmed against live refusals.
- The binary is called directly, not through `lifecycle.sh`.
- No common module: the script imports `fleet_reconcile`.
- Per-project ceiling 900 s; 4 workers with `--all`.

## Still open

- The roles against what a live plan and apply are refused on.
- Whether the Boskos janitor and dashboards treat `install-reconciling` as an error.
- The provider behaviour at plan time for an identity without cluster credentials.
- Whether a targeted plan over all pool projects shows an update outside the targets; the dry run
  answers it. The daily job's hour.

## Checked on a dev install, 2026-12-16

Read-only plans, nothing applied:

- On the state as it is (old release name), Terraform refuses a plan targeted at the nine stockout
  addresses and asks for the Helm release as a target.
- With the rename done on a local copy of the state, the same plan creates the nine stockout
  addresses and enables two APIs, with no `helm_release` address in it.
- A targeted plan takes 10 to 30 seconds including init.
- The host cluster's module is in the plan as a dependency. With inputs that did not match the
  install's it showed as an update.
