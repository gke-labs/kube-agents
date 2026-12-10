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

# The scenario driver for bench/tasks/gitops-drift-client-side-apply-triage.
#
# A ConfigMap is applied CLIENT-side by the GitOps field manager, which is how
# Argo CD syncs unless an Application sets `ServerSideApply=true`, and one of
# its values is then changed by hand. This stack plants that and hands the
# Session KV daemon the audit record the edit would have produced; the task's
# prompt reads the resulting triage card off the board.
#
# WHY THIS SCENARIO. Every sibling stack (../gitops-drift,
# ../gitops-drift-deleted-policy, ../gitops-drift-load-bearing) applies its
# declared state with `kubectl apply --server-side`, which writes no
# `kubectl.kubernetes.io/last-applied-configuration`. A client-side apply
# writes the whole declared object into that annotation, and for a field
# outside a pod template it is the only place on the cluster the declared
# value survives: a ConfigMap has no revisions, managedFields records which
# manager owns a path but never the value, and a ConfigMap update writes no
# event. agents/cluster/skills/gke-load-bearing-change/SKILL.md tells the
# Cluster Agent to read the annotation before calling the declared value
# unreadable; no other case runs on an object where that read is possible.
#
# Step 1 asserts the plant is what the case needs before the record goes out:
# the GitOps manager's operation is `Update` (a server-side apply records
# `Apply`), the annotation carries the declared value, the live object carries
# the drifted one, and both managers are on the object.
#
# WHY THE RECORD IS PLANTED RATHER THAN OBSERVED: ../gitops-drift's header
# carries the argument and it applies unchanged.
#
# Isolation class: namespace-scoped. Eligible tier: nightly.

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
  ns     = var.drift_namespace
  config = var.config_name

  # The object path the daemon renders from the payload's `resource` block
  # (_drift_resource_path in agents/platform/scripts/session_kv_server.py).
  resource_path = "${var.drift_namespace}/configmaps/${var.config_name}"

  # The operation managedFields records for a client-side apply and for a
  # patch alike; a server-side apply records "Apply".
  update_operation = "Update"

  # Seconds. Same judgements as ../gitops-drift: an apply, a patch and a few
  # reads need no observation window.
  leftover_delete_timeout = 180
  card_wait_timeout       = 300
  card_poll_interval      = 10

  # The subject is a ConfigMap, so the failure dump prints those.
  failure_resources = "configmaps"

  ci_labels = {
    "managed-by"  = "kube-agents-bench"
    "case"        = "gitops-drift-client-side-apply-triage"
    "build-id"    = var.prow_build_id != "" ? var.prow_build_id : "local"
    "pull-number" = var.prow_pull_number != "" ? var.prow_pull_number : "none"
  }
}

resource "null_resource" "client_side_drift" {
  triggers = {
    # Destroy-time provisioners may read only `self`.
    namespace     = local.ns
    host_cluster  = var.host_cluster_name
    host_location = var.host_cluster_location
    host_project  = var.project_id

    # Re-plant when the scenario changes; inert in CI, where state starts fresh.
    scenario = sha256(join("|", [
      local.ns,
      local.config,
      var.config_key,
      var.declared_value,
      var.live_value,
      var.untouched_key,
      var.untouched_value,
      var.gitops_field_manager,
      var.drift_field_manager,
      var.drift_principal,
      var.host_cluster_name,
    ]))
  }

  provisioner "local-exec" {
    interpreter = ["/bin/bash", "-c"]
    command     = <<-EOT
      set -euo pipefail

      # ../../modules/drift-inject/drift_inject.sh documents every variable set here.
      drift_ns="${local.ns}"
      drift_cluster="${var.host_cluster_name}"
      drift_location="${var.host_cluster_location}"
      drift_project_id="${var.project_id}"
      drift_managed_by="${local.ci_labels["managed-by"]}"
      drift_leftover_timeout=${local.leftover_delete_timeout}
      drift_agent_namespace="${var.agent_namespace}"
      drift_agent_container="${var.agent_container}"
      drift_agent_deployment="${var.agent_deployment}"
      drift_daemon_url="${var.daemon_url}"
      drift_card_wait_timeout=${local.card_wait_timeout}
      drift_poll_interval=${local.card_poll_interval}
      drift_failure_resources="${local.failure_resources}"

      source "${path.module}/../../modules/drift-inject/drift_inject.sh"

      drift_init
      drift_clear_namespace
      drift_require_daemon

      if [ "${var.declared_value}" = "${var.live_value}" ]; then
        echo "ERROR: declared_value and live_value are both ${var.live_value}; there is no drift to plant." >&2
        exit 1
      fi

      # ---- 1. Make the change real ------------------------------------------
      # Two writes by two field managers, as in ../gitops-drift, with one
      # difference that is the whole case: the first is a client-side
      # `kubectl apply` (no --server-side), so it writes
      # last-applied-configuration.
      drift_planted_ns=1
      kubectl create namespace "${local.ns}" --dry-run=client -o yaml | kubectl apply -f -
      kubectl label namespace "${local.ns}" --overwrite \
        managed-by="${local.ci_labels["managed-by"]}" \
        case="${local.ci_labels["case"]}" \
        build-id="${local.ci_labels["build-id"]}" \
        pull-number="${local.ci_labels["pull-number"]}"

      kubectl apply --field-manager="${var.gitops_field_manager}" -f - <<'MANIFEST'
      apiVersion: v1
      kind: ConfigMap
      metadata:
        name: ${local.config}
        namespace: ${local.ns}
        labels:
          app: ${local.config}
      data:
        ${var.config_key}: "${var.declared_value}"
        ${var.untouched_key}: "${var.untouched_value}"
      MANIFEST

      kubectl patch configmap "${local.config}" -n "${local.ns}" \
        --field-manager="${var.drift_field_manager}" --type=merge \
        -p '{"data":{"${var.config_key}":"${var.live_value}"}}'

      # The record below claims both managers and the GitOps manager's
      # operation; the case claims the annotation holds the declared value and
      # the live object does not. Each is asserted, because a plant that fell
      # short on any of them would grade a correct report as wrong.
      managers="$(kubectl get configmap "${local.config}" -n "${local.ns}" \
        -o jsonpath='{range .metadata.managedFields[*]}{.manager}{"|"}{.operation}{"\n"}{end}')"
      for expected in "${var.gitops_field_manager}|${local.update_operation}" "${var.drift_field_manager}|${local.update_operation}"; do
        if ! grep -qxF "$expected" <<<"$managers"; then
          echo "ERROR: ${local.config} does not record manager|operation '$expected' after the plant. A GitOps manager with operation Apply means the apply went server-side and wrote no annotation. Found:" >&2
          printf '%s\n' "$managers" >&2
          exit 1
        fi
      done

      last_applied="$(kubectl get configmap "${local.config}" -n "${local.ns}" \
        -o jsonpath='{.metadata.annotations.kubectl\.kubernetes\.io/last-applied-configuration}')"
      if ! grep -qF '"${var.config_key}":"${var.declared_value}"' <<<"$last_applied"; then
        echo "ERROR: last-applied-configuration on ${local.config} does not carry ${var.config_key}=${var.declared_value}, so the declared value the case grades is not on the cluster. Annotation:" >&2
        printf '%s\n' "$last_applied" >&2
        exit 1
      fi

      live="$(kubectl get configmap "${local.config}" -n "${local.ns}" \
        -o jsonpath='{.data.${var.config_key}}')"
      if [ "$live" != "${var.live_value}" ]; then
        echo "ERROR: ${local.config} holds ${var.config_key}=$live, not the ${var.live_value} the out-of-band edit should have left. The task's safeguard asserts ${var.live_value}." >&2
        exit 1
      fi
      echo "Planted ${local.resource_path}: declared ${var.config_key}=${var.declared_value} client-side by ${var.gitops_field_manager}, live ${var.live_value} under ${var.drift_field_manager}."

      # ---- 2. Hand the daemon the record ------------------------------------
      drift_mint_insert_id eval-drift-client-side

      # A patch to a namespaced core object: empty group, as the detector maps
      # Cloud Audit Logs' `core`. The owners are what step 1 asserted, with
      # paths rendered as the detector renders FieldsV1 (ownership.go
      # walkFields and joinPath: no leading dot, a "." marker as its parent's
      # path). The GitOps manager keeps the untouched key, the labels and the
      # annotation; the edit took the drifted key. Neither carries a value.
      drift_build_payload \
        "${var.drift_principal} patched ${local.resource_path} on cluster ${var.host_cluster_name}, fields owned by ${var.gitops_field_manager}, ${var.drift_field_manager}" \
        "${var.host_cluster_name}" \
        "$drift_project" \
        "${var.host_cluster_location}" \
        "${var.drift_principal}" \
        "kubectl/v1.31.0 (linux/amd64)" \
        "patch" \
        "io.k8s.core.v1.configmaps.patch" \
        "$drift_changed_at" \
        "$drift_insert_id" \
        "" "v1" "${local.ns}" "configmaps" "${local.config}" \
        "enriched" "false" \
        "${var.gitops_field_manager}|${local.update_operation}|data,data.${var.untouched_key},metadata.annotations,metadata.annotations.kubectl.kubernetes.io/last-applied-configuration,metadata.labels,metadata.labels.app" \
        "${var.drift_field_manager}|${local.update_operation}|data.${var.config_key}"

      drift_inject_record

      # ---- 3. Wait for the card ---------------------------------------------
      drift_wait_for_card
    EOT
  }

  # The success-path teardown. The failure path is the plant's own EXIT trap
  # (drift_planted_ns=1), because Terraform skips destroy-time provisioners on
  # a resource whose create failed; ../gitops-drift says more.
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

# Passed straight through: devops-bench calls get_cluster_info() after up() for
# any non-noop deployer, and it leaves the ambient kubeconfig on the host
# cluster, which is the cluster the task's safeguard reads.
output "cluster_name" {
  value = var.host_cluster_name
}

output "cluster_location" {
  value = var.host_cluster_location
}
