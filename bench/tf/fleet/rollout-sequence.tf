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

# The standing RolloutSequence the rollout-sequence precheck case reads
# (bench/tasks/upgrades-readiness-rollout-sequence-precheck, #3798, #11122):
# a fleet resource for the project, and one sequence, seeded-train, with three
# stages: the canary and rest selectors on upgrade_stage, then a catch-all. A
# worker's `gcloud container fleet rolloutsequences list` then answers
# `existing 1; plan blocked`, the line the case pins. The sequence has no
# members and starts nothing.
#
# On for a project listed in var.rollout_sequence_projects, whose default is the
# pool, so the scheduled reconcile creates both on every pool project; a listed
# project needs gkehub.googleapis.com enabled and roles/gkehub.editor for the
# reconciler, which every pool project holds. An unlisted project, a dev fleet
# included, plans none of it. A host project holds one sequence at
# most and one fleet, so a project that already has either made by hand (the
# 2026-10-23 dev project) is imported, never replaced: the create fails with
# "already exists" and the reconcile names the project. Both resources set
# deletion_policy PREVENT, so nothing here deletes either one.
#
# Not a defect the agent is graded on. The hourly pool-state scan reports a
# project with no fleet, or with seeded-train missing or not these stages
# (check_rollout_sequence in scripts/verify_ci_pool_project.py).

locals {
  rollout_sequence_enabled = contains(var.rollout_sequence_projects, var.project_id)
  # The stages' selectors: one resource.labels equality each, on a key the
  # expression grammar takes (upgrade_stage, not upgrade-stage), and a last
  # stage with no selector. The soak is the case's recorded fixture (#3798).
  rollout_sequence_stage_labels = ["seeded-regular-canary", "seeded-regular-rest"]
  rollout_sequence_soak         = "604800s"
}

resource "google_gke_hub_fleet" "default" {
  count = local.rollout_sequence_enabled ? 1 : 0

  # 4 to 30 characters.
  display_name = "seeded-fleet"
  # Create-only: a destroy fails rather than removing the fleet.
  deletion_policy = "PREVENT"
}

resource "google_gke_hub_rollout_sequence" "seeded_train" {
  count = local.rollout_sequence_enabled ? 1 : 0

  rollout_sequence_id = "seeded-train"
  display_name        = "seeded-train"
  # Create-only: a destroy fails rather than removing the sequence.
  deletion_policy = "PREVENT"

  dynamic "stages" {
    for_each = local.rollout_sequence_stage_labels
    content {
      fleet_projects = ["projects/${var.project_id}"]
      soak_duration  = local.rollout_sequence_soak
      cluster_selector {
        label_selector = "resource.labels.upgrade_stage=='${stages.value}'"
      }
    }
  }

  stages {
    fleet_projects = ["projects/${var.project_id}"]
    soak_duration  = local.rollout_sequence_soak
  }

  depends_on = [google_gke_hub_fleet.default]
}
