---
title: Billing export queries
description: Let the platform agent answer questions about billed spend from your Cloud Billing export in BigQuery, through a fixed set of named queries.
sidebar:
  order: 13
---

The platform agent can report what your organisation was billed, read from your Cloud Billing export in BigQuery. The read is off until you set `billingExport` on the `PlatformAgent`. Without it the agent reports public list prices and usage, and says that billed spend is out of its reach.

The agent writes no SQL. It asks the credential broker for one of a fixed set of queries by name, with values such as dates and a project id. The broker writes the statement and checks it with a dry run before it runs it. Each query job runs under two byte limits that you set.

## What the data exposes

Read this before you turn the setting on.

- A billing export covers every project on the billing account, including projects the install does not manage. Its rows hold project ids and names, services, SKUs and labels. The detailed export also holds resource names.
- What the agent reads goes to the provider of its language model as part of the conversation. It is kept in session transcripts, and it appears in the chat that asked.
- Everyone who can ask the agent a question can ask for these figures.
- The cluster exclusions in `spec.scope` do not filter billing rows.

To limit which projects and columns the agent sees, name a view in the setting and leave the raw export table out of it. See [Reading through a view](#reading-through-a-view). Naming the raw table requires `acknowledgeWholeAccount: true`.

The agent's skills tell it to keep billing export data out of issues, pull requests and proposals, and to answer in the chat that asked.

## Before you start

1. Enable the [Cloud Billing export to BigQuery](https://cloud.google.com/billing/docs/how-to/export-data-bigquery). The standard usage cost export is required. The detailed usage cost export is optional, and the GKE cost queries need it.
2. Choose the project that runs the query jobs and pays for them. Use a project the agent's service account runs no other BigQuery jobs in, because the daily limit counts every job that account created there.
3. Note the BigQuery location of the export dataset, for example `US` or `EU`.

## The setting

With the Terraform composition, set one input:

```hcl
billing_export = {
  job_project = "my-management-project"
  location    = "US"
  standard_table = {
    table = "my-billing-project.billing.gcp_billing_export_v1_0123AB_CDEF45_6789AB"
  }
  detailed_table = {
    table = "my-billing-project.billing.gcp_billing_export_resource_v1_0123AB_CDEF45_6789AB"
  }
  max_bytes_billed_per_query = "1Gi"
  max_bytes_billed_per_day   = "50Gi"
  acknowledge_whole_account  = true
}
```

The composition writes the chart value `platformAgent.integration.billingExport` and creates the roles and bindings below in the projects its credentials administer. Setting only the chart value turns the queries on without the roles, and each query then fails with BigQuery's permission error.

| Key                       | Meaning                                                                                                                                          |
| ------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| `jobProject`              | The project the query jobs run in and are billed to. Required.                                                                                   |
| `location`                | The BigQuery location of the tables. Required.                                                                                                   |
| `standardTable.table`     | The standard export, as `project.dataset.table`, with a project id and no wildcard. Required.                                                    |
| `detailedTable.table`     | The detailed export, in the same form. Optional.                                                                                                 |
| `maxBytesBilledPerQuery`  | The most one query may be billed for, such as `1Gi`. Required, with no default. BigQuery fails a query that would bill more.                     |
| `maxBytesBilledPerDay`    | The most the broker's queries may be billed for in one UTC day. Required, with no default, at least the per-query limit and at most `1000000Ti`. |
| `acknowledgeWholeAccount` | Must be `true` when a table is named without `viewSources`, which means it is the raw export and holds every project's rows.                     |
| `viewSources`             | Beside a `table` that is a view: the tables the view reads, up to 16, each as `project.dataset.table`.                                           |
| `partitionColumn`         | Beside a `table` that is a view: the column name under which the view exposes the export's partition time.                                       |

The Terraform input spells each key in snake case. The [PlatformAgent field reference](/kube-agents/operator/platformagent-fields/) has the full schema.

Changing the setting restarts the credential broker. Nothing running inside the install can change it.

## Roles and bindings

The queries run as the install's platform service account. Two custom roles carry what it needs, and the default read-only role set does not change.

| Role id                       | Permissions                                                                                       | Granted on                      |
| ----------------------------- | ------------------------------------------------------------------------------------------------- | ------------------------------- |
| `kubeAgentsBillingExportRead` | `bigquery.datasets.get`, `bigquery.tables.get`, `bigquery.tables.getData`, `bigquery.tables.list` | The dataset of each named table |
| `kubeAgentsBillingExportJobs` | `bigquery.jobs.create`                                                                            | The job project                 |

The predefined roles `roles/bigquery.dataViewer` and `roles/bigquery.jobUser` carry more than these five permissions, so the install does not use them. Keep the two role ids as written: the hourly role watch expects the job role under that id and reports any other role beyond the read-only set.

A custom role can be granted only in the project or organisation that owns it. The read role is therefore created in each project that holds a named table, and the job role in the job project.

The BigQuery API must be enabled on the job project. The composition enables it when it manages that project.

### When another team owns the export's project

A billing export often lives in a project the installer does not administer. List the projects the apply may create roles in:

```hcl
billing_export = {
  # ...
  manage_iam_in_projects = ["my-management-project"]
}
```

The `billing_export_grants_to_make` output then lists what is left for each other project's owner: the role id, its permissions, the member, and whether the binding goes on a dataset or on the project. For a dataset, the owner creates the role and grants it in BigQuery:

```bash
gcloud iam roles create kubeAgentsBillingExportRead \
  --project=<BILLING_PROJECT> \
  --title="Billing Export Read (kube-agents)" \
  --permissions=bigquery.datasets.get,bigquery.tables.get,bigquery.tables.getData,bigquery.tables.list
```

```sql
GRANT `projects/<BILLING_PROJECT>/roles/kubeAgentsBillingExportRead`
ON SCHEMA `<BILLING_PROJECT>.<DATASET>`
TO "serviceAccount:<PLATFORM_SERVICE_ACCOUNT_EMAIL>";
```

### When a second install shares a project

The two role ids are fixed. The composition creates the read role in each project it manages that holds an export table, and the job role in the job project when it manages that project. It does not take over a role that already exists.

When another install has already created a role in a project, leave that project out of `manage_iam_in_projects` for the second install. The `billing_export_grants_to_make` output then lists, for each role, its id, its permissions and the second install's service account to bind. A role that is already there needs only the grant. A role the other install did not create in that project is still for the project's owner to create.

The install that created the roles owns them. Destroying that install, or setting its `billing_export` to null, deletes the roles the second install is bound to.

## Reading through a view

A view over the export is the one control over which projects and columns an answer covers.

- Put the view in a dataset of its own and grant the read role on that dataset only. A view beside the export would let the service account read the raw export too.
- Authorise the view on the export's dataset, so that BigQuery reads the export for it.
- Keep the export's column names. The queries expect them.
- Expose the export's partition time as a column, and name that column in `partitionColumn`.
- List every table the view reads in `viewSources`. The broker refuses a query whose dry run reports a table outside the view and that list, so a view changed to read another table is refused until you list it.

An install that names views for both tables needs no `acknowledgeWholeAccount`.

## Cost of the queries

With on-demand pricing in the job project, `maxBytesBilledPerQuery` bounds the cost of one query and `maxBytesBilledPerDay` bounds a day. With a reservation the project is not billed by bytes, so the two limits bound scanning and the reservation bounds spend.

The broker reads the day's total from BigQuery's list of its own jobs and keeps it for 30 seconds. Queries that start within that time can take the day's total past the limit, each by at most the per-query limit. The broker runs at most two queries at once per broker pod and refuses the next.

A [BigQuery custom quota](https://cloud.google.com/bigquery/docs/custom-quotas) on the job project holds whatever the broker does. Set one as well.

## The queries

| Query                           | Answers                                                                                    | Table    |
| ------------------------------- | ------------------------------------------------------------------------------------------ | -------- |
| `cost_by`                       | Cost over a range of usage dates, by project, service, SKU, location, day or month.        | Standard |
| `invoice_month_cost_by`         | Cost for one invoice month, with the same groupings.                                       | Standard |
| `credits_by_type`               | Credits over a range of usage dates by type, beside cost and net.                          | Standard |
| `invoice_month_credits_by_type` | Credits for one invoice month by type, beside cost and net.                                | Standard |
| `gke_cost_by`                   | GKE cost by cluster, namespace or workload, per project, from GKE cost allocation labels.  | Detailed |
| `gke_workload_cost`             | The cost of one named GKE workload, by day and SKU, with its project and cluster location. | Detailed |
| `top_cost_lines`                | The largest cost lines over a range of usage dates, up to 100.                             | Standard |

Every answer carries three amounts for each line: cost before credits, credits, and the net of the two. Cost is the export's cost column, which is already at your negotiated prices. Each answer also carries the currency, the cost type (so tax and adjustments stay apart from usage), and the latest load time the query saw.

A date range is a range of usage dates in Pacific time, as in Google's invoice reconciliation queries. Only the two invoice-month queries are meant to match an invoice. A range is at most 366 days and reaches back at most 400 days. A figure for the current month is partial, because the export has no delivery guarantee.

## Limits

- One billing account: the setting takes one standard table and one detailed table.
- Only the platform agent reads billing data. A task routed to a specialist profile gets no billed figures.
- Google can change the export's schema. A query that names a renamed column fails until a release fixes it. An install that reads through its own view can repair the view first.
- For an export inside a VPC Service Controls perimeter, the perimeter must admit BigQuery calls made from the cluster under the platform service account.
