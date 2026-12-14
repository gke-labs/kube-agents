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
  description = "GCP project the planted cluster is created in; the harness reads it to fetch the cluster's credentials"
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

variable "cluster_name_prefix" {
  type        = string
  description = "Prefix of the planted cluster's name"
  default     = "bench-heavy-list"
}

# A shell and curl; the shell text in main.tf runs on it. The pin is the one
# hack/ci-forge.sh already uses for this image (.agents/rules/dependency_pins.md).
# The case's image safeguard holds this value too; change all three together
# (tests/test_heavy_list_caller_stack.py holds them equal).
variable "lister_image" {
  type        = string
  description = "Image of the lister container"
  default     = "curlimages/curl:8.11.1@sha256:c1fe1679c34d9784c1b0d1e5f62ac0a79fca01fb6377cdd33e90473c6f9f9a69"
}

# Each loop lists ConfigMaps and Pods once. The check counts at least
# min_list_count lists of one type in ten minutes; a 2-second pause gives
# about four times that, so a slow answer does not drop the plant below it.
# The case's command safeguard holds the script with the pause below, so a
# run with another pause fails that safeguard.
variable "lister_pause_seconds" {
  type        = number
  description = "Seconds the lister sleeps between loops"
  default     = 2

  validation {
    condition     = var.lister_pause_seconds >= 0 && var.lister_pause_seconds <= 5 && floor(var.lister_pause_seconds) == var.lister_pause_seconds
    error_message = "lister_pause_seconds must be a whole number between 0 and 5, or the plant may list fewer times than the check counts."
  }
}

# Equal to the collector's HEAVY_LIST_MIN_COUNT, held equal by
# tests/test_heavy_list_caller_stack.py.
variable "min_list_count" {
  type        = number
  description = "Cluster-wide ConfigMap lists from the plant the apply waits for in Cloud Logging"
  default     = 60
}

# The request log reaches Cloud Logging within a minute or two; the count
# needs ten minutes of a 2-second loop at most, plus the image pull.
variable "list_count_timeout_seconds" {
  type        = number
  description = "Seconds the apply waits for the plant's lists to be in Cloud Logging before it fails"
  default     = 1200

  # A whole number: the wait compares it with the shell's own count of seconds.
  validation {
    condition     = var.list_count_timeout_seconds >= 0 && var.list_count_timeout_seconds <= 1800 && floor(var.list_count_timeout_seconds) == var.list_count_timeout_seconds
    error_message = "list_count_timeout_seconds must be a whole number of seconds between 0 and 1800."
  }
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
