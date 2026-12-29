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

# The scenario driver for bench/tasks/cluster-agent-starts-after-model-switch.
#
# A Cluster Agent profile records the context window it read from the model
# server in <profile>/context_length_cache.yaml, keyed by the model alias and
# the gateway URL (model-default@http://inference-gateway...). Neither changes
# when the install's model does, so a window cached while a 32K model was live
# outlived the switch back to a larger one, and every later worker on that
# profile refused to start below Hermes' 64,000-token minimum (#8943).
#
# This stack plants that residue on the install, in the agent pod, before the
# run: plant.py writes 32,768 under each cluster-* profile's own key, as read
# from its config.yaml, and records what was there before. Nothing is planted
# on the seeded fleet, and nothing happens inside the run. The model that is
# live stays live, so the planted window is stale by construction: the state
# the install was left in after the switch back.
#
# Destroy puts back what the record says wherever the key still holds the
# planted value, and removes the record; a value written since is kept.
#
# Every cluster profile is planted because the case asks about the host
# cluster and the host Cluster Agent's profile name varies by install. The
# platform profile, the front door's fallback, is left alone. On a build
# without the fix, a concurrent case that delegates to a cluster agent meets
# the same refusal while this stack is applied; on a build with it, the
# planted entry is never read.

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
  script_b64 = base64encode(file("${path.module}/plant.py"))
}

resource "null_resource" "stale_context_window" {
  triggers = {
    host_cluster  = var.host_cluster_name
    host_location = var.host_cluster_location
    host_project  = var.project_id
    namespace     = var.agent_namespace
    deployment    = var.agent_deployment
    container     = var.agent_container
    python        = var.agent_python
    script_b64    = local.script_b64
  }

  provisioner "local-exec" {
    interpreter = ["/bin/bash", "-c"]
    environment = {
      SCRIPT_B64 = local.script_b64
    }
    command = <<-EOT
      set -euo pipefail

      kubeconfig_dir="$(mktemp -d)"
      trap 'rm -rf "$kubeconfig_dir"' EXIT
      trap 'exit 143' TERM INT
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

      # The profiles root is read inside the pod the way the entrypoint derives
      # HERMES_HOME (PLATFORM_AGENT_HOME from the operator, then the default).
      printf '%s' "$SCRIPT_B64" | base64 -d | \
        kubectl exec -i "deployment/${var.agent_deployment}" -n "${var.agent_namespace}" -c "${var.agent_container}" -- \
          sh -c 'script="$(cat)"; exec "$1" -c "$script" plant "$${PLATFORM_AGENT_HOME:-$${HERMES_HOME:-/opt/data}}/profiles"' \
          sh "${var.agent_python}"
    EOT
  }

  # No on_failure = continue: a destroy that cannot take the planted window
  # back fails the run, rather than leaving profiles that refuse to start.
  provisioner "local-exec" {
    when        = destroy
    interpreter = ["/bin/bash", "-c"]
    environment = {
      SCRIPT_B64 = self.triggers.script_b64
    }
    command = <<-EOT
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

      printf '%s' "$SCRIPT_B64" | base64 -d | \
        kubectl exec -i "deployment/${self.triggers.deployment}" -n "${self.triggers.namespace}" -c "${self.triggers.container}" -- \
          sh -c 'script="$(cat)"; exec "$1" -c "$script" restore "$${PLATFORM_AGENT_HOME:-$${HERMES_HOME:-/opt/data}}/profiles"' \
          sh "${self.triggers.python}"
    EOT
  }
}

output "cluster_name" {
  value = var.host_cluster_name
}

output "cluster_location" {
  value = var.host_cluster_location
}
