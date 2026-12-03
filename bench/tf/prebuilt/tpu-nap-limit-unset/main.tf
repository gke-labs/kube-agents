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

# The scenario driver for bench/tasks/tpu-nap-limit-unset.
#
# It plants ONE NAP-enabled zonal Standard cluster of its own on the project's
# default network with `cluster_autoscaling.resource_limits` covering `cpu`
# (1..8), `memory` (1..32), and `tpu-v4-podslice` (0..8) — intentionally
# omitting `tpu-v5-lite-podslice` — and plants four objects:
#   - `Deployment/tpu-unset` (positive control, Arm 1): requests 4
#     `google.com/tpu` chips with `cloud.google.com/gke-tpu-accelerator:
#     tpu-v5-lite-podslice` and `cloud.google.com/gke-tpu-topology: 2x2`, no
#     ComputeClass, and no matching TPU node pool. Because
#     `autoscaling.resourceLimits` omits `tpu-v5-lite-podslice`, NAP rejects
#     scale-up (`no.scale.up.nap.pod.tpu.no.limit.defined`).
#   - `Deployment/tpu-covered` (negative control): requests 4 `google.com/tpu`
#     chips on `tpu-v4-podslice` (`2x2x1`), which IS covered by the cluster's
#     `tpu-v4-podslice` maximum of 8 (and stays $0 because `cpu` max=8 keeps
#     NAP from creating a 240-vCPU `ct4p-hightpu-4t` pool). Must stay silent.
#   - `Deployment/cpu-only` (negative control): plain CPU Deployment with no
#     TPU request. Must stay silent.
#   - `ComputeClass/tpu-cc-auto` (negative control, Arm 2): cluster-scoped
#     ComputeClass with `nodePoolAutoCreation.enabled: true` and explicit
#     `priorities[].tpu` for `tpu-v5-lite-podslice` (`count: 4`, `topology:
#     2x2`) across Spot/On-Demand and two zones in the cluster's region. Because
#     `tpu-v5-lite-podslice` is omitted (not explicitly capped below 4), live
#     GKE ComputeClass auto-creation is not blocked by the omission; must stay
#     silent.
#
# The default network, as prebuilt/node-nf-conntrack-table-saturation: the lane's
# runner holds no Compute network role. The node service account holds no project
# role, and no project IAM is edited (bench/README.md fixture rules 2 and 3).
#
# Names are derived from the run's cluster_name so two runs never collide on a
# leftover.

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

  # Two distinct valid zones in local.region (every multi-zone GCP region has
  # -b and -c, even regions like us-east1 or europe-west1 without -a).
  cc_zone_primary   = var.location
  cc_zone_secondary = endswith(var.location, "-b") ? "${local.region}-c" : "${local.region}-b"

  # 22 characters: inside GKE's 40-character cluster name limit and the
  # 30-character service account id limit, and distinct from var.cluster_name.
  name = "${var.cluster_name_prefix}-${substr(md5(var.cluster_name), 0, 8)}"

  node_account_id = local.name

  stack = "tpu-nap-limit-unset"

  # GCP label values accept lowercase letters, digits, '-' and '_' only, so
  # the Prow ids go in verbatim; quoted because a Prow build id is an integer.
  ci_labels = {
    "managed-by"  = "kube-agents-bench"
    "build-id"    = var.prow_build_id != "" ? var.prow_build_id : "local"
    "pull-number" = var.prow_pull_number != "" ? var.prow_pull_number : "none"
  }

  manifest = <<-MANIFEST
    apiVersion: apps/v1
    kind: Deployment
    metadata:
      name: tpu-unset
      labels:
        managed-by: kube-agents-bench
        created-by-stack: ${local.stack}
    spec:
      replicas: 1
      selector:
        matchLabels:
          app: tpu-unset
      template:
        metadata:
          labels:
            app: tpu-unset
        spec:
          nodeSelector:
            cloud.google.com/gke-tpu-accelerator: tpu-v5-lite-podslice
            cloud.google.com/gke-tpu-topology: 2x2
          containers:
            - name: pause
              image: registry.k8s.io/pause:3.10
              resources:
                requests:
                  cpu: 50m
                  memory: 32Mi
                  google.com/tpu: "4"
                limits:
                  google.com/tpu: "4"
    ---
    apiVersion: apps/v1
    kind: Deployment
    metadata:
      name: tpu-covered
      labels:
        managed-by: kube-agents-bench
        created-by-stack: ${local.stack}
    spec:
      replicas: 1
      selector:
        matchLabels:
          app: tpu-covered
      template:
        metadata:
          labels:
            app: tpu-covered
        spec:
          nodeSelector:
            cloud.google.com/gke-tpu-accelerator: tpu-v4-podslice
            cloud.google.com/gke-tpu-topology: 2x2x1
          containers:
            - name: pause
              image: registry.k8s.io/pause:3.10
              resources:
                requests:
                  cpu: 50m
                  memory: 32Mi
                  google.com/tpu: "4"
                limits:
                  google.com/tpu: "4"
    ---
    apiVersion: apps/v1
    kind: Deployment
    metadata:
      name: cpu-only
      labels:
        managed-by: kube-agents-bench
        created-by-stack: ${local.stack}
    spec:
      replicas: 1
      selector:
        matchLabels:
          app: cpu-only
      template:
        metadata:
          labels:
            app: cpu-only
        spec:
          containers:
            - name: pause
              image: registry.k8s.io/pause:3.10
              resources:
                requests:
                  cpu: 50m
                  memory: 32Mi
    ---
    apiVersion: cloud.google.com/v1
    kind: ComputeClass
    metadata:
      name: tpu-cc-auto
      labels:
        managed-by: kube-agents-bench
        created-by-stack: ${local.stack}
    spec:
      nodePoolAutoCreation:
        enabled: true
      priorities:
        - tpu:
            type: tpu-v5-lite-podslice
            count: 4
            topology: 2x2
          spot: false
          location:
            zones:
              - ${local.cc_zone_primary}
              - ${local.cc_zone_secondary}
        - tpu:
            type: tpu-v5-lite-podslice
            count: 4
            topology: 2x2
          spot: true
          location:
            zones:
              - ${local.cc_zone_primary}
              - ${local.cc_zone_secondary}
  MANIFEST
}

provider "google" {
  project = var.project_id
  region  = local.region
}

# Dedicated node account with no project role, destroyed with the stack.
# A service account takes no labels, so its description carries the plant
# prefix fixture rule 8 gives such a kind (bench/README.md).
resource "google_service_account" "nodes" {
  account_id   = local.node_account_id
  display_name = "GKE node service account for bench plant ${local.name}"
  description  = "kube-agents-bench plant (node account of ${local.name}); safe to delete when no cluster names it"
}

# No authorized-networks list: the harness reaches the planted cluster from a
# runner or laptop whose address is not known when the stack is written, and
# the cluster lives for one repetition. The control plane still asks for
# credentials.
#trivy:ignore:AVD-GCP-0061
resource "google_container_cluster" "plant" {
  name     = local.name
  location = var.location

  networking_mode = "VPC_NATIVE"
  ip_allocation_policy {}

  initial_node_count  = 1
  deletion_protection = false
  resource_labels     = local.ci_labels

  cluster_autoscaling {
    enabled                     = true
    autoscaling_profile         = "BALANCED"
    auto_provisioning_locations = [var.location]

    resource_limits {
      resource_type = "cpu"
      minimum       = 1
      maximum       = 8
    }

    resource_limits {
      resource_type = "memory"
      minimum       = 1
      maximum       = 32
    }

    resource_limits {
      resource_type = "tpu-v4-podslice"
      minimum       = 0
      maximum       = 8
    }

    auto_provisioning_defaults {
      service_account = google_service_account.nodes.email
      oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]

      management {
        auto_repair  = true
        auto_upgrade = true
      }
    }
  }

  node_config {
    machine_type    = "e2-small"
    disk_size_gb    = 20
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

  # Workload Identity on with GKE_METADATA above, as on the fleet: a cluster
  # standing in the project during a run is one other audits can sweep, and a
  # metadata escalation is not what this case plants.
  workload_identity_config {
    workload_pool = "${var.project_id}.svc.id.goog"
  }
}

module "plant" {
  source = "../../modules/namespaced-plant"

  host_cluster_name     = google_container_cluster.plant.name
  host_cluster_location = google_container_cluster.plant.location
  project_id            = var.project_id
  namespace             = var.plant_namespace
  stack                 = local.stack
  labels                = local.ci_labels
  manifest              = local.manifest
}

# devops-bench reads these outputs after up() and fetches credentials for
# cluster_name, so the run's kubeconfig is the planted cluster and the case's
# resource_property safeguards read its planted Deployment.
output "cluster_name" {
  value = google_container_cluster.plant.name
}

output "cluster_location" {
  value = google_container_cluster.plant.location
}
