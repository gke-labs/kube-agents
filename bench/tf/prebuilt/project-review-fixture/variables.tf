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
# raises on a task.yaml variable it does not declare. A case on this stack
# passes `variant`; CI injects the cluster, the GitOps repository and the write
# token's file.

variable "host_cluster_name" {
  type        = string
  description = "Name of the cluster the kube-agents install runs on; the review's schedule is fired there."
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

  validation {
    condition     = can(regex("^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$", var.agent_namespace))
    error_message = "agent_namespace must be a DNS-1123 label."
  }
}

variable "gitops_repo" {
  type        = string
  description = "owner/name of the install's GitOps repository, where provisioning opened the stalled and uncited issues and where the F variants plant their incidents and fix"
  default     = ""
}

variable "project_repo" {
  type        = string
  description = "owner/name of the install's project repository. Empty: the GitOps repository's name with its -infra suffix replaced by -project, as provisioning names it."
  default     = ""
}

variable "bench_gitops_write_token_file" {
  type        = string
  description = "File that holds a GitHub token with write access to gitops_repo"
  default     = ""
}

variable "variant" {
  type        = string
  description = "d (one review), e (two reviews, nothing planted between), f_one (incidents and a merged fix planted) or f_capped (the same, from a state naming five unrecorded candidates)"

  validation {
    condition     = contains(["d", "e", "f_one", "f_capped"], var.variant)
    error_message = "variant must be d, e, f_one or f_capped."
  }
}

variable "prow_build_id" {
  type        = string
  description = "Prow BUILD_ID of the run; part of the mark on what the stack plants"
  default     = ""
}
