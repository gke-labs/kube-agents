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
# raises on a task.yaml variable it does not declare, so this file and
# bench/tasks/named-profile-answers-from-a-decision-record/task.yaml are a
# matched pair.

variable "host_cluster_name" {
  type        = string
  description = "Name of the cluster the kube-agents install runs on; the registration and the watcher run happen there"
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
  description = "Name of the PlatformAgent, which names its GitOps state ConfigMap, credential broker Deployment and gateway Deployment"
  default     = "platform-agent"
}

# The context repository: a GitHub repository that the install does not
# manage (plant.py refuses one that managed_repos names) and that the
# credential broker can read at context_repository_ref. The stack commits one
# record file to that ref and deletes it at destroy. The default of each is
# empty, and plant.py refuses an empty value: no lane provides the repository
# or its token today, so a run names both.
variable "context_repository" {
  type        = string
  description = "owner/name of the context repository the record file is planted in; never a repository the install manages"
  default     = ""
}

variable "context_repository_write_token_file" {
  type        = string
  description = "File that holds a GitHub token with contents write access to context_repository"
  default     = ""
}

variable "context_repository_ref" {
  type        = string
  description = "Branch of context_repository that holds the record file; the registration pins the broker's reads to it"
  default     = "main"
}

variable "prow_build_id" {
  type        = string
  description = "Prow BUILD_ID of the run creating this fixture; part of the planted-for word of the record file"
  default     = ""
}
