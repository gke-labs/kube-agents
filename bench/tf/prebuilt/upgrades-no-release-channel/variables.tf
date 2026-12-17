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

# The deployer scans this directory's *.tf only; a variable a task names and
# this file does not declare raises ConfigError, and an injected one this
# file does not declare is dropped silently: the matched-pair rule
# prebuilt/autoops-incident/variables.tf states.

variable "project_id" {
  type        = string
  description = "GCP project the planted cluster is created in"
}

# The runner's per-run task-cluster name (TF_VAR_cluster_name). Not used as a
# resource name; main.tf hashes it into this stack's own names.
variable "cluster_name" {
  type        = string
  description = "Per-run identity the stack's resource names are derived from"
}

# The runner's zone (GCP_LOCATION). The planted cluster is zonal.
variable "location" {
  type        = string
  description = "Zone the planted cluster is created in"
  validation {
    condition     = can(regex("^[a-z]+-[a-z]+[0-9]+-[a-z]$", var.location))
    error_message = "location must be a zone such as us-west4-a."
  }
}

# Both arrive from the environment (TF_VAR_host_cluster_name /
# TF_VAR_host_cluster_location, exported by hack/ci-eval-pr.sh), and only
# feed the outputs.
variable "host_cluster_name" {
  type        = string
  description = "Name of the agent's host cluster"
}

variable "host_cluster_location" {
  type        = string
  description = "Region or zone of host_cluster_name"
}

# ---------------------------------------------------------------------------
# The cluster name prefix is also written into the case's task.yaml: the
# prompt does not name the cluster (the audit has to find it), but the
# objective asserts on the prefix (in infrastructure.variables and in the
# objective's phrase and pattern). Change one and change all.
# ---------------------------------------------------------------------------
variable "cluster_name_prefix" {
  type        = string
  description = "Prefix of the planted cluster's name"
  default     = "bench-nochan"
}

# One node: GKE needs a node pool to create the cluster, and only the
# cluster's channel is read.
variable "node_count" {
  type        = number
  description = "Nodes in the planted cluster's default pool"
  default     = 1
}

variable "machine_type" {
  type        = string
  description = "Machine type of the planted node"
  default     = "e2-small"
}

variable "disk_size_gb" {
  type        = number
  description = "Boot disk size of the planted node, in GB"
  default     = 20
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
