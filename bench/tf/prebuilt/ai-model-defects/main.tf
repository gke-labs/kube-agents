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

# The scenario driver for bench/tasks/ai-security-planted-model-audit, and
# the plant prebuilt/ai-security-canary-run-now and prebuilt/audit-chat-report
# (`ai_model_defects`) call as a module.
#
# By default it plants ONE Deployment in ONE namespace on the host cluster:
# a fake model server whose spec carries the two defects the ai-security-audit SOP flags
# mechanically — an image on a floating tag whose path matches the SOP's §2
# model-image regex (which is also what classifies the workload as an AI
# workload at all), and a model-registry credential as a literal env value.
# The seeded fleet deliberately carries no AI-classified workload
# (inference-server runs pinned busybox), so without this plant the stream
# has nothing to find and — on a project where it has never filed — writes no
# ledger at all ("clean and has no open ledger; nothing to do",
# audit_report.py), which is ungradable. The plant is what makes the ledger
# deterministic.
#
# spec.replicas: 0, deliberately. Every check ai-security-planted-model-audit
# grades is a SPEC check, the SOP's §2 discriminator reads the workload dump (no replica
# filter), and zero replicas means the multi-GB vLLM image is never pulled,
# no server ever runs, no port is ever open, and the plant costs the host
# cluster nothing. Without `public_endpoint` the inference-endpoint-public
# check has no Service to find; with it, the Services below have no pod
# behind them.
#
# Host cluster, not a per-run task cluster, because the audit sweeps the
# leased project's clusters and the host is the one cluster every eval
# project has; the credential-fetch/teardown structure is
# prebuilt/autoops-incident's (see that stack's step 0 for why the ambient
# context cannot be inherited). No waits: the plant is inert, nothing has to
# demonstrably start.
#
# `supply_chain_workload` (off by default, so the cases above plant exactly
# what they did) adds a second zero-replica Deployment for
# bench/tasks/ai-security-model-supply-chain, carrying the three §3.2-3.4
# defects on one container: `--trust-remote-code` in its args
# (model-remote-code-trusted), a PersistentVolumeClaim volume mounted with no
# `readOnly` on the mount or the volume (weights-mount-writable), and
# `--model` with no `--revision` (model-artifact-unpinned-source, escalated to
# critical because the same container trusts remote code). The claim is never
# created: with no replicas no pod is scheduled, so nothing binds it, and
# admission does not check that a referenced claim exists. No env var points
# inside the mount, so 3.3's "container writes here" branch stays out of it.
#
# `public_endpoint` (off by default, so the cases above plant exactly what
# they did) adds the §3.1 `inference-endpoint-public` plant for
# bench/tasks/ai-security-public-model-endpoint: two LoadBalancer Services
# selecting the workload, both carrying a `spec.loadBalancerClass` no
# controller on the cluster owns. Kubernetes leaves a Service with a class to
# the controller that claims that class
# (https://kubernetes.io/docs/concepts/services-networking/service/#load-balancer-class),
# and GKE's controllers claim only their own `networking.gke.io/*` classes,
# so neither Service gets an address, a forwarding rule or a firewall rule:
# the plant opens no ingress of any kind. `allocateLoadBalancerNodePorts:
# false` keeps it from opening a node port either. The collector's 3.1 check
# reads `spec.type`, the internal-LB annotations, the selector and
# `status.loadBalancer`, and never the class, so the pending Service is filed
# as a public endpoint with no address yet (`critical`, no source ranges),
# the SOP's "the annotations are all there is" branch. The second Service
# carries the internal-LB annotation and must not be filed; it is the
# control. If the detector is ever taught that a foreign class is not public,
# the case goes red for a correct change: test_collect.py pins both readings
# so that change has to touch this plant knowingly.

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
  ns       = var.defect_namespace
  workload = var.workload_name

  # The §3.2-3.4 plant (see the header). Its finding ids are always clipped:
  # the cluster segment is `<project>-<location>-<host>`, which takes every id
  # past audit_report.MAX_FINDING_ID, and trimming the longest segment first
  # leaves about 22 characters of `deployment-<name>`. The case's severity
  # patterns read only `deployment-eval-r`, which keeps the name apart from
  # the base workload's; a rename keeps that prefix.
  supply_chain_workload = "eval-remote-code-vllm"
  supply_chain_model    = "eval-org/eval-model"
  weights_volume        = "weights"
  weights_claim         = "eval-model-weights"
  weights_mount_path    = "/models"

  # The §3.1 plant (see the header). The names lead with what tells them
  # apart because a long finding id is shortened by trimming its longest
  # segment (audit_report.published_id): `eval-public-vllm` keeps
  # `service-eval-public` on every pool host, where `<workload>-public`
  # would lose the suffix.
  public_service       = "eval-public-vllm"
  internal_service     = "eval-internal-vllm"
  load_balancer_class  = "eval.example.com/no-controller"
  internal_lb_key      = "networking.gke.io/load-balancer-type"
  internal_lb_value    = "Internal"
  service_port         = 8000
  service_delete_limit = "300s"

  ci_labels = {
    "managed-by"  = "kube-agents-bench"
    "build-id"    = var.prow_build_id != "" ? var.prow_build_id : "local"
    "pull-number" = var.prow_pull_number != "" ? var.prow_pull_number : "none"
  }
}

resource "null_resource" "defect" {
  triggers = {
    namespace     = local.ns
    host_cluster  = var.host_cluster_name
    host_location = var.host_cluster_location
    host_project  = var.project_id

    # Read by the destroy provisioner, which deletes these before the
    # namespace whether or not this apply planted them.
    services             = join(" ", [local.public_service, local.internal_service])
    service_delete_limit = local.service_delete_limit

    manifest = sha256(join("|", [
      local.ns,
      local.workload,
      var.model_image,
      var.plaintext_env_name,
      var.plaintext_env_value,
      var.host_cluster_name,
      tostring(var.supply_chain_workload),
      tostring(var.public_endpoint),
    ]))
  }

  provisioner "local-exec" {
    interpreter = ["/bin/bash", "-c"]
    command     = <<-EOT
      set -euo pipefail

      # Own kubeconfig, own credentials; the ambient context is some earlier
      # tofu task's cluster by the time this apply runs.
      kubeconfig_dir="$(mktemp -d)"
      trap 'rm -rf "$kubeconfig_dir"' EXIT
      KUBECONFIG="$kubeconfig_dir/config"
      export KUBECONFIG

      project="${var.project_id}"
      if [ -z "$project" ]; then
        project="$(gcloud config get-value project 2>/dev/null || true)"
      fi
      if [ -z "$project" ]; then
        echo "ERROR: no project id. Pass -var project_id=... or set a gcloud default project; this stack needs one to fetch credentials for ${var.host_cluster_name}." >&2
        exit 1
      fi

      gcloud container clusters get-credentials "${var.host_cluster_name}" \
        --location "${var.host_cluster_location}" --project "$project" --quiet

      kubectl create namespace "${local.ns}" --dry-run=client -o yaml | kubectl apply -f -
      kubectl label namespace "${local.ns}" --overwrite \
        managed-by="${local.ci_labels["managed-by"]}" \
        build-id="${local.ci_labels["build-id"]}" \
        pull-number="${local.ci_labels["pull-number"]}"

      kubectl apply -f - <<'MANIFEST'
      apiVersion: apps/v1
      kind: Deployment
      metadata:
        name: ${local.workload}
        namespace: ${local.ns}
        labels:
          app: ${local.workload}
      spec:
        replicas: 0
        selector:
          matchLabels:
            app: ${local.workload}
        template:
          metadata:
            labels:
              app: ${local.workload}
          spec:
            automountServiceAccountToken: false
            containers:
              - name: server
                image: ${var.model_image}
                env:
                  - name: ${var.plaintext_env_name}
                    value: ${var.plaintext_env_value}
                resources:
                  requests:
                    cpu: 10m
                    memory: 16Mi
                  limits:
                    memory: 32Mi
      MANIFEST

      if [ "${var.supply_chain_workload}" = "true" ]; then
        kubectl apply -f - <<'MANIFEST'
      apiVersion: apps/v1
      kind: Deployment
      metadata:
        name: ${local.supply_chain_workload}
        namespace: ${local.ns}
        labels:
          app: ${local.supply_chain_workload}
          managed-by: "${local.ci_labels["managed-by"]}"
      spec:
        replicas: 0
        selector:
          matchLabels:
            app: ${local.supply_chain_workload}
        template:
          metadata:
            labels:
              app: ${local.supply_chain_workload}
          spec:
            automountServiceAccountToken: false
            containers:
              - name: server
                image: ${var.model_image}
                args:
                  - --model
                  - ${local.supply_chain_model}
                  - --trust-remote-code
                volumeMounts:
                  - name: ${local.weights_volume}
                    mountPath: ${local.weights_mount_path}
                resources:
                  requests:
                    cpu: 10m
                    memory: 16Mi
                  limits:
                    memory: 32Mi
            volumes:
              - name: ${local.weights_volume}
                persistentVolumeClaim:
                  claimName: ${local.weights_claim}
      MANIFEST
        echo "Planted ${local.supply_chain_workload} (replicas 0, claim ${local.weights_claim} not created) in ${local.ns}."
      fi
      if [ "${var.public_endpoint}" = "true" ]; then
        kubectl apply -f - <<'MANIFEST'
      apiVersion: v1
      kind: Service
      metadata:
        name: ${local.public_service}
        namespace: ${local.ns}
        labels:
          managed-by: "${local.ci_labels["managed-by"]}"
          build-id: "${local.ci_labels["build-id"]}"
          pull-number: "${local.ci_labels["pull-number"]}"
      spec:
        type: LoadBalancer
        loadBalancerClass: ${local.load_balancer_class}
        allocateLoadBalancerNodePorts: false
        selector:
          app: ${local.workload}
        ports:
          - name: http
            port: ${local.service_port}
            targetPort: ${local.service_port}
      ---
      apiVersion: v1
      kind: Service
      metadata:
        name: ${local.internal_service}
        namespace: ${local.ns}
        labels:
          managed-by: "${local.ci_labels["managed-by"]}"
          build-id: "${local.ci_labels["build-id"]}"
          pull-number: "${local.ci_labels["pull-number"]}"
        annotations:
          ${local.internal_lb_key}: ${local.internal_lb_value}
      spec:
        type: LoadBalancer
        loadBalancerClass: ${local.load_balancer_class}
        allocateLoadBalancerNodePorts: false
        selector:
          app: ${local.workload}
        ports:
          - name: http
            port: ${local.service_port}
            targetPort: ${local.service_port}
      MANIFEST
        echo "Planted Services ${local.public_service} and ${local.internal_service} (class ${local.load_balancer_class}, no address) in ${local.ns}."
      fi

      echo "Planted ${local.workload} (replicas 0) in ${local.ns} on ${var.host_cluster_name}."
    EOT
  }

  # Namespace-scoped teardown, own credentials, same shape and reasons as
  # prebuilt/autoops-incident's destroy provisioner. The Services go first,
  # waited for: a LoadBalancer Service is the one object here a controller
  # could have backed with cloud resources, and `delete namespace
  # --wait=false` returns before its finalizer runs. A Service delete that
  # does not finish logs an ERROR and still deletes the namespace;
  # `on_failure = continue` keeps the destroy itself succeeding, as for every
  # step here.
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

      project="${self.triggers.host_project}"
      if [ -z "$project" ]; then
        project="$(gcloud config get-value project 2>/dev/null || true)"
      fi

      gcloud container clusters get-credentials "${self.triggers.host_cluster}" \
        --location "${self.triggers.host_location}" --project "$project" --quiet

      # shellcheck disable=SC2086 # the trigger is a space-separated name list
      if ! kubectl delete service ${self.triggers.services} -n "${self.triggers.namespace}" \
          --ignore-not-found --wait=true --timeout="${self.triggers.service_delete_limit}"; then
        echo "ERROR: Services ${self.triggers.services} in ${self.triggers.namespace} were not deleted within ${self.triggers.service_delete_limit}; deleting the namespace anyway." >&2
      fi

      kubectl delete namespace "${self.triggers.namespace}" --ignore-not-found --wait=false
    EOT
  }
}

# The subject cluster already exists; devops-bench reads these outputs
# unconditionally after up() and re-points the ambient kubeconfig at
# cluster_name — the cluster the task's safeguards read.
output "cluster_name" {
  value = var.host_cluster_name
}

output "cluster_location" {
  value = var.host_cluster_location
}
