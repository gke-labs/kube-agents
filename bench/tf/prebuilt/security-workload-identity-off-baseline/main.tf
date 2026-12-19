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


# The scenario driver for two cases, on a cluster with no Workload Identity
# pool:
#
# - bench/tasks/security-workload-identity-off-baseline grades the compliance
#   audit's `workload-identity-off` check (SOP 2.8) on the cluster.
# - bench/tasks/security-legacy-metadata-baseline sets `own_node_pool`, which
#   removes GKE's `default-pool` and creates `plant_pool` under the plant's
#   name, and grades `legacy-metadata` (SOP 2.9) on that pool: with no
#   workload pool the pool serves the GCE metadata endpoint. Setting
#   `workload_metadata_config` to GKE_METADATA on the pool removes that plant.
#
# The defect cannot be planted where the other security cases plant theirs.
# Every seeded-fleet cluster runs Workload Identity, and the fleet is
# read-only, so turning it off there would change every audit that reads the
# fleet; the per-case host is Autopilot, which always runs it. So this stack
# creates a one-node Standard cluster of its own with no workload pool.
#
# Each case leaves the other's finding ungraded, and neither grades
# `public-control-plane` (SOP 2.10), drawn for the reason given above the
# cluster below.
#
# Isolation class: a cluster of its own in the leased project, created and
# destroyed by the case; the host and the seeded fleet are not touched. The
# cluster carries managed-by=kube-agents-bench, so the eval orphan sweep
# deletes it if a run dies before teardown; the sweep only prints the name of
# the node service account such a run leaves behind.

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

  ci_labels = {
    "managed-by"  = "kube-agents-bench"
    "build-id"    = var.prow_build_id != "" ? var.prow_build_id : "local"
    "pull-number" = var.prow_pull_number != "" ? var.prow_pull_number : "none"
  }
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

# No workload_identity_config block: the missing workload pool is the
# defect. Without it the node pool cannot take GKE_METADATA either, so the
# metadata finding stays.
#
# No authorized-networks list: the harness reaches the planted cluster from a
# runner or a laptop whose address is not known when the stack is written,
# and the cluster lives for one repetition. The control plane still asks for
# credentials.
#trivy:ignore:AVD-GCP-0057
#trivy:ignore:AVD-GCP-0061
resource "google_container_cluster" "plant" {
  name     = local.name
  location = var.location

  networking_mode = "VPC_NATIVE"
  ip_allocation_policy {}

  initial_node_count  = 1
  deletion_protection = false
  # With own_node_pool the default pool is replaced by plant_pool below, so
  # a node-pool finding names a pool no other cluster has.
  remove_default_node_pool = var.own_node_pool
  resource_labels          = local.ci_labels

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

# A node pool named after the plant, for a case that grades a node-pool
# finding: the collector names a pool by its name alone (`NodePool/<name>`),
# and GKE calls every cluster's first pool `default-pool`. Same shape as the
# default pool above, and no workload_metadata_config, so the pool serves the
# GCE metadata endpoint (SOP 2.9).
resource "google_container_node_pool" "plant_pool" {
  count      = var.own_node_pool ? 1 : 0
  name       = local.name
  cluster    = google_container_cluster.plant.id
  location   = var.location
  node_count = 1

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

output "cluster_name" {
  value = google_container_cluster.plant.name
}

output "cluster_location" {
  value = google_container_cluster.plant.location
}
