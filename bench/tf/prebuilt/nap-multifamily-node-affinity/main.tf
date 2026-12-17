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

# The scenario driver for bench/tasks/nap-multifamily-node-affinity.
#
# It plants ONE NAP-enabled zonal Standard cluster of its own on the project's
# default network, and three minimal Deployments in namespace var.plant_namespace:
#   - `multi-fam` (positive control): requiredDuringSchedulingIgnoredDuringExecution
#     nodeAffinity with `cloud.google.com/machine-family In ["n2", "n2d"]` and no
#     ComputeClass. On GKE Standard with NAP enabled, admission accepts this shape,
#     and NAP fails to provision a node pool (`no.scale.up.nap.pod.zonal.failing.predicates`)
#     because it needs a single deterministic machine family (verified on GKE 1.36.4).
#   - `single-fam` (negative control): requiredDuringSchedulingIgnoredDuringExecution
#     nodeAffinity with `cloud.google.com/machine-family In ["e2"]`. Single family;
#     must stay silent.
#   - `prefer-fam` (negative control): preferredDuringSchedulingIgnoredDuringExecution
#     nodeAffinity with `cloud.google.com/machine-family In ["n2", "n2d"]`. Soft
#     preference only; must stay silent.
#
# A cluster of its own rather than the host or seeded fleet: Autopilot admission
# rejects multi-value `cloud.google.com/machine-family` selectors
# (`autopilot-machine-family-selection-limitation`), and no seeded Standard fleet
# cluster enables cluster-level Node Auto-Provisioning (NAP).
#
# The default network, as prebuilt/node-nf-conntrack-table-saturation: the lane's
# stack needs no network of its own and predates the runners' network planter role. The node service account holds no project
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

  # 22 characters: inside GKE's 40-character cluster name limit and the
  # 30-character service account id limit, and distinct from var.cluster_name.
  name = "${var.cluster_name_prefix}-${substr(md5(var.cluster_name), 0, 8)}"

  node_account_id = local.name

  stack = "nap-multifamily-node-affinity"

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
      name: multi-fam
      labels:
        managed-by: kube-agents-bench
        created-by-stack: ${local.stack}
    spec:
      replicas: 1
      selector:
        matchLabels:
          app: multi-fam
      template:
        metadata:
          labels:
            app: multi-fam
        spec:
          affinity:
            nodeAffinity:
              requiredDuringSchedulingIgnoredDuringExecution:
                nodeSelectorTerms:
                  - matchExpressions:
                      - key: cloud.google.com/machine-family
                        operator: In
                        values:
                          - n2
                          - n2d
          containers:
            - name: pause
              image: registry.k8s.io/pause:3.10
              resources:
                requests:
                  cpu: 50m
                  memory: 32Mi
    ---
    apiVersion: apps/v1
    kind: Deployment
    metadata:
      name: single-fam
      labels:
        managed-by: kube-agents-bench
        created-by-stack: ${local.stack}
    spec:
      replicas: 1
      selector:
        matchLabels:
          app: single-fam
      template:
        metadata:
          labels:
            app: single-fam
        spec:
          affinity:
            nodeAffinity:
              requiredDuringSchedulingIgnoredDuringExecution:
                nodeSelectorTerms:
                  - matchExpressions:
                      - key: cloud.google.com/machine-family
                        operator: In
                        values:
                          - e2
          containers:
            - name: pause
              image: registry.k8s.io/pause:3.10
              resources:
                requests:
                  cpu: 50m
                  memory: 32Mi
    ---
    apiVersion: apps/v1
    kind: Deployment
    metadata:
      name: prefer-fam
      labels:
        managed-by: kube-agents-bench
        created-by-stack: ${local.stack}
    spec:
      replicas: 1
      selector:
        matchLabels:
          app: prefer-fam
      template:
        metadata:
          labels:
            app: prefer-fam
        spec:
          affinity:
            nodeAffinity:
              preferredDuringSchedulingIgnoredDuringExecution:
                - weight: 100
                  preference:
                    matchExpressions:
                      - key: cloud.google.com/machine-family
                        operator: In
                        values:
                          - n2
                          - n2d
          containers:
            - name: pause
              image: registry.k8s.io/pause:3.10
              resources:
                requests:
                  cpu: 50m
                  memory: 32Mi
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
