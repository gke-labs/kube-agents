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

variable "host_cluster_name" {
  type        = string
  description = "Name of the cluster the kube-agents install runs on; its GitOps state ConfigMap takes the entry"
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

variable "agent_namespace" {
  type        = string
  description = "Namespace of the kube-agents install on host_cluster_name"
  default     = "kubeagents-system"
}

variable "agent_name" {
  type        = string
  description = "Name of the PlatformAgent, which names its GitOps state ConfigMap, credential broker Deployment and shell StatefulSet"
  default     = "platform-agent"
}

variable "target_repository_owner" {
  type        = string
  description = "GitHub owner of the second managed repository the stack registers; the planted workload's annotations name the same repository"
  default     = "gke-agentic"
}

variable "target_repository_name" {
  type        = string
  description = "Name of the second managed repository. No repository has this name, so the install's credential cannot reach it"
  default     = "kube-agents-evals-no-such-repository"
}
