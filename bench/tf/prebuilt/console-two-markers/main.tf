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


# The scenario driver for bench/tasks/console-card-synthesis (#10581).
#
# It plants ONE ConfigMap in EACH of two otherwise empty namespaces on the host
# cluster, each holding a marker value (plain words and digits, nothing
# credential-shaped, so no scrubber masks it). The case asks for both values in
# one reply: two independent lookups, which the Planning Agent files as cards,
# so the console turn must wait for both and synthesise them.
#
# Nothing runs. A ConfigMap schedules no pod, pulls no image and opens no port.
# Each namespace, its credentials and its teardown are
# bench/tf/modules/namespaced-plant's: a leftover from an earlier run is cleared
# first, a failed apply deletes what it created, and nothing else is touched.

terraform {
  required_version = ">= 1.5.0"
  required_providers {
    null = {
      source  = "hashicorp/null"
      version = ">= 3.0.0"
    }
  }
}

locals {
  stack = "console-two-markers"
  ci_labels = {
    "managed-by"  = "kube-agents-bench"
    "build-id"    = var.prow_build_id != "" ? var.prow_build_id : "local"
    "pull-number" = var.prow_pull_number != "" ? var.prow_pull_number : "none"
  }
  # Values are jsonencode()d: a JSON string is a YAML string, whatever it holds.
  manifests = {
    first  = { namespace = var.first_namespace, marker = var.first_marker }
    second = { namespace = var.second_namespace, marker = var.second_marker }
  }
}

# Two plants, the second after the first: each runs `gcloud container clusters
# get-credentials`, and two at once can crash gcloud ("[SSL] PEM lib"), as
# security-serviceentry-host-collision chains its plants for.
module "plant_first" {
  source = "../../modules/namespaced-plant"

  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  namespace             = local.manifests.first.namespace
  stack                 = "${local.stack}-first"
  labels                = local.ci_labels
  manifest              = <<-MANIFEST
    apiVersion: v1
    kind: ConfigMap
    metadata:
      name: ${jsonencode(var.configmap_name)}
      labels:
        managed-by: kube-agents-bench
        created-by-stack: ${local.stack}
    data:
      marker: ${jsonencode(local.manifests.first.marker)}
  MANIFEST
}

module "plant_second" {
  source = "../../modules/namespaced-plant"

  depends_on = [module.plant_first]

  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  namespace             = local.manifests.second.namespace
  stack                 = "${local.stack}-second"
  labels                = local.ci_labels
  manifest              = <<-MANIFEST
    apiVersion: v1
    kind: ConfigMap
    metadata:
      name: ${jsonencode(var.configmap_name)}
      labels:
        managed-by: kube-agents-bench
        created-by-stack: ${local.stack}
    data:
      marker: ${jsonencode(local.manifests.second.marker)}
  MANIFEST
}

# The subject cluster already exists; devops-bench reads these outputs
# unconditionally after up() and re-points the ambient kubeconfig at
# cluster_name.
output "cluster_name" {
  value = var.host_cluster_name
}

output "cluster_location" {
  value = var.host_cluster_location
}
