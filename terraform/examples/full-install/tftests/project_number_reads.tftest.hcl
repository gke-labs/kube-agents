# The drift and Chat publish grants derive a Google service agent from a project
# number, and member is ForceNew on google_pubsub_topic_iam_member. Both modules
# are called with depends_on = [google_project_service.required] (Chat also on
# google_project_service.chat_project), and a module-level depends_on defers
# every data source inside the module while a target has a planned change. Read
# in there, the number is unknown at plan time on any plan that changes the API
# set, and the grant is replaced while the sink, or Google Chat, keeps
# publishing to the topic.
#
# Every plan below starts from empty state, so each google_project_service the
# modules depend on is a planned create: the deferring condition holds in every
# run. A member that is known here is one the composition read outside the
# depends_on; read inside it, the assertion fails as an unknown condition.
# Providers mocked and gke_cluster fixed, as in stockout_pubsub.tftest.hcl.

mock_provider "google" {
  mock_data "google_project" {
    defaults = {
      number = "123456789012"
    }
  }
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
  project_id          = "tftest-project"
  cluster_name        = "c"
  location            = "us-central1"
  api_server_key      = "k"
  enable_drift_pubsub = true
  enable_google_chat  = true
  scope = {
    projects = ["payments-prod"]
  }
}

run "drift_and_chat_grant_members_are_known_while_the_api_set_changes" {
  command = plan

  assert {
    condition     = module.drift_pubsub[0].sink_writer_member == "serviceAccount:service-123456789012@gcp-sa-logging.iam.gserviceaccount.com"
    error_message = "the drift publish grant's member must be known at plan time even though google_project_service.required has a planned change"
  }

  assert {
    condition     = module.drift_pubsub[0].source_sink_writer_members["payments-prod"] == "serviceAccount:service-123456789012@gcp-sa-logging.iam.gserviceaccount.com"
    error_message = "each source project's publish grant member must be known at plan time even though google_project_service.required has a planned change"
  }

  assert {
    condition     = module.chat_pubsub[0].gsuiteaddons_publisher_member == "serviceAccount:service-123456789012@gcp-sa-gsuiteaddons.iam.gserviceaccount.com"
    error_message = "the Chat publish grant's member must be known at plan time even though google_project_service.required has a planned change"
  }
}

# Cross-project Chat moves the Chat APIs to google_project_service.chat_project,
# the module's second depends_on target, and reads the Chat project's number.
run "a_cross_project_chat_grant_member_is_known_while_the_chat_project_apis_change" {
  command = plan

  variables {
    chat_project_id = "workspace-chat-proj"
  }

  assert {
    condition     = length(google_project_service.chat_project) > 0
    error_message = "the run must plan google_project_service.chat_project, or it tests nothing"
  }

  assert {
    condition     = module.chat_pubsub[0].gsuiteaddons_publisher_member == "serviceAccount:service-123456789012@gcp-sa-gsuiteaddons.iam.gserviceaccount.com"
    error_message = "the cross-project Chat publish grant's member must be known at plan time even though google_project_service.chat_project has a planned change"
  }
}
