# cert-manager's image pins: an install that is not mirrored, at the
# cert_manager_version images.json pins, gives the cert-manager chart each
# image's tag and digest from images.json; a mirrored install and an install at
# another cert-manager version give it no tag, so the chart keeps its own.
# Providers mocked and the cluster module's outputs fixed, as in
# infra_only.tftest.hcl; nothing here reaches a cloud.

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

run "a_default_install_pulls_each_cert_manager_image_by_tag_and_digest" {
  command = apply
  assert {
    condition     = length(helm_release.cert_manager[0].values) == 2
    error_message = "cert-manager values: ${jsonencode(helm_release.cert_manager[0].values)}"
  }
  assert {
    condition = alltrue([
      for tag in [
        yamldecode(helm_release.cert_manager[0].values[1]).image.tag,
        yamldecode(helm_release.cert_manager[0].values[1]).webhook.image.tag,
        yamldecode(helm_release.cert_manager[0].values[1]).cainjector.image.tag,
        yamldecode(helm_release.cert_manager[0].values[1]).acmesolver.image.tag,
        yamldecode(helm_release.cert_manager[0].values[1]).startupapicheck.image.tag,
      ] : can(regex("^${var.cert_manager_version}@sha256:[0-9a-f]{64}$", tag))
    ])
    error_message = "each cert-manager image tag must be cert_manager_version@sha256:<digest>: ${helm_release.cert_manager[0].values[1]}"
  }
  # Five images, five pins: one digest given to two images would pull the
  # wrong binary under the right name.
  assert {
    condition = length(distinct([
      yamldecode(helm_release.cert_manager[0].values[1]).image.tag,
      yamldecode(helm_release.cert_manager[0].values[1]).webhook.image.tag,
      yamldecode(helm_release.cert_manager[0].values[1]).cainjector.image.tag,
      yamldecode(helm_release.cert_manager[0].values[1]).acmesolver.image.tag,
      yamldecode(helm_release.cert_manager[0].values[1]).startupapicheck.image.tag,
    ])) == 5
    error_message = "each cert-manager image must have its own pin: ${helm_release.cert_manager[0].values[1]}"
  }
  assert {
    condition     = jsonencode(helm_release.cert_manager[0].values) == jsonencode(output.cert_manager_helm_release.values)
    error_message = "cert_manager_helm_release must hand on the pins the release is given"
  }
}

# Helm fetches the same chart for 1.21.3 as for v1.21.3, so the version
# written without the v gets the pins too.
run "the_pinned_version_without_its_v_gets_the_pins" {
  command = apply
  variables {
    cert_manager_version = trimprefix(run.a_default_install_pulls_each_cert_manager_image_by_tag_and_digest.cert_manager_helm_release.version, "v")
  }
  assert {
    condition     = !startswith(var.cert_manager_version, "v")
    error_message = "this run must give the version without its v: ${var.cert_manager_version}"
  }
  assert {
    condition     = jsonencode(helm_release.cert_manager[0].values) == jsonencode(run.a_default_install_pulls_each_cert_manager_image_by_tag_and_digest.cert_manager_helm_release.values)
    error_message = "the version without its v must get the values the default gets: ${jsonencode(helm_release.cert_manager[0].values)}"
  }
}

run "a_mirrored_install_pulls_cert_manager_by_tag_alone" {
  command = apply
  variables {
    image_registry             = "registry.example.com/kube-agents"
    third_party_image_registry = "registry.example.com/mirror"
  }
  assert {
    condition     = length(helm_release.cert_manager[0].values) == 2
    error_message = "cert-manager values: ${jsonencode(helm_release.cert_manager[0].values)}"
  }
  assert {
    condition     = yamldecode(helm_release.cert_manager[0].values[1]).image == { repository = "registry.example.com/mirror/cert-manager-controller" }
    error_message = "a mirrored install must set the repository and no tag: ${helm_release.cert_manager[0].values[1]}"
  }
  assert {
    condition     = !strcontains(join("", helm_release.cert_manager[0].values), "sha256:")
    error_message = "a mirrored install must give cert-manager no digest: ${jsonencode(helm_release.cert_manager[0].values)}"
  }
}

run "another_cert_manager_version_keeps_the_tags_of_its_chart" {
  command = apply
  variables {
    cert_manager_version = "v1.20.0"
  }
  assert {
    condition     = length(helm_release.cert_manager[0].values) == 1
    error_message = "a version images.json does not pin must get no image tag: ${jsonencode(helm_release.cert_manager[0].values)}"
  }
  assert {
    condition     = !strcontains(join("", helm_release.cert_manager[0].values), "sha256:")
    error_message = "a version images.json does not pin must get no digest: ${jsonencode(helm_release.cert_manager[0].values)}"
  }
}
