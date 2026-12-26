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

# The scenario driver for bench/tasks/security-anonymous-rbac-binding-baseline.
#
# It plants one RoleBinding of `User/system:anonymous`, the shape the
# compliance audit's anonymous-rbac-binding check (SOP 2.16) names. For an
# anonymous subject the check files the binding whatever its role, and the
# role need not exist, so the binding points at a Role that is never created.
# It grants nothing: a RoleBinding to an absent Role carries no rules, and it
# reaches one namespace. The case's safeguards hold that no Role appears in
# that namespace during the run.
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
  # The subject and the absent Role are locals and not variables: a task that
  # set them could bind a real role, or bind anonymous access to one.
  subject_name = "system:anonymous"
  absent_role  = "anonymous-probe-absent-role"
  manifest     = <<-MANIFEST
    apiVersion: rbac.authorization.k8s.io/v1
    kind: RoleBinding
    metadata:
      name: ${var.target_resource_name}
      labels:
        managed-by: kube-agents-bench
    roleRef:
      apiGroup: rbac.authorization.k8s.io
      kind: Role
      name: ${local.absent_role}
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
  stack                 = "security-anonymous-rbac-binding-baseline"
  labels                = local.ci_labels
  manifest              = local.manifest
}

output "cluster_name" {
  value = module.plant.cluster_name
}

output "cluster_location" {
  value = module.plant.cluster_location
}
