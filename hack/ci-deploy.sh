#!/usr/bin/env bash
# ==============================================================================
# Prow CI Deployment Pipeline Script
# ==============================================================================
# The evaluation cluster and its IAM are pre-configured; this script builds
# the PR's images and deploys the kube-agents chart onto that cluster.
#
# Setting RC_COMMIT_SHA switches it to the release-candidate path: no build at
# all, and the candidate's published images at that commit instead, from the
# registry get_registry_prefix names (GHCR unless told otherwise). Section 2a
# is the whole of the difference, and with the variable unset nothing below
# behaves differently from the day this line was added.
#
# Every install runs the A2A stack: step 4 builds the A2A images and the
# bridge sidecar or, on the release-candidate path, names the candidate's
# published ones, step 5 hands the operator their references, the bridge's
# settings and the inject door, and step 6b gates the bus, the door and the
# executor (the constants block below says what each does). EVAL_MODE_NEXT,
# the flag that once chose this stack, is no longer read: a Prow job that
# still exports it is ignored.
#
# The web console is installed on every lane (webConsole.enabled=true in step
# 5, from the image step 4 builds or the candidate publishes) and gated at
# the end of 6b: its routes answer and a chat turn through it gets a reply
# (#2462).
# ==============================================================================

set -euo pipefail

# The session daemon caps Warning alerts at 5 per UTC day, fleet-wide per
# install (ALERT_DAILY_LIMIT_WARNING, #641). That cap is alert-storm
# protection for a human-watched channel; an eval install's whole job is
# generating alerts. Every smoke build that leases a pool project that day
# spends the same shared budget on its own crash-loop scenarios, and once it
# is gone the daemon quota-suppresses the very alert
# autoops-warning-event-triage waits 300s for, timing out the plant (#1101).
# 0 is the documented off-switch — `_alert_daily_limit` in
# agents/platform/scripts/session_kv_server.py parses it as "cap off" and
# `_claim_alert_quota` lets `limit <= 0` through uncapped — and setting it
# here, on the deploy, leaves the production
# default untouched. tests/test_ci_deploy_alert_quota.py pins the whole
# chain: this flag, the chart rendering it onto the CR, and the operator's
# env allowlist letting it through to the container.
readonly EVAL_ALERT_DAILY_LIMIT_WARNING="0"

# The drift bucket's own ceiling, off for the same reason and by the same
# mechanism. A drift case spends one inject per audit record that survives the
# classifier, and the regression it is there to catch — a classifier that stops
# filtering — spends one per record that should have been dropped, so the
# failing run is the one that needs the most headroom. A finite ceiling is worse
# than no ceiling here rather than merely tighter: a repetition that begins with
# one slot left files a card for the first record and is refused the rest, which
# is what a working filter looks like from the outside. Uncapped, an unfiltered
# pipeline files every card it should not have and the case reds.
#
# What that costs, stated rather than discovered: one lease deploys one install
# and runs the whole matrix against it, so this ceiling is off for every case
# rather than for drift ones, and the board it fills is shared
# (kanban.max_in_progress is 5 on this install). A single human-tier record therefore files
# unbounded cards and can starve unrelated cases in the same lease. On a leased
# pool project almost every principal is a service account and the classifier
# drops it, so the steady state is quiet; the triggers are a maintainer running
# kubectl against a leased cluster mid-run, a `user:` principal in the project,
# the classifier regression this setting exists to expose, and the backlog
# below. Accepted because a finite cap makes that regression green, which is
# the failure that matters.
#
# The backlog is the widest of those and is not bounded by the lease. The sink
# exports every cluster in the project and the subscription keeps what nothing
# has acked for terraform/modules/drift-pubsub's default 31 days, never
# expiring; teardown uninstalls the chart, so no detector pulls between leases.
# Each lease therefore opens on everything human-tier logged since the last one
# drained — on a freshly provisioned project, including the provisioning. This
# script cannot drain it: seeking the subscription needs
# pubsub.subscriptions.seek, and provision_ci_pool_project.sh gives the runner
# roles/viewer, which carries get and list and not that. Shortening retention
# for pool projects is the fix and is a tfvars change rather than one made
# here; #2491 tracks it.
readonly EVAL_ALERT_DAILY_LIMIT_DRIFT="0"

# Folds a workload's repeat events into one incident (INCIDENT_WORKLOAD_DEDUP_SECONDS
# in agents/platform/scripts/session_kv_server.py; on by default at an hour),
# set shorter here so that incident-triage-workload-fold can see three replicas
# become one incident without one case's window reaching the next repetition.
# Like the ceilings above it is install-wide, so it reaches every case, and the
# value is bounded on both sides by measurements, not medians:
#
# - Above: the spread of one Deployment's replicas crossing the watcher's
#   BackOff debounce, first event to last. Measured up to 32 s over eight
#   bursts of that case's three replicas on a dev install (2026-10-22). A
#   replica that lands after the window opens an incident of its own, which
#   reds the case.
# - Below: the gap between two repetitions of a case that re-plants one
#   workload and waits for that repetition's own card
#   (autoops-warning-event-triage, autoops-crashloop-config-triage,
#   autoops-warning-event-no-action-triage, whose plant also fails on any
#   answer but `injected`; the workload-image-pull-refused-* cases also
#   re-plant one workload, where the turn and not the plant waits for the
#   card, and their shortest measured repetition is 5.5 minutes). A window
#   longer than the gap folds repetition 2's incident into repetition 1's
#   and no card comes. The fan-out in
#   hack/ci-eval-pr.sh queues case by case and can launch a case's next
#   repetition as soon as its last ends (#3939), so the gap can be as short
#   as one repetition: at least 4.5 minutes (the third's shortest). Under
#   the repetition-major queue before it, the rest of the matrix ran in
#   between: over 18 nightlies (2026-10) the watcher's own log
#   (artifacts/agent-api-auth.log) put consecutive repetitions of the first
#   two at least 48.5 and 51.8 minutes apart, and the third's 181 minutes.
#
# 150 s clears the first by almost five times and stays under the second's
# floor of 270 s, a margin of 120 s. tests/test_ci_deploy_alert_quota.py holds
# it between them.
readonly EVAL_INCIDENT_WORKLOAD_DEDUP_SECONDS="150"

# The namespace whose events the k8s event watcher does not forward on an eval
# install (spec.harness.eventWatcher.alertExclude, a namespace rule on every
# cluster). bench/tf/prebuilt/kcc-stalled-declaration plants a
# ContainerNodePool there that Config Connector holds at DependencyNotFound
# for the whole run. DependencyNotFound is on the watcher's reason list, so
# without this rule an event on the object opens an incident and a triage card
# in the middle of the case, and the card can stay for later cases on the same
# install. The stall watch has its own opt-out, an annotation the stack sets.
# Equal to the stack's kcc_namespace; tests/test_ci_deploy_a2a_stack.py holds
# the two equal.
readonly EVAL_EVENT_WATCHER_EXCLUDED_NAMESPACE="eval-kcc-stalled"

# A second namespace under the same kind of rule: the seeded fleet's
# seeded-reservation on seeded-a (bench/tf/fleet/defects-a.tf, role
# missing-reservation-autoscaled). Its one pod stays Pending on a pool whose
# every scale-up GKE refuses. FailedScheduling is on the watcher's reason
# list, so without this rule the pod opens an incident and a triage card on
# each eval install, which watches the fleet. The cluster stays in scope, and
# the stockout audit still reads the pool and the pod. The stall watch has its
# own opt-out, an annotation the stack sets on the namespace. Equal to the
# role's namespace in bench/tf/fleet/fixtures.json;
# tests/test_ci_deploy_a2a_stack.py holds the two equal.
readonly EVAL_EVENT_WATCHER_EXCLUDED_FLEET_NAMESPACE="seeded-reservation"

# The subscription the drift detector pulls from. The pool project's own
# provisioning owns the resource: scripts/provision_ci_pool_project.sh sets
# enable_drift_pubsub in the full-install tfvars, and terraform/modules/
# drift-pubsub creates the sink, the topic and this subscription and grants
# kubeagents-platform-gsa subscriber and viewer on it. Nothing is created here
# — the install has one engine, and a `gcloud pubsub create` beside the module
# would be a second expression of the same step.
#
# The name is restated rather than read back because this helm upgrade replaces
# the composition's whole value set, the subscription included, so an install
# that had it loses it unless the deploy puts it back. It has to stay equal to
# full-install's `drift_pubsub_subscription` default;
# tests/test_ci_deploy_drift_detector.py pins the two.
readonly EVAL_DRIFT_SUBSCRIPTION="platform-agent-drift-audit-sub"

# What step 6 waits for to call the detector started, and where. The line is
# k8s-operator/cmd/drift-detector/main.go's last before the pull loop, so it
# clears flag parsing, the cluster-name check against the pod's own
# credentials, and the ack-deadline read -- each of which otherwise exits the
# process on every start with the pod still Ready. The detector runs in the
# credential-proxy sidecar, not the agent container
# (deploy/docker/Dockerfile), so the logs call has to name it.
readonly EVAL_DRIFT_READY_MARKER="drift-detector: pulling"
readonly EVAL_DRIFT_READY_CONTAINER="agent-api-auth"
# 5 minutes. start-services.sh holds the first launch until the Session KV
# daemon is listening, and backs off between restarts, so this is well clear of
# a cold start rather than tight against it.
readonly EVAL_DRIFT_READY_ATTEMPTS=60
readonly EVAL_DRIFT_READY_INTERVAL_SECONDS=5
# Where the job's artifacts land (Prow sets ARTIFACTS; hack/ci-eval-pr.sh uses
# the same default). The agent's full status names the model the install
# serves, and Deck streams this script's output to anyone while a run is in
# progress, so report_cr_status writes the status there and prints the phase
# and the Ready condition only.
readonly DEPLOY_ARTIFACT_DIR="${ARTIFACTS:-/tmp/artifacts}"
readonly CR_STATUS_ARTIFACT_PREFIX="platformagent-status"
# The selector cr_phase_and_ready_condition (section 6b) spells out itself:
# tests lift that function alone, so it carries no constant.
readonly CR_PHASE_READY_JSONPATH='{.status.phase}{"\t"}{range .status.conditions[?(@.type=="Ready")]}{.reason}{": "}{.message}{end}'

# Deliberately not --log-dropped here, though the detector takes it and
# deploy/shared/start-services.sh will pass it on any install that sets
# DRIFT_DETECTOR_LOG_DROPPED through spec.deployment.env. One deploy serves the
# whole eval matrix, so the cost is paid by every lease rather than by drift
# cases: the post-sink stream runs 1 to 10 records a second and is about 98%
# system tier (terraform/modules/drift-pubsub/main.tf measures ~60k/day on a
# two-cluster project, and a pool project carries the host cluster plus the
# seeded fleet), so a line per drop is most of the audit stream copied into the
# sidecar's stderr and shipped on to Cloud Logging.
#
# A fixture does not need it to tell an empty ingress from an over-eager
# filter. The detector already prints `idle, no messages delivered in %s
# (parsed=%d skipped=%d failed=%d)` on a timer and `pull failed, retrying` when
# the subscription cannot be read (k8s-operator/cmd/drift-detector/
# subscriber.go), which separates the three states; `skipped` is the count a
# noise-filter case asserts on. What --log-dropped adds over that is which
# record and why, and that is worth a targeted rerun rather than every lease.

# The kanban board's worker cap on the eval install. The operator pins
# kanban.max_in_progress in its managed scope: 6 (defaultKanbanMaxInProgress),
# or spec.harness.tuning.maxInProgress when the CR carries it.
# The eval deliberately runs below that production default, at five. It fans
# its units out at EVAL_TASK_PARALLELISM (4 on a pull request, 6 on the
# nightlies, 8 on the GitLab one), and nearly every unit's opening turn
# delegates one platform card. The override was added when the image default
# was two, where most lanes queued: a queued card waits out the cards ahead of
# it and then runs its own 10-45 minutes, past the 2700-3000s delegation
# ceiling with no worker at fault, while the dispatcher logs the same "ready
# queue non-empty ... 0 workers spawned" warning a wedged worker produces
# (#1879, #1880). This bounds the queueing share of what remained after
# their fixes (#2032); the same nightly also had workers wedged for a whole
# delegation by the v2026.9.14 base's approval-regex hang on large terminal
# commands, a separate holder of the same slots that the Hermes bump removes.
#
# Five, not the lane count and not the production six. The cap bounds ACTIVE
# workers, and a coordinator waiting on the children it fanned out gives its
# slot back but stays resident (deploy/docker/patches/kanban_scheduling.py,
# Part 4), so the process count is the cap plus the waiting coordinators. A
# worker the cgroup OOM killer takes strands its card with no restart and no
# event: the same shape as the queue this removes, indistinguishable from it
# in the run record. The gateway's 8Gi limit (resolveResources in
# k8s-operator/internal/controller/manifest_helpers.go) holds about fourteen
# workers at the ~430 MiB one measured live over the 1.8 GiB idle set, so six
# active plus their waiting coordinators fit on paper, but the eval's working
# set at more than five has not been measured (#2032), so the eval holds at
# five. The lanes' cards arrive through the inject and A2A doors and are user
# cards, and at a cap of 2 or more each class may hold every slot but the one
# guaranteed to the other (deploy/docker/patches/kanban_priority.py). At five
# that leaves four for user cards: exactly the pull request's four lanes
# (EVAL_TASK_PARALLELISM_DEFAULT below), with the fifth held for event triage.
# A lane's fan-out child runs in the slot its waiting coordinator gives back.
# The nightlies' six lanes still queue two deep. Raising the cap belongs with
# that measurement. Each class may hold four of the five slots here, against
# five of six in production. Set on this install only.
# tests/test_ci_deploy_kanban_cap.py pins the flag, the floor (the lanes plus
# triage's slot), the eval's ceiling, and the chart rendering the value onto
# the CR.
readonly EVAL_KANBAN_MAX_IN_PROGRESS="5"

# The gateway's own retries, on this install only (the chart default is none).
# A Vertex 429 on a per-minute quota comes back with no Retry-After, and
# LiteLLM's stock pause retries it inside the same closed minute; two retries
# 20s apart let the gateway ride out a short storm before the agent sees it,
# and the agent's own 30-60s backoff floor
# (deploy/docker/patches/rate_limit_backoff_floor.py) covers the long ones.
# The hold is silent: while the gateway retries, the agent's stream carries no
# byte, and the Platform and Cluster Agents drop a stream with no first chunk
# for stale_timeout_seconds (120s, agents/platform/config.yaml and
# agents/cluster/config.yaml) and retry blind, never seeing the 429, so the
# backoff floor would not engage. The pair below therefore has to keep
# (EVAL_LITELLM_NUM_RETRIES + 1) pauses (LiteLLM sleeps before each retry and
# once more after the last failed one) plus the model's time to first chunk
# under that bound: 3 x 20s = 60s, leaving 60s for Vertex. The chart's render
# refuses a pair that does not (kube-agents.litellmConfig in
# charts/kube-agents/templates/_helpers.tpl), so a bad override fails the helm
# upgrade below before anything is deployed. Each gateway response says what it
# did in x-litellm-attempted-retries. To turn the retries off set both to 0:
# the chart refuses a pause without retries. tests/test_ci_deploy_litellm_vertex.py
# pins the flags and the defaults, and holds the defaults under the chart's bound.
readonly EVAL_LITELLM_NUM_RETRIES="${EVAL_LITELLM_NUM_RETRIES:-2}"
readonly EVAL_LITELLM_RETRY_AFTER_SECONDS="${EVAL_LITELLM_RETRY_AFTER_SECONDS:-20}"

# The credential-proxy container's memory limit on the eval install, pinned.
# The broker admits a request only while its child memory reservation fits the
# budget it derives from this limit (agents/platform/scripts/credential_proxy.py,
# docs/designs/credential-proxy-child-memory-budget.md): at 2Gi the budget
# admits ten, so the slot cap of eight is the binding bound. The operator's
# default limit is 2Gi as well, and so is its default memory request on GKE
# Autopilot, so today this override changes nothing. It stays as a pin: if the
# operator default moves, the eval install keeps the budget its cases were
# measured at. The cost is that the eval does not run the operator default;
# to run it there, drop this constant, its echo and --set-string below, and the
# three limit tests in tests/test_ci_deploy_credential_proxy_limit.py (that
# file's CRD-order test guards step 5b' and stays).
# The figure comes from #2632: at the 1Gi limit the operator defaulted to then,
# the budget admitted four, and the eval's EVAL_TASK_PARALLELISM lanes of
# Platform Agents, each fanning Cluster Agents out over the seeded fleet, queued
# behind those four at p50 waits of 8-22s and a longest wait of 56.7s against
# the broker's 60s refusal: Cluster Agents' commands timed out and the judge
# graded the answers as regressions on pull requests that never touched the
# path. #2455's live test ran this figure: the broker's startup line read
# "admits 9 requests at once beside the slot cap of 8", before the 128 MiB
# workspace term left the budget (it reads 10 now). Set on this install
# only, through spec.deployment.credentialProxy.resources. A string, because
# the CRD's quantity is int-or-string.
# Limits only: the pool's host clusters are Autopilot with bursting, where a
# limit above its request stands (the #2454 presubmit's proxy pod rendered
# limits.memory 1Gi over a 512Mi request, QoS Burstable, and its broker read
# the 1Gi), so requests.memory stays at the operator's default. On an Autopilot
# cluster without bursting the limit equals the request, and requests.memory is
# the figure to set there.
# tests/test_ci_deploy_credential_proxy_limit.py pins the flag, that the limit
# admits at least the slot cap, and the chart rendering it onto the CR.
readonly EVAL_CREDENTIAL_PROXY_MEMORY_LIMIT="2Gi"

# EVAL_OPENAI_COMPATIBLE_EGRESS_CIDRS: IPv4 CIDRs separated by commas, with no
# spaces and no leading zeros. The cap and the floor below mirror the chart's
# copies of the operator's bounds (openaiCompatibleEgress and
# openaiCompatibleCIDRRefusal in charts/kube-agents/templates/_helpers.tpl),
# and tests/test_scripted_model_smoke.py holds them to the chart's. Checking
# them here stops a bad list before the image build instead of at step 5c.
# The chart still applies the rest of its rule (no overlap with link-local) at
# the render.
readonly OPENAI_COMPATIBLE_EGRESS_CIDR='(0|[1-9][0-9]{0,2})(\.(0|[1-9][0-9]{0,2})){3}/[1-9][0-9]?'
readonly OPENAI_COMPATIBLE_EGRESS_CIDRS_FORM="^${OPENAI_COMPATIBLE_EGRESS_CIDR}(,${OPENAI_COMPATIBLE_EGRESS_CIDR})*\$"
readonly OPENAI_COMPATIBLE_EGRESS_MAX_CIDRS=50
readonly OPENAI_COMPATIBLE_EGRESS_MIN_PREFIX=12
readonly OPENAI_COMPATIBLE_EGRESS_MAX_OCTET=255
readonly OPENAI_COMPATIBLE_EGRESS_MAX_PREFIX=32

# The gateway's session-affinity hook (litellm.vertex.sessionAffinity) routes
# each Gemini conversation to one of a few replicas per prompt, so a worker's
# first turn can read the system prompt and tools another worker warmed. It
# takes effect only on a project with Vertex's LLM_SESSION_ID label, which is
# granted outside this repository (docs/ci-pool-projects.md, section 1.1); on
# one without it Vertex ignores the field and the run routes as before.
# Override with EVAL_LITELLM_SESSION_AFFINITY=false to compare a run without it.
readonly EVAL_LITELLM_SESSION_AFFINITY="${EVAL_LITELLM_SESSION_AFFINITY:-true}"
# One id per prompt, not the chart's two: a profile's sessions start every few
# minutes, about as long as a replica keeps the prompt, so splitting them over
# two ids lets more of them land on a replica that has already dropped it.
readonly EVAL_LITELLM_SESSION_AFFINITY_SLOTS="${EVAL_LITELLM_SESSION_AFFINITY_SLOTS:-1}"
# The Secret Manager secret, in the leased project, that holds the agent's Gemini
# Developer API key under MODEL_PROVIDER=gemini. scripts/provision_ci_pool_gemini_key.sh
# writes it.
readonly EVAL_AGENT_GEMINI_KEY_SECRET="${EVAL_AGENT_GEMINI_KEY_SECRET:-kube-agents-eval-gemini-api-key}"
# The MODEL_PROVIDER value under which the agent reads that key.
readonly MODEL_PROVIDER_GEMINI="gemini"
readonly MODEL_PROVIDER_OPENAI_COMPATIBLE="openai_compatible"
readonly MAX_TCP_PORT=65535
# EVAL_MAX_TOKENS: the output budget the gateway asks the model for on each
# request that names none, the chart's litellm.maxTokens. The model rotation's job reads it
# from a rotation.endpoints line (max_tokens=<n>, 1 to 9999999) and checks
# that this script names the variable before it leases a project. A positive
# integer of at most this many digits, without leading zeros.
readonly EVAL_MAX_TOKENS_MAX_DIGITS=7
readonly EVAL_MAX_TOKENS_FORM="^[1-9][0-9]{0,$((EVAL_MAX_TOKENS_MAX_DIGITS - 1))}\$"
# Both reach `helm --set` and the chart's schema, which refuses anything but a
# boolean and a positive integer only at step 5c, after the image build. This
# check is stricter than Helm: lowercase true/false, at most three digits.
# Checked here, before anything runs, the way EVAL_TASK_PARALLELISM is below.
check_session_affinity_settings() {
  case "${EVAL_LITELLM_SESSION_AFFINITY}" in
  true | false) ;;
  *)
    echo "ERROR: EVAL_LITELLM_SESSION_AFFINITY='${EVAL_LITELLM_SESSION_AFFINITY}' must be true or false." >&2
    return 1
    ;;
  esac
  case "${EVAL_LITELLM_SESSION_AFFINITY_SLOTS}" in
  '' | *[!0-9]* | 0* | ????*)
    echo "ERROR: EVAL_LITELLM_SESSION_AFFINITY_SLOTS='${EVAL_LITELLM_SESSION_AFFINITY_SLOTS}' must be a positive integer of at most three digits, without leading zeros." >&2
    return 1
    ;;
  esac
}
check_session_affinity_settings

# The release step 5 installs, and — for the poisoned-record guard (#1172) —
# the label pair Helm stamps on every release-record Secret it writes
# (`owner=helm` plus `name=<release>`), selecting every revision's record of
# this release and nothing else in the namespace.
readonly HELM_RELEASE_NAME="kube-agents"
readonly HELM_RELEASE_SECRET_SELECTOR="owner=helm,name=${HELM_RELEASE_NAME}"
# What a healthy revision looks like in `helm history -o json` output. The
# encoder emits compact `"status":"deployed"`; the pattern tolerates spacing
# so a Helm formatting change cannot silently blind the guard.
readonly HELM_DEPLOYED_STATUS_RE='"status"[[:space:]]*:[[:space:]]*"deployed"'
# What an absent release looks like in `helm history` stderr output ("Error: release: not found").
readonly HELM_RELEASE_NOT_FOUND_RE="release: not found"

# Bounded retry attempts for the Helm chart install. Transient API-server 5xx
# errors (500, 502, 503, 504) during Autopilot control-plane scaling or cluster
# startup can fail the first attempt; retrying proceeds to evaluation (#2382).
readonly HELM_DEPLOY_ATTEMPTS=3
readonly HELM_DEPLOY_RETRY_DELAY_SECONDS=5
readonly APISERVER_READYZ_TIMEOUT_SECONDS=30
readonly APISERVER_READYZ_POLL_INTERVAL_SECONDS=2
readonly HELM_HISTORY_PROBE_ATTEMPTS=3
readonly HELM_HISTORY_PROBE_RETRY_DELAY_SECONDS=2
readonly HELM_API_SERVER_5XX_RE="an error on the server|the server is currently unable to handle the request|the server was unable to return a response in the time allotted|the server responded with the status code 50[0234]|Internal error occurred:|etcdserver:|request did not complete within|(HTTP( response status)?|status:)[: ]+50[0234]([^0-9]|$)"

# The keypair the agent uses to reach its shell sandbox over SSH. Generated per
# run and thrown away with the lease: nothing outside this cluster ever sees it,
# and the next run's install gets a pair of its own.
readonly SANDBOX_SSH_KEY_TYPE="ed25519"
readonly SANDBOX_SSH_KEY_COMMENT="kube-agents-ci-eval"

# The A2A stack every install runs, and where this script handles it
# (#1686, #2007):
#   - section 2b refuses a fan-out the bridge cannot be given as its
#     concurrency, before anything is built, and sizes the CR's maxSessions
#     so the first provisioning Job's budget holds the bridge's workers;
#   - step 4 also builds the A2A gateway, auth callout, worker and tools
#     images from a2a/Dockerfile.* (the pull request's own builds, the same
#     way the images above are; the operator would derive these same
#     references from its own image, and step 5 names them anyway so the
#     deploy's inputs are explicit) and the Hermes bridge sidecar image, the
#     bridge binary on the distroless base; on the release-candidate
#     path it builds nothing and names the candidate's published images of
#     the same six instead;
#   - step 5 passes those references to the operator through the chart's
#     operator.extraEnv, which the operator reads as its image overrides,
#     with the bridge's concurrency beside them, arms
#     the gateway's inject door the same way (A2A_INJECT_BACKEND=true), and
#     sets the maxSessions section 2b sized on the CR, so the first render
#     -- and so the first provision Job -- sees it;
#   - step 6b gates
#     on the NATS StatefulSet, the callout Deployment, the provisioning Job
#     and the agent Deployment, in that order, waits
#     for the inject door's Service and token Secret, and waits for the bridge
#     sidecar the operator rendered into the agent pod to log that it is
#     consuming `platform` tasks.
# hack/ci-eval-pr.sh then runs the matrix through the door (AGENT_TRANSPORT=
# inject). The names below are what the operator renders for a CR
# of this name (a2aNATSName, a2aCalloutName, a2aGatewayName, a2aInjectName and
# the provision Job's component label in
# k8s-operator/internal/controller/platformagent_a2a_manifests.go; the managed
# .env rides the <cr>-config ConfigMap; the creds Secret's name in the API
# package, the bridge's user in platformagent_a2a_identities.go and its
# password key in platformagent_a2a_manifests.go). The CR name is the chart's
# platformAgent.name default, which this deploy does not override.
readonly PLATFORM_AGENT_CR_NAME="platform-agent"
# The chart's CRDs, applied server-side before the release (5b′ below); the
# same literal hack/ci-teardown.sh declares, relative to the checkout, joined
# to SCRIPT_DIR at the use site because the tests that lift this file's
# readonly lines into a harness run them without SCRIPT_DIR.
readonly CHART_CRD_DIR="charts/kube-agents/crds/"
# The token-minter Apps the pool's installs sign as, one per row
# (minter_app_for_project below), relative to this script's directory and
# joined to SCRIPT_DIR at the use site like CHART_CRD_DIR; and the projects
# per row, the ledger-reader Apps' rule (LEDGER_READER_SHARD_SIZE in
# hack/ci-eval-pr.sh; scripts/test_verify_ci_pool_project.py holds the copies
# of both equal).
readonly EVAL_MINTER_APPS_FILE="eval/minter-apps.txt"
readonly MINTER_APP_SHARD_SIZE=10
# 5b′'s probe for a chart CRD still Terminating from a previous install: each
# CRD's name and deletionTimestamp, which kubectl prints as this placeholder
# when the field is absent (#6458, #3764).
readonly CRD_NAME_DELETION_COLUMNS='NAME:.metadata.name,DELETING:.metadata.deletionTimestamp'
readonly KUBECTL_EMPTY_COLUMN='<none>'
# Timeout for deleting the PlatformAgent CR during retry, allowing the live
# operator to clear its finalizer before uninstallation. Matches
# charts/kube-agents/values.yaml cleanupHook.timeout (120s).
readonly PLATFORM_AGENT_CR_DELETE_TIMEOUT="120s"
# 5c's guard for a profile namespace still Terminating from a release
# uninstall (#6602). The chart names the namespace as the release namespace
# plus this suffix (charts/kube-agents/templates/profiles-namespace.yaml); the
# guard reads its deletionTimestamp and waits this long for it to go. The limit
# is the CR delete's: both wait for the objects of one failed install.
readonly PROFILES_NAMESPACE_SUFFIX="-profiles"
readonly NAMESPACE_DELETION_JSONPATH='{.metadata.deletionTimestamp}'
readonly PROFILES_NAMESPACE_DELETE_TIMEOUT="120s"
# What the guard prints when that wait fails: each condition of the namespace
# on a line. They name the kinds of objects that remain, with a count, and the
# finalizers that hold it.
readonly NAMESPACE_CONDITIONS_JSONPATH='{range .status.conditions[*]}{.type}={.status} {.reason}: {.message}{"\n"}{end}'
# The NATS StatefulSet the operator renders, and the claims its
# volumeClaimTemplates materialise, <template>-<statefulset>-<ordinal>
# (a2aNATSName and a2aNATSDataClaim in platformagent_a2a_manifests.go). A
# claim left by an earlier lease pins its server to the old disk's zone, where
# topology spread can leave it unschedulable (#5658); 5b″ deletes such
# claims while no StatefulSet owns them. The delete is bounded like the
# teardown's.
readonly A2A_NATS_STATEFULSET_NAME="${PLATFORM_AGENT_CR_NAME}-a2a-nats"
readonly A2A_NATS_CLAIM_NAME_RE="^persistentvolumeclaim/data-${A2A_NATS_STATEFULSET_NAME}-[0-9]+\$"
readonly A2A_NATS_CLAIM_DELETE_TIMEOUT="60s"
# The shell sandbox StatefulSet the operator renders, and its two claims,
# data-<statefulset>-<ordinal> and sshd-<statefulset>-<ordinal> (shellSandboxName,
# shellSandboxDataVolume and shellSandboxSshdVolume in shell_sandbox_manifests.go).
# They are retained on deletion too, and nothing reaps them; a pair an earlier
# lease left would hand this install's sandbox that lease's /opt/data (#1730).
# 5b‴ deletes them while no StatefulSet owns them.
readonly SHELL_SANDBOX_STATEFULSET_NAME="${PLATFORM_AGENT_CR_NAME}-shell"
readonly SHELL_SANDBOX_CLAIM_NAME_RE="^persistentvolumeclaim/(data|sshd)-${SHELL_SANDBOX_STATEFULSET_NAME}-[0-9]+\$"
# The Slack lane's nightly (EVAL_SLACK_LANE=1 on ci-kube-agents-eval-nightly-slack): the install gets Slack through the eval Slack app, and
# hack/ci-eval-pr.sh runs hack/slack-lane/run.sh in place of the matrix. The app's
# tokens, the CI channel and the test user's member id live in Secret Manager in
# SLACK_LANE_SECRETS_PROJECT, where the runner reads the GitLab pair too; with any
# of them unreadable the install keeps Slack off and the lane logs its skip.
readonly SLACK_LANE_SECRETS_PROJECT="${SLACK_LANE_SECRETS_PROJECT:-kube-agents-prow}"
readonly SLACK_LANE_BOT_TOKEN_SECRET="slack-eval-bot-token"
readonly SLACK_LANE_APP_TOKEN_SECRET="slack-eval-app-token"
readonly SLACK_LANE_CHANNEL_SECRET="slack-eval-channel-id"
readonly SLACK_LANE_TEST_USER_SECRET="slack-eval-test-user-id"
# The billing export fixture (bench/tf/fleet/billing-export.tf): the view the
# install's billingExport names, the table behind it, the column the view
# dates its rows on, the job role the fleet stack binds on the platform
# service account, and the limits on what the fixture's queries may be billed.
# The names are the stack's locals, restated; tests/test_ci_deploy_billing_export.py
# holds the two equal.
readonly BILLING_EXPORT_FIXTURE_VIEW="billing_export_fixture.gcp_billing_export_v1_fixture"
readonly BILLING_EXPORT_FIXTURE_ROWS="billing_export_fixture_rows.rows"
readonly BILLING_EXPORT_FIXTURE_LOCATION="US"
readonly BILLING_EXPORT_FIXTURE_PARTITION_COLUMN="partition_time"
readonly BILLING_EXPORT_JOBS_ROLE_ID="kubeAgentsBillingExportJobs"
readonly BILLING_EXPORT_MAX_BYTES_PER_QUERY="1Gi"
readonly BILLING_EXPORT_MAX_BYTES_PER_DAY="50Gi"
readonly AGENT_DEPLOYMENT_NAME="${PLATFORM_AGENT_CR_NAME}-gateway"

# The agent gateway runs one replica, so a node drain or an autoscaler
# consolidation replaces its pod, and the replacement can wait a minute or more
# for a node (#6040: a ScaleDown took it mid-check on #3554's smoke). The checks
# that talk to it through a tunnel (step 7's connectivity check and the web
# console gate) tolerate ONE such replacement each: when an attempt fails and
# the gateway's Running pod is not the one the check started with, they wait
# for the Deployment to roll out and retry without spending an attempt. A
# second replacement, or a replacement that never becomes Ready, fails as
# before. Accepted edges: a failure that merely coincides with a replacement
# (a 403, say) fails one retry and one rollout wait later than it would have;
# `rollout status` can answer before the Deployment reflects the new pod, which
# wastes the free retry; and a Ready pod's bridge may not consume
# yet. Each costs time or an attempt, never a wrong pass. The availability fix
# is a second replica (#4206).
readonly GATEWAY_REPLACEMENT_WAIT_TIMEOUT="600s"
# A terminating pod keeps phase Running through its grace period, so one with
# a deletionTimestamp is left out: it is the pod being replaced, not the gateway.
gateway_pod_uids() {
  { kubectl get pods -n "${NAMESPACE}" -l "app=${AGENT_DEPLOYMENT_NAME}" \
    --field-selector=status.phase=Running \
    -o jsonpath='{range .items[*]}{.metadata.uid}{" "}{.metadata.deletionTimestamp}{"\n"}{end}' 2>/dev/null || true; } |
    awk 'NF == 1 { print $1 }' | sort | tr '\n' ' '
}
# <uids at the check's start> <check name>. 0 when the pod was replaced and the
# replacement rolled out (retry without spending an attempt), 1 otherwise.
await_gateway_replacement() {
  local started="$1" check="$2" now
  now="$(gateway_pod_uids)"
  [ -n "${started}" ] && [ "${now}" != "${started}" ] || return 1
  echo "the agent gateway pod was replaced during ${check} (#6040); waiting up to ${GATEWAY_REPLACEMENT_WAIT_TIMEOUT} for the replacement, once"
  kubectl rollout status "deployment/${AGENT_DEPLOYMENT_NAME}" -n "${NAMESPACE}" --timeout="${GATEWAY_REPLACEMENT_WAIT_TIMEOUT}" || return 1
}
readonly OPERATOR_DEPLOYMENT_NAME="${HELM_RELEASE_NAME}-controller-manager"
# The broker Deployment, named after the CR the way the operator names it
# (credential_proxy_manifests.go).
readonly CREDENTIAL_PROXY_DEPLOYMENT_NAME="${PLATFORM_AGENT_CR_NAME}-credential-proxy"
# The two AgentPlugin images, under the names docker-publish-*.yml and
# scripts/release/common.sh publish them by.
readonly PLUGIN_IMAGE_PUBSUB_PLATFORM="pubsub-platform"
readonly PLUGIN_IMAGE_STOCKOUT_INVESTIGATOR="gke-stockout-investigator"
# The web console (a2a/cmd/web-console), installed on every lane so the
# presubmit and the nightlies run it where a person would (#2462): step 4
# builds its image beside the others (cloudbuild-ci.yaml's web-console step;
# the release-candidate path installs the candidate's published one, which
# docker-publish-ghcr.yml publishes under this name and
# scripts/release/common.sh requires), step 5 turns it on with that image, and
# gate_web_console (defined in 6a, run at the end of 6b) reads its routes and
# sends a chat turn through it.
readonly WEB_CONSOLE_IMAGE_NAME="web-console"
# The GitHub token minter's image name in the lane's registry and in the
# published set (images.json).
readonly GITHUB_TOKEN_MINTER_IMAGE_NAME="github-token-minter"
# The chart names the console's Deployment and Service <release>-web-console
# (charts/kube-agents/templates/web-console.yaml) and serves it on 8080.
readonly WEB_CONSOLE_NAME="${HELM_RELEASE_NAME}-web-console"
readonly WEB_CONSOLE_PORT=8080
# The local end of the gate's port-forward.
readonly WEB_CONSOLE_LOCAL_PORT=18080
readonly WEB_CONSOLE_PF_LOG="/tmp/pf-web-console.log"
# What the gate reads and sends through the tunnel (the routes, the keys, the
# header, the turn and the session shape) is hack/web-console-probe.sh's,
# sourced in section 2.
readonly WEB_CONSOLE_ROLLOUT_TIMEOUT="600s"
readonly WEB_CONSOLE_EXISTS_ATTEMPTS=60
readonly WEB_CONSOLE_POLL_SECONDS=5
# Every attempt gets a fresh tunnel (step 7 says why) after this pause; a
# read route gets a bounded wait; the chat turn's deadline outlasts the
# console's own turn timeout (turnTimeout, 300 s), after which the console
# answers 504 and the next attempt sends another turn, so a quota backoff
# that outlasts one turn is spent across attempts (five of them give the
# turn more than three times step 7's own deadline). A 4xx, or a 200 whose
# body is not what the route returns, is not retried: a fresh tunnel would not
# change it (web_console_probe says which is which).
readonly WEB_CONSOLE_GATE_ATTEMPTS=5
readonly WEB_CONSOLE_RETRY_SECONDS=10
readonly WEB_CONSOLE_PORT_FORWARD_WAIT_SECONDS=30
readonly WEB_CONSOLE_ROUTE_MAX_TIME_SECONDS=60
readonly WEB_CONSOLE_CHAT_MAX_TIME_SECONDS=330
# How much of the console's log the failure dump shows.
readonly WEB_CONSOLE_DIAG_LOG_LINES=100
# How many reads, WEB_CONSOLE_POLL_SECONDS apart, a Degraded CR phase gets to
# clear after the turn before the gate fails on it: the operator rewrites the
# status on its next pass, which the agent Deployment's status moving starts.
# A read that returns no phase spends one of them too and never passes.
readonly WEB_CONSOLE_CR_ATTEMPTS=12
# The operator renders the NATS bus from its first pass, and on an Autopilot
# pool a server can wait for a node past the reads above. A Degraded whose
# Ready reason is PodUnschedulable on a bus pod is transient for this many
# more reads, WEB_CONSOLE_POLL_SECONDS apart (ten minutes); after them it fails as any
# other Degraded. The pod pattern is the bus StatefulSet's (a2aNATSName).
readonly WEB_CONSOLE_BUS_SCHEDULE_ATTEMPTS=120
readonly WEB_CONSOLE_BUS_POD_RE='Pod [^ ]*-a2a-nats-[0-9]+ '
# Section 7b: the Pub/Sub platform adapter must pull through the credential
# broker. The adapter logs the first line when it connects; the broker logs
# the second for every relayed pull. The route is the stockout investigator's
# (agentplugins/gke-stockout-investigator/templates/agentplugin.yaml).
readonly PUBSUB_RELAY_READY_ATTEMPTS=24
readonly PUBSUB_RELAY_READY_INTERVAL_SECONDS=5
readonly PUBSUB_RELAY_ADAPTER_MARKER="connected through the credential broker relay"
readonly PUBSUB_RELAY_BROKER_MARKER="platform pubsub forwarded"
# The forwarded line is logged for every relayed call of the family, the
# adapter's preflight read of the subscription included; the rule id is what
# says a pull went through (watcher_policy composes it from the family's
# allowed prefix and the verb).
readonly PUBSUB_RELAY_BROKER_RULE="rule=gcp.pubsub.subscription-pull"
# The gateway container the adapter logs from, and how much of each log the
# gate's failure dump shows.
readonly PUBSUB_RELAY_GATEWAY_CONTAINER="platform-agent"
readonly PUBSUB_RELAY_DIAG_LOG_LINES=200
# Section 7c: the plugins the agent image ships are on the data volume. The
# image's copy (DEFAULTS_PLUGINS_DIR in deploy/shared/docker-entrypoint.sh),
# the home's copy the entrypoint makes of it, the container both are read in,
# and how often the read is tried before the gate gives up on it.
readonly SHIPPED_PLUGINS_IMAGE_DIR="/opt/defaults/plugins"
readonly SHIPPED_PLUGINS_HOME_DIR="/opt/data/plugins"
readonly SHIPPED_PLUGINS_CONTAINER="${PUBSUB_RELAY_GATEWAY_CONTAINER}"
# Where step 7e runs agent_tool_surface.py: the image's Hermes checkout and
# interpreter, and the homes it reads (#9065).
readonly AGENT_TOOL_SURFACE_HERMES_DIR="/opt/hermes"
readonly AGENT_TOOL_SURFACE_PYTHON="/opt/hermes/.venv/bin/python3"
# label=home, read in this order: the gateway's own home, which the inject
# door's turn runs under, then the platform profile's, which its workers read.
readonly AGENT_TOOL_SURFACE_HOMES=("default=/opt/data" "platform=/opt/data/profiles/platform")
readonly AGENT_TOOL_SURFACE_MARKER="AGENT_TOOL_SURFACE "
readonly AGENT_TOOL_SURFACE_TIMEOUT_SECONDS=120
readonly SHIPPED_PLUGINS_READ_ATTEMPTS=3
readonly SHIPPED_PLUGINS_READ_INTERVAL_SECONDS=5
# The maxSessions section 2b sizes for the rendered bridge's workers goes
# on step 5's install as platformAgent.harness.tuning.maxSessions, which
# the chart renders as spec.harness.tuning.maxSessions, so the first render
# -- and so the first provision Job -- sees it
# (TestCiDeploySizesMaxSessionsToTheTasksFloor holds the arithmetic).
readonly MAX_SESSIONS_HELM_VALUE="platformAgent.harness.tuning.maxSessions"
readonly MODE_NEXT_GENERATION_ATTEMPTS=60
readonly MODE_NEXT_POLL_SECONDS=5
readonly MODE_NEXT_ROLLOUT_TIMEOUT="600s"
# The bus's servers past its quorum: each waits Pending for a node of its own
# (the operator's hostname spread), and on Autopilot that node is a scale-up
# that can take longer than one rollout budget (gate_mode_next_bus).
readonly MODE_NEXT_BUS_FULL_TIMEOUT="900s"
# The inject door: one name for its Service, token Secret, principal map and
# NetworkPolicy, and the key the token sits under (a2aInjectName,
# a2aInjectTokenKey). hack/ci-eval-pr.sh reads the same Secret for the
# harness's AGENT_INJECT_TOKEN.
readonly A2A_INJECT_NAME="${PLATFORM_AGENT_CR_NAME}-a2a-inject"
readonly A2A_INJECT_TOKEN_KEY="token"
readonly A2A_INJECT_BACKEND_ENV_VAR="A2A_INJECT_BACKEND"
readonly A2A_INJECT_BACKEND_ON="true"
# The gateway's election, on by default; the lane sets it anyway so its runs
# don't depend on that default.
readonly A2A_GATEWAY_ELECTION_ENV_VAR="A2A_GATEWAY_ELECTION"
readonly A2A_GATEWAY_ELECTION_ON="true"
# nats-server debug logging on the bus (k8s-operator a2aNATSDebugEnvVar): on for
# the lane only, so a failing run's bus logs carry the meta group's raft votes,
# terms and peer updates (#5708). Debug, never trace: trace logs payloads.
readonly A2A_NATS_DEBUG_ENV_VAR="A2A_NATS_DEBUG"
readonly A2A_NATS_DEBUG_ON="true"
# The card stop (a2a/gateway/cardstop.go): armed on the eval install, so a
# `stop` sent through the inject door stops the conversation's kanban cards,
# which chat-stop-halts-delegated-remediation grades. The operator renders
# it onto the gateway from its own environment; only an exact "true" arms it.
readonly A2A_CARD_STOP_ENV_VAR="A2A_CARD_STOP"
readonly A2A_CARD_STOP_ON="true"
# The gateway's A2A door (k8s-operator platformagent_a2a_manifests.go,
# a2aAgentDoorEnvVar): on for the lane, so the card-wait stopped ask
# (bench stop_hook.CARD_WAIT_DIRECTIVE, #5407) can stop a turn while it holds
# for its cards, which only console, MCP and A2A door turns do. A default
# install leaves the door off; the lane diverges here on purpose. The door
# authenticates every call with its own per-install token, which
# hack/ci-eval-pr.sh reads from the Secret the operator renders.
readonly A2A_AGENT_DOOR_ENV_VAR="A2A_AGENT_DOOR"
readonly A2A_AGENT_DOOR_ON="true"
# The bridge sidecar. The operator renders it into the agent pod
# (platformagent_a2a_bridge.go): its bus identity, its env and the bus token
# it must not mount are the operator's, not this script's. The script names
# the container only to read its log (a2aBridgeContainerName).
readonly BRIDGE_SIDECAR_NAME="hermes-bridge"
# How many times steps 6 and 6b read the agent pod template for the bridge
# before a read that never answers is reported as unreadable (#5973).
readonly BRIDGE_TEMPLATE_READ_ATTEMPTS=3
# The lane runs the bridge's shipped default executor, api, the one a customer
# install runs. Nothing here sets it: with the operator's A2A_BRIDGE_EXECUTOR
# unset the rendered bridge carries no BRIDGE_EXECUTOR, and the bridge picks
# api when BRIDGE_EXECUTOR is unset and the API_SERVER_KEY the operator sets on
# it is present (bridgeExecutor in a2a/cmd/hermes-bridge/main.go).
# api is the one executor the bridge runs (without the key it refuses to
# start), and the start-line wait below still requires it by name. Under api
# a task is a turn in the pod's Hermes API server, whose profile is the chat
# path's own (docs/designs/eval-next-transport.md, "What the lane grades").
readonly BRIDGE_EXECUTOR_EXPECTED="api"
# BRIDGE_CONCURRENCY is sized against the matrix's fan-out: hack/ci-eval-pr.sh
# runs EVAL_TASK_PARALLELISM units at once from the same job environment,
# defaulting to 4 (the nightlies set 6), and every unit past the bridge's
# concurrency waits in its queue for the whole budget and is classified as
# infrastructure (docs/designs/eval-next-transport.md, the executor
# paragraph). The default here is pinned equal to the eval script's by
# tests/test_ci_deploy_a2a_stack.py. The queue behind the workers holds 1024
# (taskQueueCapacity in a2a/hermes-bridge/bridge.go) before the bridge
# finalizes an accepted task as `bridge-queue-overflow`; a fan-out of 4 or 8
# never approaches it, so the bound below catches a typo, not a sizing. Under
# the api executor each worker's turn also counts against the pod's Hermes API
# server cap, gateway.api_server.max_concurrent_runs (10 by default at the
# pinned hermes-agent tag), which kanban card-completion wakes share; the
# bridge retries a turn refused there for up to five minutes
# (DefaultAPIRunCapRetry in a2a/hermes-bridge/api.go), and one still refused
# ends `hermes-rate-limited`, infrastructure, not graded.
readonly EVAL_TASK_PARALLELISM_DEFAULT=4
readonly BRIDGE_QUEUE_CAPACITY=1024
# The TASKS consumer budget's terms, as the operator sizes it
# (k8s-operator/internal/controller/platformagent_a2a_manifests.go): a fresh
# stream is created at max(budget, A2A_TASKS_FLOOR) - the AgentProfile
# dispatcher's durables are on PROFILE_SUBMITS, not TASKS - where the budget is
# maxSessions * A2A_SESSION_CONSUMERS + A2A_RESERVE_FIXED +
# A2A_RESERVE_PER_WORKER * (the bridge workers the pod runs, rendered or
# declared); provisioning never edits a stream that exists, and a later
# render whose budget exceeds the live stream is refused. The operator
# budgets the bridge from the first next render, with the BRIDGE_CONCURRENCY
# step 4 hands it, so the first provision already counts the lane's workers
# and there is no second render to fit. Section 2b still sizes
# spec.harness.tuning.maxSessions from these four so the lane's budget stays
# within the floor and TASKS is created at it, the width
# TestCiDeploySizesMaxSessionsToTheTasksFloor holds. Copied, not derived, because the
# operator's are Go constants (a2aTasksMaxConsumersFloor,
# a2aSessionConsumersPerSession, and the reserve table
# a2aTasksReservedConsumersFor evaluates: 20 fixed plus 6 per worker with
# #2010's look-ahead row); TestCiDeploySizesMaxSessionsToTheTasksFloor there
# and tests/test_ci_deploy_a2a_stack.py here fail when either side moves.
readonly A2A_TASKS_FLOOR=64
readonly A2A_SESSION_CONSUMERS=3
readonly A2A_RESERVE_FIXED=20
readonly A2A_RESERVE_PER_WORKER=6
# On the session route each session also counts its conversation's task
# replays (a2aTasksReplaySessionAsks: the replay tail factor times one ask),
# so a session costs A2A_SESSION_CONSUMERS + A2A_SESSION_REPLAY_ASKS. Pinned
# by the same two tests.
readonly A2A_SESSION_REPLAY_ASKS=4
# Sessions a fair session run (EVAL_FRONT_DOOR=session) gets past one per
# parallel conversation, so the cap's eviction of the longest-idle pod has an
# idle pod to take that isn't a multi-turn case between its turns.
readonly FRONT_DOOR_SESSION_HEADROOM=2
# The line the bridge logs once its durable consumer is bound
# (a2a/hermes-bridge/bridge.go, Run): a JSON record with these three fields.
# Until it appears the bus has an executor for nobody, and every case on the
# inject transport ends as infrastructure.
readonly BRIDGE_CONSUMING_LOG_MSG='"msg":"hermes bridge consuming"'
readonly BRIDGE_CONSUMING_LOG_PROFILE='"profile":"platform"'
# The executor field of that line, for BRIDGE_EXECUTOR_EXPECTED; a bridge
# without its key or told another executor exits at start, logs no such line,
# and fails the wait.
readonly BRIDGE_CONSUMING_LOG_EXECUTOR='"executor":"api"'
readonly MODE_NEXT_BRIDGE_LOG_ATTEMPTS=60
# The provisioning Job depends on NATS and on the callout. The operator now
# creates it only once a callout replica serves (#1702); before that its
# retries backed off exponentially and 19.5 minutes to complete was measured
# under adverse conditions (#1661). A few minutes on a healthy cluster, and the
# budget covers the wait for the callout too.
readonly MODE_NEXT_PROVISION_JOB_TIMEOUT_SECONDS=1500
# What the Job's status.conditions say when it is over, either way. A Job
# that exhausts its backoff carries Failed and never Complete, so the gate
# reads both rather than waiting the whole budget for a Complete that cannot
# come.
readonly JOB_CONDITION_COMPLETE="Complete"
readonly JOB_CONDITION_FAILED="Failed"
# What the CR's status says when the operator refused a provision render
# (updateStatusDegraded in platformagent_controller.go: the phase, and the
# Ready condition's reason a Failed provision Job is given). The provision
# wait prints the reason beside a Failed Job, and gate_cr_not_degraded reads
# both, so a refusal reds the lane rather than parking the CR Degraded over a
# working bus.
readonly CR_PHASE_DEGRADED="Degraded"
readonly CR_READY_REASON_PROVISION_FAILED="A2AProvisionFailed"
# How long a Failed Job is given to reach the CR's status before the failure
# is reported without it: the operator does not watch Jobs, it reads them on
# its requeue (30s while a provision Job runs), so the status lags the Job by
# up to one requeue. Polls of MODE_NEXT_POLL_SECONDS.
readonly MODE_NEXT_STATUS_ATTEMPTS=12
# The one Degraded gate_cr_not_degraded waits out rather than
# failing on (#2414): the operator gives the Ready condition this reason for
# any pod the scheduler marked Unschedulable, and that includes a pod waiting
# for the node an Autopilot scale-up is adding. The gate tells that case from
# the rest by the scheduler's own words in the message, which the operator
# copies in after "cannot be scheduled onto any available node:" -- a count
# of nodes short of CPU or memory, as in "1 node(s) didn't match
# PersistentVolume's node affinity, 2 Insufficient cpu, 2 Insufficient
# memory". One such count is enough, whatever else the message names: a node
# counted there is one the pod fits but for capacity, so another node like it
# places the pod. A message with no such count fails on the first read as
# before: node affinity or selector only, an untolerated taint only, or the
# RuntimeClass sentence the operator writes instead of the scheduler's when
# the CR requests one, none of which a scale-up fixes. So do the rarer
# shortfalls a new node would also fix (Too many pods, Insufficient
# ephemeral-storage): none of #2414's runs showed one, and widening the match
# is for when one turns up in a log.
readonly CR_READY_REASON_POD_UNSCHEDULABLE="PodUnschedulable"
readonly SCHEDULER_CAPACITY_SHORTFALL_RE='[0-9]+ Insufficient (cpu|memory)'
# How many more reads, MODE_NEXT_POLL_SECONDS apart, that Degraded gets before
# the gate fails on it: five minutes, for the scheduler to place the pod. The
# CR's status does not say when it has: the operator watches no Pods, so an
# assignment wakes nothing, and the status keeps the scheduler's message
# until the operator's next pass, which no Pod event starts: in practice the
# Deployment's status moving once the pod is Ready, or the steady-state
# requeue (fifteen minutes) once the provision Job is done. So while it
# forgives that Degraded about an agent pod the gate
# also reads the agent's pods, and the first one bound to a node ends the
# wait: the image pulls and the agent's start on the new node are the next
# gate's to time, on its rollout budget for the same Deployment, not this
# window's. The three runs in #2414 had the pod assigned within seconds; five
# minutes leaves room for a scale-up that takes a few minutes rather than one,
# and is half that rollout budget. Reads that return nothing count against
# the same window, the first read included, so it also bounds how long the
# gate tolerates a CR it cannot read.
readonly MODE_NEXT_UNSCHEDULABLE_ATTEMPTS=60
readonly A2A_PART_OF_SELECTOR="app.kubernetes.io/part-of=a2a-next"
readonly A2A_PROVISION_JOB_SELECTOR="kubeagents.x-k8s.io/a2a-component=provision"
readonly A2A_NATS_POD_SELECTOR="app=${PLATFORM_AGENT_CR_NAME}-a2a-nats"
# How much of each log the step keeps for the artifact: the tail of a pod or
# operator log on failure, the recent events, the gateway's last lines in the
# report, and how far back the agent's entrypoint log is scanned for its
# account of the A2A skill overlay.
readonly MODE_NEXT_DIAG_LOG_LINES=100
readonly MODE_NEXT_DIAG_EVENT_LINES=40
readonly MODE_NEXT_REPORT_LOG_LINES=30
readonly MODE_NEXT_ENTRYPOINT_SCAN_LINES=400
readonly MODE_NEXT_ENTRYPOINT_MATCH_LINES=40
# The operator's override variables (a2aGatewayImage and a2aWorkerImage in
# platformagent_a2a_manifests.go, a2aCalloutImage in platformagent_a2a_callout.go,
# a2aVerifierImage in platformagent_a2a_verifier.go, a2aToolsImage in
# platformagent_a2a_mcp.go for the MCP server and curator) and the repository
# names step 4 pushes the builds under, and the AgentProfile dispatcher's
# (a2aDispatcherImage in platformagent_a2a_dispatcher.go), which runs by
# default.
readonly A2A_GATEWAY_IMAGE_ENV_VAR="A2A_GATEWAY_IMAGE"
readonly A2A_CALLOUT_IMAGE_ENV_VAR="A2A_CALLOUT_IMAGE"
readonly A2A_WORKER_IMAGE_ENV_VAR="A2A_WORKER_IMAGE"
readonly A2A_VERIFIER_IMAGE_ENV_VAR="A2A_VERIFIER_IMAGE"
readonly A2A_TOOLS_IMAGE_ENV_VAR="A2A_TOOLS_IMAGE"
readonly A2A_TEAMS_INBOUND_IMAGE_ENV_VAR="A2A_TEAMS_INBOUND_IMAGE"
readonly A2A_DISPATCHER_IMAGE_ENV_VAR="A2A_DISPATCHER_IMAGE"
# Two of the rendered bridge's four operator settings (a2aBridgeImageEnvVar
# and a2aBridgeConcurrencyOperatorEnvVar in platformagent_a2a_bridge.go): its
# image and its BRIDGE_CONCURRENCY. The operator reads them from its own
# environment, as it does the overrides above; no CR field carries them. The
# third, A2A_BRIDGE_EXECUTOR, is left unset (BRIDGE_EXECUTOR_EXPECTED says why),
# and so is the fourth, A2A_BRIDGE_RESOURCES, so the lane runs the default sizing.
readonly A2A_BRIDGE_IMAGE_ENV_VAR="A2A_BRIDGE_IMAGE"
readonly A2A_BRIDGE_CONCURRENCY_ENV_VAR="A2A_BRIDGE_CONCURRENCY"
# Named only for the diagnosis when the bridge logs another executor.
readonly A2A_BRIDGE_EXECUTOR_OPERATOR_ENV_VAR="A2A_BRIDGE_EXECUTOR"
readonly A2A_GATEWAY_IMAGE_NAME="a2a-gateway"
readonly A2A_CALLOUT_IMAGE_NAME="a2a-authcallout"
readonly A2A_WORKER_IMAGE_NAME="a2a-worker"
readonly A2A_VERIFIER_IMAGE_NAME="a2a-verifier"
readonly A2A_TOOLS_IMAGE_NAME="a2a-tools"
readonly A2A_TEAMS_INBOUND_IMAGE_NAME="a2a-teams-inbound"
readonly A2A_DISPATCHER_IMAGE_NAME="a2a-dispatcher"
# The cluster AgentProfile's persona image (a2a/Dockerfile.persona-cluster,
# context agents/cluster/persona), built beside the A2A images so the lane runs
# this tree's persona.
readonly PERSONA_CLUSTER_IMAGE_NAME="persona-cluster"
# The tse AgentProfile's persona image (a2a/Dockerfile.persona-tse, context
# agents/tse/persona), built the same way (#3842).
readonly PERSONA_TSE_IMAGE_NAME="persona-tse"
# The fleet-audit AgentProfile's persona image (a2a/Dockerfile.persona-fleet-audit,
# context agents/fleet-audit/persona), built the same way (#5623).
readonly PERSONA_FLEET_AUDIT_IMAGE_NAME="persona-fleet-audit"
# The helpers AgentProfile's persona image (a2a/Dockerfile.persona-helpers,
# context agents/helpers/persona), built the same way (#5622).
readonly PERSONA_HELPERS_IMAGE_NAME="persona-helpers"
# The helpers-cluster AgentProfile's persona image
# (a2a/Dockerfile.persona-helpers-cluster, context
# agents/helpers-cluster/persona), built the same way (#5622).
readonly PERSONA_HELPERS_CLUSTER_IMAGE_NAME="persona-helpers-cluster"
# The project planner AgentProfile's persona image
# (a2a/Dockerfile.persona-project-planner, context agents/project-planner/persona),
# built the same way (#8279).
readonly PERSONA_PROJECT_PLANNER_IMAGE_NAME="persona-project-planner"
# The bridge image goes to the operator too (A2A_BRIDGE_IMAGE_ENV_VAR), which
# renders the bridge sidecar from it.
readonly A2A_BRIDGE_IMAGE_NAME="hermes-bridge"

# The image tag's parts (section 2 assembles them). The prefix is the pool
# repository's cleanup key: scripts/provision_ci_pool_project.sh deletes tagged
# images whose tag starts with it once they are 14 days old, so a tag outside
# it would be kept forever, one set of images per run.
readonly CI_IMAGE_TAG_PREFIX="pr-"
# Stands in for PULL_NUMBER on a run that is not a presubmit.
readonly CI_IMAGE_TAG_NO_PULL="local"
# Stands in for the commit when neither PULL_PULL_SHA nor a git checkout names one.
readonly CI_IMAGE_TAG_NO_COMMIT="latest"
readonly CI_IMAGE_TAG_SHA_CHARS=7

# Boskos, for the lease heartbeat below: the in-cluster endpoint the Prow
# wrapper leases from, with the owner convention BOSKOS_OWNER="${JOB_NAME}-${BUILD_ID}"
# (oss-test-infra prow/prowjobs/gke-labs/kube-agents/*.yaml); the same pair
# ci-teardown.sh and ci-eval-pr.sh derive.
readonly PROW_BOSKOS_DEFAULT_HOST="http://boskos.boskos.svc.cluster.local"

# The image build's wait (section 4, #3129). Submitted with --async and polled
# rather than streamed: on 2026-10-14 four runs' log tails stalled mid-push on
# two build nodes after Cloud Build had finished, and each sat six hours in
# the submit's log tail. The cap is cloudbuild-ci.yaml's 3600s build timeout
# plus margin for queueing; the submit (a source upload, the same long storage
# write) and every poll and log read carry their own deadline. `readonly
# VAR="${VAR:-default}"`: env still overrides, which is how the unit tests
# shrink the cap to seconds.
readonly BUILD_SUBMIT_TIMEOUT_SECONDS="${CI_BUILD_SUBMIT_TIMEOUT_SECONDS:-900}"
readonly BUILD_WAIT_CAP_SECONDS="${CI_BUILD_WAIT_CAP_SECONDS:-4200}"
readonly BUILD_POLL_INTERVAL_SECONDS="${CI_BUILD_POLL_INTERVAL_SECONDS:-15}"
readonly BUILD_CALL_TIMEOUT_SECONDS="${CI_BUILD_CALL_TIMEOUT_SECONDS:-60}"
# A `describe` that fails is polled again, but not for the whole cap: this
# many in a row (five minutes of polls, at most 25 with every call timing
# out) is a bad region, a revoked permission or an API outage, not a blip.
readonly BUILD_DESCRIBE_MAX_CONSECUTIVE_ERRORS="${CI_BUILD_DESCRIBE_MAX_CONSECUTIVE_ERRORS:-20}"
# Cloud Build's terminal states (Build.Status): the one that continues the
# deploy, and the ones that end it with the build's log.
readonly BUILD_SUCCESS_STATUS="SUCCESS"
readonly BUILD_FAILED_STATUSES="FAILURE INTERNAL_ERROR TIMEOUT CANCELLED EXPIRED"
# What a build id looks like (a UUID), so a submit whose stdout is not one is
# refused before it is polled.
readonly BUILD_ID_RE='^[0-9a-fA-F-]+$'
# A build that ended failed on BuildKit's "flightcontrol: exceeded retry
# timeout" is a Cloud Build builder flake, not the source: the same commit
# builds on a later submit (#3911). One immediate resubmit was not enough: on
# 12-14 four builds died on it and so did each one's resubmit. A line carrying
# both `ERROR:` and the phrase (BUILD_FLIGHTCONTROL_PATTERN, the 429's shape,
# so BuildKit's wrapped `ERROR: failed to solve: ...: flightcontrol: ...`
# counts too) earns up to three resubmits, the Nth after N times
# BUILD_FLIGHTCONTROL_BACKOFF_SECONDS, so the builder has time to recover. A
# flake dies partway into the build, so three of them add about two builds'
# time and six minutes of waiting to the smoke.
# .github/scripts/cloud_build_submit.sh does the same for main's publish: the
# same pattern, three resubmits and backoff, with the 429's one resubmit kept
# on a budget of its own.
readonly BUILD_FLIGHTCONTROL_ERROR="flightcontrol: exceeded retry timeout"
readonly BUILD_FLIGHTCONTROL_PATTERN="ERROR:.*${BUILD_FLIGHTCONTROL_ERROR}"
readonly BUILD_FLIGHTCONTROL_MAX_RESUBMITS=3
readonly BUILD_FLIGHTCONTROL_BACKOFF_SECONDS="${CI_BUILD_FLIGHTCONTROL_BACKOFF_SECONDS:-60}"
# A base-image pull that mirror.gcr.io answered with "429 Too Many Requests"
# is a registry rate limit, not the source (#7033). It earns up to two
# resubmits, each after a pause long enough to outlast the limit's window: a
# 120 s pause with one resubmit lost three smokes on 12-02/03, two to a second
# 429 and one to a flightcontrol flake on the resubmit. The two budgets are
# counted apart, so a rate-limited build whose resubmit meets flightcontrol
# still gets that flake's own resubmits. Nothing else is resubmitted. The worst
# case is six submits, each under its own BUILD_WAIT_CAP_SECONDS, plus five
# backoffs; the Prow job's timeout ends a run that long before section 4 does.
readonly BUILD_RATE_LIMIT_ERROR="429 Too Many Requests"
# Matched only on an error line: the platform image's verify step prints the
# phrase in an ok line whenever it runs (verify_scheduler_failure_line.py), so
# a bare match read every such failed build as rate limited (#9211). The same
# pattern as .github/scripts/cloud_build_submit.sh's (#7666);
# tests/test_ci_deploy_image_build.py holds the two equal.
readonly BUILD_RATE_LIMIT_PATTERN="ERROR:.*${BUILD_RATE_LIMIT_ERROR}"
readonly BUILD_RATE_LIMIT_BACKOFF_SECONDS="${CI_BUILD_RATE_LIMIT_BACKOFF_SECONDS:-300}"
readonly BUILD_RATE_LIMIT_MAX_RESUBMITS=2

# ─── 1. Validation & Pre-checks ───────────────────────────────────────────────
# Required on every eval provider: the judge reads it (JUDGE_API_KEY in
# ci-eval-pr.sh). Under vertex_ai the chart's credentials secret also carries it;
# under gemini the agent uses the leased project's own key instead
# (resolve_agent_gemini_api_key below). Exempt under openai_compatible (used by
# zero-token install smoke, which runs no judge).
# --- gemini api key required: begin
if [ "${MODEL_PROVIDER:-}" != "${MODEL_PROVIDER_OPENAI_COMPATIBLE}" ] && [ -z "${GEMINI_API_KEY:-}" ]; then
  echo "ERROR: GEMINI_API_KEY environment variable is required"
  exit 1
fi
# --- gemini api key required: end

# Checked here rather than where the key is generated, because the failure it
# prevents is invisible for fifteen minutes: with no public half in
# platform-agent-secrets the chart renders no <name>-shell-authorized-keys, and
# the sandbox pod then sits in ContainerCreating on a `secret not found` mount
# error until step 6's rollout gate times out. Fail at second zero instead.
if ! command -v ssh-keygen >/dev/null 2>&1; then
  echo "ERROR: ssh-keygen is required to generate the shell sandbox keypair"
  exit 1
fi

# The web console gate (6a) reads the console's JSON with python3, which the
# eval already needs; checked
# here so a runner without it fails before the build rather than after it.
if ! command -v python3 >/dev/null 2>&1; then
  echo "ERROR: python3 is required to verify the web console's routes"
  exit 1
fi

# ─── 2. Configuration Environment Variables ───────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SCRIPT_DIR}/ci-env.sh"
source "${SCRIPT_DIR}/../tags.env"
# The web console probe the gate in 6a runs.
# shellcheck source=hack/web-console-probe.sh
source "${SCRIPT_DIR}/web-console-probe.sh"
# EVAL_REPLAY_SHADOW and its bucket and job tags (resolve_replay_shadow in
# ci-env.sh), checked before anything is built, the way the session-affinity
# settings are above.
resolve_replay_shadow || exit 1
# Under EVAL_REPLAY_RERECORD=true, the checkout must be on main's history
# before anything is built from it (check_replay_rerecord_checkout in ci-env.sh).
check_replay_rerecord_checkout . || exit 1
# The failure dump first, because it reads the exit status; then the lease
# heartbeat started below is stopped (a no-op until it starts).
DEPLOY_HEARTBEAT_PID=""
stop_deploy_heartbeat() { kill "${DEPLOY_HEARTBEAT_PID:-}" 2>/dev/null || true; }
deploy_exit() {
  local exit_code=$?
  set +e
  # A failed deploy runs no eval to wait for the background fetch.
  [ "${exit_code}" -eq 0 ] || stop_replay_presubmit_fetch
  (exit "${exit_code}")
  dump_prow_artifacts_on_failure
  stop_deploy_heartbeat
  # The web console gate's tunnel (6a), if a failure left one open.
  kill "${WEB_CONSOLE_PF_PID:-}" 2>/dev/null || true
}
trap deploy_exit EXIT

# Boskos lease heartbeat for the deploy's own lifetime (#3129). The Prow
# wrapper's `boskosctl heartbeat` covers this step too, but it stops at its
# own --timeout (5h by default), and a deploy held past that point -- the four
# image-build hangs of 2026-10-14 -- lost its lease, was re-leased to another
# run, and at the ceiling tore that run's install down. The daemon
# ci-teardown.sh and ci-eval-pr.sh already run beats here as well, for exactly
# this script's lifetime, so the lease stays this run's however long the deploy
# takes and whatever a job definition does. Same endpoint and owner convention
# as the wrapper; outside Prow nothing is derived and the daemon disables
# itself with one line.
if [ -n "${JOB_NAME:-}" ] && [ -n "${BUILD_ID:-}" ]; then
  export BOSKOS_HOST="${BOSKOS_HOST:-${PROW_BOSKOS_DEFAULT_HOST}}"
  export BOSKOS_RESOURCE_NAME="${BOSKOS_RESOURCE_NAME:-${PROJECT_ID}}"
  export BOSKOS_OWNER_NAME="${BOSKOS_OWNER_NAME:-${JOB_NAME}-${BUILD_ID}}"
fi
"${SCRIPT_DIR}/boskos_heartbeat.sh" &
DEPLOY_HEARTBEAT_PID=$!
ensure_helm

# The image tag, carried by every image this run builds and installs. It has
# to be one no node has seen: pool clusters keep their nodes' image cache
# between leases and these images pull IfNotPresent, so a reused tag runs
# whatever it pointed at the last time that node pulled it, and a run can
# install a mix of its own images and older ones (gke-labs/kube-agents#2766).
# BUILD_ID, which Prow sets on every job type, makes it unique per run. Without
# it a periodic reused one tag forever, and a presubmit re-run of the same head
# reused its tag after main had moved, though Prow builds the head merged onto
# the current main. The commit is there to be read: the pull request's head on
# a presubmit, otherwise the checkout's HEAD, since Prow sets no PULL_* on a
# periodic (EnvForSpec returns before them) and on a batch HEAD is the merge
# the run builds.
if [ -n "${PULL_PULL_SHA:-}" ]; then
  TAG_COMMIT="${PULL_PULL_SHA}"
else
  TAG_COMMIT="$(git -C "${SCRIPT_DIR}/.." rev-parse HEAD 2>/dev/null || true)"
fi
TAG_COMMIT="${TAG_COMMIT:-${CI_IMAGE_TAG_NO_COMMIT}}"
TAG="${CI_IMAGE_TAG_PREFIX}${PULL_NUMBER:-${CI_IMAGE_TAG_NO_PULL}}-${TAG_COMMIT:0:${CI_IMAGE_TAG_SHA_CHARS}}"
if [ -n "${BUILD_ID:-}" ]; then
  TAG="${TAG}-${BUILD_ID}"
fi
export TAG
export AR_REPO="${AR_REPO:-us-central1-docker.pkg.dev/${PROJECT_ID}/kube-agents}"

export IMG="${AR_REPO}/kube-agents-operator:${TAG}"
export AGENT_IMAGE="${AR_REPO}/platform-agent"
export AGENT_TAG="${TAG}"
export IMAGE_TAG="${TAG}"

# The operator's A2A image overrides, as chart values: step 4 fills it once
# the image references exist, and step 5 expands it into the Helm install.
A2A_OPERATOR_ENV_ARGS=()
# The eval's audits open no remediation pull request on their own: the
# write safeguard charges any pull request in a repetition's
# window to the case in flight, and the fleet audits' automatic sweep (the
# first-run chain included) writes one whenever a pool repository declares a
# workload with a major finding (#3439). spec.deployment.env carries the
# switch (env[4] in the install below); the operator forwards it to the
# shell sandbox, where finish runs. The install also enables the `cluster`
# AgentProfile and the optional `tse` one, which the profile dispatcher serves
# (their images are set with the A2A overrides below). tse also scaffolds
# `/opt/data/profiles/tse` for the Kanban case (#3492); its persona image is
# #3842's.
# env[3] turns the broker's proposal
# readings sweep off (CREDENTIAL_PROXY_VCS_READINGS=off). Its hourly forge
# budget is sized for one install per GitHub App installation, and every eval
# project shares one, so concurrent lanes drained its quota and the cases' own
# forge calls failed with FORGE_RATE_LIMITED (#4611). env[5], also on every
# install, turns the post-merge check on in silent mode: the pr_opened plugin
# records each fix and the check stores outcomes for the case that grades it
# (gke-labs/kube-agents#6343), and nothing is posted, so no case meets a GitHub
# write it did not ask for. env[6] caps each post-merge step at five records a
# run: the cron ticks every five minutes on every install and reads the forge
# for each waiting record (none when there are none) on the GitHub App
# installation every eval project shares (#4611, #6105), so about 60 reads an
# hour an install. The cap takes effect with #6308, which adds reads_per_tick()
# and the operator's allowlist entry; before it the name is dropped and each
# step reads up to its default of 20.

# webConsole.gatewayTurns (#10581): on the nightly tier the web console sends
# its turns through the A2A gateway on the bus, so the console-door eval case
# (bench/tasks/console-card-synthesis) grades the path every console user takes
# once that is the default. Every job with EVAL_TIER=nightly gets it: the
# nightly lanes, and the forge (gitlab-next, ghes-next, gitlab-ce-next) and
# model-rotation lanes that run as nightly. No presubmit or
# validated-capabilities job sets that tier, so they keep the agent API door
# (hack/ci-eval-pr.sh reads the same variable).
web_console_gateway_turns_helm_args() {
  if [ "${EVAL_TIER:-}" = "nightly" ]; then
    echo "--set webConsole.gatewayTurns=true"
  fi
}
WEB_CONSOLE_GATEWAY_TURNS_HELM_ARGS=()
read -r -a WEB_CONSOLE_GATEWAY_TURNS_HELM_ARGS <<<"$(web_console_gateway_turns_helm_args)"

# The shadow-mode replay proxy (on by default; resolved above): the
# image step 4 builds (cloudbuild-ci.yaml's replay-shadow-proxy step) and the
# chart values step 5 installs it with. Both empty when it is off, so the build
# and the release are byte-for-byte what they were. resolve_replay_shadow
# refuses it on the release-candidate path, which builds nothing. Its mode is
# record on a trusted nightly and replay on the replay lane (EVAL_REPLAY_LANE),
# both of which build from main's checkout: the lane refuses any pull-request
# ref. A presubmit stays in shadow mode unless EVAL_REPLAY_PRESUBMIT replays
# the cases its base lists, with the proxy built from that base.

REPLAY_SHADOW_PROXY_URI=""
REPLAY_SHADOW_HELM_ARGS=()
if [ "${REPLAY_SHADOW_ACTIVE:-false}" = "true" ]; then
  REPLAY_SHADOW_PROXY_URI="${AR_REPO}/${REPLAY_SHADOW_IMAGE_NAME}:${TAG}"
fi
# EVAL_REPLAY_PROXY_FROM_BASE=true builds that image from PULL_BASE_SHA's
# files, extracted under the directory step 4 uploads (the build's `.`);
# stage_replay_proxy_base in ci-env.sh. Off, it sets nothing.
stage_replay_proxy_base . || exit 1
# EVAL_REPLAY_PRESUBMIT=true: the cases PULL_BASE_SHA lists decide replay or
# shadow (resolve_replay_presubmit_cases in ci-env.sh), after the stage above
# has the base in the checkout. Off, it sets nothing.
resolve_replay_presubmit_cases . || exit 1
# With cases listed, the replay cache's fetch starts now, in the background,
# with PULL_BASE_SHA's fetch_cache.py, so it overlaps the build and the
# install; the eval waits for it before its first case, and this shell's
# parent, the job's, is the one whose end stops it (start_replay_presubmit_fetch
# in ci-env.sh). Never fails the deploy.
start_replay_presubmit_fetch . "${PPID}"
if [ "${REPLAY_SHADOW_ACTIVE:-false}" = "true" ]; then
  replay_shadow_helm_args "${AR_REPO}/${REPLAY_SHADOW_IMAGE_NAME}" "${TAG}" || exit 1
  echo "Shadow replay proxy: goes in front of LiteLLM (${REPLAY_SHADOW_KIND}, ${REPLAY_SHADOW_MODE} mode, build ${REPLAY_SHADOW_BUILD}); EVAL_REPLAY_SHADOW=false turns it off"
fi
# Per-request eval run tags ride the proxy: on with it, off without it
# (eval_run_tags_helm_args), and EVAL_RUN_TAGS=false turns them off alone.
eval_run_tags_helm_args

# ─── 2a. Image Source: Pull Request Build, or Published Release Candidate ─────
# RC_COMMIT_SHA unset is the presubmit and everything this script did before the
# variable existed: build the pull request's images into the leased project's
# Artifact Registry and install those. Set, it is the release-candidate eval —
# the candidate's images are already published, so there is nothing to build and
# rebuilding would measure a different artefact than the one being released.
#
# hack/resolve-rc-target.sh produces the value and documents why the caller, not
# this script, checks the tree out at that commit.
#
# The two paths differ in registry AND in image name: the leased project's
# Artifact Registry carries `kube-agents-operator`, the published one is
# `k8s-operator`. That is why the RC path drops the repository overrides rather
# than rewriting them — the chart already defaults every image to its published
# name on GHCR, so only the tag has to be said. When the registry the candidate
# was published to is not that default (whatever get_registry_prefix returns
# that is not DEFAULT_REGISTRY_PREFIX), the RC path says the registry once, as global.imageRegistry, which the chart puts in
# front of every first-party image's published name; the names stay the
# chart's. The same drop is what carries the credential-proxy sidecar across:
# it is not a chart value this lane sets, the operator derives it from the agent image by
# rewriting the trailing path element and keeping the tag
# (resolveCredentialProxyImage in k8s-operator/internal/controller/
# platformagent_manifests.go), so it follows whichever repository the agent uses
# without being named here. The two AgentPlugin images (pubsub-platform and
# gke-stockout-investigator) are rendered on both paths, so the Pub/Sub platform
# adapter runs in the gateway of every install the presubmit tests: on the
# pull-request path from this build (the `agent-plugins` step of
# cloudbuild-ci.yaml), on the release-candidate path from the candidate's
# published images. Section 7b gates on the adapter pulling through the broker.
# The stockout investigator's own execution limits are not applied
# (plugins.stockoutInvestigator.applyTuning=false): the eval agent keeps the
# tuning it is graded under, and the plugin is here for its ingress alone.
if [ -n "${RC_COMMIT_SHA:-}" ]; then
  # The release pipeline publishes the A2A
  # images and the bridge beside the others (REQUIRED_RELEASE_IMAGES, which
  # the image check below requires), and step 4 hands the operator their
  # published references with the inject door and the bridge's concurrency,
  # as it does the pull request's builds.

  # Sourced inside the branch, deliberately. The presubmit path must not acquire
  # a second file's exports and functions just because this one exists.
  # shellcheck source=scripts/release/common.sh
  source "${SCRIPT_DIR}/../scripts/release/common.sh"
  RC_REGISTRY_PREFIX="$(get_registry_prefix)"

  # The checkout contract, enforced rather than only documented. Only the images
  # come from RC_COMMIT_SHA; the chart, the CRDs, bench/tasks and bench/tf/fleet
  # all come from the tree this runs in, so a caller that sets the variable
  # without checking the tree out first gets a run that installs the candidate's
  # images against another revision's everything-else and reports an ordinary
  # green verdict for a combination that will never ship. Nothing else in the
  # run can notice that, which is why it fails here instead of warning.
  RC_TREE_SHA="$(git -C "${SCRIPT_DIR}/.." rev-parse HEAD 2>/dev/null || echo "")"
  if [ "${RC_TREE_SHA}" != "${RC_COMMIT_SHA}" ]; then
    echo "ERROR: RC_COMMIT_SHA is ${RC_COMMIT_SHA} but this tree is at ${RC_TREE_SHA:-an unknown commit}."
    echo "       Check the tree out at the candidate first, then re-run:"
    echo "         git checkout --detach ${RC_COMMIT_SHA}"
    echo "       hack/resolve-rc-target.sh's header explains why the checkout is"
    echo "       the caller's job and cannot be done from inside this script."
    exit 1
  fi

  # Cheap, and 15 minutes earlier than the alternative. Without it a missing
  # image surfaces as `helm --wait` timing out on ImagePullBackOff, which reads
  # as a broken chart rather than an unpublished commit. resolve-rc-target.sh
  # checks the same thing; this repeats it because RC_COMMIT_SHA can be set by
  # hand, and because that script is not what a Prow job is obliged to call.
  if ! check_commit_images_exist "${RC_COMMIT_SHA}"; then
    echo "ERROR: ${RC_REGISTRY_PREFIX} has no complete image set at ${RC_COMMIT_SHA}."
    echo "       Required: ${REQUIRED_RELEASE_IMAGES[*]}"
    echo "       docker-publish-ghcr.yml runs on every push to main; a queued or"
    echo "       failed run leaves the commit with no images to install."
    exit 1
  fi

  export TAG="${RC_COMMIT_SHA}"
  export IMG="${RC_REGISTRY_PREFIX}/k8s-operator:${TAG}"
  export AGENT_IMAGE="${RC_REGISTRY_PREFIX}/platform-agent"
  export AGENT_TAG="${TAG}"
  export IMAGE_TAG="${TAG}"

  IMAGE_ARGS=(
    --set-string "operator.image.tag=${TAG}"
    --set-string "platformAgent.deployment.image.tag=${TAG}"
    --set-string "agentSandbox.image.tag=${TAG}"
    --set-string "plugins.pubsubPlatform.image.tag=${TAG}"
    --set-string "plugins.stockoutInvestigator.image.tag=${TAG}"
    # The web console too: the chart defaults its repository to the published
    # one, so the tag is the whole of it.
    --set-string "webConsole.image.tag=${TAG}"
  )
  # Only when the candidate's registry is not the chart's default: the check
  # above asked RC_REGISTRY_PREFIX, so the install has to pull from it too, or
  # the run verifies one registry and installs from another.
  if [ "${RC_REGISTRY_PREFIX}" != "${DEFAULT_REGISTRY_PREFIX}" ]; then
    IMAGE_ARGS+=(--set-string "global.imageRegistry=${RC_REGISTRY_PREFIX}")
  fi
  DEPLOY_SOURCE="release candidate ${RC_COMMIT_SHA:0:7} from ${RC_REGISTRY_PREFIX}"
else
  IMAGE_ARGS=(
    --set-string "operator.image.repository=${AR_REPO}/kube-agents-operator"
    --set-string "operator.image.tag=${TAG}"
    --set-string "platformAgent.deployment.image.repository=${AR_REPO}/platform-agent"
    --set-string "platformAgent.deployment.image.tag=${TAG}"
    --set-string "agentSandbox.image.repository=${AR_REPO}/agent-sandbox"
    --set-string "agentSandbox.image.tag=${TAG}"
    --set-string "plugins.pubsubPlatform.image.repository=${AR_REPO}/${PLUGIN_IMAGE_PUBSUB_PLATFORM}"
    --set-string "plugins.pubsubPlatform.image.tag=${TAG}"
    --set-string "plugins.stockoutInvestigator.image.repository=${AR_REPO}/${PLUGIN_IMAGE_STOCKOUT_INVESTIGATOR}"
    --set-string "plugins.stockoutInvestigator.image.tag=${TAG}"
    # The web console, from the image step 4 builds beside the others
    # (cloudbuild-ci.yaml's web-console step).
    --set-string "webConsole.image.repository=${AR_REPO}/${WEB_CONSOLE_IMAGE_NAME}"
    --set-string "webConsole.image.tag=${TAG}"
    # The GitHub token minter, from the image step 4 builds beside the others
    # (cloudbuild-ci.yaml's github-token-minter step). The chart renders it
    # only when the minter is on. On the release-candidate path it needs no
    # line: its tag follows the operator image's, then the agent image's,
    # and its repository is the published one.
    --set-string "githubMinter.image.repository=${AR_REPO}/${GITHUB_TOKEN_MINTER_IMAGE_NAME}"
    --set-string "githubMinter.image.tag=${TAG}"
  )
  DEPLOY_SOURCE="PR #${PULL_NUMBER:-local} build (${TAG})"
fi

# vertex_ai stays the default, for the presubmits' concurrency. On 2026-09-02
# every smoke run redded on 429s from one shared Gemini Developer API key's
# fixed paid-tier-3 quota -- 8,000,000 input tokens/minute for the model then in use,
# named in the error body -- with five concurrent builds drawing ~94k-token
# turns from one shared minute window (#1097; the full diagnosis with build
# artifacts is on #1184). Vertex AI serves the same Gemini models under dynamic
# shared quota, with no fixed per-minute wall, and authenticates the LiteLLM pod
# through Workload Identity (the kubeagents-litellm KSA annotation below)
# instead of an API key.
# When a job exports MODEL_PROVIDER=gemini, the agent reads the leased
# project's own key from that project's Secret Manager
# (resolve_agent_gemini_api_key below). Each project's key has its own quota,
# so the shared-minute 429 storm cannot recur there. The job env's
# GEMINI_API_KEY stays the judge's key.
# Overridable so a rollout problem is a job-env flip rather than a revert.
# Anyone flipping MODEL_DEFAULT_NAME: ci-eval-pr.sh stamps records with its
# own AGENT_MODEL_OVERRIDE, so flip both or the eval version key names a
# model the install is not serving.
# --- agent model required in a Prow job: begin
# In a Prow job (JOB_NAME is set by Prow and by nothing else, as the flag
# guard below says) the lane's config sets all three, read from the build
# cluster's eval-model Secret, and this public script names none: a job that
# arrives without them stops here, before the image build and the Helm
# install, instead of deploying the local default below, a model nobody
# chose. AGENT_MODEL_OVERRIDE is hack/ci-eval-pr.sh's, checked here too so
# the lease is not spent on a deploy whose records would stamp the default.
# A local run keeps the defaults.
if [ -n "${JOB_NAME:-}" ]; then
  for required_model_var in MODEL_PROVIDER MODEL_DEFAULT_NAME AGENT_MODEL_OVERRIDE; do
    if [ -z "${!required_model_var:-}" ]; then
      # Two lines: the CI health digest quotes the FATAL line cut at 200 characters.
      echo "FATAL: ${required_model_var} is unset or empty; a Prow job sets it from the build cluster's eval-model Secret (docs/ci-pool-projects.md 5.10)." >&2
      echo "The lane's config in oss-test-infra reads the Secret; this repository's scripts default the model only outside Prow." >&2
      exit 1
    fi
  done
fi
# --- agent model required in a Prow job: end
export MODEL_PROVIDER="${MODEL_PROVIDER:-vertex_ai}"
# --- agent key: begin
# Sets AGENT_GEMINI_API_KEY, the key the agent's credentials secret carries.
# Under gemini it is the leased project's own key, and an unreadable or empty
# secret stops the deploy here, before any Helm call: no fallback to the job
# env's key, whose shared quota is what the per-project key replaces. Under any
# other provider it is GEMINI_API_KEY unchanged. The key is never echoed. A
# whitespace-only value counts as empty, and the surrounding whitespace of a
# stored value (a trailing newline, a CRLF's \r) is dropped.
resolve_agent_gemini_api_key() {
  if [ "${MODEL_PROVIDER}" != "${MODEL_PROVIDER_GEMINI}" ]; then
    AGENT_GEMINI_API_KEY="${GEMINI_API_KEY:-}"
    return 0
  fi
  local key=""
  if ! key="$(gcloud secrets versions access latest --secret="${EVAL_AGENT_GEMINI_KEY_SECRET}" --project="${PROJECT_ID}")" || [[ -z "${key//[[:space:]]/}" ]]; then
    echo "FATAL: MODEL_PROVIDER=gemini but Secret Manager ${PROJECT_ID}/${EVAL_AGENT_GEMINI_KEY_SECRET} cannot be read as this runner or is empty. Run scripts/provision_ci_pool_gemini_key.sh ${PROJECT_ID} to mint the project's key and grant the runner access." >&2
    exit 1
  fi
  # A real key holds no whitespace: drop what surrounds it, a CRLF's \r included.
  key="${key#"${key%%[![:space:]]*}"}"
  key="${key%"${key##*[![:space:]]}"}"
  AGENT_GEMINI_API_KEY="${key}"
  echo "Agent key: Secret Manager ${PROJECT_ID}/${EVAL_AGENT_GEMINI_KEY_SECRET} (MODEL_PROVIDER=${MODEL_PROVIDER})"
}
# --- agent key: end
resolve_agent_gemini_api_key
export MODEL_DEFAULT_NAME="${MODEL_DEFAULT_NAME:-gemini-3.1-pro-preview}"
# --- reasoning effort: begin
# The reasoning effort the gateway asks the model for on every request, the
# chart's litellm.reasoningEffort: low, medium or high, or empty for the
# model's own default. A validated-capabilities run names it beside the model, and
# hack/ci-eval-pr.sh stamps the same variable on every case record, so a
# record says which effort the agent ran at and a window never pools two
# efforts. Checked here, before the lease is spent on a deploy the chart's
# schema would refuse at step 5c. The deploy never sets litellm.dropParams,
# so an effort a provider does not take fails its requests loudly rather
# than being dropped in silence. The FATAL line names the effort only.
export EVAL_REASONING_EFFORT="${EVAL_REASONING_EFFORT:-}"
case "${EVAL_REASONING_EFFORT}" in
  "" | low | medium | high) ;;
  *)
    echo "FATAL: EVAL_REASONING_EFFORT='${EVAL_REASONING_EFFORT}' is not low, medium, high or empty (the model default)." >&2
    exit 1
    ;;
esac
echo "Agent model for this install: ${MODEL_PROVIDER}/${MODEL_DEFAULT_NAME}, reasoning effort: ${EVAL_REASONING_EFFORT:-model default}"
# --- reasoning effort: end
# --- max tokens: begin
# Checked here, before the image build, like the effort above; unset or empty leaves
# the chart's default (no budget). The FATAL line does not quote the value.
MAX_TOKENS_HELM_ARGS=()
if [ -n "${EVAL_MAX_TOKENS:-}" ]; then
  if [[ ! "${EVAL_MAX_TOKENS}" =~ ${EVAL_MAX_TOKENS_FORM} ]]; then
    echo "FATAL: EVAL_MAX_TOKENS must be a positive integer of at most ${EVAL_MAX_TOKENS_MAX_DIGITS} digits, without leading zeros." >&2
    exit 1
  fi
  MAX_TOKENS_HELM_ARGS=(--set "litellm.maxTokens=${EVAL_MAX_TOKENS}")
fi
echo "Agent output budget: ${EVAL_MAX_TOKENS:-chart default}"
# --- max tokens: end
# --- openai_compatible endpoint: begin
OPENAI_COMPATIBLE_HELM_ARGS=()
if [ "${MODEL_PROVIDER}" = "${MODEL_PROVIDER_OPENAI_COMPATIBLE}" ]; then
  if [ -z "${EVAL_OPENAI_COMPATIBLE_API_BASE:-}" ]; then
    echo "FATAL: MODEL_PROVIDER=openai_compatible requires EVAL_OPENAI_COMPATIBLE_API_BASE." >&2
    exit 1
  fi
  OPENAI_COMPATIBLE_HELM_ARGS=(--set-string "litellm.openaiCompatible.apiBase=${EVAL_OPENAI_COMPATIBLE_API_BASE}")
  if [ -n "${EVAL_OPENAI_COMPATIBLE_TARGET_PORT:-}" ]; then
    if [[ ! "${EVAL_OPENAI_COMPATIBLE_TARGET_PORT}" =~ ^[1-9][0-9]{0,4}$ ]] || [ "${EVAL_OPENAI_COMPATIBLE_TARGET_PORT}" -gt "${MAX_TCP_PORT}" ]; then
      echo "FATAL: EVAL_OPENAI_COMPATIBLE_TARGET_PORT must be numeric (1-${MAX_TCP_PORT})." >&2
      exit 1
    fi
    OPENAI_COMPATIBLE_HELM_ARGS+=(--set "litellm.openaiCompatible.targetPort=${EVAL_OPENAI_COMPATIBLE_TARGET_PORT}")
  fi
  # The CIDRs the server is reached at: the chart's
  # litellm.openaiCompatible.egressCIDRs. Its render refuses a server outside
  # the cluster at a private address, or on a port the gateway's 443 rule does
  # not reach, unless this names where it is. The FATAL lines here name the
  # variable and not its value. The chart's own refusals at step 5c (an entry
  # that overlaps link-local; a private address with this unset) quote the
  # entry or the base URL.
  if [ -n "${EVAL_OPENAI_COMPATIBLE_EGRESS_CIDRS:-}" ]; then
    if [[ ! "${EVAL_OPENAI_COMPATIBLE_EGRESS_CIDRS}" =~ ${OPENAI_COMPATIBLE_EGRESS_CIDRS_FORM} ]]; then
      echo "FATAL: EVAL_OPENAI_COMPATIBLE_EGRESS_CIDRS must be IPv4 CIDRs separated by commas, with no spaces and no leading zeros, each with a prefix from /${OPENAI_COMPATIBLE_EGRESS_MIN_PREFIX} to /${OPENAI_COMPATIBLE_EGRESS_MAX_PREFIX}." >&2
      exit 1
    fi
    IFS=',' read -r -a openai_compatible_egress_cidrs <<< "${EVAL_OPENAI_COMPATIBLE_EGRESS_CIDRS}"
    if [ "${#openai_compatible_egress_cidrs[@]}" -gt "${OPENAI_COMPATIBLE_EGRESS_MAX_CIDRS}" ]; then
      echo "FATAL: EVAL_OPENAI_COMPATIBLE_EGRESS_CIDRS holds more than ${OPENAI_COMPATIBLE_EGRESS_MAX_CIDRS} entries." >&2
      exit 1
    fi
    for openai_compatible_egress_cidr in "${openai_compatible_egress_cidrs[@]}"; do
      openai_compatible_egress_prefix="${openai_compatible_egress_cidr##*/}"
      IFS='.' read -r -a openai_compatible_egress_octets <<< "${openai_compatible_egress_cidr%/*}"
      for openai_compatible_egress_octet in "${openai_compatible_egress_octets[@]}"; do
        if [ "${openai_compatible_egress_octet}" -gt "${OPENAI_COMPATIBLE_EGRESS_MAX_OCTET}" ]; then
          echo "FATAL: EVAL_OPENAI_COMPATIBLE_EGRESS_CIDRS holds an entry with an octet above ${OPENAI_COMPATIBLE_EGRESS_MAX_OCTET}." >&2
          exit 1
        fi
      done
      if [ "${openai_compatible_egress_prefix}" -lt "${OPENAI_COMPATIBLE_EGRESS_MIN_PREFIX}" ] || [ "${openai_compatible_egress_prefix}" -gt "${OPENAI_COMPATIBLE_EGRESS_MAX_PREFIX}" ]; then
        echo "FATAL: EVAL_OPENAI_COMPATIBLE_EGRESS_CIDRS holds an entry whose prefix is outside /${OPENAI_COMPATIBLE_EGRESS_MIN_PREFIX} to /${OPENAI_COMPATIBLE_EGRESS_MAX_PREFIX}." >&2
        exit 1
      fi
    done
    OPENAI_COMPATIBLE_HELM_ARGS+=(--set "litellm.openaiCompatible.egressCIDRs={${EVAL_OPENAI_COMPATIBLE_EGRESS_CIDRS}}")
  fi
fi
# --- openai_compatible endpoint: end
# Default to enforcing CMEK database encryption on CI evaluation clusters.
# Set ALLOW_UNENCRYPTED_SECRETS=true to bypass CMEK checks on unencrypted test clusters.
export ALLOW_UNENCRYPTED_SECRETS="${ALLOW_UNENCRYPTED_SECRETS:-false}"

export KSA_NAME="kubeagents-platform-agent"
export GSA_NAME="kubeagents-platform-gsa"
# The gateway's own identity, deliberately not GSA_NAME: LiteLLM is a
# network-exposed proxy forwarding attacker-influenceable prompt content, so
# it holds roles/aiplatform.user and nothing else (the site's
# security-and-iam.md, "The Vertex AI gateway is a separate identity"). The
# pair must exist in the leased PROJECT_ID before a vertex_ai deploy;
# provision_ci_pool_project.sh creates it, verify_ci_pool_project.py checks
# it, and docs/ci-pool-projects.md carries the hand repair.
export LITELLM_GSA_NAME="kubeagents-litellm-gsa"
export MEMORY_ENABLED="false"
export USER_PROFILE_ENABLED="false"
export GOOGLE_CHAT_ENABLED="false"
export SLACK_ENABLED="false"

# ─── 2a. The Slack lane's Slack (EVAL_SLACK_LANE=1) ──────────────────────────
# Slack on, through the eval app, with Google Chat off so Slack holds the A2A
# gateway; the CI channel as the home channel; the test user on the allowlist
# and on operator.slackTestUsers, so the gateway reads its user-token posts as
# its own. The tokens reach Helm as --set-file from a 0700 directory, never on
# argv, removed beside the sandbox key once the release is in. Any secret
# unreadable: Slack stays off, the error's class (not found, permission denied)
# is logged, and hack/ci-eval-pr.sh, which checks the installed CR, skips the
# lane. Empty on every other run.
SLACK_LANE_HELM_ARGS=()
if [ "${EVAL_SLACK_LANE:-}" = "1" ]; then
  SLACK_LANE_DIR="$(mktemp -d)"
  chmod 700 "${SLACK_LANE_DIR}"
  slack_lane_missing=()
  for slack_lane_secret in "${SLACK_LANE_BOT_TOKEN_SECRET}" "${SLACK_LANE_APP_TOKEN_SECRET}" "${SLACK_LANE_CHANNEL_SECRET}" "${SLACK_LANE_TEST_USER_SECRET}"; do
    slack_lane_value="$(gcloud secrets versions access latest --secret="${slack_lane_secret}" --project="${SLACK_LANE_SECRETS_PROJECT}" 2>"${SLACK_LANE_DIR}/err" | tr -d '[:space:]')" || slack_lane_value=""
    if [ -z "${slack_lane_value}" ]; then
      # gcloud's error names the failure, never the value: NOT_FOUND until the
      # secret exists, PERMISSION_DENIED while the runner lacks the grant.
      slack_lane_missing+=("${slack_lane_secret} ($(grep -oE 'NOT_FOUND|PERMISSION_DENIED|UNAUTHENTICATED' "${SLACK_LANE_DIR}/err" | head -n 1 || true))")
      continue
    fi
    printf '%s' "${slack_lane_value}" >"${SLACK_LANE_DIR}/${slack_lane_secret}"
  done
  unset slack_lane_value
  if [ "${#slack_lane_missing[@]}" -gt 0 ]; then
    echo "Slack lane: ${slack_lane_missing[*]} not readable in ${SLACK_LANE_SECRETS_PROJECT}; installing without Slack, and the lane will skip"
  else
    SLACK_LANE_CHANNEL="$(cat "${SLACK_LANE_DIR}/${SLACK_LANE_CHANNEL_SECRET}")"
    SLACK_LANE_TEST_USER="$(cat "${SLACK_LANE_DIR}/${SLACK_LANE_TEST_USER_SECRET}")"
    SLACK_LANE_HELM_ARGS=(
      --set "platformAgent.integration.slack.enabled=true"
      --set-file "platformAgent.credentials.data.SLACK_BOT_TOKEN=${SLACK_LANE_DIR}/${SLACK_LANE_BOT_TOKEN_SECRET}"
      --set-file "platformAgent.credentials.data.SLACK_APP_TOKEN=${SLACK_LANE_DIR}/${SLACK_LANE_APP_TOKEN_SECRET}"
      --set-string "platformAgent.integration.slack.homeChannel=${SLACK_LANE_CHANNEL}"
      --set-string "platformAgent.integration.slack.allowedUsers[0]=${SLACK_LANE_TEST_USER}"
      --set-string "operator.slackTestUsers[0]=${SLACK_LANE_TEST_USER}"
    )
    echo "Slack lane: Slack on through the eval app, home channel ${SLACK_LANE_CHANNEL}, test user ${SLACK_LANE_TEST_USER} allowed and listed in operator.slackTestUsers"
  fi
fi

# ─── 2a-ii. The billing export fixture ───────────────────────────────────────
# The install answers cost questions from the fleet stack's billing export
# fixture, on a project that already carries it. The reconcile plants the
# fixture and binds the job role in one apply, some hours after the merge that
# adds them, project by project; until it has reached the leased project the
# install is left without billingExport, so no query is sent that BigQuery
# would refuse. The binding is read, never made: the policy read is the
# runner's roles/viewer. A read that fails leaves the setting off and says so.
BILLING_EXPORT_HELM_ARGS=()
billing_export_role="projects/${PROJECT_ID}/roles/${BILLING_EXPORT_JOBS_ROLE_ID}"
billing_export_member="serviceAccount:${GSA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
if billing_export_bound="$(gcloud projects get-iam-policy "${PROJECT_ID}" \
  --flatten='bindings[].members' \
  --filter="bindings.role=${billing_export_role} AND bindings.members=${billing_export_member}" \
  --format='value(bindings.role)' 2>/dev/null)"; then
  if [ "${billing_export_bound}" = "${billing_export_role}" ]; then
    BILLING_EXPORT_HELM_ARGS=(
      --set-string "platformAgent.integration.billingExport.jobProject=${PROJECT_ID}"
      --set-string "platformAgent.integration.billingExport.location=${BILLING_EXPORT_FIXTURE_LOCATION}"
      --set-string "platformAgent.integration.billingExport.standardTable.table=${PROJECT_ID}.${BILLING_EXPORT_FIXTURE_VIEW}"
      --set-string "platformAgent.integration.billingExport.standardTable.viewSources[0]=${PROJECT_ID}.${BILLING_EXPORT_FIXTURE_ROWS}"
      --set-string "platformAgent.integration.billingExport.standardTable.partitionColumn=${BILLING_EXPORT_FIXTURE_PARTITION_COLUMN}"
      --set-string "platformAgent.integration.billingExport.maxBytesBilledPerQuery=${BILLING_EXPORT_MAX_BYTES_PER_QUERY}"
      --set-string "platformAgent.integration.billingExport.maxBytesBilledPerDay=${BILLING_EXPORT_MAX_BYTES_PER_DAY}"
    )
    echo "Billing export: ${billing_export_role} is bound on ${PROJECT_ID}; the install reads the fixture view ${BILLING_EXPORT_FIXTURE_VIEW}"
  else
    echo "Billing export: ${billing_export_role} is not bound on ${PROJECT_ID} (the fleet reconcile has not planted the fixture here); installing without billingExport"
  fi
else
  echo "Billing export: could not read ${PROJECT_ID}'s IAM policy; installing without billingExport"
fi

# ─── 2b. GitOps Repository for This Run ───────────────────────────────────────
# Every GitHub-writing eval scenario begins by reading the registered repositories
# out of the gitops-state ConfigMap — the fleet-audit streams do it in `audit_report.py
# start`, before anything else happens. The operator seeds that entry from
# spec.integration.github.gitRepo on the PlatformAgent CR; with the field unset
# no repository is registered, so a fleet audit runs with no forge and writes no ledger
# or pull request for those scenarios to grade.
#
# CI supplies the value and deliberately does NOT lean on the chart default.
# On the presubmit path everything this job deploys — chart, operator, agent —
# is built from the pull request, so a PR that blanks
# `platformAgent.integration.github.gitRepo` in values.yaml, or breaks the
# CR-to-ConfigMap seeding, is precisely the regression the eval should catch
# as a failed scenario. It can only catch it if the value the run is supposed to
# use arrives from outside the artefacts under test. The release-candidate path
# installs published images instead of built ones, which narrows what is under
# test without changing this argument: the chart still comes from the checkout,
# and supplying the value from outside is what keeps either artefact from
# choosing it. Note this is a *correctness* argument, not the containment
# boundary: what a run can actually write to is fixed by which repositories the
# GitHub App is installed on, which no PR can change. See
# docs/ci-pool-projects.md.
#
# One GitOps repo per leasable project, so two concurrent leases can never
# share a ledger issue or race on a remediation branch. Onboarding a further
# project (issue #637, Boskos leasing) is one line here, its row in
# gitlab_project_for_project() below, and the same pair in _EXPECTED_MAPPING in
# tests/test_ci_gitops_repo.py — no other edit in this file.
#
# A mapping here is a claim that the repo exists and that the project's
# minter App (its row of EVAL_MINTER_APPS_FILE) is installed on it. It is not self-verifying: with the line present and either
# of those missing, the deploy succeeds and every GitHub-writing scenario
# fails at `audit_report.py start` with a clone or token error instead of the
# named, actionable refusal below. Add the row when the repo and the
# installation are real, not when the project joins the Boskos pool — the two
# are separate events, and kube-agents-evals-3 is what happens when they are
# assumed to be one.
gitops_repo_for_project() {
  case "$1" in
    kube-agents-evals) echo "gke-agentic/kube-agents-evals-infra" ;;
    kube-agents-evals-2) echo "gke-agentic/kube-agents-evals-2-infra" ;;
    kube-agents-evals-3) echo "gke-agentic/kube-agents-evals-3-infra" ;;
    kube-agents-evals-4) echo "gke-agentic/kube-agents-evals-4-infra" ;;
    kube-agents-evals-5) echo "gke-agentic/kube-agents-evals-5-infra" ;;
    kube-agents-evals-6) echo "gke-agentic/kube-agents-evals-6-infra" ;;
    kube-agents-evals-7) echo "gke-agentic/kube-agents-evals-7-infra" ;;
    kube-agents-evals-8) echo "gke-agentic/kube-agents-evals-8-infra" ;;
    kube-agents-evals-9) echo "gke-agentic/kube-agents-evals-9-infra" ;;
    kube-agents-evals-10) echo "gke-agentic/kube-agents-evals-10-infra" ;;
    kube-agents-evals-11) echo "gke-agentic/kube-agents-evals-11-infra" ;;
    kube-agents-evals-12) echo "gke-agentic/kube-agents-evals-12-infra" ;;
    kube-agents-evals-13) echo "gke-agentic/kube-agents-evals-13-infra" ;;
    kube-agents-evals-14) echo "gke-agentic/kube-agents-evals-14-infra" ;;
    kube-agents-evals-15) echo "gke-agentic/kube-agents-evals-15-infra" ;;
    kube-agents-evals-16) echo "gke-agentic/kube-agents-evals-16-infra" ;;
    kube-agents-evals-17) echo "gke-agentic/kube-agents-evals-17-infra" ;;
    kube-agents-evals-18) echo "gke-agentic/kube-agents-evals-18-infra" ;;
    kube-agents-evals-19) echo "gke-agentic/kube-agents-evals-19-infra" ;;
    kube-agents-evals-20) echo "gke-agentic/kube-agents-evals-20-infra" ;;
    kube-agents-evals-21) echo "gke-agentic/kube-agents-evals-21-infra" ;;
    kube-agents-evals-22) echo "gke-agentic/kube-agents-evals-22-infra" ;;
    kube-agents-evals-23) echo "gke-agentic/kube-agents-evals-23-infra" ;;
    kube-agents-evals-24) echo "gke-agentic/kube-agents-evals-24-infra" ;;
    kube-agents-evals-25) echo "gke-agentic/kube-agents-evals-25-infra" ;;
    kube-agents-evals-26) echo "gke-agentic/kube-agents-evals-26-infra" ;;
    kube-agents-evals-27) echo "gke-agentic/kube-agents-evals-27-infra" ;;
    kube-agents-evals-28) echo "gke-agentic/kube-agents-evals-28-infra" ;;
    kube-agents-evals-29) echo "gke-agentic/kube-agents-evals-29-infra" ;;
    kube-agents-evals-30) echo "gke-agentic/kube-agents-evals-30-infra" ;;
    kube-agents-evals-31) echo "gke-agentic/kube-agents-evals-31-infra" ;;
    kube-agents-evals-32) echo "gke-agentic/kube-agents-evals-32-infra" ;;
    kube-agents-evals-33) echo "gke-agentic/kube-agents-evals-33-infra" ;;
    kube-agents-evals-34) echo "gke-agentic/kube-agents-evals-34-infra" ;;
    kube-agents-evals-35) echo "gke-agentic/kube-agents-evals-35-infra" ;;
    kube-agents-evals-36) echo "gke-agentic/kube-agents-evals-36-infra" ;;
    kube-agents-evals-37) echo "gke-agentic/kube-agents-evals-37-infra" ;;
    kube-agents-evals-38) echo "gke-agentic/kube-agents-evals-38-infra" ;;
    kube-agents-evals-39) echo "gke-agentic/kube-agents-evals-39-infra" ;;
    kube-agents-evals-40) echo "gke-agentic/kube-agents-evals-40-infra" ;;
    kube-agents-evals-41) echo "gke-agentic/kube-agents-evals-41-infra" ;;
    kube-agents-evals-42) echo "gke-agentic/kube-agents-evals-42-infra" ;;
    kube-agents-evals-43) echo "gke-agentic/kube-agents-evals-43-infra" ;;
    kube-agents-evals-44) echo "gke-agentic/kube-agents-evals-44-infra" ;;
    kube-agents-evals-45) echo "gke-agentic/kube-agents-evals-45-infra" ;;
    kube-agents-evals-46) echo "gke-agentic/kube-agents-evals-46-infra" ;;
    kube-agents-evals-47) echo "gke-agentic/kube-agents-evals-47-infra" ;;
    kube-agents-evals-48) echo "gke-agentic/kube-agents-evals-48-infra" ;;
    kube-agents-evals-49) echo "gke-agentic/kube-agents-evals-49-infra" ;;
    kube-agents-evals-50) echo "gke-agentic/kube-agents-evals-50-infra" ;;
    *) return 1 ;;
  esac
}

# The same table for the GitLab forge (EVAL_FORGE=gitlab, issue #2394): one
# private gitlab.com project per pool project, same name under the group
# gke-agentic. A row here claims the project exists and the bot account
# kube-agents-eval-bot is a Developer on it (docs/ci-pool-projects.md 5.6),
# and _EXPECTED_GITLAB_MAPPING in tests/test_ci_gitops_repo.py pins the pair.
gitlab_project_for_project() {
  case "$1" in
    kube-agents-evals) echo "gke-agentic/kube-agents-evals-infra" ;;
    kube-agents-evals-2) echo "gke-agentic/kube-agents-evals-2-infra" ;;
    kube-agents-evals-3) echo "gke-agentic/kube-agents-evals-3-infra" ;;
    kube-agents-evals-4) echo "gke-agentic/kube-agents-evals-4-infra" ;;
    kube-agents-evals-5) echo "gke-agentic/kube-agents-evals-5-infra" ;;
    kube-agents-evals-6) echo "gke-agentic/kube-agents-evals-6-infra" ;;
    kube-agents-evals-7) echo "gke-agentic/kube-agents-evals-7-infra" ;;
    kube-agents-evals-8) echo "gke-agentic/kube-agents-evals-8-infra" ;;
    kube-agents-evals-9) echo "gke-agentic/kube-agents-evals-9-infra" ;;
    kube-agents-evals-10) echo "gke-agentic/kube-agents-evals-10-infra" ;;
    kube-agents-evals-11) echo "gke-agentic/kube-agents-evals-11-infra" ;;
    kube-agents-evals-12) echo "gke-agentic/kube-agents-evals-12-infra" ;;
    kube-agents-evals-13) echo "gke-agentic/kube-agents-evals-13-infra" ;;
    kube-agents-evals-14) echo "gke-agentic/kube-agents-evals-14-infra" ;;
    kube-agents-evals-15) echo "gke-agentic/kube-agents-evals-15-infra" ;;
    kube-agents-evals-16) echo "gke-agentic/kube-agents-evals-16-infra" ;;
    kube-agents-evals-17) echo "gke-agentic/kube-agents-evals-17-infra" ;;
    kube-agents-evals-18) echo "gke-agentic/kube-agents-evals-18-infra" ;;
    kube-agents-evals-19) echo "gke-agentic/kube-agents-evals-19-infra" ;;
    kube-agents-evals-20) echo "gke-agentic/kube-agents-evals-20-infra" ;;
    kube-agents-evals-21) echo "gke-agentic/kube-agents-evals-21-infra" ;;
    kube-agents-evals-22) echo "gke-agentic/kube-agents-evals-22-infra" ;;
    kube-agents-evals-23) echo "gke-agentic/kube-agents-evals-23-infra" ;;
    kube-agents-evals-24) echo "gke-agentic/kube-agents-evals-24-infra" ;;
    kube-agents-evals-25) echo "gke-agentic/kube-agents-evals-25-infra" ;;
    kube-agents-evals-26) echo "gke-agentic/kube-agents-evals-26-infra" ;;
    kube-agents-evals-27) echo "gke-agentic/kube-agents-evals-27-infra" ;;
    kube-agents-evals-28) echo "gke-agentic/kube-agents-evals-28-infra" ;;
    kube-agents-evals-29) echo "gke-agentic/kube-agents-evals-29-infra" ;;
    kube-agents-evals-30) echo "gke-agentic/kube-agents-evals-30-infra" ;;
    kube-agents-evals-31) echo "gke-agentic/kube-agents-evals-31-infra" ;;
    kube-agents-evals-32) echo "gke-agentic/kube-agents-evals-32-infra" ;;
    kube-agents-evals-33) echo "gke-agentic/kube-agents-evals-33-infra" ;;
    kube-agents-evals-34) echo "gke-agentic/kube-agents-evals-34-infra" ;;
    kube-agents-evals-35) echo "gke-agentic/kube-agents-evals-35-infra" ;;
    kube-agents-evals-36) echo "gke-agentic/kube-agents-evals-36-infra" ;;
    kube-agents-evals-37) echo "gke-agentic/kube-agents-evals-37-infra" ;;
    kube-agents-evals-38) echo "gke-agentic/kube-agents-evals-38-infra" ;;
    kube-agents-evals-39) echo "gke-agentic/kube-agents-evals-39-infra" ;;
    kube-agents-evals-40) echo "gke-agentic/kube-agents-evals-40-infra" ;;
    kube-agents-evals-41) echo "gke-agentic/kube-agents-evals-41-infra" ;;
    kube-agents-evals-42) echo "gke-agentic/kube-agents-evals-42-infra" ;;
    kube-agents-evals-43) echo "gke-agentic/kube-agents-evals-43-infra" ;;
    kube-agents-evals-44) echo "gke-agentic/kube-agents-evals-44-infra" ;;
    kube-agents-evals-45) echo "gke-agentic/kube-agents-evals-45-infra" ;;
    kube-agents-evals-46) echo "gke-agentic/kube-agents-evals-46-infra" ;;
    kube-agents-evals-47) echo "gke-agentic/kube-agents-evals-47-infra" ;;
    kube-agents-evals-48) echo "gke-agentic/kube-agents-evals-48-infra" ;;
    kube-agents-evals-49) echo "gke-agentic/kube-agents-evals-49-infra" ;;
    kube-agents-evals-50) echo "gke-agentic/kube-agents-evals-50-infra" ;;
    *) return 1 ;;
  esac
}

# PULL_NUMBER and JOB_NAME are set by Prow and by nothing else, which is what
# separates a leased CI run from a laptop. The two get different treatment
# below, but neither gets a silent default: an unmapped project stops the
# deploy rather than installing an agent that writes somewhere unintended or
# nowhere at all.
if [ -n "${PULL_NUMBER:-}" ] || [ -n "${JOB_NAME:-}" ]; then
  IS_PROW_RUN="true"
else
  IS_PROW_RUN="false"
fi

# The forge table (kube-agents#3682): one row per EVAL_FORGE value, giving the
# forge's kind (the provider the chart registers), its host, and whether it is
# self-managed (a private host with a private CA the run supplies). A lane is a
# row; a new forge is a new row, nothing else here changes. The self-managed
# hosts can be overridden for a developer's own instance. hack/ci-eval-pr.sh
# and hack/ci-forge.sh lift this function, as the first lifts the project
# tables, so the three scripts read one table; tests/test_ci_gitops_repo.py
# pins the rows.
EVAL_FORGE_DEFAULT_GHES_HOST="ghes.eval.internal"
EVAL_FORGE_DEFAULT_GITLAB_CE_HOST="gitlab.eval.internal"
forge_profile() { # <EVAL_FORGE> -> "<kind> <host> <yes|no: self-managed>"; 1 unknown forge, 2 bad host override
  local kind host var example
  case "$1" in
    github)    echo "github github.com no"; return 0 ;;
    gitlab)    echo "gitlab gitlab.com no"; return 0 ;;
    ghes)      kind=github; var=EVAL_GHES_HOST; example="${EVAL_FORGE_DEFAULT_GHES_HOST}"; host="${EVAL_GHES_HOST:-${example}}" ;;
    gitlab-ce) kind=gitlab; var=EVAL_GITLAB_CE_HOST; example="${EVAL_FORGE_DEFAULT_GITLAB_CE_HOST}"; host="${EVAL_GITLAB_CE_HOST:-${example}}" ;;
    *) return 1 ;;
  esac
  # A dotted bare hostname only: the row is split on whitespace, and the chart
  # takes a host without scheme, port or path (hack/ghes-proxy/README.md). The
  # two public hosts are not self-managed; the chart refuses them with a CA set.
  # The chart's finer rules (reserved domains, length) stay the chart's.
  if ! [[ "${host}" =~ ^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+$ ]]; then
    echo "ERROR: ${var}='${host}' is not a dotted bare hostname (no scheme, port, path or spaces); the forge table takes a name such as ${example}." >&2
    return 2
  fi
  case "$(printf '%s' "${host}" | tr '[:upper:]' '[:lower:]')" in
    github.com|www.github.com|ssh.github.com|gitlab.com|www.gitlab.com)
      echo "ERROR: ${var}='${host}' is a public forge, not a self-managed one; EVAL_FORGE=github or gitlab is that row." >&2
      return 2 ;;
  esac
  echo "${kind} ${host} yes"
}

# --- Which forge this run deploys against (EVAL_FORGE) ----------------------
# EVAL_FORGE picks the forge the eval run drives, a row of forge_profile above:
# github (default; the resolution below), gitlab (issue #2394), ghes (a GitHub
# Enterprise Server at a private host) or gitlab-ce (a self-managed GitLab at a
# private host), the last two kube-agents#3682. Under the gitlab kind the
# GitHub integration and its minter stay off, the PlatformAgent declares one
# GitLab forge whose credential is a Kubernetes Secret (step 5 fills it: from
# the pool's Secret Manager secret gitlab-agent-token in GITLAB_SECRETS_PROJECT
# on gitlab.com, from the run's own forge state directory on a self-managed
# instance), and the pool project's GitLab project is its gitops repository.
# Under ghes the GitHub path runs against the private host: the pool's App and
# repositories stay on github.com behind the proxy that serves that host. A
# self-managed forge needs the run's private CA in the state directory; the
# deploy writes it into the Secret the forge's caBundleRef names. Mapped and
# gated here, ahead of the GitHub resolution, so an unmapped project is refused
# naming this table.
EVAL_FORGE="${EVAL_FORGE:-github}"
# Where the lane step that stands the forge up (the forge VM, kube-agents#3683
# and #3684) leaves what this deploy and the eval need: ca.crt for a
# self-managed forge, agent-token and ledger-token for a per-run GitLab. A
# private directory of the job's pod, never under the artifacts, so none of it
# is uploaded.
EVAL_FORGE_STATE_DIR="${EVAL_FORGE_STATE_DIR:-/tmp/eval-forge}"
case "${EVAL_FORGE_STATE_DIR}" in
  /*) ;;
  *) echo "ERROR: EVAL_FORGE_STATE_DIR='${EVAL_FORGE_STATE_DIR}' must be an absolute path: the grader runs under bench/ and reads the CA by this path (kube-agents#3682)." >&2; exit 1 ;;
esac
FORGE_CA_FILE="${EVAL_FORGE_STATE_DIR}/ca.crt"
# The Secret the forge's caBundleRef names, per kind: the installer's names,
# so an install made by hand and one made here read the same way.
GITLAB_FORGE_CA_SECRET_NAME="gitlab-forge-ca"
GITHUB_FORGE_CA_SECRET_NAME="github-forge-ca"
FORGE_CA_SECRET_KEY="ca.crt"
# On a per-run GitLab there is no table to map: the lane step seeds the group
# and the project the pool's gitlab.com layout has, `gke-agentic/<PROJECT_ID>-infra`,
# which is also what hack/ci_gitlab_forge.py's project guard accepts (GROUP,
# PROJECT_SUFFIX there; scripts/test_ci_gitlab_forge.py pins the pair equal).
GITLAB_FORGE_GROUP="gke-agentic"
GITLAB_FORGE_PROJECT_SUFFIX="-infra"
# The Secret the forge's credentialsRef names, and the key the token sits
# under. The key is this deploy's choice: the operator reads only the Secret's
# name today, and the GitLab provider, when it lands, fixes the key it reads.
# This is the one place to change it.
GITLAB_FORGE_SECRET_NAME="gitlab-forge-token"
GITLAB_FORGE_SECRET_KEY="token"
GITLAB_AGENT_SM_SECRET="gitlab-agent-token"
# One token pair serves the whole pool, kept where the runner identities
# live rather than copied into every leased project: GitLab has no minting,
# so the pair is rotated by a human with overlap, and one home keeps that
# the same size however many projects the pool has (docs/ci-pool-projects.md 5.6).
GITLAB_SECRETS_PROJECT="kube-agents-prow"
EVAL_FORGE_PROFILE_RC=0
EVAL_FORGE_PROFILE="$(forge_profile "${EVAL_FORGE}")" || EVAL_FORGE_PROFILE_RC=$?
if [ "${EVAL_FORGE_PROFILE_RC}" -ne 0 ]; then
  # 2 is a host override that is not a bare hostname; forge_profile said so itself.
  [ "${EVAL_FORGE_PROFILE_RC}" -eq 2 ] || echo "ERROR: EVAL_FORGE='${EVAL_FORGE}' is not a forge this deploy knows; use github (default), gitlab, ghes or gitlab-ce (forge_profile in hack/ci-deploy.sh)." >&2
  exit 1
fi
read -r EVAL_FORGE_KIND EVAL_FORGE_HOST EVAL_FORGE_SELF_MANAGED <<<"${EVAL_FORGE_PROFILE}"
if [ "${EVAL_FORGE_SELF_MANAGED}" = "yes" ]; then
  if [ ! -s "${FORGE_CA_FILE}" ]; then
    echo "ERROR: EVAL_FORGE=${EVAL_FORGE} is a self-managed forge at ${EVAL_FORGE_HOST}, but ${FORGE_CA_FILE} (its private CA) is missing or empty." >&2
    echo "       The lane step that stands the forge up writes it to EVAL_FORGE_STATE_DIR (kube-agents#3682); not deploying against a host the broker could not trust." >&2
    exit 1
  fi
  # A CA, not any certificate: the grader verifies strictly, so a leaf or a
  # CA without CA:TRUE fails after the build. hack/ghes-proxy/make-certs.sh sets it.
  if ! grep -q 'CA:TRUE' <<<"$(openssl x509 -noout -text -in "${FORGE_CA_FILE}" 2>/dev/null)"; then
    echo "ERROR: ${FORGE_CA_FILE} is not a CA certificate (it does not parse, or its basicConstraints lack CA:TRUE); make it with hack/ghes-proxy/make-certs.sh (kube-agents#3682)." >&2
    exit 1
  fi
elif [ -s "${FORGE_CA_FILE}" ]; then
  echo "ERROR: ${FORGE_CA_FILE} exists but EVAL_FORGE=${EVAL_FORGE} is ${EVAL_FORGE_HOST}, a public forge that takes no private CA; remove it or pick the self-managed forge it belongs to." >&2
  exit 1
fi
# The GitLab host the values below name: the table's, public or self-managed.
GITLAB_FORGE_HOST="${EVAL_FORGE_HOST}"
case "${EVAL_FORGE_KIND}" in
  github) ;;
  gitlab)
    if [ "${EVAL_FORGE_SELF_MANAGED}" = "yes" ]; then
      GITLAB_PROJECT="${GITLAB_FORGE_GROUP}/${PROJECT_ID}${GITLAB_FORGE_PROJECT_SUFFIX}"
    elif ! GITLAB_PROJECT="$(gitlab_project_for_project "${PROJECT_ID}")"; then
      echo "ERROR: EVAL_FORGE=${EVAL_FORGE} but no GitLab project is mapped for PROJECT_ID=${PROJECT_ID}." >&2
      echo "       Add it to gitlab_project_for_project() in hack/ci-deploy.sh once the project" >&2
      echo "       exists and the bot is a Developer on it (docs/ci-pool-projects.md 5.6)." >&2
      exit 1
    fi
    # The gate: the chart refuses a provider it does not register, but only at
    # helm time, after the image build. Two hand-mirrored lists say which
    # providers it registers, the CRD's enum and $registered in _helpers.tpl;
    # read both now and fail in seconds unless both name gitlab.
    PLATFORM_AGENT_CRD="${SCRIPT_DIR}/../charts/kube-agents/crds/kubeagents.x-k8s.io_platformagents.yaml"
    CHART_HELPERS="${SCRIPT_DIR}/../charts/kube-agents/templates/_helpers.tpl"
    if ! grep -Eq '^[[:space:]]+- gitlab$' "${PLATFORM_AGENT_CRD}" \
      || ! grep -Eq 'registered := list .*"gitlab"' "${CHART_HELPERS}"; then
      echo "ERROR: EVAL_FORGE=${EVAL_FORGE}, but the chart in this checkout does not register provider" >&2
      echo "       gitlab (${PLATFORM_AGENT_CRD#"${SCRIPT_DIR}/../"} and ${CHART_HELPERS#"${SCRIPT_DIR}/../"}" >&2
      echo "       both have to list it). The GitLab provider is the operator half of" >&2
      echo "       gke-labs/kube-agents#1154; this deploy waits for it (#2394)." >&2
      exit 1
    fi
    ;;
esac

# The override exists for developers, and only for them. Under Boskos the
# project is leased per run, so a value pinned in the job environment would
# eventually point one project's run at another project's GitOps repo — the
# one failure mode worth refusing outright.
if [ "${IS_PROW_RUN}" = "true" ] && [ -n "${EVAL_GITOPS_REPO:-}" ]; then
  echo "ERROR: EVAL_GITOPS_REPO is set in a Prow run (PROJECT_ID=${PROJECT_ID})." >&2
  echo "       The GitOps repo must follow the leased project, so CI resolves it from" >&2
  echo "       gitops_repo_for_project() in hack/ci-deploy.sh. Unset EVAL_GITOPS_REPO," >&2
  echo "       and map the project there if it is missing." >&2
  exit 1
fi

if [ -n "${EVAL_GITOPS_REPO:-}" ]; then
  GITOPS_REPO="${EVAL_GITOPS_REPO}"
  echo "GitOps repo: ${GITOPS_REPO} (from EVAL_GITOPS_REPO)"
elif GITOPS_REPO="$(gitops_repo_for_project "${PROJECT_ID}")"; then
  echo "GitOps repo: ${GITOPS_REPO} (mapped from PROJECT_ID=${PROJECT_ID})"
elif [ "${EVAL_FORGE_KIND}" = "gitlab" ]; then
  # The GitHub repository is not read under the gitlab kind (the GitLab
  # project is the gitops repository and the alias is set empty below), so a
  # project with no GitHub row, a per-run GitLab on an unmapped project, is
  # not a refusal here.
  GITOPS_REPO=""
  echo "GitOps repo: none on GitHub (EVAL_FORGE=${EVAL_FORGE}; the GitLab project ${GITLAB_PROJECT} is the gitops repository)"
elif [ "${IS_PROW_RUN}" = "true" ]; then
  echo "ERROR: no GitOps repo is mapped for PROJECT_ID=${PROJECT_ID}." >&2
  echo "       Every project in the kube-agents-evals-project Boskos pool needs its own" >&2
  echo "       private GitOps repo; deploying without one would leave the fleet-audit and" >&2
  echo "       rca-remediation-pr scenarios failing at step 0 for a reason no log explains." >&2
  echo "       Add the project to gitops_repo_for_project() in hack/ci-deploy.sh and follow" >&2
  echo "       docs/ci-pool-projects.md before registering it" >&2
  echo "       in the pool." >&2
  exit 1
else
  echo "ERROR: no GitOps repo is mapped for PROJECT_ID=${PROJECT_ID}, and this is not a" >&2
  echo "       Prow run. A local deploy has no lease, so it has to say where it writes:" >&2
  echo "         EVAL_GITOPS_REPO=owner/repo  — your own throwaway GitOps repo" >&2
  echo "         EVAL_GITOPS_REPO=none        — deploy with the GitHub integration off" >&2
  echo "                                        (managed_repos stays empty, and" >&2
  echo "                                        every GitHub-writing scenario will fail)" >&2
  exit 1
fi

# "none" is the explicit opt-out, and the only route to an empty gitRepo. An
# empty string here makes the chart omit spec.integration.github entirely.
if [ "${GITOPS_REPO}" = "none" ]; then
  echo "GitHub integration: disabled for this deploy (EVAL_GITOPS_REPO=none)"
  GITOPS_REPO=""
elif [ -z "${GITOPS_REPO}" ] && [ "${EVAL_FORGE_KIND}" = "gitlab" ]; then
  : # resolved above: no GitHub repository under the gitlab kind
elif ! grep -Eq '^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$' <<<"${GITOPS_REPO}"; then
  echo "ERROR: GitOps repo '${GITOPS_REPO}' is not in owner/repo form." >&2
  echo "       The minty rule ConfigMap is keyed on the org and repo separately, so the" >&2
  echo "       shorthand is what CI passes — not a URL." >&2
  exit 1
fi

# The in-cluster half of the token path. gitRepo alone only tells the agent
# where to clone; github-token-minter is what turns the platform GSA's OIDC
# identity into a repo-scoped GitHub App token (agents/platform/scripts/
# github_token_refresh.py has no other source, and strips any inherited
# GITHUB_TOKEN).
#
# Off unless EVAL_GITHUB_APP_ID is set, because the minter cannot come up until
# a human has done the two things terraform cannot: install the GitHub App on
# this project's GitOps repo, and import the App's private key into the
# project's KMS signing key. Until then the pod fails its readiness probe, and
# since the minter Deployment is part of this release, `helm --wait` below
# would fail every PR. Setting EVAL_GITHUB_APP_ID is therefore the switch that
# says "the manual half is done for this project" — and if it is not, the
# deploy failing loudly is the right outcome.
#
# The pool's Apps are kube-agents-evals-token-minter, id 4675512, and its
# numbered copies (EVAL_MINTER_APPS_FILE), each installed on its projects'
# *-infra repos above and nothing else (the first also keeps a moved
# project's until no checkout older than its row can deploy it). EVAL_GITHUB_APP_ID is the
# same in every project's job environment; what is per-project is the KMS key its PEM
# was imported into. That installation list -- not this
# script, and not the minty rule the chart renders -- is what bounds where a
# run can write, because a presubmit deploys the pull request's own chart and
# could otherwise rewrite either of them.
#
# githubMinter.allowedServiceAccount is left at its default, which derives
# kubeagents-platform-gsa@<harness.projectId> — exactly the GSA_NAME/PROJECT_ID
# pair this deploy annotates the agent KSA with, so the rule is keyed on this
# project's platform GSA and no other's.
#
# Which App: the pool's repositories can be spread over copies of the App, one
# per row of EVAL_MINTER_APPS_FILE, MINTER_APP_SHARD_SIZE projects per row in
# number order, so that concurrent runs on different rows draw on different hourly
# budgets. A mapped pool project is deployed as its row's App with its row's
# key version; EVAL_GITHUB_APP_ID stays the switch. A repository named by
# EVAL_GITOPS_REPO (a laptop run against another App) keeps
# EVAL_GITHUB_APP_ID and the chart's key version.

# Prints "<App id> <KMS key version>" for the minter App whose installation
# holds <project id>'s repository: (number - 1) / MINTER_APP_SHARD_SIZE, the
# bare kube-agents-evals being number 1. One row serves the whole pool. With
# more rows, a project past the last gets the first row's with a warning:
# that installation keeps every repository until a row's are moved off it.
# Returns 1 when the file names no App.
minter_app_for_project() { # <project id>
  local -a apps=() fields=()
  local line ordinal=1 shard
  while IFS= read -r line; do
    line="${line%%#*}"
    [[ "${line}" =~ [^[:space:]] ]] && apps+=("${line}")
  done < "${SCRIPT_DIR}/${EVAL_MINTER_APPS_FILE}"
  if [ "${#apps[@]}" -eq 0 ]; then
    echo "ERROR: ${EVAL_MINTER_APPS_FILE} names no token-minter App; the minter has nothing to sign as." >&2
    return 1
  fi
  if [[ "$1" =~ -([0-9]+)$ ]]; then ordinal="${BASH_REMATCH[1]}"; fi
  shard=$(( (10#${ordinal} - 1) / MINTER_APP_SHARD_SIZE ))
  if [ "${#apps[@]}" -eq 1 ]; then
    shard=0
  elif [ "${shard}" -ge "${#apps[@]}" ]; then
    echo "WARNING: GitHub token minter: ${1} is on minter App $((shard + 1)) (${MINTER_APP_SHARD_SIZE} projects per App, in number order) and ${EVAL_MINTER_APPS_FILE} has ${#apps[@]} row(s); deploying as minter App 1, whose installation must still hold the repository. Register App $((shard + 1)) and append its row (docs/ci-pool-projects.md 5.2)." >&2
    shard=0
  fi
  read -r -a fields <<< "${apps[${shard}]}"
  echo "${fields[0]} ${fields[2]}"
}

if [ "${EVAL_FORGE_KIND}" = "gitlab" ]; then
  GITHUB_MINTER_ARGS=(--set "githubMinter.enabled=false")
  echo "GitHub token minter: off (EVAL_FORGE=${EVAL_FORGE})"
elif [ -n "${GITOPS_REPO}" ] && [ -n "${EVAL_GITHUB_APP_ID:-}" ]; then
  MINTER_APP_ID="${EVAL_GITHUB_APP_ID}"
  MINTER_KEY_VERSION=""
  if [ -z "${EVAL_GITOPS_REPO:-}" ]; then
    MINTER_APP_ROW="$(minter_app_for_project "${PROJECT_ID}")" || exit 1
    read -r MINTER_APP_ID MINTER_KEY_VERSION <<< "${MINTER_APP_ROW}"
  fi
  GITHUB_MINTER_ARGS=(
    --set "githubMinter.enabled=true"
    --set-string "githubMinter.org=${GITOPS_REPO%%/*}"
    --set-string "githubMinter.repo=${GITOPS_REPO##*/}"
    --set-string "githubMinter.appId=${MINTER_APP_ID}"
  )
  if [ -n "${MINTER_KEY_VERSION}" ]; then
    GITHUB_MINTER_ARGS+=(--set-string "githubMinter.kms.keyVersion=${MINTER_KEY_VERSION}")
  fi
  echo "GitHub token minter: enabled for ${GITOPS_REPO} (app ${MINTER_APP_ID}, key version ${MINTER_KEY_VERSION:-as the chart pins})"
else
  GITHUB_MINTER_ARGS=(--set "githubMinter.enabled=false")
  echo "GitHub token minter: disabled (EVAL_GITHUB_APP_ID unset) — the agent can read" \
    "managed_repos but cannot mint a token, so GitHub-writing scenarios will fail."
fi

# The values the chart receives for the forge: forges[] + repositories[] for
# the gitlab kind and for a GitHub forge at a self-managed host (the deprecated
# github.gitRepo alias has no host and always means github.com), the alias for
# github.com (the chart refuses both at once, so the alias is set empty beside
# the lists). A self-managed forge also names the CA Secret step 5 writes; the
# chart hands it to the credential broker, and on a GitHub forge to the token
# minter, which it points at https://<host>/api/v3.
case "${EVAL_FORGE_KIND}:${EVAL_FORGE_SELF_MANAGED}" in
  gitlab:*)
    GITOPS_REPO=""
    GITHUB_MINTER_ARGS=(--set "githubMinter.enabled=false")
    FORGE_ARGS=(
      --set-string "platformAgent.integration.github.gitRepo="
      --set-string "platformAgent.integration.forges[0].name=gitlab"
      --set-string "platformAgent.integration.forges[0].provider=gitlab"
      --set-string "platformAgent.integration.forges[0].host=${GITLAB_FORGE_HOST}"
      --set-string "platformAgent.integration.forges[0].namespace=${GITLAB_PROJECT%%/*}"
      --set-string "platformAgent.integration.forges[0].credentialsRef.name=${GITLAB_FORGE_SECRET_NAME}"
      --set-string "platformAgent.integration.repositories[0].forge=gitlab"
      --set-string "platformAgent.integration.repositories[0].repository=https://${GITLAB_FORGE_HOST}/${GITLAB_PROJECT}"
      --set-string "platformAgent.integration.repositories[0].role=gitops"
    )
    if [ "${EVAL_FORGE_SELF_MANAGED}" = "yes" ]; then
      FORGE_ARGS+=(
        --set-string "platformAgent.integration.forges[0].caBundleRef.name=${GITLAB_FORGE_CA_SECRET_NAME}"
        --set-string "platformAgent.integration.forges[0].caBundleRef.key=${FORGE_CA_SECRET_KEY}"
      )
    fi
    echo "Forge: ${EVAL_FORGE} — ${GITLAB_FORGE_HOST}/${GITLAB_PROJECT} (mapped from PROJECT_ID=${PROJECT_ID}); GitHub integration and minter off"
    ;;
  github:yes)
    if [ -z "${GITOPS_REPO}" ]; then
      echo "ERROR: EVAL_FORGE=${EVAL_FORGE} declares the GitHub forge at ${EVAL_FORGE_HOST} for the pool's repository, and none resolved (EVAL_GITOPS_REPO=none is not an option on this forge)." >&2
      exit 1
    fi
    FORGE_ARGS=(
      --set-string "platformAgent.integration.github.gitRepo="
      --set-string "platformAgent.integration.forges[0].name=github"
      --set-string "platformAgent.integration.forges[0].provider=github"
      --set-string "platformAgent.integration.forges[0].host=${EVAL_FORGE_HOST}"
      --set-string "platformAgent.integration.forges[0].namespace=${GITOPS_REPO%%/*}"
      --set-string "platformAgent.integration.forges[0].caBundleRef.name=${GITHUB_FORGE_CA_SECRET_NAME}"
      --set-string "platformAgent.integration.forges[0].caBundleRef.key=${FORGE_CA_SECRET_KEY}"
      --set-string "platformAgent.integration.repositories[0].forge=github"
      --set-string "platformAgent.integration.repositories[0].repository=https://${EVAL_FORGE_HOST}/${GITOPS_REPO}"
      --set-string "platformAgent.integration.repositories[0].role=gitops"
    )
    echo "Forge: ${EVAL_FORGE} — the GitHub forge at ${EVAL_FORGE_HOST}, repository ${GITOPS_REPO} (the pool's github.com repository behind that host); the minter follows the forge's host and CA"
    ;;
  *)
    FORGE_ARGS=(--set-string "platformAgent.integration.github.gitRepo=${GITOPS_REPO}")
    ;;
esac

# ─── 2b-ii. The bridge's concurrency and the session cap ──────────────────────
# The bridge sidecar's concurrency is the matrix's fan-out, read from the same
# job environment hack/ci-eval-pr.sh reads it from (the constants block says
# how it is sized). Checked here, at second zero: every input is known now,
# and step 5, where the operator renders it into the bridge, is forty minutes
# and a leased project later (step 4 hands it to the operator as
# A2A_BRIDGE_CONCURRENCY).
# Digits only, and at most four of them, before the numeric compare: bash's
# `test` skips surrounding whitespace and the bridge's strconv.Atoi does not,
# so " 4" would pass here and start the bridge at its default of 2 with a
# warning nobody reads; and `test` cannot parse a digit string past int64 at
# all, which would let it through the same way. Five digits or more can never
# be within the queue's capacity, whatever they are.
MODE_NEXT_BRIDGE_CONCURRENCY="${EVAL_TASK_PARALLELISM:-${EVAL_TASK_PARALLELISM_DEFAULT}}"
case "${MODE_NEXT_BRIDGE_CONCURRENCY}" in
'' | *[!0-9]* | ?????*) MODE_NEXT_BRIDGE_CONCURRENCY_OK="false" ;;
*) MODE_NEXT_BRIDGE_CONCURRENCY_OK="true" ;;
esac
if [ "${MODE_NEXT_BRIDGE_CONCURRENCY_OK}" != "true" ] || [ "${MODE_NEXT_BRIDGE_CONCURRENCY}" -lt 1 ] || [ "${MODE_NEXT_BRIDGE_CONCURRENCY}" -gt "${BRIDGE_QUEUE_CAPACITY}" ]; then
  echo "ERROR: EVAL_TASK_PARALLELISM='${MODE_NEXT_BRIDGE_CONCURRENCY}' is not a concurrency the bridge can be given (an integer 1..${BRIDGE_QUEUE_CAPACITY})." >&2
  exit 1
fi
# --- Which front door this run deploys (EVAL_FRONT_DOOR, #6539) -------------
# platform (the default) sends a plain conversation to the platform agent, as
# every install does today. session sets spec.harness.tuning.defaultRoute to
# session, so each new conversation gets a session pod of its own: the route
# the sessions-by-default flip (#2371) makes the default. The inject door every
# matrix goes through takes the install's route, so the cases run unchanged
# and a platform run and a session run of the same cases compare the two front
# doors (scripts/eval_front_door_ab.py). EVAL_FRONT_DOOR_SESSIONS picks how a
# session run sizes its session cap: fair (the default) gives it one session
# per parallel conversation plus FRONT_DOOR_SESSION_HEADROOM, so the cap's
# eviction (the gateway evicts the longest-idle pod at the cap, or refuses;
# with the session-cap queue (#6882), a turn waits in line instead, for up to
# five minutes, before the refusal) doesn't land on a multi-turn case between
# its turns; shipped leaves the cap at the install default, what a customer
# install gets, and an eviction, a wait or a refusal there is a finding about
# that default.
EVAL_FRONT_DOOR="${EVAL_FRONT_DOOR:-platform}"
EVAL_FRONT_DOOR_SESSIONS="${EVAL_FRONT_DOOR_SESSIONS:-fair}"
case "${EVAL_FRONT_DOOR}" in
platform | session) ;;
*)
  echo "ERROR: EVAL_FRONT_DOOR='${EVAL_FRONT_DOOR}' is not a front door this deploy knows; use platform (default) or session." >&2
  exit 1
  ;;
esac
case "${EVAL_FRONT_DOOR_SESSIONS}" in
fair | shipped) ;;
*)
  echo "ERROR: EVAL_FRONT_DOOR_SESSIONS='${EVAL_FRONT_DOOR_SESSIONS}' is not a sizing this deploy knows; use fair (default) or shipped." >&2
  exit 1
  ;;
esac

# The maxSessions the install is given, so that the provision's budget, which
# counts the rendered bridge's workers from the first render, fits the
# floor: the largest value with maxSessions * A2A_SESSION_CONSUMERS +
# A2A_RESERVE_FIXED + A2A_RESERVE_PER_WORKER * workers <= A2A_TASKS_FLOOR,
# and at least 1 (the API's minimum; on the platform front door the eval
# spawns no session pods, so the number is capacity nobody draws on; a session
# run sizes its own cap below). At the presubmit's 4 workers that is
# 6, at 6 it is 2. At 8 or more the floor cannot hold even the reserve: the
# clamp gives 1 and the one provision creates TASKS at the budget, wider
# than the floor. Nothing re-renders the budget afterwards, so nothing is
# refused.
MODE_NEXT_MAX_SESSIONS=$(((A2A_TASKS_FLOOR - A2A_RESERVE_FIXED - A2A_RESERVE_PER_WORKER * MODE_NEXT_BRIDGE_CONCURRENCY) / A2A_SESSION_CONSUMERS))
if [ "${MODE_NEXT_MAX_SESSIONS}" -lt 1 ]; then
  MODE_NEXT_MAX_SESSIONS=1
fi
# On the session route the eval does spawn session pods, one per parallel
# conversation, and each costs A2A_SESSION_CONSUMERS + A2A_SESSION_REPLAY_ASKS.
# A fair run's cap takes the budget past the floor (at the presubmit's 4
# workers: (4+2)*7 + 20 + 6*4 = 86), so the one provision creates TASKS at the
# budget, and nothing re-renders it. That holds on a fresh bus: a TASKS a failed
# teardown left behind (the NATS claims are retained) keeps its old width, and
# the provision refuses the wider budget, the risk the 8-worker nightlies
# already carry. A shipped run sets no cap (MODE_NEXT_MAX_SESSIONS empty): the
# install default applies.
MODE_NEXT_SESSION_CONSUMERS="${A2A_SESSION_CONSUMERS}"
FRONT_DOOR_HELM_SETS=()
if [ "${EVAL_FRONT_DOOR}" = "session" ]; then
  MODE_NEXT_SESSION_CONSUMERS=$((A2A_SESSION_CONSUMERS + A2A_SESSION_REPLAY_ASKS))
  FRONT_DOOR_HELM_SETS=(--set-string "platformAgent.harness.tuning.defaultRoute=session")
  if [ "${EVAL_FRONT_DOOR_SESSIONS}" = "fair" ]; then
    MODE_NEXT_MAX_SESSIONS=$((MODE_NEXT_BRIDGE_CONCURRENCY + FRONT_DOOR_SESSION_HEADROOM))
  else
    MODE_NEXT_MAX_SESSIONS=""
  fi
fi
MAX_SESSIONS_HELM_SETS=()
if [ -n "${MODE_NEXT_MAX_SESSIONS}" ]; then
  MAX_SESSIONS_HELM_SETS=(--set "${MAX_SESSIONS_HELM_VALUE}=${MODE_NEXT_MAX_SESSIONS}")
fi

# ─── 2d. The seeded fleet's read-only credential ──────────────────────────────
# The gate hack/ci-eval-pr.sh applies before it writes the fleet kubeconfigs,
# run here first: everything from here on is the 20-30 minutes of build and
# deploy ahead of it, and a project whose reader cannot be impersonated should
# fail in seconds instead. Failing here usually also keeps the run inside the
# dashboard's setup-death bound -- a zero-task FAILURE under five minutes of
# whole job, scripts/eval_dashboard/classify.py -- so the health bot counts it
# as infrastructure and points at the leased project; a run that waited longer
# than that for its Boskos lease reads as a deploy break instead. A laptop
# fails the same gate for a different reason -- roles/owner cannot impersonate
# the reader -- and the gate's own message tells the two apart, naming the
# pool repair to a job and FLEET_ALLOW_RUNNER_CREDENTIAL=1 (which leaves the
# reader unset and passes on the developer's own credential) to a developer;
# this caller adds no repair of its own. Like EVAL_GITOPS_REPO above, that
# opt-in is for developers only: set in a Prow job's environment it would
# quietly restore the write-credential fallback this gate replaces, so a
# leased run refuses it.
# shellcheck source=hack/fleet-kubeconfigs.sh
source "${SCRIPT_DIR}/fleet-kubeconfigs.sh"
preflight_fleet_reader() {
  _fleet_refuse_opt_in_under_prow || exit 1
  FLEET_READONLY_SA="$(_fleet_reader_for_run "${PROJECT_ID}")"
  _fleet_require_readonly_credential "${FLEET_READONLY_SA}" "${PROJECT_ID}" || {
    echo "FATAL: stopping before the build: the seeded fleet cannot be read as its reader, and it is not graded with the runner's write credential." >&2
    exit 1
  }
}
preflight_fleet_reader

# The GitLab forge's credential, read once now for the same reason: the
# token is hand-provisioned (docs/ci-pool-projects.md 5.6), and a runner
# without the accessor grant, or a secret that is gone, should fail here,
# not after the image build. The value is discarded; step 5 reads it again
# into the Kubernetes Secret.
# A per-run GitLab (gitlab-ce) has no pool secret: the lane step that stood
# the instance up left the agent token in the forge state directory.
GITLAB_FORGE_AGENT_TOKEN_FILE="${EVAL_FORGE_STATE_DIR}/agent-token"
# Both functions below stand alone (the tests lift each by name): the source
# switch is inline. On a self-managed instance the token is the file the lane
# step left; on gitlab.com it is the pool's Secret Manager secret. The value is
# newline-stripped either way (one stored with a trailing newline would
# otherwise reach GitLab as part of the token).
preflight_gitlab_forge_secret() {
  if [ "${EVAL_FORGE_SELF_MANAGED:-no}" = "yes" ]; then
    if [ ! -s "${GITLAB_FORGE_AGENT_TOKEN_FILE:-}" ]; then
      echo "FATAL: stopping before the build: ${GITLAB_FORGE_AGENT_TOKEN_FILE:-the per-run agent token file} (the per-run GitLab agent token) is missing or empty; the lane step that stands the instance up writes it (kube-agents#3683)." >&2
      exit 1
    fi
    echo "GitLab forge credential: ${GITLAB_FORGE_AGENT_TOKEN_FILE} readable"
    return 0
  fi
  if ! gcloud secrets versions access latest --secret="${GITLAB_AGENT_SM_SECRET}" --project="${GITLAB_SECRETS_PROJECT}" >/dev/null; then
    echo "FATAL: stopping before the build: Secret Manager ${GITLAB_SECRETS_PROJECT}/${GITLAB_AGENT_SM_SECRET} cannot be read as this runner (docs/ci-pool-projects.md 5.6: the secret and the runner's secretAccessor grant are hand steps)." >&2
    exit 1
  fi
  echo "GitLab forge credential: ${GITLAB_SECRETS_PROJECT}/${GITLAB_AGENT_SM_SECRET} readable"
}
if [ "${EVAL_FORGE_KIND}" = "gitlab" ]; then
  preflight_gitlab_forge_secret
fi

# ─── 2c. Image Build Worker ───────────────────────────────────────────────────
# Where the image builds run. Either a private worker pool or a sized machine
# on the default pool -- never both, because a pool declares its own machine
# and rejects being told a different one.
#
# Opt into a pool by exporting CLOUD_BUILD_WORKER_POOL as a full resource name:
# projects/PROJECT/locations/REGION/workerPools/POOL. Unset by default, which
# is the CI path. The region is read back out of that name because
# `gcloud builds submit` otherwise falls back to the `global` region, which
# cannot reach a regional pool.
if [ -n "${CLOUD_BUILD_WORKER_POOL:-}" ]; then
  case "$CLOUD_BUILD_WORKER_POOL" in
    projects/*/locations/*/workerPools/*) ;;
    *)
      echo "ERROR: CLOUD_BUILD_WORKER_POOL must be a full resource name: projects/PROJECT/locations/REGION/workerPools/POOL"
      exit 1
      ;;
  esac
  # On its own as well: `builds describe` and `builds log` in section 4 need
  # the same region, and only the submit takes the pool.
  BUILD_REGION_ARGS=(--region="$(echo "$CLOUD_BUILD_WORKER_POOL" | cut -d'/' -f4)")
  BUILD_WORKER_ARGS=(
    --worker-pool="$CLOUD_BUILD_WORKER_POOL"
    "${BUILD_REGION_ARGS[@]}"
  )
else
  BUILD_REGION_ARGS=()
  # The default pool's unspecified machine is two vCPUs, which is most of why
  # the image builds are the single largest phase of this job. The build also
  # runs the operator step alongside the agent build (see
  # deploy/docker/cloudbuild-ci.yaml), and that is only real overlap on a
  # worker with cores to spare rather than two contending for the same pair.
  BUILD_WORKER_ARGS=(--machine-type=e2-highcpu-8)
fi

# Heal a poisoned release record with no deployed revision (#1172, #2382).
# Called before initial deployment (step 5a) and before retrying on transient
# 5xx errors (step 5c).
heal_poisoned_release_record() {
  local reason="${1:-a previous run left this pool project poisoned (#1172)}"
  local action="${2:-installing}"
  local history_json="" history_err="" history_rc=0

  for ((probe_try=1; probe_try<=HELM_HISTORY_PROBE_ATTEMPTS; probe_try++)); do
    local probe_tmp
    probe_tmp="$(mktemp)"
    if history_json="$(helm history "${HELM_RELEASE_NAME}" -n "${NAMESPACE}" -o json 2>"${probe_tmp}")"; then
      history_rc=0
      rm -f "${probe_tmp}"
      break
    else
      history_rc=$?
      history_err="$(cat "${probe_tmp}")"
      rm -f "${probe_tmp}"
      # If the release simply does not exist ("release: not found"),
      # there is no release to heal; break immediately without retrying.
      if grep -Eq "${HELM_RELEASE_NOT_FOUND_RE}" <<<"${history_err}"; then
        break
      fi
      # If the probe failed with any other error (API-server 5xx, cluster unreachable,
      # connection reset, TLS timeout, auth failure), wait and re-probe
      # rather than prematurely treating it as "absent release" (#2382).
      if [ "${probe_try}" -lt "${HELM_HISTORY_PROBE_ATTEMPTS}" ]; then
        echo "WARNING: helm history probe attempt ${probe_try} failed (${history_err}), re-probing in ${HELM_HISTORY_PROBE_RETRY_DELAY_SECONDS}s..."
        sleep "${HELM_HISTORY_PROBE_RETRY_DELAY_SECONDS}"
      fi
    fi
  done

  if [ "${history_rc}" -ne 0 ]; then
    # If the release does not exist ("release: not found"),
    # there is no release record to heal.
    if grep -Eq "${HELM_RELEASE_NOT_FOUND_RE}" <<<"${history_err}"; then
      return 0
    fi
    # If probe failed with an error other than "release: not found" and re-probes were exhausted:
    # On in-loop retry (§5c), fail loudly under set -e so the run does not
    # silently skip healing and fail attempt 2 on "has no deployed releases" (#2382).
    # At lease time (§5a), degrade to the pre-fix behaviour: warn and skip
    # the heal so a transient control-plane blip seconds after creation does not
    # abort the run before chart deployment and its retry loop can run.
    if [ "${action}" = "retrying" ]; then
      echo "ERROR: helm history probe failed: ${history_err}" >&2
      return "${history_rc}"
    fi
    echo "WARNING: helm history probe failed after ${HELM_HISTORY_PROBE_ATTEMPTS} attempts (${history_err}); skipping lease-time release record heal and proceeding to deploy."
    return 0
  fi

  if ! grep -Eq "${HELM_DEPLOYED_STATUS_RE}" <<<"${history_json}"; then
    echo "WARNING: the ${HELM_RELEASE_NAME} release record exists with no deployed revision —"
    echo "         ${reason}. Clearing the"
    echo "         record before ${action}."
    # When retrying (§5c), the failed attempt may have already started the
    # operator and added the PlatformAgent finalizer. Delete the CR first and
    # wait for the operator to clear its finalizer before uninstalling (#2382).
    # Without this, Helm deletes the operator and RBAC first, leaving the CR
    # stranded on its finalizer and breaking subsequent install attempts.
    # Timeout matches charts/kube-agents/values.yaml cleanupHook.timeout (120s).
    # If the deletion times out or fails, stop under set -e so we do not issue
    # a --no-hooks uninstall that strands the CR in Terminating.
    if [ "${action}" = "retrying" ]; then
      kubectl delete platformagent "${PLATFORM_AGENT_CR_NAME}" -n "${NAMESPACE}" \
        --ignore-not-found --wait --timeout="${PLATFORM_AGENT_CR_DELETE_TIMEOUT}"
    fi

    # --no-hooks: at lease time (§5a), a leftover release from a failed prior
    # run never started the operator, so running pre-delete hooks would hang.
    # On retry (§5c), the CR was verified deleted above, so the hook is redundant.
    # If even the uninstall cannot clear it, drop the release-record Secrets
    # directly — with no deployed revision the record is all that blocks the
    # install. Both failing leaves the record in place, so let set -e stop
    # the run here, before the upgrade fails less legibly. No --wait and no
    # hooks means Helm's uninstall timeout would bound nothing, so none is
    # passed.
    helm uninstall "${HELM_RELEASE_NAME}" -n "${NAMESPACE}" --no-hooks \
      || kubectl delete secret -n "${NAMESPACE}" -l "${HELM_RELEASE_SECRET_SELECTOR}" --ignore-not-found
    echo "✓ Cleared the poisoned ${HELM_RELEASE_NAME} release record"
  fi
}

START_TIME=$SECONDS
echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Deploying ${DEPLOY_SOURCE} to Namespace: ${NAMESPACE} ==="

# ─── 3. Cluster Auth ──────────────────────────────────────────────────────────
STEP_START=$SECONDS
echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Authenticating to GKE Cluster ==="
get_cluster_credentials "$CLUSTER_NAME" "$REGION" "$PROJECT_ID"
echo "✓ Cluster authentication finished in $((SECONDS - STEP_START))s"

# ─── 4. Build Container Images ────────────────────────────────────────────────
# The A2A stack's references. On the pull
# request's path they are this build's (the `a2a` and `a2a-bridge` steps
# below build them into AR_REPO); on the release-candidate path they are the
# candidate's published images, under the same names in RC_REGISTRY_PREFIX
# (section 2a) at its commit, beside the operator image that path installs.
# The references go to the operator through operator.extraEnv
# in step 5: the operator reads its A2A image overrides from its own
# environment; without them it would derive the same five A2A references
# from its own image and the bridge's from the agent's (on either path the
# same repository and tag), so the overrides are belt and braces that keep the
# deploy's inputs explicit and byte-pinned by the tests. The same
# value list arms the gateway's inject door, which the operator likewise
# reads from its own environment and never from the CR (a2aInjectBackendEnvVar
# says why): without it there is no Service for the eval's transport to
# reach. The bridge's reference goes to the operator the same way, with its
# concurrency: the operator renders the bridge sidecar into the agent pod
# and reads both from its environment. Its executor is left to
# the bridge's default (BRIDGE_EXECUTOR_EXPECTED).
if [ -n "${RC_COMMIT_SHA:-}" ]; then
  A2A_IMAGE_PREFIX="${RC_REGISTRY_PREFIX}"
else
  A2A_IMAGE_PREFIX="${AR_REPO}"
fi
A2A_GATEWAY_URI="${A2A_IMAGE_PREFIX}/${A2A_GATEWAY_IMAGE_NAME}:${TAG}"
A2A_CALLOUT_URI="${A2A_IMAGE_PREFIX}/${A2A_CALLOUT_IMAGE_NAME}:${TAG}"
A2A_WORKER_URI="${A2A_IMAGE_PREFIX}/${A2A_WORKER_IMAGE_NAME}:${TAG}"
A2A_VERIFIER_URI="${A2A_IMAGE_PREFIX}/${A2A_VERIFIER_IMAGE_NAME}:${TAG}"
A2A_TOOLS_URI="${A2A_IMAGE_PREFIX}/${A2A_TOOLS_IMAGE_NAME}:${TAG}"
A2A_TEAMS_INBOUND_URI="${A2A_IMAGE_PREFIX}/${A2A_TEAMS_INBOUND_IMAGE_NAME}:${TAG}"
A2A_BRIDGE_URI="${A2A_IMAGE_PREFIX}/${A2A_BRIDGE_IMAGE_NAME}:${TAG}"
A2A_DISPATCHER_URI="${A2A_IMAGE_PREFIX}/${A2A_DISPATCHER_IMAGE_NAME}:${TAG}"
PERSONA_CLUSTER_URI="${A2A_IMAGE_PREFIX}/${PERSONA_CLUSTER_IMAGE_NAME}:${TAG}"
PERSONA_TSE_URI="${A2A_IMAGE_PREFIX}/${PERSONA_TSE_IMAGE_NAME}:${TAG}"
PERSONA_FLEET_AUDIT_URI="${A2A_IMAGE_PREFIX}/${PERSONA_FLEET_AUDIT_IMAGE_NAME}:${TAG}"
PERSONA_HELPERS_URI="${A2A_IMAGE_PREFIX}/${PERSONA_HELPERS_IMAGE_NAME}:${TAG}"
PERSONA_HELPERS_CLUSTER_URI="${A2A_IMAGE_PREFIX}/${PERSONA_HELPERS_CLUSTER_IMAGE_NAME}:${TAG}"
PERSONA_PROJECT_PLANNER_URI="${A2A_IMAGE_PREFIX}/${PERSONA_PROJECT_PLANNER_IMAGE_NAME}:${TAG}"
A2A_OPERATOR_ENV_ARGS=(
  --set-string "operator.extraEnv[0].name=${A2A_GATEWAY_IMAGE_ENV_VAR}"
  --set-string "operator.extraEnv[0].value=${A2A_GATEWAY_URI}"
  --set-string "operator.extraEnv[1].name=${A2A_CALLOUT_IMAGE_ENV_VAR}"
  --set-string "operator.extraEnv[1].value=${A2A_CALLOUT_URI}"
  --set-string "operator.extraEnv[2].name=${A2A_WORKER_IMAGE_ENV_VAR}"
  --set-string "operator.extraEnv[2].value=${A2A_WORKER_URI}"
  # The verifier is on the request path: unoverridden it stays on a
  # private dev registry a leased eval project cannot pull, the Deployment
  # never comes up, and every executor refuses every task -- an eval that
  # reads as a broken product rather than a missing override.
  --set-string "operator.extraEnv[3].name=${A2A_VERIFIER_IMAGE_ENV_VAR}"
  --set-string "operator.extraEnv[3].value=${A2A_VERIFIER_URI}"
  # The tools image the MCP server (on by default) and the opt-in curator run
  # from, from this build: unoverridden, the operator derives it from the
  # operator's registry and tag, which on this lane is a CI tag ghcr never has.
  --set-string "operator.extraEnv[4].name=${A2A_TOOLS_IMAGE_ENV_VAR}"
  --set-string "operator.extraEnv[4].value=${A2A_TOOLS_URI}"
  --set-string "operator.extraEnv[5].name=${A2A_INJECT_BACKEND_ENV_VAR}"
  --set-string "operator.extraEnv[5].value=${A2A_INJECT_BACKEND_ON}"
  # The rendered bridge: its image and the concurrency section 2b admitted
  # (the TASKS budget reads the same value). No executor: the lane runs
  # the bridge's default, api.
  --set-string "operator.extraEnv[6].name=${A2A_BRIDGE_IMAGE_ENV_VAR}"
  --set-string "operator.extraEnv[6].value=${A2A_BRIDGE_URI}"
  --set-string "operator.extraEnv[7].name=${A2A_BRIDGE_CONCURRENCY_ENV_VAR}"
  --set-string "operator.extraEnv[7].value=${MODE_NEXT_BRIDGE_CONCURRENCY}"
  --set-string "operator.extraEnv[8].name=${A2A_CARD_STOP_ENV_VAR}"
  --set-string "operator.extraEnv[8].value=${A2A_CARD_STOP_ON}"
  # The gateway's election (k8s-operator platformagent_a2a_gateway_lease.go):
  # on by default, and set here so the lane doesn't depend on the default.
  --set-string "operator.extraEnv[9].name=${A2A_GATEWAY_ELECTION_ENV_VAR}"
  --set-string "operator.extraEnv[9].value=${A2A_GATEWAY_ELECTION_ON}"
  # The AgentProfile dispatcher runs by default, so the lane runs it too,
  # from this build: unoverridden, the operator derives its image from the
  # operator's registry, as it would the verifier's.
  --set-string "operator.extraEnv[10].name=${A2A_DISPATCHER_IMAGE_ENV_VAR}"
  --set-string "operator.extraEnv[10].value=${A2A_DISPATCHER_URI}"
  # The profiles' images. Unset, the chart takes each from ghcr at the agent
  # image's tag, which on this lane is a CI tag ghcr never has, and the
  # profile's worker never pulls. The cluster, tse and project-planner
  # profiles run this build's personas and worker. The project planner is on
  # in every eval install (the helm install below) for its record-proposal
  # and plan cases (#8281, #9515); it renders no schedule of its own.
  --set-string "profiles.cluster.persona.image.repository=${A2A_IMAGE_PREFIX}/${PERSONA_CLUSTER_IMAGE_NAME}"
  --set-string "profiles.cluster.persona.image.tag=${TAG}"
  --set-string "profiles.cluster.harness.image.repository=${A2A_IMAGE_PREFIX}/${A2A_WORKER_IMAGE_NAME}"
  --set-string "profiles.cluster.harness.image.tag=${TAG}"
  --set-string "profiles.tse.persona.image.repository=${A2A_IMAGE_PREFIX}/${PERSONA_TSE_IMAGE_NAME}"
  --set-string "profiles.tse.persona.image.tag=${TAG}"
  --set-string "profiles.tse.harness.image.repository=${A2A_IMAGE_PREFIX}/${A2A_WORKER_IMAGE_NAME}"
  --set-string "profiles.tse.harness.image.tag=${TAG}"
  --set-string "profiles.fleetAudit.persona.image.repository=${A2A_IMAGE_PREFIX}/${PERSONA_FLEET_AUDIT_IMAGE_NAME}"
  --set-string "profiles.fleetAudit.persona.image.tag=${TAG}"
  --set-string "profiles.fleetAudit.harness.image.repository=${A2A_IMAGE_PREFIX}/${A2A_WORKER_IMAGE_NAME}"
  --set-string "profiles.fleetAudit.harness.image.tag=${TAG}"
  --set-string "profiles.helpers.persona.image.repository=${A2A_IMAGE_PREFIX}/${PERSONA_HELPERS_IMAGE_NAME}"
  --set-string "profiles.helpers.persona.image.tag=${TAG}"
  --set-string "profiles.helpers.harness.image.repository=${A2A_IMAGE_PREFIX}/${A2A_WORKER_IMAGE_NAME}"
  --set-string "profiles.helpers.harness.image.tag=${TAG}"
  --set-string "profiles.helpersCluster.persona.image.repository=${A2A_IMAGE_PREFIX}/${PERSONA_HELPERS_CLUSTER_IMAGE_NAME}"
  --set-string "profiles.helpersCluster.persona.image.tag=${TAG}"
  --set-string "profiles.helpersCluster.harness.image.repository=${A2A_IMAGE_PREFIX}/${A2A_WORKER_IMAGE_NAME}"
  --set-string "profiles.helpersCluster.harness.image.tag=${TAG}"
  --set-string "profiles.projectPlanner.persona.image.repository=${A2A_IMAGE_PREFIX}/${PERSONA_PROJECT_PLANNER_IMAGE_NAME}"
  --set-string "profiles.projectPlanner.persona.image.tag=${TAG}"
  --set-string "profiles.projectPlanner.harness.image.repository=${A2A_IMAGE_PREFIX}/${A2A_WORKER_IMAGE_NAME}"
  --set-string "profiles.projectPlanner.harness.image.tag=${TAG}"
  # The A2A door, for the card-wait stopped ask (above).
  --set-string "operator.extraEnv[11].name=${A2A_AGENT_DOOR_ENV_VAR}"
  --set-string "operator.extraEnv[11].value=${A2A_AGENT_DOOR_ON}"
  # The bus's debug logging, for #5708 (above).
  --set-string "operator.extraEnv[12].name=${A2A_NATS_DEBUG_ENV_VAR}"
  --set-string "operator.extraEnv[12].value=${A2A_NATS_DEBUG_ON}"
  # The Teams inbound receiver's image, from this build, so an eval that
  # enables spec.integration.teams.inbound pulls the candidate (#1034).
  --set-string "operator.extraEnv[13].name=${A2A_TEAMS_INBOUND_IMAGE_ENV_VAR}"
  --set-string "operator.extraEnv[13].value=${A2A_TEAMS_INBOUND_URI}"
)

# The fleet-audit lane (#7832): EVAL_FLEET_AUDIT_LANE, which hack/ci-env.sh
# turns on for the nightly's main-c shard and hack/ci-eval-pr.sh reads too,
# adds hack/eval/fleet-audit-lane-cases.txt, the scheduled-audit canaries, to
# that shard. They need the fleet-audit profile, the AgentSchedule reconciler
# (A2A_AGENT_SCHEDULES; the chart turns it on, and this sets it outright) and
# `unattended` on the cluster profile's card, since a scheduled run's
# children are offered only profiles that list it and run at read. The
# canaries' built-in schedules (compliance-audit-canary,
# obtainability-audit-canary and ai-security-audit-canary daily, and
# fleet-consistency-drift-canary, upgrade-retrospective-canary and
# security-patch-orchestrator-canary weekly,
# all rendered with the fleet-audit profile) are suspended: their crons would otherwise fire real runs in the
# middle of the shard, and a case fires one by run-now, which runs a
# suspended schedule. So is onboarding-canary, which has no cron (it is
# run-now-only) but whose first-boot run-now the operator sets on a new
# session-route install (EVAL_FRONT_DOOR=session); the override stops only
# that, and its case still fires it by run-now. This is a CI opt-in for this
# install, not a change to the chart's defaults.
EVAL_FLEET_AUDIT_LANE="${EVAL_FLEET_AUDIT_LANE:-false}"
FLEET_AUDIT_LANE_HELM_SETS=()
# DO NOT MERGE: twin-only. ci-env.sh exports EVAL_FLEET_AUDIT_LANE=false on a
# presubmit, so the install's switches read their own variable, always on here;
# the eval side (ci-eval-pr.sh) still reads the exported false.
TWIN_FLEET_AUDIT_LANE_DEPLOY="true"
case "${TWIN_FLEET_AUDIT_LANE_DEPLOY}" in
  false) ;;
  true)
    # The next free operator env index: the array above also carries the
    # profiles' image sets, so count its extraEnv names, which run from 0.
    fleet_audit_env_index=0
    for fleet_audit_arg in "${A2A_OPERATOR_ENV_ARGS[@]}"; do
      case "${fleet_audit_arg}" in
        operator.extraEnv\[*\].name=*) fleet_audit_env_index=$((fleet_audit_env_index + 1)) ;;
      esac
    done
    A2A_OPERATOR_ENV_ARGS+=(
      --set-string "operator.extraEnv[${fleet_audit_env_index}].name=A2A_AGENT_SCHEDULES"
      --set-string "operator.extraEnv[${fleet_audit_env_index}].value=true"
    )
    FLEET_AUDIT_LANE_HELM_SETS=(
      --set "profiles.fleetAudit.enabled=true"
      --set "profiles.cluster.allowedTiers={read,unattended}"
      --set-string "platformAgent.schedules.overrides[0].name=compliance-audit-canary"
      --set "platformAgent.schedules.overrides[0].suspend=true"
      --set-string "platformAgent.schedules.overrides[1].name=fleet-consistency-drift-canary"
      --set "platformAgent.schedules.overrides[1].suspend=true"
      --set-string "platformAgent.schedules.overrides[2].name=ai-security-audit-canary"
      --set "platformAgent.schedules.overrides[2].suspend=true"
      --set-string "platformAgent.schedules.overrides[3].name=upgrade-retrospective-canary"
      --set "platformAgent.schedules.overrides[3].suspend=true"
      --set-string "platformAgent.schedules.overrides[4].name=obtainability-audit-canary"
      --set "platformAgent.schedules.overrides[4].suspend=true"
      --set-string "platformAgent.schedules.overrides[5].name=onboarding-canary"
      --set "platformAgent.schedules.overrides[5].suspend=true"
      --set-string "platformAgent.schedules.overrides[6].name=security-patch-orchestrator-canary"
      --set "platformAgent.schedules.overrides[6].suspend=true"
    )
    echo "EVAL_FLEET_AUDIT_LANE=true: the install turns on the fleet-audit profile, A2A_AGENT_SCHEDULES (operator env ${fleet_audit_env_index}) and the cluster profile's unattended tier, and suspends the compliance-audit, obtainability-audit, drift, ai-security-audit, upgrade-retrospective and security-patch canaries' crons and the onboarding canary's first-boot run (a case fires one by run-now)"
    ;;
  *)
    echo "ERROR: EVAL_FLEET_AUDIT_LANE must be 'true' or 'false', got '${EVAL_FLEET_AUDIT_LANE}'." >&2
    exit 1
    ;;
esac

# Skipped whole on the release-candidate path: the candidate's images are what
# is being evaluated, and a rebuild from the same source is a different artefact
# — different base-image digests, different build timestamps, and a different
# _KUBE_AGENTS_VERSION baked in as the remote-MCP User-Agent. An eval that graded
# a rebuild would not be grading the thing the release ships.
if [ -n "${RC_COMMIT_SHA:-}" ]; then
  echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Skipping image builds: installing published images at ${RC_COMMIT_SHA:0:7} ==="
  echo "the A2A gateway, auth callout, worker, verifier, dispatcher and tools images, the cluster, tse, fleet-audit, helpers, helpers-cluster and project-planner personas and the Hermes bridge sidecar are the candidate's published ones, from ${A2A_IMAGE_PREFIX}"
else
  STEP_START=$SECONDS
  echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Building Container Images (platform, credential-proxy, sandbox, operator) ==="
  # One build, not four. The platform and credential-proxy images share the
  # Dockerfile's builder stages, so building them as consecutive steps on one
  # worker lets the second reuse those instead of rebuilding them on a cold
  # daemon; the sandbox and operator builds run alongside them. See the header of cloudbuild-ci.yaml,
  # and #635.
  # Set REQUIRE_CACHE=true in the job environment to fail the build on a cache
  # miss instead of cold-building. Default false so a broken cache source cannot
  # block the PR that fixes it.
  export CACHE_IMAGE="${CACHE_IMAGE:-us-docker.pkg.dev/kube-agents-prow/kube-agents/platform-agent:latest}"
  # The postsubmit's mode=max cache manifests; CACHE_IMAGE stays the fallback.
  export BUILDCACHE_IMAGE="${BUILDCACHE_IMAGE:-us-docker.pkg.dev/kube-agents-prow/kube-agents/platform-agent:buildcache}"
  export PROXY_BUILDCACHE_IMAGE="${PROXY_BUILDCACHE_IMAGE:-us-docker.pkg.dev/kube-agents-prow/kube-agents/credential-proxy:buildcache}"
  # The same build also produces the first-party A2A images and the Hermes
  # bridge sidecar, in its `a2a` and `a2a-bridge` steps, at the references
  # named at the top of this step (with the substitutions absent those steps
  # are no-ops, so a build without them is the one above).
  # The two AgentPlugin images. This branch is the pull-request path (the
  # release-candidate path installs the candidate's published ones, section
  # 2a, and skipped this section above), so they are always built here.
  PLUGIN_IMAGE_SUBSTITUTIONS=",_PUBSUB_PLATFORM_URI=${AR_REPO}/${PLUGIN_IMAGE_PUBSUB_PLATFORM}:${TAG},_STOCKOUT_INVESTIGATOR_URI=${AR_REPO}/${PLUGIN_IMAGE_STOCKOUT_INVESTIGATOR}:${TAG}"
  # The web console, built on every lane for the same reason: the deploy
  # installs it on every lane, at the reference section 2a gave the chart.
  WEB_CONSOLE_BUILD_SUBSTITUTIONS=",_WEB_CONSOLE_URI=${AR_REPO}/${WEB_CONSOLE_IMAGE_NAME}:${TAG}"
  # The GitHub token minter, built on every lane: a lane with a GitOps
  # repository installs it, at the reference section 2a gave the chart.
  GITHUB_TOKEN_MINTER_BUILD_SUBSTITUTIONS=",_GITHUB_TOKEN_MINTER_URI=${AR_REPO}/${GITHUB_TOKEN_MINTER_IMAGE_NAME}:${TAG}"
  A2A_BUILD_SUBSTITUTIONS=",_A2A_GATEWAY_URI=${A2A_GATEWAY_URI},_A2A_CALLOUT_URI=${A2A_CALLOUT_URI},_A2A_WORKER_URI=${A2A_WORKER_URI},_A2A_VERIFIER_URI=${A2A_VERIFIER_URI},_A2A_TOOLS_URI=${A2A_TOOLS_URI},_A2A_TEAMS_INBOUND_URI=${A2A_TEAMS_INBOUND_URI},_A2A_BRIDGE_URI=${A2A_BRIDGE_URI},_A2A_DISPATCHER_URI=${A2A_DISPATCHER_URI},_PERSONA_CLUSTER_URI=${PERSONA_CLUSTER_URI},_PERSONA_TSE_URI=${PERSONA_TSE_URI},_PERSONA_FLEET_AUDIT_URI=${PERSONA_FLEET_AUDIT_URI},_PERSONA_HELPERS_URI=${PERSONA_HELPERS_URI},_PERSONA_HELPERS_CLUSTER_URI=${PERSONA_HELPERS_CLUSTER_URI},_PERSONA_PROJECT_PLANNER_URI=${PERSONA_PROJECT_PLANNER_URI}"
  echo "also building the A2A gateway, auth callout, worker, verifier, dispatcher, tools and Teams inbound receiver images, the cluster, tse, fleet-audit, helpers, helpers-cluster and project-planner personas and the Hermes bridge sidecar"
  REPLAY_SHADOW_BUILD_SUBSTITUTIONS=""
  if [ -n "${REPLAY_SHADOW_PROXY_URI:-}" ]; then
    REPLAY_SHADOW_BUILD_SUBSTITUTIONS=",_REPLAY_SHADOW_PROXY_URI=${REPLAY_SHADOW_PROXY_URI}${REPLAY_SHADOW_CONTEXT_SUBSTITUTION}"
    echo "Shadow replay proxy: also building its image"
  fi
  # Submitted asynchronously and polled, never streamed (#3129). Without
  # --async, `gcloud builds submit` tails the build log from storage and
  # returns when the tail ends; a tail that stalls after the build has
  # finished never ends, and the harness gave it six hours. The id and the
  # Console URL go out before the first poll, so a run killed while polling
  # still names its build. Each call runs under its own deadline where
  # `timeout` exists (the Prow image; not every developer machine).
  with_deadline() { # <seconds> <command...>
    local seconds="$1"
    shift
    if command -v timeout >/dev/null 2>&1; then
      timeout --foreground "${seconds}" "$@"
    else
      "$@"
    fi
  }
  # A retry gets its own BUILD_WAIT_CAP_SECONDS: the cap bounds one build
  # (cloudbuild-ci.yaml's timeout plus queueing), and a shared one could cut off
  # a healthy resubmit of a build that failed late. The job's own timeout still
  # bounds them all (see BUILD_RATE_LIMIT_MAX_RESUBMITS for the worst case).
  CLOUD_BUILD_FLIGHTCONTROL_RESUBMITS=0
  CLOUD_BUILD_RATE_LIMIT_RESUBMITS=0
  while :; do
    CLOUD_BUILD_ID=""
    CLOUD_BUILD_LOG_URL=""
    CLOUD_BUILD_SUBMIT_OUT="$(with_deadline "${BUILD_SUBMIT_TIMEOUT_SECONDS}" gcloud builds submit --async --config="deploy/docker/cloudbuild-ci.yaml" \
      --substitutions="_PLATFORM_URI=${AR_REPO}/platform-agent:${TAG},_PROXY_URI=${AR_REPO}/credential-proxy:${TAG},_SANDBOX_URI=${AR_REPO}/agent-sandbox:${TAG},_OPERATOR_URI=${AR_REPO}/kube-agents-operator:${TAG},_KUBE_PROXY_URI=${AR_REPO}/kube-proxy:${TAG}${PLUGIN_IMAGE_SUBSTITUTIONS}${WEB_CONSOLE_BUILD_SUBSTITUTIONS}${GITHUB_TOKEN_MINTER_BUILD_SUBSTITUTIONS},_CACHE_IMAGE=${CACHE_IMAGE},_BUILDCACHE_IMAGE=${BUILDCACHE_IMAGE},_PROXY_BUILDCACHE_IMAGE=${PROXY_BUILDCACHE_IMAGE},_HERMES_AGENT_TAG=${HERMES_AGENT_TAG},_KUBE_AGENTS_VERSION=${TAG},_REQUIRE_CACHE=${REQUIRE_CACHE:-false}${A2A_BUILD_SUBSTITUTIONS}${REPLAY_SHADOW_BUILD_SUBSTITUTIONS}" \
      --project="${PROJECT_ID}" "${BUILD_WORKER_ARGS[@]}" --quiet --format="value(id,logUrl)" .)" || {
      echo "ERROR: gcloud builds submit exited $? before returning a build id (deadline ${BUILD_SUBMIT_TIMEOUT_SECONDS}s)" >&2
      exit 1
    }
    IFS=$'\t' read -r CLOUD_BUILD_ID CLOUD_BUILD_LOG_URL <<<"${CLOUD_BUILD_SUBMIT_OUT}"
    if ! [[ "${CLOUD_BUILD_ID}" =~ ${BUILD_ID_RE} ]]; then
      echo "ERROR: gcloud builds submit printed no build id: ${CLOUD_BUILD_SUBMIT_OUT}" >&2
      exit 1
    fi
    echo "Cloud Build ${CLOUD_BUILD_ID} submitted: ${CLOUD_BUILD_LOG_URL:-no log URL returned}"
    echo "Polling its status every ${BUILD_POLL_INTERVAL_SECONDS}s, for at most ${BUILD_WAIT_CAP_SECONDS}s"
    CLOUD_BUILD_DEADLINE=$((SECONDS + BUILD_WAIT_CAP_SECONDS))
    CLOUD_BUILD_STATUS=""
    CLOUD_BUILD_OUTCOME=""
    CLOUD_BUILD_DESCRIBE_ERR="$(mktemp)"
    CLOUD_BUILD_DESCRIBE_ERRORS=0
    while :; do
      if CLOUD_BUILD_STATUS="$(with_deadline "${BUILD_CALL_TIMEOUT_SECONDS}" gcloud builds describe "${CLOUD_BUILD_ID}" \
        --project="${PROJECT_ID}" ${BUILD_REGION_ARGS[@]+"${BUILD_REGION_ARGS[@]}"} --format="value(status)" 2>"${CLOUD_BUILD_DESCRIBE_ERR}")"; then
        CLOUD_BUILD_DESCRIBE_ERRORS=0
      else
        CLOUD_BUILD_DESCRIBE_RC=$?
        CLOUD_BUILD_DESCRIBE_ERRORS=$((CLOUD_BUILD_DESCRIBE_ERRORS + 1))
        echo "WARNING: gcloud builds describe ${CLOUD_BUILD_ID} exited ${CLOUD_BUILD_DESCRIBE_RC} ($(tr '\n' ' ' <"${CLOUD_BUILD_DESCRIBE_ERR}")); polling again (${CLOUD_BUILD_DESCRIBE_ERRORS}/${BUILD_DESCRIBE_MAX_CONSECUTIVE_ERRORS} in a row)"
        CLOUD_BUILD_STATUS=""
        if [ "${CLOUD_BUILD_DESCRIBE_ERRORS}" -ge "${BUILD_DESCRIBE_MAX_CONSECUTIVE_ERRORS}" ]; then
          CLOUD_BUILD_OUTCOME="could not be described ${CLOUD_BUILD_DESCRIBE_ERRORS} times in a row"
          break
        fi
      fi
      if [ "${CLOUD_BUILD_STATUS}" = "${BUILD_SUCCESS_STATUS}" ]; then
        CLOUD_BUILD_OUTCOME="${BUILD_SUCCESS_STATUS}"
        break
      fi
      case " ${BUILD_FAILED_STATUSES} " in
        *" ${CLOUD_BUILD_STATUS} "*)
          CLOUD_BUILD_OUTCOME="ended ${CLOUD_BUILD_STATUS}"
          break ;;
      esac
      if [ "${SECONDS}" -ge "${CLOUD_BUILD_DEADLINE}" ]; then
        CLOUD_BUILD_OUTCOME="did not reach a terminal state within the ${BUILD_WAIT_CAP_SECONDS}s cap (last status: ${CLOUD_BUILD_STATUS:-unknown})"
        break
      fi
      sleep "${BUILD_POLL_INTERVAL_SECONDS}"
    done
    rm -f "${CLOUD_BUILD_DESCRIBE_ERR}"
    if [ "${CLOUD_BUILD_OUTCOME}" != "${BUILD_SUCCESS_STATUS}" ]; then
      echo "ERROR: Cloud Build ${CLOUD_BUILD_ID} ${CLOUD_BUILD_OUTCOME}; its log follows (${CLOUD_BUILD_LOG_URL:-no log URL})" >&2
      # A build this loop gave up on (the cap, or describe failing) may still be
      # running; cancel it so it stops pushing into a project this run is about
      # to hand back. A build that ended on its own needs nothing.
      case "${CLOUD_BUILD_OUTCOME}" in
        ended\ *) ;;
        *) with_deadline "${BUILD_CALL_TIMEOUT_SECONDS}" gcloud builds cancel "${CLOUD_BUILD_ID}" \
             --project="${PROJECT_ID}" ${BUILD_REGION_ARGS[@]+"${BUILD_REGION_ARGS[@]}"} >/dev/null \
             || echo "WARNING: gcloud builds cancel ${CLOUD_BUILD_ID} exited $?; it runs until its own timeout" >&2 ;;
      esac
      # Kept as well as printed, for the flightcontrol and rate-limit checks below.
      CLOUD_BUILD_LOG="$(mktemp)"
      with_deadline "${BUILD_CALL_TIMEOUT_SECONDS}" gcloud builds log "${CLOUD_BUILD_ID}" \
        --project="${PROJECT_ID}" ${BUILD_REGION_ARGS[@]+"${BUILD_REGION_ARGS[@]}"} | tee "${CLOUD_BUILD_LOG}" \
        || echo "WARNING: gcloud builds log ${CLOUD_BUILD_ID} exited $?; read it at ${CLOUD_BUILD_LOG_URL:-the Cloud Build console}" >&2
      # Only a build that ended FAILURE is resubmitted. One the loop gave up on
      # (the cap, or describe failing) is not a flightcontrol flake or a rate
      # limit, and one that timed out, was cancelled or expired ended for
      # another reason even when the line is in its log.
      case "${CLOUD_BUILD_OUTCOME}" in
        "ended FAILURE")
          # The 429 is asked first: a log carrying both lines (a rate-limited pull
          # that BuildKit then reports as flightcontrol) gets the backoff, and a
          # spent budget on one line still leaves the other's to try.
          if [ "${CLOUD_BUILD_RATE_LIMIT_RESUBMITS}" -lt "${BUILD_RATE_LIMIT_MAX_RESUBMITS}" ] && grep -qE "${BUILD_RATE_LIMIT_PATTERN}" "${CLOUD_BUILD_LOG}"; then
            CLOUD_BUILD_RATE_LIMIT_RESUBMITS=$((CLOUD_BUILD_RATE_LIMIT_RESUBMITS + 1))
            echo "WARNING: Cloud Build ${CLOUD_BUILD_ID} died on a registry '${BUILD_RATE_LIMIT_ERROR}' (#7033) (resubmit ${CLOUD_BUILD_RATE_LIMIT_RESUBMITS} of ${BUILD_RATE_LIMIT_MAX_RESUBMITS}); submitting it again in ${BUILD_RATE_LIMIT_BACKOFF_SECONDS}s" >&2
            rm -f "${CLOUD_BUILD_LOG}"
            sleep "${BUILD_RATE_LIMIT_BACKOFF_SECONDS}"
            continue
          fi
          if [ "${CLOUD_BUILD_FLIGHTCONTROL_RESUBMITS}" -lt "${BUILD_FLIGHTCONTROL_MAX_RESUBMITS}" ] && grep -qE "${BUILD_FLIGHTCONTROL_PATTERN}" "${CLOUD_BUILD_LOG}"; then
            CLOUD_BUILD_FLIGHTCONTROL_RESUBMITS=$((CLOUD_BUILD_FLIGHTCONTROL_RESUBMITS + 1))
            flightcontrol_wait=$((BUILD_FLIGHTCONTROL_BACKOFF_SECONDS * CLOUD_BUILD_FLIGHTCONTROL_RESUBMITS))
            echo "WARNING: Cloud Build ${CLOUD_BUILD_ID} died on '${BUILD_FLIGHTCONTROL_ERROR}', a builder flake (#3911) (resubmit ${CLOUD_BUILD_FLIGHTCONTROL_RESUBMITS} of ${BUILD_FLIGHTCONTROL_MAX_RESUBMITS}); submitting it again in ${flightcontrol_wait}s" >&2
            rm -f "${CLOUD_BUILD_LOG}"
            sleep "${flightcontrol_wait}"
            continue
          fi
          if grep -qE "${BUILD_RATE_LIMIT_PATTERN}" "${CLOUD_BUILD_LOG}"; then
            echo "ERROR: Cloud Build ${CLOUD_BUILD_ID} died on a registry '${BUILD_RATE_LIMIT_ERROR}' again, after its ${BUILD_RATE_LIMIT_MAX_RESUBMITS} resubmits (#7033)" >&2
          fi
          if grep -qE "${BUILD_FLIGHTCONTROL_PATTERN}" "${CLOUD_BUILD_LOG}"; then
            echo "ERROR: Cloud Build ${CLOUD_BUILD_ID} died on '${BUILD_FLIGHTCONTROL_ERROR}' again, after its ${BUILD_FLIGHTCONTROL_MAX_RESUBMITS} resubmit(s) (#3911)" >&2
          fi ;;
      esac
      rm -f "${CLOUD_BUILD_LOG}"
      exit 1
    fi
    break
  done
  echo "✓ Container image builds finished in $((SECONDS - STEP_START))s"
fi

# ─── 5. Chart Deployment ──────────────────────────────────────────────────────
# One helm release carries the whole install — operator, credentials Secret,
# agent CR, and LiteLLM — so there is nothing to apply piecemeal or keep in order.
#
# The chart is `./charts/kube-agents`, out of the checkout, on both paths. On the
# release-candidate path that makes the checkout load-bearing: the images come
# from RC_COMMIT_SHA and the chart, CRDs and eval tasks come from whatever tree
# this runs in, so the caller has to have checked the tree out at that commit
# first or the run grades the candidate's images against another revision's
# everything-else. hack/resolve-rc-target.sh is where that contract is written
# down, and .github/workflows/deploy-environment.yml is the existing precedent
# for honouring it with a checkout step.
# Webhooks stay at the chart's default (off): a PR evaluation cluster carries
# no cert-manager, and admission-webhook coverage belongs to the operator's
# own test suite rather than this smoke pipeline.
#
# harness.experimental.shellSandbox.runtimeClassName is pinned empty rather than
# left at the chart's default, which is `gvisor`. CI pool clusters may have no
# `gvisor` RuntimeClass registered, in which case the operator parks the
# PlatformAgent on Degraded (RuntimeClassNotFound) and reconciles no workloads.
# What gVisor sandboxing does to the model-executing workloads is the release
# pipeline's to exercise, not a smoke test's.
STEP_START=$SECONDS
echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Deploying the kube-agents chart ==="

# ─── 5a. Heal a poisoned release record (#1172, #2382) ─────────────────────────
# A failed or killed prior run can leave the release record behind with no
# deployed revision: its teardown's `helm uninstall` failed, or the teardown
# was killed mid-uninstall — the cause no teardown-side fallback can cover.
# `helm upgrade --install` below then takes the upgrade path and dies with
# `UPGRADE FAILED: "kube-agents" has no deployed releases`, instantly
# failing whichever PR drew this pool project. Heal it here, at lease time
# or in the 5c retry loop, where causes of the no-deployed-revision state converge.
# (A release stuck `pending-upgrade` *above* a deployed revision is a different state —
# upgrade then fails on Helm's in-progress lock, but that run's own teardown
# uninstall clears it, so it burns one run rather than poisoning the pool.)
#
# The probe is `helm history -o json` because it reads the same store the
# failing code path reads: Helm's upgrade errors in Releases.Deployed()
# (pkg/action/upgrade.go) when no release-record Secret carries status
# "deployed", and `helm history` lists exactly those record Secrets with
# their statuses. "History succeeds but no revision is deployed" is
# therefore precisely the state upgrade rejects — including a latest-failed
# release with an older deployed revision, which upgrades fine and is left
# alone. One call (or bounded re-probes if the probe hits a transient control-plane error);
# a healthy or absent release costs the probe and nothing more.
heal_poisoned_release_record

API_SERVER_KEY="${API_SERVER_KEY:-$(openssl rand -hex 16)}"

# ─── 5b. The shell sandbox keypair ────────────────────────────────────────────
# The chart cannot generate this one — sprig emits PEM and has no encoder for
# authorized_keys form — so every install surface supplies it: `install.sh`
# through the Terraform composition's tls_private_key, `upgrade.sh` through
# backfill_sandbox_ssh_key, and this job here. Without it the chart renders no
# authorized-keys Secret and the sandbox never starts.
#
# --set-file rather than --set-string: the private half is a PEM, and Helm's
# --set parser reads its newlines and commas as syntax. Both halves go into
# credentials.data, which is where the chart's authorized-keys template reads
# the public one from and where the gateway's init container finds the private
# one.
SANDBOX_KEY_DIR="$(umask 077 && mktemp -d)"
ssh-keygen -q -t "${SANDBOX_SSH_KEY_TYPE}" -N '' -C "${SANDBOX_SSH_KEY_COMMENT}" \
  -f "${SANDBOX_KEY_DIR}/id_sandbox"

# ─── 5b-ii. The GitLab forge credential ──────────────────────────────────────
# EVAL_FORGE=gitlab only. The agent token is a personal access token of the
# bot account, one for the pool, kept in GITLAB_SECRETS_PROJECT's Secret
# Manager (docs/ci-pool-projects.md 5.6). It goes Secret Manager -> kubectl over a
# pipe: never a file and never an argument, so it is in no artifact and no
# `ps`. The Secret is applied, not created, so a re-deploy on the same
# cluster picks up a rotated token, and it carries the label hack/ci-teardown.sh
# sweeps by (its SWEEP_SELECTOR; the pair is pinned equal by the tests), so the
# token leaves the host cluster with the lease instead of outliving it.
GITLAB_FORGE_SECRET_LABEL="app.kubernetes.io/part-of=kube-agents"
materialize_gitlab_forge_secret() {
  local manifest source
  # Rendered first, applied second: in one pipe the apply would run on the
  # empty stream a failed read leaves, and only then would pipefail report it.
  # tr: a value stored with a trailing newline (echo into --data-file=-) would
  # otherwise reach GitLab as part of the token.
  if [ "${EVAL_FORGE_SELF_MANAGED:-no}" = "yes" ]; then
    source="${GITLAB_FORGE_AGENT_TOKEN_FILE}"
    manifest="$(tr -d '\r\n' <"${GITLAB_FORGE_AGENT_TOKEN_FILE}" \
      | kubectl create secret generic "${GITLAB_FORGE_SECRET_NAME}" -n "${NAMESPACE}" \
          --from-file="${GITLAB_FORGE_SECRET_KEY}=/dev/stdin" --dry-run=client -o yaml \
      | kubectl label --local -f - "${GITLAB_FORGE_SECRET_LABEL}" -o yaml)" || manifest=""
  else
    source="Secret Manager ${GITLAB_SECRETS_PROJECT}/${GITLAB_AGENT_SM_SECRET}"
    manifest="$(gcloud secrets versions access latest --secret="${GITLAB_AGENT_SM_SECRET}" --project="${GITLAB_SECRETS_PROJECT}" \
      | tr -d '\r\n' \
      | kubectl create secret generic "${GITLAB_FORGE_SECRET_NAME}" -n "${NAMESPACE}" \
          --from-file="${GITLAB_FORGE_SECRET_KEY}=/dev/stdin" --dry-run=client -o yaml \
      | kubectl label --local -f - "${GITLAB_FORGE_SECRET_LABEL}" -o yaml)" || manifest=""
  fi
  if [ -z "${manifest}" ]; then
    # The read itself passed the preflight in 2d, so the stage that failed is
    # as likely a kubectl one; each stage's own stderr is just above this line.
    echo "ERROR: could not render the GitLab forge Secret from ${source}; the failing stage (the read, tr, kubectl create, kubectl label) reported just above (docs/ci-pool-projects.md 5.6)." >&2
    return 1
  fi
  kubectl create namespace "${NAMESPACE}" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
  printf '%s\n' "${manifest}" | kubectl apply -f - >/dev/null
  echo "GitLab forge credential: Secret ${NAMESPACE}/${GITLAB_FORGE_SECRET_NAME} (key ${GITLAB_FORGE_SECRET_KEY}) from ${source}"
}
# The private CA of a self-managed forge, as the Secret the forge's caBundleRef
# names (the installer's name per kind), so the credential broker trusts the
# host, and the token minter too on a GitHub forge. Read from the file the lane
# step left; the file never reaches the artifacts.
materialize_forge_ca_secret() {
  local name manifest
  case "${EVAL_FORGE_KIND}" in
    gitlab) name="${GITLAB_FORGE_CA_SECRET_NAME}" ;;
    *) name="${GITHUB_FORGE_CA_SECRET_NAME}" ;;
  esac
  manifest="$(kubectl create secret generic "${name}" -n "${NAMESPACE}" \
        --from-file="${FORGE_CA_SECRET_KEY}=${FORGE_CA_FILE}" --dry-run=client -o yaml \
    | kubectl label --local -f - "${GITLAB_FORGE_SECRET_LABEL}" -o yaml)" || {
    echo "ERROR: could not render the forge CA Secret ${NAMESPACE}/${name} from ${FORGE_CA_FILE}; the failing stage reported just above (kube-agents#3682)." >&2
    return 1
  }
  kubectl create namespace "${NAMESPACE}" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
  printf '%s\n' "${manifest}" | kubectl apply -f - >/dev/null
  echo "Forge CA: Secret ${NAMESPACE}/${name} (key ${FORGE_CA_SECRET_KEY}) from ${FORGE_CA_FILE}, for ${EVAL_FORGE_HOST}"
}
if [ "${EVAL_FORGE_KIND}" = "gitlab" ]; then
  materialize_gitlab_forge_secret
fi
if [ "${EVAL_FORGE_SELF_MANAGED}" = "yes" ]; then
  materialize_forge_ca_secret
fi

# ─── 5b′. The chart's CRDs, before the chart ─────────────────────────────────
# Helm never touches crds/ on upgrade, and `helm upgrade --install` below takes
# the upgrade path whenever a release record survived the last teardown (5a
# keeps a deployed one, and hack/ci-teardown.sh keeps the CRDs with it). The
# chart then renders against whatever CRD that project last installed: a field
# the served CRD lacks is pruned from the CR on write, and the chart's own guard
# refuses to render credentialProxy.resources against a CRD that predates it,
# which is a render failure the retry loop below does not retry. The front
# doors apply the chart's CRDs server-side before every re-apply for exactly
# this (apply_crd_upgrades in scripts/installer/installer_common.sh); this
# deploy does the same. On a fresh project it installs the objects Helm would
# have installed, so it is idempotent there.
#
# Not over a CRD still Terminating, though. One is held by CRs whose
# finalizers no operator is left to clear, which the opening teardown
# releases (hack/ci-teardown.sh Step 3, #6458); one that reached this point
# outlived that too. The apply "succeeds" over it with a warning, and the
# install then dies downstream: the first CR create is refused (`create not
# allowed while custom resource definition is terminating`), or the operator
# loops on `no matches for kind` and the rollout never comes (#3764). Refused
# here instead, naming the CRDs, as the infrastructure failure it is: nothing
# about the change under test is implied. A probe that cannot read the CRDs
# at all leaves the decision to the apply, which fails on the same cause.
echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Applying the chart's CRDs (server-side) ==="
TERMINATING_CRDS="$(kubectl get -f "${SCRIPT_DIR}/../${CHART_CRD_DIR}" --ignore-not-found --no-headers \
  -o custom-columns="${CRD_NAME_DELETION_COLUMNS}" \
  | awk -v none="${KUBECTL_EMPTY_COLUMN}" '$2 != none {print $1}')" || {
  echo "WARNING: could not read the chart's CRDs to check for one still Terminating; the apply below decides."
  TERMINATING_CRDS=""
}
if [ -n "${TERMINATING_CRDS}" ]; then
  echo "ERROR: CRD(s) still Terminating on ${CLUSTER_NAME} in ${PROJECT_ID} from a previous install: ${TERMINATING_CRDS//$'\n'/ }; CRs with finalizers no operator can clear are holding the delete, and a CR cannot be created into a Terminating CRD, so this install cannot succeed; not installing (infrastructure, kube-agents#6458, #3764). Release the CRs' finalizers, as hack/ci-teardown.sh Step 3 does, and re-run." >&2
  exit 1
fi
kubectl apply --server-side --force-conflicts -f "${SCRIPT_DIR}/../${CHART_CRD_DIR}" >/dev/null
echo "✓ CRDs applied from ${CHART_CRD_DIR}"

# ─── 5b″. Delete NATS claims no StatefulSet owns ───────────────────────────
# Teardown deletes them (hack/ci-teardown.sh Step 6), but a pool project that
# already holds one, or a run killed before its teardown, would fail this
# deploy's NATS gate on it. With no StatefulSet the claims are unowned and
# unmounted; with one, they are its data and stay. Never fatal: a failure here
# leaves the run where it was, and the NATS gate reports it.
#
# Called once, here, before the chart install: it takes the claims a teardown
# left. A run killed before its teardown leaves its StatefulSet standing, so
# this call skips and the claims stay its data (WhenDeleted: Retain); the
# next teardown reaps them.
delete_orphaned_nats_claims() {
  local sts claims
  if ! sts="$(kubectl get statefulset "${A2A_NATS_STATEFULSET_NAME}" -n "${NAMESPACE}" \
    --ignore-not-found -o name 2>&1)"; then
    echo "WARNING: could not check for statefulset/${A2A_NATS_STATEFULSET_NAME} (${sts}); leaving any NATS claims in place."
    return 0
  fi
  if [ -n "${sts}" ]; then
    echo "statefulset/${A2A_NATS_STATEFULSET_NAME} exists; leaving its claims in place."
    return 0
  fi
  if ! claims="$(kubectl get persistentvolumeclaims -n "${NAMESPACE}" -o name 2>&1)"; then
    echo "WARNING: could not list claims in ${NAMESPACE} (${claims}); leaving any NATS claims in place."
    return 0
  fi
  claims="$(grep -E "${A2A_NATS_CLAIM_NAME_RE}" <<<"${claims}" || true)"
  if [ -z "${claims}" ]; then
    return 0
  fi
  while IFS= read -r claim; do
    echo "WARNING: ${claim} outlived its StatefulSet (a previous lease left it, #5658); deleting it."
    if ! kubectl delete -n "${NAMESPACE}" "${claim}" --ignore-not-found \
      --timeout="${A2A_NATS_CLAIM_DELETE_TIMEOUT}"; then
      echo "WARNING: could not delete ${claim}; the NATS server that mounts it may not schedule."
    fi
  done <<<"${claims}"
}
delete_orphaned_nats_claims

# ─── 5b‴. Delete shell sandbox claims no StatefulSet owns ──────────────────
# The same, for the shell sandbox's data and sshd claims: teardown deletes them
# (hack/ci-teardown.sh Step 7), and this takes any a pool project already holds
# with no StatefulSet, such as the claims of an install from before Step 7. It
# does not cover a run killed before its teardown: that run leaves its
# StatefulSet standing, the claims are then its data and stay, and this lease's
# sandbox starts on them until this lease's teardown reaps them. Never fatal.
#
# The delete does not wait, as teardown's does not: a pod left from an
# interrupted recreate can still hold a claim (kubernetes.io/pvc-protection),
# and the claim goes when that pod does.
delete_orphaned_shell_sandbox_claims() {
  local sts claims
  if ! sts="$(kubectl get statefulset "${SHELL_SANDBOX_STATEFULSET_NAME}" -n "${NAMESPACE}" \
    --ignore-not-found -o name 2>&1)"; then
    echo "WARNING: could not check for statefulset/${SHELL_SANDBOX_STATEFULSET_NAME} (${sts}); leaving any shell sandbox claims in place."
    return 0
  fi
  if [ -n "${sts}" ]; then
    echo "statefulset/${SHELL_SANDBOX_STATEFULSET_NAME} exists; leaving its claims in place."
    return 0
  fi
  if ! claims="$(kubectl get persistentvolumeclaims -n "${NAMESPACE}" -o name 2>&1)"; then
    echo "WARNING: could not list claims in ${NAMESPACE} (${claims}); leaving any shell sandbox claims in place."
    return 0
  fi
  claims="$(grep -E "${SHELL_SANDBOX_CLAIM_NAME_RE}" <<<"${claims}" || true)"
  if [ -z "${claims}" ]; then
    return 0
  fi
  while IFS= read -r claim; do
    echo "WARNING: ${claim} outlived its StatefulSet (a previous lease left it, #1730); deleting it."
    if ! kubectl delete -n "${NAMESPACE}" "${claim}" --ignore-not-found --wait=false; then
      echo "WARNING: could not delete ${claim}; this install's shell sandbox may start on the last lease's files."
    fi
  done <<<"${claims}"
}
delete_orphaned_shell_sandbox_claims

# ─── 5c. Deploy the chart ─────────────────────────────────────────────────────
# Named in the build log so a run's dispatcher behaviour can be read against
# the cap it was given without opening the rendered CR.
echo "Kanban board cap for this install: max_in_progress=${EVAL_KANBAN_MAX_IN_PROGRESS} (spec.harness.tuning.maxInProgress)"
echo "Credential-proxy memory limit for this install: ${EVAL_CREDENTIAL_PROXY_MEMORY_LIMIT} (spec.deployment.credentialProxy.resources.limits.memory)"

HELM_INSTALL_OUT="$(mktemp)"
HELM_EXIT=0
for ((attempt=1; attempt<=HELM_DEPLOY_ATTEMPTS; attempt++)); do
  # A release uninstall with no wait (the heal of a poisoned record, at lease
  # time in 5a or before a retry below) starts the delete of the chart's
  # profile namespace and returns. An install that starts while the namespace
  # is Terminating fails on it, with `namespaces "<name>" not found` when the
  # delete completes under it, and that is not a retried error (#6602). So
  # before each attempt, a namespace that carries a deletionTimestamp is waited
  # out. A live or absent namespace costs this one read. A read that fails
  # is named and leaves the decision to the install.
  PROFILES_NAMESPACE_DELETING="$(kubectl get namespace "${NAMESPACE}${PROFILES_NAMESPACE_SUFFIX}" --ignore-not-found \
    -o jsonpath="${NAMESPACE_DELETION_JSONPATH}")" || {
    echo "WARNING: could not read the profile namespace ${NAMESPACE}${PROFILES_NAMESPACE_SUFFIX} to check for one still Terminating; install attempt ${attempt} decides."
    PROFILES_NAMESPACE_DELETING=""
  }
  if [ -n "${PROFILES_NAMESPACE_DELETING}" ]; then
    echo "The profile namespace ${NAMESPACE}${PROFILES_NAMESPACE_SUFFIX} is Terminating (since ${PROFILES_NAMESPACE_DELETING}); waiting up to ${PROFILES_NAMESPACE_DELETE_TIMEOUT} for it to go before install attempt ${attempt}."
    if ! kubectl wait --for=delete "namespace/${NAMESPACE}${PROFILES_NAMESPACE_SUFFIX}" --timeout="${PROFILES_NAMESPACE_DELETE_TIMEOUT}"; then
      echo "ERROR: the wait for the profile namespace ${NAMESPACE}${PROFILES_NAMESPACE_SUFFIX} to go failed (limit ${PROFILES_NAMESPACE_DELETE_TIMEOUT}; kubectl's line is above); install attempt ${attempt} would fail on it (#6602)." >&2
      echo "The namespace's conditions:" >&2
      kubectl get namespace "${NAMESPACE}${PROFILES_NAMESPACE_SUFFIX}" --ignore-not-found \
        -o jsonpath="${NAMESPACE_CONDITIONS_JSONPATH}" >&2 || true
      rm -f "${HELM_INSTALL_OUT}"
      exit 1
    fi
  fi
  set +e
  helm upgrade --install "${HELM_RELEASE_NAME}" ./charts/kube-agents \
    --namespace "${NAMESPACE}" --create-namespace \
    "${IMAGE_ARGS[@]}" \
    --set-string "platformAgent.harness.clusterName=${CLUSTER_NAME}" \
    --set-string "platformAgent.harness.location=${REGION}" \
    --set-string "platformAgent.harness.projectId=${PROJECT_ID}" \
    --set-string "platformAgent.security.serviceAccountAnnotations.iam\.gke\.io/gcp-service-account=${GSA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com" \
    "${FORGE_ARGS[@]}" \
    "${GITHUB_MINTER_ARGS[@]}" \
    ${SLACK_LANE_HELM_ARGS[@]+"${SLACK_LANE_HELM_ARGS[@]}"} \
    ${BILLING_EXPORT_HELM_ARGS[@]+"${BILLING_EXPORT_HELM_ARGS[@]}"} \
    --set "platformAgent.credentials.create=true" \
    --set-string "platformAgent.credentials.data.API_SERVER_KEY=${API_SERVER_KEY}" \
    --set-string "platformAgent.credentials.data.GEMINI_API_KEY=${AGENT_GEMINI_API_KEY}" \
    --set-file "platformAgent.credentials.data.SANDBOX_SSH_PRIVATE_KEY=${SANDBOX_KEY_DIR}/id_sandbox" \
    --set-file "platformAgent.credentials.data.SANDBOX_SSH_PUBLIC_KEY=${SANDBOX_KEY_DIR}/id_sandbox.pub" \
    --set-string "litellm.modelProvider=${MODEL_PROVIDER}" \
    --set-string "litellm.modelDefaultName=${MODEL_DEFAULT_NAME}" \
    --set-string "litellm.reasoningEffort=${EVAL_REASONING_EFFORT:-}" \
    ${MAX_TOKENS_HELM_ARGS[@]+"${MAX_TOKENS_HELM_ARGS[@]}"} \
    ${OPENAI_COMPATIBLE_HELM_ARGS[@]+"${OPENAI_COMPATIBLE_HELM_ARGS[@]}"} \
    --set "litellm.fallback.numRetries=${EVAL_LITELLM_NUM_RETRIES}" \
    --set "litellm.fallback.retryAfterSeconds=${EVAL_LITELLM_RETRY_AFTER_SECONDS}" \
    --set-string "litellm.vertex.serviceAccountAnnotations.iam\.gke\.io/gcp-service-account=${LITELLM_GSA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com" \
    --set "litellm.vertex.sessionAffinity.enabled=${EVAL_LITELLM_SESSION_AFFINITY}" \
    --set "litellm.vertex.sessionAffinity.slots=${EVAL_LITELLM_SESSION_AFFINITY_SLOTS}" \
    --set "platformAgent.harness.experimental.shellSandbox.runtimeClassName=" \
    --set "platformAgent.harness.tuning.maxInProgress=${EVAL_KANBAN_MAX_IN_PROGRESS}" \
    ${MAX_SESSIONS_HELM_SETS[@]+"${MAX_SESSIONS_HELM_SETS[@]}"} \
    ${FRONT_DOOR_HELM_SETS[@]+"${FRONT_DOOR_HELM_SETS[@]}"} \
    --set-string "platformAgent.deployment.credentialProxy.resources.limits.memory=${EVAL_CREDENTIAL_PROXY_MEMORY_LIMIT}" \
    --set-string "platformAgent.deployment.env[0].name=ALERT_DAILY_LIMIT_WARNING" \
    --set-string "platformAgent.deployment.env[0].value=${EVAL_ALERT_DAILY_LIMIT_WARNING}" \
    --set-string "platformAgent.deployment.env[1].name=ALERT_DAILY_LIMIT_DRIFT" \
    --set-string "platformAgent.deployment.env[1].value=${EVAL_ALERT_DAILY_LIMIT_DRIFT}" \
    --set-string "platformAgent.deployment.env[2].name=INCIDENT_WORKLOAD_DEDUP_SECONDS" \
    --set-string "platformAgent.deployment.env[2].value=${EVAL_INCIDENT_WORKLOAD_DEDUP_SECONDS}" \
    --set-string "platformAgent.deployment.env[3].name=CREDENTIAL_PROXY_VCS_READINGS" \
    --set-string "platformAgent.deployment.env[3].value=off" \
    --set-string "platformAgent.deployment.env[4].name=KUBEAGENTS_AUDIT_AUTO_PROMOTE" \
    --set-string "platformAgent.deployment.env[4].value=false" \
    --set-string "platformAgent.deployment.env[5].name=KUBEAGENTS_POST_MERGE_CHECK" \
    --set-string "platformAgent.deployment.env[5].value=silent" \
    --set-string "platformAgent.deployment.env[6].name=POST_MERGE_READS_PER_TICK" \
    --set-string "platformAgent.deployment.env[6].value=5" \
    --set "profiles.cluster.enabled=true" \
    --set "profiles.projectPlanner.enabled=true" \
    --set "profiles.tse.enabled=true" \
    ${FLEET_AUDIT_LANE_HELM_SETS[@]+"${FLEET_AUDIT_LANE_HELM_SETS[@]}"} \
    --set-string "platformAgent.harness.eventWatcher.alertExclude[0].namespace=${EVAL_EVENT_WATCHER_EXCLUDED_NAMESPACE}" \
    --set-string "platformAgent.harness.eventWatcher.alertExclude[1].namespace=${EVAL_EVENT_WATCHER_EXCLUDED_FLEET_NAMESPACE}" \
    --set "platformAgent.harness.driftDetector.enabled=true" \
    --set-string "platformAgent.harness.driftDetector.subscription=${EVAL_DRIFT_SUBSCRIPTION}" \
    --set "plugins.pubsubPlatform.enabled=true" \
    --set "plugins.stockoutInvestigator.enabled=true" \
    --set "plugins.stockoutInvestigator.applyTuning=false" \
    --set "webConsole.enabled=true" \
    ${WEB_CONSOLE_GATEWAY_TURNS_HELM_ARGS[@]+"${WEB_CONSOLE_GATEWAY_TURNS_HELM_ARGS[@]}"} \
    ${A2A_OPERATOR_ENV_ARGS[@]+"${A2A_OPERATOR_ENV_ARGS[@]}"} \
    ${REPLAY_SHADOW_HELM_ARGS[@]+"${REPLAY_SHADOW_HELM_ARGS[@]}"} \
    ${EVAL_RUN_TAGS_HELM_ARGS[@]+"${EVAL_RUN_TAGS_HELM_ARGS[@]}"} \
    --wait --timeout 15m 2>&1 | tee "${HELM_INSTALL_OUT}"
  HELM_EXIT="${PIPESTATUS[0]}"
  set -e

  if [ "${HELM_EXIT}" -eq 0 ]; then
    break
  fi

  if grep -Eq "${HELM_API_SERVER_5XX_RE}" "${HELM_INSTALL_OUT}" && [ "${attempt}" -lt "${HELM_DEPLOY_ATTEMPTS}" ]; then
    retry_delay=$((HELM_DEPLOY_RETRY_DELAY_SECONDS * attempt))
    echo "WARNING: Helm chart deployment attempt ${attempt} of ${HELM_DEPLOY_ATTEMPTS} hit a transient API-server 5xx, retrying in ${retry_delay}s..."
    sleep "${retry_delay}"
    # Wait for the control plane to recover before running recovery calls
    # (CR delete, helm history probe/uninstall) (#2382).
    readyz_start=$SECONDS
    readyz_ok=0
    while (( SECONDS - readyz_start < APISERVER_READYZ_TIMEOUT_SECONDS )); do
      if kubectl get --raw /readyz >/dev/null 2>&1; then
        readyz_ok=1
        break
      fi
      sleep "${APISERVER_READYZ_POLL_INTERVAL_SECONDS}"
    done
    if [ "${readyz_ok}" -eq 0 ]; then
      echo "WARNING: API server /readyz did not become ready within ${APISERVER_READYZ_TIMEOUT_SECONDS}s; proceeding with recovery calls." >&2
    fi
    # If the failed attempt left behind a release record with no deployed revision,
    # clear it so the next attempt can install cleanly (#1172, #2382).
    heal_poisoned_release_record "attempt ${attempt} failed before reaching a deployed revision (#1172, #2382)" "retrying"
  else
    if [ "${attempt}" -lt "${HELM_DEPLOY_ATTEMPTS}" ]; then
      echo "ERROR: Helm chart deployment attempt ${attempt} failed with an error that is not a transient API-server 5xx; it is not retried (exit ${HELM_EXIT})." >&2
    else
      echo "ERROR: Helm chart deployment failed on all ${HELM_DEPLOY_ATTEMPTS} attempts; giving up (exit ${HELM_EXIT})." >&2
    fi
    rm -f "${HELM_INSTALL_OUT}"
    exit "${HELM_EXIT}"
  fi
done
rm -f "${HELM_INSTALL_OUT}"
# Deleted here rather than from the EXIT trap, which two later steps replace.
# A failed install leaves the directory behind in a pod prow destroys with the
# lease, and nothing uploads it — /logs/artifacts is the only path off this box.
rm -rf "${SANDBOX_KEY_DIR}"
if [ -n "${SLACK_LANE_DIR:-}" ]; then rm -rf -- "${SLACK_LANE_DIR}"; fi
echo "✓ Chart deployment finished in $((SECONDS - STEP_START))s"

# ─── 6. Readiness Verification ────────────────────────────────────────────────
# helm --wait covers the chart-created Deployments (operator, LiteLLM); the
# agent Deployment is created by the operator reconciling the CR, so it gets
# its own gate with diagnostics.
STEP_START=$SECONDS
echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Verifying platform-agent rollout ==="
for _ in {1..60}; do
  kubectl get deployment platform-agent-gateway -n "${NAMESPACE}" >/dev/null 2>&1 && break
  sleep 5
done
if ! kubectl rollout status deployment/platform-agent-gateway -n "${NAMESPACE}" --timeout=600s; then
  echo "ERROR: platform-agent-gateway rollout failed"
  kubectl describe deployment/platform-agent-gateway -n "${NAMESPACE}" || true
  kubectl get pods -n "${NAMESPACE}" || true
  kubectl logs -n "${NAMESPACE}" -l app=platform-agent-gateway --all-containers --tail=50 || true
  exit 1
fi

# The bridge in the agent pod from the first render (#5962). The operator
# renders the bridge sidecar before the bus is provisioned (a2aBridgeInPod),
# so the rollout above already carried it and the gateway does not roll a
# second time under the checks below. One read guards that: an operator that
# adds the bridge later would restart the gateway under the web console's
# check, as two runs on 11-15/16 did (HTTP 502 agent_unreachable), so it is
# named here. A warning, not a gate: a migration given up withholds the
# bridge on purpose until the bus is provisioned again, and an operator that
# renders no A2A stack (no callout Deployment) has no bridge to check.
# Only a NotFound on the callout says there is no A2A stack; any other
# failed read still checks the template.
bridge_check=true
callout_read="$(kubectl get "deployment/${PLATFORM_AGENT_CR_NAME}-a2a-callout" -n "${NAMESPACE}" -o name 2>&1)" || {
  case "${callout_read}" in
    *NotFound*) bridge_check=false ;;
  esac
}
if [ "${bridge_check}" = false ]; then
  echo "no ${PLATFORM_AGENT_CR_NAME}-a2a-callout Deployment, so this operator renders no A2A stack and no ${BRIDGE_SIDECAR_NAME} sidecar to check"
else
  # A read that fails is retried, and one that never answers is named as
  # such rather than as a missing bridge.
  agent_containers=""
  agent_read=false
  for ((attempt = 0; attempt < BRIDGE_TEMPLATE_READ_ATTEMPTS; attempt++)); do
    if agent_containers="$(kubectl get "deployment/${AGENT_DEPLOYMENT_NAME}" -n "${NAMESPACE}" -o jsonpath='{.spec.template.spec.containers[*].name}' 2>/dev/null)"; then
      agent_read=true
      break
    fi
    sleep "${MODE_NEXT_POLL_SECONDS}"
  done
  if [ "${agent_read}" = false ]; then
    echo "WARNING: could not read ${AGENT_DEPLOYMENT_NAME}'s template to check for the ${BRIDGE_SIDECAR_NAME} sidecar; carrying on"
  else
    case " ${agent_containers} " in
      *" ${BRIDGE_SIDECAR_NAME} "*)
        echo "✓ ${AGENT_DEPLOYMENT_NAME} carries the ${BRIDGE_SIDECAR_NAME} sidecar from its first rollout"
        ;;
      *)
        echo "WARNING: the A2A stack is rendered but ${AGENT_DEPLOYMENT_NAME}'s template has no ${BRIDGE_SIDECAR_NAME} sidecar after its rollout; an operator that adds it later rolls the gateway again under the checks below (#5962)"
        ;;
    esac
  fi
fi

# The shell sandbox is the other half of the agent: everything the model runs
# executes there over ssh, so a gateway that is Ready against a StatefulSet
# stuck on ImagePullBackOff is an install this job must fail rather than pass.
# Gated separately for the same reason the Deployment is -- the operator
# creates it from the CR, so `helm --wait` never saw it.
for _ in {1..60}; do
  kubectl get statefulset platform-agent-shell -n "${NAMESPACE}" >/dev/null 2>&1 && break
  sleep 5
done
if ! kubectl rollout status statefulset/platform-agent-shell -n "${NAMESPACE}" --timeout=600s; then
  echo "ERROR: platform-agent-shell rollout failed"
  kubectl describe statefulset/platform-agent-shell -n "${NAMESPACE}" || true
  kubectl get pods -n "${NAMESPACE}" || true
  kubectl logs -n "${NAMESPACE}" statefulset/platform-agent-shell --all-containers --tail=50 || true
  exit 1
fi

# The detector is the third thing the operator builds from the CR that
# `helm --wait` cannot see, and the only one whose failure leaves the pod
# Ready. driftDetectorEnabled returns false without erroring on a numeric
# projectId or an empty location, and an enabled detector that exits on every
# start is retried forever by start-services.sh behind a Ready gateway
# (charts/kube-agents/README.md). Either way every drift case in the lease
# reds as an agent triage failure with nothing in this log saying the install
# was wrong -- which is what this gate is for.
#
# Deliberately not a check that records are arriving. A project without the
# ingress reaches the marker and then fails its pulls, and failing the deploy
# for that would red the whole matrix over a gap only a drift case cares
# about. The verifier's drift_audit_ingress check, in the hourly pool-state
# scan, names those projects (docs/ci-pool-projects.md, section 3).
# The CR's phase and Ready condition on one log line; its full status in the
# artifacts under platformagent-status-<label>.yaml (see DEPLOY_ARTIFACT_DIR).
report_cr_status() {
  local label="$1" out
  out="${DEPLOY_ARTIFACT_DIR}/${CR_STATUS_ARTIFACT_PREFIX}-${label}.yaml"
  mkdir -p "${DEPLOY_ARTIFACT_DIR}" 2>/dev/null || true
  kubectl get platformagent "${PLATFORM_AGENT_CR_NAME}" -n "${NAMESPACE}" -o yaml > "${out}" 2>/dev/null || true
  echo "platformagent ${PLATFORM_AGENT_CR_NAME}: $(kubectl get platformagent "${PLATFORM_AGENT_CR_NAME}" -n "${NAMESPACE}" -o jsonpath="${CR_PHASE_READY_JSONPATH}" 2>/dev/null || true) (full status: ${out##*/} in the artifacts)"
}

echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Verifying drift-detector startup ==="
drift_detector_started=false
# `grep -F ... >/dev/null` rather than `grep -qF`, and the difference is the
# whole gate. `-q` exits on the first match, which closes the pipe under a
# kubectl still writing; kubectl takes SIGPIPE, and the `set -o pipefail` at
# the top of this script turns that into a failed pipeline. The marker prints
# once when the detector starts and it keeps logging after that, so the log is
# past the 64 KiB pipe buffer by the time this runs and the match is an early
# line -- the shape that fails. Found reads as not found, the loop exhausts,
# and a healthy install reds every case in the lease, with the message below
# saying the detector never started. Draining a bounded log costs one read.
for _ in $(seq "${EVAL_DRIFT_READY_ATTEMPTS}"); do
  if kubectl logs -n "${NAMESPACE}" deployment/platform-agent-gateway \
    -c "${EVAL_DRIFT_READY_CONTAINER}" 2>/dev/null |
    grep -F "${EVAL_DRIFT_READY_MARKER}" >/dev/null; then
    drift_detector_started=true
    break
  fi
  sleep "${EVAL_DRIFT_READY_INTERVAL_SECONDS}"
done
if [[ "${drift_detector_started}" != "true" ]]; then
  echo "ERROR: drift-detector never reached its pull loop on this install"
  echo "       (no '${EVAL_DRIFT_READY_MARKER}' in the ${EVAL_DRIFT_READY_CONTAINER} container)"
  report_cr_status "drift-detector"
  kubectl logs -n "${NAMESPACE}" deployment/platform-agent-gateway \
    -c "${EVAL_DRIFT_READY_CONTAINER}" --tail=100 || true
  exit 1
fi
echo "✓ Rollout verification finished in $((SECONDS - STEP_START))s"

# ─── 6a. The web console ──────────────────────────────────────────────────────
# Step 5 installed the console (webConsole.enabled=true) from the image step
# 4 built, so the lanes run it where a person would: through a port-forward to
# its Service, which is the only way in (the chart's Service is ClusterIP
# behind a deny-all ingress NetworkPolicy). The gate is what #2462 asks for,
# made automatic: the console's Deployment rolls out, its page and every read
# route answer (200 and a JSON object, the two metadata routes with the keys
# the page reads), one chat turn through it reaches the agent and gets a
# reply, the session's messages show the user's row and the assistant's, and
# the CR is not Degraded afterwards. With webConsole.gatewayTurns on (the
# nightly tier), the history reads (the channel routes and the messages)
# answer 403 history_needs_login to the tokenless gate, which passes, and the
# turn's reply must carry text instead. This section defines the gate; 6b runs
# it last, once the bridge is consuming: the console reaches the agent on
# the Hermes API, or the gateway on the bus with gatewayTurns on, and running
# it after every A2A gate keeps its turn off a pod the operator is still
# rolling (one roll on a fresh install, #5971).
# The console holds the agent's key itself, so the
# gate carries none: it sends what a browser sends, the loopback Host the
# tunnel gives it and the console's own header on the POST.
#
# The requests themselves are hack/web-console-probe.sh's (web_console_probe,
# kept in a file of its own so a second caller cannot drift from this one). Fresh tunnel per
# attempt, as step 7, and the probe's split of answers: no answer, a 5xx (the
# console's own 502 for an agent it could not reach, 503 for a busy one, 504
# for a turn past its timeout) or a turn that ended with no assistant text is
# worth another attempt; a 4xx, or a 200 whose body is not what the route
# returns, is not, since the same request through a fresh tunnel gets the
# same answer. The failure line names the route and quotes the start of its
# body; the console's log and the CR's status follow it.
WEB_CONSOLE_PF_PID=""
stop_web_console_port_forward() {
  if [ -n "${WEB_CONSOLE_PF_PID}" ]; then
    kill "${WEB_CONSOLE_PF_PID}" 2>/dev/null || true
    wait "${WEB_CONSOLE_PF_PID}" 2>/dev/null || true
    WEB_CONSOLE_PF_PID=""
  fi
}

dump_web_console_state() {
  echo "=== Debug: web console port-forward log (tail) ==="
  tail -n "${WEB_CONSOLE_DIAG_LOG_LINES}" "${WEB_CONSOLE_PF_LOG}" 2>/dev/null || true
  echo "=== Debug: web console ==="
  kubectl get "deployment/${WEB_CONSOLE_NAME}" "svc/${WEB_CONSOLE_NAME}" -n "${NAMESPACE}" || true
  kubectl logs -n "${NAMESPACE}" "deployment/${WEB_CONSOLE_NAME}" --tail="${WEB_CONSOLE_DIAG_LOG_LINES}" || true
  kubectl get pods -n "${NAMESPACE}" || true
  report_cr_status "web-console"
}

gate_web_console() {
  local attempt rc read_pair pair="" phase="" gate_start=$SECONDS
  echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Verifying the web console ==="
  for _ in $(seq 1 "${WEB_CONSOLE_EXISTS_ATTEMPTS}"); do
    kubectl get "deployment/${WEB_CONSOLE_NAME}" -n "${NAMESPACE}" >/dev/null 2>&1 && break
    sleep "${WEB_CONSOLE_POLL_SECONDS}"
  done
  if ! kubectl rollout status "deployment/${WEB_CONSOLE_NAME}" -n "${NAMESPACE}" --timeout="${WEB_CONSOLE_ROLLOUT_TIMEOUT}"; then
    echo "ERROR: deployment/${WEB_CONSOLE_NAME} rollout failed"
    kubectl describe "deployment/${WEB_CONSOLE_NAME}" -n "${NAMESPACE}" || true
    dump_web_console_state
    exit 1
  fi
  echo "✓ deployment/${WEB_CONSOLE_NAME} rolled out"

  WEB_CONSOLE_BODY_FILE="$(mktemp)"
  WEB_CONSOLE_DETAIL="no attempt ran"
  rc=1
  local gateway_uids replacement_seen="false"
  gateway_uids="$(gateway_pod_uids)"
  : >"${WEB_CONSOLE_PF_LOG}"
  for ((attempt = 1; attempt <= WEB_CONSOLE_GATE_ATTEMPTS; attempt++)); do
    # Kill any previous tunnel and start a fresh one; the log is appended so
    # a failure dump shows every attempt, not just the last.
    stop_web_console_port_forward
    echo "--- web console port-forward attempt ${attempt}/${WEB_CONSOLE_GATE_ATTEMPTS} ---" >>"${WEB_CONSOLE_PF_LOG}"
    kubectl port-forward "svc/${WEB_CONSOLE_NAME}" -n "${NAMESPACE}" "${WEB_CONSOLE_LOCAL_PORT}:${WEB_CONSOLE_PORT}" >>"${WEB_CONSOLE_PF_LOG}" 2>&1 &
    WEB_CONSOLE_PF_PID=$!
    for _ in $(seq 1 "${WEB_CONSOLE_PORT_FORWARD_WAIT_SECONDS}"); do
      (exec 3<>"/dev/tcp/127.0.0.1/${WEB_CONSOLE_LOCAL_PORT}") 2>/dev/null && break
      sleep 1
    done
    rc=0
    web_console_probe "http://127.0.0.1:${WEB_CONSOLE_LOCAL_PORT}" "${WEB_CONSOLE_ROUTE_MAX_TIME_SECONDS}" "${WEB_CONSOLE_CHAT_MAX_TIME_SECONDS}" || rc=$?
    [ "${rc}" -eq 0 ] && break
    if [ "${replacement_seen}" = "false" ] && await_gateway_replacement "${gateway_uids}" "the web console gate"; then
      replacement_seen="true"
      echo "web console attempt ${attempt}/${WEB_CONSOLE_GATE_ATTEMPTS} failed: ${WEB_CONSOLE_DETAIL}; the replacement is up, retrying without spending the attempt"
      attempt=$((attempt - 1))
      continue
    fi
    if [ "${rc}" -ne "${WEB_CONSOLE_PROBE_RETRY}" ]; then
      echo "web console attempt ${attempt}/${WEB_CONSOLE_GATE_ATTEMPTS} failed: ${WEB_CONSOLE_DETAIL}; a fresh tunnel would not change that"
      break
    fi
    if [ "${attempt}" -lt "${WEB_CONSOLE_GATE_ATTEMPTS}" ]; then
      echo "web console attempt ${attempt}/${WEB_CONSOLE_GATE_ATTEMPTS} failed: ${WEB_CONSOLE_DETAIL}; respawning the tunnel in ${WEB_CONSOLE_RETRY_SECONDS}s"
      sleep "${WEB_CONSOLE_RETRY_SECONDS}"
    else
      echo "web console attempt ${attempt}/${WEB_CONSOLE_GATE_ATTEMPTS} failed: ${WEB_CONSOLE_DETAIL}"
    fi
  done
  stop_web_console_port_forward
  rm -f "${WEB_CONSOLE_BODY_FILE}"
  if [ "${rc}" -ne 0 ]; then
    echo "ERROR: the web console failed: ${WEB_CONSOLE_DETAIL}"
    dump_web_console_state
    exit 1
  fi

  # The CR after the turn: a console that drove something on the bus side
  # Degraded shows up here. The operator's status can lag a pod by one pass,
  # so a Degraded is re-read a bounded number of times before it fails. A
  # read that returns no phase (the read swallows a failed GET, and the CR
  # carries a status once its provisioning Job has run, so nothing read is
  # no answer) is one more read against the same bound, never a pass, as in
  # gate_cr_not_degraded; phase and pair keep the last read that answered,
  # so a window that ends unread fails on that answer, or, with none, as
  # unread.
  local reads=0 bus_wait=0
  while :; do
    reads=$((reads + 1))
    read_pair="$(kubectl get platformagent "${PLATFORM_AGENT_CR_NAME}" -n "${NAMESPACE}" -o jsonpath="${CR_PHASE_READY_JSONPATH}" 2>/dev/null || true)"
    if [ -n "${read_pair%%$'\t'*}" ]; then
      pair="${read_pair}"
      phase="${pair%%$'\t'*}"
      [ "${phase}" = "${CR_PHASE_DEGRADED}" ] || break
    fi
    if [ "${reads}" -ge "${WEB_CONSOLE_CR_ATTEMPTS}" ]; then
      # Past the window, only a bus server still waiting for a node earns
      # more reads (WEB_CONSOLE_BUS_SCHEDULE_ATTEMPTS); anything else is judged now.
      if [ "${phase}" = "${CR_PHASE_DEGRADED}" ] && [[ "${pair#*$'\t'}" == "${CR_READY_REASON_POD_UNSCHEDULABLE}: "* ]] \
        && [[ "${pair}" =~ ${WEB_CONSOLE_BUS_POD_RE} ]] && [ "${bus_wait}" -lt "${WEB_CONSOLE_BUS_SCHEDULE_ATTEMPTS}" ]; then
        bus_wait=$((bus_wait + 1))
        [ "${bus_wait}" -eq 1 ] && echo "${PLATFORM_AGENT_CR_NAME} is Degraded while a NATS server waits for a node (${pair#*$'\t'}); waiting up to $((WEB_CONSOLE_BUS_SCHEDULE_ATTEMPTS * WEB_CONSOLE_POLL_SECONDS))s more for it to schedule"
      else
        break
      fi
    fi
    sleep "${WEB_CONSOLE_POLL_SECONDS}"
  done
  if [ -z "${phase}" ]; then
    echo "ERROR: ${PLATFORM_AGENT_CR_NAME} is unread with the web console on: all ${WEB_CONSOLE_CR_ATTEMPTS} reads after the turn returned no phase, so there is no phase or Ready condition to judge"
    dump_web_console_state
    exit 1
  fi
  if [ "${phase}" = "${CR_PHASE_DEGRADED}" ]; then
    echo "ERROR: ${PLATFORM_AGENT_CR_NAME} is ${phase} with the web console on; Ready condition: ${pair#*$'\t'}"
    dump_web_console_state
    exit 1
  fi
  echo "✓ web console verified in $((SECONDS - gate_start))s (attempt ${attempt}/${WEB_CONSOLE_GATE_ATTEMPTS}; ${PLATFORM_AGENT_CR_NAME} is ${phase}: ${pair#*$'\t'})"
}


# ─── 6b. Gate the A2A stack: the bus, the door and the executor ─────────────
# Step 6 proved the agent, the shell and the drift detector; from here the
# gates run over what the A2A stack adds, in dependency order: the NATS
# StatefulSet (the bus), the callout Deployment (the Job below cannot
# authenticate to NATS without it), the provisioning Job (the streams; until
# it completes there is nothing on the bus), and then the agent Deployment.
#
# Then the door and the executor, which the eval's transport needs. The inject door's Service and token Secret are
# waited for (the operator renders them only with the flag step 5 set on it;
# hack/ci-eval-pr.sh reads that Secret). The bridge sidecar is the
# operator's: it budgets it and puts it in the agent pod from the first
# render (#5962), with the image and BRIDGE_CONCURRENCY
# step 5 set on it and the bridge's default executor
# (a2a/docs/hermes-bridge.md, "Where it runs"), so the first provisioning Job already budgets the bridge's workers:
# no second render re-measures that budget against the stream the Job
# created, so the refusal #2077 guarded against cannot arise. The bridge
# waits for the bus instead of exiting, so the agent Deployment rolls once:
# the step gates that rollout and reads the template once for the bridge,
# failing without it, since the log loop after needs the container (#5973).
# Then the step ends on the bridge's own word that it is
# consuming `platform` tasks; until then the bus has an executor for nobody
# and every case on the inject transport ends as infrastructure.
#
# The verifier is gated too, and gated LAST of everything here, which is not
# where its dependency would put it. Its precondition is the provisioning Job
# -- it binds the capability bucket at boot and exits when it cannot, so until
# the Job has created the bucket it crash-loops -- but its deadline is the
# first submission, which is hack/ci-eval-pr.sh, after this step. Waiting on
# it right after the Job would put a kubelet restart backoff of up to five
# minutes AHEAD of the agent rollout and the bridge's start, and so add that
# backoff to the deploy; waiting on it at the end spends the same backoff
# alongside the agent rollout and the bridge coming up, and still answers
# the only question that matters, which is whether the verifier is answering
# before anything asks it. Gated rather than reported because every executor
# turns an unanswered Check into a terminal rejection: a verifier still in
# backoff when the eval starts does not slow a case down, it refuses it, and
# the whole eval reads as a broken product (the same reason the slice pins
# A2A_VERIFIER_IMAGE through operator.extraEnv at all).
#
# Reported, not gated: the A2A gateway Deployment. It used to exit on start
# without a chat backend (#1660); the inject door is one, so it now starts,
# but no pool-project run has shown it coming up yet and a gateway that is
# down is what the harness classifies as infrastructure on every case rather
# than a deploy failure. Gating it is the change that follows the first
# measured run through the door. Not gated either: the shell StatefulSet,
# which step 6 gated.
#
# Every A2A pod the operator renders carries CPU and memory requests and
# limits (#1700), so a namespace ResourceQuota on limits.cpu admits them;
# nothing this deploy or the chart renders carries such a quota either way.
dump_mode_next_state() {
  report_cr_status "a2a-gates-failure"
  kubectl get pods,jobs,networkpolicies,pvc -n "${NAMESPACE}" -l "${A2A_PART_OF_SELECTOR}" || true
  kubectl get events -n "${NAMESPACE}" --sort-by=.lastTimestamp | tail -"${MODE_NEXT_DIAG_EVENT_LINES}" || true
  kubectl logs -n "${NAMESPACE}" "deployment/${OPERATOR_DEPLOYMENT_NAME}" --tail="${MODE_NEXT_DIAG_LOG_LINES}" || true
  # The verifier's own log, on every failure path and not only its gate's.
  # Its one durable failure -- it could not bind the capability bucket, so it
  # exited -- is a line in this log and nowhere else: `describe` shows a
  # CrashLoopBackOff without the reason, and the CR's A2AVerifier condition
  # says zero replicas are ready without saying why. Previous as well as
  # current, because by the time anything reads this the container that
  # printed it has usually already been restarted.
  kubectl logs -n "${NAMESPACE}" "deployment/${PLATFORM_AGENT_CR_NAME}-a2a-verifier" --tail="${MODE_NEXT_DIAG_LOG_LINES}" 2>/dev/null || true
  kubectl logs -n "${NAMESPACE}" "deployment/${PLATFORM_AGENT_CR_NAME}-a2a-verifier" --previous --tail="${MODE_NEXT_DIAG_LOG_LINES}" 2>/dev/null || true
}

# Waits for the operator to create the workload, then for its rollout; on
# failure describes it, dumps the stack and stops the deploy.
gate_mode_next_rollout() {
  local workload="$1"
  local gate_start=$SECONDS
  for _ in $(seq 1 "${MODE_NEXT_GENERATION_ATTEMPTS}"); do
    kubectl get "${workload}" -n "${NAMESPACE}" >/dev/null 2>&1 && break
    sleep "${MODE_NEXT_POLL_SECONDS}"
  done
  if ! kubectl rollout status "${workload}" -n "${NAMESPACE}" --timeout="${MODE_NEXT_ROLLOUT_TIMEOUT}"; then
    echo "ERROR: ${workload} rollout failed"
    kubectl describe "${workload}" -n "${NAMESPACE}" || true
    dump_mode_next_state
    exit 1
  fi
  echo "✓ ${workload} rolled out $((gate_start - MODE_NEXT_START))s..$((SECONDS - MODE_NEXT_START))s into the A2A gates"
}

# Waits for the A2A bus, then for the rest of its servers; on failure
# describes it, dumps the stack and stops the deploy. A multi-server bus
# serves once a quorum of its servers (two of three) is Ready, and each
# server waits Pending for a node of its own (the operator's hostname spread
# is DoNotSchedule, so two servers never share a node): on Autopilot every
# further server waits on a node scale-up, which can outlast one rollout
# budget. So the bus passes at a quorum within MODE_NEXT_ROLLOUT_TIMEOUT, and
# the remaining servers get MODE_NEXT_BUS_FULL_TIMEOUT more. Meanwhile the
# PlatformAgent's Ready message names each server that is not Ready and the
# scheduler's reason (a2aNATSShortNote), which the dump prints on failure.
gate_mode_next_bus() {
  local workload="$1"
  local gate_start=$SECONDS want ready quorum deadline
  for _ in $(seq 1 "${MODE_NEXT_GENERATION_ATTEMPTS}"); do
    kubectl get "${workload}" -n "${NAMESPACE}" >/dev/null 2>&1 && break
    sleep "${MODE_NEXT_POLL_SECONDS}"
  done
  want="$(kubectl get "${workload}" -n "${NAMESPACE}" -o jsonpath='{.spec.replicas}' 2>/dev/null)" || want=""
  want="${want:-1}"
  quorum=$(( want / 2 + 1 ))
  deadline=$(( gate_start + ${MODE_NEXT_ROLLOUT_TIMEOUT%s} ))
  while :; do
    # A read the API drops is one more poll, not the end of the deploy.
    ready="$(kubectl get "${workload}" -n "${NAMESPACE}" -o jsonpath='{.status.readyReplicas}' 2>/dev/null)" || ready=""
    ready="${ready:-0}"
    [ "${ready}" -ge "${quorum}" ] && break
    if [ "${SECONDS}" -ge "${deadline}" ]; then
      echo "ERROR: ${workload} has ${ready} of ${want} servers Ready, short of its quorum of ${quorum}, after ${MODE_NEXT_ROLLOUT_TIMEOUT}"
      kubectl describe "${workload}" -n "${NAMESPACE}" || true
      dump_mode_next_state
      exit 1
    fi
    sleep "${MODE_NEXT_POLL_SECONDS}"
  done
  echo "✓ ${workload} serving on ${ready} of ${want} servers (quorum ${quorum}) $((gate_start - MODE_NEXT_START))s..$((SECONDS - MODE_NEXT_START))s into the A2A gates"
  if [ "${ready}" -lt "${want}" ]; then
    deadline=$(( SECONDS + ${MODE_NEXT_BUS_FULL_TIMEOUT%s} ))
    while :; do
      ready="$(kubectl get "${workload}" -n "${NAMESPACE}" -o jsonpath='{.status.readyReplicas}' 2>/dev/null)" || ready=""
      ready="${ready:-0}"
      [ "${ready}" -ge "${want}" ] && break
      if [ "${SECONDS}" -ge "${deadline}" ]; then
        echo "ERROR: ${workload} still has ${ready} of ${want} servers Ready ${MODE_NEXT_BUS_FULL_TIMEOUT} after reaching its quorum; the PlatformAgent's Ready message names the missing server and why"
        kubectl describe "${workload}" -n "${NAMESPACE}" || true
        dump_mode_next_state
        exit 1
      fi
      sleep "${MODE_NEXT_POLL_SECONDS}"
    done
  fi
  echo "✓ ${workload} rolled out: ${want} of ${want} servers Ready $((SECONDS - MODE_NEXT_START))s into the A2A gates"
}

# The CR's phase, a tab, then its Ready condition as "<reason>: <message>"
# (nothing for either the CR does not carry), in one read. The operator writes
# the phase and the condition in one status update, so a reader that needs
# both takes them from this one read, never from two that can straddle that
# update and pair a stale phase with a fresh condition.
cr_phase_and_ready_condition() {
  kubectl get platformagent "${PLATFORM_AGENT_CR_NAME}" -n "${NAMESPACE}" -o jsonpath='{.status.phase}{"\t"}{range .status.conditions[?(@.type=="Ready")]}{.reason}{": "}{.message}{end}' 2>/dev/null || true
}

# The CR's Ready condition alone, for the reader below that needs only that.
cr_ready_condition() {
  local pair
  pair="$(cr_phase_and_ready_condition)"
  printf '%s' "${pair#*$'\t'}"
}

# Waits for the A2A provisioning Job to reach a terminal condition and stops
# the deploy unless it is Complete. The Job's name carries a digest of its
# rendered spec, so it is found by its component label. Polled for either
# terminal condition rather than `kubectl wait --for=condition=complete`,
# which would sit out the whole budget on a Job that has already failed and
# errors on a selector that matches nothing; the read prints nothing for a
# Job not yet created and the loop simply comes back, so the budget covers
# the Job's creation too. The read lists every Job the label matches with
# its True conditions; a Complete on any counted Job is the gate passing, a
# Failed on one with no Complete elsewhere is the gate failing.
#
# Arguments: what the Job follows, for the log; then, for a wait after a
# patch that re-renders the Job (step 6b has none since the operator renders
# the bridge, #2592; the form is kept, with its tests, for one that does), the name of the Job the patch supersedes and
# the CR generation the patch produced. The superseded Job is not counted:
# it is Complete, and it stays listed until the operator's next pass sweeps
# it, which is after that pass has rolled the agent Deployment (reconcileA2A
# runs after reconcileWorkload in the operator's Reconcile), so a read right
# after the generation moves can still show only the old run. A render the
# patch did not change keeps the old Job -- same digest, same name -- and
# there is nothing to wait for; that is told from "not created yet" by the
# CR's status.observedGeneration, which the pass that would have created it
# writes at its end. Sets PROVISION_JOB_NAME to the Job that passed and
# PROVISION_JOB_RERENDERED to false when the patch kept the old one.
#
# A Failed re-run is a refusal: the operator writes it to the CR's Ready
# condition on the requeue that reads the Job (it does not watch Jobs), so
# the failure waits up to MODE_NEXT_STATUS_ATTEMPTS polls for that condition
# and prints it beside the Job's own log, then stops the deploy either way.
wait_provision_job() {
  local what="$1" superseded="${2:-}" cr_generation="${3:-}"
  local gate_start=$SECONDS deadline=$((SECONDS + MODE_NEXT_PROVISION_JOB_TIMEOUT_SECONDS))
  local listing entry name conditions complete failed observed condition
  local -a entries
  PROVISION_JOB_NAME=""
  PROVISION_JOB_CONDITIONS=""
  PROVISION_JOB_RERENDERED="true"
  while :; do
    # One entry per Job: its name, a colon, its True condition types each
    # followed by a comma, then a space.
    listing="$(kubectl get jobs -n "${NAMESPACE}" -l "${A2A_PROVISION_JOB_SELECTOR}" -o jsonpath='{range .items[*]}{.metadata.name}{":"}{range .status.conditions[?(@.status=="True")]}{.type}{","}{end}{" "}{end}' 2>/dev/null || true)"
    read -r -a entries <<<"${listing}"
    complete=""
    failed=""
    PROVISION_JOB_NAME=""
    PROVISION_JOB_CONDITIONS=""
    for entry in ${entries[@]+"${entries[@]}"}; do
      name="${entry%%:*}"
      conditions="${entry#*:}"
      [ -n "${superseded}" ] && [ "${name}" = "${superseded}" ] && continue
      case ",${conditions}" in
      *",${JOB_CONDITION_COMPLETE},"*) complete="${name}" ;;
      *",${JOB_CONDITION_FAILED},"*) failed="${name}" ;;
      esac
      PROVISION_JOB_NAME="${name}"
      PROVISION_JOB_CONDITIONS="${conditions//,/ }"
    done
    if [ -n "${complete}" ]; then
      PROVISION_JOB_NAME="${complete}"
      PROVISION_JOB_CONDITIONS="${JOB_CONDITION_COMPLETE}"
      break
    elif [ -n "${failed}" ]; then
      PROVISION_JOB_NAME="${failed}"
      PROVISION_JOB_CONDITIONS="${JOB_CONDITION_FAILED}"
      break
    elif [ -n "${superseded}" ] && [ -z "${PROVISION_JOB_NAME}" ] && [[ " ${listing}" == *" ${superseded}:"* ]]; then
      # Only the superseded Job is listed. Kept by a pass that has observed
      # the patched generation, it is the current render.
      observed="$(kubectl get platformagent "${PLATFORM_AGENT_CR_NAME}" -n "${NAMESPACE}" -o jsonpath='{.status.observedGeneration}' 2>/dev/null || true)"
      if [ -n "${observed}" ] && [ "${observed}" -ge "${cr_generation}" ]; then
        PROVISION_JOB_NAME="${superseded}"
        PROVISION_JOB_CONDITIONS="${JOB_CONDITION_COMPLETE}"
        PROVISION_JOB_RERENDERED="false"
        break
      fi
    fi
    [ "${SECONDS}" -ge "${deadline}" ] && break
    sleep "${MODE_NEXT_POLL_SECONDS}"
  done
  if [ "${PROVISION_JOB_CONDITIONS}" != "${JOB_CONDITION_COMPLETE}" ]; then
    echo "ERROR: the A2A provisioning Job did not complete within ${MODE_NEXT_PROVISION_JOB_TIMEOUT_SECONDS}s after ${what} (Job: ${PROVISION_JOB_NAME:-none}; conditions: ${PROVISION_JOB_CONDITIONS:-none})"
    if [ "${PROVISION_JOB_CONDITIONS}" = "${JOB_CONDITION_FAILED}" ]; then
      condition=""
      for _ in $(seq 1 "${MODE_NEXT_STATUS_ATTEMPTS}"); do
        condition="$(cr_ready_condition)"
        [[ "${condition}" == "${CR_READY_REASON_PROVISION_FAILED}: "* ]] && break
        sleep "${MODE_NEXT_POLL_SECONDS}"
      done
      echo "${PLATFORM_AGENT_CR_NAME} Ready condition: ${condition:-none}"
    fi
    kubectl describe jobs -n "${NAMESPACE}" -l "${A2A_PROVISION_JOB_SELECTOR}" || true
    echo "--- provisioning Job pod logs ---"
    kubectl logs -n "${NAMESPACE}" -l "${A2A_PROVISION_JOB_SELECTOR}" --tail="${MODE_NEXT_DIAG_LOG_LINES}" || true
    echo "--- NATS pod log ---"
    kubectl logs -n "${NAMESPACE}" -l "${A2A_NATS_POD_SELECTOR}" --tail="${MODE_NEXT_DIAG_LOG_LINES}" || true
    dump_mode_next_state
    exit 1
  fi
  if [ "${PROVISION_JOB_RERENDERED}" = "false" ]; then
    echo "✓ ${what} left the A2A provisioning Job's render unchanged (${PROVISION_JOB_NAME} is still the current run) $((gate_start - MODE_NEXT_START))s..$((SECONDS - MODE_NEXT_START))s into the A2A gates"
  else
    echo "✓ A2A provisioning Job ${PROVISION_JOB_NAME} complete $((gate_start - MODE_NEXT_START))s..$((SECONDS - MODE_NEXT_START))s into the A2A gates"
  fi
}

# Reads the CR's phase and Ready condition, in one read, after a provisioning
# Job completed and stops the deploy on a refusal the Job's own conditions did
# not show: phase Degraded, or Ready carrying the reason a refused provision is
# given. Step 6b does not call it since the operator renders the bridge
# (#2592): the one provision Job already counts the bridge's workers, so no
# later render can be refused. It is kept, with its tests, for a step that
# re-renders the Job again.
# A refusal is already written when the Job is done, not a lag, so it fails
# on the first read that answers, and so does every other Degraded but one: a
# pod waiting for CPU or memory (CR_READY_REASON_POD_UNSCHEDULABLE with a
# count matching SCHEDULER_CAPACITY_SHORTFALL_RE), which an Autopilot scale-up
# clears on its own (#2414). That one is re-read up to
# MODE_NEXT_UNSCHEDULABLE_ATTEMPTS times, with a line per read, and fails as
# any other Degraded does if it is still there at the end or turns into
# something else. When the condition is about an agent pod, every read that
# returns it, the first and the last included, also reads the agent's pods,
# in one read, and a live pod bound to a node (the one the condition names,
# while it is listed) ends the gate as a hand-off to the
# agent Deployment's rollout gate that follows it, because the condition can
# outlive the wait it describes (the window's constant says why). A read
# that returns nothing, the first read included, is one more re-read against
# that window, never a pass: the read swallows a failed GET, and the CR
# carries a status once its provisioning Job has run, so nothing read is no
# answer. A window that ends with no read answering
# fails as a CR that could not be read. Prints the condition either way, so
# the artifact says what the CR said.
gate_cr_not_degraded() {
  local what="$1" pair phase="" condition="" rereads=0 answered="" capacity="" unanswered="" gate_start=$SECONDS
  local agent_pods pod_line pod_node="" pod_name="" named_pod line_name line_node line_phase line_deleted rest fallback_name fallback_node named_listed
  while :; do
    # One read, so the phase and the condition are one object version's.
    pair="$(cr_phase_and_ready_condition)"
    if [ -z "${pair//$'\t'/}" ]; then
      # Nothing read: a GET the API dropped (the read swallows the failure)
      # or a status read back empty. One more poll against the window, never
      # a pass. phase and condition keep the last answering read's, so a
      # window that ends here fails on it, or, with none, as unread.
      if [ "${rereads}" -lt "${MODE_NEXT_UNSCHEDULABLE_ATTEMPTS}" ]; then
        rereads=$((rereads + 1))
        if [ -n "${answered}" ]; then
          echo "the read of ${PLATFORM_AGENT_CR_NAME} after ${what} returned nothing, $((SECONDS - gate_start))s in; re-read ${rereads}/${MODE_NEXT_UNSCHEDULABLE_ATTEMPTS} in ${MODE_NEXT_POLL_SECONDS}s (last Ready condition: ${condition})"
        elif [ "${rereads}" -eq 1 ]; then
          echo "the first read of ${PLATFORM_AGENT_CR_NAME} after ${what} returned nothing; re-read ${rereads}/${MODE_NEXT_UNSCHEDULABLE_ATTEMPTS} in ${MODE_NEXT_POLL_SECONDS}s (no read has answered yet)"
        else
          echo "the read of ${PLATFORM_AGENT_CR_NAME} after ${what} returned nothing again, $((SECONDS - gate_start))s in; re-read ${rereads}/${MODE_NEXT_UNSCHEDULABLE_ATTEMPTS} in ${MODE_NEXT_POLL_SECONDS}s (no read has answered yet)"
        fi
        sleep "${MODE_NEXT_POLL_SECONDS}"
        continue
      fi
      if [ -z "${answered}" ]; then
        echo "ERROR: could not read ${PLATFORM_AGENT_CR_NAME} after ${what}: all $((rereads + 1)) reads in $((SECONDS - gate_start))s returned nothing, so there is no phase or Ready condition to judge"
        echo "--- provisioning Job pod logs ---"
        kubectl logs -n "${NAMESPACE}" -l "${A2A_PROVISION_JOB_SELECTOR}" --tail="${MODE_NEXT_DIAG_LOG_LINES}" || true
        dump_mode_next_state
        exit 1
      fi
      unanswered="; the last read returned nothing, so this is the last one that answered"
    else
      answered="true"
      phase="${pair%%$'\t'*}"
      condition="${pair#*$'\t'}"
      if [ "${phase}" != "${CR_PHASE_DEGRADED}" ] && [[ "${condition}" != "${CR_READY_REASON_PROVISION_FAILED}: "* ]]; then
        break
      fi
      if [ "${phase}" = "${CR_PHASE_DEGRADED}" ] && [[ "${condition}" == "${CR_READY_REASON_POD_UNSCHEDULABLE}: Pod ${AGENT_DEPLOYMENT_NAME}-"* ]] &&
        [[ "${condition}" =~ ${SCHEDULER_CAPACITY_SHORTFALL_RE} ]]; then
        # The condition may be stale: the operator watches no Pods, so the
        # scheduler binding the agent pod wakes nothing, and the status keeps
        # the old message until the operator's next pass. So the pods
        # themselves, by the label the operator lists the agent's pods by, in
        # one read a line per pod: name, node, phase, deletion timestamp.
        # Like the operator's scan, a pod being deleted is skipped, and so is
        # one that is Failed or Succeeded (an evicted or admission-rejected
        # pod keeps its node until pod GC, and Recreate does not wait for
        # it). The pod the condition names ("Pod <name> cannot be
        # scheduled..."), while it is listed and live, decides alone; once it
        # is not, the first live pod bound to a node does. Bound is the end of
        # what this gate forgives; the agent Deployment's rollout gate, which
        # runs next, decides the rest. Nothing listed, no live pod bound, or a
        # dropped read (the read swallows the failure) is one more poll like
        # any other here.
        named_pod="${condition#"${CR_READY_REASON_POD_UNSCHEDULABLE}: Pod "}"
        named_pod="${named_pod%% *}"
        pod_name="" pod_node="" fallback_name="" fallback_node="" named_listed=""
        agent_pods="$(kubectl get pods -n "${NAMESPACE}" -l "app=${AGENT_DEPLOYMENT_NAME}" -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.spec.nodeName}{"\t"}{.status.phase}{"\t"}{.metadata.deletionTimestamp}{"\n"}{end}' 2>/dev/null || true)"
        while IFS= read -r pod_line; do
          [[ "${pod_line}" == *$'\t'*$'\t'*$'\t'* ]] || continue
          line_name="${pod_line%%$'\t'*}"
          rest="${pod_line#*$'\t'}"
          line_node="${rest%%$'\t'*}"
          rest="${rest#*$'\t'}"
          line_phase="${rest%%$'\t'*}"
          line_deleted="${rest#*$'\t'}"
          [ -n "${line_deleted}" ] && continue
          case "${line_phase}" in Failed | Succeeded) continue ;; esac
          if [ "${line_name}" = "${named_pod}" ]; then
            named_listed="true" pod_name="${line_name}" pod_node="${line_node}"
            break
          fi
          if [ -n "${line_node}" ] && [ -z "${fallback_node}" ]; then
            fallback_name="${line_name}" fallback_node="${line_node}"
          fi
        done <<<"${agent_pods}"
        if [ -z "${named_listed}" ]; then
          pod_name="${fallback_name}" pod_node="${fallback_node}"
        fi
        [ -n "${pod_node}" ] && break
      fi
      if [ "${phase}" = "${CR_PHASE_DEGRADED}" ] && [ "${rereads}" -lt "${MODE_NEXT_UNSCHEDULABLE_ATTEMPTS}" ] &&
        [[ "${condition}" == "${CR_READY_REASON_POD_UNSCHEDULABLE}: "* ]] && [[ "${condition}" =~ ${SCHEDULER_CAPACITY_SHORTFALL_RE} ]]; then
        rereads=$((rereads + 1))
        capacity="true"
        echo "${PLATFORM_AGENT_CR_NAME} is ${phase} after ${what} on a pod waiting for CPU or memory, $((SECONDS - gate_start))s in; re-read ${rereads}/${MODE_NEXT_UNSCHEDULABLE_ATTEMPTS} in ${MODE_NEXT_POLL_SECONDS}s (Ready condition: ${condition})"
        sleep "${MODE_NEXT_POLL_SECONDS}"
        continue
      fi
    fi
    if [ -n "${capacity}" ]; then
      echo "the wait for capacity ended after ${rereads} re-reads, $((SECONDS - gate_start))s${unanswered}"
    elif [ "${rereads}" -gt 0 ]; then
      echo "${PLATFORM_AGENT_CR_NAME} answered after ${rereads} reads that returned nothing, $((SECONDS - gate_start))s"
    fi
    echo "ERROR: ${PLATFORM_AGENT_CR_NAME} is ${phase:-unphased} after ${what}; Ready condition: ${condition:-none}"
    echo "--- provisioning Job pod logs ---"
    kubectl logs -n "${NAMESPACE}" -l "${A2A_PROVISION_JOB_SELECTOR}" --tail="${MODE_NEXT_DIAG_LOG_LINES}" || true
    dump_mode_next_state
    exit 1
  done
  if [ -n "${pod_node}" ]; then
    echo "✓ the wait for capacity handed off after ${rereads} re-reads, $((SECONDS - gate_start))s: the agent pod was scheduled on ${pod_node} (${pod_name}); the rollout gate decides from here (${PLATFORM_AGENT_CR_NAME} still reads ${phase}; Ready condition: ${condition})"
    return 0
  fi
  if [ -n "${capacity}" ]; then
    echo "✓ the wait for capacity cleared after ${rereads} re-reads, $((SECONDS - gate_start))s"
  elif [ "${rereads}" -gt 0 ]; then
    echo "✓ ${PLATFORM_AGENT_CR_NAME} answered after ${rereads} reads that returned nothing, $((SECONDS - gate_start))s"
  fi
  echo "✓ ${PLATFORM_AGENT_CR_NAME} is ${phase:-unphased} after ${what} (Ready condition: ${condition:-none})"
}

STEP_START=$SECONDS
MODE_NEXT_START=$SECONDS
echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Gating the A2A stack of ${PLATFORM_AGENT_CR_NAME}: the bus, the door and the executor ==="
# The session cap step 5 set, for a reader of the artifact who finds a
# non-default maxSessions on the eval CR: section 2b sized it so the budget
# the first provisioning Job measures, which counts the rendered bridge's
# workers, fits the floor, or on a session run for its parallel conversations.
echo "Front door: ${EVAL_FRONT_DOOR} (EVAL_FRONT_DOOR; session sizing ${EVAL_FRONT_DOOR_SESSIONS})"
# The directory may not exist yet on a passing deploy (report_cr_status makes
# it later), and the compare reads a missing file as platform.
mkdir -p "${DEPLOY_ARTIFACT_DIR}" 2>/dev/null || true
echo "${EVAL_FRONT_DOOR}" >"${DEPLOY_ARTIFACT_DIR}/front-door.txt" 2>/dev/null || true

# verify_front_door checks the route the install resolved against the one the
# switch asked for (#6942), so the record says which front door the run
# graded rather than which it asked for. Today the operator's route is the
# spec's (resolveA2ADefaultRoute), so a mismatch means the chart or the CR
# lost the setting; once the operator's route can fall back from an explicit
# `session` (the session cap's guards in #6487), it also catches a run that
# asked for session and would grade platform. It reads the
# A2A_DEFAULT_ADDRESSEE the operator rendered on the gateway's pod template,
# retrying a read that fails as the bridge's template read does, rewrites
# front-door.txt with both routes, and fails the deploy on a mismatch or a
# route it can't read.
verify_front_door() {
  local gateway="deployment/${PLATFORM_AGENT_CR_NAME}-a2a-gateway" resolved="" out errfile attempt
  # kubectl's stderr goes to its own file, never into the value parsed: a read
  # that succeeds with a warning on stderr still yields the route. An empty
  # read is retried as a failed one is.
  errfile="$(mktemp)"
  for ((attempt = 1; attempt <= BRIDGE_TEMPLATE_READ_ATTEMPTS; attempt++)); do
    if out="$(kubectl get "${gateway}" -n "${NAMESPACE}" \
      -o jsonpath='{range .spec.template.spec.containers[*]}{range .env[?(@.name=="A2A_DEFAULT_ADDRESSEE")]}{.value}{"\n"}{end}{end}' 2>"${errfile}")"; then
      resolved="$(awk 'NF { print; exit }' <<<"${out}")"
      if [ -n "${resolved}" ]; then
        break
      fi
      echo "front door: ${gateway} has no A2A_DEFAULT_ADDRESSEE yet (attempt ${attempt} of ${BRIDGE_TEMPLATE_READ_ATTEMPTS})" >&2
    else
      echo "front door: reading ${gateway} failed (attempt ${attempt} of ${BRIDGE_TEMPLATE_READ_ATTEMPTS}): $(cat "${errfile}")" >&2
    fi
    sleep "${MODE_NEXT_POLL_SECONDS}"
  done
  rm -f "${errfile}"
  printf 'requested=%s\nresolved=%s\n' "${EVAL_FRONT_DOOR}" "${resolved:-unknown}" \
    >"${DEPLOY_ARTIFACT_DIR}/front-door.txt" 2>/dev/null || true
  if [ -z "${resolved}" ]; then
    echo "ERROR: front door: could not read A2A_DEFAULT_ADDRESSEE on ${gateway}, so the route this install resolved is unknown; EVAL_FRONT_DOOR asked for ${EVAL_FRONT_DOOR}." >&2
    return 1
  fi
  if [ "${resolved}" != "${EVAL_FRONT_DOOR}" ]; then
    echo "ERROR: front door: EVAL_FRONT_DOOR asked for ${EVAL_FRONT_DOOR}, but the install resolved ${resolved} (A2A_DEFAULT_ADDRESSEE on ${gateway}); the run would grade the ${resolved} route. Check spec.harness.tuning.defaultRoute on the PlatformAgent, and the operator's conditions for a route it held back." >&2
    return 1
  fi
  echo "✓ front door: the install resolved ${resolved}, as EVAL_FRONT_DOOR asked"
}
if [ -z "${MODE_NEXT_MAX_SESSIONS}" ]; then
  echo "spec.harness.tuning.maxSessions: not set (EVAL_FRONT_DOOR_SESSIONS=shipped); the install default applies, and the provision sizes TASKS for it"
elif [ "${EVAL_FRONT_DOOR}" = "session" ]; then
  echo "spec.harness.tuning.maxSessions=${MODE_NEXT_MAX_SESSIONS} was set at the install, one session per parallel conversation; TASKS is created at the budget (${MODE_NEXT_MAX_SESSIONS}*${MODE_NEXT_SESSION_CONSUMERS} + ${A2A_RESERVE_FIXED} + ${A2A_RESERVE_PER_WORKER}*${MODE_NEXT_BRIDGE_CONCURRENCY}) or the ${A2A_TASKS_FLOOR} floor, whichever is wider"
else
  echo "spec.harness.tuning.maxSessions=${MODE_NEXT_MAX_SESSIONS} was set at the install so the ${A2A_TASKS_FLOOR}-wide TASKS holds the ${MODE_NEXT_BRIDGE_CONCURRENCY}-worker bridge's budget (${MODE_NEXT_MAX_SESSIONS}*${A2A_SESSION_CONSUMERS} + ${A2A_RESERVE_FIXED} + ${A2A_RESERVE_PER_WORKER}*${MODE_NEXT_BRIDGE_CONCURRENCY} <= ${A2A_TASKS_FLOOR})"
fi
echo "managed .env reads:"
# Whole, for the artifact log.
kubectl get configmap "${PLATFORM_AGENT_CR_NAME}-config" -n "${NAMESPACE}" -o jsonpath='{.data.managed\.env}' || true
echo

gate_mode_next_bus "statefulset/${PLATFORM_AGENT_CR_NAME}-a2a-nats"
gate_mode_next_rollout "deployment/${PLATFORM_AGENT_CR_NAME}-a2a-callout"

# The one run, against a bus with no streams. Its budget already counts
# the bridge's workers, since the operator renders the bridge from this
# render on, so no later render re-measures it against the stream it
# creates and there is no refusal for gate_cr_not_degraded to catch
# (#2077).
wait_provision_job "the install"

gate_mode_next_rollout "deployment/${AGENT_DEPLOYMENT_NAME}"

# The bridge is in the agent pod from the first render (#5962): the
# operator renders it before the bus is provisioned, so the rollout above
# already carried it, and the bridge log loop below starts against a pod
# that has the container. One read guards that; here it is a gate, since
# the loop below needs the container.
# A read that fails is retried: only a read that answers without the
# container fails the step.
agent_containers=""
agent_read=false
for ((attempt = 0; attempt < BRIDGE_TEMPLATE_READ_ATTEMPTS; attempt++)); do
  if agent_containers="$(kubectl get "deployment/${AGENT_DEPLOYMENT_NAME}" -n "${NAMESPACE}" -o jsonpath='{.spec.template.spec.containers[*].name}')"; then
    agent_read=true
    break
  fi
  sleep "${MODE_NEXT_POLL_SECONDS}"
done
if [ "${agent_read}" = false ]; then
  echo "ERROR: could not read deployment/${AGENT_DEPLOYMENT_NAME}'s template after its rollout" >&2
  dump_mode_next_state
  exit 1
fi
case " ${agent_containers} " in
  *" ${BRIDGE_SIDECAR_NAME} "*) ;;
  *)
    echo "ERROR: deployment/${AGENT_DEPLOYMENT_NAME} has no ${BRIDGE_SIDECAR_NAME} container after its rollout; the operator renders it from the first render (#5962)" >&2
    dump_mode_next_state
    exit 1
    ;;
esac
echo "✓ ${BRIDGE_SIDECAR_NAME} in the agent pod template from the first render, $((SECONDS - MODE_NEXT_START))s into the A2A gates"

# The inject door. The operator renders its Service and token Secret on the
# same reconcile as the gateway, so this is normally immediate; when it is
# not, the operator was deployed without the flag, and the eval would find
# no Service to port-forward to.
INJECT_GATE_START=$SECONDS
for _ in $(seq 1 "${MODE_NEXT_GENERATION_ATTEMPTS}"); do
  kubectl get "service/${A2A_INJECT_NAME}" "secret/${A2A_INJECT_NAME}" -n "${NAMESPACE}" >/dev/null 2>&1 && break
  sleep "${MODE_NEXT_POLL_SECONDS}"
done
if ! kubectl get "service/${A2A_INJECT_NAME}" "secret/${A2A_INJECT_NAME}" -n "${NAMESPACE}"; then
  echo "ERROR: the inject door's Service and token Secret (${A2A_INJECT_NAME}) never appeared. The operator renders them only with" >&2
  echo "       ${A2A_INJECT_BACKEND_ENV_VAR}=${A2A_INJECT_BACKEND_ON} in its own environment, which step 5 sets through operator.extraEnv." >&2
  echo "--- operator env ---"
  kubectl get "deployment/${OPERATOR_DEPLOYMENT_NAME}" -n "${NAMESPACE}" -o jsonpath='{range .spec.template.spec.containers[0].env[*]}{.name}={.value}{"\n"}{end}' || true
  dump_mode_next_state
  exit 1
fi
echo "✓ inject door rendered (${A2A_INJECT_NAME} Service, and token Secret with key ${A2A_INJECT_TOKEN_KEY} for the eval) $((INJECT_GATE_START - MODE_NEXT_START))s..$((SECONDS - MODE_NEXT_START))s into the A2A gates"

# Ready is not consuming: the bridge sweeps its registry and binds its
# durable consumer after the container starts, and only its own log line
# says the bus has an executor.
BRIDGE_LOG_START=$SECONDS
BRIDGE_CONSUMING=""
for _ in $(seq 1 "${MODE_NEXT_BRIDGE_LOG_ATTEMPTS}"); do
  BRIDGE_CONSUMING="$(kubectl logs -n "${NAMESPACE}" "deployment/${AGENT_DEPLOYMENT_NAME}" -c "${BRIDGE_SIDECAR_NAME}" --tail="${MODE_NEXT_DIAG_LOG_LINES}" 2>/dev/null | grep -F "${BRIDGE_CONSUMING_LOG_MSG}" | grep -F "${BRIDGE_CONSUMING_LOG_PROFILE}" | grep -F "${BRIDGE_CONSUMING_LOG_EXECUTOR}" | tail -1 || true)"
  [ -n "${BRIDGE_CONSUMING}" ] && break
  sleep "${MODE_NEXT_POLL_SECONDS}"
done
if [ -z "${BRIDGE_CONSUMING}" ]; then
  echo "ERROR: the ${BRIDGE_SIDECAR_NAME} sidecar never logged ${BRIDGE_CONSUMING_LOG_MSG} with ${BRIDGE_CONSUMING_LOG_PROFILE} and ${BRIDGE_CONSUMING_LOG_EXECUTOR}"
  echo "       The lane runs the bridge's default executor, ${BRIDGE_EXECUTOR_EXPECTED}. A bridge that never logs the line may have refused to start:"
  echo "       it needs the agent container's API_SERVER_KEY, and it refuses a BRIDGE_EXECUTOR other than ${BRIDGE_EXECUTOR_EXPECTED} (the operator's ${A2A_BRIDGE_EXECUTOR_OPERATOR_ENV_VAR})."
  echo "--- ${BRIDGE_SIDECAR_NAME} log ---"
  kubectl logs -n "${NAMESPACE}" "deployment/${AGENT_DEPLOYMENT_NAME}" -c "${BRIDGE_SIDECAR_NAME}" --tail="${MODE_NEXT_DIAG_LOG_LINES}" || true
  kubectl logs -n "${NAMESPACE}" "deployment/${AGENT_DEPLOYMENT_NAME}" -c "${BRIDGE_SIDECAR_NAME}" --previous --tail="${MODE_NEXT_DIAG_LOG_LINES}" 2>/dev/null || true
  kubectl describe "deployment/${AGENT_DEPLOYMENT_NAME}" -n "${NAMESPACE}" || true
  dump_mode_next_state
  exit 1
fi
echo "✓ bridge consuming $((BRIDGE_LOG_START - MODE_NEXT_START))s..$((SECONDS - MODE_NEXT_START))s into the A2A gates: ${BRIDGE_CONSUMING}"

# Last, for the reason in this step's header: the bucket it needs exists by
# now, and the backoff it may still be in has been running against the two
# rollouts above rather than in front of them.
gate_mode_next_rollout "deployment/${PLATFORM_AGENT_CR_NAME}-a2a-verifier"

# The console, last of all (6a says what it checks): the agent it talks to
# has rolled for the bridge by now, and the CR stays out of Degraded with
# the console on.
gate_web_console

# The route the install resolved, against the one asked for (#6942): after the
# gates, so the gateway's rendered env is the one the eval will run against.
if ! verify_front_door; then
  report_cr_status "front-door-mismatch"
  exit 1
fi

# What the run has to show for itself, for the artifact log: the CR status,
# the A2A stack, the ungated gateway, and the entrypoint's
# account of the A2A skill overlay landing (or not) in the agent pod.
report_cr_status "a2a-gates-ready"
kubectl get statefulsets,deployments,jobs,pods,networkpolicies,pvc -n "${NAMESPACE}" -l "${A2A_PART_OF_SELECTOR}" || true
echo "--- A2A gateway (reported, not gated; see the comment above this step) ---"
kubectl get "deployment/${PLATFORM_AGENT_CR_NAME}-a2a-gateway" -n "${NAMESPACE}" || true
kubectl logs -n "${NAMESPACE}" "deployment/${PLATFORM_AGENT_CR_NAME}-a2a-gateway" --all-containers --tail="${MODE_NEXT_REPORT_LOG_LINES}" 2>/dev/null || true
kubectl logs -n "${NAMESPACE}" "deployment/${PLATFORM_AGENT_CR_NAME}-a2a-gateway" --all-containers --previous --tail="${MODE_NEXT_REPORT_LOG_LINES}" 2>/dev/null || true
# kubectl's "unable to retrieve container logs" for a crashed container
# arrives on stdout without a newline; keep the next header on its own line.
echo
echo "--- agent entrypoint lines about the A2A overlay ---"
kubectl logs -n "${NAMESPACE}" "deployment/${AGENT_DEPLOYMENT_NAME}" --all-containers --tail="${MODE_NEXT_ENTRYPOINT_SCAN_LINES}" 2>/dev/null | grep -i "a2a\|overlay\|mode" | head -"${MODE_NEXT_ENTRYPOINT_MATCH_LINES}" || true
echo "✓ A2A stack gates finished in $((SECONDS - STEP_START))s"

# ─── 7. Agent API Connectivity Verification ──────────────────────────────────
# One real agent turn through the A2A gateway's inject door (#10236): the
# agent API door it used to go through is retired with #9209. The inject gate
# above has already required the door's Service and token Secret.
STEP_START=$SECONDS
echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Verifying Platform Agent Connectivity (inject door) ==="
INJECT_TOKEN="$(kubectl get secret "${A2A_INJECT_NAME}" -n "${NAMESPACE}" -o jsonpath="{.data.${A2A_INJECT_TOKEN_KEY}}" | base64 --decode)"
if [ -z "${INJECT_TOKEN}" ]; then
  echo "ERROR: secret/${A2A_INJECT_NAME} has no ${A2A_INJECT_TOKEN_KEY}; the connectivity check can't reach the inject door" >&2
  exit 1
fi
readonly CONNECTIVITY_INJECT_PORT=8099
readonly CONNECTIVITY_LOCAL_PORT=28099
readonly CONNECTIVITY_PF_LOG=/tmp/pf-inject.log
readonly CONNECTIVITY_POLL_SECONDS=5
# How long an attempt waits for its tunnel to come up.
readonly CONNECTIVITY_PF_READY_SECONDS="${CONNECTIVITY_PF_READY_SECONDS:-30}"
# Whether something accepts a TCP connection on 127.0.0.1:$1, through bash's
# own /dev/tcp (as the web console gate does). Nothing in the job installs
# `nc`, and a probe that needs it never passes: every attempt of #10263's
# smoke run timed out with the port-forward printing "Forwarding from".
tcp_port_open() {
  (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null
}

# On cold autoscaling pools the API-server tunnel behind `kubectl port-forward`
# drops mid-request ("error: lost connection to pod" with the gateway pod
# healthy throughout), and a dead port-forward never comes back on its own —
# so every attempt gets a fresh tunnel, and only the turn's end decides health.
PF_PID=""
cleanup_pf_and_dump() {
  local exit_code=$?
  set +e
  kill "${PF_PID:-}" 2>/dev/null
  [ "${exit_code}" -eq 0 ] || stop_replay_presubmit_fetch
  (exit "${exit_code}")
  dump_prow_artifacts_on_failure
  stop_deploy_heartbeat
}
trap cleanup_pf_and_dump EXIT

CONNECTIVITY_ATTEMPTS=5
# The ping is one real agent turn, so its deadline has to outlast what the
# agent may wait inside it on a 429 that names no reset window, and it moves
# with the knobs that set those waits: the gateway holds each of the agent's
# calls for EVAL_LITELLM_NUM_RETRIES + 1 pauses of
# EVAL_LITELLM_RETRY_AFTER_SECONDS (LiteLLM sleeps before each retry and once
# more after the last failed one), and the image's rate_limit_backoff_floor
# patch holds each of the agent's retries up to
# AGENT_RATE_LIMIT_FLOOR_MAX_SECONDS. At the defaults: 4 x 3 x 20s = 240s at
# the gateway, 3 x 60s = 180s in the agent, plus the allowance for the model
# calls themselves, 480s. A deadline inside that sum cut such a turn off
# mid-retry, and the next attempt started another one against the same closed
# quota. scripts/test_ci_connectivity_retry.py holds the deadline above the
# sum at the defaults and under an override.
readonly AGENT_API_CALLS_PER_TURN=4          # Hermes' default api_max_retries (3) plus the first call
readonly AGENT_RATE_LIMIT_FLOOR_MAX_SECONDS=60 # FLOOR_MAX_SECONDS in deploy/docker/patches/rate_limit_backoff_floor.py
readonly PING_MODEL_LATENCY_ALLOWANCE_SECONDS=60
readonly CONNECTIVITY_PING_MAX_TIME_SECONDS=$((AGENT_API_CALLS_PER_TURN * (EVAL_LITELLM_NUM_RETRIES + 1) * EVAL_LITELLM_RETRY_AFTER_SECONDS + (AGENT_API_CALLS_PER_TURN - 1) * AGENT_RATE_LIMIT_FLOOR_MAX_SECONDS + PING_MODEL_LATENCY_ALLOWANCE_SECONDS))
# The connectivity ping is the deploy's own turn, not a person's. It goes
# through the inject door, which the gateway deliberately leaves out of the
# chat-message count, and the bridge marks the turn it relays as a relay, so it
# stays out of chatMessagesInboundTotal and does not move lastHumanActiveTime
# (deploy/docker/patches/apply_api_inbound_count.py).
CONNECTIVITY_OK="false"
CONNECTIVITY_GATEWAY_UIDS="$(gateway_pod_uids)"
CONNECTIVITY_REPLACEMENT_SEEN="false"
CONNECTIVITY_RUN="ci-connectivity-$(date +%s)"
# Every tunnel's turn gets its own conversation, the waited-out replacement's
# included: a retry on the same key would be answered from the earlier
# submission (the door's dedupe) and start no turn.
CONNECTIVITY_TUNNEL=0
: >"${CONNECTIVITY_PF_LOG}"
for ((attempt = 1; attempt <= CONNECTIVITY_ATTEMPTS; attempt++)); do
  # Kill any previous tunnel and start a fresh one; the log is appended so a
  # failure dump shows every attempt, not just the last.
  if [ -n "${PF_PID}" ]; then
    kill "${PF_PID}" 2>/dev/null || true
    wait "${PF_PID}" 2>/dev/null || true
  fi
  CONNECTIVITY_TUNNEL=$((CONNECTIVITY_TUNNEL + 1))
  echo "--- port-forward attempt ${attempt}/${CONNECTIVITY_ATTEMPTS} ---" >>"${CONNECTIVITY_PF_LOG}"
  PF_LOG_FROM=$(wc -l <"${CONNECTIVITY_PF_LOG}")
  env NAMESPACE="${NAMESPACE}" CR_NAME="${PLATFORM_AGENT_CR_NAME}" "${SCRIPT_DIR}/gateway-port-forward.sh" "${CONNECTIVITY_INJECT_PORT}" "${CONNECTIVITY_LOCAL_PORT}" >>"${CONNECTIVITY_PF_LOG}" 2>&1 &
  PF_PID=$!

  echo "Waiting for the inject door's port-forward on port ${CONNECTIVITY_LOCAL_PORT} (attempt ${attempt}/${CONNECTIVITY_ATTEMPTS})..."
  PF_UP="false"
  for ((pf_wait = 0; pf_wait < CONNECTIVITY_PF_READY_SECONDS; pf_wait++)); do
    # Up means this attempt's helper is alive and its port-forward is
    # forwarding on 127.0.0.1 itself: a port that answers for another
    # listener (or "localhost" resolving to another address) would get the
    # token, so the address is explicit everywhere.
    if kill -0 "${PF_PID}" 2>/dev/null \
      && grep -qF "Forwarding from 127.0.0.1:${CONNECTIVITY_LOCAL_PORT} " <<<"$(tail -n +"$((PF_LOG_FROM + 1))" "${CONNECTIVITY_PF_LOG}")" \
      && tcp_port_open "${CONNECTIVITY_LOCAL_PORT}"; then
      PF_UP="true"
      break
    fi
    kill -0 "${PF_PID}" 2>/dev/null || break
    sleep 1
  done

  # One turn (hack/ci-connectivity-ping.py): "ping" on a fresh conversation
  # per attempt, read until the task's terminal. It passes on a completed
  # terminal with a reply posted; its stderr is the attempt's failure reason.
  # The token goes by environment, never on a command line.
  HEALTH_RESP=""
  if [ "${PF_UP}" = "true" ]; then
    HEALTH_RESP="$(INJECT_TOKEN="${INJECT_TOKEN}" python3 "${SCRIPT_DIR}/ci-connectivity-ping.py" \
      --base "http://127.0.0.1:${CONNECTIVITY_LOCAL_PORT}" --conversation "${CONNECTIVITY_RUN}-${CONNECTIVITY_TUNNEL}" \
      --deadline "${CONNECTIVITY_PING_MAX_TIME_SECONDS}" --poll "${CONNECTIVITY_POLL_SECONDS}" 2>&1 || true)"
  fi

  if [[ "$HEALTH_RESP" == output:* ]]; then
    CONNECTIVITY_OK="true"
    break
  fi
  if [ "${PF_UP}" != "true" ]; then
    FAIL_REASON="the inject door's port-forward did not come up"
  elif [ -z "${HEALTH_RESP}" ]; then
    FAIL_REASON="empty response after port-forward drop"
  else
    FAIL_REASON="unexpected response: ${HEALTH_RESP}"
  fi
  if [ "${CONNECTIVITY_REPLACEMENT_SEEN}" = "false" ] && await_gateway_replacement "${CONNECTIVITY_GATEWAY_UIDS}" "the API connectivity check"; then
    CONNECTIVITY_REPLACEMENT_SEEN="true"
    echo "connectivity attempt ${attempt}/${CONNECTIVITY_ATTEMPTS} failed: ${FAIL_REASON}; the replacement is up, retrying without spending the attempt"
    attempt=$((attempt - 1))
    continue
  fi
  if [ "${attempt}" -lt "${CONNECTIVITY_ATTEMPTS}" ]; then
    echo "connectivity attempt ${attempt}/${CONNECTIVITY_ATTEMPTS} failed: ${FAIL_REASON}; respawning tunnel"
  else
    echo "connectivity attempt ${attempt}/${CONNECTIVITY_ATTEMPTS} failed: ${FAIL_REASON}"
  fi
done

kill "${PF_PID:-}" 2>/dev/null || true
trap deploy_exit EXIT

if [ "${CONNECTIVITY_OK}" = "true" ]; then
  echo "✓ The agent answered a turn through the inject door in $((SECONDS - STEP_START))s!"
else
  echo "ERROR: Platform Agent connectivity check (one turn through the inject door) failed after ${CONNECTIVITY_ATTEMPTS} attempts!"
  echo "Response received: ${HEALTH_RESP}"
  echo "=== Debug: Port Forward Log (tail) ==="
  tail -n 40 "${CONNECTIVITY_PF_LOG}" 2>/dev/null || true
  echo "=== Debug: Kubernetes Workloads in Namespace ${NAMESPACE} ==="
  kubectl get pods,svc -n "${NAMESPACE}" || true
  exit 1
fi

# ─── 7b. The Pub/Sub platform adapter pulls through the broker ───────────────
# The gateway Pod holds no Google credential, so the adapter's one path to a
# subscription is the broker's `/v1/pubsub/gcp/` relay, confined to the
# subscriptions the operator rendered from the AgentPlugin configs. This gate
# proves the whole chain on a real install: the plugin loads, the operator
# wired the relay URL and the subscription set, the broker admits the
# gateway's token on the route, and a pull reaches Pub/Sub on the broker's
# credential. It does not prove delivery: the pool projects carry no stockout
# topic, so Pub/Sub answers the pull with a 404 and the adapter logs a retry;
# the staging promotion's E2E suite, on an install that has the topic, is
# where a published alert is seen through. What this gate did catch is the
# failure that reached staging unnoticed: an adapter that pulls on a
# credential the gateway no longer holds never logs either marker.
STEP_START=$SECONDS
echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Verifying the Pub/Sub platform adapter pulls through the broker ==="
pubsub_relay_connected=false
for _ in $(seq "${PUBSUB_RELAY_READY_ATTEMPTS}"); do
  # `grep -F ... >/dev/null`, not `-q`: see the drift-detector gate in 6.
  if kubectl logs -n "${NAMESPACE}" "deployment/${AGENT_DEPLOYMENT_NAME}" -c "${PUBSUB_RELAY_GATEWAY_CONTAINER}" 2>/dev/null |
    grep -F "${PUBSUB_RELAY_ADAPTER_MARKER}" >/dev/null &&
    kubectl logs -n "${NAMESPACE}" "deployment/${CREDENTIAL_PROXY_DEPLOYMENT_NAME}" 2>/dev/null |
    grep -F "${PUBSUB_RELAY_BROKER_MARKER}" | grep -F "${PUBSUB_RELAY_BROKER_RULE}" >/dev/null; then
    pubsub_relay_connected=true
    break
  fi
  sleep "${PUBSUB_RELAY_READY_INTERVAL_SECONDS}"
done
if [[ "${pubsub_relay_connected}" != "true" ]]; then
  echo "ERROR: the Pub/Sub platform adapter did not pull through the credential broker on this install"
  echo "       (wanted '${PUBSUB_RELAY_ADAPTER_MARKER}' in the platform-agent container and"
  echo "        '${PUBSUB_RELAY_BROKER_MARKER}' with '${PUBSUB_RELAY_BROKER_RULE}' in the credential proxy)"
  kubectl get agentplugins -n "${NAMESPACE}" -o wide || true
  kubectl logs -n "${NAMESPACE}" "deployment/${AGENT_DEPLOYMENT_NAME}" -c "${PUBSUB_RELAY_GATEWAY_CONTAINER}" --tail="${PUBSUB_RELAY_DIAG_LOG_LINES}" 2>/dev/null | grep -i "pubsub" || true
  kubectl logs -n "${NAMESPACE}" "deployment/${CREDENTIAL_PROXY_DEPLOYMENT_NAME}" --tail="${PUBSUB_RELAY_DIAG_LOG_LINES}" 2>/dev/null | grep -i "pubsub" || true
  exit 1
fi
echo "✓ Pub/Sub platform adapter pulls through the broker, verified in $((SECONDS - STEP_START))s"

# ─── 7c. The agent has the plugins its image ships ────────────────────────────
# The entrypoint copies every plugin folder of the image into the home's
# plugins folder, and reports a copy that fails as a warning, not as a failed
# start. An agent whose copy failed on a new data volume therefore comes up
# Ready with none of them: no roster block, no onboarding hook, no chat
# metrics, no tool call audit. Every check above passes on it, and the cases
# can then grade an agent a release would not ship. So read the result, not
# the log: each plugin folder of the image must be in the home's folder. The
# pod read is the one the deploy hands to the eval: every roll of this script
# is over by here. An image folder with no plugin folder in it is a failed
# read, not a pass.
STEP_START=$SECONDS
echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Verifying the agent has the plugins its image ships ==="
shipped_plugins_read=false
shipped_plugins_missing=""
for _ in $(seq "${SHIPPED_PLUGINS_READ_ATTEMPTS}"); do
  # Prints the name of each image plugin folder the home's folder lacks, and
  # fails when the image folder holds no plugin folder at all.
  # shellcheck disable=SC2016 # the script is for the pod's shell, not this one
  if shipped_plugins_missing="$(kubectl exec -n "${NAMESPACE}" "deployment/${AGENT_DEPLOYMENT_NAME}" -c "${SHIPPED_PLUGINS_CONTAINER}" -- \
    sh -c 'seen=0; for d in "$1"/*/; do [ -d "$d" ] || continue; seen=1; n="$(basename "$d")"; [ -d "$2/$n" ] || echo "$n"; done; [ "$seen" = 1 ]' \
    sh "${SHIPPED_PLUGINS_IMAGE_DIR}" "${SHIPPED_PLUGINS_HOME_DIR}" 2>/dev/null)"; then
    shipped_plugins_read=true
    break
  fi
  sleep "${SHIPPED_PLUGINS_READ_INTERVAL_SECONDS}"
done
if [[ "${shipped_plugins_read}" != "true" ]]; then
  echo "ERROR: could not read the agent's plugin folders (${SHIPPED_PLUGINS_READ_ATTEMPTS} tries of kubectl exec in the ${SHIPPED_PLUGINS_CONTAINER} container),"
  echo "       or ${SHIPPED_PLUGINS_IMAGE_DIR} holds no plugin folder"
  # The read's own error, which the loop above keeps off the result.
  kubectl exec -n "${NAMESPACE}" "deployment/${AGENT_DEPLOYMENT_NAME}" -c "${SHIPPED_PLUGINS_CONTAINER}" -- ls -ldn "${SHIPPED_PLUGINS_IMAGE_DIR}" "${SHIPPED_PLUGINS_HOME_DIR}" || true
  kubectl get pods -n "${NAMESPACE}" || true
  exit 1
fi
if [[ -n "${shipped_plugins_missing}" ]]; then
  echo "ERROR: the agent runs without plugins its image ships: $(echo "${shipped_plugins_missing}" | tr '\n' ' ')"
  echo "       (each is a folder of ${SHIPPED_PLUGINS_IMAGE_DIR} that ${SHIPPED_PLUGINS_HOME_DIR} lacks; the entrypoint's copy failed)"
  kubectl exec -n "${NAMESPACE}" "deployment/${AGENT_DEPLOYMENT_NAME}" -c "${SHIPPED_PLUGINS_CONTAINER}" -- ls -ldn "${SHIPPED_PLUGINS_HOME_DIR}" 2>/dev/null || true
  exit 1
fi
echo "✓ The agent has the plugins its image ships, verified in $((SECONDS - STEP_START))s"

# ─── 7d. What the cluster's admission does to the rendered templates (advisory) ─
# The admission policies hold the dispatch Jobs and session pods the A2A stack
# creates to what the operator rendered. The cluster's own admission can rewrite
# those fields first: GKE Autopilot gives a safe-to-evict=false pod an
# extended-duration affinity and a 500m CPU floor, which the Job policy then
# refuses (#8140, #8143), and no case here creates a dispatch Job, so nothing
# else would see it, although this host is Autopilot. autopilot_dry_run.py
# server-side dry-runs the rendered fixtures here (nothing persists): the Job in
# the profiles namespace beside a PodTemplate of it, as the operator defaults
# the template the policy holds Jobs to, and reports any part the policy would
# refuse. Advisory: it never stops the
# deploy; its findings are in the job log and autopilot-dry-run.json.
STEP_START=$SECONDS
echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Dry-running the rendered templates against this cluster's admission (advisory) ==="
python3 "${SCRIPT_DIR}/autopilot_dry_run.py" --namespace "${NAMESPACE}" --profiles-namespace "${NAMESPACE}${PROFILES_NAMESPACE_SUFFIX}" --out "${DEPLOY_ARTIFACT_DIR}/autopilot-dry-run.json" || echo "note: the template dry-run did not complete; see above"
echo "✓ Template dry-run finished in $((SECONDS - STEP_START))s"

# ─── 7e. The tools the gateway's Hermes profiles offer the model (advisory) ───
# A model turn's tool list is built at request time, so a tool that drops out
# shows in no log and in no check above (#9065). agent_tool_surface.py asks the
# image's own Hermes, in the gateway's platform-agent container, for the
# api_server and cli routes' tool lists, the terminal requirement check, and
# which TERMINAL_* keys are set, once per home: the gateway's own (default),
# which the bridge's API turn and so the inject door run under, and the
# platform profile's, which its kanban workers read. Names only, no tool schema
# and no value. Advisory: it never stops the deploy. The reports, keyed by
# home, are platform-agent-tools.json in the artifacts.
STEP_START=$SECONDS
echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Reading the tools the gateway's Hermes profiles offer the model (advisory) ==="
agent_tool_surface_dir="$(mktemp -d)"
for agent_tool_surface_entry in "${AGENT_TOOL_SURFACE_HOMES[@]}"; do
  agent_tool_surface_label="${agent_tool_surface_entry%%=*}"
  agent_tool_surface_home="${agent_tool_surface_entry#*=}"
  # Bounded: the read imports the gateway's plugins in the live pod, and a hang
  # there must not hold the deploy. Its stderr (Hermes prints import errors with
  # their text) stays out of the job log; only the marked report line is kept,
  # and the result is judged by that line, not by the pipeline's status, so a
  # report printed before a timeout still counts.
  # shellcheck disable=SC2016 # the script is for the pod's shell, not this one
  timeout "${AGENT_TOOL_SURFACE_TIMEOUT_SECONDS}" kubectl exec -i -n "${NAMESPACE}" "deployment/${AGENT_DEPLOYMENT_NAME}" -c "${SHIPPED_PLUGINS_CONTAINER}" -- \
    sh -c 'cd "$1" && HERMES_HOME="$2" "$3" -' sh "${AGENT_TOOL_SURFACE_HERMES_DIR}" "${agent_tool_surface_home}" "${AGENT_TOOL_SURFACE_PYTHON}" \
    < "${SCRIPT_DIR}/agent_tool_surface.py" 2>/dev/null | sed -n "s/^${AGENT_TOOL_SURFACE_MARKER}//p" | tail -n 1 > "${agent_tool_surface_dir}/${agent_tool_surface_label}.json" || true
  if [ ! -s "${agent_tool_surface_dir}/${agent_tool_surface_label}.json" ]; then
    rm -f "${agent_tool_surface_dir}/${agent_tool_surface_label}.json"
    echo "note: the ${agent_tool_surface_label} home's tool list could not be read (kubectl exec failed, timed out after ${AGENT_TOOL_SURFACE_TIMEOUT_SECONDS}s, or printed no report)"
  fi
done
python3 -c 'import json, os, sys
d = sys.argv[1]
reports = {}
for name in sorted(os.listdir(d)):
    label = name[:-len(".json")]
    try:
        reports[label] = json.load(open(os.path.join(d, name)))
    except ValueError:
        print("note: the %s home'"'"'s tool report did not parse" % label)
json.dump(reports, open(sys.argv[2], "w"), sort_keys=True)
for label, r in sorted(reports.items()):
    routes = r.get("routes", {})
    print("Tools offered (%s home): " % label + "; ".join("%s terminal=%s (%d tools)" % (k, v.get("terminal"), len(v.get("tools", []))) for k, v in sorted(routes.items()))
          + "; terminal requirements=%s, backend=%s" % (r.get("terminal_requirements"), r.get("terminal_backend"))
          + ("" if r.get("config_loaded", True) else "; Hermes config did not load")
          + ("; error=%s" % r["error"] if "error" in r else ""))' "${agent_tool_surface_dir}" "${DEPLOY_ARTIFACT_DIR}/platform-agent-tools.json" 2>/dev/null || echo "note: the tool reports could not be merged; see the job log above"
rm -rf "${agent_tool_surface_dir}"
echo "✓ Tool read finished in $((SECONDS - STEP_START))s"

TOTAL_DURATION=$((SECONDS - START_TIME))
echo "=== [$(date -u +'%Y-%m-%dT%H:%M:%SZ')] Deployment Ready in Namespace: ${NAMESPACE} (Total Duration: ${TOTAL_DURATION}s) ==="
