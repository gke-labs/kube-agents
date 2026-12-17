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
# spec.replicas: 0, deliberately. Every check this case grades is a SPEC
# check, the SOP's §2 discriminator reads the workload dump (no replica
# filter), and zero replicas means the multi-GB vLLM image is never pulled,
# no server ever runs, no port is ever open — the inference-endpoint-public
# check has no Service to find and the plant costs the host cluster nothing.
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

    manifest = sha256(join("|", [
      local.ns,
      local.workload,
      var.model_image,
      var.plaintext_env_name,
      var.plaintext_env_value,
      var.host_cluster_name,
      tostring(var.supply_chain_workload),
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

      echo "Planted ${local.workload} (replicas 0) in ${local.ns} on ${var.host_cluster_name}."
    EOT
  }

  # Namespace-scoped teardown, own credentials, same shape and reasons as
  # prebuilt/autoops-incident's destroy provisioner.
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
