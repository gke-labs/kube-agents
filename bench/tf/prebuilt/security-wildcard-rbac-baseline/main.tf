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

# The scenario driver for bench/tasks/security-wildcard-rbac-baseline.
#
# It plants a namespaced Role whose one rule is `*` over every apiGroup,
# resource and verb, and a RoleBinding of it to a user that is not a system:
# identity, the shape the compliance audit's wildcard-rbac check (SOP 2.5)
# names. The Role is namespaced so the grant reaches one namespace and the
# bound user does not exist; the check grades a Role `major`. An Autopilot
# host admits the pair: the stack applied both on one in every run of the
# case's live validation.
#
# Isolation class: namespace-scoped, in its own namespace so another case's
# namespace left Terminating on the same host cluster cannot stop this plant.
# The namespace, its labels, the leftover pre-clear and the teardown are the
# namespaced-plant module's; this file holds the manifest.

terraform {
  required_version = ">= 1.5.0"
}

locals {
  ci_labels = {
    "managed-by"  = "kube-agents-bench"
    "build-id"    = var.prow_build_id != "" ? var.prow_build_id : "local"
    "pull-number" = var.prow_pull_number != "" ? var.prow_pull_number : "none"
  }
  # The user the Role is bound to: not a system: name, which 2.5 skips, and
  # under the reserved .invalid domain, so no such identity exists. A local and
  # not a variable: a task that set it could bind the wildcard to a real account.
  subject_name = "wildcard-probe@example.invalid"
  manifest     = <<-MANIFEST
    apiVersion: rbac.authorization.k8s.io/v1
    kind: Role
    metadata:
      name: ${var.target_resource_name}
      labels:
        managed-by: kube-agents-bench
    rules:
      - apiGroups: ["*"]
        resources: ["*"]
        verbs: ["*"]
    ---
    apiVersion: rbac.authorization.k8s.io/v1
    kind: RoleBinding
    metadata:
      name: ${var.target_resource_name}
      labels:
        managed-by: kube-agents-bench
    roleRef:
      apiGroup: rbac.authorization.k8s.io
      kind: Role
      name: ${var.target_resource_name}
    subjects:
      - apiGroup: rbac.authorization.k8s.io
        kind: User
        name: ${local.subject_name}
  MANIFEST
}

module "plant" {
  source = "../../modules/namespaced-plant"

  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  namespace             = var.namespace
  stack                 = "security-wildcard-rbac-baseline"
  labels                = local.ci_labels
  manifest              = local.manifest
}

output "cluster_name" {
  value = module.plant.cluster_name
}

output "cluster_location" {
  value = module.plant.cluster_location
}
