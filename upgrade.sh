#!/usr/bin/env bash
# ==============================================================================
# 🔄 Kubernetes Agentic Harness (kube-agents) Lifecycle Upgrade Engine
# ==============================================================================
# Modular CLI tool for Day-2 upgrades of the Platform Agent harness and operator.
#
# Usage:
#   ./upgrade.sh [options]
#   curl -fsSL https://raw.githubusercontent.com/gke-labs/kube-agents/<RELEASE_VERSION>/upgrade.sh | bash -s -- \
#     --non-interactive --gcp-project-id="my-gcp-project" --gke-cluster-name="platform-agent-host"
#
# The release-pinned script carries its own version, so no image tag is passed.
# It upgrades the install whose checkout the installer left in $HOME/kube-agents,
# reading the install.env in it; KUBE_AGENTS_INSTALL_ENV points at a
# configuration held somewhere else. The upgrade refuses to re-render cluster
# configuration without one.
# ==============================================================================

set -Eeuo pipefail

# This script's own name, for the abort banner when it runs piped through
# stdin (curl | bash): bash then has no file to name its frames after.
UPGRADE_SCRIPT_NAME="upgrade.sh"

# ANSI Color Tokens
C_CYAN="\033[1;36m"
C_GREEN="\033[1;32m"
C_YELLOW="\033[1;33m"
C_RED="\033[1;31m"
C_BOLD="\033[1m"
C_RESET="\033[0m"

# Sourced/baked release version. On developer checkouts (main), this is empty.
# Release automation stamps this value (e.g. BAKED_RELEASE_VERSION="0.2.0") when publishing a GA release.
BAKED_RELEASE_VERSION=""

# Where the upgrade engine is fetched from when this script runs outside a
# checkout. install.sh and uninstall.sh carry the same URL, each needing it
# before it has a checkout to read it from; tests/test_install_script.py pins
# the three equal.
KUBE_AGENTS_REPO_URL="https://github.com/gke-labs/kube-agents.git"
# Where install.sh leaves the sources when it runs as curl | bash, and so where
# this script looks for them rather than fetching its own copy: that checkout is
# also where the install's install.env lives.
#
# A function rather than a constant so that HOME expands only when a clone is
# needed: a run from a checkout never looks for one, and HOME is unset in some
# service environments (a systemd system unit, a container with no passwd
# entry), where `set -u` would otherwise stop the script on this line.
kube_agents_clone_dir() { printf '%s/kube-agents' "${HOME:?the upgrader looks for the install checkout under HOME when it does not run from one}"; }
# A path every kube-agents revision tracks, back to release 0.1.0. An existing
# clone is moved to the requested release only when its HEAD tracks this file,
# so a repository that merely shares the directory name is left alone.
KUBE_AGENTS_CLONE_MARKER="install.sh"
KUBE_AGENTS_INSTALLER_COMMON_MARKER="scripts/installer/installer_common.sh"
# The fetch depth the fresh clone uses, and that a clone which is already
# shallow (one an earlier install left) keeps; a complete clone is fetched
# without it so it does not become shallow.
KUBE_AGENTS_FETCH_DEPTH_OPT="--depth=1"
# The file an unpacked release bundle carries to say which release it is.
# package_release_bundle.sh writes it into every bundle it produces, with
# `version=` and `tag=` both set to the release tag.
readonly KUBE_AGENTS_RELEASE_BUNDLE_MARKER=".release-bundle"
# The schema the re-tag modes filter the release's recorded values against,
# relative to the sources this run applies.
readonly KUBE_AGENTS_VALUES_SCHEMA="charts/kube-agents/values.schema.json"
# The composition a full upgrade applies, where lifecycle.sh runs, relative to
# the same sources.
readonly KUBE_AGENTS_COMPOSITION_DIR="terraform/examples/full-install"
readonly SIZING_PROFILE_SCHEMA_JQ='.properties.platformAgent.properties.deployment.properties.sizingProfile != null'
readonly RETAG_SIZING_PROFILE_JQ='.platformAgent.deployment.sizingProfile // ""'
# The once-only notice for an install.env that records request redaction off
# (#8467), and the file beside install.env that records it was given.
readonly REDACTION_DEFAULT_NOTICE_ID="redaction-on-by-default-8467"
readonly INSTALL_NOTICES_FILE_NAME=".install-notices"
readonly PLATFORM_AGENT_SIZING_PROFILE_DEFAULT="auto"
readonly UPGRADE_PLATFORM_AGENT_CRD_NAME="platformagents.kubeagents.x-k8s.io"
readonly UPGRADE_CRD_SIZING_PROFILE_JQ='[.spec.versions[]? | select(.storage == true or .served == true) | .schema.openAPIV3Schema.properties.spec.properties.deployment.properties.sizingProfile] | map(select(. != null)) | length > 0'
readonly UPGRADE_KUBECTL_PROBE_TIMEOUT="10s"
readonly UPGRADE_CRD_PROBE_UNREADABLE_RC=2
readonly UPGRADE_SIZING_PROFILE_VALUES="small medium fleet auto"
readonly UPGRADE_SIZING_PROFILE_CHOICES="small | medium | fleet | auto"
# What marks a commit as a breaking change: a `type!:` subject or a BREAKING
# CHANGE footer. The same patterns as commit_messages_have_breaking_change in
# scripts/release/common.sh, which picks the version bump, held here because
# the tree this run sources may be an older release's that predates that file's
# helpers. tests/test_upgrade_script.py checks the two agree.
readonly BREAKING_CHANGE_SUBJECT_REGEX='^[a-z]+(\([^)]+\))?!:'
readonly BREAKING_CHANGE_FOOTER_REGEX='^[[:space:]]*BREAKING[ -]CHANGE:[[:space:]]+'
# The site's rollback page, which a refused downgrade names: it has the steps a
# breaking change asks for.
readonly ROLLBACK_DOC="https://kubeagents.dev/deploy/rollback/"
# The downgrade check reads commit messages and ancestry only, so a history it
# has to fetch carries commits and no trees or file contents.
readonly DOWNGRADE_HISTORY_FETCH_FILTER="--filter=tree:0"
readonly DOWNGRADE_HISTORY_DIR_TEMPLATE="kube-agents-history.XXXXXX"
readonly DOWNGRADE_LOG_FILE_TEMPLATE="kube-agents-commits.XXXXXX"
# Where the downgrade check reads the installed tags: the agent and operator
# containers. The Deployment names default to installer_common.sh's, which the
# check cannot rely on, since it reads them before or without that file.
readonly DOWNGRADE_AGENT_DEPLOYMENT_DEFAULT="platform-agent-gateway"
readonly DOWNGRADE_AGENT_CONTAINER="platform-agent"
readonly DOWNGRADE_OPERATOR_DEPLOYMENT_DEFAULT="kube-agents-controller-manager"
readonly DOWNGRADE_OPERATOR_CONTAINER="manager"
# The upgrade support window (#10344, #10346): an install
# moves forward straight from a release published in the last
# UPGRADE_WINDOW_DAYS days, and from an older one only through the stepping
# stone. It applies to 0.x now, by decision, ahead of 1.0.0. The publish dates
# are read from UPGRADE_RELEASE_DATES_FILE in the sources this run applies,
# which the release job extends after each release
# (scripts/release/open_upgrade_relabel_pr.sh); a release it does not list is
# not checked. The site's upgrade page has the steps.
readonly UPGRADE_WINDOW_DAYS=30
readonly UPGRADE_RELEASE_DATES_FILE="scripts/release/release-dates.txt"
readonly UPGRADE_DOC="https://kubeagents.dev/install/upgrade/"
# The one stepping stone until the release job marks one each month (#10347),
# when the check reads those tags instead: 0.63.0, the newest release when the
# window was first enforced. An install older than it and outside the window
# upgrades to it first.
readonly UPGRADE_STEPPING_STONE="0.63.0"
# A release's own script, which upgrades to that release: the stone's is the
# step a refusal names, since this script refuses sources of another release.
readonly UPGRADE_RELEASE_SCRIPT_URL_BASE="https://raw.githubusercontent.com/gke-labs/kube-agents"
# Admission budget defaults matching the operator (platformagent_manifests.go);
# used to flag live CRs whose overrides put memoryBudgetMiB below workerRssCapMiB.
readonly ADMISSION_DEFAULT_MEMORY_BUDGET_MIB=4096
readonly ADMISSION_DEFAULT_WORKER_RSS_CAP_MIB=1536
readonly ADMISSION_MEMORY_BUDGET_FLOOR_MIB=512
readonly DEFAULT_PLATFORM_AGENT_CR_NAME="platform-agent"
readonly ADMISSION_BYTES_PER_MIB=$((1024 * 1024))
readonly ADMISSION_QTY_RE='^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*([A-Za-z]*)\s*$'
readonly ADMISSION_QTY_BIN_BASE=1024
readonly ADMISSION_QTY_DEC_BASE=1000
readonly ADMISSION_QTY_MILLI_SCALE="0.001"
readonly ADMISSION_BIN_SUFFIXES="Ki,Mi,Gi,Ti,Pi,Ei"
readonly ADMISSION_DEC_SUFFIXES="k,M,G,T,P,E"
readonly ADMISSION_DEC_UPPER_K="K"
readonly ADMISSION_MILLI_SUFFIX="m"

# Default CLI Configuration
PARAM_UPGRADE_MODE="full"
PARAM_NON_INTERACTIVE="false"
PARAM_DRY_RUN="false"
# --plan and --dry-run are both previews and are deliberately not the same one.
# --dry-run answers offline, from configuration alone, and never contacts the
# install. --plan answers from the install's real Terraform state, so it needs
# credentials and it is the only one of the two that can tell you an
# environment has drifted from the composition on main.
PARAM_PLAN="false"
PARAM_KEEP_IMAGE_TAG="false"
# Off by default: the run asks the registry for the target's images before its
# first write (check_target_images_exist). The flag is the way through for a
# registry that answers "not found" for an image the cluster can still pull.
PARAM_SKIP_IMAGE_CHECK="false"
# Off by default: a key the target chart no longer declares is as often a
# renamed setting as a newer release's addition, and dropping it silently would
# take the setting off the release. A rollback to an older release passes it.
PARAM_DROP_UNDECLARED_VALUES="false"
# Off by default: a commit marked breaking can leave state on the cluster that
# the older release cannot read, so a rollback across one is refused unless
# the operator has read the commits the refusal names and asks for it.
PARAM_ALLOW_BREAKING_DOWNGRADE="false"
PARAM_ALLOW_NODE_POOL_DESTROY="false"
PARAM_PROJECT_ID=""
PARAM_CLUSTER_NAME=""
PARAM_REGION=""
# Empty means "whatever the loaded configuration says", which is how this ran
# before the flag existed: the namespace came from install.env alone.
PARAM_AGENT_NAMESPACE=""
PARAM_PLATFORM_AGENT_SIZING_PROFILE=""
PARAM_PLATFORM_AGENT_SIZING_PROFILE_PASSED="false"
PARAM_IMAGE_TAG="${IMAGE_TAG:-${BAKED_RELEASE_VERSION:-}}"
# Whether that default came from the baked version alone: the one default a
# release-line checkout past its stamp takes back (see
# drop_baked_default_on_a_line_checkout_past_it). parse_args clears it when
# --image-tag is passed, which is not a default.
IMAGE_TAG_DEFAULTED_FROM_BAKED="false"
if [ -z "${IMAGE_TAG:-}" ] && [ -n "${BAKED_RELEASE_VERSION:-}" ]; then
  IMAGE_TAG_DEFAULTED_FROM_BAKED="true"
fi
TEMP_REPO_DIR=""
DOWNGRADE_HISTORY_DIR=""
DOWNGRADE_HISTORY_SOURCE=""
# Set when this run detached the install's own checkout onto the target
# release. Everything that can still refuse the upgrade — the configuration
# load, the missing-project exit, the credentials fetch, the Helm release
# guard, the KMS and service-account guards, Terraform itself — runs after that
# move, so a run that fails one of them would otherwise leave the operator's
# directory on a revision the cluster is not on, and the next install.sh,
# uninstall.sh or hand-run terraform in it would drive an N+1 engine against an
# N install. The move is undone on a failed exit, and only while nothing has
# been applied yet: once the first object is on the cluster the checkout and
# the install are converging, and putting it back would be the lie instead.
MOVED_CHECKOUT_DIR=""
MOVED_CHECKOUT_PREV_HEAD=""
MOVED_CHECKOUT_PREV_BRANCH=""
MOVED_CHECKOUT_TFVARS_PATH=""
MOVED_CHECKOUT_PREV_TFVARS=""
UPGRADE_APPLY_STARTED="false"
HELM_RELEASE_REPAIRED="false"
# Set when the sources came from a checkout that was already on disk rather
# than from a fetch this run made. See verify_local_source_ref: a tag in a
# directory this run did not fetch is only as trustworthy as wherever it came
# from, and before this arm existed the tagged path always fetched from
# KUBE_AGENTS_REPO_URL.
SOURCES_ADOPTED_CHECKOUT="false"

# ─── Process Lock File ───────────────────────────────────────────────────────
# install.sh and uninstall.sh have always taken one; the upgrade had not, and
# it now moves $HOME/kube-agents onto the release it is applying. Two runs at
# once would take turns detaching that one checkout while both read terraform
# and charts out of it, so the second would apply a composition assembled from
# whichever revision the first had it on at the time.
#
# Same lock file as install.sh: both front doors adopt and move the one
# checkout in $HOME/kube-agents (each detaches its HEAD with its own
# refresh_existing_clone; this script also returns it with
# restore_moved_checkout on a pre-apply refusal), and both write
# gitignored terraform.tfvars under its composition directory. An install and an
# upgrade running at once would take turns moving that one directory while both
# read terraform and charts out of it.
#
# The KUBE_AGENTS_SOURCE_ONLY guard is install.sh's and is load-bearing here
# too -- the test suite sources this file, and a lock taken at source time
# would make the suite serialise against itself.
LOCK_FILE="${KUBE_AGENTS_LOCK_FILE:-/tmp/kube-agents-install.lock}"
if [ "${KUBE_AGENTS_SOURCE_ONLY:-false}" != "true" ] && command -v flock >/dev/null 2>&1; then
  if ( : >"$LOCK_FILE" ) 2>/dev/null && exec 200>"$LOCK_FILE"; then
    if ! flock -n 200 2>/dev/null; then
      echo -e "  \033[93m⚠ Another instance of the kube-agents installer or upgrade is currently running. Exiting.\033[0m" >&2
      exit 1
    fi
  fi
fi

# Remember the gitignored terraform.tfvars in an adopted checkout before
# write_tfvars_from_state overwrites it for the target release. A git checkout
# back to the previous revision leaves untracked and gitignored files behind, so
# without this a run that refuses after write_tfvars_from_state (the KMS or
# service-account guard in full mode) would return the checkout to N while
# leaving N+1's terraform.tfvars sitting in its composition directory.
snapshot_moved_checkout_tfvars() {
  local tfvars_path="$1"
  [ -n "$MOVED_CHECKOUT_DIR" ] || return 0
  MOVED_CHECKOUT_TFVARS_PATH="$tfvars_path"
  if [ -f "$tfvars_path" ]; then
    MOVED_CHECKOUT_PREV_TFVARS="$(umask 077 && mktemp "${TMPDIR:-/tmp}/kube-agents-prev-tfvars.XXXXXX")"
    cp -p "$tfvars_path" "$MOVED_CHECKOUT_PREV_TFVARS"
  fi
}

restore_moved_checkout() {
  [ -n "$MOVED_CHECKOUT_DIR" ] || return 0
  [ -d "$MOVED_CHECKOUT_DIR" ] || return 0
  local target="$MOVED_CHECKOUT_PREV_HEAD" what="$MOVED_CHECKOUT_PREV_HEAD"
  if [ -n "$MOVED_CHECKOUT_PREV_BRANCH" ]; then
    target="$MOVED_CHECKOUT_PREV_BRANCH"
    what="branch '${MOVED_CHECKOUT_PREV_BRANCH}'"
  fi
  if [ -n "$MOVED_CHECKOUT_TFVARS_PATH" ]; then
    if [ -n "$MOVED_CHECKOUT_PREV_TFVARS" ] && [ -f "$MOVED_CHECKOUT_PREV_TFVARS" ]; then
      mv -f "$MOVED_CHECKOUT_PREV_TFVARS" "$MOVED_CHECKOUT_TFVARS_PATH"
    else
      rm -f -- "$MOVED_CHECKOUT_TFVARS_PATH"
    fi
    MOVED_CHECKOUT_TFVARS_PATH=""
    MOVED_CHECKOUT_PREV_TFVARS=""
  fi
  # Best effort by necessity: this runs from the EXIT trap of a run that has
  # already failed, and a checkout the operator has since edited is theirs to
  # resolve. Say so either way rather than restoring silently.
  if git -C "$MOVED_CHECKOUT_DIR" checkout --quiet "$target" 2>/dev/null; then
    local pre_apply_repairs=""
    if [ "${SESSION_KV_KEYS_PATCHED:-false}" = "true" ] || [ "${SANDBOX_KEYS_PATCHED:-false}" = "true" ]; then
      pre_apply_repairs="reconciling Secret keys in step 3"
    fi
    if [ "${HELM_RELEASE_REPAIRED:-false}" = "true" ]; then
      if [ -n "$pre_apply_repairs" ]; then
        pre_apply_repairs="${pre_apply_repairs} and repairing the pending Helm release"
      else
        pre_apply_repairs="repairing the pending Helm release"
      fi
    fi
    if [ -n "$pre_apply_repairs" ]; then
      print_info "The new release was not applied (after ${pre_apply_repairs}), so ${MOVED_CHECKOUT_DIR} was returned to ${what}."
    else
      print_info "Nothing was applied, so ${MOVED_CHECKOUT_DIR} was returned to ${what}."
    fi
  else
    print_warning "Could not return ${MOVED_CHECKOUT_DIR} to ${what}; it is still on the revision this run checked out. 'git -C ${MOVED_CHECKOUT_DIR} checkout ${target}' undoes it."
  fi
  MOVED_CHECKOUT_DIR=""
}

cleanup() {
  local exit_code="$?"
  if [ "$exit_code" -ne 0 ] && [ "$UPGRADE_APPLY_STARTED" != "true" ]; then
    restore_moved_checkout
  fi
  if [ -n "$MOVED_CHECKOUT_PREV_TFVARS" ] && [ -f "$MOVED_CHECKOUT_PREV_TFVARS" ]; then
    rm -f -- "$MOVED_CHECKOUT_PREV_TFVARS"
  fi
  if [ -n "$TEMP_REPO_DIR" ] && [ -d "$TEMP_REPO_DIR" ]; then
    rm -rf -- "$TEMP_REPO_DIR"
  fi
  if [ -n "$DOWNGRADE_HISTORY_DIR" ] && [ -d "$DOWNGRADE_HISTORY_DIR" ]; then
    rm -rf -- "$DOWNGRADE_HISTORY_DIR"
  fi
  if declare -F remove_run_kubeconfig >/dev/null; then
    remove_run_kubeconfig
  fi
}
trap cleanup EXIT

on_error() {
  local exit_code="$1"
  local line_no="$2"
  local bash_cmd="$3"
  # An inherited firing inside a subshell: `set -E` hands this trap to every
  # `$(...)`, and a probe whose miss the caller handles (`if !`, `||`) still
  # fires it there on bash 3.2 (macOS's /bin/bash) before the caller is
  # consulted. The parent decides: it prints the banner and writes the report
  # itself when the failure reaches it, and nothing when it is handled. Exit,
  # not return: command substitution does not inherit errexit, so a returning
  # handler would let a multi-step probe run on past its failure. Process
  # substitution (`< <(...)`) keeps the counter at 0 on bash 3.2 and clears
  # the trap inline instead.
  if [ "${BASH_SUBSHELL:-0}" -gt 0 ]; then
    exit "$exit_code"
  fi
  # The frame that ran the failing command: a sourced library's file and the
  # function it was in, or this script and `main` at top level. $LINENO alone
  # counts from the top of whichever file the command sat in, so a bare line
  # number sent the reader to that line of upgrade.sh instead. Piped through
  # stdin, bash labels this script's frames `main` (bash 5.2), after $0 (bash
  # 5.3, measured: `bash` for the documented one-liner, `/bin/bash` when the
  # interpreter is invoked by path, `sh` where that is bash), or not at all
  # (bash 3.2); all read as the script by name. The $0 of a stdin or -c
  # script is the shell as invoked, and resolves to the running interpreter,
  # $BASH; a frame run from a file (`bash ./upgrade.sh`) is labelled $0 on
  # every bash too, and that $0 is the script, not $BASH, which keeps its
  # path. A sourced file is never $0, whatever it is named.
  local source_file="${BASH_SOURCE[1]:-}"
  case "$source_file" in
    ""|main) source_file="$UPGRADE_SCRIPT_NAME" ;;
    "$0")
      if [ "$(command -v -- "$0" 2>/dev/null || true)" = "$BASH" ]; then
        source_file="$UPGRADE_SCRIPT_NAME"
      fi
      ;;
  esac
  local func_name="${FUNCNAME[1]:-main}"
  echo -e "\n${C_RED}${C_BOLD}✗ Upgrade error encountered at ${source_file}:${line_no} in ${func_name} (exit code ${exit_code}): ${bash_cmd}${C_RESET}" >&2
  write_report "FAILED" 2>/dev/null || true
  # A tfvars the generator was midway through writing is mode 600, carries
  # every secret this run was given, and is named one character from the file
  # the next reader would open. write_tfvars_from_state publishes the path
  # while the write is in flight and clears it after the mv.
  if [ -n "${TFVARS_TMP_FILE:-}" ] && [ -f "${TFVARS_TMP_FILE}" ]; then
    rm -f -- "${TFVARS_TMP_FILE}"
  fi
  exit "$exit_code"
}
trap 'on_error $? $LINENO "$BASH_COMMAND"' ERR

print_banner() {
  echo -e "${C_CYAN}${C_BOLD}"
  echo '==========================================================================='
  echo '🔄  Kubernetes Agentic Harness (kube-agents) Lifecycle Upgrade Engine'
  echo '==========================================================================='
  echo -e "${C_RESET}"
}

print_step() {
  echo -e "\n${C_CYAN}${C_BOLD}>>> $1 <<<${C_RESET}"
}

print_info() {
  echo -e "  ${C_CYAN}ℹ $1${C_RESET}"
}

print_success() {
  echo -e "  ${C_GREEN}✓ $1${C_RESET}"
}

print_warning() {
  echo -e "  ${C_YELLOW}⚠ $1${C_RESET}"
}

print_error() {
  echo -e "  ${C_RED}✗ $1${C_RESET}"
}

show_help() {
  print_banner
  cat << EOF
Usage: ./upgrade.sh [OPTIONS]

Options:
  --upgrade-mode, -m MODE  Upgrade mode: full, harness, operator (Default: full)
  --non-interactive, -y    Automated execution mode (no interactive prompts)
  --plan                   Report what a full upgrade would change, against the
                           install's real Terraform state. Changes nothing.
                           Exit 0 = in sync, 2 = there are changes, 1 = error.
  --dry-run                Preview upgrade plan and configuration state without touching cloud resources
  --gcp-project-id ID      GCP Target Project ID
  --gke-cluster-name NAME  GKE Target Cluster Name
  --gcp-region REGION      GKE GCP Region
  --agent-namespace NS     Kubernetes namespace the release lives in
                           (default: the install's own, else kubeagents-system)
  --sizing-profile PROFILE PlatformAgent spec.deployment.sizingProfile preset
                           (auto | small | medium | fleet; defaults to
                           PLATFORM_AGENT_SIZING_PROFILE in install.env or auto)
  --image-tag TAG          Validated immutable release tag or full commit SHA.
                           Developer and CI/CD testing only: an official release
                           bakes its own version into this script and upgrades to
                           it, so an upgrade to a published release passes no tag.
  --keep-image-tag         Upgrade everything except the images, leaving them on
                           the tag the install already serves. Use instead of
                           --image-tag, not alongside it; a script carrying a
                           baked release version already has one, and refuses it,
                           unless it runs from a release-line checkout past that
                           release, which carries no version of its own to keep.
  --skip-image-check       Do not ask the registry for the target's images
                           before the first write. By default an image the
                           registry does not hold, and this install uses,
                           stops the upgrade with nothing changed.
  --drop-undeclared-values With --upgrade-mode=operator or harness, drop the
                           release's recorded values the target chart's schema
                           does not declare, instead of refusing the upgrade
                           over them. For a rollback to an older release.
  --allow-breaking-downgrade
                           Continue a move that leaves behind a commit marked
                           as a breaking change: a rollback to an older release,
                           or a commit build moved to a release that lacks it.
                           Without it the move is refused and each commit named.
  --allow-node-pool-destroy
                           Let a full upgrade destroy the gVisor node pool
                           (ENABLE_GVISOR="false" on a Standard install that runs
                           one). Without it the apply refuses, so a lost or
                           wrong install.env line cannot take the pool away.
  --help, -h               Show this help message

Examples:
  # Perform full atomic upgrade of harness, operator, and skills
  ./upgrade.sh --non-interactive --gcp-project-id="my-gcp-project" --gke-cluster-name="platform-agent-host"

  # Dry-run upgrade preview
  ./upgrade.sh --dry-run --upgrade-mode=full

  # What has this install drifted from? Holds the image tag at the one
  # Terraform state records, so the report is composition drift, not image lag.
  ./upgrade.sh --plan
EOF
}

validate_immutable_ref() {
  local ref="${1:-}"
  if [ -z "$ref" ]; then
    print_error "--image-tag is required; use a validated release tag or full commit SHA."
    return 1
  fi
  case "$ref" in
    latest|main|master|HEAD)
      print_error "Mutable image/source ref '$ref' is not supported. Use a validated release tag or full commit SHA."
      return 1
      ;;
  esac
  if [[ ! "$ref" =~ ^[0-9a-fA-F]{40}$ ]] \
    && [[ ! "$ref" =~ ^[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.-]+)?$ ]]; then
    print_error "Image/source ref must be a full 40-character commit SHA or a pure numeric SemVer release tag (X.Y.Z, e.g. 0.1.0)."
    return 1
  fi
}

json_escape() {
  local value="${1:-}"
  value=${value//\\/\\\\}
  value=${value//\"/\\\"}
  value=${value//$'\n'/\\n}
  value=${value//$'\r'/\\r}
  value=${value//$'\t'/\\t}
  printf '%s' "$value"
}

random_hex_32() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 32
  else
    # head reads a fixed count from a file, so no SIGPIPE reaches the producer
    # and `set -o pipefail` stays satisfied.
    head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n'
  fi
}

# Add the pod-scoped Session KV keys to an existing Secret that predates them.
#
# A fresh install generates these (the composition's random_password
# resources), and the harness/operator fast paths never touch
# platform-agent-secrets — their `helm upgrade`
# re-tags images over the release's recorded values, so a Secret from an old
# enough install keeps missing the keys until something adds them. The
# operator marks both Secret references optional, so
# a Secret without the keys yields containers without the variables rather than
# a failed mount — and the k8s-event-watcher treats an empty --token-env
# variable as fatal, so it exits on every start and NO cluster events are
# watched from that moment on, in a container that stays Ready throughout. The
# Session KV server answering 503 and unstable pseudonyms are the visible half;
# the dead watcher is the half that needs this backfill.
#
# Additive only. An existing value is never rewritten: rotating SESSION_KV_SALT
# re-anonymises every user, severing their past sessions from their future ones.
SESSION_KV_KEYS_PATCHED="false"
backfill_session_kv_keys() {
  local namespace="$1"
  local secret_name="$PLATFORM_AGENT_SECRET"

  if ! kubectl get secret "$secret_name" -n "$namespace" >/dev/null 2>&1; then
    print_warning "Secret '$secret_name' not found in '$namespace'; skipping the Session KV key backfill."
    print_info "Whatever manages that Secret (Helm with credentials.create, Terraform, or your own secret store) must supply SESSION_KV_API_KEY and SESSION_KV_SALT."
    return 0
  fi

  local key existing
  for key in SESSION_KV_API_KEY SESSION_KV_SALT; do
    existing="$(kubectl get secret "$secret_name" -n "$namespace" -o jsonpath="{.data.$key}" 2>/dev/null || echo "")"
    if [ -n "$existing" ]; then
      print_info "$key is already present; leaving it untouched."
      continue
    fi
    print_info "Generating the missing $key into Secret '$secret_name'..."
    kubectl patch secret "$secret_name" -n "$namespace" --type=merge \
      -p "{\"stringData\":{\"$key\":\"$(random_hex_32)\"}}" >/dev/null
    SESSION_KV_KEYS_PATCHED="true"
  done

  if [ "$SESSION_KV_KEYS_PATCHED" = "true" ]; then
    print_success "Session KV keys backfilled; the event watcher and Session KV server can authenticate after the rollout."
  fi
}

# Add the shell sandbox's SSH keypair to an install that predates it.
#
# Same additive contract as the Session KV backfill above and for a sharper
# reason: the sandbox copies authorized_keys into place once at startup, so
# replacing a keypair that is already in use locks the agent out of its own
# shell until that pod restarts. An existing pair is therefore never rewritten,
# and a half-written pair (one key present, the other missing) is treated as
# absent rather than patched around — a private key whose public half was lost
# authenticates nothing.
#
# Only platform-agent-secrets is written here. The sandbox mounts a Secret of
# its own, <name>-shell-authorized-keys, and the chart renders that one from
# whatever public half it finds in platform-agent-secrets — so the step 4 helm
# upgrade below picks the pair up on its own. Writing it here too would create
# the object without Helm's ownership metadata, and that same helm upgrade would
# then refuse to adopt it. The sandbox must not mount platform-agent-secrets
# itself; see docs/designs/agent-shell-sandboxing.md#key-management.
#
# Set when this run wrote the pair, so the caller can roll the agent: the
# private half reaches the gateway pod through a Secret volume that an init
# container copies into place once at startup, so a pod that started before the
# backfill keeps the empty directory it was given until it restarts.
SANDBOX_KEYS_PATCHED="false"

# How long step 5 waits for the sandbox and the credential proxy. Longer than
# the gateway's because the sandbox is a StatefulSet with a ReadWriteOnce
# volume: the new pod cannot attach until the old one has detached, so its
# rollout serialises where a Deployment's overlaps.
SANDBOX_ROLLOUT_TIMEOUT="180s"

backfill_sandbox_ssh_key() {
  local namespace="$1"
  local secret_name="$PLATFORM_AGENT_SECRET"

  if ! command -v ssh-keygen >/dev/null 2>&1; then
    print_warning "ssh-keygen not found; skipping the shell sandbox keypair backfill."
    return 0
  fi
  if ! kubectl get secret "$secret_name" -n "$namespace" >/dev/null 2>&1; then
    print_warning "Secret '$secret_name' not found in '$namespace'; skipping the shell sandbox keypair backfill."
    return 0
  fi

  local existing_private existing_public
  existing_private="$(kubectl get secret "$secret_name" -n "$namespace" -o jsonpath='{.data.SANDBOX_SSH_PRIVATE_KEY}' 2>/dev/null || echo "")"
  existing_public="$(kubectl get secret "$secret_name" -n "$namespace" -o jsonpath='{.data.SANDBOX_SSH_PUBLIC_KEY}' 2>/dev/null || echo "")"
  if [ -n "$existing_private" ] && [ -n "$existing_public" ]; then
    print_info "The shell sandbox keypair is already present; leaving it untouched."
    return 0
  fi

  print_info "Generating the missing shell sandbox SSH keypair into Secret '$secret_name'..."
  local key_dir old_umask
  old_umask="$(umask)"
  umask 077
  key_dir="$(mktemp -d)"
  umask "$old_umask"
  if ! ssh-keygen -q -t ed25519 -N '' -C "kube-agents-shell-sandbox" -f "$key_dir/id_ed25519"; then
    rm -rf "$key_dir"
    print_warning "ssh-keygen failed; skipping the shell sandbox keypair backfill."
    return 0
  fi

  # Patching `data` with base64 rather than `stringData` with the raw key, which
  # is what the Session KV backfill above does: a PEM contains newlines, and
  # this patch is built by string interpolation into JSON. base64's alphabet
  # needs no escaping, so there is nothing here for a newline to break. `tr`
  # because macOS base64 has no -w0.
  local priv_b64 pub_b64
  priv_b64="$(base64 < "$key_dir/id_ed25519" | tr -d '\n')"
  pub_b64="$(base64 < "$key_dir/id_ed25519.pub" | tr -d '\n')"
  rm -rf "$key_dir"
  kubectl patch secret "$secret_name" -n "$namespace" --type=merge \
    -p "{\"data\":{\"SANDBOX_SSH_PRIVATE_KEY\":\"$priv_b64\",\"SANDBOX_SSH_PUBLIC_KEY\":\"$pub_b64\"}}" >/dev/null

  SANDBOX_KEYS_PATCHED="true"
  print_success "Shell sandbox keypair backfilled into '$secret_name'; the upgrade below renders the sandbox's authorized_keys from it."
}

matches_release_bundle_ref() {
  local repo_dir="$1"
  local expected_ref="$2"
  local bundle_file="${repo_dir}/${KUBE_AGENTS_RELEASE_BUNDLE_MARKER}"

  if [ -f "$bundle_file" ]; then
    local bundle_version bundle_tag
    bundle_version="$(grep -E "^version=" "$bundle_file" 2>/dev/null | cut -d'=' -f2- | tr -d '[:space:]' || echo "")"
    bundle_tag="$(grep -E "^tag=" "$bundle_file" 2>/dev/null | cut -d'=' -f2- | tr -d '[:space:]' || echo "")"
    # Either field answers the question. This repository's packager writes both,
    # but deploy/release-versioning.md documents a match on "version or tag",
    # and requiring version= first turned a marker carrying only tag= into a
    # refusal of the very release it names.
    if [ -n "$expected_ref" ] && { [ "$bundle_version" = "$expected_ref" ] || [ "$bundle_tag" = "$expected_ref" ]; }; then
      echo "${bundle_version:-$bundle_tag}"
      return 0
    fi
  fi
  return 1
}

# What release a non-Git source tree says it is, or "" when it says nothing.
#
# Two statements are consulted, because the bundle marker is not the only shape
# a stale tree arrives in. A bundle this repository packaged carries the marker.
# A copy of one with the marker removed, or a tree from a release predating the
# marker, still carries the version package_release_bundle.sh stamps into every
# root script, so the tree's own root scripts answer where the marker cannot.
#
# The order among those scripts matters, and upgrade.sh is deliberately last.
# The way an operator runs a newer upgrader against an older unpacked tree is
# `curl -o upgrade.sh …/<new>/upgrade.sh` inside it — which overwrites the one
# file being consulted, so it would report the new version and the tree would
# pass as matching while carrying the old release's Terraform, charts and CRDs.
# The packager stamps install.sh and uninstall.sh with the same version, and
# neither is in the way of that download, so they answer for the tree rather
# than for the script that happens to be running.
#
# What this still cannot see: a tree that was never stamped at all -- GitHub's
# auto-generated "Source code" archive of a tag is the plain repository content,
# where BAKED_RELEASE_VERSION is empty. Such a directory is indistinguishable
# from any other unversioned directory, and the arm below accepts it on the
# running script's baked version, which is what tests/test_upgrade_script.py's
# test_verify_local_source_ref_accepts_baked_release_in_non_git_dir pins.
release_version_of_source_tree() {
  local repo_dir="$1"
  local marker="${repo_dir}/${KUBE_AGENTS_RELEASE_BUNDLE_MARKER}"
  local declared=""

  if [ -f "$marker" ]; then
    declared="$(grep -E "^version=" "$marker" 2>/dev/null | cut -d'=' -f2- | tr -d '[:space:]' || echo "")"
    if [ -z "$declared" ]; then
      declared="$(grep -E "^tag=" "$marker" 2>/dev/null | cut -d'=' -f2- | tr -d '[:space:]' || echo "")"
    fi
  fi
  if [ -z "$declared" ]; then
    local stamped_script
    for stamped_script in install.sh uninstall.sh upgrade.sh; do
      [ -f "${repo_dir}/${stamped_script}" ] || continue
      declared="$(grep -m1 -E '^BAKED_RELEASE_VERSION=' "${repo_dir}/${stamped_script}" 2>/dev/null | cut -d'=' -f2- | tr -d '"'"'"'[:space:]' || echo "")"
      # An empty stamp is the plain repository content, not an answer; keep
      # asking, so a tree carrying one unstamped script and one stamped one
      # still reports the release it came from.
      if [ -n "$declared" ]; then
        break
      fi
    done
  fi
  echo "$declared"
}

# Sets RECORDED_PLUGIN_IMAGE_TAG_KEYS to the Helm keys, one per line, of the
# plugin image tags the given values record (`plugins.<name>.image.tag`), for
# the harness step to re-tag with the agent and sandbox tags. Read from the
# recorded values rather than from the enabled flags because the composition
# records the tag for a disabled plugin too; derived from the values rather
# than from a list of plugin names so that a plugin added to the chart and the
# composition is covered without a change here. The harness step passes what
# retag_values kept, so a plugin the chart this run applies does not declare
# is not put back by its `--set`.
#
# A malformed `plugins` value is an error, not an empty list: an empty list
# would run the pre-fix re-tag and leave the plugin images behind, with the
# omission surfacing only from the image check after the Helm move. It assigns
# rather than prints, as gke_dns_endpoint_flag does, so that the caller runs it
# as a plain command: print_error writes to stdout, which a command
# substitution would swallow, and under `set -E` the ERR trap would fire in the
# substitution's subshell and again in the parent. `trap - ERR` inside its own
# substitutions for the same reason, on bash 3.2 in particular. Arguments:
# values as JSON.
RECORDED_PLUGIN_IMAGE_TAG_KEYS=""
recorded_plugin_image_tag_keys() {
  local values="$1" keys stderr_file
  RECORDED_PLUGIN_IMAGE_TAG_KEYS=""
  stderr_file="$(mktemp)"
  if ! keys="$(trap - ERR; jq -r '(.plugins // {}) | if type == "object" then to_entries[] | select(((.value.image.tag? // "") | tostring) != "") | "plugins.\(.key).image.tag" else error("plugins is not an object") end' <<<"$values" 2>"$stderr_file")"; then
    print_error "Could not read the plugin image tags from the release's recorded values: $(cat "$stderr_file")"
    rm -f "$stderr_file"
    return 1
  fi
  rm -f "$stderr_file"
  RECORDED_PLUGIN_IMAGE_TAG_KEYS="$keys"
}

# Sets HARNESS_RETAG_KEYS, the Helm keys the harness step re-tags: the agent
# and sandbox tags, then every plugin tag the given values record. A function
# of its own so the assembly runs under test, rather than being pinned by the
# text of the case branch. A read loop rather than the bash 4 array builtin:
# operators run this from macOS, whose bash is 3.2. Arguments: values as JSON.
HARNESS_RETAG_KEYS=()
harness_retag_keys() {
  local values="$1" key
  HARNESS_RETAG_KEYS=("platformAgent.deployment.image.tag" "agentSandbox.image.tag")
  recorded_plugin_image_tag_keys "$values"
  # An if, not `[ -n ] &&`: with nothing recorded the here-string is one empty
  # line, the test fails, the loop's status is that failure, and under
  # `set -e` the harness step would stop on an install with no plugins.
  while IFS= read -r key; do
    if [ -n "$key" ]; then
      HARNESS_RETAG_KEYS+=("$key")
    fi
  done <<<"$RECORDED_PLUGIN_IMAGE_TAG_KEYS"
}

# Sets RETAG_VALUES_JSON to the values the release recorded, less every key the
# chart this run applies would refuse as undeclared. Refuses, naming each such
# key, unless --drop-undeclared-values was passed; then prints each key it
# drops. The values are those of the revision --reset-then-reuse-values would
# reuse: the latest when it deployed, otherwise the last one that did, since a
# failed upgrade leaves the revision before it serving. A rollback re-tags with N-1's chart, and a key N's install recorded
# that N-1's values.schema.json does not declare fails Helm's schema check for
# the whole upgrade (#2109).
#
# A key is dropped only where Helm would refuse it: under an object the schema
# closes with `additionalProperties: false` (including through a local
# `#/...` `$ref`). An open object keeps everything,
# and a node using a keyword the walk does not model (`allOf`, `anyOf`, ...) is
# left for Helm to judge. A chart without a schema drops nothing. Names are
# printed, never values: the recorded values carry the install's credentials.
# A name is printed through `echo -e`, so its backslashes and unprintable
# characters are written as escapes a terminal shows rather than acts on, a
# backslash as `\\` so that it cannot be read as the start of one.
# Assigns rather than prints, for the reasons recorded_plugin_image_tag_keys
# gives. Arguments: release, namespace, schema path.
RETAG_VALUES_JSON=""
retag_values() {
  local release="$1" namespace="$2" schema="$3" revision values stderr_file dropped_file key
  RETAG_VALUES_JSON=""
  # stderr kept apart from the JSON: Helm writes warnings there on successful
  # commands too (a group-readable kubeconfig, for one).
  stderr_file="$(mktemp)"
  if ! revision="$(trap - ERR; helm history "$release" -n "$namespace" -o json 2>"$stderr_file" | python3 -c '
import json
import sys

DEPLOYED = "deployed"

revisions = json.loads(sys.stdin.buffer.read())
latest = max(revisions, key=lambda r: r["revision"])
deployed = [r for r in revisions if r.get("status") == DEPLOYED]
if latest.get("status") != DEPLOYED and deployed:
    latest = max(deployed, key=lambda r: r["revision"])
print(latest["revision"])
' 2>>"$stderr_file")"; then
    print_error "Could not read the history of Helm release '${release}' in '${namespace}' to re-tag it: $(cat "$stderr_file")"
    rm -f "$stderr_file"
    return 1
  fi
  if ! values="$(trap - ERR; helm get values "$release" -n "$namespace" --revision "$revision" -o json 2>"$stderr_file")"; then
    print_error "Could not read the values of Helm release '${release}' in '${namespace}' to re-tag it: $(cat "$stderr_file")"
    rm -f "$stderr_file"
    return 1
  fi
  # The kept values on stdout, and each dropped key on a line of its own file,
  # since splitting one string in bash takes time quadratic in its length.
  # UTF-8 in and out whatever the locale. Every character from U+007F to U+FFFF
  # is written as a \u escape: Helm's YAML parser refuses some of them raw and
  # reads NEL, U+2028 and U+2029 as line breaks, and escaping the whole range
  # keeps a character nobody listed from corrupting a value. Those above U+FFFF
  # stay raw, since the parser refuses the surrogate-pair escape they would need.
  dropped_file="$(mktemp)"
  if ! RETAG_VALUES_JSON="$(trap - ERR; printf '%s' "$values" | python3 -c '
import json
import re
import sys

UNMODELLED_KEYWORDS = ("allOf", "anyOf", "oneOf", "not", "if", "patternProperties", "dependencies")
LOCAL_REF_PREFIX = "#/"
BELOW_ASTRAL = re.compile("[\u007f-\uffff]")
PLATFORM_AGENT_KEY = "platformAgent"
DEPLOYMENT_KEY = "deployment"
AVAILABILITY_KEY = "availability"
HARNESS_KEY = "harness"
EXPERIMENTAL_KEY = "experimental"
SHELL_SANDBOX_KEY = "shellSandbox"
RUNTIME_CLASS_KEY = "runtimeClassName"
SHELL_SANDBOX_SCHEMA_PATH = (
    PLATFORM_AGENT_KEY,
    HARNESS_KEY,
    EXPERIMENTAL_KEY,
    SHELL_SANDBOX_KEY,
    RUNTIME_CLASS_KEY,
)

values = json.loads(sys.stdin.buffer.read()) or {}
try:
    with open(sys.argv[1], encoding="utf-8") as schema_file:
        schema = json.load(schema_file)
except FileNotFoundError:
    schema = {}
dropped = []


def visible(key):
    out = []
    for char in key:
        if char == "\\":
            out.append("\\\\\\\\")
        elif char.isprintable():
            out.append(char)
        elif ord(char) <= 0xFFFF:
            out.append(f"\\\\u{ord(char):04x}")
        else:
            out.append(f"\\\\U{ord(char):08x}")
    return "".join(out)


def deref(node_schema):
    if not isinstance(node_schema, dict) or "$ref" not in node_schema:
        return node_schema
    ref = node_schema.get("$ref")
    if not isinstance(ref, str) or not ref.startswith(LOCAL_REF_PREFIX):
        return None
    target = schema
    for part in ref[len(LOCAL_REF_PREFIX) :].split("/"):
        if not isinstance(target, dict):
            return None
        target = target.get(part)
    return target if isinstance(target, dict) else None


def prune(node, node_schema, path):
    node_schema = deref(node_schema)
    if not isinstance(node_schema, dict) or any(k in node_schema for k in UNMODELLED_KEYWORDS):
        return
    if isinstance(node, dict):
        properties = node_schema.get("properties", {})
        additional = node_schema.get("additionalProperties", True)
        for key in list(node):
            key_path = f"{path}.{key}" if path else key
            if key in properties:
                prune(node[key], properties[key], key_path)
            elif additional is False:
                dropped.append(key_path)
                del node[key]
            else:
                prune(node[key], additional, key_path)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            prune(item, node_schema.get("items"), f"{path}[{index}]")


def schema_declares_path(node_schema, path_keys):
    cur = node_schema
    for part in path_keys:
        if not isinstance(cur, dict):
            return False
        props = cur.get("properties")
        if not isinstance(props, dict) or part not in props:
            return False
        cur = props[part]
    return True


def migrate_legacy_runtime_class(root, root_schema):
    # Pre-shellSandbox releases recorded gVisor only under
    # platformAgent.deployment.availability.runtimeClassName ("gvisor" or "").
    # Migrate that legacy key onto shellSandbox.runtimeClassName when absent so
    # staged re-tags neither inject the new "gvisor" default into non-gVisor
    # Standard installs nor leave <agent>-gateway pinned under gVisor.
    if not schema_declares_path(root_schema, SHELL_SANDBOX_SCHEMA_PATH):
        return
    pa = root.get(PLATFORM_AGENT_KEY)
    if not isinstance(pa, dict):
        return
    deployment = pa.get(DEPLOYMENT_KEY)
    if not isinstance(deployment, dict):
        return
    availability = deployment.get(AVAILABILITY_KEY)
    if not isinstance(availability, dict) or RUNTIME_CLASS_KEY not in availability:
        return
    legacy_rc = availability[RUNTIME_CLASS_KEY]
    if not isinstance(legacy_rc, str):
        return
    harness = pa.get(HARNESS_KEY)
    experimental = harness.get(EXPERIMENTAL_KEY) if isinstance(harness, dict) else None
    sandbox = experimental.get(SHELL_SANDBOX_KEY) if isinstance(experimental, dict) else None
    if isinstance(sandbox, dict) and RUNTIME_CLASS_KEY in sandbox:
        return
    if not isinstance(harness, dict):
        harness = {}
        pa[HARNESS_KEY] = harness
    if not isinstance(experimental, dict):
        experimental = {}
        harness[EXPERIMENTAL_KEY] = experimental
    if not isinstance(sandbox, dict):
        sandbox = {}
        experimental[SHELL_SANDBOX_KEY] = sandbox
    sandbox[RUNTIME_CLASS_KEY] = legacy_rc
    availability[RUNTIME_CLASS_KEY] = ""


prune(values, schema, "")
migrate_legacy_runtime_class(values, schema)
with open(sys.argv[2], "w", encoding="utf-8") as dropped_file:
    dropped_file.write("".join(f"{visible(key)}\n" for key in dropped))
text = BELOW_ASTRAL.sub(lambda match: f"\\u{ord(match.group()):04x}", json.dumps(values, ensure_ascii=False))
sys.stdout.buffer.write(text.encode("utf-8"))
' "$schema" "$dropped_file" 2>"$stderr_file")"; then
    RETAG_VALUES_JSON=""
    print_error "Could not filter the values of Helm release '${release}' against ${schema}: $(cat "$stderr_file")"
    rm -f "$stderr_file" "$dropped_file"
    return 1
  fi
  rm -f "$stderr_file"
  if [ ! -s "$dropped_file" ]; then
    rm -f "$dropped_file"
    return 0
  fi
  if [ "$PARAM_DROP_UNDECLARED_VALUES" != "true" ]; then
    RETAG_VALUES_JSON=""
    while IFS= read -r key; do
      print_error "The release's recorded values set '${key}', which the chart this run applies does not declare."
    done <"$dropped_file"
    rm -f "$dropped_file"
    print_error "Helm would refuse this upgrade over the keys above. If the target is an older release that predates them, re-run with --drop-undeclared-values to drop them; the settings they carry then leave the release until an --upgrade-mode=full run sets them again. If the target renamed or removed them, run --upgrade-mode=full instead."
    return 1
  fi
  while IFS= read -r key; do
    print_warning "Dropping '${key}' from the release's recorded values: the chart this run applies does not declare it, and Helm would refuse the upgrade over it. A later release that declares it renders it from that chart's default until an --upgrade-mode=full run there sets it again."
  done <"$dropped_file"
  rm -f "$dropped_file"
}

# A release-line checkout between stamps. A patch is stamped as a child of the
# line's head, so every backport that lands on release/<X.Y> after a release
# descends from a stamped commit and carries its BAKED_RELEASE_VERSION, which is
# the previous release's. True when the directory is a Git checkout whose HEAD
# descends from the baked release's commit without being it: unreleased
# development on the line, whose images are built per commit, so the release is
# not the tag to default to. Exactly the tag's commit is the release checkout,
# and a HEAD that is neither is left to verify_local_source_ref, which refuses
# the mismatch as before. A tag the checkout does not hold reads as "not past":
# the release's own commit is on the line's history, so a clone of the line
# brings the tag with it. And only a checkout whose own scripts carry the
# baked version (release_version_of_source_tree): the version belongs to the
# script that is running, and a tree whose upgrade.sh was replaced by another
# release's is not a line checkout of that release. Same rule as install.sh's;
# the front doors carry their own copies of what they need before any sources
# are acquired.
checkout_is_past_baked_release() {
  local repo_dir="${1:-.}" tag_commit head_commit
  [ -n "${BAKED_RELEASE_VERSION:-}" ] || return 1
  [ "$(release_version_of_source_tree "$repo_dir")" = "$BAKED_RELEASE_VERSION" ] || return 1
  tag_commit="$(git -C "$repo_dir" rev-parse --verify --quiet "refs/tags/${BAKED_RELEASE_VERSION}^{commit}" 2>/dev/null)" || return 1
  head_commit="$(git -C "$repo_dir" rev-parse --verify --quiet HEAD 2>/dev/null)" || return 1
  [ "$tag_commit" != "$head_commit" ] || return 1
  git -C "$repo_dir" merge-base --is-ancestor "$tag_commit" "$head_commit" 2>/dev/null
}

# What stands between a line checkout and being recognised, for the refusals in
# verify_local_source_ref, mirroring checkout_is_past_baked_release's conditions
# and where main reads it from: the release's tag not fetched, or a shallow
# history the ancestry walk cannot cross (a `--depth 1` clone of the line, which
# `git fetch --tags` alone does not mend); else a running upgrade.sh that is not
# the tree's own (piped, or run from elsewhere); else a HEAD that does not
# descend from the release, which no fetch mends. Printed only for a tree whose
# own scripts carry the version; the caller checks that. Same text as
# install.sh's.
release_line_recognition_hint() {
  local repo_dir="${1:-.}" head_commit tag_commit remedies="" script_dir="" descends="false" line="${BAKED_RELEASE_VERSION%.*}"
  head_commit="$(git -C "$repo_dir" rev-parse HEAD 2>/dev/null || echo "")"
  tag_commit="$(git -C "$repo_dir" rev-parse --verify --quiet "refs/tags/${BAKED_RELEASE_VERSION}^{commit}" 2>/dev/null || echo "")"
  if [ -n "$tag_commit" ] && git -C "$repo_dir" merge-base --is-ancestor "$tag_commit" "$head_commit" 2>/dev/null; then
    descends="true"
  fi
  # The fetches the predicate's walk would need, and only those: no tag, or a
  # shallow history the walk could not cross. A shallow clone deep enough to
  # hold the release needs nothing fetched.
  if [ -z "$tag_commit" ]; then
    remedies="fetch the tags (git fetch --tags)"
  fi
  if [ "$descends" != "true" ] && [ "$(git -C "$repo_dir" rev-parse --is-shallow-repository 2>/dev/null)" = "true" ]; then
    remedies="${remedies:+${remedies} and }fetch the history this shallow clone lacks (git fetch --unshallow)"
  fi
  script_dir="$(script_checkout_dir)"
  [ -z "$script_dir" ] || script_dir="$(cd "$script_dir" && pwd -P)"
  local own_images="pass --image-tag ${head_commit:-<full commit SHA>} for this commit's own images"
  if [ "$script_dir" != "$(cd "$repo_dir" 2>/dev/null && pwd -P)" ]; then
    # A piped release upgrade.sh, or one run from another directory: only the
    # checkout's own upgrade.sh recognises a release-line checkout, so that comes
    # first, with whatever fetch it would also need.
    print_info "This checkout's scripts carry release ${BAKED_RELEASE_VERSION} but it is not that release's commit, and the upgrade.sh running is not this checkout's. If it is a checkout of a release line, run its own ./upgrade.sh, which recognises that${remedies:+ once you ${remedies}}, or ${own_images}."
  elif [ "$descends" = "true" ]; then
    # Recognisable, and asked for the release by name anyway (--image-tag, or
    # IMAGE_TAG in the shell or install.env, naming the baked version): the
    # checkout is the line past it, not the release.
    print_info "This checkout is release line ${line} at ${head_commit:0:7}, $(git -C "$repo_dir" rev-list --count "${tag_commit}..HEAD" 2>/dev/null || echo "?") commit(s) past release ${BAKED_RELEASE_VERSION}, not that release. Check out tag ${BAKED_RELEASE_VERSION} for the release; or ${own_images}."
  elif [ -n "$remedies" ]; then
    print_info "This checkout's scripts carry release ${BAKED_RELEASE_VERSION} but it is not that release's commit. If it is a checkout of a release line, ${remedies} so the release it descends from can be recognised, or ${own_images}."
  else
    # Tag present, history complete, the checkout's own script running: HEAD
    # simply does not descend from the release (a cherry-picked or rebased
    # stamp). No fetch changes that.
    print_info "This checkout's scripts carry release ${BAKED_RELEASE_VERSION} but ${head_commit:0:7} is neither that release's commit nor a descendant of it, so it is not a release-line checkout past it. Check out tag ${BAKED_RELEASE_VERSION} for the release, or ${own_images}."
  fi
}

# The directory this script runs from, when that is a kube-agents checkout;
# empty under `curl … | bash`, where no file names one. acquire_upgrade_sources
# and the release-line check in main both read it.
#
# Under `curl … | bash` there is no script file on disk. At the top level
# `${BASH_SOURCE[0]:-}` is empty there; inside a function — which is where
# this runs — what bash reports depends on its version: `main` or nothing on
# the releases on_error's comment above describes, and `$0` on bash 5.3
# (measured): `bash` for the documented one-liner, or the interpreter's own
# path (`/bin/bash`) when it is invoked by path. None of them names this
# script. An unguarded `dirname` turns the empty value, `main` and a bare
# `bash` into `.`, and `pwd` into the directory the operator is standing in,
# which would skip the checkout arms in acquire_upgrade_sources. Two checks
# share the job:
# requiring a non-empty path that names an existing file rejects the empty
# value, `main` and a bare `bash` (short of a file by that name in the
# working directory), and the installer-helper marker check that follows
# rejects the interpreter's directory, which carries no checkout.
script_checkout_dir() {
  local script_path="${BASH_SOURCE[0]:-}" script_dir=""
  if [ -n "$script_path" ] && [ -f "$script_path" ]; then
    script_dir="$(cd "$(dirname "$script_path")" 2>/dev/null && pwd || echo "")"
  fi
  if [ -n "$script_dir" ] && [ -f "${script_dir}/${KUBE_AGENTS_INSTALLER_COMMON_MARKER}" ]; then
    printf '%s' "$script_dir"
  fi
}

# The baked version is the run's target from the moment it starts, which is
# right for a release's own upgrade.sh and wrong for the upgrade.sh of a line
# checkout that has moved past that release: it would upgrade to the previous
# release's images under the backport's engine, a mismatch nobody asked for,
# and verify_local_source_ref would refuse it as a source mismatch rather than
# ask for a version. So a defaulted target is taken back on such a checkout,
# and the run asks the way a copy with no baked version does. An explicit
# --image-tag or IMAGE_TAG is not a default and is left alone.
# Arguments: $1 = the checkout to judge (the script's own, in main)
drop_baked_default_on_a_line_checkout_past_it() {
  local repo_dir="${1:-}"
  [ "$IMAGE_TAG_DEFAULTED_FROM_BAKED" = "true" ] || return 0
  [ -n "$repo_dir" ] && checkout_is_past_baked_release "$repo_dir" || return 0
  local head_commit count
  head_commit="$(git -C "$repo_dir" rev-parse HEAD)"
  count="$(git -C "$repo_dir" rev-list --count "refs/tags/${BAKED_RELEASE_VERSION}..HEAD" 2>/dev/null || echo "?")"
  # The remedy depends on what the run is about: a plan or a --keep-image-tag
  # run reads the installed tag next and needs no --image-tag, so it is not
  # told to pass one.
  local remedy="pass --image-tag ${head_commit} for this commit's images, or run tag ${BAKED_RELEASE_VERSION}'s own upgrade.sh for the release."
  if [ "$PARAM_KEEP_IMAGE_TAG" = "true" ] || [ "$PARAM_PLAN" = "true" ]; then
    remedy="this run reads the tag the install already serves instead."
  fi
  print_info "This checkout is release line ${BAKED_RELEASE_VERSION%.*} at ${head_commit:0:7}, ${count} commit(s) past release ${BAKED_RELEASE_VERSION}, whose version its scripts still carry. Its images are built per commit and not released, so ${BAKED_RELEASE_VERSION} is not this run's default: ${remedy}"
  PARAM_IMAGE_TAG=""
}

# Whether main's tag block is looking at the default the function above took
# back: the baked version was the default and the tag is now empty, which
# nothing else produces. The "--image-tag is required" exit reads it to say why
# rather than that the script carries no baked version.
baked_default_was_dropped() {
  [ "$IMAGE_TAG_DEFAULTED_FROM_BAKED" = "true" ] && [ -z "$PARAM_IMAGE_TAG" ]
}

# The two refusals that do not need a ref to make sense: an unversioned source
# directory, and a dirty one. Split out of verify_local_source_ref because a
# tagless run still applies this checkout's Terraform and charts to a live
# install -- so skipping the ref COMPARISON, which is the only part a missing
# tag actually makes impossible, must not take these with it. Without this,
# `--keep-image-tag` would apply uncommitted local edits to an environment and
# say nothing, which is the invisible drift #1117 exists to end.
#
# The previews are warned rather than refused. --dry-run and --plan change
# nothing, and a plan of what the working tree WOULD apply is a reasonable thing
# to want from a tree that is mid-edit; refusing it would take away the one
# command that answers "what have I changed here".
verify_local_source_clean() {
  local repo_dir="$1" preview="false"
  if [ "$PARAM_DRY_RUN" = "true" ] || [ "$PARAM_PLAN" = "true" ]; then
    preview="true"
  fi

  if ! git -C "$repo_dir" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    if [ -n "${BAKED_RELEASE_VERSION:-}" ]; then
      return 0
    fi
    if [ "$preview" = "true" ]; then
      print_warning "Cannot verify the source directory because '$repo_dir' is not a Git worktree."
      return 0
    fi
    print_error "Refusing to upgrade from an unversioned source directory: $repo_dir"
    return 1
  fi

  if [ -n "$(git -C "$repo_dir" status --porcelain --untracked-files=no)" ]; then
    if [ "$preview" = "true" ]; then
      print_warning "This preview is using uncommitted source changes; a real upgrade would require a clean checkout."
      return 0
    fi
    print_error "Refusing to upgrade from a dirty checkout: its Terraform, charts and scripts match no commit, so what this run would apply exists nowhere else. Commit or stash, or use --plan to preview."
    return 1
  fi
  print_success "Verified the upgrade sources are a clean checkout of $(git -C "$repo_dir" rev-parse --short HEAD)."
}

# What the canonical repository says a release tag names, printed as a commit
# SHA. Returns 1 when the remote could not be asked, and 2 when it answered and
# carries no such tag: `git ls-remote` exits 0 with no output for a missing ref,
# and the two need different remedies (retry the network, or delete the tag).
#
# Asked for the peeled form first: an annotated tag's own object is not the
# commit, and comparing a checkout's HEAD against it would never match.
# The peeled entry is asked for by its own name, `<tag>^{}`: `git ls-remote`
# lists a ref only when a pattern matches the end of its name, and
# `refs/tags/<tag>^{}` does not end in `<tag>`, so the tag's name alone returns
# only the tag object. kube-agents' release tags are annotated; a lightweight
# tag has no peeled entry, which is the second lookup.
remote_release_tag_commit() {
  local expected_ref="$1" listing="" commit=""
  listing="$(git ls-remote --tags "$KUBE_AGENTS_REPO_URL" "$expected_ref" "${expected_ref}^{}" 2>/dev/null)" || return 1
  commit="$(printf '%s\n' "$listing" | awk -v ref="refs/tags/${expected_ref}^{}" -F'\t' '$2 == ref {print $1; exit}')"
  if [ -z "$commit" ]; then
    commit="$(printf '%s\n' "$listing" | awk -v ref="refs/tags/${expected_ref}" -F'\t' '$2 == ref {print $1; exit}')"
  fi
  [ -n "$commit" ] || return 2
  printf '%s' "$commit"
}

# Whether the ref names a commit outright rather than a tag. A 40-character
# object name is self-verifying — a checkout cannot hold a different tree under
# the same SHA — so it needs no second opinion from the remote.
ref_is_commit_sha() {
  grep -Eq '^[0-9a-fA-F]{40}$' <<<"${1:-}"
}

verify_local_source_ref() {
  local repo_dir="$1"
  local expected_ref="$2"

  if ! git -C "$repo_dir" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    # In official stamped release archives (unpacked tarball/zip outside Git),
    # BAKED_RELEASE_VERSION is stamped during release automation.
    if [ -n "${BAKED_RELEASE_VERSION:-}" ] && [ "${BAKED_RELEASE_VERSION}" = "${expected_ref}" ]; then
      local bundle_version=""
      if bundle_version="$(matches_release_bundle_ref "$repo_dir" "$expected_ref")"; then
        print_success "Verified upgrade sources match official release bundle ${bundle_version}."
        return 0
      fi
      # BAKED_RELEASE_VERSION belongs to the script that is RUNNING, not to the
      # directory it was handed: a piped release one-liner carries its own
      # version wherever it is run. So when the directory says which release it
      # is and disagrees, that is the answer -- without this, standing in an
      # unpacked older bundle and piping a newer upgrade.sh applied the old
      # tree's Terraform and charts at the new tag and called it verified.
      local tree_release=""
      tree_release="$(release_version_of_source_tree "$repo_dir")"
      if [ -n "$tree_release" ] && [ "$tree_release" != "$expected_ref" ]; then
        print_error "Refusing to upgrade from '${repo_dir}': it is release '${tree_release}', not '${expected_ref}'."
        return 1
      fi
      print_success "Verified upgrade sources match baked official release ${BAKED_RELEASE_VERSION}."
      return 0
    fi
    if [ "$PARAM_DRY_RUN" = "true" ]; then
      print_warning "Dry-run cannot verify source/image alignment because '$repo_dir' is not a Git worktree."
      return 0
    fi
    print_error "Refusing to upgrade from an unversioned source directory: $repo_dir"
    return 1
  fi

  local expected_commit current_commit
  if ! expected_commit="$(git -C "$repo_dir" rev-parse --verify "${expected_ref}^{commit}" 2>/dev/null)"; then
    print_error "The requested image/source ref '$expected_ref' is not present in the current checkout. Check out that exact revision first."
    # Only when the tree's own scripts carry the version (the line
    # checkout_is_past_baked_release draws): a piped release upgrade.sh
    # standing in some other checkout that lacks the tag is not a line checkout
    # to be told to fetch.
    if [ -n "${BAKED_RELEASE_VERSION:-}" ] && [ "${BAKED_RELEASE_VERSION}" = "${expected_ref}" ] &&
      [ "$(release_version_of_source_tree "$repo_dir")" = "${BAKED_RELEASE_VERSION}" ]; then
      release_line_recognition_hint "$repo_dir"
    fi
    return 1
  fi
  current_commit="$(git -C "$repo_dir" rev-parse HEAD)"
  if [ "$current_commit" != "$expected_commit" ]; then
    print_error "Source/image version mismatch: checkout is ${current_commit}, requested ref resolves to ${expected_commit}."
    # The tag is here and HEAD is not it: a line checkout asked for the release
    # by name (--image-tag with the baked version), one the predicate could not
    # walk (a shallow clone), or an unrelated commit. Same gate as above.
    if [ -n "${BAKED_RELEASE_VERSION:-}" ] && [ "${BAKED_RELEASE_VERSION}" = "${expected_ref}" ] &&
      [ "$(release_version_of_source_tree "$repo_dir")" = "${BAKED_RELEASE_VERSION}" ]; then
      release_line_recognition_hint "$repo_dir"
    fi
    return 1
  fi
  # Whose '0.6.0' is this? For sources this run fetched, the answer is settled:
  # they came from KUBE_AGENTS_REPO_URL under refs/tags. For a checkout that
  # was already on disk it is not, because the tag was resolved out of that
  # checkout's own object database — a tag fetched from a fork, or made by hand
  # with `git tag 0.6.0`, resolves just as well and would be applied to the live
  # install under the release's image tag. Before this script reused the
  # install's checkout, the tagged path always fetched, so this asks the
  # canonical repository the question that fetch used to answer implicitly.
  #
  # Skipped for a commit SHA, which is self-verifying, and only warned about in
  # a preview, which changes nothing and is also the mode an operator reaches
  # for when the network is the thing that is broken. A real upgrade refuses,
  # including when the remote cannot be reached: the fetch it replaces needed
  # the network too.
  if [ "$SOURCES_ADOPTED_CHECKOUT" = "true" ] && ! ref_is_commit_sha "$expected_ref"; then
    local preview_only="false" remote_commit="" remote_rc=0
    if [ "$PARAM_DRY_RUN" = "true" ] || [ "$PARAM_PLAN" = "true" ]; then
      preview_only="true"
    fi
    remote_commit="$(remote_release_tag_commit "$expected_ref")" || remote_rc=$?
    if [ "$remote_rc" -eq 2 ]; then
      if [ "$preview_only" = "true" ]; then
        print_warning "${KUBE_AGENTS_REPO_URL} does not carry '${expected_ref}', so the '${expected_ref}' in ${repo_dir} is not a published release. This preview reads the local one."
      else
        print_error "Refusing to upgrade from ${repo_dir}: ${KUBE_AGENTS_REPO_URL} does not carry '${expected_ref}', so that checkout's '${expected_ref}' is not a published release."
        print_info "That checkout's tag did not come from the release. Delete it ('git -C ${repo_dir} tag -d ${expected_ref}'), or pass a release tag ${KUBE_AGENTS_REPO_URL} publishes."
        return 1
      fi
    elif [ "$remote_rc" -ne 0 ]; then
      if [ "$preview_only" = "true" ]; then
        print_warning "Could not ask ${KUBE_AGENTS_REPO_URL} what '${expected_ref}' names, so this preview is trusting the tag in ${repo_dir}."
      else
        print_error "Could not ask ${KUBE_AGENTS_REPO_URL} what '${expected_ref}' names, and ${repo_dir} was not fetched by this run, so its '${expected_ref}' cannot be confirmed as the release."
        return 1
      fi
    elif [ "$remote_commit" != "$expected_commit" ]; then
      if [ "$preview_only" = "true" ]; then
        print_warning "The '${expected_ref}' in ${repo_dir} is ${expected_commit}, but ${KUBE_AGENTS_REPO_URL} names ${remote_commit}. This preview reads the local one."
      else
        print_error "Refusing to upgrade from ${repo_dir}: its '${expected_ref}' is ${expected_commit}, but ${KUBE_AGENTS_REPO_URL} names ${remote_commit}."
        print_info "That checkout's tag did not come from the release. Delete or re-point it ('git -C ${repo_dir} tag -d ${expected_ref}'), or run the upgrade from a directory this script can fetch into."
        return 1
      fi
    fi
  fi
  if [ -n "$(git -C "$repo_dir" status --porcelain --untracked-files=no)" ]; then
    # Both previews warn, the way verify_local_source_clean's do and for the
    # same reason: they change nothing, and a preview of what the working tree
    # WOULD apply is the one command that answers "what have I edited here".
    # Every tagged --plan reaches this, whichever checkout it runs from: the
    # script's own, the working directory, or an install checkout reused
    # because it is already at the ref. It used to refuse here, which took the
    # drift report away from an operator whose checkout carries a stray edit;
    # it now warns in all three, as --dry-run always did.
    if [ "$PARAM_DRY_RUN" = "true" ] || [ "$PARAM_PLAN" = "true" ]; then
      print_warning "This preview is using uncommitted source changes; a real upgrade would require a clean checkout."
    else
      print_error "Refusing to upgrade from a dirty checkout because its scripts do not exactly match '$expected_ref'."
      return 1
    fi
  fi
  print_success "Verified upgrade scripts and image ref resolve to commit ${expected_commit}."
}

# ─── The install checkout ─────────────────────────────────────────────────────
# The two functions below are copies of install.sh's. They cannot live in
# scripts/installer/installer_common.sh, which every other shared helper does:
# that file is sourced out of the very checkout these two go and find, so they
# have to run before there is anything to source. install.sh carries its own
# copy of the install.env loader for the same reason (installer_common.sh
# explains it there), and tests/test_upgrade_script.py pins the pair equal.

# Fetch one ref from KUBE_AGENTS_REPO_URL into a clone, leaving it in FETCH_HEAD.
# A 40-hex ref is fetched by object name; anything else is a release tag,
# fetched under its own name so verify_local_source_ref can resolve it. $3 is
# the depth option or empty: the fresh clone passes it, an existing clone only
# when it is already shallow.
fetch_source_ref() {
  local repo_dir="$1"
  local expected_ref="$2"
  local depth_opt="${3:-}"
  if [[ "$expected_ref" =~ ^[0-9a-fA-F]{40}$ ]]; then
    git -C "$repo_dir" fetch ${depth_opt:+"$depth_opt"} "$KUBE_AGENTS_REPO_URL" "$expected_ref"
  else
    git -C "$repo_dir" fetch ${depth_opt:+"$depth_opt"} "$KUBE_AGENTS_REPO_URL" "+refs/tags/${expected_ref}:refs/tags/${expected_ref}"
  fi
}

# ─── The downgrade check ──────────────────────────────────────────────────────

is_ga_version() {
  [[ "${1:-}" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
}

# Succeeds when GA version $1 is older than GA version $2.
ga_version_is_older() {
  local a b i
  local -a older_parts newer_parts
  IFS='.' read -r -a older_parts <<<"$1"
  IFS='.' read -r -a newer_parts <<<"$2"
  for i in 0 1 2; do
    a="$((10#${older_parts[$i]}))"
    b="$((10#${newer_parts[$i]}))"
    if [ "$a" -ne "$b" ]; then
      [ "$a" -lt "$b" ]
      return
    fi
  done
  return 1
}

# Sets DOWNGRADE_HISTORY_SOURCE to a git directory holding the full history of
# both refs. The sources this run applies are used when they already do (a full
# checkout); otherwise a commit-only clone is made, since the fresh clone is one
# commit deep and a release bundle has no history at all.
downgrade_history_dir() {
  local repo_dir="$1" older="$2" newer="$3" ref=""
  if [ "$(git -C "$repo_dir" rev-parse --is-shallow-repository 2>/dev/null || echo "")" = "false" ] &&
    git -C "$repo_dir" rev-parse --verify --quiet "${older}^{commit}" >/dev/null 2>&1 &&
    git -C "$repo_dir" rev-parse --verify --quiet "${newer}^{commit}" >/dev/null 2>&1; then
    DOWNGRADE_HISTORY_SOURCE="$repo_dir"
    return 0
  fi
  # One clone per run: full mode checks two components, and cleanup removes
  # only the directory this variable names.
  if [ -z "$DOWNGRADE_HISTORY_DIR" ]; then
    DOWNGRADE_HISTORY_DIR="$(mktemp -d "${TMPDIR:-/tmp}/${DOWNGRADE_HISTORY_DIR_TEMPLATE}")"
    git clone --quiet --no-checkout "$DOWNGRADE_HISTORY_FETCH_FILTER" "$KUBE_AGENTS_REPO_URL" "$DOWNGRADE_HISTORY_DIR" >/dev/null 2>&1 || return 1
  fi
  # A commit no branch or tag reaches (a pull request's build) is fetched by name.
  for ref in "$older" "$newer"; do
    git -C "$DOWNGRADE_HISTORY_DIR" rev-parse --verify --quiet "${ref}^{commit}" >/dev/null 2>&1 && continue
    git -C "$DOWNGRADE_HISTORY_DIR" fetch --quiet origin "$ref" >/dev/null 2>&1 || return 1
  done
  DOWNGRADE_HISTORY_SOURCE="$DOWNGRADE_HISTORY_DIR"
}

# Prints "<short sha> <subject>" for each commit in older..newer that is marked
# as a breaking change, judged one commit at a time on the same terms as
# commit_messages_have_breaking_change: the subject line, then the body.
# NUL-separated (`-z`), the one byte git keeps out of a commit message. Read
# through a file, because command substitution drops NUL bytes.
breaking_commits_between() {
  local history_dir="$1" older="$2" newer="$3" log_file="" record="" header="" body=""
  log_file="$(mktemp "${TMPDIR:-/tmp}/${DOWNGRADE_LOG_FILE_TEMPLATE}")" || return 1
  if ! git -C "$history_dir" log -z --format='%h %s%n%b' "${older}..${newer}" >"$log_file" 2>/dev/null; then
    rm -f -- "$log_file"
    return 1
  fi
  while IFS= read -r -d '' record; do
    record="${record#$'\n'}"
    header="${record%%$'\n'*}"
    body="${record#"$header"}"
    if [[ "${header#* }" =~ $BREAKING_CHANGE_SUBJECT_REGEX ]] ||
      { [ -n "$body" ] && grep -qE "$BREAKING_CHANGE_FOOTER_REGEX" <<<"$body"; }; then
      printf '%s\n' "$header"
    fi
  done <"$log_file"
  rm -f -- "$log_file"
}

# Prints the day number (days since 1970-01-01) of a YYYY-MM-DD date, in shell
# arithmetic alone: GNU and BSD date parse dates with different flags.
civil_day_number() {
  local y m d era yoe doy doe
  [[ "${1:-}" =~ ^([0-9]{4})-([0-9]{2})-([0-9]{2})$ ]] || return 1
  y=$((10#${BASH_REMATCH[1]}))
  m=$((10#${BASH_REMATCH[2]}))
  d=$((10#${BASH_REMATCH[3]}))
  [ "$m" -ge 1 ] && [ "$m" -le 12 ] && [ "$d" -ge 1 ] && [ "$d" -le 31 ] || return 1
  [ "$m" -gt 2 ] || y=$((y - 1))
  era=$((y / 400))
  yoe=$((y - era * 400))
  if [ "$m" -gt 2 ]; then doy=$(((153 * (m - 3) + 2) / 5 + d - 1)); else doy=$(((153 * (m + 9) + 2) / 5 + d - 1)); fi
  doe=$((yoe * 365 + yoe / 4 - yoe / 100 + doy))
  printf '%s\n' "$((era * 146097 + doe - 719468))"
}

# Prints the publish date UPGRADE_RELEASE_DATES_FILE in $1 lists for release
# $2, or nothing when the file or the release is not there.
release_published_date() {
  local file="$1/${UPGRADE_RELEASE_DATES_FILE}" version="" date="" rest=""
  [ -f "$file" ] || return 0
  # The `||` reads a last line that lost its newline to a hand edit.
  while read -r version date rest || [ -n "$version" ]; do
    if [ "$version" = "$2" ]; then
      printf '%s\n' "$date"
      return 0
    fi
  done <"$file"
}

# Refuses a forward move to $2 from a release $3 published more than
# UPGRADE_WINDOW_DAYS days ago, naming the stepping stone, and exits before
# anything changes. It says nothing inside the window, for a move to the stone
# or older, from the stone or newer, across a major version (the window resets
# there, and that move is verified on its own), for a tag that is not a GA
# release, and for a release the dates file does not list. A plan warns.
check_upgrade_window() {
  local repo_dir="$1" target="$2" installed="$3" component="${4:-the install}"
  local published="" published_day="" today="" age=""
  is_ga_version "$target" && is_ga_version "$installed" || return 0
  ga_version_is_older "$installed" "$target" || return 0
  [ "${installed%%.*}" = "${target%%.*}" ] || return 0
  ga_version_is_older "$installed" "$UPGRADE_STEPPING_STONE" || return 0
  ga_version_is_older "$UPGRADE_STEPPING_STONE" "$target" || return 0
  published="$(release_published_date "$repo_dir" "$installed")"
  if ! published_day="$(civil_day_number "$published")"; then
    print_info "${UPGRADE_RELEASE_DATES_FILE} gives no publish date for ${installed}, so the upgrade window is not checked for ${component}."
    return 0
  fi
  today="$(($(date -u +%s) / 86400))"
  age="$((today - published_day))"
  [ "$age" -gt "$UPGRADE_WINDOW_DAYS" ] || return 0
  if [ "$PARAM_PLAN" = "true" ]; then
    print_warning "${component} runs ${installed}, published ${published}, ${age} days ago: outside the ${UPGRADE_WINDOW_DAYS}-day upgrade window."
    print_info "A real run refuses to move it to ${target}. Upgrade to ${UPGRADE_STEPPING_STONE} first with that release's own upgrade.sh, then to ${target}."
    return 0
  fi
  print_error "${component} runs ${installed}, published ${published}, ${age} days ago. That is outside the ${UPGRADE_WINDOW_DAYS}-day upgrade window, so it cannot move straight to ${target}."
  print_info "Upgrade to ${UPGRADE_STEPPING_STONE} first with that release's own upgrade.sh (${UPGRADE_RELEASE_SCRIPT_URL_BASE}/${UPGRADE_STEPPING_STONE}/upgrade.sh, or the ${UPGRADE_STEPPING_STONE} release bundle), then run ${target}'s again. ${UPGRADE_DOC} has the steps."
  exit 1
}

# Prints the tag a Deployment's named container runs, or nothing when it cannot
# be read or carries no tag (an untagged image, or a registry port's colon).
deployment_image_tag() {
  local namespace="$1" deployment="$2" container="$3" image=""
  image="$(trap - ERR; kubectl get deployment "$deployment" -n "$namespace" \
    -o jsonpath="{.spec.template.spec.containers[?(@.name==\"${container}\")].image}" 2>/dev/null)" || return 0
  # A digest pin (`repo:tag@sha256:...`) keeps its tag before the `@`.
  image="${image%%@*}"
  case "${image##*:}" in
    "$image"|*/*) return 0 ;;
  esac
  printf '%s\n' "${image##*:}"
}

# Checks the move to $3, for a downgrade and against the upgrade window, against
# the tag of each component the mode moves: the
# operator in operator mode, the agent in harness mode, both in full mode. The
# two run different tags between the steps of a mode-by-mode move, so reading
# only the agent would let an operator-mode rollback through unchecked.
check_downgrade_for_mode() {
  local namespace="$1" mode="$2" target="$3" repo_dir="$4"
  local agent_deployment="${PLATFORM_AGENT_DEPLOYMENT:-$DOWNGRADE_AGENT_DEPLOYMENT_DEFAULT}"
  local operator_deployment="${KUBE_AGENTS_OPERATOR_DEPLOYMENT:-$DOWNGRADE_OPERATOR_DEPLOYMENT_DEFAULT}"
  local agent_tag=""
  if [ "$mode" != "operator" ]; then
    agent_tag="$(deployment_image_tag "$namespace" "$agent_deployment" "$DOWNGRADE_AGENT_CONTAINER")"
    check_downgrade "$repo_dir" "$target" "$agent_tag" "deployment/${agent_deployment}"
    check_upgrade_window "$repo_dir" "$target" "$agent_tag" "deployment/${agent_deployment}"
  fi
  if [ "$mode" != "harness" ]; then
    local operator_tag=""
    operator_tag="$(deployment_image_tag "$namespace" "$operator_deployment" "$DOWNGRADE_OPERATOR_CONTAINER")"
    if [ "$mode" = "operator" ] || [ "$operator_tag" != "$agent_tag" ]; then
      check_downgrade "$repo_dir" "$target" "$operator_tag" "deployment/${operator_deployment}"
      check_upgrade_window "$repo_dir" "$target" "$operator_tag" "deployment/${operator_deployment}"
    fi
  fi
}

# Inspects live PlatformAgent CR(s) in $1 and warns with exact remediation when
# effective kanban.admission settings resolve memoryBudgetMiB < workerRssCapMiB.
# Spec overrides under spec.deployment.resources have no Helm chart value and
# survive upgrades untouched. Fails open when CR state cannot be read so offline
# or un-CRD'd runs proceed.
warn_live_cr_kanban_admission() {
  local namespace="${1:-${NAMESPACE:-$DEFAULT_NAMESPACE}}"
  local cr_json="${PLATFORM_AGENT_CR_JSON:-}"
  if [ -z "$cr_json" ]; then
    cr_json="$(trap - ERR; kubectl get "${PLATFORM_AGENT_CRD_NAME:-$UPGRADE_PLATFORM_AGENT_CRD_NAME}" -n "$namespace" -o json 2>/dev/null)" || cr_json=""
  fi
  [ -n "$cr_json" ] || return 0

  local findings=""
  findings="$(trap - ERR; printf '%s' "$cr_json" | python3 -c '
from decimal import Decimal, InvalidOperation
import json
import re
import sys

default_budget_mib = int(sys.argv[1])
default_rss_cap_mib = int(sys.argv[2])
budget_floor_mib = int(sys.argv[3])
default_cr_name = sys.argv[4]
mib_bytes = int(sys.argv[5])
qty_re = re.compile(sys.argv[6])
bin_base = Decimal(sys.argv[7])
dec_base = Decimal(sys.argv[8])
milli_scale = Decimal(sys.argv[9])
bin_suffixes = [s for s in sys.argv[10].split(",") if s]
dec_suffixes = [s for s in sys.argv[11].split(",") if s]
dec_upper_k = sys.argv[12]
milli_suffix = sys.argv[13]

bin_scales = {}
acc = Decimal(1)
for sfx in bin_suffixes:
    acc *= bin_base
    bin_scales[sfx] = acc

dec_scales = {milli_suffix: milli_scale, "": Decimal(1)}
acc = Decimal(1)
for sfx in dec_suffixes:
    acc *= dec_base
    dec_scales[sfx] = acc
dec_scales[dec_upper_k] = dec_base

def parse_mib(raw):
    if raw is None or not isinstance(raw, str):
        return None
    match = qty_re.match(raw)
    if not match:
        return None
    num_str, suffix = match.group(1), match.group(2)
    scale = bin_scales.get(suffix, dec_scales.get(suffix))
    if scale is None:
        return None
    try:
        total_bytes = int(Decimal(num_str) * scale)
    except (InvalidOperation, ValueError):
        return None
    return total_bytes // mib_bytes

try:
    payload = json.loads(sys.stdin.read() or "{}")
except ValueError:
    sys.exit(0)
if not isinstance(payload, dict):
    sys.exit(0)
items = payload.get("items") or []
if not isinstance(items, list):
    sys.exit(0)

for cr in items:
    if not isinstance(cr, dict):
        continue
    name = ((cr.get("metadata") or {}).get("name")) or default_cr_name
    spec = cr.get("spec") or {}
    deployment = spec.get("deployment") or {}
    resources = deployment.get("resources") or {}
    admission = ((spec.get("harness") or {}).get("tuning") or {}).get("admission") or {}
    if not isinstance(admission, dict):
        continue

    try:
        rss_cap_mib = default_rss_cap_mib if admission.get("workerRssCapMiB") is None else int(admission["workerRssCapMiB"])
        explicit_budget = None if admission.get("memoryBudgetMiB") is None else int(admission["memoryBudgetMiB"])
    except (TypeError, ValueError):
        continue

    req_mem = (resources.get("requests") or {}).get("memory")
    lim_mem = (resources.get("limits") or {}).get("memory")
    req_mib = parse_mib(str(req_mem)) if req_mem is not None else None
    lim_mib = parse_mib(str(lim_mem)) if lim_mem is not None else None
    if req_mib is not None:
        res_budget_mib = max(budget_floor_mib, req_mib)
        res_source_desc = f"spec.deployment.resources.requests.memory={req_mem}"
    elif lim_mib is not None:
        res_budget_mib = max(budget_floor_mib, lim_mib)
        res_source_desc = f"spec.deployment.resources.limits.memory={lim_mem}"
    else:
        res_budget_mib = default_budget_mib
        res_source_desc = f"default memoryBudgetMiB={default_budget_mib}"

    if explicit_budget is not None:
        budget_mib = explicit_budget
        budget_source = "admission"
        source_desc = f"spec.harness.tuning.admission.memoryBudgetMiB={budget_mib}"
    else:
        budget_mib = res_budget_mib
        budget_source = "resources" if (req_mib is not None or lim_mib is not None) else "default"
        source_desc = res_source_desc

    if budget_mib < rss_cap_mib:
        if budget_mib < default_rss_cap_mib:
            blame = budget_source
        elif budget_source == "admission":
            blame = "cap-explicit-budget"
        else:
            blame = "cap"
        if blame == "resources":
            can_clear_override = default_budget_mib >= rss_cap_mib
        else:
            can_clear_override = res_budget_mib >= rss_cap_mib
        has_admission = bool(admission)
        print(f"{name}\t{budget_mib}\t{rss_cap_mib}\t{source_desc}\t{blame}\t{str(can_clear_override).lower()}\t{str(has_admission).lower()}")
' "$ADMISSION_DEFAULT_MEMORY_BUDGET_MIB" "$ADMISSION_DEFAULT_WORKER_RSS_CAP_MIB" "$ADMISSION_MEMORY_BUDGET_FLOOR_MIB" "$DEFAULT_PLATFORM_AGENT_CR_NAME" "$ADMISSION_BYTES_PER_MIB" "$ADMISSION_QTY_RE" "$ADMISSION_QTY_BIN_BASE" "$ADMISSION_QTY_DEC_BASE" "$ADMISSION_QTY_MILLI_SCALE" "$ADMISSION_BIN_SUFFIXES" "$ADMISSION_DEC_SUFFIXES" "$ADMISSION_DEC_UPPER_K" "$ADMISSION_MILLI_SUFFIX" 2>/dev/null)" || return 0

  [ -n "$findings" ] || return 0

  local cr_name budget_mib cap_mib source blame can_clear_override has_admission
  while IFS=$'\t' read -r cr_name budget_mib cap_mib source blame can_clear_override has_admission; do
    [ -n "$cr_name" ] || continue
    print_warning "PlatformAgent '${cr_name}' in '${namespace}' resolves kanban.admission to memoryBudgetMiB=${budget_mib}MiB < workerRssCapMiB=${cap_mib}MiB (${source}), so a single worker's RSS cap exceeds the pod's admission budget."
    case "$blame" in
      resources)
        if [ "$can_clear_override" = "true" ]; then
          print_info "Note: spec.deployment.resources has no Helm chart value, so Helm/Terraform upgrades preserve CR overrides untouched. Raise memory under spec.deployment.resources to at least ${cap_mib}Mi (or clear the sub-cap memory override, set spec.harness.tuning.admission.memoryBudgetMiB to at least ${cap_mib}, or lower workerRssCapMiB to at most ${budget_mib}) via kubectl edit platformagent ${cr_name} -n ${namespace}."
        else
          print_info "Note: spec.deployment.resources has no Helm chart value, so Helm/Terraform upgrades preserve CR overrides untouched. Raise memory under spec.deployment.resources to at least ${cap_mib}Mi (or set spec.harness.tuning.admission.memoryBudgetMiB to at least ${cap_mib}, or lower workerRssCapMiB to at most ${budget_mib}) via kubectl edit platformagent ${cr_name} -n ${namespace}."
        fi
        ;;
      admission)
        if [ "$can_clear_override" = "true" ]; then
          print_info "Remediation: raise spec.harness.tuning.admission.memoryBudgetMiB to at least ${cap_mib} (or clear it to follow container memory request), or lower workerRssCapMiB to at most ${budget_mib} via kubectl edit platformagent ${cr_name} -n ${namespace}."
        else
          print_info "Remediation: raise spec.harness.tuning.admission.memoryBudgetMiB to at least ${cap_mib} (and raise spec.deployment.resources memory to at least ${cap_mib}Mi if you want to clear admission), or lower workerRssCapMiB to at most ${budget_mib} via kubectl edit platformagent ${cr_name} -n ${namespace}."
        fi
        ;;
      cap-explicit-budget)
        if [ "$can_clear_override" = "true" ]; then
          print_info "Remediation: lower spec.harness.tuning.admission.workerRssCapMiB to at most ${budget_mib}, or raise spec.harness.tuning.admission.memoryBudgetMiB to at least ${cap_mib} (or clear it to follow container memory request) via kubectl edit platformagent ${cr_name} -n ${namespace}."
        else
          print_info "Remediation: lower spec.harness.tuning.admission.workerRssCapMiB to at most ${budget_mib}, or raise spec.harness.tuning.admission.memoryBudgetMiB to at least ${cap_mib} via kubectl edit platformagent ${cr_name} -n ${namespace}."
        fi
        ;;
      *)
        print_info "Remediation: lower spec.harness.tuning.admission.workerRssCapMiB to at most ${budget_mib}, raise spec.harness.tuning.admission.memoryBudgetMiB to at least ${cap_mib}, or set spec.deployment.resources memory to at least ${cap_mib}Mi via kubectl edit platformagent ${cr_name} -n ${namespace}."
        ;;
    esac
    if [ "$blame" != "resources" ] || [ "$has_admission" = "true" ]; then
      print_info "If platformAgent.harness.tuning.admission was set in Helm values or TF_VAR_extra_helm_values, update those values too (e.g., in install.env before --upgrade-mode=full; operator and harness modes replay recorded release values) so the upgrade does not fail template rendering or re-apply the old values."
    fi
  done <<< "$findings"
}

# Refuses a move that leaves behind a commit marked as a breaking change, naming
# each one. A move is forward only when the installed commit is an ancestor of
# the target; any other move between related commits leaves behind what the
# target lacks. Ancestry alone decides it for commit builds, because a GA tag
# sits on its release line and is never an ancestor of a main commit. Returns
# 0 to let the run continue: the move leaves nothing behind, nothing it leaves
# is marked, --allow-breaking-downgrade was given, or this is a --plan, which
# reports the same finding as a warning.
check_downgrade() {
  local repo_dir="$1" target="$2" installed="$3" component="${4:-the install}"
  local known_downgrade="false" history_dir="" target_commit="" installed_commit="" blocking="" count="" line=""
  if [ -z "$installed" ]; then
    print_warning "Could not read the tag ${component} runs, so the downgrade check is skipped for it."
    return 0
  fi
  [ "$installed" != "$target" ] || return 0
  if ! validate_immutable_ref "$installed" >/dev/null; then
    print_info "${component} runs image tag '${installed}', which names no release or commit, so the downgrade check is skipped for it."
    return 0
  fi
  if is_ga_version "$target" && is_ga_version "$installed"; then
    ga_version_is_older "$target" "$installed" || return 0
    known_downgrade="true"
  fi

  if ! downgrade_history_dir "$repo_dir" "$target" "$installed"; then
    if [ "$known_downgrade" = "true" ] && [ "$PARAM_ALLOW_BREAKING_DOWNGRADE" != "true" ] && [ "$PARAM_PLAN" != "true" ]; then
      print_error "${target} is older than the installed ${installed}, and the commits between them could not be read from ${KUBE_AGENTS_REPO_URL} to check for breaking changes."
      print_info "Restore access to it and re-run, or pass --allow-breaking-downgrade to roll back without the check."
      exit 1
    fi
    print_warning "Could not read the history between ${installed} and ${target} from ${KUBE_AGENTS_REPO_URL}; the downgrade check is skipped."
    return 0
  fi
  history_dir="$DOWNGRADE_HISTORY_SOURCE"

  target_commit="$(git -C "$history_dir" rev-parse "${target}^{commit}")"
  installed_commit="$(git -C "$history_dir" rev-parse "${installed}^{commit}")"
  [ "$target_commit" != "$installed_commit" ] || return 0
  if git -C "$history_dir" merge-base --is-ancestor "$installed_commit" "$target_commit" 2>/dev/null ||
    ! git -C "$history_dir" merge-base "$installed_commit" "$target_commit" >/dev/null 2>&1; then
    return 0
  fi

  if ! blocking="$(trap - ERR; breaking_commits_between "$history_dir" "$target_commit" "$installed_commit")"; then
    print_error "Could not read the commits between ${target} and the installed ${installed}."
    exit 1
  fi
  if [ -z "$blocking" ]; then
    print_success "Moving from ${installed} to ${target}: no commit it leaves behind is marked as a breaking change."
    return 0
  fi
  count="$(printf '%s\n' "$blocking" | wc -l | tr -d '[:space:]')"
  if [ "$PARAM_ALLOW_BREAKING_DOWNGRADE" = "true" ] || [ "$PARAM_PLAN" = "true" ]; then
    print_warning "Moving from ${installed} to ${target} leaves behind ${count} commit(s) marked as a breaking change:"
  else
    print_error "Moving from ${installed} to ${target} leaves behind ${count} commit(s) marked as a breaking change:"
  fi
  while IFS= read -r line; do
    echo "      ${line}"
  done <<<"$blocking"
  if [ "$PARAM_ALLOW_BREAKING_DOWNGRADE" = "true" ]; then
    print_info "--allow-breaking-downgrade: continuing."
    return 0
  fi
  if [ "$PARAM_PLAN" = "true" ]; then
    print_info "A real run refuses this move unless it is given --allow-breaking-downgrade."
    return 0
  fi
  print_info "Each can leave state on the cluster that ${target} cannot read. Read them, then re-run with --allow-breaking-downgrade to move anyway."
  print_info "Rolling back a release (${ROLLBACK_DOC}) has the steps a breaking change can need."
  exit 1
}

# Move a clone left by an earlier install (or a plain `git clone`) to the
# requested ref. Only the arm that runs without a checkout calls this: the two
# arms that run this script from one never move it. A clean kube-agents
# worktree whose HEAD is not already the ref is detached at it, a branch it was
# on (main, say) being left behind; the ref is fetched first only when the clone
# does not have it. Every other case prints which one applied and returns 0 so
# verify_local_source_ref, which runs next, reports it in its own words: a
# directory that is not the root of a Git worktree or whose HEAD is not a
# kube-agents revision, a dirty tree, or a fetch or checkout that fails
# (offline, a tag that does not exist).
refresh_existing_clone() {
  local repo_dir="$1"
  local expected_ref="$2"
  local head_commit="" expected_commit="" head_branch="" depth_opt=""
  # -e "$repo_dir/.git" (a directory, or the file a linked worktree carries)
  # rules out a plain directory inside a Git-managed HOME, which
  # --is-inside-work-tree alone would accept and every -C command below would
  # then act on: HOME itself would be fetched into and detached.
  if ! git -C "$repo_dir" rev-parse --is-inside-work-tree >/dev/null 2>&1 || [ ! -e "${repo_dir}/.git" ]; then
    print_info "Using existing repository at $repo_dir as-is: it is not the root of a Git worktree."
    return 0
  fi
  if ! head_commit="$(git -C "$repo_dir" rev-parse --verify HEAD 2>/dev/null)"; then
    print_info "Using existing repository at $repo_dir as-is: it has no commit checked out."
    return 0
  fi
  # ls-tree reads the tree object only, so a blobless clone answers without
  # fetching a blob.
  if [ -z "$(git -C "$repo_dir" ls-tree --name-only HEAD -- "$KUBE_AGENTS_CLONE_MARKER" 2>/dev/null)" ]; then
    print_info "Using existing repository at $repo_dir as-is: its HEAD is not a kube-agents revision (no $KUBE_AGENTS_CLONE_MARKER), so it was not moved."
    return 0
  fi
  if [ -n "$(git -C "$repo_dir" status --porcelain --untracked-files=no)" ]; then
    print_info "Using existing repository at $repo_dir without modifying local changes: the checkout is dirty, so '$expected_ref' was not fetched into it."
    return 0
  fi
  head_branch="$(git -C "$repo_dir" symbolic-ref --short -q HEAD || true)"
  if expected_commit="$(git -C "$repo_dir" rev-parse --verify "${expected_ref}^{commit}" 2>/dev/null)"; then
    if [ "$head_commit" = "$expected_commit" ]; then
      print_info "Using existing repository at $repo_dir: already at '$expected_ref' ($head_commit)."
      return 0
    fi
    print_info "Using existing repository at $repo_dir: it already has '$expected_ref' ($expected_commit); checking it out."
  else
    if [ "$(git -C "$repo_dir" rev-parse --is-shallow-repository 2>/dev/null)" = "true" ]; then
      depth_opt="$KUBE_AGENTS_FETCH_DEPTH_OPT"
    fi
    print_info "Using existing repository at $repo_dir: fetching '$expected_ref' from $KUBE_AGENTS_REPO_URL..."
    if ! fetch_source_ref "$repo_dir" "$expected_ref" "$depth_opt"; then
      print_warning "Could not fetch '$expected_ref' into $repo_dir; the checkout stays at $head_commit."
      return 0
    fi
    expected_commit="FETCH_HEAD"
  fi
  if ! git -C "$repo_dir" checkout --detach "$expected_commit"; then
    print_warning "Could not check out '$expected_ref' in $repo_dir; the checkout stays at $head_commit."
    return 0
  fi
  if [ -n "$head_branch" ]; then
    print_info "Moved $repo_dir from branch '$head_branch' ($head_commit) to '$expected_ref' (detached HEAD). The branch is left where it was and 'git checkout $head_branch' returns to it; untracked files such as install.env are kept."
  else
    print_info "Moved $repo_dir from $head_commit to '$expected_ref' (detached HEAD). 'git checkout $head_commit' returns to the previous revision; untracked files such as install.env are kept."
  fi
}

# Whether a directory may be adopted as this run's sources. Stricter than
# [ -d ] on purpose: verify_local_source_ref accepts anything that is not a Git
# worktree as soon as the script's own baked release version equals the
# requested ref — the default on every release copy — so a stale unpacked
# bundle or an unrelated tree left at this path would be announced as verified
# release sources and then applied to a live install. The first three checks
# match refresh_existing_clone's, and the fourth requires kube-agents' own
# installer helper in HEAD alongside install.sh; a directory that fails them is
# left alone and the run fetches its engine instead.
is_kube_agents_clone() {
  local repo_dir="$1"
  [ -n "$repo_dir" ] && [ -d "$repo_dir" ] || return 1
  git -C "$repo_dir" rev-parse --is-inside-work-tree >/dev/null 2>&1 || return 1
  [ -e "${repo_dir}/.git" ] || return 1
  git -C "$repo_dir" rev-parse --verify HEAD >/dev/null 2>&1 || return 1
  [ -n "$(git -C "$repo_dir" ls-tree --name-only HEAD -- "$KUBE_AGENTS_CLONE_MARKER" 2>/dev/null)" ] &&
    [ -n "$(git -C "$repo_dir" ls-tree --name-only HEAD -- "$KUBE_AGENTS_INSTALLER_COMMON_MARKER" 2>/dev/null)" ]
}

# Whether a checkout already sits on the requested ref. A preview may take its
# sources from the install's own checkout only in that case, because then
# nothing has to move for it.
clone_head_is_ref() {
  local repo_dir="$1"
  local expected_ref="$2"
  local head_commit="" expected_commit=""
  head_commit="$(git -C "$repo_dir" rev-parse --verify HEAD 2>/dev/null)" || return 1
  expected_commit="$(git -C "$repo_dir" rev-parse --verify "${expected_ref}^{commit}" 2>/dev/null)" || return 1
  [ "$head_commit" = "$expected_commit" ]
}

# Where this run's install configuration is, in install.sh's order of
# preference: an explicit KUBE_AGENTS_INSTALL_ENV, then the checkout the run's
# own sources came from, then the directory the operator is standing in, and
# the checkout discovered in HOME last.
#
# That last position is the point. A workstation that manages two installs has
# one $HOME/kube-agents and one install.env in it, so preferring it would load
# install A's chat space, allowed users, namespace and GitOps repository into a
# run the operator started in install B's directory and pointed at install B's
# cluster — and a full upgrade re-renders B from all of it. The flags name the
# cluster; they do not name the configuration.
resolve_install_env_file() {
  local repo_dir="$1"
  local install_checkout="${2:-}"
  if [ -n "${KUBE_AGENTS_INSTALL_ENV:-}" ]; then
    echo "${KUBE_AGENTS_INSTALL_ENV}"
    return 0
  fi
  if [ "$repo_dir" != "$install_checkout" ] && [ -f "${repo_dir}/install.env" ]; then
    echo "${repo_dir}/install.env"
    return 0
  fi
  if [ -f "$(pwd)/install.env" ]; then
    echo "$(pwd)/install.env"
    return 0
  fi
  if [ -n "$install_checkout" ] && [ -f "${install_checkout}/install.env" ]; then
    echo "${install_checkout}/install.env"
    return 0
  fi
  # Nothing exists yet. Naming the sources' own directory keeps the refusal
  # below pointing at the file the installer would have written.
  default_install_env_file "$repo_dir"
}

# Parameter Parsing
parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --upgrade-mode=*|-m=*) PARAM_UPGRADE_MODE="${1#*=}"; shift ;;
      --upgrade-mode|-m) PARAM_UPGRADE_MODE="$2"; shift 2 ;;
      --non-interactive|-y) PARAM_NON_INTERACTIVE="true"; shift ;;
      --plan) PARAM_PLAN="true"; shift ;;
      --keep-image-tag) PARAM_KEEP_IMAGE_TAG="true"; shift ;;
      --skip-image-check) PARAM_SKIP_IMAGE_CHECK="true"; shift ;;
      --drop-undeclared-values) PARAM_DROP_UNDECLARED_VALUES="true"; shift ;;
      --allow-breaking-downgrade) PARAM_ALLOW_BREAKING_DOWNGRADE="true"; shift ;;
      --allow-node-pool-destroy) PARAM_ALLOW_NODE_POOL_DESTROY="true"; shift ;;
      --dry-run) PARAM_DRY_RUN="true"; shift ;;
      --gcp-project-id=*) PARAM_PROJECT_ID="${1#*=}"; shift ;;
      --gcp-project-id) PARAM_PROJECT_ID="$2"; shift 2 ;;
      --gke-cluster-name=*) PARAM_CLUSTER_NAME="${1#*=}"; shift ;;
      --gke-cluster-name) PARAM_CLUSTER_NAME="$2"; shift 2 ;;
      --gcp-region=*) PARAM_REGION="${1#*=}"; shift ;;
      --gcp-region) PARAM_REGION="$2"; shift 2 ;;
      --agent-namespace=*) PARAM_AGENT_NAMESPACE="${1#*=}"; shift ;;
      --agent-namespace) PARAM_AGENT_NAMESPACE="$2"; shift 2 ;;
      --sizing-profile=*)
        PARAM_PLATFORM_AGENT_SIZING_PROFILE="${1#*=}"
        PARAM_PLATFORM_AGENT_SIZING_PROFILE_PASSED="true"
        shift ;;
      --sizing-profile)
        [ $# -ge 2 ] || { print_error "--sizing-profile requires a value (auto | small | medium | fleet)."; return 2; }
        PARAM_PLATFORM_AGENT_SIZING_PROFILE="$2"
        PARAM_PLATFORM_AGENT_SIZING_PROFILE_PASSED="true"
        shift 2 ;;
      --image-tag=*) PARAM_IMAGE_TAG="${1#*=}"; IMAGE_TAG_DEFAULTED_FROM_BAKED="false"; shift ;;
      --image-tag) PARAM_IMAGE_TAG="$2"; IMAGE_TAG_DEFAULTED_FROM_BAKED="false"; shift 2 ;;
      --help|-h) show_help; exit 0 ;;
      *) print_error "Unknown parameter: $1"; show_help >&2; return 2 ;;
    esac
  done
}

write_report() {
  local status="$1"
  # KUBE_AGENTS_UPGRADE_REPORT_FILE is for tests.
  local report_file="${KUBE_AGENTS_UPGRADE_REPORT_FILE:-/tmp/kube-agents-upgrade-report.json}"
  cat << EOF > "$report_file"
{
  "status": "$(json_escape "$status")",
  "upgrade_mode": "$(json_escape "$PARAM_UPGRADE_MODE")",
  "dry_run": ${PARAM_DRY_RUN},
  "non_interactive": ${PARAM_NON_INTERACTIVE},
  "target_image_tag": "$(json_escape "$PARAM_IMAGE_TAG")",
  "timestamp": "$(date -u +"%Y-%m-%dT%H:%M:%SZ" 2>/dev/null || echo "2026-08-05T00:00:00Z")"
}
EOF
  print_success "Upgrade report written to: $report_file"
}

# Runs lifecycle.sh from the composition directory with the install's Terraform
# state coordinates in the environment.
#
# One function rather than the same subshell written out at each call site: the
# plan and the apply must not be able to come to disagree about which state they
# are talking to. It also keeps `cd` and the two exports from leaking into the
# rest of the run -- and keeps shellcheck's SC2030/SC2031 quiet, which matters
# because CI runs a bare `shellcheck upgrade.sh` and fails on info severity.
run_lifecycle() {
  local composition_dir="$1"
  shift
  (
    cd "$composition_dir" || return 1
    KUBE_AGENTS_STATE_BUCKET="${KUBE_AGENTS_STATE_BUCKET:-$DEFAULT_KUBE_AGENTS_STATE_BUCKET}"
    KUBE_AGENTS_STATE_PREFIX="$(tf_state_prefix)"
    export KUBE_AGENTS_STATE_BUCKET KUBE_AGENTS_STATE_PREFIX
    # lifecycle.sh's guard_gvisor_pool_teardown reads this; only the flag sets it.
    if [ "$PARAM_ALLOW_NODE_POOL_DESTROY" = "true" ]; then
      export KUBEAGENTS_ALLOW_NODE_POOL_DESTROY=true
    fi
    ./lifecycle.sh "$@"
  )
}

checkout_owns_run_config() {
  local candidate="$1"
  [ -f "${candidate}/install.env" ] || return 1
  if [ -n "${KUBE_AGENTS_INSTALL_ENV:-}" ]; then
    # The same file, however it is spelled. An operator can point this at the
    # checkout's own install.env through a relative path, a symlink, or a
    # doubled slash, and a string compare would answer "no" and send a run that
    # is already reading that checkout's config off to a temporary clone. -ef
    # compares device and inode, so it answers for the file. The string compare
    # is only a fallback for a path that does not exist, which main() refuses
    # before this is ever reached (see the KUBE_AGENTS_INSTALL_ENV check next to
    # the --dry-run/--plan conflict); it stays for the source-only callers that
    # reach this function without going through main().
    if [ -e "$KUBE_AGENTS_INSTALL_ENV" ]; then
      [ "$KUBE_AGENTS_INSTALL_ENV" -ef "${candidate}/install.env" ]
    else
      [ "$KUBE_AGENTS_INSTALL_ENV" = "${candidate}/install.env" ]
    fi
    return
  fi
  if [ -f "$(pwd)/install.env" ] && ! [ "$(pwd)/install.env" -ef "${candidate}/install.env" ]; then
    return 1
  fi
  return 0
}

# Put this run's sources on disk, and name the install checkout it found. Both
# land in the variables named by $1 and $2 rather than being echoed, because
# the progress lines would otherwise be captured along with the paths — the
# arrangement, and the arm structure, of install.sh's acquire_source_repo.
#
# A tagless run cannot fetch its own engine — there is no tag to fetch — and
# cannot compare the checkout against a ref it was not given. Both are things
# the tag makes possible rather than things the run needs.
#
# What the tag does NOT excuse is the state of the checkout itself: a tagless
# run still applies this directory's Terraform and charts to a live install, so
# verify_local_source_clean runs either way and only the ref comparison is
# conditional.
acquire_upgrade_sources() {
  local repo_var="$1"
  local checkout_var="$2"
  local expected_ref="$3"
  # Named differently from the caller's variables on purpose: bash scopes
  # locals dynamically, so a local sharing a name with the variable named in
  # $1 or $2 would be the one printf -v writes to, and the caller would read
  # back an empty string.
  local resolved_dir="" found_checkout="" script_dir=""
  script_dir="$(script_checkout_dir)"
  if [ -n "$script_dir" ]; then
    resolved_dir="$script_dir"
  elif [ -f "$(pwd)/${KUBE_AGENTS_INSTALLER_COMMON_MARKER}" ] && {
    [ -z "$expected_ref" ] || ! is_kube_agents_clone "$(pwd)"
  }; then
    resolved_dir="$(pwd)"
  elif [ -z "$expected_ref" ]; then
    print_error "--plan and --keep-image-tag have to run from a kube-agents checkout: without --image-tag there is no ref to fetch the engine at."
    exit 1
  else
    # The checkout install.sh left behind is preferred over a fresh copy of the
    # same sources, because it is not only sources: the install's install.env
    # sits in it, and the upgrade refuses to re-render the install without one.
    # Fetching into a temporary directory instead is what made the documented
    # install and the documented upgrade disagree.
    #
    # Only inside this arm, and only when that checkout owns this run's
    # install.env. A run that already has a checkout keeps it, so a CI job that
    # checked out the ref it is reconciling is never redirected at whatever an
    # earlier install happened to leave in HOME. A developer clone in $(pwd)
    # without install.env yields to HOME's install checkout rather than being
    # detached onto the release tag, and a second install configured from
    # $(pwd)/install.env or KUBE_AGENTS_INSTALL_ENV outside HOME's checkout
    # fetches a temporary engine instead of overwriting HOME's terraform.tfvars.
    local clone_dir=""
    if [ -n "${HOME:-}" ]; then
      clone_dir="$(kube_agents_clone_dir)"
    fi
    if [ -f "$(pwd)/${KUBE_AGENTS_INSTALLER_COMMON_MARKER}" ] && checkout_owns_run_config "$(pwd)"; then
      found_checkout="$(pwd)"
    elif [ -n "$clone_dir" ] && is_kube_agents_clone "$clone_dir" && checkout_owns_run_config "$clone_dir"; then
      found_checkout="$clone_dir"
    fi
    # A preview promises to change nothing, and the operator's checkout is part
    # of "nothing": moving it to the requested release would leave the next
    # thing run from that directory — install.sh, uninstall.sh, terraform by
    # hand — on a revision the cluster is not on, after a command that said it
    # had changed nothing. So a preview never moves the checkout: it reuses it
    # only when it is already at the ref, and otherwise reads its engine from a
    # temporary copy, loading only the install's configuration from the
    # checkout. Reuse is not read-only: `--plan` over an at-ref checkout
    # regenerates its terraform.tfvars and initialises .terraform/ there, as a
    # real upgrade would; neither is tracked, and HEAD stays where it was.
    local preview="false"
    if [ "$PARAM_PLAN" = "true" ] || [ "$PARAM_DRY_RUN" = "true" ]; then
      preview="true"
    fi
    if [ -n "$found_checkout" ] && [ "$preview" = "false" ]; then
      resolved_dir="$found_checkout"
      # Read before the move, so the EXIT trap can undo it if this run refuses
      # later. refresh_existing_clone is pinned byte-equal to install.sh's, so
      # the bookkeeping sits here rather than inside it: install.sh moves a
      # clone it made, this moves the operator's own directory.
      local prev_head="" prev_branch="" now_head="" had_ref="false"
      prev_head="$(git -C "$resolved_dir" rev-parse --verify HEAD 2>/dev/null || echo "")"
      prev_branch="$(git -C "$resolved_dir" symbolic-ref --short -q HEAD || true)"
      if [ -n "$expected_ref" ] && git -C "$resolved_dir" rev-parse --verify "${expected_ref}^{commit}" >/dev/null 2>&1; then
        had_ref="true"
      fi
      refresh_existing_clone "$resolved_dir" "$expected_ref"
      now_head="$(git -C "$resolved_dir" rev-parse --verify HEAD 2>/dev/null || echo "")"
      if [ -n "$prev_head" ] && [ -n "$now_head" ] && [ "$prev_head" != "$now_head" ]; then
        MOVED_CHECKOUT_DIR="$resolved_dir"
        MOVED_CHECKOUT_PREV_HEAD="$prev_head"
        MOVED_CHECKOUT_PREV_BRANCH="$prev_branch"
      fi
      if [ "$had_ref" = "true" ]; then
        SOURCES_ADOPTED_CHECKOUT="true"
      fi
    elif [ -n "$found_checkout" ] && clone_head_is_ref "$found_checkout" "$expected_ref"; then
      resolved_dir="$found_checkout"
      SOURCES_ADOPTED_CHECKOUT="true"
      print_info "Using the install checkout at ${resolved_dir}: it is already at '${expected_ref}'."
    else
      if [ -n "$found_checkout" ]; then
        print_info "Previewing '${expected_ref}' from a temporary copy: ${found_checkout} is on another revision, and a preview does not move it."
      fi
      TEMP_REPO_DIR="$(mktemp -d)"
      resolved_dir="${TEMP_REPO_DIR}/kube-agents"
      print_info "Fetching the upgrade engine for '${expected_ref}'..."
      git clone --filter=blob:none --no-checkout "$KUBE_AGENTS_REPO_URL" "$resolved_dir"
      # Through fetch_source_ref, the way install.sh fetches: by object name for
      # a commit SHA and under refs/tags for a release, and from the repository
      # URL rather than the clone's own origin.
      fetch_source_ref "$resolved_dir" "$expected_ref" "$KUBE_AGENTS_FETCH_DEPTH_OPT"
      git -C "$resolved_dir" checkout --detach FETCH_HEAD
    fi
  fi
  if [ -n "$expected_ref" ]; then
    verify_local_source_ref "$resolved_dir" "$expected_ref"
  else
    verify_local_source_clean "$resolved_dir"
  fi
  printf -v "$repo_var" '%s' "$resolved_dir"
  printf -v "$checkout_var" '%s' "$found_checkout"
}

# Gateway request redaction has been on by default since #8467, but every
# install.sh first run before it recorded LITELLM_REDACTION_ENABLED=false in
# install.env, and this script renders from that file, so those installs stay
# off. Say so once, and how to turn it on; change nothing in install.env (the
# maintainers' decision on #8467). "Once" is a line in a notices file beside
# install.env, not a key in it: install.env is the install's configuration,
# and this is a record of what was said, not a setting. A preview says it
# without recording it, so the real run says it too.
# Whether the loaded install.env records LITELLM_REDACTION_ENABLED as a
# spelling of off: what the tfvars generator would render as enabled = false.
# A misspelling is not off; the generator refuses it.
install_env_records_redaction_off() {
  local file="$1"
  grep -qE '^[[:space:]]*(export[[:space:]]+)?LITELLM_REDACTION_ENABLED=' "$file" 2>/dev/null || return 1
  [ -n "${LITELLM_REDACTION_ENABLED:-}" ] || return 1
  is_bool_spelling "$LITELLM_REDACTION_ENABLED" || return 1
  ! is_truthy "$LITELLM_REDACTION_ENABLED"
}

# retag_keeps_redaction_off <install.env> <release values JSON>: a chart-only
# retag sets litellm.redaction.enabled=false only when install.env records it
# off and the release's own values don't set it (#8467). Read with python3,
# which every mode requires (jq is not required for --upgrade-mode=operator).
# Only a clean "not set" adds the off: values that don't parse, or a python3
# that fails to run, leave the release's own value (or the chart default, on)
# in place rather than overriding it.
retag_keeps_redaction_off() {
  install_env_records_redaction_off "$1" || return 1
  local rc=0
  printf '%s' "$2" | python3 -c '
import json, sys
try:
    values = json.load(sys.stdin)
except Exception:
    sys.exit(2)
litellm = values.get("litellm") if isinstance(values, dict) else None
redaction = litellm.get("redaction") if isinstance(litellm, dict) else None
sys.exit(0 if isinstance(redaction, dict) and "enabled" in redaction else 1)
' 2>/dev/null || rc=$?
  [ "$rc" -eq 1 ]
}

notice_recorded_redaction_off() {
  local file="$1"
  install_env_records_redaction_off "$file" || return 0
  local notices
  notices="$(dirname "$file")/${INSTALL_NOTICES_FILE_NAME}"
  if [ -f "$notices" ] && grep -qxF "$REDACTION_DEFAULT_NOTICE_ID" "$notices"; then
    return 0
  fi
  print_info "Gateway request redaction is now on by default, but ${file} records LITELLM_REDACTION_ENABLED=${LITELLM_REDACTION_ENABLED}, so this install keeps it off. Nothing is changed."
  print_info "To turn it on with the new defaults, empty LITELLM_REDACTION_ENABLED and LITELLM_REDACTION_IP_ACTION in ${file}, then run upgrade.sh again; LITELLM_REDACTION_ENABLED=true also turns it on but pseudonymises IP literals unless LITELLM_REDACTION_IP_ACTION names another action. This notice is shown once."
  if [ "${PARAM_DRY_RUN:-false}" != "true" ] && [ "${PARAM_PLAN:-false}" != "true" ]; then
    { printf '%s\n' "$REDACTION_DEFAULT_NOTICE_ID" >>"$notices"; } 2>/dev/null || true
  fi
}

main() {
  parse_args "$@"
  print_banner

  # --image-tag may be omitted, and for a plan it usually should be. The tag is
  # then read off the running install further down, which separates the two
  # things a run could be about: an install whose IMAGES are behind main
  # (visible, expected, and what the redeploy workflows exist to fix) and one
  # whose INFRASTRUCTURE is behind main (invisible — #1117).
  #
  # An UPGRADE can ask for the same thing, but only by saying so:
  # --keep-image-tag means "converge everything except the images". That is
  # what a scheduled reconcile of autopush wants, because autopush tracks
  # main's tip through image publishes and pinning it to whichever commit the
  # reconcile ran from would roll its images BACKWARDS to that commit.
  #
  # A flag rather than "empty means keep", because empty already means
  # something: it is the shape of a CI job whose IMAGE_TAG variable did not
  # resolve, and that has to stay the hard error it has always been.
  drop_baked_default_on_a_line_checkout_past_it "$(script_checkout_dir)"
  if [ -z "$PARAM_IMAGE_TAG" ] && [ "$PARAM_KEEP_IMAGE_TAG" = "true" ]; then
    print_info "--keep-image-tag: this run keeps the tag the install is already serving."
  elif [ -z "$PARAM_IMAGE_TAG" ] && [ "$PARAM_PLAN" = "true" ]; then
    print_info "No --image-tag given; the plan will use the tag this install is already running."
  elif [ -z "$PARAM_IMAGE_TAG" ]; then
    if baked_default_was_dropped && { [ "$PARAM_NON_INTERACTIVE" = "true" ] || ! { [ -c /dev/tty ] && ( : </dev/tty ) 2>/dev/null; }; }; then
      print_error "--image-tag is required from a release-line checkout past its release; pass this commit's full SHA (above) or a validated release tag."
      exit 1
    fi
    if [ "$PARAM_NON_INTERACTIVE" = "true" ]; then
      print_error "--image-tag is required; this copy of the script carries no baked release version. Re-run the release-pinned script for the version you want, or pass a validated release tag or full commit SHA."
      exit 1
    fi
    if [ -c /dev/tty ] && ( : </dev/tty ) 2>/dev/null; then
      printf '%b' "  ${C_CYAN}Target image tag (validated release tag or full commit SHA): ${C_RESET}" >/dev/tty
      read -r PARAM_IMAGE_TAG </dev/tty
      # A bare Enter is still the empty tag this arm exists to reject, and
      # nothing further down catches it: validate_immutable_ref, whose first
      # branch rejects an empty ref, runs only when a tag is present. Without
      # this, pressing Enter would skip verify_local_source_ref and silently
      # become --keep-image-tag.
      if [ -z "$PARAM_IMAGE_TAG" ]; then
        print_error "--image-tag is required; use a validated release tag or full commit SHA. To upgrade everything except the images, pass --keep-image-tag."
        exit 1
      fi
    else
      print_error "--image-tag is required when no interactive terminal is available and this copy of the script carries no baked release version. Re-run the release-pinned script for the version you want, or pass --image-tag."
      exit 1
    fi
  fi
  if [ -n "$PARAM_IMAGE_TAG" ] && [ "$PARAM_KEEP_IMAGE_TAG" = "true" ]; then
    print_error "--keep-image-tag and --image-tag ask for opposite things. Pass one."
    exit 1
  fi
  if [ -n "$PARAM_IMAGE_TAG" ]; then
    validate_immutable_ref "$PARAM_IMAGE_TAG"
  fi

  case "$PARAM_UPGRADE_MODE" in
    full|harness|operator) ;;
    *) print_error "Unsupported upgrade mode '$PARAM_UPGRADE_MODE'. Use full, harness, or operator."; exit 1 ;;
  esac
  if [ "$PARAM_ALLOW_NODE_POOL_DESTROY" = "true" ] && [ "$PARAM_UPGRADE_MODE" != "full" ]; then
    print_error "--allow-node-pool-destroy applies to --upgrade-mode=full, the only mode that runs Terraform. Harness and operator upgrades touch no node pool."
    exit 1
  fi
  if [ "$PARAM_DROP_UNDECLARED_VALUES" = "true" ] && [ "$PARAM_UPGRADE_MODE" = "full" ]; then
    print_error "--drop-undeclared-values applies to --upgrade-mode=operator and harness, which reuse the release's recorded values. A full upgrade renders them from install.env."
    exit 1
  fi
  if [ "$PARAM_PLATFORM_AGENT_SIZING_PROFILE_PASSED" = "true" ] && [ "$PARAM_UPGRADE_MODE" = "operator" ]; then
    print_error "--sizing-profile does not apply to --upgrade-mode=operator (operator mode only applies CRDs and re-tags the operator image). Use --upgrade-mode=full or --upgrade-mode=harness."
    exit 1
  fi

  if [ "$PARAM_DRY_RUN" = "true" ] && [ "$PARAM_PLAN" = "true" ]; then
    print_error "--dry-run and --plan are different previews and cannot be combined: --dry-run answers offline from configuration, --plan answers from the install's Terraform state."
    exit 1
  fi

  # An explicit pointer at a file that is not there is a typo, not a lookup
  # order to fall through. Naming it here is the parity install.sh already has
  # in bootstrap_install_env; without it the run ends at "No install
  # configuration (install.env) was found in <somewhere>", which blames a
  # directory the operator never chose and never prints the path they did.
  #
  # Before acquire_upgrade_sources on purpose. The pointer is also what
  # checkout_owns_run_config compares against, so a nonexistent one makes the
  # install checkout look like somebody else's and sends the run off to clone
  # the engine into a temporary directory first -- work thrown away, and a
  # worse directory to be named in the refusal that follows.
  if [ -n "${KUBE_AGENTS_INSTALL_ENV:-}" ] && [ ! -f "${KUBE_AGENTS_INSTALL_ENV}" ]; then
    print_error "KUBE_AGENTS_INSTALL_ENV names '${KUBE_AGENTS_INSTALL_ENV}', which does not exist."
    print_info "Point it at the install's install.env, or unset it to search this run's sources, the current directory, and the install checkout in \$HOME/kube-agents."
    exit 1
  fi

  # python3: installer_common's state readers and the pre-apply scope check
  # compare JSON with it, and the re-tag modes filter the release's values.
  local required_tools=(gcloud kubectl helm python3)
  # jq: the harness step's plugin re-tag reads the release's values with it,
  # and the post-upgrade image check that harness and full modes run has
  # needed it all along. The operator step does neither.
  if [ "$PARAM_UPGRADE_MODE" != "operator" ]; then
    required_tools+=(jq)
  fi
  if [ "$PARAM_UPGRADE_MODE" = "full" ]; then
    required_tools+=(terraform)
  fi
  local tool
  for tool in "${required_tools[@]}"; do
    if ! command -v "$tool" >/dev/null 2>&1; then
      print_error "Required CLI tool '$tool' is not installed."
      exit 1
    fi
  done

  local repo_dir="" install_checkout=""
  acquire_upgrade_sources repo_dir install_checkout "$PARAM_IMAGE_TAG"

  print_step "1. Validating Upgrade Target & Environment"
  print_info "Upgrade Mode: ${C_BOLD}${PARAM_UPGRADE_MODE}${C_RESET}"
  print_info "Target Image Tag: ${C_BOLD}${PARAM_IMAGE_TAG}${C_RESET}"

  # Shared defaults, the install.env loader, and the terraform.tfvars generator.
  # Sourced here rather than just before the generator, because the state load
  # below needs load_install_env. Print helpers are already defined above, as
  # the file expects.
  # shellcheck disable=SC1091
  source "${repo_dir}/${KUBE_AGENTS_INSTALLER_COMMON_MARKER}"

  # install.env is the install's configuration, and the only one. It is resolved
  # against the install checkout as well as this run's sources, because a
  # preview reads its engine from a temporary copy, which has no install.env.
  local install_env_file
  install_env_file="$(resolve_install_env_file "$repo_dir" "$install_checkout")"
  # Absolute now, as install.sh makes it: the chat checklist's re-run command
  # names this path for a paste from any directory.
  case "$install_env_file" in
    /*) ;;
    *) install_env_file="$(pwd)/${install_env_file}" ;;
  esac
  # Clear any shell-exported coordinates before sourcing the file: load_install_env
  # only unsets NAMESPACE, so without this an install.env that omits REGION while
  # the caller's shell exports REGION=europe-west1 would make the cross-check
  # below blame install.env for a value the file never recorded.
  unset PROJECT_ID CLUSTER_NAME REGION
  unset PROJECT_NUMBER
  if load_install_env "$install_env_file"; then
    print_success "Loaded install configuration from: ${install_env_file}"
    notice_recorded_redaction_off "$install_env_file"
  else
    local searched="${repo_dir}"
    if [ -n "$install_checkout" ] && [ "$install_checkout" != "$repo_dir" ]; then
      searched="${searched} or ${install_checkout}"
    fi
    print_warning "No install configuration (install.env) was found in ${searched}."
    # Fail closed, and do it here: the upgrade re-renders the PlatformAgent
    # Custom Resource from this file, so upgrading without it would silently
    # reset chat, allowed users, dashboard, and model-provider configuration to
    # blank defaults. The refusal used to sit below the --dry-run exit, which
    # made the preview answer "here is what would happen" to a run that would
    # in fact have refused -- and .agents/skills/upgrade-kube-agents/SKILL.md
    # offers --dry-run as the pre-flight check. A preview of a run that cannot
    # happen is worth nothing, so both previews stop here with the real run.
    print_error "Refusing to upgrade without the installation's configuration."
    print_info "Run upgrade.sh from the directory holding the install's install.env, point KUBE_AGENTS_INSTALL_ENV at one, or keep the install checkout the installer left in \$HOME/kube-agents."
    exit 1
  fi
  # GITOPS_ORG / GITOPS_REPO are the names; a configuration still carrying
  # GITHUB_ORG / GITHUB_REPO is accepted with a warning. Runs after the load and
  # before anything reads the coordinates.
  normalize_gitops_repo_vars
  # install.env records the operator-facing MEMORY; MEMORY_PROVIDER is the name
  # the chart and the generator read. Derived here, after the load and before
  # anything reads it.
  normalize_memory_vars
  _upgrade_validate_sizing_profile() {
    local val="${1:-}" item
    if declare -F is_valid_platform_agent_sizing_profile >/dev/null; then
      is_valid_platform_agent_sizing_profile "$val"
      return $?
    fi
    for item in $UPGRADE_SIZING_PROFILE_VALUES; do
      [ "$val" = "$item" ] && return 0
    done
    return 1
  }

  local sizing_profile_explicit="false"
  local file_sizing_profile="${PLATFORM_AGENT_SIZING_PROFILE:-}"
  if [ -n "$file_sizing_profile" ] || [ "$PARAM_PLATFORM_AGENT_SIZING_PROFILE_PASSED" = "true" ]; then
    sizing_profile_explicit="true"
  fi
  if [ "$PARAM_PLATFORM_AGENT_SIZING_PROFILE_PASSED" = "true" ]; then
    if ! _upgrade_validate_sizing_profile "${PARAM_PLATFORM_AGENT_SIZING_PROFILE:-}"; then
      print_error "--sizing-profile='${PARAM_PLATFORM_AGENT_SIZING_PROFILE:-}' is not valid; use ${UPGRADE_SIZING_PROFILE_CHOICES}."
      exit 1
    fi
    local default_profile="${DEFAULT_PLATFORM_AGENT_SIZING_PROFILE:-$PLATFORM_AGENT_SIZING_PROFILE_DEFAULT}"
    if [ -n "$file_sizing_profile" ] && [ "$file_sizing_profile" != "$PARAM_PLATFORM_AGENT_SIZING_PROFILE" ]; then
      print_warning "--sizing-profile='${PARAM_PLATFORM_AGENT_SIZING_PROFILE}' overrides PLATFORM_AGENT_SIZING_PROFILE='${file_sizing_profile}' in ${install_env_file:-install.env} for this run only; update ${install_env_file:-install.env} so future upgrades keep it."
    elif [ -z "$file_sizing_profile" ] && [ "$PARAM_PLATFORM_AGENT_SIZING_PROFILE" != "$default_profile" ]; then
      print_warning "--sizing-profile='${PARAM_PLATFORM_AGENT_SIZING_PROFILE}' applies for this run only (${install_env_file:-install.env} has no PLATFORM_AGENT_SIZING_PROFILE, so future upgrades default to '${default_profile}')."
    fi
    export PLATFORM_AGENT_SIZING_PROFILE="$PARAM_PLATFORM_AGENT_SIZING_PROFILE"
  elif [ -n "$file_sizing_profile" ] && ! _upgrade_validate_sizing_profile "$file_sizing_profile"; then
    print_error "PLATFORM_AGENT_SIZING_PROFILE='${file_sizing_profile}' in ${install_env_file:-install.env} is not valid; use ${UPGRADE_SIZING_PROFILE_CHOICES}."
    exit 1
  fi
  # A GITHUB_APP_ID that is a name rather than the App's number leaves the
  # token minter crash-looping behind Helm's rollout wait (#3076); refused here,
  # --dry-run included. Guarded: an older target's helpers lack it.
  # GitHub only: a GitLab install does not read the key (install.sh drops a
  # leftover one the same way).
  if declare -F validate_github_app_id >/dev/null && [ "${GITOPS_FORGE:-github}" = "github" ]; then
    validate_github_app_id "${GITHUB_APP_ID:-}" "GITHUB_APP_ID in ${install_env_file:-install.env}" || exit 1
  fi

  local target_project="${PARAM_PROJECT_ID:-${PROJECT_ID:-}}"
  local target_cluster="${PARAM_CLUSTER_NAME:-${CLUSTER_NAME:-$DEFAULT_CLUSTER_NAME}}"
  local target_region="${PARAM_REGION:-${REGION:-$DEFAULT_REGION}}"

  if [ -z "$target_project" ]; then
    target_project="$(gcloud config get-value project 2>/dev/null || true)"
  fi
  if [ -z "$target_project" ]; then
    print_error "A GCP project is required. Pass --gcp-project-id or configure one with gcloud."
    exit 1
  fi

  print_info "GCP Target Project: ${C_BOLD}${target_project}${C_RESET}"
  print_info "GKE Target Cluster: ${C_BOLD}${target_cluster}${C_RESET} (${target_region})"

  # The loaded configuration records the install it belongs to, and the flags
  # can name a different one. The lookup order is what usually keeps those in
  # step -- standing in an install's directory upgrades that install -- but the
  # piped one-liner has nowhere to stand, so $HOME/kube-agents/install.env is
  # what gets loaded whatever --gke-cluster-name says. A full upgrade
  # re-renders the PlatformAgent CR from that file, so the mismatch does not
  # merely upgrade the wrong install: it writes A's chat space, allowed users,
  # model provider and NAMESPACE into B. Unlike the dirty-checkout check, both
  # a real run and --plan refuse here; only --dry-run reports it and goes on.
  #
  # Unconditional: a run with no configuration at all has already stopped above.
  local coordinate_conflicts=""
  if [ -n "$PARAM_PROJECT_ID" ] && [ -n "${PROJECT_ID:-}" ] && [ "$PARAM_PROJECT_ID" != "$PROJECT_ID" ]; then
    coordinate_conflicts="${coordinate_conflicts}    --gcp-project-id=${PARAM_PROJECT_ID}, but PROJECT_ID=${PROJECT_ID}"$'\n'
  fi
  if [ -n "$PARAM_CLUSTER_NAME" ] && [ -n "${CLUSTER_NAME:-}" ] && [ "$PARAM_CLUSTER_NAME" != "$CLUSTER_NAME" ]; then
    coordinate_conflicts="${coordinate_conflicts}    --gke-cluster-name=${PARAM_CLUSTER_NAME}, but CLUSTER_NAME=${CLUSTER_NAME}"$'\n'
  fi
  if [ -n "$PARAM_REGION" ] && [ -n "${REGION:-}" ] && [ "$PARAM_REGION" != "$REGION" ]; then
    coordinate_conflicts="${coordinate_conflicts}    --gcp-region=${PARAM_REGION}, but REGION=${REGION}"$'\n'
  fi
  if [ -n "$coordinate_conflicts" ]; then
    # Only --dry-run warns and goes on: it exits immediately below without
    # touching the checkout. --plan would go on to write terraform.tfvars and
    # run lifecycle.sh plan (which reconfigures .terraform/ in repo_dir),
    # diffing one install's configuration against another's state while
    # rewriting the first install's checkout.
    if [ "$PARAM_DRY_RUN" = "true" ]; then
      print_warning "${install_env_file} was written for another install, and this preview reads it anyway:"
      printf '%s' "$coordinate_conflicts" >&2
    else
      print_error "Refusing to upgrade: ${install_env_file} records a different install than the flags name."
      printf '%s' "$coordinate_conflicts" >&2
      print_info "A full upgrade re-renders the PlatformAgent CR from that file, so this would write one install's configuration into another. Point KUBE_AGENTS_INSTALL_ENV at the install.env of the install you are upgrading, run from its checkout, or drop the flags that disagree with it."
      exit 1
    fi
  fi

  if [ "$PARAM_DRY_RUN" = "true" ]; then
    print_step "2. Dry-Run Upgrade Plan Preview"
    echo -e "  • ${C_CYAN}Action:${C_RESET} Perform ${PARAM_UPGRADE_MODE} upgrade on cluster '${target_cluster}'"
    echo -e "  • ${C_CYAN}Image Overrides:${C_RESET} ${REGISTRY_PREFIX:-$DEFAULT_REGISTRY_PREFIX}/*:${PARAM_IMAGE_TAG}"
    local dry_run_profile="${PLATFORM_AGENT_SIZING_PROFILE:-${DEFAULT_PLATFORM_AGENT_SIZING_PROFILE:-$PLATFORM_AGENT_SIZING_PROFILE_DEFAULT}}"
    if [ "${PARAM_UPGRADE_MODE:-full}" = "operator" ]; then
      dry_run_profile="${dry_run_profile} (not applied in --upgrade-mode=operator)"
    fi
    echo -e "  • ${C_CYAN}Runtime Sizing Profile:${C_RESET} ${dry_run_profile}"
    echo -e "  • ${C_CYAN}Secrets:${C_RESET} generate SESSION_KV_API_KEY / SESSION_KV_SALT into '${PLATFORM_AGENT_SECRET}' only if absent (existing values are never rewritten)"
    echo -e "  • ${C_CYAN}Secrets:${C_RESET} generate the shell sandbox SSH keypair into '${PLATFORM_AGENT_SECRET}' and '${PLATFORM_AGENT_SHELL_AUTHORIZED_KEYS_SECRET}' only if absent"
    write_report "DRY_RUN_COMPLETE"
    exit 0
  fi

  export PROJECT_ID="$target_project"
  export CLUSTER_NAME="$target_cluster"
  export REGION="$target_region"

  print_step "2. Connecting kubectl to GKE Cluster"
  # Taken from repo_dir rather than beside this script: upgrade.sh is also run
  # piped from curl, where BASH_SOURCE names no directory to look in.
  local dns_helper="${repo_dir}/scripts/installer/gke_dns_endpoint.sh"
  GKE_DNS_ENDPOINT_FLAG=""
  if [ -f "$dns_helper" ]; then
    # source= points -x runs at the real file; disable=SC1091 covers the bare
    # `shellcheck upgrade.sh` that CI runs, where the directive locates the file
    # but following it still needs -x, so the info-level finding fails the job.
    # shellcheck source=scripts/installer/gke_dns_endpoint.sh
    # shellcheck disable=SC1091
    source "$dns_helper"
    gke_dns_endpoint_flag "$target_cluster" "$target_region" "$target_project"
    if [ -n "$GKE_DNS_ENDPOINT_FLAG" ]; then
      print_info "Cluster '${target_cluster}' publishes an external DNS endpoint; using it."
    fi
  fi
  # Unquoted on purpose: empty must contribute no argument at all.
  # shellcheck disable=SC2086
  gcloud container clusters get-credentials "$target_cluster" --location="$target_region" --project="$target_project" $GKE_DNS_ENDPOINT_FLAG
  # An older target tree's helpers have no isolate_kubeconfig: that run follows
  # the kubeconfig's current context, as every run did before.
  if ! declare -F isolate_kubeconfig >/dev/null; then
    print_warning "The target revision's installer cannot pin this run to its cluster; it follows the kubeconfig's current context. Do not switch contexts until it finishes."
  elif ! isolate_kubeconfig; then
    print_error "Could not pin this run to context '$(gke_context_name)': kubectl is missing, has no such context, or could not copy it to a private kubeconfig under ${TMPDIR:-/tmp}; refusing to run against whichever cluster is current."
    exit 1
  fi

  # --agent-namespace beats the loaded configuration for this run, the way the
  # three coordinates above do. Empty falls through to install.env's NAMESPACE
  # and then to DEFAULT_NAMESPACE, which is what every run did before the flag.
  local target_namespace="${PARAM_AGENT_NAMESPACE:-${NAMESPACE:-$DEFAULT_NAMESPACE}}"
  export NAMESPACE="$target_namespace"

  # A tag read off the install below is not a move, so it is not checked as
  # one: a tagless plan's state tag trails the running tag on an environment
  # that tracks main, and checking it would report image lag as a rollback.
  local target_named_by_run="false"
  [ -z "$PARAM_IMAGE_TAG" ] || target_named_by_run="true"
  if [ -z "$PARAM_IMAGE_TAG" ] && [ "$PARAM_PLAN" = "true" ]; then
    # A PLAN's reference point is Terraform state, not the cluster, so the tag
    # it plans at has to be the one the last apply RECORDED. The two differ by
    # design on these environments: the redeploy workflows move the running tag
    # with `helm upgrade --reset-then-reuse-values` and never run Terraform, so
    # autopush's cluster advances with every push to main while state stays
    # where the last reconcile left it.
    #
    # Planning at the running tag would therefore render an image_tag into
    # terraform.tfvars that state does not have, helm_release.kube_agents would
    # plan an in-place update, and the daily drift report would open on image
    # lag every day main has moved — the exact thing reading the tag off the
    # cluster was meant to keep OUT of the report, and an issue that never
    # reaches the clean plan that closes it.
    PARAM_IMAGE_TAG="$(tf_state_image_tag)"
    if [ -n "$PARAM_IMAGE_TAG" ]; then
      print_success "Planning at the tag this install's Terraform state records: ${PARAM_IMAGE_TAG}"
    else
      # No state, or state written before this composition had the output.
      # Falling back to the cluster keeps the plan possible; it just cannot
      # promise the image tag is out of it, so say so rather than let a reader
      # take an image-lag diff for infrastructure drift.
      print_warning "This install's Terraform state records no image tag, so the plan falls back to the tag the cluster is running. Any difference between the two will appear in the plan as a change to helm_release.kube_agents. The first apply records it and later plans are clean."
    fi
  fi

  if [ -z "$PARAM_IMAGE_TAG" ]; then
    PARAM_IMAGE_TAG="$(running_image_tag "$target_namespace")"
    if [ -z "$PARAM_IMAGE_TAG" ]; then
      print_error "Could not read the running image tag from deployment/${PLATFORM_AGENT_DEPLOYMENT} in '${target_namespace}'."
      print_info "Pass --image-tag to name one instead."
      exit 1
    fi
    # Validated like any other, because this one is applied like any other. It
    # reaches terraform.tfvars and the composition, so an install that happens
    # to be serving a mutable ref — `:latest` from a hand-rolled redeploy —
    # must not have that ref written into the configuration by an unattended
    # run. Reading the tag off the cluster rather than off a flag is not a
    # reason to trust it any further.
    validate_immutable_ref "$PARAM_IMAGE_TAG"
    print_success "Using the tag this install is running: ${PARAM_IMAGE_TAG}"
  fi

  # Before the Secret backfills, the first step that writes to the cluster.
  if [ "$target_named_by_run" = "true" ]; then
    check_downgrade_for_mode "$target_namespace" "$PARAM_UPGRADE_MODE" "$PARAM_IMAGE_TAG" "$repo_dir"
  fi

  # And the image check, on every run: a kept tag moves no tag, but a full
  # apply renders the registry from the configuration, and that can move. A
  # plan and a full apply render REGISTRY_PREFIX; operator and harness keep the
  # registry the install serves for the image they move, and move the tag. A plan applies nothing, so
  # the check speaks there and does not refuse. Guarded: an older target's
  # installer_common.sh lacks it.
  if [ "$PARAM_SKIP_IMAGE_CHECK" = "true" ]; then
    print_warning "--skip-image-check: not asking the registry whether it holds the images at ${PARAM_IMAGE_TAG}."
  elif declare -F check_target_images_exist >/dev/null; then
    local image_check_registry="${REGISTRY_PREFIX:-$DEFAULT_REGISTRY_PREFIX}" image_check_mode="$IMAGE_CHECK_MODE_REFUSE" image_check_source=""
    if [ "$PARAM_PLAN" = "true" ]; then
      image_check_mode="$IMAGE_CHECK_MODE_WARN"
    elif [ "$PARAM_UPGRADE_MODE" != "full" ]; then
      local served_registry=""
      served_registry="$(running_image_registry "$target_namespace" "$PARAM_UPGRADE_MODE")"
      # A retag keeps the install's registry, so the refusal must not point at
      # REGISTRY_PREFIX: the check is told whose registry it asks.
      if [ -n "$served_registry" ]; then
        image_check_registry="$served_registry"
        image_check_source="${IMAGE_CHECK_REGISTRY_SERVED:-}"
      fi
    fi
    check_target_images_exist "$repo_dir" "$image_check_registry" "$PARAM_IMAGE_TAG" "$target_namespace" "$image_check_mode" ${image_check_source:+"$image_check_source"} || exit 1
  fi

  if [ "$PARAM_PLAN" = "true" ]; then
    # Both backfills PATCH a live Secret when a key is absent, which a plan may
    # not do. Skipping them costs the plan nothing: what they would add is not
    # Terraform-managed and so appears in no plan either way.
    print_info "Plan mode: skipping the Session KV backfill and the shell sandbox key backfill, which would patch the live Secret."
  else
    print_step "3. Reconciling Pod-Scoped Session Keys"
    backfill_session_kv_keys "$target_namespace"
    # Rolls the agent on the same terms as the Session KV keys, and for the same
    # reason: the sandbox StatefulSet the operator renders mounts the public half,
    # and the gateway pod stages the private half from a Secret volume in an init
    # container that runs once. An install that gains the pair without a restart
    # gains a sandbox it cannot ssh into.
    backfill_sandbox_ssh_key "$target_namespace"
  fi

  # The chart-only fast path: a mode that moves no GCP resource re-tags the
  # images it owns on the live release and leaves the rest of the values as
  # they are. The regenerated tfvars carry the same new tag, so the next full
  # `terraform apply` agrees with the release instead of reverting it.
  #
  # Takes every key it must move in one `helm upgrade`, not one call per key:
  # two sequential upgrades leave the release briefly holding a new agent
  # against an old sandbox, and the second one's reused values would have to
  # re-read what the first wrote.
  #
  # --reset-values with the release's own values, not --reuse-values.
  # --reuse-values renders this checkout's chart against only the previous
  # release's values, so any key the chart gained since that release is simply
  # absent: upgrading a pre-split install this way hits a nil pointer in
  # operator-deployment.yaml, or renders the sandbox image as ":<tag>" and
  # leaves the StatefulSet unable to start. Resetting first takes the checkout's
  # defaults for the new keys and re-applies the release's own overrides on top,
  # which is what --reset-then-reuse-values does. The overrides come from retag_values rather than that flag so that a key this
  # chart does not declare can be dropped: the flag has no way to leave one out.
  # Piped, so the recorded values never land in a file. The newline is not
  # optional: Helm 4 drops an unterminated last line of a length that is a
  # multiple of 4096 bytes, which here is every value at once.
  helm_retag() {
    local set_args=()
    local set_key
    for set_key in "$@"; do
      set_args+=(--set "${set_key}=${PARAM_IMAGE_TAG}")
    done
    # Request redaction is on by default since #8467, and a release rendered
    # before it carries no litellm.redaction key when it was off, so a retag
    # over the new chart would turn it on. An install.env that records it off
    # keeps it off here, unless the release's own values set it (an
    # extra_helm_values or a Helm change turned it on): those are re-applied
    # above and win, as they do in --upgrade-mode=full.
    if retag_keeps_redaction_off "${install_env_file:-}" "$RETAG_VALUES_JSON"; then
      set_args+=(--set "litellm.redaction.enabled=false")
    fi
    printf '%s\n' "$RETAG_VALUES_JSON" | helm upgrade "$KUBE_AGENTS_HELM_RELEASE" "${repo_dir}/charts/kube-agents" \
      --namespace "$target_namespace" --reset-values --values - \
      "${set_args[@]}" ${HARNESS_EXTRA_SET_ARGS[@]+"${HARNESS_EXTRA_SET_ARGS[@]}"} --wait --timeout 10m
  }

  # The release guard runs before the tfvars generation on purpose: a
  # pre-Terraform install deserves this message, not whatever the generator
  # trips over first (its install.env may lack the credentials the generator
  # recovers from the live Secret).
  if ! helm status "$KUBE_AGENTS_HELM_RELEASE" -n "$target_namespace" >/dev/null 2>&1; then
    print_error "No Helm release '${KUBE_AGENTS_HELM_RELEASE}' in namespace '$target_namespace'."
    print_info "This install predates the Terraform + Helm engine. Upgrade it with the release that installed it (curl the matching versioned upgrade.sh), or re-install with install.sh to adopt the new engine."
    exit 1
  fi
  # Recover from zombie locks left behind by interrupted or timed-out Helm runs
  if [ "$PARAM_PLAN" != "true" ]; then
    ensure_clean_helm_release "$KUBE_AGENTS_HELM_RELEASE" "$target_namespace"
  else
    # In plan mode, do not mutate state with a rollback, but warn if release is stuck
    local current_helm_status
    current_helm_status="$(helm_release_status "$KUBE_AGENTS_HELM_RELEASE" "$target_namespace")"
    if [[ "$current_helm_status" =~ ^pending- ]]; then
      print_warning "Helm release '${KUBE_AGENTS_HELM_RELEASE}' is currently in '${current_helm_status}'. Note: rollback is skipped in plan mode."
    fi
  fi
  # Snapshot any pre-existing terraform.tfvars in an adopted checkout before
  # write_tfvars_from_state overwrites it: if full or harness later refuses
  # before UPGRADE_APPLY_STARTED, restore_moved_checkout puts the previous
  # tfvars back (or removes the newly created one) alongside the previous commit.
  local tfvars_file="${repo_dir}/terraform/examples/full-install/terraform.tfvars"
  snapshot_moved_checkout_tfvars "$tfvars_file"
  # NAMESPACE steers the generator's Secret-recovery reads (install.env omits
  # credentials when PERSIST_SECRETS_ON_DISK=false; the live Secret has them).
  #
  # KUBE_AGENTS_REQUIRE_MEMORY_ANSWER: an upgrade applies (and --plan renders
  # the same tfvars), so if the generator cannot tell whether this cluster runs
  # the Hindsight memory store and nothing named a memory mode, it must stop
  # rather than fall through to multiuser_memory and plan the database away.
  # An install.env that records MEMORY never reaches that branch. uninstall.sh
  # deliberately does not opt in.
  NAMESPACE="$target_namespace" \
    KUBE_AGENTS_REQUIRE_MEMORY_ANSWER=true \
    KUBE_AGENTS_REQUIRE_SECRET_ANSWER=true \
    write_tfvars_from_state "$tfvars_file" "$PARAM_IMAGE_TAG"

  warn_live_cr_kanban_admission "$target_namespace"

  if command -v gcloud >/dev/null 2>&1; then
    local resolved_project_number=""
    resolved_project_number="$(trap - ERR; gcloud projects describe "$target_project" --format='value(projectNumber)' 2>/dev/null || true)"
    [ -z "$resolved_project_number" ] || export PROJECT_NUMBER="$resolved_project_number"
  fi
  if declare -F report_cluster_sizing_guidance >/dev/null; then
    report_cluster_sizing_guidance "${SIZING_SCAN_CONTEXT_UPGRADE:-upgrade}" "$target_project" "${TFVARS_CLUSTER_MODE:-}" "false"
  fi
  local effective_operator_sizing="${PLATFORM_AGENT_SIZING_PROFILE:-${DEFAULT_PLATFORM_AGENT_SIZING_PROFILE:-$PLATFORM_AGENT_SIZING_PROFILE_DEFAULT}}"
  if [ "$PARAM_UPGRADE_MODE" = "operator" ] && [ -n "$effective_operator_sizing" ]; then
    if { [ -n "${LIVE_CR_SIZING_PROFILE:-}" ] && [ "${LIVE_CR_SIZING_PROFILE}" != "$effective_operator_sizing" ]; } || \
       { [ "${LIVE_CR_PRESENT:-false}" = "true" ] && [ -z "${LIVE_CR_SIZING_PROFILE:-}" ]; }; then
      print_info "Note: --upgrade-mode=operator only applies CRDs and re-tags the operator image; run --upgrade-mode=harness or --upgrade-mode=full to apply spec.deployment.sizingProfile='${effective_operator_sizing}'."
    fi
  fi

  if [ "$PARAM_PLAN" = "true" ]; then
    print_step "4. Planning (read-only)"
    # A plan applies nothing, so the scope check speaks and does not refuse,
    # and so does the container preflight (a folder this identity cannot bind,
    # a policy that forbids the Asset API).
    refuse_apply_over_undeclared_scope "$target_namespace" "$SCOPE_CHECK_MODE_WARN"
    check_scope_container_access "$SCOPE_CHECK_MODE_WARN"
    # And the sink preflight (a listed project this identity cannot create
    # a drift audit-log sink in). Guarded: an older target's helpers lack it.
    if declare -F check_scope_export_sink_access >/dev/null; then
      check_scope_export_sink_access "$SCOPE_CHECK_MODE_WARN"
    fi
    # A live GitHub minter this render would destroy (#3075), warned here as
    # the scope check is. Guarded: an older target's helpers lack it.
    if declare -F refuse_apply_dropping_live_gitops >/dev/null; then
      refuse_apply_dropping_live_gitops "$target_namespace" "${install_env_file:-install.env}" "$SCOPE_CHECK_MODE_WARN"
    fi
    # The Slack settings the full arm refuses when Slack moves to the A2A
    # gateway, warned here, as the scope check is. Guarded: installer_common.sh
    # is the target tree's, and an older one (this script piped, or run with
    # --image-tag onto an older release) may not define the check.
    if declare -F refuse_slack_gateway_settings_from_env >/dev/null; then
      refuse_slack_gateway_settings_from_env "" "$SCOPE_CHECK_MODE_WARN"
    fi
    # A chat backend the gateway holds with no home channel (#3320): warned
    # on every run, applying or not, and again at the end.
    if declare -F warn_gateway_home_channel_unset_from_env >/dev/null; then
      warn_gateway_home_channel_unset_from_env
    fi
    print_info "Comparing this checkout's composition against the install's Terraform state."
    local plan_status=0
    run_lifecycle "${repo_dir}/terraform/examples/full-install" \
      plan -detailed-exitcode || plan_status=$?

    # terraform's -detailed-exitcode contract: 0 no changes, 1 error, 2 changes.
    # It is passed through as this script's own exit code so a caller can act on
    # it without parsing the plan text.
    case "$plan_status" in
      0)
        print_success "In sync: a full upgrade at ${PARAM_IMAGE_TAG} would change nothing."
        write_report "PLAN_IN_SYNC"
        ;;
      2)
        print_warning "Drift: this install differs from the composition in this checkout."
        print_info "The plan above lists every difference. 'terraform apply' is what closes them; ./upgrade.sh --upgrade-mode=full is the supported way to run one."
        write_report "PLAN_DRIFT"
        ;;
      *)
        print_error "The plan could not be produced (exit ${plan_status})."
        write_report "PLAN_FAILED"
        ;;
    esac
    if declare -F print_gateway_home_channel_unset_summary >/dev/null; then
      print_gateway_home_channel_unset_summary
    fi
    if declare -F print_target_image_check_summary >/dev/null; then
      print_target_image_check_summary
    fi
    exit "$plan_status"
  fi

  # UPGRADE_APPLY_STARTED is set inside each arm below rather than here, and
  # the difference is load-bearing. Both previews have exited above, so it is
  # tempting to read "past the previews" as "past the point of no return" — but
  # every arm can still refuse after the dispatch and before it applies any of
  # the new release: full runs the scope check, the container preflight, the
  # minter/KMS guard and the service-account 409 check, and operator and harness
  # read the release's values to re-tag it (harness also takes from them which
  # plugin tags to move). Operator and full then run the CRD step's spec.mode
  # pin (pin_unset_platform_agent_mode): a read that can refuse, and a write
  # that stores only the spec.mode the running operator already reads. A run
  # that stops on one of those has applied none of the new release, so the
  # checkout this run detached has to go back. Each arm therefore flips the gate
  # on its own last line before its first write of the new release, and
  # UpgradeRunContractTest.test_the_apply_gate_sits_after_every_refusal_in_its_arm
  # pins that placement, which is otherwise unreachable from the test suite.
  case "$PARAM_UPGRADE_MODE" in
    operator)
      print_step "4. Upgrading Kubernetes Operator (CRDs & Controller Manager)"
      retag_values "$KUBE_AGENTS_HELM_RELEASE" "$target_namespace" "${repo_dir}/${KUBE_AGENTS_VALUES_SCHEMA}"
      # A Teams backend of hermes in the values the chart step sends back,
      # which the target's chart refuses: refused before the pin, so that a
      # refusal has patched no PlatformAgent. Guarded: the check is the target
      # tree's, and a target whose chart still accepts the value has none.
      if declare -F refuse_teams_backend_hermes_in_recorded_values >/dev/null; then
        refuse_teams_backend_hermes_in_recorded_values "$KUBE_AGENTS_HELM_RELEASE" "$RETAG_VALUES_JSON" || exit 1
      fi
      # The pin is apply_crd_upgrades' first step; run here, its refusal comes
      # before the gate, and the call there returns at once. Guarded: an older
      # target's installer_common.sh lacks it.
      if declare -F pin_unset_platform_agent_mode >/dev/null; then
        pin_unset_platform_agent_mode || exit 1
      fi
      UPGRADE_APPLY_STARTED="true"
      apply_crd_upgrades "$repo_dir"
      helm_retag "operator.image.tag"
      print_success "Kubernetes Operator upgraded successfully!"
      ;;

    harness)
      print_step "4. Upgrading Platform Agent Deployment & Identity"
      # The sandbox moves with the agent: both are built from this repository
      # at the same commit, and the shell the agent reaches over ssh is the
      # half that runs the new tools. Retagging the agent alone leaves the
      # StatefulSet on the previous image.
      # The plugin images move with them for the same reason, when the
      # release records them: the operator renders them into the gateway as
      # stage-<plugin> init containers or plugin-<name> image volumes, and
      # the image check below reads both. From the filtered values, so a
      # plugin block retag_values dropped is not put back by a `--set`. Plain
      # calls, not substitutions: a failed read stops the run here, once, with
      # its own message shown.
      retag_values "$KUBE_AGENTS_HELM_RELEASE" "$target_namespace" "${repo_dir}/${KUBE_AGENTS_VALUES_SCHEMA}"
      # The Teams backend check, as in the operator arm.
      if declare -F refuse_teams_backend_hermes_in_recorded_values >/dev/null; then
        refuse_teams_backend_hermes_in_recorded_values "$KUBE_AGENTS_HELM_RELEASE" "$RETAG_VALUES_JSON" || exit 1
      fi
      HARNESS_EXTRA_SET_ARGS=()
      local existing_retag_sizing crd_sizing_rc=0 target_harness_sizing schema_file schema_has_sizing="true" crd_name="${PLATFORM_AGENT_CRD_NAME:-$UPGRADE_PLATFORM_AGENT_CRD_NAME}"
      existing_retag_sizing="$(jq -r "$RETAG_SIZING_PROFILE_JQ" <<<"$RETAG_VALUES_JSON" 2>/dev/null || echo "")"
      target_harness_sizing="${PLATFORM_AGENT_SIZING_PROFILE:-${DEFAULT_PLATFORM_AGENT_SIZING_PROFILE:-$PLATFORM_AGENT_SIZING_PROFILE_DEFAULT}}"
      schema_file="${repo_dir}/${KUBE_AGENTS_VALUES_SCHEMA}"
      if [ -f "$schema_file" ] && ! jq -e "$SIZING_PROFILE_SCHEMA_JQ" "$schema_file" >/dev/null 2>&1; then
        schema_has_sizing="false"
      fi
      if [ "$sizing_profile_explicit" = "true" ] || [ -z "$existing_retag_sizing" ]; then
        if [ "$schema_has_sizing" != "true" ]; then
          if [ "$sizing_profile_explicit" = "true" ]; then
            print_error "Cannot apply sizingProfile='${target_harness_sizing}' in --upgrade-mode=harness: chart schema ${KUBE_AGENTS_VALUES_SCHEMA} does not declare platformAgent.deployment.sizingProfile."
            print_info "Choose a target revision that declares platformAgent.deployment.sizingProfile, or drop PLATFORM_AGENT_SIZING_PROFILE for this rollback."
            exit 1
          fi
          print_warning "Chart schema ${KUBE_AGENTS_VALUES_SCHEMA} does not declare platformAgent.deployment.sizingProfile; leaving sizingProfile unset in --upgrade-mode=harness."
        else
          if declare -F crd_supports_platform_agent_sizing_profile >/dev/null; then
            crd_supports_platform_agent_sizing_profile || crd_sizing_rc=$?
          else
            # Target checkouts older than #6470 lack crd_supports_platform_agent_sizing_profile in
            # installer_common.sh; probe the live CRD inline so supported profiles still apply and
            # legacy CRDs still warn or refuse.
            crd_sizing_rc="$UPGRADE_CRD_PROBE_UNREADABLE_RC"
            if command -v kubectl >/dev/null 2>&1 && command -v jq >/dev/null 2>&1; then
              local _crd_ctx_args=() _crd_ctx="" _crd_json="" _crd_ctx_ok="true"
              if [ -n "${PROJECT_ID:-}" ] && [ -n "${REGION:-}" ] && [ -n "${CLUSTER_NAME:-}" ]; then
                if declare -F gke_context_name >/dev/null; then
                  _crd_ctx="$(gke_context_name)"
                else
                  _crd_ctx="gke_${PROJECT_ID}_${REGION}_${CLUSTER_NAME}"
                fi
                if kubectl config get-contexts "$_crd_ctx" >/dev/null 2>&1; then
                  _crd_ctx_args=(--context "$_crd_ctx")
                else
                  _crd_ctx_ok="false"
                fi
              fi
              if [ "$_crd_ctx_ok" = "true" ] && _crd_json="$(trap - ERR; kubectl ${_crd_ctx_args[@]+"${_crd_ctx_args[@]}"} get crd "$crd_name" -o json --request-timeout="${KUBECTL_PROBE_REQUEST_TIMEOUT:-$UPGRADE_KUBECTL_PROBE_TIMEOUT}" 2>/dev/null)" && [ -n "$_crd_json" ]; then
                if printf '%s' "$_crd_json" | jq -e "${CRD_SIZING_PROFILE_JQ:-$UPGRADE_CRD_SIZING_PROFILE_JQ}" >/dev/null 2>&1; then
                  crd_sizing_rc=0
                else
                  crd_sizing_rc=1
                fi
              fi
            fi
          fi
          if [ "$crd_sizing_rc" -eq 0 ]; then
            HARNESS_EXTRA_SET_ARGS=(--set "platformAgent.deployment.sizingProfile=${target_harness_sizing}")
          elif [ "$crd_sizing_rc" -eq 1 ]; then
            if [ "$sizing_profile_explicit" = "true" ]; then
              print_error "Cannot apply sizingProfile='${target_harness_sizing}' in --upgrade-mode=harness: the installed PlatformAgent CRD predates spec.deployment.sizingProfile."
              print_info "Run ./upgrade.sh --upgrade-mode=operator or ./upgrade.sh --upgrade-mode=full to apply the updated CRDs first."
              exit 1
            fi
            print_warning "Installed PlatformAgent CRD predates spec.deployment.sizingProfile; run ./upgrade.sh --upgrade-mode=operator or --upgrade-mode=full to update CRDs and wire sizingProfile='${target_harness_sizing}'."
          else
            if [ "$sizing_profile_explicit" = "true" ]; then
              print_error "Cannot verify whether the installed PlatformAgent CRD supports spec.deployment.sizingProfile to apply '${target_harness_sizing}' in --upgrade-mode=harness."
              print_info "Ensure kubectl can read CRD ${crd_name} (and its GKE context exists), or run ./upgrade.sh --upgrade-mode=operator or --upgrade-mode=full."
              exit 1
            fi
            print_warning "Could not probe installed PlatformAgent CRD for spec.deployment.sizingProfile (leaving recorded sizingProfile unchanged); ensure cluster CRD access or run --upgrade-mode=operator or --upgrade-mode=full."
          fi
        fi
      fi
      harness_retag_keys "$RETAG_VALUES_JSON"
      # After the reads, not before them: they are the last things this arm
      # does that can fail without having changed anything.
      UPGRADE_APPLY_STARTED="true"
      helm_retag "${HARNESS_RETAG_KEYS[@]}"
      print_success "Platform Agent deployment upgraded successfully!"
      ;;

    full)
      print_step "4. Executing Full Atomic Upgrade (Terraform + Helm)"
      # First in this arm, so a refusal applies nothing and leaves the served
      # schema as it was (the credentials fetch, the Secret backfills and a
      # pending release's rollback above have run): the apply renders
      # spec.scope from install.env over
      # the live CR, and a scope the CR carries that neither the release
      # record nor the keys account for is refused here rather than replaced.
      refuse_apply_over_undeclared_scope "$target_namespace" || exit 1
      # And a live GitHub minter this render would destroy: an install.env
      # that lacks the GitOps keys (install.sh's flags were not recorded
      # before #3075) renders GitOps off. Over a minter this install did not
      # make, the check guards the GitOps repository instead. Guarded as above.
      if declare -F refuse_apply_dropping_live_gitops >/dev/null; then
        # A refusal removes the tfvars the generator just wrote, as
        # install.sh does and the Slack check below does.
        if ! refuse_apply_dropping_live_gitops "$target_namespace" "${install_env_file:-install.env}"; then
          rm -f "$tfvars_file"
          exit 1
        fi
      fi
      # With Slack on, the A2A gateway holds it, with Google Chat or without, and the
      # Slack settings the gateway cannot use are refused: an email in the
      # allowlist, a home channel that is not a channel id, a list of bot
      # tokens. The generator above has already recovered a token the
      # live Secret holds. Guarded: a target tree whose installer_common.sh
      # predates the check does not define it.
      # A refusal removes the tfvars the generator just wrote, which render
      # the refused settings, as install.sh does; a moved checkout's previous
      # tfvars come back from restore_moved_checkout.
      if declare -F refuse_slack_gateway_settings_from_env >/dev/null; then
        if ! refuse_slack_gateway_settings_from_env; then
          rm -f "$tfvars_file"
          exit 1
        fi
      fi
      if declare -F warn_gateway_home_channel_unset_from_env >/dev/null; then
        warn_gateway_home_channel_unset_from_env
      fi
      # And the container preflight: the apply binds a declared folder or
      # organisation with this identity and enables the Asset API in the host
      # project, so a container it cannot bind, or a policy that forbids the
      # API, is refused here rather than failing the apply partway.
      check_scope_container_access || exit 1
      # And the sink preflight: the apply creates a drift audit-log sink in
      # each project the scope lists with this identity, so a project it
      # cannot create one in is refused here rather than failing the apply
      # after the host's resources have changed. Guarded as above.
      if declare -F check_scope_export_sink_access >/dev/null; then
        check_scope_export_sink_access || exit 1
      fi
      # install.sh's post-generation minter guard, without its import step:
      # an upgrade never imports the App key, so an install.env that enables the
      # minter against a key with no ENABLED version would wedge the apply on
      # the minter's readiness until the helm timeout fails the upgrade.
      # Refuse up front instead and name the two ways out.
      if grep -q '^enable_github_minter = true$' "$tfvars_file" 2>/dev/null; then
        minter_enabled_version="$(kms_key_enabled_version "${KMS_KEY:-$DEFAULT_KMS_KEY}" \
          "${KMS_KEYRING:-$DEFAULT_KMS_KEYRING}" "$(derive_kms_location "${REGION}")" "${PROJECT_ID}")"
        if [ -z "$minter_enabled_version" ]; then
          print_error "The GitHub minter is enabled in the generated configuration, but its KMS signing key has no ENABLED version — the apply would wait on a minter that can never become ready."
          # Guarded: installer_common.sh is the target tree's, and an older
          # one lacks the helper; the import advice then stands alone.
          { declare -F print_minter_restore_advice >/dev/null &&
            print_minter_restore_advice "${KMS_KEY:-$DEFAULT_KMS_KEY}" "${KMS_KEYRING:-$DEFAULT_KMS_KEYRING}" \
              "$(derive_kms_location "${REGION}")" "${PROJECT_ID}"; } ||
            print_info "Import the App key with install.sh (which runs the import before its apply), or unset GITHUB_APP_ID in install.env to upgrade without the minter."
          exit 1
        fi
      fi
      # Enabling the minter or switching to Vertex through install.env plans a
      # new fixed-name GSA on an install that has been running without one, so
      # the 409 check install.sh runs before its apply runs here too.
      check_service_account_ownership || exit 1
      # And a Teams backend of hermes in the Terraform variable
      # extra_helm_values, the one way the value reaches the release in this
      # mode. The target's chart refuses it, but only at the Terraform apply,
      # after the CRD step, so Terraform is asked for the resolved variable
      # here. Last of the read-only guards because it needs a Terraform init,
      # and before the pin, so that a refusal has patched no PlatformAgent.
      # Guarded as in the operator arm. A refusal removes the generated
      # tfvars, as the GitOps and Slack refusals above do.
      if declare -F refuse_teams_backend_hermes_in_terraform_values >/dev/null; then
        if ! refuse_teams_backend_hermes_in_terraform_values run_lifecycle "${repo_dir}/${KUBE_AGENTS_COMPOSITION_DIR}"; then
          rm -f "$tfvars_file"
          exit 1
        fi
      fi
      # And the CRD step's spec.mode pin, as in the operator arm.
      if declare -F pin_unset_platform_agent_mode >/dev/null; then
        pin_unset_platform_agent_mode || exit 1
      fi
      # Every guard above is a refusal, and apply_crd_upgrades is the first
      # write of the new release this arm makes, so the gate belongs between them.
      UPGRADE_APPLY_STARTED="true"
      apply_crd_upgrades "$repo_dir"
      # A full terraform apply against the regenerated tfvars: both image tags
      # move, and every setting recorded in install.env is re-rendered — the successor
      # of the old path's re-render of the CR from saved state.
      run_lifecycle "${repo_dir}/terraform/examples/full-install" \
        apply -auto-approve -input=false
      print_success "Full atomic upgrade completed successfully!"
      ;;
  esac

  # An operator-mode upgrade rolls the controller manager and nothing else, so a
  # Secret patched above would sit unread until some later harness upgrade —
  # with the watcher dead, or the sandbox unreachable, in the meantime. The
  # other two modes re-render the agent Deployment and pick the keys up on their
  # own rollout.
  local restarted_agent="false"
  if [ "$PARAM_UPGRADE_MODE" = "operator" ] &&
    { [ "$SESSION_KV_KEYS_PATCHED" = "true" ] || [ "$SANDBOX_KEYS_PATCHED" = "true" ]; }; then
    if kubectl get deployment "$PLATFORM_AGENT_DEPLOYMENT" -n "$target_namespace" >/dev/null 2>&1; then
      print_info "Restarting the Platform Agent so it reads the newly added Secret keys..."
      kubectl rollout restart "deployment/${PLATFORM_AGENT_DEPLOYMENT}" -n "$target_namespace"
      restarted_agent="true"
    else
      print_warning "Secret keys were added but Deployment '${PLATFORM_AGENT_DEPLOYMENT}' was not found in '$target_namespace'; restart the agent yourself so it reads them."
    fi
  fi

  verify_post_upgrade_health "$target_namespace" "$restarted_agent" "$repo_dir"

  write_report "SUCCESS"

  print_step "🎉 Upgrade Complete!"
  # A full apply renders the chat keys from install.env, so a key edited since
  # the last apply turns a chat platform on, or moves it between the agent and
  # the A2A gateway, with nothing after it to say what the chat app still
  # needs. The retag arms reuse the recorded values and change neither.
  # Guarded: an older target's installer_common.sh lacks the helper. The DM
  # link in the Google Chat checklist is the project's number, which
  # install.env never records. The topic is the one the generator rendered: a
  # file that names none renders the default, which the helper must be handed,
  # since the generator keeps it local.
  if [ "$PARAM_UPGRADE_MODE" = "full" ] && declare -F print_chat_setup_checklists >/dev/null; then
    local project_number="${PROJECT_NUMBER:-}"
    local chat_project_number="${CHAT_PROJECT_NUMBER:-}"
    if is_truthy "${GOOGLE_CHAT_ENABLED:-}"; then
      if [ -n "${CHAT_PROJECT_ID:-}" ] && [ "${CHAT_PROJECT_ID}" != "${PROJECT_ID:-}" ]; then
        if [ -z "$chat_project_number" ]; then
          chat_project_number="$(gcloud projects describe "$CHAT_PROJECT_ID" --format="value(projectNumber)" 2>/dev/null || echo "")"
        fi
      elif [ -z "$project_number" ]; then
        project_number="$(gcloud projects describe "$PROJECT_ID" --format="value(projectNumber)" 2>/dev/null || echo "")"
      fi
    fi
    # A temporary engine is gone when the prompt returns, so its re-run remedy
    # names a checkout at the release rather than a path under it. A full
    # upgrade that found an install checkout ran its engine from there.
    local checklist_temp_engine_release=""
    if [ -n "$TEMP_REPO_DIR" ]; then
      checklist_temp_engine_release="$PARAM_IMAGE_TAG"
    fi
    CHAT_TOPIC_NAME="${CHAT_TOPIC_NAME:-$DEFAULT_CHAT_TOPIC_NAME}" \
      PROJECT_NUMBER="$project_number" CHAT_PROJECT_NUMBER="$chat_project_number" INSTALL_ENV_FILE="$install_env_file" \
      CHAT_CHECKLIST_TEMP_ENGINE_RELEASE="$checklist_temp_engine_release" \
      print_chat_setup_checklists
  fi
  if declare -F print_gateway_home_channel_unset_summary >/dev/null; then
    print_gateway_home_channel_unset_summary
  fi
}

verify_post_upgrade_health() {
  local target_namespace="$1"
  local restarted_agent="${2:-false}"
  local repo_dir="${3:-}"

  print_step "5. Post-Upgrade Health Verification"
  kubectl get ns "$target_namespace" >/dev/null
  if [ "$PARAM_UPGRADE_MODE" = "operator" ] || [ "$PARAM_UPGRADE_MODE" = "full" ]; then
    kubectl rollout status "deployment/${KUBE_AGENTS_OPERATOR_DEPLOYMENT}" -n "$target_namespace" --timeout=120s
  fi
  if { [ "$PARAM_UPGRADE_MODE" = "harness" ] || [ "$PARAM_UPGRADE_MODE" = "full" ]; } && \
     [ -n "$PARAM_IMAGE_TAG" ] && [ -f "${repo_dir}/scripts/confirm_agent_image.sh" ]; then
    if kubectl get deployment "$PLATFORM_AGENT_DEPLOYMENT" -n "$target_namespace" >/dev/null 2>&1; then
      "${repo_dir}/scripts/confirm_agent_image.sh" "$target_namespace" "$PLATFORM_AGENT_DEPLOYMENT" "$PARAM_IMAGE_TAG"
    fi
  fi
  if [ "$PARAM_UPGRADE_MODE" = "harness" ] || [ "$PARAM_UPGRADE_MODE" = "full" ] || [ "$restarted_agent" = "true" ]; then
    kubectl rollout status "deployment/${PLATFORM_AGENT_DEPLOYMENT}" -n "$target_namespace" --timeout=1500s
  fi
  # A healthy gateway is not a working install. The agent runs no command in its
  # own pod: every shell command goes over ssh to the sandbox StatefulSet, and
  # every credentialed one through the proxy. Verifying only the gateway
  # reported an upgrade that succeeded while the agent could not run kubectl.
  #
  # Scoped to harness and full modes: an operator-only upgrade leaves workload
  # images on the previous revision, so a newer operator can render a probe or
  # spec an older broker or sandbox image cannot answer until --upgrade-mode=harness
  # rolls them. Guarded on the object existing, because the operator creates both
  # and a fresh install can reach here before its PlatformAgent has reconciled.
  if [ "$PARAM_UPGRADE_MODE" = "harness" ] || [ "$PARAM_UPGRADE_MODE" = "full" ]; then
    if kubectl get statefulset "$PLATFORM_AGENT_SHELL_STATEFULSET" -n "$target_namespace" >/dev/null 2>&1; then
      kubectl rollout status "statefulset/${PLATFORM_AGENT_SHELL_STATEFULSET}" -n "$target_namespace" --timeout="$SANDBOX_ROLLOUT_TIMEOUT"
    fi
    if kubectl get deployment "$PLATFORM_AGENT_CREDENTIAL_PROXY_DEPLOYMENT" -n "$target_namespace" >/dev/null 2>&1; then
      kubectl rollout status "deployment/${PLATFORM_AGENT_CREDENTIAL_PROXY_DEPLOYMENT}" -n "$target_namespace" --timeout="$SANDBOX_ROLLOUT_TIMEOUT"
    fi
  fi
  if [ "$PARAM_UPGRADE_MODE" = "operator" ]; then
    print_info "Skipping ${PLATFORM_AGENT_SHELL_STATEFULSET} and ${PLATFORM_AGENT_CREDENTIAL_PROXY_DEPLOYMENT} rollout waits in operator mode; their images stay on the previous revision until --upgrade-mode=harness verifies them."
  fi
  print_success "Upgraded deployments verified healthy."
}

if [ "${KUBE_AGENTS_SOURCE_ONLY:-false}" != "true" ]; then
  main "$@"
else
  echo "ℹ️ Sourced upgrade.sh functions without executing main (KUBE_AGENTS_SOURCE_ONLY=true)." >&2
fi
