# The log-based metric of a profile task's skill calls: on by default, named
# for the cluster, filtered to the worker container of this install's profile
# namespace and to the start line that names a skill, with the skill as its
# one label, and absent with the switch off. The variable and the module output
# differ here, to hold which one the name and the filter read. Providers mocked and gke_cluster
# fixed, as in storage_size.tftest.hcl.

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
    cluster_name            = "skill-metric-cluster"
    network_policy_enforced = true
    workload_identity_pool  = "tftest-project.svc.id.goog"
  }
}

variables {
  project_id     = "tftest-project"
  cluster_name   = "named-cluster"
  location       = "us-central1"
  api_server_key = "k"
  namespace      = "tftest-ns"
}

run "metric_is_on_by_default_and_reads_the_workers_skill_line" {
  command = plan

  assert {
    condition     = length(google_logging_metric.profile_skill_calls) == 1
    error_message = "a stock install must get the skill metric: ${length(google_logging_metric.profile_skill_calls)} planned"
  }

  assert {
    condition     = google_logging_metric.profile_skill_calls[0].project == "tftest-project"
    error_message = "the metric must be in the install's project, not ${google_logging_metric.profile_skill_calls[0].project}"
  }

  assert {
    condition     = google_logging_metric.profile_skill_calls[0].name == "named-cluster-profile-worker-reported-skill-calls"
    error_message = "the metric's name must carry the cluster_name variable, which is known at plan, and say the worker reported it: ${google_logging_metric.profile_skill_calls[0].name}"
  }

  assert {
    condition     = google_logging_metric.profile_skill_calls[0].filter == "resource.type=\"k8s_container\" AND resource.labels.cluster_name=\"skill-metric-cluster\" AND resource.labels.namespace_name=\"tftest-ns-profiles\" AND resource.labels.container_name=\"worker\" AND jsonPayload.msg=\"tool call started\" AND jsonPayload.skill:*"
    error_message = "the filter must name this cluster, this release's profile namespace, the worker container, and the start line with a skill key: ${google_logging_metric.profile_skill_calls[0].filter}"
  }

  assert {
    condition     = google_logging_metric.profile_skill_calls[0].label_extractors == tomap({ skill = "EXTRACT(jsonPayload.skill)" })
    error_message = "the one label must be the line's skill key: ${jsonencode(google_logging_metric.profile_skill_calls[0].label_extractors)}"
  }

  assert {
    condition     = [for l in google_logging_metric.profile_skill_calls[0].metric_descriptor[0].labels : l.key] == ["skill"]
    error_message = "the descriptor must declare the skill label and no other: ${jsonencode([for l in google_logging_metric.profile_skill_calls[0].metric_descriptor[0].labels : l.key])}"
  }

  assert {
    condition     = google_logging_metric.profile_skill_calls[0].metric_descriptor[0].metric_kind == "DELTA" && google_logging_metric.profile_skill_calls[0].metric_descriptor[0].value_type == "INT64" && google_logging_metric.profile_skill_calls[0].metric_descriptor[0].unit == "1"
    error_message = "the metric must be a counter (DELTA, INT64, unit 1)"
  }

  assert {
    condition     = [for l in google_logging_metric.profile_skill_calls[0].metric_descriptor[0].labels : l.value_type] == ["STRING"]
    error_message = "the skill label must be a string"
  }

  assert {
    condition     = google_logging_metric.profile_skill_calls[0].disabled != true
    error_message = "the metric must not be created disabled"
  }

  assert {
    condition     = strcontains(google_logging_metric.profile_skill_calls[0].description, "the worker's own word") && strcontains(google_logging_metric.profile_skill_calls[0].description, "no alert and no gate reads it")
    error_message = "the description must say the count is the worker's own word and that no alert and no gate reads it: ${google_logging_metric.profile_skill_calls[0].description}"
  }
}

run "switch_off_creates_no_metric" {
  command = plan

  variables {
    enable_profile_skill_metric = false
  }

  assert {
    condition     = length(google_logging_metric.profile_skill_calls) == 0
    error_message = "enable_profile_skill_metric = false must create no metric: ${length(google_logging_metric.profile_skill_calls)} planned"
  }
}
