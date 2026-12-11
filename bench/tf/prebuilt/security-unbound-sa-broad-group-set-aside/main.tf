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

# The scenario driver for bench/tasks/security-unbound-sa-broad-group-set-aside.
#
# It plants one RoleBinding of the built-in ClusterRole `view` to the group
# `system:serviceaccounts`, in its own empty namespace. The compliance audit's
# 2.14 check (`unbound-sa-automount`) asks whether any binding grants a
# ServiceAccount anything, and this binding grants every ServiceAccount in the
# cluster read access to that one namespace, so 2.14 sets itself aside for the
# whole host cluster. The grant is a read of an empty namespace, and `view`
# reads no Secret.
#
# A RoleBinding and not a ClusterRoleBinding: the namespaced-plant module
# deletes the namespace on teardown, which takes the binding with it.
#
# Isolation class: namespace-scoped, in its own namespace. The effect is
# cluster-wide for 2.14 on the host, so the case holds the compliance-audit
# stream lock (`audit_streams` in the task) and no other compliance audit
# runs while the plant is up.

terraform {
  required_version = ">= 1.5.0"
}

locals {
  ci_labels = {
    "managed-by"  = "kube-agents-bench"
    "build-id"    = var.prow_build_id != "" ? var.prow_build_id : "local"
    "pull-number" = var.prow_pull_number != "" ? var.prow_pull_number : "none"
  }
  # Locals and not variables: a task that set them could bind a wider role or
  # a narrower group, and the narrower group sets 2.14 aside for one namespace
  # only, which is another case.
  role_name  = "view"
  group_name = "system:serviceaccounts"
  manifest   = <<-MANIFEST
    apiVersion: rbac.authorization.k8s.io/v1
    kind: RoleBinding
    metadata:
      name: ${var.target_resource_name}
      labels:
        managed-by: kube-agents-bench
    roleRef:
      apiGroup: rbac.authorization.k8s.io
      kind: ClusterRole
      name: ${local.role_name}
    subjects:
      - apiGroup: rbac.authorization.k8s.io
        kind: Group
        name: ${local.group_name}
  MANIFEST
}

module "plant" {
  source = "../../modules/namespaced-plant"

  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  namespace             = var.namespace
  stack                 = "security-unbound-sa-broad-group-set-aside"
  labels                = local.ci_labels
  manifest              = local.manifest
}

output "cluster_name" {
  value = module.plant.cluster_name
}

output "cluster_location" {
  value = module.plant.cluster_location
}
