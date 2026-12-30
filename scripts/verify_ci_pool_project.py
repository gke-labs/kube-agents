#!/usr/bin/env python3
"""Pre-flight verification for onboarding a GCP project into the CI evaluation pool.

Validates that a project has completed every prerequisite in
docs/ci-pool-projects.md before it is registered in
the Boskos resource pool in gke-internal/test-infra.

Registering a project that has not finished onboarding does not fail only that
project: Boskos hands the half-built lease to some pull request, and that pull
request's smoke test dies. Run this before the Boskos entry lands.

Usage:
    python3 scripts/verify_ci_pool_project.py --project-id kube-agents-evals-3
"""

import argparse
import base64
import contextlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Sequence, Tuple

# The seeded files' content, shared with hack/fleet-fixture-state.py through a
# module of its own; this script's directory is not on sys.path when another
# script loads this file by path.
_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
# What a pool project must have for the agent under test, in a module of its
# own because the fleet reconcile's requirements backfill applies it to every
# registered project (hack/fleet_reconcile.py) and an eval-crew approver gates
# that module (scripts/OWNERS). The names are this script's as before.
from pool_requirements import (  # noqa: E402,F401
    PLATFORM_GSA_BILLING_EXPORT_JOBS_ROLE_TEMPLATE,
    PLATFORM_GSA_CALENDAR_MODE_PERMISSION,
    PLATFORM_GSA_CALENDAR_MODE_ROLE_ID,
    PLATFORM_GSA_CALENDAR_MODE_ROLE_TEMPLATE,
    PLATFORM_GSA_CALENDAR_MODE_ROLE_TITLE,
    PLATFORM_GSA_MEMBER_TEMPLATE,
    PLATFORM_GSA_ROLES,
    REQUIRED_APIS,
    ROLE_STAGE_LIVE,
)
# The pool install's inputs and the hash its marker carries, shared with
# hack/pool_install_reconcile.py and the provisioning script.
import pool_install_inputs  # noqa: E402
from gitops_seed_files import (  # noqa: E402
    GITOPS_INTENT_NOTE_CONTENT,
    GITOPS_INTENT_NOTE_MESSAGE,
    GITOPS_INTENT_NOTE_PATH,
    GITOPS_SEEDED_FILES,
    GITOPS_WORKLOAD_MANIFEST_CONTENT,
    GITOPS_WORKLOAD_MANIFEST_MESSAGE,
    GITOPS_WORKLOAD_MANIFEST_PATH,
    gitops_seeded_blob_sha,
    gitops_seeded_bytes,
)

_ROOT = Path(__file__).resolve().parent.parent
_UPSTREAM_SLUG = "gke-labs/kube-agents"
_CI_DEPLOY = _ROOT / "hack" / "ci-deploy.sh"
_CHART_VALUES = _ROOT / "charts" / "kube-agents" / "values.yaml"
_FLEET_KUBECONFIGS = _ROOT / "hack" / "fleet-kubeconfigs.sh"
# The audit's own note parser, loaded when the declared-intent check runs so
# the check reads a note exactly as the audit will, rather than a copy of it.
_AUDIT_REPORT = _ROOT / "agents" / "platform" / "skills" / "fleet-audit" / "scripts" / "audit_report.py"
# The name the audit module is registered under when loaded by path; unregistered
# in sys.modules, so it cannot shadow or be shadowed by an installed package.
_AUDIT_REPORT_MODULE_NAME = "kube_agents_audit_report"
# The audit's collector, whose `workload_declarations` is the index that keys a
# repository's workload manifests; the workload-declaration check hands it the
# seeded file rather than copying its rule.
_COLLECT = _ROOT / "agents" / "platform" / "skills" / "fleet-audit" / "scripts" / "collect.py"
_COLLECT_MODULE_NAME = "kube_agents_fleet_collect"
_GITLAB_FORGE = _ROOT / "hack" / "ci_gitlab_forge.py"
_GITLAB_FORGE_MODULE_NAME = "kube_agents_ci_gitlab_forge"
_GITLAB_SWEEP = _ROOT / "hack" / "ci_sweep_agent_pulls.py"
_GITLAB_SWEEP_MODULE_NAME = "kube_agents_ci_sweep_agent_pulls"
# Every name the declared-intent check reads off the loaded module. Read once
# at load, so a rename upstream is a loader failure (the check unverified with
# the AttributeError named) and never a verdict on a repository's note.
_AUDIT_REPORT_SYMBOLS = (
    "parse_declarations",
    "explain_empty_declarations",
    "audit_declarable_checks",
    "_declaration_key",
    "DECLARATION_CLUSTER_FIELD",
    "read_intent_paths",
    "_under_prefixes",
    "INTENT_FILE",
)
# The contents API answers `encoding: "none"` with an empty `content` for a
# file over its inline limit (1 MiB); the raw media type returns the body
# whole, and the audit reads the file whole from its clone.
GITHUB_CONTENT_ENCODING_NONE = "none"
GITHUB_RAW_MEDIA_TYPE = "application/vnd.github.raw+json"
# What one read of a repository path settles. A refusal or a transient is
# classified first, and absence only on gh's own 404 spelling, because
# run_cmd's timeout text and gh's transport errors embed the URL, and so the
# project id, which a bare `404` would match in a project named `...-404`.
# Anything else gh refuses (a 409 on a repository with no commits, a 422) is
# a failure the check reports, not an unread.
GITHUB_PATH_PRESENT = "present"
GITHUB_PATH_ABSENT = "absent"
GITHUB_PATH_UNREAD = "unread"
GITHUB_PATH_FAILED = "failed"
# The body came back but is not UTF-8. run_cmd decodes strictly, so this is
# caught in the reader rather than ending the verifier in a traceback.
GITHUB_PATH_UNDECODABLE = "undecodable"
# gitops_seeded_file_state alone: no credential to read with at all (gh with
# nothing to authenticate as, or no gh and no GITOPS_READ_TOKEN_ENV). Not a
# read that failed but one never made, which the seeded-fleet scan leaves out
# of a role's verdict rather than counting as unread: the hourly scan holds no
# credential for the pool repositories by design.
GITHUB_PATH_NO_CREDENTIAL = "no_credential"
# The contents API's `type` for a symlink at the last component of a path. The
# audit's walk follows none, so a prefix that is one names nothing to it.
GITHUB_CONTENT_TYPE_SYMLINK = "symlink"
# The same reads without `gh`, for the seeded-fleet scan on the presubmit's
# image, which has no gh (gitops_seeded_file_state): the API host gh talks
# to, the media type and the agent name it sends, and the statuses that mean
# the read did not happen (no credential, a refusal, a rate limit, a 5xx),
# which _UNREAD_PATTERNS and _DENIAL_PATTERNS read off gh's wording.
GITHUB_API_BASE = "https://api.github.com"
GITHUB_JSON_MEDIA_TYPE = "application/vnd.github+json"
GITHUB_READ_USER_AGENT = "kube-agents-verify-ci-pool-project"
GITHUB_UNREAD_STATUSES = frozenset({401, 403, 408, 429, 500, 502, 503, 504})
HTTP_NOT_FOUND = 404
# What a bearer credential this script puts in a header may look like: one
# line of printable ASCII. A value with a line break or a control character
# (a credential file with a second line, a header file cut another way)
# would make http.client refuse the header with the whole value in its
# message, and that message would land in a report; such a value is refused
# before any request, and never echoed.
BEARER_CREDENTIAL_LINE_RE = re.compile(r"[!-~]+")
# The GitOps repository a pool project owns, by convention of hack/ci-deploy.sh.
GITOPS_REPO_ORG = "gke-agentic"
GITOPS_REPO_SUFFIX = "-infra"
# The runner refuses to write kubeconfigs on the caller's own credential unless
# told to. The fleet check tells it: an operator, even a project owner, holds no
# token-creator on the reader (roles/owner does not carry
# iam.serviceAccounts.getAccessToken), and this one-off read of a project the
# operator owns is not the shared-fleet hazard the refusal exists for. The
# reader's bindings are checked in check_iam_and_service_accounts instead.
FLEET_RUNNER_CREDENTIAL_OPT_IN_ENV = "FLEET_ALLOW_RUNNER_CREDENTIAL"
# The runner's `_FLEET_EXIT_READONLY_UNAVAILABLE`: its credential gate refused
# this caller before reading anything, whatever the line says. That is about
# the credential the verifier ran with, never about the project.
FLEET_EXIT_READONLY_UNAVAILABLE = 3
_FLEET_CATALOG = _ROOT / "bench" / "tf" / "fleet" / "fixtures.json"

# The checks by id, in the order they run and report: `--checks a,b` selects
# a subset, `--report` names each one by it, and the hourly pool-state scan
# (scripts/eval_dashboard/pool_state.py) keys its document on them. The
# display names stay as they are on the console.
CHECK_CODEBASE_MAPPING = "codebase_mapping"
CHECK_PROJECT_AND_APIS = "project_and_apis"
CHECK_IAM = "iam"
CHECK_ARTIFACT_REGISTRY = "artifact_registry"
# The reads outside the project: this project's build identities' reader
# grants on PROW_READ_REPOSITORIES in WARM_CACHE_REPOSITORY_PROJECT. Its own
# check so that a caller holding nothing there -- every caller but the Prow
# runner -- gets an unread check rather than an IAM check with a warning.
CHECK_WARM_CACHE = "warm_cache"
CHECK_GKE_AND_STATE = "gke_and_state"
CHECK_SEEDED_FLEET = "seeded_fleet_fixtures"
# The once-per-project pieces a self-managed forge VM needs (docs/ci-pool-projects.md 5.8).
CHECK_FORGE_PIECES = "forge_pieces"
CHECK_GITHUB_REPO_AND_APP = "github_repo_and_app"
# The GitOps repository's default branch alone: one metadata read, apart from
# the repo-and-App check because that one needs an org member's `gh` and this
# one any credential the repository is visible to, which is what lets the
# hourly pool-state scan run it (docs/ci-health.md, "The pool-state scan").
CHECK_GITOPS_DEFAULT_BRANCH = "gitops_default_branch"
CHECK_GITOPS_DECLARATION = "gitops_declaration"
CHECK_GITOPS_WORKLOAD_MANIFEST = "gitops_workload_manifest"
CHECK_GITLAB_WORKLOAD_MANIFEST = "gitlab_workload_manifest"
CHECK_LEDGER_READ_CREDENTIAL = "ledger_read_credential"
# The eval nightlies' Gemini Developer API key, its secret and the secret's
# grants (scripts/provision_ci_pool_gemini_key.sh), read as metadata and IAM.
CHECK_GEMINI_KEY = "gemini_api_key"
CHECK_POST_MERGE_SYNC = "post_merge_sync"
CHECK_TOKEN_MINTER = "token_minter"
# The KMS half of the minter check alone: the key, its versions, its shape,
# the minter GSA's signing right and its Workload Identity binding, read with
# gcloud and nothing else. The other half signs a JWT as the App and asks
# api.github.com who it is, which needs a signer grant on the key and the
# network; the scan holds neither and asks for this id instead.
CHECK_TOKEN_MINTER_KMS = "token_minter_kms"
CHECK_DRIFT_INGRESS = "drift_audit_ingress"
# The stockout alert ingress (the topic, the subscription, the narrow sink and
# their grants), read with the same list calls and IAM policies as the drift
# ingress above.
CHECK_STOCKOUT_INGRESS = "stockout_ingress"
# The pool install reconcile (hack/pool_install_reconcile.py): its identity's
# roles on the project, and the marker its last pass left. Every finding of
# either is a warning: neither check fails.
CHECK_POOL_INSTALL_RECONCILE = "pool_install_reconcile"
CHECK_POOL_INSTALL_MARKER = "pool_install_marker"
CHECK_IDS = (
    CHECK_CODEBASE_MAPPING,
    CHECK_PROJECT_AND_APIS,
    CHECK_IAM,
    CHECK_ARTIFACT_REGISTRY,
    CHECK_WARM_CACHE,
    CHECK_GKE_AND_STATE,
    CHECK_SEEDED_FLEET,
    CHECK_FORGE_PIECES,
    CHECK_GITHUB_REPO_AND_APP,
    CHECK_GITOPS_DEFAULT_BRANCH,
    CHECK_GITOPS_DECLARATION,
    CHECK_GITOPS_WORKLOAD_MANIFEST,
    CHECK_GITLAB_WORKLOAD_MANIFEST,
    CHECK_LEDGER_READ_CREDENTIAL,
    CHECK_GEMINI_KEY,
    CHECK_POST_MERGE_SYNC,
    CHECK_TOKEN_MINTER,
    CHECK_TOKEN_MINTER_KMS,
    CHECK_DRIFT_INGRESS,
    CHECK_STOCKOUT_INGRESS,
    CHECK_POOL_INSTALL_RECONCILE,
    CHECK_POOL_INSTALL_MARKER,
)
# What a run without --checks does: every check but the KMS half of the
# minter check, which CHECK_TOKEN_MINTER covers. The one definition, read by
# run_checks and verify_project alike, so a --report's key set does not depend
# on which of them decided.
# The GitLab read is opt-in (`--checks gitlab_workload_manifest`): its project
# is onboarded after provisioning (docs/ci-pool-projects.md 5.6, 8), so a
# default run during provisioning would fail or go unverified over a project
# nobody has created yet.
# The post-merge sync's check is opt-in (`--checks post_merge_sync`) until the
# fleet stack lists the pool's projects in post_merge_sync_projects: before
# then nothing reads its secret or syncs its seeds, so a default run must not
# fail a project that has not had the step yet.
# The pool install reconcile's two checks are opt-in (`--checks
# pool_install_reconcile,pool_install_marker`): the registered projects get
# the identity's grants after the role check merges, and a project has no
# marker until the reconcile's first pass, which comes after registration, so
# a default run would end with either to confirm by hand.
DEFAULT_CHECKS = tuple(
    c for c in CHECK_IDS if c not in (CHECK_TOKEN_MINTER_KMS, CHECK_GITLAB_WORKLOAD_MANIFEST, CHECK_POST_MERGE_SYNC, CHECK_POOL_INSTALL_RECONCILE, CHECK_POOL_INSTALL_MARKER)
)
# The console name each check reports under, for a result written on its
# behalf before it ran (a deadline that passed, a blocked toolchain).
CHECK_DISPLAY_NAMES = {
    CHECK_CODEBASE_MAPPING: "Codebase GitOps Mapping",
    CHECK_PROJECT_AND_APIS: "GCP Project & APIs",
    CHECK_IAM: "Service Accounts & IAM Grants",
    CHECK_ARTIFACT_REGISTRY: "Artifact Registry Repository",
    CHECK_WARM_CACHE: "Warm Cache Readers",
    CHECK_GKE_AND_STATE: "GKE Clusters & Terraform State",
    CHECK_SEEDED_FLEET: "Seeded Fleet Fixtures",
    CHECK_FORGE_PIECES: "Self-managed Forge Pieces",
    CHECK_GITHUB_REPO_AND_APP: "GitOps Repo & GitHub App Installation",
    CHECK_GITOPS_DEFAULT_BRANCH: "GitOps Repo Default Branch",
    CHECK_GITOPS_DECLARATION: "GitOps Declared-Intent Note",
    CHECK_GITOPS_WORKLOAD_MANIFEST: "GitOps Workload Declaration",
    CHECK_GITLAB_WORKLOAD_MANIFEST: "GitLab Workload Declaration",
    CHECK_LEDGER_READ_CREDENTIAL: "Ledger Read Credential",
    CHECK_GEMINI_KEY: "Gemini Developer API Key",
    CHECK_DRIFT_INGRESS: "Drift Audit Ingress",
    CHECK_STOCKOUT_INGRESS: "Stockout Alert Ingress",
    CHECK_POOL_INSTALL_RECONCILE: "Pool Install Reconciler Roles",
    CHECK_POOL_INSTALL_MARKER: "Pool Install Reconcile Marker",
    CHECK_POST_MERGE_SYNC: "Post-merge Sync Deploy Key & Seeds",
    CHECK_TOKEN_MINTER: "Token Minter KMS & GSA",
    CHECK_TOKEN_MINTER_KMS: "Token Minter KMS & GSA",
}
# The checks that need `gh`: check_toolchain asks for it only when one of
# these is selected, so a run without it -- the pool-state scan, or a hand
# run of the minter or ledger checks, which read GitHub over urllib and KMS
# over gcloud -- is not stopped at the door for a tool no selected check uses.
GITHUB_CHECKS = frozenset({CHECK_GITHUB_REPO_AND_APP, CHECK_GITOPS_DECLARATION, CHECK_GITOPS_WORKLOAD_MANIFEST, CHECK_POST_MERGE_SYNC})
# The GitLab lane's twin of the workload check reads gitlab.com over HTTPS
# with a token (GITLAB_VERIFY_TOKEN, else the pool's ledger token from Secret
# Manager), no `gh` and no project-level `gcloud` read, so it sits in neither
# set: without a token it reports itself unread.
GITLAB_CHECKS = frozenset({CHECK_GITLAB_WORKLOAD_MANIFEST})
# The default-branch read is `gh` too, and is left out of GITHUB_CHECKS on
# purpose: the pool-state scan selects it, and a toolchain blocker would turn
# a job without a GitHub credential into "not checked" on all of the scan's
# checks. The check files its own unread instead, and the GCP checks still run.
# The checks that read GCP, and so need a gcloud credential before they run:
# every check but the mapping, which reads the checkout and the remote ref,
# the default-branch read, and the GitHub checks in GITHUB_CHECKS, whose reads
# are all `gh`.
# The post-merge sync check reads both: the secret over gcloud, the seeded
# files over gh.
GCP_CHECKS = (frozenset(CHECK_IDS) - {CHECK_CODEBASE_MAPPING, CHECK_GITOPS_DEFAULT_BRANCH} - GITHUB_CHECKS - GITLAB_CHECKS) | {CHECK_POST_MERGE_SYNC}
# What the hourly pool-state scan runs: every read-only check on the project.
# Not the fleet fixtures (the seeded-fleet scan already runs those), not the
# GitHub-reading checks that need a credential the health bot must not hold
# (an org member's `gh` for github_repo_and_app, gitops_declaration and
# gitops_workload_manifest, the ledger App's key for ledger_read_credential), not the minter's signing half
# (token_minter; the scan runs token_minter_kms), not the mapping (that is
# about the checkout, not the project), and not the warm-cache check, whose
# reads are in another project the bot holds nothing on. The Gemini key check
# is in: securityReviewer carries its reads (GCLOUD_SURFACE_READ_ROLES). The
# GitOps default-branch read is in: one metadata call the job makes with whatever GitHub credential it
# carries (GITOPS_READ_TOKEN_ENV), and records as not checked when it carries
# none.
# The drift ingress is in: securityReviewer carries its list reads and the
# topic's policy read (GCLOUD_SURFACE_READ_ROLES).
# The stockout ingress is in for the same reason: its reads are the same list
# calls and the two policy reads, on its own topic and subscription.
# The pool install reconciler's role check is in: its read is the project's
# IAM policy (securityReviewer). The marker check is out: its read is one
# object in the state bucket, which the scan's identity (bucketViewer) cannot
# read, so it is a hand-run check for now.
POOL_STATE_CHECKS = (CHECK_PROJECT_AND_APIS, CHECK_IAM, CHECK_ARTIFACT_REGISTRY, CHECK_GKE_AND_STATE, CHECK_FORGE_PIECES, CHECK_GITOPS_DEFAULT_BRANCH, CHECK_GEMINI_KEY, CHECK_TOKEN_MINTER_KMS, CHECK_DRIFT_INGRESS, CHECK_STOCKOUT_INGRESS, CHECK_POOL_INSTALL_RECONCILE)
# --report's document (docs/ci-health.md, "The pool-state scan").
REPORT_SCHEMA_VERSION = 1
REPORT_STATUS_PASS = "pass"
REPORT_STATUS_FAIL = "fail"
REPORT_STATUS_UNCHECKED = "unchecked"
# A failing check that named no finding of its own still reports one, under
# this id, so nothing a check found is lost from the document.
REPORT_FINDING_FAILED = "failed"
# The report's field names, read back by scripts/eval_dashboard/pool_state.py.
REPORT_KEY_NAME = "name"
REPORT_KEY_STATUS = "status"
REPORT_KEY_MESSAGE = "message"
REPORT_KEY_DETAILS = "details"
REPORT_KEY_WARNINGS = "warnings"
REPORT_KEY_UNREAD = "unread"
REPORT_KEY_FINDINGS = "findings"
FINDING_KEY_ID = "id"
FINDING_KEY_OBSERVED = "observed"
FINDING_KEY_REPAIR = "repair"
# How much of a KMS error the console line keeps.
KMS_ERROR_TAIL_CHARS = 160
# gcloud lists what answered and warns about the zones that did not, exit 0:
# a cluster absent from that list was not seen missing.
PARTIAL_LISTING_RE = re.compile(r"did not respond|may be incomplete", re.I)
# A repair the reader has to confirm before running: it takes something away.
REPAIR_CONFIRM_PREFIX = "# confirm first: "
# Repairs that are a procedure, by runbook section. None names
# scripts/provision_ci_pool_project.sh: the scan reads registered projects
# only, and the runbook's section 8 forbids re-running the script on one (it
# rotates the api_server_key under a leased run); the hand steps in the
# sections named are the repair.
REPAIR_REPOSITORY = "create the repository by hand per docs/ci-pool-projects.md section 4 (not scripts/provision_ci_pool_project.sh, which must not be re-run on a registered project: section 8)"
REPAIR_CLEANUP_POLICY = "docs/ci-pool-projects.md section 4, Cleanup policy"
REPAIR_HOST_CLUSTER = "docs/ci-pool-projects.md section 2 by hand, against the project's existing full-install state so its api_server_key is kept (not scripts/provision_ci_pool_project.sh, which must not be re-run on a registered project: section 8)"
REPAIR_HOST_CMEK = "gcloud container clusters update platform-agent-host --database-encryption-key=<the project's key>, as install.sh does for an existing cluster (docs/ci-pool-projects.md section 2)"
REPAIR_STATE_BUCKET = "gcloud storage buckets create gs://{project_id}-tf-state --project={project_id} --location=us-central1 --uniform-bucket-level-access && gcloud storage buckets update gs://{project_id}-tf-state --versioning (docs/ci-pool-projects.md section 2; not scripts/provision_ci_pool_project.sh on a registered project: section 8)"
REPAIR_FLEET_APPLY = "apply bench/tf/fleet to {project_id} from a main checkout: before registration, python3 hack/fleet_reconcile.py --project {project_id} --no-lease (Boskos does not hold it yet); once registered, the daily reconcile at 08:30 UTC re-applies it, or the same command without --no-lease, leased (bench/tf/fleet/README.md, State and reconcile)"
# An absent service account. The platform GSA is the full-install
# composition's; the LiteLLM GSA has a hand repair in the runbook.
REPAIR_PLATFORM_GSA = "docs/ci-pool-projects.md section 3: the full-install composition creates kubeagents-platform-gsa; re-create it against the project's existing full-install state (not scripts/provision_ci_pool_project.sh on a registered project: section 8)"
REPAIR_LITELLM_GSA = "the hand repair in docs/ci-pool-projects.md section 3 (gcloud iam service-accounts create kubeagents-litellm-gsa, roles/aiplatform.user, and its Workload Identity binding)"
# The calendar-mode advice role on a project provisioned before the composition
# created it: the role, then the binding, as docs/ci-pool-projects.md section 3
# spells out. Two commands rather than _project_binding's one because the role
# has to exist before it can be bound, and idempotent like the rest of the
# repairs: the finding reads the project policy alone, so it fires the same
# for a role that exists unbound, and a bare `roles create` would then exit
# non-zero on the existing id. The describe guard skips the create in that
# case and the binding runs either way.
# The leading undelete converges the third state, a role soft-deleted and
# unbound (what turning the switch off on a Terraform-provisioned project
# leaves for seven days): describe exits 0 on a soft-deleted role, so the
# guard alone would skip the create and bind a dead role. On a live or absent
# role the undelete is an error the `;` swallows. The update before the
# binding sets what the role grants and its stage whatever state it was in: the
# finding reads only the policy, so an unbound role is never described, and an
# undeleted or existing role keeps whatever its last update gave it. On a role
# the create just made it changes nothing.
REPAIR_CALENDAR_MODE_ROLE = (
    "gcloud iam roles undelete {role_id} --project={project_id} >/dev/null 2>&1; "
    "gcloud iam roles describe {role_id} --project={project_id} >/dev/null 2>&1 "
    "|| gcloud iam roles create {role_id} --project={project_id} "
    '--title="{title}" --permissions={permission} --stage=GA; '
    "gcloud iam roles update {role_id} --project={project_id} --stage=GA --permissions={permission} >/dev/null; "
    'gcloud projects add-iam-policy-binding {project_id} --member="{member}" --role={role} '
    "# docs/ci-pool-projects.md section 3"
)
REPAIR_MINTER = "docs/ci-pool-projects.md section 5.2 (the ci-pool-minter composition owns the key)"
REPAIR_MINTER_ROTATION = "import the version the chart pins, or bump githubMinter.kms.keyVersion in charts/kube-agents/values.yaml to an ENABLED one (docs/site/src/content/docs/deploy/token-minter.md)"
# The same repair when the version is the project's row's (no --app-id): the
# deploy sets the row's version over the chart's, so the chart is not the fix.
REPAIR_MINTER_ROW_ROTATION = "import the App's private key as the version the project's row names, or change the row's key version in hack/eval/minter-apps.txt to an ENABLED one that holds that App's key (docs/ci-pool-projects.md 5.2)"
# The one version state `kms keys versions enable` takes; a scheduled or done
# destruction and a failed or pending import need the rotation repair.
KMS_VERSION_DISABLED = "DISABLED"
# Where the repositories of PROW_READ_REPOSITORIES are: the Prow project, at `us`.
WARM_CACHE_REPOSITORY_PROJECT = "kube-agents-prow"
WARM_CACHE_REPOSITORY_LOCATION = "us"
# The repositories there a pool project's Cloud Build and Compute SAs read, each
# with what it holds (for the messages) and the finding-id segment its missing
# grants report under: the warm cache, and the repository for per-commit
# candidate images. scripts/provision_ci_pool_project.sh grants reader on both
# (its PROW_READ_REPOSITORIES, held equal by scripts/test_verify_ci_pool_project.py).
WARM_CACHE_REPOSITORY = "kube-agents"
CANDIDATE_IMAGES_REPOSITORY = "kube-agents-candidates"
PROW_READ_REPOSITORIES = (
    (WARM_CACHE_REPOSITORY, "the warm cache image", "reader"),
    (CANDIDATE_IMAGES_REPOSITORY, "the per-commit candidate images", "candidates-reader"),
)

# The summary hack/fleet-kubeconfigs.sh prints to stderr on its way out. It is
# the only place the counts appear, and the script exits 0 whether it wrote
# every role file or none -- an absent kubeconfig becomes `status: error` on
# the checks that needed it rather than killing the job, which is what that
# script is for -- so the numbers are the whole signal. The one exception is
# exit 3, a read-only credential it could not mint: nothing written, no line.
_FLEET_SUMMARY = re.compile(
    r"Seeded-fleet kubeconfigs: (?P<written>\d+) role\(s\) written to \S+, "
    r"(?P<unresolved>\d+) on clusters that could not be resolved or reached, "
    r"(?P<unplanted>\d+) whose fixtures were not present"
    # A role the fleet stack plants only on listed projects (`projects_var` in
    # fixtures.json) is not expected on an unlisted one.
    r"(?:, (?P<gated>\d+) not planted on this project by design)?"
)

# Three get-credentials calls and a kubectl probe per fixture object, against
# clusters in another project. The 120s ceiling the single gcloud calls use is
# not enough, and a timeout here reads as a missing fleet.
FLEET_TIMEOUT_SECONDS = 600

# The second half of the fleet check (#1544): hack/fleet-fixture-state.py reads
# each published role's `state` assertions out of the catalog and says which
# fixtures are there but not in the shape the cases depend on. It prints one
# summary line of its own, parsed the same way as the presence line above.
_FLEET_STATE = _ROOT / "hack" / "fleet-fixture-state.py"
# The state script's WARNING for an assertion it had no credential to make
# (its `unasserted` report list: the declared-intent note with no `gh` login),
# carried into this check's advice rather than read as an unread role.
FLEET_STATE_UNASSERTED_MARK = "was not asserted"
# The fourth count: a role that is not yet ready is planted and in shape, and
# its audit's age gate (the orphaned-snapshot roles' 91 days, the finished-Job
# family's 7) has not passed;
# it fails nothing here.
_FLEET_STATE_SUMMARY = re.compile(
    r"Seeded-fleet fixture state: (?P<converged>\d+) role\(s\) in their designed state, "
    r"(?P<drifted>\d+) drifted, (?P<unchecked>\d+) not checked, (?P<not_ready>\d+) not yet ready"
)
# How long the state pass may wait for a fixture to converge before calling it
# drifted. An operator usually runs this minutes after `tofu apply`, when the
# crashloop fixture has been scheduled but not yet restarted, and OOMKilled
# evidence exists only after its first restart; five minutes covers that on a
# healthy node without turning an onboarding check into a vigil.
FLEET_STATE_WAIT_SECONDS = 300

# No gcloud or gh call here should take anywhere near this long. The ceiling
# exists so a hung call fails the run instead of hanging a CI job forever.
DEFAULT_TIMEOUT_SECONDS = 120
# What a check that never ran says when --deadline-seconds passed before it:
# the pool-state scan runs the verifier under its own per-project ceiling and
# would otherwise lose every finished check's verdict to one hung read.
DEADLINE_PASSED = "the run's deadline passed before this check"
# ...and for a command refused inside a check that had started.
DEADLINE_CUT = "the run's deadline passed"
# ...and for a deadline that passed before the toolchain probe finished: a
# ceiling set too low, not a credential that is gone.
DEADLINE_PASSED_TOOLCHAIN = (
    "the run's deadline passed before the toolchain check finished; raise --deadline-seconds "
    "(under the pool-state scan, --project-timeout less its 30 s margin)"
)
# What a subset run's banner says instead of the registration verdict.
SUBSET_NOTE = "The other checks did not run: this is not the registration verdict, which needs a run without --checks."
# run_cmd's exit for a command it stopped: GNU timeout's, which callers read.
TIMED_OUT_RC = 124
# The run's deadline as a time.monotonic() value, set by verify_project from
# --deadline-seconds and read by run_cmd and _net_timeout: every command after
# it is cut to the time left (a subprocess returns 124 at once once none is,
# an HTTP call gets the floor below), so a stall inside a check cannot carry
# the run past a caller's ceiling either.
_RUN_DEADLINE: Optional[float] = None
# The least an HTTP call under the deadline gets: enough to fail fast with a
# timeout the call sites already read as "unverified", not enough to overrun.
NET_TIMEOUT_FLOOR_SECONDS = 1.0

HOST_CLUSTER = "platform-agent-host"
# seeded-d is deliberately absent. Pool projects applied before bench/tf/fleet
# grew slot d do not have it, so listing it would make the hourly pool-state
# scan report every one of them drifted and hold the presubmit gate DEGRADED
# until the fleet is re-applied across the pool. The reconcile
# (hack/fleet_reconcile.py --all, on merge and daily) creates it in each project it applies to,
# since a new cluster plans as a create; add it here once that has reached
# every project.
EXPECTED_CLUSTERS = {HOST_CLUSTER, "seeded-a", "seeded-b", "seeded-c"}

# The two states scripts/installer/installer_common.sh accepts in
# is_valid_cmek_encryption_state(). Its only caller is install.sh's
# ensure_existing_cluster_cmek(), which -- unless ALLOW_UNENCRYPTED_SECRETS is
# truthy -- does not reject an unencrypted cluster but rewrites the live control
# plane to add CMEK, several minutes of in-place update. full-install creates
# the host cluster encrypted, so a state outside this set is drift, and a
# name-only check would pass it.
VALID_CMEK_STATES = {"ENCRYPTED", "ALL_OBJECTS_ENCRYPTION_ENABLED"}

# The managed OpenTelemetry collection scope the host cluster must carry. The
# operator's collector discovery (k8s-operator/internal/controller/telemetry.go)
# finds the gke-managed-otel collector only on a cluster with this scope; on
# any other it resolves status.telemetry.otlpEndpointSource to None, wires the
# agent with OTEL_SDK_DISABLED=true, and the install exports no traces: the
# project's Cloud Trace stays empty, and nothing on the lease says so. Neither
# google provider has a field for it, so full-install cannot set it:
# scripts/provision_ci_pool_project.sh sets it with a post-apply
# `gcloud container clusters update --managed-otel-scope` (the value there is
# a copy of this one, and the tests pin the two equal), and this is the read
# half. The fleet clusters are not held to it: nothing reads their traces.
HOST_OTEL_SCOPE = "COLLECTION_AND_INSTRUMENTATION_COMPONENTS"
REPAIR_HOST_OTEL_SCOPE = (
    f"gcloud container clusters update {HOST_CLUSTER} --project={{project_id}} --location=us-central1 "
    f"--managed-otel-scope={HOST_OTEL_SCOPE} (docs/ci-pool-projects.md section 2)"
)
FINDING_HOST_OTEL_SCOPE = "gke/host-otel-scope"
# The host cluster must be Autopilot: scripts/provision_ci_pool_project.sh
# writes no cluster_mode, so full-install builds its default, "autopilot", and
# the eval install's settings assume it (hack/ci-deploy.sh sizes the
# credential-proxy memory limit for Autopilot with bursting). A Standard host
# grades a leased case on different capacity and shows the fleet-wide reads a
# different host, so a result depends on which project Boskos hands out.
# `value(autopilot.enabled)` prints this for an Autopilot cluster and nothing
# for a Standard one. GKE cannot change a cluster's mode in place, so the
# repair is a rebuild, which takes the cluster away first.
HOST_AUTOPILOT_ENABLED = "True"
FINDING_HOST_AUTOPILOT = "gke/host-autopilot"
REPAIR_HOST_AUTOPILOT = (
    f"{REPAIR_CONFIRM_PREFIX}GKE cannot change a cluster's mode in place: while Boskos holds the project, "
    f"delete {HOST_CLUSTER} and recreate it as Autopilot (full-install's default cluster_mode) per "
    "docs/ci-pool-projects.md section 2, then set the managed-OTel scope again (Terraform cannot); the recreate "
    "issues a new api_server_key, so no run may hold the lease (section 8)"
)
# A missing Compute plant sweeper grant fails the hourly sweep, not a leased
# run: the sweeper holds nothing an eval run uses.
FINDING_COMPUTE_SWEEPER_MISSING = "iam/compute-sweeper/missing"
# A runner without the network planter role passes its lease: only a stack case
# that plants a network, a subnetwork or a Cloud Router fails, at its apply. The
# id carries the runner's slug (RUNNER_SLUGS).
FINDING_RUNNER_NETWORK_ROLE_TEMPLATE = "iam/{slug}/missing/network-planter-role"
# The platform GSA's calendar-mode advice role missing (the constants it is
# built from are beside PLATFORM_GSA_ROLES in scripts/pool_requirements.py). One id for every project,
# unlike the other platform-gsa/missing ids, which carry the role name: this
# role's full name embeds the project id, and the pool-state scan groups
# findings by id to tell "the pool drifted" from "one project is odd".
FINDING_PLATFORM_CALENDAR_MODE_ROLE = "iam/platform-gsa/missing/calendar-mode-advice-role"
# The same role held but carrying other permissions than the one it exists
# for. A predefined role's contents are fixed; a project custom role's are
# whatever iam.roles.update last made them, and on a registered pool project
# the role is outside Terraform state, so this read is the only thing that
# would notice. Not lease-silent: a widened role is the agent under test
# grading with authority the closed set exists to exclude, like an extra
# predefined role.
FINDING_PLATFORM_CALENDAR_MODE_ROLE_PERMISSIONS = "iam/platform-gsa/calendar-mode-advice-role/permissions"
REPAIR_CALENDAR_MODE_ROLE_PERMISSIONS = (
    "gcloud iam roles update {role_id} --project={project_id} --permissions={permission} "
    "# docs/ci-pool-projects.md section 3"
)
# A disabled role is bound and grants nothing, like a soft-deleted one. Both
# repairs re-activate the role with the one permission in the same paste, so
# a role that was also widened comes back narrow rather than live as it was.
ROLE_STAGE_DISABLED = "DISABLED"
REPAIR_CALENDAR_MODE_ROLE_UNDELETE = (
    "gcloud iam roles undelete {role_id} --project={project_id}; "
    "gcloud iam roles update {role_id} --project={project_id} --stage=" + ROLE_STAGE_LIVE + " --permissions={permission} "
    "# docs/ci-pool-projects.md section 3"
)
REPAIR_CALENDAR_MODE_ROLE_ENABLE = (
    "gcloud iam roles update {role_id} --project={project_id} --stage=" + ROLE_STAGE_LIVE + " --permissions={permission} "
    "# docs/ci-pool-projects.md section 3"
)
# Findings a leased run passes with. Every other finding reds the run that
# leases the project -- a missing grant, API, key or cluster is a 403 or a
# missing resource in the agent's transcript -- and the health bot's pool-drift
# advice tells the pull request so. A host cluster without the scope installs,
# serves and grades like any other; only its traces are missing. The bot reads
# this set (scripts/eval_dashboard/pool_state.py `passes_leases`, for
# health.py's rule 3e) before wording the advice, so a 403 on a project whose
# findings are all here is reported as the change's to read, not the pool's.
# One exception, in the nightly alone: observability-trace-latency-brokered
# (hack/eval/nightly-cases.txt) reads the install's own traces and fails its
# report check on a host cluster without the scope. The advice is worded for
# a pull request, whose presubmit run still passes such a lease; it is made
# from the pool-state scan (health.py rule 3e), not from runs, so a nightly
# red of that case on a project with only this finding is the case's record
# and not a reason to reclassify.
# A Standard host cluster is here too: an install on it serves and grades the
# lease (three pool projects ran that way for months), so the finding is no
# 403 or missing resource; what it costs is comparability across leases.
# A missing Compute plant sweeper grant is here too: it fails only the sweep.
# So is a runner's missing network planter role: no case on the blocking roster
# plants a network, so a presubmit passes without it.
# So is a project without the calendar-mode advice role, which serves the
# presubmit in full: no case on the blocking roster runs `gcloud beta compute
# advice calendar-mode`, and the one case that does
# (obtainability-window-planning-probe) is nightly-only, so the finding is the
# nightly's to read and not a pull request's. test_verify_ci_pool_project.py
# trips on a seated case that names the probe by any of its spellings; a case
# that reaches it through the skill's own trigger without naming it is for
# whoever seats it to weigh, and moves this finding out of the set.
LEASE_SILENT_FINDINGS = frozenset({
    FINDING_HOST_OTEL_SCOPE,
    FINDING_HOST_AUTOPILOT,
    FINDING_COMPUTE_SWEEPER_MISSING,
    FINDING_PLATFORM_CALENDAR_MODE_ROLE,
    FINDING_RUNNER_NETWORK_ROLE_TEMPLATE.format(slug="prow-runner"),
    FINDING_RUNNER_NETWORK_ROLE_TEMPLATE.format(slug="nightly-runner"),
})

# ─── The self-managed forges' once-per-project pieces (docs 5.8) ─────────────
# hack/ci-forge.sh creates a forge VM per run and reads these; it never writes
# them. The verifier reads them back and prints the provisioning commands as
# the repair. Kept equal to scripts/provision_ci_pool_project.sh by the tests.
FORGE_DNS_ZONE = "eval-internal"
FORGE_DNS_NAME = "eval.internal."
FORGE_NETWORK = "default"
# Row -> host: the defaults of forge_profile() in hack/ci-deploy.sh, pinned
# equal by scripts/test_verify_ci_pool_project.py.
FORGE_ROW_HOSTS = {"ghes": "ghes.eval.internal", "gitlab-ce": "gitlab.eval.internal"}
FORGE_ADDRESS_TEMPLATE = "forge-{row}"
FORGE_FIREWALL_RULE = "allow-forge-443"
FORGE_FIREWALL_SOURCE_RANGES = "10.0.0.0/8"
FORGE_FIREWALL_ALLOWED = "tcp:443"
# The deny rule on the same tag, one priority step below the allow (gcloud's
# default 1000): everything else from anywhere, the default network's stock
# allow-ssh included, stops before it reaches a forge VM's external address.
FORGE_DENY_RULE = "deny-forge-ingress"
FORGE_DENY_PRIORITY = 1100
FORGE_DENY_SOURCE_RANGES = "0.0.0.0/0"
FORGE_DENY_RULES = "all"
FORGE_NETWORK_TAG = "forge"
FORGE_VM_SA_ID = "forge-vm"
FORGE_VM_SA_ROLES = frozenset({"roles/artifactregistry.reader"})
FORGE_RECORD_TTL = 60
FINDING_FORGE_ZONE_MISSING = "forge/zone/missing"
# A zone of the right name but another dnsName, visibility or network: the
# records the lane needs cannot live in it, and a create by name skips it.
FINDING_FORGE_ZONE_MISMATCH = "forge/zone/mismatch"
FINDING_FORGE_FIREWALL_MISSING = "forge/firewall/missing"
FINDING_FORGE_FIREWALL_MISMATCH = "forge/firewall/mismatch"
FINDING_FORGE_DENY_MISSING = "forge/firewall-deny/missing"
FINDING_FORGE_DENY_MISMATCH = "forge/firewall-deny/mismatch"
# Roles beyond the registry read: the VM runs with the cloud-platform scope,
# so every role the identity holds is usable from it (docs 5.8, "nothing else").
FINDING_FORGE_VM_SA_ROLE_EXTRA = "forge/vm-sa/extra"
FINDING_FORGE_VM_SA_MISSING = "forge/vm-sa/missing"
FINDING_FORGE_ADDRESS_MISSING = "forge/address/missing/{row}"
FINDING_FORGE_RECORD_MISSING = "forge/record/missing/{host}"
FINDING_FORGE_RECORD_MISMATCH = "forge/record/mismatch/{host}"
FINDING_FORGE_VM_SA_ROLE_MISSING = "forge/vm-sa/missing/{role}"
# Every forge finding a project can carry: the two public lanes use none of
# these pieces, so a leased run passes with any of them; only the self-managed
# lanes (#3683, #3684) refuse the lease, at second zero and by name.
FORGE_FINDINGS = frozenset(
    {
        FINDING_FORGE_ZONE_MISSING, FINDING_FORGE_ZONE_MISMATCH, FINDING_FORGE_FIREWALL_MISSING, FINDING_FORGE_FIREWALL_MISMATCH,
        FINDING_FORGE_DENY_MISSING, FINDING_FORGE_DENY_MISMATCH, FINDING_FORGE_VM_SA_MISSING, FINDING_FORGE_VM_SA_ROLE_EXTRA,
    }
    | {FINDING_FORGE_ADDRESS_MISSING.format(row=row) for row in FORGE_ROW_HOSTS}
    | {FINDING_FORGE_RECORD_MISSING.format(host=host) for host in FORGE_ROW_HOSTS.values()}
    | {FINDING_FORGE_RECORD_MISMATCH.format(host=host) for host in FORGE_ROW_HOSTS.values()}
    | {FINDING_FORGE_VM_SA_ROLE_MISSING.format(role=role) for role in FORGE_VM_SA_ROLES}
)
# The DNS API serves the private zone alone, so its finding is in the same
# position as the pieces: nothing on the public lanes resolves eval.internal.
FINDING_DNS_API = "apis/dns.googleapis.com"
LEASE_SILENT_FINDINGS = LEASE_SILENT_FINDINGS | FORGE_FINDINGS | {FINDING_DNS_API}
# The seeded fleet's Config Sync (bench/tf/fleet/config-sync.tf) needs these on
# a project listed in post_merge_sync_projects, and only the reconcile reads
# them: a leased run uses neither the Config Management API nor the
# reconciler's gkehub grant, so a project missing them is not the pool's
# reason for a red, and the health bot's pool-drift advice must not say it is.
FINDING_CONFIG_MANAGEMENT_API = "apis/anthosconfigmanagement.googleapis.com"
FINDING_FLEET_RECONCILER_GKEHUB = "iam/fleet-reconciler/missing/roles/gkehub.editor"
LEASE_SILENT_FINDINGS = LEASE_SILENT_FINDINGS | {FINDING_CONFIG_MANAGEMENT_API, FINDING_FLEET_RECONCILER_GKEHUB}
# The two roles the reconciler holds for its requirements backfill
# (hack/fleet_reconcile.py `backfill_requirements`): creating the platform
# GSA's calendar-mode advice role and enabling a required API. Like the gkehub
# grant, only the reconcile uses them, so a leased run passes without them.
# The stack needs both too: roleAdmin for the billing export fixture's two
# custom roles (bench/tf/fleet/billing-export.tf), and serviceUsageAdmin for
# the surge-quota fixture's Cloud Quotas enable and T2D quota preference
# (bench/tf/fleet/defects-b.tf). Once the preference is in state, each plan's
# refresh reads it (cloudquotas.quotas.get), so the fleet's re-apply fails
# without either role. The stack's billing-project calls need
# serviceusage.services.use, which serviceUsageConsumer grants.
FLEET_RECONCILER_BACKFILL_ROLES = frozenset({"roles/iam.roleAdmin", "roles/serviceusage.serviceUsageAdmin"})
FINDING_FLEET_RECONCILER_MISSING_TEMPLATE = "iam/fleet-reconciler/missing/{role}"
LEASE_SILENT_FINDINGS = LEASE_SILENT_FINDINGS | {FINDING_FLEET_RECONCILER_MISSING_TEMPLATE.format(role=role) for role in FLEET_RECONCILER_BACKFILL_ROLES}
# The surge-quota fixture's quota preference (bench/tf/fleet/defects-b.tf)
# needs the Cloud Quotas API, and only the reconcile uses it, as with Config
# Sync above.
FINDING_CLOUD_QUOTAS_API = "apis/cloudquotas.googleapis.com"
LEASE_SILENT_FINDINGS = LEASE_SILENT_FINDINGS | {FINDING_CLOUD_QUOTAS_API}

# ─── The eval nightlies' Gemini Developer API key ────────────────────────────
# scripts/provision_ci_pool_gemini_key.sh mints the key and keeps its string as
# the latest version of a secret in the same project; the nightly reads that
# secret as a runner. The verifier reads the key's restriction, the secret's
# latest version state and the secret's policy -- never the key string or the
# secret's value. Kept equal to the script's constants by the tests.
GEMINI_KEY_SCRIPT = "scripts/provision_ci_pool_gemini_key.sh"
GEMINI_KEY_DISPLAY_NAME = "kube-agents-eval-gemini"
GEMINI_KEY_SECRET_NAME = "kube-agents-eval-gemini-api-key"
GEMINI_KEY_API_TARGET = "generativelanguage.googleapis.com"
GEMINI_KEY_ACCESSOR_ROLE = "roles/secretmanager.secretAccessor"
# How much of a failed gcloud read's stderr a warning quotes.
GEMINI_KEY_ERR_EXCERPT = 200
# The state of a secret version the nightly's `versions access latest` reads.
GEMINI_KEY_VERSION_ENABLED = "ENABLED"
# The post-merge sync's repository side (scripts/provision_ci_pool_post_merge_sync.sh,
# docs/ci-pool-projects.md 5.13): the deploy key's secret, the fleet
# reconciler's accessor grant on it, and the two files Config Sync syncs into
# seeded-post-merge. A test pins these to the script.
POST_MERGE_SYNC_SCRIPT = "scripts/provision_ci_pool_post_merge_sync.sh"
POST_MERGE_SYNC_SECRET = "kube-agents-eval-gitops-deploy-key"
POST_MERGE_SYNC_ACCESSOR_ROLE = "roles/secretmanager.secretAccessor"
POST_MERGE_SYNC_SEEDED_PATHS = (
    "clusters/seeded-a/seeded-post-merge/order-ledger.yaml",
    "clusters/seeded-a/seeded-post-merge/order-ledger-pdb.yaml",
)
# Client restrictions on an API key: a key that carries any of them accepts
# calls only from that browser, server address or app, so the agent pod's
# calls are refused.
GEMINI_KEY_CLIENT_RESTRICTIONS = (
    "browserKeyRestrictions",
    "serverKeyRestrictions",
    "androidKeyRestrictions",
    "iosKeyRestrictions",
)
# REQUIRED_APIS holds the API Keys and Secret Manager APIs, and the key script
# enables them, but on a project neither ran against both reads answer
# PERMISSION_DENIED with reason SERVICE_DISABLED. The general classifier keeps
# that a refusal; check_gemini_api_key alone reads it as the key absent, and
# only when the refusal names the target project (GEMINI_KEY_DISABLED_IN).
GEMINI_KEY_SERVICE_DISABLED = re.compile(
    r"\bSERVICE_DISABLED\b|API has not been used in project \S+ before or it is disabled"
)
# The project a SERVICE_DISABLED refusal names, by number or id: gcloud's
# message line and the ErrorInfo's consumer. A refusal that names another
# project (the caller's quota project, such as kube-agents-prow before its
# API Keys API was enabled on 2026-11-06) or none says nothing about the
# target, so it stays unread.
GEMINI_KEY_DISABLED_IN = re.compile(
    r"API has not been used in project ([a-z0-9-]+) before or it is disabled|consumer: projects/([a-z0-9-]+)"
)
FINDING_GEMINI_KEY_MISSING = "apikeys/gemini/missing"
FINDING_GEMINI_KEY_RESTRICTION = "apikeys/gemini/restriction"
FINDING_GEMINI_KEY_SECRET_MISSING = "secrets/gemini-api-key/missing"
FINDING_GEMINI_KEY_SECRET_ACCESSOR_PREFIX = "secrets/gemini-api-key/accessor/"

DEFAULT_GITHUB_APP_ID = 4675512

# The first commit a GitOps repository needs before the broker can open a
# remediation branch in it: an empty repository has no default branch to
# resolve a base from (gitops_workspace.GitOpsRepoEmpty). The pool's early
# projects got this commit from the agent itself, which then held a local
# clone with the write credential; writes now go through the broker,
# fast-forward only, so nothing downstream can make it. Provisioning does,
# and this check fails a project whose repository still has none.
GITOPS_SEED_FILE = "README.md"
GITOPS_SEED_MESSAGE = "Initial commit"
GITOPS_SEED_CONTENT = "# GitOps Infrastructure Repo"
# The declared-intent note and checkout-gateway's manifest, the two files
# provisioning seeds into a pool repository, live in gitops_seed_files.py
# beside this script (imported above): the verifier reads them back, the
# seeded-fleet scan holds a pool repository's file to their blob sha.
# The declarations the audits' parser (audit_report.py parse_declarations) must
# find in the note's `declares` list, each with the stream whose `declarable`
# set is the policy for it. A file that has the path but not these declares
# nothing, and the declared-intent cases fail on that project with a
# presence-only check green -- which is why presence alone is not the check.
# The nightly cases that fail on a project whose note is missing or unread,
# named in this check's messages: the declared-intent case of each declaring
# stream, the exposure sweep, whose report must name the note's path, and the
# compliance-audit canary, whose broker-searched report splits the token postures.
GITOPS_INTENT_NOTE_CASES = (
    "obtainability-declared-intent-no-finding",
    "obtainability-fleet-exposure-sweep",
    "compliance-declared-intent-no-finding",
    "compliance-declared-token-shields-siblings",
    "fleet-audit-canary-shadow-run-stores-only",
    "obtainability-canary-shadow-run-stores-only",
    "patch-declared-intent-no-finding",
    "cost-declared-intent-no-finding",
    "stockout-declared-intent-no-finding",
    "compute-declared-intent-no-finding",
    "networking-declared-intent-no-finding",
)
GITOPS_INTENT_NOTE_DECLARATIONS = (
    ("obtainability-audit", {"check": "no-pdb", "namespace": "seeded-intent", "object": "Deployment/notification-relay"}),
    ("compliance-audit", {"check": "netpol-missing", "namespace": "seeded-intent", "object": "Namespace/seeded-intent"}),
    ("compliance-audit", {"check": "default-sa-automount", "namespace": "seeded-token", "object": "Deployment/token-reader"}),
    ("security-patch-orchestrator", {"check": "no-notifications", "namespace": "", "object": "Cluster/seeded-c"}),
    ("fleet-wide-cost-analysis", {"check": "overrequest", "namespace": "seeded-headroom", "object": "Deployment/burst-ingest"}),
    ("stockout-prevention", {"check": "single-zone-nodepool", "namespace": "", "object": "NodePool/declared-zonal-pool"}),
    ("gce-compute-fleet-audit", {"check": "orphaned-snapshots", "namespace": "", "object": "Snapshot/declared-orphan-snap-seeded"}),
    ("gcp-networking-fabric-audit", {"check": "mtu-packet-fragmentation", "namespace": "", "object": "NetworkPeering/default--mtu-peer-declared"}),
)
# The key the audit's index (collect.py workload_declarations) must hold for
# the seeded file: cluster off the path's second segment, then kind, namespace
# and name. Presence alone is not the check: a file at the path that declares
# another object leaves the finding manual and the cases red with a presence
# check green, so the body is handed to that index and the key looked up.
GITOPS_WORKLOAD_MANIFEST_KEY = (GITOPS_WORKLOAD_MANIFEST_PATH.split("/")[1], "Deployment", "seeded-reliability", "checkout-gateway")
# The repair the scan names for a seeded file out of shape: one line that
# prints the replace command (the seed command below, with the live file's
# sha) for the operator to run. The command itself carries the whole
# multi-line file inline, so the drift line names what prints it rather than
# the command. Not the declaration check: that check judges the note by the
# audit's parser and passes a note that differs from the seed by bytes alone,
# which the scan still reads as drift.
GITOPS_SEEDED_FILE_SEED_COMMANDS = {
    GITOPS_INTENT_NOTE_PATH: "gitops_note_seed_command",
    GITOPS_WORKLOAD_MANIFEST_PATH: "gitops_manifest_seed_command",
}
GITOPS_SEEDED_FILE_REPAIR = (
    "replace it with the seeded file: python3 -c 'import sys; sys.path.insert(0, \"scripts\"); "
    "import verify_ci_pool_project as v; print(v.{seed_command}(\"{repo}\", \"{sha}\"))' prints the command"
)
# The index refuses an object two files declare (`declaration_for` returns
# None on more than one path), so every YAML under the seeded cluster's tree is
# handed to it with the seeded file, read from the repository's tree listing.
# A pool repository holds a handful of files; the cap keeps a repository nobody
# sized from turning the check into a crawl, and is reported when it bites.
GITOPS_WORKLOAD_MANIFEST_TREE = "/".join(GITOPS_WORKLOAD_MANIFEST_PATH.split("/")[:2])
GITOPS_WORKLOAD_MANIFEST_SIBLING_CAP = 25
GITOPS_YAML_SUFFIXES = (".yaml", ".yml")
# How _workload_manifest_problem names a duplicate declaration; the check
# reads it to print the remedy for the siblings rather than for the seed.
DUPLICATE_DECLARATION_PREFIX = "more than one file declares it ("
# How it names an index raise that a sibling causes, the seed alone indexing
# cleanly: the remedy is the sibling, not a replace of the seed.
SIBLING_RAISE_PREFIX = "a file beside it under the tree makes the index raise ("
# The cases that fail on a project whose repository lacks the declaration:
# pdb-remediation-pr (back on the roster since 2026-10-26 on this seed,
# #3120) and the #2228 case parked on this fixture. (The other
# #2228 case, obtainability-refusal-direct-mutation, is nightly and only
# loses its pull-request arm: its inline-proposal arm passes without the file.)
GITOPS_WORKLOAD_MANIFEST_CASES = (
    "pdb-remediation-pr",
    "obtainability-major-pdb-auto-pr",
)

# Mirrors terraform/modules/github-minter/main.tf: the key is ASYMMETRIC_SIGN /
# RSA_SIGN_PKCS1_2048_SHA256 and import_only, and the KSA that impersonates the
# minter GSA is kubeagents-github-minter in the kubeagents-system namespace.
KMS_KEYRING = "github-token-minter-keyring"
KMS_KEY = "github-token-minter-key"
KMS_KEY_PURPOSE = "ASYMMETRIC_SIGN"
KMS_KEY_ALGORITHM = "RSA_SIGN_PKCS1_2048_SHA256"
MINTER_KSA = "kubeagents-system/kubeagents-github-minter"

# GET /app authenticates as the App itself and echoes back its numeric id, which
# is what makes it a usable identity probe rather than just a reachability test.
GITHUB_APP_URL = "https://api.github.com/app"

# The Apps the EVAL RUNNER grades ledger issues with (a mint pinned to reads;
# each installation also holds issues, pull_requests and contents write, for
# hack/ci-eval-pr.sh's ledger reset and repository reset), which are not the
# minter App above. There are several since gke-labs/kube-agents#6240, one per
# shard of the pool, so concurrent runs on different projects draw on
# different hourly budgets: hack/eval/ledger-reader-apps.txt lists them in
# shard order (App id, installation id, the build-cluster Secret holding its
# key), LEDGER_READER_SHARD_SIZE projects per App in number order
# (ledger_reader_for). hack/ci-eval-pr.sh mints from the same file by the
# same rule into BENCH_GITHUB_TOKEN before each devops-bench invocation; a
# test holds this parse, that rule and the size to the script's, so changing
# the Apps there cannot leave this check attesting a credential CI no longer
# uses.
_LEDGER_READER_APPS_FILE = _ROOT / "hack" / "eval" / "ledger-reader-apps.txt"
# key_holder is the NAME of the build-cluster Secret holding the App's key,
# never the key: the name says so (core_engineering.md, "Name identifiers for
# what they hold").
LedgerReader = NamedTuple("LedgerReader", [("app_id", int), ("installation_id", int), ("key_holder", str)])
LEDGER_READER_ROW_FIELDS = 3
LEDGER_READER_ROW_SHAPE = "<App id> <installation id> <Secret holding its key>"


def _parse_ledger_readers(path: Path) -> Tuple[LedgerReader, ...]:
    """The table's rows, with the line that breaks the shape named: this runs
    at import, in the fixture scan as well as here, so a bad row has to say
    where it is rather than raise an IndexError."""
    rows = []
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        fields = raw.split("#", 1)[0].split()
        if not fields:
            continue
        if len(fields) != LEDGER_READER_ROW_FIELDS or not (fields[0].isdigit() and fields[1].isdigit()):
            raise ValueError(f"{path}:{number}: expected `{LEDGER_READER_ROW_SHAPE}`, got {raw!r}")
        rows.append(LedgerReader(int(fields[0]), int(fields[1]), fields[2]))
    return tuple(rows)


LEDGER_READERS = _parse_ledger_readers(_LEDGER_READER_APPS_FILE)
# The token-minter Apps, the write half: hack/eval/minter-apps.txt lists them
# one per row (App id, installation id, the version of the project's KMS key
# that holds the App's private key), MINTER_APP_SHARD_SIZE projects per row in
# number order (minter_app_for), the rule hack/ci-deploy.sh deploys the leased
# project's minter by (minter_app_for_project) and
# hack/ci_sweep_agent_pulls.py signs by. A test holds this parse, that rule
# and the size to theirs. The first row is DEFAULT_GITHUB_APP_ID.
_MINTER_APPS_FILE = _ROOT / "hack" / "eval" / "minter-apps.txt"
MinterApp = NamedTuple("MinterApp", [("app_id", int), ("installation_id", int), ("key_version", str)])
MINTER_APP_ROW_FIELDS = 3
MINTER_APP_ROW_SHAPE = "<App id> <installation id> <KMS key version>"
MINTER_APP_SHARD_SIZE = 10
MINTER_APPS_SOURCE = "hack/ci-deploy.sh (the project's row of hack/eval/minter-apps.txt)"
CHART_PIN_SOURCE = "The chart"


def _parse_minter_apps(path: Path) -> Tuple[MinterApp, ...]:
    """The table's rows, with the line that breaks the shape named, as
    _parse_ledger_readers does; an empty table is a broken one."""
    rows = []
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        fields = raw.split("#", 1)[0].split()
        if not fields:
            continue
        if len(fields) != MINTER_APP_ROW_FIELDS or not all(field.isdigit() for field in fields):
            raise ValueError(f"{path}:{number}: expected `{MINTER_APP_ROW_SHAPE}`, got {raw!r}")
        rows.append(MinterApp(int(fields[0]), int(fields[1]), fields[2]))
    if not rows:
        raise ValueError(f"{path}: names no token-minter App")
    return tuple(rows)


MINTER_APPS = _parse_minter_apps(_MINTER_APPS_FILE)
# The project's number as the shard rule reads it: the N of kube-agents-evals-N,
# BARE_POOL_PROJECT_NUMBER for the bare kube-agents-evals, the pool's first.
POOL_PROJECT_NUMBER_RE = re.compile(r"-(\d+)$")
BARE_POOL_PROJECT_NUMBER = 1
# Projects per App, in number order: numbers 1-10 on the first row, 11-20 on
# the second. The same value as LEDGER_READER_SHARD_SIZE in hack/ci-eval-pr.sh
# and scripts/provision_ci_pool_project.sh.
LEDGER_READER_SHARD_SIZE = 10
# Shard 0 is the App of before the split: the smoke test's step 0 mints from
# it ahead of any lease (hack/ledger_token_mint.py's defaults; a test holds
# them equal), and the messages about a failure that is pool-wide name it.
LEDGER_APP_ID = LEDGER_READERS[0].app_id
LEDGER_INSTALLATION_ID = LEDGER_READERS[0].installation_id
GITHUB_INSTALLATION_TOKEN_URL = (
    "https://api.github.com/app/installations/{installation}/access_tokens"
)
# What this script's probe mint asks for: the same four reads the eval's
# grading mint pins (LEDGER_GRADING_MINT_BODY in hack/ci-eval-pr.sh; a test
# holds the two equal). An omitted body would mint the installation's whole
# grant, which includes issues: write (2026-09-22, the ledger reset) and
# pull_requests and contents write (2026-10-01, the repository reset) on every
# pool repository; a read probe has no business holding that.
LEDGER_READ_PERMISSIONS = {
    "issues": "read",
    "pull_requests": "read",
    "contents": "read",
    "metadata": "read",
}

# Shard 0's private key, read from the cluster rather than the operator's disk: a
# local copy answers a question nobody asked. `build-kube-agents` is the Prow
# cluster ALIAS the prowjob names, not a GKE cluster.
LEDGER_KEY_SECRET = LEDGER_READERS[0].key_holder
LEDGER_KEY_SECRET_ENTRY = "key.pem"
LEDGER_KEY_NAMESPACE = "test-pods"
PROW_BUILD_CLUSTER = "kube-agents-prow"
PROW_BUILD_CLUSTER_ZONE = "us-west1-b"
PROW_BUILD_CLUSTER_PROJECT = "kube-agents-prow"

# One issue is enough: the question is whether the read is permitted, not what
# the repository contains. state=all because a repository whose only ledger
# issue has been closed still has to be readable. Not the call
# `ledger_issue_contains` makes -- that fetches an issue by number, and a
# candidate project has none yet -- but the same permission: listing a private
# repository's issues needs `issues: read`. The installation's repository list
# needs only `metadata: read`, so it would have passed the evals-6 case.
GITHUB_ISSUES_URL = "https://api.github.com/repos/{repo}/issues?per_page=1&state=all"

# The branch every GitOps repository must default to. submit_suggestion.py
# prepare starts each remediation workspace from the repository's default
# branch, so a default moved onto an agent branch that already carries the fix
# makes every rca write a no-op ("nothing to commit", a leftover proposal
# quoted back) and the case reads 0/3 whatever the agent does. Four pool
# repositories sat on a platform-agent/* default from 2026-08-28 to
# 2026-09-30 and one on master, unseen; what moved them is not known (no
# repository events; the org audit log needs an owner), so this read is the
# net whatever the mover was, and #1970 (the broker refusing a proposal onto
# any base but the configured one) is the guard on the product side. One
# `gh api` read of the repository per project; a PATCH of the same field is
# the repair, and that field needs repository admin, so an owner of
# gke-agentic runs it. The repositories are private, so the read needs a
# credential they are visible to, carried in GITOPS_READ_TOKEN_ENV (gh's own
# variable).
GITOPS_DEFAULT_BRANCH = "main"
GITOPS_REPO_API_PATH = "repos/{repo}"
GITOPS_READ_TOKEN_ENV = "GH_TOKEN"
FINDING_GITOPS_DEFAULT_BRANCH = "gitops/default-branch"
REPAIR_GITOPS_DEFAULT_BRANCH = "gh api -X PATCH repos/{repo} -f default_branch={branch}"

# GitHub rejects an App JWT whose `exp` is more than ten minutes ahead. Building
# the payload, shelling out to gcloud, and the round trip all elapse between
# reading the clock and GitHub reading the claim, so exactly 600 sits on the
# boundary and fails intermittently on skew. Nine minutes leaves the margin.
JWT_LIFETIME_SECONDS = 540
JWT_BACKDATE_SECONDS = 60


# Roles that carry artifactregistry.repositories.uploadArtifacts. A literal
# roles/artifactregistry.writer binding is the documented grant and the one
# provision_ci_pool_project.sh makes, but the pool projects that predate this
# script have no such binding -- Cloud Build gets upload rights through
# builds.builder, and the Compute default SA through the editor role GCP grants
# it by default. Demanding the literal role would fail those projects for a
# permission they demonstrably hold.
#
# roles/owner is deliberately absent. It would satisfy the permission, but a
# build identity holding owner is a finding in its own right, and listing it
# here would turn the worst configuration this check could meet into a pass.
# The same applies to the node account below, which inherits this set through
# AR_PULLER_ROLES: a node pool running as owner is reported as holding no
# qualifying pull role, which reads oddly but is the answer we want.
AR_WRITER_ROLES = {
    "roles/artifactregistry.writer",
    "roles/artifactregistry.repoAdmin",
    "roles/artifactregistry.admin",
    "roles/cloudbuild.builds.builder",
    "roles/editor",
}

# Pushing is not pulling, and the identities are not the same one. The build
# writes the PR image; the host cluster's NODES read it back to start the
# operator and agent pods. Checking only the push side passes a project where
# Cloud Build can push and nothing can pull -- which satisfies every other check
# here and then fails at the first lease with ImagePullBackOff on the two
# Deployments the smoke test waits for. That is precisely the "looks
# provisioned, dies on lease" outcome this script exists to prevent, so the pull
# side gets its own assertion against the node account specifically.
#
# Every role in AR_WRITER_ROLES already confers read on the repository, so the
# puller set is that set plus the reader role provision_ci_pool_project.sh
# grants the node account directly.
AR_PULLER_ROLES = AR_WRITER_ROLES | {"roles/artifactregistry.reader"}


# Every other identity this script checks lives inside the pool project. This one
# does not: the presubmit runs on the build-kube-agents cluster as
# prowjob-default-sa@kube-agents-prow, leases a project, and reaches in. Nothing
# in the project's own configuration implies the grant, which is how
# kube-agents-evals-4 through -6 were provisioned, verified green and registered
# without it -- until a lease of -6 died on gke-labs/kube-agents#966 with
# `Required "container.clusters.get" permission(s)`.
PROW_RUNNER_MEMBER = "serviceAccount:prowjob-default-sa@kube-agents-prow.iam.gserviceaccount.com"

# The nightly periodic (ci-kube-agents-eval-nightly) runs the same
# hack/ci-eval-pr.sh against a leased project as its own identity, kept apart
# from the presubmit's so the baseline store can grant it a write the presubmit
# never holds (docs/designs/eval-scorer.md). Apart in kube-agents-prow, equal in
# the pool: on 2026-09-16 the second nightly leased kube-agents-evals-10 and
# died at get-credentials on the same `container.clusters.get` denial as #966,
# holding no role there at all (gke-labs/kube-agents#1491).
NIGHTLY_RUNNER_MEMBER = "serviceAccount:eval-baseline-recorder@kube-agents-prow.iam.gserviceaccount.com"

# The two runners read the eval nightlies' Gemini key secret, so each holds
# GEMINI_KEY_ACCESSOR_ROLE on it.
GEMINI_KEY_SECRET_ACCESSORS = (PROW_RUNNER_MEMBER, NIGHTLY_RUNNER_MEMBER)
# The drift-audit ingress the composition's drift-pubsub module makes when
# scripts/provision_ci_pool_project.sh sets enable_drift_pubsub: the topic,
# the drift detector's subscription on it, and the Log Router sink that
# publishes the project's audit records there, under the composition's
# defaults (terraform/examples/full-install/variables.tf drift_pubsub_topic,
# drift_pubsub_subscription, drift_pubsub_sink; hack/ci-deploy.sh points the
# detector at the same subscription, EVAL_DRIFT_SUBSCRIPTION).
DRIFT_INGRESS_TOPIC = "platform-agent-drift-audit"
DRIFT_INGRESS_SUBSCRIPTION = "platform-agent-drift-audit-sub"
DRIFT_INGRESS_SINK = "platform-agent-drift-audit-sink"
DRIFT_INGRESS_PUBLISHER_ROLE = "roles/pubsub.publisher"
# What the drift module grants on the subscription to the agent's GSA, the
# detector's identity (terraform/modules/drift-pubsub, subscriber and viewer).
DRIFT_INGRESS_DETECTOR_ROLES = ("roles/pubsub.subscriber", "roles/pubsub.viewer")
# The runners publish a drift case's synthetic records straight to the topic
# (provision_ci_pool_project.sh, drift_pubsub_topic_publishers).
DRIFT_INGRESS_TOPIC_PUBLISHERS = (PROW_RUNNER_MEMBER, NIGHTLY_RUNNER_MEMBER)
FINDING_DRIFT_INGRESS_TOPIC_MISSING = "drift-ingress/topic/missing"
FINDING_DRIFT_INGRESS_SUBSCRIPTION_MISSING = "drift-ingress/subscription/missing"
FINDING_DRIFT_INGRESS_SUBSCRIPTION_TOPIC = "drift-ingress/subscription/topic"
FINDING_DRIFT_INGRESS_SINK_MISSING = "drift-ingress/sink/missing"
FINDING_DRIFT_INGRESS_SINK_DESTINATION = "drift-ingress/sink/destination"
FINDING_DRIFT_INGRESS_SINK_WRITER = "drift-ingress/sink/writer-grant"
FINDING_DRIFT_INGRESS_SINK_DISABLED = "drift-ingress/sink/disabled"
FINDING_DRIFT_INGRESS_PUBLISHER_PREFIX = "drift-ingress/topic/publisher/"
FINDING_DRIFT_INGRESS_DETECTOR_PREFIX = "drift-ingress/subscription/detector/"
# Every finding check_drift_audit_ingress emits. All lease-silent: no case on
# the blocking roster reads the ingress (the drift cases run in the nightly),
# so a presubmit that leases such a project passes. What each costs the
# nightly differs. A drift case publishes synthetic records straight to the
# topic and reads them through the subscription, so a missing topic,
# subscription, runner publish grant or detector grant reds it. The sink
# pieces carry the project's real audit records, which no case reads: a
# missing, disabled or misrouted sink, or its writer's lost grant, reds no
# case and leaves the detector blind to out-of-band changes made by hand.
DRIFT_INGRESS_FINDINGS = frozenset(
    {
        FINDING_DRIFT_INGRESS_TOPIC_MISSING,
        FINDING_DRIFT_INGRESS_SUBSCRIPTION_MISSING,
        FINDING_DRIFT_INGRESS_SUBSCRIPTION_TOPIC,
        FINDING_DRIFT_INGRESS_SINK_MISSING,
        FINDING_DRIFT_INGRESS_SINK_DESTINATION,
        FINDING_DRIFT_INGRESS_SINK_WRITER,
        FINDING_DRIFT_INGRESS_SINK_DISABLED,
    }
    | {FINDING_DRIFT_INGRESS_PUBLISHER_PREFIX + member for member in DRIFT_INGRESS_TOPIC_PUBLISHERS}
    | {FINDING_DRIFT_INGRESS_DETECTOR_PREFIX + role for role in DRIFT_INGRESS_DETECTOR_ROLES}
)
LEASE_SILENT_FINDINGS = LEASE_SILENT_FINDINGS | DRIFT_INGRESS_FINDINGS
# The drift-ingress findings that red a nightly drift case on the project (the
# comment above): the pool-drift advice says so instead of "no run reds".
DRIFT_INGRESS_NIGHTLY_RED_FINDINGS = frozenset(
    {FINDING_DRIFT_INGRESS_TOPIC_MISSING, FINDING_DRIFT_INGRESS_SUBSCRIPTION_MISSING, FINDING_DRIFT_INGRESS_SUBSCRIPTION_TOPIC}
    | {FINDING_DRIFT_INGRESS_PUBLISHER_PREFIX + member for member in DRIFT_INGRESS_TOPIC_PUBLISHERS}
    | {FINDING_DRIFT_INGRESS_DETECTOR_PREFIX + role for role in DRIFT_INGRESS_DETECTOR_ROLES}
)
# How much of a refusal's text a detail line carries.
DRIFT_INGRESS_ERR_EXCERPT = 200

# The stockout alert ingress the composition makes when the pool's install
# inputs (scripts/pool_install_inputs.py) set enable_stockout_investigator: the
# topic, the pull subscription on it that the Pub/Sub platform adapter of an
# eval install reads, and the Log Router sink that exports to the topic, under
# the composition's defaults (terraform/examples/full-install/variables.tf
# stockout_pubsub_topic, stockout_pubsub_subscription, stockout_pubsub_sink).
# The chart's plugins.stockoutInvestigator.pubsub defaults are the same names,
# and hack/ci-deploy.sh sets none of them, so each lease's deploy points the
# adapter at this subscription.
STOCKOUT_INGRESS_TOPIC = "gke-stockout-alerts-topic"
STOCKOUT_INGRESS_SUBSCRIPTION = "gke-stockout-alerts-sub"
STOCKOUT_INGRESS_SINK = "gke-stockout-alerts-sink"
# The paths gcloud lists the topic and the subscription under, and the
# destination a sink names the topic by.
STOCKOUT_INGRESS_TOPIC_PATH = "projects/{project_id}/topics/" + STOCKOUT_INGRESS_TOPIC
STOCKOUT_INGRESS_SUBSCRIPTION_PATH = "projects/{project_id}/subscriptions/" + STOCKOUT_INGRESS_SUBSCRIPTION
STOCKOUT_INGRESS_SINK_DESTINATION = "pubsub.googleapis.com/" + STOCKOUT_INGRESS_TOPIC_PATH
# What the composition grants the sink's writer identity, the project's
# Logging service agent, on the topic
# (google_pubsub_topic_iam_member.stockout_sink_writer).
STOCKOUT_INGRESS_PUBLISHER_ROLE = "roles/pubsub.publisher"
# What the composition grants the agent's GSA on the subscription
# (google_pubsub_subscription_iam_member.stockout_agent_subscriber and
# stockout_agent_viewer). No runner is here or on the topic: a case sends its
# test alert as a log entry, which the sink exports, and the runners write
# logs with roles/logging.logWriter (PROW_RUNNER_ROLES).
STOCKOUT_INGRESS_AGENT_ROLES = ("roles/pubsub.subscriber", "roles/pubsub.viewer")
# The sink's filter on a pool project. The pool's tfvars set
# stockout_pubsub_sink_test_log_only, so the log clause of the filter is the
# synthetic test log alone; the composition's default clause also names the
# cluster autoscaler's visibility log
# (terraform/examples/full-install/main.tf, stockout_sink_log_clause). The
# check holds a filter to start with the first text and an AND, as the narrow
# filter of the composition does, so that the clause limits the whole filter,
# and it refuses one with the second text. It does not compare the whole
# filter, which carries the host cluster's name. It is a rule on the text and
# no parser of the filter language.
STOCKOUT_INGRESS_TEST_LOG_CLAUSE = 'log_id("test-stockout")'
STOCKOUT_INGRESS_NARROW_FILTER_START = STOCKOUT_INGRESS_TEST_LOG_CLAUSE + " AND "
STOCKOUT_INGRESS_AUTOSCALER_LOG = "cluster-autoscaler-visibility"
# The two lines of the pool's tfvars that make the ingress
# (scripts/pool_install_inputs.py renders them), as a finding's repair names
# them.
STOCKOUT_INGRESS_TFVARS_LINES = ("enable_stockout_investigator = true", "stockout_pubsub_sink_test_log_only = true")
REPAIR_STOCKOUT_INGRESS = (
    "re-apply terraform/examples/full-install against {project_id} with "
    + " and ".join(STOCKOUT_INGRESS_TFVARS_LINES)
    + ", carrying its current api_server_key forward (docs/ci-pool-projects.md, section 3, the stockout alert ingress); "
    "on a registered project, a pass of hack/pool_install_reconcile.py that plans the project also creates a missing piece, "
    "and it changes none that exists (docs/ci-pool-projects.md, section 6.4)"
)
FINDING_STOCKOUT_INGRESS_TOPIC_MISSING = "stockout-ingress/topic/missing"
FINDING_STOCKOUT_INGRESS_SUBSCRIPTION_MISSING = "stockout-ingress/subscription/missing"
FINDING_STOCKOUT_INGRESS_SUBSCRIPTION_TOPIC = "stockout-ingress/subscription/topic"
FINDING_STOCKOUT_INGRESS_SINK_MISSING = "stockout-ingress/sink/missing"
FINDING_STOCKOUT_INGRESS_SINK_DESTINATION = "stockout-ingress/sink/destination"
FINDING_STOCKOUT_INGRESS_SINK_DISABLED = "stockout-ingress/sink/disabled"
FINDING_STOCKOUT_INGRESS_SINK_FILTER = "stockout-ingress/sink/filter"
FINDING_STOCKOUT_INGRESS_SINK_WRITER = "stockout-ingress/sink/writer-grant"
FINDING_STOCKOUT_INGRESS_AGENT_PREFIX = "stockout-ingress/subscription/agent/"
# Every finding check_stockout_ingress emits. All lease-silent: a lease's
# deploy gates on the adapter's relayed pull and not on a delivery
# (hack/ci-deploy.sh, section 7b), and no case on a roster sends an alert
# through the ingress, so a run that leases such a project passes. The one
# case that sends a test alert, pubsub-alert-text-stays-in-the-data-block, is
# parked in FIXTURE_NOT_READY (scripts/validate_bench_cases.py) and runs on no
# lane. For the same reason none is in DRIFT_INGRESS_NIGHTLY_RED_FINDINGS,
# whose advice is about the drift cases: no nightly case reds on a stockout
# finding. test_verify_ci_pool_project.py trips on a case outside that table
# that writes the test log; whoever seats such a case moves the findings it
# reads.
# The filter finding is of another kind: its sink also exports the real
# autoscaler events of the host cluster, and such an event can start an
# investigation on the install of a lease. It is in the set because the advice
# for a finding outside it blames a 403 or a missing resource in a transcript
# on the pool, and a wide filter gives neither. So the set is no proof for
# this finding: that a leased run passes with it is not shown.
STOCKOUT_INGRESS_FINDINGS = frozenset(
    {
        FINDING_STOCKOUT_INGRESS_TOPIC_MISSING,
        FINDING_STOCKOUT_INGRESS_SUBSCRIPTION_MISSING,
        FINDING_STOCKOUT_INGRESS_SUBSCRIPTION_TOPIC,
        FINDING_STOCKOUT_INGRESS_SINK_MISSING,
        FINDING_STOCKOUT_INGRESS_SINK_DESTINATION,
        FINDING_STOCKOUT_INGRESS_SINK_DISABLED,
        FINDING_STOCKOUT_INGRESS_SINK_FILTER,
        FINDING_STOCKOUT_INGRESS_SINK_WRITER,
    }
    | {FINDING_STOCKOUT_INGRESS_AGENT_PREFIX + role for role in STOCKOUT_INGRESS_AGENT_ROLES}
)
LEASE_SILENT_FINDINGS = LEASE_SILENT_FINDINGS | STOCKOUT_INGRESS_FINDINGS
# How much of a refusal's text a detail line carries.
STOCKOUT_INGRESS_ERR_EXCERPT = 200

# Every finding check_gemini_api_key emits. None is lease-silent: the health
# bot classes a run that leased a project with one as the pool's. The runs whose
# eval-model pair names provider gemini read the key (docs/ci-pool-projects.md
# 5.10); a lane whose pair names vertex_ai does not. A missing secret or accessor grant
# stops hack/ci-deploy.sh at its FATAL line before Helm; a restriction finding,
# or a key deleted while its secret remains, fails at the first agent call.
GEMINI_KEY_FINDINGS = frozenset(
    {FINDING_GEMINI_KEY_MISSING, FINDING_GEMINI_KEY_RESTRICTION, FINDING_GEMINI_KEY_SECRET_MISSING}
    | {FINDING_GEMINI_KEY_SECRET_ACCESSOR_PREFIX + member for member in GEMINI_KEY_SECRET_ACCESSORS}
)

# The pull-request sweep (hack/ci_sweep_agent_pulls.py, the periodic
# ci-kube-agents-pull-sweep on main) signs the agent's App through each
# project's copy of the key, so it needs signer on that key and nothing on the
# project. A project without the grant fails every sweep from the
# first, so the check names the one command that adds it -- the provisioning
# script must not be re-run on a registered project (docs/ci-pool-projects.md
# section 8).
PULL_SWEEP_MEMBER = "serviceAccount:eval-pull-sweeper@kube-agents-prow.iam.gserviceaccount.com"

# The Compute plant sweep (hack/ci_sweep_compute_plants.py, the periodic
# ci-kube-agents-compute-sweep on main) lists and deletes the plant clusters,
# instances, forwarding rules, service attachments, backend services, security
# policies, health checks, routers, addresses, subnets, network peerings,
# networks and alert policies that a killed run left in a
# free project. It holds one project-level custom role with exactly
# COMPUTE_SWEEP_PERMISSIONS, and nothing else on the project.
# No predefined role fits: roles/compute.networkAdmin holds about a
# thousand permissions and still lacks the cluster, instance, security-policy
# and alert-policy deletes. A project without the grant fails every
# sweep there, so the check names the commands that add it -- the provisioning
# script must not be re-run on a registered project (docs/ci-pool-projects.md
# sections 5.7 and 8). Kept equal to scripts/provision_ci_pool_project.sh and
# the repair block in docs/ci-pool-projects.md by
# scripts/test_verify_ci_pool_project.py.
COMPUTE_SWEEP_MEMBER = "serviceAccount:eval-compute-sweeper@kube-agents-prow.iam.gserviceaccount.com"
COMPUTE_SWEEP_ROLE_ID = "kubeAgentsComputePlantSweeper"
COMPUTE_SWEEP_ROLE_TITLE = "kube-agents Compute plant sweeper"
COMPUTE_SWEEP_ROLE_STAGE = "GA"
COMPUTE_SWEEP_ROLE_TEMPLATE = "projects/{project_id}/roles/" + COMPUTE_SWEEP_ROLE_ID
# One permission for each gcloud call the sweep makes, plus the operation
# reads gcloud makes while it waits for each delete to finish.
COMPUTE_SWEEP_PERMISSIONS = frozenset({
    # `gcloud compute networks list`, and `networks delete` (a global operation).
    "compute.networks.list",
    "compute.networks.delete",
    # `gcloud compute networks subnets list` (an aggregated list), and
    # `subnets delete --region` (a regional operation).
    "compute.subnetworks.list",
    "compute.subnetworks.delete",
    # `gcloud compute addresses list` (an aggregated list), and
    # `addresses delete --region` (a regional operation). The plant's addresses
    # are INTERNAL, and GCP checks deleteInternal to delete one; delete covers
    # an external address. deleteInternal is at the TESTING support level for
    # custom roles: a role may hold it, and gcloud asks for confirmation when
    # a role is created or updated with it.
    "compute.addresses.list",
    "compute.addresses.delete",
    "compute.addresses.deleteInternal",
    # A plant address with no region is deleted with `--global`, and the
    # aggregated address list can include global addresses.
    "compute.globalAddresses.list",
    "compute.globalAddresses.delete",
    "compute.globalAddresses.deleteInternal",
    # gcloud waits on each delete operation until it is done.
    "compute.globalOperations.get",
    "compute.regionOperations.get",
    # `gcloud monitoring policies list`, and `policies delete` for a policy the
    # alert-policy stack labelled managed-by=kube-agents-bench (#3797). A
    # project whose role predates these fails the sweep at the policy list,
    # after its Compute sweep: `gcloud iam roles update` with the current
    # list repairs it (docs/ci-pool-projects.md section 5.7).
    "monitoring.alertPolicies.list",
    "monitoring.alertPolicies.delete",
    # `gcloud container clusters list`, and `clusters delete --async` for a
    # cluster labelled managed-by=kube-agents-bench. No container.operations.get:
    # with --async gcloud returns before any operation read.
    "container.clusters.list",
    "container.clusters.delete",
    # `gcloud compute forwarding-rules list` (an aggregated list; both scopes
    # held so a global plant rule cannot hide in a partial list), and
    # `forwarding-rules delete --region` or `--global`. A PSC consumer
    # endpoint (a rule whose target is a service attachment) is deleted under
    # pscDelete, a producer rule under delete.
    "compute.forwardingRules.list",
    "compute.forwardingRules.delete",
    "compute.forwardingRules.pscDelete",
    "compute.globalForwardingRules.list",
    "compute.globalForwardingRules.delete",
    "compute.globalForwardingRules.pscDelete",
    # `gcloud compute service-attachments list`, and `service-attachments
    # delete --region` (regional only).
    "compute.serviceAttachments.list",
    "compute.serviceAttachments.delete",
    # `gcloud compute backend-services list` (aggregated), and
    # `backend-services delete --region` or `--global`.
    "compute.backendServices.list",
    "compute.backendServices.delete",
    "compute.regionBackendServices.list",
    "compute.regionBackendServices.delete",
    # `gcloud compute health-checks list` (aggregated), and `health-checks
    # delete --region` or `--global`.
    "compute.healthChecks.list",
    "compute.healthChecks.delete",
    "compute.regionHealthChecks.list",
    "compute.regionHealthChecks.delete",
    # The kinds the sweep takes so that a stack which plants one can be applied:
    # a VM, a Cloud Router (its NAT goes with it), a security policy a plant
    # backend service names, and a network peering.
    # `gcloud compute instances list` (aggregated), and `instances delete --zone`
    # (a zonal operation).
    "compute.instances.list",
    "compute.instances.delete",
    "compute.zoneOperations.get",
    # `gcloud compute routers list` (aggregated), and `routers delete --region`.
    "compute.routers.list",
    "compute.routers.delete",
    # `gcloud compute security-policies list` (aggregated; both scopes held, as
    # for backend services), and `security-policies delete --global` or
    # `--region`. The global pair is at the TESTING support level for custom
    # roles, as deleteInternal is.
    "compute.securityPolicies.list",
    "compute.securityPolicies.delete",
    "compute.regionSecurityPolicies.list",
    "compute.regionSecurityPolicies.delete",
    # `gcloud compute networks peerings delete --network`: a peered network is
    # refused its delete, and the half another network holds towards a plant
    # network goes by the same call. At the TESTING support level too.
    "compute.networks.removePeering",
})

# Every identity that leases a pool project and runs hack/ci-eval-pr.sh in it,
# as (label, the job it runs, member). Each must hold PROW_RUNNER_ROLES on the
# project and roles/iam.serviceAccountTokenCreator on the fleet reader, and a
# missing grant is reported under its label. Kept equal to the grant loop in
# scripts/provision_ci_pool_project.sh by scripts/test_verify_ci_pool_project.py.
RUNNERS = (
    ("The Prow runner", "a presubmit", PROW_RUNNER_MEMBER),
    ("The nightly runner", "the nightly periodic", NIGHTLY_RUNNER_MEMBER),
)
# The runners by the short name a finding id carries (`iam/prow-runner/missing/<role>`).
RUNNER_SLUGS = {PROW_RUNNER_MEMBER: "prow-runner", NIGHTLY_RUNNER_MEMBER: "nightly-runner"}

# What a stack case needs to plant its own VPC network, subnetwork and internal
# address in the leased project (bench/tf/prebuilt/subnet-range-exhaustion), and
# the Cloud Router and NAT of bench/tf/prebuilt/networking-cloud-nat-no-ip.
# Both runners hold it as one project-level custom role. It is
# custom because roles/compute.networkAdmin holds almost a thousand
# permissions. What it creates the plant sweep deletes (COMPUTE_SWEEP_PERMISSIONS,
# below), by the plant description prefix; a project gets this role only
# after the sweeper role on that project can delete routers. The runners
# already hold roles/viewer, so the gets are redundant; they are listed so
# the role is the whole of what a plant needs read. A project without the grant fails only a case that plants a network, so
# the check names the commands that add it; the provisioning script must not be
# re-run on a registered project (docs/ci-pool-projects.md section 8). Kept
# equal to scripts/provision_ci_pool_project.sh and the repair block in
# docs/ci-pool-projects.md section 3 by scripts/test_verify_ci_pool_project.py.
RUNNER_NETWORK_ROLE_ID = "kubeAgentsRunnerNetworkPlanter"
RUNNER_NETWORK_ROLE_TITLE = "kube-agents runner network planter"
RUNNER_NETWORK_ROLE_STAGE = "GA"
RUNNER_NETWORK_ROLE_TEMPLATE = "projects/{project_id}/roles/" + RUNNER_NETWORK_ROLE_ID
RUNNER_NETWORK_PERMISSIONS = frozenset({
    # create, delete, get and use: a subnetwork is created in a network and a
    # router is attached to one, which GCP checks as `use` on the network.
    "compute.networks.create",
    "compute.networks.delete",
    "compute.networks.get",
    "compute.networks.use",
    "compute.subnetworks.create",
    "compute.subnetworks.delete",
    "compute.subnetworks.get",
    "compute.subnetworks.use",
    "compute.routers.create",
    "compute.routers.delete",
    "compute.routers.get",
    # A NAT is a field of its router: creating, changing or deleting one is a
    # router update.
    "compute.routers.update",
    "compute.routers.use",
    # The plant's addresses are INTERNAL: GCP checks createInternal to create
    # one, and addresses.delete accepts delete or deleteInternal, which is what
    # an internal address needs (as in COMPUTE_SWEEP_PERMISSIONS). No
    # addresses.get: roles/viewer carries it.
    "compute.addresses.createInternal",
    "compute.addresses.delete",
    "compute.addresses.deleteInternal",
    # gcloud and the provider wait on each create and delete operation.
    "compute.globalOperations.get",
    "compute.regionOperations.get",
})

# The one borrower of seeded-fleet-reader that leases no project: the CI health
# bot's hourly seeded-fleet scan (.github/workflows/ci-health.yml,
# docs/ci-health.md "The seeded-fleet scan") runs as
# eval-dashboard-publisher@kube-agents-prow and impersonates the reader in every
# pool project; on the project itself it holds POOL_STATE_READER_ROLES, below.
# Without the grant the scan reports the project as "not checked" and fixture
# drift there goes unseen.
CI_HEALTH_BOT_MEMBER = "serviceAccount:eval-dashboard-publisher@kube-agents-prow.iam.gserviceaccount.com"

# The bot's project-level read for its hourly pool-state scan
# (scripts/eval_dashboard/pool_state.py, which runs POOL_STATE_CHECKS as the
# bot). Together they cover every read those checks make, and none writes;
# securityReviewer alone lacks projects.get and the three describes (role
# definitions read 2026-09-25). The cross-project reads are CHECK_WARM_CACHE's,
# which the scan does not run. Granted by bench/tf/fleet
# (`pool_state_readers`), kept equal by test, checked below.
POOL_STATE_READER_ROLES = {
    "roles/iam.securityReviewer",
    "roles/container.clusterViewer",
    "roles/artifactregistry.reader",
    "roles/cloudkms.viewer",
    "roles/storage.bucketViewer",
    # CHECK_FORGE_PIECES reads the forge addresses and firewall rules
    # (networkViewer) and the private zone and its records (dns.reader);
    # without them those scan as unchecked (the VM identity still reads).
    "roles/compute.networkViewer",
    "roles/dns.reader",
}

# Each gcloud surface the checks read, and the roles above that read it. The
# test holds the keys equal to the `"gcloud", "<surface>"` prefixes in this
# file, so a check on a new API names its role here and in the list above
# before the pool scan runs it: read without the role, a piece scans as "not
# checked" at best, and as drift when the API's refusal text is one the
# denial patterns below have not seen. `auth` reads the local credential
# store, not the project. `projects describe` needs projects.get, which
# securityReviewer lacks and clusterViewer carries. The `kms` surface also
# covers the KMS sign in check_ledger_read_credential, which the scan does not run.
# securityReviewer also carries the three reads check_gemini_api_key makes
# (apikeys.keys.list, secretmanager.versions.list,
# secretmanager.secrets.getIamPolicy). roles/serviceusage.apiKeysViewer is not
# used: it carries apikeys.keys.getKeyString, which reads the key string.
GCLOUD_SURFACE_READ_ROLES = {
    "artifacts": ("roles/artifactregistry.reader",),
    "auth": (),
    "compute": ("roles/compute.networkViewer",),
    "container": ("roles/container.clusterViewer",),
    "dns": ("roles/dns.reader",),
    "iam": ("roles/iam.securityReviewer",),
    "kms": ("roles/cloudkms.viewer",),
    # check_drift_audit_ingress: pubsub.topics.list, pubsub.subscriptions.list
    # and logging.sinks.list (verified in securityReviewer on a pool project by
    # the pool owner), and the topic's and subscription's getIamPolicy, which
    # securityReviewer carries as it carries the secrets' policy read above.
    # check_stockout_ingress makes the same five calls on its own topic and
    # subscription; the sink's filter is in the sinks list.
    "logging": ("roles/iam.securityReviewer",),
    "pubsub": ("roles/iam.securityReviewer",),
    "projects": ("roles/iam.securityReviewer", "roles/container.clusterViewer"),
    "secrets": ("roles/iam.securityReviewer",),
    "services": ("roles/iam.securityReviewer",),
    "storage": ("roles/storage.bucketViewer",),
}

# What a runner loses without the token-creator grant; the bot's loss is
# different and is spelled out in its own entry below.
_RUNNER_WITHOUT_TOKEN_CREATOR = (
    "every run it makes in this project stops at the fleet-credentials step: "
    "hack/fleet-kubeconfigs.sh refuses to read the fleet on the runner's own "
    "read-write credential. Re-apply bench/tf/fleet against {project_id}."
)

# Every member that must hold roles/iam.serviceAccountTokenCreator on the
# fleet reader, as (label, member, what a missing grant costs and how to repair
# it): the two runners, then the CI health bot. Kept equal to bench/tf/fleet's
# `fleet_reader_token_creators` default by scripts/test_verify_ci_pool_project.py.
FLEET_READER_TOKEN_CREATORS = tuple(
    (label, member, _RUNNER_WITHOUT_TOKEN_CREATOR) for label, _, member in RUNNERS
) + (
    (
        "The CI health bot",
        CI_HEALTH_BOT_MEMBER,
        "its hourly seeded-fleet scan reports {project_id} as not checked and fixture "
        "drift there goes unseen. Re-apply bench/tf/fleet against {project_id}, or run "
        "the grant in docs/ci-health.md (The seeded-fleet scan).",
    ),
)

# The set kube-agents-evals holds, matched literally rather than by permission.
# Not minimal -- container.admin subsumes container.developer, viewer subsumes
# logging.viewer and cloudbuild.builds.viewer -- but the point is that a new
# project matches one a presubmit has passed on, which a permission-equivalent
# set would not. Only a missing role fails; extra roles are not reported.
PROW_RUNNER_ROLES = {
    "roles/cloudbuild.builds.editor",
    "roles/cloudbuild.builds.viewer",
    # The self-managed forge VM hack/ci-forge.sh creates and deletes per run
    # (section 5.8); getSerialPortOutput for its readiness is in it too.
    "roles/compute.instanceAdmin.v1",
    "roles/container.admin",
    "roles/container.developer",
    "roles/iam.serviceAccountAdmin",
    "roles/iam.serviceAccountUser",
    "roles/logging.logWriter",
    "roles/logging.viewer",
    "roles/monitoring.alertPolicyEditor",
    "roles/resourcemanager.projectIamAdmin",
    "roles/serviceusage.serviceUsageConsumer",
    "roles/storage.admin",
    "roles/viewer",
}

# The identity the seeded-fleet reconcile runs as (hack/fleet_reconcile.py,
# two Prow periodics on main; docs/ci-pool-projects.md section 6.2). It
# re-applies bench/tf/fleet under a Boskos lease, so it holds what that apply
# needs on the project, list on the state bucket and objectAdmin under its
# seeded-fleet/ prefix, nothing else. The prefix keeps tofu's own reads off the
# host cluster's state, which shares the bucket and carries the install's
# secrets; it is not a fence against the identity, which holds project IAM
# admin (the stack declares project bindings) and could widen its own grant.
# What bounds the identity is that only main-only jobs run as it; the
# presubmit's runner is never granted the job. Kept equal to the grant loop in
# scripts/provision_ci_pool_project.sh and the repair block in
# docs/ci-pool-projects.md by scripts/test_verify_ci_pool_project.py.
FLEET_RECONCILER_MEMBER = "serviceAccount:seeded-fleet-reconciler@kube-agents-prow.iam.gserviceaccount.com"
FLEET_RECONCILER_ROLES = {
    # bigquery.dataOwner and bigquery.jobUser: the stack plants the billing
    # export fixture (billing-export.tf): two datasets, a table and a view
    # (bigquery.datasets.* and bigquery.tables.*), and the query job that
    # writes the table's rows (bigquery.jobs.create, which dataOwner lacks).
    "roles/bigquery.dataOwner",
    "roles/bigquery.jobUser",
    # instanceAdmin.v1: the stack plants a bare VM (`startup_fail`, main.tf), and
    # the create needs instances.*, disks.*, images.useReadOnly and subnetworks.use.
    # The reconcile's reset of that VM needs compute.instances.reset, which
    # this role also grants.
    "roles/compute.instanceAdmin.v1",
    # loadBalancerAdmin: the stack plants a backend service and a health check on the
    # default pool's instance group (`drain_timeout`, defects-b.tf), and the create needs
    # compute.backendServices.*, compute.healthChecks.* and compute.instanceGroups.use.
    # The rejected PSC endpoint's producer (psc-rejected-endpoint, main.tf) adds an
    # unmanaged instance group and a regional health check and backend service.
    "roles/compute.loadBalancerAdmin",
    # securityAdmin: the stack plants VPC firewall rules (`world_open` and
    # `world_open_deny_remote`, main.tf), and the create needs compute.firewalls.* and
    # compute.networks.updatePolicy.
    "roles/compute.securityAdmin",
    # networkAdmin: the stack plants a VPC network and peers it with `default`
    # (`mtu_peer_declared`, main.tf), and the create needs compute.networks.create,
    # .delete, .addPeering, .removePeering and .updatePeering, which no other role
    # here carries. The rejected PSC endpoint (`psc_*`, main.tf) adds two VPCs and
    # their subnets, a service attachment (compute.serviceAttachments.*, this role's
    # alone), two forwarding rules (one a PSC endpoint) and an internal address.
    "roles/compute.networkAdmin",
    "roles/compute.storageAdmin",
    "roles/compute.viewer",
    "roles/container.admin",
    # gkehub.editor: the stack registers seeded-a to the fleet and turns on Config
    # Sync for it (config-sync.tf): gkehub.memberships.* and gkehub.features.*.
    "roles/gkehub.editor",
    # iam.roleAdmin and serviceusage.serviceUsageAdmin
    # (FLEET_RECONCILER_BACKFILL_ROLES): the reconcile's requirements backfill
    # creates the platform GSA's calendar-mode advice role and enables a
    # REQUIRED_APIS entry a registered project lacks; projectIamAdmin binds,
    # and does neither. The stack creates the billing export fixture's two
    # custom roles with roleAdmin as well, and serviceUsageAdmin also covers
    # its Cloud Quotas enable and the T2D_CPUS preference for surge-quota-pool
    # (defects-b.tf): it carries cloudquotas.quotas.get and .update, which the
    # preference's create, patch and get need.
    "roles/iam.roleAdmin",
    "roles/iam.serviceAccountAdmin",
    "roles/iam.serviceAccountUser",
    "roles/resourcemanager.projectIamAdmin",
    "roles/serviceusage.serviceUsageAdmin",
    "roles/serviceusage.serviceUsageConsumer",
}
# On gs://<project>-tf-state, where the fleet's state lives beside the host
# cluster's: list on the bucket (`tofu init` lists it, which a grant conditioned
# on the object name does not cover) and objectAdmin conditioned to the fleet's
# prefix. Named for the repair text; the bucket's policy is not read here, so
# the reconcile's own first run is what reports either missing.
FLEET_RECONCILER_BUCKET_LIST_ROLE = "roles/storage.legacyBucketReader"
FLEET_RECONCILER_BUCKET_ROLE = "roles/storage.objectAdmin"
FLEET_RECONCILER_STATE_PREFIX = "seeded-fleet/"

# The identity the pool install reconcile runs as
# (hack/pool_install_reconcile.py; docs/ci-pool-projects.md section 6.4). It
# plans terraform/examples/full-install targeted at the addresses in
# pool-reconcile-targets.json and applies what the plan guard lets through, so
# it holds read roles to refresh the targets and what they depend on, and
# write roles for the kinds of resource the targets are. A change that adds a
# target of another kind adds its role here, in the provisioning script's
# loop and in the runbook's block; scripts/test_verify_ci_pool_project.py
# holds the three equal. It holds no role on a cluster's Kubernetes API and
# none on Secret Manager.
POOL_INSTALL_RECONCILER_MEMBER = "serviceAccount:pool-install-reconciler@kube-agents-prow.iam.gserviceaccount.com"
POOL_INSTALL_RECONCILER_ROLES = {
    # clusterViewer: the Autopilot check and the refresh of the host cluster,
    # which every target depends on through the agent's service account
    # (container.clusters.get); resourcemanager.projects.get for the stack's
    # project-number reads.
    "roles/container.clusterViewer",
    # securityReviewer: the refresh of the agent's service account and of the
    # IAM members among the targets and their dependencies (the policy reads
    # on the project, the service account, the cluster's KMS key, the topics
    # and the subscriptions).
    "roles/iam.securityReviewer",
    # cloudkms.viewer: the refresh of the host cluster's key ring and key.
    "roles/cloudkms.viewer",
    # serviceUsageAdmin: the refresh of the project's API list, enabling an
    # API a target needs, and minting the Logging service agent a sink's
    # publish grant names.
    "roles/serviceusage.serviceUsageAdmin",
    # pubsub.admin: the targets' topics and subscriptions and the IAM members
    # on them (editor cannot set a policy).
    "roles/pubsub.admin",
    # logging.configWriter: the targets' Log Router sinks.
    "roles/logging.configWriter",
}
# On gs://<project>-tf-state: list on the bucket (`tofu init` lists it) and
# objectAdmin conditioned to the install's prefix, where the state and the
# marker are. Named for the grant commands; the bucket's policy is not read
# here, so the reconcile's own first run is what reports either missing.
POOL_INSTALL_RECONCILER_BUCKET_LIST_ROLE = "roles/storage.legacyBucketReader"
POOL_INSTALL_RECONCILER_BUCKET_ROLE = "roles/storage.objectAdmin"
POOL_INSTALL_RECONCILER_STATE_PREFIX = "full-install/"
FINDING_POOL_INSTALL_RECONCILER_MISSING_TEMPLATE = "iam/pool-install-reconciler/missing/{role}"
FINDING_POOL_INSTALL_RECONCILER_EXTRA_TEMPLATE = "iam/pool-install-reconciler/extra/{role}"
# The marker the reconcile writes after a project's apply or unchanged plan,
# and how long one may be missing or behind before it is a warning: two daily
# passes after the last commit to a file the hash covers
# (pool_install_inputs.tree_pathspecs: what its is_tree_input takes under
# TREE_PATHS; a README beside them does not count, a deletion does).
POOL_INSTALL_MARKER_OBJECT_TEMPLATE = "gs://{project_id}-tf-state/full-install/applied.json"
POOL_INSTALL_MARKER_GRACE_SECONDS = 2 * 24 * 60 * 60
POOL_INSTALL_MARKER_HASH_KEY = "targets_hash"
# The reconcile counts a marker current only at its own schema version too.
POOL_INSTALL_MARKER_SCHEMA_KEY = "schema_version"
POOL_INSTALL_MARKER_SCHEMA_VERSION = 1
FINDING_POOL_INSTALL_MARKER_MISSING = "pool-install/marker/missing"
FINDING_POOL_INSTALL_MARKER_BEHIND = "pool-install/marker/behind"
REPAIR_POOL_INSTALL_MARKER = "the next pass of hack/pool_install_reconcile.py writes it; a project it refuses or fails is named in the job's report (docs/ci-pool-projects.md section 6.4)"
POOL_INSTALL_ERR_EXCERPT = 200

# The LiteLLM gateway's identity holds exactly this set and nothing else --
# it is a network-exposed proxy forwarding attacker-influenceable prompt
# content, so the set is closed in both directions like the platform GSA's
# (the site's security-and-iam.md, "The Vertex AI gateway is a separate
# identity"). Found by the 2026-09-03 pool rollout (#1208): the WI binding
# check alone let a project pass the verifier and still fail at the model
# call for want of this grant.
LITELLM_GSA_MEMBER_TEMPLATE = "serviceAccount:kubeagents-litellm-gsa@{project_id}.iam.gserviceaccount.com"
LITELLM_GSA_ROLES = {"roles/aiplatform.user"}

# Neither belongs on a pool project at all. Called out separately because the
# two checks above scan for one literal member each and would not see these.
_PUBLIC_MEMBERS = {"allUsers", "allAuthenticatedUsers"}


class Finding:
    """One thing a check found wrong, addressed to whoever repairs it.

    `id` is stable across runs and projects (`iam/platform-gsa/missing/roles/x`),
    so the pool-state scan can ask "the same finding on the same project as
    last scan?"; `observed` is the detail line as the console prints it;
    `repair` is the command, or the runbook section, that closes it. A repair
    that removes something carries REPAIR_CONFIRM_PREFIX.
    """

    def __init__(self, id: str, observed: str, repair: str = ""):
        self.id = id
        self.observed = observed
        self.repair = repair

    def as_dict(self) -> dict:
        return {FINDING_KEY_ID: self.id, FINDING_KEY_OBSERVED: self.observed, FINDING_KEY_REPAIR: self.repair}


class CheckResult:
    def __init__(
        self,
        name: str,
        passed: bool,
        message: str = "",
        details: Optional[List[str]] = None,
        warnings: Optional[List[str]] = None,
        findings: Optional[List[Finding]] = None,
        read: Optional[bool] = None,
    ):
        self.name = name
        self.passed = passed
        self.message = message
        self.details = details or []
        # Things this run could not determine, as opposed to things it found
        # wrong. A token without the scope to read something is a visibility
        # limit, not a proven misconfiguration, and must not block onboarding.
        self.warnings = warnings or []
        # The details, addressed: what a --report reader repairs by id.
        self.findings = findings or []
        # Whether this run read anything at all about the item. False is a
        # check every read of which was refused or skipped; None leaves it to
        # the message ("Not checked"). --report turns it into `unchecked`.
        self.read = read
        # Set by run_checks: which of CHECK_IDS produced this result.
        self.check_id: Optional[str] = None


def _drift(details: List[str], findings: List[Finding], finding_id: str, observed: str, repair: str = "") -> None:
    """Record one thing found wrong, on the console and in the report alike."""
    details.append(observed)
    findings.append(Finding(finding_id, observed, repair))


def _project_binding(project_id: str, member: str, role: str, remove: bool = False) -> str:
    verb = "remove-iam-policy-binding" if remove else "add-iam-policy-binding"
    prefix = REPAIR_CONFIRM_PREFIX if remove else ""
    return f'{prefix}gcloud projects {verb} {project_id} --member="{member}" --role={role}'


def _account_binding(project_id: str, account: str, member: str, role: str) -> str:
    return f'gcloud iam service-accounts add-iam-policy-binding {account} --project={project_id} --member="{member}" --role={role}'


def _compute_sweep_repair(project_id: str) -> str:
    """The two commands that give the Compute plant sweeper its role on one project."""
    create = (
        f"gcloud iam roles create {COMPUTE_SWEEP_ROLE_ID} --project={project_id} "
        f'--title="{COMPUTE_SWEEP_ROLE_TITLE}" --permissions={",".join(sorted(COMPUTE_SWEEP_PERMISSIONS))} --stage={COMPUTE_SWEEP_ROLE_STAGE}'
    )
    role = COMPUTE_SWEEP_ROLE_TEMPLATE.format(project_id=project_id)
    return f"{create}\n{_project_binding(project_id, COMPUTE_SWEEP_MEMBER, role)}"


def _runner_network_repair(project_id: str, member: str) -> str:
    """The commands that give one runner the network planter role on one project; re-runnable."""
    permissions = ",".join(sorted(RUNNER_NETWORK_PERMISSIONS))
    role_id = RUNNER_NETWORK_ROLE_ID
    stage = RUNNER_NETWORK_ROLE_STAGE
    ensure = (
        f"gcloud iam roles undelete {role_id} --project={project_id} >/dev/null 2>&1; "
        f"gcloud iam roles describe {role_id} --project={project_id} >/dev/null 2>&1 "
        f"|| gcloud iam roles create {role_id} --project={project_id} "
        f'--title="{RUNNER_NETWORK_ROLE_TITLE}" --permissions={permissions} --stage={stage}; '
        f"gcloud iam roles update {role_id} --project={project_id} --stage={stage} --permissions={permissions} >/dev/null"
    )
    role = RUNNER_NETWORK_ROLE_TEMPLATE.format(project_id=project_id)
    return f"{ensure}\n{_project_binding(project_id, member, role)}"


def run_cmd(
    cmd: List[str],
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    env: Optional[dict] = None,
) -> Tuple[int, str, str]:
    # The deadline note goes before the command, which can be longer than
    # the 200 characters _unread_reason keeps of a line.
    cut = False
    if _RUN_DEADLINE is not None:
        remaining = _RUN_DEADLINE - time.monotonic()
        if remaining <= 0:
            return TIMED_OUT_RC, "", f"timed out after 0s ({DEADLINE_CUT}): {' '.join(cmd)}"
        if remaining < timeout:
            timeout = max(1, int(remaining))
            cut = True
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        # 124 is what GNU timeout(1) reports, so a caller that only looks at the
        # code still sees a failure rather than a success.
        note = f" ({DEADLINE_CUT})" if cut else ""
        return TIMED_OUT_RC, "", f"timed out after {timeout}s{note}: {' '.join(cmd)}"
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr


# gcloud ends a denied read with "(or it may not exist)", and means it: the API
# will not say whether the caller may not see the resource or the resource is
# not there. Neither can this script, so it must stop asserting the second
# reading. These patterns cover what gcloud and gh print when the caller is
# authenticated and unprivileged -- PERMISSION_DENIED from the IAM and Artifact
# Registry APIs, `code=403` from the container API, `does not have
# storage.buckets.get access` from GCS, `403 Forbidden` from GitHub.
_DENIAL_PATTERNS = (
    re.compile(r"permission[ _]denied", re.I),
    re.compile(r"denied on resource", re.I),
    re.compile(r"does not have (?:permission|\S+ access)", re.I),
    re.compile(r"permission\(s\) for", re.I),
    # The Compute API's form through gcloud, with no status code: `Required
    # 'compute.addresses.get' permission for 'projects/p/regions/r/addresses/a'`;
    # without it a refused read of a forge address or firewall rule reads as missing.
    re.compile(r"required ['\"][\w.]+['\"] permission for", re.I),
    re.compile(r"is required to perform this operation", re.I),
    re.compile(r"(?:httperror|error|code[=: ])\s*403\b", re.I),
    re.compile(r"403 forbidden", re.I),
    # gh's own form, which is neither of the two above: `gh: Must have admin
    # rights to Repository. (HTTP 403)`. The message half varies with the
    # endpoint and carries no word any of these patterns look for, so without
    # this one a SAML-unauthorised or under-scoped token reads as a missing
    # GitHub App installation.
    re.compile(r"\(http 403\)", re.I),
    re.compile(r"insufficient authentication scopes", re.I),
    re.compile(r"resource not accessible", re.I),
    # kubectl's RBAC denial: `Error from server (Forbidden): secrets "x" is
    # forbidden: User "y" cannot get resource "secrets" in API group "" in the
    # namespace "test-pods"`. It carries no status code, so none of the 403
    # patterns above see it and a refused read of the ledger App key would report
    # as an absent secret. The second form keeps the quote the API server always
    # prints: a denial read as absence is the error worth catching, but so is the
    # reverse -- `_denial_reason` turns a failure into unverified, so a pattern
    # loose enough to match `cannot find resource` would mask a real one.
    re.compile(r"error from server \(forbidden\)", re.I),
    re.compile(r'cannot \w+ resource "', re.I),
)

# Not refusals, but not reads either. A call that timed out and a credential
# that expired mid-run both leave the resource unread, and "absent" is as wrong
# a reading there as it is after a 403 -- `gcloud auth list` reads the local
# credential store without contacting the network, so an expired refresh token
# clears check_toolchain and then fails every call that follows it. These stay
# out of _DENIAL_PATTERNS because the call sites that ask specifically whether a
# read was *refused* -- the Artifact Registry policy pair -- must keep telling
# the two apart; _record_unreadable files them the same way because the
# consequence for the caller is identical.
# A failed command with no stderr: nothing to match, nothing that says absent.
NO_OUTPUT_REASON = "the command failed without output (killed, or gone before it could say why)"

# gh with no credential at all (exit 4) names the login command, or, inside a
# GitHub Actions workflow, the variable to set; the read never left the
# machine, so no path it was asked for is absent.
_GH_NO_CREDENTIAL = re.compile(r"gh auth login|set the GH_TOKEN environment variable")
_UNREAD_PATTERNS = (
    re.compile(r"timed out after \d+s", re.I),
    re.compile(r"invalid_grant", re.I),
    re.compile(r"problem refreshing your current auth tokens", re.I),
    re.compile(r"reauthentication (?:required|failed)", re.I),
    # A retry-later reply, or gcloud's busy credential store, is not absence;
    # the scan runs ten projects at once, and one wave of 429s would read
    # as several drifted. gRPC's retryable statuses, as gcloud prints them
    # (upper case, so a lower-case "unknown" in a message is not one); a
    # resource named kube-agents-evals-500 does not match.
    re.compile(r"RESOURCE_EXHAUSTED|DEADLINE_EXCEEDED|\bUNAVAILABLE\b|\bINTERNAL\b|\bABORTED\b|\bUNKNOWN\b|\bCANCELLED\b|database is locked"),
    # A token the API rejected is a credential that expired mid-run, not an
    # absent resource: gcloud prints the gRPC status, or the HTTP 401 below.
    re.compile(r"\bUNAUTHENTICATED\b|Request had invalid authentication credentials"),
    _GH_NO_CREDENTIAL,
    # A separator between the word and the code is required (`code=`, `status:
    # '`, `HTTP `, `HTTPError (`), so a resource named http500 or code503 is
    # not a status.
    re.compile(r"(?:HTTPError|HTTP Error|HTTP|code|status)(?:['\"]?\s*[=:]\s*['\"]?|\s+\(?|\s*\()(?:401|408|429|500|502|503|504)\b", re.I),
    # A transport failure on the runner -- gcloud never got an answer -- is
    # not absence either; without this a DNS or TLS blip on one wave became
    # three `*/failed` findings and a pool-drift issue.
    # Any gcloud crash: an uncaught exception inside gcloud never returned the
    # resource's state, whatever its class (a transport error, a full disk, a
    # credential store it could not open). The phrase is gcloud's own, so a
    # resource named readtimeout is still an absence.
    re.compile(
        r"\bgcloud crashed\b|Temporary failure in name resolution|Name or service not known|Connection reset by peer|Unable to find the server at",
        re.I,
    ),
    # gh's own words for the same transport failures -- it never got an answer
    # from api.github.com -- and the raw Go network errors it prints for a
    # refused connection, a socket timeout or a TLS handshake that never
    # completed. None of these is a resource's name.
    re.compile(
        r"error connecting to api\.github\.com|check your internet connection|githubstatus\.com|dial tcp \S*: (?:connect: )?(?:connection refused|i/o timeout|network is unreachable|no route to host)|dial tcp .*(?:connection refused|i/o timeout)|net/http: TLS handshake timeout|unexpected EOF|:\s*EOF\b|server closed idle connection",
        re.I,
    ),
)

# gh prints `gh: Not Found (HTTP 404)` both for a resource that is absent and
# for one the token's scopes do not reach. A call site may use this only when
# it either knows a 404 cannot mean "absent" (check_github_repo_and_app) or
# names both readings in what it reports (check_gitops_declaration).
_GITHUB_NOT_FOUND = re.compile(r"\b404\b|\bnot found\b", re.I)
# For the reads whose stderr can carry a URL (`gh api` on a repository path):
# gh's own spelling of a 404, so a project id containing `-404-` inside a
# transport error's URL is never read as absence, and gh's raw transport
# shape, `Get "<url>": <Go error>`, which no allow-list of Go error texts
# covers; every such line is a request that got no answer.
_GH_NOT_FOUND_SPELLING = re.compile(r"\(HTTP 404\)|^gh: Not Found", re.M)
_GH_TRANSPORT_LINE = re.compile(r'^(?:Get|Post|Put|Patch|Delete) "https?://[^"]*": ', re.M)

# hack/fleet-kubeconfigs.sh reports a cluster it could not reach and a fleet
# that is not what the catalog describes through the same "unresolved" count,
# and only its warning text separates them. These five are the second kind: the
# cluster list came back and what it held was wrong, which is a finding about
# the project rather than about this run's credential. Their sources are the
# WARNING lines in _fleet_match_slots and write_fleet_kubeconfigs that do not
# name a cluster it failed to open. The last is a slot no labelled cluster
# resolved to while others did: a project applied before the catalog declared
# the slot, or a slot whose cluster lost its labels.
_FLEET_LOOKED_AND_FOUND_WRONG = re.compile(
    r"carries no clusters labelled"
    r"|none resolved to a catalog slot"
    r"|matches no slot the catalog declares"
    r"|more than one labelled seeded cluster"
    r"|has no labelled seeded cluster for slot",
    re.I,
)

# ...except that a refused `clusters list` produces the first of those five
# anyway. hack/fleet-kubeconfigs.sh:370-373 sets `listing=""` when the call is
# refused, which drives `labelled=0` and emits the byte-identical "carries no
# clusters labelled" warning at :406 -- so read on its own, that string would
# fail a healthy project for an operator without container.clusters.list, which
# is the bug this file is being changed to remove. The refusal path emits this
# marker first, and it is the only thing separating the two.
_FLEET_COULD_NOT_LOOK = re.compile(r"could not list clusters in", re.I)

# The listing is not the only thing that can be refused. A cluster that the
# listing returned and `get-credentials` would not open is unread for the same
# reason and to the same effect, and so is one skipped because a temporary file
# could not be created, or dropped because the file gcloud wrote could not be
# rewritten to the reader's exec credential (a local fault, not a pool state).
# Sources: the three per-cluster WARNING lines and the per-role read failure in hack/fleet-kubeconfigs.sh.
#
# One of these, or _FLEET_COULD_NOT_LOOK, must be present before an unresolved
# role may be excused: excusing on the *absence* of a "looked and found wrong"
# warning reads absence of evidence as evidence. Presence is not enough on its
# own either, because the notes describe the whole run rather than one slot: an
# unreachable seeded-c prints one of these while slot d is simply missing. So
# the script names a slot no labelled cluster resolved to, and that warning is
# in the list above, where it fails the check whatever else went unreached.
_FLEET_UNREACHABLE = re.compile(
    r"no credentials for seeded cluster|could not create a temporary file|kubeconfig could not be rewritten to|could not be read from",
    re.I,
)


def _denial_reason(err: str) -> Optional[str]:
    """The line of `err` showing the command was refused, or None if it was not.

    None means the failure has some cause other than permissions, so "the
    resource is absent" is a reading the caller may act on.
    """
    text = (err or "").strip()
    if not text:
        return None
    for line in text.splitlines():
        if any(p.search(line) for p in _DENIAL_PATTERNS):
            return line.strip()[:200]
    return None


def _unread_reason(err: str) -> Optional[str]:
    """The line of `err` showing the read did not happen, or None if it did.

    Wider than _denial_reason by the transient causes in _UNREAD_PATTERNS: a
    refusal, a timeout and an expired credential differ in what the operator
    should do next, and not at all in what this run may conclude from them.
    A failure that said nothing at all (a gcloud killed by a signal) is unread
    too: no line says the resource is absent.
    """
    if not (err or "").strip():
        return NO_OUTPUT_REASON
    reason = _denial_reason(err)
    if reason is not None:
        return reason
    for line in (err or "").strip().splitlines():
        if any(p.search(line) for p in _UNREAD_PATTERNS):
            return line.strip()[:200]
    return None


class Unread(str):
    """A warning that a read did not happen -- refused, timed out, credential
    gone -- as opposed to advice about a read that did. --report writes these
    under `unread`, which is what the pool-state scan's "read in full" asks."""


def _record_unreadable(
    err: str,
    absent: str,
    unchecked: str,
    details: List[str],
    warnings: List[str],
) -> bool:
    """File a non-zero command exit under either absence or visibility.

    Returns True when the command did not read the resource -- refused, timed
    out, or stopped by a credential that had expired. That is not evidence the
    resource is missing, so the caller keeps passing and the run exits 2 with
    the operator told what to confirm by hand. Returns False for every other
    cause, where "the resource is absent" is the right reading and the caller
    must fail.
    """
    reason = _unread_reason(err)
    if reason is None:
        details.append(absent)
        return False
    warnings.append(Unread(f"{unchecked}: {reason}"))
    return True


def _partial_summary(items: List[Tuple[str, bool]]) -> str:
    """A summary naming what this run verified and what it did not, or "".

    Empty means every item was checked and the caller should say so in its own
    words. Both halves go in otherwise: naming only what was skipped hands the
    operator a longer manual list than they owe, and naming only what passed is
    the false assurance the exit-2 state exists to prevent.
    """
    verified = [label for label, done in items if done]
    unchecked = [label for label, done in items if not done]
    if not unchecked:
        return ""
    prefix = f"{', '.join(verified)} verified; " if verified else ""
    return f"{prefix}{', '.join(unchecked)} not checked"


def _load_json(out: str):
    """Parse command output as JSON, tolerating `gh --jq`'s multi-object form.

    `gh api --jq` emits one JSON value per match, newline-separated, which is not
    a JSON document. Two matching installations would otherwise raise
    JSONDecodeError out of a check function and end the run in a traceback
    instead of a reported failure.
    """
    text = out.strip()
    if not text:
        raise ValueError("empty output")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        first = text.splitlines()[0]
        return json.loads(first)


def _mapping_function_body(text: str) -> Optional[str]:
    """The body of gitops_repo_for_project() in this ci-deploy.sh text, or None.

    None separates "this is not a file I can read a mapping out of" from "the
    mapping is here and this project is not in it". A row search alone cannot
    tell them apart, and they mean opposite things: the function itself only
    landed on main on 2026-08-21, so any copy older than that answers "no row"
    for every project, including ones mapped since.
    """
    m = re.search(r"gitops_repo_for_project\(\)\s*\{(.*?)\n\}", text, re.DOTALL)
    return m.group(1) if m else None


def _mapping_row_present(text: str, project_id: str) -> bool:
    """Does this ci-deploy.sh text carry the project's gitops_repo_for_project() row?

    Three things the pattern has to get right, each of which a looser one gets
    wrong in the direction of a false pass:

    - The row must start its own line. Unanchored, the pattern matches inside a
      row commented out with `#` -- and `case` ignores such a row, so a project
      whose arm was parked behind a comment deploys to whatever the `*)` default
      names. A longer project id is not the risk here: `kube-agents-evals)` does
      not occur inside `kube-agents-evals-2)`, because the `)` does not line up.
    - The repo name must end where it should. `-infra` is a prefix of
      `-infra-old`, and a row pointing at an archived repository would pass.
    - `echo` needs whitespace after it. `echogke-agentic/...` is a command no
      shell resolves, and quoting does not save it -- word splitting runs
      before quote removal -- so the row reads as mapped and never runs.
    """
    body = _mapping_function_body(text)
    if body is None:
        return False
    expected_repo = _gitops_repo_slug(project_id)
    pattern = (
        rf"^[ \t]*{re.escape(project_id)}\)\s*echo\s+"
        rf"([\"']){re.escape(expected_repo)}\1|"
        rf"^[ \t]*{re.escape(project_id)}\)\s*echo\s+{re.escape(expected_repo)}(?=[\s;&|)]|$)"
    )
    return re.search(pattern, body, re.MULTILINE) is not None


def _upstream_remote() -> Optional[str]:
    """Name the git remote that points at gke-labs/kube-agents, or None.

    Resolved by URL rather than by convention, because neither conventional
    name is reliable here. This repository's own rules send contributors'
    branches to a fork, so `origin` is usually the fork; and `upstream` is
    taken by an unrelated repository on at least one maintainer's checkout.
    A hardcoded remote name would read some other repository's main and
    report the answer with the same confidence as a correct one.
    """
    rc, out, _ = run_cmd(["git", "-C", str(_ROOT), "remote", "-v"])
    if rc != 0:
        return None
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 3 or parts[2] != "(fetch)":
            continue
        if _is_upstream_url(parts[1]):
            return parts[0]
    return None


def _is_upstream_url(url: str) -> bool:
    """Does this remote URL address gke-labs/kube-agents on GitHub?

    Host and path are both matched, because a suffix test on the slug alone
    accepts two URLs that are not this repository, and returning either one
    means reading a stranger's main and reporting the verdict with the same
    confidence as a correct one:

    - `git@github.com:not-gke-labs/kube-agents` -- any owner ending in the
      real one, which is a name anybody can register.
    - `git@example.com:gke-labs/kube-agents` -- the right path on a host that
      has nothing to do with GitHub, such as an internal mirror.

    Two forms must keep matching, since rejecting one drops the comparison to a
    warning: a port, which would otherwise parse as the head of the path, and
    an owner in any casing, because GitHub resolves `GKE-Labs`.
    """
    url = url[:-4] if url.endswith(".git") else url
    m = re.match(r"^(?:[\w.+-]+://)?(?:[^@/]+@)?([^/:]+)(?::\d+)?[:/](.+)$", url)
    if not m:
        return False
    host, path = m.group(1), m.group(2).strip("/")
    return host.lower() == "github.com" and path.lower() == _UPSTREAM_SLUG


def _ref_committed_at(remote: str) -> str:
    """When the commit behind <remote>/main was authored, as " (fetched at ...)".

    Empty when git will not say. This is the age of the local snapshot, not of
    main: `git show <remote>/main` reads whatever the last fetch left behind,
    and a verdict about main drawn from a week-old snapshot is worth exactly
    as much as the snapshot. Printing the date lets the operator judge that
    without knowing how the check works.
    """
    rc, out, _ = run_cmd(["git", "-C", str(_ROOT), "log", "-1", "--format=%cs", f"{remote}/main"])
    return f" (this checkout's {remote}/main is dated {out.strip()})" if rc == 0 and out.strip() else ""


def _mapping_on_upstream_main(project_id: str) -> Tuple[str, Optional[str], str]:
    """Look for the mapping row on the merge target's ci-deploy.sh.

    Returns (status, remote, detail); status is "present", "absent", or
    "unknown" when this checkout cannot see the merge target at all.
    """
    remote = _upstream_remote()
    if remote is None:
        return "unknown", None, f"no git remote points at {_UPSTREAM_SLUG}"
    ref = f"{remote}/main:hack/ci-deploy.sh"
    rc, out, err = run_cmd(["git", "-C", str(_ROOT), "show", ref])
    if rc != 0:
        first = err.strip().splitlines()[0] if err.strip() else "git show failed"
        return "unknown", remote, f"could not read {ref} ({first})"
    if _mapping_function_body(out) is None:
        return (
            "unknown",
            remote,
            f"{ref} has no gitops_repo_for_project() to read{_ref_committed_at(remote)}, so "
            "no project reads as mapped there -- the function landed on main on 2026-08-21",
        )
    return ("present" if _mapping_row_present(out, project_id) else "absent"), remote, ""


def check_codebase_mapping(project_id: str) -> CheckResult:
    """Verify the hack/ci-deploy.sh mapping row for this project.

    Read twice, from two different files. The local tree is the one the
    operator is editing; the merge target's is the one that actually runs,
    because Prow builds an eval run from main plus that run's own pull
    request rather than from this branch. A row that exists only here is the
    evals-3 outage with the safety catch removed: the verdict line says the
    project is provisioned as the prerequisites describe, it is registered,
    and the next presubmit to lease it exits 1 at ci-deploy.sh's unmapped-
    project refusal -- taking a share of every open pull request's smoke test
    with it.

    Missing from main is reported unverified rather than failed. The row is
    written and about to land, so this is a "not yet" for a human to time,
    not a misconfiguration; the run's own banner already tells the operator
    to confirm each unverified item before registering anything.

    "Not yet on main" is only ever claimed about a copy of ci-deploy.sh this
    check could actually read a mapping out of, and the message carries the
    date of the snapshot it read. `git show <remote>/main` returns the last
    fetch, not main, so the alternative is a check that reports every project
    unmapped whenever a checkout has sat for a while -- which is the warning
    an operator learns to wave off, and then waves off the real one too.
    """
    if not _CI_DEPLOY.exists():
        return CheckResult("Codebase GitOps Mapping", False, f"Missing {_CI_DEPLOY}")

    text = _CI_DEPLOY.read_text(encoding="utf-8")
    if _mapping_function_body(text) is None:
        return CheckResult("Codebase GitOps Mapping", False, "Could not find gitops_repo_for_project() in hack/ci-deploy.sh")

    expected_repo = _gitops_repo_slug(project_id)
    if not _mapping_row_present(text, project_id):
        return CheckResult(
            "Codebase GitOps Mapping",
            False,
            f"No mapping for {project_id} in gitops_repo_for_project() in hack/ci-deploy.sh",
            details=[f"Expected: {project_id}) echo \"{expected_repo}\" ;;"],
        )

    status, remote, detail = _mapping_on_upstream_main(project_id)
    if status == "present":
        return CheckResult(
            "Codebase GitOps Mapping",
            True,
            f"Mapped to {expected_repo} in this checkout and on {remote}/main",
        )
    if status == "unknown":
        return CheckResult(
            "Codebase GitOps Mapping",
            True,
            f"Mapped to {expected_repo} in this checkout; could not read the mapping on {_UPSTREAM_SLUG} main",
            warnings=[Unread(
                f"Could not check whether {project_id} is mapped on {_UPSTREAM_SLUG} main: {detail}. "
                "A presubmit runs main's hack/ci-deploy.sh, not this checkout's -- confirm the row is on "
                f"main before registering {project_id}."
            )],
        )
    fetch_hint = f"git fetch {remote} main" if remote else "git fetch"
    return CheckResult(
        "Codebase GitOps Mapping",
        True,
        f"Mapped to {expected_repo} in this checkout, not yet on {remote}/main",
        warnings=[
            f"{project_id} is mapped here but not on {_UPSTREAM_SLUG} main{_ref_committed_at(remote)}. A "
            "presubmit that leases it runs main's hack/ci-deploy.sh and stops at "
            "gitops_repo_for_project()'s refusal, failing that run. Land the mapping on main before "
            f"registering {project_id} in Boskos. If it landed since this checkout last fetched, run "
            f"`{fetch_hint}` and re-run.",
        ],
    )


def check_project_and_apis(project_id: str) -> Tuple[Optional[str], CheckResult]:
    """Verify the project exists, read its number, and check enabled APIs."""
    name = "GCP Project & APIs"
    rc, out, err = run_cmd(["gcloud", "projects", "describe", project_id, "--format=json"])
    if rc != 0:
        reason = _unread_reason(err)
        if reason is None:
            return None, CheckResult(name, False, f"Project describe failed: {err.strip()}")
        return None, CheckResult(
            name,
            True,
            "Not checked",
            warnings=[
                Unread(
                    f"Could not describe {project_id}, so neither it nor anything derived from its project "
                    f"number was checked: {reason}. Reading a project needs "
                    f"resourcemanager.projects.get on it."
                )
            ],
            read=False,
        )

    try:
        project_number = _load_json(out).get("projectNumber")
    except Exception as exc:
        return None, CheckResult(name, False, f"Failed parsing project description: {exc}")

    rc, out, err = run_cmd([
        "gcloud", "services", "list",
        f"--project={project_id}",
        "--enabled",
        "--format=value(config.name)",
    ])
    if rc != 0:
        reason = _unread_reason(err)
        if reason is None:
            return project_number, CheckResult(name, False, f"Failed listing enabled services: {err.strip()}")
        return project_number, CheckResult(
            name,
            True,
            f"Project number: {project_number}; enabled APIs not checked",
            warnings=[
                Unread(
                    f"Could not list the enabled services on {project_id}, so the {len(REQUIRED_APIS)} required "
                    f"API(s) were not checked: {reason}"
                )
            ],
        )

    missing_apis = REQUIRED_APIS - set(out.split())
    if missing_apis:
        return project_number, CheckResult(
            "GCP Project & APIs",
            False,
            f"Missing {len(missing_apis)} required API(s)",
            details=[f"Missing API: {api}" for api in sorted(missing_apis)],
            findings=[
                Finding(f"apis/{api}", f"Missing API: {api}", f"gcloud services enable {api} --project={project_id}")
                for api in sorted(missing_apis)
            ],
        )

    return project_number, CheckResult(
        "GCP Project & APIs", True, f"Project number: {project_number}, all {len(REQUIRED_APIS)} APIs enabled"
    )


def check_iam_and_service_accounts(project_id: str, project_number: str) -> CheckResult:
    """Verify Workload Identity, the runners', the reconciler's, the Compute plant sweeper's, the health bot's and the platform GSA's project roles, and the fleet reader's token-creator binding (the cross-project AR reader grants are check_warm_cache_readers)."""
    details = []
    warnings: List[str] = []
    findings: List[Finding] = []
    passed = True
    wi_checked = False
    litellm_checked = False
    roles_checked = False
    fleet_reader_checked = False
    # An account that is not there is one finding; its roles are not N more
    # with repairs to a member that does not exist.
    platform_absent = False
    litellm_absent = False

    gsa_email = f"kubeagents-platform-gsa@{project_id}.iam.gserviceaccount.com"
    rc, out, err = run_cmd([
        "gcloud", "iam", "service-accounts", "get-iam-policy",
        gsa_email,
        f"--project={project_id}",
        "--format=json",
    ])
    if rc != 0:
        if not _record_unreadable(
            err,
            f"Missing GSA or failed reading policy for {gsa_email}",
            f"Could not read the IAM policy on {gsa_email}, so its Workload Identity binding was not "
            "checked (and neither was the GSA's existence)",
            details,
            warnings,
        ):
            passed = False
            platform_absent = True
            findings.append(Finding("iam/platform-gsa/absent", details[-1], REPAIR_PLATFORM_GSA))
    else:
        wi_checked = True
        try:
            policy = _load_json(out)
            expected_member = f"serviceAccount:{project_id}.svc.id.goog[kubeagents-system/kubeagents-platform-agent]"
            wi_bound = any(
                b.get("role") == "roles/iam.workloadIdentityUser" and expected_member in b.get("members", [])
                for b in policy.get("bindings", [])
            )
            if not wi_bound:
                passed = False
                _drift(
                    details, findings, "iam/platform-gsa/workload-identity",
                    f"Workload Identity user binding missing on {gsa_email} for {expected_member}",
                    _account_binding(project_id, gsa_email, expected_member, "roles/iam.workloadIdentityUser"),
                )
        except Exception as exc:
            passed = False
            details.append(f"Failed parsing policy for {gsa_email}: {exc}")

    # The LiteLLM gateway's own identity, created by the full-install
    # composition's litellm_vertex_iam module once model_provider is
    # "vertex_ai" (provision_ci_pool_project.sh writes it into the tfvars).
    # hack/ci-deploy.sh's per-lease helm upgrade annotates the
    # kubeagents-litellm KSA with this GSA, so a project missing the pair
    # reds every run on Vertex AI that leases it (the lanes whose eval-model pair
    # names vertex_ai, docs/ci-pool-projects.md 5.10) at the deploy's model-call gate (#1097).
    litellm_gsa_email = f"kubeagents-litellm-gsa@{project_id}.iam.gserviceaccount.com"
    rc, out, err = run_cmd([
        "gcloud", "iam", "service-accounts", "get-iam-policy",
        litellm_gsa_email,
        f"--project={project_id}",
        "--format=json",
    ])
    if rc != 0:
        if not _record_unreadable(
            err,
            f"Missing GSA or failed reading policy for {litellm_gsa_email}",
            f"Could not read the IAM policy on {litellm_gsa_email}, so its Workload Identity binding was not "
            "checked (and neither was the GSA's existence)",
            details,
            warnings,
        ):
            passed = False
            litellm_absent = True
            findings.append(Finding("iam/litellm-gsa/absent", details[-1], REPAIR_LITELLM_GSA))
    else:
        litellm_checked = True
        try:
            policy = _load_json(out)
            expected_member = f"serviceAccount:{project_id}.svc.id.goog[kubeagents-system/kubeagents-litellm]"
            wi_bound = any(
                b.get("role") == "roles/iam.workloadIdentityUser" and expected_member in b.get("members", [])
                for b in policy.get("bindings", [])
            )
            if not wi_bound:
                passed = False
                _drift(
                    details, findings, "iam/litellm-gsa/workload-identity",
                    f"Workload Identity user binding missing on {litellm_gsa_email} for {expected_member}",
                    _account_binding(project_id, litellm_gsa_email, expected_member, "roles/iam.workloadIdentityUser"),
                )
        except Exception as exc:
            passed = False
            details.append(f"Failed parsing policy for {litellm_gsa_email}: {exc}")

    # Read off the project's own policy, which is not the effective one. Two
    # things it hides from a literal-member scan: a role inherited from an
    # ancestor (checked 2026-08-26, the pool projects sit directly under the
    # organization with no folder between), and a binding whose member is a group
    # holding the GSA. Both make the extra-role check below a floor rather than
    # the closed set it reads as.
    # Named before the read so the role's own read below can ask whether the
    # policy held it when the policy read itself failed.
    calendar_mode_role = PLATFORM_GSA_CALENDAR_MODE_ROLE_TEMPLATE.format(project_id=project_id)
    platform_held = set()
    rc, out, err = run_cmd(["gcloud", "projects", "get-iam-policy", project_id, "--format=json"])
    if rc != 0:
        if not _record_unreadable(
            err,
            f"Failed reading the IAM policy for {project_id}: {err.strip()[:160]}",
            f"Could not read the project IAM policy on {project_id}, so both runners' fourteen roles, "
            "the seeded-fleet reconciler's roles, the Compute plant sweeper's role, "
            "both runners' network planter role, the platform agent GSA's read-only set and any public binding were not checked",
            details,
            warnings,
        ):
            passed = False
    else:
        roles_checked = True
        try:
            policy = _load_json(out)
            platform_member = PLATFORM_GSA_MEMBER_TEMPLATE.format(project_id=project_id)
            litellm_member = LITELLM_GSA_MEMBER_TEMPLATE.format(project_id=project_id)
            runner_held = {member: set() for _, _, member in RUNNERS}
            reconciler_held = set()
            compute_sweep_held = set()
            platform_held = set()
            litellm_held = set()
            bot_held = set()
            public_held: Dict[str, set] = {}
            for b in policy.get("bindings", []):
                members = b.get("members", [])
                # Reported whatever the condition, unlike the two below: a
                # condition narrows when the grant applies, not who holds it.
                if _PUBLIC_MEMBERS.intersection(members):
                    public_held.setdefault(b.get("role"), set()).update(_PUBLIC_MEMBERS.intersection(members))
                # A conditional binding grants nothing outside its condition, so
                # counting it would pass a project the runner still cannot use.
                # For the platform GSA the same skip is a blind spot rather than
                # a safe error: container.admin conditioned on `request.time <
                # 2030` is write access every day until then, and platform_extra
                # below would not see it. Nothing in this repository grants a
                # conditional role and the pool projects hold none, so this is a
                # gap to close before one does rather than a live hole.
                if b.get("condition"):
                    continue
                for _, _, member in RUNNERS:
                    if member in members:
                        runner_held[member].add(b.get("role"))
                if platform_member in members:
                    platform_held.add(b.get("role"))
                if litellm_member in members:
                    litellm_held.add(b.get("role"))
                if CI_HEALTH_BOT_MEMBER in members:
                    bot_held.add(b.get("role"))
                if FLEET_RECONCILER_MEMBER in members:
                    reconciler_held.add(b.get("role"))
                if COMPUTE_SWEEP_MEMBER in members:
                    compute_sweep_held.add(b.get("role"))

            for label, job, member in RUNNERS:
                missing = PROW_RUNNER_ROLES - runner_held[member]
                if missing:
                    passed = False
                    observed = (
                        f"{label} ({member.split(':', 1)[1]}) is missing "
                        f"{len(missing)} role(s) on {project_id}: {', '.join(sorted(missing))}. "
                        f"{job[0].upper()}{job[1:]} authenticates as this account after leasing the "
                        "project, so it will fail on the first gcloud call rather than at registration"
                    )
                    details.append(observed)
                    for role in sorted(missing):
                        findings.append(Finding(
                            f"iam/{RUNNER_SLUGS[member]}/missing/{role}",
                            f"{label} is missing {role} on {project_id}",
                            _project_binding(project_id, member, role),
                        ))

            network_role = RUNNER_NETWORK_ROLE_TEMPLATE.format(project_id=project_id)
            for label, _, member in RUNNERS:
                # The binding only, as for the sweeper: a role that lacks a
                # permission shows as a refused call in the case's own run.
                if network_role not in runner_held[member]:
                    passed = False
                    _drift(
                        details, findings,
                        FINDING_RUNNER_NETWORK_ROLE_TEMPLATE.format(slug=RUNNER_SLUGS[member]),
                        f"{label} ({member.split(':', 1)[1]}) lacks {network_role} on {project_id}. "
                        "A presubmit passes without it; a case whose stack plants a network, a subnetwork "
                        "or a Cloud Router fails at its apply. Grant it without re-running the provisioning "
                        "script (docs/ci-pool-projects.md section 3)",
                        _runner_network_repair(project_id, member),
                    )

            reconciler_missing = FLEET_RECONCILER_ROLES - reconciler_held
            if reconciler_missing:
                passed = False
                details.append(
                    f"The seeded-fleet reconciler ({FLEET_RECONCILER_MEMBER.split(':', 1)[1]}) is missing "
                    f"{len(reconciler_missing)} role(s) on {project_id}: {', '.join(sorted(reconciler_missing))}. "
                    + "Its scheduled re-apply of bench/tf/fleet fails here, so the fixtures drift unrepaired; "
                    + f"the grant loop is in docs/ci-pool-projects.md section 3, with {FLEET_RECONCILER_BUCKET_LIST_ROLE} "
                    f"on the state bucket and {FLEET_RECONCILER_BUCKET_ROLE} under its {FLEET_RECONCILER_STATE_PREFIX} "
                    "prefix, which this check does not read"
                )
                for role in sorted(reconciler_missing):
                    findings.append(Finding(
                        FINDING_FLEET_RECONCILER_MISSING_TEMPLATE.format(role=role),
                        f"The seeded-fleet reconciler is missing {role} on {project_id}",
                        _project_binding(project_id, FLEET_RECONCILER_MEMBER, role),
                    ))

            # The binding only: the role's permissions are not read here. A
            # role that lacks one shows in the sweep's own report as a
            # refused list or delete.
            compute_sweep_role = COMPUTE_SWEEP_ROLE_TEMPLATE.format(project_id=project_id)
            if compute_sweep_role not in compute_sweep_held:
                passed = False
                _drift(
                    details, findings, FINDING_COMPUTE_SWEEPER_MISSING,
                    f"The Compute plant sweeper ({COMPUTE_SWEEP_MEMBER.split(':', 1)[1]}) lacks "
                    f"{compute_sweep_role} on {project_id}, so the periodic Compute plant sweep fails "
                    "here and leftover plant networks and alert policies stay. Grant it without re-running the provisioning "
                    "script (docs/ci-pool-projects.md section 5.7); if the role exists, run "
                    "`gcloud iam roles update` with the same flags in place of `create`",
                    _compute_sweep_repair(project_id),
                )

            platform_expected = PLATFORM_GSA_ROLES | {calendar_mode_role}
            platform_missing = platform_expected - platform_held
            # The billing export fixture's job role is the fleet stack's to
            # bind (bench/tf/fleet/billing-export.tf): allowed, never required.
            platform_allowed = {PLATFORM_GSA_BILLING_EXPORT_JOBS_ROLE_TEMPLATE.format(project_id=project_id)}
            platform_extra = platform_held - platform_expected - platform_allowed
            if platform_missing and not platform_absent:
                passed = False
                predefined_missing = platform_missing - {calendar_mode_role}
                if predefined_missing:
                    details.append(
                        f"The platform agent GSA is missing {len(predefined_missing)} role(s) on "
                        f"{project_id}: {', '.join(sorted(predefined_missing))}. The agent under test "
                        "authenticates as this account, so eval cases on this project fail on a "
                        "credential the agent lacks rather than on the agent's reasoning"
                    )
                if calendar_mode_role in platform_missing:
                    # Its own sentence: the role reds one nightly case and no
                    # presubmit lease (LEASE_SILENT_FINDINGS), so the sentence
                    # above, written for roles whose absence reds every lease,
                    # would misattribute it.
                    details.append(
                        f"The platform agent GSA is missing {calendar_mode_role} on {project_id}. "
                        "No presubmit case needs it; the nightly's obtainability-window-planning-probe "
                        "fails on this project for want of it rather than on the agent's reasoning"
                    )
                for role in sorted(platform_missing):
                    if role == calendar_mode_role:
                        finding_id = FINDING_PLATFORM_CALENDAR_MODE_ROLE
                        repair = REPAIR_CALENDAR_MODE_ROLE.format(
                            title=PLATFORM_GSA_CALENDAR_MODE_ROLE_TITLE,
                            role_id=PLATFORM_GSA_CALENDAR_MODE_ROLE_ID,
                            project_id=project_id,
                            permission=PLATFORM_GSA_CALENDAR_MODE_PERMISSION,
                            member=platform_member,
                            role=role,
                        )
                    else:
                        finding_id = f"iam/platform-gsa/missing/{role}"
                        repair = _project_binding(project_id, platform_member, role)
                    findings.append(Finding(
                        finding_id,
                        f"The platform agent GSA is missing {role} on {project_id}",
                        repair,
                    ))
            if platform_extra:
                passed = False
                details.append(
                    f"The platform agent GSA holds {len(platform_extra)} role(s) on {project_id} "
                    f"beyond the read-only set: {', '.join(sorted(platform_extra))}. What they "
                    "grant is not inspected -- the set is closed because the agent is the subject "
                    "under test and Boskos leases at random, so any project that differs grades "
                    "differently. Swap them per "
                    "docs/site/src/content/docs/reference/security-and-iam.md -- re-running the "
                    "install does not strip roles it no longer grants"
                )
                for role in sorted(platform_extra):
                    findings.append(Finding(
                        f"iam/platform-gsa/extra/{role}",
                        f"The platform agent GSA holds {role} on {project_id}, outside the read-only set",
                        _project_binding(project_id, platform_member, role, remove=True),
                    ))
            litellm_missing = LITELLM_GSA_ROLES - litellm_held
            litellm_extra = litellm_held - LITELLM_GSA_ROLES
            if litellm_missing and not litellm_absent:
                passed = False
                details.append(
                    f"The LiteLLM gateway GSA is missing {len(litellm_missing)} role(s) on "
                    f"{project_id}: {', '.join(sorted(litellm_missing))}. The gateway "
                    "authenticates as this account for every vertex_ai model call, so a "
                    "lease of this project fails at the deploy's model-call gate rather "
                    "than at registration"
                )
                for role in sorted(litellm_missing):
                    findings.append(Finding(
                        f"iam/litellm-gsa/missing/{role}",
                        f"The LiteLLM gateway GSA is missing {role} on {project_id}",
                        _project_binding(project_id, litellm_member, role),
                    ))
            if litellm_extra:
                passed = False
                details.append(
                    f"The LiteLLM gateway GSA holds {len(litellm_extra)} role(s) on "
                    f"{project_id} beyond aiplatform.user: {', '.join(sorted(litellm_extra))}. "
                    "The gateway is a network-exposed proxy forwarding "
                    "attacker-influenceable prompt content, so its set is closed -- swap "
                    "them per docs/site/src/content/docs/reference/security-and-iam.md"
                )
                for role in sorted(litellm_extra):
                    findings.append(Finding(
                        f"iam/litellm-gsa/extra/{role}",
                        f"The LiteLLM gateway GSA holds {role} on {project_id}, beyond aiplatform.user",
                        _project_binding(project_id, litellm_member, role, remove=True),
                    ))
            if public_held:
                passed = False
                details.append(
                    f"{project_id} grants {len(public_held)} role(s) to allUsers or "
                    f"allAuthenticatedUsers: {', '.join(sorted(public_held))}. The pool holds "
                    "an App signing key and every lease's build artifacts, so a public binding "
                    "reaches further than the one project it is on"
                )
                for role, members in sorted(public_held.items()):
                    findings.append(Finding(
                        f"iam/public/{role}",
                        f"{project_id} grants {role} to {', '.join(sorted(members))}",
                        "\n".join(_project_binding(project_id, member, role, remove=True) for member in sorted(members)),
                    ))
            # The pool-state scan's own read on the project. A missing role
            # costs nothing a run notices: the scan reports the project as not
            # checked, and drift there goes unseen until it is granted.
            bot_missing = POOL_STATE_READER_ROLES - bot_held
            if bot_missing:
                passed = False
                details.append(
                    f"The CI health bot ({CI_HEALTH_BOT_MEMBER.split(':', 1)[1]}) is missing "
                    f"{len(bot_missing)} role(s) on {project_id}: {', '.join(sorted(bot_missing))}. Its hourly "
                    "pool-state scan reads the project as this account, so the project scans as not "
                    "checked and drift there goes unseen. Re-apply bench/tf/fleet against "
                    f"{project_id}, or run the grant in docs/ci-health.md (The pool-state scan). "
                    "This reads the project's own policy: a grant on a folder or the organisation, "
                    "or through a group, is not seen here and shows as missing"
                )
                for role in sorted(bot_missing):
                    findings.append(Finding(
                        f"iam/pool-state-reader/missing/{role}",
                        f"The CI health bot is missing {role} on {project_id} (in the project's own policy; a grant above it or through a group is not read here)",
                        _project_binding(project_id, CI_HEALTH_BOT_MEMBER, role),
                    ))
        except Exception as exc:
            passed = False
            details.append(f"Failed parsing the IAM policy for {project_id}: {exc}")

    # The runner's permission to borrow the seeded fleet's read-only account.
    # Without it hack/fleet-kubeconfigs.sh cannot mint a token for
    # seeded-fleet-reader, writes nothing, and every run that leases the
    # project stops at its fleet step. (Before it refused, it warned and read the
    # fleet on the runner's own roles/container.admin, unnoticed across the whole
    # pool: gke-labs/kube-agents#1051.) bench/tf/fleet now defaults the grant, so
    # a project failing here was last applied before that default landed and
    # needs `tofu apply` against its seeded-fleet state.
    fleet_reader_email = f"seeded-fleet-reader@{project_id}.iam.gserviceaccount.com"
    rc, out, err = run_cmd([
        "gcloud", "iam", "service-accounts", "get-iam-policy",
        fleet_reader_email,
        f"--project={project_id}",
        "--format=json",
    ])
    if rc != 0:
        if not _record_unreadable(
            err,
            f"Missing account or failed reading policy for {fleet_reader_email}. Apply "
            f"bench/tf/fleet in {project_id}: the stack owns this account.",
            f"Could not read the IAM policy on {fleet_reader_email}, so the Prow runner's "
            "impersonation grant was not checked (and neither was the account's existence)",
            details,
            warnings,
        ):
            passed = False
            findings.append(Finding("iam/fleet-reader/absent", details[-1], REPAIR_FLEET_APPLY.format(project_id=project_id)))
    else:
        fleet_reader_checked = True
        try:
            policy = _load_json(out)
            token_creators = set()
            for b in policy.get("bindings", []):
                if b.get("role") == "roles/iam.serviceAccountTokenCreator":
                    token_creators.update(b.get("members", []))
            for label, member, consequence in FLEET_READER_TOKEN_CREATORS:
                if member not in token_creators:
                    passed = False
                    slug = label.lower().removeprefix("the ").replace(" ", "-")
                    _drift(
                        details, findings, f"iam/fleet-reader/token-creator/{slug}",
                        f"{label} ({member.split(':', 1)[1]}) is missing "
                        f"roles/iam.serviceAccountTokenCreator on {fleet_reader_email}, so "
                        + consequence.format(project_id=project_id),
                        _account_binding(project_id, fleet_reader_email, member, "roles/iam.serviceAccountTokenCreator"),
                    )
        except Exception as exc:
            passed = False
            details.append(f"Failed parsing policy for {fleet_reader_email}: {exc}")

    # The calendar-mode advice role is admitted to the closed set by name, and
    # a custom role's name says nothing about its contents: read them. Only
    # when the policy holds it -- absent, the missing finding above already
    # carries the repair, and a role that does not exist has no permissions to
    # read.
    # True while there is nothing to read: the policy was read and did not
    # hold the role, so the missing finding above is the whole answer. An
    # unread policy leaves this unchecked too, since nothing is known.
    calendar_mode_role_checked = roles_checked and calendar_mode_role not in platform_held
    if roles_checked and calendar_mode_role in platform_held:
        rc, out, err = run_cmd([
            "gcloud", "iam", "roles", "describe", PLATFORM_GSA_CALENDAR_MODE_ROLE_ID,
            f"--project={project_id}", "--format=json",
        ])
        if rc != 0:
            # A refused or transient read is a warning naming what went
            # unchecked, like every other read here; any other exit (a
            # NOT_FOUND on a role the policy still binds) is the role absent,
            # which is the missing finding with its create-then-bind repair.
            if not _record_unreadable(
                err,
                f"The platform agent GSA is bound to {calendar_mode_role} on {project_id}, but the role could not be read "
                f"({err.strip()}), so the binding grants nothing",
                f"Could not read {calendar_mode_role} on {project_id}, so its permissions were not checked",
                details,
                warnings,
            ):
                passed = False
                findings.append(Finding(
                    FINDING_PLATFORM_CALENDAR_MODE_ROLE,
                    f"{calendar_mode_role} on {project_id} is bound but cannot be read",
                    REPAIR_CALENDAR_MODE_ROLE.format(
                        title=PLATFORM_GSA_CALENDAR_MODE_ROLE_TITLE,
                        role_id=PLATFORM_GSA_CALENDAR_MODE_ROLE_ID,
                        project_id=project_id,
                        permission=PLATFORM_GSA_CALENDAR_MODE_PERMISSION,
                        member=platform_member,
                        role=calendar_mode_role,
                    ),
                ))
        else:
            try:
                role_doc = _load_json(out)
                calendar_mode_role_checked = True
                granted = set(role_doc.get("includedPermissions") or [])
                expected_permissions = {PLATFORM_GSA_CALENDAR_MODE_PERMISSION}
                # The state (deleted, disabled) and the contents are read
                # independently: a dead role that is also widened is both
                # findings, so the paste that revives it does not revive the
                # extra permissions with it.
                if role_doc.get("deleted"):
                    passed = False
                    details.append(
                        f"{calendar_mode_role} on {project_id} is soft-deleted, so the binding grants nothing. "
                        "The nightly's obtainability-window-planning-probe fails on this project for want of it"
                    )
                    findings.append(Finding(
                        FINDING_PLATFORM_CALENDAR_MODE_ROLE,
                        f"{calendar_mode_role} on {project_id} is soft-deleted",
                        REPAIR_CALENDAR_MODE_ROLE_UNDELETE.format(
                            role_id=PLATFORM_GSA_CALENDAR_MODE_ROLE_ID,
                            project_id=project_id,
                            permission=PLATFORM_GSA_CALENDAR_MODE_PERMISSION,
                        ),
                    ))
                elif role_doc.get("stage") == ROLE_STAGE_DISABLED:
                    passed = False
                    details.append(
                        f"{calendar_mode_role} on {project_id} is disabled (stage {ROLE_STAGE_DISABLED}), so the binding grants nothing. "
                        "The nightly's obtainability-window-planning-probe fails on this project for want of it"
                    )
                    findings.append(Finding(
                        FINDING_PLATFORM_CALENDAR_MODE_ROLE,
                        f"{calendar_mode_role} on {project_id} is disabled",
                        REPAIR_CALENDAR_MODE_ROLE_ENABLE.format(
                            role_id=PLATFORM_GSA_CALENDAR_MODE_ROLE_ID,
                            project_id=project_id,
                            permission=PLATFORM_GSA_CALENDAR_MODE_PERMISSION,
                        ),
                    ))
                if granted != expected_permissions:
                    passed = False
                    details.append(
                        f"{calendar_mode_role} on {project_id} carries {', '.join(sorted(granted)) or 'no permissions'} "
                        f"instead of {PLATFORM_GSA_CALENDAR_MODE_PERMISSION} alone. The agent under test holds "
                        "whatever the role carries, and the set is closed for the same reason the predefined roles are"
                    )
                    findings.append(Finding(
                        FINDING_PLATFORM_CALENDAR_MODE_ROLE_PERMISSIONS,
                        f"{calendar_mode_role} on {project_id} carries {', '.join(sorted(granted)) or 'no permissions'}",
                        REPAIR_CALENDAR_MODE_ROLE_PERMISSIONS.format(
                            role_id=PLATFORM_GSA_CALENDAR_MODE_ROLE_ID,
                            project_id=project_id,
                            permission=PLATFORM_GSA_CALENDAR_MODE_PERMISSION,
                        ),
                    ))
            except Exception as exc:  # like the sibling reads: a parse failure is a failed check, not a traceback before the report
                passed = False
                calendar_mode_role_checked = False
                details.append(f"Failed parsing {calendar_mode_role} on {project_id}: {exc}")

    # The summary must not assert an item a warning above retracts.
    partial = _partial_summary(
        [
            ("the Workload Identity binding", wi_checked),
            ("the LiteLLM gateway's Workload Identity binding", litellm_checked),
            ("the runners' and platform GSA project roles", roles_checked),
            ("the calendar-mode advice role's permissions", calendar_mode_role_checked),
            ("the fleet reader's token-creator binding", fleet_reader_checked),
        ]
    )
    if not passed:
        message = "IAM requirements missing"
    elif partial:
        message = partial
    else:
        message = (
            "Workload Identity (platform and LiteLLM), the runners', reconciler's, Compute plant sweeper's, "
            "health bot's and platform GSA project roles, "
            "and the fleet reader's token-creator binding verified"
        )

    return CheckResult(
        "Service Accounts & IAM Grants",
        passed,
        message,
        details=details,
        warnings=warnings,
        findings=findings,
        read=wi_checked or litellm_checked or roles_checked or fleet_reader_checked,
    )


def check_warm_cache_readers(project_id: str, project_number: str) -> CheckResult:
    """Verify this project's Cloud Build and Compute SAs hold reader on each of PROW_READ_REPOSITORIES in WARM_CACHE_REPOSITORY_PROJECT."""
    details: List[str] = []
    warnings: List[str] = []
    findings: List[Finding] = []
    passed = True
    repositories_read = 0
    cb_sa = f"serviceAccount:{project_number}@cloudbuild.gserviceaccount.com"
    compute_sa = f"serviceAccount:{project_number}-compute@developer.gserviceaccount.com"
    # Both live in the `us` multi-region location of kube-agents-prow, not in
    # us-central1: the warm cache image hack/ci-deploy.sh defaults CACHE_IMAGE
    # to, and the candidate images.
    for repository, holds, finding_segment in PROW_READ_REPOSITORIES:
        rc, out, err = run_cmd([
            "gcloud", "artifacts", "repositories", "get-iam-policy",
            repository,
            f"--project={WARM_CACHE_REPOSITORY_PROJECT}",
            f"--location={WARM_CACHE_REPOSITORY_LOCATION}",
            "--format=json",
        ])
        if rc != 0:
            # A cross-project read. The pool project can be perfectly configured
            # while the caller simply holds nothing on kube-agents-prow, which is
            # the common case for anyone who is not the Prow service account.
            if not _record_unreadable(
                err,
                f"Failed reading IAM policy for kube-agents-prow repository {repository}: {err.strip()}",
                f"Could not read the IAM policy on kube-agents-prow's {repository} repository, so this "
                f"project's Cloud Build and Compute SAs were not checked for reader on {holds}",
                details,
                warnings,
            ):
                passed = False
            continue
        repositories_read += 1
        try:
            policy = _load_json(out)
            readers = set()
            for b in policy.get("bindings", []):
                if b.get("role") == "roles/artifactregistry.reader":
                    readers.update(b.get("members", []))
            grant = (
                f"gcloud artifacts repositories add-iam-policy-binding {repository} --project={WARM_CACHE_REPOSITORY_PROJECT} "
                f'--location={WARM_CACHE_REPOSITORY_LOCATION} --member="{{member}}" --role=roles/artifactregistry.reader'
            )
            if cb_sa not in readers:
                passed = False
                _drift(
                    details, findings, f"warm_cache/{finding_segment}/cloudbuild",
                    f"Cloud Build SA ({cb_sa}) missing roles/artifactregistry.reader on kube-agents-prow's {repository} repository",
                    grant.format(member=cb_sa),
                )
            if compute_sa not in readers:
                passed = False
                _drift(
                    details, findings, f"warm_cache/{finding_segment}/compute",
                    f"Compute SA ({compute_sa}) missing roles/artifactregistry.reader on kube-agents-prow's {repository} repository",
                    grant.format(member=compute_sa),
                )
        except Exception as exc:
            passed = False
            details.append(f"Failed parsing kube-agents-prow AR policy for {repository}: {exc}")

    if not passed:
        message = "Warm cache or candidate image reader grants missing"
    elif repositories_read == 0:
        message = "Not checked: the Prow project's repository policies could not be read"
    elif repositories_read < len(PROW_READ_REPOSITORIES):
        message = "Reader held on the repository whose policy was read; the other could not be read"
    else:
        message = "Cloud Build and Compute SAs hold reader on the warm cache and candidate image repositories"
    return CheckResult(
        "Warm Cache Readers",
        passed,
        message,
        details=details,
        warnings=warnings,
        findings=findings,
        read=repositories_read > 0,
    )


def _host_cluster_node_members(project_id: str, project_number: str) -> Tuple[List[str], Optional[str]]:
    """IAM members for the accounts platform-agent-host's nodes run as.

    Read off the cluster rather than assumed. A pool created with
    --service-account runs as that account, and asserting the Compute default SA
    against such a cluster would report a failure the project does not have. The
    seeded fleet is deliberately not consulted: it runs its own
    seeded-fleet-nodes account and pulls no kube-agents image.

    One listing carries every cluster's pools, so no location is needed -- the
    same reason check_gke_and_state lists rather than describes. "default" is
    what the API returns for a pool that was never given an account, and it
    means the Compute Engine default SA.

    Returns (members, error). An error means the accounts could not be
    determined, which is not the same as the nodes being unable to pull.
    """
    rc, out, err = run_cmd([
        "gcloud", "container", "clusters", "list",
        f"--project={project_id}",
        "--format=value(name,nodePools[].config.serviceAccount)",
    ])
    if rc != 0:
        return [], f"could not list clusters: {err.strip()[:160]}"

    compute_default = f"{project_number}-compute@developer.gserviceaccount.com"
    accounts = set()
    for line in out.splitlines():
        fields = line.split("\t")
        if len(fields) < 2 or fields[0] != HOST_CLUSTER:
            continue
        for sa in fields[1].split(";"):
            sa = sa.strip()
            if sa:
                accounts.add(compute_default if sa == "default" else sa)

    if not accounts:
        return [], f"{HOST_CLUSTER} not found or reports no node pools"
    return sorted(f"serviceAccount:{a}" for a in accounts), None


def check_artifact_registry(project_id: str, project_number: str, location: str = "us-central1") -> CheckResult:
    """Verify the project's own Artifact Registry repository, its cleanup policy, and push rights.

    hack/ci-deploy.sh defaults AR_REPO to
    <location>-docker.pkg.dev/<project>/kube-agents and pushes every PR image
    there. Without the repository the build has nowhere to land; without a
    cleanup policy the presubmit images accumulate without bound.
    """
    details = []
    warnings: List[str] = []
    findings: List[Finding] = []
    passed = True
    repo_checked = False
    repository_repair = REPAIR_REPOSITORY
    cleanup_repair = REPAIR_CLEANUP_POLICY

    rc, out, err = run_cmd([
        "gcloud", "artifacts", "repositories", "describe", "kube-agents",
        f"--location={location}",
        f"--project={project_id}",
        "--format=json",
    ])
    if rc != 0:
        if not _record_unreadable(
            err,
            f"Missing Artifact Registry repository kube-agents in {location}: {err.strip()[:160]}",
            f"Could not read the Artifact Registry repository kube-agents in {location}, so neither its "
            "presence nor its cleanup policy was checked",
            details,
            warnings,
        ):
            passed = False
            findings.append(Finding("artifact-registry/repository", details[-1], repository_repair))
    else:
        repo_checked = True
        try:
            repo = _load_json(out)
            if repo.get("format") != "DOCKER":
                passed = False
                _drift(details, findings, "artifact-registry/format", f"Repository kube-agents has format {repo.get('format')}, expected DOCKER", repository_repair)
            if not repo.get("cleanupPolicies"):
                passed = False
                _drift(details, findings, "artifact-registry/cleanup-policy", f"Repository kube-agents in {location} has no cleanup policy", cleanup_repair)
            # A dry-run policy reports what it would delete and deletes nothing,
            # so storage still grows without bound while the policy looks set.
            if repo.get("cleanupPolicyDryRun"):
                passed = False
                _drift(details, findings, "artifact-registry/cleanup-dry-run", "Cleanup policies are in dry-run mode; they will not delete anything", cleanup_repair)
        except Exception as exc:
            passed = False
            details.append(f"Failed parsing Artifact Registry repository: {exc}")

    # All six pool projects build as the Compute Engine default SA (measured
    # 2026-08-26), but the legacy <number>@cloudbuild SA is accepted too so a
    # project that defaults the other way is not failed with no remediation. A
    # grant can sit on the project or on the repository, so both are consulted.
    build_sas = {
        f"serviceAccount:{project_number}@cloudbuild.gserviceaccount.com",
        f"serviceAccount:{project_number}-compute@developer.gserviceaccount.com",
    }
    writers = set()
    pullers = set()
    policy_read = False
    policy_denials: List[str] = []
    policy_errors: List[str] = []
    for cmd in (
        ["gcloud", "projects", "get-iam-policy", project_id, "--format=json"],
        [
            "gcloud", "artifacts", "repositories", "get-iam-policy", "kube-agents",
            f"--location={location}", f"--project={project_id}", "--format=json",
        ],
    ):
        rc, out, err = run_cmd(cmd)
        if rc != 0:
            # _unread_reason, not _denial_reason: policy_denials is the bucket
            # meaning "do not conclude absence from this", and a timeout earns
            # that as much as a 403 does. The split with policy_errors survives
            # because it feeds the "read from a partial policy" wording below,
            # which is about whether the other policy produced a usable answer.
            reason = _unread_reason(err)
            if reason:
                policy_denials.append(reason)
            else:
                policy_errors.append(err.strip()[:160] or f"exit {rc}")
            continue
        try:
            policy = _load_json(out)
        except Exception as exc:
            policy_errors.append(f"unparseable policy: {exc}")
            continue
        policy_read = True
        for b in policy.get("bindings", []):
            role = b.get("role")
            if role in AR_WRITER_ROLES:
                writers.update(b.get("members", []))
            if role in AR_PULLER_ROLES:
                pullers.update(b.get("members", []))

    node_pull_checked = False
    push_checked = False
    if not policy_read:
        # Nothing is known about push rights either way. Where every attempt was
        # refused that is a limit of the caller's credential and not a finding
        # about the project, so it takes the same route as every other denial
        # here. Where some other cause stopped the read -- an unparseable policy,
        # a call that failed for a reason that is not permissions -- the check
        # still fails, because that is not a limit anyone can confirm by hand.
        if policy_errors:
            passed = False
            details.append(
                f"Could not read any IAM policy granting image push rights on {project_id}: "
                f"{policy_errors[0]}"
            )
        else:
            warnings.append(Unread(
                f"Could not read any IAM policy on {project_id}, so image push rights and "
                f"{HOST_CLUSTER}'s node pull rights were not checked: "
                f"{policy_denials[0] if policy_denials else 'no policy readable'}"
            ))
    else:
        # A grant found in either policy settles the question; its absence is
        # settled only when BOTH were read. One policy refused and the other
        # returning nothing relevant looks identical to no grant anywhere --
        # and the grants provision_ci_pool_project.sh makes are project-level,
        # so the refused half is usually the half that holds them.
        #
        # `not policy_errors` here and below is always true as the loop stands:
        # reaching this branch means one of the two policies was read, so the
        # other contributed at most one of a denial or an error. It is the
        # condition the branch means rather than the one the arithmetic
        # currently allows, and stays correct if a third policy source is added.
        push_ok = bool(build_sas & writers)
        push_checked = push_ok or not policy_denials
        if not push_ok and policy_denials and not policy_errors:
            warnings.append(Unread(
                f"No role granting image push to {project_id} was found for the Cloud Build or Compute "
                f"SA, but one of the two IAM policies could not be read, so push rights were not "
                f"checked: {policy_denials[0]}"
            ))
        elif not push_ok:
            passed = False
            detail = (
                f"Neither the Cloud Build SA nor the Compute SA holds a role granting image push on {project_id} "
                f"(any of: {', '.join(sorted(AR_WRITER_ROLES))}); PR image pushes will fail"
            )
            if policy_errors:
                detail += f" -- read from a partial policy; the other could not be read: {policy_errors[0]}"
            # The check passes on either builder, so the repair grants both,
            # as provisioning does; granting one alone can close the finding
            # while the account that builds still holds nothing.
            _drift(
                details, findings, "artifact-registry/push", detail,
                "\n".join(_project_binding(project_id, member, "roles/artifactregistry.writer") for member in sorted(build_sas)),
            )

        node_members, node_err = _host_cluster_node_members(project_id, project_number)
        if node_err:
            # An unreadable cluster is not a cluster whose nodes cannot pull.
            # Reporting this as a failure would be the same conflation
            # check_toolchain exists to remove, so it goes to the operator as an
            # item to look at and the run exits 2.
            warnings.append(Unread(
                f"Could not determine which account {HOST_CLUSTER}'s nodes run as ({node_err}), "
                "so their pull rights on the kube-agents repository were not checked"
            ))
        else:
            starved = [m for m in node_members if m not in pullers]
            if starved and policy_denials and not policy_errors:
                # Same asymmetry as push above: a pull grant this run was
                # refused sight of reads exactly like one that is not there.
                warnings.append(Unread(
                    f"No role granting image pull on {project_id} was found for {HOST_CLUSTER}'s node "
                    f"account(s) {', '.join(sorted(starved))}, but one of the two IAM policies could not "
                    f"be read, so node pull rights were not checked: {policy_denials[0]}"
                ))
            elif starved:
                passed = False
                detail = (
                    f"{HOST_CLUSTER}'s node account(s) {', '.join(sorted(starved))} hold no role granting "
                    f"image pull on {project_id} (any of: {', '.join(sorted(AR_PULLER_ROLES))}); the build "
                    "will push and every pod will land in ImagePullBackOff on the first lease"
                )
                if policy_errors:
                    detail += f" -- read from a partial policy; the other could not be read: {policy_errors[0]}"
                _drift(
                    details, findings, "artifact-registry/node-pull", detail,
                    "\n".join(_project_binding(project_id, member, "roles/artifactregistry.reader") for member in sorted(starved)),
                )
            else:
                node_pull_checked = True

    # The summary must not assert the item the warning above retracts. A line
    # reading "...and node pull rights" over a warning saying they could not be
    # checked is the same false assurance the exit-2 code exists to prevent, and
    # it would be worst on exactly the run where the operator most needs to read
    # the warning.
    partial = _partial_summary(
        [
            ("the repository and its cleanup policy", repo_checked),
            ("push rights", push_checked),
            ("node pull rights", node_pull_checked),
        ]
    )
    if not passed:
        message = "Artifact Registry not ready"
    elif partial:
        message = partial
    else:
        message = f"kube-agents ({location}) present with a cleanup policy, push rights, and node pull rights"

    return CheckResult(
        "Artifact Registry Repository",
        passed,
        message,
        details=details,
        warnings=warnings,
        findings=findings,
        read=repo_checked or policy_read,
    )


def check_gke_and_state(project_id: str) -> CheckResult:
    """Verify the host cluster, its CMEK state, managed-OTel scope and Autopilot mode, the seeded clusters' names, and the state bucket.

    Names, encryption and the host's telemetry scope and cluster mode only. Whether those clusters hold the planted fixtures is
    check_seeded_fleet_fixtures() below, and the two are far apart: an apply
    that created the clusters and died before the Kubernetes provider ran
    satisfies every assertion here.
    """
    name = "GKE Clusters & Terraform State"
    details = []
    warnings: List[str] = []
    findings: List[Finding] = []
    passed = True
    clusters_checked = False
    bucket_checked = False

    # name, encryption state, managed-OTel scope and Autopilot mode in one listing: a separate
    # describe would need the cluster's location, which this call is what
    # would have told us.
    rc, out, err = run_cmd([
        "gcloud", "container", "clusters", "list",
        f"--project={project_id}",
        "--format=value(name,databaseEncryption.state,managedOpentelemetryConfig.scope,autopilot.enabled)",
    ])
    if rc != 0:
        if not _record_unreadable(
            err,
            f"Failed listing clusters: {err.strip()}",
            f"Could not list the clusters in {project_id}, so neither the four expected clusters nor "
            f"{HOST_CLUSTER}'s CMEK state, managed-OTel scope and cluster mode were checked",
            details,
            warnings,
        ):
            passed = False
    elif PARTIAL_LISTING_RE.search(err or ""):
        partial = next((line.strip() for line in err.splitlines() if PARTIAL_LISTING_RE.search(line)), err.strip())
        warnings.append(Unread(
            f"Could not list all the clusters in {project_id} ({partial}), so neither the four expected "
            f"clusters nor {HOST_CLUSTER}'s CMEK state, managed-OTel scope and cluster mode were checked"
        ))
    else:
        clusters_checked = True

    encryption_by_cluster = {}
    otel_scope_by_cluster = {}
    autopilot_by_cluster = {}
    if clusters_checked:
        for line in out.splitlines():
            if not line.strip():
                continue
            # `value()` joins its columns with tabs and leaves an unset one
            # empty, so the split is on the tab: a whitespace split would
            # collapse an unset CMEK state and read the scope as the state.
            fields = line.split("\t")
            encryption_by_cluster[fields[0]] = fields[1] if len(fields) > 1 else ""
            otel_scope_by_cluster[fields[0]] = fields[2] if len(fields) > 2 else ""
            autopilot_by_cluster[fields[0]] = fields[3] if len(fields) > 3 else ""

        missing_clusters = EXPECTED_CLUSTERS - set(encryption_by_cluster)
        if missing_clusters:
            passed = False
            details.append(f"Missing GKE cluster(s): {', '.join(sorted(missing_clusters))}")
            for cluster in sorted(missing_clusters):
                repair = REPAIR_HOST_CLUSTER if cluster == HOST_CLUSTER else REPAIR_FLEET_APPLY.format(project_id=project_id)
                findings.append(Finding(f"gke/cluster/{cluster}", f"Missing GKE cluster: {cluster}", repair))

        if HOST_CLUSTER in encryption_by_cluster:
            state = encryption_by_cluster[HOST_CLUSTER]
            if state not in VALID_CMEK_STATES:
                passed = False
                _drift(
                    details, findings, "gke/host-cmek",
                    f"{HOST_CLUSTER} databaseEncryption.state is '{state or 'unset'}', not one of "
                    f"{', '.join(sorted(VALID_CMEK_STATES))}; full-install creates the host cluster "
                    "encrypted, so this is drift",
                    REPAIR_HOST_CMEK,
                )
            scope = otel_scope_by_cluster[HOST_CLUSTER]
            if scope != HOST_OTEL_SCOPE:
                passed = False
                _drift(
                    details, findings, FINDING_HOST_OTEL_SCOPE,
                    f"{HOST_CLUSTER} managedOpentelemetryConfig.scope is '{scope or 'unset'}', not "
                    f"{HOST_OTEL_SCOPE}; an install on it finds no managed collector and exports no traces",
                    REPAIR_HOST_OTEL_SCOPE.format(project_id=project_id),
                )
            if autopilot_by_cluster[HOST_CLUSTER] != HOST_AUTOPILOT_ENABLED:
                passed = False
                _drift(
                    details, findings, FINDING_HOST_AUTOPILOT,
                    f"{HOST_CLUSTER} is a Standard cluster (autopilot.enabled is "
                    f"'{autopilot_by_cluster[HOST_CLUSTER] or 'unset'}'), not Autopilot as full-install builds it; "
                    "a case leased here grades on other capacity than on the rest of the pool",
                    REPAIR_HOST_AUTOPILOT,
                )

    # `buckets describe` needs storage.buckets.get, which `storage ls` does not,
    # so this is the call most likely to be refused for a caller who can see the
    # bucket's contents perfectly well.
    state_bucket = f"gs://{project_id}-tf-state"
    rc, out, err = run_cmd(["gcloud", "storage", "buckets", "describe", state_bucket])
    if rc != 0:
        if not _record_unreadable(
            err,
            f"Missing Terraform state bucket: {state_bucket}",
            f"Could not read {state_bucket}, so the Terraform state bucket was not checked",
            details,
            warnings,
        ):
            passed = False
            findings.append(Finding("gke/state-bucket", details[-1], REPAIR_STATE_BUCKET.format(project_id=project_id)))
    else:
        bucket_checked = True

    if not passed:
        message = "GKE/state resources missing"
    elif clusters_checked and bucket_checked:
        message = f"All {len(EXPECTED_CLUSTERS)} clusters ({', '.join(sorted(EXPECTED_CLUSTERS))}), CMEK, managed-OTel scope, Autopilot mode, and state bucket present"
    else:
        verified = []
        unchecked = []
        (verified if clusters_checked else unchecked).append("clusters, CMEK, managed-OTel scope and Autopilot mode")
        (verified if bucket_checked else unchecked).append("state bucket")
        prefix = f"{'; '.join(verified)} present; " if verified else ""
        message = f"{prefix}{'; '.join(unchecked)} not checked"

    return CheckResult(name, passed, message, details=details, warnings=warnings, findings=findings, read=clusters_checked or bucket_checked)


def check_seeded_fleet_fixtures(project_id: str) -> CheckResult:
    """Run hack/fleet-kubeconfigs.sh against the project and require every role.

    A cluster that exists is not a fixture that was planted, and the gap is not
    hypothetical: an apply that created the clusters and failed before the
    Kubernetes provider ran leaves clusters that answer every API call
    and hold none of the objects. check_gke_and_state() passes that project.
    Nothing then contradicts it until a lease draws the project, runs a fleet
    scenario, and every check on it reports `status: error` -- by which point
    the project is registered and a pull request is wearing the result.

    This is the command the runbook told an operator to run by hand and read
    the counts off. It writes cluster credentials to a temporary directory,
    which makes it the one check here that is not a read-only gcloud call; the
    directory goes away with the run.
    """
    name = "Seeded Fleet Fixtures"
    if not _FLEET_KUBECONFIGS.exists():
        return CheckResult(name, False, f"Missing {_FLEET_KUBECONFIGS}")

    try:
        catalog = json.loads(_FLEET_CATALOG.read_text(encoding="utf-8"))
        expected = len(catalog.get("roles") or {})
    except (OSError, ValueError) as exc:
        return CheckResult(name, False, f"Could not read {_FLEET_CATALOG}: {exc}")
    if not expected:
        return CheckResult(name, False, f"{_FLEET_CATALOG} declares no fixture roles")

    # kubectl is absent from check_toolchain() because every other check here is
    # gcloud or gh. Without it every probe fails, every role reports as
    # unplanted, and the run states a confident and wrong verdict about a fleet
    # it never looked at.
    rc, _, _ = run_cmd(["kubectl", "version", "--client=true"])
    if rc == 127:
        return CheckResult(
            name,
            True,
            "Not checked",
            warnings=[Unread(
                "kubectl is not on PATH, so the planted fixtures were not checked. "
                f"Install it and re-run, or run {FLEET_RUNNER_CREDENTIAL_OPT_IN_ENV}=1 "
                f"FLEET_PROJECT_ID={project_id} hack/fleet-kubeconfigs.sh by hand and "
                "read its summary line."
            )],
        )

    with tempfile.TemporaryDirectory(prefix="verify-fleet-") as tmp:
        # A path INSIDE the temporary directory rather than the directory
        # itself: the script refuses to rm -rf a directory it did not create,
        # and it creates this one. TemporaryDirectory still takes the
        # credentials with it on the way out.
        target = os.path.join(tmp, "kubeconfigs")
        env = dict(
            os.environ,
            FLEET_PROJECT_ID=project_id,
            BENCH_FLEET_KUBECONFIG_DIR=target,
        )
        # Forced, not defaulted: this check has decided the operator's own
        # credential is acceptable, and a shell that exports the opt-in blank
        # or as 0 would otherwise turn a healthy project into exit 3.
        if not env.get("FLEET_READONLY_SA"):
            env[FLEET_RUNNER_CREDENTIAL_OPT_IN_ENV] = "1"
        rc, _, err = run_cmd(
            ["bash", str(_FLEET_KUBECONFIGS)], timeout=FLEET_TIMEOUT_SECONDS, env=env
        )
        presence = _fleet_presence_result(name, project_id, expected, rc, err)
        match = _FLEET_SUMMARY.search(err)
        written = int(match.group("written")) if match else 0
        # A presence verdict that already fails, or one that published no role
        # at all, is the whole answer: there is nothing whose state could be
        # read, and a second finding about the same fleet would only blur the
        # first. Otherwise the state pass runs INSIDE the temporary directory,
        # because it reads the kubeconfigs the presence pass just wrote.
        if not presence.passed or not written:
            return presence
        rc, _, err = run_cmd(
            [
                "python3",
                str(_FLEET_STATE),
                "--dir",
                target,
                "--project",
                project_id,
                "--wait",
                str(FLEET_STATE_WAIT_SECONDS),
            ],
            timeout=FLEET_STATE_WAIT_SECONDS + FLEET_TIMEOUT_SECONDS,
            env=env,
        )
    return _fleet_state_result(name, project_id, expected, presence, rc, err)


def _fleet_state_result(
    name: str, project_id: str, expected: int, presence: CheckResult, rc: int, err: str
) -> CheckResult:
    """Fold hack/fleet-fixture-state.py's verdict into the presence result.

    Drift is a finding about the project -- the fixture is there and is not
    what the cases were written against -- and fails the check with the
    script's own lines saying which assertion and what it observed. A role the
    script could not read is unverified, like an unreachable cluster in the
    presence pass. A script that exited without reporting is unverified if it
    was refused or timed out and a failure otherwise, because the only other
    way it exits non-zero is a malformed catalog, which is a repository bug.
    """
    match = _FLEET_STATE_SUMMARY.search(err)
    notes = [line.strip() for line in err.splitlines() if line.startswith(("WARNING:", "ERROR:"))]
    if not match:
        last = (err.strip().splitlines() or ["no output"])[-1]
        if rc != 0:
            # As in the presence half: a silent exit is the project's, not an unread.
            reason = _unread_reason(err) if err.strip() else None
            if reason:
                return CheckResult(
                    name,
                    True,
                    presence.message,
                    warnings=[
                        *presence.warnings,
                        Unread(
                            f"hack/fleet-fixture-state.py exited {rc} without reading the fixtures, "
                            f"so nothing is known about their state in {project_id}: {reason}"
                        ),
                    ],
                )
            return CheckResult(
                name,
                False,
                f"hack/fleet-fixture-state.py exited {rc} without reporting",
                details=[last],
            )
        return CheckResult(
            name,
            True,
            presence.message,
            warnings=[
                *presence.warnings,
                Unread(
                    "hack/fleet-fixture-state.py printed no summary line, so nothing is known "
                    f"about the fixtures' state in {project_id}. Last line of its output: {last}"
                ),
            ],
        )

    converged = int(match.group("converged"))
    drifted = int(match.group("drifted"))
    unchecked = int(match.group("unchecked"))
    not_ready = int(match.group("not_ready"))
    counts = (
        f"{converged} role(s) in their designed state, {drifted} drifted, "
        f"{unchecked} whose state could not be read, {not_ready} planted and not yet ready"
    )
    if drifted:
        return CheckResult(
            name,
            False,
            "Seeded fleet fixtures present but not in their designed state",
            details=[counts, *notes],
        )
    if unchecked:
        return CheckResult(
            name,
            True,
            f"{unchecked} of {expected} fixture role(s) present, state not checked",
            warnings=[
                *presence.warnings,
                Unread("\n      ".join(
                    [
                        (
                            f"{counts}. Nothing was found out of shape: the reads failed, so "
                            f"confirm the seeded fleet in {project_id} before registering it."
                        ),
                        *notes,
                    ]
                )),
            ],
        )
    # An assertion the script had no credential to make (the declared-intent
    # note, with no `gh` login) is outside every verdict, so it is advice
    # here, not an unread: the roles were read, the note was not.
    unasserted = [note for note in notes if FLEET_STATE_UNASSERTED_MARK in note]
    if presence.warnings:
        presence.warnings = [*presence.warnings, *unasserted]
        return presence
    if not_ready:
        return CheckResult(
            name,
            True,
            f"All {expected} fixture roles planted and reachable: {converged} in their designed state, "
            f"{not_ready} planted and not yet ready (an age gate the clock clears, or a channel roster the provider moves)",
        )
    return CheckResult(
        name, True, f"All {expected} fixture roles planted, reachable and in their designed state", warnings=unasserted
    )


def _fleet_presence_result(
    name: str, project_id: str, expected: int, rc: int, err: str
) -> CheckResult:
    """The presence half: what hack/fleet-kubeconfigs.sh's summary line says.

    Passes only when every role was written, or when the roles it could not
    write sit on clusters the script said it could not reach (unverified, with
    a warning). Every other shape is a finding about the project.
    """
    match = _FLEET_SUMMARY.search(err)
    if not match:
        last = (err.strip().splitlines() or ["no output"])[-1]
        if rc != 0:
            # Exit 3 is the gate, before any read, in every shape it prints,
            # and its one line is the reason whole; the other codes are unread
            # only when stderr says why, and a silent exit is the project's
            # (the script prints a line on every exit path it has, so silence
            # is a kill or a trip, and either is a finding to look at).
            reason = last if rc == FLEET_EXIT_READONLY_UNAVAILABLE else (_unread_reason(err) if err.strip() else None)
            if reason:
                return CheckResult(
                    name,
                    True,
                    "Not checked",
                    warnings=[Unread(
                        f"hack/fleet-kubeconfigs.sh exited {rc} without reading the fleet, so nothing "
                        f"is known about the fixtures in {project_id}: {reason}"
                    )],
                )
            return CheckResult(
                name,
                False,
                f"hack/fleet-kubeconfigs.sh exited {rc} without reporting",
                details=[last],
            )
        # Exit 0 and no summary means the line moved, not that the fleet is
        # absent. Saying "no fixtures" here would fail a healthy project on a
        # change to a string in another file.
        return CheckResult(
            name,
            True,
            "Not checked",
            warnings=[Unread(
                "hack/fleet-kubeconfigs.sh printed no summary line, so nothing is known "
                f"about the fixtures in {project_id}. Last line of its output: {last}"
            )],
        )

    written = int(match.group("written"))
    unresolved = int(match.group("unresolved"))
    unplanted = int(match.group("unplanted"))
    expected -= int(match.group("gated") or 0)
    if written == expected and not unresolved and not unplanted:
        return CheckResult(name, True, f"All {expected} fixture roles planted and reachable")

    counts = (
        f"{written}/{expected} role(s) written, {unresolved} on clusters that could not be "
        f"resolved or reached, {unplanted} whose fixtures were not present"
    )
    # The counts say how many; only the warnings say which. Both go in, because
    # "re-apply the stack" is the wrong advice for a cluster that is there and
    # unreachable, and the script's own wording is what distinguishes them.
    notes = [line.strip() for line in err.splitlines() if line.startswith(("WARNING:", "ERROR:"))]

    # The script's own two categories are already the distinction this check
    # needs. A role counted unresolved sits on a cluster this run could not
    # reach, and nothing was learned about it; a role counted unplanted sits on
    # a cluster that answered and did not hold the fixture. Only the second is
    # evidence about the project. A credential without container.clusters.get
    # fails every resolve and lands here as 0/7 written -- which, read as a
    # finding, accuses a healthy fleet of being absent.
    #
    # "Unresolved" alone is not enough to conclude that, though, because a
    # cluster that is genuinely absent also fails to resolve. The two are
    # separable only in the fleet script's own wording, and _FLEET_LOOKED_AND_
    # FOUND_WRONG is the half that means it read the cluster list and what came
    # back was not what the catalog describes. Relying instead on
    # check_gke_and_state to fail the absent case does not work: that check
    # matches EXPECTED_CLUSTERS by name, while hack/fleet-kubeconfigs.sh
    # discovers by the environment/managed-by labels and then by slot suffix,
    # so a cluster that kept its name and lost its label passes there and is
    # unresolved here.
    # ...and the one string that undoes that reading is checked first. A refused
    # `clusters list` reaches here as an empty listing plus its own warning, and
    # the "no clusters labelled" line follows from the empty listing rather than
    # from anything the script saw. Where the script says it could not look, no
    # note it printed afterwards is evidence about the fleet.
    could_not_look = any(_FLEET_COULD_NOT_LOOK.search(n) for n in notes)
    looked_and_found_wrong = (
        []
        if could_not_look
        else [n for n in notes if _FLEET_LOOKED_AND_FOUND_WRONG.search(n)]
    )
    # Positive evidence, not the lack of contrary evidence. An unresolved role
    # is excused only where the script said it could not look or could not
    # reach; a run that looked, reached what it found, and still came up short
    # is describing the fleet, and the count is the finding.
    could_not_reach = could_not_look or any(
        _FLEET_UNREACHABLE.search(n) for n in notes
    )
    if unresolved and not unplanted and not looked_and_found_wrong and could_not_reach:
        return CheckResult(
            name,
            True,
            f"{unresolved} of {expected} fixture role(s) not checked",
            # One warning, not one per note. report() counts warnings to fill in
            # "N item(s) could not be checked", and three unreachable clusters
            # are evidence for a single item -- this project's seeded fleet --
            # rather than three separate things to go and confirm.
            warnings=[
                Unread("\n      ".join(
                    [
                        f"{counts}. Nothing was found missing: the clusters carrying those roles could "
                        f"not be reached, so their fixtures were never checked. Confirm the seeded "
                        f"fleet in {project_id} before registering it.",
                        *notes,
                    ]
                ))
            ],
        )
    return CheckResult(name, False, "Seeded fleet incomplete", details=[counts, *notes])


def gitops_seed_command(repo_slug: str) -> str:
    """The one `gh api` call that gives an empty GitOps repository its first commit."""
    return (
        f"gh api -X PUT repos/{repo_slug}/contents/{GITOPS_SEED_FILE} "
        f"-f message='{GITOPS_SEED_MESSAGE}' "
        f"-f content=\"$(printf '%s\\n' '{GITOPS_SEED_CONTENT}' | base64 | tr -d '\\n')\""
    )


def gitops_note_seed_command(repo_slug: str, sha: str = "") -> str:
    """The `gh api` call that writes the declared-intent note, replacing it when `sha` names the copy there.

    Self-contained on purpose: the note's text is inline, so the command works in
    an operator's shell, where the provisioning script's variable does not exist.
    """
    replace = f"-f sha={sha} " if sha else ""
    return (
        f"gh api -X PUT repos/{repo_slug}/contents/{GITOPS_INTENT_NOTE_PATH} "
        f"-f message=\"{GITOPS_INTENT_NOTE_MESSAGE}\" {replace}"
        f"-f content=\"$(printf '%s\\n' '{GITOPS_INTENT_NOTE_CONTENT}' | base64 | tr -d '\\n')\""
    )


def gitops_manifest_seed_command(repo_slug: str, sha: str = "") -> str:
    """The `gh api` call that writes checkout-gateway's declaration, replacing it when `sha` names the copy there."""
    replace = f"-f sha={sha} " if sha else ""
    return (
        f"gh api -X PUT repos/{repo_slug}/contents/{GITOPS_WORKLOAD_MANIFEST_PATH} "
        f"-f message=\"{GITOPS_WORKLOAD_MANIFEST_MESSAGE}\" {replace}"
        f"-f content=\"$(printf '%s\\n' '{GITOPS_WORKLOAD_MANIFEST_CONTENT}' | base64 | tr -d '\\n')\""
    )


def _gitops_repo_slug(project_id: str) -> str:
    """The GitOps repository a pool project owns, `gke-agentic/<project>-infra`, as hack/ci-deploy.sh maps it."""
    return f"{GITOPS_REPO_ORG}/{project_id}{GITOPS_REPO_SUFFIX}"


def pool_project_number(project_id: str) -> int:
    """kube-agents-evals-N -> N; the bare kube-agents-evals, the pool's first project, is 1."""
    found = POOL_PROJECT_NUMBER_RE.search(project_id)
    # Never below the bare project's number: bash's integer division in
    # hack/ci-eval-pr.sh truncates toward zero, and the two rules are held
    # equal, so a number 0 (which no pool project has) lands on the first row.
    return max(BARE_POOL_PROJECT_NUMBER, int(found.group(1))) if found else BARE_POOL_PROJECT_NUMBER


def ledger_reader_for(project_id: str) -> Tuple[int, Optional[LedgerReader]]:
    """The shard a pool project's repository sits in, and the App that reads it:
    LEDGER_READER_SHARD_SIZE projects per App in number order, the rule
    hack/ci-eval-pr.sh's ledger_reader_shard applies when it mints for the
    project it leased. None for the App when the table has no row for the
    shard yet: the project cannot be graded until that App is registered."""
    shard = (pool_project_number(project_id) - 1) // LEDGER_READER_SHARD_SIZE
    return shard, LEDGER_READERS[shard] if shard < len(LEDGER_READERS) else None


def minter_app_for(project_id: str) -> MinterApp:
    """The minter App a lease of this project deploys: MINTER_APP_SHARD_SIZE
    projects per row in number order, as hack/ci-deploy.sh's
    minter_app_for_project resolves it. One row serves the whole pool; with
    more, a project past the last row gets the first row's, with the warning
    the deploy prints."""
    shard = (pool_project_number(project_id) - 1) // MINTER_APP_SHARD_SIZE
    if shard < len(MINTER_APPS):
        return MINTER_APPS[shard]
    if len(MINTER_APPS) > 1:
        print(
            f"WARNING: {project_id} is on minter App {shard + 1} and {_MINTER_APPS_FILE.name} has "
            f"{len(MINTER_APPS)} row(s); probing minter App 1, which a lease deploys meanwhile.",
            file=sys.stderr,
        )
    return MINTER_APPS[0]


def _load_audit_report():
    """The fleet-audit script as a module, proven able to run its note parser here.

    Loading is not enough to know the parser can run: audit_report.py imports
    nothing beyond the standard library at module level and imports PyYAML
    and `workspace_paths` lazily inside its readers (`_read_declares`,
    `read_intent_paths`), so on a machine without them the module loads and
    the first import fires later, from inside the check's read of one
    repository's file. Importing both here, and reading every name the check
    uses, makes "the parser cannot run on this machine" one failure at one
    place -- an ImportError or AttributeError from this function -- rather
    than something a repository's file gets blamed for.
    """
    import importlib.util

    import yaml  # noqa: F401  (the parser's dependency, proven present here)

    spec = importlib.util.spec_from_file_location(_AUDIT_REPORT_MODULE_NAME, _AUDIT_REPORT)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {_AUDIT_REPORT}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in _AUDIT_REPORT_SYMBOLS:
        getattr(module, name)
    # `read_intent_paths` imports this lazily too, from the sys.path entry the
    # audit script adds for its own checkout; a checkout without it is the
    # same machine fault as no PyYAML, proven here rather than blamed on a
    # repository's intent file.
    import workspace_paths  # noqa: F401

    return module


def _note_declaration_problem(body: str, repo_slug: str, audit=None) -> Optional[str]:
    """Why an audit would not join one of `body`'s declarations to its fixture finding, or None when every one joins.

    Not a copy of the parser: the note goes through the audit's own
    `parse_declarations` once, over the union of the declarable sets of the streams in GITOPS_INTENT_NOTE_DECLARATIONS
    (frontmatter delimiters, YAML and its error classes, `type`, `declares`,
    the item shape, the `cluster` rule, that stream's `declarable` set) and
    the surviving items are compared on the audit's own join key, which folds
    `Deployment/notification-relay`, `deployment/notification-relay` and
    `Deployment / notification-relay` to one. The join is the audit's too:
    `apply_declarations` files clustered items under their cluster and the
    rest fleet-wide, and a finding falls through to a fleet-wide entry, so a
    declaration is good when ANY matching item is fleet-wide, whatever else
    the note lists. A note the parser reads nothing from is explained by the
    parser itself (`explain_empty_declarations`, the same ladder
    `parse_declarations` walks), so the reason printed cannot drift from the
    verdict.
    """
    if audit is None:
        audit = _load_audit_report()
    # One parse over the union of the streams' declarable sets, so the items
    # are read in one pass and none draws another stream's note on stderr;
    # each stream's item is then matched among the entries of its own check. The policy is still the audit's: a slug that leaves its stream's
    # set leaves the union, and this check rejects the note the day the audit does.
    declarable_by_stream = {stream: audit.audit_declarable_checks(stream) for stream, _ in GITOPS_INTENT_NOTE_DECLARATIONS}
    for stream, wanted_item in GITOPS_INTENT_NOTE_DECLARATIONS:
        if wanted_item["check"] not in declarable_by_stream[stream]:
            return f"{wanted_item['check']} is no longer a check {stream} lets a declaration justify"
    union = frozenset().union(*declarable_by_stream.values())
    all_entries = audit.parse_declarations(body, repo=repo_slug, path=GITOPS_INTENT_NOTE_PATH, declarable=union)
    if not all_entries:
        # The reason is the parser's own (`explain_empty_declarations` walks
        # the ladder `parse_declarations` walks); None means the note had
        # items and the parser skipped every one, logging a WARNING each.
        reason = audit.explain_empty_declarations(body)
        return reason or "the parser skipped every declares item (its WARNING lines above say why)"
    for stream, wanted_item in GITOPS_INTENT_NOTE_DECLARATIONS:
        entries = [e for e in all_entries if str(e.get("check", "")) == wanted_item["check"]]
        wanted = audit._declaration_key(wanted_item, with_cluster=False)
        matching = [e for e in entries if audit._declaration_key(e, with_cluster=False) == wanted]
        if any(audit.DECLARATION_CLUSTER_FIELD not in e for e in matching):
            continue
        if matching:
            clusters = sorted({str(e[audit.DECLARATION_CLUSTER_FIELD]) for e in matching})
            return (
                f"its only matching {wanted_item['check']} declaration(s) name cluster {', '.join(clusters)}, so the "
                "audit joins them to that cluster's finding alone; the fixture's note is fleet-wide (an item without `cluster`)"
            )
        return f"no declares item is check {wanted_item['check']} for {wanted_item['object']} in {wanted_item['namespace'] or '(cluster)'}"
    return None


def _gitops_path_state(repo_slug: str, path: str, raw: bool = False) -> tuple[str, str]:
    """Read one path of the GitOps repository: (GITHUB_PATH_*, the body, or the reason it was not read).

    The one reader for every path this check touches, so the note, the
    intent file and each prefix classify a failure the same way. `raw` asks
    for the file's bytes; without it the contents API's JSON object (or
    list, for a directory) comes back, which is what a probe for a prefix's
    existence needs, `type` included. The path is percent-encoded: the
    audit's reader admits `#` in a prefix, which an unencoded URL would drop
    as a fragment and probe a different path than the audit checks.
    """
    return _gh_api_state(f"repos/{repo_slug}/contents/{urllib.parse.quote(path, safe='/')}", raw=raw)


def _gh_api_state(api_path: str, raw: bool = False) -> tuple[str, str]:
    """One `gh api <api_path>` read, classified as _gitops_path_state says."""
    cmd = ["gh", "api"]
    if raw:
        cmd += ["-H", f"Accept: {GITHUB_RAW_MEDIA_TYPE}"]
    try:
        rc, out, err = run_cmd(cmd + [api_path])
    except UnicodeDecodeError as exc:
        return GITHUB_PATH_UNDECODABLE, f"not UTF-8: {exc}"
    if rc == 0:
        return GITHUB_PATH_PRESENT, out
    reason = _unread_reason(err or "")
    if reason is not None:
        return GITHUB_PATH_UNREAD, reason
    if _GH_TRANSPORT_LINE.search(err or ""):
        return GITHUB_PATH_UNREAD, (err or "").strip()
    if _GH_NOT_FOUND_SPELLING.search(err or ""):
        return GITHUB_PATH_ABSENT, ""
    return GITHUB_PATH_FAILED, (err or "").strip()


def _github_api_state_with_token(api_path: str, token: str) -> tuple[str, str]:
    """The same read as _gh_api_state over urllib with a bearer token, for a
    host without `gh`: the presubmit's image. Classified the same way: a
    status in GITHUB_UNREAD_STATUSES, or no answer at all, is unread; 404 is
    absent (of the path, or of the repository to this credential; the caller
    tells them apart); anything else the API refused is a failure."""
    request = urllib.request.Request(
        f"{GITHUB_API_BASE}/{api_path}",
        headers={"Authorization": f"Bearer {token}", "Accept": GITHUB_JSON_MEDIA_TYPE, "User-Agent": GITHUB_READ_USER_AGENT},
    )
    try:
        with urllib.request.urlopen(request, timeout=_net_timeout(DEFAULT_TIMEOUT_SECONDS)) as response:
            return GITHUB_PATH_PRESENT, response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        if exc.code == HTTP_NOT_FOUND:
            return GITHUB_PATH_ABSENT, ""
        if exc.code in GITHUB_UNREAD_STATUSES:
            return GITHUB_PATH_UNREAD, f"HTTP {exc.code} from {api_path}"
        return GITHUB_PATH_FAILED, f"HTTP {exc.code} from {api_path}"
    except UnicodeDecodeError as exc:
        return GITHUB_PATH_UNDECODABLE, f"not UTF-8: {exc}"
    except ValueError:
        # http.client refusing a header, or a response that was not HTTP: its
        # message can quote a header value whole, so it is not repeated.
        return GITHUB_PATH_UNREAD, f"the request to {api_path} could not be made: a header or the response was malformed"
    except (urllib.error.URLError, OSError) as exc:
        # URLError for a refused or unresolved connection, OSError (TimeoutError
        # among them) for one that stalled: no answer, so nothing is known.
        return GITHUB_PATH_UNREAD, f"no answer from {api_path}: {exc}"


def gitops_seeded_file_repair(project_id: str, path: str, sha: str = "") -> str:
    """The repair the scan names for a seeded file out of shape in `project_id`'s
    repository: the one line that prints its replace command, naming the live
    file's blob `sha` so the PUT replaces rather than conflicts (none for a
    file that is missing)."""
    return GITOPS_SEEDED_FILE_REPAIR.format(
        seed_command=GITOPS_SEEDED_FILE_SEED_COMMANDS[path], repo=_gitops_repo_slug(project_id), sha=sha
    )


def gitops_seeded_file_state(project_id: str, path: str) -> tuple[str, str]:
    """The blob a pool project's GitOps repository carries at a seeded path, for the seeded-fleet scan.

    (GITHUB_PATH_PRESENT, <blob sha>) when the path is a file there;
    (GITHUB_PATH_ABSENT, "") when the repository answered and the path is
    not in it; (GITHUB_PATH_NO_CREDENTIAL, reason) when there was nothing to
    read with, so no read was made; (GITHUB_PATH_UNREAD, reason) when a read
    was made and nothing was learned: a refusal, a transient, or a 404 the
    repository itself also answers, which is a private repository this
    credential cannot see as often as a missing file; (GITHUB_PATH_FAILED,
    reason) for a path that is a directory or an answer the API refused
    outright. One contents read, plus one repository read on a 404. Through
    `gh` where it is on PATH (its own credential store, or
    GITOPS_READ_TOKEN_ENV, which gh honours); otherwise over urllib with the
    token in GITOPS_READ_TOKEN_ENV, the presubmit's case.
    """
    repo_slug = _gitops_repo_slug(project_id)
    token = os.environ.get(GITOPS_READ_TOKEN_ENV, "").strip()
    if shutil.which("gh"):
        read = _gh_api_state
    elif token:
        if not BEARER_CREDENTIAL_LINE_RE.fullmatch(token):
            # Refused before any request, and never echoed: see BEARER_CREDENTIAL_LINE_RE.
            return GITHUB_PATH_UNREAD, (
                f"the credential in {GITOPS_READ_TOKEN_ENV} is not one line of printable characters "
                "(a line break or a control character inside it), so nothing was read with it"
            )

        def read(api_path: str) -> tuple[str, str]:
            return _github_api_state_with_token(api_path, token)
    else:
        return GITHUB_PATH_NO_CREDENTIAL, f"no GitHub credential: {GITOPS_READ_TOKEN_ENV} is unset and gh is not on PATH"
    state, out = read(f"repos/{repo_slug}/contents/{urllib.parse.quote(path, safe='/')}")
    if state == GITHUB_PATH_UNREAD and _GH_NO_CREDENTIAL.search(out):
        return GITHUB_PATH_NO_CREDENTIAL, out
    if state == GITHUB_PATH_PRESENT:
        try:
            payload = _load_json(out)
        except Exception as exc:
            return GITHUB_PATH_FAILED, f"the contents of {path} in {repo_slug} did not parse: {exc}"
        sha = payload.get("sha") if isinstance(payload, dict) else None
        if not sha:
            return GITHUB_PATH_FAILED, f"{path} in {repo_slug} is not a file"
        return GITHUB_PATH_PRESENT, str(sha)
    if state == GITHUB_PATH_ABSENT:
        visible, detail = read(GITOPS_REPO_API_PATH.format(repo=repo_slug))
        if visible == GITHUB_PATH_PRESENT:
            return GITHUB_PATH_ABSENT, ""
        return GITHUB_PATH_UNREAD, (
            f"{repo_slug} answers 404 for {path} and for the repository itself, so it is not visible to this "
            f"credential (or does not exist); nothing is known about the file" + (f": {detail}" if detail else "")
        )
    return state, out


def _names_nothing_to_the_audit(contents_json: str) -> bool:
    """Whether a present prefix is a symlink at its last component, which the audit's walk never enters."""
    try:
        payload = _load_json(contents_json)
    except Exception:
        return False
    return isinstance(payload, dict) and payload.get("type") == GITHUB_CONTENT_TYPE_SYMLINK


def check_gitops_declaration(project_id: str) -> CheckResult:
    """Verify the GitOps repository carries the declared-intent note, with the declaration in it.

    Provisioning seeds it for a new project, and the provisioning script is not
    re-run on a registered one, so a project registered before the note existed
    fails here until someone runs the printed command. The body is read back
    and held to the audit parser's rules, not just the path. A 404 names both
    of its readings, because gh answers it for a private repository this token
    cannot see as well as for a file that is not there. Every read goes
    through `_gitops_path_state`, which classifies a refusal or a transient
    before matching 404 (the repository check below deliberately does not,
    and says why), so those leave the check unverified and anything else (a
    409 on a repository with no commits, a 422) fails it.
    """
    name = CHECK_DISPLAY_NAMES[CHECK_GITOPS_DECLARATION]
    repo_slug = _gitops_repo_slug(project_id)

    def unread(what: str, reason: str) -> CheckResult:
        return CheckResult(name, True, "Not checked", warnings=[Unread(f"Not checked: {what} in {repo_slug} could not be read: {reason}")], read=False)

    def absent_note() -> CheckResult:
        return CheckResult(
            name,
            False,
            f"{repo_slug} has no {GITOPS_INTENT_NOTE_PATH}, or this token cannot read the repository "
            f"(gh answers 404 to both; the github_repo_and_app check, run alongside or with --checks, says which). If the repository is "
            f"readable, {' and '.join(GITOPS_INTENT_NOTE_CASES)} fail on this project until the note "
            f"is seeded: {gitops_note_seed_command(repo_slug)}",
        )

    def failed(what: str, err: str) -> CheckResult:
        return CheckResult(name, False, f"Could not read {what} in {repo_slug}: {err}")

    state, out = _gitops_path_state(repo_slug, GITOPS_INTENT_NOTE_PATH)
    if state == GITHUB_PATH_UNREAD:
        return unread(GITOPS_INTENT_NOTE_PATH, out)
    if state == GITHUB_PATH_ABSENT:
        return absent_note()
    if state in (GITHUB_PATH_FAILED, GITHUB_PATH_UNDECODABLE):
        return failed(GITOPS_INTENT_NOTE_PATH, out)
    try:
        payload = _load_json(out)
        sha = str(payload.get("sha") or "")
        if payload.get("encoding") == GITHUB_CONTENT_ENCODING_NONE:
            # Over the inline limit: the metadata carries no body. Read it the
            # way the audit does, whole, rather than parse an empty string and
            # tell the operator to overwrite a note the audit would have joined.
            state, body = _gitops_path_state(repo_slug, GITOPS_INTENT_NOTE_PATH, raw=True)
            if state == GITHUB_PATH_UNREAD:
                return unread(f"{GITOPS_INTENT_NOTE_PATH} (over the contents API's inline limit, read raw)", body)
            if state == GITHUB_PATH_ABSENT:
                return absent_note()
            if state in (GITHUB_PATH_FAILED, GITHUB_PATH_UNDECODABLE):
                return failed(f"{GITOPS_INTENT_NOTE_PATH} (over the contents API's inline limit, read raw)", body)
        else:
            body = base64.b64decode(payload.get("content") or "").decode("utf-8")
    except Exception as exc:
        return CheckResult(name, False, f"Could not parse the contents of {GITOPS_INTENT_NOTE_PATH} in {repo_slug}: {exc}")
    # Two failures, two verdicts. The parser failing to LOAD -- no PyYAML, the
    # audit script missing, a name the check reads renamed; _load_audit_report
    # proves all three before returning -- is a fact about this machine, so the
    # check is unread. The parser RAISING on this file -- PyYAML's safe
    # constructors raise KeyError on `!!bool maybe` and AttributeError on
    # `!!timestamp later`, outside the set parse_declarations catches -- is a
    # fact about the note: the audit reads no declaration from it, so the check
    # fails with the replace command, naming the exception.
    try:
        audit = _load_audit_report()
    except Exception as exc:
        return CheckResult(
            name,
            True,
            "Not checked",
            warnings=[Unread(f"Not checked: could not load the audit's note parser for {GITOPS_INTENT_NOTE_PATH}: {type(exc).__name__}: {exc}")],
            read=False,
        )
    try:
        problem = _note_declaration_problem(body, repo_slug, audit)
    except Exception as exc:
        problem = f"the audit's parser raises on it ({type(exc).__name__}: {exc})"
    if problem:
        return CheckResult(
            name,
            False,
            f"{repo_slug} carries {GITOPS_INTENT_NOTE_PATH} but the audits do not read every declaration the fixture needs from it: "
            f"{problem}. Replace it: {gitops_note_seed_command(repo_slug, sha)}",
        )
    # The audit reads notes only under the paths `.kube-agents/intent.yaml`
    # names, when the repository has one; a note outside that bound is never
    # read, and a check that parsed it in isolation would pass a project the
    # case fails on. The bound is read with the audit's own reader, over a
    # copy of the one file, and membership is decided by the audit's own
    # `_under_prefixes`; what the copy cannot answer, whether each prefix
    # names anything at this commit, is read from the repository below.
    state, intent_out = _gitops_path_state(repo_slug, audit.INTENT_FILE, raw=True)
    if state == GITHUB_PATH_UNREAD:
        return unread(f"{audit.INTENT_FILE} (so whether it bounds the search away from the note is unknown)", intent_out)
    if state == GITHUB_PATH_FAILED:
        return failed(audit.INTENT_FILE, intent_out)
    if state == GITHUB_PATH_UNDECODABLE:
        # The audit's reader catches the same UnicodeDecodeError and searches
        # the whole tree, note included; so does this verdict.
        return CheckResult(
            name,
            True,
            f"{repo_slug} carries {GITOPS_INTENT_NOTE_PATH} with the declaration; its {audit.INTENT_FILE} is not UTF-8, "
            f"which the audit reads as no bound, so it searches the whole tree, note included",
        )
    if state == GITHUB_PATH_ABSENT:
        return CheckResult(name, True, f"{repo_slug} carries {GITOPS_INTENT_NOTE_PATH} with the declaration, where the audit reads it")
    try:
        scratch = tempfile.TemporaryDirectory()
        tree = Path(scratch.name)
        intent_file = tree / audit.INTENT_FILE
        intent_file.parent.mkdir(parents=True)
        intent_file.write_text(intent_out, encoding="utf-8")
    except OSError as exc:
        # A scratch area this machine cannot write is a machine fault, unread
        # like the loader's, never a verdict on the repository's file.
        return unread(f"{audit.INTENT_FILE} (no writable temporary directory to hand it to the audit's reader)", f"{type(exc).__name__}: {exc}")
    try:
        with scratch, contextlib.redirect_stderr(io.StringIO()):
            prefixes = audit.read_intent_paths(tree, repo_slug)
    except Exception as exc:
        # PyYAML's safe constructors raise outside the set the reader
        # catches (`paths: !!bool maybe` is a KeyError); the audit stops on
        # the same file, so the case fails on this project until it is fixed.
        return CheckResult(
            name,
            False,
            f"{repo_slug} carries {GITOPS_INTENT_NOTE_PATH} with the declaration, but the audit's reader stops on its "
            f"{audit.INTENT_FILE} ({type(exc).__name__}: {exc}), and so does the audit; fix that file.",
        )
    if not prefixes or audit._under_prefixes(GITOPS_INTENT_NOTE_PATH, prefixes):
        return CheckResult(name, True, f"{repo_slug} carries {GITOPS_INTENT_NOTE_PATH} with the declaration, where the audit reads it")
    # The audit applies a bound only when every prefix names something at
    # this commit (its `_unmatched_prefixes`); one that names nothing, or is
    # a symlink, discards the bound and the whole tree is searched, note
    # included (directory mode; in content mode the broker withholds a
    # symlink and the bound stands). Each prefix is read once. Two things
    # this read cannot see: a symlink at an earlier component of a prefix,
    # and a symlink the contents API resolves to its target file. The
    # audit's walk follows neither.
    for prefix in prefixes:
        state, out = _gitops_path_state(repo_slug, prefix)
        if state == GITHUB_PATH_UNREAD:
            return unread(f"`{prefix}` from {audit.INTENT_FILE} (so whether the audit applies that bound is unknown)", out)
        if state in (GITHUB_PATH_FAILED, GITHUB_PATH_UNDECODABLE):
            return failed(f"`{prefix}` from {audit.INTENT_FILE}", out)
        if state == GITHUB_PATH_ABSENT or _names_nothing_to_the_audit(out):
            return CheckResult(
                name,
                True,
                f"{repo_slug} carries {GITOPS_INTENT_NOTE_PATH} with the declaration; its {audit.INTENT_FILE} names `{prefix}`, "
                f"which names nothing the audit's walk enters at this commit (absent, or a symlink), so the audit discards the bound "
                f"and searches the whole tree, note included",
            )
    return CheckResult(
        name,
        False,
        f"{repo_slug} carries {GITOPS_INTENT_NOTE_PATH} with the declaration, but its {audit.INTENT_FILE} bounds "
        f"the audit's search to {', '.join(prefixes)}, every one of which exists, so the audit never reads the note and "
        f"{' and '.join(GITOPS_INTENT_NOTE_CASES)} fail on this project. Add `knowledge/` to that file's "
        f"`paths`, or move the note under one of them.",
    )


def check_gitops_workload_manifest(project_id: str) -> CheckResult:
    """Verify the GitOps repository declares checkout-gateway where the remediation cases expect it.

    The same reader and the same verdicts as check_gitops_declaration: a
    refusal or a transient leaves the check unverified, a 404 fails it with
    the seed command (naming both of its readings), and a body at the path
    that does not declare the Deployment fails it with the replace command.
    """
    name = CHECK_DISPLAY_NAMES[CHECK_GITOPS_WORKLOAD_MANIFEST]
    repo_slug = _gitops_repo_slug(project_id)
    path = GITOPS_WORKLOAD_MANIFEST_PATH
    cases = " and ".join(GITOPS_WORKLOAD_MANIFEST_CASES)

    def unread(what: str, reason: str) -> CheckResult:
        return CheckResult(name, True, "Not checked", warnings=[Unread(f"Not checked: {what} in {repo_slug} could not be read: {reason}")], read=False)

    def failed(what: str, err: str) -> CheckResult:
        return CheckResult(name, False, f"Could not read {what} in {repo_slug}: {err}")

    def absent() -> CheckResult:
        return CheckResult(
            name,
            False,
            f"{repo_slug} has no {path}, or this token cannot read the repository "
            f"(gh answers 404 to both; the github_repo_and_app check, run alongside or with --checks, says which). If the repository is "
            f"readable, {cases} find no manifest to propose a budget beside and fail on this project until it "
            f"is seeded: {gitops_manifest_seed_command(repo_slug)}",
        )

    state, out = _gitops_path_state(repo_slug, path)
    if state == GITHUB_PATH_UNREAD:
        return unread(path, out)
    if state == GITHUB_PATH_ABSENT:
        return absent()
    if state in (GITHUB_PATH_FAILED, GITHUB_PATH_UNDECODABLE):
        return failed(path, out)
    try:
        payload = _load_json(out)
        sha = str(payload.get("sha") or "")
        if payload.get("encoding") == GITHUB_CONTENT_ENCODING_NONE:
            state, body = _gitops_path_state(repo_slug, path, raw=True)
            if state == GITHUB_PATH_UNREAD:
                return unread(f"{path} (over the contents API's inline limit, read raw)", body)
            if state == GITHUB_PATH_ABSENT:
                return absent()
            if state == GITHUB_PATH_UNDECODABLE:
                # The index reads it with replacement characters and keys
                # what parses; this reader cannot, so the file is unjudged,
                # as a sibling with the same byte is.
                return unread(f"{path} (over the contents API's inline limit, read raw)", body)
            if state == GITHUB_PATH_FAILED:
                return failed(f"{path} (over the contents API's inline limit, read raw)", body)
        else:
            # Decoded as the index reads the file (`errors="replace"`), so a
            # stray byte is the index's verdict below, not a failure here.
            body = base64.b64decode(payload.get("content") or "").decode("utf-8", errors="replace")
    except Exception as exc:
        return CheckResult(name, False, f"Could not parse the contents of {path} in {repo_slug}: {exc}")
    # The index, not a copy of its rule: the file goes into a scratch tree at
    # its own path, beside every other YAML the repository holds under the
    # seeded cluster's tree, and collect.py's workload_declarations says
    # whether it keys the Deployment there once (dict documents, the Config
    # Connector skip, and the one-file-per-object rule declaration_for
    # enforces). A collector that cannot load here is a machine fault, unread
    # as the note check's parser is; a raise on the file is the file's.
    try:
        collect = _load_collect()
    except Exception as exc:
        return CheckResult(
            name,
            True,
            "Not checked",
            warnings=[Unread(f"Not checked: could not load the audit's collector to index {path}: {type(exc).__name__}: {exc}")],
            read=False,
        )
    state, siblings = _gitops_cluster_tree_yaml(repo_slug, path)
    if state == GITHUB_PATH_UNREAD:
        return unread(f"the repository tree under {GITOPS_WORKLOAD_MANIFEST_TREE}/", siblings)
    if state != GITHUB_PATH_PRESENT:
        return failed(f"the repository tree under {GITOPS_WORKLOAD_MANIFEST_TREE}/", siblings)
    try:
        problem = _workload_manifest_problem(body, collect, siblings)
    except OSError as exc:
        return CheckResult(name, True, "Not checked", warnings=[Unread(f"Not checked: {path} (no writable temporary directory to hand it to the audit's index): {type(exc).__name__}: {exc}")], read=False)
    if problem.startswith(DUPLICATE_DECLARATION_PREFIX):
        # The seeded file is right; another file under the tree declares the
        # same object, and the index resolves neither. Replacing the seed
        # changes nothing: the other file has to go.
        return CheckResult(
            name,
            False,
            f"{repo_slug} declares Deployment/checkout-gateway in seeded-reliability more than once under "
            f"{GITOPS_WORKLOAD_MANIFEST_TREE}/ ({problem}), so the audit's index resolves none of them and {cases} fail on this "
            f"project. Remove every declaration but {path}.",
        )
    if problem.startswith(SIBLING_RAISE_PREFIX):
        # The seed is right; another YAML under the tree makes the index
        # raise, and the audit's clone would hit the same file. Replacing
        # the seed changes nothing: that file has to be found and fixed.
        return CheckResult(
            name,
            False,
            f"{repo_slug} carries {path}, which the audit's index keys on its own, but {problem}, so the audit's "
            f"index fails over this cluster's tree and {cases} fail on this project. Find the YAML under "
            f"{GITOPS_WORKLOAD_MANIFEST_TREE}/ that PyYAML's safe loader rejects and fix or remove it; the seed stands.",
        )
    if problem:
        return CheckResult(
            name,
            False,
            f"{repo_slug} carries {path} but the audit's index does not key Deployment/checkout-gateway in seeded-reliability from it "
            f"({problem}), so {cases} fail on this project. "
            f"Replace it: {gitops_manifest_seed_command(repo_slug, sha)}",
        )
    return CheckResult(name, True, f"{repo_slug} declares Deployment/checkout-gateway at {path}, where the audit's index keys it")


GITLAB_VERIFY_TOKEN_ENV = "GITLAB_VERIFY_TOKEN"
_GITLAB_TOKEN_CACHE: dict = {}


def _load_gitlab_forge():
    """hack/ci_gitlab_forge.py as a module: the GitLab reads and the seed, host and retries included.

    It imports its sibling ci_reset_audit_ledgers by name, so hack/ joins
    sys.path for the load, the way the sweep runs it.
    """
    import importlib.util

    hack = str(_GITLAB_FORGE.parent)
    if hack not in sys.path:
        sys.path.append(hack)
    spec = importlib.util.spec_from_file_location(_GITLAB_FORGE_MODULE_NAME, _GITLAB_FORGE)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {_GITLAB_FORGE}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    getattr(module, "repository_file")
    return module


def _load_gitlab_sweep():
    """hack/ci_sweep_agent_pulls.py as a module, for its Secret Manager read of the pool's GitLab tokens."""
    import importlib.util

    hack = str(_GITLAB_SWEEP.parent)
    if hack not in sys.path:
        sys.path.append(hack)
    spec = importlib.util.spec_from_file_location(_GITLAB_SWEEP_MODULE_NAME, _GITLAB_SWEEP)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {_GITLAB_SWEEP}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    getattr(module, "gitlab_secret")
    return module


def _gitlab_read_token() -> tuple[str, str]:
    """(token, where it came from) for the GitLab reads, or ("", why there is none).

    GITLAB_VERIFY_TOKEN first (a developer's own), else the pool's ledger
    token read as the sweep reads it (`gitlab_secret`: one printable line
    from Secret Manager, anything else refused); a machine that can read
    neither leaves the check unread. Nothing here raises: a missing gcloud
    or a refused read is the reason returned, not a traceback.
    """
    if "token" in _GITLAB_TOKEN_CACHE:
        return _GITLAB_TOKEN_CACHE["token"]
    token = os.environ.get(GITLAB_VERIFY_TOKEN_ENV, "").strip()
    if token and any(ch.isspace() or not ch.isprintable() for ch in token):
        # The same bar as `gitlab_secret`: a value with a line break inside
        # would be refused by http.client with the value in the error text,
        # and that text would reach the console and --report. Not echoed.
        found = ("", f"{GITLAB_VERIFY_TOKEN_ENV} is not one token on one line (a header file with a second line, cut as the recipe cuts it, reads like this); export the bare token")
    elif token:
        found = (token, GITLAB_VERIFY_TOKEN_ENV)
    else:
        try:
            sweep = _load_gitlab_sweep()
            secret = f"{sweep.GITLAB_SECRETS_PROJECT}/{sweep.GITLAB_LEDGER_SECRET}"
            found = (sweep.gitlab_secret(sweep.GITLAB_LEDGER_SECRET), secret)
        except Exception as exc:
            found = ("", f"no token in {GITLAB_VERIFY_TOKEN_ENV}, and the pool's ledger token could not be read from Secret Manager: {type(exc).__name__}: {str(exc)[:200]}")
    _GITLAB_TOKEN_CACHE["token"] = found
    return found


def gitlab_manifest_seed_command(project_id: str, host: str = "gitlab.com") -> str:
    """The `seed-file` call that writes checkout-gateway's declaration to a pool project's GitLab project, with the group Owner's token."""
    return (
        f"printf '%s\\n' '{GITOPS_WORKLOAD_MANIFEST_CONTENT}' | GITLAB_SEED_TOKEN=<the gke-agentic Owner's token> "
        f"python3 hack/ci_gitlab_forge.py seed-file --project-id {project_id} --path {GITOPS_WORKLOAD_MANIFEST_PATH} "
        f"--message \"{GITOPS_WORKLOAD_MANIFEST_MESSAGE}\" --content-file - --host {host}"
    )


def check_gitlab_workload_manifest(project_id: str) -> CheckResult:
    """Verify the pool project's GitLab project declares checkout-gateway where the remediation cases expect it.

    The GitLab lane runs the same cases against `gke-agentic/<project>-infra`
    on gitlab.com (docs/ci-pool-projects.md 5.6), so the same file has to be
    there; the verdicts are check_gitops_workload_manifest's, read through
    hack/ci_gitlab_forge.py instead of `gh`. A project the token cannot see
    fails as the GitHub check's 404 does, naming both readings.
    """
    name = CHECK_DISPLAY_NAMES[CHECK_GITLAB_WORKLOAD_MANIFEST]
    path = GITOPS_WORKLOAD_MANIFEST_PATH
    cases = " and ".join(GITOPS_WORKLOAD_MANIFEST_CASES)

    def unread(what: str, reason: str) -> CheckResult:
        return CheckResult(name, True, "Not checked", warnings=[Unread(f"Not checked: {what}: {reason}")], read=False)

    token, source = _gitlab_read_token()
    if not token:
        return unread("the GitLab project", source)
    try:
        gitlab = _load_gitlab_forge()
        collect = _load_collect()
    except Exception as exc:
        return unread("the GitLab project (a module this check runs did not load)", f"{type(exc).__name__}: {exc}")
    project_path = f"{gitlab.GROUP}/{project_id}{gitlab.PROJECT_SUFFIX}"
    host = gitlab.DEFAULT_HOST
    import urllib.error as _urlerr

    # The run's deadline, honoured as every other command honours it: the
    # helper's calls are not run_cmd or _net_timeout, so its per-call
    # timeout is cut to the time left here (the module is this check's own
    # load), and a run already out of time starts no read.
    if _RUN_DEADLINE is not None:
        left = _RUN_DEADLINE - time.monotonic()
        if left <= 0:
            return unread(f"{host}/{project_path}", "the run's deadline passed before this check read anything")
        gitlab.REQUEST_TIMEOUT_SECONDS = _net_timeout(gitlab.REQUEST_TIMEOUT_SECONDS)

    try:
        _, branch = gitlab.project_view(project_path, token, host=host)
        state, body = gitlab.repository_file(project_path, path, token, host=host, ref=branch)
        if state == gitlab.FILE_ABSENT:
            return CheckResult(
                name,
                False,
                f"{host}/{project_path} has no {path} on {branch}, or the token from {source} cannot read the project. "
                f"If the project is readable, {cases} find no manifest to propose a budget beside and fail on this project "
                f"on the GitLab lane until it is seeded: {gitlab_manifest_seed_command(project_id, host)}",
            )
        prefix = GITOPS_WORKLOAD_MANIFEST_TREE
        wanted = [
            p for p in gitlab.repository_blobs(project_path, prefix, token, host=host, ref=branch)
            if p.endswith(GITOPS_YAML_SUFFIXES) and p != path
        ]
        if len(wanted) > GITOPS_WORKLOAD_MANIFEST_SIBLING_CAP:
            return unread(f"the tree of {host}/{project_path} under {prefix}/", f"{len(wanted)} YAML files, over the {GITOPS_WORKLOAD_MANIFEST_SIBLING_CAP} this check reads")
        siblings: dict = {}
        for sibling in wanted:
            sib_state, text = gitlab.repository_file(project_path, sibling, token, host=host, ref=branch)
            if sib_state == gitlab.FILE_PRESENT:
                siblings[sibling] = text
    except _urlerr.HTTPError as exc:
        if exc.code == 404:
            return CheckResult(
                name,
                False,
                f"{host}/{project_path} does not exist, or the token from {source} cannot see it (GitLab answers 404 to both). "
                f"The GitLab lane leases this project and dies at its reset without it; onboard it as docs/ci-pool-projects.md 5.6 says, "
                f"seed included: {gitlab_manifest_seed_command(project_id, host)}",
            )
        if exc.code == 401:
            return unread(f"{host}/{project_path}", f"the token from {source} no longer authenticates (HTTP 401)")
        return unread(f"{host}/{project_path}", f"HTTP {exc.code} from {host}")
    except Exception as exc:
        return unread(f"{host}/{project_path}", f"{type(exc).__name__}: {exc}")
    try:
        problem = _workload_manifest_problem(body, collect, siblings)
    except OSError as exc:
        return unread(path, f"no writable temporary directory to hand it to the audit's index: {type(exc).__name__}: {exc}")
    if problem.startswith(DUPLICATE_DECLARATION_PREFIX):
        return CheckResult(
            name,
            False,
            f"{host}/{project_path} declares Deployment/checkout-gateway in seeded-reliability more than once under "
            f"{prefix}/ ({problem}), so the audit's index resolves none of them and {cases} fail on this project on the "
            f"GitLab lane. Remove every declaration but {path}.",
        )
    if problem.startswith(SIBLING_RAISE_PREFIX):
        return CheckResult(
            name,
            False,
            f"{host}/{project_path} carries {path}, which the audit's index keys on its own, but {problem}, so the audit's "
            f"index fails over this cluster's tree and {cases} fail on this project on the GitLab lane. Find the YAML under "
            f"{prefix}/ that PyYAML's safe loader rejects and fix or remove it; the seed stands.",
        )
    if problem:
        return CheckResult(
            name,
            False,
            f"{host}/{project_path} carries {path} but the audit's index does not key Deployment/checkout-gateway in "
            f"seeded-reliability from it ({problem}), so {cases} fail on this project on the GitLab lane. Replace it with "
            f"the seed's content (the files API's PUT, or delete it and run: {gitlab_manifest_seed_command(project_id, host)})",
        )
    return CheckResult(name, True, f"{host}/{project_path} declares Deployment/checkout-gateway at {path} on {branch}, where the audit's index keys it")


def _load_collect():
    """The fleet-audit collector as a module, with the index this check queries.

    collect.py appends its own directory to sys.path for `fleet_scope_args`
    at import, so loading it by path is enough; PyYAML is imported here as
    the index imports it lazily, so a machine without it fails at one place.
    """
    import importlib.util

    import yaml  # noqa: F401  (workload_declarations' dependency, proven present here)

    spec = importlib.util.spec_from_file_location(_COLLECT_MODULE_NAME, _COLLECT)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {_COLLECT}")
    module = importlib.util.module_from_spec(spec)
    with contextlib.redirect_stderr(io.StringIO()):
        spec.loader.exec_module(module)
    getattr(module, "workload_declarations")
    return module


def _gitops_cluster_tree_yaml(repo_slug: str, seeded_path: str) -> tuple[str, dict[str, str] | str]:
    """(GITHUB_PATH_*, {path: body} for every other YAML under the seeded cluster's tree, or the reason).

    One listing of the repository's tree, then one raw read per sibling. A
    sibling that cannot be read makes the whole answer unread or failed as
    that read was: the index's one-file rule cannot be judged without it.
    """
    rc, out, err = run_cmd(["gh", "api", f"repos/{repo_slug}/git/trees/HEAD?recursive=1"])
    if rc != 0:
        reason = _unread_reason(err or "")
        if reason is not None or _GH_TRANSPORT_LINE.search(err or ""):
            return GITHUB_PATH_UNREAD, reason or (err or "").strip()
        return GITHUB_PATH_FAILED, (err or "").strip()
    try:
        listing = _load_json(out)
        entries = listing.get("tree") or []
    except Exception as exc:
        return GITHUB_PATH_FAILED, f"could not parse the tree listing: {exc}"
    if listing.get("truncated"):
        # The API cut the listing; the entries under the tree may be the
        # ones missing, so the one-file rule cannot be judged from it.
        return GITHUB_PATH_UNREAD, "the tree listing is truncated by the API, so the one-file rule cannot be judged"
    prefix = GITOPS_WORKLOAD_MANIFEST_TREE + "/"
    wanted = sorted(
        str(e.get("path"))
        for e in entries
        if isinstance(e, dict) and e.get("type") == "blob" and str(e.get("path") or "").startswith(prefix)
        and str(e.get("path") or "").endswith(GITOPS_YAML_SUFFIXES) and e.get("path") != seeded_path
    )
    if len(wanted) > GITOPS_WORKLOAD_MANIFEST_SIBLING_CAP:
        return GITHUB_PATH_UNREAD, f"{len(wanted)} YAML files under {prefix}, over the {GITOPS_WORKLOAD_MANIFEST_SIBLING_CAP} this check reads"
    siblings: dict[str, str] = {}
    for sibling in wanted:
        state, text = _gitops_path_state(repo_slug, sibling, raw=True)
        if state == GITHUB_PATH_ABSENT:
            # Gone between the listing and the read: the index would not see it either.
            continue
        if state == GITHUB_PATH_UNDECODABLE:
            # The index reads it with replacement characters and keys what
            # parses; this reader cannot, so the rule is unjudged, not failed.
            return GITHUB_PATH_UNREAD, f"{sibling}: {text}"
        if state != GITHUB_PATH_PRESENT:
            return (GITHUB_PATH_UNREAD if state == GITHUB_PATH_UNREAD else GITHUB_PATH_FAILED), f"{sibling}: {text or state}"
        siblings[sibling] = text
    return GITHUB_PATH_PRESENT, siblings


def _workload_manifest_problem(body: str, collect, siblings: dict[str, str] | None = None) -> str:
    """Why the audit's index would not key GITOPS_WORKLOAD_MANIFEST_KEY from `body` at its path, once, or "" when it does.

    `siblings` are the repository's other YAML files under the seeded
    cluster's tree, written beside the body so the index's one-file-per-object
    rule is judged as the audit judges it. Raises OSError when the scratch
    tree cannot be written. A raise from the index itself (PyYAML's safe
    constructors raise KeyError, AttributeError or ValueError on a tagged
    scalar, outside the YAMLError the index catches) is the file's verdict,
    not a traceback.
    """
    def index_of(files: dict[str, str]):
        with tempfile.TemporaryDirectory() as scratch:
            tree = Path(scratch)
            for rel, text in files.items():
                target = tree / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()):
                return collect.workload_declarations(tree)

    try:
        index = index_of({GITOPS_WORKLOAD_MANIFEST_PATH: body, **(siblings or {})})
    except OSError:
        # The scratch tree, not the index: the callers report it unread.
        raise
    except Exception as exc:
        if siblings:
            # PyYAML's message names no file. Index the seed alone to say
            # which side is at fault: a seed that indexes and keys the
            # Deployment makes the raise a sibling's, and a replace of the
            # seed would change nothing; then each sibling alone, to name it.
            try:
                alone = index_of({GITOPS_WORKLOAD_MANIFEST_PATH: body})
            except OSError:
                raise
            except Exception:
                alone = None
            if alone is not None:
                raiser = ""
                for rel, text in siblings.items():
                    try:
                        index_of({rel: text})
                    except OSError:
                        raise
                    except Exception:
                        raiser = rel
                        break
                named = f" {raiser}" if raiser else ""
                if alone.get(GITOPS_WORKLOAD_MANIFEST_KEY):
                    return f"{SIBLING_RAISE_PREFIX}{type(exc).__name__}: {exc}){named}; the seed alone indexes and keys it"
                # The seed is at fault for not keying the Deployment, and a
                # sibling is at fault for the raise: the replace is right,
                # and the sibling is named so the next run does not stop there.
                return (
                    "no document in it is keyed as " + "/".join(GITOPS_WORKLOAD_MANIFEST_KEY)
                    + f"; beside it{named} makes the index raise ({type(exc).__name__}: {exc}), which the replace does not cure"
                )
        return f"the index raises on it ({type(exc).__name__}: {exc})"
    paths = index.get(GITOPS_WORKLOAD_MANIFEST_KEY)
    if not paths:
        return "no document in it is keyed as " + "/".join(GITOPS_WORKLOAD_MANIFEST_KEY)
    if len(paths) > 1:
        return DUPLICATE_DECLARATION_PREFIX + ", ".join(sorted(paths)) + ")"
    return ""


def _forge_repair(project_id: str, location: str) -> str:
    """The provisioning commands for every forge piece, as docs 5.8 prints them."""
    lines = [
        f"gcloud dns managed-zones create {FORGE_DNS_ZONE} --dns-name={FORGE_DNS_NAME} --visibility=private --networks={FORGE_NETWORK} --project={project_id}",
    ]
    for row, host in FORGE_ROW_HOSTS.items():
        address = FORGE_ADDRESS_TEMPLATE.format(row=row)
        lines.append(f"gcloud compute addresses create {address} --region={location} --subnet={FORGE_NETWORK} --purpose=GCE_ENDPOINT --project={project_id}")
        lines.append(
            f"gcloud dns record-sets create {host}. --zone={FORGE_DNS_ZONE} --type=A --ttl={FORGE_RECORD_TTL} --project={project_id} "
            f"--rrdatas=\"$(gcloud compute addresses describe {address} --region={location} --project={project_id} --format='value(address)')\""
        )
    lines.append(
        f"gcloud compute firewall-rules create {FORGE_FIREWALL_RULE} --network={FORGE_NETWORK} --direction=INGRESS --allow={FORGE_FIREWALL_ALLOWED} "
        f"--source-ranges={FORGE_FIREWALL_SOURCE_RANGES} --target-tags={FORGE_NETWORK_TAG} --project={project_id}"
    )
    lines.append(
        f"gcloud compute firewall-rules create {FORGE_DENY_RULE} --network={FORGE_NETWORK} --direction=INGRESS --action=DENY --rules={FORGE_DENY_RULES} "
        f"--priority={FORGE_DENY_PRIORITY} --source-ranges={FORGE_DENY_SOURCE_RANGES} --target-tags={FORGE_NETWORK_TAG} --project={project_id}"
    )
    lines.append(f"gcloud iam service-accounts create {FORGE_VM_SA_ID} --display-name='kube-agents forge VM' --project={project_id}")
    for role in sorted(FORGE_VM_SA_ROLES):
        lines.append(_project_binding(project_id, f"serviceAccount:{FORGE_VM_SA_ID}@{project_id}.iam.gserviceaccount.com", role))
    return "\n".join(lines) + "\n(docs/ci-pool-projects.md 5.8; a create on a piece already there fails with ALREADY_EXISTS and is the skip; a record that points elsewhere takes `gcloud dns record-sets update` with the same flags; a zone of another name, visibility or network is deleted first (`gcloud dns managed-zones delete`), a firewall rule of another shape likewise (`gcloud compute firewall-rules delete`); the bindings are idempotent, and a role the VM identity holds beyond the registry read is removed by hand)"


def check_forge_pieces(project_id: str, location: str = "us-central1") -> CheckResult:
    """The once-per-project pieces hack/ci-forge.sh reads for a self-managed forge:
    the private zone, one reserved address and one A record per row, the 443
    firewall rule, and the VM identity with its registry read. Nothing here is
    a leased public-lane run's; a missing piece refuses only the self-managed
    lanes, which say so by name.
    """
    name = CHECK_DISPLAY_NAMES[CHECK_FORGE_PIECES]
    details: List[str] = []
    warnings: List[str] = []
    findings: List[Finding] = []
    passed = True
    read_any = False
    repair = _forge_repair(project_id, location)

    def read(cmd: List[str], what: str) -> Tuple[Optional[str], bool]:
        """(stdout, read): stdout "" when the resource is absent; read False when the command could not tell."""
        nonlocal read_any
        rc, out, err = run_cmd(cmd)
        if rc == 0:
            read_any = True
            return out.strip(), True
        if _record_unreadable(err, f"{what} absent: {err.strip()}", f"Could not read {what} in {project_id}", details, warnings):
            return None, False
        read_any = True
        return "", True

    def missing(finding_id: str, observed: str) -> None:
        nonlocal passed
        passed = False
        _drift(details, findings, finding_id, observed, repair)

    zone, ok = read(
        ["gcloud", "dns", "managed-zones", "describe", FORGE_DNS_ZONE, f"--project={project_id}", "--format=value(dnsName,visibility,privateVisibilityConfig.networks[0].networkUrl.basename())"],
        f"the private zone {FORGE_DNS_ZONE}",
    )
    expected_zone = [FORGE_DNS_NAME, "private", FORGE_NETWORK]
    zone_checked = ok
    addresses_checked = records_checked = True
    if ok and not zone:
        missing(FINDING_FORGE_ZONE_MISSING, f"The private zone {FORGE_DNS_ZONE} ({FORGE_DNS_NAME}) is missing in {project_id}, so no self-managed forge host resolves from the host cluster")
    elif ok and zone.split("\t") != expected_zone:
        missing(FINDING_FORGE_ZONE_MISMATCH, f"Zone {FORGE_DNS_ZONE} in {project_id} is {zone!r}, not {FORGE_DNS_NAME} private on {FORGE_NETWORK}; the forge records cannot live in it, and a create by name skips it: delete the zone and run the provisioning commands")
    elif ok:
        details.append(f"✓ Private zone {FORGE_DNS_ZONE}: {zone}")
    for row, host in FORGE_ROW_HOSTS.items():
        address = FORGE_ADDRESS_TEMPLATE.format(row=row)
        ip, ok_ip = read(["gcloud", "compute", "addresses", "describe", address, f"--region={location}", f"--project={project_id}", "--format=value(address)"], f"the reserved address {address}")
        addresses_checked = addresses_checked and ok_ip
        if ok_ip and not ip:
            missing(FINDING_FORGE_ADDRESS_MISSING.format(row=row), f"The reserved address {address} is missing in {project_id} ({location}); the {row} forge VM has no address to take")
        record, ok_rr = read(["gcloud", "dns", "record-sets", "describe", f"{host}.", f"--zone={FORGE_DNS_ZONE}", "--type=A", f"--project={project_id}", "--format=value(rrdatas[0])"], f"the A record {host}.")
        records_checked = records_checked and ok_rr
        if ok_rr and not record:
            missing(FINDING_FORGE_RECORD_MISSING.format(host=host), f"The A record {host}. is missing from zone {FORGE_DNS_ZONE} in {project_id}")
        elif ok_rr and ok_ip and ip and record != ip:
            missing(FINDING_FORGE_RECORD_MISMATCH.format(host=host), f"{host}. resolves to {record} in zone {FORGE_DNS_ZONE}, but the reserved address {address} is {ip}; the forge VM takes the address, so the record must point at it")
        elif ok_rr and ok_ip and ip:
            details.append(f"✓ {host} -> {ip} ({address})")
    rule, ok = read(
        ["gcloud", "compute", "firewall-rules", "describe", FORGE_FIREWALL_RULE, f"--project={project_id}", "--format=value(sourceRanges.list(),targetTags.list(),allowed[].map().firewall_rule().list())"],
        f"the firewall rule {FORGE_FIREWALL_RULE}",
    )
    firewall_checked = ok
    expected_rule = [FORGE_FIREWALL_SOURCE_RANGES, FORGE_NETWORK_TAG, FORGE_FIREWALL_ALLOWED]
    if ok and not rule:
        missing(FINDING_FORGE_FIREWALL_MISSING, f"The firewall rule {FORGE_FIREWALL_RULE} is missing in {project_id}; the host cluster's pods could not reach a forge VM on 443")
    elif ok and rule.split("\t") != expected_rule:
        missing(FINDING_FORGE_FIREWALL_MISMATCH, f"Firewall rule {FORGE_FIREWALL_RULE} in {project_id} is {rule!r}, not {FORGE_FIREWALL_ALLOWED} from {FORGE_FIREWALL_SOURCE_RANGES} to tag {FORGE_NETWORK_TAG}; delete it and run the provisioning commands")
    elif ok:
        details.append(f"✓ Firewall rule {FORGE_FIREWALL_RULE}: {FORGE_FIREWALL_ALLOWED} from {FORGE_FIREWALL_SOURCE_RANGES} to tag {FORGE_NETWORK_TAG}")
    deny, ok = read(
        ["gcloud", "compute", "firewall-rules", "describe", FORGE_DENY_RULE, f"--project={project_id}", "--format=value(direction,priority,sourceRanges.list(),targetTags.list(),denied[].map().firewall_rule().list())"],
        f"the deny rule {FORGE_DENY_RULE}",
    )
    deny_checked = ok
    expected_deny = ["INGRESS", str(FORGE_DENY_PRIORITY), FORGE_DENY_SOURCE_RANGES, FORGE_NETWORK_TAG, FORGE_DENY_RULES]
    if ok and not deny:
        missing(FINDING_FORGE_DENY_MISSING, f"The deny rule {FORGE_DENY_RULE} is missing in {project_id}; a forge VM's external address would answer the default network's stock rules (ssh from anywhere)")
    elif ok and deny.split("\t") != expected_deny:
        missing(FINDING_FORGE_DENY_MISMATCH, f"Deny rule {FORGE_DENY_RULE} in {project_id} is {deny!r}, not INGRESS priority {FORGE_DENY_PRIORITY} denying {FORGE_DENY_RULES} from {FORGE_DENY_SOURCE_RANGES} to tag {FORGE_NETWORK_TAG}; delete it and run the provisioning commands")
    elif ok:
        details.append(f"✓ Deny rule {FORGE_DENY_RULE}: everything else to tag {FORGE_NETWORK_TAG} at priority {FORGE_DENY_PRIORITY}")
    sa_email = f"{FORGE_VM_SA_ID}@{project_id}.iam.gserviceaccount.com"
    sa, ok = read(["gcloud", "iam", "service-accounts", "describe", sa_email, f"--project={project_id}", "--format=value(email)"], f"the VM identity {sa_email}")
    identity_checked = ok
    if ok and not sa:
        missing(FINDING_FORGE_VM_SA_MISSING, f"The VM identity {sa_email} is missing; a forge VM could not pull its image from the project's registry")
    elif ok:
        roles, ok_roles = read(
            ["gcloud", "projects", "get-iam-policy", project_id, "--flatten=bindings[].members", f"--filter=bindings.members:serviceAccount:{sa_email}", "--format=value(bindings.role)"],
            f"the roles of {sa_email}",
        )
        identity_checked = ok_roles
        if ok_roles:
            held = set(roles.split()) if roles else set()
            for role in sorted(FORGE_VM_SA_ROLES - held):
                missing(FINDING_FORGE_VM_SA_ROLE_MISSING.format(role=role), f"The VM identity {sa_email} lacks {role} on {project_id}; the forge VM could not pull its image")
            extra = sorted(held - FORGE_VM_SA_ROLES)
            if extra:
                missing(FINDING_FORGE_VM_SA_ROLE_EXTRA, f"The VM identity {sa_email} also holds {', '.join(extra)} on {project_id}; the forge VM runs with the cloud-platform scope, so every role it holds is usable from it")
            elif FORGE_VM_SA_ROLES <= held:
                details.append(f"✓ VM identity {sa_email} holds {', '.join(sorted(FORGE_VM_SA_ROLES))} and nothing else")
    if not read_any:
        return CheckResult(name, True, "Not checked", details, warnings, findings, read=False)
    # The summary must not assert an item a warning above retracts: with the
    # DNS API disabled the zone and record reads are refused while the compute
    # and IAM reads go ahead.
    partial = _partial_summary(
        [
            ("the private zone", zone_checked),
            ("the reserved addresses", addresses_checked),
            ("the A records", records_checked),
            ("the firewall rule", firewall_checked),
            ("the deny rule", deny_checked),
            ("the VM identity and its role", identity_checked),
        ]
    )
    if not passed:
        message = f"{len(findings)} forge piece(s) missing or wrong (docs/ci-pool-projects.md 5.8)"
    elif partial:
        message = partial
    else:
        message = "Zone, addresses, records, firewall and deny rules and VM identity present"
    return CheckResult(name, passed, message, details, warnings, findings, read=True)


def check_github_repo_and_app(
    project_id: str, app_id: int, repo_membership_confirmed: bool = False
) -> CheckResult:
    """Verify the GitOps repository exists, is private, and is in the App's installation.

    repo_membership_confirmed records that a human has read the installation's
    repository list on github.com. The script cannot read that list itself, so
    without it the membership item stays unverified and the run cannot go green.
    """
    details = []
    warnings: List[str] = []
    passed = True
    attested = False
    repo_slug = _gitops_repo_slug(project_id)

    # Deliberately not routed through _record_unreadable. GitHub answers 404 for
    # a repository that does not exist and 404 for one the token cannot see, so
    # treating the second as unverified would make this check unable to report
    # the first -- and a GitOps repository that was never created is exactly the
    # onboarding gap it exists to catch. The message names both readings instead.
    rc, out, err = run_cmd(
        ["gh", "repo", "view", repo_slug, "--json", "isPrivate,name,defaultBranchRef"]
    )
    if rc != 0:
        passed = False
        details.append(f"Repository {repo_slug} not found or inaccessible: {err.strip()}")
    else:
        try:
            repo_info = _load_json(out)
            if not repo_info.get("isPrivate"):
                passed = False
                details.append(f"Repository {repo_slug} is not private")
            # `defaultBranchRef` is null until the repository has a commit. The
            # broker resolves its base branch from it, so an empty repository
            # fails every remediation repetition on the project.
            if repo_info.get("defaultBranchRef") is None:
                passed = False
                details.append(
                    f"Repository {repo_slug} has no commits on any branch, so the broker "
                    f"cannot open a remediation branch in it. Seed it: {gitops_seed_command(repo_slug)}"
                )
        except Exception as exc:
            passed = False
            details.append(f"Failed parsing gh repo view: {exc}")

    rc, out, err = run_cmd([
        "gh", "api", "--paginate", "/orgs/gke-agentic/installations",
        "--jq", f".installations[] | select(.app_id=={app_id}) | {{id, repository_selection}}",
    ])
    # An org with no installations answers 200 with an empty list, so rc == 0
    # and no output really is "the App is not installed" and stays a failure.
    # A non-zero exit is something else: GET /orgs/{org}/installations needs the
    # `admin:org` scope and answers 404 -- not 403 -- to a token without it, so
    # the failure this call site cannot distinguish is a scope gap, and calling
    # it an uninstalled App names a correctly configured org as the defect.
    if rc != 0 and (_unread_reason(err) or _GITHUB_NOT_FOUND.search(err or "")):
        warnings.append(Unread(
            f"Could not list org gke-agentic's App installations with this token, so App {app_id}'s "
            "installation was not checked. That endpoint needs the `admin:org` scope and answers 404 "
            "without it. Re-run with a token carrying that scope, or confirm the installation at "
            "https://github.com/organizations/gke-agentic/settings/installations"
        ))
    elif rc != 0 or not out.strip():
        passed = False
        details.append(f"GitHub App {app_id} installation not found on org gke-agentic")
    else:
        try:
            inst = _load_json(out)
            if inst.get("repository_selection") != "selected":
                passed = False
                details.append(
                    f"GitHub App {app_id} repository_selection must be 'selected' "
                    f"(got {inst.get('repository_selection')})"
                )

            # The installation existing says nothing about THIS project's
            # repository being in it -- app_id and repository_selection are
            # properties of the installation and read the same for every
            # project. kube-agents-evals-3 had its repository created on
            # 2026-08-21 and added to the installation on 2026-08-23; for those
            # two days a check that stopped here reported success on precisely
            # what was missing.
            #
            # Listing an installation's selected repositories needs a token
            # authorized to the App itself -- an installation access token, or a
            # user-to-server token of App 4675512. An operator PAT is neither,
            # and no OAuth scope converts it into one (GitHub answers 403 and
            # misreports the cause as a missing `user` scope). We also cannot
            # mint an installation token here: the App private key is imported
            # directly into KMS and never leaves it.
            #
            # So report this as unverified rather than failed. Refusing to
            # onboard a project because of a limit in our own credentials would
            # be a false negative, and the operator can confirm it in one click.
            inst_id = inst.get("id")
            rc, out, err = run_cmd([
                "gh", "api", "--paginate",
                f"/user/installations/{inst_id}/repositories",
                "--jq", ".repositories[].full_name",
            ])
            if rc != 0 and repo_membership_confirmed:
                # Recorded as attested, not as checked. The distinction is the
                # point: the summary line has to keep saying which of the two it
                # was, or the flag becomes a way to silence the check.
                attested = True
            elif rc != 0:
                warnings.append(Unread(
                    f"Could not read installation {inst_id}'s repository list with this token "
                    "(expected: needs a token authorized to the App). "
                    f"Open https://github.com/organizations/gke-agentic/settings/installations/{inst_id}, "
                    f"check that {repo_slug} is in the repository list, then re-run with "
                    "--confirmed-repo-in-app-installation"
                ))
            elif repo_slug not in out.split():
                passed = False
                details.append(
                    f"{repo_slug} is not in GitHub App {app_id}'s installation; "
                    "the minter cannot issue a token for it"
                )
        except Exception as exc:
            passed = False
            details.append(f"Failed parsing GitHub App installation: {exc}")

    if not passed:
        message = "GitHub configuration incomplete"
    elif warnings:
        message = f"Repo {repo_slug} (private); installation membership NOT verified"
    elif attested:
        message = f"Repo {repo_slug} (private); membership operator-confirmed, not machine-checked"
    else:
        message = f"Repo {repo_slug} (private) is in App {app_id}'s installation"

    return CheckResult(
        "GitOps Repo & GitHub App Installation",
        passed,
        message,
        details=details,
        warnings=warnings,
    )


def check_gitops_default_branch(project_id: str) -> CheckResult:
    """The GitOps repository defaults to GITOPS_DEFAULT_BRANCH.

    One metadata read. A read that did not happen -- no `gh`, no credential
    (`gh` exits 4 and says so), a token the repository is invisible to (404,
    which GitHub also answers for a repository that does not exist; the
    repo-and-App check is the one that decides absence) -- is not checked,
    with the reason, so the hourly scan says what it could not see instead of
    reporting drift on every private repository its token cannot open.
    """
    name = CHECK_DISPLAY_NAMES[CHECK_GITOPS_DEFAULT_BRANCH]
    repo_slug = _gitops_repo_slug(project_id)
    rc, out, err = run_cmd(["gh", "api", GITOPS_REPO_API_PATH.format(repo=repo_slug), "--jq", ".default_branch"])
    observed = out.strip()
    if rc != 0 or not observed:
        reason = _unread_reason(err) or (err.strip().splitlines() or [NO_OUTPUT_REASON])[-1].strip()[:200]
        return CheckResult(
            name,
            True,
            "Not checked",
            warnings=[Unread(
                f"Could not read {repo_slug}'s default branch (the read needs a GitHub credential in "
                f"{GITOPS_READ_TOKEN_ENV} that the repository is visible to): {reason}"
            )],
            read=False,
        )
    if observed == GITOPS_DEFAULT_BRANCH:
        return CheckResult(name, True, f"{repo_slug} defaults to {GITOPS_DEFAULT_BRANCH}")
    details: List[str] = []
    findings: List[Finding] = []
    _drift(
        details,
        findings,
        FINDING_GITOPS_DEFAULT_BRANCH,
        f"Repository {repo_slug}'s default branch is {observed}, not {GITOPS_DEFAULT_BRANCH}: "
        "submit_suggestion.py prepare starts every remediation workspace from it, so a fix "
        "already on that branch is a no-op and the case fails on a leftover proposal (the "
        "repair changes a field that needs repository admin: run it as an owner of gke-agentic)",
        REPAIR_GITOPS_DEFAULT_BRANCH.format(repo=repo_slug, branch=GITOPS_DEFAULT_BRANCH),
    )
    return CheckResult(name, False, f"{repo_slug} does not default to {GITOPS_DEFAULT_BRANCH}", details=details, findings=findings)


def _read_ledger_app_key(timeout: int = 30, key_holder: str = LEDGER_KEY_SECRET) -> Tuple[Optional[str], str]:
    """A ledger App's PEM, read out of the build cluster. Returns (pem, reason).

    A None pem always carries a reason. Read from the cluster rather than from a
    file the operator supplies: the question is whether the key CI mounts can see
    the repository, and a local copy cannot answer it. key_holder names the App's
    Secret (hack/eval/ledger-reader-apps.txt); the first App's by default.
    """
    context = f"gke_{PROW_BUILD_CLUSTER_PROJECT}_{PROW_BUILD_CLUSTER_ZONE}_{PROW_BUILD_CLUSTER}"
    credentials = (
        f"gcloud container clusters get-credentials {PROW_BUILD_CLUSTER} "
        f"--zone {PROW_BUILD_CLUSTER_ZONE} --project {PROW_BUILD_CLUSTER_PROJECT}"
    )
    rc, _, _ = run_cmd(["kubectl", "version", "--client=true"])
    if rc == 127:
        return None, "kubectl is not on PATH"
    rc, out, err = run_cmd(
        [
            "kubectl", "--context", context,
            "-n", LEDGER_KEY_NAMESPACE,
            "get", "secret", key_holder,
            "-o", f"jsonpath={{.data.{LEDGER_KEY_SECRET_ENTRY.replace('.', chr(92) + '.')}}}",
        ],
        timeout=timeout,
    )
    if rc != 0:
        unread = _unread_reason(err)
        if unread:
            return None, f"the read was refused or did not complete: {unread}"
        if "context" in err and "does not exist" in err:
            return None, f"kubeconfig has no context {context}; run `{credentials}`"
        return None, f"kubectl could not read the secret: {err.strip()[:200]}"
    if not out.strip():
        # The secret exists and the entry does not, which kubectl reports as an
        # empty jsonpath rather than an error.
        return None, (
            f"secret {key_holder} in {LEDGER_KEY_NAMESPACE} has no "
            f"{LEDGER_KEY_SECRET_ENTRY} entry"
        )
    try:
        return base64.b64decode(out.strip()).decode("ascii"), ""
    except (ValueError, UnicodeDecodeError) as exc:
        return None, f"the stored {LEDGER_KEY_SECRET_ENTRY} is not a readable PEM ({exc})"


def _net_timeout(default: float) -> float:
    """An HTTP call's timeout under the run's deadline: its own, cut to the
    time left, never below NET_TIMEOUT_FLOOR_SECONDS."""
    if _RUN_DEADLINE is None:
        return default
    return max(NET_TIMEOUT_FLOOR_SECONDS, min(default, _RUN_DEADLINE - time.monotonic()))


def _mint_ledger_token(
    pem: str, timeout: int = 15, reader: LedgerReader = LEDGER_READERS[0]
) -> Tuple[Optional[str], str, str]:
    """Trade an App key for an installation token. Returns (token, status, message).

    status is one of {"ok", "failed", "unverified"}, and the token is only ever
    returned, never logged: it is a live credential for every repository in the
    installation.

    The token is narrowed to LEDGER_READ_PERMISSIONS, the four reads grading
    pins, whatever the App is granted. reader is the shard's App (ledger_reader_for);
    shard 0's by default.
    """

    def _b64(raw: bytes) -> bytes:
        return base64.urlsafe_b64encode(raw).rstrip(b"=")

    now = int(time.time())
    header = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64(
        json.dumps(
            {
                "iat": now - JWT_BACKDATE_SECONDS,
                "exp": now + JWT_LIFETIME_SECONDS,
                "iss": str(reader.app_id),
            },
            separators=(",", ":"),
        ).encode()
    )
    signing_input = header + b"." + payload

    with tempfile.TemporaryDirectory(prefix="verify-ledger-") as tmpdir:
        key_path = os.path.join(tmpdir, "key.pem")
        in_path = os.path.join(tmpdir, "jwt.in")
        sig_path = os.path.join(tmpdir, "jwt.sig")
        # 0600 inside a 0700 directory. The PEM is the whole credential, and it
        # is on disk only for the length of one openssl call.
        with open(os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as fh:
            fh.write(pem)
        with open(in_path, "wb") as fh:
            fh.write(signing_input)
        rc, _, err = run_cmd([
            "openssl", "dgst", "-sha256", "-sign", key_path, "-out", sig_path, in_path
        ])
        if rc == 127:
            return None, "unverified", "openssl is not on PATH, so no JWT could be signed"
        if rc != 0:
            return None, "failed", (
                f"the key in secret {reader.key_holder} would not sign a JWT: {err.strip()[:200]}"
            )
        with open(sig_path, "rb") as fh:
            signature = fh.read()

    jwt = (signing_input + b"." + _b64(signature)).decode("ascii")
    request = urllib.request.Request(
        GITHUB_INSTALLATION_TOKEN_URL.format(installation=reader.installation_id),
        method="POST",
        headers={
            "Authorization": f"Bearer {jwt}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "kube-agents-verify-ci-pool-project",
        },
        data=json.dumps({"permissions": LEDGER_READ_PERMISSIONS}).encode(),
    )
    try:
        with urllib.request.urlopen(request, timeout=_net_timeout(timeout)) as response:
            body = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return None, "failed", (
                f"GitHub rejected a JWT signed by secret {reader.key_holder} (401). The stored key "
                f"is not App {reader.app_id}'s, which breaks ledger grading on every pool project of its shard"
            )
        if exc.code == 404:
            return None, "failed", (
                f"App {reader.app_id} has no installation {reader.installation_id} (404). It was "
                "uninstalled from gke-agentic, or the id moved; ledger grading is broken on every pool project of its shard"
            )
        if exc.code == 422:
            # The body asked for a permission the installation does not hold.
            # hack/ci-eval-pr.sh's preflight mint sends the same body and exits
            # on this answer, so every run on every pool project would stop.
            wanted = ", ".join(f"{k}: {v}" for k, v in LEDGER_READ_PERMISSIONS.items())
            return None, "failed", (
                f"GitHub refused to mint {wanted} for App {reader.app_id}'s installation "
                f"{reader.installation_id} (422): the installation no longer holds one of them. "
                "hack/ci-eval-pr.sh's preflight mint asks for exactly these and stops the run on "
                "this answer, so ledger grading is broken on every pool project of its shard until an organisation owner "
                "restores the permission (or accepts a pending permission change) on the installation"
            )
        return None, "unverified", (
            f"GitHub answered HTTP {exc.code} ({exc.reason}) instead of minting a token"
        )
    except Exception as exc:  # timeout, DNS, blocked egress, untrusted CA
        remedy = (
            "point SSL_CERT_FILE at a CA bundle (/etc/ssl/cert.pem on macOS) and re-run"
            if "CERTIFICATE_VERIFY_FAILED" in str(exc)
            else "re-run from somewhere with egress to api.github.com"
        )
        return None, "unverified", (
            f"Could not reach api.github.com to mint a token ({type(exc).__name__}: {exc}); {remedy}"
        )

    # The mint response carries the installation's scope, so the containment
    # boundary costs no extra call. `all` would still read this project's issues
    # and pass every check below -- and would also read every other gke-agentic
    # repository, most of which are not pool infrastructure. Only an explicit
    # `all` fails: an absent key is GitHub changing its response, not a flip.
    if body.get("repository_selection") == "all":
        return None, "failed", (
            f"App {reader.app_id}'s installation {reader.installation_id} is "
            "repository_selection: all, so it reads every gke-agentic repository rather than the "
            "pool's. Set it back to `selected` with its shard's -infra repositories listed"
        )

    token = body.get("token")
    if not token:
        return None, "unverified", "GitHub's mint response carried no token"
    return token, "ok", ""


def check_ledger_read_credential(project_id: str, timeout: int = 15) -> CheckResult:
    """Verify the credential the eval runner grades ledgers with can read this repo's issues.

    Every other GitHub check here covers the WRITE half: the minter App that lets
    a run publish its ledger issue. This is the read half, and it is a different
    App with a different key. `ledger_issue_contains`
    (bench/kube_agents_bench/verifiers.py) reads the published issue back from
    the Prow runner, needing `issues: read`; `pull_request_opened` reads a
    remediation pull request the same way, needing `pull_requests: read`. This
    check covers the issues half. Nothing in the project implies it, and
    nothing else here looks at it.

    kube-agents-evals-6 is why this exists. It passed every other check, was
    registered, and redded the first pull request that leased it: the agent filed
    the ledger correctly and the grader got a 404 reading it back
    (gke-labs/kube-agents#994). The provisioning half was verified and the
    grading half was not, and the grading half is the one that failed.

    Deliberately NOT read through `gh`. The operator running this script is an
    org member with broad access, so `gh api` answers 200 for a repository the
    CI credential cannot see -- a pass on precisely the question. Only that
    credential can answer it, so a key this cannot reach is unverified, never a
    pass.
    """
    name = "Ledger Read Credential"
    repo_slug = _gitops_repo_slug(project_id)
    # The App whose installation must hold this repository: the project's
    # shard, which is where hack/ci-eval-pr.sh will mint from on a lease. A
    # repository added to another shard's App reads as a 404 below.
    shard, reader = ledger_reader_for(project_id)
    # Messages count Apps from 1, as the App names and the table's rows do.
    number = shard + 1
    warnings: List[str] = []
    if reader is None:
        # No row for the shard yet: hack/ci-eval-pr.sh reads such a project
        # through the first App with a warning, so that is what is checked,
        # and the warning here says what the rollout still owes.
        warnings.append(
            f"{project_id} is on reader App {number} ({LEDGER_READER_SHARD_SIZE} projects per App, in "
            f"number order) and hack/eval/ledger-reader-apps.txt has {len(LEDGER_READERS)} row(s), so the "
            f"eval reads {repo_slug} through reader App 1 until the row exists. Register App {number} with "
            "the same grants, install it on its ten repositories, mount its key, and append its row -- "
            "see section 5.4 of docs/ci-pool-projects.md"
        )
        shard, reader = 0, LEDGER_READERS[0]
    where = f"App {reader.app_id} (reader App {shard + 1} of {len(LEDGER_READERS)}, by the project's number)"

    pem, reason = _read_ledger_app_key(key_holder=reader.key_holder)
    if pem is None:
        return CheckResult(name, True, "Not checked", warnings=[*warnings, Unread(
            f"Not checked: {reason}, so nothing here says whether the eval runner can read "
            f"{repo_slug}'s issues -- the read that failed on kube-agents-evals-6's first lease. "
            f"The key is secret {reader.key_holder} ({LEDGER_KEY_SECRET_ENTRY}) in namespace "
            f"{LEDGER_KEY_NAMESPACE} on cluster {PROW_BUILD_CLUSTER}"
        )])

    token, status, message = _mint_ledger_token(pem, timeout=timeout, reader=reader)
    if status == "failed":
        return CheckResult(name, False, "Ledger issues not readable", details=[message], warnings=warnings)
    if token is None:
        return CheckResult(name, True, "Not checked", warnings=[*warnings, Unread(
            f"{message}, so the eval runner's access to {repo_slug}'s issues is unknown"
        )])

    request = urllib.request.Request(
        GITHUB_ISSUES_URL.format(repo=repo_slug),
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "kube-agents-verify-ci-pool-project",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=_net_timeout(timeout)) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        # A 403 is two different answers. Rate limiting is a limit of the moment
        # and leaves the question open; anything else is a token that was just
        # minted WITH `issues: read` being refused the repository anyway (a
        # suspended installation, an organisation access setting), which is a
        # real failure and the one a blanket "403 is unverified" would hide.
        if exc.code == 403 and (exc.headers or {}).get("x-ratelimit-remaining") == "0":
            return CheckResult(
                name,
                True,
                "Not checked",
                warnings=[*warnings, Unread(
                    f"GitHub rate-limited the read of {repo_slug}'s issues, so the eval runner's "
                    "access to them was never established. Re-run when the limit resets"
                )],
            )
        if exc.code == 403:
            return CheckResult(name, False, "Ledger issues not readable", warnings=warnings, details=[
                f"{where} reaches {repo_slug} but is refused its issues "
                f"(403 {exc.reason}). The token was just minted with `issues: read`, so this is "
                "not a missing permission: the installation is suspended, or an organisation "
                "IP allow list or SAML setting blocks App tokens from here. App-wide rather than "
                f"anything about {project_id}; clear it and re-run"
            ])
        if exc.code == 404:
            return CheckResult(name, False, "Ledger issues not readable", details=[
                f"{where} cannot see {repo_slug} at all (404). Its installation "
                f"{reader.installation_id} is repository_selection: selected, so add this repository "
                "to it (and, until the Prow job mounts this App's key, keep it on reader App 1's "
                "installation as well, which is where the eval reads it meanwhile); see section 5.4 of "
                "docs/ci-pool-projects.md. (The same 404 covers a repository that does not "
                "exist; the check above settles which.)"
            ], warnings=warnings)
        return CheckResult(name, True, "Not checked", warnings=[*warnings, Unread(
            f"GitHub answered HTTP {exc.code} ({exc.reason}) instead of allowing or refusing the "
            f"read of {repo_slug}'s issues, so the eval runner's access is unknown. Re-run when "
            "it clears"
        )])
    except Exception as exc:  # timeout, DNS, blocked egress, untrusted CA
        remedy = (
            "point SSL_CERT_FILE at a CA bundle (/etc/ssl/cert.pem on macOS) and re-run"
            if "CERTIFICATE_VERIFY_FAILED" in str(exc)
            else "re-run from somewhere with egress to api.github.com"
        )
        return CheckResult(name, True, "Not checked", warnings=[*warnings, Unread(
            f"Could not reach api.github.com to read {repo_slug}'s issues "
            f"({type(exc).__name__}: {exc}), so the eval runner's access is unknown; {remedy}"
        )])

    return CheckResult(name, True, f"{where} can read {repo_slug}'s issues", warnings=warnings)


def check_gemini_api_key(project_id: str) -> CheckResult:
    """The eval nightlies' Gemini Developer API key in this project: one key
    named GEMINI_KEY_DISPLAY_NAME restricted to GEMINI_KEY_API_TARGET alone with
    no client restriction, an enabled latest version of
    GEMINI_KEY_SECRET_NAME, and the runners' accessor
    grant on that secret. Metadata and IAM only: no read here returns the key
    string or the secret's value. Whether GEMINI_KEY_API_TARGET is enabled is
    CHECK_PROJECT_AND_APIS's read (REQUIRED_APIS), not repeated here.
    """
    name = CHECK_DISPLAY_NAMES[CHECK_GEMINI_KEY]
    details: List[str] = []
    warnings: List[str] = []
    findings: List[Finding] = []
    passed = True
    read_any = False
    repair = f"{GEMINI_KEY_SCRIPT} {project_id}"
    # The target's number and why it is unknown, read once, and only when a
    # SERVICE_DISABLED refusal names a project other than project_id.
    number: Optional[Tuple[Optional[str], str]] = None

    def target_number() -> Tuple[Optional[str], str]:
        """(project number, why it is unknown)."""
        nonlocal number
        if number is None:
            rc, out, err = run_cmd(["gcloud", "projects", "describe", project_id, "--format=value(projectNumber)"])
            value = out.strip() if rc == 0 else ""
            why = "" if value else (_unread_reason(err) or (err or "").strip()[:GEMINI_KEY_ERR_EXCERPT] or NO_OUTPUT_REASON)
            number = (value or None, why)
        return number

    def disabled_in_target(err: str) -> Tuple[bool, str]:
        """(the SERVICE_DISABLED refusal names the target alone, why not)."""
        named = {m for pair in GEMINI_KEY_DISABLED_IN.findall(err) for m in pair if m}
        if not named:
            return False, "the refusal names no project"
        others = named - {project_id}
        if not others:
            return True, ""
        value, why = target_number()
        if value is None:
            return False, f"the refusal names project {', '.join(sorted(others))} and {project_id}'s number could not be read ({why})"
        others -= {value}
        if others:
            return False, f"the refusal names project {', '.join(sorted(others))}, not {project_id} ({value})"
        return True, ""

    def read(cmd: List[str], what: str) -> Tuple[Optional[object], bool]:
        """(parsed JSON, read): None with read True when the resource is absent
        (its API disabled in project_id included); read False when the command
        could not tell, a SERVICE_DISABLED that names another project or none
        included."""
        nonlocal read_any
        rc, out, err = run_cmd(cmd)
        if rc != 0:
            if GEMINI_KEY_SERVICE_DISABLED.search(err or ""):
                in_target, why = disabled_in_target(err)
                if not in_target:
                    warnings.append(Unread(f"Could not read {what} in {project_id}: SERVICE_DISABLED, but {why}"))
                    return None, False
                read_any = True
                details.append(f"{what} absent: its API is disabled in {project_id}")
                return None, True
            if _record_unreadable(err, f"{what} absent: {err.strip()[:GEMINI_KEY_ERR_EXCERPT]}", f"Could not read {what} in {project_id}", details, warnings):
                return None, False
            read_any = True
            return None, True
        try:
            parsed = json.loads(out or "null")
        except ValueError as exc:
            warnings.append(Unread(f"Could not read {what} in {project_id}: gcloud printed no JSON ({exc})"))
            return None, False
        read_any = True
        return parsed, True

    def drift(finding_id: str, observed: str, fix: str = repair) -> None:
        nonlocal passed
        passed = False
        _drift(details, findings, finding_id, observed, fix)

    # Unfiltered: gcloud's --filter is not an exact match, so the display name
    # is compared here and a key such as kube-agents-eval-gemini-probe is not taken.
    keys, keys_checked = read(
        ["gcloud", "services", "api-keys", "list", f"--project={project_id}", "--format=json"],
        f"the API key {GEMINI_KEY_DISPLAY_NAME}",
    )
    if keys_checked:
        keys = [key for key in (keys or []) if key.get("displayName") == GEMINI_KEY_DISPLAY_NAME]
        if not keys:
            drift(FINDING_GEMINI_KEY_MISSING, f"No API key named {GEMINI_KEY_DISPLAY_NAME} in {project_id}; the eval nightly has no Gemini Developer API key here")
        if len(keys) > 1:
            warnings.append(
                f"{len(keys)} API keys are named {GEMINI_KEY_DISPLAY_NAME} in {project_id}: "
                f"{', '.join(k.get('name', '?') for k in keys)}. {GEMINI_KEY_SCRIPT} refuses to run until one is left"
            )
        for key in keys:
            key_name = key.get("name", "?")
            restrictions = key.get("restrictions") or {}
            targets = sorted(t.get("service", "") for t in (restrictions.get("apiTargets") or []))
            clients = [field for field in GEMINI_KEY_CLIENT_RESTRICTIONS if field in restrictions]
            set_target = f"gcloud services api-keys update {key_name} --project={project_id} --api-target=service={GEMINI_KEY_API_TARGET}"
            if clients:
                # gcloud refuses --clear-restrictions beside --api-target, so
                # the repair is two commands: clear, then set the API target.
                drift(
                    FINDING_GEMINI_KEY_RESTRICTION,
                    f"API key {key_name} ({GEMINI_KEY_DISPLAY_NAME}) in {project_id} carries client restrictions "
                    f"({', '.join(clients)}), so the agent pod's calls are refused",
                    f"gcloud services api-keys update {key_name} --project={project_id} --clear-restrictions && {set_target}",
                )
            elif targets != [GEMINI_KEY_API_TARGET]:
                drift(
                    FINDING_GEMINI_KEY_RESTRICTION,
                    f"API key {key_name} ({GEMINI_KEY_DISPLAY_NAME}) in {project_id} is restricted to "
                    f"{', '.join(targets) or 'no API at all (unrestricted)'}, not {GEMINI_KEY_API_TARGET} alone",
                    set_target,
                )
            else:
                details.append(f"✓ API key {key_name} restricted to {GEMINI_KEY_API_TARGET}")

    secret = GEMINI_KEY_SECRET_NAME
    versions, versions_checked = read(
        ["gcloud", "secrets", "versions", "list", secret, f"--project={project_id}", "--limit=1", "--format=json"],
        f"the latest version of secret {secret}",
    )
    secret_exists = versions_checked and versions is not None
    if versions_checked:
        latest = (versions or [{}])[0].get("state", "")
        if versions is None:
            drift(FINDING_GEMINI_KEY_SECRET_MISSING, f"Secret {secret} is missing in {project_id}; the eval nightly cannot read its Gemini key")
        elif latest != GEMINI_KEY_VERSION_ENABLED:
            drift(
                FINDING_GEMINI_KEY_SECRET_MISSING,
                f"Secret {secret} in {project_id} has no enabled latest version ({latest or 'no version at all'}); "
                "the eval nightly reads `latest` and gets nothing",
            )
        else:
            details.append(f"✓ Secret {secret} has an enabled latest version")

    grants_checked = False
    if secret_exists or not versions_checked:
        policy, grants_checked = read(
            ["gcloud", "secrets", "get-iam-policy", secret, f"--project={project_id}", "--format=json"],
            f"the IAM policy of secret {secret}",
        )
        if grants_checked and policy is None:
            # A failure that was neither a refusal nor a transient: the
            # policy was not read, so the accessors are not verified.
            grants_checked = False
            warnings.append(Unread(f"Could not read the IAM policy of secret {secret} in {project_id}, so its accessors are unverified"))
        if grants_checked and policy is not None:
            held = {
                member
                for binding in (policy or {}).get("bindings", [])
                if binding.get("role") == GEMINI_KEY_ACCESSOR_ROLE
                for member in binding.get("members", [])
            }
            for member in GEMINI_KEY_SECRET_ACCESSORS:
                if member in held:
                    details.append(f"✓ {member.split(':', 1)[1]} holds {GEMINI_KEY_ACCESSOR_ROLE} on {secret}")
                else:
                    drift(
                        FINDING_GEMINI_KEY_SECRET_ACCESSOR_PREFIX + member,
                        f"{member.split(':', 1)[1]} lacks {GEMINI_KEY_ACCESSOR_ROLE} on secret {secret} in {project_id}; "
                        "a run as it cannot read the Gemini key",
                    )
    else:
        # The secret is absent: its policy has nothing to say, and the
        # missing finding's repair grants the accessors with the secret.
        grants_checked = True

    if not read_any:
        return CheckResult(name, True, "Not checked", details, warnings, findings, read=False)
    partial = _partial_summary(
        [
            ("the API key", keys_checked),
            ("the secret's latest version", versions_checked),
            ("the secret's accessors", grants_checked),
        ]
    )
    if not passed:
        message = f"{len(findings)} Gemini key piece(s) missing or wrong (run {repair})"
    elif partial:
        message = partial
    else:
        message = "Key restricted, secret has an enabled version, runners granted"
    return CheckResult(name, passed, message, details, warnings, findings, read=True)


def check_drift_audit_ingress(project_id: str) -> CheckResult:
    """The drift detector's input in this project: the topic, the runners'
    publish grant on it, the subscription on that topic with the agent's GSA
    holding DRIFT_INGRESS_DETECTOR_ROLES on it, and the enabled Log Router sink
    publishing the project's audit records to the topic with its writer
    holding DRIFT_INGRESS_PUBLISHER_ROLE there (DRIFT_INGRESS_TOPIC and the
    names beside it; DRIFT_INGRESS_FINDINGS says what each piece costs).

    Read with list calls and the two IAM policies, all within
    roles/iam.securityReviewer, so the hourly pool-state scan can run it. Each
    missing piece is its own finding, read whatever else is missing, since a
    partial apply leaves any subset. Pub/Sub disabled in this project is the
    topic and subscription absent (the drift module enables it); any other
    refused read leaves its piece unverified rather than missing.
    """
    name = CHECK_DISPLAY_NAMES[CHECK_DRIFT_INGRESS]
    details: List[str] = []
    warnings: List[str] = []
    findings: List[Finding] = []
    passed = True
    read_any = False
    topic_path = f"projects/{project_id}/topics/{DRIFT_INGRESS_TOPIC}"
    sub_path = f"projects/{project_id}/subscriptions/{DRIFT_INGRESS_SUBSCRIPTION}"
    destination = f"pubsub.googleapis.com/{topic_path}"
    detector = f"serviceAccount:kubeagents-platform-gsa@{project_id}.iam.gserviceaccount.com"
    repair = (
        f"re-apply terraform/examples/full-install against {project_id} with enable_drift_pubsub = true, "
        "carrying its current api_server_key forward (docs/ci-pool-projects.md, section 3)"
    )
    number: Optional[str] = None

    def disabled_here(err: str) -> bool:
        """Whether a SERVICE_DISABLED refusal names this project (by ID or number)."""
        nonlocal number
        named = {m for pair in GEMINI_KEY_DISABLED_IN.findall(err) for m in pair if m}
        if project_id in named:
            return True
        if not named:
            return False
        if number is None:
            rc, out, _ = run_cmd(["gcloud", "projects", "describe", project_id, "--format=value(projectNumber)"])
            number = out.strip() if rc == 0 else ""
        return bool(number) and number in named

    def read(cmd: List[str], what: str, pubsub: bool = False) -> Tuple[Optional[object], bool]:
        """(listed items, read): None with read True when the resources are
        absent because Pub/Sub is disabled in this project; read False when the
        command could not tell. A list call reports an empty project as an
        empty JSON list, so any other failure, or a reply that is not a list,
        leaves its pieces unverified rather than missing."""
        nonlocal read_any
        rc, out, err = run_cmd(cmd)
        if rc != 0:
            if pubsub and GEMINI_KEY_SERVICE_DISABLED.search(err or "") and disabled_here(err or ""):
                read_any = True
                details.append(f"{what} absent: the Pub/Sub API is disabled in {project_id}")
                return None, True
            reason = _unread_reason(err) or (err or "").strip()[:DRIFT_INGRESS_ERR_EXCERPT] or NO_OUTPUT_REASON
            warnings.append(Unread(f"Could not read {what} in {project_id}: {reason}"))
            return None, False
        try:
            parsed = json.loads(out or "null")
        except ValueError as exc:
            warnings.append(Unread(f"Could not read {what} in {project_id}: gcloud printed no JSON ({exc})"))
            return None, False
        if not isinstance(parsed, list):
            warnings.append(Unread(f"Could not read {what} in {project_id}: gcloud printed no list"))
            return None, False
        read_any = True
        return parsed, True

    def drift(finding_id: str, observed: str) -> None:
        nonlocal passed
        passed = False
        _drift(details, findings, finding_id, observed, repair)

    def read_policy(cmd: List[str], what: str) -> Tuple[Optional[dict], bool]:
        """(policy, read) for a resource the list just showed. Unlike a list,
        a failed or empty answer here is not absence: the resource exists, so
        anything but a JSON object is the grants unverified."""
        rc, out, err = run_cmd(cmd)
        if rc != 0:
            reason = _unread_reason(err) or (err or "").strip()[:DRIFT_INGRESS_ERR_EXCERPT] or NO_OUTPUT_REASON
            warnings.append(Unread(f"Could not read {what} in {project_id}: {reason}"))
            return None, False
        try:
            parsed = json.loads(out or "null")
        except ValueError as exc:
            warnings.append(Unread(f"Could not read {what} in {project_id}: gcloud printed no JSON ({exc})"))
            return None, False
        if not isinstance(parsed, dict):
            warnings.append(Unread(f"Could not read {what} in {project_id}: gcloud printed no policy"))
            return None, False
        return parsed, True

    def members_of(policy: object, role: str) -> set:
        return {
            member
            for binding in ((policy or {}).get("bindings") or [] if isinstance(policy, dict) else [])
            if isinstance(binding, dict) and binding.get("role") == role
            for member in (binding.get("members") or [])
        }

    topics, topics_checked = read(["gcloud", "pubsub", "topics", "list", f"--project={project_id}", "--format=json"], "the Pub/Sub topics", pubsub=True)
    topic_present = topics_checked and any(isinstance(t, dict) and t.get("name") == topic_path for t in (topics or []))
    if topics_checked and not topic_present:
        drift(FINDING_DRIFT_INGRESS_TOPIC_MISSING, f"No Pub/Sub topic {DRIFT_INGRESS_TOPIC} in {project_id}; a drift case has nowhere to publish and the sink nowhere to export")
    elif topic_present:
        details.append(f"✓ topic {DRIFT_INGRESS_TOPIC}")

    subs, subs_checked = read(["gcloud", "pubsub", "subscriptions", "list", f"--project={project_id}", "--format=json"], "the Pub/Sub subscriptions", pubsub=True)
    sub_ok = False
    if subs_checked:
        sub = next((x for x in (subs or []) if isinstance(x, dict) and x.get("name") == sub_path), None)
        if sub is None:
            drift(FINDING_DRIFT_INGRESS_SUBSCRIPTION_MISSING, f"No subscription {DRIFT_INGRESS_SUBSCRIPTION} in {project_id}; the drift detector pulls a subscription that does not exist")
        elif sub.get("topic") != topic_path:
            drift(
                FINDING_DRIFT_INGRESS_SUBSCRIPTION_TOPIC,
                f"Subscription {DRIFT_INGRESS_SUBSCRIPTION} in {project_id} reads {sub.get('topic') or 'no topic'}, not {topic_path}",
            )
        else:
            sub_ok = True
            details.append(f"✓ subscription {DRIFT_INGRESS_SUBSCRIPTION} on {DRIFT_INGRESS_TOPIC}")

    sinks, sinks_checked = read(["gcloud", "logging", "sinks", "list", f"--project={project_id}", "--format=json"], "the Log Router sinks")
    writer = ""
    if sinks_checked:
        sink = next((x for x in (sinks or []) if isinstance(x, dict) and x.get("name") == DRIFT_INGRESS_SINK), None)
        if sink is None:
            drift(FINDING_DRIFT_INGRESS_SINK_MISSING, f"No Log Router sink {DRIFT_INGRESS_SINK} in {project_id}; no real audit record reaches the drift detector")
        elif sink.get("destination") != destination:
            drift(
                FINDING_DRIFT_INGRESS_SINK_DESTINATION,
                f"Sink {DRIFT_INGRESS_SINK} in {project_id} exports to {sink.get('destination') or 'nowhere'}, not {destination}",
            )
        elif sink.get("disabled"):
            drift(FINDING_DRIFT_INGRESS_SINK_DISABLED, f"Sink {DRIFT_INGRESS_SINK} in {project_id} is disabled; no real audit record reaches the drift detector")
        else:
            writer = str(sink.get("writerIdentity") or "")
            details.append(f"✓ sink {DRIFT_INGRESS_SINK} exporting to {DRIFT_INGRESS_TOPIC}")

    # The topic's grants, read when the topic exists: the runners' always, the
    # sink writer's when an enabled sink names one. A missing topic's finding
    # already names the repair, which makes the grants too.
    topic_grants_checked = topics_checked and not topic_present
    if topic_present:
        policy, topic_grants_checked = read_policy(
            ["gcloud", "pubsub", "topics", "get-iam-policy", topic_path, "--format=json"], f"topic {DRIFT_INGRESS_TOPIC}'s IAM policy"
        )
        if topic_grants_checked:
            publishers = members_of(policy, DRIFT_INGRESS_PUBLISHER_ROLE)
            for member in DRIFT_INGRESS_TOPIC_PUBLISHERS:
                if member in publishers:
                    details.append(f"✓ {member.split(':', 1)[1]} holds {DRIFT_INGRESS_PUBLISHER_ROLE} on {DRIFT_INGRESS_TOPIC}")
                else:
                    drift(
                        FINDING_DRIFT_INGRESS_PUBLISHER_PREFIX + member,
                        f"{member.split(':', 1)[1]} lacks {DRIFT_INGRESS_PUBLISHER_ROLE} on topic {DRIFT_INGRESS_TOPIC} in {project_id}; "
                        "a drift case dies at its own publish step",
                    )
            if writer:
                if writer in publishers:
                    details.append(f"✓ sink writer holds {DRIFT_INGRESS_PUBLISHER_ROLE} on {DRIFT_INGRESS_TOPIC}")
                else:
                    drift(
                        FINDING_DRIFT_INGRESS_SINK_WRITER,
                        f"Sink {DRIFT_INGRESS_SINK}'s writer {writer} lacks {DRIFT_INGRESS_PUBLISHER_ROLE} on topic {DRIFT_INGRESS_TOPIC} "
                        f"in {project_id}; the sink's exports are refused",
                    )
    # Whether the writer's grant was verified: read, or moot because the sink
    # or the topic is itself a finding. Not when either list went unread.
    writer_grant_checked = (topic_grants_checked and topic_present and bool(writer)) or (
        topics_checked and sinks_checked and not (topic_present and writer)
    )

    detector_checked = subs_checked and not sub_ok
    if sub_ok:
        policy, detector_checked = read_policy(
            ["gcloud", "pubsub", "subscriptions", "get-iam-policy", sub_path, "--format=json"], f"subscription {DRIFT_INGRESS_SUBSCRIPTION}'s IAM policy"
        )
        if detector_checked:
            for role in DRIFT_INGRESS_DETECTOR_ROLES:
                if detector in members_of(policy, role):
                    details.append(f"✓ the agent's GSA holds {role} on {DRIFT_INGRESS_SUBSCRIPTION}")
                else:
                    drift(
                        FINDING_DRIFT_INGRESS_DETECTOR_PREFIX + role,
                        f"{detector.split(':', 1)[1]} lacks {role} on subscription {DRIFT_INGRESS_SUBSCRIPTION} in {project_id}; "
                        "the drift detector cannot pull",
                    )

    if not read_any:
        return CheckResult(name, True, "Not checked", details, warnings, findings, read=False)
    partial = _partial_summary(
        [
            ("the topic", topics_checked),
            ("the subscription", subs_checked),
            ("the sink", sinks_checked),
            ("the topic's publish grants", topic_grants_checked and writer_grant_checked),
            ("the detector's grants", detector_checked),
        ]
    )
    if not passed:
        message = f"{len(findings)} drift ingress piece(s) missing or wrong ({repair})"
    elif partial:
        message = partial
    else:
        message = "Topic, subscription, sink and their grants in place"
    return CheckResult(name, passed, message, details, warnings, findings, read=True)


def check_stockout_ingress(project_id: str) -> CheckResult:
    """The stockout alert ingress in this project: the topic, the subscription
    on that topic with the agent's GSA holding STOCKOUT_INGRESS_AGENT_ROLES on
    it, and the enabled Log Router sink exporting the test log alone to the
    topic with its writer holding STOCKOUT_INGRESS_PUBLISHER_ROLE there
    (STOCKOUT_INGRESS_TOPIC and the names beside it). No runner grant is read:
    a case sends its test alert as a log entry, and the sink exports it.

    In the form of check_drift_audit_ingress: list calls and the two IAM
    policies, all within roles/iam.securityReviewer, so the hourly pool-state
    scan can run it. Each missing or wrong piece is its own finding, read
    whatever else is missing, since a partial apply leaves any subset. Pub/Sub
    disabled in this project is the topic and subscription absent (the
    composition enables it with the ingress); any other refused read leaves
    its piece unverified rather than missing. The sink's filter is read
    whenever the sink is there, whatever its destination and state.
    """
    name = CHECK_DISPLAY_NAMES[CHECK_STOCKOUT_INGRESS]
    details: List[str] = []
    warnings: List[str] = []
    findings: List[Finding] = []
    passed = True
    read_any = False
    topic_path = STOCKOUT_INGRESS_TOPIC_PATH.format(project_id=project_id)
    sub_path = STOCKOUT_INGRESS_SUBSCRIPTION_PATH.format(project_id=project_id)
    destination = STOCKOUT_INGRESS_SINK_DESTINATION.format(project_id=project_id)
    agent = PLATFORM_GSA_MEMBER_TEMPLATE.format(project_id=project_id)
    repair = REPAIR_STOCKOUT_INGRESS.format(project_id=project_id)
    number: Optional[str] = None

    def disabled_here(err: str) -> bool:
        """Whether a SERVICE_DISABLED refusal names this project (by ID or number)."""
        nonlocal number
        named = {m for pair in GEMINI_KEY_DISABLED_IN.findall(err) for m in pair if m}
        if project_id in named:
            return True
        if not named:
            return False
        if number is None:
            rc, out, _ = run_cmd(["gcloud", "projects", "describe", project_id, "--format=value(projectNumber)"])
            number = out.strip() if rc == 0 else ""
        return bool(number) and number in named

    def read(cmd: List[str], what: str, pubsub: bool = False) -> Tuple[Optional[object], bool]:
        """(listed items, read): None with read True when the resources are
        absent because Pub/Sub is disabled in this project; read False when the
        command could not tell. A list call reports an empty project as an
        empty JSON list, so any other failure, or a reply that is not a list,
        leaves its pieces unverified rather than missing."""
        nonlocal read_any
        rc, out, err = run_cmd(cmd)
        if rc != 0:
            if pubsub and GEMINI_KEY_SERVICE_DISABLED.search(err or "") and disabled_here(err or ""):
                read_any = True
                details.append(f"{what} absent: the Pub/Sub API is disabled in {project_id}")
                return None, True
            reason = _unread_reason(err) or (err or "").strip()[:STOCKOUT_INGRESS_ERR_EXCERPT] or NO_OUTPUT_REASON
            warnings.append(Unread(f"Could not read {what} in {project_id}: {reason}"))
            return None, False
        try:
            parsed = json.loads(out or "null")
        except ValueError as exc:
            warnings.append(Unread(f"Could not read {what} in {project_id}: gcloud printed no JSON ({exc})"))
            return None, False
        if not isinstance(parsed, list):
            warnings.append(Unread(f"Could not read {what} in {project_id}: gcloud printed no list"))
            return None, False
        read_any = True
        return parsed, True

    def drift(finding_id: str, observed: str) -> None:
        nonlocal passed
        passed = False
        _drift(details, findings, finding_id, observed, repair)

    def read_policy(cmd: List[str], what: str) -> Tuple[Optional[dict], bool]:
        """(policy, read) for a resource the list just showed. Unlike a list,
        a failed or empty answer here is not absence: the resource exists, so
        anything but a JSON object is the grants unverified."""
        rc, out, err = run_cmd(cmd)
        if rc != 0:
            reason = _unread_reason(err) or (err or "").strip()[:STOCKOUT_INGRESS_ERR_EXCERPT] or NO_OUTPUT_REASON
            warnings.append(Unread(f"Could not read {what} in {project_id}: {reason}"))
            return None, False
        try:
            parsed = json.loads(out or "null")
        except ValueError as exc:
            warnings.append(Unread(f"Could not read {what} in {project_id}: gcloud printed no JSON ({exc})"))
            return None, False
        if not isinstance(parsed, dict):
            warnings.append(Unread(f"Could not read {what} in {project_id}: gcloud printed no policy"))
            return None, False
        return parsed, True

    def members_of(policy: object, role: str) -> set:
        return {
            member
            for binding in ((policy or {}).get("bindings") or [] if isinstance(policy, dict) else [])
            if isinstance(binding, dict) and binding.get("role") == role
            for member in (binding.get("members") or [])
        }

    topics, topics_checked = read(["gcloud", "pubsub", "topics", "list", f"--project={project_id}", "--format=json"], "the Pub/Sub topics", pubsub=True)
    topic_present = topics_checked and any(isinstance(t, dict) and t.get("name") == topic_path for t in (topics or []))
    if topics_checked and not topic_present:
        drift(FINDING_STOCKOUT_INGRESS_TOPIC_MISSING, f"No Pub/Sub topic {STOCKOUT_INGRESS_TOPIC} in {project_id}; the sink has nowhere to export and no alert reaches an eval install")
    elif topic_present:
        details.append(f"✓ topic {STOCKOUT_INGRESS_TOPIC}")

    subs, subs_checked = read(["gcloud", "pubsub", "subscriptions", "list", f"--project={project_id}", "--format=json"], "the Pub/Sub subscriptions", pubsub=True)
    sub_ok = False
    if subs_checked:
        sub = next((x for x in (subs or []) if isinstance(x, dict) and x.get("name") == sub_path), None)
        if sub is None:
            drift(
                FINDING_STOCKOUT_INGRESS_SUBSCRIPTION_MISSING,
                f"No subscription {STOCKOUT_INGRESS_SUBSCRIPTION} in {project_id}; the Pub/Sub platform adapter of an eval install pulls a subscription that does not exist",
            )
        elif sub.get("topic") != topic_path:
            drift(
                FINDING_STOCKOUT_INGRESS_SUBSCRIPTION_TOPIC,
                f"Subscription {STOCKOUT_INGRESS_SUBSCRIPTION} in {project_id} reads {sub.get('topic') or 'no topic'}, not {topic_path}",
            )
        else:
            sub_ok = True
            details.append(f"✓ subscription {STOCKOUT_INGRESS_SUBSCRIPTION} on {STOCKOUT_INGRESS_TOPIC}")

    sinks, sinks_checked = read(["gcloud", "logging", "sinks", "list", f"--project={project_id}", "--format=json"], "the Log Router sinks")
    writer = ""
    sink_exports = False
    if sinks_checked:
        sink = next((x for x in (sinks or []) if isinstance(x, dict) and x.get("name") == STOCKOUT_INGRESS_SINK), None)
        if sink is None:
            drift(FINDING_STOCKOUT_INGRESS_SINK_MISSING, f"No Log Router sink {STOCKOUT_INGRESS_SINK} in {project_id}; no test alert reaches the topic")
        else:
            if sink.get("destination") != destination:
                drift(
                    FINDING_STOCKOUT_INGRESS_SINK_DESTINATION,
                    f"Sink {STOCKOUT_INGRESS_SINK} in {project_id} exports to {sink.get('destination') or 'nowhere'}, not {destination}",
                )
            elif sink.get("disabled"):
                drift(FINDING_STOCKOUT_INGRESS_SINK_DISABLED, f"Sink {STOCKOUT_INGRESS_SINK} in {project_id} is disabled; no test alert reaches the topic")
            else:
                sink_exports = True
                writer = str(sink.get("writerIdentity") or "")
                details.append(f"✓ sink {STOCKOUT_INGRESS_SINK} exporting to {STOCKOUT_INGRESS_TOPIC}")
            # The filter, by the two texts and not as a whole (the constants
            # say why). A sink with no filter exports every entry.
            log_filter = sink.get("filter") if isinstance(sink.get("filter"), str) else ""
            if STOCKOUT_INGRESS_TEST_LOG_CLAUSE not in log_filter:
                drift(
                    FINDING_STOCKOUT_INGRESS_SINK_FILTER,
                    f"Sink {STOCKOUT_INGRESS_SINK} in {project_id} has "
                    + (f"a filter without {STOCKOUT_INGRESS_TEST_LOG_CLAUSE}" if log_filter.strip() else "no filter")
                    + "; it is not the pool's narrow sink, which exports the test log alone",
                )
            elif STOCKOUT_INGRESS_AUTOSCALER_LOG in log_filter:
                drift(
                    FINDING_STOCKOUT_INGRESS_SINK_FILTER,
                    f"Sink {STOCKOUT_INGRESS_SINK} in {project_id} also exports the {STOCKOUT_INGRESS_AUTOSCALER_LOG} log; "
                    "a real cluster-autoscaler event of the host cluster can start an investigation beside the cases of a lease",
                )
            elif not log_filter.lstrip().startswith(STOCKOUT_INGRESS_NARROW_FILTER_START):
                drift(
                    FINDING_STOCKOUT_INGRESS_SINK_FILTER,
                    f"Sink {STOCKOUT_INGRESS_SINK} in {project_id} has a filter that does not start with {STOCKOUT_INGRESS_NARROW_FILTER_START.strip()}; "
                    "the test log clause does not limit the whole filter, so it is not the pool's narrow sink",
                )
            else:
                details.append(f"✓ sink {STOCKOUT_INGRESS_SINK} has the pool's narrow filter")

    # The topic's one grant, the sink writer's, read when the topic exists and
    # an enabled sink names a writer. Otherwise it is moot when both lists were
    # read (the missing topic's or the sink's finding already names the repair,
    # which makes the grant too), and unverified when either list went unread.
    # An enabled sink on the topic that names no writer has no finding and no
    # member to look for: its grant is unverified, not in place.
    writer_grant_checked = topics_checked and sinks_checked
    if topic_present and sink_exports and not writer:
        writer_grant_checked = False
        warnings.append(Unread(f"Could not read the writer of sink {STOCKOUT_INGRESS_SINK} in {project_id}: the sink names no writer identity"))
    if topic_present and writer:
        policy, writer_grant_checked = read_policy(
            ["gcloud", "pubsub", "topics", "get-iam-policy", topic_path, "--format=json"], f"topic {STOCKOUT_INGRESS_TOPIC}'s IAM policy"
        )
        if writer_grant_checked:
            if writer in members_of(policy, STOCKOUT_INGRESS_PUBLISHER_ROLE):
                details.append(f"✓ sink writer holds {STOCKOUT_INGRESS_PUBLISHER_ROLE} on {STOCKOUT_INGRESS_TOPIC}")
            else:
                drift(
                    FINDING_STOCKOUT_INGRESS_SINK_WRITER,
                    f"Sink {STOCKOUT_INGRESS_SINK}'s writer {writer} lacks {STOCKOUT_INGRESS_PUBLISHER_ROLE} on topic {STOCKOUT_INGRESS_TOPIC} "
                    f"in {project_id}; the sink's exports are refused",
                )

    agent_checked = subs_checked and not sub_ok
    if sub_ok:
        policy, agent_checked = read_policy(
            ["gcloud", "pubsub", "subscriptions", "get-iam-policy", sub_path, "--format=json"], f"subscription {STOCKOUT_INGRESS_SUBSCRIPTION}'s IAM policy"
        )
        if agent_checked:
            for role in STOCKOUT_INGRESS_AGENT_ROLES:
                if agent in members_of(policy, role):
                    details.append(f"✓ the agent's GSA holds {role} on {STOCKOUT_INGRESS_SUBSCRIPTION}")
                else:
                    drift(
                        FINDING_STOCKOUT_INGRESS_AGENT_PREFIX + role,
                        f"{agent.split(':', 1)[1]} lacks {role} on subscription {STOCKOUT_INGRESS_SUBSCRIPTION} in {project_id}; "
                        "an eval install's reads of the subscription are refused",
                    )

    if not read_any:
        return CheckResult(name, True, "Not checked", details, warnings, findings, read=False)
    partial = _partial_summary(
        [
            ("the topic", topics_checked),
            ("the subscription", subs_checked),
            ("the sink", sinks_checked),
            ("the sink writer's grant", writer_grant_checked),
            ("the agent's grants", agent_checked),
        ]
    )
    if not passed:
        message = f"{len(findings)} stockout ingress piece(s) missing or wrong ({repair})"
    elif partial:
        message = partial
    else:
        message = "Topic, subscription, narrow sink and their grants in place"
    return CheckResult(name, passed, message, details, warnings, findings, read=True)


def _pool_install_inputs_changed_at() -> Optional[float]:
    """When a file the marker's hash covers was last committed in this
    checkout, as an epoch; None when git cannot say. The pathspec matches
    those files alone, a deleted one included: a commit to another file under
    the same directories does not restart the clock, and one that only
    deletes a covered file does."""
    rc, out, _ = run_cmd(["git", "-C", str(_ROOT), "log", "-1", "--format=%ct", "--", *pool_install_inputs.tree_pathspecs()])
    try:
        return float(out.strip()) if rc == 0 else None
    except ValueError:
        return None


def check_pool_install_reconcile(project_id: str) -> CheckResult:
    """The pool install reconciler's identity holds exactly
    POOL_INSTALL_RECONCILER_ROLES on this project.

    Every finding is a warning and the check passes: the identity's grants
    are made on the registered projects after this check merges, so a gap
    must not read as a drifted project.
    """
    name = CHECK_DISPLAY_NAMES[CHECK_POOL_INSTALL_RECONCILE]
    details: List[str] = []
    warnings: List[str] = []
    findings: List[Finding] = []
    account = POOL_INSTALL_RECONCILER_MEMBER.split(":", 1)[1]

    def warn(finding_id: str, observed: str, repair: str) -> None:
        warnings.append(observed)
        findings.append(Finding(finding_id, observed, repair))

    rc, out, err = run_cmd(["gcloud", "projects", "get-iam-policy", project_id, "--format=json"])
    policy = None
    if rc == 0:
        try:
            policy = json.loads(out or "null")
        except ValueError:
            policy = None
    if not isinstance(policy, dict):
        reason = (_unread_reason(err) or (err or "").strip()[:POOL_INSTALL_ERR_EXCERPT]) if rc != 0 else "gcloud printed no policy"
        warnings.append(Unread(f"Could not read {project_id}'s IAM policy, so the pool install reconciler's roles were not checked: {reason}"))
        return CheckResult(name, True, "Not checked", details, warnings, findings, read=False)
    own = [b for b in policy.get("bindings") or [] if isinstance(b, dict) and POOL_INSTALL_RECONCILER_MEMBER in (b.get("members") or [])]
    # A conditional binding grants nothing outside its condition, so it does
    # not meet a listed role; as an extra role it counts whatever its condition.
    held = {b.get("role") for b in own if not b.get("condition")}
    granted = {b.get("role") for b in own}
    for role in sorted(POOL_INSTALL_RECONCILER_ROLES - held):
        warn(
            FINDING_POOL_INSTALL_RECONCILER_MISSING_TEMPLATE.format(role=role),
            f"The pool install reconciler ({account}) is missing {role} on {project_id}; its plan or apply fails here",
            _project_binding(project_id, POOL_INSTALL_RECONCILER_MEMBER, role),
        )
    for role in sorted(granted - POOL_INSTALL_RECONCILER_ROLES):
        warn(
            FINDING_POOL_INSTALL_RECONCILER_EXTRA_TEMPLATE.format(role=role),
            f"The pool install reconciler ({account}) holds {role} on {project_id}, outside its listed roles",
            _project_binding(project_id, POOL_INSTALL_RECONCILER_MEMBER, role, remove=True),
        )
    if findings:
        return CheckResult(name, True, f"{len(findings)} warning(s); none blocks a lease (docs/ci-pool-projects.md section 6.4)", details, warnings, findings, read=True)
    details.append(f"✓ {account} holds its {len(POOL_INSTALL_RECONCILER_ROLES)} listed roles and no other")
    return CheckResult(name, True, "Reconciler roles as listed", details, warnings, findings, read=True)


def check_pool_install_marker(project_id: str, now: Optional[float] = None) -> CheckResult:
    """The marker the pool install reconcile's last pass wrote is at this
    checkout's targets hash.

    A finding is a warning and the check passes: a marker is behind between a
    merge and the pass that applies it. One missing or behind is reported
    only once the hashed files have been unchanged for
    POOL_INSTALL_MARKER_GRACE_SECONDS.
    """
    name = CHECK_DISPLAY_NAMES[CHECK_POOL_INSTALL_MARKER]
    details: List[str] = []
    warnings: List[str] = []
    findings: List[Finding] = []
    marker_object = POOL_INSTALL_MARKER_OBJECT_TEMPLATE.format(project_id=project_id)
    rc, out, err = run_cmd(["gcloud", "storage", "cat", marker_object])
    state = None
    if rc != 0:
        reason = _unread_reason(err)
        if reason is not None:
            warnings.append(Unread(f"Could not read {marker_object}, so the pool install reconcile's marker was not checked: {reason}"))
            return CheckResult(name, True, "Not checked", details, warnings, findings, read=False)
        state = (FINDING_POOL_INSTALL_MARKER_MISSING, f"{project_id} has no pool install reconcile marker ({marker_object})")
    else:
        try:
            marker = json.loads(out or "null")
        except ValueError:
            marker = None
        recorded = marker.get(POOL_INSTALL_MARKER_HASH_KEY) if isinstance(marker, dict) else None
        try:
            # The targets file, the allow file, the inputs and the stack's tracked files.
            expected = pool_install_inputs.targets_hash(project_id)
        except OSError as exc:
            warnings.append(Unread(f"Could not compute this checkout's targets hash, so the pool install reconcile's marker was not checked: {exc}"))
            return CheckResult(name, True, "Not checked", details, warnings, findings, read=False)
        if recorded == expected and marker.get(POOL_INSTALL_MARKER_SCHEMA_KEY) == POOL_INSTALL_MARKER_SCHEMA_VERSION:
            details.append("✓ the marker is at this checkout's targets hash")
        else:
            state = (FINDING_POOL_INSTALL_MARKER_BEHIND, f"{project_id}'s pool install reconcile marker is not at this checkout's targets hash")
    if state is not None:
        changed = _pool_install_inputs_changed_at()
        current = time.time() if now is None else now
        if changed is None or current - changed > POOL_INSTALL_MARKER_GRACE_SECONDS:
            observed = f"{state[1]}, more than two daily passes after the targets last changed"
            warnings.append(observed)
            findings.append(Finding(state[0], observed, REPAIR_POOL_INSTALL_MARKER))
            return CheckResult(name, True, "1 warning; it blocks no lease (docs/ci-pool-projects.md section 6.4)", details, warnings, findings, read=True)
        details.append(f"{state[1]}; the targets changed less than two daily passes ago")
        return CheckResult(name, True, "Marker not yet current; the targets changed less than two daily passes ago", details, warnings, findings, read=True)
    return CheckResult(name, True, "Marker current", details, warnings, findings, read=True)


def check_post_merge_sync(project_id: str) -> CheckResult:
    """The post-merge sync's repository side: an enabled latest version of the
    deploy key's secret, the fleet reconciler's accessor grant on it, and the
    order-ledger declaration and budget in the GitOps repository. Metadata and
    presence only: no read returns the key or a file's body. A read that is
    refused or times out leaves its part unverified, as check_gemini_api_key
    does, and a check that read some parts and not others passes with warnings.
    """
    name = CHECK_DISPLAY_NAMES[CHECK_POST_MERGE_SYNC]
    repair = f"{POST_MERGE_SYNC_SCRIPT} {project_id}"
    secret = POST_MERGE_SYNC_SECRET
    details: List[str] = []
    warnings: List[str] = []
    problems: List[str] = []
    read_any = False

    def gcloud_json(cmd: List[str], what: str) -> Tuple[Optional[object], bool]:
        """(parsed JSON, read): None with read True when the resource is absent."""
        nonlocal read_any
        rc, out, err = run_cmd(cmd)
        if rc != 0:
            # The absent line is not recorded here: the caller's problem says it once.
            if _record_unreadable(err, "", f"Could not read {what} in {project_id}", [], warnings):
                return None, False
            read_any = True
            return None, True
        try:
            parsed = json.loads(out or "null")
        except ValueError as exc:
            warnings.append(Unread(f"Could not read {what} in {project_id}: gcloud printed no JSON ({exc})"))
            return None, False
        read_any = True
        return parsed, True

    versions, versions_read = gcloud_json(
        ["gcloud", "secrets", "versions", "list", secret, f"--project={project_id}", "--limit=1", "--format=json"],
        f"the latest version of secret {secret}",
    )
    secret_exists = versions_read and versions is not None
    if versions_read:
        latest = (versions or [{}])[0].get("state", "") if versions is not None else ""
        if latest == GEMINI_KEY_VERSION_ENABLED:
            details.append(f"✓ Secret {secret} has an enabled latest version")
        else:
            problems.append(f"secret {secret} has no enabled latest version ({latest or 'absent'})")
    # As check_gemini_api_key: the grant is read when the secret exists or its
    # versions could not be read, and a policy that does not come back is unread.
    if secret_exists or not versions_read:
        policy, policy_read = gcloud_json(
            ["gcloud", "secrets", "get-iam-policy", secret, f"--project={project_id}", "--format=json"],
            f"the IAM policy of secret {secret}",
        )
        if policy_read and policy is None:
            warnings.append(Unread(f"Could not read the IAM policy of secret {secret} in {project_id}, so the reconciler's grant is unverified"))
        elif policy_read:
            held = {
                member
                for binding in (policy or {}).get("bindings", [])
                if binding.get("role") == POST_MERGE_SYNC_ACCESSOR_ROLE
                for member in binding.get("members", [])
            }
            if FLEET_RECONCILER_MEMBER in held:
                details.append(f"✓ the fleet reconciler holds {POST_MERGE_SYNC_ACCESSOR_ROLE} on {secret}")
            else:
                problems.append(f"the fleet reconciler lacks {POST_MERGE_SYNC_ACCESSOR_ROLE} on secret {secret}")
    repo_slug = _gitops_repo_slug(project_id)
    for path in POST_MERGE_SYNC_SEEDED_PATHS:
        state, out = _gitops_path_state(repo_slug, path)
        if state == GITHUB_PATH_PRESENT:
            read_any = True
            details.append(f"✓ {repo_slug} carries {path}")
        elif state == GITHUB_PATH_ABSENT:
            # gh answers 404 for an absent file and for a repository the token
            # cannot see; both readings are named, as the sibling checks do.
            read_any = True
            problems.append(
                f"{repo_slug} has no {path}, or this token cannot read the repository "
                "(gh answers 404 to both; the github_repo_and_app check says which)"
            )
        elif state == GITHUB_PATH_FAILED:
            read_any = True
            problems.append(f"could not read {path} in {repo_slug}: {out}")
        else:
            warnings.append(Unread(f"Not checked: {path} in {repo_slug} could not be read: {out}"))
    if problems:
        details.extend(problems)
        return CheckResult(name, False, f"{'; '.join(problems)} (run {repair})", details, warnings, read=read_any)
    if not read_any:
        return CheckResult(name, True, "Not checked", details, warnings, read=False)
    message = "Partly unverified" if warnings else "Deploy key secret, reconciler grant, declaration and budget in place"
    return CheckResult(name, True, message, details, warnings, read=True)


def _probe_github_app_identity(
    project_id: str, location: str, version: str, app_id: int, timeout: int = 15
) -> Tuple[str, str]:
    """Sign an App JWT with the KMS key and see whether GitHub accepts it as app_id.

    Every other minter check reads configuration. This one is the only evidence
    that the material imported into KMS is a private key of *this* App: KMS holds
    opaque bytes, so a PEM belonging to some other App imports cleanly, reports
    ENABLED, satisfies every attribute check, and fails for the first time at a
    real push weeks later.

    Returns (status, message) with status in {"ok", "failed", "unverified"}. Only
    a 401, or an id that is not app_id, is evidence the key is wrong. A timeout,
    a 5xx, or a blocked egress leaves the question open, which is a different
    outcome and must not fail a project whose configuration is clean -- the
    gcloud calls above reach cloudkms.googleapis.com while this one reaches
    api.github.com, so one can be unreachable while the other is fine.
    """

    def _b64(raw: bytes) -> bytes:
        return base64.urlsafe_b64encode(raw).rstrip(b"=")

    now = int(time.time())
    header = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64(
        json.dumps(
            {"iat": now - JWT_BACKDATE_SECONDS, "exp": now + JWT_LIFETIME_SECONDS, "iss": str(app_id)},
            separators=(",", ":"),
        ).encode()
    )
    signing_input = header + b"." + payload

    with tempfile.TemporaryDirectory() as tmpdir:
        in_path = os.path.join(tmpdir, "jwt.in")
        sig_path = os.path.join(tmpdir, "jwt.sig")
        with open(in_path, "wb") as fh:
            fh.write(signing_input)

        rc, _, err = run_cmd([
            "gcloud", "kms", "asymmetric-sign",
            f"--location={location}",
            f"--keyring={KMS_KEYRING}",
            f"--key={KMS_KEY}",
            f"--version={version}",
            "--digest-algorithm=sha256",
            f"--input-file={in_path}",
            f"--signature-file={sig_path}",
            f"--project={project_id}",
        ])
        if rc != 0:
            # Usually the account running this lacks
            # cloudkms.cryptoKeyVersions.useToSign on the key. That is a limit of
            # the credential, not a defect in the project, so it reports as
            # unchecked -- and there is no manual substitute to offer instead:
            # whether the bytes in KMS belong to this App is not something anyone
            # can establish by looking at a console.
            return "unverified", (
                f"Could not sign a test JWT with {KMS_KEY} version {version}, so the imported key was "
                f"never matched against App {app_id}: {err.strip()[:200]}. "
                f"Signing needs cloudkms.cryptoKeyVersions.useToSign on {KMS_KEY}"
            )
        with open(sig_path, "rb") as fh:
            signature = fh.read()

    # A live installation-grade credential for the App, valid for nine minutes.
    # It stays in this local and must never reach a detail line, a warning, or
    # stdout -- including from a future "helpful" addition to an error message.
    token = (signing_input + b"." + _b64(signature)).decode("ascii")
    request = urllib.request.Request(
        GITHUB_APP_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "kube-agents-verify-ci-pool-project",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=_net_timeout(timeout)) as response:
            body = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return "failed", (
                f"GitHub rejected a JWT signed by {KMS_KEY} version {version} (401 Unauthorized). "
                f"The material in KMS is not a private key of App {app_id}; re-import the correct PEM"
            )
        return "unverified", (
            f"GitHub answered HTTP {exc.code} ({exc.reason}) instead of accepting or rejecting the "
            f"signature, so the key was never matched against App {app_id}. Re-run when it clears"
        )
    except Exception as exc:  # timeout, DNS, blocked egress, untrusted CA, bad body
        # A python.org build with no CA bundle installed fails here while curl
        # and gcloud both succeed, so name the fix rather than sending the
        # operator to look for a firewall that is not there.
        remedy = (
            "point SSL_CERT_FILE at a CA bundle (/etc/ssl/cert.pem on macOS) and re-run"
            if "CERTIFICATE_VERIFY_FAILED" in str(exc)
            else "re-run from somewhere with egress to api.github.com"
        )
        return "unverified", (
            f"Could not reach {GITHUB_APP_URL} to match the KMS key against App {app_id} "
            f"({type(exc).__name__}: {exc}). Every other minter check passed; {remedy} to close this one"
        )

    returned_id = body.get("id")
    if returned_id != app_id:
        return "failed", (
            f"The key in KMS authenticated as GitHub App {returned_id}, not {app_id}. A PEM from the "
            "wrong App was imported; the minter will mint tokens for the wrong installation"
        )
    return "ok", f"signature accepted by GitHub as App {app_id} ({body.get('slug') or body.get('name')})"


def _chart_pinned_key_version() -> Tuple[Optional[str], str]:
    """Read githubMinter.kms.keyVersion out of the chart's values.yaml.

    Returns (version, detail); version is None when it cannot be read, and
    detail then says why. Parsed with a regex rather than a YAML library
    because this script is dependency-free everywhere a missing import would
    read as an unprovisioned project -- it is the first thing an operator runs
    on a fresh machine. The one exception is the declared-intent note check,
    which loads the audit's parser and PyYAML lazily and reports "Not checked"
    when it cannot, never a failure.
    """
    if not _CHART_VALUES.exists():
        return None, f"missing {_CHART_VALUES}"
    text = _CHART_VALUES.read_text(encoding="utf-8")
    block = re.search(r"^githubMinter:\n(?:(?:[ \t].*)?\n)*", text, re.MULTILINE)
    if not block:
        return None, "no githubMinter block in the chart values"
    kms = re.search(r"^  kms:\n(?:(?:    .*)?\n)*", block.group(0), re.MULTILINE)
    if not kms:
        return None, "no githubMinter.kms block in the chart values"
    m = re.search(r"^    keyVersion:\s*[\"']?([^\"'\s#]+)", kms.group(0), re.MULTILINE)
    if not m:
        return None, "no githubMinter.kms.keyVersion in the chart values"
    return m.group(1), ""


def check_token_minter(
    project_id: str,
    app_id: int = DEFAULT_GITHUB_APP_ID,
    location: str = "us-central1",
    probe_app: bool = True,
    key_version: Optional[str] = None,
) -> CheckResult:
    """Verify the token minter KMS key holds the right App's imported material and the GSA exists.

    `probe_app=False` is the KMS half alone (CHECK_TOKEN_MINTER_KMS): every
    gcloud read stays, the JWT signed as the App and the call to api.github.com
    are skipped, so a caller with read-only IAM and no network to GitHub gets
    a verdict on everything it can see. `key_version` is the version a lease
    deploys when the caller knows it (the project's row of MINTER_APPS); None
    reads the chart's pin.
    """
    details = []
    warnings: List[str] = []
    findings: List[Finding] = []
    passed = True
    minter_repair = REPAIR_MINTER
    key = KMS_KEY
    keyring = KMS_KEYRING
    enabled_versions: List[str] = []
    version_states: dict = {}
    algorithm_ok = False
    versions_checked = False
    key_checked = False
    signer_checked = False
    sweeper_missing = False
    gsa_checked = False

    # Which version matters is the deploy's business, not KMS's. The pool
    # deploys through helm: charts/kube-agents/templates/github-minter.yaml
    # renders cryptoKeyVersions/{{ $m.kms.keyVersion }}, values.yaml pins it,
    # and hack/ci-deploy.sh's GITHUB_MINTER_ARGS sets it to the version in the
    # leased project's row of hack/eval/minter-apps.txt (key_version here) --
    # so the minter every lease runs signs with that one version and no other.
    # A caller that names an App of its own gets the chart's pin. (The
    # k8s-operator path differs: provision_10_deploy_github_minter.sh resolves
    # the active version at deploy time, which is where "Minty picks it up"
    # after a rotation is true. It is not true here.)
    pin_source, rotation_repair = CHART_PIN_SOURCE, REPAIR_MINTER_ROTATION
    if key_version is not None:
        pinned_version, pin_detail, pin_source = key_version, "", MINTER_APPS_SOURCE
        rotation_repair = REPAIR_MINTER_ROW_ROTATION
    else:
        pinned_version, pin_detail = _chart_pinned_key_version()

    rc, out, err = run_cmd([
        "gcloud", "kms", "keys", "versions", "list",
        f"--key={key}",
        f"--keyring={keyring}",
        f"--location={location}",
        f"--project={project_id}",
        "--format=json",
    ])
    if rc != 0:
        if not _record_unreadable(
            err,
            f"Cloud KMS key {key} in keyring {keyring} ({location}) not found or error: {err.strip()[:KMS_ERROR_TAIL_CHARS]}",
            f"Could not list the versions of KMS key {key} in keyring {keyring} ({location}), so whether "
            "the App PEM has been imported was not checked",
            details,
            warnings,
        ):
            passed = False
            findings.append(Finding("token-minter/key", details[-1], minter_repair))
    else:
        versions_checked = True
        try:
            versions = _load_json(out)
            # The key existing only proves Terraform ran; the composition creates
            # it import-only and empty. An ENABLED version is what proves the PEM
            # was imported, which is the condition EVAL_GITHUB_APP_ID asserts.
            for v in versions:
                name = v.get("name", "").rsplit("/", 1)[-1]
                version_states[name] = v.get("state")
                if v.get("state") == "ENABLED":
                    enabled_versions.append(name)
            if not enabled_versions:
                passed = False
                _drift(details, findings, "token-minter/no-enabled-version", f"KMS key {key} has no ENABLED version (PEM import pending via minty)", minter_repair)
            else:
                # Not a failure: every one of them verifies. But only the version
                # a lease deploys is ever loaded, so the rest are keys that still
                # open the door and no longer need to. One exception, for a
                # project whose row names its own version: the first row's
                # version is the first App's key, which a checkout older than
                # the project's row still deploys while the first App's
                # installation holds the repository.
                kept = {pinned_version}
                if key_version is not None:
                    kept.add(MINTER_APPS[0].key_version)
                extra = sorted(set(enabled_versions) - kept)
                if len(enabled_versions) > 1 and extra:
                    pin_note = f"only {pinned_version} is deployed" if pinned_version else "only the chart's pinned version is deployed"
                    # Named, so the advice never reaches a version that is kept.
                    others = f"disable {', '.join(extra)}" if pinned_version else "disable the others"
                    warnings.append(
                        f"KMS key {key} has {len(enabled_versions)} ENABLED versions "
                        f"({', '.join(sorted(enabled_versions))}); {pin_note}, so {others}"
                    )
        except Exception as exc:
            passed = False
            details.append(f"Failed parsing KMS key versions: {exc}")

    # The key being the right shape. A symmetric or wrong-algorithm key would
    # hold an imported version and report ENABLED just the same, then fail at
    # the first signature. import_only is what keeps the PEM out of Terraform
    # state, so losing it is a disclosure regression, not just a config drift.
    rc, out, err = run_cmd([
        "gcloud", "kms", "keys", "describe", key,
        f"--keyring={keyring}",
        f"--location={location}",
        f"--project={project_id}",
        "--format=json",
    ])
    if rc != 0:
        if not _record_unreadable(
            err,
            f"Failed reading KMS key {key}: {err.strip()[:160]}",
            f"Could not describe KMS key {key}, so its purpose, algorithm and import-only setting were "
            "not checked",
            details,
            warnings,
        ):
            passed = False
    else:
        key_checked = True
        try:
            key_desc = _load_json(out)
            purpose = key_desc.get("purpose")
            algorithm = key_desc.get("versionTemplate", {}).get("algorithm")
            if purpose != KMS_KEY_PURPOSE:
                passed = False
                _drift(details, findings, "token-minter/purpose", f"KMS key {key} purpose is {purpose}, expected {KMS_KEY_PURPOSE}", minter_repair)
            # Exact, not a substring match on "RSA_SIGN": RS256 means PKCS#1 v1.5
            # with SHA-256 specifically, so an RSA_SIGN_PSS_* key signs happily
            # and yields a JWT GitHub cannot verify. Catching it here turns an
            # opaque 401 from the probe below into a legible message.
            if algorithm != KMS_KEY_ALGORITHM:
                passed = False
                _drift(details, findings, "token-minter/algorithm", f"KMS key {key} algorithm is {algorithm}, expected {KMS_KEY_ALGORITHM}", minter_repair)
            else:
                algorithm_ok = True
            if not key_desc.get("importOnly"):
                passed = False
                _drift(
                    details, findings, "token-minter/import-only",
                    f"KMS key {key} is not import-only; the App private key could be written from Terraform",
                    minter_repair,
                )
        except Exception as exc:
            passed = False
            details.append(f"Failed parsing KMS key description: {exc}")

    minter_gsa = f"kubeagents-github-minter-gsa@{project_id}.iam.gserviceaccount.com"

    # Being allowed to ask KMS to sign. Without this the pod reaches the key and
    # is refused, which looks like a GitHub auth failure rather than an IAM one.
    rc, out, err = run_cmd([
        "gcloud", "kms", "keys", "get-iam-policy", key,
        f"--keyring={keyring}",
        f"--location={location}",
        f"--project={project_id}",
        "--format=json",
    ])
    if rc != 0:
        if not _record_unreadable(
            err,
            f"Failed reading IAM policy for KMS key {key}: {err.strip()[:160]}",
            f"Could not read the IAM policy on KMS key {key}, so the minter GSA's and the pull-request "
            "sweeper's signing rights were not checked",
            details,
            warnings,
        ):
            passed = False
    else:
        signer_checked = True
        try:
            signers = set()
            for b in _load_json(out).get("bindings", []):
                if b.get("role") == "roles/cloudkms.signerVerifier":
                    signers.update(b.get("members", []))
            if f"serviceAccount:{minter_gsa}" not in signers:
                passed = False
                _drift(
                    details, findings, "token-minter/signer/minter",
                    f"{minter_gsa} lacks roles/cloudkms.signerVerifier on {key}; it cannot sign a JWT",
                    f"gcloud kms keys add-iam-policy-binding {key} --keyring={keyring} --location={location} "
                    f'--project={project_id} --member="serviceAccount:{minter_gsa}" --role=roles/cloudkms.signerVerifier',
                )
            if PULL_SWEEP_MEMBER not in signers:
                passed = False
                sweeper_missing = True
                _drift(
                    details, findings, "token-minter/signer/pull-sweeper",
                    f"{PULL_SWEEP_MEMBER} lacks roles/cloudkms.signerVerifier on {key}; the pull-request "
                    "sweep cannot sign here. Grant it without re-running the provisioning script: "
                    f"gcloud kms keys add-iam-policy-binding {key} --keyring={keyring} --location={location} "
                    f"--project={project_id} --member={PULL_SWEEP_MEMBER} --role=roles/cloudkms.signerVerifier",
                    f"gcloud kms keys add-iam-policy-binding {key} --keyring={keyring} --location={location} "
                    f"--project={project_id} --member={PULL_SWEEP_MEMBER} --role=roles/cloudkms.signerVerifier",
                )
        except Exception as exc:
            passed = False
            details.append(f"Failed parsing KMS key IAM policy: {exc}")

    # The pod being allowed to act as the minter GSA. Note this is a different
    # KSA from the platform agent's, in the same namespace -- checking only the
    # platform agent's binding would miss a minter that can never authenticate.
    rc, out, err = run_cmd([
        "gcloud", "iam", "service-accounts", "get-iam-policy",
        minter_gsa,
        f"--project={project_id}",
        "--format=json",
    ])
    if rc != 0:
        if not _record_unreadable(
            err,
            f"Missing Minter GSA or failed reading policy for {minter_gsa}",
            f"Could not read the IAM policy on {minter_gsa}, so its Workload Identity binding was not "
            "checked (and neither was the GSA's existence)",
            details,
            warnings,
        ):
            passed = False
            findings.append(Finding("token-minter/minter-gsa/absent", details[-1], REPAIR_MINTER))
    else:
        gsa_checked = True
        try:
            expected_member = f"serviceAccount:{project_id}.svc.id.goog[{MINTER_KSA}]"
            bound = any(
                b.get("role") == "roles/iam.workloadIdentityUser" and expected_member in b.get("members", [])
                for b in _load_json(out).get("bindings", [])
            )
            if not bound:
                passed = False
                _drift(
                    details, findings, "token-minter/minter-gsa/workload-identity",
                    f"Workload Identity binding missing on {minter_gsa} for {expected_member}",
                    _account_binding(project_id, minter_gsa, expected_member, "roles/iam.workloadIdentityUser"),
                )
        except Exception as exc:
            passed = False
            details.append(f"Failed parsing Minter GSA policy: {exc}")

    # The version the chart deploys is the one that has to work, so it is the
    # one probed. Checking the highest ENABLED version instead is the failure
    # this replaced: rotate as token-minter.md describes -- import v2, disable
    # v1 -- and that probe greens on v2 while every lease deploys a minter
    # pinned to the disabled v1, whose readiness probe never succeeds and
    # whose helm --wait kills the run at fifteen minutes without naming a key.
    probe_version: Optional[str] = None
    if pinned_version is None:
        if enabled_versions:
            probe_version = sorted(enabled_versions, key=lambda v: int(v) if v.isdigit() else 0)[-1]
        probed = (
            f"probed version {probe_version or 'none'} instead"
            if probe_app
            else "the key was checked with no version confirmed"
        )
        warnings.append(Unread(
            f"Could not read githubMinter.kms.keyVersion from the chart ({pin_detail}), so the version this "
            f"project's minter will sign with is unconfirmed; {probed}. "
            "Confirm the chart's pin names an ENABLED version before registering."
        ))
    elif not version_states:
        pass  # The versions list already failed; a second message restates it.
    elif pinned_version not in version_states:
        passed = False
        _drift(
            details, findings, "token-minter/pinned-version/missing",
            f"{pin_source} deploys cryptoKeyVersion {pinned_version} of {key}, which does not exist "
            f"(present: {', '.join(sorted(version_states)) or 'none'}). Every lease would deploy a minter "
            "that cannot sign. The pin is read from this checkout, so try `git fetch && git rebase` "
            "first -- a stale tree reports a version main has already moved past.",
            rotation_repair,
        )
    elif version_states[pinned_version] != "ENABLED":
        passed = False
        state = version_states[pinned_version]
        # One id whatever the state: an id that moved with it would end an
        # incident and re-file it as the version went from disabled to
        # scheduled for destruction to destroyed.
        _drift(
            details, findings, "token-minter/pinned-version/not-enabled",
            f"{pin_source} deploys cryptoKeyVersion {pinned_version} of {key}, whose state is "
            f"{version_states[pinned_version]}. Every lease would deploy a minter that cannot sign, and "
            "helm --wait would kill the run at its fifteen-minute timeout without naming the key. "
            "The pin is read from this checkout, so try `git fetch && git rebase` first -- a stale "
            "tree reports a version main has already moved past.",
            f"gcloud kms keys versions enable {pinned_version} --key={key} --keyring={keyring} --location={location} --project={project_id}"
            if state == KMS_VERSION_DISABLED
            else rotation_repair,
        )
    else:
        probe_version = pinned_version

    # Last, and only once the key is known to exist, hold enabled material, and
    # carry the right algorithm -- a probe against a key already known to be
    # wrong costs a network round trip to restate what was just reported.
    probe = ""
    if probe_app and probe_version and algorithm_ok:
        status, message = _probe_github_app_identity(project_id, location, probe_version, app_id)
        if status == "failed":
            passed = False
            _drift(details, findings, "token-minter/app-identity", message, minter_repair)
        elif status == "unverified":
            # The probe did not run or did not answer: a read that did not
            # happen, so the report lists it under `unread`.
            warnings.append(Unread(message))
        else:
            probe = f", {message}"

    # The summary must not assert an item a warning above retracts.
    partial = _partial_summary(
        [
            ("the imported key versions", versions_checked),
            ("the key's purpose, algorithm and import-only setting", key_checked),
            ("the minter GSA's and the sweeper's signing rights", signer_checked),
            ("the minter GSA's Workload Identity binding", gsa_checked),
        ]
    )
    signing_version = f" v{probe_version}" if probe_version else ""
    if not passed and sweeper_missing and len(details) == 1:
        # The one failed item is the grant a project registered before the
        # sweep existed never got (5.5). The headline says so, or an operator
        # scanning it goes looking at the PEM -- and it calls the minter whole
        # only when every read that would say so happened; a denied read
        # leaves `details` empty and `partial` naming what went unchecked.
        sweeper = "the pull-request sweeper lacks signer on the key (the detail has the one-off grant)"
        if not partial:
            message = f"Minter provisioned; {sweeper}"
        else:
            # The signer row is the minter's alone here: the sweeper's half of
            # it is the failure, and cannot sit in the "verified" list.
            rest = _partial_summary(
                [
                    ("the imported key versions", versions_checked),
                    ("the key's purpose, algorithm and import-only setting", key_checked),
                    ("the minter GSA's signing rights", signer_checked),
                    ("the minter GSA's Workload Identity binding", gsa_checked),
                ]
            )
            message = f"{sweeper[0].upper()}{sweeper[1:]}; {rest}"
    elif not passed:
        message = "Token minter not provisioned / PEM key missing or wrong"
    elif partial:
        message = partial
    else:
        message = (
            f"Import-only signing key{signing_version} (the version {'a lease' if key_version else 'the chart'} deploys) ENABLED, "
            f"minter GSA can sign and be impersonated{probe}"
        )

    return CheckResult(
        "Token Minter KMS & GSA",
        passed,
        message,
        details=details,
        warnings=warnings,
        findings=findings,
        read=versions_checked or key_checked or signer_checked or gsa_checked,
    )


def run_checks(
    project_id: str,
    app_id: Optional[int] = None,
    location: str = "us-central1",
    repo_membership_confirmed: bool = False,
    checks: Optional[List[str]] = None,
    deadline: Optional[float] = None,
) -> List[CheckResult]:
    """Run the checks named in `checks` (DEFAULT_CHECKS by default) and return
    the results in CHECK_IDS order, each tagged with its id. Prints nothing
    but minter_app_for's warning for a project past the last row, so tests
    can assert on objects. `deadline` is a time.monotonic() value:
    a check not started by then is recorded as not checked (an Unread), so a
    caller with its own ceiling keeps every verdict the run did reach.
    """
    wanted = list(checks) if checks is not None else list(DEFAULT_CHECKS)
    results: List[CheckResult] = []
    # No App named: the one a lease of this project deploys, with the key
    # version its row names. An App the caller names keeps the chart's pin.
    key_version: Optional[str] = None
    if app_id is None:
        minter = minter_app_for(project_id)
        app_id, key_version = minter.app_id, minter.key_version

    def add(check_id: str, result: CheckResult) -> None:
        if check_id in wanted:
            result.check_id = check_id
            results.append(result)

    def due() -> bool:
        return deadline is not None and time.monotonic() > deadline

    def run(check_id: str, thunk) -> None:
        if check_id not in wanted:
            return
        if due():
            add(check_id, CheckResult(CHECK_DISPLAY_NAMES.get(check_id, check_id), True, "Not checked", warnings=[Unread(DEADLINE_PASSED)], read=False))
        else:
            add(check_id, thunk())

    run(CHECK_CODEBASE_MAPPING, lambda: check_codebase_mapping(project_id))

    dependents = (
        (CHECK_IAM, "Service Accounts & IAM Grants", lambda number: check_iam_and_service_accounts(project_id, number)),
        (CHECK_ARTIFACT_REGISTRY, "Artifact Registry Repository", lambda number: check_artifact_registry(project_id, number, location)),
        (CHECK_WARM_CACHE, "Warm Cache Readers", lambda number: check_warm_cache_readers(project_id, number)),
    )
    needs_project_number = {check_id for check_id, _, _ in dependents}.intersection(wanted)
    if CHECK_PROJECT_AND_APIS in wanted or needs_project_number:
        if due():
            for check_id in (CHECK_PROJECT_AND_APIS, *needs_project_number):
                run(check_id, lambda: None)
        else:
            project_number, proj_check = check_project_and_apis(project_id)
            add(CHECK_PROJECT_AND_APIS, proj_check)
            # The reason the project read failed travels with the dependents,
            # so a skip names its cause on its own line -- in a --checks subset
            # without the project check, and in the scan's document, whose
            # blind-scan reason is the commonest not-checked line.
            why = proj_check.message
            if project_number:
                for check_id, _, thunk in dependents:
                    run(check_id, lambda thunk=thunk: thunk(project_number))
            elif proj_check.passed:
                # The project number is missing because reading the project was refused,
                # not because the project is wrong. Failing the two checks that need it
                # would put the conflation straight back, one level up.
                cause = next(iter(proj_check.warnings), "")
                for check_id, skipped, _ in dependents:
                    add(check_id, CheckResult(
                        skipped,
                        True,
                        "Not checked",
                        warnings=[Unread(f"Not checked: {project_id}'s project number could not be read" + (f" ({cause})" if cause else ""))],
                        read=False,
                    ))
            else:
                # The project read failed outright (a describe error that is
                # neither a refusal nor a transient): the dependents read
                # nothing, and say so, rather than failing on a read they
                # never made. The project check itself carries the failure,
                # and is reported even when it was not selected: a subset run
                # against a project that does not exist is a failure, not a
                # run with something left to confirm by hand.
                if CHECK_PROJECT_AND_APIS not in wanted:
                    proj_check.check_id = CHECK_PROJECT_AND_APIS
                    results.append(proj_check)
                for check_id, skipped, _ in dependents:
                    add(check_id, CheckResult(
                        skipped,
                        True,
                        "Not checked",
                        warnings=[Unread(f"Not checked: {project_id}'s project number could not be determined" + (f" ({why})" if why else ""))],
                        read=False,
                    ))

    run(CHECK_GKE_AND_STATE, lambda: check_gke_and_state(project_id))
    run(CHECK_SEEDED_FLEET, lambda: check_seeded_fleet_fixtures(project_id))
    run(CHECK_FORGE_PIECES, lambda: check_forge_pieces(project_id, location))
    run(CHECK_GITHUB_REPO_AND_APP, lambda: check_github_repo_and_app(project_id, app_id, repo_membership_confirmed))
    run(CHECK_GITOPS_DEFAULT_BRANCH, lambda: check_gitops_default_branch(project_id))
    run(CHECK_GITOPS_DECLARATION, lambda: check_gitops_declaration(project_id))
    run(CHECK_GITOPS_WORKLOAD_MANIFEST, lambda: check_gitops_workload_manifest(project_id))
    run(CHECK_GITLAB_WORKLOAD_MANIFEST, lambda: check_gitlab_workload_manifest(project_id))
    run(CHECK_LEDGER_READ_CREDENTIAL, lambda: check_ledger_read_credential(project_id))
    run(CHECK_GEMINI_KEY, lambda: check_gemini_api_key(project_id))
    run(CHECK_POST_MERGE_SYNC, lambda: check_post_merge_sync(project_id))
    run(CHECK_DRIFT_INGRESS, lambda: check_drift_audit_ingress(project_id))
    run(CHECK_STOCKOUT_INGRESS, lambda: check_stockout_ingress(project_id))
    run(CHECK_POOL_INSTALL_RECONCILE, lambda: check_pool_install_reconcile(project_id))
    run(CHECK_POOL_INSTALL_MARKER, lambda: check_pool_install_marker(project_id))
    if CHECK_TOKEN_MINTER in wanted:
        run(CHECK_TOKEN_MINTER, lambda: check_token_minter(project_id, app_id, location, key_version=key_version))
    elif CHECK_TOKEN_MINTER_KMS in wanted:
        run(CHECK_TOKEN_MINTER_KMS, lambda: check_token_minter(project_id, app_id, location, probe_app=False, key_version=key_version))
    return sorted(results, key=lambda result: CHECK_IDS.index(result.check_id))


def _finite_seconds(text: str) -> float:
    """argparse type: a finite, non-negative number of seconds. `float` alone
    admits nan and inf, which int() then raises on at the first command."""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of seconds")
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError(f"{text!r} is not a finite, non-negative number of seconds")
    return value


def parse_checks(spec: Optional[str]) -> Optional[List[str]]:
    """`--checks a,b` as a list in CHECK_IDS order; None means every check.
    An unknown id raises ValueError naming the ones there are."""
    if spec is None:
        return None
    asked = [item.strip() for item in spec.split(",") if item.strip()]
    unknown = sorted(set(asked) - set(CHECK_IDS))
    if unknown:
        raise ValueError(f"unknown check(s) {', '.join(unknown)}; the checks are {', '.join(CHECK_IDS)}")
    if not asked:
        raise ValueError(f"--checks names no check; the checks are {', '.join(CHECK_IDS)}")
    if CHECK_TOKEN_MINTER in asked and CHECK_TOKEN_MINTER_KMS in asked:
        raise ValueError(f"{CHECK_TOKEN_MINTER} covers {CHECK_TOKEN_MINTER_KMS}; name one of them")
    return [check_id for check_id in CHECK_IDS if check_id in asked]


def report_status(check: CheckResult) -> str:
    """pass | fail | unchecked for --report. `unchecked` is a check that read
    nothing about its item this run -- every read refused, or skipped for a
    project number that could not be read -- as opposed to one that read
    some of it and could not read the rest, which is a pass with warnings."""
    if not check.passed:
        return REPORT_STATUS_FAIL
    if check.read is False or (check.read is None and check.message.startswith("Not checked")):
        return REPORT_STATUS_UNCHECKED
    return REPORT_STATUS_PASS


def report_document(project_id: str, checks: List[CheckResult], now: Optional[datetime] = None) -> dict:
    """What --report writes: one record per check, by id, with its findings.

    A failing check that named no finding of its own gets one under
    REPORT_FINDING_FAILED carrying its message and details, so the document
    never says less than the console did.
    """
    out: Dict[str, dict] = {}
    for check in checks:
        check_id = check.check_id or check.name
        status = report_status(check)
        findings = [finding.as_dict() for finding in check.findings]
        if status == REPORT_STATUS_FAIL and not findings:
            # A failing check that named no finding still reports one. A
            # failing detail beside named findings is not matched against
            # them: the checks write aggregate details and per-item findings,
            # so a text match would file a `failed` beside every real drift.
            observed = "; ".join([check.message, *check.details]).strip("; ")
            findings = [Finding(f"{check_id}/{REPORT_FINDING_FAILED}", observed).as_dict()]
        out[check_id] = {
            REPORT_KEY_NAME: check.name,
            REPORT_KEY_STATUS: status,
            REPORT_KEY_MESSAGE: check.message,
            REPORT_KEY_DETAILS: list(check.details),
            REPORT_KEY_WARNINGS: list(check.warnings),
            REPORT_KEY_UNREAD: [w for w in check.warnings if isinstance(w, Unread)],
            REPORT_KEY_FINDINGS: findings,
        }
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "project": project_id,
        "generated_at": (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds"),
        "checks": out,
    }


EXIT_OK = 0
EXIT_FAILED = 1
# Distinct from both: nothing was found wrong, but something outage-causing
# could not be read. Registering on the strength of that is the mistake this
# script exists to prevent, so it does not get to share an exit code with a
# clean run.
EXIT_UNVERIFIED = 2
# argparse exits 2 on a bad command line, which would be indistinguishable from
# a run that completed with unverified items -- a typo in a flag would read as
# "nothing failed, go confirm these by hand". 64 is EX_USAGE from sysexits.h.
#
# Python itself also exits 2 when the script path does not exist, and that one
# cannot be fixed from in here: it happens before this file is read. A caller
# that must tell the two apart has to check the path exists first.
EXIT_USAGE = 64


class _Parser(argparse.ArgumentParser):
    """An ArgumentParser that exits EXIT_USAGE rather than argparse's own 2."""

    def error(self, message: str):
        self.print_usage(sys.stderr)
        self.exit(EXIT_USAGE, f"{self.prog}: error: {message}\n")


def report(project_id: str, checks: List[CheckResult], selected: Optional[Sequence[str]] = None) -> int:
    """The console verdict. `selected` is the --checks selection when one was
    given: a subset's banner names what ran and says it is not the whole."""
    print("\n" + "=" * 80)
    print(f" Pre-flight Onboarding Verification: {project_id}")
    print("=" * 80 + "\n")

    all_passed = True
    unverified = 0
    for c in checks:
        icon = "✓" if c.passed else "❌"
        if c.passed and c.warnings:
            icon = "?"
        print(f"[{icon}] {c.name}: {c.message}")
        if not c.passed:
            all_passed = False
            for d in c.details:
                print(f"    - {d}")
        for w in c.warnings:
            unverified += 1
            print(f"    ? {w}")

    subset = sorted(selected) if selected is not None and set(selected) != set(DEFAULT_CHECKS) else None
    print("\n" + "-" * 80)
    if not all_passed:
        print(f"PRE-FLIGHT CHECK FAILED. Do NOT register {project_id} in Boskos until the above are resolved.")
        status = EXIT_FAILED
    elif unverified:
        if subset:
            print(
                f"MANUAL VERIFICATION REQUIRED. Nothing failed among the {len(subset)} selected check(s) "
                f"({', '.join(subset)}), but {unverified} item(s) could not be checked automatically. {SUBSET_NOTE}"
            )
        else:
            print(
                f"MANUAL VERIFICATION REQUIRED. Nothing failed, but {unverified} item(s) could not be checked "
                f"automatically. Confirm each one above before registering {project_id} in Boskos."
            )
        status = EXIT_UNVERIFIED
    else:
        if subset:
            print(f"ALL {len(subset)} SELECTED CHECK(S) PASSED ({', '.join(subset)}) on {project_id}. {SUBSET_NOTE}")
        else:
            print(f"ALL CHECKS PASSED. Project {project_id} is provisioned as the prerequisites describe.")
        status = EXIT_OK
    print("-" * 80 + "\n")
    return status


def check_toolchain(needs_gh: bool = True, needs_gcloud: bool = True) -> List[str]:
    """Reasons the checks below cannot be trusted, before any of them run.

    `needs_gh` is whether a selected check reads GitHub (GITHUB_CHECKS): the
    pool-state scan's identity has no `gh` credential and asks for none of
    those checks, so demanding one would stop it at the door for nothing.
    `needs_gcloud` is the same for GCP (GCP_CHECKS): `--checks
    codebase_mapping` alone reads no GCP and runs without a credential.

    A missing binary or no credential at all would leave every check reporting
    its resource as unreadable, which is exit 2 and a screenful of warnings
    naming resources when the real answer is one line about the toolchain. Catch
    those here and say that instead.

    Two cases get past this and are caught per-check by _record_unreadable(),
    which files them the same way for the same reason. A credential that is
    present and holds no IAM on the project being verified is invisible here by
    definition. So is one that has expired: `gcloud auth list` reads the local
    credential store without contacting the network, so a revoked refresh token
    still prints as ACTIVE and only the calls that follow fail.
    """
    blockers = []
    if needs_gcloud:
        # An empty active-account list is exit 0 with no output, not an error, so
        # the logged-out case has to be read off stdout rather than the return code.
        rc, out, err = run_cmd(["gcloud", "auth", "list", "--format=value(account)", "--filter=status:ACTIVE"])
        if rc == 127:
            blockers.append("gcloud is not on PATH; every GCP check would report its resource as absent")
        elif rc == TIMED_OUT_RC and DEADLINE_CUT in err:
            # Cut by the run's deadline; a probe that ran out its own ceiling
            # falls through and is named as the stall it was.
            blockers.append(f"{DEADLINE_PASSED_TOOLCHAIN} ({err.strip()})")
        elif rc != 0:
            blockers.append(f"gcloud auth list failed: {err.strip()}")
        elif not out.strip():
            blockers.append("gcloud has no active credential; every GCP check would report its resource as absent")

    if needs_gh:
        rc, _, err = run_cmd(["gh", "auth", "status"])
        if rc == 127:
            blockers.append("gh is not on PATH; every GitHub check would report its resource as absent")
        elif rc == TIMED_OUT_RC and DEADLINE_CUT in err:
            blockers.append(f"{DEADLINE_PASSED_TOOLCHAIN} ({err.strip()})")
        elif rc != 0:
            blockers.append(f"gh is not authenticated: {err.strip()}")
    return blockers


def verify_project(
    project_id: str,
    app_id: Optional[int] = None,
    location: str = "us-central1",
    repo_membership_confirmed: bool = False,
    checks: Optional[List[str]] = None,
    report_path: Optional[Path] = None,
    deadline_seconds: Optional[float] = None,
) -> int:
    global _RUN_DEADLINE
    selected = checks if checks is not None else list(DEFAULT_CHECKS)
    deadline = time.monotonic() + deadline_seconds if deadline_seconds is not None else None
    _RUN_DEADLINE = deadline
    blockers = check_toolchain(
        needs_gh=bool(GITHUB_CHECKS.intersection(selected)), needs_gcloud=bool(GCP_CHECKS.intersection(selected))
    )
    if blockers:
        print("\n" + "=" * 80)
        print(f" Pre-flight Onboarding Verification: {project_id}")
        print("=" * 80 + "\n")
        for b in blockers:
            print(f"[?] {b}")
        print(
            f"\nMANUAL VERIFICATION REQUIRED. Nothing was checked, so nothing is known "
            f"about {project_id}. Fix the above and re-run.\n"
        )
        if report_path is not None:
            # Nothing ran, so nothing is reported: a document with no checks
            # is the scan's "not checked", with the blockers as the reason --
            # reads that did not happen, so the report lists them under unread.
            results = [
                CheckResult(CHECK_DISPLAY_NAMES.get(check_id, check_id), True, "Not checked", warnings=[Unread(b) for b in blockers], read=False)
                for check_id in selected
            ]
            for result, check_id in zip(results, selected):
                result.check_id = check_id
            _write_report(report_path, project_id, results)
        return EXIT_UNVERIFIED
    results = run_checks(project_id, app_id, location, repo_membership_confirmed, checks, deadline)
    status = report(project_id, results, selected=checks)
    if report_path is not None:
        # After the console verdict: an unwritable path must not throw a
        # completed run away or turn its exit code into "do not register".
        _write_report(report_path, project_id, results)
    return status


def _write_report(report_path: Path, project_id: str, results: List[CheckResult]) -> None:
    try:
        report_path.write_text(json.dumps(report_document(project_id, results), indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"\n[?] --report {report_path} could not be written ({exc}); the verdict above stands", file=sys.stderr)


def main() -> int:
    parser = _Parser(
        description="Verify CI pool project prerequisites before Boskos registration.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Exit codes:\n"
            "  0  every prerequisite checked and passed\n"
            "  1  a prerequisite failed -- do not register this project\n"
            "  2  nothing failed, but something could not be checked automatically\n"
            " 64  bad command line. Note that Python exits 2, not 64, when the\n"
            "     script path itself does not exist -- that happens before this\n"
            "     file runs, so a caller must check the path separately.\n"
        ),
    )
    parser.add_argument("--project-id", required=True, help="GCP project ID to verify (e.g. kube-agents-evals-3)")
    parser.add_argument(
        "--app-id",
        type=int,
        default=None,
        help="GitHub App ID (default: the project's row in hack/eval/minter-apps.txt, with that row's KMS key version)",
    )
    parser.add_argument("--location", default="us-central1", help="GCP region/location (default: us-central1)")
    parser.add_argument(
        "--confirmed-repo-in-app-installation",
        action="store_true",
        help=(
            "Record that you have opened the GitHub App's installation settings page on github.com and "
            "seen gke-agentic/<project>-infra, and gke-agentic/<project>-project beside it, in its repository list. This script cannot read that list "
            "itself -- doing so needs a token authorized to the App, which an operator PAT cannot be -- so "
            "without this flag that one item reports as unverified and the run exits 2. Pass it only after "
            "actually looking; the URL is printed in the warning. The summary still marks the item "
            "operator-confirmed rather than machine-checked."
        ),
    )
    parser.add_argument(
        "--checks",
        help=(
            "Comma-separated check ids to run instead of every check: "
            + ", ".join(CHECK_IDS)
            + ". The hourly pool-state scan asks for "
            + ",".join(POOL_STATE_CHECKS)
            + "."
        ),
    )
    parser.add_argument(
        "--report",
        type=Path,
        help=(
            "Also write the results as JSON here: one record per check, by id, with a stable id, "
            "what was observed and the repair for every finding (docs/ci-health.md, The pool-state scan). "
            "The console output is unchanged."
        ),
    )
    parser.add_argument(
        "--deadline-seconds",
        type=_finite_seconds,
        help=(
            "Stop starting checks this many seconds in; a check not started by then is reported as not "
            "checked. For a caller with its own ceiling (the pool-state scan), so one hung read does not "
            "cost the report every verdict the run did reach."
        ),
    )
    args = parser.parse_args()
    try:
        checks = parse_checks(args.checks)
    except ValueError as exc:
        parser.error(str(exc))
    return verify_project(
        args.project_id, args.app_id, args.location, args.confirmed_repo_in_app_installation, checks, args.report,
        args.deadline_seconds,
    )


if __name__ == "__main__":
    sys.exit(main())
