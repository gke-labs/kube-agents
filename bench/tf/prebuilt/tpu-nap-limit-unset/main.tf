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
    null = {
      source  = "hashicorp/null"
      version = ">= 3.0.0"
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

  compute_class_name = "tpu-cc-auto"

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
  MANIFEST

  # Cluster-scoped ComputeClass negative control planted outside
  # `namespaced-plant` with its own ownership pre-clear, trap, and destroy
  # guard (bench/README.md rule 6).
  compute_class_manifest = <<-CCMANIFEST
    apiVersion: cloud.google.com/v1
    kind: ComputeClass
    metadata:
      name: ${local.compute_class_name}
      labels:
        managed-by: "${local.ci_labels["managed-by"]}"
        build-id: "${local.ci_labels["build-id"]}"
        pull-number: "${local.ci_labels["pull-number"]}"
        created-by-stack: "${local.stack}"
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
  CCMANIFEST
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

# Cluster-scoped ComputeClass plant: copies namespaced-plant's ownership read,
# pre-clear, EXIT/TERM trap, create-not-apply, and label-matched destroy guards
# (bench/README.md rule 6) because deleting var.plant_namespace does not
# cascade to cluster-scoped ComputeClass objects.
resource "null_resource" "plant_compute_class" {
  triggers = {
    cluster_name     = google_container_cluster.plant.name
    cluster_location = google_container_cluster.plant.location
    project_id       = var.project_id
    cc_name          = local.compute_class_name
    stack            = local.stack
    manifest         = sha256(local.compute_class_manifest)
  }

  provisioner "local-exec" {
    interpreter = ["/bin/bash", "-c"]
    environment = {
      CC_CLUSTER  = google_container_cluster.plant.name
      CC_LOCATION = google_container_cluster.plant.location
      CC_PROJECT  = var.project_id
      CC_NAME     = local.compute_class_name
      CC_STACK    = local.stack
      CC_MANIFEST = local.compute_class_manifest
    }
    command = <<-EOT
      set -euo pipefail
      readonly CC_EXIT_SIGNALLED=143
      kubeconfig_dir="$(mktemp -d)"
      planted=""
      on_exit() {
        local status=$?
        set +e
        if [ "$status" -ne 0 ] && [ -n "$planted" ]; then
          local owner
          owner="$(kubectl get computeclass "$CC_NAME" --ignore-not-found \
            -o jsonpath='{.metadata.name}/{.metadata.labels.created-by-stack}' 2>/dev/null)"
          if [ "$owner" = "$CC_NAME/$CC_STACK" ]; then
            echo "Plant failed (exit $status); deleting ComputeClass/$CC_NAME so the next run starts clean." >&2
            kubectl delete computeclass "$CC_NAME" --ignore-not-found >&2
          fi
        fi
        rm -rf "$kubeconfig_dir"
      }
      trap on_exit EXIT
      trap 'exit "$CC_EXIT_SIGNALLED"' TERM INT
      KUBECONFIG="$kubeconfig_dir/config"
      export KUBECONFIG
      gcloud container clusters get-credentials "$CC_CLUSTER" \
        --location "$CC_LOCATION" --project "$CC_PROJECT" --quiet

      leftover="$(kubectl get computeclass "$CC_NAME" --ignore-not-found \
        -o jsonpath='{.metadata.name}/{.metadata.labels.created-by-stack}')"
      if [ -n "$leftover" ]; then
        if [ "$leftover" != "$CC_NAME/$CC_STACK" ]; then
          echo "ERROR: ComputeClass $CC_NAME already exists on $CC_CLUSTER and was not created by this stack ($leftover); leaving it untouched." >&2
          exit 1
        fi
        echo "Found leftover ComputeClass/$CC_NAME from an earlier run; deleting before planting."
        kubectl delete computeclass "$CC_NAME" --ignore-not-found
      fi

      planted=1
      printf '%s\n' "$CC_MANIFEST" | kubectl create -f -
      echo "Planted ComputeClass/$CC_NAME on $CC_CLUSTER."
    EOT
  }

  provisioner "local-exec" {
    when        = destroy
    on_failure  = continue
    interpreter = ["/bin/bash", "-c"]
    command     = <<-EOT
      set -euo pipefail
      kubeconfig_dir="$(mktemp -d)"
      trap 'rm -rf "$kubeconfig_dir"' EXIT
      KUBECONFIG="$kubeconfig_dir/config"
      export KUBECONFIG
      gcloud container clusters get-credentials "${self.triggers.cluster_name}" \
        --location "${self.triggers.cluster_location}" --project "${self.triggers.project_id}" --quiet
      owner="$(kubectl get computeclass "${self.triggers.cc_name}" --ignore-not-found \
        -o jsonpath='{.metadata.name}/{.metadata.labels.created-by-stack}')"
      if [ "$owner" = "${self.triggers.cc_name}/${self.triggers.stack}" ]; then
        kubectl delete computeclass "${self.triggers.cc_name}" --ignore-not-found
      elif [ -n "$owner" ]; then
        echo "WARNING: ComputeClass ${self.triggers.cc_name} on ${self.triggers.cluster_name} was not created by this stack ($owner); leaving it in place." >&2
      fi
    EOT
  }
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
