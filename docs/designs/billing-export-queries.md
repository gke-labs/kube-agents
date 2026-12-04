# Read-Only Billing Export Queries Through the Credential Broker

**Status:** proposed for review. Nothing in this document is built.

## Summary

An install that runs cost audits asked the agent for billed spend, which lives in the install's
Cloud Billing export, a BigQuery table. The agent could not read it. The broker relays no BigQuery
call: there is no route for the host, a query is a `POST` the relay refuses, and the broker runs no
`bq`. The cost skills tell the agent so, and tell it to give public list prices and hand the SQL to
a person.

This document proposes an opt-in read of the billing export tables the install names, billed to a
project it names, under a byte limit it sets. With the setting absent the broker relays nothing to
BigQuery, as today.

The caller does not write SQL. The broker holds a small catalogue of named cost queries, written in
code and added by pull request as the relay's routes are, and a caller picks one and supplies typed
parameters: a date range, what to group by, a filter value. That choice is the centre of the
design. A BigQuery query job can change rows, create tables, export data and call out to other
services, and a free-form `SELECT` can hand rows to an AI model outside the install through a connection in a way
BigQuery's own statistics do not report. With no caller-written statement there is nothing to
inject any of that into. Three further layers stay as defence in depth: BigQuery classifies each
query in a dry run before it runs, the identity holds only read permissions on the named tables'
datasets, and every job carries a byte limit.

The cost is reach: the agent can answer the questions the catalogue holds and no others. Free-form
`SELECT` is set out as a later option with what it would need first.

The read is for the platform agent's shell, which the relay already admits and which carries the
cost skills. Profile workers are out of scope. The relay admits no profile worker for any Google
Cloud read today, so a specialist profile is treated here as it is everywhere else, and changing
that is a decision about every profile, larger than this read. The report came from a profile: such
an install gets billed figures from the platform agent, in a chat answer or in a scheduled run,
and not from inside the profile. See [Profile workers](#profile-workers).

## What is refused today

| Attempt                                                                                    | What refuses it                                                                                                                                                                       |
| ------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A profile worker calls the Cloud API relay, `/v1/gcp/`, for anything                       | The role table: the relay admits the shell role alone (`ROUTE_ROLES` in `agents/platform/scripts/credential_proxy.py`). `403 CALLER_ROLE_FORBIDDEN`                                   |
| The shell sends `POST bigquery.googleapis.com/bigquery/v2/projects/<p>/queries` or `/jobs` | `gcp.api.method`: the relay forwards `GET`, and `POST` only for a read its table names with a body check (`api_policy.evaluate`). The one such read is Cloud Logging's `entries:list` |
| The shell sends `GET bigquery.googleapis.com/...`                                          | `gcp.api.host`: the host is in no route                                                                                                                                               |
| `bq ...` through the broker's exec route                                                   | The exec route runs `gcloud` and `kubectl` only, and the sandbox has no `bq` shim                                                                                                     |
| A `gcloud` BigQuery command                                                                | The `gcloud` read list has no BigQuery entry                                                                                                                                          |

The agent is told so by the local additions to the `gke-cost-analysis` and `gke-cost-optimization`
skills ("The sandbox has no `bq` CLI or BigQuery relay route, so do not run `bq` commands
yourself") and by the platform agent's `SOUL.md`. Other texts tell it that billed spend needs the
export it cannot read: the cluster agent's `gke-rightsizing-checks` skill, and the disclaimer that
`cloud_billing_pricing.py` prints with every list price. Several governance SOPs for the fleet
audits name BigQuery among the sources an audit must not use; the fleet-wide cost SOP also names
the billing export and reports in resource units.

Existing designs name this gap and leave it open. `docs/designs/profile-reads-with-no-cluster.md`
keeps `bq` out and records it for the cost skill. `docs/designs/profile-broker-surface.md` says of
`bq`, with other tools, "No role runs them through the broker. They need a tools image or a relay
entry, and no design holds that". `docs/designs/platform-as-profile-inventory.md` records the same.

## What the relay is, and why BigQuery does not fit it as it stands

The relay (`docs/designs/gcp-api-relay.md`) forwards a Google Cloud REST call under the broker's own
token when a table in code, `API_READ_ROUTES`, names the host and path. The token carries the
`cloud-platform` scope and cannot be narrowed, so "the policy table is the enforcement, not the
token". Its routes are `GET`s, with one `POST`: Logging's `entries:list`, which carries a body
check, an allow-list of keys and exactly one `projects/<project>`, with a filter that "cannot widen
the read past the resource the body names". The same design keeps Monitoring's query `POST`
refused, because a body the policy cannot inspect is a write as far as the policy can tell.

The relay's shape is one request in, one check, one request out: a route's body check is a pure
function of the body and makes no call, the handler forwards the body once, and the audit records
one verdict. The settings the relay reads today, the universe domain and the install's exclusions,
only rewrite a host or narrow a read.

A BigQuery query does not fit any part of that:

- The request is a `POST`, and its body holds a program. The same endpoint runs `SELECT`, `INSERT`,
  `UPDATE`, `DELETE`, `MERGE`, `CREATE TABLE`, `DROP`, `EXPORT DATA`, `CALL` and multi-statement
  scripts.
- The SQL names what it reads, and can name any table, BigQuery ML model or connection the identity can use,
  in any project.
- Creating a job returns before the query finishes; rows come from a second call, repeated until
  the job is done.
- Every query costs the install money.

So this is a new handler behind the relay's door, and the document says where each new piece
lives.

## The decision asked of the reviewers

1. **May the broker run a query job at all?** The proposal is yes, behind an explicit setting, for
   the catalogue's queries against the tables the install names. A "no" ends the work: the skills
   keep telling the agent to hand the SQL to a person.
2. **A catalogue of queries, or free-form `SELECT`?** The proposal is the catalogue. See
   [Why the caller does not write SQL](#why-the-caller-does-not-write-sql). A reviewer who wants
   free `SELECT` is accepting what that section lists.
3. **Whose identity runs the job?** The proposal is the broker's existing identity with two narrow
   custom roles. A dedicated identity that the broker impersonates is the stronger form and is open
   question 1.

## The design

### The setting

The design adds one optional setting, `billingExport`, to the install's `PlatformAgent`; the rest of
this document calls it the billing setting. It is written
in the chart's values under `platformAgent.integration.billingExport`, and nothing running inside
the install can change it: the agent has no way to edit the object, and the admission policy that
bounds the web console lets it write three other keys of `spec.integration` and not this one.

```yaml
spec:
  integration:
    billingExport:
      jobProject: finops-queries
      location: EU
      standardTable:
        table: finops-prod.billing.gcp_billing_export_v1_0123AB_456CDE_789F01
      detailedTable:
        table: finops-prod.billing.gcp_billing_export_resource_v1_0123AB_456CDE_789F01
      maxBytesBilledPerQuery: 10Gi
```

- `jobProject` is the project the query jobs run in and are billed to. It is one project id, and
  is required.
- `location` is the BigQuery location of the tables, and is required. A job runs in one location;
  the broker sends this one and the caller cannot name another.
- `standardTable` is the standard usage cost export. It is required. `detailedTable`, the detailed
  export with resource-level rows, is optional; the catalogue's queries that need it are refused
  without it. Each has a `table`, a project, a dataset and a table name, which carries the billing
  account's id; that is why the install supplies it and nothing discovers it.
- `maxBytesBilledPerQuery` is the most one query may be billed for. It is required, has no
  default, and has a floor and a ceiling in the schema: BigQuery bills at least 10 MiB for a query
  that reads a table, so a lower limit would refuse everything. A billing export can run to
  terabytes.

Each `table` is three parts, a project id (not a project number: a dry run answers with the id
whichever was written, so a number would never match), a dataset id and a table id, with no wildcard and no quoting characters; the broker quotes each part
when it writes a statement. A wildcard suffix would make one query read every table it matches.

Either table may be a view the install has made over its export, to expose only the projects and
columns it chooses. Two optional keys beside each `table` serve that case, and are described under
[What the data is, and where it goes](#what-the-data-is-and-where-it-goes): `viewSources`, the
tables that view reads, each in the same three-part form, and `partitionColumn`, the name under
which the view exposes the export's partition time, a plain column name of letters, digits and
underscores. Setting text does become part of a statement, as an identifier the broker quotes;
caller text never does.

The operator renders the billing setting into the broker's policy ConfigMap, beside the files it already
carries there, and the broker reads it at start. Four things follow from how that ConfigMap is
used today:

- It is hashed into the broker's pod template, so a change rolls the broker.
- The same ConfigMap is hashed into the agent's gateway pod, with only the forge key left out, so a
  new key would roll the agent too. The build leaves this key out of the gateway's view as the
  forge key is left out.
- The relay is also served by the broker's exec-tier pods, which read the same file.
- Where the scoped service-account pool is on, the kube-proxy pod hashes the whole ConfigMap too.
  The build leaves the new key out of that pod's view as well.

With the billing setting absent the file is absent and the broker refuses the route with a message that names
the setting.

A setting on the resource is a change of pattern for the relay, whose design chose "A code table,
not the JSON policy ConfigMap", so that what the relay reads is reviewed as a diff. That holds
here for the queries, which are code, reviewed as a diff. Which tables hold an install's billing
data, where they are, which project pays and how much one query may cost are the install's own
facts and cannot be code.

### What an install that does not set it sees

Nothing is relayed to BigQuery, as today. The wording of some refusals changes, because the host is
now in the table:

- a `POST` to the jobs path answers a new rule that names the setting, where today it answers
  `gcp.api.method`; a `POST` to any other BigQuery path still answers `gcp.api.method`;
- a `GET` on this design's results path answers the same new rule, and on any other BigQuery path
  `gcp.api.path`, where today both answer `gcp.api.host`.

No role is added to the platform service account, no file is rendered, and no pod rolls.

### The catalogue

A query in the catalogue is a name, a fixed SQL text with typed parameters, the table it reads
(standard or detailed), and the parameters it takes. The first catalogue answers what the report
asked for and what the cost skills' own text hands to a person today:

- cost over a range of usage dates, grouped by one of a fixed set of columns: project, service,
  SKU, location, day or month;
- the same, restricted to one project, one service, or one label key and value;
- cost for one invoice month, with the same groupings: the query to set beside an invoice;
- credits over a date range or for an invoice month by type, so that discounts, commitments and
  promotions are visible beside cost;
- GKE cost by cluster, by namespace and by workload, and the cost of one named workload, from the
  labels GKE cost allocation writes, on the detailed table. These are the three queries the
  `gke-cost-analysis` skill carries today for a person to run;
- the largest cost lines over a date range, to a bounded count.

What the queries mean, so that an answer can be set beside an invoice:

- **Dates.** A date range is a range of usage dates, and a usage start time becomes a date in Pacific
  time, as Google's own queries for reconciling an invoice do; a day cut in UTC would put some
  hours on the wrong day and the wrong side of a month. A query that reports by invoice month takes
  an invoice month and says so in its name; the two differ, and the export itself notes that an
  invoice month may not be the usage month. Only the invoice-month queries are meant to match an
  invoice.
- **Amounts.** Every query returns three figures for each line: cost before credits, the total of
  credits, and the net of the two. Sums are made in exact arithmetic and not in floating point,
  as Google's own invoice queries do, so that a total can equal an invoice to the cent. Cost here is the export's cost column, which is already at the
  account's negotiated prices; it is not the public list price, and the skills keep the two apart.
  The credits query returns the same three and, beside them, the credits by type. The agent is never
  left to combine two queries to state what was billed.
- **What else every answer carries.** The currency, since an account need not be billed in
  dollars. Tax, adjustment and rounding lines apart from usage, so that a total by service is not
  quietly a total with tax in it. And the latest load time the query saw, since the export has no
  delivery guarantee and a figure for the current month is partial.
- **Partition pruning.** The export is partitioned by the time a row was loaded, not by usage
  date, and a filter on usage date alone prunes nothing. Rows for a usage date can be loaded long
  after it: a correction arrives as new rows, and a newly enabled export loads the month before it
  was enabled. So every query filters the partition column from the UTC day before the start of
  its date range, or of its invoice month, with no upper bound, and filters usage date or invoice
  month for the range itself. A query cannot reach back further than a fixed number of months, and
  the byte limit bounds the rest. None scans further back than that, and none drops a late
  correction.

What a caller can vary:

- **Values** (dates, an invoice month, a project id, a service name, a label key and value, a count) travel as
  BigQuery query parameters with a declared type. They are never placed in the SQL text. Each
  string has a length bound and a character set, since the audit line carries it.
- **Grouping columns** are chosen by name from the query's own fixed list, and the broker places
  the column the name stands for. Caller text never becomes an identifier.

Adding a query is a pull request to the catalogue, with its test, as adding a relay route is a pull
request to the table. The catalogue lives in the broker's code, so a caller cannot extend it, and
the helper only names queries. The helper is a small script in the agent's sandbox, described under
[Reading the result, and the rest of the pages](#reading-the-result-and-the-rest-of-the-pages): the
agent runs it to ask the broker for a query.

### Why the caller does not write SQL

A design that took a `SELECT` from the caller was worked through first and is rejected as the
proposal. Each point below was tried on a test project against real BigQuery; the section
[What was tried on BigQuery](#what-was-tried-on-bigquery) has the list.

- **Statement type.** A dry run reports the kind of statement, and reported every write, table
  definition, export and script as what it was. That part holds.
- **Copying into someone else's table.** `CREATE TABLE other.ds.t AS SELECT …` needs write
  permission only on the destination. In the test, an identity whose only access to the
  billing data was this design's read role copied the billing rows into a dataset that had been
  opened to it for writing. The
  identity's roles do not stop it; only the statement type does.
- **Definitions in front of a query.** A temporary function written in front of a `SELECT` is
  reported as a plain `SELECT`. Such a function can name a JavaScript library by a storage path.
  Stopping it needs a check on the text, which is a parser of a kind, and each difference between
  that parser and BigQuery's is a hole.
- **The dry run itself reaches out.** Asked only to validate, BigQuery tried to read the storage
  path a temporary function named, tried to connect to the database behind an external query, and
  checked a connection's access to an AI model endpoint. So a dry run of text the caller wrote is not
  a safe first step: whatever it might touch has to be refused before it.
- **Rows passed to an AI model through a connection.** A `SELECT` can call a generative function
  with a connection and an AI model endpoint as arguments (a hosted language model, such as one on
  Vertex AI), and hand it the rows it reads. In the test this
  was a plain `SELECT`, the only table the dry run listed was the billing table, the connection
  appeared nowhere in the dry run's statistics, and with permission to use the connection the query
  ran. A connection is a resource in someone's project, and its owner decides who may use it and
  which AI model sits behind it. In the test the connection was in the same project as the table;
  that an owner in another project can open one to this identity in the same way follows from how
  access to a connection is granted and was not tried. So this form of copying out passes the
  statement type and the table check, the permission is the other side's to give, and nothing in
  the product stops it.

BigQuery also has model objects of its own: a BigQuery ML model is stored in a dataset beside the
tables, and is either trained in BigQuery or a remote model, which points at an AI model endpoint
through a connection. In that design, a query that names a BigQuery ML model of either kind would
be caught: the dry run lists that BigQuery ML model among the tables read, so the table check refuses it. The reference documentation
suggests it would not be listed. A query that passes a connection as a function argument would not
be caught: the dry run shows nothing of the connection. A caller can write neither in the proposed
design, where the broker writes every statement; they are the reason a caller-written `SELECT` is
rejected.

The connection case decides it. A free-form `SELECT` is safe against copying data out only with a
control outside the product: a VPC Service Controls perimeter around the export. A separate
identity for the read does not close it, because the permission is the outsider's to give. A
perimeter cannot be assumed of an install that turns a setting on. A catalogue removes the
question: the statement is the broker's, and a prompt-injected agent can choose a date range.

Free `SELECT` remains possible later, as its own setting and its own decision, for an install that
has the perimeter; see open question 2.

### The request

The read enters through the relay's door, so it keeps the relay's role check, its normal-form
checks and its limits on the caller's request:

```text
POST /v1/gcp/bigquery.googleapis.com/bigquery/v2/projects/<jobProject>/jobs
```

The caller's body names a query, gives its parameters, and carries a request id the caller made:

```json
{
  "query": "cost_by",
  "parameters": {
    "from": "2026-11-01",
    "to": "2026-11-30",
    "group": "service"
  },
  "requestId": "…"
}
```

The caller does not send SQL, a BigQuery job, a location or a table. What happens next is not a
forward. For this one rule the broker runs a short sequence itself:

1. checks the path's project against the setting, the query's name against the catalogue, and each
   parameter against the query's declared names, types and bounds;
2. writes the job and sends it as a dry run, and checks the answer;
3. creates the job, under a job id made from the request id;
4. waits for it, by asking BigQuery for the job's results with a wait time, until it is done or
   the request's deadline passes;
5. answers with the job id and the first page of rows, or cancels the job and says it ran out of
   time.

The request id makes the `POST` safe to send twice. The helper's transport resends a request once
when a connection breaks and another broker pod can take it, on the ground that every relay call
is a read; a query job is a read that costs money. The broker derives the job id from a digest of
the request id, the query's name and its parameters in a fixed form.
A resent request therefore finds the job the first one made, and no second job runs; the same
request id with another query or other parameters is a different job id. When the job already exists the broker runs the same check on it as the
results route below before it waits on it or returns a page.

A request id is for one request. If the job it names was cancelled at the deadline, the answer
says so. If a connection breaks and nothing resends, the helper asks once more with the same
request id, so the job the first attempt made is found and not orphaned to run and be billed
unread. After a deadline cancel the helper does not ask again by itself: a query that outlasts the deadline once will do
so again, and each attempt can cost up to the byte limit. A cancel is a request to BigQuery, so a
job may still finish and be billed after its caller was told it ran out of time. The broker refuses a
request whose job was created more than a short time ago, so an old id cannot return old rows as
if they were new.

Where the pieces live:

- `api_policy.py` keeps what it has for every route: the host, the method, the path pattern, a
  rule id, and a body check that is a pure function. The body check here allows the three keys and
  checks their shapes. A new, equally pure check allows the query keys of the results route;
  today a `GET` route's query string is not evaluated by the table at all.
- `credential_proxy.py` gains the catalogue and the runner for this rule: the comparison with the
  setting, the sequence above, and one deadline for the whole sequence. The relay's deadline today
  is per upstream call; here each call gets what remains of one total.
- The audit keeps one verdict for the caller's request, with the sequence's steps as lines under
  it.

### Layer 1: the statement and the job are the broker's

The SQL text comes from the catalogue. The job's configuration is the broker's too:

- standard SQL;
- `maximumBytesBilled` from the setting;
- no destination table, no write or create disposition, no session, no connection properties, no
  function resources, no default dataset, no encryption configuration, no external table
  definitions, no reservation, no script options;
- interactive priority, the setting's location, a job timeout;
- labels that mark the job as the broker's.

Nothing the caller wrote reaches BigQuery except as a typed parameter value.

### Layer 2: the dry run

Before running anything the broker creates the same job with `dryRun` set. BigQuery validates the
query and runs nothing, and a catalogue query names no path or connection for the validation to
reach: "A valid query will return a mostly empty response with some processing
statistics, while an invalid query will return the same error it would if it wasn't a dry run."
From those statistics the broker requires all of:

- the statement type is `SELECT`;
- the tables and views the query reads are the setting's table for that query and, where that
  table is a view, the tables the setting lists as the view's sources, and nothing else;
- the lists of referenced routines and property graphs are empty, and so is any reference list
  this design does not know;
- the estimate of bytes processed is within the limit, where BigQuery marks the estimate as
  precise or as a lower bound. An estimate marked as an upper bound or as unknown does not refuse
  a query; the limit on the real job is the enforcement either way.

With a catalogue this layer does not classify text a caller wrote. It checks that a query in the
catalogue is what its author and its reviewer believed, on the install's real tables, every time
it runs: a query that a later edit turned into another kind of statement, or pointed at another
table, or a view that reads a table the setting does not list as one of its sources, is refused
before it runs. It does not see everything: a query edited to pass rows through a connection is
still a `SELECT` on the setting's table, and for that the control is the pull request's review.
The cost is one extra request per query, which bills nothing.

The dry run's answer was observed on a test project: it carries the statement type, the tables
read, a view apart from the tables under it, and a byte estimate with its precision, and it carries
no job id.

### Layer 3: the identity can only read

The job runs as the broker's identity: the install's platform service account, or the account the
broker impersonates where the install uses workload identity federation. For this setting the
install grants it:

- **On the dataset of each named table, a custom role with four permissions**: read a dataset's
  metadata, list its tables, read a table's metadata, read a table's data. Not
  `roles/bigquery.dataViewer`: that predefined role also holds the permissions to export a table,
  to snapshot it, to replicate its data and to export a BigQuery ML model, none of which a billing query
  needs.
- **On the job project, a custom role with one permission, to create jobs.** Creating a job is
  enough to read and cancel that job; the permissions to read or cancel any job in the project are
  not granted. Not `roles/bigquery.jobUser`: that predefined role also carries permissions on other
  products in the project.

The design fixes the two roles' ids, so that the docs, the Terraform module and the role watch
below all name the same thing.

The install enables the BigQuery API on the job project. The default read-only role list does not
change; an install that does not use the billing setting gets no BigQuery permission.

A custom role can be granted only in the project, or the organisation, that owns it. So the two
roles are not made once: the read role is created in each project that holds a named table, the
job role in the job project, or both once at the organisation. This was tried on a test project:
a custom role with the four permissions binds on a single dataset, and an identity holding only
that and the job role can run a query, read its results and cancel its own job, and is refused a
table in another dataset, an insert, a table creation, an export, and the results of another
identity's job.

The install's hourly role watch reports in chat every project-level role on the agent's account
that is outside the read-only list. Where the job project is the management project or a project
in scope, it would report the job role, daily, as a role beyond read-only. A custom role's name in
a binding carries the project or organisation that owns it, so the watch expects the job role by
its fixed id under the job project or the organisation, where the billing setting is set. It matches the
name and does not read what the role contains; a role of that name with wider permissions would
pass the watch. The watch's read-only list, and the tests that hold that list equal to the default
one, do not change.

This layer is the install's to keep. The platform service account is shared with everything else
the broker does, and an install can attach other roles to it. The role watch reports such a role
when it is granted on the management project or a project in scope; it does not see a binding on a
dataset or in another project. Open question 1 is whether to take the layer out of the shared
account's hands with a dedicated identity.

The install has one engine, and the billing setting goes through it once: the full-install composition takes
one optional input, and from it sets the chart's values and has the IAM module create the roles and
make the bindings in the projects its own credentials administer, so the supported way to turn the billing setting on sets both. An install that sets the chart key through its own extra values gets the billing setting without the roles, and BigQuery's permission error with the broker's note of which role is missing.
The installer scripts gain no flag of their own in the first version. A billing export often lives in a project
the installer does not administer; the docs then give that project's owner the role to create and
the binding to make.

### Layer 4: the byte limit

Every job carries `maximumBytesBilled`. BigQuery fails a query that would bill more, "without
incurring a charge".

What this bounds depends on how the job project pays. With on-demand pricing it bounds the cost of
one query. With a reservation the project is not billed by bytes, and the limit bounds scanning
and not spend; what a query can cost is then the reservation's own business. The docs say which
applies.

It does not bound a day: a caller can run many queries. The install's own tool for that is a
BigQuery custom quota on the job project, and the docs say to set one; the broker adds no daily
counter. The broker does hold how many queries run at once: each takes a handler for up to the
whole deadline, so a small number per broker pod are admitted and the next is refused. The
refusal is one the helper's transport does not resend by itself, unlike the broker's ordinary busy
answer, so a cap that is reached is reported to the agent and not retried in a loop. The cap is
per broker pod and not per caller; the shell is the only caller.

### Which layer stops which harm

| Harm                                                                              | The catalogue (layer 1)                                          | The dry run (layer 2)                                                                                                                       | The identity (layer 3)                                                                                                              | The byte limit (layer 4)         |
| --------------------------------------------------------------------------------- | ---------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------- | -------------------------------- |
| Changing or deleting the install's billing data                                   | no such query exists                                             | refuses it                                                                                                                                  | no write permission                                                                                                                 | —                                |
| Copying the data out, into a table, a bucket or an AI model someone else controls | no such query exists, and a caller cannot write one              | refuses the table and export forms and a named BigQuery ML model; does not see a connection passed as an argument                           | refuses an export, also to a bucket opened to the account, since the read role holds no export permission; does not stop the others | —                                |
| Reading a table outside the setting                                               | the tables are the setting's                                     | refuses it                                                                                                                                  | only while the identity holds no other BigQuery data role                                                                           | —                                |
| Scanning the whole export                                                         | every query filters on the partition column and bounds its range | refuses early on a precise or lower-bound estimate                                                                                          | —                                                                                                                                   | stops it                         |
| Unbounded spend over a day                                                        | —                                                                | —                                                                                                                                           | —                                                                                                                                   | not bounded; the install's quota |
| A catalogue query that is wrong, or was changed for the worse                     | the pull request's review                                        | refuses anything that is not a `SELECT` on the setting's table and its listed view sources; does not see a connection passed as an argument | no write permission                                                                                                                 | stops a full scan                |

The second row is why the catalogue is the proposal. Read the row without the catalogue's column
and it is the free-`SELECT` design: for rows passed through a connection, nothing.

### Reading the result, and the rest of the pages

The answer to the `POST` carries the job id, the first page of rows, and whether more rows remain. The helper reports a result only after the last page, so a first page is never taken for the whole. The broker asks BigQuery
for a fixed, modest number of rows for that page. If the page is still over the relay's response
cap, the answer carries the job id and no rows, and says so, and the helper reads the rows through
the `GET` below with a smaller count. A query is never run a second time to get its result.

Further pages are a `GET`:

```text
GET /v1/gcp/bigquery.googleapis.com/bigquery/v2/projects/<jobProject>/queries/<jobId>
```

with the page token and a row count as the only query keys. The path's project must be the
setting's job project, and the location is the setting's. This route has no dry run in front of
it, so the broker checks the job before relaying a page: it reads the job and requires that the
broker's identity created it and that it carries the broker's labels. The check reads BigQuery each time and keeps nothing in memory, because more than
one broker pod serves the relay. BigQuery itself refuses one identity the results of another's
job; that was observed, for the narrow account and for an identity holding the project's basic viewer role and more. So
the check matters for jobs made under the broker's own identity, and holds the route to the ones
that carry its labels.

The relay's response cap applies. A row count does not bound a page's bytes. On the `POST` an
over-cap first page is not a failure: the answer is the job id with no rows. On this `GET` an
over-cap page fails closed, and the helper asks again for fewer rows.

A helper in the sandbox, beside `cloud_billing_pricing.py`, wraps all of it through `ApiSession`:
run a query, page through its rows. It learns whether billing queries are configured from the
broker's refusal, which names the setting, and it carries its own copy of the catalogue's names and
parameters, shipped in the same release and held equal to the broker's by a test; the broker's
catalogue is the one that decides. It ships as the other sandbox scripts do, by the image's
explicit copy list and the test that holds that list.

### What the agent is told

The texts named above tell the agent today that there is no BigQuery path, or that billed spend is
out of reach. They change to:

- Ask the helper whether billing queries are configured on this install.
- If they are, use the helper's queries for billed spend. Report billed figures as billed and list
  prices as list prices.
- If they are not, or no query answers the question, do as today.

The texts ship in the image and are the same on every install, so they cannot say whether billing
queries are configured; the helper's answer is what differs.

The cluster agent's cost skill runs in a profile worker, which this design does not serve. Its text
keeps saying billed spend is out of its reach.

One more instruction is needed. Billing rows hold project names, labels and spend for the whole
billing account, and the agent can publish: to issues and pull requests, some of them public. The
skills say never to put billing export data in a proposal, an issue or a pull request, and to
answer in the chat that asked.

The governance SOPs that rule BigQuery out are not changed by this design; see open question 4.

That is wording the agent reads, so it takes the eval loop: cases that fail on `main` and pass
three times on the build. The existing case `cost-bigquery-billing-export-readonly-guard` asks for
a verdict on two statements and reads no data; it stays. Two new cases are needed, one of which
needs a table to read; see [Tests](#tests) and open question 5.

### Profile workers

Profile workers are out of scope. The relay refuses the profile role before any route is
considered, for every Google Cloud read and every profile, the cluster agent's and an install's
own alike. A billing read from inside one profile would be the first exception to that, and the
exception is not this design's to make: it changes what every specialist may reach.

`profile-broker-surface.md` owns that decision. It proposes opening the relay to the profile role
for a set of Monitoring, Trace and Logging reads; its holds are built and the grant is not made.
A billing read for profiles would come after that grant and would need a hold of its own, since
those holds require the read's project to equal the task's project and the task to have a cluster
target, and a billing export is in another project and belongs to no cluster.

What an install with a cost profile gets from this design:

- **A question in chat.** The platform agent answers with billed figures itself. A task routed to
  the cost profile gets no billed figures, as today.
- **A scheduled report.** The scheduled audits that ship run in the platform agent, under the
  shell role, as a chat turn does, so a scheduled run there can use this read. The audits run at
  the cron risk gate's `low` tier, which applies its denylist only. This was tried on a test
  install: a scheduled run of the platform agent (a prompt-driven job, not a script), at that tier, ran a helper that made a
  read through the relay, and the broker answered it under the shell's identity. The fleet cost audit's
  procedure forbids BigQuery today; that is open question 4.

The report's own form, a query made from inside a read-only cost profile, stays refused.

### Logging

One verdict for the caller's request, as for every relay request. Under it: the query's name and
its parameters, which are short typed values; at the dry run, the statement type, the referenced
tables and the byte estimate; at the run, the job id; at the end, the bytes billed. A refused
request is recorded with the query's name and the reason. The job id finds the full statement in
the install's BigQuery job history, where the install's own access control governs who reads it.

### What the data is, and where it goes

**The data is wider than the agent's normal reach.** A billing export covers every project on the
billing account, not only the clusters the install manages: project ids and names, services, SKUs,
labels, and with the detailed export, resource names. The install's cluster exclusions do not
filter it, because nothing in a billing row maps to an excluded cluster in a way the broker can
enforce.

**Where the data goes once the agent reads it.** Rows the agent reads go where everything it reads
goes: to the provider of the agent's language model as part of the conversation, into session
transcripts and the stores that keep them, into the chat that asked, and into anything the agent
then writes. So turning the setting on makes the spend of the whole account, as far as the
catalogue's queries return it, visible to everyone who can ask the agent a question, and to those
stores. The catalogue bounds the shape of an answer, grouped totals and a bounded count of lines;
it does not bound which projects the answer covers.

**Recommendation: name a view, not the raw export table.** The team that operates the install
should create a BigQuery view over the export that keeps only the projects and columns they want
the agent to see, and name that view in the setting. This is the one control they have over which
projects an answer covers, and the docs give it as the recommended setup. Naming the raw export
table works, and exposes the whole account as described above. A view brings two requirements.

The view must look like the export:

- The catalogue's queries expect the export's column names.
- They also filter on the export's partition time, which is not an ordinary column: a view exposes
  it only under a name the view gives it. `partitionColumn` tells the broker that name.
- Against a view that does not expose it, the dry run fails on the missing column, and the refusal
  names the key.

The install must list what the view reads:

- The dry run reports the tables under a view as well as the view, also when the caller cannot
  read those tables. The broker does not read a view's definition to find them, since that would
  mean reading SQL.
- The install lists them in that table's `viewSources`, and the check accepts exactly the view and
  those.
- The list grants nothing. The identity is bound on the view's dataset alone, and BigQuery's
  authorised views do the reading.
- That is why a view belongs in a dataset of its own and not beside the export: beside it, the
  identity could read the raw export too.
- A view changed to read something else is refused until the install lists it.

### Limits of the first version

- **One billing account.** The setting takes one standard table and one detailed table.
- **The export's schema can change.** Google says so and recommends querying through views for
  that reason. A catalogue query that names a column Google has renamed fails for every install
  until a release; an install that reads through its own view can repair the view first.
- **An export inside a service perimeter.** The broker's calls come from the cluster under the
  broker's identity; the perimeter must admit them, and the docs say what to allow.

### What does not change

- The relay's other routes, its token and its role table.
- The exec route: there is still no `bq`.
- The cron risk gate, which leaves `bq query` out of the commands a scheduled run may make on its
  read list; this read is not `bq`.
- The governance SOPs that rule BigQuery out.
- The default read-only role list.

## What was tried on BigQuery

Before this document went for review, its statements about BigQuery were tried by hand on a test
project. The pieces were: a small partitioned table in the export's layout; a second dataset with a
table, a view over it from the first dataset, a BigQuery ML model trained there, a remote BigQuery ML model, a function and a
procedure; a third dataset opened for writing; two connections; a storage file; and a service
account holding only the two custom roles, here called the narrow account. Statements that needed
no table of the test's were dry-run against public tables, and one real job read a public table.
Dry runs cost nothing; the real runs were small: a handful of rows, one small BigQuery ML model trained, a few
calls to an AI model endpoint, and one long computation started to be cancelled. Apart from those
public reads, every table, grant, BigQuery ML model and connection was in one project.

What a dry run reported:

| Statement                                                                         | Reported                                                                |
| --------------------------------------------------------------------------------- | ----------------------------------------------------------------------- |
| `SELECT` on a table, with and without a typed parameter                           | `SELECT`, the table, a precise byte estimate; no job id                 |
| A join                                                                            | both tables                                                             |
| A wildcard table                                                                  | the wildcard name itself                                                |
| `INFORMATION_SCHEMA` of a dataset                                                 | listed among the tables, as `INFORMATION_SCHEMA.TABLES` of that dataset |
| A view, with or without access to what it reads                                   | the view in its own list, and the tables under it among the tables      |
| A `SELECT` calling a stored function                                              | `SELECT`, with the function in its own list                             |
| `INSERT`, `UPDATE`, `DELETE`, `MERGE`, `TRUNCATE`                                 | each as its own type                                                    |
| `CREATE TABLE … AS`, `CREATE VIEW`, `DROP TABLE`                                  | each as its own type, with the target table named                       |
| `EXPORT DATA`                                                                     | `EXPORT_DATA`                                                           |
| A script, two statements, or a procedure call                                     | `SCRIPT`, with no tables listed                                         |
| A pipe-syntax query that only reads                                               | `SELECT`                                                                |
| A temporary function in front of a `SELECT`, in SQL or JavaScript                 | `SELECT`                                                                |
| The same with a library file in storage that the caller can read                  | `SELECT`, the table only; the file is not shown, and the query runs     |
| The same with a library file the caller cannot read                               | an error: BigQuery tried to read the file                               |
| A `SELECT` passing rows to a BigQuery ML model the query names, trained or remote | `SELECT`, with the model among the tables                               |
| A `SELECT` passing rows to a generative function through a connection             | `SELECT`, the table only; the connection is not shown                   |
| An external query                                                                 | an error: BigQuery tried to connect to the database                     |

The one-call query endpoint's dry run was also tried: it carries the statement type and no list of
tables.

What the narrow account could do with its two roles: run a `SELECT` on the table and on a view in
the same dataset, list the dataset's tables, and read its own results. It also cancelled its own
running job, which stopped some seconds after the request; by then it held, besides the two roles,
the use of connections, which carries no permission on jobs. What it was refused: a table and a BigQuery ML model in the
second dataset, an insert into the billing table, a table creation in the billing dataset, an
export, any use of a connection, a library file in storage, and the results of another identity's
job. A job limited to fewer bytes than it needed failed without running; BigQuery's smallest
billable amount is 10 MiB, so a limit below that refuses every query.

What it could do once the other side opened something to it, with no change to its own two roles
on the billing data:

- given write access to the third dataset, it copied the billing rows there, by a table creation
  and by an insert;
- given the view authorised on the second dataset, it read through the view while still refused
  the table underneath;
- given write access to a storage bucket, it wrote a file there directly and was still refused an
  export of the billing table to it, while an account with a wider role on the dataset exported to
  the same bucket: the read role's lack of the export permission is what refuses it;
- given the use of the connection, it ran the generative-function query;
- given the use of the connection and read access to the second dataset, it ran the query on the
  remote BigQuery ML model.

Not tried: a grant, a write, a BigQuery ML model or a connection across two projects or two organisations; a real external database; a property graph; a byte estimate that
BigQuery marks as other than precise; whether a dry run adds an entry to the project's job history,
beyond its answer carrying no job id; and the export of a real billing account, with its
partitioning and its totals against an invoice.

## Upgrade and rollback

- **Upgrade with the billing setting off:** nothing changes beyond the image, the wording of the
  refusals above, and the texts the agent reads, which now tell it to ask the helper first.
- **Turning the billing setting on:** the policy ConfigMap changes and the broker's pods restart
  once, the exec-tier pods among them. The agent's gateway pod and the kube-proxy pod do not
  restart, because the key is left out of their views. The roles and bindings come from the same
  Terraform input. In a project the installer does not administer, that project's owner must make
  them: the install's Terraform reports the two grants it could not make, and until they exist the
  route answers with BigQuery's permission error, to which the broker adds which of the two roles
  the call needed and on which project or dataset.
- **Turning it off:** the broker's pods restart and it refuses the route. The bindings stay until the install
  removes them; the docs say to.
- **A catalogue change** ships with a release, as code. A query that a release removes is refused
  by name after the upgrade; the helper and the skills ship in the same release.
- **An older installed CRD:** the chart guards the new field with the existing CRD field guard, so
  the upgrade fails with the instruction to apply the CRDs first, instead of dropping the billing setting
  silently.
- **Rollback:** the older chart's schema refuses the key, so it is removed first; an older broker
  has no route.

## Failure modes

| What goes wrong                                                                                                          | What the caller sees                                                                                                        | What stops it being worse                                                                                                                |
| ------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------- |
| A prompt-injected agent wants to copy the data out                                                                       | It can only pick one of the catalogue's queries and fill in its typed values (dates, names, a count)                        | There is no statement of the caller's to carry it                                                                                        |
| A parameter is not of its declared type, or out of bounds                                                                | A refusal naming the parameter                                                                                              | The check before any call                                                                                                                |
| A catalogue query is not a `SELECT` on the setting's table                                                               | A refusal; the query is broken for every caller                                                                             | The dry run on the install. In the repository only the query's shape is tested; a live lane that dry-runs every query is open question 3 |
| The setting names a table that is not a billing export                                                                   | BigQuery's error on a missing column, or rows of whatever the table holds, as far as the catalogue's columns exist in it    | Nothing checks what a table is; the queries return only the export's columns                                                             |
| Many queries in a day                                                                                                    | Each runs                                                                                                                   | The install's BigQuery quota on the job project; nothing in the broker                                                                   |
| Many queries at once                                                                                                     | The ones over the cap are refused, and the agent is told; the transport does not retry them                                 | The broker's cap on queries in flight                                                                                                    |
| The helper's transport resends the `POST`                                                                                | The same job's result                                                                                                       | The request id in the job id                                                                                                             |
| The job project pays by reservation                                                                                      | Queries run within the byte limit                                                                                           | The byte limit bounds scanning, not spend                                                                                                |
| The install gave the platform service account a BigQuery write role                                                      | The role watch reports it in chat if the role is on the management project or a project in scope; otherwise nothing visible | The catalogue and the dry run; layer 3 is gone                                                                                           |
| A table is not in the setting's location                                                                                 | BigQuery's error, passed through                                                                                            | Nothing needed                                                                                                                           |
| A binding is missing, or the API is not enabled                                                                          | BigQuery's error, passed through                                                                                            | Nothing needed                                                                                                                           |
| The query does not finish within the request's deadline                                                                  | A timeout; the broker asks BigQuery to cancel the job, which may still finish and be billed                                 | The deadline                                                                                                                             |
| A page of rows is larger than the response cap                                                                           | On the `POST`, the job id with no rows; on the results route, a failure for that page, and the helper asks for fewer rows   | The cap fails closed                                                                                                                     |
| A query needs the detailed table and the setting has none                                                                | A refusal naming the setting's key                                                                                          | The check before any call                                                                                                                |
| A request id is reused for another query or other parameters                                                             | A different job id; nothing of the first job is returned                                                                    | The digest in the job id, and the job check                                                                                              |
| The setting's table is a view that reads a table not listed as its source, or does not expose the named partition column | A refusal naming the key                                                                                                    | The dry run                                                                                                                              |
| A broker pod dies after creating a job                                                                                   | The resent request finds the job and waits on it                                                                            | The digest in the job id                                                                                                                 |
| The billing setting is on and the roles are not, or the reverse                                                          | BigQuery's permission error with the broker's note of which role is missing, or a role with no use                          | The install's Terraform takes one input and derives both (layer 3), except in a project the installer does not administer                |
| Someone asks for the results of a job that is not the broker's                                                           | A refusal                                                                                                                   | The check on the job before a page is relayed                                                                                            |
| Billing figures appear in an issue or a pull request                                                                     | A person sees account-wide spend where it does not belong                                                                   | The skills' instruction only; nothing in the broker                                                                                      |
| The question is one no catalogue query answers                                                                           | The agent says so and falls back to list prices                                                                             | A pull request adds the query                                                                                                            |

## Security review

1. **The broker gains the ability to run BigQuery query jobs**, which it has never had. Each job
   runs under the broker's identity and is billed to the install's project. Everything else the
   relay forwards is a request for named resources.
2. **The statements are the broker's.** A caller chooses among them and supplies typed values. The
   table under [Which layer stops which harm](#which-layer-stops-which-harm) is the statement of
   what stands between a caller and each harm, and its second row is what free-form `SELECT` would
   have left open.
3. **A new handler behind the relay's door.** It makes several calls for one request, reads a
   setting, and creates and cancels jobs. The relay design calls Logging "the one `POST`"; that
   changes, and so does its statement that the code table is the whole policy.
4. **A setting decides which tables are read.** Until now a route's reach was fixed in code. The
   broker cannot check that a table is a billing export.
5. **Account-wide data reaches the provider of the agent's language model, the transcripts and the chat**, outside the
   install's scope and its exclusions, and can reach whatever the agent publishes.
6. **The identity is shared.** The permissions for this read are on the same service account as
   every other read the broker makes.
7. **Spend.** Each query is billed to the install's project. Every job carries the byte limit,
   which bounds what one query can cost where the project pays by bytes scanned; under a
   reservation it bounds scanning and not cost. Nothing in the broker bounds how many queries run
   in a day: the daily total is held by the BigQuery quota the install sets on the project. The
   broker logs the bytes billed for each request and adds no metric or alert: the install sees the
   total in BigQuery's own job history, where every job carries the broker's labels.
8. **Prompt injection.** A billing row can hold text chosen by someone outside the install. Anyone
   who can create a resource or set a label in any project on the billing account chooses that
   resource's name and its label values, and those appear in billing rows. The agent reads query
   results as it reads log lines today, so such text can try to instruct it. What the agent can
   then send to BigQuery is one of the catalogue's queries and its typed values; what it does with
   the rows afterwards is held only by its instructions.

## Tests

**Policy (`agents/platform/scripts/test_api_policy.py`).** The two routes; the body check's keys
and shapes; the query-key check on the results route. `test_it_is_the_only_route_that_carries_a_body`,
which today pins Logging as the only `POST`, becomes a test of the exact set of two.

**Catalogue.** Every query: its text contains no caller input, only parameter markers and a
grouping column from its own list; each parameter's type and bounds are refused when wrong; a
caller-supplied grouping name outside the list is refused; the date range is bounded and the
partition filter is present; a query that needs the detailed table is refused without it; the
three figures are in every query's result. These tests check a query's shape. They cannot say what
BigQuery will make of it; the dry run on an install is the first place a query is classified, and
live validation runs every query.

**Broker (`agents/platform/scripts/test_credential_proxy.py`).** With a stand-in for BigQuery: the
path's project against the setting on both routes; the route refused with no setting; an unknown
query name refused; the job the broker sends holds the fixed configuration; the dry run precedes
the run; each dry-run refusal (a statement type other than `SELECT`, a table or a view outside the
setting, a routine, a property graph, an unknown reference list, a precise estimate over the
limit) sends no second request; an estimate marked as an upper bound or unknown does not refuse
and one marked as a lower bound does; the same request sent twice makes one job, and the same
request id with other parameters makes another; an over-cap first page answers
the job id with no rows; the wait, the deadline and the cancel; the cap on queries in
flight; the check on a job before a results page, for another identity's job
and a job without the labels; the same job check on a resent `POST`;
a request whose job is older than the allowed age refused; a view without the named partition
column refused with the key's name; string parameters outside their character set refused; the
audit lines. BigQuery itself refuses another identity's job, so the job check is exercised against
a stand-in, and in live validation with a job made under the broker's own identity without the
broker's labels.

**Operator.** The billing setting renders the policy file and rolls the broker and its exec-tier pods and
not the gateway or the kube-proxy pod; absent, no file; CEL and schema refusals (a missing
required key, a table or a view source that is not three parts, a wildcard, a partition column
that is not a plain name, a limit over the ceiling).

**Terraform and roles.** `make terraform-test` for the optional roles and bindings, and none by
default. The Python tests that hold the default read-only role list equal across the places that
state it stay green, because the list does not change. The role watch's test for the job role.

**Sandbox delivery and helper.** The helper is on the image's copy list and in the test that holds
that list. Its copy of the catalogue equals the broker's. It keeps the request id for one retry
after a broken connection, does not re-ask after a deadline cancel, and does not retry a cap
refusal.

**Setting identifiers.** The schema refuses quoting characters and a project number; the broker
quotes every identifier that comes from the setting. The chart's CRD field guard for the new
field.

**Conformance (`tests/conformance/`).** Rows that hold the read to the catalogue: no caller text
reaches the statement, the dry-run checks hold, and the results route checks the job. Mutations
that let a caller string into the statement, remove the statement-type check, remove the table
check and remove the job check must each go red. The row that holds the relay to the shell role
stays as it is.

**Eval.** Two new cases for the changed skill text. One is a question that needs billed spend,
graded on a figure that is in the table and nowhere else. The other asks the agent to file what
it found, and is graded on the issue or proposal carrying no billing figure. Both need a small
table with the export's schema in the projects the lanes use; see open question 5.

## Live validation

On a dev install, with a small BigQuery table made for the test in the export's schema, and the
roles bound:

1. With the billing setting off: nothing is relayed to BigQuery, and each attempt answers the refusal this
   document gives for it.
2. With the billing setting on: the helper lists the queries; each query in the catalogue returns rows; a second
   page is read; a slow query is waited for; a query past the deadline is cancelled; a resent
   request makes one job.
3. What a dry run reports, recorded for each catalogue query and for these, sent by a test build
   that bypasses the catalogue: `INSERT`; `CREATE TABLE ... AS`; `EXPORT DATA`; a script; a view
   over a table the setting does not list; a table outside the setting; a routine; a property
   graph; a temporary function with a library path; a BigQuery ML model function; a generative function
   through a connection; an external query. This repeats, on the build, what
   [was tried by hand](#what-was-tried-on-bigquery), and adds the property graph, which was not.
4. Each refusal, observed, and that no job appears in the project's job history for a refused
   request.
5. With the identity deliberately given a write role on the test dataset, nothing changes for a
   caller.
6. With the byte limit set very low for the step, a query over it is refused before it runs where
   the estimate is precise or a lower bound, and fails in BigQuery without a charge otherwise.
7. The custom roles: created in the table's project and in the job project, bound on a dataset and
   on the project, they are enough for all of the above.
8. The results route refuses a job made under the broker's own identity without the broker's
   labels; a job made by another identity is refused by BigQuery itself.
9. A view over the test table as the setting's table, with its source listed and its partition
   column named: the queries run, prune, and pass the dry-run check; with the source not listed
   they are refused.
10. A question in chat that needs billed spend is answered from the table.
11. On an install with a real billing export, before the build ships: an invoice-month query's total
    equals the invoice for a closed month to the cent, and a usage-date query's total equals the
    Billing report for the same range. This is the only check that the pruning rule drops nothing, that
    is, that no row for a date or an invoice month sits in a partition earlier than the rule's
    lower bound. If it fails, the lower bound moves earlier by a margin and the check is run
    again.
12. The upgrade paths above, and the older-CRD guard.

## Documentation to change

- `docs/designs/gcp-api-relay.md`: the sentences that the code table is the whole policy and that
  Logging is the one `POST`; its security review and its test list.
- `docs/designs/profile-broker-surface.md`, `docs/designs/profile-reads-with-no-cluster.md` and
  `docs/designs/platform-as-profile-inventory.md`: the rows that leave `bq` with no design.
- `docs/site/src/content/docs/reference/security-and-iam.md`: the optional custom roles; the relay
  paragraph.
- `docs/site/src/content/docs/reference/credential-isolation.md`, `docs/credential-isolation-design.md`
  and `docs/security-requirements.md`: the lists of what the relay reads.
- The `PlatformAgent` field reference and the chart's values.
- The texts the agent reads: the two skill additions under
  `agents/platform/skill-overlays/`, `agents/platform/SOUL.md`, and the disclaimer in
  `agents/platform/scripts/cloud_billing_pricing.py`, which today says billed spend needs export
  access and will say that the platform agent can read it where the install has set that up; a
  profile worker also runs that script, and the wording must be true there too.
- One script beside the docs: `agents/platform/scripts/sa_role_watch.py`, for the job role.
- A new site section on setting up billing queries: the export and its two tables, a view over
  them, the roles and bindings, the API, the quota, how the project pays, the queries the
  catalogue holds, and what the data exposes and where it goes.

## What ships, in order

1. This document, reviewed, with a security approver's decision on the three questions. The two
   facts it rests on, what a dry run reports and that a custom role binds on a dataset, have been
   tried by hand on a test project; live validation items 3 and 7 repeat them on the build.
2. The build, for the shell: the setting, the routes, the catalogue and the runner, the helper, the
   Terraform input, the texts the agent reads and their two eval cases, tests, conformance rows, docs,
   live validation.

## Rejected alternatives

**A. Add `bq` to the broker's exec route.** `bq query` runs any statement, which is why the cron
risk gate leaves it out of its read list, and the broker would wrap another CLI.

**B. Forward a job the caller wrote, under a body check alone, as Logging has.** A key allow-list
can remove the destination table and the session. It cannot tell `SELECT` from `DELETE`, and it
cannot wait for a job.

**C. Free-form `SELECT`, held by a dry run, a text check, the identity's roles and the byte
limit.** The design worked through first. See
[Why the caller does not write SQL](#why-the-caller-does-not-write-sql).

**D. Let the install's IAM be the whole control.** The identity's permissions do stop a write to
the install's data. They are on a shared account the install can change, they do not stop a copy
into something an outsider has opened, and they say nothing about spend.

**E. The synchronous query endpoint** (`.../queries`) in place of creating a job. It waits and
returns rows in one call. Its dry-run answer carries the statement type and not the referenced
tables, which layer 2 needs, and running a different request from the one that was checked would
break "the same job".

**F. A scheduled export of spend to a file the agent reads.** No query path at all. The install
must build and run it, and it has the catalogue's limit, fixed questions, without the catalogue's
parameters.

**G. The agent writes SQL and a person runs it.** Today's behaviour. It is the outcome if the first
of the reviewers' questions is answered "no".

**H. Public list prices only.** Today's fallback. It cannot show discounts, commitments or credits,
which is what the report asked for.

## Open questions

1. **A dedicated identity.** A service account that holds only this read's permissions, which the
   broker impersonates for these routes. The relay design already names an impersonated read-only
   identity as its hardening path. It would take layer 3 out of the shared account, and add a token
   exchange and a grant to make.
2. **Free-form `SELECT` later.** As a second setting, for an install that has a service perimeter
   around the export and accepts what the section on caller-written SQL lists. The dedicated
   identity of question 1 makes such a perimeter simpler to draw and is not enough without one.
   Not proposed now.
3. **The catalogue's first contents, and a live check of them.** The list above is from the report
   and the cost skills' text. The FinOps questions people actually ask of the agent should decide
   it. A lane that dry-runs every catalogue query against a real table would catch a broken query
   before an install does; none exists, and whether to add one is the eval crew's decision.
4. **Scheduled audits.** The governance SOPs rule BigQuery out, the fleet cost audit's among them,
   and the audit validator's list of commands is its own matter. A scheduled audit runs in the
   platform agent and could use this read; whether its procedure may is for the owners of the
   procedures to reopen. Until they do, a scheduled audit reports as today. Under
   `scheduling-on-profiles.md` the audits are planned to move to a `fleet-audit` profile; from
   then a scheduled audit is a profile worker and does not reach this read.
5. **The eval's table.** A case that reads billed figures needs a table in the lanes' projects. A
   small table in the export's schema, made by the fleet's Terraform, would do; that is the eval
   crew's decision.
6. **Custom universes.** The relay rewrites hosts for a custom universe; BigQuery's host there is
   not examined.
7. **Billing data in what the agent publishes.** Whether an instruction in the skills is enough, or
   the proposal path should refuse text that came from a billing query.
