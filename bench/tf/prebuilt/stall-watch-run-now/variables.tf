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

# The union of the wrapped stacks' inputs that a case or the deployer sets;
# each is passed straight through. The plant's other defaults (workload name,
# readiness gate, waits) are kept.

variable "host_cluster_name" {
  type        = string
  description = "Name of the cluster the kube-agents install runs on; the stall is planted and the schedule fired there."
}

variable "host_cluster_location" {
  type        = string
  description = "Region or zone of host_cluster_name."
}

variable "project_id" {
  type        = string
  description = "GCP Project ID holding host_cluster_name"
  default     = ""
}

variable "agent_namespace" {
  type        = string
  description = "Namespace of the kube-agents install on host_cluster_name, where its AgentSchedules are"
  default     = "kubeagents-system"
}

variable "schedule" {
  type        = string
  description = "Name of the built-in AgentSchedule to fire, in agent_namespace: the stall watch's row, or its canary. The run-now stack refuses a schedule whose kubeagents.x-k8s.io/origin label is not builtin."
  default     = "stall-watch-canary"
}

# Not the plant's default namespace, which autoops-controller-stall-triage
# plants on the same host cluster: two cases sharing one install would
# otherwise each tear down the other's plant, and a case's check names this
# namespace, not that one.
variable "stall_namespace" {
  type        = string
  description = "Namespace the stalled workload is planted in, and torn down with"
  default     = "eval-stall-watch"
}

variable "state_file" {
  type        = string
  description = "State file of the first fire, the one the case's checks read as since_state_file"
  default     = "/opt/data/.bench-builtin-schedule-run-now.json"
}

variable "second_state_file" {
  type        = string
  description = "State file of a second fire after the first run ends, or empty for one fire. The live case sets it to grade that the second run holds the first run's alert."
  default     = ""
}

variable "absent_schedule_fails_the_case" {
  type        = bool
  description = "Record a schedule the install does not have as absent and fire nothing, so the case's checks fail on it (a red before the row ships) instead of the apply."
  default     = false
}

variable "prow_build_id" {
  type        = string
  description = "Prow BUILD_ID of the run creating this infra"
  default     = ""
}

variable "prow_pull_number" {
  type        = string
  description = "Pull request number the run belongs to"
  default     = ""
}
