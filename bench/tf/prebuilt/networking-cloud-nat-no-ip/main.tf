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

# Plants an idle Cloud NAT gateway, which holds no external IP, for the
# networking audit's check 2.2 (cloud-nat-exhaustion,
# gcp_networking_fabric_sop.md), whose first flag arm is a gateway that is
# AUTO_ONLY with VMs behind it and no auto-allocated external IP: the plant
# is the healthy look-alike the check must leave alone. A dedicated VPC
# holds one /29 subnet, a Cloud Router and an AUTO_ONLY NAT over every range
# in the VPC. No VM sits behind it, so GCP allocates it no address, and
# `routers get-status` reports none and counts no VM endpoint. The
# stack applies in about a minute and costs nothing while it stands:
# Cloud NAT bills per VM behind the gateway, and a router alone is free.
#
# The port arm (a VM over 80% of maxPortsPerVm) is not planted: it needs a
# VM opening thousands of outbound connections through the gateway, which
# no fixed apply produces.
#
# A VPC of its own rather than the default network: a NAT on the default
# network would serve the host cluster's and the seeded fleet's nodes that
# have no external address, and would draw an address for them. It is a
# per-run plant: the stack owns everything the case reads and leaves nothing
# standing in the project.
#
# The CI runners create the network, subnet and router through their network
# planter role (RUNNER_NETWORK_PERMISSIONS in scripts/verify_ci_pool_project.py);
# the NAT is a router update, which a registered project's copy of the role
# holds only after its hand update (docs/ci-pool-projects.md, section 3).
# The hourly compute sweep reaps a killed run's subnet and network by the
# description prefix (bench/README.md, Validated Capabilities fixture rule
# 8), but not yet its router, which holds the network: the case stays parked
# until the sweep deletes plant routers. The NAT goes with its router.

terraform {
  required_version = ">= 1.5.0"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = ">= 5.0.0"
    }
  }
}

locals {
  region = regex("^(.*)-[a-z]$", var.location)[0]
  # Every stack in a run is handed the same cluster_name, so it is hashed
  # into this stack's own names rather than used as one.
  name = "${var.nat_name_prefix}-${substr(md5(var.cluster_name), 0, 8)}"
  # Networks, subnets and routers take no labels, so a sweep for a killed
  # run's leftovers matches this fixed description (hack/ci_sweep_compute_plants.py).
  plant_description = "kube-agents-bench plant (networking-cloud-nat-no-ip); safe to delete when no eval run holds the infra lock"
  # The allocation mode the SOP's first flag arm reads: GCP allocates
  # addresses on demand, and with no VM behind the gateway none is asked for.
  nat_ip_allocate_option = "AUTO_ONLY"
  nat_source_ranges      = "ALL_SUBNETWORKS_ALL_IP_RANGES"
}

provider "google" {
  project = var.project_id
  region  = local.region
}

resource "google_compute_network" "plant" {
  name                    = local.name
  description             = local.plant_description
  auto_create_subnetworks = false
}

# A NAT gateway serves subnet ranges; one /29 gives it something to serve.
# 4 of its 8 addresses are GCP's, so 2.1 (under 15% free) does not fire on it.
resource "google_compute_subnetwork" "plant" {
  name          = local.name
  description   = local.plant_description
  region        = local.region
  network       = google_compute_network.plant.id
  ip_cidr_range = "10.11.0.0/29" # sanitizer: allow a private range inside this stack's own VPC
}

resource "google_compute_router" "plant" {
  name        = local.name
  description = local.plant_description
  region      = local.region
  network     = google_compute_network.plant.id
}

resource "google_compute_router_nat" "plant" {
  name                               = local.name
  router                             = google_compute_router.plant.name
  region                             = local.region
  nat_ip_allocate_option             = local.nat_ip_allocate_option
  source_subnetwork_ip_ranges_to_nat = local.nat_source_ranges

  depends_on = [google_compute_subnetwork.plant]
}

# This stack creates no cluster. devops-bench reads these outputs after up()
# and points the ambient kubeconfig at cluster_name, so they name the agent's
# host cluster, as prebuilt/subnet-range-exhaustion does.
output "cluster_name" {
  value = var.host_cluster_name
}

output "cluster_location" {
  value = var.host_cluster_location
}
