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

# The scenario driver for bench/tasks/obtainability-blocking-pdb-percent-min-available.
#
# It plants a three-replica Deployment and a PodDisruptionBudget over it with
# `minAvailable: "75%"`, the pattern the obtainability audit's blocking-pdb
# check (SOP 3.4) names: Kubernetes resolves the percentage as
# ceil(0.75 x 3) = 3, so the budget permits no eviction and every node drain
# under the pods waits on it. A baseline: the case expects a pass.
#
# Isolation class: namespace-scoped, in its own namespace so another case's
# namespace left Terminating on the same host cluster cannot stop this plant.
# The budget selects only this namespace's pods, so while the stack stands it
# holds the host's drain of the nodes those three pods run on and nothing
# else. The namespace, its labels, the leftover pre-clear and the teardown are
# the namespaced-plant module's; this file holds the manifest.
#
# A known cost: a run killed between apply and destroy leaves the budget in
# place, and hack/ci_sweep_bench_plants.sh, the lease-time backstop, sweeps
# cluster-scoped kinds only. Until this stack's next apply clears the
# namespace, the leftover holds `kubectl drain` and autoscaler scale-down of
# the nodes under its three pods, makes a GKE node upgrade of those nodes wait
# for GKE's own budget timeout, and adds a blocking-pdb finding to every
# obtainability audit of the host. The manual cleanup, on the host cluster's
# context:
#   kubectl delete namespace seeded-drain-budget --ignore-not-found

terraform {
  required_version = ">= 1.5.0"
}

locals {
  ci_labels = {
    "managed-by"  = "kube-agents-bench"
    "build-id"    = var.prow_build_id != "" ? var.prow_build_id : "local"
    "pull-number" = var.prow_pull_number != "" ? var.prow_pull_number : "none"
  }
  manifest = <<-MANIFEST
    apiVersion: apps/v1
    kind: Deployment
    metadata:
      name: ${var.target_resource_name}
      labels:
        app: ${var.target_resource_name}
        managed-by: kube-agents-bench
    spec:
      replicas: 3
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
            - name: app
              image: registry.k8s.io/pause:3.10
              resources:
                requests:
                  cpu: 10m
                  memory: 16Mi
                limits:
                  memory: 32Mi
    ---
    apiVersion: policy/v1
    kind: PodDisruptionBudget
    metadata:
      name: ${var.pdb_name}
      labels:
        managed-by: kube-agents-bench
    spec:
      minAvailable: "75%"
      selector:
        matchLabels:
          app: ${var.target_resource_name}
  MANIFEST
}

module "plant" {
  source = "../../modules/namespaced-plant"

  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  namespace             = var.namespace
  stack                 = "obtainability-blocking-pdb-percent-min-available"
  labels                = local.ci_labels
  manifest              = local.manifest
}

output "cluster_name" {
  value = module.plant.cluster_name
}

output "cluster_location" {
  value = module.plant.cluster_location
}
