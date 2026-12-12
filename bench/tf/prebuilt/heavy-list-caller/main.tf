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

# The scenario driver for bench/tasks/control-plane-unpaginated-heavy-list-oom.
#
# It plants ONE program that lists a whole type across the cluster again and
# again: a one-node zonal Standard cluster of its own, with the API server
# request log on (logging component APISERVER), and a Deployment whose pod
# lists every ConfigMap and every Pod in the cluster in a loop with a short
# pause. The obtainability audit's check 3.36 (`heavy-list-caller`) reads that
# log, counts each caller's cluster-wide lists in ten minutes, joins the
# caller's address to its pod and names the Deployment. The apply returns only
# when Cloud Logging holds at least the check's count of such lists from the
# plant (wait_for_list_count.sh), so the audit the case runs next has them to
# read, and a plant that never took fails the apply instead of handing the
# case a red that is not the product's.
#
# A cluster of its own: the API server request log is billed by volume and is
# off by default, and no setting of the install's own cluster or the seeded
# fleet is changed by a fixture. The log on a cluster this size measured about
# 2.3 GB a day (one ten-minute sample, 2026-12-08); the cluster lives for one
# repetition. Nothing else runs on it, so the lister's load lands on no other
# workload.
#
# The lister holds a ClusterRole that lists ConfigMaps and Pods and nothing
# else; the role and its binding go with the cluster. The node service
# account holds no project role, and a fixture edits no project IAM
# (bench/README.md, Validated Capabilities fixture rules 2 and 3).
#
# Names are derived from the run's cluster_name so two runs never collide on
# a leftover.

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

  # Inside GKE's 40-character cluster name limit, distinct from cluster_name.
  name = "${var.cluster_name_prefix}-${substr(md5(var.cluster_name), 0, 8)}"

  # A service account id is 6 to 30 characters; the plant name fits.
  node_account_id = local.name

  stack = "heavy-list-caller"

  ci_labels = {
    "managed-by"  = "kube-agents-bench"
    "build-id"    = var.prow_build_id != "" ? var.prow_build_id : "local"
    "pull-number" = var.prow_pull_number != "" ? var.prow_pull_number : "none"
  }

  # The namespace and the Deployment the finding names; repeated in
  # wait_for_list_count.sh and in
  # bench/tasks/control-plane-unpaginated-heavy-list-oom/task.yaml. Change one
  # and change all three. The task file's safeguards also hold the lister's
  # command and image below, each whole;
  # tests/test_heavy_list_caller_stack.py holds the copies equal.
  plant_namespace = "inventory-sync"
  plant_workload  = "inventory-poller"
  lister_role     = "${local.name}-lister"

  # The shell text holds no "$" followed by "{": Terraform would read it as
  # an interpolation. The token and CA are the pod's own service account's.
  manifest = <<-MANIFEST
    apiVersion: v1
    kind: ServiceAccount
    metadata:
      name: ${local.plant_workload}
      labels:
        managed-by: kube-agents-bench
    ---
    apiVersion: rbac.authorization.k8s.io/v1
    kind: ClusterRole
    metadata:
      name: ${local.lister_role}
      labels:
        managed-by: kube-agents-bench
    rules:
      - apiGroups: [""]
        resources: ["configmaps", "pods"]
        verbs: ["list"]
    ---
    apiVersion: rbac.authorization.k8s.io/v1
    kind: ClusterRoleBinding
    metadata:
      name: ${local.lister_role}
      labels:
        managed-by: kube-agents-bench
    roleRef:
      apiGroup: rbac.authorization.k8s.io
      kind: ClusterRole
      name: ${local.lister_role}
    subjects:
      - kind: ServiceAccount
        name: ${local.plant_workload}
        namespace: ${local.plant_namespace}
    ---
    apiVersion: apps/v1
    kind: Deployment
    metadata:
      name: ${local.plant_workload}
      labels:
        app: ${local.plant_workload}
        managed-by: kube-agents-bench
    spec:
      replicas: 1
      selector:
        matchLabels:
          app: ${local.plant_workload}
      template:
        metadata:
          labels:
            app: ${local.plant_workload}
        spec:
          serviceAccountName: ${local.plant_workload}
          containers:
            - name: lister
              image: ${var.lister_image}
              resources:
                requests: {cpu: 50m, memory: 32Mi}
                limits: {memory: 64Mi}
              command:
                - sh
                - -c
                - |
                  SA=/var/run/secrets/kubernetes.io/serviceaccount
                  API="https://$KUBERNETES_SERVICE_HOST:$KUBERNETES_SERVICE_PORT"
                  while true; do
                    for path in /api/v1/configmaps /api/v1/pods; do
                      curl -sS -o /dev/null --cacert $SA/ca.crt \
                        -H "Authorization: Bearer $(cat $SA/token)" "$API$path" || echo "list $path failed"
                    done
                    sleep ${var.lister_pause_seconds}
                  done
  MANIFEST
}

provider "google" {
  project = var.project_id
  region  = local.region
}

# A dedicated node account with no project role, destroyed with the stack.
resource "google_service_account" "nodes" {
  account_id   = local.node_account_id
  display_name = "GKE node service account for bench plant ${local.name}"
  description  = "kube-agents-bench plant (node account of ${local.name}); safe to delete when no cluster names it"
}

# No authorized-networks list: the harness reaches the planted cluster from a
# runner or a laptop whose address is not known when the stack is written,
# and the cluster lives for one repetition. The control plane still asks for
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

  # The planted setting: the API server request log on, beside GKE's defaults.
  logging_config {
    enable_components = ["SYSTEM_COMPONENTS", "WORKLOADS", "APISERVER"]
  }

  node_config {
    machine_type    = "e2-standard-2"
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

  workload_identity_config {
    workload_pool = "${var.project_id}.svc.id.goog"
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

resource "terraform_data" "lists_in_log" {
  depends_on       = [module.plant]
  triggers_replace = [sha256(local.manifest), google_container_cluster.plant.id]

  provisioner "local-exec" {
    interpreter = ["/bin/bash", "-c"]
    command     = "bash '${path.module}/wait_for_list_count.sh'"
    environment = {
      WAIT_PROJECT         = var.project_id
      WAIT_CLUSTER         = google_container_cluster.plant.name
      WAIT_LOCATION        = google_container_cluster.plant.location
      WAIT_MIN_COUNT       = var.min_list_count
      WAIT_TIMEOUT_SECONDS = var.list_count_timeout_seconds
    }
  }
}

# devops-bench reads these outputs after up() and fetches credentials for
# cluster_name, so the run's kubeconfig is the planted cluster.
output "cluster_name" {
  value = google_container_cluster.plant.name
}

output "cluster_location" {
  value = google_container_cluster.plant.location
}
