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

# The scenario driver for bench/tasks/cron-run-output-answered-from-saved-run.
#
# It writes one run document into the platform profile's cron/output for a job
# on the roster, in the scheduler's no_agent shape (a header, a separator line,
# then what the script printed), dated at a fixed past time. The task then asks
# what that run posted and grades that the reply quotes it, read through the
# `get_cron_runs` tool: the documents are on the agent pod, which the sandbox
# shell does not carry, so nothing else holds the planted names.
#
# WHY A PAST DATE AND A BACKDATED MTIME. The name sorts oldest, so the case does
# not depend on the day it runs and no real run shares it. Readers that pick a
# job's newest run by modification time (chat_delivery_watch.newest_output)
# would otherwise take the planted file as the job's latest run, so its mtime
# is set to the time it names.
#
# WHY THE MARKER. A file already at that path that this stack did not write is
# left alone and the apply fails; teardown removes the file only when it
# carries the marker.
#
# Isolation class: read-only against the cluster; one file on the agent pod's
# data volume, removed at teardown. Eligible tier: nightly.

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
  marker   = "<!-- bench:cron-run-output -->"
  run_time = replace(replace(var.stamp, "_", " "), "/-(\\d\\d)-(\\d\\d)$/", ":$1:$2")
  # The scheduler's no_agent document: a header, a separator line, then what
  # the script printed (agents/platform/scripts/test_cron_runs.py holds a real one).
  run_document = join("\n", concat(
    [
      "# Cron Job: Topology Skew & Leeway Watch",
      "",
      "**Job ID:** ${var.job_id}",
      "**Run Time:** ${local.run_time}",
      "**Mode:** no_agent (script)",
      "",
      "---",
      "",
      "**${length(var.workload_names)} pod placement problems have cleared**",
    ],
    [for name in var.workload_names : "- ${name} (eval-cron-output) on ${var.host_cluster_name}"],
    [local.marker, ""],
  ))
  run_path = "${var.profile_home}/cron/output/${var.job_id}/${var.stamp}.md"
}

resource "null_resource" "run_document" {
  triggers = {
    host_cluster     = var.host_cluster_name
    host_location    = var.host_cluster_location
    host_project     = var.project_id
    agent_namespace  = var.agent_namespace
    agent_deployment = var.agent_deployment
    agent_container  = var.agent_container
    run_path         = local.run_path
    marker           = local.marker
    run_time         = local.run_time
    document         = sha256(local.run_document)
  }

  provisioner "local-exec" {
    interpreter = ["/bin/bash", "-c"]
    environment = {
      RUN_DOCUMENT = local.run_document
    }
    command = <<-EOT
      set -euo pipefail

      work_dir="$(mktemp -d)"
      # A kubeconfig of its own, for the reason gitops-drift gives.
      KUBECONFIG="$work_dir/config"
      export KUBECONFIG
      trap 'rm -rf "$work_dir"' EXIT
      trap 'exit 143' TERM INT

      project="${var.project_id}"
      if [ -z "$project" ]; then
        project="$(gcloud config get-value project 2>/dev/null || true)"
      fi
      if [ -z "$project" ]; then
        echo "ERROR: no project id. Pass -var project_id=... or set a gcloud default project." >&2
        exit 1
      fi
      gcloud container clusters get-credentials "${var.host_cluster_name}" \
        --location "${var.host_cluster_location}" --project "$project" --quiet

      printf '%s' "$RUN_DOCUMENT" | kubectl exec -i "deployment/${var.agent_deployment}" \
        -n "${var.agent_namespace}" -c "${var.agent_container}" -- sh -c '
          set -eu
          path="$1"; marker="$2"; run_time="$3"
          if [ -e "$path" ] && ! grep -qF "$marker" "$path"; then
            echo "ERROR: $path exists and this stack did not write it; refusing to overwrite a real run." >&2
            exit 1
          fi
          mkdir -p "$(dirname "$path")"
          cat > "$path.tmp"
          mv "$path.tmp" "$path"
          touch -d "$run_time" "$path"
          ls -l "$path"
        ' sh "${local.run_path}" "${local.marker}" "${local.run_time}"
      echo "Planted the ${var.job_id} run document at ${local.run_path}."
    EOT
  }

  provisioner "local-exec" {
    when        = destroy
    interpreter = ["/bin/bash", "-c"]
    command     = <<-EOT
      set -euo pipefail
      work_dir="$(mktemp -d)"
      KUBECONFIG="$work_dir/config"
      export KUBECONFIG
      trap 'rm -rf "$work_dir"' EXIT
      project="${self.triggers.host_project}"
      if [ -z "$project" ]; then
        project="$(gcloud config get-value project 2>/dev/null || true)"
      fi
      gcloud container clusters get-credentials "${self.triggers.host_cluster}" \
        --location "${self.triggers.host_location}" --project "$project" --quiet
      kubectl exec "deployment/${self.triggers.agent_deployment}" -n "${self.triggers.agent_namespace}" \
        -c "${self.triggers.agent_container}" -- sh -c '
          if [ -e "$1" ] && grep -qF "$2" "$1"; then rm -f "$1"; echo "Removed $1."; else echo "Nothing of ours at $1."; fi
        ' sh "${self.triggers.run_path}" "${self.triggers.marker}"
    EOT
  }
}

# Passed straight through, for the reason gitops-drift gives.
output "cluster_name" {
  value = var.host_cluster_name
}

output "cluster_location" {
  value = var.host_cluster_location
}
