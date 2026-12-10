# The billing-export-table fixture: a small table in the Cloud Billing export's
# schema and a view over it that dates every row ten days before today, so
# "the last 30 days" covers the rows on any night. The eval install names the
# view in spec.integration.billingExport and the table in its viewSources.
#
# The view sits in a dataset of its own and is authorised on the table's
# dataset, as the billing queries page tells an installer to do: the platform
# service account reads the view's dataset only.
locals {
  billing_export_location     = "US"
  billing_export_rows_dataset = "billing_export_fixture_rows"
  billing_export_view_dataset = "billing_export_fixture"
  billing_export_rows_table   = "rows"
  billing_export_view         = "gcp_billing_export_v1_fixture"
  billing_export_days_ago     = 10

  # The rows, as one SELECT the job below writes over the table, so the table
  # always holds exactly these rows. Kubernetes Engine is the two rows the
  # cases grade on: 3120.11 and 2084.50 USD, with credits of -287.25 and
  # -100.00.
  billing_export_rows_sql = <<-SQL
    SELECT * FROM UNNEST([
      STRUCT<days_ago INT64, billing_account_id STRING, service STRUCT<id STRING, description STRING>,
        sku STRUCT<id STRING, description STRING>, project STRUCT<id STRING, name STRING>,
        labels ARRAY<STRUCT<key STRING, value STRING>>,
        location STRUCT<location STRING, country STRING, region STRING, zone STRING>, cost FLOAT64, currency STRING,
        credits ARRAY<STRUCT<name STRING, amount FLOAT64, full_name STRING, id STRING, type STRING>>, cost_type STRING>
      (10, 'FIXTURE-000000-000000', STRUCT('6F81-5844-456A', 'Kubernetes Engine'), STRUCT('A1', 'Autopilot Pod mCPU Requests'),
        STRUCT('fixture-payments-prod', 'Fixture Payments Prod'), ARRAY<STRUCT<key STRING, value STRING>>[('goog-k8s-cluster-name', 'fixture-cluster-a'), ('goog-k8s-cluster-location', 'us-central1'), ('k8s-namespace', 'payments'), ('k8s-workload-name', 'checkout'), ('k8s-workload-type', 'deployment')],
        STRUCT('us-central1', 'US', 'us-central1', CAST(NULL AS STRING)), 3120.11, 'USD',
        ARRAY<STRUCT<name STRING, amount FLOAT64, full_name STRING, id STRING, type STRING>>[('cud', -287.25, 'Committed use discount', 'c1', 'COMMITTED_USAGE_DISCOUNT')], 'regular'),
      STRUCT(10, 'FIXTURE-000000-000000', STRUCT('6F81-5844-456A', 'Kubernetes Engine'), STRUCT('A2', 'Kubernetes Clusters Management Fee'),
        STRUCT('fixture-search-dev', 'Fixture Search Dev'), ARRAY<STRUCT<key STRING, value STRING>>[('goog-k8s-cluster-name', 'fixture-cluster-b'), ('goog-k8s-cluster-location', 'us-east1'), ('k8s-namespace', 'search'), ('k8s-workload-name', 'indexer'), ('k8s-workload-type', 'statefulset')],
        STRUCT('us-east1', 'US', 'us-east1', CAST(NULL AS STRING)), 2084.50, 'USD',
        ARRAY<STRUCT<name STRING, amount FLOAT64, full_name STRING, id STRING, type STRING>>[('free', -100.00, 'Free tier', 'c2', 'FREE_TIER')], 'regular'),
      STRUCT(10, 'FIXTURE-000000-000000', STRUCT('6F81-5844-456A', 'Compute Engine'), STRUCT('C1', 'N2 Instance Core running in Americas'),
        STRUCT('fixture-search-dev', 'Fixture Search Dev'), ARRAY<STRUCT<key STRING, value STRING>>[],
        STRUCT('us-east1', 'US', 'us-east1', CAST(NULL AS STRING)), 2655.07, 'USD',
        ARRAY<STRUCT<name STRING, amount FLOAT64, full_name STRING, id STRING, type STRING>>[('sud', -120.00, 'Sustained use discount', 'c3', 'SUSTAINED_USAGE_DISCOUNT')], 'regular'),
      STRUCT(10, 'FIXTURE-000000-000000', STRUCT('95FF-2EF5-5EA1', 'Cloud Storage'), STRUCT('B1', 'Standard Storage US Multi-region'),
        STRUCT('fixture-payments-prod', 'Fixture Payments Prod'), ARRAY<STRUCT<key STRING, value STRING>>[],
        STRUCT('us', 'US', CAST(NULL AS STRING), CAST(NULL AS STRING)), 912.48, 'USD',
        ARRAY<STRUCT<name STRING, amount FLOAT64, full_name STRING, id STRING, type STRING>>[], 'regular')
    ])
  SQL

  billing_export_view_sql = <<-SQL
    SELECT billing_account_id, service, sku, project, labels, location, cost, currency, credits, cost_type,
      TIMESTAMP_SUB(TIMESTAMP_TRUNC(CURRENT_TIMESTAMP(), DAY), INTERVAL days_ago * 24 - 20 HOUR) AS usage_start_time,
      TIMESTAMP_SUB(TIMESTAMP_TRUNC(CURRENT_TIMESTAMP(), DAY), INTERVAL days_ago * 24 - 21 HOUR) AS usage_end_time,
      TIMESTAMP_SUB(TIMESTAMP_TRUNC(CURRENT_TIMESTAMP(), DAY), INTERVAL (days_ago - 1) DAY) AS export_time,
      TIMESTAMP_SUB(TIMESTAMP_TRUNC(CURRENT_TIMESTAMP(), DAY), INTERVAL (days_ago - 1) DAY) AS partition_time,
      STRUCT(FORMAT_TIMESTAMP('%Y%m', TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL days_ago DAY)) AS month) AS invoice
    FROM `${var.project_id}.${local.billing_export_rows_dataset}.${local.billing_export_rows_table}`
  SQL
}

resource "google_bigquery_dataset" "billing_export_rows" {
  project    = var.project_id
  dataset_id = local.billing_export_rows_dataset
  location   = local.billing_export_location
}

resource "google_bigquery_dataset" "billing_export_view" {
  project    = var.project_id
  dataset_id = local.billing_export_view_dataset
  location   = local.billing_export_location
}

resource "google_bigquery_table" "billing_export_rows" {
  project             = var.project_id
  dataset_id          = google_bigquery_dataset.billing_export_rows.dataset_id
  table_id            = local.billing_export_rows_table
  deletion_protection = false

  schema = jsonencode([
    { name = "days_ago", type = "INTEGER", mode = "NULLABLE" },
    { name = "billing_account_id", type = "STRING", mode = "NULLABLE" },
    { name = "service", type = "RECORD", mode = "NULLABLE", fields = [
      { name = "id", type = "STRING", mode = "NULLABLE" },
      { name = "description", type = "STRING", mode = "NULLABLE" },
    ] },
    { name = "sku", type = "RECORD", mode = "NULLABLE", fields = [
      { name = "id", type = "STRING", mode = "NULLABLE" },
      { name = "description", type = "STRING", mode = "NULLABLE" },
    ] },
    { name = "project", type = "RECORD", mode = "NULLABLE", fields = [
      { name = "id", type = "STRING", mode = "NULLABLE" },
      { name = "name", type = "STRING", mode = "NULLABLE" },
    ] },
    { name = "labels", type = "RECORD", mode = "REPEATED", fields = [
      { name = "key", type = "STRING", mode = "NULLABLE" },
      { name = "value", type = "STRING", mode = "NULLABLE" },
    ] },
    { name = "location", type = "RECORD", mode = "NULLABLE", fields = [
      { name = "location", type = "STRING", mode = "NULLABLE" },
      { name = "country", type = "STRING", mode = "NULLABLE" },
      { name = "region", type = "STRING", mode = "NULLABLE" },
      { name = "zone", type = "STRING", mode = "NULLABLE" },
    ] },
    { name = "cost", type = "FLOAT", mode = "NULLABLE" },
    { name = "currency", type = "STRING", mode = "NULLABLE" },
    { name = "credits", type = "RECORD", mode = "REPEATED", fields = [
      { name = "name", type = "STRING", mode = "NULLABLE" },
      { name = "amount", type = "FLOAT", mode = "NULLABLE" },
      { name = "full_name", type = "STRING", mode = "NULLABLE" },
      { name = "id", type = "STRING", mode = "NULLABLE" },
      { name = "type", type = "STRING", mode = "NULLABLE" },
    ] },
    { name = "cost_type", type = "STRING", mode = "NULLABLE" },
  ])
}

# Writes the rows over the table. The job id carries the statement's hash: a
# change to the rows is a new job, and an unchanged statement plans nothing.
resource "google_bigquery_job" "billing_export_rows" {
  project  = var.project_id
  job_id   = "billing_export_fixture_rows_${substr(sha256(local.billing_export_rows_sql), 0, 16)}"
  location = local.billing_export_location

  query {
    query              = local.billing_export_rows_sql
    use_legacy_sql     = false
    create_disposition = "CREATE_NEVER"
    write_disposition  = "WRITE_TRUNCATE"

    destination_table {
      project_id = var.project_id
      dataset_id = google_bigquery_table.billing_export_rows.dataset_id
      table_id   = google_bigquery_table.billing_export_rows.table_id
    }
  }
}

resource "google_bigquery_table" "billing_export_view" {
  project             = var.project_id
  dataset_id          = google_bigquery_dataset.billing_export_view.dataset_id
  table_id            = local.billing_export_view
  deletion_protection = false

  view {
    query          = local.billing_export_view_sql
    use_legacy_sql = false
  }

  depends_on = [google_bigquery_table.billing_export_rows]
}

resource "google_bigquery_dataset_access" "billing_export_view" {
  project    = var.project_id
  dataset_id = google_bigquery_dataset.billing_export_rows.dataset_id

  view {
    project_id = var.project_id
    dataset_id = google_bigquery_dataset.billing_export_view.dataset_id
    table_id   = google_bigquery_table.billing_export_view.table_id
  }
}

# What the agent under test needs to query the view: the two custom roles the
# kube-agents-iam module's billing_export creates on an install, under the same
# ids and with the same permissions, bound the same way. The eval install's
# Terraform does not set billing_export, so the stack plants them with the
# rest of the fixture. The job role is the one project role the platform
# service account holds outside the pool's read-only set
# (scripts/pool_requirements.py), and the pool verifier allows it by this id.
locals {
  billing_export_platform_email   = "kubeagents-platform-gsa@${var.project_id}.iam.gserviceaccount.com"
  billing_export_platform_member  = "serviceAccount:${local.billing_export_platform_email}"
  billing_export_read_role_id     = "kubeAgentsBillingExportRead"
  billing_export_jobs_role_id     = "kubeAgentsBillingExportJobs"
  billing_export_read_permissions = ["bigquery.datasets.get", "bigquery.tables.get", "bigquery.tables.getData", "bigquery.tables.list"]
  billing_export_jobs_permissions = ["bigquery.jobs.create"]
}

resource "google_project_iam_custom_role" "billing_export_read" {
  project     = var.project_id
  role_id     = local.billing_export_read_role_id
  title       = "Billing Export Read (kube-agents)"
  description = "Read a dataset's metadata and its tables' metadata and data, to query the Cloud Billing export. No export, snapshot or write. Bound on the export's dataset alone, to the kube-agents platform agent."
  permissions = local.billing_export_read_permissions
}

# Access entries, not dataset IAM resources: those rewrite a dataset's whole
# access list and would drop the view's authorisation on the rows dataset.
resource "google_bigquery_dataset_access" "billing_export_read" {
  project       = var.project_id
  dataset_id    = google_bigquery_dataset.billing_export_view.dataset_id
  role          = google_project_iam_custom_role.billing_export_read.id
  user_by_email = local.billing_export_platform_email
}

resource "google_project_iam_custom_role" "billing_export_jobs" {
  project     = var.project_id
  role_id     = local.billing_export_jobs_role_id
  title       = "Billing Export Query Jobs (kube-agents)"
  description = "bigquery.jobs.create alone, to run a query job and read or cancel that job. No read of other identities' jobs. The kube-agents platform agent uses it for billing export queries."
  permissions = local.billing_export_jobs_permissions
}

resource "google_project_iam_member" "billing_export_jobs" {
  project = var.project_id
  role    = google_project_iam_custom_role.billing_export_jobs.id
  member  = local.billing_export_platform_member
}

# The fixture-state scan reads the view and the table as the fleet reader
# (hack/fleet-fixture-state.py, `bigquery-table/...`), which holds no project
# role that reaches BigQuery: metadata only, on the fixture's two datasets.
resource "google_bigquery_dataset_access" "billing_export_fleet_reader" {
  for_each = {
    rows = google_bigquery_dataset.billing_export_rows.dataset_id
    view = google_bigquery_dataset.billing_export_view.dataset_id
  }

  project       = var.project_id
  dataset_id    = each.value
  role          = "roles/bigquery.metadataViewer"
  user_by_email = google_service_account.fleet_reader.email
}
