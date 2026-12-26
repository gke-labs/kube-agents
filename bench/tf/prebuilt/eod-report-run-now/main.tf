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

# The scenario driver for the weekday recap's eval cases (#11132). It records
# Info rows for named workloads in the event ledger, then fires the recap's
# built-in schedule and waits the run out, so a case grades what the recap's
# own run printed and stored. A thin wrapper of existing stacks, as
# prebuilt/stall-watch-run-now is:
#   - prebuilt/alert-history-ledger hands Session KV one Normal-type
#     k8s-event record per workload, with the watcher's policy-filtered
#     feature: the daemon grades each Info and holds it back (`filtered`),
#     which is exactly what the recap's held-back list names. Every apply
#     writes fresh rows, and they are inside the recap's window (now less
#     24h, 72h on a Monday) at the fire. event_count sets each row's
#     occurrences: the list is cut at the ten noisiest groups, so the rows
#     must outrank the install's own Info churn.
#   - prebuilt/builtin-schedule-run-now fires the schedule after the rows
#     exist, records the state file the case's check reads, and waits for the
#     run and its delivery. With absent_schedule_fails_the_case and no such
#     schedule on the install it records `absent` and fires nothing.
# Teardown runs in reverse: the fire's cleanup; the ledger rows age out under
# the daemon's own retention.
#
# No second fire, unlike stall-watch-run-now: the recap keeps no state between
# runs, so there is nothing a second run could hold or repeat.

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
  source                = "../alert-history-ledger"
  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  agent_namespace       = var.agent_namespace
  event_namespace       = var.event_namespace
  workload_names        = var.workload_names
  event_count           = var.event_count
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

# Passed straight through: devops-bench reads these after apply and points the
# ambient kubeconfig at cluster_name.
output "cluster_name" {
  value = module.run_now.cluster_name
}

output "cluster_location" {
  value = module.run_now.cluster_location
}
