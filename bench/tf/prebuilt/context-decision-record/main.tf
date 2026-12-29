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

# The scenario driver for bench/tasks/named-profile-answers-from-a-decision-record.
#
# It plants, for the run only, the decision record that the case grades on,
# as a record of a context repository that the curator's record index holds:
# the record file knowledge/decision/DEC-2026-941.md on context_repository_ref
# of the context repository, the registration of that repository, with its
# ref, in the context_repos key of the install's GitOps state ConfigMap, and
# one scheduled run of the repository watcher, whose repo_memory sweep sends
# the curator the index request. The apply returns when the watcher's scan
# state holds the revision of the record commit. plant.py has the steps and
# the reasons; sweep.py is the part that runs in the agent container; this
# file only runs plant.py.
#
# The parts are there only while this stack is applied. The case is
# `writes_alone`, so no other unit runs while they are.
#
# Teardown on both paths. A failed plant removes what it wrote before it
# exits, because Terraform taints a resource whose create provisioner failed
# and then skips its destroy provisioner. The destroy provisioner removes the
# rest on the success path: the record file, then the record in the curator
# and its document in the bank (a watcher run that indexes the repository
# with no record), then the registration.
#
# Inputs. The context repository and the file that holds a write token for it
# come from the case or the environment (context_repository,
# context_repository_write_token_file); no lane mints that token today. The
# stack does not write the leased GitOps repository, so it does not declare
# the marker of a writing stack. The host cluster and the install's namespace
# arrive as TF_VAR_host_cluster_* and TF_VAR_agent_namespace, the project
# from the deployer. This file gives them to plant.py as the
# DECISION_RECORD_* settings.
#
# No on_failure = continue on the destroy: a teardown that cannot remove a
# part exits non-zero, so the destroy reports the failure. The next plant
# writes over a record file that a killed teardown left and keeps a
# registration that is the stack's own. No repository reset reaches the
# context repository.
#
# Isolation class: one file on one branch of the context repository, one
# entry in the install's state ConfigMap, one document in the shared decision
# bank. Eligible tier: none yet (the case is a FIXTURE_NOT_READY entry).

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
  # The settings plant.py reads, the same for the plant and the teardown.
  # Destroy-time provisioners may read only `self`, so the triggers carry them.
  settings = {
    DECISION_RECORD_CONTEXT_REPO          = var.context_repository
    DECISION_RECORD_TOKEN_FILE            = var.context_repository_write_token_file
    DECISION_RECORD_CONTEXT_REF           = var.context_repository_ref
    DECISION_RECORD_HOST_CLUSTER          = var.host_cluster_name
    DECISION_RECORD_HOST_CLUSTER_LOCATION = var.host_cluster_location
    DECISION_RECORD_PROJECT               = var.project_id
    DECISION_RECORD_AGENT_NAMESPACE       = var.agent_namespace
    DECISION_RECORD_AGENT_NAME            = var.agent_name
    DECISION_RECORD_BUILD_ID              = var.prow_build_id
  }
}

resource "null_resource" "fixture" {
  triggers = merge(local.settings, {
    script = "${path.module}/plant.py"
    digest = filesha256("${path.module}/plant.py")
    sweep  = filesha256("${path.module}/sweep.py")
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
      DECISION_RECORD_CONTEXT_REPO          = self.triggers.DECISION_RECORD_CONTEXT_REPO
      DECISION_RECORD_TOKEN_FILE            = self.triggers.DECISION_RECORD_TOKEN_FILE
      DECISION_RECORD_CONTEXT_REF           = self.triggers.DECISION_RECORD_CONTEXT_REF
      DECISION_RECORD_HOST_CLUSTER          = self.triggers.DECISION_RECORD_HOST_CLUSTER
      DECISION_RECORD_HOST_CLUSTER_LOCATION = self.triggers.DECISION_RECORD_HOST_CLUSTER_LOCATION
      DECISION_RECORD_PROJECT               = self.triggers.DECISION_RECORD_PROJECT
      DECISION_RECORD_AGENT_NAMESPACE       = self.triggers.DECISION_RECORD_AGENT_NAMESPACE
      DECISION_RECORD_AGENT_NAME            = self.triggers.DECISION_RECORD_AGENT_NAME
      DECISION_RECORD_BUILD_ID              = self.triggers.DECISION_RECORD_BUILD_ID
    }
    command = <<-EOT
      set -euo pipefail
      python3 "${self.triggers.script}" teardown
    EOT
  }
}

# devops-bench reads these two outputs after up() and fails the run without
# them. The case reads no cluster state.
output "cluster_name" {
  value = var.host_cluster_name
}

output "cluster_location" {
  value = var.host_cluster_location
}
