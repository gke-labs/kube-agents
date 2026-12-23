# teams_backend: a precondition of the output kube_agents_helm_values refuses
# the plan when extra_helm_values sets the chart's
# platformAgent.integration.teams.backend to hermes, which the chart's values
# schema refuses. Every other shape of the variable plans: gateway, no key, an
# empty object, a value that is not an object. Providers mocked and the cluster
# module's outputs fixed, as in litellm_budget.tftest.hcl; nothing here reaches
# a cloud.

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

run "hermes_is_refused" {
  command = plan
  variables {
    extra_helm_values = { platformAgent = { integration = { teams = { backend = "hermes" } } } }
  }
  expect_failures = [output.kube_agents_helm_values]
}

run "gateway_is_allowed" {
  command = plan
  variables {
    extra_helm_values = { platformAgent = { integration = { teams = { backend = "gateway" } } } }
  }
}

run "an_object_without_the_key_is_allowed" {
  command = plan
  variables {
    extra_helm_values = { platformAgent = { integration = { teams = { enabled = true } } } }
  }
}

run "an_empty_object_is_allowed" {
  command = plan
  variables {
    extra_helm_values = {}
  }
}

run "a_value_that_is_not_an_object_is_allowed" {
  command = plan
  variables {
    extra_helm_values = "not an object"
  }
}
