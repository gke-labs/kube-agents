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

# A scenario driver for the project planner's weekly review cases (#8281).
#
# The review runs as the project-review-canary built-in schedule, and a chat
# turn can't start a scheduled run, so this stack makes the runs before the
# turn and records what the checks need:
#
# 1. github_plant.py, on the bench runner with the write token, finds the
#    stalled and uncited issues provisioning opened once on the GitOps
#    repository (scripts/provision_ci_pool_project_repo.sh). For f_one and
#    f_capped it plants two open incident issues and a merged pull request
#    that fixes them, each titled with this run's mark.
# 2. project_review_fixture.py, in the gateway pod's platform-agent
#    container, moves the review stream's store directories aside, so the run
#    starts from no state, or, for f_capped, from a seed state naming five
#    unrecorded candidates built from the planted links.
# 3. The fixture state (what was planted, by link) is written in that
#    container at /opt/data/.bench-project-review-fixture.json, where the
#    checks read it.
# 4. The builtin-schedule-run-now stack, as a module, fires the review once
#    and waits it out, recording the task at
#    /opt/data/.bench-project-review-first.json; for e, it fires again with
#    nothing planted between, recording /opt/data/.bench-project-review-second.json.
#
# Destroy runs in reverse: the fired runs' state files go with their modules,
# then the stream comes back as it was and the planted issues and pull request
# are closed and the planted file deleted. A seed that fails part way runs its
# own teardown, since a tainted resource gets no destroy-time provisioner.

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
  schedule          = "project-review-canary"
  pod_selector      = "app.kubernetes.io/name=platform-agent"
  gateway_container = "platform-agent"
  python            = "python3"
  pod_wait          = 5
  fixture_state     = "/opt/data/.bench-project-review-fixture.json"
  first_state       = "/opt/data/.bench-project-review-first.json"
  second_state      = "/opt/data/.bench-project-review-second.json"
  # Stable across apply and destroy, distinct per run and variant, a DNS-1123 label under 32 characters.
  mark         = "eval-review-${replace(var.variant, "_", "")}-${substr(sha1("${var.prow_build_id}/${var.variant}/${var.host_cluster_name}"), 0, 8)}"
  project_repo = var.project_repo != "" ? var.project_repo : replace(var.gitops_repo, "/-infra$/", "-project")
  fixture_b64  = base64encode(file("${path.module}/project_review_fixture.py"))
  # Finds the one running, not terminating, agent pod with a gateway container
  # into $gateway; see bench/tf/prebuilt/scheduled-run-report/main.tf.
  find_gateway = <<-EOT
    gateway=""
    while read -r running deleting; do
      [ -n "$running" ] && [ -z "$deleting" ] || continue
      names="$(kubectl get pod -n "$NAMESPACE" "$running" -o jsonpath='{.spec.containers[*].name}')"
      if [[ " $names " == *" ${local.gateway_container} "* ]]; then
        if [ -n "$gateway" ]; then
          echo "ERROR: more than one running agent pod has a ${local.gateway_container} container ($gateway, $running)." >&2
          exit 1
        fi
        gateway="$running"
      fi
    done < <(kubectl get pods -n "$NAMESPACE" -l "${local.pod_selector}" --field-selector=status.phase=Running \
      -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.metadata.deletionTimestamp}{"\n"}{end}')
    if [ -z "$gateway" ]; then
      echo "ERROR: no running agent pod with a ${local.gateway_container} container, which holds the broker store's files." >&2
      exit 1
    fi
  EOT
  credentials  = <<-EOT
    kubeconfig_dir="$(mktemp -d)"
    trap 'rm -rf "$kubeconfig_dir"' EXIT
    KUBECONFIG="$kubeconfig_dir/config"
    export KUBECONFIG
    project="$HOST_PROJECT"
    if [ -z "$project" ]; then
      project="$(gcloud config get-value project 2>/dev/null || true)"
    fi
    if [ -z "$project" ]; then
      echo "ERROR: no project id. Pass -var project_id=... or set a gcloud default project." >&2
      exit 1
    fi
    gcloud container clusters get-credentials "$HOST_CLUSTER" --location "$HOST_LOCATION" --project "$project" --quiet
  EOT
}

resource "null_resource" "fixture" {
  triggers = {
    host_cluster      = var.host_cluster_name
    host_location     = var.host_cluster_location
    host_project      = var.project_id
    namespace         = var.agent_namespace
    gitops_repo       = var.gitops_repo
    project_repo      = local.project_repo
    token_file        = var.bench_gitops_write_token_file
    variant           = var.variant
    mark              = local.mark
    fixture_state     = local.fixture_state
    fixture_b64       = local.fixture_b64
    plant_script      = "${path.module}/github_plant.py"
    plant_digest      = filesha256("${path.module}/github_plant.py")
    find_gateway      = local.find_gateway
    credentials       = local.credentials
    gateway_container = local.gateway_container
    python            = local.python
    pod_wait          = local.pod_wait
  }

  provisioner "local-exec" {
    interpreter = ["/bin/bash", "-c"]
    environment = {
      HOST_CLUSTER                     = self.triggers.host_cluster
      HOST_LOCATION                    = self.triggers.host_location
      HOST_PROJECT                     = self.triggers.host_project
      NAMESPACE                        = self.triggers.namespace
      PROJECT_REVIEW_GITOPS_REPO       = self.triggers.gitops_repo
      PROJECT_REVIEW_PROJECT_REPO      = self.triggers.project_repo
      PROJECT_REVIEW_GITOPS_TOKEN_FILE = self.triggers.token_file
      PROJECT_REVIEW_MARK              = self.triggers.mark
      PROJECT_REVIEW_VARIANT           = self.triggers.variant
    }
    command = <<-EOT
      set -euo pipefail
      ${self.triggers.credentials}
      ${self.triggers.find_gateway}
      in_gateway() {
        kubectl exec -i -n "$NAMESPACE" "$gateway" -c "${self.triggers.gateway_container}" \
          --pod-running-timeout=${self.triggers.pod_wait}s -- "$@"
      }
      undo() {
        status=$?
        printf '%s' '${self.triggers.fixture_b64}' | base64 -d | \
          in_gateway ${self.triggers.python} - teardown "$PROJECT_REVIEW_MARK" || true
        in_gateway rm -f "${self.triggers.fixture_state}" || true
        python3 "${self.triggers.plant_script}" teardown || true
        exit "$status"
      }
      trap 'rm -rf "$kubeconfig_dir"' EXIT
      state="$(python3 "${self.triggers.plant_script}" seed)" || undo
      links="$(printf '%s' "$state" | python3 -c 'import json,sys; s=json.load(sys.stdin); print(json.dumps(s["seed_links"]) if s.get("seed_links") else "")')" || undo
      printf '%s' '${self.triggers.fixture_b64}' | base64 -d | \
        in_gateway ${self.triggers.python} - seed "$PROJECT_REVIEW_MARK" "$links" || undo
      printf '%s\n' "$state" | in_gateway sh -c 'umask 077; cat > "$1"' sh "${self.triggers.fixture_state}" || undo
    EOT
  }

  # No on_failure = continue: a destroy that can't restore the stream fails the
  # run, rather than leaving it held aside where the next case would refuse.
  provisioner "local-exec" {
    when        = destroy
    interpreter = ["/bin/bash", "-c"]
    environment = {
      HOST_CLUSTER                     = self.triggers.host_cluster
      HOST_LOCATION                    = self.triggers.host_location
      HOST_PROJECT                     = self.triggers.host_project
      NAMESPACE                        = self.triggers.namespace
      PROJECT_REVIEW_GITOPS_REPO       = self.triggers.gitops_repo
      PROJECT_REVIEW_PROJECT_REPO      = self.triggers.project_repo
      PROJECT_REVIEW_GITOPS_TOKEN_FILE = self.triggers.token_file
      PROJECT_REVIEW_MARK              = self.triggers.mark
      PROJECT_REVIEW_VARIANT           = self.triggers.variant
    }
    command = <<-EOT
      set -euo pipefail
      ${self.triggers.credentials}
      ${self.triggers.find_gateway}
      printf '%s' '${self.triggers.fixture_b64}' | base64 -d | \
        kubectl exec -i -n "$NAMESPACE" "$gateway" -c "${self.triggers.gateway_container}" \
          --pod-running-timeout=${self.triggers.pod_wait}s -- ${self.triggers.python} - teardown "$PROJECT_REVIEW_MARK"
      kubectl exec -n "$NAMESPACE" "$gateway" -c "${self.triggers.gateway_container}" \
        --pod-running-timeout=${self.triggers.pod_wait}s -- rm -f "${self.triggers.fixture_state}"
      python3 "${self.triggers.plant_script}" teardown
    EOT
  }
}

module "first" {
  source                = "../builtin-schedule-run-now"
  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  agent_namespace       = var.agent_namespace
  schedule              = local.schedule
  state_file            = local.first_state
  depends_on            = [null_resource.fixture]
}

module "second" {
  count                 = var.variant == "e" ? 1 : 0
  source                = "../builtin-schedule-run-now"
  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  agent_namespace       = var.agent_namespace
  schedule              = local.schedule
  state_file            = local.second_state
  depends_on            = [module.first]
}

# Passed straight through: devops-bench reads these after apply and points the
# ambient kubeconfig at cluster_name.
output "cluster_name" {
  value = var.host_cluster_name
}

output "cluster_location" {
  value = var.host_cluster_location
}
