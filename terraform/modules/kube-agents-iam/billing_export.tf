# The billing export queries' two custom roles (docs/designs/billing-export-queries.md,
# "Layer 3"). Off unless var.billing_export is set, so an install that does not
# read its billing export gets no BigQuery permission and no role.
#
# The read role carries the four permissions a query needs on the dataset of a
# table the setting names, and is bound on that dataset alone. The job role
# carries bigquery.jobs.create alone, bound on the job project. Neither is a
# predefined role: roles/bigquery.dataViewer also exports and snapshots tables,
# and roles/bigquery.jobUser carries permissions on other products.
#
# A custom role can be granted only in the project that owns it, so the read
# role is created once in each project that holds a named table and the job
# role in the job project. The ids are fixed: the docs and the agent's role
# watch (agents/platform/scripts/sa_role_watch.py) name the same two.
#
# Projects left out of manage_iam_in_projects are ones this apply does not
# administer: nothing is created there, and billing_export_grants_to_make
# lists what that project's owner must create and bind.
locals {
  billing_export_read_role_id = "kubeAgentsBillingExportRead"
  billing_export_jobs_role_id = "kubeAgentsBillingExportJobs"
  billing_export_read_permissions = [
    "bigquery.datasets.get",
    "bigquery.tables.get",
    "bigquery.tables.getData",
    "bigquery.tables.list",
  ]
  billing_export_jobs_permissions = ["bigquery.jobs.create"]

  billing_export_on = var.billing_export != null

  # "project.dataset" of every table handed in. A project id may hold a dot (a
  # domain-scoped one, example.com:finops), a dataset and a table id never do,
  # so the split is from the right.
  billing_export_datasets = local.billing_export_on ? toset([
    for table in var.billing_export.tables : regex("^(.+)\\.[^.]+$", table)[0]
  ]) : toset([])
  billing_export_dataset_parts = {
    for dataset in local.billing_export_datasets : dataset => regex("^(?P<project>.+)\\.(?P<dataset>[^.]+)$", dataset)
  }
  billing_export_table_projects = toset([for parts in values(local.billing_export_dataset_parts) : parts.project])

  # null manages every project the setting names.
  billing_export_managed = local.billing_export_on ? (
    var.billing_export.manage_iam_in_projects == null
    ? setunion(local.billing_export_table_projects, toset([var.billing_export.job_project]))
    : toset(var.billing_export.manage_iam_in_projects)
  ) : toset([])

  billing_export_managed_datasets = toset([
    for dataset in local.billing_export_datasets : dataset if contains(local.billing_export_managed, local.billing_export_dataset_parts[dataset].project)
  ])
  billing_export_managed_table_projects = setintersection(local.billing_export_table_projects, local.billing_export_managed)
  billing_export_jobs_managed           = local.billing_export_on ? contains(local.billing_export_managed, var.billing_export.job_project) : false
}

resource "google_project_iam_custom_role" "billing_export_read" {
  for_each = local.billing_export_managed_table_projects

  project     = each.value
  role_id     = local.billing_export_read_role_id
  title       = "Billing Export Read (kube-agents)"
  description = "Read a dataset's metadata and its tables' metadata and data, to query the Cloud Billing export. No export, snapshot or write. Bound on the export's dataset alone, to the kube-agents platform agent."
  permissions = local.billing_export_read_permissions
}

# One access entry, not a dataset IAM resource: those rewrite the dataset's
# whole access list and drop its authorised views.
resource "google_bigquery_dataset_access" "billing_export_read" {
  for_each = local.billing_export_managed_datasets

  project       = local.billing_export_dataset_parts[each.value].project
  dataset_id    = local.billing_export_dataset_parts[each.value].dataset
  role          = google_project_iam_custom_role.billing_export_read[local.billing_export_dataset_parts[each.value].project].id
  user_by_email = google_service_account.agent.email
}

resource "google_project_iam_custom_role" "billing_export_jobs" {
  count = local.billing_export_jobs_managed ? 1 : 0

  project     = var.billing_export.job_project
  role_id     = local.billing_export_jobs_role_id
  title       = "Billing Export Query Jobs (kube-agents)"
  description = "bigquery.jobs.create alone, to run a query job and read or cancel that job. No read of other identities' jobs. The kube-agents platform agent uses it for billing export queries."
  permissions = local.billing_export_jobs_permissions
}

resource "google_project_iam_member" "billing_export_jobs" {
  count = local.billing_export_jobs_managed ? 1 : 0

  project = var.billing_export.job_project
  role    = google_project_iam_custom_role.billing_export_jobs[0].id
  member  = "serviceAccount:${google_service_account.agent.email}"

  # One grant managed from two places is revoked for an apply when one of them
  # goes; refused at plan time, as for the calendar-mode advice role.
  lifecycle {
    precondition {
      condition     = !contains(var.project_roles, "projects/${var.billing_export.job_project}/roles/${local.billing_export_jobs_role_id}")
      error_message = "project_roles lists projects/${var.billing_export.job_project}/roles/${local.billing_export_jobs_role_id} while billing_export also binds it, which would manage one grant from two places. Drop the role from project_roles; the billing_export input's binding carries it."
    }
  }
}

# The job project must have the BigQuery API on. Left enabled on destroy: other
# things in the project may use it.
resource "google_project_service" "billing_export_bigquery" {
  count = local.billing_export_jobs_managed ? 1 : 0

  project            = var.billing_export.job_project
  service            = "bigquery.googleapis.com"
  disable_on_destroy = false
}
