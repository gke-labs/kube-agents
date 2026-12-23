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

# The scenario driver for the stall watch's eval cases (#11016). It plants a
# stalled workload on the host cluster, waits until the image's own scan
# reports it, then fires the stall watch's built-in schedule and waits the run
# out, so a case grades what the watch's own run did with the stall. A thin
# wrapper of existing stacks, as prebuilt/ai-security-canary-run-now is:
#   - prebuilt/controller-stall with post_record false plants the Deployment
#     whose rollout never finishes (a readiness gate nothing sets) and stops
#     once stall_report.py reports it, so the stall is old enough for the scan
#     before the fire. It posts no record: finding the stall is the run's job.
#   - prebuilt/builtin-schedule-run-now fires the schedule after the plant
#     exists, records the state file the case's checks read, and waits.
#   - With second_state_file set, the same stack fires the schedule once more
#     after the first run has ended, into its own state file: the live case
#     reads the episode the first run raised from both runs' state records,
#     and holds the second to the same alert.
# Teardown runs in reverse: the fires' cleanup first, then the plant's
# namespace.
#
# Not set here, and needed on the install for the line the canary case reads:
# the row's min-age parameter low enough that the stall's rows are old enough
# by the fire, and a Cluster Agent profile for the host cluster (the watch
# routes no alert, real or dry, for a cluster without one). The task headers
# say so.

terraform {
  required_version = ">= 1.5.0"
  required_providers {
    null = {
      source  = "hashicorp/null"
      version = ">= 3.0.0"
    }
  }
}

module "plant" {
  source                = "../controller-stall"
  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  agent_namespace       = var.agent_namespace
  prow_build_id         = var.prow_build_id
  prow_pull_number      = var.prow_pull_number
  stall_namespace       = var.stall_namespace
  post_record           = false
}

module "run_now" {
  source                         = "../builtin-schedule-run-now"
  depends_on                     = [module.plant]
  host_cluster_name              = var.host_cluster_name
  host_cluster_location          = var.host_cluster_location
  project_id                     = var.project_id
  agent_namespace                = var.agent_namespace
  schedule                       = var.schedule
  state_file                     = var.state_file
  absent_schedule_fails_the_case = var.absent_schedule_fails_the_case
  # The run-now stack's own waits apply: passing copies of its defaults
  # would let the two drift apart.
}

module "run_now_again" {
  source                         = "../builtin-schedule-run-now"
  count                          = var.second_state_file == "" ? 0 : 1
  depends_on                     = [module.run_now]
  host_cluster_name              = var.host_cluster_name
  host_cluster_location          = var.host_cluster_location
  project_id                     = var.project_id
  agent_namespace                = var.agent_namespace
  schedule                       = var.schedule
  state_file                     = var.second_state_file
  absent_schedule_fails_the_case = var.absent_schedule_fails_the_case
}

# Passed straight through: devops-bench reads these after apply and points the
# ambient kubeconfig at cluster_name.
output "cluster_name" {
  value = module.run_now.cluster_name
}

output "cluster_location" {
  value = module.run_now.cluster_location
}
