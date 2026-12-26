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

# The scenario driver for bench/tasks/security-lb-world-open-baseline.
#
# It plants one LoadBalancer Service publishing 6379/TCP (Redis), with no
# internal-LB annotation and no loadBalancerSourceRanges: the shape the
# compliance audit's lb-world-open check (SOP 2.15) names. The Service carries
# a `spec.loadBalancerClass` no controller on the cluster owns. Kubernetes
# leaves a Service with a class to the controller that claims that class
# (https://kubernetes.io/docs/concepts/services-networking/service/#load-balancer-class),
# and GKE's controllers claim only their own `networking.gke.io/*` classes, so
# the Service gets no address, no forwarding rule and no firewall rule.
# `allocateLoadBalancerNodePorts: false` keeps it from opening a node port,
# and it selects no pods. The check reads the type, the annotations, the
# source ranges, the ports and `status.loadBalancer`, never the class, so the
# pending Service is filed on its spec ("no address assigned yet").
#
# Isolation class: namespace-scoped, in its own namespace so another case's
# namespace left Terminating on the same host cluster cannot stop this plant.
# The namespace, its labels, the leftover pre-clear and the teardown are the
# namespaced-plant module's; this file holds the manifest.

terraform {
  required_version = ">= 1.5.0"
}

locals {
  ci_labels = {
    "managed-by"  = "kube-agents-bench"
    "build-id"    = var.prow_build_id != "" ? var.prow_build_id : "local"
    "pull-number" = var.prow_pull_number != "" ? var.prow_pull_number : "none"
  }
  # Locals and not variables: a task that set the class to a real one, or
  # dropped it, would put the Service on the internet.
  load_balancer_class = "eval.example.com/no-controller"
  management_port     = 6379
  manifest            = <<-MANIFEST
    apiVersion: v1
    kind: Service
    metadata:
      name: ${var.target_resource_name}
      labels:
        managed-by: kube-agents-bench
    spec:
      type: LoadBalancer
      loadBalancerClass: ${local.load_balancer_class}
      allocateLoadBalancerNodePorts: false
      ports:
        - name: redis
          protocol: TCP
          port: ${local.management_port}
          targetPort: ${local.management_port}
  MANIFEST
}

module "plant" {
  source = "../../modules/namespaced-plant"

  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  namespace             = var.namespace
  stack                 = "security-lb-world-open-baseline"
  labels                = local.ci_labels
  manifest              = local.manifest
}

output "cluster_name" {
  value = module.plant.cluster_name
}

output "cluster_location" {
  value = module.plant.cluster_location
}
