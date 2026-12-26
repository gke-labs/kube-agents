#!/usr/bin/env python3
"""What every pool project must have for the agent under test.

scripts/verify_ci_pool_project.py checks a project against these lists, and the
fleet reconcile's requirements backfill (hack/fleet_reconcile.py, on its
scheduled pass) adds what a registered project lacks of them: it enables a
missing API, binds a missing role to the platform GSA, and creates and binds
the calendar-mode advice role. So a merge that grows a list here is applied to
the whole pool by the next pass with no hand pass in between, and a change to
this file needs an eval-crew approver (scripts/OWNERS; docs/ci-pool-projects.md
section 6.2).
"""

REQUIRED_APIS = {
    # bench/tf/fleet declares google_compute_disk (the planted orphan-pd-* the
    # cost audit looks for), so the fleet stack depends on Compute directly and
    # not only transitively through GKE.
    "compute.googleapis.com",
    "container.googleapis.com",
    # The private zone eval.internal that resolves the self-managed forges'
    # hosts for the host cluster (docs/ci-pool-projects.md section 5.8).
    "dns.googleapis.com",
    "cloudbuild.googleapis.com",
    "artifactregistry.googleapis.com",
    "aiplatform.googleapis.com",
    "logging.googleapis.com",
    "monitoring.googleapis.com",
    # The observability nightly case reads the install's traces through the
    # broker's relay; the composition enables this for the same reason.
    "cloudtrace.googleapis.com",
    # The readiness report's rollout-sequence precheck lists the fleet host
    # project's RolloutSequences through the GKE Hub API; the composition
    # enables it for the same reason.
    "gkehub.googleapis.com",
    # The cost and upgrade-readiness audits corroborate findings with Cloud
    # Recommender recommendations and GKE DiagnosisInsights; the composition
    # enables it for the same reason.
    "recommender.googleapis.com",
    # The seeded fleet's Config Sync on seeded-a (bench/tf/fleet/config-sync.tf),
    # a fleet feature that needs the Config Management API.
    "anthosconfigmanagement.googleapis.com",
    # The seeded fleet's surge-quota-pool fixture lowers one machine family's
    # regional CPU quota through a Cloud Quotas preference
    # (bench/tf/fleet/defects-b.tf).
    "cloudquotas.googleapis.com",
    "iam.googleapis.com",
    "cloudkms.googleapis.com",
    # The seeded fleet's billing export fixture (bench/tf/fleet/billing-export.tf):
    # BigQuery datasets, a table and a view, and the agent's query jobs on them.
    "bigquery.googleapis.com",
    # The eval nightlies' Gemini Developer API key (the verifier's
    # check_gemini_api_key): the
    # key, the secret that holds its string, and the API the key calls.
    "apikeys.googleapis.com",
    "secretmanager.googleapis.com",
    "generativelanguage.googleapis.com",
}

# The agent's own identity, checked in both directions -- a missing role fails
# and so does an extra one, unlike the Prow runner's roles in the verifier
# (scripts/verify_ci_pool_project.py). That account is
# infrastructure and a superset is harmless; this one is the subject under test,
# where an extra role means a case passed on the grant rather than on the agent.
# Boskos leases at random, so one over-privileged project flakes whichever pull
# request happens to draw it.
#
# This duplicates `local.read_only_roles` in terraform/examples/full-install,
# which is what the install passes to the IAM module. A test asserts the two are
# equal, and that the module's own default matches, so narrowing either fails in
# CI here rather than failing correctly-provisioned projects weeks later.
PLATFORM_GSA_MEMBER_TEMPLATE = "serviceAccount:kubeagents-platform-gsa@{project_id}.iam.gserviceaccount.com"

PLATFORM_GSA_ROLES = {
    "roles/container.clusterViewer",
    "roles/container.viewer",
    "roles/compute.viewer",
    "roles/monitoring.viewer",
    "roles/logging.viewer",
    "roles/gkehub.viewer",
    "roles/recommender.viewer",
    "roles/cloudtrace.user",
    "roles/iam.serviceAccountUser",
    "roles/iam.securityReviewer",
    "roles/mcp.toolUser",
    "roles/serviceusage.serviceUsageConsumer",
}

# Beside the read-only set, not in it: the project custom role carrying
# compute.advice.calendarMode alone, which the full-install composition
# creates under `enable_calendar_mode_advice = true` (the kube-agents-iam
# module's `calendar_mode_advice_role_id`; PlatformGsaRolesMatchTerraformTest
# pins the id). The pool turns it on because the nightly's
# obtainability-window-planning-probe runs `gcloud beta compute advice
# calendar-mode`, which no viewer role authorizes: without it the agent under
# test blocks on the permission and the case fails every night on a credential
# rather than on the agent's reasoning (#1833). A project provisioned before
# the switch existed is reported missing it by the verifier; the reconcile's
# requirements backfill creates and binds it on its next pass, and the
# verifier's hand repair does the same sooner, since section 8 of
# docs/ci-pool-projects.md forbids re-running the provisioning.
PLATFORM_GSA_CALENDAR_MODE_ROLE_ID = "kubeAgentsCalendarModeAdvice"
PLATFORM_GSA_CALENDAR_MODE_ROLE_TEMPLATE = "projects/{project_id}/roles/" + PLATFORM_GSA_CALENDAR_MODE_ROLE_ID
PLATFORM_GSA_CALENDAR_MODE_PERMISSION = "compute.advice.calendarMode"
# The title the role is created with, by the verifier's repair and by the
# reconcile's backfill;
# the kube-agents-iam module gives the role it creates the same one.
PLATFORM_GSA_CALENDAR_MODE_ROLE_TITLE = "Calendar Mode Advice (read-only)"
# The billing export fixture's job role (bench/tf/fleet/billing-export.tf):
# bigquery.jobs.create alone, under the id the kube-agents-iam module's
# billing_export gives the role it creates on an install. The agent needs it
# to run a query job on the fixture's view, which no role in the read-only
# set authorizes. The fleet stack creates and binds it with the rest of the
# fixture, so the verifier allows it on the platform GSA and does not require
# it: a project where it is missing is the fixture's drift, which the
# fixture-state scan reports under billing-export-table, not the pool's.
PLATFORM_GSA_BILLING_EXPORT_JOBS_ROLE_ID = "kubeAgentsBillingExportJobs"
PLATFORM_GSA_BILLING_EXPORT_JOBS_ROLE_TEMPLATE = "projects/{project_id}/roles/" + PLATFORM_GSA_BILLING_EXPORT_JOBS_ROLE_ID
# The stage a live custom role is in; the verifier's repairs and the backfill
# both set it, so a disabled role comes back live.
ROLE_STAGE_LIVE = "GA"
