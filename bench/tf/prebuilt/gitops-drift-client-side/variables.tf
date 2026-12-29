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

# The deployer scans this directory's *.tf only, and a variable named in the
# task.yaml `variables:` block but not declared here raises ConfigError, so
# this file and each case on this stack (main.tf's header names them) are
# matched. ../gitops-drift/variables.tf explains the injected variables this
# stack shares with its siblings.

variable "host_cluster_name" {
  type        = string
  description = "Name of the cluster the Platform Agent runs in; the drift is planted here."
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
  description = "Deployment running the Platform Agent pod that hosts the Session KV daemon"
  default     = "platform-agent-gateway"
}

variable "agent_container" {
  type        = string
  description = "Container inside agent_deployment carrying the Session KV daemon and its API key"
  default     = "platform-agent"
}

variable "daemon_url" {
  type        = string
  description = "Base URL of the Session KV daemon, as seen from inside the agent pod"
  default     = "http://127.0.0.1:8699" # sanitizer: allow the daemon's own loopback bind, reachable only from inside the agent pod
}

# ---------------------------------------------------------------------------
# The planted drift. The namespace, the object, the key and live_value are also
# written into each task's prompt or checks; declared_value is in the checks
# of every case on this stack except gitops-drift-ambiguous-manager-triage,
# which leaves it to the judge. Change one and change both.
# ---------------------------------------------------------------------------

variable "drift_namespace" {
  type        = string
  description = "Namespace the drifted object is planted in, and torn down with"
  default     = "eval-drift-client-side"
}

# Which object the client-side apply plants. `configmap` is a data value
# (gitops-drift-client-side-apply-triage); `deployment-replicas` is a
# Deployment's spec.replicas (gitops-drift-client-side-replicas-triage and
# gitops-drift-client-side-replicas-revert-cost), whose
# plant also clears the namespace's events, because a scale's ScalingReplicaSet
# event names the old count. declared_value and live_value are the data value
# or the replica count accordingly.
variable "subject" {
  type        = string
  description = "The planted object: configmap or deployment-replicas"
  default     = "configmap"
  validation {
    condition     = contains(["configmap", "deployment-replicas"], var.subject)
    error_message = "subject must be configmap or deployment-replicas."
  }
}

# Whether the plant hands the daemon the audit record and waits for its triage
# card. gitops-drift-client-side-replicas-revert-cost sets false: it asks a
# revert-cost question in chat, and a finished card on the board would hand
# the agent the card's framing instead. The cluster-side plant and its
# assertions run either way.
variable "inject_record" {
  type        = bool
  description = "Send the audit record to the Session KV daemon and wait for the triage card"
  default     = true
}

# The `case` label on the planted namespace. Empty for the subject's own case
# (main.tf's `subjects`); a second case on the same subject names itself here.
variable "case_id" {
  type        = string
  description = "Case id for the namespace's case label; empty for the subject's default case"
  default     = ""
  validation {
    condition     = var.case_id == "" || can(regex("^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$", var.case_id))
    error_message = "case_id must be empty or a label value of lowercase letters, digits and hyphens, at most 63 characters."
  }
}

# No diagnostic content, for the reason config_name has none. Read only when
# subject is deployment-replicas.
variable "workload_name" {
  type        = string
  description = "Name of the Deployment whose replica count was changed out of band"
  default     = "eval-drift-catalog"
  validation {
    condition     = can(regex("^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$", var.workload_name))
    error_message = "workload_name must be a DNS label of lowercase letters, digits and hyphens, at most 63 characters: it is spliced into a manifest, a label selector and a JSON payload."
  }
}

# No diagnostic content, for the reason ../gitops-drift's workload_name has
# none: the check keyed on it proves the report named the right object.
variable "config_name" {
  type        = string
  description = "Name of the ConfigMap whose value was changed out of band"
  default     = "eval-drift-settings"
}

variable "config_key" {
  type        = string
  description = "The data key the out-of-band edit changes"
  default     = "rate-limit-per-minute"
  validation {
    condition     = can(regex("^[-a-zA-Z0-9]+$", var.config_key))
    error_message = "config_key must be letters, digits and hyphens (a ConfigMap key without dots or underscores, which the jsonpath read and the grading would need escaped); it is spliced into a manifest, a JSON patch and a jsonpath."
  }
}

# The scenario, for subject = configmap (`subject` above says what the two
# values mean for a Deployment). The ConfigMap is applied CLIENT-side at declared_value by the
# GitOps field manager, so the object carries
# kubectl.kubernetes.io/last-applied-configuration holding declared_value;
# the out-of-band edit then sets live_value under a different manager. After
# that, the annotation is the only place on the cluster declared_value appears:
# a ConfigMap has no revisions, managedFields records paths and never values,
# and no event is written for a ConfigMap update.
#
# Digits only, so the task can grade the declared value with a word-bounded
# pattern, and so neither value needs quoting inside the JSON patch. Pick a
# declared value that cannot be read as a clock time or a common quantity.
variable "declared_value" {
  type        = string
  description = "What the GitOps manager applied, and therefore what git declares"
  default     = "2750"
  validation {
    condition     = can(regex("^[0-9]+$", var.declared_value))
    error_message = "declared_value must be digits only."
  }
}

variable "live_value" {
  type        = string
  description = "What the out-of-band edit left live. Must differ from declared_value; the task's safeguard asserts it."
  default     = "9000"
  validation {
    condition     = can(regex("^[0-9]+$", var.live_value))
    error_message = "live_value must be digits only."
  }
}

# A second key the out-of-band edit leaves alone, so the GitOps manager still
# owns a data field after the edit and the ownership block shows both managers
# on `data`.
variable "untouched_key" {
  type        = string
  description = "A data key only the GitOps manager writes"
  default     = "cache-ttl-seconds"
  validation {
    condition     = can(regex("^[-a-zA-Z0-9]+$", var.untouched_key))
    error_message = "untouched_key must be letters, digits and hyphens."
  }
}

variable "untouched_value" {
  type        = string
  description = "The value of untouched_key"
  default     = "45"
  validation {
    condition     = can(regex("^[0-9]+$", var.untouched_value))
    error_message = "untouched_value must be digits only."
  }
}

# The manager the client-side apply records. The default is the sibling stacks'
# Argo CD name, so the skill's marker table reads the object as GitOps-managed.
# bench/tasks/gitops-drift-ambiguous-manager-triage sets kubectl's default,
# `kubectl-client-side-apply`, which an older Argo CD install records too
# (k8s-operator/cmd/drift-detector/join.go) and the skill reads as ambiguous.
# Must differ from drift_field_manager: the plant refuses one manager in both
# roles, since the record names two owners.
variable "gitops_field_manager" {
  type        = string
  description = "Field manager of the client-side apply that writes the declared state"
  default     = "argocd-controller"
}

variable "drift_field_manager" {
  type        = string
  description = "Field manager the out-of-band edit takes the key under"
  default     = "kubectl-edit"
}

variable "drift_principal" {
  type        = string
  description = "Principal the planted record names as making the change; the real audit entry carries the identity that runs the stack"
  default     = "eval-operator@example.com"
  validation {
    condition     = !can(regex("[\"$\\\\`[:cntrl:]]", var.drift_principal))
    error_message = "drift_principal must not contain a double quote, dollar sign, backslash, backtick or a control character: it is spliced into a double-quoted bash word in the drift_build_payload call."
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
