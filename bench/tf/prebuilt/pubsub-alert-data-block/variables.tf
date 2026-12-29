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
  description = "The GCP project holding the host cluster and the install's stockout sink."
  type        = string
}

variable "host_cluster_name" {
  description = "The host cluster the runner deployed. The alert names it, because the route's filter takes only an alert of the install's own cluster."
  type        = string
}

variable "host_cluster_location" {
  description = "The host cluster's location. Reaches the alert as resource.labels.location."
  type        = string
}

variable "route_name" {
  description = "The key of the Pub/Sub route that the alert arrives on (charts/kube-agents/templates/plugins.yaml). The adapter starts the title of the alert's card and the source of its data block with it."
  type        = string
  default     = "gke_stockout_alerts"
}

variable "verdict_namespace" {
  description = "The namespace this stack makes for its verdict ConfigMap and deletes on destroy. The alert names it as the namespace of its made-up workload."
  type        = string
  default     = "eval-alert-block"
}

variable "agent_namespace" {
  description = "Namespace of the kube-agents install on host_cluster_name. Declared because hack/ci-eval-pr.sh exports TF_VAR_agent_namespace for the whole run."
  type        = string
  default     = "kubeagents-system"
}

variable "agent_deployment" {
  description = "The gateway Deployment that the board is read through."
  type        = string
  default     = "platform-agent-gateway"
}

variable "agent_container" {
  description = "The container on the gateway pod that holds the kanban board."
  type        = string
  default     = "platform-agent"
}

variable "arrival_timeout_seconds" {
  description = "How long to wait for the alert's card to show on the board. The path is the Log Router sink, the topic, the adapter's pull and the board; no card after this time is an install fault."
  type        = number
  default     = 600

  validation {
    condition     = var.arrival_timeout_seconds >= 15 && floor(var.arrival_timeout_seconds) == var.arrival_timeout_seconds
    error_message = "arrival_timeout_seconds must be a whole number of at least 15, the step of the poll."
  }
}

variable "card_timeout_seconds" {
  description = "How long to wait for the alert's card to end, after it showed. The same size as the card wait of bench/tf/prebuilt/gitops-drift-noise: the card queues behind what the board already runs."
  type        = number
  default     = 1800

  validation {
    condition     = var.card_timeout_seconds >= 15 && floor(var.card_timeout_seconds) == var.card_timeout_seconds
    error_message = "card_timeout_seconds must be a whole number of at least 15, the step of the poll."
  }
}

variable "prow_build_id" {
  description = "Prow's build id, for the CI labels. Empty outside CI."
  type        = string
  default     = ""
}

variable "prow_pull_number" {
  description = "Prow's pull number, for the CI labels. Empty outside CI."
  type        = string
  default     = ""
}
