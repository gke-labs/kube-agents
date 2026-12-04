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

# The scenario driver for bench/tasks/obtainability-prestop-outlives-grace-period.
#
# It plants a one-replica Deployment whose container declares a preStop exec
# hook that sleeps 45 seconds under a terminationGracePeriodSeconds of 20. The
# grace period covers the hook and the container's own shutdown together, so
# the kubelet gives up on the hook at the deadline and stops the container in
# its two-second minimum window: SIGTERM, then SIGKILL about two seconds
# later, which is all the time the process gets to stop. That is the pattern
# the obtainability audit's prestop-outlives-grace check (SOP 3.20) names. The
# grace period is not the Kubernetes default of 30, so the case fails a check
# that ignores the field. The exec spelling, not the native `sleep.seconds`
# handler: the apiserver refuses a native wait above the grace period, and
# nothing validates a shell one.
# A baseline: the case expects a pass.
#
# Isolation class: namespace-scoped, in its own namespace so another case's
# namespace left Terminating on the same host cluster cannot stop this plant.
# The namespace, its labels, the leftover pre-clear and the teardown are the
# namespaced-plant module's; this file holds the manifest. The image has no
# shell, so the hook fails when the teardown deletes the pod; that changes
# nothing, since the pod goes either way.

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
        spec:
          automountServiceAccountToken: false
          terminationGracePeriodSeconds: 20
          containers:
            - name: proxy
              image: registry.k8s.io/pause:3.10
              lifecycle:
                preStop:
                  exec:
                    command: ["/bin/sh", "-c", "sleep 45"]
              resources:
                requests:
                  cpu: 10m
                  memory: 16Mi
                limits:
                  memory: 32Mi
  MANIFEST
}

module "plant" {
  source = "../../modules/namespaced-plant"

  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  namespace             = var.namespace
  stack                 = "obtainability-prestop-outlives-grace-period"
  labels                = local.ci_labels
  manifest              = local.manifest
}

output "cluster_name" {
  value = module.plant.cluster_name
}

output "cluster_location" {
  value = module.plant.cluster_location
}
