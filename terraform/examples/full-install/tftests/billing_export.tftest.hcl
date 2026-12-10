# The billing export input: null renders no setting and passes the IAM module
# nothing; set, the one input renders the CR's spec.integration.billingExport
# and hands the IAM module the named tables, not a view's sources, for the
# read role. A view half-written and a whole-account table without its
# acknowledgement fail the plan.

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

run "unset_renders_no_setting_and_asks_for_no_role" {
  command = plan

  assert {
    condition     = !contains(keys(local.platform_agent_integration), "billingExport")
    error_message = "integration: ${jsonencode(local.platform_agent_integration)}"
  }

  assert {
    condition     = local.billing_export_iam == null && length(output.billing_export_grants_to_make) == 0
    error_message = "no input must pass the IAM module nothing"
  }
}

run "the_whole_account_export_renders_the_setting_with_its_acknowledgement" {
  command = plan

  variables {
    billing_export = {
      job_project                = "tftest-project"
      location                   = "US"
      standard_table             = { table = "billing-project.billing.gcp_billing_export_v1_ABC" }
      max_bytes_billed_per_query = "1Gi"
      max_bytes_billed_per_day   = "50Gi"
      acknowledge_whole_account  = true
    }
  }

  assert {
    condition = jsonencode(local.platform_agent_integration.billingExport) == jsonencode({
      jobProject              = "tftest-project"
      location                = "US"
      standardTable           = { table = "billing-project.billing.gcp_billing_export_v1_ABC" }
      maxBytesBilledPerQuery  = "1Gi"
      maxBytesBilledPerDay    = "50Gi"
      acknowledgeWholeAccount = true
    })
    error_message = "billingExport: ${jsonencode(local.platform_agent_integration.billingExport)}"
  }

  assert {
    condition     = jsonencode(local.billing_export_iam.tables) == jsonencode(["billing-project.billing.gcp_billing_export_v1_ABC"]) && local.billing_export_iam.job_project == "tftest-project"
    error_message = "the IAM module is handed the table and the job project: ${jsonencode(local.billing_export_iam)}"
  }
}

run "views_render_their_sources_and_only_the_views_get_the_read_role" {
  command = plan

  variables {
    billing_export = {
      job_project = "tftest-project"
      location    = "EU"
      standard_table = {
        table            = "views-project.finops.billing_view"
        view_sources     = ["billing-project.billing.gcp_billing_export_v1_ABC"]
        partition_column = "usage_day"
      }
      detailed_table = {
        table            = "views-project.finops.billing_detailed_view"
        view_sources     = ["billing-project.billing.gcp_billing_export_resource_v1_ABC", "billing-project.billing.gcp_billing_export_v1_ABC"]
        partition_column = "usage_day"
      }
      max_bytes_billed_per_query = "500Mi"
      max_bytes_billed_per_day   = "10Gi"
      manage_iam_in_projects     = ["tftest-project", "views-project"]
    }
  }

  assert {
    condition = jsonencode(local.platform_agent_integration.billingExport.standardTable) == jsonencode({
      table           = "views-project.finops.billing_view"
      viewSources     = ["billing-project.billing.gcp_billing_export_v1_ABC"]
      partitionColumn = "usage_day"
    })
    error_message = "standardTable: ${jsonencode(local.platform_agent_integration.billingExport.standardTable)}"
  }

  assert {
    condition     = local.platform_agent_integration.billingExport.detailedTable.table == "views-project.finops.billing_detailed_view" && !contains(keys(local.platform_agent_integration.billingExport), "acknowledgeWholeAccount")
    error_message = "the detailed table renders, and no acknowledgement is written that was not given"
  }

  assert {
    condition = toset(local.billing_export_iam.tables) == toset([
      "views-project.finops.billing_view",
      "views-project.finops.billing_detailed_view",
    ]) && length(local.billing_export_iam.tables) == 2
    error_message = "the IAM module is handed the views and none of their sources: ${jsonencode(local.billing_export_iam.tables)}"
  }

  assert {
    condition     = length(output.billing_export_grants_to_make) == 0
    error_message = "nothing is asked of the owner of the sources' project: ${jsonencode(output.billing_export_grants_to_make)}"
  }
}

run "a_view_without_its_partition_column_fails_the_plan" {
  command = plan

  variables {
    billing_export = {
      job_project = "tftest-project"
      location    = "EU"
      standard_table = {
        table        = "views-project.finops.billing_view"
        view_sources = ["billing-project.billing.gcp_billing_export_v1_ABC"]
      }
      max_bytes_billed_per_query = "500Mi"
      max_bytes_billed_per_day   = "10Gi"
    }
  }

  expect_failures = [var.billing_export]
}

run "a_partition_column_without_view_sources_fails_the_plan" {
  command = plan

  variables {
    billing_export = {
      job_project = "tftest-project"
      location    = "EU"
      standard_table = {
        table            = "billing-project.billing.gcp_billing_export_v1_ABC"
        partition_column = "usage_day"
      }
      max_bytes_billed_per_query = "500Mi"
      max_bytes_billed_per_day   = "10Gi"
      acknowledge_whole_account  = true
    }
  }

  expect_failures = [var.billing_export]
}

run "a_whole_account_table_without_the_acknowledgement_fails_the_plan" {
  command = plan

  variables {
    billing_export = {
      job_project = "tftest-project"
      location    = "EU"
      standard_table = {
        table = "billing-project.billing.gcp_billing_export_v1_ABC"
      }
      max_bytes_billed_per_query = "500Mi"
      max_bytes_billed_per_day   = "10Gi"
    }
  }

  expect_failures = [var.billing_export]
}
