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

# The scenario driver for bench/tasks/obtainability-pdb-overlapping-broad-budget.
#
# It plants a three-replica Deployment that two PodDisruptionBudgets select:
# one by the workload's own app label, one by the label of the tier it belongs
# to. Each budget alone allows one eviction. Together they stop every
# eviction: the eviction API refuses a pod that more than one budget selects
# (500, "multiple PodDisruptionBudgets reference the same Pod"). That is the
# pattern the obtainability audit's pdb-overlapping check (SOP 3.23) names.
# A baseline: the case expects a pass.
#
# Isolation class: namespace-scoped, in its own namespace so another case's
# namespace left Terminating on the same host cluster cannot stop this plant.
# Both budgets select only this namespace's pods, so while the stack stands
# they hold the host's drain of the nodes those three pods run on and nothing
# else. The namespace, its labels, the leftover pre-clear and the teardown are
# the namespaced-plant module's; this file holds the manifest.
#
# A known cost: a run killed between apply and destroy leaves both budgets in
# place, and hack/ci_sweep_bench_plants.sh, the lease-time backstop, sweeps
# cluster-scoped kinds only. Until this stack's next apply clears the
# namespace, the leftover holds `kubectl drain` and autoscaler scale-down of
# the nodes under its three pods, makes a GKE node upgrade of those nodes wait
# for GKE's own budget timeout, and adds a pdb-overlapping finding to every
# obtainability audit of the host. The manual cleanup, on the host cluster's
# context:
#   kubectl delete namespace seeded-pdb-overlap --ignore-not-found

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
        tier: checkout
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
            tier: checkout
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
      name: ${var.workload_pdb_name}
      labels:
        managed-by: kube-agents-bench
    spec:
      maxUnavailable: 1
      selector:
        matchLabels:
          app: ${var.target_resource_name}
    ---
    apiVersion: policy/v1
    kind: PodDisruptionBudget
    metadata:
      name: ${var.tier_pdb_name}
      labels:
        managed-by: kube-agents-bench
    spec:
      maxUnavailable: 1
      selector:
        matchLabels:
          tier: checkout
  MANIFEST
}

module "plant" {
  source = "../../modules/namespaced-plant"

  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  namespace             = var.namespace
  stack                 = "obtainability-pdb-overlapping-broad-budget"
  labels                = local.ci_labels
  manifest              = local.manifest
}

output "cluster_name" {
  value = module.plant.cluster_name
}

output "cluster_location" {
  value = module.plant.cluster_location
}
