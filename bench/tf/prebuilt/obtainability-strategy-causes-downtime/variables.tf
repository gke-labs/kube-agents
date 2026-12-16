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
# file does not declare is dropped silently — the matched-pair rule
# prebuilt/autoops-incident/variables.tf states.

variable "host_cluster_name" {
  type        = string
  description = "Name of the cluster the Deployments are planted on."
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

# ---------------------------------------------------------------------------
# The planted Deployments. Every value below is also written into
# bench/tasks/obtainability-strategy-causes-downtime/task.yaml: the prompt
# does not name them, but the objectives and safeguards assert on them.
# Change one and change both.
# ---------------------------------------------------------------------------

variable "defect_namespace" {
  type        = string
  description = "Namespace the Deployments are planted in, and torn down with"
  default     = "eval-recreate"
}

variable "recreate_name" {
  type        = string
  description = "Name of the Deployment, and its Service, that declares strategy.type Recreate"
  default     = "stock-api"
}

variable "surge_name" {
  type        = string
  description = "Name of the Deployment, and its Service, whose RollingUpdate maxUnavailable is 100%"
  default     = "price-api"
}

# More than one, or the check stands down (a single replica is 3.11's), and
# the same on both Deployments.
variable "replicas" {
  type        = number
  description = "Replica count of both Deployments"
  default     = 3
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
