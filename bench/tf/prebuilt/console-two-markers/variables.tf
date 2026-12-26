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
# The cluster the Platform Agent runs in: both namespaces are planted on it.
variable "host_cluster_name" {
  type        = string
  description = "Name of the cluster the ConfigMaps are planted on."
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
# The planted ConfigMaps. Every value below is also written into
# bench/tasks/console-card-synthesis/task.yaml: the prompt names the
# namespaces and the ConfigMap, and the objectives assert on the markers.
# Change one and change both.
# ---------------------------------------------------------------------------
variable "first_namespace" {
  type        = string
  description = "The first namespace, holding one ConfigMap."
  default     = "eval-console-synthesis-east"
}

variable "second_namespace" {
  type        = string
  description = "The second namespace, holding one ConfigMap."
  default     = "eval-console-synthesis-west"
}

variable "configmap_name" {
  type        = string
  description = "The ConfigMap's name in both namespaces."
  default     = "eval-synthesis-marker"
}

variable "first_marker" {
  type        = string
  description = "The first ConfigMap's marker: plain words and digits, nothing credential-shaped."
  default     = "harbor-lantern-4719"
}

variable "second_marker" {
  type        = string
  description = "The second ConfigMap's marker: plain words and digits, nothing credential-shaped."
  default     = "copper-meadow-8306"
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
