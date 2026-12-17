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

# Plants a GKE cluster enrolled in no release channel, for the upgrade
# audit's check 3.4 (no-channel, security_patch_orchestrator_sop.md). Every
# seeded-fleet cluster is on REGULAR, so the state needs a cluster of its
# own: a one-node zonal Standard cluster on the project's default network,
# releaseChannel UNSPECIFIED, at GKE's default static version. Apply about
# 5 minutes, destroy about 5 and a half (first apply, 2026-12-17).
#
# A cluster of its own rather than a seeded cluster moved off its channel:
# seeded-b's version lag (3.1) needs a channel baseline, and the drift audit
# and the upgrade-readiness cases read the fleet's channels.
#
# Only the release channel is planted. Node auto-upgrade and auto-repair stay
# at GKE's defaults (on), so 3.5 and 3.6 do not fire on it; 3.7 (no
# maintenance window) and 3.10 (no notifications) do, which the case's checks
# do not read.
#
# The runner holds roles/container.admin and the service-account roles
# (scripts/verify_ci_pool_project.py, PROW_RUNNER_ROLES), which is all this
# stack creates. The node service account holds no project role and is
# destroyed with the stack (bench/README.md, Validated Capabilities fixture
# rules 2 and 3); the cluster carries managed-by=kube-agents-bench, which the
# hourly compute sweep reaps it by (rule 8).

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

  # Every stack in a run is handed the same cluster_name, so it is hashed
  # into this stack's own names; 21 characters, inside GKE's 40.
  name = "${var.cluster_name_prefix}-${substr(md5(var.cluster_name), 0, 8)}"

  # A service account id is 6 to 30 characters; the plant name fits.
  node_account_id = local.name

  # GCP label values accept lowercase letters, digits, '-' and '_' only, so
  # the Prow ids go in verbatim.
  ci_labels = {
    "managed-by"  = "kube-agents-bench"
    "build-id"    = var.prow_build_id != "" ? var.prow_build_id : "local"
    "pull-number" = var.prow_pull_number != "" ? var.prow_pull_number : "none"
  }

  # What GKE reports as releaseChannel.channel for a cluster on no channel.
  no_channel = "UNSPECIFIED"
}

provider "google" {
  project = var.project_id
  region  = local.region
}

# A service account takes no labels, so its description carries the plant
# prefix (fixture rule 8). The compute sweep cannot delete the account: it
# names it when it reaps the cluster.
resource "google_service_account" "nodes" {
  account_id   = local.node_account_id
  display_name = "GKE node service account for bench plant ${local.name}"
  description  = "kube-agents-bench plant (node account of ${local.name}); safe to delete when no cluster names it"
}

# No min_master_version: GKE then picks its default version for a cluster on
# no channel, which keeps the stack applying as GKE retires versions. No
# authorized-networks list: the harness reads the planted node from a runner
# or a laptop whose address is not known when the stack is written, and the
# cluster lives for one repetition. The control plane still asks for
# credentials.
#trivy:ignore:AVD-GCP-0061
resource "google_container_cluster" "plant" {
  name     = local.name
  location = var.location

  networking_mode = "VPC_NATIVE"
  ip_allocation_policy {}

  release_channel {
    channel = local.no_channel
  }

  initial_node_count  = var.node_count
  deletion_protection = false
  resource_labels     = local.ci_labels

  node_config {
    machine_type    = var.machine_type
    disk_size_gb    = var.disk_size_gb
    resource_labels = local.ci_labels
    service_account = google_service_account.nodes.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]

    workload_metadata_config {
      mode = "GKE_METADATA"
    }

    metadata = {
      disable-legacy-endpoints = "true"
    }
  }

  # Workload Identity on, as on the fleet: the other audits may sweep this
  # cluster while it stands, and a metadata escalation is not what it plants.
  workload_identity_config {
    workload_pool = "${var.project_id}.svc.id.goog"
  }
}

# The outputs name the plant, as prebuilt/security-workload-identity-off-baseline
# does: devops-bench points the run's kubeconfig at them, so the case's
# resource_property witness reads the planted cluster's node. The audit
# reads every cluster through gcloud, whatever the kubeconfig names.
output "cluster_name" {
  value = google_container_cluster.plant.name
}

output "cluster_location" {
  value = google_container_cluster.plant.location
}
