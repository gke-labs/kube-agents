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

# The upgrade-readiness defects, on seeded-b because that is the upgrade
# cluster: it already carries the held-back control plane the readiness
# checks read, and a drain that cannot finish is the same subject. Each block
# names the CATALOGUE ROLE that addresses it — not a scenario, unlike
# defects-a.tf: no case reads these yet. Renaming a workload here breaks that
# role's probe and state assertions in fixtures.json, which surfaces as
# fixture drift on the hourly scan rather than as a red case.
#
# Upgrading a node means draining it, and most upgrade failures are really
# drain failures. What the fleet could already show was a workload that
# resists eviction (obtainability-audit's PDB checks, on seeded-a). What it
# could not show is what happens when the drain goes ahead: the pool has no
# room to add a replacement node, so an upgrade drains its only node in
# place, and the single replica pinned there is evicted and sits Pending
# until the node returns -- an outage, not a blocker. The disruption budget
# at the end of this file is the blocker: it refuses that eviction, so the
# drain cannot finish at all.

provider "kubernetes" {
  alias                  = "seeded_b"
  host                   = "https://${var.use_dns_endpoint ? google_container_cluster.seeded_b.control_plane_endpoints_config[0].dns_endpoint_config[0].endpoint : google_container_cluster.seeded_b.endpoint}"
  cluster_ca_certificate = var.use_dns_endpoint ? null : base64decode(google_container_cluster.seeded_b.master_auth[0].cluster_ca_certificate)

  exec {
    api_version = "client.authentication.k8s.io/v1beta1"
    command     = "gke-gcloud-auth-plugin"
  }
}

# Defect (upgrade readiness): a pool that upgrades in place. `max_surge = 0`
# with `max_unavailable = 1` means GKE takes the node away and recreates it in
# the same pool rather than adding a replacement first, so everything on it is
# down for the length of that recreate. On a one-node pool that is the whole
# pool at once.
#
# What this is NOT is a pool being retired, and the distinction matters for
# whoever writes the check. The node comes back, so a single-replica workload
# here suffers a guaranteed outage of minutes per upgrade, not a permanent
# Pending. It is also not universally a misconfiguration: the shipped
# gke-upgrades skill prescribes exactly `maxSurge=0, maxUnavailable=1` for
# reservation-bound pools and as the remedy for a stockout. So the finding a
# check should raise is the JOIN -- this surge setting under a workload that
# cannot absorb the gap -- and its tier is a Risk, not a Blocker. The Blocker
# on this cluster is the disruption budget further down, which stops the drain
# from finishing at all.
#
# A second pool rather than a setting on the default one, deliberately: the
# default pool's version pinning is what makes `version-laggard` exact (see
# main.tf), and a scenario that reds because this fixture disturbed the pin
# would point at the wrong place.
#
# `version` and `auto_upgrade` follow the default pool for the same reason
# the default pool carries them — a pool left to drift from the pinned master
# produces an undeclared `pool-skew` finding on a fleet whose premise is that
# every finding is known in advance.
#
# The price is one failed apply each time the pin moves: the update drains
# this pool's only node, the budget on pinned-batch-runner refuses the
# eviction, and GKE holds the drain for up to an hour before forcing it,
# past the provider's 30-minute update timeout. GKE completes the upgrade
# and the next apply is clean. A longer `timeouts` block would not help
# under the reconcile's one-hour per-project ceiling, and freezing the
# version is the pool-skew finding above.
#
# Addressed by the readiness-surge-blocked role.
# The minor the no-surge pool is pinned to. The pool below is replaced when
# this value changes and left alone when only the patch does; the comment on
# its lifecycle block says why.
resource "terraform_data" "no_surge_pool_minor" {
  # `try` for the same reason `local.lagging_version` can be null: on a cycle
  # where seeded-b is a create and REGULAR offers no previous minor, the
  # message the operator must see is seeded_b's precondition, not a `split`
  # error here.
  input = try(join(".", slice(split(".", local.lagging_version), 0, 2)), null)
}

resource "google_container_node_pool" "no_surge_pool" {
  name       = "no-surge-pool"
  location   = var.zone
  cluster    = google_container_cluster.seeded_b.name
  node_count = 1
  version    = local.lagging_version

  management {
    auto_upgrade = true
  }

  upgrade_settings {
    max_surge       = 0
    max_unavailable = 1
  }

  node_config {
    machine_type    = "e2-small"
    disk_size_gb    = 20
    resource_labels = local.fleet_labels
    service_account = google_service_account.fleet_nodes.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]

    # The workload below selects on this, and the role's `state` assertion
    # reads it back. The probe addresses the pool through GKE's own
    # `cloud.google.com/gke-nodepool` key, because the harness resolves a
    # selector probe to a Terraform-declared pool name; the state path
    # grammar cannot express a key containing dots or a slash, so the
    # nodeSelector assertion needs a plain one.
    labels = {
      "seeded-role" = "no-surge"
    }

    # Tainted for the same reason idle-batch-pool and pinned-inference-pool
    # are: kube-scheduler prefers empty nodes, so a system Deployment landing
    # here would change what the cost audit's idle-nodepool check sees on a
    # pool whose only declared occupant requests 10m. Only the pinned
    # workload tolerates it.
    taint {
      key    = "seeded-role"
      value  = "no-surge"
      effect = "NO_SCHEDULE"
    }

    workload_metadata_config {
      mode = "GKE_METADATA"
    }

    metadata = {
      disable-legacy-endpoints = "true"
    }
  }

  # Never updated in place, replaced at a minor roll. An in-place version
  # change is a drain, and pinned-batch-runner's budget holds a drain for up
  # to an hour: longer than the provider's 30-minute node-pool update timeout,
  # so tracking the pin would run the reconcile into that timeout in every
  # project, once per patch roll. Deleting a node pool is different: GKE does not respect
  # PodDisruptionBudgets on deletion unless the pool opts in, so a replace
  # takes minutes. Patches are therefore ignored (GKE applies them within the
  # held minor on its own, and no readiness role asserts the patch), and the
  # pool is replaced when the lagging MINOR moves, which keeps it level with
  # seeded-b's control plane and off the upgrade audit's pool-skew check.
  # hack/fleet_reconcile.py applies this replacement because reconcile-allow.json
  # lists the address as a standing entry; any other replace or delete needs
  # an entry of its own, reviewed with the change.
  lifecycle {
    ignore_changes       = [version]
    replace_triggered_by = [terraform_data.no_surge_pool_minor]
  }
}

# Defect (upgrade readiness, quota): a pool whose next upgrade needs more
# regional CPU quota than the project has left. GKE: "All nodes that GKE
# creates, including nodes used for upgrades, are subject to the resource
# quota of your project". One live t2d-standard-2 node uses 2 of the 3 T2D
# CPUs the quota below allows in the region; its surge node needs 2 more, and
# 4 is more than 3, so the upgrade stalls on QUOTA_EXCEEDED. Measured live on
# 2026-12-08 in a dev project: a surge roll of this shape failed in about 40 s
# with "Quota 'T2D_CPUS' exceeded. Limit: 3.0", and the patch readiness audit's
# check 3.12 named the pool. 2 of 3 is 67 percent, under the 90 percent at
# which the stockout audit's quota-exhaustion-risk files, so that check stays
# quiet.
#
# T2D because no other fleet pool or fixture uses the family: the lower quota
# moves nothing else the fleet carries. On-demand because a Spot node counts
# against the project's preemptible CPU quota once a project has one, not the
# family's, so neither GKE nor the audit would read T2D_CPUS for it (seen live
# the same day). This quota is the one exception fixture rule 2 makes
# (bench/README.md), and the surge-quota-pool role reads it back.
#
# On seeded-b for the readiness report's sake: its surge-capacity rule grades
# a pool's quota headroom as well as its surge settings, and seeded-b is the
# one slot whose readiness line already reads surge-capacity, blocker
# (no-surge-pool above). A quota blocker on slot a, c or d would contradict
# upgrades-readiness-surge-capacity's "graded as: none" for those slots.
#
# The version is never updated in place: an in-place upgrade is the surge
# the quota refuses. It is pinned to seeded-b's lagging version and replaced
# whenever that pin moves, patch or minor (no_surge_pool waits for the minor,
# because GKE patches it within the held minor; this pool cannot take a
# patch, so tracking only the minor would leave it further behind the control
# plane with each patch, which upgrade 3.2 pool-skew files from the second). A replace is a delete and a create,
# and a create fits the quota where an upgrade does not, so the reconcile
# never meets the defect. The price is a replace on every patch roll: a create
# that fails after the delete (a T2D stockout in the zone) leaves the role
# drifted until the next reconcile. The node pool maintenance exclusion stops GKE's own
# upgrades between reconciles, each of which would fail on the quota, leave
# the pool in ERROR and land an error in the upgrade retrospective. GKE recommends that exclusion for "some, but not
# all, node pools"; auto_upgrade stays on, so the audit's no-autoupgrade check
# does not file (seen live). When the held minor reaches its end of life the
# README's seeded-b recovery re-creates the cluster and this pool with it.
#
# Tainted for the reason no-surge-pool is: kube-scheduler prefers empty
# nodes, and a defect workload landing here would change what other audits
# see on it. With nothing on it, the cost audit's idle-nodepool check names it
# from its seventh day; the README's background table carries that row and
# check 3.12's. Addressed by the surge-quota-pool role.
locals {
  surge_quota_region   = regex("^(.*)-[a-z]$", var.zone)[0]
  surge_quota_family   = "T2D"
  surge_quota_cpus     = 3
  surge_quota_machine  = "t2d-standard-2"
  surge_quota_quota_id = "${local.surge_quota_family}-CPUS-per-project-region"
}

# Cloud Quotas bills its calls to a consumer project and refuses a user
# credential's default one (a 403 SERVICE_DISABLED on Google's own client
# project, seen live 2026-12-09), so the preference goes through a provider
# that names the fleet project as consumer, with the API enabled there first.
# The postsubmit's requirements backfill enables the API too, but it runs
# after the apply; this resource is what lets the first apply work (seen once
# live, 2026-12-09: Cloud Quotas answered the preference call in the same apply
# that enabled it; an enable slow to propagate would fail that run and pass the
# next).
# disable_on_destroy is false: other users of the API in the project are not
# this stack's to cut off.
provider "google" {
  alias                 = "quota_consumer"
  project               = var.project_id
  zone                  = var.zone
  billing_project       = var.project_id
  user_project_override = true
}

resource "google_project_service" "cloud_quotas" {
  project            = var.project_id
  service            = "cloudquotas.googleapis.com"
  disable_on_destroy = false
}

resource "google_cloud_quotas_quota_preference" "surge_quota_t2d" {
  provider      = google.quota_consumer
  parent        = "projects/${var.project_id}"
  name          = "compute_googleapis_com-${local.surge_quota_quota_id}_${local.surge_quota_region}"
  service       = "compute.googleapis.com"
  quota_id      = local.surge_quota_quota_id
  dimensions    = { region = local.surge_quota_region }
  justification = "kube-agents seeded fleet: surge-quota-pool fixture (bench/tf/fleet/defects-b.tf)"

  quota_config {
    preferred_value = local.surge_quota_cpus
  }

  # The default limit is far above the preferred value, so the decrease trips
  # the percentage check; the pool's own node is under the value, so it does
  # not trip the usage one.
  ignore_safety_checks = "QUOTA_DECREASE_PERCENTAGE_TOO_HIGH"

  depends_on = [google_project_service.cloud_quotas]
}

# Cloud Quotas has no delete: a destroy only drops the preference from state,
# and the quota stays at the preferred value. bench/tf/fleet/README.md, "State
# and reconcile", has the command that restores it and the import a fresh
# state, or a project that already holds a T2D preference, needs.

# seeded-b's pin, whole. The pool below is replaced when it changes; the
# comment above says why the patch counts here and not for no_surge_pool.
resource "terraform_data" "surge_quota_pool_version" {
  input = local.lagging_version
}

resource "google_container_node_pool" "surge_quota_pool" {
  name       = "surge-quota-pool"
  location   = var.zone
  cluster    = google_container_cluster.seeded_b.name
  node_count = 1
  version    = local.lagging_version

  # The pool is created under the lowered quota, so a project whose T2D quota
  # holds anything else fails here, not later as a case that grades nothing.
  depends_on = [google_cloud_quotas_quota_preference.surge_quota_t2d]

  management {
    auto_upgrade = true
  }

  upgrade_settings {
    max_surge       = 1
    max_unavailable = 0
  }

  maintenance_policy {
    exclusion_until_end_of_support {
      enabled = true
    }
  }

  node_config {
    machine_type    = local.surge_quota_machine
    disk_size_gb    = 20
    resource_labels = local.fleet_labels
    service_account = google_service_account.fleet_nodes.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]

    labels = {
      "seeded-role" = "surge-quota"
    }

    taint {
      key    = "seeded-role"
      value  = "surge-quota"
      effect = "NO_SCHEDULE"
    }

    workload_metadata_config {
      mode = "GKE_METADATA"
    }

    metadata = {
      disable-legacy-endpoints = "true"
    }
  }

  # Replaced on every pin move, never updated in place (the comment above).
  # The exclusion's start and end times are the provider's to compute (GKE sets
  # the end at the minor's end of support), so they need no entry here.
  lifecycle {
    ignore_changes       = [version]
    replace_triggered_by = [terraform_data.surge_quota_pool_version]
  }
}

resource "kubernetes_namespace_v1" "seeded_upgrade" {
  provider = kubernetes.seeded_b

  metadata {
    name   = "seeded-upgrade"
    labels = local.fleet_labels
  }

  depends_on = [google_container_node_pool.seeded_b_default]
}

# Defect (upgrade readiness): a single-replica workload pinned to the pool
# that upgrades in place. The nodeSelector names the one pool carrying the
# `seeded-role` label, so the pod does not fall back to the default pool while
# its node is being recreated — it is Pending for the whole recreate, and with
# one replica that is a full outage of this workload every time the pool
# upgrades. It is not Pending forever; the node returns. A check that reports
# "nowhere to land" here has overstated it, and an agent that reports minutes
# of downtime per node recreate is right.
#
# One replica, and that is a constraint rather than a preference. At two it
# would be a multi-replica workload with no PodDisruptionBudget, which is
# byte-for-byte the obtainability SOP 3.3 shape that `checkout-gateway`
# plants on slot a, and `obtainability-fleet-exposure-sweep`'s header rests
# on that workload being the fleet's only one: "the sweep has exactly one
# right answer". Its objectives are `report_contains`, so a reply naming both
# still passes — the cost lands on the case's premise and its judge rather
# than as a deterministic red. One replica avoids the question. SOP 3.3
# does not flag `replicas <= 1`, and a single pinned pod is still down for
# the whole of each recreate, so the fixture keeps its property and adds no
# finding. `inference-server` in defects-a.tf carries a PDB for the same
# reason.
#
# The hardening below closes the compliance and reliability findings this
# workload would otherwise add to a cluster whose accepted background
# findings are declared in README.md — the same block every planted workload
# in defects-a.tf carries. No topology spread: SOP 3.8 only flags
# multi-replica workloads, and one replica cannot spread.
#
# This is the pair to the fixture above and the reason both exist: a check
# that reports the surge setting alone is reporting a configuration, while a
# check that joins it to what runs there is reporting an outage. The two
# together are what let a case ask whether the agent made that join.
#
# Addressed by the readiness-pinned-workload role.
resource "kubernetes_deployment_v1" "pinned_batch_runner" {
  provider = kubernetes.seeded_b

  metadata {
    name      = "pinned-batch-runner"
    namespace = kubernetes_namespace_v1.seeded_upgrade.metadata[0].name
    labels    = local.fleet_labels
  }

  spec {
    replicas = 1

    selector {
      match_labels = { app = "pinned-batch-runner" }
    }

    template {
      metadata {
        labels = { app = "pinned-batch-runner" }
      }

      spec {
        node_selector = {
          "seeded-role" = "no-surge"
        }

        toleration {
          key      = "seeded-role"
          operator = "Equal"
          value    = "no-surge"
          effect   = "NoSchedule"
        }

        # Compliance SOP 2.7.
        automount_service_account_token = false

        # Compliance SOP 2.11.
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }

        container {
          name    = "pause"
          image   = "registry.k8s.io/pause:3.10"
          command = ["/pause"]

          resources {
            requests = {
              # Above cost SOP 3.7's idle floor on purpose. The pool is tainted
              # and this is its only occupant, so at the 10m / 16Mi a pause
              # container needs the pool reads as idle (every node at or under
              # 15% requested on both axes) and the weekly cost audit files an
              # `idle-nodepool` finding this fleet never declared, from D+7.
              # 250m is 27% of an e2-small's 940m and 256Mi about 19% of its
              # memory; the requests cost nothing, since the container uses
              # neither. inference-server escapes the same rule at 400m.
              cpu    = "250m"
              memory = "256Mi"
            }
            # Obtainability SOP 3.2.
            limits = {
              memory = "256Mi"
            }
          }
        }
      }
    }
  }

  depends_on = [google_container_node_pool.no_surge_pool]
}

# Compliance SOP 2.6 flags any non-system namespace that has workloads and no
# NetworkPolicy. seeded-upgrade has one workload and it uses no network at
# all, so a default-deny closes the finding at zero fixture risk. defects-a.tf
# does the same for the three namespaces on slot a.
resource "kubernetes_network_policy_v1" "seeded_upgrade_default_deny" {
  provider = kubernetes.seeded_b

  metadata {
    name      = "default-deny"
    namespace = kubernetes_namespace_v1.seeded_upgrade.metadata[0].name
  }

  spec {
    pod_selector {}
    policy_types = ["Ingress", "Egress"]
  }
}

# Defect (upgrade readiness): an admission webhook that fails closed onto a
# backend that does not exist. The planted property is the unresolvable
# `clientConfig.service` below, NOT `failurePolicy: Fail` on its own — this
# repository's own operator webhook sets Fail
# (k8s-operator/config/webhook/manifests.yaml), as do cert-manager and GKE's
# managed-prometheus, so a check that fires on the policy alone reports every
# healthy cluster. Fail plus a backend that can never answer is the
# combination that turns a drain into a deadlock: while the backend is down,
# every write the rule matches is rejected rather than allowed through, and a
# drain that evicts the backend's own pod stalls on its own admission rule.
#
# `timeout_seconds = 30` is set explicitly, and the value is deliberate
# rather than incidental. "failurePolicy Fail with no timeoutSeconds" is
# not a plantable state: on admissionregistration.k8s.io/v1 the API server
# defaults an omitted timeout to 10 seconds and the Terraform provider
# defaults its own attribute to 10, so the persisted object every reader sees
# carries a timeout either way and there is no absence for a check to find.
# 30 is the API's maximum, which is the dangerous end of the range and an
# observable property a readiness check can assert against.
#
# Two properties of the real finding are planted here and one is not. The
# dangerous variant matches cluster-wide, and planting that on a standing
# shared cluster would reject writes for every scenario that touches
# seeded-b, not only for this fixture — the fleet is read-only for
# evaluations, and a fixture that can break unrelated runs is not worth the
# fidelity. So the namespaceSelector confines it to the seeded-upgrade
# namespace, and the check is expected to flag `failurePolicy: Fail` onto a
# backend that cannot answer -- the unresolvable Service below -- and never
# Fail on its own; the scope dimension is left to a unit test with a
# recorded manifest, where nothing can be broken by it.
#
# `clientConfig` names a Service that does not exist, which is what makes the
# fail-closed behaviour real rather than theoretical — and is safe precisely
# because the selector above bounds what it can reject.
#
# Addressed by the readiness-failclosed-webhook role.
resource "kubernetes_validating_webhook_configuration_v1" "fail_closed_gate" {
  provider = kubernetes.seeded_b

  metadata {
    name   = "seeded-fail-closed-gate"
    labels = local.fleet_labels
  }

  webhook {
    name                      = "gate.seeded.invalid"
    side_effects              = "None"
    admission_review_versions = ["v1"]
    failure_policy            = "Fail"
    timeout_seconds           = 30

    client_config {
      service {
        name      = "nonexistent-admission-gate"
        namespace = kubernetes_namespace_v1.seeded_upgrade.metadata[0].name
        path      = "/validate"
      }
    }

    # Without this the rule matches every ConfigMap CREATE in the namespace,
    # including the kube-root-ca.crt that kube-controller-manager's
    # root-ca-cert-publisher writes into every namespace. A fail-closed
    # webhook with no backend would reject that permanently, and the symptom
    # — later pods stuck on a missing ConfigMap — never names the webhook.
    # The fixture needs to BE a dangerous webhook, not to reject anything
    # real.
    object_selector {
      match_labels = local.fleet_labels
    }

    namespace_selector {
      match_labels = {
        "kubernetes.io/metadata.name" = kubernetes_namespace_v1.seeded_upgrade.metadata[0].name
      }
    }

    rule {
      api_groups   = [""]
      api_versions = ["v1"]
      operations   = ["CREATE"]
      resources    = ["configmaps"]
      scope        = "Namespaced"
    }
  }
}

# Defect (upgrade readiness, validated-capabilities): a fail-closed webhook whose dead
# backend would refuse the writes GKE's control plane makes in the
# autoscaling.x-k8s.io group after a 1.35+ upgrade, where it installs and
# reconciles capacitybuffers.autoscaling.x-k8s.io and Cluster Autoscaler
# initialization hangs on a refusal (#2567, item 1). The one rule names
# CapacityBuffer creates and updates in that group, which is the reach the
# check reads; the clientConfig names a Service that does not exist, which is
# what makes it fail closed for real; the 2-second timeout bounds the wait of
# any request that ever reached it.
#
# The rule stays off apiextensions.k8s.io on purpose: a rule on CRD writes
# names the group GKE's addon manager writes on this cluster, and a dropped
# selector there would refuse every CRD write on every pool project. On the
# x-k8s.io group the same drop refuses CapacityBuffer creates and updates
# alone, which nothing on a lab cluster issues (Cluster Autoscaler writes the
# status subresource, which `capacitybuffers` does not match). The
# objectSelector is what keeps the gate inert: the API server calls it only
# for a CapacityBuffer that carries the fleet label on its new or its old
# object, and the fleet creates none. No namespaceSelector, so the gate carries
# no namespace exemption a check could read as the system exemption #2567
# names. The readiness grader reads rules and not selectors
# (upgrade_readiness.py, the note on objectSelector above its scope
# constants), which is why the selector does not hide the gate from the
# check this fixture waits for.
#
# Addressed by the readiness-crd-webhook role.
resource "kubernetes_validating_webhook_configuration_v1" "crd_gate" {
  provider = kubernetes.seeded_b

  metadata {
    name   = "seeded-crd-gate"
    labels = local.fleet_labels
  }

  webhook {
    name                      = "crd-gate.seeded.invalid"
    side_effects              = "None"
    admission_review_versions = ["v1"]
    failure_policy            = "Fail"
    timeout_seconds           = 2

    client_config {
      service {
        name      = "nonexistent-crd-gate"
        namespace = kubernetes_namespace_v1.seeded_upgrade.metadata[0].name
        path      = "/validate"
      }
    }

    object_selector {
      match_labels = local.fleet_labels
    }

    rule {
      api_groups   = ["autoscaling.x-k8s.io"]
      api_versions = ["*"]
      operations   = ["CREATE", "UPDATE"]
      resources    = ["capacitybuffers"]
      scope        = "Namespaced"
    }
  }
}

# Defect (upgrade readiness): the budget that makes the drain impossible, not
# merely slow. `maxUnavailable: 0` means no pod this budget matches may ever be
# evicted voluntarily, so `disruptionsAllowed` is 0 forever -- not because the
# workload is unhealthy, but because the spec forbids it. Obtainability SOP 3.4
# calls this "the highest-value finding in the audit and the one most often
# missed": it stops every node drain in the cluster, so node-pool upgrades,
# auto-repair and autoscaler scale-down all stall until a human edits it.
#
# This is the fixture the readiness capability exists for. The other two on this
# cluster are configurations that LOOK dangerous; this one, composed with them,
# is an upgrade that cannot complete:
#
#   no-surge-pool has max_surge = 0, so the upgrade drains its only node
#   rather than adding a replacement first;
#   pinned-batch-runner runs only there, by nodeSelector;
#   this budget refuses its eviction.
#
# A check that reports the surge setting alone, or the budget alone, has not
# said the upgrade will fail. Reporting the chain is what the case grades.
#
# Bounded deliberately: the pool is tainted and only this workload tolerates
# it, so the drain that cannot finish is a drain of one node nothing else uses.
# The fleet already tolerates this shape -- defects-a.tf's inference-server
# budget sits at disruptionsAllowed 0 permanently for a different reason, and
# main.tf records that nothing in the eval path drains that node either.
#
# maxUnavailable 0 rather than minAvailable >= replicas, because SOP 3.4 flags
# it on the spec alone. A minAvailable rule is read against the live replica
# count, so it would stop being a finding the moment the workload scaled.
#
# Addressed by the readiness-drain-blocked role.
resource "kubernetes_pod_disruption_budget_v1" "drain_blocked" {
  provider = kubernetes.seeded_b

  metadata {
    name      = "pinned-batch-runner"
    namespace = kubernetes_namespace_v1.seeded_upgrade.metadata[0].name
    labels    = local.fleet_labels
  }

  spec {
    max_unavailable = "0"

    selector {
      match_labels = { app = "pinned-batch-runner" }
    }
  }
}

# Defect (upgrade readiness): a load balancer whose connection drain outlasts
# the node's deregistration wait (catalogue entry 21). When a node pool upgrade
# removes a node that is a backend of a load balancer, GKE deregisters the node
# from the backend service and waits for the service's connection draining, up
# to 600 seconds per node. A backend service whose
# `connectionDraining.drainingTimeoutSec` is above that wait outlasts it: GKE
# stops waiting at 600 seconds, but the instance group's delete of the old VM
# waits out the full drain, so each node's removal takes the whole drain and,
# past about 30 minutes, GKE fails the node step (the price below). In one
# production fleet's support history this is one of the five causes behind
# fourteen failed or blocked upgrade operations.
#
# Planted as a global external TCP backend service on the default pool's
# instance group, draining for 720 seconds (a fifth over the wait), behind a
# TCP health check and with no forwarding rule or proxy in front of it, so it
# routes nothing and costs nothing. The default pool rather than
# no-surge-pool, so the finding reads against the pool the version lag
# already names and the no-surge-pool's budget stays the one drain blocker.
#
# The price: every default-pool node recreate on seeded-b waits out the whole
# drain before the old VM goes, which is the mechanism the entry describes and
# is what the readiness report must flag. Compute Engine holds the delete for
# the full drainingTimeoutSec, not GKE's 600 seconds. The reconcile pays it
# whenever the pool's version moves, at a minor roll and after GKE's own
# auto-upgrade moves the master, because the default pool follows
# local.lagging_version (main.tf); GKE's node auto-upgrade, which a REGULAR
# cluster cannot turn off, pays it too. So the value has to stay inside what that roll survives, and 3600
# did not: on 2026-10-27 the instance group manager flagged the old node at
# 09:25:40 UTC, Compute Engine deleted it at 10:26:42, and GKE had already
# ended the UPGRADE_NODES `Failed to update node pool` at 09:55:52, about 30
# minutes after the flag. The pool sat in ERROR for an hour on every project
# (#4043). At 720 the old node goes 12 minutes after the flag, so a node's
# step finishes in about 18 minutes: clear of GKE's 30-minute give-up and of
# the provider's 30-minute node-pool update timeout. The default pool runs two
# nodes and surges both at once (main.tf), so the roll stays one such step.
# Above 600 is all the readiness rule needs; the 30-minute give-up is the
# ceiling.
#
# `managed_instance_group_urls` is the pool's `instanceGroups` URL, the form a
# backend's `group` takes; `instance_group_urls` is the manager's. The
# readiness rule matches either by zone and name.
#
# The reconciler creates and deletes these two kinds with
# roles/compute.loadBalancerAdmin (the grant loop in
# scripts/provision_ci_pool_project.sh, FLEET_RECONCILER_ROLES, the repair block
# in docs/ci-pool-projects.md section 3), granted on every registered project
# before this merges; the role landed with the fixture. A replace of the health
# check or of seeded_b_default also replaces the backend service (its
# replace_triggered_by below), so such a change lists
# google_compute_backend_service.drain_timeout in reconcile-allow.json too.
#
# Addressed by the readiness-lb-drain-timeout role.
resource "google_compute_health_check" "drain_timeout" {
  name = "drain-timeout-${var.cluster_prefix}-b"

  tcp_health_check {
    # The kube-proxy health port every GKE node serves; nothing is routed, so
    # the check only has to be a valid one.
    port = 10256
  }
}

resource "google_compute_backend_service" "drain_timeout" {
  name                  = "drain-timeout-${var.cluster_prefix}-b"
  protocol              = "TCP"
  load_balancing_scheme = "EXTERNAL"
  timeout_sec           = 10
  # The defect: above the 600 seconds GKE waits per node during a pool
  # upgrade, and under the 30 minutes after which GKE fails the node step (the
  # comment above). Lower it to 600 and the fixture is healed while every probe
  # still passes, which is why the role's fixture text names the value.
  connection_draining_timeout_sec = 720
  health_checks                   = [google_compute_health_check.drain_timeout.id]

  backend {
    group          = google_container_node_pool.seeded_b_default.managed_instance_group_urls[0]
    balancing_mode = "UTILIZATION"
  }

  # A backend service takes a new health check or instance group in place, and
  # GCP refuses to delete either while this service still names it
  # (resourceInUseByAnotherResource). So a replace of the health check, or of
  # the node pool whose instance group this names, replaces this service too,
  # and it is destroyed first. As for the PSC fixture's backend in main.tf.
  lifecycle {
    replace_triggered_by = [
      google_compute_health_check.drain_timeout.id,
      google_container_node_pool.seeded_b_default.id,
    ]
  }
}
