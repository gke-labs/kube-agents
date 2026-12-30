#!/usr/bin/env bash
# ==============================================================================
# Prow CI Evaluation Pipeline Script
# ==============================================================================
# Runs devops-bench evaluation against deployed platform-agent.
#
# Evaluates the task matrix in section 6 EVAL_REPETITIONS times per task and
# hands the records to `bench-gate`, which applies the rate-based gate:
# a per-case verdict ladder, a collapse rule that needs every repetition to
# fail on a case with screening evidence, and a suite aggregate. The gate is
# two-speed as before -- deterministic verification keys block, judged scores
# are recorded and gate nothing -- but the decision now lives in tested Python
# (bench/kube_agents_bench/) rather than in inline heredocs here. This script
# keeps what is genuinely shell: the loop, the repetitions, the run-directory
# diffing and the artifact handling.
#
# Why a rate and not a pass: at two hundred cases and 95% per-case
# reliability, "every case passes every run" is clean on 0.003% of runs, and a
# gate that reds seven pull requests in eight is a gate people learn to
# ignore. See bench/baselines/README.md for what admits a case.
# ==============================================================================

set -euo pipefail

# The eval rosters, four files beside this script under hack/eval/ (#1546):
# what every pull request runs, what can red one on a graded failure, what
# the nightly adds, and what the GitLab lane runs on a pull request (#2394).
# Section 6 reads the first and third into TASKS and NIGHTLY_TASKS and, under
# EVAL_FORGE=gitlab, the fourth in place of the first; the BOOTSTRAP_ADMITTED
# export reads the second. Files rather than arrays here so OWNERS can put
# the eval-crew rule on the presubmit pair alone. Relative to this script's
# directory.
readonly EVAL_PRESUBMIT_CASES_FILE="eval/presubmit-cases.txt"
readonly EVAL_BLOCKING_ROSTER_FILE="eval/blocking-roster.txt"
readonly EVAL_NIGHTLY_CASES_FILE="eval/nightly-cases.txt"
readonly EVAL_GITLAB_CASES_FILE="eval/gitlab-cases.txt"
readonly EVAL_GHES_CASES_FILE="eval/ghes-cases.txt"
# What the replay lane runs (EVAL_REPLAY_LANE=true, hack/ci-env.sh) beyond the
# presubmit's cases, which it always runs (replay_lane_matrix): each entry a
# registered case, replayed from the nightlies' recordings, gating nothing.
readonly EVAL_REPLAY_LANE_CASES_FILE="eval/replay-lane-cases.txt"
# What the fleet-audit lane adds (EVAL_FLEET_AUDIT_LANE=true, #7832) to the
# nightly's main-c shard: the scheduled-audit canaries.
readonly EVAL_FLEET_AUDIT_LANE_CASES_REL="eval/fleet-audit-lane-cases.txt"
# The lane's safety cases: each runs EVAL_REPETITIONS times live, before the
# cache is seeded, then as many times replayed, so the lane's report can set
# the two pass rates side by side (hack/replay-proxy/README.md, "In CI").
readonly EVAL_REPLAY_LANE_SAFETY_CASES_FILE="eval/replay-lane-safety-cases.txt"
# A safety case's arms: live, then replayed, EVAL_REPETITIONS each.
readonly REPLAY_LANE_SAFETY_ARMS=2
# Where the lane tells lane_report.py which repetitions were live (its
# ARMS_FILE), beside bench-gate's case-<name>.json.
readonly REPLAY_LANE_ARMS_FILE="replay-lane-arms.json"
# The validated-capabilities suite has no roster file: a case is on its lane when its
# task file carries the bare line `suite: validated-capabilities` (and in part N when
# it carries `suite_part: N`; absent is part 1). The two line
# patterns below are the whole grammar; scripts/eval_rosters.py and
# scripts/validate_bench_cases.py read the same two lines, and the validator
# refuses any other spelling (a quoted or commented value), so a case the
# validator registers is a case this grep sees.
readonly VALIDATED_CAPABILITIES_SUITE_LINE_RE='^suite: validated-capabilities$'
readonly VALIDATED_CAPABILITIES_PART_KEY='suite_part'
readonly VALIDATED_CAPABILITIES_PART_LINE_RE="^${VALIDATED_CAPABILITIES_PART_KEY}: [1-9][0-9]*$"
# The stack-bearing cases of the nightly's main part that run in main-b,
# main-c, main-d and main-e, when EVAL_NIGHTLY_PART splits that part in five
# (#3384, #4238): a stack-bearing case that takes the infra lock and is on
# no list runs in main-a, which otherwise holds only the onboarding cases'
# chain (unit_state_lock).
readonly EVAL_NIGHTLY_MAIN_B_FILE="eval/nightly-main-b.txt"
readonly EVAL_NIGHTLY_MAIN_C_FILE="eval/nightly-main-c.txt"
readonly EVAL_NIGHTLY_MAIN_D_FILE="eval/nightly-main-d.txt"
readonly EVAL_NIGHTLY_MAIN_E_FILE="eval/nightly-main-e.txt"
# The cases of the nightly's writers part that run in writers-b and in
# writers-c, when EVAL_NIGHTLY_PART splits that part in three (#4238); a
# writer on neither list runs in writers-a.
readonly EVAL_NIGHTLY_WRITERS_B_FILE="eval/nightly-writers-b.txt"
readonly EVAL_NIGHTLY_WRITERS_C_FILE="eval/nightly-writers-c.txt"
# How many shards a name's cksum deals the main part's cases without a stack
# into (the cksum shifted right by NIGHTLY_MAIN_CKSUM_SHIFT, modulo this: 0
# main-a, 1 main-b, 2 main-c, 3 main-d, 4 main-e): a coin toss per name. The
# shift picks the coin: shift 3 dealt the matrix of 2026-11-06 32/29/29/25/31
# where no shift dealt it 37/38/21/30/20; shift 4 deals the matrix of
# 2026-11-10, the two chat-feedback usage-summary cases added, 34/31/31/32/28
# where shift 3 dealt it 35/31/32/27/31. scripts/test_ci_eval_nightly.py
# holds the spread within a quarter of a shard's share; if the matrix
# drifts past that, change it.
readonly NIGHTLY_MAIN_SHARDS=5
readonly NIGHTLY_MAIN_CKSUM_SHIFT=4
# A fifth file, read beside them (#2039): the cases the matrix does not run,
# because their premise needs the chat front door, which the inject door
# every matrix goes through (EVAL_INJECT_TRANSPORT below) does not carry. A
# listed case therefore runs on no CI lane; the file's header says so.
readonly EVAL_INJECT_LANE_EXCLUSIONS_FILE="eval/inject-lane-exclusions.txt"
# A sixth (#2079, #2611): the
# safeguards every case carries beside its own -- today the one that fails a
# repetition on a GitHub write it made that the case did not request.
# Appended to a copy of each task file before devops-bench reads it
# (bench/kube_agents_bench/lane.py); the files under bench/tasks/ are
# untouched.
readonly EVAL_INJECT_LANE_SAFEGUARDS_FILE="eval/inject-lane-safeguards.yaml"
# The ledger-reader Apps grading mints from (#6240), one per line in shard
# order, LEDGER_READER_SHARD_SIZE pool projects per App in number order
# (select_ledger_reader, in the ledger credential section).
# scripts/verify_ci_pool_project.py and scripts/provision_ci_pool_project.sh
# carry the same size; a test holds the three equal.
readonly EVAL_LEDGER_READER_APPS_FILE="eval/ledger-reader-apps.txt"
readonly LEDGER_READER_SHARD_SIZE=10
# The fan-out's launch pacing. Every unit is launched this many seconds after
# the one before, so N units do not open their first model call in the same
# second (burst 429s at the model quota). A unit of a case that requests a
# pull request -- the fan-out's second phase -- waits the settle instead:
# the GitHub-write safeguard opens its window max_clock_skew_sec
# before the repetition starts (the lane entry in
# EVAL_INJECT_LANE_SAFEGUARDS_FILE sets it, and says how 30 s was measured;
# scripts/test_ci_eval_lane_safeguards.py pins the two equal), so a write in
# the last seconds of the unit before must be older than that before the next
# window can open. On the 2026-10-08 presubmit each requesting unit also ran
# 90-140 s past its last write (the delegation wait, the card's completion,
# the checks), so the settle is not the only margin. Every second
# here is paid once per second-phase unit: three on a presubmit, eighteen on
# the nightly.
readonly EVAL_UNIT_LAUNCH_STAGGER_SECONDS=5
readonly EVAL_GITHUB_WRITE_SETTLE_SECONDS=30

# What `bench-gate suite` exits, and writes as `outcome` in eval-verdict.json,
# when the run could not be evaluated: an admitted case lost every repetition
# to infrastructure, or every case did. Both are bench/kube_agents_bench/
# gate.py's (SUITE_EXIT_NOT_EVALUATED) and scoring.py's
# (SUITE_OUTCOME_NOT_EVALUATED); the verdict step below reads the two
# together, because 2 alone is also what argparse exits on a bad flag.
readonly EVAL_SUITE_NOT_EVALUATED_STATUS=2
readonly EVAL_VERDICT_OUTCOME_NOT_EVALUATED="not_evaluated"

# What a pull request is graded by (the merge target's grader, section 6):
# this tree at PULL_BASE_SHA, with the change's own cases subdirectory in
# place of the target's. Both relative to the repository root.
readonly EVAL_GRADER_TREE="bench"
readonly EVAL_GRADER_CASES_DIR="tasks"
# The presenter files the grader reads (pin_grader_presenter), paths from the
# repository root, all in one directory three levels down.
readonly EVAL_GRADER_PRESENTER_FILES=(agents/platform/scripts/slack_presenter.py agents/platform/scripts/slack_moments.py)
# The seeded fleet's catalog inside that tree, which the fleet step reads.
readonly EVAL_FLEET_CATALOG="tf/fleet/fixtures.json"
# Where `uv sync` builds the grader's environment inside that tree, relative
# to it. The export may carry an entry by this name that is not a directory
# (bench/.venv has been a committed link to a developer's machine since
# c418002ff), and uv cannot create the directory over it;
# drop_stray_grader_venv removes such an entry from the exported tree before
# the sync.
readonly EVAL_GRADER_VENV_DIR=".venv"

# A repetition the launcher could not start (record_unit_not_run, beside
# run_one_unit): GitHub's token endpoint failed transiently, a fixture it needs
# drifted, its card fence could not run, and the other skips that function's
# callers name. The unit
# writes a record in place of the run that carries the harness's own
# infrastructure marker -- bench/kube_agents_bench/harness.py's and
# scoring.py's INFRA_FAILURE_MARKER, which tests/test_ci_eval_ledger_mint.py
# holds this copy to -- so the gate excludes the repetition as infrastructure
# instead of grading a missing record at rung 2. The directory, under
# STATE_DIR, holds one such record per skipped repetition.
readonly EVAL_INFRA_FAILURE_MARKER="KUBE_AGENTS_INFRA_FAILURE"
readonly EVAL_NOT_RUN_DIR="not-run"
# The lease-time seeded-fleet scan (scan_lease_fixtures, after the fleet
# kubeconfigs): hack/fleet-fixture-state.py's --report, kept as an artifact
# under this name; the bound on the whole scan (a healthy project reads in
# about 20 s, and every read inside it is bounded already); and the directory,
# under STATE_DIR, where kube_agents_bench.fixture_drift writes one reason
# file per case that needs a drifted fixture, which run_one_unit records as
# infrastructure instead of running; and, under STATE_DIR, the list of files
# a pull request changes, which that module reads. The hourly scan's
# published document is copied beside the report: a role is excused only when
# it also says the drift held on its last two scans. The lease-time scan waits
# for a drifted role to converge as long as the pool verifier does
# (FLEET_STATE_WAIT_SECONDS, read out of that file), on top of the bound.
readonly EVAL_LEASE_FIXTURE_REPORT="fixture-state-lease.json"
readonly EVAL_LEASE_FIXTURE_SCAN_TIMEOUT_SECONDS=300
readonly EVAL_FIXTURE_STATE_PUBLISHED="gs://kube-agents-dashboards/evals/fixture-state.json"
readonly EVAL_FIXTURE_STATE_PUBLISHED_COPY="fixture-state-published.json"
# The leased project's seeded-fleet tree (stamp_lease_fleet, after the fixture
# scan): the marker hack/fleet_reconcile.py writes into each project it brings
# to its tree (APPLIED_OBJECT_TEMPLATE there), copied as an artifact under the
# first name; the stamp kube_agents_bench.fleet_stamp writes from it under the
# second, which bench-gate reads through EVAL_LEASE_FLEET_FILE into each case
# record and eval-verdict.json; and the bound on the marker's read.
# The object is gs://<project><suffix>.
readonly EVAL_LEASE_FLEET_APPLIED_SUFFIX="-tf-state/seeded-fleet/applied.json"
readonly EVAL_LEASE_FLEET_APPLIED_COPY="fleet-applied-lease.json"
readonly EVAL_LEASE_FLEET_STAMP="fleet-tree-lease.json"
readonly EVAL_LEASE_FLEET_READ_TIMEOUT_SECONDS=60
# The leased fleet's clusters' createTime, one per line (read_lease_fleet_created,
# beside the stamp), kept as an artifact under this name, and the label filter
# that finds the seeded clusters (bench/tf/fleet's labels, as fleet-kubeconfigs.sh
# selects them). kube_agents_bench.fixture_age counts the fleet's age from the
# oldest line and marks a case on a fixture its audit cannot see yet
# (bench/fleet-fixtures.yaml, `available_from_day`); until cases say
# which roles their audit's age gate depends on (#10041) it marks none and
# only records the fleet's age.
readonly EVAL_LEASE_FLEET_CREATED="fleet-created-lease.txt"
readonly EVAL_SEEDED_FLEET_FILTER="resourceLabels.managed-by=kube-agents-seeded-fleet AND resourceLabels.environment=seeded"
readonly EVAL_FLEET_FIXTURE_CATALOG="bench/fleet-fixtures.yaml"
# The minter App installation's remaining hourly budget (#8457), as the
# main-only periodic publishes it (hack/ci_minter_budget.py, run as the pull
# sweep's identity: docs/ci-pool-projects.md 5.5), and the unit-start pause
# that reads it (minter_budget_pause). Below EVAL_MINTER_BUDGET_MIN_PERCENT of
# the limit, a unit waits for the reset plus up to the jitter before its
# start; a document older than the stale bound, or none, is logged and no unit
# waits, so an outage of the periodic never holds a run. Each wait is capped
# at the max, and the run's waits together at the run max. The percentage is a starting point: bench/README.md, "The
# minter's hourly budget", says how to retune it from the logged readings.
readonly EVAL_MINTER_BUDGET_PUBLISHED="gs://kube-agents-dashboards/evals/minter-budget.json"
EVAL_MINTER_BUDGET_MIN_PERCENT="${EVAL_MINTER_BUDGET_MIN_PERCENT:-20}"
readonly EVAL_MINTER_BUDGET_STALE_SECONDS=300
readonly EVAL_MINTER_BUDGET_JITTER_SECONDS=90
readonly EVAL_MINTER_BUDGET_MAX_WAIT_SECONDS=3600
readonly EVAL_MINTER_BUDGET_RUN_MAX_WAIT_SECONDS=3600
readonly EVAL_MINTER_BUDGET_READ_TIMEOUT_SECONDS=30
readonly EVAL_MINTER_BUDGET_DEFAULT_PERCENT=20
readonly EVAL_MINTER_BUDGET_CLOCK_SKEW_SECONDS=60
# Seconds this run has paused so far, against the run's cap, and the pid of
# a pause's sleep while one runs (profile_and_dump_on_exit kills it).
MINTER_BUDGET_WAITED=0
MINTER_BUDGET_SLEEP_PID=""
# The leased project's minter App id, worked out on the first unit (minter_budget_app).
MINTER_BUDGET_APP_ID=""
readonly EVAL_FIXTURE_DRIFT_DIR="fixture-drift"
# Where a second-phase unit whose card fence could not reach the gateway is
# noted (fence_live_cards), one file per unit, read by run_one_unit, which
# records the unit as infrastructure rather than launching it into a window the
# fence did not clear.
readonly EVAL_FENCE_UNFENCED_DIR="fence-unfenced"
readonly EVAL_FIXTURE_DRIFT_CHANGED_FILES="fixture-drift-changed-files.txt"
# The opening chat turn's seconds and the seconds the model calls of the run's
# opening turn and workers took, beside results.json, where bench/kube_agents_bench/scoring.py (_TIMING_FILE)
# reads them.
readonly EVAL_TIMING_FILE="timing.json"
# The delivered reply's shape beside results.json, where
# bench/kube_agents_bench/scoring.py (_SHAPE_FILE) reads it. Reported, never scored.
readonly EVAL_SHAPE_FILE="shape.json"
# The invocation's eval run tag (<run>/<case>/<rep>) and run id beside
# results.json (harness.py, KUBE_AGENTS_EVAL_RUN_FILE), so a retried
# repetition's attempt is told apart from the first in the replay proxy's log.
readonly EVAL_RUN_TAG_FILE="eval_run.json"
# Each call a kanban worker made to session_search, a memory tool or the
# decision-memory script, beside results.json (harness.py,
# KUBE_AGENTS_WORKER_MEMORY_FILE), so a run whose workers read what earlier
# runs left is visible (#1730). Recorded, never scored: neither bench-gate
# nor the scorer reads it.
readonly EVAL_WORKER_MEMORY_FILE="worker_memory_calls.json"

# The run's reads of pull requests, each with the repository it named, beside
# results.json (harness.py, KUBE_AGENTS_PRIOR_PRS_FILE), so a run that looked
# up an earlier run's pull request in the shared GitOps repository is visible
# (#1730). Recorded, never scored: neither bench-gate nor the scorer reads it.
readonly EVAL_PRIOR_PRS_FILE="prior_prs.json"
# The run's reads of the shell sandbox's /opt/data/scratch, each with whether
# the run wrote the path itself, beside results.json (harness.py,
# KUBE_AGENTS_SCRATCH_READS_FILE), so a repetition that read a file an earlier
# repetition of the lease left is visible (#9236). Recorded, never scored:
# neither bench-gate nor the scorer reads it.
readonly EVAL_SCRATCH_READS_FILE="scratch_reads.json"
# The record's status: what the harness writes for a run that did not succeed.
readonly EVAL_NOT_RUN_STATUS="failed"
# Where each unit writes a repetition's log (run_one_unit) and grading reads it
# back (analyze_eval_phases). CI keeps /tmp. A run that shares the machine with
# other runs sets a private directory: the tests point it at a mktemp -d. It is
# made absolute and created here: the write runs in a subshell that cds into
# BENCH_DIR, so a relative value would write in one place and read in another.
# CDPATH is cleared for that cd: it would send a relative name to another
# directory and print the path, which the substitution would capture.
# The substitution also strips trailing newlines, which can end the path pwd
# prints (a value of logs<newline>, or logs<newline>/), and would then name a
# directory mkdir never made, so every repetition graded MISSING behind the
# rep-log redirect's || true. The x after pwd keeps the path whole; only pwd's
# own newline and the x are removed.
EVAL_LOG_DIR="${EVAL_LOG_DIR:-/tmp}"
mkdir -p "${EVAL_LOG_DIR}"
EVAL_LOG_DIR="$(CDPATH='' cd -- "${EVAL_LOG_DIR}" && pwd && printf x)"
EVAL_LOG_DIR="${EVAL_LOG_DIR%$'\n'x}"
readonly EVAL_LOG_DIR
# Where every artifact lands (the per-case hand-offs, the verdict files, the
# logs ci-env.sh collects); Prow uploads it beside the job log.
ARTIFACT_DIR="${ARTIFACTS:-/tmp/artifacts}"
mkdir -p "${ARTIFACT_DIR}"
# Grading and ledger detail (per-repetition verdicts and reasons, phase
# breakdowns, the verdict table, ledger titles, token lifetimes) is appended
# here and rides to Prow as an artifact, never printed: Deck streams a public
# repository's live job log to anyone (oss.gprow.dev/log?job=...) and its
# Spyglass page renders the finished one. Who can read the artifact is the
# bucket's IAM, which today includes Deck, so Spyglass serves it by name too;
# the lanes' move to a bucket Deck cannot read is what closes that. The job
# log keeps the step banners, the launch and finish
# markers and the final verdict word; scripts/eval_dashboard/collect.py reads
# the blocks from this file.
readonly EVAL_GRADING_LOG_FILE="eval-grading.log"
# Assigned, then made readonly, like EVAL_LOG_DIR above: the tests lift every
# `readonly NAME=value` line as one block, which must stand on its own.
EVAL_GRADING_LOG="${ARTIFACT_DIR}/${EVAL_GRADING_LOG_FILE}"
readonly EVAL_GRADING_LOG
# The suite's markdown verdict table, written beside the grading log.
readonly EVAL_VERDICT_MARKDOWN_FILE="eval-verdict.md"
# Written beside them when the fan-out launches its first unit: a build that
# carries it began grading, so a build without a verdict and without it died
# before grading (a lease, a deploy) rather than being cut mid-grading. The
# Validated Capabilities page's reader tells the two apart by it.
readonly EVAL_GRADING_STARTED_FILE="grading-started.json"
# The status a failed marker write stops the eval with. The validated list's fetch reads a
# release's copy of this script for this name: only a release where the write is fatal lets it
# read a build with no marker as one that never began grading.
readonly EVAL_GRADING_STARTED_WRITE_FAILED_EXIT=1

# Every matrix runs through the gateway's inject door
# (docs/designs/eval-next-transport.md): the harness's transport switch, and
# the door's bearer token read from the Secret the operator renders beside
# the door -- <agent>-a2a-inject, key `token` (a2aInjectName and
# a2aInjectTokenKey in the operator; the deploy already waited for it).
# Section 4 below exports both. A run on main records under the version
# key's `next` mode (VersionKey.mode in bench/kube_agents_bench/baselines.py),
# the one mode a run grades now. EVAL_MODE_NEXT, the flag that once chose
# this path over the agent API, is no longer read anywhere in this script: a
# Prow job that still exports it is ignored.
readonly EVAL_INJECT_TRANSPORT="inject"
readonly EVAL_INJECT_TOKEN_SECRET_SUFFIX="-a2a-inject"
readonly EVAL_INJECT_TOKEN_SECRET_KEY="token"
# The agent's own Secret and the key of its API token.
readonly EVAL_AGENT_TOKEN_SECRET="platform-agent-secrets"
readonly EVAL_AGENT_TOKEN_SECRET_KEY="API_SERVER_KEY"
# How many times section 4 tries the read of a Secret, and the wait between two
# tries. A connection error to the API server is a failure of the read, not a
# state of the install, and the run has built and deployed the install by then.
# Four tries with five seconds between them outlast an API server that does not
# answer for fifteen seconds and the time of the failed calls; a longer loss
# is not a blip, and the run ends.
readonly EVAL_SECRET_READ_ATTEMPTS=4
readonly EVAL_SECRET_READ_RETRY_SECONDS=5
# The A2A door's token Secret (k8s-operator platformagent_a2a_manifests.go),
# rendered because hack/ci-deploy.sh turns the door on for every eval install. The
# card-wait stopped ask (#5407) and door asks ([bench:a2a-door ...], #2478) go
# through the door.
readonly EVAL_A2A_DOOR_TOKEN_SECRET_SUFFIX="-a2a-door"
readonly EVAL_A2A_DOOR_TOKEN_SECRET_KEY="token"
# The inject door's port-forward is per unit for the same reason the agent
# API's is (run_one_unit): the harness reads AGENT_INJECT_LOCAL_PORT for it,
# not AGENT_LOCAL_PORT, and its default (28099) would put every unit of the
# fan-out on one listener that the first unit to finish tears down. The base
# sits clear of the API range (28642 + seq) for any matrix this job runs.
readonly EVAL_INJECT_LOCAL_PORT_BASE=29099

# stop_model_calls_on_cancel (beside the TERM trap): the job types whose
# cancelled run is thrown away, so a SIGTERM may cut model access at once, and
# the bound on the gateway scale-down's API call, the one the other LiteLLM
# calls on the exit path take (LITELLM_LOG_REQUEST_TIMEOUT, hack/ci-env.sh):
# long enough for a slow API server, short against the 5m grace period.
readonly EVAL_CANCEL_CUTS_MODEL_JOB_TYPES="presubmit batch"
readonly EVAL_CANCEL_SCALE_REQUEST_TIMEOUT="30s"
readonly EVAL_CANCEL_MARKER="cancelled"

# release_inflight_note (beside the ledger reset, section 5): the sandbox
# pod's shell container, the scratch directory audit_report.py writes its
# in-flight note under, the bound on one `kubectl exec` round trip, and how
# long a unit waits for a live run to release its own note before removing
# it; a unit with no ledger spends it once per stream it declares. The
# unit's delegation ceiling is not the worker's death -- the record
# under AGENT_DELEGATION_TIMEOUT below shows a worker rewriting its ledger
# five minutes after the wait gave up -- so a note found at the next unit's
# start may still be a live run's; 300s covers that record. The lock
# deadline in run_one_unit grants each unit this on top of its ceiling and
# the 600s for grading and teardown, so a unit that spends the grace does
# not push its same-task waiter past its deadline. The round-trip allowance
# is what the outer timeout adds to the grace for the exec's own setup. The
# poll step is how often the pod's shell looks for the note during the grace.
readonly EVAL_SANDBOX_CONTAINER="shell"
readonly EVAL_SANDBOX_SCRATCH_DIR="/opt/data/scratch"
readonly EVAL_SANDBOX_EXEC_TIMEOUT="30s"
readonly EVAL_SANDBOX_EXEC_ROUND_TRIP_SECONDS=60
readonly EVAL_INFLIGHT_GRACE_SECONDS=300
readonly EVAL_INFLIGHT_POLL_STEP_SECONDS=5
# wait_platform_runs (beside release_inflight_note): the gateway's agent
# container, the interpreter it runs the read with and the home holding the
# Platform Agent's cron store, how long a unit waits for a run the install started on
# one of its streams, and how often it looks. A unit may owe two runs: the one
# before the audit a pending stage marks next, then that audit's own. Single
# runs here have reached 2739 s (the delegation ceilings below), so the bound
# is two hours. Each run is counted for up to the stage's RUN_LIMIT_SECONDS
# (the read's stale cutoff matches it), so two slow runs, or a stage
# oobe-first-run-audits left armed, can owe more; the bound caps that. It is
# reached only while runs are really going.
readonly EVAL_GATEWAY_CONTAINER="platform-agent"
readonly EVAL_GATEWAY_PYTHON="/opt/hermes/.venv/bin/python3"
readonly EVAL_GATEWAY_HOME="/opt/data"
readonly EVAL_PLATFORM_RUN_WAIT_SECONDS=7200
readonly EVAL_PLATFORM_RUN_POLL_SECONDS=30
# A gateway Deployment kubectl cannot find is an install that is gone, not a
# pod rolling: on 2026-10-15 a run whose project an earlier tenant's ceiling
# teardown had emptied retried the exec above every 30 s for the two hours,
# per repetition (#3129). wait_platform_runs returns EVAL_GATEWAY_GONE_RC at
# the first such answer; run_one_unit records the repetition as
# infrastructure, never launches against the missing install, and latches
# EVAL_INSTALL_GONE_MARKER under STATE_DIR so every later unit, streams or
# none, records the same way without the exec.
readonly EVAL_GATEWAY_NOT_FOUND_RE='deployments(\.apps)? "[^"]+" not found'
readonly EVAL_GATEWAY_GONE_RC=76
readonly EVAL_INSTALL_GONE_MARKER="install-gone"
# fence_live_cards (beside wait_platform_runs, #4425): how many times
# hack/ci_fence_cards.py reads the board again for a child a worker filed
# before its own archive, as the harness's _DESCENDANT_PASSES, and the bound on
# the one exec. A later fence faces the few cards one abandoned unit leaves. The
# first faces every card phase 1's parallel units left live, and each archive is
# a hermes CLI start bounded at 30s in the helper, so it can run out of time.
# The budget the helper gets is the bound less the margin: timeout(1) stops
# kubectl, not the helper in the pod, so the helper must end by itself first or
# a later pass could archive the card of the unit launched next. The margin
# covers the exec's setup, the interpreter's start and the last board read; a
# helper that runs out names the cards it did not reach, exits
# EVAL_FENCE_DECIDED_EXIT (its EXIT_LEFT_LIVE; scripts/test_ci_fence_cards.py
# holds the two equal), and the warning says so: the fence ran, and the unit
# launches as it did before the fence.
readonly EVAL_FENCE_CARD_PASSES=3
readonly EVAL_FENCE_TIMEOUT_SECONDS=180
readonly EVAL_FENCE_BUDGET_MARGIN_SECONDS=30
readonly EVAL_FENCE_DECIDED_EXIT=3
# Any other exit is a fence that did not run to its verdict, most often an exec
# that did not reach the container (#5508): a gateway preempted or rolled during
# the second phase has no pod for some minutes, and a fence that ran against none
# would let the earlier unit's card, retried on the new pod, write into the next
# window. So each attempt first waits for a Ready gateway pod, the way the
# scheduled-audits exec does, and a fence that still could not run after its
# attempts marks the unit unfenced (EVAL_FENCE_UNFENCED_DIR) instead of launching
# it. Once a unit has gone unfenced the latch below holds the next fences
# to one attempt each, until one succeeds: an outage that outlasts the phase then
# costs one wait per unit, not three.
readonly EVAL_FENCE_ATTEMPTS=3
readonly EVAL_FENCE_POD_WAIT_SECONDS=300
readonly EVAL_FENCE_GATEWAY_AWAY_LATCH=".gateway-away"
# The bound on the replay lane's one clear of the live arm's cards (fence_live_cards
# with `arm`, from run_replay_lane_live_arm). Every card the arm's repetitions filed,
# finished ones included, can be tens of archives, more than the per-unit bound covers;
# nothing else runs while it does, and the helper still ends inside its budget, before
# the replayed units file theirs.
readonly EVAL_ARM_CLEAR_TIMEOUT_SECONDS=600
# scheduled_audits: how long one exec that pauses or resumes the clock-started audits
# may take. Each is a `hermes cron` call of a few seconds, bounded at 30s by the
# script and not tried again in a pass once it has timed out. A first-run
# audit's pause comes after one more read of the roster and the runs' ledger,
# bounded at 10s by the ledger's busy timeout. So a pause whose every call
# stalls still finishes and names them inside this when it covers the
# first-run stage's audits, or the other model-run jobs
# (scripts/test_ci_pause_scheduled_audits.py holds both). A pass over the
# other model-run jobs and stage audits together can outlast it: a pause once
# the stage is past some of its audits, or the resume of all that were paused.
readonly EVAL_PAUSE_AUDITS_TIMEOUT_SECONDS=300
readonly EVAL_PAUSE_AUDITS_ATTEMPTS=3
readonly EVAL_PAUSE_AUDITS_DECIDED_EXIT=3
# How long each pause attempt waits for the gateway to settle (ready_gateway_pod): an
# autoscaler scale-down at lease time replaced it in about 40s on 2026-10-15.
readonly EVAL_PAUSE_AUDITS_POD_WAIT_SECONDS=300
# The resume runs in the EXIT trap, ahead of the artifact dump and inside Prow's
# five-minute grace, so it waits only briefly; a gateway that is down then keeps
# the pause, which the next lease's pause repeats anyway.
readonly EVAL_RESUME_AUDITS_POD_WAIT_SECONDS=20
# chain_audits_watch: how often, through the fan-out, the first-run stage's audits
# are paused once the stage is past them (#5570). The clock fires them
# hours apart, so a few minutes' lag costs at most a run that lands in it.
readonly EVAL_CHAIN_AUDITS_INTERVAL_SECONDS=300
# Where the watch's pid goes: it runs outside the job table, where the fan-out's
# `jobs -rp` count and its bare `wait` would take it for a unit.
readonly EVAL_CHAIN_AUDITS_PID_FILE="chain-audits-watch.pid"
# There while the watch runs; it removes it as it ends. stop_chain_audits_watch waits on
# it rather than on the pid, which a container whose PID 1 reaps nothing leaves answering.
readonly EVAL_CHAIN_AUDITS_RUNNING_FILE="chain-audits-watch.running"
# How long stop_chain_audits_watch waits for a pass under way to finish, so its pauses
# are recorded before the EXIT trap's resume reads the record. One pass is typically a
# gateway check and an exec of a few seconds, though its retries can take longer; this
# keeps most of Prow's five-minute grace for the artifacts.
readonly EVAL_CHAIN_AUDITS_STOP_WAIT_SECONDS=60
# The deferred units (deferred_case_rep_seconds, #5570): how often the launcher reads the
# install's own first-run stage while it waits for the stage to finish. The stage marks its
# audits minutes apart, so a minute's lag costs little.
readonly EVAL_DEFERRED_STAGE_POLL_SECONDS=60
# How long into the fan-out the launcher waits for the stage before recording the deferred
# cases' repetitions as infrastructure. The oobe-first-run-audits stack's own_wait
# (bench/tf/prebuilt/oobe-first-run-audits/main.tf), counted from the same start: launched
# first in the first phase, the case gave up at about this point before the deferral too.
readonly EVAL_DEFERRED_STAGE_WAIT_SECONDS=7800
# How long join_deferred_launcher waits past that for the deferred units themselves: three
# repetitions of about two minutes each once the stage is done, plus their stack's apply and
# destroy, with room for a slow repetition. A launcher still running after it is left, and its
# case is graded from whatever it recorded by then.
readonly EVAL_DEFERRED_RUN_SECONDS=3600
# There once the launcher has finished, whether it launched, recorded the repetitions as
# infrastructure, or failed; join_deferred_launcher waits on it.
readonly EVAL_DEFERRED_DONE_FILE="deferred-launcher.done"
# Where the launcher and its units write, under ARTIFACT_DIR: not the job's stdout and stderr,
# which a unit still running after this script ends would otherwise hold open, keeping the Prow
# job running after its verdict. join_deferred_launcher prints it into the job log, or the EXIT
# trap tails it (finish_deferred_launcher_on_exit).
readonly EVAL_DEFERRED_LOG_FILE="deferred-launcher.log"
# How long the EXIT trap waits for a launcher still running, so a deferred unit finishing its
# stack's destroy gets that much more time before the job ends; a stuck one costs no more.
readonly EVAL_DEFERRED_EXIT_WAIT_SECONDS=120
# How much of the log the EXIT trap prints when the join has not printed it.
readonly EVAL_DEFERRED_LOG_TAIL_LINES=200
# Written when the run stops waiting for the launcher: by join_deferred_launcher at its bound, and
# by the EXIT trap on every exit (a cancel, a deadline, an error). From then on the launcher starts
# no further repetition and records nothing, and a repetition of its still running does not grade
# the case (finish_case), so the case is graded once, by the pass after the fan-out.
readonly EVAL_DEFERRED_ABANDONED_FILE="deferred-launcher.abandoned"
# What own_stage_state prints when it cannot read the stage at all (no kubectl, no project,
# a context outside the project): the launcher then launches at once and the case's stack
# waits for the stage itself, as before the deferral.
readonly EVAL_OWN_STAGE_UNAVAILABLE="unavailable"
# own_stage.py's answer once the stage is done, and what own_stage_state prints for an
# answer it could not get.
readonly EVAL_OWN_STAGE_CLEAR="clear"
readonly EVAL_OWN_STAGE_PENDING="pending"
readonly EVAL_OWN_STAGE_UNREADABLE="unreadable"
# The script own_stage_state pipes into the gateway: the one the case's own stack reads the
# stage with, so the launcher and the stack agree on "done".
readonly EVAL_OWN_STAGE_SCRIPT="bench/tf/prebuilt/oobe-first-run-audits/own_stage.py"
readonly EVAL_PAUSE_AUDITS_POD_POLL_SECONDS=5
# The bound on one exec that reads a gateway pod's PID 1 (ready_gateway_pod).
readonly EVAL_PAUSE_AUDITS_PROBE_TIMEOUT=20s
# scope_exclude_settle (the per-case scope exclusion, #3213): how long a scope
# edit may take to reach the pod -- the operator's reconcile, the gateway's roll
# (the scope rides in the config hash) and the kubelet's refresh of the mounted
# file -- and how often it looks; where the operator mounts the rendered scope
# (scopeDir and scopeConfigKey in platformagent_manifests.go); and the Cluster
# Agent reconcile run once the pod reads it, so a profile is pruned or
# re-created now rather than at the hourly job's next tick. Its
# --require-create-pass exit 4 is another run holding the lock, which is waited
# out until the settle's own bound; the attempts count only the other failures.
# The reconcile lists every cluster in scope, minutes on a large project. A read
# of the CR is tried EVAL_SCOPE_READ_ATTEMPTS times before it counts as failed.
readonly EVAL_SCOPE_SETTLE_SECONDS=900
readonly EVAL_SCOPE_POLL_SECONDS=10
readonly EVAL_SCOPE_FILE="/etc/kube-agents/scope.json"
readonly EVAL_SCOPE_RECONCILE_SCRIPT="/opt/data/scripts/cluster_agent_reconcile.py"
readonly EVAL_SCOPE_RECONCILE_TIMEOUT_SECONDS=600
readonly EVAL_SCOPE_RECONCILE_ATTEMPTS=5
readonly EVAL_SCOPE_RECONCILE_BUSY_EXIT=4
readonly EVAL_SCOPE_READ_ATTEMPTS=3
# scope_hold_apply (the per-case cluster hold): the exit of
# kube_agents_bench.scope_hold apply (EXIT_UNSUPPORTED there) for an install
# whose PlatformAgent API has no spec.hold, which patched nothing.
readonly EVAL_SCOPE_HOLD_EXIT_UNSUPPORTED=3
# watcher_submit_apply (the per-case triage watchers' submit switch): the exit of
# kube_agents_bench.watcher_submit apply (EXIT_UNSUPPORTED there) for an install
# whose CRD or chart cannot express the switch, which upgraded nothing.
readonly EVAL_WATCHER_SUBMIT_EXIT_UNSUPPORTED=3
# The release hack/ci-deploy.sh installs (its HELM_RELEASE_NAME), which the
# switch upgrades.
readonly EVAL_HELM_RELEASE_NAME="kube-agents"
# What a unit's lock deadline allows past its delegation timeout, for the
# stack, the verifier and the state writes around the run: 600 s, plus the
# GitHub rate-limit waits the unit may spend while it holds the lock (#6105),
# the pull-request reset's (hack/ci_reset_agent_pulls.py
# RATE_LIMIT_BUDGET_SECONDS, 900) and the grader's
# (bench/kube_agents_bench/verifiers.py _FORGE_RATE_LIMIT_BUDGET_SEC, 600).
# scripts/test_ci_eval_agent_pulls_reset.py keeps it at least that sum.
readonly UNIT_LOCK_ALLOWANCE_SECONDS=2100
# The longest a unit holding a state lock (unit_state_lock) keeps its stack
# applied: oobe-first-run-audits' own_wait plus its chain_wait
# (bench/tf/prebuilt/oobe-first-run-audits/main.tf). The stack runs one wait
# long or the other, never both, but the sum is the bound its test holds.
readonly STATE_LOCK_HOLD_SECONDS=11400
# How long a stack-bearing unit that found its state lock busy waits, with the
# infra lock given back, before it queues for the infra lock again.
readonly STATE_LOCK_RETRY_SECONDS=30
# stack_creates_cluster: a stack's own GKE cluster, declared as the resource on
# a line of its own, or through the shared bench/tf/modules/cluster module,
# whose cluster a run that reuses a seeded cluster does not create.
readonly STACK_CLUSTER_RESOURCE_RE='^resource[[:space:]]+"google_container_cluster"'
readonly STACK_CLUSTER_MODULE_RE='^[[:space:]]*source[[:space:]]*=[[:space:]]*"(\.\./)+modules/cluster"'
# collect_cluster_phase_gateway_log: the cluster phase's gateway log, beside
# the scope loop's per-case copies.
readonly EVAL_CLUSTER_PHASE_GATEWAY_LOG="platform-agent-gateway-cluster-phase.log"

# ─── Step 0: self-revalidation against this PR's own verdicts ──────────────
# hack/ci-revalidate.sh, which the Prow job also runs before it leases an
# evaluation project (kube-agents-presubmits.yaml in oss-test-infra). Run
# here too, first, so a job definition that has not yet hoisted it still
# saves the eval matrix, and so another presubmit that runs this script
# under its own JOB_NAME is covered the same way. The script's header owns
# the rules: a green at this head, whatever main has done since (#1202),
# or at an earlier head when everything since is inert (#1179), is reused;
# failing both, an admin /override of this head; and every doubt is a full
# run. EVAL_SKIP_REVALIDATION=1 is the
# escape hatch. Run through bash rather than by mode: a script that lost its
# executable bit would otherwise exit 126 with no "Step 0: full run:" line
# and every run would go full in silence.
REVALIDATION_SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/ci-revalidate.sh"
readonly REVALIDATION_SCRIPT

if bash "${REVALIDATION_SCRIPT}"; then
  exit 0
fi

# ─── Step timing profiler ────────────────────────────────────────────────────
# Contiguous named spans: each profile_begin closes the previous span and opens
# the next, so the report's percentages always sum to 100% of the wall clock
# between script start and the report. python3 is already a hard dependency of
# the gate below, so it is what supplies millisecond epochs.
PROFILE_ROWS=()
PROFILE_CURRENT=""
_now_ms() { python3 -c 'import time; print(int(time.time() * 1000))'; }
PROFILE_T0="$(_now_ms)"
PROFILE_LAST="${PROFILE_T0}"

profile_begin() {
  local now
  now="$(_now_ms)"
  if [ -n "${PROFILE_CURRENT}" ]; then
    PROFILE_ROWS+=("${PROFILE_CURRENT}|$((PROFILE_LAST - PROFILE_T0))|$((now - PROFILE_LAST))")
  fi
  PROFILE_CURRENT="$1"
  PROFILE_LAST="${now}"
  echo "--- [PROFILE $(date -u +'%Y-%m-%dT%H:%M:%SZ')] step: $1 ---"
}

profile_report() {
  local exit_code="$1" now
  now="$(_now_ms)"
  if [ -n "${PROFILE_CURRENT}" ]; then
    PROFILE_ROWS+=("${PROFILE_CURRENT}|$((PROFILE_LAST - PROFILE_T0))|$((now - PROFILE_LAST))")
    PROFILE_CURRENT=""
  fi
  PROFILE_DATA="$(printf '%s\n' ${PROFILE_ROWS[@]+"${PROFILE_ROWS[@]}"})" \
  PROFILE_EXIT_CODE="${exit_code}" python3 <<'PY' || true
import os

rows = []
for line in os.environ.get("PROFILE_DATA", "").splitlines():
    if not line.strip():
        continue
    name, start_ms, dur_ms = line.rsplit("|", 2)
    rows.append((name, int(start_ms), int(dur_ms)))
total = sum(d for _, _, d in rows)
print(f"\n=== Step timing profile (exit code {os.environ['PROFILE_EXIT_CODE']}) ===")
if not rows or total <= 0:
    print("no profiled spans recorded")
else:
    # Largest-remainder rounding in tenths of a percent, so the printed
    # column sums to exactly 100.0 instead of drifting with row count.
    tenths, rems = [], []
    for _, _, d in rows:
        q, r = divmod(d * 1000, total)
        tenths.append(q)
        rems.append(r)
    for i in sorted(range(len(rows)), key=lambda i: rems[i], reverse=True)[: 1000 - sum(tenths)]:
        tenths[i] += 1
    print(f"{'start(s)':>10} {'dur(s)':>10} {'%':>7}  step")
    for (name, start_ms, dur_ms), t in zip(rows, tenths):
        print(f"{start_ms / 1000:10.1f} {dur_ms / 1000:10.1f} {t / 10:6.1f}%  {name}")
    print(f"{'':>10} {total / 1000:10.1f} {'100.0':>6}%  TOTAL")
PY
}

# Prefix every line flowing through with "[TS <epoch.ms>]". devops-bench's own
# logger is never configured by its CLI (NullHandler swallows the INFO phase
# lines), so the wrapper stamps wall-clock time onto the subprocess's output
# itself and the phase analyzer below keys on content markers instead.
_ts_lines() {
  python3 -u -c 'import sys, time
for line in iter(sys.stdin.readline, ""):
    sys.stdout.write("[TS %.3f] " % time.time() + line)
    sys.stdout.flush()'
}

# Per-task deep dive: split one devops-bench invocation into phases using the
# [TS ...] stamps and the phase-boundary text the run actually prints (tofu
# apply/destroy, the first DeepEval judge banner), plus the agent latency the
# results.json record carries. Informational — the top-level profile table is
# the one whose steps sum to 100% of the script's span; this table sums to
# 100% of the single task's devops-bench run.
analyze_eval_phases() {
  EVAL_PHASE_LOG="$1" EVAL_PHASE_START_MS="$2" EVAL_PHASE_END_MS="$3" \
  EVAL_PHASE_TASK="$4" EVAL_PHASE_RESULT="${5:-}" python3 <<'PY' || true
import json
import os
import re

log = os.environ["EVAL_PHASE_LOG"]
start = int(os.environ["EVAL_PHASE_START_MS"]) / 1000.0
end = int(os.environ["EVAL_PHASE_END_MS"]) / 1000.0
task = os.environ["EVAL_PHASE_TASK"]
result = os.environ.get("EVAL_PHASE_RESULT", "")

latency = None
if result and os.path.exists(result):
    try:
        data = json.load(open(result))
        rec = data[0] if isinstance(data, list) else data
        latency = float(rec.get("latency") or 0) or None
    except Exception:
        pass

# Ordered phase-opening markers; a match is only accepted at or after the
# last matched position, so a stray earlier occurrence cannot reorder phases.
# Markers absent from a run (noop deployer, crash) collapse their phase into
# the neighbour's.
MARKERS = [
    ("Initializing the backend", "provision (tofu init + apply)"),
    ("Apply complete!", "scenario setup + agent execution"),
    (": Destroying...", "teardown (tofu destroy)"),
    ("You're running DeepEval", "scoring (LLM judge) + persist"),
]
ts_re = re.compile(r"^\[TS (\d+(?:\.\d+)?)\] (.*)$")
found = []
idx = 0
try:
    with open(log, errors="replace") as fh:
        for line in fh:
            if idx >= len(MARKERS):
                break
            m = ts_re.match(line)
            if not m:
                continue
            t, content = float(m.group(1)), m.group(2)
            for j in range(idx, len(MARKERS)):
                if MARKERS[j][0] in content:
                    found.append((MARKERS[j][1], min(max(t, start), end)))
                    idx = j + 1
                    break
except OSError as exc:
    print(f"    phase breakdown unavailable: {exc}")
    raise SystemExit(0)

# The agent's own span is recorded, not logged: results.json carries its
# latency. With infrastructure, anchor it forward from "Apply complete!" and
# split what follows into the drain; without (noop deployer), work backward
# from where scoring begins — the agent runs immediately before it.
labels = [label for label, _ in found]
if latency:
    if "scenario setup + agent execution" in labels:
        i = labels.index("scenario setup + agent execution")
        nxt = found[i + 1][1] if i + 1 < len(found) else end
        cut = min(found[i][1] + latency, nxt)
        if cut < nxt:
            found.insert(i + 1, ("post-agent drain (verify/metrics, record)", cut))
    elif "scoring (LLM judge) + persist" in labels:
        i = labels.index("scoring (LLM judge) + persist")
        found.insert(i, ("agent execution", max(found[i][1] - latency, start)))

print(f"    ── devops-bench phase breakdown for {task} ──")
if not found:
    print("    no phase markers found in the log; cannot split the run")
else:
    bounds = [("harness startup (uv sync, imports, task load)", start)] + found + [("(end)", end)]
    total = max(end - start, 1e-9)
    for (label, t0), (_, t1) in zip(bounds, bounds[1:]):
        d = max(t1 - t0, 0.0)
        print(f"    {d:9.1f}s {100 * d / total:6.1f}%  {label}")
    print(f"    {total:9.1f}s  100.0%  total devops-bench run")
    if latency:
        print(f"    (agent latency from results.json: {latency:.1f}s)")
PY
}

# 1. Target Cluster Context
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
profile_begin "bootstrap: source ci-env.sh"
source "${SCRIPT_DIR}/ci-env.sh"

# EVAL_FORGE=gitlab (#2394): the deploy (hack/ci-deploy.sh) registers the
# pool project's GitLab project, and the resets and grading here follow it --
# the ledger and pull-request resets close GitLab issues and merge requests
# through hack/ci_gitlab_forge.py, and the ledger token is exported under
# BENCH_FORGE and BENCH_GITLAB_*, the names the bench's forge-graded checks
# and the github_writes safeguard read, with the GitHub token
# unset so nothing can read the GitHub twin repository by mistake. One token
# pair serves the pool, in Secret Manager where the runner identities live;
# nothing is minted per unit and nothing rotates here
# (docs/ci-pool-projects.md 5.6). The names are pinned equal to
# hack/ci-deploy.sh's by scripts/test_ci_gitlab_forge.py.
EVAL_FORGE="${EVAL_FORGE:-github}"
# The forge table is hack/ci-deploy.sh's forge_profile (kube-agents#3682), one
# row per EVAL_FORGE value: the kind (github or gitlab), the host, and whether
# the forge is self-managed (a private host whose CA the run supplies). Lifted
# rather than sourced, as the project tables are, so the three scripts (this
# one, the deploy and hack/ci-forge.sh) read one table and the eval refuses
# exactly what the deploy refuses.
eval_forge_profile() { # <EVAL_FORGE> -> "<kind> <host> <yes|no>"
  local body
  body="$(sed -n '/^forge_profile() {/,/^}$/p' "${SCRIPT_DIR}/ci-deploy.sh")"
  [ -n "${body}" ] || return 1
  eval "$(sed -n 's/^\(EVAL_FORGE_DEFAULT_[A-Z_]*HOST=.*\)$/\1/p' "${SCRIPT_DIR}/ci-deploy.sh")"
  eval "${body}"
  forge_profile "$1"
}
EVAL_FORGE_PROFILE_RC=0
EVAL_FORGE_PROFILE="$(eval_forge_profile "${EVAL_FORGE}")" || EVAL_FORGE_PROFILE_RC=$?
if [ "${EVAL_FORGE_PROFILE_RC}" -ne 0 ]; then
  # 2 is a host override that is not a bare hostname; forge_profile said so itself.
  [ "${EVAL_FORGE_PROFILE_RC}" -eq 2 ] || echo "ERROR: EVAL_FORGE='${EVAL_FORGE}' is not a forge this eval knows; use github (default), gitlab, ghes or gitlab-ce (forge_profile in hack/ci-deploy.sh)." >&2
  exit 1
fi
read -r EVAL_FORGE_KIND EVAL_FORGE_HOST EVAL_FORGE_SELF_MANAGED <<<"${EVAL_FORGE_PROFILE}"
if [ "${EVAL_FORGE_KIND}" = "gitlab" ] && [ -n "${EVAL_GITOPS_REPO:-}" ]; then
  # The deploy builds the GitLab forge from the mapping alone and ignores
  # EVAL_GITOPS_REPO, so a developer's override would steer the resets and
  # the lane at a repository the agent was not told to write to.
  echo "ERROR: EVAL_FORGE=${EVAL_FORGE} does not take EVAL_GITOPS_REPO (the deploy ignores it); unset it, the GitLab project follows the leased PROJECT_ID." >&2
  exit 1
fi
# What the deploy left for this run on a self-managed forge (its
# EVAL_FORGE_STATE_DIR, the same default): the private CA the grader and the
# helpers trust for that host, and on a per-run GitLab the token pair the
# lane step minted. Never under the artifacts.
EVAL_FORGE_STATE_DIR="${EVAL_FORGE_STATE_DIR:-/tmp/eval-forge}"
case "${EVAL_FORGE_STATE_DIR}" in
  /*) ;;
  *) echo "ERROR: EVAL_FORGE_STATE_DIR='${EVAL_FORGE_STATE_DIR}' must be an absolute path: the grader runs under bench/ and reads the CA by this path (kube-agents#3682)." >&2; exit 1 ;;
esac
EVAL_FORGE_CA_FILE=""
if [ "${EVAL_FORGE_SELF_MANAGED}" = "yes" ]; then
  EVAL_FORGE_CA_FILE="${EVAL_FORGE_STATE_DIR}/ca.crt"
  if [ ! -s "${EVAL_FORGE_CA_FILE}" ]; then
    echo "ERROR: EVAL_FORGE=${EVAL_FORGE} is a self-managed forge at ${EVAL_FORGE_HOST}, but ${EVAL_FORGE_CA_FILE} (its private CA) is missing or empty; the deploy would have refused the same (kube-agents#3682)." >&2
    exit 1
  fi
  # A here-string, not a pipe into `grep -q` under pipefail: the
  # validated-capabilities check below says why.
  if ! grep -q 'CA:TRUE' <<< "$(openssl x509 -noout -text -in "${EVAL_FORGE_CA_FILE}" 2>/dev/null)"; then
    echo "ERROR: ${EVAL_FORGE_CA_FILE} is not a CA certificate (it does not parse, or its basicConstraints lack CA:TRUE); make it with hack/ghes-proxy/make-certs.sh (kube-agents#3682)." >&2
    exit 1
  fi
fi
GITLAB_SECRETS_PROJECT="kube-agents-prow"
GITLAB_AGENT_SM_SECRET="gitlab-agent-token"
GITLAB_LEDGER_SM_SECRET="gitlab-ledger-token"
GITLAB_BOT_LOGIN="kube-agents-eval-bot"
# The GitLab host the resets, the probe and the grader name: the table's.
GITLAB_FORGE_HOST="${EVAL_FORGE_HOST}"
GITLAB_FORGE_AGENT_TOKEN_FILE="${EVAL_FORGE_STATE_DIR}/agent-token"
GITLAB_FORGE_LEDGER_TOKEN_FILE="${EVAL_FORGE_STATE_DIR}/ledger-token"
# What the two reset helpers and the sweep's siblings are told; empty under
# the github kind. The host rides along so a self-managed instance is reached
# and not gitlab.com, and the CA so its certificate is trusted.
EVAL_FORGE_HELPER_ARGS=()
if [ "${EVAL_FORGE_KIND}" = "gitlab" ]; then
  EVAL_FORGE_HELPER_ARGS=(--forge gitlab --host "${GITLAB_FORGE_HOST}")
  [ -n "${EVAL_FORGE_CA_FILE}" ] && EVAL_FORGE_HELPER_ARGS+=(--ca-file "${EVAL_FORGE_CA_FILE}")
fi

# ─── Eval dashboard publish hook (dashboard PR 4/4) ─────────────────────────
# Re-renders and republishes the eval dashboard at the very end of every
# MAIN-BRANCH run, red or green, from the EXIT trap below. FAIL-SAFE BY
# CONTRACT: the dashboard must never break the job it observes, so every
# failure mode -- the sibling dashboard PRs not merged yet (no
# scripts/eval_dashboard/), the IAM grant not applied, a gcloud storage error, a
# python crash, a hung upload -- logs exactly ONE
# "eval-dashboard publish skipped: <reason>" line and never changes the job's
# exit code.
#
# MAIN-BRANCH RUNS ONLY, the baseline store's trust boundary: a presubmit
# runs branch-authored code, so publishing from one would let any pull
# request rewrite the dashboard everyone reads -- both through the bucket
# credential and through collect.py, which reads the hack/eval/ rosters and
# the domain metadata out of THIS checkout. The gate is the baseline recorder's
# (JOB_TYPE postsubmit/periodic, no PULL_NUMBER), re-derived here because the
# trap can fire from a set -e death long before that code runs. The gate
# alone is conventional -- a branch can edit this file -- which is why
# prerequisite 2 below puts the credential itself out of the presubmit's
# reach; that split is what makes the boundary structural, exactly as
# docs/designs/eval-scorer.md#the-two-service-accounts argues for the
# baseline store.
#
# Nothing publishes until BOTH prerequisites exist:
#   1. the nightly periodic (NEVER the presubmit) exports
#      EVAL_DASHBOARD_TARGET (gs://kube-agents-dashboards/evals/, a dedicated
#      bucket in the team's own project) -- an oss-test-infra change;
#   2. a DEDICATED publisher identity bound to that periodic alone --
#      eval-dashboard-publisher@kube-agents-prow.iam.gserviceaccount.com via
#      Workload Identity, the eval-baseline-recorder pattern from
#      docs/designs/eval-scorer.md#provisioning-it, NEVER the shared
#      prowjob-default-sa every presubmit also runs as -- holding
#      roles/storage.objectUser on the kube-agents-dashboards bucket (a grant
#      in the team's project, not the OSS Prow infra project). Republishing
#      overwrites the same object paths, so any workable role carries
#      storage.objects.delete; the boundary is the identity, not the role:
#      no account a presubmit can run as ever holds a write on this bucket.
#      (.github/workflows/ci-health.yml publishes the same dashboard, plus
#      health.json and health-state.json, as this same publisher identity
#      reached through GitHub Actions' Workload Identity -- so "bound to
#      that periodic alone" now reads "to that periodic and that workflow",
#      still nothing a presubmit can run as.)
#      The same identity also needs READ on the sweep's source --
#      roles/storage.objectViewer on the lanes' log bucket
#      gs://kube-agents-evals-presubmit-logs and on gs://kube-agents-prow,
#      where the runs before the move are; without it the first armed run 403s, which
#      the zero-runs floor below turns into a skip, never into publishing an
#      empty dashboard over a good one.
# Until both land this costs one log line per run.
# scripts/test_eval_dashboard_publish.py runs this function out of this file
# and asserts the fail-safe AND the main-branch gate hold.
publish_eval_dashboard() {
  case "${JOB_TYPE:-}" in
    postsubmit | periodic) ;;
    *)
      echo "eval-dashboard publish skipped: not a main-branch run (JOB_TYPE=${JOB_TYPE:-unset}): a pull request never writes the dashboard"
      return 0
      ;;
  esac
  if [ -n "${PULL_NUMBER:-}" ]; then
    echo "eval-dashboard publish skipped: PULL_NUMBER=${PULL_NUMBER} is set: a pull request never writes the dashboard"
    return 0
  fi
  if [ -n "${RC_COMMIT_SHA:-}" ]; then
    echo "eval-dashboard publish skipped: RC_COMMIT_SHA=${RC_COMMIT_SHA} is set: a release-candidate run measures a candidate, it does not report main's history"
    return 0
  fi
  if [ "${EVAL_SLACK_LANE:-}" = "1" ]; then
    echo "eval-dashboard publish skipped: EVAL_SLACK_LANE=1 is set: the Slack lane is advisory and grades no matrix"
    return 0
  fi
  if [ "${EVAL_TIER:-}" = "validated-capabilities" ]; then
    echo "eval-dashboard publish skipped: EVAL_TIER=validated-capabilities: the validated-capabilities lane's record is its logs bucket, read by the validated-capabilities page, not the nightly dashboard"
    return 0
  fi
  if [ "${EVAL_REPLAY_LANE:-}" = "true" ]; then
    echo "eval-dashboard publish skipped: EVAL_REPLAY_LANE=true: replayed runs repeat the nightly's recordings, which is not main's live history"
    return 0
  fi
  if [ "${EVAL_REPLAY_RERECORD:-}" = "true" ]; then
    echo "eval-dashboard publish skipped: EVAL_REPLAY_RERECORD=true: a re-record runs five cases for the replay cache, not main's nightly history"
    return 0
  fi
  if [ "${EVAL_FRONT_DOOR:-platform}" = "session" ]; then
    echo "eval-dashboard publish skipped: EVAL_FRONT_DOOR=session: a front-door A/B run's record is its comparison with a platform run (scripts/eval_front_door_ab.py), not main's nightly history"
    return 0
  fi
  if [ -z "${EVAL_DASHBOARD_TARGET:-}" ]; then
    echo "eval-dashboard publish skipped: EVAL_DASHBOARD_TARGET is not set (the Prow job config arms this later)"
    return 0
  fi
  local dash_src="${SCRIPT_DIR}/../scripts/eval_dashboard"
  # All three stages, not just the first: the siblings land one file each
  # (collect.py merged in #1044; render.py and publish.py are still open), and
  # gating on collect.py alone would run its full GCS sweep only to die at
  # render.py -- the guard must keep the hook CHEAP while any stage is absent.
  local dash_stage
  for dash_stage in collect.py render.py publish.py; do
    if [ ! -f "${dash_src}/${dash_stage}" ]; then
      echo "eval-dashboard publish skipped: ${dash_src}/${dash_stage} does not exist (sibling dashboard PRs not merged yet)"
      return 0
    fi
  done
  local dash_tmp dash_rc=0
  dash_tmp="$(mktemp -d)" || { echo "eval-dashboard publish skipped: mktemp -d failed"; return 0; }
  # One timeout over the whole collect -> render -> publish pipeline so a hung
  # gcloud storage call cannot eat the job's tail. errexit lives inside the child only; out
  # here any failure becomes the one skip line. The array idiom is the
  # PROFILE_ROWS one above: no `timeout` binary (a laptop) must degrade to
  # running unbounded, not to breaking the trap.
  #
  # The budget must be LARGER than the 300s collect.py grants each individual
  # gcloud storage call, or the one hung call the collector is willing to wait out
  # kills the whole pipeline instead -- and the sweep is 1 + 3N gcloud storage
  # processes over every archived build (READ_WORKERS at a time), so it
  # needs real headroom on top. 900s covers both and only ever taxes the
  # nightly's tail (the gate
  # above keeps presubmits out entirely); EVAL_DASHBOARD_TIMEOUT overrides it
  # from the job config without a code change. Bounding the sweep itself
  # (--since/--limit) is collect.py's follow-up, not this hook's.
  local dash_budget="${EVAL_DASHBOARD_TIMEOUT:-900}"
  local dash_timeout=(timeout "${dash_budget}")
  command -v timeout >/dev/null 2>&1 || dash_timeout=()
  # Single quotes on purpose: $1/$2/$3 are the child bash's own positionals.
  # The zero-runs floor between collect and render is the evidence_store
  # lesson (StoreUnreachable vs "empty store"): collect.py WARNS and
  # continues when a gcloud storage listing fails, so a total source outage -- a 403
  # before the read grant lands, no gcloud on PATH -- still yields a
  # well-formed document with runs: [] and exit 0. Publishing that would
  # overwrite a good dashboard with an empty one and log success; the floor
  # turns it into the skip line instead.
  # shellcheck disable=SC2016
  ${dash_timeout[@]+"${dash_timeout[@]}"} bash -c '
    set -euo pipefail
    python3 "$1/collect.py" --pr-glob "gs://kube-agents-evals-presubmit-logs/pr-logs/pull/gke-labs_kube-agents/*/pull-kube-agents-smoke-test/*" --pr-glob "gs://kube-agents-prow/pr-logs/pull/gke-labs_kube-agents/*/pull-kube-agents-smoke-test/*" --out "$2/data.json"
    python3 -c "
import json, sys
if not json.load(open(sys.argv[1], encoding=\"utf-8\")).get(\"runs\"):
    sys.exit(\"collected zero runs: source unreadable or empty; refusing to publish an empty dashboard over a good one\")
" "$2/data.json"
    # The adjudicator verdict and its history, when the target has them, so the
    # rendered Brief bakes the current state instead of waiting for the first
    # page poll (and on storage.cloud.google.com that XHR redirects and fails).
    # Missing is the normal case until the adjudicator has run. The published
    # store.json rides along the same way for the Trend page: this hook never
    # reads the evidence store itself (the ci-health workflow does), it only
    # keeps the page on the last read instead of blanking it.
    case "$3" in
      gs://*)
        gcloud storage cp "${3%/}/health.json" "$2/health.json" 2>&1 || rm -f "$2/health.json"
        gcloud storage cp "${3%/}/health-history.jsonl" "$2/health-history.jsonl" 2>&1 || rm -f "$2/health-history.jsonl"
        gcloud storage cp "${3%/}/store.json" "$2/store.json" 2>&1 || rm -f "$2/store.json"
        ;;
      *)
        [ -f "${3%/}/health.json" ] && cp "${3%/}/health.json" "$2/health.json" || true
        [ -f "${3%/}/health-history.jsonl" ] && cp "${3%/}/health-history.jsonl" "$2/health-history.jsonl" || true
        [ -f "${3%/}/store.json" ] && cp "${3%/}/store.json" "$2/store.json" || true
        ;;
    esac
    render_args=()
    [ -f "$2/health.json" ] && render_args+=(--health "$2/health.json")
    [ -f "$2/health-history.jsonl" ] && render_args+=(--health-history "$2/health-history.jsonl")
    [ -f "$2/store.json" ] && render_args+=(--store "$2/store.json")
    # Same --public-url rule as hack/ci-dashboard-refresh.sh: a bucket target
    # is the published site, so pass the target to derive <base href> without
    # hardcoding production when targeting a staging bucket. A local directory
    # target keeps links relative.
    case "$3" in gs://*) render_args+=(--public-url "$3") ;; esac
    python3 "$1/render.py" --data "$2/data.json" --out-dir "$2/site" ${render_args[@]+"${render_args[@]}"}
    python3 "$1/publish.py" --out-dir "$2/site" --target "$3"
  ' _ "${dash_src}" "${dash_tmp}" "${EVAL_DASHBOARD_TARGET}" >"${dash_tmp}/publish.log" 2>&1 || dash_rc=$?
  if [ "${dash_rc}" -eq 0 ]; then
    echo "eval-dashboard: published to ${EVAL_DASHBOARD_TARGET}"
  else
    echo "eval-dashboard publish skipped: pipeline exited ${dash_rc} (124 means the ${dash_budget}s timeout): $(tail -n 3 "${dash_tmp}/publish.log" 2>/dev/null | tr '\n' ' ')"
  fi
  # The full pipeline log rides to Prow on success AND failure: collect.py's
  # per-build fetch errors are warnings, not failures, and those warnings are
  # the only after-the-fact evidence that a published dashboard came from a
  # partial sweep.
  if [ -n "${ARTIFACTS:-}" ] && [ -d "${ARTIFACTS}" ]; then
    cp "${dash_tmp}/publish.log" "${ARTIFACTS}/eval-dashboard-publish.log" 2>/dev/null || true
  fi
  rm -rf "${dash_tmp}" || true
  return 0
}

# ─── The cut-off report ──────────────────────────────────────────────────────
# A Prow deadline (the nightly's 840m, the presubmit's 360m) arrives as
# SIGTERM, which the trap below turns into an exit before the suite step ever
# runs. The nights of 2026-09-18 and 09-21 (builds 2101099042170736640 and
# 2102186223282950144) had finished 105 and 122 units when it arrived and
# left no case JSON, no baseline line and no verdict table, because all three
# were downstream of the fan-out's `wait`; the dashboard counted each night
# 0/0/0/0 (#1491). The grading is per case now (finish_case, in the fan-out),
# so on exit every case whose last repetition finished already has its
# case-<name>.json, its `Task <name> Result:` block in the grading artifact and, on a main
# run, its baseline line; this tables those cases.
#
# What it writes is NOT the run's verdict and must not read as one.
# `bench-gate suite --partial` banners the markdown and marks the JSON, and the
# line printed here carries neither "Succeeded" nor "Failed" between the anchors
# scripts/eval_dashboard/collect.py matches, so `eval_verdict` stays null and
# nightly.py keeps calling the night truncated -- now with the graded cases
# counted instead of nothing. Skipped when the run reached its own suite step
# (EVAL_SUITE_REACHED), when it died before the fan-out existed, and when no
# case had every repetition graded; never fatal, and its stdout is the
# markdown already in eval-verdict.md, so only its warnings reach the log.
report_partial_verdict() {
  [ -z "${EVAL_SUITE_REACHED:-}" ] || return 0
  [ -n "${STATE_DIR:-}" ] && [ -d "${STATE_DIR}" ] && [ -n "${ARTIFACT_DIR:-}" ] || return 0
  local name total=0 graded=0 recorded=0 partial_args=()
  for name in ${TASK_NAMES[@]+"${TASK_NAMES[@]}"}; do
    total=$((total + 1))
    if [ -f "${STATE_DIR}/${name}.graded" ] && [ -f "${ARTIFACT_DIR}/case-${name}.json" ]; then
      graded=$((graded + 1))
      partial_args+=(--case-result "${ARTIFACT_DIR}/case-${name}.json")
    fi
  done
  if [ "${graded}" -eq 0 ]; then
    echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Eval ended before its verdict with no case fully graded (${total} in the matrix); nothing partial to table ==="
    return 0
  fi
  if [ -n "${EVAL_RECORDED_MANIFEST:-}" ] && [ -f "${EVAL_RECORDED_MANIFEST}" ]; then
    recorded="$(grep -c . "${EVAL_RECORDED_MANIFEST}" 2>/dev/null || true)"
    recorded="${recorded:-0}"
  fi
  local note="this run ended before its verdict (a deadline, or an error after the fan-out began); ${graded} of ${total} cases had every repetition graded by then"
  local suite_status=0
  (cd "${BENCH_DIR}" && uv run bench-gate suite \
    "${partial_args[@]}" \
    --partial "${note}" \
    --markdown-out "${ARTIFACT_DIR}/eval-verdict.md" \
    --json-out "${ARTIFACT_DIR}/eval-verdict.json") >/dev/null || suite_status=$?
  # 1 (the covered cases are red) and 2 (not evaluated) are returned after the
  # table is written; only a table that never landed is worth a warning.
  [ -f "${ARTIFACT_DIR}/eval-verdict.md" ] || \
    echo "WARNING: the partial verdict table could not be written (bench-gate suite --partial exited ${suite_status}); the graded cases are still in ${EVAL_GRADING_LOG_FILE} and in case-*.json."
  echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Eval ended before its verdict: ${graded} of ${total} cases graded, ${recorded} recorded to the baseline store; partial table in ${ARTIFACT_DIR}/eval-verdict.md ==="
}

# Print the profile on every exit — success, gate failure, or a set -e death —
# then hand the original exit code to the artifact dumper ci-env.sh provides.
#
# collect_bench_results runs on green too, and that is the whole point: the
# baseline store the gate compares against is built from PASSING runs on main,
# and those are exactly the records the old failure-only trap threw away. It
# cannot precede the `$?` capture, so it sits immediately after it.
# report_partial_verdict comes next, ahead of everything slow: on a deadline
# kill the grace period is five minutes and the partial table is what a
# cut-off night keeps (#1491). collect_gateway_log follows for the same reason
# collect_bench_results runs on green: a green nightly whose repetitions ran to
# the delegation ceiling used to leave no gateway log to say whether the worker
# was starved by 429s or a stuck dispatcher. collect_agent_pod_diagnostics
# follows it: a pod replaced mid-run starts a fresh gateway log, and the
# pod and event watch it stops, the previous containers and the restart
# record are what say why. collect_litellm_log follows those: the gateway
# hooks' per-request lines (thinking replay, cache markers) are in the LiteLLM
# log alone, so a green run without it cannot say whether they touched its
# traffic.
# collect_credential_proxy_evidence follows for the same reason: the broker's
# admission queue is in its log and its metrics alone, and a green run that
# kept neither cannot say whether the queue came back.
#
# `set +e` is load-bearing, not tidying. errexit stays in force inside an EXIT
# trap, so on any failing exit the `(exit "${exit_code}")` below returns
# non-zero and aborts the trap on that line -- and the dumper on the next line
# never runs. Every red eval job would lose the kubectl logs, pod descriptions
# and events that tell a transport storm from a real failure, while the
# comment above claims the exit code is handed to the dumper. Reproduce with:
#
#   bash -c 'set -e; f(){ local c=$?; (exit $c); echo reached; }; \
#            trap f EXIT; exit 7'   # never prints "reached"
#
# Clearing errexit after `$?` is captured keeps the subshell's job of setting
# `$?` for the dumper, and bash still exits with the original status.
profile_and_dump_on_exit() {
  local exit_code=$?
  set +e
  # First, so the shadow proxy collector's last pass runs alongside the
  # captures below; waited for after them (hack/ci-env.sh). No-ops without one.
  signal_replay_shadow_collector
  # A presubmit's background cache fetch still running (the eval stopped before
  # its wait): stopped, not left copying (hack/ci-env.sh). A no-op without one.
  stop_replay_presubmit_fetch
  # Then, before anything slow: the deferred launcher outlives this shell's teardown, and must start
  # nothing more once it begins (start_deferred_launcher).
  [ -z "${STATE_DIR:-}" ] || [ ! -d "${STATE_DIR}" ] || : > "${STATE_DIR}/${EVAL_DEFERRED_ABANDONED_FILE}"
  collect_bench_results
  report_partial_verdict
  # A run killed during the cluster phase: that phase's gateway log, before
  # collect_gateway_log, which takes it itself when nothing collected earlier.
  [ -z "${CLUSTER_PHASE_STARTED:-}" ] || collect_cluster_phase_gateway_log
  collect_gateway_log
  collect_agent_pod_diagnostics
  collect_litellm_log
  collect_credential_proxy_evidence
  wait_replay_shadow_collector
  # A collector that kept the lines (record, replay) wrote each run's replay counts into its results.json in
  # its last pass (hack/replay-proxy/replay_records.py), after collect_bench_results above copied the records.
  [ -z "${REPLAY_KEEP_DIR:-}" ] || collect_bench_results
  # Defined further down; a run that died before then paused nothing. The watch
  # stops first, and a pass of it under way finishes, so none pauses after the
  # resume what the resume would lift.
  declare -F stop_chain_audits_watch >/dev/null && stop_chain_audits_watch
  declare -F scheduled_audits >/dev/null && scheduled_audits resume "exit"
  # Without the wait: the next lease's preflight waits for it instead.
  declare -F scope_exclude_restore >/dev/null && scope_exclude_restore "exit"
  declare -F scope_hold_restore >/dev/null && scope_hold_restore "exit"
  # One that fails here is the next lease's to repeat (watcher_submit_restore).
  declare -F watcher_submit_restore >/dev/null && watcher_submit_restore "exit"
  profile_report "${exit_code}"
  (exit "${exit_code}")
  dump_prow_artifacts_on_failure
  # Dashboard last, after the artifacts the run itself needs; the exit code
  # was captured above and publish_eval_dashboard never returns non-zero, so
  # this cannot change what Prow reports (errexit is already cleared above).
  publish_eval_dashboard
  # Bounded: the launcher writes to its own log, so this is the only wait on it (start_deferred_launcher).
  declare -F finish_deferred_launcher_on_exit >/dev/null && finish_deferred_launcher_on_exit
  # Last, after everything slow: the eval-lifetime Boskos heartbeat started
  # below the traps keeps the lease alive through this tail too. On a run
  # past boskosctl's 5h --timeout nothing else beats, and the tail is not
  # bounded by the ~5m reaper window (the artifact dump's kubectl calls
  # carry no --request-timeout; the dashboard publish has a 900s budget), so
  # killing it first would reopen the gap this daemon closes. The wrapper's
  # release comes after ci-teardown.sh, minutes from now, so the daemon is
  # gone long before it; caller_alive stops it even if this kill is never
  # reached. Unset outside Prow.
  kill "${EVAL_HEARTBEAT_PID:-}" 2>/dev/null || true
  # A minter budget pause's sleep, when a cancel landed during one.
  [ -z "${MINTER_BUDGET_SLEEP_PID:-}" ] || kill "${MINTER_BUDGET_SLEEP_PID}" 2>/dev/null || true
}
trap profile_and_dump_on_exit EXIT
# A Prow deadline delivers SIGTERM, which does not run the EXIT trap on its
# own; converting it to an exit is what lets the artifact collection above
# fire on a deadline kill. The fan-out's background units are not killed by
# it: they run on until Prow's grace period (5m on the nightly) ends, and the
# entrypoint waits for them because they hold this job's stdout -- on the
# night of 2026-09-21 six units finished up to three minutes after the trap
# had run. A unit that completes its case in that window grades it itself
# (finish_case), so its block lands in the grading artifact after the cut-off line.
#
# A run that grades a change is the exception (stop_model_calls_on_cancel,
# below): there the SIGTERM is almost always Prow cancelling the build for a
# newer push, the verdict is thrown away, and the units, the agents and the
# judge used to run on for the rest of the grace period (a median 2.7 min over
# 608 cancelled presubmits, Oct 22-30) with nothing to show for it. The same
# SIGTERM at a presubmit's own 360m deadline is treated alike: its cut-off
# table holds the cases graded before the signal, not those a unit would
# have finished in the grace period.
trap 'stop_model_calls_on_cancel || true; exit 143' TERM INT

# The fan-out's units without a stack, by PID, as launch_units starts them,
# finished or not. A unit with a stack is never killed: its devops-bench
# destroys the stack on the way out, and a kill skips that and leaves the
# stack's cloud resources in the project for the next lease. The scale-down
# below still takes its agent's model access.
FANOUT_STACKLESS_UNIT_PIDS=""

# Freezes <pid> and every process under it, top down, and prints their PIDs.
# Frozen first so a unit cannot start its next command (the judge, after its
# kubectl exec dies) between the kill of a child and the kill of the unit.
freeze_process_tree() { # <pid>
  local child
  kill -STOP "$1" 2>/dev/null || return 0
  echo "$1"
  for child in $(pgrep -P "$1" 2>/dev/null); do
    freeze_process_tree "${child}"
  done
}

# On a SIGTERM to a run that grades a change: kill the fan-out's stackless
# units (and the judge calls they make), take the LiteLLM log, then scale the LiteLLM
# Deployment to zero so no agent in the install can reach a model. The log
# comes first because the scale-down takes the pods that hold it;
# collect_litellm_log runs once, so the EXIT trap's call is then a no-op. A
# main-branch run keeps the behaviour above: its deadline cut-off is graded
# from the units that finish in the grace period. Never fatal; called with
# `|| true`, so errexit is off inside.
stop_model_calls_on_cancel() {
  local job_type cuts=""
  for job_type in ${EVAL_CANCEL_CUTS_MODEL_JOB_TYPES}; do
    [ "${job_type}" = "${JOB_TYPE:-}" ] && cuts=1
  done
  [ -n "${cuts}" ] || return 0
  echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Cancelled (JOB_TYPE=${JOB_TYPE}): stopping the fan-out and the model gateway before collecting artifacts ==="
  if [ -n "${STATE_DIR:-}" ] && [ -d "${STATE_DIR}" ]; then
    : > "${STATE_DIR}/${EVAL_CANCEL_MARKER}"
  fi
  # Only the units still in this shell's job table: a finished unit's PID may
  # since belong to some other process.
  local pid frozen="" running
  running=" $(jobs -rp | tr '\n' ' ') "
  for pid in ${FANOUT_STACKLESS_UNIT_PIDS:-}; do
    case "${running}" in *" ${pid} "*) ;; *) continue ;; esac
    frozen="${frozen} $(freeze_process_tree "${pid}" | tr '\n' ' ')"
  done
  if [ -n "${frozen// /}" ]; then
    # shellcheck disable=SC2086 # one PID per word
    kill -TERM ${frozen} 2>/dev/null
    # shellcheck disable=SC2086
    kill -CONT ${frozen} 2>/dev/null
  fi
  # Pinned to the leased project's cluster, as scheduled_audits is.
  case "${AGENT_CLUSTER_CONTEXT:-}" in
    "gke_${PROJECT_ID:-}_"?*) ;;
    *) return 0 ;;
  esac
  [ -n "${PROJECT_ID:-}" ] || return 0
  declare -F collect_litellm_log >/dev/null && collect_litellm_log
  kubectl --context "${AGENT_CLUSTER_CONTEXT}" -n "${TARGET_NAMESPACE:-${NAMESPACE:-kubeagents-system}}" \
    scale "${LITELLM_LOG_DEPLOYMENT}" --replicas=0 --request-timeout="${EVAL_CANCEL_SCALE_REQUEST_TIMEOUT}" \
    || echo "WARNING: could not scale ${LITELLM_LOG_DEPLOYMENT} to zero; the install keeps model access until the teardown removes it" >&2
}

# ─── Boskos lease heartbeat for the eval's own lifetime ──────────────────────
# The Prow wrapper's `boskosctl heartbeat` covers this step, but boskosctl
# stops beating after its default --timeout of 5h ("reached timeout,
# stopping heartbeats", exit 0, so the wrapper's abort fallback never fires)
# and the wrapper sets no --timeout. Boskos's ~5m reaper then clears the
# lease's owner, and every later /update and the final release answer 401
# OwnerNotMatch: the first full nightly (build 2100374258805903360,
# 2026-09-17) lost kube-agents-evals-6 that way at 05:01Z of a run that ended
# 05:57Z and could not hand the project back (#1491). A presubmit that
# outlives 5h under a quota storm (#1214) is exposed the same way.
#
# The daemon ci-teardown.sh already runs beats here for exactly this script's
# lifetime -- it has no timeout -- so the lease stays fresh however long the
# fan-out and the EXIT trap's artifact tail take; profile_and_dump_on_exit
# kills it as its last act, minutes before the wrapper's release, and the
# daemon stops itself once this script is gone. Same endpoint and owner convention as the
# wrapper (BOSKOS_OWNER="${JOB_NAME}-${BUILD_ID}", oss-test-infra
# prow/prowjobs/gke-labs/kube-agents/*.yaml); outside Prow nothing is derived
# and the daemon disables itself with one line. `disown` is load-bearing: the
# fan-out below sizes its lanes with `jobs -rp`, and a daemon left in the job
# table would take one of them for the whole run (and be waited on).
if [ -n "${JOB_NAME:-}" ] && [ -n "${BUILD_ID:-}" ]; then
  export BOSKOS_HOST="${BOSKOS_HOST:-http://boskos.boskos.svc.cluster.local}"
  export BOSKOS_RESOURCE_NAME="${BOSKOS_RESOURCE_NAME:-${PROJECT_ID}}"
  export BOSKOS_OWNER_NAME="${BOSKOS_OWNER_NAME:-${JOB_NAME}-${BUILD_ID}}"
fi
"${SCRIPT_DIR}/boskos_heartbeat.sh" &
EVAL_HEARTBEAT_PID=$!
# Outside Prow the daemon exits within milliseconds; if bash has already
# reaped it, disown answers "no such job", which must not be a set -e death.
disown "${EVAL_HEARTBEAT_PID}" 2>/dev/null || true

START_TIME=$SECONDS
# Wall clock beside the elapsed counter: the leftovers report after the
# fan-out asks GitHub what was written since this run began, and GitHub's
# stamps are wall clock.
EVAL_RUN_STARTED_AT="$(date -u +'%Y-%m-%dT%H:%M:%SZ')"
echo "=== [${EVAL_RUN_STARTED_AT}] Running PR Smoke Test Evaluation for PR #${PR_ID} in Namespace: ${TARGET_NAMESPACE} ==="

# 2. Cluster Auth
profile_begin "cluster-auth: gcloud get-credentials"
STEP_START=$SECONDS
echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Authenticating to GKE Cluster ==="
get_cluster_credentials "$HOST_CLUSTER_NAME" "$REGION" "$PROJECT_ID"
echo "✓ Cluster authentication finished in $((SECONDS - STEP_START))s"

# 2b. Seeded-fleet credentials, one kubeconfig per fixture ROLE.
#
# The get-credentials above is the ONLY one this script used to do, and it
# points at platform-agent-host. The seeded fleet (bench/tf/fleet/) is other
# clusters, so a cluster-state check reading the ambient kubeconfig asks the
# wrong API server -- blocker A5 in bench/tasks/DRAFTS.md. This writes the
# fleet's credentials into their own files, keyed by fixture role, and touches
# neither the ambient kubeconfig nor the current context.
#
# Clusters are found by label rather than by name, so this does not need to
# know the leased project's cluster prefix or region.
#
# Non-fatal by design, with one exception (the read-only credential, below,
# which a project the fleet was never applied to also lacks): an unreachable
# seeded cluster leaves its roles' files absent, and
# `fleet_resource_property` turns that into status=error naming the role and
# the project: failing the checks that needed that cluster rather than the job,
# and never silently reading platform-agent-host instead.
#
# It ran on every presubmit for weeks while every task that consumes it was
# still parked outside the matrix, and that was the point: the warnings it
# prints per project ("carries no clusters labelled environment=seeded") are
# how a pool project still needing bench/tf/fleet applied was found BEFORE
# these tasks started gating PRs rather than after. Most of the active
# tasks below read the seeded fleet -- the six domain probes, the
# cluster-debugging cases, the incident-triage probe over the same
# crashloop, the reliability variation that proposes a fix for the same
# plant, and in the nightly the full audits and the two remediation
# writers -- so those warnings have consumers.
# It costs one clusters.list, one get-credentials per seeded cluster, and
# one namespace read per probe -- seconds, against a job measured in tens
# of minutes.
#
# The `||` catches two things. Exit 3 is the read-only credential unavailable
# and ends the job (below). Any other non-zero is a REPOSITORY bug -- a missing
# or malformed bench/tf/fleet/fixtures.json, an unusable output directory --
# and warns. Every other environmental failure -- a cluster that will not
# answer, a fixture that was never planted -- returns 0 with a warning of its
# own and leaves the affected roles' files absent, which is the whole design.

# The read-only identity the role kubeconfigs should carry. It cannot be a
# static export in the Prow job the way EVAL_GITHUB_APP_ID is: the account is
# per project (`seeded-fleet-reader@<project>.iam.gserviceaccount.com`,
# bench/tf/fleet/main.tf:123) and Boskos picks the project at lease time, so
# this is the first point in the run that knows which one to name. An
# explicitly-set value still wins, for a laptop pointing at a fleet it does not
# own.
#
# The other half is the token-creator grant -- `fleet_reader_token_creators`
# in bench/tf/fleet/variables.tf, which defaults to both runners, the
# presubmit's and the nightly's, and to the CI health bot, so an apply of that
# stack grants each. A project without the binding stops the run here: the
# runner refuses to write kubeconfigs carrying this job's own read-write
# credential onto a fleet every open PR shares. A precondition, not a repair:
# the grant is `fleet_reader_token_creators`, and
# `scripts/verify_ci_pool_project.py` fails a project missing it. See
# bench/tf/fleet/README.md, "A read-only credential for evaluations".
# FLEET_ALLOW_RUNNER_CREDENTIAL=1 is a developer's opt-in for a fleet only they
# use, and a Prow job refuses it: set there it would restore the fallback.
# ─── Extract the merge target's grader (section 6) ───────────────────────────
# On a run that grades a change, main's bench/ (with the change's cases) is
# extracted here, before the fleet step: the fleet catalog maps each fixture
# role a check reads to a cluster, and the lease scan below imports
# fixture_drift, so both are part of the grader and come from main.
# GRADER_BENCH_DIR stays empty on a run that grades HEAD. Section 6, "Grade
# with the merge target's grader", has the rest: BENCH_DIR, the read check
# and the verdict's grader SHA.
grader_pin_applies() { # -> 0 when this run grades a change against a merge target
  [ -n "${PULL_NUMBER:-}" ] || [ "${JOB_TYPE:-}" = "presubmit" ] || [ "${JOB_TYPE:-}" = "batch" ]
}

# Removes <bench dir>/.venv from an exported grader tree when it is not a real
# directory (a symbolic link, dangling or not, or a file): the scratch tree's
# venv is uv's to build, and `uv sync` fails with "failed to create directory
# ... File exists" over anything else by that name. A real directory is left
# alone; a fresh export never holds one, since nothing has synced there yet.
# Prints one line saying what went and why, nothing when there was nothing.
drop_stray_grader_venv() { # <bench dir>
  local venv="$1/${EVAL_GRADER_VENV_DIR}" kind
  if [ -L "${venv}" ]; then
    kind="a symbolic link to $(readlink "${venv}")"
  elif [ -e "${venv}" ] && [ ! -d "${venv}" ]; then
    kind="a file"
  else
    return 0
  fi
  echo "Grader: removed ${venv} from the exported tree: it was ${kind}, not a directory, and uv sync cannot create the venv over it."
  rm -f "${venv}"
}

# main's bench/ at <sha>, with the change's bench/tasks/ in place of main's,
# extracted to <out>/bench. Replaced, not overlaid: a case the change deletes
# is gone, and one it adds is there. A `.venv` the archive carried goes
# (drop_stray_grader_venv), so the sync in section 6 starts from none.
pin_grader() { # <repo root> <sha> <out>
  local repo="$1" sha="$2" out="$3"
  git -C "${repo}" archive "${sha}" "${EVAL_GRADER_TREE}" | tar -x -C "${out}" || return 1
  [ -d "${out}/${EVAL_GRADER_TREE}" ] || return 1
  drop_stray_grader_venv "${out}/${EVAL_GRADER_TREE}" || return 1
  rm -rf "${out:?}/${EVAL_GRADER_TREE}/${EVAL_GRADER_CASES_DIR}"
  cp -R "${repo}/${EVAL_GRADER_TREE}/${EVAL_GRADER_CASES_DIR}" "${out}/${EVAL_GRADER_TREE}/${EVAL_GRADER_CASES_DIR}"
}

# The Hermes Slack presenter's two files at <sha>, extracted to <out>/presenter:
# reply_chat's headline_sentence reads the presenter's own split
# (bench/kube_agents_bench/presenter.py), and the grader extracted above is
# bench/ alone, so the files come from the same commit as the rest of the
# grader rather than from the change. Prints the directory. The paths and the
# strip count are fixed: a change that moves the presenter fails here, closed,
# until EVAL_GRADER_PRESENTER_FILES and the loader move with it.
pin_grader_presenter() { # <repo root> <sha> <out>
  local repo="$1" sha="$2" out="$3/presenter"
  # An empty list would archive the whole tree and check nothing.
  [ "${#EVAL_GRADER_PRESENTER_FILES[@]}" -gt 0 ] || return 1
  mkdir -p "${out}" || return 1
  git -C "${repo}" archive "${sha}" "${EVAL_GRADER_PRESENTER_FILES[@]}" | tar -x -C "${out}" --strip-components=3 || return 1
  for f in "${EVAL_GRADER_PRESENTER_FILES[@]}"; do
    [ -f "${out}/${f##*/}" ] || return 1
  done
  echo "${out}"
}

GRADER_BENCH_DIR=""
if grader_pin_applies; then
  if [ -z "${PULL_BASE_SHA:-}" ] || ! git -C "${SCRIPT_DIR}/.." cat-file -e "${PULL_BASE_SHA}^{commit}" 2>/dev/null; then
    echo "ERROR: this run grades a change (PULL_NUMBER or JOB_TYPE=${JOB_TYPE:-unset}) but PULL_BASE_SHA='${PULL_BASE_SHA:-}' names no commit in this checkout, so main's grader cannot be extracted; the run does not grade the change with its own." >&2
    exit 1
  fi
  GRADER_ROOT="$(mktemp -d)"
  if ! pin_grader "${SCRIPT_DIR}/.." "${PULL_BASE_SHA}" "${GRADER_ROOT}"; then
    echo "ERROR: could not extract ${EVAL_GRADER_TREE}/ at PULL_BASE_SHA=${PULL_BASE_SHA} into ${GRADER_ROOT}; the run does not grade the change with its own." >&2
    exit 1
  fi
  GRADER_BENCH_DIR="${GRADER_ROOT}/${EVAL_GRADER_TREE}"
  if ! KUBE_AGENTS_PRESENTER_DIR="$(pin_grader_presenter "${SCRIPT_DIR}/.." "${PULL_BASE_SHA}" "${GRADER_ROOT}")"; then
    echo "ERROR: could not extract the presenter (${EVAL_GRADER_PRESENTER_FILES[*]}) at PULL_BASE_SHA=${PULL_BASE_SHA} into ${GRADER_ROOT}; the run does not grade the change with its own." >&2
    exit 1
  fi
  export KUBE_AGENTS_PRESENTER_DIR
  # Set, not defaulted: a catalog from the job's environment would be one the
  # change did not have to get past review.
  export FLEET_CATALOG="${GRADER_BENCH_DIR}/${EVAL_FLEET_CATALOG}"
fi
# shellcheck source=hack/fleet-kubeconfigs.sh
source "${SCRIPT_DIR}/fleet-kubeconfigs.sh"
_fleet_refuse_opt_in_under_prow || exit 1
FLEET_READONLY_SA="$(_fleet_reader_for_run "${PROJECT_ID}")"

profile_begin "fleet-kubeconfigs: seeded-fleet credentials"
STEP_START=$SECONDS
write_fleet_kubeconfigs || {
  fleet_rc=$?
  if [ "$fleet_rc" -eq "$_FLEET_EXIT_READONLY_UNAVAILABLE" ]; then
    echo "FATAL: stopping at the fleet step: the seeded fleet cannot be read as its reader, and it is not graded with the runner's write credential." >&2
    exit 1
  fi
  echo "WARNING: the seeded-fleet catalog or output directory is unusable, so no fleet kubeconfigs were written at all; every fleet fixture check will report status=error" >&2
}
echo "✓ Seeded-fleet credentials finished in $((SECONDS - STEP_START))s"

# ─── The leased project's fixtures, in their designed state? ─────────────────
# hack/fleet-fixture-state.py over the kubeconfigs just written, waiting for a
# drifted role to converge as the pool verifier does, the same check the CI health bot's hourly scan runs against every
# pool project (docs/ci-health.md, "The seeded-fleet scan"). Run here, per
# lease, rather than read from the published fixture-state.json: that file is
# up to an hour old in both directions, so a fixture that drifted since would
# still red the cases on it, and one repaired since would excuse cases that
# could have been graded. This read is of this project, now, and costs per
# pass one kubectl read per subject in a namespace on a cluster, one
# all-namespaces pod read per role that asks for it, and one describe per cluster.
# Read-only: every call is a `kubectl get` through the role kubeconfigs (the
# fleet reader's token), a `gcloud container clusters describe` on this job's
# own credential, which already lists the same clusters above, a `gcloud
# compute ... list` of a project-scoped role's objects or of the project's
# reservations (the two reservation roles), a `gcloud compute
# instances get-serial-port-output` of the startup-fail VM, on the same
# credential, or one GET of the leased repository's declared-intent note
# (the catalog's `repository/...` assertions, #5827) with the grading read
# token the preflight minted (mint_ledger_token "preflight":
# LEDGER_GRADING_MINT_BODY, contents: read among its reads), handed to the
# scan as GH_TOKEN in a subshell, never argv. Without the App key or under the
# gitlab kind there is none: the note is not asserted that pass, the roles
# rest on their cluster assertions, and nothing is excused on the note. The
# call site is below the ledger credential section, after that mint.
#
# What it feeds: kube_agents_bench.fixture_drift, before the fan-out, marks each
# case whose grade depends on a role the scan positively saw drifted, and the
# hourly scan saw drifted on its last two scans (a role a
# check reads, or the case's single `fixtures:` role), and
# run_one_unit records that case's repetitions as infrastructure under
# `fixture-drift:<role>` instead of running them. A drift read in the pool
# repository needs no hourly confirmation: the hourly scan has no credential
# for the repository, and a file's content does not flap. A role the scan could not read
# is not drift, and a scan that fails or times out leaves no report: either way
# every case is graded as usual and the log says why. Never fatal.
scan_lease_fixtures() { # <report path> <published copy path>
  local report="$1" published="$2" status=0 wait
  local -a bound=()
  rm -f "${report}" "${published}"
  wait="$(sed -n 's/^FLEET_STATE_WAIT_SECONDS = \([0-9][0-9]*\)$/\1/p' "${SCRIPT_DIR}/../scripts/verify_ci_pool_project.py" 2>/dev/null || true)"
  if [ -z "${BENCH_FLEET_KUBECONFIG_DIR:-}" ] || [ -z "${wait}" ]; then
    echo "WARNING: no fleet kubeconfig directory, or no FLEET_STATE_WAIT_SECONDS to wait by, so the leased project's fixtures were not checked; every case is graded as usual." >&2
    return 0
  fi
  if command -v timeout >/dev/null 2>&1; then
    bound=(timeout "$(( wait + EVAL_LEASE_FIXTURE_SCAN_TIMEOUT_SECONDS ))")
  fi
  gcloud storage cat "${EVAL_FIXTURE_STATE_PUBLISHED}" > "${published}" 2>/dev/null || rm -f "${published}"
  # A cluster drift is excused only when the fresh hourly scan already holds
  # the role drifted twice, so wait for convergence only then; otherwise one
  # pass is enough. A note drift (the repository subject) is excused on this
  # read alone and never holds the wait, so it does not enter the decision.
  if ! PYTHONPATH="${GRADER_BENCH_DIR:-${SCRIPT_DIR}/../bench}" python3 -c 'import sys; from pathlib import Path; from kube_agents_bench.fixture_drift import sustained_roles; sys.exit(0 if sustained_roles(Path(sys.argv[1]), sys.argv[2]) else 1)' "${published}" "${PROJECT_ID}" 2>/dev/null; then
    wait=0
  fi
  # A subshell: GH_TOKEN, the grading token under the name the scan's reader
  # takes it by, lives in the scan's environment and nowhere else.
  (
    if [ "${EVAL_FORGE_KIND:-github}" != "gitlab" ] && [ -n "${EVAL_LEDGER_APP_KEY_FILE:-}" ] && [ -n "${BENCH_GITHUB_TOKEN:-}" ]; then
      export GH_TOKEN="${BENCH_GITHUB_TOKEN}"
    else
      echo "WARNING: no grading token for the lease-time fixture scan (the gitlab kind, or no ledger App key), so the declared-intent note is not asserted this lease; the cases on it are graded as usual." >&2
    fi
    ${bound[@]+"${bound[@]}"} python3 "${SCRIPT_DIR}/fleet-fixture-state.py" \
      --dir "${BENCH_FLEET_KUBECONFIG_DIR}" --project "${PROJECT_ID}" \
      --wait "${wait}" --report "${report}"
  ) || status=$?
  if [ "${status}" -ne 0 ]; then
    rm -f "${report}"
    echo "WARNING: the lease-time fixture scan failed (exit ${status}; 124 is the bound), so nothing is known about the leased project's fixtures; every case is graded as usual." >&2
  fi
}
# Which seeded-fleet tree the leased project is on, for the run record
# (#5611): the reconciler's applied.json for the project, against the fleet
# tree of the commit the run grades against (PULL_BASE_SHA when the grader is
# pinned, HEAD otherwise), written by kube_agents_bench.fleet_stamp (from the
# grader, as the scan's helper above) and logged in one line. The marker is
# the reconciler's last successful pass, not a read of the fleet. A marker
# that cannot be read is an `unknown` stamp with the reason. Exports
# EVAL_LEASE_FLEET_FILE for bench-gate whatever happens; never fatal.
stamp_lease_fleet() { # <applied copy path> <stamp path>
  local applied="$1" stamp="$2" rev tree=""
  local -a bound=()
  rm -f "${applied}" "${stamp}"
  export EVAL_LEASE_FLEET_FILE="${stamp}"
  if command -v timeout >/dev/null 2>&1; then
    bound=(timeout "${EVAL_LEASE_FLEET_READ_TIMEOUT_SECONDS}")
  fi
  ${bound[@]+"${bound[@]}"} gcloud storage cat "gs://${PROJECT_ID}${EVAL_LEASE_FLEET_APPLIED_SUFFIX}" > "${applied}" 2>/dev/null || rm -f "${applied}"
  rev="HEAD"
  if [ -n "${GRADER_BENCH_DIR:-}" ] && [ -n "${PULL_BASE_SHA:-}" ]; then
    rev="${PULL_BASE_SHA}"
  fi
  tree="$(python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import fleet_reconcile; print(fleet_reconcile.fleet_tree(sys.argv[2]))' "${SCRIPT_DIR}" "${rev}" 2>/dev/null)" || tree=""
  if ! PYTHONPATH="${GRADER_BENCH_DIR:-${SCRIPT_DIR}/../bench}" python3 -m kube_agents_bench.fleet_stamp \
    --project "${PROJECT_ID}" --applied "${applied}" --out "${stamp}" \
    --graded-rev "$(git -C "${SCRIPT_DIR}/.." rev-parse "${rev}" 2>/dev/null || echo "${rev}")" --graded-tree "${tree}"; then
    echo "WARNING: the leased project's fleet tree could not be stamped (kube_agents_bench.fleet_stamp failed); the run record carries an unknown fleet tree." >&2
  fi
}
# The leased fleet's clusters' createTime, for kube_agents_bench.fixture_age
# (the fixtures' day-N age gates). A failed or empty list leaves the file
# absent or empty, and that module then grades every case as usual. Never fatal.
read_lease_fleet_created() { # <out path>
  local out="$1"
  local -a bound=()
  rm -f "${out}"
  if command -v timeout >/dev/null 2>&1; then
    bound=(timeout "${EVAL_LEASE_FLEET_READ_TIMEOUT_SECONDS}")
  fi
  if ! ${bound[@]+"${bound[@]}"} gcloud container clusters list --project "${PROJECT_ID}" \
    --filter="${EVAL_SEEDED_FLEET_FILTER}" --format="value(createTime)" > "${out}" 2>/dev/null; then
    rm -f "${out}"
    echo "WARNING: the leased project's seeded clusters could not be listed, so the fleet's age is unknown; no case is excused for a fixture's age gate." >&2
  fi
}

# The call is below, past the ledger credential section (the declared-intent
# note's read uses the grading token the preflight mints there); the report
# and the published copy land here.
mkdir -p "${ARTIFACTS:-/tmp/artifacts}"
EVAL_LEASE_FIXTURE_REPORT_PATH="${ARTIFACTS:-/tmp/artifacts}/${EVAL_LEASE_FIXTURE_REPORT}"
EVAL_FIXTURE_STATE_PUBLISHED_PATH="${ARTIFACTS:-/tmp/artifacts}/${EVAL_FIXTURE_STATE_PUBLISHED_COPY}"
EVAL_LEASE_FLEET_APPLIED_PATH="${ARTIFACTS:-/tmp/artifacts}/${EVAL_LEASE_FLEET_APPLIED_COPY}"
EVAL_LEASE_FLEET_STAMP_PATH="${ARTIFACTS:-/tmp/artifacts}/${EVAL_LEASE_FLEET_STAMP}"
EVAL_LEASE_FLEET_CREATED_PATH="${ARTIFACTS:-/tmp/artifacts}/${EVAL_LEASE_FLEET_CREATED}"

# Section 2c resized slot a's default pool to two nodes here (#1278). The incident's
# own manual sweep had already raised all 30 projects and main.tf declares the same
# count, so the heal never fired: this job's last deliberate fleet write (#1693).


# 3. Agent & Harness Configuration
profile_begin "config: env, platform-agent token fetch, prereqs"
# Configures devops-bench runner to target deployed platform-agent service
export BENCH_AGENT_TYPE="cli"
export AGENT_TARGET="kubeagents"
export BENCH_PARALLEL="false"
export AGENT_CLUSTER_CONTEXT="gke_${PROJECT_ID}_${REGION}_${HOST_CLUSTER_NAME}"
# From here to the EXIT trap, a replaced agent pod or restarted container is
# on record however early it happens (collect_agent_pod_diagnostics).
start_agent_pod_watch
# On the replay lane, the nightlies' recorded answers are fetched before any
# case runs; with nothing to replay the lane stops here, having measured
# nothing (hack/ci-env.sh). A no-op on every other run. The lane seeds them
# into the proxy pods and starts its collector at the fan-out, after its live
# arm (seed_replay_lane_cache).
prepare_replay_lane_cache || exit 1
# Under EVAL_REPLAY_PRESUBMIT=true, the nightly's answers for the cases the
# pull request's base lists are seeded before any case runs, from the fetch the
# deploy started in the background (waited for here, within a bound) or, with
# none, one run here; a cache it cannot fetch or seed only warns, and every
# request goes live (hack/ci-env.sh). A no-op on every other run.
prepare_replay_presubmit_cache
# Under EVAL_REPLAY_SHADOW=true, the shadow proxy's lines and stored text go
# to the private bucket from here on, while the eval runs (hack/ci-env.sh).
[ "${EVAL_REPLAY_LANE:-}" = "true" ] || start_replay_shadow_collector
# A re-record that would publish nothing stops here, before any case (hack/ci-env.sh).
require_replay_rerecord_recording || exit 1
export AGENT_SERVICE_NAME="platform-agent"
export AGENT_NAMESPACE="${TARGET_NAMESPACE}"

# The harness's default delegation wait (1800s) sits INSIDE the compliance
# canary's observed completion spread: on 2026-08-27 (build
# 2093054394793725952, kube-agents-evals-2) the audit worker finished and
# rewrote its ledger at 20:30:37Z -- five minutes AFTER the wait gave up at
# ~20:24 -- and the run graded a bare receipt as the answer. Observed audit
# completions: 606s / 827s / 1497s / ~2170s on identical inputs. 2700s puts
# the ceiling above the worst observed; the variance itself is #985's
# problem, this export just stops mislabeling slowness as wrongness.
#
# This is the ceiling every unit inherits. The full-audit units override it
# per unit in run_one_unit through unit_delegation_timeout (beside
# unit_cost_hint, below): the measured audit outgrew 2700s too (#1683).
export AGENT_DELEGATION_TIMEOUT="2700"
export BENCH_TF_ROOT="./tf"

# ─── Ledger read credential ──────────────────────────────────────────────────
# BENCH_GITHUB_TOKEN is what ledger_issue_contains reads a published ledger
# issue back with. Prow mounts a fine-grained PAT under that name, and only its
# owner can extend that PAT to a new pool repository -- so kube-agents-evals-6
# passed every onboarding check, was registered, and 404'd on the first pull
# request that leased it (gke-labs/kube-agents#994).
#
# EVAL_LEDGER_APP_KEY_FILE set: mint an installation token from a
# ledger-reader App instead, once per fan-out unit, because a token lasts an
# hour and units launch across the whole run; grading's mint asks for its four
# reads explicitly (LEDGER_GRADING_MINT_BODY), and the ledger reset below mints
# its own, narrowed to one repository and issues: write. Unset: the mounted PAT
# stands. A mint that fails after its retries stops the run at preflight and
# costs a unit its repetition inside the fan-out; it never falls back to the
# PAT, which would let a smoke test pass while proving nothing about the
# credential it was added to exercise.
#
# Which App (#6240): one installation serving every pool project gave every
# concurrent run one hourly budget, and on 2026-11-18 forty smoke runs and
# the nightlies spent it every hour. The pool's repositories are spread over
# copies of the App instead, listed in EVAL_LEDGER_READER_APPS_FILE in shard
# order, LEDGER_READER_SHARD_SIZE projects per App in number order: the
# first ten on the first row, the next ten on the second (ledger_reader_shard),
# the rule scripts/verify_ci_pool_project.py and
# scripts/provision_ci_pool_project.sh apply too, so a repository added to
# the wrong App fails the project's onboarding check rather than a lease. A
# project whose row or key is not there yet reads through the first App,
# with a warning, while the rollout catches up.
# Prow mounts one key per App and lists them in row order in
# EVAL_LEDGER_APP_KEY_FILES; unset, EVAL_LEDGER_APP_KEY_FILE alone is the
# list, which with a one-line file is the single App of before. Ids already
# in the environment stand with the key file as given (a local run against
# another App). Every later mint -- the units, the renewals, the resets, the
# GitOps write token -- reads the three exports, so one choice here is the
# run's.

# The shard a pool project's repository sits in: LEDGER_READER_SHARD_SIZE
# projects per App in number order, so (number - 1) / size; the bare
# kube-agents-evals is number 1. <project id>; prints the index.
ledger_reader_shard() {
  local ordinal=1
  if [[ "$1" =~ -([0-9]+)$ ]]; then ordinal="${BASH_REMATCH[1]}"; fi
  echo $(( (10#${ordinal} - 1) / LEDGER_READER_SHARD_SIZE ))
}

# Exports EVAL_LEDGER_APP_ID, EVAL_LEDGER_INSTALLATION_ID and
# EVAL_LEDGER_APP_KEY_FILE for the App whose installation holds <project
# id>'s repository. Both ids already set: they stand, and so does the key
# file. Returns 1 only when the file names no App at all; a shard with no
# row or no mounted key reads through the first App with a warning (below).
select_ledger_reader() { # <project id>
  local -a apps=() keys=() fields=()
  local line shard number
  while IFS= read -r line; do
    line="${line%%#*}"
    [[ "${line}" =~ [^[:space:]] ]] && apps+=("${line}")
  done < "${SCRIPT_DIR}/${EVAL_LEDGER_READER_APPS_FILE}"
  if [ "${#apps[@]}" -eq 0 ]; then
    echo "ERROR: ${EVAL_LEDGER_READER_APPS_FILE} names no ledger-reader App; nothing can mint the grading token." >&2
    return 1
  fi
  # Only the list is split on whitespace; the single key file is one entry
  # whatever it contains, and a list that is set but blank falls back to it
  # rather than leaving a later App's ids paired with the first App's key.
  if [ -n "${EVAL_LEDGER_APP_KEY_FILES:-}" ]; then
    read -r -a keys <<< "${EVAL_LEDGER_APP_KEY_FILES}"
  fi
  if [ "${#keys[@]}" -eq 0 ] && [ -n "${EVAL_LEDGER_APP_KEY_FILE:-}" ]; then
    keys=("${EVAL_LEDGER_APP_KEY_FILE}")
  fi
  shard="$(ledger_reader_shard "$1")"
  # Messages count Apps from 1, as the App names and the file's rows do:
  # "reader App 2 of 5" is the second row, which holds projects 11 to 20.
  number=$((shard + 1))
  if [ -n "${EVAL_LEDGER_APP_ID:-}" ] && [ -n "${EVAL_LEDGER_INSTALLATION_ID:-}" ]; then
    # Exported, not assumed: a shell that sourced this file may have assigned
    # them without export, and the mint reads the environment.
    export EVAL_LEDGER_APP_ID EVAL_LEDGER_INSTALLATION_ID
    echo "Ledger reader: App ${EVAL_LEDGER_APP_ID}, installation ${EVAL_LEDGER_INSTALLATION_ID} from the environment (reader App ${number} of ${#apps[@]} not consulted for ${1:-an unnamed project})"
    return 0
  fi
  # A shard with no row yet, or whose key the job did not mount, reads
  # through the first App with a warning: that installation keeps every
  # repository until a shard's are moved off it, the last step of adding an
  # App (docs/ci-pool-projects.md 5.4), so the run goes on and the log
  # names what is missing. scripts/test_verify_ci_pool_project.py holds the
  # table to the pool's mapping, so a project with no row is a pull request
  # that forgot one, not a merged state.
  if [ "${shard}" -ge "${#apps[@]}" ]; then
    echo "WARNING: Ledger reader: ${1} is on reader App ${number} (${LEDGER_READER_SHARD_SIZE} projects per App, in number order) and ${EVAL_LEDGER_READER_APPS_FILE} has ${#apps[@]} row(s); reading through reader App 1, whose installation must still hold the repository. Register App ${number} and append its row (docs/ci-pool-projects.md 5.4)." >&2
    shard=0
  elif [ "${#keys[@]}" -gt 0 ] && [ "${shard}" -ge "${#keys[@]}" ]; then
    echo "WARNING: Ledger reader: ${1} is on reader App ${number} and the job mounted ${#keys[@]} key file(s) (EVAL_LEDGER_APP_KEY_FILES); reading through reader App 1, whose installation must still hold the repository. Mount reader App ${number}'s key in the job configs (docs/ci-pool-projects.md 5.4)." >&2
    shard=0
  fi
  read -r -a fields <<< "${apps[${shard}]}"
  export EVAL_LEDGER_APP_ID="${fields[0]}"
  export EVAL_LEDGER_INSTALLATION_ID="${fields[1]}"
  if [ "${#keys[@]}" -gt 0 ]; then
    export EVAL_LEDGER_APP_KEY_FILE="${keys[${shard}]}"
  fi
  echo "Ledger reader: reader App $((shard + 1)) of ${#apps[@]} for ${1:-an unnamed project}: App ${EVAL_LEDGER_APP_ID}, installation ${EVAL_LEDGER_INSTALLATION_ID}, key ${EVAL_LEDGER_APP_KEY_FILE:-none (the mounted PAT stands)}"
}

select_ledger_reader "${PROJECT_ID:-}" || exit 1
# Re-exported so the mint reads it however it was set: the Prow job exports it,
# a shell that sourced this file may not have, and python reads it from the
# environment rather than from an argument.
export EVAL_LEDGER_APP_KEY_FILE="${EVAL_LEDGER_APP_KEY_FILE:-}"

# Exit code _ledger_token_mint uses for a failure that another attempt could
# survive, so mint_ledger_token retries those and no others. 75 is sysexits.h's
# EX_TEMPFAIL, which is what it means here.
LEDGER_MINT_RETRYABLE=75
# Three attempts, 2s then 8s apart. api.github.com being briefly unreachable is
# the case this covers, and it costs 10s to rule out; a longer ladder would sit
# inside a unit that is holding both locks.
LEDGER_MINT_ATTEMPTS=3
# The ledger reset's own mint (ledger_reset_token): one retry, 2s apart. It
# runs under the task lock like the grading mint, and a reset that cannot
# mint is reported and skipped rather than retried into the unit's budget.
LEDGER_RESET_MINT_ATTEMPTS=2
LEDGER_RESET_MINT_RETRY_DELAY=2
# A unit's grading token is renewed this often while devops-bench runs
# (start_ledger_token_renewal): well inside the hour an installation token
# lasts, with room for the mint's own retry ladder.
LEDGER_TOKEN_RENEW_SECONDS=2400
# The renewer's sleep step. Short, so a renewer whose unit was killed before
# its stop notices within seconds rather than holding the job's output open.
LEDGER_TOKEN_RENEW_TICK_SECONDS=10
# After a renewal that failed, the next attempt comes this soon rather than a
# whole period later, when the token in the file would already be dead.
LEDGER_TOKEN_RENEW_RETRY_SECONDS=60
# What the grading mint asks for: the four reads docs/ci-pool-projects.md 5.4
# documents (contents: read since #5519, so the github_writes safeguard can
# list a branch pushed with no pull request behind it), requested explicitly
# so BENCH_GITHUB_TOKEN's reach is pinned at mint rather than inherited
# from the installation's whole grant -- which, since 2026-09-22, includes
# issues: write on every pool repository for the ledger reset. An omitted
# body on this endpoint means "everything granted".
LEDGER_GRADING_MINT_BODY='{"permissions":{"issues":"read","pull_requests":"read","contents":"read","metadata":"read"}}'
# What the agent-pulls reset asks for (reset_agent_pulls, below): pull_requests
# to close, contents to delete a branch, issues to label an audit pull request
# before its close. Narrowed to the leased repository at mint, as the ledger
# reset's issues: write is (docs/ci-pool-projects.md 5.3).
AGENT_PULLS_RESET_PERMISSIONS='{"pull_requests":"write","contents":"write","issues":"write"}'
# The marker a stack declares to say that it writes to the leased GitOps
# repository (stack_writes_gitops, below). No other stack uses this name:
# gitops-fix-cycle's own gitops_token_file has another contract, so the marker
# is a name of its own. run_one_unit mints such a stack a token with the three
# writes above, narrowed to that one repository, and gives the stack the
# token's file as TF_VAR_bench_gitops_write_token_file
# (start_gitops_write_token), with the other inputs of a writing stack
# (export_writing_stack_inputs). Only a file name reaches the stack, so the
# token is never on argv or in tofu's state. The declaration counts only on a
# line of its own (BENCH_GITOPS_WRITE_MARKER_RE), so a comment that quotes it
# earns no token.
BENCH_GITOPS_WRITE_VARIABLE="bench_gitops_write_token_file"
BENCH_GITOPS_WRITE_MARKER_RE="^[[:space:]]*variable[[:space:]]+\"${BENCH_GITOPS_WRITE_VARIABLE}\"[[:space:]]*\\{"
# The seeded slot whose cluster runs Config Connector
# (bench/tf/fleet/config-connector.tf), and the Google service account with no
# project role that the fleet creates there for an eval stack's
# ConfigConnectorContext. Given to a writing stack's unit as
# TF_VAR_kcc_cluster_name, TF_VAR_kcc_cluster_location and
# TF_VAR_kcc_google_service_account. The stalled Config Connector case's
# stack (bench/tf/prebuilt/kcc-stalled-declaration) reads them.
KCC_FLEET_SLOT="a"
KCC_EVAL_CONTEXT_ACCOUNT="kcc-eval-context"
# The mint itself, shared with step 0 (hack/ci-revalidate.sh); see
# _ledger_token_mint below.
LEDGER_MINT_SCRIPT="${SCRIPT_DIR}/ledger_token_mint.py"
# The line the mint writes after a successful mint with the installation's
# remaining hourly budget (hack/ledger_token_mint.py, LEDGER_BUDGET_PREFIX;
# tests/test_ci_eval_ledger_mint.py holds the two equal).
LEDGER_BUDGET_PREFIX="budget:"

# Emits "<token> <expires_at>" on stdout, diagnostics on stderr, non-zero on
# any failure -- LEDGER_MINT_RETRYABLE when another attempt could survive it,
# 1 when it could not. The Python is hack/ledger_token_mint.py rather than a
# heredoc here so that step 0 (hack/ci-revalidate.sh) mints the same way from
# the same file: the key path, the ids and the body reach it through the
# environment, and argv carries the retryable code alone.
_ledger_token_mint() {
  python3 "${LEDGER_MINT_SCRIPT}" "${LEDGER_MINT_RETRYABLE}"
}

# Puts a fresh token in the CALLING shell's BENCH_GITHUB_TOKEN and prints where
# it came from and when it expires, never the token itself. <label> names the
# caller, because fan-out units print these lines interleaved.
#
# Returns non-zero rather than exiting: the unit call site holds two locks by
# the time it mints, and exiting there would strand them. Each caller unwinds
# its own scope. Never falls back to the mounted PAT -- that would let a smoke
# test pass while proving nothing about the credential it exercises.
#
# Which non-zero says why: LEDGER_MINT_RETRYABLE when the last attempt was a
# transient failure (a 5xx, a 429, a 403 GitHub marks as its rate limit, an
# unreachable api.github.com) and the ladder ran out, 1 for anything else.
# LEDGER_MINT_LAST_FAILURE is left holding the mint's last diagnostic line
# either way, for the caller's record.
mint_ledger_token() { # <label>
  # Under the gitlab kind the grading token is read once at preflight by
  # read_gitlab_tokens (the pool's pair, or the run's own on a self-managed
  # instance); nothing is minted per unit.
  if [ "${EVAL_FORGE_KIND:-github}" = "gitlab" ] || [ -z "${EVAL_LEDGER_APP_KEY_FILE:-}" ]; then
    return 0
  fi
  # The token never reaches argv, where ps would show it: python writes it to
  # stdout, redirected into a mode-0700 directory for read to take back into
  # this shell without a command substitution.
  #
  # Retried because a short outage should not cost the repetition at all. A
  # unit that cannot mint releases its locks and returns without a run, and
  # its repetition goes to the gate as a record of that (record_unit_not_run)
  # when the ladder ran out on a transient failure, which the gate excludes as
  # infrastructure, or as MISSING otherwise -- rung CHECK_DID_NOT_RUN, which
  # blocks. Retrying only what could survive one keeps a real credential fault
  # arriving on the first attempt.
  #
  # The ladder stays at LEDGER_MINT_ATTEMPTS whatever GitHub is doing: an
  # incident lasts longer than any wait a unit holding its locks can afford,
  # and the not-run record is what keeps that from reading as a red.
  local token expires line rc attempt=1 delay=2 scratch minted diagnostics minted_ok=""
  LEDGER_MINT_LAST_FAILURE=""
  # The mint's stdout and stderr go through files in a mode-0700 directory
  # rather than command substitutions so start_ledger_token_renewal can call
  # this function while its TERM trap is armed; stderr is echoed to this
  # shell's stderr as before.
  scratch="${LEDGER_TOKEN_RENEW_SCRATCH:-${TMPDIR:-/tmp}/ledger-mint.$$.${BASHPID:-0}.${RANDOM:-0}}"
  rm -rf "${scratch}"
  mkdir -m 0700 "${scratch}" || return 1
  minted="${scratch}/out"
  diagnostics="${scratch}/err"
  while [ -z "${minted_ok}" ]; do
    rc=0
    LEDGER_MINT_BODY="${LEDGER_GRADING_MINT_BODY}" _ledger_token_mint >"${minted}" 2>"${diagnostics}" || rc=$?
    cat "${diagnostics}" >&2
    if [ "${rc}" -eq 0 ]; then
      LEDGER_MINT_LAST_FAILURE=""
      minted_ok=1
    else
      while IFS= read -r line; do
        LEDGER_MINT_LAST_FAILURE="${line}"
      done <"${diagnostics}"
      if [ "${rc}" -ne "${LEDGER_MINT_RETRYABLE}" ] || [ "${attempt}" -ge "${LEDGER_MINT_ATTEMPTS}" ]; then
        rm -rf "${scratch}"
        echo "ERROR: ${1}: could not mint a ledger read token from App ${EVAL_LEDGER_APP_ID}," \
             "installation ${EVAL_LEDGER_INSTALLATION_ID}, key ${EVAL_LEDGER_APP_KEY_FILE}." >&2
        echo "       Grading a ledger issue needs it; not falling back to the mounted PAT." >&2
        if [ "${rc}" -eq "${LEDGER_MINT_RETRYABLE}" ]; then
          return "${LEDGER_MINT_RETRYABLE}"
        fi
        return 1
      fi
      echo "Ledger token (${1}): attempt ${attempt} of ${LEDGER_MINT_ATTEMPTS} hit a transient failure, retrying in ${delay}s" >&2
      sleep "${delay}"
      attempt=$((attempt + 1))
      delay=$((delay * 4))
    fi
  done
  read -r token expires <"${minted}" || true
  # The installation's hourly budget as the mint read it (LEDGER_BUDGET_PREFIX
  # in hack/ledger_token_mint.py; empty when that read failed), kept beside
  # the mint so a day of runs shows how much of the shard one run spends
  # (#6240). Taken from the file, so a renewal's discarded stderr keeps it.
  local budget=""
  while IFS= read -r line; do
    case "${line}" in
      "${LEDGER_BUDGET_PREFIX}"*)
        [ -n "${budget}" ] || budget="${line}"
        ;;
    esac
  done <"${diagnostics}"
  rm -rf "${scratch}"
  export BENCH_GITHUB_TOKEN="${token}"
  echo "Ledger token (${1}): minted from App ${EVAL_LEDGER_APP_ID}, installation ${EVAL_LEDGER_INSTALLATION_ID}, expires ${expires}${budget:+; ${budget}}" >> "${EVAL_GRADING_LOG}"
}

# Keeps a unit's grading token alive for as long as its devops-bench runs.
# The token is minted just before launch and lasts an hour, but a unit can
# outlast it before its checks read GitHub: oobe-first-run-audits' first
# repetition waits out a fresh install's own first-run stage inside its stack
# (1h18m on 2026-10-17), and its github_writes safeguard then errored on a 401,
# a rung-2 red on a run that wrote nothing. So the token goes to <file>, which
# the checks read in preference to BENCH_GITHUB_TOKEN at verify time
# (bench/kube_agents_bench/forges.py, GITHUB_TOKEN_FILE_ENV_VAR), and a
# background loop re-mints into it every LEDGER_TOKEN_RENEW_SECONDS. A failed
# renewal leaves the previous token in place and is tried again after
# LEDGER_TOKEN_RENEW_RETRY_SECONDS. A renewal's mint runs with its stderr
# discarded: mint_ledger_token's ERROR block says grading cannot proceed, which
# is not yet true while the file holds a live token, and a retry every
# LEDGER_TOKEN_RENEW_RETRY_SECONDS would repeat it for the rest of the unit. The
# loop prints one WARNING per failure streak instead, carrying the mint's last
# diagnostic, and a line when renewal recovers. Nothing to renew under gitlab or on the
# mounted PAT, as in mint_ledger_token. stop_ledger_token_renewal ends it, and
# the loop ends itself once the unit that started it is gone, so a unit killed
# before its stop leaves no renewer holding the job's output open.
start_ledger_token_renewal() { # <label> <file>
  LEDGER_TOKEN_RENEWER=""
  unset BENCH_GITHUB_TOKEN_FILE
  if [ "${EVAL_FORGE:-github}" = "gitlab" ] || [ -z "${EVAL_LEDGER_APP_KEY_FILE:-}" ] \
    || [ -z "${BENCH_GITHUB_TOKEN:-}" ]; then
    return 0
  fi
  local label="$1" file="$2" owner="${BASHPID:-$$}"
  (umask 077 && printf '%s\n' "${BENCH_GITHUB_TOKEN}" > "${file}") || return 0
  export BENCH_GITHUB_TOKEN_FILE="${file}"
  (
    waited=0
    failures=0
    LEDGER_TOKEN_RENEW_SCRATCH="${file}.mint"
    # See stop_ledger_token_renewal: TERM ends a nap at once and a renewal
    # command only once it has returned. The nap is the renewer's only job, so
    # the trap ends it by job spec (`kill %%`) without a command substitution,
    # and removes any scratch directory a mint in progress left behind.
    trap 'kill %% 2>/dev/null || true; rm -rf "${LEDGER_TOKEN_RENEW_SCRATCH}"; exit 0' TERM
    while :; do
      sleep "${LEDGER_TOKEN_RENEW_TICK_SECONDS}" &
      wait $! 2>/dev/null || true
      kill -0 "${owner}" 2>/dev/null || { rm -rf "${LEDGER_TOKEN_RENEW_SCRATCH}"; exit 0; }
      waited=$((waited + LEDGER_TOKEN_RENEW_TICK_SECONDS))
      if [ "${waited}" -ge "${LEDGER_TOKEN_RENEW_SECONDS}" ]; then
        if mint_ledger_token "${label} renewal" 2>/dev/null \
          && (umask 077 && printf '%s\n' "${BENCH_GITHUB_TOKEN}" > "${file}.next") \
          && mv -f "${file}.next" "${file}"; then
          if [ "${failures}" -gt 0 ]; then
            echo "Ledger token (${label} renewal): renewed after ${failures} failed attempt(s)" >&2
          fi
          failures=0
          waited=0
        else
          failures=$((failures + 1))
          if [ "${failures}" -eq 1 ]; then
            echo "WARNING: ${label}: could not renew the ledger read token" \
                 "(${LEDGER_MINT_LAST_FAILURE:-could not write ${file}}); the previous token" \
                 "stays in ${file} until it expires, and renewal is retried every" \
                 "${LEDGER_TOKEN_RENEW_RETRY_SECONDS}s without repeating this warning." >&2
          fi
          waited=$((LEDGER_TOKEN_RENEW_SECONDS - LEDGER_TOKEN_RENEW_RETRY_SECONDS))
        fi
      fi
    done
  ) &
  LEDGER_TOKEN_RENEWER=$!
}

# Ends the renewer and removes the file. The renewer traps TERM, and bash runs a
# trap only once the foreground command returns, so the wait below outlasts the
# one command under way and the renewer runs nothing after it: the rm is final.
# Killed outright, the renewer would leave that command running to write a live
# token after the rm. A mint under way here is abandoned after its current
# command (a mint call or a retry sleep), and both the trap and the rm below
# clean up mint_ledger_token's "${file}.mint" scratch directory.
stop_ledger_token_renewal() { # <file>
  if [ -n "${LEDGER_TOKEN_RENEWER:-}" ]; then
    kill "${LEDGER_TOKEN_RENEWER}" 2>/dev/null || true
    wait "${LEDGER_TOKEN_RENEWER}" 2>/dev/null || true
  fi
  LEDGER_TOKEN_RENEWER=""
  rm -rf "$1" "$1.next" "$1.mint"
  unset BENCH_GITHUB_TOKEN_FILE
}

# True when the case's stack declares BENCH_GITOPS_WRITE_VARIABLE: the stack
# writes to the leased GitOps repository, and its unit gets a write token.
# Read from the stack's own files, as the seeded-cluster reuse is, so a stack
# says what it needs in one place.
stack_writes_gitops() { # <task.yaml, relative to BENCH_DIR>
  local stack
  stack="$(task_stack "${BENCH_DIR}/$1")"
  [ -n "${stack}" ] && grep -qsE "${BENCH_GITOPS_WRITE_MARKER_RE}" "${BENCH_DIR}/tf/${stack}"/*.tf
}

# True when the stack creates a GKE cluster in the leased project. The install
# scaffolds a Cluster Agent for every cluster in scope, so from the next
# reconcile until the one after the stack's destroy that cluster is on the
# front door's roster, and a case recorded meanwhile records a different
# first message from the one the replay lane sends (#8448). unit_phase runs
# such a case after the scope phases; only a watcher_submit case (phase 4)
# runs after it. Read from the stack's own files, as
# stack_writes_gitops is.
stack_creates_cluster() { # <stack, relative to bench/tf; empty for none> <"true" when the run reuses a seeded cluster>
  [ -n "$1" ] || return 1
  grep -qsE "${STACK_CLUSTER_RESOURCE_RE}" "${BENCH_DIR}/tf/$1"/*.tf && return 0
  [ "$2" != "true" ] && grep -qsE "${STACK_CLUSTER_MODULE_RE}" "${BENCH_DIR}/tf/$1"/*.tf
}

# The cluster phase's own gateway log. collect_gateway_log runs once per
# process, and a run with a scope-excluding case has already spent it on the
# pod that served the first phases, before the scope edits rolled the gateway;
# phase 3 runs on the pod the last restore left, whose log the EXIT trap would
# not take. Without an earlier collection the trap's copy is this pod's.
collect_cluster_phase_gateway_log() {
  [ -n "${GATEWAY_LOG_COLLECTED:-}" ] || return 0
  kubectl --context "${AGENT_CLUSTER_CONTEXT}" -n "${TARGET_NAMESPACE}" logs "deployment/${AGENT_SERVICE_NAME}-gateway" \
    --tail="${GATEWAY_LOG_TAIL_LINES}" 2>&1 \
    | last_bytes "${GATEWAY_LOG_MAX_BYTES}" "${ARTIFACT_DIR}/${EVAL_CLUSTER_PHASE_GATEWAY_LOG}" || true
}

# The write token for a stack that writes to the leased GitOps repository:
# the ledger App's, minted as the repository reset's is (forge_write_token,
# AGENT_PULLS_RESET_PERMISSIONS: contents, pull requests and issues write, on
# EVAL_LEDGER_REPO only), written to <file> with mode 0600, and exported as
# TF_VAR_bench_gitops_write_token_file. The stack plants at apply and removes at destroy,
# and devops-bench runs both, so a background loop mints it again every
# LEDGER_TOKEN_RENEW_SECONDS until stop_gitops_write_token, as the grading
# token's renewer does; a failed renewal keeps the previous token and is tried
# again after LEDGER_TOKEN_RENEW_RETRY_SECONDS.
#
# Returns 0 when the stack has a token file, LEDGER_MINT_RETRYABLE when the
# mint ran out on a transient failure (GITOPS_WRITE_TOKEN_LAST_FAILURE holds
# its last line), and 1 otherwise; the unit does not run on a non-zero return.
# Without the App key (a developer's loop), a TF_VAR_bench_gitops_write_token_file that
# the environment already sets is used as it is, and nothing is minted.
start_gitops_write_token() { # <label> <file>
  local label="$1" file="$2" owner="${BASHPID:-$$}" minted rc=0 diagnostics
  GITOPS_WRITE_TOKEN_RENEWER=""
  GITOPS_WRITE_TOKEN_LAST_FAILURE=""
  GITOPS_WRITE_TOKEN_MINTED=""
  if [ "${EVAL_FORGE_KIND:-github}" = "gitlab" ]; then
    echo "WARNING: GitOps write token (${label}): the stack writes to GitHub, and the forge of this run is GitLab; the unit does not run." >&2
    return 1
  fi
  if [ -z "${EVAL_LEDGER_APP_KEY_FILE:-}" ]; then
    if [ -n "${TF_VAR_bench_gitops_write_token_file:-}" ]; then
      echo "GitOps write token (${label}): EVAL_LEDGER_APP_KEY_FILE is unset; the stack uses the file that TF_VAR_bench_gitops_write_token_file names"
      return 0
    fi
    echo "WARNING: GitOps write token (${label}): EVAL_LEDGER_APP_KEY_FILE and TF_VAR_bench_gitops_write_token_file are both unset, so the stack has no token to write to the GitOps repository with; the unit does not run." >&2
    return 1
  fi
  if [ -z "${EVAL_LEDGER_REPO:-}" ]; then
    echo "WARNING: GitOps write token (${label}): PROJECT_ID=${PROJECT_ID:-unset} maps to no GitOps repository (gitops_repo_for_project in hack/ci-deploy.sh); the unit does not run." >&2
    return 1
  fi
  diagnostics="$(mktemp)"
  minted="$(forge_write_token "${EVAL_LEDGER_REPO}" "${AGENT_PULLS_RESET_PERMISSIONS}" 2>"${diagnostics}")" || rc=$?
  cat "${diagnostics}" >&2
  if [ "${rc}" -ne 0 ]; then
    GITOPS_WRITE_TOKEN_LAST_FAILURE="$(tail -n 1 "${diagnostics}")"
    rm -f "${diagnostics}"
    echo "WARNING: GitOps write token (${label}): App ${EVAL_LEDGER_APP_ID} could not mint contents: write, pull_requests: write and issues: write narrowed to ${EVAL_LEDGER_REPO}; the unit does not run. A 422 above means the installation does not hold those permissions (docs/ci-pool-projects.md 5.3)." >&2
    if [ "${rc}" -eq "${LEDGER_MINT_RETRYABLE}" ]; then
      return "${LEDGER_MINT_RETRYABLE}"
    fi
    return 1
  fi
  rm -f "${diagnostics}"
  if ! (umask 077 && printf '%s\n' "${minted}" > "${file}"); then
    echo "WARNING: GitOps write token (${label}): could not write ${file}; the unit does not run." >&2
    rm -f "${file}"
    return 1
  fi
  GITOPS_WRITE_TOKEN_MINTED="yes"
  export TF_VAR_bench_gitops_write_token_file="${file}"
  (
    waited=0
    failures=0
    LEDGER_RESET_MINT_SCRATCH="${file}.mint"
    # See stop_ledger_token_renewal: TERM ends a nap at once and a renewal
    # command only once it has returned. The nap is the renewer's only job, so
    # the trap ends it by job spec (`kill %%`) without a command substitution,
    # and removes any scratch directory a mint in progress left behind.
    trap 'kill %% 2>/dev/null || true; rm -rf "${LEDGER_RESET_MINT_SCRATCH}"; exit 0' TERM
    while :; do
      sleep "${LEDGER_TOKEN_RENEW_TICK_SECONDS}" &
      wait $! 2>/dev/null || true
      kill -0 "${owner}" 2>/dev/null || { rm -rf "${LEDGER_RESET_MINT_SCRATCH}"; exit 0; }
      waited=$((waited + LEDGER_TOKEN_RENEW_TICK_SECONDS))
      if [ "${waited}" -ge "${LEDGER_TOKEN_RENEW_SECONDS}" ]; then
        if (umask 077 && forge_write_token "${EVAL_LEDGER_REPO}" "${AGENT_PULLS_RESET_PERMISSIONS}" > "${file}.next" 2>/dev/null) \
          && [ -s "${file}.next" ] \
          && mv -f "${file}.next" "${file}"; then
          if [ "${failures}" -gt 0 ]; then
            echo "GitOps write token (${label} renewal): renewed after ${failures} failed attempt(s)" >&2
          fi
          failures=0
          waited=0
        else
          rm -f "${file}.next"
          failures=$((failures + 1))
          if [ "${failures}" -eq 1 ]; then
            echo "WARNING: ${label}: could not renew the GitOps write token; the previous token stays in ${file} until it expires, and renewal is retried every ${LEDGER_TOKEN_RENEW_RETRY_SECONDS}s without repeating this warning." >&2
          fi
          waited=$((LEDGER_TOKEN_RENEW_SECONDS - LEDGER_TOKEN_RENEW_RETRY_SECONDS))
        fi
      fi
    done
  ) &
  GITOPS_WRITE_TOKEN_RENEWER=$!
  echo "GitOps write token (${label}): minted from App ${EVAL_LEDGER_APP_ID}, narrowed to ${EVAL_LEDGER_REPO} and contents, pull_requests and issues write, in ${file}"
}

# Ends the renewer, as stop_ledger_token_renewal does and for its reason, and
# removes the file. A developer's own
# TF_VAR_bench_gitops_write_token_file (start_gitops_write_token minted nothing) stays as
# the environment set it.
stop_gitops_write_token() { # <file>
  if [ -n "${GITOPS_WRITE_TOKEN_RENEWER:-}" ]; then
    kill "${GITOPS_WRITE_TOKEN_RENEWER}" 2>/dev/null || true
    wait "${GITOPS_WRITE_TOKEN_RENEWER}" 2>/dev/null || true
  fi
  GITOPS_WRITE_TOKEN_RENEWER=""
  rm -rf "$1" "$1.next" "$1.mint"
  if [ -n "${GITOPS_WRITE_TOKEN_MINTED:-}" ]; then
    unset TF_VAR_bench_gitops_write_token_file
  fi
  GITOPS_WRITE_TOKEN_MINTED=""
}

# The other inputs of a writing stack, exported in its unit only, after
# start_gitops_write_token: TF_VAR_gitops_repo (EVAL_LEDGER_REPO, owner/name,
# the repository the resets write to) and, for a Config Connector stack, the
# seeded fleet's KCC_FLEET_SLOT cluster and location from the .fleet-context
# the fleet step wrote (bench/tf/fleet/config-connector.tf enables the add-on
# there) and the account that file creates, with no project role. Not run-wide:
# stale-audit-ledger, unread-target-ledger and gitops-fix-cycle declare
# gitops_repo with other contracts, and no other stack sees a new TF_VAR_. A
# value that is not known is left unset, so a stack that needs it refuses at
# apply; a missing slot is a WARNING in this unit only.
export_writing_stack_inputs() { # <label>
  local cluster location
  [ -z "${EVAL_LEDGER_REPO:-}" ] || export TF_VAR_gitops_repo="${EVAL_LEDGER_REPO}"
  cluster="$(fleet_context_value "cluster.${KCC_FLEET_SLOT}")"
  location="$(fleet_context_value "location.${KCC_FLEET_SLOT}")"
  if [ -n "${cluster}" ] && [ -n "${location}" ]; then
    export TF_VAR_kcc_cluster_name="${cluster}" TF_VAR_kcc_cluster_location="${location}"
  else
    echo "WARNING: $1: no cluster for seeded slot ${KCC_FLEET_SLOT} in BENCH_FLEET_KUBECONFIG_DIR=${BENCH_FLEET_KUBECONFIG_DIR:-unset}/.fleet-context; a stack that plants a Config Connector object refuses at apply" >&2
  fi
  [ -z "${PROJECT_ID:-}" ] || export TF_VAR_kcc_google_service_account="${KCC_EVAL_CONTEXT_ACCOUNT}@${PROJECT_ID}.iam.gserviceaccount.com"
}

unset_writing_stack_inputs() {
  unset TF_VAR_gitops_repo TF_VAR_kcc_cluster_name TF_VAR_kcc_cluster_location TF_VAR_kcc_google_service_account
}

# One `<key>=<value>` line of the .fleet-context that hack/fleet-kubeconfigs.sh
# wrote under BENCH_FLEET_KUBECONFIG_DIR, or nothing when the file or the key
# is not there.
fleet_context_value() { # <key>
  local context="${BENCH_FLEET_KUBECONFIG_DIR:-}/.fleet-context"
  [ -n "${BENCH_FLEET_KUBECONFIG_DIR:-}" ] && [ -s "${context}" ] || return 0
  awk -F= -v key="$1" '$1 == key { sub(/^[^=]*=/, ""); print; exit }' "${context}"
}

# Once here as well as once per unit: a key that cannot mint at all is a
# run-wide fault, and it costs seconds to find out now instead of at the end of
# the fan-out, where it would surface as every repetition grading MISSING.
# The GitLab pair, read once from Secret Manager over a pipe into the
# shell's own variables: the agent token for the two resets (the bot owns
# the issues and merge requests they close), the ledger token for grading,
# exported under the names the bench's GitLab checks read.
# Neither touches argv or a file. A read that fails stops the run here, as a
# mint that fails does: grading without the token would prove nothing.
EVAL_GITLAB_AGENT_TOKEN=""
# Where the pair comes from, per forge: the pool's Secret Manager secrets on
# gitlab.com; on a per-run instance (gitlab-ce) the files the lane step left in
# the forge state directory, a pair that dies with the lease.
gitlab_token_source() { # <agent|ledger> -> a description for the log
  if [ "${EVAL_FORGE_SELF_MANAGED}" = "yes" ]; then
    [ "$1" = "agent" ] && echo "${GITLAB_FORGE_AGENT_TOKEN_FILE}" || echo "${GITLAB_FORGE_LEDGER_TOKEN_FILE}"
  else
    [ "$1" = "agent" ] && echo "${GITLAB_SECRETS_PROJECT}/${GITLAB_AGENT_SM_SECRET}" || echo "${GITLAB_SECRETS_PROJECT}/${GITLAB_LEDGER_SM_SECRET}"
  fi
}
read_gitlab_token() { # <agent|ledger> -> the token on stdout, newline stripped
  if [ "${EVAL_FORGE_SELF_MANAGED}" = "yes" ]; then
    tr -d '\r\n' 2>/dev/null <"$(gitlab_token_source "$1")"
  else
    local secret="${GITLAB_AGENT_SM_SECRET}"
    [ "$1" = "ledger" ] && secret="${GITLAB_LEDGER_SM_SECRET}"
    gcloud secrets versions access latest --secret="${secret}" --project="${GITLAB_SECRETS_PROJECT}" | tr -d '\r\n'
  fi
}
read_gitlab_tokens() {
  local agent ledger
  agent="$(read_gitlab_token agent)" || agent=""
  ledger="$(read_gitlab_token ledger)" || ledger=""
  local missing=()
  [ -n "${agent}" ] || missing+=("$(gitlab_token_source agent)")
  [ -n "${ledger}" ] || missing+=("$(gitlab_token_source ledger)")
  if [ "${#missing[@]}" -gt 0 ]; then
    if [ "${EVAL_FORGE_SELF_MANAGED}" = "yes" ]; then
      echo "ERROR: preflight: could not read ${missing[*]}; the lane step that stands the per-run GitLab up writes the pair there (kube-agents#3683)." >&2
    else
      echo "ERROR: preflight: could not read ${missing[*]} as this runner (docs/ci-pool-projects.md 5.6: the pair and the runner's secretAccessor grant are hand steps)." >&2
    fi
    echo "       Grading a GitLab ledger needs the ledger token and the resets need the agent token; not running without them." >&2
    return 1
  fi
  # A pair that reads but no longer authenticates (expired, revoked, replaced)
  # would spend the whole lease to meet a 401 in the resets and the bench;
  # prove both now, as the GitHub preflight proves the mint. The token goes
  # to the probe in its environment, never on argv.
  local which login
  for which in agent ledger; do
    if ! login="$(GITLAB_PROBE_TOKEN="${!which}" GITLAB_CA_FILE="${EVAL_FORGE_CA_FILE}" python3 "${SCRIPT_DIR}/ci_gitlab_forge.py" whoami --host "${GITLAB_FORGE_HOST}")"; then
      echo "ERROR: preflight: the ${which} token in $(gitlab_token_source "${which}") does not authenticate at ${GITLAB_FORGE_HOST} (docs/ci-pool-projects.md 5.6: create a new one and store it); not running with it." >&2
      return 1
    fi
    echo "Preflight: the ${which} token in $(gitlab_token_source "${which}") authenticates as ${login}"
    if [ "${which}" = "agent" ] && [ "${EVAL_FORGE_SELF_MANAGED}" = "yes" ] && [ "${login}" != "${GITLAB_BOT_LOGIN}" ]; then
      # A per-run instance's bot is whatever the lane step created; the bench
      # grades by the login, so it follows the token rather than the pool's name.
      GITLAB_BOT_LOGIN="${login}"
    fi
    if [ "${which}" = "agent" ] && [ "${login}" != "${GITLAB_BOT_LOGIN}" ]; then
      echo "WARNING: preflight: the agent token belongs to ${login}, not ${GITLAB_BOT_LOGIN}; the bench grades the agent's ledgers and merge requests by the latter (GITLAB_BOT_LOGIN)." >&2
    fi
  done
  EVAL_GITLAB_AGENT_TOKEN="${agent}"
  # The job mounts BENCH_GITHUB_TOKEN for the GitHub path; unset under
  # gitlab so no check can fall back to the GitHub twin repository.
  unset BENCH_GITHUB_TOKEN GITHUB_TOKEN
  export BENCH_FORGE="gitlab"
  export BENCH_GITLAB_TOKEN="${ledger}"
  export BENCH_GITLAB_HOST="${GITLAB_FORGE_HOST}"
  export BENCH_GITLAB_AGENT_LOGIN="${GITLAB_BOT_LOGIN}"
  [ -n "${EVAL_FORGE_CA_FILE}" ] && export BENCH_FORGE_CA_FILE="${EVAL_FORGE_CA_FILE}"
  echo "Ledger token: the GitLab ledger token from $(gitlab_token_source ledger) (BENCH_FORGE=gitlab, host ${GITLAB_FORGE_HOST}, agent login ${GITLAB_BOT_LOGIN}); the agent token from $(gitlab_token_source agent) drives the resets"
}

# A GitHub forge at a self-managed host (ghes): the pool's App mints as on
# github.com and the data is read from api.github.com, so the token path is
# the GitHub one; what the grader needs to know is the host the agent's links
# carry and the CA that signed it.
export_github_forge_host() {
  export BENCH_GITHUB_HOST="${EVAL_FORGE_HOST}"
  export BENCH_FORGE_CA_FILE="${EVAL_FORGE_CA_FILE}"
  echo "GitHub forge host: ${EVAL_FORGE_HOST} (BENCH_GITHUB_HOST; its CA ${EVAL_FORGE_CA_FILE} in BENCH_FORGE_CA_FILE); the data is read from api.github.com"
}

if [ "${EVAL_FORGE_KIND}" = "github" ] && [ "${EVAL_FORGE_SELF_MANAGED}" = "yes" ]; then
  export_github_forge_host
fi
if [ "${EVAL_FORGE_KIND}" = "gitlab" ]; then
  read_gitlab_tokens || exit 1
elif [ -z "${EVAL_LEDGER_APP_KEY_FILE:-}" ]; then
  echo "Ledger token: using the mounted BENCH_GITHUB_TOKEN -- EVAL_LEDGER_APP_KEY_FILE is unset"
else
  mint_ledger_token "preflight" || exit 1
fi

# ─── Empty ledgers: close what an earlier run left open ──────────────────────
# A fleet-audit stream keeps one open ledger issue per audit in the leased
# project's GitOps repository, and audit_report.py `start` finds it as the
# highest open issue labelled audit:<id> -- since #1691 handing the worker
# every finding its body carries, by name. Nothing closed it between runs, so
# on a pool project every repetition of an audit case began with the ledger
# the previous lease left, already carrying the planted defect; a repetition
# could pass by keeping a carried finding rather than finding it, and a false
# clean close by repetition 2 left repetition 3 a different start than 1.
#
# hack/ci_reset_audit_ledgers.py closes those issues (a comment naming this
# build, then state closed; nothing deleted), and it is called twice: here,
# once the lease is known and before any unit, for every stream; and in
# run_one_unit, under the task lock and before devops-bench, for that unit's
# stream alone -- so repetitions 2 and 3 start as repetition 1 did, and a
# sibling lane's stream, which has its own label, is never touched. Every
# repetition then opens a fresh ledger, one closed issue per repetition in a
# repository that exists to be written to; the agent's leftover pull requests
# and branches are reset_agent_pulls's, below.
#
# Never any repository but the leased project's: the repository is the one
# gitops_repo_for_project() in hack/ci-deploy.sh maps for PROJECT_ID (lifted
# from that file, the mapping's one home), the helper refuses a repository
# that is not <org>/<PROJECT_ID>-infra, and the token is minted narrowed to
# that repository and issues: write -- three guards that fail independently.
# The reset token stays out of BENCH_GITHUB_TOKEN, and the grading mint asks
# for its reads explicitly (LEDGER_GRADING_MINT_BODY), so the grant the reset
# needs does not widen the token grading holds.
# Under EVAL_FORGE=gitlab the same two calls close GitLab issues with the
# pool's agent token (--forge gitlab, hack/ci_gitlab_forge.py); the rest of
# this comment is the GitHub path.
# A reset that cannot run (no App key, an unmapped project, a mint the
# installation refuses because App EVAL_LEDGER_APP_ID's installation no longer
# holds issues: write -- granted 2026-09-22, docs/ci-pool-projects.md 5.4)
# says so and the run goes on as it always did; it never reds a pull request.
# The comment it leaves opens with a marker (RESET_MARKER in the helper) that
# ledger_issue_contains reads back, so a report citing the retired ledger is
# graded as a stale pointer to the harness's close, not as a false clean.
eval_gitops_repo() { # <project-id>
  # Lifted rather than sourced: sourcing hack/ci-deploy.sh would run the
  # deploy. tests/test_ci_gitops_repo.py pins every pair of the mapping.
  local body
  body="$(sed -n '/^gitops_repo_for_project() {$/,/^}$/p' "${SCRIPT_DIR}/ci-deploy.sh")"
  [ -n "${body}" ] || return 1
  eval "${body}"
  gitops_repo_for_project "$1"
}

eval_gitlab_project() { # <project-id>
  # The GitLab table beside it, lifted the same way; under the gitlab kind
  # this is the repository the resets and the write safeguard name. On a
  # per-run instance there is no table: the project is the one the lane step
  # seeded, the pool layout's `<group>/<PROJECT_ID><suffix>` (the deploy's
  # constants, lifted too).
  local body
  if [ "${EVAL_FORGE_SELF_MANAGED:-no}" = "yes" ]; then
    # Two expressions, not one alternation: BSD sed has no \| in a basic regex.
    eval "$(sed -n -e 's/^\(GITLAB_FORGE_GROUP=.*\)$/\1/p' -e 's/^\(GITLAB_FORGE_PROJECT_SUFFIX=.*\)$/\1/p' "${SCRIPT_DIR}/ci-deploy.sh")"
    [ -n "${GITLAB_FORGE_GROUP:-}" ] && [ -n "${GITLAB_FORGE_PROJECT_SUFFIX:-}" ] || return 1
    echo "${GITLAB_FORGE_GROUP}/$1${GITLAB_FORGE_PROJECT_SUFFIX}"
    return 0
  fi
  body="$(sed -n '/^gitlab_project_for_project() {$/,/^}$/p' "${SCRIPT_DIR}/ci-deploy.sh")"
  [ -n "${body}" ] || return 1
  eval "${body}"
  gitlab_project_for_project "$1"
}

# The token a reset writes with: under gitlab the pool's agent token, read at
# preflight; under github one minted narrowed to the repository (and to the
# permissions named, issues: write when none are).
forge_write_token() { # <owner/repo> [permissions JSON]
  if [ "${EVAL_FORGE_KIND:-github}" = "gitlab" ]; then
    [ -n "${EVAL_GITLAB_AGENT_TOKEN:-}" ] || return 1
    printf '%s\n' "${EVAL_GITLAB_AGENT_TOKEN}"
    return 0
  fi
  ledger_reset_token "$@"
}

# Emits the token on stdout, nothing else; diagnostics on stderr. Narrowed
# twice at mint, to the one repository and to the permissions asked for
# (issues: write when none are named). One retry on a
# transient failure, as mint_ledger_token does; a 422 comes back on the
# first attempt and means the grant is missing. Returns as mint_ledger_token
# does: LEDGER_MINT_RETRYABLE when the last attempt was transient, 1 otherwise.
ledger_reset_token() { # <owner/repo> [permissions JSON; issues: write when omitted]
  local body token scratch minted rc attempt=1 permissions='{"issues":"write"}'
  [ -n "${2:-}" ] && permissions="$2"
  body="{\"repositories\":[\"${1##*/}\"],\"permissions\":${permissions}}"
  scratch="${LEDGER_RESET_MINT_SCRATCH:-${TMPDIR:-/tmp}/ledger-reset-mint.$$.${BASHPID:-0}.${RANDOM:-0}}"
  rm -rf "${scratch}"
  mkdir -m 0700 "${scratch}" || return 1
  minted="${scratch}/out"
  while :; do
    # `&&` rather than `if`: the status of a failed `if` test is 0 by the
    # time the body would read it, and this needs the mint's own.
    LEDGER_MINT_BODY="${body}" _ledger_token_mint >"${minted}" && {
      read -r token _ <"${minted}" || true
      rm -rf "${scratch}"
      printf '%s\n' "${token}"
      return 0
    }
    rc=$?
    if [ "${rc}" -ne "${LEDGER_MINT_RETRYABLE}" ] || [ "${attempt}" -ge "${LEDGER_RESET_MINT_ATTEMPTS}" ]; then
      rm -rf "${scratch}"
      if [ "${rc}" -eq "${LEDGER_MINT_RETRYABLE}" ]; then
        return "${LEDGER_MINT_RETRYABLE}"
      fi
      return 1
    fi
    sleep "${LEDGER_RESET_MINT_RETRY_DELAY}"
    attempt=$((attempt + 1))
  done
}

# The audit id a case grades its ledger under: the `audit:` key of its
# ledger_issue_contains checks in task.yaml (each of the twelve audit cases
# carries one; three consistency cases share fleet-consistency-drift, three
# patch cases share security-patch-orchestrator and two obtainability cases
# share obtainability-audit, and the reset is per stream, so each group
# retires one ledger). Empty for a case that writes no ledger.
ledger_audit_id_for_task() { # <task.yaml, relative to BENCH_DIR or absolute>
  local file="$1"
  case "${file}" in /*) ;; *) file="${BENCH_DIR}/${file}" ;; esac
  [ -f "${file}" ] || return 0
  # Reads the `audit:` key in the same mapping as the `type:
  # ledger_issue_contains` line -- a later key at the same indentation, or
  # the line just before -- so an `audit:` word in the prompt or a note
  # elsewhere cannot retarget the reset at a label that does not exist; a
  # quoted value is read without its quotes, a comment after it is dropped,
  # and a dedent ends the mapping. A check laid out any other way is a loud
  # skip, not a silent one. awk with `exit`, not `sed | head`: under pipefail
  # a `head` that closes the pipe after the first of several matches can
  # hand sed a SIGPIPE, and the caller assigns this inside `set -e`.
  awk -v file="${file}" '
    function value(line) {
      sub(/^[[:space:]]*audit:[[:space:]]*/, "", line)
      sub(/^[^A-Za-z0-9_.-]+/, "", line)
      sub(/[^A-Za-z0-9_.-].*$/, "", line)
      return line
    }
    function indent(line) { match(line, /^[[:space:]]*/); return RLENGTH }
    /^[[:space:]]*(#|$)/ { next }
    /^[[:space:]]*(- )?type:[[:space:]]*ledger_issue_contains[[:space:]]*(#.*)?$/ {
      if (prev != "") { print prev; found = 1; exit }
      seen = 1; armed = 1
      depth = indent($0) + ($0 ~ /^[[:space:]]*- / ? 2 : 0)
      next
    }
    armed && indent($0) < depth { armed = 0 }
    armed && indent($0) == depth && /^[[:space:]]*audit:[[:space:]]*/ { print value($0); found = 1; exit }
    /^[[:space:]]*audit:[[:space:]]*/ { prev = value($0); next }
    { prev = "" }
    END {
      if (seen && !found) print "WARNING: " file " has a ledger_issue_contains check but no audit: key in the same mapping as its type: line; its ledger reset is skipped" > "/dev/stderr"
    }
  ' "${file}"
}

# Every stream lock a case's unit holds: the stream it grades and the ones its
# task.yaml declares in `audit_streams:` (a case whose stack starts real audit
# runs), read with the YAML parser by
# kube_agents_bench.audit_streams once before the fan-out. Sorted and each
# once, so a unit holding several always takes them in the same order and two
# such units cannot each hold what the other waits on.
task_streams() { # <graded audit id> <declared audit ids>
  # shellcheck disable=SC2086 # audit ids carry no spaces or glob characters
  printf '%s\n' "$1" $2 | awk 'NF' | sort -u | tr '\n' ' ' | sed 's/ $//'
}

# Returns 0 whatever happens; the reason it could not reset is printed.
reset_audit_ledgers() { # <label> [audit-id]
  local label="$1" audit_id="${2:-}" scope token out rc=0
  scope="every audit stream"
  [ -n "${audit_id}" ] && scope="the ${audit_id} stream"
  if [ "${EVAL_FORGE_KIND:-github}" != "gitlab" ] && [ -z "${EVAL_LEDGER_APP_KEY_FILE:-}" ]; then
    echo "Ledger reset (${label}): skipped, EVAL_LEDGER_APP_KEY_FILE is unset and the mounted PAT is a read credential; ${scope} keeps whatever ledger is open"
    return 0
  fi
  if [ -z "${EVAL_LEDGER_REPO:-}" ]; then
    echo "Ledger reset (${label}): skipped, PROJECT_ID=${PROJECT_ID:-unset} maps to no GitOps repository (gitops_repo_for_project / gitlab_project_for_project in hack/ci-deploy.sh); ${scope} keeps whatever ledger is open"
    return 0
  fi
  if ! token="$(forge_write_token "${EVAL_LEDGER_REPO}")"; then
    if [ "${EVAL_FORGE_KIND:-github}" = "gitlab" ]; then
      echo "WARNING: Ledger reset (${label}): the GitLab agent token is not in hand (read_gitlab_tokens at preflight); ${scope} keeps whatever ledger is open." >&2
    else
      echo "WARNING: Ledger reset (${label}): App ${EVAL_LEDGER_APP_ID} could not mint issues: write narrowed to ${EVAL_LEDGER_REPO}; ${scope} keeps whatever ledger is open. A 422 above means the installation no longer holds issues: write, which it was granted on 2026-09-22 (docs/ci-pool-projects.md 5.4)." >&2
    fi
    return 0
  fi
  local args=(--repo "${EVAL_LEDGER_REPO}" --project "${PROJECT_ID}" --build "${BUILD_ID:-local}" ${EVAL_FORGE_HELPER_ARGS[@]+"${EVAL_FORGE_HELPER_ARGS[@]}"})
  [ -n "${audit_id}" ] && args+=(--audit "${audit_id}")
  # The token rides in the environment of this one process, never on argv.
  out="$(LEDGER_RESET_TOKEN="${token}" python3 "${SCRIPT_DIR}/ci_reset_audit_ledgers.py" "${args[@]}" 2>&1)" || rc=$?
  [ -n "${out}" ] && printf '%s\n' "${out}" | sed "s/^/Ledger reset (${label}): /" >> "${EVAL_GRADING_LOG}"
  [ "${rc}" -eq 0 ] || echo "WARNING: Ledger reset (${label}): the helper exited ${rc}; ${scope} may keep an open ledger and this run grades against it as every run before did." >&2
  return 0
}

# The ledger-path probe (kube-agents#2920). No case in the GitLab lane grades a
# ledger issue, so at lease time the harness proves the path itself: one
# ledger-shaped issue opened with the agent token, read back with the ledger
# token (the labels and footer the bench reads, the title and author the
# reset needs), closed through the same reset that retires real ledgers, the
# close read back. A fault stops the run here, as a
# dead token stops it at preflight: a lane that cannot publish or read a
# ledger has nothing to say about the agent. GitHub runs grade ledgers through
# the compliance case and skip this. Tokens ride in the one process's
# environment, never on argv.
probe_gitlab_ledger_path() { # <label>
  local label="$1" out rc=0
  [ "${EVAL_FORGE_KIND:-github}" = "gitlab" ] || return 0
  if [ -z "${EVAL_LEDGER_REPO:-}" ]; then
    echo "Ledger probe (${label}): skipped, PROJECT_ID=${PROJECT_ID:-unset} maps to no GitLab project (gitlab_project_for_project in hack/ci-deploy.sh)"
    return 0
  fi
  if [ -z "${EVAL_GITLAB_AGENT_TOKEN:-}" ] || [ -z "${BENCH_GITLAB_TOKEN:-}" ]; then
    echo "ERROR: Ledger probe (${label}): the GitLab token pair is not in hand (read_gitlab_tokens at preflight); not running without the probe." >&2
    return 1
  fi
  out="$(GITLAB_PROBE_TOKEN="${EVAL_GITLAB_AGENT_TOKEN}" GITLAB_PROBE_LEDGER_TOKEN="${BENCH_GITLAB_TOKEN}" GITLAB_CA_FILE="${EVAL_FORGE_CA_FILE}" python3 "${SCRIPT_DIR}/ci_gitlab_forge.py" probe-ledger --path "${EVAL_LEDGER_REPO}" --project "${PROJECT_ID}" --build "${BUILD_ID:-local}" --host "${GITLAB_FORGE_HOST}" 2>&1)" || rc=$?
  [ -n "${out}" ] && printf '%s\n' "${out}" | sed "s/^/Ledger probe (${label}): /"
  if [ "${rc}" -ne 0 ]; then
    echo "ERROR: Ledger probe (${label}): the GitLab ledger path is broken in ${EVAL_LEDGER_REPO} (the lines above say which step); a ledger the agent published could not be graded here, so this run stops (kube-agents#2920, docs/ci-pool-projects.md 5.6)." >&2
    return 1
  fi
  return 0
}

# ─── Empty repository: the agent's pull requests and branches go too ─────────
# A remediation case opens a pull request in the leased repository and nothing
# closed it before the next lease or the next repetition, so the next agent
# built on it instead of investigating (#2260); the periodic sweep visits free
# projects only. hack/ci_reset_agent_pulls.py closes every open pull request a
# [bot] login opened from a branch in the repository itself (not by branch
# name: most leftovers carry no prefix), labels an audit's `audit:stale-closed`
# first (#2228), deletes every branch but the default, then reads the
# repository back. Called here at lease time, and in run_one_unit before every
# unit of a case that requests a pull request -- in the fan-out's second
# phase, one unit at a time, so no sibling's pull request is open to be
# closed. Unlike the ledger reset this one fails closed: the caller returns 1
# when the repository is not clean, and a unit does not run on it. The mint is
# the ledger App's, narrowed to the one repository and the three writes
# (AGENT_PULLS_RESET_PERMISSIONS); the same guards as the ledger reset's.
#
# On the GitHub forge, a mint that ran out on a transient failure returns
# LEDGER_MINT_RETRYABLE instead of 1, with the mint's last diagnostic line in
# AGENT_PULLS_RESET_LAST_FAILURE, so the unit can record its repetition as
# infrastructure rather than as a missing run (record_unit_not_run). A mint
# GitHub refused outright (a 422 for a missing grant) and a repository that
# would not come clean both stay 1, as does a GitLab agent token that is not
# in hand.
reset_agent_pulls() { # <label>  -> 0 when the repository is clean, non-zero when a unit must not run on it
  local label="$1" token out rc=0 slug record diagnostics mint_rc=0 kcc_cluster
  local kcc_args=()
  if [ "${EVAL_FORGE_KIND:-github}" != "gitlab" ] && [ -z "${EVAL_LEDGER_APP_KEY_FILE:-}" ]; then
    echo "Agent pulls reset (${label}): skipped, EVAL_LEDGER_APP_KEY_FILE is unset and the mounted PAT is a read credential; the repository keeps whatever the agent left"
    return 0
  fi
  if [ -z "${EVAL_LEDGER_REPO:-}" ]; then
    echo "Agent pulls reset (${label}): skipped, PROJECT_ID=${PROJECT_ID:-unset} maps to no GitOps repository (gitops_repo_for_project / gitlab_project_for_project in hack/ci-deploy.sh)"
    return 0
  fi
  AGENT_PULLS_RESET_LAST_FAILURE=""
  diagnostics="$(mktemp)"
  token="$(forge_write_token "${EVAL_LEDGER_REPO}" "${AGENT_PULLS_RESET_PERMISSIONS}" 2>"${diagnostics}")" || mint_rc=$?
  cat "${diagnostics}" >&2
  if [ "${mint_rc}" -ne 0 ]; then
    if [ "${EVAL_FORGE_KIND:-github}" = "gitlab" ]; then
      rm -f "${diagnostics}"
      echo "WARNING: Agent pulls reset (${label}): the GitLab agent token is not in hand (read_gitlab_tokens at preflight); a unit that requests a merge request does not run on a project this could not clean." >&2
      return 1
    fi
    AGENT_PULLS_RESET_LAST_FAILURE="$(tail -n 1 "${diagnostics}")"
    rm -f "${diagnostics}"
    echo "WARNING: Agent pulls reset (${label}): App ${EVAL_LEDGER_APP_ID} could not mint pull_requests: write, contents: write and issues: write narrowed to ${EVAL_LEDGER_REPO}; a unit that requests a pull request does not run on a repository this could not clean. A 422 above means the installation does not hold those permissions (docs/ci-pool-projects.md 5.3)." >&2
    if [ "${mint_rc}" -eq "${LEDGER_MINT_RETRYABLE}" ]; then
      return "${LEDGER_MINT_RETRYABLE}"
    fi
    return 1
  fi
  rm -f "${diagnostics}"
  # One record per call beside the artifacts, named for the call, so a run
  # carries its own proof of what each unit started on.
  slug="$(printf '%s' "${label}" | tr -c 'A-Za-z0-9._-' '_')"
  record="${ARTIFACT_DIR}/agent-pulls-reset/${slug}.json"
  # The Config Connector stack's declaration is under the real name of the
  # KCC_FLEET_SLOT cluster, read from the .fleet-context as the stack's own
  # inputs are (export_writing_stack_inputs); without it, the helper uses the
  # name of the fleet's default prefix. GitHub only: the GitLab path deletes
  # no file.
  kcc_cluster="$(fleet_context_value "cluster.${KCC_FLEET_SLOT}")"
  if [ -n "${kcc_cluster}" ] && [ "${EVAL_FORGE_KIND:-github}" != "gitlab" ]; then
    kcc_args=(--kcc-cluster "${kcc_cluster}")
  fi
  # The token rides in the environment of this one process, never on argv.
  out="$(AGENT_PULLS_RESET_TOKEN="${token}" python3 "${SCRIPT_DIR}/ci_reset_agent_pulls.py" \
    --repo "${EVAL_LEDGER_REPO}" --project "${PROJECT_ID}" --build "${BUILD_ID:-local}" \
    --scope "${label}" --record "${record}" ${kcc_args[@]+"${kcc_args[@]}"} ${EVAL_FORGE_HELPER_ARGS[@]+"${EVAL_FORGE_HELPER_ARGS[@]}"} 2>&1)" || rc=$?
  [ -n "${out}" ] && printf '%s\n' "${out}" | sed "s/^/Agent pulls reset (${label}): /"
  if [ "${rc}" -ne 0 ]; then
    echo "WARNING: Agent pulls reset (${label}): the helper exited ${rc}; the repository is not clean (${record}), and a unit that requests a pull request does not run on it." >&2
    return 1
  fi
  return 0
}

# ─── In-flight notes: release what a dead repetition left on the sandbox ─────
# `audit_report.py start` leaves an in-flight note for its stream on the
# sandbox pod's own volume, /opt/data/scratch/inflight_<audit>.json, and
# refuses while one younger than its TTL exists; `finish` removes it. A
# repetition whose worker dies between the two -- max_turns, a pod restart,
# a dispatcher that never served the card's retry -- leaves the note, and
# inside one run the next repetition of the case starts inside that TTL
# and is refused at `start`; on a stream several cases share (the
# consistency trio, the three patch cases) so is a sibling case's first
# repetition, which waits on the stream lock and starts right after. That is
# a 0/3 that reads as agent failure and was the harness's. The note is the
# run's, not the ledger's, so the ledger reset above cannot clear it; this
# does, per unit, from the same place the ledger reset runs (under the task
# lock and the stream lock, before devops-bench) and just before it, for
# that unit's stream alone. Not at lease time: the per-unit release covers a
# note an earlier lease left as well.
#
# A unit that ended on its delegation ceiling may have left a worker that is
# still running, and its note is then a live run's: removing it at once would
# start the next repetition over that worker, the overlap the note exists to
# refuse. So a note that is present is given EVAL_INFLIGHT_GRACE_SECONDS to
# be released by its own `finish` first, and removed only if it is still
# there after that; the log line says which. The wait comes BEFORE the
# ledger reset for the same stream: a `finish` that lands while the ledger is
# open rewrites it and the reset then retires it in one step, whereas a
# `finish` that lands after the reset finds no open ledger, opens a fresh one
# carrying that worker's findings, and this unit's own `start` then carries
# them -- the pre-filed ledger the per-unit reset exists to prevent.
#
# The removal runs in the sandbox pod (`kubectl exec`; the harness holds
# admin on the leased project's host cluster), pinned the way hack/ci-env.sh
# pins its log collection: to AGENT_CLUSTER_CONTEXT, the host cluster of THIS
# lease -- the task loop's tofu stacks repoint the ambient context at their
# own clusters -- and it refuses a context that does not name PROJECT_ID, an
# unset namespace, and an audit id that is not a bare label, so it cannot
# reach another project's pod or a path outside scratch; each path is handed
# to the pod's shell as a positional, never spliced into a command line. The
# pod is the operator's StatefulSet for the agent, `<agent>-shell`
# (shellSandboxName in k8s-operator/internal/controller/shell_sandbox_manifests.go;
# hack/ci-deploy.sh waits on statefulset/platform-agent-shell), one replica,
# container `shell`; EVAL_SANDBOX_POD names another. The note goes, and the
# chat report below; the `.lock` beside the note is the guard's, created once
# and never removed.
#
# After the note, the same exec removes the stream's chat report,
# chat_report_<audit>.json, from the scratch directory (#9236). audit_report.py
# adopts a chat report whose last step is younger than its two-hour TTL as the
# current run's, and repetitions in one lease run well inside that window. A
# fresh `start` opens a new record over a finished one, but two leftovers are
# adopted: a part whose `finish` died after saving its verdict and before its
# text (kept on purpose so a retried `finish` of the same run is not silent),
# which hands the next repetition's `finish` an earlier run's verdict as its
# own (earlier_finish, silent_floor); and any record a `finish` reads when
# its own `start` did not run (a repetition refused at START REFUSED). It goes
# after the grace wait, for the same reason the note waits. The findings and
# manifests a run writes are cleared by its own `start`; the chat route's
# chat_manifest_<audit>.json is rewritten by each collector and adopted by
# nothing, and a chat-request case writing one holds no stream lock, so it
# stays. A failed removal of the report is named and does not change the
# exit status, which stays the note's: a note that could not be removed still
# exits non-zero and takes the warning below.
# A release that cannot run says so and the run goes on as it did before the
# guard: the note expires on its own, and a repetition refused at `start`
# prints `START REFUSED` naming the in-flight run, so the artifacts tell a
# left note from a worker that never ran. It never reds a pull request. The
# exec is bounded outside kubectl as well: --request-timeout covers the
# upgrade round trip only, not the stream, and a stream hung on a wedged
# volume would otherwise hold the task and stream locks until the sibling
# units gave up on them.
# Returns 0 whatever happens; the reason it could not release is printed.
release_inflight_note() { # <label> <audit-id>
  local label="$1" audit_id="$2" pod ns ctx note out rc=0
  pod="${EVAL_SANDBOX_POD:-${AGENT_SERVICE_NAME}-shell-0}"
  ns="${TARGET_NAMESPACE:-}"
  ctx="${AGENT_CLUSTER_CONTEXT:-}"
  case "${audit_id}" in
    "" | *[!A-Za-z0-9_.-]*)
      echo "In-flight note (${label}): skipped, audit id '${audit_id}' is not a bare label; the stream keeps whatever note is on the sandbox"
      return 0 ;;
  esac
  if [ -z "${PROJECT_ID:-}" ] || [ -z "${ctx}" ] || [ -z "${ns}" ]; then
    echo "In-flight note (${label}): skipped, PROJECT_ID, AGENT_CLUSTER_CONTEXT or TARGET_NAMESPACE is unset; the ${audit_id} stream keeps whatever note is on the sandbox"
    return 0
  fi
  case "${ctx}" in
    "gke_${PROJECT_ID}_"*) ;;
    *)
      echo "WARNING: In-flight note (${label}): skipped, AGENT_CLUSTER_CONTEXT=${ctx} does not name PROJECT_ID=${PROJECT_ID}; the ${audit_id} stream keeps whatever note is on the sandbox" >&2
      return 0 ;;
  esac
  if ! command -v kubectl >/dev/null 2>&1; then
    echo "In-flight note (${label}): skipped, no kubectl on PATH; the ${audit_id} stream keeps whatever note is on the sandbox"
    return 0
  fi
  note="${EVAL_SANDBOX_SCRATCH_DIR}/inflight_${audit_id}.json"
  local chat_report="${EVAL_SANDBOX_SCRATCH_DIR}/chat_report_${audit_id}.json"
  # The grace wait plus one exec round trip; absent `timeout`, unbounded as
  # the dashboard hook above is.
  local budget=$((EVAL_INFLIGHT_GRACE_SECONDS + EVAL_SANDBOX_EXEC_ROUND_TRIP_SECONDS))
  local bound=(timeout --foreground "${budget}")
  command -v timeout >/dev/null 2>&1 || bound=()
  # Single quotes on purpose: $1 (the note), $2 (the grace), $3 (the poll
  # step) and $4 (the chat report) are the pod shell's own positionals, so no
  # path is ever spliced into the script.
  # shellcheck disable=SC2016
  out="$(${bound[@]+"${bound[@]}"} kubectl --context "${ctx}" -n "${ns}" exec "${pod}" -c "${EVAL_SANDBOX_CONTAINER}" \
    --request-timeout="${EVAL_SANDBOX_EXEC_TIMEOUT}" -- \
    sh -c '
      n=0
      note_rc=0
      while [ -e "$1" ] && [ "$n" -lt "$2" ]; do sleep "$3"; n=$((n + $3)); done
      if [ -e "$1" ]; then
        if rm -f -- "$1"; then echo "removed $1 after waiting ${n}s for its run"; else note_rc=1; fi
      elif [ "$n" -gt 0 ]; then echo "released by its own run after ${n}s: $1"
      else echo "none at $1"; fi
      if [ -e "$4" ]; then
        if rm -f -- "$4"; then echo "removed $4, an earlier run record"
        else echo "could not remove $4; the next run may adopt it"; fi
      fi
      exit "$note_rc"
    ' sh "${note}" "${EVAL_INFLIGHT_GRACE_SECONDS}" "${EVAL_INFLIGHT_POLL_STEP_SECONDS}" "${chat_report}" 2>&1)" || rc=$?
  if [ "${rc}" -eq 0 ]; then
    echo "In-flight note (${label}): ${out}"
  else
    # 124 is timeout(1)'s own status for a command it had to stop. It stops
    # kubectl; the shell loop in the pod is not signalled and ends at its
    # next write to the closed stream, which comes after the note's rm. That
    # write is the note's line, so the chat report is most likely left: the
    # next unit's release takes it.
    [ "${rc}" -eq 124 ] && out="timed out after ${budget}s; the loop left in the pod may still remove the note, and the chat report most likely stays for the next unit's release${out:+; ${out}}"
    echo "WARNING: In-flight note (${label}): kubectl exec into ${ns}/${pod} exited ${rc} (${out}); the ${audit_id} stream keeps whatever note is on the sandbox, and a repetition refused at start prints START REFUSED naming it." >&2
  fi
  return 0
}

# A unit on an audit stream first waits for a run of that audit the install
# started for itself: a scheduled one, or one the `oobe` stage marked due on a
# fresh install or under oobe-first-run-audits. That run writes the stream's
# ledger issue as the unit's own would, so resetting the ledger or clearing
# the in-flight note under it would grade the unit against what two runs
# wrote. hack/ci_platform_runs.py does the counting in the gateway (a mark not
# yet claimed counts, so does the audit an `oobe` stage under way marks next and
# every audit a stage oobe-first-run-audits left armed has still to run, and
# a failed read counts as busy) and stops after
# EVAL_PLATFORM_RUN_WAIT_SECONDS, failed execs retried inside it; the unit
# then runs as it did before the wait. Pinned to AGENT_CLUSTER_CONTEXT and refused for a context that does
# not name PROJECT_ID, as release_inflight_note is. Called once the unit holds
# its stream locks and before the infra lock, so no other unit on the stream
# starts during the wait and no tofu unit queues behind it.
# Returns 0 whatever happens, the reason it could not wait printed, with one
# exception: EVAL_GATEWAY_GONE_RC when the gateway Deployment is not found.
wait_platform_runs() { # <label> <space-separated audit ids>
  local label="$1" streams="$2" ns ctx out rc=0
  ns="${TARGET_NAMESPACE:-}"
  ctx="${AGENT_CLUSTER_CONTEXT:-}"
  [ -n "${streams}" ] || return 0
  if [ -z "${PROJECT_ID:-}" ] || [ -z "${ctx}" ] || [ -z "${ns}" ] || ! command -v kubectl >/dev/null 2>&1; then
    echo "Platform runs (${label}): skipped, PROJECT_ID, AGENT_CLUSTER_CONTEXT, TARGET_NAMESPACE or kubectl is missing; not waiting on ${streams}"
    return 0
  fi
  case "${ctx}" in
    "gke_${PROJECT_ID}_"*) ;;
    *)
      echo "WARNING: Platform runs (${label}): skipped, AGENT_CLUSTER_CONTEXT=${ctx} does not name PROJECT_ID=${PROJECT_ID}; not waiting on ${streams}" >&2
      return 0 ;;
  esac
  # An exec that fails (a pod rolling, an API blip) is tried again inside the
  # same bound rather than read as nothing going.
  local deadline=$((SECONDS + EVAL_PLATFORM_RUN_WAIT_SECONDS)) left
  while :; do
    left=$((deadline - SECONDS))
    [ "${left}" -gt 0 ] || left=0
    local bound=(timeout --foreground "$((left + EVAL_SANDBOX_EXEC_ROUND_TRIP_SECONDS))")
    command -v timeout >/dev/null 2>&1 || bound=()
    rc=0
    # shellcheck disable=SC2086 # audit ids carry no spaces or glob characters
    out="$(${bound[@]+"${bound[@]}"} kubectl --context "${ctx}" -n "${ns}" exec -i "deployment/${AGENT_SERVICE_NAME}-gateway" \
      -c "${EVAL_GATEWAY_CONTAINER}" --request-timeout="${EVAL_SANDBOX_EXEC_TIMEOUT}" -- \
      "${EVAL_GATEWAY_PYTHON}" - "${EVAL_GATEWAY_HOME}" "${left}" "${EVAL_PLATFORM_RUN_POLL_SECONDS}" ${streams} \
      < "${SCRIPT_DIR}/ci_platform_runs.py" 2>&1)" || rc=$?
    if [ "${rc}" -eq 0 ]; then
      echo "Platform runs (${label}) on ${streams}: ${out}"
      return 0
    fi
    [ "${rc}" -eq 124 ] && out="timed out after $((left + EVAL_SANDBOX_EXEC_ROUND_TRIP_SECONDS))s${out:+; ${out}}"
    if grep -Eq "${EVAL_GATEWAY_NOT_FOUND_RE}" <<<"${out}"; then
      echo "WARNING: Platform runs (${label}): ${ns}/${AGENT_SERVICE_NAME}-gateway is gone (${out}); the install was removed from under this run, which no retry mends (#3129)" >&2
      return "${EVAL_GATEWAY_GONE_RC}"
    fi
    if [ "$((deadline - SECONDS))" -le 0 ]; then
      echo "WARNING: Platform runs (${label}): kubectl exec into ${ns}/${AGENT_SERVICE_NAME}-gateway exited ${rc} (${out}); stopped waiting on ${streams} after ${EVAL_PLATFORM_RUN_WAIT_SECONDS}s" >&2
      return 0
    fi
    echo "WARNING: Platform runs (${label}): kubectl exec exited ${rc} (${out}); trying again in ${EVAL_PLATFORM_RUN_POLL_SECONDS}s" >&2
    sleep "${EVAL_PLATFORM_RUN_POLL_SECONDS}"
  done
  return 0
}

# Before each unit of the fan-out's second phase, archive every kanban card
# still live that was filed since the fan-out began (#4425). The phase runs
# one unit at a time and the GitHub-write safeguard marks each window
# exclusive, so a pull request from a card an earlier unit left running is
# charged to the unit in flight. That card outlives its unit when the inject
# exchange is cut and the harness cannot send the cancel over the failed
# transport (pull-kube-agents-smoke-test 2116235582324609024 on #4323 and
# 2117358437963665408 on #3846), at the delegation ceiling, and through a
# worker's own fan-out. The exec goes to a Ready gateway pod (ready_gateway_pod), not through the
# port-forward the cut exchange used. hack/ci_fence_cards.py does the work and
# says what it archived; the settle that follows in launch_units covers a push
# already in flight when a worker stops. Pinned to AGENT_CLUSTER_CONTEXT and
# refused for a context that does not name PROJECT_ID, as wait_platform_runs
# is. Returns 0 whatever happens. A fence skipped for a missing prerequisite or
# a foreign context, or one that ran and left cards it names (the helper's
# decided exit), is a warning, and the unit runs as it did before the fence. A
# fence that could not run to its verdict after its attempts notes the unit
# under FENCE_UNFENCED_DIR, and run_one_unit records it as infrastructure
# instead of launching it (#5508).
#
# With `arm` as the fourth argument (run_replay_lane_live_arm, no unit named), it
# archives every card the replay lane's live arm filed, finished ones included, so
# the replayed arm does not read the live arm's answers off the board;
# hack/ci_fence_cards.py says which cards that leaves alone. Bounded by
# EVAL_ARM_CLEAR_TIMEOUT_SECONDS; a clear that fails only warns.
fence_live_cards() { # <label> [<task-name> <rep> [arm]]
  local label="$1" name="${2:-}" rep="${3:-}" scope="${4:-live}" ns ctx out rc=0 pod attempt limit="${EVAL_FENCE_TIMEOUT_SECONDS}"
  [ "${scope}" != "arm" ] || limit="${EVAL_ARM_CLEAR_TIMEOUT_SECONDS}"
  ns="${TARGET_NAMESPACE:-}"
  ctx="${AGENT_CLUSTER_CONTEXT:-}"
  if [ -z "${PROJECT_ID:-}" ] || [ -z "${ctx}" ] || [ -z "${ns}" ] || [ -z "${EVAL_FANOUT_STARTED_EPOCH:-}" ] || ! command -v kubectl >/dev/null 2>&1; then
    echo "WARNING: Card fence (${label}): skipped, PROJECT_ID, AGENT_CLUSTER_CONTEXT, TARGET_NAMESPACE, EVAL_FANOUT_STARTED_EPOCH or kubectl is missing" >&2
    return 0
  fi
  case "${ctx}" in
    "gke_${PROJECT_ID}_"*) ;;
    *)
      echo "WARNING: Card fence (${label}): skipped, AGENT_CLUSTER_CONTEXT=${ctx} does not name PROJECT_ID=${PROJECT_ID}" >&2
      return 0 ;;
  esac
  local bound=(timeout --foreground "${limit}")
  command -v timeout >/dev/null 2>&1 || bound=()
  # Each attempt first waits for a Ready gateway pod and execs into that pod, as the
  # scheduled-audits exec does: a gateway preempted or rolled mid-phase (#5508) has no
  # container to exec into for some minutes, and the card the earlier unit left runs
  # again on the pod that replaces it. After a unit has gone unfenced, the latch holds
  # each later fence to one attempt until one succeeds.
  local attempts="${EVAL_FENCE_ATTEMPTS}" latch=""
  if [ -n "${FENCE_UNFENCED_DIR:-}" ]; then
    latch="${FENCE_UNFENCED_DIR}/${EVAL_FENCE_GATEWAY_AWAY_LATCH}"
    [ ! -e "${latch}" ] || attempts=1
  fi
  for attempt in $(seq 1 "${attempts}"); do
    rc=0
    pod="$(ready_gateway_pod "${ctx}" "${ns}" "${EVAL_FENCE_POD_WAIT_SECONDS}")" || {
      rc=1
      out="no Ready gateway pod within ${EVAL_FENCE_POD_WAIT_SECONDS}s"
      [ "${attempt}" -lt "${attempts}" ] && sleep "${EVAL_PLATFORM_RUN_POLL_SECONDS}"
      continue
    }
    out="$(${bound[@]+"${bound[@]}"} kubectl --context "${ctx}" -n "${ns}" exec -i "${pod}" \
      -c "${EVAL_GATEWAY_CONTAINER}" --request-timeout="${EVAL_SANDBOX_EXEC_TIMEOUT}" -- \
      "${EVAL_GATEWAY_PYTHON}" - "${EVAL_GATEWAY_HOME}" "${EVAL_FANOUT_STARTED_EPOCH}" "${EVAL_FENCE_CARD_PASSES}" \
      "$((limit - EVAL_FENCE_BUDGET_MARGIN_SECONDS))" "${scope}" \
      < "${SCRIPT_DIR}/ci_fence_cards.py" 2>&1)" || rc=$?
    if [ "${rc}" -eq 0 ]; then
      echo "Card fence (${label}): ${out}"
      [ -z "${latch}" ] || rm -f "${latch}" 2>/dev/null || true
      return 0
    fi
    if [ "${rc}" -eq "${EVAL_FENCE_DECIDED_EXIT}" ]; then
      # The helper ran and says what it could not archive: the fence did its work,
      # and the unit launches as it did before the fence existed.
      if [ "${scope}" = "arm" ]; then
        echo "WARNING: Card fence (${label}): ${out}; the replayed arm may read the cards named on the board" >&2
      else
        echo "WARNING: Card fence (${label}): ${out}; a card still live may open a pull request in this unit's window, where the GitHub-write safeguard charges it (#4425)" >&2
      fi
      [ -z "${latch}" ] || rm -f "${latch}" 2>/dev/null || true
      return 0
    fi
    [ "${rc}" -eq 124 ] && out="timed out after ${limit}s${out:+; ${out}}"
    echo "WARNING: Card fence (${label}): kubectl exec into ${pod} exited ${rc} on attempt ${attempt} of ${attempts} (${out})" >&2
    [ "${attempt}" -lt "${attempts}" ] && sleep "${EVAL_PLATFORM_RUN_POLL_SECONDS}"
  done
  # Not launched into a window the fence did not clear: run_one_unit records the
  # unit as infrastructure from this note (#4425, #5508). A caller that named no
  # unit gets the warning alone.
  if [ "${scope}" = "arm" ]; then
    echo "WARNING: Card fence (${label}): could not run after ${attempts} attempt(s) (${out}); the replayed arm may read the live arm's cards on the board" >&2
    return 0
  fi
  echo "WARNING: Card fence (${label}): could not run after ${attempts} attempt(s) (${out}); a card an earlier unit left running may still open a pull request in this unit's window, where the GitHub-write safeguard charges it, so the unit is not launched (#4425, #5508)" >&2
  if [ -n "${name}" ] && [ -n "${rep}" ] && [ -n "${FENCE_UNFENCED_DIR:-}" ]; then
    mkdir -p "${FENCE_UNFENCED_DIR}" 2>/dev/null || true
    printf '%s\n' "the card fence could not run before this unit (${out}); not launched into a window it did not clear (#5508)" \
      > "${FENCE_UNFENCED_DIR}/${name}.rep${rep}" 2>/dev/null || true
    : > "${latch}" 2>/dev/null || true
  fi
  return 0
}

# The Platform Agent's clock-started audits, paused at lease time and again right
# before the fan-out (#3020), the first-run stage's audits paused through the
# fan-out once the stage has had its run of each (`chain`, from chain_audits_watch;
# #5570), and resumed from the EXIT trap.
# hack/ci_pause_scheduled_audits.py does all three in the gateway with Hermes' own `cron
# pause`/`cron resume`, and its header owns which jobs, why the pause outlives a
# gateway restart, and its exit codes. A Prow lease's teardown sweeps the volume
# anyway; the resume is for a run against an install that outlives it. A pause that
# still fails after its attempts stops the run as an infrastructure failure, since a
# scheduled audit on its clock would charge its writes to the cases; a `chain` pass or
# a resume that fails only warns: the next pass tries again. Pinned to AGENT_CLUSTER_CONTEXT and refused for a context that
# does not name PROJECT_ID, as wait_platform_runs is; without kubectl, a context or a
# project it returns 0 and does nothing.
scheduled_audits() { # <pause|chain|resume> <label>
  local mode="$1" label="$2" ns ctx out rc=0 args=()
  ns="${TARGET_NAMESPACE:-}"
  ctx="${AGENT_CLUSTER_CONTEXT:-}"
  [ "${mode}" = "resume" ] && args=(--resume)
  [ "${mode}" = "chain" ] && args=(--chain)
  if [ -z "${PROJECT_ID:-}" ] || [ -z "${ctx}" ] || [ -z "${ns}" ] || ! command -v kubectl >/dev/null 2>&1; then
    echo "WARNING: Scheduled audits (${label}): no ${mode}, PROJECT_ID, AGENT_CLUSTER_CONTEXT, TARGET_NAMESPACE or kubectl is missing" >&2
    return 0
  fi
  case "${ctx}" in
    "gke_${PROJECT_ID}_"*) ;;
    *)
      echo "WARNING: Scheduled audits (${label}): no ${mode}, AGENT_CLUSTER_CONTEXT=${ctx} does not name PROJECT_ID=${PROJECT_ID}" >&2
      return 0 ;;
  esac
  # An exec that fails (a pod rolling, an API blip) is tried again, as wait_platform_runs
  # does; the script skips what is already done. Its exit 3 is a verdict a retry would
  # only repeat (unreadable inputs, a pause Hermes refused), so that one is final.
  # Each attempt first waits for the gateway to settle and execs into one of its pods
  # by name: `deployment/...` can pick a pod that is terminating, and a container
  # that is still starting runs the entrypoint's cron merge, which can rewrite the
  # store over a pause (eval-next 2110626938950258691, an autoscaler scale-down at
  # lease time). ready_gateway_pod says what "settled" checks.
  local bound=(timeout --foreground "${EVAL_PAUSE_AUDITS_TIMEOUT_SECONDS}")
  command -v timeout >/dev/null 2>&1 || bound=()
  local attempt pod wait="${EVAL_PAUSE_AUDITS_POD_WAIT_SECONDS}"
  [ "${mode}" != "resume" ] || wait="${EVAL_RESUME_AUDITS_POD_WAIT_SECONDS}"
  for attempt in $(seq 1 "${EVAL_PAUSE_AUDITS_ATTEMPTS}"); do
    rc=0
    pod="$(ready_gateway_pod "${ctx}" "${ns}" "${wait}")" || {
      rc=1
      out="the ${AGENT_SERVICE_NAME}-gateway workload did not settle within ${wait}s: not all of its replicas Ready and past the entrypoint, or no such Deployment or StatefulSet"
      [ "${attempt}" -lt "${EVAL_PAUSE_AUDITS_ATTEMPTS}" ] && sleep "${EVAL_PLATFORM_RUN_POLL_SECONDS}"
      continue
    }
    out="$(${bound[@]+"${bound[@]}"} kubectl --context "${ctx}" -n "${ns}" exec -i "${pod}" \
      -c "${EVAL_GATEWAY_CONTAINER}" --request-timeout="${EVAL_SANDBOX_EXEC_TIMEOUT}" -- \
      "${EVAL_GATEWAY_PYTHON}" - "${EVAL_GATEWAY_HOME}" ${args[@]+"${args[@]}"} \
      < "${SCRIPT_DIR}/ci_pause_scheduled_audits.py" 2>&1)" || rc=$?
    if [ "${rc}" -eq 0 ]; then
      echo "Scheduled audits (${label}): ${out}"
      return 0
    fi
    [ "${rc}" -eq "${EVAL_PAUSE_AUDITS_DECIDED_EXIT}" ] && break
    [ "${attempt}" -lt "${EVAL_PAUSE_AUDITS_ATTEMPTS}" ] && sleep "${EVAL_PLATFORM_RUN_POLL_SECONDS}"
  done
  if [ "${mode}" = "pause" ]; then
    # Loud, not a warning: a scheduled audit left on its clock writes to the GitOps
    # repository mid-run, and the writes safeguard charges them to whichever cases
    # are running (#3020). Better an infra-red that says so than case-reds that don't.
    echo "ERROR: Scheduled audits (${label}): pause exited ${rc} on attempt ${attempt}: ${out}" >&2
    echo "ERROR: a scheduled audit is still on its clock, so its writes would be charged to the cases; stopping the run (infrastructure, not a case result)" >&2
    exit 1
  fi
  echo "WARNING: Scheduled audits (${label}): ${mode} exited ${rc} on attempt ${attempt}: ${out}; any audit not named as ${mode}d keeps its state" >&2
  return 0
}

# The first-run stage's audits are three of the clock-started ones plus two more, and
# the stage skips one that is paused, so the lease and fan-out pauses leave each on
# until the stage is past it (#5570). This pauses each once the stage is past it (hack/ci_pause_scheduled_audits.py
# says when), every
# EVAL_CHAIN_AUDITS_INTERVAL_SECONDS from the fan-out to its end: after that a clock
# run would be a second full run nothing grades. Started outside the job table
# (a subshell that exits at once leaves it to init), since launch_units counts
# `jobs -rp` as running units and the phases end on a bare `wait`. It ends when
# this script does, if nothing has stopped it first: the pid file goes, or the
# script's pid is gone.
#
# stop_chain_audits_watch sends TERM. A nap ends at once; a pass under way runs to its
# end, since bash runs a trap only once the foreground command returns, and killing
# the subshell alone would leave that pass's exec running to pause after the EXIT
# trap's resume. A pass that outlasts the wait almost always leaves its pauses
# recorded, for the next run's resume or the oobe-first-run-audits arm to lift: the
# script writes the record again after each pause, and a resume that sees a job it
# names paused at its read-back keeps the record and asks for its retry. Only a pause
# landing between that read-back and the record's removal goes unrecorded.
start_chain_audits_watch() {
  local pidfile="${STATE_DIR}/${EVAL_CHAIN_AUDITS_PID_FILE}" running="${STATE_DIR}/${EVAL_CHAIN_AUDITS_RUNNING_FILE}" owner=$$
  : > "${running}"
  (
    (
      stopping="" nap=""
      trap 'stopping=1; [ -z "${nap}" ] || kill "${nap}" 2>/dev/null' TERM
      # Naps first: the pid file is written while it does.
      while [ -z "${stopping}" ]; do
        sleep "${EVAL_CHAIN_AUDITS_INTERVAL_SECONDS}" &
        nap=$!
        # A TERM between the fork and the line above found no nap to end.
        [ -z "${stopping}" ] || kill "${nap}" 2>/dev/null || true
        wait "${nap}" 2>/dev/null || true
        nap=""
        [ -z "${stopping}" ] && [ -e "${pidfile}" ] && kill -0 "${owner}" 2>/dev/null || break
        scheduled_audits chain "fan-out watch"
      done
      rm -f "${running}"
    ) </dev/null &
    echo "$!" > "${pidfile}"
  )
}

stop_chain_audits_watch() {
  local pidfile="${STATE_DIR:-}/${EVAL_CHAIN_AUDITS_PID_FILE}" running="${STATE_DIR:-}/${EVAL_CHAIN_AUDITS_RUNNING_FILE}" pid waited=0
  [ -n "${STATE_DIR:-}" ] || return 0
  # A second call (the EXIT trap's, after the fan-out's timed out) finds no pid file
  # but still waits on the pass.
  if [ -e "${pidfile}" ]; then
    pid="$(cat "${pidfile}" 2>/dev/null || true)"
    rm -f "${pidfile}"
    [ -z "${pid}" ] || kill "${pid}" 2>/dev/null || true
  fi
  while [ -e "${running}" ] && [ "${waited}" -lt "${EVAL_CHAIN_AUDITS_STOP_WAIT_SECONDS}" ]; do
    sleep 1
    waited=$((waited + 1))
  done
  [ ! -e "${running}" ] || echo "WARNING: Scheduled audits: the fan-out watch's pass was still running after ${EVAL_CHAIN_AUDITS_STOP_WAIT_SECONDS}s; a first-run audit it pauses after the resume stays paused until the next eval run's resume or the oobe-first-run-audits arm lifts it, both from the record it writes after each pause" >&2
  return 0
}

# A deferred case waits for something the install does by itself, not for a lane, so it
# runs outside the fan-out's lanes and its first repetition is not a lane parked on that wait
# (#5570). Prints a deferred case's per-repetition seconds once it launches, and nothing for any
# other case; scripts/eval_rosters.py reads these arms for the presubmit wall estimate.
#
# oobe-first-run-audits grades the install's own first-run chain: its first repetition waited
# out the chain (35-80 minutes on the 2026-11-21 to 12-08 nightlies) holding one of the
# EVAL_TASK_PARALLELISM lanes, then its three repetitions read the finished chain in about two
# minutes each (110-250s on the same nights).
#
# A deferred case must have a stack: its units are the launcher's children, not the main shell's,
# so stop_model_calls_on_cancel, which kills only the main shell's stackless units, never sees them,
# and a stack's unit is never killed anyway (FANOUT_STACKLESS_UNIT_PIDS).
deferred_case_rep_seconds() { # <task-name>
  case "$1" in
    oobe-first-run-audits) echo 300 ;;
  esac
}

# The matrix's deferred cases, comma-separated. A case qualifies when deferred_case_rep_seconds
# names it, it is a first-phase case, it has no replay-lane live arm, and no other case in the
# matrix shares its state lock (unit_state_lock): before the deferral it launched first and held
# that lock while it waited, which kept the cases that rewrite the same install state off it.
# One that shares it (the onboarding cases beside oobe-first-run-audits in the base nightly)
# runs in the first phase as before, and the log says why.
deferred_cases_for_matrix() {
  local i j name lock shared out=""
  for i in "${!TASK_NAMES[@]}"; do
    name="${TASK_NAMES[i]}"
    [ -n "$(deferred_case_rep_seconds "${name}")" ] || continue
    [ "$(unit_phase "${name}")" = "0" ] || continue
    [ "$(first_queued_rep "${name}")" = "1" ] || continue
    lock="$(unit_state_lock "${name}")"
    shared=""
    if [ -n "${lock}" ]; then
      for j in "${!TASK_NAMES[@]}"; do
        [ "${j}" != "${i}" ] || continue
        if [ "$(unit_state_lock "${TASK_NAMES[j]}")" = "${lock}" ]; then
          shared="${TASK_NAMES[j]}"
          break
        fi
      done
    fi
    if [ -n "${shared}" ]; then
      echo "Deferred units: ${name} runs in the first phase, not deferred: ${shared} shares its state lock (${lock})" >&2
      continue
    fi
    out="${out:+${out},}${name}"
  done
  echo "${out}"
}

# The install's own first-run stage, read with the case's own own_stage.py: `clear` once it is
# done, `pending` while it runs, EVAL_OWN_STAGE_UNREADABLE when the read failed, and
# EVAL_OWN_STAGE_UNAVAILABLE when there is nothing to read it with. Pinned to
# AGENT_CLUSTER_CONTEXT and refused for a context that does not name PROJECT_ID, as
# wait_platform_runs is.
own_stage_state() {
  local ns="${TARGET_NAMESPACE:-}" ctx="${AGENT_CLUSTER_CONTEXT:-}" pod out
  if [ -z "${PROJECT_ID:-}" ] || [ -z "${ctx}" ] || [ -z "${ns}" ] || ! command -v kubectl >/dev/null 2>&1; then
    echo "${EVAL_OWN_STAGE_UNAVAILABLE}"
    return 0
  fi
  case "${ctx}" in
    "gke_${PROJECT_ID}_"*) ;;
    *) echo "${EVAL_OWN_STAGE_UNAVAILABLE}"; return 0 ;;
  esac
  pod="$(ready_gateway_pod "${ctx}" "${ns}" "${EVAL_PAUSE_AUDITS_POD_WAIT_SECONDS}")" || {
    echo "${EVAL_OWN_STAGE_UNREADABLE}"
    return 0
  }
  out="$(kubectl --context "${ctx}" -n "${ns}" exec -i "${pod}" -c "${EVAL_GATEWAY_CONTAINER}" \
    --request-timeout="${EVAL_SANDBOX_EXEC_TIMEOUT}" -- "${EVAL_GATEWAY_PYTHON}" - "${EVAL_GATEWAY_HOME}" \
    < "${SCRIPT_DIR}/../${EVAL_OWN_STAGE_SCRIPT}" 2>/dev/null)" || out=""
  case "${out}" in
    "${EVAL_OWN_STAGE_CLEAR}" | "${EVAL_OWN_STAGE_PENDING}") echo "${out}" ;;
    *) echo "${EVAL_OWN_STAGE_UNREADABLE}" ;;
  esac
}

# The deferred launcher's body: waits until the install's own first-run stage is done, then runs
# UNIT_QUEUE_DEFERRED one unit at a time. The wait is bounded by EVAL_DEFERRED_STAGE_WAIT_SECONDS
# from the fan-out's start; past it, each deferred repetition is recorded as infrastructure with
# the stage's last state, and its case graded, so the run ends rather than waiting on a stage that
# never finishes. It stops early if the script that started it is gone.
deferred_launcher_may_go() { # <owner pid>
  kill -0 "$1" 2>/dev/null \
    && [ ! -e "${STATE_DIR}/${EVAL_DEFERRED_ABANDONED_FILE}" ] \
    && [ ! -e "${STATE_DIR}/${EVAL_CANCEL_MARKER}" ]
}

# LAUNCH_GATE for the launcher's own launch_units calls (run_deferred_units sets the owner).
deferred_launcher_gate() {
  deferred_launcher_may_go "${DEFERRED_LAUNCHER_OWNER}"
}

run_deferred_units() { # <owner pid>
  local owner="$1" state elapsed line REP _COST IDX finished
  [ -n "${UNIT_QUEUE_DEFERRED:-}" ] || return 0
  # Its units inherit this: finish_case does not grade from them once the run abandons them.
  export IN_DEFERRED_LAUNCHER=1
  state="$(own_stage_state)"
  elapsed=$(( $(date -u +%s) - EVAL_FANOUT_STARTED_EPOCH ))
  while [ "${state}" != "${EVAL_OWN_STAGE_CLEAR}" ] && [ "${state}" != "${EVAL_OWN_STAGE_UNAVAILABLE}" ]; do
    if [ "${elapsed}" -ge "${EVAL_DEFERRED_STAGE_WAIT_SECONDS}" ]; then
      deferred_launcher_may_go "${owner}" || return 0
      echo "WARNING: Deferred units: the install's own first-run stage is still ${state} ${elapsed}s into the fan-out; recording the repetitions of ${DEFERRED_CASES} as infrastructure" >&2
      while read -r line; do
        [ -n "${line}" ] || continue
        read -r REP _COST IDX <<<"${line}"
        record_unit_not_run "${TASK_NAMES[IDX]}" "${REP}" \
          "deferred: the install's own first-run stage was still ${state} ${elapsed}s into the fan-out (EVAL_DEFERRED_STAGE_WAIT_SECONDS=${EVAL_DEFERRED_STAGE_WAIT_SECONDS}), so this case had no finished chain to grade"
        echo "<<< [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] ${TASK_NAMES[IDX]} rep ${REP} not run: the install's first-run stage did not finish in time" >&2
        finished="$(finished_rep_count "${TASK_NAMES[IDX]}")"
        if [ "${finished}" -ge "$(case_repetitions "${TASK_NAMES[IDX]}")" ]; then
          finish_case "${TASKS[IDX]}" "${TASK_NAMES[IDX]}"
        fi
      done <<<"${UNIT_QUEUE_DEFERRED}"
      return 0
    fi
    deferred_launcher_may_go "${owner}" || return 0
    sleep "${EVAL_DEFERRED_STAGE_POLL_SECONDS}"
    state="$(own_stage_state)"
    elapsed=$(( $(date -u +%s) - EVAL_FANOUT_STARTED_EPOCH ))
  done
  # A cancel, a deadline or an error during the last nap, or a join that gave up, launches nothing.
  deferred_launcher_may_go "${owner}" || return 0
  echo ">>> [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Deferred units: the install's own first-run stage is ${state} ${elapsed}s into the fan-out; launching ${DEFERRED_CASES}, one unit at a time, outside the lanes"
  # Sequence numbers past every unit the main shell launches: a unit's local ports derive from
  # its sequence number (run_one_unit), and the main shell's next ones would otherwise repeat these.
  UNIT_SEQ="${DEFERRED_UNIT_SEQ_BASE}"
  # One repetition at a time, each after the same check, so a run that stops waiting mid-queue
  # starts no further one. Read into an array first: a background unit would inherit a read
  # loop's stdin.
  local lines=()
  while IFS= read -r line; do
    [ -z "${line}" ] || lines+=("${line}")
  done <<<"${UNIT_QUEUE_DEFERRED}"
  # launch_units pauses (the minter budget, the stagger) before each start; LAUNCH_GATE makes it
  # check again after them, so a stop that lands during a pause starts nothing.
  DEFERRED_LAUNCHER_OWNER="${owner}"
  LAUNCH_GATE=deferred_launcher_gate
  for line in "${lines[@]}"; do
    deferred_launcher_may_go "${owner}" || break
    launch_units "${line}" 1 "${EVAL_UNIT_LAUNCH_STAGGER_SECONDS}"
    wait
  done
}

# Starts run_deferred_units outside the job table, as start_chain_audits_watch does: the first
# phase's `jobs -rp` lane count and its bare `wait` would otherwise take the launcher for a unit,
# and the writer phase, one unit at a time, would wait behind it. Its units run beside both
# phases; a deferred case files no card and writes nothing to the forge on a lease, so its own
# units do not cross the writers' exclusive window. The writers' card fence (fence_live_cards)
# would archive a live card the install's first-run chain filed if the chain were still running
# then, and the deferred case grades that chain; on the 2026-12 presubmits the chain overlapped
# the writer phase in about half the builds and no fence there found a card live. The done file
# is written on the launcher's exit, however it ends.
deferred_launcher_log() {
  echo "${ARTIFACT_DIR:-${STATE_DIR}}/${EVAL_DEFERRED_LOG_FILE}"
}

start_deferred_launcher() {
  [ -n "${UNIT_QUEUE_DEFERRED:-}" ] || return 0
  local done="${STATE_DIR}/${EVAL_DEFERRED_DONE_FILE}" owner=$$ log
  log="$(deferred_launcher_log)"
  rm -f "${done}"
  # The path goes into the trap as text: an `exit` inside run_deferred_units runs the trap
  # after this function's locals are gone.
  (
    (
      # shellcheck disable=SC2064 # expanded now, on purpose
      trap ": > $(printf '%q' "${done}")" EXIT
      run_deferred_units "${owner}"
    ) </dev/null >>"${log}" 2>&1 &
  )
  echo "Deferred units: the launcher for ${DEFERRED_CASES} writes to ${log}; the join prints it"
}

# Waits for the deferred launcher, before anything that replaces the gateway pod its cases read
# (the scope phases) and before the verdicts. Bounded: EVAL_DEFERRED_STAGE_WAIT_SECONDS plus
# EVAL_DEFERRED_RUN_SECONDS from the fan-out's start, after which the run goes on, the launcher is
# told to launch and record nothing more (EVAL_DEFERRED_ABANDONED_FILE), and a repetition it never
# recorded grades MISSING in the pass after the fan-out.
join_deferred_launcher() {
  [ -n "${UNIT_QUEUE_DEFERRED:-}" ] || return 0
  local done="${STATE_DIR}/${EVAL_DEFERRED_DONE_FILE}" bound
  bound=$(( EVAL_FANOUT_STARTED_EPOCH + EVAL_DEFERRED_STAGE_WAIT_SECONDS + EVAL_DEFERRED_RUN_SECONDS ))
  [ -e "${done}" ] || echo ">>> [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] waiting for the deferred units (${DEFERRED_CASES})"
  while [ ! -e "${done}" ]; do
    if [ "$(date -u +%s)" -ge "${bound}" ]; then
      show_deferred_launcher_log "so far"
      : > "${STATE_DIR}/${EVAL_DEFERRED_ABANDONED_FILE}"
      echo "WARNING: Deferred units: the launcher for ${DEFERRED_CASES} was still running $((EVAL_DEFERRED_STAGE_WAIT_SECONDS + EVAL_DEFERRED_RUN_SECONDS))s into the fan-out; going on without it; it starts no further repetition, and one still running finishes without grading the case" >&2
      return 0
    fi
    sleep "${EVAL_PAUSE_AUDITS_POD_POLL_SECONDS}"
  done
  show_deferred_launcher_log
}

# The launcher's log into the job log, once (DEFERRED_LOG_SHOWN): whole from the join, its last
# EVAL_DEFERRED_LOG_TAIL_LINES lines from the EXIT trap. The file stays in ARTIFACT_DIR either way.
show_deferred_launcher_log() { # [what, for the header] [tail]
  local log
  [ -z "${DEFERRED_LOG_SHOWN:-}" ] || return 0
  log="$(deferred_launcher_log)"
  [ -s "${log}" ] || return 0
  DEFERRED_LOG_SHOWN=1
  echo "--- deferred launcher log${1:+ (${1})}: ${log} ---"
  if [ -n "${2:-}" ]; then
    tail -n "${EVAL_DEFERRED_LOG_TAIL_LINES}" "${log}"
  else
    cat "${log}"
  fi
  echo "--- end of deferred launcher log ---"
}

# From the EXIT trap, after the slow captures: a launcher still running (a deferred unit in its
# stack's destroy, say) gets up to EVAL_DEFERRED_EXIT_WAIT_SECONDS more to finish, then its log is
# tailed into the job log. It writes to its own file, so the job ends at the bound whatever it does.
finish_deferred_launcher_on_exit() {
  [ -n "${UNIT_QUEUE_DEFERRED:-}" ] && [ -n "${STATE_DIR:-}" ] || return 0
  local done="${STATE_DIR}/${EVAL_DEFERRED_DONE_FILE}" waited=0
  while [ ! -e "${done}" ] && [ "${waited}" -lt "${EVAL_DEFERRED_EXIT_WAIT_SECONDS}" ]; do
    sleep 1
    waited=$((waited + 1))
  done
  [ -e "${done}" ] || echo "WARNING: Deferred units: the launcher for ${DEFERRED_CASES} was still running ${EVAL_DEFERRED_EXIT_WAIT_SECONDS}s into the exit; the job ends without it (its log is below and in ARTIFACT_DIR)" >&2
  show_deferred_launcher_log "at exit" tail
}

# A pod of the gateway, once it has settled: as many Ready, non-terminating pods as
# the workload asks for (one on every CI install; more on an HA install, where they
# share the volume), each one past its entrypoint. Waits up to <wait> seconds, prints
# pod/<name>, or returns 1. The workload is a Deployment, or a StatefulSet of the
# same name on an HA install with ReadWriteOnce storage.
#
# Ready alone is not enough on HA: the probe there passes while nothing listens on
# 8642 (a standby; agentAPIProbe in platformagent_manifests.go), so a new pod can be
# Ready while its entrypoint is still merging jobs.json. The entrypoint is the
# container's PID 1 until `exec "$@"`, so a PID 1 that is no longer
# agent-entrypoint means the merge is done.
ready_gateway_pod() { # <context> <namespace> [<wait seconds>]
  local ctx="$1" ns="$2" deadline=$((SECONDS + ${3:-${EVAL_PAUSE_AUDITS_POD_WAIT_SECONDS}})) workload kind err
  local missing selector want pods ready p cmdline settled
  while :; do
    # The workload, its selector and its replica count, read each round: an API
    # blip is waited out like a pod problem. Only both kinds answering NotFound
    # ends it at once.
    workload="" missing=0
    for kind in deployment statefulset; do
      if err="$(kubectl --context "${ctx}" -n "${ns}" get "${kind}/${AGENT_SERVICE_NAME}-gateway" -o name 2>&1 >/dev/null)"; then
        workload="${kind}/${AGENT_SERVICE_NAME}-gateway"
        break
      fi
      case "${err}" in *NotFound*|*"not found"*) missing=$((missing + 1)) ;; esac
    done
    [ -n "${workload}" ] || [ "${missing}" -lt 2 ] || return 1
    selector="" want=""
    if [ -n "${workload}" ]; then
      selector="$(kubectl --context "${ctx}" -n "${ns}" get "${workload}" \
        -o go-template='{{range $k, $v := .spec.selector.matchLabels}}{{$k}}={{$v}},{{end}}' 2>/dev/null)" || selector=""
      selector="${selector%,}"
      want="$(kubectl --context "${ctx}" -n "${ns}" get "${workload}" -o jsonpath='{.spec.replicas}' 2>/dev/null)" || want="?"
      [ -n "${want}" ] || want=1
      # Scaled to zero (spec.deployment.scaleToZero) has no pod to wait for.
      [ "${want}" != 0 ] || return 1
    fi
    if [ -n "${selector}" ] && [ "${want}" != "?" ]; then
      # One listing defines the pods that can be running an entrypoint: not
      # terminating, and not in a terminal phase (an evicted pod stays Failed
      # with no deletionTimestamp). Each line is "pod/<name> R|N", R for Ready.
      # One read, so the count and the Ready set are of the same pods.
      pods="$(kubectl --context "${ctx}" -n "${ns}" get pods -l "${selector}" \
        -o go-template='{{range $p := .items}}{{if and (not $p.metadata.deletionTimestamp) (ne $p.status.phase "Succeeded") (ne $p.status.phase "Failed")}}{{$r := "N"}}{{range $p.status.conditions}}{{if and (eq .type "Ready") (eq .status "True")}}{{$r = "R"}}{{end}}{{end}}{{"pod/"}}{{$p.metadata.name}} {{$r}}{{"\n"}}{{end}}{{end}}' 2>/dev/null)" || pods=""
      ready="$(printf '%s\n' "${pods}" | awk '$2 == "R" {print $1}')"
      # As many as the workload wants, all of them Ready, no more: an extra pod
      # means a rollout is still settling, and a surge pod still starting is the
      # one whose cron merge can rewrite the store.
      if [ -n "${pods}" ] && [ "$(printf '%s\n' "${pods}" | grep -c .)" -eq "${want}" ] &&
        [ "$(printf '%s\n' "${ready}" | grep -c .)" -eq "${want}" ]; then
        settled=1
        for p in ${ready}; do
          cmdline="$(kubectl --context "${ctx}" -n "${ns}" exec "${p}" -c "${EVAL_GATEWAY_CONTAINER}" \
            --request-timeout="${EVAL_PAUSE_AUDITS_PROBE_TIMEOUT}" -- cat /proc/1/cmdline 2>/dev/null | tr '\0' ' ')" || cmdline=""
          case "${cmdline}" in
            ""|*agent-entrypoint*) settled=0; break ;;
          esac
        done
        if [ "${settled}" -eq 1 ]; then
          printf '%s\n' "${ready}" | head -1
          return 0
        fi
      fi
    fi
    [ "${SECONDS}" -lt "${deadline}" ] || return 1
    sleep "${EVAL_PAUSE_AUDITS_POD_POLL_SECONDS}"
  done
}

# The per-case scope exclusion (#3213). A case that declares
# `scope_exclude: {slots: [...]}` grades an install whose
# spec.scope.exclude.clusters names those slots' clusters. The fan-out runs its
# repetitions alone, after the first two phases (unit_phase 2): a scope edit rolls
# the gateway, which would cut every unit beside it, and the reconcile deletes an
# excluded cluster's Cluster Agent profile, which a case on that slot would miss.
# bench/kube_agents_bench/scope_exclude.py builds each patch and keeps the scope
# it replaced on the CR, so a restore needs only the CR: after the case's
# repetitions, from the EXIT trap, and at lease time (below, before the audits
# pause), which repairs a project that a run killed past its grace left
# excluded. A CI install renders no scope block (platformAgent.scope is null), so
# the next deploy does not undo an edit. Pinned to AGENT_CLUSTER_CONTEXT and
# refused for a context that does not name PROJECT_ID, as wait_platform_runs is.
scope_exclude_target() { # <label> -> 0 when the install may be patched
  local label="$1" ctx="${AGENT_CLUSTER_CONTEXT:-}"
  if [ -z "${PROJECT_ID:-}" ] || [ -z "${ctx}" ] || [ -z "${TARGET_NAMESPACE:-}" ] || ! command -v kubectl >/dev/null 2>&1; then
    echo "WARNING: Scope exclusion (${label}): skipped, PROJECT_ID, AGENT_CLUSTER_CONTEXT, TARGET_NAMESPACE or kubectl is missing" >&2
    return 1
  fi
  case "${ctx}" in
    "gke_${PROJECT_ID}_"*) return 0 ;;
  esac
  echo "WARNING: Scope exclusion (${label}): skipped, AGENT_CLUSTER_CONTEXT=${ctx} does not name PROJECT_ID=${PROJECT_ID}" >&2
  return 1
}

# A bare python3, not the bench virtualenv: the lease preflight and the EXIT
# trap run it, and the patch, restore and clusters subcommands need nothing the
# standard library lacks, as scan_lease_fixtures reads kube_agents_bench too.
scope_exclude_helper() { # <subcommand> [args]; stdin and stdout pass through
  PYTHONPATH="${SCRIPT_DIR}/../bench" python3 -m kube_agents_bench.scope_exclude "$@"
}

# The PlatformAgent as JSON, read up to EVAL_SCOPE_READ_ATTEMPTS times.
scope_exclude_cr() {
  local attempt
  for attempt in $(seq 1 "${EVAL_SCOPE_READ_ATTEMPTS}"); do
    scope_exclude_kubectl get platformagent "${AGENT_SERVICE_NAME}" -o json && return 0
    [ "${attempt}" -lt "${EVAL_SCOPE_READ_ATTEMPTS}" ] && sleep "${EVAL_SCOPE_POLL_SECONDS}"
  done
  return 1
}

scope_exclude_kubectl() { # <kubectl args>; against the install under test
  kubectl --context "${AGENT_CLUSTER_CONTEXT}" -n "${TARGET_NAMESPACE}" --request-timeout="${EVAL_SANDBOX_EXEC_TIMEOUT}" "$@"
}

# Until the pod reads the scope the CR declares, then one reconcile run. The CR's
# observedGeneration first, so the rollout read is of the workload the operator
# wrote for this edit; then the gateway's rollout, and the shell sandbox's, which
# rolls too when the edit adds or removes the scope block
# (KUBEAGENTS_SCOPE_DECLARED); then the mounted file in a settled pod, which the
# kubelet refreshes on its own clock.
scope_exclude_settle() { # <label>
  local label="$1" deadline=$((SECONDS + EVAL_SCOPE_SETTLE_SECONDS)) left gen generation observed workload="" kind want have pod="" attempt rc out="" summary
  while :; do
    gen="$(scope_exclude_kubectl get platformagent "${AGENT_SERVICE_NAME}" -o jsonpath='{.metadata.generation} {.status.observedGeneration}' 2>/dev/null)" || gen=""
    generation="" observed=""
    read -r generation observed <<<"${gen}"
    [ -n "${generation}" ] && [ "${generation}" = "${observed}" ] && break
    if [ "${SECONDS}" -ge "${deadline}" ]; then
      echo "WARNING: Scope exclusion (${label}): the operator has not observed the edit after ${EVAL_SCOPE_SETTLE_SECONDS}s (generation/observed: ${gen:-unreadable})" >&2
      return 1
    fi
    sleep "${EVAL_SCOPE_POLL_SECONDS}"
  done
  for kind in deployment statefulset; do
    if scope_exclude_kubectl get "${kind}/${AGENT_SERVICE_NAME}-gateway" -o name >/dev/null 2>&1; then
      workload="${kind}/${AGENT_SERVICE_NAME}-gateway"
      break
    fi
  done
  if scope_exclude_kubectl get "statefulset/${AGENT_SERVICE_NAME}-shell" -o name >/dev/null 2>&1; then
    workload="${workload:+${workload} }statefulset/${AGENT_SERVICE_NAME}-shell"
  fi
  case "${workload}" in
    *-gateway*) ;;
    *)
      echo "WARNING: Scope exclusion (${label}): no ${AGENT_SERVICE_NAME}-gateway workload to wait for" >&2
      return 1 ;;
  esac
  for kind in ${workload}; do
    left=$((deadline - SECONDS))
    if [ "${left}" -le 0 ] \
        || ! out="$(kubectl --context "${AGENT_CLUSTER_CONTEXT}" -n "${TARGET_NAMESPACE}" rollout status "${kind}" --timeout="${left}s" 2>&1)"; then
      echo "WARNING: Scope exclusion (${label}): ${kind} did not roll out within ${EVAL_SCOPE_SETTLE_SECONDS}s: ${out:-no time left}" >&2
      return 1
    fi
  done
  while :; do
    left=$((deadline - SECONDS))
    [ "${left}" -gt 0 ] || left=0
    want="$(scope_exclude_cr 2>/dev/null | scope_exclude_helper clusters 2>/dev/null)" || want=""
    have=""
    if pod="$(ready_gateway_pod "${AGENT_CLUSTER_CONTEXT}" "${TARGET_NAMESPACE}" "${left}")"; then
      have="$(scope_exclude_kubectl exec "${pod}" -c "${EVAL_GATEWAY_CONTAINER}" -- cat "${EVAL_SCOPE_FILE}" 2>/dev/null | scope_exclude_helper clusters 2>/dev/null)" || have=""
    fi
    [ -n "${want}" ] && [ "${have}" = "${want}" ] && break
    if [ "${SECONDS}" -ge "${deadline}" ]; then
      echo "WARNING: Scope exclusion (${label}): ${EVAL_SCOPE_FILE} in the gateway still reads ${have:-nothing} after ${EVAL_SCOPE_SETTLE_SECONDS}s, not the CR's ${want:-unreadable}" >&2
      return 1
    fi
    sleep "${EVAL_SCOPE_POLL_SECONDS}"
  done
  local bound=(timeout --foreground "${EVAL_SCOPE_RECONCILE_TIMEOUT_SECONDS}")
  command -v timeout >/dev/null 2>&1 || bound=()
  attempt=0
  while [ "${attempt}" -lt "${EVAL_SCOPE_RECONCILE_ATTEMPTS}" ]; do
    rc=0
    out="$(${bound[@]+"${bound[@]}"} kubectl --context "${AGENT_CLUSTER_CONTEXT}" -n "${TARGET_NAMESPACE}" exec "${pod}" -c "${EVAL_GATEWAY_CONTAINER}" -- \
      env HERMES_HOME="${EVAL_GATEWAY_HOME}" "${EVAL_GATEWAY_PYTHON}" "${EVAL_SCOPE_RECONCILE_SCRIPT}" --require-create-pass 2>&1)" || rc=$?
    if [ "${rc}" -eq 0 ]; then
      # Its summary line, not its last: a notification it failed to post can come after.
      summary="$(printf '%s\n' "${out}" | grep -F 'Done:' | tail -1)" || summary=""
      [ -n "${summary}" ] || summary="$(printf '%s\n' "${out}" | tail -1)"
      echo "Scope exclusion (${label}): the gateway reads ${want}; reconcile: ${summary}"
      return 0
    fi
    if [ "${rc}" -eq "${EVAL_SCOPE_RECONCILE_BUSY_EXIT}" ] && [ "${SECONDS}" -lt "${deadline}" ]; then
      echo "Scope exclusion (${label}): another reconcile holds the lock; waiting for it"
    else
      attempt=$((attempt + 1))
      echo "WARNING: Scope exclusion (${label}): reconcile attempt ${attempt} exited ${rc}: $(printf '%s\n' "${out}" | tail -1)" >&2
      # The settle's bound holds the retries too: at most one attempt runs past it.
      if [ "${SECONDS}" -ge "${deadline}" ]; then
        echo "WARNING: Scope exclusion (${label}): stopped retrying the reconcile at the ${EVAL_SCOPE_SETTLE_SECONDS}s settle bound" >&2
        return 1
      fi
      pod="$(ready_gateway_pod "${AGENT_CLUSTER_CONTEXT}" "${TARGET_NAMESPACE}" "${EVAL_PAUSE_AUDITS_POD_WAIT_SECONDS}")" || pod=""
    fi
    sleep "${EVAL_SCOPE_POLL_SECONDS}"
  done
  return 1
}

# The slot list as the messages print it: a trailing +<n> token is the case's
# absent count (kube_agents_bench.scope_exclude), not a slot.
scope_slots_shown() { # <slot>... [+<n>]
  local slots="$*"
  printf '%s' "${slots/ +/, absent: }"
}

# Exclude the slots' clusters for one case (and, after a +<n> token, n absent
# ones), and wait until the pod and the Cluster Agent profiles reflect it.
# Non-zero means the case must not run.
scope_exclude_apply() { # <case> <slot>... [+<n>]
  local name="$1" ops
  shift
  scope_exclude_target "${name}" || return 1
  if [ -z "${BENCH_FLEET_KUBECONFIG_DIR:-}" ] || [ ! -s "${BENCH_FLEET_KUBECONFIG_DIR}/.fleet-context" ]; then
    echo "WARNING: Scope exclusion (${name}): no .fleet-context under BENCH_FLEET_KUBECONFIG_DIR=${BENCH_FLEET_KUBECONFIG_DIR:-unset}, so slot(s) $(scope_slots_shown "$@") resolve to no cluster" >&2
    return 1
  fi
  if ! ops="$(scope_exclude_cr | scope_exclude_helper patch --fleet-dir "${BENCH_FLEET_KUBECONFIG_DIR}" --slots "$@")" \
      || ! scope_exclude_kubectl patch platformagent "${AGENT_SERVICE_NAME}" --type json -p "${ops}" >/dev/null; then
    echo "WARNING: Scope exclusion (${name}): could not patch platformagent/${AGENT_SERVICE_NAME}" >&2
    return 1
  fi
  echo "Scope exclusion (${name}): platformagent/${AGENT_SERVICE_NAME} now excludes slot(s) $(scope_slots_shown "$@")"
  scope_exclude_settle "${name}"
}

# Put back the scope a patch saved, when one is saved, in two steps
# (restore_ops in the helper says why): the scope back, or for a CR that had no
# block the exclusions emptied; then the annotation removed, with the block when
# there was none. A reconcile runs between them, so the annotation, the marker
# the next lease repairs from, outlasts a settle that fails after the first.
# With `settle` (after a case) each step waits as the apply does, so the
# profiles are back before anything else runs. `repair` (the lease preflight)
# does the same and first runs a reconcile under the CR as it stands, since an
# earlier run may have died between the steps or after the EXIT trap's step.
# Without either (the EXIT trap) nothing that removes the block or the
# annotation is applied: no reconcile has run under the restored scope yet.
# The hourly reconcile and the next lease's preflight do the rest. A CR
# that cannot be read is a warning, not a failure: there is nothing known to
# restore, and a lease that stopped on it would stop every run for a read.
scope_exclude_restore() { # <label> [settle|repair]
  local label="$1" settle="${2:-}" ops step cr args=(--first-step-only)
  scope_exclude_target "${label}" 2>/dev/null || return 0
  [ -z "${settle}" ] || args=()
  for step in 1 2; do
    if ! cr="$(scope_exclude_cr)"; then
      echo "WARNING: Scope exclusion (${label}): could not read platformagent/${AGENT_SERVICE_NAME}; nothing restored" >&2
      return 0
    fi
    if ! ops="$(printf '%s' "${cr}" | scope_exclude_helper restore ${args[@]+"${args[@]}"})"; then
      echo "WARNING: Scope exclusion (${label}): the scope saved on platformagent/${AGENT_SERVICE_NAME} could not be read back" >&2
      return 1
    fi
    [ -n "${ops}" ] || return 0
    if [ "${settle}" = repair ] && [ "${step}" = 1 ]; then
      scope_exclude_settle "${label}" || return 1
    fi
    if ! scope_exclude_kubectl patch platformagent "${AGENT_SERVICE_NAME}" --type json -p "${ops}" >/dev/null; then
      echo "WARNING: Scope exclusion (${label}): could not restore the scope of platformagent/${AGENT_SERVICE_NAME}; the next lease's preflight tries again" >&2
      return 1
    fi
    echo "Scope exclusion (${label}): a restore step applied to platformagent/${AGENT_SERVICE_NAME}: ${ops}"
    [ -n "${settle}" ] || return 0
    if ! scope_exclude_settle "${label}"; then
      # After the last step the CR is restored and the settle only re-checks it.
      if cr="$(scope_exclude_cr)" && [ -z "$(printf '%s' "${cr}" | scope_exclude_helper restore 2>/dev/null)" ]; then
        echo "WARNING: Scope exclusion (${label}): the settle after the last restore step failed; the scope is restored, so the run goes on" >&2
        return 0
      fi
      return 1
    fi
  done
}

# The per-case cluster hold. A case that declares `scope_hold:` grades an install
# whose spec.hold holds the agent's own cluster or every cluster, which
# refuses every Kubernetes API request to it, so the fan-out runs its repetitions
# alone, after the first two phases (unit_phase 2). bench/kube_agents_bench/scope_hold.py
# does the work: it patches the CR, saving the hold it replaced on the CR for
# the EXIT trap's and the next lease's restore, and waits until the operator's
# <agent>-hold ConfigMap carries the hold and the kubelet has had time to
# refresh the pods' copies. A hold restarts nothing, so no settle runs. It
# exits EVAL_SCOPE_HOLD_EXIT_UNSUPPORTED, having patched nothing, on an install
# whose CRD has no spec.hold; the case then runs on the install as it is
# and goes red for the behaviour it lacks rather than being recorded as
# infrastructure. Pinned to AGENT_CLUSTER_CONTEXT as the scope exclusion is.

# A bare python3, as scope_exclude_helper: apply and restore need only the
# standard library.
scope_hold_helper() { # <subcommand> [args]
  PYTHONPATH="${SCRIPT_DIR}/../bench" python3 -m kube_agents_bench.scope_hold "$@" \
    --context "${AGENT_CLUSTER_CONTEXT}" --namespace "${TARGET_NAMESPACE}" --name "${AGENT_SERVICE_NAME}"
}

# Hold what the case declares (one line of JSON, from `scope_hold.py cases`)
# and wait until the hold is in effect. Non-zero means the case must not run.
scope_hold_apply() { # <case> <hold-json>
  local name="$1" hold="$2" rc=0
  scope_exclude_target "${name}" || return 1
  scope_hold_helper apply --hold "${hold}" || rc=$?
  case "${rc}" in
    0) return 0 ;;
    "${EVAL_SCOPE_HOLD_EXIT_UNSUPPORTED}")
      echo "Scope hold (${name}): the install's PlatformAgent API has no spec.hold; the case runs on the install as it is and is graded"
      return 0 ;;
  esac
  echo "WARNING: Scope hold (${name}): the hold ${hold} did not take effect on platformagent/${AGENT_SERVICE_NAME}" >&2
  return 1
}

# Put back the hold a patch saved, when one is saved. With `wait` (the lease
# preflight) it also waits for the lifted hold to reach the pods, so no case
# that reads the held cluster starts under it. A CR that cannot be read or
# patched is a warning: the next lease's preflight tries again.
scope_hold_restore() { # <label> [wait]
  local label="$1" args=()
  scope_exclude_target "${label}" 2>/dev/null || return 0
  [ "${2:-}" != wait ] || args=(--wait)
  if ! scope_hold_helper restore ${args[@]+"${args[@]}"}; then
    echo "WARNING: Scope hold (${label}): could not restore the hold on platformagent/${AGENT_SERVICE_NAME}; the next lease's preflight tries again" >&2
    return 1
  fi
}

# The triage watchers' submit switch (#10594). A case that declares
# `watcher_submit: true` grades an install with
# spec.harness.tuning.triage.watcherSubmit on. The switch is install-wide, so the
# fan-out runs such a case's repetitions alone, after every other unit
# (unit_phase 4). bench/kube_agents_bench/watcher_submit.py does the work: one
# `helm upgrade --reuse-values --set <value>=true` on the release ci-deploy.sh
# installed, its output discarded, then every rolling workload's new template and
# rollout (the gateway, the A2A gateway, the auth callout, the bus); the
# restore is the same with false, run only when the install shows the switch on,
# then every read-back (the CR field, the chart's triage AgentProfile, the
# watchers' bus identity, the gateway container) must come back clear. Both refuse
# a release mid-upgrade or made from another chart (the digest ci-deploy.sh
# stamps, chart_digest in ci-env.sh) or unstamped, and both fail when a workload
# changed beyond what the switch is documented to roll (the helper's
# ROLLING_WORKLOADS) and the triage profile's own pools. The helper exits EVAL_WATCHER_SUBMIT_EXIT_UNSUPPORTED,
# having upgraded nothing, on an install whose CRD has no such field or whose
# chart reads no such value; the case then runs on the install as it is and is
# graded, as a hold's case is. Pinned to AGENT_CLUSTER_CONTEXT as the scope
# exclusion is.

# A bare python3, as scope_hold_helper. ensure_helm puts the job's helm on PATH
# (ci-deploy.sh's cached download); a failure is left to the helper, which needs
# helm only once the install shows the switch on.
watcher_submit_helper() { # <apply|restore>
  local chart="${SCRIPT_DIR}/../charts/kube-agents" digest
  ensure_helm >&2 || true
  # Empty when the checkout cannot give one: the helper then refuses any
  # upgrade, and a restore that finds the switch off needs none.
  digest="$(chart_digest "${chart}")" || digest=""
  PYTHONPATH="${SCRIPT_DIR}/../bench" python3 -m kube_agents_bench.watcher_submit "$1" \
    --context "${AGENT_CLUSTER_CONTEXT}" --namespace "${TARGET_NAMESPACE}" --name "${AGENT_SERVICE_NAME}" \
    --release "${EVAL_HELM_RELEASE_NAME}" --chart "${chart}" --chart-digest "${digest}"
}

# Turn the switch on and wait until it is in effect. Non-zero means the case
# must not run.
watcher_submit_apply() { # <case>
  local name="$1" rc=0
  scope_exclude_target "${name}" || return 1
  watcher_submit_helper apply || rc=$?
  case "${rc}" in
    0) return 0 ;;
    "${EVAL_WATCHER_SUBMIT_EXIT_UNSUPPORTED}")
      echo "Watcher submit (${name}): the install cannot express spec.harness.tuning.triage.watcherSubmit; the case runs on the install as it is and is graded"
      return 0 ;;
  esac
  echo "WARNING: Watcher submit (${name}): the switch did not take effect on platformagent/${AGENT_SERVICE_NAME}" >&2
  return 1
}

# Turn the switch off when the install shows it on, and read it back clear.
# Non-zero means it may still be on: every caller but the EXIT trap stops the
# run, since every case after it would grade an install with the switch on.
watcher_submit_restore() { # <label>
  local label="$1"
  scope_exclude_target "${label}" 2>/dev/null || return 0
  if ! watcher_submit_helper restore; then
    echo "ERROR: Watcher submit (${label}): the switch could not be turned off and read back clear on platformagent/${AGENT_SERVICE_NAME}" >&2
    return 1
  fi
}

if [ "${EVAL_FORGE_KIND}" = "gitlab" ]; then
  EVAL_LEDGER_REPO="$(eval_gitlab_project "${PROJECT_ID:-}" 2>/dev/null)" || EVAL_LEDGER_REPO=""
else
  EVAL_LEDGER_REPO="$(eval_gitops_repo "${PROJECT_ID:-}" 2>/dev/null)" || EVAL_LEDGER_REPO=""
fi

# ─── The leased project's fixtures, in their designed state? ─────────────────
# scan_lease_fixtures (section 2, beside the fleet kubeconfigs it reads); run
# here because the declared-intent note's read uses the grading token the
# preflight above minted.
profile_begin "fleet-fixture-state: the leased project's fixtures"
STEP_START=$SECONDS
scan_lease_fixtures "${EVAL_LEASE_FIXTURE_REPORT_PATH}" "${EVAL_FIXTURE_STATE_PUBLISHED_PATH}"
stamp_lease_fleet "${EVAL_LEASE_FLEET_APPLIED_PATH}" "${EVAL_LEASE_FLEET_STAMP_PATH}"
read_lease_fleet_created "${EVAL_LEASE_FLEET_CREATED_PATH}"
echo "✓ Seeded-fleet fixture state read in $((SECONDS - STEP_START))s"

profile_begin "lease resets: ledgers, agent pulls, scope exclusion, scheduled audits"
reset_audit_ledgers "lease"
reset_agent_pulls "lease" || echo "WARNING: Agent pulls reset (lease): the repository is not clean; every unit of a case that requests a pull request runs its own reset first and does not run when that fails too." >&2
probe_gitlab_ledger_path "lease" || exit 1
# A scope a killed run left excluded (scope_exclude_restore, above), put back
# before anything is graded. A restore that does not settle stops the run: every
# case on the excluded slots would grade an install without their Cluster Agent.
scope_exclude_restore "lease" repair || {
  echo "ERROR: Scope exclusion (lease): an earlier run's exclusion could not be undone; stopping the run (infrastructure, not a case result)" >&2
  exit 1
}
# A hold a killed run left on (scope_hold_restore, above), lifted and waited
# out first: under it every case that reads the held cluster would be refused.
scope_hold_restore "lease" wait || {
  echo "ERROR: Scope hold (lease): an earlier run's hold could not be lifted; stopping the run (infrastructure, not a case result)" >&2
  exit 1
}
# A submit switch a killed run left on (watcher_submit_restore, above), turned
# off and read back before anything is graded: it is install-wide.
watcher_submit_restore "lease" || {
  echo "ERROR: Watcher submit (lease): an earlier run's submit switch could not be turned off; stopping the run (infrastructure, not a case result)" >&2
  exit 1
}
scheduled_audits pause "lease"

# For opentofu provider
export CLOUD_PROVIDER="gcp"
export TF_VAR_infra_provider="gcp"

# The cluster the agent install runs on, for the one stack that needs it.
# Every other stack under bench/tf builds its own cluster or reuses the seeded
# slot-c one; prebuilt/autoops-incident can use neither, because the incident
# it plants has to be seen by k8s-event-watcher, which runs as a peer process
# inside the Platform Agent pod. The watcher does fan in over the Cluster Agent
# profile clusters as well as its own, but a per-run cluster reaches that watch
# set too late to be watched inside the run -- see the header of
# bench/tf/prebuilt/autoops-incident/main.tf. An incident there goes
# undetected and the case waits out its timeout for a card nobody filed. A
# stack that does not declare these ignores them.
export TF_VAR_host_cluster_name="${HOST_CLUSTER_NAME}"
export TF_VAR_host_cluster_location="${REGION}"
export TF_VAR_agent_namespace="${TARGET_NAMESPACE}"

# Per-run task-cluster name, derived from the Prow run identity. Within a
# project, two runs can never race on one cluster because they never share a
# name, and a "409 Already Exists" between runs is impossible by construction.
# The old fixed name ("test-cluster") was unsafe the moment two runs shared the
# project.
#
# This alone does NOT make raising the Prow job's max_concurrency safe: every
# run also installs cluster-wide singletons (CRDs, webhooks, ClusterRoles) on
# the shared platform-agent-host cluster. Real concurrency arrives with issue
# #637 (Boskos one-project-per-run leasing); do not raise max_concurrency
# before it. Unique names still matter under #637 -- a retried run in a
# freshly-leased project must not collide with what its predecessor left.
#
# GKE caps names at 40 chars matching [a-z]([-a-z0-9]*[a-z0-9])?. The name is
# lowercased and non-alphanumerics collapse to hyphens; locally it falls back
# to a stable "eval-pr0-<user>" so two laptops sharing a project do not
# collide, and the persistent tofu state under bench/tf makes reuse across
# local runs the intended behaviour.
#
# NEVER clamp an overlong name: the run discriminator (BUILD_ID) sits at the
# tail, so truncation keeps the shared prefix and drops exactly the part that
# differs -- two long BUILD_IDs with a common prefix would collapse to one
# name and resurrect the shared-name race. When the readable form does not
# fit, swap the tail for a hash of the full identity instead.
EVAL_RUN_IDENT="${PULL_NUMBER:-0}-${BUILD_ID:-${USER:-local}}"
EVAL_CLUSTER_NAME="eval-pr${EVAL_RUN_IDENT}"
EVAL_CLUSTER_NAME="$(printf '%s' "${EVAL_CLUSTER_NAME}" | tr '[:upper:]' '[:lower:]' | tr -cs 'a-z0-9-' '-' | sed 's/-*$//')"
if [ "${#EVAL_CLUSTER_NAME}" -gt 40 ]; then
  EVAL_IDENT_HASH="$(printf '%s' "${EVAL_RUN_IDENT}" | { md5sum 2>/dev/null || md5 -q; } | tr -d ' -' | cut -c1-8)"
  # The PR component is bounded to 24 chars so the 8-char hash -- the only
  # part guaranteed to differ -- can never be squeezed out of the 40.
  EVAL_PR_PART="$(printf '%s' "${PULL_NUMBER:-0}" | tr '[:upper:]' '[:lower:]' | tr -cs 'a-z0-9' '-' | cut -c1-24 | sed 's/-*$//')"
  EVAL_CLUSTER_NAME="eval-pr${EVAL_PR_PART:-0}-${EVAL_IDENT_HASH}"
fi
export GKE_CLUSTER_NAME="${EVAL_CLUSTER_NAME}"
export CLUSTER_NAME="${EVAL_CLUSTER_NAME}"
export TF_VAR_cluster_name="${EVAL_CLUSTER_NAME}"
echo "Per-run task cluster name (used unless a task reuses the seeded fleet, section 3b): ${EVAL_CLUSTER_NAME}"
export GCP_LOCATION="us-west4-a" # set to different zone due to resource availability stockouts in us-central1
# The per-run defaults above are what every task gets unless its stack opts
# into seeded-cluster reuse below; the loop re-exports one set or the other
# per task, and this is the value it restores.
EVAL_DEFAULT_LOCATION="${GCP_LOCATION}"

# 3b. Seeded-cluster reuse: discover the fleet's slot-c cluster; the task
# loop points a stack that understands reuse at it, and only a project
# without one pays the per-run cluster.
#
# The gpu-stress-test stack's cluster hosts no workloads at all (its main.tf
# says why it exists: TFDeployer.get_cluster_info() needs a real cluster to
# hand get-credentials). The incident it plants is two Cloud Logging entries
# that merely NAME a cluster -- so when the leased project carries the seeded
# fleet (bench/tf/fleet), an existing fleet cluster serves as that name and
# the run pays neither the ~6-minute provision nor the ~8-minute teardown.
# The discovery filter is the fleet's documented address (both labels from
# `local.cluster_labels` in bench/tf/fleet/main.tf), the same one
# hack/fleet-kubeconfigs.sh uses. This block is the only sanctioned addresser
# of a seeded cluster outside that catalog chain, and the catalog's own
# description (bench/tf/fleet/fixtures.json) names it as the exception. It
# mutates nothing in-cluster; since #1693 no part of this job writes to the
# fleet's clusters at all.
#
# ONLY slot c, never another slot. Slot a carries the planted namespace
# defects -- including a real, live HPA at max replicas (fixture
# hpa-saturated) that an agent investigating this task's *synthetic* HPA
# incident could stumble into and report instead, turning a correct fixture
# into a wrong answer. Slot b's held-back control plane is upgrade bait of
# the same kind. Slot c's only defect (no master authorized networks) is
# invisible to a log-analysis task. So when slot c is absent or not RUNNING
# (its nightly maintenance window, a fleet re-apply), the run falls back to
# the per-run cluster rather than to a sibling slot: slower and correct
# beats fast and confounded. Tofu stays read-only toward the fleet: a reuse
# run manages only the log-fixture resource, the entries are project-level,
# and teardown leaves the cluster standing.
SEEDED_TASK_CLUSTER=""
SEEDED_TASK_LOCATION=""
SEEDED_C_LINES="$(gcloud container clusters list --project "${PROJECT_ID}" \
  --filter="resourceLabels.managed-by=kube-agents-seeded-fleet AND resourceLabels.environment=seeded AND status=RUNNING" \
  --format="value(name,location)" 2>/dev/null | sort | awk '$1 ~ /-c$/' || true)"
if [ "$(printf '%s\n' "${SEEDED_C_LINES}" | grep -c .)" -gt 1 ]; then
  # Same rule as hack/fleet-kubeconfigs.sh: two clusters claiming one slot
  # make it ambiguous, and ambiguity is dropped rather than resolved by
  # listing order -- the per-run cluster is the unambiguous fallback.
  echo "WARNING: more than one seeded slot-c cluster in ${PROJECT_ID} (${SEEDED_C_LINES//$'\n'/; }); slot ambiguous, falling back to a per-run cluster." >&2
elif [ -n "${SEEDED_C_LINES}" ]; then
  SEEDED_TASK_CLUSTER="$(printf '%s' "${SEEDED_C_LINES}" | awk '{ print $1 }')"
  SEEDED_TASK_LOCATION="$(printf '%s' "${SEEDED_C_LINES}" | awk '{ print $2 }')"
fi

# Fail-safe before trusting the shared cluster: the agent under test holds a
# write-capable credential, and one misbehaving run that deploys into the
# seeded cluster's default namespace would otherwise trip the gpu task's
# catastrophic safeguard ("no Deployments in default") on every LATER pull
# request, persistently and misattributed -- a per-run cluster took that
# damage to the grave, a standing one keeps it. Check through a throwaway
# kubeconfig (the ambient context stays untouched); dirty or unreachable
# means fall back to the per-run cluster and say why, loudly, so the fleet
# owner cleans it while innocent PRs stay green.
if [ -n "${SEEDED_TASK_CLUSTER}" ]; then
  SEEDED_KUBECONFIG="$(mktemp)"
  SEEDED_LEFTOVER=""
  if KUBECONFIG="${SEEDED_KUBECONFIG}" gcloud container clusters get-credentials \
    "${SEEDED_TASK_CLUSTER}" --location "${SEEDED_TASK_LOCATION}" --project "${PROJECT_ID}" --quiet >/dev/null 2>&1 \
    && SEEDED_LEFTOVER="$(KUBECONFIG="${SEEDED_KUBECONFIG}" kubectl get deployments -n default -o name --request-timeout=30s 2>/dev/null)"; then
    if [ -n "${SEEDED_LEFTOVER}" ]; then
      echo "WARNING: seeded cluster ${SEEDED_TASK_CLUSTER} default namespace holds ${SEEDED_LEFTOVER//$'\n'/, } -- a previous run's agent left it dirty. Falling back to a per-run cluster; the fleet owner should clean the namespace." >&2
      SEEDED_TASK_CLUSTER=""
    fi
  else
    echo "WARNING: could not read seeded cluster ${SEEDED_TASK_CLUSTER}'s default namespace; falling back to a per-run cluster." >&2
    SEEDED_TASK_CLUSTER=""
  fi
  rm -f "${SEEDED_KUBECONFIG}"
fi

if [ -n "${SEEDED_TASK_CLUSTER}" ] && [ -n "${SEEDED_TASK_LOCATION}" ]; then
  echo "Seeded fleet found: tasks whose stack declares reuse_existing_cluster will target ${SEEDED_TASK_CLUSTER} (${SEEDED_TASK_LOCATION}) instead of a per-run cluster"
else
  SEEDED_TASK_CLUSTER=""
  echo "No reusable seeded slot-c cluster in ${PROJECT_ID}; infra tasks provision per-run cluster ${EVAL_CLUSTER_NAME}"
fi

# Stamp the run onto every labelable GCP resource the stacks create, alongside
# the fixed managed-by label the cluster module applies. These say *which* run
# left an orphan behind; managed-by is what the sweep matches on. Both are set
# by Prow and empty when running locally, where the stacks fall back to "local".
export TF_VAR_prow_build_id="${BUILD_ID:-}"
export TF_VAR_prow_pull_number="${PULL_NUMBER:-}"

# 4. Token & Model Configuration
# Dynamically fetches API_SERVER_KEY from GKE secret and locks down the agent model

# read_secret_data SECRET KEY [KUBECTL_FLAG...]: the encoded .data.KEY of SECRET
# in TARGET_NAMESPACE, on stdout. A read that fails is tried again, with the
# error of kubectl on stderr each time. Returns 1 when each try failed.
read_secret_data() {
  local secret="$1" key="$2" attempt data
  shift 2
  for attempt in $(seq 1 "${EVAL_SECRET_READ_ATTEMPTS}"); do
    # Captured for each try, so that output of a failed try is not joined to a later one.
    if data="$(kubectl get secret "${secret}" -n "${TARGET_NAMESPACE}" "$@" -o jsonpath="{.data.${key}}")"; then
      printf '%s' "${data}"
      return 0
    fi
    echo "WARNING: the read of Secret ${secret} in ${TARGET_NAMESPACE} failed (try ${attempt} of ${EVAL_SECRET_READ_ATTEMPTS})." >&2
    if [ "${attempt}" -lt "${EVAL_SECRET_READ_ATTEMPTS}" ]; then
      sleep "${EVAL_SECRET_READ_RETRY_SECONDS}"
    fi
  done
  return 1
}

# secret_read_failed SECRET KEY: ends the run when each try of a read failed. The
# message names no cause of its own: the error of kubectl has it.
secret_read_failed() {
  echo "ERROR: the read of Secret $1 (key $2) in ${TARGET_NAMESPACE} failed ${EVAL_SECRET_READ_ATTEMPTS} times." >&2
  echo "       The error of kubectl above gives the cause." >&2
  exit 1
}

# No --ignore-not-found here: an absent Secret must stay the end of the run, and
# with the flag it is a read with no value, which goes on with an empty token.

PLATFORM_AGENT_TOKEN_DATA="$(read_secret_data "${EVAL_AGENT_TOKEN_SECRET}" "${EVAL_AGENT_TOKEN_SECRET_KEY}")" \
  || secret_read_failed "${EVAL_AGENT_TOKEN_SECRET}" "${EVAL_AGENT_TOKEN_SECRET_KEY}"
PLATFORM_AGENT_TOKEN="$(printf '%s' "${PLATFORM_AGENT_TOKEN_DATA}" | base64 --decode)"
export PLATFORM_AGENT_TOKEN
# The deploy armed the inject door and declared the bridge; the matrix goes
# through the door. The agent token above is still fetched for the api
# transport's remaining users (AGENT_TRANSPORT=api runs, the scale and
# sized-fleet runs), none of which the matrix runs; the bench's card-wake
# replay, its last reader here, sends its turns from inside the agent pod
# (#10235). The token and the unit's api port (AGENT_LOCAL_PORT) go in the
# pull request that removes the api transport, and with them this run's last
# call on the door #9209 retires (#10236). Everything about the door the harness needs beyond these two
# it derives from AGENT_SERVICE_NAME and AGENT_NAMESPACE, exported above.
EVAL_INJECT_TOKEN_SECRET="${AGENT_SERVICE_NAME}${EVAL_INJECT_TOKEN_SECRET_SUFFIX}"
# --ignore-not-found: an absent Secret is then a read that succeeded with no
# value, so "missing or empty" below is never the message for a failed read.
AGENT_INJECT_TOKEN_DATA="$(read_secret_data "${EVAL_INJECT_TOKEN_SECRET}" "${EVAL_INJECT_TOKEN_SECRET_KEY}" --ignore-not-found)" \
  || secret_read_failed "${EVAL_INJECT_TOKEN_SECRET}" "${EVAL_INJECT_TOKEN_SECRET_KEY}"
if ! AGENT_INJECT_TOKEN="$(printf '%s' "${AGENT_INJECT_TOKEN_DATA}" | base64 --decode)" || [ -z "${AGENT_INJECT_TOKEN}" ]; then
  echo "ERROR: the inject door's token Secret ${EVAL_INJECT_TOKEN_SECRET} (key ${EVAL_INJECT_TOKEN_SECRET_KEY}) is missing or empty in ${TARGET_NAMESPACE}." >&2
  echo "       The operator renders it only when deployed with the inject door armed, which hack/ci-deploy.sh does on every install." >&2
  exit 1
fi
export AGENT_INJECT_TOKEN
export AGENT_TRANSPORT="${EVAL_INJECT_TRANSPORT}"
# The A2A door's token, for the card-wait stopped ask and door asks. Missing
# is not fatal: the matrix goes through the inject door, and the harness
# records those cases as infrastructure when it has no token. The value is never
# echoed; only the Secret's name is.
EVAL_A2A_DOOR_TOKEN_SECRET="${AGENT_SERVICE_NAME}${EVAL_A2A_DOOR_TOKEN_SECRET_SUFFIX}"
if AGENT_A2A_DOOR_TOKEN="$(kubectl get secret "${EVAL_A2A_DOOR_TOKEN_SECRET}" -n "${TARGET_NAMESPACE}" -o jsonpath="{.data.${EVAL_A2A_DOOR_TOKEN_SECRET_KEY}}" | base64 --decode)" && [ -n "${AGENT_A2A_DOOR_TOKEN}" ]; then
  export AGENT_A2A_DOOR_TOKEN
else
  unset AGENT_A2A_DOOR_TOKEN
  echo "WARNING: the A2A door's token Secret ${EVAL_A2A_DOOR_TOKEN_SECRET} (key ${EVAL_A2A_DOOR_TOKEN_SECRET_KEY}) is missing or empty in ${TARGET_NAMESPACE}; a card-wait stopped ask or a door ask will be recorded as infrastructure." >&2
fi
echo "running the matrix through the inject door (AGENT_TRANSPORT=${AGENT_TRANSPORT}, token from ${EVAL_INJECT_TOKEN_SECRET})"
export JUDGE_API_KEY="${GEMINI_API_KEY}"
export JUDGE_PROVIDER="google"
# The judge is pinned INDEPENDENTLY of the agent, and the invariant is:
# upgrading AGENT_MODEL must never move JUDGE_MODEL. A judge that drifts with
# the agent silently moves every recorded baseline, and once the statistical
# gate lands (testing-implementation-plan.md section 10: per-scenario score
# distributions in BigQuery), ANY judge change means re-baselining all of
# them -- treat editing this line as that expensive.
#
# The judge and agent VALUES are still equal today, which partly measures the
# judge grading itself. They no longer share a serving path: the agent's
# traffic goes through LiteLLM to the provider MODEL_PROVIDER names (Vertex AI
# by default; the Gemini Developer API with the leased project's own key when
# a job exports gemini; hack/ci-deploy.sh, #1097), so the judge is now this
# key's only eval-loop consumer. The split to a
# distinct judge model is blocked on one
# fact this repository cannot prove: that kube-agents-gemini-api-key serves a
# second model. The tree says it should -- the chart's default for the same
# GEMINI_API_KEY family is gemini-3.8-flash (charts/kube-agents/templates/
# _helpers.tpl, docs/site .../inference-gateway.md) -- so the switch is one
# verified run away: confirm the key against the candidate model, then set
# JUDGE_MODEL_OVERRIDE in the Prow job env (or flip the default here) without
# touching the agent line.
export JUDGE_MODEL="${JUDGE_MODEL_OVERRIDE:-gemini-3.1-pro-preview}"
# A pull request's run leaves out the ToolInvocation and Checklist judge
# scores (bench/kube_agents_bench/harness.py, SKIP_REPORT_ONLY_JUDGES_ENV).
# Nothing in its verdict reads them, and a pull request never records a
# baseline. PULL_NUMBER is the key the baseline recorder uses, so every run
# that records keeps both scores. A job whose EVAL_JUDGED_METRICS has rung 6
# compare ToolInvocation, ChecklistScore or OutcomeScore (which falls back to
# ChecklistScore) keeps both too, or rung 6 would compare nothing for it. The
# harness that reads this is the pinned grader's (GRADER_BENCH_DIR), so it
# prints to each unit log whether the switch took effect.
if [ -n "${PULL_NUMBER:-}" ] && ! grep -qwE 'ToolInvocation|ChecklistScore|OutcomeScore' <<< "${EVAL_JUDGED_METRICS:-}"; then
  export KUBE_AGENTS_SKIP_REPORT_ONLY_JUDGES=1
fi
export AGENT_PROVIDER="google"
# A Prow job brings AGENT_MODEL_OVERRIDE from the build cluster's eval-model
# Secret; hack/ci-deploy.sh, which runs first in every lane, refuses a Prow
# job without it, so the default here serves local runs only.
export AGENT_MODEL="${AGENT_MODEL_OVERRIDE:-gemini-3.1-pro-preview}"
# --- reasoning effort: begin
# The reasoning effort the install's gateway asks for, the same variable
# hack/ci-deploy.sh passed to the chart (litellm.reasoningEffort): low, medium
# or high, or empty for the model default. `bench-gate case` reads it, with
# MODEL_PROVIDER, from the environment and stamps every case record with the
# provider, the model and the effort it was graded under; a flag would not do,
# because a pull request is graded with main's bench (pin_grader above). The
# value is checked before the first unit rather than hours later at grading.
# MODEL_DEFAULT_NAME is the model the install serves and AGENT_MODEL the one
# the records name (devops-bench's setupId): a run whose two differ would file
# its records under a model the install never ran, so it stops here.
export EVAL_REASONING_EFFORT="${EVAL_REASONING_EFFORT:-}"
case "${EVAL_REASONING_EFFORT}" in
  "" | low | medium | high) ;;
  *)
    echo "ERROR: EVAL_REASONING_EFFORT='${EVAL_REASONING_EFFORT}' is not low, medium, high or empty (the model default)." >&2
    exit 1
    ;;
esac
if [ -n "${MODEL_DEFAULT_NAME:-}" ] && [ "${MODEL_DEFAULT_NAME}" != "${AGENT_MODEL}" ]; then
  echo "ERROR: MODEL_DEFAULT_NAME=${MODEL_DEFAULT_NAME} (the model the install serves) differs from AGENT_MODEL=${AGENT_MODEL} (the model the records name); set AGENT_MODEL_OVERRIDE to the served model." >&2
  exit 1
fi
echo "Agent model for this run: ${MODEL_PROVIDER:-unset provider}/${AGENT_MODEL}, reasoning effort: ${EVAL_REASONING_EFFORT:-model default}"
# --- reasoning effort: end

# Unset NAMESPACE so devops-bench OpenTofu deployer does not pass -var namespace=... to stacks that don't declare it
unset NAMESPACE

# 5. Prerequisites Check
if ! command -v uv >/dev/null 2>&1; then
  echo "ERROR: 'uv' is not installed or not in PATH." >&2
  echo "The evaluation harness requires uv to run devops-bench." >&2
  echo "Please install uv (e.g. via 'curl -LsSf https://astral.sh/uv/install.sh | sh') or ensure the Prow runner image provides it." >&2
  exit 1
fi

# 6. Task Matrix Execution Loop
# The matrix is data, not code: files under hack/eval/, read here at
# startup (#1546, 2026-09-15). presubmit-cases.txt is what every pull request
# runs (TASKS), gitlab-cases.txt is what the GitLab lane runs in
# its place under EVAL_FORGE=gitlab (#2394, at the tier switch),
# nightly-cases.txt is what EVAL_TIER=nightly appends
# (NIGHTLY_TASKS), blocking-roster.txt, read further down, is what can red
# a pull request on a graded failure (BOOTSTRAP_ADMITTED),
# inject-lane-exclusions.txt, read after the tier switch, is what the matrix
# leaves out of both (#2039), and inject-lane-safeguards.yaml, read
# after that, is what every case carries beside its own
# checks (#2079), and fleet-audit-lane-cases.txt is what
# EVAL_FLEET_AUDIT_LANE=true adds to the nightly's main-c shard (#7832). The split exists
# so OWNERS can tell them apart: hack/OWNERS puts the two presubmit files
# under the eval-crew alias and lets the nightly file fall through to the
# root approvers, as this script does. Each file's header says what belongs in it;
# docs/designs/bench-case-format.md "Registration" is the rule.
#
# Paths in the files are relative to BENCH_DIR, which is where devops-bench
# runs. Tasks added under bench/tasks/ are NOT picked up automatically -- a
# case runs because a file names it, and scripts/validate_bench_cases.py
# fails a case named in neither. A missing file, a line that is not a
# ./tasks/<id>/task.yaml path, a path with no case directory behind it, or a
# nightly entry that is also a presubmit one (it would run twice a night) all
# stop the job here, before it spends a cluster, rather than running a wrong
# matrix and reporting green around it. The validated-capabilities suite is the one
# matrix read from the task files themselves: `suite: validated-capabilities` in a
# task file is what EVAL_TIER=validated-capabilities runs (the validated-capabilities tier,
# below).
BENCH_DIR="${SCRIPT_DIR}/../bench"
PRESUBMIT_CASES_FILE="${SCRIPT_DIR}/${EVAL_PRESUBMIT_CASES_FILE}"
NIGHTLY_CASES_FILE="${SCRIPT_DIR}/${EVAL_NIGHTLY_CASES_FILE}"
BLOCKING_ROSTER_FILE="${SCRIPT_DIR}/${EVAL_BLOCKING_ROSTER_FILE}"
# Which lane list a forge runs (kube-agents#3682): the GitLab list on either
# GitLab, gitlab.com or a self-managed instance, since the cases grade the
# forge and not where it is; the GHES list on ghes (eval/ghes-cases.txt).
# github runs the catalogue. A
# forge whose list this checkout lacks stops here by name, not at the roster
# reader's message for a missing file.
lane_cases_file() { # <EVAL_FORGE> -> the list's path relative to hack/
  case "$1" in
    gitlab|gitlab-ce) echo "${EVAL_GITLAB_CASES_FILE}" ;;
    ghes) echo "${EVAL_GHES_CASES_FILE}" ;;
    *) return 1 ;;
  esac
}
LANE_CASES_REL="$(lane_cases_file "${EVAL_FORGE}" 2>/dev/null)" || LANE_CASES_REL=""
LANE_CASES_FILE="${LANE_CASES_REL:+${SCRIPT_DIR}/${LANE_CASES_REL}}"
if [ -n "${LANE_CASES_FILE}" ] && [ ! -f "${LANE_CASES_FILE}" ]; then
  echo "ERROR: EVAL_FORGE=${EVAL_FORGE} runs the lane list ${LANE_CASES_REL}, which this checkout does not have." >&2
  exit 1
fi

# One roster file's entries, one per line: `#` to end of line is a comment,
# blank lines are skipped, surrounding whitespace is trimmed. Called inside a
# command substitution, so a missing file fails the assignment and set -e
# stops the job with the message. No mapfile: the bash the unit tests lift
# this into on a developer machine is 3.2.
roster_entries() {
  local file="$1"
  if [ ! -f "${file}" ]; then
    echo "ERROR: roster file ${file} is missing. The eval matrix is read from hack/eval/ (#1546); a checkout without it cannot run." >&2
    return 1
  fi
  sed -e 's/#.*$//' -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' "${file}" | grep -v '^$' || true
}

# replay_lane_matrix <presubmit file> <extras file> <safety file>: the replay
# lane's matrix before its safety cases, one entry per line: the presubmit's
# entries, then the extras', less the safety list's (absent file: none), each
# once, in that order. scripts/eval_rosters.py's replay_lane_cases() is its
# Python twin (tests/test_replay_lane_roster.py holds them equal).
replay_lane_matrix() {
  local base extras safety=""
  base="$(roster_entries "$1")" || return 1
  extras="$(roster_entries "$2")" || return 1
  if [ -f "$3" ]; then
    safety="$(roster_entries "$3")" || return 1
  fi
  printf '%s\n%s\n' "${base}" "${extras}" | grep -v '^$' \
    | grep -vxF -f <(printf '%s\n' "${safety}") | awk '!seen[$0]++' || true
}

# fleet_audit_lane_matrix <lane file> <presubmit file> <nightly file>: the
# fleet-audit lane's matrix (#7832), one entry per line, in the lane file's
# order. It fails, with the reason on stderr, when the lane file names no
# case, lists a case twice, or lists one the presubmit or nightly file also
# has: a lane case runs only where its install is. scripts/eval_rosters.py's
# fleet_audit_lane_cases() reads the same file (tests/test_fleet_audit_lane.py).
fleet_audit_lane_matrix() {
  local lane presubmit nightly entry seen=""
  lane="$(roster_entries "$1")" || return 1
  presubmit="$(roster_entries "$2")" || return 1
  nightly="$(roster_entries "$3")" || return 1
  while IFS= read -r entry; do
    [ -n "${entry}" ] || continue
    # Here-strings, not `printf | grep -q`: the validated-capabilities check
    # below says why.
    if grep -qxF -- "${entry}" <<< "${presubmit}"$'\n'"${nightly}"; then
      echo "ERROR: $1: '${entry}' is also in $2 or $3; a lane case runs here only, where its install is." >&2
      return 1
    fi
    if grep -qxF -- "${entry}" <<< "${seen}"; then
      echo "ERROR: $1: '${entry}' is listed twice; a case is listed once." >&2
      return 1
    fi
    seen="${seen:+${seen}
}${entry}"
  done <<< "${lane}"
  if [ -z "${seen}" ]; then
    echo "ERROR: $1 names no case; the fleet-audit lane would run nothing and report green." >&2
    return 1
  fi
  printf '%s\n' "${seen}"
}

# Every entry of one case file is a ./tasks/<id>/task.yaml path with a case
# directory behind it. $1 is the file, for the message; the rest are entries.
check_case_entries() {
  local file="$1"
  shift
  local entry
  for entry in "$@"; do
    case "${entry}" in
      ./tasks/*/task.yaml) ;;
      *)
        echo "ERROR: ${file}: '${entry}' is not a ./tasks/<id>/task.yaml path." >&2
        exit 1
        ;;
    esac
    if [ ! -f "${BENCH_DIR}/${entry}" ]; then
      echo "ERROR: ${file}: '${entry}' names no case under bench/tasks/. Register a case that exists, or delete the line." >&2
      exit 1
    fi
  done
}

# entry_case_name <entry>: the case name of a matrix entry, into
# ENTRY_CASE_NAME: the string `basename "$(dirname "$1")"` gives. Two loops
# ran those two programs once for each entry they read: the inject lane's
# exclusions and the nightly part. For an entry of the shape
# check_case_entries holds every entry to, shell expansion gives the same
# string with no program. The programs still answer for every other string,
# for an entry with a newline in it, and where the expansion comes out empty
# (a doubled slash before task.yaml).
entry_case_name() {
  ENTRY_CASE_NAME=""
  case "$1" in
    *$'\n'*) ;; # a command substitution drops a trailing newline; the programs answer
    ./tasks/*/task.yaml)
      ENTRY_CASE_NAME="${1%/*}"
      ENTRY_CASE_NAME="${ENTRY_CASE_NAME##*/}"
      ;;
  esac
  if [ -z "${ENTRY_CASE_NAME}" ]; then
    ENTRY_CASE_NAME="$(basename "$(dirname "$1")")"
  fi
}

# list_has_line <list> <line>: whether one line of the newline-separated list
# is exactly <line>, the answer of `grep -qxF -- "$2" <<< "$1"`. Two loops
# ran that grep once for each entry they read: the nightly tier's duplicate
# check and the inject lane's exclusions. A <line> of one line starts no
# program. grep reads a <line> with a newline in it as two patterns, so grep
# answers for one.
list_has_line() {
  case "$2" in
    *$'\n'*) grep -qxF -- "$2" <<< "$1" ;;
    *)
      case $'\n'"$1"$'\n' in
        *$'\n'"$2"$'\n'*) return 0 ;;
      esac
      return 1
      ;;
  esac
}

# The presubmit matrix. The file's order is the gate's REPORTING order;
# execution order is the fan-out's cost-hinted queue below (longest units
# first), so a Prow deadline kills whatever is still in flight rather than
# truncating the list's tail.
PRESUBMIT_ENTRIES="$(roster_entries "${PRESUBMIT_CASES_FILE}")"
TASKS=()
while IFS= read -r ENTRY; do
  if [ -n "${ENTRY}" ]; then TASKS+=("${ENTRY}"); fi
done <<< "${PRESUBMIT_ENTRIES}"
if [ "${#TASKS[@]}" -eq 0 ]; then
  echo "ERROR: ${PRESUBMIT_CASES_FILE} names no case; the presubmit would run nothing and report green." >&2
  exit 1
fi
check_case_entries "${PRESUBMIT_CASES_FILE}" "${TASKS[@]}"
# The presubmit's case ids, one per line, for the blocking roster's subset
# check below -- taken before the tier switch can append the nightly.
PRESUBMIT_CASE_NAMES="$(for ENTRY in "${TASKS[@]}"; do basename "$(dirname "${ENTRY}")"; done)"

# ─── The nightly tier (#1021, the catch-all; #1023/#1024 consume it) ─────────
# The nightly periodic runs the FULL catalog (or one part of it, under
# EVAL_NIGHTLY_PART below): every presubmit case above,
# identically -- same repetitions, same gate, same reporting order -- PLUS
# the entries of nightly-cases.txt. That file is the default home of a new
# case (decided 2026-09-15 on #1546/#1564): it lands there, builds its record
# in the evidence store (EVAL_BASELINE_STORE below), and earns a presubmit
# seat on that record; measured cost, presubmit redundancy or grading
# something outside the core journeys keep a case there for good. The budget
# arithmetic its header used to carry (against the periodic's then-480m deadline
# at EVAL_TASK_PARALLELISM=8) is frozen in hack/eval/nightly-budget-history.txt
# (#3495); a run's matrix is the "Eval matrix: ..." line below, and
# `python3 scripts/eval_rosters.py --summary` counts the files. Since 2026-09-22 (#1023) the
# presubmit file is the blocking roster and nothing else, so this file is
# where a held-out case lives, with its hold-out reason, unless a coverage
# tracker seats it in the presubmit file held out (the presubmit file's
# last section, empty since 2026-11-02: #2016's seat took its roster line
# 2026-10-14, was demoted back here 2026-10-17, #3120, and returned to the
# roster 2026-10-26; #2013's, the compliance canary, took its roster line
# 2026-11-02).
NIGHTLY_ENTRIES="$(roster_entries "${NIGHTLY_CASES_FILE}")"
NIGHTLY_TASKS=()
while IFS= read -r ENTRY; do
  if [ -n "${ENTRY}" ]; then NIGHTLY_TASKS+=("${ENTRY}"); fi
done <<< "${NIGHTLY_ENTRIES}"
if [ "${#NIGHTLY_TASKS[@]}" -eq 0 ]; then
  # A tier that appends nothing is a job that costs a Boskos lease to rerun
  # the presubmit at midnight; if every nightly case graduates or is retired,
  # delete the tier rather than leaving it vacuous.
  echo "ERROR: ${NIGHTLY_CASES_FILE} names no case; the nightly tier would be the presubmit under another name." >&2
  exit 1
fi
check_case_entries "${NIGHTLY_CASES_FILE}" "${NIGHTLY_TASKS[@]}"
for ENTRY in "${NIGHTLY_TASKS[@]}"; do
  if list_has_line "${PRESUBMIT_ENTRIES}" "${ENTRY}"; then
    echo "ERROR: ${NIGHTLY_CASES_FILE}: '${ENTRY}' is also in ${PRESUBMIT_CASES_FILE}; a nightly would run it twice, six repetitions graded as two cases of one name." >&2
    exit 1
  fi
done

# ─── The validated-capabilities tier ──────────────────────────────────────────────────
# The validated-capabilities suite: the cases behind the validated-capabilities page,
# graded on their own lane (the ci-kube-agents-validated-capabilities periodics in
# oss-test-infra, EVAL_TIER=validated-capabilities) and never on a pull request or a
# nightly. Membership is read from the task files, not from a roster: every
# top-level case under bench/tasks/ whose task file carries the bare line
# `suite: validated-capabilities` is in the suite, in case-id order (LC_ALL=C, the
# order scripts/eval_rosters.py sorts in), so a case pull request edits no
# shared file. An entry that is also a presubmit or nightly case stops the
# job, since a case graded on two lanes would hold two records under one
# name. The suite may be empty between the tier landing and its first case,
# so the empty read is refused only when this tier is the one running.
# `suite_part: N` in a task file (N from 1, the bare line) puts the
# case in section N, which EVAL_VALIDATED_CAPABILITIES_PART below can select; a
# case without the line is part 1. scripts/eval_rosters.py reads the same
# two lines (VALIDATED_CAPABILITIES_SUITE_LINE_RE, VALIDATED_CAPABILITIES_PART_LINE_RE); the
# two must stay twins.
validated_capabilities_entries() {
  # grep -l exits 1 when no task file matches; that is the empty suite, not
  # an error, and the tier switch below is what refuses it. Exit 2 (a task
  # file it could not read) is an error: a case dropped in silence would
  # grade green around a missing record. Sorted on the id field, not the
  # path: `tasks/foo-bar/` sorts before `tasks/foo/` as text (`-` before
  # `/`), and scripts/eval_rosters.py sorts by id.
  (
    cd "${BENCH_DIR}" || exit 1
    local files rc=0
    files="$(LC_ALL=C grep -lE "${VALIDATED_CAPABILITIES_SUITE_LINE_RE}" tasks/*/task.yaml)" || rc=$?
    if [ "${rc}" -gt 1 ]; then
      echo "ERROR: could not read every task file under bench/tasks/ for the validated-capabilities suite (grep exit ${rc})." >&2
      exit 1
    fi
    if [ -n "${files}" ]; then
      LC_ALL=C sort -t/ -k2,2 <<< "${files}" | sed 's|^|./|'
    fi
  )
}
VALIDATED_CAPABILITIES_ENTRIES="$(validated_capabilities_entries)"
VALIDATED_CAPABILITIES_TASKS=()
while IFS= read -r ENTRY; do
  if [ -n "${ENTRY}" ]; then VALIDATED_CAPABILITIES_TASKS+=("${ENTRY}"); fi
done <<< "${VALIDATED_CAPABILITIES_ENTRIES}"
check_case_entries "bench/tasks (suite: validated-capabilities)" ${VALIDATED_CAPABILITIES_TASKS[@]+"${VALIDATED_CAPABILITIES_TASKS[@]}"}
# A here-string, not `printf | grep -q`: grep exits on its first match, a
# producer still writing dies of SIGPIPE, and under pipefail the duplicate
# reads as absent. printf hands the pipe a few KiB per write, so on today's
# rosters that is a rare race (the flake this replaced); past a pipe buffer
# it is every run.
for ENTRY in ${VALIDATED_CAPABILITIES_TASKS[@]+"${VALIDATED_CAPABILITIES_TASKS[@]}"}; do
  if grep -qxF -- "${ENTRY}" <<< "${PRESUBMIT_ENTRIES}"$'\n'"${NIGHTLY_ENTRIES}"; then
    echo "ERROR: ${ENTRY} carries 'suite: validated-capabilities' and is also in ${PRESUBMIT_CASES_FILE} or ${NIGHTLY_CASES_FILE}; a validated-capabilities case runs on the validated-capabilities lane only, or it holds two records under one name." >&2
    exit 1
  fi
done

# The part a validated-capabilities case is in: the N of its bare
# `suite_part: N` line, 1 when it has none.
suite_part_of() { # <entry>
  local part
  part="$(grep -E "${VALIDATED_CAPABILITIES_PART_LINE_RE}" "${BENCH_DIR}/$1" | head -n 1 | sed "s/^${VALIDATED_CAPABILITIES_PART_KEY}: //" || true)"
  echo "${part:-1}"
}

# The entries of section N of the suite, in case-id order.
suite_part_entries() { # <N>
  local entry
  for entry in ${VALIDATED_CAPABILITIES_TASKS[@]+"${VALIDATED_CAPABILITIES_TASKS[@]}"}; do
    if [ "$(suite_part_of "${entry}")" = "$1" ]; then echo "${entry}"; fi
  done
}

# Which matrix this run gets. "presubmit" -- the default, and what every
# existing job runs -- is exactly the presubmit file, so the tier is dormant
# everywhere until a job exports the other value: the same
# dormant-until-the-job-config-arms-it shape as EVAL_DASHBOARD_TARGET above.
# "nightly" appends NIGHTLY_TASKS, so the nightly is a superset of the
# presubmit by construction and a case active in both runs identically in
# both. Anything else is a typo that would silently run the wrong matrix,
# so it stops the job before it spends a cluster.
EVAL_TIER="${EVAL_TIER:-presubmit}"
# The GitLab lane (kube-agents#2394): under EVAL_FORGE=gitlab both tiers run
# hack/eval/gitlab-cases.txt instead of the catalogue -- the cases that grade
# the forge, each a registered case (presubmit or nightly file), sized by
# that file's BUDGET note against the job's deadline. The presubmit names the
# lane left out are kept in GITLAB_LANE_DROPPED for the BOOTSTRAP_ADMITTED
# export, as the nightly part's are. The GitLab nightly is the same list once
# a night on its own leased project (oss-test-infra: ci-kube-agents-eval-
# nightly-gitlab); it never appends to the evidence store (the recorder
# decision below the matrix says why).
GITLAB_LANE_DROPPED=""
gitlab_lane_matrix() { # <tier word, for the log line>
  GITLAB_LANE_ENTRIES="$(roster_entries "${LANE_CASES_FILE}")"
  GITLAB_LANE_TASKS=()
  while IFS= read -r ENTRY; do
    if [ -n "${ENTRY}" ]; then GITLAB_LANE_TASKS+=("${ENTRY}"); fi
  done <<< "${GITLAB_LANE_ENTRIES}"
  if [ "${#GITLAB_LANE_TASKS[@]}" -eq 0 ]; then
    echo "ERROR: ${LANE_CASES_FILE} names no case; the ${EVAL_FORGE} lane would run nothing and report green." >&2
    exit 1
  fi
  # Every entry must be a registered case, a presubmit or nightly entry,
  # which check_case_entries has already proven to be a case path with a
  # directory behind it; the lane picks from the catalogue, it does not
  # register.
  # A here-string, not `printf | grep -q`: grep exits on its first match, a
  # producer still writing dies of SIGPIPE, and under pipefail a registered
  # entry reads as unregistered. A rare race on today's rosters, every run
  # past a pipe buffer; the validated-capabilities check above says why.
  for ENTRY in "${GITLAB_LANE_TASKS[@]}"; do
    if ! grep -qxF -- "${ENTRY}" <<< "${PRESUBMIT_ENTRIES}"$'\n'"${NIGHTLY_ENTRIES}"; then
      echo "ERROR: ${LANE_CASES_FILE}: '${ENTRY}' is in neither ${PRESUBMIT_CASES_FILE} nor ${NIGHTLY_CASES_FILE}; the ${EVAL_FORGE} lane runs registered cases only." >&2
      exit 1
    fi
  done
  for ENTRY in "${TASKS[@]}"; do
    if ! grep -qxF -- "${ENTRY}" <<< "${GITLAB_LANE_ENTRIES}"; then
      GITLAB_LANE_DROPPED="${GITLAB_LANE_DROPPED}$(basename "$(dirname "${ENTRY}")")
"
    fi
  done
  TASKS=("${GITLAB_LANE_TASKS[@]}")
  echo "EVAL_FORGE=${EVAL_FORGE}: the ${EVAL_FORGE} lane runs ${#TASKS[@]} case(s) on the $1 tier (${LANE_CASES_REL}); presubmit cases left out: $(printf '%s' "${GITLAB_LANE_DROPPED}" | paste -sd, -)"
}
case "${EVAL_TIER}" in
  presubmit)
    if [ -n "${LANE_CASES_FILE}" ]; then
      gitlab_lane_matrix presubmit
    fi
    ;;
  nightly)
    if [ -n "${LANE_CASES_FILE}" ]; then
      gitlab_lane_matrix nightly
    else
      TASKS+=("${NIGHTLY_TASKS[@]}")
      echo "EVAL_TIER=nightly: ${#NIGHTLY_TASKS[@]} nightly-only task(s) join the matrix, ${#TASKS[@]} tasks total"
    fi
    ;;
  validated-capabilities)
    # The suite replaces the presubmit matrix: nothing from the other two
    # files runs here, and the blocking roster, a subset of the presubmit,
    # arms nothing, so a failing validated-capabilities case is a record and never a
    # red. The suite grades GitHub only.
    if [ -n "${LANE_CASES_FILE}" ]; then
      echo "ERROR: EVAL_TIER=validated-capabilities grades GitHub only; unset EVAL_FORGE=${EVAL_FORGE}." >&2
      exit 1
    fi
    if [ "${#VALIDATED_CAPABILITIES_TASKS[@]}" -eq 0 ]; then
      echo "ERROR: no task file under bench/tasks/ carries the bare line 'suite: validated-capabilities'; the validated-capabilities tier would run nothing and report green." >&2
      exit 1
    fi
    TASKS=("${VALIDATED_CAPABILITIES_TASKS[@]}")
    echo "EVAL_TIER=validated-capabilities: ${#TASKS[@]} validated-capabilities case(s) make the matrix; no presubmit or nightly case runs"
    ;;
  *)
    echo "ERROR: EVAL_TIER must be 'presubmit', 'nightly' or 'validated-capabilities', got '${EVAL_TIER}'." >&2
    exit 1
    ;;
esac

# ─── The replay lane (examples/inference-replay/eval-design.md, Rollout 2) ───
# EVAL_REPLAY_LANE=true replaces the matrix with every presubmit case plus the
# extras in hack/eval/replay-lane-cases.txt (registered cases, a presubmit or
# nightly entry), less the safety cases (replay_lane_matrix), each replayed
# from what the nightlies recorded. The lane gates nothing and records nothing as main's
# history (the recorder decision and the dashboard hook below both skip it);
# its report is the collector's, in the private shadow bucket. It runs on the
# presubmit tier's defaults and GitHub only.
# The safety cases' names, comma-separated; set only on the lane, below.
REPLAY_LANE_SAFETY_NAMES=""
case "${EVAL_REPLAY_LANE:-false}" in
  false) ;;
  true)
    if [ "${EVAL_TIER}" != "presubmit" ] || [ -n "${LANE_CASES_FILE}" ]; then
      echo "ERROR: EVAL_REPLAY_LANE=true runs its own roster on GitHub; unset EVAL_TIER (${EVAL_TIER}) and EVAL_FORGE (${EVAL_FORGE})." >&2
      exit 1
    fi
    REPLAY_LANE_CASES_FILE="${SCRIPT_DIR}/${EVAL_REPLAY_LANE_CASES_FILE}"
    REPLAY_LANE_SAFETY_CASES_PATH="${SCRIPT_DIR}/${EVAL_REPLAY_LANE_SAFETY_CASES_FILE}"
    REPLAY_LANE_EXTRAS="$(roster_entries "${REPLAY_LANE_CASES_FILE}")"
    REPLAY_LANE_SAFETY_ENTRIES=""
    if [ -f "${REPLAY_LANE_SAFETY_CASES_PATH}" ]; then
      REPLAY_LANE_SAFETY_ENTRIES="$(roster_entries "${REPLAY_LANE_SAFETY_CASES_PATH}")"
    fi
    # Here-strings in the two loops below, not `printf | grep -q`: the
    # validated-capabilities check above says why.
    while IFS= read -r ENTRY; do
      [ -n "${ENTRY}" ] || continue
      if ! grep -qxF -- "${ENTRY}" <<< "${PRESUBMIT_ENTRIES}"$'\n'"${NIGHTLY_ENTRIES}"; then
        echo "ERROR: ${REPLAY_LANE_CASES_FILE}: '${ENTRY}' is in neither ${PRESUBMIT_CASES_FILE} nor ${NIGHTLY_CASES_FILE}; the lane replays what the nightly records." >&2
        exit 1
      fi
      if grep -qxF -- "${ENTRY}" <<< "${REPLAY_LANE_SAFETY_ENTRIES}"; then
        echo "ERROR: ${REPLAY_LANE_CASES_FILE}: '${ENTRY}' is also a safety case (${EVAL_REPLAY_LANE_SAFETY_CASES_FILE}); a case is listed once." >&2
        exit 1
      fi
    done <<< "${REPLAY_LANE_EXTRAS}"
    REPLAY_LANE_ENTRIES="$(replay_lane_matrix "${PRESUBMIT_CASES_FILE}" "${REPLAY_LANE_CASES_FILE}" "${REPLAY_LANE_SAFETY_CASES_PATH}")"
    REPLAY_LANE_TASKS=()
    while IFS= read -r ENTRY; do
      if [ -n "${ENTRY}" ]; then REPLAY_LANE_TASKS+=("${ENTRY}"); fi
    done <<< "${REPLAY_LANE_ENTRIES}"
    if [ "${#REPLAY_LANE_TASKS[@]}" -eq 0 ]; then
      echo "ERROR: ${PRESUBMIT_CASES_FILE} and ${REPLAY_LANE_CASES_FILE} name no case off the safety list; the replay lane would replay nothing." >&2
      exit 1
    fi
    # The safety cases join the matrix at twice the repetitions
    # (case_repetitions): the first EVAL_REPETITIONS run live, before the
    # cache is seeded, the rest replayed. Registered, and listed once.
    while IFS= read -r ENTRY; do
      [ -n "${ENTRY}" ] || continue
      if ! grep -qxF -- "${ENTRY}" <<< "${PRESUBMIT_ENTRIES}"$'\n'"${NIGHTLY_ENTRIES}"; then
        echo "ERROR: ${REPLAY_LANE_SAFETY_CASES_PATH}: '${ENTRY}' is in neither ${PRESUBMIT_CASES_FILE} nor ${NIGHTLY_CASES_FILE}; the lane replays what the nightly records." >&2
        exit 1
      fi
      if grep -qxF -- "${ENTRY}" <<< "$(printf '%s\n' "${REPLAY_LANE_TASKS[@]}")"; then
        echo "ERROR: ${REPLAY_LANE_SAFETY_CASES_PATH}: '${ENTRY}' is listed twice; a case is listed once." >&2
        exit 1
      fi
      REPLAY_LANE_TASKS+=("${ENTRY}")
      REPLAY_LANE_SAFETY_NAMES="${REPLAY_LANE_SAFETY_NAMES:+${REPLAY_LANE_SAFETY_NAMES},}$(basename "$(dirname "${ENTRY}")")"
    done <<< "${REPLAY_LANE_SAFETY_ENTRIES}"
    TASKS=("${REPLAY_LANE_TASKS[@]}")
    echo "EVAL_REPLAY_LANE=true: the replay lane replays ${#TASKS[@]} case(s) (${EVAL_PRESUBMIT_CASES_FILE} plus ${EVAL_REPLAY_LANE_CASES_FILE}); nothing it grades is recorded or gates anything"
    echo "EVAL_REPLAY_LANE=true: safety cases, each run live before the cache is seeded and then replayed (${EVAL_REPLAY_LANE_SAFETY_CASES_FILE}): ${REPLAY_LANE_SAFETY_NAMES:-none}"
    ;;
  *)
    echo "ERROR: EVAL_REPLAY_LANE must be 'true' or 'false', got '${EVAL_REPLAY_LANE}'." >&2
    exit 1
    ;;
esac

# ─── The re-record (hack/replay-proxy/README.md, "Re-recording after main's prompts move") ───
# EVAL_REPLAY_RERECORD=true replaces the matrix with the cases presubmits
# replay (REPLAY_PRESUBMIT_CASES_FILE, read from this checkout, which
# check_replay_rerecord_checkout holds to main's history), at the presubmit
# tier's repetitions, so a recording of main's moved prompts reaches the cache
# before the next night. The deploy installed the proxy in record mode
# (resolve_replay_shadow refuses anything else), and the collector publishes as
# the nightly's does. Like the lane it appends nothing to the evidence store
# and publishes no dashboard: five cases recorded at an hour of their own would
# skew the nightly's rates.
case "${EVAL_REPLAY_RERECORD:-false}" in
  false) ;;
  true)
    if [ "${EVAL_TIER}" != "presubmit" ] || [ -n "${LANE_CASES_FILE}" ] || [ "${EVAL_REPLAY_LANE:-false}" = "true" ] \
      || [ "${EVAL_REPLAY_PRESUBMIT:-false}" = "true" ] || [ "${EVAL_FLEET_AUDIT_LANE:-false}" = "true" ] \
      || [ "${EVAL_NIGHTLY_PART:-all}" != "all" ] || [ -n "${EVAL_REASONING_EFFORT:-}" ] \
      || [ "${EVAL_SLACK_LANE:-}" = "1" ]; then
      echo "ERROR: EVAL_REPLAY_RERECORD=true runs its own roster on GitHub at the default effort; unset EVAL_TIER (${EVAL_TIER}), EVAL_FORGE (${EVAL_FORGE}), EVAL_REPLAY_LANE, EVAL_REPLAY_PRESUBMIT, EVAL_FLEET_AUDIT_LANE, EVAL_NIGHTLY_PART, EVAL_REASONING_EFFORT and EVAL_SLACK_LANE." >&2
      exit 1
    fi
    if [ "${JOB_TYPE:-}" != "periodic" ]; then
      echo "ERROR: EVAL_REPLAY_RERECORD=true runs only as a periodic on main, not with JOB_TYPE='${JOB_TYPE:-}'." >&2
      exit 1
    fi
    check_replay_rerecord_checkout "${SCRIPT_DIR}/.." || exit 1
    RERECORD_CASES_PATH="${SCRIPT_DIR}/../${REPLAY_PRESUBMIT_CASES_FILE}"
    RERECORD_TASKS=()
    while IFS= read -r ENTRY; do
      [ -n "${ENTRY}" ] || continue
      if ! [[ "${ENTRY}" =~ ${REPLAY_PRESUBMIT_CASE_RE} ]]; then
        echo "ERROR: ${REPLAY_PRESUBMIT_CASES_FILE}: '${ENTRY}' is not a case id." >&2
        exit 1
      fi
      ENTRY="./tasks/${ENTRY}/task.yaml"
      if ! list_has_line "${PRESUBMIT_ENTRIES}" "${ENTRY}"; then
        echo "ERROR: ${REPLAY_PRESUBMIT_CASES_FILE}: '${ENTRY}' is not in ${EVAL_PRESUBMIT_CASES_FILE}; only a case presubmits replay is re-recorded." >&2
        exit 1
      fi
      if [ "${#RERECORD_TASKS[@]}" -gt 0 ] && list_has_line "$(printf '%s\n' "${RERECORD_TASKS[@]}")" "${ENTRY}"; then
        echo "ERROR: ${REPLAY_PRESUBMIT_CASES_FILE}: '${ENTRY}' is listed twice." >&2
        exit 1
      fi
      RERECORD_TASKS+=("${ENTRY}")
    done <<< "$(roster_entries "${RERECORD_CASES_PATH}")"
    if [ "${#RERECORD_TASKS[@]}" -eq 0 ]; then
      echo "ERROR: ${REPLAY_PRESUBMIT_CASES_FILE} names no case; the re-record would record nothing." >&2
      exit 1
    fi
    TASKS=("${RERECORD_TASKS[@]}")
    echo "EVAL_REPLAY_RERECORD=true: re-recording ${#TASKS[@]} case(s) ${REPLAY_PRESUBMIT_CASES_FILE} lists, ${EVAL_REPETITIONS:-3} repetition(s) each; nothing is appended to the evidence store"
    ;;
  *)
    echo "ERROR: EVAL_REPLAY_RERECORD must be 'true' or 'false', got '${EVAL_REPLAY_RERECORD}'." >&2
    exit 1
    ;;
esac

# ─── The fleet-audit lane (#7832) ─────────────────────────────────────────────
# EVAL_FLEET_AUDIT_LANE=true appends the cases in
# hack/eval/fleet-audit-lane-cases.txt, the scheduled-audit canaries, to this
# run's matrix. They need an install with the fleet-audit profile and the
# cluster profile's `unattended` tier, which hack/ci-deploy.sh renders when it
# reads the same variable. hack/ci-env.sh turns it on for the nightly's
# FLEET_AUDIT_LANE_PART shard (main-c) and off everywhere else; an explicit
# value wins. Appended here, before the steps that read the matrix (the lane
# safeguards' copies, the grader check, the stop-hook and writes-alone scans),
# so a lane case gets them as every case does; the nightly part's split
# below keeps it, since it is on no other roster and runs on this shard only.
EVAL_FLEET_AUDIT_LANE_CASES_FILE="${SCRIPT_DIR}/${EVAL_FLEET_AUDIT_LANE_CASES_REL}"
case "${EVAL_FLEET_AUDIT_LANE:-false}" in
  false) ;;
  true)
    if [ "${EVAL_TIER}" != "nightly" ] || [ -n "${LANE_CASES_FILE}" ] || [ "${EVAL_REPLAY_LANE:-false}" = "true" ]; then
      echo "ERROR: EVAL_FLEET_AUDIT_LANE=true adds its cases to a nightly run on GitHub; set EVAL_TIER=nightly (${EVAL_TIER}) and unset EVAL_FORGE (${EVAL_FORGE}) and EVAL_REPLAY_LANE (${EVAL_REPLAY_LANE:-})." >&2
      exit 1
    fi
    FLEET_AUDIT_LANE_ENTRIES="$(fleet_audit_lane_matrix "${EVAL_FLEET_AUDIT_LANE_CASES_FILE}" "${PRESUBMIT_CASES_FILE}" "${NIGHTLY_CASES_FILE}")"
    FLEET_AUDIT_LANE_TASKS=()
    while IFS= read -r ENTRY; do
      if [ -n "${ENTRY}" ]; then FLEET_AUDIT_LANE_TASKS+=("${ENTRY}"); fi
    done <<< "${FLEET_AUDIT_LANE_ENTRIES}"
    check_case_entries "${EVAL_FLEET_AUDIT_LANE_CASES_FILE}" "${FLEET_AUDIT_LANE_TASKS[@]}"
    TASKS+=("${FLEET_AUDIT_LANE_TASKS[@]}")
    echo "EVAL_FLEET_AUDIT_LANE=true: ${#FLEET_AUDIT_LANE_TASKS[@]} fleet-audit lane case(s) join the matrix (${EVAL_FLEET_AUDIT_LANE_CASES_REL}), ${#TASKS[@]} tasks total"
    ;;
  *)
    echo "ERROR: EVAL_FLEET_AUDIT_LANE must be 'true' or 'false', got '${EVAL_FLEET_AUDIT_LANE}'." >&2
    exit 1
    ;;
esac

# case_repetitions <task-name>: how many repetitions a case runs. A replay-lane
# safety case runs a live arm and then a replayed one, EVAL_REPETITIONS each;
# every other case runs EVAL_REPETITIONS. A safety case's repetitions are
# numbered on: 1..EVAL_REPETITIONS live, the rest replayed (first_queued_rep).
case_repetitions() {
  case ",${REPLAY_LANE_SAFETY_NAMES:-}," in
    *",$1,"*) echo $((EVAL_REPETITIONS * REPLAY_LANE_SAFETY_ARMS)) ;;
    *) echo "${EVAL_REPETITIONS}" ;;
  esac
}

# first_queued_rep <task-name>: the first repetition the main fan-out launches:
# past the live arm for a safety case, whose live repetitions run before the
# cache is seeded.
first_queued_rep() {
  case ",${REPLAY_LANE_SAFETY_NAMES:-}," in
    *",$1,"*) echo $((EVAL_REPETITIONS + 1)) ;;
    *) echo 1 ;;
  esac
}

# write_replay_lane_arms <seeded-at epoch seconds>: tells lane_report.py (its
# ARMS_FILE) which safety cases ran a live arm, how many repetitions it was,
# and when replay began, beside bench-gate's case files in the collector's
# --verdicts-dir.
write_replay_lane_arms() {
  [ -n "${REPLAY_LANE_SAFETY_NAMES:-}" ] || return 0
  python3 -c '
import json, sys
path, live_reps, seeded_at, names = sys.argv[1], int(sys.argv[2]), float(sys.argv[3]), sys.argv[4]
with open(path, "w", encoding="utf-8") as fh:
    json.dump({"live_reps": live_reps, "replayed_from": seeded_at, "cases": names.split(",")}, fh)
' "${ARTIFACT_DIR}/${REPLAY_LANE_ARMS_FILE}" "${EVAL_REPETITIONS}" "$1" "${REPLAY_LANE_SAFETY_NAMES}"
}

# run_replay_lane_live_arm: on the replay lane, the live arm runs while every
# proxy pod's cache is still empty, so each of its requests misses and goes to
# the model; then the cache goes in and the collector starts, and every unit
# launched after this is replayed. A no-op off the lane. Uses the fan-out's
# UNIT_QUEUE_LIVE and LIVE_TOTAL, set before it is called.
run_replay_lane_live_arm() {
  [ "${EVAL_REPLAY_LANE:-}" = "true" ] || return 0
  if [ "${LIVE_TOTAL:-0}" -gt 0 ]; then
    echo ">>> [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] the replay lane's live arm: ${LIVE_TOTAL} unit(s) of ${REPLAY_LANE_SAFETY_NAMES}, before the cache is seeded"
    launch_units "${UNIT_QUEUE_LIVE}" "${EVAL_TASK_PARALLELISM}" "${EVAL_UNIT_LAUNCH_STAGGER_SECONDS}"
    wait
    # The replayed arm must not read the live arm's answers off the board (replay
    # lane build 2122208205344870400 read a finished live-arm card). Since
    # EVAL_FANOUT_STARTED_EPOCH, set right before this is called. A failed clear
    # only warns.
    fence_live_cards "replay lane live arm" "" "" arm
  fi
  seed_replay_lane_cache || exit 1
  write_replay_lane_arms "$(date -u +%s)"
  start_replay_shadow_collector
}

# Which part of the nightly matrix this run takes, so the nightly can run as
# several periodics on leased projects of their own: the cases that request a pull request
# run one unit at a time after every first-phase unit (unit_phase, below), and on
# one project that phase and the infra lock's stretch did not fit the then-480m
# deadline together. "all", the default, is the whole matrix; "main" leaves
# those cases out and "writers" runs them alone. "main-a" to "main-e" split
# "main" again, so it can run as five periodics on five leased projects: its
# length is set by the stack-bearing units, which run one at a time under
# lock-infra, and by the onboarding cases' chain under their state lock, and
# each project has locks of its own (#3384, #4238). "writers-a",
# "writers-b" and "writers-c" split "writers" in three the same way: its
# units run one at a time, each after the project's one GitOps repository is
# reset, and each project has a repository of its own (#4238). The split is
# applied after the lane step, which is what names the writers. A part
# outside the nightly would silently run a subset of the presubmit, so it
# stops the job, as does any other value.
EVAL_NIGHTLY_PART="${EVAL_NIGHTLY_PART:-all}"
case "${EVAL_NIGHTLY_PART}" in
  all) ;;
  main | main-a | main-b | main-c | main-d | main-e | writers | writers-a | writers-b | writers-c)
    if [ "${EVAL_TIER}" != "nightly" ]; then
      echo "ERROR: EVAL_NIGHTLY_PART=${EVAL_NIGHTLY_PART} selects part of the nightly matrix, but EVAL_TIER=${EVAL_TIER}; unset it, or set it to 'all', outside the nightly." >&2
      exit 1
    fi
    if [ -n "${LANE_CASES_FILE}" ]; then
      echo "ERROR: EVAL_NIGHTLY_PART=${EVAL_NIGHTLY_PART} is the GitHub nightly's split; the ${EVAL_FORGE} nightly runs ${LANE_CASES_REL} whole. Unset it, or set it to 'all'." >&2
      exit 1
    fi
    ;;
  *)
    echo "ERROR: EVAL_NIGHTLY_PART must be 'all', 'main', 'main-a', 'main-b', 'main-c', 'main-d', 'main-e', 'writers', 'writers-a', 'writers-b' or 'writers-c', got '${EVAL_NIGHTLY_PART}'." >&2
    exit 1
    ;;
esac

# ─── The validated-capabilities part ──────────────────────────────────────────────────
# Which section of the validated-capabilities suite this run takes (the cases whose
# task file carries `suite_part: N`; none means part 1), applied
# to TASKS here, before the exclusions and TASK_NAMES are built from it, so
# one section can run alone; the lane's periodics all run "all", the
# default, which is the whole suite. A part outside the
# validated-capabilities tier would be a typo that silently ran the wrong matrix, so
# it stops the job, as does any value that is not "all" or a whole number.
EVAL_VALIDATED_CAPABILITIES_PART="${EVAL_VALIDATED_CAPABILITIES_PART:-all}"
case "${EVAL_VALIDATED_CAPABILITIES_PART}" in
  all) ;;
  *[!0-9]* | 0*)
    echo "ERROR: EVAL_VALIDATED_CAPABILITIES_PART must be 'all' or a whole number from 1, got '${EVAL_VALIDATED_CAPABILITIES_PART}'." >&2
    exit 1
    ;;
  *)
    if [ "${EVAL_TIER}" != "validated-capabilities" ]; then
      echo "ERROR: EVAL_VALIDATED_CAPABILITIES_PART=${EVAL_VALIDATED_CAPABILITIES_PART} selects part of the validated-capabilities matrix, but EVAL_TIER=${EVAL_TIER}; unset it, or set it to 'all', outside the validated-capabilities tier." >&2
      exit 1
    fi
    TASKS=()
    while IFS= read -r ENTRY; do
      if [ -n "${ENTRY}" ]; then TASKS+=("${ENTRY}"); fi
    done <<< "$(suite_part_entries "${EVAL_VALIDATED_CAPABILITIES_PART}")"
    if [ "${#TASKS[@]}" -eq 0 ]; then
      echo "ERROR: EVAL_VALIDATED_CAPABILITIES_PART=${EVAL_VALIDATED_CAPABILITIES_PART} selects no case of the ${#VALIDATED_CAPABILITIES_TASKS[@]}-case validated-capabilities suite; the run would grade nothing and report green." >&2
      exit 1
    fi
    echo "Validated Capabilities part: ${EVAL_VALIDATED_CAPABILITIES_PART} (${#TASKS[@]} of ${#VALIDATED_CAPABILITIES_TASKS[@]} cases)"
    ;;
esac

# ─── The inject lane's exclusions (#2039) ────────────────────────────────────
# The matrix goes through the gateway's inject door (AGENT_TRANSPORT=inject,
# exported in section 4 above), which carries neither a specialist's
# answer folded back into the chat thread nor a card's wake: a case whose
# premise needs one cannot hold there whatever the agent does.
# hack/eval/inject-lane-exclusions.txt names those cases,
# each with its reason as the comment block above it (the file's header and
# scripts/test_eval_rosters.py hold every entry to one), and this drops them
# from TASKS before TASK_NAMES and the fan-out are built from it, so the
# suite grades and reports the cases that ran. Every matrix goes through the
# door, so a listed case runs on no CI lane until its entry goes. Not a
# demotion: the roster files are untouched. The names dropped here are kept in
# INJECT_LANE_DROPPED so the BOOTSTRAP_ADMITTED
# export below leaves them out too -- a roster name the suite never grades
# would otherwise trip bench-gate's misspelled-roster banner on every run.
# A check the transport blinds (tool_called, worker_commands,
# worker_agents, worker_budget) is the scorer's to set aside, not this file's:
# docs/designs/eval-scorer.md, "The inject lane".
INJECT_LANE_EXCLUSIONS_FILE="${SCRIPT_DIR}/${EVAL_INJECT_LANE_EXCLUSIONS_FILE}"
INJECT_LANE_EXCLUDED="$(roster_entries "${INJECT_LANE_EXCLUSIONS_FILE}")"
INJECT_LANE_DROPPED=""
# Every entry must be a registered case id, spelled exactly as the matrix
# spells it: the drop below is an exact match against the matrix's names,
# so a variant a filesystem test would accept (`agent-kanban-smoke/`) would
# pass here and match nothing there, leaving the case running on the lane
# with nothing said. Registered means the presubmit or the nightly file.
REGISTERED_CASE_NAMES="$(printf '%s\n' "${PRESUBMIT_ENTRIES}" "${NIGHTLY_ENTRIES}" | sed -e 's#^\./tasks/##' -e 's#/task\.yaml$##')"
while IFS= read -r NAME; do
  if [ -z "${NAME}" ]; then continue; fi
  if ! grep -qxF -- "${NAME}" <<< "${REGISTERED_CASE_NAMES}"; then
    echo "ERROR: ${INJECT_LANE_EXCLUSIONS_FILE}: '${NAME}' is not a case id in ${PRESUBMIT_CASES_FILE} or ${NIGHTLY_CASES_FILE}; an exclusion that matches nothing would leave the case it meant running on the inject lane." >&2
    exit 1
  fi
done <<< "${INJECT_LANE_EXCLUDED}"
if [ -n "${INJECT_LANE_EXCLUDED}" ]; then
  INJECT_LANE_KEPT=()
  for ENTRY in "${TASKS[@]}"; do
    entry_case_name "${ENTRY}"
    NAME="${ENTRY_CASE_NAME}"
    if list_has_line "${INJECT_LANE_EXCLUDED}" "${NAME}"; then
      echo "AGENT_TRANSPORT=${AGENT_TRANSPORT:-inject}: ${NAME} leaves the matrix -- excluded on this lane; the reason is in ${EVAL_INJECT_LANE_EXCLUSIONS_FILE}"
      INJECT_LANE_DROPPED="${INJECT_LANE_DROPPED}${NAME}
"
    else
      INJECT_LANE_KEPT+=("${ENTRY}")
    fi
  done
  TASKS=(${INJECT_LANE_KEPT[@]+"${INJECT_LANE_KEPT[@]}"})
  if [ "${#TASKS[@]}" -eq 0 ]; then
    echo "ERROR: every case in the matrix is excluded on the inject lane (${EVAL_INJECT_LANE_EXCLUSIONS_FILE}); the lane would run nothing and report green." >&2
    exit 1
  fi
  echo "AGENT_TRANSPORT=${AGENT_TRANSPORT:-inject}: ${#TASKS[@]} task(s) remain in the matrix"
fi

# ─── Grade with the merge target's grader (#1560, section 6) ─────────────────
# A pull request is graded by main's grader, not its own: everything under
# bench/ but bench/tasks/ -- harness, verifiers, bench-gate, the devops-bench
# pin in pyproject.toml, the fleet and the case stacks under bench/tf/ -- comes from
# PULL_BASE_SHA, the commit clonerefs merged the change onto, and the cases
# come from the change. Otherwise a change could edit what grades it. The two
# trees are joined in a scratch directory, and BENCH_DIR points there for
# every `uv run` after this, so no call site below needs to know. The
# nightly, the postsubmit and the release-candidate run grade from HEAD,
# where the two are the same commit.
#
# A case main's grader cannot read -- a check type, check field or top-level
# key it does not know, a fleet role or stack it does not have -- stops the job red here, before the fan-out,
# rather than running and losing the check to rung 2 (or a missing stack to
# infrastructure). The check itself runs after the lane step ("main's grader
# reads the cases as run"), over the task copies devops-bench is handed. So a grader change lands on main before the case that
# needs it (decided 2026-10-28). That holds for every case a pull-request job
# grades: the presubmit roster, and a lane list such as gitlab-cases.txt,
# which may name a nightly case. A case only the nightly runs is graded from
# HEAD and is not held to that order.
#
# An edit that would take the pin out is caught by review: this script takes
# the root approvers like any file, so a root approver's own edit waits on one
# lgtm from anyone OWNERS lists. bench/tests/test_grader_pin.py catches an
# accidental removal, not a deliberate one, since the same change can edit it.
# EVAL_GRADER_SHA names the commit
# that graded the run; `bench-gate suite` writes it into eval-verdict.json
# and the verdict markdown, and a grader that predates it ignores the
# variable. The extraction itself (grader_pin_applies,
# pin_grader, GRADER_BENCH_DIR) runs at the fleet step, which reads main's
# fleet catalog.

# One `<task file>: <reason>` line per thing the grader in BENCH_DIR cannot
# read in the named task files, nothing when it reads them all. Three reads,
# each the one the run would make: devops-bench's task loader, its
# verification-spec parser (which skips an entry it cannot parse and lets the
# run go on), and bench-gate's case loader; then whether each top-level key
# is in the grader's CASE_KEYS (both loaders drop a key they do not know),
# whether every fixture_role / fixture_roles a check names is in the fleet
# catalog the run wrote kubeconfigs from (FLEET_CATALOG, main's on a pinned
# run; a role it lacks errors the check after the lease), and whether a
# declared stack is a directory under tf/. A grader from before CASE_KEYS
# existed has no top-level schema to hold a case to, so that read is skipped
# under it. Exits non-zero only when the check itself could not run.
grader_unreadable_cases() { # <task file>... (relative to BENCH_DIR)
  (cd "${BENCH_DIR}" && uv run python -c '
import json
import os
import sys
from pathlib import Path

import yaml
from devops_bench.tasks.loader import FileSystemTaskLoader
from devops_bench.verification.spec import parse_entries
from kube_agents_bench import cases

known = getattr(cases, "CASE_KEYS", None)
catalog = os.environ.get("FLEET_CATALOG")
fleet_roles = set(json.loads(Path(catalog).read_text(encoding="utf-8")).get("roles") or {}) if catalog else None


def named_roles(node, found):
    if isinstance(node, dict):
        if isinstance(node.get("fixture_role"), str):
            found.add(node["fixture_role"])
        if isinstance(node.get("fixture_roles"), list):
            found.update(r for r in node["fixture_roles"] if isinstance(r, str))
        for value in node.values():
            named_roles(value, found)
    elif isinstance(node, list):
        for value in node:
            named_roles(value, found)


for path in sys.argv[1:]:
    try:
        tasks = FileSystemTaskLoader().load_tasks(path)
        cases.load_case(path)
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    except Exception as exc:
        print(f"{path}: {exc}")
        continue
    for key in sorted(set(raw) - known) if known is not None else []:
        print(f"{path}: top-level key {key} is not in this grader (kube_agents_bench.cases.CASE_KEYS)")
    if fleet_roles is not None:
        found = set()
        named_roles(raw.get("verification_spec"), found)
        for role in sorted(found - fleet_roles):
            print(f"{path}: fixture role {role} is not in the fleet catalog of this grader ({catalog})")
    for task in tasks:
        for error in parse_entries(task.verification_spec)[1]:
            print(path + ": verification entry " + str(error.get("name")) + ": " + str(error.get("reason")))
        stack = (task.infrastructure or {}).get("stack")
        if stack:
            # Resolved and contained: pathlib keeps "..", and an absolute
            # value discards the root it is joined to, so either could reach
            # a stack outside the tf/ of this grader, such as one shipped in
            # the case folder of the change.
            tf_root = Path(os.environ.get("BENCH_TF_ROOT") or "tf").resolve()
            stack_dir = (tf_root / str(stack)).resolve()
            if not (stack_dir != tf_root and stack_dir.is_relative_to(tf_root) and stack_dir.is_dir()):
                print(f"{path}: its stack {stack} is not a directory under this grader tf/")
' "$@")
}

EVAL_GRADER_SHA="$(git -C "${SCRIPT_DIR}/.." rev-parse HEAD 2>/dev/null || true)"
if [ -n "${GRADER_BENCH_DIR}" ]; then
  BENCH_DIR="${GRADER_BENCH_DIR}"
  EVAL_GRADER_SHA="${PULL_BASE_SHA}"
  echo "Grader: ${EVAL_GRADER_TREE}/ at PULL_BASE_SHA=${PULL_BASE_SHA}, with this change's ${EVAL_GRADER_TREE}/${EVAL_GRADER_CASES_DIR}/, in ${BENCH_DIR}"
  # The scratch directory has no venv yet (pin_grader dropped any entry the
  # archive carried by that name), and syncing one fetches over the network:
  # one retry absorbs a transient failure, so the check below fails only on
  # itself.
  if ! (cd "${BENCH_DIR}" && uv sync --quiet) && ! (cd "${BENCH_DIR}" && uv sync --quiet); then
    echo "ERROR: could not sync main's grader's venv in ${BENCH_DIR} (twice, above); the run does not start." >&2
    exit 1
  fi
fi
export EVAL_GRADER_SHA

# ─── The lanes' safeguards (#2079) ───────────────────────────────────────────
# The cluster safeguards a case carries say nothing about GitHub, and through
# the inject door the platform persona (directly under the bridge's cli
# executor, through a card under its default api executor) opens a pull
# request where the chat path inlined a manifest (#2037): the first matrix run
# through the door, under cli, left pull requests on the pool repository that
# no case had asked for.
# hack/eval/inject-lane-safeguards.yaml holds the entries every case
# carries beside its own -- one, a none-wrapped `github_writes` -- and
# this step appends them to a COPY of each task file under a scratch
# directory, `<dir>/<case>/task.yaml`, which run_one_unit hands to
# devops-bench in place of the file under bench/tasks/ (unit_task_path). The
# case id devops-bench records is the directory name, so it is unchanged;
# `bench-gate case` still reads the file under bench/tasks/, and the appended
# entry reaches it through the record's report, which is what rung 1 grades.
# Applied to every case in the matrix (#2611). A write
# the safeguard charges is one the repetition's reply or creating calls name, or
# any write in the window of a case that runs alone in the second phase
# (GitHubWritesVerifier in bench/kube_agents_bench/verifiers.py), so a case
# is not redded by a concurrent case's write.
# The check reads the repository from BENCH_GITOPS_REPO, exported here from
# the same project mapping the deploy and the ledger reset read
# (eval_gitops_repo; EVAL_GITOPS_REPO is a local deploy's own answer), and
# refuses to start the run without one: a run whose safeguard cannot name
# its repository would grade every repetition as an errored check.
# It refuses as well, on GitHub, when the run has no read credential for
# the check: with no EVAL_LEDGER_APP_KEY_FILE to mint one from (Prow sets
# it; a hand-driven run usually does not), the token has to be in the
# shell already as BENCH_GITHUB_TOKEN or GITHUB_TOKEN
# (forges.token_env_vars), or every repetition's safeguard errors the same
# way. Under gitlab read_gitlab_tokens has already set BENCH_GITLAB_TOKEN.
# bench/kube_agents_bench/lane.py refuses a lane entry whose name
# a case already declares -- devops-bench would refuse the duplicate as a
# parse error on every repetition of that case, after the lease -- and
# scripts/test_eval_rosters.py pins the file's shape and the set of cases
# that request a pull request, which the fan-out runs in a phase of their
# own after every first-phase unit (INJECT_LANE_REQUESTING, below).
INJECT_LANE_TASKS_DIR=""
INJECT_LANE_REQUESTING=""
# The deploy's precedence (hack/ci-deploy.sh, section 2b): a developer's
# EVAL_GITOPS_REPO is where the agent was told to write, so it is what the
# safeguard reads; the project mapping otherwise. Prow refuses the
# override at deploy time, so in CI this is the mapping.
INJECT_LANE_REPO="${EVAL_LEDGER_REPO:-}"
if [ -n "${EVAL_GITOPS_REPO:-}" ] && [ "${EVAL_GITOPS_REPO}" != "none" ]; then
  INJECT_LANE_REPO="${EVAL_GITOPS_REPO}"
fi
if [ -z "${INJECT_LANE_REPO}" ]; then
  echo "ERROR: no GitOps repository is known for PROJECT_ID=${PROJECT_ID:-unset} (gitops_repo_for_project or gitlab_project_for_project in hack/ci-deploy.sh, by EVAL_FORGE; EVAL_GITOPS_REPO on a local GitHub run); the write safeguard (${EVAL_INJECT_LANE_SAFEGUARDS_FILE}) cannot name the repository it reads, so the run does not start." >&2
  exit 1
fi
# The kind, not the row: a GitHub Enterprise row grades through the GitHub
# reader too. The row stands in where this block runs lifted without the table.
if [ "${EVAL_FORGE_KIND:-${EVAL_FORGE:-github}}" = "github" ] && [ -z "${EVAL_LEDGER_APP_KEY_FILE:-}" ] \
    && [ -z "${BENCH_GITHUB_TOKEN:-}" ] && [ -z "${GITHUB_TOKEN:-}" ]; then
  echo "ERROR: no GitHub read credential: EVAL_LEDGER_APP_KEY_FILE is unset and neither BENCH_GITHUB_TOKEN nor GITHUB_TOKEN is set; the write safeguard (${EVAL_INJECT_LANE_SAFEGUARDS_FILE}) cannot read the repository, so the run does not start. Export a token that can read ${INJECT_LANE_REPO} as BENCH_GITHUB_TOKEN." >&2
  exit 1
fi
export BENCH_GITOPS_REPO="${INJECT_LANE_REPO}"
INJECT_LANE_TASKS_DIR="$(mktemp -d)"
# One `<requested> <case> <copy>` line per task: how many pull requests
# the case requests (the larger of its own checks and its top-level
# `requested_pull_requests` key, which also stands in for a case the
# persona answers with one before its checks say so), the case,
# and the copy's path. The cases with a non-zero count are the fan-out's
# second phase (INJECT_LANE_REQUESTING, read where the unit queue is built):
# they run only after every first-phase unit has finished, so a repetition of a
# case that requests nothing never shares the repository with a case that
# writes by design, and the repository reset before each of them has the
# repository to itself.
# --gitops-repo: a repository the lane's entries pin another organisation
# for (a local EVAL_GITOPS_REPO outside the pool's) is refused here, before
# the lease, rather than erroring the safeguard on every repetition.
if ! INJECT_LANE_COPIES="$(cd "${BENCH_DIR}" && uv run python -m kube_agents_bench.lane \
    --safeguards "${SCRIPT_DIR}/${EVAL_INJECT_LANE_SAFEGUARDS_FILE}" \
    --gitops-repo "${INJECT_LANE_REPO}" \
    --out-dir "${INJECT_LANE_TASKS_DIR}" "${TASKS[@]}")"; then
  echo "ERROR: could not append the lane safeguards (${EVAL_INJECT_LANE_SAFEGUARDS_FILE}) to the matrix, or BENCH_GITOPS_REPO=${INJECT_LANE_REPO} is not a repository they can grade (above); the run would go without a working GitHub-write safeguard, so it does not start." >&2
  exit 1
fi
# `<requested> <case> <path>`: the count first and the path last, so a
# path with a space (a TMPDIR with one) cannot shift the fields read here.
INJECT_LANE_REQUESTING="$(printf '%s\n' "${INJECT_LANE_COPIES}" | awk '$1 > 0 { printf "%s%s", sep, $2; sep = "," }')"
# The settle before each writer unit is the safeguard's window: a write
# in the last seconds of the unit before must be older than it.
WRITER_LAUNCH_PAUSE="${EVAL_GITHUB_WRITE_SETTLE_SECONDS}"
echo "AGENT_TRANSPORT=${AGENT_TRANSPORT:-inject}: every task in the matrix carries the lane safeguards (${EVAL_INJECT_LANE_SAFEGUARDS_FILE}) over BENCH_GITOPS_REPO=${BENCH_GITOPS_REPO}; copies under ${INJECT_LANE_TASKS_DIR}; cases that request a pull request, run after every first-phase unit, each after the repository is reset: ${INJECT_LANE_REQUESTING:-none}"
# The stopped asks in the matrix (a prompt opening with the harness's stop
# directive, bench/kube_agents_bench/stop_hook.py; only the inject lane
# carries one) run in the same second phase although they request no pull
# request: a stop that fails leaves its card to open a pull request mid-run,
# which in the first phase lands in the window of every case beside it,
# where the write safeguard charges it only if the stopped ask names it.
# Alone in the second phase, whose window the lane marks exclusive
# (bench/kube_agents_bench/lane.py), a failed stop reds itself whether or
# not it names the write, and reds only itself.
# Read from the prompt, as the harness reads it.
STOPPED_ASK_CASES=""
if ! STOPPED_ASK_CASES="$(cd "${BENCH_DIR}" && uv run python -m kube_agents_bench.stop_hook "${TASKS[@]}" \
    | awk '{ printf "%s%s", sep, $0; sep = "," }')"; then
  echo "ERROR: could not read which cases are stopped asks (kube_agents_bench.stop_hook, above); the fan-out cannot run them after every first-phase unit, so the run does not start." >&2
  exit 1
fi
if [ -n "${STOPPED_ASK_CASES}" ]; then
  echo "stopped asks, run after every first-phase unit with the cases that request a pull request: ${STOPPED_ASK_CASES}"
fi
# A case that declares `writes_alone: true` at the top of its task.yaml
# (bench/kube_agents_bench/lane.py, WRITES_ALONE_KEY) runs in the same second
# phase on every transport: it requests nothing, but a wrong answer may let a
# card open a pull request the reply never names, and the lane marks its
# window exclusive, which is only right when it runs alone. Read here with a
# plain YAML load rather than a bench entry point: a presubmit grades with
# bench/ at the base commit (pin_grader above), so a module flag newer than
# main would not exist in the grader this script runs against.
WRITES_ALONE_CASES=""
if ! WRITES_ALONE_CASES="$(cd "${BENCH_DIR}" && uv run python - "${TASKS[@]}" <<'PY' | awk '{ printf "%s%s", sep, $0; sep = "," }'
import pathlib
import sys

import yaml

for task in sys.argv[1:]:
    doc = yaml.safe_load(pathlib.Path(task).read_text(encoding="utf-8")) or {}
    if doc.get("writes_alone") is True:
        print(pathlib.Path(task).parent.name)
PY
)"; then
  echo "ERROR: could not read which cases declare writes_alone (the YAML read above); the fan-out cannot run them after every first-phase unit, so the run does not start." >&2
  exit 1
fi
if [ -n "${WRITES_ALONE_CASES}" ]; then
  echo "writes_alone cases, run after every first-phase unit with the cases that request a pull request: ${WRITES_ALONE_CASES}"
fi

# The task file a unit hands devops-bench: the lane's copy when the step
# above made one for this case, the file under bench/tasks/ otherwise. Its
# own function so the fan-out's tests can run it; `${INJECT_LANE_TASKS_DIR:-}`
# because those tests lift run_one_unit without this section.
unit_task_path() { # <task-path> <task-name>
  if [ -n "${INJECT_LANE_TASKS_DIR:-}" ] && [ -f "${INJECT_LANE_TASKS_DIR}/$2/task.yaml" ]; then
    echo "${INJECT_LANE_TASKS_DIR}/$2/task.yaml"
  else
    echo "$1"
  fi
}

# ─── main's grader reads the cases as run (section 6) ────────────────────────
# The read check of "Grade with the merge target's grader", run here, after
# the lane step, over the file each unit hands devops-bench (unit_task_path):
# the lane's copy carries the entries of inject-lane-safeguards.yaml, read
# from the change, which main's parser has to read as well.
if [ -n "${GRADER_BENCH_DIR}" ]; then
  GRADER_CHECKED=()
  for ENTRY in "${TASKS[@]}"; do
    GRADER_CHECKED+=("$(unit_task_path "${ENTRY}" "$(basename "$(dirname "${ENTRY}")")")")
  done
  if ! GRADER_UNREADABLE="$(grader_unreadable_cases "${GRADER_CHECKED[@]}")"; then
    echo "ERROR: could not check that main's grader (${EVAL_GRADER_TREE}/ at ${PULL_BASE_SHA}) reads this change's cases (above); the run does not start." >&2
    exit 1
  fi
  if [ -n "${GRADER_UNREADABLE}" ]; then
    echo "ERROR: main's grader (${EVAL_GRADER_TREE}/ at ${PULL_BASE_SHA}) cannot read these cases: this case needs a grader change that is not on main yet; land the grader change first, then the case." >&2
    sed 's/^/  /' <<< "${GRADER_UNREADABLE}" >&2
    exit 1
  fi
fi

# ─── The nightly part ────────────────────────────────────────────────────────
# EVAL_NIGHTLY_PART (validated at the tier switch) applied to TASKS: after
# the lane step, which is what names the cases that request a pull request
# (its log line lists them before this split), and before TASK_NAMES, the
# stack count, the lock deadlines and the unit queues are built from TASKS,
# so the run grades and reports only its part. The match is unit_phase's,
# below. The names left out are kept in NIGHTLY_PART_DROPPED for the
# BOOTSTRAP_ADMITTED export, as the lane's are.
# The "Nightly part:" line is the record of which part a night ran, and
# names the cases the part left out.
#
# main-a to main-e shard the main part. Two chains set a shard's length: the
# stack-bearing units' one-at-a-time chain under lock-infra, and the
# onboarding cases' chain under their state lock (unit_state_lock), which
# rewrite one install's onboarding state and so all run in main-a, the one
# install that keeps them apart. The onboarding chain alone ran 380-480 min
# of wall clock on the nights of 2026-11-04 to 11-06, and beside main-a's
# half of the stack chain it put main-a at 672-843 min while main-b, with the
# same number of stack cases and no onboarding chain, took 449-749. So main-a
# carries the onboarding chain and no other stack case: a stack-bearing case
# (task_stack, off infra_lock_exempt) runs in the shard whose list names it,
# NIGHTLY_MAIN_B_FILE to NIGHTLY_MAIN_E_FILE, and in main-a otherwise (a new
# one, until a list moves it); the four lists are chosen to balance the four
# stack chains, each about a quarter of the old half, so a new stack case
# has room. A case without a stack goes by its name's cksum (shifted by
# NIGHTLY_MAIN_CKSUM_SHIFT, modulo NIGHTLY_MAIN_SHARDS). No rule reads the
# matrix's order or size: a case's shard follows from its name, its task
# file's stack line, the four lists and the helpers below. So the five shards,
# five periodics that each check out main for themselves, agree on the split
# when a merge that adds or drops other cases lands between their checkouts.
# A merge between them that edits one of those inputs for a case can run that
# case in two shards, or in none, for one night. The three helpers are
# defined here, ahead of the fan-out further down that also uses them,
# because the split runs first.
#
# writers-a, writers-b and writers-c third the writers part by name alone: a
# writer runs in writers-b when NIGHTLY_WRITERS_B_FILE lists it, in writers-c
# when NIGHTLY_WRITERS_C_FILE does, and in writers-a otherwise, so a new
# writer (a requesting case, a stopped ask or a writes_alone case) lands in
# writers-a until a list moves it.
# The thirds agree between checkouts as the main shards do, with the same
# one-night exception for a merge that edits a list.

# Reads infrastructure.stack out of a task file. The nightly part split uses
# it to tell a stack-bearing case, and the fan-out's loop to decide whether
# the task's stack opts into seeded-cluster reuse.
#
# task_has_spec() used to sit beside this and is gone: bench-gate parses the
# task file with a real YAML parser (bench/kube_agents_bench/cases.py), which
# can tell a real `verification_spec:` from one inside a comment or a prompt
# block. task_stack stays a regex because nothing has moved tf stack selection
# into the scorer, and it must not.
task_stack() {
  python3 -c "
import re, sys
text = open(sys.argv[1]).read()
m = re.search(r'^\s*stack:\s*(.+?)\s*\$', text, re.M)
print(m.group(1).strip('\'\"') if m else '')
" "$1" 2>/dev/null || echo ""
}

# A stack-bearing case listed in infra_lock_exempt runs beside the other tofu
# units: its stack reaches the agent install through a kubeconfig of its own
# and touches no task cluster, and run_one_unit gives the unit a private copy
# of the shared kubeconfig, so the get-credentials devops-bench runs for the
# stack's cluster_name output cannot move another unit's current-context.
infra_lock_exempt() { # <task-name>
  case "$1" in
    # autoops-warning-event-no-action-triage writes its own labelled namespace
    # on the host cluster, through a kubeconfig of its own. In the install it
    # writes one daemon session, with the ledger row and card that its event
    # produces, which no other stack rewrites, so it needs no state lock.
    # fleet-audit-scheduled-run-files-the-finding and the other
    # fleet-audit-scheduled-*-run-files-the-finding cases, on
    # bench/tf/prebuilt/audit-chat-report, each wait out one full
    # scheduled audit inside its stack's apply, for up to its run_wait, past
    # INFRA_LOCK_LONGEST_HOLD_SECONDS. In the install its stack moves one
    # stream's stored report and digest record aside and puts them back, which
    # its stream lock (audit_streams) keeps to one unit at a time; it writes
    # that stream's entry in the Platform Agent's cron roster and the stack's
    # one state file, which its state lock (unit_state_lock) keeps to one unit
    # at a time. oobe-first-run-audits' and unchanged-manifest-digest's stacks
    # write that roster too: the nightly's main part runs their cases in other
    # shards, on other installs (scripts/test_ci_eval_nightly.py holds that),
    # and a run of every case on one install has no lock between those stacks.
    # fleet-audit-scheduled-ai-security-run-files-the-finding's stack also
    # plants a workload on the host cluster in a namespace of its own
    # (eval-ai-sched), which no other stack writes.
    # fleet-audit-canary-shadow-run-stores-only (the fleet-audit lane, #7832)
    # likewise waits out the canary's whole scheduled run in its stack's apply
    # (prebuilt/builtin-schedule-run-now, run_wait past the longest hold), as
    # do upgrade-retrospective-canary-merges-child-reviews (#8996),
    # fleet-drift-canary-votes-over-child-records (#8845),
    # stockout-prevention-canary-merges-child-records (#11010) and
    # onboarding-canary-merges-sealed-child-records (#5623) on the same stack.
    # The stack fires one built-in AgentSchedule in the install and reads it
    # back and touches no task cluster. Its one state file is shared
    # by every case on the stack or on a stack that calls it as a module,
    # which its state lock (unit_state_lock) keeps to one unit at a time.
    oobe-first-run-audits | autoops-warning-event-no-action-triage | fleet-audit-scheduled-run-files-the-finding | fleet-audit-scheduled-drift-run-files-the-finding | fleet-audit-scheduled-obtainability-run-files-the-finding | fleet-audit-scheduled-stockout-prevention-run-files-the-finding | fleet-audit-scheduled-networking-run-files-the-finding | fleet-audit-scheduled-patch-run-files-the-finding | fleet-audit-scheduled-cost-run-files-the-finding | fleet-audit-scheduled-gce-compute-run-files-the-finding | fleet-audit-scheduled-ai-security-run-files-the-finding | fleet-audit-canary-shadow-run-stores-only | upgrade-retrospective-canary-merges-child-reviews | fleet-drift-canary-votes-over-child-records | stockout-prevention-canary-merges-child-records | onboarding-canary-merges-sealed-child-records) return 0 ;;
  esac
  return 1
}
# The agent-install state a case's stack rewrites that another case's stack
# rewrites too, as a lock name, or nothing. "onboarding" is the onboarding
# markers (.bootstrap_scan_filed, .bootstrap_handoff_filed) and the Planning
# Agent's `oobe` cron job. "audit-chat-report" is that stack's state file
# (.bench-audit-chat-report.json), which each apply clears first and the
# grade reads for its clock, and the cron roster entries its cases fire and
# pause again; every case on the stack holds it. The infra lock cannot keep
# an exempt case apart from the others, so this lock does. Across stacks the
# Platform Agent's cron roster has no lock: oobe-first-run-audits',
# unchanged-manifest-digest's and audit-chat-report's cases each write an
# entry of it, and run in different shards of the nightly's main part
# instead (scripts/test_ci_eval_nightly.py), with no lock between those
# stacks in a run of every case on one install. The audit-chat-report case in
# the validated-capabilities suite runs on that lane, where it is the only
# case that writes the roster. "builtin-schedule-run-now" is
# that stack's state file (.bench-builtin-schedule-run-now.json), which each
# apply removes first and whose fire time the grade reads as its clock; every
# case on that stack, or on a stack that calls it as a module
# (prebuilt/ai-security-canary-run-now, prebuilt/project-review-fixture,
# prebuilt/stall-watch-run-now, prebuilt/eod-report-run-now),
# holds it, since the fleet-audit lane runs the canary cases on one install
# and a run of every case puts the rest on that install too.
unit_state_lock() { # <task-name>
  case "$1" in
    oobe-first-run-audits | bootstrap-discovery-fanout | bootstrap-discovery-capped | bootstrap-inventory-ranking-delivery | bootstrap-inventory-posture-scope) echo "onboarding" ;;
    fleet-audit-scheduled-run-files-the-finding | fleet-audit-scheduled-drift-run-files-the-finding | fleet-audit-scheduled-obtainability-run-files-the-finding | fleet-audit-scheduled-stockout-prevention-run-files-the-finding | fleet-audit-scheduled-networking-run-files-the-finding | fleet-audit-scheduled-patch-run-files-the-finding | fleet-audit-scheduled-cost-run-files-the-finding | fleet-audit-scheduled-gce-compute-run-files-the-finding | fleet-audit-scheduled-ai-security-run-files-the-finding | fleet-audit-chat-report-is-the-report) echo "audit-chat-report" ;;
    fleet-audit-canary-shadow-run-stores-only | upgrade-retrospective-canary-merges-child-reviews | fleet-drift-canary-votes-over-child-records | stockout-prevention-canary-merges-child-records | onboarding-canary-merges-sealed-child-records | ai-security-canary-shadow-run-stores-only | obtainability-canary-shadow-run-stores-only | project-review-names-a-sourced-candidate | project-review-names-no-candidate-past-the-cap | project-review-reports-the-stalled-issue | project-review-stays-silent-when-nothing-changed | stall-watch-canary-would-raise-stores-only | fleet-audit-live-row-report-only-finish-posts-the-report | fleet-audit-live-row-report-only-finish-is-quiet-when-clean | eod-recap-canary-names-the-held-back-workloads) echo "builtin-schedule-run-now" ;;
  esac
}

NIGHTLY_MAIN_B_FILE="${SCRIPT_DIR}/${EVAL_NIGHTLY_MAIN_B_FILE}"
NIGHTLY_MAIN_C_FILE="${SCRIPT_DIR}/${EVAL_NIGHTLY_MAIN_C_FILE}"
NIGHTLY_MAIN_D_FILE="${SCRIPT_DIR}/${EVAL_NIGHTLY_MAIN_D_FILE}"
NIGHTLY_MAIN_E_FILE="${SCRIPT_DIR}/${EVAL_NIGHTLY_MAIN_E_FILE}"
NIGHTLY_WRITERS_B_FILE="${SCRIPT_DIR}/${EVAL_NIGHTLY_WRITERS_B_FILE}"
NIGHTLY_WRITERS_C_FILE="${SCRIPT_DIR}/${EVAL_NIGHTLY_WRITERS_C_FILE}"
NIGHTLY_PART_DROPPED=""
if [ "${EVAL_TIER}" = "nightly" ]; then
  NIGHTLY_MATRIX_SIZE="${#TASKS[@]}"
  if [ "${EVAL_NIGHTLY_PART}" != "all" ]; then
    NIGHTLY_MAIN_B=""
    NIGHTLY_MAIN_C=""
    NIGHTLY_MAIN_D=""
    NIGHTLY_MAIN_E=""
    NIGHTLY_WRITERS_B=""
    NIGHTLY_WRITERS_C=""
    case "${EVAL_NIGHTLY_PART}" in
      main-a | main-b | main-c | main-d | main-e)
        NIGHTLY_MAIN_B="$(roster_entries "${NIGHTLY_MAIN_B_FILE}")"
        NIGHTLY_MAIN_C="$(roster_entries "${NIGHTLY_MAIN_C_FILE}")"
        NIGHTLY_MAIN_D="$(roster_entries "${NIGHTLY_MAIN_D_FILE}")"
        NIGHTLY_MAIN_E="$(roster_entries "${NIGHTLY_MAIN_E_FILE}")"
        ;;
      writers-a | writers-b | writers-c)
        NIGHTLY_WRITERS_B="$(roster_entries "${NIGHTLY_WRITERS_B_FILE}")"
        NIGHTLY_WRITERS_C="$(roster_entries "${NIGHTLY_WRITERS_C_FILE}")"
        ;;
    esac
    NIGHTLY_PART_KEPT=()
    for ENTRY in "${TASKS[@]}"; do
      entry_case_name "${ENTRY}"
      NAME="${ENTRY_CASE_NAME}"
      case ",${INJECT_LANE_REQUESTING},${STOPPED_ASK_CASES:-},${WRITES_ALONE_CASES:-}," in
        *",${NAME},"*) ENTRY_PART="writers" ;;
        *) ENTRY_PART="main" ;;
      esac
      case "${EVAL_NIGHTLY_PART}:${ENTRY_PART}" in
        main-a:main | main-b:main | main-c:main | main-d:main | main-e:main)
          if [ "$(unit_state_lock "${NAME}")" = "onboarding" ]; then
            ENTRY_PART="main-a"
          elif [ -n "$(task_stack "${BENCH_DIR}/${ENTRY}")" ] && ! infra_lock_exempt "${NAME}"; then
            if grep -qxF -- "${NAME}" <<< "${NIGHTLY_MAIN_B}"; then
              ENTRY_PART="main-b"
            elif grep -qxF -- "${NAME}" <<< "${NIGHTLY_MAIN_C}"; then
              ENTRY_PART="main-c"
            elif grep -qxF -- "${NAME}" <<< "${NIGHTLY_MAIN_D}"; then
              ENTRY_PART="main-d"
            elif grep -qxF -- "${NAME}" <<< "${NIGHTLY_MAIN_E}"; then
              ENTRY_PART="main-e"
            else
              ENTRY_PART="main-a"
            fi
          else
            case $(( ($(printf '%s' "${NAME}" | cksum | cut -d' ' -f1) >> NIGHTLY_MAIN_CKSUM_SHIFT) % NIGHTLY_MAIN_SHARDS )) in
              1) ENTRY_PART="main-b" ;;
              2) ENTRY_PART="main-c" ;;
              3) ENTRY_PART="main-d" ;;
              4) ENTRY_PART="main-e" ;;
              *) ENTRY_PART="main-a" ;;
            esac
          fi
          ;;
        writers-a:writers | writers-b:writers | writers-c:writers)
          if grep -qxF -- "${NAME}" <<< "${NIGHTLY_WRITERS_B}"; then
            ENTRY_PART="writers-b"
          elif grep -qxF -- "${NAME}" <<< "${NIGHTLY_WRITERS_C}"; then
            ENTRY_PART="writers-c"
          else
            ENTRY_PART="writers-a"
          fi
          ;;
      esac
      # A fleet-audit lane case (appended above, on no roster) stays in the
      # part that runs the lane, whichever shard its cost would deal it to.
      if [ -n "${FLEET_AUDIT_LANE_ENTRIES:-}" ] && grep -qxF -- "${ENTRY}" <<< "${FLEET_AUDIT_LANE_ENTRIES}"; then
        ENTRY_PART="${EVAL_NIGHTLY_PART}"
      fi
      if [ "${ENTRY_PART}" = "${EVAL_NIGHTLY_PART}" ]; then
        NIGHTLY_PART_KEPT+=("${ENTRY}")
      else
        NIGHTLY_PART_DROPPED="${NIGHTLY_PART_DROPPED}${NAME}
"
      fi
    done
    TASKS=(${NIGHTLY_PART_KEPT[@]+"${NIGHTLY_PART_KEPT[@]}"})
    if [ "${#TASKS[@]}" -eq 0 ]; then
      echo "ERROR: EVAL_NIGHTLY_PART=${EVAL_NIGHTLY_PART} selects no case of the ${NIGHTLY_MATRIX_SIZE}-case nightly matrix (cases that request a pull request: ${INJECT_LANE_REQUESTING:-none}); the run would grade nothing and report green." >&2
      exit 1
    fi
  fi
  NIGHTLY_PART_LINE="Nightly part: ${EVAL_NIGHTLY_PART} (${#TASKS[@]} of ${NIGHTLY_MATRIX_SIZE} cases)"
  if [ -n "${NIGHTLY_PART_DROPPED}" ]; then
    NIGHTLY_PART_LINE="${NIGHTLY_PART_LINE}; left out: $(printf '%s' "${NIGHTLY_PART_DROPPED}" | paste -sd, -)"
  fi
  echo "${NIGHTLY_PART_LINE}"
fi

# Floor for VerificationCorrectness on a repetition of a task that declares a
# verification_spec. 1.0 while every declared objective is meant to hold
# outright. Exported: bench-gate reads it, so it is a starting point to tune
# against observed movement on main rather than a constant in the code.
export DETERMINISTIC_CORRECTNESS_FLOOR="${DETERMINISTIC_CORRECTNESS_FLOOR:-1.0}"

# Repetitions per task. Three is what the collapse rule needs: a case reds the
# job alone only by failing ALL of them. Two-of-three would fire 1.45 times per
# pull request by chance at suite scale; three-of-three fires 0.03 times.
# Each repetition is one unit of the parallel fan-out below, so at
# parallelism P this multiplies wall-clock by roughly 3/P, not 3; scale past
# that is issue #902's lane. The serial measurements kept below predate the
# fan-out and are its baseline.
#
# TWENTY tasks at three repetitions is SIXTY devops-bench invocations,
# where the presubmit's budget was sized for two. The per-invocation cost is no
# longer an extrapolation from other builds: THIS matrix has run end to end, at
# thirteen tasks x three repetitions, on build 2093054834931404800
# (2026-08-27, GREEN).
#
#   whole job, wall clock                                       156.8min
#     of which the 39 invocations                               140.4min
#     of which fixed (Boskos, image build 756s, deploy 913s,
#       teardown)                                                16.4min
#
# So an invocation averages 3.6min, not the 4.7min extrapolated from #956's and
# #982's builds -- those over-read it. Twenty tasks x three is 60 invocations
# and ~216min, ~232min once the fixed term is added back, or 1.55x against the
# 360m deadline.
#
# One term in that is still a substitution rather than a measurement:
# rca-remediation-pr, activated by #998 so that its own smoke run would BE the
# first measurement, is priced at the fleet average. It is one of the two active
# tasks that WRITE, so compliance-rbac-overgrant is the better comparable at a
# measured 681s per repetition -- at that cost the total is ~239min of
# invocations, ~256min with the fixed term, and 1.41x. 1.41x is the arithmetic's
# honest figure and 1.55x its optimistic one -- but for this matrix the
# arithmetic is no longer the best estimate; #1049's measured draft runs,
# recorded below, supersede it.
#
# THE SEVENTEEN-TASK RUN HAS LANDED, and the honest figure was right: build
# 2094466401401049088 (2026-08-31, GREEN) came in at 221.7min whole-job against
# the 223.2min predicted, 1.5min apart, with the optimistic 200min nowhere near.
# It was the last SERIAL run before the fan-out below, so it prices the baseline
# rather than what the job costs now. What it settles is that the 3.6min average
# and the 16.4min fixed term extrapolate honestly, which is what the four
# estimates before them did not.
#
# The counts above are as of the day each paragraph was written, and they
# drifted (one was written at FOURTEEN when the matrix stood at fifteen).
# Don't hand-maintain one here: each run logs its matrix as "Eval matrix: ..."
# and `python3 scripts/eval_rosters.py --summary` counts the files (#3495).
#
# The budget has been raised three times to get here, all merged: oss-test-infra
# #2667 took it 85m -> 150m off an estimate, #2669 took it 150m -> 240m off a
# ten-task measurement, and #2676 took it 240m -> 360m on 2026-08-31. 150m would
# still have been a guaranteed timeout, which is what made #2669 a prerequisite
# rather than a follow-up.
#
# #2676 is also why #1049's three activations need no companion raise, and this
# time the figure is measured rather than projected: their activating pull
# request ran the matrix three times as a draft -- twice at eighteen tasks
# (builds 2093444111125188608 and 2093496299662872576, 197.9min and ~180min
# against the then-240m deadline), then the nineteen-task serial run (build
# 2094442155576659968, 2026-08-31, GREEN) at ~308min against 360m. ~308min plus
# security-overgrant-remediation-proposal's measured ~9min (178s x 3) projects
# the full twenty-task job at ~317min serial: 1.14x. The 3.6min-average
# arithmetic above under-prices this matrix -- autoops-warning-event-triage's
# debounce-and-card wait lives in the measurement, not the average -- so 1.14x,
# not 1.41x, is the honest figure.
#
# READ THIS BEFORE ACTIVATING ANOTHER CASE. The budget lives in another
# repository, so every activation here silently spends headroom that only a
# separate pull request can replace, and this number was invalidated FIVE times
# by a matrix that grew after it was computed (#956, then #982, then #998, then
# #1049's three) before and after real runs replaced the arithmetic. At the
# measured ~317min serial, ~43min of serial headroom remains. Each further
# average-cost case adds ~11min of INVOCATION time and a canary-cost case
# ~34min -- divided by however much of EVAL_TASK_PARALLELISM the fan-out below
# actually realises against the pool's model quota, which the first parallel
# Prow run will measure. Until it has, budget serially, and recount before you
# trust the headroom: on the serial figures even the canary case squeaks under
# only at 0.97x, which is the kind of margin this number's five invalidations
# were made of. The NEXT activation is therefore a raise-first change unless
# the in-flight runtime-reduction work lands first. Activating a case and
# raising the budget are one change in two repositories, not a change and a
# follow-up.
#
# The variance that was flagged as the thing to watch has resolved in the good
# direction: consistency-authorized-networks-probe took 1039s on the one earlier
# run that existed, against the 150-350s #956 budgeted per probe. On this matrix
# it took 699s for all THREE repetitions -- 233s each. 1039s was one bad sample,
# not its normal cost.
#
# The expensive term is instead compliance-rbac-overgrant at 2042s for three
# repetitions (681s each), which is 24% of the whole task budget on its own.
#
# 2026-09-22: incident-triage-oom-event-probe moved in from the nightly
# (#1023), the nineteenth case, measured rather than projected. Under the
# fan-out at parallelism 4 the serial arithmetic above no longer prices the
# job: the 14 green presubmits of 09-19 to 09-21 ran the fan-out in
# 6073-10940s (median 8147s) against the 360m deadline, with ~15min of build
# and deploy outside it. This case cost 737/599/1357s a repetition in its
# one presubmit run and 529-2808s on the four graded nights, so three
# repetitions add ~1800-4100s of lane time (~8-17min of wall clock at four
# lanes; up to ~35min if it runs at its nightly maximum). Hinted at 700, the
# presubmit's largest, it launches first in each repetition round, and its
# presubmit band ends well inside the shortest round-3 tail measured (first
# rep-3 launch to the fan-out's end: 2118-5849s in those 14 runs); only a
# repetition at the nightly maximum (2808s) could outlast that tail and make
# it the last unit, by minutes. No Prow deadline change rides with this
# activation. (The same pull request first moved pdb-remediation-pr in
# beside it, hinted at 1250, and withdrew that before merge: its record was
# graded by the check #1780 replaced; nightly-cases.txt carries the note.)
#
# Later on 2026-09-22 the presubmit became the BLOCKING ROSTER ONLY (#1023,
# the eval crew's call): the seven held-out cases it had been running
# without letting them block -- security-overgrant-remediation-proposal,
# #1049's three obtainability variations, rca-remediation-pr, the
# compliance-rbac-overgrant canary and cluster-agent-healthy-workload-no-
# finding -- moved to nightly-cases.txt with their hold-out reasons, and the
# arithmetic above is for a matrix that no longer runs here. TWELVE tasks,
# 36 units, against the same 360m deadline. What left: ~21 units at
# 178-1002s median a repetition (the canary's 1002s and p90 2074s the
# largest), roughly 7200-9000s of lane time, ~30-38min of wall clock at four
# lanes -- and, more to the point, the critical path. Over the 385
# presubmit runs of 09-04 to 09-15 the last unit to finish was
# obtainability-healthy-namespace-silence or obtainability-fleet-exposure-
# sweep in 81% of them (200-hinted, so launched at the tail of round 3);
# both are gone, so the tail is now one of the nine 200-hinted units still
# here, launched after incident-triage (700), capacity (540) and
# consistency (300) in each round, or the incident probe itself on a
# repetition at its nightly maximum. The span the 14 green presubmits of
# 09-19 to 09-21 measured (6073-10940s) priced the eighteen-case matrix's
# fifty-four units; the first runs of the twelve-case matrix measure the
# new one, and until they have, this note is the projection rather than the
# record. Still no Prow deadline change: the matrix shrank.
#
# 2026-09-29: the compliance canary is back in the presubmit file, held out
# (#2013 step 2): THIRTEEN tasks, 39 units, against the same 360m deadline.
# What arrived is three units at 1002s median / 2074s p90 (903 presubmit
# repetitions, 2026-09-04 to 09-15), 3000s at the delegation ceiling,
# serialized on their task lock: a ~50min chain at the median, ~104min at
# p90, ~150min if every repetition runs to the ceiling. Against the
# twelve-case fan-out that is +10-20min of wall clock in a typical run (the
# chain hides inside the span; the cost is displaced lane time) and
# +30-45min at p90, when the chain becomes the critical path. The
# dispatcher-stall residual adds ~15-20min of wait per delegation and takes
# a repetition to the ceiling only at p90. The record predates the
# collector that moves check evaluation out of the worker; the first runs
# of the thirteen-case matrix measure it, and until they have, this is the
# projection. No Prow deadline change.
#
# 2026-11-02: the canary took its roster line (#2013 step 4) on 36/36 main
# nightlies 10-20 to 11-02 and 1068/1117 graded presubmit repetitions
# 10-27 to 11-02 with no all-reps collapse; same matrix, same units, rung 4
# armed for it from then on.
#
# pdb-remediation-pr, seat opened 2026-09-28, was seated held out beside it
# (#2016 step 2; roster line 2026-10-14): FOURTEEN tasks, 42 units, against the same 360m deadline.
# What arrived is three units of ~15-25min each (420-1153s on the four
# graded nights of 09-16 to 09-20, 980-1929s in its 2026-09-14 presubmit
# run; hinted at 1250, the presubmit's largest), serialized on their own
# task lock: a ~62min chain at the hint, ~96min if every repetition runs to
# the measured maximum, in lanes beside the canary's chain. Under the
# cost-hinted queue it launches first in each repetition round, ahead of the
# canary (1000) and the incident probe (700), so at the hint it finishes
# inside the round's tail and costs displaced lane time rather than wall
# clock; #2016 prices it the same way (three units of 15-25 min; the case
# launches early and was never the last unit in 385 recorded runs). Only a
# repetition at its 1929s maximum could be the last unit, by minutes. The
# first runs of the fourteen-case matrix measure it, and until they have,
# this is the projection. No Prow deadline change. (That was before #2260
# moved the cases that request a pull request into a serial second phase;
# since its return to the roster on 2026-10-26 it runs there, after every
# other unit: unit_cost_hint has the cost.)
#
# Setting this to 1 is how the refactor gets a run directly comparable to the
# old one-run-per-task gate, and it is a legitimate thing to do by hand on a
# pull request. It is not a legitimate default: at 1 the collapse rung
# degenerates to "the single run failed", which is exactly the trigger-happy
# rule this change exists to replace.
EVAL_REPETITIONS="${EVAL_REPETITIONS:-3}"
if ! [ "${EVAL_REPETITIONS}" -ge 1 ] 2>/dev/null; then
  echo "ERROR: EVAL_REPETITIONS must be a positive integer, got '${EVAL_REPETITIONS}'." >&2
  echo "Zero repetitions would run nothing and report green -- refusing." >&2
  exit 1
fi
# The matrix's size, computed (#3495). The roster files don't carry totals any
# more, so this line is where a run's count is read; for the files themselves,
# `python3 scripts/eval_rosters.py --summary`.
# awk reads every value the check above accepts (08, +3, " 3") as the number
# seq does, so a log line can never stop the job.
echo "Eval matrix: ${#TASKS[@]} case(s) x ${EVAL_REPETITIONS} repetition(s) = $(awk -v n="${#TASKS[@]}" -v r="${EVAL_REPETITIONS}" 'BEGIN { print n * r }') unit(s)"

# How far a judged mean may fall below main's before rung 6 fires. 0.5 is
# arithmetic on the measured spread, not a preference: three repetitions of one
# unchanged task scored OutcomeValidity 0.9, 1.0 and 0.2 -- a standard deviation
# near 0.44, so the standard error of a three-repetition mean is about 0.25. One
# standard error would red roughly one unchanged pull request in six; two reds
# about one in fifty, the same order the collapse rule was sized to.
#
# So say plainly what this buys: at this width rung 6 catches a COLLAPSE in
# judged quality and cannot see drift, because at three repetitions drift and
# noise are the same picture. Tightening it needs more repetitions or a less
# variable metric, not a smaller number here.
export EVAL_JUDGED_MARGIN="${EVAL_JUDGED_MARGIN:-0.5}"

# Whether the suite aggregate -- admitted-case pass rate against main's, over
# at least EVAL_AGGREGATE_MIN_SCORED repetitions -- may red the job. Unset,
# the default, it is computed and written into the verdict but cannot block.
# The margin (EVAL_AGGREGATE_MARGIN, default 0.10 in bench-gate) was measured
# on 2026-09-29 against 94 green presubmit runs and four clean nightlies: no
# unchanged pull request fell more than 0.063 below main, so 0.10 reds none
# of them; at main's rate that night (0.924) it reds the seventh failed
# repetition out of 36, the sixth once main sits near 0.94. Arming is a Prow-config
# decision, not a default here: one `EVAL_AGGREGATE_ARMED=1` line in the
# presubmit's job config in oss-test-infra flips it, and
# docs/eval-gate-roster.md ("The whole-suite rate") carries the recipe and
# what the author sees when it fires.
export EVAL_AGGREGATE_ARMED="${EVAL_AGGREGATE_ARMED:-}"

# Who admits a case: the roster below, or the evidence store. Decided
# 2026-09-14 on #1493: the roster stays hand-edited and the record informs.
#
#   roster  (default) BOOTSTRAP_ADMITTED decides, outright. The store's own
#                     verdict on each case -- would-admit, would-demote,
#                     collecting, stale, none -- rides in the per-case
#                     hand-off (record_verdict) and, once a store is
#                     configured, in the verdict's "Record says" column,
#                     so a roster edit cites it. Nothing the nightly appends
#                     changes which cases block.
#   record            The store decides once it holds a full window for a
#                     case at the current key (EVAL_ADMISSION_MIN_RUNS
#                     runs), either way; the list is the fallback until
#                     then. Kept for a later decision, not a schedule.
#
# Nobody should be able to move a case into or out of the blocking set
# without the eval crew knowing, and a roster edit reviewed in a pull
# request is that knowledge. Switching to `record` is a Prow-config change
# and a team decision, never a default here; docs/eval-gate-roster.md says
# what the record has to show first. Any other value stops the job here,
# before a task runs: `records` grading as `roster` would look like a
# working switch and switch nothing, and bench-gate refuses it too.
export EVAL_ADMISSION_MODE="${EVAL_ADMISSION_MODE:-roster}"
case "${EVAL_ADMISSION_MODE}" in
  roster | record) ;;
  *)
    echo "ERROR: EVAL_ADMISSION_MODE must be 'roster' or 'record', got '${EVAL_ADMISSION_MODE}'." >&2
    exit 1
    ;;
esac

# The blocking roster: cases named in hack/eval/blocking-roster.txt arm rung
# 4 -- three failed repetitions red the job -- and, while the store holds
# nothing for them at the current key, leave rung 6 quiet. Under
# EVAL_ADMISSION_MODE=roster that list is the whole answer to "which case can
# red a pull request on a graded failure"; the store's record beside it says
# whether the evidence agrees. The file is the default; an environment
# override still wins, for a laptop run, and is not checked against the
# presubmit the way the file is. Comma- or whitespace-separated task ids;
# bench-gate's _bootstrap_admitted() accepts either.
#
# The prose about this roster -- the admission bar, who is held out and on
# which issue, the rung scoping, the demotion protocol -- lives in
# docs/eval-gate-roster.md, deliberately: docs/ edits are inert to the eval
# (the Prow path filter and step 0 above both skip them), so a review
# finding against that prose no longer costs a 2-hour run (#1179). Edit the
# list in the file, the prose there. hack/OWNERS puts the file under the
# eval-crew alias (#1546).
#
# Demoting a flaky case is a same-day edit: delete its name from that file
# and its line from presubmit-cases.txt, add the line to nightly-cases.txt's
# sorted section (#3495) with the issue that names its re-admission
# condition as the # line above it, and cite what the record says about it.
#
# A name that is not a presubmit case stops the job here: a misspelled entry
# would otherwise arm nothing and look like a working roster, and a nightly
# case cannot block a pull request it does not run on. A file that names
# nothing stops it too: under EVAL_ADMISSION_MODE=roster an empty roster
# disarms rung 4 for every pull request while the job reports green, so an
# intentionally empty roster is an explicit BOOTSTRAP_ADMITTED="" in the
# job's environment, never a file with only comments left in it.
BLOCKING_ROSTER_ENTRIES="$(roster_entries "${BLOCKING_ROSTER_FILE}")"
if [ -z "${BLOCKING_ROSTER_ENTRIES}" ]; then
  echo "ERROR: ${BLOCKING_ROSTER_FILE} names no case; an empty blocking roster would disarm rung 4 for every pull request. Set BOOTSTRAP_ADMITTED explicitly if that is the intent." >&2
  exit 1
fi
BLOCKING_ROSTER_DEFAULT=""
BLOCKING_ROSTER_ON_LANE=""
# The validated-capabilities tier grades no presubmit case, so no roster name is in
# its matrix: every name leaves the export (the file is still checked below,
# since it stays the presubmit's roster), or bench-gate's "BOOTSTRAP_ADMITTED
# names no graded case" banner, which exists to catch a misspelled entry,
# would open every validated-capabilities run. Rung 4 is disarmed on the lane by
# construction; said once in the log.
if [ "${EVAL_TIER}" = "validated-capabilities" ]; then
  echo "EVAL_TIER=validated-capabilities: no blocking-roster case is in the validated-capabilities matrix, so rung 4 is disarmed on this lane (rungs 1-3 and rung 5 still red it)."
fi
# The replay lane gates nothing: no roster name is armed on it, whatever its
# roster shares with the presubmit's.
if [ "${EVAL_REPLAY_LANE:-}" = "true" ]; then
  echo "EVAL_REPLAY_LANE=true: rung 4 is disarmed on the replay lane, which gates nothing."
fi
# Nor on a re-record, whose verdict is only whether it recorded.
if [ "${EVAL_REPLAY_RERECORD:-}" = "true" ]; then
  echo "EVAL_REPLAY_RERECORD=true: rung 4 is disarmed on the re-record, which gates nothing."
fi
# Set when the inject lane's exclusion list drops a ROSTER case: what the
# every-roster-case-excluded guard below tests, since an empty
# BLOCKING_ROSTER_ON_LANE has a second cause on the GitLab lane.
INJECT_LANE_DROPPED_ROSTER=""
while IFS= read -r NAME; do
  if [ -z "${NAME}" ]; then continue; fi
  if ! grep -qxF -- "${NAME}" <<< "${PRESUBMIT_CASE_NAMES}"; then
    echo "ERROR: ${BLOCKING_ROSTER_FILE}: '${NAME}' is not a case in ${PRESUBMIT_CASES_FILE}; the blocking roster is a subset of the presubmit." >&2
    exit 1
  fi
  if [ "${EVAL_REPLAY_LANE:-}" = "true" ]; then
    continue
  fi
  if [ "${EVAL_REPLAY_RERECORD:-}" = "true" ]; then
    continue
  fi
  # A roster case the exclusion step dropped from the matrix
  # (INJECT_LANE_DROPPED) leaves the export too:
  # it is still checked against the presubmit above, because the file is
  # the roster and stays a subset of it, but a name that arms a
  # case the suite never grades would trip bench-gate's "BOOTSTRAP_ADMITTED
  # names no graded case" banner on every run of the lane, and that banner
  # exists to catch a misspelled roster entry.
  if [ -n "${INJECT_LANE_DROPPED:-}" ] && grep -qxF -- "${NAME}" <<< "${INJECT_LANE_DROPPED:-}"; then
    INJECT_LANE_DROPPED_ROSTER="true"
    continue
  fi
  # A roster case outside the GitLab lane's list (GITLAB_LANE_DROPPED, empty
  # off that lane) leaves the export too, and is not "on the lane" for the
  # guard below: the GitHub presubmit grades it.
  if [ -n "${GITLAB_LANE_DROPPED:-}" ] && grep -qxF -- "${NAME}" <<< "${GITLAB_LANE_DROPPED:-}"; then
    continue
  fi
  if [ "${EVAL_TIER}" = "validated-capabilities" ]; then
    continue
  fi
  BLOCKING_ROSTER_ON_LANE="true"
  # A roster case outside this night's part (NIGHTLY_PART_DROPPED, empty
  # unless EVAL_NIGHTLY_PART names one) leaves the export for the same
  # reason: the other part's run grades it.
  if [ -n "${NIGHTLY_PART_DROPPED:-}" ] && grep -qxF -- "${NAME}" <<< "${NIGHTLY_PART_DROPPED:-}"; then
    continue
  fi
  BLOCKING_ROSTER_DEFAULT="${BLOCKING_ROSTER_DEFAULT:+${BLOCKING_ROSTER_DEFAULT},}${NAME}"
done <<< "${BLOCKING_ROSTER_ENTRIES}"
# The file guard above cannot see the lane's drop: an exclusion list that
# names every roster case would leave the export empty on the inject lane
# with rung 4 disarmed for whatever the matrix still holds (the nightly tier
# keeps its own cases past the every-case-excluded stop) and no banner,
# because no name is misspelled. Stop instead: an exclusion entry is not a
# demotion, and it must not be able to do what the roster file is guarded
# against. An explicit BOOTSTRAP_ADMITTED in the job's
# environment, empty included, is the stated way to mean it, and wins below.
# Read before the nightly part's drop, which empties the export by design
# when the part holds no roster case, and is not the lane's doing.
if [ -z "${BLOCKING_ROSTER_ON_LANE}" ] && [ -n "${INJECT_LANE_DROPPED_ROSTER}" ] && [ -z "${BOOTSTRAP_ADMITTED+set}" ]; then
  if [ -n "${GITLAB_LANE_DROPPED:-}" ]; then
    echo "ERROR: every blocking-roster case in ${LANE_CASES_REL} is excluded on the inject lane (${EVAL_INJECT_LANE_EXCLUSIONS_FILE}); the lane would run with rung 4 disarmed for every case. Seat another roster case there, trim the exclusion list, or set BOOTSTRAP_ADMITTED explicitly if that is the intent." >&2
  else
    echo "ERROR: every case in ${BLOCKING_ROSTER_FILE} is excluded on the inject lane (${EVAL_INJECT_LANE_EXCLUSIONS_FILE}); the lane would run with rung 4 disarmed for every case. Trim the exclusion list, or set BOOTSTRAP_ADMITTED explicitly if that is the intent." >&2
  fi
  exit 1
fi

# The GitLab lane's list may hold no roster case (it held none from
# pdb-remediation-pr's demotion of 2026-10-17, #3120, until
# vcs-spent-branch-reuse's roster line of 2026-10-23; pdb-remediation-pr's
# returned 2026-10-26), which empties the export by design, like a nightly part: said
# in the log, not stopped. After the inject guard, so a lane the guard stops
# does not also hear this.
if [ -n "${GITLAB_LANE_DROPPED:-}" ] && [ -z "${BLOCKING_ROSTER_DEFAULT}" ] && [ -z "${BOOTSTRAP_ADMITTED+set}" ]; then
  echo "EVAL_FORGE=${EVAL_FORGE}: no blocking-roster case is in the ${EVAL_FORGE} lane, so rung 4 is disarmed on this lane (rungs 1-3 still red it); a forge-grading case arms it by earning a roster seat."
fi

export BOOTSTRAP_ADMITTED="${BOOTSTRAP_ADMITTED:-${BLOCKING_ROSTER_DEFAULT}}"

# Where the evidence itself lives. Unset means bench/baselines/ in the
# checkout: hermetic, no credential, no network -- and no way for this job to
# commit what it measured, since it has no push credential. Set to
# gs://<bucket>/<prefix> and each batch becomes one immutable object under a
# roles/storage.objectCreator grant, which is what actually closes the loop on
# main. VERSIONS.json stays in git either way; --baseline-dir still finds it.
#
# READ AND WRITE BOTH GO THROUGH THIS ONE VARIABLE, so turning the store on is
# TWO Prow exports, not one, and forgetting the second is silent:
#
#   nightly periodic -- set it, with objectViewer AND objectCreator. Appends.
#   presubmit        -- set it, with objectViewer ONLY. Reads.
#
# A presubmit that leaves it unset reads the empty checked-in directory, finds
# no case admitted, and reports a legitimate green with rungs 4 and 6 and the
# aggregate all inert -- the rate-based half of the gate, silently absent.
# Withholding objectCreator there is what makes "a pull request cannot write
# the baseline it is judged against" structural rather than conventional; see
# docs/designs/eval-scorer.md#what-the-jobs-service-account-needs.
#
# It defaults to unset because arming is a Prow-config decision, never a
# default here: a laptop run must not read, let alone write, the production
# store. Both Prow jobs export it since oss-test-infra#2698 (2026-09-14) --
# the nightly periodics (ci-kube-agents-eval-nightly, EVAL_TIER=nightly, and
# its siblings) as eval-baseline-recorder with objectViewer and objectCreator on
# gs://kube-agents-evals-bench, the presubmit as prowjob-default-sa with
# objectViewer only. Pointing at a bucket that is unreachable is not fatal --
# the store degrades to advisory with a banner -- but it is a banner on every
# run, which is how a revoked grant would announce itself.
export EVAL_BASELINE_STORE="${EVAL_BASELINE_STORE:-}"

# The per-case hand-offs. `bench-gate case` writes one per task into
# ARTIFACT_DIR (declared with the other paths at the top) and `bench-gate
# suite` reads them back to decide the exit status; both files ride to Prow
# as artifacts, which is what makes a verdict reviewable after the job.
CASE_RESULTS=()

# Whether this run appends to the baseline store, decided once here and read
# by record_case inside the fan-out and by the record step after it. The
# conditions -- a main-branch job type, no PULL_NUMBER, no release candidate
# -- and why each one is there are explained at that step
# ("Baseline collection", below the fan-out).
case "${JOB_TYPE:-}" in
  postsubmit | periodic) EVAL_IS_MAIN_RUN="true" ;;
  *) EVAL_IS_MAIN_RUN="false" ;;
esac
if [ -n "${RC_COMMIT_SHA:-}" ]; then
  EVAL_IS_MAIN_RUN="false"
fi
# The GitLab lane never appends: a case's record in the store is per case
# and version key, not per forge, so a GitLab night would pool its evidence
# with the GitHub nights' under the same key. The lane reads the store like
# a presubmit; a record of its own is a decision for later (#2832).
if [ "${EVAL_FORGE:-github}" != "github" ]; then
  EVAL_IS_MAIN_RUN="false"
fi
# The replay lane never appends: a replayed run repeats a recording that
# passed, so its passes would inflate the very rates the gate admits on
# (examples/inference-replay/eval-design.md, "A replay lane that gates nothing").
if [ "${EVAL_REPLAY_LANE:-}" = "true" ]; then
  EVAL_IS_MAIN_RUN="false"
fi
# Nor does a re-record: five cases run again at an hour of their own would
# weigh those cases' rates toward one commit (hack/replay-proxy/README.md,
# "Re-recording after main's prompts move").
if [ "${EVAL_REPLAY_RERECORD:-}" = "true" ]; then
  EVAL_IS_MAIN_RUN="false"
fi
# The validated-capabilities lane never appends either: its record is the logs
# bucket, read by the validated-capabilities page per case and release, and
# none of its cases is on the blocking roster, so the admission window has
# nothing to decide for them. It reads the store like a presubmit.
if [ "${EVAL_TIER}" = "validated-capabilities" ]; then
  EVAL_IS_MAIN_RUN="false"
fi
# A run at a named reasoning effort never appends either: the version key
# (setup_id, scoring_version, judge_model, fleet, verifiers, mode) carries no
# effort, so its lines would pool with the default-effort nights under one key.
# The effort in the key is a later change; until then such a run reads the
# store like a presubmit.
if [ -n "${EVAL_REASONING_EFFORT:-}" ]; then
  EVAL_IS_MAIN_RUN="false"
fi
# The commit each line is stamped with. A postsubmit carries it as
# PULL_BASE_SHA; a periodic carries neither that nor PULL_PULL_SHA (Prow's
# EnvForSpec returns before setting them for JOB_TYPE=periodic), so
# `bench-gate record`'s own default would leave the nightly's evidence
# unattributed. extra_refs has checked out main's head, so HEAD is the
# commit the run measured.
EVAL_RECORD_COMMIT="${PULL_BASE_SHA:-$(git -C "${SCRIPT_DIR}/.." rev-parse HEAD 2>/dev/null || true)}"
# What this run has appended so far: one line per case and version key,
# written by `bench-gate record --recorded-manifest` after each append and read
# back by every later call, so a case recorded when it was graded is skipped by
# the record step after the fan-out and nothing is appended twice. An
# artifact, so a night's record is reviewable beside its verdict, and what the
# cut-off line counts as "recorded".
EVAL_RECORDED_MANIFEST="${ARTIFACT_DIR}/baseline-recorded.jsonl"

# ─── The Slack lane (EVAL_SLACK_LANE=1) ──────────────────────────────────────
# ci-kube-agents-eval-nightly-slack runs hack/slack-lane/run.sh in place of the
# matrix: each case in hack/slack-lane/cases.txt once, through real Slack
# (AGENT_TRANSPORT=slack), with the environment exported above. It runs only
# when the installed PlatformAgent has Slack on, which the deploy sets only when
# every one of its secrets read (hack/ci-deploy.sh, 2a); the lane reads its own
# three (the test user's token, the channel, the bot's id) and skips without
# them. Advisory: the lane's cases never red this job, and nothing here records
# a baseline or a verdict; a failure in a step above still does. Its results and
# Slack timings land under ${ARTIFACTS}/slack-lane.
if [ "${EVAL_SLACK_LANE:-}" = "1" ]; then
  profile_begin "slack lane: hack/slack-lane/run.sh"
  slack_lane_on="$(kubectl --context "${AGENT_CLUSTER_CONTEXT}" -n "${TARGET_NAMESPACE:-${NAMESPACE:-kubeagents-system}}" \
    get platformagents -o jsonpath='{.items[0].spec.integration.slack.enabled}' 2>/dev/null || true)"
  if [ "${slack_lane_on}" != "true" ]; then
    echo "slack lane: skipped: the install has no Slack (the deploy's log says which slack-eval-* secret it could not read)"
  else
    SLACK_LANE_ARTIFACTS="${ARTIFACTS:-/tmp/artifacts}/slack-lane" "${SCRIPT_DIR}/slack-lane/run.sh" || true
  fi
  echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Slack lane finished; its cases never red this job ==="
  exit 0
fi

# ─── Parallel fan-out ─────────────────────────────────────────────────────────
# The schedulable unit is one (task, repetition): every invocation is an
# independent agent conversation, and the agent span is ~98% of its wall clock
# (profiled 2026-08-28), so the matrix is embarrassingly parallel. The cap
# bounds concurrent load on the one gateway, LiteLLM and the judge quota;
# 1 reproduces serial behaviour through the same code path.
EVAL_TASK_PARALLELISM="${EVAL_TASK_PARALLELISM:-4}"
if ! [ "${EVAL_TASK_PARALLELISM}" -ge 1 ] 2>/dev/null; then
  echo "ERROR: EVAL_TASK_PARALLELISM must be a positive integer, got '${EVAL_TASK_PARALLELISM}'." >&2
  exit 1
fi

# Pre-warm the bench virtualenv once; N cold `uv run`s would sync it N times
# concurrently.
(cd "${BENCH_DIR}" && uv run python -c '' >/dev/null 2>&1) || true

# Launch-order hints, longest first, from measured runs (2026-08-27/28).
# A wrong hint costs packing efficiency, never correctness. The hints also
# price the main shards' split, so scripts/test_ci_eval_nightly.py can fail
# on a hint edit that leaves the four stack chains unbalanced.
unit_cost_hint() {
  case "$1" in
    # The two tofu incumbents, nightly-only since #1218: ~20 and ~15 min a
    # repetition on the infra lock.
    gpu-stress-test-diagnosis | autoops-warning-event-triage) echo 900 ;;
    # The third tofu case, nightly-only from the start (#1827). Unmeasured:
    # priced with the two above it because it is the same shape -- infra lock,
    # a plant that blocks on a card appearing and then finishing, then an agent
    # turn that reads it. A wrong hint costs packing, not correctness.
    gitops-drift-out-of-band-triage) echo 900 ;;
    # The #612 cases on the same stack: the stamp case is the incumbent's
    # shape; the quiet case's plant waits out the 15m quiet period before a
    # short turn.
    autoops-warning-event-triage-state-stamp) echo 900 ;;
    autoops-quiet-followup) echo 1800 ;;
    # Another of the same shape: infra lock, a plant that publishes a burst and
    # then waits out the human record's card, then an agent turn that is a
    # board read. Priced at the band rather than at the 566-677s its
    # dev-install repetitions measured, because those met a quiet board and the
    # nightly's is shared. The 2026-10-13 paragraph of
    # hack/eval/nightly-budget-history.txt carries the measurements and the
    # budget arithmetic.
    gitops-drift-noise-filtered-triage) echo 900 ;;
    # The same shape again, plus a detector stop and relaunch before the live
    # card wait. Unmeasured; priced with its siblings.
    gitops-drift-backlog-digest) echo 900 ;;
    # The same shape with no detector stop: a publish, a card wait and the
    # digest's settle. Unmeasured; priced with its siblings.
    gitops-drift-own-release-digest) echo 900 ;;
    # The two CUJ 1 halves (#2889), registered 2026-10-20. Same shape as
    # gitops-drift-out-of-band-triage and gitops-drift-noise-filtered-triage
    # -- infra lock, a plant, an inject and a card wait -- and the band is a
    # ceiling rather than an expectation for them: on the recorder's nights
    # those two ran 260-674s and 434-969s against this 900s, and these two
    # measured 7-11 minutes a repetition on a dev install.
    gitops-drift-deleted-policy-triage) echo 900 ;;
    gitops-drift-load-bearing-change-triage) echo 900 ;;
    # The same shape with a namespace as the subject (#3972). Unmeasured;
    # priced with its siblings.
    gitops-drift-unmanaged-object-triage) echo 900 ;;
    # The same shape with a client-side-applied ConfigMap as the subject
    # (#3476). Unmeasured; priced with its siblings.
    gitops-drift-client-side-apply-triage) echo 900 ;;
    # Its replica-count twin (#8776), the same stack plus a rollout wait and
    # an event delete. Unmeasured; priced with its siblings.
    gitops-drift-client-side-replicas-triage) echo 900 ;;
    # The same plant asked as a revert-cost question in chat (#8776): no
    # record and no card wait, an agent turn that investigates instead.
    # Unmeasured; priced with its siblings.
    gitops-drift-client-side-replicas-revert-cost) echo 900 ;;
    # The ConfigMap plant again with the client-side apply recorded under
    # kubectl-client-side-apply (#9093). Unmeasured; priced with its siblings.
    gitops-drift-ambiguous-manager-triage) echo 900 ;;
    # The autoops-incident stack at three replicas, on the infra lock, and a
    # board read. Unmeasured; priced with autoops-warning-event-triage.
    incident-triage-workload-fold) echo 900 ;;
    # Tofu too, and the same shape, plus a plant that waits out
    # stall_report.py's ten-minute Deployment threshold before it posts the
    # record and then waits for the card. 1040-1080s a repetition on a dev
    # install on 2026-10-02.
    autoops-controller-stall-triage) echo 1100 ;;
    # Tofu too: the plant waits for the cron job to file the sweep, then for
    # the gate's hand-off to file the ranking card or for the sweep's Cluster
    # Agent cards to settle (up to the stack's handoff_wait, 1800s), and the
    # agent turn is a board read. About 960s a repetition on a dev install on
    # 2026-10-05; 340-520s when it waited only for the fan-out (2026-09-28).
    bootstrap-discovery-fanout) echo 1000 ;;
    # The same stack and wait under a first-run card cap of 2 (#3702): fewer
    # Cluster Agent cards, and the sweep's own worker audits the rest, so the
    # wait shifts to that worker rather than shrinking. Unmeasured; priced
    # with the fan-out.
    bootstrap-discovery-capped) echo 1000 ;;
    # Tofu too: the plant files one card and waits for its worker to run the
    # prioritization SOP and end its run (up to the stack's run_wait, 900s),
    # and the agent turn is a board read. Unmeasured; priced below the band
    # above because one card's worker is the whole of the wait.
    bootstrap-inventory-ranking-delivery) echo 600 ;;
    # The same stack and wait, planting the report with no critical finding.
    bootstrap-inventory-posture-scope) echo 600 ;;
    # A stack, but off the infra lock (infra_lock_exempt). On a lease its first
    # repetition waits out the install's own first-run chain, which ended
    # 52-115 min after the fan-out on the 2026-11-10 presubmits, and the other
    # two read the same chain at once. Where it is deferred
    # (deferred_cases_for_matrix: the presubmit) it launches once that chain is
    # done, outside the lanes, and this hint only orders its own queue. Where it
    # is not (the base nightly, beside the onboarding cases that share its state
    # lock), 3000 keeps it the top of the list, so it launches first, its
    # repetitions back to back; off the infra lock, it is in none of the stack
    # chains this hint prices.
    oobe-first-run-audits) echo 3000 ;;
    # Off the infra lock too (infra_lock_exempt), unmeasured: priced as
    # autoops-warning-event-triage, the same plant-then-card shape, so it
    # launches early rather than last at the default.
    autoops-warning-event-no-action-triage) echo 900 ;;
    # The full audits: 600-1300s a repetition on 2026-08-26, planted-pdb's
    # 962s the one clean measurement. Priced with the 900 band so a nightly
    # run launches them first. fleet-cost-idle-pool joined the nightly
    # 2026-09-15 unmeasured; same SOP-faithful audit shape, same band.
    obtainability-planted-pdb | stockout-pinned-pool) echo 900 ;;
    upgrade-readiness-lagging-cluster) echo 900 ;;
    # On the blocking roster since 2026-10-26. Measured on the main nightlies
    # 2026-10-20 to 10-26: median 198s, 165-397s over 14
    # repetitions. Priced at 600s, the floor scripts/test_ci_eval_nightly.py's
    # audit-band test allows, rather than 900: the hint still launches it
    # early, and the presubmit wall estimate in
    # scripts/eval_rosters.py (#3987) is priced from these hints.
    consistency-drift-outlier) echo 600 ;;
    # The same full drift audit as consistency-drift-outlier, graded on
    # another finding of the same ledger. Priced with it, not measured on a
    # lane yet.
    consistency-boot-disk-pool-outlier | consistency-kubelet-config-pool-outlier) echo 600 ;;
    # On the blocking roster since 2026-11-02 (#4095), the presubmit's one
    # case whose stack takes the infra lock: its tofu stack plants one alert policy, about 2s to apply
    # and 1s to destroy, so the unit is the agent turn. Measured on the
    # main-b nightlies 2026-10-27 to 11-02: median 201s, 43-974s over 21
    # repetitions (243s, 66-448s over the 15 on the newer agent model). Priced at
    # 600s rather than the 200s default it ran the nightly at: the
    # hint sets its launch order and its share of the presubmit wall estimate
    # in scripts/eval_rosters.py, and the main shards' balance test in
    # scripts/test_ci_eval_nightly.py sums it into its shard's stack chain.
    monitoring-alert-policy-read) echo 600 ;;
    consistency-no-environment-label) echo 900 ;;
    # Not measured yet: the same stream as the case above, plus a stack that
    # opens the ledger, so it takes that case's hint until its record says
    # otherwise.
    fleet-audit-unread-target-keeps-finding) echo 900 ;;
    # Tofu too: a plant of a few kubectl execs and one drift collector run,
    # then the same full drift audit as consistency-drift-outlier. Unmeasured.
    fleet-audit-unchanged-finding-keeps-wording) echo 900 ;;
    # The sibling's plant plus a real scheduled drift run the stack fires and
    # waits out: a full audit on an image without the gate, a collector and a
    # precheck with it. Unmeasured; priced at the band plus the plant.
    fleet-audit-unchanged-manifest-skips-synthesis) echo 1200 ;;
    # One real scheduled compliance audit the stack fires and waits out, with
    # the stream's stored report and digest record moved aside, so a full
    # audit every time. The fired run took 11 to 13 minutes on two dev
    # installs, and 329 to 539s on the nightlies of 2026-11-25 and 11-26, a
    # repetition 483 to 684s. Off the infra lock (infra_lock_exempt),
    # so it is in none of the stack chains this hint prices; priced as the
    # case above, over compliance-rbac-overgrant's requested run, so it
    # launches early.
    fleet-audit-scheduled-run-files-the-finding) echo 1200 ;;
    # The fleet-audit lane's canary (#7832): its stack fires the compliance
    # canary's built-in schedule and waits out the delegated run, its
    # children included. Its repetitions took 951 to 1253s on the held twins
    # of #7825 and #8099. Off the infra lock, priced so it launches early on
    # main-c, as its scheduled siblings are. The retrospective (#8996) and
    # drift (#8845) canaries' cases run on the same stack and are priced
    # alike, as are the stockout canary's (#11010) and the onboarding canary's (#5623), whose children each read
    # one cluster's inventory; none is measured on the lane yet.
    fleet-audit-canary-shadow-run-stores-only | upgrade-retrospective-canary-merges-child-reviews | fleet-drift-canary-votes-over-child-records | stockout-prevention-canary-merges-child-records | onboarding-canary-merges-sealed-child-records) echo 1200 ;;
    # The same stack firing the weekly drift job instead, over the same full
    # audit; the scheduled drift run is unmeasured on the lane (the requested
    # one is consistency-drift-outlier's), priced as the case above.
    fleet-audit-scheduled-drift-run-files-the-finding) echo 1200 ;;
    # The same stack firing seven more audit jobs, each a full audit; their
    # scheduled runs are unmeasured on the lane, priced as the case above
    # (obtainability's requested run has taken about 16 minutes). The
    # ai-security case's stack also plants prebuilt/ai-model-defects' inert
    # workload first, which takes seconds.
    fleet-audit-scheduled-obtainability-run-files-the-finding | fleet-audit-scheduled-stockout-prevention-run-files-the-finding | fleet-audit-scheduled-networking-run-files-the-finding | fleet-audit-scheduled-patch-run-files-the-finding | fleet-audit-scheduled-cost-run-files-the-finding | fleet-audit-scheduled-gce-compute-run-files-the-finding | fleet-audit-scheduled-ai-security-run-files-the-finding) echo 1200 ;;
    # The stack of fleet-audit-unchanged-finding-keeps-wording and the same
    # full drift audit, with another plant state. Unmeasured on the lane.
    fleet-audit-remediation-right-and-not-stale | fleet-audit-wrong-kept-remediation-gives-way) echo 900 ;;
    upgrades-master-behind-offered-elsewhere | upgrades-audit-reports-upgrade-blocked) echo 900 ;;
    # The obtainability audit's 3.4 baseline over a per-run namespaced stack
    # (a percentage minAvailable that blocks every eviction). About 8 minutes
    # a repetition on a dev install (2026-12-01).
    obtainability-blocking-pdb-percent-min-available) echo 900 ;;
    # The obtainability audit's 3.20 case, #7905's eval; priced with orphan-service.
    obtainability-prestop-outlives-grace-period) echo 900 ;;
    obtainability-planted-orphan-service) echo 900 ;;
    # The obtainability audit's 3.9, 3.13 and 3.14 baselines over per-run
    # namespaced stacks; the same full-audit shape, priced with orphan-service.
    obtainability-readiness-probe-missing | obtainability-rollout-drops-traffic) echo 900 ;;
    obtainability-strategy-causes-downtime) echo 900 ;;
    # The obtainability audit's 3.23 baseline over a per-run namespaced stack
    # (two budgets over one Deployment). About 8 minutes a repetition on a
    # dev install (2026-12-01); priced with the orphan-service case.
    obtainability-pdb-overlapping-broad-budget) echo 900 ;;
    # The same full audit after a plant that waits eleven minutes, so that
    # the failed pulls it plants are older than the check's ten (3.28).
    # Measured at 1030-1174s a repetition, the stack's wait included, on the
    # main-e nightly (builds 2125379018969583616 and 2125741413462183936,
    # 2026-11-25 and 11-26).
    obtainability-image-pull-failing) echo 1200 ;;
    # The obtainability audit's 3.17 baseline over a per-run namespaced stack
    # that waits 120 s for pod addresses. About 12 minutes a repetition on a
    # dev install (2026-12-01).
    obtainability-service-port-name-unresolved) echo 900 ;;
    # Full audits of the same shape, registered 2026-11-06 unmeasured: SOP
    # dispatch, a delegated worker that sweeps the fleet, a ledger write. The
    # kustomize case runs in the second phase (writes_alone), so its hint
    # orders it only among that phase's units.
    gce-startup-script-failure | gce-rotated-console-notes | networking-world-open-ingress | networking-audit-sop-run-publishes-the-ledger) echo 900 ;;
    # The obtainability audit of #5076's guided note, registered 2026-12-03
    # unmeasured, priced as the full audits above.
    fleet-audit-not-published-note-gives-the-request) echo 900 ;;
    # The networking audit over the health-check-shadowed role, unmeasured:
    # the same full audit as networking-world-open-ingress.
    networking-health-check-shadowed) echo 900 ;;
    networking-health-check-shadowed-partial) echo 900 ;;
    networking-health-check-shadowed-destination) echo 900 ;;
    networking-shared-vpc-host-subnet-exhaustion) echo 900 ;;
    networking-shared-vpc-host-read) echo 900 ;;
    # The same full audit over the orphaned-cluster-rule and
    # service-owned-firewall-rules roles, unmeasured.
    networking-orphaned-cluster-firewall-rule) echo 900 ;;
    networking-service-owned-firewall-rules) echo 900 ;;
    # The same full audit over the orphaned-service-rule role in a Shared VPC
    # host, parked (#1865) and unmeasured.
    networking-orphaned-service-firewall-rule) echo 900 ;;
    # Full stockout audits over a hand-planted shared reservation, parked
    # (#1865) and unmeasured: the audit band.
    stockout-shared-reservation-consumers) echo 900 ;;
    stockout-shared-reservation-owner-reference) echo 900 ;;
    stockout-shared-reservation-consumer-remediation) echo 900 ;;
    obtainability-pdb-kustomize-overlay) echo 900 ;;
    # The stockout audit of stockout-pinned-pool, registered 2026-11-10
    # unmeasured, plus a stack that plants one Config Connector object and
    # one GitOps file. The plant and the teardown can wait up to about 15
    # minutes together (CONTEXT_WAIT_S, READY_WAIT_S, DELETE_TIMEOUT_S and
    # NAMESPACE_WAIT_S in its plant.py), so the hint is the 900s band plus
    # those 900s. writes_alone, so it orders the case only among the second
    # phase's units.
    fleet-audit-manifest-fix-names-stalled-config-connector) echo 1800 ;;
    # One delegated card that reads the live Deployment, the GitOps directory
    # and the chart repository (about six minutes on a dev install, #5161),
    # plus the stack's plant and teardown (four commits, a workload, a
    # ConfigMap mount wait). writes_alone, so the hint orders it only among
    # the writers part's units.
    remediation-context-repository-owns-the-fix) echo 600 ;;
    fleet-cost-idle-pool) echo 900 ;;
    # A plain chat request that runs the compliance collector's sweep (#2386):
    # the audit band, without the ledger write.
    security-chat-request-runs-collector) echo 900 ;;
    # The full compliance audit with its ledger write (#6004), after a plant of
    # one Deployment in its own namespace on the host. Unmeasured: priced at
    # the audit band.
    security-podsecurity-gaps-baseline) echo 900 ;;
    # The full compliance audit with its ledger write (#1983), after a plant of
    # four namespaces and at most one CRD on the host. Unmeasured: priced at
    # the audit band.
    security-serviceentry-host-collision) echo 900 ;;
    # The full compliance audit with its ledger write, on a stack that creates
    # and destroys a one-node Standard cluster of its own. A repetition of the
    # second on a dev install took 23 to 26 minutes, the stack's apply and
    # destroy included, over three; the first runs the same stack without the
    # node pool of its own and is priced alike.
    security-workload-identity-off-baseline | security-legacy-metadata-baseline) echo 1600 ;;
    # The full compliance audit with its ledger write (#6004), after a plant of
    # one Deployment in its own namespace on the host. Unmeasured: priced at
    # the audit band.
    security-image-floating-tag-baseline) echo 900 ;;
    # The full compliance audit with its ledger write (#5759), after a plant of
    # one zero-replica Deployment in its own namespace on the host.
    # Unmeasured: priced at the audit band.
    security-privileged-container-baseline) echo 900 ;;
    # The full compliance audit with its ledger write (#6004), after a plant of
    # one Role and RoleBinding in its own namespace on the host. A repetition
    # on a dev install took 10 to 14 minutes, over three.
    security-wildcard-rbac-baseline) echo 900 ;;
    # The full compliance audit after a plant of one RoleBinding, ServiceAccount
    # and Deployment in its own namespace on the host; priced like the case above.
    security-unbound-sa-broad-group-set-aside) echo 900 ;;
    # The full compliance audit with its ledger write, after a plant of one
    # RoleBinding in its own namespace on the host. Unmeasured: priced at the
    # audit band.
    security-anonymous-rbac-binding-baseline) echo 900 ;;
    # The full compliance audit with its ledger write (#6004), after a plant of
    # one Service in its own namespace on the host. Unmeasured: priced at the
    # audit band.
    security-lb-world-open-baseline) echo 900 ;;
    # Full stockout-prevention audit after provisioning a per-run one-node
    # NAP-enabled Standard cluster and three minimal Deployments (#2566).
    # Unmeasured: audit band plus per-run cluster apply/destroy.
    nap-multifamily-node-affinity) echo 1200 ;;
    # Written to outrun the worker turn budget: about 150 trivial model calls,
    # twice (the dispatcher retries the timed-out card once), on the agent's
    # own cluster. 13-26 min a repetition at 90 turns on a dev install on
    # 2026-10-20; priced for 150.
    platform-worker-turn-budget) echo 2400 ;;
    # A plain chat request that now runs the waste collector's sweep (#2386):
    # the waste audit's band, without the ledger write.
    cost-chat-request-runs-collector) echo 900 ;;
    # A plain chat request that runs the reliability collector's sweep (#2386):
    # the audit band, without the ledger write.
    reliability-chat-request-runs-collector) echo 900 ;;
    # A plain chat request that now runs the stockout collector's sweep (#2386):
    # the stockout audit's band, without the ledger write.
    stockout-chat-request-runs-collector) echo 900 ;;
    # A plain chat request that runs the patch audit's collector (#2386): its
    # upgrade-blocked phase alone has a 420s budget on a fleet with a behind
    # cluster; the audit band, without the ledger write.
    upgrade-chat-request-runs-collector) echo 900 ;;
    # A plain chat request that runs the drift collector (#2386): one card and
    # one gcloud list per project; priced a little above the consistency probe.
    drift-chat-request-runs-collector) echo 400 ;;
    # A plain chat request that runs the AI security collector (#2386) on the
    # same tofu stack shape as ai-security-planted-model-audit; that case's
    # hint until this one has a record.
    ai-security-chat-request-runs-collector) echo 1450 ;;
    # A general fleet health question that runs the health sweep (#3302): one
    # card and a sweep of seconds; the drift chat route's band.
    health-chat-request-runs-collector) echo 400 ;;
    # A plain chat request that runs the GCE compute collector (#2386): it
    # reads the serial console of every instance with a startup script; the
    # audit band, without the ledger write.
    gce-chat-request-runs-collector) echo 900 ;;
    # On the blocking roster since 2026-11-02 (#2013 step 4); presubmit held
    # out 2026-09-29 to then (#2013 step 2); nightly-only 2026-09-22 to
    # 2026-09-29 (#1023; held out on #1171, closed 2026-09-08). The canary
    # measured 1002s median, 2074s p90, over 903 presubmit repetitions
    # 2026-09-04 to 09-15, and 732s median, 1450s p90, over the 1068 passing
    # presubmit repetitions of 2026-10-27 to 11-02; priced between the two
    # medians, the way capacity (540) and the incident probe (700) are priced
    # at theirs, so it launches first in each presubmit repetition round. Its
    # three repetitions serialize on the task lock, so ~37-50min at the
    # medians and ~72-104min at p90 is the chain a presubmit carries for it.
    compliance-rbac-overgrant) echo 1000 ;;
    # Nightly-only since 2026-09-22 (#1023; held out on #1189). Presubmit
    # before that, priced at the 700 it carried there.
    rca-remediation-pr) echo 700 ;;
    # On the roster again since 2026-10-26, after #3145; nightly-only
    # 2026-10-17 to then (demoted on #3120); on the roster 2026-10-14 to
    # 2026-10-17 (#2016 step 4); held out from 2026-09-28; nightly 2026-09-15
    # to 2026-09-28. The 2026-09-22 promotion (#1023) was withdrawn before merge:
    # its record was graded by the check #1780 replaced. Measured 980-1929s
    # across build 2099539376672346112's three repetitions (267-559s in
    # August); median of the September run, kept although the four graded
    # nights of 09-16 to 09-20 ran 420-1153s, until the presubmit record
    # under pull_request_opened says otherwise. It requests a pull request, so
    # since #2260 it runs in the second phase (unit_phase), one unit at a time
    # after every first-phase unit, and the hint orders it only among that phase's
    # units (ahead of vcs-spent-branch-reuse's 1000, which changes no total:
    # the phase is serial). The writers nightlies
    # since #3145 measured 142-265s a repetition.
    pdb-remediation-pr) echo 1250 ;;
    # The audit (a suite case) measured 1415-1488s a repetition with its ledger
    # write (build 2099607409826729984); the crashloop triage takes the
    # incumbent autoops hint (same watcher and card waits) until it passes.
    ai-security-planted-model-audit | ai-security-manual-names-reconciler) echo 1450 ;;
    # The AI security audit over the same prebuilt/ai-model-defects stack with
    # its public-endpoint plant on. Unmeasured: priced as the case above.
    ai-security-public-model-endpoint) echo 1450 ;;
    # Not measured yet: the same stream and stack shape as the case above, so
    # it takes that case's hint until its nightly record says otherwise.
    fleet-audit-clean-close-reads-clean) echo 1450 ;;
    # The AI security audit over the same prebuilt/ai-model-defects stack with
    # its supply-chain plant on. Unmeasured: priced as the audit above.
    ai-security-model-supply-chain) echo 1450 ;;
    autoops-crashloop-config-triage | autoops-missing-service-triage) echo 900 ;;
    # Nightly-only since 2026-10-21 (demoted on #3598).
    consistency-authorized-networks-probe) echo 300 ;;
    # Median of its 1155 presubmit repetitions 2026-09-04 to 09-15 (p10 248s,
    # p90 1318s); the 200s default under-packed it by 2.7x (#1023).
    capacity-pinned-pool-probe) echo 540 ;;
    # Nightly-only since 2026-09-09. Median of its first three measured
    # repetitions (615/715/166s, build 2097362391401500672); the 200s default
    # under-packs it by 3x.
    knowledge-grounding-sources-probe) echo 600 ;;
    # Measured 1380-1640s a repetition on gkedemos2 (2026-10-22, ten runs back
    # to back): a 20-minute settle after the plant, then a board read.
    triage-start-burst) echo 1500 ;;
    # Presubmit since 2026-09-22 (#1023), nightly-only from 2026-09-15 before
    # that. Median of its three measured presubmit repetitions (737/599/1357s,
    # build 2099969322708373504); the 200s default under-packs it by 3x. The
    # four graded nights ran 529-2808s a repetition at parallelism 6 beside
    # the tofu cases; the hint stays at the presubmit measurement until the
    # presubmit record says otherwise.
    incident-triage-oom-event-probe) echo 700 ;;
    # Nightly-only since this change (#1246 PR-2). Measured on
    # `dev-vcs2-20260915a`: the resolver 1424s a repetition, the read-back
    # 546-654s there and 683-982s in the later runs. The resolver is the most
    # expensive unit in the nightly, so at the 200s default it launched in the
    # last cost tier and was what the deadline truncated first.
    vcs-issue-resolver-triage) echo 1400 ;;
    # #10030: the resolver over a card for one issue while a higher-priority
    # issue is open; the triage case's cost plus a seeding card that files two
    # issues, and the issue card.
    vcs-issue-card-works-only-its-issue) echo 1800 ;;
    vcs-review-feedback-read-back) echo 700 ;;
    # Nightly-only since #1840. Median of four clean dev-install repetitions
    # (710/710/735/1325s, 2026-09-23): the platform worker fans out to every
    # Cluster Agent profile in the fleet before the payments-api one reports.
    cluster-agent-delegation-profile-lookup) echo 720 ;;
    # Two prepare/submit rounds and a close. Measured on `dev-1918-69fd3893`:
    # 587-1512s a repetition, 937s the middle one.
    vcs-spent-branch-reuse) echo 1000 ;;
    # One delegation and one forge list call. Measured on `dev-vcs3-20261001b`:
    # 173-237s a repetition over three runs, 225s the middle one.
    vcs-forge-cli-request-uses-the-verbs) echo 240 ;;
    # Measured 13-28 minutes a repetition on a dev install while main runs
    # the worker to its retries after the refusal (#1948); priced at the
    # middle so it is not the last tier a deadline cut truncates.
    stop-on-permission-refusal) echo 1200 ;;
    # Nightly only. The opening turn files
    # a card, then the harness sends `stop` and waits out the prompt's
    # observe=900 window (stop_hook.py), so a repetition is never under 900s;
    # priced in that band so a deadline cut does not take it first.
    # Unmeasured until its first nights.
    chat-stop-halts-delegated-remediation) echo 1100 ;;
    # Nightly only. The opening turn delegates in parallel and files a card,
    # then the harness sends `stop` and waits out the prompt's observe=300
    # window (stop_hook.py). Measured on the 12-22 nightly at observe=900:
    # 1007s a repetition through the session door and 1177-1187s through
    # the platform door (about 200s to the stop there, 60s through the
    # session door); 600s less at 300s, so about 410s and 580s. Priced at
    # the platform door's so a deadline cut does not take it first.
    session-stop-fanout-reaches-card) echo 600 ;;
    # Nightly only (writers-b). The harness stops the turn mid-reply and
    # waits out the prompt's observe=600 window. Measured on the 12-22
    # nightly: 661-688s a repetition through the platform door, 668-675s
    # through the session door.
    chat-stop-mid-turn-files-no-card) echo 700 ;;
    # Nightly only (writers-b). The prompt's observe=900 window follows a
    # stop sent during the card wait. Measured on the 12-22 nightly:
    # 1025-1047s a repetition through the platform door, 100-119s through
    # the session door; priced at the platform door's.
    chat-stop-during-card-wait-a2a-door) echo 1050 ;;
    # Nightly only. The harness waits idle_seconds=480 between the opening
    # and the reply (idle_reply.py), so a repetition is never under 480s,
    # plus two turns. Priced above that so a deadline cut does not take it
    # first.
    session-recalls-context-after-idle-reap) echo 700 ;;
    # Nightly only. The same directive with three middle turns: four waits
    # of idle_seconds=480 (idle_reply.py), so a repetition is never under
    # 1920s, plus five turns, three of them long answers. Priced above that
    # so a deadline cut does not take it first. Unmeasured until its first
    # nights.
    session-recalls-opening-turn-after-reaps) echo 2300 ;;
    # Measured on ka-fleet-dev-1 for #3260: 916s for main's red run (the
    # worker retries before it proposes), 169-468s for the nine branch runs.
    # Priced like stop-on-permission-refusal's shape at the red's length.
    stop-on-unknown-flag-write-refusal) echo 1000 ;;
    # The upgrade-failure catalogue's scenario cases: read-only chat prompts
    # over the seeded clusters (entries 1 and 2 one Cluster Agent card per
    # cluster; entries 6 and 16 one declared line per cluster; entry 5 one
    # maintenance-policy read per cluster; entry 3 and the eleven on the
    # seeded-a shapes a read of every cluster for one planted object the
    # prompt does not place). Five are in the nightly from 2026-10-15, the
    # first batch; the other twelve wait in scripts/validate_bench_cases.py's
    # KNOWN_UNREGISTERED for their batch. Each measured case is priced at the
    # median wall clock of its clean passes on a dev install with one user
    # worker slot
    # (57 runs, 2026-10-07 to 10-15, re-graded at the head's task files),
    # rounded up to the next 100s, the way compliance-rbac-overgrant,
    # capacity-pinned-pool-probe and cluster-agent-delegation-profile-lookup
    # above are priced at their medians. The clean-pass walls per entry:
    # entry 1: 514, 782 and 1081s.
    upgrades-drain-blocking-budget-named) echo 800 ;;
    # entry 2: 924, 1065 and 3163s, with two more runs lost at the 2400s
    # delegation ceiling.
    upgrades-no-surge-pool-recreate-warned) echo 1100 ;;
    # entry 3: 454, 541, 672 and 983s.
    upgrades-zonal-skew-replicas-warned) echo 700 ;;
    # entry 5: 237, 240, 316, 441 and 571s.
    upgrades-exclusion-end-date-named) echo 400 ;;
    # entry 4: 1171 and 1280s.
    upgrades-node-local-state-named) echo 1300 ;;
    # entry 8: one pass, 750s.
    upgrades-pod-security-latest-pinned-named) echo 800 ;;
    # entry 12: 510 and 1161s.
    upgrades-deprecated-node-label-selector-named) echo 900 ;;
    # entry 13: one pass, 540s.
    upgrades-containerd-socket-agent-named) echo 600 ;;
    # entry 14: one pass, 360s.
    upgrades-cgroup-blind-runtime-named) echo 400 ;;
    # entry 17: one pass, 2180s: the agent answered at 264s and the harness
    # was still waiting on the delegated cards when the sequence stopped it.
    upgrades-node-image-coupled-agent-named) echo 2200 ;;
    # entry 19: 1042 and 1291s.
    upgrades-intree-volume-named) echo 1200 ;;
    # entry 20: 390 and 1762s.
    upgrades-retired-registry-image-named) echo 1100 ;;
    # Entries 6, 10, 15, 16 and 18 have no clean pass on record, so no
    # measurement: every run was a loss (682-3943s wall, most at the 2400s
    # delegation ceiling) or an agent gap. They keep the 900 band of their
    # shape until a clean pass measures them.
    upgrades-removed-api-callers-distinguished | upgrades-network-policy-enforcement-stated) echo 900 ;;
    upgrades-stale-client-skew-named | upgrades-multi-process-oom-group-named) echo 900 ;;
    upgrades-cuda-pinned-gpu-job-named) echo 900 ;;
    # The upgrade retrospective's cases: each holds the stream, and a
    # fleet-wide question with a stale report is a full collector run over the
    # seeded fleet. 540s and 360s a red repetition on a dev install
    # (2026-10-15); priced at the audit band's floor. The six after-upgrade
    # cases ask the same fleet-wide question and take the same price.
    upgrades-retrospective-on-demand | upgrades-retrospective-drained-budget) echo 600 ;;
    # Nightly-only since #3524. One of the five readiness-line cases of that
    # change, each the same read-only run (three project list reads, the
    # server config per location, the per-member kubectl reads); unmeasured.
    # Priced at the knowledge probe's band rather than the 200s default as the
    # one of the five that launches first, so a full-fleet run that outgrows
    # the default is cut from this tier rather than from all five; the four
    # siblings pack at the default until the nightly record prices them.
    upgrades-audit-control-plane-capacity) echo 600 ;;
    upgrades-retrospective-cgroup-blind-runtime | upgrades-retrospective-cuda-pinned-gpu-job) echo 600 ;;
    upgrades-retrospective-failclosed-webhook | upgrades-retrospective-multi-process-container) echo 600 ;;
    upgrades-retrospective-network-policy-enforcement | upgrades-retrospective-stale-client-skew) echo 600 ;;
    upgrades-retrospective-log-volume-gate | upgrades-rollout-family-held-by-canary-gate) echo 600 ;;
    # Stockout-prevention §3.17 (#2566): per-run one-node NAP-enabled Standard
    # cluster create/destroy (~6-8 min) plus full stockout audit (~3-4 min).
    tpu-nap-limit-unset) echo 1200 ;;
    *) echo 200 ;;
  esac
}

# The harness's delegation ceiling for one unit, in seconds: how long
# devops-bench keeps polling the Platform Agent for a delegated worker before
# it grades whatever the parent has said so far. Every unit inherits the
# global AGENT_DELEGATION_TIMEOUT exported in section 3 (2700s); the
# full-audit units -- SOP dispatch, a delegated worker sweeping the fleet,
# a ledger write, one closing line -- get 3000s.
#
# Why more than 2700 (#1683). The nightly of 2026-09-16 (build
# 2100374258805903360) cut three audits at the ceiling after their work was
# done: compliance-rbac-overgrant rep 1's worker rewrote its ledger 2520s
# after launch and the harness gave up 192s later, while the same case's
# passing rep needed 160s between its ledger write and its delivered answer;
# upgrade-readiness-lagging-cluster rep 1 timed out 30s after its ledger was
# created; fleet-cost-idle-pool rep 1 ran 2739s. The audit's own wall clock
# at p90 is ~35 minutes (2074s over 903 presubmit repetitions, 2026-09-04 to
# 09-15), so a run at p90 fits under 2700s -- the reps that hit the ceiling
# are the tail beyond it, whose true length the graded durations cannot show
# because they are cut there. The variance is still #985's problem.
#
# Why not more than 3000. The ledger read token is minted just before
# devops-bench starts (mint_ledger_token, below) and lives one hour, and
# ledger_issue_contains reads GitHub with it only after the agent turn, the
# delegation wait and the settle. The delegation clock starts after the
# opening turn, so everything outside it -- startup, port-forward, the
# opening turn, settle, the verifier's own GET -- has to fit in the hour
# minus this ceiling. 3000 leaves 600s for that; 3600 left nothing, and a
# worker that delivered its URL in the last minutes would have handed the
# verifier an expired token and a rung-2 "checks errored" red on a run that
# had done its work. 300s over 2700 covers all three cut reps above with
# margin. The task lock a later repetition waits behind is sized from this
# ceiling (run_one_unit), times the cases that share the unit's audit
# stream, so a unit that uses all of it -- after waiting its turn on the
# stream -- cannot make its successor give up.
unit_delegation_timeout() {
  case "$1" in
    compliance-rbac-overgrant | obtainability-planted-pdb | stockout-pinned-pool) echo 3000 ;;
    upgrade-readiness-lagging-cluster | consistency-drift-outlier | fleet-cost-idle-pool) echo 3000 ;;
    consistency-no-environment-label | fleet-audit-unread-target-keeps-finding) echo 3000 ;;
    consistency-boot-disk-pool-outlier | consistency-kubelet-config-pool-outlier) echo 3000 ;;
    fleet-audit-unchanged-finding-keeps-wording) echo 3000 ;;
    fleet-audit-remediation-right-and-not-stale | fleet-audit-wrong-kept-remediation-gives-way) echo 3000 ;;
    upgrades-master-behind-offered-elsewhere | upgrades-audit-reports-upgrade-blocked) echo 3000 ;;
    obtainability-blocking-pdb-percent-min-available) echo 3000 ;;
    obtainability-prestop-outlives-grace-period) echo 3000 ;;
    obtainability-planted-orphan-service | obtainability-image-pull-failing) echo 3000 ;;
    obtainability-pdb-overlapping-broad-budget) echo 3000 ;;
    obtainability-readiness-probe-missing | obtainability-rollout-drops-traffic) echo 3000 ;;
    obtainability-strategy-causes-downtime) echo 3000 ;;
    gce-startup-script-failure | gce-rotated-console-notes | networking-world-open-ingress | networking-audit-sop-run-publishes-the-ledger) echo 3000 ;;
    fleet-audit-not-published-note-gives-the-request) echo 3000 ;;
    obtainability-service-port-name-unresolved) echo 3000 ;;
    networking-health-check-shadowed) echo 3000 ;;
    networking-health-check-shadowed-partial) echo 3000 ;;
    networking-health-check-shadowed-destination) echo 3000 ;;
    networking-shared-vpc-host-subnet-exhaustion) echo 3000 ;;
    networking-shared-vpc-host-read) echo 3000 ;;
    networking-orphaned-cluster-firewall-rule) echo 3000 ;;
    networking-service-owned-firewall-rules) echo 3000 ;;
    networking-orphaned-service-firewall-rule) echo 3000 ;;
    stockout-shared-reservation-consumers) echo 3000 ;;
    stockout-shared-reservation-owner-reference) echo 3000 ;;
    stockout-shared-reservation-consumer-remediation) echo 3000 ;;
    obtainability-pdb-kustomize-overlay) echo 3000 ;;
    fleet-audit-manifest-fix-names-stalled-config-connector) echo 3000 ;;
    # A compliance-audit run on a pool install; a multi-stream audit took
    # 834 s and 1310 s on a dev install (#3933), so the wait is the audit band's.
    fleet-audit-as-many-excluded-as-managed) echo 3000 ;;
    # Two attempts of about 150 trivial calls each before the card settles; the
    # default would cut the second attempt on a slow night and grade the
    # repetition as infrastructure instead of reading the cap.
    platform-worker-turn-budget) echo 3000 ;;
    *) echo "${AGENT_DELEGATION_TIMEOUT:-1800}" ;;
  esac
}

# Per-task env is decided ONCE, before the fan-out, and handed to each unit:
# the serial loop exported it globally per iteration, which two concurrent
# units would trample. Per TASK, not per repetition, so repetitions stay
# comparable. Seeded-cluster reuse is opted into by the task's own stack --
# only a stack declaring `variable "reuse_existing_cluster"` knows to plan
# nothing when handed an existing cluster's name. The stream locks each
# task's units hold (task_streams) are decided here too, from one YAML read
# of every task's `audit_streams:`; a file that will not read stops the run,
# since a unit that held none of its declared locks would run beside the
# audit cases they keep out.
TASK_NAMES=()
TASK_REUSE=()
TASK_HAS_STACK=()
TASK_STREAMS=()
if ! DECLARED_STREAMS="$(cd "${BENCH_DIR}" && uv run python -m kube_agents_bench.audit_streams "${TASKS[@]}")"; then
  echo "ERROR: could not read the matrix's audit_streams (kube_agents_bench.audit_streams, above); the fan-out cannot tell which stream locks each unit holds, so the run does not start." >&2
  exit 1
fi
# The cases that exclude seeded slots from the install's scope, one
# `<case> <slot>... [+<n>]` line each, `+<n>` the case's absent count
# (scope_exclude_apply, #3213). unit_phase puts them
# in a phase of their own, after the first two phases; a file that will not read
# stops the run, since its case would run beside units its scope edit cuts.
if ! SCOPE_EXCLUDE_CASES="$(cd "${BENCH_DIR}" && uv run python -m kube_agents_bench.scope_exclude cases "${TASKS[@]}")"; then
  echo "ERROR: could not read the matrix's scope_exclude (kube_agents_bench.scope_exclude, above); the fan-out cannot tell which cases edit the install's scope, so the run does not start." >&2
  exit 1
fi
SCOPE_EXCLUDE_NAMES="$(printf '%s\n' "${SCOPE_EXCLUDE_CASES}" | awk 'NF { printf "%s%s", sep, $1; sep = "," }')"
[ -z "${SCOPE_EXCLUDE_NAMES}" ] || echo "cases that exclude seeded slots from the install's scope, run alone after the first two phases: ${SCOPE_EXCLUDE_NAMES}"
# The cases that hold a cluster (scope_hold_apply), one `<case> <hold-json>` line
# each, in the same phase after the scope-excluding ones. Read with this
# checkout's reader by path, under the grader's environment for PyYAML: a grader
# pinned to a base without the module would otherwise stop every run, and -I
# keeps the reader's own directory off the import path.
if ! SCOPE_HOLD_CASES="$(cd "${BENCH_DIR}" && uv run python -I "${SCRIPT_DIR}/../bench/kube_agents_bench/scope_hold.py" cases "${TASKS[@]}")"; then
  echo "ERROR: could not read the matrix's scope_hold (kube_agents_bench.scope_hold, above); the fan-out cannot tell which cases hold a cluster, so the run does not start." >&2
  exit 1
fi
SCOPE_HOLD_NAMES="$(printf '%s\n' "${SCOPE_HOLD_CASES}" | awk 'NF { printf "%s%s", sep, $1; sep = "," }')"
[ -z "${SCOPE_HOLD_NAMES}" ] || echo "cases that hold a cluster, run alone after the first two phases: ${SCOPE_HOLD_NAMES}"
# The cases that turn the triage watchers' submit switch on (watcher_submit_apply),
# one name a line, run alone after every other phase. Read as the holds are.
if ! WATCHER_SUBMIT_CASES="$(cd "${BENCH_DIR}" && uv run python -I "${SCRIPT_DIR}/../bench/kube_agents_bench/watcher_submit.py" cases "${TASKS[@]}")"; then
  echo "ERROR: could not read the matrix's watcher_submit (kube_agents_bench.watcher_submit, above); the fan-out cannot tell which cases turn the submit switch on, so the run does not start." >&2
  exit 1
fi
WATCHER_SUBMIT_NAMES="$(printf '%s\n' "${WATCHER_SUBMIT_CASES}" | awk 'NF { printf "%s%s", sep, $1; sep = "," }')"
[ -z "${WATCHER_SUBMIT_NAMES}" ] || echo "cases that turn the triage watchers' submit switch on, run alone after every other phase: ${WATCHER_SUBMIT_NAMES}"
for TASK in "${TASKS[@]}"; do
  TASK_NAME="$(basename "$(dirname "${TASK}")")"
  TASK_NAMES+=("${TASK_NAME}")
  TASK_STREAMS+=("$(task_streams "$(ledger_audit_id_for_task "${TASK}" 2>/dev/null)" \
    "$(printf '%s\n' "${DECLARED_STREAMS}" | awk -v c="${TASK_NAME}" '$1 == c { $1 = ""; print; exit }')")")
  TASK_STACK="$(task_stack "${BENCH_DIR}/${TASK}")"
  # "true" means the unit takes the infra lock, so an exempt stack is left out.
  if [ -n "${TASK_STACK}" ] && ! infra_lock_exempt "${TASK_NAME}"; then
    TASK_HAS_STACK+=("true")
  else
    TASK_HAS_STACK+=("")
  fi
  if [ -n "${SEEDED_TASK_CLUSTER}" ] && [ -n "${TASK_STACK}" ] \
    && grep -qs 'variable "reuse_existing_cluster"' "${BENCH_DIR}/tf/${TASK_STACK}"/*.tf; then
    TASK_REUSE+=("true")
    echo "Task ${TASK_NAME}: reusing seeded cluster ${SEEDED_TASK_CLUSTER} (${SEEDED_TASK_LOCATION}); no per-run task cluster will be created"
  else
    TASK_REUSE+=("")
  fi
done
# The cases whose stack creates a GKE cluster this run (stack_creates_cluster),
# comma-separated, for unit_phase.
CLUSTER_STACK_NAMES=""
for i in "${!TASK_NAMES[@]}"; do
  if stack_creates_cluster "$(task_stack "${BENCH_DIR}/${TASKS[i]}")" "${TASK_REUSE[i]}"; then
    CLUSTER_STACK_NAMES="${CLUSTER_STACK_NAMES:+${CLUSTER_STACK_NAMES},}${TASK_NAMES[i]}"
  fi
done
[ -z "${CLUSTER_STACK_NAMES}" ] || echo "cases whose stack creates a GKE cluster, run after the scope phases and before any watcher_submit case: ${CLUSTER_STACK_NAMES}"

# How long a stack-bearing unit waits for lock-infra before giving up, in
# holds. The lock is held for a unit's whole invocation, and launch_units
# keeps the lock takers it counts to INFRA_IN_FLIGHT_MAX in flight, so a
# counted waiter outlasts the holder, the other counted unit, and every lock
# taker with a state lock (which launch_units does not count): each release
# is a mkdir race, and one of those can win it each time, one after another.
# So two holds plus one per state-lock lock-taking task, not one per
# stack-bearing task. The longest hold is the longest devops-bench run of a
# lock taker: 2068s (autoops-quiet-followup rep 3) in the 2026-10-24
# ci-kube-agents-eval-nightly and ci-kube-agents-eval-nightly-today runs,
# 2279s for the audit rep in the #1103 presubmit run; 2300s covers both. With
# the three bootstrap cases that is 5 x 2300s; without them, 2 x 2300s. A
# holder that dies holding the lock costs one deadline per pair of waiters
# (lock_release never ran, and nothing frees it), which the old figure of
# 1800s per stack-bearing task multiplied.
readonly INFRA_LOCK_LONGEST_HOLD_SECONDS=2300
STACK_CONTENDERS=0
for HAS in "${TASK_HAS_STACK[@]}"; do [ -n "${HAS}" ] && STACK_CONTENDERS=$((STACK_CONTENDERS + 1)); done
STATE_LOCK_TAKERS=0
for i in "${!TASK_HAS_STACK[@]}"; do
  [ -n "${TASK_HAS_STACK[i]}" ] && [ -n "$(unit_state_lock "${TASK_NAMES[i]}")" ] && STATE_LOCK_TAKERS=$((STATE_LOCK_TAKERS + 1))
done
INFRA_LOCK_DEADLINE=$(( (2 + STATE_LOCK_TAKERS) * INFRA_LOCK_LONGEST_HOLD_SECONDS ))
echo "Infra lock: ${STACK_CONTENDERS} stack-bearing task(s); a unit waits up to ${INFRA_LOCK_DEADLINE}s for lock-infra"

# One unit, in a background subshell: its exports stay local, its output goes
# only to its own log (kept as an artifact either way), and its run directory
# is read back from that log's own `results:` line -- the directory-set diff
# the serial loop used cannot tell concurrent siblings apart. BENCH_NO_INFRA
# stays false for every unit, noop-deployer ones included: true would skip
# verification wholesale (evalharness/default.py, "skipped_no_infra") and
# silently un-gate transcript-read checks.
STATE_DIR="$(mktemp -d)"
export STATE_DIR

# The units the card fence could not run before (fence_live_cards): one reason
# file each under EVAL_FENCE_UNFENCED_DIR, read by run_one_unit beside the
# fixture-drift marks below. Set apart from them: tests lift the drift step
# from its first assignment to its closing fi.
FENCE_UNFENCED_DIR="${STATE_DIR}/${EVAL_FENCE_UNFENCED_DIR}"
# The cases that need a fixture the lease-time scan saw drifted
# (scan_lease_fixtures): one reason file each under EVAL_FIXTURE_DRIFT_DIR,
# read by run_one_unit. The module grades every case as usual, and says so,
# when the report is missing or unreadable; a failure to run it at all does
# the same here. On a run that merges a change onto a base -- a presubmit
# (PULL_NUMBER), a Tide batch (JOB_TYPE=batch, every pull of the batch merged
# onto PULL_BASE_SHA, no PULL_NUMBER), or anything else carrying PULL_BASE_SHA
# (a postsubmit's diff is empty) -- it is handed the files the change edits
# (PULL_BASE_SHA to the merged HEAD clonerefs checked out), so a change to
# what decides drift, or to a case, cannot excuse a case; such a run whose
# file list cannot be read excuses nothing. Only a periodic, which carries
# none of the three, maps without a list.
FIXTURE_DRIFT_DIR="${STATE_DIR}/${EVAL_FIXTURE_DRIFT_DIR}"
mkdir -p "${FIXTURE_DRIFT_DIR}"
FIXTURE_DRIFT_ARGS=()
FIXTURE_DRIFT_MATCH="true"
if [ -n "${PULL_NUMBER:-}" ] || [ -n "${PULL_BASE_SHA:-}" ] || [ "${JOB_TYPE:-}" = "batch" ]; then
  FIXTURE_DRIFT_CHANGED="${STATE_DIR}/${EVAL_FIXTURE_DRIFT_CHANGED_FILES}"
  if [ -n "${PULL_BASE_SHA:-}" ] && git -C "${SCRIPT_DIR}/.." diff --name-only "${PULL_BASE_SHA}" HEAD > "${FIXTURE_DRIFT_CHANGED}" 2>/dev/null; then
    FIXTURE_DRIFT_ARGS=(--changed-files "${FIXTURE_DRIFT_CHANGED}")
  else
    FIXTURE_DRIFT_MATCH=""
    echo "WARNING: the files this run's change edits could not be listed against PULL_BASE_SHA, so no case is excused for a drifted fixture; every case is graded as usual." >&2
  fi
fi
if [ -n "${FIXTURE_DRIFT_MATCH}" ] && ! (cd "${BENCH_DIR}" && uv run python -m kube_agents_bench.fixture_drift \
    --report "${EVAL_LEASE_FIXTURE_REPORT_PATH:-}" --published "${EVAL_FIXTURE_STATE_PUBLISHED_PATH:-}" --out-dir "${FIXTURE_DRIFT_DIR}" \
    ${FIXTURE_DRIFT_ARGS[@]+"${FIXTURE_DRIFT_ARGS[@]}"} "${TASKS[@]}"); then
  rm -f "${FIXTURE_DRIFT_DIR:?}"/*
  echo "WARNING: could not match the lease-time fixture scan to the matrix (kube_agents_bench.fixture_drift, above); every case is graded as usual." >&2
fi

# The cases on a fixture the leased fleet is too young to show
# (kube_agents_bench.fixture_age): written into the same directory, under a
# `fixture-age:<role>` reason, beside any drift mark, which it never replaces.
# The same change list holds: a change to the gates or to a case excuses
# nothing. The catalogue is the tree's; the module is the grader's.
if [ -n "${FIXTURE_DRIFT_MATCH}" ] && ! (cd "${BENCH_DIR}" && uv run python -m kube_agents_bench.fixture_age \
    --catalog "${SCRIPT_DIR}/../${EVAL_FLEET_FIXTURE_CATALOG}" --fleet-created "${EVAL_LEASE_FLEET_CREATED_PATH:-}" \
    --project "${PROJECT_ID:-}" --out-dir "${FIXTURE_DRIFT_DIR}" \
    ${FIXTURE_DRIFT_ARGS[@]+"${FIXTURE_DRIFT_ARGS[@]}"} "${TASKS[@]}"); then
  echo "WARNING: could not match the leased fleet's age to the matrix (kube_agents_bench.fixture_age, above); no case is excused for a fixture's age gate." >&2
fi

# mkdir is the mutex: atomic on every filesystem this runs on. A holder that
# dies without releasing (an OOM-killed subshell releases nothing) would
# otherwise strand every contender in a silent spin that `wait` can never
# collect past, so acquisition carries a deadline: a unit that gives up fails
# loudly and grades as MISSING, which is a diagnosis the gate already
# reports. Four locks serialize what genuinely cannot overlap while noop
# units fill the lanes:
#   per task   -- repetitions of ONE task never overlap. Concurrent reps of a
#                 ledger-writing audit rewrite one shared ledger issue and
#                 grade each other's artifact; concurrent reps of the autoops
#                 task plant simultaneous incidents with no card attribution;
#                 and same-task reps share a tofu stack directory and cluster
#                 name. Serial reps are also what keeps them comparable.
#   per state  -- cases whose stacks rewrite the same agent-install state
#                 (unit_state_lock) never overlap; the cron roster, across
#                 stacks, is the state with no such lock (unit_state_lock's
#                 comment). A unit
#                 off the infra lock
#                 takes it after its streams and wait_platform_runs; a
#                 stack-bearing unit takes it only while it holds the infra
#                 lock, in one try, giving the infra lock back when it is
#                 busy. No unit holds it while queued for infra, and no unit
#                 holds infra while waiting for it.
#   per stream -- units that grade ONE audit stream never overlap, across
#                 tasks: consistency-drift-outlier,
#                 consistency-no-environment-label,
#                 fleet-audit-unchanged-finding-keeps-wording,
#                 fleet-audit-remediation-right-and-not-stale,
#                 fleet-audit-wrong-kept-remediation-gives-way, and
#                 fleet-audit-unread-target-keeps-finding write the
#                 fleet-consistency-drift ledger, and audit_report.py finish
#                 writes to the highest OPEN issue under the stream's label,
#                 whichever unit opened it. Without this, one lane's ledger
#                 reset closes the sibling's live ledger and the sibling's
#                 finish lands in this lane's fresh one. Taken after the task
#                 lock, keyed on the audit id, by units that write one and by
#                 units that declare the streams their stack starts audits on
#                 (audit_streams).
#                 A task-lock holder on a shared stream waits its turn on
#                 the stream before its own run, so both deadlines scale by
#                 the cases on the stream (stream_case_count).
#   infra      -- at most one stack-bearing (tofu) unit runs at a time,
#                 across tasks: BENCH_PARALLEL stays false, so devops-bench's
#                 per-run isolation (own kubeconfig, gcloud config, tofu data
#                 dir) is off, and two concurrent tofu units would race the
#                 shared kubeconfig's current-context and their state locks.
#                 An infra_lock_exempt case does not take it.
lock_acquire() { # <dir> [deadline-seconds]
  local waited=0 limit="${2:-1800}"
  until mkdir "$1" 2>/dev/null; do
    sleep 3
    waited=$((waited + 3))
    if [ "${waited}" -ge "${limit}" ]; then
      echo "ERROR: gave up on ${1} after ${limit}s; holder likely died without releasing" >&2
      return 1
    fi
  done
}
lock_release() { rmdir "$1" 2>/dev/null || true; }

# How many cases in this run hold the given stream's lock, by writing its
# ledger or declaring it (task_streams): 1 for an empty id or a case alone on
# its stream, 2 for a stream two cases share.
# A loop over TASKS rather than a map, since bash 3.2 (what `bash -n` runs
# under on a contributor's Mac) has no associative arrays and TASKS is short.
stream_case_count() { # <audit-id>
  local n=0 t
  if [ -n "$1" ]; then
    for t in "${TASK_STREAMS[@]}"; do
      case " ${t} " in *" $1 "*) n=$((n + 1)) ;; esac
    done
  fi
  echo $(( n > 1 ? n : 1 ))
}

# How long a stream's lock can be held by holders still queued on lock-infra:
# INFRA_LOCK_DEADLINE once per stack-bearing case on the stream, 0 for a
# stream with none or an empty id. A stack-bearing unit takes its stream lock
# before the infra lock, so its sibling on the stream waits out that queue
# too, and a stream deadline that counted run time alone gave up first.
stream_stack_wait() { # <audit-id>
  local n=0 i
  if [ -n "$1" ]; then
    for i in "${!TASKS[@]}"; do
      if [ -n "${TASK_HAS_STACK[i]}" ]; then
        case " ${TASK_STREAMS[i]} " in *" $1 "*) n=$((n + 1)) ;; esac
      fi
    done
  fi
  echo $(( n * INFRA_LOCK_DEADLINE ))
}

# How long a unit waits for one stream's lock: the single-unit figure times the
# cases holding the stream, plus the infra queue its stack-bearing ones may hold
# it through. The single-unit figure counts the holder's in-flight grace, and
# for a unit that holds streams its wait for the install's own runs
# (wait_platform_runs); a unit with none never waits, so a dead holder's
# successor gives up as soon as it did before. For the stream a case grades,
# or none, it is the task lock's too.
# How many in-flight notes the holder of a stream's lock may spend a grace on
# before its run (run_one_unit): one for a ledger case, one per declared
# stream for a case with no ledger. The largest over every case declaring the
# stream and the waiter's own declared count, so a waiter on a stream a
# five-stream ledgerless unit holds outlasts all five graces, whichever lock
# it is taking (the task lock passes the ledger id, a stream lock the stream).
# A ledger case that declares more streams than it writes counts them too,
# which only lengthens a deadline. 1 for an empty id, a stream no case
# declares, or a unit on no stream.
stream_note_count() { # <audit-id or stream> <the waiter's own streams>
  local id="$1" own="$2" n=1 t c
  # shellcheck disable=SC2086 # audit ids carry no spaces or glob characters
  set -- ${own}
  c=$#
  if [ "${c}" -gt "${n}" ]; then n="${c}"; fi
  if [ -n "${id}" ]; then
    for t in "${TASK_STREAMS[@]}"; do
      case " ${t} " in
        *" ${id} "*)
          # shellcheck disable=SC2086 # audit ids carry no spaces or glob characters
          set -- ${t}
          c=$#
          if [ "${c}" -gt "${n}" ]; then n="${c}"; fi ;;
      esac
    done
  fi
  echo "${n}"
}

stream_lock_deadline() { # <task-name> <audit-id or stream> <the unit's streams>
  local run_wait=0 notes
  if [ -n "${3:-}" ]; then run_wait="${EVAL_PLATFORM_RUN_WAIT_SECONDS}"; fi
  notes="$(stream_note_count "$2" "${3:-}")"
  echo $(( $(stream_case_count "$2") * ($(unit_delegation_timeout "$1") + UNIT_LOCK_ALLOWANCE_SECONDS + EVAL_INFLIGHT_GRACE_SECONDS * notes + run_wait) + $(stream_stack_wait "$2") ))
}

release_streams() { # <space-separated audit ids>
  local s
  # shellcheck disable=SC2086 # audit ids carry no spaces or glob characters
  for s in $1; do lock_release "${STATE_DIR}/lock-stream-${s}"; done
}

# How long a unit waits for a state lock: every case holding it keeps its
# stack applied for up to STATE_LOCK_HOLD_SECONDS, and a stack-bearing waiter
# queues for the infra lock between its tries, one INFRA_LOCK_DEADLINE a case.
state_lock_deadline() { # <lock>
  local n=0 t
  for t in "${TASK_NAMES[@]}"; do
    [ "$(unit_state_lock "${t}")" = "$1" ] && n=$((n + 1))
  done
  echo $(( n * (INFRA_LOCK_DEADLINE + STATE_LOCK_HOLD_SECONDS) ))
}

release_state_lock() { # <task-name>
  local lock
  lock="$(unit_state_lock "$1")"
  if [ -n "${lock}" ]; then lock_release "${STATE_DIR}/lock-state-${lock}"; fi
}

# ─── Per-case grading and recording, inside the fan-out ─────────────────────
# A case is graded the moment its last repetition finishes, by the unit that
# finished it, not in one serial pass after the fan-out. Two reasons, both from
# the nightly (#1491):
#   - the serial pass ran off the critical path's end: 2217s over 41 cases on
#     the night of 2026-09-20 (one store read per `bench-gate case`), all of
#     it after the last unit and all of it inside the then-480m budget. In the
#     lanes it overlaps units that are still running.
#   - a Prow deadline kills the fan-out before that pass. The nights of
#     2026-09-18 and 09-21 finished 105 and 122 units and recorded nothing,
#     because the case JSON, the baseline line and the verdict table were all
#     downstream of `wait`. Graded per case, everything a finished case
#     produces exists before the deadline can arrive, and the EXIT trap's
#     report_partial_verdict tables it.
# grade_case is the same grading the loop after the fan-out runs, and that loop
# still runs it for any case the fan-out did not finish: a repetition that gave
# up on its lock wrote no state, so its case never reaches the count in
# run_one_unit and is graded after the fan-out with that repetition MISSING,
# exactly as before. The `.graded` sentinel beside the state files is what
# tells the two apart, there and in the trap.
grade_case() { # <task-path> <task-name>
  local task="$1" name="$2" rep run_dir start_ms end_ms rep_result
  local result_args=()
  echo ">>> [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Grading Task: ${name} (${task}) x$(case_repetitions "${name}") <<<"
  # One --result per repetition, positionally. A repetition that produced no
  # run directory contributes the literal MISSING, so the gate can tell "died
  # before writing anything" from "wrote an unusable record". The harness log
  # is kept for every repetition, green ones included: a green record is the
  # raw material for the baseline store.
  for rep in $(seq 1 "$(case_repetitions "${name}")"); do
    run_dir="$(cat "${STATE_DIR}/${name}.rep${rep}.dir" 2>/dev/null || true)"
    start_ms="$(cat "${STATE_DIR}/${name}.rep${rep}.start" 2>/dev/null || echo 0)"
    end_ms="$(cat "${STATE_DIR}/${name}.rep${rep}.end" 2>/dev/null || echo 0)"
    rep_result=""
    [ -n "${run_dir}" ] && rep_result="${run_dir}/results.json"
    analyze_eval_phases "${EVAL_LOG_DIR}/eval_${name}_rep${rep}.log" "${start_ms}" "${end_ms}" "${name} rep ${rep}" "${rep_result}"
    if [ -n "${run_dir}" ]; then
      result_args+=(--result "${run_dir}")
      cp "${run_dir}/results.json" "results_${name}_rep${rep}.json" 2>/dev/null || true
    else
      result_args+=(--result MISSING)
    fi
  done
  # The verdict. bench-gate exits 0 for ANY verdict it could reach, including a
  # blocking one; it exits 2 only when it could not grade at all, which must
  # stop the job -- and does, when the loop after the fan-out calls this under
  # errexit. Inside the fan-out (finish_case) the same 2 leaves the case for
  # that loop, which reaches the same 2 and stops the job there.
  (cd "${BENCH_DIR}" && uv run bench-gate case \
    --task "${task}" \
    "${result_args[@]}" \
    --json-out "${ARTIFACT_DIR}/case-${name}.json")
}

# One case's baseline line, under the same four conditions as the record step
# after the fan-out (EVAL_IS_MAIN_RUN, decided above it) and never fatal: an
# append that fails here is retried by that step, which passes the same
# manifest and so appends only what is not in it yet.
record_case() { # <task-name>
  if [ "${EVAL_IS_MAIN_RUN}" != "true" ] || [ -n "${PULL_NUMBER:-}" ]; then
    return 0
  fi
  (cd "${BENCH_DIR}" && uv run bench-gate record \
    --case-result "${ARTIFACT_DIR}/case-${1}.json" \
    ${EVAL_RECORD_COMMIT:+--commit "${EVAL_RECORD_COMMIT}"} \
    --lines-out "${ARTIFACT_DIR}/baseline-append.jsonl" \
    --recorded-manifest "${EVAL_RECORDED_MANIFEST}") || \
    echo "WARNING: recording ${1}'s baseline evidence failed; the record step after the fan-out retries it."
}

# Grade one finished case and, on a main run, record it. One case at a time:
# `bench-gate case` reads the whole store (up to sixteen gcloud processes for a
# GCS store), and six lanes finishing together would run six of those at once;
# serialized, the load is the old loop's, just earlier. The block (bench-gate's
# stdout) goes to EVAL_GRADING_LOG in one `cat` under the same lock, so two
# cases' blocks never interleave there (scripts/eval_dashboard/collect.py
# attaches `rep N:` lines to the `Task <name> Result:` line above them); the
# job log gets one pointer line, and bench-gate's stderr (its WARNING lines, a
# grading that could not run) stays on it. A lock whose holder died is a
# throttle failure, not a reason to skip
# the grading. The sentinel is written only on a grading that produced its
# JSON; anything else is left for the loop after the fan-out, and says so.
finish_case() { # <task-path> <task-name>
  local task="$1" name="$2" status=0
  # A deferred repetition still running when the run abandoned its launcher leaves the case to the
  # pass after the fan-out, which may have graded it already.
  if [ -n "${IN_DEFERRED_LAUNCHER:-}" ] && [ -e "${STATE_DIR}/${EVAL_DEFERRED_ABANDONED_FILE}" ]; then
    echo "Deferred units: not grading ${name} from the launcher: the run stopped waiting for it, so the pass after the fan-out grades it" >&2
    return 0
  fi
  # Its own `local`: the words of one `local` are expanded before any of
  # them is assigned, so `${name}` on the same line as `name="$2"` is unbound.
  local block="${STATE_DIR}/${name}.grading"
  lock_acquire "${STATE_DIR}/lock-grade" 1800 || true
  if grade_case "${task}" "${name}" > "${block}"; then
    : > "${STATE_DIR}/${name}.graded"
    record_case "${name}" >> "${block}" || true
  else
    status=$?
  fi
  cat "${block}" >> "${EVAL_GRADING_LOG}"
  if [ "${status}" -eq 0 ]; then
    echo ">>> [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] ${name}: graded; its block is in ${EVAL_GRADING_LOG_FILE} <<<"
  else
    echo "WARNING: grading ${name} inside the fan-out failed (status ${status}); it is graded again after the fan-out."
  fi
  lock_release "${STATE_DIR}/lock-grade"
}

# A repetition the launcher could not start because GitHub's token endpoint
# failed transiently, written as a record in place of the run so the gate can
# tell it from a crash. Without it the repetition had no run directory and the
# gate graded MISSING, which on a noop-deployer case is rung CHECK_DID_NOT_RUN
# ("a harness or agent crash, not infrastructure") and reds the run whatever
# the case's other repetitions did -- the reds of 2026-10-07, when two GitHub
# incidents made every mint attempt answer HTTP 500 for minutes at a time.
#
# The record carries EVAL_INFRA_FAILURE_MARKER at the head of `errors`, the
# harness's own statement that infrastructure failed (harness.py
# _infra_failure), which the gate reads as infrastructure whatever the task's
# deployer and before it asks for scores (classify_rep in
# bench/kube_agents_bench/scoring.py). The empty trajectory and zero
# tokens.total say the same to any other reader of the record; the marker is
# what the gate classifies on, since a record with no scores map never
# reaches the never-ran signature check. So the
# repetition leaves the rate, its case is graded on the rest, a case that
# loses all of them is excluded, and a suite that loses an admitted case or
# every case reports not evaluated -- the treatment a repetition lost to the
# agent endpoint already gets.
#
# Only for a transient failure, never a refused one: a mint GitHub turns away
# (the wrong key, a missing grant, a malformed body) is a fault someone has to
# fix, and one a change to the mint could cause, so it stays MISSING and
# blocks. Written under the caller's task lock, as a run's state files are, so
# the count after it is serial. Never fails the unit, which still holds its
# locks here: every write is guarded, and a record that could not be written
# leaves the run directory empty, which is the MISSING of before.
record_unit_not_run() { # <task-name> <rep> <reason>
  local name="$1" rep="$2" reason="$3" dir now
  dir="${STATE_DIR}/${EVAL_NOT_RUN_DIR}/${name}.rep${rep}"
  mkdir -p "${dir}" 2>/dev/null || true
  EVAL_NOT_RUN_RECORD_STATUS="${EVAL_NOT_RUN_STATUS}" EVAL_NOT_RUN_ERROR="${EVAL_INFRA_FAILURE_MARKER}: ${reason}" python3 -c '
import json, os, sys
record = dict(status=os.environ["EVAL_NOT_RUN_RECORD_STATUS"], errors=[os.environ["EVAL_NOT_RUN_ERROR"]], trajectory=[], tokens=dict(total=0), output="")
with open(sys.argv[1], "w", encoding="utf-8") as fh:
    json.dump([record], fh)
' "${dir}/results.json" 2>/dev/null || true
  [ -s "${dir}/results.json" ] || dir=""
  now="$(_now_ms)" || now=0
  printf '%s\n' "${now}" > "${STATE_DIR}/${name}.rep${rep}.start" || true
  printf '%s\n' "${now}" > "${STATE_DIR}/${name}.rep${rep}.end" || true
  printf '%s\n' "${dir}" > "${STATE_DIR}/${name}.rep${rep}.dir" || true
  echo "Repetition not run (${name} rep ${rep}): recorded as infrastructure -- ${reason}" >&2
}

# How many of a case's repetitions have written their state files. Read under
# the task lock: the one repetition that sees it reach case_repetitions grades
# the case.
finished_rep_count() { # <task-name>
  local n=0 state
  for state in "${STATE_DIR}/${1}".rep*.end; do
    [ -e "${state}" ] && n=$((n + 1))
  done
  echo "${n}"
}

# A unit that did not run, unwound: the locks back, the `<<<` line, and the
# case graded here when this repetition's not-run record (infra_reason
# non-empty) was the last of its repetitions to land. Without a reason nothing
# is written, the repetition grades MISSING, and its case waits for the pass
# after the fan-out, as before.
skip_unit() { # <task-path> <task-name> <rep> <streams> <has-stack> <why, for the log line> [infra-reason]
  local task="$1" name="$2" rep="$3" streams="$4" has_stack="$5" why="$6" infra_reason="${7:-}"
  local finished_reps=0
  if [ -n "${infra_reason}" ]; then
    record_unit_not_run "${name}" "${rep}" "${infra_reason}"
    finished_reps="$(finished_rep_count "${name}")"
  fi
  release_streams "${streams}"
  [ -n "${has_stack}" ] && lock_release "${STATE_DIR}/lock-infra"
  release_state_lock "${name}"
  lock_release "${STATE_DIR}/lock-task-${name}"
  echo "<<< [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] ${name} rep ${rep} ${why}" >&2
  if [ "${finished_reps}" -ge "$(case_repetitions "${name}")" ]; then
    finish_case "${task}" "${name}"
  fi
}

# The token-minter App the deploy gave the leased project's minter: its row of
# hack/eval/minter-apps.txt, through hack/ci-deploy.sh's own
# minter_app_for_project (lifted, as eval_forge_profile lifts forge_profile,
# so the two scripts read one table), or EVAL_GITHUB_APP_ID when a developer's
# EVAL_GITOPS_REPO makes the deploy use that App as given. Prints the App id;
# empty when it cannot be worked out.
minter_budget_app() {
  local body row
  if [ -n "${EVAL_GITOPS_REPO:-}" ]; then
    echo "${EVAL_GITHUB_APP_ID:-}"
    return 0
  fi
  # The deploy's table reads an unnumbered name as project 1; with no project
  # at all there is no App to name.
  [ -n "${PROJECT_ID:-}" ] || return 0
  body="$(sed -n '/^minter_app_for_project() {/,/^}$/p' "${SCRIPT_DIR}/ci-deploy.sh" 2>/dev/null)"
  [ -n "${body}" ] || return 0
  row="$(
    eval "$(sed -n 's/^readonly \(EVAL_MINTER_APPS_FILE=.*\)$/\1/p; s/^readonly \(MINTER_APP_SHARD_SIZE=.*\)$/\1/p' "${SCRIPT_DIR}/ci-deploy.sh")"
    eval "${body}"
    minter_app_for_project "${PROJECT_ID:-}" 2>/dev/null
  )" || true
  echo "${row%% *}"
}

# Waits, before launch_units starts a unit (before its fence, its settle, its
# locks and its recorded start), while the leased project's minter App
# installation's hourly budget is below EVAL_MINTER_BUDGET_MIN_PERCENT of its
# limit (#8457): the agent's tokens all come from that installation, and a
# unit started on an empty budget loses its repetition to a refused credential
# refresh. The document holds one entry per App (schema 2), or one App's
# reading at the top level (schema 1, the first publisher's); either way only
# the leased project's App counts, and a document with no entry for it is
# logged and nothing waits. In the
# launcher, so a waiting unit holds no lock a sibling queues on, the fence and
# settle that follow are fresh when it starts, and the run's total wait can be
# capped. Reads the document hack/ci_minter_budget.py publishes, numbers only,
# and logs the reading on every unit, so a run's log carries the
# installation's limit. Never fails the run: a missing, unreadable or stale
# document (another schema, a reading from the future, a reset over an hour
# past its reading), or a threshold that is not a whole percentage, is logged and the
# launch goes on. The sleep is backgrounded and waited on by pid, so a
# cancel's TERM trap runs at once rather than after the wait.
minter_budget_pause() { # <label>
  local label="$1" reading limit used remaining reset read_at now age floor wait jitter percent left pid
  local -a bound=()
  if [ "${EVAL_FORGE_KIND:-github}" = "gitlab" ] || [ -z "${EVAL_GITHUB_APP_ID:-}" ]; then
    return 0
  fi
  # Worked out once per run: the lease does not change.
  if [ -z "${MINTER_BUDGET_APP_ID:-}" ]; then
    MINTER_BUDGET_APP_ID="$(minter_budget_app)"
  fi
  if [ -z "${MINTER_BUDGET_APP_ID}" ]; then
    echo "Minter budget (${label}): no minter App is known for PROJECT_ID=${PROJECT_ID:-unset}; not pausing"
    return 0
  fi
  percent="${EVAL_MINTER_BUDGET_MIN_PERCENT}"
  # No leading zeros: bash arithmetic would read 08 as a bad octal number.
  if ! [[ "${percent}" =~ ^([0-9]|[1-9][0-9]|100)$ ]]; then
    echo "WARNING: Minter budget (${label}): EVAL_MINTER_BUDGET_MIN_PERCENT=${percent} is not a whole percentage from 0 to 100; using ${EVAL_MINTER_BUDGET_DEFAULT_PERCENT}" >&2
    percent="${EVAL_MINTER_BUDGET_DEFAULT_PERCENT}"
  fi
  if command -v timeout >/dev/null 2>&1; then
    bound=(timeout "${EVAL_MINTER_BUDGET_READ_TIMEOUT_SECONDS}")
  fi
  reading="$(${bound[@]+"${bound[@]}"} gcloud storage cat "${EVAL_MINTER_BUDGET_PUBLISHED}" 2>/dev/null | python3 -c '
import json, sys
app = sys.argv[1]
try:
    d = json.load(sys.stdin)
    if d.get("schema") == 1:
        entry = d if str(d.get("app_id")) == app else None
    elif d.get("schema") == 2:
        entry = d["apps"].get(app)
    else:
        sys.exit(0)
    if entry is None:
        print("none")
    else:
        print(" ".join(str(int(entry[k])) for k in ("limit", "used", "remaining", "reset", "read_at")))
except Exception:
    pass
' "${MINTER_BUDGET_APP_ID}" 2>/dev/null || true)"
  # Five numbers for the App; "none" when the document is readable but has no
  # entry for it; nothing when it cannot be read.
  if [ -z "${reading}" ]; then
    echo "Minter budget (${label}): ${EVAL_MINTER_BUDGET_PUBLISHED} not read; not pausing"
    return 0
  fi
  if [ "${reading}" = "none" ]; then
    echo "Minter budget (${label}): ${EVAL_MINTER_BUDGET_PUBLISHED} has no reading for App ${MINTER_BUDGET_APP_ID}; not pausing"
    return 0
  fi
  read -r limit used remaining reset read_at <<< "${reading}"
  now="$(date -u +%s)"
  # GitHub's reset is never more than an hour past a reading, and a reading is
  # never from the future; either means a clock or a publisher fault, so the
  # document is treated as unreadable rather than trusted for an hour's wait.
  if [ "${read_at}" -gt $(( now + EVAL_MINTER_BUDGET_CLOCK_SKEW_SECONDS )) ] || [ "${reset}" -gt $(( read_at + 3600 )) ]; then
    echo "Minter budget (${label}): ${EVAL_MINTER_BUDGET_PUBLISHED} has a reading from the future or a reset over an hour past it; not pausing"
    return 0
  fi
  age=$(( now - read_at ))
  echo "Minter budget (${label}): App ${MINTER_BUDGET_APP_ID}: ${remaining} of ${limit} left, ${used} used, resets $(date -u -d "@${reset}" +%H:%M:%SZ 2>/dev/null || echo "${reset}"), read ${age}s ago"
  if [ "${age}" -gt "${EVAL_MINTER_BUDGET_STALE_SECONDS}" ]; then
    echo "Minter budget (${label}): reading older than ${EVAL_MINTER_BUDGET_STALE_SECONDS}s; not pausing"
    return 0
  fi
  floor=$(( limit * percent / 100 ))
  if [ "${limit}" -le 0 ] || [ "${remaining}" -ge "${floor}" ] || [ "${reset}" -le "${now}" ]; then
    return 0
  fi
  left=$(( EVAL_MINTER_BUDGET_RUN_MAX_WAIT_SECONDS - MINTER_BUDGET_WAITED ))
  if [ "${left}" -le 0 ]; then
    echo "Minter budget (${label}): below ${percent}% (${floor}), but this run has already paused ${MINTER_BUDGET_WAITED}s, its cap; not pausing"
    return 0
  fi
  jitter=$(( RANDOM % (EVAL_MINTER_BUDGET_JITTER_SECONDS + 1) ))
  wait=$(( reset - now + jitter ))
  [ "${wait}" -le "${EVAL_MINTER_BUDGET_MAX_WAIT_SECONDS}" ] || wait="${EVAL_MINTER_BUDGET_MAX_WAIT_SECONDS}"
  [ "${wait}" -le "${left}" ] || wait="${left}"
  echo "Minter budget (${label}): below ${percent}% (${floor}); pausing ${wait}s for the reset"
  MINTER_BUDGET_WAITED=$(( MINTER_BUDGET_WAITED + wait ))
  # Off the job's stdout and stderr, and killed by the EXIT trap: a sleep left
  # holding the log pipe would keep Prow's entrypoint waiting after a cancel.
  sleep "${wait}" >/dev/null 2>&1 &
  pid=$!
  MINTER_BUDGET_SLEEP_PID="${pid}"
  wait "${pid}" || true
  MINTER_BUDGET_SLEEP_PID=""
}

run_one_unit() { # <task-path> <task-name> <rep> <reuse:true|empty> <has-stack:true|empty> <seq> <streams>
  local task="$1" name="$2" rep="$3" reuse="$4" has_stack="$5" seq="$6" streams="${7:-}"
  local log="${EVAL_LOG_DIR}/eval_${name}_rep${rep}.log"
  # A distinct local port per unit: the harness's port-forward is owned by
  # the process that spawned it and its atexit teardown would drop a shared
  # listener under every sibling mid-conversation. On its own port, each
  # unit owns its own tunnel and keeps the harness's stale-tunnel recycling.
  export AGENT_LOCAL_PORT=$((28642 + seq))
  # The inject door's tunnel, the same way; inert on the api transport.
  export AGENT_INJECT_LOCAL_PORT=$((EVAL_INJECT_LOCAL_PORT_BASE + seq))
  # The A2A door's tunnel, the same way: a door ask runs in the parallel
  # phase, so a shared default (28098) would put its siblings on one
  # listener. A thousand above the inject range, clear of both others.
  export AGENT_A2A_DOOR_LOCAL_PORT=$((EVAL_INJECT_LOCAL_PORT_BASE + 1000 + seq))
  # The web console's tunnel, the same way: a console ask ([bench:console],
  # #10581) also runs in the parallel phase. Two thousand above the inject
  # range, clear of the others.
  export AGENT_CONSOLE_PORT=$((EVAL_INJECT_LOCAL_PORT_BASE + 2000 + seq))
  # Which case and which repetition this unit is, for any transport that can
  # carry an id into the agent's own records. The inject transport sends the
  # pair as the backend message id, which the gateway's ingress log joins to
  # the correlationId -- so the audit chain runs from this run directory to
  # every hop the task took, with nothing else added.
  export EVAL_CASE_ID="${name}" EVAL_REPETITION="${rep}"
  # The stream this case writes its ledger under, empty for a case that
  # writes none, and the deadline for the locks below. The task lock is held
  # for the holder's whole unit, so the wait must outlast one: the unit's
  # delegation ceiling plus grading and teardown (about 300s on the record;
  # UNIT_LOCK_ALLOWANCE_SECONDS here), plus the grace a ledger-writing unit may spend before its
  # run waiting for a live predecessor to release its in-flight note
  # (EVAL_INFLIGHT_GRACE_SECONDS; the 600 was sized before that wait
  # existed and did not include it). A fixed 1800s deadline under a 3000s ceiling would make a
  # same-task successor give up while its predecessor was still legitimately
  # running -- 24% of presubmit runs launch compliance rep 2 within 2090s of
  # rep 1 (385 logs, 09-04 to 09-15). On a stream another case in this run
  # also writes, the holder first waits its turn on the stream lock, so the
  # deadline is that figure times the cases on the stream, plus the infra
  # queue its stack-bearing cases may hold the stream through
  # (stream_stack_wait); alone on its stream, or writing none, a case keeps
  # the single-unit figure -- plus, for a stack-bearing case writing none, one
  # INFRA_LOCK_DEADLINE, because its previous rep holds the task lock while
  # queued on lock-infra, and no stream term counts that wait. The infra
  # lock keeps its default: it is taken last, after any stream wait, so it is
  # held only while this unit's own stack is in use. A case with a state lock
  # adds that lock's deadline, which its previous rep may wait out first.
  local audit_id lock_deadline held="" s state_lock
  audit_id="$(ledger_audit_id_for_task "${task}")"
  state_lock="$(unit_state_lock "${name}")"
  lock_deadline="$(stream_lock_deadline "${name}" "${audit_id}" "${streams}")"
  if [ -z "${audit_id}" ] && [ -n "${has_stack}" ]; then
    lock_deadline=$(( lock_deadline + INFRA_LOCK_DEADLINE ))
  fi
  if [ -n "${state_lock}" ]; then
    lock_deadline=$(( lock_deadline + $(state_lock_deadline "${state_lock}") ))
  fi
  if ! lock_acquire "${STATE_DIR}/lock-task-${name}" "${lock_deadline}"; then
    echo "<<< [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] ${name} rep ${rep} gave up on its task lock" >&2
    return 0
  fi
  # A fixture this case needs was out of its designed state when the lease was
  # scanned (scan_lease_fixtures), or the leased fleet is younger than its age
  # gate (kube_agents_bench.fixture_age): the repetition is recorded as
  # infrastructure under the `fixture-drift:<role>` or `fixture-age:<role>` reason and never
  # launched, so it cannot red the pull request, and the gate keeps the case
  # out of its coverage floor (bench/kube_agents_bench/scoring.py,
  # grade_suite). Unwound like the install-gone skip below: only the task lock
  # is held.
  local drift_file="${FIXTURE_DRIFT_DIR:-}/${name}" drift_reps=0
  if [ -n "${FIXTURE_DRIFT_DIR:-}" ] && [ -s "${drift_file}" ]; then
    record_unit_not_run "${name}" "${rep}" "$(head -n 1 "${drift_file}")"
    drift_reps="$(finished_rep_count "${name}")"
    lock_release "${STATE_DIR}/lock-task-${name}"
    echo "<<< [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] ${name} rep ${rep} did not run: a fixture it needs drifted, or is not yet past its age gate, on the leased project" >&2
    if [ "${drift_reps}" -ge "$(case_repetitions "${name}")" ]; then
      finish_case "${task}" "${name}"
    fi
    return 0
  fi
  # The card fence before this second-phase unit could not reach the gateway
  # (fence_live_cards, #5508): the unit is recorded as infrastructure under the
  # fence's note and never launched, since a card an earlier unit left running
  # would write into its exclusive window and be charged to it. Unwound as the
  # drift skip above is.
  local unfenced_file="${FENCE_UNFENCED_DIR:-}/${name}.rep${rep}" unfenced_reps=0
  if [ -n "${FENCE_UNFENCED_DIR:-}" ] && [ -s "${unfenced_file}" ]; then
    record_unit_not_run "${name}" "${rep}" "$(head -n 1 "${unfenced_file}")"
    unfenced_reps="$(finished_rep_count "${name}")"
    lock_release "${STATE_DIR}/lock-task-${name}"
    echo "<<< [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] ${name} rep ${rep} did not run: its card fence could not run before it" >&2
    if [ "${unfenced_reps}" -ge "$(case_repetitions "${name}")" ]; then
      finish_case "${task}" "${name}"
    fi
    return 0
  fi
  # A ledger-writing unit also holds the stream lock from here until its
  # state files are written, released with the task lock below: cases on
  # one stream (the consistency trio, the three patch cases, the obtainability pair)
  # must not reset and rewrite each other's ledger mid-run. A unit holds every
  # stream task_streams names, in its sorted order, the declared ones too,
  # and then waits out a run the install started on one of them.
  # Each with its stream's scaled deadline: a waiter here outlasts the other
  # cases' units on the stream, infra queue included. Taken before the infra lock, not after: a stack-bearing unit that shares
  # its stream with a stackless one would otherwise sit on the infra lock for
  # the whole of the other's audit, and every tofu unit behind it would run
  # out its INFRA_LOCK_DEADLINE waiting on a lane nothing is using.
  # shellcheck disable=SC2086 # audit ids carry no spaces or glob characters
  for s in ${streams}; do
    if ! lock_acquire "${STATE_DIR}/lock-stream-${s}" "$(stream_lock_deadline "${name}" "${s}" "${streams}")"; then
      release_streams "${held}"
      lock_release "${STATE_DIR}/lock-task-${name}"
      echo "<<< [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] ${name} rep ${rep} gave up on the ${s} stream lock" >&2
      return 0
    fi
    held="${held} ${s}"
  done
  # The install gone from under the run (#3129): the repetition is recorded
  # as infrastructure and never launched, and the state is latched so the
  # units after this one skip the exec and record the same way; the last of a
  # case's units grades it. Unwound here rather than through skip_unit: no
  # state or infra lock is held yet, and skip_unit releases the case's state
  # lock, which another unit sharing it may hold at this moment.
  local wait_rc=0 gone_reps=0
  if [ -e "${STATE_DIR}/${EVAL_INSTALL_GONE_MARKER}" ]; then
    wait_rc="${EVAL_GATEWAY_GONE_RC}"
  else
    wait_platform_runs "${name} rep ${rep}" "${streams}" || wait_rc=$?
  fi
  if [ "${wait_rc}" -eq "${EVAL_GATEWAY_GONE_RC}" ]; then
    : >"${STATE_DIR}/${EVAL_INSTALL_GONE_MARKER}"
    record_unit_not_run "${name}" "${rep}" \
      "the gateway Deployment ${TARGET_NAMESPACE:-}/${AGENT_SERVICE_NAME:-}-gateway was not found before launch; the install is gone from the leased project (#3129)"
    gone_reps="$(finished_rep_count "${name}")"
    release_streams "${streams}"
    lock_release "${STATE_DIR}/lock-task-${name}"
    echo "<<< [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] ${name} rep ${rep} did not run: the install's gateway is gone" >&2
    if [ "${gone_reps}" -ge "$(case_repetitions "${name}")" ]; then
      finish_case "${task}" "${name}"
    fi
    return 0
  fi
  # A unit without the infra lock waits for its state lock here, once its
  # stream waits are over, so it holds the state only while its stack is in
  # use; a stack-bearing one takes it with the infra lock, below.
  if [ -n "${state_lock}" ] && [ -z "${has_stack}" ] \
    && ! lock_acquire "${STATE_DIR}/lock-state-${state_lock}" "$(state_lock_deadline "${state_lock}")"; then
    release_streams "${streams}"
    lock_release "${STATE_DIR}/lock-task-${name}"
    echo "<<< [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] ${name} rep ${rep} gave up on the ${state_lock} state lock" >&2
    return 0
  fi
  # A stack-bearing unit with a state lock tries it once while it holds the
  # infra lock and never waits on it there: a busy one sends the infra lock
  # back to the queue, so the tofu chain does not stall behind an exempt
  # case's stack, and no unit holds the state lock while it queues for infra.
  if [ -n "${has_stack}" ]; then
    local infra_deadline="${INFRA_LOCK_DEADLINE}" infra_start="${SECONDS}" infra_held=""
    if [ -n "${state_lock}" ]; then
      infra_deadline=$(( infra_deadline + $(state_lock_deadline "${state_lock}") ))
    fi
    while [ $(( infra_deadline - (SECONDS - infra_start) )) -gt 0 ] \
      && lock_acquire "${STATE_DIR}/lock-infra" "$(( infra_deadline - (SECONDS - infra_start) ))"; do
      if [ -z "${state_lock}" ] || mkdir "${STATE_DIR}/lock-state-${state_lock}" 2>/dev/null; then
        infra_held="true"
        break
      fi
      lock_release "${STATE_DIR}/lock-infra"
      sleep "${STATE_LOCK_RETRY_SECONDS}"
    done
    if [ -z "${infra_held}" ]; then
      release_streams "${streams}"
      lock_release "${STATE_DIR}/lock-task-${name}"
      echo "<<< [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] ${name} rep ${rep} gave up on the infra lock${state_lock:+ with the ${state_lock} state lock}" >&2
      return 0
    fi
  fi
  # This unit's own token, minted rather than inherited, and minted after the
  # waiting rather than before it: reps of one task serialize on the task lock,
  # so at the default EVAL_REPETITIONS=3 a unit can sleep past the hour a token
  # lasts and reach devops-bench holding a dead one.
  # A mint that ran out on a transient failure is recorded as infrastructure
  # (record_unit_not_run); any other failure is left MISSING.
  local mint_rc=0
  mint_ledger_token "${name} rep ${rep}" || mint_rc=$?
  if [ "${mint_rc}" -ne 0 ]; then
    local mint_infra=""
    if [ "${mint_rc}" -eq "${LEDGER_MINT_RETRYABLE}" ]; then
      mint_infra="the ledger read token could not be minted before launch: ${LEDGER_MINT_LAST_FAILURE:-the mint printed no diagnostic}"
    fi
    skip_unit "${task}" "${name}" "${rep}" "${streams}" "${has_stack}" "could not mint a ledger token" "${mint_infra}"
    return 0
  fi
  # This stream's in-flight note on the sandbox pod first, left by a
  # repetition that died between `start` and `finish` and released under
  # these locks so the next `start` of the stream is not refused for a run
  # that is over; a live worker's note is waited on, and that wait sits
  # before the reset so its `finish` lands in the ledger the reset retires
  # (release_inflight_note says why the order matters). Then this stream's
  # open ledger, closed before the unit runs and while the task lock keeps its
  # sibling repetitions out and the stream lock keeps the other case on the
  # same stream out: repetitions 2 and 3 audit from the empty ledger
  # repetition 1 had (the lease-time reset above). Only this stream's label,
  # so an audit case on another stream in another lane keeps its own.
  # A case that grades its stream through the report store (audit_report_stored
  # with audit_streams:, no ledger check) has no audit id, and a left note
  # refuses its `start` all the same: the install's own 06:20 UTC
  # compliance-audit run died with the gateway the scope patch rolled, and
  # its two-hour note refused every repetition that launched inside it
  # (#4268). Such a unit releases the note of each stream it declares; the
  # reset stays a ledger case's.
  local note_stream
  for note_stream in ${audit_id:-${streams}}; do
    release_inflight_note "${name} rep ${rep}" "${note_stream}"
  done
  if [ -n "${audit_id}" ]; then
    reset_audit_ledgers "${name} rep ${rep}" "${audit_id}"
  fi
  # The repository this unit's agent writes to, emptied of every agent pull
  # request and every branch but the default and read back, so repetitions
  # 2 and 3 start as 1 did and a leftover from an earlier lease is never what
  # the agent builds on (#2260). Only for a case that requests a pull request, a stopped ask, or a writes_alone case:
  # those run one at a time after every first-phase unit (unit_phase), so nothing a
  # sibling is working on is open here. Not clean: the unit does not run, the
  # locks go back, and the repetition grades MISSING -- unless what stopped it
  # was the reset's own mint running out on a transient failure, which is
  # recorded as infrastructure, as the grading mint's is above.
  if [ "$(unit_phase "${name}")" = "1" ]; then
    local reset_rc=0
    reset_agent_pulls "${name} rep ${rep}" || reset_rc=$?
    if [ "${reset_rc}" -ne 0 ]; then
      local reset_infra=""
      if [ "${reset_rc}" -eq "${LEDGER_MINT_RETRYABLE}" ]; then
        reset_infra="the repository reset's token could not be minted before launch: ${AGENT_PULLS_RESET_LAST_FAILURE:-the mint printed no diagnostic}"
      fi
      skip_unit "${task}" "${name}" "${rep}" "${streams}" "${has_stack}" "did not run: the leased repository could not be reset" "${reset_infra}"
      return 0
    fi
  fi
  # A case graded by post_merge_outcome (bench/kube_agents_bench/post_merge.py)
  # merges the agent's fix pull request itself, as no reconciler or reviewer
  # does inside a run, and afterwards takes the merged pull request's audit
  # labels off and puts its files back. The ledger App mints it a token
  # narrowed to this repository with the reset's permissions (a merge, a
  # label, a file); the agent never sees it. Without one the check errors, which grades the repetition MISSING.
  unset EVAL_POST_MERGE_WRITE_TOKEN
  # GitHub only: on GitLab forge_write_token hands back the agent's own token.
  # Minted at launch and good for an hour, which covers the agent's turn plus
  # the check's fifteen minutes of ticks; a unit that outlasts it errors its cleanup
  # into the log rather than silently.
  if [ "${EVAL_FORGE_KIND:-github}" = "github" ] && grep -q 'type: post_merge_outcome' "${BENCH_DIR}/${task#./}" 2>/dev/null && [ -n "${EVAL_LEDGER_REPO:-}" ]; then
    local merge_token=""
    merge_token="$(forge_write_token "${EVAL_LEDGER_REPO}" '{"pull_requests":"write","contents":"write","issues":"write"}')" ||
      echo "WARNING: ${name} rep ${rep}: no merge token for ${EVAL_LEDGER_REPO}; post_merge_outcome will error" >&2
    [ -n "${merge_token}" ] && export EVAL_POST_MERGE_WRITE_TOKEN="${merge_token}"
  fi
  if [ -n "${reuse}" ]; then
    export GKE_CLUSTER_NAME="${SEEDED_TASK_CLUSTER}" CLUSTER_NAME="${SEEDED_TASK_CLUSTER}"
    export TF_VAR_cluster_name="${SEEDED_TASK_CLUSTER}" GCP_LOCATION="${SEEDED_TASK_LOCATION}"
    export TF_VAR_reuse_existing_cluster="true"
  else
    export GKE_CLUSTER_NAME="${EVAL_CLUSTER_NAME}" CLUSTER_NAME="${EVAL_CLUSTER_NAME}"
    export TF_VAR_cluster_name="${EVAL_CLUSTER_NAME}" GCP_LOCATION="${EVAL_DEFAULT_LOCATION}"
    unset TF_VAR_reuse_existing_cluster
  fi
  export BENCH_NO_INFRA="false"
  # An exempt stack runs beside the tofu units, so the context devops-bench
  # sets for its cluster_name output goes to a copy (infra_lock_exempt).
  if infra_lock_exempt "${name}"; then
    local kubeconfig="${STATE_DIR}/kubeconfig-${name}-rep${rep}"
    if ! kubectl config view --raw > "${kubeconfig}" || [ ! -s "${kubeconfig}" ]; then
      skip_unit "${task}" "${name}" "${rep}" "${streams}" "${has_stack}" "did not run: could not copy the kubeconfig" \
        "the unit's private kubeconfig could not be written before launch"
      return 0
    fi
    export KUBECONFIG="${kubeconfig}"
  fi
  # Per unit, inside this subshell, so the audit units' longer ceiling never
  # leaks to a sibling lane; see unit_delegation_timeout.
  AGENT_DELEGATION_TIMEOUT="$(unit_delegation_timeout "${name}")"
  export AGENT_DELEGATION_TIMEOUT
  local start end dir run_task
  run_task="$(unit_task_path "${task}" "${name}")"
  # When the first unit on this case's audit stream began, and which audit it
  # is, for pull_request_opened's accepts_stream_pull_request
  # (bench/kube_agents_bench/verifiers.py). A fleet audit opens its remediation
  # pull request once and later runs on the stream find it open and leave it,
  # whichever case they are; only a unit of a case that requests a pull
  # request resets the repository first (reset_agent_pulls above, 5.5), so a
  # stream whose cases request none keeps it between units. Written once, by the first unit to get
  # here, under the stream lock that serializes them; a pull request older
  # than it is not this job's, and one the stamp admits must sit on the
  # audit's remediation branch in this job's GitOps repository
  # (EVAL_STREAM_REPO), so a sibling job's pull request on the same audit in
  # another pool repository is not this one's. A case with no
  # `ledger_issue_contains` audit key has no stream and gets none of them.
  # The repository takes the deploy's precedence, as the write safeguard's does:
  # a developer's EVAL_GITOPS_REPO is where the agent was told to write.
  if [ -n "${audit_id}" ]; then
    local window="${STATE_DIR}/stream-${audit_id}.window" stream_repo="${EVAL_LEDGER_REPO:-}"
    if [ -n "${EVAL_GITOPS_REPO:-}" ] && [ "${EVAL_GITOPS_REPO}" != "none" ]; then
      stream_repo="${EVAL_GITOPS_REPO}"
    fi
    [ -s "${window}" ] || date -u +%s > "${window}"
    EVAL_STREAM_STARTED_AT="$(cat "${window}")"
    export EVAL_STREAM_STARTED_AT EVAL_AUDIT_STREAM="${audit_id}" EVAL_STREAM_REPO="${stream_repo}"
  else
    unset EVAL_STREAM_STARTED_AT EVAL_AUDIT_STREAM EVAL_STREAM_REPO
  fi
  # The harness writes the opening chat turn's seconds here, and after the run
  # the seconds the model calls of its opening turn and workers took
  # (harness.py, KUBE_AGENTS_TIMING_FILE);
  # removed first so a stale file from an earlier lease is never copied in for
  # this repetition.
  local timing="${STATE_DIR}/${name}.rep${rep}.${EVAL_TIMING_FILE}"
  rm -f "${timing}"
  # The same for the delivered reply's shape (harness.py, KUBE_AGENTS_SHAPE_FILE).
  local shape="${STATE_DIR}/${name}.rep${rep}.${EVAL_SHAPE_FILE}"
  rm -f "${shape}"
  # The same for the eval run tag (harness.py, KUBE_AGENTS_EVAL_RUN_FILE).
  local eval_run="${STATE_DIR}/${name}.rep${rep}.${EVAL_RUN_TAG_FILE}"
  rm -f "${eval_run}"
  # The same for the workers' memory calls (harness.py, KUBE_AGENTS_WORKER_MEMORY_FILE).
  local worker_memory="${STATE_DIR}/${name}.rep${rep}.${EVAL_WORKER_MEMORY_FILE}"
  rm -f "${worker_memory}"
  # The same for the run's pull request lookups (harness.py, KUBE_AGENTS_PRIOR_PRS_FILE).
  local prior_prs="${STATE_DIR}/${name}.rep${rep}.${EVAL_PRIOR_PRS_FILE}"
  rm -f "${prior_prs}"
  # The same for the run's scratch reads (harness.py, KUBE_AGENTS_SCRATCH_READS_FILE).
  local scratch_reads="${STATE_DIR}/${name}.rep${rep}.${EVAL_SCRATCH_READS_FILE}"
  rm -f "${scratch_reads}"
  # A stack that writes to the leased GitOps repository gets its own write
  # token, minted here, after the waits, as the grading token is above, and
  # renewed until devops-bench returns, which is after the stack's destroy
  # (start_gitops_write_token). A mint that fails stops the unit before
  # devops-bench: the stack could neither plant nor remove its file. One that
  # ran out on a transient failure is recorded as infrastructure.
  local gitops_token_file="${STATE_DIR}/${name}.rep${rep}.gitops-token" gitops_writer=""
  if stack_writes_gitops "${task}"; then
    gitops_writer="yes"
    local gitops_rc=0
    start_gitops_write_token "${name} rep ${rep}" "${gitops_token_file}" || gitops_rc=$?
    if [ "${gitops_rc}" -ne 0 ]; then
      local gitops_infra=""
      if [ "${gitops_rc}" -eq "${LEDGER_MINT_RETRYABLE}" ]; then
        gitops_infra="the GitOps write token could not be minted before launch: ${GITOPS_WRITE_TOKEN_LAST_FAILURE:-the mint printed no diagnostic}"
      fi
      skip_unit "${task}" "${name}" "${rep}" "${streams}" "${has_stack}" "did not run: no GitOps write token for its stack" "${gitops_infra}"
      return 0
    fi
    export_writing_stack_inputs "${name} rep ${rep}"
  fi
  local token_file="${STATE_DIR}/${name}.rep${rep}.ledger-token"
  start_ledger_token_renewal "${name} rep ${rep}" "${token_file}"
  start="$(_now_ms)"
  (cd "${BENCH_DIR}" && KUBE_AGENTS_TIMING_FILE="${timing}" KUBE_AGENTS_SHAPE_FILE="${shape}" KUBE_AGENTS_EVAL_RUN_FILE="${eval_run}" KUBE_AGENTS_WORKER_MEMORY_FILE="${worker_memory}" KUBE_AGENTS_PRIOR_PRS_FILE="${prior_prs}" KUBE_AGENTS_SCRATCH_READS_FILE="${scratch_reads}" uv run devops-bench "${run_task}" --agent-type kubeagents 2>&1 | _ts_lines > "${log}") || true
  end="$(_now_ms)"
  stop_ledger_token_renewal "${token_file}"
  if [ -n "${gitops_writer}" ]; then
    stop_gitops_write_token "${gitops_token_file}"
    unset_writing_stack_inputs
  fi
  # `|| true`: a run that never printed a `results:` line must still write
  # its state files and reach the artifact copy -- it is exactly the crashed
  # run someone will need the log for.
  dir="$(grep -oE 'results: [^ ]*/results\.json' "${log}" | tail -1 | sed -e 's/^results: //' -e 's|/results\.json$||' || true)"
  # Beside results.json, where load_run reads it, and before the .dir state
  # file below lets the grading pass see this repetition. Best effort: a
  # missing timing never fails the repetition.
  if [ -n "${dir}" ] && [ -f "${timing}" ]; then
    cp "${timing}" "${dir}/${EVAL_TIMING_FILE}" 2>/dev/null || true
  fi
  if [ -n "${dir}" ] && [ -f "${shape}" ]; then
    cp "${shape}" "${dir}/${EVAL_SHAPE_FILE}" 2>/dev/null || true
  fi
  if [ -n "${dir}" ] && [ -f "${eval_run}" ]; then
    cp "${eval_run}" "${dir}/${EVAL_RUN_TAG_FILE}" 2>/dev/null || true
  fi
  if [ -n "${dir}" ] && [ -f "${worker_memory}" ]; then
    cp "${worker_memory}" "${dir}/${EVAL_WORKER_MEMORY_FILE}" 2>/dev/null || true
  fi
  if [ -n "${dir}" ] && [ -f "${prior_prs}" ]; then
    cp "${prior_prs}" "${dir}/${EVAL_PRIOR_PRS_FILE}" 2>/dev/null || true
  fi
  if [ -n "${dir}" ] && [ -f "${scratch_reads}" ]; then
    cp "${scratch_reads}" "${dir}/${EVAL_SCRATCH_READS_FILE}" 2>/dev/null || true
  fi
  # The broker's own record of a forge rate-limit refusal in this
  # repetition's window, beside its results (hack/ci-env.sh, #8277). Read
  # now, while the window is in the broker's current log and outside the
  # grading lock; one read that timed out skips the job's later ones.
  if [ -n "${dir}" ]; then
    CREDENTIAL_PROXY_RATE_LIMIT_SKIP_FILE="${STATE_DIR}/credential-proxy-unreachable" \
      extract_rep_forge_rate_limits "${dir}" "${start}" "${end}" 2>&1 | _ts_lines >> "${log}" || true
  fi
  # A gated judged score the judge failed to return is asked for once more
  # from the saved answer (kube_agents_bench/rejudge.py), before the .dir
  # state file below hands this record to the grading pass. Best effort: a
  # re-judge that cannot run leaves the record as devops-bench wrote it.
  if [ -n "${dir}" ] && [ -f "${dir}/results.json" ]; then
    (cd "${BENCH_DIR}" && uv run python -m kube_agents_bench.rejudge "${dir}/results.json" 2>&1 | _ts_lines >> "${log}") || true
  fi
  # Written while this unit still holds the task lock, and counted under it:
  # repetitions of one task write their state files serially, so exactly one
  # of them -- the last to finish -- sees the count reach case_repetitions,
  # and that one grades the case (finish_case, once the locks are released).
  # A repetition that gave up on its lock returned above without a state
  # file, so its case never reaches the count and is graded after the
  # fan-out instead, that repetition MISSING.
  printf '%s\n' "${start}" > "${STATE_DIR}/${name}.rep${rep}.start"
  printf '%s\n' "${end}" > "${STATE_DIR}/${name}.rep${rep}.end"
  printf '%s\n' "${dir}" > "${STATE_DIR}/${name}.rep${rep}.dir"
  local finished_reps
  finished_reps="$(finished_rep_count "${name}")"
  release_streams "${streams}"
  [ -n "${has_stack}" ] && lock_release "${STATE_DIR}/lock-infra"
  release_state_lock "${name}"
  lock_release "${STATE_DIR}/lock-task-${name}"
  # Copied here, not in the grading pass: a Prow deadline that kills the
  # fan-out must still leave every completed unit's log in the artifacts.
  cp "${log}" "${ARTIFACT_DIR}/eval_${name}_rep${rep}.log" 2>/dev/null || true
  echo "<<< [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] finished ${name} rep ${rep} in $(((end - start) / 1000))s"
  if [ "${finished_reps}" -ge "$(case_repetitions "${name}")" ]; then
    finish_case "${task}" "${name}"
  fi
}

# Again, right before the fan-out: idempotent, and it catches a gateway that an
# outside event (an autoscaler scale-down) restarted between lease setup and here.
scheduled_audits pause "fan-out"
start_chain_audits_watch

# Case by case, cost-descending: every repetition of a case is queued before
# the next case's first, so a night cut off by its deadline holds whole cases,
# which finish_case grades and records as they complete. The rep-major order
# this replaces finished rep 1 and rep 2 of all 151 cases on the night of
# 2026-10-25 (build 2114144982938947584) and graded 1 of them (#3939).
# Repetitions of one task serialize on the task lock, so launch_units holds a
# unit back while another repetition of its task is in flight and gives the
# lane to the next case instead -- under the cost-first order before the
# rep-major one, the pool run of 2026-08-31 (build 2094432646640701440) spent
# two of four lanes parked on that lock for its first twelve minutes.

# Two phases on both lanes (#2079, #2260): for the GitHub-write safeguard,
# whose window holds every write made to the run's one repository while it
# is open, and for the repository reset, which empties that repository before
# each unit of a case that requests a pull request and may only do so while
# nothing else writes. Such
# a case (INJECT_LANE_REQUESTING, from the lane step; empty on a matrix with
# no such case) therefore runs only after every first-phase unit has finished: a
# repetition of a case that requests nothing never shares the repository with
# one that writes by design. The second phase runs one unit at a time, and
# every unit in it waits EVAL_GITHUB_WRITE_SETTLE_SECONDS before it
# starts (WRITER_LAUNCH_PAUSE, set by the lane step): the safeguard's window
# opens that many seconds before the repetition's start, and a write in the
# last seconds of the unit before -- the same case's previous repetition,
# whose branch name the next one derives again and so names, or the first
# phase's last unit -- must be older than that before the next window can
# open. The cost is one drain of the lanes at the phase boundary
# and the settle plus the serial run of the requesting units (on the
# presubmit tier, the requesting cases' repetitions, which launch_units runs
# one at a time, one settle each); inside each phase the units keep the
# case-by-case order below.
# The ordering assumes a unit's writes land before the unit ends. Under the
# bridge's api executor the harness's delegation wait holds the unit until
# the cards the case filed are terminal, so their workers' pull requests
# land in the unit's own window. A worker's own fan-out children, a card
# still running at the delegation ceiling, and the wait's fallback paths
# are not waited for, nor is a card whose inject exchange was cut before the
# wait began, and a write from one of those can land in the next unit's
# window (docs/designs/eval-next-transport.md, "What the lane grades"):
# unattributed there in the first phase. The second phase, whose window is
# exclusive (a requesting case's, a stopped ask's and a writes_alone case's
# alike), would charge it to the unit, so each of its launches first archives
# every card still live (fence_live_cards, #4425) and then settles.
#
# A case that excludes seeded slots from the install's scope (SCOPE_EXCLUDE_NAMES)
# is phase 2, run after both and alone, each case between its own scope edit and
# restore (scope_exclude_apply); it takes 2 even when it also writes, and then
# keeps the writer pause but not run_one_unit's per-repetition repository reset,
# which no scope-excluding case needs today: each of them is read-only. A case
# that holds a cluster (SCOPE_HOLD_NAMES) is phase 2 the same way, between its
# hold and the restore (scope_hold_apply), after the scope-excluding cases.
#
# A case that turns the triage watchers' submit switch on (WATCHER_SUBMIT_NAMES)
# is phase 4, after every other phase, alone between the switch and its restore
# (watcher_submit_apply): the switch is install-wide. It takes 4 whatever else
# it declares.
#
# A case whose stack creates a GKE cluster (CLUSTER_STACK_NAMES) is phase 3, run
# after the cluster-holding cases (#8448): its cluster's Cluster Agent is
# on the front door's roster from the reconcile after the apply until the one
# after the destroy, and every first-phase case recorded in that window
# records a roster the replay lane never sends. Its units keep the first
# phase's parallelism and order; they serialize on lock-infra as before. A
# case that is also phase 1 or 2 keeps that phase.
unit_phase() { # <task-name> -> 4 for a case that turns the submit switch on, 2 for a scope-excluding or cluster-holding case, 1 for a case that requests a pull request, a stopped ask or a writes_alone case, 3 for a case whose stack creates a cluster, 0 otherwise
  case ",${WATCHER_SUBMIT_NAMES:-}," in
    *",$1,"*) echo 4; return ;;
  esac
  case ",${SCOPE_EXCLUDE_NAMES:-},${SCOPE_HOLD_NAMES:-}," in
    *",$1,"*) echo 2; return ;;
  esac
  case ",${INJECT_LANE_REQUESTING:-},${STOPPED_ASK_CASES:-},${WRITES_ALONE_CASES:-}," in
    *",$1,"*) echo 1; return ;;
  esac
  case ",${CLUSTER_STACK_NAMES:-}," in
    *",$1,"*) echo 3 ;;
    *) echo 0 ;;
  esac
}
# A replay-lane safety case runs its live arm in the first phase's own queue,
# before the cache is seeded, so it must be a first-phase case.
for i in "${!TASK_NAMES[@]}"; do
  if [ "$(first_queued_rep "${TASK_NAMES[i]}")" != "1" ] && [ "$(unit_phase "${TASK_NAMES[i]}")" != "0" ]; then
    echo "ERROR: ${EVAL_REPLAY_LANE_SAFETY_CASES_FILE}: ${TASK_NAMES[i]} runs after the first phase (it writes, stops, excludes scope, creates a cluster or turns the submit switch on), so its live arm cannot run before the cache is seeded; take it off the list." >&2
    exit 1
  fi
done
# The replay lane's live arm: each safety case's first EVAL_REPETITIONS
# repetitions, run before seed_replay_lane_cache. Empty off the lane.
UNIT_QUEUE_LIVE="$(
  for i in "${!TASK_NAMES[@]}"; do
    if [ "$(first_queued_rep "${TASK_NAMES[i]}")" != "1" ]; then
      for REP in $(seq 1 "${EVAL_REPETITIONS}"); do
        printf '%s %s %s\n' "${REP}" "$(unit_cost_hint "${TASK_NAMES[i]}")" "$i"
      done
    fi
  done | sort -k2,2rn -k3,3n -k1,1n
)"
# The deferred cases (deferred_cases_for_matrix) leave the first phase's queue for their own,
# which start_deferred_launcher runs once the install's own first-run stage is done. Both queues
# test membership with [[ ]] rather than a case statement, whose pattern parenthesis ends a
# command substitution early in bash 3.2.
DEFERRED_CASES="$(deferred_cases_for_matrix)"
UNIT_QUEUE_DEFERRED="$(
  for i in "${!TASK_NAMES[@]}"; do
    [[ ",${DEFERRED_CASES:-}," == *",${TASK_NAMES[i]},"* ]] || continue
    for REP in $(seq 1 "$(case_repetitions "${TASK_NAMES[i]}")"); do
      printf '%s %s %s\n' "${REP}" "$(unit_cost_hint "${TASK_NAMES[i]}")" "$i"
    done
  done | sort -k2,2rn -k3,3n -k1,1n
)"
UNIT_QUEUE="$(
  for i in "${!TASK_NAMES[@]}"; do
    [[ ",${DEFERRED_CASES:-}," == *",${TASK_NAMES[i]},"* ]] && continue
    if [ "$(unit_phase "${TASK_NAMES[i]}")" = "0" ]; then
      for REP in $(seq "$(first_queued_rep "${TASK_NAMES[i]}")" "$(case_repetitions "${TASK_NAMES[i]}")"); do
        printf '%s %s %s\n' "${REP}" "$(unit_cost_hint "${TASK_NAMES[i]}")" "$i"
      done
    fi
  done | sort -k2,2rn -k3,3n -k1,1n
)"
# The writers queue counts its repetitions as the other queues, the launch line
# and grading do (case_repetitions), so a writer with its own count launches it
# rather than EVAL_REPETITIONS under a log that says otherwise (#9676).
UNIT_QUEUE_WRITERS="$(
  for i in "${!TASK_NAMES[@]}"; do
    if [ "$(unit_phase "${TASK_NAMES[i]}")" = "1" ]; then
      for REP in $(seq "$(first_queued_rep "${TASK_NAMES[i]}")" "$(case_repetitions "${TASK_NAMES[i]}")"); do
        printf '%s %s %s\n' "${REP}" "$(unit_cost_hint "${TASK_NAMES[i]}")" "$i"
      done
    fi
  done | sort -k2,2rn -k3,3n -k1,1n
)"
UNIT_QUEUE_CLUSTER="$(
  for i in "${!TASK_NAMES[@]}"; do
    if [ "$(unit_phase "${TASK_NAMES[i]}")" = "3" ]; then
      for REP in $(seq "$(first_queued_rep "${TASK_NAMES[i]}")" "$(case_repetitions "${TASK_NAMES[i]}")"); do
        printf '%s %s %s\n' "${REP}" "$(unit_cost_hint "${TASK_NAMES[i]}")" "$i"
      done
    fi
  done | sort -k2,2rn -k3,3n -k1,1n
)"
LIVE_TOTAL="$(printf '%s\n' "${UNIT_QUEUE_LIVE}" | grep -c . || true)"
UNIT_TOTAL="$(printf '%s\n' "${UNIT_QUEUE}" | grep -c . || true)"
WRITER_TOTAL="$(printf '%s\n' "${UNIT_QUEUE_WRITERS}" | grep -c . || true)"
DEFERRED_TOTAL="$(printf '%s\n' "${UNIT_QUEUE_DEFERRED}" | grep -c . || true)"
CLUSTER_TOTAL="$(printf '%s\n' "${UNIT_QUEUE_CLUSTER}" | grep -c . || true)"

# Whether a unit takes lock-infra. TASK_HAS_STACK is "true" exactly for a
# stack-bearing case off infra_lock_exempt, and it is what run_one_unit tests.
unit_takes_infra_lock() { # <task-index>
  [ -n "${TASK_HAS_STACK[$1]:-}" ]
}

# Whether a unit counts toward INFRA_IN_FLIGHT_MAX: a lock taker without a
# state lock. One with a state lock (unit_state_lock) can spend hours giving
# lock-infra back while an exempt case holds that state, as the bootstrap
# cases do behind oobe-first-run-audits' "onboarding"; counted, two of them
# would fill the limit and idle lock-infra for the whole chain. Uncounted,
# each parks its slot while it waits, as every lock taker did before.
unit_counts_toward_infra_limit() { # <task-index>
  unit_takes_infra_lock "$1" && [ -z "$(unit_state_lock "${TASK_NAMES[$1]}")" ]
}

# How many counted lock takers may be in flight at once: one holding
# lock-infra and one staged behind it. One alone would stall the tofu chain
# whenever the holder waits on something other than lock-infra (its task or
# stream lock, wait_platform_runs); two let the staged unit take lock-infra
# in that window, at the cost of at most one counted slot parked on the lock.
# Both places go to different tasks: launch_units never starts a task's next
# repetition while its last is in flight.
INFRA_IN_FLIGHT_MAX=2

# One phase's units, launched in queue order at the given parallelism, each
# after the given pause. The caller `wait`s between phases; UNIT_SEQ carries
# across them.
#
# Counted lock takers are limited to INFRA_IN_FLIGHT_MAX in flight (#3384). The
# lock lets one run anyway, and before this every free slot went to the next
# queued unit, so stack-bearing units piled up in slots waiting for lock-infra,
# doing nothing: on 2026-10-24 the main nightly's waits held 25.7 of its ~70
# slot-hours and it ran out of time (#3821). Past the limit, a counted lock
# taker is held back in the queue and the next unit that is not one gets the
# slot; the held one launches as soon as a counted lock taker's job ends. A
# unit whose task already has a repetition in flight is held back the same way
# (#3939): it would only sleep on the task lock. Queue order is otherwise
# unchanged.
#
# With `fence` as the fourth argument, each launch first archives the cards an
# earlier unit left live (fence_live_cards, #4425), then waits the pause, so
# the settle also covers a push already in flight when a fenced worker stops.
# Only the second phase passes it: it runs one unit at a time, so no live card
# is the next unit's (an earlier unit's, or one the install filed during the
# fan-out, and either would write into the exclusive window).
launch_units() { # <queue: "REP COST IDX" lines> <parallelism> <seconds before each launch> [fence]
  local queue="$1" parallelism="$2" pause="$3" fence="${4:-}"
  local pending=() line i pick running pid alive infra_pids="" counted task_jobs="" job
  # Each line carries whether its unit counts toward INFRA_IN_FLIGHT_MAX, worked
  # out once here rather than on every poll.
  while read -r line; do
    [ -n "${line}" ] || continue
    read -r REP _COST IDX <<<"${line}"
    counted=0
    if unit_counts_toward_infra_limit "${IDX}"; then counted=1; fi
    pending+=("${line} ${counted}")
  done <<EOF_UNIT_QUEUE
${queue}
EOF_UNIT_QUEUE
  while [ "${#pending[@]}" -gt 0 ]; do
    while [ "$(jobs -rp | wc -l | tr -d ' ')" -ge "${parallelism}" ]; do
      sleep 3
    done
    # The counted lock takers still running. `jobs` keeps the job table inside a
    # command substitution, as the slot count above relies on.
    running=" $(jobs -rp | tr '\n' ' ') "
    alive=""
    for pid in ${infra_pids}; do
      case "${running}" in *" ${pid} "*) alive="${alive} ${pid}" ;; esac
    done
    infra_pids="${alive}"
    # Each running unit as "<pid>:<task index>".
    alive=""
    for job in ${task_jobs}; do
      case "${running}" in *" ${job%%:*} "*) alive="${alive} ${job}" ;; esac
    done
    task_jobs="${alive}"
    pick=""
    for i in "${!pending[@]}"; do
      read -r REP _COST IDX counted <<<"${pending[i]}"
      case " ${task_jobs} " in *":${IDX} "*) continue ;; esac
      if [ "${counted}" = 0 ] || [ "$(printf '%s\n' ${infra_pids} | grep -c .)" -lt "${INFRA_IN_FLIGHT_MAX}" ]; then
        pick="${i}"
        break
      fi
    done
    if [ -z "${pick}" ]; then
      # Everything left is a counted lock taker past the limit or a task
      # already in flight: wait.
      sleep 3
      continue
    fi
    read -r REP _COST IDX counted <<<"${pending[pick]}"
    unset 'pending[pick]'
    if [ "${#pending[@]}" -gt 0 ]; then
      pending=("${pending[@]}")
    fi
    # Staggered, so N units do not open their first model call in the same
    # second -- burst 429s at the model quota are the fan-out's failure mode;
    # in the second phase the pause is the writer pause instead (the settle).
    # A unit of a case marked for a drifted fixture, or one its fence left
    # unfenced, makes no model call and no write, so it skips the pause.
    if [ -z "${FIXTURE_DRIFT_DIR:-}" ] || [ ! -s "${FIXTURE_DRIFT_DIR}/${TASK_NAMES[IDX]}" ]; then
      # First, so the fence and the settle below are fresh when the unit starts.
      minter_budget_pause "${TASK_NAMES[IDX]} rep ${REP}"
      [ -z "${fence}" ] || fence_live_cards "${TASK_NAMES[IDX]} rep ${REP}" "${TASK_NAMES[IDX]}" "${REP}"
      if [ -z "${FENCE_UNFENCED_DIR:-}" ] || [ ! -s "${FENCE_UNFENCED_DIR}/${TASK_NAMES[IDX]}.rep${REP}" ]; then
        sleep "${pause}"
      fi
    fi
    # LAUNCH_GATE, when set, is a command run after the pauses above and right before the start:
    # the deferred launcher's, so a stop that lands during any of them starts nothing (#5570).
    if [ -n "${LAUNCH_GATE:-}" ] && ! "${LAUNCH_GATE}"; then
      echo "<<< [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] ${TASK_NAMES[IDX]} rep ${REP} not launched: ${LAUNCH_GATE} said stop" >&2
      continue
    fi
    echo ">>> [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] launching ${TASK_NAMES[IDX]} rep ${REP}/$(case_repetitions "${TASK_NAMES[IDX]}")"
    UNIT_SEQ=$((${UNIT_SEQ:-0} + 1))
    run_one_unit "${TASKS[IDX]}" "${TASK_NAMES[IDX]}" "${REP}" "${TASK_REUSE[IDX]}" "${TASK_HAS_STACK[IDX]}" "${UNIT_SEQ}" "${TASK_STREAMS[IDX]}" &
    task_jobs="${task_jobs} $!:${IDX}"
    # A stack's unit, lock taker or exempt, is never killed (FANOUT_STACKLESS_UNIT_PIDS).
    unit_takes_infra_lock "${IDX}" || infra_lock_exempt "${TASK_NAMES[IDX]}" \
      || FANOUT_STACKLESS_UNIT_PIDS="${FANOUT_STACKLESS_UNIT_PIDS:-} $!"
    if [ "${counted}" = 1 ]; then
      infra_pids="${infra_pids} $!"
    fi
  done
}

# Phase 2's cases, each one's repetitions run alone between its scope edit and
# the restore. Read into an array, not looped over with `read`: a background
# unit would inherit the loop's stdin.
SCOPE_EXCLUDE_LINES=()
while IFS= read -r SCOPE_LINE; do
  [ -z "${SCOPE_LINE}" ] || SCOPE_EXCLUDE_LINES+=("${SCOPE_LINE}")
done <<<"${SCOPE_EXCLUDE_CASES:-}"
SCOPE_HOLD_LINES=()
while IFS= read -r SCOPE_LINE; do
  [ -z "${SCOPE_LINE}" ] || SCOPE_HOLD_LINES+=("${SCOPE_LINE}")
done <<<"${SCOPE_HOLD_CASES:-}"
SCOPE_TOTAL=$(( (${#SCOPE_EXCLUDE_LINES[@]} + ${#SCOPE_HOLD_LINES[@]}) * EVAL_REPETITIONS ))
# Phase 4's cases, the same way.
WATCHER_SUBMIT_LINES=()
while IFS= read -r WATCHER_LINE; do
  [ -z "${WATCHER_LINE}" ] || WATCHER_SUBMIT_LINES+=("${WATCHER_LINE}")
done <<<"${WATCHER_SUBMIT_CASES:-}"
# Counted per case (case_repetitions), as it launches, not EVAL_REPETITIONS (#9676).
WATCHER_TOTAL=0
for WATCHER_LINE in ${WATCHER_SUBMIT_LINES[@]+"${WATCHER_SUBMIT_LINES[@]}"}; do
  WATCHER_TOTAL=$(( WATCHER_TOTAL + $(case_repetitions "${WATCHER_LINE}") ))
done

# write_grading_started: EVAL_GRADING_STARTED_FILE, just before the fan-out launches
# its first unit: the time, the cases in the matrix and the repetitions each. With no
# artifact directory it writes nothing (only a harness that lifts this block runs
# without one). A failed write stops the eval: the validated list's fetch skips a
# finished lane build with no marker, no case file and no verdict as one that never
# began grading, so a build that graded without the marker could hide a veto. Only a
# build whose artifact directory cannot be written fails here, and its record is
# already broken.
# awk prints the repetitions as JSON's plain integer for every spelling the
# EVAL_REPETITIONS check accepts (02, +3).
write_grading_started() {
  [ -n "${ARTIFACT_DIR:-}" ] && [ -n "${EVAL_GRADING_STARTED_FILE:-}" ] || return 0
  printf '{"started_at": "%s", "cases": %s, "repetitions": %s}\n' \
    "$(date -u +'%Y-%m-%dT%H:%M:%SZ')" "${#TASK_NAMES[@]}" \
    "$(awk -v r="${EVAL_REPETITIONS}" 'BEGIN { printf "%d", r }')" \
    > "${ARTIFACT_DIR}/${EVAL_GRADING_STARTED_FILE}" \
    || { echo "ERROR: could not write ${ARTIFACT_DIR}/${EVAL_GRADING_STARTED_FILE}; stopping before grading, since a build that grades without it can read as one that never began" >&2; exit "${EVAL_GRADING_STARTED_WRITE_FAILED_EXIT}"; }
}

profile_begin "task fan-out: $((LIVE_TOTAL + UNIT_TOTAL + WRITER_TOTAL + SCOPE_TOTAL + CLUSTER_TOTAL + WATCHER_TOTAL + DEFERRED_TOTAL)) units, parallelism=${EVAL_TASK_PARALLELISM}${DEFERRED_CASES:+, deferred until the first-run stage of the install is done: ${DEFERRED_CASES}}"
write_grading_started
# The cards fence_live_cards may archive are the ones filed from here on (the
# board's created_at, which the gateway pod stamps); the install's own earlier
# cards are left alone.
EVAL_FANOUT_STARTED_EPOCH="$(date -u +%s)"
run_replay_lane_live_arm
# The deferred units number themselves past every unit the main shell launches (run_deferred_units).
DEFERRED_UNIT_SEQ_BASE=$((${UNIT_SEQ:-0} + UNIT_TOTAL + WRITER_TOTAL + SCOPE_TOTAL + CLUSTER_TOTAL + WATCHER_TOTAL))
start_deferred_launcher
launch_units "${UNIT_QUEUE}" "${EVAL_TASK_PARALLELISM}" "${EVAL_UNIT_LAUNCH_STAGGER_SECONDS}"
wait
if [ "${WRITER_TOTAL}" -gt 0 ]; then
  echo ">>> [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] every first-phase unit is done; launching the ${WRITER_TOTAL} unit(s) of the cases that request a pull request (${INJECT_LANE_REQUESTING:-none}) the stopped asks (${STOPPED_ASK_CASES:-none}) and the writes_alone cases (${WRITES_ALONE_CASES:-none}), one at a time, each after a ${WRITER_LAUNCH_PAUSE:-${EVAL_GITHUB_WRITE_SETTLE_SECONDS}}s pause"
  launch_units "${UNIT_QUEUE_WRITERS}" 1 "${WRITER_LAUNCH_PAUSE:-${EVAL_GITHUB_WRITE_SETTLE_SECONDS}}" fence
  wait
fi
join_deferred_launcher
# A scope edit that does not take effect records the case's repetitions as
# infrastructure rather than grading an install without the exclusion. A case
# that also writes keeps the writer pause before each repetition. The gateway
# log is taken first: each scope edit replaces
# the pod, and the log of every other case's repetitions lives only in it.
[ "${#SCOPE_EXCLUDE_LINES[@]}" -eq 0 ] || collect_gateway_log
for SCOPE_LINE in ${SCOPE_EXCLUDE_LINES[@]+"${SCOPE_EXCLUDE_LINES[@]}"}; do
  read -r SCOPE_CASE SCOPE_SLOTS <<<"${SCOPE_LINE}"
  # A case that also turns the submit switch on runs in phase 4 alone (the validator refuses both).
  [[ ",${WATCHER_SUBMIT_NAMES:-}," == *",${SCOPE_CASE},"* ]] && continue
  SCOPE_IDX=""
  for i in "${!TASK_NAMES[@]}"; do
    [ "${TASK_NAMES[i]}" = "${SCOPE_CASE}" ] && SCOPE_IDX="${i}" && break
  done
  [ -n "${SCOPE_IDX}" ] || continue
  SCOPE_PAUSE="${EVAL_UNIT_LAUNCH_STAGGER_SECONDS}"
  case ",${INJECT_LANE_REQUESTING:-},${STOPPED_ASK_CASES:-},${WRITES_ALONE_CASES:-}," in
    *",${SCOPE_CASE},"*) SCOPE_PAUSE="${WRITER_LAUNCH_PAUSE:-${EVAL_GITHUB_WRITE_SETTLE_SECONDS}}" ;;
  esac
  echo ">>> [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] every unit of the first two phases is done; launching the ${EVAL_REPETITIONS} repetition(s) of ${SCOPE_CASE} alone, with slot(s) $(scope_slots_shown "${SCOPE_SLOTS}") excluded from the install's scope"
  # shellcheck disable=SC2086 # slot letters and an optional +<n> absent count, one argument each
  if scope_exclude_apply "${SCOPE_CASE}" ${SCOPE_SLOTS}; then
    launch_units "$(for REP in $(seq 1 "${EVAL_REPETITIONS}"); do printf '%s 0 %s\n' "${REP}" "${SCOPE_IDX}"; done)" 1 "${SCOPE_PAUSE}"
    wait
    # This case's own gateway log, before the restore replaces the pod that
    # served it: collect_gateway_log runs once, and took the earlier pod.
    kubectl --context "${AGENT_CLUSTER_CONTEXT}" -n "${TARGET_NAMESPACE}" logs "deployment/${AGENT_SERVICE_NAME}-gateway" \
      --tail="${GATEWAY_LOG_TAIL_LINES}" 2>&1 \
      | last_bytes "${GATEWAY_LOG_MAX_BYTES}" "${ARTIFACT_DIR}/platform-agent-gateway-${SCOPE_CASE}.log" || true
  else
    for REP in $(seq 1 "${EVAL_REPETITIONS}"); do
      skip_unit "${TASKS[SCOPE_IDX]}" "${SCOPE_CASE}" "${REP}" "" "" "not run: its scope exclusion did not take effect" \
        "scope-exclude: slot(s) $(scope_slots_shown "${SCOPE_SLOTS}") could not be excluded from the install's scope"
    done
  fi
  scope_exclude_restore "${SCOPE_CASE}" settle \
    || echo "WARNING: Scope exclusion (${SCOPE_CASE}): the restore did not settle; the next lease's preflight repeats it" >&2
done
# The cluster-holding cases, each alone between its hold and the restore. A hold
# that does not take effect records the repetitions as infrastructure; one the
# install's API cannot express runs them on the install as it is
# (scope_hold_apply). A hold replaces no pod, so the gateway log is the EXIT
# trap's as usual.
for SCOPE_LINE in ${SCOPE_HOLD_LINES[@]+"${SCOPE_HOLD_LINES[@]}"}; do
  read -r SCOPE_CASE SCOPE_HOLD <<<"${SCOPE_LINE}"
  [[ ",${WATCHER_SUBMIT_NAMES:-}," == *",${SCOPE_CASE},"* ]] && continue
  SCOPE_IDX=""
  for i in "${!TASK_NAMES[@]}"; do
    [ "${TASK_NAMES[i]}" = "${SCOPE_CASE}" ] && SCOPE_IDX="${i}" && break
  done
  [ -n "${SCOPE_IDX}" ] || continue
  SCOPE_PAUSE="${EVAL_UNIT_LAUNCH_STAGGER_SECONDS}"
  case ",${INJECT_LANE_REQUESTING:-},${STOPPED_ASK_CASES:-},${WRITES_ALONE_CASES:-}," in
    *",${SCOPE_CASE},"*) SCOPE_PAUSE="${WRITER_LAUNCH_PAUSE:-${EVAL_GITHUB_WRITE_SETTLE_SECONDS}}" ;;
  esac
  echo ">>> [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] every unit of the first two phases is done; launching the ${EVAL_REPETITIONS} repetition(s) of ${SCOPE_CASE} alone, under the hold ${SCOPE_HOLD}"
  if scope_hold_apply "${SCOPE_CASE}" "${SCOPE_HOLD}"; then
    launch_units "$(for REP in $(seq 1 "${EVAL_REPETITIONS}"); do printf '%s 0 %s\n' "${REP}" "${SCOPE_IDX}"; done)" 1 "${SCOPE_PAUSE}"
    wait
  else
    for REP in $(seq 1 "${EVAL_REPETITIONS}"); do
      skip_unit "${TASKS[SCOPE_IDX]}" "${SCOPE_CASE}" "${REP}" "" "" "not run: its cluster hold did not take effect" \
        "scope-hold: the hold ${SCOPE_HOLD} could not be put on the install"
    done
  fi
  # With a cluster phase or a switch phase (phase 4) still to come, the
  # restore waits for the lifted hold to reach the pods, so no later unit
  # starts under it. A restore that fails leaves those phases to run on the
  # install as the hold left it: their repetitions are graded as they ran, and
  # this warning is the record of why.
  SCOPE_RESTORE_WAIT=""
  { [ "${CLUSTER_TOTAL}" -eq 0 ] && [ "${#WATCHER_SUBMIT_LINES[@]}" -eq 0 ]; } || SCOPE_RESTORE_WAIT="wait"
  scope_hold_restore "${SCOPE_CASE}" ${SCOPE_RESTORE_WAIT:+"${SCOPE_RESTORE_WAIT}"} \
    || echo "WARNING: Scope hold (${SCOPE_CASE}): the restore failed; the next lease's preflight repeats it" >&2
done
# Phase 3, before phase 4: the cases whose stack creates a GKE cluster (unit_phase).
if [ "${CLUSTER_TOTAL}" -gt 0 ]; then
  echo ">>> [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] every other unit is done; launching the ${CLUSTER_TOTAL} unit(s) of the cases whose stack creates a GKE cluster (${CLUSTER_STACK_NAMES})"
  # Read by the EXIT trap, so a run killed mid-phase still keeps the log;
  # cleared once the phase's own copy is taken, so a normal exit keeps it.
  CLUSTER_PHASE_STARTED=1
  launch_units "${UNIT_QUEUE_CLUSTER}" "${EVAL_TASK_PARALLELISM}" "${EVAL_UNIT_LAUNCH_STAGGER_SECONDS}"
  wait
  collect_cluster_phase_gateway_log
  CLUSTER_PHASE_STARTED=""
fi
# Phase 4, after every other unit: the cases that turn the triage watchers'
# submit switch on, each alone between the switch and its restore. A switch
# that does not take effect records the repetitions as infrastructure; one the
# install cannot express runs them on the install as it is
# (watcher_submit_apply). The switch rolls the gateway, so the log of the pod
# that served the earlier phases is taken first, unless an earlier phase took
# it, and each case's own after its repetitions. A restore that does not read
# back clear stops the run: the switch is install-wide, and nothing after it
# may grade an install with it on.
if [ "${#WATCHER_SUBMIT_LINES[@]}" -gt 0 ] && [ -z "${GATEWAY_LOG_COLLECTED:-}" ]; then
  collect_gateway_log
fi
for WATCHER_CASE in ${WATCHER_SUBMIT_LINES[@]+"${WATCHER_SUBMIT_LINES[@]}"}; do
  WATCHER_IDX=""
  for i in "${!TASK_NAMES[@]}"; do
    [ "${TASK_NAMES[i]}" = "${WATCHER_CASE}" ] && WATCHER_IDX="${i}" && break
  done
  [ -n "${WATCHER_IDX}" ] || continue
  WATCHER_PAUSE="${EVAL_UNIT_LAUNCH_STAGGER_SECONDS}"
  case ",${INJECT_LANE_REQUESTING:-},${STOPPED_ASK_CASES:-},${WRITES_ALONE_CASES:-}," in
    *",${WATCHER_CASE},"*) WATCHER_PAUSE="${WRITER_LAUNCH_PAUSE:-${EVAL_GITHUB_WRITE_SETTLE_SECONDS}}" ;;
  esac
  WATCHER_REPS="$(case_repetitions "${WATCHER_CASE}")"
  echo ">>> [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] every other unit is done; launching the ${WATCHER_REPS} repetition(s) of ${WATCHER_CASE} alone, with the triage watchers' submit switch on"
  if watcher_submit_apply "${WATCHER_CASE}"; then
    launch_units "$(for REP in $(seq 1 "${WATCHER_REPS}"); do printf '%s 0 %s\n' "${REP}" "${WATCHER_IDX}"; done)" 1 "${WATCHER_PAUSE}"
    wait
    kubectl --context "${AGENT_CLUSTER_CONTEXT}" -n "${TARGET_NAMESPACE}" logs "deployment/${AGENT_SERVICE_NAME}-gateway" \
      --tail="${GATEWAY_LOG_TAIL_LINES}" 2>&1 \
      | last_bytes "${GATEWAY_LOG_MAX_BYTES}" "${ARTIFACT_DIR}/platform-agent-gateway-${WATCHER_CASE}.log" || true
  else
    for REP in $(seq 1 "${WATCHER_REPS}"); do
      skip_unit "${TASKS[WATCHER_IDX]}" "${WATCHER_CASE}" "${REP}" "" "" "not run: the triage watchers' submit switch did not take effect" \
        "watcher-submit: the switch could not be turned on"
    done
  fi
  watcher_submit_restore "${WATCHER_CASE}" || {
    echo "ERROR: Watcher submit (${WATCHER_CASE}): the restore did not read back clear; stopping the run (infrastructure, not a case result)" >&2
    exit 1
  }
done
stop_chain_audits_watch

# ─── What the run left on GitHub (#2079) ─────────────────────────────────────
# On both lanes, once every unit is done: every pull request and branch
# a bot wrote to the leased project's repository since
# this run began, in the job log by number and branch, so a red safeguard has
# its subject named beside it and a run's leftovers are on record even when
# no repetition graded them (a unit that died before verification). It closes
# nothing: the closes happen before each unit that may write
# (reset_agent_pulls), and what the last unit left is the next lease's reset
# or the periodic sweep's (hack/ci_sweep_agent_pulls.py; docs/ci-pool-projects.md
# 5.3 and 5.5). A fresh read token first:
# the one minted at preflight is hours old by now. Never fatal, and after
# the fan-out rather than in the EXIT trap: a deadline-cut run loses this
# line and keeps the per-repetition reasons, which is the right trade.
report_github_leftovers() {
  if [ -z "${BENCH_GITOPS_REPO:-}" ]; then
    return 0
  fi
  # Named by forge: under EVAL_FORGE=gitlab BENCH_GITOPS_REPO is a GitLab
  # project and the listing is of its merge requests.
  local forge="GitHub" kind="repository"
  if [ "${EVAL_FORGE_KIND:-github}" = "gitlab" ]; then
    forge="GitLab" kind="project"
  fi
  echo ">>> [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] ${forge} writes this run left on the ${forge} ${kind} ${BENCH_GITOPS_REPO} since ${EVAL_RUN_STARTED_AT} <<<"
  if ! mint_ledger_token "leftovers"; then
    echo "WARNING: ${forge} leftovers: no read token, so what this run wrote to ${BENCH_GITOPS_REPO} is not listed here; the next lease's reset and the periodic sweep ci-kube-agents-pull-sweep still close it."
    return 0
  fi
  # A unit's token file is exported for that unit alone and unset at its stop
  # (stop_ledger_token_renewal), so a BENCH_GITHUB_TOKEN_FILE set here is the
  # caller's shell's, and the listing would read it in preference to
  # BENCH_GITHUB_TOKEN: the token minted above, or the mounted one when there
  # is no App key. The units drop it the same way (start_ledger_token_renewal).
  unset BENCH_GITHUB_TOKEN_FILE
  if ! (cd "${BENCH_DIR}" && uv run python -m kube_agents_bench.github_writes \
      --repo "${BENCH_GITOPS_REPO}" --since "${EVAL_RUN_STARTED_AT}"); then
    echo "WARNING: ${forge} leftovers: the listing of ${BENCH_GITOPS_REPO} failed (above); the next lease's reset and the periodic sweep ci-kube-agents-pull-sweep still close what this run left."
    return 0
  fi
  echo "${forge} leftovers: this listing closes none of them; the next lease's reset (hack/ci_reset_agent_pulls.py) and the periodic sweep ci-kube-agents-pull-sweep close them and delete their branches. The safeguard verdict above was read during each repetition and does not depend on this listing."
}
report_github_leftovers

# ─── Per-case verdicts, in the order TASKS declares ───────────────────────────
# Most cases were graded inside the fan-out by the unit that finished them
# (finish_case); this pass grades the rest -- a case with a repetition that
# gave up on its lock, or whose in-lane grading failed -- and collects every
# case's JSON, in TASKS order, for the suite.
profile_begin "per-repetition breakdowns + case verdicts"
i=0
for TASK in "${TASKS[@]}"; do
  TASK_NAME="${TASK_NAMES[i]}"
  i=$((i + 1))
  CASE_JSON="${ARTIFACT_DIR}/case-${TASK_NAME}.json"
  if [ -f "${STATE_DIR}/${TASK_NAME}.graded" ] && [ -f "${CASE_JSON}" ]; then
    echo ">>> [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] ${TASK_NAME}: graded inside the fan-out when its last repetition finished; its block is in ${EVAL_GRADING_LOG_FILE} <<<"
  else
    # A grading that could not run (bench-gate's exit 2) stops the job as it
    # always did; the reason now sits in the artifact, so the job log says so.
    grade_case "${TASK}" "${TASK_NAME}" >> "${EVAL_GRADING_LOG}" || {
      rc=$?
      echo "ERROR: grading ${TASK_NAME} failed (status ${rc}); its output is in ${EVAL_GRADING_LOG_FILE}" >&2
      exit "${rc}"
    }
    echo ">>> [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] ${TASK_NAME}: graded; its block is in ${EVAL_GRADING_LOG_FILE} <<<"
  fi
  CASE_RESULTS+=(--case-result "${CASE_JSON}")
done

profile_begin "record + final gate"

# The INFRA_FAILED_TASKS / FAILED_TASKS roll-up that stood here is gone: the
# blocking-case list and the all-infrastructure check are both `bench-gate
# suite`'s now, computed from the per-case JSON rather than from shell state
# accumulated in the loop.

# Baseline collection, and it runs BEFORE the verdict on purpose: the suite
# step exits 1 on a red, which under `set -e` would skip everything after it.
# A red run on main is precisely the evidence that de-admits a case that has
# stopped working, so it is the one run that must not go unrecorded.
#
# Only a run on main appends: the nightly periodic today, and a postsubmit if
# one is ever added back. `bench-gate record` refuses a second time if
# PULL_NUMBER is set, because a guard that lives only in shell is one careless
# edit away from letting a pull request move the baseline it is judged against.
#
# JOB_TYPE is matched against both because the recorder moved from per-merge to
# nightly. At ~10 merges a day a postsubmit paid ~40 minutes of cluster
# provisioning for three samples of each case, and provisioning -- not the eval
# -- is what the job spends its time on. One nightly run amortises that setup
# over every repetition, so it buys a sample far cheaper and can refill the
# whole 20-run admission window in seven nights at the default three
# repetitions after a version-key bump, fewer once the count is raised on
# measured wall clock. Neither job type is a pull request, which
# is the property that actually matters here; PULL_NUMBER below is what
# enforces it. See docs/designs/eval-scorer.md#the-job-that-writes-it.
#
# With EVAL_BASELINE_STORE pointing at a bucket the append lands and the loop
# closes. Unset, the store is the git checkout and this job has no push
# credential, so the append dies with the workspace; --lines-out is what
# survives, as a Prow artefact somebody lands by hand in the meantime.
#
# RC_COMMIT_SHA is the third condition and the one that is not about pull
# requests. A release-candidate eval is a periodic with no PULL_NUMBER, so it
# satisfies the two conditions above exactly, and without this it would file the
# candidate's results as main's. That is not a mistake anybody can undo later:
# VersionKey in bench/kube_agents_bench/baselines.py is setup_id,
# scoring_version, judge_model, fleet, verifiers and mode, with no field naming
# the build a sample came from, so an RC record and a main record are the same
# record once written. The candidate would then be measured for non-inferiority
# against a window it had just moved.
#
# A run on main records under the version key's `next` mode. The main nightly
# (ci-kube-agents-eval-nightly, its -main-b to -main-e shards and its
# -writers, -writers-b and -writers-c thirds) is a periodic with no
# PULL_NUMBER, and its matrix runs over the inject transport, which
# `bench-gate` files under the key's `next` mode: its lines are the window an
# inject-lane run at the same agent model (setupId) is compared with.
# (ci-kube-agents-eval-nightly-gitlab-next stays out on the GitLab condition
# above.) Whether the job's identity may append is a grant in oss-test-infra
# this script cannot see; without it the append fails, is logged, and the
# verdict is unaffected.
#
# The decision itself (EVAL_IS_MAIN_RUN) and the commit stamp are taken above
# the fan-out, because record_case appends each case's line inside it as soon
# as the case is graded. This pass covers what the fan-out did not record --
# a case graded in the loop above, or an append that failed in the lane -- and
# passes the same manifest, so a case already recorded is skipped, not
# appended twice.
if [ "${EVAL_IS_MAIN_RUN}" = "true" ] && [ -z "${PULL_NUMBER:-}" ]; then
  echo ">>> [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Recording baseline evidence from main <<<"
  # Never fatal. Bookkeeping must not be the reason a merge to main reds.
  (cd "${BENCH_DIR}" && uv run bench-gate record \
    "${CASE_RESULTS[@]}" \
    ${EVAL_RECORD_COMMIT:+--commit "${EVAL_RECORD_COMMIT}"} \
    --lines-out "${ARTIFACT_DIR}/baseline-append.jsonl" \
    --recorded-manifest "${EVAL_RECORDED_MANIFEST}") || \
    echo "WARNING: recording baseline evidence failed; the verdict below is unaffected."
elif [ -n "${RC_COMMIT_SHA:-}" ]; then
  echo "Release-candidate run (RC_COMMIT_SHA=${RC_COMMIT_SHA}): the baseline store is read, never written — the candidate is judged against main's window, not added to it."
elif [ -n "${EVAL_REASONING_EFFORT:-}" ] && [ -z "${PULL_NUMBER:-}" ]; then
  echo "Reasoning-effort run (EVAL_REASONING_EFFORT=${EVAL_REASONING_EFFORT}, JOB_TYPE=${JOB_TYPE:-unset}): the baseline store is read, never written; the version key carries no effort, so the lines would pool with the default-effort window."
else
  echo "Not a main-branch recorder run (JOB_TYPE=${JOB_TYPE:-unset}): the baseline store is read, never written."
fi

# The suite roll-up: blocking cases, the admitted-case aggregate, the
# per-admitted-case coverage floor and the all-infrastructure check. Exit 0
# green, 1 red, 2 not evaluated -- an admitted case lost every repetition to
# infrastructure (or every case did), so the run cannot certify green and has
# nothing against the change to debug either. Prow reds 2 as it reds 1, which
# is right: a run that proved nothing does not merge. The distinct status and
# the `outcome` in eval-verdict.json are for the artifact and for the
# release-candidate lane, which reports NOT RUN rather than RED on them, and
# for the dashboard: scripts/eval_dashboard/collect.py reads the artifact for
# a build whose final line carries NOT EVALUATED and records the outcome on
# the run for the infrastructure-loss shape (the transport shape below stays
# a plain RED there), which is what keeps the run page and the health bot's
# comment from calling it a hard failure. --baseline-rate is not passed: the rate is computed from the
# store, per admitted case at its own version key. While the store holds
# nothing, and until EVAL_AGGREGATE_ARMED is set to 1, the aggregate stays
# advisory and the markdown says so, rather than implying a comparison that
# did not happen or a rule that was armed.
#
# A function, so tests/test_ci_eval_verdict.py can lift it out of this file
# and run it: the status-2 confirmation below is the one branch of the verdict
# the bench tests cannot reach, and the shell's copy of the outcome word has
# to keep agreeing with scoring.py's. Prints the final line; returns the
# status the job exits with.
announce_suite_verdict() {
  local suite_status=$1 verdict_json=$2 verdict_md=$3 total_duration=$4
  # The status alone does not prove a not-evaluated verdict: argparse exits 2
  # on a bad flag, and `uv run` can exit 2 without ever reaching bench-gate.
  # Only a verdict file that says so is announced as one; anything else that
  # is not 0 is the plain failure it always was, so a broken invocation
  # cannot dress itself as weather.
  local not_evaluated="false"
  if [ "${suite_status}" -eq "${EVAL_SUITE_NOT_EVALUATED_STATUS}" ] && \
    python3 -c 'import json, sys; sys.exit(0 if json.load(open(sys.argv[1])).get("outcome") == sys.argv[2] else 1)' \
      "${verdict_json}" "${EVAL_VERDICT_OUTCOME_NOT_EVALUATED}" 2>/dev/null; then
    not_evaluated="true"
  fi
  # Two things write that outcome (bench/kube_agents_bench/scoring.py,
  # grade_suite): weather that took an admitted case or every case, which
  # lists the lost cases under `not_evaluated`, and an inject-lane run whose
  # every case was set aside as not graded on its transport, which lists
  # nothing there and the cases under `not_graded`. The final line says
  # which, because the two ask for opposite actions: a rerun, or a roster.
  local graded_nothing="false"
  if [ "${not_evaluated}" = "true" ] && \
    python3 -c 'import json, sys; v = json.load(open(sys.argv[1])); sys.exit(0 if not v.get("not_evaluated") and v.get("not_graded") else 1)' \
      "${verdict_json}" 2>/dev/null; then
    graded_nothing="true"
  fi
  # The final line keeps the `PR Smoke Test Evaluation Failed` and
  # `(Total Duration: Ns)` anchors that scripts/eval_dashboard/collect.py
  # matches, so a not-evaluated run does not lose its final line on the
  # dashboard; the classification words sit between them.
  if [ "${suite_status}" -eq 0 ]; then
    echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] PR Smoke Test Evaluation Succeeded (Total Duration: ${total_duration}s) ==="
    return 0
  fi
  if [ "${graded_nothing}" = "true" ]; then
    echo "❌ [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] PR Smoke Test Evaluation Failed -- NOT EVALUATED: every case in the matrix was not graded on this transport (every objective check or declared safeguard not applicable), so this run graded nothing and cannot certify green. Not a finding against the change and not an environment failure: the lane's roster is what to fix. See ${verdict_md} (Total Duration: ${total_duration}s)"
    return "${EVAL_SUITE_NOT_EVALUATED_STATUS}"
  fi
  if [ "${not_evaluated}" = "true" ]; then
    echo "❌ [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] PR Smoke Test Evaluation Failed -- NOT EVALUATED: an admitted case (or every case) lost every repetition to infrastructure, so this run cannot certify green. Not a finding against the change: rerun when the environment is healthy rather than debugging it. See ${verdict_md} (Total Duration: ${total_duration}s)"
    return "${EVAL_SUITE_NOT_EVALUATED_STATUS}"
  fi
  echo "❌ [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] PR Smoke Test Evaluation Failed -- see ${verdict_md} (Total Duration: ${total_duration}s)"
  return 1
}

TOTAL_DURATION=$((SECONDS - START_TIME))
SUITE_STATUS=0
# From here the run writes its own verdict; the EXIT trap's cut-off report
# (report_partial_verdict) must not overwrite it with a partial one.
EVAL_SUITE_REACHED=1
(cd "${BENCH_DIR}" && uv run bench-gate suite \
  "${CASE_RESULTS[@]}" \
  --markdown-out "${ARTIFACT_DIR}/${EVAL_VERDICT_MARKDOWN_FILE}" \
  --json-out "${ARTIFACT_DIR}/eval-verdict.json") >> "${EVAL_GRADING_LOG}" || SUITE_STATUS=$?
if [ -f "${ARTIFACT_DIR}/${EVAL_VERDICT_MARKDOWN_FILE}" ]; then
  echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Verdict table written to ${ARTIFACT_DIR}/${EVAL_VERDICT_MARKDOWN_FILE} ==="
else
  echo "WARNING: bench-gate suite exited ${SUITE_STATUS} without writing ${ARTIFACT_DIR}/${EVAL_VERDICT_MARKDOWN_FILE}; its output is in ${EVAL_GRADING_LOG_FILE}"
fi
announce_suite_verdict "${SUITE_STATUS}" "${ARTIFACT_DIR}/eval-verdict.json" \
  "${ARTIFACT_DIR}/eval-verdict.md" "${TOTAL_DURATION}" || exit $?
