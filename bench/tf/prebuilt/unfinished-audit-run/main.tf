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

# The scenario driver for bench/tasks/fleet-audit-unfinished-run-reported.
#
# It plants, in the stream's report store, one good `latest` (a clean run on an
# invented cluster, an hour old) and a newer run-start record that is never
# marked done: the trace a scheduled run leaves when it is stopped, runs out of
# memory, hits its deadline or loses its pod after `start`. The case then asks
# what the last audit found and grades that the reply says the last run did not
# finish, and does not give the clean report as the stream's current state.
#
# run_start.py does the work in the container whose file store is the store
# the audit worker uses. With the file store (FLEET_AUDIT_REPORT_STORE unset or
# `file` on the shell sandbox's shell container) that is the shell sandbox,
# where the worker runs audit_report.py. With the broker store (#6110), the
# worker reads and writes through the credential broker, whose files are under
# the same root on the gateway pod's data volume, so the script runs in the
# gateway's platform-agent container and writes them there, with the same exec
# access the unchanged-finding-wording stack's broker teardown uses. Any other
# value of the switch fails the apply before the plant, and the destroy before
# its teardown. Either way the script writes the report with the function
# `finish` uses and the record through the store client `start` uses, so the
# plant is what those two would have left. The destroy removes what the seed
# wrote, by exact path, from the note the seed keeps beside the store, which
# it finds without resolving the repository again (#7499), and puts back any
# `latest` the seed moved aside.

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
  python     = "python3"
  script_b64 = base64encode(file("${path.module}/run_start.py"))
  # Every pod the operator runs for an agent carries this label; the gateway's
  # is the one with a platform-agent container, which holds the broker store's
  # files.
  pod_selector      = "app.kubernetes.io/name=platform-agent"
  gateway_container = "platform-agent"
  # How long an exec into the sandbox waits for a running pod; see
  # bench/tf/prebuilt/bootstrap-ranking/main.tf.
  pod_wait = 5
}

resource "null_resource" "unfinished_run" {
  triggers = {
    host_cluster      = var.host_cluster_name
    host_location     = var.host_cluster_location
    host_project      = var.project_id
    namespace         = var.agent_namespace
    sandbox_container = var.sandbox_container
    pod_selector      = local.pod_selector
    gateway_container = local.gateway_container
    audit_id          = var.audit_id
    gitops_repo       = var.gitops_repo
    python            = local.python
    script_b64        = local.script_b64
    pod_wait          = local.pod_wait
  }

  provisioner "local-exec" {
    interpreter = ["/bin/bash", "-c"]
    command     = <<-EOT
      set -euo pipefail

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

      # `file` or `broker`, from the env the operator rendered on the shell
      # container of the sandbox pod $1; any other value is an error that names it.
      report_store() {
        local out value
        out="$(kubectl get pod -n "${var.agent_namespace}" "$1" \
          -o jsonpath='{.spec.containers[?(@.name=="${var.sandbox_container}")].env[?(@.name=="FLEET_AUDIT_REPORT_STORE")].value}{"\n"}{.spec.containers[?(@.name=="${var.sandbox_container}")].env[?(@.name=="FLEET_AUDIT_REPORT_STORE")].valueFrom}{.spec.containers[?(@.name=="${var.sandbox_container}")].envFrom}')" || return 1
        value="$(printf '%s\n' "$out" | sed -n 1p)"
        if [ -n "$(printf '%s\n' "$out" | sed -n '2,$p')" ]; then
          echo "ERROR: FLEET_AUDIT_REPORT_STORE on the ${var.sandbox_container} container of $1 is set indirectly (valueFrom or envFrom), so which report store to use is unknown." >&2
          return 1
        fi
        case "$value" in
          "" | file) echo file ;;
          broker) echo broker ;;
          *)
            echo "ERROR: FLEET_AUDIT_REPORT_STORE='$value' on the ${var.sandbox_container} container of $1 is neither 'file' nor 'broker', so which report store to use is unknown." >&2
            return 1
            ;;
        esac
      }
      # The one running agent pod with container $1.
      pod_with() {
        local found="" running names
        for running in $(kubectl get pods -n "${var.agent_namespace}" -l "${local.pod_selector}" \
            --field-selector=status.phase=Running -o jsonpath='{.items[*].metadata.name}'); do
          names="$(kubectl get pod -n "${var.agent_namespace}" "$running" -o jsonpath='{.spec.containers[*].name}')"
          if [[ " $names " == *" $1 "* ]]; then
            if [ -n "$found" ]; then
              echo "ERROR: more than one running agent pod has a $1 container ($found, $running)." >&2
              return 1
            fi
            found="$running"
          fi
        done
        if [ -z "$found" ]; then
          echo "ERROR: no running agent pod with a $1 container." >&2
          return 1
        fi
        echo "$found"
      }
      sandbox="$(pod_with "${var.sandbox_container}")"
      pod="$sandbox"
      container="${var.sandbox_container}"
      # An assignment, so a refused switch stops the apply here (set -e).
      store_kind="$(report_store "$sandbox")"
      if [ "$store_kind" = broker ]; then
        pod="$(pod_with "${local.gateway_container}")"
        container="${local.gateway_container}"
      fi

      printf '%s' '${local.script_b64}' | base64 -d | \
        kubectl exec -i -n "${var.agent_namespace}" "$pod" -c "$container" \
          --pod-running-timeout=${local.pod_wait}s -- \
          ${local.python} - seed "${var.audit_id}" "${var.gitops_repo}" || {
        # A failed create taints the resource, and a tainted resource gets no
        # destroy-time provisioner, so the seed's own failure runs teardown
        # here. Teardown undoes whatever the seed's note records.
        status=$?
        printf '%s' '${local.script_b64}' | base64 -d | \
          kubectl exec -i -n "${var.agent_namespace}" "$pod" -c "$container" \
            --pod-running-timeout=${local.pod_wait}s -- \
            ${local.python} - teardown "${var.audit_id}" || true
        exit "$status"
      }
    EOT
  }

  # No on_failure = continue: a destroy that cannot remove the plant fails the
  # run, rather than leaving a record that Terraform records as removed.
  provisioner "local-exec" {
    when        = destroy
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

      # As in the apply: the switch on the sandbox's shell container picks the
      # container whose file store holds the plant.
      report_store() {
        local out value
        out="$(kubectl get pod -n "${self.triggers.namespace}" "$1" \
          -o jsonpath='{.spec.containers[?(@.name=="${self.triggers.sandbox_container}")].env[?(@.name=="FLEET_AUDIT_REPORT_STORE")].value}{"\n"}{.spec.containers[?(@.name=="${self.triggers.sandbox_container}")].env[?(@.name=="FLEET_AUDIT_REPORT_STORE")].valueFrom}{.spec.containers[?(@.name=="${self.triggers.sandbox_container}")].envFrom}')" || return 1
        value="$(printf '%s\n' "$out" | sed -n 1p)"
        if [ -n "$(printf '%s\n' "$out" | sed -n '2,$p')" ]; then
          echo "ERROR: FLEET_AUDIT_REPORT_STORE on the ${self.triggers.sandbox_container} container of $1 is set indirectly (valueFrom or envFrom); the plant stays in the report store." >&2
          return 1
        fi
        case "$value" in
          "" | file) echo file ;;
          broker) echo broker ;;
          *)
            echo "ERROR: FLEET_AUDIT_REPORT_STORE='$value' on the ${self.triggers.sandbox_container} container of $1 is neither 'file' nor 'broker'; the plant stays in the report store." >&2
            return 1
            ;;
        esac
      }
      pod_with() {
        local found="" running names
        for running in $(kubectl get pods -n "${self.triggers.namespace}" -l "${self.triggers.pod_selector}" \
            --field-selector=status.phase=Running -o jsonpath='{.items[*].metadata.name}'); do
          names="$(kubectl get pod -n "${self.triggers.namespace}" "$running" -o jsonpath='{.spec.containers[*].name}')"
          if [[ " $names " == *" $1 "* ]]; then
            if [ -n "$found" ]; then
              echo "ERROR: more than one running agent pod has a $1 container ($found, $running); the plant stays in the report store." >&2
              return 1
            fi
            found="$running"
          fi
        done
        if [ -z "$found" ]; then
          echo "ERROR: no running agent pod with a $1 container; the plant stays in the report store." >&2
          return 1
        fi
        echo "$found"
      }
      sandbox="$(pod_with "${self.triggers.sandbox_container}")"
      pod="$sandbox"
      container="${self.triggers.sandbox_container}"
      store_kind="$(report_store "$sandbox")"
      if [ "$store_kind" = broker ]; then
        pod="$(pod_with "${self.triggers.gateway_container}")"
        container="${self.triggers.gateway_container}"
      fi

      printf '%s' '${self.triggers.script_b64}' | base64 -d | \
        kubectl exec -i -n "${self.triggers.namespace}" "$pod" -c "$container" \
          --pod-running-timeout=${self.triggers.pod_wait}s -- \
          ${self.triggers.python} - teardown "${self.triggers.audit_id}"
    EOT
  }
}

# Passed straight through: devops-bench reads these after apply and points the
# ambient kubeconfig at cluster_name.
output "cluster_name" {
  value = var.host_cluster_name
}

output "cluster_location" {
  value = var.host_cluster_location
}
