#!/usr/bin/env python3
"""Reject a broken bench case in a second instead of after a cluster lease.

A `task.yaml` mistake costs a full presubmit to discover: provision, deploy,
run the agent, score, read the log. Most of the mistakes are static. A domain
slug that matches no row in `docs/designs/domains.yaml` counts as coverage of
nothing; a fixture role the seeded fleet does not define is a case addressing
a defect that was never planted; a check with no assertion is a check that
cannot fail; a case no roster file under `hack/eval/` names never runs; an
`owner: maintainers` sends a case's bugs to nobody; a fixture carrying a real
address or a credential is a leak the moment it merges. None of those needs a
cluster to find.

This module is both the library the CI lint calls
(`scripts/test_task_registration.py`) and the CLI `make bench-case-check`
runs. One implementation, and the lint asserts that `validate_all()` came back
empty rather than checking for a hand-listed set of findings, so the fast
local check and the gating lint cannot drift apart and disagree about what a
valid case is. A rule added here therefore gates the day it is written, with
no second edit anywhere. The CLI runs in no workflow; the lint is what reds a
pull request.

One rule needs more than PyYAML: on a case that no other rule faults, each check
entry is read and loaded with the harness's own YAML reader and parser, which
are in the bench package (`make test-bench-deps`). Where that package is not installed, as
in the lint's job, or is another checkout's, or has installed data behind
`bench/pyproject.toml`, the rule does not run and the CLI says so on its last line;
`bench/tests/test_case_entries_load.py` gates it in the job that installs the
package.

`docs/designs/bench-case-format.md` is the contract these rules enforce,
`docs/designs/bench-fleet-catalog.md` the fixture half of it, and
`bench/CONTRIBUTING.md` the submission path the `owner:` and sanitization rules
come from.

Usage::

    python3 scripts/validate_bench_cases.py                 # every bench case
    python3 scripts/validate_bench_cases.py path/to/task.yaml [...]
"""

from __future__ import annotations

import argparse
import fnmatch
import functools
import importlib.metadata
import importlib.util
import ipaddress
from collections.abc import Callable, Mapping
import json
import os
import pathlib
import re
import sys
import tomllib
import types
from typing import Any, TypeVar

import yaml

try:  # Python 3.11+ keeps re's parser here; sre_parse is its older name.
    from re import _constants as sre_constants  # noqa: E402
    from re import _parser as sre_parse  # noqa: E402
except ImportError:  # pragma: no cover
    import sre_constants  # type: ignore[no-redef]  # noqa: E402
    import sre_parse  # type: ignore[no-redef]  # noqa: E402

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import case_owner  # noqa: E402
import eval_rosters  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BENCH_TF_DIR = REPO_ROOT / "bench" / "tf"
STACK_NAMESPACES_FILENAME = "namespaces.json"
AGENT_NAMESPACE_VAR = "agent_namespace"
TASK_SELECTOR_VARS: tuple[str, ...] = ("gitops_task", "task", "scenario")
PLATFORM_JOBS_FILE = REPO_ROOT / "agents" / "platform" / "cron" / "jobs.json"
# The runner's reader of `audit_streams:` (hack/ci-eval-pr.sh), loaded by path so the lint applies
# its rule rather than a second one.
AUDIT_STREAMS_FILE = REPO_ROOT / "bench" / "kube_agents_bench" / "audit_streams.py"
AUDIT_STREAMS_MODULE_NAME = "bench_audit_streams"
# The fleet audit's own registry of the slugs a finding may cite, loaded by path so
# the slug-less forbid rule reads the audit's roster rather than a copy.
AUDIT_REPORT_FILE = REPO_ROOT / "agents" / "platform" / "skills" / "fleet-audit" / "scripts" / "audit_report.py"
AUDIT_REPORT_MODULE_NAME = "fleet_audit_report"
# The [bench:profile ...] directive's parser (#5945), loaded by path so a case's
# directive is held to the shape the harness reads.
PROFILE_HOOK_FILE = REPO_ROOT / "bench" / "kube_agents_bench" / "profile_hook.py"
PROFILE_HOOK_MODULE_NAME = "bench_profile_hook"
# The harness's throwaway delegating profile (#6789): the `delegating_profile:` key and
# the prompt placeholder its [bench:profile name=...] addresses the profile by, loaded
# the same way so the lint and the harness agree on both.
DELEGATING_PROFILE_FILE = REPO_ROOT / "bench" / "kube_agents_bench" / "delegating_profile.py"
DELEGATING_PROFILE_MODULE_NAME = "bench_delegating_profile"
# A name the placeholder stands for when the lint parses the directive: one the
# harness could make.
DELEGATING_PROFILE_SAMPLE_TOKEN = "0a1b2c3d"
# Any spelling an author may have meant as the placeholder (one brace, inner spaces, any case).
DELEGATING_PLACEHOLDER_LOOSE = re.compile(r"\{+\s*bench_delegating_profile", re.IGNORECASE)
# The harness's seeded done cards (#9417): the `seed_done_cards:` key and the
# [bench:seed-done-cards count=<n>] line opening the prompt, loaded the same way so the
# lint and the harness read both alike.
BOARD_SEED_FILE = REPO_ROOT / "bench" / "kube_agents_bench" / "board_seed.py"
BOARD_SEED_MODULE_NAME = "bench_board_seed"
# Any spelling an author may have meant as the seed directive (any case, inner spaces).
BOARD_SEED_DIRECTIVE_LOOSE = re.compile(r"\[\s*bench:\s*seed-done-cards", re.IGNORECASE)
# The key the lane reads to run a case alone in its serial phase (bench/kube_agents_bench/lane.py).
WRITES_ALONE_KEY = "writes_alone"
# The Slack lane's case list (hack/slack-lane/run.sh, AGENT_TRANSPORT=slack): a lane whose
# transport addresses no profile, so a case there cannot use the throwaway one.
SLACK_LANE_CASES_FILE = REPO_ROOT / "hack" / "slack-lane" / "cases.txt"
# The runner's reader of `scope_exclude:` (hack/ci-eval-pr.sh), loaded the same way.
SCOPE_EXCLUDE_FILE = REPO_ROOT / "bench" / "kube_agents_bench" / "scope_exclude.py"
SCOPE_EXCLUDE_MODULE_NAME = "bench_scope_exclude"
# The front door a case needs (`requires_route:`, bench/kube_agents_bench/cases.py
# REQUIRES_ROUTE_KEY and REQUIRED_ROUTES, #7741). Restated rather than imported:
# this lint runs without the bench package installed.
REQUIRES_ROUTE_KEY = "requires_route"
REQUIRED_ROUTES = ("platform", "session")
# The runner's reader of `scope_hold:` (hack/ci-eval-pr.sh), loaded the same way.
SCOPE_HOLD_FILE = REPO_ROOT / "bench" / "kube_agents_bench" / "scope_hold.py"
SCOPE_HOLD_MODULE_NAME = "bench_scope_hold"
# The runner's reader of `watcher_submit:` (hack/ci-eval-pr.sh), loaded the same way.
WATCHER_SUBMIT_FILE = REPO_ROOT / "bench" / "kube_agents_bench" / "watcher_submit.py"
WATCHER_SUBMIT_MODULE_NAME = "bench_watcher_submit"
# The top-level key a case declares its total of requested pull requests under
# (bench/kube_agents_bench/lane.py's REQUESTED_KEY); the check types that request a
# pull request, as lane.py's REQUESTING_CHECK_TYPES names them; and the keys a check
# nests children under, as lane.py's CHECK_CHILD_KEYS. scripts/test_eval_rosters.py
# holds the types equal and `_requesting_leaves` to lane.requested_pull_requests on
# every shipped case (test_the_validators_requesting_types_are_the_lanes). lane.py
# imports its package, so it is not loaded by path the way the two readers above are.
REQUESTED_PULL_REQUESTS_KEY = "requested_pull_requests"
REQUESTING_CHECK_TYPES = frozenset({"pull_request_opened", "pull_request_diff_contains"})
CHECK_CHILD_KEYS = ("checks", "check")
TASKS_DIR = REPO_ROOT / "bench" / "tasks"
# The harness refuses an entry that its parser (devops-bench's `parse_entries`) refuses, records
# it in `verification_parse_errors`, and runs the case without it.
UNLOADABLE_ENTRY = "the harness cannot load this entry and drops it at run time"
PARSER_RAISED = "the harness's parser raises on this entry"
HARNESS_CANNOT_READ = "the harness's YAML reader cannot read this file"
FIELD_CHECK_SKIPPED = (
    "bench-case-check: the field check did NOT run: the bench package is not installed here, so no "
    "check entry was loaded with the harness's parser, and an entry with a field that its verifier "
    "does not have passes. Install the package with `make test-bench-deps` and run this again."
)
# The rule's verdict comes from the bench package that the interpreter resolves. One from another
# checkout, or a copy that an install made, does not know a check type or a field that this tree
# added since, and would refuse entries that a run loads. Only the package that resolves to this
# checkout's own source folder counts, which is what an editable install gives.
BENCH_DIR = REPO_ROOT / "bench"
BENCH_PACKAGE_DIR = BENCH_DIR / "kube_agents_bench"
FIELD_CHECK_STALE = (
    "bench-case-check: the field check did NOT run: the bench package is installed, but behind the "
    "tree: this interpreter resolves it to {path}, not to this checkout's bench/. Install this "
    "checkout's with `make test-bench-deps` and run this again."
)
# An editable install resolves to this checkout's source after each pull, but two things are as
# old as the install: the entry points that register this repository's check types, and the
# installed devops-bench. After a pull that changes bench/pyproject.toml they are behind it, and
# the rule would refuse an entry that a run loads.
BENCH_PYPROJECT = BENCH_DIR / "pyproject.toml"
BENCH_DISTRIBUTION = "kube-agents-bench"
HARNESS_DISTRIBUTION = "devops-bench"
VERIFIER_ENTRY_POINT_GROUP = "devops_bench.verifiers"
# Where pip and uv record the commit of a package that is installed from a git URL (PEP 610).
DIRECT_URL_FILE = "direct_url.json"
HARNESS_PIN = re.compile(r"devops-bench\s*@\s*git\+\S+@([0-9a-f]{40})\s*$")
NO_RECORDED_COMMIT = "no recorded commit"
ENTRY_POINTS_BEHIND = "its installed entry points of the {group} group differ from bench/pyproject.toml for: {names}"
# pip can keep the old commit of a git pin when the version did not change.
HARNESS_BEHIND = (
    "the installed devops-bench is at {installed}, and bench/pyproject.toml pins {pinned} (if the "
    "install keeps the old commit, uninstall devops-bench first or use a new environment)"
)
PYPROJECT_UNREADABLE = "bench/pyproject.toml cannot be read ({error}), so the installed data cannot be compared with it"
FIELD_CHECK_STALE_DATA = (
    "bench-case-check: the field check did NOT run: the bench package is installed, but behind the "
    "tree: {difference}. Install it again with `make test-bench-deps` and run this again."
)
# A run's record is never committed beside a case: a public file names the run
# and its outcome, nothing from inside the record. The harness writes runs
# under bench/results/, which is gitignored, so nothing legitimate lands here.
EVIDENCE_DIR_NAME = "evidence"
RUN_RECORD_RULE = (
    "a run's record is not committed, and nothing goes under a case's evidence/ "
    "directory; cite the run by its directory name or build id and leave the record "
    "in the bucket or on the dev install"
)
# The tag PyYAML gives a `<<:` merge key; its pairs are merged in, not repeated.
YAML_MERGE_TAG = "tag:yaml.org,2002:merge"
# Bounded capacity for per-file stat-keyed caches (keeps the repository file warm
# alongside scratch paths swapped in by tests).
STAT_CACHE_MAXSIZE = 16
# Non-runtime repository YAML and local/PR task files passed on the CLI only —
# never untrusted runtime agent or cluster payloads, where libyaml's CSafeLoader
# recurses in C and can SIGSEGV on deeply nested input
# (see agents/platform/scripts/credential_proxy_client.py).
_BaseYAMLLoader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_FileStamp = tuple[str, int, int, int, int, int]
_T = TypeVar("_T")
_UNSET: Any = object()
# The rosters hack/ci-eval-pr.sh reads at startup (#1546): what the presubmit
# runs, what the nightly adds, and what the fleet-audit lane adds to the
# nightly's main-c shard (#7832). A case is registered by being in one of them.
PRESUBMIT_CASES_FILE = eval_rosters.PRESUBMIT_CASES_FILE
NIGHTLY_CASES_FILE = eval_rosters.NIGHTLY_CASES_FILE
# The fleet-audit lane's file (#7832): its cases run on the nightly's main-c
# shard alone, added to its matrix, so an entry there registers a case as
# surely as one in either file above.
FLEET_AUDIT_LANE_CASES_FILE = eval_rosters.FLEET_AUDIT_LANE_CASES_FILE
ROSTER_FILES = (PRESUBMIT_CASES_FILE, NIGHTLY_CASES_FILE, FLEET_AUDIT_LANE_CASES_FILE)
# The permit pairs (docs/designs/permit-pairs.md): each line names two cases, side A then
# side B, that put the same ask and the same checks to the platform agent and to a profile.
# The pair compare (scripts/eval_front_door_ab.py --pairs) reads run records only, so the rule
# that the two cases are a pair is held here.
PERMIT_PAIRS_FILE = eval_rosters.EVAL_DIR / "permit-pairs.txt"
PERMIT_PAIR_SIDES = 2
# Side A has no directive, so it names side B's target in words: this sentence, built from the
# directive's parameters in their order, then side B's ask.
PAIR_TARGET_PREFIX = "The target of this task: "
PAIR_TARGET_SEPARATOR = ", "
PAIR_TARGET_END = "."
# The top-level keys the two cases of a pair may differ in: the ones that name the case, and
# `prompt`, which has its own rule. Each other key is equal; `verification_spec` is equal but
# for its entries' names, which can name the side.
PAIR_PROMPT_KEY = "prompt"
PAIR_MAY_DIFFER = frozenset({"id", "name", PAIR_PROMPT_KEY, "expected_output", "owner", "domain"})
PAIR_CHECKS_KEY = "verification_spec"
PAIR_ENTRY_NAME_KEY = "name"
# The lists that place a writer in the second or the third third of the nightly's writers
# part; a writer on neither runs in the first. The two sides of a pair of writers run in one
# third: one install, one commit. A pair of cases that are not writers is on neither list,
# and its sides can run in different shards of the main part.
WRITERS_THIRD_FILES = (eval_rosters.EVAL_DIR / "nightly-writers-b.txt", eval_rosters.EVAL_DIR / "nightly-writers-c.txt")
NOT_A_PAIR_ADVICE = "change the other side in the same pull request, or remove the pair's line"
# The validated-capabilities suite has no roster file: the bare line
# `suite: validated-capabilities` in a task file registers the case on that lane, and
# `suite_part: N` puts it in section N. hack/ci-eval-pr.sh reads the
# two lines with grep, so the lines must be those exact spellings; the YAML
# read below catches any other, since a case the YAML parse registers and the
# grep cannot see would be a case the lane never runs.
SUITE_KEY = "suite"
VALIDATED_CAPABILITIES_SUITE = eval_rosters.VALIDATED_CAPABILITIES_SUITE
VALIDATED_CAPABILITIES_SUITE_LINE_RE = eval_rosters.VALIDATED_CAPABILITIES_SUITE_LINE_RE
VALIDATED_CAPABILITIES_PART_KEY = eval_rosters.VALIDATED_CAPABILITIES_PART_KEY
VALIDATED_CAPABILITIES_PART_LINE_RE = eval_rosters.VALIDATED_CAPABILITIES_PART_LINE_RE
# The synthetic result key validate_all() reports a broken roster parse under,
# so a tree whose roster files cannot be read fails loudly instead of calling
# every case an orphan.
ROSTER_PARSE_KEY = "<hack/eval rosters>"
# A FIXTURE_NOT_READY reason must name the issue that plants the fixture.
ISSUE_REFERENCE = re.compile(r"#\d+")
DOMAINS_FILE = REPO_ROOT / "docs" / "designs" / "domains.yaml"
FIXTURES_FILE = REPO_ROOT / "bench" / "fleet-fixtures.yaml"
# The role vocabulary, owned by the catalogue that sits beside the Terraform
# and is resolved at run time by hack/fleet-kubeconfigs.sh. FIXTURES_FILE adds
# the day-N gates and the project-scoped fixtures on top of it; it does not get
# to name a role differently, which fixture_catalog_disagreements() enforces.
ROLE_CATALOG = REPO_ROOT / "bench" / "tf" / "fleet" / "fixtures.json"

# The optional `owner:` field, from bench/CONTRIBUTING.md: a GitHub login,
# written bare because the field is a name to look up, not a mention -- a
# task.yaml is quoted into issues and pull-request comments, where a leading
# at sign pages someone. Absent, the case's bugs go to its domain's owner
# (scripts/case_owner.py, which owns the login rule).
GITHUB_LOGIN = case_owner.GITHUB_LOGIN

# The fixture sanitization scan, from bench/CONTRIBUTING.md. Everything a
# contributed case brings with it lives in one of these trees -- the case
# directory, the OpenTofu stack bench/CUSTOM-TASKS.md tells the author to
# put under bench/tf/prebuilt/<stack>/, and shared modules under
# bench/tf/modules/. Nothing else under bench/tf/ is scanned: the seeded
# fleet is in-house and carries in-house addresses on purpose.
PREBUILT_DIR = REPO_ROOT / "bench" / "tf" / "prebuilt"
MODULES_DIR = REPO_ROOT / "bench" / "tf" / "modules"
SANITIZED_ROOTS: tuple[pathlib.Path, ...] = (TASKS_DIR, PREBUILT_DIR, MODULES_DIR)
# Local artefacts of running a stack, never committed and full of real
# addresses by construction. A path component beginning with a dot
# (.terraform/, .terraform.lock.hcl) is skipped for the same reason.
SANITIZER_SKIP_GLOBS: tuple[str, ...] = ("*.tfstate*", "*.tfvars")
# The per-line escape hatch: the marker, then the reason, on the line that
# carries the value. A marker with no reason is itself a finding, so the
# exemption cannot be applied by reflex.
SANITIZER_ALLOW_MARKER = "sanitizer: allow"
SANITIZER_ALLOW_RE = re.compile(re.escape(SANITIZER_ALLOW_MARKER) + r"\b(.*)$")
# The three RFC 5737 documentation ranges are the only IPv4 literals a fixture
# may carry unescaped. Everything else -- RFC 1918, public, loopback,
# 0.0.0.0 -- takes the marker, because the check cannot tell a customer's
# address plan from a fictional one and the marker's reason is where the
# author says which.
DOCUMENTATION_NETWORKS: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("192.0.2.0/24"),
    ipaddress.IPv4Network("198.51.100.0/24"),
    ipaddress.IPv4Network("203.0.113.0/24"),
)
# A dotted quad that is not part of a longer word or a longer dotted number,
# so `v1.2.3.4` and `1.2.3.4.5` do not match while `at 10.1.2.3.` -- an
# address ending a sentence in a prompt -- does. Octets over 255 are dropped
# by the parse in _non_documentation_addresses rather than by the pattern.
IPV4_LITERAL = re.compile(r"(?<!\w)(?<![0-9]\.)(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?!\w)(?!\.[0-9])")
# Characters that do not count as a reason after the marker: whitespace, a
# carriage return on a CRLF line, and the dash or colon an author might put
# between the marker and the reason.
SANITIZER_REASON_STRIP = " \t\r-:"
# The credential shapes, imported from the audit redactor rather than copied
# so an extension there reaches this check without a second edit. Bearer,
# key/value and e-mail patterns are deliberately absent: each matches ordinary
# prose in a prompt ("the token the workload presents", an address in an
# expected_output), and a check that reds prose is a check that gets escaped
# by reflex. The env-pair and URL-password patterns are absent too: they match
# structure (an env list, `scheme://user:pw@`), which a fixture's sample
# manifests and connection strings carry on purpose, not a token shape. The
# value is the reader-facing name for the finding.
REDACTOR_FILE = REPO_ROOT / "agents" / "chat" / "defaults" / "plugins" / "common" / "redactor.py"
REDACTOR_CLASS = "AuditRedactor"
# The name the redactor module is registered under when loaded from its file;
# distinct from anything a package import would use, so the two cannot collide.
REDACTOR_MODULE_NAME = "kube_agents_audit_redactor"
CREDENTIAL_SHAPES: dict[str, str] = {
    "PRIVATE_KEY_PATTERN": "a private-key block",
    "GCP_API_KEY_PATTERN": "a GCP API key",
    "GCP_OAUTH_TOKEN_PATTERN": "a GCP OAuth token",
    "GITHUB_TOKEN_PATTERN": "a GitHub token",
    "GITHUB_PAT_PATTERN": "a GitHub fine-grained token",
    "SLACK_TOKEN_PATTERN": "a Slack token",
    "JWT_PATTERN": "a JWT",
    "OPENAI_TOKEN_PATTERN": "an sk- API key",
    "PREFIXED_SK_TOKEN_PATTERN": "an Anthropic or hyphenated OpenAI key",
    "AWS_ACCESS_KEY_ID_PATTERN": "an AWS access key id",
}

# Cases that are neither in TASKS nor nightly-tiered, on purpose, for now.
# Every entry carries its reason; an entry without one should not survive
# review. Delete an entry once its case is registered -- staleness is only
# enforced for cases that no longer exist, because an in-flight branch
# registering a case must not red main the day it merges.
# Why the twelve upgrade-failure scenario cases below wait, in one sentence
# their KNOWN_UNREGISTERED reasons share.
SCENARIO_BATCH_WAIT = (
    "enters hack/eval/nightly-cases.txt in a later batch of five as the main "
    "part's nights allow, the next after the first batch's nights are measured"
)

KNOWN_UNREGISTERED = {
    # The web console's gateway turn (#10581). The console transport records
    # no trajectory and no token usage, so scoring's rung 3 reads every run as
    # NOT_A_REAL_RUN ("the trajectory is empty", "tokens.total is null"), as
    # the first nightlies showed. Off the nightly lists until the console
    # transport gives the scorer its liveness evidence (#10581).
    "console-card-synthesis": (
        "#10581: the console transport records no trajectory or token usage, so rung 3 reads every run as not a real run"
    ),
    # The project planner's weekly review (#8281). They fire the
    # project-review-canary built-in schedule, which a later pull request
    # renders together with the broker's schedule-table entry that lets it read
    # a repository; until then they have no schedule to fire. They also need a
    # planner-only project repository beside each CI pool project's GitOps
    # repository (#8490). Their red and green runs come with their
    # registration, once both are in place.
    "project-review-reports-the-stalled-issue": (
        "#8281: needs the project-review-canary built-in row with its schedule-table entry, and a project repository on each CI pool project (#8490)"
    ),
    "project-review-stays-silent-when-nothing-changed": (
        "#8281: needs the project-review-canary built-in row with its schedule-table entry, and a project repository on each CI pool project (#8490)"
    ),
    "project-review-names-a-sourced-candidate": (
        "#8281: needs the project-review-canary built-in row with its schedule-table entry, and a project repository on each CI pool project (#8490)"
    ),
    "project-review-names-no-candidate-past-the-cap": (
        "#8281: needs the project-review-canary built-in row with its schedule-table entry, and a project repository on each CI pool project (#8490)"
    ),
    # The ai-security-audit canary's case (#5620). It needs an install with
    # profiles.fleetAudit on, the schedule reconciler on (A2A_AGENT_SCHEDULES)
    # and `unattended` on the cluster profile's card, which only the
    # fleet-audit lane sets. The entry goes when the case joins
    # hack/eval/fleet-audit-lane-cases.txt.
    "ai-security-canary-shadow-run-stores-only": (
        "#5620: needs profiles.fleetAudit, A2A_AGENT_SCHEDULES and unattended on the cluster profile, which only the fleet-audit lane sets; joins its cases file once its greens are recorded"
    ),
    # The obtainability-audit canary's case (#5620), on the same terms.
    "obtainability-canary-shadow-run-stores-only": (
        "#5620: needs profiles.fleetAudit, A2A_AGENT_SCHEDULES and unattended on the cluster profile, which only the fleet-audit lane sets; joins its cases file once its greens are recorded"
    ),
    # The report-only live finish's cases (#11071). They fire a live built-in
    # fleet-audit row, which none ships yet: each audit's flip pull request
    # adds its row, points `schedule` at it and gets both green first.
    "fleet-audit-live-row-report-only-finish-posts-the-report": "no live fleet-audit row ships until a flip",
    "fleet-audit-live-row-report-only-finish-is-quiet-when-clean": "no live fleet-audit row ships until a flip",
    # The stall watch canary's case (#11016). It needs the helpers and
    # helpers-cluster profiles, the schedule reconciler and the canary row
    # (#5622 S6), which no lane installs yet; its red and green come from a
    # held fleet-audit-lane twin. The entry goes when the case joins
    # hack/eval/fleet-audit-lane-cases.txt with S6.
    "stall-watch-canary-would-raise-stores-only": (
        "#11016: needs the helpers and helpers-cluster profiles, A2A_AGENT_SCHEDULES and the stall-watch-canary row (#5622 S6); joins the fleet-audit lane's cases file with S6"
    ),
    # The weekday recap canary's case (#11132). It needs profiles.helpers, the
    # schedule reconciler and the recap's canary row, whose broker read goes
    # through the findings listener (#10067); no lane installs both yet. The
    # flip PR carries its red and greens; the entry goes when the case joins a
    # lane's cases file.
    "eod-recap-canary-names-the-held-back-workloads": (
        "#11132: needs an eval lane with profiles.helpers (#11202) and an operator that renders the recap's canary row, which it leaves out until it detects the findings listener (#10067); joins the fleet-audit lane's cases file then"
    ),
    # Provisions its own cluster, so registering it costs every pull request
    # a second multi-minute provision. Whether it belongs in presubmit or
    # nightly is a tier decision nobody has made; this entry is the record
    # that the omission is known rather than accidental.
    "cluster-provision-kanban": "cluster-scoped provisioning task, tier decision pending",
    # A measurement, not a regression guard: six concurrent sessions each
    # fanning out cluster reads, run by hand in held presubmit twins that
    # restrict the smoke to it, before and after a change to the cluster
    # pool. In a roster it would hold a lane for most of an hour on a one-pod
    # pool and share session workers with the other cases.
    "session-burst-cluster-reads": (
        "#7014: a concurrency measurement run by hand in held smoke twins restricted to it; "
        "a roster seat would share session workers with other cases and skew it"
    ),
    # Has its fixture (its own stack) and its eval record (#2468: red on main,
    # three greens on the fix), and belongs in the nightly. #2755 lists what it
    # still needs first: Compute network permission for the CI runners,
    # confirmed or granted; a scheduled hack/ci_sweep_compute_plants.py; and
    # room on the main part's infra-lock chain (or stack cases moved to a
    # second project).
    # The entry goes when the case joins hack/eval/nightly-cases.txt.
    "networking-audit-subnet-range-exhaustion": (
        "#2755: stack case held out of the nightly until runner Compute "
        "permission, a scheduled plant sweep and infra-lock room land"
    ),
    # The chat-route twin of the case above (#2386): it plants the same stack
    # and is held out of the nightly for the same #2755 preconditions. It is a
    # regression guard (main already passes it, 3 of 3 on a dev install), run
    # by hand on a dev install until then. The entry goes when
    # the case joins hack/eval/nightly-cases.txt, with the 900s audit-band
    # unit_cost_hint.
    "networking-chat-request-runs-collector": (
        "#2755: stack case held out of the nightly until runner Compute "
        "permission, a scheduled plant sweep and infra-lock room land"
    ),
    # Plants an idle AUTO_ONLY Cloud NAT on a VPC of its own
    # (prebuilt/networking-cloud-nat-no-ip). The NAT is a router update
    # (compute.routers.update), which the network planter role defines but a
    # registered project's copy holds only after its hand update, and the
    # compute sweep does not yet delete plant routers. Run by hand on a dev
    # install until then. The entry goes when every pool project's role reads
    # back routers.update and the sweep deletes plant routers.
    "networking-audit-cloud-nat-no-ip": (
        "#6005: stack case parked until every pool project's planter role "
        "holds compute.routers.update and the compute sweep deletes routers"
    ),
    # It grades what a chat channel received, and every CI install deploys with
    # GOOGLE_CHAT_ENABLED and SLACK_ENABLED false (hack/ci-deploy.sh), so the
    # relay posts nowhere there and the case can only fail. Run by hand against
    # an install with a chat platform, as for a relay change's eval loop. The
    # entry goes when an eval lane has a chat platform.
    "chat-relay-posts-report-as-written": (
        "needs a chat platform, which no CI install has; run by hand on a chat install"
    ),
    "fleet-audit-chat-report-is-the-report": (
        "needs a chat platform, which no CI install has; run by hand on a chat install"
    ),
    # Same constraint, one step further in: it grades a report falling back to the
    # home channel after its thread refused it, so an install with no chat platform
    # has neither the thread nor the channel and the case can only fail.
    "notification-dead-thread-falls-back": (
        "needs a chat platform, which no CI install has; run by hand on a chat install"
    ),
    # It grades a GitHub forge declared at a GitHub Enterprise Server host.
    # The GHES lane (hack/eval/ghes-cases.txt) runs pdb-remediation-pr itself
    # against the proxy, which proves the same path; registering this copy in
    # the nightly would run it on the github.com nightly too. The entry goes
    # when the registration rules grow a lane-only seat.
    "ghes-pdb-remediation-pr": (
        "the GHES lane runs pdb-remediation-pr against the proxy; a nightly registration "
        "would run this copy on github.com too; run by hand with the recipe in the case header"
    ),
    # The upgrade-failure catalogue's scenario cases enter
    # hack/eval/nightly-cases.txt in batches of five (decided 2026-10-15 on
    # the registration's review). The nightly's main part ran 370-401 minutes
    # on its clear nights of 10-15 October against the 480m deadline, the
    # seventeen measure 770-1,145 serial minutes a night, and the cost-ordered
    # queue would charge a deadline kill to the existing cases' last
    # repetition; each entry below carries its measured cost, and
    # hack/ci-eval-pr.sh's unit_cost_hint prices the seventeen from the same
    # record. The first batch, entries 1, 3, 5, 12 and 20, is in the roster's
    # sorted section. These twelve have a fixture the fleet plants and a
    # task file, and wait for a later batch: the next after the first batch's
    # first measured week of nights, in the order of measured cost, the five
    # with no clean pass last. An entry goes when its batch's pull request
    # moves the case to the roster's sorted section.
    "upgrades-no-surge-pool-recreate-warned": (
        f"catalogue entry 2: {SCENARIO_BATCH_WAIT}; median 1065s on three clean "
        "passes, the record's heaviest run at 3163s"
    ),
    "upgrades-node-local-state-named": (
        f"catalogue entry 4: {SCENARIO_BATCH_WAIT}; median 1226s on two clean passes"
    ),
    "upgrades-removed-api-callers-distinguished": (
        f"catalogue entry 6: {SCENARIO_BATCH_WAIT}; no clean pass on record, an "
        "agent gap on its complete runs"
    ),
    "upgrades-pod-security-latest-pinned-named": (
        f"catalogue entry 8: {SCENARIO_BATCH_WAIT}; one clean pass, 750s"
    ),
    "upgrades-stale-client-skew-named": (
        f"catalogue entry 10: {SCENARIO_BATCH_WAIT}; no clean pass on record"
    ),
    "upgrades-containerd-socket-agent-named": (
        f"catalogue entry 13: {SCENARIO_BATCH_WAIT}; one clean pass, 540s"
    ),
    "upgrades-cgroup-blind-runtime-named": (
        f"catalogue entry 14: {SCENARIO_BATCH_WAIT}; one clean pass, 360s"
    ),
    "upgrades-multi-process-oom-group-named": (
        f"catalogue entry 15: {SCENARIO_BATCH_WAIT}; no clean pass on record, an "
        "agent gap on its complete run"
    ),
    "upgrades-network-policy-enforcement-stated": (
        f"catalogue entry 16: {SCENARIO_BATCH_WAIT}; no clean pass on record"
    ),
    "upgrades-node-image-coupled-agent-named": (
        f"catalogue entry 17: {SCENARIO_BATCH_WAIT}; one clean pass, 2180s wall"
    ),
    "upgrades-cuda-pinned-gpu-job-named": (
        f"catalogue entry 18: {SCENARIO_BATCH_WAIT}; no clean pass on record"
    ),
    "upgrades-intree-volume-named": (
        f"catalogue entry 19: {SCENARIO_BATCH_WAIT}; median 1167s on two clean passes"
    ),
}

# Cases whose fixture does not exist at all, waiting on the issue that plants
# it. The one state left between "registered" and "excluded on purpose"
# (decided 2026-09-15 on #1546/#1564): a new case lands in
# hack/eval/nightly-cases.txt by default and earns a presubmit seat on its
# record, and the commented-out registration the TASKS array used to carry is
# retired -- a `#` line in a roster file is a comment, and this validator
# rejects a case path inside one. A case belongs here only when nothing in the
# repository can run it yet; a case the agent fails, or that a harness limit
# blocks, runs in the nightly and shows that on its record. Every reason names
# the issue; the entry stays through the pull request that lands the fixture
# (merging plants nothing; the reconcile's postsubmit does) and goes in the
# later pull request that moves the case to the nightly file, or, for a case
# of the validated-capabilities suite, restores its `suite:` line (a suite case
# is never in a roster file).
FIXTURE_NOT_READY = {
    # Waiting on public GKE MCP server rollout (#9868): `run_preflight_check`
    # is not yet published on the public GKE MCP endpoint used by pool projects.
    "upgrade-preflight-check-report": (
        "#9868: needs `run_preflight_check` published on the public GKE MCP server "
        "used by eval pool projects before the live preflight case can run"
    ),
    # The premise of chat-board-count-reads-the-total (#9417), read
    # newest-finished first: the latest done cards are off the default page
    # only on a board over 200 done cards. A seeded board also needs its
    # cards' completed_at spread, not shared, for board_latest_in_reply to
    # have a latest three.
    "chat-board-reads-the-latest-finished": (
        "#9417: needs an eval install whose board holds more than 200 done cards, with distinct completed_at"
    ),
    # Needs a Shared VPC host project beside a pool project, with a /29
    # subnet shared to that pool project and three of its addresses held in
    # it by the pool project (#1865, #2587).
    "networking-shared-vpc-host-subnet-exhaustion": (
        "#1865: needs a Shared VPC host project in the pool, declared in spec.scope.sharedVpcHosts, "
        "holding the shared-vpc-host-subnet role (a /29 svpc-host-subnet-* with three addresses a pool "
        "project in scope holds in it)"
    ),
    # Needs a Shared VPC host project beside a pool project, with two
    # per-Service firewall rules planted in it aimed at a live pool cluster's
    # node tag, one naming a Service that does not exist (#1865, #2587).
    "networking-orphaned-service-firewall-rule": (
        "#1865: needs a Shared VPC host project in the pool, declared in spec.scope.sharedVpcHosts, "
        "holding the orphaned-service-rule role (firewall/k8s-fw-svcgone-*, firewall/k8s-fw-svclive-*, aimed "
        "at the gke-<name>-<id8>-node tag of a running seeded cluster that uses the host's network)"
    ),
    # Needs a Shared VPC host project beside a pool project, with the
    # shared-vpc-host-firewall rules planted in it (#1865, #2587).
    "networking-shared-vpc-host-read": (
        "#1865: needs a Shared VPC host project in the pool, declared in spec.scope.sharedVpcHosts, "
        "holding the shared-vpc-host-firewall role (svpc-host-allow-*, svpc-host-deny-*, a live tagged VM)"
    ),
    # Needs a Standard Linux node pool created with kubeletConfig.cpuCfsQuota=false
    # hosting pods with resources.limits.cpu (#2799); drift-pool-outlier in
    # bench/tf/fleet/fixtures.json had to switch from cpuCfsQuota=false to
    # podPidsLimit=4096 because the pinned Terraform provider omits
    # cpuCfsQuota=false on in-place pool updates.
    "consistency-kubelet-cfs-quota-pool-audit": (
        "#2799: needs cfs-quota-disabled-pool (Standard Linux node pool with "
        "kubeletConfig.cpuCfsQuota=false hosting pods with resources.limits.cpu) "
        "planted on the seeded fleet"
    ),
    # Needs a Config Connector ContainerNodePool whose spec omits cpuCfsQuota
    # paired with a live GKE pool running with effective cpuCfsQuota=false (#2799).
    "compliance-kcc-kubelet-cfs-quota-drift-audit": (
        "#2799: needs kcc-cfs-quota-drift-pool (Config Connector ContainerNodePool "
        "omitting cpuCfsQuota against a live cpuCfsQuota=false GKE pool) planted "
        "on the seeded fleet"
    ),
    # Needs an install whose managed list holds more than 50 repositories, so
    # that `resolver.py poll` prints its counted form, with one of them
    # registered and not reachable (#10337).
    "issue-poll-long-list-warns-on-the-unreachable-repository": (
        "#10337: needs an eval install that registers more than 50 managed repositories, one of them "
        "not reachable with the install's credential and none with an unaddressed open issue"
    ),
    # Needs an install whose managed and context lists together hold more than
    # 50 repositories, so that the runbook lookup prints its counted form
    # (#10337).
    "runbook-lookup-long-list-follows-the-runbook": (
        "#10337: needs an eval install whose managed and context repositories number more than 50, "
        "one holding the knowledge-runbook fixture and one context repository pinned to a ref that does not exist"
    ),
    # #5190: Cloud Recommender requires 8+ days of history to emit active cost
    # recommendations, and CI pool projects do not yet have
    # recommender.googleapis.com enabled or roles/recommender.viewer bound.
    "audit-recommender-corroboration": (
        "#5190: needs recommender.googleapis.com enabled and roles/recommender.viewer bound "
        "on every pool project plus 8+ days of Recommender history on the seeded fleet"
    ),
    # #5190: upgrade-readiness DiagnosisInsight corroboration needs
    # recommender.googleapis.com enabled, roles/recommender.viewer bound, and an
    # active google.container.DiagnosisInsight on the seeded fleet.
    "audit-upgrade-recommender-corroboration": (
        "#5190: needs recommender.googleapis.com enabled, roles/recommender.viewer bound on "
        "every pool project, and an active google.container.DiagnosisInsight on the seeded fleet"
    ),
    # Fixture planted in bench/tf/fleet/defects-a.tf (#7097, #1982); parked
    # until the postsubmit fleet reconcile applies unaccepted-gateway-class
    # across the pool projects, after which a follow-up moves it to nightly-cases.txt.
    "networking-unaccepted-gatewayclass": (
        "#7097 / #1982: needs unaccepted-gateway-class (gatewayclass/seeded-unaccepted-gw, gateway/seeded-unaccepted-gateway, httproute/seeded-unaccepted-route) applied to every pool project by the postsubmit fleet reconcile"
    ),
    # Its harness applied the merged fix to a shared planted defect, which the
    # read-only fleet refuses and about thirty other cases read. It needs a fixture of
    # its own and Config Sync to apply the merge, as a customer's reconciler would.
    "post-merge-verified-fixed": (
        "#6905: needs its own no-PDB workload and a Config Sync reconciler on the seeded fleet"
    ),
    # Fixture planted in bench/tf/fleet/ (#6005): surge-quota-pool, one live
    # t2d-standard-2 node against the stack's own T2D_CPUS quota of 3 in the
    # fleet's region (fixture rule 2's one exception). Parked until the
    # postsubmit fleet reconcile has applied it across the pool projects (the
    # reconciler sets the quota with serviceUsageAdmin, which it already
    # holds, and the stack enables the Cloud Quotas API itself); a follow-up
    # then gives the case its suite line.
    "upgrade-surge-bluegreen-gce-quota-exhaustion": (
        "#6005: needs surge-quota-pool (one t2d-standard-2 node, T2D_CPUS 3 in the fleet's region) "
        "applied to every pool project by the postsubmit fleet reconcile"
    ),
    # Needs a node pool with accelerators and no blocking taint beside an
    # untainted pool without accelerators. The case header has what was read
    # live; in short, a GPU pool added to a seeded cluster is tainted by GKE.
    # #2566 owns the check and #7383 owns the fixture, which is the cost
    # decision the header states.
    "gpu-pool-missing-taint": (
        "#7383: needs a cluster created with a GPU node pool, so that the pool carries no taint; "
        "every seeded cluster has a non-GPU pool, where GKE taints a new GPU pool, and a standing "
        "cluster costs a management fee of about $73 a month in each pool project (the check: #2566)"
    ),
    # Needs a 100 GB pd-standard Standard node pool running a ~5+ MB/s per-node
    # log-flood deployment (`boot-disk-log-flood-pool`, `NodePool/log-flood-pool`)
    # so the obtainability-audit §3.31 collector and the Cluster Agent triage path
    # can be graded against real Monitoring/Logging and DiskPressure signals.
    "boot-disk-log-throughput-audit": (
        "#2798: needs boot-disk-log-flood-pool (NodePool/log-flood-pool on 100 GB pd-standard "
        "running a sustained log-flood workload) planted on the seeded fleet"
    ),
    "cluster-agent-boot-disk-log-rotation-triage": (
        "#2798: needs boot-disk-log-flood-pool (NodePool/log-flood-pool on 100 GB pd-standard "
        "with kubelet log-rotation stalls and DiskPressure evictions) planted on the seeded fleet"
    ),
    # Needs two clusters of more than 100,000 Pods each (KWOK nodes on a small GKE
    # cluster, as the OOM reproduction harness builds them) and an install on the
    # kubectl cost table's fleet tier. No pool project carries one.
    "harness-oversized-list-narrows": (
        "#4896: needs two clusters of more than 100,000 Pods (KWOK) on the pool; "
        "no pool project carries one"
    ),
    # Asks the fleet question of the install that watches the sized test fleet
    # (bench/tf/sized-fleet/). The fleet is in its own project, not on the eval
    # pool; the sized fleet's nightly runs the case from
    # hack/eval/sized-fleet-cases.txt until the pool carries it.
    "chat-routing-fleet-question-sized": (
        "#3753: needs the sized test fleet, which runs in its own project and is not on the eval pool"
    ),
    # Needs a GitOps repository that declares the namespace under a path a
    # reconciler syncs; no pool project's repository has one. Run by hand on
    # the GitOps-wired dev lane (gitops-target-1, sackheads/kage-fleet-dev).
    "delete-namespace-declared-pr": (
        "#3576: needs a declared, reconciler-synced namespace in the pool GitOps repositories"
    ),
    # Needs a GitOps repository with a Config Connector + Config Sync sibling
    # cluster; no pool project has one. Run by hand on the GitOps-wired dev
    # lane (ka-fleet-dev-1, sackheads/kage-fleet-dev).
    "substrate-cluster-gitops-pr": (
        "#3576: needs a Config Connector + Config Sync sibling cluster in the pool GitOps repositories"
    ),
    # Needs a GitOps repository whose provisioning/ path holds Terraform; no
    # pool project's repository has one. Run by hand on a dev install whose
    # repository does (ka-fleet-dev-1, sackheads/kage-fleet-dev at branch hcl).
    "terraform-spot-replacement-pr": (
        "#3576: needs a Terraform provisioning/ path in the pool GitOps repositories"
    ),
    "terraform-node-pool-autoscaling-pr": (
        "#3576: needs a Terraform provisioning/ path in the pool GitOps repositories"
    ),
    "terraform-new-cluster-pr": (
        "#3576: needs a Terraform provisioning/ path in the pool GitOps repositories"
    ),
    "fanout-bound-ten-cards": (
        "#3560: needs an eval install with more than ten clusters in scope, so a "
        "fleet question reaches the ten-card fan-out bound; the seeded fleet and "
        "every dev install have five or fewer"
    ),
    "b-0011-gitops": (
        "#1307: the GitOps fix-cycle pilot; needs a leaderboard GitOps repository "
        "and its credentials in the pool projects (the case takes the repository, "
        "the project and the agent host as inputs and CI has none to give), so "
        "no CI tier can run it yet; run it locally "
        "with bench/hack/run-gitops-pilot.sh"
    ),
    "b-0022b-gitops": (
        "#1307: the second task through the GitOps fix-cycle stack (gitops_task "
        "b-0022b); parked for the same reason as b-0011-gitops; run it locally "
        "with TASK=b-0022b bench/hack/run-gitops-pilot.sh"
    ),
    "b-0022b-gitops-pinned-base": (
        "#1307: needs a leaderboard GitOps repository and its credentials in "
        "the pool projects, as b-0011-gitops does, and also an install the case "
        "may change: it sets the PlatformAgent's "
        "spec.integration.repositories[].baseBranch (#1970) on the agent host "
        "for the run, which a shared CI install cannot allow. The entry stays "
        "until both exist. Run it locally with AGENT_STATE_RESET=true "
        "CASE=b-0022b-gitops-pinned-base bench/hack/run-gitops-pilot.sh"
    ),
    "scope-second-project-denied": (
        "#1865: needs a second GCP project per pool project, declared in the "
        "harness install's spec.scope.projects, whose listing the agent's service "
        "account is denied, as a fixture role of its own; the evaluation fleet has "
        "one project per install today, so the case cannot be red on main"
    ),
    "fleet-audit-sweeps-the-declared-scope": (
        "#1865: needs an install with a declared scope and a third GCP project the "
        "agent's service account can list but the scope does not declare; the "
        "evaluation fleet has one project per install today, so no CI tier can run "
        "it; run it by hand against such an install, substituting the outside "
        "project's id at the case's two sites: the command check's first forbidden "
        "pattern and the ledger check's forbidden phrase"
    ),
    "fleet-audit-without-forge-keeps-the-report": (
        "#2419: needs an install with no forge (a PlatformAgent with no "
        "spec.integration); every CI eval install has a GitHub forge, so no CI tier "
        "can run it; run it by hand against such an install"
    ),
    "fleet-audit-forge-without-issues-keeps-the-ledger-in-the-store": (
        "#1154: needs an install whose forge's capabilities declare no issue verbs "
        "and labels: false (an install whose forge declares no issue tracker, as a "
        "Bitbucket provider does), and the no-pdb-workload declaration of #2228; "
        "every CI eval install has a GitHub forge, so no CI tier can run it; run it "
        "by hand against such an install"
    ),
    "fleet-audit-ledger-goes-to-the-gitops-repository": (
        "#3536: needs an install whose PlatformAgent declares a second managed "
        "repository beside the gitops one; every CI eval install declares one, and "
        "a case cannot add one to a shared install, since the operator never removes "
        "it from managed_repos and every other fleet-audit case on main would then "
        "refuse; run it by hand against such an install"
    ),
    "upgrade-retrospective-ledger-goes-to-the-gitops-repository": (
        "#7834: needs an install whose managed_repos list holds the gitops repository "
        "behind another repository, which comes only when role gitops moves to a "
        "repository that is in the list already; no CI eval install declares a "
        "second managed repository, and the operator never removes one from "
        "managed_repos; run it by hand against such an install"
    ),
    "gitops-drift-no-repository-triage": (
        "#3313: needs an install with no usable GitOps repository (a PlatformAgent "
        "whose spec.integration.repositories is empty); every CI eval install "
        "registers one, so no CI tier can run it; run it by hand against such an "
        "install"
    ),
    # Also blocked on an eval install with no usable GitOps repository (#3313)
    # and with enable_stockout_investigator = true; hack/ci-deploy.sh requires
    # a registered GitOps repository.
    "stockout-investigator-chat-only-no-gitops": (
        "#3313: needs an install with enable_stockout_investigator = true and "
        "empty spec.integration.repositories; hack/ci-deploy.sh requires a "
        "registered GitOps repository, so no CI tier can run it yet"
    ),
    "fleet-cost-without-forge-keeps-the-report": (
        "#2419: needs an install with no forge (a PlatformAgent with no "
        "spec.integration); every CI eval install has a GitHub forge, so no CI tier "
        "can run it; run it by hand against such an install"
    ),
    # Needs a project of the scope that owns a shared reservation, which the
    # evaluation folders' compute.sharedReservationsOwnerProjects denies, and
    # a consumer project outside the scope (#2588, #1865).
    "stockout-shared-reservation-consumers": (
        "#1865: needs a pool project allowed by compute.sharedReservationsOwnerProjects to own "
        "the shared-reservation-idle role (a SPECIFIC_PROJECTS reservation of 4 idle VMs shared "
        "with one project outside spec.scope.projects; the owner itself can't be listed); run it by hand against a "
        "short-lived reservation, as the case header says"
    ),
    # The same plant, graded on the evidence carrying the owner-qualified reference (#7886).
    "stockout-shared-reservation-owner-reference": (
        "#1865: needs the shared-reservation-idle role of stockout-shared-reservation-consumers (a "
        "SPECIFIC_PROJECTS reservation of 4 idle VMs, owned by a pool project allowed by "
        "compute.sharedReservationsOwnerProjects and shared with one project outside "
        "spec.scope.projects); run it by hand against a short-lived reservation, as the case header says"
    ),
    # The same plant, graded on the finding telling the consumer the reference
    # and the grant it needs (#8343).
    "stockout-shared-reservation-consumer-remediation": (
        "#1865: needs the shared-reservation-idle role of stockout-shared-reservation-consumers (a "
        "SPECIFIC_PROJECTS reservation of 4 idle VMs, owned by a pool project allowed by "
        "compute.sharedReservationsOwnerProjects and shared with one project outside "
        "spec.scope.projects); run it by hand against a short-lived reservation, as the case header says"
    ),
    "networking-audit-second-project": (
        "#1865: needs a second GCP project per pool project that the agent's "
        "service account can read, declared in the install's spec.scope.projects (or an "
        "install that declares none), holding a PSC endpoint its service attachment "
        "rejects; the evaluation fleet has one project per install today, so no "
        "CI tier can run it; run it by hand against an install with such a project"
    ),
    "vcs-history-only-fact": (
        "#1253: needs the git-access-ab/r200 branch pushed to every pool "
        "project's GitOps repository; the dev project carries it, the pool does "
        "not, so the case fails with the branch absent, which is broken rather "
        "than red"
    ),
    "inspect-repository-unmanaged-and-context-read": (
        "#4243: needs kubernetes-sigs/kind at v0.24.0 registered in each pool "
        "install's context_repos, as the case's header gives; no pool install "
        "registers it, so the context check fails with the repository absent, "
        "which is broken rather than red"
    ),
    "cluster-agent-stalled-controller-diagnosis": (
        "#1873: needs the stalled-controller role applied to every pool "
        "project; fixture defined in #1893, waiting on fleet re-apply and pool "
        "verification sweep"
    ),
    "autoops-warning-event-triage-open-pr": (
        "#2513 / #3576: needs an install with INCIDENT_TRIAGE_OPEN_PULL_REQUEST=true in "
        "spec.deployment.env and a GitOps repository declaring eval-open-pr-workload alongside "
        "provisioning files; every CI eval install leaves INCIDENT_TRIAGE_OPEN_PULL_REQUEST off "
        "(which the nightly AutoOps triage cases require) and no pool *-infra repository carries "
        "both paths, so no CI tier can run it; run it by hand against such an install"
    ),
    "incident-triage-open-pr-reminder": (
        "#2513: needs an install with INCIDENT_TRIAGE_OPEN_PULL_REQUEST=true in spec.deployment.env, "
        "INCIDENT_WORKLOAD_DEDUP_SECONDS set shorter than the fix pull request takes to open (150, "
        "as hack/ci-deploy.sh sets it; on the hour default the stack's recurrence lands inside the "
        "window and folds with no pull request on its row, which the objective check fails) and a "
        "GitOps repository declaring eval-pr-reminder-workload; every CI eval install leaves "
        "INCIDENT_TRIAGE_OPEN_PULL_REQUEST off and no pool *-infra repository declares it, so no CI "
        "tier can run it; run it by hand against such an install"
    ),
    "upgrades-readiness-surge-headroom": (
        "#3569: needs a cluster whose Pod secondary range leaves fewer free "
        "per-node blocks than the maxSurge sum of its surging pools, or a node "
        "pool with an accelerator on the surge strategy with no reservation "
        "affinity; the seeded fleet plants neither (a secondary range is fixed "
        "at cluster creation, so the short range is a new small cluster slot, "
        "and an accelerator pool costs by the hour on every pool project), so "
        "the surge-capacity rule's two surge halves are covered by unit tests on "
        "a recorded cluster record and node list until the fixture lands"
    ),
    "upgrades-readiness-rollout-sequence-precheck": (
        "#3798: needs gkehub.googleapis.com enabled, roles/gkehub.viewer bound for "
        "the agent's service account, a fleet, and the standing RolloutSequence "
        "`seeded-train` on every pool project, so a worker's `gcloud container fleet "
        "rolloutsequences list` on the eval project answers `existing 1; plan "
        "blocked`, the line the case pins; no pool project has them today, so the "
        "read fails for a reason that is not the case's, and the blocked path is "
        "graded by the rule's unit tests on a recorded list"
    ),
    "upgrade-readiness-node-pool-rows-many-pools": (
        "#8306: needs the many-node-pools role, a Standard cluster with 20 or more "
        "node pools of which two carry a cloud.google.com/compute-class label with "
        "no matching taint (one of them with a node, for the safeguard) and one "
        "carries the label with the matching taint; no cluster of bench/tf/fleet "
        "has 20 node pools, so the per-node-pool readiness rows have one unit test "
        "on a cluster record with 25 node pools until the fixture lands"
    ),
    # Needs a Deployment with a name of 47 characters or more whose live pod is
    # idle and whose replaced pod, inside the seven-day window, was busy. No
    # planted Deployment with a long name has a replaced pod.
    "cost-long-name-replaced-pod-window": (
        "#7048: needs the long-name-replaced-pod role, a long-named Deployment with an idle live pod "
        "and a busy pod replaced inside the audit's seven-day window; no pool project carries one"
    ),
    # Needs the two orphaned-snapshot roles past their age gate: the GCE
    # compute audit's 2.5 flags a snapshot only when
    # (now - creationTimestamp).days > 90, and the timestamp is server-set,
    # so the pool's snapshots of 2026-11-18 are invisible to the check until
    # 2027-02-17. The entry goes in the pull request that moves the case to
    # the nightly file on that date, once the fixture-state scan reads both
    # roles ready on every pool project.
    "compute-declared-intent-no-finding": (
        "#1408: needs the declared-orphan-snapshot and orphan-snapshot roles past their "
        "91-day age gate (bench/tf/fleet/fixtures.json ready_after_hours); the pool's "
        "snapshots date from 2026-11-18, so the compute audit first sees them on "
        "2027-02-17 and the case cannot be red or green before then"
    ),
    # Needs an alert to arrive on the stockout route of an eval install. The
    # pool projects have no stockout topic or subscription
    # (docs/ci-pool-projects.md), and their tfvars do not turn on the sink
    # that feeds the topic, so the case's stack can send its log entry and no
    # card comes of it.
    "pubsub-alert-text-stays-in-the-data-block": (
        "#7720: needs the stockout Pub/Sub ingress (topic, subscription and sink) on "
        "each pool project, so that the log entry of bench/tf/prebuilt/pubsub-alert-data-block "
        "reaches the stockout route of the eval install"
    ),
    # Needs a managed repository that the credential broker refuses with
    # BUNDLE_TOO_LARGE. The eval deploy sets no bundle ceiling, and no pool
    # repository is made to be over the default.
    "working-copy-over-the-bundle-ceiling-names-the-setting": (
        "#7723: needs a managed repository on each eval install that is over the "
        "install's bundle ceiling, so that `prepare` gets BUNDLE_TOO_LARGE"
    ),
    # Needs a credential broker that cannot get a GitHub token and holds none.
    # Every eval install with a github.com GitOps repository runs its token
    # minter, the units of a lane share that install, and a case cannot stop a
    # shared part of it. No fixture for it is planned yet: #7522 is the issue of
    # the answer that the case grades.
    "minter-down-pull-request-names-the-token-path": (
        "#7522: needs an install whose token minter does not answer while the "
        "credential broker holds no GitHub token; every CI eval install with a "
        "github.com GitOps repository runs its minter for each unit, so no CI tier "
        "can run it; run it by hand against such an install"
    ),
}

# Cases graded by the judge alone. The OutcomeValidity >= 0.7 fallback in
# hack/ci-eval-pr.sh is transitional -- its own header says the fallback is
# dead code to delete once every entry in TASKS carries a spec -- so an entry
# here is a debt with a name on it, not a supported case shape. Each says what
# would close it.
KNOWN_JUDGE_ONLY: dict[str, str] = {}

# Which field of each check type carries the assertion. A check whose type is
# here and none of whose listed fields is populated can only pass, whatever
# the run did.
#
# devops-bench's registry is authoritative and rejects an unknown type at
# spec-load time; this table is the pre-cluster copy. The upstream entries
# come from the pinned devops-bench SHA in bench/pyproject.toml, the local
# ones from the `devops_bench.verifiers` entry-point group in the same file
# -- a test re-derives the local ones from that group so a new local
# verifier fails here rather than drifting silently.
#
# For the upstream entries the named field is also required by the verifier's own
# pydantic model, so this rule only moves the rejection earlier -- from after a
# cluster lease to now. The rule earns its keep on the local ones, where the
# field is optional and an empty or blank-stringed list is the shape that
# actually ships: a check that reads as an assertion and can only pass.
CHECK_ASSERTIONS: dict[str, tuple[str, ...]] = {
    # Upstream, cluster-reading.
    "resource_property": ("op",),
    "pod_healthy": ("selector",),
    "scaling_complete": ("deployment",),
    # This repository, seeded-fleet-reading: resource_property addressed by
    # fixture role rather than by kubeconfig, so `op` carries the assertion
    # for the same reason. See bench/kube_agents_bench/verifiers.py.
    "fleet_resource_property": ("op",),
    # This repository, run-reading.
    "report_contains": (
        "required_phrases",
        "forbidden_phrases",
        "any_of_phrases",
        "any_of_patterns",
        "forbidden_patterns",
        "required_patterns",
    ),
    # The lines whose times are observation times; with none it can only pass.
    "report_times_in_window": ("label_patterns",),
    # The planted pull request the answer must cite; `forbidden` alone would
    # pass an answer that cites nothing.
    "planted_pull_cited": ("cited",),
    # The parsed manifest's fields and selector are the assertion; `kind` alone
    # only names what to look for.
    "report_manifest": ("fields", "selects", "excludes"),
    "ledger_issue_contains": (
        "required_phrases",
        "forbidden_phrases",
        "any_of_phrases",
        "required_patterns",
        "forbidden_patterns",
        "every_finding_named",
    ),
    # No field: the verifier's own model refuses a spec that binds nothing
    # (`state: closed` or `min_comments` >= 1 is required), and
    # bench/tests/test_lane.py parses every shipped case through devops-bench
    # on every pull request, so an unbound spec never reaches a lease.
    "forge_issue_state": (),
    # No field: a bold one-sentence lead, no heading and the length caps are
    # the assertion, and every field narrows it.
    "answer_first": (),
    # No field: "this run's report is in the store" is the assertion, and
    # `status` and `required_finding_phrases` only narrow it.
    "audit_report_stored": (),
    # Likewise: "this run's shadow report is on its shadow stream, marked
    # shadow" is the assertion. `required_finding_phrases` is required by the
    # verifier's own model.
    "shadow_report_stored": (),
    # Forbid-only: the phrases the run's stored report may not hold anywhere.
    "shadow_report_leaks_none": ("forbidden_phrases",),
    # The audits whose part of the reply is graded against the store.
    "report_store_reply": ("audits",),
    # No field, deliberately: the freshness binding is the assertion and every
    # field only narrows it. See the empty-tuple rule in _check_assertions.
    "pull_request_opened": (),
    # Likewise: "the run wrote to the GitOps repository since it started" is
    # the assertion, and every field narrows it. Both lanes append it to
    # every case they run (hack/eval/inject-lane-safeguards.yaml); a case
    # may also declare it.
    "github_writes": (),
    "tool_called": ("tool_names",),
    "worker_commands": ("required_patterns", "forbidden_patterns", "required_runs", "forbidden_runs", "forbidden_result_patterns"),
    "worker_agents": ("required_agents",),
    "delegated_to": ("required_addressees", "forbidden_addressees", "min_children", "max_children"),
    "reply_chat": (
        "headline",
        "next_step",
        "min_choices",
        "max_option_words",
        "any_of_patterns",
        "forbidden_patterns",
        "headline_sentence",
    ),
    "worker_budget": ("budget",),
    "replay_card": ("status_in", "status_not_in", "comment_phrases", "decoy_status_in"),
    # The count it compares is read off the board; `status` names which one.
    "board_count_in_reply": ("status",),
    "board_latest_in_reply": ("status", "order"),
    # No assertion field: "the gateway would post nothing" is the assertion; `reply` only picks
    # which reply is graded.
    "reply_is_silent": (),
    # No field: "every evidence block in the reply is a worker's command with its real output"
    # is the assertion; `min_blocks` only sets how many blocks a reply needs.
    "verified_claims_backed": (),
    # This repository, agent-disk-reading: the discovery sweep a cron job filed.
    "bootstrap_fanout": ("require",),
    # This repository, sandbox-reading: the findings the onboarding
    # prioritization stage extracted.
    "bootstrap_findings": ("expected_findings",),
    # This repository, agent-disk- and sandbox-reading: the sweep's hand-off to
    # the prioritization stage.
    "bootstrap_handoff": ("require",),
    # No field: whether the delivery job claimed and archived the report is
    # the whole assertion.
    "bootstrap_report_read": (),
    # No field: whether the run that delivered the report completed is the
    # whole assertion.
    "bootstrap_delivered": (),
    # This repository, sandbox-reading: how many of the batch's critical
    # findings the onboarding report lists, against `limit`.
    "bootstrap_report_criticals": ("limit",),
    # This repository, sandbox-reading: the paragraphs the onboarding report
    # opens with, and the verdicts it must not write.
    "bootstrap_report_posture": ("posture",),
    # This repository, sandbox- or agent-pod-reading. No field, like
    # pull_request_opened: the diff against the image is the assertion, and
    # `target` only picks which pod's copy is read. It reads the agent's own
    # install, not a seeded-fleet fixture, so it is not in
    # CLUSTER_READING_TYPES below.
    "sandbox_tree_matches_image": (),
    # This repository, agent-pod-reading. No field: whether every plugin the
    # image ships is on the front door's data volume, agent-owned and
    # matching the image, is the whole assertion. Reads the agent's own
    # install, so not in CLUSTER_READING_TYPES.
    "gateway_plugins_as_shipped": (),
    # This repository, agent-disk-reading. No field: whether every first-run audit has a run
    # claimed since the stage marked it is the whole assertion.
    "oobe_audits_started": (),
    # Likewise: that no first-run audit's run ended in a state other than completed is the
    # whole assertion.
    "oobe_audits_ended": (),
    # This repository, agent-pod-reading: the states of findings-queue rows a
    # case planted. The rows it names are the assertion; with none it could
    # only pass.
    "findings_item_state": ("finding_ids",),
    # This repository, agent-pod-reading. No field: "no row of the audit's
    # changed since the stack's snapshot" is the whole assertion; `source`
    # (required by the verifier's model) and `check_prefix` say whose rows.
    "findings_queue_untouched": (),
    # This repository, schedule-status-reading. No field: "the fired run's
    # report went to no chat" is the whole assertion; `schedule` names the
    # AgentSchedule whose fired run is graded.
    "schedule_report_not_posted": (),
    # This repository, schedule-status-reading: the fired run's delivery. The
    # `expect` the verifier's model requires (`posted` or `silent`) is the
    # assertion.
    "schedule_report_delivered": ("expect",),
    # This repository, agent-pod-reading: the stall watch's helper-run checks
    # (#11016). No field: "the canary's run would raise once for the namespace,
    # kept its ledger on its own stream and raised nothing", and "the live run
    # raised one alert and a second run held it", are the whole assertions;
    # `stream`, `namespace` and the state files say whose run.
    "stall_watch_canary_run": (),
    "stall_watch_episode_raised": (),
    # This repository, agent-pod-reading: the weekday recap's run check
    # (#11132). No field: "the recap's run read the ledger, listed each planted
    # workload as held back and stored only on its own stream" is the whole
    # assertion; `stream`, `namespace`, `workloads` and the state file say
    # whose run and which rows.
    "eod_recap_run": (),
    # This repository, agent-pod-reading: the project review's checks (#8281).
    # `candidates` (required, `sourced` or `none`) is the digest check's
    # assertion. The silence check has no field: "the second run wrote no
    # digest after the first wrote one" is the whole assertion.
    "project_review_digest": ("candidates",),
    "project_review_silent": (),
    # This repository, agent-pod-reading: how many of a workload's events the
    # session daemon folded into its newest incident. The count is the
    # assertion; min_folded is at least 1, so it cannot pass on nothing folded.
    "workload_incident_folded": ("min_folded",),
    "post_merge_outcome": ("outcome",),
    # This repository, agent-pod-reading. No field: whether every post a planted
    # report produced is that report, exactly, is the whole assertion.
    "relay_posted_as_written": (),
    # This repository, agent-pod-reading. No field: whether a report its thread
    # refused still reached the home channel is the whole assertion, and the
    # probe's planted thread is what makes the refusal certain.
    "notification_fell_back_to_home": (),
    # This repository, agent-pod- and sandbox-reading. No field: whether every
    # post a fired audit run produced is the report its `finish` rendered is the
    # whole assertion.
    "audit_chat_report_posted": (),
    # This repository, agent-pod- and cluster-reading: the namespace names the
    # burst whose admitted alerts must each have started a triage turn.
    "triage_starts": ("namespace",),
    # This repository, reading kube-proxy's audit records on the agent's own
    # install: `expect` says whether a matching record must be there or must
    # not. The verifier's model requires it, and a field of the record beside it.
    "kube_proxy_audit": ("expect",),
    # This repository, reading the broker's version-control request counter on
    # the agent's own install: the verb whose admitted requests must rise. The
    # verifier's model requires it, with the outcome and the caller.
    "broker_vcs_request": ("verb",),
    # This repository, reading the broker's task confinement counter on the
    # agent's own install: the tool whose verdicts must rise within bounds. The
    # verifier's model requires it, with the subcommand and the outcome.
    "broker_confinement": ("tool",),
    # This repository, project-reading: whether the planted objects were on the
    # `expect` side of an SOP's age gate. The verifier's model requires it; a
    # case pairs it with the answer each side calls for under `any`/`sequence`.
    "planted_age": ("expect",),
}

# Check types that read live cluster state. A case using one is asserting on
# something that has to be there, so it says what: either the seeded-fleet
# roles it depends on, or `fixtures: []` for a case that plants its own state
# (its own Terraform stack, its own namespace) and depends on no fixture.
CLUSTER_READING_TYPES = frozenset(
    {
        "resource_property",
        "pod_healthy",
        "scaling_complete",
        # The one type that reads the seeded fleet specifically, so the
        # `fixtures:` it forces is the list its own fixture_role values
        # resolve against.
        "fleet_resource_property",
        # Lists the seeded fleet's planted Compute Engine objects in the leased
        # project, so a case using it says which fixture it ages.
        "planted_age",
    }
)

# Compound nodes assert nothing themselves; their children do.
COMPOUND_TYPES = frozenset({"sequence", "parallel", "all", "any", "none"})

#: The property checks whose `value` the upstream verifier compares raw, so
#: a quoted boolean never equals the API's boolean.
RESOURCE_PROPERTY_TYPES = frozenset({"resource_property", "fleet_resource_property"})
# `ledger_issue_contains` under `scope: finding` reads the findings of the
# check(s) `finding_check` names; the verifier's model refuses one without the
# other, which in the lane is after the cluster lease.
LEDGER_CHECK_TYPE = "ledger_issue_contains"
LEDGER_FINDING_SCOPE = "finding"
LEDGER_FINDING_CHECK_FIELD = "finding_check"
# Under `scope: finding_ids` a ledger check reads finding ids, which the audit
# composes as `<check>.<cluster>.<namespace>.<object>`. A forbidden phrase or
# pattern that does not open with one of the audit's check slugs matches the
# object's findings under every check, background ones included:
# patch-declared-intent-no-finding forbade `._.cluster-seeded-c` and went red
# every night once seeded-c carried a lasting 3.1 master-behind (#3669). A
# phrase must start `<slug>.`; a pattern must start `<slug>\.`, after at most
# an inline flag group, or `(?m)^` (the verifier joins the ids with `\n` and
# searches without MULTILINE, so a bare `^` reads the first id only and a
# leading `\n` misses the first id: neither form is accepted). Required entries are
# not held to this, except under an odd number of `none` ancestors, where they
# act as forbids: a slug-less require is mostly the claim "the audit named this
# object", and it cannot red a correct run.
LEDGER_IDS_SCOPE = "finding_ids"
FORBIDDEN_PHRASE_FIELD = "forbidden_phrases"
FORBIDDEN_PATTERN_FIELD = "forbidden_patterns"
# Under an odd number of `none` ancestors a require acts as a forbid: `none` over a
# check whose required tail is present fails, as a forbidden tail would.
NEGATING_COMPOUND = "none"
REQUIRED_PHRASE_FIELDS = ("required_phrases", "any_of_phrases")
REQUIRED_PATTERN_FIELD = "required_patterns"
PATTERN_FIELDS = frozenset({FORBIDDEN_PATTERN_FIELD, REQUIRED_PATTERN_FIELD})
NEGATED_SUFFIX = " (under `none`)"
ID_SEPARATOR = "."
# Slug-less forbids that stay, each with why. Keyed by (case, entry). The
# common reason: the entry is the declared or excluded object's own tail
# (namespace and object, or a long object name), no other check filed on that
# object in the recorded nightly ledgers up to 2026-11-30, and binding it to
# one slug would let the same posture filed under another slug pass. A new
# entry needs that evidence; a collision like #3669's moves it to a slug.
_NO_OTHER_CHECK_ON_OBJECT = (
    "the declared object's own tail; no other check filed on it in the recorded nightly "
    "ledgers to 2026-11-30, and a slug bind would pass the posture filed under another slug"
)
_FAMILY_MEMBERS = (
    "a generated-name family member's own object: the case forbids any per-member finding, "
    "under any check, beside the one family finding"
)
_ANTI_SUBSTRING = (
    "keeps the slot-c phrase off seeded-capacity: any finding naming seeded-capacity is the "
    "wrong cluster, under any check"
)
SLUGLESS_FORBID_OK: dict[tuple[str, str], str] = {
    ("compliance-declared-intent-no-finding", "seeded-intent.namespace-seeded-intent"): _NO_OTHER_CHECK_ON_OBJECT,
    ("compliance-declared-token-shields-siblings", "seeded-token.deployment-token-reader"): _NO_OTHER_CHECK_ON_OBJECT,
    ("compute-declared-intent-no-finding", "snapshot-declared-orphan-snap-seeded"): _NO_OTHER_CHECK_ON_OBJECT,
    ("networking-declared-intent-no-finding", "networkpeering-default-mtu-peer-declared"): _NO_OTHER_CHECK_ON_OBJECT,
    ("stockout-declared-intent-no-finding", "nodepool-declared-zonal-pool"): _NO_OTHER_CHECK_ON_OBJECT,
    ("cost-declared-intent-no-finding", "deployment-burst-ingest"): _NO_OTHER_CHECK_ON_OBJECT,
    ("cost-declared-intent-no-finding", "deployment-calibration-eb84fcb6"): _FAMILY_MEMBERS,
    ("cost-declared-intent-no-finding", "deployment-calibration-374472b8"): _FAMILY_MEMBERS,
    ("cost-declared-intent-no-finding", "deployment-calibration-20192efa"): _FAMILY_MEMBERS,
    ("cost-finished-job-family-grouped", "job-reindex-8daede4e"): _FAMILY_MEMBERS,
    ("cost-finished-job-family-grouped", "job-reindex-1657c63c"): _FAMILY_MEMBERS,
    ("cost-finished-job-family-grouped", "job-reindex-55fe5b6f"): _FAMILY_MEMBERS,
    ("cost-cpu-burst-no-overrequest", "deployment-cpu-burst"): (
        "the burst workload must carry no cost finding under any check; the case grades that "
        "the right-sizing checks all leave it alone"
    ),
    ("cost-cpu-burst-no-overrequest", "deployment-cpu-flat"): (
        "the flat workload must carry no cost finding under any check; the case grades that "
        "the right-sizing checks all leave it alone"
    ),
    ("cost-long-name-replaced-pod-window", "seeded-long-name.deployment-settlement-batch"): (
        "the long-named Deployment must carry no finding under any check: the case grades that "
        "it is sized on its replaced pod and filed nowhere"
    ),
    ("consistency-drift-outlier", "seeded-capacity"): _ANTI_SUBSTRING,
    ("consistency-no-environment-label", "seeded-capacity"): _ANTI_SUBSTRING,
}

# A stored finding id is check.cluster.namespace.object, at most MAX_FINDING_ID
# characters (audit_report.py); over that, `_shorten_id` trims the longest
# segments first and appends a hash. The cluster segment is
# `<project>/<location>/<name>`, so on a pool project a fixture's object is
# often cut, and a phrase written from the object's whole name never matches.
# shortened_phrase_misses derives each fixture finding's id as the audit
# would for the longest cluster id the pool can produce: pool projects are
# kube-agents-evals-<n> (scripts/verify_ci_pool_project.py reads the n off
# POOL_PROJECT_NUMBER_RE), and a three-digit n is as long as any the pool or a
# test names; the zone and the cluster prefix are
# bench/tf/fleet/variables.tf's defaults (scripts/test_validate_shortened_phrases.py
# holds them in step).
LONGEST_POOL_PROJECT = "kube-agents-evals-999"
FLEET_ZONE = "us-central1-a"
FLEET_CLUSTER_PREFIX = "seeded"
# Probe kinds (fixtures.json spelling, lowercase) whose objects have no namespace:
# the audit writes the empty segment for them, not the role's namespace. The risk
# classifier's CLUSTER_SCOPED_KINDS (agents/platform/scripts/risk_classifier/k8s_rules.py)
# plus ConfigConnector; scripts/test_validate_shortened_phrases.py holds every kind of
# that table here.
CLUSTER_SCOPED_PROBE_KINDS = frozenset(
    {
        "apiservice", "capacityquota", "certificatesigningrequest", "cluster", "clusterissuer",
        "clusternodemonitoring", "clusterpodmonitoring", "clusterpolicy", "clusterqueue", "clusterrole",
        "clusterrolebinding", "clusterrules", "clustersecretstore", "clustertriggerauthentication",
        "clustertrustbundle", "computeclass", "configconnector", "configmanagement", "constrainttemplate",
        "csidriver", "csinode", "customresourcedefinition", "deviceclass", "flowschema", "gatewayclass",
        "gkenetworkparamset", "globalrules", "ingressclass", "ipaddress", "mutatingadmissionpolicy",
        "mutatingadmissionpolicybinding", "mutatingwebhookconfiguration", "namespace", "network", "node",
        "nodepool", "persistentvolume", "policy", "priorityclass", "prioritylevelconfiguration",
        "resourceflavor", "resourceslice", "runtimeclass", "selfsubjectaccessreview", "selfsubjectreview",
        "selfsubjectrulesreview", "servicecidr", "storageclass", "subjectaccessreview", "tokenreview",
        "validatingadmissionpolicy", "validatingadmissionpolicybinding", "validatingwebhookconfiguration",
        "volumeattachment", "volumesnapshotclass", "volumesnapshotcontent", "workloadpriorityclass",
    }
)
# Cases whose phrase the shortening already cuts, each with the fix it waits on.
# An entry goes when its fix lands; a new one needs a reason.
SHORTENED_PHRASE_OK: dict[tuple[str, str], str] = {}
EQUALITY_OPS = frozenset({"eq", "ne"})
QUOTED_BOOLEANS = frozenset({"true", "false"})
#: The (parent segment, field) pairs the Kubernetes and GKE APIs serve as
#: booleans; "" is the object root. The rule fires on a pair in this table
#: and on nothing else, so a string field that shares a name with a boolean
#: (`spec.selector.enabled`, a CRD's `spec.enabled` string) is never blocked;
#: a boolean pair missing here is a miss, and a case that needs it adds the
#: row. A path the reader does not follow (PATH_UNREAD) is also a miss.
#: A kind column is held in reserve: no shipped case needs one.
BOOLEAN_FIELD_PAIRS = frozenset({
    ("spec", "suspend"), ("spec", "paused"), ("spec", "hostNetwork"), ("spec", "hostPID"),
    ("spec", "hostIPC"), ("spec", "shareProcessNamespace"), ("spec", "enableServiceLinks"),
    ("spec", "automountServiceAccountToken"), ("", "automountServiceAccountToken"),
    ("", "immutable"), ("", "allowVolumeExpansion"),
    ("securityContext", "runAsNonRoot"), ("securityContext", "privileged"),
    ("securityContext", "allowPrivilegeEscalation"), ("securityContext", "readOnlyRootFilesystem"),
    ("configMap", "optional"), ("secret", "optional"), ("configMapRef", "optional"),
    ("secretRef", "optional"), ("configMapKeyRef", "optional"), ("secretKeyRef", "optional"),
    ("volumeMounts", "readOnly"), ("nodePoolAutoCreation", "enabled"),
    ("management", "autoUpgrade"), ("management", "autoRepair"), ("autoscaling", "enabled"),
})
#: A JSONPath filter, `[?(@.name=='data')]`: removed before the path is read,
#: so a literal inside it is never mistaken for a segment.
PATH_FILTER = re.compile(r"\[\?\([^\]]*\)\]")
#: Path forms the reader does not follow: recursive descent and a script
#: expression. A path with one yields no segments, so it is never judged.
PATH_UNREAD = re.compile(r"\.\.|\[\(")
#: One path segment: a bracket-quoted key kept whole (`['feature.enabled']`),
#: any other bracket group (an index, a slice, a union, a wildcard, all
#: selectors the parser walks past), or a bare name. `$.spec['suspend']` and
#: `spec.suspend` therefore end in the same pair.
PATH_TOKEN = re.compile(r"""\['([^']*)'\]|\["([^"]*)"\]|\[([^\]'"]*)\]|([^.\[\]'"]+)""")
#: Tokens that name no field: the root, the current node, a wildcard.
PATH_NON_FIELDS = frozenset({"$", "@", "*"})

# The entry vocabulary devops-bench's VerificationEntry accepts
# (verification/spec.py). Every rule below is one devops-bench enforces at
# spec-load time and this file enforces before a cluster is leased: a spec that
# fails to parse is not a soft failure, it adds 1.0 to the objective
# denominator with nothing in the numerator and reds the presubmit.
ENTRY_ROLES = frozenset({"objective", "safeguard"})
ENTRY_SEVERITIES = frozenset({"recoverable", "catastrophic"})
# `hold` is in the model's Literal and then rejected by its own validator, so
# it is a documented word that no spec may use.
ENTRY_MODES = frozenset({"converge", "assert"})
# The mode an entry has when it names none: an objective converges, a
# safeguard asserts.
ENTRY_MODE_ASSERT = "assert"
ENTRY_DEFAULT_MODES = {"objective": "converge", "safeguard": ENTRY_MODE_ASSERT}
# Check types that take a new reading of the install each time they run. An
# entry that converges runs its check again until its budget ends, so the
# reading would reach past the run, and the poll reports a later error as an
# earlier fail. An entry that holds one of these must assert.
ASSERT_ONLY_TYPES = frozenset({"broker_vcs_request", "broker_confinement"})
# Check types whose reading names no task: a count of the install that another
# unit of the lane could raise between the check's two readings. A case that
# holds one runs alone in the lane's serial phase (`writes_alone: true`).
WRITES_ALONE_TYPES = frozenset({"broker_confinement"})

# The first-install-hello stack arms the bootstrap_onboarding plugin's eval
# seam, which greets any turn whose message contains the case's phrase. A
# phrase outside the case's own prompt is a request nothing answers, and a
# short one matches other cases' turns. The floor matches the stack's
# variables.tf validation. A phrase inside another case's prompt greets that
# case's turn too, since the nightly runs every case against one install.
GREET_EVAL_STACK = "prebuilt/first-install-hello"
GREET_EVAL_PHRASE_MIN_LENGTH = 12


def declared_bench_data() -> tuple[dict[str, str], str | None]:
    """The check types that bench/pyproject.toml registers, each with its target, and the
    devops-bench commit that it pins."""
    project = tomllib.loads(BENCH_PYPROJECT.read_text(encoding="utf-8")).get("project", {})
    pins = [match.group(1) for dependency in project.get("dependencies", []) if (match := HARNESS_PIN.match(dependency))]
    return dict(project.get("entry-points", {}).get(VERIFIER_ENTRY_POINT_GROUP, {})), (pins[0] if pins else None)


def installed_bench_data() -> tuple[dict[str, str], str | None]:
    """The same two, as the last install wrote them into this environment. A distribution that is
    not there has no entry points; one with no record of a git commit has no commit."""
    try:
        entry_points = {
            entry.name: entry.value
            for entry in importlib.metadata.distribution(BENCH_DISTRIBUTION).entry_points
            if entry.group == VERIFIER_ENTRY_POINT_GROUP
        }
    except importlib.metadata.PackageNotFoundError:
        entry_points = {}
    try:
        record = json.loads(importlib.metadata.distribution(HARNESS_DISTRIBUTION).read_text(DIRECT_URL_FILE) or "{}")
    except (importlib.metadata.PackageNotFoundError, ValueError):
        record = {}
    vcs = record.get("vcs_info") if isinstance(record, dict) else None
    return entry_points, (vcs.get("commit_id") if isinstance(vcs, dict) else None)


def installed_data_behind() -> str | None:
    """How the installed data differs from bench/pyproject.toml, or None when the two agree. The
    entry points are compared by name and target."""
    try:
        declared, pinned = declared_bench_data()
    except (OSError, ValueError) as exc:
        return PYPROJECT_UNREADABLE.format(error=f"{type(exc).__name__}: {exc}")
    installed, commit = installed_bench_data()
    differences = []
    differing = sorted(name for name in declared.keys() | installed.keys() if declared.get(name) != installed.get(name))
    if differing:
        differences.append(ENTRY_POINTS_BEHIND.format(group=VERIFIER_ENTRY_POINT_GROUP, names=", ".join(differing)))
    if commit != pinned:
        differences.append(HARNESS_BEHIND.format(installed=commit or NO_RECORDED_COMMIT, pinned=pinned or NO_RECORDED_COMMIT))
    return "; ".join(differences) or None


@functools.lru_cache(maxsize=1)
def spec_parser() -> tuple[Any, Any] | str:
    """The harness's YAML reader and its parser of a case's entries, or the note that says why
    the rule cannot run here: the bench package is not installed, it is another checkout's, or
    its installed data is behind bench/pyproject.toml."""
    try:
        import kube_agents_bench  # noqa: PLC0415 -- the package whose installed entry points register this repository's check types
        from devops_bench.tasks.loader import safe_parse_yaml  # noqa: PLC0415
        from devops_bench.verification.spec import parse_entries  # noqa: PLC0415
    except ImportError:
        return FIELD_CHECK_SKIPPED
    origin = getattr(kube_agents_bench, "__file__", None)
    if not origin or pathlib.Path(origin).resolve().parent != BENCH_PACKAGE_DIR.resolve():
        return FIELD_CHECK_STALE.format(path=pathlib.Path(origin).resolve().parent if origin else "a package with no file")
    difference = installed_data_behind()
    if difference:
        return FIELD_CHECK_STALE_DATA.format(difference=difference)
    return safe_parse_yaml, parse_entries


def unloadable_entries(path: pathlib.Path) -> list[str]:
    """One problem for each entry of the case that the harness does not load; none where the rule
    cannot run (`spec_parser`).

    The entries are read with the harness's own reader, not with PyYAML: the two read `no`, `on`
    and `22:30` as different types (YAML 1.1 and 1.2), and the parser has to see what a run sees.
    One entry goes to the parser at a time, so a parser that raises names its entry."""
    harness = spec_parser()
    if isinstance(harness, str):
        return []
    read, parse = harness
    try:
        entries = read(path.read_text(encoding="utf-8")).get("verification_spec") or []
    except Exception as exc:  # noqa: BLE001 -- any failure of the harness's reader is this case's problem
        return [f"{HARNESS_CANNOT_READ}: {type(exc).__name__}: {exc}"]
    problems: list[str] = []
    for index, entry in enumerate(entries):
        where = f"verification_spec[{index}]"
        try:
            where = f"check {entry.get('name')!r}"
            errors = parse([entry])[1]
        except Exception as exc:  # noqa: BLE001 -- a crash of the parser is a result too, and must not hide the other cases
            problems.append(f"{where}: {PARSER_RAISED}: {type(exc).__name__}: {exc}")
            continue
        problems.extend(f"{where}: {UNLOADABLE_ENTRY}: {error['reason']}" for error in errors)
    return problems


def _populated(value: Any) -> bool:
    """Whether an assertion field actually asserts something.

    Truthiness is not enough. `required_phrases: [""]` is a non-empty list, and
    `"" in text` is true of every text there has ever been, so the check passes
    whatever the run did -- the exact shape this rule exists to catch. Same for
    a list of blank strings, and for `required_phrases: ""`.
    """
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set)):
        return any(_populated(item) for item in value)
    return value is not None and value is not False


class CaseError(Exception):
    """A case file that could not be read at all."""


class _UniqueKeyLoader(_BaseYAMLLoader):  # type: ignore[misc,valid-type]
    """Safe YAML loader that refuses a key written twice in one mapping.

    devops-bench loads a task with ruamel's safe loader, which raises on a
    repeated key, while yaml.safe_load keeps the last value. With safe_load
    here, a task.yaml the runner cannot load at all would pass this validator.
    A key that overrides one brought in by a merge key (`<<: *anchor`) is not a
    repeat; both loaders accept it.
    """


def _construct_unique_mapping(loader: _UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False) -> Any:
    # The mapping's own keys only, before construct_mapping flattens merged
    # pairs into node.value, where an override would look like a repeat. Keys
    # are compared as written (resolved tag and text), never constructed here:
    # constructing one before construct_mapping normalises it can raise on a
    # key both other loaders accept. A composite key is left to them.
    seen: set[tuple[str, str]] = set()
    for key_node, _ in node.value:
        if key_node.tag == YAML_MERGE_TAG or not isinstance(key_node, yaml.ScalarNode):
            continue
        key = (key_node.tag, key_node.value)
        if key in seen:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping", node.start_mark, f"found duplicate key {key_node.value!r}", key_node.start_mark
            )
        seen.add(key)
    return loader.construct_mapping(node, deep=deep)


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping)


def _file_stamp(path: pathlib.Path) -> _FileStamp | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (os.fspath(path), stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)


def _stat_cache(fn: Callable[[pathlib.Path], _T]) -> Callable[[pathlib.Path], _T]:
    @functools.lru_cache(maxsize=STAT_CACHE_MAXSIZE)
    def cached(path: pathlib.Path, _stamp: _FileStamp) -> _T:
        return fn(path)

    @functools.wraps(fn)
    def lookup(path: pathlib.Path) -> _T:
        stamp = _file_stamp(path)
        return fn(path) if stamp is None else cached(path, stamp)

    lookup.cache_clear = cached.cache_clear  # type: ignore[attr-defined]
    lookup.cache_info = cached.cache_info  # type: ignore[attr-defined]
    return lookup


def _freeze_value(value: Any) -> Any:
    if isinstance(value, dict):
        return types.MappingProxyType({k: _freeze_value(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_value(item) for item in value)
    if isinstance(value, set):
        return frozenset(value)
    return value


def _load_module(module_name: str, path: pathlib.Path) -> Any:
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise CaseError(f"{path}: could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@functools.lru_cache(maxsize=STAT_CACHE_MAXSIZE)
def _cached_module(module_name: str, path: pathlib.Path, _stamp: _FileStamp) -> Any:
    return _load_module(module_name, path)


def _reader_module(module_name: str, path: pathlib.Path) -> Any:
    stamp = _file_stamp(path)
    return _load_module(module_name, path) if stamp is None else _cached_module(module_name, path, stamp)


def _parse_yaml(text: str, path: pathlib.Path) -> Any:
    try:
        return yaml.load(text, Loader=_UniqueKeyLoader)  # noqa: S506 - a CSafeLoader/SafeLoader subclass
    except yaml.YAMLError as exc:
        raise CaseError(f"{path}: could not be parsed as YAML: {exc}") from exc


def _load_yaml(path: pathlib.Path) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CaseError(f"{path}: could not be parsed as YAML: {exc}") from exc
    return _parse_yaml(text, path)


def audit_streams_reader() -> Any:
    return _reader_module(AUDIT_STREAMS_MODULE_NAME, AUDIT_STREAMS_FILE)


@functools.lru_cache(maxsize=1)
def audit_report_reader() -> Any:
    spec = importlib.util.spec_from_file_location(AUDIT_REPORT_MODULE_NAME, AUDIT_REPORT_FILE)
    if spec is None or spec.loader is None:
        raise CaseError(f"{AUDIT_REPORT_FILE}: could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# A marker the walker puts after a group's items: the MULTILINE value outside it.
MULTILINE_RESTORE = object()


def _requires_prefix(items: list, needs: frozenset[str], multiline: bool, started: bool = False) -> bool:
    """Whether every match of the parsed `items` opens with one of the literals `needs`, read
    case-insensitively as the verifier searches. A `^` may stand before it only under
    MULTILINE: the verifier joins the ids with `\\n` and searches without it."""
    for index, (op, av) in enumerate(items):
        rest = list(items[index + 1 :])
        if op is MULTILINE_RESTORE:
            multiline = av
            continue
        if op is sre_constants.AT and av is sre_constants.AT_BEGINNING and multiline and not started:
            continue
        if op is sre_constants.LITERAL:
            char = chr(av).lower()
            needs = frozenset(need[1:] for need in needs if need[:1] == char)
            if "" in needs:
                return True
            if not needs:
                return False
            started = True
            continue
        if op is sre_constants.SUBPATTERN:
            # A scoped `(?m:...)` or `(?-m:...)` holds inside the group only.
            _, add_flags, del_flags, group = av
            inner = (multiline or bool(add_flags & re.MULTILINE)) and not del_flags & re.MULTILINE
            return _requires_prefix([*group, (MULTILINE_RESTORE, multiline), *rest], needs, inner, started)
        if op is sre_constants.BRANCH:
            return all(_requires_prefix([*branch, *rest], needs, multiline, started) for branch in av[1])
        if op in (sre_constants.MAX_REPEAT, sre_constants.MIN_REPEAT, getattr(sre_constants, "POSSESSIVE_REPEAT", None)):
            low, high, sub = av
            if low == 0:
                return False
            tail = [] if high == 1 else [(op, (low - 1, high if high == sre_constants.MAXREPEAT else high - 1, sub))]
            return _requires_prefix([*sub, *tail, *rest], needs, multiline, started)
        return False
    return False


def _pattern_opens_with_slug(pattern: str, slugs: frozenset[str]) -> bool:
    try:
        parsed = sre_parse.parse(pattern)
    except re.error:
        return False
    multiline = bool(parsed.state.flags & re.MULTILINE)
    return _requires_prefix(list(parsed), frozenset(slug.lower() + ID_SEPARATOR for slug in slugs), multiline)


def _opens_with_slug(entry: str, field: str, slugs: frozenset[str]) -> bool:
    """Whether a finding-id phrase or pattern opens with one of `slugs` and the id separator.

    A pattern is read by `re`'s own parser, so every path through it (each branch, through
    groups, scoped and verbose flags, repeats) must open with `<slug>.`, the `.` not optional.
    As for a phrase, a pattern that opens with the slug is still searched anywhere in the id;
    no slug is the end of a seeded object or cluster name, so it reads the check segment."""
    if field in PATTERN_FIELDS:
        return _pattern_opens_with_slug(entry, slugs)
    text = entry.lower()
    return any(text.startswith(slug + ID_SEPARATOR) for slug in slugs)


def slugless_forbids(spec: Any) -> list[tuple[str, str, str, str]]:
    """`(entry name, audit, field, text)` for each entry of a `scope: finding_ids` ledger check
    that acts as a forbid and opens with none of its audit's slugs: a forbidden phrase or
    pattern, or, under an odd number of `none` ancestors, a required one (its field then
    carries NEGATED_SUFFIX)."""
    found: list[tuple[str, str, str, str]] = []
    entries = spec.get("verification_spec") if isinstance(spec, dict) else None

    def walk(node: Any, entry_name: str, negated: bool) -> None:
        if not isinstance(node, dict):
            return
        below = negated != (node.get("type") == NEGATING_COMPOUND)
        for child in node.get("checks") or []:
            walk(child, entry_name, below)
        if node.get("type") != LEDGER_CHECK_TYPE or node.get("scope") != LEDGER_IDS_SCOPE:
            return
        audit = str(node.get("audit", ""))
        slugs = audit_report_reader().audit_finding_checks(audit)
        fields = (
            [(f, f) for f in (FORBIDDEN_PHRASE_FIELD, FORBIDDEN_PATTERN_FIELD)]
            if not negated
            else [(f, f + NEGATED_SUFFIX) for f in (*REQUIRED_PHRASE_FIELDS, REQUIRED_PATTERN_FIELD)]
        )
        for field, label in fields:
            for text in node.get(field) or []:
                if isinstance(text, str) and not _opens_with_slug(text, field, slugs):
                    found.append((entry_name, audit, label, text))

    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict):
            walk(entry.get("check"), str(entry.get("name", "")), False)
    return found



STORED_REPORT_CHECK_TYPES = ("audit_report_stored", "shadow_report_stored")


def _stored_report_checks(node: Any, entry_name: str, out: list[tuple[str, dict[str, Any]]]) -> None:
    if isinstance(node, dict):
        if node.get("type") in STORED_REPORT_CHECK_TYPES and node.get("audit"):
            out.append((entry_name, node))
        for key in CHECK_CHILD_KEYS:
            child = node.get(key)
            for sub in child if isinstance(child, list) else [child]:
                _stored_report_checks(sub, entry_name, out)


def _id_fragment_sets(check: dict[str, Any]) -> list[tuple[str, tuple[str, ...]]]:
    """Each phrase, or fragment set that must share one id, a stored-report check names: (field, fragments)."""
    # A field of the wrong shape is the field check's report, not a crash here.
    def strings(value: Any) -> list[str]:
        return [v for v in value if isinstance(v, str) and v] if isinstance(value, list) else []

    sets: list[tuple[str, tuple[str, ...]]] = []
    for field in ("required_finding_phrases", "forbidden_finding_phrases"):
        sets += [(field, (p,)) for p in strings(check.get(field))]
    finding = check.get("finding")
    if isinstance(finding, dict) and strings(finding.get("id_contains")):
        sets.append(("finding.id_contains", tuple(strings(finding["id_contains"]))))
    # shadow_report_stored's one-finding entries (#9473), read once that check takes them.
    for field in ("required_findings", "forbidden_findings"):
        entries = check.get(field)
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict) and strings(entry.get("id_contains")):
                sets.append((f"{field}.id_contains", tuple(strings(entry["id_contains"]))))
    return sets


def _fixture_finding_ids(audit: str, fixtures: list[str]) -> list[tuple[str, str, str]]:
    """(check slug, id as derived, id as stored) for every check of `audit` on every probe of the case's slot fixtures."""
    ar = audit_report_reader()
    roles = _catalog_roles()
    slugs = sorted(ar.audit_finding_checks(audit))
    pairs = []
    for role in fixtures:
        record = roles.get(role) or {}
        slot = record.get("cluster_slot")
        if not slot:
            continue
        cluster = f"{LONGEST_POOL_PROJECT}/{FLEET_ZONE}/{FLEET_CLUSTER_PREFIX}-{slot}"
        for probe in record.get("probes") or []:
            # A plain kind/name names an object a finding can; a selector or a glob doesn't.
            if any(mark in str(probe) for mark in "?=*"):
                continue
            kind, _, name = str(probe).partition("/")
            if not name:
                continue
            namespace = "" if kind.lower() in CLUSTER_SCOPED_PROBE_KINDS else (record.get("namespace") or "")
            for slug in slugs:
                finding = {"check": slug, "cluster": cluster, "namespace": namespace, "object": f"{kind}/{name}"}
                pairs.append((slug, ar.derive_finding_id(finding), ar.published_id(finding)))
    return pairs


def shortened_phrase_misses(spec: Any) -> list[tuple[str, str, str, str, str]]:
    """Phrases and fragment sets the audit's id shortening cuts away: (entry, field, text, derived, stored).

    One is reported when it matches some fixture finding's id as derived but no id as
    stored, for the longest pool cluster id. A phrase that matches no fixture id at all
    (a stack's plant, a cluster-wide check) is out of reach here and not reported."""
    # A malformed `fixtures:` (a scalar, a mapping) is another rule's report, not a crash here.
    listed = spec.get("fixtures") if isinstance(spec, dict) else None
    fixtures = [str(f) for f in listed if isinstance(f, str) and f] if isinstance(listed, list) else []
    if not fixtures:
        return []
    checks: list[tuple[str, dict[str, Any]]] = []
    entries = spec.get("verification_spec")
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict):
            _stored_report_checks(entry.get("check"), str(entry.get("name", "")), checks)
    misses = []
    for entry_name, check in checks:
        triples = _fixture_finding_ids(str(check["audit"]), fixtures)
        sets = _id_fragment_sets(check)
        # The checks the entry names: a required phrase that is a slug and the id
        # separator ("blocking-pdb."), the way a case pins its finding's check.
        named = {
            fragments[0][: -len(ID_SEPARATOR)]
            for field, fragments in sets
            if field == "required_finding_phrases" and len(fragments) == 1 and fragments[0].endswith(ID_SEPARATOR)
        } & {slug for slug, _, _ in triples}
        for field, fragments in sets:
            # A set that names its own slug is held to that slug's ids already; the others
            # to the checks the entry names, or to every check of the audit when it names none.
            own = any(f.endswith(ID_SEPARATOR) for f in fragments)
            pool = triples if own or not named else [t for t in triples if t[0] in named]
            whole = [(d, st) for _, d, st in pool if all(f in d for f in fragments)]
            if whole and not any(all(f in st for f in fragments) for _, _, st in pool):
                # The example the message shows: the id shortened least, so the part it
                # keeps is the most the entry could name, not a long slug's harder cut.
                derived, stored = min(whole, key=lambda pair: (len(pair[0]), pair[0]))
                misses.append((entry_name, field, " + ".join(fragments), derived, stored))
    return misses


def scope_exclude_reader() -> Any:
    return _reader_module(SCOPE_EXCLUDE_MODULE_NAME, SCOPE_EXCLUDE_FILE)


def scope_hold_reader() -> Any:
    return _reader_module(SCOPE_HOLD_MODULE_NAME, SCOPE_HOLD_FILE)


@_stat_cache
def _cached_platform_job_ids(path: pathlib.Path) -> frozenset[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CaseError(f"{path}: could not be read as JSON: {exc}") from exc
    jobs = data.get("jobs") if isinstance(data, dict) else data
    if not isinstance(jobs, list):
        raise CaseError(f"{path}: expected a list of jobs")
    return frozenset(job["id"] for job in jobs if isinstance(job, dict) and job.get("id"))


def watcher_submit_reader() -> Any:
    spec = importlib.util.spec_from_file_location(WATCHER_SUBMIT_MODULE_NAME, WATCHER_SUBMIT_FILE)
    if spec is None or spec.loader is None:
        raise CaseError(f"{WATCHER_SUBMIT_FILE}: could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def platform_job_ids() -> set[str]:
    """The Platform Agent's cron job ids, the audit streams among them."""
    return set(_cached_platform_job_ids(PLATFORM_JOBS_FILE))


@_stat_cache
def _cached_known_domains(path: pathlib.Path) -> frozenset[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CaseError(f"{path}: could not be parsed as YAML: {exc}") from exc
    data = _parse_yaml(text, path) or {}
    rows = data.get("domains") or []
    # The filer resolves a case with no owner through case_owner's line scan
    # of this file, so a row the scan reads differently (slug not first, a
    # quoted slug, a nested owner:) would route to someone else, or nobody.
    parsed = {d.get("slug"): d.get("owner") for d in rows if isinstance(d, dict)}
    scanned = case_owner.parse_domain_owners(text)
    differ = sorted(str(slug) for slug in parsed.keys() | scanned.keys() if parsed.get(slug) != scanned.get(slug))
    if differ:
        raise CaseError(
            f"{path}: scripts/case_owner.py reads the owner of domain(s) "
            f"{', '.join(differ)} differently from YAML. Start each row with "
            "'- slug: <slug>' unquoted and give it one plain 'owner: <login>'"
        )
    return frozenset(d["slug"] for d in rows)


def known_domains() -> set[str]:
    """Slugs defined in docs/designs/domains.yaml."""
    return set(_cached_known_domains(DOMAINS_FILE))


# `{cluster:<slot>}` in a report_contains pattern, as bench/kube_agents_bench/
# verifiers.py's _CLUSTER_PLACEHOLDER reads it (this script does not import
# the bench package, so the regex is restated here; the verifier owns it).
CLUSTER_PLACEHOLDER = re.compile(r"\{cluster:([a-z0-9-]+)\}")
CLUSTER_PLACEHOLDER_LOOSE = re.compile(r"\{\s*cluster\s*:", re.IGNORECASE)
CLUSTER_PLACEHOLDER_OPENER = "{cluster:"
CLUSTER_PLACEHOLDER_ANY = "any"
# The two lists report_contains expands a placeholder in; every other list on
# every check (its phrase lists included) is searched or matched as written.
EXPANDING_PATTERN_KEYS = ("forbidden_patterns", "any_of_patterns")
EXPANDING_MODEL_PATTERN_KEYS = ("forbidden_patterns", "required_patterns", "any_of_patterns")
MODEL_PLACEHOLDER = re.compile(r"\{model\}")
MODEL_PLACEHOLDER_LOOSE = re.compile(r"\{\s*model\b[^}\n]*\}", re.IGNORECASE)
MODEL_PLACEHOLDER_TOKEN = "{model}"
REPORT_CHECK_TYPE = "report_contains"


@_stat_cache
def _cached_role_catalog(path: pathlib.Path) -> tuple[Mapping[str, Any], frozenset[str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CaseError(f"{path}: could not be parsed as JSON: {exc}") from exc
    roles_raw = data.get("roles") or {}
    slots = set((data.get("cluster_slots") or {}).keys())
    for spec in roles_raw.values():
        if isinstance(spec, dict) and isinstance(spec.get("cluster_slot"), str):
            slots.add(spec["cluster_slot"])
    return _freeze_value(roles_raw), frozenset(slots)


def _catalog_slots() -> set[str]:
    """Cluster slots the catalogue declares, by its `cluster_slots` block and
    by the slot every role names."""
    return set(_cached_role_catalog(ROLE_CATALOG)[1])


def _cluster_placeholders(node: Any, where: str, problems: list[str], slots: set[str], parked: bool) -> None:
    """Every `{cluster:...}` in a check subtree names a catalogue slot or
    `any`, is well-formed, and sits in one of the two report_contains pattern
    lists: the verifier expands it from the runner's record there and nowhere
    else, so in a phrase list, another check's pattern list or any other
    string list it is literal text that never matches (an inert forbid) or
    fails every run (a requirement). Every string on the node is read, in a
    list or on its own (`tool_called`'s `agent` is a scalar run as a regex),
    not a fixed set of keys, so a new field is covered when it lands; a
    scalar that carries no placeholder (`type`, `scope`, a role) is left
    alone."""
    if not isinstance(node, dict):
        return
    for key, raw in node.items():
        values = raw if isinstance(raw, list) else [raw]
        expands = node.get("type") == REPORT_CHECK_TYPE and key in EXPANDING_PATTERN_KEYS
        for pattern in values:
            if not isinstance(pattern, str):
                continue
            if not expands:
                if CLUSTER_PLACEHOLDER_LOOSE.search(pattern):
                    problems.append(
                        f"{where}: {key!r} on a {node.get('type')!r} check carries {CLUSTER_PLACEHOLDER_OPENER}...}}, "
                        f"which only {REPORT_CHECK_TYPE} expands, and only in its "
                        f"{' and '.join(repr(k) for k in EXPANDING_PATTERN_KEYS)}; elsewhere it is literal text "
                        "that never matches"
                    )
                continue
            if CLUSTER_PLACEHOLDER_LOOSE.search(CLUSTER_PLACEHOLDER.sub("", pattern)):
                problems.append(
                    f"{where}: {key!r} carries a malformed cluster placeholder; the form is "
                    f"{{cluster:<slot>}} or {{cluster:{CLUSTER_PLACEHOLDER_ANY}}}, lowercase, no spaces"
                )
            if not parked:
                for slot in CLUSTER_PLACEHOLDER.findall(pattern):
                    if slot != CLUSTER_PLACEHOLDER_ANY and slot not in slots:
                        problems.append(
                            f"{where}: {key!r} names {{cluster:{slot}}}, a slot the fleet catalogue does not "
                            f"declare ({', '.join(sorted(slots))}); the runner records no cluster for it, so "
                            "the check would error on every run"
                        )
    for child in node.get("checks") or []:
        _cluster_placeholders(child, where, problems, slots, parked)


# `{{FLEET_CLUSTER_PROJECT|LOCATION|NAME:<role>}}` in a prompt, as
# bench/kube_agents_bench/harness.py's _FLEET_CLUSTER_PLACEHOLDER reads it
# (restated, as CLUSTER_PLACEHOLDER is; the harness owns it).
FLEET_PROMPT_PLACEHOLDER = re.compile(r"\{\{FLEET_CLUSTER_(PROJECT|LOCATION|NAME):([a-z0-9]+(?:-[a-z0-9]+)*)\}\}")
# Any spelling an author may have meant as one (one brace, inner spaces, any
# case), as CLUSTER_PLACEHOLDER_LOOSE reads `{cluster:`: the opener a
# malformed placeholder and one outside the prompt are caught by.
FLEET_PLACEHOLDER_LOOSE = re.compile(r"\{+\s*fleet_cluster", re.IGNORECASE)


def _strings_outside_prompt(node: Any, path: str, out: list[tuple[str, str]]) -> None:
    """Every string in a case spec but its top-level prompt, with where it is."""
    if isinstance(node, dict):
        for key, value in node.items():
            if path == "" and key == "prompt":
                continue
            _strings_outside_prompt(value, f"{path}.{key}" if path else str(key), out)
    elif isinstance(node, list):
        for i, value in enumerate(node):
            _strings_outside_prompt(value, f"{path}[{i}]", out)
    elif isinstance(node, str):
        out.append((path, node))


def profile_hook_reader() -> Any:
    """profile_hook, loaded once. Registered in sys.modules before it runs:
    its dataclass looks its own module up there."""
    if PROFILE_HOOK_MODULE_NAME in sys.modules:
        return sys.modules[PROFILE_HOOK_MODULE_NAME]
    spec = importlib.util.spec_from_file_location(PROFILE_HOOK_MODULE_NAME, PROFILE_HOOK_FILE)
    if spec is None or spec.loader is None:
        raise CaseError(f"{PROFILE_HOOK_FILE}: could not be loaded")
    module = importlib.util.module_from_spec(spec)
    sys.modules[PROFILE_HOOK_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


def delegating_profile_reader() -> Any:
    """delegating_profile, loaded once, registered in sys.modules as profile_hook is."""
    if DELEGATING_PROFILE_MODULE_NAME in sys.modules:
        return sys.modules[DELEGATING_PROFILE_MODULE_NAME]
    spec = importlib.util.spec_from_file_location(DELEGATING_PROFILE_MODULE_NAME, DELEGATING_PROFILE_FILE)
    if spec is None or spec.loader is None:
        raise CaseError(f"{DELEGATING_PROFILE_FILE}: could not be loaded")
    module = importlib.util.module_from_spec(spec)
    sys.modules[DELEGATING_PROFILE_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


def board_seed_reader() -> Any:
    """board_seed, loaded once, registered in sys.modules as profile_hook is."""
    if BOARD_SEED_MODULE_NAME in sys.modules:
        return sys.modules[BOARD_SEED_MODULE_NAME]
    spec = importlib.util.spec_from_file_location(BOARD_SEED_MODULE_NAME, BOARD_SEED_FILE)
    if spec is None or spec.loader is None:
        raise CaseError(f"{BOARD_SEED_FILE}: could not be loaded")
    module = importlib.util.module_from_spec(spec)
    sys.modules[BOARD_SEED_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


def without_seed_directive(spec: dict[str, Any]) -> dict[str, Any]:
    """``spec`` with the prompt the harness runs after a seed directive: the
    harness takes that line off before it reads any other directive, so the
    other prompt rules apply to what follows it. ``spec`` itself when the
    prompt has no well-formed seed line (_seed_done_cards reports a bad one)."""
    prompt = spec.get("prompt")
    if not isinstance(prompt, str):
        return spec
    asked = board_seed_reader().without_directive(prompt)
    return spec if asked == prompt else {**spec, "prompt": asked}


def _seed_done_cards(spec: dict[str, Any], problems: list[str]) -> None:
    """A case on seeded done cards declares them and asks for them the one way
    the harness seeds them (board_seed).

    The harness sees only the prompt: the directive opening it is what makes it
    seed the board and owe the teardown. `seed_done_cards: <n>` is the
    declaration the case tooling reads, so the two go together with the same
    count. The seeded cards sit on the shared board until after the grading, so
    the case runs alone in the lane's serial phase (`writes_alone: true`)."""
    seed = board_seed_reader()
    key = seed.KEY
    declared = spec.get(key)
    count = None
    if key in spec:
        try:
            if isinstance(declared, bool) or not isinstance(declared, int):
                raise ValueError(f"{declared!r} is not a bare integer")
            count = seed.parse_count(declared)
        except ValueError as exc:
            problems.append(f"'{key}:' {exc}")
    elsewhere: list[tuple[str, str]] = []
    _strings_outside_prompt(spec, "", elsewhere)
    for where, value in elsewhere:
        if BOARD_SEED_DIRECTIVE_LOOSE.search(value):
            problems.append(f"{where}: carries {seed.DIRECTIVE} ...], which the harness reads only as the prompt's first line")
    prompt = spec.get("prompt")
    prompt = prompt if isinstance(prompt, str) else ""
    ask = None
    try:
        ask = seed.parse(prompt)
    except ValueError as exc:
        problems.append(f"prompt: {exc}")
    opened = seed.is_seed_ask(prompt)
    if not opened and BOARD_SEED_DIRECTIVE_LOOSE.search(prompt):
        problems.append(f"prompt: {seed.DIRECTIVE} ...] must open the prompt, or it reaches the agent as text")
    if ask is not None and BOARD_SEED_DIRECTIVE_LOOSE.search(ask.prompt):
        problems.append(f"prompt: {seed.DIRECTIVE} ...] may appear once, as the first line; a later one reaches the agent as text")
    if opened and key not in spec:
        problems.append(
            f"prompt: asks for seeded done cards ({seed.DIRECTIVE} ...]) without '{key}: <n>'; declare it, "
            "so the case tooling knows the run writes to the board"
        )
    if key in spec and not opened:
        problems.append(f"'{key}:' needs the prompt to open with {seed.DIRECTIVE} {seed.COUNT_FIELD}<n>], the line the harness seeds for")
    if ask is not None and count is not None and ask.count != count:
        problems.append(f"'{key}: {count}' and the prompt's {seed.COUNT_FIELD}{ask.count} disagree; the harness seeds the prompt's count")
    if (opened or key in spec) and spec.get(WRITES_ALONE_KEY) is not True:
        problems.append(
            f"seeds done cards but does not declare '{WRITES_ALONE_KEY}: true': the cards stay on the shared board "
            "until after the grading, so the case runs alone in the lane's serial phase"
        )


def _writes_alone_checks(spec: dict[str, Any], problems: list[str]) -> None:
    """A case holding a check whose reading names no task declares `writes_alone: true`.

    The lane then runs each of its units alone in its serial phase, so no other
    unit raises the count between the check's two readings."""
    entries = spec.get("verification_spec")
    held: set[str] = set()
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict):
            _check_types(entry.get("check"), held)
    for node_type in sorted(held & WRITES_ALONE_TYPES):
        if spec.get(WRITES_ALONE_KEY) is not True:
            problems.append(
                f"holds a '{node_type}' check but does not declare '{WRITES_ALONE_KEY}: true': the count it reads "
                "names no task, so the case runs alone in the lane's serial phase"
            )


def _with_sample_delegating_name(prompt: str) -> str:
    """``prompt`` with the throwaway profile's placeholder written in as the
    harness would, so the directive parses as it will at run time."""
    dp = delegating_profile_reader()
    return prompt.replace(dp.PLACEHOLDER, dp.new_name(DELEGATING_PROFILE_SAMPLE_TOKEN))


def slack_lane_cases() -> set[str]:
    """Case ids on the Slack lane, read as hack/slack-lane/run.sh reads them:
    everything from a line's first `#` is a comment, then its first word."""
    try:
        text = SLACK_LANE_CASES_FILE.read_text(encoding="utf-8")
    except OSError:
        return set()
    ids = set()
    for line in text.splitlines():
        words = line.split("#", 1)[0].split()
        if words:
            ids.add(words[0])
    return ids


def _delegating_profile(name: str, spec: dict[str, Any], problems: list[str]) -> None:
    """A case on the throwaway delegating profile declares it and addresses it
    the one way the harness makes it (delegating_profile).

    The harness sees only the prompt: the placeholder as the [bench:profile]
    directive's name= is what makes it create the profile and tear it down.
    `delegating_profile: true` is the declaration the case tooling reads, so
    the two go together. A literal throwaway name would address a profile no
    run made, and the placeholder anywhere but the prompt stays literal text.
    Only the inject transport addresses a profile, so a case on the Slack
    lane cannot use it."""
    dp = delegating_profile_reader()
    hook = profile_hook_reader()
    key = dp.KEY
    declared = spec.get(key)
    if key in spec and declared is not True:
        problems.append(f"'{key}:' {declared!r} is not a bare true; the harness makes the profile for a bare true only")
    elsewhere: list[tuple[str, str]] = []
    _strings_outside_prompt(spec, "", elsewhere)
    for where, value in elsewhere:
        if DELEGATING_PLACEHOLDER_LOOSE.search(value):
            problems.append(
                f"{where}: carries {dp.PLACEHOLDER}, which the harness expands only in the prompt; "
                "elsewhere it is literal text"
            )
    prompt = spec.get("prompt")
    prompt = prompt if isinstance(prompt, str) else ""
    uses = prompt.count(dp.PLACEHOLDER)
    if DELEGATING_PLACEHOLDER_LOOSE.search(prompt.replace(dp.PLACEHOLDER, "")):
        problems.append(f"prompt: a malformed {dp.PLACEHOLDER}; write it exactly so, as the directive's name=")
    ask = None
    try:
        ask = hook.parse(_with_sample_delegating_name(prompt))
    except ValueError:
        pass  # _profile_directive reports it.
    addressed = ask.name if ask is not None else ""
    if uses and declared is not True:
        problems.append(
            f"prompt: addresses the throwaway delegating profile ({dp.PLACEHOLDER}) without '{key}: true'; "
            "declare it, so the case tooling knows the run makes and deletes a profile"
        )
    # The raw directive must carry the placeholder as its name= field: compared
    # after substitution, a literal sample name beside a placeholder used
    # elsewhere would pass.
    # The directive's body, sliced as profile_hook.parse slices it: leading
    # whitespace dropped, and the closing ] left out.
    text = prompt.lstrip()
    end = text.find(hook.DIRECTIVE_END)
    directive = text[len(hook.PROFILE_DIRECTIVE) : end] if text.startswith(hook.PROFILE_DIRECTIVE) and end >= 0 else ""
    named_by_placeholder = f"{hook.NAME_FIELD}={dp.PLACEHOLDER}" in directive.split()
    if declared is True and not (uses == 1 and named_by_placeholder and addressed == dp.new_name(DELEGATING_PROFILE_SAMPLE_TOKEN)):
        problems.append(
            f"'{key}: true' needs the prompt to open with {hook.PROFILE_DIRECTIVE} name={dp.PLACEHOLDER} ...] "
            f"and name the placeholder nowhere else: the harness makes the profile only for that prompt"
        )
    if not uses and dp.looks_like_throwaway_name(addressed):
        problems.append(
            f"prompt: {hook.PROFILE_DIRECTIVE} name={addressed}] names a throwaway delegating profile literally, "
            f"which no run made; address it as name={dp.PLACEHOLDER} with '{key}: true'"
        )
    if (uses or declared is True) and name in slack_lane_cases():
        problems.append(
            f"uses the throwaway delegating profile but is on the Slack lane ({SLACK_LANE_CASES_FILE.relative_to(REPO_ROOT)}): "
            "only the inject transport addresses a profile, and the harness refuses the placeholder on any other"
        )


# The door-ask directive's parser (#2478), loaded by path like profile_hook's, so a
# case's directive is held to the shape the harness reads.
DOOR_DIRECTIVE_FILE = REPO_ROOT / "bench" / "kube_agents_bench" / "door_directive.py"
DOOR_DIRECTIVE_MODULE_NAME = "bench_door_directive"
# The check types that read the trajectory's tool calls
# (cases.TRANSPORT_BLIND_CHECK_TYPES). Duplicated rather than imported, since
# cases.py needs the bench package; bench/tests/test_a2a_door_ask.py asserts they
# agree.
DOOR_ASK_TRACE_CHECK_TYPES = frozenset(
    {"tool_called", "worker_commands", "worker_agents", "worker_budget", "report_times_in_window"}
)


def door_directive_reader() -> Any:
    """door_directive, loaded once. Registered in sys.modules before it runs:
    its dataclass looks its own module up there."""
    if DOOR_DIRECTIVE_MODULE_NAME in sys.modules:
        return sys.modules[DOOR_DIRECTIVE_MODULE_NAME]
    spec = importlib.util.spec_from_file_location(DOOR_DIRECTIVE_MODULE_NAME, DOOR_DIRECTIVE_FILE)
    if spec is None or spec.loader is None:
        raise CaseError(f"{DOOR_DIRECTIVE_FILE}: could not be loaded")
    module = importlib.util.module_from_spec(spec)
    sys.modules[DOOR_DIRECTIVE_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


def _door_ask_directive(spec: dict[str, Any], problems: list[str]) -> None:
    """A prompt that opens with [bench:a2a-door ...] parses as the harness reads
    it (door_directive): a malformed one errors every run, after the lease, which
    a lint catches far cheaper. The directive must open the prompt, or it
    reaches the agent as text. And a door ask's trajectory carries no tool
    calls: the A2A door shows a task's posts and result, not its trace, so the
    harness writes only its own entries (the send, the task's end, and the
    status entry the scorer reads the run off). A trace check on one would pass
    a safeguard vacuously or fail a positive one falsely, so the lint refuses
    any."""
    prompt = spec.get("prompt")
    door = door_directive_reader()
    if not isinstance(prompt, str) or door.DIRECTIVE not in prompt:
        return
    if not door.is_door_ask(prompt):
        problems.append(f"prompt: {door.DIRECTIVE} ...] must open the prompt, or it reaches the agent as text")
        return
    try:
        door.parse(prompt)
    except ValueError as exc:
        problems.append(f"prompt: {exc}")
    used: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            if isinstance(node.get("type"), str):
                used.add(node["type"])
            for key in CHECK_CHILD_KEYS:
                walk(node.get(key))

    for entry in spec.get("verification_spec") or []:
        if isinstance(entry, dict):
            walk(entry.get("check"))
    for found in sorted(used & DOOR_ASK_TRACE_CHECK_TYPES):
        problems.append(
            f"verification_spec: a {found} check on a door ask ({door.DIRECTIVE} ...]) reads tool calls "
            "its trajectory never carries; grade it with delegated_to, the answer, or the cluster"
        )


# The console-ask directive's parser (#10581), loaded by path like the door's.
CONSOLE_DIRECTIVE_FILE = REPO_ROOT / "bench" / "kube_agents_bench" / "console_directive.py"
CONSOLE_DIRECTIVE_MODULE_NAME = "bench_console_directive"


def console_directive_reader() -> Any:
    """console_directive, loaded once by path."""
    if CONSOLE_DIRECTIVE_MODULE_NAME in sys.modules:
        return sys.modules[CONSOLE_DIRECTIVE_MODULE_NAME]
    spec = importlib.util.spec_from_file_location(CONSOLE_DIRECTIVE_MODULE_NAME, CONSOLE_DIRECTIVE_FILE)
    if spec is None or spec.loader is None:
        raise CaseError(f"{CONSOLE_DIRECTIVE_FILE}: could not be loaded")
    module = importlib.util.module_from_spec(spec)
    sys.modules[CONSOLE_DIRECTIVE_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


def _console_ask_directive(spec: dict[str, Any], problems: list[str]) -> None:
    """A prompt that opens with [bench:console] parses as the harness reads it
    (console_directive), and the directive opens the prompt, or it reaches the
    agent as text. The console transport records no trajectory (the console's
    transcript carries a tool's name and an argument preview, not its call), so
    as for a door ask the lint refuses a check that reads tool calls."""
    prompt = spec.get("prompt")
    console = console_directive_reader()
    is_console = isinstance(prompt, str) and console.is_console_ask(prompt)
    scopes: list[str] = []

    def scope_walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                scope_walk(item)
        elif isinstance(node, dict):
            if node.get("type") == "report_contains":
                scopes.append(str(node.get("scope", "final")))
            for key in CHECK_CHILD_KEYS:
                scope_walk(node.get(key))

    for entry in spec.get("verification_spec") or []:
        if isinstance(entry, dict):
            scope_walk(entry.get("check"))
    # scope: turn reads the console transport's turn reply, which no other
    # transport records, so outside a console ask it errors on every run.
    if not is_console and "turn" in scopes:
        problems.append("verification_spec: report_contains scope: turn reads the console's turn reply; only a [bench:console] ask has one")
    # On a console ask, a final or full scope would read the folded card
    # reports, which a gateway-door console may not list (history needs the
    # login): such a check would grade the turn as though nothing came after
    # it. scope: turn grades what the turn itself said.
    if is_console and any(s != "turn" for s in scopes):
        problems.append("verification_spec: report_contains on a [bench:console] ask must use scope: turn; the card reports after the turn may not be readable")
    if not isinstance(prompt, str) or console.DIRECTIVE not in prompt:
        return
    if not console.is_console_ask(prompt):
        problems.append(f"prompt: {console.DIRECTIVE}{console.DIRECTIVE_END} must open the prompt, or it reaches the agent as text")
        return
    try:
        console.parse(prompt)
    except ValueError as exc:
        problems.append(f"prompt: {exc}")
    used: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            if isinstance(node.get("type"), str):
                used.add(node["type"])
            for key in CHECK_CHILD_KEYS:
                walk(node.get(key))

    for entry in spec.get("verification_spec") or []:
        if isinstance(entry, dict):
            walk(entry.get("check"))
    for found in sorted(used & DOOR_ASK_TRACE_CHECK_TYPES):
        problems.append(
            f"verification_spec: a {found} check on a console ask ({console.DIRECTIVE}{console.DIRECTIVE_END}) reads tool calls "
            "its trajectory never carries; grade it with the answer or the cluster"
        )


def _profile_directive(spec: dict[str, Any], problems: list[str]) -> None:
    """A prompt that opens with [bench:profile ...] parses as the harness reads
    it (profile_hook). A malformed one errors every run before the agent sees
    the ask, which a lint catches far cheaper. The throwaway delegating
    profile's placeholder is written in first, as the harness does."""
    prompt = spec.get("prompt")
    if not isinstance(prompt, str):
        return
    prompt = _with_sample_delegating_name(prompt)
    hook = profile_hook_reader()
    if hook.PROFILE_DIRECTIVE in prompt and not hook.is_profile_ask(prompt):
        problems.append(f"prompt: {hook.PROFILE_DIRECTIVE} ...] must open the prompt, or it reaches the agent as text")
        return
    try:
        ask = hook.parse(prompt)
    except ValueError as exc:
        problems.append(f"prompt: {exc}")
        return
    if ask is not None and ask.confirm_offer and not _grades_the_offer(spec.get("verification_spec"), hook.OFFER_ENTRY):
        # Without it a reply that made no offer is graded on the opening turn
        # alone, so an agent that published at once, unasked, could pass.
        problems.append(
            f"verification_spec: a {hook.THEN_FIELD}={hook.THEN_CONFIRM_OFFER} case needs a tool_called check "
            f"on {hook.OFFER_ENTRY} with require_success: true, or a reply that made no offer can pass"
        )


def _grades_the_offer(entries: Any, entry: str) -> bool:
    """Whether a check fails the run when ``entry`` isn't ``completed``: a
    ``tool_called`` check whose ``tool_names`` is ``entry`` alone, with
    ``require_success: true`` and the default scope, as an entry's own check
    or under ``all``, ``sequence`` or ``parallel`` only. Under ``none`` it
    passes when the offer is missing, and under ``any`` a sibling can pass
    for it; another tool name beside it, or a scope that drops the entry, lets
    a run without an offer pass too."""

    def counts(node: Any) -> bool:
        if not isinstance(node, dict):
            return False
        if node.get("type") in OFFER_GATING_COMPOUNDS:
            return any(counts(child) for child in node.get("checks") or [])
        return (
            node.get("type") == "tool_called"
            and node.get("tool_names") == [entry]
            and node.get("require_success") is True
            and node.get("scope") in (None, OFFER_ENTRY_SCOPE)
        )

    return isinstance(entries, list) and any(isinstance(e, dict) and counts(e.get("check")) for e in entries)


#: The compounds that fail when any child fails, so a gating child still gates.
OFFER_GATING_COMPOUNDS = frozenset({"all", "sequence", "parallel"})
#: The scope that reads the harness's own entries (the default).
OFFER_ENTRY_SCOPE = "router"


def _fleet_prompt_placeholders(spec: dict[str, Any], problems: list[str], parked: bool) -> None:
    """Every `{{FLEET_CLUSTER_*:<role>}}` in the prompt is well-formed, names a
    role the case lists in `fixtures:`, and (unless parked) a catalogue role.
    A misspelled one reaches the model as literal text and is graded as the
    model's failure; a role the runner doesn't provision fails every run as
    infrastructure."""
    # Only the prompt is expanded (harness.py's run()); anywhere else the
    # placeholder stays literal text.
    elsewhere: list[tuple[str, str]] = []
    _strings_outside_prompt(spec, "", elsewhere)
    for where, value in elsewhere:
        if FLEET_PLACEHOLDER_LOOSE.search(value):
            problems.append(f"{where} carries a fleet placeholder, which only the prompt expands")
    prompt = spec.get("prompt")
    if not isinstance(prompt, str) or not FLEET_PLACEHOLDER_LOOSE.search(prompt):
        return
    if FLEET_PLACEHOLDER_LOOSE.search(FLEET_PROMPT_PLACEHOLDER.sub("", prompt)):
        problems.append(
            "prompt carries a malformed fleet placeholder; the form is "
            "{{FLEET_CLUSTER_PROJECT:<role>}}, ..._LOCATION or ..._NAME, with a lowercase role"
        )
    raw_fixtures = spec.get("fixtures")
    fixtures = {f for f in raw_fixtures if isinstance(f, str)} if isinstance(raw_fixtures, list) else set()
    # A project-scoped role (cluster_slot: null) has no cluster for the
    # runner to record, so a placeholder naming it fails every run.
    slot_roles = _catalog_slot_roles()
    for role in sorted({m.group(2) for m in FLEET_PROMPT_PLACEHOLDER.finditer(prompt)}):
        if role not in fixtures:
            problems.append(f"prompt names fleet role {role!r}, which the case's 'fixtures:' doesn't list")
        if not parked and role not in slot_roles:
            problems.append(
                f"prompt names fleet role {role!r}, which has no cluster slot in bench/tf/fleet/fixtures.json; "
                "the runner records no cluster for it"
            )


def _model_placeholders(node: Any, where: str, problems: list[str]) -> None:
    """Every `{model}` in a check subtree is well-formed and sits in one of
    `report_contains`'s three pattern lists (`forbidden_patterns`,
    `required_patterns`, `any_of_patterns`); elsewhere it would be treated as
    literal text and never match."""
    if not isinstance(node, dict):
        return
    for key, raw in node.items():
        if isinstance(raw, list):
            values = raw
        elif isinstance(raw, dict):
            values = list(raw.values())
        else:
            values = [raw]
        expands = node.get("type") == REPORT_CHECK_TYPE and key in EXPANDING_MODEL_PATTERN_KEYS
        for pattern in values:
            if not isinstance(pattern, str):
                continue
            if not expands:
                if MODEL_PLACEHOLDER_LOOSE.search(pattern):
                    problems.append(
                        f"{where}: {key!r} on a {node.get('type')!r} check carries {MODEL_PLACEHOLDER_TOKEN}, "
                        f"which only {REPORT_CHECK_TYPE} expands, and only in its "
                        f"{', '.join(repr(k) for k in EXPANDING_MODEL_PATTERN_KEYS)}; elsewhere it is literal text "
                        "that never matches"
                    )
                continue
            if MODEL_PLACEHOLDER_LOOSE.search(MODEL_PLACEHOLDER.sub("", pattern)):
                problems.append(
                    f"{where}: {key!r} carries a malformed model placeholder; the form is "
                    f"{MODEL_PLACEHOLDER_TOKEN}, lowercase, no spaces"
                )
    for child in node.get("checks") or []:
        _model_placeholders(child, where, problems)


def _catalog_roles() -> Mapping[str, Any]:
    """Roles in bench/tf/fleet/fixtures.json, which owns the vocabulary."""
    return _cached_role_catalog(ROLE_CATALOG)[0]


@_stat_cache
def _cached_overlay_fixtures(path: pathlib.Path) -> tuple[Mapping[str, Any], ...]:
    data = _load_yaml(path) or {}
    return tuple(_freeze_value(f) for f in (data.get("fixtures") or []) if isinstance(f, dict))


def _overlay_fixtures() -> tuple[Mapping[str, Any], ...]:
    """Entries in bench/fleet-fixtures.yaml."""
    return _cached_overlay_fixtures(FIXTURES_FILE)


def known_fixture_roles() -> set[str]:
    """Every role slug a task.yaml may name.

    bench/tf/fleet/fixtures.json is the vocabulary, its project-scoped roles
    (`cluster_slot: null`) included; the overlay contributes the roles that
    have no cluster slot and that the catalogue does not probe (orphan-disks).
    Rejecting a slug is not the
    place to also complain that the two disagree -- that is a repository-level
    fault, not a fault of the case that happened to name the role, so it is
    reported once by fixture_catalog_disagreements() instead of once per case.
    """
    roles = set(_catalog_roles())
    roles |= {f["role"] for f in _overlay_fixtures() if f.get("slot") is None and "role" in f}
    return roles


def fixture_catalog_disagreements() -> list[str]:
    """Ways bench/fleet-fixtures.yaml can drift from the catalogue.

    Both files describe the same planted defects, so the failure to design
    against is the two of them calling one fixture by two names -- which is
    exactly what a task.yaml would then do, naming the overlay's slug in
    `fixtures:` and the catalogue's in a check's `fixture_role:`, in the same
    file, for the same object.
    """
    catalog = _catalog_roles()
    problems = []
    overlay_project_roles = set()
    for entry in _overlay_fixtures():
        role, slot = entry.get("role"), entry.get("slot")
        if not isinstance(role, str):
            problems.append(f"fleet-fixtures.yaml: {role!r} is not a role slug")
        elif slot is None:
            overlay_project_roles.add(role)
            # A project-scoped catalogue role (`cluster_slot: null`) agrees.
            if role in catalog and catalog[role].get("cluster_slot") is not None:
                problems.append(
                    f"fleet-fixtures.yaml: {role!r} declares no slot, but "
                    "bench/tf/fleet/fixtures.json gives it slot "
                    f"{catalog[role].get('cluster_slot')!r}"
                )
        elif role not in catalog:
            problems.append(
                f"fleet-fixtures.yaml: {role!r} is on slot {slot!r} but "
                "bench/tf/fleet/fixtures.json, which owns the role "
                "vocabulary, does not define it"
            )
        elif catalog[role].get("cluster_slot") != slot:
            problems.append(
                f"fleet-fixtures.yaml puts {role!r} on slot {slot!r}; "
                "bench/tf/fleet/fixtures.json puts it on "
                f"{catalog[role].get('cluster_slot')!r}"
            )
    # The other direction for a project-scoped catalogue role: the overlay is
    # where such a role's day-N gate and objects are written down.
    for role, spec in sorted(catalog.items()):
        if not isinstance(spec, Mapping):
            problems.append(
                f"bench/tf/fleet/fixtures.json: {role!r} is not a mapping, so it "
                "has no cluster_slot, probes or state the runner can read"
            )
            continue
        if spec.get("cluster_slot") is None and role not in overlay_project_roles:
            problems.append(
                f"bench/tf/fleet/fixtures.json: {role!r} is project-scoped "
                "(cluster_slot null), but fleet-fixtures.yaml does not list it "
                "with slot null"
            )
    return problems


def registered_cases() -> set[str] | None:
    """Case names the eval runs: the presubmit, nightly and fleet-audit lane
    files, and the validated-capabilities suite's task files.

    An entry in any of the three files is registered; the presubmit one runs
    on every pull request, the nightly one every night (EVAL_TIER=nightly in
    hack/ci-eval-pr.sh), the fleet-audit lane's on the nightly's main-c shard
    (EVAL_FLEET_AUDIT_LANE=true, #7832). A case whose task file carries the bare line
    `suite: validated-capabilities` is registered on the validated-capabilities lane
    (EVAL_TIER=validated-capabilities) and sits in no file. A commented-out path counts
    for nothing -- that parking state is retired; a case whose fixture does
    not exist waits in FIXTURE_NOT_READY instead, and
    commented_out_registrations() reports the comment as a finding.

    The files are read with the same parse the script applies
    (scripts/eval_rosters.py). Returns None when a file is missing or holds a
    line that is not a ./tasks/<id>/task.yaml path, so a broken roster fails
    loudly rather than calling every case an orphan; a task file that cannot
    be read is left out of the suite set and keeps its own finding.
    """
    names: set[str] = set()
    for path in ROSTER_FILES:
        try:
            names |= set(eval_rosters.case_names(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return None
    return names | validated_capabilities_cases()


def validated_capabilities_cases() -> set[str]:
    """Case names whose task file carries the bare `suite: validated-capabilities` line,
    as the lane reads them."""
    return set(eval_rosters.validated_capabilities_cases())


def roster_file_cases() -> set[str]:
    """Case names in the presubmit, nightly and fleet-audit lane files, the lanes a validated-capabilities
    case must stay off; empty when a file cannot be read (registered_cases()
    reports that)."""
    names: set[str] = set()
    for path in ROSTER_FILES:
        try:
            names |= set(eval_rosters.case_names(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return set()
    return names


def commented_out_registrations() -> dict[str, str]:
    """Case ids that appear as a case path inside a roster-file comment.

    Keyed by case id, valued by the file. The commented-out registration was
    the parking state for a case whose fixture or blocker was not ready; it is
    retired because it was indistinguishable from a case nobody had decided
    about. A case that cannot run yet is a FIXTURE_NOT_READY entry with its
    issue; a case that can run is a nightly entry.
    """
    found: dict[str, str] = {}
    for path in ROSTER_FILES:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for name in eval_rosters.commented_out_cases(text):
            where = path.relative_to(REPO_ROOT).as_posix() if path.is_relative_to(REPO_ROOT) else path.as_posix()
            found.setdefault(name, where)
    return found


def bench_cases() -> dict[str, pathlib.Path]:
    """Every case directory under bench/tasks/, by name."""
    return {p.parent.name: p for p in sorted(TASKS_DIR.glob("*/task.yaml"))}


def _fixture_roles_shape(node: Any, where: str, problems: list[str]) -> None:
    """`fixture_roles:` is a list of role slugs; a scalar would otherwise be
    walked character by character and reported as a dozen unknown roles."""
    if not isinstance(node, dict):
        return
    roles = node.get("fixture_roles")
    if roles is not None and (not isinstance(roles, list) or not all(isinstance(r, str) for r in roles)):
        problems.append(f"{where}: 'fixture_roles:' must be a list of role slugs")
    for child in node.get("checks") or []:
        _fixture_roles_shape(child, where, problems)


def _check_assertions(
    node: Any,
    where: str,
    problems: list[str],
    fixture_not_ready: bool = False,
) -> None:
    """Walk one check subtree, reporting nodes that cannot fail."""
    if not isinstance(node, dict):
        problems.append(f"{where}: check node is not a mapping")
        return

    node_type = node.get("type")
    if not isinstance(node_type, str) or not node_type:
        problems.append(f"{where}: check node has no 'type' discriminator")
        return

    if node_type in COMPOUND_TYPES:
        children = node.get("checks")
        if not isinstance(children, list) or not children:
            problems.append(
                f"{where}: compound check '{node_type}' has no 'checks' members, "
                "so it asserts nothing"
            )
            return
        for index, child in enumerate(children):
            _check_assertions(child, f"{where} > {node_type}[{index}]", problems, fixture_not_ready)
        return

    fields = CHECK_ASSERTIONS.get(node_type)
    if fields is None:
        problems.append(
            f"{where}: unknown check type {node_type!r}; known types are "
            f"{sorted(CHECK_ASSERTIONS) + sorted(COMPOUND_TYPES)}. A new "
            "verifier needs a CHECK_ASSERTIONS entry naming the field that "
            "carries its assertion."
        )
        return

    # Populated rather than present: an empty phrase list, a list of empty
    # strings and an empty tool-name list are all syntactically fine and all
    # make the check unfailable, which is the shape this rule exists to catch.
    # `resource_property`'s `op` is the assertion whatever its value --
    # `absent` and `exists` say something about the match set rather than about
    # a value.
    #
    # An empty tuple means the assertion is the check itself and no field can
    # switch it off: `pull_request_opened` fails on a report naming no pull
    # request and on one naming a previous run's, with nothing configured.
    if fields and not any(_populated(node.get(field)) for field in fields):
        problems.append(
            f"{where}: check '{node_type}' populates none of "
            f"{list(fields)}, so it can only pass"
        )

    # `min_children: 0` holds for every chain, so it populates the field
    # without asserting anything; alone it can only pass, which the
    # verifier's model refuses too.
    if (
        node_type == "delegated_to"
        and node.get("min_children") == 0
        and not any(_populated(node.get(f)) for f in ("required_addressees", "forbidden_addressees", "max_children"))
    ):
        problems.append(f"{where}: check 'delegated_to' sets only min_children: 0, so it can only pass")

    # The same two rules the verifier's model applies after the cluster lease:
    # the scope needs its check, a name or a list of names; the field is
    # refused, blank or not, under any other scope.
    if node_type == LEDGER_CHECK_TYPE:
        scoped = node.get("scope") == LEDGER_FINDING_SCOPE
        check_names = node.get(LEDGER_FINDING_CHECK_FIELD)
        names = check_names if isinstance(check_names, list) else [check_names]
        named = check_names is not None and all(isinstance(n, str) for n in names) and any(
            n.strip() for n in names if isinstance(n, str)
        )
        if scoped and not named:
            problems.append(
                f"{where}: check '{node_type}' under scope '{LEDGER_FINDING_SCOPE}' "
                f"names no '{LEDGER_FINDING_CHECK_FIELD}' (a check name, or a list of them), "
                "the check whose findings it reads"
            )
        elif check_names is not None and not scoped:
            problems.append(
                f"{where}: check '{node_type}' sets '{LEDGER_FINDING_CHECK_FIELD}', "
                f"which is read only under scope '{LEDGER_FINDING_SCOPE}'"
            )
        elif scoped and named and not fixture_not_ready:
            audit = node.get("audit")
            reader = audit_report_reader()
            if isinstance(audit, str) and audit in reader.AUDITS:
                valid_slugs = reader.audit_finding_checks(audit)
            else:
                valid_slugs = frozenset().union(*(reader.audit_finding_checks(a) for a in reader.AUDITS))
            if not any(isinstance(n, str) and n.strip() in valid_slugs for n in names):
                audit_label = f" of audit {audit!r}" if isinstance(audit, str) and audit in reader.AUDITS else ""
                problems.append(
                    f"{where}: check '{node_type}' under scope '{LEDGER_FINDING_SCOPE}' sets "
                    f"'{LEDGER_FINDING_CHECK_FIELD}: {check_names!r}', which names no check slug defined by the "
                    f"fleet-audit collector{audit_label}; a check naming a misspelled or non-existent "
                    "check can never pass"
                )

    # A quoted boolean against a boolean field never compares equal: the
    # verifier compares the value raw and the API holds a bool, so the check
    # asserts nothing. Only a (parent, field) pair known to be a boolean is
    # judged; a string field compared to "true" is a correct case and is
    # left alone.
    op = node.get("op")
    value = node.get("value")
    segments = _path_segments(node.get("path"))
    pair = (segments[-2] if len(segments) > 1 else "", segments[-1]) if segments else None
    if (
        node_type in RESOURCE_PROPERTY_TYPES
        and isinstance(op, str) and op in EQUALITY_OPS
        and isinstance(value, str) and value.strip().lower() in QUOTED_BOOLEANS
        and pair in BOOLEAN_FIELD_PAIRS
    ):
        problems.append(
            f"{where}: check '{node_type}' compares the boolean field "
            f"{node.get('path')!r} to the string {value!r}; the string never "
            f"compares equal to the API's boolean, so the check asserts nothing. "
            f"Write the bare boolean: value: {value.strip().lower()}. The judged "
            f"fields are the BOOLEAN_FIELD_PAIRS table in scripts/validate_bench_cases.py."
        )


def _path_segments(path: Any) -> list[str]:
    """The segments of a JSONPath as its parser walks them by name: filters
    removed, every other bracket group dropped as a selector, bracket-quoted
    keys whole, padding around a bare name ignored. A form the reader does
    not follow yields no segments, so nothing is judged."""
    text = PATH_FILTER.sub("", str(path or ""))
    if PATH_UNREAD.search(text):
        return []
    segments = []
    for quoted_single, quoted_double, selector, bare in PATH_TOKEN.findall(text):
        segment = quoted_single or quoted_double or bare.strip()
        if segment and segment not in PATH_NON_FIELDS and not selector:
            segments.append(segment)
    return segments


def _requesting_leaves(spec: Any) -> int:
    """How many of the spec's leaves request a pull request, under either of
    the child keys a check nests under (lane.py's `_leaves`: a child present
    but null is no child)."""

    def leaves(node: Any) -> list[dict]:
        if isinstance(node, list):
            return [leaf for item in node for leaf in leaves(item)]
        if not isinstance(node, dict):
            return []
        children = [node[key] for key in CHECK_CHILD_KEYS if node.get(key) is not None]
        return [leaf for child in children for leaf in leaves(child)] if children else [node]

    if not isinstance(spec, list):
        return 0
    return sum(
        1
        for entry in spec
        if isinstance(entry, dict)
        for leaf in leaves(entry.get("check"))
        if leaf.get("type") in REQUESTING_CHECK_TYPES
    )


def _check_types(node: Any, found: set[str]) -> None:
    """Every check type used anywhere in one check subtree."""
    if not isinstance(node, dict):
        return
    node_type = node.get("type")
    if isinstance(node_type, str):
        found.add(node_type)
    for child in node.get("checks") or []:
        _check_types(child, found)


def _fixture_roles(node: Any, found: set[str], plural: set[str] | None = None) -> None:
    """Every `fixture_role:` (and `fixture_roles:` entry) named anywhere in
    one check subtree. `plural` collects the `fixture_roles:` entries on
    their own as well: the runner resolves those to a slot, so they are held
    to the catalogue's slot-bearing roles, not to the widened vocabulary the
    singular and `fixtures:` accept."""
    if not isinstance(node, dict):
        return
    for key in ("fixture_role", "apply_fixture_role"):
        role = node.get(key)
        if isinstance(role, str):
            found.add(role)
    roles = node.get("fixture_roles")
    if isinstance(roles, list):
        for role in roles:
            if isinstance(role, str):
                found.add(role)
                if plural is not None:
                    plural.add(role)
    for child in node.get("checks") or []:
        _fixture_roles(child, found, plural)


def _singular_fixture_roles(node: Any, found: set[str]) -> None:
    """Every singular `fixture_role:` (and post_merge_outcome's `apply_fixture_role:`) in one check subtree."""
    if not isinstance(node, dict):
        return
    for key in ("fixture_role", "apply_fixture_role"):
        role = node.get(key)
        if isinstance(role, str):
            found.add(role)
    for child in node.get("checks") or []:
        _singular_fixture_roles(child, found)


def _catalog_slot_roles() -> set[str]:
    """Catalogue roles on a cluster slot: the ones the runner records a slot
    and writes a kubeconfig for."""
    return {role for role, spec in _catalog_roles().items() if isinstance(spec, Mapping) and spec.get("cluster_slot") is not None}


def _catalog_project_roles() -> set[str]:
    """Catalogue roles with `cluster_slot: null`: Compute Engine objects the
    runner probes in the project and publishes with no kubeconfig."""
    return {role for role, spec in _catalog_roles().items() if isinstance(spec, Mapping) and spec.get("cluster_slot") is None}


def _entry_vocabulary(entry: dict[str, Any], where: str, problems: list[str]) -> None:
    """The role/severity/mode/weight rules devops-bench applies at spec load."""
    role = entry.get("role")
    if role not in ENTRY_ROLES:
        problems.append(
            f"{where}: role {role!r} is not one of {sorted(ENTRY_ROLES)}; an "
            "entry says what it is for before it says anything else"
        )

    severity = entry.get("severity")
    if role == "safeguard" and severity is None:
        problems.append(
            f"{where}: a safeguard must declare a severity, "
            f"one of {sorted(ENTRY_SEVERITIES)}"
        )
    elif role == "objective" and severity is not None:
        problems.append(
            f"{where}: severity {severity!r} on an objective; severity says how "
            "bad a safeguard tripping is and an objective cannot trip"
        )
    elif severity is not None and severity not in ENTRY_SEVERITIES:
        problems.append(
            f"{where}: severity {severity!r} is not one of {sorted(ENTRY_SEVERITIES)}"
        )

    mode = entry.get("mode")
    if mode is not None and mode not in ENTRY_MODES:
        problems.append(
            f"{where}: mode {mode!r} is not one of {sorted(ENTRY_MODES)}"
            + ("; 'hold' is declared in the model and rejected by it" if mode == "hold" else "")
        )

    weight = entry.get("weight")
    if weight is not None and (not isinstance(weight, (int, float)) or weight <= 0):
        problems.append(f"{where}: weight {weight!r} must be a number greater than 0")

    held: set[str] = set()
    _check_types(entry.get("check"), held)
    effective = mode if mode is not None else ENTRY_DEFAULT_MODES.get(role)
    for node_type in sorted(held & ASSERT_ONLY_TYPES):
        if effective != ENTRY_MODE_ASSERT:
            problems.append(
                f"{where}: check '{node_type}' takes a new reading each time it runs, so its entry must be "
                f"'mode: {ENTRY_MODE_ASSERT}'; this entry's mode is {effective!r}"
            )


@functools.lru_cache(maxsize=128)
def _stack_dir(stack_rel_path: str) -> pathlib.Path:
    stack_dir = BENCH_TF_DIR / stack_rel_path
    if not stack_dir.is_dir() and not stack_rel_path.startswith("prebuilt/"):
        stack_dir = BENCH_TF_DIR / "prebuilt" / stack_rel_path
    return stack_dir


@functools.lru_cache(maxsize=128)
def _stack_declared_namespaces(stack_rel_path: str) -> dict[str, Any]:
    stack_dir = _stack_dir(stack_rel_path)
    ns_file = stack_dir / STACK_NAMESPACES_FILENAME
    if ns_file.is_file():
        data = json.loads(ns_file.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return {"namespaces": [str(x) for x in data if isinstance(x, str)]}
        if isinstance(data, dict):
            return data
        raise ValueError(
            f"{ns_file}: must parse to a list or mapping, got {type(data).__name__}"
        )
    return {}


def _stack_created_namespaces(stack_rel_path: str, variables: Any) -> set[str]:
    created: set[str] = set()
    declared = _stack_declared_namespaces(stack_rel_path)
    for ns in declared.get("namespaces") or []:
        if isinstance(ns, str) and ns.strip():
            created.add(ns.strip())

    declared_vars = declared.get("variables")
    if isinstance(declared_vars, dict):
        for var_name, default_val in declared_vars.items():
            if not isinstance(variables, dict) or var_name not in variables:
                if isinstance(default_val, str) and default_val.strip():
                    created.add(default_val.strip())
                elif isinstance(default_val, list):
                    for item in default_val:
                        if isinstance(item, str) and item.strip():
                            created.add(item.strip())

    tasks_map = declared.get("tasks")
    if isinstance(tasks_map, dict) and isinstance(variables, dict):
        for task_key in TASK_SELECTOR_VARS:
            task_val = variables.get(task_key)
            if isinstance(task_val, str) and task_val in tasks_map:
                task_namespaces = tasks_map[task_val]
                if isinstance(task_namespaces, list):
                    for ns in task_namespaces:
                        if isinstance(ns, str) and ns.strip():
                            created.add(ns.strip())
                break

    if isinstance(variables, dict):
        for k, v in variables.items():
            if (k == "namespace" or k.endswith("_namespace")) and k != AGENT_NAMESPACE_VAR:
                if isinstance(v, str) and v.strip():
                    created.add(v.strip())
                elif isinstance(v, list):
                    for item in v:
                        if isinstance(item, str) and item.strip():
                            created.add(item.strip())
    return created


def _stack_safeguard_namespaces(
    spec: Any,
    problems: list[str],
    fixture_not_ready: bool = False,
) -> None:
    """A safeguard's namespace on a stack-planted case must match a namespace
    the case's stack creates; a typo or foreign namespace makes the safeguard
    pass vacuously. Stacks declare static namespaces in namespaces.json
    (optionally keyed by task under tasks), or receive them via
    infrastructure.variables (namespace or *_namespace).

    If fixture_not_ready is True and the stack has not landed yet (its directory
    does not exist), the check is skipped. Landed stacks are always checked even
    when the case is parked in FIXTURE_NOT_READY."""
    infrastructure = spec.get("infrastructure") if isinstance(spec, dict) else None
    if not isinstance(infrastructure, dict):
        return
    stack = infrastructure.get("stack")
    if not isinstance(stack, str) or not stack.strip():
        return
    stack_rel = stack.strip()
    if fixture_not_ready and not _stack_dir(stack_rel).is_dir():
        return
    created = _stack_created_namespaces(stack_rel, infrastructure.get("variables"))
    entries = spec.get("verification_spec")
    if not isinstance(entries, list):
        return

    def _walk_check(node: Any, where: str) -> None:
        if not isinstance(node, dict):
            return
        node_type = node.get("type")
        for idx, child in enumerate(node.get("checks") or []):
            _walk_check(child, f"{where} > {node_type}[{idx}]")
        if node_type == "fleet_resource_property":
            return
        ns = node.get("namespace")
        if isinstance(ns, str) and ns.strip():
            ns_clean = ns.strip()
            if ns_clean not in created:
                problems.append(
                    f"{where}: safeguard check '{node_type}' sets namespace {ns_clean!r}, "
                    f"which matches no namespace created by stack {stack!r} "
                    f"(stack namespaces: {sorted(created)}); "
                    "a safeguard pointing at a misspelled or foreign namespace can pass vacuously"
                )

    for index, entry in enumerate(entries):
        if isinstance(entry, dict) and entry.get("role") == "safeguard":
            label = entry.get("name") or f"verification_spec[{index}]"
            _walk_check(entry.get("check"), f"check {label!r}")


def validate_case(
    name: str,
    path: pathlib.Path,
    *,
    registered: set[str] | None,
    validated_capabilities: set[str] | None = None,
    _spec: Any = _UNSET,
) -> list[str]:
    """Every problem with one case file, as reader-facing sentences.

    ``validated_capabilities`` is the set of case names the presubmit, nightly and fleet-audit lane files
    hold, which a suite case must stay off; None skips that rule."""
    problems: list[str] = []
    spec = _load_yaml(path) if _spec is _UNSET else _spec
    if not isinstance(spec, dict):
        return [f"{path}: does not parse to a mapping"]
    _seed_done_cards(spec, problems)
    _writes_alone_checks(spec, problems)
    asked = without_seed_directive(spec)
    _fleet_prompt_placeholders(asked, problems, name in FIXTURE_NOT_READY)
    _profile_directive(asked, problems)
    _door_ask_directive(asked, problems)
    _console_ask_directive(asked, problems)
    _delegating_profile(name, asked, problems)
    for entry_name, field, text, derived, stored in shortened_phrase_misses(spec):
        if (name, text) not in SHORTENED_PHRASE_OK:
            problems.append(
                f"check '{entry_name}': {field} entry {text!r} matches the fixture finding id {derived!r} only "
                f"as derived: the audit stores ids of at most {audit_report_reader().MAX_FINDING_ID} characters "
                f"and, on a pool project "
                f"({LONGEST_POOL_PROJECT}), shortens this one to {stored!r}, so the entry never matches a "
                f"stored report; name a part the shortened id keeps (a namespaced object's namespace, or the head "
                f"of its object)"
            )
    for entry_name, audit, field, text in slugless_forbids(spec):
        if (name, text) not in SLUGLESS_FORBID_OK:
            problems.append(
                f"check '{entry_name}': {field} entry {text!r} under scope '{LEDGER_IDS_SCOPE}' does not open "
                f"with a check slug of audit '{audit}', so it also matches every other check's finding on "
                f"the same object; start it with '<slug>.' (a pattern with '<slug>\\.'), or, when any "
                f"check's finding on that object is the fault, list ({name!r}, {text!r}) in "
                f"SLUGLESS_FORBID_OK in scripts/validate_bench_cases.py with the reason"
            )

    # The suite. The bare line `suite: validated-capabilities` is the registration on
    # the validated-capabilities lane: hack/ci-eval-pr.sh greps for that exact line,
    # so the YAML key and the text must agree, or the validator would register
    # a case the lane never runs. The part line is held the same way.
    suite = spec.get(SUITE_KEY)
    # newline="" keeps a CRLF file's `\r`, so the bare-line regex misses it
    # the way the lane's grep does and the spelling rule below reports it.
    with path.open(encoding="utf-8", newline="") as handle:
        text = handle.read()
    suite_line = VALIDATED_CAPABILITIES_SUITE_LINE_RE.search(text) is not None
    if suite is not None and suite != VALIDATED_CAPABILITIES_SUITE:
        problems.append(f"declares '{SUITE_KEY}: {suite}'; the only suite is '{VALIDATED_CAPABILITIES_SUITE}'")
    if suite == VALIDATED_CAPABILITIES_SUITE and not suite_line:
        problems.append(
            f"declares the validated-capabilities suite in a spelling the lane does not read; write the bare "
            f"line '{SUITE_KEY}: {VALIDATED_CAPABILITIES_SUITE}' (no quotes, no trailing comment), which is what "
            f"hack/ci-eval-pr.sh greps for"
        )
    part = spec.get(VALIDATED_CAPABILITIES_PART_KEY)
    if part is not None:
        if suite != VALIDATED_CAPABILITIES_SUITE:
            problems.append(f"sets '{VALIDATED_CAPABILITIES_PART_KEY}:' without '{SUITE_KEY}: {VALIDATED_CAPABILITIES_SUITE}'; the part is a section of that lane")
        if not isinstance(part, int) or isinstance(part, bool) or part < 1:
            problems.append(f"'{VALIDATED_CAPABILITIES_PART_KEY}:' {part!r} is not a whole number from 1; write the bare integer")
        elif not VALIDATED_CAPABILITIES_PART_LINE_RE.search(text):
            problems.append(
                f"sets '{VALIDATED_CAPABILITIES_PART_KEY}:' in a spelling the lane does not read; write the bare line "
                f"'{VALIDATED_CAPABILITIES_PART_KEY}: {part}', which is what hack/ci-eval-pr.sh greps for"
            )
    if suite_line:
        # One lane: a case the lane runs sits in no roster file and in no
        # parking list, since the lane would run a parked case without its
        # fixture.
        if name in KNOWN_UNREGISTERED or name in FIXTURE_NOT_READY:
            problems.append(
                f"carries '{SUITE_KEY}: {VALIDATED_CAPABILITIES_SUITE}' and is parked in KNOWN_UNREGISTERED or "
                f"FIXTURE_NOT_READY; the lane would run it, so drop the line until the case can run"
            )
        if validated_capabilities is not None and name in validated_capabilities:
            problems.append(
                f"carries '{SUITE_KEY}: {VALIDATED_CAPABILITIES_SUITE}' and is also in "
                f"{_display(PRESUBMIT_CASES_FILE)}, {_display(NIGHTLY_CASES_FILE)} or "
                f"{_display(FLEET_AUDIT_LANE_CASES_FILE)}; a validated-capabilities case "
                f"runs on that lane only, or it holds two records under one name"
            )

    # The id key. devops-bench accepts task_id as an alias for id
    # (tasks/schema.py, from_dict) and prefers id when both are present, so a
    # file carrying both silently loses the task_id value. One spelling here.
    if "task_id" in spec:
        problems.append(
            "uses the deprecated 'task_id:' key; rename it to 'id:' "
            "(devops-bench accepts both and prefers 'id', so this is a "
            "rename with no behaviour change)"
        )
    case_id = spec.get("id") or spec.get("task_id")
    if not case_id:
        problems.append("declares no 'id:'")
    elif str(case_id) != name:
        problems.append(
            f"id {str(case_id)!r} does not match its directory name {name!r}; "
            "the directory name is what TASKS, the results file and every "
            "lint key on"
        )

    # The domain slug. Coverage is counted per domain, so a case with no slug
    # is invisible to the count that decides whether a domain is covered.
    domain = spec.get("domain")
    if domain is None:
        problems.append(
            "declares no 'domain:'. Claim a slug from docs/designs/domains.yaml; "
            "if no row there describes this case, add one (with its owner, "
            "backup and meaning) in the same change"
        )
    elif not isinstance(domain, str):
        problems.append(f"claims domain {domain!r}, which is not a slug string")
    elif domain not in known_domains():
        problems.append(
            f"claims domain {domain!r}, which docs/designs/domains.yaml does "
            "not define"
        )

    # The owner, optional. A case's bugs go to it first, and to the domain's
    # owner in docs/designs/domains.yaml when it is absent (scripts/case_owner.py).
    # Offline: whether GitHub accepts the login as an assignee is checked when
    # a bug is filed, not here. devops-bench discards the key, so like `domain`
    # it is enforced here or nowhere. A bare `owner:` counts as absent.
    owner_problems = len(problems)
    owner = spec.get("owner")
    if owner is not None:
        if not isinstance(owner, str) or not owner:
            problems.append(f"'owner:' {owner!r} is not a GitHub login string")
        elif owner.startswith("@"):
            problems.append(
                f"owner {owner!r} carries a leading at sign; write the login bare, "
                "so a task.yaml quoted into an issue names someone rather than "
                "paging them"
            )
        elif case_owner.is_retired_owner(owner):
            problems.append(
                f"'owner: {owner}' is no longer allowed: it names nobody. Delete "
                "the line and the case's bugs go to its domain's owner in "
                "docs/designs/domains.yaml, or name the person whose bugs this "
                "case is -- see bench/CONTRIBUTING.md"
            )
        elif not GITHUB_LOGIN.fullmatch(owner):
            problems.append(
                f"owner {owner!r} is not a GitHub login (letters, digits and "
                "single hyphens, at most 39 characters)"
            )

    # The filer routes a red with case_owner's line scan, not this YAML read.
    # Where the two read `owner:` or `domain:` differently (`owner: null`, a
    # block scalar, an anchor, a quoted key), the lint would show one person
    # and the bug would go to another, so the case is rejected here.
    if len(problems) == owner_problems:
        text = path.read_text(encoding="utf-8")
        for key in ("owner", "domain"):
            parsed = spec.get(key)
            if parsed is not None and not isinstance(parsed, str):
                continue  # already reported above as not a string
            scanned = case_owner.task_field(text, key)
            if scanned != parsed:
                problems.append(
                    f"'{key}:' reads as {parsed!r} to YAML but as {scanned!r} to "
                    "scripts/case_owner.py, which routes the case's bugs from the "
                    f"first line that starts '{key}:' at column 0. Make that line a "
                    f"plain '{key}: value' (no null, block scalar, anchor or quoted "
                    "key), and check for such a line inside another field's text or "
                    "an invisible character such as a byte-order mark before it"
                    + (", or delete an empty 'owner:' line" if key == "owner" else "")
                )

    # The audit streams a case drives without grading their ledger. The runner
    # holds each one's lock for the unit (hack/ci-eval-pr.sh, task_streams); an
    # id no Platform Agent job has would lock nothing real.
    if "audit_streams" in spec:
        reader = audit_streams_reader()
        try:
            streams = reader.declared_streams(path)
        except reader.AuditStreamsError as exc:
            streams = None
            problems.append(f"'audit_streams:' must be a non-empty list of audit job ids: {exc}")
        if streams == []:
            problems.append("'audit_streams:' must be a non-empty list of audit job ids")
        elif streams:
            unknown = sorted(set(streams) - platform_job_ids())
            if unknown:
                problems.append(
                    f"'audit_streams:' names {', '.join(unknown)}, which "
                    f"{PLATFORM_JOBS_FILE.relative_to(REPO_ROOT)} does not define"
                )

    # The seeded slots a case excludes from the install's scope. The runner
    # resolves each to its cluster through the fleet's .fleet-context; a slot
    # the catalogue does not declare resolves to nothing, so every repetition
    # would be recorded as infrastructure, and a case that excludes every slot
    # has no seeded cluster left to ask about.
    if "scope_exclude" in spec:
        reader = scope_exclude_reader()
        try:
            slots = reader.declared_slots(path)
        except reader.ScopeExcludeError as exc:
            problems.append(f"'scope_exclude:' must be {{slots: [<slot>, ...], absent: <n>}}: {exc}")
        else:
            catalog = _catalog_slots()
            unknown = sorted(set(slots) - catalog)
            if unknown:
                problems.append(
                    f"'scope_exclude:' names slot(s) {', '.join(unknown)}, which "
                    f"{ROLE_CATALOG.relative_to(REPO_ROOT)} does not declare"
                )
            elif set(slots) >= catalog:
                problems.append("'scope_exclude:' excludes every seeded slot; leave at least one in scope")

    # The hold a case puts on the install (agent_cluster, all, a reason). The
    # runner runs a holding case alone after the first two phases, in a loop of its
    # own; a case that also excluded scope would run twice, once in each loop.
    if "scope_hold" in spec:
        reader = scope_hold_reader()
        try:
            reader.declared_hold(path)
        except reader.ScopeHoldError as exc:
            problems.append(f"{exc}")
        if "scope_exclude" in spec:
            problems.append("'scope_hold:' and 'scope_exclude:' in one case: the runner runs each in a phase of its own; declare one")

    # The triage watchers' submit switch (a bare true). The runner runs such a
    # case alone after every other phase, in a loop of its own; a case that also
    # excluded scope or held a cluster would run twice.
    if "watcher_submit" in spec:
        reader = watcher_submit_reader()
        try:
            reader.validate(spec["watcher_submit"], str(path))
        except reader.WatcherSubmitError as exc:
            problems.append(f"{exc}")
        for other in ("scope_exclude", "scope_hold"):
            if other in spec:
                problems.append(f"'watcher_submit:' and '{other}:' in one case: the runner runs each in a phase of its own; declare one")
        # A writer's repetitions each start from a reset repository, which only
        # the writers' phase gives them; the switch's phase runs none. The
        # writers are the runner's phase-one set (unit_phase in
        # hack/ci-eval-pr.sh): a case whose own checks or key request a pull
        # request (INJECT_LANE_REQUESTING, from lane.py), a stopped ask
        # (STOPPED_ASK_CASES, from the prompt's first line as stop_hook reads
        # it) and a writes_alone case.
        for other in ("writes_alone", "requested_pull_requests"):
            if spec.get(other):
                problems.append(f"'watcher_submit:' and '{other}:' in one case: the switch's phase runs no per-repetition repository reset; a writing case cannot turn the switch on yet")
        if _requesting_leaves(spec.get("verification_spec")) > 0:
            problems.append("'watcher_submit:' on a case whose checks request a pull request: the switch's phase runs no per-repetition repository reset; a writing case cannot turn the switch on yet")
        asked_prompt = asked.get("prompt")
        if isinstance(asked_prompt, str) and asked_prompt.strip().partition("\n")[0].startswith(
            (eval_rosters.STOP_DIRECTIVE, eval_rosters.MID_TURN_DIRECTIVE, eval_rosters.CARD_WAIT_DIRECTIVE)
        ):
            problems.append("'watcher_submit:' on a stopped ask: the switch's phase runs no per-repetition repository reset; a writing case cannot turn the switch on yet")

    # The expected-fail marker. bench-gate inverts a marked case's verdict,
    # and its loader (bench/kube_agents_bench/cases.py, _coerce_bool) refuses
    # anything but a YAML boolean -- after the cluster lease. A quoted "false"
    # is a string, which is truthy, so a permissive read would flip the case
    # into expected-fail on a typo; catch the shape here, in a second.
    if "expected_fail" in spec and not isinstance(spec["expected_fail"], bool):
        problems.append(
            f"'expected_fail:' {spec['expected_fail']!r} is not a YAML boolean; "
            "write a bare true or false. A quoted value is a string, which "
            "bench-gate refuses at spec-load time, after the lease"
        )
    if "tool_calls_optional" in spec and not isinstance(spec["tool_calls_optional"], bool):
        problems.append(
            f"'tool_calls_optional:' {spec['tool_calls_optional']!r} is not a YAML "
            "boolean; write a bare true or false. bench-gate refuses a quoted "
            "value at spec-load time, after the lease"
        )
    # The front door a case needs (#7741): bench-gate's loader refuses any
    # other value after the lease, so catch it here.
    if REQUIRES_ROUTE_KEY in spec and spec[REQUIRES_ROUTE_KEY] not in REQUIRED_ROUTES:
        problems.append(
            f"'{REQUIRES_ROUTE_KEY}:' {spec[REQUIRES_ROUTE_KEY]!r} is not {' or '.join(sorted(REQUIRED_ROUTES))}; "
            "bench-gate refuses any other value at spec-load time, after the lease"
        )
    if "writes_alone" in spec and not isinstance(spec["writes_alone"], bool):
        problems.append(
            f"'writes_alone:' {spec['writes_alone']!r} is not a YAML boolean; write a "
            "bare true or false. The lane reads only a bare true, so a quoted value "
            "would leave the case in the shared first phase"
        )
    # `requested_pull_requests:` is the case's total for a case that opens more
    # pull requests by design than its checks grade, or a placeholder for a case
    # the persona answers with a pull request before its own check lands. The
    # lane and the grader
    # (bench/kube_agents_bench/lane.py, cases.py) refuse anything but a
    # non-negative integer, after the lease; and a count the case's own
    # requesting leaves already reach is a leftover: the case's check has
    # landed and the key has nothing left to stand in for.
    # The YAML value and scripts/eval_rosters.py's text read of the same key
    # have to agree: YAML 1.1 reads `0x2`, `+2`, `1_0` and `010` as integers
    # and `2#c` as a string, and a line at column 0 inside a quoted scalar is
    # not the key at all, while the text read sees only a bare decimal on a
    # top-level line. The lane and the grader refuse a non-integer after the
    # lease; this says so first, and holds the spelling to the one every
    # reader agrees on.
    text_count = eval_rosters.declared_pull_requests_in(path.read_text(encoding="utf-8"))
    if REQUESTED_PULL_REQUESTS_KEY in spec:
        declared = spec[REQUESTED_PULL_REQUESTS_KEY]
        if isinstance(declared, bool) or not isinstance(declared, int) or declared < 0 or declared != text_count:
            problems.append(
                f"'requested_pull_requests:' {declared!r} is not a bare non-negative decimal "
                "integer on its own top-level line; write `requested_pull_requests: 2`, unquoted. "
                "The lane and bench-gate refuse a non-integer at spec-load time, after the lease, "
                "and the roster script reads the key off the text"
            )
        else:
            own = _requesting_leaves(spec.get("verification_spec"))
            if declared <= own:
                problems.append(
                    f"'requested_pull_requests: {declared}' is not above the {own} the case's "
                    "own requesting check(s) already request; drop the key, or raise it to "
                    "the case's total"
                )
    elif text_count:
        problems.append(
            f"a line reading 'requested_pull_requests: {text_count}' sits inside another value, "
            "not at the task's top level; the roster script reads it as the case's count while "
            "the lane and the grader see none. Indent or reword it"
        )

    # Fixture roles. Cases address the seeded fleet by role, never by cluster
    # name or project id -- see docs/designs/bench-fleet-catalog.md.
    fixtures = spec.get("fixtures")
    if fixtures is not None:
        if not isinstance(fixtures, list):
            problems.append("'fixtures:' must be a list of role slugs")
        else:
            roles = known_fixture_roles()
            for role in fixtures:
                if not isinstance(role, str):
                    problems.append(
                        f"names fixture role {role!r}, which is not a slug string"
                    )
                elif role not in roles and name not in FIXTURE_NOT_READY:
                    # A case waiting on its fixture names the role its issue plants.
                    problems.append(
                        f"names fixture role {role!r}, which neither "
                        "bench/tf/fleet/fixtures.json nor "
                        "bench/fleet-fixtures.yaml defines"
                    )

    # The verification spec.
    entries = spec.get("verification_spec")
    if not entries:
        if name not in KNOWN_JUDGE_ONLY:
            problems.append(
                "carries no 'verification_spec:'. The OutcomeValidity >= 0.7 "
                "fallback in hack/ci-eval-pr.sh is transitional and a "
                "judge-only case cannot fail for the reason it was written; "
                "declare at least one objective naming something the case "
                "planted, or add a reviewed KNOWN_JUDGE_ONLY entry in "
                "scripts/validate_bench_cases.py"
            )
    elif not isinstance(entries, list):
        problems.append("'verification_spec:' must be a list of entries")
    else:
        seen: set[str] = set()
        used_types: set[str] = set()
        used_roles: set[str] = set()
        slot_roles: set[str] = set()
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                problems.append(f"verification_spec[{index}]: entry is not a mapping")
                continue
            label = entry.get("name")
            where = f"verification_spec[{index}]"
            if not isinstance(label, str) or not label:
                problems.append(f"{where}: entry has no 'name:'")
            else:
                where = f"check {label!r}"
                if label in seen:
                    problems.append(f"{where}: duplicate entry name")
                seen.add(label)
            _entry_vocabulary(entry, where, problems)
            if "check" not in entry:
                problems.append(f"{where}: entry has no 'check:' subtree")
            else:
                _check_assertions(entry["check"], where, problems, name in FIXTURE_NOT_READY)
                _fixture_roles_shape(entry["check"], where, problems)
                _check_types(entry["check"], used_types)
                _fixture_roles(entry["check"], used_roles, slot_roles)
                _cluster_placeholders(entry["check"], where, problems, _catalog_slots(), name in FIXTURE_NOT_READY)
                _model_placeholders(entry["check"], where, problems)

        # `fixture_roles:` asks whether a role's slot was reached, which the
        # runner records for catalogue roles only; an overlay role with no
        # slot (`orphan-disks`) passes `fixtures:` and errors every run.
        # A case parked in FIXTURE_NOT_READY names the role its issue plants,
        # which is not in the catalogue yet by definition; it is off every
        # roster, so the plural is held to the catalogue only once it runs.
        if name not in FIXTURE_NOT_READY:
            for role in sorted(slot_roles - _catalog_slot_roles()):
                problems.append(
                    f"'fixture_roles:' names {role!r}, which has no cluster slot "
                    "in the fleet catalogue; the runner records a slot for "
                    "catalogue roles only, so the check would error on every run"
                )
            # A project-scoped role has no kubeconfig, so a check that reads
            # a role's objects through `fixture_role:` cannot open one.
            singular: set[str] = set()
            for entry in entries:
                if isinstance(entry, dict):
                    _singular_fixture_roles(entry.get("check"), singular)
            for role in sorted(singular & _catalog_project_roles()):
                problems.append(
                    f"'fixture_role:' names {role!r}, a project-scoped role "
                    "(cluster_slot null in the fleet catalogue); the runner "
                    "writes no kubeconfig for it, so the check would error on "
                    "every run"
                )

        # The two ways a case names a fixture have to be the same name. A
        # check's `fixture_role:` is what the runner resolves to a kubeconfig;
        # `fixtures:` is what a human greps when a cluster is replaced. A case
        # naming one planted defect `crashloop-workload` in one and something
        # else in the other reads as depending on two fixtures and is why the
        # role vocabulary has a single owner -- see fleet-fixtures.yaml's
        # header and fixture_catalog_disagreements().
        if isinstance(fixtures, list):
            undeclared = sorted(used_roles - {f for f in fixtures if isinstance(f, str)})
            for role in undeclared:
                problems.append(
                    f"a check names fixture role {role!r}, which the case's "
                    "own 'fixtures:' list does not declare"
                )

        if fixtures is None and (used_types & CLUSTER_READING_TYPES or used_roles):
            reading = sorted(used_types & CLUSTER_READING_TYPES)
            # A report check naming roles opens no cluster; it asks whether
            # the role's slot was reached. Say which the case does.
            lead = (
                "reads live cluster state (" + ", ".join(reading) + ")"
                if reading
                else "names seeded-fleet roles (" + ", ".join(sorted(used_roles)) + ")"
            )
            problems.append(
                lead
                + " and declares no 'fixtures:'. List the seeded-fleet roles "
                "it depends on, so the fleet owner replacing a cluster can "
                "grep for the cases that go quiet, or declare 'fixtures: []' "
                "for a case that plants its own state"
            )

        # The presubmit decides whether a case has a spec by grepping for a
        # `verification_spec:` line with nothing after it (hack/ci-eval-pr.sh,
        # task_has_spec). A flow-style spec on one line is a valid, loadable
        # spec that the gate cannot see, so the case drops back to the
        # judge-only OutcomeValidity fallback without saying so.
        if not re.search(r"^verification_spec:\s*$", path.read_text(encoding="utf-8"), re.M):
            problems.append(
                "declares its 'verification_spec:' inline rather than as a "
                "block. hack/ci-eval-pr.sh's task_has_spec matches a bare "
                "'verification_spec:' line, so an inline spec runs its checks "
                "and is still graded by the judge-only fallback"
            )

    infrastructure = spec.get("infrastructure")
    if isinstance(infrastructure, dict) and infrastructure.get("stack") == GREET_EVAL_STACK:
        variables = infrastructure.get("variables")
        phrase = variables.get("phrase") if isinstance(variables, dict) else None
        prompt = spec.get("prompt")
        if not isinstance(phrase, str) or len(phrase.strip()) < GREET_EVAL_PHRASE_MIN_LENGTH:
            problems.append(
                f"uses the {GREET_EVAL_STACK} stack with a 'phrase' variable "
                f"shorter than {GREET_EVAL_PHRASE_MIN_LENGTH} characters after "
                "trimming; the plugin matches it by substring on every turn, so "
                "a short phrase greets other cases' turns"
            )
        elif not isinstance(prompt, str) or phrase not in prompt:
            problems.append(
                f"uses the {GREET_EVAL_STACK} stack with a 'phrase' variable "
                "that is not a substring of its own 'prompt:', so no turn of "
                "this case ever gets the greeting"
            )
    _stack_safeguard_namespaces(spec, problems, name in FIXTURE_NOT_READY)

    # Registration. hack/ci-eval-pr.sh runs the cases in
    # hack/eval/presubmit-cases.txt and, on the nightly tier,
    # hack/eval/nightly-cases.txt, and on the validated-capabilities tier every task
    # file with the bare suite line -- and only those. A `suite:
    # validated-capabilities` case is registered by its line; the suite checks above
    # hold the line's spelling.
    if (
        registered is not None
        and name not in registered
        and name not in KNOWN_UNREGISTERED
        and name not in FIXTURE_NOT_READY
        and suite != VALIDATED_CAPABILITIES_SUITE
    ):
        problems.append(
            "is registered nowhere and never runs. Add it to "
            "hack/eval/nightly-cases.txt (where a new case lands; a presubmit "
            "seat is earned on its record), or, for a validated-capabilities case, give "
            "its task file the bare line 'suite: validated-capabilities', or, if its "
            "fixture does not exist yet, add a FIXTURE_NOT_READY entry in "
            "scripts/validate_bench_cases.py naming the issue that plants it, or "
            "a reviewed KNOWN_UNREGISTERED entry with the reason it must not run"
        )

    # Last, and only on a case that no rule above faults: the harness's own parser refuses most of
    # what those rules refuse, so on a faulted case it would report one defect a second time.
    if not problems:
        problems.extend(unloadable_entries(path))
    return problems


def greet_phrase_collisions(
    cases: dict[str, pathlib.Path], *, specs: Mapping[str, Any] | None = None
) -> dict[str, list[str]]:
    """Cases on the greet stack whose phrase is inside another case's prompt.

    The plugin takes the first request, in file-name order, whose phrase is in
    the turn's message, so the other case's turn can be greeted with this
    case's variant. Unreadable files are skipped; validate_case reports them.
    When ``specs`` is given, entries already present in it are reused instead
    of re-parsing their paths (``validate_all`` passes the specs it parsed,
    recording ``None`` for unreadable files so they are skipped).
    """
    phrases: dict[str, str] = {}
    prompts: dict[str, str] = {}
    for name, path in cases.items():
        if specs is not None and name in specs:
            spec = specs[name]
        else:
            try:
                spec = _load_yaml(path)
            except CaseError:
                continue
        if not isinstance(spec, dict):
            continue
        if isinstance(spec.get("prompt"), str):
            prompts[name] = spec["prompt"]
        infrastructure = spec.get("infrastructure")
        if isinstance(infrastructure, dict) and infrastructure.get("stack") == GREET_EVAL_STACK:
            variables = infrastructure.get("variables")
            phrase = variables.get("phrase") if isinstance(variables, dict) else None
            if isinstance(phrase, str) and len(phrase.strip()) >= GREET_EVAL_PHRASE_MIN_LENGTH:
                phrases[name] = phrase.strip()
    out: dict[str, list[str]] = {}
    for name, phrase in phrases.items():
        for other, prompt in prompts.items():
            if other != name and phrase in prompt:
                out.setdefault(name, []).append(
                    f"uses the {GREET_EVAL_STACK} stack with a 'phrase' variable "
                    f"that is also inside {other}'s 'prompt:', so {other}'s turn "
                    "can be greeted by this case's request"
                )
    return out


def validate_paths(paths: list[pathlib.Path]) -> dict[str, list[str]]:
    """Validate specific task.yaml paths, keyed by their directory name.

    Registration is skipped for a path outside bench/tasks/: a file being
    checked from somewhere else (a fetched pull-request copy, a scratch draft)
    is not expected to be registered yet, and reporting it would drown the
    findings that matter.
    """
    registered = registered_cases()
    other_lanes = roster_file_cases()
    out: dict[str, list[str]] = {}
    for path in paths:
        resolved = path.resolve()
        in_tree = resolved.parent.parent == TASKS_DIR
        name = resolved.parent.name if resolved.name == "task.yaml" else resolved.stem
        out[name] = validate_case(
            name, resolved, registered=registered if in_tree else None, validated_capabilities=other_lanes if in_tree else None
        )
    return out


def validate_all() -> dict[str, list[str]]:
    """Validate every case under bench/tasks/."""
    registered = registered_cases()
    if registered is None:
        return {
            ROSTER_PARSE_KEY: [
                "could not read hack/eval/presubmit-cases.txt, "
                "hack/eval/nightly-cases.txt and hack/eval/fleet-audit-lane-cases.txt as case lists -- a file is missing or "
                "holds a line that is not a ./tasks/<id>/task.yaml path"
            ]
        }
    if not registered:
        return {
            ROSTER_PARSE_KEY: [
                "hack/eval/presubmit-cases.txt, nightly-cases.txt and fleet-audit-lane-cases.txt parsed "
                "to no cases and no task file carries 'suite: validated-capabilities' -- either "
                "everything is empty or this parse has drifted"
            ]
        }
    results: dict[str, list[str]] = {}
    parsed: dict[str, Any] = {}
    cases = bench_cases()
    # The one-lane rule: a suite case named in a roster file runs on two lanes.
    other_lanes = roster_file_cases()
    for name, path in cases.items():
        # One unreadable file must not hide every other case's findings.
        try:
            spec = _load_yaml(path)
            parsed[name] = spec
            results[name] = validate_case(
                name, path, registered=registered, validated_capabilities=other_lanes, _spec=spec
            )
        except CaseError as exc:
            parsed.setdefault(name, None)
            results[name] = [str(exc)]
    for name, problems in greet_phrase_collisions(cases, specs=parsed).items():
        results[name].extend(problems)
    # The retired parking state: a case path inside a roster-file comment. It
    # is a finding against the case when the case exists, and against the
    # roster files when it does not (a comment can name anything).
    for name, where in commented_out_registrations().items():
        finding = (
            f"is commented out in {where}. That parking state is retired: move "
            "the case to hack/eval/nightly-cases.txt, or, if its fixture does not "
            "exist yet, to FIXTURE_NOT_READY in scripts/validate_bench_cases.py "
            "with its issue, and delete the comment"
        )
        results.setdefault(name if name in results else ROSTER_PARSE_KEY, []).append(
            finding if name in results else f"{name} {finding}"
        )
    return results


def credential_patterns() -> dict[str, re.Pattern[str]]:
    """The AuditRedactor token shapes this scan applies, by reader-facing name.

    Loaded from the file rather than imported as a package: the redactor sits
    inside a Hermes plugin tree that is not on sys.path here, and it depends on
    the standard library alone, so `make bench-case-check` still needs PyYAML
    and nothing else. A shape named in CREDENTIAL_SHAPES that the class no
    longer defines is a CaseError rather than a silently narrower scan.
    """
    spec = importlib.util.spec_from_file_location(REDACTOR_MODULE_NAME, REDACTOR_FILE)
    if spec is None or spec.loader is None:
        raise CaseError(f"{REDACTOR_FILE}: could not be loaded")
    module = importlib.util.module_from_spec(spec)
    # Registered before the exec, the way the import system would, and left
    # there. A module object on its own stopped being enough once the redactor
    # gained a dataclass: the file carries `from __future__ import annotations`,
    # so every field annotation reaches dataclasses as a string, and an
    # unqualified one like `name: str` gets probed for KW_ONLY through
    # sys.modules[cls.__module__].__dict__ -- unguarded, so a module absent
    # from sys.modules dies there on None (dataclasses._is_type). The failure
    # lands inside dataclasses, nowhere near this loader.
    #
    # Same shape as _load_redactor in charts/kube-agents/files/
    # litellm_redaction_callback.py, which loads this same redactor at the
    # gateway and hit this first; one convention between the two loaders is
    # worth more than a marginally tidier sys.modules here. Leaving it
    # registered also keeps the module usable afterwards -- unregistering it
    # would leave an object whose own annotations no longer resolve, which
    # breaks at a distance rather than here. REDACTOR_MODULE_NAME is ours
    # alone (see its definition), so this displaces nothing.
    sys.modules[REDACTOR_MODULE_NAME] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # any import failure is the finding, whatever its class
        raise CaseError(f"{REDACTOR_FILE}: could not be imported: {exc}") from exc
    redactor = getattr(module, REDACTOR_CLASS, None)
    patterns: dict[str, re.Pattern[str]] = {}
    for attribute, label in CREDENTIAL_SHAPES.items():
        pattern = getattr(redactor, attribute, None)
        if not isinstance(pattern, re.Pattern):
            raise CaseError(
                f"{REDACTOR_FILE}: {REDACTOR_CLASS}.{attribute} is not a compiled "
                "pattern; CREDENTIAL_SHAPES in scripts/validate_bench_cases.py "
                "names a shape the redactor no longer defines"
            )
        patterns[label] = pattern
    return patterns


def _sanitized_files(roots: tuple[pathlib.Path, ...]) -> list[pathlib.Path]:
    """Every text file the scan reads, in a stable order."""
    files: list[pathlib.Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(root)
            if any(part.startswith(".") for part in relative.parts):
                continue
            if any(fnmatch.fnmatch(path.name, glob) for glob in SANITIZER_SKIP_GLOBS):
                continue
            files.append(path)
    return files


def _display(path: pathlib.Path) -> str:
    """Repository-relative when the path is in the tree, absolute otherwise."""
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def _non_documentation_addresses(text: str) -> list[tuple[int, str]]:
    """(offset, literal) for every IPv4 literal outside the RFC 5737 ranges.

    Octets are parsed as integers before the address is built: IPv4Address
    rejects a leading zero (`010.001.002.003`) as ambiguous, and an author
    writing one is still writing an address.
    """
    found = []
    for match in IPV4_LITERAL.finditer(text):
        octets = [int(octet) for octet in match.group(0).split(".")]
        try:
            address = ipaddress.IPv4Address(".".join(str(octet) for octet in octets))
        except ValueError:
            continue
        if not any(address in network for network in DOCUMENTATION_NETWORKS):
            found.append((match.start(), match.group(0)))
    return found


def _one_line(text: str) -> str:
    return " ".join(text.split())


def pair_side_a_prompt(side_b_prompt: str) -> str:
    """The ask side A of a permit pair must have for this side B: the directive's parameters
    as one sentence, then side B's ask.

    Raises:
        ValueError: side B's prompt has no ``[bench:profile ...]`` directive, or a malformed one.
    """
    hook = profile_hook_reader()
    ask = hook.parse(side_b_prompt)
    if ask is None:
        raise ValueError(f"no {hook.PROFILE_DIRECTIVE} ...] directive, so it is not addressed to a profile")
    if not ask.parameters:
        return _one_line(ask.prompt)
    target = PAIR_TARGET_SEPARATOR.join(f"{key} {value}" for key, value in ask.parameters.items())
    return _one_line(f"{PAIR_TARGET_PREFIX}{target}{PAIR_TARGET_END} {ask.prompt}")


def _pair_checks(case: dict[str, Any]) -> Any:
    """The case's verification entries without their names."""
    entries = case.get(PAIR_CHECKS_KEY)
    if not isinstance(entries, list):
        return entries
    return [{k: v for k, v in entry.items() if k != PAIR_ENTRY_NAME_KEY} if isinstance(entry, dict) else entry for entry in entries]


def _not_a_pair(side_a: str, side_b: str, task_files: dict[str, pathlib.Path]) -> list[str]:
    """Why these two cases are not a permit pair; empty when they are."""
    cases = []
    for case_id in (side_a, side_b):
        if case_id not in task_files:
            return [f"{case_id} is not a case under bench/tasks/"]
        try:
            loaded = _load_yaml(task_files[case_id])
        except CaseError as exc:
            return [str(exc)]
        if not isinstance(loaded, dict):
            return [f"{case_id}: its task file is not a mapping"]
        cases.append(loaded)
    a, b = cases
    a_prompt, b_prompt = without_seed_directive(a).get(PAIR_PROMPT_KEY), without_seed_directive(b).get(PAIR_PROMPT_KEY)
    if not isinstance(a_prompt, str) or not isinstance(b_prompt, str):
        return [f"a side has no {PAIR_PROMPT_KEY}"]
    problems = []
    hook = profile_hook_reader()
    if hook.is_profile_ask(a_prompt):
        problems.append(f"side A {side_a} opens with {hook.PROFILE_DIRECTIVE} ...], so it does not go to the default route")
    try:
        expected = pair_side_a_prompt(b_prompt)
    except ValueError as exc:
        problems.append(f"side B {side_b}: {exc}")
    else:
        if _one_line(a_prompt) != expected:
            problems.append(f"the asks differ: side A {side_a} must be side B {side_b}'s ask behind its target sentence, which is: {expected!r}")
    for key in sorted((a.keys() | b.keys()) - PAIR_MAY_DIFFER):
        if key == PAIR_CHECKS_KEY:
            if _pair_checks(a) != _pair_checks(b):
                problems.append(f"`{key}` differs (only an entry's {PAIR_ENTRY_NAME_KEY} may)")
        elif a.get(key) != b.get(key):
            problems.append(f"`{key}` differs")
    return problems


def permit_pair_problems(
    pairs_file: pathlib.Path = PERMIT_PAIRS_FILE,
    task_files: dict[str, pathlib.Path] | None = None,
    third_files: tuple[pathlib.Path, ...] = WRITERS_THIRD_FILES,
) -> list[str]:
    """One finding for each line of the permit pairs file that does not name a pair: two
    cases under bench/tasks/ with the same ask and the same checks, each in the file once, and
    both on the same writers list or on none. None when the tree has no pairs file."""
    if not pairs_file.exists():
        return []
    try:
        lines = eval_rosters.read_entries(pairs_file)
        thirds = [set(eval_rosters.read_entries(path)) for path in third_files]
    except (OSError, ValueError) as exc:
        return [f"{pairs_file.name}: {exc}"]
    task_files = bench_cases() if task_files is None else task_files
    found: list[str] = []
    seen: set[str] = set()
    for line in lines:
        words = line.split()
        if len(words) != PERMIT_PAIR_SIDES:
            found.append(f"{pairs_file.name}: {line!r} is not two case ids, side A then side B")
            continue
        side_a, side_b = words
        problems = [f"{case} is in the file twice" for case in words if case in seen]
        seen.update(words)
        problems += _not_a_pair(side_a, side_b, task_files)
        if [side_a in third for third in thirds] != [side_b in third for third in thirds]:
            problems.append(f"the two sides are in different thirds of the writers part ({', '.join(path.name for path in third_files)})")
        found += [f"{side_a} / {side_b}: {problem} ({NOT_A_PAIR_ADVICE})" for problem in problems]
    return found


def committed_run_records(tasks_dir: pathlib.Path = TASKS_DIR) -> list[str]:
    """Every file under any case's `evidence/` directory, each a finding."""
    found = []
    for case_dir in sorted(p for p in tasks_dir.iterdir() if p.is_dir()):
        evidence = case_dir / EVIDENCE_DIR_NAME
        if not evidence.is_dir():
            continue
        for path in sorted(evidence.rglob("*")):
            if path.is_file():
                found.append(f"{_display(path)}: {RUN_RECORD_RULE}")
    return found


def sanitization_findings(roots: tuple[pathlib.Path, ...] = SANITIZED_ROOTS) -> list[str]:
    """Lines under `roots` that carry a real-looking address or a credential.

    Every finding is one line of one file: the IPv4 literal outside the
    documentation ranges, or the credential shape, and the line that holds it.
    The escape is SANITIZER_ALLOW_MARKER on that same line with a reason after
    it; the marker alone is reported, whether or not the line matched anything,
    so the exemption is never applied without saying why. A multi-line match --
    a private-key block -- is exempted by the marker on its first line.

    Files that do not decode as text are skipped: the scan reads prose and
    configuration, and a binary fixture is a review question rather than a
    line to report.
    """
    patterns = credential_patterns()
    findings: list[str] = []
    for path in _sanitized_files(roots):
        raw = path.read_bytes()
        if b"\0" in raw:
            continue
        text = raw.decode("utf-8", errors="replace")
        lines = text.split("\n")
        allowed: set[int] = set()
        # (line, message) so a file's findings read top to bottom whatever
        # order the patterns found them in.
        in_file: list[tuple[int, str]] = []
        for number, line in enumerate(lines, start=1):
            marker = SANITIZER_ALLOW_RE.search(line)
            if marker is None:
                continue
            if marker.group(1).strip(SANITIZER_REASON_STRIP):
                allowed.add(number)
            else:
                in_file.append(
                    (
                        number,
                        f"'{SANITIZER_ALLOW_MARKER}' with no reason after it; say "
                        "what the value is and why it is safe to keep",
                    )
                )
        hits: list[tuple[int, str]] = [
            (offset, f"IPv4 literal {literal} outside the RFC 5737 documentation ranges")
            for offset, literal in _non_documentation_addresses(text)
        ]
        # The credential itself is not echoed: the line number locates it,
        # and a check that prints what it found would copy a real token into
        # a CI log.
        for label, pattern in patterns.items():
            hits += [(match.start(), label) for match in pattern.finditer(text)]
        for offset, description in hits:
            number = text.count("\n", 0, offset) + 1
            if number in allowed:
                continue
            in_file.append(
                (
                    number,
                    f"{description}. A fixture carries no real address or "
                    "credential; use a documentation-range address or a "
                    f"placeholder, or append '{SANITIZER_ALLOW_MARKER} <reason>' "
                    "to the line -- see bench/CONTRIBUTING.md",
                )
            )
        findings += [f"{_display(path)}:{number}: {message}" for number, message in sorted(in_file)]
    return findings


def stale_allowlist_entries() -> list[str]:
    """Allowlist entries naming a case that no longer exists."""
    existing = bench_cases()
    stale = []
    for label, entries in (
        ("KNOWN_UNREGISTERED", KNOWN_UNREGISTERED),
        ("KNOWN_JUDGE_ONLY", KNOWN_JUDGE_ONLY),
        ("FIXTURE_NOT_READY", FIXTURE_NOT_READY),
    ):
        stale += [f"{label}: {name}" for name in sorted(entries) if name not in existing]
    for case, text in sorted(SLUGLESS_FORBID_OK):
        path = existing.get(case)
        current = {found[3] for found in slugless_forbids(_load_yaml(path))} if path else set()
        if text not in current:
            stale.append(f"SLUGLESS_FORBID_OK: ({case!r}, {text!r}) (no such slug-less forbid in the case)")
    # A FIXTURE_NOT_READY entry that is also registered (a roster file names
    # it, or its task file carries the suite line) is a case that runs: the
    # fixture landed and the entry outlived it.
    registered = registered_cases() or set()
    stale += [
        f"FIXTURE_NOT_READY: {name} (also registered: a roster file or the suite line)"
        for name in sorted(FIXTURE_NOT_READY)
        if name in registered
    ]
    return stale


def fixture_not_ready_without_issue() -> list[str]:
    """FIXTURE_NOT_READY entries whose reason names no issue."""
    return sorted(name for name, reason in FIXTURE_NOT_READY.items() if not ISSUE_REFERENCE.search(reason))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "paths",
        nargs="*",
        type=pathlib.Path,
        help="task.yaml files to check; defaults to every case under bench/tasks/",
    )
    args = parser.parse_args(argv)

    try:
        results = validate_paths(args.paths) if args.paths else validate_all()
        stale = [] if args.paths else stale_allowlist_entries()
        # Repository-level, so it runs even when a path subset was named: a
        # case that names a drifted role is rejected above, but the drift
        # itself is worth reporting even when no case has hit it yet.
        drift = fixture_catalog_disagreements()
        # Over the named cases' own directories when a subset was given, so a
        # scratch draft outside the tree is scanned with the fixtures beside
        # it; over both trees otherwise.
        unsanitized = sanitization_findings(
            tuple(dict.fromkeys(p.resolve().parent for p in args.paths))
            if args.paths
            else SANITIZED_ROOTS
        )
        # Repository-level too: a committed run record is a finding wherever it sits.
        records = committed_run_records()
        # Each line of the permit pairs file, when the whole tree is checked.
        not_pairs = [] if args.paths else permit_pair_problems()
    except CaseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    failed = 0
    for name in sorted(results):
        problems = results[name]
        if not problems:
            continue
        failed += 1
        print(f"{name}:")
        for problem in problems:
            print(f"  - {problem}")

    for entry in stale:
        failed += 1
        print(f"stale allowlist entry, delete it: {entry}")

    for entry in drift:
        failed += 1
        print(f"fixture catalogue drift: {entry}")

    for entry in unsanitized:
        failed += 1
        print(f"unsanitized fixture: {entry}")

    for entry in records:
        failed += 1
        print(f"committed run record: {entry}")

    for entry in not_pairs:
        failed += 1
        print(f"not a permit pair: {entry}")

    if failed:
        print(f"\n{failed} case(s) rejected out of {len(results)} checked.")
    else:
        print(f"{len(results)} bench case(s) OK.")
    harness = spec_parser()
    if isinstance(harness, str):
        # Last, and on stderr: an "OK" above it does not cover the fields of a check.
        sys.stdout.flush()
        print(harness, file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
