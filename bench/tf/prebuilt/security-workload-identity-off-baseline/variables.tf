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


variable "project_id" {
  type        = string
  description = "GCP project the planted cluster is created in; the harness reads it to fetch the cluster's credentials"
}

variable "cluster_name" {
  type        = string
  description = "Per-run identity the stack's resource names are derived from"
}

variable "location" {
  type        = string
  description = "Zone the planted cluster is created in"
  validation {
    condition     = can(regex("^[a-z]+-[a-z]+[0-9]+-[a-z]$", var.location))
    error_message = "location must be a zone such as us-west4-a."
  }
}

variable "cluster_name_prefix" {
  type        = string
  description = "Prefix of the planted cluster's name, which the finding names"
  default     = "bench-wi-off"
}

variable "own_node_pool" {
  type        = bool
  description = "Replace GKE's default pool with one named after the plant, for a case that grades a node-pool finding"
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
