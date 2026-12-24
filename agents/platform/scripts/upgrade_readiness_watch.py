#!/usr/bin/env python3
"""upgrade_readiness_watch.py - produce the upgrade readiness report when GKE
publishes a version the fleet would move to, without anyone asking.

The ``fleet-upgrade-verification`` skill's readiness report grades every
cluster on what would stop its next upgrade: a drain-blocking
PodDisruptionBudget, a fail-closed admission webhook with an unreachable
backend in the upgrade's path or able to refuse the control plane's bootstrap
RBAC writes, a maintenance exclusion covering the upgrade, node pools too far
below the target. Until this job existed it ran only when a user asked
for it in chat, so the fleet learned what an upgrade would break only when
someone thought to ask. This job runs once a day from the Platform Agent's
roster and asks the cheap half of the question first: which version is each
cluster's release channel offering now, and which clusters are below it. A
target version a cluster is below is *pending*. A pending version the ledger
has never seen is *new*, and a new version earns a readiness report at once.
After that the report is refreshed every ``REFRESH_DAYS_DEFAULT`` days (with
ten minutes of slack for the tick's own drift) while a cluster is still pending
it, and a version no cluster is pending any more is retired from the ledger
once every project that pended it has been read, or once a readiness run,
which lists every cluster of its project whether or not the table reached it,
shows every cluster pending it as no longer below it: a project the table did
not read keeps its clusters pending from the ledger, so a failed listing cannot
erase a version and have it come back as new. A report whose readiness reads graded none of a version's
pending clusters is written but not recorded, and the version is tried again
the next day, up to ``UNGRADED_ATTEMPTS_BEFORE_WEEKLY`` days in a row, after
which it is recorded as reported and stays on the weekly cadence until a
cluster is graded, so an unreachable cluster costs its project one sweep a
week rather than one a day and the daily ladder runs once, not every week; a cluster the script graded
``unknown`` counts as graded, since that is a verdict with its reason in the
table; "not read" is a cluster whose first kubectl read failed (the script
lists it under ``errors`` and grades it ``unknown`` for want of that read;
``unread_row``) or that the run returned nothing for; a row the second, webhook
read wrote (``read: webhooks``) is a graded ``unknown``, not an unread member,
and is listed apart; and a ``blocked`` verdict stands whatever the kubectl read did. A tick with nothing due prints only ``[SILENT]``.

Which clusters. The projects come from this pod, not from the sandbox:
``UPGRADE_READINESS_PROJECTS`` when set, otherwise the management project
(``GCP_PROJECT_ID``) together with every project a Cluster Agent profile's
``cluster_identity`` names, the roster the cluster reconciler keeps (under
``spec.mode: next``, every project the scope publisher's resolved scope
names instead, read through ``fleet_scope_targets.list_scope_clusters``
once a tick, #5621: a resolved scope that names no member makes the table
partial and keeps what the members pended); with neither, the sandbox's ``gcloud config get-value project``; and with nothing
at all the tick fails closed rather than let the report script fall back to
its own scope, which on an install that declares none is every project the
credential can list. Every cluster in those projects is listed and its versions graded,
including ones ``spec.scope.exclude.clusters`` keeps a Cluster Agent from,
because the report script enumerates by project; an excluded cluster's
in-cluster readiness reads are skipped (``--scope-readiness-excluded-clusters``),
since the credential broker refuses its Kubernetes API to every caller. On an install that declares
a scope (a ``spec.scope`` block), the report script, a fleet-audit collector,
refuses a bare ``--project`` in the sandbox (``fleet_scope_args``, under the
operator's ``KUBEAGENTS_SCOPE_DECLARED``), so the tick reads the declared
scope on this pod, where the reconcile's snapshot is
(``fleet_scope_targets.declared_scope_targets()``, which reads the operator's
render until a reconcile tick writes a snapshot that answers), and hands the report the resolved
scope beside each ``--project``, the ``collector_args`` the platform_control
``fleet_scope`` tool hands the SOPs less ``--scope-exclude-clusters``, which the
watch omits beside ``--project`` (``--scope-projects``, ``--scope-unread``, and
``--scope-network-hosts``, which the report ignores):
the report reads a project inside the scope and refuses one outside it with
the reason, which the table carries as that project's failure; an install
that declares none keeps the bare flag, and a render this pod cannot read
fails the tick with the reason. A project spelled by its
number is keyed by the id ``gcloud projects describe`` resolves, learned on
its first table run; a number the credential cannot resolve is never a key,
so its clusters earn no report until it resolves: when nothing was read under
a key, the tick fails with the reason and the remedy, once, through the
failure marker; beside keyed projects, the table is partial, the chat line
names the project, and its log line and the ledger's ``table_errors`` carry
the reason. The readiness read runs once
per project that holds a pending cluster, each run with its own timeout, so a
project the sandbox cannot finish leaves only its own clusters ungraded.

Where it runs, and how. The agent container carries no ``gcloud`` or
``kubectl``; both live in the shell sandbox behind the credential proxy, and
the sandbox login never executes a file under the agent-owned ``/opt/data``
(``deploy/sandbox/Dockerfile``). So every module under the skill's ``scripts/``
except its tests, with the data files beside them, is read here from the agent
image's copy under ``/opt/platform-template`` and handed to ``python3 -I -`` on
the command's stdin behind a loader, a meta-path finder that serves the shipped
set with this image's ``fleet_scope_args`` beside it (the collectors' scope flags
and refusals, so the report script formats a refusal with the constants this job
parses it by), before running ``fleet_upgrade_report.main``: the route ``stall_watch.py``
takes with ``stall_report.py``, widened to a package. ``-I`` keeps the sandbox's working directory off the
module path. The loader gives the report script a private temporary directory
of its own (``tempfile.mkdtemp``, owned by the sandbox login and readable by
nobody else) for its JSON output and its rollout record, reads the output
back, removes the directory, and prints the report as one JSON envelope after
a sentinel line; nothing the model can write to is on that path. The sandbox's
``/opt/data`` is a different directory from this pod's, so the files below
are written on this side.

What it writes. Under ``<agent home>/upgrade-readiness/``: ``ledger.json``,
one entry per target version with when it was first seen, when it was last
reported and which clusters are pending it; and ``reports/<version>/
<timestamp>.md`` with the tables the skill prints and a header saying why the
report was produced, beside the same report as ``.json``. ``<agent home>`` is
``HERMES_HOME``, the Platform Agent profile when the roster runs this job,
which is on the data volume and survives a pod restart. The kubeconfigs the
readiness read needs go to a directory of this job's own under the sandbox
login's home, where the model cannot read them. Each run starts from an empty
rollout record, so the progress section of a saved report is a first-run
baseline, not a comparison with last week.

Stdout is the chat message (``deliver: "chat"``), in plain words with no
path, exit code or internal term: per report produced, a bold headline
saying how many pending clusters are not ready for the version yet (or how
many are ready), one line per blocked cluster, up to
``MAX_BLOCKED_CLUSTERS_SHOWN`` and fewer when the post would pass
``CHAT_POST_MAX_BYTES``, naming the first thing that blocks it and, where its
kind has one, the fix, how many more are ready or could not be fully
checked, and the date the next report is due; per version
retired, per version none of whose clusters could be read (or read in
time), and when the version table was partial, a bold line saying so and
what happens next; and one line when a tick fails. The reports come first,
then the lines about reads that failed, then the notices. Every line has a
technical twin (``*_LOG_LINE``): the pending clusters, the
reasons and remedies per project, and the report's path on the gateway pod,
written to ``logs/upgrade_readiness_watch.log`` under the agent home, and to
stderr for a person running the watch by hand. A quiet tick prints only ``[SILENT]``,
and nothing reaches chat on Hermes or under an AgentSchedule with
``delivery.silentWhenClean``. A failed tick's line says what happens next and
the detail goes to the same log. On Hermes the exit code is 0 on every path, a ledger or report that cannot be written included: a
non-zero exit made the scheduler post its own failure line in place of the
tick's, and that line promises a retry, where a tick whose ledger did not save
needs a person (it would report the same version as new again tomorrow).

``UPGRADE_READINESS_REFRESH_DAYS`` overrides the refresh interval,
``UPGRADE_READINESS_WATCH_HOME`` the directory the ledger and reports live in,
and ``UPGRADE_READINESS_PROJECTS`` (comma-separated) the projects. These are
for a run started by hand in the pod; the operator's ``spec.deployment.env``
allowlist does not carry them. ``--dry-run`` runs the version table and the
gate and prints what a real tick would do without running the readiness report
or touching the ledger. The script-run parameter ``dry_run``
(``KA_PARAM_DRY_RUN``) is the same dry run with its text on stderr and only
``[SILENT]`` on stdout; it fails closed, so any value but ``0``, ``false``,
``no``, ``off`` or empty is a dry run. A failed run still prints its line on
stdout, led by ``dry run:``.

Script mode (`run_script`) is the run on the helpers profile, where the worker
hands the script a task credential (``CREDENTIAL_PROXY_TASK_TOKEN_FILE``). It
reads its projects and their version tables through the broker's
upgrade-readiness routes instead of the sandbox, keeps its ledger as a state
record in its own report-store stream, and doesn't grade readiness yet: each
due version's line says so. The ``dry_run`` parameter isn't read there (a
canary writes only its own stream, which is all a script run writes); a
canary's stream is marked shadow. It exits 2 for a run that can't start and 1
for a store that can't be read or written, else 0.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import dataclasses
import io
import json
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
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cron_schedule  # noqa: E402
import fleet_scope_args  # noqa: E402
import fleet_scope_targets  # noqa: E402
import gitops_workspace  # noqa: E402
import sandbox_exec  # noqa: E402
import script_log  # noqa: E402

# Where the job keeps its ledger and reports, under the agent home.
HOME_ENV = "HERMES_HOME"
DEFAULT_HOME = "/opt/data"
# Under the ticker HERMES_HOME is the platform profile home; in a shell in the
# container it is the gateway's home, and the profile is a directory under it
# (feedback_prompt.py resolves the same two cases).
PROFILE_HOME = Path("profiles") / "platform"
WATCH_HOME_ENV = "UPGRADE_READINESS_WATCH_HOME"
WATCH_DIR_NAME = "upgrade-readiness"
LEDGER_FILE_NAME = "ledger.json"
LEDGER_TMP_SUFFIX = ".tmp"
LEDGER_SCHEMA_KEY = "schema_version"
LEDGER_SCHEMA_VERSION = 1
REPORTS_DIR_NAME = "reports"
REPORT_MARKDOWN_SUFFIX = ".md"
REPORT_JSON_SUFFIX = ".json"
REPORT_TIMESTAMP_FORMAT = "%Y%m%dT%H%M%SZ"
LATEST_LINK_NAME = "latest.md"
# Dated reports kept per version; older pairs go when a new one is written, and
# a retired version takes its directory with it.
REPORTS_KEPT_PER_VERSION = 10
JSON_INDENT = 2

# The refresh interval: a report per new version, then one a week while pending.
REFRESH_DAYS_ENV = "UPGRADE_READINESS_REFRESH_DAYS"
REFRESH_DAYS_DEFAULT = 7
# A ceiling well inside what timedelta and a date header can carry; past it the default applies.
REFRESH_DAYS_MAX = 365
# Ten minutes of slack on the weekly comparison: the tick's own start second drifts
# from one day to the next, and a strict week would land on day eight (as
# feedback_prompt.py found).
REFRESH_SLACK_SECONDS = 10 * 60

# Which projects the report enumerates, resolved on this side.
PROJECTS_ENV = "UPGRADE_READINESS_PROJECTS"
# A project id or number is one token, as the refusal parser reads it
# (`REFUSAL_TOKEN_PATTERN`): a hand-typed spelling with a space, a comma or a
# semicolon is a typo, most often a list separated by spaces where commas were
# meant. The list variable is split on its commas first, so a comma reaches
# this check only from a source that holds one project.
ROSTER_SPELLING_REFUSED = re.compile(r"[\s,;]")
ROSTER_SPELLING_DETAIL = (
    "the roster names {spellings}, which is not a project id or number; spell each project as its id, in "
    + PROJECTS_ENV
    + " separated by commas, in spec.harness.projectId, or in its Cluster Agent profile"
)
PROJECTS_SEPARATOR = ","
MANAGEMENT_PROJECT_ENV = "GCP_PROJECT_ID"
CONFIG_PROJECT_ARGV = ("gcloud", "config", "get-value", "project")
PROJECT_LOOKUP_TIMEOUT_SECONDS = 30
PROJECT_FLAG = "--project"
# On an install that declares a scope (a ``spec.scope`` block) the operator
# marks the shell sandbox (``KUBEAGENTS_SCOPE_DECLARED``) and the report
# script, a fleet-audit collector, refuses a bare ``--project`` there
# (``fleet_scope_args.DeclaredScope``): without the scope a collector cannot
# tell a project inside it from one outside. The scope is read on this pod
# (``scope_flags``) and handed on as the fleet_scope tool spells it, less the
# cluster exclusion, so the flags cannot drift from the collectors'. A render the operator wrote that
# this pod cannot read is a fault, not an undeclared install.
SCOPE_UNREADABLE_DETAIL = (
    "the operator's scope render could not be read, so whether the install declares a scope is unknown; "
    "nothing was read: {error}"
)
NO_PROJECT_DETAIL = (
    f"no GCP project: set {PROJECTS_ENV} or {MANAGEMENT_PROJECT_ENV}, onboard a cluster, or configure gcloud in the sandbox; "
    "refusing to let the report enumerate every project the credential can list"
)

# The skill's scripts: the agent image's copy first, the checkout's beside this
# file for a run from the repository.
IMAGE_SKILL_SCRIPTS_DIR = "/opt/platform-template/skills/fleet-upgrade-verification/scripts"
LOCAL_SKILL_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "fleet-upgrade-verification" / "scripts"
SKILL_SCRIPTS_DIR_ENV = "UPGRADE_READINESS_SKILL_SCRIPTS"
REPORT_MODULE = "fleet_upgrade_report"
READINESS_MODULE = "upgrade_readiness"
# The collectors' scope flags and refusal messages, handed to the sandbox from
# this image's copy beside the skill's scripts, so the report script formats
# the refusal with the constants this job parses it by (``refusal_detail``)
# whatever copy the sandbox image carries.
SCOPE_ARGS_MODULE = "fleet_scope_args"
PYTHON_SOURCE_SUFFIX = ".py"
# What the loader ships into the sandbox: every module under the skill's scripts directory
# except its tests, behind a meta-path finder, so the report's imports (the readiness
# module, the readiness_rules package, the shape tables, and whatever a later rule adds)
# resolve from the shipped set alone. The sandbox has the files on disk but on no import
# path, and a stdin program under -I has no script directory to find them from.
SKILL_TEST_PREFIX = "test_"
PACKAGE_INIT = "__init__"
PYCACHE_DIR = "__pycache__"
MODULE_SEPARATOR = "."
# The skill's data files ship beside its modules (the removal table the shape tables read
# through `pkgutil.get_data`); the tests' fixtures do not.
SKILL_DATA_SKIPPED_DIRS = (PYCACHE_DIR, "testdata")

# How the report runs in the sandbox.
PYTHON_EXECUTABLE = "python3"
PYTHON_ISOLATED_FLAG = "-I"
STDIN_SCRIPT_ARG = "-"
SANDBOX_TMP_PREFIX = "upgrade-readiness-watch-"
SANDBOX_OUTPUT_NAME = "report.json"
SANDBOX_STATE_DIR_NAME = "state"
SANDBOX_KUBECONFIG_DIR = "/home/hermes/.kubeconfigs/upgrade-readiness-watch"
OUTPUT_FLAG = "--output"
STATE_DIR_FLAG = "--state-dir"
READINESS_FLAG = "--readiness"
KUBECONFIG_DIR_FLAG = "--kubeconfig-dir"
# The excluded clusters, whose versions the report still grades but whose
# in-cluster reads it skips: the credential broker refuses their Kubernetes API
# to every caller, this watch included (fleet_upgrade_report's flag of the name).
READINESS_EXCLUDED_FLAG = "--scope-readiness-excluded-clusters"
ENVELOPE_SENTINEL = "__UPGRADE_READINESS_WATCH_ENVELOPE__"
ENVELOPE_EXIT_KEY = "exit"
ENVELOPE_TABLES_KEY = "tables"
ENVELOPE_REPORT_KEY = "report"
WROTE_LINE_PREFIX = "Wrote "
VERSION_TABLE_TIMEOUT_SECONDS = 600
READINESS_TIMEOUT_SECONDS = 1500
# Hermes kills a no_agent script at an hour (stall_watch.py records it); the
# whole tick stays under this. The version table and the readiness runs go
# project by project, each capped at its own timeout and at what the budget
# has left; a project the budget cannot reach is left unread and named rather
# than started, and the next sweep starts at it.
TICK_BUDGET_SECONDS = 2700
# The version table's share of the budget: what it does not use by then is the
# readiness runs', so a table that does not fit never starves the report, which
# is the tick's deliverable; the projects it did not reach are read first tomorrow.
TABLE_BUDGET_SECONDS = 900
MIN_PROJECT_RUN_SECONDS = 120
BUDGET_EXHAUSTED_DETAIL = "tick budget exhausted before project {project} could run"
TABLE_UNRUN_DETAIL = "tick budget exhausted before the version table read project {project}"
TABLE_CUT_SHORT_DETAIL = "the version table's run for project {project} was cut short by its share of the budget"
TABLE_FAILED_DETAIL = "version table for {project} failed: {error}"
# A refusal, said once where the exception becomes text (``ReportRefused``):
# the reason in the install's terms and the install's remedy, never the
# agent's remedy the report script's own message ends with.
TABLE_REFUSED_DETAIL = "version table for {project} {error}"
PROJECT_RUN_REFUSED_DETAIL = "readiness run for {project} {error}"
REFUSED_DETAIL = "refused by the report script: {reason}; {remedy}"
INSTALL_REMEDY_PREFIX = "the remedy is on the install, not this job: "
ROSTER_REMEDY = "or take it out of the roster (its Cluster Agent profile, or UPGRADE_READINESS_PROJECTS)"
# The remedies, chosen below on what the refusal captured and on the scope's
# state rather than on which message it was: one message covers a project
# the install cannot read, one merely over the cap and one an hour from
# being resolved, and the remedies differ.
REMEDY_DECLARE = INSTALL_REMEDY_PREFIX + "name the project in spec.scope, " + ROSTER_REMEDY
# The same, on an install whose exclude entries name a project number: the
# reconcile drops a member a Metrics Scope named by that number on every route
# and records nothing an id matches, so the line cannot tell such a member
# from a project the declaration never reached, and naming the member in
# spec.scope drops it again on the number; the line names the entry too.
REMEDY_DECLARE_OR_NUMBERED = (
    INSTALL_REMEDY_PREFIX + "name the project in spec.scope, or, if the project number a spec.scope.exclude.projects entry names is this "
    "project's, drop that entry, " + ROSTER_REMEDY
)
# An exclude entry matches the project, which has no row. Whether the entry is
# why is the reconcile's knowledge, not the pod's: the project is in spec.scope
# under exclude (onboarded by hand and never produced, which the reconcile
# never prunes; one it produced and then dropped has a ``retiring`` row and
# its own cause below), or under no part of the declaration and matched by a
# glob all the same, where dropping the entry brings in nothing; the line
# names both ways.
REMEDY_EXCLUDED = (
    INSTALL_REMEDY_PREFIX + "drop the entry if spec.scope names the project or a folder, organisation or selector that holds it, "
    "else name the project in spec.scope, " + ROSTER_REMEDY
)
# The declaration no longer names the project and the reconcile has marked its
# row ``retiring`` (``ScopeTargets.retiring``): its Cluster Agent profile stays
# in the roster until the next clean reconcile run prunes it, longer while a
# lookup is unclean or the prune's delete fails, and the declaration remedy
# would send the operator to undo the removal or to delete a profile about to
# go. Keyed like the others: a profile onboarded by hand after the prune has no
# row and is filed as outside, so the line returns with that remedy.
REMEDY_RETIRING = (
    "nothing to do: the project left the declaration, and the reconcile prunes its Cluster Agent profile on its next clean run; "
    "if the removal was a mistake, put the project back under spec.scope, and the next reconcile run that resolves it puts it back in the sweep"
)
# The same, where an exclude entry matches the project (``ScopeTargets.excludes``):
# the reconcile drops an explicit project the entry matches and marks its row
# retiring as it does a removal, so the project may still be under spec.scope
# and the undo is the entry; whether the entry alone took it out is the
# reconcile's knowledge (``REMEDY_EXCLUDED``), so the declaration is named
# after it. The cause stays retiring: the row is the reconcile's verdict, and
# the entry is the detail the reason and the undo clause carry.
REMEDY_RETIRING_EXCLUDED = (
    "nothing to do: the project left the declaration, and the reconcile prunes its Cluster Agent profile on its next clean run; "
    "if the entry was a mistake, drop it, name the project in spec.scope if nothing there holds it, and the next reconcile run that "
    "resolves the project puts it back in the sweep"
)
REMEDY_READ_ACCESS = INSTALL_REMEDY_PREFIX + "give the install read access to the project, " + ROSTER_REMEDY
REMEDY_CAP = INSTALL_REMEDY_PREFIX + "raise spec.scope.maxProjects, " + ROSTER_REMEDY
# A remedy states no cadence: the same detail reaches the log lines of the
# partial table (posted once per cause), the all-refused tick and the readiness
# hop's ungraded version, which repeats weekly once parked. So the text says
# what clears the cause and that another outcome is named there, never when
# the line returns.
REMEDY_UNRESOLVED = (
    "the reconcile has not resolved it yet; the next tick that does reads it; the project stays "
    "unread until a reconcile tick lists it, and another outcome the reconcile records for it is named here with its remedy"
)
# A project outside what the reconcile resolved while part of the declaration
# is unresolved: the render window and a carried tick clear on the next tick,
# a container or selector lookup that keeps failing does not, and the watch
# cannot tell a member of the unresolved part from a project outside the
# declaration, so the line names both ways out and returns when it can tell.
# A project already filed as outside the resolved scope is not refiled here
# when a lookup fails for a tick (``STANDING_OUTSIDE_KEY``): a failed lookup
# carries the members it had, so the project is no more inside than it was.
# A lookup of a container the declaration has gained since carries none, so
# the project is refiled here and the line names the lookup.
REMEDY_OUTSIDE_UNRESOLVED = (
    "the declaration is not fully resolved ({note}); when it resolves, a project inside it is read and one outside it is "
    "named here again with its remedy; a lookup that keeps failing needs the install's read access on that folder, "
    "organisation or selector"
)
REMEDY_ID = INSTALL_REMEDY_PREFIX + "spell the project by its id (spec.harness.projectId, or UPGRADE_READINESS_PROJECTS for a hand run), or grant the agent's identity resourcemanager.projects.get on it so the reporter can resolve the number"
REMEDY_SANDBOX_RESTART = "the sandbox started under a spec.scope block this pod no longer reads; nothing to do: the sandbox restarts under the new declaration and the next tick runs again"
# The same refusal from a run that reads no declaration at all: the sandbox is
# right, and the fix is the run's environment, not a restart.
REMEDY_SCOPE_UNSEEN = (
    "this run reads no scope declaration ("
    + fleet_scope_targets.SCOPE_FILE_ENV
    + " is unset), so it handed the report none; run the watch with the gateway pod's own environment"
)
# The unresolved note for a declaration the reconcile did resolve in part: a
# container or selector lookup did not finish on its last run, so the set it
# wrote is short, as against ``fleet_scope_args.UNRESOLVED_SCOPE_NOTE``, which
# says no resolved set was written at all and is quoted only then.
PARTLY_UNRESOLVED_SCOPE_NOTE = (
    "the install's declared scope is resolved in part (a container or selector lookup did not finish on the reconcile's last run, "
    "so its resolved set is short)"
)
# The reconcile's listing of the project did not finish on its last run (a
# timeout, a network or quota error, a gcloud failure it did not classify, or
# a carried tick): not an access failure, so no grant is asked for. Worded as
# ``REMEDY_UNRESOLVED`` is, with no cadence.
REMEDY_LISTING_UNFINISHED = (
    "the reconcile could not list the project on its last run (a timeout, a network or quota error, or a run that carried "
    "it without resolving it); the next reconcile tick that lists it reads it; the project stays "
    "unread until a reconcile tick lists it, and another outcome the reconcile records for it is named here with its remedy"
)
# A declared project the install could not read, by the outcome the reconcile
# recorded; a denial, the one outcome that is an access failure, is read access.
UNREAD_REMEDIES = {
    fleet_scope_targets.OUTCOME_OVER_CAP: REMEDY_CAP,
    fleet_scope_targets.OUTCOME_UNRESOLVED: REMEDY_UNRESOLVED,
    fleet_scope_targets.OUTCOME_UNREACHABLE: REMEDY_LISTING_UNFINISHED,
    fleet_scope_targets.OUTCOME_UNKNOWN: REMEDY_LISTING_UNFINISHED,
}
# The causes a refusal is filed under, each the kind its remedy is chosen by
# and what the announcements key it on, so a cause that changes (a project
# declared and then found unread, a scope that resolves, an exclude entry
# added or dropped) is news.
# The failure marker's key for a tick every project of which was refused: the refused
# projects and their causes, as the partial line keys a refusal, never the line's text,
# which names the resolved set and so moves with the scope's membership.
FAILURE_KEY_REFUSED = "refused"
REFUSAL_OUTSIDE = "outside the resolved scope"
REFUSAL_OUTSIDE_UNRESOLVED = "outside a scope not yet resolved"
REFUSAL_EXCLUDED = "excluded by spec.scope.exclude"
REFUSAL_RETIRING = "retiring from the declaration"
REFUSAL_UNREAD = "listed but unread ({outcome})"
REFUSAL_NUMBER = "project number unresolved"
REFUSAL_SANDBOX = "sandbox marker stale"
# The refusal causes whose remedy is to wait, not to act (`refusal_remedy`): a
# sandbox that restarts under the new declaration, a project the reconcile
# prunes, a scope not yet resolved, and a declared project the next reconcile
# tick lists. Every other cause (outside or excluded from the resolved scope, a
# number the reporter cannot resolve, read access denied, the project cap)
# needs a person.
REFUSAL_CAUSES_THAT_CLEAR = frozenset(
    {
        REFUSAL_SANDBOX,
        REFUSAL_RETIRING,
        REFUSAL_OUTSIDE_UNRESOLVED,
        REFUSAL_UNREAD.format(outcome=fleet_scope_targets.OUTCOME_UNRESOLVED),
        REFUSAL_UNREAD.format(outcome=fleet_scope_targets.OUTCOME_UNREACHABLE),
        REFUSAL_UNREAD.format(outcome=fleet_scope_targets.OUTCOME_UNKNOWN),
    }
)
# The refusals the report script can answer this job with, each a
# fleet_scope_args message that ends in a remedy for an agent (the tool's
# collector_args, an id the tool lists), with the same reason in the
# install's terms and the cause it is filed under. Parsed with the script's
# own constants, the copy the loader hands the sandbox, so the two cannot
# differ; a message this job does not know stays the script's own failure.
REFUSAL_REASONS = (
    (fleet_scope_args.DECLARED_SCOPE_OVERRIDE_OUTSIDE_ERROR, "the install's declared scope does not list {project}; it lists {projects}", REFUSAL_OUTSIDE),
    (fleet_scope_args.DECLARED_SCOPE_OVERRIDE_UNREAD_ERROR, "the install's declared scope lists {project} but the install could not read it ({outcome})", REFUSAL_UNREAD),
    (fleet_scope_args.PROJECT_NUMBER_UNRESOLVED_ERROR, "the report script could not resolve project number {number} to an id", REFUSAL_NUMBER),
    # The sandbox froze KUBEAGENTS_SCOPE_DECLARED when it started and this
    # pod reads the declaration live, so between a spec.scope block's
    # removal and the sandbox's restart the two can disagree for a tick.
    (fleet_scope_args.DECLARED_SCOPE_ARGS_MISSING_ERROR, "the sandbox says the install declares a scope, but this pod reads no declaration", REFUSAL_SANDBOX),
)
# With an empty resolved set the script's message lists "none readable"; the
# pod knows the set is empty from the scope itself and says that instead.
EMPTY_SCOPE_REASON = "the declared scope resolved to no readable project this tick, so it does not list {project}"
# The script's outside message covers a project an exclude entry matches too,
# since an excluded project has no row; the scope the pod holds says which.
EXCLUDED_REASON = "the install's declared scope does not list {project}, and a spec.scope.exclude.projects entry matches it"
# The same message covers a project the declaration dropped, whose row the
# reconcile marks retiring until the prune; the scope the pod holds says so,
# and names the exclude entry where one matches the project.
RETIRING_REASON = "the install's declared scope no longer lists {project}; the reconcile has it retiring"
RETIRING_EXCLUDED_REASON = "the install's declared scope no longer lists {project}, and a spec.scope.exclude.projects entry matches it; the reconcile has it retiring"
REFUSAL_PROJECT_FIELD = "project"
REFUSAL_PROJECTS_FIELD = "projects"
REFUSAL_OUTCOME_FIELD = "outcome"
REFUSAL_FIELDS = (REFUSAL_PROJECT_FIELD, REFUSAL_PROJECTS_FIELD, REFUSAL_OUTCOME_FIELD, "number")
REFUSAL_FIELD_PATTERN = "(?P<{field}>.+?)"
# A project id or number is one token, so a stderr that also carries another
# refusal (one line per refused id) cannot run the group across it.
REFUSAL_TOKEN_FIELDS = (REFUSAL_PROJECT_FIELD, "number")
REFUSAL_TOKEN_PATTERN = "(?P<{field}>[^\\s,;]+?)"
# The remedy rides on the message: every read role the install binds carries
# resourcemanager.projects.get (cluster_agent_reconcile.py relies on it), and
# the CRD reference wants spec.harness.projectId to be the id, not the number.
TABLE_UNRESOLVED_DETAIL = (
    "the project number did not resolve to its id (`gcloud projects describe` failed), so its clusters are not keyed and earn no "
    "report until it does; grant the credential `resourcemanager.projects.get` or name the project by its id"
)
UNRESOLVED_TICK_DETAIL = "no project was read under a key; {reasons}"
PROJECT_NOT_RUN_DETAIL = "readiness run for {project} not started: {error}"
PROJECT_CUT_SHORT_DETAIL = "readiness run for {project} cut short by the tick budget; it goes first next time"
STDERR_EXCERPT_CHARS = 300

# The report's vocabulary this job reads (fleet_upgrade_report.py, upgrade_readiness.py).
MEMBERS_KEY = "members"
EXIT_OK = 0
# The report script's EXIT_USAGE: it refused to read what it was asked and
# wrote no report, with the reason on stderr; against a sandbox that failed.
REPORT_USAGE_EXIT = 2
STATUS_KEY = "status"
TARGET_KEY = "target_version"
READINESS_KEY = "readiness"
ERRORS_KEY = "errors"
# The key and value fleet_upgrade_report.py puts on an `errors` row the webhook read wrote.
ERROR_READ_KEY = "read"
WEBHOOK_READ_ERROR = "webhooks"
MESSAGE_KEY = "message"
MEMBER_ID_KEYS = ("project", "location", "cluster")
# The report's lists whose entries name a project under MEMBER_ID_KEYS[0]: the
# members and the read errors. merge_envelope carries these across the
# per-project runs and canonicalise_projects rewrites them before anything
# reads the envelope, so the two cannot name different lists.
PROJECT_KEYED_LISTS = (MEMBERS_KEY, ERRORS_KEY)
BEHIND_STATUSES = frozenset({"lagging", "patch-behind"})
# The statuses that settle a cluster as no longer below a version: a graded
# position above or at it. "unknown" (a target the script could not resolve)
# settles nothing; the cluster stays pending until a run grades it.
SETTLED_STATUSES = frozenset({"current", "ahead"})
READINESS_BLOCKED = "blocked"
READINESS_READY = "ready"
READINESS_UNKNOWN = "unknown"
MEMBER_KEY_SEPARATOR = "/"
# fleet_upgrade_report.VERSION_RE, which every target_version the report prints
# has matched; a ledger key that does not is not a version and names no directory.
VERSION_KEY_RE = re.compile(r"^\d+\.\d+\.\d+(?:-gke\.\d+)?$")
# What blocks a member, under its `readiness` object, as the chat line names it.
PDBS_KEY = "pdbs"
WEBHOOKS_KEY = "webhooks"
MAINTENANCE_KEY = "maintenance"
EXCLUSIONS_KEY = "exclusions"
SKEW_KEY = "skew"
POOLS_KEY = "pools"
BLOCKING_KEY = "blocking"
RULE_BLOCKING_KEY = "rule_blocking"
PDB_KEY = "pdb"
CONFIG_KEY = "config"
NAME_KEY = "name"
BLOCKS_KEY = "blocks"
END_TIME_KEY = "end_time"
VERDICT_KEY = "verdict"
POOL_VERSION_KEY = "version"
ENTRY_KEY = "entry"
SKEW_VERDICT_BLOCKS = "blocks"
# The upgrade failure catalogue's entry titles (docs/designs/upgrade-failure-catalogue.md):
# what the chat line says blocks a cluster when a readiness rule does, and the weekly
# review's finding titles (`upgrade_readiness_review.ENTRY_TITLES` is this table).
ENTRY_TITLES = {
    1: "A PodDisruptionBudget forbids the eviction",
    2: "No spare capacity for the displaced pods",
    3: "Every replica in one zone or on one node",
    4: "Data on the node is gone",
    5: "Maintenance window too short, or an exclusion ends mid-roll",
    6: "A served API version is removed",
    7: "A fail-closed webhook whose backend is not up",
    8: "A default changes in the new minor",
    9: "A feature is deprecated but still served",
    10: "Add-on and client skew",
    11: "The control plane is unreachable for minutes on a zonal cluster",
    12: "A node label is removed",
    13: "The container runtime changes",
    14: "cgroup v2 under a runtime that cannot read it",
    15: "The OOM killer starts killing the whole container",
    16: "The network dataplane changes",
    17: "A node networking agent fails on the new image",
    18: "GPU driver mismatch",
    19: "In-tree volumes lose their CSI path",
    20: "Images on a retired registry",
    21: "The load balancer's connection drain outlasts the node's deregistration wait",
    22: "A Node object outlives its virtual machine",
    23: "A control-plane upgrade or resize fails on regional compute capacity",
    24: "A cluster held in a long reconcile",
    25: "The target patch is withdrawn before the window",
    26: "A known issue in an add-on at the target version",
}

# Ledger vocabulary.
TARGETS_KEY = "targets"
FIRST_SEEN_KEY = "first_seen"
LAST_REPORT_KEY = "last_report_at"
PENDING_KEY = "pending"
LAST_TICK_KEY = "last_tick"
# When each project's version table and readiness run last ran to completion or
# to its own cap: each sweep runs the least recently run projects first, so a
# project the budget left unread or cut short goes first next time, whichever
# versions are due then.
TABLE_RUNS_KEY = "table_runs"
READINESS_RUNS_KEY = "readiness_runs"
# The last tick's version-table read errors, reason included, so a cause the
# partial table's log line said once is readable afterwards.
TABLE_ERRORS_KEY = "table_errors"
# The projects the watch last filed as outside the resolved scope, each with
# the folders, organisations and selectors the declaration named then
# (``ScopeTargets.declared_containers``): the record ``refusal_cause`` holds
# that cause on while the scope is merely unresolved again. Its own key, since
# ``table_errors`` is the last tick's record and a day the project's run was
# left unrun by the budget or failed in the sandbox would otherwise forget the
# cause. An entry is written when a project is filed so, dropped when the
# project is read or refused under another cause, and kept through anything
# else; it holds only while the declaration names no container it did not,
# since a container just gained carries no members when its lookup fails.
# Saved even when the tick fails (``keep_standing``), at whichever step after
# a hop filed it, since a failed tick writes nothing else of the ledger but the
# ids it learned: the
# failure line is keyed on the refused projects and their causes
# (``refused_tick_signature``), and the hold is what keeps that key the same.
STANDING_OUTSIDE_KEY = "standing_outside"
# The report script keys members and read errors by the project id it resolved,
# so a project the roster spells as a number must be keyed the same way in the
# watch's own read errors and stamps. learn_project_id is the one place that
# decides the id a spelling is keyed by: a table run that resolves an id learns
# it, and a number the script handed back unresolved (a `projects describe`
# outage) keys nothing, its run being that spelling's listing failure until the
# id is learned, so the ledger never holds a key under a number; every envelope
# is rewritten to the learned ids (canonicalise_projects) before the watch reads it.
PROJECT_IDS_KEY = "project_ids"
REPORT_PROJECTS_KEY = "projects"
ANNOUNCED_KEY = "announced"
ANNOUNCED_PARTIAL_KEY = "partial"
ANNOUNCED_UNGRADED_KEY = "ungraded"
# A failed tick writes nothing to the ledger but the standing-outside record
# and the ids it learned (``keep_standing``); the failure it announced is kept
# in this file beside it, so the same failure is posted once and its recovery
# once.
FAILURE_MARKER_FILE_NAME = "last-failure.txt"
RECOVERED_LINE = "**The upgrade readiness check is running again.**"
RECOVERED_LOG_LINE = "{prefix} watch: the tick runs again after a failure"
DETAIL_KEY = "detail"
ATTEMPTS_KEY = "attempts"
# What an ungraded version's announcement is keyed on: each of its projects
# and how it went ungraded, never the error text, which a transport outage
# rewords from one run to the next. The detail rides on the line.
SIGNATURE_KEY = "signature"
UNGRADED_KIND_RUN_FAILED = "readiness run failed"
UNGRADED_KIND_REFUSED = "readiness run refused: {cause}"
UNGRADED_KIND_UNRUN = "readiness run not run to completion by the budget"
UNGRADED_KIND_READS_FAILED = "reads failed"
REASON_NEW = "new target version"
REASON_REFRESH = "scheduled refresh"

# Output. Chat reads plain words: a bold headline saying what happened, then
# what happens next, with no path, exit code or internal term
# (`FAILED_TICK_LINE` is the model). A line that carries detail has a
# technical twin, a `*_LOG_LINE`: the pending clusters, the reasons and
# remedies per project, and the report's path on this pod, written to
# `WATCH_LOG_FILE` under the agent home (`script_log`) and to stderr.
LINE_PREFIX = "upgrade readiness"
RETIRED_LOG_LINE = "{prefix}: {version} is no longer pending on any cluster; retired from the watch"
REPORT_LOG_LINE = (
    "{prefix}: {reason} {version}, {pending} cluster(s) pending ({names}): {blocked} blocked{blocked_names}, "
    "{ready} ready{ungraded}; report on the gateway pod at {path}; next refresh after {next_date}"
)
BLOCKED_NAMES = " ({names})"
RETIRED_LINE = "**No cluster is due for GKE {version} any more.** The upgrade readiness check stops tracking it."
# A report in chat: what cannot upgrade, one line per blocked cluster, the rest
# as counts, and the date of the next report. A cluster is named as the old
# line named it, by its name alone, unless the lines shown repeat the name.
# The headline says "not ready", the report's verdict: a PodDisruptionBudget
# holds a surge upgrade's drain for up to an hour per node before the pod is
# removed anyway, and an exclusion holds only the automatic upgrade, so
# "can't upgrade" would be false for them.
REPORT_BLOCKED_HEADLINE = "**{clusters} {verb} ready for GKE {version} yet.**"
REPORT_READY_HEADLINE = "**{clusters} {verb} ready for GKE {version}.**"
# Nothing blocked, but not every cluster checked: a reader who stops at the bold line sees both.
REPORT_READY_UNCHECKED_HEADLINE = "**{clusters} {verb} ready for GKE {version}, and {unchecked} couldn't be fully checked.**"
REPORT_UNCHECKED_HEADLINE = "**{clusters} couldn't be fully checked for GKE {version}.**"
REPORT_MORE_READY = "{count} more {verb} ready."
REPORT_UNCHECKED = "{clusters} couldn't be fully checked."
# Due, not promised: a tick that runs late, or a roster entry that is not daily, reports later.
REPORT_NEXT = "The next report is due on {date}."
# A blocked cluster's line names the first thing that blocks it, in the order
# the report grades them (budgets, webhooks, exclusions, pool skew, the
# readiness rules), with a short fix where the kind has one. A rule's blocker
# is named by its catalogue entry's title; its fix depends on the finding,
# which the saved report holds. A name the report carries, often one a tenant
# wrote, is put on one line, cut to `CHAT_NAME_MAX_CHARS` and set as code, so
# no Markdown in it (a link, emphasis) renders in the post.
MAX_BLOCKED_CLUSTERS_SHOWN = 5
BLOCKED_CLUSTER_LINE = "- {cluster}: {reason}"
BLOCKED_CLUSTER_BARE = "- {cluster}"
BLOCKED_CLUSTERS_MORE = "- and {count} more"
# A cluster name the lines shown repeat is told apart by its project, and by its
# location as well where two clusters of one project share it: GKE keeps a
# cluster name unique only within one project and location. The location reads
# as the partial line names one ("p1 in europe-west1").
CLUSTER_IN_PROJECT = "{cluster} in {project}"
CLUSTER_IN_LOCATION = "{cluster} in {project} in {location}"
BLOCKER_BUDGET = "PodDisruptionBudget {pdb} allows no evictions. Fix: let it evict at least one pod."
BLOCKER_WEBHOOK = (
    "admission webhook {config} fails closed and its backend is unreachable. "
    "Fix: restore the backend, or set its failurePolicy to Ignore if it is not a security control."
)
BLOCKER_EXCLUSION = "maintenance exclusion {name} holds upgrades{until}. Fix: end it early if the freeze is over."
BLOCKER_EXCLUSION_UNTIL = " until {date}"
BLOCKER_SKEW = "node pool {pool} ({version}) is too far behind. Fix: upgrade the node pool first."
BLOCKER_RULE = "{title}."
BLOCKER_RULE_UNTITLED = "a readiness rule blocks it."
BLOCKER_MORE = " Plus {count} more {noun}."
CHAT_NAME_MAX_CHARS = 60
ELLIPSIS = "…"
CODE_SPAN = "`{text}`"
BACKTICK = "`"
# Counted nouns, singular and plural, as chat reads them ("1 cluster", "3 clusters").
COUNTED = "{count} {noun}"
CLUSTER_FORMS = ("cluster", "clusters")
PROBLEM_FORMS = ("problem", "problems")
TIME_FORMS = ("time", "times")
BE_FORMS = ("is", "are")
NOT_BE_FORMS = ("isn't", "aren't")
# A date as chat reads it: the month's name and the day, and the year when it is not this one.
PLAIN_DATE = "{month} {day}"
PLAIN_DATE_WITH_YEAR = "{date}, {year}"
MONTH_NAME_FORMAT = "%B"
# The lines of one tick are one chat post; a blank line keeps each apart. A dry
# run's lines are for the person running it, one per line, as before. Within a
# line, its own lines and its sentences.
CHAT_ITEM_SEPARATOR = "\n\n"
DRY_RUN_LINE_SEPARATOR = "\n"
MESSAGE_LINE_SEPARATOR = "\n"
SENTENCE_SEPARATOR = " "
WORD_SEPARATOR = " "
# The gateway posts a notify longer than this in pieces, the rest as replies in
# a thread (`discordChunk` in a2a/gateway/relay.go, which `chatChunks` counts in
# bytes), so the reports show fewer blocked clusters each until the post fits.
CHAT_POST_MAX_BYTES = 1900
TEXT_ENCODING = "utf-8"
# A failed tick posts one plain line: what did not happen, why, and what
# happens next. The exception and its text go to `WATCH_LOG_FILE` under the
# agent home (`script_log`), and to stderr for a person running it by hand;
# the scheduler keeps a zero-exit script's stderr nowhere.
FAILED_TICK_LINE = "**The upgrade readiness check didn't run today.** {reason}. {next}"
FAILED_WRITE_LINE = "**The upgrade readiness check didn't finish today.** {reason}. {next}"
# What happens next, with no clock time (`cron_schedule`): "tomorrow" only
# while its roster entry fires once a day, every day, and for a failure no
# retry clears, that a person has to act.
FAILED_NEXT_DAILY = "It will try again tomorrow."
FAILED_NEXT_UNKNOWN = "It will try again at its next scheduled run."
FAILED_NEEDS_ADMIN = "An admin needs to fix this before it can run; the details are in the agent's log."
WATCH_JOB_ID = "upgrade-readiness-watch"
WATCH_LOG_FILE = "upgrade_readiness_watch.log"
FAILED_REASON_REFUSED = "It couldn't read the clusters in the install's scope"
FAILED_REASON_SCOPE_UNREADABLE = "It couldn't read the install's scope"
FAILED_REASON_UNRESOLVED = "It couldn't look up the fleet's projects"
FAILED_REASON_WRITE = "It couldn't save its report"
FAILED_REASON_SCRIPT_MISSING = "The agent image is missing its report script"
FAILED_REASON_TIMED_OUT = "Reading the fleet took too long"
FAILED_REASON_ROSTER = "Its list of projects names something that isn't a project"
FAILED_REASON_NO_PROJECT = "It has no GCP project to read"
FAILED_REASON_LEDGER = "Its record of earlier runs can't be read"
FAILED_REASON_ERROR = "It hit an error"
# The reasons a retry does not clear: the install's scope, the roster, the
# ledger, the disk or the image has to change first. A refusal is decided by
# its causes instead (`REFUSAL_CAUSES_THAT_CLEAR`).
FAILED_REASONS_NEED_ADMIN = frozenset(
    {
        FAILED_REASON_SCOPE_UNREADABLE,
        FAILED_REASON_UNRESOLVED,
        FAILED_REASON_WRITE,
        FAILED_REASON_ROSTER,
        FAILED_REASON_NO_PROJECT,
        FAILED_REASON_LEDGER,
        FAILED_REASON_SCRIPT_MISSING,
    }
)
FAILED_LINE = "{prefix} watch: {what} failed: {detail}"
FAILED_WHAT_TICK = "the tick"
FAILED_WHAT_WRITE = "writing the ledger or the report"
PARTIAL_LOG_LINE = (
    "{prefix} watch: the version table was partial ({errors} read error(s), exit {code}): {reasons}; a version is retired only once "
    "every project that pends it has been read, or a readiness run has listed every cluster pending it as no longer below it"
)
# One reason per place the read errors name (a project, or a location of one
# whose server config failed), so the log line says what went wrong where; the
# announcement stays keyed on the kinds (and, for a refusal, on the project and
# its cause), so the other reasons are the day's.
PARTIAL_REASON = "{project}: {message}"
REASONS_SEPARATOR = "; "
PARTIAL_CLEARED_LOG_LINE = "{prefix} watch: the version table reads every project again"
# The partial table in chat names the projects, and the locations of others,
# it did not read (`unread_places`); the read under spec.mode: next that names
# no member project is the install's scope.
PARTIAL_LINE = (
    "**The upgrade readiness check couldn't read part of the fleet today.** Not read: {names}. "
    "The clusters there keep any earlier results until it reads them again. {next}"
)
PARTIAL_SCOPE_GAP_NAME = "the install's declared scope"
# A read error with a location is that location's, not the whole project's
# (`place_of`), in chat and in the log line alike.
PARTIAL_LOCATION_NAME = "{project} in {location}"
PARTIAL_CLEARED_LINE = "**The upgrade readiness check can read the whole fleet again.**"
# What happens after a read that failed: a person acts first, for a refusal no
# retry clears, a project number that does not resolve or a resolved scope
# the install cannot use (as for a scope render this pod cannot read), else
# the watch tries again (`next_attempt`); either way the log has the detail.
DETAILS_IN_LOG = "The details are in the agent's log."
NEEDS_ADMIN_FIRST = "An admin needs to fix this first; the details are in the agent's log."
RETRY_THEN_LOG = "{next} " + DETAILS_IN_LOG
DRY_RUN_WOULD_RETIRE = "dry run: would retire {version} (no cluster is pending it)"
UNGRADED_LOG_LINE = (
    "{prefix}: {reason} {version}, {pending} cluster(s) pending ({names}): none graded ({detail}); "
    "report on the gateway pod at {path}; retrying tomorrow"
)
NOT_RUN_LOG_LINE = (
    "{prefix}: {reason} {version}, {pending} cluster(s) pending ({names}): not run to completion; the tick budget "
    "was spent before {projects} finished; retried tomorrow, starting there"
)
CLUSTERS_DUE_ONE = "the cluster due for GKE {version}"
CLUSTERS_DUE_MANY = "the {count} clusters due for GKE {version}"
UNGRADED_LINE = "**The upgrade readiness check couldn't read {due}.** {next}"
UNGRADED_PARKED_NEXT = "It has failed {times} in a row, so it waits until {date} to try again. " + DETAILS_IN_LOG
NOT_RUN_LINE = "**The upgrade readiness check ran out of time before it read {due}.** {next} Next time it starts with {projects}."
UNKNOWN_COUNT = ", {count} unknown"
# The two lists under the Markdown's tables: reads whose member is not graded (the first read,
# the credentials, a project or a location), and the webhook read's rows, whose member is graded
# on its other rules and `unknown` on this one.
FAILED_READS_HEADING = "Reads that failed during this run, and so are not graded:"
WEBHOOK_READ_ROWS_HEADING = "Webhook reads that failed during this run; each member is graded on its other rules and `unknown` on this one:"
UNREAD_COUNT = ", {count} not read"
READS_FAILED_DETAIL = "their kubectl read failed or the run returned nothing for them"
UNGRADED_ATTEMPTS_BEFORE_WEEKLY = 3
UNGRADED_PARKED_LOG_LINE = (
    "{prefix}: {reason} {version}, {pending} cluster(s) pending ({names}): none graded ({detail}); "
    "not graded on {attempts} consecutive attempt(s); report on the gateway pod at {path}; next attempt at the weekly refresh"
)
PARKED_KEY = "parked"
PROJECT_FAILURES_SUFFIX = "; {failures}"
PROJECT_RUN_FAILED_DETAIL = "readiness run for {project} failed: {error}"
TIMED_OUT_DETAIL = "the sandbox run timed out after {seconds}s"
# Phrases the saved report ends its header with; the one that is true for the
# branch the tick takes, so the file and the chat line agree on what happens next.
NEXT_REFRESH_PHRASE = "The next scheduled refresh is after {date} while any cluster is still pending"
NEXT_TOMORROW_PHRASE = "None of the pending clusters was graded, so the job retries tomorrow"
NEXT_WEEKLY_PHRASE = "None of the pending clusters was graded on {attempts} consecutive attempt(s), so the next attempt is at the weekly refresh"
# What the partial-table announcement is keyed on: the kinds of read error, not
# their count or text, and for a refusal the project and its cause
# (``partial_signature``), so a window of unread projects that turns daily, or a
# timeout's figure, does not re-post the line.
ERROR_KIND_UNRUN = "table not run to completion by the budget"
ERROR_KIND_TABLE_FAILED = "table failed"
# A refusal's kind carries its cause (``ReportRefused.cause``), so a refusal
# whose cause changed is a new line while a standing one is quiet (a remedy
# that changes within one cause is not announced again); the prefix is what
# the partial signature keys refusals by project on.
ERROR_KIND_REFUSED_PREFIX = "refused by the report script"
ERROR_KIND_REFUSED = ERROR_KIND_REFUSED_PREFIX + ": {cause}"
ERROR_KIND_UNRESOLVED = "project number not resolved"
# The watch writes its own read errors with the kind on them; the report
# script's carry no kind and are classified by their shape.
ERROR_KIND_KEY = "kind"
ERROR_KIND_LISTING = "listing failed"
ERROR_KIND_SERVER_CONFIG = "server config failed"
ERROR_KIND_READ = "read failed"
# Under spec.mode: next, a resolved scope that names no member (missing,
# unparseable, too-large or error) leaves the member projects out of the roster
# (#5621). The table is then partial, not complete, so nothing is retired.
ERROR_KIND_RESOLVED_SCOPE_UNREAD = "resolved scope unreadable"
# Each entry of an ungraded announcement's signature: a project and the kind
# of its failure.
SIGNATURE_PAIR_FIELDS = (MEMBER_ID_KEYS[0], ERROR_KIND_KEY)
DRY_RUN_WOULD_REPORT = "dry run: would report {version} ({reason}) for {names}"
DRY_RUN_NOTHING_DUE = "dry run: nothing due; pending versions: {versions}"
# Leads a failure line a parameter dry run prints, so a canary's failure is never read as the real job's.
DRY_RUN_FAILED_PREFIX = "dry run: "
NONE_WORD = "none"
MAX_NAMES_IN_LINE = 6
NAMES_OVERFLOW = ", +{more} more"
DATE_FORMAT = "%Y-%m-%d"


class ReportRefused(RuntimeError):
    """The report script exited with its usage code and wrote no report
    because it refused to read what it was asked: a project the declared
    scope does not list, one it lists but the install cannot read, a number
    it cannot resolve, a sandbox still marked as scoped after the declaration
    went (``refusal_detail`` knows the four), as against a sandbox that
    failed or a usage error this job does not know, which stay the plain
    failure. Its text is the reason in the install's terms with the remedy
    for its cause, composed once (``refusal_detail``) so the log lines of the
    partial table, the ungraded version and the failed tick all say the same
    thing and none relays the remedy the script wrote for an agent; ``cause`` is what
    the announcements key it on, so a changed cause is a new line, and a
    remedy that changes within one cause is not.
    ``signature`` is set where one refusal stands for a whole tick
    (``versions_by_project``): the refused projects and their causes, the key
    the tick's failure line is announced under instead of its text."""

    def __init__(self, detail: str, cause: str) -> None:
        super().__init__(detail)
        self.cause = cause
        self.signature: str | None = None
        # Every refusal the tick's failure stands for, where one stands for a
        # whole tick (``versions_by_project``); otherwise this one's cause.
        self.causes: list[str] = [cause]
        # The project the refusal names, as the reporter resolved it (``refused_project``).
        self.project: str | None = None


def refused_tick_signature(failed: dict) -> str:
    """The failure marker's key for a tick whose every run was refused: the
    refused projects and their causes, sorted, under ``FAILURE_KEY_REFUSED``."""
    return json.dumps([FAILURE_KEY_REFUSED, signature_pairs({project: exc.cause for project, exc in failed.items() if isinstance(exc, ReportRefused)})])


class SandboxTimedOut(RuntimeError):
    """The sandbox run hit the client-side timeout."""


class ScopeUnreadable(RuntimeError):
    """The operator's scope render could not be read, so whether the install declares a scope is unknown."""


class ProjectUnresolved(RuntimeError):
    """Every project the table ran is a number the report could not resolve: nothing was read under a key."""


# The fail-closed configuration faults. RuntimeErrors still, so a caller that
# catches the plain failure (the standing-outside write) keeps catching them;
# their own class is what gives the tick's line its reason and the admin ending.
class RosterMisspelled(RuntimeError):
    """A roster spelling is not a project id or number (``ROSTER_SPELLING_DETAIL``)."""


class NoProject(RuntimeError):
    """No source names a GCP project, and the report would otherwise enumerate every one (``NO_PROJECT_DETAIL``)."""


class LedgerUnusable(RuntimeError):
    """The ledger is not valid JSON, not this job's, or malformed; it is refused rather than overwritten."""


class ReportScriptMissing(RuntimeError):
    """The skill's report script is not where the image puts it: no run clears it, the
    image does. A RuntimeError still, so a project's run that hits it is that project's
    table failure, and a tick where every run did is the tick's failure line."""


class WriteFailed(Exception):
    """The ledger or a report file could not be written; the tick's result must not be claimed."""


def now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(moment: datetime) -> str:
    return moment.isoformat()


def parse_iso(value: object) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def refresh_days() -> int:
    raw = os.environ.get(REFRESH_DAYS_ENV, "").strip()
    try:
        value = int(raw)
    except ValueError:
        return REFRESH_DAYS_DEFAULT
    return value if 0 < value <= REFRESH_DAYS_MAX else REFRESH_DAYS_DEFAULT


def profile_home() -> Path:
    """The platform profile's home: HERMES_HOME itself under the ticker, or the
    profile directory beneath it from a shell in the container, so a hand run
    and the scheduled tick share one ledger."""
    home = Path(os.environ.get(HOME_ENV, DEFAULT_HOME))
    beneath = home / PROFILE_HOME
    return beneath if beneath.is_dir() else home


def watch_home() -> Path:
    override = os.environ.get(WATCH_HOME_ENV, "").strip()
    if override:
        return Path(override)
    return profile_home() / WATCH_DIR_NAME


# --- which projects ----------------------------------------------------------


def explicit_projects() -> list[str]:
    """``UPGRADE_READINESS_PROJECTS``, stripped and sorted: when set, the whole roster."""
    return sorted({p.strip() for p in os.environ.get(PROJECTS_ENV, "").split(PROJECTS_SEPARATOR) if p.strip()})


def read_cluster_scope() -> fleet_scope_targets.ScopeClusters:
    """`fleet_scope_targets.list_scope_clusters` on this pod. Under spec.mode:
    next it reads the operator's scope render, and a render that cannot be
    read is the same fault ``declared_scope`` reports, not a generic one."""
    try:
        return fleet_scope_targets.list_scope_clusters(gitops_workspace.agent_home())
    except fleet_scope_targets.ScopeRenderUnreadable as exc:
        raise ScopeUnreadable(SCOPE_UNREADABLE_DETAIL.format(error=exc)) from None


def cluster_scope() -> fleet_scope_targets.ScopeClusters | None:
    """The tick's one read of the fleet's cluster lists, which the roster and
    ``resolved_scope_gap`` both take, so the two cannot see different
    snapshots of a resolved scope the publisher rewrites mid-tick; None when
    ``UPGRADE_READINESS_PROJECTS`` names the roster, which reads neither."""
    return None if explicit_projects() else read_cluster_scope()


def roster_projects(scope: fleet_scope_targets.ScopeClusters | None = None) -> set[str]:
    """The projects `fleet_scope_targets.list_scope_clusters` names (``scope``,
    else read now): outside
    spec.mode: next the Cluster Agent profiles' identities, as stall_watch.py
    reads them (a profile whose identity cannot be read names none); under it
    every project the resolved scope names, a member nothing listed included,
    since the report lists each project's clusters itself and records the one
    it cannot read. Stripped, as every other roster source is, so the
    spelling check sees one shape."""
    if scope is None:
        scope = read_cluster_scope()
    return {entry.project.strip() for entry in scope.projects
            if entry.project.strip() and entry.project != fleet_scope_targets.UNRESOLVED_SCOPE_ROW}


def resolved_scope_gap(scope: fleet_scope_targets.ScopeClusters | None = None) -> dict | None:
    """A read error for the member projects an unusable resolved scope leaves
    out of the roster under spec.mode: next, or None. Without it the table of
    the live projects alone reads as complete, and every version only member
    clusters pend would be retired, then come back as new once the document
    returns. ``scope`` is the read the roster was built from (else read now);
    an explicit ``UPGRADE_READINESS_PROJECTS`` roster ignores the resolved
    scope, so it has no gap."""
    if explicit_projects():
        return None
    if scope is None:
        scope = read_cluster_scope()
    if not scope.next_mode or not any(e.project == fleet_scope_targets.UNRESOLVED_SCOPE_ROW for e in scope.projects):
        return None
    return {MEMBER_ID_KEYS[0]: fleet_scope_targets.UNRESOLVED_SCOPE_ROW, MEMBER_ID_KEYS[1]: None,
            ERROR_KIND_KEY: ERROR_KIND_RESOLVED_SCOPE_UNREAD, MESSAGE_KEY: scope.note or "the resolved scope names no member project"}


def projects(scope: fleet_scope_targets.ScopeClusters | None = None) -> list[str]:
    """The roster, every source of it held to the grammar the refusal parser
    reads (``ROSTER_SPELLING_REFUSED``): a spelling that cannot be a project
    fails the tick with its remedy before the report is asked for it.
    ``scope`` is the tick's ``cluster_scope`` read, else read when needed."""
    names = roster_names(scope)
    refused = [p for p in names if ROSTER_SPELLING_REFUSED.search(p)]
    if refused:
        raise RosterMisspelled(ROSTER_SPELLING_DETAIL.format(spellings=shown_names([repr(p) for p in refused])))
    return names


def roster_names(scope: fleet_scope_targets.ScopeClusters | None = None) -> list[str]:
    explicit = explicit_projects()
    if explicit:
        return explicit
    found = roster_projects(scope)
    management = os.environ.get(MANAGEMENT_PROJECT_ENV, "").strip()
    if management:
        found.add(management)
    if found:
        return sorted(found)
    try:
        completed = sandbox_exec.run(list(CONFIG_PROJECT_ARGV), timeout=PROJECT_LOOKUP_TIMEOUT_SECONDS, check=False)
    except subprocess.TimeoutExpired:
        raise RuntimeError(TIMED_OUT_DETAIL.format(seconds=PROJECT_LOOKUP_TIMEOUT_SECONDS)) from None
    configured = (completed.stdout or "").strip()
    if not configured:
        raise NoProject(NO_PROJECT_DETAIL)
    return [configured]


def project_flags(names: list[str]) -> list[str]:
    flags: list[str] = []
    for name in names:
        flags += [PROJECT_FLAG, name]
    return flags


# --- the sandbox hop -------------------------------------------------------


def skill_scripts_dir() -> Path:
    override = os.environ.get(SKILL_SCRIPTS_DIR_ENV, "").strip()
    candidates = [Path(override)] if override else [Path(IMAGE_SKILL_SCRIPTS_DIR), LOCAL_SKILL_SCRIPTS_DIR]
    for candidate in candidates:
        if (candidate / (REPORT_MODULE + PYTHON_SOURCE_SUFFIX)).is_file():
            return candidate
    raise ReportScriptMissing(f"{REPORT_MODULE}.py not found under {', '.join(str(c) for c in candidates)}")


def scope_args_path() -> Path:
    """The ``fleet_scope_args`` this job imported, the one it parses refusals
    by, which the loader hands the sandbox so the report script formats them
    with the same constants: the same file by construction, wherever the
    import resolved (beside this script in the image)."""
    return Path(fleet_scope_args.__file__).resolve()


def _stamped(path: Path, scripts: Path, root: str | None) -> str:
    """The path a shipped file is known by in the sandbox: where it was read from on the
    agent side, or the same path under ``root`` when a caller re-roots the set (the tests
    do, to a directory that does not exist, so a read can only come from the shipped set)."""
    return str(path) if root is None else str(Path(root) / path.relative_to(scripts))


def shipped_modules(root: str | None = None) -> dict[str, tuple[str, str, bool]]:
    """Every module the loader ships, by import name: its source, the path it is known by
    (the module's ``__file__`` in the sandbox, so the report's own path-relative lookups
    are unchanged) and whether it is a package. Every ``.py`` under the skill's scripts
    directory except the tests, so a module a later rule adds ships without a change here,
    and an import the set does not satisfy fails the loader tests rather than the job;
    plus this image's ``fleet_scope_args``, which the report imports."""
    scripts = skill_scripts_dir()
    shipped: dict[str, tuple[str, str, bool]] = {}
    for path in sorted(scripts.rglob("*" + PYTHON_SOURCE_SUFFIX)):
        relative = path.relative_to(scripts)
        if PYCACHE_DIR in relative.parts or relative.name.startswith(SKILL_TEST_PREFIX):
            continue
        parts = list(relative.with_suffix("").parts)
        is_package = parts[-1] == PACKAGE_INIT
        if is_package:
            parts = parts[:-1]
        shipped[MODULE_SEPARATOR.join(parts)] = (path.read_text(encoding="utf-8"), _stamped(path, scripts, root), is_package)
    # The collectors' scope module this job imported, not the skill's: the report imports
    # it, and shipping the copy this job parses refusals by keeps the sandbox image's copy
    # out of the format.
    scope_args = scope_args_path()
    shipped[SCOPE_ARGS_MODULE] = (scope_args.read_text(encoding="utf-8"), str(scope_args) if root is None else str(Path(root) / scope_args.name), False)
    return shipped


def shipped_data(root: str | None = None) -> dict[str, str]:
    """Every data file the loader ships, by the path it is known by (beside its module, so
    ``pkgutil.get_data(module, name)`` finds it through the finder): every file under the
    skill's scripts directory that is not a module, a test or a test fixture. Today that is
    the removal table the shape tables and the GitOps scan share."""
    scripts = skill_scripts_dir()
    data: dict[str, str] = {}
    for path in sorted(scripts.rglob("*")):
        relative = path.relative_to(scripts)
        if not path.is_file() or path.suffix == PYTHON_SOURCE_SUFFIX or relative.name.startswith(SKILL_TEST_PREFIX):
            continue
        if any(part in SKILL_DATA_SKIPPED_DIRS for part in relative.parts):
            continue
        data[_stamped(path, scripts, root)] = path.read_text(encoding="utf-8")
    return data


def loader_preamble(root: str | None = None) -> str:
    """The first part of the sandbox program: the shipped modules and data files as
    literals behind a meta-path finder, so ``import fleet_upgrade_report`` and every import
    under it resolve from them, in whatever order the imports ask, each module's
    ``__file__`` the path it is known by, and a module's ``pkgutil.get_data`` reads the
    shipped file beside it (the finder is the module's loader, and serves the data)."""
    return "\n".join(
        [
            "import contextlib, importlib, importlib.abc, importlib.util, io, json, os, shutil, sys, tempfile",
            f"SOURCES = {shipped_modules(root)!r}",
            f"DATA = {shipped_data(root)!r}",
            "class Shipped(importlib.abc.MetaPathFinder, importlib.abc.Loader):",
            "    def find_spec(self, name, path=None, target=None):",
            "        entry = SOURCES.get(name)",
            "        return None if entry is None else importlib.util.spec_from_loader(name, self, origin=entry[1], is_package=entry[2])",
            "    def create_module(self, spec):",
            "        return None",
            "    def exec_module(self, module):",
            "        source, file, _ = SOURCES[module.__name__]",
            "        module.__file__ = file",
            "        exec(compile(source, file, 'exec'), module.__dict__)",
            "    def get_data(self, path):",
            "        if path in DATA:",
            "            return DATA[path].encode('utf-8')",
            "        with open(path, 'rb') as handle:",
            "            return handle.read()",
            "sys.meta_path.insert(0, Shipped())",
            "",
        ]
    )


def loader_source(argv: list[str]) -> str:
    """The program ``python3 -I -`` runs in the sandbox: the skill's modules behind a
    finder (``loader_preamble``), the report imported through it, then ``main`` with
    ``argv`` plus an output path and a rollout record inside a private temporary
    directory, its tables captured, the directory removed, and one JSON envelope printed
    after a sentinel line."""
    return loader_preamble() + "\n".join(
        [
            f"ARGV = {json.dumps(argv)}",
            f"SENTINEL = {json.dumps(ENVELOPE_SENTINEL)}",
            f"report = importlib.import_module({json.dumps(REPORT_MODULE)})",
            f"private = tempfile.mkdtemp(prefix={json.dumps(SANDBOX_TMP_PREFIX)})",
            f"output = os.path.join(private, {json.dumps(SANDBOX_OUTPUT_NAME)})",
            f"state = os.path.join(private, {json.dumps(SANDBOX_STATE_DIR_NAME)})",
            "tables = io.StringIO()",
            "data = None",
            "try:",
            "    with contextlib.redirect_stdout(tables):",
            f"        code = report.main(ARGV + [{json.dumps(OUTPUT_FLAG)}, output, {json.dumps(STATE_DIR_FLAG)}, state])",
            "    if os.path.exists(output):",
            "        with open(output, encoding='utf-8') as handle:",
            "            data = json.load(handle)",
            "finally:",
            "    shutil.rmtree(private, ignore_errors=True)",
            "print(SENTINEL)",
            f"print(json.dumps({{{json.dumps(ENVELOPE_EXIT_KEY)}: code, {json.dumps(ENVELOPE_TABLES_KEY)}: tables.getvalue(), {json.dumps(ENVELOPE_REPORT_KEY)}: data}}))",
            "",
        ]
    )


def envelope_line(stdout: str) -> str | None:
    """The JSON line after the last line that is exactly the sentinel. The
    sentinel inside a tenant-written string sits on the JSON line itself, never
    alone on a line, so it cannot shift the split."""
    lines = stdout.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].strip() == ENVELOPE_SENTINEL:
            return lines[index + 1].strip() if index + 1 < len(lines) else None
    return None


def declared_scope() -> fleet_scope_targets.ScopeTargets | None:
    """The install's declared scope as the reconcile resolved it, read on this
    pod (the sandbox cannot read the snapshot), or None on an install that
    declares none. A render the operator wrote that cannot be read is a fault,
    not an undeclared install: the tick fails with the reason rather than hand
    the report a bare ``--project`` a scoped sandbox refuses."""
    try:
        return fleet_scope_targets.declared_scope_targets()
    except fleet_scope_targets.ScopeRenderUnreadable as exc:
        raise ScopeUnreadable(SCOPE_UNREADABLE_DETAIL.format(error=exc)) from None


def scope_flags(scope: fleet_scope_targets.ScopeTargets | None) -> list[str]:
    """What hands the report the declared scope beside ``--project``: nothing
    on an install that declares none, where the report reads the project as
    before; on one that does, the resolved scope as the platform_control
    ``fleet_scope`` tool hands it to the SOPs (``ScopeTargets.collector_args``:
    ``--scope-projects`` with the projects the reconcile read, ``--scope-unread``
    with the declared ones it could not), the remedy the report's own refusal
    names. Under ``--project`` the report then does what it does for an
    agent's override (``DeclaredScope.override_error``): it reads the one
    project when the id it resolves is inside the set, and refuses it with the
    reason when it is not, the unread flag giving the reason for a declared
    project the install could not read. The projects this pod decided on
    (``projects``) are not all inside by construction: the reconcile keeps a
    profile the scope never produced (one onboarded by hand before the scope
    was declared) and, until its second clean run after the removal, a project
    removed from the declaration,
    and a hand run may name anything in ``UPGRADE_READINESS_PROJECTS``; such a
    project's run is a table failure named in the partial line, not a read the
    declaration did not allow; the table carries it under its own kind
    (``ReportRefused``), so the partial line tells it from a sandbox that
    fails. Until a reconcile tick writes a snapshot that answers (the first on
    a new install, the next on one whose snapshot predates the ``boundary``
    key and declares nothing) the render answers: the management project is the one project read
    (none when the host is spelled by number, which the render cannot match to an id),
    and every project the declaration names explicitly goes as unread, so the
    report refuses another project, with that reason, until that tick. The whole set goes because nothing
    records this argv: it is one line of the loader on the sandbox command's
    stdin, beside both scripts' sources."""
    if scope is None:
        return []
    # No --scope-exclude-clusters, on purpose: the watch's report still lists
    # and grades the versions of the clusters spec.scope.exclude.clusters
    # excludes, through control-plane reads (#3081, narrowed by #3461); the
    # report enumerates by project, so the scope goes without its cluster
    # exclusion, and report_argv names them for the in-cluster reads it skips.
    return list(dataclasses.replace(scope, excluded_clusters=()).collector_argv())


def report_argv(names: list[str], readiness: bool, scope: fleet_scope_targets.ScopeTargets | None) -> list[str]:
    argv = project_flags(names) + scope_flags(scope)
    if readiness:
        argv += [READINESS_FLAG, KUBECONFIG_DIR_FLAG, SANDBOX_KUBECONFIG_DIR]
        if scope is not None and scope.excluded_clusters:
            argv += [READINESS_EXCLUDED_FLAG, ",".join(
                fleet_scope_args.format_cluster_ref(*triple) for triple in scope.excluded_clusters)]
    return argv


def run_report(
    names: list[str], readiness: bool, *, scope: fleet_scope_targets.ScopeTargets | None, outside_stands: bool, timeout: float | None = None
) -> dict:
    """Run the skill's report in the sandbox and return the envelope:
    ``{"exit": int, "tables": str, "report": dict | None}``. ``outside_stands``
    is whether the last tick filed the project asked for as outside the
    resolved scope, which ``refusal_cause`` keeps while the scope is merely
    unresolved again."""
    if SCRIPT_BROKER is not None:
        # Script mode reads the version table through the broker; it never grades readiness.
        if readiness:
            raise RuntimeError("script mode doesn't run the readiness report")
        return run_report_from_routes(names, SCRIPT_BROKER)
    if timeout is None:
        timeout = READINESS_TIMEOUT_SECONDS if readiness else VERSION_TABLE_TIMEOUT_SECONDS
    try:
        completed = sandbox_exec.run(
            [PYTHON_EXECUTABLE, PYTHON_ISOLATED_FLAG, STDIN_SCRIPT_ARG],
            timeout=timeout,
            check=False,
            stdin=loader_source(report_argv(names, readiness, scope)),
        )
    except subprocess.TimeoutExpired:
        raise SandboxTimedOut(TIMED_OUT_DETAIL.format(seconds=int(timeout))) from None
    stdout = completed.stdout or ""
    excerpt = " ".join((completed.stderr or "").split())[:STDERR_EXCERPT_CHARS]
    envelope_text = envelope_line(stdout)
    if envelope_text is None:
        detail = excerpt or " ".join(stdout.split())[:STDERR_EXCERPT_CHARS]
        raise RuntimeError(f"sandbox exited {completed.returncode} without a report: {detail}")
    envelope = json.loads(envelope_text)
    if not isinstance(envelope.get(ENVELOPE_REPORT_KEY), dict):
        detail = f"report script exited {envelope.get(ENVELOPE_EXIT_KEY)} and wrote no report: {excerpt}"
        if envelope.get(ENVELOPE_EXIT_KEY) == REPORT_USAGE_EXIT:
            refusal = refusal_detail(completed.stderr or "", scope, outside_stands=outside_stands)
            if refusal is not None:
                refused = ReportRefused(*refusal)
                refused.project = refused_project(completed.stderr or "")
                raise refused
        raise RuntimeError(detail)
    return envelope


def refusal_pattern(template: str) -> re.Pattern:
    """The report script's message as a pattern: its text verbatim, each
    placeholder a named group."""
    pattern = re.escape(template)
    for field in REFUSAL_FIELDS:
        shape = REFUSAL_TOKEN_PATTERN if field in REFUSAL_TOKEN_FIELDS else REFUSAL_FIELD_PATTERN
        pattern = pattern.replace(re.escape("{" + field + "}"), shape.format(field=field))
    return re.compile(pattern)


def unresolved_note(scope: fleet_scope_targets.ScopeTargets | None) -> str | None:
    """Why the declared scope is not resolved, when it is not: the render's
    note while no snapshot answers, else the fixed unresolved row's (a carried
    tick, a failed container or selector lookup); None for a resolved scope."""
    if scope is None:
        return None
    if scope.note:
        return scope.note
    if any(project == fleet_scope_args.UNRESOLVED_SCOPE_ROW for project, _ in scope.unread):
        # The collectors' note says no resolved set was written; true only while the
        # declaration resolved nothing, else the set is there and short.
        return PARTLY_UNRESOLVED_SCOPE_NOTE if scope.projects else fleet_scope_args.UNRESOLVED_SCOPE_NOTE
    return None


def refusal_cause(kind: str, fields: dict[str, str], scope: fleet_scope_targets.ScopeTargets | None, *, outside_stands: bool = False) -> str:
    """What a refusal is filed under: its kind, with the outcome for a project
    the install could not read (a project declared and then found unread, or
    unread for a new reason, is a new cause) and, for a project outside the
    scope, the declaration's and the scope's state: one whose row the
    reconcile marks retiring is retiring from the declaration, whatever else
    the scope says, since the reconcile has judged it and an unclean run does
    not unjudge it; one an exclude entry names is excluded, whatever the scope
    resolved; otherwise outside a scope not yet resolved is one cause and
    outside the resolved scope another,
    except that a project last filed as outside the resolved scope under a
    declaration that named every container this one does (``outside_stands``,
    from ``stands_outside``) keeps that cause while the scope is merely
    unresolved again, since a failed lookup carries the members it had and
    the project is no more inside than it was: the scope resolving is the
    news, not the lookup failing. False where no record exists, the first
    tick's answer."""
    project = fields.get(REFUSAL_PROJECT_FIELD, "")
    if kind == REFUSAL_OUTSIDE and scope is not None and project in scope.retiring:
        return REFUSAL_RETIRING
    if kind == REFUSAL_OUTSIDE and scope is not None and scope.excludes(project):
        return REFUSAL_EXCLUDED
    if kind == REFUSAL_OUTSIDE and unresolved_note(scope) and not outside_stands:
        return REFUSAL_OUTSIDE_UNRESOLVED
    if kind == REFUSAL_UNREAD:
        return REFUSAL_UNREAD.format(outcome=fields[REFUSAL_OUTCOME_FIELD])
    return kind


def refusal_remedy(cause: str, fields: dict[str, str], scope: fleet_scope_targets.ScopeTargets | None) -> str:
    """The remedy for a refusal, by its cause: a project outside a scope the
    reconcile has resolved is declared or dropped from the roster, with the
    exclude entry named too where one is a project number; one the reconcile
    has retiring needs nothing, its profile pruned on the next clean run, and
    is declared again only if the removal was a mistake, or loses the exclude
    entry where one matches it; one an exclude
    entry matches loses the entry or is declared, or leaves the roster;
    outside a scope the reconcile has not resolved, the line names both ways
    out and returns when the scope resolves; a project the install could not
    read is read access for a denial, the cap, the wait for the reconcile, or,
    for a listing that did not finish, the next tick that lists it, by the
    outcome it recorded."""
    if cause == REFUSAL_OUTSIDE:
        if scope is not None and any(is_project_number(entry) for entry in scope.excluded):
            return REMEDY_DECLARE_OR_NUMBERED
        return REMEDY_DECLARE
    if cause == REFUSAL_EXCLUDED:
        return REMEDY_EXCLUDED
    if cause == REFUSAL_RETIRING:
        if scope is not None and scope.excludes(fields.get(REFUSAL_PROJECT_FIELD, "")):
            return REMEDY_RETIRING_EXCLUDED
        return REMEDY_RETIRING
    if cause == REFUSAL_OUTSIDE_UNRESOLVED:
        return REMEDY_OUTSIDE_UNRESOLVED.format(note=unresolved_note(scope))
    if cause.startswith(REFUSAL_UNREAD.split("{")[0]):
        return UNREAD_REMEDIES.get(fields[REFUSAL_OUTCOME_FIELD], REMEDY_READ_ACCESS)
    if cause == REFUSAL_NUMBER:
        return REMEDY_ID
    if not os.environ.get(fleet_scope_targets.SCOPE_FILE_ENV):
        return REMEDY_SCOPE_UNSEEN
    return REMEDY_SANDBOX_RESTART


def refusal_detail(stderr: str, scope: fleet_scope_targets.ScopeTargets | None, *, outside_stands: bool = False) -> tuple[str, str] | None:
    """What a refusal by the report script reads as, in the install's terms,
    and the cause it is filed under: the message matched against the script's
    own constants, re-said with what it named (the scope it lists shortened
    to a few names; a project an exclude entry names said as excluded; one
    the reconcile has retiring said as such, with the exclude entry that
    matches it where one does; an empty resolved set said as
    such; an unresolved scope with the scope's own
    note on a project it lists as unresolved) and the remedy for its cause
    (``refusal_remedy``); None for a usage exit this job does not know, which
    is reported as the script wrote it. ``outside_stands`` as for
    ``refusal_cause``."""
    text = " ".join(stderr.split())
    for template, said, kind in REFUSAL_REASONS:
        found = refusal_pattern(template).search(text)
        if not found:
            continue
        fields = found.groupdict()
        if REFUSAL_PROJECTS_FIELD in fields:
            fields[REFUSAL_PROJECTS_FIELD] = shown_names(fields[REFUSAL_PROJECTS_FIELD].split(fleet_scope_args.OVERRIDE_PROJECTS_SEPARATOR))
        reason = said.format(**fields)
        cause = refusal_cause(kind, fields, scope, outside_stands=outside_stands)
        if cause == REFUSAL_EXCLUDED:
            reason = EXCLUDED_REASON.format(project=fields[REFUSAL_PROJECT_FIELD])
        elif cause == REFUSAL_RETIRING:
            said_retiring = RETIRING_EXCLUDED_REASON if scope is not None and scope.excludes(fields[REFUSAL_PROJECT_FIELD]) else RETIRING_REASON
            reason = said_retiring.format(project=fields[REFUSAL_PROJECT_FIELD])
        elif kind == REFUSAL_OUTSIDE and scope is not None and not scope.projects:
            reason = EMPTY_SCOPE_REASON.format(project=fields[REFUSAL_PROJECT_FIELD])
        note = unresolved_note(scope)
        if note and kind == REFUSAL_UNREAD and fields.get(REFUSAL_OUTCOME_FIELD) == fleet_scope_targets.OUTCOME_UNRESOLVED:
            reason = f"{reason}; {note}"
        return REFUSED_DETAIL.format(reason=reason, remedy=refusal_remedy(cause, fields, scope)), cause
    return None


def refused_project(stderr: str) -> str | None:
    """The project a refusal by the report script names, as the script wrote it:
    the id it resolved a number to when the describe succeeded, the spelling it
    was handed otherwise; None when the message names none."""
    text = " ".join(stderr.split())
    for template, _said, _kind in REFUSAL_REASONS:
        found = refusal_pattern(template).search(text)
        if found:
            return found.groupdict().get(REFUSAL_PROJECT_FIELD) or None
    return None


# --- project identity ------------------------------------------------------


def is_project_number(spelling: str) -> bool:
    """A roster spelling that is a project number, not an id: an id begins
    with a letter, and the report script resolves only an all-digit spelling
    (``fleet_upgrade_report._normalise_project_id``)."""
    return spelling.isdigit()


def canonical_project(spelling: str, ids: dict[str, str]) -> str:
    """The id the ledger keys a project by: the one learned for the spelling,
    else the spelling itself. No member is ever keyed by a number
    (``learn_project_id``); for a number no run has resolved, the spelling this
    returns names the project in the table's own read errors and matches the
    spelling against itself in the sets the sweep keeps."""
    return ids.get(spelling, spelling)


def learn_project_id(ids: dict[str, str], spelling: str, resolved: object) -> str | None:
    """Decide, from the ``projects`` a table run resolved for ``spelling``, the
    id the run is read under, learning it when the run resolved one: an id
    that differs from the spelling, or the spelling itself when it is an id. A
    number echoing itself was not resolved (on a day ``projects describe``
    fails the report script hands back the number it was asked for), and a
    number is keyed only by a learned id: the run is read under the id learned
    earlier, if any, and otherwise under nothing, ``None``, which the caller
    records as that spelling's listing failure and keys no member by, so the
    ledger never holds a key a later reader cannot join against. A report
    without a usable ``projects`` learns nothing and is read the same way."""
    if isinstance(resolved, list) and len(resolved) == 1 and isinstance(resolved[0], str) and resolved[0]:
        learned = resolved[0]
        if learned != spelling:
            ids[spelling] = learned
        elif not is_project_number(spelling):
            ids.setdefault(spelling, spelling)
    return ids.get(spelling) if is_project_number(spelling) else canonical_project(spelling, ids)


# --- the gate --------------------------------------------------------------


def member_key(member: dict) -> str:
    return MEMBER_KEY_SEPARATOR.join(str(member.get(k, "")) for k in MEMBER_ID_KEYS)


def canonical_member_key(member: dict, ids: dict[str, str]) -> str:
    """The member key with the project as its learned id: a report that fell
    back to a numbered spelling keys the same cluster the way the ledger does."""
    canonical = dict(member)
    canonical[MEMBER_ID_KEYS[0]] = canonical_project(str(member.get(MEMBER_ID_KEYS[0], "")), ids)
    return member_key(canonical)


def canonicalise_projects(report: dict, ids: dict[str, str]) -> None:
    """Rewrite the project of every member and every read error to its learned
    id in place, before anything reads the envelope. On a day ``projects
    describe`` fails the report script keys both by the numbered spelling it
    was asked for, and a reader that joins them against the ledger's id-keyed
    clusters (the unlisted and unconfigured sets, the failed reads, the version
    slice) would otherwise count a project it did not read as read."""
    for key in PROJECT_KEYED_LISTS:
        for entry in report.get(key) or []:
            project = entry.get(MEMBER_ID_KEYS[0])
            if project is not None:
                entry[MEMBER_ID_KEYS[0]] = canonical_project(str(project), ids)


def pending_targets(report: dict, ids: dict[str, str] | None = None) -> dict[str, list[str]]:
    """Target version -> the clusters below it, from the report's members."""
    pending: dict[str, list[str]] = {}
    for member in report.get(MEMBERS_KEY) or []:
        # The report grades a stripped copy of the version and stores the raw
        # one; the key the ledger and the report directory get is the shape the
        # ledger's reader accepts, and anything else is not a version.
        target = str(member.get(TARGET_KEY) or "").strip()
        if not VERSION_KEY_RE.fullmatch(target) or member.get(STATUS_KEY) not in BEHIND_STATUSES:
            continue
        key = canonical_member_key(member, ids or {})
        if key not in pending.setdefault(target, []):
            pending[target].append(key)
    return {version: sorted(keys) for version, keys in pending.items()}


def error_kind(error: dict) -> str:
    if error.get(ERROR_KIND_KEY):
        return str(error[ERROR_KIND_KEY])
    if not error.get(MEMBER_ID_KEYS[1]):
        return ERROR_KIND_LISTING
    if not error.get(MEMBER_ID_KEYS[-1]):
        return ERROR_KIND_SERVER_CONFIG
    return ERROR_KIND_READ


def partial_signature(read_errors: list) -> str:
    """The announcement key for a partial table: the kinds of read error, not
    their count, since how many projects a morning's latency leaves unread
    moves day to day while the condition is the same; and, for a refusal, the
    project and the cause as well, since that is a standing, per-project
    condition only the operator clears, named nowhere but this line: a second
    refused project, or a refusal whose cause changed, is a new line, while
    the same refusal stays quiet, its remedy included. One pair per project, as
    the ungraded key has: both spellings of a project, run on the tick its id
    is learned, are one refusal, as the next tick that runs it once says."""
    kinds = {error_kind(error) for error in read_errors}
    refusals = signature_pairs(
        {str(error.get(MEMBER_ID_KEYS[0])): error_kind(error) for error in read_errors if error_kind(error).startswith(ERROR_KIND_REFUSED_PREFIX)}
    )
    return json.dumps(sorted(kind for kind in kinds if not kind.startswith(ERROR_KIND_REFUSED_PREFIX)) + refusals)


def unlisted_projects(read_errors: list) -> set[str]:
    """Projects whose clusters this tick's table did not enumerate: a failed or
    unrun listing is an error with a project and no location."""
    return {error.get(MEMBER_ID_KEYS[0]) for error in read_errors if error.get(MEMBER_ID_KEYS[0]) and not error.get(MEMBER_ID_KEYS[1])}


def prune_read_projects(ledger: dict, pending: dict[str, list[str]], names: list[str], read_errors: list, ids: dict[str, str]) -> None:
    """A project the table listed this tick is the truth for its clusters: a
    ledger version keeps, from that project, only the clusters the table still
    shows below it. Without this a version whose clusters upgraded kept its
    stale list while the table stayed partial, and a later carry-forward
    reported those clusters as pending again."""
    read = {canonical_project(name, ids) for name in names} - unlisted_projects(read_errors)
    unconfigured = {
        (error.get(MEMBER_ID_KEYS[0]), error.get(MEMBER_ID_KEYS[1]))
        for error in read_errors
        if error.get(MEMBER_ID_KEYS[1]) and not error.get(MEMBER_ID_KEYS[-1])
    }

    def settled(key: str) -> bool:
        parts = key.split(MEMBER_KEY_SEPARATOR)
        return parts[0] in read and tuple(parts[:2]) not in unconfigured

    for version, entry in ledger[TARGETS_KEY].items():
        still = set(pending.get(version, []))
        entry[PENDING_KEY] = [key for key in entry.get(PENDING_KEY) or [] if not settled(key) or key in still]


def carry_forward_unlisted(
    pending: dict[str, list[str]], ledger: dict, read_errors: list, names: list[str] | None = None, ids: dict[str, str] | None = None
) -> None:
    """A project whose ``clusters list`` failed (an error with no location),
    or a location whose ``get-server-config`` failed (an error with a location
    and no cluster, which leaves its clusters with no target), contributed no
    pending members, so those clusters would drop out of every version's
    pending set and rejoin a week later under a version already recorded.
    Keep them pending from the ledger instead; the readiness run then counts
    them as not read, and a version with nothing graded is not recorded.
    Under spec.mode: next an unusable resolved scope (``resolved_scope_gap``'s
    row) leaves the member projects out of ``names`` (the roster, by its
    spellings) without naming them, so every project outside it is unlisted."""
    unlisted = unlisted_projects(read_errors)
    roster = {canonical_project(name, ids or {}) for name in names or []}

    def held(project: str) -> bool:
        return project in unlisted or (fleet_scope_targets.UNRESOLVED_SCOPE_ROW in unlisted and project not in roster)

    unconfigured = {
        (error.get(MEMBER_ID_KEYS[0]), error.get(MEMBER_ID_KEYS[1]))
        for error in read_errors
        if error.get(MEMBER_ID_KEYS[1]) and not error.get(MEMBER_ID_KEYS[-1])
    }
    if not unlisted and not unconfigured:
        return
    for version, entry in ledger[TARGETS_KEY].items():
        kept = [
            key for key in entry.get(PENDING_KEY) or []
            if held(project_of(key)) or tuple(key.split(MEMBER_KEY_SEPARATOR)[:2]) in unconfigured
        ]
        if kept:
            merged = sorted(set(pending.get(version, [])) | set(kept))
            pending[version] = merged


def empty_ledger() -> dict:
    return {
        LEDGER_SCHEMA_KEY: LEDGER_SCHEMA_VERSION, TARGETS_KEY: {}, LAST_TICK_KEY: None, ANNOUNCED_KEY: {},
        TABLE_RUNS_KEY: {}, READINESS_RUNS_KEY: {}, PROJECT_IDS_KEY: {}, TABLE_ERRORS_KEY: [], STANDING_OUTSIDE_KEY: {},
    }


def announced(ledger: dict) -> dict:
    return ledger.setdefault(ANNOUNCED_KEY, {})


def load_ledger(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return empty_ledger()
    except ValueError as exc:
        raise LedgerUnusable(f"ledger at {path} is not valid JSON ({exc}); refusing to overwrite it") from None
    if not isinstance(data, dict) or not isinstance(data.get(TARGETS_KEY), dict):
        raise LedgerUnusable(f"ledger at {path} is not this job's ledger; refusing to overwrite it")
    for version, entry in data[TARGETS_KEY].items():
        shape_ok = (
            isinstance(version, str)
            and VERSION_KEY_RE.fullmatch(version) is not None
            and isinstance(entry, dict)
            and isinstance(entry.get(PENDING_KEY), list)
            and all(isinstance(c, str) for c in entry[PENDING_KEY])
            and (entry.get(LAST_REPORT_KEY) is None or parse_iso(entry.get(LAST_REPORT_KEY)) is not None)
        )
        if not shape_ok:
            raise LedgerUnusable(f"ledger at {path} has a malformed entry for {version}; refusing to overwrite it")
    block = data.get(ANNOUNCED_KEY)
    if block is None:
        data[ANNOUNCED_KEY] = {}
    elif not announced_shape_ok(block):
        raise LedgerUnusable(f"ledger at {path} has a malformed {ANNOUNCED_KEY} block; refusing to overwrite it")
    # A null map is the absent one: ``setdefault`` and ``get`` would otherwise
    # hand the None back on the next due or retired version.
    if data[ANNOUNCED_KEY].get(ANNOUNCED_UNGRADED_KEY) is None:
        data[ANNOUNCED_KEY][ANNOUNCED_UNGRADED_KEY] = {}
    for key in (TABLE_RUNS_KEY, READINESS_RUNS_KEY, PROJECT_IDS_KEY):
        runs = data.get(key)
        data[key] = {k: v for k, v in runs.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(runs, dict) else {}
    errors = data.get(TABLE_ERRORS_KEY)
    data[TABLE_ERRORS_KEY] = [e for e in errors if isinstance(e, dict)] if isinstance(errors, list) else []
    standing = data.get(STANDING_OUTSIDE_KEY)
    data[STANDING_OUTSIDE_KEY] = (
        {project: [c for c in containers if isinstance(c, str)] for project, containers in standing.items() if isinstance(project, str) and isinstance(containers, list)}
        if isinstance(standing, dict) else {}
    )
    return data


def announced_shape_ok(block: object) -> bool:
    if not isinstance(block, dict):
        return False
    partial = block.get(ANNOUNCED_PARTIAL_KEY)
    if partial is not None and not isinstance(partial, str):
        return False
    ungraded = block.get(ANNOUNCED_UNGRADED_KEY)
    if ungraded is None:
        return True
    if not isinstance(ungraded, dict):
        return False
    return all(
        isinstance(entry, dict)
        and isinstance(entry.get(DETAIL_KEY), str)
        and isinstance(entry.get(ATTEMPTS_KEY), int)
        and isinstance(entry.get(PARKED_KEY, False), bool)
        and (entry.get(SIGNATURE_KEY) is None or signature_shape_ok(entry[SIGNATURE_KEY]))
        for entry in ungraded.values()
    )


def signature_shape_ok(signature: object) -> bool:
    return isinstance(signature, list) and all(
        isinstance(pair, list) and len(pair) == len(SIGNATURE_PAIR_FIELDS) and all(isinstance(part, str) for part in pair) for pair in signature
    )


def save_ledger(path: Path, ledger: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + LEDGER_TMP_SUFFIX)
    tmp.write_text(json.dumps(ledger, indent=JSON_INDENT, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def decide(
    ledger: dict, pending: dict[str, list[str]], now: datetime, days: int, retire: bool = True, dry_run: bool = False
) -> tuple[dict[str, str], list[str]]:
    """Apply the gate. Returns (due: version -> reason, retired versions) and
    updates the ledger's targets in place: new versions get ``first_seen``,
    every pending version its current cluster list, and, when ``retire`` is
    set (a complete version table), versions no cluster is pending go. A
    ``last_report_at`` in the future counts as never reported."""
    targets = ledger[TARGETS_KEY]
    due: dict[str, str] = {}
    interval = timedelta(days=days) - timedelta(seconds=REFRESH_SLACK_SECONDS)
    for version, clusters in sorted(pending.items()):
        entry = targets.get(version)
        if entry is None:
            targets[version] = {FIRST_SEEN_KEY: iso(now), LAST_REPORT_KEY: None, PENDING_KEY: clusters}
            due[version] = REASON_NEW
            continue
        entry[PENDING_KEY] = clusters
        last = parse_iso(entry.get(LAST_REPORT_KEY))
        if last is None or last > now:
            due[version] = REASON_NEW
        elif now - last >= interval:
            due[version] = REASON_REFRESH
    # A version no cluster is pending goes when the table was complete, or when
    # every project that pended it was read this tick and none still does.
    retired = sorted(version for version in targets if version not in pending and (retire or not targets[version].get(PENDING_KEY)))
    if dry_run:
        return due, retired
    for version in retired:
        del targets[version]
    return due, retired


# --- the report files ------------------------------------------------------


def settled_against(listing: tuple[str, str], version: str) -> bool:
    """True when a listed member is definitely no longer below ``version``: a
    graded position at or above it, or a graded lag toward a different target.
    An unresolved target (status unknown, empty target) settles nothing."""
    status, target = listing
    if status in SETTLED_STATUSES:
        return True
    return status in BEHIND_STATUSES and bool(target) and target != version


def settle_from_readiness(report: dict, pending: dict[str, list[str]], ledger: dict) -> list[str]:
    """A readiness run lists every cluster of its project, including one the
    version table did not reach this tick. A listed cluster that is no longer
    below a version leaves that version's pending set, here and in the ledger,
    so it is neither reported pending nor graded against a version it has
    passed. Returns the versions left with no pending cluster, for retirement."""
    listed: dict[str, tuple[str, str]] = {}
    for member in report.get(MEMBERS_KEY) or []:
        listed[canonical_member_key(member, ledger.get(PROJECT_IDS_KEY) or {})] = (str(member.get(STATUS_KEY) or ""), str(member.get(TARGET_KEY) or "").strip())
    emptied: list[str] = []
    for version in list(pending):
        kept = [
            key for key in pending[version]
            if key not in listed or not settled_against(listed[key], version)
        ]
        pending[version] = kept
        if version in ledger[TARGETS_KEY]:
            ledger[TARGETS_KEY][version][PENDING_KEY] = kept
        if not kept:
            emptied.append(version)
    return emptied


def readiness_verdicts(report: dict, clusters: list[str]) -> tuple[list[str], list[str], list[str], list[str]]:
    """The blocked, ready, unknown and unread clusters among ``clusters``, by
    member key. ``unknown`` is a verdict the script gave (an exclusion, a pool
    or a webhook read it could not decide) and counts as graded; ``unread`` is a
    cluster the run returned no member for, one whose first kubectl read the
    report lists under ``errors`` (``unread_row``) and that the script graded
    ``unknown`` for want of that read, or one graded ``unknown`` in a location
    whose ``get-server-config`` failed (an ``errors`` entry with a location and
    no cluster), which left it no target. A row the second, webhook read wrote
    is a graded ``unknown``, not an unread member. A
    ``blocked`` verdict stands whatever the kubectl read did: the script grades
    a covering exclusion or blocking skew from cluster metadata and says a
    definite blocker beats an unknown."""
    wanted = set(clusters)
    errors = report.get(ERRORS_KEY) or []
    failed_reads = {member_key(error) for error in errors if unread_row(error)}
    failed_locations = {
        (error.get(MEMBER_ID_KEYS[0]), error.get(MEMBER_ID_KEYS[1]))
        for error in errors
        if error.get(MEMBER_ID_KEYS[1]) and not error.get(MEMBER_ID_KEYS[-1])
    }
    buckets: dict[str, list[str]] = {READINESS_BLOCKED: [], READINESS_READY: [], READINESS_UNKNOWN: []}
    for member in report.get(MEMBERS_KEY) or []:
        key = member_key(member)
        if key not in wanted:
            continue
        status = (member.get(READINESS_KEY) or {}).get(STATUS_KEY)
        location = (member.get(MEMBER_ID_KEYS[0]), member.get(MEMBER_ID_KEYS[1]))
        read_failed = key in failed_reads or (location in failed_locations and status == READINESS_UNKNOWN)
        if read_failed and status != READINESS_BLOCKED:
            continue
        if status in buckets:
            buckets[status].append(key)
    seen = {k for keys in buckets.values() for k in keys}
    unread = sorted(wanted - seen)
    return sorted(buckets[READINESS_BLOCKED]), sorted(buckets[READINESS_READY]), sorted(buckets[READINESS_UNKNOWN]), unread


def webhook_read_row(error: dict) -> bool:
    """Whether an ``errors`` row is one the second, webhook read wrote (``read: webhooks``). When
    it is the member's only row, the member's PDB, maintenance and skew rules were graded and
    ``unknown`` is its verdict, not an absence, so the member is graded and the row is listed
    apart, unless the summary counts the member as unread on another ground (its location's
    ``get-server-config`` failed; ``render_markdown``); a member whose first read also failed
    (two rows: the deadline, then the second read) is unread, and both its rows are listed with
    the unread ones."""
    return bool(error.get(MEMBER_ID_KEYS[-1])) and error.get(ERROR_READ_KEY) == WEBHOOK_READ_ERROR


def unread_row(error: dict) -> bool:
    """Whether an ``errors`` row marks a member the run never graded: a cluster-keyed row that
    the webhook read did not write (the credentials, the kubeconfig directory or the first read
    failed). Rows keyed by a project or a location alone are read failures of another kind and
    are not members."""
    return bool(error.get(MEMBER_ID_KEYS[-1])) and not webhook_read_row(error)


def project_of(member_key_text: str) -> str:
    return member_key_text.split(MEMBER_KEY_SEPARATOR, 1)[0]


def ordered_projects(names: set[str] | list[str], last_runs: dict[str, str]) -> list[str]:
    """The projects least recently run first (never run before any), then by
    name: a project the last sweep left unread or cut short goes first next
    time, whichever versions are due then."""
    return sorted(names, key=lambda project: (last_runs.get(project, ""), project))


def empty_envelope() -> dict:
    return {ENVELOPE_EXIT_KEY: EXIT_OK, ENVELOPE_TABLES_KEY: "", ENVELOPE_REPORT_KEY: {key: [] for key in PROJECT_KEYED_LISTS}}


def merge_exit(merged: dict, envelope: dict) -> None:
    if envelope.get(ENVELOPE_EXIT_KEY) != EXIT_OK and merged[ENVELOPE_EXIT_KEY] == EXIT_OK:
        merged[ENVELOPE_EXIT_KEY] = envelope.get(ENVELOPE_EXIT_KEY)


def merge_envelope(merged: dict, envelope: dict) -> None:
    merged[ENVELOPE_TABLES_KEY] += envelope.get(ENVELOPE_TABLES_KEY, "")
    for key in PROJECT_KEYED_LISTS:
        merged[ENVELOPE_REPORT_KEY][key] += envelope[ENVELOPE_REPORT_KEY].get(key) or []
    merge_exit(merged, envelope)


def versions_by_project(
    names: list[str], deadline: float, ledger: dict, now: datetime, scope: fleet_scope_targets.ScopeTargets | None, standing: dict[str, list[str]]
) -> dict:
    """The version table, one sandbox run per project under its own timeout and
    what is left of the table's share of the budget before ``deadline``, merged
    into one envelope. A project whose run failed, or that the budget did not reach, is a
    read error with no location, the shape a failed ``clusters list`` has, so
    the table counts as partial: nothing is retired, and the ledger's pending
    clusters of that project are carried forward. So is a run for a project
    number the report could not resolve: it is keyed by nothing, since the
    ledger never holds a key under a number (``learn_project_id``), and when
    the roster also spells the project by its id, that spelling's run lists
    it. A table that read nothing under a key fails the tick instead of
    announcing a partial table of nothing: every run failed is the sandbox, the
    credential or, when the report script refused each one, the install's
    scope, and every run an unresolved number is the credential's
    missing ``resourcemanager.projects.get`` or a roster that should name the
    id, said with the remedy. The ledger's table-run stamps are set for every
    project that ran to completion or to its own cap, so the next table starts
    with the ones it did not, and a run that resolves a project's id teaches
    the ledger. ``standing`` is the ledger's standing-outside record
    (``STANDING_OUTSIDE_KEY``), read for the hold under the spelling or the key
    a project was recorded by and kept current by this run's verdicts
    (``file_refusal``), which the caller saves even when the tick fails
    (``keep_standing``)."""
    last_runs = ledger[TABLE_RUNS_KEY]
    ids = ledger[PROJECT_IDS_KEY]
    merged = empty_envelope()
    keyed_runs: list[str] = []
    unresolved: dict[str, str] = {}
    unrun: list[str] = []
    cut_short: list[str] = []
    failed: dict[str, Exception] = {}

    def keyed(project: str) -> str:
        return canonical_project(project, ids)

    # Two spellings of one project (a number and its id) run once: the first
    # spelling the order reaches runs, the other is the same project.
    tabled: set[str] = set()
    for project in ordered_projects(names, last_runs):
        if keyed(project) in tabled:
            continue
        tabled.add(keyed(project))
        remaining = deadline - time.monotonic()
        if remaining < MIN_PROJECT_RUN_SECONDS:
            unrun.append(project)
            continue
        timeout = min(VERSION_TABLE_TIMEOUT_SECONDS, remaining)
        # Under a declared scope a number is asked for by the id already learned for it:
        # the scope lists ids, so the reporter reads it with no describe, and a describe
        # that fails that morning is not a refusal the operator is told to fix.
        asked = keyed(project) if scope is not None else project
        try:
            envelope = run_report([asked], readiness=False, scope=scope, outside_stands=stands_outside(standing, scope, project, keyed(project)), timeout=timeout)
        except SandboxTimedOut as exc:
            if timeout < VERSION_TABLE_TIMEOUT_SECONDS:
                # Killed by the budget, not by its own cap: not stamped, so it goes first next time.
                cut_short.append(project)
                continue
            last_runs[project] = iso(now)
            failed[project] = exc
            merged[ENVELOPE_REPORT_KEY][ERRORS_KEY].append(
                {MEMBER_ID_KEYS[0]: keyed(project), MEMBER_ID_KEYS[1]: None, ERROR_KIND_KEY: ERROR_KIND_TABLE_FAILED, MESSAGE_KEY: TABLE_FAILED_DETAIL.format(project=project, error=str(exc))}
            )
            continue
        except ReportRefused as exc:
            # The script would not read the project: on a declared install,
            # one the scope does not list. Its own kind, so the partial line's
            # signature tells a refusal that stands from a sandbox that fails,
            # and the remedy named is the install's, not an agent's.
            last_runs[project] = iso(now)
            failed[project] = exc
            # A number the reporter resolved before refusing is taught its id, as a
            # read teaches it: the next tick asks by the id with no describe, so a
            # describe outage cannot turn an outside refusal into a number refusal,
            # and the two spellings of one project run once.
            if exc.project and not is_project_number(exc.project):
                learn_project_id(ids, project, [exc.project])
                # The id just learned is tabled too, as a read tables it, so the other
                # spelling of the same project is not run again this tick.
                tabled.add(keyed(project))
            file_refusal(standing, keyed(project), exc.cause, scope)
            merged[ENVELOPE_REPORT_KEY][ERRORS_KEY].append(
                {MEMBER_ID_KEYS[0]: keyed(project), MEMBER_ID_KEYS[1]: None, ERROR_KIND_KEY: ERROR_KIND_REFUSED.format(cause=exc.cause), MESSAGE_KEY: TABLE_REFUSED_DETAIL.format(project=project, error=str(exc))}
            )
            continue
        except (RuntimeError, ValueError, KeyError, TypeError) as exc:
            last_runs[project] = iso(now)
            failed[project] = exc
            error = f"{type(exc).__name__}: {exc}" if not isinstance(exc, RuntimeError) else str(exc)
            merged[ENVELOPE_REPORT_KEY][ERRORS_KEY].append(
                {MEMBER_ID_KEYS[0]: keyed(project), MEMBER_ID_KEYS[1]: None, ERROR_KIND_KEY: ERROR_KIND_TABLE_FAILED, MESSAGE_KEY: TABLE_FAILED_DETAIL.format(project=project, error=error)}
            )
            continue
        last_runs[project] = iso(now)
        # Read, so inside the scope: no longer standing outside under any spelling.
        for spelling in (project, keyed(project)):
            standing.pop(spelling, None)
        key = learn_project_id(ids, project, envelope[ENVELOPE_REPORT_KEY].get(REPORT_PROJECTS_KEY))
        if key is None:
            # A number the report could not resolve keys nothing: the run is
            # this spelling's listing failure, read again tomorrow, so its
            # members never enter under a key the ledger would not join against.
            merge_exit(merged, envelope)
            unresolved[project] = TABLE_UNRESOLVED_DETAIL
            merged[ENVELOPE_REPORT_KEY][ERRORS_KEY].append(
                {MEMBER_ID_KEYS[0]: keyed(project), MEMBER_ID_KEYS[1]: None, ERROR_KIND_KEY: ERROR_KIND_UNRESOLVED, MESSAGE_KEY: TABLE_UNRESOLVED_DETAIL}
            )
            continue
        # The id just learned is tabled too, so the other spelling of it is skipped.
        tabled.add(key)
        keyed_runs.append(project)
        merge_envelope(merged, envelope)
    if not keyed_runs and not unrun and not cut_short:
        # Nothing read under a key and the budget left none untried is not a
        # project's gap but the tick's: one failure line, announced once through
        # the marker, rather than a partial table nobody can act on. Judged on
        # the runs, not the roster's spellings, since two spellings of one
        # project are one run. A sandbox failure outranks an unresolved number.
        if failed:
            # A refusal is the operator's standing condition on its project;
            # a sandbox failure or a timeout on another is what stopped the
            # read this tick, so it is the one named, and a refusal only when
            # every run was refused.
            chosen = next((exc for exc in failed.values() if not isinstance(exc, ReportRefused)), next(iter(failed.values())))
            if isinstance(chosen, ReportRefused):
                # Every run was refused: the line names each refusal it is keyed on, the
                # project before its reason when there is more than one, bounded as the
                # partial line is; the marker keys on every refusal. Both are keyed by the
                # id learned for each spelling, so one project is one refusal whichever
                # spellings ran.
                refusals = {keyed(project): exc for project, exc in failed.items()}
                if len(refusals) > 1:
                    chosen = ReportRefused(shown_names([PARTIAL_REASON.format(project=project, message=exc) for project, exc in refusals.items()], REASONS_SEPARATOR), chosen.cause)
                chosen.signature = refused_tick_signature(refusals)
                chosen.causes = [exc.cause for exc in refusals.values() if isinstance(exc, ReportRefused)]
            raise chosen
        if unresolved:
            raise ProjectUnresolved(
                UNRESOLVED_TICK_DETAIL.format(reasons=shown_names([PARTIAL_REASON.format(project=p, message=d) for p, d in unresolved.items()], REASONS_SEPARATOR))
            )
    # Both budget shapes are one kind: the announcement must not re-post when a
    # cut-short run comes and goes beside the projects never reached.
    for project in unrun:
        merged[ENVELOPE_REPORT_KEY][ERRORS_KEY].append(
            {MEMBER_ID_KEYS[0]: keyed(project), MEMBER_ID_KEYS[1]: None, ERROR_KIND_KEY: ERROR_KIND_UNRUN, MESSAGE_KEY: TABLE_UNRUN_DETAIL.format(project=project)}
        )
    for project in cut_short:
        merged[ENVELOPE_REPORT_KEY][ERRORS_KEY].append(
            {MEMBER_ID_KEYS[0]: keyed(project), MEMBER_ID_KEYS[1]: None, ERROR_KIND_KEY: ERROR_KIND_UNRUN, MESSAGE_KEY: TABLE_CUT_SHORT_DETAIL.format(project=project)}
        )
    return merged


def readiness_by_project(
    pending: dict[str, list[str]],
    due: dict[str, str],
    deadline: float,
    last_runs: dict[str, str],
    now: datetime,
    ids: dict[str, str],
    scope: fleet_scope_targets.ScopeTargets | None,
    standing: dict[str, list[str]],
) -> tuple[dict, dict[str, str], dict[str, str], dict[str, str]]:
    """One readiness run per project that holds a due version's pending
    clusters, each capped by its own timeout and by what is left of the tick's
    budget before ``deadline`` (a ``time.monotonic`` instant), merged into one
    envelope. A project whose run failed leaves its clusters ungraded and is
    named in the second value; a project the budget did not reach, or cut
    short under a shrunk timeout, is named in the third with the phrase that
    says which, so the caller can tell a failed read from a read that never
    finished; a project the report script refused (``ReportRefused``: on a
    declared install, one the scope does not list, whose clusters the ledger
    pended before that) is in the second value with the refusal's text and
    named again in the fourth with its cause, its own kind for the ungraded announcement,
    so a refusal that stands is posted once, then on the weekly cadence an
    unreachable cluster earns (``UNGRADED_ATTEMPTS_BEFORE_WEEKLY``: the
    condition needs the operator, so the weekly line asks for one, and its
    log line carries the remedy),
    and a sandbox that then fails is still news. All are read errors in the
    envelope, so the report names them.
    ``last_runs`` is stamped for a run that completed or hit its own cap, so
    the least recently run projects go first next time. ``standing`` as for
    ``versions_by_project``."""
    # Member keys carry the id the report resolved; the run is asked for by the
    # roster's spelling where one is known for that id.
    spelled = {resolved: given for given, resolved in ids.items()}
    needed = {project_of(key) for version in due for key in pending[version]}
    merged = empty_envelope()
    failures: dict[str, str] = {}
    unfinished: dict[str, str] = {}
    refused: dict[str, str] = {}
    for project in ordered_projects(needed, last_runs):
        remaining = deadline - time.monotonic()
        if remaining < MIN_PROJECT_RUN_SECONDS:
            unfinished[project] = PROJECT_NOT_RUN_DETAIL.format(project=project, error=BUDGET_EXHAUSTED_DETAIL.format(project=project))
            continue
        timeout = min(READINESS_TIMEOUT_SECONDS, remaining)
        # By the id under a declared scope, as the table hop asks; else by the roster's spelling.
        asked = project if scope is not None else spelled.get(project, project)
        try:
            envelope = run_report([asked], readiness=True, scope=scope, outside_stands=stands_outside(standing, scope, project, asked), timeout=timeout)
        except SandboxTimedOut as exc:
            if timeout < READINESS_TIMEOUT_SECONDS:
                # Killed by the budget, not by its own cap: not an attempt, not
                # stamped, so it goes first next time.
                unfinished[project] = PROJECT_CUT_SHORT_DETAIL.format(project=project)
                continue
            last_runs[project] = iso(now)
            failures[project] = str(exc)
            continue
        except ReportRefused as exc:
            last_runs[project] = iso(now)
            failures[project] = str(exc)
            refused[project] = exc.cause
            file_refusal(standing, project, exc.cause, scope)
            continue
        except (RuntimeError, ValueError, KeyError, TypeError) as exc:
            last_runs[project] = iso(now)
            failures[project] = f"{type(exc).__name__}: {exc}" if not isinstance(exc, RuntimeError) else str(exc)
            continue
        last_runs[project] = iso(now)
        for spelling in (project, asked):
            standing.pop(spelling, None)
        merge_envelope(merged, envelope)
    for project, error in failures.items():
        merged[ENVELOPE_REPORT_KEY][ERRORS_KEY].append({MEMBER_ID_KEYS[0]: project, MESSAGE_KEY: run_failure_detail(project, error, refused)})
    for project, detail in unfinished.items():
        merged[ENVELOPE_REPORT_KEY][ERRORS_KEY].append({MEMBER_ID_KEYS[0]: project, MESSAGE_KEY: detail})
    return merged, failures, unfinished, refused


def run_failure_detail(project: str, error: str, refused: dict[str, str]) -> str:
    """What a readiness run that returned nothing reads as: refused, with the
    refusal's own text, or failed, with the error."""
    template = PROJECT_RUN_REFUSED_DETAIL if project in refused else PROJECT_RUN_FAILED_DETAIL
    return template.format(project=project, error=error)


def shown_names(names: list[str], separator: str = ", ") -> str:
    shown = separator.join(names[:MAX_NAMES_IN_LINE])
    if len(names) > MAX_NAMES_IN_LINE:
        shown += NAMES_OVERFLOW.format(more=len(names) - MAX_NAMES_IN_LINE)
    return shown


def cluster_names(clusters: list[str]) -> str:
    return shown_names([key.rsplit(MEMBER_KEY_SEPARATOR, 1)[-1] for key in clusters])


def place_of(error: dict) -> str:
    """Where a read error is: its project, or a location of it when the read
    that failed was the location's (a server config)."""
    project = str(error.get(MEMBER_ID_KEYS[0]) or NONE_WORD)
    location = error.get(MEMBER_ID_KEYS[1])
    return PARTIAL_LOCATION_NAME.format(project=project, location=location) if location else project


def error_reasons(read_errors: list) -> str:
    """One reason per place the read errors name, the first recorded, in
    order: what the partial log line says went wrong where."""
    reasons: dict[str, str] = {}
    for error in read_errors:
        reasons.setdefault(place_of(error), str(error.get(MESSAGE_KEY) or error_kind(error)))
    return shown_names([PARTIAL_REASON.format(project=place, message=reasons[place]) for place in sorted(reasons)], REASONS_SEPARATOR)


# --- what chat reads ---------------------------------------------------------


def plural(count: int, forms: tuple[str, str]) -> str:
    return forms[0] if count == 1 else forms[1]


def counted(count: int, forms: tuple[str, str]) -> str:
    return COUNTED.format(count=count, noun=plural(count, forms))


def plain_date(moment: datetime, now: datetime) -> str:
    """A date as chat reads it, in UTC as the tick counts days: "November 27",
    with the year when it is not this one."""
    moment = moment.astimezone(timezone.utc)
    text = PLAIN_DATE.format(month=moment.strftime(MONTH_NAME_FORMAT), day=moment.day)
    return text if moment.year == now.year else PLAIN_DATE_WITH_YEAR.format(date=text, year=moment.year)


def clip_text(value: object, limit: int) -> str:
    """``value`` on one line, cut to ``limit`` characters with an ellipsis."""
    text = WORD_SEPARATOR.join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - len(ELLIPSIS)].rstrip() + ELLIPSIS


def chat_name(value: object) -> str:
    """A name the report carries, often one a tenant wrote, as chat shows it:
    on one line, cut to `CHAT_NAME_MAX_CHARS`, and set as code with any
    backtick dropped, so it cannot break the message's lines or render as a
    link or emphasis."""
    text = clip_text(str(value or "").replace(BACKTICK, ""), CHAT_NAME_MAX_CHARS)
    return CODE_SPAN.format(text=text) if text else text


def clusters_due(count: int, version: str) -> str:
    return CLUSTERS_DUE_ONE.format(version=version) if count == 1 else CLUSTERS_DUE_MANY.format(count=count, version=version)


def chat_project_names(projects: list[str]) -> str:
    """Projects as chat names them, the first few and a count of the rest; the
    read that names no member project under spec.mode: next is the scope's."""
    return shown_names([PARTIAL_SCOPE_GAP_NAME if p == fleet_scope_targets.UNRESOLVED_SCOPE_ROW else p for p in projects])


def unread_places(read_errors: list) -> list[str]:
    """What the version table did not read, as chat names it: each project with
    a read error of its own, then each location of another project whose read
    failed (a server config), in project order; the scope's gap is named as
    the scope (`chat_project_names`)."""
    whole = {place_of(e) for e in read_errors if not e.get(MEMBER_ID_KEYS[1])}
    located = {place_of(e) for e in read_errors if e.get(MEMBER_ID_KEYS[1]) and str(e.get(MEMBER_ID_KEYS[0])) not in whole}
    return sorted(whole) + sorted(located)


def refusals_need_admin(causes) -> bool:
    """Whether a refusal cause among ``causes`` waits on a person (`REFUSAL_CAUSES_THAT_CLEAR`)."""
    return any(cause not in REFUSAL_CAUSES_THAT_CLEAR for cause in causes)


def errors_need_admin(read_errors: list) -> bool:
    """Whether a read error waits on a person: a refusal no retry clears, a
    project number that does not resolve, or a resolved scope the install
    cannot use, as the failed tick's line decides for its own causes."""
    refused_head = ERROR_KIND_REFUSED.format(cause="")
    kinds = [error_kind(error) for error in read_errors]
    causes = [kind[len(refused_head):] for kind in kinds if kind.startswith(refused_head)]
    return bool({ERROR_KIND_UNRESOLVED, ERROR_KIND_RESOLVED_SCOPE_UNREAD} & set(kinds)) or refusals_need_admin(causes)


def failure_next(admin: bool) -> str:
    """What chat says follows a read that failed: a person acts, or the watch tries again."""
    return NEEDS_ADMIN_FIRST if admin else RETRY_THEN_LOG.format(next=next_attempt(False))


def dict_items(value: object) -> list[dict]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def dict_of(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def blocker_reasons(readiness: dict, now: datetime) -> list[str]:
    """What blocks a member, as chat says it, in the order the report grades it."""
    reasons = [BLOCKER_BUDGET.format(pdb=chat_name(budget.get(PDB_KEY))) for budget in dict_items(dict_of(readiness.get(PDBS_KEY)).get(BLOCKING_KEY))]
    reasons += [
        BLOCKER_WEBHOOK.format(config=chat_name(hook.get(CONFIG_KEY) or hook.get(NAME_KEY)))
        for hook in dict_items(dict_of(readiness.get(WEBHOOKS_KEY)).get(BLOCKING_KEY))
    ]
    for exclusion in dict_items(dict_of(readiness.get(MAINTENANCE_KEY)).get(EXCLUSIONS_KEY)):
        if exclusion.get(BLOCKS_KEY) is True:
            end = parse_iso(exclusion.get(END_TIME_KEY))
            until = BLOCKER_EXCLUSION_UNTIL.format(date=plain_date(end, now)) if end else ""
            reasons.append(BLOCKER_EXCLUSION.format(name=chat_name(exclusion.get(NAME_KEY)), until=until))
    reasons += [
        BLOCKER_SKEW.format(pool=chat_name(pool.get(NAME_KEY)), version=clip_text(pool.get(POOL_VERSION_KEY), CHAT_NAME_MAX_CHARS))
        for pool in dict_items(dict_of(readiness.get(SKEW_KEY)).get(POOLS_KEY))
        if pool.get(VERDICT_KEY) == SKEW_VERDICT_BLOCKS
    ]
    for item in dict_items(readiness.get(RULE_BLOCKING_KEY)):
        entry = item.get(ENTRY_KEY)
        title = ENTRY_TITLES.get(entry) if isinstance(entry, int) and not isinstance(entry, bool) else None
        reasons.append(BLOCKER_RULE.format(title=title) if title else BLOCKER_RULE_UNTITLED)
    return reasons


def blocked_cluster_line(cluster: str, member: dict | None, now: datetime) -> str:
    """A blocked cluster's chat line: its name as shown, its first blocker with
    the fix, and how many more block it."""
    reasons = blocker_reasons(dict_of(dict_of(member).get(READINESS_KEY)), now)
    if not reasons:
        return BLOCKED_CLUSTER_BARE.format(cluster=cluster)
    more = len(reasons) - 1
    reason = reasons[0] + (BLOCKER_MORE.format(count=more, noun=plural(more, PROBLEM_FORMS)) if more else "")
    return BLOCKED_CLUSTER_LINE.format(cluster=cluster, reason=reason)


def shown_clusters(keys: list[str]) -> list[str]:
    """The clusters as a message names them: by name, by name and project
    where a name repeats among them, and by name, project and location where
    two clusters of one project share a name."""
    names = [key.rsplit(MEMBER_KEY_SEPARATOR, 1)[-1] for key in keys]
    in_project = [(project_of(key), name) for key, name in zip(keys, names)]
    return [
        CLUSTER_IN_LOCATION.format(cluster=name, project=project, location=key.split(MEMBER_KEY_SEPARATOR)[1]) if in_project.count((project, name)) > 1
        else CLUSTER_IN_PROJECT.format(cluster=name, project=project) if names.count(name) > 1
        else name
        for key, (project, name) in zip(keys, in_project)
    ]


@dataclasses.dataclass(frozen=True)
class Report:
    """One version's report as chat says it: ``verdicts`` is
    `readiness_verdicts`' blocked, ready, unknown and unread among its pending
    clusters, ``report`` the merged readiness report that holds their members,
    and ``failed`` whether a project's readiness run failed, whose detail is in
    the log."""

    version: str
    verdicts: tuple[list[str], list[str], list[str], list[str]]
    report: dict
    next_report: datetime
    failed: bool


def report_message(entry: Report, now: datetime, shown: int = MAX_BLOCKED_CLUSTERS_SHOWN) -> str:
    """A report's chat message: what is not ready for the version and why, the
    rest as counts, and the date the next report is due; ``shown`` is how many
    blocked clusters get a line (`fit_post`)."""
    version, report = entry.version, entry.report
    blocked, ready, unknown, unread = entry.verdicts
    unchecked = len(unknown) + len(unread)
    lines: list[str] = []
    tail: list[str] = []
    if blocked:
        lines.append(REPORT_BLOCKED_HEADLINE.format(clusters=counted(len(blocked), CLUSTER_FORMS), verb=plural(len(blocked), NOT_BE_FORMS), version=version))
        members = {member_key(m): m for m in dict_items(report.get(MEMBERS_KEY))}
        keys = blocked[:shown]
        lines += [blocked_cluster_line(name, members.get(key), now) for key, name in zip(keys, shown_clusters(keys))]
        if keys and len(blocked) > len(keys):
            lines.append(BLOCKED_CLUSTERS_MORE.format(count=len(blocked) - len(keys)))
        if ready:
            tail.append(REPORT_MORE_READY.format(count=len(ready), verb=plural(len(ready), BE_FORMS)))
    elif ready and unchecked:
        lines.append(
            REPORT_READY_UNCHECKED_HEADLINE.format(clusters=counted(len(ready), CLUSTER_FORMS), verb=plural(len(ready), BE_FORMS), version=version, unchecked=unchecked)
        )
        unchecked = 0
    elif ready:
        lines.append(REPORT_READY_HEADLINE.format(clusters=counted(len(ready), CLUSTER_FORMS), verb=plural(len(ready), BE_FORMS), version=version))
    else:
        lines.append(REPORT_UNCHECKED_HEADLINE.format(clusters=counted(unchecked, CLUSTER_FORMS), version=version))
        unchecked = 0
    if unchecked:
        tail.append(REPORT_UNCHECKED.format(clusters=counted(unchecked, CLUSTER_FORMS)))
    tail.append(REPORT_NEXT.format(date=plain_date(entry.next_report, now)))
    if entry.failed:
        tail.append(DETAILS_IN_LOG)
    return MESSAGE_LINE_SEPARATOR.join(lines + [SENTENCE_SEPARATOR.join(tail)])


def fit_post(reports: list[Report], failures: list[str], notices: list[str], now: datetime) -> list[str]:
    """One tick's chat lines in the order a reader needs them: the reports, a
    version with blocked clusters first, then the lines about reads that
    failed, then the notices (retired, read again, running again). Each report
    shows as many blocked clusters, up to `MAX_BLOCKED_CLUSTERS_SHOWN`, as keep
    the whole post within `CHAT_POST_MAX_BYTES`; past that its headline and
    counts stand alone."""
    ordered = sorted(reports, key=lambda entry: not entry.verdicts[0])
    shown = MAX_BLOCKED_CLUSTERS_SHOWN
    while True:
        post = [report_message(entry, now, shown) for entry in ordered] + failures + notices
        if not shown or len(CHAT_ITEM_SEPARATOR.join(post).encode(TEXT_ENCODING)) <= CHAT_POST_MAX_BYTES:
            return post
        shown -= 1


def signature_pairs(kinds: dict[str, str]) -> list[list[str]]:
    return [[project, kinds[project]] for project in sorted(kinds)]


def ungraded_signature(projects: set[str], failed: list[str], unrun: list[str], refused: dict[str, str]) -> list[list[str]]:
    """What an ungraded version's announcement is keyed on: each of its
    projects with how it went ungraded, as ``[project, kind]`` pairs in project
    order. A project in no list ran and graded nothing, so its reads
    failed; the two budget shapes are one kind, as they are for the table; a
    run the report script refused is its own kind with its cause, as it is
    for the table, so a changed cause is a new line."""
    kinds = {project: UNGRADED_KIND_READS_FAILED for project in projects}
    kinds.update({project: UNGRADED_KIND_RUN_FAILED for project in failed})
    kinds.update({project: UNGRADED_KIND_REFUSED.format(cause=cause) for project, cause in refused.items()})
    kinds.update({project: UNGRADED_KIND_UNRUN for project in unrun})
    return signature_pairs(kinds)


def announced_as(previous: dict, signature: list[list[str]], detail: str) -> bool:
    """Whether the ungraded line for this condition is already posted: the
    same signature, or, for a record an earlier release wrote without one, the
    same detail, so an upgrade does not re-post a version mid-ladder."""
    if SIGNATURE_KEY in previous:
        return previous[SIGNATURE_KEY] == signature
    return previous.get(DETAIL_KEY) == detail


def stands_outside(standing: dict[str, list[str]], scope: fleet_scope_targets.ScopeTargets | None, *spellings: str) -> bool:
    """Whether the project, under any spelling it is recorded by, was last
    filed as outside the resolved scope (``STANDING_OUTSIDE_KEY``) under a
    declaration that named every folder, organisation and selector this one
    does. ``refusal_cause`` keeps that cause for it while the scope is merely
    unresolved again, so a lookup that fails for a tick does not re-post a
    standing refusal on the way out and again on the way back; a scope that
    resolves still does, and so does a container the declaration has gained,
    whose failed lookup carries no members and may hold the project."""
    declared = set(scope.declared_containers) if scope is not None else set()
    return any(spelling in standing and declared <= set(standing[spelling]) for spelling in spellings)


def file_refusal(standing: dict[str, list[str]], project: str, cause: str, scope: fleet_scope_targets.ScopeTargets | None) -> None:
    """Keep the standing-outside record current for a refusal on either hop:
    a project filed as outside the resolved scope is recorded with the
    containers the declaration names; one refused under another cause is
    dropped. A read drops it too (the hops do that); a run the budget left
    unrun or the sandbox failed says nothing about the scope and leaves it."""
    if cause == REFUSAL_OUTSIDE:
        standing[project] = sorted(scope.declared_containers) if scope is not None else []
    else:
        standing.pop(project, None)


def keep_standing(path: Path, standing: dict[str, list[str]], loaded: dict[str, list[str]], ids: dict[str, str] | None = None, loaded_ids: dict[str, str] | None = None) -> None:
    """Save the standing-outside record (``STANDING_OUTSIDE_KEY``) of a tick
    that failed, at whichever step: a table that read nothing, a hop whose
    sandbox call raised, a report that could not be written. Such a tick
    writes nothing else to the ledger (``main`` announces its failure through
    the marker, keyed on the failure's text or, for a refused tick, on its
    refusals, or prints the write failure), but
    the refusals and reads its hops filed are the scope's verdicts on those
    projects, and the hold the next tick reads lives in the record: a roster
    of nothing but outside projects would otherwise see its failure line
    change cause, and post again, on each lookup that fails for a tick, and a
    project filed on a tick whose report could not be written would be posted
    under the lookup's remedy and then the declaration's.
    The ids the tick learned (``PROJECT_IDS_KEY``, ``ids`` against
    ``loaded_ids``) are saved beside it: the record is filed under the id a
    refusal named, and a roster that spells the project by number finds the
    record only through the id.
    Written under those keys alone into the ledger as it is on disk, and only
    when the record or the ids moved from what the tick read, so a failed
    tick that filed nothing still leaves no ledger and a standing failure
    rewrites nothing; a record that cannot be written is the hold not
    carried, which the next refusal re-files."""
    # Only a number that learned another id moves the ids: an id spelling maps to itself.
    learned = {spelling: key for spelling, key in (ids or {}).items() if spelling != key}
    ids_moved = ids is not None and learned != {s: k for s, k in (loaded_ids or {}).items() if s != k}
    if standing == loaded and not ids_moved:
        return
    try:
        ledger = load_ledger(path)
        ledger[STANDING_OUTSIDE_KEY] = standing
        if ids_moved:
            ledger[PROJECT_IDS_KEY] = ids
        save_ledger(path, ledger)
    except (OSError, RuntimeError, ValueError):
        # Called inside the failed tick's handler: a ledger this cannot read
        # or write must not replace the failure the tick is reporting.
        pass


def tables_without_the_output_line(tables: str) -> str:
    """The skill's tables as printed, minus the line naming the loader's
    temporary output path, which is gone by the time anyone reads this."""
    return "\n".join(line for line in tables.rstrip().splitlines() if not line.startswith(WROTE_LINE_PREFIX))


def render_markdown(version: str, reason: str, clusters: list[str], envelope: dict, now: datetime, next_phrase: str) -> str:
    report = envelope[ENVELOPE_REPORT_KEY]
    blocked, ready, unknown, unread = readiness_verdicts(report, clusters)
    lines = [
        f"# Upgrade readiness for {version}",
        "",
        f"Produced {iso(now)} by the `upgrade-readiness-watch` job: {reason}. "
        f"{len(clusters)} cluster(s) are below this version: {', '.join(clusters)}. "
        f"Of those the readiness check graded {len(blocked)} blocked"
        + (f" ({', '.join(blocked)})" if blocked else "")
        + f", {len(ready)} ready"
        + (f", {len(unknown)} unknown ({', '.join(unknown)}; the table says what it could not decide)" if unknown else "")
        + (f" and {len(unread)} not read ({', '.join(unread)}; their kubectl read failed or the run returned nothing for them)" if unread else "")
        + ". "
        f"{next_phrase}; ask the Platform Agent for the report at any time to refresh it sooner.",
        "",
        "The tables below are what `fleet_upgrade_report.py --readiness` printed. A `blocked` member names what "
        "blocks it; fix that before scheduling the upgrade. A member graded on this version's channel default "
        "shows `channel default` in its target column. The progress table is a first-run baseline: each "
        "scheduled run starts from an empty rollout record, so it does not compare with the previous report.",
        "",
        "```",
        tables_without_the_output_line(envelope.get(ENVELOPE_TABLES_KEY, "")),
        "```",
        "",
    ]
    errors = version_slice(report, clusters)[ERRORS_KEY]
    # A webhook row is listed as a graded member's only when no row of the same member says its
    # first read failed and the summary above counts the member as graded: `unread` also names a
    # member whose location's `get-server-config` failed and whose verdict is `unknown`, which
    # `unread_row` cannot see, and the row rule still covers the same project's members outside
    # `clusters`, which `unread` never names. With both rows the member is unread, and both rows
    # say so.
    unread_members = {member_key(e) for e in errors if unread_row(e)} | set(unread)
    graded_webhook_rows = [e for e in errors if webhook_read_row(e) and member_key(e) not in unread_members]
    for heading, rows in (
        (FAILED_READS_HEADING, [e for e in errors if not any(e is row for row in graded_webhook_rows)]),
        (WEBHOOK_READ_ROWS_HEADING, graded_webhook_rows),
    ):
        if rows:
            lines.append(heading)
            lines.append("")
            for error in rows:
                where = MEMBER_KEY_SEPARATOR.join(str(error.get(k)) for k in MEMBER_ID_KEYS if error.get(k))
                lines.append(f"- {where}: {error.get(MESSAGE_KEY, '')}")
            lines.append("")
    return "\n".join(lines)


def version_slice(report: dict, clusters: list[str]) -> dict:
    """The merged report cut down to one version: its pending clusters' members
    and the read errors of their projects. The tables stay whole in the
    Markdown, since the skill prints them per project."""
    wanted = set(clusters)
    projects = {project_of(key) for key in clusters}
    return {
        MEMBERS_KEY: [m for m in report.get(MEMBERS_KEY) or [] if member_key(m) in wanted],
        ERRORS_KEY: [e for e in report.get(ERRORS_KEY) or [] if e.get(MEMBER_ID_KEYS[0]) in projects],
    }


def prune_reports(directory: Path) -> None:
    """Keep the newest REPORTS_KEPT_PER_VERSION dated pairs; the stamps sort by time."""
    stamps = sorted({path.name.rsplit(".", 1)[0] for path in directory.iterdir() if path.name != LATEST_LINK_NAME and not path.is_symlink()})
    for stamp in stamps[:-REPORTS_KEPT_PER_VERSION]:
        for suffix in (REPORT_MARKDOWN_SUFFIX, REPORT_JSON_SUFFIX):
            (directory / (stamp + suffix)).unlink(missing_ok=True)


def write_report(home: Path, version: str, reason: str, clusters: list[str], envelope: dict, now: datetime, next_phrase: str) -> Path:
    directory = home / REPORTS_DIR_NAME / version
    directory.mkdir(parents=True, exist_ok=True)
    stamp = now.strftime(REPORT_TIMESTAMP_FORMAT)
    markdown = directory / (stamp + REPORT_MARKDOWN_SUFFIX)
    markdown.write_text(render_markdown(version, reason, clusters, envelope, now, next_phrase), encoding="utf-8")
    (directory / (stamp + REPORT_JSON_SUFFIX)).write_text(
        json.dumps(version_slice(envelope[ENVELOPE_REPORT_KEY], clusters), indent=JSON_INDENT) + "\n", encoding="utf-8"
    )
    latest = directory / LATEST_LINK_NAME
    if latest.is_symlink() or latest.exists():
        latest.unlink()
    latest.symlink_to(markdown.name)
    prune_reports(directory)
    return markdown


def remove_reports(home: Path, version: str) -> None:
    """A retired version's directory goes with it; nothing reads it afterwards."""
    shutil.rmtree(home / REPORTS_DIR_NAME / version, ignore_errors=True)


def read_failure_marker(home: Path) -> str | None:
    """The last announced failure's key, or None when there is none or it cannot be read."""
    try:
        return (home / FAILURE_MARKER_FILE_NAME).read_text(encoding="utf-8")
    except OSError:
        return None


def restore_failure_marker(home: Path, key: str) -> None:
    """Put back a marker a failed tick cleared; one that cannot be written leaves the next failure posted."""
    try:
        (home / FAILURE_MARKER_FILE_NAME).write_text(key, encoding="utf-8")
    except OSError:
        pass


def clear_failure_marker(home: Path) -> bool:
    """Remove the last failure's marker if there is one; True when one was
    removed, so the caller announces the recovery. A marker that cannot be
    removed stays, and the recovery is announced once it can be."""
    marker = home / FAILURE_MARKER_FILE_NAME
    try:
        if not marker.exists():
            return False
        marker.unlink()
    except OSError:
        return False
    return True


# --- the tick --------------------------------------------------------------


def tick(dry_run: bool = False) -> tuple[list[str], list[str]]:
    """One tick: the ledger loaded, the sweep run on it, and the standing-outside
    record and the ids it learned kept when the sweep fails (``keep_standing``),
    at whichever step it failed, since the hops file the record as they go and
    a failed tick writes nothing else of the ledger. Returns the chat lines and
    their log lines (``sweep``). A dry run changes nothing."""
    started = time.monotonic()
    home = watch_home()
    ledger_path = home / LEDGER_FILE_NAME
    ledger = load_ledger(ledger_path)
    standing = ledger[STANDING_OUTSIDE_KEY]
    loaded_standing = {project: list(containers) for project, containers in standing.items()}
    loaded_ids = dict(ledger[PROJECT_IDS_KEY])
    try:
        return sweep(started, home, ledger, dry_run)
    except Exception:
        if not dry_run:
            keep_standing(ledger_path, standing, loaded_standing, ledger[PROJECT_IDS_KEY], loaded_ids)
        raise


def sweep(started: float, home: Path, ledger: dict, dry_run: bool) -> tuple[list[str], list[str]]:
    """The tick's work on the ledger ``tick`` loaded: the version table, what
    is due, the readiness runs, the reports and the ledger's save. ``started``
    is the tick's first ``time.monotonic`` instant, which the budget counts
    from. Returns what chat reads and the technical lines for the log, each
    chat line that carries detail with its ``*_LOG_LINE``; a dry run's lines
    are all chat's. Raises out with the ledger unsaved when a step fails;
    ``tick`` keeps the standing-outside record and the learned ids then."""
    now = now_utc()
    days = refresh_days()
    ledger_path = home / LEDGER_FILE_NAME
    standing = ledger[STANDING_OUTSIDE_KEY]
    scope = declared_scope()
    # One read of the cluster lists for the roster and its gap check (#5621).
    cluster_lists = cluster_scope()
    names = projects(cluster_lists)
    deadline = started + TICK_BUDGET_SECONDS
    versions = versions_by_project(names, started + TABLE_BUDGET_SECONDS, ledger, now, scope, standing)
    gap = resolved_scope_gap(cluster_lists)
    if gap is not None:
        versions[ENVELOPE_REPORT_KEY][ERRORS_KEY].append(gap)
    canonicalise_projects(versions[ENVELOPE_REPORT_KEY], ledger[PROJECT_IDS_KEY])
    read_errors = versions[ENVELOPE_REPORT_KEY].get(ERRORS_KEY) or []
    # A table is partial when a read failed; the script's exit code alone (it
    # exits 1 on a project it had to spell by number) does not make it one.
    complete = not read_errors
    pending = pending_targets(versions[ENVELOPE_REPORT_KEY], ledger[PROJECT_IDS_KEY])
    prune_read_projects(ledger, pending, names, read_errors, ledger[PROJECT_IDS_KEY])
    carry_forward_unlisted(pending, ledger, read_errors, names, ledger[PROJECT_IDS_KEY])
    if dry_run:
        due, would_retire = decide(ledger, pending, now, days, retire=complete, dry_run=True)
        lines = [DRY_RUN_WOULD_RETIRE.format(version=v) for v in would_retire]
        for version, reason in due.items():
            lines.append(DRY_RUN_WOULD_REPORT.format(version=version, reason=reason, names=cluster_names(pending[version])))
        if not due:
            lines.append(DRY_RUN_NOTHING_DUE.format(versions=", ".join(sorted(pending)) or NONE_WORD))
        return lines, []
    due, retired = decide(ledger, pending, now, days, retire=complete)
    # What chat reads, kept apart until `fit_post` orders it: the reports, the
    # lines about reads that failed, and the notices.
    reports: list[Report] = []
    failed_reads: list[str] = []
    notices = [RETIRED_LINE.format(version=v) for v in retired]
    log = [RETIRED_LOG_LINE.format(prefix=LINE_PREFIX, version=v) for v in retired]
    for version in retired:
        remove_reports(home, version)
    signature = partial_signature(read_errors) if not complete else None
    already = announced(ledger).get(ANNOUNCED_PARTIAL_KEY)
    if signature and signature != already:
        # Counted by place, as the reasons are: both spellings of one project, run on the
        # tick its id is learned, are one read error.
        errors = len({place_of(e) for e in read_errors})
        failed_reads.append(PARTIAL_LINE.format(names=chat_project_names(unread_places(read_errors)), next=failure_next(errors_need_admin(read_errors))))
        log.append(PARTIAL_LOG_LINE.format(prefix=LINE_PREFIX, errors=errors, code=versions.get(ENVELOPE_EXIT_KEY), reasons=error_reasons(read_errors)))
    elif complete and already:
        notices.append(PARTIAL_CLEARED_LINE)
        log.append(PARTIAL_CLEARED_LOG_LINE.format(prefix=LINE_PREFIX))
    announced(ledger)[ANNOUNCED_PARTIAL_KEY] = signature
    ledger[TABLE_ERRORS_KEY] = read_errors
    if due:
        readiness, failures, unfinished, refused = readiness_by_project(pending, due, deadline, ledger[READINESS_RUNS_KEY], now, ledger[PROJECT_IDS_KEY], scope, standing)
        canonicalise_projects(readiness[ENVELOPE_REPORT_KEY], ledger[PROJECT_IDS_KEY])
        for version in settle_from_readiness(readiness[ENVELOPE_REPORT_KEY], pending, ledger):
            if version in due and version in ledger[TARGETS_KEY]:
                del ledger[TARGETS_KEY][version]
                due.pop(version)
                retired.append(version)
                remove_reports(home, version)
                notices.append(RETIRED_LINE.format(version=version))
                log.append(RETIRED_LOG_LINE.format(prefix=LINE_PREFIX, version=version))
        for version, reason in due.items():
            clusters = pending[version]
            verdicts = readiness_verdicts(readiness[ENVELOPE_REPORT_KEY], clusters)
            blocked, ready, unknown, unread = verdicts
            version_projects = {project_of(k) for k in clusters}
            failed_projects = sorted(version_projects & set(failures))
            refused_projects = {project: refused[project] for project in sorted(version_projects & set(refused))}
            unrun_projects = sorted(version_projects & set(unfinished))
            if not blocked and not ready and not unknown and unrun_projects and not failed_projects and len(unrun_projects) == len(version_projects):
                # Nothing was attempted for this version: not a report, not an
                # ungraded attempt, and not recorded, so it is due again tomorrow,
                # when the sweep starts at the project the budget left.
                failed_reads.append(NOT_RUN_LINE.format(due=clusters_due(len(clusters), version), next=next_attempt(False), projects=shown_names(unrun_projects)))
                log.append(
                    NOT_RUN_LOG_LINE.format(
                        prefix=LINE_PREFIX, reason=reason, version=version, pending=len(clusters),
                        names=cluster_names(clusters), projects=", ".join(unrun_projects),
                    )
                )
                continue
            failure_text = "; ".join(
                [run_failure_detail(p, failures[p], refused) for p in failed_projects]
                + [unfinished[p] for p in unrun_projects]
            )
            graded = bool(blocked or ready or unknown)
            ungraded_announced = announced(ledger).setdefault(ANNOUNCED_UNGRADED_KEY, {})
            previous = ungraded_announced.get(version) or {}
            if graded:
                next_phrase = NEXT_REFRESH_PHRASE.format(date=(now + timedelta(days=days)).strftime(DATE_FORMAT))
            else:
                detail = failure_text or READS_FAILED_DETAIL
                condition = ungraded_signature(version_projects, failed_projects, unrun_projects, refused_projects)
                attempts = (previous.get(ATTEMPTS_KEY) or 0) + 1
                # Once parked, a version stays on the weekly cadence until graded:
                # the ladder of daily retries runs once, not once a week.
                parked = previous.get(PARKED_KEY, False) or attempts >= UNGRADED_ATTEMPTS_BEFORE_WEEKLY
                next_phrase = NEXT_WEEKLY_PHRASE.format(attempts=attempts) if parked else NEXT_TOMORROW_PHRASE
            try:
                path = write_report(home, version, reason, clusters, readiness, now, next_phrase)
            except OSError as exc:
                raise WriteFailed(str(exc)) from exc
            if not graded:
                admin = refusals_need_admin(refused_projects.values())
                if parked:
                    parked_next = UNGRADED_PARKED_NEXT.format(times=counted(attempts, TIME_FORMS), date=plain_date(now + timedelta(days=days), now))
                    failed_reads.append(UNGRADED_LINE.format(due=clusters_due(len(clusters), version), next=NEEDS_ADMIN_FIRST if admin else parked_next))
                    log.append(
                        UNGRADED_PARKED_LOG_LINE.format(
                            prefix=LINE_PREFIX, reason=reason, version=version, pending=len(clusters),
                            names=cluster_names(clusters), detail=detail, attempts=attempts, path=path,
                        )
                    )
                    ledger[TARGETS_KEY][version][LAST_REPORT_KEY] = iso(now)
                elif not announced_as(previous, condition, detail):
                    failed_reads.append(UNGRADED_LINE.format(due=clusters_due(len(clusters), version), next=failure_next(admin)))
                    log.append(
                        UNGRADED_LOG_LINE.format(
                            prefix=LINE_PREFIX, reason=reason, version=version, pending=len(clusters),
                            names=cluster_names(clusters), detail=detail, path=path,
                        )
                    )
                ungraded_announced[version] = {DETAIL_KEY: detail, ATTEMPTS_KEY: attempts, PARKED_KEY: parked, SIGNATURE_KEY: condition}
                continue
            announced(ledger).get(ANNOUNCED_UNGRADED_KEY, {}).pop(version, None)
            ledger[TARGETS_KEY][version][LAST_REPORT_KEY] = iso(now)
            reports.append(Report(version, verdicts, readiness[ENVELOPE_REPORT_KEY], now + timedelta(days=days), bool(failure_text)))
            log.append(
                REPORT_LOG_LINE.format(
                    prefix=LINE_PREFIX,
                    reason=reason,
                    version=version,
                    pending=len(clusters),
                    names=cluster_names(clusters),
                    blocked=len(blocked),
                    blocked_names=BLOCKED_NAMES.format(names=cluster_names(blocked)) if blocked else "",
                    ready=len(ready),
                    ungraded=(UNKNOWN_COUNT.format(count=len(unknown)) if unknown else "")
                    + (UNREAD_COUNT.format(count=len(unread)) if unread else ""),
                    path=path,
                    next_date=(now + timedelta(days=days)).strftime(DATE_FORMAT),
                )
                + (PROJECT_FAILURES_SUFFIX.format(failures=failure_text) if failure_text else "")
            )
    for version in retired:
        announced(ledger).get(ANNOUNCED_UNGRADED_KEY, {}).pop(version, None)
    ledger[LAST_TICK_KEY] = iso(now)
    # The marker goes before the ledger is saved: a marker that cannot be
    # removed must not cost the lines a saved ledger has already recorded. A
    # save that fails puts it back, so a save that keeps failing is announced
    # once, as any other standing failure is.
    standing = read_failure_marker(home)
    recovered = clear_failure_marker(home)
    try:
        save_ledger(ledger_path, ledger)
    except OSError as exc:
        if recovered and standing is not None:
            restore_failure_marker(home, standing)
        raise WriteFailed(str(exc)) from exc
    if recovered:
        notices.insert(0, RECOVERED_LINE)
        log.insert(0, RECOVERED_LOG_LINE.format(prefix=LINE_PREFIX))
    return fit_post(reports, failed_reads, notices, now), log


def needs_admin(exc: Exception) -> bool:
    """Whether a person has to act before the tick can succeed: a refusal any of
    whose causes does not clear on its own, or a failure in `FAILED_REASONS_NEED_ADMIN`."""
    if isinstance(exc, ReportRefused):
        return refusals_need_admin(exc.causes)
    return failure_reason(exc) in FAILED_REASONS_NEED_ADMIN


def next_attempt(admin: bool) -> str:
    """What happens after a failure, in the channel's words: a person acts, or
    the watch tries again tomorrow for a daily roster entry, else at its next run."""
    if admin:
        return FAILED_NEEDS_ADMIN
    return FAILED_NEXT_DAILY if cron_schedule.job_runs_daily(profile_home(), WATCH_JOB_ID) else FAILED_NEXT_UNKNOWN


def failure_reason(exc: Exception) -> str:
    """Why a tick failed, in the channel's words: the kind of failure, never its text."""
    if isinstance(exc, WriteFailed):
        return FAILED_REASON_WRITE
    if isinstance(exc, ReportScriptMissing):
        return FAILED_REASON_SCRIPT_MISSING
    if isinstance(exc, ReportRefused):
        return FAILED_REASON_REFUSED
    if isinstance(exc, ScopeUnreadable):
        return FAILED_REASON_SCOPE_UNREADABLE
    if isinstance(exc, ProjectUnresolved):
        return FAILED_REASON_UNRESOLVED
    if isinstance(exc, SandboxTimedOut):
        return FAILED_REASON_TIMED_OUT
    if isinstance(exc, RosterMisspelled):
        return FAILED_REASON_ROSTER
    if isinstance(exc, NoProject):
        return FAILED_REASON_NO_PROJECT
    if isinstance(exc, LedgerUnusable):
        return FAILED_REASON_LEDGER
    return FAILED_REASON_ERROR


def announce_failure_once(detail: str, key: str | None = None) -> bool:
    """A failure that persists is posted once per distinct key, the detail
    itself unless the caller hands one (the plain reason, or a refused tick's
    signature, so neither a sandbox's changing stderr nor a resolved set that
    changes membership re-posts a standing failure), and the next clean tick
    posts a recovery line. The marker lives
    beside the ledger, to which a failed tick writes nothing but the
    standing-outside record and the learned ids; a marker that cannot be read or written leaves
    the line posted every time, since nothing can remember it."""
    try:
        marker = watch_home() / FAILURE_MARKER_FILE_NAME
        if marker.exists() and marker.read_text(encoding="utf-8") == (key or detail):
            return False
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(key or detail, encoding="utf-8")
    except (OSError, RuntimeError):
        pass
    return True


# --- script mode: the helpers profile's run (#5622) ----------------------------
#
# On the helpers profile the watch runs as a script, on a report credential, with
# no sandbox, no Hermes home and no gcloud of its own. Its roster and its version
# table come from the broker's two upgrade-readiness routes
# (credential_proxy_client.UPGRADE_READINESS_WATCH_*): the projects the broker
# derives, then each project's cluster list and server configs. The report
# script grades them in this process, as it grades its own reads in the
# sandbox, through a runner that answers its two commands from the routes and
# refuses every other (``route_runner``). The per-cluster readiness report reads
# inside each cluster, which no route serves, so this run doesn't grade
# readiness: each due version's line says so (``SCRIPT_PENDING_LINE``). The
# ledger is a state record in the install's audit-report store, as the
# sa-role-watch keeps its ledger, and the chat text is printed, or SILENT_MARKER
# when there is none.
SCRIPT_MODE_ENV = "CREDENTIAL_PROXY_TASK_TOKEN_FILE"
BROKER_URL_ENV = "CREDENTIAL_PROXY_URL"
#: Where the worker image puts the report script for this watch: a directory of
#: its own, not the fleet-upgrade-verification scripts directory, where the
#: security-patch audit's patch_readiness.py looks for a reporter of its own.
WORKER_SKILL_SCRIPTS_DIR = "/opt/kube-agents/scripts/helpers/fleet-upgrade-report"
#: Where the readiness modules the report imports sit, from the report's own
#: directory when they aren't beside it: in the image, two levels up from
#: helpers/fleet-upgrade-report/, under fleet-upgrade-verification/scripts.
READINESS_DIR_FROM_REPORT = ("..", "..", "..", "fleet-upgrade-verification", "scripts")
READINESS_MODULE_FILE = "upgrade_readiness.py"
#: The exit a refused command gets from the route runner: never a gcloud's.
SCRIPT_REFUSED_EXIT = 126
SCRIPT_REFUSED_DETAIL = "script mode reads only the broker's version routes; refused: {command}"
SCRIPT_CONFIG_UNREAD_DETAIL = "the broker could not read the server config for {location}: {error}"
SCRIPT_SUBPROCESS_REFUSED = "script mode starts no process; refused: {command}"
BROKER_ANSWER_MAX_BYTES = 4096
#: The store key an install that registers no repository writes under.
NO_FORGE_REPO = "no_forge/local"
SCRIPT_CHECK_STAGE = "check"
ERROR_KIND_NOT_CHECKED = "not checked"
# A due version's line in script mode. It never reads as a readiness verdict:
# this run grades versions only, and the word for a verdict isn't in it.
SCRIPT_PENDING_LINE = (
    "**GKE {version} is pending for {count}:** {names}. "
    "Readiness isn't graded yet: this run reads versions only."
)
SCRIPT_MEMBERS_LINE = "**Part of the declared scope wasn't listed today:** {gap}. Clusters there aren't in this table."
# The ledger's announced-block keys script mode adds, so a failure and a scope gap
# are each said once while they stand (the Hermes tick keeps its failure marker
# on disk instead).
SCRIPT_ANNOUNCED_FAILURE_KEY = "script_failure"
SCRIPT_ANNOUNCED_MEMBERS_KEY = "members_gap"
SCRIPT_PREFIX = "upgrade_readiness_watch"

#: The broker the version table is read from in script mode, set by ``run_script``
#: for the run; ``run_report`` reads through it when it is set.
SCRIPT_BROKER: "BrokerVersions | None" = None


def script_mode() -> bool:
    """Whether this run is a script run on a profile: the worker hands it a task credential."""
    return bool(os.environ.get(SCRIPT_MODE_ENV, "").strip())


# Each read of a broker answer waits at most this long: a broker that stalls
# after the connect ends the run with a stored failure, rather than holding it
# until the profile's script timeout kills it. The broker answers a versions read
# only once all of its own reads are done (the roster, the cluster listing, and a
# server config per location, each bounded on its side), so the bound is the
# version table's own budget, not one read's.
SCRIPT_BROKER_READ_TIMEOUT_SECONDS = VERSION_TABLE_TIMEOUT_SECONDS


class BrokerVersions:
    """The broker's two upgrade-readiness routes, for script mode. A refusal or
    a failure raises RuntimeError with a short text, never the broker's body."""

    def __init__(self, url: str):
        self.url = url.rstrip("/")

    def projects(self) -> dict:
        import credential_proxy_client as client

        answer = self._get(client.UPGRADE_READINESS_WATCH_PROJECTS_ROUTE)
        if not isinstance(answer, dict) or not isinstance(answer.get("projects"), list):
            raise RuntimeError("the broker's projects answer is not a project list")
        return answer

    def versions(self, project: str) -> dict:
        import credential_proxy_client as client

        # The broker matches the raw query, so a domain-scoped project's colon
        # goes as itself (example.com:proj), never percent-encoded.
        query = urllib.parse.urlencode({client.UPGRADE_READINESS_WATCH_PROJECT_QUERY: project}, safe=":")
        answer = self._get(f"{client.UPGRADE_READINESS_WATCH_VERSIONS_ROUTE}?{query}")
        if not isinstance(answer, dict) or not isinstance(answer.get("clusters"), list):
            raise RuntimeError(f"the broker's versions answer for {project} is not a cluster list")
        if "apiDisabled" in answer and answer["apiDisabled"] is not True:
            raise RuntimeError(f"the broker's versions answer for {project} has a malformed apiDisabled")
        return answer

    def _get(self, path: str):
        import credential_proxy_client as client

        route = path.partition("?")[0]
        try:
            headers = {**client.authorization_headers(), **client.task_credential_headers(path)}
            request = urllib.request.Request(self.url + path, headers=headers, method="GET")
            with client.open_broker_request(request, read_timeout=SCRIPT_BROKER_READ_TIMEOUT_SECONDS) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                answer = json.loads(exc.read(BROKER_ANSWER_MAX_BYTES).decode("utf-8"))
                detail = str(answer.get("message") or answer.get("error") or "") if isinstance(answer, dict) else ""
            except (OSError, UnicodeDecodeError, ValueError, RecursionError):
                pass
            finally:
                exc.close()
            raise RuntimeError(f"the broker answered HTTP {exc.code} for {route}" + (f": {detail}" if detail else "")) from None
        except (urllib.error.URLError, OSError, UnicodeDecodeError, ValueError, RecursionError, client.TokenUnavailable) as exc:
            raise RuntimeError(f"the broker could not be read for {route} ({type(exc).__name__})") from None


def route_runner(project: str, answer: dict):
    """The report script's ``run_cmd`` for one project in script mode: its
    cluster list and each listed location's server config, answered from the
    broker's versions ``answer``, and every other command refused with
    SCRIPT_REFUSED_EXIT. Fails closed: nothing it is handed reaches a process
    or the network."""
    listing = ["gcloud", "container", "clusters", "list", f"--project={project}", "--format=json"]
    configs = answer.get("locations") if isinstance(answer.get("locations"), dict) else {}
    # The broker answers apiDisabled for a project whose own GKE API is off
    # (#10654): the list is empty, as the report script reads that refusal itself
    # on the sandbox path, so the project holds no cluster and is not unread.
    clusters = [] if answer.get("apiDisabled") is True else (answer.get("clusters") or [])

    def run_cmd(cmd, timeout=0, env=None):  # noqa: ARG001 - the report script's signature
        argv = [str(word) for word in cmd]
        if argv == listing:
            return 0, json.dumps(clusters), ""
        if (
            len(argv) == 6
            and argv[:3] == ["gcloud", "container", "get-server-config"]
            and argv[3].startswith("--location=")
            and argv[4:] == [f"--project={project}", "--format=json"]
        ):
            location = argv[3].removeprefix("--location=")
            config = configs.get(location)
            if isinstance(config, dict) and "error" not in config:
                return 0, json.dumps(config), ""
            error = config.get("error") if isinstance(config, dict) else "the broker listed no such location"
            return 1, "", SCRIPT_CONFIG_UNREAD_DETAIL.format(location=location, error=error)
        return SCRIPT_REFUSED_EXIT, "", SCRIPT_REFUSED_DETAIL.format(command=" ".join(argv[:4]))

    return run_cmd


class _NoProcess:
    """A stand-in for a module's ``subprocess`` while the report runs in script
    mode: any call to start a process raises, so a command the runner doesn't
    see still never runs."""

    TimeoutExpired = subprocess.TimeoutExpired
    CalledProcessError = subprocess.CalledProcessError
    PIPE = subprocess.PIPE
    DEVNULL = subprocess.DEVNULL

    def __getattr__(self, name):
        def refused(*args, **kwargs):
            command = args[0] if args else kwargs.get("args", "")
            raise RuntimeError(SCRIPT_SUBPROCESS_REFUSED.format(command=" ".join(map(str, command)) if isinstance(command, (list, tuple)) else command))

        return refused


def report_module():
    """The report script, imported from the worker image's copy (or the checkout's)."""
    import importlib

    directory = os.environ.get(SKILL_SCRIPTS_DIR_ENV, "").strip()
    for candidate in ([directory] if directory else []) + [WORKER_SKILL_SCRIPTS_DIR, str(LOCAL_SKILL_SCRIPTS_DIR)]:
        if (Path(candidate) / (REPORT_MODULE + PYTHON_SOURCE_SUFFIX)).is_file():
            if candidate not in sys.path:
                sys.path.insert(0, candidate)
            # In the image the report sits apart from the readiness modules it
            # imports (WORKER_SKILL_SCRIPTS_DIR); in a checkout they share a directory.
            if not (Path(candidate) / READINESS_MODULE_FILE).is_file():
                readiness = str(Path(candidate).joinpath(*READINESS_DIR_FROM_REPORT).resolve())
                if readiness not in sys.path:
                    sys.path.append(readiness)
            return importlib.import_module(REPORT_MODULE)
    raise RuntimeError("the upgrade report script is not in this image")


def run_report_from_routes(names: list[str], broker: BrokerVersions) -> dict:
    """The version table for ``names`` (one project) in script mode, as the
    sandbox run's envelope: the broker's answer graded by the report script in
    this process, its commands answered by ``route_runner`` and any process it
    would start refused."""
    if len(names) != 1:
        raise RuntimeError("script mode reads one project per version-table run")
    project = names[0]
    answer = broker.versions(project)
    report = report_module()
    private = tempfile.mkdtemp(prefix=SANDBOX_TMP_PREFIX)
    output = os.path.join(private, SANDBOX_OUTPUT_NAME)
    state = os.path.join(private, SANDBOX_STATE_DIR_NAME)
    tables = io.StringIO()
    data = None
    guarded = [report] + [m for m in (getattr(report, "collector_run", None),) if m is not None]
    saved = [(module, module.__dict__.get("subprocess")) for module in guarded]
    saved_run = report.run_cmd
    try:
        report.run_cmd = route_runner(project, answer)
        for module, _ in saved:
            module.subprocess = _NoProcess()
        with contextlib.redirect_stdout(tables):
            code = report.main(report_argv(names, False, None) + [OUTPUT_FLAG, output, STATE_DIR_FLAG, state])
        if os.path.exists(output):
            with open(output, encoding="utf-8") as handle:
                data = json.load(handle)
    finally:
        report.run_cmd = saved_run
        for module, original in saved:
            module.subprocess = original
        shutil.rmtree(private, ignore_errors=True)
    if not isinstance(data, dict):
        raise RuntimeError(f"the report script exited {code} and wrote no report")
    return {ENVELOPE_EXIT_KEY: code, ENVELOPE_TABLES_KEY: tables.getvalue(), ENVELOPE_REPORT_KEY: data}


def script_sweep(ledger: dict, roster: dict, now: datetime) -> tuple[list[str], list[str]]:
    """Script mode's tick on ``ledger``: the version table for the broker's
    ``roster`` (its projects answer), what is due and what retires, and a line
    per due version that names its clusters and says readiness isn't checked.
    Returns the chat lines and the coverage gaps (each project or part of the
    scope not read). A version is retired only on a complete table."""
    days = refresh_days()
    started = time.monotonic()
    standing = ledger[STANDING_OUTSIDE_KEY]
    names = [str(p) for p in roster.get("projects") or [] if isinstance(p, str)]
    versions = versions_by_project(names, started + TABLE_BUDGET_SECONDS, ledger, now, None, standing)
    report = versions[ENVELOPE_REPORT_KEY]
    for row in roster.get("notChecked") or []:
        if isinstance(row, dict):
            report[ERRORS_KEY].append(
                {MEMBER_ID_KEYS[0]: str(row.get("project")), MEMBER_ID_KEYS[1]: None, ERROR_KIND_KEY: ERROR_KIND_NOT_CHECKED, MESSAGE_KEY: str(row.get("reason"))}
            )
    members_gap = roster.get("membersNotRead")
    canonicalise_projects(report, ledger[PROJECT_IDS_KEY])
    read_errors = report.get(ERRORS_KEY) or []
    complete = not read_errors and not members_gap
    pending = pending_targets(report, ledger[PROJECT_IDS_KEY])
    # Scope members the broker couldn't read are outside the table as an
    # unresolved scope is on the Hermes path (resolved_scope_gap): their
    # clusters' pending versions carry forward rather than drop out.
    carry_errors = read_errors
    if members_gap:
        carry_errors = [*read_errors, {MEMBER_ID_KEYS[0]: fleet_scope_targets.UNRESOLVED_SCOPE_ROW, MEMBER_ID_KEYS[1]: None,
                                       ERROR_KIND_KEY: ERROR_KIND_RESOLVED_SCOPE_UNREAD, MESSAGE_KEY: str(members_gap)}]
    prune_read_projects(ledger, pending, names, carry_errors, ledger[PROJECT_IDS_KEY])
    carry_forward_unlisted(pending, ledger, carry_errors, names, ledger[PROJECT_IDS_KEY])
    due, retired = decide(ledger, pending, now, days, retire=complete)
    lines = [RETIRED_LINE.format(version=v) for v in retired]
    for version in sorted(due):
        clusters = pending[version]
        lines.append(SCRIPT_PENDING_LINE.format(version=version, count=counted(len(clusters), CLUSTER_FORMS), names=cluster_names(clusters)))
        ledger[TARGETS_KEY][version][LAST_REPORT_KEY] = iso(now)
    signature = partial_signature(read_errors) if read_errors else None
    if signature and signature != announced(ledger).get(ANNOUNCED_PARTIAL_KEY):
        lines.append(PARTIAL_LINE.format(names=chat_project_names(unread_places(read_errors)), next=failure_next(errors_need_admin(read_errors))))
    announced(ledger)[ANNOUNCED_PARTIAL_KEY] = signature
    if members_gap and members_gap != announced(ledger).get(SCRIPT_ANNOUNCED_MEMBERS_KEY):
        lines.append(SCRIPT_MEMBERS_LINE.format(gap=members_gap))
    announced(ledger)[SCRIPT_ANNOUNCED_MEMBERS_KEY] = members_gap or None
    ledger[TABLE_ERRORS_KEY] = read_errors
    ledger[LAST_TICK_KEY] = iso(now)
    gaps = [f"{place}: {reason}" for place, reason in sorted({place_of(e): str(e.get(MESSAGE_KEY) or error_kind(e)) for e in read_errors}.items())]
    if members_gap:
        gaps.append(f"scope members: {members_gap}")
    return lines, gaps


def script_ledger(data: bytes | None) -> dict:
    """The ledger a state record holds, checked as ``load_ledger`` checks the
    Hermes file; a fresh ledger when there is none."""
    if data is None:
        return empty_ledger()
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / LEDGER_FILE_NAME
        path.write_bytes(data)
        ledger = load_ledger(path)
    ledger.pop("run_id", None)
    return ledger


def script_state_record(run: str, ledger: dict) -> bytes:
    import report_status

    data = (json.dumps({**ledger, "run_id": run}, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    if len(data) > report_status.STATE_MAX_BYTES:
        raise ValueError(f"the state record is {len(data)} bytes, over the store's {report_status.STATE_MAX_BYTES}")
    return data


# A canary schedule's name, and so its stream, ends in this (the operator's
# builtinCanarySuffix; helper_state.CANARY_SUFFIX).
SCRIPT_CANARY_SUFFIX = "-canary"


def script_envelope(stream: str, repo: str, run: str, lines: list[str], gaps: list[str], now: datetime, failure: str | None) -> bytes:
    """The run's ring entry and ``latest``: failed when the run could not read
    its roster, else ok, partial when a part of the fleet wasn't read, and
    silent only when there is nothing to say and nothing unread. A canary's
    (its stream, the schedule's name, ends in ``-canary``) is marked shadow, as
    helper_state marks one, so nothing that reports the fleet's audits shows
    it as a live run's."""
    import report_status

    envelope: dict = {"audit_id": stream, "repo": repo, "run_id": run, "finished_at": now.isoformat()}
    if stream.endswith(SCRIPT_CANARY_SUFFIX):
        envelope[report_status.SHADOW_KEY] = True
    if failure:
        envelope[report_status.OUTCOME_KEY] = report_status.FAILED_OUTCOME
        envelope["failure"] = {"stage": SCRIPT_CHECK_STAGE, "detail": failure}
        envelope["silent_ok"] = False
    else:
        envelope[report_status.OUTCOME_KEY] = report_status.OK_OUTCOME
        envelope["partial"] = bool(gaps)
        envelope["coverage_gaps"] = gaps
        envelope["silent_ok"] = not lines and not gaps
    return (json.dumps(envelope, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def script_save(store, stream: str, repo: str, run: str, ledger: dict, envelope: bytes, now: datetime) -> bool:
    """Claim the run with its state record, then publish the ring entry and
    ``latest``, the entry named for ``now``, the run's ``finished_at``. False
    when an earlier attempt of this run already claimed it. The listener's 409
    is also its answer for a store path it can't use, so the record is read
    back, as helper_state does: only a record that is there is this run's, and
    any other 409 raises."""
    import report_status

    try:
        store.write_run_record(report_status.STATE_RECORD_PREFIX, stream, repo, run, script_state_record(run, ledger))
    except report_status.ReportStoreError as exc:
        if exc.status != 409 or isinstance(exc, report_status.ReportStoreUnavailable):
            raise
        if store.read_run_record(report_status.STATE_RECORD_PREFIX, stream, repo, run) is None:
            raise
        return False
    stamp = now.strftime(report_status.RUN_STAMP_FORMAT) + ".json"
    store.write_run(stream, repo, stamp, envelope)
    store.write_latest(stream, repo, envelope)
    return True


def run_script(out=None, err=None, dry_run: bool = False) -> int:
    """Script mode's one run. Exit 2 for a run that can't start, 1 for a store
    that can't be read or written (nothing is printed to ``out`` then), else 0.

    ``dry_run`` is the --dry-run flag alone, which writes nothing. A canary row's
    dry_run task parameter isn't read here: a canary writes only its own
    report-store stream (the operator's builtinDryRunParameter contract), which
    is all this run writes in any case, and its schedule is StoredReport."""
    global SCRIPT_BROKER
    out = out or sys.stdout
    err = err or sys.stderr
    url = os.environ.get(BROKER_URL_ENV, "").strip()
    if not url:
        print(f"{SCRIPT_PREFIX}: {BROKER_URL_ENV} is unset", file=err)
        return 2
    import gitops_workspace
    import report_status

    stream = report_status.task_trigger_stream()
    run = report_status.task_id_from_credential()
    if not stream or not run:
        print(f"{SCRIPT_PREFIX}: the task credential names no built-in schedule run to keep state under", file=err)
        return 2
    store = report_status.BrokerReportStore(url, log=lambda line: print(line, file=err))
    try:
        repo = gitops_workspace.report_publish_repository() or NO_FORGE_REPO
        current = report_status.current_run_record(store, report_status.STATE_RECORD_PREFIX, stream, repo)
        ledger = script_ledger(current[1] if current is not None else None)
    except Exception as exc:  # noqa: BLE001 - no state, no run: one line on stderr
        print(f"{SCRIPT_PREFIX}: the run state could not be read: {type(exc).__name__}: {exc}", file=err)
        return 1
    broker = BrokerVersions(url)
    now = now_utc()
    failure = None
    # A failed sweep keeps the ledger as it was loaded: the sweep changes it in
    # place as it goes, and a half-changed ledger saved as the next baseline
    # would record a version as reported that chat never heard of.
    loaded = copy.deepcopy(ledger)
    SCRIPT_BROKER = broker
    try:
        roster = broker.projects()
        lines, gaps = script_sweep(ledger, roster, now)
    except Exception as exc:  # noqa: BLE001 - one plain line to chat, never a traceback
        failure = f"{type(exc).__name__}: {exc}" if not isinstance(exc, RuntimeError) else str(exc)
        ledger = loaded
        reason = failure_reason(exc)
        # Said once while it stands, keyed on its kind, as the Hermes tick's marker is.
        said = announced(ledger).get(SCRIPT_ANNOUNCED_FAILURE_KEY) == reason
        lines = [] if said else [FAILED_TICK_LINE.format(reason=reason, next=next_attempt(needs_admin(exc)))]
        announced(ledger)[SCRIPT_ANNOUNCED_FAILURE_KEY] = reason
        gaps = []
    else:
        if announced(ledger).pop(SCRIPT_ANNOUNCED_FAILURE_KEY, None):
            lines.insert(0, RECOVERED_LINE)
    finally:
        SCRIPT_BROKER = None
    if not dry_run:
        try:
            claimed = script_save(store, stream, repo, run, ledger, script_envelope(stream, repo, run, lines, gaps, now, failure), now)
        except Exception as exc:  # noqa: BLE001 - unsaved, so unsaid
            print(f"{SCRIPT_PREFIX}: the run state could not be written: {type(exc).__name__}: {exc}", file=err)
            return 1
        if not claimed:
            print(SILENT_MARKER, file=out)
            return 0
    print(CHAT_ITEM_SEPARATOR.join(lines) if lines else SILENT_MARKER, file=out)
    return 0
# What a scheduled run prints when it has nothing to say. Hermes drops it
# (an empty no_agent result too). The gateway drops it only on a schedule with
# delivery.silentWhenClean set, or a local one, and otherwise posts it
# (a2a/gateway/scheduled_reports.go); it posts an empty result as a placeholder.
SILENT_MARKER = "[SILENT]"
# The script-run parameter that makes a run a dry run. A script run gets no
# arguments, only KA_PARAM_<NAME> (a2a/worker-adapter/script.go). It fails
# closed: any value but an explicit no is a dry run, so a spelling this list
# lacks never turns a canary into a second real writer beside the Hermes job.
DRY_RUN_PARAMETER = "KA_PARAM_DRY_RUN"
DRY_RUN_PARAMETER_FALSE = ("", "0", "false", "no", "off")


def dry_run_parameter() -> bool:
    """Whether the script-run parameter asks for a dry run: set to anything but an explicit no."""
    return os.environ.get(DRY_RUN_PARAMETER, "").strip().lower() not in DRY_RUN_PARAMETER_FALSE


def emit(lines: list[str], separator: str, quiet_out: bool) -> None:
    """Print a run's chat text, or the silence marker when it has none.

    With ``quiet_out`` (a dry run asked for by parameter, a canary beside the
    Hermes job), the text goes to stderr and stdout carries only the marker,
    so the run posts nothing on Hermes or under an AgentSchedule with
    ``delivery.silentWhenClean``. A failed run is never quiet: the script runner keeps
    no stderr, so callers pass ``quiet_out=False`` for a failure line, or a
    canary could not tell a broken run from a quiet day."""
    text = separator.join(lines)
    if quiet_out:
        if text:
            print(text, file=sys.stderr)
        print(SILENT_MARKER)
    else:
        print(text if text else SILENT_MARKER)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Produce the upgrade readiness report when a new GKE version is pending.")
    parser.add_argument("--dry-run", action="store_true", help="Read the versions and the ledger, print what would be reported, change nothing.")
    args = parser.parse_args(argv)
    if script_mode():
        return run_script(dry_run=args.dry_run)
    quiet_out = dry_run_parameter()
    args.dry_run = args.dry_run or quiet_out
    try:
        lines, log = tick(dry_run=args.dry_run)
    except Exception as exc:  # noqa: BLE001 - one line to chat, never a traceback
        # Exit 0 for a write failure too: a non-zero exit makes the scheduler
        # post its own failure line in place of this one, and that line can
        # only promise a retry the disk will not grant.
        write = isinstance(exc, WriteFailed)
        detail = str(exc) if write else f"{type(exc).__name__}: {exc}"
        failed_line = FAILED_LINE.format(prefix=LINE_PREFIX, what=FAILED_WHAT_WRITE if write else FAILED_WHAT_TICK, detail=detail)
        reason = failure_reason(exc)
        # Keyed on the kind of failure, never its text: a sandbox's stderr
        # carries paths that change every run, and keyed on it the same
        # failure was posted every day. A refused tick keeps its signature,
        # so a refusal whose cause changes is posted again.
        key = exc.signature if isinstance(exc, ReportRefused) and exc.signature else reason
        # A dry run changes nothing, the marker and the log included, and is
        # never silenced by it: the operator running one is looking at the failure.
        if not args.dry_run:
            script_log.append(WATCH_LOG_FILE, [failed_line])
        if args.dry_run or announce_failure_once(detail, key):
            line = (FAILED_WRITE_LINE if write else FAILED_TICK_LINE).format(reason=reason, next=next_attempt(needs_admin(exc)))
            emit([DRY_RUN_FAILED_PREFIX + line if quiet_out else line], CHAT_ITEM_SEPARATOR, quiet_out=False)
            print(failed_line, file=sys.stderr)
        else:
            print(SILENT_MARKER)
        return 0
    # The chat lines are one post, the technical lines its record (a dry run has none).
    script_log.append(WATCH_LOG_FILE, log)
    emit(lines, DRY_RUN_LINE_SEPARATOR if args.dry_run else CHAT_ITEM_SEPARATOR, quiet_out)
    for line in log:
        print(line, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
