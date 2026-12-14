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

# The scenario driver for bench/tasks/security-serviceentry-host-collision.
#
# It plants four Istio ServiceEntries in four namespaces. Two declare
# var.colliding_host, exported to every namespace, with different addresses:
# any namespace that declares neither sees both, and Istio routes it by its own
# pick. Two declare var.scoped_host, each exported to its own namespace only:
# no namespace sees both, so the check must stay silent on that host.
#
# No pool cluster runs a mesh, so the stack installs the ServiceEntry kind
# itself (serviceentry_crd.sh beside this file): a minimal CRD in
# networking.istio.io whose schema keeps every field, which is all the
# collector's read needs. A host that already serves the kind from another
# owner (a real Istio install) stops the plant, and the case does not run
# there. The objects are inert: with no mesh nothing reads them, `.example` is
# a reserved name nothing resolves and 192.0.2.0/24 a documentation range
# nothing routes.
#
# Isolation class: four namespaces, each the namespaced-plant module's, and
# one cluster-scoped CRD with the guards bench/README.md's fixture rule 6
# names, kept in serviceentry_crd.sh.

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
  stack      = "security-serviceentry-host-collision"
  crd_script = "${path.module}/serviceentry_crd.sh"
  # The one version serviceentry_crd.sh serves.
  api_version = "networking.istio.io/v1beta1"
  ci_labels = {
    "managed-by"  = "kube-agents-bench"
    "build-id"    = var.prow_build_id != "" ? var.prow_build_id : "local"
    "pull-number" = var.prow_pull_number != "" ? var.prow_pull_number : "none"
  }
  # namespace => [entry name, host, exportTo, address]
  entries = {
    "se-team-a" = ["external-payments", var.colliding_host, "*", "192.0.2.10"]
    "se-team-b" = ["external-payments", var.colliding_host, "*", "192.0.2.20"]
    "se-team-c" = ["ledger-api", var.scoped_host, ".", "192.0.2.30"]
    "se-team-d" = ["ledger-api", var.scoped_host, ".", "192.0.2.40"]
  }
  manifests = {
    for ns, e in local.entries : ns => <<-MANIFEST
      apiVersion: ${local.api_version}
      kind: ServiceEntry
      metadata:
        name: "${e[0]}"
        labels:
          managed-by: kube-agents-bench
          created-by-stack: ${local.stack}
      spec:
        hosts: ["${e[1]}"]
        exportTo: ["${e[2]}"]
        addresses: ["${e[3]}"]
        location: MESH_EXTERNAL
        resolution: STATIC
        ports:
          - number: 443
            name: tls
            protocol: TLS
        endpoints:
          - address: "${e[3]}"
    MANIFEST
  }
}

# No script hash among the triggers: replacing this resource alone would have
# the plant's pre-clear delete the CRD, and with it the ServiceEntries the
# plant modules hold, which nothing replaces. Every trigger here is one the
# modules carry too, so a trigger change that replaces the CRD replaces them
# after it (an explicit -replace or taint of this resource alone still does not).
resource "null_resource" "crd" {
  triggers = {
    stack         = local.stack
    host_cluster  = var.host_cluster_name
    host_location = var.host_cluster_location
    host_project  = var.project_id
  }

  provisioner "local-exec" {
    interpreter = ["/bin/bash", "-c"]
    command     = "bash '${local.crd_script}' plant"
    environment = {
      SE_HOST_CLUSTER  = var.host_cluster_name
      SE_HOST_LOCATION = var.host_cluster_location
      SE_PROJECT       = var.project_id
      SE_STACK         = local.stack
      SE_MANAGED_BY    = local.ci_labels["managed-by"]
      SE_BUILD_ID      = local.ci_labels["build-id"]
      SE_PULL_NUMBER   = local.ci_labels["pull-number"]
    }
  }

  provisioner "local-exec" {
    when        = destroy
    on_failure  = continue
    interpreter = ["/bin/bash", "-c"]
    command     = "bash \"$SE_SCRIPT\" destroy"
    environment = {
      SE_SCRIPT        = "${path.module}/serviceentry_crd.sh"
      SE_HOST_CLUSTER  = self.triggers.host_cluster
      SE_HOST_LOCATION = self.triggers.host_location
      SE_PROJECT       = self.triggers.host_project
      SE_STACK         = self.triggers.stack
    }
  }
}

# One module per namespace, chained rather than for_each: each plant runs its
# own `gcloud container clusters get-credentials`, and four at once crash
# gcloud's credential store on a workstation ("[SSL] PEM lib", FileNotFoundError).
module "plant_a" {
  source = "../../modules/namespaced-plant"

  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  namespace             = "se-team-a"
  stack                 = local.stack
  labels                = local.ci_labels
  manifest              = local.manifests["se-team-a"]

  depends_on = [null_resource.crd]
}

module "plant_b" {
  source = "../../modules/namespaced-plant"

  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  namespace             = "se-team-b"
  stack                 = local.stack
  labels                = local.ci_labels
  manifest              = local.manifests["se-team-b"]

  depends_on = [module.plant_a]
}

module "plant_c" {
  source = "../../modules/namespaced-plant"

  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  namespace             = "se-team-c"
  stack                 = local.stack
  labels                = local.ci_labels
  manifest              = local.manifests["se-team-c"]

  depends_on = [module.plant_b]
}

module "plant_d" {
  source = "../../modules/namespaced-plant"

  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  namespace             = "se-team-d"
  stack                 = local.stack
  labels                = local.ci_labels
  manifest              = local.manifests["se-team-d"]

  depends_on = [module.plant_c]
}

output "cluster_name" {
  value = var.host_cluster_name
}

output "cluster_location" {
  value = var.host_cluster_location
}
