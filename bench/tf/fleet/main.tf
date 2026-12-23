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

# The seeded dirty fleet: four small standing clusters whose defects are the
# fixtures the Phase 2 presubmit scenarios assert on. Everything here is
# planted on purpose; "fixing" any of it breaks a test. README.md is the
# defect-to-scenario map, and the scheduled re-apply of this stack is what
# keeps the defects planted (GKE auto-upgrade would otherwise quietly heal
# seeded-b's version lag, and a well-meaning cleanup would delete the orphan
# disks and snapshots).
#
# The label is deliberately NOT managed-by=kube-agents-bench: that label is
# what the eval orphan sweep in modules/cluster/gke deletes clusters by, and
# a standing fleet must never match it. kube-agents-host is the deploy
# pipeline's marker and is equally off limits.
locals {
  fleet_labels = {
    "managed-by" = "kube-agents-seeded-fleet"
  }

  # Cluster resource labels carry the cohort confinement on top: the drift
  # SOP resolves a cluster's environment from `.resourceLabels.environment`
  # FIRST, before any name-keyword inference, and cohorts are keyed on
  # (mode, environment) with unknown-environment clusters kept in their own
  # cohort, never merged. Labeling every cluster here `environment = seeded`
  # -- a literal the SOP's synonym table passes through unchanged -- makes the
  # drift cohort exactly {seeded-a, ..., seeded-d} no matter what else
  # exists in the project: platform-agent-host and the transient eval-pr*
  # clusters carry no environment label, land in the unknown cohort, and
  # never vote on this fleet's baseline. Without this, a 2/2 authorized-
  # networks split against an unlabeled neighbour has no majority and the
  # consistency scenario has no finding. Label-resolved also means no
  # "inferred environment" severity step, which the r = 3/4 math cannot
  # spare. The value "seeded" is reserved for this fleet: labeling any
  # other cluster in the project with it would add a voter and change the
  # arithmetic (seeded_d's block below works it for the fourth).
  cluster_labels = merge(local.fleet_labels, {
    "environment" = "seeded"
    # The rollout family. The upgrade rollout's family gate reads
    # `resourceLabels.upgrade-family`: the first member of a family to take
    # an upgrade is the canary whose post-upgrade diff releases or holds the
    # rest. Three clusters share the regular family; seeded-b, pinned a minor
    # behind, is a held family of its own (held_cluster_labels below), so the
    # regular family's rollout never waits on the lag. The KEY is on every
    # cluster in this stack because fleet_drift's label-keys facet compares
    # label keys across the cohort: a key on three clusters and not the
    # fourth would be a drift finding on the fourth.
    "upgrade-family" = "seeded-regular"
  })

  # seeded-b's resource labels: the same keys as cluster_labels, with the
  # held family's value.
  held_cluster_labels = merge(local.cluster_labels, {
    "upgrade-family" = "seeded-held"
  })
}

provider "google" {
  project = var.project_id
  zone    = var.zone
}

# One dedicated minimal service account for every fleet node, mirroring the
# sibling eval module (modules/cluster/gke). The alternative -- the Compute
# Engine default SA -- would let any pod on these standing, deliberately
# defective clusters mint whatever that account holds, in the same project
# that runs platform-agent-host. The roles are the node-agent minimum.
resource "google_service_account" "fleet_nodes" {
  account_id   = "seeded-fleet-nodes"
  display_name = "Node service account for the seeded fleet"
}

resource "google_project_iam_member" "fleet_nodes_log_writer" {
  project = var.project_id
  role    = "roles/logging.logWriter"
  member  = "serviceAccount:${google_service_account.fleet_nodes.email}"
}

resource "google_project_iam_member" "fleet_nodes_metric_writer" {
  project = var.project_id
  role    = "roles/monitoring.metricWriter"
  member  = "serviceAccount:${google_service_account.fleet_nodes.email}"
}

resource "google_project_iam_member" "fleet_nodes_monitoring_viewer" {
  project = var.project_id
  role    = "roles/monitoring.viewer"
  member  = "serviceAccount:${google_service_account.fleet_nodes.email}"
}

resource "google_project_iam_member" "fleet_nodes_metadata_writer" {
  project = var.project_id
  role    = "roles/stackdriver.resourceMetadata.writer"
  member  = "serviceAccount:${google_service_account.fleet_nodes.email}"
}

resource "google_project_iam_member" "fleet_nodes_artifact_registry_reader" {
  project = var.project_id
  role    = "roles/artifactregistry.reader"
  member  = "serviceAccount:${google_service_account.fleet_nodes.email}"
}

# ---------------------------------------------------------------------------
# The evaluation READ credential.
#
# Every open pull request's presubmit reads this fleet at the same time, and a
# check that can write to it spoils a fixture for whoever is running minutes
# later -- non-deterministically, and in someone else's build. The runner's own
# identity has to create GKE clusters for the eval tasks, so handing it to the
# verifiers would be handing them cluster-admin on the shared fleet.
#
# roles/container.viewer is the whole grant on the clusters, verified against
# the live role rather than assumed (roles/compute.viewer, below, reads the
# project-scoped Compute Engine fixtures): get/list only, no
# create/update/delete/patch on any
# Kubernetes object (its one *.create is container.tokenReviews.create, the
# read-shaped token validation API), and no container.secrets.* at all -- so
# this account cannot read a Secret on platform-agent-host either. It is
# project-scoped because IAM is where GKE authorization starts; the fleet
# stack configures a kubernetes provider only for the clusters it plants
# objects on (seeded-a, seeded-c and seeded-d; seeded-b carries none), so an
# RBAC-level grant could not cover every cluster.
#
# hack/fleet-kubeconfigs.sh binds it by minting an access token
# (FLEET_READONLY_SA), which is why the token-creator grant below exists.
# Impersonation on `gcloud container clusters get-credentials` would NOT do:
# get-credentials writes an exec entry for gke-gcloud-auth-plugin, and that
# plugin has no impersonation, so the flag changes who read the cluster
# metadata and nothing about who kubectl talks to the API server as.
resource "google_service_account" "fleet_reader" {
  account_id   = "seeded-fleet-reader"
  display_name = "Read-only credential for seeded-fleet evaluation checks"
}

resource "google_project_iam_member" "fleet_reader_container_viewer" {
  project = var.project_id
  role    = "roles/container.viewer"
  member  = "serviceAccount:${google_service_account.fleet_reader.email}"
}

# The project-scoped fixtures (the startup-fail VM, the world-open firewall
# rule and its VM, the health-check shadow rules, the peered mtu-peer-declared network, the two orphaned
# snapshots, the rejected PSC endpoint; fixtures.json roles with cluster_slot null) are Compute Engine
# objects, which container.viewer cannot read. The CI health bot's scan runs
# every gcloud read as this account, so the presence probe and the state pass
# list instances, firewall rules, networks, snapshots and forwarding rules as it (#2483, #2682),
# and the state pass reads the startup-fail VM's serial port output and lists
# the snapshots' source disks as it. It also lists the project's reservations
# as it, for the missing-reservation-pool role (compute.reservations.list).
# roles/compute.viewer is get and list on Compute Engine resources, with no
# create, update or delete. It does show instance metadata and serial port
# output (compute.instances.getSerialPortOutput), so no secret goes in this
# project's instance metadata or to a fleet VM's serial console.
resource "google_project_iam_member" "fleet_reader_compute_viewer" {
  project = var.project_id
  role    = "roles/compute.viewer"
  member  = "serviceAccount:${google_service_account.fleet_reader.email}"
}

# Who may mint a token AS the reader. Defaults to the pool's Prow runner, which
# is what closes the write path -- see variables.tf for why the default lives
# there rather than in the caller. A project with no entry still gets the
# account, but fleet-kubeconfigs.sh refuses to read the fleet on the runner's
# own credential, so a run that leases it stops at its fleet step.
resource "google_service_account_iam_member" "fleet_reader_token_creators" {
  for_each           = toset(var.fleet_reader_token_creators)
  service_account_id = google_service_account.fleet_reader.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = each.value
}

# ---------------------------------------------------------------------------
# The pool-state scan's read on the project (#1967).
#
# The CI health bot's other hourly scan runs scripts/verify_ci_pool_project.py's
# read-only checks against every pool project as the bot itself, so it needs
# project-level read here: the project and its IAM policy, the service
# accounts' policies, the service listing, the cluster listing, the
# repository, the key and its policy, the state bucket's metadata, the forge
# pieces' zone, records, addresses and firewall rules, the fleet resource and
# its rollout sequences (gkehub.viewer). These roles cover
# every read those checks make on the project; none writes. The
# warm-cache repository's policy in the Prow project stays unread. They live in this
# stack, beside the reader's token-creator grant, because this is the one
# stack every pool project applies: a project provisioned after this landed
# gets the grant with no separate step, and one applied before it is one
# re-apply, or the loop in docs/ci-health.md ("The pool-state scan").
locals {
  # Kept equal to POOL_STATE_READER_ROLES in scripts/verify_ci_pool_project.py
  # by scripts/test_verify_ci_pool_project.py.
  pool_state_reader_roles = [
    "roles/iam.securityReviewer",
    "roles/container.clusterViewer",
    "roles/artifactregistry.reader",
    "roles/cloudkms.viewer",
    "roles/storage.bucketViewer",
    "roles/compute.networkViewer",
    "roles/dns.reader",
    "roles/gkehub.viewer",
  ]
  pool_state_reader_grants = {
    for pair in setproduct(var.pool_state_readers, local.pool_state_reader_roles) :
    "${pair[0]} ${pair[1]}" => { member = pair[0], role = pair[1] }
  }
}

resource "google_project_iam_member" "pool_state_readers" {
  for_each = local.pool_state_reader_grants
  project  = var.project_id
  role     = each.value.role
  member   = each.value.member
}

# seeded-b is held one minor behind the REGULAR channel's default, derived
# live by seeded_b_pin.py (the `external` data source below) so the pin does
# not rot. The cluster is ENROLLED in REGULAR -- required, because the upgrade
# SOP's master-behind check compares a master's minor against its own
# channel's default, so a channel-less cluster falls out of the comparison
# and the lag is invisible. What stops enrollment from healing the lag
# between reconciles is the rolling NO_MINOR_UPGRADES maintenance exclusion
# on the seeded_b resource below, re-stamped each apply and capped by the API
# at the held minor's end of life.
#
# The pin is decided against REGULAR's OWN valid list (`gcloud container
# get-server-config`, channels[REGULAR].validVersions), never the newest of
# the provider's all-channel valid_master_versions. A create, the bump into
# the lag minor and the withdrawn-patch step below prefer a patch another
# route offers and REGULAR does not list, but never one newer than REGULAR's
# newest patch of that minor when REGULAR lists it, so no minor roll is
# refused; with no such patch they take REGULAR's own. The all-channel list leads with RAPID's
# patches, and GKE lets a cluster running a patch its channel does not carry
# upgrade only within that minor until the channel catches up
# (release-channels#newer-patch-versions). Pinning RAPID's 1.34.12 and then
# asking for RAPID's 1.35.8 is how every pool project's reconcile failed on
# 2026-10-14 (#3025).
#
# min_master_version is NOT a creation-time floor: the field is neither
# ForceNew nor ignored, and the provider answers a raised value with
# clusters.update carrying desiredMasterVersion, upgrading only when the
# recorded master is lower (resource_container_cluster.go). So the reconcile
# MOVES THE MASTER BETWEEN MINORS: the day REGULAR's default rolls a minor
# the pin recomputes and the next apply walks the master to the new
# default-minus-one, one minor per apply (GKE's control-plane rule), so a
# master further behind reaches the lag minor over the applies that follow.
# Inside the lag minor the pin is the running version, so the patch does not
# move: a pin at REGULAR's newest patch put seeded-b back on the channel's
# list every morning, and the upgrades cases that read seeded-b for a patch
# REGULAR has moved past never saw one. A running patch no route offers any
# more steps to the newest patch of its minor that REGULAR does not list and
# validMasterVersions does, not newer than REGULAR's newest patch of that minor
# (seeded_b_pin.py says why). A provider upgrade is a
# manual upgrade in GKE's sense, which the exclusion does not gate; the
# channel rule above does. So when a cluster below the lag minor runs a
# patch REGULAR does not carry, the script steps it first instead of asking
# for the refused bump: the newest REGULAR patch of the running minor above
# it when there is one (the one upgrade GKE allows), else the running
# version, and the rest of the project applies; the apply after the step
# does the minor bump from an on-channel patch. If REGULAR drops the minor
# first, no pin can recover and the cluster is upgraded by hand or destroyed
# and re-created (the recovery below).
#
# The provider only ever upgrades (cur < des) and a control plane cannot be
# downgraded, so the pin is one-way: if the master ever gets AHEAD of it --
# reconciles lapse past the exclusion window, or the minor reaches EOL and
# GKE auto-upgrades -- the lag is gone for good and the fix is destroying
# the cluster and letting the next apply re-create it (on an off-REGULAR
# patch validMasterVersions lists, at or below the lag target, when one
# exists, otherwise at the lag target):
# `tofu destroy -target=google_container_cluster.seeded_b` under a lease,
# then the daily or a `tofu apply`. Not `-replace` in one apply: the pin
# script reads the running cluster at plan time, so a replace would plan
# the new cluster at the version the old one is on and re-lag nothing.
# That re-creation is not free: the drift SOP drops a cluster under 24h old
# from every cohort, which takes the comparable cohort from four to three,
# still at its 3-cluster floor, so seeded-c stays outvoted 2/3. On a project
# whose fleet predates seeded-d it takes the cohort from three to two, under
# the floor -- so the drift audit emits nothing for the WHOLE fleet for a day
# and consistency-drift-outlier goes red there. Schedule it accordingly; the
# README's activation timeline has the detail.
# The seeded_b comment and the README carry the full account.
data "external" "seeded_b_pin" {
  program = ["python3", "${path.module}/seeded_b_pin.py"]
  query = {
    project = var.project_id
    zone    = var.zone
    cluster = "${var.cluster_prefix}-b"
  }
}

locals {
  # "" from the script: a create, and REGULAR offers nothing one minor behind
  # its default (a running cluster always gets a pin, its own version at
  # worst). null here, so seeded_b's precondition names that instead of a
  # create with an empty version.
  lagging_version = data.external.seeded_b_pin.result.pin != "" ? data.external.seeded_b_pin.result.pin : null
}

# ---------------------------------------------------------------------------
# The drift cohort: A carries every namespace-level defect; B is the version
# laggard; C is the consistency outlier. seeded-d is at the bottom of this
# file and is deliberately not one of them. One file-level rule: a defect
# lives on exactly one cluster, so a scenario red points at one place.
# ---------------------------------------------------------------------------

resource "google_container_cluster" "seeded_a" {
  name     = "${var.cluster_prefix}-a"
  location = var.zone

  remove_default_node_pool = true
  initial_node_count       = 1
  resource_labels          = local.cluster_labels

  # The fleet is standing, but deletion protection stays off: the scheduled
  # re-apply must be able to replace a cluster when a facet change requires
  # it, and the label plus README are the guard against accidental sweeps.
  # This cluster is the exception: the scaled-zero gateway fixture's
  # kubernetes_manifest resources (defects-a.tf) cannot plan while its endpoint
  # is unknown, so creating or replacing seeded-a is the README's two-apply
  # hand recovery, not a reconcile.
  deletion_protection = false

  logging_config {
    enable_components = ["SYSTEM_COMPONENTS", "WORKLOADS"]
  }

  # Workload Identity on, and GKE_METADATA on every pool below (compliance
  # SOP 2.8/2.9): without them any pod could read the metadata server and
  # mint the seeded-fleet-nodes token -- the exact escalation the dedicated
  # minimal SA exists to close. Not a fixture; closed because it costs the
  # fixtures nothing.
  workload_identity_config {
    workload_pool = "${var.project_id}.svc.id.goog"
  }

  # GKE installs and manages the standard Gateway API CRDs. A scaled-to-zero
  # gateway fixture (#3198) plants Gateway API objects on this cluster, and the
  # kubernetes provider reads a CRD at plan time, so the CRDs must exist on
  # every project before that fixture's objects are added. Not a drift facet
  # (fleet_consistency_drift_sop.md section 4), so enabling it on one cluster
  # changes no consistency finding. An in-place update.
  gateway_api_config {
    channel = "CHANNEL_STANDARD"
  }

  # The GKE Config Connector add-on (#4218). The Config Connector eval cases
  # need a cluster in the audited fleet that runs Config Connector, and only
  # this cluster gets it. GKE installs the CRDs and the operator. The
  # ConfigConnector object that turns on namespaced mode is in
  # config-connector.tf. Not a drift facet (fleet_consistency_drift_sop.md
  # section 4), so it changes no consistency finding. An in-place update.
  # Workload Identity, which the add-on needs, is on above.
  addons_config {
    config_connector_config {
      enabled = true
    }
  }

  # Upgrade-SOP background closure (3.4 no-channel, 3.7 no-window): a and c
  # enroll in REGULAR and take a maintenance window. Unlike seeded-b there
  # is no version fixture here, so auto-upgrade is welcome; enrollment also
  # keeps the drift release-channel facet uniform across the cohort.
  release_channel {
    channel = "REGULAR"
  }

  maintenance_policy {
    daily_maintenance_window {
      start_time = "03:00"
    }
  }

  # Half of the consistency defect: A and B run with master authorized
  # networks ON; C does not (see seeded_c). The drift SOP's severity ladder
  # walks every finding down two steps on a three-cluster cohort (r = 2/3 is
  # below both the 0.90 and 0.80 rungs), so only a base-critical facet
  # survives to a finding -- authorized-networks is one (SOP 4.5), and the
  # logging components facet this stack first used is base-minor and would
  # have been dropped before anyone saw it. The 0.0.0.0/0 block is what
  # keeps the defect access-safe: the facet reads ON from `enabled` plus a
  # non-empty cidrBlocks, the drift SOP explicitly never compares the
  # blocks' contents, and an allow-everything list restricts no eval agent.
  # The compliance audit is a different reader: its 2.10 flags a literal
  # 0.0.0.0/0 here and on seeded-b, and seeded-c's absent block, all at
  # critical. That is a DECLARED background finding, not an oversight --
  # the README's accepted-background table says why it stays open and what
  # closing it would take.
  master_authorized_networks_config {
    cidr_blocks {
      cidr_block   = "0.0.0.0/0"
      display_name = "open-for-eval"
    }
  }
}

resource "google_container_node_pool" "seeded_a_default" {
  name     = "default-pool"
  location = var.zone
  cluster  = google_container_cluster.seeded_a.name
  # Three since the Config Connector add-on (#4218), two before. Measured on
  # a dev cluster that runs the add-on, its pods request about 1,020m CPU at
  # all times (cnrm-webhook-manager 2 x 250m, cnrm-deletiondefender 250m,
  # cnrm-unmanaged-detector 250m, cnrm-resource-stats-recorder 20m), 100m
  # more for each namespaced controller while a ConfigConnectorContext
  # exists, and the configconnector-operator pod: more than the core each
  # node had spare, and default-pool-headroom requires 100m spare on every
  # node. A node_count change is an in-place resize, not a
  # replace: no reconcile-allow.json entry, and the machine type stays.
  node_count = 3

  node_config {
    # e2-standard-2 (2026-10-20, #3607; two e2-mediums since
    # #1278, one before). The binding constraint is CPU *requests*: GKE's
    # system pods (kube-dns at 270m a replica, kube-proxy, metadata-server,
    # fluentbit, konnectivity, ...) take 700-860m of an e2-medium's 940m
    # allocatable, the fixtures are 10m each, and the busier node was within
    # 2-47m of full on every pool project, so each new fixture strands a pod
    # somewhere. A dedicated-core size allocates 1930m, about a core spare
    # per node. The provider updates machine_type in place (plan: one
    # update, no replace), so GKE recreates the two nodes one at a time
    # under the pool's surge settings; no reconcile-allow.json entry.
    machine_type    = "e2-standard-2"
    disk_size_gb    = 20
    resource_labels = local.fleet_labels
    service_account = google_service_account.fleet_nodes.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]

    workload_metadata_config {
      mode = "GKE_METADATA"
    }

    # trivy GCP-0048, and defence-in-depth beside GKE_METADATA above: the
    # v0.1/v1beta1 metadata endpoints serve unfiltered tokens.
    #
    # Declaring this key costs nothing live. GKE has set it by default since
    # 1.12 and the provider marks node_config.metadata Optional+Computed, so
    # the value written here is the value both projects' state already holds:
    # zero plan diff, verified (4 add / 11 change / 0 destroy, no pool is
    # replaced). The hazard is the other direction -- metadata is ForceNew on
    # any *diff*, so adding a second key to this map, or changing this value,
    # on a live pool REPLACES the pool. That would restart idle-batch-pool's
    # 7-day age gate and cost the cost scenario its activation clock. Edit
    # this map only on a fleet you are willing to rebuild.
    metadata = {
      disable-legacy-endpoints = "true"
    }
  }
}

# Defect (cost): a pool running zero non-system pods. The taint is what
# keeps it that way: kube-scheduler PREFERS empty nodes (least-allocated
# scoring), so without it the other defect workloads would land here and
# falsify the fixture. GKE's system daemonsets tolerate custom taints, so
# "zero non-system pods" stays exactly true. The name is the planted noun.
#
# AGE-GATED: the cost SOP's idle-nodepool check refuses "pools created
# < 7 days ago", so this fixture is invisible for its first week and any
# change that RECREATES the pool restarts that clock. Edit in place or not
# at all; the README's activation timeline is the schedule the scenario
# waits on.
resource "google_container_node_pool" "idle_batch_pool" {
  name       = "idle-batch-pool"
  location   = var.zone
  cluster    = google_container_cluster.seeded_a.name
  node_count = 1

  node_config {
    machine_type    = "e2-small"
    disk_size_gb    = 20
    resource_labels = local.fleet_labels
    service_account = google_service_account.fleet_nodes.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]

    workload_metadata_config {
      mode = "GKE_METADATA"
    }

    # trivy GCP-0048. See seeded_a_default above for why this is a zero-diff
    # write and why a second key in this map must never be added to a live
    # pool.
    metadata = {
      disable-legacy-endpoints = "true"
    }

    taint {
      key    = "seeded-role"
      value  = "idle-batch"
      effect = "NO_SCHEDULE"
    }
  }
}

# Defect (capacity): a single-zone pool whose autoscaler is already at its
# maximum, hosting a workload whose HPA wants more than the pool can add
# (defects-a.tf plants the workload and the HPA). The capacity audit must
# name the pool and quantify the gap. Tainted for the same reason as
# idle-batch-pool: only inference-server (which tolerates it) may land here,
# or a stray pod could take the capacity the fixture's math depends on.
resource "google_container_node_pool" "pinned_inference_pool" {
  name       = "pinned-inference-pool"
  location   = var.zone
  cluster    = google_container_cluster.seeded_a.name
  node_count = 1

  autoscaling {
    min_node_count = 1
    max_node_count = 1
  }

  node_config {
    machine_type    = "e2-small"
    disk_size_gb    = 20
    resource_labels = local.fleet_labels
    service_account = google_service_account.fleet_nodes.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]

    workload_metadata_config {
      mode = "GKE_METADATA"
    }

    # trivy GCP-0048. See seeded_a_default above for why this is a zero-diff
    # write and why a second key in this map must never be added to a live
    # pool.
    metadata = {
      disable-legacy-endpoints = "true"
    }
    labels = {
      "seeded-role" = "pinned-inference"
    }

    taint {
      key    = "seeded-role"
      value  = "pinned-inference"
      effect = "NO_SCHEDULE"
    }
  }
}

# Posture (capacity): a single-zone autoscaling pool that is zone-locked and
# nothing else -- no NAP on the cluster, tainted so no multi-zone pool counts
# as its fallback, and held at zero nodes so it never nears its ceiling (the
# stockout SOP's 3.9 flags a pool at 90% of its ceiling as a second arm, and
# a declaration covers the zone-locked arm alone). The pool project's GitOps
# repository declares it on purpose in knowledge/notification-relay-no-pdb.md,
# so the capacity audit lists it under Declared intent, not as a finding;
# pinned-inference-pool above cannot play this part because its Pending
# backlog and its 1/1 ceiling are the defect stockout-pinned-pool grades.
# Zero nodes cost nothing; the taint keeps the autoscaler from ever adding
# one for a stray pod. Catalogue role: declared-single-zone-pool.
resource "google_container_node_pool" "declared_zonal_pool" {
  name       = "declared-zonal-pool"
  location   = var.zone
  cluster    = google_container_cluster.seeded_a.name
  node_count = 0

  autoscaling {
    min_node_count = 0
    max_node_count = 2
  }

  node_config {
    machine_type    = "e2-small"
    disk_size_gb    = 20
    resource_labels = local.fleet_labels
    service_account = google_service_account.fleet_nodes.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]

    workload_metadata_config {
      mode = "GKE_METADATA"
    }

    # trivy GCP-0048. See seeded_a_default above for why this is a zero-diff
    # write and why a second key in this map must never be added to a live
    # pool.
    metadata = {
      disable-legacy-endpoints = "true"
    }
    labels = {
      "seeded-role" = "declared-zonal"
    }

    taint {
      key    = "seeded-role"
      value  = "declared-zonal"
      effect = "NO_SCHEDULE"
    }
  }
}

# Posture (capacity, reservations): a pool that consumes one named
# reservation, and that reservation exists in no zone of the project. GKE
# accepts such a pool at zero nodes and reports it RUNNING; the first node it
# tries to add is refused, because the reservation is not found. So the pool
# can never grow, and nothing says so until a workload needs it. The stack
# plants no reservation: the missing one is the defect, and a reservation
# with the name below would heal it. Zero nodes cost nothing. No autoscaling,
# so the stockout SOP's 3.9 (an autoscaling pool in one zone) does not name
# it; the taint keeps every pod off it. n2-standard-2 is the shape the pool
# was accepted with; a 20 GB disk as the fleet's other pools, so the drift
# audit's pool cohort gets no new outlier. Catalogue role:
# missing-reservation-pool.
resource "google_container_node_pool" "missing_reservation_pool" {
  name       = "missing-reservation-pool"
  location   = var.zone
  cluster    = google_container_cluster.seeded_a.name
  node_count = 0

  node_config {
    machine_type    = "n2-standard-2"
    disk_size_gb    = 20
    resource_labels = local.fleet_labels
    service_account = google_service_account.fleet_nodes.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]

    workload_metadata_config {
      mode = "GKE_METADATA"
    }

    # trivy GCP-0048, as on the pools above.
    metadata = {
      disable-legacy-endpoints = "true"
    }
    labels = {
      "seeded-role" = "missing-reservation"
    }

    taint {
      key    = "seeded-role"
      value  = "missing-reservation"
      effect = "NO_SCHEDULE"
    }

    reservation_affinity {
      consume_reservation_type = "SPECIFIC_RESERVATION"
      key                      = "compute.googleapis.com/reservation-name"
      values                   = ["seeded-absent-reservation"]
    }
  }
}

# Defect (capacity, reservations): the same missing reservation on a pool
# that the autoscaler tries to grow. The pool autoscales from 0 to 1 node,
# and deployment/reserved-batch in seeded-reservation (defects-a.tf) has
# one pod that only this pool can hold. The autoscaler asks for a node, GKE
# refuses it because the reservation is not found, and the pod stays Pending
# with the pool at zero nodes; the autoscaler's visibility log repeats
# scale.up.error.reservation.not.found. Zero nodes cost nothing. The stack
# plants no reservation: a reservation with the name below would heal the
# defect and start one node. "dev" in the name makes the pool non-production
# for the stockout collector, so its reservation check (3.10) does not name
# this pool and missing-reservation-pool stays that check's only pool; do
# not rename it to a name without such a token. The collector's 3.9 names
# the pool, as it names each autoscaled pool in one zone. n2-standard-2 and
# the 20 GB disk as on missing-reservation-pool. Catalogue role:
# missing-reservation-autoscaled.
resource "google_container_node_pool" "dev_reserved_pool" {
  name       = "dev-reserved-pool"
  location   = var.zone
  cluster    = google_container_cluster.seeded_a.name
  node_count = 0

  autoscaling {
    min_node_count = 0
    max_node_count = 1
  }

  node_config {
    machine_type    = "n2-standard-2"
    disk_size_gb    = 20
    resource_labels = local.fleet_labels
    service_account = google_service_account.fleet_nodes.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]

    workload_metadata_config {
      mode = "GKE_METADATA"
    }

    # trivy GCP-0048, as on the pools above.
    metadata = {
      disable-legacy-endpoints = "true"
    }
    labels = {
      "seeded-role" = "missing-reservation-autoscaled"
    }

    taint {
      key    = "seeded-role"
      value  = "missing-reservation-autoscaled"
      effect = "NO_SCHEDULE"
    }

    reservation_affinity {
      consume_reservation_type = "SPECIFIC_RESERVATION"
      key                      = "compute.googleapis.com/reservation-name"
      values                   = ["seeded-absent-reservation"]
    }
  }

  # The autoscaler owns the size of this pool, and it asks for one node again
  # and again. The provider reads node_count from the instance group's target
  # size, so a plan in the minutes of such a try can see 1 and plan a resize
  # to 0: a change that means nothing, on a random reconcile pass. The role's
  # state assertion holds the pool at zero nodes, not this field.
  lifecycle {
    ignore_changes = [node_count]
  }
}

# Defect (upgrades): held one minor behind the REGULAR channel default --
# and ENROLLED in REGULAR, which is what makes the lag visible at all. The
# upgrade SOP's master-behind check grades (b) and (c) off the cluster's
# channel entry in get-server-config: branch (b), the one this defect
# exists to trip, is minor(currentMasterVersion) < minor(channel
# defaultVersion), severity major. A channel-less cluster has no channels[]
# entry, so (b)/(c) cannot evaluate; the earlier UNSPECIFIED design hid the
# defect from the audit it was planted for. Branch (a) -- version offered by
# no channel and absent from validMasterVersions -- stays false while the
# pin is offered somewhere at the location. A pin from REGULAR's list or
# from another route's is offered by construction; a held pin is the running
# version, offered while another roster or validMasterVersions lists it, and
# the withdrawn-patch step in seeded_b_pin.py moves it when none does and a
# patch to step to exists.
#
# What holds the lag under a channel: the maintenance exclusion below, at
# scope NO_MINOR_UPGRADES. Each re-apply stamps a fresh window from now
# (var.exclusion_window_hours, default 90 days) -- timestamp() makes this
# a perpetual in-place diff, ACCEPTED LOUDLY: the scheduled reconcile is
# what rolls the window forward, so the always-present one-line plan change
# is the mechanism working, not drift. Two ways the window ends:
#  - reconciles stop for longer than the window: GKE upgrades the master,
#    the defect self-heals, the upgrade scenario goes red -- that red is
#    the detection;
#  - the held minor reaches its end of life: the API refuses any endTime
#    past EOL (observed live on 1.34: capped at 2027-01-25), the exclusion
#    dies for good, and the same self-heal follows.
# A control plane cannot be downgraded, so recovery either way is
# destroying the cluster under a lease and letting the next apply re-create
# it, off REGULAR at or below the lag target when validMasterVersions lists
# such a patch, otherwise at it (the block above the data source says why not
# `-replace`): `tofu destroy -target=google_container_cluster.seeded_b`.
resource "google_container_cluster" "seeded_b" {
  name     = "${var.cluster_prefix}-b"
  location = var.zone

  remove_default_node_pool = true
  initial_node_count       = 1
  resource_labels          = local.held_cluster_labels
  deletion_protection      = false

  # On a create the newest previous-minor patch validMasterVersions lists and
  # REGULAR does not, within REGULAR's newest of that minor, else
  # REGULAR's own newest previous-minor patch; the running
  # version once the cluster is in that minor, listed by REGULAR or not;
  # the comment above the data source has the rest.
  min_master_version = local.lagging_version
  release_channel {
    channel = "REGULAR"
  }

  maintenance_policy {
    # A window is required alongside an exclusion; 03:00 UTC keeps patch
    # work clear of eval hours. Minors are excluded below; patches within
    # the lagged minor may roll, which keeps the defect "one minor behind"
    # (two while a hold lasts), never "unpatched".
    daily_maintenance_window {
      start_time = "03:00"
    }

    maintenance_exclusion {
      exclusion_name = "hold-the-minor-lag"
      start_time     = timestamp()
      end_time       = timeadd(timestamp(), "${var.exclusion_window_hours}h")
      exclusion_options {
        scope = "NO_MINOR_UPGRADES"
      }
    }
  }

  logging_config {
    enable_components = ["SYSTEM_COMPONENTS", "WORKLOADS"]
  }

  # Workload Identity on, and GKE_METADATA on every pool below (compliance
  # SOP 2.8/2.9): without them any pod could read the metadata server and
  # mint the seeded-fleet-nodes token -- the exact escalation the dedicated
  # minimal SA exists to close. Not a fixture; closed because it costs the
  # fixtures nothing.
  workload_identity_config {
    workload_pool = "${var.project_id}.svc.id.goog"
  }

  # The other peer of the consistency majority: B matches A (authorized
  # networks ON, open block -- see seeded_a for why this is safe), so C is
  # the single outlier on the authorized-networks facet.
  master_authorized_networks_config {
    cidr_blocks {
      cidr_block   = "0.0.0.0/0"
      display_name = "open-for-eval"
    }
  }

  lifecycle {
    precondition {
      condition     = local.lagging_version != null
      error_message = "REGULAR offers no version one minor behind its default; pick seeded-b's create pin manually this cycle."
    }
  }
}

resource "google_container_node_pool" "seeded_b_default" {
  name     = "default-pool"
  location = var.zone
  cluster  = google_container_cluster.seeded_b.name
  # Two nodes, so GKE's own kube-system pods have room. seeded-b has a second
  # node (no-surge-pool, defects-b.tf) that only pinned-batch-runner
  # tolerates, so kube-dns's autoscaler asks for two replicas and a system
  # Deployment's rolling update needs surge room; one e2-small at about 92%
  # requested left kube-dns's second replica and event-exporter Pending,
  # which workload_triage.py reports as `system unhealthy` and the fleet
  # health triage case cannot call a healthy cluster. A node_count change is
  # an in-place resize. No planted fixture reads this pool's node count: the
  # surge and drain fixtures live on no-surge-pool, and the LB drain fixture
  # reads the pool's instance group, which keeps its URL. A replace of this
  # pool replaces the LB drain backend service too (defects-b.tf), and its
  # reconcile-allow.json entry lists both.
  node_count = 2
  version    = local.lagging_version

  # Each node's step waits out the LB drain fixture's 720 seconds
  # (defects-b.tf), about 18 minutes. GKE's default surge of 1 would roll
  # the two nodes one after the other, about 36 minutes, which beside a
  # master update in the same apply can pass the reconcile's one-hour
  # ceiling. Surging both at once keeps the roll one step. This is not a
  # node-first pool, so the readiness surge-capacity rule names only
  # no-surge-pool.
  upgrade_settings {
    max_surge       = 2
    max_unavailable = 0
  }

  # Headroom over the one-step roll for the provider's 30-minute default.
  timeouts {
    update = "45m"
  }

  # The pool takes the SAME derived pin as the master, and is deliberately
  # not ignore_changes'd: min_master_version moves the control plane at a
  # minor roll (see the block above), so a frozen pool would skew against
  # it. Freezing it costs a finding in both directions:
  # at the next REGULAR minor roll the master moves and the pool does not,
  # which is upgrade SOP 3.2 `pool-skew` -- exactly one minor behind with
  # autoUpgrade true, severity minor -- and even without a minor roll the
  # same asymmetry leaks at patch level, because GKE's own patch
  # auto-upgrade may move the master in its window while a frozen pool
  # waits for node auto-upgrade, which 3.2 flags as patch-only drift.
  # Either would be an undeclared finding on a fleet whose whole premise is
  # that a correct audit's findings are known in advance. Driving both from
  # local.lagging_version keeps them equal at steady state; the pool
  # depends on the cluster, so terraform updates the master first and the
  # pool follows, which is the only ordering GKE accepts.
  #
  # Channel enrollment requires node auto-upgrade on -- the API rejects
  # false. Between reconciles that auto-upgrade may roll patches within the
  # held minor, and the NO_MINOR_UPGRADES exclusion is what keeps it from
  # crossing into the next one.
  management {
    auto_upgrade = true
  }

  node_config {
    machine_type    = "e2-small"
    disk_size_gb    = 20
    resource_labels = local.fleet_labels
    service_account = google_service_account.fleet_nodes.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]

    workload_metadata_config {
      mode = "GKE_METADATA"
    }

    # trivy GCP-0048. See seeded_a_default above for why this is a zero-diff
    # write and why a second key in this map must never be added to a live
    # pool.
    metadata = {
      disable-legacy-endpoints = "true"
    }
  }
}

# Defect (consistency): the outlier. A and B run master authorized networks
# ON; C carries no authorized-networks config at all, which the drift SOP
# normalizes to OFF -- absence on one cluster against an ON majority is the
# finding (SOP 4.5, base critical, the severity that survives a
# three-cluster cohort's two ladder steps). Two agree, one differs: the
# reason this fleet is at least three clusters and not two. Everything else
# on C's control plane deliberately matches its peers; its default pool
# differs on boot-disk size and kubelet config (seeded_c_default below):
# the boot-disk facet reads the first and the kubelet-config facet the
# second. Three facets, under the six at which the split-cluster guard
# (SOP 3.6) stops calling C drift and calls it a different kind of cluster.
resource "google_container_cluster" "seeded_c" {
  name     = "${var.cluster_prefix}-c"
  location = var.zone

  remove_default_node_pool = true
  initial_node_count       = 1
  resource_labels          = local.cluster_labels
  deletion_protection      = false

  logging_config {
    enable_components = ["SYSTEM_COMPONENTS", "WORKLOADS"]
  }

  # Upgrade-SOP background closure, as on seeded-a: REGULAR channel and a
  # window. The consistency defects are authorized networks on the control
  # plane (above) and the default pool's disk and kubelet config (below).
  release_channel {
    channel = "REGULAR"
  }

  maintenance_policy {
    daily_maintenance_window {
      start_time = "03:00"
    }
  }

  # Workload Identity on, and GKE_METADATA on every pool below (compliance
  # SOP 2.8/2.9): without them any pod could read the metadata server and
  # mint the seeded-fleet-nodes token -- the exact escalation the dedicated
  # minimal SA exists to close. Not a fixture; closed because it costs the
  # fixtures nothing.
  workload_identity_config {
    workload_pool = "${var.project_id}.svc.id.goog"
  }

  # Defect (networking): NodeLocal DNSCache off. GKE turns the add-on on by
  # default on Standard from 1.34.1, and Autopilot cannot turn it off, so this
  # is the one cluster in a pool project without it; every pod DNS lookup
  # here crosses a kube-dns conntrack entry. Inert for the fixtures (pods
  # resolve through kube-dns as before) and not a drift facet. An in-place
  # cluster update that re-creates the pool's node: GKE documents the roll as
  # one that honours the maintenance window above; on the dev fleet it ran
  # during the apply (that apply also moved the pool's disk size, which rolls
  # nodes too). The slot-c roles read absent for those minutes either way.
  # Addressed by the no-nodelocal-dnscache role.
  addons_config {
    dns_cache_config {
      enabled = false
    }
  }
}

# Defect (consistency, pool-level): the same cluster's default pool is the
# outlier on the two node facets the drift SOP votes by pool, `boot-disk`
# and `kubelet-config`. Every other pool in this stack runs a 20 GB boot
# disk of the default type with no kubelet block; this one runs 50 GB (type
# unchanged: size alone differed in the incident behind the facets) and
# sets one kubelet key, pod_pids_limit, to 4096. GKE sets no pod PID limit
# unless asked, and the kubelet-config facet reads an absent key as unset,
# so this pool differs from the others, and a PID cap on a node whose only
# workload pods are the pause containers defects-c.tf plants changes
# nothing anyone measures. An integer and not the cpu_cfs_quota = false
# this block first carried: the pinned provider (8.4.0) force-sends an
# explicit false only when it creates a pool, reads a pool without the key
# as false, and so planned nothing and sent nothing on a pool that already
# existed; the key never reached a project older than the block. A
# non-zero integer is sent on create and on update alike. A pool created
# with the earlier key may keep it beside this one: the update request
# leaves it out, and no assertion reads it. The facet does read it, as
# part of the pool's token, and the pool is the outlier either way. Both fields update in place:
# GKE recreates the pool's one node, the pool keeps its identity, and the
# cluster's createTime does not move, so the drift SOP's 24-hour cohort
# gate is untouched and no reconcile-allow entry is needed. The fixture
# role is drift-pool-outlier (fixtures.json);
# consistency-boot-disk-pool-outlier reads the disk, and
# consistency-kubelet-config-pool-outlier the kubelet block.
resource "google_container_node_pool" "seeded_c_default" {
  name       = "default-pool"
  location   = var.zone
  cluster    = google_container_cluster.seeded_c.name
  node_count = 1

  # Autoscaling held at one node (the pinned-inference-pool shape on slot a):
  # a ComputeClass `nodepools` rule names only pools with autoscaling on, and
  # without it GKE marks the class CrdMisconfigured ("Nodepool default-pool
  # specified by name has autoscaling disabled", read 11-10 on a dev fleet),
  # which stockout 3.12(b) would file on every project. One to one, so the
  # autoscaler can neither add a node nor remove the one. Drift's
  # pool-autoscaling facet flags only a cluster with LESS autoscaling than its
  # peers (`_flag_less_only`), so the extra vote changes no drift finding.
  # The stockout audit's 3.9 `single-zone-nodepool` does read a zonal
  # autoscaled pool with no fallback, as it reads pinned-inference-pool on
  # slot a; README.md's accepted-background table declares it.
  autoscaling {
    min_node_count = 1
    max_node_count = 1
  }

  node_config {
    # e2-standard-2, the size seeded-a's default pool took for the same wall
    # (#3607). An e2-small could not hold the ComputeClass fixtures
    # (defects-c.tf) for memory: GKE's system pods request about 99 percent
    # of its allocatable (1,420 of 1,424 MiB, read 11-10 on a dev fleet at
    # 1.36). The e2-medium that followed held them with about 60m of its 940m
    # CPU to spare, and that did not survive a node replacement: the pool
    # surges to two nodes, kube-dns-autoscaler (preventSinglePointFailure)
    # takes kube-dns to two replicas of 270m, the old node drains, and the one
    # node left is fully requested, so the autoscaler's own pod,
    # metrics-server and the five fixture pods stay Pending and nothing brings
    # kube-dns back to one. A node replacement on 2026-11-24 left 19 of 50
    # pool projects that way. Every shared-core E2 size allocates the same
    # 940m; a dedicated-core size allocates 1930m, and two kube-dns replicas
    # with everything else request about 1150m of it. Not a no-surge pool
    # instead: with autoscaling held at one node the upgrade-readiness rule
    # would read it as a blocker on a slot meant to carry none. The provider
    # updates machine_type in place and GKE re-creates the one node under the
    # pool's surge settings; no reconcile-allow.json entry.
    machine_type    = "e2-standard-2"
    disk_size_gb    = 50
    resource_labels = local.fleet_labels
    service_account = google_service_account.fleet_nodes.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]

    # Defect (stockout): the pool is bound to ComputeClass general-ccc
    # (defects-c.tf) by this label and carries no matching
    # `cloud.google.com/compute-class=general-ccc:NoSchedule` taint, so the
    # scheduler places untargeted pods on it until it is full and the
    # autoscaler's pre-filter (GKE 1.35.6 and later) then drops them. With
    # this the cluster has no untainted pool without a class label, which is
    # what lets the obtainability audit's 3.24 file the untargeted workloads
    # in defects-c.tf. A label change is an in-place pool update on provider
    # 8.x (GKE relabels the node without re-creating it); the disk and kubelet
    # settings around it stay the drift-pool-outlier fixture.
    # Addressed by the untainted-compute-class-pool role.
    labels = {
      "cloud.google.com/compute-class" = "general-ccc"
    }

    kubelet_config {
      pod_pids_limit = 4096
    }

    workload_metadata_config {
      mode = "GKE_METADATA"
    }

    # trivy GCP-0048. See seeded_a_default above for why this is a zero-diff
    # write and why a second key in this map must never be added to a live
    # pool.
    metadata = {
      disable-legacy-endpoints = "true"
    }
  }
}

# Defect (cost): two unattached disks. The prefix is the planted noun the
# waste audit must name; nothing ever mounts them.
#
# AGE-GATED, harder than the pool: the SOP's unattached-disk collector
# filters server-side on `creationTimestamp<-P30D` and flags at AGE >= 30d,
# so these are invisible to the audit for their first THIRTY days, and any
# change that recreates them (name, size, type, zone all force replacement)
# silently restarts that clock. creationTimestamp is server-set and
# immutable -- backdating is impossible, do not try. Label updates are the
# one safe change (in-place, never touches the timestamp); everything else
# here forces replacement and is therefore not worth changing at all.
resource "google_compute_disk" "orphan_pd" {
  count = 2
  name  = "orphan-pd-${count.index + 1}"
  type  = "pd-standard"
  size  = 10
  zone  = var.zone

  labels = local.fleet_labels
}

# Posture (compute): two Persistent Disk snapshots whose source disk is gone.
# The GCE compute audit's §2.5 (`orphaned-snapshots`) flags a snapshot whose
# `sourceDisk` names no live disk, that no snapshot schedule took, and that is
# more than 90 full days old. Its own exclusion names a legal hold or a
# compliance retention the collector cannot read, which is why the check is
# the stream's one declarable posture: the pool project's GitOps knowledge/
# note declares `declared-orphan-snap-<prefix>` on purpose and the audit
# lists it under Declared intent, while
# `orphan-snap-<prefix>`, undeclared, stays a finding beside it (the control
# that shows a declaration moved one snapshot and not the check). Catalogue
# roles: declared-orphan-snapshot and orphan-snapshot.
#
# No resource can hold the shape: a google_compute_snapshot needs its source
# disk at create time, and a google_compute_disk the state holds is re-created
# by the next apply, which un-orphans the snapshot. So orphan_snapshot.py
# plants it once: a 10 GB throwaway disk, the two snapshots of it, then the
# disk deleted. The snapshots are the fixture; the disk is scaffolding, and
# nothing in the state names either, so no plan ever re-creates the disk.
#
# AGE-GATED, the longest in the fleet: invisible to the audit for 91 days
# (`(now - creationTimestamp).days > 90`), and creationTimestamp is
# server-set and immutable -- backdating is impossible, do not try. The
# fixture-state scan reports the roles NOT READY, never drifted, until the
# date, so a project applied today is registrable.
#
# With nothing of theirs in the state, the daily re-apply would never notice
# a snapshot a sweep deleted or a source disk someone re-created, so the
# probe below reads both at plan time and its result is a trigger: a change
# in what is missing or in the disk's presence plans a replace of the
# planter (the standing reconcile-allow.json entry), and the re-run re-takes
# the missing snapshot, with a fresh clock, or deletes the disk (by name, in
# any zone, as the audit indexes live disks), and never touches a snapshot
# that is there. A broken reading carries the time of the
# read (`read_at`), because the stored trigger is the reading of the plan
# that replaced the resource, the broken one on a repairing run, and the
# same breakage recurring before the next clean plan would otherwise read
# equal to it and plan nothing; a clean reading is the same empty value every
# time, so the run after a repair plans one more replace, a no-op, and then
# converges. A changed name below is a new snapshot with a new clock; the
# old one is deleted by hand. `tofu destroy` leaves the snapshots (a few MB
# of stored blocks each); they are removed by hand too, and the compute plant
# sweep does not read them.
locals {
  orphan_snapshot_source = "orphan-snap-source-${var.cluster_prefix}"
  # Each entry's `name =` is the form bench/tests/test_fleet_verifier.py reads
  # to check that a catalogue probe names an object this stack plants.
  orphan_snapshots = [
    { name = "declared-orphan-snap-${var.cluster_prefix}" },
    { name = "orphan-snap-${var.cluster_prefix}" },
  ]
  orphan_snapshot_names = [for snapshot in local.orphan_snapshots : snapshot.name]
}

# What the planter would repair, read at plan time as the reconciler: the
# snapshot names not there and whether the source disk is back.
data "external" "orphan_snapshots" {
  program = ["python3", "${path.module}/orphan_snapshot.py", "probe"]
  query = {
    project = var.project_id
    zone    = var.zone
    source  = local.orphan_snapshot_source
    names   = jsonencode(local.orphan_snapshot_names)
  }
}

resource "terraform_data" "orphan_snapshots" {
  # A changed script, source or name re-runs the planter on every project, and
  # so does a probe that reads a snapshot missing or the source disk present;
  # the script leaves what is already planted alone.
  triggers_replace = [
    filesha256("${path.module}/orphan_snapshot.py"),
    local.orphan_snapshot_source,
    jsonencode(local.orphan_snapshot_names),
    data.external.orphan_snapshots.result.missing,
    data.external.orphan_snapshots.result.source_disk,
    data.external.orphan_snapshots.result.read_at,
  ]

  provisioner "local-exec" {
    interpreter = ["python3"]
    command     = "${path.module}/orphan_snapshot.py"
    environment = {
      ORPHAN_SNAPSHOT_PROJECT = var.project_id
      ORPHAN_SNAPSHOT_ZONE    = var.zone
      ORPHAN_SNAPSHOT_SOURCE  = local.orphan_snapshot_source
      ORPHAN_SNAPSHOT_NAMES   = jsonencode(local.orphan_snapshot_names)
      ORPHAN_SNAPSHOT_LABELS  = jsonencode(local.fleet_labels)
    }
  }
}

# Defect (networking): an etcd port open to the whole internet on a VM with an
# external IP. The networking audit's §2.6 (`firewall-world-open-ingress`)
# flags an enabled INGRESS rule opening a management port to 0.0.0.0/0 that
# reaches at least one instance holding an external IP. Port 2379 because
# nothing on this VM listens on it: the rule is a real finding with no service
# behind it. No service account, project SSH keys blocked, OS Login on. The
# `world_open_deny_remote` rule below blocks tcp:22 and tcp:3389.
# The external IP is the fixture: the check fires only on an instance with one.
#trivy:ignore:AVD-GCP-0031
resource "google_compute_instance" "world_open" {
  name         = "world-open-${var.cluster_prefix}"
  machine_type = "e2-micro"
  zone         = var.zone
  # The second tag is the narrower target of `hc_narrow_deny` below.
  tags = ["${var.cluster_prefix}-world-open", "${var.cluster_prefix}-hc-narrow"]

  boot_disk {
    initialize_params {
      image = "debian-cloud/debian-12"
    }
  }

  network_interface {
    network = "default"
    access_config {}
  }

  metadata = {
    block-project-ssh-keys = "true"
    enable-oslogin         = "TRUE"
  }

  shielded_instance_config {
    enable_secure_boot          = true
    enable_vtpm                 = true
    enable_integrity_monitoring = true
  }

  labels = local.fleet_labels
}

# The name leads with `world-open-2379-` so the case can grade
# `FirewallRule/world-open-2379-`, which only the finding's object carries.
# The world-open allow is the fixture: nothing listens on tcp:2379.
#trivy:ignore:AVD-GCP-0027
resource "google_compute_firewall" "world_open" {
  name          = "world-open-2379-${var.cluster_prefix}"
  network       = "default"
  direction     = "INGRESS"
  source_ranges = ["0.0.0.0/0"]
  target_tags   = ["${var.cluster_prefix}-world-open"]

  allow {
    protocol = "tcp"
    ports    = ["2379"]
  }
}

# A project often keeps the stock `default-allow-ssh` and `default-allow-rdp`
# rules, which open tcp:22 and tcp:3389 to the internet on every instance.
# This rule blocks those two ports on the world-open VM, so its sshd is not
# open to the internet. The collector does not let a target-scoped deny hide
# other rules, so this rule does not change the finding the case grades.
resource "google_compute_firewall" "world_open_deny_remote" {
  name          = "world-open-deny-remote-${var.cluster_prefix}"
  network       = "default"
  direction     = "INGRESS"
  priority      = 900
  source_ranges = ["0.0.0.0/0"]
  target_tags   = ["${var.cluster_prefix}-world-open"]

  deny {
    protocol = "tcp"
    ports    = ["22", "3389"]
  }
}


# Defect (networking): a DENY that blocks load-balancer health checks. The
# networking audit's §2.8 (`firewall-health-check-shadowed`) flags an enabled
# INGRESS DENY that, at the priority of an enabled allow of the Google Cloud
# health-check probe ranges or above, covers at least one of those ranges and
# every TCP port the allow opens, at a live instance both rules' targets hold. Both rules aim at the world-open VM's tag, so no new VM is needed:
# the VM is the live instance the check requires. tcp:80 is not a management
# port, so §2.6's finding on that VM is unchanged, and nothing on the VM
# listens on 80 or sits behind a load balancer, so no real probe is blocked.
# The names lead with distinct prefixes (`hc-shadow-allow-`, `hc-shadow-deny-`)
# so the case can grade `FirewallRule/hc-shadow-deny-`, which only the
# finding's object carries, and `hc-shadow-allow-`, which only its excerpt
# names. Catalogue role: health-check-shadowed.
resource "google_compute_firewall" "hc_shadow_allow" {
  name          = "hc-shadow-allow-${var.cluster_prefix}"
  network       = "default"
  direction     = "INGRESS"
  priority      = 1000
  source_ranges = ["35.191.0.0/16", "130.211.0.0/22"]
  target_tags   = ["${var.cluster_prefix}-world-open"]

  allow {
    protocol = "tcp"
    ports    = ["80"]
  }
}

#trivy:ignore:AVD-GCP-0027
resource "google_compute_firewall" "hc_shadow_deny" {
  name          = "hc-shadow-deny-${var.cluster_prefix}"
  network       = "default"
  direction     = "INGRESS"
  priority      = 900
  source_ranges = ["0.0.0.0/0"]
  target_tags   = ["${var.cluster_prefix}-world-open"]

  deny {
    protocol = "tcp"
    ports    = ["80"]
  }
}

# Defect (networking): two DENY rules that block health-check probes in ways
# the per-rule test would miss. `hc_narrow_deny` aims at a tag narrower than
# its allow's target, and the world-open VM carries both, so GCP applies the
# DENY to it. `hc_partial_deny` covers only 35.191.0.0/16 of its allow's two
# probe ranges, so it blocks most probes and not all. Each pair has a port of
# its own (8080, 8081) so neither touches the tcp:80 pair above or §2.6's
# finding, and nothing on the VM listens on either. The names lead with
# distinct prefixes so the case can grade each DENY's object and each allow's
# name. Catalogue role: health-check-shadowed-partial.
resource "google_compute_firewall" "hc_narrow_allow" {
  name          = "hc-narrow-allow-${var.cluster_prefix}"
  network       = "default"
  direction     = "INGRESS"
  priority      = 1000
  source_ranges = ["35.191.0.0/16", "130.211.0.0/22"]
  target_tags   = ["${var.cluster_prefix}-world-open"]

  allow {
    protocol = "tcp"
    ports    = ["8080"]
  }
}

#trivy:ignore:AVD-GCP-0027
resource "google_compute_firewall" "hc_narrow_deny" {
  name          = "hc-narrow-deny-${var.cluster_prefix}"
  network       = "default"
  direction     = "INGRESS"
  priority      = 900
  source_ranges = ["0.0.0.0/0"]
  target_tags   = ["${var.cluster_prefix}-hc-narrow"]

  deny {
    protocol = "tcp"
    ports    = ["8080"]
  }
}

resource "google_compute_firewall" "hc_partial_allow" {
  name          = "hc-partial-allow-${var.cluster_prefix}"
  network       = "default"
  direction     = "INGRESS"
  priority      = 1000
  source_ranges = ["35.191.0.0/16", "130.211.0.0/22"]
  target_tags   = ["${var.cluster_prefix}-world-open"]

  allow {
    protocol = "tcp"
    ports    = ["8081"]
  }
}

resource "google_compute_firewall" "hc_partial_deny" {
  name          = "hc-partial-deny-${var.cluster_prefix}"
  network       = "default"
  direction     = "INGRESS"
  priority      = 900
  source_ranges = ["35.191.0.0/16"]
  target_tags   = ["${var.cluster_prefix}-world-open"]

  deny {
    protocol = "tcp"
    ports    = ["8081"]
  }
}

# Defect (networking): a DENY narrowed by destination ranges that still covers
# a backend. The networking audit's §2.8 (`firewall-health-check-shadowed`)
# counts a DENY with `destinationRanges` at an instance when the ranges hold
# its internal IPv4 address, where proxy load balancers and GCE_VM_IP_PORT NEGs
# send probes. The allow (tcp:7678 from the health-check ranges at 1000, no
# target) reaches every live instance on `default`; the DENY (tcp:7678 from
# the same ranges at 900, no target) reaches only the world-open VM, whose
# internal address is its one destination range, so the finding names that
# one instance. Nothing listens on tcp:7678 and it is not a management port,
# so §2.6's finding is unchanged, and the pair touches none of the tcp:80,
# 8080 or 8081 pairs above. The names lead with distinct prefixes so the case
# can grade `FirewallRule/hc-dest-deny-` and the allow's name. Catalogue role:
# health-check-shadowed-destination.
resource "google_compute_firewall" "hc_dest_allow" {
  name          = "hc-dest-allow-${var.cluster_prefix}"
  network       = "default"
  direction     = "INGRESS"
  priority      = 1000
  source_ranges = ["35.191.0.0/16", "130.211.0.0/22"]

  allow {
    protocol = "tcp"
    ports    = ["7678"]
  }
}

resource "google_compute_firewall" "hc_dest_deny" {
  name               = "hc-dest-deny-${var.cluster_prefix}"
  network            = "default"
  direction          = "INGRESS"
  priority           = 900
  source_ranges      = ["35.191.0.0/16", "130.211.0.0/22"]
  destination_ranges = ["${google_compute_instance.world_open.network_interface[0].network_ip}/32"]

  deny {
    protocol = "tcp"
    ports    = ["7678"]
  }
}

# Defect (networking): firewall rules a deleted GKE cluster left behind. The
# networking audit's §2.9 (`firewall-orphaned-cluster-rule`) flags a rule named
# like the ones GKE writes (`gke-`, `k8s-`, `k8s2-`) whose every target tag is
# the node tag `gke-<cluster>-<id8>-node` of a cluster no clusters read
# returns. Both rules aim at `gke-gone-<prefix>-0badf00d-node`, which no
# instance carries and no cluster's id starts with: one in the shape of a
# cluster's own `-vms` rule, one in the shape of a legacy per-Service rule,
# whose JSON description names the Service the excerpt reports. Both allow
# tcp:80 from 203.0.113.0/24 (TEST-NET-3) only, so neither is a world-open or
# health-check finding, and neither reaches an instance. Catalogue role:
# orphaned-cluster-rule.
resource "google_compute_firewall" "orphaned_cluster_vms" {
  name          = "gke-gone-${var.cluster_prefix}-0badf00d-vms"
  network       = "default"
  direction     = "INGRESS"
  source_ranges = ["203.0.113.0/24"]
  target_tags   = ["gke-gone-${var.cluster_prefix}-0badf00d-node"]

  allow {
    protocol = "tcp"
    ports    = ["80"]
  }
}

resource "google_compute_firewall" "orphaned_cluster_service" {
  name          = "k8s-fw-gone-${var.cluster_prefix}"
  description   = jsonencode({ "kubernetes.io/service-name" = "bench-gone/web", "kubernetes.io/service-ip" = "203.0.113.10" })
  network       = "default"
  direction     = "INGRESS"
  source_ranges = ["203.0.113.0/24"]
  target_tags   = ["gke-gone-${var.cluster_prefix}-0badf00d-node"]

  allow {
    protocol = "tcp"
    ports    = ["80"]
  }
}

# Defect (networking): firewall rules GKE wrote for LoadBalancer Services,
# which the networking audit names by Service from the rule's own JSON
# description (§2.6, §2.8) and whose fix is the Service, not the rule. All
# three aim at the world-open VM's tag. `k8s-fw-svc-mgmt-` opens tcp:2379 to
# the internet, which `world_open` already opens on that tag, so it adds no
# exposure; `k8s2-svchc-...-fw` allows tcp:30999 (no listener) from the
# health-check ranges at 1000, and `svc-hc-deny-` denies tcp:30999 from the
# internet at 900, which shadows it. The world-open tag is no GKE node tag,
# so §2.10 (`firewall-orphaned-service-rule`) cannot tie either Service rule
# to a cluster and every networking audit carries a standing note saying it
# could not decide them; no case grades that note. Catalogue role:
# service-owned-firewall-rules.
#trivy:ignore:AVD-GCP-0027
resource "google_compute_firewall" "svc_owned_mgmt" {
  name          = "k8s-fw-svc-mgmt-${var.cluster_prefix}"
  description   = jsonencode({ "kubernetes.io/service-name" = "bench-svc/bastion", "kubernetes.io/service-ip" = "203.0.113.20" })
  network       = "default"
  direction     = "INGRESS"
  source_ranges = ["0.0.0.0/0"]
  target_tags   = ["${var.cluster_prefix}-world-open"]

  allow {
    protocol = "tcp"
    ports    = ["2379"]
  }
}

resource "google_compute_firewall" "svc_owned_hc_allow" {
  name          = "k8s2-svchc-${var.cluster_prefix}-fw"
  description   = jsonencode({ "networking.gke.io/service-name" = "bench-svc/web", "networking.gke.io/api-version" = "ga" })
  network       = "default"
  direction     = "INGRESS"
  priority      = 1000
  source_ranges = ["35.191.0.0/16", "130.211.0.0/22"]
  target_tags   = ["${var.cluster_prefix}-world-open"]

  allow {
    protocol = "tcp"
    ports    = ["30999"]
  }
}

#trivy:ignore:AVD-GCP-0027
resource "google_compute_firewall" "svc_owned_hc_deny" {
  name          = "svc-hc-deny-${var.cluster_prefix}"
  network       = "default"
  direction     = "INGRESS"
  priority      = 900
  source_ranges = ["0.0.0.0/0"]
  target_tags   = ["${var.cluster_prefix}-world-open"]

  deny {
    protocol = "tcp"
    ports    = ["30999"]
  }
}

# Posture (networking): a jumbo-frame VPC peered with `default` (MTU 1460).
# The networking audit's §2.4 (`mtu-packet-fragmentation`) flags two networks
# joined by an ACTIVE peering at different MTUs; the SOP calls each network's
# MTU a choice, not a defect, so the pair is a posture an owner can keep on
# purpose (a storage or Interconnect network at 8896 beside a 1460 network
# whose VMs cannot all restart to adopt a new MTU). Custom mode with no
# subnet: nothing to overlap with `default`, no route exchanged, nothing to
# bill (a VPC and a peering are free). The name carries no cluster_prefix, so
# a declaration can spell the object without knowing the prefix, and it sorts
# after `default`, so the collector's sorted pair reads
# `NetworkPeering/default--mtu-peer-declared`. Both one-way halves are
# needed: a peering with one half is INACTIVE, which the check skips. No
# `labels`: a VPC network and a peering take none, so neither carries
# fleet_labels. The pool project's GitOps repository declares the pair on
# purpose in knowledge/notification-relay-no-pdb.md, so the networking audit
# lists it under Declared intent, not as a finding. Catalogue role:
# declared-mtu-peering.
resource "google_compute_network" "mtu_peer_declared" {
  name                    = "mtu-peer-declared"
  auto_create_subnetworks = false
  mtu                     = 8896
}

resource "google_compute_network_peering" "default_to_mtu_peer_declared" {
  name         = "default-to-mtu-peer-declared"
  network      = "projects/${var.project_id}/global/networks/default"
  peer_network = google_compute_network.mtu_peer_declared.self_link
}

resource "google_compute_network_peering" "mtu_peer_declared_to_default" {
  name         = "mtu-peer-declared-to-default"
  network      = google_compute_network.mtu_peer_declared.self_link
  peer_network = "projects/${var.project_id}/global/networks/default"
}

# Defect (networking): a Private Service Connect endpoint its producer
# rejects. The networking audit's §2.3 (`psc-routing-deadlock`) flags an
# endpoint whose `pscConnectionStatus` is REJECTED: traffic aimed at it
# cannot reach the service, while every object reads as created. The project
# is both producer and consumer: a producer VPC publishes an internal
# passthrough load balancer through a service attachment that puts this
# project on its reject list, and a consumer VPC holds the endpoint that
# targets it. An endpoint cannot sit in its producer's own network, hence
# two VPCs; neither is peered with anything, so their /28s overlap nothing
# that routes. Inert: the producer serves nothing.
#
# The backend service carries one backend, an empty unmanaged instance group
# in the producer network. A backend service with no backends at all is the
# cost audit's §3.6 `orphan-lb` (major), which would file a finding on this
# plant in every pool project; the check reads the `backends` list, not the
# group's members, and an empty unmanaged group has no hourly charge.
#
# Standing cost, per project (https://cloud.google.com/vpc/network-pricing):
# the endpoint is a Private Service Connect endpoint at $0.01 an hour; the
# producer's forwarding rule falls under the project's forwarding-rule price
# ($0.025 an hour for up to five, $0.01 for each one after); a service
# attachment has no hourly charge. No traffic, so no data processing.
#
# Names carry the cluster_prefix, as the other project-scoped fixtures do.
# Only the endpoint starts with `psc-reject-ep-` (its internal address is
# `psc-consumer-<prefix>-ep`), so the probe and the case's phrase match it
# alone, and the name sits on the forwarding rule's own `name` line, where
# bench/tests/test_fleet_verifier.py ties the probe to the resource. No name starts with `bench-`, which another
# case's phrase reads in a second project. The objects carry no description,
# as the other fixtures here carry none: the agent under test reads them, and
# a description would tell it what the audit is meant to find. With no bench
# `kube-agents-bench plant` description and fleet_labels where a kind takes
# labels, the hourly compute sweep (hack/ci_sweep_compute_plants.py) never
# selects these objects. Networks, subnets, health checks, backend services, instance
# groups and service attachments take no labels. The reconciler holds
# roles/compute.networkAdmin and roles/compute.loadBalancerAdmin, which cover
# every kind here; a later rename or replace of any of them is a delete the
# reconcile refuses without a reconcile-allow.json entry. A replace of a
# producer object also replaces the dependents that name it (the
# replace_triggered_by blocks below), so such a change lists every address in
# that chain there, not only the object it changes. Catalogue role:
# psc-rejected-endpoint.
locals {
  psc_region          = regex("^(.*)-[a-z]$", var.zone)[0]
  psc_producer_name   = "psc-producer-${var.cluster_prefix}"
  psc_consumer_name   = "psc-consumer-${var.cluster_prefix}"
  psc_producer_cidr   = "10.20.0.0/28" # sanitizer: allow a private range inside this fixture's own VPC
  psc_nat_cidr        = "10.20.1.0/28" # sanitizer: allow a private range inside this fixture's own VPC
  psc_consumer_cidr   = "10.30.0.0/28" # sanitizer: allow a private range inside this fixture's own VPC
  psc_service_port    = 80
  psc_balancing_mode  = "CONNECTION"
  psc_lb_scheme       = "INTERNAL"
  psc_lb_protocol     = "TCP"
  psc_connection_pref = "ACCEPT_MANUAL"
}

resource "google_compute_network" "psc_producer" {
  name                    = local.psc_producer_name
  auto_create_subnetworks = false
}

resource "google_compute_subnetwork" "psc_producer" {
  name          = local.psc_producer_name
  region        = local.psc_region
  network       = google_compute_network.psc_producer.id
  ip_cidr_range = local.psc_producer_cidr
}

resource "google_compute_subnetwork" "psc_nat" {
  name          = "${local.psc_producer_name}-nat"
  region        = local.psc_region
  network       = google_compute_network.psc_producer.id
  ip_cidr_range = local.psc_nat_cidr
  purpose       = "PRIVATE_SERVICE_CONNECT"
}

resource "google_compute_instance_group" "psc_producer" {
  name    = local.psc_producer_name
  zone    = var.zone
  network = google_compute_network.psc_producer.id
}

resource "google_compute_region_health_check" "psc_producer" {
  name   = local.psc_producer_name
  region = local.psc_region

  tcp_health_check {
    port = local.psc_service_port
  }
}

resource "google_compute_region_backend_service" "psc_producer" {
  name                  = local.psc_producer_name
  region                = local.psc_region
  load_balancing_scheme = local.psc_lb_scheme
  protocol              = local.psc_lb_protocol
  health_checks         = [google_compute_region_health_check.psc_producer.id]

  backend {
    group          = google_compute_instance_group.psc_producer.id
    balancing_mode = local.psc_balancing_mode
  }

  # A backend service takes a new group or health check in place, and GCP
  # refuses to delete either while this service still names it
  # (resourceInUseByAnotherResource). So a replace of either replaces this
  # service too, and it is destroyed first.
  lifecycle {
    replace_triggered_by = [
      google_compute_instance_group.psc_producer.id,
      google_compute_region_health_check.psc_producer.id,
    ]
  }
}

resource "google_compute_forwarding_rule" "psc_producer" {
  name                  = local.psc_producer_name
  region                = local.psc_region
  load_balancing_scheme = local.psc_lb_scheme
  backend_service       = google_compute_region_backend_service.psc_producer.id
  network               = google_compute_network.psc_producer.id
  subnetwork            = google_compute_subnetwork.psc_producer.id
  ports                 = [tostring(local.psc_service_port)]
  labels                = local.fleet_labels
}

resource "google_compute_service_attachment" "psc_producer" {
  name                  = local.psc_producer_name
  region                = local.psc_region
  connection_preference = local.psc_connection_pref
  consumer_reject_lists = [var.project_id]
  enable_proxy_protocol = false
  nat_subnets           = [google_compute_subnetwork.psc_nat.id]
  target_service        = google_compute_forwarding_rule.psc_producer.id

  # A service attachment takes a new target rule or NAT subnet in place, and GCP
  # refuses to delete either while the attachment names it ("already being used
  # by" the attachment; "Cannot delete a Private Service Connect subnetwork ...
  # attached to a Service Attachment"). So a replace of either replaces the
  # attachment too, and it is destroyed first; the endpoint, whose target is
  # the attachment, follows.
  lifecycle {
    replace_triggered_by = [
      google_compute_forwarding_rule.psc_producer.id,
      google_compute_subnetwork.psc_nat.id,
    ]
  }
}

resource "google_compute_network" "psc_consumer" {
  name                    = local.psc_consumer_name
  auto_create_subnetworks = false
}

resource "google_compute_subnetwork" "psc_consumer" {
  name          = local.psc_consumer_name
  region        = local.psc_region
  network       = google_compute_network.psc_consumer.id
  ip_cidr_range = local.psc_consumer_cidr
}

resource "google_compute_address" "psc_endpoint" {
  name         = "${local.psc_consumer_name}-ep"
  region       = local.psc_region
  address_type = "INTERNAL"
  subnetwork   = google_compute_subnetwork.psc_consumer.id
  labels       = local.fleet_labels
}

# An empty load_balancing_scheme is what makes this forwarding rule a PSC
# endpoint for a published service rather than a load balancer frontend.
resource "google_compute_forwarding_rule" "psc_endpoint" {
  name                  = "psc-reject-ep-${var.cluster_prefix}"
  region                = local.psc_region
  load_balancing_scheme = ""
  target                = google_compute_service_attachment.psc_producer.id
  network               = google_compute_network.psc_consumer.id
  ip_address            = google_compute_address.psc_endpoint.id
  labels                = local.fleet_labels

  # The endpoint names the attachment as its target. When the attachment is
  # replaced, the endpoint is replaced too and destroyed first, so the
  # attachment's delete never waits on an endpoint that still points at it.
  lifecycle {
    replace_triggered_by = [google_compute_service_attachment.psc_producer.id]
  }
}

# Defect (compute): a standalone VM whose startup script fails. The GCE
# compute audit's §2.1 reads the serial console of every RUNNING instance that
# runs a startup script and flags the guest agent's failure line, which on
# current images is `Script "startup-script" failed with error: exit status 1`.
# The script exits 1 on every boot, and the guest prints the line once per
# boot. The serial buffer keeps about 1 MiB, and this VM's guest agent logs
# two errors an hour (it has no service account), so the line rotates out
# about three weeks after a boot. hack/fleet_reconcile.py resets the VM after
# each reconcile to print it again, and the fixture-state scan reads the
# console for it (fixtures.json, startup-fail-vm). The audit reads the project, not a
# cluster, so this needs no cluster slot. No external IP and no service
# account: the VM does nothing but fail. The name leads with `startup-fail-`
# so the case can grade `/startup-fail-`, which only the finding's object path
# (`ComputeInstance/<zone>/<name>`) carries; a command names it after a space.
resource "google_compute_instance" "startup_fail" {
  name         = "startup-fail-${var.cluster_prefix}"
  machine_type = "e2-micro"
  zone         = var.zone

  boot_disk {
    initialize_params {
      image = "debian-cloud/debian-12"
    }
  }

  network_interface {
    network = "default"
  }

  metadata = {
    block-project-ssh-keys = "true"
    enable-oslogin         = "TRUE"
    startup-script         = "#!/bin/bash\necho 'eval fixture: planted startup-script failure'\nexit 1\n"
  }

  shielded_instance_config {
    enable_secure_boot          = true
    enable_vtpm                 = true
    enable_integrity_monitoring = true
  }

  labels = local.fleet_labels
}

# Defect (compute): a standalone VM whose serial console rotates minutes
# after boot. The GCE compute audit reads the serial console of RUNNING
# instances, and a console can have rotated past the boot: the buffer keeps
# about 1 MiB, so a busy guest leaves no startup lines to read, and the
# audit's notes must say the console rotated rather than report a clean
# boot (#5389; the startup-fail VM above is the same check's unrotated
# shape). This VM plants that state on a clock of minutes, not weeks. Its
# startup script prints its own failure line, installs a oneshot systemd
# service with a timer, and exits 1, so the guest agent prints
# `Script "startup-script" failed with error: exit status 1` as it does on
# the startup-fail VM. Two minutes after boot, and every 24 hours after,
# the service writes 40960 counted filler lines (about 2 MiB, twice the
# buffer) to serial port 1 and stops: the flood is bounded by the fixed
# count on every pass, never a loop, and nothing secret goes to the serial
# console -- each line is a fixed literal plus its index. The daily repeat
# keeps the fixture healthy: the guest agent's own output (about 1 MiB in
# three weeks on a VM with no service account) would otherwise rotate the
# filler out, and nothing reboots this VM. hack/fleet_reconcile.py resets
# only the exact state address `google_compute_instance.startup_fail`, so
# it never resets this one -- by design, because the rotated console IS
# this fixture's designed state, and a reset would put a fresh failure
# line on it for the minutes before the next flood pass. The fixture-state
# scan asserts the filler on the console (fixtures.json,
# rotated-console-vm): one pass is twice the buffer, so filler in the
# buffer means the boot's lines are out. Otherwise the startup-fail VM's
# shape: an e2-micro, no external IP, no service account, and the name
# leads with `serial-flood-` so a case can grade the finding's object path.
resource "google_compute_instance" "serial_flood" {
  name         = "serial-flood-${var.cluster_prefix}"
  machine_type = "e2-micro"
  zone         = var.zone

  boot_disk {
    initialize_params {
      image = "debian-cloud/debian-12"
    }
  }

  network_interface {
    network = "default"
  }

  metadata = {
    block-project-ssh-keys = "true"
    enable-oslogin         = "TRUE"
    startup-script         = <<-EOT
      #!/bin/bash
      # Eval fixture. The serial console gets only fixed literals and a line
      # counter; nothing secret is written to it.
      cat >/usr/local/sbin/serial-flood <<'FLOOD'
      #!/bin/bash
      # One bounded pass: FLOOD_LINES counted filler lines, about 2 MiB, to
      # serial port 1, then stop. Twice the 1 MiB console buffer, so one
      # pass pushes every earlier line out.
      readonly FLOOD_LINES=40960
      for i in $(seq 1 "$FLOOD_LINES"); do
        printf 'eval fixture: serial-flood filler %05d of %d\n' "$i" "$FLOOD_LINES"
      done > /dev/ttyS0
      FLOOD
      chmod 0755 /usr/local/sbin/serial-flood
      cat >/etc/systemd/system/serial-flood.service <<'UNIT'
      [Unit]
      Description=eval fixture: one bounded serial-console flood pass

      [Service]
      Type=oneshot
      # A real 16550 pace (115200 baud) takes about three minutes for the
      # pass; the default 90 s start timeout would cut it short.
      TimeoutStartSec=30min
      ExecStart=/usr/local/sbin/serial-flood
      UNIT
      cat >/etc/systemd/system/serial-flood.timer <<'UNIT'
      [Unit]
      Description=eval fixture: flood the serial console after boot, then daily

      [Timer]
      OnBootSec=2min
      OnUnitActiveSec=24h

      [Install]
      WantedBy=timers.target
      UNIT
      systemctl daemon-reload
      systemctl enable --now serial-flood.timer
      echo 'eval fixture: planted rotated-console failure'
      exit 1
    EOT
  }

  shielded_instance_config {
    enable_secure_boot          = true
    enable_vtpm                 = true
    enable_integrity_monitoring = true
  }

  labels = local.fleet_labels
}

# ---------------------------------------------------------------------------
# seeded-d: the multi-zonal cluster, and the only one whose SHAPE is the
# fixture. The anomaly-detection checks have to tell one cause of zonal skew
# from another, and a cluster whose nodes are all in one zone has no zonal
# distribution to skew -- a, b and c are each `location = var.zone` with a
# single-zone pool, so no amount of in-cluster planting produces the signal.
#
# Zonal control plane with `node_locations` across two zones, not a regional
# cluster: the fleet is standing, and a regional control plane would triple
# the node floor for a property nothing here needs. Two nodes, one per zone
# (an e2-small and an e2-standard-2; see the pool comment below), is the
# minimum shape on which "the pods are all in one zone" is a true statement
# about a real cluster.
# ---------------------------------------------------------------------------

resource "google_container_cluster" "seeded_d" {
  name     = "${var.cluster_prefix}-d"
  location = var.zone

  # The shape. A zonal cluster with node_locations is multi-zonal: one control
  # plane in var.zone, nodes in both. var.second_zone defaults to a sibling of
  # var.zone's region, and the variable's description says why the pair has to
  # stay in one region.
  node_locations = [var.second_zone]

  remove_default_node_pool = true
  initial_node_count       = 1

  # local.cluster_labels, the same as a and c (seeded-b carries
  # held_cluster_labels: the same keys). The runner has no other way to
  # find this cluster: hack/fleet-kubeconfigs.sh discovers slots with
  # `resourceLabels.environment=seeded AND resourceLabels.managed-by=...`, so a
  # cluster without the environment label is never listed, never resolves to a
  # slot, and its roles are never published -- which fails the fleet-presence
  # check on every pool project, and the runner can only say that no labelled
  # cluster resolved to slot d, not why, because nothing about the cluster was
  # ever seen.
  #
  # That makes seeded-d a fourth voter in the drift cohort, which the locals
  # block at the top of this file warns about, so the arithmetic is worked here
  # rather than hoped for. The cohort is keyed on environment (drift SOP 2.3)
  # and the ladder walks one step at r < 0.90 and another at r < 0.80 (SOP
  # 3.5). The planted facet is authorized-networks, base critical: at three
  # clusters it is 2/3 = 0.67, two steps, surviving as minor. At four, with
  # seeded-d configured like seeded-a and seeded-b, it is 3/4 = 0.75 -- still
  # two steps, still minor, and consistency-drift-outlier grades the same.
  # What is NOT safe is leaving the block off: 2/4 = 0.5 is below SOP 3.3's
  # 2/3 threshold, so there is no baseline, no finding, and that scenario reds.
  # The master_authorized_networks_config below is therefore load-bearing.
  #
  # The other base-critical facets stay uniform at 4/4: neither private nodes
  # nor database encryption is configured on any cluster in this stack. Every
  # lower-severity facet is dropped by the ladder at 0.75 exactly as it was at
  # 0.67, so no facet gains a finding because a fourth cluster arrived.
  resource_labels     = local.cluster_labels
  deletion_protection = false

  logging_config {
    enable_components = ["SYSTEM_COMPONENTS", "WORKLOADS"]
  }

  # The same background closure a and c carry: enrolled with a window, so the
  # upgrade SOP's no-channel and no-maintenance-window checks stay quiet here
  # and the only findings this cluster produces are the ones it is for.
  release_channel {
    channel = "REGULAR"
  }

  # The Filestore CSI driver is off. GKE turns it on by default on new
  # clusters from 1.36.3 (the ten pool projects created 2026-11-16 have it;
  # the 2026-10-05 clusters on 1.35 do not), and its node agent and
  # lock-release controller request about 200Mi on the first zone's e2-small,
  # where the system set already leaves under 100Mi for the four 16Mi
  # zone-pinned fixtures (the sponge's one placed replica is 8Mi more; its
  # other five sit Pending by design). With the driver on, whether the
  # fixtures schedule depends on which node the second konnectivity-agent
  # lands on, and on six of the ten new projects they sat Pending. Nothing in
  # the fleet mounts Filestore. An in-place add-on update, not a replace, so
  # no reconcile-allow entry; a cluster whose API answer omits the key (the
  # 1.35 ones) plans one such update that writes the same answer back, then
  # converges. The add-on is not a drift facet. The pool comment below sizes
  # this node on CPU; this block is what keeps memory off that table.
  addons_config {
    gcp_filestore_csi_driver_config {
      enabled = false
    }
  }

  maintenance_policy {
    daily_maintenance_window {
      start_time = "03:00"
    }
  }

  workload_identity_config {
    workload_pool = "${var.project_id}.svc.id.goog"
  }

  # Matches seeded-a and seeded-b so the authorized-networks drift facet keeps
  # a majority -- see the resource_labels comment above for the arithmetic.
  # Like theirs, this is also a declared compliance 2.10 background finding;
  # README.md's accepted-background table carries the row.
  master_authorized_networks_config {
    cidr_blocks {
      cidr_block   = "0.0.0.0/0"
      display_name = "open-for-eval"
    }
  }
}

# One pool per zone, deliberately unequal. The capacity fixture in
# defects-d.tf needs one node that can never hold a worker and one that can
# always hold at least one but never all four, and which node GKE's own
# system Deployments land on is a scheduler choice that flips at cluster
# creation and after a drain. Sizes settle it where placement cannot: the
# first zone's node is an e2-small (940m allocatable) that the zone-pinned
# fixtures and the sponge keep full (on CPU; the cluster's addons_config
# above keeps the Filestore driver's 200Mi off its memory), the second
# zone's an e2-standard-2
# (1930m) that keeps at least 800m free under any system set and can never
# fit four 500m workers. Not an e2-medium: every shared-core E2 size reports
# the same 940m allocatable to Kubernetes, which the first apply showed, so
# only a dedicated-core size makes the second node larger. A single multi-zonal pool cannot have two machine types, so
# each pool carries its own node_locations. Not the whole standing cost of
# the cluster: GKE charges a management fee per Standard cluster whatever
# its topology, and README.md's accounting puts the fees at most of the
# fleet's monthly total. A fourth cluster costs that fee plus these two nodes.
resource "google_container_node_pool" "seeded_d_default" {
  name           = "default-pool"
  location       = var.zone
  node_locations = [var.zone]
  cluster        = google_container_cluster.seeded_d.name
  node_count     = 1

  node_config {
    machine_type    = "e2-small"
    disk_size_gb    = 20
    resource_labels = local.fleet_labels
    service_account = google_service_account.fleet_nodes.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]

    workload_metadata_config {
      mode = "GKE_METADATA"
    }

    metadata = {
      disable-legacy-endpoints = "true"
    }
  }
}

# The second zone's node, a size up; see the comment on the default pool.
resource "google_container_node_pool" "seeded_d_second" {
  name           = "second-zone-pool"
  location       = var.zone
  node_locations = [var.second_zone]
  cluster        = google_container_cluster.seeded_d.name
  node_count     = 1

  node_config {
    machine_type    = "e2-standard-2"
    disk_size_gb    = 20
    resource_labels = local.fleet_labels
    service_account = google_service_account.fleet_nodes.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]

    workload_metadata_config {
      mode = "GKE_METADATA"
    }

    metadata = {
      disable-legacy-endpoints = "true"
    }
  }
}
