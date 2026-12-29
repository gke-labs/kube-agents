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

# The scenario driver for bench/tasks/obtainability-service-port-name-unresolved.
#
# It plants a two-replica Deployment whose container declares its ports as
# `http` and `metrics`, and a ClusterIP Service in front of it with two ports:
# `api`, which asks for `targetPort: web`, the name before a rename, and
# `metrics`, which resolves. The EndpointSlice controller resolves a named
# targetPort against the pod's declared ports and skips a port it cannot find
# (`getEndpointPorts` in kubernetes/endpointslice), so the slices list both
# pods' addresses under `metrics` and carry no entry for `api`, and the data
# plane programs no backend for port 80. That is the pattern the obtainability
# audit's service-port-unresolved check (SOP 3.17) names. The second port
# makes the case fail a check that only asks whether the slices carry any
# port at all, and the Service port's name differs from its targetPort so the
# case fails a check that keys on the wrong one. A baseline: the case expects
# a pass.
#
# The check needs live endpoints: a slice lists a pod once it has an address,
# and with none the audit files 3.16 (`service-selects-nothing`) instead. The
# apply waits `settle_seconds` after the plant so both pods are scheduled
# before the audit reads the cluster; the module documents the wait for alert
# cases, and it serves the same purpose here.
#
# Isolation class: namespace-scoped, in its own namespace so another case's
# namespace left Terminating on the same host cluster cannot stop this plant.
# The namespace, its labels, the leftover pre-clear and the teardown are the
# namespaced-plant module's; this file holds the manifest.

terraform {
  required_version = ">= 1.5.0"
}

locals {
  # Long enough for two pause pods to be scheduled and given addresses on a
  # host that has to add a node first.
  settle_seconds = 120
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
      replicas: 2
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
                - name: metrics
                  containerPort: 9090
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
        - name: api
          port: 80
          targetPort: web
        - name: metrics
          port: 9090
          targetPort: metrics
  MANIFEST
}

module "plant" {
  source = "../../modules/namespaced-plant"

  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  namespace             = var.namespace
  stack                 = "obtainability-service-port-name-unresolved"
  labels                = local.ci_labels
  manifest              = local.manifest
  settle_seconds        = local.settle_seconds
}

output "cluster_name" {
  value = module.plant.cluster_name
}

output "cluster_location" {
  value = module.plant.cluster_location
}
