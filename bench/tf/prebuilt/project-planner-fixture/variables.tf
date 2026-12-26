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


# The deployer drops an injected variable this stack does not declare and
# raises on a task.yaml variable it does not declare, so this file and the
# planner-* task.yaml files are a matched pair.

variable "host_cluster_name" {
  type        = string
  description = "Name of the cluster the kube-agents install runs on; the seed pull requests add files under clusters/<this name>/planner-eval on their own branches"
}

variable "host_cluster_location" {
  type        = string
  description = "Region or zone of host_cluster_name"
}

variable "project_id" {
  type        = string
  description = "GCP project that holds host_cluster_name; the deployer injects it from PROJECT_ID"
  default     = ""
}

# Exported to this unit only, because the stack declares the marker below.
variable "gitops_repo" {
  type        = string
  description = "owner/name of the GitOps repository where the lessons and seed pull requests are planted"
  default     = ""
}

# The marker hack/ci-eval-pr.sh reads (BENCH_GITOPS_WRITE_VARIABLE): declaring
# this variable makes it mint the unit a write token for gitops_repo
# (contents, pull requests and issues write, on that repository only) and pass
# the token's file here.
variable "bench_gitops_write_token_file" {
  type        = string
  description = "File that holds a GitHub token with write access to gitops_repo"
  default     = ""
}

variable "prow_build_id" {
  type        = string
  description = "Prow BUILD_ID of the run creating this fixture; part of the seed branches' names"
  default     = ""
}

# Where, on the runner, the plant records the seed pull requests it opened
# (each workload's owner/repo#N and URL), for the planted_pull_cited check to
# read. The case sets it; teardown removes the file.
variable "state_file" {
  description = "Runner path for the plant's record of its seed pull requests."
  type        = string
  default     = ""
}

variable "gate_pull" {
  description = "The plan cases' gate pull request on gitops_repo: empty for none, merged, or open"
  type        = string
  default     = ""
}

variable "plan_state" {
  description = "Plant the plan cases' plan in project_repo: empty for none, active, or proposed; needs gate_pull"
  type        = string
  default     = ""
}

variable "plan_quiet_lessons" {
  description = "The plan's quiet-for lessons in project_repo: empty for none, other (cites another pull request), or both (adds one citing the quiet-for item's ref, the fix's seed pull request)"
  type        = string
  default     = ""
}

variable "project_repo" {
  description = "owner/name of the project repository the install declares with role project, where the plan and its lessons are planted; never gitops_repo"
  type        = string
  default     = ""
}

variable "project_repo_write_token_file" {
  description = "File that holds a GitHub token with contents write access to project_repo"
  type        = string
  default     = ""
}
