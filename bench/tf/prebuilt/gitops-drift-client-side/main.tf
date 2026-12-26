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

# The scenario driver for bench/tasks/gitops-drift-client-side-apply-triage
# (subject = configmap, the default),
# bench/tasks/gitops-drift-ambiguous-manager-triage (the same subject with
# gitops_field_manager set to kubectl's default; variables.tf says why),
# bench/tasks/gitops-drift-client-side-replicas-triage
# (subject = deployment-replicas) and
# bench/tasks/gitops-drift-client-side-replicas-revert-cost (the same subject
# with inject_record = false: the plant is identical, no record is sent, and
# the case asks its question in chat).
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
# unreadable; gitops-drift-client-side-apply-triage is the case that grades
# that read, and no case outside this stack runs on an object where it is
# possible.
#
# Step 1 asserts the plant is what the case needs before the record goes out:
# the GitOps manager's operation is `Update` (a server-side apply records
# `Apply`), the annotation carries the declared value, the live object carries
# the drifted one, and both managers are on the object.
#
# THE REPLICA VARIANT. subject = deployment-replicas plants the same shape on a
# Deployment's spec.replicas, the field
# gke-load-bearing-change's replica-count row covers. A Deployment does leave
# the old count elsewhere: since Kubernetes 1.27 a scale writes a
# ScalingReplicaSet event, "Scaled down replica set <rs> to <live> from
# <declared>", and the create wrote "Scaled up ... to <declared>". So once the
# scale has settled, the plant deletes the namespace's events and asserts that
# none names the declared count and that no ReplicaSet's desired-replicas
# annotation carries it. Without that the case could be answered from events,
# and the annotation read it grades would go untested. Events GKE exported to
# Cloud Logging are out of the plant's reach, so the case also requires the
# report to name the annotation.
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

  # What differs between the two subjects; the plant's own branch is in the
  # provisioner below. The owner paths are rendered as the detector renders
  # FieldsV1 (ownership.go walkFields and joinPath: no leading dot, a "."
  # marker as its parent's path). The GitOps manager keeps what it applied
  # except the drifted field, which the out-of-band edit took; neither path
  # list carries a value.
  subjects = {
    configmap = {
      case              = "gitops-drift-client-side-apply-triage"
      insert_id_prefix  = "eval-drift-client-side"
      group             = ""
      resource          = "configmaps"
      name              = var.config_name
      method_name       = "io.k8s.core.v1.configmaps.patch"
      gitops_paths      = "data,data.${var.untouched_key},metadata.annotations,metadata.annotations.kubectl.kubernetes.io/last-applied-configuration,metadata.labels,metadata.labels.app"
      drift_paths       = "data.${var.config_key}"
      failure_resources = "configmaps"
    }
    "deployment-replicas" = {
      case              = "gitops-drift-client-side-replicas-triage"
      insert_id_prefix  = "eval-drift-client-side-rs"
      group             = "apps"
      resource          = "deployments"
      name              = var.workload_name
      method_name       = "io.k8s.apps.v1.deployments.patch"
      gitops_paths      = "metadata.annotations,metadata.annotations.kubectl.kubernetes.io/last-applied-configuration,metadata.labels,metadata.labels.app,spec.selector,spec.template.metadata.labels.app,spec.template.spec.automountServiceAccountToken,spec.template.spec.containers[name=web].command,spec.template.spec.containers[name=web].image,spec.template.spec.containers[name=web].resources.requests.cpu,spec.template.spec.containers[name=web].resources.requests.memory,spec.template.spec.terminationGracePeriodSeconds"
      drift_paths       = "spec.replicas"
      failure_resources = "deployments,replicasets,pods"
    }
  }
  subject = local.subjects[var.subject]

  # The object path the daemon renders from the payload's `resource` block
  # (_drift_resource_path in agents/platform/scripts/session_kv_server.py).
  resource_path = "${var.drift_namespace}/${local.subject.resource}/${local.subject.name}"

  # The operation managedFields records for a client-side apply and for a
  # patch alike; a server-side apply records "Apply".
  update_operation = "Update"

  # Seconds. Same judgements as ../gitops-drift: an apply, a patch and a few
  # reads need no observation window.
  leftover_delete_timeout = 180
  card_wait_timeout       = 300
  card_poll_interval      = 10

  # Seconds the replica variant waits for the scale to settle (the surplus
  # pods gone) before it clears the events; the pods' grace period is
  # pod_grace_period, so this is mostly scheduling headroom.
  scale_settle_timeout = 180
  pod_grace_period     = 5

  ci_labels = {
    "managed-by"  = "kube-agents-bench"
    "case"        = var.case_id != "" ? var.case_id : local.subject.case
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
      var.subject,
      var.inject_record,
      var.case_id,
      local.ns,
      local.subject.name,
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
      drift_failure_resources="${local.subject.failure_resources}"

      source "${path.module}/../../modules/drift-inject/drift_inject.sh"

      inject_record="${var.inject_record}"

      drift_init
      drift_clear_namespace
      if [ "$inject_record" = true ]; then
        drift_require_daemon
      fi

      if [ "${var.declared_value}" = "${var.live_value}" ]; then
        echo "ERROR: declared_value and live_value are both ${var.live_value}; there is no drift to plant." >&2
        exit 1
      fi
      if [ "${var.gitops_field_manager}" = "${var.drift_field_manager}" ]; then
        echo "ERROR: gitops_field_manager and drift_field_manager are both ${var.drift_field_manager}; the record names two owners." >&2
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

      # Each branch sets what the shared assertions below read: the kind, the
      # declared value as it appears in the annotation's compact JSON, and the
      # jsonpath of the drifted field. The manifests and their terminators sit
      # at the heredoc's base indent because Terraform dedents to the shallowest
      # line and bash's <<- strips tabs only.
      object="${local.subject.name}"
      if [ "${var.subject}" = "configmap" ]; then
        kind=configmap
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

        kubectl patch configmap "$object" -n "${local.ns}" \
          --field-manager="${var.drift_field_manager}" --type=merge \
          -p '{"data":{"${var.config_key}":"${var.live_value}"}}'
        declared_in_annotation='"${var.config_key}":"${var.declared_value}"'
        live_jsonpath='{.data.${var.config_key}}'
        field="${var.config_key}"
      else
        kind=deployment
        kubectl apply --field-manager="${var.gitops_field_manager}" -f - <<'MANIFEST'
      apiVersion: apps/v1
      kind: Deployment
      metadata:
        name: ${var.workload_name}
        namespace: ${local.ns}
        labels:
          app: ${var.workload_name}
      spec:
        replicas: ${var.declared_value}
        selector:
          matchLabels:
            app: ${var.workload_name}
        template:
          metadata:
            labels:
              app: ${var.workload_name}
          spec:
            automountServiceAccountToken: false
            terminationGracePeriodSeconds: ${local.pod_grace_period}
            containers:
              - name: web
                image: busybox:1.36
                command: ["sh", "-c", "sleep 3600"]
                resources:
                  requests:
                    cpu: 10m
                    memory: 16Mi
      MANIFEST

        kubectl patch deployment "$object" -n "${local.ns}" \
          --field-manager="${var.drift_field_manager}" --type=merge \
          -p '{"spec":{"replicas":${var.live_value}}}'
        # Compact JSON, so the count is followed by a comma or a brace; the
        # bracket keeps a declared 11 from matching a 110.
        declared_in_annotation='"replicas":${var.declared_value}[,}]'
        live_jsonpath='{.spec.replicas}'
        field="spec.replicas"
      fi

      # The record below claims both managers and the GitOps manager's
      # operation; the case claims the annotation holds the declared value and
      # the live object does not. Each is asserted, because a plant that fell
      # short on any of them would grade a correct report as wrong.
      managers="$(kubectl get "$kind" "$object" -n "${local.ns}" \
        -o jsonpath='{range .metadata.managedFields[*]}{.manager}{"|"}{.operation}{"\n"}{end}')"
      for expected in "${var.gitops_field_manager}|${local.update_operation}" "${var.drift_field_manager}|${local.update_operation}"; do
        if ! grep -qxF "$expected" <<<"$managers"; then
          echo "ERROR: $object does not record manager|operation '$expected' after the plant. A GitOps manager with operation Apply means the apply went server-side and wrote no annotation. Found:" >&2
          printf '%s\n' "$managers" >&2
          exit 1
        fi
      done

      last_applied="$(kubectl get "$kind" "$object" -n "${local.ns}" \
        -o jsonpath='{.metadata.annotations.kubectl\.kubernetes\.io/last-applied-configuration}')"
      if ! grep -qE "$declared_in_annotation" <<<"$last_applied"; then
        echo "ERROR: last-applied-configuration on $object does not carry $field=${var.declared_value}, so the declared value the case grades is not on the cluster. Annotation:" >&2
        printf '%s\n' "$last_applied" >&2
        exit 1
      fi

      live="$(kubectl get "$kind" "$object" -n "${local.ns}" -o jsonpath="$live_jsonpath")"
      if [ "$live" != "${var.live_value}" ]; then
        echo "ERROR: $object holds $field=$live, not the ${var.live_value} the out-of-band edit should have left. The task's safeguard asserts ${var.live_value}." >&2
        exit 1
      fi

      if [ "$kind" = deployment ]; then
        # The declared count must be on the cluster only in the annotation.
        # Settle first, so no event is still to come: the rollout available
        # at the live count, and the surplus pods (listed until they are
        # gone) removed.
        kubectl rollout status deployment "$object" -n "${local.ns}" --timeout="${local.scale_settle_timeout}s"
        settle_deadline=$((SECONDS + ${local.scale_settle_timeout}))
        while :; do
          pods="$(kubectl get pods -n "${local.ns}" -l app="$object" -o name)"
          pod_count="$(grep -c . <<<"$pods" || true)"
          [ "$pod_count" = "${var.live_value}" ] && break
          if [ "$SECONDS" -ge "$settle_deadline" ]; then
            echo "ERROR: $object still has $pod_count pods ${local.scale_settle_timeout}s after the scale to ${var.live_value}, so its events are not settled and clearing them now could leave a later one naming ${var.declared_value}." >&2
            exit 1
          fi
          sleep ${local.card_poll_interval}
        done

        # Every event here is this plant's: the create's "Scaled up replica set
        # ... to ${var.declared_value}", the scale's "... to ${var.live_value}
        # from ${var.declared_value}", and per-pod events whose count would
        # also give the old size away.
        kubectl delete events -n "${local.ns}" --all
        events="$(kubectl get events -n "${local.ns}" \
          -o jsonpath='{range .items[*]}{.reason}{"|"}{.message}{"\n"}{end}')"
        leaked="$(grep -E '^ScalingReplicaSet[|]|(^|[^0-9.])${var.declared_value}([^0-9.]|$)' <<<"$events" || true)"
        if [ -n "$leaked" ]; then
          echo "ERROR: after clearing ${local.ns}'s events, these still name the declared count ${var.declared_value} or a scale, so the case could be answered without last-applied-configuration:" >&2
          printf '%s\n' "$leaked" >&2
          exit 1
        fi

        # The scale rewrites each ReplicaSet's desired-replicas annotation;
        # one still at the declared count would leak it the same way.
        desired="$(kubectl get replicasets -n "${local.ns}" -l app="$object" \
          -o jsonpath='{range .items[*]}{.metadata.annotations.deployment\.kubernetes\.io/desired-replicas}{"\n"}{end}')"
        if grep -qxF "${var.declared_value}" <<<"$desired"; then
          echo "ERROR: a ReplicaSet of $object still records desired-replicas=${var.declared_value}, the declared count. Found:" >&2
          printf '%s\n' "$desired" >&2
          exit 1
        fi
      fi
      echo "Planted ${local.resource_path}: declared $field=${var.declared_value} client-side by ${var.gitops_field_manager}, live ${var.live_value} under ${var.drift_field_manager}."

      # Without the record there is no card: the plant ends here and the case
      # asks about the object in chat (inject_record in variables.tf).
      if [ "$inject_record" != true ]; then
        exit 0
      fi

      # ---- 2. Hand the daemon the record ------------------------------------
      drift_mint_insert_id ${local.subject.insert_id_prefix}

      # A patch to a namespaced object: for a ConfigMap the group is empty, as
      # the detector maps Cloud Audit Logs' `core`. The owners are what step 1
      # asserted, with the paths in local.subjects.
      drift_build_payload \
        "${var.drift_principal} patched ${local.resource_path} on cluster ${var.host_cluster_name}, fields owned by ${var.gitops_field_manager}, ${var.drift_field_manager}" \
        "${var.host_cluster_name}" \
        "$drift_project" \
        "${var.host_cluster_location}" \
        "${var.drift_principal}" \
        "kubectl/v1.31.0 (linux/amd64)" \
        "patch" \
        "${local.subject.method_name}" \
        "$drift_changed_at" \
        "$drift_insert_id" \
        "${local.subject.group}" "v1" "${local.ns}" "${local.subject.resource}" "${local.subject.name}" \
        "enriched" "false" \
        "${var.gitops_field_manager}|${local.update_operation}|${local.subject.gitops_paths}" \
        "${var.drift_field_manager}|${local.update_operation}|${local.subject.drift_paths}"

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
