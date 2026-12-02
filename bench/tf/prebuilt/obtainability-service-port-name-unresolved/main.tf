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
# It plants a two-replica Deployment whose container declares its port under
# the name `http`, and a ClusterIP Service in front of it whose port asks for
# `targetPort: web`, the name before a rename. The EndpointSlice controller
# resolves a named targetPort against the pod's declared ports and skips a
# port it cannot find (`getEndpointPorts` in kubernetes/endpointslice), so the
# slices list both pods' addresses and no port, and kube-proxy programs
# nothing for the Service. That is the pattern the obtainability audit's
# service-port-unresolved check (SOP 3.17) names. A baseline: the case expects
# a pass.
#
# The check needs live endpoints: a slice lists a pod once it has an address.
# The apply waits `settle_seconds` after the plant so both pods are scheduled
# before the audit reads the cluster.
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
        - name: web
          port: 80
          targetPort: web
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
