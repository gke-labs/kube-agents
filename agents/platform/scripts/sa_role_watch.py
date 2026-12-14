#!/usr/bin/env python3
"""sa_role_watch.py - say in chat when one of the install's Google service accounts holds a role it should not.

The install grants the agent's Google service account the ``read-only``
permission set: viewer roles and nothing that can create or change a cluster.
The installer warns when a ``custom`` set names an admin role, but only at the
moment the roles are chosen. A role granted later, by hand or by another tool,
goes unnoticed, and it is what the Google-hosted GKE MCP server acts with, since
the agent container calls it on that account's credentials: an account holding
``roles/container.admin`` let it create a cluster no pull request ever proposed
(#2941, #2935).

This is a ``no_agent`` entry on the Platform Agent's roster. The tick prompts
no model. Each tick:

1. reads the identities to check from the management cluster: the
   ``PlatformAgent`` in this namespace names the Kubernetes ServiceAccount the
   agent and broker pods run as, whose ``iam.gke.io/gcp-service-account``
   annotation is the Google service account the agent container's own
   application-default credentials resolve to, and the CR's
   ``spec.security.workloadIdentityFederation`` names the one the credential
   broker impersonates when federation is armed. Without federation the broker
   runs on the annotation's account too, because both pods share the
   ServiceAccount. With federation armed, an absent annotation is said once:
   the agent container then has no Google credential of its own. With no
   annotation, declaration or federation there is no account to check, and
   the tick reports a check failure, once. The account the PlatformAgent itself
   declares in ``spec.security.serviceAccountAnnotations`` stays checked
   whatever the live ServiceAccount says, since a namespace admin can edit
   the annotation; a live annotation that is absent, names another account or
   is not an email is said once, and again when it agrees. The rest of the install's Google
   identities are checked too (``read_other_identities``): each scoped pool
   account in the project it is mapped to as well, allowed no role at all;
   with Chat on, the Google Chat account (not in its own project, which the
   agent can't read; said once); and every ServiceAccount in the agent's
   namespace and its profiles namespace whose Workload Identity annotation
   names a Google service account, with the roles ``HELPER_BASELINES`` names
   for a helper in the agent's namespace allowed beside the read-only set;
2. lists the projects: the management project and the resolved
   ``spec.scope`` set the cluster-agent reconcile snapshots
   (``fleet_scope_targets``), or the management project alone when no scope is
   declared;
3. per project, reads ``gcloud projects get-iam-policy`` and keeps every role
   bound to one of those accounts that the account may not hold:
   ``READ_ONLY_ROLES`` for most, plus a helper's baseline, and nothing for a
   scoped pool account;
4. diffs that against the ledger the previous tick left. Chat hears a role on
   the tick it first appears and again when it goes, and a role still held is
   said again once a day, on the first tick from ``REMIND_HOUR_UTC``, as
   ``kanban-board-health`` repeats a card still blocked: a grant said once can be
   missed, and one line in chat should not be the only word on it. Any other
   tick on which nothing changed prints nothing. A project whose policy could not be read keeps its
   last answer, since absence of evidence is not removal, and its failure is
   said once and its recovery once.

Every ``gcloud`` and ``kubectl`` call runs in the shell sandbox through
``sandbox_exec.run``, so the credential broker runs it with the credential it
holds, which does not depend on the agent pod's own Workload Identity binding.
Both ``gcloud`` verbs are on the broker's read allowlist
(``command_policy.GCLOUD_READ_COMMANDS``), and the ``read-only`` set carries
``roles/iam.securityReviewer``, which reads a project's policy. Nothing here
mutates anything.

What it cannot see. ``projects get-iam-policy`` returns the bindings on the
project itself. A role granted on a folder or the organisation above it, or to
a group the account is a member of, is not in that answer, and reading those
would take verbs the broker does not allow. A role bound to the ServiceAccount's
own Workload Identity principal (``principal://.../subject/ns/<ns>/sa/<ksa>``)
is in the answer but not checked: only Google service accounts are (#3450). A ``custom`` permission set chosen
on purpose is reported like any other grant beyond ``read-only``: nothing at
runtime knows which roles the installer was given.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

# Siblings in `$HERMES_HOME/scripts`, this script's own directory and therefore
# already on `sys.path` when the scheduler runs it as a plain subprocess.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleet_scope_targets  # noqa: E402
import gitops_workspace  # noqa: E402
import sandbox_exec  # noqa: E402

# --------------------------------------------------------------------------
# constants
# --------------------------------------------------------------------------

#: The `read-only` permission set, as `local.read_only_roles` in
#: terraform/examples/full-install/main.tf grants it. Written out because the
#: pod has no Terraform to read; tests/test_agent_iam_ceiling.py asserts this
#: equals the list that test pins, so the three cannot drift apart.
READ_ONLY_ROLES = (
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
)

# The billing export queries' job role (terraform/modules/kube-agents-iam,
# billing_export.tf): bigquery.jobs.create alone, under a fixed id owned by the
# job project or by the organisation. Expected, and so not reported, on the job
# project of an install whose PlatformAgent sets spec.integration.billingExport,
# and nowhere else. The match is on the name: what the role contains is not read.
BILLING_JOBS_ROLE_ID = "kubeAgentsBillingExportJobs"
BILLING_JOBS_ORGANISATION_ROLE = re.compile(rf"^organizations/[0-9]+/roles/{BILLING_JOBS_ROLE_ID}\Z")

PROFILES_DIR = "profiles"
PLATFORM_PROFILE = "platform"
CRON_DIR = "cron"
STATE_FILE_NAME = "sa_role_watch.json"
STATE_PATH_ENV = "SA_ROLE_WATCH_STATE"
STATE_SCHEMA_VERSION = 1
STATE_TMP_SUFFIX = ".tmp"

#: The management project: the watch's own override first, then the one the
#: operator sets on the agent container from spec.harness.projectID.
PROJECT_ENVS = ("SA_ROLE_WATCH_PROJECT", "GCP_PROJECT_ID")
CONFIG_PROJECT_ARGV = ("gcloud", "config", "get-value", "project")
#: The namespace the PlatformAgent and its ServiceAccount live in, as the
#: operator sets it on the agent container.
NAMESPACE_ENV = "KUBE_DEFAULT_NAMESPACE"
DEFAULT_NAMESPACE = "kubeagents-system"
PLATFORM_AGENT_RESOURCE = "platformagents.kubeagents.x-k8s.io"
SERVICE_ACCOUNT_RESOURCE = "serviceaccount"
SERVICE_ACCOUNTS_RESOURCE = "serviceaccounts"
WORKLOAD_IDENTITY_ANNOTATION = "iam.gke.io/gcp-service-account"
#: The namespace profile work runs in, beside the agent's: profileNamespaceSuffix
#: in k8s-operator/internal/controller/agentprofile_namespace.go.
PROFILES_NAMESPACE_SUFFIX = "-profiles"
#: The LiteLLM gateway's ServiceAccount, as the chart's default
#: (litellm.vertex.serviceAccountName) and Terraform's local.litellm_ksa name it.
LITELLM_SERVICE_ACCOUNT = "kubeagents-litellm"
#: Roles a helper's Google service account holds by design, beyond the
#: read-only set, keyed by the name of the ServiceAccount in the agent's own
#: namespace that names it. LiteLLM's grant is made on the Vertex AI serving
#: project, which only the chart's values carry: it is checked there only when
#: that is the management project or in the scope. Written out as
#: READ_ONLY_ROLES is; tests/test_agent_iam_ceiling.py ties each to the grant in
#: terraform/examples/full-install/main.tf.
HELPER_BASELINES = {
    LITELLM_SERVICE_ACCOUNT: ("roles/aiplatform.user",),
}
#: A helper's ServiceAccount under another name, by the label the chart puts
#: on it: the chart creates LiteLLM's under litellm.vertex.serviceAccountName,
#: so a renamed one is still LiteLLM's and keeps its baseline.
HELPER_LABEL = "app.kubernetes.io/name"
HELPER_BY_LABEL = {"litellm": LITELLM_SERVICE_ACCOUNT}
#: A scoped pool account holds no grant of its own (its description in
#: terraform/modules/kube-agents-iam/scoped_pool.tf): any role on it is drift,
#: a read-only one included.
SCOPED_POOL_ALLOWED_ROLES: tuple[str, ...] = ()

#: Where each identity comes from, as the chat line names it.
AGENT_POD_SOURCE = "agent pod"
BROKER_SOURCE = "credential broker"
CR_ANNOTATION_SOURCE = "declared by the PlatformAgent"
SCOPED_POOL_SOURCE = "scoped pool account"
CHAT_SOURCE = "Google Chat account"
#: How a policy member names a service account. A deleted account's binding
#: reads `deleted:serviceAccount:...` and so never matches: nothing holds it.
SERVICE_ACCOUNT_MEMBER_PREFIX = "serviceAccount:"

#: Each project's policy is one gcloud process at the credential broker, whose
#: slots are shared with kanban workers; four at a time is the width
#: stall_watch.py's and cluster_agent_reconcile.py's listing pools use.
POLICY_WORKERS = 4
KUBECTL_TIMEOUT_SECONDS = 60
PROJECT_LOOKUP_TIMEOUT_SECONDS = 30
POLICY_TIMEOUT_SECONDS = 60
STDERR_EXCERPT_CHARS = 300

WATCH_NAME = "Service account role watch"
DRIFT_PREFIX = f"⚠️ **{WATCH_NAME}:**"
CLEARED_PREFIX = f"✅ **{WATCH_NAME}:**"
CHECK_FAILED_PREFIX = f"⚠️ **{WATCH_NAME} — check failed:**"
CHECK_RECOVERED_LINE = f"✅ **{WATCH_NAME}** — the check runs again."
PROJECT_UNREAD_PREFIX = f"⚠️ **{WATCH_NAME} — project not checked:**"
PROJECT_RECOVERED_PREFIX = f"✅ **{WATCH_NAME}** — checked again:"
UNWATCHED_PREFIX = f"ℹ️ **{WATCH_NAME}:**"
SCOPE_RECOVERED_LINE = f"✅ **{WATCH_NAME}** — every project in the scope is checked again."
DRIFT_ADVICE = (
    "These are outside the read-only set: anything running on this account can use them without "
    "a pull request. Remove them unless they were granted on purpose."
)
# A scoped pool account may hold no project role at all, a read-only one
# included, so DRIFT_ADVICE's "outside the read-only set" would be false.
NO_ROLE_DRIFT_ADVICE = (
    "This account should hold no project role of its own: anything running on it can use these "
    "without a pull request. Remove them unless they were granted on purpose."
)
NO_ANNOTATION_NOTE = (
    f"ℹ️ **{WATCH_NAME}:** the agent's ServiceAccount `{{account}}` carries no "
    f"`{WORKLOAD_IDENTITY_ANNOTATION}` annotation, so the agent container has no Google credential "
    "of its own; only the credential broker's account is checked."
)
ANNOTATION_MISMATCH_NOTE = (
    f"ℹ️ **{WATCH_NAME}:** the agent's ServiceAccount `{{account}}` names {{live}} for Workload Identity, "
    "but the PlatformAgent's `spec.security.serviceAccountAnnotations` names `{cr}`; that account is still checked."
)
ANNOTATION_AGREES_NOTE = (
    f"ℹ️ **{WATCH_NAME}:** the agent's ServiceAccount `{{account}}` names `{{cr}}` for Workload Identity again, "
    "as the PlatformAgent does."
)
ANNOTATION_RESTORED_NOTE = (
    f"ℹ️ **{WATCH_NAME}:** the agent's ServiceAccount `{{account}}` names `{{email}}` for Workload "
    "Identity again; that account is checked too."
)
LEDGER_KEY_SEPARATOR = "|"
CONDITIONAL_SUFFIX = " (conditional)"
# The two public principals: a role bound to either is held by every account,
# the agent's included, so it is named for each checked account and marked.
PUBLIC_MEMBERS = frozenset({"allusers", "allauthenticatedusers"})
PUBLIC_SUFFIX = " (public)"
#: Over-cap projects a scope note names before counting the rest.
MAX_PROJECTS_IN_NOTE = 8
# A role still held is said again on the first tick from this hour each UTC
# day. 12:00 for the reason kanban-board-health fires at 12:35: an earlier UTC
# hour is the middle of the night in the US.
REMIND_HOUR_UTC = 12
CHAT_PROJECT_NOTE = (
    f"ℹ️ **{WATCH_NAME}:** the Google Chat account `{{email}}` is checked in the management project and the "
    "scope, not in its own project `{project}`: the agent is given no role there to read that project's policy."
)
UNRESOLVED_SCOPE_NOTE = "folder, organisation or selector members the reconcile has not resolved are not checked"
#: What an account read off the ServiceAccount or the CR must look like before
#: it is checked or named in chat: those values are whatever whoever can patch
#: them writes, and a backtick or newline would leave the line's code span.
ACCOUNT_EMAIL_PATTERN = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+$")
#: Characters kept out of a tool's error text before chat quotes it.
CHAT_UNSAFE_CHARS = str.maketrans({"`": "'"})
#: The ledger's record of an annotation that was read and absent.
ANNOTATION_ABSENT = ""
#: The ledger's record of a live annotation that is set but not an email
#: (never a valid email, so it cannot equal a declared account).
ANNOTATION_INVALID = "<not an email>"
ANNOTATION_INVALID_SHOWN = "a value that is not a service account email"
#: The ledger's key for a scope that could not be read, beside the projects.
SCOPE_ERROR_KEY = "spec.scope"

# --------------------------------------------------------------------------
# sandbox reads
# --------------------------------------------------------------------------


def run_sandbox(argv: list[str], *, timeout: float) -> subprocess.CompletedProcess:
    """One hop into the shell sandbox; nothing from this environment crosses."""
    return sandbox_exec.run(argv, timeout=timeout, check=False)


def stderr_excerpt(text: str | None) -> str:
    """One line of a tool's error output, short, with nothing in it that could
    end a chat line's formatting."""
    return " ".join((text or "").split()).translate(CHAT_UNSAFE_CHARS)[:STDERR_EXCERPT_CHARS]


def failure_text(exc: BaseException) -> str:
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"timed out after {int(exc.timeout)}s"
    if isinstance(exc, RuntimeError):
        return stderr_excerpt(str(exc))
    return stderr_excerpt(f"{type(exc).__name__}: {exc}")


def read_json(argv: list[str], *, timeout: float):
    r = run_sandbox(argv, timeout=timeout)
    what = " ".join(argv[:3])
    if r.returncode != 0:
        raise RuntimeError(f"{what} exited {r.returncode}: {stderr_excerpt(r.stderr)}")
    try:
        return json.loads(r.stdout or "null")
    except ValueError as exc:
        raise RuntimeError(f"{what} returned unparsable output: {exc}") from exc


def namespace() -> str:
    return os.environ.get(NAMESPACE_ENV, "").strip() or DEFAULT_NAMESPACE


def management_project() -> str | None:
    for name in PROJECT_ENVS:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    r = run_sandbox(list(CONFIG_PROJECT_ARGV), timeout=PROJECT_LOOKUP_TIMEOUT_SECONDS)
    return r.stdout.strip() or None


def read_platform_agent(ns: str) -> dict:
    """The install's PlatformAgent, read once per tick. Raises when the
    management cluster cannot answer or holds none."""
    listed = read_json(
        ["kubectl", "get", PLATFORM_AGENT_RESOURCE, "-n", ns, "-o", "json"], timeout=KUBECTL_TIMEOUT_SECONDS
    )
    items = (listed or {}).get("items") or []
    if not items:
        raise RuntimeError(f"no PlatformAgent in namespace {ns}")
    # A webhook admits one PlatformAgent per cluster; the first is the install.
    return items[0]


def read_identities(ns: str, agent: dict) -> tuple[dict[str, list[str]], str, str | None, str | None, bool]:
    """The accounts to check, each with where it comes from, plus the agent's
    ServiceAccount, the annotation it carries (None when absent or not an
    email), the account the PlatformAgent declares (None when it declares
    none), and whether the live annotation is set to a value that is not an
    email. Raises when nothing names an account to check, or when a value the
    check would rely on is not an email."""
    security = (agent.get("spec") or {}).get("security") or {}
    account = security.get("serviceAccountName") or (agent.get("metadata") or {}).get("name") or ""
    if not account:
        raise RuntimeError(f"the PlatformAgent in namespace {ns} names no ServiceAccount")
    sa = read_json(
        ["kubectl", "get", SERVICE_ACCOUNT_RESOURCE, account, "-n", ns, "-o", "json"], timeout=KUBECTL_TIMEOUT_SECONDS
    )
    annotated = (((sa or {}).get("metadata") or {}).get("annotations") or {}).get(WORKLOAD_IDENTITY_ANNOTATION, "").strip() or None
    # The PlatformAgent's own record of the agent's account: a namespace admin
    # can edit the live ServiceAccount's annotation, and removing it must not
    # drop the agent's account from the watch.
    declared = str((security.get("serviceAccountAnnotations") or {}).get(WORKLOAD_IDENTITY_ANNOTATION) or "").strip() or None

    # Federation is armed only with both fields set (credential_proxy_manifests.go
    # refuses a half-filled block); otherwise the broker uses the metadata
    # server, and so the annotation's account, like the agent pod.
    wif = security.get("workloadIdentityFederation") or {}
    federated = (wif.get("serviceAccountEmail") or "").strip() if (wif.get("audience") or "").strip() else ""

    for value, where in ((declared, f"spec.security.serviceAccountAnnotations[{WORKLOAD_IDENTITY_ANNOTATION}]"),
                         (federated, "spec.security.workloadIdentityFederation.serviceAccountEmail")):
        if value and not ACCOUNT_EMAIL_PATTERN.match(value):
            raise RuntimeError(f"{where} is not a service account email; nothing was checked")
    # A live annotation a namespace admin set to junk names no account. With
    # the PlatformAgent declaring one, that is a disagreement the tick reports,
    # and the declared account is still checked; without one, nothing is left
    # to check against, so the check fails as before.
    invalid_live = bool(annotated) and not ACCOUNT_EMAIL_PATTERN.match(annotated)
    if invalid_live:
        if not declared:
            raise RuntimeError(
                f"the ServiceAccount's {WORKLOAD_IDENTITY_ANNOTATION} annotation is not a service account email; nothing was checked"
            )
        annotated = None
    identities: dict[str, list[str]] = {}
    if annotated:
        identities.setdefault(annotated.lower(), []).append(AGENT_POD_SOURCE)
    if declared and declared.lower() != (annotated or "").lower():
        identities.setdefault(declared.lower(), []).append(CR_ANNOTATION_SOURCE)
    broker = federated or annotated
    if broker:
        identities.setdefault(broker.lower(), []).append(BROKER_SOURCE)
    if not identities:
        raise RuntimeError(
            f"neither the ServiceAccount {ns}/{account} nor the PlatformAgent names a Google service account"
        )
    return identities, f"{ns}/{account}", annotated, (declared.lower() if declared else None), invalid_live


class Watched:
    """One account the watch checks: where it comes from, the roles it may
    hold without being reported, and where it is checked. With no projects
    given it is checked in every project the agent's own accounts are (the
    management project and the scope); with projects given, in those."""

    def __init__(self, sources: list[str], allowed, projects=None, every_base=None):
        self.sources = list(sources)
        self.allowed = frozenset(allowed)
        self.every_base = projects is None if every_base is None else every_base
        self.extras = set(projects or ())

    def merge(self, other: "Watched") -> None:
        # An account named twice is checked by the stricter rule, in every
        # project either names.
        self.sources += [s for s in other.sources if s not in self.sources]
        self.allowed &= other.allowed
        self.every_base = self.every_base or other.every_base
        self.extras |= other.extras

    def checked_in(self, project: str, base_projects: set[str]) -> bool:
        return (self.every_base and project in base_projects) or project in self.extras


def read_only_as_mapped(key: str, watch: dict[str, Watched], base_projects: set[str]) -> bool:
    """Whether a ledger row's project is read only because its account is
    mapped there (a scoped pool account's own project), not as part of the
    management project or the scope."""
    email, _, project = key.partition(LEDGER_KEY_SEPARATOR)
    return email in watch and project in watch[email].extras and project not in base_projects


def chat_account(agent: dict) -> tuple[str, str]:
    """The Google Chat account the broker impersonates and the project it
    lives in, when Chat is switched on and in a project of its own (the CR
    carries the account only then); ("", "") otherwise, and for an account
    that doesn't match ACCOUNT_EMAIL_PATTERN, which is neither checked nor
    named in chat."""
    chat = ((agent.get("spec") or {}).get("integration") or {}).get("googleChat") or {}
    email = str(chat.get("serviceAccountEmail") or "").strip()
    if not chat.get("enabled") or not email or not ACCOUNT_EMAIL_PATTERN.match(email):
        return "", ""
    return email, str(chat.get("projectId") or "").strip()


def read_other_identities(ns: str, agent: dict, agent_account: str, management: str) -> dict[str, Watched]:
    """The accounts beyond the agent's own two that the install names.

    From the PlatformAgent, which a namespace admin cannot edit away: each
    scoped pool account (``spec.security.scopedServiceAccountPool``), checked
    in the project it is mapped to as well as the management project and the
    scope, and allowed no role at all, since it holds no grant of its own
    (listed whether or not the pool is switched on: the agent can mint its
    token once it is); and, with Chat switched on, the Google Chat account the
    broker impersonates (``spec.integration.googleChat.serviceAccountEmail``),
    checked in the management project and the scope. Not in its own project:
    the agent is given no role there, so its policy can't be read
    (CHAT_PROJECT_NOTE says so once).

    From what the install renders: every ServiceAccount in the agent's
    namespace and its profiles namespace whose Workload Identity annotation
    names a Google service account, checked like the agent's own, with any
    role ``HELPER_BASELINES`` names for an account of that name in the
    agent's own namespace allowed too. These only add to the
    set: an annotation removed takes away only the account it alone named. A
    value that is not a service account email holds no role and is skipped."""
    spec = agent.get("spec") or {}
    found: dict[str, Watched] = {}

    def add(email: str, watched: Watched) -> None:
        email = (email or "").strip()
        if not email or not ACCOUNT_EMAIL_PATTERN.match(email):
            return
        key = email.lower()
        if key in found:
            found[key].merge(watched)
        else:
            found[key] = watched

    pool = ((spec.get("security") or {}).get("scopedServiceAccountPool") or {}).get("serviceAccounts") or []
    for entry in pool:
        project = str((entry or {}).get("projectId") or "").strip()
        if project:
            add(
                str(entry.get("serviceAccountEmail") or ""),
                Watched([SCOPED_POOL_SOURCE], SCOPED_POOL_ALLOWED_ROLES, {project}, every_base=True),
            )
    chat_email, _ = chat_account(agent)
    if chat_email:
        add(chat_email, Watched([CHAT_SOURCE], READ_ONLY_ROLES))

    for where in (ns, ns + PROFILES_NAMESPACE_SUFFIX):
        accounts = read_json(
            ["kubectl", "get", SERVICE_ACCOUNTS_RESOURCE, "-n", where, "-o", "json"], timeout=KUBECTL_TIMEOUT_SECONDS
        )
        for sa in (accounts or {}).get("items") or []:
            meta = sa.get("metadata") or {}
            name = str(meta.get("name") or "")
            if f"{where}/{name}" == agent_account:
                continue
            email = str((meta.get("annotations") or {}).get(WORKLOAD_IDENTITY_ANNOTATION) or "")
            helper = name if name in HELPER_BASELINES else HELPER_BY_LABEL.get(str((meta.get("labels") or {}).get(HELPER_LABEL) or ""), "")
            baseline = HELPER_BASELINES.get(helper, ()) if where == ns else ()
            add(email, Watched([f"ServiceAccount {where}/{name}"], (*READ_ONLY_ROLES, *baseline)))
    return found


def read_billing_job_project(agent: dict) -> str | None:
    """The job project of the install's billing setting, or None when it sets none."""
    integration = (agent.get("spec") or {}).get("integration") or {}
    job_project = (integration.get("billingExport") or {}).get("jobProject")
    return job_project if isinstance(job_project, str) and job_project else None


def billing_jobs_role_expected(role: str, project: str, job_project: str | None) -> bool:
    """Whether `role`, bound on `project`, is the billing setting's job role where it belongs."""
    if not job_project or project != job_project:
        return False
    return role == f"projects/{job_project}/roles/{BILLING_JOBS_ROLE_ID}" or bool(
        BILLING_JOBS_ORGANISATION_ROLE.match(role)
    )


def projects_to_check(management: str) -> tuple[list[str], str | None, bool, set[str]]:
    """The management project and the declared scope's projects, and a note
    naming what the scope leaves unchecked (the management project is always
    checked).

    A project the reconcile could not read (`denied`, `unreachable`, or not yet
    resolved on a fresh install) is still checked: its cluster listing failing
    says nothing about whether its policy can be read, and a failure is named
    like any other. A project past the scope's `maxProjects` is not, since the
    cap is the operator's bound on how many projects a tick touches; the note
    names them instead.

    The set is the projects past the cap: an account mapped to one (a scoped
    pool account) is not checked there either, so the cap holds.

    The flag says whether the list is the whole scope. A scope that could not
    be read, or that the reconcile has not resolved in full, is not: a project
    missing from it this tick may be back next tick, so its recorded rows are
    held rather than said to be no longer checked."""
    try:
        targets = fleet_scope_targets.declared_scope_targets()
    except fleet_scope_targets.ScopeRenderUnreadable as exc:
        return [management], stderr_excerpt(str(exc)), False, set()
    if targets is None:
        return [management], None, True, set()
    unread = [p for p, outcome in targets.unread if p != fleet_scope_targets.UNRESOLVED_SCOPE_ROW]
    over_cap = [p for p, outcome in targets.unread if outcome == fleet_scope_targets.OUTCOME_OVER_CAP]
    checked = [p for p in [*targets.projects, *unread] if p not in over_cap]
    # The snapshot lists the management project by id, first. A management
    # project the operator was given by number would otherwise be read twice
    # and every drift in it said twice, under each spelling.
    if not (management.isdigit() and targets.projects):
        checked.insert(0, management)
    notes = []
    complete = True
    if targets.note or any(p == fleet_scope_targets.UNRESOLVED_SCOPE_ROW for p, _ in targets.unread):
        notes.append(UNRESOLVED_SCOPE_NOTE)
        complete = False
    if over_cap:
        # Plain text: the note is posted inside the failure line's code span.
        shown = ", ".join(sorted(over_cap[:MAX_PROJECTS_IN_NOTE]))
        rest = len(over_cap) - MAX_PROJECTS_IN_NOTE
        notes.append(f"{len(over_cap)} project(s) past the scope's maxProjects are not checked: {shown}" + (f" and {rest} more" if rest > 0 else ""))
    return list(dict.fromkeys(checked)), "; ".join(notes) or None, complete, set(over_cap)


def roles_beyond_read_only(
    policy: dict,
    emails: set[str],
    *,
    project: str = "",
    billing_job_project: str | None = None,
    allowed_by_email: dict[str, frozenset] | None = None,
    billing_emails: set[str] | None = None,
) -> dict[str, set[str]]:
    """Per account, each role bound to it that the read-only set lacks. A
    conditional binding is marked as one, since the grant then holds only
    where the condition does; its title is free text whoever sets the policy
    writes, so it stays out of a line chat posts. A role bound to ``allUsers``
    or ``allAuthenticatedUsers`` is held by every account, so it is named for
    each checked account and marked public. An account in
    ``allowed_by_email`` may hold the roles named there instead of the
    read-only set. The billing setting's job role is expected only of the
    accounts in ``billing_emails`` (every checked account when None): the
    agent's own, which run the export's jobs."""
    default = frozenset(READ_ONLY_ROLES)
    allowed = {e: (allowed_by_email or {}).get(e, default) for e in emails}
    members = {(SERVICE_ACCOUNT_MEMBER_PREFIX + e).lower(): e for e in emails}
    found: dict[str, set[str]] = {}
    for binding in (policy or {}).get("bindings") or []:
        role = binding.get("role") or ""
        if not role or all(role in allowed[e] for e in emails):
            continue
        # A conditional or public binding of the job role is still reported.
        billing_expected = (
            not binding.get("condition")
            and billing_jobs_role_expected(role, project, billing_job_project)
            and not any(str(member).lower() in PUBLIC_MEMBERS for member in binding.get("members") or [])
        )
        label = f"{role}{CONDITIONAL_SUFFIX}" if binding.get("condition") else role
        for member in binding.get("members") or []:
            if str(member).lower() in PUBLIC_MEMBERS:
                for email in emails:
                    if role not in allowed[email]:
                        found.setdefault(email, set()).add(label + PUBLIC_SUFFIX)
                continue
            email = members.get(str(member).lower())
            if billing_expected and email and (billing_emails is None or email in billing_emails):
                continue
            if email and role not in allowed[email]:
                found.setdefault(email, set()).add(label)
    return found


def read_project(
    project: str,
    emails: set[str],
    billing_job_project: str | None = None,
    allowed_by_email: dict[str, frozenset] | None = None,
    billing_emails: set[str] | None = None,
) -> dict[str, set[str]]:
    policy = read_json(
        ["gcloud", "projects", "get-iam-policy", project, "--format=json"], timeout=POLICY_TIMEOUT_SECONDS
    )
    return roles_beyond_read_only(
        policy,
        emails,
        project=project,
        billing_job_project=billing_job_project,
        allowed_by_email=allowed_by_email,
        billing_emails=billing_emails,
    )


# --------------------------------------------------------------------------
# ledger
# --------------------------------------------------------------------------


def empty_state() -> dict:
    return {
        "version": STATE_SCHEMA_VERSION,
        "roles": {},
        "said_on": {},
        "project_errors": {},
        "check_error": None,
        "annotation": None,
        "annotation_mismatch": None,
        "chat_uncovered": None,
        "own_project_rows": [],
        "updated_at": None,
    }


def load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return empty_state()
    if not isinstance(data, dict) or data.get("version") != STATE_SCHEMA_VERSION:
        return empty_state()
    state = empty_state()
    state.update({k: data.get(k, v) for k, v in state.items()})
    return state


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + STATE_TMP_SUFFIX)
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


def ledger_key(email: str, project: str) -> str:
    return f"{email}{LEDGER_KEY_SEPARATOR}{project}"


def code_list(items) -> str:
    return ", ".join(f"`{i}`" for i in sorted(items))


# --------------------------------------------------------------------------
# tick
# --------------------------------------------------------------------------


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def tick(state_path: Path, *, dry_run: bool) -> list[str]:
    clock = utc_now()
    now = clock.isoformat(timespec="seconds")
    today = clock.date().isoformat()
    remind = clock.hour >= REMIND_HOUR_UTC
    state = load_state(state_path)
    lines: list[str] = []

    def check_failed(exc: BaseException) -> list[str]:
        # The ledger's rows are kept as they are: nothing was read.
        text = failure_text(exc)
        if state.get("check_error") != text:
            lines.append(f"{CHECK_FAILED_PREFIX} `{text}`")
        state["check_error"] = text
        state["updated_at"] = now
        if not dry_run:
            save_state(state_path, state)
        return lines

    try:
        management = management_project()
        if not management:
            raise RuntimeError(f"no GCP project: set {PROJECT_ENVS[0]} or configure gcloud in the sandbox")
        agent = read_platform_agent(namespace())
        identities, account, annotated, declared, invalid_live = read_identities(namespace(), agent)
        others = read_other_identities(namespace(), agent, account, management)
        billing_job_project = read_billing_job_project(agent)
        projects, scope_note, scope_complete, over_cap = projects_to_check(management)
    except Exception as exc:  # noqa: BLE001 - a failed check is reported once, not raised every tick
        return check_failed(exc)

    watch = {email: Watched(sources, READ_ONLY_ROLES) for email, sources in identities.items()}
    for email, watched in others.items():
        if email in watch:
            watch[email].merge(watched)
        else:
            watch[email] = watched
    emails = set(watch)
    allowed_by_email = {email: w.allowed for email, w in watch.items()}
    # Every account is checked in the management project and the scope; a
    # scoped pool account in the project it is mapped to as well, unless that
    # project is past the scope's maxProjects, which bounds every account.
    base_projects = set(projects)
    for w in watch.values():
        w.extras -= over_cap
    projects = list(dict.fromkeys([*projects, *sorted(p for w in watch.values() for p in w.extras)]))
    agent_emails = set(identities)

    def emails_for(project: str) -> set[str]:
        return {email for email, w in watch.items() if w.checked_in(project, base_projects)}

    with ThreadPoolExecutor(max_workers=POLICY_WORKERS) as pool:
        futures = {
            project: pool.submit(read_project, project, emails_for(project), billing_job_project, allowed_by_email, agent_emails)
            for project in projects
        }
    # With the sandbox gone no project can be read, and one cause is one line,
    # not one per project (stall_watch.py's READ_FAILURES makes the same call).
    for future in futures.values():
        if isinstance(future.exception(), sandbox_exec.SandboxUnavailable):
            return check_failed(future.exception())

    if state.get("check_error"):
        lines.append(CHECK_RECOVERED_LINE)
    state["check_error"] = None

    # The annotation is said when it goes and when it comes back, not every
    # tick. The ledger keeps "" for absent and None before the first read, so a
    # first tick says it only when absent: present is the expected state.
    previous_annotation = state.get("annotation")
    # With the PlatformAgent naming the account, a live annotation that is
    # absent or names another is a disagreement, said once as one and once as
    # it ends, and the declared account stays checked either way.
    before_mismatch = state.get("annotation_mismatch")
    if declared:
        live = ANNOTATION_INVALID if invalid_live else (annotated or "").lower()
        # Both sides, so a declaration repointed while the live annotation
        # still disagrees is said too.
        mismatch = None if live == declared else f"{live or ANNOTATION_ABSENT}{LEDGER_KEY_SEPARATOR}{declared}"
        if mismatch is not None and mismatch != before_mismatch:
            # The invalid value itself stays out of chat: a namespace admin wrote it.
            shown = f"`{annotated}`" if annotated else (ANNOTATION_INVALID_SHOWN if invalid_live else "no account")
            lines.append(ANNOTATION_MISMATCH_NOTE.format(account=account, live=shown, cr=declared))
        elif mismatch is None and before_mismatch is not None:
            lines.append(ANNOTATION_AGREES_NOTE.format(account=account, cr=declared))
        elif mismatch is None and previous_annotation == ANNOTATION_ABSENT:
            # The annotation is back, by way of the PlatformAgent, after an
            # earlier tick said it was absent.
            lines.append(ANNOTATION_RESTORED_NOTE.format(account=account, email=annotated))
        state["annotation_mismatch"] = mismatch
    else:
        state["annotation_mismatch"] = None
        # A declaration withdrawn while the live annotation was absent leaves
        # the absence unsaid by the old path (the ledger already holds it), so
        # it is said here.
        if annotated is None and (previous_annotation != ANNOTATION_ABSENT or before_mismatch is not None):
            lines.append(NO_ANNOTATION_NOTE.format(account=account))
        elif annotated and previous_annotation == ANNOTATION_ABSENT:
            lines.append(ANNOTATION_RESTORED_NOTE.format(account=account, email=annotated))
    state["annotation"] = annotated or ANNOTATION_ABSENT

    # A Chat account in a project the agent can't read is said once, and again
    # only when the account or its project changes.
    chat_email, chat_project = chat_account(agent)
    uncovered = (
        f"{chat_email.lower()}{LEDGER_KEY_SEPARATOR}{chat_project}"
        if chat_email and chat_project and chat_project not in base_projects
        else None
    )
    if uncovered and uncovered != state.get("chat_uncovered"):
        lines.append(CHAT_PROJECT_NOTE.format(email=chat_email, project=chat_project))
    state["chat_uncovered"] = uncovered

    errors: dict[str, str] = {}
    if scope_note:
        errors[SCOPE_ERROR_KEY] = scope_note
    held = state.get("roles") or {}
    said_on = state.get("said_on") or {}
    roles: dict[str, list[str]] = {}
    for project, future in futures.items():
        try:
            found = future.result()
        except Exception as exc:  # noqa: BLE001 - one project's failure holds only its own rows
            errors[project] = failure_text(exc)
            for email in emails_for(project):
                key = ledger_key(email, project)
                if key in held:
                    roles[key] = held[key]
            continue
        for email in emails_for(project):
            key = ledger_key(email, project)
            now_held = sorted(found.get(email, ()))
            before = set(held.get(key) or ())
            added, gone = set(now_held) - before, before - set(now_held)
            # A role that left the ledger because the billing setting now
            # expects it is still held: it goes without a "no longer holds".
            if email in agent_emails:
                gone = {role for role in gone if not billing_jobs_role_expected(role, project, billing_job_project)}
            via = " and ".join(watch[email].sources)
            advice = DRIFT_ADVICE if watch[email].allowed else NO_ROLE_DRIFT_ADVICE
            if added:
                lines.append(
                    f"{DRIFT_PREFIX} `{email}` ({via}) holds {code_list(added)} in project `{project}`. {advice}"
                )
            if gone:
                lines.append(f"{CLEARED_PREFIX} `{email}` ({via}) no longer holds {code_list(gone)} in project `{project}`.")
            if added:
                said_on[key] = today
            elif now_held and remind and said_on.get(key) != today:
                lines.append(
                    f"{DRIFT_PREFIX} `{email}` ({via}) still holds {code_list(now_held)} in project `{project}`. "
                    f"{advice}"
                )
                said_on[key] = today
            if now_held:
                roles[key] = now_held
    # A recorded drift whose account or project is no longer checked (the
    # annotation was repointed, federation changed, the scope narrowed) is said
    # once as it leaves the ledger, so chat's last word is not a stale grant.
    # While the scope is read only in part, a project missing from it is held
    # instead: it is likely back next tick, and saying it left would re-announce
    # its drift as new when it returns.
    own_project_rows = set(state.get("own_project_rows") or ())
    for key, last in sorted(held.items()):
        email, _, project = key.partition(LEDGER_KEY_SEPARATOR)
        if key in roles or (project in futures and email in emails_for(project)):
            continue
        # Only a project read as part of the scope can drop out of a partial
        # read of it. A row read only because the account is mapped there (a
        # scoped pool account's own project) left because the mapping did.
        if email in watch and watch[email].every_base and not scope_complete and key not in own_project_rows:
            roles[key] = last
            continue
        lines.append(
            f"{UNWATCHED_PREFIX} `{email}` in project `{project}` is no longer checked; it held "
            f"{code_list(last)} when last read."
        )

    old_errors = state.get("project_errors") or {}
    for project, text in sorted(errors.items()):
        if old_errors.get(project) != text:
            lines.append(f"{PROJECT_UNREAD_PREFIX} `{project}`: `{text}`")
    recovered = sorted(p for p in old_errors if p not in errors and p in futures)
    if recovered:
        lines.append(f"{PROJECT_RECOVERED_PREFIX} {code_list(recovered)}.")
    if SCOPE_ERROR_KEY in old_errors and SCOPE_ERROR_KEY not in errors:
        lines.append(SCOPE_RECOVERED_LINE)

    state["roles"] = roles
    state["own_project_rows"] = sorted(key for key in roles if read_only_as_mapped(key, watch, base_projects))
    state["said_on"] = {key: day for key, day in said_on.items() if key in roles}
    state["project_errors"] = errors
    state["updated_at"] = now
    if not dry_run:
        save_state(state_path, state)
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="check and print; write no ledger")
    parser.add_argument(
        "--state",
        type=Path,
        help=f"ledger path (default: <home>/{PROFILES_DIR}/{PLATFORM_PROFILE}/{CRON_DIR}/{STATE_FILE_NAME}, or ${STATE_PATH_ENV})",
    )
    args = parser.parse_args(argv)
    agent_home = Path(gitops_workspace.agent_home())
    state_path = args.state or Path(
        os.environ.get(STATE_PATH_ENV) or agent_home / PROFILES_DIR / PLATFORM_PROFILE / CRON_DIR / STATE_FILE_NAME
    )
    lines = tick(state_path, dry_run=args.dry_run)
    if lines:
        print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
