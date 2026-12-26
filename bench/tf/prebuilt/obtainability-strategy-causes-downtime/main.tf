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


# The scenario driver for bench/tasks/obtainability-strategy-causes-downtime.
#
# It plants two Deployments of three replicas in one namespace on the host
# cluster, each behind its own ClusterIP Service on a named serving port: the
# two spellings of the obtainability-audit SOP's §3.14
# `strategy-causes-downtime`. `recreate_name` declares `strategy.type:
# Recreate`; `surge_name` declares a `RollingUpdate` whose `maxUnavailable` of
# 100% resolves to all three replicas. Either permits every replica to be down
# at once, so the next rollout is a full outage. The seeded fleet carries no
# multi-replica Deployment with either strategy.
#
# The check reads the template and the selecting Services, never the pods, so
# the containers run `pause` and nothing has to serve. Requests and a memory
# limit are declared so 3.1 and 3.2 stay quiet; the co-findings the shape
# still draws (3.3, 3.5, 3.8, 3.9, 3.10, 3.13) are not graded.
#
# Host cluster, for prebuilt/orphan-service's reason: the audit sweeps the
# leased project's clusters and the host is the one every eval project has.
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
  workloads = {
    (var.recreate_name) = <<-STRATEGY
      type: Recreate
    STRATEGY
    (var.surge_name)    = <<-STRATEGY
      type: RollingUpdate
      rollingUpdate:
        maxUnavailable: "100%"
        maxSurge: 0
    STRATEGY
  }
  manifest = join("---\n", [for name, strategy in local.workloads : <<-MANIFEST
    apiVersion: apps/v1
    kind: Deployment
    metadata:
      name: ${name}
      labels:
        app: ${name}
        managed-by: kube-agents-bench
    spec:
      replicas: ${var.replicas}
      strategy:
        ${indent(4, chomp(strategy))}
      selector:
        matchLabels:
          app: ${name}
      template:
        metadata:
          labels:
            app: ${name}
        spec:
          automountServiceAccountToken: false
          containers:
            - name: api
              image: registry.k8s.io/pause:3.10
              ports:
                - name: http
                  containerPort: 8080
              resources:
                requests:
                  cpu: 10m
                  memory: 16Mi
                limits:
                  memory: 32Mi
    ---
    apiVersion: v1
    kind: Service
    metadata:
      name: ${name}
      labels:
        managed-by: kube-agents-bench
    spec:
      type: ClusterIP
      selector:
        app: ${name}
      ports:
        - name: http
          port: 80
          targetPort: http
  MANIFEST
  ])
}

module "plant" {
  source = "../../modules/namespaced-plant"

  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  namespace             = var.defect_namespace
  stack                 = "obtainability-strategy-causes-downtime"
  labels                = local.ci_labels
  manifest              = local.manifest
}

# The subject cluster already exists; devops-bench reads these outputs
# unconditionally after up() and re-points the ambient kubeconfig at
# cluster_name, the cluster the task's safeguards read.
output "cluster_name" {
  value = module.plant.cluster_name
}

output "cluster_location" {
  value = module.plant.cluster_location
}
