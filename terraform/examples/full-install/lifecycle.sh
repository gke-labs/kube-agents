#!/usr/bin/env bash
#
# Makes `apply` and `destroy` repeatable for this composition.
#
# Several things in this stack are not symmetric — applying them is not the
# inverse of destroying them — and every one of them turns the second `terraform
# apply` of a project's life into a failure. Terraform cannot express any of
# them, so they live here rather than in a README telling you to remember them:
#
#   1. Cloud KMS key rings and crypto keys CANNOT be deleted, ever. `terraform
#      destroy` drops them from state and leaves them in the project, so the next
#      apply fails with a 409 — and worse, destroying the crypto key SCHEDULES ITS
#      VERSIONS for destruction, so even an imported key cannot encrypt and the
#      cluster refuses to come back. `destroy` forgets them from state first so
#      Terraform never touches them; `adopt-kms` imports them back and restores
#      any version a bare `terraform destroy` already scheduled. The key's grant
#      to the GKE service agent is forgotten with them: the installs in the
#      project that use the same key (same names, same region) share that one
#      grant, so destroying it would cut off the other clusters.
#   2. The PlatformAgent CR carries a finalizer only the operator can clear, and
#      `terraform destroy` removes the CR and the operator together. The chart's
#      pre-delete hook handles the ordinary case; this deletes the CR up front so
#      the hook is a fast no-op, and force-clears the finalizer if the operator is
#      already gone or wedged.
#   3. A GKE BackupPlan cannot be deleted while it still owns backups.
#   4. The cluster is created with deletion_protection = true, which a destroy
#      cannot override on its own — the attribute has to be applied as false first.
#   5. A Pub/Sub topic or subscription that already exists makes the create 409.
#      Reachable on a FIRST install too: configuring the Chat app in the Cloud
#      console creates the topic before the installer ever runs. `adopt_pubsub`
#      imports whichever of the two is already there before applying.
#   6. The agent GSA (account_id) is ForceNew. A lost agent_service_account_id
#      override in install.env resolves back to the default name and plans a
#      destructive replacement under -auto-approve. `guard_gsa_identity` refuses
#      the apply before Terraform runs. The release namespace is ForceNew the
#      same way; `guard_release_namespace` refuses a move on apply and destroy.
#      So is the Standard cluster's initial_node_count, which standard_node_count
#      feeds and a `TF_VAR_standard_node_count` line in install.env reaches;
#      `guard_standard_node_count` refuses a changed count on apply. The two
#      Standard pools' machine type and boot disk are not ForceNew, but a
#      change to them recreates every node of the pool in place, and the
#      sizing inputs that decide them (sizing_profile, standard_*, gvisor_*)
#      reach the apply as `TF_VAR_` lines too: a lost line resolves the small
#      profile and shrinks a fleet host's nodes under -auto-approve.
#      `guard_node_pool_shape` refuses an apply whose resolved shape differs
#      from the pool in state unless a sizing input names the change: the
#      pool's own explicit input, or, for an attribute no explicit input
#      decided at the last apply, a profile other than the one that apply
#      recorded (two root outputs), since a kept profile names none and a
#      changed one names nothing about an attribute an explicit line set.
#      The gVisor pool can also be dropped outright: a run whose
#      enable_gvisor_node_pool comes out false plans its destruction.
#      `guard_gvisor_pool_teardown` refuses that unless
#      KUBEAGENTS_ALLOW_NODE_POOL_DESTROY=true says it is meant.
#   7. A state left by an interrupted install can hold the cluster's CMEK
#      entries next to a create_cluster that the retry computes as false, and
#      the module then plans their destruction. `forget_unmanaged_cluster_kms`
#      drops them from state first; adopt_kms brings them back when the state
#      creates a cluster again. `guard_cluster_ownership` refuses the other
#      shape, a create over a cluster that already exists.
#   8. The CMEK key ring and crypto key names are ForceNew as well, and the
#      installer writes them into terraform.tfvars from install.env. A changed
#      or lost GKE_DB_KMS_KEYRING / GKE_DB_KMS_KEY on a Terraform-created
#      cluster plans the key's replacement and schedules the live key's
#      versions for destruction under -auto-approve. `guard_kms_identity`
#      refuses the apply first.
#   9. The drift detector's Log Router sink, drift-audit topic and subscription
#      take one fixed default name per project while state is kept per cluster,
#      so a second install in a project meets all three already there. Importing
#      them hands this state whichever install owns them, and a subscription
#      with two readers has its records SPLIT between them, so each install
#      reports about half the project's drift until one teardown deletes the
#      three for both. `guard_drift_adoption` refuses the apply instead.
#  10. Cloud KMS 403s some requests for a few minutes after a project's first
#      enablement, which this composition (or the installer just before it)
#      performs in the same apply that creates the key ring and key. The apply
#      stops there, sometimes with the resource created and tainted, and a bare
#      re-run replaces it and 409s (1 again). An approved `apply` (-auto-approve,
#      which the front doors and CI pass) retries on that message after a wait,
#      untainting first (`adopt_kms`); an unapproved `apply` at a terminal
#      runs once, and its re-run untaints the same way.
#      KMS_API_PROPAGATION_ATTEMPTS and KMS_API_PROPAGATION_WAIT_SECONDS size it.
#
# Usage:
#   ./lifecycle.sh apply    [extra terraform args...]
#   ./lifecycle.sh plan     [extra terraform args...]
#   ./lifecycle.sh destroy  [extra terraform args...]
#   ./lifecycle.sh adopt-kms
#   ./lifecycle.sh teams-backend
#
# `plan` reports what an apply would change and touches nothing — no state lock,
# no state bucket creation, no adoption imports. Pass -detailed-exitcode to get
# 0 for "in sync" and 2 for "there are changes".
#
# `teams-backend` prints one line: the value the resolved extra_helm_values
# gives the chart's platformAgent.integration.teams.backend, empty when it
# gives none. It reads the configuration and the variables, makes no state
# bucket and changes no resource. upgrade.sh asks it before a full upgrade
# applies the new CRDs, with the -var and -var-file words of
# TF_CLI_ARGS_apply in TF_CLI_ARGS_console.
#
# `plan`, `apply` and `destroy` hide helm_release's `metadata` block, and the
# release values in the helm provider's error diagnostics, which may contain
# secrets, from Terraform's output; an asking `apply` at a terminal keeps its
# prompt (its diagnostics are still filtered). A raw `terraform` run prints them.
#
# Remote state (opt-in): set KUBE_AGENTS_STATE_BUCKET to a GCS bucket name, or
# to "auto" for <project_id>-kube-agents-tfstate. On `apply` and `destroy` the
# bucket is created if missing (versioned, uniform access); `plan` creates
# nothing and fails instead, per its read-only contract above. A gitignored
# backend_override.tf points Terraform at gs://<bucket>/<KUBE_AGENTS_STATE_PREFIX,
# default kube-agents/<cluster_name>>. Unset, state stays local as before.
# Every input is read through that state (tfvar); a transient backend answer
# (429/5xx, a dropped connection) is asked again, STATE_BACKEND_ATTEMPTS (4)
# times STATE_BACKEND_WAIT_SECONDS (15) apart.
#
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"

log()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m warn\033[0m %s\n' "$*" >&2; }

# The repository's install defaults, for what this script has to agree on with
# the front doors and cannot read from terraform.tfvars: where the state lives
# (the bucket a KUBE_AGENTS_STATE_BUCKET of "auto" derives and the prefix under
# it) and the agent GSA's default name, which a hand-written tfvars leaves
# null. The composition sources its modules from ../../modules, so this script
# already runs only inside the repository, and the file is three levels up for
# the same reason installer_common.sh finds it two up. Sourced without `set -a`,
# as everywhere: defaults, not the install's configuration.
INSTALL_DEFAULTS_FILE="${KUBE_AGENTS_INSTALL_DEFAULTS:-../../../install.defaults.env}"
if [[ -r "$INSTALL_DEFAULTS_FILE" ]]; then
  # shellcheck source=../../../install.defaults.env
  . "$INSTALL_DEFAULTS_FILE"
else
  warn "cannot find the install defaults at ${INSTALL_DEFAULTS_FILE}; they ship with the repository (or point KUBE_AGENTS_INSTALL_DEFAULTS at a copy)."
  return 1 2>/dev/null || exit 1
fi

# gke_dns_endpoint_flag: whether a given cluster is reached over its IP or its
# DNS control-plane endpoint. Three levels up like the defaults above, and
# resolved the same way, since this script runs only inside the repository.
#
# This is the composition's one dependency on scripts/installer/. The helper is
# deliberately free of that directory's state file and print helpers so it can
# be sourced from anywhere — hack/ci-env.sh and scripts/release/common.sh
# already do — and teardown has to reach a cluster over the same endpoint the
# install used. A local copy of the predicate would be the alternative, and it
# would drift.
#
# Absent, a stub keeps the pre-helper command rather than stopping the run: the
# defaults above decide what gets applied, while this only picks an endpoint to
# dial, and a teardown is the worst place to refuse over the difference.
GKE_DNS_ENDPOINT_HELPER="../../../scripts/installer/gke_dns_endpoint.sh"
if [[ -r "$GKE_DNS_ENDPOINT_HELPER" ]]; then
  # shellcheck source=../../../scripts/installer/gke_dns_endpoint.sh
  . "$GKE_DNS_ENDPOINT_HELPER"
else
  warn "cannot find the control-plane endpoint helper at ${GKE_DNS_ENDPOINT_HELPER}; reaching clusters over their IP endpoint."
  gke_dns_endpoint_flag() { GKE_DNS_ENDPOINT_FLAG=""; }
fi

# Remote state, opt-in. The composition ships no backend block — a hand-driven
# example works fine on local state — but an installer-driven one cannot:
# install.sh may run from a disposable clone, and uninstall.sh and upgrade.sh
# clone fresh temporary directories, so state left on disk is state lost. With
# KUBE_AGENTS_STATE_BUCKET set, this writes a gitignored backend override
# (backend_override.tf) pointing at a GCS bucket and creates the bucket if it
# does not exist — versioned, uniform bucket-level access, in the install's
# region. "auto" derives the bucket name as <project_id>-kube-agents-tfstate;
# the prefix defaults to kube-agents/<cluster_name> so two installs in one
# project do not collide. Without the variable nothing here runs and local
# state behaves exactly as before.
BACKEND_OVERRIDE_FILE="backend_override.tf"

# The second import-time override, written into the scope resolver module's
# directory — the path main.tf sources the module from — for the duration of
# each terraform import; with_override below says why and what it pins.
readonly SCOPE_RESOLVER_MODULE_DIR="../../modules/kube-agents-scope-resolver"
readonly SCOPE_OVERRIDE_FILE="$SCOPE_RESOLVER_MODULE_DIR/scope_resolver_lifecycle_override.tf"

# State addresses the guards below read. The cluster has three spellings:
# one per mode, plus the index-less autopilot address a state predating the
# mode switch still carries until its first plan renames it.
readonly STANDARD_CLUSTER_ADDRESS="module.gke_cluster.google_container_cluster.standard[0]"
# The gVisor pool, the other resource whose node shape the sizing inputs
# decide; guard_node_pool_shape reads both.
readonly GVISOR_POOL_ADDRESS="module.gke_cluster.google_container_node_pool.gvisor[0]"
# The node_config attributes the sizing inputs set on each pool, spelled as
# the module's inputs and outputs spell them (<pool>_<attribute>). A change
# to any of them is an in-place update GKE carries out by recreating every
# node of the pool.
NODE_POOL_SHAPE_ATTRS=(machine_type disk_size_gb disk_type)
readonly NODE_POOL_SHAPE_ATTRS
CLUSTER_ADDRESSES=(
  "module.gke_cluster.google_container_cluster.autopilot[0]"
  "$STANDARD_CLUSTER_ADDRESS"
  "module.gke_cluster.google_container_cluster.autopilot"
)
readonly CLUSTER_ADDRESSES
# The cluster's CMEK resources, every one of which the gke-cluster module
# manages only alongside a cluster it creates. The ring and the key are named
# on their own because adopt_kms imports them and guard_kms_identity reads
# them; the other two ride along in the list (forget_kms says why).
readonly CLUSTER_KMS_KEYRING_ADDRESS="module.gke_cluster.google_kms_key_ring.gke_keyring[0]"
readonly CLUSTER_KMS_KEY_ADDRESS="module.gke_cluster.google_kms_crypto_key.gke_key[0]"
CLUSTER_KMS_ADDRESSES=(
  "$CLUSTER_KMS_KEY_ADDRESS"
  "$CLUSTER_KMS_KEYRING_ADDRESS"
  "module.gke_cluster.google_kms_crypto_key_iam_member.gke_kms_binding[0]"
  "module.gke_cluster.google_project_service_identity.gke_service_agent[0]"
)
readonly CLUSTER_KMS_ADDRESSES
# The token minter's signing key ring and key, adopted and forgotten the same
# way (KMS cannot delete either).
readonly MINTER_KMS_KEYRING_ADDRESS="module.github_minter[0].google_kms_key_ring.minter"
readonly MINTER_KMS_KEY_ADDRESS="module.github_minter[0].google_kms_crypto_key.minter"
# What "the minter's signing key is not there" looks like coming back from
# gcloud, as against "the guard could not ask". NOT_FOUND is the key ring or key
# itself missing. The other two are Cloud KMS not being enabled on the project,
# which on a first apply says the same thing: main.tf enables cloudkms in the
# very apply guard_minter_key runs ahead of, so a fresh project answers
# SERVICE_DISABLED where an established one answers NOT_FOUND. Same shape as
# GCS_OBJECT_ABSENT_PATTERN in scripts/installer/installer_common.sh.
readonly MINTER_KEY_ABSENT_PATTERN='NOT_FOUND|SERVICE_DISABLED|has not been used in project'
# Cloud KMS answers some requests with 403 "Google Cloud KMS API has not been
# used in project <n> before or it is disabled" for a few minutes after a
# project's FIRST enablement -- which is the enablement main.tf performs in the
# same apply that creates the key ring and key. It is not a fixed delay:
# measured on two fresh projects, a crypto key create failed 4s and 82s after
# the enablement returned while a retry at 37s passed, so the answer depends on
# which frontend takes the request, and a timer between the two resources does
# not close it. The google provider (7.46) retries no 403 of this shape, and
# re-enabling an API a project has used before does not reproduce it, so only
# a project's first install pays. run_apply therefore retries the apply --
# which continues where the failed one stopped -- when it failed on exactly this
# message, after a wait, up to the attempt budget; both knobs are environment
# overrides so a test runs with no wait. The read-back of a create that
# succeeded can be the request that fails, which leaves the resource tainted,
# and adopt_kms untaints it before the next attempt (see there). An ERE, for
# grep -E: the API has been named "Google Cloud KMS API" and "Cloud Key
# Management Service (KMS) API" in this message, and both end the same way.
readonly KMS_API_PROPAGATION_PATTERN='KMS\)? API has not been used in project'
KMS_API_PROPAGATION_ATTEMPTS="${KMS_API_PROPAGATION_ATTEMPTS:-5}"
KMS_API_PROPAGATION_WAIT_SECONDS="${KMS_API_PROPAGATION_WAIT_SECONDS:-60}"
# What the state backend says when it is briefly unavailable. Every tfvar read
# below is a `terraform console` that opens the remote state, and the pre-apply
# guards make some fifty of them, so one Cloud Storage blip has fifty chances
# to end an apply before it starts: the promotion pipeline's provision died on
# a 503 "Authentication backend unavailable" reading var.drift_pubsub_sink
# (kube-agents#5349). An ERE, for grep -E, naming only what a second request
# can change: the 429 and 5xx codes in the three spellings they arrive in (the
# GCS JSON body, `googleapi: Error N`, and `googleapi: got HTTP response code
# N with body:` -- the last also fronts the HTML pages the Google front end
# serves for a 502), and a connection that dropped or timed out. A 403, a
# missing bucket and a held lock (a 412) read the same the second time and
# are not here. Both knobs are environment overrides so a test runs with no
# wait; like the KMS pair above, neither is validated.
readonly STATE_BACKEND_TRANSIENT_PATTERN='"code": ?(429|500|502|503|504)|"status": ?"(UNAVAILABLE|RESOURCE_EXHAUSTED|INTERNAL|DEADLINE_EXCEEDED)"|googleapi: (Error|got HTTP response code) (429|500|502|503|504)|connection (reset by peer|refused)|TLS handshake timeout|i/o timeout|context deadline exceeded|unexpected EOF|server sent GOAWAY|stream error: .*INTERNAL_ERROR'
STATE_BACKEND_ATTEMPTS="${STATE_BACKEND_ATTEMPTS:-4}"
STATE_BACKEND_WAIT_SECONDS="${STATE_BACKEND_WAIT_SECONDS:-15}"
# Where run_apply keeps the apply's output for that grep; set per run.
APPLY_OUTPUT_FILE=""
# What Terraform prints when it is interrupted: it traps SIGINT, cancels the
# walk, prints the diagnostics it had collected -- a 403 among them, if one
# had landed -- and exits 1 like any failed apply. run_apply reads this line
# as the operator's decision and retries nothing after it.
readonly TERRAFORM_INTERRUPT_PATTERN='^(Interrupt received|Two interrupts received)'
# The release has a count (install_helm_releases). A state from before it holds
# the unindexed address until the next apply runs the moved block in main.tf,
# and the guards below run before that apply, so they look for both.
readonly HELM_RELEASE_ADDRESS="helm_release.kube_agents[0]"
readonly HELM_RELEASE_LEGACY_ADDRESS="helm_release.kube_agents"
readonly CERT_MANAGER_RELEASE_ADDRESS="helm_release.cert_manager[0]"
# The releases' own `timeout = 600` in main.tf, for the uninstall that runs ahead of terraform destroy.
readonly HELM_UNINSTALL_TIMEOUT="10m"
readonly AGENT_GSA_ADDRESS="module.kube_agents_iam.google_service_account.agent"
readonly CHAT_TOPIC_ADDRESS="module.chat_pubsub[0].google_pubsub_topic.chat_events[0]"
readonly CHAT_TOPIC_LEGACY_ADDRESS="module.chat_pubsub[0].google_pubsub_topic.chat_events"
readonly CHAT_SUBSCRIPTION_ADDRESS="module.chat_pubsub[0].google_pubsub_subscription.chat_events[0]"
readonly CHAT_SUBSCRIPTION_LEGACY_ADDRESS="module.chat_pubsub[0].google_pubsub_subscription.chat_events"
readonly STATE_LOCK_MESSAGE_PATTERN='(Acquiring|Releasing) state lock\.'
# What `terraform output -raw <name>` prints when the state records other
# outputs but not that one: the shape of a state from before the output was
# declared. tf_recorded_output reads it as "not recorded"; a state with no
# output at all exits 0 and prints nothing, which reads the same way.
readonly OUTPUT_NOT_RECORDED_PATTERN='Output "[^"]*" not found|could not be found in the state'
# The drift-pubsub module's three resources. Like the stockout trio, these are
# NOT adopted -- guard_drift_adoption refuses an apply that would import them,
# and says there why. Their names are read from the composition's
# drift_pubsub_topic, drift_pubsub_subscription and drift_pubsub_sink
# variables, which main.tf passes to the module, so the name checked is always
# the name this state would create.
readonly DRIFT_TOPIC_ADDRESS="module.drift_pubsub[0].google_pubsub_topic.drift_audit"
readonly DRIFT_SUBSCRIPTION_ADDRESS="module.drift_pubsub[0].google_pubsub_subscription.drift_audit"
readonly DRIFT_SINK_ADDRESS="module.drift_pubsub[0].google_logging_project_sink.drift_audit"
# The stockout trio. Like the drift trio, these are NOT adopted --
# guard_stockout_adoption refuses an apply that would import them, and says
# there why.
readonly STOCKOUT_TOPIC_ADDRESS="google_pubsub_topic.stockout_alerts[0]"
readonly STOCKOUT_SUBSCRIPTION_ADDRESS="google_pubsub_subscription.stockout_alerts[0]"
readonly STOCKOUT_SINK_ADDRESS="google_logging_project_sink.stockout_alerts[0]"

# Every Pub/Sub subscription this composition can manage, as
# "<enable flag>|<state address>|<name variable>|<topic variable>|<what a
# recreate drops>|<install.env name key>|<install.env topic key>".
#
# The install.env keys are empty for the drift and stockout trios on purpose:
# install.env.example carries CHAT_TOPIC_NAME and CHAT_SUB_NAME and nothing for
# the other four, so subscription_name_advice points those at the TF_VAR_
# passthrough instead of naming a key that does not exist.
readonly GUARDED_SUBSCRIPTIONS=(
  "enable_google_chat|$CHAT_SUBSCRIPTION_ADDRESS|chat_subscription_name|chat_topic_name|unacknowledged Google Chat events|CHAT_SUB_NAME|CHAT_TOPIC_NAME"
  "enable_google_chat|$CHAT_SUBSCRIPTION_LEGACY_ADDRESS|chat_subscription_name|chat_topic_name|unacknowledged Google Chat events|CHAT_SUB_NAME|CHAT_TOPIC_NAME"
  "enable_drift_pubsub|$DRIFT_SUBSCRIPTION_ADDRESS|drift_pubsub_subscription|drift_pubsub_topic|unacknowledged GKE audit records, the out-of-band changes the drift detector exists to report||"
  "enable_stockout_investigator|$STOCKOUT_SUBSCRIPTION_ADDRESS|stockout_pubsub_subscription|stockout_pubsub_topic|unacknowledged stockout alerts||"
)

# The drift and stockout trios their adoption guards check, as
# "<state address>|<name variable>|<gcloud group>|<what to call it>". The
# gcloud group is the whole command noun, so `gcloud $group describe <name>`
# and `gcloud $group delete <name>` are both it plus a verb -- the three
# resources differ in their group and in nothing else the guard needs.
readonly DRIFT_ADOPTION_TARGETS=(
  "$DRIFT_TOPIC_ADDRESS|drift_pubsub_topic|pubsub topics|Pub/Sub topic"
  "$DRIFT_SUBSCRIPTION_ADDRESS|drift_pubsub_subscription|pubsub subscriptions|Pub/Sub subscription"
  "$DRIFT_SINK_ADDRESS|drift_pubsub_sink|logging sinks|Log Router sink"
)
readonly STOCKOUT_ADOPTION_TARGETS=(
  "$STOCKOUT_TOPIC_ADDRESS|stockout_pubsub_topic|pubsub topics|Pub/Sub topic"
  "$STOCKOUT_SUBSCRIPTION_ADDRESS|stockout_pubsub_subscription|pubsub subscriptions|Pub/Sub subscription"
  "$STOCKOUT_SINK_ADDRESS|stockout_pubsub_sink|logging sinks|Log Router sink"
)
# The `terraform import` id for each of them, printed in the guard's recovery
# advice. All three take projects/<project>/<collection>/<name>, and the
# collection is the last word of the gcloud group above -- topics,
# subscriptions, sinks -- so the array needs no fourth spelling of it.
readonly DRIFT_IMPORT_ID_FORMAT='projects/%s/%s/%s'
readonly K8S_LABEL_VALUE_MAX_LENGTH=63
# What the `teams-backend` subcommand evaluates: the value extra_helm_values
# gives the chart's platformAgent.integration.teams.backend, or "" when the
# variable is not an object or has no such key.
readonly TEAMS_BACKEND_EXPR='try(var.extra_helm_values.platformAgent.integration.teams.backend, "")'

#
# One argument, "readonly", suppresses the bucket creation for `plan`. A plan
# is meant to report on an install without changing anything about it, and a
# plan that creates the state bucket has both changed the project and answered
# the wrong question — an empty bucket plans the whole composition as new,
# which reads as total drift when the truth is that this is not the install's
# backend at all.
ensure_backend() {
  local mode="${1:-}"
  [[ -n "${KUBE_AGENTS_STATE_BUCKET:-}" ]] || return 0

  # project/cluster/location come from tfvars, which terraform console only
  # serves from an initialized directory — so init once without a backend
  # before the backend can be described.
  terraform init -backend=false -input=false >/dev/null || {
    warn "terraform init -backend=false failed; run it by hand to see why"
    exit 1
  }

  local project bucket prefix region
  project=$(tfvar project_id)
  bucket="$KUBE_AGENTS_STATE_BUCKET"
  # The same derivation as installer_common.sh's tf_state_bucket, from the same
  # two defaults, so the front doors and a hand-driven run name one bucket.
  [[ "$bucket" == "$DEFAULT_KUBE_AGENTS_STATE_BUCKET" ]] && bucket="${project}${DEFAULT_TF_STATE_BUCKET_SUFFIX}"
  prefix="$(state_prefix)"
  # The bucket lives where the cluster does; strip a zone suffix to its region.
  region=$(sed -E 's/-[a-z]$//' <<<"$(tfvar location)")

  if ! gcloud storage buckets describe "gs://$bucket" --project "$project" >/dev/null 2>&1; then
    if [[ "$mode" == "readonly" ]]; then
      warn "no Terraform state bucket at gs://$bucket — nothing has ever been applied here,"
      warn "or KUBE_AGENTS_STATE_BUCKET/KUBE_AGENTS_STATE_PREFIX name a different install."
      exit 1
    fi
    log "creating Terraform state bucket gs://$bucket in $region (versioned, uniform access)"
    gcloud storage buckets create "gs://$bucket" --project "$project" \
      --location "$region" --uniform-bucket-level-access >/dev/null
    # Versioning is what makes a corrupted or mistakenly-overwritten state
    # recoverable; a state bucket without it is a single point of failure.
    gcloud storage buckets update "gs://$bucket" --versioning >/dev/null
  fi

  local desired
  desired=$(printf 'terraform {\n  backend "gcs" {\n    bucket = "%s"\n    prefix = "%s"\n  }\n}\n' \
    "$bucket" "$prefix")
  if [[ ! -f "$BACKEND_OVERRIDE_FILE" ]] || [[ "$(cat "$BACKEND_OVERRIDE_FILE")" != "$desired" ]]; then
    printf '%s' "$desired" >"$BACKEND_OVERRIDE_FILE"
    log "state backend: gs://$bucket/$prefix"
    # -reconfigure, not -migrate-state: the installer path never has local
    # state worth carrying, and migrating whatever happens to sit in a reused
    # checkout into the bucket is how an unrelated experiment overwrites a
    # real install's state.
    terraform init -input=false -reconfigure >/dev/null || {
      warn "terraform init -reconfigure against gs://$bucket failed"
      exit 1
    }
  fi
}

# Where this install's state lives under the bucket. One spelling, shared by
# the backend override and the messages that tell an operator what to clear;
# installer_common.sh's tf_state_prefix derives the front doors' answer from
# the same default.
state_prefix() {
  echo "${KUBE_AGENTS_STATE_PREFIX:-${DEFAULT_TF_STATE_PREFIX_ROOT}/$(tfvar cluster_name)}"
}

# Runs before anything reads the configuration. init is idempotent and cheap
# when nothing changed, and skipping it is how a routine `git pull` that adds a
# module turns every subcommand below into a failure.
ensure_init() {
  log "initializing Terraform..."
  ensure_backend "${1:-}"
  terraform init -input=false >/dev/null || {
    warn "terraform init failed; run it by hand to see why"
    exit 1
  }
}

# Reads a resolved input variable. terraform console loads terraform.tfvars the
# same way apply does, so defaults and overrides are honoured without this script
# re-implementing Terraform's precedence rules.
#
# The error is printed rather than discarded. With stderr sent to /dev/null a
# failing console left an empty value, `set -e` killed the script on the
# assignment, and the run ended with no output whatsoever — which is exactly what
# an uninitialised module did before ensure_init existed.
#
# A variable nobody set and whose default is null -- agent_service_account_id
# in a hand-written tfvars -- prints as `tostring(null)` (a typed null; older
# releases print `null`, and an unset number or bool prints `tonumber(null)`
# or `tobool(null)`). Callers want "unset", not that spelling: read as a
# name, it made guard_gsa_identity refuse every apply whose tfvars left the
# variable alone, which is what broke the autopush deploys after #1309.
tfvar() { tf_expr "var.$1"; }

# A gke-cluster module output, by its name. console evaluates an output from
# the configuration alone when nothing in its expression needs the state,
# which is how guard_node_pool_shape reads the shape the module resolves from
# sizing_profile and the explicit inputs without this script carrying a copy
# of the profile table.
tf_module_output() { tf_expr "module.gke_cluster.$1"; }

# A transient answer from the state backend (STATE_BACKEND_TRANSIENT_PATTERN)
# is asked again, up to STATE_BACKEND_ATTEMPTS times with
# STATE_BACKEND_WAIT_SECONDS between them; any other failure, and a backend
# still down at the end of the budget, exits as before with the terraform
# error printed.
tf_expr() {
  local out value attempt=1
  while ! out=$(echo "$1" | terraform console 2>&1); do
    if ! grep -Eq "$STATE_BACKEND_TRANSIENT_PATTERN" <<<"$out" || [[ "$attempt" -ge "$STATE_BACKEND_ATTEMPTS" ]]; then
      printf '%s\n' "$out" >&2
      warn "could not evaluate $1 (see the terraform error above)"
      if [[ "$attempt" -gt 1 ]]; then
        warn "this was attempt $attempt of $STATE_BACKEND_ATTEMPTS; the state backend answered a transient error before it. If this error is one too, wait a minute and run it again."
      fi
      exit 1
    fi
    attempt=$((attempt + 1))
    warn "the state backend answered a transient error reading $1 ($(grep -Eo "$STATE_BACKEND_TRANSIENT_PATTERN" <<<"$out" | head -n1)); waiting ${STATE_BACKEND_WAIT_SECONDS}s, then asking again (attempt $attempt of $STATE_BACKEND_ATTEMPTS)"
    sleep "$STATE_BACKEND_WAIT_SECONDS"
  done
  value=$(printf '%s\n' "$out" | grep -vE "$STATE_LOCK_MESSAGE_PATTERN" | grep -v '^[[:space:]]*$' | tail -1 | tr -d '"')
  case "$value" in
    null | "tostring(null)" | "tonumber(null)" | "tobool(null)") value="" ;;
  esac
  printf '%s\n' "$value"
}

# A root output of this composition as the last apply recorded it, by name.
# Root outputs persist in state where a module's do not, which is how
# guard_node_pool_shape reads the sizing_profile the pools were last applied
# under. Empty when the state does not record the output (one from before it
# was declared, or one with no output at all); any other failure is the
# backend's and fatal, as tf_expr's is, so a profile is never read as a
# first setting because the state could not be read.
#
# stderr is captured apart from the value rather than merged into it, as
# guard_minter_key reads gcloud: `-raw` prints the value alone on stdout, and
# anything Terraform writes to stderr on a read that still exits 0 -- TF_LOG
# set in the operator's shell, a provider or backend warning -- would
# otherwise be read back as part of the recorded profile, which the guard
# compares whole, so a kept profile would read as a changed one and the
# refusal it exists for would be skipped.
tf_recorded_output() {
  local out err_file read_rc=0 read_err
  err_file=$(mktemp)
  out=$(terraform output -no-color -raw "$1" 2>"$err_file") || read_rc=$?
  read_err=$(cat "$err_file")
  rm -f "$err_file"
  if [[ $read_rc -eq 0 ]]; then
    printf '%s\n' "$out"
    return 0
  fi
  if grep -qE "$OUTPUT_NOT_RECORDED_PATTERN" <<<"$read_err"; then
    printf '\n'
    return 0
  fi
  printf '%s\n' "$read_err" >&2
  warn "could not read output $1 from the state (see the terraform error above)"
  exit 1
}

# The state list is read once and matched in memory. Piping it straight into
# `grep -q` looks equivalent but is not: grep exits at the first match, terraform
# dies of SIGPIPE, and `set -o pipefail` reports the whole pipeline as failed — so
# an address that IS in state reads as absent purely because it sorts early.
#
# Read once per run and reused: every guard calls load_state, and a state list
# is a backend round-trip each time. Anything that writes state -- import,
# state rm, the targeted apply -- calls state_changed first, so the next
# load_state reads again rather than trusting a snapshot it just invalidated.
STATE_LIST=""
STATE_LIST_FRESH=false
load_state() {
  [[ "$STATE_LIST_FRESH" == "true" ]] && return 0
  STATE_LIST=$(terraform state list 2>/dev/null || true)
  STATE_LIST_FRESH=true
}
state_changed() { STATE_LIST_FRESH=false; }
in_state() { grep -Fxq "$1" <<<"$STATE_LIST"; }

# The tainted instances, for adopt_kms alone, which is why this is a second
# read rather than part of load_state: `state list` does not mark them,
# `state show` would be a round-trip per address, and `terraform show` prints
# each tainted instance's header as "# <address>: (tainted)" -- one call,
# parsed into a list, never printed (the output carries the whole state,
# helm_release values included), and paid only by the one caller that acts on
# it. `show` loads every provider's schema, which `state list` does not, so it
# can fail where the list succeeded; said out loud, because an empty list here
# means a tainted key ring or key goes to the replacement adopt_kms exists to
# prevent. Whatever it printed before failing is kept: a header that was read
# is a taint that is real. An empty state is "No state." and exit 0, not a
# failure. Read at the first key ring or key found in state and once per
# adopt_kms, which keeps its own flag for that, so a fresh project never
# pays it and nothing here needs a cache.
TAINTED_LIST=""
load_tainted() {
  if ! TAINTED_LIST=$(terraform show -no-color 2>/dev/null | sed -n 's/^# \(.*\): (tainted)$/\1/p'); then
    warn "could not read the state for tainted resources (terraform show failed); a tainted CMEK key ring or key, if any, will be planned for replacement"
  fi
}
in_tainted() { grep -Fxq "$1" <<<"$TAINTED_LIST"; }

# The recorded value of a string attribute of a resource in state, for the
# guards that compare it against the configuration. `head -1` keeps the
# resource's own attribute when a nested block repeats the name (a key's
# `name` before its `primary` version's): terraform state show prints the
# top-level attributes first.
state_attr() {
  terraform state show -no-color "$1" 2>/dev/null |
    sed -n "s/^ *$2 *= *\"\([^\"]*\)\".*/\1/p" | head -1
}

# The same for a number attribute, which state show prints bare
# (`initial_node_count = 1`); state_attr's pattern wants the quotes a string
# carries and would read it as absent.
state_number_attr() {
  terraform state show -no-color "$1" 2>/dev/null |
    sed -n "s/^ *$2 *= *\([0-9][0-9]*\) *$/\1/p" | head -1
}

# The recorded value, string or number, of an attribute inside a resource's
# first node_config block, for guard_node_pool_shape. Scoped to the block
# because the cluster resource repeats the names: cluster_autoscaling's
# auto_provisioning_defaults carries a disk_type of its own, and the
# node_pool block repeats the whole node_config. state show prints the nested
# blocks after the attributes, sorted, so the first node_config block is the
# resource's own.
#
# The output is read whole before it is filtered, as load_state reads the
# state list: awk exits at its first match, and a terraform piped straight
# into it and still writing dies of SIGPIPE, which `set -o pipefail` turns
# into the exit of the whole run. A state show that fails still returns its
# own status.
node_config_attr() {
  local shown
  shown=$(terraform state show -no-color "$1" 2>/dev/null) || return
  awk -v attr="$2" '
    /^ *node_config \{/ { in_block = 1; next }
    in_block && $1 == attr && $2 == "=" { gsub(/"/, "", $3); print $3; exit }
  ' <<<"$shown"
}

# terraform import configures every provider, and the helm provider here is built
# from module.gke_cluster.cluster_endpoint — unknown until the cluster exists. On
# a fresh apply that makes import impossible ("configuration ... depends on values
# that cannot be determined until apply") precisely when it is needed. A temporary
# override pins the provider at a placeholder for the duration; it is never used to
# talk to anything, because import performs no Helm operation.
OVERRIDE_FILE="providers_lifecycle_override.tf"

# The same import walk has a second casualty. It gives every resource not yet
# in state an unknown value, data sources included, and the scope resolver
# module keys its monitored-project lookup's for_each on the metrics-scope
# read, so the key set is unknown and Terraform refuses every import before it
# calls the provider ("Invalid for_each argument"), with or without a scope
# declared. A second override pins that for_each to an empty set, and pins the
# module's `members` output to an empty member list under each declared
# selector's name: the IAM module keys its scope bindings on that output,
# which the same walk leaves unknown once a Shared VPC host or Metrics Scope
# is declared, and its precondition wants an entry per declared selector, so
# a bare {} would put a "Resource precondition failed" warning on every
# import. Import plans nothing (it refreshes the reads whose keys are known
# and changes no resource), so what the selectors resolve to is consulted
# by nothing while the file exists. Terraform merges
# *_override.tf per module directory, so the file goes where main.tf sources
# the module from; neither file needs an init. An override of a block the
# module no longer defines fails the import loudly, which is what a rename in
# the module should do here. SCOPE_OVERRIDE_FILE, above with the other paths,
# is where it goes.
drop_override() { rm -f "$OVERRIDE_FILE" "$SCOPE_OVERRIDE_FILE"; }

with_override() {
  cat >"$OVERRIDE_FILE" <<'EOF'
# Written by lifecycle.sh for the duration of a terraform import; always removed
# again. If you are reading this in a committed diff, something went wrong.
provider "helm" {
  kubernetes = {
    host                   = "https://127.0.0.1"
    token                  = "placeholder"
    cluster_ca_certificate = ""
  }
}
EOF
  cat >"$SCOPE_OVERRIDE_FILE" <<'EOF'
# Written by lifecycle.sh for the duration of a terraform import; always removed
# again. If you are reading this in a committed diff, something went wrong.
# A plan or apply that merged this file would resolve every declared selector
# to no members and plan the removal of the bindings those members hold;
# lifecycle.sh removes it before either runs.
data "http" "scope_monitored_project" {
  for_each = toset([])
}

output "members" {
  value = merge(
    { for host in var.shared_vpc_hosts : "sharedVpcHosts/${host}" => [] },
    { for scope in var.metrics_scopes : "metricsScopes/${scope}" => [] },
  )
}
EOF
  trap drop_override EXIT
}

# Runs an import with both overrides in place. Successful imports stay quiet;
# a failed one prints Terraform's own error under the warning, because the
# warning alone cannot say whether the resource, the credentials or the
# configuration was the problem. Only the lines from the first `Error` on are
# printed: the "Importing from ID", "Import prepared!" and "Refreshing state"
# lines above it are what a successful import prints too. An output with no
# such line is printed whole. -no-color keeps the escapes Terraform writes
# even into a pipe out of the log.
import_resource() { # <address> <id>
  local output errors line
  if output=$(terraform import -input=false -no-color "$1" "$2" 2>&1); then
    return 0
  fi
  warn "could not import $1 ($2); the apply will fail with a 409"
  warn "terraform import said:"
  errors=$(awk '/Error/ { found = 1 } found' <<<"$output" | redact_helm_release_metadata)
  [[ -n "$errors" ]] || errors=$(redact_helm_release_metadata <<<"$output")
  while IFS= read -r line; do printf '     %s\n' "$line"; done <<<"$errors" >&2
  return 1
}

# Destroying a google_kms_crypto_key does not delete the key — GCP will not — but
# it DOES schedule every one of its versions for destruction, which leaves the key
# present and unusable. A cluster then fails to come back with
# "Failed to test encryption operation ... is not enabled, current state is:
# DESTROY_SCHEDULED". Scheduled destruction is reversible until the destroy time,
# so anything still pending is restored and re-enabled here. `destroy` avoids
# creating this situation at all; this recovers from a bare `terraform destroy`.
restore_key_versions() {
  local id="$1" location="$2" project="$3" keyring key versions
  keyring=$(sed -E 's|.*/keyRings/([^/]+)/.*|\1|' <<<"$id")
  key="${id##*/}"

  versions=$(gcloud kms keys versions list --key "$key" --keyring "$keyring" \
    --location "$location" --project "$project" --filter='state=DESTROY_SCHEDULED' \
    --format='value(name.basename())' 2>/dev/null || true)
  [[ -n "$versions" ]] || return 0

  while read -r version; do
    [[ -n "$version" ]] || continue
    log "restoring key version $key/$version (was DESTROY_SCHEDULED)"
    # restore lands the version in DISABLED; it has to be enabled separately.
    gcloud kms keys versions restore "$version" --key "$key" --keyring "$keyring" \
      --location "$location" --project "$project" >/dev/null 2>&1 &&
      gcloud kms keys versions enable "$version" --key "$key" --keyring "$keyring" \
        --location "$location" --project "$project" >/dev/null 2>&1 ||
      warn "could not restore $key/$version; CMEK will fail until it is enabled"
  done <<<"$versions"
}

# Whether the resource behind an adoption target exists in GCP, asked of gcloud
# by kind. $location and $project are adopt_kms's locals.
adoption_target_exists() { # <kind> <id>
  local kind="$1" id="$2"
  case "$kind" in
    keyring)      gcloud kms keyrings describe "${id##*/}" --location "$location" \
                    --project "$project" >/dev/null 2>&1 ;;
    key)          gcloud kms keys describe "${id##*/}" --location "$location" \
                    --keyring "$(echo "$id" | sed -E 's|.*/keyRings/([^/]+)/.*|\1|')" \
                    --project "$project" >/dev/null 2>&1 ;;
    *)            return 1 ;;
  esac
}

# The labels the composition sets on the minter's crypto key name the install
# that owns it (#3504): module.github_minter's owner_labels. A key ring carries
# no labels in Cloud KMS, so the ring is owned through its key.
readonly MINTER_OWNER_CLUSTER_LABEL="kube-agents-cluster"
readonly MINTER_OWNER_NAMESPACE_LABEL="kube-agents-namespace"

# Refuses the apply before adopt_kms imports a minter key ring or key that this
# state doesn't hold, unless the key is this install's own (its owner labels
# name this cluster and namespace) or the one github_minter_shared_kms_key names.
# Importing another install's key would put it in this state, so a destroy or a
# GitOps-off run here would schedule its versions for destruction, and this
# install's minter would be granted signing rights on it. A key with no owner
# labels may be another install's, from before the labels existed, so it is
# refused too, unless github_minter_adopt_unlabelled_kms_key names it: the
# installer sets that when the key ring and key were named explicitly, and the
# apply then labels the key as this install's. Labels win over a name: a key
# another install's labels claim is refused either way. A ring whose key
# doesn't exist yet holds nothing to protect and is adopted as before. Runs
# once per call; the ring and the key share the answer.
guard_minter_adoption() {
  local keyring=$1 key=$2 location=$3 project=$4
  [[ "${MINTER_ADOPTION_CHECKED:-}" == "true" ]] && return 0
  MINTER_ADOPTION_CHECKED=true
  local shared cluster namespace labels owner_cluster="" owner_namespace="" pair
  shared=$(tfvar github_minter_shared_kms_key)
  if [[ -n "$shared" && "$shared" == "$keyring/$key" ]]; then
    log "adopting the minter key $keyring/$key: github_minter_shared_kms_key names it as shared on purpose"
    return 0
  fi
  if ! adoption_target_exists key "projects/$project/locations/$location/keyRings/$keyring/cryptoKeys/$key"; then
    return 0
  fi
  if ! labels=$(gcloud kms keys describe "$key" --keyring "$keyring" --location "$location" \
      --project "$project" --format='value(labels)' 2>/dev/null); then
    warn "Could not read the owner labels of the minter key '$location/$keyring/$key', which exists and is not in this state."
    warn "Refusing to adopt it without knowing whose it is. Check this identity can describe the key (cloudkms.cryptoKeys.get), then apply again."
    exit 1
  fi
  # value(labels) prints the map as key=value pairs joined by ';'.
  local IFS=';'
  for pair in $labels; do
    case "$pair" in
      "$MINTER_OWNER_CLUSTER_LABEL="*)   owner_cluster=${pair#*=} ;;
      "$MINTER_OWNER_NAMESPACE_LABEL="*) owner_namespace=${pair#*=} ;;
    esac
  done
  unset IFS
  cluster=$(tfvar cluster_name)
  namespace=$(tfvar namespace)
  if [[ "$owner_cluster" == "$cluster" && "$owner_namespace" == "$namespace" ]]; then
    log "adopting the minter key $keyring/$key: its owner labels name this install"
    return 0
  fi
  if [[ -z "$owner_cluster" && -z "$owner_namespace" && "$(tfvar github_minter_adopt_unlabelled_kms_key)" == "$keyring/$key" ]]; then
    log "adopting the minter key $keyring/$key as this install's own: it carries no owner labels and was named explicitly; this apply labels it"
    return 0
  fi
  if [[ -n "$owner_cluster" || -n "$owner_namespace" ]]; then
    warn "The minter key '$location/$keyring/$key' belongs to install ${owner_cluster:-?}/${owner_namespace:-?} (its owner labels), not this one ($cluster/$namespace)."
  else
    warn "The minter key '$location/$keyring/$key' exists, is not in this state, and carries no owner labels, so it may be another install's."
  fi
  warn "Refusing to adopt it: this state would then own that install's App key, and a destroy here would schedule its versions for destruction."
  warn "Choose other names (github_minter_kms_keyring and github_minter_kms_key), or, to share this key on purpose,"
  warn "set github_minter_shared_kms_key = \"$keyring/$key\" in terraform.tfvars (MINTER_SHARED_KEY in install.env)."
  if [[ -z "$owner_cluster" && -z "$owner_namespace" ]]; then
    warn "If it is this install's own key from before the owner labels, set MINTER_ADOPT_KEY=$keyring/$key in install.env"
    warn "(github_minter_adopt_unlabelled_kms_key in terraform.tfvars) and run again: the apply adopts it and labels it."
  fi
  exit 1
}

adopt_kms() {
  local project location keyring key
  load_state
  project=$(tfvar project_id)
  # KMS locations are regional; a zonal cluster location maps to its region,
  # matching the modules' own derivation.
  location=$(sed -E 's/-[a-z]$//' <<<"$(tfvar location)")

  # address <TAB> gcloud-kind <TAB> resource id
  local -a targets=()

  # With create_cluster = false the module manages no KMS resources — CMEK on
  # an existing cluster is the caller's gcloud step — so there is nothing to
  # adopt for the cluster half.
  if [[ "$(tfvar create_cluster)" != "false" && "$(tfvar enable_database_encryption)" != "false" ]]; then
    keyring=$(tfvar kms_keyring_name)
    key=$(tfvar kms_key_name)
    targets+=(
      "$CLUSTER_KMS_KEYRING_ADDRESS	keyring	projects/$project/locations/$location/keyRings/$keyring"
      "$CLUSTER_KMS_KEY_ADDRESS	key	projects/$project/locations/$location/keyRings/$keyring/cryptoKeys/$key"
    )
  fi

  if [[ "$(tfvar enable_github_minter)" == "true" ]]; then
    local minter_keyring minter_key
    minter_keyring=$(tfvar github_minter_kms_keyring)
    minter_key=$(tfvar github_minter_kms_key)
    targets+=(
      "$MINTER_KMS_KEYRING_ADDRESS	keyring	projects/$project/locations/$location/keyRings/$minter_keyring"
      "$MINTER_KMS_KEY_ADDRESS	key	projects/$project/locations/$location/keyRings/$minter_keyring/cryptoKeys/$minter_key"
    )
  fi

  # Both the drift trio and the stockout trio are deliberately absent here.
  # Both take one fixed name per project while Terraform state is per cluster,
  # so adopting by name could take over another live install's trio and split
  # events between installs. guard_drift_adoption and guard_stockout_adoption
  # refuse those instead, and say why.

  # Skipping both halves — cluster KMS (create_cluster or database encryption
  # off) and the minter — leaves targets empty, and macOS's bash 3.2 treats an
  # empty array expansion as unbound under `set -u`. The ${arr[@]+...} form
  # expands to nothing instead, so the loop runs zero times and the tail below
  # still clears any stale import override and logs what happened.
  # The tainted list is read at the first key ring or key found in state and
  # once per call: state_changed after an untaint would otherwise have the
  # next target re-read it, and untainting one address changes no other's.
  local adopted=0 untainted=0 tainted_read=false address kind id
  for target in ${targets[@]+"${targets[@]}"}; do
    IFS=$'\t' read -r address kind id <<<"$target"

    if in_state "$address"; then
      # In state and tainted: created by an apply whose later read of it
      # failed -- Cloud KMS's 403 in the minutes after its first enablement
      # (KMS_API_PROPAGATION_PATTERN) is the known way in. The plan would
      # replace it, and for a key ring or key that is a destroy GCP refuses
      # followed by a create that 409s; for a key the destroy also schedules
      # its versions for destruction first. Untainting says what is true:
      # Terraform recorded the id, so the create succeeded, and the apply
      # refreshes and reconciles the resource in place. Were it gone after
      # all, the refresh drops it from state and the plan is a plain create,
      # which is where a taint would also end, by the worse route. gcloud is
      # not asked first: in the same window its describe can draw the same
      # 403, and "does not exist" from it would let the replacement run.
      if [[ "$kind" == "keyring" || "$kind" == "key" ]]; then
        [[ "$tainted_read" == "true" ]] || { load_tainted; tainted_read=true; }
      fi
      if [[ "$kind" == "keyring" || "$kind" == "key" ]] && in_tainted "$address"; then
        log "untainting $address: it was created, and replacing it would fail"
        state_changed
        if terraform untaint -no-color "$address" >/dev/null 2>&1; then
          untainted=$((untainted + 1))
          if [[ "$kind" == "key" ]]; then
            restore_key_versions "$id" "$location" "$project"
          fi
        else
          warn "could not untaint $address; the apply will plan its replacement"
        fi
      fi
      continue
    fi

    adoption_target_exists "$kind" "$id" || continue

    if [[ "$address" == "$MINTER_KMS_KEYRING_ADDRESS" || "$address" == "$MINTER_KMS_KEY_ADDRESS" ]]; then
      guard_minter_adoption "$minter_keyring" "$minter_key" "$location" "$project"
    fi

    log "adopting pre-existing resource: $id"
    [[ -f "$OVERRIDE_FILE" && -f "$SCOPE_OVERRIDE_FILE" ]] || with_override
    state_changed
    if import_resource "$address" "$id"; then
      adopted=$((adopted + 1))
      if [[ "$kind" == "key" ]]; then
        restore_key_versions "$id" "$location" "$project"
      fi
    fi
  done

  drop_override
  trap - EXIT
  log "resource adoption complete: $adopted imported, $untainted untainted"
}

# Pub/Sub topics and subscriptions are deletable, so they are not undeletable
# the way a KMS key ring is — but they are routinely created outside this
# composition, and creating one that exists is a hard 409 rather than a no-op:
#
#   Error 409: Resource already exists in the project
#     with module.chat_pubsub[0].google_pubsub_topic.chat_events
#
# Two ways in, and neither is a mistake. Configuring the Google Chat app in the
# Cloud console walks you through creating the topic before you ever run the
# installer; and an earlier install in the same project leaves both behind
# whenever the destroy did not reach them. The install then cannot proceed at
# all until someone deletes a topic by hand, which is not a thing to ask of a
# scheduled reconcile running unattended.
#
# Adopting is safe in a way that deleting is not: import moves an existing
# resource under management without touching it, and the apply that follows
# reconciles its settings. A topic this composition already manages is skipped
# by the in_state check, so a steady-state apply does no gcloud work here.
adopt_pubsub() {
  [[ "$(tfvar enable_google_chat)" == "true" ]] || return 0
  [[ "$(tfvar chat_manage_project)" != "false" ]] || return 0

  local project chat_project topic sub
  load_state
  project=$(tfvar project_id)
  chat_project=$(tfvar chat_project_id)
  [[ -n "$chat_project" ]] && project="$chat_project"
  topic=$(tfvar chat_topic_name)
  sub=$(tfvar chat_subscription_name)

  # The subscription is listed after the topic on purpose, and is skipped
  # unless the topic is in state by the time its turn comes. A subscription
  # whose topic Terraform is about to CREATE has a `topic` attribute that is
  # about to change, so importing it produces a plan that immediately replaces
  # it — which is the outcome adopting was meant to avoid. That happens
  # whenever the topic is absent from GCP while the subscription is not: a
  # half-finished console setup, or a destroy that stopped partway.
  #
  # address <TAB> legacy-address <TAB> gcloud-kind <TAB> resource id <TAB> requires-in-state <TAB> requires-legacy-in-state
  local -a targets=(
    "$CHAT_TOPIC_ADDRESS	$CHAT_TOPIC_LEGACY_ADDRESS	topics	projects/$project/topics/$topic		"
    "$CHAT_SUBSCRIPTION_ADDRESS	$CHAT_SUBSCRIPTION_LEGACY_ADDRESS	subscriptions	projects/$project/subscriptions/$sub	$CHAT_TOPIC_ADDRESS	$CHAT_TOPIC_LEGACY_ADDRESS"
  )

  local adopted=0 address legacy_address kind id requires requires_legacy
  for target in "${targets[@]}"; do
    IFS=$'\t' read -r address legacy_address kind id requires requires_legacy <<<"$target"

    if in_state "$address" || { [[ -n "$legacy_address" ]] && in_state "$legacy_address"; }; then
      continue
    fi
    if [[ -n "$requires" ]] && ! in_state "$requires" && { [[ -z "$requires_legacy" ]] || ! in_state "$requires_legacy"; }; then
      log "not adopting $id: its topic is not under management, so importing it would plan a replacement"
      continue
    fi
    gcloud pubsub "$kind" describe "${id##*/}" --project "$project" >/dev/null 2>&1 || continue

    log "adopting existing Pub/Sub resource: $id"
    [[ -f "$OVERRIDE_FILE" && -f "$SCOPE_OVERRIDE_FILE" ]] || with_override
    state_changed
    if import_resource "$address" "$id"; then
      adopted=$((adopted + 1))
      # STATE_LIST is a snapshot taken by load_state above, so the
      # subscription's check below would not see the topic this import just
      # added without re-reading it.
      load_state
    fi
  done

  drop_override
  trap - EXIT
  [[ "$adopted" -eq 0 ]] || log "Pub/Sub adoption complete: $adopted imported"
}

# create_cluster = false means "somebody else's cluster" — but if THIS state
# already manages the cluster, flipping the variable off does not hand the
# cluster back: it removes the resource from configuration, and the next apply
# plans the cluster's destruction. The installer derives create_cluster from a
# liveness probe, so a re-run against an install whose cluster Terraform
# created is exactly the run that would hit this.
#
# The other direction is guarded too. create_cluster = true with the cluster
# absent from state is a create -- and a create over a cluster that already
# exists is a 409 halfway through the apply, after the IAM and KMS resources
# ahead of it have been applied. The installer derives create_cluster from
# the state object, and state left by an interrupted run can answer "ours"
# for a cluster it never finished creating (#1296); a hand-written tfvars can
# say the same by mistake. Either way the remedy is a decision, not a retry,
# so it is refused here with the choices spelled out.
guard_cluster_ownership() {
  load_state
  local addr managed=false
  for addr in "${CLUSTER_ADDRESSES[@]}"; do
    in_state "$addr" && managed=true && break
  done

  if [[ "$(tfvar create_cluster)" == "false" ]]; then
    [[ "$managed" == "true" ]] || return 0
    # Which cluster the entry names decides the remedy. Under a shared custom
    # KUBE_AGENTS_STATE_PREFIX the state can manage some OTHER cluster, and
    # "set create_cluster = true" would then plan that one's replacement.
    local recorded cluster
    recorded=$(state_attr "$addr" name)
    cluster=$(tfvar cluster_name)
    if [[ -n "$recorded" && -n "$cluster" && "$recorded" != "$cluster" ]]; then
      warn "create_cluster is false, and this state manages a DIFFERENT cluster, '$recorded' ($addr), not '$cluster'."
      warn "Applying now would plan the replacement of '$recorded'. Two installs are sharing one state prefix"
      warn "($(state_prefix)); give this install its own KUBE_AGENTS_STATE_PREFIX, or unset it to take the per-cluster default."
      exit 1
    fi
    warn "create_cluster is false, but this state already manages the cluster ($addr)."
    warn "Applying now would plan the cluster's DESTRUCTION. Set create_cluster = true"
    warn "in terraform.tfvars — this state created the cluster, so it is Terraform's to keep."
    exit 1
  fi

  [[ "$managed" == "false" ]] || return 0
  local cluster location project
  cluster=$(tfvar cluster_name)
  location=$(tfvar location)
  project=$(tfvar project_id)
  gcloud container clusters describe "$cluster" --location "$location" \
    --project "$project" --format='value(name)' >/dev/null 2>&1 || return 0
  warn "create_cluster is true, but cluster '$cluster' already exists in $project/$location and this state does not manage it."
  warn "Applying now would try to CREATE it and fail with a 409 after the resources ahead of it have applied."
  warn "If the cluster is somebody else's to install onto, set create_cluster = false."
  warn "If this state created it and lost it, import it back first (the mode's address from ${CLUSTER_ADDRESSES[0]%%.google*}):"
  warn "  terraform import 'module.gke_cluster.google_container_cluster.<autopilot|standard>[0]' projects/$project/locations/$location/clusters/$cluster"
  warn "with the two override files this script writes for its own imports in place first ($OVERRIDE_FILE and"
  warn "$SCOPE_OVERRIDE_FILE; README.md's BackupPlan import recipe writes both), or the import is refused"
  warn "on the helm provider's unknown endpoint and the scope resolver's for_each before it reaches the cluster."
  warn "Through install.sh, run uninstall.sh or clear the state under gs://<bucket>/$(state_prefix)/ and re-run"
  warn "install.sh, which derives create_cluster from the state and adopts the cluster."
  exit 1
}

# The release's namespace is ForceNew on helm_release, and the installer now
# writes it into terraform.tfvars from install.env's NAMESPACE. An install
# whose configuration names a different namespace from the one its release
# runs in -- a key that used to reach nothing, or a stray NAMESPACE in the
# shell -- would otherwise have the release destroyed and recreated elsewhere
# under -auto-approve, into a namespace the agent's fixed gateway endpoint
# does not serve. Same shape as guard_gsa_identity, for the same reason.
guard_release_namespace() {
  load_state
  local addr
  if in_state "$HELM_RELEASE_ADDRESS"; then
    addr="$HELM_RELEASE_ADDRESS"
  elif in_state "$HELM_RELEASE_LEGACY_ADDRESS"; then
    addr="$HELM_RELEASE_LEGACY_ADDRESS"
  else
    return 0
  fi

  local recorded
  recorded=$(state_attr "$addr" namespace)
  [[ -n "$recorded" ]] || return 0

  local desired
  desired=$(tfvar namespace)
  [[ "$recorded" == "$desired" ]] && return 0

  warn "namespace resolved to '$desired', but this state's release runs in '$recorded' ($addr)."
  warn "Applying now would plan the release's DESTRUCTION and recreation in '$desired' under -auto-approve,"
  warn "and the agent's gateway endpoint is fixed to the release namespace, so the moved release would not work."
  warn "Set NAMESPACE=\"$recorded\" in install.env (or drop the key to take the default), or set namespace in"
  warn "terraform.tfvars for a hand-driven apply."
  exit 1
}

# initial_node_count on google_container_cluster is ForceNew on the cluster
# itself, and the composition forwards standard_node_count to it, so a
# `TF_VAR_standard_node_count` line in install.env reaches a cluster that
# already exists: the front doors source install.env with `set -a` and apply
# under -auto-approve, and the plan a changed count produces is the cluster's
# destroy and recreate, with the release, the gVisor pool and the agent's
# state on it. Same shape as guard_release_namespace. A live default pool is
# resized with gcloud; the input is the count the cluster was created with.
guard_standard_node_count() {
  load_state
  local addr="$STANDARD_CLUSTER_ADDRESS"
  in_state "$addr" || return 0

  local recorded
  recorded=$(state_number_attr "$addr" initial_node_count)
  [[ -n "$recorded" ]] || return 0

  local desired
  desired=$(tfvar standard_node_count)
  [[ "$recorded" == "$desired" ]] && return 0

  warn "standard_node_count resolved to '$desired', but this state's cluster was created with $recorded node(s) per zone ($addr)."
  warn "initial_node_count is ForceNew on google_container_cluster: applying now would plan the cluster's DESTRUCTION and"
  warn "recreation under -auto-approve, with the release, the gVisor pool and the agent's state on it."
  warn "Set TF_VAR_standard_node_count=$recorded in install.env (the count the cluster was created with; drop the line when"
  warn "that is the default, 1), or set standard_node_count in terraform.tfvars for a hand-driven apply. Resize a live"
  warn "default pool with 'gcloud container clusters resize <cluster> --node-pool default-pool --num-nodes <n>' instead."
  exit 1
}

# machine_type, disk_size_gb and disk_type on both Standard pools are not
# ForceNew, but the provider updates them in place by having GKE recreate
# every node of the pool, and the sizing inputs that decide them reach a live
# cluster the way standard_node_count does: the installer writes none of them
# into terraform.tfvars, so they are `TF_VAR_` lines in install.env that every
# front door sources with `set -a` and applies under -auto-approve. A line
# lost between runs -- a second operator's clone, a value exported in the
# shell for the first run only -- resolves the small profile, and the plan for
# a fleet host is every node of both pools onto e2-standard-4, after which the
# proxy fits on none of them. The resolved shape is read from the module's
# outputs, so the profile table lives in the module alone. Refused unless a
# sizing input asks for the change: the pool's own explicit input, set to
# anything (the module resolves the attribute to it), or sizing_profile set
# to a profile other than the one the last apply recorded, which the
# composition keeps as a root output for this read. A profile merely set is
# not an opt-in: kept beside a lost explicit line it names no change and the
# resolved shape is the profile's own, so the same lost-line case would walk
# through; and the same holds when a later release gives a profile a new
# shape. Nor is a changed profile an opt-in for an attribute an explicit
# line decided: the profile names the shape of what a profile decides, and
# the explicit line, lost in the same run, is the case above with a profile
# change beside it. The composition records which inputs were set at the
# last apply as a second root output, and an attribute recorded there whose
# input is now unset is refused before the profile is consulted. A blank
# line counts as unset, as the module reads it. Same shape as
# guard_standard_node_count.
guard_node_pool_shape() {
  load_state
  local profile="" profile_recorded="" profile_read=false
  local inputs_recorded="" inputs_read=false
  local pool addr label attr recorded resolved explicit gvisor_enabled
  for pool in standard gvisor; do
    case "$pool" in
      standard) addr="$STANDARD_CLUSTER_ADDRESS"; label="the default pool" ;;
      gvisor)   addr="$GVISOR_POOL_ADDRESS";      label="the gVisor pool" ;;
    esac
    in_state "$addr" || continue
    # A gVisor pool in state whose flag is off is a teardown, not a resize:
    # the apply destroys it and recreates no node, so its shape is not read.
    # State first, as guard_pubsub_subscription reads its flags: in_state is
    # the list in memory, tfvar a console round trip. Assigned rather than
    # compared inline, for the `set -e` reason given there.
    if [[ "$pool" == "gvisor" ]]; then
      gvisor_enabled=$(tfvar enable_gvisor_node_pool)
      [[ "$gvisor_enabled" == "true" ]] || continue
    fi
    for attr in "${NODE_POOL_SHAPE_ATTRS[@]}"; do
      recorded=$(node_config_attr "$addr" "$attr")
      [[ -n "$recorded" ]] || continue
      resolved=$(tf_module_output "${pool}_${attr}")
      [[ "$recorded" == "$resolved" ]] && continue
      explicit=$(tfvar "${pool}_${attr}")
      [[ -n "$explicit" ]] && continue
      # Read once, as the profile below is: an input the last apply had set
      # and this run has not is the lost line itself, whatever the profile.
      if [[ "$inputs_read" == "false" ]]; then
        inputs_recorded=$(tf_recorded_output node_pool_shape_inputs)
        inputs_read=true
      fi
      if [[ " $inputs_recorded " == *" ${pool}_${attr} "* ]]; then
        warn "${pool}_${attr} resolved to '$resolved', but this state's cluster runs $label on '$recorded' ($addr), a shape the last apply set"
        warn "through TF_VAR_${pool}_${attr}, and no such line reaches this run. A sizing_profile other than the recorded one names the shape of"
        warn "what a profile decides, not of an attribute an explicit line decided, so it does not ask for this change. Applying now would"
        warn "recreate EVERY node of $label onto the resolved shape under -auto-approve. Put back TF_VAR_${pool}_${attr}=${recorded} in"
        warn "install.env to keep it; to resize deliberately, name the shape you want (TF_VAR_${pool}_${attr}=${resolved}), or set it in"
        warn "terraform.tfvars for a hand-driven apply."
        exit 1
      fi
      if [[ "$profile_read" == "false" ]]; then
        profile=$(tfvar sizing_profile)
        [[ -n "$profile" ]] && profile_recorded=$(tf_recorded_output sizing_profile)
        profile_read=true
      fi
      [[ -n "$profile" && "$profile" != "$profile_recorded" ]] && continue
      warn "${pool}_${attr} resolved to '$resolved', but this state's cluster runs $label on '$recorded' ($addr), and no sizing input asks for the change."
      if [[ -n "$profile" ]]; then
        warn "sizing_profile is '$profile', the profile the last apply recorded, so it names no change: the shape in state came from a"
        warn "TF_VAR_${pool}_${attr} line that is no longer set beside it, or from a profile this version renders differently."
      fi
      warn "The sizing inputs reach the apply as TF_VAR_ lines in install.env, which the installer never writes into terraform.tfvars, so a lost"
      warn "or blanked profile line resolves the small profile, and a lost explicit line the profile's shape. Applying now would"
      warn "recreate EVERY node of $label onto the resolved shape under -auto-approve. Put back the line the pool was built with"
      warn "(TF_VAR_sizing_profile=<profile>, or TF_VAR_${pool}_${attr}=${recorded}) to keep it; to resize deliberately, name the shape you want"
      warn "(TF_VAR_${pool}_${attr}=${resolved}, or a TF_VAR_sizing_profile other than the one the last apply recorded), or set it in"
      warn "terraform.tfvars for a hand-driven apply."
      exit 1
    done
  done
}

# The gVisor pool is the one node pool an apply can drop on its own: its
# count is enable_gvisor_node_pool, and a run that renders that false plans the
# pool's destruction under -auto-approve, taking the sandboxed agent's nodes
# with it. The installer renders false whenever ENABLE_GVISOR reads false, and
# for a long time an install.env with no ENABLE_GVISOR read false on upgrade
# while install.sh had defaulted the pool on, so every Standard upgrade from
# such a file planned the destroy. resolve_existing_install_gvisor now reads the
# live pool instead; this guard is the second line, for any other way the flag
# comes out false (a hand-edited install.env, a pool the listing could not
# see). Turning the sandbox off on purpose is a deliberate act and says so:
# KUBEAGENTS_ALLOW_NODE_POOL_DESTROY=true, which upgrade.sh sets for
# --allow-node-pool-destroy and install.sh for an explicit
# --enable-gvisor=false or "No" at its interview's gVisor prompt. Same shape
# as guard_standard_node_count.
guard_gvisor_pool_teardown() {
  load_state
  in_state "$GVISOR_POOL_ADDRESS" || return 0
  local enabled
  enabled=$(tfvar enable_gvisor_node_pool)
  [[ "$enabled" == "true" ]] && return 0
  if [[ "${KUBEAGENTS_ALLOW_NODE_POOL_DESTROY:-}" == "true" ]]; then
    warn "enable_gvisor_node_pool is '$enabled' and the gVisor pool is in state ($GVISOR_POOL_ADDRESS): this apply destroys it, as KUBEAGENTS_ALLOW_NODE_POOL_DESTROY=true confirms."
    return 0
  fi
  warn "enable_gvisor_node_pool resolved to '$enabled', but this state's cluster runs the gVisor pool ($GVISOR_POOL_ADDRESS)."
  warn "Applying now would DESTROY that pool under -auto-approve, and the agent pod, which runs on it, with nowhere sandboxed to go."
  warn "To keep it, set ENABLE_GVISOR=\"true\" in install.env (or enable_gvisor_node_pool = true in terraform.tfvars for a hand-driven apply)."
  warn "To turn the sandbox off on purpose, re-run with --allow-node-pool-destroy (upgrade.sh), --enable-gvisor=false or \"No\" at the gVisor prompt (install.sh),"
  warn "or KUBEAGENTS_ALLOW_NODE_POOL_DESTROY=true for a hand-driven apply."
  exit 1
}

# account_id on google_service_account.agent is ForceNew, and the resource
# carries neither create_before_destroy nor prevent_destroy. If a custom
# override line in install.env goes missing, the next apply resolves
# agent_service_account_id back to the module default (kubeagents-platform-gsa)
# and plans the GSA's destruction and replacement under -auto-approve. If
# install #1 in the same project already holds the default name, the apply
# destroys install #2's GSA and then 409s creating the default name, leaving
# install #2 with no identity.
guard_gsa_identity() {
  load_state
  local addr="$AGENT_GSA_ADDRESS"
  in_state "$addr" || return 0

  local recorded
  recorded=$(state_attr "$addr" account_id)
  [[ -n "$recorded" ]] || return 0

  # The front doors always write agent_service_account_id, so empty here is a
  # hand-written tfvars that left it null -- which Terraform resolves to the
  # kube-agents-iam module's default, the same name the defaults file holds.
  local desired
  if ! desired=$(tfvar agent_service_account_id 2>/dev/null); then
    desired=""
  fi
  [[ -n "$desired" ]] || desired="$DEFAULT_PLATFORM_AGENT_GSA_NAME"

  if [[ "$recorded" != "$desired" ]]; then
    warn "agent_service_account_id resolved to '$desired', but this state manages GSA '$recorded' ($addr)."
    warn "Applying now would plan the service account's DESTRUCTION and recreation under -auto-approve."
    warn "If this install uses a custom GSA name, record it in install.env, which the front doors regenerate terraform.tfvars from:"
    warn "  PLATFORM_AGENT_GSA_NAME=\"$recorded\""
    warn "A hand-driven apply sets agent_service_account_id in terraform.tfvars instead."
    exit 1
  fi
}

# Where a reader whose recorded name disagrees with the resolved one records
# it. The front doors regenerate terraform.tfvars from install.env on every
# run, so a name written into terraform.tfvars by hand does not survive them,
# and install.env is the answer either way -- but by two different routes. A
# name with a key of its own is that key. A name without one reaches Terraform
# as a TF_VAR_ passthrough, because the generator writes no line for it and so
# has nothing to overwrite it with; the enable_drift_pubsub description and the
# composition README's second-install section say the same. Naming the key that
# does not exist would send the reader nowhere, and so would omitting the
# passthrough: the likeliest way this guard fires on a front-door install is
# that TF_VAR_ line having gone missing from install.env, which is a one-line
# repair.
subscription_name_advice() { # <noun> <variable> <install.env key, empty when there is none> <recorded value>
  local noun="$1" variable="$2" env_key="$3" recorded="$4"
  if [[ -n "$env_key" ]]; then
    warn "If this install uses an existing $noun, record it in install.env, which the front doors regenerate terraform.tfvars from:"
    warn "  ${env_key}=\"${recorded}\""
    warn "A hand-driven apply sets $variable in terraform.tfvars instead."
    return 0
  fi
  warn "No install.env key carries this $noun. Through the front doors it is a passthrough line in install.env, which every front door sources with 'set -a':"
  warn "  TF_VAR_${variable}=\"${recorded}\""
  warn "A hand-driven apply sets $variable in terraform.tfvars instead."
}

# `name` and `topic` are ForceNew on google_pubsub_subscription, and `name` is
# ForceNew on google_pubsub_topic. The subscription resource carries neither
# create_before_destroy nor prevent_destroy. If a subscription is managed in
# state and its name or topic variable resolves to something else, the next
# apply destroys the live subscription (and its topic) and recreates it under
# -auto-approve, dropping whatever it had not acknowledged.
#
# Every subscription in GUARDED_SUBSCRIPTIONS is checked, not the chat one
# alone: the drift and stockout trios are the same resource type with the same
# ForceNew fields, and the drift one's unacknowledged messages are the audit
# records of out-of-band changes -- the very thing the detector reports, lost
# in a way nothing surfaces, because the detector stays Ready either way.
# Same shape as guard_gsa_identity.
guard_pubsub_subscription() {
  load_state
  local entry flag addr name_variable topic_variable loses name_key topic_key
  for entry in "${GUARDED_SUBSCRIPTIONS[@]}"; do
    IFS='|' read -r flag addr name_variable topic_variable loses name_key topic_key <<<"$entry"

    # State first: in_state reads the list already in memory, while tfvar is a
    # `terraform console` round trip, so a feature whose subscription this
    # state does not manage costs nothing.
    in_state "$addr" || continue

    # Assigned rather than compared inline. tfvar ends in `exit 1`, which
    # inside $( ) kills only the subshell, so comparing the substitution
    # directly reads a failed console as "not enabled" and skips the guard,
    # while an assignment fails under `set -e` and stops the apply. A guard
    # that cannot read the configuration has to fail closed. The name is not
    # written out here as a call: hack/check-tfvar-console.sh greps this file
    # for `$(tfvar <name>)` and evaluates every name it finds, so one in a
    # comment is a variable the composition does not declare and reds the
    # check.
    local enabled
    enabled=$(tfvar "$flag")
    [[ "$enabled" == "true" ]] || continue

    if [[ "$addr" == "$CHAT_SUBSCRIPTION_ADDRESS" || "$addr" == "$CHAT_SUBSCRIPTION_LEGACY_ADDRESS" ]]; then
      local chat_manage chat_project desired_project recorded_project
      chat_manage=$(tfvar chat_manage_project)
      if [[ "$chat_manage" == "false" ]]; then
        warn "chat_manage_project resolved to 'false', but this state manages the Google Chat Pub/Sub subscription ($addr)."
        warn "Applying now would plan the topic, subscription, and service account's DESTRUCTION under -auto-approve,"
        warn "dropping $loses."
        warn "To keep Terraform managing the Chat project resources, set CHAT_MANAGE_PROJECT=\"true\" in install.env"
        warn "(or chat_manage_project = true in terraform.tfvars). To hand the existing resources off to a project"
        warn "administrator without destroying them, remove them from Terraform state first:"
        warn "  terraform state rm 'module.chat_pubsub[0]' 'google_project_service.chat_project'"
        exit 1
      fi
      desired_project=$(tfvar project_id)
      chat_project=$(tfvar chat_project_id)
      [[ -n "$chat_project" ]] && desired_project="$chat_project"
      recorded_project=$(state_attr "$addr" project)
      if [[ -n "$recorded_project" && -n "$desired_project" && "$recorded_project" != "$desired_project" ]]; then
        warn "Google Chat project resolved to '$desired_project', but this state's Pub/Sub subscription lives in project '$recorded_project' ($addr)."
        warn "Applying now would plan the topic, subscription, and service account's DESTRUCTION in '$recorded_project' and recreation in '$desired_project' under -auto-approve,"
        warn "dropping $loses."
        subscription_name_advice "Google Chat project ID" "chat_project_id" "CHAT_PROJECT_ID" "$recorded_project"
        exit 1
      fi
    fi

    local recorded_name recorded_topic desired_name desired_topic stripped_topic
    recorded_name=$(state_attr "$addr" name)
    recorded_topic=$(state_attr "$addr" topic)

    # Every one of these variables declares a non-empty default in
    # variables.tf, so terraform console answers with that default when nothing
    # sets it and the guard needs no second copy of the name. An empty answer
    # is therefore a variable someone blanked -- a `TF_VAR_drift_pubsub_subscription=`
    # line in install.env exports "" through `set -a`, which overrides the
    # default -- and it is compared like any other mismatch rather than waved
    # through: the recreate it plans destroys the live subscription and then
    # fails on the create.
    desired_name=$(tfvar "$name_variable")
    if [[ -n "$recorded_name" && "$recorded_name" != "$desired_name" ]]; then
      warn "$name_variable resolved to '$desired_name', but this state manages Pub/Sub subscription '$recorded_name' ($addr)."
      warn "Applying now would plan the subscription's DESTRUCTION and recreation under -auto-approve,"
      warn "dropping $loses."
      [[ -n "$desired_name" ]] || warn "An empty resolution is a blanked variable rather than a rename, and the recreate would fail after the destroy had run."
      subscription_name_advice "subscription name" "$name_variable" "$name_key" "$recorded_name"
      exit 1
    fi

    desired_topic=$(tfvar "$topic_variable")
    stripped_topic="${recorded_topic##*/}"
    if [[ -n "$stripped_topic" && "$stripped_topic" != "$desired_topic" ]]; then
      warn "$topic_variable resolved to '$desired_topic', but this state's Pub/Sub subscription is attached to topic '$stripped_topic' ($addr)."
      warn "Applying now would plan the topic and subscription's DESTRUCTION and recreation under -auto-approve,"
      warn "dropping $loses."
      [[ -n "$desired_topic" ]] || warn "An empty resolution is a blanked variable rather than a rename, and the recreate would fail after the destroy had run."
      subscription_name_advice "topic name" "$topic_variable" "$topic_key" "$stripped_topic"
      exit 1
    fi
  done
}

# Refuse an apply that would import a drift trio this install does not own.
#
# The Log Router sink, drift-audit topic and pull subscription take one fixed
# default name per project while state is kept per cluster, so a second
# install in a project -- or a re-install after a teardown that never reached
# them -- arrives here with all three existing in GCP and none of them in its
# state. adopt_kms imported them until ENABLE_DRIFT_DETECTOR became an install
# default; now that every front-door install provisions the trio, that import
# is the ordinary path for a project's second install rather than something
# someone opted into.
#
# Refused rather than adopted, for the reason check_service_account_ownership
# gives in scripts/installer/installer_common.sh. An import cannot tell a trio
# an earlier install left behind from one another live install owns, and
# adopting the second puts it into THIS install's state, where this install's
# teardown deletes it with no message on that side. The subscription is worse
# than the GSA while both are still up: Pub/Sub delivers each record to ONE
# reader of a subscription, so two detectors on one subscription SPLIT the
# project's audit records and each install reports roughly half its drift,
# staying Ready throughout. A 409 is loud; both of those are silent.
#
# The refusal still prints a `terraform import` line per resource, because the
# other way to arrive here is a single install whose state went missing -- a
# repointed bucket, a `state rm`, a local state that was never kept. What this
# script will not do is run that import unasked; an operator who has checked
# that nothing else reads the trio has the knowledge the script does not.
#
# A describe that fails for any reason other than absence -- no permission to
# read Pub/Sub or Logging, say -- counts as absent here and lets the apply
# report it, which is no worse than the 409 this replaced.
# Shared guard refusing an apply whose Pub/Sub topic, subscription, or Log
# Router sink already exists in the project outside this install's Terraform
# state. Prints all four recovery paths (per-install TF_VAR_* names, terraform
# import when this install's state went missing, gcloud delete for leftovers, or
# disabling the feature in install.env).
_guard_pubsub_trio_adoption() {
  local flag_var="$1" topic_var="$2" sub_var="$3" sink_var="$4"
  local env_disable_line="$5" feature_noun="$6" record_noun="$7" feature_short="$8"
  local include_source_sink_note="$9"
  shift 9

  # Assigned rather than compared inline, for the reason
  # guard_pubsub_subscription gives: tfvar's `exit 1` kills only the
  # substitution's subshell, so a console that cannot answer would otherwise
  # read as "not enabled" and skip the guard.
  local enabled
  enabled=$(tfvar "$flag_var")
  [[ "$enabled" == "true" ]] || return 0

  load_state
  local project
  project=$(tfvar project_id)

  local entry addr variable group noun name
  local -a foreign=()
  for entry in "$@"; do
    IFS='|' read -r addr variable group noun <<<"$entry"
    if in_state "$addr"; then
      continue
    fi
    # Every one of the three variables declares a non-empty default in
    # variables.tf, so this is the name the apply would create.
    name=$(tfvar "$variable")
    # Unquoted on purpose: $group is two words of the gcloud command.
    # shellcheck disable=SC2086
    if gcloud $group describe "$name" --project "$project" >/dev/null 2>&1; then
      foreign+=("$addr|$group|$noun|$name")
    fi
  done
  if [[ "${#foreign[@]}" -eq 0 ]]; then
    return 0
  fi

  local line
  for line in ${foreign[@]+"${foreign[@]}"}; do
    IFS='|' read -r addr group noun name <<<"$line"
    warn "$noun '$name' already exists in project '$project' and is not managed by this install's Terraform state."
  done
  warn "Applying would stop on a 409 creating them. Importing them FOR you is not the way out: an import this script runs cannot tell a trio an earlier install left behind from one another live install owns."
  warn "Taking over another install's trio splits the project's ${record_noun} between the two ${feature_noun} and deletes all three on this install's teardown, neither of which is reported on that side."
  warn "If another kube-agents install in this project owns them, give this install its own three names. Through the front doors they are passthrough lines in install.env, which every front door sources with 'set -a':"
  warn "  TF_VAR_${topic_var}=\"<a-different-name>\""
  warn "  TF_VAR_${sub_var}=\"<a-different-name>\""
  warn "  TF_VAR_${sink_var}=\"<a-different-name>\""
  warn "A hand-driven apply sets the three in terraform.tfvars instead."
  warn "If they are THIS install's own and the state is what went missing -- a repointed KUBE_AGENTS_STATE_BUCKET, a 'terraform state rm', a lost local state -- import them back rather than deleting them. You are the one asserting the ownership the script cannot establish, so confirm no other install reads them first:"
  for line in ${foreign[@]+"${foreign[@]}"}; do
    IFS='|' read -r addr group noun name <<<"$line"
    # shellcheck disable=SC2059
    warn "  terraform import '$addr' $(printf "$DRIFT_IMPORT_ID_FORMAT" "$project" "${group##* }" "$name")"
  done
  warn "If they are left over from an install removed without uninstall.sh and nothing reads them, delete them instead:"
  for line in ${foreign[@]+"${foreign[@]}"}; do
    IFS='|' read -r addr group noun name <<<"$line"
    warn "  gcloud $group delete $name --project $project"
  done
  if [[ "$include_source_sink_note" == "true" ]]; then
    local sink_name
    sink_name=$(tfvar "$sink_var")
    warn "An install with a declared scope also owns a sink named '${sink_name}-${project}' in each project the scope lists, which this guard does not look for. Import or delete those the same way before applying, or the apply stops on a 409 in that project:"
    warn "  terraform import 'module.drift_pubsub[0].google_logging_project_sink.source_drift_audit[\"<listed project>\"]' projects/<listed project>/sinks/${sink_name}-${project}"
  fi
  warn "Or leave the ${feature_short} off for this install: ${env_disable_line} in install.env."
  exit 1
}

guard_drift_adoption() {
  _guard_pubsub_trio_adoption \
    enable_drift_pubsub \
    drift_pubsub_topic \
    drift_pubsub_subscription \
    drift_pubsub_sink \
    "ENABLE_DRIFT_DETECTOR=false" \
    "detectors" \
    "audit records" \
    "detector" \
    "true" \
    "${DRIFT_ADOPTION_TARGETS[@]}"
}

guard_stockout_adoption() {
  _guard_pubsub_trio_adoption \
    enable_stockout_investigator \
    stockout_pubsub_topic \
    stockout_pubsub_subscription \
    stockout_pubsub_sink \
    "ENABLE_STOCKOUT_INVESTIGATOR=false" \
    "stockout investigators" \
    "autoscaler scale-up alerts" \
    "stockout investigator" \
    "false" \
    "${STOCKOUT_ADOPTION_TARGETS[@]}"
}

# `name` is ForceNew on google_kms_key_ring and google_kms_crypto_key, neither
# carries prevent_destroy, and the installer writes both names into
# terraform.tfvars from install.env's GKE_DB_KMS_KEYRING / GKE_DB_KMS_KEY. On
# a cluster this state created, a name that disagrees with state -- a rotation
# attempted by renaming, or a second install's recorded line going missing --
# plans the key's destruction and recreation under -auto-approve; destroying
# the crypto key schedules every version of the LIVE key for destruction, and
# the cluster can no longer read its own etcd. Same shape as guard_gsa_identity.
# Only the create_cluster = true shape manages these entries;
# forget_unmanaged_cluster_kms owns the other one.
guard_kms_identity() {
  [[ "$(tfvar create_cluster)" != "false" ]] || return 0
  load_state
  # address <TAB> tfvars variable <TAB> install.env key
  local -a checks=(
    "$CLUSTER_KMS_KEYRING_ADDRESS	kms_keyring_name	GKE_DB_KMS_KEYRING"
    "$CLUSTER_KMS_KEY_ADDRESS	kms_key_name	GKE_DB_KMS_KEY"
  )
  local check addr variable key recorded desired
  for check in "${checks[@]}"; do
    IFS=$'\t' read -r addr variable key <<<"$check"
    in_state "$addr" || continue
    recorded=$(state_attr "$addr" name)
    [[ -n "$recorded" ]] || continue
    desired=$(tfvar "$variable")
    [[ "$recorded" != "$desired" ]] || continue
    warn "$variable resolved to '$desired', but this state manages the CMEK resource '$recorded' ($addr)."
    warn "Applying now would plan its DESTRUCTION and recreation under -auto-approve, and destroying the crypto key"
    warn "schedules the live key's versions for destruction, after which the cluster cannot read its own etcd."
    warn "Set ${key}=\"$recorded\" in install.env (or drop the key to take the default), or set $variable in"
    warn "terraform.tfvars for a hand-driven apply. A key is rotated in Cloud KMS, not by renaming it here."
    exit 1
  done
}

# create_cluster = false hands the cluster's CMEK resources back as well: the
# gke-cluster module manages them only alongside a cluster it creates
# (manage_kms = create_cluster && enable_database_encryption), so any of them
# still in state -- adopted by a retry that believed it was creating the
# cluster, the state an interrupted install leaves behind (#1296) -- goes
# from count = 1 to 0 and the apply DESTROYS it. For the crypto key that
# schedules every version for destruction and leaves the live cluster unable
# to read its own etcd. Forgetting them first is the treatment forget_kms
# gives them on destroy: the key ring and key stay in GCP, and adopt_kms
# imports them back the day this state creates a cluster again.
forget_unmanaged_cluster_kms() {
  [[ "$(tfvar create_cluster)" == "false" ]] || return 0
  load_state
  local address forgot=false
  for address in "${CLUSTER_KMS_ADDRESSES[@]}"; do
    in_state "$address" || continue
    log "forgetting $address (create_cluster = false; kept in GCP, re-adopted when this state creates a cluster)"
    state_changed
    terraform state rm "$address" >/dev/null 2>&1 ||
      warn "could not forget $address; the apply may schedule its key versions for destruction"
    forgot=true
  done
  [[ "$forgot" == "true" ]] || return 0
  # A bare apply on this state may already have scheduled the versions.
  local project location
  project=$(tfvar project_id)
  location=$(sed -E 's/-[a-z]$//' <<<"$(tfvar location)")
  restore_key_versions \
    "projects/$project/locations/$location/keyRings/$(tfvar kms_keyring_name)/cryptoKeys/$(tfvar kms_key_name)" \
    "$location" "$project"
}

# When enable_github_minter is true, the minter Deployment cannot pass readiness
# probes without an ENABLED private key version in KMS. Terraform creates the key
# with skip_initial_version_creation = true (import-only), and the helm release
# waits on every Deployment (wait = true), so applying without an imported key
# wedges the apply with the cluster already built.
#
# Two distinct ways the key can fail to be usable, and they are not the same
# question. NOT_FOUND means the keyring or key does not exist yet -- the state
# before the very first apply, since Terraform is what creates them -- which is
# exactly the wedge above, so refuse. PERMISSION_DENIED or a transient API error
# means the guard could not ask, which is not evidence that the key is missing:
# warn and proceed rather than blocking an apply on the guard's own blind spot.
#
# A key with no ENABLED version is refused either way, but there are two causes
# with different fixes. A key never imported needs the GitHub App private key.
# A key whose versions are DESTROY_SCHEDULED -- what any destroy of the key
# leaves, a raw `terraform destroy` or an apply with enable_github_minter =
# false -- needs only a restore. The guard runs before adopt_kms so a refused
# apply changes no state, so it names that restore rather than a re-import:
# adopt-kms for a key out of state (it restores what it imports), and the
# gcloud restore for a key still in state, which adopt_kms leaves alone. A key
# whose versions are only DISABLED -- what a restore leaves before its enable --
# needs only the gcloud enable, in state or out of it: the guard then passes,
# and adopt_kms imports a key that is out of state.
guard_minter_key() {
  [[ "$(tfvar enable_github_minter)" == "true" ]] || return 0
  local project location keyring key versions list_err err_file reason="" list_rc=0 scheduled="" disabled=""
  project=$(tfvar project_id)
  location=$(sed -E 's/-[a-z]$//' <<<"$(tfvar location)")
  keyring=$(tfvar github_minter_kms_keyring)
  key=$(tfvar github_minter_kms_key)

  # stderr is captured apart from the version list rather than merged into it: a
  # gcloud that exits 0 after writing an impersonation or quota-project notice to
  # stderr would otherwise have that notice read back as an ENABLED version.
  err_file=$(mktemp)
  versions=$(gcloud kms keys versions list --key "$key" --keyring "$keyring" \
    --location "$location" --project "$project" \
    --filter='state=ENABLED' --format='value(name)' 2>"$err_file") || list_rc=$?
  list_err=$(cat "$err_file")
  rm -f "$err_file"

  if [[ $list_rc -ne 0 ]]; then
    if ! grep -qiE "$MINTER_KEY_ABSENT_PATTERN" <<<"$list_err"; then
      warn "could not verify Cloud KMS signing key '$location/$keyring/$key' for GitHub minter ($list_err)."
      warn "Proceeding with apply, but note that the minter requires an ENABLED imported private key to pass readiness."
      return 0
    fi
    reason="does not exist yet"
  elif [[ -z "$(head -1 <<<"$versions")" ]]; then
    reason="has no ENABLED version"
    # A failed query leaves its list empty: a failed scheduled query moves on
    # to the DISABLED one, and a failed DISABLED query keeps the import advice.
    scheduled=$(gcloud kms keys versions list --key "$key" --keyring "$keyring" \
      --location "$location" --project "$project" \
      --filter='state=DESTROY_SCHEDULED' --format='value(name)' 2>/dev/null) || scheduled=""
    if [[ -z "$(head -1 <<<"$scheduled")" ]]; then
      disabled=$(gcloud kms keys versions list --key "$key" --keyring "$keyring" \
        --location "$location" --project "$project" \
        --filter='state=DISABLED' --format='value(name)' 2>/dev/null) || disabled=""
    fi
  else
    return 0
  fi

  warn "enable_github_minter is true, but KMS signing key '$location/$keyring/$key' $reason."
  warn "Applying now would deploy the minter and wedge waiting on its readiness probe."
  if [[ -n "$(head -1 <<<"$scheduled")" ]]; then
    warn "Its versions are scheduled for destruction, as a destroy of the key leaves them."
    warn "Restore them rather than re-importing the key; a restore works only until their destruction time."
    load_state
    if in_state "$MINTER_KMS_KEY_ADDRESS"; then
      warn "The key is still in Terraform state, so restore each version with gcloud, then apply again:"
      warn "  gcloud kms keys versions restore <version> --key $key --keyring $keyring --location $location --project $project"
      warn "  gcloud kms keys versions enable <version> --key $key --keyring $keyring --location $location --project $project"
    else
      warn "Run './lifecycle.sh adopt-kms' in terraform/examples/full-install, which imports the key"
      warn "back and restores and re-enables those versions, then apply again."
    fi
  elif [[ -n "$(head -1 <<<"$disabled")" ]]; then
    warn "Its versions are disabled, as a restore leaves them."
    warn "Enable each version with gcloud rather than re-importing the key, then apply again:"
    warn "  gcloud kms keys versions enable <version> --key $key --keyring $keyring --location $location --project $project"
    warn "If a version was disabled on purpose, for example a revoked App key, import the new App key into this key and set githubMinter.kms.keyVersion to its version in extra_helm_values instead."
  else
    warn "Import the GitHub App private key before applying (see https://github.com/abcxyz/github-token-minter),"
    warn "or set enable_github_minter = false in terraform.tfvars."
  fi
  exit 1
}

# Fetches credentials for this install's cluster, once per run, for the
# in-cluster steps of a destroy, and sets CLUSTER_CONTEXT to the kubeconfig
# context gcloud writes for it, which every kubectl and helm call after it
# names. Returns 1 when get-credentials fails.
#
# Through the helper, so teardown reaches the cluster over the endpoint the
# install used. Without the flag a cluster whose IP endpoint this host cannot
# route to gets that IP written into the kubeconfig, and the callers' guard does
# not catch it: get-credentials is a describe plus a file write, neither of
# which touches the control plane, so it exits 0. The kubectl after it then
# reads an unreachable cluster as a namespace holding no PlatformAgent, and
# teardown reports success having left the finalizer's cluster-scoped RBAC
# behind — the objects nothing else garbage-collects.
CLUSTER_CONTEXT=""
# The apply itself. An apply that is about to ask someone at a terminal runs
# unfiltered and once: a terminal on stdin and stdout, and no approval given
# here or in TF_CLI_ARGS_apply. Its closing "Enter a value: " has no newline
# and would wait in the line-based filter until answered, and whoever answered
# it can run it again. Everything else is filtered -- an approved apply
# (upgrade.sh passes -auto-approve) prints the whole diff without asking, and a
# pipe (`| tee`), a file or CI is a log -- and retried on Cloud KMS's
# first-enablement 403 (KMS_API_PROPAGATION_PATTERN): stderr is merged so the
# message can be read back, tee keeps a copy in a temporary file for that one
# grep (a copy of stdout through /dev/fd would not do: on Linux tee re-opens
# the path, which truncates a stdout that is a regular file -- `> apply.log`
# -- and drops every line written before the apply), and each further attempt
# waits, re-runs adopt_kms to untaint what the failed one left tainted, and
# applies again, which continues from where the failed apply stopped. Any
# other failure, and the last attempt's, return as they are. tee ignores
# SIGINT (-i) for the reason redact_helm_release_metadata does: on Ctrl-C the
# tail of the pipeline has to outlive Terraform, or Terraform's next write
# meets a closed pipe and SIGPIPE kills it before it has saved state and
# released the lock. Terraform's own exit code is the one returned
# (PIPESTATUS[0]), as the filter's header promises: a tee that could not write
# its copy -- a TMPDIR that filled during the apply -- is a warning, not a
# failed apply, and the retry decision then reads whatever copy there is.
# Because every process in the pipeline survives Ctrl-C, bash does not stop
# the script on it; Terraform's own "Interrupt received" line in the output
# is read as the stop instead (TERRAFORM_INTERRUPT_PATTERN), before any
# retry, because a 403 collected earlier in the walk is printed beside it.
# The temporary file goes with the function or with the process: an EXIT
# trap covers a Ctrl-C in the wait, re-armed each round because adopt_kms
# clears the trap it sets for its own override file, and the path is a
# script-level variable because an errexit exit unwinds a local before the
# trap runs.
# The terminal case stays outside the loop on purpose: it is the one path
# that shows Terraform's own colour and prompt, and the operator who answered
# the prompt is there to run it again; adopt_kms untaints for that re-run.
run_apply() {
  if [[ -t 0 && -t 1 && " $* ${TF_CLI_ARGS_apply:-} " != *auto-approve* ]]; then
    # stdout stays on the terminal, for the prompt; stderr, where terraform
    # writes its diagnostics, still goes through the filter.
    { terraform apply "$@" 2>&1 1>&3 3>&- | redact_helm_release_metadata >&2 3>&-; } 3>&1
    return
  fi
  local attempt=1 status copy_status
  local -a pipe_status
  APPLY_OUTPUT_FILE=$(mktemp)
  while :; do
    trap 'rm -f "$APPLY_OUTPUT_FILE"' EXIT
    # PIPESTATUS is read in both branches because the if is what keeps a
    # failed pipeline from tripping errexit, and it is reset by the next
    # command either way.
    if terraform apply "$@" 2>&1 | redact_helm_release_metadata | tee -i "$APPLY_OUTPUT_FILE"; then
      pipe_status=("${PIPESTATUS[@]}")
    else
      pipe_status=("${PIPESTATUS[@]}")
    fi
    status="${pipe_status[0]}"
    copy_status="${pipe_status[2]}"
    if [[ "$copy_status" -ne 0 ]]; then
      warn "could not keep a full copy of the apply output (tee exited $copy_status: a TMPDIR that filled, or 141 for a stdout closed early); a Cloud KMS retry is decided from what was kept"
    fi
    [[ "$status" -ne 0 ]] || break
    grep -Eq "$TERRAFORM_INTERRUPT_PATTERN" "$APPLY_OUTPUT_FILE" && break
    grep -Eq "$KMS_API_PROPAGATION_PATTERN" "$APPLY_OUTPUT_FILE" || break
    if [[ "$attempt" -ge "$KMS_API_PROPAGATION_ATTEMPTS" ]]; then
      warn "Cloud KMS still rejects requests $attempt attempts after this apply enabled it."
      warn "Nothing is lost: wait a few minutes and run it again; the apply continues where it stopped."
      break
    fi
    attempt=$((attempt + 1))
    warn "Cloud KMS was enabled minutes ago and has not finished propagating; it 403s some requests for a few minutes after a project's first enablement."
    warn "Waiting ${KMS_API_PROPAGATION_WAIT_SECONDS}s, then continuing the apply (attempt $attempt of $KMS_API_PROPAGATION_ATTEMPTS)."
    sleep "$KMS_API_PROPAGATION_WAIT_SECONDS"
    state_changed
    adopt_kms
    log "terraform apply (attempt $attempt)"
  done
  rm -f "$APPLY_OUTPUT_FILE"
  trap - EXIT
  return "$status"
}

fetch_cluster_credentials() {
  [[ -n "$CLUSTER_CONTEXT" ]] && return 0
  local cluster location project
  cluster=$(tfvar cluster_name)
  location=$(tfvar location)
  project=$(tfvar project_id)
  GKE_DNS_ENDPOINT_FLAG=""
  gke_dns_endpoint_flag "$cluster" "$location" "$project" || true
  # Unquoted on purpose: empty must contribute no argument. See gke_dns_endpoint.sh.
  # shellcheck disable=SC2086
  gcloud container clusters get-credentials "$cluster" --location "$location" \
    --project "$project" $GKE_DNS_ENDPOINT_FLAG >/dev/null 2>&1 || return 1
  # gcloud's own naming, as installer_common.sh's gke_context_name has it. Named
  # rather than read back from current-context, which another get-credentials
  # sharing this kubeconfig can move under a running teardown.
  CLUSTER_CONTEXT="gke_${project}_${location}_${cluster}"
}

delete_agent_cr() {
  local namespace names agent_name inst_label
  namespace=$(tfvar namespace)

  if ! fetch_cluster_credentials; then
    log "cluster unreachable; nothing to delete in-cluster"
    return 0
  fi

  # Enumerated rather than derived. The composition leaves platformAgent.name at
  # the chart's default, but extra_helm_values can override it, and the admission
  # webhook allows only one PlatformAgent per cluster — so whatever is in the
  # namespace is the one to delete.
  names=$(kubectl --context "$CLUSTER_CONTEXT" get platformagent -n "$namespace" -o name 2>/dev/null || true)
  [[ -n "$names" ]] || { log "no PlatformAgent to delete"; return 0; }

  while read -r ref; do
    [[ -n "$ref" ]] || continue
    log "deleting ${ref} and waiting for its finalizer"
    if kubectl --context "$CLUSTER_CONTEXT" delete "$ref" -n "$namespace" --wait --timeout=180s >/dev/null 2>&1; then
      log "${ref} deleted cleanly"
      continue
    fi

    # Only reachable when the operator cannot clear the finalizer — it is already
    # gone, or wedged. Clearing it by hand skips the finalizer's other job:
    # deleting the agent's cluster-scoped RBAC, which no owner reference
    # garbage-collects (docs/site .../install/uninstall.md). The cluster is
    # normally destroyed moments later, but a destroy can stop between the
    # release and the cluster, so delete the objects here as well.
    warn "finalizer did not clear in time; removing it so the namespace can terminate"
    kubectl --context "$CLUSTER_CONTEXT" patch "$ref" -n "$namespace" --type=merge \
      -p '{"metadata":{"finalizers":[]}}' >/dev/null 2>&1 || true
    # The operator's naming from k8s-operator/internal/controller
    # (platformagent_manifests.go, platformagent_controller.go, and
    # platformagent_a2a_callout.go): cluster-scoped RBAC and the JetStream
    # PVC that no owner reference reaps when the finalizer is stripped.
    agent_name="${ref##*/}"
    inst_label="${namespace}-${agent_name}"
    if [ "${#inst_label}" -gt "$K8S_LABEL_VALUE_MAX_LENGTH" ]; then
      inst_label="${inst_label:0:$K8S_LABEL_VALUE_MAX_LENGTH}"
      while [[ "$inst_label" =~ [-_.]$ ]]; do
        inst_label="${inst_label%?}"
      done
    fi
    kubectl --context "$CLUSTER_CONTEXT" delete clusterrolebinding \
      "kubeagents:minimal:${namespace}:${agent_name}" \
      "kubeagents:tokenreview:${namespace}:${agent_name}" \
      --ignore-not-found >/dev/null 2>&1 || true
    kubectl --context "$CLUSTER_CONTEXT" delete clusterrolebinding \
      -l "app.kubernetes.io/instance=${inst_label}" \
      --field-selector "metadata.name=kubeagents:a2a-callout-tokenreview:${namespace}:${agent_name}" \
      --ignore-not-found >/dev/null 2>&1 || true
    kubectl --context "$CLUSTER_CONTEXT" delete clusterrole \
      "kubeagents:minimal:${namespace}:${agent_name}" \
      "kubeagents:tokenreview:${namespace}:${agent_name}" \
      --ignore-not-found >/dev/null 2>&1 || true
    # The bus StatefulSet is marked for deletion before its claims go: a
    # claim deleted while the StatefulSet still creates pods is recreated with
    # one and outlives it, pinned to that pod's zone, where a reinstall's
    # server may never fit. Once marked, it creates none, so there is no need
    # to wait for its pods (the operator's handleDeletion keeps the same order).
    kubectl --context "$CLUSTER_CONTEXT" delete statefulset -n "$namespace" \
      -l "app.kubernetes.io/instance=${inst_label}" \
      --field-selector "metadata.name=${agent_name}-a2a-nats" \
      --cascade=foreground --ignore-not-found --wait=false >/dev/null 2>&1 || true
    # One JetStream claim per bus server, up to three (spec.harness.tuning.busReplicas).
    for ordinal in 0 1 2; do
      kubectl --context "$CLUSTER_CONTEXT" delete pvc -n "$namespace" \
        -l "app.kubernetes.io/instance=${inst_label}" \
        --field-selector "metadata.name=data-${agent_name}-a2a-nats-${ordinal}" \
        --ignore-not-found --wait=false >/dev/null 2>&1 || true
    done
  done <<<"$names"
}

# Defence in depth for the release teardown on a cluster this state did not
# create (#2246). terraform destroy uninstalls the releases through the helm
# provider, and the provider can do nothing and report success: hashicorp/helm
# 3.x's Delete returns early when its existence check fails, and that check
# reads ANY error -- a provider with no host, a 403, a timeout -- as "release
# not found". On a cluster this state created that leak dies with the cluster
# moments later, so this step only runs when the cluster outlives the destroy.
# Uninstalled here, the provider's refresh finds the release gone and drops it
# from state.
#
# Only releases this state installed, named from state rather than the
# configuration: a cert-manager the cluster already ran is not in state and is
# left alone. kube-agents goes first: its Certificate and Issuer are
# cert-manager kinds, removed while cert-manager is still running. The
# PlatformAgent's finalizer is already handled (delete_agent_cr), so the
# chart's pre-delete hook is a no-op and --wait has nothing left to hang on.
#
# helm is not a prerequisite of uninstall.sh or of this script, so a host
# without it is told and left to Terraform. A cluster that answered gcloud but
# not Helm stops the destroy here, before Terraform has removed anything:
# going on would report success over a release that is still running.
uninstall_helm_releases() {
  load_state
  local addr addresses=()
  for addr in "${CLUSTER_ADDRESSES[@]}"; do
    in_state "$addr" && return 0
  done
  for addr in "$HELM_RELEASE_ADDRESS" "$HELM_RELEASE_LEGACY_ADDRESS" "$CERT_MANAGER_RELEASE_ADDRESS"; do
    in_state "$addr" && addresses+=("$addr")
  done
  [[ ${#addresses[@]} -gt 0 ]] || return 0

  if ! command -v helm >/dev/null 2>&1; then
    warn "helm is not installed; leaving the Helm releases to terraform destroy"
    return 0
  fi
  if ! fetch_cluster_credentials; then
    warn "could not fetch credentials for the cluster; if it still exists, the Helm releases"
    warn "this state installed outlive the teardown and need a manual 'helm uninstall'"
    return 0
  fi

  local name namespace output line
  for addr in "${addresses[@]}"; do
    if ! name=$(state_attr "$addr" name) || ! namespace=$(state_attr "$addr" namespace); then
      warn "could not read $addr from state (terraform state show failed); re-run destroy, which is safe to re-run"
      exit 1
    fi
    if [[ -z "$name" || -z "$namespace" ]]; then
      warn "could not read the release name or namespace of $addr from state; leaving it to terraform destroy"
      continue
    fi
    # --all: a release left pending-install or uninstalling is still one to
    # remove, and the default listing hides it. Exit 0 with no line naming the
    # release is "not there" (a warning on stderr is not a release); a non-zero
    # exit is "could not ask". Checked first rather than passing
    # --ignore-not-found, which older helm 3 releases lack.
    if ! output=$(helm list --all --short --filter "^${name}\$" \
                    -n "$namespace" --kube-context "$CLUSTER_CONTEXT" 2>&1); then
      :
    elif ! grep -qxF -- "$name" <<<"$output"; then
      log "Helm release $namespace/$name is already gone"
      continue
    elif output=$(helm uninstall "$name" -n "$namespace" --kube-context "$CLUSTER_CONTEXT" \
                    --wait --timeout "$HELM_UNINSTALL_TIMEOUT" 2>&1); then
      log "uninstalled Helm release $namespace/$name"
      continue
    fi
    warn "could not uninstall Helm release $namespace/$name from $CLUSTER_CONTEXT; helm said:"
    while IFS= read -r line; do printf '     %s\n' "$line"; done <<<"$output" >&2
    warn "This state did not create the cluster, so the release would outlive the teardown."
    warn "Fix access to the cluster and re-run (destroy is safe to re-run), or remove it by hand:"
    warn "  helm uninstall $name -n $namespace --kube-context $CLUSTER_CONTEXT --wait"
    warn "If this host cannot get access back and the cluster's owner will remove the release, drop it"
    warn "from this install's state instead and re-run destroy: in terraform/examples/full-install, with"
    warn "the same KUBE_AGENTS_STATE_BUCKET as this run and after a plan has initialised that backend,"
    warn "  terraform state rm '$addr'"
    exit 1
  done
}

purge_backups() {
  # Deliberately not gated on enable_gke_backup_plan: a plan created while the
  # variable was true is still in state (and still owns backups) after it is
  # flipped off, and the describe below already handles the plan-absent case.
  local project location plan
  project=$(tfvar project_id)
  # Backup for GKE plans are regional, whatever the cluster location is.
  location=$(sed -E 's/-[a-z]$//' <<<"$(tfvar location)")
  # The gke-backup-plan module's own derivation for a null `name`, which is
  # the only value this composition ever passes (main.tf sets no name), so
  # the plan cannot be called anything else here.
  plan="$(tfvar cluster_name)-backup-plan"

  gcloud beta container backup-restore backup-plans describe "$plan" \
    --project "$project" --location "$location" >/dev/null 2>&1 || return 0

  local backups
  backups=$(gcloud beta container backup-restore backups list --project "$project" \
    --location "$location" --backup-plan "$plan" --format='value(name)' 2>/dev/null || true)
  [[ -n "$backups" ]] || { log "backup plan owns no backups"; return 0; }

  # The BackupPlan resource refuses to delete while any backup still references it,
  # so terraform destroy fails on it until these are gone.
  while read -r backup; do
    [[ -n "$backup" ]] || continue
    log "deleting backup ${backup##*/}"
    gcloud beta container backup-restore backups delete "${backup##*/}" \
      --project "$project" --location "$location" --backup-plan "$plan" --quiet >/dev/null 2>&1 ||
      warn "could not delete $backup; terraform destroy will fail on the backup plan"
  done <<<"$backups"
}

disable_deletion_protection() {
  # The cluster's state address depends on cluster_mode, and on whether the
  # state predates the mode switch (the autopilot resource used to carry no
  # index; the moved block renames it on the first plan, but this script can
  # run against a state that has not planned yet). create_cluster = false has
  # no cluster in state at all and falls through to return 0.
  local address="" candidate
  load_state
  for candidate in "${CLUSTER_ADDRESSES[@]}"; do
    if in_state "$candidate"; then
      address="$candidate"
      break
    fi
  done
  [[ -n "$address" ]] || return 0

  # Read what STATE records, not what the variable is configured to: state is
  # what the provider enforces on delete. The two disagree exactly when it
  # matters — after a destroy that stopped partway (state already false, and
  # the targeted apply below would try to re-create the KMS resources
  # forget_kms removed, 409ing every later run), or when someone set the
  # variable to false without an intervening apply (state still true, and
  # skipping here fails the destroy on the cluster).
  local recorded
  recorded=$(terraform state show -no-color "$address" 2>/dev/null |
    sed -n 's/^ *deletion_protection *= *//p' | head -1)
  [[ "$recorded" == "true" ]] || return 0

  log "clearing deletion_protection so the cluster can be destroyed"
  state_changed
  { terraform apply -input=false -auto-approve \
    -var="deletion_protection=false" -target="$address" 2>&1 >/dev/null |
    redact_helm_release_metadata >&2; }
}

# Terraform cannot delete a KMS key ring or key, but destroying the crypto key
# resource still schedules every version for destruction — leaving a key that
# exists and cannot encrypt. Forgetting these before the destroy is what keeps
# them genuinely untouched, so the next apply adopts a working key rather than a
# hollow one. They are re-imported by adopt-kms. The key's grant to the GKE
# service agent is forgotten too: the installs in the project that use the same
# key use it through that one grant, and destroying it would cut off their
# clusters. A grant left on a key that stays costs nothing. The agent's identity
# rides along with it; its destroy does nothing in GCP. The next apply puts both
# back in state with no import.
forget_kms() {
  load_state
  local address
  for address in \
    "${CLUSTER_KMS_ADDRESSES[@]}" \
    "$MINTER_KMS_KEY_ADDRESS" \
    "$MINTER_KMS_KEYRING_ADDRESS"; do
    in_state "$address" || continue
    log "forgetting $address (kept in GCP; back in state after the next apply)"
    state_changed
    terraform state rm "$address" >/dev/null 2>&1 ||
      warn "could not forget $address; the destroy may act on it in GCP (a key's versions are scheduled for destruction; the key's grant is revoked for the other clusters that use the key)"
  done
}

# A helm_release's `metadata` holds the release's full values as JSON, and the
# helm provider does not mark it sensitive. `values` itself prints as
# "(sensitive value)", but whenever the release changes (every image-tag bump)
# metadata turns "(known after apply)" and Terraform prints its OLD value in
# full -- and on destroy it prints it going to null. Those values can include
# the chart's credentials (credentials.data), so the metadata block is no place
# for a log that anyone else may read, a CI log above all.
#
# So everything Terraform prints for a plan, an apply, or a destroy
# goes through this filter: inside a helm_release, an attribute-style
# `metadata = {` (or `= [`) block is replaced by one line saying it was hidden,
# up to the bracket that closes it at the attribute's own column. The block is
# matched with or without a diff symbol before it: `terraform show`, and a
# plan that imports the release, print it with none. Everything else passes
# through unchanged. Colour codes and a trailing CR are stripped only for
# matching; every line that passes through is printed as received.
# Machine-readable output (`-json`) is not this filter's to parse.
#
# Terraform's diagnostics carry the values too. When the helm provider reports
# an "inconsistent result after apply", the diagnostic quotes the release's
# old and new metadata as cty.StringVal JSON, hard-wrapped over many lines, a
# secret possibly alone on one of them. So inside a diagnostic (the box Terraform
# draws from a bare corner line to a bare closing corner line, or, printed
# unframed, everything from its "Error:" or "Warning:" line on), from the first
# line of a helm_release diagnostic naming .metadata or carrying any cty value,
# or the first line anywhere holding a quoted JSON cty.StringVal, every line up
# to the closing corner is replaced by one line saying it was hidden. The error
# itself, the resource it names, and the frame stay. Diagnostics go to stderr,
# so every caller filters stderr too: run_redacted filters both streams for
# plan and destroy; an apply that asks at a terminal filters stderr only, so
# its prompt shows.
#
# It fails closed: a block whose closing bracket never comes, or a diagnostic
# whose closing corner never comes, hides the rest of the output, and says so
# at the end, rather than guess where the values stop.
#
# Three properties the callers rely on, each easy to lose:
#
#   exit status  this is the right-hand side of a pipe under `set -o pipefail`,
#                so terraform's own code -- including plan's -detailed-exitcode
#                2 -- is what the pipeline returns.
#   Ctrl-C       SIGINT goes to the whole foreground process group. Terraform
#                traps it and shuts down gracefully, writing state and
#                releasing the lock -- but only if it can still print: with the
#                filter dead, its next write hits a closed pipe and SIGPIPE
#                kills it mid-operation. So the filter ignores INT and TERM and
#                ends, as it always does, when terraform closes the pipe.
#                The ignore is set in the shell that runs this function, before
#                it starts anything, and awk inherits it: a bash that has
#                forked a child but not yet reached its wait dies of SIGINT,
#                so an ignore set only in the child leaves that gap open.
#                The calling shell stays deaf to INT and TERM afterwards, so
#                call this only as a pipeline element, which is its own
#                subshell.
#   streaming    output goes out line by line, so a long helm wait does not
#                look hung. fflush() covers gawk and BSD awk; mawk also
#                buffers its INPUT and needs -W interactive, which no other awk
#                accepts.
redact_helm_release_metadata() {
  trap '' INT TERM
  local awk_cmd=(awk) awk_version
  # A probe, not a step: an awk that rejects -W just is not mawk, so its
  # failure is the answer rather than an error. Captured whole, not piped into
  # `head | grep -q`, whose early exit would SIGPIPE awk and, under pipefail,
  # read a real mawk as "not mawk".
  awk_version="$(awk -W version </dev/null 2>&1)" || awk_version=""
  if [[ "$awk_version" == mawk* ]]; then
    awk_cmd=(awk -W interactive)
  fi
  "${awk_cmd[@]}" '
    function plain(s) { gsub(/\033\[[0-9;]*m/, "", s); sub(/\r$/, "", s); return s }
    function indent(s) { match(s, /^ */); return RLENGTH }
    {
      p = plain($0)
      if (skipping) {
        if (indent(p) == close_col && substr(p, close_col + 1, 1) == closer) {
          skipping = 0
        }
        next
      }
      if (diag_skipping) {
        if (p ~ /^ *╵ *$/) {
          diag_skipping = 0
          in_diag = 0
          helm_diag = 0
          print
          fflush()
        }
        next
      }
      # A diagnostic runs from a bare corner line to a bare closing corner, or,
      # printed unframed, from its "Error:" or "Warning:" line on. The box
      # characters are written as themselves, not as octal byte escapes: an awk
      # that reads UTF-8 (macOS awk, gawk) takes each as one character, which a
      # byte escape never matches; a byte-oriented awk sees the same bytes.
      if (p ~ /^ *╷ *$/) {
        in_diag = 1
        helm_diag = 0
      } else if (p ~ /^ *╵ *$/) {
        in_diag = 0
        helm_diag = 0
      } else if (!in_diag && p ~ /^ *(│ *)?(Error|Warning): /) {
        in_diag = 1
        helm_diag = 0
      }
      if (in_diag && p ~ /helm_release[.]/) {
        helm_diag = 1
      }
      if ((in_diag && helm_diag && p ~ /[.]metadata|cty[.][A-Za-z]+Val[(]/) || p ~ /cty[.]StringVal[(]"[{[]/) {
        frame = (p ~ /^ *│/) ? "│ " : ""
        print frame "(a helm_release value hidden by lifecycle.sh: it repeats every chart value, credentials included)"
        fflush()
        diag_skipping = 1
        next
      }
      if (p ~ /(resource|data) "/) {
        in_helm = (p ~ /resource "helm_release"/)
      }
      if (in_helm && p ~ /^ *((-\/\+|\+\/-|[~+-]) +)?metadata += *[{[] *$/) {
        close_col = index(p, "metadata") - 1
        closer = (p ~ /\[ *$/) ? "]" : "}"
        print substr(p, 1, close_col) "metadata = (hidden by lifecycle.sh: it repeats every chart value, credentials included)"
        fflush()
        skipping = 1
        next
      }
      print
      fflush()
    }
    END {
      if (skipping) {
        print "lifecycle.sh: a helm_release metadata block never closed; the rest of this output was hidden with it"
      }
      if (diag_skipping) {
        print "lifecycle.sh: a diagnostic carrying helm_release values never closed; the rest of this output was hidden with it"
      }
    }
  '
}

# run_redacted runs a command with its stdout and its stderr each through
# redact_helm_release_metadata, kept on their own streams. Terraform prints its
# diagnostics on stderr, and the helm provider's "inconsistent result after
# apply" diagnostic carries the release's values, so filtering stdout alone
# would let them through. The exit status is the command's own: each filter
# exits 0, and pipefail reports the command's code.
run_redacted() {
  { "$@" 2>&1 1>&3 3>&- | redact_helm_release_metadata >&2 3>&-; } 3>&1 | redact_helm_release_metadata
}

if [[ "${KUBE_AGENTS_SOURCE_ONLY:-false}" == "true" ]]; then
  return 0 2>/dev/null || exit 0
fi

# A lifecycle.sh killed by a signal the EXIT trap cannot see (SIGKILL, an
# OOM-kill, a lost machine) leaves the two import overrides behind, and a
# plan or apply that merged the scope one would resolve every declared
# selector to no members. Whatever subcommand runs next clears them before
# terraform reads the configuration; an import rewrites them first anyway.
drop_override

case "${1:-}" in
  adopt-kms)
    shift
    ensure_init
    forget_unmanaged_cluster_kms
    adopt_kms
    ;;
  plan)
    shift
    # Read-only, and every argument here is what makes it so:
    #
    #   readonly       do not create the state bucket (see ensure_backend)
    #   -lock=false    do not take the state lock, so a plan can never block or
    #                  be blocked by the apply it is reporting on
    #   -input=false   never prompt; this runs unattended
    #
    # adopt_kms and adopt_pubsub are deliberately absent: both run
    # `terraform import`, which writes state. A plan against an install that
    # needs adoption therefore shows the resources as "to create" — which is
    # honest about what a plan alone can tell you, and the apply below is what
    # adopts them.
    #
    # -detailed-exitcode passes through from the caller rather than being set
    # here, because it changes the meaning of a non-zero exit: 2 stops meaning
    # "failed" and starts meaning "there are changes". Only a caller that knows
    # to treat 2 as a report should ask for it.
    ensure_init readonly
    log "terraform plan"
    run_redacted terraform plan -lock=false -input=false "$@"
    ;;
  teams-backend)
    shift
    # The value alone on stdout, for the caller to read
    # (refuse_teams_backend_hermes_in_terraform_values in
    # scripts/installer/installer_common.sh). The init is the one
    # ensure_backend makes before a backend is described: a variable is read
    # from the configuration, so no state bucket must exist and none is made,
    # and an install that has none yet is still served by the apply. Console
    # does not read TF_CLI_ARGS_apply: the caller hands its -var and -var-file
    # words over in TF_CLI_ARGS_console, which console reads on its own, so
    # no value is on a command line.
    terraform init -backend=false -input=false >/dev/null || {
      warn "terraform init -backend=false failed; run it by hand to see why"
      exit 1
    }
    tf_expr "$TEAMS_BACKEND_EXPR"
    ;;
  apply)
    shift
    ensure_init
    log "verifying pre-apply safety guards (cluster, IAM, KMS)..."
    guard_cluster_ownership
    guard_gsa_identity
    guard_kms_identity
    guard_release_namespace
    guard_standard_node_count
    guard_node_pool_shape
    guard_gvisor_pool_teardown
    guard_pubsub_subscription
    guard_drift_adoption
    guard_stockout_adoption
    forget_unmanaged_cluster_kms
    guard_minter_key
    log "checking pre-existing GCP resources to adopt (KMS, Pub/Sub)..."
    adopt_kms
    adopt_pubsub
    log "terraform apply"
    # No -input=false: this prompts like plain `terraform apply` does. Pass
    # -auto-approve through ARGS for unattended runs. run_apply says which
    # invocations are filtered and retried and which run once.
    run_apply "$@"
    ;;
  destroy)
    shift
    ensure_init
    # Confirm before the FIRST side effect, not at terraform's own prompt: by
    # the time `terraform destroy` asks, this script has already deleted the
    # PlatformAgent CR, uninstalled the Helm releases on a cluster this state
    # did not create, permanently deleted every backup the plan owns,
    # cleared deletion_protection, and forgotten the KMS state entries — and
    # answering "no" there undoes none of it. One gate, up front; once passed,
    # -auto-approve is appended so terraform does not present a second gate
    # that falsely implies the operation can still be stopped cleanly.
    auto=false
    for arg in "$@"; do [[ "$arg" == "-auto-approve" ]] && auto=true; done
    if [[ "$auto" != "true" ]]; then
      warn "destroy starts with irreversible steps BEFORE terraform runs:"
      warn "  - delete the live PlatformAgent CR (force-clearing its finalizer if wedged)"
      warn "  - on a cluster this state did not create, uninstall the Helm releases it installed"
      warn "  - permanently delete EVERY backup the backup plan owns"
      warn "  - clear the cluster's deletion protection"
      warn "  - forget the KMS resources from state (kept in GCP, re-adopted on apply)"
      read -r -p "Type 'yes' to destroy everything, anything else to abort: " answer
      if [[ "$answer" != "yes" ]]; then
        log "aborted before any change was made"
        exit 1
      fi
      set -- "$@" -auto-approve
    fi
    # The CR is deleted in the configured namespace; a configuration that
    # names a different one from the release's would skip it and leave its
    # finalizer for terraform destroy to trip over.
    guard_release_namespace
    delete_agent_cr
    uninstall_helm_releases
    purge_backups
    disable_deletion_protection
    forget_kms
    log "terraform destroy"
    # deletion_protection is passed again because destroy re-evaluates the config,
    # and the variable's default would otherwise reinstate the guard. Filtered,
    # since destroy prints every release value going to null.
    run_redacted terraform destroy -var="deletion_protection=false" "$@"
    log "done. The KMS key rings remain in the project by design — GCP cannot"
    log "delete them — and so does the cluster key's grant to the GKE service"
    log "agent when this install made it, which other installs that use the key"
    log "need. The next 'lifecycle.sh apply' adopts the key rings and puts the"
    log "grant back in state."
    ;;
  *)
    # The line range is the header comment above, so it moves whenever that
    # comment grows. It ends at the blank comment line before `set -euo
    # pipefail`.
    sed -n '2,116p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 1
    ;;
esac
