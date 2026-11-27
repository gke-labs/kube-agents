# gVisor sandboxing defaults and overrides: model-executing workloads
# (<agent>-shell, AgentProfile workers, and A2A session pods) are configured
# through platformAgent.harness.experimental.shellSandbox.runtimeClassName,
# while platformAgent.deployment.availability.runtimeClassName stays empty by
# default so <agent>-gateway does not run SQLite on gVisor's gofer mount.

mock_provider "google" {
  mock_resource "google_service_account" {
    defaults = {
      name   = "projects/tftest-project/serviceAccounts/mock-service-account@tftest-project.iam.gserviceaccount.com"
      email  = "mock-service-account@tftest-project.iam.gserviceaccount.com"
      member = "serviceAccount:mock-service-account@tftest-project.iam.gserviceaccount.com"
    }
  }
}
mock_provider "google-beta" {}
mock_provider "helm" {}
mock_provider "http" {}
mock_provider "time" {}
mock_provider "random" {
  mock_resource "random_password" {
    defaults = { result = "mock-password" }
  }
}
mock_provider "tls" {
  mock_resource "tls_private_key" {
    defaults = { private_key_openssh = "mock-private-key", public_key_openssh = "mock-public-key" }
  }
}

override_module {
  target = module.gke_cluster
  outputs = {
    cluster_endpoint        = "10.0.0.1"
    cluster_endpoint_is_dns = false
    cluster_ca_certificate  = "Y2E="
    cluster_location        = "us-central1"
    cluster_name            = "c"
    network_policy_enforced = true
    workload_identity_pool  = "tftest-project.svc.id.goog"
  }
}

variables {
  project_id     = "tftest-project"
  cluster_name   = "c"
  location       = "us-central1"
  api_server_key = "k"
}

run "autopilot_defaults_to_gvisor_on_shell_sandbox_not_gateway" {
  command = apply
  assert {
    condition     = yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.harness.experimental.shellSandbox.runtimeClassName == "gvisor"
    error_message = "shellSandbox runtimeClassName: ${jsonencode(yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.harness.experimental)}"
  }
  assert {
    condition     = yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.deployment.availability.runtimeClassName == ""
    error_message = "availability runtimeClassName: ${jsonencode(yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.deployment.availability)}"
  }
}

run "autopilot_explicit_empty_string_opts_out_of_gvisor" {
  command = apply
  variables {
    agent_runtime_class = ""
  }
  assert {
    condition     = yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.harness.experimental.shellSandbox.runtimeClassName == ""
    error_message = "shellSandbox runtimeClassName: ${jsonencode(yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.harness.experimental)}"
  }
  assert {
    condition     = yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.deployment.availability.runtimeClassName == ""
    error_message = "availability runtimeClassName: ${jsonencode(yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.deployment.availability)}"
  }
}

run "standard_without_gvisor_pool_leaves_shell_sandbox_empty" {
  command = apply
  variables {
    cluster_mode            = "standard"
    enable_gvisor_node_pool = false
  }
  assert {
    condition     = yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.harness.experimental.shellSandbox.runtimeClassName == ""
    error_message = "shellSandbox runtimeClassName: ${jsonencode(yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.harness.experimental)}"
  }
  assert {
    condition     = yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.deployment.availability.runtimeClassName == ""
    error_message = "availability runtimeClassName: ${jsonencode(yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.deployment.availability)}"
  }
}

run "standard_with_gvisor_pool_enables_gvisor_on_shell_sandbox" {
  command = apply
  variables {
    cluster_mode            = "standard"
    enable_gvisor_node_pool = true
  }
  assert {
    condition     = yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.harness.experimental.shellSandbox.runtimeClassName == "gvisor"
    error_message = "shellSandbox runtimeClassName: ${jsonencode(yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.harness.experimental)}"
  }
  assert {
    condition     = yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.deployment.availability.runtimeClassName == ""
    error_message = "availability runtimeClassName: ${jsonencode(yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.deployment.availability)}"
  }
}

run "standard_with_gvisor_pool_and_legacy_empty_runtime_class_still_enables_gvisor" {
  command = apply
  variables {
    cluster_mode            = "standard"
    enable_gvisor_node_pool = true
    agent_runtime_class     = ""
  }
  assert {
    condition     = yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.harness.experimental.shellSandbox.runtimeClassName == "gvisor"
    error_message = "shellSandbox runtimeClassName: ${jsonencode(yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.harness.experimental)}"
  }
}

run "adopted_cluster_defaults_to_empty_so_existing_standard_clusters_do_not_break" {
  command = apply
  variables {
    create_cluster = false
  }
  assert {
    condition     = yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.harness.experimental.shellSandbox.runtimeClassName == ""
    error_message = "shellSandbox runtimeClassName: ${jsonencode(yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.harness.experimental)}"
  }
  assert {
    condition     = yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.deployment.availability.runtimeClassName == ""
    error_message = "availability runtimeClassName: ${jsonencode(yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.deployment.availability)}"
  }
}

run "adopted_autopilot_cluster_with_explicit_gvisor_enables_shell_sandbox_gvisor" {
  command = apply
  variables {
    create_cluster      = false
    agent_runtime_class = "gvisor"
  }
  assert {
    condition     = yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.harness.experimental.shellSandbox.runtimeClassName == "gvisor"
    error_message = "shellSandbox runtimeClassName: ${jsonencode(yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.harness.experimental)}"
  }
}

run "explicit_custom_runtime_class_passes_through_to_shell_sandbox" {
  command = apply
  variables {
    cluster_mode        = "standard"
    agent_runtime_class = "custom-sandbox"
  }
  assert {
    condition     = yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.harness.experimental.shellSandbox.runtimeClassName == "custom-sandbox"
    error_message = "shellSandbox runtimeClassName: ${jsonencode(yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.harness.experimental)}"
  }
  assert {
    condition     = yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.deployment.availability.runtimeClassName == ""
    error_message = "availability runtimeClassName: ${jsonencode(yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).platformAgent.deployment.availability)}"
  }
}
