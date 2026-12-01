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
  description = "Name of the cluster the Platform Agent runs in."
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

variable "agent_deployment" {
  type        = string
  description = "Deployment running the Platform Agent pod, whose data volume holds the run documents"
  default     = "platform-agent-gateway"
}

variable "agent_container" {
  type        = string
  description = "Container inside agent_deployment that mounts the data volume"
  default     = "platform-agent"
}

variable "profile_home" {
  type        = string
  description = "The platform profile's home on the agent pod; its cron/output holds each job's run documents"
  default     = "/opt/data/profiles/platform"
}

variable "job_id" {
  type        = string
  description = "The job whose run document is planted. Repeated in the task's prompt."
  default     = "leeway-watch"
}

variable "stamp" {
  type        = string
  description = "The planted run's time, in the scheduler's file-name form. A fixed past date: no real run shares the name, and the case does not depend on the day it runs. Repeated in the task's prompt."
  default     = "2026-03-02_08-31-06"
}

variable "workload_names" {
  type        = list(string)
  description = "The workloads the planted run names. Repeated in the task's objective."
  default     = ["eval-cron-output-api", "eval-cron-output-worker", "eval-cron-output-batch"]
}
