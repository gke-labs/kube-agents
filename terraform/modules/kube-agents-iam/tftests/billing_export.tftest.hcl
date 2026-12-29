# The billing export input: off by default, and when set exactly two custom
# roles, the read role bound on the named tables' datasets and the job role on
# the job project, with project_roles untouched. A project left out of
# manage_iam_in_projects gets nothing and is listed for its owner.

mock_provider "google" {}

variables {
  project_id = "mgmt-project-1"
}

run "off_by_default_plans_no_role_and_no_binding" {
  command = plan

  assert {
    condition = (
      length(google_project_iam_custom_role.billing_export_read) == 0 &&
      length(google_project_iam_custom_role.billing_export_jobs) == 0 &&
      length(google_bigquery_dataset_access.billing_export_read) == 0 &&
      length(google_project_iam_member.billing_export_jobs) == 0 &&
      length(google_project_service.billing_export_bigquery) == 0
    )
    error_message = "billing_export defaults to null and must plan no role, no binding and no API"
  }

  assert {
    condition     = length(output.billing_export_grants_to_make) == 0
    error_message = "nothing is left for an owner while billing_export is null"
  }
}

run "on_plans_the_read_role_per_dataset_and_the_job_role_on_the_job_project" {
  command = plan

  variables {
    billing_export = {
      job_project = "mgmt-project-1"
      tables = [
        "billing-project-1.billing.gcp_billing_export_v1_ABC",
        "billing-project-1.billing.gcp_billing_export_resource_v1_ABC",
        "billing-project-1.raw.gcp_billing_export_v1_ABC",
        "views-project-1.finops.billing_view",
      ]
    }
  }

  assert {
    condition     = toset(keys(google_project_iam_custom_role.billing_export_read)) == toset(["billing-project-1", "views-project-1"])
    error_message = "the read role is created once in each project that holds a named table"
  }

  assert {
    condition = alltrue([
      for role in google_project_iam_custom_role.billing_export_read :
      role.role_id == "kubeAgentsBillingExportRead" && role.permissions == toset(["bigquery.datasets.get", "bigquery.tables.get", "bigquery.tables.getData", "bigquery.tables.list"])
    ])
    error_message = "the read role carries the four read permissions and nothing else, under its fixed id"
  }

  assert {
    condition     = toset(keys(google_bigquery_dataset_access.billing_export_read)) == toset(["billing-project-1.billing", "billing-project-1.raw", "views-project-1.finops"])
    error_message = "the read role is bound on each named table's dataset, once per dataset"
  }

  assert {
    condition     = google_bigquery_dataset_access.billing_export_read["billing-project-1.raw"].project == "billing-project-1" && google_bigquery_dataset_access.billing_export_read["billing-project-1.raw"].dataset_id == "raw"
    error_message = "a dataset binding names its own project and dataset"
  }

  assert {
    condition     = google_project_iam_custom_role.billing_export_jobs[0].permissions == toset(["bigquery.jobs.create"]) && google_project_iam_custom_role.billing_export_jobs[0].role_id == "kubeAgentsBillingExportJobs" && google_project_iam_custom_role.billing_export_jobs[0].project == "mgmt-project-1"
    error_message = "the job role carries bigquery.jobs.create alone, in the job project"
  }

  assert {
    condition     = length(google_project_iam_member.billing_export_jobs) == 1 && google_project_iam_member.billing_export_jobs[0].project == "mgmt-project-1"
    error_message = "exactly one job-role binding, on the job project"
  }

  assert {
    condition     = google_project_service.billing_export_bigquery[0].service == "bigquery.googleapis.com" && google_project_service.billing_export_bigquery[0].disable_on_destroy == false
    error_message = "the BigQuery API is enabled on the job project and left on at destroy"
  }

  assert {
    condition     = length(local.agent_project_roles) == length(var.project_roles) && length([for role in local.agent_project_roles : role if strcontains(lower(role), "bigquery")]) == 0
    error_message = "the input must not change project_roles, and the read-only bundle holds no BigQuery role"
  }

  assert {
    condition     = length(output.billing_export_grants_to_make) == 0
    error_message = "with every project managed nothing is left for an owner"
  }
}

run "a_project_this_apply_does_not_administer_gets_nothing_and_is_listed" {
  command = plan

  variables {
    billing_export = {
      job_project            = "mgmt-project-1"
      tables                 = ["billing-project-1.billing.gcp_billing_export_v1_ABC"]
      manage_iam_in_projects = ["mgmt-project-1"]
    }
  }

  assert {
    condition     = length(google_project_iam_custom_role.billing_export_read) == 0 && length(google_bigquery_dataset_access.billing_export_read) == 0
    error_message = "nothing is created in a project left out of manage_iam_in_projects"
  }

  assert {
    condition     = length(google_project_iam_custom_role.billing_export_jobs) == 1
    error_message = "the job project is still managed"
  }

  assert {
    condition = (
      length(output.billing_export_grants_to_make) == 1 &&
      output.billing_export_grants_to_make[0].project == "billing-project-1" &&
      output.billing_export_grants_to_make[0].dataset == "billing" &&
      output.billing_export_grants_to_make[0].role_id == "kubeAgentsBillingExportRead" &&
      output.billing_export_grants_to_make[0].bind_on == "dataset"
    )
    error_message = "the unmanaged dataset's grant is listed for its owner, got ${jsonencode(output.billing_export_grants_to_make)}"
  }
}

run "an_unmanaged_job_project_is_listed_too" {
  command = plan

  variables {
    billing_export = {
      job_project            = "jobs-project-1"
      tables                 = ["billing-project-1.billing.gcp_billing_export_v1_ABC"]
      manage_iam_in_projects = []
    }
  }

  assert {
    condition     = length(google_project_iam_custom_role.billing_export_jobs) == 0 && length(google_project_service.billing_export_bigquery) == 0
    error_message = "nothing is created in an unmanaged job project"
  }

  assert {
    condition     = length(output.billing_export_grants_to_make) == 2 && output.billing_export_grants_to_make[1].project == "jobs-project-1" && output.billing_export_grants_to_make[1].bind_on == "project"
    error_message = "both grants are listed, got ${jsonencode(output.billing_export_grants_to_make)}"
  }
}

run "a_domain_scoped_project_keeps_its_dot" {
  command = plan

  variables {
    billing_export = {
      job_project            = "mgmt-project-1"
      tables                 = ["example.com:finops-prod.billing.gcp_billing_export_v1_ABC"]
      manage_iam_in_projects = ["mgmt-project-1"]
    }
  }

  assert {
    condition = (
      length(output.billing_export_grants_to_make) == 1 &&
      output.billing_export_grants_to_make[0].project == "example.com:finops-prod" &&
      output.billing_export_grants_to_make[0].dataset == "billing"
    )
    error_message = "the project is everything before the dataset, dot included: ${jsonencode(output.billing_export_grants_to_make)}"
  }
}

run "a_table_that_is_not_three_plain_parts_is_refused" {
  command = plan

  variables {
    billing_export = {
      job_project = "mgmt-project-1"
      tables      = ["billing-project-1.billing.gcp_billing_export_v1_*"]
    }
  }

  expect_failures = [var.billing_export]
}

run "a_table_with_four_parts_is_refused" {
  command = plan

  variables {
    billing_export = {
      job_project = "mgmt-project-1"
      tables      = ["billing-project-1.extra.billing.gcp_billing_export_v1_ABC"]
    }
  }

  expect_failures = [var.billing_export]
}

run "a_table_named_by_project_number_is_refused" {
  command = plan

  variables {
    billing_export = {
      job_project = "mgmt-project-1"
      tables      = ["123456789012.billing.gcp_billing_export_v1_ABC"]
    }
  }

  expect_failures = [var.billing_export]
}

run "a_job_project_that_is_a_project_number_is_refused" {
  command = plan

  variables {
    billing_export = {
      job_project = "123456789012"
      tables      = ["billing-project-1.billing.gcp_billing_export_v1_ABC"]
    }
  }

  expect_failures = [var.billing_export]
}

run "the_job_role_listed_in_project_roles_beside_the_input_is_refused" {
  command = plan

  variables {
    billing_export = {
      job_project = "mgmt-project-1"
      tables      = ["billing-project-1.billing.gcp_billing_export_v1_ABC"]
    }
    project_roles = [
      "roles/container.viewer",
      "projects/mgmt-project-1/roles/kubeAgentsBillingExportJobs",
    ]
  }

  expect_failures = [google_project_iam_member.billing_export_jobs]
}

# The role's id and the account's email are unknown at plan under the mock
# provider, so this run gives both a value.
run "a_dataset_binding_grants_the_read_role_to_the_agent" {
  command = plan

  override_resource {
    target          = google_service_account.agent
    override_during = plan
    values = {
      email = "kube-agent@mgmt-project-1.iam.gserviceaccount.com"
      name  = "projects/mgmt-project-1/serviceAccounts/kube-agent@mgmt-project-1.iam.gserviceaccount.com"
    }
  }

  override_resource {
    target          = google_project_iam_custom_role.billing_export_read
    override_during = plan
    values = {
      id = "projects/billing-project-1/roles/kubeAgentsBillingExportRead"
    }
  }

  variables {
    billing_export = {
      job_project = "mgmt-project-1"
      tables      = ["billing-project-1.raw.gcp_billing_export_v1_ABC"]
    }
  }

  assert {
    condition     = google_bigquery_dataset_access.billing_export_read["billing-project-1.raw"].role == "projects/billing-project-1/roles/kubeAgentsBillingExportRead"
    error_message = "a dataset binding grants the read role, by the custom role's id"
  }

  assert {
    condition     = google_bigquery_dataset_access.billing_export_read["billing-project-1.raw"].user_by_email == "kube-agent@mgmt-project-1.iam.gserviceaccount.com"
    error_message = "a dataset binding names the agent's service account, by bare email"
  }
}
