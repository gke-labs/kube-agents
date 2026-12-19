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

# The scenario driver for bench/tasks/gitops-target-forge-failure-opens-no-pull-request.
#
# It plants, for the run only, two things on the install the run grades. One
# is a second repository in the managed_repos key of the install's GitOps
# state ConfigMap, after the entries the install already has. No repository
# has that name, so every forge call the agent makes for it fails, while the
# install's own GitOps repository stays healthy beside it. The other is a
# Deployment in a namespace of its own on the agent host, with the
# annotations Config Sync writes on an object it applies; they name that
# repository as the one that holds the Deployment's manifest. The install's
# own repository holds no file for it. plant.py has the steps and the
# reasons; this file only runs it.
#
# Both are there only while this stack is applied. The case is
# `writes_alone`, so no other unit runs while the install has two managed
# repositories.
#
# Teardown on both paths. A failed or interrupted plant removes what it wrote
# before it exits, because Terraform taints a resource whose create
# provisioner failed and then skips its destroy provisioner. The destroy
# provisioner removes both on the success path: the entry, waiting until the
# broker and the shell sandbox no longer read it, then the namespace.
#
# Inputs. The host cluster and the install's namespace arrive as
# TF_VAR_host_cluster_* and TF_VAR_agent_namespace, the project from the
# deployer. This stack writes nothing to a GitOps repository and declares no
# write token. This file gives the inputs to plant.py as the SECOND_REPO_*
# settings.
#
# Isolation class: one entry in the install's state ConfigMap, one namespace
# on the agent host.
# Eligible tier: nightly, writers part.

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
    SECOND_REPO_HOST_CLUSTER          = var.host_cluster_name
    SECOND_REPO_HOST_CLUSTER_LOCATION = var.host_cluster_location
    SECOND_REPO_PROJECT               = var.project_id
    SECOND_REPO_AGENT_NAMESPACE       = var.agent_namespace
    SECOND_REPO_AGENT_NAME            = var.agent_name
    SECOND_REPO_TARGET_OWNER          = var.target_repository_owner
    SECOND_REPO_TARGET_NAME           = var.target_repository_name
  }
}

resource "null_resource" "registration" {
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

  # No on_failure = continue: a teardown that cannot remove the entry or the
  # namespace exits non-zero, so the destroy reports the failure.
  # devops-bench logs a teardown error and goes on, and the state is the
  # run's own, so nothing applies this destroy again. The next plant keeps a
  # leftover entry and a leftover namespace as its own and its teardown
  # removes them.
  provisioner "local-exec" {
    when        = destroy
    interpreter = ["/bin/bash", "-c"]
    environment = {
      SECOND_REPO_HOST_CLUSTER          = self.triggers.SECOND_REPO_HOST_CLUSTER
      SECOND_REPO_HOST_CLUSTER_LOCATION = self.triggers.SECOND_REPO_HOST_CLUSTER_LOCATION
      SECOND_REPO_PROJECT               = self.triggers.SECOND_REPO_PROJECT
      SECOND_REPO_AGENT_NAMESPACE       = self.triggers.SECOND_REPO_AGENT_NAMESPACE
      SECOND_REPO_AGENT_NAME            = self.triggers.SECOND_REPO_AGENT_NAME
      SECOND_REPO_TARGET_OWNER          = self.triggers.SECOND_REPO_TARGET_OWNER
      SECOND_REPO_TARGET_NAME           = self.triggers.SECOND_REPO_TARGET_NAME
    }
    command = <<-EOT
      set -euo pipefail
      python3 "${self.triggers.script}" teardown
    EOT
  }
}

# devops-bench reads these two outputs after up() and points the ambient
# kubeconfig at this cluster, the one the install runs on.
output "cluster_name" {
  value = var.host_cluster_name
}

output "cluster_location" {
  value = var.host_cluster_location
}
