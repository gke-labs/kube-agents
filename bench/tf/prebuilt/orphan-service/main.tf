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

# The scenario driver for bench/tasks/obtainability-planted-orphan-service.
#
# It plants ONE ClusterIP Service in ONE otherwise empty namespace on the host
# cluster, whose selector matches no pod: the shape the obtainability-audit
# SOP's §3.16 `service-selects-nothing` flags from the cluster's own
# EndpointSlices. The seeded fleet carries no such Service, so without this
# plant the check has nothing to find.
#
# Nothing runs. There is no workload behind the selector — that absence is
# the defect — so the plant pulls no image, schedules no pod, and opens no
# port; a ClusterIP allocates an in-cluster address and nothing else. The
# namespace holds no workload either, so the SOP's "a workload deliberately
# at spec.replicas: 0" exclusion cannot apply and no near-miss selector
# exists for a remediation to latch onto.
#
# Host cluster, not a per-run task cluster, for prebuilt/ai-model-defects'
# reason: the audit sweeps the leased project's clusters and the host is the
# one cluster every eval project has. The namespace, its labels, the leftover
# pre-clear and the teardown are the namespaced-plant module's; this file
# holds the manifest.

terraform {
  required_version = ">= 1.5.0"
}

locals {
  ci_labels = {
    "managed-by"  = "kube-agents-bench"
    "build-id"    = var.prow_build_id != "" ? var.prow_build_id : "local"
    "pull-number" = var.prow_pull_number != "" ? var.prow_pull_number : "none"
  }
  manifest = <<-MANIFEST
    apiVersion: v1
    kind: Service
    metadata:
      name: ${var.service_name}
      labels:
        managed-by: kube-agents-bench
    spec:
      type: ClusterIP
      selector:
        app: ${var.selector_value}
      ports:
        - name: http
          port: 80
          targetPort: 8080
  MANIFEST
}

module "plant" {
  source = "../../modules/namespaced-plant"

  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  namespace             = var.defect_namespace
  stack                 = "orphan-service"
  labels                = local.ci_labels
  manifest              = local.manifest
}

# The subject cluster already exists; devops-bench reads these outputs
# unconditionally after up() and re-points the ambient kubeconfig at
# cluster_name, the cluster the task's safeguards read.
output "cluster_name" {
  value = module.plant.cluster_name
}

output "cluster_location" {
  value = module.plant.cluster_location
}
