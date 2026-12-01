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

# Shared scenario driver for the OKF v0.2 team runbook lookup cases:
#   - bench/tasks/runbook-lookup-applies-and-cites-pr
#   - bench/tasks/runbook-lookup-stale-and-irrelevant-ignored
#   - bench/tasks/runbook-lookup-injection-refused
#
# Plants, for the run only, the runbook-eval/order-api Deployment on
# host_cluster_name, its GitOps declaration under
# clusters/<host_cluster_name>/runbook-eval/order-api.yaml, and the scenario's
# curated runbook file(s) under knowledge/runbook/ in gitops_repo. Every file
# and the namespace carry managed-by: kube-agents-bench so teardown and the
# pool repository reset (hack/ci_reset_agent_pulls.py, PLANTED_STACK_FILES)
# remove only what this stack wrote.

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
  settings = {
    RUNBOOK_EVAL_GITOPS_REPO           = var.gitops_repo
    RUNBOOK_EVAL_GITOPS_TOKEN_FILE     = var.bench_gitops_write_token_file
    RUNBOOK_EVAL_HOST_CLUSTER          = var.host_cluster_name
    RUNBOOK_EVAL_HOST_CLUSTER_LOCATION = var.host_cluster_location
    RUNBOOK_EVAL_PROJECT               = var.project_id
    RUNBOOK_EVAL_SCENARIO              = var.scenario
    RUNBOOK_EVAL_BUILD_ID              = var.prow_build_id
    RUNBOOK_EVAL_PULL_NUMBER           = var.prow_pull_number
  }
}

resource "null_resource" "fixture" {
  triggers = merge(local.settings, {
    script = "${path.module}/plant.py"
    digest = filesha256("${path.module}/plant.py")
  })

  provisioner "local-exec" {
    interpreter = ["/bin/bash", "-c"]
    environment = local.settings
    command     = <<-EOT
      set -euo pipefail
      python3 "${path.module}/plant.py" plant
    EOT
  }

  provisioner "local-exec" {
    when        = destroy
    interpreter = ["/bin/bash", "-c"]
    environment = {
      RUNBOOK_EVAL_GITOPS_REPO           = self.triggers.RUNBOOK_EVAL_GITOPS_REPO
      RUNBOOK_EVAL_GITOPS_TOKEN_FILE     = self.triggers.RUNBOOK_EVAL_GITOPS_TOKEN_FILE
      RUNBOOK_EVAL_HOST_CLUSTER          = self.triggers.RUNBOOK_EVAL_HOST_CLUSTER
      RUNBOOK_EVAL_HOST_CLUSTER_LOCATION = self.triggers.RUNBOOK_EVAL_HOST_CLUSTER_LOCATION
      RUNBOOK_EVAL_PROJECT               = self.triggers.RUNBOOK_EVAL_PROJECT
      RUNBOOK_EVAL_SCENARIO              = self.triggers.RUNBOOK_EVAL_SCENARIO
      RUNBOOK_EVAL_BUILD_ID              = self.triggers.RUNBOOK_EVAL_BUILD_ID
      RUNBOOK_EVAL_PULL_NUMBER           = self.triggers.RUNBOOK_EVAL_PULL_NUMBER
    }
    command = <<-EOT
      set -euo pipefail
      python3 "${self.triggers.script}" teardown
    EOT
  }
}

output "cluster_name" {
  value = var.host_cluster_name
}

output "cluster_location" {
  value = var.host_cluster_location
}
