# api_server_key (#10237): the agent API door key the credentials Secret carries.
# Unset, it is generated into state (random_password.api_server_key); set, the
# value passed is the one used. Providers mocked and the cluster module's
# outputs fixed, as in openai_compatible.tftest.hcl; nothing here reaches a
# cloud. Assertions name the key only, never print a value.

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
}

run "an_unset_key_is_generated_into_state" {
  command = apply

  assert {
    condition     = nonsensitive(local.credentials["API_SERVER_KEY"]) == "mock-password"
    error_message = "with api_server_key unset, API_SERVER_KEY was not the generated random_password"
  }
}

run "a_passed_key_is_the_one_used" {
  command = apply

  variables {
    api_server_key = "kept-key"
  }

  assert {
    condition     = nonsensitive(local.credentials["API_SERVER_KEY"]) == "kept-key"
    error_message = "a passed api_server_key did not reach the credentials Secret"
  }
}
