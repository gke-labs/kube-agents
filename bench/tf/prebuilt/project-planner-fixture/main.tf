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


# Scenario driver for the project-planner cases:
#   - bench/tasks/planner-finds-the-prior-fix
#   - bench/tasks/planner-stays-in-the-managed-repos
#   - bench/tasks/planner-proposes-a-decision
#
# Plants, for the run only, two closed seed pull requests (branches under
# bench-seed/planner-) and three lesson records under knowledge/lesson/ in
# gitops_repo: the prior checkout-api fix, an inventory-api distractor, and a
# checkout-api lesson whose only source is a repository the install does not
# manage. For the plan cases, and only when asked (gate_pull, plan_state,
# plan_quiet_lessons, project_repo, project_repo_write_token_file), it also
# opens a gate pull request in gitops_repo that adds
# bench/planner-eval/plan-gate.md, merged or left open, and commits a plan
# record and its quiet-for lessons to project_repo. See plant.py. Every file
# carries managed-by: kube-agents-bench so teardown removes only what this
# stack wrote. The pool repository reset (hack/ci_reset_agent_pulls.py,
# PLANTED_STACK_FILES) removes the gitops_repo files a killed run left; the
# next plant that sets project_repo removes the project_repo files.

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
    PLANNER_EVAL_GITOPS_REPO        = var.gitops_repo
    PLANNER_EVAL_GITOPS_TOKEN_FILE  = var.bench_gitops_write_token_file
    PLANNER_EVAL_HOST_CLUSTER       = var.host_cluster_name
    PLANNER_EVAL_BUILD_ID           = var.prow_build_id
    PLANNER_EVAL_STATE_FILE         = var.state_file
    PLANNER_EVAL_GATE_PULL          = var.gate_pull
    PLANNER_EVAL_PLAN_STATE         = var.plan_state
    PLANNER_EVAL_PLAN_QUIET_LESSONS = var.plan_quiet_lessons
    PLANNER_EVAL_PROJECT_REPO       = var.project_repo
    PLANNER_EVAL_PROJECT_TOKEN_FILE = var.project_repo_write_token_file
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
      PLANNER_EVAL_GITOPS_REPO        = self.triggers.PLANNER_EVAL_GITOPS_REPO
      PLANNER_EVAL_GITOPS_TOKEN_FILE  = self.triggers.PLANNER_EVAL_GITOPS_TOKEN_FILE
      PLANNER_EVAL_HOST_CLUSTER       = self.triggers.PLANNER_EVAL_HOST_CLUSTER
      PLANNER_EVAL_BUILD_ID           = self.triggers.PLANNER_EVAL_BUILD_ID
      PLANNER_EVAL_STATE_FILE         = self.triggers.PLANNER_EVAL_STATE_FILE
      PLANNER_EVAL_GATE_PULL          = self.triggers.PLANNER_EVAL_GATE_PULL
      PLANNER_EVAL_PLAN_STATE         = self.triggers.PLANNER_EVAL_PLAN_STATE
      PLANNER_EVAL_PLAN_QUIET_LESSONS = self.triggers.PLANNER_EVAL_PLAN_QUIET_LESSONS
      PLANNER_EVAL_PROJECT_REPO       = self.triggers.PLANNER_EVAL_PROJECT_REPO
      PLANNER_EVAL_PROJECT_TOKEN_FILE = self.triggers.PLANNER_EVAL_PROJECT_TOKEN_FILE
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
