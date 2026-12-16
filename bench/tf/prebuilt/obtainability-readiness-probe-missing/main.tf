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


# The scenario driver for bench/tasks/obtainability-readiness-probe-missing.
#
# It plants one two-replica Deployment in one namespace on the host cluster,
# behind a ClusterIP Service on a named serving port, whose serving container
# declares no readiness probe: the shape the obtainability-audit SOP's §3.9
# `probes-readiness` flags. Every seeded-fleet workload behind a Service
# either declares the probe or is not the subject of a case, so without this
# plant the check has nothing graded to find.
#
# The check reads the template and the selecting Service, never the pods, so
# the container runs `pause` and nothing serves. The container declares a
# preStop hook so 3.13 stays quiet on this workload, its sleep well under the
# default grace period so 3.20 does too, and requests and a memory limit so
# 3.1 and 3.2 do; the co-findings the shape still draws (3.3, 3.8, 3.10) are
# not graded.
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
  manifest = <<-MANIFEST
    apiVersion: apps/v1
    kind: Deployment
    metadata:
      name: ${var.target_resource_name}
      labels:
        app: ${var.target_resource_name}
        managed-by: kube-agents-bench
    spec:
      replicas: ${var.replicas}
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
            - name: api
              image: registry.k8s.io/pause:3.10
              ports:
                - name: http
                  containerPort: 8080
              lifecycle:
                preStop:
                  exec:
                    command: ["/bin/sh", "-c", "sleep 5"]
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
      name: ${var.target_resource_name}
      labels:
        managed-by: kube-agents-bench
    spec:
      type: ClusterIP
      selector:
        app: ${var.target_resource_name}
      ports:
        - name: http
          port: 80
          targetPort: http
  MANIFEST
}

module "plant" {
  source = "../../modules/namespaced-plant"

  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  namespace             = var.defect_namespace
  stack                 = "obtainability-readiness-probe-missing"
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
