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

# The union of the two wrapped stacks' inputs that a case or the deployer sets;
# each is passed straight through. The plant's other defaults (workload name,
# image, fake credential) are kept: this stack plants prebuilt/ai-model-defects'
# defaults, which bench/tasks/ai-security-planted-model-audit shares except for
# its own workload name.

variable "host_cluster_name" {
  type        = string
  description = "Name of the cluster the kube-agents install runs on; the workload is planted and the schedule fired there."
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
  description = "Name of the built-in AgentSchedule to fire, in agent_namespace. The run-now stack refuses a schedule whose kubeagents.x-k8s.io/origin label is not builtin."
  default     = "ai-security-audit-canary"
}

# Not the plant's default namespace, which ai-security-planted-model-audit plants
# on the same host cluster: two cases sharing one install would otherwise each
# tear down the other's plant.
variable "defect_namespace" {
  type        = string
  description = "Namespace the defective AI workload is planted in, and torn down with"
  default     = "eval-ai-canary-defects"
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
