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
# each is passed straight through. The plant's other defaults (reason,
# message, daemon address) are kept.

variable "host_cluster_name" {
  type        = string
  description = "Name of the cluster the kube-agents install runs on; the rows are recorded as this cluster's and the schedule fired there."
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
  description = "Name of the built-in AgentSchedule to fire, in agent_namespace: the recap's canary row, or, once it ships, the live row eod-event-watcher-daily-report. The run-now stack refuses a schedule whose kubeagents.x-k8s.io/origin label is not builtin."
  default     = "eod-event-watcher-daily-report-canary"
}

# Not the plant's default namespace or workloads, which
# alert-history-overnight-from-ledger records on the same install: a case's
# check names these, and only this stack writes them.
variable "event_namespace" {
  type        = string
  description = "Namespace the recorded events name. Nothing is planted in it; the case's check requires each workload in the recap's held-back list under it."
  default     = "eval-eod-recap"
}

variable "workload_names" {
  type        = list(string)
  description = "The workloads the recorded events name, one row each. Repeated in the case's check."
  default     = ["eval-eod-recap-api", "eval-eod-recap-worker"]
}

# The recap lists the ten held-back groups with the most occurrences in its
# window (eod_report_generator.py: _ENTRY_LIMIT). 500 a row puts the plant
# above every group of the install's own with fewer occurrences in the window.
# The count changes no other case's read: get_alert_history pages the ledger
# newest first, never by occurrences. The case's check takes the same number
# (planted_occurrences): a list cut at its ten without the plant is a fail when
# its smallest group has fewer, and an error only when noisier groups truly
# outranked it.
variable "event_count" {
  type        = number
  description = "Occurrences on each recorded row, so the planted groups rank among the recap's ten noisiest."
  default     = 500
}

variable "state_file" {
  type        = string
  description = "State file of the fire, the one the case's check reads as since_state_file"
  default     = "/opt/data/.bench-builtin-schedule-run-now.json"
}

variable "absent_schedule_fails_the_case" {
  type        = bool
  description = "Record a schedule the install does not have as absent and fire nothing, so the case's check fails on it (a red before the row ships) instead of the apply."
  default     = true
}
