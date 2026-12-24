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
# passes `schedule` and may pass the waits.

variable "host_cluster_name" {
  type        = string
  description = "Name of the cluster the kube-agents install runs on; the schedule is fired there."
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
  description = "Namespace of the kube-agents install on host_cluster_name, where its AgentSchedules are"
  default     = "kubeagents-system"

  validation {
    condition     = can(regex("^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$", var.agent_namespace))
    error_message = "agent_namespace must be a namespace name: a DNS-1123 label."
  }
}

variable "agent_deployment" {
  type        = string
  description = "Deployment running the gateway pod, whose agent container holds the state file"
  default     = "platform-agent-gateway"

  validation {
    condition     = can(regex("^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$", var.agent_deployment))
    error_message = "agent_deployment must be a Deployment name: a DNS-1123 label."
  }
}

variable "agent_container" {
  type        = string
  description = "Container inside agent_deployment that mounts the agent's data volume"
  default     = "platform-agent"

  validation {
    condition     = can(regex("^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$", var.agent_container))
    error_message = "agent_container must be a container name: a DNS-1123 label."
  }
}

variable "schedule" {
  type        = string
  description = "Name of the built-in AgentSchedule to fire, in agent_namespace. The stack refuses a schedule whose kubeagents.x-k8s.io/origin label is not builtin."

  validation {
    condition     = can(regex("^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$", var.schedule))
    error_message = "schedule must be an AgentSchedule name: a DNS-1123 label."
  }
}

variable "absent_schedule_fails_the_case" {
  type        = bool
  description = "Record a schedule the install does not have as absent in the state file and fire nothing, so the case's checks fail on it, instead of failing the apply. For a case written before the row it grades ships."
  default     = false
}

variable "idle_wait" {
  type        = number
  description = "Seconds to wait for a run of the schedule already in flight or claimed to settle before firing"
  default     = 1800
}

variable "run_wait" {
  type        = number
  description = "Seconds to wait for the fired run to end; a full audit on the eval fleet takes up to the audit band"
  default     = 2700
}

variable "delivery_wait" {
  type        = number
  description = "Seconds to wait, after the run ends, for the gateway to say how its report was delivered; the operator asks for ten minutes after a run ends"
  default     = 660
}

variable "state_file" {
  type        = string
  description = "Path, in the gateway's agent container, of the file this apply records the fire in: what a case reads as since_state_file. A stack that fires the same schedule twice gives each fire its own."
  default     = "/opt/data/.bench-builtin-schedule-run-now.json"

  validation {
    condition     = can(regex("^/opt/data/\\.bench-[a-z0-9-]+\\.json$", var.state_file))
    error_message = "state_file must be /opt/data/.bench-<name>.json."
  }
}
