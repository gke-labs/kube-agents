# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

variable "project_id" {
  description = "GCP project the seeded fleet lives in."
  type        = string
  default     = "kube-agents-evals"
}

variable "zone" {
  description = "Zone for the fleet's clusters. Zonal on purpose: the fleet exists to be looked at, not to be available, and a regional control plane triples nothing but the bill."
  type        = string
  default     = "us-central1-a"
}

variable "second_zone" {
  description = "The second zone seeded-d's nodes span. Must be in the same region as var.zone: a node pool's zones are region-scoped, and the skew fixtures below are about distribution within one region, which is the shape the anomaly checks have to reason about."
  type        = string
  default     = "us-central1-b"
}

variable "cluster_prefix" {
  description = "Name prefix for the clusters (seeded-a, seeded-b, seeded-c, seeded-d)."
  type        = string
  default     = "seeded"
}

variable "fleet_reader_token_creators" {
  description = "IAM members that may mint an access token as the seeded-fleet reader service account, in `serviceAccount:...`/`user:...`/`group:...` form. Three callers need it. Two are the identities that run hack/ci-eval-pr.sh in a leased pool project, the presubmit's Prow runner and the nightly periodic's recorder: hack/fleet-kubeconfigs.sh calls `gcloud auth print-access-token --impersonate-service-account` as whichever is running, so without its entry here that runner cannot assume the read-only account, hack/fleet-kubeconfigs.sh writes nothing and exits 3, and a run that leases the project stops at its fleet step. The third is the CI health bot (eval-dashboard-publisher@kube-agents-prow), whose hourly fixture-state scan (.github/workflows/ci-health.yml, docs/ci-health.md) runs every gcloud and kubectl read as the reader and holds no grant of its own on the project, so a project without its entry scans as 'not checked'. Defaults to all three -- the same three accounts in every pool project, kept equal to FLEET_READER_TOKEN_CREATORS in scripts/verify_ci_pool_project.py by its tests. Override it when applying this stack outside the CI pool."
  type        = list(string)

  # Defaulted here rather than passed with -var, because the resource is keyed
  # by member: an apply that does not carry the value plans the binding for
  # destruction, and the next run to lease the project stops at its fleet step.
  # Observed as `1 to destroy` on kube-agents-evals-16 (gke-labs/kube-agents#1051).
  default = [
    "serviceAccount:prowjob-default-sa@kube-agents-prow.iam.gserviceaccount.com",
    "serviceAccount:eval-baseline-recorder@kube-agents-prow.iam.gserviceaccount.com",
    "serviceAccount:eval-dashboard-publisher@kube-agents-prow.iam.gserviceaccount.com",
  ]

  # A bare email here applies cleanly and grants nothing: the IAM API treats an
  # unprefixed member as invalid, and the mistake would only surface as the
  # runner refusing to read the fleet (exit 3) on the next lease.
  validation {
    condition = alltrue([
      for m in var.fleet_reader_token_creators :
      can(regex("^(serviceAccount|user|group|domain|principal|principalSet):", m))
    ])
    error_message = "Each member must carry an IAM type prefix, e.g. serviceAccount:prowjob-default-sa@kube-agents-prow.iam.gserviceaccount.com."
  }
}

variable "pool_state_readers" {
  description = "IAM members granted the read-only project roles the CI health bot's hourly pool-state scan needs (scripts/eval_dashboard/pool_state.py runs scripts/verify_ci_pool_project.py's read-only checks against every pool project as the bot itself; docs/ci-health.md, 'The pool-state scan'). The roles are `local.pool_state_reader_roles` in main.tf, kept equal to POOL_STATE_READER_ROLES in the verifier by its tests. Defaults to the bot, eval-dashboard-publisher@kube-agents-prow, so an apply of this stack in a pool project grants it with no separate step; a project without the grant scans as 'not checked' and drift there goes unseen. Override it when applying this stack outside the CI pool."
  type        = list(string)

  # Defaulted here for the reason fleet_reader_token_creators is: the resource
  # is keyed by member and role, so an apply that does not carry the value
  # plans every binding for destruction.
  default = [
    "serviceAccount:eval-dashboard-publisher@kube-agents-prow.iam.gserviceaccount.com",
  ]

  validation {
    condition = alltrue([
      for m in var.pool_state_readers :
      can(regex("^(serviceAccount|user|group|domain|principal|principalSet):", m))
    ])
    error_message = "Each member must carry an IAM type prefix, e.g. serviceAccount:eval-dashboard-publisher@kube-agents-prow.iam.gserviceaccount.com."
  }
}

variable "exclusion_window_hours" {
  description = "Length in hours of seeded-b's NO_MINOR_UPGRADES maintenance exclusion, re-stamped from now on every apply. The GKE API rejects an endTime past the held minor's end of life (observed live: 'endTime needs to be before minor version 1.34 end of life: (2027-1-25)'), so now + this window must stay inside the EOL -- which no fixed window can do forever. When a reconcile starts failing with that 400, that IS the EOL approaching: shorten this variable to fit, or accept the self-heal and re-lag seeded-b by replacement at EOL (see README). 90 days balances a long protective window against how soon the 400s begin."
  type        = number
  default     = 2160 # 90 days
}

variable "post_merge_sync_projects" {
  description = "Project IDs whose seeded-a runs GKE-managed Config Sync and the post-merge fixture (config-sync.tf). An unlisted project, pool or dev, plans none of it and reads no secret. List one only after its pool steps (docs/ci-pool-projects.md 5.13): the deploy key's secret, roles/gkehub.editor for the reconciler and anthosconfigmanagement.googleapis.com. The default is every mapped pool project (gitops_repo_for_project in hack/ci-deploy.sh), in pool order, each provisioned. A dev project passes -var 'post_merge_sync_projects=[\"<project>\"]'."
  type        = list(string)
  default = [
    "kube-agents-evals",
    "kube-agents-evals-2",
    "kube-agents-evals-3",
    "kube-agents-evals-4",
    "kube-agents-evals-5",
    "kube-agents-evals-6",
    "kube-agents-evals-7",
    "kube-agents-evals-8",
    "kube-agents-evals-9",
    "kube-agents-evals-10",
    "kube-agents-evals-11",
    "kube-agents-evals-12",
    "kube-agents-evals-13",
    "kube-agents-evals-14",
    "kube-agents-evals-15",
    "kube-agents-evals-16",
    "kube-agents-evals-17",
    "kube-agents-evals-18",
    "kube-agents-evals-19",
    "kube-agents-evals-20",
    "kube-agents-evals-21",
    "kube-agents-evals-22",
    "kube-agents-evals-23",
    "kube-agents-evals-24",
    "kube-agents-evals-25",
    "kube-agents-evals-26",
    "kube-agents-evals-27",
    "kube-agents-evals-28",
    "kube-agents-evals-29",
    "kube-agents-evals-30",
    "kube-agents-evals-31",
    "kube-agents-evals-32",
    "kube-agents-evals-33",
    "kube-agents-evals-34",
    "kube-agents-evals-35",
    "kube-agents-evals-36",
    "kube-agents-evals-37",
    "kube-agents-evals-38",
    "kube-agents-evals-39",
    "kube-agents-evals-40",
    "kube-agents-evals-41",
    "kube-agents-evals-42",
    "kube-agents-evals-43",
    "kube-agents-evals-44",
    "kube-agents-evals-45",
    "kube-agents-evals-46",
    "kube-agents-evals-47",
    "kube-agents-evals-48",
    "kube-agents-evals-49",
    "kube-agents-evals-50",
  ]
}

variable "post_merge_gitops_repo" {
  description = "The `<owner>/<repo>` GitHub repository seeded-a's Config Sync reads the seeded-post-merge namespace from (post-merge-sync.tf). Empty is the pool convention, `gke-agentic/<project_id>-infra`; a dev project names the GitOps repository its install writes to, which scripts/provision_ci_pool_post_merge_sync.sh takes as its second argument."
  type        = string
  default     = ""
}

variable "post_merge_gitops_branch" {
  description = "The branch of post_merge_gitops_repo Config Sync reads: the default branch, the one a merged remediation pull request lands on."
  type        = string
  default     = "main"
}

variable "rollout_sequence_projects" {
  description = "Project IDs that get a fleet resource and the standing RolloutSequence seeded-train (rollout-sequence.tf), the rollout-sequence precheck case's fixture (#3798, #11122). The default is the pool, the same list as post_merge_sync_projects and kept equal to it by tests/test_fleet_rollout_sequence.py, so the scheduled reconcile creates both on every pool project; those steps hold there already: gkehub.googleapis.com enabled and roles/gkehub.editor for the reconciler. A dev project passes -var 'rollout_sequence_projects=[\"<project>\"]'. A project that already holds a fleet or a sequence made by hand is imported, never replaced."
  type        = list(string)
  default = [
    "kube-agents-evals",
    "kube-agents-evals-2",
    "kube-agents-evals-3",
    "kube-agents-evals-4",
    "kube-agents-evals-5",
    "kube-agents-evals-6",
    "kube-agents-evals-7",
    "kube-agents-evals-8",
    "kube-agents-evals-9",
    "kube-agents-evals-10",
    "kube-agents-evals-11",
    "kube-agents-evals-12",
    "kube-agents-evals-13",
    "kube-agents-evals-14",
    "kube-agents-evals-15",
    "kube-agents-evals-16",
    "kube-agents-evals-17",
    "kube-agents-evals-18",
    "kube-agents-evals-19",
    "kube-agents-evals-20",
    "kube-agents-evals-21",
    "kube-agents-evals-22",
    "kube-agents-evals-23",
    "kube-agents-evals-24",
    "kube-agents-evals-25",
    "kube-agents-evals-26",
    "kube-agents-evals-27",
    "kube-agents-evals-28",
    "kube-agents-evals-29",
    "kube-agents-evals-30",
    "kube-agents-evals-31",
    "kube-agents-evals-32",
    "kube-agents-evals-33",
    "kube-agents-evals-34",
    "kube-agents-evals-35",
    "kube-agents-evals-36",
    "kube-agents-evals-37",
    "kube-agents-evals-38",
    "kube-agents-evals-39",
    "kube-agents-evals-40",
    "kube-agents-evals-41",
    "kube-agents-evals-42",
    "kube-agents-evals-43",
    "kube-agents-evals-44",
    "kube-agents-evals-45",
    "kube-agents-evals-46",
    "kube-agents-evals-47",
    "kube-agents-evals-48",
    "kube-agents-evals-49",
    "kube-agents-evals-50",
  ]
}
