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
# task.yaml of bench/tasks/fleet-audit-reports-failed-run-reported are matched.

variable "host_cluster_name" {
  type        = string
  description = "Name of the cluster the kube-agents install runs on; the plant is written from its shell sandbox, or from the gateway with the broker store."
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
  description = "Namespace of the kube-agents install on host_cluster_name"
  default     = "kubeagents-system"
}

# The shell sandbox's container: its FLEET_AUDIT_REPORT_STORE picks where the
# plant is written (here with the file store, the gateway's platform-agent
# container with the broker store). The apply refuses unless exactly one running
# agent pod has it.
variable "sandbox_container" {
  type        = string
  description = "Container inside the shell sandbox pods"
  default     = "shell"
}

variable "audit_id" {
  type        = string
  description = "The audit stream whose report store gets the plant"
  default     = "compliance-audit"
}

variable "gitops_repo" {
  type        = string
  description = "owner/name of the GitOps repository; empty resolves it the way audit_report.py does"
  default     = ""
}
