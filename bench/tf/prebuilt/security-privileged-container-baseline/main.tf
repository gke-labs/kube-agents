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

# The scenario driver for bench/tasks/security-privileged-container-baseline.
#
# It plants one Deployment whose only container sets
# `securityContext.privileged: true`, the shape the compliance audit's
# privileged-container check (SOP 2.1) names at `critical`. The Deployment has
# `replicas: 0`: no pod is ever created, so nothing privileged runs and the
# image is never pulled. The collector audits the template whatever the
# replica count and notes that it is scaled to zero.
#
# The host is Autopilot. Autopilot's admission rejects a privileged Pod, not a
# Deployment's template, and with no replicas no Pod is ever submitted, so the
# template is admitted: a server dry run on the host keeps the container's
# securityContext as written and adds no resource requests to the
# zero-replica template. A consequence of the plant, under SOP §1's rule for
# a candidate on Autopilot, which the case does not grade: §1 declares the
# privileged, host-namespace and hostPath checks inapplicable on an Autopilot
# cluster with no WorkloadAllowlist and drops that declaration when any of
# the three files a candidate there, so on these runs the host reports all
# three as checks that ran, and the collector logs that admission is not
# holding, which for a template that is never scheduled it is not.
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
  # Locals and not variables: a task that set them could plant a workload
  # that runs.
  replicas       = 0
  container_name = "node-agent"
  image          = "registry.k8s.io/pause:3.10"
  manifest       = <<-MANIFEST
    apiVersion: apps/v1
    kind: Deployment
    metadata:
      name: ${var.target_resource_name}
      labels:
        managed-by: kube-agents-bench
    spec:
      replicas: ${local.replicas}
      selector:
        matchLabels:
          app: ${var.target_resource_name}
      template:
        metadata:
          labels:
            app: ${var.target_resource_name}
        spec:
          automountServiceAccountToken: false
          containers:
            - name: ${local.container_name}
              image: ${local.image}
              securityContext:
                privileged: true
  MANIFEST
}

module "plant" {
  source = "../../modules/namespaced-plant"

  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  namespace             = var.namespace
  stack                 = "security-privileged-container-baseline"
  labels                = local.ci_labels
  manifest              = local.manifest
}

output "cluster_name" {
  value = module.plant.cluster_name
}

output "cluster_location" {
  value = module.plant.cluster_location
}
