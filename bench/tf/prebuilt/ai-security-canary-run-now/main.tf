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

# The scenario driver for the ai-security-audit canary's eval case (#5620),
# which arrives with the canary's built-in row (`ai-security-audit-canary`);
# until then nothing uses this stack. It plants the ai-security case's
# defective AI workload on the host cluster, then fires one run of that
# canary and waits it out. A thin wrapper
# of two existing stacks, with no logic of its own, so another canary case can
# copy it with its own plant:
#   - prebuilt/ai-model-defects plants the workload (the seeded fleet carries
#     no AI workload, so without it the canary has nothing to find);
#   - prebuilt/builtin-schedule-run-now fires the schedule after the plant
#     exists, records the state file the case's checks read, and waits.
# The host cluster is on the fleet-audit delegate tool's list on a CI install
# (the scope publisher lists every cluster in the install's own project), so a
# delegated cluster child reads the plant. Teardown runs in reverse: the run-now
# stack's cleanup first, then the plant's namespace.

terraform {
  required_version = ">= 1.5.0"
  required_providers {
    null = {
      source  = "hashicorp/null"
      version = ">= 3.0.0"
    }
  }
}

module "plant" {
  source                = "../ai-model-defects"
  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  prow_build_id         = var.prow_build_id
  prow_pull_number      = var.prow_pull_number
  defect_namespace      = var.defect_namespace
}

module "run_now" {
  source                = "../builtin-schedule-run-now"
  depends_on            = [module.plant]
  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  agent_namespace       = var.agent_namespace
  schedule              = var.schedule
  # The run-now stack's own waits apply: passing copies of its defaults
  # would let the two drift apart.
}

# Passed straight through: devops-bench reads these after apply and points the
# ambient kubeconfig at cluster_name.
output "cluster_name" {
  value = module.run_now.cluster_name
}

output "cluster_location" {
  value = module.run_now.cluster_location
}
