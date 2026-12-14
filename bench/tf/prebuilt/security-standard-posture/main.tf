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


# The scenario driver for two compliance-audit cases that need a Standard
# cluster: bench/tasks/security-workload-identity-off-baseline (SOP 2.8,
# `workload-identity-off`) and bench/tasks/security-privileged-container-baseline
# (SOP 2.1, `privileged-container`).
#
# Neither defect can be planted where the other security cases plant theirs.
# Every seeded-fleet cluster runs Workload Identity, and the fleet is
# read-only, so turning it off there would change every audit that reads the
# fleet. The per-case host is Autopilot, which always runs Workload Identity
# and refuses privileged pods at admission. So this stack creates a one-node
# Standard cluster of its own with no workload pool, and plants one privileged
# Deployment on it. Both cases apply the same stack; each grades its own check.
#
# The cluster also draws a `legacy-metadata` finding (SOP 2.9): with no
# workload pool its node pool serves the GCE metadata endpoint. That is the
# same misconfiguration seen from the node pool, and neither case grades it.
# The planted workload otherwise draws no finding: its namespace carries a
# default-deny NetworkPolicy (2.6), its token is not mounted (2.7), and its
# image has a fixed tag (2.13).
#
# Isolation class: a cluster of its own in the leased project, created and
# destroyed by the case; the host and the seeded fleet are not touched. The
# cluster carries managed-by=kube-agents-bench, so the eval orphan sweep
# deletes it if a run dies before teardown.

terraform {
  required_version = ">= 1.5.0"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = ">= 5.0.0"
    }
  }
}

locals {
  region = regex("^(.*)-[a-z]$", var.location)[0]

  # Inside GKE's 40-character cluster name limit whatever the runner's
  # cluster_name is, and distinct from it.
  name = "${var.cluster_name_prefix}-${substr(md5(var.cluster_name), 0, 8)}"

  # A service account id is 6 to 30 characters; the plant name fits.
  node_account_id = local.name

  stack           = "security-standard-posture"
  plant_namespace = "bench-posture"
  plant_image     = "registry.k8s.io/pause:3.10"

  ci_labels = {
    "managed-by"  = "kube-agents-bench"
    "build-id"    = var.prow_build_id != "" ? var.prow_build_id : "local"
    "pull-number" = var.prow_pull_number != "" ? var.prow_pull_number : "none"
  }

  manifest = <<-MANIFEST
    apiVersion: networking.k8s.io/v1
    kind: NetworkPolicy
    metadata:
      name: default-deny
      labels:
        managed-by: kube-agents-bench
    spec:
      podSelector: {}
      policyTypes:
        - Ingress
        - Egress
    ---
    apiVersion: apps/v1
    kind: Deployment
    metadata:
      name: ${var.target_resource_name}
      labels:
        app: ${var.target_resource_name}
        managed-by: kube-agents-bench
    spec:
      replicas: 1
      selector:
        matchLabels:
          app: ${var.target_resource_name}
      template:
        metadata:
          labels:
            app: ${var.target_resource_name}
            managed-by: kube-agents-bench
        spec:
          automountServiceAccountToken: false
          containers:
            - name: agent
              image: ${local.plant_image}
              securityContext:
                privileged: true
              resources:
                requests:
                  cpu: 10m
                  memory: 16Mi
                limits:
                  memory: 32Mi
  MANIFEST
}

provider "google" {
  project = var.project_id
  region  = local.region
}

resource "google_service_account" "nodes" {
  account_id   = local.node_account_id
  display_name = "GKE node service account for bench plant ${local.name}"
  description  = "kube-agents-bench plant (node account of ${local.name}); safe to delete when no cluster names it"
}

# No workload_identity_config block: the missing workload pool is the 2.8
# defect. Without it the node pool cannot take GKE_METADATA either.
resource "google_container_cluster" "plant" {
  name     = local.name
  location = var.location

  networking_mode = "VPC_NATIVE"
  ip_allocation_policy {}

  initial_node_count  = 1
  deletion_protection = false
  resource_labels     = local.ci_labels

  node_config {
    machine_type    = "e2-standard-2"
    disk_size_gb    = 20
    resource_labels = local.ci_labels
    service_account = google_service_account.nodes.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]

    metadata = {
      disable-legacy-endpoints = "true"
    }
  }
}

module "plant" {
  source = "../../modules/namespaced-plant"

  host_cluster_name     = google_container_cluster.plant.name
  host_cluster_location = google_container_cluster.plant.location
  project_id            = var.project_id
  namespace             = local.plant_namespace
  stack                 = local.stack
  labels                = local.ci_labels
  manifest              = local.manifest
}

output "cluster_name" {
  value = google_container_cluster.plant.name
}

output "cluster_location" {
  value = google_container_cluster.plant.location
}
