# litellm_redaction: the chart's litellm.redaction, rendered on or off (#8467).
# The chart turns redaction on by default, so off is rendered as
# enabled = false and an unset enabled is left out (the chart reads an explicit
# true as an opt-in that keeps IP pseudonymisation); an unset ip_action and
# unset rule keys are left out, so the chart's own defaults apply. Providers mocked and the cluster module's outputs
# fixed, as in litellm_budget.tftest.hcl; nothing here reaches a cloud.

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

run "unset_renders_no_enabled_key_and_no_ip_action" {
  command = apply
  assert {
    condition = jsonencode(yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).litellm.redaction) == jsonencode({
      ip    = { allowCidrs = [] }
      rules = []
    })
    error_message = "litellm: ${jsonencode(yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).litellm)}"
  }
}

run "explicit_true_renders_enabled_true" {
  command = apply
  variables {
    litellm_redaction = { enabled = true }
  }
  assert {
    condition = jsonencode(yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).litellm.redaction) == jsonencode({
      enabled = true
      ip      = { allowCidrs = [] }
      rules   = []
    })
    error_message = "litellm: ${jsonencode(yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).litellm)}"
  }
}

run "off_renders_enabled_false_alone" {
  command = apply
  variables {
    litellm_redaction = { enabled = false, ip_action = "mask" }
  }
  assert {
    condition     = jsonencode(yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).litellm.redaction) == jsonencode({ enabled = false })
    error_message = "litellm: ${jsonencode(yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).litellm)}"
  }
}

run "an_ip_action_and_rules_reach_the_chart_without_null_keys" {
  command = apply
  variables {
    litellm_redaction = {
      ip_action   = "pseudonym"
      allow_cidrs = ["10.0.0.0/8"]
      rules       = [{ name = "cluster-name", literal = "prod-eu-1" }]
    }
  }
  assert {
    condition = jsonencode(yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).litellm.redaction) == jsonencode({
      ip    = { action = "pseudonym", allowCidrs = ["10.0.0.0/8"] }
      rules = [{ literal = "prod-eu-1", name = "cluster-name" }]
    })
    error_message = "litellm: ${jsonencode(yamldecode(nonsensitive(helm_release.kube_agents[0].values[0])).litellm)}"
  }
}

run "an_unknown_ip_action_is_refused_at_the_plan" {
  command = plan
  variables {
    litellm_redaction = { ip_action = "hash" }
  }
  expect_failures = [var.litellm_redaction]
}

run "an_unknown_ip_action_is_refused_when_enabled_is_explicit" {
  command = plan
  variables {
    litellm_redaction = { enabled = true, ip_action = "hash" }
  }
  expect_failures = [var.litellm_redaction]
}

run "a_leftover_bad_ip_action_does_not_block_when_off" {
  command = plan
  variables {
    litellm_redaction = { enabled = false, ip_action = "hash" }
  }
}
