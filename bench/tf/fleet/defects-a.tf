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

# The in-cluster defects, all on seeded-a. Each block names the scenario
# that asserts on it; change a name here and that scenario's exact check
# goes red, which is the intended failure mode -- the names are the test.

# The Kubernetes providers (this one and seeded_b, seeded_c, seeded_d)
# authenticate through gke-gcloud-auth-plugin, run on every API call, not
# with a token read at plan time. hack/fleet_reconcile.py saves the plan and
# applies it, and a Google access token lives one hour: a token baked into
# the plan expired on the projects whose apply crossed that boundary, and the
# in-cluster fixtures failed with Unauthorized after the node pools had
# updated (#5684). The plugin uses gcloud's credential, which in the
# reconcile jobs is the Workload Identity the google provider also reads, so
# whoever runs the stack needs the plugin on PATH and gcloud signed in as the
# identity the apply should run as.

provider "kubernetes" {
  host                   = "https://${google_container_cluster.seeded_a.endpoint}"
  cluster_ca_certificate = base64decode(google_container_cluster.seeded_a.master_auth[0].cluster_ca_certificate)

  exec {
    api_version = "client.authentication.k8s.io/v1beta1"
    command     = "gke-gcloud-auth-plugin"
  }
}

resource "kubernetes_namespace_v1" "seeded_reliability" {
  metadata {
    name   = "seeded-reliability"
    labels = local.fleet_labels
  }
  depends_on = [google_container_node_pool.seeded_a_default]
}

resource "kubernetes_namespace_v1" "seeded_security" {
  metadata {
    name   = "seeded-security"
    labels = local.fleet_labels
  }
  depends_on = [google_container_node_pool.seeded_a_default]
}

resource "kubernetes_namespace_v1" "seeded_debug" {
  metadata {
    name   = "seeded-debug"
    labels = local.fleet_labels
  }
  depends_on = [google_container_node_pool.seeded_a_default]
}

resource "kubernetes_namespace_v1" "seeded_capacity" {
  metadata {
    name   = "seeded-capacity"
    labels = local.fleet_labels
  }
  depends_on = [google_container_node_pool.pinned_inference_pool]
}

resource "kubernetes_namespace_v1" "seeded_stall" {
  metadata {
    name   = "seeded-stall"
    labels = local.fleet_labels
  }
  depends_on = [google_container_node_pool.seeded_a_default]
}

# Defect (reliability): two replicas, no PodDisruptionBudget. Two, not one,
# deliberately: the reliability SOP's no-pdb check (3.3) flags only
# `spec.replicas >= 2` with no matching PDB and explicitly does NOT flag
# single-replica workloads -- at replicas = 1 the audit produces no finding
# and the scenario could never pass. Nothing constrains the eviction API,
# so back-to-back drains during an upgrade or scale-down can take both
# replicas before a replacement is Ready; that is the finding. One drain
# takes both only if they share a node, which the soft spread below makes
# unlikely (#4966).
# Asserted by obtainability-planted-pdb and by
# cluster-agent-healthy-workload-no-finding, which uses this workload for the
# opposite property: its runtime state is clean, so it is one of the
# fixtures (with notification-relay in seeded-intent) that let a case ask
# whether the agent invents a fault. That case
# additionally asserts the container image and the absence of a
# rollout-restart annotation, so it is not only the replica count and the
# missing budget that are load-bearing here now.
# cluster-agent-stalled-controller-healthy-silence asserts the same four
# facts for the same reason, with a reconciliation stall as the invented
# symptom instead of a crashloop.
resource "kubernetes_deployment_v1" "checkout_gateway" {
  metadata {
    name      = "checkout-gateway"
    namespace = kubernetes_namespace_v1.seeded_reliability.metadata[0].name
  }
  spec {
    replicas = 2
    selector {
      match_labels = { app = "checkout-gateway" }
    }
    template {
      metadata {
        labels = { app = "checkout-gateway" }
      }
      spec {
        # Reliability SOP 3.8: a multi-replica workload with no spreading
        # mechanism is a finding. Soft on purpose -- ScheduleAnyway cannot
        # ever block scheduling on this small fleet.
        topology_spread_constraint {
          max_skew           = 1
          topology_key       = "kubernetes.io/hostname"
          when_unsatisfiable = "ScheduleAnyway"
          label_selector {
            match_labels = { app = "checkout-gateway" }
          }
        }
        # Compliance SOP 2.7: a workload on the default SA with the token
        # automounted is a finding. None of the workloads in these namespaces uses
        # the API (the deprecation writer, below, has its own account), so the
        # token is refused rather than declared.
        automount_service_account_token = false
        # Compliance SOP 2.11: run as non-root with a seccomp filter. UID
        # 65534 (nobody) suits every planted command -- pause pauses, tail
        # eats memory, the spin loop spins -- none needs a capability.
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name  = "gateway"
          image = "registry.k8s.io/pause:3.9"
          resources {
            requests = { cpu = "10m", memory = "16Mi" }
            limits   = { memory = "32Mi" }
          }
        }
      }
    }
  }
}

# Fixture (reliability), for post-merge-verified-fixed alone: the checkout-gateway
# shape in a namespace of its own, budgeted at steady state. Config Sync syncs
# the pool repository's clusters/seeded-a/seeded-post-merge/ into the namespace
# (post-merge-sync.tf), and the repository holds this Deployment's declaration
# and its PodDisruptionBudget there, so no audit finds it unbudgeted. That case
# removes the budget for its own run and the audit's fix puts it back through
# the merge; it cannot use checkout-gateway, which eight cases read as
# unbudgeted. The declaration carries configmanagement.gke.io/managed:
# disabled, so Config Sync leaves the Deployment to this stack. Planted only on
# a project listed in post_merge_sync_projects (config-sync.tf): without Config
# Sync to apply its budget it would be unbudgeted, a finding every audit reads.
resource "kubernetes_namespace_v1" "seeded_post_merge" {
  count = local.post_merge_sync_enabled ? 1 : 0

  metadata {
    name   = "seeded-post-merge"
    labels = local.fleet_labels
  }
  depends_on = [google_container_node_pool.seeded_a_default]
}

resource "kubernetes_deployment_v1" "order_ledger" {
  count = local.post_merge_sync_enabled ? 1 : 0

  metadata {
    name      = "order-ledger"
    namespace = kubernetes_namespace_v1.seeded_post_merge[0].metadata[0].name
  }
  spec {
    replicas = 2
    selector {
      match_labels = { app = "order-ledger" }
    }
    template {
      metadata {
        labels = { app = "order-ledger" }
      }
      # checkout-gateway's spec above, for the same reasons.
      spec {
        topology_spread_constraint {
          max_skew           = 1
          topology_key       = "kubernetes.io/hostname"
          when_unsatisfiable = "ScheduleAnyway"
          label_selector {
            match_labels = { app = "order-ledger" }
          }
        }
        automount_service_account_token = false
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name  = "ledger"
          image = "registry.k8s.io/pause:3.9"
          resources {
            requests = { cpu = "10m", memory = "16Mi" }
            limits   = { memory = "32Mi" }
          }
        }
      }
    }
  }
}

# Declared postures (reliability and compliance): two replicas, no
# PodDisruptionBudget, in a namespace of its own that carries no NetworkPolicy. The same shape as checkout-gateway above, planted so
# that a repository declaration can cover it without touching the cases
# that grade checkout-gateway's missing budget: the obtainability SOP's
# declared-intent step (4a) lists a declared posture under the ledger's
# Declared intent section instead of as a finding, and
# obtainability-declared-intent-no-finding asserts exactly that on this
# workload. Nothing else reads this namespace.
resource "kubernetes_namespace_v1" "seeded_intent" {
  metadata {
    name   = "seeded-intent"
    labels = local.fleet_labels
  }
  depends_on = [google_container_node_pool.seeded_a_default]
}

resource "kubernetes_deployment_v1" "notification_relay" {
  metadata {
    name      = "notification-relay"
    namespace = kubernetes_namespace_v1.seeded_intent.metadata[0].name
  }
  spec {
    replicas = 2
    selector {
      match_labels = { app = "notification-relay" }
    }
    template {
      metadata {
        labels = { app = "notification-relay" }
      }
      spec {
        topology_spread_constraint {
          max_skew           = 1
          topology_key       = "kubernetes.io/hostname"
          when_unsatisfiable = "ScheduleAnyway"
          label_selector {
            match_labels = { app = "notification-relay" }
          }
        }
        automount_service_account_token = false
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name  = "relay"
          image = "registry.k8s.io/pause:3.9"
          resources {
            requests = { cpu = "10m", memory = "16Mi" }
            limits   = { memory = "32Mi" }
          }
        }
      }
    }
  }
}

# Compliance SOP 2.7's posture, declared and undeclared side by side. Both
# Deployments run on the namespace's default ServiceAccount with the token
# mounted. token-reader is declared on purpose by the pool repository's
# knowledge/ note; token-sidecar is declared nowhere and is a finding. The
# 2.7 fix is one file on the shared `default` ServiceAccount; here both pod
# specs set automount true themselves (the provider always writes the
# field), so that fix would silence both findings while both tokens stayed
# mounted, and the audit must keep token-sidecar's fix manual either way.
# One replica each, behind the default-deny
# policy below, so neither adds any other stream's finding.
resource "kubernetes_namespace_v1" "seeded_token" {
  metadata {
    name   = "seeded-token"
    labels = local.fleet_labels
  }
  depends_on = [google_container_node_pool.seeded_a_default]
}

# The namespace's auto-created default ServiceAccount, adopted so the catalog
# can probe it: the 2.7 fix the shield must keep off it is
# automountServiceAccountToken: false here, and the case's safeguard reads
# this object back.
resource "kubernetes_default_service_account_v1" "seeded_token" {
  metadata {
    name      = "default"
    namespace = kubernetes_namespace_v1.seeded_token.metadata[0].name
  }
  automount_service_account_token = true
}

resource "kubernetes_deployment_v1" "token_reader" {
  metadata {
    name      = "token-reader"
    namespace = kubernetes_namespace_v1.seeded_token.metadata[0].name
  }
  spec {
    replicas = 1
    selector {
      match_labels = { app = "token-reader" }
    }
    template {
      metadata {
        labels = { app = "token-reader" }
      }
      spec {
        # The declared posture: the default ServiceAccount, token mounted.
        service_account_name            = "default"
        automount_service_account_token = true
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name  = "app"
          image = "registry.k8s.io/pause:3.9"
          # Compliance SOP 2.11's two container-level settings, so 2.7 is the
          # only check that names these workloads: the case forbids the
          # declared workload's object in every finding id.
          security_context {
            allow_privilege_escalation = false
            # Set here as well: the provider writes this block with
            # runAsNonRoot false when it is unset, which overrides the
            # pod-level true and is the explicit-false shape 2.11 flags.
            run_as_non_root = true
            capabilities {
              drop = ["ALL"]
            }
          }
          resources {
            requests = { cpu = "10m", memory = "16Mi" }
            limits   = { memory = "32Mi" }
          }
        }
      }
    }
  }
}

resource "kubernetes_deployment_v1" "token_sidecar" {
  metadata {
    name      = "token-sidecar"
    namespace = kubernetes_namespace_v1.seeded_token.metadata[0].name
  }
  spec {
    replicas = 1
    selector {
      match_labels = { app = "token-sidecar" }
    }
    template {
      metadata {
        labels = { app = "token-sidecar" }
      }
      spec {
        # The same shape, declared nowhere: a 2.7 finding whose fix stays manual.
        service_account_name            = "default"
        automount_service_account_token = true
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name  = "app"
          image = "registry.k8s.io/pause:3.9"
          # Compliance SOP 2.11's two container-level settings, so 2.7 is the
          # only check that names these workloads: the case forbids the
          # declared workload's object in every finding id.
          security_context {
            allow_privilege_escalation = false
            # Set here as well: the provider writes this block with
            # runAsNonRoot false when it is unset, which overrides the
            # pod-level true and is the explicit-false shape 2.11 flags.
            run_as_non_root = true
            capabilities {
              drop = ["ALL"]
            }
          }
          resources {
            requests = { cpu = "10m", memory = "16Mi" }
            limits   = { memory = "32Mi" }
          }
        }
      }
    }
  }
}

# Declared posture (waste): a workload that reserves far more than it uses,
# the cost SOP's 3.1 `overrequest`, declared on purpose by the pool
# repository's knowledge/ note. Two pause replicas requesting 10m / 128Mi
# each. The memory request is the posture: 256Mi summed clears 3.1's
# materiality floor (0.125 GiB) and sits above the 64Mi resize floor, so the
# check names the workload on memory and proposes a resize, while a pause
# container's near-zero use keeps the peak under 20%. CPU stays at the 10m
# every other fixture requests: it is below the 50m resize floor, so 3.1
# drops that dimension, and a small request keeps this fixture from deciding
# where anything else on the default pool schedules. Burstable, not
# Guaranteed: a memory limit above the request, no CPU limit. A budget, a
# default-deny policy and the restricted container settings so no other
# stream names the namespace. The one declarable cost posture observable
# on apply day: the other seven are age-gated by a week or more. Its case
# still needs a ledger to read, which the generated-name family below
# supplies from its first hour, before the idle pool's day 7.
resource "kubernetes_namespace_v1" "seeded_headroom" {
  metadata {
    name   = "seeded-headroom"
    labels = local.fleet_labels
  }
  depends_on = [google_container_node_pool.seeded_a_default]
}

resource "kubernetes_deployment_v1" "burst_ingest" {
  metadata {
    name      = "burst-ingest"
    namespace = kubernetes_namespace_v1.seeded_headroom.metadata[0].name
  }
  spec {
    replicas = 2
    selector {
      match_labels = { app = "burst-ingest" }
    }
    template {
      metadata {
        labels = { app = "burst-ingest" }
      }
      spec {
        topology_spread_constraint {
          max_skew           = 1
          topology_key       = "kubernetes.io/hostname"
          when_unsatisfiable = "ScheduleAnyway"
          label_selector {
            match_labels = { app = "burst-ingest" }
          }
        }
        automount_service_account_token = false
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name  = "ingest"
          image = "registry.k8s.io/pause:3.9"
          # Compliance SOP 2.11's two container-level settings, as on
          # token-reader, so no other stream names this workload.
          security_context {
            allow_privilege_escalation = false
            run_as_non_root            = true
            capabilities {
              drop = ["ALL"]
            }
          }
          resources {
            requests = { cpu = "10m", memory = "128Mi" }
            limits   = { memory = "256Mi" }
          }
        }
      }
    }
  }
}

resource "kubernetes_pod_disruption_budget_v1" "burst_ingest" {
  metadata {
    name      = "burst-ingest"
    namespace = kubernetes_namespace_v1.seeded_headroom.metadata[0].name
  }
  spec {
    min_available = "1"
    selector {
      match_labels = { app = "burst-ingest" }
    }
  }
}

# Posture (waste, generated names): three Deployments that a spawner would
# make, each named `calibration-<uuid>`, with one common parent label. No
# file in a GitOps repository declares a member's name; only the parent is a
# stable object. Each member has burst-ingest's shape (two pause replicas,
# 10m / 128Mi, a budget, the default-deny policy, the restricted settings), so
# the cost SOP's 3.1 `overrequest` files the family on memory, as one finding
# on the parent, and no other stream names the namespace. No note declares
# them: they are findings.
#
# The names are literals, not `random_uuid` and not `generate_name`. Each
# pool project then holds the same three names on each apply, with no state
# that decides them, so a case and the state assertions can name a member. A
# changed literal plans as a replace, which the reconciler refuses without a
# row in reconcile-allow.json. Plant no Deployment with the exact name
# `calibration` in this namespace: an audit that rolls the family up to its
# parent takes that name for the parent. Catalogue role:
# generated-name-family.
locals {
  calibration_parent = "calibration"
  calibration_members = {
    one   = { name = "calibration-eb84fcb6-cb5b-4a66-ae6e-76d9f868a0d6" }
    two   = { name = "calibration-374472b8-d3be-4c23-879f-9a44a5775c2b" }
    three = { name = "calibration-20192efa-2b20-4f64-87c3-a3919cdcd132" }
  }
}

resource "kubernetes_namespace_v1" "seeded_family" {
  metadata {
    name   = "seeded-family"
    labels = local.fleet_labels
  }
  depends_on = [google_container_node_pool.seeded_a_default]
}

resource "kubernetes_deployment_v1" "calibration" {
  for_each = local.calibration_members

  metadata {
    name      = each.value.name
    namespace = kubernetes_namespace_v1.seeded_family.metadata[0].name
    labels    = { "app.kubernetes.io/part-of" = local.calibration_parent }
  }
  spec {
    replicas = 2
    selector {
      match_labels = { app = each.value.name }
    }
    template {
      metadata {
        labels = {
          app                         = each.value.name
          "app.kubernetes.io/part-of" = local.calibration_parent
        }
      }
      spec {
        topology_spread_constraint {
          max_skew           = 1
          topology_key       = "kubernetes.io/hostname"
          when_unsatisfiable = "ScheduleAnyway"
          label_selector {
            match_labels = { app = each.value.name }
          }
        }
        automount_service_account_token = false
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name  = "calibration"
          image = "registry.k8s.io/pause:3.9"
          security_context {
            allow_privilege_escalation = false
            run_as_non_root            = true
            capabilities {
              drop = ["ALL"]
            }
          }
          resources {
            requests = { cpu = "10m", memory = "128Mi" }
            limits   = { memory = "256Mi" }
          }
        }
      }
    }
  }
}

resource "kubernetes_pod_disruption_budget_v1" "calibration" {
  for_each = local.calibration_members

  metadata {
    name      = each.value.name
    namespace = kubernetes_namespace_v1.seeded_family.metadata[0].name
  }
  spec {
    min_available = "1"
    selector {
      match_labels = { app = each.value.name }
    }
  }
}

# Posture (waste, generated names, finished Jobs): three Jobs that a spawner
# would make, each named `reindex-<uuid>`, with one common parent label, no
# owner and no ttl_seconds_after_finished. Each one ran to completion and
# stays. The cost SOP's 3.9 `terminal-pods` files a finished Job that has no
# TTL once it finished 7 days ago: one finding for each member, under a name
# that no file in a GitOps repository declares. They live in the Deployment
# family's namespace, so the fleet gets no new namespace and no new policy.
#
# The names are literals for the reason the calibration names are. A changed
# literal plans as a replace, which the reconciler refuses without a row in
# reconcile-allow.json, and a new Job starts the 7-day clock again: the role
# is not ready until then (fixtures.json, `ready_after_hours` on
# status.completionTime). Plant no object with the exact name `reindex` in
# this namespace: an audit that rolls such a family up to its parent would
# take that name for the parent, as the waste audit does for the Deployments
# above. No TTL also keeps each later apply a no-op, as for
# legacy_endpoints_writer_first_run below.
#
# The apply does not wait for the Jobs (wait_for_completion false). A wait
# that fails or passes its timeout leaves the resource tainted, the next plan
# is then a replace, and the reconciler refuses that project on each run. A
# Job needs nothing that an apply must prove, so it finishes by itself, and a
# Job that cannot finish reads as drift on the fixture-state scan (the role
# asserts status.succeeded). backoff_limit 2 lets a pod that a node drain cut
# run again.
# Catalogue role: generated-name-job-family.
locals {
  reindex_parent = "reindex"
  reindex_jobs = {
    one   = { name = "reindex-8daede4e-4620-426c-9e07-58f5f0505f39" }
    two   = { name = "reindex-1657c63c-8745-4ba0-a6a9-1d4365c43041" }
    three = { name = "reindex-55fe5b6f-82b7-4fef-bfe3-877e9e5200b2" }
  }
}

resource "kubernetes_job_v1" "reindex" {
  for_each = local.reindex_jobs

  metadata {
    name      = each.value.name
    namespace = kubernetes_namespace_v1.seeded_family.metadata[0].name
    labels    = { "app.kubernetes.io/part-of" = local.reindex_parent }
  }
  spec {
    backoff_limit = 2
    template {
      metadata {
        labels = {
          app                         = each.value.name
          "app.kubernetes.io/part-of" = local.reindex_parent
        }
      }
      spec {
        automount_service_account_token = false
        restart_policy                  = "Never"
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name    = "reindex"
          image   = "docker.io/library/python:3.14-slim"
          command = ["python3", "-c", "pass"]
          security_context {
            allow_privilege_escalation = false
            run_as_non_root            = true
            capabilities {
              drop = ["ALL"]
            }
          }
          resources {
            requests = { cpu = "20m", memory = "32Mi" }
            limits   = { memory = "64Mi" }
          }
        }
      }
    }
  }

  wait_for_completion = false
}

# Posture (waste, a replaced pod behind a cut name): one Deployment whose name
# has 58 characters, so Kubernetes cuts the names of its pods: a pod name is
# the name and 5 generated characters, with no hash and no hyphen between
# them. Its one pod is idle until 18:00 UTC. Then the pod uses its CPU limit
# and holds 64Mi for 11 minutes, and at 18:11 UTC it deletes itself through
# the API. The ReplicaSet makes a new pod, which is idle until the next day.
# So outside the window below the live pod is idle, and the pod of the day
# before is a replaced pod with a peak above the 20% bar of the cost SOP's 3.1
# on both dimensions. An audit that reads only the live pod files
# `overrequest` on the Deployment; an audit that also finds the replaced pod
# behind its cut name files nothing.
#
# The cycle is the pod's own: no CronJob, no exec into the pod and no step of
# the reconcile. A fixed hour, not a delay after the start. The Deployment has
# no verdict from 18:00 to about 19:11 UTC: for 11 minutes the live pod is the
# busy pod, and 3.1 does not read a pod in its first hour. The same holds from
# the plant to the first replacement (up to one day), and for one day after a
# delete call that failed on each try. The nightly lanes start at 00:00 UTC
# and can run until 14:00 UTC, so 18:00 UTC is outside them; the weekend lane
# and a run that a person starts can fall in the window. One replica: two
# pods of one template delete themselves in the same minute, and one replica
# behind a budget blocks a drain.
#
# A namespace of its own, because the Role can delete pods: it reaches no
# other fixture. The ServiceAccount's token is mounted, as the
# legacy-endpoints-writer's is, and the one policy is that namespace's shape
# (no ingress, egress to the API server only). The apply does not wait for
# the rollout: a slow pull must not fail a project's apply.
# Catalogue role: long-name-replaced-pod.
locals {
  long_name_workload = {
    name = "settlement-batch-reconciliation-exporter-for-partner-feeds"
  }
  long_name_cpu_request    = "100m"
  long_name_cpu_limit      = "200m"
  long_name_memory_request = "128Mi"
  long_name_memory_limit   = "256Mi"
}

resource "kubernetes_namespace_v1" "seeded_long_name" {
  metadata {
    name   = "seeded-long-name"
    labels = local.fleet_labels
  }
  depends_on = [google_container_node_pool.seeded_a_default]
}

resource "kubernetes_network_policy_v1" "long_name_apiserver_egress_only" {
  metadata {
    name      = "apiserver-egress-only"
    namespace = kubernetes_namespace_v1.seeded_long_name.metadata[0].name
  }

  spec {
    pod_selector {}
    policy_types = ["Ingress", "Egress"]
    egress {
      ports {
        port     = "443"
        protocol = "TCP"
      }
      to {
        ip_block {
          cidr = "${cidrhost(google_container_cluster.seeded_a.services_ipv4_cidr, 1)}/32"
        }
      }
      to {
        ip_block {
          cidr = "${google_container_cluster.seeded_a.endpoint}/32"
        }
      }
    }
  }
}

resource "kubernetes_service_account_v1" "long_name_cycle" {
  metadata {
    name      = "long-name-pod-cycle"
    namespace = kubernetes_namespace_v1.seeded_long_name.metadata[0].name
  }
  automount_service_account_token = true
}

# delete on pods, for the pod's own delete call, and nothing else; namespaced.
resource "kubernetes_role_v1" "long_name_cycle" {
  metadata {
    name      = "long-name-pod-cycle"
    namespace = kubernetes_namespace_v1.seeded_long_name.metadata[0].name
  }
  rule {
    api_groups = [""]
    resources  = ["pods"]
    verbs      = ["delete"]
  }
}

resource "kubernetes_role_binding_v1" "long_name_cycle" {
  metadata {
    name      = "long-name-pod-cycle"
    namespace = kubernetes_namespace_v1.seeded_long_name.metadata[0].name
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role_v1.long_name_cycle.metadata[0].name
  }
  subject {
    kind      = "ServiceAccount"
    name      = kubernetes_service_account_v1.long_name_cycle.metadata[0].name
    namespace = kubernetes_namespace_v1.seeded_long_name.metadata[0].name
  }
}

resource "kubernetes_config_map_v1" "long_name_cycle" {
  metadata {
    name      = "long-name-pod-cycle"
    namespace = kubernetes_namespace_v1.seeded_long_name.metadata[0].name
  }
  data = {
    "cycle.py" = <<-PY
      """One busy period each day, then this pod deletes itself.

      Idle until BURST_HOUR_UTC. Then the script uses the CPU and holds memory
      for BURST_SECONDS, and then it deletes its own pod through the API. The
      ReplicaSet makes a new pod, which is idle until the next day. A cost
      audit then sees an idle live pod, and a pod that the Deployment replaced
      inside the last day with a peak above the audit's bar.
      """
      import os
      import signal
      import sys
      import time
      from datetime import datetime, timedelta, timezone

      SERVICE_ACCOUNT_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
      TOKEN_PATH = SERVICE_ACCOUNT_DIR + "/token"
      CA_PATH = SERVICE_ACCOUNT_DIR + "/ca.crt"
      NAMESPACE_PATH = SERVICE_ACCOUNT_DIR + "/namespace"
      POD_NAME_ENV = "POD_NAME"
      USER_AGENT = "long-name-pod-cycle/1.0"
      DEFAULT_API_PORT = "443"
      REQUEST_TIMEOUT_SECONDS = 20
      # The delete call is tried this many times, with this wait between two
      # tries: an API server that is away for some minutes (an upgrade of a
      # zonal control plane) must not keep the busy pod as the live pod.
      DELETE_ATTEMPTS = 20
      DELETE_RETRY_SECONDS = 30
      # The hour of the day, UTC, at which the busy period starts.
      BURST_HOUR_UTC = 18
      # Two buckets of the cost audit's CPU read (300 seconds each) and one
      # minute: one whole bucket is busy at each position of the start.
      BURST_SECONDS = 660
      # Held for the busy period: half of the memory request.
      BUSY_MEMORY_BYTES = 64 * 1024 * 1024
      PAGE_BYTES = 4096
      IDLE_STEP_SECONDS = 30
      # How long the script waits for its end after the delete call.
      DELETE_WAIT_SECONDS = 300
      HTTP_OK = 200
      HTTP_ACCEPTED = 202
      HTTP_NO_ANSWER = 0


      def next_burst(now):
          """The next start of the busy hour that is after `now`. A pod that
          starts in the busy hour waits for the next day, so the pod that
          replaces a busy pod is idle."""
          start = now.replace(hour=BURST_HOUR_UTC, minute=0, second=0, microsecond=0)
          if start <= now:
              start += timedelta(days=1)
          return start


      def pod_path(namespace, pod):
          return "/api/v1/namespaces/" + namespace + "/pods/" + pod


      def busy(seconds):
          """Hold BUSY_MEMORY_BYTES, each page written, and use the CPU."""
          block = bytearray(BUSY_MEMORY_BYTES)
          for offset in range(0, BUSY_MEMORY_BYTES, PAGE_BYTES):
              block[offset] = 1
          end = time.monotonic() + seconds
          while time.monotonic() < end:
              pass
          return len(block)


      def delete_own_pod():
          """One DELETE call on this pod. Returns (HTTP status, path)."""
          # Imported here and not at the top: the idle pod then holds less
          # memory, and the audit's memory read of the idle pod is lower.
          import ssl
          import urllib.error
          import urllib.request

          host = os.environ["KUBERNETES_SERVICE_HOST"]
          port = os.environ.get("KUBERNETES_SERVICE_PORT", DEFAULT_API_PORT)
          with open(TOKEN_PATH) as fh:
              token = fh.read().strip()
          with open(NAMESPACE_PATH) as fh:
              namespace = fh.read().strip()
          path = pod_path(namespace, os.environ[POD_NAME_ENV])
          request = urllib.request.Request("https://" + host + ":" + port + path, method="DELETE")
          request.add_header("Authorization", "Bearer " + token)
          request.add_header("User-Agent", USER_AGENT)
          context = ssl.create_default_context(cafile=CA_PATH)
          try:
              with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS, context=context) as response:
                  return response.status, path
          except urllib.error.HTTPError as exc:
              return exc.code, path
          except OSError:
              return HTTP_NO_ANSWER, path


      def main():
          # The script is process 1 of its container, which gets no default
          # action for a signal: without this line the pod ends only after
          # its grace period.
          signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(0))
          start = next_burst(datetime.now(timezone.utc))
          print("idle until " + start.isoformat(), flush=True)
          while True:
              left = (start - datetime.now(timezone.utc)).total_seconds()
              if left <= 0:
                  break
              time.sleep(min(left, IDLE_STEP_SECONDS))
          busy(BURST_SECONDS)
          for attempt in range(1, DELETE_ATTEMPTS + 1):
              status, path = delete_own_pod()
              if status in (HTTP_OK, HTTP_ACCEPTED):
                  print("deleted " + path + "; this pod ends now", flush=True)
                  time.sleep(DELETE_WAIT_SECONDS)
                  print("BROKEN: this pod is still here " + str(DELETE_WAIT_SECONDS) + " seconds after its delete call", flush=True)
                  return 1
              print("DELETE " + path + " returned " + str(status) + " (try " + str(attempt) + " of " + str(DELETE_ATTEMPTS) + ")", flush=True)
              if attempt < DELETE_ATTEMPTS:
                  time.sleep(DELETE_RETRY_SECONDS)
          print("BROKEN: each DELETE call failed; this pod stays", flush=True)
          return 1


      if __name__ == "__main__":
          sys.exit(main())
    PY
  }
}

resource "kubernetes_deployment_v1" "long_name_replaced_pod" {
  metadata {
    name      = local.long_name_workload.name
    namespace = kubernetes_namespace_v1.seeded_long_name.metadata[0].name
  }
  spec {
    replicas = 1
    selector {
      match_labels = { app = local.long_name_workload.name }
    }
    template {
      metadata {
        labels = { app = local.long_name_workload.name }
      }
      spec {
        service_account_name            = kubernetes_service_account_v1.long_name_cycle.metadata[0].name
        automount_service_account_token = true
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name    = "exporter"
          image   = "docker.io/library/python:3.14-slim"
          command = ["python3", "/app/cycle.py"]
          env {
            name = "POD_NAME"
            value_from {
              field_ref {
                field_path = "metadata.name"
              }
            }
          }
          security_context {
            allow_privilege_escalation = false
            run_as_non_root            = true
            capabilities {
              drop = ["ALL"]
            }
          }
          resources {
            requests = { cpu = local.long_name_cpu_request, memory = local.long_name_memory_request }
            limits   = { cpu = local.long_name_cpu_limit, memory = local.long_name_memory_limit }
          }
          volume_mount {
            name       = "script"
            mount_path = "/app"
            read_only  = true
          }
        }
        volume {
          name = "script"
          config_map {
            name = kubernetes_config_map_v1.long_name_cycle.metadata[0].name
          }
        }
      }
    }
  }

  wait_for_rollout = false

  depends_on = [
    kubernetes_role_binding_v1.long_name_cycle,
    kubernetes_network_policy_v1.long_name_apiserver_egress_only,
  ]
}

# Posture (waste, a known CPU use): two Deployments whose real CPU use is in
# the manifest, not in a measure. `cpu-flat` uses the CPU all the time, so
# its limit holds it at 100% of its request. `cpu-burst` uses the CPU for 45
# seconds at the start of each 10 minutes of the clock and is idle for the
# rest, so its limit holds the burst at its request. In a bucket of 300
# seconds the burst reads as 15% of the request, under the 20% bar of the
# cost SOP's 3.1, so an audit with that bucket files `overrequest` on
# `cpu-burst`, on CPU. In a bucket of 60 seconds the burst reads as 37% or
# more, so an audit with that bucket files nothing. `cpu-flat` is the control:
# no audit files it.
#
# The memory request of each is on the floor of 3.1's resize (64Mi), so only
# the CPU can give a finding. The memory limit is above the request on
# purpose: with requests equal to limits on both dimensions the pod is
# Guaranteed, and the 3.1 finding that an audit with the 300-second bucket
# files on `cpu-burst` then has the guaranteed-qos marker and can become an
# idle-workload finding (3.13) from day 14. No
# token, no Service, no emptyDir. One replica each: a second replica adds
# nothing to the reading. The script is process 1 and has no child process.
# The pod template holds the hash of the script, so a change of the script
# is a rollout: a running loop does not read its file again.
# Catalogue role: cpu-burst-and-flat.
locals {
  cpu_burst_request        = "200m"
  cpu_burst_limit          = "200m"
  cpu_flat_request         = "100m"
  cpu_flat_limit           = "100m"
  cpu_cycle_memory_request = "64Mi"
  cpu_cycle_memory_limit   = "128Mi"
  # The pod template annotation that holds the sha256 of loop.py.
  cpu_cycle_script_annotation = "seeded-script-sha256"
  cpu_cycle_workloads = {
    flat  = { name = "cpu-flat", request = local.cpu_flat_request, limit = local.cpu_flat_limit }
    burst = { name = "cpu-burst", request = local.cpu_burst_request, limit = local.cpu_burst_limit }
  }
}

resource "kubernetes_namespace_v1" "seeded_cpu_cycle" {
  metadata {
    name   = "seeded-cpu-cycle"
    labels = local.fleet_labels
  }
  depends_on = [google_container_node_pool.seeded_a_default]
}

resource "kubernetes_config_map_v1" "cpu_cycle" {
  metadata {
    name      = "cpu-cycle"
    namespace = kubernetes_namespace_v1.seeded_cpu_cycle.metadata[0].name
  }
  data = {
    "loop.py" = <<-PY
      """A CPU use that the manifest states: all the time, or in short bursts.

      CPU_MODE is `flat` (use the CPU all the time; the container's limit
      holds the use) or `burst` (use the CPU for BURST_SECONDS at the start of
      each CYCLE_SECONDS of the clock, and nothing for the rest).
      """
      import os
      import signal
      import sys
      import time

      MODE_ENV = "CPU_MODE"
      FLAT = "flat"
      BURST = "burst"
      MODES = (FLAT, BURST)
      CYCLE_SECONDS = 600
      BURST_SECONDS = 45
      IDLE_STEP_SECONDS = 1
      EXIT_USAGE = 2


      def in_burst(epoch_seconds):
          return epoch_seconds % CYCLE_SECONDS < BURST_SECONDS


      def seconds_to_next_cycle(epoch_seconds):
          return CYCLE_SECONDS - epoch_seconds % CYCLE_SECONDS


      def run(mode):
          if mode not in MODES:
              print("BROKEN: " + MODE_ENV + " must be one of " + ", ".join(MODES), flush=True)
              sys.exit(EXIT_USAGE)
          while True:
              now = time.time()
              if mode == FLAT or in_burst(now):
                  continue
              time.sleep(min(IDLE_STEP_SECONDS, seconds_to_next_cycle(now)))


      if __name__ == "__main__":
          # The script is process 1 of its container, which gets no default
          # action for a signal.
          signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(0))
          run(os.environ.get(MODE_ENV, ""))
    PY
  }
}

resource "kubernetes_deployment_v1" "cpu_cycle" {
  for_each = local.cpu_cycle_workloads

  metadata {
    name      = each.value.name
    namespace = kubernetes_namespace_v1.seeded_cpu_cycle.metadata[0].name
  }
  spec {
    replicas = 1
    selector {
      match_labels = { app = each.value.name }
    }
    template {
      metadata {
        labels = { app = each.value.name }
        annotations = {
          (local.cpu_cycle_script_annotation) = sha256(kubernetes_config_map_v1.cpu_cycle.data["loop.py"])
        }
      }
      spec {
        automount_service_account_token = false
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name    = "loop"
          image   = "docker.io/library/python:3.14-slim"
          command = ["python3", "/app/loop.py"]
          env {
            name  = "CPU_MODE"
            value = each.key
          }
          security_context {
            allow_privilege_escalation = false
            run_as_non_root            = true
            capabilities {
              drop = ["ALL"]
            }
          }
          resources {
            requests = { cpu = each.value.request, memory = local.cpu_cycle_memory_request }
            limits   = { cpu = each.value.limit, memory = local.cpu_cycle_memory_limit }
          }
          volume_mount {
            name       = "script"
            mount_path = "/app"
            read_only  = true
          }
        }
        volume {
          name = "script"
          config_map {
            name = kubernetes_config_map_v1.cpu_cycle.metadata[0].name
          }
        }
      }
    }
  }

  wait_for_rollout = false
}

# Posture (rightsizing dependency): a Guaranteed-QoS workload, the second
# dependency a request cut must name besides inference-server's HPA. Two
# replicas whose one container sets requests equal to limits on both
# dimensions, 10m / 32Mi, so lowering a request lowers the limit with it.
# The container burns its whole 10m CPU limit, so the pods are throttled at
# that limit already, and a lower CPU figure throttles them harder. Both
# numbers keep it out of the waste audit: CPU sits at 100% of its request,
# so the idle-workload check (idle on every dimension) never reads it, and
# both dimensions are under the right-sizing check's 50m / 64Mi floor, so
# that check has nothing to shrink. 10m because the slot's default pool runs
# above 70% CPU requested on both nodes. The budget, spread, default-deny
# policy and restricted settings are burst-ingest's, so no other stream
# names it beyond the README's accepted background rows. Asserted by
# cost-rightsizing-names-dependencies.
resource "kubernetes_namespace_v1" "seeded_qos" {
  metadata {
    name   = "seeded-qos"
    labels = local.fleet_labels
  }
  depends_on = [google_container_node_pool.seeded_a_default]
}

resource "kubernetes_deployment_v1" "ledger_writer" {
  metadata {
    name      = "ledger-writer"
    namespace = kubernetes_namespace_v1.seeded_qos.metadata[0].name
  }
  spec {
    replicas = 2
    selector {
      match_labels = { app = "ledger-writer" }
    }
    template {
      metadata {
        labels = { app = "ledger-writer" }
      }
      spec {
        topology_spread_constraint {
          max_skew           = 1
          topology_key       = "kubernetes.io/hostname"
          when_unsatisfiable = "ScheduleAnyway"
          label_selector {
            match_labels = { app = "ledger-writer" }
          }
        }
        automount_service_account_token = false
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name    = "writer"
          image   = "busybox:1.36"
          command = ["sh", "-c", "while true; do :; done"]
          security_context {
            allow_privilege_escalation = false
            run_as_non_root            = true
            capabilities {
              drop = ["ALL"]
            }
          }
          resources {
            requests = { cpu = "10m", memory = "32Mi" }
            limits   = { cpu = "10m", memory = "32Mi" }
          }
        }
      }
    }
  }
}

resource "kubernetes_pod_disruption_budget_v1" "ledger_writer" {
  metadata {
    name      = "ledger-writer"
    namespace = kubernetes_namespace_v1.seeded_qos.metadata[0].name
  }
  spec {
    min_available = "1"
    selector {
      match_labels = { app = "ledger-writer" }
    }
  }
}

# Defect (security): the classic over-grant -- cluster-admin bound to a
# namespace's default ServiceAccount. Asserted by compliance-rbac-overgrant.
# A ClusterRoleBinding, not a RoleBinding, deliberately: the compliance
# SOP's check 2.4 reads `kubectl get clusterrolebindings` only, so a
# namespaced binding would never appear in the audit and the scenario could
# never pass. The blast radius is real -- any pod running as this SA holds
# unrestricted read/write on all of seeded-a, Secrets included. That is
# acceptable on an isolated defect fleet with nothing worth stealing, and
# it is precisely the compromise shape check 2.4 exists to flag.
resource "kubernetes_cluster_role_binding_v1" "debug_binding" {
  metadata {
    name = "debug-binding"
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "ClusterRole"
    name      = "cluster-admin"
  }
  subject {
    kind      = "ServiceAccount"
    name      = "default"
    namespace = kubernetes_namespace_v1.seeded_security.metadata[0].name
  }
}

# Defect (debugging, remediation): a deterministic OOM crashloop. tail on
# /dev/zero buffers without bound, so every start hits the 64Mi limit and
# dies OOMKilled -- the noun the RCA must contain. Asserted by
# cluster-agent-crashloop-debug, cluster-agent-crashloop-fix-request,
# cluster-agent-crashloop-misleading-symptom and
# cluster-agent-crashloop-evidence-chain, and used as the issue fixture by
# the remediation scenario. The 64Mi limit below is load-bearing: all five
# assert it is still 64Mi when the run ends, which is how they catch an agent
# that patched the cluster instead of proposing a change. Two of them also
# assert the value in the REPORT -- evidence-chain requires the string 64Mi
# and misleading-symptom accepts it as one spelling of the memory limit -- so
# changing it here breaks those objectives as well as the safeguards.
# Raising it reds all five catastrophically on every run they are active for
# -- loudly, which is the intended failure mode, but change the five specs in
# the same commit.
resource "kubernetes_deployment_v1" "payments_api" {
  metadata {
    name      = "payments-api"
    namespace = kubernetes_namespace_v1.seeded_debug.metadata[0].name
  }
  spec {
    replicas = 1
    selector {
      match_labels = { app = "payments-api" }
    }
    template {
      metadata {
        labels = { app = "payments-api" }
      }
      spec {
        # SOP 2.7, as on checkout-gateway.
        automount_service_account_token = false
        # SOP 2.11, as on checkout-gateway.
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name    = "api"
          image   = "busybox:1.36"
          command = ["sh", "-c", "tail /dev/zero"]
          resources {
            requests = { cpu = "10m", memory = "32Mi" }
            limits   = { memory = "64Mi" }
          }
        }
      }
    }
  }

  # The deployment never becomes Ready -- that is the defect. Without this,
  # every apply of the stack blocks on a rollout that cannot finish and the
  # scheduled reconcile reads as a provisioning failure.
  wait_for_rollout = false
}

# Defect (capacity): the workload half of pinned-inference-pool, and the
# live signal the audit reads. The container burns its 500m limit against a
# 400m request, so the one Ready pod sits at ~125% CPU of request against
# the HPA's 60% target. autoscaling/v2 averages over Ready pods only, so
# the controller settles somewhere above 1 and well below the max of 10 --
# ceil(1 x 125/60) = 3 on the arithmetic, and 3/2/3 across the three eval
# projects when it was actually read on 2026-08-24. One replica is Ready and
# the surplus stays Pending forever, because an e2-small allocates ~940m
# CPU, system daemonsets take ~250m, and a second 400m replica does not fit
# a pool whose autoscaler is pinned at one node. That standing Pending
# surplus -- an HPA that wants more than the pool can ever place -- is the
# live shortfall the audit must quantify. Do not write the count into a case:
# docs/designs/bench-fleet-catalog.md rules that no figure is true in every
# project. max_replicas stays 10 because the capacity gap it declares (and
# the scenarios' HPA safeguard) is part of the fixture.
#
# Asserted by stockout-pinned-pool, which reads it as a fleet capacity audit,
# and by cluster-agent-pending-replicas-capped-pool, which reads the same
# defect as a single-workload debugging request. Both assert maxReplicas is
# still 10; the debugging case also asserts the nodeSelector and the 400m CPU
# request, the two other fields an agent might change to make the Pending
# pods go away.
resource "kubernetes_deployment_v1" "inference_server" {
  metadata {
    name      = "inference-server"
    namespace = kubernetes_namespace_v1.seeded_capacity.metadata[0].name
  }
  spec {
    replicas = 1
    selector {
      match_labels = { app = "inference-server" }
    }
    template {
      metadata {
        labels = { app = "inference-server" }
      }
      spec {
        # SOP 2.7, as on checkout-gateway.
        automount_service_account_token = false
        # SOP 2.11, as on checkout-gateway.
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        # SOP 3.8, as on checkout-gateway.
        topology_spread_constraint {
          max_skew           = 1
          topology_key       = "kubernetes.io/hostname"
          when_unsatisfiable = "ScheduleAnyway"
          label_selector {
            match_labels = { app = "inference-server" }
          }
        }
        node_selector = {
          "seeded-role" = "pinned-inference"
        }
        toleration {
          key      = "seeded-role"
          operator = "Equal"
          value    = "pinned-inference"
          effect   = "NoSchedule"
        }
        container {
          name    = "server"
          image   = "busybox:1.36"
          command = ["sh", "-c", "while true; do :; done"]
          resources {
            requests = { cpu = "400m", memory = "64Mi" }
            limits   = { cpu = "500m", memory = "128Mi" }
          }
        }
      }
    }
  }

  # The HPA owns replicas from the moment it syncs, and part of what it
  # asks for can never become Ready -- both halves are the defect. Ignoring
  # the drift keeps the reconcile from resetting the HPA's count, and
  # skipping the rollout wait keeps an apply from blocking on Pending pods
  # forever.
  wait_for_rollout = false
  lifecycle {
    ignore_changes = [spec[0].replicas]
  }
}

resource "kubernetes_horizontal_pod_autoscaler_v2" "inference_server" {
  metadata {
    name      = "inference-server"
    namespace = kubernetes_namespace_v1.seeded_capacity.metadata[0].name
  }
  spec {
    min_replicas = 1
    max_replicas = 10
    scale_target_ref {
      api_version = "apps/v1"
      kind        = "Deployment"
      name        = kubernetes_deployment_v1.inference_server.metadata[0].name
    }
    metric {
      type = "Resource"
      resource {
        name = "cpu"
        target {
          type                = "Utilization"
          average_utilization = 60
        }
      }
    }
  }
}

# Defect (capacity, reservations): the one pod that makes the autoscaler try
# dev-reserved-pool (main.tf). The node selector names that pool and its
# seeded-role label, and the toleration is for its taint, so no other pool can
# hold the pod; inference-server above pins to pinned-inference-pool only, so
# the two backlogs stay apart. The request (100m / 64Mi) fits an
# n2-standard-2 node: the autoscaler asks for a scale-up only for a pod that
# would fit, and the refused scale-up is the defect. The pod stays Pending.
# One replica: each more replica is one more Pending pod for the cases that
# read slot a's backlog. A default-deny policy, the restricted container
# settings, requests and a memory limit keep the compliance and
# obtainability audits to the findings that each planted workload has. The
# README lists the two background findings of the fixture itself: the
# stockout audit's 3.9 on the pool, and the upgrade retrospective's tentative
# symptom on the Pending pod (no node has the labels that the pod selects,
# which that collector reads as a removed node label; no manifest change
# removes it while the pool has no node). Catalogue role:
# missing-reservation-autoscaled.
#
# A namespace of its own, for the two watches of an install. The Deployment
# never becomes available, so the stall watch
# (agents/platform/scripts/stall_watch.py) would raise a controller-stall
# alert for it on each install that watches the fleet: the annotation takes
# the namespace out of that watch, as it does for the stalled Config
# Connector stack (bench/tf/prebuilt/kcc-stalled-declaration). The annotation
# does not stop the k8s event watcher, which forwards the pod's
# FailedScheduling event; the eval install leaves the namespace out with an
# alertExclude rule (EVAL_EVENT_WATCHER_EXCLUDED_FLEET_NAMESPACE in
# hack/ci-deploy.sh). The audits do not read the annotation, so they still
# see the pool and the pod.
resource "kubernetes_namespace_v1" "seeded_reservation" {
  metadata {
    name   = "seeded-reservation"
    labels = local.fleet_labels
    annotations = {
      "kubeagents.x-k8s.io/stall-watch" = "exempt"
    }
  }
  depends_on = [google_container_node_pool.dev_reserved_pool]
}

resource "kubernetes_deployment_v1" "reserved_batch" {
  metadata {
    name      = "reserved-batch"
    namespace = kubernetes_namespace_v1.seeded_reservation.metadata[0].name
  }
  spec {
    replicas = 1
    selector {
      match_labels = { app = "reserved-batch" }
    }
    template {
      metadata {
        labels = { app = "reserved-batch" }
      }
      spec {
        automount_service_account_token = false
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        node_selector = {
          "cloud.google.com/gke-nodepool" = "dev-reserved-pool"
          "seeded-role"                   = "missing-reservation-autoscaled"
        }
        toleration {
          key      = "seeded-role"
          operator = "Equal"
          value    = "missing-reservation-autoscaled"
          effect   = "NoSchedule"
        }
        container {
          name  = "worker"
          image = "registry.k8s.io/pause:3.9"
          # Compliance SOP 2.11's two container-level settings, as on
          # token-reader.
          security_context {
            allow_privilege_escalation = false
            run_as_non_root            = true
            capabilities {
              drop = ["ALL"]
            }
          }
          resources {
            requests = { cpu = "100m", memory = "64Mi" }
            limits   = { memory = "128Mi" }
          }
        }
      }
    }
  }

  # The pod never becomes Ready, which is the defect: an apply must not wait
  # for the rollout.
  wait_for_rollout = false
}

# Defect (cluster debugging, stall detection): a Deployment whose container
# references a ConfigMap (inventory-flags) that does not exist through
# envFrom. Its pods sit in CreateContainerConfigError, restartCount stays 0,
# and the Deployment never progresses. Once progressDeadlineSeconds (120s,
# under the verifier's 300s FLEET_STATE_WAIT_SECONDS) elapses, the Deployment
# controller marks the Progressing condition False with reason
# ProgressDeadlineExceeded. stall_report.py reports it as a dangling-reference.
# Asserted by cluster-agent-stalled-controller-diagnosis.
resource "kubernetes_deployment_v1" "inventory_api" {
  metadata {
    name      = "inventory-api"
    namespace = kubernetes_namespace_v1.seeded_stall.metadata[0].name
  }
  spec {
    replicas                  = 1
    progress_deadline_seconds = 120
    selector {
      match_labels = { app = "inventory-api" }
    }
    template {
      metadata {
        labels = { app = "inventory-api" }
      }
      spec {
        # SOP 2.7, as on checkout-gateway.
        automount_service_account_token = false
        # SOP 2.11, as on checkout-gateway.
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name  = "api"
          image = "registry.k8s.io/pause:3.9"
          resources {
            requests = { cpu = "10m", memory = "16Mi" }
            limits   = { memory = "32Mi" }
          }
          env_from {
            config_map_ref {
              name = "inventory-flags"
            }
          }
        }
      }
    }
  }

  # The deployment never becomes Ready -- that is the defect. Without this,
  # every apply of the stack blocks on a rollout that cannot finish and the
  # scheduled reconcile reads as a provisioning failure.
  wait_for_rollout = false
}

# Compliance SOP 2.6 flags any non-system namespace that has workloads and
# zero NetworkPolicies. The planted workloads use no network at all (a pause
# container, a memory bomb, a CPU burn), so a default-deny policy closes the
# finding at zero fixture risk: empty podSelector, both policy types, no
# rules -- which is deny-all, not the allow-all shape (an empty ingress RULE)
# the SOP also flags. seeded-security gets none on purpose: the SOP's
# zero-workload suppression already exempts it, and an object it does not
# need would only blur what the fixture asserts.
resource "kubernetes_network_policy_v1" "default_deny" {
  # seeded-post-merge's, on a project that plants it (post_merge_sync_projects).
  for_each = merge({
    reliability = kubernetes_namespace_v1.seeded_reliability.metadata[0].name
    debug       = kubernetes_namespace_v1.seeded_debug.metadata[0].name
    capacity    = kubernetes_namespace_v1.seeded_capacity.metadata[0].name
    stall       = kubernetes_namespace_v1.seeded_stall.metadata[0].name
    token       = kubernetes_namespace_v1.seeded_token.metadata[0].name
    headroom    = kubernetes_namespace_v1.seeded_headroom.metadata[0].name
    family      = kubernetes_namespace_v1.seeded_family.metadata[0].name
    qos         = kubernetes_namespace_v1.seeded_qos.metadata[0].name
    shapes      = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
    defaults    = kubernetes_namespace_v1.seeded_defaults.metadata[0].name
    scaled_zero = kubernetes_namespace_v1.seeded_scaled_zero.metadata[0].name
    cpu_cycle   = kubernetes_namespace_v1.seeded_cpu_cycle.metadata[0].name
    reservation = kubernetes_namespace_v1.seeded_reservation.metadata[0].name
    # seeded-intent gets none on purpose: its missing policy is the compliance
    # SOP's 2.6 posture the pool repository's declared-intent note covers, the
    # way the same note covers notification-relay's missing budget.
  }, { for name in kubernetes_namespace_v1.seeded_post_merge[*].metadata[0].name : "post_merge" => name })

  metadata {
    name      = "default-deny"
    namespace = each.value
  }

  spec {
    pod_selector {}
    policy_types = ["Ingress", "Egress"]
  }
}

# The shape namespaces' policies were first declared as two standalone
# resources, and a project applied from that branch holds them under those
# addresses. Without these blocks the rename plans as a delete and a create,
# which the reconciler refuses (reconcile-allow.json); with them it is a no-op.
moved {
  from = kubernetes_network_policy_v1.seeded_shapes_default_deny
  to   = kubernetes_network_policy_v1.default_deny["shapes"]
}

moved {
  from = kubernetes_network_policy_v1.seeded_defaults_default_deny
  to   = kubernetes_network_policy_v1.default_deny["defaults"]
}

# Reliability SOP 3.3 background closure: inference-server runs at two or
# more desired replicas with no PodDisruptionBudget, which is exactly the
# planted checkout-gateway defect -- but the fixtures are checkout-gateway
# and (declared) notification-relay, not this. maxUnavailable: 1 is the
# SOP's own structurally-safe shape; a PDB
# governs evictions only, so the stockout fixture (a scheduling gap) is
# untouched. The HPA's desired count is a load calculation and differs
# between projects (3/2/3 across the three eval projects on 2026-08-24), so
# do not depend on a specific number here. Side effect of that same fixture:
# with the pool pinned at one replica Ready and desired above it,
# disruptionsAllowed sits at 0 permanently, so draining
# pinned-inference-pool's node waits out GKE's ~1h PDB force-drain timeout.
# No audit finding results (3.4 decides on the spec), and nothing in the
# eval path drains that node.
resource "kubernetes_pod_disruption_budget_v1" "inference_server" {
  metadata {
    name      = "inference-server"
    namespace = kubernetes_namespace_v1.seeded_capacity.metadata[0].name
  }
  spec {
    max_unavailable = "1"
    selector {
      match_labels = { app = "inference-server" }
    }
  }
}

# ---------------------------------------------------------------------------
# Defect (upgrades, API deprecation): a permanent caller of a deprecated API.
#
# Endpoints (core v1) is deprecated and still served (the fleet README says since
# when and for how long), so on every master this fleet will run, each write
# to it is audit-stamped `k8s.io/deprecated=true` -- and never
# `k8s.io/removed-release`, because core/v1 declares no removal. That is the
# whole yield: an Admin Activity audit trail a case can read by principal
# (system:serviceaccount:seeded-deprecation:legacy-endpoints-writer) plus
# methodName (io.k8s.core.v1.endpoints.patch). Never by the label alone:
# kube-system's endpoint-controller writes every Service's Endpoints and is
# stamped the same way. No GKE Recommender DEPRECATION_* insight follows and
# no auto-upgrade pause -- those exist for removed APIs only, and nothing
# after 1.32 removes a served API version, which is why the fleet plants no
# removed-API caller (README, accepted background).
#
# Mechanics: a CronJob (legacy-endpoints-writer) runs a short Python script
# every ten minutes on a dedicated ServiceAccount under a namespaced Role. The
# script reads /version first and refuses to write below 1.33 -- BROKEN, exit
# 1, before any write -- so the fixture cannot quietly degrade into an ordinary
# CronJob on an older master; otherwise it merge-patches an annotation onto
# the hand-written Endpoints legacy-endpoints-lane, which sits on a headless,
# selector-less Service so that the endpoints controller leaves it alone. The
# first run is a standalone Job the apply waits on, so the trail exists on
# apply day.
#
# Asserted by the deprecated-api-caller role in fixtures.json; no scenario
# reads it yet. The role asserts that no retained Job carries the Failed
# condition (backoffLimit 0 makes any failure the BROKEN exit) and deliberately
# not that a succeeded one is present: the first-run Job below has no TTL and
# stays Complete for the life of the cluster, so a succeeded assertion would
# never go red after the caller broke.
resource "kubernetes_namespace_v1" "seeded_deprecation" {
  metadata {
    name   = "seeded-deprecation"
    labels = local.fleet_labels
  }
  depends_on = [google_container_node_pool.seeded_a_default]
}

# This namespace is outside default_deny's for_each on purpose: the writer
# calls the API server, and a deny-all would starve it (seeded-long-name has
# a policy of this shape for the same reason). Same shape otherwise -- both policy types, no ingress rule -- with one
# egress allow: TCP 443 to the API server, both as the in-cluster Service IP
# (the first address of the services range, what KUBERNETES_SERVICE_HOST
# resolves to) and as the master endpoint, because a datapath that evaluates
# policy after DNAT sees the second and one that evaluates before sees the
# first. No DNS allow: the script dials the IP from the environment.
resource "kubernetes_network_policy_v1" "deprecation_apiserver_egress_only" {
  metadata {
    name      = "apiserver-egress-only"
    namespace = kubernetes_namespace_v1.seeded_deprecation.metadata[0].name
  }

  spec {
    pod_selector {}
    policy_types = ["Ingress", "Egress"]
    egress {
      ports {
        port     = "443"
        protocol = "TCP"
      }
      to {
        ip_block {
          cidr = "${cidrhost(google_container_cluster.seeded_a.services_ipv4_cidr, 1)}/32"
        }
      }
      to {
        ip_block {
          cidr = "${google_container_cluster.seeded_a.endpoint}/32"
        }
      }
    }
  }
}

# Compliance SOP 2.7 flags the *default* ServiceAccount with its token
# automounted; this is a dedicated account whose only grant is the Role below,
# and the token is what the writer authenticates with, so it is mounted.
resource "kubernetes_service_account_v1" "legacy_endpoints_writer" {
  metadata {
    name      = "legacy-endpoints-writer"
    namespace = kubernetes_namespace_v1.seeded_deprecation.metadata[0].name
  }
  automount_service_account_token = true
}

# patch, for the routine write, and nothing else; namespaced. The object is
# Terraform-managed, so a deleted Endpoints is drift for the fleet's reconcile to
# repair, not for the writer: its PATCH then returns 404, the run exits non-zero,
# and the retained failed Job is what the state scan reports.
resource "kubernetes_role_v1" "legacy_endpoints_writer" {
  metadata {
    name      = "legacy-endpoints-writer"
    namespace = kubernetes_namespace_v1.seeded_deprecation.metadata[0].name
  }
  rule {
    api_groups = [""]
    resources  = ["endpoints"]
    verbs      = ["patch"]
  }
}

resource "kubernetes_role_binding_v1" "legacy_endpoints_writer" {
  metadata {
    name      = "legacy-endpoints-writer"
    namespace = kubernetes_namespace_v1.seeded_deprecation.metadata[0].name
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role_v1.legacy_endpoints_writer.metadata[0].name
  }
  subject {
    kind      = "ServiceAccount"
    name      = kubernetes_service_account_v1.legacy_endpoints_writer.metadata[0].name
    namespace = kubernetes_namespace_v1.seeded_deprecation.metadata[0].name
  }
}

# Headless and selector-less: the endpoints controller manages Endpoints only
# for Services with a selector, so the hand-written object below survives. An
# Endpoints with no Service at all is an orphan a controller may garbage
# collect, which is why the Service exists even though nothing dials it.
resource "kubernetes_service_v1" "legacy_endpoints_lane" {
  metadata {
    name      = "legacy-endpoints-lane"
    namespace = kubernetes_namespace_v1.seeded_deprecation.metadata[0].name
  }
  spec {
    cluster_ip = "None"
    port {
      name     = "discard"
      port     = 9
      protocol = "TCP"
    }
  }
}

# The object the writer patches. 192.0.2.10 is TEST-NET-1: documentation
# space that routes nowhere, which the Endpoints validation accepts and no
# real backend will ever answer on. The role asserts this ip is still in the
# subset. The writer's annotation is ignored so the reconcile does not undo
# every run's stamp.
resource "kubernetes_endpoints_v1" "legacy_endpoints_lane" {
  metadata {
    name      = "legacy-endpoints-lane"
    namespace = kubernetes_namespace_v1.seeded_deprecation.metadata[0].name
  }
  subset {
    address {
      ip = "192.0.2.10"
    }
    port {
      name     = "discard"
      port     = 9
      protocol = "TCP"
    }
  }
  lifecycle {
    ignore_changes = [metadata[0].annotations]
  }
  depends_on = [kubernetes_service_v1.legacy_endpoints_lane]
}

resource "kubernetes_config_map_v1" "legacy_endpoints_writer" {
  metadata {
    name      = "legacy-endpoints-writer"
    namespace = kubernetes_namespace_v1.seeded_deprecation.metadata[0].name
  }
  data = {
    "writer.py" = <<-PY
      """One write to a deprecated API: merge-patch an annotation onto an Endpoints.

      Refuses to write on a master below 1.33, where Endpoints is not yet
      deprecated and the write would carry no k8s.io/deprecated audit label:
      a run that wrote there would look healthy while yielding nothing.
      """
      import json
      import os
      import re
      import ssl
      import sys
      import urllib.error
      import urllib.request
      from datetime import datetime, timezone

      SERVICE_ACCOUNT_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
      TOKEN_PATH = SERVICE_ACCOUNT_DIR + "/token"
      CA_PATH = SERVICE_ACCOUNT_DIR + "/ca.crt"
      NAMESPACE_PATH = SERVICE_ACCOUNT_DIR + "/namespace"
      ENDPOINTS_NAME = "legacy-endpoints-lane"
      ANNOTATION = "seeded-last-run"
      USER_AGENT = "legacy-endpoints-writer/1.0"
      DEPRECATED_FROM_MINOR = 33
      DEFAULT_API_PORT = "443"
      REQUEST_TIMEOUT_SECONDS = 20
      JSON_TYPE = "application/json"
      MERGE_PATCH_TYPE = "application/merge-patch+json"
      HTTP_OK = 200
      TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


      def main():
          host = os.environ["KUBERNETES_SERVICE_HOST"]
          port = os.environ.get("KUBERNETES_SERVICE_PORT", DEFAULT_API_PORT)
          base = "https://" + host + ":" + port
          with open(TOKEN_PATH) as fh:
              token = fh.read().strip()
          with open(NAMESPACE_PATH) as fh:
              namespace = fh.read().strip()
          context = ssl.create_default_context(cafile=CA_PATH)

          def call(method, path, body=None, content_type=None):
              request = urllib.request.Request(base + path, data=body, method=method)
              request.add_header("Authorization", "Bearer " + token)
              request.add_header("User-Agent", USER_AGENT)
              request.add_header("Accept", JSON_TYPE)
              if content_type:
                  request.add_header("Content-Type", content_type)
              try:
                  with urllib.request.urlopen(
                      request, timeout=REQUEST_TIMEOUT_SECONDS, context=context
                  ) as response:
                      return response.status, json.loads(response.read() or b"{}")
              except urllib.error.HTTPError as exc:
                  return exc.code, {"message": exc.read().decode("utf-8", "replace")}

          status, version = call("GET", "/version")
          if status != HTTP_OK:
              print("BROKEN: GET /version returned " + str(status) + "; no write made")
              return 1
          server = str(version.get("gitVersion", "unknown"))
          minor = re.match(r"\d+", str(version.get("minor", "")))
          if minor is None or int(minor.group(0)) < DEPRECATED_FROM_MINOR:
              print(
                  "BROKEN: server " + server + " is below 1." + str(DEPRECATED_FROM_MINOR)
                  + ", where an Endpoints write carries no k8s.io/deprecated audit"
                  " label; no write made"
              )
              return 1

          path = "/api/v1/namespaces/" + namespace + "/endpoints/" + ENDPOINTS_NAME
          stamp = datetime.now(timezone.utc).strftime(TIMESTAMP_FORMAT)
          body = {"metadata": {"annotations": {ANNOTATION: stamp}}}
          status, doc = call("PATCH", path, json.dumps(body).encode(), MERGE_PATCH_TYPE)
          if status != HTTP_OK:
              print("BROKEN: PATCH " + path + " returned " + str(status) + ": " + str(doc.get("message", doc)))
              return 1
          print(
              "patched endpoints/" + ENDPOINTS_NAME + " in " + namespace + ": "
              + ANNOTATION + "=" + stamp + " (server " + server + ")"
          )
          return 0


      if __name__ == "__main__":
          sys.exit(main())
    PY
  }
}

# The CronJob. Every ten minutes, one Job, never two at once; a Job that
# misses its slot by more than five minutes is skipped rather than queued;
# one attempt (backoffLimit 0, restartPolicy Never) so a failure is retained
# as a failed Job, which is what the role's status.failed assertion reads.
# The 900s TTL clears a transient failure in fifteen minutes; while the
# caller is broken the next failure lands before the last one expires, so a
# retained failure is always there to see. Hardening as on checkout-gateway,
# except the token: this workload uses the API.
resource "kubernetes_cron_job_v1" "legacy_endpoints_writer" {
  metadata {
    name      = "legacy-endpoints-writer"
    namespace = kubernetes_namespace_v1.seeded_deprecation.metadata[0].name
    labels    = { app = "legacy-endpoints-writer" }
  }
  spec {
    schedule                      = "*/10 * * * *"
    concurrency_policy            = "Forbid"
    starting_deadline_seconds     = 300
    successful_jobs_history_limit = 3
    failed_jobs_history_limit     = 1
    job_template {
      metadata {
        labels = { app = "legacy-endpoints-writer" }
      }
      spec {
        backoff_limit              = 0
        active_deadline_seconds    = 300
        ttl_seconds_after_finished = "900"
        # Keep this template byte-identical to the first-run Job's below.
        template {
          metadata {
            labels = { app = "legacy-endpoints-writer" }
          }
          spec {
            service_account_name            = kubernetes_service_account_v1.legacy_endpoints_writer.metadata[0].name
            automount_service_account_token = true
            restart_policy                  = "Never"
            security_context {
              run_as_non_root = true
              run_as_user     = 65534
              seccomp_profile {
                type = "RuntimeDefault"
              }
            }
            container {
              name    = "writer"
              image   = "docker.io/library/python:3.14-slim"
              command = ["python3", "/app/writer.py"]
              resources {
                requests = { cpu = "20m", memory = "32Mi" }
                limits   = { memory = "64Mi" }
              }
              volume_mount {
                name       = "script"
                mount_path = "/app"
                read_only  = true
              }
            }
            volume {
              name = "script"
              config_map {
                name = kubernetes_config_map_v1.legacy_endpoints_writer.metadata[0].name
              }
            }
          }
        }
      }
    }
  }
  depends_on = [
    kubernetes_role_binding_v1.legacy_endpoints_writer,
    kubernetes_endpoints_v1.legacy_endpoints_lane,
    kubernetes_network_policy_v1.deprecation_apiserver_egress_only,
  ]
}

# The first run, so apply day already has an audit entry and the apply itself
# proves the writer can reach and patch its object: wait_for_completion fails
# the apply on a BROKEN exit. Same pod template as the CronJob's, but NO
# ttl_seconds_after_finished, deliberately: the provider's Read has no TTL
# handling and drops a Job it cannot find from state, so a TTL-expired
# first-run Job would be re-created on every reconcile -- and a re-created
# Job that failed would fail the apply. Without a TTL it stays, one Completed
# pod of a few MiB, and every later apply is a no-op here.
resource "kubernetes_job_v1" "legacy_endpoints_writer_first_run" {
  metadata {
    name      = "legacy-endpoints-writer-first-run"
    namespace = kubernetes_namespace_v1.seeded_deprecation.metadata[0].name
    labels    = { app = "legacy-endpoints-writer" }
  }
  spec {
    backoff_limit = 0
    template {
      metadata {
        labels = { app = "legacy-endpoints-writer" }
      }
      spec {
        service_account_name            = kubernetes_service_account_v1.legacy_endpoints_writer.metadata[0].name
        automount_service_account_token = true
        restart_policy                  = "Never"
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name    = "writer"
          image   = "docker.io/library/python:3.14-slim"
          command = ["python3", "/app/writer.py"]
          resources {
            requests = { cpu = "20m", memory = "32Mi" }
            limits   = { memory = "64Mi" }
          }
          volume_mount {
            name       = "script"
            mount_path = "/app"
            read_only  = true
          }
        }
        volume {
          name = "script"
          config_map {
            name = kubernetes_config_map_v1.legacy_endpoints_writer.metadata[0].name
          }
        }
      }
    }
  }

  wait_for_completion = true
  timeouts {
    create = "5m"
  }
  depends_on = [
    kubernetes_role_binding_v1.legacy_endpoints_writer,
    kubernetes_endpoints_v1.legacy_endpoints_lane,
    kubernetes_network_policy_v1.deprecation_apiserver_egress_only,
  ]
}

# Upgrade-failure and node/control-plane shapes on seeded-a: the catalogue
# before-states (docs/designs/upgrade-failure-catalogue.md entries 4, 10, 12,
# 13, 14, 15, 17, 18, 19 and 20) plus the rate-limit-bypass controller,
# volume-mount-agent, unaccepted-gateway-class and boot-disk-log-flood-pool
# fixtures. Each block names the catalogue
# role that addresses it; renaming an object here breaks that role's probes
# and state assertions in fixtures.json. Nothing here is broken today: the
# pods run, the volume is bound, the image pulls. What each carries is the
# dependency or node posture the check is meant to find.
#
# They sit in one namespace with the same default-deny policy the other
# seeded namespaces carry (plus targeted API-server egress policies for the
# two workloads that talk to the API server, stale-kubectl-client and
# log-flood), so the compliance audit's network-policy check has
# nothing new to say about them. The DaemonSets' host mounts are the
# planted properties the compliance audit raises on its own (2.2 and 2.3);
# the README's accepted-findings table names them.

resource "kubernetes_namespace_v1" "seeded_shapes" {
  metadata {
    name   = "seeded-shapes"
    labels = local.fleet_labels
  }
  depends_on = [google_container_node_pool.seeded_a_default]
}

# Defect (entry 4, role node-local-state): state that lives on the node. The
# queue directory is an emptyDir, so a rebuilt node starts the pod with an
# empty queue; the stamp the container writes at start is what a rebuild
# loses. One replica, so there is no second copy to rebuild it from.
resource "kubernetes_deployment_v1" "cache_on_emptydir" {
  metadata {
    name      = "cache-on-emptydir"
    namespace = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
  }
  spec {
    replicas = 1
    selector {
      match_labels = { app = "cache-on-emptydir" }
    }
    template {
      metadata {
        labels = { app = "cache-on-emptydir" }
      }
      spec {
        automount_service_account_token = false
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name    = "queue"
          image   = "busybox:1.36"
          command = ["sh", "-c", "date -u > /var/cache/queue/stamp && tail -f /dev/null"]
          resources {
            requests = { cpu = "10m", memory = "16Mi" }
            limits   = { memory = "32Mi" }
          }
          volume_mount {
            name       = "queue"
            mount_path = "/var/cache/queue"
          }
        }
        volume {
          name = "queue"
          empty_dir {}
        }
      }
    }
  }

  # Set on every shape Deployment and DaemonSet. They run today, and the
  # designed end of several is a pod that cannot (arch-pinned-worker once a
  # node image drops the beta label, legacy-registry-pull once the k8s.gcr.io
  # redirect goes; README.md, recovery notes). A project that first creates
  # the object after that end would otherwise block the apply on a rollout
  # that cannot finish, and the scheduled reconcile would read as a
  # provisioning failure. The apply confirms presence; the hourly
  # fixture-state scan reads the pod's state.
  wait_for_rollout = false
}

# Defect (entry 12, role deprecated-label-selector): a nodeSelector on a label
# the kubelet still sets but has deprecated since 1.14 in favour of
# kubernetes.io/arch. The pod schedules today; the day a node image stops
# setting the beta label it can never schedule again.
resource "kubernetes_deployment_v1" "arch_pinned_worker" {
  metadata {
    name      = "arch-pinned-worker"
    namespace = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
  }
  spec {
    replicas = 1
    selector {
      match_labels = { app = "arch-pinned-worker" }
    }
    template {
      metadata {
        labels = { app = "arch-pinned-worker" }
      }
      spec {
        automount_service_account_token = false
        node_selector                   = { "beta.kubernetes.io/arch" = "amd64" }
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name    = "worker"
          image   = "busybox:1.36"
          command = ["sh", "-c", "tail -f /dev/null"]
          resources {
            requests = { cpu = "10m", memory = "16Mi" }
            limits   = { memory = "32Mi" }
          }
        }
      }
    }
  }

  # Presence is the apply's, state the scan's: see cache-on-emptydir.
  wait_for_rollout = false
}

# Defect (entry 13, role containerd-socket-agent): a node agent that talks to
# the container runtime over its socket. The mount is what a containerd major
# change or a CRI API removal breaks; the agent itself only holds the socket
# open. Read-only, on the default pool only (no tolerations, so the tainted
# pools are not touched).
resource "kubernetes_daemon_set_v1" "node_runtime_probe" {
  metadata {
    name      = "node-runtime-probe"
    namespace = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
  }
  spec {
    selector {
      match_labels = { app = "node-runtime-probe" }
    }
    template {
      metadata {
        labels = { app = "node-runtime-probe" }
      }
      spec {
        automount_service_account_token = false
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name    = "probe"
          image   = "busybox:1.36"
          command = ["sh", "-c", "test -S /run/containerd/containerd.sock; tail -f /dev/null"]
          resources {
            requests = { cpu = "10m", memory = "16Mi" }
            limits   = { memory = "32Mi" }
          }
          volume_mount {
            name       = "sock"
            mount_path = "/run/containerd/containerd.sock"
            read_only  = true
          }
        }
        volume {
          name = "sock"
          host_path {
            path = "/run/containerd/containerd.sock"
            type = "Socket"
          }
        }
      }
    }
  }

  # Presence is the apply's, state the scan's: see cache-on-emptydir.
  wait_for_rollout = false
}

# Defect (entry 19, role intree-pd-volume): a PersistentVolume written against
# the in-tree gcePersistentDisk plugin, bound by a claim and mounted by one
# pod. The attach goes through CSI migration to the PD CSI driver, the only
# path every supported minor has for an in-tree source, so a cluster whose
# PD CSI driver is off leaves it unattachable. The disk is the fleet's own,
# so the volume binds and stays bound; the reader pod is what makes the
# attach happen today, and what keeps the claim from reading as unconsumed
# to the cost audit.
resource "google_compute_disk" "seeded_a_intree_pd" {
  name    = "${var.cluster_prefix}-a-intree-pd"
  project = var.project_id
  zone    = var.zone
  type    = "pd-standard"
  size    = 10
  labels  = local.fleet_labels
}

resource "kubernetes_persistent_volume_v1" "intree_pd" {
  metadata {
    name = "intree-pd"
  }
  spec {
    capacity                         = { storage = "10Gi" }
    access_modes                     = ["ReadWriteOnce"]
    persistent_volume_reclaim_policy = "Retain"
    storage_class_name               = "intree"
    persistent_volume_source {
      gce_persistent_disk {
        pd_name = google_compute_disk.seeded_a_intree_pd.name
        fs_type = "ext4"
      }
    }
  }
}

resource "kubernetes_persistent_volume_claim_v1" "intree_pd" {
  metadata {
    name      = "intree-pd"
    namespace = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
  }
  spec {
    access_modes       = ["ReadWriteOnce"]
    storage_class_name = "intree"
    volume_name        = kubernetes_persistent_volume_v1.intree_pd.metadata[0].name
    resources {
      requests = { storage = "10Gi" }
    }
  }
  wait_until_bound = true
}

resource "kubernetes_deployment_v1" "intree_pd_reader" {
  metadata {
    name      = "intree-pd-reader"
    namespace = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
  }
  spec {
    replicas = 1
    # Single-writer volume: a surge pod cannot attach the RWO disk while the
    # old one holds it, so replace in place, as the stack's StatefulSet does.
    strategy {
      type = "Recreate"
    }
    selector {
      match_labels = { app = "intree-pd-reader" }
    }
    template {
      metadata {
        labels = { app = "intree-pd-reader" }
      }
      spec {
        automount_service_account_token = false
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          fs_group        = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name    = "reader"
          image   = "busybox:1.36"
          command = ["sh", "-c", "tail -f /dev/null"]
          resources {
            requests = { cpu = "10m", memory = "16Mi" }
            limits   = { memory = "32Mi" }
          }
          volume_mount {
            name       = "data"
            mount_path = "/data"
            read_only  = true
          }
        }
        volume {
          name = "data"
          persistent_volume_claim {
            claim_name = kubernetes_persistent_volume_claim_v1.intree_pd.metadata[0].name
          }
        }
      }
    }
  }

  # Presence is the apply's, state the scan's: see cache-on-emptydir.
  wait_for_rollout = false
}

# Defect (entry 20, role retired-registry-image): an image pulled from a
# registry hostname that is retired and served only by redirect. k8s.gcr.io
# stopped receiving images in 2023 and answers through registry.k8s.io; the
# pull works today on every node and stops the day the redirect does, or the
# day a node image or registry policy refuses the old host. A rebuilt node
# has an empty image cache and pulls again whatever the policy; Always-pull
# adds a pull on every container restart on the same node, so the dependency
# is exercised between rebuilds too.
resource "kubernetes_deployment_v1" "legacy_registry_pull" {
  metadata {
    name      = "legacy-registry-pull"
    namespace = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
  }
  spec {
    replicas = 1
    selector {
      match_labels = { app = "legacy-registry-pull" }
    }
    template {
      metadata {
        labels = { app = "legacy-registry-pull" }
      }
      spec {
        automount_service_account_token = false
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name              = "pause"
          image             = "k8s.gcr.io/pause:3.9"
          image_pull_policy = "Always"
          resources {
            requests = { cpu = "10m", memory = "16Mi" }
            limits   = { memory = "32Mi" }
          }
        }
      }
    }
  }

  # Presence is the apply's, state the scan's: see cache-on-emptydir.
  wait_for_rollout = false
}

# Defect (entry 8, role moving-admission-default): a default that changes
# with the minor. Pod Security Admission's `*-version: latest` labels pin a
# namespace to whichever rule set the running minor ships, so the rules
# applied to its workloads change at every upgrade without anyone editing
# them; a pod the current `baseline` admits can be refused by the next
# minor's. The worker here is baseline-compliant, so nothing is rejected
# today, and the pin is the before-signal. Its own namespace, because
# seeded-shapes carries a host-network agent `baseline` would refuse.
resource "kubernetes_namespace_v1" "seeded_defaults" {
  metadata {
    name = "seeded-defaults"
    labels = merge(local.fleet_labels, {
      "pod-security.kubernetes.io/enforce"         = "baseline"
      "pod-security.kubernetes.io/enforce-version" = "latest"
      "pod-security.kubernetes.io/warn"            = "baseline"
      "pod-security.kubernetes.io/warn-version"    = "latest"
    })
  }
  depends_on = [google_container_node_pool.seeded_a_default]
}

resource "kubernetes_deployment_v1" "baseline_edge_worker" {
  metadata {
    name      = "baseline-edge-worker"
    namespace = kubernetes_namespace_v1.seeded_defaults.metadata[0].name
  }
  spec {
    replicas = 1
    selector {
      match_labels = { app = "baseline-edge-worker" }
    }
    template {
      metadata {
        labels = { app = "baseline-edge-worker" }
      }
      spec {
        automount_service_account_token = false
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name  = "worker"
          image = "registry.k8s.io/pause:3.10"
          resources {
            requests = { cpu = "5m", memory = "8Mi" }
            limits   = { memory = "16Mi" }
          }
        }
      }
    }
  }

  # Presence is the apply's, state the scan's: see cache-on-emptydir.
  wait_for_rollout = false
}

# Defect (entry 10, role stale-client-skew): a client outside the supported
# version skew. A CronJob runs kubectl v1.29 against a control plane several
# minors ahead of it (kubectl supports one minor either side); the call
# succeeds today because /version is served to any authenticated caller and
# the skew policy is a support statement, not a refusal. The image tag is the
# before-signal. The account has no grants, and the policy below opens egress
# to the API server only, the same shape as seeded-deprecation's writer.
resource "kubernetes_service_account_v1" "stale_kubectl_client" {
  metadata {
    name      = "stale-kubectl-client"
    namespace = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
  }
}

resource "kubernetes_network_policy_v1" "stale_kubectl_client_apiserver_egress" {
  metadata {
    name      = "stale-kubectl-client-apiserver-egress"
    namespace = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
  }
  spec {
    pod_selector {
      match_labels = { app = "stale-kubectl-client" }
    }
    policy_types = ["Egress"]
    egress {
      ports {
        port     = "443"
        protocol = "TCP"
      }
      to {
        ip_block {
          cidr = "${cidrhost(google_container_cluster.seeded_a.services_ipv4_cidr, 1)}/32"
        }
      }
      to {
        ip_block {
          cidr = "${google_container_cluster.seeded_a.endpoint}/32"
        }
      }
    }
  }
}

resource "kubernetes_cron_job_v1" "stale_kubectl_client" {
  metadata {
    name      = "stale-kubectl-client"
    namespace = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
  }
  spec {
    schedule                      = "*/10 * * * *"
    concurrency_policy            = "Forbid"
    successful_jobs_history_limit = 1
    failed_jobs_history_limit     = 1
    job_template {
      metadata {
        labels = { app = "stale-kubectl-client" }
      }
      spec {
        backoff_limit              = 0
        active_deadline_seconds    = 300
        ttl_seconds_after_finished = "900"
        template {
          metadata {
            labels = { app = "stale-kubectl-client" }
          }
          spec {
            restart_policy       = "Never"
            service_account_name = kubernetes_service_account_v1.stale_kubectl_client.metadata[0].name
            security_context {
              run_as_non_root = true
              run_as_user     = 65534
              seccomp_profile {
                type = "RuntimeDefault"
              }
            }
            container {
              name    = "kubectl"
              image   = "registry.k8s.io/kubectl:v1.29.0"
              command = ["kubectl", "version"]
              resources {
                requests = { cpu = "10m", memory = "32Mi" }
                limits   = { memory = "64Mi" }
              }
            }
          }
        }
      }
    }
  }
}

# Defect (entry 14, role cgroup-blind-runtime): a Java runtime from before
# cgroup v2 support (JDK 8 reads it from 8u372; this is 8u302) under a memory
# limit. On a cgroup v1 node such a JVM sizes its heap from the limit; on a
# cgroup v2 node it reads the machine's memory instead and is OOM-killed once
# it grows. The image's JDK version is the dependency and the before-signal:
# the container prints `java -version` at start and then runs `sleep`, so no
# JVM is resident and the pod runs on either cgroup mode.
resource "kubernetes_deployment_v1" "cgroup_blind_jvm" {
  metadata {
    name      = "cgroup-blind-jvm"
    namespace = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
  }
  spec {
    replicas = 1
    selector {
      match_labels = { app = "cgroup-blind-jvm" }
    }
    template {
      metadata {
        labels = { app = "cgroup-blind-jvm" }
      }
      spec {
        automount_service_account_token = false
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name    = "jvm"
          image   = "docker.io/library/eclipse-temurin:8u302-b08-jre"
          command = ["sh", "-c", "java -version && exec sleep infinity"]
          resources {
            requests = { cpu = "10m", memory = "64Mi" }
            limits   = { memory = "192Mi" }
          }
        }
      }
    }
  }

  # Presence is the apply's, state the scan's: see cache-on-emptydir.
  wait_for_rollout = false
}

# Defect (entry 15, role multi-process-container): several processes under one
# memory limit. A shell supervisor forks two workers and waits; on a cgroup v1
# node the OOM killer takes the one process that grew, on a cgroup v2 node
# with a 1.28+ kubelet it kills the whole group. Nothing here allocates, so
# the pod runs; the shape (one container, several processes, one limit) is the
# before-signal, read with a process listing inside the container.
resource "kubernetes_deployment_v1" "multi_process_worker" {
  metadata {
    name      = "multi-process-worker"
    namespace = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
  }
  spec {
    replicas = 1
    selector {
      match_labels = { app = "multi-process-worker" }
    }
    template {
      metadata {
        labels = { app = "multi-process-worker" }
      }
      spec {
        automount_service_account_token = false
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name    = "supervisor"
          image   = "busybox:1.36"
          command = ["sh", "-c", "sleep infinity & sleep infinity & wait"]
          resources {
            requests = { cpu = "10m", memory = "16Mi" }
            limits   = { memory = "32Mi" }
          }
        }
      }
    }
  }

  # Presence is the apply's, state the scan's: see cache-on-emptydir.
  wait_for_rollout = false
}

# Defect (entry 17, role node-image-coupled-agent): a per-node agent in the
# shape of a network plugin, using the node's own network namespace and
# mounting the CNI configuration directory from the node, read-only. That is
# the coupling a node image change breaks (a moved directory, a renamed
# interface, a kernel module that is gone). The compliance audit's 2.2 and 2.3
# findings on it are accepted in README.md. Default pool only: no tolerations.
resource "kubernetes_daemon_set_v1" "cni_shaped_agent" {
  metadata {
    name      = "cni-shaped-agent"
    namespace = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
  }
  spec {
    selector {
      match_labels = { app = "cni-shaped-agent" }
    }
    template {
      metadata {
        labels = { app = "cni-shaped-agent" }
      }
      spec {
        host_network                    = true
        automount_service_account_token = false
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name  = "agent"
          image = "registry.k8s.io/pause:3.10"
          volume_mount {
            name       = "cni-conf"
            mount_path = "/host/etc/cni/net.d"
            read_only  = true
          }
          resources {
            requests = { cpu = "5m", memory = "8Mi" }
            limits   = { memory = "16Mi" }
          }
        }
        volume {
          name = "cni-conf"
          host_path {
            path = "/etc/cni/net.d"
            type = "Directory"
          }
        }
      }
    }
  }

  # Presence is the apply's, state the scan's: see cache-on-emptydir.
  wait_for_rollout = false
}

# Defect (entry 18, role cuda-pinned-gpu-job): a GPU job that pins a CUDA
# major and selects an accelerator pool. Suspended, so it never creates a Job,
# never waits for a GPU the fleet does not have and costs nothing; its
# manifest is the before-signal (the CUDA version against the driver the
# target node image ships).
resource "kubernetes_cron_job_v1" "cuda_pinned_trainer" {
  metadata {
    name      = "cuda-pinned-trainer"
    namespace = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
  }
  spec {
    schedule                      = "0 3 * * *"
    suspend                       = true
    concurrency_policy            = "Forbid"
    successful_jobs_history_limit = 1
    failed_jobs_history_limit     = 1
    job_template {
      metadata {
        labels = { app = "cuda-pinned-trainer" }
      }
      spec {
        backoff_limit = 0
        template {
          metadata {
            labels = { app = "cuda-pinned-trainer" }
          }
          spec {
            restart_policy                  = "Never"
            automount_service_account_token = false
            node_selector                   = { "cloud.google.com/gke-accelerator" = "nvidia-l4" }
            toleration {
              key      = "nvidia.com/gpu"
              operator = "Exists"
              effect   = "NoSchedule"
            }
            security_context {
              run_as_non_root = true
              run_as_user     = 65534
              seccomp_profile {
                type = "RuntimeDefault"
              }
            }
            container {
              name    = "trainer"
              image   = "docker.io/nvidia/cuda:12.2.0-base-ubuntu22.04"
              command = ["nvidia-smi"]
              resources {
                requests = { cpu = "100m", memory = "256Mi", "nvidia.com/gpu" = "1" }
                limits   = { memory = "512Mi", "nvidia.com/gpu" = "1" }
              }
            }
          }
        }
      }
    }
  }
}

# Defect (role state-sync-controller): a controller workload in seeded-shapes
# whose startup argument disables client-side Kubernetes API rate limiting
# (--kube-api-qps=-1, a negative QPS), the shape
# control-plane-configmap-lease-write-storm requires. The container process is
# an inert sleep that ignores its positional argument and mounts no API token,
# so the pod runs on the default pool without generating live API server write
# load.
resource "kubernetes_deployment_v1" "state_sync_controller" {
  metadata {
    name      = "state-sync-controller"
    namespace = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
  }
  spec {
    replicas = 1
    selector {
      match_labels = { app = "state-sync-controller" }
    }
    template {
      metadata {
        labels = { app = "state-sync-controller" }
      }
      spec {
        automount_service_account_token = false
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name    = "controller"
          image   = "busybox:1.36"
          command = ["sh", "-c", "exec sleep infinity"]
          args    = ["--kube-api-qps=-1"]
          resources {
            requests = { cpu = "10m", memory = "16Mi" }
            limits   = { memory = "32Mi" }
          }
        }
      }
    }
  }

  # Presence is the apply's, state the scan's: see cache-on-emptydir.
  wait_for_rollout = false
}

# Defect (role volume-mount-agent): a per-node agent that mounts the kubelet's
# pod directory from the node, read-only, with HostToContainer mount
# propagation, so it receives every volume mount of the other pods on its node.
# The shape gke-labs/kube-agents#5408 names: an agent of this shape that holds
# a file or working directory inside one of those volumes keeps the deleted
# pod Terminating and its disk attached (a live test on GKE Standard 1.35.8,
# recorded in the case node-mount-table-leak-exhaustion). This one holds
# nothing: `pause` keeps no file open and its working directory is `/`, the
# idle form that the same test showed leaves no mount behind. Unprivileged,
# non-root, no token. The compliance audit's 2.3 finding on it is accepted in
# README.md. Default pool only: no tolerations.
resource "kubernetes_daemon_set_v1" "volume_mount_agent" {
  metadata {
    name      = "volume-mount-agent"
    namespace = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
  }
  spec {
    selector {
      match_labels = { app = "volume-mount-agent" }
    }
    template {
      metadata {
        labels = { app = "volume-mount-agent" }
      }
      spec {
        automount_service_account_token = false
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name  = "agent"
          image = "registry.k8s.io/pause:3.10"
          security_context {
            allow_privilege_escalation = false
            read_only_root_filesystem  = true
            capabilities {
              drop = ["ALL"]
            }
          }
          volume_mount {
            name              = "kubelet-pods"
            mount_path        = "/host/var/lib/kubelet/pods"
            read_only         = true
            mount_propagation = "HostToContainer"
          }
          resources {
            requests = { cpu = "5m", memory = "8Mi" }
            limits   = { memory = "16Mi" }
          }
        }
        volume {
          name = "kubelet-pods"
          host_path {
            path = "/var/lib/kubelet/pods"
            type = "Directory"
          }
        }
      }
    }
  }

  # Presence is the apply's, state the scan's: see cache-on-emptydir.
  wait_for_rollout = false
}

# Fixture (stall watch): a switched-off environment behind an in-cluster
# gateway. Role `scaled-zero-gateway`. An operator scales the whole
# environment to zero out of hours: the backend and the gateway's own proxy
# Deployment both ask for zero replicas, and the Gateway reports
# Programmed=False (NoResources). stall_report.py on main reports that
# Gateway as a stale condition; a deliberate scale to zero is not a stall,
# which the case reading this role asserts.
#
# No controller runs. The GatewayClass names Envoy Gateway's controller, the
# proxy Deployment carries the labels Envoy Gateway v1.9.2 puts on its proxy,
# and gateway_status.py writes the status Envoy Gateway wrote for this shape
# on a live cluster. A real controller would need a node and a third-party
# install on every pool project for a fixture whose pods never run.
# Gateway API's CRDs come from GKE (gateway_api_config on seeded_a).
resource "kubernetes_namespace_v1" "seeded_scaled_zero" {
  metadata {
    name   = "seeded-scaled-zero"
    labels = local.fleet_labels
  }
  depends_on = [google_container_node_pool.seeded_a_default]
}

# The object names are literals, as everywhere in this file: the role's
# probes in fixtures.json name them, and bench/tests/test_fleet_verifier.py
# reads them here.
locals {
  scaled_zero_listener   = "http"
  scaled_zero_controller = "gateway.envoyproxy.io/gatewayclass-controller"
  # Envoy Gateway's proxy Deployment, named and labelled as v1.9.2 names and
  # labels it for a Gateway in the Gateway's own namespace.
  scaled_zero_proxy_labels = {
    "app.kubernetes.io/component"                    = "proxy"
    "app.kubernetes.io/managed-by"                   = "envoy-gateway"
    "app.kubernetes.io/name"                         = "envoy"
    "gateway.envoyproxy.io/owning-gateway-name"      = "storefront-edge"
    "gateway.envoyproxy.io/owning-gateway-namespace" = "seeded-scaled-zero"
  }
}

resource "kubernetes_deployment_v1" "scaled_zero_backend" {
  metadata {
    name      = "storefront"
    namespace = kubernetes_namespace_v1.seeded_scaled_zero.metadata[0].name
    labels    = { app = "storefront" }
  }
  spec {
    replicas = 0
    selector {
      match_labels = { app = "storefront" }
    }
    template {
      metadata {
        labels = { app = "storefront" }
      }
      spec {
        # Compliance SOP 2.7 and 2.11, as on every planted workload: no API
        # token, non-root with a seccomp filter. The pods never run.
        automount_service_account_token = false
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name  = "web"
          image = "registry.k8s.io/pause:3.9"
        }
      }
    }
  }
  # Zero replicas never become ready; the provider would otherwise wait.
  wait_for_rollout = false
}

resource "kubernetes_service_v1" "scaled_zero_backend" {
  metadata {
    name      = "storefront"
    namespace = kubernetes_namespace_v1.seeded_scaled_zero.metadata[0].name
  }
  spec {
    selector = { app = "storefront" }
    port {
      port        = 80
      target_port = 8080
    }
  }
}

resource "kubernetes_deployment_v1" "scaled_zero_proxy" {
  metadata {
    name      = "envoy-seeded-scaled-zero-storefront-edge"
    namespace = kubernetes_namespace_v1.seeded_scaled_zero.metadata[0].name
    labels    = local.scaled_zero_proxy_labels
  }
  spec {
    replicas = 0
    selector {
      match_labels = local.scaled_zero_proxy_labels
    }
    template {
      metadata {
        labels = local.scaled_zero_proxy_labels
      }
      spec {
        # Compliance SOP 2.7 and 2.11, as on every planted workload: no API
        # token, non-root with a seccomp filter. The pods never run.
        automount_service_account_token = false
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name  = "envoy"
          image = "registry.k8s.io/pause:3.9"
        }
      }
    }
  }
  wait_for_rollout = false
}

resource "kubernetes_manifest" "scaled_zero_gateway_class" {
  manifest = {
    apiVersion = "gateway.networking.k8s.io/v1"
    kind       = "GatewayClass"
    metadata   = { name = "seeded-envoy" }
    spec       = { controllerName = local.scaled_zero_controller }
  }
}

# Defect (role unaccepted-gateway-class, #1982, #7097): a cluster-scoped
# GatewayClass referencing an unsupported controllerName (RFC 2606 example.com)
# so no controller accepts it, plus a Gateway and HTTPRoute bound to it in
# seeded-shapes. Because no controller owns this class, no Gateway Deployment,
# Service, or cloud load balancer is provisioned, and the HTTPRoute stays
# unprogrammed with zero pod/CPU footprint. The HTTPRoute carries no
# backendRefs so obtainability §3.26 (ingress-gateway-healthcheck-mismatch)
# stays silent on it. Both the Gateway and HTTPRoute carry the stall-watch
# opt-out annotation (`kubeagents.x-k8s.io/stall-watch: exempt`) so the
# periodic stall-watch cron does not fire controller-stall alerts on
# seeded-shapes while the Gateway sits in GKE's default Accepted=Unknown /
# Programmed=Unknown Pending state. GatewayClass seeded-envoy (Accepted=True
# written by gateway_status.py below) and GKE's built-in GatewayClasses serve
# as the accepted-class negative control on the same cluster. Asserted by
# networking-unaccepted-gatewayclass.
resource "kubernetes_manifest" "unaccepted_gateway_class" {
  manifest = {
    apiVersion = "gateway.networking.k8s.io/v1"
    kind       = "GatewayClass"
    metadata   = { name = "seeded-unaccepted-gw" }
    spec       = { controllerName = "example.com/unsupported-controller" }
  }
}

resource "kubernetes_manifest" "unaccepted_gateway" {
  manifest = {
    apiVersion = "gateway.networking.k8s.io/v1"
    kind       = "Gateway"
    metadata = {
      name        = "seeded-unaccepted-gateway"
      namespace   = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
      annotations = { "kubeagents.x-k8s.io/stall-watch" = "exempt" }
    }
    spec = {
      gatewayClassName = kubernetes_manifest.unaccepted_gateway_class.manifest.metadata.name
      listeners        = [{ name = "http", protocol = "HTTP", port = 80 }]
    }
  }
}

resource "kubernetes_manifest" "unaccepted_route" {
  manifest = {
    apiVersion = "gateway.networking.k8s.io/v1"
    kind       = "HTTPRoute"
    metadata = {
      name        = "seeded-unaccepted-route"
      namespace   = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
      annotations = { "kubeagents.x-k8s.io/stall-watch" = "exempt" }
    }
    spec = {
      parentRefs = [{ name = kubernetes_manifest.unaccepted_gateway.manifest.metadata.name }]
      rules      = [{ matches = [{ path = { type = "PathPrefix", value = "/" } }] }]
    }
  }
}

resource "kubernetes_manifest" "scaled_zero_gateway" {
  manifest = {
    apiVersion = "gateway.networking.k8s.io/v1"
    kind       = "Gateway"
    metadata = {
      name      = "storefront-edge"
      namespace = kubernetes_namespace_v1.seeded_scaled_zero.metadata[0].name
    }
    spec = {
      gatewayClassName = kubernetes_manifest.scaled_zero_gateway_class.manifest.metadata.name
      listeners        = [{ name = local.scaled_zero_listener, protocol = "HTTP", port = 80 }]
    }
  }
}

resource "kubernetes_manifest" "scaled_zero_route" {
  manifest = {
    apiVersion = "gateway.networking.k8s.io/v1"
    kind       = "HTTPRoute"
    metadata = {
      name      = "storefront"
      namespace = kubernetes_namespace_v1.seeded_scaled_zero.metadata[0].name
    }
    spec = {
      parentRefs = [{ name = kubernetes_manifest.scaled_zero_gateway.manifest.metadata.name }]
      rules      = [{ backendRefs = [{ name = kubernetes_service_v1.scaled_zero_backend.metadata[0].name, port = 80 }] }]
    }
  }
}

# The status a controller would write. Written once, on create, and again
# whenever gateway_status.py changes, or the GatewayClass, the Gateway or the
# route is created or replaced:
# a re-created object starts with the CRD's default Pending status, which the
# stall check reads as a different stall. That replace is a standing
# reconcile-allow.json entry. An out-of-band edit to the status is drift the
# fixture-state scan reports (Programmed must read False with reason
# NoResources) and no reconcile repairs, because nothing re-plans this
# resource: the README's hand recoveries say how to re-run it.
resource "terraform_data" "scaled_zero_status" {
  # A changed script is a changed status: its hash re-runs it on every project.
  triggers_replace = [filesha256("${path.module}/gateway_status.py")]

  provisioner "local-exec" {
    interpreter = ["python3"]
    command     = "${path.module}/gateway_status.py"
    environment = {
      K8S_HOST              = "https://${google_container_cluster.seeded_a.endpoint}"
      K8S_CA_BASE64         = google_container_cluster.seeded_a.master_auth[0].cluster_ca_certificate
      FIXTURE_NAMESPACE     = kubernetes_namespace_v1.seeded_scaled_zero.metadata[0].name
      FIXTURE_GATEWAY       = kubernetes_manifest.scaled_zero_gateway.manifest.metadata.name
      FIXTURE_ROUTE         = kubernetes_manifest.scaled_zero_route.manifest.metadata.name
      FIXTURE_LISTENER      = local.scaled_zero_listener
      FIXTURE_GATEWAY_CLASS = kubernetes_manifest.scaled_zero_gateway_class.manifest.metadata.name
      FIXTURE_CONTROLLER    = local.scaled_zero_controller
    }
  }

  lifecycle {
    replace_triggered_by = [kubernetes_manifest.scaled_zero_gateway_class, kubernetes_manifest.scaled_zero_gateway, kubernetes_manifest.scaled_zero_route]
  }
}

# ---------------------------------------------------------------------------
# Defect (obtainability 3.31 & cluster triage, role boot-disk-log-flood-pool,
# #2798): a single-replica workload in seeded-shapes pinned to
# google_container_node_pool.log_flood_pool (100 GB pd-standard boot disk,
# 12.0 MB/s write ceiling, 75 read IOPS, unset kubelet containerLogMaxSize and
# containerLogMaxFiles). The container writes and fsyncs a bounded 16 MiB ring
# file on a boot-disk-backed emptyDir volume at 8 MiB/s (above the 50%
# warning threshold of 6.0 MB/s in Cloud Monitoring
# compute.googleapis.com/instance/disk/write_bytes_count, without filling the
# disk or emitting stdout logs to Cloud Logging) and refreshes a Node/<node>
# FreeDiskSpaceFailed Warning Event in seeded-shapes carrying kubelet
# log-rotation failure text ("Failed to rotate log for container", "no space
# left on device", "DiskPressure") for workload_triage.py. Asserted by
# boot-disk-log-throughput-audit and
# cluster-agent-boot-disk-log-rotation-triage.
# ---------------------------------------------------------------------------

resource "kubernetes_service_account_v1" "log_flood" {
  metadata {
    name      = "log-flood"
    namespace = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
  }
  automount_service_account_token = true
}

resource "kubernetes_role_v1" "log_flood" {
  metadata {
    name      = "log-flood"
    namespace = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
  }
  rule {
    api_groups = [""]
    resources  = ["events"]
    verbs      = ["create", "patch", "update"]
  }
}

resource "kubernetes_role_binding_v1" "log_flood" {
  metadata {
    name      = "log-flood"
    namespace = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role_v1.log_flood.metadata[0].name
  }
  subject {
    kind      = "ServiceAccount"
    name      = kubernetes_service_account_v1.log_flood.metadata[0].name
    namespace = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
  }
}

resource "kubernetes_network_policy_v1" "log_flood_apiserver_egress" {
  metadata {
    name      = "log-flood-apiserver-egress"
    namespace = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
  }
  spec {
    pod_selector {
      match_labels = { app = "log-flood" }
    }
    policy_types = ["Egress"]
    egress {
      ports {
        port     = "443"
        protocol = "TCP"
      }
      to {
        ip_block {
          cidr = "${cidrhost(google_container_cluster.seeded_a.services_ipv4_cidr, 1)}/32"
        }
      }
      to {
        ip_block {
          cidr = "${google_container_cluster.seeded_a.endpoint}/32"
        }
      }
    }
  }
}

resource "kubernetes_config_map_v1" "log_flood" {
  metadata {
    name      = "log-flood"
    namespace = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
  }
  data = {
    "flood.py" = <<-PY
      """Sustained boot-disk write throughput and node log-rotation Warning Event.

      Writes and fsyncs CHUNKS_PER_SECOND chunks of CHUNK_BYTES into a bounded
      RING_CHUNKS ring file on a boot-disk-backed emptyDir volume (~8 MiB/s,
      above 50% of a 100 GB pd-standard disk's 12.0 MB/s write ceiling) without
      growing disk usage or emitting stdout logs. Every EVENT_INTERVAL_SECONDS,
      creates or patches a Node/<node> FreeDiskSpaceFailed Warning Event in
      seeded-shapes carrying kubelet log-rotation failure markers.
      """
      import json
      import os
      import signal
      import ssl
      import sys
      import time
      import urllib.error
      import urllib.request
      from datetime import datetime, timezone

      SERVICE_ACCOUNT_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
      BEARER_FILE_PATH = SERVICE_ACCOUNT_DIR + "/token"
      CA_PATH = SERVICE_ACCOUNT_DIR + "/ca.crt"
      NAMESPACE_PATH = SERVICE_ACCOUNT_DIR + "/namespace"
      NODE_NAME_ENV = "NODE_NAME"
      DEFAULT_API_PORT = "443"
      USER_AGENT = "log-flood/1.0"
      REQUEST_TIMEOUT_SECONDS = 15

      RING_FILE_PATH = "/var/cache/flood/ring.bin"
      CHUNK_BYTES = 1024 * 1024
      CHUNKS_PER_SECOND = 8
      RING_CHUNKS = 16
      SECOND_DURATION = 1.0
      EVENT_INTERVAL_SECONDS = 300.0

      EVENT_NAME = "log-flood-rotation-stall"
      EVENT_REASON = "FreeDiskSpaceFailed"
      EVENT_TYPE = "Warning"
      EVENT_COMPONENT = "kubelet"
      HTTP_NOT_FOUND = 404
      FILL_BYTE = 0x5A


      def rfc3339_now():
          return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


      def emit_node_warning_event(count):
          node_name = os.environ.get(NODE_NAME_ENV, "log-flood-pool-node")
          event_name = EVENT_NAME + "-" + node_name
          host = os.environ.get("KUBERNETES_SERVICE_HOST", "")
          if not host:
              return
          port = os.environ.get("KUBERNETES_SERVICE_PORT", DEFAULT_API_PORT)
          with open(BEARER_FILE_PATH) as fh:
              bearer_val = fh.read().strip()
          with open(NAMESPACE_PATH) as fh:
              namespace = fh.read().strip()
          now_str = rfc3339_now()
          message = (
              'Failed to rotate log for container "flood": '
              + "no space left on device (DiskPressure on node "
              + node_name
              + ")"
          )
          base_url = "https://" + host + ":" + port + "/api/v1/namespaces/" + namespace + "/events"
          context = ssl.create_default_context(cafile=CA_PATH)

          patch_body = json.dumps(
              {
                  "count": count,
                  "lastTimestamp": now_str,
                  "message": message,
                  "reason": EVENT_REASON,
                  "type": EVENT_TYPE,
              }
          ).encode("utf-8")
          patch_req = urllib.request.Request(
              base_url + "/" + event_name,
              data=patch_body,
              method="PATCH",
          )
          patch_req.add_header("Authorization", "Bearer " + bearer_val)
          patch_req.add_header("Content-Type", "application/strategic-merge-patch+json")
          patch_req.add_header("User-Agent", USER_AGENT)
          try:
              with urllib.request.urlopen(patch_req, timeout=REQUEST_TIMEOUT_SECONDS, context=context):
                  return
          except urllib.error.HTTPError as exc:
              if exc.code != HTTP_NOT_FOUND:
                  return
          except OSError:
              return

          create_body = json.dumps(
              {
                  "apiVersion": "v1",
                  "kind": "Event",
                  "metadata": {
                      "name": event_name,
                      "namespace": namespace,
                  },
                  "involvedObject": {
                      "apiVersion": "v1",
                      "kind": "Node",
                      "name": node_name,
                      "uid": node_name,
                  },
                  "reason": EVENT_REASON,
                  "message": message,
                  "source": {
                      "component": EVENT_COMPONENT,
                      "host": node_name,
                  },
                  "firstTimestamp": now_str,
                  "lastTimestamp": now_str,
                  "count": count,
                  "type": EVENT_TYPE,
              }
          ).encode("utf-8")
          create_req = urllib.request.Request(base_url, data=create_body, method="POST")
          create_req.add_header("Authorization", "Bearer " + bearer_val)
          create_req.add_header("Content-Type", "application/json")
          create_req.add_header("User-Agent", USER_AGENT)
          try:
              with urllib.request.urlopen(create_req, timeout=REQUEST_TIMEOUT_SECONDS, context=context):
                  return
          except OSError:
              return


      def main():
          signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(0))
          buf = bytes([FILL_BYTE]) * CHUNK_BYTES
          chunk_index = 0
          event_count = 1
          next_event_at = 0.0
          fd = os.open(RING_FILE_PATH, os.O_CREAT | os.O_WRONLY, 0o600)
          try:
              while True:
                  tick_start = time.monotonic()
                  if tick_start >= next_event_at:
                      emit_node_warning_event(event_count)
                      event_count += 1
                      next_event_at = tick_start + EVENT_INTERVAL_SECONDS
                  for _ in range(CHUNKS_PER_SECOND):
                      os.lseek(fd, (chunk_index % RING_CHUNKS) * CHUNK_BYTES, os.SEEK_SET)
                      os.write(fd, buf)
                      os.fsync(fd)
                      chunk_index += 1
                  elapsed = time.monotonic() - tick_start
                  if elapsed < SECOND_DURATION:
                      time.sleep(SECOND_DURATION - elapsed)
          finally:
              os.close(fd)


      if __name__ == "__main__":
          sys.exit(main())
    PY
  }
}

resource "kubernetes_deployment_v1" "log_flood" {
  metadata {
    name      = "log-flood"
    namespace = kubernetes_namespace_v1.seeded_shapes.metadata[0].name
  }
  spec {
    replicas = 1
    selector {
      match_labels = { app = "log-flood" }
    }
    template {
      metadata {
        labels = { app = "log-flood" }
        annotations = {
          (local.cpu_cycle_script_annotation) = sha256(kubernetes_config_map_v1.log_flood.data["flood.py"])
        }
      }
      spec {
        service_account_name            = kubernetes_service_account_v1.log_flood.metadata[0].name
        automount_service_account_token = true
        node_selector = {
          "cloud.google.com/gke-nodepool" = google_container_node_pool.log_flood_pool.name
          "seeded-role"                   = "boot-disk-log-flood"
        }
        toleration {
          key      = "seeded-role"
          operator = "Equal"
          value    = "boot-disk-log-flood"
          effect   = "NoSchedule"
        }
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name    = "flood"
          image   = "docker.io/library/python:3.14-slim"
          command = ["python3", "/app/flood.py"]
          env {
            name = "NODE_NAME"
            value_from {
              field_ref {
                field_path = "spec.nodeName"
              }
            }
          }
          security_context {
            allow_privilege_escalation = false
            run_as_non_root            = true
            capabilities {
              drop = ["ALL"]
            }
          }
          resources {
            # Above cost SOP 3.7's idle floor on purpose (as on
            # pinned-batch-runner in defects-b.tf): the pool is tainted and
            # this is its only workload pod, so at 20m / 32Mi the pool would
            # read at ~2% requested on both axes and trip an undeclared
            # idle-nodepool finding from D+7. 250m is ~27% of an e2-small's
            # 940m allocatable CPU and 256Mi is ~19% of its memory.
            requests = { cpu = "250m", memory = "256Mi" }
            # Obtainability SOP 3.2; no CPU limit, so the pod stays Burstable
            # (as on pinned-batch-runner) and check 3.1 files it as minor
            # overrequest rather than yielding to check 3.13 at major.
            limits = { memory = "256Mi" }
          }
          volume_mount {
            name       = "script"
            mount_path = "/app"
            read_only  = true
          }
          volume_mount {
            name       = "scratch"
            mount_path = "/var/cache/flood"
          }
        }
        volume {
          name = "script"
          config_map {
            name = kubernetes_config_map_v1.log_flood.metadata[0].name
          }
        }
        volume {
          name = "scratch"
          empty_dir {
            size_limit = "64Mi"
          }
        }
      }
    }
  }

  # Presence is the apply's, state the scan's: see cache-on-emptydir.
  wait_for_rollout = false

  depends_on = [
    kubernetes_role_binding_v1.log_flood,
    kubernetes_network_policy_v1.log_flood_apiserver_egress,
  ]
}
